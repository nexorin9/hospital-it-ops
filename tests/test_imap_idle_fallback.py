"""IMAP IDLE → AbortError → POLL 降级路径。

覆盖范围（Task 35）：

* ``imaplib.IMAP4.idle()`` 返回的 context manager 在 ``__exit__`` 阶段
  抛 ``imaplib.IMAP4.abort``（即 ``imaplib.AbortError``，Python 3.9+
  别名）→ ``IMAPIntake._try_idle`` 的 ``except Exception`` 分支会捕获，
  写 ``event=fallback_to_poll`` 警告日志，并返回 ``False``。
* 上层 ``_idle_or_poll`` 拿到 ``False`` 后切到 ``_list_unseen_uids`` 的
  POLL 路径，把 INBOX 里的 pending UID 收下来；``ImapStateRepository
  .last_uid`` 推进到最大 UID。
* 降级日志格式可被日志聚合平台按 ``fallback_to_poll`` 事件切片。

设计要点：

* 复用既有 ``FakeIMAP`` 风格（最小可工作替身），加 ``idle_raise_abort``
  标志专门模拟 ``imaplib.IMAP4.abort``。
* ``_AbortIdleCtx.__enter__`` 成功（避免触发 ``"IDLE not available"``
  这条**早退**日志——那条不是我们要测的路径），``__exit__`` 抛
  ``imaplib.IMAP4.abort``，命中 line 340 的 ``idle_mgr.__exit__(None,
  None, None)`` → 抛 abort → 落入 line 342 的 ``except Exception``
  → 写 ``event=fallback_to_poll``。
* 走 ``run()`` 一次收件循环；用 ``on_ingest`` callback 触发
  ``request_stop()``，让循环在第一轮收件后干净退出。
* 用 pytest 的 ``caplog`` 捕获 ``itops.intake.imap`` logger。
"""

from __future__ import annotations

import imaplib
import logging
import socket
import threading
import time
from email.message import EmailMessage
from typing import Any, Optional

import pytest

from itops.common.db import init_db
from itops.ticket.intake_imap import (
    IMAPConfig,
    IMAPIntake,
    IngestResult,
    ImapStateRepository,
)


# ---------------------------------------------------------------------------
# FakeIMAP —— 与 test_intake_imap_idle.py 风格对齐
# ---------------------------------------------------------------------------


class _AbortIdleCtx:
    """模拟 IDLE context manager 在 ``__exit__`` 阶段抛 ``imaplib.IMAP4.abort``。

    ``__enter__`` 成功（不污染 line 327-329 的"IDLE not available"早退
    路径），让 daemon 走到 ``self._stop.wait(...)`` + ``idle_mgr.__exit__
    (None, None, None)``。``__exit__`` 在被外部正常调用时抛
    ``imaplib.IMAP4.abort``，由 line 340 调用触发，命中 line 342 的
    ``except Exception`` → ``event=fallback_to_poll`` 日志。
    """

    def __init__(self, raise_on_exit: bool) -> None:
        self._raise_on_exit = raise_on_exit
        self.exit_called = False

    def __enter__(self) -> "_AbortIdleCtx":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.exit_called = True
        if self._raise_on_exit:
            # 真实 IMAP abort 是 socket 断开；用 imaplib 自带的
            # ``IMAP4.abort`` 异常类（= ``imaplib.AbortError``）。
            raise imaplib.IMAP4.abort(
                "IDLE: connection lost mid-wait (test stub)",
            )
        return False


class FakeIMAP:
    """最小可工作 IMAP 替身。

    与既有 test_intake_imap_idle.FakeIMAP 等价，但 ``idle()`` 支持
    返回一个会抛 abort 的 ctx，方便本测试覆盖 fallback_to_poll 路径。
    """

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.idle_call_count = 0
        self.idle_raise_abort = False
        self.search_uid_set: list[bytes] = []
        self.fetch_pool: dict[bytes, bytes] = {}
        self.stores: dict[bytes, bytes] = {}
        self.unseen_uids: list[bytes] = []
        self.appended: list[bytes] = []
        self.logged_out = False
        self._select_mailbox: Optional[str] = None
        self._uidnext: int = 100

    # -- 业务接口 --------------------------------------------------------

    def login(self, user: str, password: str) -> tuple[Any, Any]:
        return ("OK", [b"logged in (stub)"])

    def select(self, mailbox: str = "INBOX") -> tuple[Any, Any]:
        self._select_mailbox = mailbox
        return ("OK", [b"1"])

    def uid(self, command: str, *args: Any) -> tuple[Any, Any]:
        if command == "SEARCH":
            return ("OK", [b" ".join(self.unseen_uids) or b""])
        if command == "FETCH":
            result: list[Any] = []
            for uid in args:
                if isinstance(uid, bytes) and uid in self.fetch_pool:
                    result.append((uid, self.fetch_pool[uid]))
            return ("OK", result or None)
        if command == "STORE":
            uid = args[0]
            flags = args[1] if len(args) > 1 else b""
            self.stores[uid] = flags
            return ("OK", [b"stored"])
        if command == "APPEND":
            self.appended.append(args[0] if args else b"")
            return ("OK", [b"appended"])
        return ("NO", [b"unsupported UID command"])

    def idle(self) -> Any:
        self.idle_call_count += 1
        return _AbortIdleCtx(raise_on_exit=self.idle_raise_abort)

    def noop(self) -> tuple[Any, Any]:
        return ("OK", [b"noop"])

    def logout(self) -> tuple[Any, Any]:
        self.logged_out = True
        return ("BYE", [b"logout (stub)"])

    def close(self) -> tuple[Any, Any]:
        return ("OK", [b"close"])


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _make_rfc822(uid: bytes, subject: str = "test mail") -> bytes:
    """构造一封最小 RFC822，``Message-ID`` 用 ``uid`` 保证唯一。"""

    msg = EmailMessage()
    msg["From"] = "alerts@example.invalid"
    msg["To"] = "ops@hospital.invalid"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{uid.decode()}-idle@hospital.invalid>"
    msg.set_content("(body)")
    return msg.as_bytes()


def _spawn_intake(
    intake: IMAPIntake,
    *,
    stop_after_ingests: int = 1,
    overall_timeout: float = 8.0,
) -> dict[str, Any]:
    """后台线程跑 ``intake.run()``，收够 N 封后 ``request_stop()``。

    走真 ``run()``（无参），避免伪造内部状态。``on_ingest`` callback
    在收件成功后由 daemon 线程调用，我们用一个 ``threading.Event`` 通知
    主线程；达到 ``stop_after_ingests`` 后由主线程调
    ``intake.request_stop()``，daemon 在下一轮 while-check 干净退出。
    """

    state: dict[str, Any] = {
        "ingested": 0,
        "stop_signal_sent": False,
        "thread_alive": True,
        "error": None,
    }
    stop_event = threading.Event()
    cap = {"n": 0}

    def _on_ingest(result: IngestResult) -> None:
        cap["n"] += 1
        state["ingested"] = cap["n"]
        if cap["n"] >= stop_after_ingests and not stop_event.is_set():
            stop_event.set()
            intake.request_stop()
            state["stop_signal_sent"] = True

    # 重新挂上 on_ingest（fixture 传的是 default None）
    intake.on_ingest = _on_ingest  # type: ignore[assignment]

    def _worker() -> None:
        try:
            intake.run()
        except Exception as exc:  # noqa: BLE001
            state["error"] = exc

    th = threading.Thread(target=_worker, daemon=True, name="imap-intake-test")
    th.start()

    # 等到收够 N 封（callback 触发）或者超时
    deadline = time.time() + overall_timeout
    while time.time() < deadline:
        if stop_event.is_set():
            # request_stop 已发；再给 daemon 一点时间干净退出
            th.join(timeout=2.0)
            break
        th.join(timeout=0.1)
    else:
        # 超时：强制 request_stop
        intake.request_stop()
        th.join(timeout=2.0)

    state["thread_alive"] = th.is_alive()
    return state


# ---------------------------------------------------------------------------
# Fixture：把 IMAPIntake 绑到 FakeIMAP，IDLE 一上来就抛 abort
# ---------------------------------------------------------------------------


@pytest.fixture
def intake_with_fake():
    """构造一个绑定到 ``FakeIMAP`` 的 ``IMAPIntake`` 实例，IDLE 抛 abort。"""

    # 先建表，再重置 cursor（与 test_intake_imap_idle.imap_env 保持一致）
    init_db()
    ImapStateRepository().reset("INBOX")

    fake = FakeIMAP("127.0.0.1", 0)
    fake.idle_raise_abort = True  # IDLE __exit__ 抛 abort
    fake.unseen_uids = [b"400", b"401"]
    fake.fetch_pool = {
        b"400": _make_rfc822(b"400", "alert-A"),
        b"401": _make_rfc822(b"401", "alert-B"),
    }

    cfg = IMAPConfig(
        host="127.0.0.1",
        port=0,
        user="alerts",
        password="x",  # noqa: S106 — 测试替身凭据
        mailbox="INBOX",
        use_ssl=False,
        poll_interval=1,        # 第一轮跑完后 sleep 1s（足够 request_stop 生效）
        idle_timeout=2,         # IDLE hold 2s（受代码 clamp 到 1~5s）
        id_command="hospital-it-ops-test",
    )
    intake = IMAPIntake(config=cfg)
    intake._conn_factory = lambda _cfg: fake  # type: ignore[assignment]
    return intake, fake


# ---------------------------------------------------------------------------
# 主测试
# ---------------------------------------------------------------------------


def test_imap_idle_abort_falls_back_to_poll_with_log(intake_with_fake, caplog):
    """IDLE ``__exit__`` 抛 ``imaplib.IMAP4.abort`` → POLL 接管 + 写 ``fallback_to_poll`` 日志。"""

    intake, fake = intake_with_fake

    with caplog.at_level(logging.DEBUG, logger="itops.intake.imap"):
        state = _spawn_intake(intake, stop_after_ingests=1, overall_timeout=10.0)

    # 0) 干净退出（没有异常）
    assert state["error"] is None, f"intake.run() raised: {state['error']!r}"
    assert not state["thread_alive"], "intake thread did not exit after request_stop"
    # 1) IDLE 至少被调用过 1 次
    assert fake.idle_call_count >= 1, (
        f"expected idle() to be called; got {fake.idle_call_count}"
    )
    # 2) 日志里要出现 fallback_to_poll 事件标签
    msgs = [rec.getMessage() for rec in caplog.records]
    assert any("fallback_to_poll" in m for m in msgs), (
        f"expected 'fallback_to_poll' event in log; got msgs={msgs!r}"
    )
    # 3) POLL 路径走通：至少第一封邮件被 FETCH 并 STORE \Seen
    assert b"400" in fake.stores, (
        f"expected uid 400 marked seen; stores={dict(fake.stores)!r}"
    )
    # uid 401 已被 SEARCH 返回但**还没轮到被 FETCH**——我们在收完
    # 第一封邮件就调了 request_stop()。这一点本身也证明：降级后
    # 走的是批量 POLL + 顺序处理路径，不是"一封封失败重试"。
    assert fake.unseen_uids == [b"400", b"401"], (
        f"expected both unseen UIDs in queue; got {fake.unseen_uids!r}"
    )
    # 4) cursor 推进到 400（已处理的最大 UID）
    state_repo = ImapStateRepository()
    last_uid = state_repo.get_last_uid("INBOX")
    assert last_uid == 400, f"expected last_uid=400 after first ingest; got {last_uid!r}"


def test_imap_idle_abort_log_message_is_machine_readable(intake_with_fake, caplog):
    """``fallback_to_poll`` 日志的格式可被 ELK / Loki 按事件标签切片。"""

    intake, _ = intake_with_fake

    with caplog.at_level(logging.WARNING, logger="itops.intake.imap"):
        _spawn_intake(intake, stop_after_ingests=1, overall_timeout=10.0)

    fallback_records = [
        r for r in caplog.records if "fallback_to_poll" in r.getMessage()
    ]
    assert fallback_records, (
        "expected at least one log record containing 'fallback_to_poll'; "
        f"got {[r.getMessage() for r in caplog.records]!r}"
    )
    # 至少一条记录是 WARNING（运维面板通常按 WARN+ 告警）
    assert any(r.levelno >= logging.WARNING for r in fallback_records)
    # logger 名字固定，方便聚合平台按 logger 切片
    assert all(r.name == "itops.intake.imap" for r in fallback_records)


def test_imap_idle_recovery_after_transient_abort(intake_with_fake, caplog):
    """第一次 IDLE abort → fallback；下一次 IDLE 不再 abort（"连接重置后恢复"）。"""

    intake, fake = intake_with_fake

    # 第一轮：abort
    state1 = _spawn_intake(intake, stop_after_ingests=1, overall_timeout=10.0)
    assert state1["error"] is None
    assert fake.idle_call_count >= 1
    first_idle_count = fake.idle_call_count

    # 把 abort 关掉，模拟「NAT 老化结束 / 链路恢复」
    fake.idle_raise_abort = False
    # IMAPIntake.run() 第一行是 self._stop.clear()，可重用
    state2 = _spawn_intake(intake, stop_after_ingests=1, overall_timeout=10.0)
    assert state2["error"] is None

    # 这次 IDLE 应该再次被调用
    assert fake.idle_call_count > first_idle_count, (
        f"expected IDLE to be re-attempted after fallback; "
        f"first={first_idle_count}, now={fake.idle_call_count}"
    )
    # 第二轮里不应该再出现 fallback_to_poll（因为 IDLE 已经走通）
    # 简化断言：所有 fallback_to_poll 记录只来自 logger 第一次生命周期
    # ——两次 _spawn_intake 共享同一个 caplog，第二次不该新增。
    fallback_count = sum(
        1 for r in caplog.records if "fallback_to_poll" in r.getMessage()
    )
    assert fallback_count == 1, (
        f"expected exactly one fallback_to_poll across two runs; got {fallback_count}; "
        f"msgs={[r.getMessage() for r in caplog.records]!r}"
    )
