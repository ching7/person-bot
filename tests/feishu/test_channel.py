from types import SimpleNamespace

import pytest

from person_bot.effects import Effects
from person_bot.feishu.api import Sent
from person_bot.channels import OutboxDispatcher
from person_bot.feishu.channel import FeishuChannel
from person_bot.outbox import Outbox


class FakeApi:
    def __init__(self):
        self.calls = []
        self.next = Sent(True, False, 0, "success", "om_new")

    def reply(self, message_id, text, uuid, in_thread=True):
        self.calls.append(("reply", message_id, text, uuid))
        return self.next

    def create(self, chat_id, text, uuid):
        self.calls.append(("create", chat_id, text, uuid))
        return self.next


@pytest.fixture
def env(store):
    fx = Effects(store)
    ob = Outbox(store, fx)
    api = FakeApi()
    return SimpleNamespace(store=store, outbox=ob, api=api, sender=OutboxDispatcher(ob, [FeishuChannel(api, store)]))


def q(env, k, channel="oc_g1:om_1", reply_to=None, text="收到"):
    with env.store.tx() as tx:
        env.outbox.queue(tx, key=k, ticket_id="t1", worker="coding", channel=channel, purpose="ack", text=text,
                         reply_to=reply_to, now=0.0)


def test_reply_is_sent_directly_to_chat(env):
    q(env, "k1", reply_to="om_1")
    assert env.sender.run_once(now=1.0) == {"sent": 1, "gone": 0, "failed": 0}
    assert env.api.calls == [("create", "oc_g1", "收到", "k1")]
    assert env.outbox.sendable(now=1e9) == []


def test_no_reply_to_creates_in_chat(env):
    q(env, "k2", channel="oc_g2:joined")
    env.sender.run_once(now=1.0)
    assert env.api.calls == [("create", "oc_g2", "收到", "k2")]


def test_recalled_target_is_gone(env):
    env.api.next = Sent(False, True, 230011, "recalled", None)
    q(env, "k1", reply_to="om_1")
    assert env.sender.run_once(now=1.0) == {"sent": 0, "gone": 1, "failed": 0}
    assert env.outbox.sendable(now=1e9) == []


def test_transient_failure_retries_later(env):
    env.api.next = Sent(False, False, 99991400, "rate limit", None)
    q(env, "k1", reply_to="om_1")
    assert env.sender.run_once(now=1.0)["failed"] == 1
    assert env.sender.run_once(now=2.0) == {"sent": 0, "gone": 0, "failed": 0}
    env.api.next = Sent(True, False, 0, "success", "om_x")
    assert env.sender.run_once(now=100.0)["sent"] == 1


def test_non_feishu_channel_skipped(env):
    q(env, "k1", channel="gitee:repo#1")
    assert env.sender.run_once(now=1.0) == {"sent": 0, "gone": 0, "failed": 0}
    assert env.api.calls == []


def test_one_crashing_send_does_not_stop_others(env):
    q(env, "k1", reply_to="om_1")
    q(env, "k2", channel="oc_g9:om_9", reply_to="om_9")

    def boom(chat_id, text, uuid):
        if chat_id == "oc_g1":
            raise RuntimeError("boom")
        return Sent(True, False, 0, "success", "om_z")
    env.api.create = boom
    assert env.sender.run_once(now=1.0) == {"sent": 1, "gone": 0, "failed": 1}


def test_direct_text_message_remembers_context(env):
    q(env, "k1", reply_to="om_1")
    env.sender.run_once(now=1.0)
    with env.store.tx() as tx:
        assert tx.kv_get("feishu-reply-thread:om_new") == "oc_g1:om_1"
