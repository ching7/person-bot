"""群工单的提问与受阻只私聊林晓、必须带推荐做法；她在私聊里的回复送回工单（2026-12-21，T-0054）。"""
import dataclasses
from types import SimpleNamespace

import pytest
from tests.conftest import trig

from person_bot.cards import Cards
from person_bot.config import OWNER_OPEN_ID, ConfigStore
from person_bot.effects import Effects
from person_bot.feishu.channel import FeishuChannel
from person_bot.ids import short
from person_bot.intake import Intake
from person_bot.model import Addressed, Assignment, AssignmentState, Report, ReportState, Ticket
from person_bot.outbox import Outbox
from person_bot.pbapi import PbApi
from person_bot.router.commands import RouterCommands
from person_bot.router.relay import Relay
from person_bot.tickets import Tickets

DM = f"user:{OWNER_OPEN_ID}"
Q, REC = "是否把测试环境的任务链超时调到 120 秒？", "调到 120 秒：只影响测试环境，复测不过再回退"


@pytest.fixture
def env(store):
    cs = ConfigStore(store)
    c = cs.current()
    cs.save({"whitelist": [p.to_json() for p in c.whitelist] + [{"name": "王磊", "open_id": "ou_w"}],
             "directories": [{"path": "~/work/billing", "kind": "code", "description": "计费",
                              "default_cli": "claude", "worktree": False}]}, c.version, "t", 0.0)
    fx = Effects(store)
    ob = Outbox(store, fx)
    relay = Relay(store)
    cards = Cards(store, fx, ob)
    tk = Tickets(store, cs, fx, ob, relay=relay, cards=cards)
    rc = RouterCommands(store, cs, None, tk, ob, clock=lambda: 50.0, cards=cards)
    return SimpleNamespace(store=store, configs=cs, outbox=ob, relay=relay, cards=cards, tickets=tk, rc=rc,
                           intake=Intake(store, cs, tk), pb=PbApi(store, tk, clock=lambda: 9.0, cards=cards))


def accept(env, msg="om_src", chat_type="group", actor="ou_w", now=1.0) -> Ticket:
    chat = "oc_g" if chat_type == "group" else "oc_p"
    t = trig(msg, actor=actor, chat=chat, chat_type=chat_type, thread=f"{chat}:{msg}", at=now,
             addressed=Addressed.mention_bot if chat_type == "group" else Addressed.direct)
    item = {"eval_id": f"ev-{msg}", "kind": "accept", "worker": "coding", "cli": "claude",
            "directory": "~/work/billing", "title": "修超时", "category": "产品 bug"}
    with env.store.tx() as tx:
        tx.put("trigger", t.id, t.to_json(), at=t.at)
        ticket = env.tickets.accept(tx, trigger=t, item=item, policy_version=2, now=now)
        env.cards.open(tx, trigger=t, ticket_id=ticket.id, worker="coding", ack="收到", now=now)
        a = Assignment("a-" + msg, AssignmentState.running, now, None, False, token="tok-" + msg)
        env.tickets.assignment_started(tx, ticket.id, a)
    return load(env, ticket.id)


def load(env, tid) -> Ticket:
    with env.store.tx() as tx:
        return Ticket.from_json(tx.get("ticket", tid))


def outbox(env, channel=None):
    with env.store.tx() as tx:
        return [r for r in tx.select("outbox", order="seq") if channel is None or r["channel"] == channel]


def relayed(env):
    with env.store.tx() as tx:
        return [x["msg_id"] for x in tx.kv_get("relay-queue") or []]


def card(env, t):
    with env.store.tx() as tx:
        return env.cards.get(tx, t.mandate.trigger_id)


def ask(env, t, question=Q, recommend=REC, now=10.0):
    env.tickets.report(t.id, Report(ReportState.progress, "", now, question=question, recommend=recommend), now)


def owner_says(env, text, msg="om_dm", parent=None, at=20.0):
    t = trig(msg, actor=OWNER_OPEN_ID, chat_type="p2p", addressed=Addressed.direct, at=at, text=text)
    if parent:
        t = dataclasses.replace(t, meta={"parent_id": parent})
    return env.intake.receive(t, at)


# ---- 必须带推荐 ----
@pytest.mark.parametrize("body", [{"state": "progress", "summary": "", "question": Q},
                                  {"state": "blocked", "summary": "登不上测试环境"}])
def test_question_and_blocked_need_a_recommendation(env, body):
    accept(env)
    code, out = env.pb.handle("report", "tok-om_src", body)
    assert code == 400 and "--recommend" in out["error"]
    assert env.pb.handle("report", "tok-om_src", body | {"recommend": REC})[0] == 200


def test_overlong_question_is_returned_to_the_worker_at_once(env):
    accept(env)
    code, out = env.pb.handle("report", "tok-om_src", {"state": "progress", "question": "问" * 301, "recommend": REC})
    assert code == 400 and "300" in out["error"]


# ---- 群工单：只私聊本人 ----
def test_group_question_goes_to_owner_dm_with_recommendation(env):
    t = accept(env)
    ask(env, t)
    [row] = outbox(env)
    assert (row["channel"], row["purpose"], row["reply_to"]) == (DM, "attention", None)
    assert f"{short(t.id, t.seq)}「修超时」" in row["text"] and Q in row["text"] and f"推荐：{REC}" in row["text"]
    assert relayed(env) == []                                   # 不经 router，也就不会发到群里
    c = card(env, t)
    assert c["phase"] == "waiting" and Q not in c["note"] and "林晓" in c["note"]
    assert load(env, t.id).attention.recommend == REC           # 后台「等你回答」照旧能看到、能答


def test_router_cannot_post_a_group_question_to_the_group(env):
    t = accept(env)
    ask(env, t)
    code, out = env.rc.cmd_reply({"purpose": "attention", "ticket_id": t.id, "human_action": Q}, 50.0)
    assert code == 400 and "私聊" in out["error"]
    assert [r["channel"] for r in outbox(env)] == [DM]


def test_group_blocked_details_go_to_owner_dm_and_group_only_sees_status(env):
    t = accept(env)
    env.tickets.report(t.id, Report(ReportState.blocked, "登不上客户的测试环境，配置没改", 10.0, recommend=REC), 10.0)
    [row] = outbox(env)
    assert row["channel"] == DM and "登不上客户的测试环境" in row["text"] and f"推荐：{REC}" in row["text"]
    assert relayed(env) == []
    c = card(env, t)
    assert c["phase"] == "waiting" and "登不上" not in c["note"] and "受阻" in c["note"]
    code, out = env.rc.cmd_reply({"purpose": "result", "ticket_id": t.id, "text": "登不上测试环境"}, 50.0)
    assert code == 400 and "私聊" in out["error"]


# ---- 私聊工单：照旧问对方，带上推荐 ----
def test_p2p_question_still_goes_to_the_requester_with_recommendation(env):
    t = accept(env, chat_type="p2p")
    ask(env, t)
    assert outbox(env) == [] and len(relayed(env)) == 1
    code, _ = env.rc.cmd_reply({"purpose": "attention", "ticket_id": t.id, "human_action": Q}, 50.0)
    [row] = outbox(env)
    assert code == 200 and row["channel"] == "oc_p:om_src" and row["text"] == f"{Q}\n推荐：{REC}"


# ---- 本人在私聊里回答 ----
def test_owner_answers_by_quoting_the_dm(env):
    t = accept(env)
    ask(env, t)
    [row] = outbox(env)
    api = SimpleNamespace(send_to_user=lambda open_id, text, uuid: SimpleNamespace(ok=True, message_id="om_ask"))
    FeishuChannel(api, env.store).send(row)
    assert owner_says(env, "可以，只改测试环境", parent="om_ask", at=5000.0) == "owner-answer"   # 引用不受时间窗限制
    t = load(env, t.id)
    assert t.attention is None and t.inputs[-1].owned and t.inputs[-1].text.endswith("可以，只改测试环境")
    assert card(env, t)["phase"] == "running"
    assert outbox(env, DM)[-1]["text"].startswith(short(t.id, t.seq))      # 回一句已转达


def test_owner_answers_the_only_fresh_question_without_quoting_and_can_take_the_recommendation(env):
    t = accept(env)
    ask(env, t)
    assert owner_says(env, "按推荐") == "owner-answer"
    assert REC in load(env, t.id).inputs[-1].text


def test_owner_answers_by_ticket_label_when_several_are_waiting(env):
    a, b = accept(env, "om_a"), accept(env, "om_b")
    ask(env, a)
    ask(env, b, question="另一个问题？")
    assert owner_says(env, "可以", msg="om_d1") == "ambiguous"
    assert load(env, a.id).attention is not None and load(env, b.id).attention is not None
    assert "T-0001" in outbox(env, DM)[-1]["text"] and "T-0002" in outbox(env, DM)[-1]["text"]
    assert owner_says(env, "T-0002 先不改", msg="om_d2") == "owner-answer"
    assert load(env, b.id).attention is None and load(env, b.id).inputs[-1].text.endswith("先不改")
    assert load(env, a.id).attention is not None


def test_owner_reply_resumes_a_blocked_group_ticket(env):
    t = accept(env)
    env.tickets.report(t.id, Report(ReportState.blocked, "登不上测试环境", 10.0, recommend=REC), 10.0)
    assert owner_says(env, "把配置位置发给现场，让他们自己改") == "owner-answer"
    t = load(env, t.id)
    assert t.inputs[-1].owned and "把配置位置发给现场" in t.inputs[-1].text
    assert env.tickets.stage(t, False).value != "blocked"
    assert card(env, t)["phase"] == "running"


def test_stale_question_is_not_answered_by_an_unrelated_dm(env):
    t = accept(env)
    ask(env, t)
    assert owner_says(env, "帮我总结一下今天的群消息", at=10.0 + 1801) != "owner-answer"
    assert load(env, t.id).attention is not None


def test_views_show_the_recommendation_and_router_card_hides_a_private_question(env):
    from person_bot.router.cards import report_card
    from person_bot.views import Views
    t = accept(env)
    ask(env, t)
    t = load(env, t.id)
    assert Views(env.store, env.configs, env.tickets, env.relay)._ticket_row(t, [], {})["recommend"] == REC
    assert Q not in report_card(t, t.reports[-1], 1, private=True)
    assert Q in report_card(t, t.reports[-1], 1)


# ---- 没答复时只私聊提醒一次，群里不加内容 ----
def test_unanswered_question_is_reminded_once_in_dm_only(env):
    t = accept(env)
    ask(env, t, now=10.0)
    before = card(env, t)
    env.tickets.remind_owner_asks(10.0 + 1799)
    assert len(outbox(env)) == 1                                   # 还没到半小时
    env.tickets.remind_owner_asks(10.0 + 1801)
    env.tickets.remind_owner_asks(10.0 + 7200)                     # 只提醒一次
    rows = outbox(env)
    assert [r["channel"] for r in rows] == [DM, DM]
    assert "还在等你答复" in rows[1]["text"] and Q in rows[1]["text"] and short(t.id, t.seq) in rows[1]["text"]
    assert card(env, t) == before                                  # 群里的卡片没有变化


def test_answered_question_is_not_reminded(env):
    t = accept(env)
    ask(env, t, now=10.0)
    owner_says(env, "可以")
    env.tickets.remind_owner_asks(10.0 + 3600)
    assert not any("还在等你答复" in r["text"] for r in outbox(env))


# ---- 结果直发：有卡片的 ready 不再绕 router ----
def test_ready_result_lands_on_the_card_without_the_router(env):
    t = accept(env)
    env.tickets.report(t.id, Report(ReportState.ready, "**结论**：把超时调到 120 秒", 10.0), 10.0)
    c = card(env, t)
    assert c["phase"] == "done" and c["answer"] == "**结论**：把超时调到 120 秒"
    assert relayed(env) == []
    assert load(env, t.id).state.value == "ended"


def test_failed_and_cardless_results_still_go_through_the_router(env):
    t = accept(env)
    env.tickets.report(t.id, Report(ReportState.failed, "克隆失败", 10.0), 10.0)
    assert len(relayed(env)) == 1 and card(env, t)["phase"] == "running"      # 失败说明仍由 router 写一句
    b = accept(env, "om_b")
    with env.store.tx() as tx:
        tx.db.execute("delete from card where id=?", (b.mandate.trigger_id,))
    env.tickets.report(b.id, Report(ReportState.ready, "好了", 11.0), 11.0)
    assert len(relayed(env)) == 2                                             # 没有卡片：照旧由 router 发文本


# ---- 留给本人的待办：半小时没处理同样只私聊提醒一次 ----
def test_unhandled_owner_todo_is_reminded_once(env):
    t = accept(env, chat_type="p2p")
    env.tickets.report(t.id, Report(ReportState.ready, "脚本改好了", 10.0, owner_todo="确认是否对外发布"), 10.0)
    todo = lambda: [r for r in outbox(env, DM) if "确认是否对外发布" in r["text"]]
    env.tickets.remind_owner_todos(10.0 + 1799)
    assert len(todo()) == 1                                        # 还没到半小时：只有最初那条
    env.tickets.remind_owner_todos(10.0 + 1801)
    env.tickets.remind_owner_todos(10.0 + 86400)                   # 只提醒一次
    rows = todo()
    assert len(rows) == 2 and "已经等了 30 分钟" in rows[1]["text"] and short(t.id, t.seq) in rows[1]["text"]
    assert "回复 1：已处理" in rows[1]["text"]


def test_handled_todo_is_not_reminded(env):
    t = accept(env, chat_type="p2p")
    env.tickets.report(t.id, Report(ReportState.ready, "脚本改好了", 10.0, owner_todo="确认是否对外发布"), 10.0)
    with env.store.tx() as tx:
        env.tickets.finish_owner_todo(tx, 20.0, "web")
    env.tickets.remind_owner_todos(10.0 + 3600)
    assert not any("还在等你决定" in r["text"] for r in outbox(env))


def test_ticket_already_asking_the_owner_gets_one_reminder_not_two(env):
    """群工单受阻并留了待办：受阻那条提醒已经在说这张工单，待办不再另发；她答复之后待办还在的，再提醒。"""
    t = accept(env)
    env.tickets.report(t.id, Report(ReportState.blocked, "登不上测试环境", 10.0, recommend="用 29.49 复现",
                                    owner_todo="给测试环境开账号"), 10.0)
    remind = lambda: [r["text"][:2] + ("答复" if "等你答复" in r["text"] else "决定") for r in outbox(env)
                      if r["text"].startswith("提醒")]
    env.tickets.remind_owner_asks(10.0 + 1801)
    env.tickets.remind_owner_todos(10.0 + 1801)
    assert remind() == ["提醒答复"]
    with env.store.tx() as tx:
        env.tickets.owner_reply(tx, t.id, "按推荐", 10.0 + 1900)
    env.tickets.remind_owner_todos(10.0 + 2000)
    assert remind() == ["提醒答复", "提醒决定"]
