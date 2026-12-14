from types import SimpleNamespace

import pytest
from conftest import trig

from person_bot.cards import Cards
from person_bot.effects import Effects
from person_bot.feishu.api import SEQ_CONFLICT, Sent
from person_bot.feishu.cardsync import CardSync
from person_bot.ids import key
from person_bot.outbox import Outbox
from tests.test_pause import pause

T1 = trig("om_1", chat="oc_g")
ANSWER = "根据以往记录，这个报错通常是 docker 重启后登录服务比 MySQL 先启动。"
OK = Sent(True, False, 0, "success", None)
FAIL = Sent(False, False, 500, "busy", None)


class FakeApi:
    def __init__(self):
        self.calls = []
        self.fail = {}      # 方法名 → 剩余失败次数（-1 一直失败）
        self.fail_at = {}   # 方法名 → 第几次调用（从 1 起）失败一次
        self.result = {}    # 方法名 → 失败时返回的 Sent
        self.count = {}

    def _r(self, name, value=None):
        self.count[name] = self.count.get(name, 0) + 1
        if self.fail_at.get(name) == self.count[name]:
            return self.result.get(name, FAIL)
        left = self.fail.get(name, 0)
        if left:
            self.fail[name] = left - 1 if left > 0 else -1
            return self.result.get(name, FAIL)
        return Sent(True, False, 0, "success", value)

    def card_create(self, card):
        self.calls.append(("card_create", card))
        return self._r("card_create", "c1")

    def card_send(self, card_id, *, reply_to, chat_id, open_id, uuid):
        self.calls.append(("card_send", card_id, dict(reply_to=reply_to, chat_id=chat_id, open_id=open_id,
                                                      uuid=uuid)))
        return self._r("card_send", "om_card")

    def card_update(self, card_id, card, seq):
        self.calls.append(("card_update", card, seq))
        return self._r("card_update")

    def card_streaming(self, card_id, on, seq):
        self.calls.append(("card_streaming", on, seq))
        return self._r("card_streaming")

    def card_text(self, card_id, element_id, text, seq):
        self.calls.append(("card_text", element_id, text, seq))
        return self._r("card_text")


@pytest.fixture
def env(store):
    fx = Effects(store)
    ob = Outbox(store, fx)
    cards = Cards(store, fx, ob)
    api = FakeApi()
    with store.tx() as tx:
        tx.put("ticket", "t1", {"id": "t1", "mandate": {"trigger_id": T1.id}})
    return SimpleNamespace(store=store, cards=cards, api=api, effects=fx,
                           sync=CardSync(store, cards, fx, api))


def tx_do(env, fn):
    with env.store.tx() as tx:
        return fn(tx)


def open_card(env, t=T1, ack="收到"):
    tx_do(env, lambda tx: env.cards.open(tx, trigger=t, ticket_id="t1", worker="qa", ack=ack, now=0.0))


def finish(env, ok=True, text=ANSWER, now=5.0):
    tx_do(env, lambda tx: env.cards.finish(tx, "t1", ok=ok, text=text, now=now, worker="qa"))


def row(env, t=T1):
    return tx_do(env, lambda tx: env.cards.get(tx, t.id))


def outbox_rows(env):
    return tx_do(env, lambda tx: tx.select("outbox", order="seq"))


def effect(env, t=T1):
    return tx_do(env, lambda tx: tx.get("effect", f"card:{t.id}"))


def names(env):
    return [c[0] for c in env.api.calls]


def seqs(env):
    return [c[-1] for c in env.api.calls if c[0] in ("card_update", "card_streaming", "card_text")]


def test_new_card_created_sent_and_saved(env):
    open_card(env)
    assert env.sync.run_once(1.0)["pushed"] == 1
    assert names(env) == ["card_create", "card_send"]
    send = env.api.calls[1][2]
    assert send["reply_to"] is None and send["uuid"] == key("card", T1.id)
    r = row(env)
    assert r["card_id"] == "c1" and r["message_id"] == "om_card" and effect(env) is None


def test_step_update_uses_full_card_update_and_seq(env):
    open_card(env)
    env.sync.run_once(1.0)
    tx_do(env, lambda tx: env.cards.step(tx, "t1", "查知识库", 2.0))
    env.sync.run_once(2.0)
    assert names(env)[-1] == "card_update" and "🔄 **1. 当前处理**" in str(env.api.calls[-1][1]) and "查知识库" in str(env.api.calls[-1][1])
    assert row(env)["seq"] == 2


def test_done_updates_final_answer_once_without_fake_stream(env):
    open_card(env)
    env.sync.run_once(1.0)
    finish(env)
    env.api.calls.clear()
    env.sync.run_once(6.0)
    assert names(env) == ["card_update"]
    assert ANSWER in str(env.api.calls[0][1])
    assert row(env)["streamed_rev"] == row(env)["rev"]
    env.api.calls.clear()
    env.sync.run_once(7.0)
    assert env.api.calls == []


def test_answer_without_prior_card_sends_complete_answer_immediately(env):
    tx_do(env, lambda tx: env.cards.finish(tx, "t1", ok=True, text=ANSWER, now=1.0, trigger=T1, worker="qa"))
    env.sync.run_once(1.0)
    assert names(env) == ["card_create", "card_send"]
    assert ANSWER in str(env.api.calls[0][1])


def test_failed_card_no_streaming(env):
    open_card(env)
    env.sync.run_once(1.0)
    finish(env, ok=False, text="缺权限")
    env.sync.run_once(6.0)
    assert names(env)[-1] == "card_update" and "card_streaming" not in names(env)


def test_restart_after_live_update_failure_sends_latest_snapshot(env):
    open_card(env)
    env.sync.run_once(1.0)
    tx_do(env, lambda tx: env.cards.answer(tx, "t1", "第一段", 2.0, T1.id))
    env.api.fail_at["card_text"] = 2
    assert env.sync.run_once(2.0)["failed"] == 1
    tx_do(env, lambda tx: env.cards.answer(tx, "t1", "第一段\n第二段", 3.0, T1.id))
    env.api.calls.clear()
    env.sync = CardSync(env.store, env.cards, env.effects, env.api)
    env.sync.run_once(3.0)
    assert [c[2] for c in env.api.calls if c[0] == "card_text" and c[1] == "answer"] == ["第一段\n第二段"]
    assert row(env)["streamed_rev"] == row(env)["rev"] and effect(env) is None


def test_seq_conflict_bumps_and_retries(env):
    open_card(env)
    env.sync.run_once(1.0)
    tx_do(env, lambda tx: env.cards.step(tx, "t1", "查日志", 2.0))
    env.api.fail_at["card_update"] = 1
    env.api.result["card_update"] = Sent(False, False, SEQ_CONFLICT, "sequence number compare failed", None)
    assert env.sync.run_once(2.0)["pushed"] == 1
    ups = [c[2] for c in env.api.calls if c[0] == "card_update"]
    assert ups == [1, 102] and effect(env) is None and row(env)["seq"] == 103


def test_gone_target_stops(env):
    open_card(env)
    env.api.fail["card_send"] = 1
    env.api.result["card_send"] = Sent(False, True, 230011, "recalled", None)
    assert env.sync.run_once(1.0)["gone"] == 1
    assert row(env)["phase"] == "closed" and outbox_rows(env) == [] and effect(env) is None


def test_paused_pushes_nothing(env):
    open_card(env)
    pause(env.store, True, 1.0)
    env.sync.run_once(1.0)
    assert env.api.calls == []
    pause(env.store, False, 2.0)
    env.sync.run_once(2.0)
    assert names(env) == ["card_create", "card_send"]


def test_create_fails_3_times_falls_back_to_text(env):
    open_card(env)
    env.api.fail["card_create"] = -1
    stats = [env.sync.run_once(t) for t in (1.0, 100.0, 1000.0)]
    assert stats[-1]["fallback"] == 1
    assert [(r["purpose"], r["text"]) for r in outbox_rows(env)] == [("ack", "收到")]
    assert row(env)["fallback"] is True and effect(env) is None
    calls = len(env.api.calls)
    finish(env, now=1001.0)
    assert [r["text"] for r in outbox_rows(env)] == ["收到", ANSWER]
    env.sync.run_once(2000.0)
    assert len(env.api.calls) == calls


def test_final_answer_update_fails_3_times_sends_text(env):
    open_card(env)
    env.sync.run_once(1.0)
    finish(env)
    env.api.fail["card_update"] = -1
    for t in (6.0, 100.0, 1000.0):
        env.sync.run_once(t)
    assert [(r["purpose"], r["text"]) for r in outbox_rows(env)] == [("answer", ANSWER)]
    assert "答案见下一条" in str(env.api.calls[-1][1]) and env.api.calls[-1][0] == "card_update"
    assert effect(env) is None


def test_step_update_failure_dropped_after_3(env):
    open_card(env)
    env.sync.run_once(1.0)
    tx_do(env, lambda tx: env.cards.step(tx, "t1", "查日志", 2.0))
    env.api.fail["card_update"] = -1
    for t in (2.0, 100.0, 1000.0):
        env.sync.run_once(t)
    assert effect(env) is None and outbox_rows(env) == [] and row(env)["fallback"] is False


def test_change_during_push_is_not_lost(env):
    """推送期间卡片又有新步骤：回写同步字段不能覆盖掉新步骤，下一轮再推。"""
    open_card(env)
    orig = env.api.card_send

    def send_and_change(*a, **kw):
        tx_do(env, lambda tx: env.cards.step(tx, "t1", "新步骤", 1.5))
        return orig(*a, **kw)
    env.api.card_send = send_and_change
    env.sync.run_once(1.0)
    assert row(env)["steps"] == ["新步骤"] and row(env)["card_id"] == "c1"
    assert effect(env) is not None
    env.sync.run_once(2.0)
    assert names(env)[-1] == "card_update"


def test_unexpected_exception_counts_as_failure(env):
    open_card(env)

    def boom(card):
        raise KeyError("x")
    env.api.card_create = boom
    for t in (1.0, 100.0, 1000.0):
        env.sync.run_once(t)
    assert row(env)["fallback"] is True and [r["purpose"] for r in outbox_rows(env)] == ["ack"]


def test_closed_update_failure_keeps_retrying(env):
    open_card(env)
    env.sync.run_once(1.0)
    tx_do(env, lambda tx: env.cards.close(tx, ticket_id="t1", reason="stopped", now=2.0))
    env.api.fail["card_update"] = -1
    for t in (2.0, 100.0, 1000.0, 5000.0):
        env.sync.run_once(t)
    assert effect(env) is not None
    env.api.fail["card_update"] = 0
    env.sync.run_once(9000.0)
    assert effect(env) is None and "已停止" in str(env.api.calls[-1][1])


def test_live_answer_updates_before_ready_without_replaying_prefixes(env):
    open_card(env)
    env.sync.run_once(1.0)
    tx_do(env, lambda tx: env.cards.answer(tx, "t1", "第一段", 2.0, T1.id))
    env.sync.run_once(2.0)
    assert row(env)["phase"] == "running"
    assert [c[2] for c in env.api.calls if c[0] == "card_text" and c[1] == "answer"] == ["第一段"]
    tx_do(env, lambda tx: env.cards.answer(tx, "t1", "第一段\n第二段", 3.0, T1.id))
    env.sync.run_once(3.0)
    assert [c[2] for c in env.api.calls if c[0] == "card_text" and c[1] == "answer"] == ["第一段", "第一段\n第二段"]
    env.api.calls.clear()
    finish(env, text="第一段\n第二段", now=4.0)
    env.sync.run_once(4.0)
    assert "card_text" not in names(env)
    assert env.api.calls[-1][1]["config"]["streaming_mode"] is False


def test_direct_card_remembers_original_thread(env):
    open_card(env)
    env.sync.run_once(1.0)
    send = next(c[2] for c in env.api.calls if c[0] == "card_send")
    assert send["reply_to"] is None and send["chat_id"] == "oc_g"
    with env.store.tx() as tx:
        assert tx.kv_get("feishu-reply-thread:om_card") == T1.threads[0]


def test_final_card_agent_comes_from_ticket_not_model(env):
    with env.store.tx() as tx:
        tx.put("ticket", "t1", {"id": "t1", "cli": "codex", "model": "private-model", "mandate": {"trigger_id": T1.id}})
    open_card(env)
    finish(env)
    env.sync.run_once(6.0)
    card = env.api.calls[0][1]
    assert card["body"]["elements"][-1]["content"] == "🤖 **输出 Agent：Codex**"
    assert "private-model" not in str(card)


def test_long_markdown_fallback_keeps_agent_attribution(env):
    with env.store.tx() as tx:
        tx.put("ticket", "t1", {"id": "t1", "cli": "codex", "mandate": {"trigger_id": T1.id}})
    open_card(env)
    text = "### 结果\n\n" + "完整正文。" * 150
    finish(env, text=text)
    env.api.fail["card_create"] = -1
    for at in (6., 100., 1000.):
        env.sync.run_once(at)
    result = next(r for r in outbox_rows(env) if r["purpose"] == "answer")
    assert result["text"] == text + "\n\n🤖 输出 Agent：Codex"
