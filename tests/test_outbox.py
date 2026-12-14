from types import SimpleNamespace

import pytest

from person_bot.effects import Effects
from person_bot.outbox import Outbox


@pytest.fixture
def env(store):
    fx = Effects(store)
    return SimpleNamespace(store=store, effects=fx, outbox=Outbox(store, fx))


def q(env, k, ticket="k1", channel="c1", purpose="ack", text="好", worker="coding", now=0.0):
    with env.store.tx() as tx:
        return env.outbox.queue(tx, key=k, ticket_id=ticket, worker=worker, channel=channel, purpose=purpose,
                                text=text, reply_to=None, now=now)


def keys(rows):
    return [r["key"] for r in rows]


def test_reply_order_blocks_until_three_failures(env):
    q(env, "ack1", purpose="ack")
    q(env, "res1", purpose="result")
    assert keys(env.outbox.sendable(now=0.0)) == ["ack1"]
    for _ in range(2):
        env.outbox.failed("ack1", "boom", now=0.0)
    assert "res1" not in keys(env.outbox.sendable(now=10_000.0))
    env.outbox.failed("ack1", "boom", now=0.0)
    assert "res1" in keys(env.outbox.sendable(now=10_000.0))
    assert keys(env.outbox.problems()) == ["ack1"]


def test_gone_message_is_dropped_forever(env):
    q(env, "a")
    env.outbox.gone("a", "230011 已撤回", now=1.0)
    assert q(env, "a") is False
    assert env.outbox.sendable(now=99.0) == []
    assert env.effects.due("reply", 1e9, 10) == []


def test_other_ticket_not_blocked(env):
    q(env, "a1", ticket="k1")
    q(env, "b1", ticket="k2")
    assert keys(env.outbox.sendable(now=0.0)) == ["a1", "b1"]


def test_sent_unblocks_next(env):
    q(env, "a1")
    q(env, "a2", purpose="result")
    env.outbox.sent("a1", now=1.0)
    assert keys(env.outbox.sendable(now=1.0)) == ["a2"]


def test_same_key_keeps_first_text(env):
    assert q(env, "a", text="第一句") is True
    assert q(env, "a", text="第二句") is False
    assert env.outbox.sendable(now=0.0)[0]["text"] == "第一句"


def test_length_limits_by_worker(env):
    with pytest.raises(ValueError):
        q(env, "c", text="字" * 101, worker="coding")
    assert q(env, "q", text="字" * 500, worker="qa") is True
    with pytest.raises(ValueError):
        q(env, "n", text="字" * 101, worker=None)


def test_withdraw_unsent_attention(env):
    q(env, "att", purpose="attention")
    env.outbox.withdraw("att", now=1.0)
    assert env.outbox.sendable(now=1.0) == []
