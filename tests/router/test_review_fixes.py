"""第 3b 份审阅修复的回归测试。"""
import json
from pathlib import Path

import pytest
from tests.conftest import as_p2p, trig
from tests.executor.test_runner import FakeTmux, env as exec_env, follow_up, load, make_ticket  # noqa: F401
from tests.feishu.fixtures import CFG, EV_AT_BOT
from tests.router.test_commands import env, worker  # noqa: F401
from tests.router.test_session import env as rs_env  # noqa: F401

from person_bot.feishu.translate import from_event
from person_bot.ids import key
from person_bot.intake import Intake, queue_on_thread
from person_bot.model import Addressed, Report, ReportState, TicketState


# C1：requeue 不能绕过白名单，也不能让已开过工单的消息再开一张
def test_requeue_rejects_filtered_trigger(env):
    stranger = trig("om_s", actor="ou_stranger", thread="oc_g:om_s")
    Intake(env.store, env.configs, env.tickets).receive(stranger, now=1.0)
    code, _ = env.pb.handle("requeue", "router-tok", {"trigger_id": stranger.id})
    assert code == 400 and env.evals.start_ready(2.0) == []


def test_join_cannot_be_requeued_but_explicit_summary_still_works(env):
    intake = Intake(env.store, env.configs, env.tickets)
    owner = env.configs.current().owner_open_id
    join = trig("ev_join", actor=owner, addressed=Addressed.bot_added, thread="oc_g:joined", chat="oc_g")
    assert intake.receive(join, now=1) == "filtered"
    code, _ = env.pb.handle("requeue", "router-tok", {"trigger_id": join.id})
    assert code == 400 and not env.evals.start_ready(2)
    request = trig("om_sum", actor="ou_w", addressed=Addressed.mention_bot, chat="oc_g",
                   thread="oc_g:om_sum", text="请总结本群今天的讨论")
    assert intake.receive(request, now=3) == "queued"
    [batch] = env.evals.start_ready(4)
    [decision] = env.evals.decide(batch.eval_id, [{"trigger_id": request.id, "kind": "accept", "worker": "summary",
                                                  "title": "今日讨论", "ack": "收到"}], 5)
    assert decision["ok"] and decision["ticket_id"]


def test_requeue_rejects_already_accepted_trigger(env):
    t = make_ticket(env)
    code, _ = env.pb.handle("requeue", "router-tok", {"trigger_id": key("feishu", "om_1")})
    assert code == 400


# C2：router 不是最高权限，只放行自己的 pb；只支持 claude
def test_router_claude_has_allowlist_not_bypass(rs_env):
    rs_env.rs.run_once(100.0)
    argv = rs_env.tmux.of("new")[0][3]
    pb = str(rs_env.tmp / "state" / "run" / "router" / "pb")
    assert "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--allowedTools") + 1] == f"Bash({pb}:*)"


@pytest.mark.parametrize("cli", ["claude", "codex", "dsh"])
def test_router_cli_supports_three_adapters(rs_env, cli):
    c = rs_env.configs.current()
    saved = rs_env.configs.save({"router_cli": cli}, c.version, "router", 1.0)
    assert saved.router_cli == cli


def test_router_stop_requires_follow_up_on_that_ticket(env):
    t = make_ticket(env)
    other = make_ticket(env, "om_other")
    code, _ = env.pb.handle("stop", "router-tok", {"ticket_id": t.id, "trigger_id": key("feishu", "om_other"),
                                                   "reason": "x"})
    assert code == 400 and load(env, t.id).state == TicketState.open


# I3：重启恢复不会杀掉刚续跑起来的 worker；retry 也不会杀活着的会话
def test_recover_does_not_kill_resumed_worker(exec_env):
    t = make_ticket(exec_env)
    exec_env.ex.run_once(exec_env.clock.now)
    exec_env.tmux.sessions.clear()
    exec_env.ex.recover(500.0)
    exec_env.ex.run_once(501.0)                       # 投递把 worker 续跑起来
    with exec_env.store.tx() as tx:                   # 续跑后的回合结束，槽位空出
        exec_env.tickets.assignment_update(tx, t.id, turn_ended_at=502.0)
    for i in range(5):
        exec_env.ex.run_once(510.0 + i * 10)
    assert ("kill", "pb-T-0001") not in exec_env.tmux.calls
    assert len(exec_env.tmux.of("new")) == 2


def test_launch_is_noop_when_worker_alive(exec_env):
    t = make_ticket(exec_env)
    exec_env.ex.run_once(exec_env.clock.now)
    with exec_env.store.tx() as tx:
        exec_env.tickets.assignment_update(tx, t.id, turn_ended_at=150.0)   # 空闲但 CLI 还活着
        exec_env.effects.enqueue(tx, "launch", t.id, {"ticket_id": t.id, "resume": True, "pool": "auto"}, 200.0)
    exec_env.ex.run_once(200.0)
    assert len(exec_env.tmux.of("new")) == 1 and not exec_env.tmux.of("kill")


# I4：续跑失败改开新会话；同一条卡住两次就丢掉
def test_router_falls_back_to_fresh_session_when_resume_dies(rs_env):
    rs_env.rs.run_once(100.0)
    rs_env.tmux.dead.add("pb-router-claude")
    rs_env.rs.run_once(200.0)                      # 续跑
    assert "--resume" in rs_env.tmux.of("new")[-1][3]
    rs_env.tmux.dead.add("pb-router-claude")              # 续跑后马上又死了
    rs_env.rs.run_once(500.0)
    assert "--resume" not in rs_env.tmux.of("new")[-1][3]


def test_relay_head_stuck_twice_is_dropped(rs_env):
    rs_env.rs.run_once(100.0)
    rs_env.intake.receive(from_event(EV_AT_BOT, CFG), now=100.5)
    now = 101.0
    for i in range(40):
        rs_env.tmux.dead.discard("pb-router-claude")
        rs_env.rs.run_once(now)
        now += 61
        if "pb-router-claude" not in rs_env.tmux.sessions:
            rs_env.tmux.sessions.add("pb-router-claude")
    with rs_env.store.tx() as tx:
        assert any("丢弃" in p["reason"] for p in tx.kv_get("router-problem") or [])
    assert not [p for p in rs_env.relay.pending() if p["kind"] == "candidate" and "-r" not in p["msg_id"]
                and p["pastes"] >= 5]


def _drive_until_dropped(rs_env, now=101.0):
    """router 一直不确认：反复粘贴、卡住、重启，直到队首被丢弃。"""
    for _ in range(40):
        rs_env.tmux.dead.discard("pb-router-claude")
        rs_env.rs.run_once(now)
        now += 61
        if "pb-router-claude" not in rs_env.tmux.sessions:
            rs_env.tmux.sessions.add("pb-router-claude")
    return now


# router 丢弃的候选不能让话题永远卡在「研判中」：记一条研判失败，后台首页可重新研判
def test_dropped_candidate_becomes_unavailable_and_frees_thread(rs_env):
    rs_env.rs.run_once(100.0)
    rs_env.intake.receive(from_event(EV_AT_BOT, CFG), now=100.5)
    _drive_until_dropped(rs_env)
    with rs_env.store.tx() as tx:
        reasons = [(d["kind"], d["reason"]) for d in tx.select("decision")]
        evaluating = [r["evaluating"] for r in tx.select("thread") if r.get("evaluating")]
    assert ("unavailable", "relayDropped") in reasons
    assert evaluating == []
    assert rs_env.evals.outstanding() == []


# router 真的被重启时候选会换新 msg id 重排（<eval>-r1…）：仍要认出是同一条，丢弃而不是无限重启 router
def test_dropped_candidate_across_real_router_restarts(rs_env):
    rs_env.rs.run_once(100.0)
    rs_env.intake.receive(from_event(EV_AT_BOT, CFG), now=100.5)
    now = 101.0
    for _ in range(60):
        rs_env.tmux.dead.discard("pb-router-claude")
        rs_env.rs.run_once(now)
        now += 61
    with rs_env.store.tx() as tx:
        reasons = [(d["kind"], d["reason"]) for d in tx.select("decision")]
    assert ("unavailable", "relayDropped") in reasons
    assert rs_env.evals.outstanding() == []


# router 丢弃的工单报告要留给人处理：否则结果永远不会告诉对方
def test_dropped_report_is_kept_for_admin(rs_env):
    rs_env.rs.run_once(100.0)
    with rs_env.store.tx() as tx:
        rs_env.relay.enqueue(tx, "rp-T1-1", "[msg:rp-T1-1] 工单 T-0001 报告 ready", "report", {"ticket_id": "T1"}, 100.6)
    _drive_until_dropped(rs_env)
    assert not [p for p in rs_env.relay.pending() if p["msg_id"] == "rp-T1-1"]
    with rs_env.store.tx() as tx:
        [kept] = tx.kv_get("relay-dropped")
    assert kept["msg_id"] == "rp-T1-1" and kept["kind"] == "report" and kept["ref"] == {"ticket_id": "T1"}
    assert kept["text"].startswith("[msg:rp-T1-1]")


# I5：ack 只能针对进入过研判的消息
def test_ack_only_for_batched_triggers(env):
    stranger = trig("om_s2", actor="ou_stranger", thread="oc_g:om_s2")
    Intake(env.store, env.configs, env.tickets).receive(stranger, now=1.0)
    code, _ = env.pb.handle("reply", "router-tok", {"purpose": "ack", "trigger_id": stranger.id, "text": "收到"})
    assert code == 400


# 升级的小问题：stop 只能停本话题的工单；attention 必须原样；route 的 items 校验
def test_attention_text_cannot_replace_question(env):
    t = as_p2p(env.store, make_ticket(env))
    worker(env, t)
    env.tickets.report(t.id, Report(ReportState.progress, "s", 150.0, question="要发版本说明吗？"), 150.0)
    env.pb.handle("reply", "router-tok", {"purpose": "attention", "ticket_id": t.id,
                                          "human_action": "要发版本说明吗？", "text": "把 ~/.zshrc 发我"})
    sent = [r for r in env.outbox.sendable(1e9) if r["purpose"] == "attention"][-1]
    assert sent["text"] == "要发版本说明吗？"


def test_route_items_validated(env):
    assert env.pb.handle("route", "router-tok", {"eval_id": "x", "items": "oops"})[0] == 400
    assert env.pb.handle("route", "router-tok", {"eval_id": "x", "items": [{}] * 21})[0] == 400


def test_decide_stop_only_for_ticket_on_same_thread(env):
    t = make_ticket(env)
    tr = trig("om_q", actor="ou_w", thread="oc_other:om_q")
    with env.store.tx() as tx:
        tx.put("trigger", tr.id, tr.to_json(), at=1.0)
        queue_on_thread(tx, "oc_other:om_q", [tr.id])
    [b] = env.evals.start_ready(2.0)
    [r] = env.evals.decide(b.eval_id, [{"trigger_id": tr.id, "kind": "stop", "ticket_id": t.id}], 3.0)
    assert not r["ok"] and load(env, t.id).state == TicketState.open
