"""qk 图形界面（PyQt6，**可选依赖**）。

设计要点
--------

* **延迟导入**：本模块顶层不导入 PyQt，只有 :func:`run_gui` 与 :class:`MainWindow`
  内部才通过 :func:`load_qt` 导入。因此没装 PyQt6 时 CLI、既有用例与 ``import qk.gui``
  都不会失败；``python -m qk gui`` 会给出 ``pip install PyQt6`` 的可操作提示。
* **网络操作一律在后台线程**：登录/查询/抢课都交给 :class:`TaskWorker`（``QThread``）
  执行，主线程只更新控件——界面不会因为一次慢查询而卡死，运行中也能点「停止」。
* **安全边界**：演练（dry-run）不发任何网络请求；点「真实提交」必须先经过二次确认
  弹窗，取消则不发出任何写请求。界面**不提供退课入口**，也不展示未确认的「已选列表」。

界面分五区（见 :meth:`MainWindow._build_ui`）：① 登录与会话 ② 课程查询 ③ 抢课目标
④ 抢课控制 ⑤ 运行日志。
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Sequence

from .adapters.base import AdapterError, filter_excluded_attrs
from .adapters.cas import CasLoginAdapter
from .adapters.jwgl import build_course_adapter
from .adapters.pingjiao import (
    GRADE_BY_CODE,
    RATING_CODES,
    EvalError,
    PingjiaoAdapter,
)
from .adapters.wechat import WeChatQrLoginAdapter
from .config import AppConfig, ConfigError, CourseTarget, load_config
from .grabber import Grabber
from .models import CandidateCourse
from .net import QkSession
from .session_store import SessionStore, apply_session

#: 课程表列（**刻意不设容量/余量**：真实青果课程表没有这两列）
COURSE_COLUMNS: tuple[str, ...] = ("教学班号", "课程号", "课程名称", "教师", "学分", "上课时间")
#: 抢课目标列（对应 grab.targets 的三个匹配字段）
TARGET_COLUMNS: tuple[str, ...] = ("课程名", "课程号", "教师")

PIP_COMMAND = "python -m pip install PyQt6"

QT_MISSING_HINT = (
    "图形界面需要可选依赖 PyQt6（命令行功能不需要它）。请先安装：\n"
    f"    {PIP_COMMAND}\n"
    "或：python -m pip install -r requirements-gui.txt"
)

EMPTY_COURSE_HINT = "当前轮次没有可选课程（可用 `python -m qk gui --mock` 离线演示）"

MODE_DRY_RUN = "当前模式：演练（不发网络请求）"
MODE_REAL = "当前模式：真实提交（提交前需二次确认）"


class QtMissingError(RuntimeError):
    """PyQt6 未安装——调用方应把它转成可操作提示，而不是打印堆栈。"""


def load_qt() -> tuple[Any, Any, Any]:
    """导入 PyQt6 并返回 ``(QtCore, QtGui, QtWidgets)``。"""
    try:
        from PyQt6 import QtCore, QtGui, QtWidgets
    except ImportError as exc:  # pragma: no cover - 取决于环境
        raise QtMissingError(QT_MISSING_HINT) from exc
    return QtCore, QtGui, QtWidgets


# --------------------------------------------------------------------------
# 后台线程
# --------------------------------------------------------------------------


def build_worker_class() -> type:
    """构造 ``TaskWorker`` 类（QThread 子类；信号在运行时绑定）。"""
    QtCore, _QtGui, _QtWidgets = load_qt()

    class TaskWorker(QtCore.QThread):  # type: ignore[misc, valid-type]
        """在**后台线程**里跑一个函数，把日志/结果/错误通过信号送回主线程。"""

        log = QtCore.pyqtSignal(str)
        qr = QtCore.pyqtSignal(bytes)
        done = QtCore.pyqtSignal(object)
        failed = QtCore.pyqtSignal(str)
        cancelled = QtCore.pyqtSignal()

        def __init__(self, fn: Callable[[Callable[[str], None]], Any],
                     parent: Any = None, name: str = "任务") -> None:
            super().__init__(parent)
            self._fn = fn
            self.task_name = name
            #: 实际执行该函数的线程 id（供「网络操作不在主线程」的断言使用）
            self.thread_id: int | None = None
            #: 置位后，长循环应在下一轮自行退出
            self.stop_event = threading.Event()

        def run(self) -> None:  # noqa: D102 - QThread 约定
            self.thread_id = threading.get_ident()
            self.log.emit(f"[{self.task_name}] 开始（后台线程 {self.thread_id}）")
            try:
                result = self._fn(self.log.emit)
            except Exception as exc:  # noqa: BLE001 - 统一转成界面提示
                self.failed.emit(f"{type(exc).__name__}: {exc}")
                return
            if self.stop_event.is_set():
                self.cancelled.emit()
                return
            self.done.emit(result)

        # 允许业务函数以关键字形式拿到取消标志与「发二维码」能力；
        # **按函数签名传参**：只接受 log 的调用方不该被迫接收 stop_event/emit_qr。
        def bind_helpers(self, fn: Callable[..., Any]) -> Callable[[Callable[[str], None]], Any]:
            import inspect

            parameters = inspect.signature(fn).parameters
            accepts_any = any(
                item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()
            )

            def runner(log: Callable[[str], None]) -> Any:
                kwargs: dict[str, Any] = {"log": log}
                if accepts_any or "stop_event" in parameters:
                    kwargs["stop_event"] = self.stop_event
                if accepts_any or "emit_qr" in parameters:
                    kwargs["emit_qr"] = self.qr.emit
                return fn(**kwargs)

            return runner

    return TaskWorker


_WORKER_CLASS: type | None = None


def worker_class() -> type:
    global _WORKER_CLASS
    if _WORKER_CLASS is None:
        _WORKER_CLASS = build_worker_class()
    return _WORKER_CLASS


# --------------------------------------------------------------------------
# 业务后端（与 Qt 无关，便于单独测试）
# --------------------------------------------------------------------------


class GuiBackend:
    """界面用到的业务动作：会话、查询、抢课（全部复用既有模块，不重写逻辑）。"""

    def __init__(self, config: AppConfig, log: Callable[[str], None] = print, *,
                 mock: bool = False) -> None:
        self.config = config
        self.log = log
        self.session: QkSession = QkSession.from_config(config)
        self.store: SessionStore = SessionStore(config.session.path, config.session.max_age_hours)
        #: 是否为 ``--mock`` 离线演示。为 True 时**绝不把会话写进** ``session.path``：
        #: mock 会话的 service_url 指向 127.0.0.1，写进去会覆盖掉用户真实的 CASTGC 会话
        #: （实测发生过：在演示界面扫码一次，真实会话就被 mock 会话顶掉了）。
        self.mock = mock
        #: 各条网络路径**实际执行所在的线程 id**（供「不在主线程」的取证；只记录 id，不含敏感值）
        self.thread_trace: dict[str, list[int]] = {
            "login": [], "query": [], "grab": [], "pingjiao": []}

    def _trace(self, kind: str) -> int:
        current = threading.get_ident()
        self.thread_trace.setdefault(kind, []).append(current)
        return current

    # ------------------------------------------------------------ 会话
    def session_view(self) -> dict[str, Any]:
        """返回缓存会话的脱敏信息（不含 Cookie 值）。"""
        cached, reason = self.store.load_usable()
        if cached is None:
            return {"ok": False, "reason": reason}
        return {"ok": True, "view": cached.redacted(), "cached": cached}

    def use_cached_session(self) -> dict[str, Any]:
        """把缓存会话注入底层会话对象。"""
        info = self.session_view()
        if not info["ok"]:
            return info
        note = apply_session(self.session, info["cached"])
        info["note"] = note
        return info

    def clear_session(self) -> str:
        path = Path(self.store.path)
        existed = path.exists()
        if existed:
            path.unlink()
        return f"已清除会话缓存 {path}" if existed else f"会话缓存本就不存在（{path}）"

    def qr_login(self, *, log: Callable[[str], None], emit_qr: Callable[[bytes], None],
                 stop_event: threading.Event) -> dict[str, Any]:
        """扫码登录并把会话落盘（在工作线程里执行）。"""
        self._trace("login")
        adapter = WeChatQrLoginAdapter(self.config, self.session)

        def on_qrcode(challenge: Any) -> None:
            if challenge.image:
                emit_qr(challenge.image)
                log(f"二维码已生成（uuid 前缀 {challenge.uuid[:8]}…），请用微信扫一扫")
            else:  # pragma: no cover - 平台没有返回图片内容时
                log(f"二维码内容（非图片）：{challenge.content[:48]}")

        def on_status(outcome: Any) -> None:
            log(f"扫码状态：{outcome.state}（{outcome.message}）")

        info = adapter.login(on_qrcode=on_qrcode, on_status=on_status)
        if not info.ok:
            return {"ok": False, "message": info.message}
        if self.mock:
            # 离线演示：只把会话留在内存里，不落盘，避免覆盖用户真实的会话文件
            log("离线演示模式：会话仅保留在内存中，未写入 "
                f"{self.config.session.path}（以免覆盖你的真实会话）。")
            return {"ok": True, "student_id": info.student_id, "view": {}, "saved": False}
        view = self.store.save(info.cookies, student_id=info.student_id,
                               service_url=self.config.cas.service, source="wechat")
        redacted = view.redacted()
        log(f"会话已保存：{redacted['saved_at']} 保存、{redacted['expires_at']} 过期")
        return {"ok": True, "student_id": info.student_id, "view": redacted, "saved": True}

    # ------------------------------------------------------------ 账号密码登录
    def fetch_captcha(self, *, log: Callable[[str], None]) -> dict[str, Any]:
        """取一张图片验证码（在工作线程里执行）。

        返回 ``{ok, uid, image, message}``：``image`` 是 PNG 原始字节，
        由界面解成 QPixmap 显示；``uid`` 必须随登录一起回传。
        """
        self._trace("captcha")
        adapter = CasLoginAdapter(self.config, self.session)
        try:
            uid, image = adapter.fetch_captcha()
        except (AdapterError, ValueError) as exc:
            return {"ok": False, "message": f"取验证码失败：{exc}"}
        log(f"已获取验证码（uid {uid[:8]}…）—— 图片里是一道算术题，把结果填进「验证码」框")
        return {"ok": True, "uid": uid, "image": image}

    def password_login(self, username: str, password: str, captcha_code: str, *,
                       captcha_uid: str, log: Callable[[str], None]) -> dict[str, Any]:
        """账号密码 + 图片验证码登录，并把会话落盘（在工作线程里执行）。

        密码在适配器里用 RSA 加密后提交（见 ``qk.adapters.cas_rsa``）；
        本方法**不记录密码**，日志里只出现账号。
        """
        self._trace("login")
        adapter = CasLoginAdapter(self.config, self.session)
        try:
            info = adapter.login_with_password(
                username, password, captcha_code, captcha_uid=captcha_uid)
        except AdapterError as exc:
            return {"ok": False, "message": str(exc)}
        if not info.ok:
            return {"ok": False, "message": info.message}
        if self.mock:
            log("离线演示模式：会话仅保留在内存中，未写入磁盘。")
            return {"ok": True, "student_id": info.student_id, "view": {}, "saved": False}
        view = self.store.save(info.cookies, student_id=info.student_id,
                               service_url=self.config.cas.service, source="password")
        redacted = view.redacted()
        log(f"会话已保存：{redacted['saved_at']} 保存、{redacted['expires_at']} 过期")
        return {"ok": True, "student_id": info.student_id, "view": redacted, "saved": True}

    # ------------------------------------------------------------ 查询
    def save_exclude_patterns(self, patterns: Sequence[str]) -> str:
        """把排除条件写进当前配置文件（``config.config_path``）。

        安全约定：
        1. 只在 ``config.yaml`` 这类 YAML 文件上写；**没有配置文件时返回空串**，
           由调用方提示「仅本次运行有效」，绝不擅自新建文件或改动默认值来源；
        2. 先在内存里做一次「转储 → 重新加载」往返校验：若转储结果无法被
           ``load_config`` 正常读回（例如丢了 jwgl 小节），就**中止写入**，
           而不是把一份坏配置落盘；
        3. 丢失注释会给出明确警告 —— PyYAML 会抹掉 YAML 注释，作业级工具的配置
           文件通常带大量说明，静默清空是不可接受的。
        """
        path = str(getattr(self.config, "config_path", "") or "")
        if not path or not Path(path).is_file():
            return ""
        if Path(path).suffix.lower() not in (".yaml", ".yml"):
            raise ConfigError(f"只支持写 YAML 配置文件，当前是 {Path(path).suffix or '（无扩展名）'}")

        import yaml

        original = Path(path).read_text(encoding="utf-8")
        try:
            data = yaml.safe_load(original) or {}
        except yaml.YAMLError as exc:
            raise ConfigError(f"配置文件无法解析，未做修改：{exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError("配置文件顶层不是键值表，未做修改")

        cleaned = [str(p).strip() for p in (patterns or []) if str(p).strip()]
        # 必须已有 jwgl 小节才写：若用 setdefault 新建一个空小节，重新加载时该小节
        # 会**覆盖内置默认值**（platform 回落成 auto），把青果适配器弄丢。
        section = data.get("jwgl")
        if not isinstance(section, dict):
            raise ConfigError(
                "配置文件里没有 jwgl 小节，写入会覆盖内置默认值（platform 会回落成 auto），"
                f"已中止。请先把 jwgl 小节（可参考 config.example.yaml）补进 {Path(path).name}"
            )
        section["exclude_course_attrs"] = cleaned

        # ---- 往返校验：转储结果必须能被正常读回，且关键小节还在 ----
        dumped = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)
        probe_dir = Path(tempfile.mkdtemp(prefix="qk-cfg-probe-"))
        probe_path = probe_dir / "config.yaml"
        probe_path.write_text(dumped, encoding="utf-8")
        try:
            probe = load_config(probe_path, environ={}, workspace=probe_dir)
        except ConfigError as exc:
            raise ConfigError(f"写入前的往返校验失败，未做修改：{exc}") from exc
        finally:
            shutil.rmtree(probe_dir, ignore_errors=True)
        if list(probe.jwgl.exclude_course_attrs) != cleaned:
            raise ConfigError("写入前的往返校验不一致，未做修改")

        # ---- 原子写入（临时文件 + replace），避免中途失败留下半个文件 ----
        target = Path(path)
        backup = target.with_suffix(target.suffix + ".bak")
        backup.write_text(original, encoding="utf-8")
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(dumped, encoding="utf-8")
        tmp.replace(target)

        if "#" in original and "#" not in dumped:
            self.log("注意：写入时 PyYAML 抹掉了 config.yaml 里的注释"
                     f"（原文件已备份到 {backup.name}，需要可自行合并）")
        # 同步内存里的配置，避免界面与文件不一致
        self.config.jwgl.exclude_course_attrs = list(cleaned)
        return str(target)

    def fetch_courses(self, keyword: str, *, log: Callable[[str], None],
                      excluded_attrs: Sequence[str] | None = None,
                      ) -> list[CandidateCourse]:
        """查询候选课程（复用真实青果/通用适配器）。

        ``excluded_attrs`` 是界面上现选的排除项，与配置里的
        ``jwgl.exclude_course_attrs`` **叠加**（适配器已应用过配置项）。
        """
        self._trace("query")
        info = self.use_cached_session()
        if not info["ok"]:
            raise AdapterError(
                f"需要先有可用会话（{info['reason']}）。请先点「扫码登录」保存会话。"
            )
        log(f"已复用缓存会话：{info.get('note', '')}")
        adapter = build_course_adapter(self.config, self.session)
        courses = list(adapter.fetch_candidates(keyword))
        before = len(courses)
        ui_patterns = [p for p in (excluded_attrs or []) if str(p).strip()]
        if ui_patterns:
            courses = filter_excluded_attrs(courses, ui_patterns)
            log(f"界面排除条件 {'、'.join(ui_patterns)}：滤掉 {before - len(courses)} 门")
        log(f"查询完成：{len(courses)} 门课程")
        return courses

    # ------------------------------------------------------------ 抢课
    def make_grabber(self, targets: Sequence[CourseTarget], *, log: Callable[[str], None],
                     stop_event: threading.Event) -> Grabber:
        """组装编排器：复用会话登录 + 真实课程适配器；日志走界面，且可被「停止」打断。"""
        from .cli import CachedSessionLogin

        self._trace("grab")
        info = self.use_cached_session()
        if not info["ok"]:
            raise AdapterError(
                f"需要先有可用会话（{info['reason']}）。请先点「扫码登录」保存会话。"
            )
        cached = info["cached"]
        self.config.grab.targets = list(targets)

        def _traced_log(message: str) -> None:
            # Grabber 的每一条日志（含进入循环、匹配目标、提交写请求前后）都在这里留痕
            self._trace("grab")
            log(message)

        def _sleep(seconds: float) -> None:
            # 用 stop_event 代替无条件休眠：点「停止」后能很快退出
            self._trace("grab")
            if stop_event.wait(min(seconds, 1.0)):
                raise AdapterError("已停止：用户点了「停止」")
            remaining = seconds - min(seconds, 1.0)
            while remaining > 0:
                if stop_event.wait(min(remaining, 1.0)):
                    raise AdapterError("已停止：用户点了「停止」")
                remaining -= 1.0

        return Grabber(
            self.config,
            login_adapter=CachedSessionLogin(self.config, self.session, cached),
            course_adapter=build_course_adapter(self.config, self.session),
            sleep=_sleep,
            logger=_traced_log,
        )

    # ------------------------------------------------------------ 评教
    def make_pingjiao(self, *, log: Callable[[str], None],
                      stop_event: threading.Event | None = None) -> PingjiaoAdapter:
        """组装评教适配器：复用缓存会话，并顺带建立评教模块的菜单上下文。"""
        self._trace("pingjiao")
        info = self.use_cached_session()
        if not info["ok"]:
            raise AdapterError(
                f"需要先有可用会话（{info['reason']}）。请先点「扫码登录」保存会话。"
            )
        log(f"已复用缓存会话：{info.get('note', '')}")

        def _traced_log(message: str) -> None:
            self._trace("pingjiao")
            log(message)

        def _sleep(seconds: float) -> None:
            """可被「停止」打断的等待：评教的请求间隔动辄 8~10 秒。"""
            self._trace("pingjiao")
            if stop_event is None:
                time.sleep(seconds)
                return
            remaining = float(seconds)
            while remaining > 0:
                if stop_event.wait(min(remaining, 1.0)):
                    raise EvalError("已停止：用户点了「停止」")
                remaining -= 1.0

        return PingjiaoAdapter(self.config, self.session, sleep=_sleep)

    def pingjiao_evaluate(self, *, log: Callable[[str], None],
                          stop_event: threading.Event | None = None,
                          rating: str = "best", delay: float = 8.0,
                          dry_run: bool = False) -> list[dict[str, Any]]:
        """一键评教，返回逐门结果的字典列表（供界面填表）。"""
        adapter = self.make_pingjiao(log=log, stop_event=stop_event)
        adapter.ensure_session()
        results = adapter.evaluate(
            rating=rating, delay=delay, dry_run=dry_run,
            stop_event=stop_event, log=log,
        )
        return [
            {
                "course_name": item.target.course_name,
                "teacher_name": item.target.teacher_name,
                "ok": bool(item.ok),
                "status": item.status,
                "message": item.message,
                "total": item.total,
            }
            for item in results
        ]

    def pingjiao_preview(self, *, log: Callable[[str], None],
                         stop_event: threading.Event | None = None) -> dict[str, Any]:
        """只读预览：查轮次 + 列待评课程（不发任何写请求）。"""
        adapter = self.make_pingjiao(log=log, stop_event=stop_event)
        rnd = adapter.round()
        if rnd is None:
            return {"round": None, "targets": [], "pending": 0, "note": "当前没有评教轮次"}
        targets = adapter.targets(rnd)
        pending = [t for t in targets if not t.done]
        log(f"轮次 {rnd.title}：待评 {len(pending)} 门 / 共 {len(targets)} 门")
        return {
            "round": rnd.as_dict(),
            "targets": [t.as_dict() for t in targets],
            "pending": len(pending),
            "note": "",
        }


# --------------------------------------------------------------------------
# 主窗口
# --------------------------------------------------------------------------


class MainWindow:
    """主窗口工厂：``MainWindow(...)`` 返回一个 ``QMainWindow`` 实例。"""

    def __new__(cls, config: AppConfig, *, backend: GuiBackend | None = None,
                mock_server: Any = None, log_lines: int = 4000) -> Any:  # noqa: D102
        QtCore, QtGui, QtWidgets = load_qt()

        class _Window(QtWidgets.QMainWindow):  # type: ignore[misc, valid-type]
            """五区主窗口。"""

            def __init__(self) -> None:
                super().__init__()
                # 离屏平台默认没有字体（文字会变方块）；这里补齐，测试直接建窗也受益
                font_dir = prepare_fonts()
                existing_app = QtWidgets.QApplication.instance()
                font_family = apply_ui_font(existing_app, QtGui) if existing_app else ""
                self.setWindowTitle("qk 抢课工具 —— 可视化界面")
                # 五个区都要放得下：二维码(约190) + 课程表 + 目标 + 控制 + 日志。
                # 早期默认 1180x820，五个区的最小高度加起来约 910px，必然有一个被压扁
                # ——被压的恰好是课程表格（实测只剩 ~50px，117 门课看起来「只有一行」）。
                # 后来又反馈「日志窗口太小」，于是**按屏幕可用高度自适应**：
                # 尽量用满屏幕高度，并把多出来的空间给日志区。
                # 上限取 1000 而不是屏幕可用高度（本机 1032）：``resize`` 设的是
                # **客户区**，Windows 还会加约 31px 的标题栏，两者相加必须留在
                # 可用高度内，否则窗口下沿会被任务栏吃掉。
                # 下限取 1200x960 —— 这是先前调好的基准：再小就会把②区课程表格
                # 压到只能显示 1 行（offscreen 平台的虚拟屏幕只有 ~800x600，
                # 若按它自适应会把窗口缩到 760 高，直接触发该回归）。
                screen = QtWidgets.QApplication.primaryScreen()
                avail = screen.availableGeometry() if screen is not None else None
                want_w, want_h = 1280, 1000
                if avail is not None:
                    want_w = min(want_w, max(1200, avail.width() - 40))
                    want_h = min(want_h, max(960, avail.height() - 31))
                self.resize(want_w, want_h)
                self.config = config
                self.backend = backend or GuiBackend(config, log=self.append_log,
                                                     mock=mock_server is not None)
                self.mock_server = mock_server
                self.log_lines = log_lines
                self.workers: list[Any] = []
                self.targets: list[CourseTarget] = list(config.grab.targets)
                self.real_submit_confirmed = False
                self.last_error = ""
                self.font_family = font_family
                self.font_dir = font_dir
                #: 用户手动查询/开始抢课会置位它，让挂起的「登录后自动查询」作废，
                #: 避免自动任务和用户操作抢忙碌态。
                self._auto_query_cancelled = False
                #: 当前这张验证码的 uid（服务端要求随登录回传；换图必须换 uid）
                self._captcha_uid = ""
                #: (课程, 教师) -> 本次运行算出的评教总分。教务系统不回传已评分数，
                #: 只能把自己提交过的记下来，重查时才有数可显示。
                self._pj_scores: dict[tuple[str, str], float] = {}
                self._build_ui()
                self._wire()
                self._queried_once = False
                #: 是否处于「可以安全发起下一次查询」的状态（worker 结束时置位）
                self._query_idle = True
                self._load_exclude_from_config()
                self.append_log("界面已就绪。登录后会自动查询课程（也可以手动点「查询」）。")
                self.append_log(f"字体：{font_family or '（未找到中文字体候选，可能显示为方块）'}"
                                f"；字体目录：{font_dir or '（未指定）'}")
                if mock_server is not None:
                    self.append_log(f"离线演示模式：mock 服务已启动于 {mock_server.base_url}")

            # -------------------------------------------------- 构建界面
            def _build_ui(self) -> None:
                central = QtWidgets.QWidget(self)
                self.setCentralWidget(central)
                root = QtWidgets.QVBoxLayout(central)

                # ---- 顶层「功能」页签：登录后由用户选「抢课」还是「评教」 ----
                # 两个功能都要教务会话，所以登录区（①）仍在「抢课」页里；
                # 「评教」页复用同一份缓存会话，只是多走一次评教模块的菜单上下文。
                self.tabs_function = QtWidgets.QTabWidget()
                self.tabs_function.setObjectName("tabs_function")
                root.addWidget(self.tabs_function, 1)

                page_grab = QtWidgets.QWidget()
                page_grab.setObjectName("page_grab")
                grab_layout = QtWidgets.QVBoxLayout(page_grab)
                grab_layout.setContentsMargins(0, 0, 0, 0)
                self.tabs_function.addTab(page_grab, "抢课")

                # ① 登录与会话
                # 两种登录方式用**标签页**切换，而不是上下叠放：叠放会让①区高出一大截，
                # 只能从②课程表或⑤日志里抢空间（有布局测试盯着，两个都有下限）。
                box_session = QtWidgets.QGroupBox("① 登录与会话")
                s_layout = QtWidgets.QVBoxLayout(box_session)
                self.tabs_login = QtWidgets.QTabWidget()
                self.tabs_login.setObjectName("tabs_login")

                # ---- 标签页 1：扫码登录 ----
                tab_qr = QtWidgets.QWidget()
                qr_row = QtWidgets.QHBoxLayout(tab_qr)
                qr_row.setContentsMargins(4, 4, 4, 4)
                self.label_qr = QtWidgets.QLabel("未获取二维码")
                self.label_qr.setObjectName("label_qr")
                # 二维码是「手机伸过去扫」的目标，太小会让人反复对焦（用户反馈
                # 「展示框太小」）。服务端出图 220x220，这里放大到 180（原来只有
                # 108），手机上是一眼能认的大小。
                # 上限卡在 180：①会话区与⑤日志在同一列，二维码每长高一点都会抬高
                # 窗口的最小高度；五区下限之和 970、窗口最小 1033，已经贴着本机屏幕
                # 可用高度（~1032）。再大窗口下沿就顶进任务栏了。
                self.label_qr.setFixedSize(180, 180)
                self.label_qr.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
                self.label_qr.setFrameShape(QtWidgets.QFrame.Shape.Box)
                qr_row.addWidget(self.label_qr)
                right = QtWidgets.QVBoxLayout()
                self.label_session = QtWidgets.QLabel("会话状态：未检查")
                self.label_session.setObjectName("label_session")
                self.label_session.setWordWrap(True)
                right.addWidget(self.label_session)
                row = QtWidgets.QHBoxLayout()
                self.btn_qr_login = QtWidgets.QPushButton("扫码登录")
                self.btn_session_info = QtWidgets.QPushButton("查看会话")
                self.btn_session_clear = QtWidgets.QPushButton("清除会话")
                for button in (self.btn_qr_login, self.btn_session_info, self.btn_session_clear):
                    button.setObjectName(f"btn_{button.text()}")
                    row.addWidget(button)
                right.addLayout(row)
                right.addStretch(1)
                qr_row.addLayout(right, 1)
                self.tabs_login.addTab(tab_qr, "扫码登录")

                # ---- 标签页 2：账号密码登录（带图片验证码）----
                tab_pwd = QtWidgets.QWidget()
                pwd_layout = QtWidgets.QVBoxLayout(tab_pwd)
                pwd_layout.setContentsMargins(4, 4, 4, 4)
                # 第一行：账号 + 密码
                cred_row = QtWidgets.QHBoxLayout()
                self.edit_username = QtWidgets.QLineEdit()
                self.edit_username.setObjectName("edit_username")
                self.edit_username.setPlaceholderText("账号 / 学号")
                # 配置里已有学号就预填（只填账号，**不回填密码**）
                if config.creds.student_id:
                    self.edit_username.setText(config.creds.student_id)
                self.edit_password = QtWidgets.QLineEdit()
                self.edit_password.setObjectName("edit_password")
                self.edit_password.setPlaceholderText("密码")
                self.edit_password.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
                cred_row.addWidget(QtWidgets.QLabel("账号："))
                cred_row.addWidget(self.edit_username, 2)
                cred_row.addWidget(QtWidgets.QLabel("密码："))
                cred_row.addWidget(self.edit_password, 3)
                pwd_layout.addLayout(cred_row)
                # 第二行：验证码图片 + 输入 + 换一张 + 登录
                cap_row = QtWidgets.QHBoxLayout()
                self.label_captcha = QtWidgets.QLabel("点「换一张」获取验证码")
                self.label_captcha.setObjectName("label_captcha")
                # 服务端验证码原图 100x25（一道算术题，如 "6 * 4 ="）。
                # 给到 128x34：既完整显示又略微放大，比 96x40 更好认。
                self.label_captcha.setFixedSize(128, 34)
                self.label_captcha.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
                self.label_captcha.setFrameShape(QtWidgets.QFrame.Shape.Box)
                self.label_captcha.setToolTip(
                    "服务端的图片验证码（一道算术题，如 6 * 4 =），"
                    "把算出的结果填进右边输入框")
                self.edit_captcha = QtWidgets.QLineEdit()
                self.edit_captcha.setObjectName("edit_captcha")
                self.edit_captcha.setPlaceholderText("验证码答案")
                self.edit_captcha.setMaximumWidth(140)
                self.btn_captcha_refresh = QtWidgets.QPushButton("换一张")
                self.btn_captcha_refresh.setObjectName("btn_captcha_refresh")
                self.btn_password_login = QtWidgets.QPushButton("登录")
                self.btn_password_login.setObjectName("btn_password_login")
                self.btn_password_login.setDefault(True)
                cap_row.addWidget(QtWidgets.QLabel("验证码："))
                cap_row.addWidget(self.label_captcha)
                cap_row.addWidget(self.edit_captcha)
                cap_row.addWidget(self.btn_captcha_refresh)
                cap_row.addStretch(1)
                cap_row.addWidget(self.btn_password_login)
                pwd_layout.addLayout(cap_row)
                pwd_layout.addStretch(1)
                self.tabs_login.addTab(tab_pwd, "账号密码登录")

                s_layout.addWidget(self.tabs_login)

                splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
                grab_layout.addWidget(splitter, 1)
                # ①区必须也进 splitter：早期它被 root.addWidget 直接挂在根布局上，
                # 于是 splitter 里只有 4 个区（②③④⑤），①区却在外面独占约 250px，
                # 把课程表格挤到只剩 ~50px 高（117 门课看起来「只有一行」）。
                splitter.addWidget(box_session)

                # ② 课程查询
                box_courses = QtWidgets.QGroupBox("② 课程查询")
                c_layout = QtWidgets.QVBoxLayout(box_courses)
                c_row = QtWidgets.QHBoxLayout()
                self.edit_keyword = QtWidgets.QLineEdit()
                self.edit_keyword.setObjectName("edit_keyword")
                self.edit_keyword.setPlaceholderText("课程名/课程号关键字（留空查全部）")
                self.btn_query = QtWidgets.QPushButton("查询")
                self.btn_query.setObjectName("btn_query")
                self.label_query_status = QtWidgets.QLabel("尚未查询")
                self.label_query_status.setObjectName("label_query_status")
                c_row.addWidget(QtWidgets.QLabel("关键字："))
                c_row.addWidget(self.edit_keyword, 1)
                c_row.addWidget(self.btn_query)
                c_row.addWidget(self.label_query_status, 1)
                c_layout.addLayout(c_row)

                # 授课形式过滤（可视化操作，无需命令行参数）
                f_row = QtWidgets.QHBoxLayout()
                self.chk_exclude_offline = QtWidgets.QCheckBox("排除面授课")
                self.chk_exclude_offline.setObjectName("chk_exclude_offline")
                self.chk_exclude_offline.setToolTip(
                    "勾选后从查询结果里滤掉授课形式为「面授课」的课程，只留网络课/慕课等形式。\n"
                    "这是客户端过滤：服务器仍返回全部课程，只影响列表显示与抢课目标匹配。"
                )
                f_row.addWidget(self.chk_exclude_offline)
                f_row.addWidget(QtWidgets.QLabel("自定义排除："))
                self.edit_exclude_attrs = QtWidgets.QLineEdit()
                self.edit_exclude_attrs.setObjectName("edit_exclude_attrs")
                self.edit_exclude_attrs.setPlaceholderText(
                    "按课程属性排除，逗号或空格分隔；如：通识面授课、艺术类")
                self.edit_exclude_attrs.setToolTip(
                    "子串匹配、大小写不敏感。属性原文形如「经济管理类/通识面授课」。\n"
                    "与上面勾选框、以及配置 jwgl.exclude_course_attrs 三者叠加生效。"
                )
                f_row.addWidget(self.edit_exclude_attrs, 1)
                self.chk_persist_exclude = QtWidgets.QCheckBox("保存到 config.yaml")
                self.chk_persist_exclude.setObjectName("chk_persist_exclude")
                self.chk_persist_exclude.setToolTip("把当前排除条件写进 config.yaml，下次打开界面依然生效")
                f_row.addWidget(self.chk_persist_exclude)
                c_layout.addLayout(f_row)
                self.table_courses = QtWidgets.QTableWidget(0, len(COURSE_COLUMNS))
                self.table_courses.setObjectName("table_courses")
                self.table_courses.setHorizontalHeaderLabels(list(COURSE_COLUMNS))
                self.table_courses.setSelectionBehavior(
                    QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
                self.table_courses.setEditTriggers(
                    QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
                self.table_courses.horizontalHeader().setSectionResizeMode(
                    QtWidgets.QHeaderView.ResizeMode.Stretch)
                # Qt 的 QSplitter 先满足各区的**最小高度**再按份额分配。不设下限时
                # ②区会被压到只剩一行（117 门课看起来「只有一行」）。
                # 120px ≈ 表头 + 3 行，是布局测试要求的下限；取最小值以免把窗口撑高
                # （屏幕可用高度只有 ~1032，五个区的最小高度之和必须塞得进去）。
                self.table_courses.setMinimumHeight(120)
                c_layout.addWidget(self.table_courses, 1)
                splitter.addWidget(box_courses)

                # ③ 抢课目标
                box_targets = QtWidgets.QGroupBox("③ 抢课目标")
                t_layout = QtWidgets.QVBoxLayout(box_targets)
                self.table_targets = QtWidgets.QTableWidget(0, len(TARGET_COLUMNS))
                self.table_targets.setObjectName("table_targets")
                self.table_targets.setHorizontalHeaderLabels(list(TARGET_COLUMNS))
                self.table_targets.setSelectionBehavior(
                    QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
                self.table_targets.horizontalHeader().setSectionResizeMode(
                    QtWidgets.QHeaderView.ResizeMode.Stretch)
                t_layout.addWidget(self.table_targets, 1)
                t_row = QtWidgets.QHBoxLayout()
                self.btn_target_add = QtWidgets.QPushButton("加入抢课目标")
                self.btn_target_add.setObjectName("btn_target_add")
                self.btn_target_append = QtWidgets.QPushButton("手动添加")
                self.btn_target_append.setObjectName("btn_target_append")
                self.btn_target_remove = QtWidgets.QPushButton("删除选中")
                self.btn_target_remove.setObjectName("btn_target_remove")
                self.btn_target_clear = QtWidgets.QPushButton("清空")
                self.btn_target_clear.setObjectName("btn_target_clear")
                self.chk_save_config = QtWidgets.QCheckBox("保存到 config.yaml")
                self.chk_save_config.setObjectName("chk_save_config")
                for widget in (self.btn_target_add, self.btn_target_append,
                               self.btn_target_remove, self.btn_target_clear):
                    t_row.addWidget(widget)
                t_row.addWidget(self.chk_save_config)
                t_row.addStretch(1)
                t_layout.addLayout(t_row)
                splitter.addWidget(box_targets)

                # ④ 抢课控制
                box_control = QtWidgets.QGroupBox("④ 抢课控制")
                g_layout = QtWidgets.QVBoxLayout(box_control)
                mode_row = QtWidgets.QHBoxLayout()
                self.btn_dry_run = QtWidgets.QPushButton("演练（dry-run）")
                self.btn_dry_run.setObjectName("btn_dry_run")
                self.btn_real_submit = QtWidgets.QPushButton("真实提交")
                self.btn_real_submit.setObjectName("btn_real_submit")
                self.label_mode = QtWidgets.QLabel(MODE_DRY_RUN)
                self.label_mode.setObjectName("label_mode")
                mode_row.addWidget(self.btn_dry_run)
                mode_row.addWidget(self.btn_real_submit)
                mode_row.addWidget(self.label_mode, 1)
                g_layout.addLayout(mode_row)
                param_row = QtWidgets.QHBoxLayout()
                self.spin_interval = QtWidgets.QDoubleSpinBox()
                self.spin_interval.setObjectName("spin_interval")
                self.spin_interval.setRange(0.5, 60.0)
                self.spin_interval.setSingleStep(0.5)
                self.spin_interval.setValue(float(config.grab.retry_interval))
                self.spin_attempts = QtWidgets.QSpinBox()
                self.spin_attempts.setObjectName("spin_attempts")
                self.spin_attempts.setRange(1, 9999)
                self.spin_attempts.setValue(int(config.grab.max_attempts))
                self.edit_start_at = QtWidgets.QLineEdit(config.grab.start_at or "")
                self.edit_start_at.setObjectName("edit_start_at")
                self.edit_start_at.setPlaceholderText("卡点开始时间，如 2026-10-14 12:00:00（可留空）")
                param_row.addWidget(QtWidgets.QLabel("间隔(秒)："))
                param_row.addWidget(self.spin_interval)
                param_row.addWidget(QtWidgets.QLabel("最大尝试："))
                param_row.addWidget(self.spin_attempts)
                param_row.addWidget(QtWidgets.QLabel("起抢时间："))
                param_row.addWidget(self.edit_start_at, 1)
                g_layout.addLayout(param_row)
                run_row = QtWidgets.QHBoxLayout()
                self.btn_start = QtWidgets.QPushButton("开始")
                self.btn_start.setObjectName("btn_start")
                self.btn_stop = QtWidgets.QPushButton("停止")
                self.btn_stop.setObjectName("btn_stop")
                self.btn_stop.setEnabled(False)
                run_row.addWidget(self.btn_start)
                run_row.addWidget(self.btn_stop)
                # 「只抢网课」一键模式放在这一行 —— 单独占一行会把④区撑高、
                # 进而把②区课程表挤掉一行（有布局测试守着）。
                # 勾上后点「开始」：自动查询 → 排除面授课 → 依次提交。
                self.chk_online_only = QtWidgets.QCheckBox("只抢网课（非面授）")
                self.chk_online_only.setObjectName("chk_online_only")
                self.chk_online_only.setChecked(bool(config.grab.online_only))
                self.chk_online_only.setToolTip(
                    "勾选后点「开始」：自动查询课程 → 滤掉属性含「面授」的课 → "
                    "对剩下的网课依次提交。此时③里的目标被忽略，"
                    "抢课在达到「最多抢 N 门」后停止。"
                )
                self.spin_max_courses = QtWidgets.QSpinBox()
                self.spin_max_courses.setObjectName("spin_max_courses")
                self.spin_max_courses.setRange(1, 10)
                self.spin_max_courses.setValue(int(config.grab.max_courses))
                self.spin_max_courses.setToolTip(
                    "「只抢网课」模式下最多抢几门。默认 2 —— 本校通识选修课每人限选两门。"
                )
                self.label_online_hint = QtWidgets.QLabel("")
                self.label_online_hint.setObjectName("label_online_hint")
                run_row.addSpacing(16)
                run_row.addWidget(self.chk_online_only)
                run_row.addWidget(QtWidgets.QLabel("最多抢"))
                run_row.addWidget(self.spin_max_courses)
                run_row.addWidget(QtWidgets.QLabel("门"))
                run_row.addWidget(self.label_online_hint, 1)
                g_layout.addLayout(run_row)
                splitter.addWidget(box_control)

                # ⑤ 运行日志
                box_log = QtWidgets.QGroupBox("⑤ 运行日志")
                l_layout = QtWidgets.QVBoxLayout(box_log)
                self.log_view = QtWidgets.QPlainTextEdit()
                self.log_view.setObjectName("log_view")
                self.log_view.setReadOnly(True)
                self.log_view.setMaximumBlockCount(self.log_lines)
                # 日志是抢课时盯得最多的地方：给它一个不低于 200px 的下限，
                # 否则会被其它区的最小高度挤到只剩十来行。
                # 默认高度由 _splitter_sizes 给到 400，这里只是兜底下限。
                # 「只抢网课」控件已并入「开始/停止」那一行（不单独占行）。
                # 注意：五个区的最小高度之和必须 ≤ 屏幕可用高度（~1032），
                # 否则 Qt 会把窗口撑高、超出屏幕下沿。当前各值下限之和
                # ①257（二维码放大到 180 之后）+ ②216 + ③137 + ④120 + ⑤240 = 970，
                # 窗口最小高度 1033，与放大前（①185 + ⑤300 = 1021）基本持平 ——
                # 二维码多占的 72px 是从日志区的**下限**里挪出来的（260 → 200，
                # 200px 仍够看清 15 行）；日志默认份额仍是 400（见 _splitter_sizes），
                # 只有把窗口往小拖时才会显示得比原来矮。
                self.log_view.setMinimumHeight(200)
                l_layout.addWidget(self.log_view)
                splitter.addWidget(box_log)

                # 五个区的初始高度分配。**必须给满 5 个值**：早期只写了 4 个
                # （[260, 200, 170, 280]），Qt 按比例摊分后第②区「课程查询」只拿到约
                # 174px，再扣掉分组框外壳与关键字行，课程表格只剩 ~90px —— 117 门课
                # 在界面上看起来「只有一行」。
                # 后续反馈「日志窗口太小」，于是把大空间让给要看数据的②区与**⑤日志**，
                # ①区按二维码实际尺寸给固定高度，③④是列表/按钮，小一点够用。
                # 再后来④区加了「只抢网课」一行（+29px），必须同步给②区补回来，
                # 否则课程表格又会被压到 2 行 —— 这个回归由布局测试守着。
                self._splitter = splitter
                self._splitter_sizes = [180, 360, 130, 180, 400]

                # 多余空间一律给日志区（抢课时最常盯的就是它）
                splitter.setStretchFactor(4, 1)

                # ==================== 页签二：评教 ====================
                page_pj = QtWidgets.QWidget()
                page_pj.setObjectName("page_pj")
                pj_layout = QtWidgets.QVBoxLayout(page_pj)

                box_pj = QtWidgets.QGroupBox("一键评教")
                f_layout = QtWidgets.QVBoxLayout(box_pj)

                self.label_pj_round = QtWidgets.QLabel("评价轮次：未查询")
                self.label_pj_round.setObjectName("label_pj_round")
                self.label_pj_round.setWordWrap(True)
                f_layout.addWidget(self.label_pj_round)

                opt_row = QtWidgets.QHBoxLayout()
                self.combo_pj_rating = QtWidgets.QComboBox()
                self.combo_pj_rating.setObjectName("combo_pj_rating")
                for code, text in (("best", "全部优秀（最高档）"),
                                   ("good", "全部良好"),
                                   ("pass", "全部及格")):
                    self.combo_pj_rating.addItem(text, code)
                self.spin_pj_delay = QtWidgets.QSpinBox()
                self.spin_pj_delay.setObjectName("spin_pj_delay")
                self.spin_pj_delay.setRange(0, 120)
                self.spin_pj_delay.setValue(8)
                self.spin_pj_delay.setSuffix(" 秒")
                self.spin_pj_delay.setToolTip(
                    "两门课之间的间隔。服务端有频率锁（连发十余次会被锁约 50 秒），建议 ≥8 秒")
                self.chk_pj_dry = QtWidgets.QCheckBox("演练（只解析、不提交）")
                self.chk_pj_dry.setObjectName("chk_pj_dry")
                self.chk_pj_dry.setChecked(True)
                opt_row.addWidget(QtWidgets.QLabel("档位："))
                opt_row.addWidget(self.combo_pj_rating)
                opt_row.addSpacing(12)
                opt_row.addWidget(QtWidgets.QLabel("间隔："))
                opt_row.addWidget(self.spin_pj_delay)
                opt_row.addSpacing(12)
                opt_row.addWidget(self.chk_pj_dry)
                opt_row.addStretch(1)
                f_layout.addLayout(opt_row)

                pj_btn_row = QtWidgets.QHBoxLayout()
                self.btn_pj_preview = QtWidgets.QPushButton("查轮次 / 待评")
                self.btn_pj_preview.setObjectName("btn_pj_preview")
                self.btn_pj_start = QtWidgets.QPushButton("开始评教")
                self.btn_pj_start.setObjectName("btn_pj_start")
                self.btn_pj_stop = QtWidgets.QPushButton("停止")
                self.btn_pj_stop.setObjectName("btn_pj_stop")
                self.btn_pj_stop.setEnabled(False)
                pj_btn_row.addWidget(self.btn_pj_preview)
                pj_btn_row.addWidget(self.btn_pj_start)
                pj_btn_row.addWidget(self.btn_pj_stop)
                pj_btn_row.addStretch(1)
                self.label_pj_hint = QtWidgets.QLabel(
                    "提示：评教是写操作，请先「演练」确认待评清单与档位无误；"
                    "学校要求「非常满意」不超过 1/3 的课程时可改选「良好」。")
                self.label_pj_hint.setObjectName("label_pj_hint")
                self.label_pj_hint.setWordWrap(True)
                pj_btn_row.addWidget(self.label_pj_hint, 1)
                f_layout.addLayout(pj_btn_row)

                self.table_pj = QtWidgets.QTableWidget(0, 4)
                self.table_pj.setObjectName("table_pj")
                self.table_pj.setHorizontalHeaderLabels(("课程", "教师", "状态", "得分"))
                pj_header = self.table_pj.horizontalHeader()
                # 四列全部 Stretch：窗口拉宽就一起变宽，不出现右侧留白或横向滚动条
                pj_header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
                pj_header.setStretchLastSection(True)
                self.table_pj.setEditTriggers(
                    QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
                self.table_pj.setWordWrap(False)
                self.table_pj.setMinimumHeight(160)
                f_layout.addWidget(self.table_pj, 1)

                self.pj_log = QtWidgets.QPlainTextEdit()
                self.pj_log.setObjectName("pj_log")
                self.pj_log.setReadOnly(True)
                self.pj_log.setMaximumBlockCount(self.log_lines)
                self.pj_log.setMinimumHeight(140)
                f_layout.addWidget(self.pj_log)

                pj_layout.addWidget(box_pj, 1)
                self.tabs_function.addTab(page_pj, "评教")
                self.tabs_function.currentChanged.connect(self.on_function_changed)

            # -------------------------------------------------- 授课形式过滤
            def _load_exclude_from_config(self) -> None:
                """把 config 里的排除项回填到界面（勾选框 + 自定义输入框）。

                配置里若含「面授」关键词就勾上「排除面授课」；其余项进自定义输入框。
                """
                patterns = [str(p).strip() for p in (config.jwgl.exclude_course_attrs or [])
                            if str(p).strip()]
                offline = [p for p in patterns if "面授" in p]
                others = [p for p in patterns if p not in offline]
                self.chk_exclude_offline.setChecked(bool(offline))
                self.edit_exclude_attrs.setText("、".join(others))
                if patterns:
                    self.append_log(f"已从配置载入授课形式排除条件：{'、'.join(patterns)}")

            def exclude_patterns(self) -> list[str]:
                """当前界面上的排除项（勾选框 + 自定义输入，去重保序）。"""
                patterns: list[str] = []
                if self.chk_exclude_offline.isChecked():
                    patterns.append(OFFLINE_ATTR_PATTERN)
                # 中英文逗号 / 顿号 / 空格 / 分号都当分隔符
                for piece in re.split(r"[,，、;；\s]+", self.edit_exclude_attrs.text() or ""):
                    piece = piece.strip()
                    if piece and piece not in patterns:
                        patterns.append(piece)
                return patterns

            def on_exclude_changed(self) -> None:
                """勾选框/输入框变化时重新查询（前提是已经成功查过一次）。

                不能用 ``is_busy()`` 当守卫：查询刚填完表格时 worker 还没走到结束，
                此时用户（或初始化回填）改勾选框会被**静默忽略**。改为以
                ``_query_idle`` 为准，由 worker 结束时置位。
                """
                if self._queried_once and self._query_idle:
                    self.on_query()

            def on_persist_exclude(self) -> None:
                """把当前排除条件写进 config.yaml。"""
                patterns = self.exclude_patterns()
                try:
                    saved_to = self.backend.save_exclude_patterns(patterns)
                except Exception as exc:  # noqa: BLE001 - 落盘失败要给出可读提示
                    self.append_log(f"保存排除条件失败：{type(exc).__name__}: {exc}")
                    self.chk_persist_exclude.setChecked(False)
                    return
                if saved_to:
                    self.append_log(
                        f"排除条件已保存到 {saved_to}：{'、'.join(patterns) or '（空，已清除）'}")
                else:
                    self.append_log("当前没有配置文件可写，排除条件仅本次运行有效"
                                    "（需要 config.yaml，可从 config.example.yaml 复制）")

            # -------------------------------------------------- 事件
            def showEvent(self, event: Any) -> None:  # noqa: D102 - Qt 约定
                super().showEvent(event)
                # setSizes 在窗口 show 之前可能被布局覆盖，这里（只在首次显示时）再套一次，
                # 保证「课程查询」表格拿到足够高度、而不是被①区挤成一条。
                if not getattr(self, "_sizes_applied", False):
                    self._sizes_applied = True
                    self._splitter.setSizes(self._splitter_sizes)

            # -------------------------------------------------- 信号
            def _wire(self) -> None:
                self.btn_qr_login.clicked.connect(self.on_qr_login)
                self.btn_session_info.clicked.connect(self.on_session_info)
                self.btn_session_clear.clicked.connect(self.on_session_clear)
                # 账号密码登录
                self.btn_captcha_refresh.clicked.connect(self.on_captcha_refresh)
                self.btn_password_login.clicked.connect(self.on_password_login)
                # 输入完验证码直接回车就登录
                self.edit_captcha.returnPressed.connect(self.on_password_login)
                self.edit_password.returnPressed.connect(self.on_password_login)
                self.tabs_login.currentChanged.connect(self.on_login_tab_changed)
                self.btn_query.clicked.connect(self.on_query)
                # 授课形式过滤：勾选框一变就重查；输入框回车/失焦时重查
                self.chk_exclude_offline.toggled.connect(self.on_exclude_changed)
                self.edit_exclude_attrs.returnPressed.connect(self.on_exclude_changed)
                self.edit_exclude_attrs.editingFinished.connect(self.on_exclude_changed)
                self.chk_persist_exclude.toggled.connect(self.on_persist_exclude)
                self.btn_target_add.clicked.connect(self.on_target_from_course)
                self.btn_target_append.clicked.connect(self.on_target_append)
                self.btn_target_remove.clicked.connect(self.on_target_remove)
                self.btn_target_clear.clicked.connect(self.on_target_clear)
                self.btn_dry_run.clicked.connect(lambda: self.set_mode(real=False))
                self.btn_real_submit.clicked.connect(lambda: self.set_mode(real=True))
                # 「只抢网课」一键模式
                self.chk_online_only.toggled.connect(self.on_online_only_changed)
                self.spin_max_courses.valueChanged.connect(self.on_max_courses_changed)
                self.btn_start.clicked.connect(self.on_start)
                self.btn_stop.clicked.connect(self.on_stop)
                # 评教
                self.btn_pj_preview.clicked.connect(self.on_pj_preview)
                self.btn_pj_start.clicked.connect(self.on_pj_start)
                self.btn_pj_stop.clicked.connect(self.on_pj_stop)
                # 初始状态同步一次（配置里若已开启，提示文字要立刻显示）
                self.on_online_only_changed(self.chk_online_only.isChecked())

            # -------------------------------------------------- 日志与状态
            def append_log(self, text: str) -> None:
                text = str(text)
                self.log_view.appendPlainText(text)
                # 评教页有自己的日志框：同一条日志写两处，切页时都能看到上下文
                pj_log = getattr(self, "pj_log", None)
                if pj_log is not None:
                    pj_log.appendPlainText(text)

            def set_mode(self, *, real: bool) -> None:
                self.real_submit_confirmed = bool(real)
                self.label_mode.setText(MODE_REAL if real else MODE_DRY_RUN)
                self.append_log("已切换到「真实提交」模式：开始前会弹窗确认" if real
                                else "已切换到「演练」模式：不会发出任何网络请求")

            def set_session_label(self, text: str) -> None:
                self.label_session.setText(text)

            # -------------------------------------------------- 评教
            def on_function_changed(self, index: int) -> None:
                """在「抢课 / 评教」两个功能页之间切换时留一行日志。"""
                if index < 0 or index >= self.tabs_function.count():
                    return
                self.append_log(f"已切换到「{self.tabs_function.tabText(index)}」功能页")

            def _fill_pj_table(self, rows: list[dict[str, Any]]) -> None:
                """把待评/结果清单刷进评教表格（课程 / 教师 / 状态 / 得分）。

                得分只可能来自「本次运行算出来的」值：教务系统的列表页和评价详情页
                都不回传已评分数（详情页的 ``oldscore`` 恒为 0），所以历史上已评的
                课程只能显示「—」，不能凭空编一个分数。
                """
                self.table_pj.setRowCount(0)
                for row in rows or []:
                    position = self.table_pj.rowCount()
                    self.table_pj.insertRow(position)
                    if "done" in row:
                        status = "已评" if row.get("done") else "待评"
                    elif row.get("ok") is True:
                        status = "成功"
                    elif row.get("ok") is False:
                        status = f"失败（{row.get('status') or '未知'}）"
                    else:
                        status = ""
                    course = str(row.get("course_name") or "")
                    teacher = str(row.get("teacher_name") or "")
                    values = (course, teacher, status, self._pj_score_text(row, course, teacher))
                    for column, text in enumerate(values):
                        item = QtWidgets.QTableWidgetItem(text)
                        item.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
                        self.table_pj.setItem(position, column, item)

            def _pj_score_text(self, row: dict[str, Any], course: str, teacher: str) -> str:
                """得分列的文案：有确切分数就写数字，否则写「—」。"""
                total = row.get("total")
                if total is not None and ("ok" in row):
                    try:
                        return f"{float(total):g}"
                    except (TypeError, ValueError):
                        pass
                known = self._pj_scores.get((course, teacher))
                return f"{known:g}" if known is not None else "—"

            def on_pj_preview(self) -> None:
                """查评教轮次与待评清单（只读，不发写请求）。"""
                if self.is_busy():
                    self.append_log("还有任务在跑，等它结束再查评教")
                    return
                self.btn_pj_preview.setEnabled(False)
                self.run_task(self.backend.pingjiao_preview, name="查评教轮次",
                              with_helpers=True, on_done=self._after_pj_preview)

            def _after_pj_preview(self, info: Any) -> None:
                self.btn_pj_preview.setEnabled(True)
                if not isinstance(info, dict):
                    return
                rnd = info.get("round") or {}
                if not rnd:
                    self.label_pj_round.setText(
                        f"评价轮次：{info.get('note') or '当前没有评教任务'}")
                    self._fill_pj_table([])
                    return
                state = "已开放" if rnd.get("open") else "未开放"
                window = rnd.get("window") or "时间未知"
                self.label_pj_round.setText(
                    f"评价轮次：{rnd.get('title') or rnd.get('code')}（{state}；{window}）")
                self._fill_pj_table(list(info.get("targets") or []))

            def confirm_pj_submit(self, count: int) -> bool:
                """真实提交前的二次确认；取消则一个写请求都不发。"""
                box = QtWidgets.QMessageBox(self)
                box.setWindowTitle("确认提交评教")
                box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
                box.setText(
                    f"将向教务系统**真实提交**教学评价（当前待评 {count} 门）。\n"
                    "评价提交后通常不能修改，确认继续吗？")
                yes = box.addButton("确定提交", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
                box.addButton("取消", QtWidgets.QMessageBox.ButtonRole.RejectRole)
                box.exec()
                return box.clickedButton() is yes

            def on_pj_start(self) -> None:
                """开始一键评教：先演练/确认，再交给后台线程。"""
                if self.is_busy():
                    self.append_log("还有任务在跑，等它结束再开始评教")
                    return
                dry = self.chk_pj_dry.isChecked()
                rating = str(self.combo_pj_rating.currentData() or "best")
                delay = float(self.spin_pj_delay.value())
                grade = GRADE_BY_CODE.get(RATING_CODES.get(rating, "01"), rating)
                if not dry and not self.confirm_pj_submit(self.table_pj.rowCount()):
                    self.append_log("已取消：没有提交任何评分")
                    return
                self.btn_pj_start.setEnabled(False)
                self.btn_pj_preview.setEnabled(False)
                self.btn_pj_stop.setEnabled(True)
                self.append_log(
                    f"开始评教：档位「{grade}」，间隔 {delay:g}s，"
                    + ("演练（不提交任何评分）" if dry else "真实提交"))

                def job(*, log: Callable[[str], None], stop_event: threading.Event) -> Any:
                    return self.backend.pingjiao_evaluate(
                        log=log, stop_event=stop_event,
                        rating=rating, delay=delay, dry_run=dry)

                self.run_task(job, name="评教", with_helpers=True, on_done=self._after_pj_run)

            def _after_pj_run(self, results: Any) -> None:
                self.btn_pj_start.setEnabled(True)
                self.btn_pj_preview.setEnabled(True)
                self.btn_pj_stop.setEnabled(False)
                rows = [row for row in (results or []) if isinstance(row, dict)]
                for row in rows:
                    # 记住自己算出来的分数：下次重查时，服务端只会说「已评」，
                    # 分数得靠这里补上（演练成功也算，分数是同一套算法）。
                    if row.get("total") is None or row.get("ok") is False:
                        continue
                    key = (str(row.get("course_name") or ""),
                           str(row.get("teacher_name") or ""))
                    try:
                        self._pj_scores[key] = float(row["total"])
                    except (TypeError, ValueError):
                        continue
                if rows:
                    self._fill_pj_table(rows)
                ok = sum(1 for row in rows if row.get("ok"))
                self.append_log(f"评教任务结束：{ok}/{len(rows)} 门成功")

            def on_pj_stop(self) -> None:
                for worker in self.workers:
                    if worker.isRunning():
                        worker.stop_event.set()
                self.append_log("已请求停止评教：正在等当前这一门结束")
                self.btn_pj_stop.setEnabled(False)

            # -------------------------------------------------- 线程工具
            def run_task(self, fn: Callable[..., Any], *, name: str = "任务",
                         on_done: Callable[[Any], None] | None = None,
                         with_helpers: bool = False) -> Any:
                worker = worker_class()(fn if not with_helpers else None, self, name)
                if with_helpers:
                    worker._fn = worker.bind_helpers(fn)  # noqa: SLF001 - 内部装配
                worker.log.connect(self.append_log)
                if on_done is not None:
                    worker.done.connect(on_done)
                worker.done.connect(lambda _result: self._task_finished(worker))
                worker.failed.connect(self._task_failed)
                worker.failed.connect(lambda _msg: self._task_finished(worker))
                worker.cancelled.connect(lambda: self.append_log(f"[{name}] 已停止"))
                worker.cancelled.connect(lambda: self._task_finished(worker))
                worker.qr.connect(self.show_qr)
                self.workers.append(worker)
                worker.start()
                return worker

            def _task_finished(self, worker: Any) -> None:
                self.btn_start.setEnabled(True)
                self.btn_stop.setEnabled(False)
                # 评教任务失败时不会走 on_done，这里兜底把按钮放回去
                if getattr(worker, "task_name", "") in ("评教", "查评教轮次"):
                    self.btn_pj_start.setEnabled(True)
                    self.btn_pj_preview.setEnabled(True)
                    self.btn_pj_stop.setEnabled(False)
                if getattr(worker, "task_name", "") == "查询课程":
                    self._query_idle = True
                self.append_log(f"[{worker.task_name}] 结束")

            def _task_failed(self, message: str) -> None:
                self.last_error = message
                self._query_idle = True   # 失败也要放行，否则勾选框会一直不生效
                self.append_log(f"出错了：{message}")

            def show_qr(self, image: bytes) -> None:
                pixmap = QtGui.QPixmap()
                if pixmap.loadFromData(image):
                    self.label_qr.setPixmap(pixmap.scaled(
                        self.label_qr.size(),
                        QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                        QtCore.Qt.TransformationMode.SmoothTransformation))
                    self.append_log("二维码已显示在窗口左上角，请用微信扫一扫")

            # -------------------------------------------------- 账号密码登录
            def show_captcha(self, image: bytes) -> None:
                """把服务端返回的 PNG 字节画到验证码小框里。"""
                pixmap = QtGui.QPixmap()
                if image and pixmap.loadFromData(image):
                    self.label_captcha.setPixmap(pixmap.scaled(
                        self.label_captcha.size(),
                        QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                        QtCore.Qt.TransformationMode.SmoothTransformation))
                else:
                    self.label_captcha.setText("图片解码失败")

            def _after_captcha(self, result: Any) -> None:
                if isinstance(result, dict) and result.get("ok"):
                    self._captcha_uid = str(result.get("uid") or "")
                    self.show_captcha(result.get("image") or b"")
                    self.label_session.setText("会话状态：未登录（已取到验证码，请填写账号密码）")
                else:
                    message = (result or {}).get("message", "取验证码失败") \
                        if isinstance(result, dict) else "取验证码失败"
                    self._captcha_uid = ""
                    self.label_captcha.setText("获取失败")
                    self.append_log(message)

            def on_captcha_refresh(self) -> None:
                """取/换一张验证码。"""
                if self.is_busy():
                    return
                self.label_captcha.setText("获取中…")
                self.run_task(
                    lambda *, log, stop_event: self.backend.fetch_captcha(log=log),
                    name="获取验证码", with_helpers=True, on_done=self._after_captcha)

            def on_login_tab_changed(self, index: int) -> None:
                """切到「账号密码登录」时自动取一张验证码，省掉一次点击。"""
                if index == 1 and not self._captcha_uid and not self.is_busy():
                    self.on_captcha_refresh()

            def on_password_login(self) -> None:
                if self.is_busy():
                    self.append_log("已有任务在运行，请稍候")
                    return
                username = self.edit_username.text().strip()
                password = self.edit_password.text()
                code = self.edit_captcha.text().strip()
                # 逐项给出可操作的提示，而不是笼统的"参数不全"
                if not username:
                    self.append_log("请先填写账号（学号）")
                    self.edit_username.setFocus()
                    return
                if not password:
                    self.append_log("请先填写密码")
                    self.edit_password.setFocus()
                    return
                if not self._captcha_uid:
                    self.append_log("还没有取到验证码：请先点「换一张」")
                    return
                if not code:
                    self.append_log("请填写验证码 —— 照左边图片里的算式算出结果")
                    self.edit_captcha.setFocus()
                    return
                # 日志里只出现账号，**绝不打印密码**
                self.append_log(f"开始账号密码登录（账号 {username}）…")
                uid = self._captcha_uid
                self.run_task(
                    lambda *, log, stop_event: self.backend.password_login(
                        username, password, code, captcha_uid=uid, log=log),
                    name="账号密码登录", with_helpers=True,
                    on_done=self._after_password_login)

            def _after_password_login(self, result: Any) -> None:
                """复用扫码登录的收尾（成功则设会话标签并自动查询）。"""
                ok = isinstance(result, dict) and result.get("ok")
                self._after_login(result)
                if ok:
                    self.edit_password.clear()
                    self.edit_captcha.clear()
                    # 下次再登录要重新取验证码（旧的已被服务端作废）
                    self._captcha_uid = ""
                    return
                # 失败多半是验证码错误/过期：自动换一张，省得用户自己点
                self.edit_captcha.clear()
                self._captcha_uid = ""
                self.append_log("登录未成功，已自动换一张验证码，请重新填写")
                self.on_captcha_refresh()

            # -------------------------------------------------- 会话动作
            def on_qr_login(self) -> None:
                if self.is_busy():
                    return
                self.append_log("开始扫码登录…")
                self.run_task(
                    lambda *, log, emit_qr, stop_event: self.backend.qr_login(
                        log=log, emit_qr=emit_qr, stop_event=stop_event),
                    name="扫码登录", with_helpers=True, on_done=self._after_login)

            def _after_login(self, result: Any) -> None:
                if isinstance(result, dict) and result.get("ok"):
                    self.set_session_label(
                        f"会话状态：已登录（学号 {result.get('student_id', '')}；"
                        f"{result.get('view', {}).get('expires_at', '')} 过期）")
                    # 登录成功后**自动查询**（用户要求：第二步不必再手动点「查询」）。
                    # 用 singleShot(0) 推迟一拍：此刻登录线程还没完全退出，
                    # 直接调 on_query() 会被 is_busy() 挡掉、静默什么都不做。
                    self.append_log(
                        "登录成功：顶部页签可选「抢课」或「评教」"
                        "（评教需另走一次评教模块的菜单上下文，首次点「查轮次 / 待评」会自动完成）")
                    QtCore.QTimer.singleShot(0, lambda: self._auto_query("登录成功"))
                else:
                    message = (result or {}).get("message", "登录未成功") if isinstance(result, dict) else "登录未成功"
                    self.set_session_label(f"会话状态：登录失败（{message}）")

            def _auto_query(self, reason: str, *, _retry: int = 0) -> None:
                """登录成功后自动查询课程列表。

                抢课要看的候选就在②里；让它自动出现，省掉一次点击。
                **只在扫码登录成功后触发** —— 打开界面时不自动打请求，
                免得用户只是想开个窗口就产生网络流量。

                **必须可被显式操作取消**：自动查询若卡在忙碌态上重试，会吞掉用户
                紧接着点的「查询」或「开始」。所以：

                * 用户手动查询/抢课时把 ``_auto_query_cancelled`` 置位，挂起的自动查询作废；
                * 重试次数有限（最多 3 次 ≈ 600ms），不做无限等待。
                """
                if self._auto_query_cancelled:
                    return
                if self.is_busy():
                    if _retry < 3:
                        QtCore.QTimer.singleShot(
                            200, lambda: self._auto_query(reason, _retry=_retry + 1))
                    else:
                        self.append_log("自动查询已让位给其它任务；需要时请点「查询」")
                    return
                self.append_log(f"{reason}，自动查询课程…（无需手动点「查询」）")
                self.on_query(auto=True)

            def on_session_info(self) -> None:
                info = self.backend.session_view()
                if not info["ok"]:
                    self.set_session_label(f"会话状态：{info['reason']}")
                    self.append_log(f"查看会话：{info['reason']}")
                    return
                view = info["view"]
                self.set_session_label(
                    f"会话状态：可用（学号 {view.get('student_id') or '未知'}；"
                    f"{view.get('saved_at')} 保存、{view.get('expires_at')} 过期；"
                    f"Cookie：{'、'.join(view.get('cookie_names', []))}）")
                self.append_log("查看会话：缓存可用（Cookie 值不显示）")

            def on_session_clear(self) -> None:
                message = self.backend.clear_session()
                self.set_session_label("会话状态：已清除")
                self.append_log(message)

            # -------------------------------------------------- 查询动作
            def on_query(self, *, auto: bool = False) -> None:
                """查询课程。

                ``auto=True`` 表示由「登录成功后自动查询」触发；用户手动点击时
                顺手取消挂起的自动查询，免得它稍后再抢一次忙碌态。
                """
                if not auto:
                    self._auto_query_cancelled = True
                if self.is_busy():
                    return
                keyword = self.edit_keyword.text().strip()
                patterns = self.exclude_patterns()
                self._queried_once = True
                self._query_idle = False
                self.label_query_status.setText("查询中…")
                self.run_task(
                    lambda *, log, stop_event: self.backend.fetch_courses(
                        keyword, log=log, excluded_attrs=patterns),
                    name="查询课程", with_helpers=True, on_done=self._after_query)

            def _after_query(self, courses: Any) -> None:
                self.populate_courses(list(courses or []))

            def populate_courses(self, courses: Sequence[CandidateCourse]) -> None:
                self.table_courses.setRowCount(0)
                for course in courses:
                    row = self.table_courses.rowCount()
                    self.table_courses.insertRow(row)
                    values = (
                        course.teaching_class_id or "-",
                        course.course_code or "-",
                        course.course_name or "-",
                        course.teacher or "-",
                        "" if course.credits is None else f"{course.credits:g}",
                        course.time_text or "-",
                    )
                    for column, value in enumerate(values):
                        self.table_courses.setItem(row, column, QtWidgets.QTableWidgetItem(str(value)))
                if courses:
                    self.label_query_status.setText(f"共 {len(courses)} 门课程")
                else:
                    self.label_query_status.setText(EMPTY_COURSE_HINT)
                    self.append_log(EMPTY_COURSE_HINT)

            # -------------------------------------------------- 目标动作
            def selected_course(self) -> CandidateCourse | None:
                row = self.table_courses.currentRow()
                if row < 0:
                    return None
                def cell(column: int) -> str:
                    item = self.table_courses.item(row, column)
                    return item.text() if item is not None else ""
                return CandidateCourse(
                    teaching_class_id=cell(0), course_code=cell(1), course_name=cell(2),
                    teacher=cell(3),
                    credits=float(cell(4)) if cell(4) not in ("", "-") else None,
                    time_text=cell(5),
                )

            def add_target(self, target: CourseTarget) -> None:
                self.targets.append(target)
                self.refresh_targets()
                self.append_log(f"已加入目标：{target.course_name or target.course_code}")

            def refresh_targets(self) -> None:
                self.table_targets.setRowCount(0)
                for target in self.targets:
                    row = self.table_targets.rowCount()
                    self.table_targets.insertRow(row)
                    for column, value in enumerate(
                            (target.course_name, target.course_code, target.teacher)):
                        self.table_targets.setItem(row, column, QtWidgets.QTableWidgetItem(value or ""))

            def on_target_from_course(self) -> None:
                course = self.selected_course()
                if course is None:
                    self.append_log("请先在「课程查询」里选中一行，再点「加入抢课目标」")
                    return
                self.add_target(CourseTarget(
                    course_name=course.course_name, course_code=course.course_code,
                    teacher=course.teacher, teaching_class_id=course.teaching_class_id))

            def on_target_append(self) -> None:
                self.add_target(CourseTarget())

            def on_target_remove(self) -> None:
                row = self.table_targets.currentRow()
                if row < 0 or row >= len(self.targets):
                    self.append_log("请先选中要删除的目标行")
                    return
                removed = self.targets.pop(row)
                self.refresh_targets()
                self.append_log(f"已删除目标：{removed.course_name or removed.course_code or '(空目标)'}")

            def on_target_clear(self) -> None:
                self.targets.clear()
                self.refresh_targets()
                self.append_log("已清空全部抢课目标")

            # -------------------------------------------------- 抢课动作
            def is_busy(self) -> bool:
                return any(worker.isRunning() for worker in self.workers)

            def on_start(self) -> None:
                # 用户要开始抢课了：取消可能还挂着的自动查询，别让它争忙碌态
                self._auto_query_cancelled = True
                if self.is_busy():
                    self.append_log("已有任务在运行，请先等待或点「停止」")
                    return
                # 「只抢网课」模式不需要预置目标：开始后会自动查询并生成目标
                online_only = self.chk_online_only.isChecked()
                self.config.grab.online_only = online_only
                self.config.grab.max_courses = int(self.spin_max_courses.value())
                if not self.targets and not online_only:
                    self.append_log("还没有抢课目标：请先查询课程并「加入抢课目标」，"
                                    "或勾选「只抢网课（非面授）」让工具自动查询")
                    return
                if not self.real_submit_confirmed:
                    # 演练与 `qk run --dry-run` 同口径：只打印计划，**零网络请求**
                    self.print_plan()
                    return
                if not self.confirm_real_submit():
                    self.append_log("已取消：未发出写请求")
                    return
                self.config.grab.retry_interval = float(self.spin_interval.value())
                self.config.grab.max_attempts = int(self.spin_attempts.value())
                start_at = self.edit_start_at.text().strip() or None
                self.btn_start.setEnabled(False)
                self.btn_stop.setEnabled(True)
                if online_only:
                    self.append_log(
                        f"开始抢课：模式=真实提交，「只抢网课（非面授）」"
                        f"，最多抢 {self.config.grab.max_courses} 门"
                        f"（自动查询 → 排除面授课 → 依次提交）"
                    )
                else:
                    self.append_log(f"开始抢课：模式=真实提交，目标 {len(self.targets)} 个")
                self.run_task(
                    lambda *, log, stop_event: self.backend.make_grabber(
                        self.targets, log=log, stop_event=stop_event
                    ).run(dry_run=False, once=False, start_at=start_at),
                    name="抢课", with_helpers=True, on_done=self._after_grab)

            def on_online_only_changed(self, checked: bool) -> None:
                """勾选「只抢网课」时给出提示；不勾选则恢复按③的目标抢。"""
                self.config.grab.online_only = bool(checked)
                if checked:
                    self.label_online_hint.setText(
                        "点「开始」后自动查询 → 排除面授课 → 依次提交；③的目标将被忽略"
                    )
                    self.append_log(
                        "已切到「只抢网课（非面授）」：开始抢课时会自动查询并筛选，"
                        "不需要先在②查询、也不用往③加目标"
                    )
                else:
                    self.label_online_hint.setText("")
                    self.append_log("已切回「按抢课目标」模式：抢③列表里的课程")

            def on_max_courses_changed(self, value: int) -> None:
                self.config.grab.max_courses = int(value)

            def print_plan(self) -> None:
                """演练：只打印将要做什么，**不联网、不提交**（与 ``qk run --dry-run`` 同口径）。"""
                self.append_log("[dry-run] 演练开始：不会发起任何网络请求，也不会提交选课")
                self.append_log("[dry-run] 模式：演练（真实提交需先切换到真实模式并二次确认）")
                if self.chk_online_only.isChecked():
                    self.append_log(
                        f"[dry-run] 「只抢网课（非面授）」：开始后会先自动查询课程、"
                        f"滤掉属性含「面授」的课，再依次提交，最多抢 "
                        f"{self.spin_max_courses.value()} 门"
                    )
                    self.append_log("[dry-run]   ③里的抢课目标在该模式下会被忽略")
                else:
                    self.append_log(f"[dry-run] 抢课目标（{len(self.targets)} 个）：")
                    for target in self.targets:
                        label = (target.course_name or target.course_code
                                 or target.teaching_class_id or "(空目标)")
                        self.append_log(f"[dry-run]   · {label}（{target.teacher or '不限教师'}）")
                self.append_log(f"[dry-run] 间隔 {self.spin_interval.value():g}s，"
                                f"最大尝试 {self.spin_attempts.value()} 次")
                start_at = self.edit_start_at.text().strip()
                if start_at:
                    self.append_log(f"[dry-run] 起抢时间：{start_at}")
                self.append_log("[dry-run] 演练结束：没有发起任何网络请求，也没有提交选课。")

            def _after_grab(self, report: Any) -> None:
                for target_report in getattr(report, "targets", []) or []:
                    self.append_log(f"目标结果：{target_report.status}（{target_report.message}）")
                self.append_log("抢课结束")

            def confirm_real_submit(self) -> bool:
                """真实提交前的二次确认；默认返回 False（测试可替换）。"""
                listing = "\n".join(
                    f"  · {t.course_name or t.course_code}（{t.teacher or '不限教师'}）"
                    for t in self.targets)
                answer = QtWidgets.QMessageBox.question(
                    self, "确认真实提交",
                    "以下课程将被**真实提交选课**（会改变你的选课结果）：\n"
                    f"{listing}\n\n确认提交吗？",
                    QtWidgets.QMessageBox.StandardButton.Yes
                    | QtWidgets.QMessageBox.StandardButton.No,
                    QtWidgets.QMessageBox.StandardButton.No,
                )
                return answer == QtWidgets.QMessageBox.StandardButton.Yes

            def on_stop(self) -> None:
                for worker in self.workers:
                    if worker.isRunning():
                        worker.stop_event.set()
                self.append_log("已请求停止：正在等待当前一轮结束")
                self.btn_stop.setEnabled(False)

            # -------------------------------------------------- 截图
            def render_to(self, path: str | Path) -> str:
                """把窗口渲染成 PNG（离屏模式下可用）。"""
                target = Path(path)
                target.parent.mkdir(parents=True, exist_ok=True)
                pixmap = self.grab()
                if not pixmap.save(str(target)):
                    raise RuntimeError(f"截图保存失败：{target}")
                self.append_log(f"已保存界面截图：{target}")
                return str(target)

        return _Window()


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------


def prepare_fonts() -> str:
    """让 Qt 找得到系统字体，返回实际使用的字体目录（可能是空串）。

    **为什么需要**：离屏平台（``QT_QPA_PLATFORM=offscreen``）默认加载到 **0 个字体族**，
    界面文字会全部渲染成方块（□），截图取证与肉眼检查都会失真。这里在创建
    ``QApplication`` 之前把系统字体目录告诉 Qt（``QT_QPA_FONTDIR``），并随后再挑一个
    存在的中文字体作为应用默认字体。
    """
    if os.environ.get("QT_QPA_FONTDIR"):
        return os.environ["QT_QPA_FONTDIR"]
    candidates = [
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts",
        Path("/usr/share/fonts"),
        Path("/usr/local/share/fonts"),
        Path("/System/Library/Fonts"),
    ]
    for path in candidates:
        if path.is_dir():
            os.environ["QT_QPA_FONTDIR"] = str(path)
            return str(path)
    return ""


#: 「排除面授课」勾选框使用的匹配词。真实课程属性形如 ``经济管理类/通识面授课``，
#: 用子串匹配即可命中所有面授形式（通识面授课、专业面授课…）。
OFFLINE_ATTR_PATTERN = "面授课"


#: 应用默认字体的候选（按优先级；取第一个系统里真的存在的）
FONT_CANDIDATES: tuple[str, ...] = (
    "Microsoft YaHei UI", "Microsoft YaHei", "SimHei", "SimSun",
    "Noto Sans CJK SC", "Source Han Sans SC", "PingFang SC",
)


def apply_ui_font(app: Any, QtGui: Any) -> str:
    """给应用挑一个存在的中文字体；返回选中的字体族名（找不到返回空串）。"""
    families = set(QtGui.QFontDatabase.families())
    for family in FONT_CANDIDATES:
        if family in families:
            app.setFont(QtGui.QFont(family, 10))
            return family
    return ""


def start_mock_backend(config: AppConfig) -> Any:
    """启动内置 mock 服务，并把配置指向它（离线演示用）。"""
    from .mockserver import start_mock_server

    server = start_mock_server()
    base = server.base_url.rstrip("/")
    # 离线演示用**独立的会话文件**：即使别处漏了守卫，也绝不可能覆盖用户真实的
    # qk_state.json（真实事故：演示界面扫码一次，真实 CASTGC 会话被 mock 会话顶掉）。
    config.session.path = f"{config.session.path}.mock"
    config.jwgl.platform = "kingosoft"
    config.jwgl.kingosoft_base_url = base
    config.jwgl.cas_service = f"{base}/caslogin"
    config.cas.login_url = f"{base}/lyuapServer/login"
    return server


def run_gui(config: AppConfig, *, mock: bool = False, screenshot: str | None = None,
            argv: Sequence[str] | None = None) -> int:
    """启动图形界面（阻塞到窗口关闭）；返回进程退出码。"""
    QtCore, QtGui, QtWidgets = load_qt()  # 缺失时抛 QtMissingError，由调用方处理
    prepare_fonts()  # 必须在 QApplication 之前（离屏平台默认没有字体）
    mock_server = start_mock_backend(config) if mock else None
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(list(argv or []))
    apply_ui_font(app, QtGui)
    window = MainWindow(config, mock_server=mock_server)
    window.show()
    app.processEvents()
    if screenshot:
        window.render_to(screenshot)
        window.append_log("已按 --screenshot 要求保存截图，随后退出")
        window.close()
        return 0
    return int(app.exec())
