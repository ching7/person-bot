"""机器人所在的群（事实层）：进群、被移出、解散、对账。只记事实，不进配置、不触发规则版本。"""
import copy
from types import SimpleNamespace

import pytest
from tests.feishu.fixtures import EV_BOT_ADDED, OWNER

from person_bot.feishu.groups import GroupReconciler, active_groups, groups
from person_bot.feishu.live import LiveFeed
from person_bot.feishu.poll import remember_chat
from person_bot.intake import Intake
from person_bot.tickets import Tickets


class Nop:
    def enqueue(self, *a, **k): pass
    def queue(self, *a, **k): return True
    def withdraw(self, *a, **k): pass


def event(kind: str, chat: str = "oc_g2", event_id: str = "ev"):
    e = copy.deepcopy(EV_BOT_ADDED)
    e["header"] = e["header"] | {"event_id": event_id, "event_type": kind}
    e["event"]["chat_id"] = chat
    return e


@pytest.fixture
def env(store, configs):
    clock = SimpleNamespace(now=100.0)
    intake = Intake(store, configs, Tickets(store, configs, Nop(), Nop()))
    feed = LiveFeed(store, configs, intake, "cli_x", "secret", clock=lambda: clock.now)
    return SimpleNamespace(store=store, feed=feed, clock=clock)


def kv(env, k):
    with env.store.tx() as tx:
        return tx.kv_get(k)


def test_bot_added_records_who_and_when(env):
    env.feed.on_bot_added(EV_BOT_ADDED)
    g = kv(env, "feishu-groups")["oc_g2"]
    assert g["joined_at"] == 100.0 and g["added_by"] == OWNER and g["left_at"] is None
    assert kv(env, "feishu-chat-names")["oc_g2"] == "某某项目群"


def test_removed_and_disbanded_mark_left_and_stop_polling(env):
    env.feed.on_bot_added(EV_BOT_ADDED)
    env.clock.now = 200.0
    env.feed.on_bot_deleted(event("im.chat.member.bot.deleted_v1", event_id="ev_del"))
    g = kv(env, "feishu-groups")["oc_g2"]
    assert g["left_at"] == 200.0 and g["left_reason"] == "removed"
    assert "oc_g2" not in kv(env, "feishu-chats")
    env.feed.on_bot_added(event("im.chat.member.bot.added_v1", chat="oc_g3", event_id="ev_add3"))
    env.feed.on_disbanded(event("im.chat.disbanded_v1", chat="oc_g3", event_id="ev_dis"))
    assert kv(env, "feishu-groups")["oc_g3"]["left_reason"] == "disbanded"


def test_rejoin_clears_left(env):
    env.feed.on_bot_added(EV_BOT_ADDED)
    env.feed.on_bot_deleted(event("im.chat.member.bot.deleted_v1", event_id="ev_del"))
    env.clock.now = 300.0
    env.feed.on_bot_added(event("im.chat.member.bot.added_v1", event_id="ev_add2"))
    g = kv(env, "feishu-groups")["oc_g2"]
    assert g["left_at"] is None and g["joined_at"] == 300.0
    assert kv(env, "feishu-chats")["oc_g2"] == "group"


def test_message_updates_seen_at(env):
    from tests.feishu.fixtures import EV_AT_BOT
    env.feed.on_message(EV_AT_BOT)
    chat = EV_AT_BOT["event"]["message"]["chat_id"]
    assert kv(env, "feishu-groups")[chat]["seen_at"] == 100.0


class Api:
    def __init__(self, chats=None, error=None):
        self.chats, self.error = chats or [], error

    def list_chats(self):
        if self.error:
            raise self.error
        return self.chats


def test_reconcile_adds_missing_marks_absent_and_names(store):
    with store.tx() as tx:
        remember_chat(tx, "oc_old", "group", now=0.0)       # 早于记录：只在 feishu-chats 里
        remember_chat(tx, "oc_gone", "group", now=0.0)
        remember_chat(tx, "oc_p", "p2p", now=0.0)
    r = GroupReconciler(store, Api([{"chat_id": "oc_old", "name": "老群"}, {"chat_id": "oc_new", "name": "新群"}]))
    assert r.run_once(50.0) == {"ok": True, "count": 2, "added": ["oc_new"], "left": ["oc_gone"]}
    with store.tx() as tx:
        g, chats, names = tx.kv_get("feishu-groups"), tx.kv_get("feishu-chats"), tx.kv_get("feishu-chat-names")
        assert g["oc_old"]["joined_at"] is None and g["oc_old"]["left_at"] is None
        assert g["oc_new"]["joined_at"] == 50.0 and tx.kv_get("feishu-history:oc_new") == 50.0   # 不回溯旧消息
        assert g["oc_gone"]["left_reason"] == "reconcile" and "oc_gone" not in chats
        assert chats["oc_p"] == "p2p" and "oc_p" not in g                                         # 私聊不算群
        assert names == {"oc_old": "老群", "oc_new": "新群"}
        assert tx.kv_get("feishu-groups-reconcile")["ok"] is True


def test_reconcile_failure_changes_nothing(store):
    with store.tx() as tx:
        remember_chat(tx, "oc_g1", "group", now=0.0)
    r = GroupReconciler(store, Api(error=RuntimeError("网络断了")))
    assert r.run_once(50.0)["ok"] is False
    with store.tx() as tx:
        assert "oc_g1" in tx.kv_get("feishu-chats")
        assert tx.kv_get("feishu-groups-reconcile") == {"at": 50.0, "ok": False, "error": "网络断了"}
    assert [c for c, _ in active_groups(store)] == ["oc_g1"]   # 早于记录的群照常算在群，不会因失败被判退群
    assert groups(store)["oc_g1"]["joined_at"] is None


def test_gone_while_polling_marks_left(store):
    from tests.feishu.test_poll import FakeApi
    from person_bot.feishu.api import ApiError
    from person_bot.feishu.poll import HistoryPoller
    from person_bot.config import ConfigStore
    with store.tx() as tx:
        remember_chat(tx, "oc_g1", "group", now=0.0)
    api = FakeApi()
    api.pages[("chat", "oc_g1")] = [ApiError(230002, "Bot is not in the chat")]
    HistoryPoller(store, ConfigStore(store), None, api).poll_chats(now=10.0)
    with store.tx() as tx:
        assert tx.kv_get("feishu-groups")["oc_g1"]["left_reason"] == "gone"
    assert groups(store)["oc_g1"]["left_at"] == 10.0
