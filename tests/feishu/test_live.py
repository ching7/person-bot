import json
from types import SimpleNamespace

import lark_oapi as lark
import pytest
from tests.feishu.fixtures import EV_AT_BOT, EV_BOT_ADDED, EV_BOT_SELF, EV_REPLY_IN_THREAD

from person_bot.feishu.live import LiveFeed
from person_bot.intake import Intake
from person_bot.tickets import Tickets


class Nop:
    def enqueue(self, *a, **k): pass
    def queue(self, *a, **k): return True
    def withdraw(self, *a, **k): pass


@pytest.fixture
def env(store, configs):
    intake = Intake(store, configs, Tickets(store, configs, Nop(), Nop()))
    feed = LiveFeed(store, configs, intake, "cli_x", "secret", clock=lambda: 100.0)
    return SimpleNamespace(store=store, feed=feed)


def test_on_message_records_chat_thread_and_trigger(env):
    assert env.feed.on_message(EV_REPLY_IN_THREAD) in {"queued", "context"}
    with env.store.tx() as tx:
        assert tx.kv_get("feishu-chats")["oc_g1"] == "group"
        assert tx.kv_get("feishu-thread:oc_g1:om_1") == "omt_1"
        assert tx.kv_get("feishu-history:oc_g1") == 100.0


def test_on_message_bot_self_dropped(env):
    assert env.feed.on_message(EV_BOT_SELF) == "dropped"


def test_on_bot_added_registers_group_without_creating_work(env):
    assert env.feed.on_bot_added(EV_BOT_ADDED) == "filtered"
    assert env.feed.on_bot_added(EV_BOT_ADDED) == "duplicate"
    with env.store.tx() as tx:
        assert tx.kv_get("feishu-chats")["oc_g2"] == "group"
        assert not tx.select("thread") and not tx.select("card") and not tx.select("outbox")


def test_redelivered_event_is_duplicate(env):
    assert env.feed.on_message(EV_AT_BOT) == "queued"
    assert env.feed.on_message(EV_AT_BOT) == "duplicate"


def test_main_exits_2_without_credentials(monkeypatch, tmp_path):
    from person_bot.__main__ import main
    monkeypatch.delenv("LARK_TWIN_APP_ID", raising=False)
    monkeypatch.delenv("LARK_TWIN_APP_SECRET", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(SystemExit) as e:
        main(["serve", "--state", str(tmp_path / "state")])
    assert e.value.code == 2


# ---- 审阅修复 ----
def test_bot_added_resets_history_cursor(env):
    from person_bot.feishu.poll import remember_chat
    with env.store.tx() as tx:
        remember_chat(tx, "oc_g2", "group", now=0.0)
    env.feed.on_bot_added(EV_BOT_ADDED)
    with env.store.tx() as tx:
        assert tx.kv_get("feishu-history:oc_g2") == 100.0


def test_watchdog_trips_after_long_disconnect():
    from person_bot.feishu.live import ConnectionState
    s = ConnectionState(now=0.0)
    assert s.healthy(now=10.0, limit=300)
    s.lost(now=10.0)
    assert s.healthy(now=200.0, limit=300) and not s.healthy(now=311.0, limit=300)
    s.restored()
    assert s.healthy(now=10_000.0, limit=300)


def test_redact_query_strips_ws_credentials():
    import logging
    from person_bot.__main__ import RedactQuery
    r = logging.LogRecord("Lark", logging.INFO, "", 0, "connected to wss://h/ws/v2?fpid=1&access_key=abc&ticket=t1", None, None)
    RedactQuery().filter(r)
    assert "abc" not in r.getMessage() and "t1" not in r.getMessage() and "wss://h/ws/v2" in r.getMessage()


def test_sdk_console_logger_is_redacted_too(tmp_path):
    import logging

    import lark_oapi  # noqa: F401  # 导入时 SDK 会给 "Lark" 日志器挂上自己的终端处理器
    from person_bot.__main__ import RedactQuery, configure_logging
    configure_logging(tmp_path)
    lark_logger = logging.getLogger("Lark")
    assert lark_logger.handlers and all(any(isinstance(f, RedactQuery) for f in h.filters) for h in lark_logger.handlers)
    for h in logging.getLogger().handlers:
        logging.getLogger().removeHandler(h)


def test_main_exits_3_when_port_busy(monkeypatch, tmp_path):
    import socket

    from person_bot.__main__ import main
    monkeypatch.setenv("LARK_TWIN_APP_ID", "cli_x")
    monkeypatch.setenv("LARK_TWIN_APP_SECRET", "s")
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen()
    try:
        with pytest.raises(SystemExit) as e:
            main(["serve", "--state", str(tmp_path / "state"), "--port", str(busy.getsockname()[1])])
        assert e.value.code == 3
    finally:
        busy.close()
        import logging
        for h in list(logging.getLogger().handlers):
            logging.getLogger().removeHandler(h)
            h.close()


def _frame(kind, payload):
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame
    frame = Frame(SeqID=1, LogID=1, service=1, method=1)
    for k, v in (("type", kind), ("message_id", "m1"), ("trace_id", "t1"), ("sum", "1"), ("seq", "0")):
        h = frame.headers.add()
        h.key, h.value = k, v
    frame.payload = json.dumps(payload).encode()
    return frame


def test_card_callback_frames_leave_a_trace(caplog):
    """对方说「点了报超时」时，靠这几行分清：没推过来、推来的是 SDK 直接丢弃的帧、还是到了但处理慢了。"""
    import asyncio
    import time
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse
    from person_bot.feishu.live import _Client
    sent = []

    async def write(data):
        sent.append(data)
    handler = (lark.EventDispatcherHandler.builder("", "")
               .register_p2_card_action_trigger(lambda d: P2CardActionTriggerResponse({"toast": {"content": "ok"}})).build())
    client = _Client("cli_x", "secret", event_handler=handler)
    client._write_message = write
    click = {"schema": "2.0", "header": {"event_type": "card.action.trigger", "create_time": str(int((time.time() - 2) * 1e6))},
             "event": {"action": {"value": {"vote": "up"}}}}
    with caplog.at_level("INFO", logger="person_bot.feishu.frame"):
        asyncio.run(client._handle_data_frame(_frame("event", click)))
        asyncio.run(client._handle_data_frame(_frame("card", {"open_id": "ou_1", "action": {"value": {"vote": "up"}}})))
    assert len(sent) == 1                                                    # event 帧照常应答；card 帧 SDK 不应答
    assert "卡片回调帧 message_id=m1 trace_id=t1 飞书生成后 2." in caplog.text and "毫秒" in caplog.text
    assert "SDK 不处理的 card 帧 message_id=m1 trace_id=t1" in caplog.text and '"vote": "up"' in caplog.text

