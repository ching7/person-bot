"""问答、群总结的回复落到卡片（流式卡片设计 §4.1、§4.1.1、§3 收尾）。"""
from types import SimpleNamespace

import pytest
from tests.executor.test_runner import follow_up, make_ticket

from tests.conftest import as_p2p

from person_bot.cards import Cards
from person_bot.config import ConfigStore
from person_bot.effects import Effects
from person_bot.ids import key
from person_bot.model import Assignment, AssignmentState, Report, ReportState, Ticket, Trigger
from person_bot.outbox import Outbox
from person_bot.pbapi import PbApi
from person_bot.router.commands import RouterCommands
from person_bot.router.relay import Relay
from person_bot.tickets import Tickets
from person_bot.evals import Evals


@pytest.fixture
def env(store, tmp_path):
    cs = ConfigStore(store)
    c = cs.current()
    docs = tmp_path / "docs"
    docs.mkdir()
    cs.save({"directories": [{"path": str(docs), "kind": "doc", "description": "文档", "default_cli": "claude",
                              "worktree": False}],
             "whitelist": [p.to_json() for p in c.whitelist] + [{"name": "王磊", "open_id": "ou_w"}]},
            c.version, "测试", 0.0)
    fx = Effects(store)
    ob = Outbox(store, fx)
    cards = Cards(store, fx, ob)
    tk = Tickets(store, cs, fx, ob, relay=Relay(store), cards=cards)
    ev = Evals(store, cs, tk, ob, cards=cards)
    rc = RouterCommands(store, cs, ev, tk, ob, clock=lambda: 200.0, cards=cards)
    with store.tx() as tx:
        tx.kv_set("router", {"token": "router-tok"})
    pb = PbApi(store, tk, clock=lambda: 200.0, router=rc, is_router=lambda t: t == "router-tok", cards=cards)
    return SimpleNamespace(store=store, tickets=tk, outbox=ob, cards=cards, pb=pb, docs=docs)


def start(env, worker="qa", with_card=True):
    t = make_ticket(env, worker=worker)
    with env.store.tx() as tx:
        env.tickets.assignment_started(tx, t.id, Assignment("a", AssignmentState.running, 100.0, None, False,
                                                            session="pb-T-0001", cli="claude", token="w-tok"))
        if with_card:
            trig = Trigger.from_json(tx.get("trigger", t.mandate.trigger_id))
            env.cards.open(tx, trigger=trig, ticket_id=t.id, worker=worker, ack="收到", now=1.0)
    return t


def card(env, trigger_id):
    with env.store.tx() as tx:
        return env.cards.get(tx, trigger_id)


def outbox(env, purpose=None):
    return [r for r in env.outbox.sendable(1e9) if purpose in (None, r["purpose"])]


def reply(env, **body):
    return env.pb.handle("reply", "router-tok", body)


def test_worker_ack_followup_opens_second_card(env):
    t = start(env)
    follow_up(env, t)
    fid = key("feishu", "om_f")
    assert env.pb.handle("ack", "w-tok", {"trigger_id": fid, "text": "再查一下"})[0] == 200
    assert card(env, fid)["ack"] == "再查一下" and outbox(env, "ack") == []
    assert card(env, t.mandate.trigger_id)["ack"] == "收到"


def test_ready_report_finishes_card_directly(env):
    """有卡片的 ready 由程序直接落到卡片上，不等 router；router 再发同一条结果是空操作。"""
    t = start(env)
    env.tickets.report(t.id, Report(ReportState.ready, "答案正文", 150.0), 150.0)
    c = card(env, t.mandate.trigger_id)
    assert c["phase"] == "done" and c["answer"] == "答案正文"
    assert reply(env, purpose="result", ticket_id=t.id, text="答案正文") == (200, {"queued": False})
    assert card(env, t.mandate.trigger_id)["rev"] == c["rev"] and outbox(env, "result") == []


def test_reply_result_blocked_marks_failed(env):
    t = as_p2p(env.store, start(env))
    env.tickets.report(t.id, Report(ReportState.blocked, "缺权限", 150.0), 150.0)
    assert reply(env, purpose="result", ticket_id=t.id, text="缺文档权限，没法查")[0] == 200
    c = card(env, t.mandate.trigger_id)
    assert c["phase"] == "failed" and c["note"] == "缺文档权限，没法查"


def test_ready_report_over_card_limit_is_rejected(env):
    t = start(env)
    with pytest.raises(ValueError, match="6000"):
        env.tickets.report(t.id, Report(ReportState.ready, "字" * 6001, 150.0), 150.0)
    assert card(env, t.mandate.trigger_id)["phase"] == "running"
    with env.store.tx() as tx:
        assert not Ticket.from_json(tx.get("ticket", t.id)).reports      # 整条报告回滚，worker 精简后重报


def test_reply_answer_goes_to_its_trigger_card(env):
    t = start(env)
    follow_up(env, t)
    fid = key("feishu", "om_f")
    env.tickets.report(t.id, Report(ReportState.progress, "回答追问", 150.0, reply_to=fid), 150.0)
    assert reply(env, purpose="answer", ticket_id=t.id, trigger_id=fid, text="追问的答案")[0] == 200
    c = card(env, fid)
    assert c["phase"] == "done" and c["answer"] == "追问的答案" and outbox(env, "answer") == []
    assert card(env, t.mandate.trigger_id)["phase"] == "running"


def test_reply_attention_text_and_waiting(env):
    t = as_p2p(env.store, start(env))
    env.tickets.report(t.id, Report(ReportState.progress, "s", 150.0, question="用哪个环境？"), 150.0)
    assert reply(env, purpose="attention", ticket_id=t.id, human_action="用哪个环境？")[0] == 200
    [a] = outbox(env, "attention")
    assert a["text"] == "用哪个环境？"
    c = card(env, t.mandate.trigger_id)
    assert c["phase"] == "waiting" and c["note"] == "用哪个环境？"


def test_router_ack_on_qa_opens_card(env):
    t = start(env, with_card=False)
    with env.store.tx() as tx:  # router 自己的 ack 要求 trigger 进过研判（有研判决定）
        tx.put("decision", "d1", {"trigger_id": t.mandate.trigger_id}, at=1.0)
    assert reply(env, purpose="ack", ticket_id=t.id, trigger_id=t.mandate.trigger_id, text="收到")[0] == 200
    assert card(env, t.mandate.trigger_id)["ack"] == "收到" and outbox(env, "ack") == []


def test_end_stopped_closes_cards(env):
    t = start(env)
    with env.store.tx() as tx:
        env.tickets.stop(tx, t.id, by_person=True, now=160.0)
    c = card(env, t.mandate.trigger_id)
    assert c["phase"] == "closed" and c["note"] == "已停止"


def test_end_dropped_closes_cards(env):
    t = start(env)
    env.tickets.report(t.id, Report(ReportState.dropped, "已有人处理", 150.0), 150.0)
    assert card(env, t.mandate.trigger_id)["note"] == "已有人处理，无需回复"


def test_handback_closes_followup_card(env):
    t = start(env)
    follow_up(env, t)
    fid = key("feishu", "om_f")
    env.pb.handle("ack", "w-tok", {"trigger_id": fid, "text": "再查一下"})
    env.tickets.handback(t.id, fid, "别的事", 170.0)
    assert card(env, fid)["note"] == "已转到其他话题处理"
    assert card(env, t.mandate.trigger_id)["phase"] == "running"


def test_preexisting_ticket_without_card_falls_back_to_text(env):
    t = start(env, with_card=False)
    env.tickets.report(t.id, Report(ReportState.ready, "答案", 150.0), 150.0)
    assert reply(env, purpose="result", ticket_id=t.id, text="答案")[0] == 200
    [r] = outbox(env, "result")
    assert r["text"] == "答案"


def test_coding_ticket_also_uses_card(env):
    t = start(env, worker="coding", with_card=False)
    follow_up(env, t)
    fid = key("feishu", "om_f")
    env.pb.handle("ack", "w-tok", {"trigger_id": fid, "text": "改一下"})
    assert card(env, fid)["ack"] == "改一下" and outbox(env, "ack") == []


# ---- pb step ----
def test_step_shows_on_card(env):
    t = start(env)
    assert env.pb.handle("step", "w-tok", {"text": "查知识库：找到 2 篇"}) == (200, {"ok": True, "shown": True})
    assert card(env, t.mandate.trigger_id)["steps"] == ["查知识库：找到 2 篇"]


def test_step_with_trigger(env):
    t = start(env)
    follow_up(env, t)
    fid = key("feishu", "om_f")
    env.pb.handle("ack", "w-tok", {"trigger_id": fid, "text": "再查一下"})
    env.pb.handle("step", "w-tok", {"text": "读话题", "trigger_id": t.mandate.trigger_id})
    assert card(env, t.mandate.trigger_id)["steps"] == ["读话题"] and card(env, fid)["steps"] == []


def test_step_too_long_is_400(env):
    t = start(env)
    assert env.pb.handle("step", "w-tok", {"text": "字" * 121}) == (400, {"error": "tooLong"})
    assert card(env, t.mandate.trigger_id)["steps"] == []


def test_step_on_coding_ticket_is_noop(env):
    start(env, worker="coding", with_card=False)
    assert env.pb.handle("step", "w-tok", {"text": "改代码"}) == (200, {"ok": True, "shown": False})


def test_router_cannot_step(env):
    start(env)
    assert env.pb.handle("step", "router-tok", {"text": "x"})[0] == 403


# ---- 最终审查修复 ----
def test_result_retry_is_deduped(env):
    t = start(env)
    env.tickets.report(t.id, Report(ReportState.ready, "答案", 150.0), 150.0)
    rev = card(env, t.mandate.trigger_id)["rev"]
    for _ in range(2):  # 程序已直接落卡，router 的重试都按同一个键去重
        assert reply(env, purpose="result", ticket_id=t.id, text="答案") == (200, {"queued": False})
    assert card(env, t.mandate.trigger_id)["rev"] == rev


def test_answer_retry_is_deduped(env):
    t = start(env)
    follow_up(env, t)
    fid = key("feishu", "om_f")
    env.tickets.report(t.id, Report(ReportState.progress, "回答追问", 150.0, reply_to=fid), 150.0)
    assert reply(env, purpose="answer", ticket_id=t.id, trigger_id=fid, text="追问的答案")[1] == {"queued": True}
    assert reply(env, purpose="answer", ticket_id=t.id, trigger_id=fid, text="追问的答案")[1] == {"queued": False}


def test_result_then_answer_each_on_own_card(env):
    t = start(env)
    follow_up(env, t)
    fid = key("feishu", "om_f")
    env.pb.handle("ack", "w-tok", {"trigger_id": fid, "text": "再查一下"})
    env.tickets.report(t.id, Report(ReportState.ready, "都答了", 150.0, reply_to=fid), 150.0)
    reply(env, purpose="result", ticket_id=t.id, text="总答案")
    reply(env, purpose="answer", ticket_id=t.id, trigger_id=fid, text="追问的答案")
    assert card(env, t.mandate.trigger_id)["answer"] == "总答案"
    assert card(env, fid)["answer"] == "都答了"


def test_result_on_ended_ticket_closes_unanswered_followup(env):
    t = start(env)
    follow_up(env, t)
    fid = key("feishu", "om_f")
    env.pb.handle("ack", "w-tok", {"trigger_id": fid, "text": "再查一下"})
    env.tickets.report(t.id, Report(ReportState.ready, "答案", 150.0), 150.0)
    reply(env, purpose="result", ticket_id=t.id, text="总答案")
    assert card(env, t.mandate.trigger_id)["phase"] == "done"
    assert card(env, fid)["phase"] == "closed" and card(env, fid)["note"] == "已结束"


def test_worker_ack_fills_empty_card_ack(env):
    t = start(env, with_card=False)
    with env.store.tx() as tx:
        trig = Trigger.from_json(tx.get("trigger", t.mandate.trigger_id))
        env.cards.open(tx, trigger=trig, ticket_id=t.id, worker="qa", ack="", now=1.0)
    env.pb.handle("ack", "w-tok", {"trigger_id": t.mandate.trigger_id, "text": "收到，查一下"})
    assert card(env, t.mandate.trigger_id)["ack"] == "收到，查一下"


def test_handback_foreign_trigger_keeps_card(env):
    t = start(env)
    with env.store.tx() as tx:
        trig = Trigger.from_json(tx.get("trigger", t.mandate.trigger_id))
        x = Trigger(key("feishu", "om_x"), "feishu", "om_x", ("oc_h:om_x",), "ou_w", trig.actor_kind, None, "oc_h",
                    "group", 3.0, "别的", {})
        tx.put("trigger", x.id, x.to_json(), at=x.at)
        env.cards.open(tx, trigger=x, ticket_id="other", worker="qa", ack="", now=3.0)
    env.tickets.handback(t.id, x.id, "不相关", 170.0)
    assert card(env, x.id)["phase"] == "running"


def test_worker_live_answer_before_ready_and_router_forbidden(env):
    t = start(env)
    assert env.pb.handle("answer", "w-tok", {"text": "已查到第一点"}) == (200, {"ok": True, "shown": True})
    r = card(env, t.mandate.trigger_id)
    assert r["phase"] == "running" and r["answer"] == "已查到第一点"
    assert env.pb.handle("answer", "router-tok", {"text": "x"})[0] == 403


def test_tool_hook_updates_activity_without_exposing_arguments(env):
    from person_bot.pbapi import Hooks
    t = start(env)
    hooks = Hooks(env.store, env.tickets, clock=lambda: 200.0)
    hooks.handle("claude-tool", {"token": "w-tok", "payload": {
        "tool_name": "Bash", "tool_input": {"command": "lark-cli get secret-token-and-private-path"}}})
    r = card(env, t.mandate.trigger_id)
    assert r["steps"] == ["正在查询飞书资料"] and "secret" not in str(r)
    hooks.handle("claude-tool", {"token": "w-tok", "payload": {
        "tool_name": "Bash", "tool_input": {"command": "/work/pb answer --text abc"}}})
    assert card(env, t.mandate.trigger_id)["steps"] == r["steps"]


def test_qa_card_uses_worker_markdown_not_router_rewrite(env):
    t = start(env)
    markdown = "### 核对结果\n\n| 状态 | 条数 |\n| --- | ---: |\n| 满足 | **14** |"
    env.tickets.report(t.id, Report(ReportState.ready, markdown, 150), 150)
    assert reply(env, purpose="result", ticket_id=t.id, text="压缩成一段的文字")[0] == 200
    assert card(env, t.mandate.trigger_id)["answer"] == markdown


def test_coding_result_card_uses_worker_report(env):
    """编码工单的卡片也用 worker 按要素写好的结果，router 那一句只在没有卡片时发。"""
    t = start(env, worker="coding")
    env.tickets.report(t.id, Report(ReportState.ready, "**结论**：修好了导出错位，[PR !12](u)", 150.0, pr="u"), 150.0)
    assert reply(env, purpose="result", ticket_id=t.id, text="已开 PR")[0] == 200
    assert card(env, t.mandate.trigger_id)["answer"].startswith("**结论**")
