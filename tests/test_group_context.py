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


def card_of(env, trigger):
    with env.store.tx() as tx:
        return env.cards.get(tx, trigger.id)


def test_followup_to_bot_opens_card_before_worker_runs(env):
    """追问一进工单就先发「正在处理」卡片，不等 worker 自己 ack（否则对方要空等一两分钟）。"""
    t, _ = task(env)
    follow = save_trigger(env, "follow", chat="oc_g", at=130, addressed=Addressed.mention_bot)
    with env.store.tx() as tx:
        env.tickets.attach(tx, t.id, follow.id, 131)
    row = card_of(env, follow)
    assert row is not None and row["phase"] == "running" and row["ack"] == "" and row["ticket_id"] == t.id
    assert env.tickets.ack(t.id, follow.id, "在看新截图", 140)  # worker 的 ack 补在同一张卡片上
    assert card_of(env, follow)["ack"] == "在看新截图"


def test_followup_resuming_ended_ticket_opens_card(env):
    t, _ = task(env)
    follow = save_trigger(env, "follow", chat="oc_g", at=130, addressed=Addressed.mention_bot)
    with env.store.tx() as tx:
        env.tickets.end(tx, t.id, "completed", 120)
        assert env.tickets.resume_or_reject(tx, t.id, follow, 131)
    assert card_of(env, follow)["phase"] == "running"


def test_thread_chatter_not_addressed_to_bot_opens_no_card(env):
    """没 @ bot 的话题内消息、白名单外的人的消息只作上下文，worker 可能不回，不能挂一张空卡片。"""
    t, _ = task(env)
    plain = save_trigger(env, "plain", chat="oc_g", at=130)
    outsider = save_trigger(env, "outsider", actor="ou_w", chat="oc_g", at=131, addressed=Addressed.mention_bot)
    with env.store.tx() as tx:
        env.tickets.deliver(tx, t.id, plain, True, 132)
        env.tickets.deliver(tx, t.id, outsider, False, 133)
    assert card_of(env, plain) is None and card_of(env, outsider) is None


def received(env, msg, now=200.0, **kw):
    """真实收件：返回 trigger 和它所在研判批次的 eval_id。"""
    kw.setdefault("addressed", Addressed.mention_bot)
    t = trig(msg, chat="oc_new", at=now - 1, **kw)
    result = env.intake.receive(t, now)
    batches = env.evals.start_ready(now) if result == "queued" else []
    return t, result, (batches[0].eval_id if batches else None)


def test_message_to_bot_gets_card_before_router_decides(env):
    t, result, _ = received(env, "new")
    row = card_of(env, t)
    assert result == "queued"
    assert row["phase"] == "running" and row["ticket_id"] is None and row["started_at"] == 200.0
    with env.store.tx() as tx:
        assert tx.select("effect", "kind='card'")  # 已排队推送，不等 router


def test_accept_turns_receipt_card_into_ticket_card(env):
    t, _, eval_id = received(env, "new")
    out = env.evals.decide(eval_id, [{"trigger_id": t.id, "kind": "accept", "worker": "qa", "title": "查一下",
                                      "ack": "在查", "category": "其他"}], 207.0)
    row = card_of(env, t)
    assert out[0]["ok"] and row["ticket_id"] == out[0]["ticket_id"] and row["worker"] == "qa"
    assert row["phase"] == "running" and row["ack"] == "在查"
    assert row["started_at"] == 200.0  # 用时从收到消息算起，不从接单算起


def test_ignore_turns_receipt_card_into_friendly_notice(env):
    from person_bot.feishu.card import DISMISS_TEXT, render
    t, _, eval_id = received(env, "new")
    assert env.evals.decide(eval_id, [{"trigger_id": t.id, "kind": "ignore", "reason": "闲聊"}], 207.0)[0]["ok"]
    row = card_of(env, t)
    title, body = DISMISS_TEXT["ignored"]
    assert row["phase"] == "closed" and row["note"] == title and row["answer"] == body
    card = render(row, 208.0)
    assert card["header"]["title"]["content"] == title and card["header"]["template"] == "grey"
    assert [e.get("content") for e in card["body"]["elements"]] == [body]  # 只有提示，没有空的「思路与进展」
    assert "闲聊" not in json.dumps(card, ensure_ascii=False)  # router 的内部理由不外露


def test_router_unavailable_closes_receipt_card(env):
    from person_bot.feishu.card import DISMISS_TEXT
    t, _, eval_id = received(env, "new")
    env.evals.relay_dropped(eval_id, 230.0)
    row = card_of(env, t)
    assert row["phase"] == "closed" and row["note"] == DISMISS_TEXT["unavailable"][0]


def test_no_receipt_card_unless_fresh_and_addressed_to_bot(env):
    plain, _, _ = received(env, "plain", addressed=None)
    outsider, _, _ = received(env, "outsider", actor="ou_stranger")
    old = trig("old", chat="oc_new", at=10.0, addressed=Addressed.mention_bot)  # 重启补收的旧消息
    env.intake.receive(old, 5000.0)
    assert card_of(env, plain) is None and card_of(env, outsider) is None and card_of(env, old) is None


def test_requeued_direct_message_requires_current_permission(env):
    dm = trig("dm", chat_type="p2p", addressed=Addressed.direct, at=300)
    assert env.intake.receive(dm, 301) == "queued"
    before = env.configs.current()
    configure(env, whitelist=[p.to_json() for p in before.whitelist if p.open_id != ME])
    [batch] = env.evals.start_ready(302)
    [result] = env.evals.decide(batch.eval_id, [{"trigger_id": dm.id, "kind": "accept",
                                               "worker": "qa", "title": "追问"}], 303)
    assert not result["ok"] and result["error"] == "notWhitelisted"


def test_cannot_open_a_second_ticket_for_an_existing_mandate(env):
    from person_bot.intake import queue_on_thread
    ticket, tr = task(env)
    with env.store.tx() as tx:
        queue_on_thread(tx, tr.threads[0], [tr.id])
    [batch] = env.evals.start_ready(201)
    [result] = env.evals.decide(batch.eval_id, [{"trigger_id":tr.id, "kind":"accept", "worker":"qa"}], 202)
    assert not result["ok"] and result["error"] == "alreadyAccepted"
    with env.store.tx() as tx:
        assert [t["id"] for t in tx.select("ticket")] == [ticket.id]


def test_playground_cannot_attach_to_a_real_ticket_even_for_same_owner(env):
    from person_bot.playground import Playground
    ticket, _ = task(env, actor=env.configs.current().owner_open_id)
    pg = Playground(env.store, env.configs, env.intake, env.outbox)
    code, sent = pg.send({"text": "模拟追问"}, 200)
    assert code == 200
    [b] = env.evals.start_ready(201)
    [result] = env.evals.decide(b.eval_id, [{"trigger_id": sent["trigger_id"], "kind": "attach",
                                            "ticket_id": ticket.id}], 202)
    assert not result["ok"]
    with env.store.tx() as tx:
        assert not any(ch.startswith("web:") for ch in env.tickets.load(tx, ticket.id).subscriptions)


def test_context_names_where_an_earlier_ticket_worked(env):
    """同群上一张工单在哪个目录干的，带给下一张：定位阶段不用从头找仓库；只是参考，这次不一定相同。"""
    configure(env, group_context_window_s=600, group_context_rounds=5)
    t, source = task(env, "earlier", at=100)
    current = save_trigger(env, "request", chat="oc_g", at=200, text="当前请求")
    with env.store.tx() as tx:
        row = tx.get("ticket", t.id)
        tx.put("ticket", t.id, row | {"directory": "/repos/cpp-review", "gitee_repo": "ns/cpp-review"},
               open=1, created_at=row["created_at"])
        tx.put("card", source.id, {"phase": "done", "answer": "结论：超时", "ended_at": 150, "ticket_id": t.id},
               ticket=t.id, state="done")
        [turn] = Tickets.group_rounds(tx, current, env.configs.current())
        assert turn["worked_in"] == "/repos/cpp-review（Gitee ns/cpp-review）"
        assert "worked_in" in group_context(tx, current, env.configs.current()).split("```json")[0]   # 说明里交代了含义


def test_message_unread_when_the_ticket_ended_is_attached_back_by_the_router(env):
    """整条链路（T-0055）：引用工单话题的补充还排在 CLI 里，工单结束 → 放回研判 → router 接回 → 原工单恢复、重新送达。"""
    t, source = task(env)
    more = trig("more", actor=ME, chat="oc_g", thread=source.threads[0], at=110, addressed=Addressed.mention_bot,
                text="具体的报错可以参考这个")
    assert env.intake.receive(more, 110) == "delivered"
    env.tickets.report(t.id, Report(ReportState.ready, "第一版结论", 115), 115)
    [batch] = env.evals.start_ready(now=116)
    assert batch.trigger_ids == (more.id,)
    [r] = env.evals.decide(batch.eval_id, [{"trigger_id": more.id, "kind": "attach", "ticket_id": t.id}], now=120)
    assert r["ok"] and r["ticket_id"] == t.id
    with env.store.tx() as tx:
        back = env.tickets.load(tx, t.id)
        redelivered = [i for i in back.inputs if i.trigger_id == more.id and not i.handed_back]
        assert back.state.value == "open" and len(redelivered) == 1
        assert tx.get("effect", f"delivery:{redelivered[0].id}") and tx.get("effect", f"launch:{t.id}")
