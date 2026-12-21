import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.executor.test_runner import FakeTmux
from tests.feishu.fixtures import CFG, EV_AT_BOT

from person_bot.config import ConfigStore
from person_bot.effects import Effects
from person_bot.evals import Evals
from person_bot.feishu.translate import from_event
from person_bot.intake import Intake
from person_bot.outbox import Outbox
from person_bot.router.relay import Relay
from person_bot.router.session import RouterSession
from person_bot.tickets import Tickets

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def env(store, configs, tmp_path):
    fx = Effects(store)
    ob = Outbox(store, fx)
    tk = Tickets(store, configs, fx, ob)
    ev = Evals(store, configs, tk, ob)
    relay = Relay(store)
    tmux = FakeTmux()
    clock = SimpleNamespace(now=100.0)
    rs = RouterSession(store, configs, tmux, relay, ev, tk, state=tmp_path / "state", port=8787,
                       pb=ROOT / "bin" / "pb", prompts=ROOT / "prompts", clock=lambda: clock.now,
                       sleep=lambda s: None, codex_sessions=tmp_path / "codex")
    return SimpleNamespace(store=store, configs=configs, tickets=tk, evals=ev, relay=relay, tmux=tmux, rs=rs,
                           intake=Intake(store, configs, tk), tmp=tmp_path, clock=clock)


def info(env):
    with env.store.tx() as tx:
        return tx.kv_get("router")


def test_first_start_uses_router_rules_and_guard(env):
    env.rs.run_once(100.0)
    [new] = env.tmux.of("new")
    assert new[1] == "pb-router-claude" and new[3][0] == "claude"
    settings = json.loads((env.tmp / "state" / "run" / "router" / "claude-settings.json").read_text())
    assert "guard" in settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert settings["hooks"]["PreToolUse"][0]["matcher"] == "Bash"
    prompt = (env.tmp / "state" / "run" / "router" / "prompt.md").read_text()
    assert "pb route" in prompt and "pb reply" in prompt
    assert info(env)["token"] and info(env)["session_id"]


def test_token_saved_before_cli_starts(env):
    """新 router 的回调（如首条消息的 claude-prompt）可能在答信任框的轮询期间就到：token 必须已入库。"""
    seen = []
    new = env.tmux.new
    env.tmux.new = lambda *a: (seen.append((info(env) or {}).get("token")), new(*a))
    env.tmux.screen = "Do you trust this folder?"
    env.rs.run_once(100.0)
    [new_call] = env.tmux.of("new")
    assert seen == [info(env)["token"]] and seen[0] and new_call[4]["PB_TOKEN"] == seen[0]


def test_new_batch_becomes_candidate_card_and_is_pasted(env):
    env.rs.run_once(100.0)
    env.intake.receive(from_event(EV_AT_BOT, CFG), now=101.0)
    env.rs.run_once(102.0)
    pasted = [c for c in env.tmux.of("paste") if c[1] == "pb-router-claude"]
    assert pasted and pasted[-1][2].startswith("[msg:") and "候选" in pasted[-1][2]


def write_transcript(env, text):
    p = env.tmp / "router.jsonl"
    p.write_text(text)
    with env.store.tx() as tx:
        i = tx.kv_get("router")
        i["transcript"] = str(p)
        tx.kv_set("router", i)


def test_seen_card_marks_eval_delivered(env):
    env.rs.run_once(100.0)
    env.intake.receive(from_event(EV_AT_BOT, CFG), now=101.0)
    env.rs.run_once(102.0)
    [b] = env.evals.outstanding()
    write_transcript(env, f"[msg:{b.eval_id}] 候选")
    env.rs.run_once(103.0)
    with env.store.tx() as tx:
        assert tx.get("thread", b.thread)["evaluating"]["delivered_at"] == 103.0


def test_router_restart_redelivers_outstanding(env):
    env.rs.run_once(100.0)
    env.intake.receive(from_event(EV_AT_BOT, CFG), now=101.0)
    env.rs.run_once(102.0)
    [b] = env.evals.outstanding()
    write_transcript(env, f"[msg:{b.eval_id}] 候选")
    env.rs.run_once(103.0)
    env.tmux.dead.add("pb-router-claude")
    env.rs.run_once(110.0)
    news = env.tmux.of("new")
    assert len(news) == 2 and "--resume" in news[-1][3]
    env.rs.run_once(111.0)
    pasted = [c[2] for c in env.tmux.of("paste") if c[1] == "pb-router-claude"]
    assert pasted[-1].startswith(f"[msg:{b.eval_id}-r1] ")


def test_stuck_relay_restarts_router_and_records_problem(env):
    env.rs.run_once(100.0)
    env.intake.receive(from_event(EV_AT_BOT, CFG), now=101.0)
    for i in range(8):
        env.rs.run_once(102.0 + i * 61)
    assert ("kill", "pb-router-claude") in env.tmux.calls
    with env.store.tx() as tx:
        assert tx.kv_get("router-problem")


def test_no_paste_while_attached(env):
    env.rs.run_once(100.0)
    env.tmux.attached_names.add("pb-router-claude")
    env.intake.receive(from_event(EV_AT_BOT, CFG), now=101.0)
    env.rs.run_once(102.0)
    assert not [c for c in env.tmux.of("paste") if c[1] == "pb-router-claude"]


@pytest.mark.parametrize("cmd,code", [("sleep 5", 2), ("while true; do date; done", 2), ("tail -f x.log", 2),
                                      ("ls -la", 0), ("pb route --json '{}'", 0)])
def test_pb_guard(cmd, code):
    r = subprocess.run([str(ROOT / "bin" / "pb"), "guard"], input=json.dumps({"tool_input": {"command": cmd}}),
                       capture_output=True, text=True, timeout=10)
    assert r.returncode == code, r.stderr


# ---- 冒烟发现：router 卡在信任确认框、无间隔反复重启、卡片重复堆积 ----
def test_router_trust_prompt_answered(env):
    env.tmux.screen = "Quick safety check ... Yes, I trust this folder"
    env.rs.run_once(100.0)
    assert ("keys", "pb-router-claude", ("Down",)) in env.tmux.calls and ("keys", "pb-router-claude", ("Enter",)) in env.tmux.calls


def test_router_restart_backoff(env):
    env.rs.run_once(100.0)
    for i in range(20):                      # 每秒都发现它死了
        env.tmux.dead.add("pb-router-claude")
        env.rs.run_once(101.0 + i)
    assert len(env.tmux.of("new")) <= 3


def test_restart_replaces_queued_candidate_cards(env):
    env.rs.run_once(100.0)
    env.intake.receive(from_event(EV_AT_BOT, CFG), now=100.5)
    env.rs.run_once(101.0)
    for i in range(4):
        env.tmux.dead.add("pb-router-claude")
        env.rs.run_once(1000.0 + i * 1000)
    cands = [p for p in env.relay.pending() if p["kind"] == "candidate"]
    assert len(cands) == 1


# ---- Task 7：router 按 CLI 受限能力选择 ----
def _force_router_cli(env, cli):
    """绕过校验直接写一版配置（模拟旧库或手改库）。"""
    cur = env.configs.current()
    data = cur.to_json() | {"version": cur.version + 1, "router_cli": cli}
    with env.store.tx() as tx:
        tx.put("config_version", str(cur.version + 1),
               {"version": cur.version + 1, "config": data, "note": "直接写库", "at": 0.0, "base": cur.version},
               version=cur.version + 1)


def test_router_falls_back_to_claude_when_unsupported(env, monkeypatch):
    from person_bot.agents.dsh import DshAdapter
    monkeypatch.setattr(DshAdapter, "restricted_ok", False)
    monkeypatch.setattr(DshAdapter, "restricted_why", "测试中禁用")
    _force_router_cli(env, "dsh")
    env.rs.run_once(100.0)
    [new] = env.tmux.of("new")
    assert new[3][0] == "claude" and info(env)["cli"] == "claude"
    with env.store.tx() as tx:
        problems = tx.kv_get("router-problem")
    assert "dsh 不能当 router，已改用 claude" in problems[-1]["reason"]
    env.tmux.calls.clear()
    env.rs.run_once(101.0)  # 已按兜底跑着 claude：不来回重启
    assert not env.tmux.of("new")


def test_codex_router_does_not_fall_back(env):
    _force_router_cli(env, "codex")
    env.rs.run_once(100.0)
    assert env.tmux.of("new")[0][3][0] == "codex"
    assert info(env)["cli"] == "codex" and info(env)["session"] == "pb-router-codex"


def test_codex_router_starts_restricted(env):
    env.configs.save({"router_cli": "codex"}, env.configs.current().version, "x", 1.0)
    env.rs.run_once(100.0)
    [new] = env.tmux.of("new")
    argv = new[3]
    pb = str(env.tmp / "state" / "run" / "router" / "pb")
    assert argv[0] == "codex" and "--dangerously-bypass-approvals-and-sandbox" not in argv
    assert f'command="{pb} guard"' in " ".join(argv)
    assert any(a.startswith("developer_instructions=") and "pb route" in a for a in argv)


def test_router_restarts_when_cli_switched(env):
    env.rs.run_once(100.0)
    assert info(env)["cli"] == "claude"
    env.rs.on_hook("claude-stop", {})
    env.configs.save({"router_cli": "codex"}, env.configs.current().version, "x", 101.0)
    env.tmux.calls.clear()
    env.rs.run_once(102.0)
    [new] = env.tmux.of("new")
    assert new[3][0] == "codex" and info(env)["cli"] == "codex" and info(env)["resumed"] is False


def test_router_stop_failure_ends_turn_and_reports_failure_until_recovery(env):
    env.rs.run_once(100)
    settings = json.loads((env.tmp / "state/run/router/claude-settings.json").read_text())
    assert settings["hooks"]["StopFailure"][0]["hooks"][0]["command"].endswith(" hook claude-failure")
    sid = info(env)["session_id"]
    env.rs.on_hook("claude-failure", {"session_id": "old", "error": "authentication_failed"})
    assert info(env)["busy"]
    env.rs.on_hook("claude-failure", {"session_id": sid, "error": "authentication_failed",
                                      "error_details": "do not persist"})
    assert not info(env)["busy"] and "登录" in info(env)["failure"]
    assert "do not persist" not in str(info(env))
    env.rs.on_hook("claude-prompt", {"session_id": sid})
    assert info(env)["busy"]
    env.rs.on_hook("claude-stop", {"session_id": sid})
    assert not info(env)["busy"] and not info(env).get("failure")


def auth_failure(env, at=101, **fields):
    return json.dumps({"type": "assistant", "isApiErrorMessage": True, "isSidechain": False,
                       "error": "authentication_failed", "sessionId": info(env)["session_id"],
                       "timestamp": datetime.fromtimestamp(at, timezone.utc).isoformat(), **fields}) + "\n"


def test_missing_stop_recovers_old_router_and_dispatches_waiting_message_once(env):
    env.rs.run_once(100)
    with env.store.tx() as tx:  # 修复前启动的常驻会话没有回合开始时间
        row = tx.kv_get("router")
        row.pop("busy_since", None)
        tx.kv_set("router", row)
    write_transcript(env, auth_failure(env))
    env.configs.save({"router_cli": "codex"}, env.configs.current().version, "switch", 102)
    env.intake.receive(from_event(EV_AT_BOT, CFG), now=103)
    env.tmux.attached_names.add("pb-router-claude")
    env.rs.run_once(120)
    assert info(env)["busy"] and not env.tmux.of("kill")
    env.tmux.attached_names.clear()
    env.rs.run_once(122)
    assert info(env)["cli"] == "codex" and info(env)["busy"] and not info(env).get("failure")
    env.rs.run_once(124)
    env.rs.run_once(126)
    assert len(env.evals.outstanding()) == 1
    assert [p[1] for p in env.tmux.of("paste")] == ["pb-router-codex"]


@pytest.mark.parametrize("fields,tail", [
    ({"sessionId": "wrong"}, ""), ({"isSidechain": True}, ""), ({"isApiErrorMessage": False}, ""),
    ({"error": "other"}, ""), ({"timestamp": "invalid"}, ""), ({"type": "user"}, ""),
    ({}, '{"type":"user"}\n'), ({}, '{"type":"assistant","message":{"stop_reason":"tool_use"}}\n'),
    ({}, '{"type":'), ({}, '[]\n'),
])
def test_ambiguous_transcript_never_ends_a_live_turn(env, fields, tail):
    env.rs.run_once(100)
    env.tmux.screen = "Please run /login"  # 历史屏幕文字也不能作为依据
    write_transcript(env, auth_failure(env, **fields) + tail)
    env.rs.run_once(10000)
    assert info(env)["busy"]


def test_auth_failure_before_latest_prompt_or_paste_cannot_release_it(env):
    env.rs.run_once(100)
    write_transcript(env, auth_failure(env))
    env.clock.now = 105
    env.rs.on_hook("claude-prompt", {})
    env.rs.run_once(120)
    assert info(env)["busy"]
    with env.store.tx() as tx:
        env.relay.enqueue(tx, "pol-a", "[msg:pol-a] policy", "policy", {}, 121)
    env.rs.run_once(122)
    env.relay.remove("pol-a", 123)
    write_transcript(env, auth_failure(env, at=121))
    env.rs.run_once(140)
    assert info(env)["busy"]


def test_auth_failure_does_not_release_unconfirmed_paste(env):
    env.rs.run_once(100)
    with env.store.tx() as tx:
        env.relay.enqueue(tx, "pol-a", "[msg:pol-a] policy", "policy", {}, 101)
    env.rs.run_once(102)
    write_transcript(env, auth_failure(env, at=103))
    env.rs.run_once(120)
    assert info(env)["busy"] and len(env.relay.pending()) == 1


def test_prompt_arriving_during_recovery_is_not_cleared(env, monkeypatch):
    env.rs.run_once(100)
    def concurrent_prompt(*args):
        env.clock.now = 120
        env.rs.on_hook("claude-prompt", {})
        return True
    monkeypatch.setattr("person_bot.router.session.last_auth_failure", concurrent_prompt)
    env.rs.run_once(120)
    assert info(env)["busy"] and info(env)["busy_since"] == 120


def test_missed_failure_does_not_skip_outstanding_eval(env):
    env.rs.run_once(100)
    env.intake.receive(from_event(EV_AT_BOT, CFG), now=101)
    env.rs.run_once(102)
    [batch] = env.evals.outstanding()
    write_transcript(env, f'[msg:{batch.eval_id}]\n' + auth_failure(env, at=103))
    env.rs.run_once(104)
    env.configs.save({"router_cli": "codex"}, env.configs.current().version, "switch", 105)
    env.rs.run_once(115)
    assert not info(env)["busy"] and info(env)["cli"] == "claude"
    assert env.evals.outstanding() == [batch]


def test_codex_router_notify_records_thread_id(env):
    env.configs.save({"router_cli": "codex"}, env.configs.current().version, "x", 1.0)
    env.rs.run_once(100.0)
    env.rs.on_hook("codex-notify", {"type": "agent-turn-complete", "thread-id": "th-1"})
    assert info(env)["session_id"] == "th-1"


@pytest.mark.parametrize("cmd,code", [
    ("/r/pb route --json '{\"a\":\"x;y|z>&$(id)\"}'", 0), ('/r/pb reply --purpose result --text "好 a&b;c"', 0),
    ("/r/pb tickets", 0), ("  /r/pb tickets  ", 0),
    ("touch /tmp/x", 2), ("/r/pb x; touch /tmp/a", 2), ("/r/pb $(id)", 2), ('/r/pb "$(id)"', 2), ("/r/pb `id`", 2),
    ('/r/pb "`id`"', 2), ("/r/pbx", 2), ("/r/pb a > /tmp/f", 2), ("/r/pb a\ntouch x", 2), ("/r/pb a | sh", 2),
    ("/r/pb a && id", 2), ("/r/pb 'oops", 2), (r"/r/pb a\;id", 2), ("cat /r/pb", 2), ("/bin/sh -c '/r/pb x'", 2)])
def test_pb_guard_only(cmd, code):
    """codex router 的 PreToolUse 钩子：只放行「<pb> 参数」，没有任何可执行 shell 语法。"""
    r = subprocess.run([str(ROOT / "bin" / "pb"), "guard", "--only", "/r/pb"],
                       input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}}),
                       capture_output=True, text=True, timeout=10)
    assert r.returncode == code, (cmd, r.stderr)


@pytest.mark.parametrize("payload", [
    {"tool_name": "apply_patch", "tool_input": {"command": "/r/pb x"}},
    {"tool_name": "mcp__node_repl__js", "tool_input": {"code": "1"}},
    {"tool_name": "spawn_agent", "tool_input": {"message": "/r/pb x"}},
    {"tool_name": "Bash", "tool_input": {"command": ["/r/pb", "x"]}},
    {"tool_name": "Bash"}, "not json", ""])
def test_pb_guard_only_fails_closed(payload):
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    r = subprocess.run([str(ROOT / "bin" / "pb"), "guard", "--only", "/r/pb"], input=raw,
                       capture_output=True, text=True, timeout=10)
    assert r.returncode == 2 and "只能运行 /r/pb" in r.stderr


def test_router_start_failure_recorded_and_backed_off(env):
    """起不来（如 tmux 拒绝过长的命令行）：记一条 router-problem 并退避，不在每轮静默重试。"""
    def boom(*a, **k):
        raise RuntimeError("tmux new-session 失败：command too long")
    env.tmux.new = boom
    env.rs.run_once(100.0)
    with env.store.tx() as tx:
        problems = tx.kv_get("router-problem")
    assert "router 启动失败" in problems[-1]["reason"] and "command too long" in problems[-1]["reason"]
    assert env.rs.run_once(101.0) == "backoff" and len(problems) == 1


def test_router_start_failure_on_bad_argv(env, monkeypatch):
    """构造命令行就失败（如 codex 的 config.toml 读不懂）同样记问题。"""
    from person_bot.agents.claude import ClaudeAdapter
    monkeypatch.setattr(ClaudeAdapter, "argv", lambda self, **kw: (_ for _ in ()).throw(ValueError("config.toml 读不懂")))
    env.rs.run_once(100.0)
    with env.store.tx() as tx:
        assert "config.toml 读不懂" in tx.kv_get("router-problem")[-1]["reason"]
    assert not env.tmux.of("new")


def test_pb_guard_only_rejects_odd_pb_path():
    r = subprocess.run([str(ROOT / "bin" / "pb"), "guard", "--only", "/r/p b"],
                       input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "/r/p b x"}}),
                       capture_output=True, text=True, timeout=10)
    assert r.returncode == 2


def test_router_settings_wait_for_turn_and_human_to_finish(env):
    env.rs.run_once(100)
    env.configs.save({'router_model': 'opus', 'router_effort': 'high'}, env.configs.current().version, 'model', 101)
    env.rs.run_once(102)
    assert len(env.tmux.of('new')) == 1
    env.rs.on_hook('claude-stop', {})
    env.tmux.attached_names.add('pb-router-claude')
    env.rs.run_once(103)
    assert len(env.tmux.of('new')) == 1
    env.tmux.attached_names.clear()
    env.rs.run_once(104)
    assert len(env.tmux.of('new')) == 2
    argv = env.tmux.of('new')[-1][3]
    assert argv[argv.index('--model') + 1] == 'opus'
    assert argv[argv.index('--effort') + 1] == 'high'
    assert info(env)['model'] == 'opus' and info(env)['resumed'] is False


def test_router_legacy_name_migrates_without_restarting(env):
    env.rs.run_once(100)
    original = info(env)
    env.tmux.rename('pb-router-claude', 'pb-router')
    with env.store.tx() as tx:
        row = tx.kv_get('router'); row.pop('session'); tx.kv_set('router', row)
    env.tmux.calls.clear()
    env.rs.run_once(101)
    assert env.tmux.of('rename') == [('rename', 'pb-router', 'pb-router-claude')]
    assert not env.tmux.of('new') and info(env)['token'] == original['token']
    assert env.rs.session_name() == 'pb-router-claude'


def test_dead_router_with_changed_model_does_not_resume_old_preferences(env):
    env.rs.run_once(100)
    env.configs.save({'router_model': 'opus'}, env.configs.current().version, 'model', 101)
    env.tmux.dead.add('pb-router-claude')
    env.rs.run_once(200)
    assert info(env)['resumed'] is False
    assert '--resume' not in env.tmux.of('new')[-1][3]


def test_dsh_router_bell_confirms_turn_and_recovers_own_session(env):
    env.configs.save({'router_cli': 'dsh'}, env.configs.current().version, 'dsh', 1)
    env.rs.run_once(100)
    [new] = env.tmux.of('new')
    assert new[1] == 'pb-router-dsh' and new[3][0] == str(Path.home() / '.local/bin/dst')
    assert new[4]['DSH_PERMISSION_MODE'] == 'read-only' and new[4]['DSH_TUI_PRESET'] == 'minimal'
    assert env.tmux.of('bell')[0][1] == 'pb-router-dsh'
    sid = '12345678-1234-1234-1234-123456789abc'
    folder = Path(new[4]['DSH_TUI_SESSION_ROOT']) / 'workspace' / ('session-' + sid)
    folder.mkdir(parents=True)
    (folder / 'session.v4.jsonl.zstd').write_bytes(b'fixture')
    env.rs.on_hook('dst-bell', {})
    assert info(env)['busy'] is False and info(env)['session_id'] == sid
    for now in (200, 400):
        env.tmux.dead.add('pb-router-dsh')
        env.rs.run_once(now)
        argv = env.tmux.of('new')[-1][3]
        assert argv[-2:] == ['--resume', sid] and info(env)['resumed']
        env.rs.on_hook('dst-bell', {})


def test_codex_callback_allows_repeated_recovery_without_transcript(env):
    env.configs.save({'router_cli': 'codex'}, env.configs.current().version, 'codex', 1)
    env.rs.run_once(100)
    for now in (200, 400):
        env.rs.on_hook('codex-notify', {'type': 'agent-turn-complete', 'thread-id': 'own-codex'})
        assert info(env)['callback_seen'] and not info(env)['busy']
        env.tmux.dead.add('pb-router-codex')
        env.rs.run_once(now)
        assert 'resume' in env.tmux.of('new')[-1][3]
        assert 'own-codex' in env.tmux.of('new')[-1][3] and info(env)['resumed']


def test_switch_from_dsh_waits_for_bell(env):
    env.configs.save({'router_cli': 'dsh'}, env.configs.current().version, 'dsh', 1)
    env.rs.run_once(100)
    env.configs.save({'router_cli': 'claude'}, env.configs.current().version, 'switch', 101)
    env.rs.run_once(102)
    assert len(env.tmux.of('new')) == 1
    env.rs.on_hook('dst-bell', {})
    env.rs.run_once(103)
    assert env.tmux.of('new')[-1][1] == 'pb-router-claude'
    assert ('kill', 'pb-router-dsh') in env.tmux.calls


def test_group_candidate_card_has_recent_tickets_but_no_chat_history(env):
    """近期群聊只给 worker（task.md），研判卡只带工单摘要（与 superagent 一致：router 不看讨论原文）。"""
    from tests.conftest import ME, trig
    c = env.configs.current()
    env.configs.save({"groups": [{"chat_id": "oc_g", "receive": "all"}]}, c.version, "群", 1)
    old = trig("first", actor=ME, chat="oc_g", at=90, text="已有问题的上下文")
    current = trig("next", actor=ME, chat="oc_g", at=100, text="再按800元算一下")
    with env.store.tx() as tx:
        tx.put("trigger", old.id, old.to_json(), at=old.at)
        task = env.tickets.accept(tx, trigger=old, item={"eval_id": "old", "worker": "qa", "cli": "claude",
                                                        "title": "费用核对"}, policy_version=2, now=90)
    assert env.intake.receive(current, 100) == "queued"
    [batch] = env.evals.start_ready(101)
    env.rs._enqueue_card(batch, batch.eval_id, 101)
    [message] = env.relay.pending()
    text = message["text"]
    assert task.id in text and "同群同发起人的近期工单候选" in text
    assert "已有问题的上下文" not in text


def test_candidate_card_shows_group_name_and_note_but_not_default_directory(env):
    from tests.conftest import ME, trig
    from person_bot.model import Addressed
    c = env.configs.current()
    env.configs.save({"groups": [{"chat_id": "oc_g", "note": "消保项目群", "directory": None}]}, c.version, "群", 1)
    with env.store.tx() as tx:
        tx.kv_set("feishu-chat-names", {"oc_g": "消保产研沟通"})
    incoming = trig("hi", actor=ME, chat="oc_g", at=100, addressed=Addressed.mention_bot)
    env.intake.receive(incoming, 100)
    [batch] = env.evals.start_ready(101)
    env.rs._enqueue_card(batch, batch.eval_id, 101)
    [message] = env.relay.pending()
    assert "群：消保产研沟通（oc_g）" in message["text"]
    assert "群说明（人工填写，仅供参考）：消保项目群" in message["text"]
    assert "默认目录" not in message["text"]


def test_router_prompt_includes_team_communication_and_scope_only(env):
    c = env.configs.current()
    env.configs.save({"team_communication": "称呼用您", "team_scope": "只接消保平台", "team_delivery": "PR 附截图"},
                     c.version, "团队段", 1)
    env.rs.run_once(100.0)
    text = (env.tmp / "state" / "run" / "router" / "prompt.md").read_text()
    assert "称呼用您" in text and "只接消保平台" in text and "PR 附截图" not in text


def _ready_ticket(env, msg="rp1"):
    from tests.conftest import ME, trig
    from person_bot.model import Addressed, Report, ReportState
    source = trig(msg, actor=ME, chat="oc_g", at=100, addressed=Addressed.mention_bot)
    with env.store.tx() as tx:
        tx.put("trigger", source.id, source.to_json(), at=source.at)
        t = env.tickets.accept(tx, trigger=source, item={"eval_id": msg, "worker": "coding", "cli": "claude",
                                                         "directory": None, "title": "压测报错"},
                               policy_version=env.configs.current().version, now=100)
    env.tickets.report(t.id, Report(ReportState.ready, "结论", 105.0), 105.0)
    with env.store.tx() as tx:
        tx.kv_set(f"relay-done:rp-{t.id}-1", 106.0)   # 报告卡已送达旧 router，它还没来得及回复就被重启
    return t


def test_router_restart_resends_report_it_never_answered(env):
    env.rs.run_once(100.0)
    t = _ready_ticket(env)
    env.tmux.dead.add("pb-router-claude")
    env.rs.run_once(110.0)
    [again] = [x for x in env.relay.pending() if x["kind"] == "report"]
    assert again["msg_id"] == f"rp-{t.id}-1-r1" and again["text"].startswith(f"[msg:rp-{t.id}-1-r1] ")
    assert again["ref"] == {"ticket_id": t.id}


def test_router_restart_does_not_resend_answered_report(env):
    env.rs.run_once(100.0)
    t = _ready_ticket(env)
    with env.store.tx() as tx:   # router 已经回复过（出站队列里有结果）
        env.tickets.outbox.queue(tx, key="result-x", ticket_id=t.id, worker="coding", channel=t.channels[0],
                                 purpose="result", text="已查明原因", reply_to=None, now=107.0)
    env.tmux.dead.add("pb-router-claude")
    env.rs.run_once(110.0)
    assert not [x for x in env.relay.pending() if x["kind"] == "report"]


def test_boundary_card_and_evaluation_commit_together(env, monkeypatch):
    import pytest
    env.rs.run_once(100)
    env.intake.receive(from_event(EV_AT_BOT, CFG), now=101)
    def unavailable(*args):
        raise RuntimeError("interrupted")
    monkeypatch.setattr(env.rs, "_enqueue_card", unavailable)
    with pytest.raises(RuntimeError, match="interrupted"):
        env.rs.run_once(102)
    assert not env.evals.outstanding()
    assert len(env.evals.start_ready(103)) == 1


def test_boundary_receipt_is_not_lost_on_failure(env, monkeypatch):
    import pytest
    env.rs.run_once(100)
    env.intake.receive(from_event(EV_AT_BOT, CFG), now=101)
    env.rs.run_once(102)
    [b] = env.evals.outstanding()
    write_transcript(env, f"[msg:{b.eval_id}] 候选")
    def interrupted(*args):
        raise RuntimeError("interrupted")
    with monkeypatch.context() as patch:
        patch.setattr(env.evals, "mark_delivered", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            env.rs.run_once(103)
    assert env.relay.pending()[0]["msg_id"] == b.eval_id
    env.rs.run_once(104)
    with env.store.tx() as tx:
        assert tx.get("thread", b.thread)["evaluating"]["delivered_at"] == 104
