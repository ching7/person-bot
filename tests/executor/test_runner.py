import dataclasses
from pathlib import Path
from types import SimpleNamespace

import pytest

from person_bot.config import ConfigStore
from person_bot.effects import Effects
from person_bot.executor.runner import Executor
from person_bot.ids import key
from person_bot.model import ActorKind, Addressed, Report, ReportState, Ticket, Trigger
from person_bot.outbox import Outbox
from person_bot.tickets import Tickets

PROMPTS = Path(__file__).resolve().parents[2] / "prompts"


class FakeTmux:
    def __init__(self):
        self.sessions, self.calls = set(), []
        self.attached_names, self.screen, self.dead = set(), "", set()

    def pane_alive(self, name):
        return name in self.sessions and name not in self.dead

    def has(self, name):
        return name in self.sessions

    def new(self, name, cwd, argv, env):
        self.sessions.add(name)
        self.dead.discard(name)
        self.calls.append(("new", name, str(cwd), argv, env))

    def paste(self, name, text):
        self.calls.append(("paste", name, text))

    def keys(self, name, *keys):
        self.calls.append(("keys", name, keys))

    def kill(self, name):
        self.sessions.discard(name)
        self.calls.append(("kill", name))

    def rename(self, old, new):
        assert old in self.sessions and new not in self.sessions
        self.sessions.remove(old)
        self.sessions.add(new)
        for names in (self.dead, self.attached_names):
            if old in names:
                names.remove(old)
                names.add(new)
        self.calls.append(("rename", old, new))

    def attached(self, name):
        return name in self.attached_names

    def capture(self, name, lines=60):
        return self.screen

    def hook_bell(self, name, command):
        self.calls.append(("bell", name, command))

    def of(self, kind):
        return [c for c in self.calls if c[0] == kind]


@pytest.fixture
def env(store, tmp_path):
    cs = ConfigStore(store)
    c = cs.current()
    docs = tmp_path / "docs"
    docs.mkdir()
    cs.save({"directories": [{"path": str(docs), "kind": "doc", "description": "文档", "default_cli": "claude",
                              "worktree": False}],
             "whitelist": [p.to_json() for p in c.whitelist] + [{"name": "王磊", "open_id": "ou_w"}],
             "slots_auto": 1, "slots_human": 1}, c.version, "测试", 0.0)
    fx = Effects(store)
    ob = Outbox(store, fx)
    tk = Tickets(store, cs, fx, ob)
    tmux = FakeTmux()
    clock = SimpleNamespace(now=100.0)
    ex = Executor(store, cs, tk, fx, tmux, state=tmp_path / "state", port=8787, pb=Path("/p/bin/pb"),
                  prompts=PROMPTS, clock=lambda: clock.now, sleep=lambda s: None,
                  codex_sessions=tmp_path / "codex")
    return SimpleNamespace(store=store, configs=cs, tickets=tk, effects=fx, outbox=ob, tmux=tmux, ex=ex,
                           clock=clock, docs=docs, tmp=tmp_path)


def make_ticket(env, msg="om_1", worker="qa", cli="claude", directory="docs", actor="ou_w") -> Ticket:
    t = Trigger(key("feishu", msg), "feishu", msg, (f"oc_g:{msg}",), actor, ActorKind.person, Addressed.mention_bot,
                "oc_g", "group", 1.0, "帮忙看下", {})
    with env.store.tx() as tx:
        tx.put("trigger", t.id, t.to_json(), at=t.at)
        return env.tickets.accept(tx, trigger=t, item={"eval_id": f"ev-{msg}", "worker": worker, "cli": cli,
                                                       "directory": str(env.docs) if directory == "docs" else directory,
                                                       "title": "看下", "worktree_name": msg},
                                  policy_version=2, now=1.0)


def load(env, tid) -> Ticket:
    with env.store.tx() as tx:
        return Ticket.from_json(tx.get("ticket", tid))


def follow_up(env, t, msg="om_f", actor="ou_w"):
    tr = Trigger(key("feishu", msg), "feishu", msg, (t.subscriptions[0],), actor, ActorKind.person, None, "oc_g",
                 "group", 2.0, "补充一下", {})
    with env.store.tx() as tx:
        tx.put("trigger", tr.id, tr.to_json(), at=tr.at)
        env.tickets.deliver(tx, t.id, tr, True, now=2.0)
    return key("input", t.id, "trigger", tr.id)


def test_launch_starts_session_with_env_and_marks_turn(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    [new] = env.tmux.of("new")
    assert new[1] == "pb-worker-claude-T-0001" and new[2] == str(env.docs)
    assert new[4]["PB_ROLE"] == "worker" and new[4]["PB_TICKET"] == t.id and new[4]["PB_PORT"] == "8787"
    assert len(new[4]["PB_TOKEN"]) == 64 and new[4]["PATH"].startswith(str(env.tmp / "state" / "run" / t.id) + ":/p/bin:")
    assert "claude" in " ".join(new[3])
    a = load(env, t.id).assignments[-1]
    assert a.turn_started_at == 100.0 and a.session == "pb-worker-claude-T-0001" and a.token == new[4]["PB_TOKEN"]


def test_trust_prompt_auto_answered(env):
    make_ticket(env)
    env.tmux.screen = "Is this a project you trust? Yes, I trust this folder"
    env.ex.run_once(env.clock.now)
    assert ("keys", "pb-worker-claude-T-0001", ("Down",)) in env.tmux.calls and ("keys", "pb-worker-claude-T-0001", ("Enter",)) in env.tmux.calls


def test_login_prompt_fails_ticket(env):
    t = make_ticket(env)
    env.tmux.screen = "Not logged in · Please run /login"
    env.ex.run_once(env.clock.now)
    last = load(env, t.id).reports[-1]
    assert last.state == ReportState.failed and "登录" in last.summary


def test_auto_pool_full_queues_launch(env):
    make_ticket(env, "om_1")
    make_ticket(env, "om_2")
    env.ex.run_once(env.clock.now)
    assert len(env.tmux.of("new")) == 1


def test_human_wake_uses_human_pool_when_auto_full(env):
    a = make_ticket(env, "om_a")
    env.ex.run_once(env.clock.now)
    with env.store.tx() as tx:  # a 的回合结束、CLI 已空闲退出
        env.tickets.assignment_update(tx, a.id, turn_ended_at=101.0, cli_alive=False)
    make_ticket(env, "om_b")   # b 占住自动化池
    env.ex.run_once(env.clock.now)
    follow_up(env, a)
    env.clock.now = 200.0
    env.ex.run_once(env.clock.now)
    resumes = [c for c in env.tmux.of("new") if c[1] == "pb-worker-claude-T-0001"]
    assert len(resumes) == 2 and "--resume" in resumes[-1][3]
    assert load(env, a.id).assignments[-1].pool == "human"


def test_delivery_waits_while_attached(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    env.tmux.attached_names.add("pb-worker-claude-T-0001")
    iid = follow_up(env, t)
    env.clock.now = 110.0
    env.ex.run_once(env.clock.now)
    assert not [c for c in env.tmux.of("paste") if iid in c[2]]
    env.tmux.attached_names.clear()
    env.clock.now = 200.0
    env.ex.run_once(env.clock.now)
    assert [c for c in env.tmux.of("paste") if c[2].startswith(f"[input:{iid}] ")]


def test_delivery_retries_until_seen_in_transcript(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    transcript = env.tmp / "t.jsonl"
    transcript.write_text("")
    with env.store.tx() as tx:
        env.tickets.assignment_update(tx, t.id, transcript=str(transcript))
    iid = follow_up(env, t)
    env.clock.now = 110.0
    env.ex.run_once(env.clock.now)
    pasted = lambda: [c for c in env.tmux.of("paste") if iid in c[2]]  # noqa: E731
    assert len(pasted()) == 1
    env.clock.now = 140.0
    env.ex.run_once(env.clock.now)
    assert len(pasted()) == 1                       # 60 秒内只等确认
    env.clock.now = 400.0
    env.ex.run_once(env.clock.now)
    assert len(pasted()) == 2                       # 超时未见，重投
    transcript.write_text(f'{{"x": "[input:{iid}] 补充一下"}}\n{{"y": "[input:{iid}] 补充一下"}}\n')
    env.clock.now = 410.0
    env.ex.run_once(env.clock.now)
    inp = [i for i in load(env, t.id).inputs if i.id == iid][0]
    assert inp.read
    env.clock.now = 2000.0
    env.ex.run_once(env.clock.now)
    assert len(pasted()) == 2


def test_message_queued_in_claude_is_neither_read_nor_pasted_again(env):
    """排在当前动作后面的消息：不算读到（工单此时结束要放回研判），也不因为「没确认」反复重贴。"""
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    transcript = env.tmp / "t.jsonl"
    transcript.write_text("")
    with env.store.tx() as tx:
        env.tickets.assignment_update(tx, t.id, transcript=str(transcript))
    iid = follow_up(env, t)
    queued = f'{{"type":"queue-operation","operation":"enqueue","content":"[input:{iid}] 补充一下"}}\n'
    for now in (110.0, 140.0, 170.0, 200.0, 230.0):
        if now == 140.0:
            transcript.write_text(queued)
        env.clock.now = now
        env.ex.run_once(now)
    inp = [i for i in load(env, t.id).inputs if i.id == iid][0]
    assert not inp.read and len([c for c in env.tmux.of("paste") if iid in c[2]]) == 1
    transcript.write_text(queued + f'{{"attachment":{{"type":"queued_command","prompt":"[input:{iid}] 补充一下"}}}}\n')
    env.clock.now = 240.0
    env.ex.run_once(240.0)
    assert [i for i in load(env, t.id).inputs if i.id == iid][0].read


def test_prepare_failure_fails_ticket(env):
    t = make_ticket(env, worker="coding", directory="/not/configured")
    env.ex.run_once(env.clock.now)
    last = load(env, t.id).reports[-1]
    assert last.state == ReportState.failed and "目录" in last.summary and not env.tmux.of("new")


def test_cancel_escapes_then_kills(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    with env.store.tx() as tx:
        env.tickets.stop(tx, t.id, by_person=True, now=101.0)
    env.ex.run_once(101.0)
    assert ("keys", "pb-worker-claude-T-0001", ("Escape",)) in env.tmux.calls
    assert ("paste", "pb-worker-claude-T-0001", "/exit") in env.tmux.calls
    env.ex.run_once(140.0)
    assert ("kill", "pb-worker-claude-T-0001") in env.tmux.calls


def test_idle_exit_after_keep_time(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    with env.store.tx() as tx:
        env.tickets.assignment_update(tx, t.id, turn_ended_at=100.0)
    env.ex.run_once(100.0 + 7200 - 1)
    assert ("paste", "pb-worker-claude-T-0001", "/exit") not in env.tmux.calls
    env.ex.run_once(100.0 + 7200 + 1)
    assert ("paste", "pb-worker-claude-T-0001", "/exit") in env.tmux.calls
    assert load(env, t.id).assignments[-1].cli_alive is False


def test_dsh_launch_registers_bell_hook_with_token(env):
    t = make_ticket(env, cli="dsh")
    env.ex.run_once(env.clock.now)
    [hook] = env.tmux.of("bell")
    wrapper = env.tmp / "state" / "run" / t.id / "pb"
    assert hook[1] == "pb-worker-dsh-T-0001" and hook[2].startswith(str(wrapper)) and "hook dst-bell" in hook[2]
    assert f"PB_TOKEN={load(env, t.id).assignments[-1].token}" in wrapper.read_text()


def test_dsh_delivery_confirmed_from_screen_prompt_marker(env):
    t = make_ticket(env, cli="dsh")
    env.ex.run_once(env.clock.now)
    iid = follow_up(env, t)
    env.clock.now = 110.0
    env.ex.run_once(env.clock.now)
    env.tmux.screen = f"⚡ 插话 · 下一步送达\n  ↳ [input:{iid}] 补充一下"   # 还在排队，不算送达
    env.ex.run_once(111.0)
    assert not [i for i in load(env, t.id).inputs if i.id == iid][0].read
    env.tmux.screen = f"  ❯ [input:{iid}] 补充一下"
    env.ex.run_once(112.0)
    assert [i for i in load(env, t.id).inputs if i.id == iid][0].read


def test_late_trust_prompt_answered_on_later_round(env):
    make_ticket(env)
    env.ex.run_once(env.clock.now)          # 启动时还没出现确认框
    env.tmux.screen = "Quick safety check ... Yes, I trust this folder"
    env.ex.run_once(env.clock.now + 2)
    assert ("keys", "pb-worker-claude-T-0001", ("Down",)) in env.tmux.calls


def test_late_login_prompt_fails_ticket(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    env.tmux.screen = "Invalid API key · Please run /login"
    env.ex.run_once(env.clock.now + 2)
    assert load(env, t.id).reports[-1].state == ReportState.failed


def test_first_message_repasted_after_trust_prompt(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    env.tmux.screen = "Yes, I trust this folder"
    env.ex.run_once(env.clock.now + 2)
    env.tmux.screen = ""
    env.ex.run_once(env.clock.now + 4)
    src = key("input", t.id, "trigger", key("feishu", "om_1"))
    pasted = [c for c in env.tmux.of("paste") if c[2].startswith(f"[input:{src}] ")]
    assert pasted and "新工单「看下」" in pasted[0][2]


# ---- 克隆（第 7 份 Task 3）----
from person_bot.executor.runner import Cloner
from person_bot.model import Stage
from person_bot.repos import CloneFailed, Repo
from person_bot.store import set_paused


class FakeRepos:
    def __init__(self):
        self.local, self.remembered = {}, []

    def local_dir(self, path, config):
        return self.local.get(path)

    def cached(self, path):
        return Repo(path, "描述", f"https://gitee.example.com/{path}.git", "")

    def remember_local(self, path, directory):
        self.remembered.append((path, directory))
        self.local[path] = directory


def cloner(env, clone):
    env.repos = FakeRepos()
    env.tickets.repos = env.repos
    root = env.tmp / "root"
    c = env.configs.current()
    env.configs.save({"repos_root": str(root)}, c.version, "t", 0.0)
    return Cloner(env.store, env.configs, env.tickets, env.effects, env.repos, clone=clone)


def repo_ticket(env, msg="om_r", repo="ns/x") -> Ticket:
    t = Trigger(key("feishu", msg), "feishu", msg, (f"oc_g:{msg}",), "ou_w", ActorKind.person, Addressed.mention_bot,
                "oc_g", "group", 1.0, "改个 bug", {})
    with env.store.tx() as tx:
        tx.put("trigger", t.id, t.to_json(), at=t.at)
        ticket = env.tickets.accept(tx, trigger=t, item={"eval_id": f"ev-{msg}", "worker": "coding", "cli": "claude",
                                                         "directory": None, "title": "改", "worktree_name": msg},
                                    policy_version=2, now=1.0)
    env.tickets.request_workspace(ticket.id, {"gitee": repo}, 1.0)   # 定位阶段的 worker 申请这个仓库
    return load(env, ticket.id)


def test_clone_success_launches(env):
    calls = []

    def fake_clone(repo, root, run=None):
        calls.append((repo.path, repo.http, root))
        (root / "x").mkdir(parents=True)
        return root / "x"

    cl = cloner(env, fake_clone)
    t = repo_ticket(env)
    assert load(env, t.id).waiting == "cloning"
    cl.run_once(2.0)
    assert calls == [("ns/x", "https://gitee.example.com/ns/x.git", env.tmp / "root")]
    t = load(env, t.id)
    assert (t.directory, t.waiting) == (str(env.tmp / "root" / "x"), None)
    assert env.repos.remembered == [("ns/x", env.tmp / "root" / "x")]
    assert env.effects.due("clone", 1e9, 10) == [] and [e.key for e in env.effects.due("launch", 3.0, 10)] == [t.id]


def test_clone_fails_three_times_then_choose_repo(env):
    def failing(repo, root, run=None):
        raise CloneFailed("网络不通")

    cl = cloner(env, failing)
    t = repo_ticket(env)
    for now in (2.0, 1000.0):
        cl.run_once(now)
        assert load(env, t.id).waiting == "cloning"
    cl.run_once(1000.5)   # 退避中，不重试
    assert env.effects.due("clone", 1000.5, 10) == [] and env.effects.due("clone", 1e9, 10)[0].attempts == 2
    cl.run_once(5000.0)
    t = load(env, t.id)
    assert t.waiting == "choose_repo" and env.tickets.stage(t, False) == Stage.choose_repo
    assert t.attention.question == "克隆 ns/x 失败：网络不通，请重选或重试" and t.attention.candidates == ("ns/x",)
    assert env.effects.due("clone", 1e9, 10) == []
    assert [e for e in env.effects.due("launch", 1e9, 10) if e.payload.get("relocate")] == []   # 没有换目录的启动


def test_clone_unexpected_error_also_stops_after_three_attempts(env):
    def broken(repo, root, run=None):
        raise PermissionError("没有写权限")

    cl = cloner(env, broken)
    t = repo_ticket(env)
    for now in (2.0, 1000.0, 5000.0):
        cl.run_once(now)
    t = load(env, t.id)
    assert t.waiting == "choose_repo" and "没有写权限" in t.attention.question
    assert env.effects.due("clone", 1e9, 10) == []


def test_clone_skips_ended_ticket_and_respects_pause(env):
    calls = []
    cl = cloner(env, lambda repo, root, run=None: calls.append(repo) or root / "x")
    t = repo_ticket(env)
    with env.store.tx() as tx:
        set_paused(tx, True, 2.0)
    cl.run_once(3.0)
    assert calls == [] and len(env.effects.due("clone", 3.0, 10)) == 1
    with env.store.tx() as tx:
        set_paused(tx, False, 4.0)
        env.tickets.stop(tx, t.id, by_person=True, now=4.0)
    cl.run_once(5.0)
    assert calls == [] and env.effects.due("clone", 1e9, 10) == []


def test_clone_uses_existing_local_copy(env):
    calls = []
    cl = cloner(env, lambda repo, root, run=None: calls.append(repo))
    t = repo_ticket(env)
    env.repos.local["ns/x"] = env.tmp / "elsewhere"   # 期间别的工单已克隆好
    cl.run_once(2.0)
    assert calls == [] and load(env, t.id).directory == str(env.tmp / "elsewhere")


def test_waiting_tickets_take_no_slot(env):
    cloner(env, lambda *a, **k: None)
    w = repo_ticket(env)                 # slots_auto=1：等待中的工单不占槽位
    q = make_ticket(env, msg="om_q")
    env.ex.run_once(2.0)
    assert load(env, w.id).assignments == () and load(env, q.id).assignments
    assert env.ex.running_turns("auto") == 1


def test_ticket_stopped_mid_clone_keeps_state(env):
    def stop_then_return(repo, root, run=None):
        with env.store.tx() as tx:
            env.tickets.stop(tx, t.id, by_person=True, now=2.5)
        (root / "x").mkdir(parents=True)
        return root / "x"

    cl = cloner(env, stop_then_return)
    t = repo_ticket(env)
    cl.run_once(2.0)
    after = load(env, t.id)
    assert after.state.value == "ended" and after.directory is None and after.waiting is None
    assert env.effects.due("clone", 1e9, 10) == []
    assert [e for e in env.effects.due("launch", 1e9, 10) if e.payload.get("relocate")] == []   # 没有换目录的启动


def test_clone_failure_ignored_after_repo_changed(env):
    def fail_after_reselect(repo, root, run=None):
        with env.store.tx() as tx:   # 克隆期间人改选了别的仓库（又进入克隆）
            env.tickets.save(tx, dataclasses.replace(env.tickets.load(tx, t.id), gitee_repo="ns/other"))
        raise CloneFailed("boom")

    cl = cloner(env, fail_after_reselect)
    t = repo_ticket(env)
    for now in (2.0, 1000.0, 5000.0):
        with env.store.tx() as tx:
            env.tickets.save(tx, dataclasses.replace(env.tickets.load(tx, t.id), gitee_repo="ns/x"))
        cl.run_once(now)
    after = load(env, t.id)
    assert after.waiting == "cloning" and after.attention is None


def test_ticket_keeps_model_settings_across_config_change_and_resume(env):
    c = env.configs.current()
    env.configs.save({'worker_cli': {'qa': 'claude'}, 'worker_model': {'qa': 'sonnet'},
                      'worker_effort': {'qa': 'low'}}, c.version, 'pin', 1)
    t = make_ticket(env)
    c = env.configs.current()
    env.configs.save({'worker_model': {'qa': 'opus'}, 'worker_effort': {'qa': 'high'}}, c.version, 'change', 2)
    assert t.model == 'sonnet' and t.effort == 'low'
    env.ex.run_once(100)
    first = env.tmux.of('new')[-1]
    assert first[3][first[3].index('--model') + 1] == 'sonnet'
    assert first[3][first[3].index('--effort') + 1] == 'low'
    env.tmux.dead.add(first[1])
    env.ex._start(load(env, t.id), 110, pool='human', resume=True)
    argv = env.tmux.of('new')[-1][3]
    assert '--resume' in argv and argv[argv.index('--model') + 1] == 'sonnet'
    assert argv[argv.index('--effort') + 1] == 'low'


def test_recover_renames_legacy_worker_without_restarting(env):
    t = make_ticket(env)
    env.ex.run_once(100)
    name = 'pb-worker-claude-T-0001'
    token = load(env, t.id).assignments[-1].token
    env.tmux.rename(name, 'pb-T-0001')
    with env.store.tx() as tx:
        env.tickets.assignment_update(tx, t.id, session='pb-T-0001')
    env.tmux.calls.clear()
    env.ex.recover(101)
    assert env.tmux.of('rename') == [('rename', 'pb-T-0001', name)]
    assert not env.tmux.of('new') and not env.tmux.of('kill')
    a = load(env, t.id).assignments[-1]
    assert a.session == name and a.token == token


def test_codex_start_hook_token_registered_before_process_launch(env, monkeypatch):
    from person_bot.pbapi import Hooks
    t = make_ticket(env, cli="codex")
    original = env.ex.agent.launch
    def launch(adapter, session, run_dir, argv, variables, pb):
        Hooks(env.store, env.tickets, clock=lambda: env.clock.now).handle("codex-session", {
            "token": variables["PB_TOKEN"], "payload": {"session_id": "real-root", "transcript_path": "/root.jsonl"}})
        return original(adapter, session, run_dir, argv, variables, pb)
    monkeypatch.setattr(env.ex.agent, "launch", launch)
    env.ex.run_once(env.clock.now)
    a = load(env, t.id).assignments[-1]
    assert a.cli_session == "real-root" and a.transcript == "/root.jsonl"


def test_new_group_task_file_includes_history(env):
    from conftest import trig
    previous = trig("old", chat="oc_g", at=0.5, text="之前群里约定按800元每人月算")
    other = trig("private", chat="oc_other", at=0.6, text="另一群的内容不应带入")
    with env.store.tx() as tx:
        for msg in (previous, other):
            tx.put("trigger", msg.id, msg.to_json(), at=msg.at)
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    text = (env.tmp / "state" / "run" / t.id / "task.md").read_text()
    assert "帮忙看下" in text and "之前群里约定按800元每人月算" in text
    assert "仅作背景" in text and "另一群的内容不应带入" not in text


def test_group_task_file_includes_group_note_and_default_directory(env):
    c = env.configs.current()
    env.configs.save({"groups": [{"chat_id": "oc_g", "note": "消保项目群，问题多与消保平台有关",
                                  "directory": str(env.docs)}]}, c.version, "群", 1.0)
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    text = (env.tmp / "state" / "run" / t.id / "task.md").read_text()
    assert "消保项目群，问题多与消保平台有关" in text and f"本群默认目录：`{env.docs}`" in text
    assert "仅供参考" in text


def test_worker_prompt_uses_team_sections_of_accept_version(env):
    t = make_ticket(env)                      # 接单版本 v2：还没有团队段
    c = env.configs.current()
    env.configs.save({"team_delivery": "PR 描述附截图"}, c.version, "团队段", 1.0)
    env.ex.run_once(env.clock.now)
    assert "PR 描述附截图" not in (env.tmp / "state" / "run" / t.id / "prompt.md").read_text()
    newer = make_ticket(env, msg="om_2")
    with env.store.tx() as tx:
        env.tickets.save(tx, __import__("dataclasses").replace(newer, mandate=__import__("dataclasses").replace(
            newer.mandate, policy_version=env.configs.current().version)))
    env.configs.save({"slots_auto": 2}, env.configs.current().version, "槽位", 1.0)
    env.ex.run_once(env.clock.now)
    assert "PR 描述附截图" in (env.tmp / "state" / "run" / newer.id / "prompt.md").read_text()


class FakeAttachments:
    """按 trigger 返回附件说明（真实实现会先下载到本地）。"""
    def __init__(self, by_trigger):
        self.by_trigger, self.asked = by_trigger, []

    def describe(self, trigger_id):
        self.asked.append(trigger_id)
        return self.by_trigger.get(trigger_id, "")


def test_task_file_lists_attachments_of_request_and_recent_group_messages(env):
    """T-0014：截图是同事先单独发在群里的，@ 机器人的消息只说「图片中有报错」。"""
    from conftest import trig
    shot = trig("shot", chat="oc_g", at=0.5, text="[图片]")
    with env.store.tx() as tx:
        tx.put("trigger", shot.id, shot.to_json(), at=shot.at)
    t = make_ticket(env)
    env.ex.attachments = FakeAttachments({shot.id: "- 图片：/att/om_shot/img_1.jpg",
                                          t.mandate.trigger_id: "- 文件：/att/om_1/app.log"})
    env.ex.run_once(env.clock.now)
    text = (env.tmp / "state" / "run" / t.id / "task.md").read_text()
    assert "/att/om_shot/img_1.jpg" in text and "/att/om_1/app.log" in text
    assert text.index("/att/om_1/app.log") < text.index("同群近期对话")   # 本条消息的附件紧跟原文


def test_follow_up_input_lists_attachments(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    iid = follow_up(env, t)
    from person_bot.ids import key
    env.ex.attachments = FakeAttachments({key("feishu", "om_f"): "- 图片：/att/om_f/img_2.png"})
    with env.store.tx() as tx:
        inp = next(i for i in env.tickets.load(tx, t.id).inputs if i.id == iid)
    assert "/att/om_f/img_2.png" in env.ex._input_text(inp)


@pytest.mark.parametrize("action", ["pause", "stop"])
def test_boundary_stop_during_prepare_does_not_start_cli(env, monkeypatch, action):
    from person_bot.store import set_paused
    t = make_ticket(env)
    before = env.ex._task_text
    def interrupt(ticket, trigger):
        with env.store.tx() as tx:
            if action == "stop":
                env.tickets.stop(tx, t.id, by_person=True, now=102)
            else:
                set_paused(tx, True, 102)
        return before(ticket, trigger)
    monkeypatch.setattr(env.ex, "_task_text", interrupt)
    env.ex.run_once(101)
    assert not env.tmux.of("new")
    assert not load(env, t.id).assignments
    if action == "pause":
        assert env.effects.due("launch", 200, 10)


def test_boundary_retry_redelivers_the_original_input(env):
    from person_bot.admin import Admin
    from person_bot.views import Views
    t = make_ticket(env)
    env.ex.run_once(100)
    iid = follow_up(env, t)
    for i in range(9):
        env.ex.run_once(110 + i * 100)
    with env.store.tx() as tx:
        assert Views._delivery_failed(load(env, t.id), tx.select("effect"))
    Admin(env.store, None, env.tickets, clock=lambda: 1200, configs=env.configs).post("retry", {"ticket_id": t.id})
    env.ex.run_once(1201)
    assert len([c for c in env.tmux.of("paste") if iid in c[2]]) == 6
