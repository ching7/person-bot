import dataclasses
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.executor.test_runner import make_ticket  # noqa: F401

from tests.conftest import as_p2p

from person_bot.config import ConfigStore
from person_bot.effects import Effects
from person_bot.evals import Evals
from person_bot.ids import key
from person_bot.intake import Intake
from person_bot.model import Assignment, AssignmentState, Attention, Report, ReportState, Ticket
from person_bot.outbox import Outbox
from person_bot.pbapi import PbApi
from person_bot.router.commands import RouterCommands
from person_bot.router.relay import Relay
from person_bot.tickets import Tickets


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
    relay = Relay(store)
    tk = Tickets(store, cs, fx, ob, relay=relay)
    ev = Evals(store, cs, tk, ob)
    rc = RouterCommands(store, cs, ev, tk, ob, clock=lambda: 200.0)
    with store.tx() as tx:
        tx.kv_set("router", {"token": "router-tok"})
    pb = PbApi(store, tk, clock=lambda: 200.0, router=rc, is_router=lambda t: t == "router-tok")
    return SimpleNamespace(store=store, configs=cs, tickets=tk, evals=ev, outbox=ob, relay=relay, rc=rc, pb=pb,
                           docs=docs, tmp=tmp_path)


def worker(env, t, token="w-tok"):
    with env.store.tx() as tx:
        env.tickets.assignment_started(tx, t.id, Assignment("a", AssignmentState.running, 100.0, None, False,
                                                            session="pb-T-0001", cli="claude", token=token))


def load(env, tid) -> Ticket:
    with env.store.tx() as tx:
        return Ticket.from_json(tx.get("ticket", tid))


def replies(env, purpose):
    return [r for r in env.outbox.sendable(1e9) if r["purpose"] == purpose]


def test_roles_cannot_cross(env):
    t = make_ticket(env)
    worker(env, t)
    assert env.pb.handle("route", "w-tok", {"eval_id": "x", "items": []})[0] == 403
    assert env.pb.handle("report", "router-tok", {"state": "ready", "summary": "x"})[0] == 403
    assert env.pb.handle("tickets", "router-tok", {})[0] == 200


def test_result_requires_ready(env):
    t = make_ticket(env)
    code, data = env.pb.handle("reply", "router-tok", {"purpose": "result", "ticket_id": t.id, "text": "好了"})
    assert code == 400 and not replies(env, "result")
    env.tickets.report(t.id, Report(ReportState.ready, "完成", 150.0), 150.0)
    assert env.pb.handle("reply", "router-tok", {"purpose": "result", "ticket_id": t.id, "text": "已完成"})[0] == 200
    [r] = replies(env, "result")
    assert r["reply_to"] == "om_1" and r["text"] == "已完成"


def test_attention_must_copy_question(env):
    t = as_p2p(env.store, make_ticket(env))
    worker(env, t)
    env.tickets.report(t.id, Report(ReportState.progress, "s", 150.0, question="要发版本说明吗？"), 150.0)
    bad = env.pb.handle("reply", "router-tok", {"purpose": "attention", "ticket_id": t.id, "human_action": "发吗"})
    assert bad[0] == 400
    ok = env.pb.handle("reply", "router-tok", {"purpose": "attention", "ticket_id": t.id,
                                               "human_action": "要发版本说明吗？"})
    assert ok[0] == 200 and replies(env, "attention")[-1]["text"] == "要发版本说明吗？"


def test_answer_must_match_reported_reply_to(env):
    t = make_ticket(env)
    tid = key("feishu", "om_1")
    assert env.pb.handle("reply", "router-tok", {"purpose": "answer", "ticket_id": t.id, "trigger_id": tid,
                                                 "text": "答"})[0] == 400
    env.tickets.report(t.id, Report(ReportState.progress, "答案", 150.0, reply_to=tid), 150.0)
    assert env.pb.handle("reply", "router-tok", {"purpose": "answer", "ticket_id": t.id, "trigger_id": tid,
                                                 "text": "答"})[0] == 200


def test_route_runs_decide(env):
    from person_bot.intake import queue_on_thread
    from tests.conftest import trig
    tr = trig("om_r", actor="ou_w", thread="oc_g:om_r")
    with env.store.tx() as tx:
        tx.put("trigger", tr.id, tr.to_json(), at=1.0)
        queue_on_thread(tx, "oc_g:om_r", [tr.id])
    [b] = env.evals.start_ready(100.0)
    code, data = env.pb.handle("route", "router-tok", {"eval_id": b.eval_id, "items": [
        {"trigger_id": tr.id, "kind": "ignore", "reason": "闲聊", "category": "闲聊"}]})
    assert code == 200 and data["results"][0]["ok"]


def test_too_long_is_400(env):
    t = make_ticket(env)
    env.tickets.report(t.id, Report(ReportState.ready, "完成", 150.0), 150.0)
    assert env.pb.handle("reply", "router-tok", {"purpose": "result", "ticket_id": t.id, "text": "字" * 600})[0] == 400


def test_reports_and_follow_ups_reach_router(env):
    t = as_p2p(env.store, make_ticket(env))
    worker(env, t)
    env.tickets.report(t.id, Report(ReportState.blocked, "缺权限", 150.0), 150.0)
    env.tickets.report(t.id, Report(ReportState.progress, "进行中", 151.0), 151.0)
    from tests.executor.test_runner import follow_up
    follow_up(env, t)
    kinds = [p["kind"] for p in env.relay.pending()]
    assert kinds == ["report", "follow_up"]       # 普通 progress 不送


def test_tickets_lists_open(env):
    t = make_ticket(env)
    code, data = env.pb.handle("tickets", "router-tok", {})
    assert code == 200 and any(x["id"] == t.id for x in data["open"])


def test_pb_repos_moved_from_router_to_worker(env):
    """查仓库、选目录是技术判断：router 不能用 pb repos，worker 能用（分工设计 2026-11-10）。"""
    t = make_ticket(env)
    worker(env, t)
    code, data = env.pb.handle("repos", "router-tok", {"keyword": "x"})
    assert code == 403 and "worker" in data["error"]
    assert env.pb.handle("repos", "w-tok", {"keyword": "x"}) == (200, {"repos": []})


def test_pb_repos_searches_catalog(env):
    from person_bot.repos import Repo
    calls = []

    class Cat:
        def search(self, kw, now, limit=10):
            calls.append((kw, now))
            return [Repo("a/x", "d", "http", "2026-01-01", "/l")]

    env.tickets.repos = Cat()
    worker(env, make_ticket(env))
    code, data = env.pb.handle("repos", "w-tok", {"keyword": "机器人 gateway"})
    assert code == 200 and [kw for kw, _ in calls] == ["机器人 gateway"]
    assert data == {"repos": [{"path": "a/x", "desc": "d", "active_at": "2026-01-01", "local": True}]}


def test_pb_repos_no_keyword_is_usage_error():
    import os
    import socket
    import subprocess
    import sys
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    srv.settimeout(0.3)
    env = {**os.environ, "PB_PORT": str(srv.getsockname()[1]), "PB_TOKEN": "dummy"}
    r = subprocess.run([sys.executable, str(Path(__file__).parents[2] / "bin" / "pb"), "repos"],
                       capture_output=True, text=True, env=env, timeout=20)
    try:
        srv.accept()
        connected = True
    except socket.timeout:
        connected = False
    finally:
        srv.close()
    assert r.returncode == 2 and "用法：pb repos" in r.stderr
    assert not connected


def test_router_cannot_claim_human_directory_selection(env):
    from person_bot.intake import queue_on_thread
    from tests.conftest import trig
    tr = trig("not-manual", actor="ou_w")
    with env.store.tx() as tx:
        tx.put("trigger", tr.id, tr.to_json(), at=1.0)
        queue_on_thread(tx, tr.threads[0], [tr.id])
    [batch] = env.evals.start_ready(100)
    code, data = env.pb.handle("route", "router-tok", {"eval_id": batch.eval_id, "items": [
        {"trigger_id": tr.id, "kind": "accept", "worker": "qa", "title": "问答", "by_person": True, "directory": "/not-real"}]})
    assert code == 200 and data["results"][0]["ok"] and "directory" in data["results"][0]["ignored"]
