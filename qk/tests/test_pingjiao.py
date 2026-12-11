"""评教模块的离线用例：解析、提交参数、mock 端到端、失败语义。

三层结构，和 ``test_adapters.py`` 的做法保持一致：

* **纯解析**：喂真实形状的 HTML 片段（隐藏域 + ``zbSize``/``zbmb`` + 每指标 4 档 radio），
  不联网、不需要 mock 服务；
* **提交参数**：``EvalForm.plan()`` 生成的 body 必须能直接当 POST 表单用
  （``commitZB`` 逐项拼接、``totalcj``、``zbSize`` 都是服务端要的）；
* **mock 端到端**：会话 → 轮次 → 待评列表 → 表单 → 提交，并覆盖
  「没有轮次」「已评跳过」「频率锁」「提交失败」四种语义。

全部离线，不访问任何真实主机。
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from qk.adapters.pingjiao import (
    RATING_CODES,
    EvalError,
    EvalTarget,
    PingjiaoAdapter,
    RateLimitedError,
    parse_form,
    parse_round,
    parse_targets,
)
from qk.mockserver import MockConfig
from qk.net import QkSession

from .conftest import MOCK_PASSWORD, MOCK_STUDENT_ID

TGT = "TGT-pingjiao-1"


# ---------------------------------------------------------------------------
# HTML 片段：``_target_row`` 是单引号变体，``_target_row_real`` 照抄真实响应
# （双引号包 JSON + 转义内层引号 + ``parent.jxpj``）——两种写法都必须能解析
# ---------------------------------------------------------------------------

def _round_html(**payload: Any) -> str:
    data = {
        "lcdm": "2026001",
        "lcqc": "2026-2027学年第一学期期中评教",
        "qsrq": "2026-11-23 00:00",
        "jsrq": "2026-12-11 00:00",
        "sfkpsj": "1",
        "sfzbpj": "1",
        "sfwjpj": "0",
        "pjfsbz": "0",
        "qyxjkc": "",
    }
    data.update(payload)
    encoded = json.dumps(data, ensure_ascii=False)
    return ("<select id='pjlc' name='pjlc'>"
            f"<option value='{encoded}'>2026-2027学年第一学期期中评教</option>"
            "</select>")


def _target_row(payload: dict[str, Any], label: str = "评价") -> str:
    encoded = json.dumps(payload, ensure_ascii=False).replace("'", "&#39;")
    return ("<tr><td>%s</td><td>%s</td><td>%s</td><td>3.0</td><td>2026-2027-1</td>"
            "<td><a href='#' onclick=\"jxpj('%s','0')\">%s</a></td></tr>"
            % (payload.get("xm", ""), payload.get("kcmc", ""), payload.get("kcdm", ""),
               encoded, label))


def _target_row_real(payload: dict[str, Any], label: str = "评价") -> str:
    """照抄真实响应：``parent.jxpj("{\\"xn\\":\\"2026\\",...}","0")``。"""
    escaped = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace(
        '"', '\\"')
    return ("<td id='tr0_wjdc' name='wjdc' align='center' >"
            "<a href='javascript:void(0)' onclick='parent.jxpj(\""
            + escaped + "\",\"0\")'>" + label + "</a></td>")


_PAYLOAD_A = {
    "xm": "张老师", "kcmc": "高等数学（上）", "kcdm": "01000001", "xf": "3.0",
    "pjlb_m": "01", "skbjdm": "PJXB001", "yhdm": "20230001",
    "zbmb_m": "013", "pjlc": "2026001", "pjzt_m": "20",
}
_PAYLOAD_B = dict(_PAYLOAD_A, xm="李老师", kcmc="大学英语Ⅰ", kcdm="01000002")

#: 2 个指标、每指标 4 档；``zbSize``/``zbmb`` 走 ``id``，其余走 ``name``（同真实页面）
_FORM_HTML = (
    "<form id='wspjZbpjWjdcForm'>"
    "<input type='hidden' id='zbSize' value='2'/>"
    "<input type='hidden' id='zbmb' value='013'/>"
    "<input type='hidden' name='wspjZbpjWjdcForm.pjlc_m' value='2026001'/>"
    "<input type='hidden' name='wspjZbpjWjdcForm.commitZB' value=''/>"
    "<input type='hidden' name='wspjZbpjWjdcForm.zbmb_m' value='013'/>"
    "<input type='text' name='notHidden' value='x'/>"
    "<td id='pjxx0'>1、教学态度</td>"
    "<input type='radio' name='cj0' value='9.5@ZB01@01'/>"
    "<input type='radio' name='cj0' value='8@ZB01@02'/>"
    "<input type='radio' name='cj0' value='6@ZB01@03'/>"
    "<input type='radio' name='cj0' value='4@ZB01@04'/>"
    "<td id='pjxx1'>2、教学内容</td>"
    "<input type='radio' name='cj1' value='9.5@ZB02@01'/>"
    "<input type='radio' name='cj1' value='8@ZB02@02'/>"
    "<input type='radio' name='cj1' value='6@ZB02@03'/>"
    "<input type='radio' name='cj1' value='4@ZB02@04'/>"
    "</form>"
)


def _target(**overrides: Any) -> EvalTarget:
    payload = dict(_PAYLOAD_A)
    payload.update(overrides)
    return EvalTarget(
        teacher_name=str(payload["xm"]), course_name=str(payload["kcmc"]),
        course_code=str(payload["kcdm"]), template=str(payload["zbmb_m"]),
        payload=payload,
    )


# ---------------------------------------------------------------------------
# 1. 纯解析
# ---------------------------------------------------------------------------

def test_parse_round_reads_option_json() -> None:
    """轮次信息藏在 ``<option value='{json}'>`` 里——这是实测确认的契约。"""
    rnd = parse_round(_round_html())
    assert rnd is not None
    assert rnd.code == "2026001"
    assert rnd.open is True
    assert rnd.indicator is True
    assert rnd.questionnaire is False
    assert rnd.window == "2026-11-23 00:00 ~ 2026-12-11 00:00"
    assert "期中评教" in rnd.title


def test_parse_round_returns_none_when_no_round_open() -> None:
    """没开评教时服务端只给个空 select，必须返回 None 而不是抛异常。"""
    assert parse_round("<select id='pjlc'></select>") is None
    assert parse_round("") is None


def test_parse_round_skips_broken_json_and_takes_next() -> None:
    """坏 JSON 的 option 要跳过，不能因此丢掉后面正常的轮次。"""
    html = ("<select id='pjlc'>"
            "<option value='{not-json}'>坏数据</option>"
            + _round_html().split("<select id='pjlc' name='pjlc'>", 1)[1].split("</select>")[0]
            + "</select>")
    rnd = parse_round(html)
    assert rnd is not None and rnd.code == "2026001"


def test_parse_targets_marks_done_by_action_label() -> None:
    """「操作」列文字是**唯一**的已评判据：``评价``=待评、``查看``=已评。"""
    html = "<table><tbody>" + _target_row(_PAYLOAD_A) + _target_row(_PAYLOAD_B, "查看") + "</tbody></table>"
    targets = parse_targets(html)
    assert len(targets) == 2
    assert targets[0].done is False
    assert targets[0].course_name == "高等数学（上）"
    assert targets[0].teacher_name == "张老师"
    assert targets[0].credits == 3.0
    assert targets[0].class_id == "PJXB001"
    assert targets[0].template == "013"
    assert targets[1].done is True
    # payload 原样留在 raw 里：``form()`` 直接拿它当 query
    assert targets[0].payload["pjlc"] == "2026001"


def test_parse_targets_ignores_rows_without_jxpj_call() -> None:
    """没有 ``jxpj(...)`` 的链接（比如页脚「首页」）不能被当成课程。"""
    html = ("<table><tbody>" + _target_row(_PAYLOAD_A)
            + "<tr><td colspan='6'><a href='#'>首页</a></td></tr></tbody></table>")
    assert len(parse_targets(html)) == 1


def test_parse_targets_accepts_real_double_quoted_shape() -> None:
    """真实页面是 ``parent.jxpj("{\\"xn\\":...}","0")``：双引号包 JSON、内层转义。

    2026-12-11 用真实响应复现的 bug：页面里有 11 个 ``jxpj(``，但旧正则只认
    单引号写法，一行都匹配不上 → 解析结果为空 → GUI 显示「0 门待评」。
    """
    html = ("<table><tbody><tr>" + _target_row_real(_PAYLOAD_A)
            + "</tr><tr>" + _target_row_real(_PAYLOAD_B, "查看") + "</tr></tbody></table>")
    targets = parse_targets(html)
    assert [t.course_name for t in targets] == ["高等数学（上）", "大学英语Ⅰ"]
    assert [t.done for t in targets] == [False, True]
    assert targets[0].teacher_name == "张老师"
    assert targets[0].payload["pjlc"] == "2026001"


def test_parse_targets_accepts_unquoted_mode_argument() -> None:
    """``jxpj('{...}',0)``（mode 没加引号）也不能哑掉。"""
    encoded = json.dumps(_PAYLOAD_A, ensure_ascii=False)
    html = ("<tr><td><a href='#' onclick=\"jxpj('%s',0)\">评价</a></td></tr>" % encoded)
    targets = parse_targets(html)
    assert len(targets) == 1 and targets[0].course_name == "高等数学（上）"


def test_parse_form_reads_hidden_fields_and_options() -> None:
    """``zbSize``/``zbmb``/隐藏域/四档分值都要原样读出来。"""
    form = parse_form(_FORM_HTML, _target(), round_code="2026001")
    assert form.size == 2
    assert form.template == "013"
    assert form.round_code == "2026001"
    assert form.hidden["wspjZbpjWjdcForm.pjlc_m"] == "2026001"
    assert "notHidden" not in form.hidden  # 只看 type=hidden

    assert len(form.items) == 2
    first = form.items[0]
    assert first.title == "教学态度"          # 「1、」前缀要剥掉
    assert first.max_score == 9.5
    assert first.best().grade == "01"
    assert first.pick("03").score == 6.0
    assert [opt.grade for opt in first.options] == ["01", "02", "03", "04"]
    assert form.max_total == 19.0


def test_parse_form_falls_back_to_generic_title_when_cell_missing() -> None:
    """标题缺失**绝不影响**提交：退化成「指标N」即可。"""
    form = parse_form(_FORM_HTML.replace("<td id='pjxx0'>1、教学态度</td>", ""), _target())
    assert form.items[0].title == "指标1"


def test_parse_form_without_radios_has_no_items() -> None:
    """已评过的课程再打开表单会没有 radio，这里必须安静返回空 items。"""
    form = parse_form("<input type='hidden' id='zbSize' value='0'/>", _target())
    assert form.items == ()
    assert form.max_total == 0.0


# ---------------------------------------------------------------------------
# 2. 提交参数
# ---------------------------------------------------------------------------

def test_plan_best_grade_builds_submittable_body() -> None:
    """``plan()`` 的 body 要能**直接**当 POST 表单发给 save.action。"""
    form = parse_form(_FORM_HTML, _target(), round_code="2026001")
    plan = form.plan("best")

    assert plan.total == 19.0
    assert plan.commit_zb == "9.5@ZB01@01;9.5@ZB02@01;"
    assert plan.body["cj0"] == "9.5@ZB01@01"
    assert plan.body["cj1"] == "9.5@ZB02@01"
    assert plan.body["totalcj"] == "19"
    assert plan.body["zbSize"] == "2"
    assert plan.body["zbmb"] == "013"
    # 页面自带同名隐藏域 → 原地填，不另起一份
    assert plan.body["wspjZbpjWjdcForm.commitZB"] == plan.commit_zb
    assert "commitZB" not in plan.body


def test_plan_picks_requested_grade() -> None:
    form = parse_form(_FORM_HTML, _target())
    assert form.plan("good").total == 16.0
    assert form.plan("pass").total == 12.0
    assert all(v.endswith("@03") for k, v in form.plan("pass").picks.items())


def test_plan_unknown_rating_falls_back_to_best() -> None:
    """档位写错不该炸：``RATING_CODES`` 查不到就按最高档处理。"""
    form = parse_form(_FORM_HTML, _target())
    assert form.plan("不存在的档").total == form.plan("best").total
    assert set(RATING_CODES) == {"best", "good", "pass"}


def test_plan_supplies_prefixed_names_when_page_has_no_hidden_field() -> None:
    """页面若没给 ``commitZB`` 隐藏域，就补带前缀的名字（服务端两种都认）。"""
    html = _FORM_HTML.replace(
        "<input type='hidden' name='wspjZbpjWjdcForm.commitZB' value=''/>", "")
    plan = parse_form(html, _target()).plan("best")
    assert plan.body["wspjZbpjWjdcForm.commitZB"] == plan.commit_zb
    assert "commitZB" not in plan.body


# ---------------------------------------------------------------------------
# 3. mock 端到端
# ---------------------------------------------------------------------------

def _kingosoft_config(config: Any, base_url: str) -> Any:
    """把配置指到 mock 的青果契约上（同 ``test_adapters._kingosoft_config``）。"""
    config.jwgl.platform = "kingosoft"
    config.jwgl.kingosoft_base_url = base_url.rstrip("/")
    config.jwgl.cas_service = f"{base_url.rstrip('/')}/caslogin"
    config.jwgl.course_list_path = ""
    config.jwgl.select_path = ""
    config.jwgl.drop_path = ""
    config.jwgl.selected_list_path = ""
    return config


def _build_adapter(server: Any, config_factory: Any) -> PingjiaoAdapter:
    """造一个已拿到教务会话的评教适配器（凭 CASTGC 换票，与真实链路同形）。"""
    config = _kingosoft_config(config_factory(server.base_url), server.base_url)
    with server.state.lock:
        server.state.tgt_users[TGT] = config.creds.student_id
    session = QkSession.from_config(config)
    jar = getattr(session.transport, "_session", None)
    assert jar is not None
    jar.cookies.set("CASTGC", TGT, domain="127.0.0.1", path="/")
    adapter = PingjiaoAdapter(config, session, sleep=lambda _seconds: None)
    adapter.ensure_session()
    return adapter


@pytest.fixture
def pj(make_mock_server: Any, config_factory: Any) -> tuple[PingjiaoAdapter, Any]:
    server = make_mock_server(MockConfig.default(
        student_id=MOCK_STUDENT_ID, password=MOCK_PASSWORD))
    return _build_adapter(server, config_factory), server


def test_pingjiao_adapter_end_to_end_against_mock(
        pj: tuple[PingjiaoAdapter, Any]) -> None:
    """会话 → 轮次 → 待评 → 表单 → 演练 → 真提交，全链路走一遍。"""
    adapter, server = pj

    rnd = adapter.round()
    assert rnd is not None and rnd.code == "2026001" and rnd.open

    targets = adapter.targets(rnd)
    assert [t.course_name for t in targets] == ["高等数学（上）", "大学英语Ⅰ", "程序设计基础"]
    assert all(not t.done for t in targets)

    target = targets[0]
    form = adapter.form(target, rnd)
    assert form.size == len(form.items) > 0

    prev = form.plan("best")
    dry = adapter.submit(form, prev, dry_run=True)
    assert dry.ok is True and dry.status == "DRY_RUN"
    assert dry.total == form.max_total
    # 演练**绝对不能**写库：提交次数与已评集合都不能动
    assert server.state.pingjiao_saves == 0
    assert server.state.pingjiao_saved == []

    real = adapter.submit(form, prev)
    assert real.ok is True, real.message
    assert real.status == "SUCCESS"
    assert real.total == form.max_total
    assert server.state.pingjiao_saved == [target.course_name]


def test_evaluate_submits_all_pending(pj: tuple[PingjiaoAdapter, Any]) -> None:
    """一键评教：三门全评，每门都真的写进 mock。"""
    adapter, server = pj
    logs: list[str] = []
    results = adapter.evaluate(rating="best", delay=0, log=logs.append)

    assert len(results) == 3
    assert all(item.ok for item in results), [r.message for r in results]
    assert len(server.state.pingjiao_saved) == 3
    assert any("评教完成：3/3" in line for line in logs)


def test_evaluate_skips_already_evaluated(
        make_mock_server: Any, config_factory: Any) -> None:
    """已评课程（操作列显示「查看」）不应被再次提交。"""
    config = MockConfig.default(student_id=MOCK_STUDENT_ID, password=MOCK_PASSWORD)
    server = make_mock_server(replace(config, pingjiao_done=("大学英语Ⅰ",)))
    adapter = _build_adapter(server, config_factory)

    rnd = adapter.round()
    assert rnd is not None
    targets = adapter.targets(rnd)
    assert len(targets) == 3
    assert [t.done for t in targets] == [False, True, False]

    results = adapter.evaluate(delay=0, log=lambda _m: None)
    assert len(results) == 2
    assert [r.target.course_name for r in results] == ["高等数学（上）", "程序设计基础"]
    # 已评的那门**没有被再次写**：只发生 2 次提交，且它只出现一次
    assert server.state.pingjiao_saves == 2
    assert server.state.pingjiao_saved.count("大学英语Ⅰ") == 1
    assert len(server.state.pingjiao_saved) == 3


def test_evaluate_returns_empty_without_open_round(
        make_mock_server: Any, config_factory: Any) -> None:
    """没有评教任务时必须安静返回空列表（不是报错）。"""
    config = MockConfig.default(student_id=MOCK_STUDENT_ID, password=MOCK_PASSWORD)
    server = make_mock_server(replace(config, pingjiao_open=False))
    adapter = _build_adapter(server, config_factory)

    assert adapter.round() is None
    logs: list[str] = []
    assert adapter.evaluate(delay=0, log=logs.append) == []
    assert any("没有评教任务" in line for line in logs)


def test_rate_limit_surfaces_wait_seconds(
        make_mock_server: Any, config_factory: Any) -> None:
    """服务端的频率锁是 HTTP 200 错误页，必须解析出「还有X分Y秒」。"""
    config = MockConfig.default(student_id=MOCK_STUDENT_ID, password=MOCK_PASSWORD)
    server = make_mock_server(replace(config, pingjiao_rate_limit_after=1))
    adapter = _build_adapter(server, config_factory)

    rnd = adapter.round()
    assert rnd is not None
    target = adapter.targets(rnd)[0]
    form = adapter.form(target, rnd)
    plan = form.plan("best")

    assert adapter.submit(form, plan).ok is True
    with pytest.raises(RateLimitedError) as caught:
        adapter.submit(form, plan)
    assert caught.value.wait_seconds == 50
    assert "限流" in str(caught.value)


def test_evaluate_survives_rate_limit_and_keeps_going(
        make_mock_server: Any, config_factory: Any) -> None:
    """某门被限流 → 记一条 RATE_LIMITED 并继续，不中断整批。"""
    config = MockConfig.default(student_id=MOCK_STUDENT_ID, password=MOCK_PASSWORD)
    server = make_mock_server(replace(config, pingjiao_rate_limit_after=1))
    adapter = _build_adapter(server, config_factory)

    results = adapter.evaluate(delay=0, log=lambda _m: None)
    assert results
    assert any(item.status == "RATE_LIMITED" for item in results)
    assert len(server.state.pingjiao_saved) == 1


def test_save_failure_is_reported_not_raised(pj: tuple[PingjiaoAdapter, Any]) -> None:
    """服务端判「评分项不能为空」时，应回 ``ok=False`` 而不是抛异常。"""
    adapter, _server = pj
    rnd = adapter.round()
    assert rnd is not None
    form = adapter.form(adapter.targets(rnd)[0], rnd)

    broken = type(form.plan("best"))(body={"cj0": "9.5@ZB01@01"}, picks={},
                                     total=0.0, commit_zb="")
    result = adapter.submit(form, broken)
    assert result.ok is False
    assert result.status == "FAILED"
    assert "评分项" in result.message


def test_evaluate_honors_only_filter(pj: tuple[PingjiaoAdapter, Any]) -> None:
    """``only`` 按课程名/教师名子串筛选，方便逐门核对。"""
    adapter, server = pj
    results = adapter.evaluate(delay=0, only=["英语"], log=lambda _m: None)
    assert [r.target.course_name for r in results] == ["大学英语Ⅰ"]
    assert list(server.state.pingjiao_saved) == ["大学英语Ⅰ"]


def test_targets_fails_loudly_when_rows_exist_but_parse_to_zero(
    pj: tuple[PingjiaoAdapter, Any], monkeypatch: Any,
) -> None:
    """页面里有 ``jxpj`` 链接却解析出 0 行时，必须报错而不是静默「0 门待评」。

    这是 2026-12-11 那次事故的护栏：格式一变，旧正则静默返回空列表，
    GUI 就显示「0 门待评」，看上去像「已经全评完了」，实际一门都没读到。
    """
    import qk.adapters.pingjiao as mod

    adapter, _server = pj
    rnd = adapter.round()
    assert rnd is not None

    monkeypatch.setattr(mod, "parse_targets", lambda _html: [])
    with pytest.raises(EvalError) as excinfo:
        adapter.targets(rnd)
    assert "解析为 0 行" in str(excinfo.value)


def test_targets_returns_empty_when_page_really_has_no_pending(
    pj: tuple[PingjiaoAdapter, Any], monkeypatch: Any,
) -> None:
    """真的没有待评（页面一个 ``jxpj`` 都没有）时返回空列表，不能误报。"""
    import qk.adapters.pingjiao as mod

    adapter, _server = pj
    rnd = adapter.round()
    assert rnd is not None

    monkeypatch.setattr(mod, "parse_targets", lambda _html: [])
    monkeypatch.setattr(mod, "_JXPJ_CALL", "no-such-marker")
    assert adapter.targets(rnd) == []

