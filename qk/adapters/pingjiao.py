"""教学评价（评教）适配器 —— 青果 Kingosoft 的「学生评教」模块。

本模块只依赖 :class:`~qk.net.QkSession` 与会话建立能力，把评教流程拆成四个
可单独调用、也可单独测试的步骤：

1. :meth:`PingjiaoAdapter.round` —— 查当前评价轮次（是否开放、起止时间）；
2. :meth:`PingjiaoAdapter.targets` —— 列待评课程（已评的会标成 ``done``）；
3. :meth:`PingjiaoAdapter.form` —— 拉某门课的评分表单（指标 + 档位 + 分值）；
4. :meth:`PingjiaoAdapter.submit` —— 提交一份评分。

:meth:`PingjiaoAdapter.evaluate` 把上面四步串成「一键评教」。

实测要点（2026-12-08，本校 jw.shengda.edu.cn:8090）：

* 轮次接口 **必须** 带 ``pjzt_m=20``，否则一律 ``{"status":"5000"}``；
* 列表接口是 ``/taglib/DataTable.jsp?tableId=50058&fre=1``，每行「操作」列是
  ``jxpj('{json}','0')`` —— **就是这个 JSON 拼出表单页的 query**，
  已评过的行同一位置会变成「查看」；
* 表单页是服务端渲染的，``zbSize``（指标条数）与 ``zbmb``（模板码）以隐藏域下发；
  每个指标 4 个 radio，``name=cj{i}``、``value=分数@指标码@档位码``，
  档位码 ``01`` 是「优秀」；
* 提交走 ``/jw/wspjZbpjWjdc/save.action``，body 是表单 ``serialize()`` 的结果，
  其中 ``commitZB`` 是**逐项拼接**的 ``分数@指标码@档位码;``，另有 ``totalcj`` 总分；
* **服务端有频率锁**：连发约 10 余个请求就返回
  ``错误:请求太过频繁 … 锁定时间还有0分50秒！``，因此批量提交必须留间隔
  （默认 8 秒，实测 10 秒稳定）。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..config import AppConfig
from ..models import HttpResult
from ..net import QkSession, TransportError
from .base import AdapterError, SessionExpiredError
from .jwgl import build_course_adapter, looks_rate_limited, looks_session_expired

#: 档位码 → 中文名（``01`` 最高，是本校「优秀」）
GRADE_LABELS: tuple[tuple[str, str], ...] = (
    ("01", "优秀"),
    ("02", "良好"),
    ("03", "及格"),
    ("04", "不及格"),
)
GRADE_BY_CODE: dict[str, str] = dict(GRADE_LABELS)

#: ``rating`` 参数取值 → 目标档位码
RATING_CODES: dict[str, str] = {
    "best": "01",     # 全部最高档（优秀）
    "good": "02",     # 良好
    "pass": "03",     # 及格
}

#: 待评列表的 tableId（实测值；其它 id 属于教师下拉等，不要混用）
EVAL_TABLE_ID = "50058"
#: 评教模块的菜单码，缺了它整页会返回「错误:无效访问请求」
EVAL_MENUCODE = "S902"

ROUND_PATH = "/jw/wspjZbpjWjdc/getPjlcInfo.action"
SAVE_PATH = "/jw/wspjZbpjWjdc/save.action"
LIST_PATH = "/taglib/DataTable.jsp"
FORM_PATH = "/student/wspj_tjzbpj_wjdcb_pj.jsp"
EVAL_PAGE_PATH = "/student/wspj_tjzbpj_wjdcb.jsp"

#: 服务端频率锁的提示关键词
_RATE_HINTS = ("请求太过频繁", "访问频繁", "账号因访问频繁", "锁定时间", "操作过于频繁")
_RATE_WAIT = re.compile(r"锁定时间还有\s*(\d+)\s*分\s*(\d+)\s*秒")
_DEAD_SESSION_HINTS = ("无效访问请求", "未登录", "请重新登录", "会话已失效", "请先登录")

#: 待评行的操作链接。真实页面是
#: ``<a href='javascript:void(0)' onclick='parent.jxpj("{\"xn\":\"2026\",...}","0")'>评价</a>``
#: —— JSON 用**双引号**包、内层引号转义成 ``\"``；早期的单引号写法
#: ``jxpj('{...}','0')`` 也一并容忍，避免换环境就哑掉。
_TARGET_LINK = re.compile(
    r"<a[^>]*jxpj\(\s*(?P<q>['\"])(?P<payload>\{.*?\})(?P=q)\s*,\s*"
    r"(?P<mq>['\"]?)(?P<mode>\d+)(?P=mq)\s*\)[^>]*>(?P<label>.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
#: 原始 ``jxpj(`` 出现次数 —— 用来识别「页面有行、却一行都没解析出来」
_JXPJ_CALL = "jxpj("
#: ``<option value='{...}'>轮次名称</option>``
_ROUND_OPTION = re.compile(
    r"<option[^>]*value='(?P<payload>\{[^']*\})'[^>]*>(?P<label>.*?)</option>",
    re.IGNORECASE | re.DOTALL,
)
_HIDDEN_INPUT = re.compile(r"<input[^>]*>", re.IGNORECASE)
_ATTR = re.compile(r"(?P<name>[A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*'(?P<value>[^']*)'")
_ATTR_DQ = re.compile(r'(?P<name>[A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*"(?P<value>[^"]*)"')
_RADIO = re.compile(r"<input[^>]*name=['\"]?cj(?P<index>\d+)['\"]?[^>]*>", re.IGNORECASE)
_TAGS = re.compile(r"<[^>]+>")


# --------------------------------------------------------------------------
# 异常
# --------------------------------------------------------------------------


class EvalError(AdapterError):
    """评教流程本身失败（轮次未开放、页面对不上、提交被拒等）。"""


class RateLimitedError(EvalError):
    """服务端的频率锁。``wait_seconds`` 是服务端自报的剩余锁定秒数。"""

    def __init__(self, message: str, *, wait_seconds: int = 0) -> None:
        super().__init__(message)
        self.wait_seconds = int(wait_seconds or 0)


# --------------------------------------------------------------------------
# 数据模型
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class EvalRound:
    """一个评价轮次。"""

    code: str                      # lcdm，如 2026001
    title: str                     # 轮次全称
    starts_at: str                 # qsrq
    ends_at: str                   # jsrq
    open: bool                     # sfkpsj == "1"
    indicator: bool = True         # sfzbpj：是否指标式评分
    questionnaire: bool = False    # sfwjpj：是否问卷式
    term_name: str = ""            # lcqc：学年学期
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False)

    @property
    def window(self) -> str:
        return f"{self.starts_at} ~ {self.ends_at}" if self.starts_at or self.ends_at else ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "title": self.title,
            "window": self.window,
            "open": self.open,
            "indicator": self.indicator,
            "questionnaire": self.questionnaire,
        }


@dataclass(frozen=True)
class EvalTarget:
    """一门待评课程。"""

    teacher_name: str
    course_name: str
    course_code: str = ""
    credits: float | None = None
    category: str = ""             # pjlb_m：01 理论 / 03 实验实训
    class_id: str = ""             # skbjdm
    student_id: str = ""           # yhdm
    template: str = ""             # zbmb_m
    done: bool = False             # 「操作」列已经是「查看」
    payload: Mapping[str, Any] = field(default_factory=dict, repr=False)

    @property
    def label(self) -> str:
        return f"{self.course_name}（{self.teacher_name or '未知教师'}）"

    def as_dict(self) -> dict[str, Any]:
        return {
            "course_name": self.course_name,
            "teacher_name": self.teacher_name,
            "course_code": self.course_code,
            "credits": self.credits,
            "category": self.category,
            "done": self.done,
            "label": self.label,
        }


@dataclass(frozen=True)
class EvalOption:
    """某个指标下的一档选项。"""

    value: str        # 提交时原样回填：``分数@指标码@档位码``
    score: float      # 该档分值
    indicator: str    # zbdm
    grade: str        # djdm：01/02/03/04
    label: str = ""

    @property
    def grade_label(self) -> str:
        return self.label or GRADE_BY_CODE.get(self.grade, self.grade)


@dataclass(frozen=True)
class EvalItem:
    """一个评价指标（一行 4 档）。"""

    index: int
    title: str
    options: tuple[EvalOption, ...]

    def best(self) -> EvalOption:
        """分值最高的一档（同分取先出现的）。"""
        return max(self.options, key=lambda option: option.score)

    def pick(self, grade: str) -> EvalOption:
        """取指定档位；没有该档则退回最高档。"""
        for option in self.options:
            if option.grade == grade:
                return option
        return self.best()

    @property
    def max_score(self) -> float:
        return self.best().score if self.options else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "title": self.title,
            "max_score": self.max_score,
            "options": [
                {"grade": option.grade, "label": option.grade_label, "score": option.score}
                for option in self.options
            ],
        }


@dataclass(frozen=True)
class EvalPlan:
    """一份可提交的评分：字段名 → 值，直接作为 POST body。"""

    body: Mapping[str, str]
    picks: Mapping[str, str]
    total: float
    commit_zb: str


@dataclass(frozen=True)
class EvalForm:
    """某门课的评分表单。"""

    target: EvalTarget
    round_code: str
    template: str
    size: int
    items: tuple[EvalItem, ...]
    hidden: Mapping[str, str] = field(default_factory=dict, repr=False)

    @property
    def max_total(self) -> float:
        return round(sum(item.max_score for item in self.items), 2)

    def plan(self, rating: str = "best") -> EvalPlan:
        """按档位生成提交参数；``rating`` 见 :data:`RATING_CODES`。"""
        grade = RATING_CODES.get(str(rating).lower(), "01")
        picks: dict[str, str] = {}
        pieces: list[str] = []
        total = 0.0
        for item in self.items:
            option = item.pick(grade)
            picks[f"cj{item.index}"] = option.value
            pieces.append(f"{option.value};")
            total += option.score
        body = dict(self.hidden)
        body.update(picks)
        body["totalcj"] = f"{total:g}"
        body["zbSize"] = str(self.size)
        body["zbmb"] = self.template
        commit = "".join(pieces)
        _set_suffix(body, "commitZB", commit)
        _set_suffix(body, "zbmb_m", self.template)
        _set_suffix(body, "wjmb_m", "")
        return EvalPlan(body=body, picks=picks, total=round(total, 2), commit_zb=commit)

    def as_dict(self) -> dict[str, Any]:
        return {
            "target": self.target.as_dict(),
            "round": self.round_code,
            "template": self.template,
            "size": self.size,
            "max_total": self.max_total,
            "items": [item.as_dict() for item in self.items],
        }


@dataclass(frozen=True)
class EvalResult:
    """单门课的提交结果。"""

    target: EvalTarget
    ok: bool
    status: str          # "SUCCESS" / "FAILED" / "SKIPPED" / "RATE_LIMITED" / "DRY_RUN"
    message: str = ""
    total: float = 0.0

    @property
    def label(self) -> str:
        return self.target.label


# --------------------------------------------------------------------------
# 解析
# --------------------------------------------------------------------------


def _attrs_of(tag: str) -> dict[str, str]:
    """把一段 ``<input ...>`` 的属性抓成字典（单双引号都认）。"""
    found: dict[str, str] = {}
    for match in _ATTR.finditer(tag):
        found[match.group("name").lower()] = match.group("value")
    for match in _ATTR_DQ.finditer(tag):
        found.setdefault(match.group("name").lower(), match.group("value"))
    return found


def _plain(text: str) -> str:
    return _TAGS.sub("", text or "").replace("&nbsp;", " ").strip()


def _set_suffix(body: dict[str, str], suffix: str, value: str) -> None:
    """按**字段名后缀**写入：命中页面自带的隐藏域就原地填，否则补一个惯例名。

    真实页面的隐藏域形如 ``wspjZbpjWjdcForm.commitZB``，但前缀不该写死在本模块里
    —— 所以优先找已有的同后缀字段。
    """
    for key in list(body):
        if key == suffix or key.endswith(f".{suffix}"):
            body[key] = value
            return
    body[f"wspjZbpjWjdcForm.{suffix}"] = value


def _to_float(value: Any) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def parse_round(html: str) -> EvalRound | None:
    """解析轮次下拉框；没有 ``<option value='{...}'>`` 时返回 ``None``。"""
    for match in _ROUND_OPTION.finditer(html or ""):
        raw = match.group("payload").replace('\\"', '"')
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, Mapping):
            continue
        return EvalRound(
            code=str(payload.get("lcdm") or ""),
            title=_plain(match.group("label")) or str(payload.get("lcjc") or ""),
            starts_at=str(payload.get("qsrq") or ""),
            ends_at=str(payload.get("jsrq") or ""),
            open=str(payload.get("sfkpsj") or "0") == "1",
            indicator=str(payload.get("sfzbpj") or "1") == "1",
            questionnaire=str(payload.get("sfwjpj") or "0") == "1",
            term_name=str(payload.get("lcqc") or ""),
            raw=payload,
        )
    return None


def parse_targets(html: str) -> list[EvalTarget]:
    """解析待评列表；「操作」列是「评价」= 未评、「查看」= 已评。"""
    targets: list[EvalTarget] = []
    for match in _TARGET_LINK.finditer(html or ""):
        raw = match.group("payload").replace('\\"', '"')
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, Mapping):
            continue
        label = _plain(match.group("label"))
        targets.append(EvalTarget(
            teacher_name=str(payload.get("xm") or payload.get("jsxm") or ""),
            course_name=str(payload.get("kcmc") or ""),
            course_code=str(payload.get("kcdm") or ""),
            credits=_to_float(payload.get("xf")),
            category=str(payload.get("pjlb_m") or ""),
            class_id=str(payload.get("skbjdm") or ""),
            student_id=str(payload.get("yhdm") or ""),
            template=str(payload.get("zbmb_m") or ""),
            done=bool(label) and label != "评价",
            payload=dict(payload),
        ))
    return targets


def parse_form(html: str, target: EvalTarget, *, round_code: str = "") -> EvalForm:
    """解析评分表单：``zbSize``/``zbmb`` + 每个指标的 4 个档位。"""
    text = html or ""
    size_box = re.search(r"id=['\"]?zbSize['\"]?[^>]*value=['\"]?(\d+)", text, re.IGNORECASE)
    template_box = re.search(
        r"id=['\"]?zbmb['\"]?[^>]*value=['\"]?([0-9A-Za-z]+)", text, re.IGNORECASE)

    hidden: dict[str, str] = {}
    for tag in _HIDDEN_INPUT.finditer(text):
        attrs = _attrs_of(tag.group(0))
        if attrs.get("type", "").lower() != "hidden":
            continue
        name = attrs.get("name")
        if name:
            hidden[name] = attrs.get("value", "")

    grouped: dict[int, list[EvalOption]] = {}
    for match in _RADIO.finditer(text):
        attrs = _attrs_of(match.group(0))
        value = attrs.get("value", "")
        pieces = value.split("@")
        score = _to_float(pieces[0]) if pieces else None
        if score is None or len(pieces) < 3:
            continue
        index = int(match.group("index"))
        grouped.setdefault(index, []).append(EvalOption(
            value=value,
            score=score,
            indicator=pieces[1],
            grade=pieces[2],
            label=GRADE_BY_CODE.get(pieces[2], ""),
        ))

    items: list[EvalItem] = []
    for index in sorted(grouped):
        options = tuple(sorted(grouped[index], key=lambda option: -option.score))
        title = _item_title(text, index) or f"指标{index + 1}"
        items.append(EvalItem(index=index, title=title, options=options))

    template = template_box.group(1) if template_box else (target.template or "")
    size = int(size_box.group(1)) if size_box else len(items)
    return EvalForm(
        target=target,
        round_code=round_code,
        template=template,
        size=size,
        items=tuple(items),
        hidden=hidden,
    )


def _item_title(html: str, index: int) -> str:
    """尽力取指标标题。

    真实页面的指标文字在 ``id=pjxx{i}`` 那个单元格里；取不到就返回空串，
    由调用方退化成分「指标N」—— **标题缺失绝不能影响提交**。
    """
    box = re.search(
        rf"id=['\"]?pjxx{index}['\"]?[^>]*>(?P<body>.*?)(?:</td>|</tr>)",
        html, re.IGNORECASE | re.DOTALL)
    if not box:
        return ""
    text = _plain(box.group("body"))
    text = re.sub(r"^\s*\d+[、.．:：]\s*", "", text)
    return text[:60].strip()


# --------------------------------------------------------------------------
# 适配器
# --------------------------------------------------------------------------


class PingjiaoAdapter:
    """青果评教适配器：只负责评教，不碰选课。"""

    name = "kingosoft-pingjiao"

    def __init__(self, config: AppConfig, session: QkSession, *,
                 course_adapter: Any = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.config = config
        self.session = session
        self._sleep = sleep
        #: 复用一个已建好的选课适配器来共享「换票 + 热身」逻辑（避免重复登录）
        self._course = course_adapter
        self._ready = False

    # ------------------------------------------------------------ 基础
    def _base(self) -> str:
        jwgl = self.config.jwgl
        return (jwgl.kingosoft_base_url or jwgl.base_url).rstrip("/")

    def _url(self, path: str) -> str:
        if path.startswith("http"):
            return path
        return f"{self._base()}/{path.lstrip('/')}"

    def _course_adapter(self) -> Any:
        if self._course is None:
            self._course = build_course_adapter(self.config, self.session)
        return self._course

    def ensure_session(self, *, force: bool = False) -> None:
        """建好教务会话，并把**评教模块**的菜单上下文也走一遍。

        菜单码是必需的：少了它，``/student/wspj_*.jsp`` 会返回
        ``错误:无效访问请求``（选课模块同理，只是菜单码不同）。
        """
        if self._ready and not force:
            return
        adapter = self._course_adapter()
        adapter.ensure_session(force=force)
        try:
            adapter._menu_context(EVAL_MENUCODE)  # noqa: SLF001 - 复用同包内部逻辑
        except TypeError:
            # 兼容只支持无参版本的实现：自己发一次菜单上下文
            self.session.post(
                self._url(f"{self.config.jwgl.menu_context_path}?menucode={EVAL_MENUCODE}"),
                data={}, headers={"Referer": self._url("/frame/homes.html")},
            )
        self._ready = True

    # ------------------------------------------------------------ 响应判活
    def _guard(self, result: HttpResult, purpose: str) -> str:
        """检查频率锁 / 会话失效，返回响应文本。"""
        text = result.text or ""
        if looks_rate_limited(text) or any(hint in text for hint in _RATE_HINTS):
            wait = 0
            match = _RATE_WAIT.search(text)
            if match:
                wait = int(match.group(1)) * 60 + int(match.group(2))
            raise RateLimitedError(
                f"{purpose}被服务端限流（{text.strip()[:120] or '无说明'}）"
                + (f"，约需等待 {wait} 秒" if wait else ""),
                wait_seconds=wait,
            )
        if looks_session_expired(text) or any(hint in text for hint in _DEAD_SESSION_HINTS):
            self._ready = False
            raise SessionExpiredError(
                f"{purpose}失败：教务会话已失效（{text.strip()[:80]}），请重新登录")
        if result.status >= 400:
            raise EvalError(f"{purpose}失败：HTTP {result.status}")
        return text

    # ------------------------------------------------------------ 1. 轮次
    def round(self) -> EvalRound | None:
        """查当前评价轮次；``None`` 表示当前没有开放的评教任务。"""
        self.ensure_session()
        jwgl = self.config.jwgl
        result = self.session.post(
            self._url(ROUND_PATH),
            data={"xn": str(getattr(jwgl, "year", "") or ""),
                  "xq": "0", "pjzt_m": "20"},
            headers={"Referer": self._url(EVAL_PAGE_PATH)},
        )
        text = self._guard(result, "查评价轮次")
        return parse_round(text)

    # ------------------------------------------------------------ 2. 待评列表
    def targets(self, rnd: EvalRound) -> list[EvalTarget]:
        """列待评课程（已评过的 ``done=True``）。"""
        self.ensure_session()
        query = f"?tableId={EVAL_TABLE_ID}&fre=1"
        result = self.session.post(
            self._url(LIST_PATH + query),
            data={
                "xn": str(rnd.raw.get("xn") or ""),
                "xq": str(rnd.raw.get("xq_m") or "0"),
                "pjlc": rnd.code,
                "selJS": "",
                "sfzbpj": "1" if rnd.indicator else "0",
                "sfwjpj": "1" if rnd.questionnaire else "0",
                "pjzt_m": "20",
                "pjfsbz": str(rnd.raw.get("pjfsbz") or "0"),
                "qyxjkc": str(rnd.raw.get("qyxjkc") or ""),
                "menucode": EVAL_MENUCODE,
                "records": "",
            },
            headers={"Referer": self._url(EVAL_PAGE_PATH)},
        )
        text = self._guard(result, "拉待评列表")
        rows = parse_targets(text)
        if not rows:
            calls = text.count(_JXPJ_CALL)
            if calls:
                # 有评价链接却解析不出课程：别让它静默变成「0 门待评」。
                raise EvalError(
                    f"待评列表解析为 0 行，但响应里仍有 {calls} 个评价链接——"
                    "接口格式可能已变化，请对照真实响应更新解析器")
        return rows

    # ------------------------------------------------------------ 3. 表单
    def form(self, target: EvalTarget, rnd: EvalRound) -> EvalForm:
        """拉某门课的评分表单。"""
        self.ensure_session()
        params = {str(key): str(value) for key, value in (target.payload or {}).items()}
        params.setdefault("pn", "")
        params.update({
            "sfzbpj": "1" if rnd.indicator else "0",
            "sfwjpj": "1" if rnd.questionnaire else "0",
            "pjzt_m": "20",
            "pjfsbz": str(rnd.raw.get("pjfsbz") or "0"),
            "mode": "",
            "ypflag": "0",
        })
        result = self.session.get(
            self._url(FORM_PATH), params=params,
            headers={"Referer": self._url(EVAL_PAGE_PATH)},
        )
        text = self._guard(result, f"拉评分表单（{target.course_name}）")
        form = parse_form(text, target, round_code=rnd.code)
        if not form.items:
            raise EvalError(
                f"{target.course_name} 的评分表单里没解析出任何指标"
                "（可能这门课已被评过，或页面结构变了）")
        return form

    # ------------------------------------------------------------ 4. 提交
    def submit(self, form: EvalForm, plan: EvalPlan, *, dry_run: bool = False) -> EvalResult:
        """提交一份评分；``dry_run=True`` 不发任何写请求。"""
        if dry_run:
            return EvalResult(target=form.target, ok=True, status="DRY_RUN",
                              message=f"演练：将提交 {plan.total:g} 分", total=plan.total)
        self.ensure_session()
        result = self.session.post(
            self._url(SAVE_PATH), data=dict(plan.body),
            headers={
                "Referer": self._url(FORM_PATH),
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            },
        )
        text = self._guard(result, f"提交评分（{form.target.course_name}）")
        payload: Mapping[str, Any] = {}
        try:
            loaded = json.loads(text)
            if isinstance(loaded, Mapping):
                payload = loaded
        except (TypeError, ValueError):
            payload = {}
        status = str(payload.get("status") or "")
        message = str(payload.get("message") or text.strip()[:120])
        ok = status in ("200", "0", "true", "True") or "成功" in message
        return EvalResult(
            target=form.target, ok=ok,
            status="SUCCESS" if ok else "FAILED",
            message=message, total=plan.total,
        )

    # ------------------------------------------------------------ 一键评教
    def evaluate(
        self,
        *,
        rating: str = "best",
        delay: float = 8.0,
        dry_run: bool = False,
        only: Sequence[str] | None = None,
        stop_event: Any = None,
        log: Callable[[str], None] = print,
        on_result: Callable[[EvalResult], None] | None = None,
    ) -> list[EvalResult]:
        """一键评教：查轮次 → 列待评 → 逐门取表单并提交。

        ``delay`` 是**两次写请求之间**的最小间隔（秒）。服务端有频率锁
        （连发约 10 余次即锁），默认 8 秒；实测 10 秒最稳。
        ``only`` 可按课程名/教师名子串只评其中几门（调试用）。
        """
        rnd = self.round()
        if rnd is None:
            log("当前没有评教任务（轮次接口没返回任何轮次）")
            return []
        if not rnd.open:
            log(f"评教轮次「{rnd.title}」当前不在开放时间内（{rnd.window}）")
            return []
        log(f"评教轮次：{rnd.title}（{rnd.code}；{rnd.window}）")

        targets = [t for t in self.targets(rnd) if not t.done]
        if only:
            needles = [str(n).strip() for n in only if str(n).strip()]
            if needles:
                targets = [t for t in targets
                           if any(n in t.course_name or n in t.teacher_name for n in needles)]
        if not targets:
            log("没有待评课程（可能已全部评完）")
            return []

        log(f"待评 {len(targets)} 门，档位={GRADE_BY_CODE.get(RATING_CODES.get(rating, '01'), rating)}"
            f"，请求间隔 {delay:g}s")

        results: list[EvalResult] = []
        for position, target in enumerate(targets, start=1):
            if stop_event is not None and getattr(stop_event, "is_set", lambda: False)():
                log("已请求停止：剩下的课程不再提交")
                break
            try:
                form = self.form(target, rnd)
                plan = form.plan(rating)
                log(f"[{position}/{len(targets)}] {target.label}："
                    f"{len(form.items)} 项、总分 {plan.total:g}")
                result = self.submit(form, plan, dry_run=dry_run)
            except RateLimitedError as exc:
                log(f"[{position}/{len(targets)}] {target.label} 触发限流：{exc}")
                if exc.wait_seconds:
                    log(f"按服务端提示等待 {exc.wait_seconds} 秒后继续")
                    self._sleep(min(exc.wait_seconds, 120))
                results.append(EvalResult(target=target, ok=False,
                                          status="RATE_LIMITED", message=str(exc)))
                if on_result is not None:
                    on_result(results[-1])
                continue
            except SessionExpiredError:
                raise
            except (EvalError, TransportError) as exc:
                log(f"[{position}/{len(targets)}] {target.label} 失败：{exc}")
                results.append(EvalResult(target=target, ok=False,
                                          status="FAILED", message=str(exc)))
                if on_result is not None:
                    on_result(results[-1])
                continue
            results.append(result)
            if on_result is not None:
                on_result(result)
            log(f"[{position}/{len(targets)}] {target.label} → "
                f"{'成功' if result.ok else '失败'}：{result.message}")
            if dry_run:
                continue
            if position < len(targets) and delay > 0:
                self._sleep(delay)

        ok_count = sum(1 for item in results if item.ok)
        log(f"评教完成：{ok_count}/{len(results)} 门成功")
        return results


__all__ = [
    "EVAL_MENUCODE",
    "EVAL_TABLE_ID",
    "EvalError",
    "EvalForm",
    "EvalItem",
    "EvalOption",
    "EvalPlan",
    "EvalResult",
    "EvalRound",
    "EvalTarget",
    "GRADE_BY_CODE",
    "GRADE_LABELS",
    "PingjiaoAdapter",
    "RATING_CODES",
    "RateLimitedError",
    "parse_form",
    "parse_round",
    "parse_targets",
]
