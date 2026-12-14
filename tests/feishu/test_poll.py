from types import SimpleNamespace

import pytest
from tests.feishu.fixtures import (CFG, EV_AT_BOT, REST_BOT_REPLY, REST_SAME_AS_EV_AT_BOT, REST_THREAD_HUMAN,
                                   REST_USER)

from person_bot.feishu.api import ApiError
from person_bot.feishu.poll import HistoryPoller, remember_chat, remember_thread
from person_bot.feishu.translate import from_event
from person_bot.ids import key
from person_bot.intake import Intake
from person_bot.model import Ticket
from person_bot.tickets import Tickets

DAY = 86400.0


class FakeApi:
    def __init__(self):
        self.pages, self.messages, self.calls = {}, {}, []

    def list_messages(self, container_type, container_id, *, start_time=None, end_time=None, sort="ByCreateTimeAsc",
                      page_token=None, page_size=50):
        self.calls.append((container_type, container_id, start_time, page_token))
        pages = self.pages.get((container_type, container_id), [[]])
        i = int(page_token[1:]) if page_token else 0
        page = pages[i]
        if isinstance(page, Exception):
            raise page
        return list(page), (f"p{i + 1}" if i + 1 < len(pages) else None)

    def get_message(self, message_id):
        return self.messages.get(message_id)


class Nop:
    def enqueue(self, *a, **k): pass
    def queue(self, *a, **k): return True
    def withdraw(self, *a, **k): pass


@pytest.fixture
def env(store, configs):
    tickets = Tickets(store, configs, Nop(), Nop())
    intake = Intake(store, configs, tickets)
    api = FakeApi()
    return SimpleNamespace(store=store, configs=configs, tickets=tickets, intake=intake, api=api,
                           poller=HistoryPoller(store, configs, intake, api))


def cursor(env, chat):
    with env.store.tx() as tx:
        return tx.kv_get(f"feishu-history:{chat}")


def ticket_on_om1(env, now=1.0):
    t = from_event(EV_AT_BOT, CFG)
    env.intake.receive(t, now=now)
    with env.store.tx() as tx:
        tk = env.tickets.accept(tx, trigger=t, item={"eval_id": "ev", "worker": "coding", "cli": "claude",
                                                     "directory": None, "question": None, "title": "x"},
                                policy_version=1, now=now)
        remember_thread(tx, "oc_g1:om_1", "omt_1")
    return tk


def test_live_then_history_is_one_trigger(env):
    env.intake.receive(from_event(EV_AT_BOT, CFG), now=1.0)
    with env.store.tx() as tx:
        remember_chat(tx, "oc_g1", "group", now=0.0)
    env.api.pages[("chat", "oc_g1")] = [[REST_SAME_AS_EV_AT_BOT]]
    assert env.poller.poll_chats(now=10.0) == 0


def test_first_seen_chat_does_not_backfill(env):
    with env.store.tx() as tx:
        remember_chat(tx, "oc_g1", "group", now=500.0)
        remember_chat(tx, "oc_g1", "group", now=900.0)
    env.poller.poll_chats(now=1000.0)
    assert env.api.calls[0][2] == 500


def test_cursor_advances_with_overlap(env):
    with env.store.tx() as tx:
        remember_chat(tx, "oc_g1", "group", now=0.0)
    env.api.pages[("chat", "oc_g1")] = [[REST_USER]]
    assert env.poller.poll_chats(now=10.0) == 1
    assert cursor(env, "oc_g1") == 5.0


def test_cursor_not_advanced_on_page_failure(env):
    with env.store.tx() as tx:
        remember_chat(tx, "oc_g1", "group", now=0.0)
    env.api.pages[("chat", "oc_g1")] = [[REST_USER], ApiError(99991400, "rate limit")]
    env.poller.poll_chats(now=10.0)
    assert cursor(env, "oc_g1") == 0.0


def test_thread_poll_skips_bot_replies(env):
    tk = ticket_on_om1(env)
    env.api.pages[("thread", "omt_1")] = [[REST_THREAD_HUMAN, REST_BOT_REPLY, REST_SAME_AS_EV_AT_BOT]]
    assert env.poller.poll_threads(now=10.0) == 1
    with env.store.tx() as tx:
        assert tx.get("trigger", key("feishu", "om_r2")) is None
        inputs = Ticket.from_json(tx.get("ticket", tk.id)).inputs
    assert key("feishu", "om_r3") in [i.trigger_id for i in inputs]


def set_cursor(env, thread, at):
    with env.store.tx() as tx:
        tx.kv_set(f"feishu-thread-cursor:{thread}", at)


def test_thread_poll_stops_when_older_than_cursor(env):
    ticket_on_om1(env)
    set_cursor(env, "oc_g1:om_1", 1793952850.0)   # REST_THREAD_HUMAN 在 …900 秒，REST_SAME_AS_EV_AT_BOT 在 …700 秒
    env.api.pages[("thread", "omt_1")] = [[REST_THREAD_HUMAN, REST_SAME_AS_EV_AT_BOT], [REST_USER]]
    env.poller.poll_threads(now=1793952950.0)
    assert [c for c in env.api.calls if c[0] == "thread"] == [("thread", "omt_1", None, None)]


def test_thread_id_looked_up_when_unknown(env):
    t = from_event(EV_AT_BOT, CFG)
    env.intake.receive(t, now=1.0)
    with env.store.tx() as tx:
        env.tickets.accept(tx, trigger=t, item={"eval_id": "ev", "worker": "qa", "cli": "claude", "directory": None},
                           policy_version=1, now=1.0)
    env.api.messages["om_1"] = {"message_id": "om_1", "thread_id": "omt_9"}
    env.api.pages[("thread", "omt_9")] = [[]]
    env.poller.poll_threads(now=10.0)
    assert ("thread", "omt_9", None, None) in env.api.calls


def test_ended_long_ago_thread_not_polled(env):
    tk = ticket_on_om1(env)
    with env.store.tx() as tx:
        env.tickets.end(tx, tk.id, "completed", now=2.0)
    env.poller.poll_threads(now=2.0 + 15 * DAY)
    assert env.api.calls == []


# ---- 审阅修复 ----
from tests.feishu.fixtures import REST_USER as _RU  # noqa: E402


def item(mid, t_ms, sender="ou_x", thread="omt_1", root="om_1", **kw):
    return _RU | {"message_id": mid, "create_time": str(t_ms), "root_id": root, "parent_id": root,
                  "thread_id": thread, "sender": {"id": sender, "id_type": "open_id", "sender_type": "user"},
                  "mentions": None} | kw


def test_thread_poll_recovers_gap_behind_newer_known_message(env):
    ticket_on_om1(env, now=1.0)
    set_cursor(env, "oc_g1:om_1", 10.0)
    m3 = item("om_m3", 30_000, sender="ou_me")
    with env.store.tx() as tx:  # M3 已经从长连接收到，M2 漏了
        from person_bot.feishu.translate import from_rest
        tx.put("trigger", key("feishu", "om_m3"), from_rest(m3, "group", CFG).to_json(), at=30.0)
    env.api.pages[("thread", "omt_1")] = [[m3, item("om_m2", 20_000, sender="ou_me")]]
    env.poller.poll_threads(now=40.0)
    with env.store.tx() as tx:
        assert tx.get("trigger", key("feishu", "om_m2")) is not None


def test_unsubscribed_active_thread_is_polled(env):
    with env.store.tx() as tx:
        remember_thread(tx, "oc_g1:om_7", "omt_7", now=100.0)
    env.api.pages[("thread", "omt_7")] = [[item("om_8", 150_000, sender="ou_me", thread="omt_7", root="om_7",
                                                 mentions=[{"key": "@_user_1", "id": CFG.bot_open_id,
                                                            "name": "bot"}])]]
    assert env.poller.poll_threads(now=200.0) == 1


def test_bad_item_is_skipped_and_cursor_advances(env):
    with env.store.tx() as tx:
        remember_chat(tx, "oc_g1", "group", now=0.0)
    broken = {"message_id": "om_bad", "chat_id": "oc_g1"}  # 缺 create_time
    env.api.pages[("chat", "oc_g1")] = [[broken, REST_USER]]
    assert env.poller.poll_chats(now=10.0) == 1
    assert cursor(env, "oc_g1") == 5.0


def test_one_failing_chat_does_not_stop_others(env):
    with env.store.tx() as tx:
        remember_chat(tx, "oc_g1", "group", now=0.0)
        remember_chat(tx, "oc_g9", "group", now=0.0)
    env.api.pages[("chat", "oc_g1")] = [RuntimeError("boom")]
    env.api.pages[("chat", "oc_g9")] = [[REST_USER | {"chat_id": "oc_g9"}]]
    assert env.poller.poll_chats(now=10.0) == 1
    assert cursor(env, "oc_g1") == 0.0 and cursor(env, "oc_g9") == 5.0


def test_gone_chat_is_forgotten(env):
    with env.store.tx() as tx:
        remember_chat(tx, "oc_g1", "group", now=0.0)
    env.api.pages[("chat", "oc_g1")] = [ApiError(230002, "Bot is not in the chat")]
    env.poller.poll_chats(now=10.0)
    with env.store.tx() as tx:
        assert "oc_g1" not in (tx.kv_get("feishu-chats") or {})


def test_deleted_history_item_is_skipped(env):
    with env.store.tx() as tx:
        remember_chat(tx, "oc_g1", "group", now=0.0)
    env.api.pages[("chat", "oc_g1")] = [[REST_USER | {"deleted": True}]]
    assert env.poller.poll_chats(now=10.0) == 0
