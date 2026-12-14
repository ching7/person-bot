"""群聊接续、引用优先与近期上下文的真实收件/研判链路。"""
from dataclasses import replace
from types import SimpleNamespace
import json

import pytest
from conftest import ME, trig
from person_bot.cards import Cards
from person_bot.effects import Effects
from person_bot.evals import Evals
from person_bot.intake import Intake
from person_bot.model import Addressed, Report, ReportState
from person_bot.outbox import Outbox
from person_bot.tickets import Tickets, format_group_context


def group_context(tx, trigger, config):
    return format_group_context(Tickets.group_rounds(tx, trigger, config))


@pytest.fixture
def env(store, configs):
    fx = Effects(store)
    ob = Outbox(store, fx)
    cards = Cards(store, fx, ob)
    tk = Tickets(store, configs, fx, ob, cards=cards)
    return SimpleNamespace(store=store, configs=configs, effects=fx, outbox=ob, cards=cards, tickets=tk,
                           intake=Intake(store, configs, tk), evals=Evals(store, configs, tk, ob, cards=cards))


def save_trigger(env, msg, **kw):
    t = trig(msg, **kw)
    with env.store.tx() as tx:
        tx.put("trigger", t.id, t.to_json(), at=t.at)
    return t


def task(env, msg="first", *, actor=ME, chat="oc_g", at=100):
    source = save_trigger(env, msg, actor=actor, chat=chat, at=at, addressed=Addressed.mention_bot)
    with env.store.tx() as tx:
        t = env.tickets.accept(tx, trigger=source, item={"eval_id": msg, "worker": "qa", "cli": "claude",
                                  "title": msg}, policy_version=env.configs.current().version, now=at)
    return t, source


def configure(env, **changes):
    c = env.configs.current()
    return env.configs.save(changes, c.version, "测试会话配置", 1)


def candidates(env, incoming, now=None):
    with env.store.tx() as tx:
        return env.tickets.group_candidates(tx, incoming, incoming.at if now is None else now,
                                             env.configs.current().group_window_s)


def test_group_candidates_isolate_actor_chat_window_and_stopped(env):
    selected, _ = task(env)
    task(env, "other-person", actor="ou_w")
    task(env, "other-chat", chat="oc_other")
    stopped, _ = task(env, "stopped", at=101)
    with env.store.tx() as tx:
        env.tickets.stop(tx, stopped.id, by_person=True, now=102)
    incoming = trig("next", chat="oc_g", at=1900)
    assert [t.id for t in candidates(env, incoming)] == [selected.id]
    assert candidates(env, replace(incoming, at=1901)) == []
    assert candidates(env, incoming, now=5000) == []  # 历史补收不能唤醒任务


def test_group_window_uses_last_valid_interaction_not_creation(env):
    t, _ = task(env)
    follow = save_trigger(env, "follow", chat="oc_g", at=1500)
    with env.store.tx() as tx:
        env.tickets.deliver(tx, t.id, follow, True, now=1500)
    assert [r.id for r in candidates(env, trig("next", chat="oc_g", at=3200))] == [t.id]
    with env.store.tx() as tx:
        current = env.tickets.load(tx, t.id)
        env.tickets.save(tx, replace(current, reports=(Report(ReportState.ready, "结果", 3000),)))
    assert candidates(env, trig("next2", chat="oc_g", at=4700))


def test_unquoted_group_followup_reaches_router_then_same_worker(env):
    configure(env, groups=[{"chat_id": "oc_g", "receive": "all"}])
    t, _ = task(env)
    incoming = trig("follow", chat="oc_g", at=200, text="继续按每月800算一下费用")
    assert env.intake.receive(incoming, now=200) == "queued"
    batch = env.evals.start_ready(201)[0]
    result = env.evals.decide(batch.eval_id, [{"trigger_id": incoming.id, "kind": "attach", "ticket_id": t.id}], 202)
    assert result[0]["ok"]
    with env.store.tx() as tx:
        current = env.tickets.load(tx, t.id)
        assert incoming.threads[0] in current.subscriptions
        assert any(i.trigger_id == incoming.id and i.owned for i in current.inputs)
        assert len(tx.select("ticket")) == 1
    assert env.intake.receive(incoming, now=203) == "duplicate"


def test_quote_followup_precedes_recent_candidates(env):
    old, original = task(env, "old", at=100)
    task(env, "newer", at=200)
    incoming = trig("reply", chat="oc_g", thread=original.threads[0], at=4000)
    assert env.intake.receive(incoming, now=4000) == "delivered"  # 引用默认不限时
    with env.store.tx() as tx:
        assert any(i.trigger_id == incoming.id for i in env.tickets.load(tx, old.id).inputs)


def test_quote_window_expiry_goes_back_to_judgment(env):
    configure(env, followup_window_s=60)
    _, original = task(env)
    incoming = trig("reply", chat="oc_g", thread=original.threads[0], at=200)
    assert env.intake.receive(incoming, now=200) == "queued"


def test_unwhitelisted_or_other_mentions_do_not_auto_continue(env):
    task(env)
    incoming = trig("outsider", actor="ou_other", chat="oc_g", at=200)
    assert env.intake.receive(incoming, now=200) == "filtered"
    incoming = replace(trig("colleague", chat="oc_g", at=200), meta={"mentioned_ids": ["ou_colleague"]})
    assert env.intake.receive(incoming, now=200) == "context"


def test_group_continuation_can_be_disabled(env):
    configure(env, group_window_s=0)
    task(env)
    assert env.intake.receive(trig("next", chat="oc_g", at=200), now=200) == "context"


def test_recent_context_rounds_time_and_group_boundaries(env):
    configure(env, group_context_window_s=60, group_context_rounds=2)
    save_trigger(env, "too-old", chat="oc_g", at=100, text="不要带入旧消息")
    save_trigger(env, "other-chat", chat="oc_other", at=190, text="不要带入其他群")
    save_trigger(env, "one", chat="oc_g", at=160, text="较早的一轮")
    second = save_trigger(env, "two", chat="oc_g", at=170, text="第二轮")
    third = save_trigger(env, "three", chat="oc_g", at=180, text="第三轮")
    save_trigger(env, "future", chat="oc_g", at=210, text="未来消息")
    current = save_trigger(env, "request", chat="oc_g", at=200, text="当前请求")
    with env.store.tx() as tx:
        tx.put("card", second.id, {"phase": "done", "answer": "已有的机器人回复", "ended_at": 175}, ticket="x", state="done")
        tx.put("card", third.id, {"phase": "done", "answer": "未来才生成的回复", "ended_at": 205}, ticket="x", state="done")
        context = group_context(tx, current, env.configs.current())
    assert "仅作背景" in context and "第二轮" in context and "第三轮" in context
    assert context.index("第二轮") < context.index("第三轮")
    assert "已有的机器人回复" in context
    for excluded in ("旧消息", "其他群", "较早的一轮", "未来消息", "未来才生成", "当前请求"):
        assert excluded not in context


def test_context_disabled_and_private_chats_empty(env):
    save_trigger(env, "old", chat="oc_g", at=100)
    request = save_trigger(env, "new", chat="oc_g", at=200)
    configure(env, group_context_rounds=0)
    with env.store.tx() as tx:
        assert group_context(tx, request, env.configs.current()) == ""
    configure(env, group_context_rounds=10)
    with env.store.tx() as tx:
        assert group_context(tx, replace(request, chat_type="p2p"), env.configs.current()) == ""


def test_recent_group_message_can_start_new_topic(env):
    configure(env, groups=[{"chat_id": "oc_g", "receive": "all"}])
    old, _ = task(env)
    incoming = trig("different", chat="oc_g", at=200, text="换个问题，查一下另一个项目")
    assert env.intake.receive(incoming, 200) == "queued"
    [batch] = env.evals.start_ready(201)
    [result] = env.evals.decide(batch.eval_id, [{"kind": "accept", "trigger_id": incoming.id,
                                               "worker": "qa", "cli": "claude", "title": "新问题"}], 202)
    assert result["ok"] and result["ticket_id"] != old.id


def test_automatic_group_attach_cannot_cross_candidate_scope(env):
    configure(env, groups=[{"chat_id": "oc_g", "receive": "all"}])
    task(env)
    other, _ = task(env, "other-chat", chat="oc_other")
    incoming = trig("follow", chat="oc_g", at=200)
    env.intake.receive(incoming, 200)
    [batch] = env.evals.start_ready(201)
    [result] = env.evals.decide(batch.eval_id, [{"kind": "attach", "trigger_id": incoming.id,
                                               "ticket_id": other.id}], 202)
    assert not result["ok"] and result["error"] == "continuationMismatch"
    with env.store.tx() as tx:
        assert incoming.threads[0] not in env.tickets.load(tx, other.id).subscriptions


def test_completed_task_continuation_keeps_ticket_and_delivers_once(env):
    configure(env, groups=[{"chat_id": "oc_g", "receive": "all"}])
    t, _ = task(env)
    env.tickets.report(t.id, Report(ReportState.ready, "上一轮已完成", 150), 150)
    incoming = trig("follow", chat="oc_g", at=200)
    env.intake.receive(incoming, 200)
    [batch] = env.evals.start_ready(201)
    [result] = env.evals.decide(batch.eval_id, [{"kind": "attach", "trigger_id": incoming.id,
                                               "ticket_id": t.id}], 202)
    assert result["ok"] and result["ticket_id"] == t.id
    with env.store.tx() as tx:
        current = env.tickets.load(tx, t.id)
        inputs = [i for i in current.inputs if i.trigger_id == incoming.id]
        assert len(inputs) == 1 and inputs[0].owned
        assert tx.get("effect", "launch:" + t.id)["payload"]["resume"] is True


@pytest.mark.parametrize("purpose", ["answer", "ack", "attention"])
def test_context_contains_sent_text_reply_and_orders_equal_timestamps(env, purpose):
    first = save_trigger(env, "first", chat="oc_g", at=100, text="第一句")
    save_trigger(env, "same-time-before", chat="oc_g", at=200, text="同秒之前")
    request = save_trigger(env, "request", chat="oc_g", at=200)
    save_trigger(env, "same-time-after", chat="oc_g", at=200, text="同秒之后")
    with env.store.tx() as tx:
        env.outbox.queue(tx, key="reply1", ticket_id=None, worker="qa", channel="oc_g:first",
                         purpose=purpose, text="机器人文字回复", reply_to=first.source_ref, now=110)
    env.outbox.sent("reply1", 110)
    with env.store.tx() as tx:
        env.outbox.queue(tx, key="private-reply", ticket_id=None, worker="qa", channel="user:ou_me",
                         purpose="answer", text="私聊答复不能带进群", reply_to=first.source_ref, now=111)
    env.outbox.sent("private-reply", 111)
    with env.store.tx() as tx:
        context = group_context(tx, request, env.configs.current())
    assert "机器人文字回复" in context and "同秒之前" in context and "同秒之后" not in context
    assert "私聊答复不能带进群" not in context


def test_worker_card_progress_keeps_recent_task_eligible(env):
    t, source = task(env)
    with env.store.tx() as tx:
        env.cards.open(tx, trigger=source, ticket_id=t.id, worker="qa", ack="处理中", now=100)
        env.cards.step(tx, t.id, "仍在核对资料", now=2000)
    assert candidates(env, trig("follow", chat="oc_g", at=3000))
    assert candidates(env, trig("old", chat="oc_g", at=1901)) == []  # 不能用未来的进展刷新窗口


def test_queued_group_followup_cannot_bypass_whitelist_change(env):
    configure(env, groups=[{"chat_id": "oc_g", "receive": "all"}])
    old, _ = task(env)
    incoming = trig("follow", chat="oc_g", at=200)
    env.intake.receive(incoming, 200)
    env.evals.start_ready(201)
    c = env.configs.current()
    changed = configure(env, whitelist=[p.to_json() for p in c.whitelist if p.open_id != ME])
    env.evals.policy_changed(changed.version, 202)
    [batch] = env.evals.start_ready(203)
    [result] = env.evals.decide(batch.eval_id, [{"kind": "attach", "trigger_id": incoming.id,
                                               "ticket_id": old.id}], 204)
    assert not result["ok"] and result["error"] == "notWhitelisted"


def test_group_mention_can_attach_same_group_candidate(env):
    old, _ = task(env)
    incoming = trig("at", chat="oc_g", at=200, addressed=Addressed.mention_bot)
    assert env.intake.receive(incoming, 200) == "queued"
    [batch] = env.evals.start_ready(201)
    [result] = env.evals.decide(batch.eval_id, [{"kind": "attach", "trigger_id": incoming.id,
                                                 "ticket_id": old.id}], 202)
    assert result["ok"] and result["ticket_id"] == old.id


def test_expired_quote_can_still_attach_to_its_original_thread(env):
    configure(env, followup_window_s=60, group_window_s=60)
    old, original = task(env)
    incoming = trig("reply", chat="oc_g", thread=original.threads[0], at=200)
    assert env.intake.receive(incoming, 200) == "queued"
    [batch] = env.evals.start_ready(201)
    [result] = env.evals.decide(batch.eval_id, [{"kind": "attach", "trigger_id": incoming.id,
                                                 "ticket_id": old.id}], 202)
    assert result["ok"] and result["ticket_id"] == old.id


@pytest.mark.parametrize("has_candidate", [False, True])
def test_group_mention_cannot_attach_ticket_from_another_group(env, has_candidate):
    if has_candidate:
        task(env)
    other, _ = task(env, "other", chat="oc_other")
    incoming = trig("at", chat="oc_g", at=200, addressed=Addressed.mention_bot)
    assert env.intake.receive(incoming, 200) == "queued"
    [batch] = env.evals.start_ready(201)
    [result] = env.evals.decide(batch.eval_id, [{"kind": "attach", "trigger_id": incoming.id,
                                                 "ticket_id": other.id}], 202)
    assert not result["ok"] and result["error"] == "continuationMismatch"


@pytest.mark.parametrize("kind", ["attach", "accept"])
def test_queued_group_mention_cannot_bypass_whitelist_change(env, kind):
    old, _ = task(env)
    incoming = trig("at", chat="oc_g", at=200, addressed=Addressed.mention_bot)
    assert env.intake.receive(incoming, 200) == "queued"
    env.evals.start_ready(201)
    c = env.configs.current()
    changed = configure(env, whitelist=[p.to_json() for p in c.whitelist if p.open_id != ME])
    env.evals.policy_changed(changed.version, 202)
    [batch] = env.evals.start_ready(203)
    [result] = env.evals.decide(batch.eval_id, [{"kind": kind, "trigger_id": incoming.id,
                                                 "ticket_id": old.id, "worker": "qa"}], 204)
    assert not result["ok"] and result["error"] == "notWhitelisted"


def test_default_group_receive_only_queues_mentions(env):
    task(env)
    assert env.intake.receive(trig("next", chat="oc_g", at=200), now=200) == "context"
    assert env.intake.receive(trig("at", chat="oc_g", at=201, addressed=Addressed.mention_bot), now=201) == "queued"


def test_receive_mention_disables_unaddressed_continuation_but_keeps_mentions(env):
    configure(env, groups=[{"chat_id": "oc_g", "receive": "mention"}])
    task(env)
    assert env.intake.receive(trig("next", chat="oc_g", at=200), now=200) == "context"
    assert env.intake.receive(trig("at", chat="oc_g", at=201, addressed=Addressed.mention_bot), now=201) == "queued"


def test_receive_off_still_delivers_to_existing_ticket_thread(env):
    t, source = task(env)
    configure(env, groups=[{"chat_id": "oc_g", "receive": "off"}])
    reply = trig("reply", chat="oc_g", at=200, thread=source.threads[0], addressed=Addressed.mention_bot)
    assert env.intake.receive(reply, now=200) == "delivered"
    assert env.intake.receive(trig("new", chat="oc_g", at=201, addressed=Addressed.mention_bot), now=201) == "filtered"
