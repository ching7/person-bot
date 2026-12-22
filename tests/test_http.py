import json
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.executor.test_runner import FakeTmux, make_ticket  # noqa: F401  （复用工单夹具）

from person_bot.config import ConfigStore
from person_bot.effects import Effects
from person_bot.http import start_http_server
from person_bot.ids import key
from person_bot.model import Assignment, AssignmentState, ReportState, Stage, Ticket
from person_bot.outbox import Outbox
from person_bot.pbapi import Hooks, PbApi
from person_bot.tickets import Tickets

ROOT = Path(__file__).resolve().parents[1]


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
    tk = Tickets(store, cs, fx, ob)
    clock = SimpleNamespace(now=100.0)
    e = SimpleNamespace(store=store, configs=cs, tickets=tk, outbox=ob, docs=docs, tmp=tmp_path, clock=clock)
    e.pb = PbApi(store, tk, clock=lambda: clock.now)
    e.hooks = Hooks(store, tk, clock=lambda: clock.now)
    e.server = start_http_server(0, snapshot=lambda: {"live": True}, pb=e.pb.handle, hook=e.hooks.handle)
    e.port = e.server.server_port
    yield e
    e.server.shutdown()
    e.server.server_close()


def running(env, msg="om_1", token="tok-1", cli="claude", transcript=None):
    t = make_ticket(env, msg)
    with env.store.tx() as tx:
        env.tickets.assignment_started(tx, t.id, Assignment("a", AssignmentState.running, 100.0, None, False,
                                                            session="pb-T-0001", cli=cli, cli_session="sid-1",
                                                            token=token, turn_started_at=100.0,
                                                            transcript=transcript))
    return t


def load(env, tid) -> Ticket:
    with env.store.tx() as tx:
        return Ticket.from_json(tx.get("ticket", tid))


def post(env, path, body, token=None):
    req = urllib.request.Request(f"http://127.0.0.1:{env.port}{path}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **({"X-PB-Token": token} if token else {})})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=3) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        finally:
            e.close()


def test_bad_token_rejected(env):
    t = running(env)
    assert post(env, "/pb/report", {"state": "ready", "summary": "x"}, token="nope") == (401, {"error": "badToken"})
    assert load(env, t.id).reports == ()


def test_report_ready_with_pr_moves_to_review(env):
    t = running(env)
    code, _ = post(env, "/pb/report", {"state": "ready", "summary": "改好了", "pr": "https://code/pr/1"}, token="tok-1")
    assert code == 200
    t = load(env, t.id)
    assert env.tickets.stage(t, delivery_failed=False) == Stage.review
    assert t.assignments[-1].reported_at == 100.0


def test_ready_with_question_is_400(env):
    running(env)
    assert post(env, "/pb/report", {"state": "ready", "summary": "x", "question": "?"}, token="tok-1")[0] == 400


def test_ack_queues_reply_once(env):
    t = running(env)
    tid = key("feishu", "om_1")
    for _ in range(2):
        assert post(env, "/pb/ack", {"trigger_id": tid, "text": "收到，在看"}, token="tok-1")[0] == 200
    assert len([r for r in env.outbox.sendable(1e9) if r["purpose"] == "ack"]) == 1


def write_transcript(path: Path, last_text: str) -> None:
    lines = [{"type": "user", "message": {"role": "user", "content": "hi"}},
             {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "第一段"}]}},
             {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": last_text}]}}]
    path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines))


def test_turn_end_without_report_records_waiting(env):
    tr = env.tmp / "t.jsonl"
    write_transcript(tr, "我查到原因了，等你确认")
    t = running(env)
    env.clock.now = 150.0
    assert post(env, "/hook/claude-stop", {"token": "tok-1", "payload": {"session_id": "sid-1",
                                                                         "transcript_path": str(tr)}})[0] == 204
    t = load(env, t.id)
    assert t.reports[-1].state == ReportState.waiting and t.reports[-1].summary == "我查到原因了，等你确认"
    assert t.assignments[-1].turn_ended_at == 150.0 and t.assignments[-1].transcript == str(tr)


def test_turn_that_ends_the_ticket_is_still_logged_once(env):
    """汇报 ready 时工单就结束了，Stop 钩子随后才到：这一轮也要进事件日志，复盘才算得出 worker 干了多久。"""
    from person_bot.events import Events
    env.tickets.events = Events(env.tmp / "ev")
    t = running(env)
    post(env, "/pb/report", {"state": "ready", "summary": "查完了"}, token="tok-1")
    assert load(env, t.id).state == "ended"
    env.clock.now = 150.0
    for _ in range(2):  # 钩子重复到达只记一次
        post(env, "/hook/claude-stop", {"token": "tok-1", "payload": {"session_id": "sid-1"}})
    turns = [r["data"] for r in env.tickets.events.read(0) if r["event"] == "turn"]
    assert turns == [{"duration_s": 50, "cli": "claude", "pool": "auto"}]


def test_turn_end_after_report_adds_nothing(env):
    t = running(env)
    post(env, "/pb/report", {"state": "progress", "summary": "进行中"}, token="tok-1")
    env.clock.now = 150.0
    post(env, "/hook/claude-stop", {"token": "tok-1", "payload": {"session_id": "sid-1"}})
    assert [r.state for r in load(env, t.id).reports] == [ReportState.progress]


def test_prompt_hook_starts_turn_and_records_transcript(env):
    t = running(env)
    env.clock.now = 120.0
    post(env, "/hook/claude-prompt", {"token": "tok-1", "payload": {"transcript_path": "/x.jsonl"}})
    a = load(env, t.id).assignments[-1]
    assert a.turn_started_at == 120.0 and a.transcript == "/x.jsonl"


def test_codex_notify_records_thread_id(env):
    t = running(env, cli="codex")
    with env.store.tx() as tx:
        env.tickets.assignment_update(tx, t.id, cli_session=None)
    env.clock.now = 130.0
    post(env, "/hook/codex-notify", {"token": "tok-1", "payload": {"type": "agent-turn-complete", "thread-id": "th-9",
                                                                   "last-assistant-message": "完成了"}})
    t = load(env, t.id)
    assert t.assignments[-1].cli_session == "th-9" and t.reports[-1].summary == "完成了"


def test_pb_script_roundtrip(env):
    t = running(env)
    pyenv = {**os.environ, "PB_PORT": str(env.port), "PB_TOKEN": "tok-1"}
    r = subprocess.run([str(ROOT / "bin" / "pb"), "report", "ready", "--summary", "脚本汇报"], env=pyenv,
                       capture_output=True, text=True, timeout=10)
    assert r.returncode == 0, r.stderr
    assert load(env, t.id).reports[-1].summary == "脚本汇报"
    hook = subprocess.run([str(ROOT / "bin" / "pb"), "hook", "claude-stop"], env=pyenv, input='{"session_id":"s"}',
                          capture_output=True, text=True, timeout=10)
    assert hook.returncode == 0


def test_pb_hook_never_fails_even_when_server_down(env):
    r = subprocess.run([str(ROOT / "bin" / "pb"), "hook", "claude-stop"], input="{}", capture_output=True, text=True,
                       env={**os.environ, "PB_PORT": "1", "PB_TOKEN": "x"}, timeout=10)
    assert r.returncode == 0


def test_healthz_still_works(env):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{env.port}/healthz", timeout=3) as r:
        assert r.status == 200 and json.loads(r.read()) == {"live": True}


def test_dst_bell_ends_turn_with_screen_summary(env):
    env.hooks.screen = lambda session: "⏺ 已经查完，原因是列顺序\n  ⌸ ❯"
    t = running(env, cli="dsh")
    env.clock.now = 140.0
    post(env, "/hook/dst-bell", {"token": "tok-1", "payload": {}})
    t = load(env, t.id)
    assert t.assignments[-1].turn_ended_at == 140.0 and "原因是列顺序" in t.reports[-1].summary


def load_pb():
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("pb_script", str(ROOT / "bin" / "pb"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("pb_script", loader))
    loader.exec_module(mod)
    return mod


def test_pb_repos_waits_longer_than_other_commands(monkeypatch, capsys):
    pb = load_pb()
    calls = []
    monkeypatch.setattr(pb, "post", lambda path, body, timeout=10: calls.append((path, timeout)) or (200, {}))
    assert pb.main(["repos", "计费", "服务"]) == 0     # 冷缓存要翻约 8 页 gcode：给足 120 秒
    assert pb.main(["read", "om_1"]) == 0
    assert calls == [("/pb/repos", 120), ("/pb/read", 10)]


def test_codex_interrupt_continue_and_foreign_stop_are_correlated(env):
    t = running(env, cli="codex")
    def hook(source, turn, at, sid="sid-1"):
        env.clock.now = at
        return post(env, "/hook/" + source, {"token": "tok-1", "payload": {
            "session_id": sid, "turn_id": turn, "transcript_path": "/root.jsonl", "last_assistant_message": "结束"}})
    hook("codex-prompt", "turn-1", 110)
    hook("codex-interrupt", "turn-1", 120)
    assert env.tickets.stage(load(env, t.id), False) == Stage.idle
    hook("codex-prompt", "turn-2", 130)
    assert env.tickets.stage(load(env, t.id), False) == Stage.working
    hook("codex-stop", "turn-1", 131)  # 迟到的上一轮结束
    hook("codex-stop", "turn-2", 132, sid="title-child")
    current = load(env, t.id)
    assert current.assignments[-1].cli_session == "sid-1"
    assert env.tickets.stage(current, False) == Stage.working
    hook("codex-stop", "turn-2", 140)
    assert env.tickets.stage(load(env, t.id), False) == Stage.idle
    hook("codex-stop", "turn-2", 141)
    assert len(load(env, t.id).reports) == 2


def test_codex_session_hook_records_parent_before_prompt(env):
    t = running(env, cli="codex")
    with env.store.tx() as tx:
        env.tickets.assignment_update(tx, t.id, cli_session=None)
    post(env, "/hook/codex-session", {"token": "tok-1", "payload": {
        "session_id": "root-thread", "transcript_path": "/root.jsonl"}})
    post(env, "/hook/codex-session", {"token": "tok-1", "payload": {"session_id": "child-thread"}})
    a = load(env, t.id).assignments[-1]
    assert a.cli_session == "root-thread" and a.transcript == "/root.jsonl"


def test_legacy_notify_cannot_replace_known_main_session(env):
    t = running(env, cli="codex")
    post(env, "/hook/codex-notify", {"token": "tok-1", "payload": {
        "type": "agent-turn-complete", "thread-id": "title-child", "last-assistant-message": "title"}})
    current = load(env, t.id)
    assert current.assignments[-1].cli_session == "sid-1" and current.reports == ()


def test_worker_activity_heartbeat_from_hooks_and_pb(env):
    """工具回调和 worker 的 pb 命令都算活动：执行器据此判断疑似卡住，而不是看画面。"""
    t = running(env)
    env.clock.now = 150.0
    env.hooks.handle("claude-tool", {"token": "tok-1", "payload": {"tool_name": "Read", "tool_input": {}}})
    with env.store.tx() as tx:
        assert env.tickets.load(tx, t.id).assignments[-1].active_at == 150.0
    env.clock.now = 170.0
    env.pb.handle("read", "tok-1", {"id": t.mandate.trigger_id})
    with env.store.tx() as tx:
        assert env.tickets.load(tx, t.id).assignments[-1].active_at == 170.0


def test_codex_tool_hook_is_a_heartbeat(env):
    t = running(env, cli="codex")
    env.clock.now = 160.0
    env.hooks.handle("codex-tool", {"token": "tok-1", "payload": {"tool_name": "shell"}})
    with env.store.tx() as tx:
        assert env.tickets.load(tx, t.id).assignments[-1].active_at == 160.0


@pytest.mark.parametrize("cmd", ["read", "ack", "report", "handback"])
def test_worker_cannot_target_foreign_message(env, cmd):
    from tests.conftest import trig
    running(env)
    other = trig("other", actor="ou_w", chat="oc_private")
    with env.store.tx() as tx:
        tx.put("trigger", other.id, other.to_json(), at=other.at)
    body = dict(id=other.id, trigger_id=other.id, reply_to=other.id, state="progress", text="x", summary="x")
    assert env.pb.handle(cmd, "tok-1", body)[0] == 403
    assert env.pb.handle("read", "tok-1", {"id": other.threads[0]})[0] == 403
    with env.store.tx() as tx:
        assert tx.get("disposition", other.id) is None
        assert not (tx.get("thread", other.threads[0]) or {}).get("pending")


def test_worker_context_is_read_only(env):
    from tests.conftest import trig
    t = running(env)
    ctx = trig("ctx", actor="not-allowed", thread=t.subscriptions[0])
    with env.store.tx() as tx:
        tx.put("trigger", ctx.id, ctx.to_json(), at=ctx.at)
        env.tickets.deliver(tx, t.id, ctx, False, now=200)
    assert env.pb.handle("read", "tok-1", {"id": ctx.id})[0] == 200
    assert env.pb.handle("ack", "tok-1", {"trigger_id": ctx.id, "text": "x"})[0] == 403
    assert env.pb.handle("handback", "tok-1", {"trigger_id": ctx.id})[0] == 403
