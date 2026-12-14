import pytest

from person_bot.feishu.api import Sent, classify


@pytest.mark.parametrize("code,msg,expect", [
    (0, "success", "ok"), (230011, "message recalled", "gone"), (230002, "Bot is not in the chat", "gone"),
    (99992354, "not a valid {open_message_id}", "gone"), (230099, "Message Not Found", "gone"),
    (230099, "busy", "retry"), (99991400, "rate limit", "retry"), (-1, "network", "retry")])
def test_classify(code, msg, expect):
    assert classify(code, msg) == expect


def test_sent_from_code():
    assert Sent.of(230011, "recalled", None) == Sent(False, True, 230011, "recalled", None)
    assert Sent.of(0, "success", "om_1").ok


# ---- CardKit ----
import json
from types import SimpleNamespace

from person_bot.feishu.api import SEQ_CONFLICT, FeishuApi


def _resp(code=0, msg="success", **data):
    return SimpleNamespace(code=code, msg=msg, data=SimpleNamespace(**data) if data else None,
                           success=lambda: code == 0)


def _capture(monkeypatch, obj, name, resp):
    seen = []

    def fake(req):
        seen.append(req)
        return resp
    monkeypatch.setattr(obj, name, fake)
    return seen


def test_card_create_returns_card_id(monkeypatch):
    api = FeishuApi("a", "b")
    seen = _capture(monkeypatch, api.client.cardkit.v1.card, "create", _resp(card_id="c1"))
    s = api.card_create({"schema": "2.0", "header": {"title": "中"}})
    body = seen[0].request_body
    assert s.ok and s.message_id == "c1"
    assert body.type == "card_json" and json.loads(body.data) == {"schema": "2.0", "header": {"title": "中"}}
    assert "中" in body.data  # ensure_ascii=False


def test_card_send_reply_uses_card_id_content(monkeypatch):
    api = FeishuApi("a", "b")
    seen = _capture(monkeypatch, api.client.im.v1.message, "reply", _resp(message_id="om_x"))
    s = api.card_send("c1", reply_to="om_1", chat_id=None, open_id=None, uuid="u")
    req = seen[0]
    assert s.ok and s.message_id == "om_x" and req.message_id == "om_1"
    body = req.request_body
    assert body.msg_type == "interactive" and body.uuid == "u" and body.reply_in_thread is True
    assert json.loads(body.content) == {"type": "card", "data": {"card_id": "c1"}}


def test_card_send_without_reply_creates_in_chat_or_dm(monkeypatch):
    api = FeishuApi("a", "b")
    seen = _capture(monkeypatch, api.client.im.v1.message, "create", _resp(message_id="om_y"))
    api.card_send("c1", reply_to=None, chat_id="oc_1", open_id=None, uuid="u")
    api.card_send("c1", reply_to=None, chat_id=None, open_id="ou_1", uuid="u2")
    assert [(r.receive_id_type, r.request_body.receive_id) for r in seen] == [("chat_id", "oc_1"), ("open_id", "ou_1")]


def test_card_update_body(monkeypatch):
    api = FeishuApi("a", "b")
    seen = _capture(monkeypatch, api.client.cardkit.v1.card, "update", _resp())
    assert api.card_update("c1", {"x": 1}, 7).ok
    req = seen[0]
    assert req.card_id == "c1" and req.request_body.sequence == 7
    assert req.request_body.card.type == "card_json" and json.loads(req.request_body.card.data) == {"x": 1}


def test_card_streaming_body(monkeypatch):
    api = FeishuApi("a", "b")
    seen = _capture(monkeypatch, api.client.cardkit.v1.card, "settings", _resp())
    api.card_streaming("c1", True, 3)
    assert json.loads(seen[0].request_body.settings) == {"config": {"streaming_mode": True}}
    assert seen[0].request_body.sequence == 3


def test_card_text_body(monkeypatch):
    api = FeishuApi("a", "b")
    seen = _capture(monkeypatch, api.client.cardkit.v1.card_element, "content", _resp())
    api.card_text("c1", "answer", "部分答案", 4)
    req = seen[0]
    assert (req.card_id, req.element_id, req.request_body.content, req.request_body.sequence) == \
        ("c1", "answer", "部分答案", 4)


def test_card_call_failure_and_exception(monkeypatch):
    api = FeishuApi("a", "b")
    _capture(monkeypatch, api.client.cardkit.v1.card, "update", _resp(SEQ_CONFLICT, "sequence number compare failed"))
    s = api.card_update("c1", {}, 1)
    assert not s.ok and not s.gone and s.code == SEQ_CONFLICT == 300317

    def boom(req):
        raise OSError("net")
    monkeypatch.setattr(api.client.cardkit.v1.card_element, "content", boom)
    assert api.card_text("c1", "answer", "x", 2) == Sent(False, False, -1, "net", None)
