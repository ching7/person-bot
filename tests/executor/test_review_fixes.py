"""第 3a 份审阅修复的回归测试（每条对应审阅意见编号）。"""
import os
import stat
import subprocess
from pathlib import Path

import pytest
from tests.executor.test_runner import FakeTmux, env, follow_up, load, make_ticket  # noqa: F401
from tests.executor.test_workdir import git_repo, ticket as wticket

from person_bot.config import Config, Directory
from person_bot.agents import adapter_for
from person_bot.executor.launch import first_message, write_pb_wrapper
from person_bot.executor.workdir import prepare_dir
from person_bot.ids import key
from person_bot.model import AssignmentState, Report, ReportState


def last(env, t):
    return load(env, t.id).assignments[-1]


# C1：CLI 已退出的窗格不再接收粘贴
def test_dead_pane_never_receives_paste(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    env.tmux.dead.add("pb-worker-claude-T-0001")
    iid = follow_up(env, t)
    env.clock.now = 110.0
    env.ex.run_once(env.clock.now)
    assert not [c for c in env.tmux.of("paste") if iid in c[2]]
    assert len(env.tmux.of("new")) == 2 and "--resume" in env.tmux.of("new")[-1][3]


def test_session_runs_cli_directly_with_remain_on_exit(env):
    make_ticket(env)
    env.ex.run_once(env.clock.now)
    argv = env.tmux.of("new")[0][3]
    assert argv[0] == "claude" and "exec" not in " ".join(argv)


# I1：命令行长度与启动失败
def test_argv_small_even_with_huge_message(tmp_path):
    (tmp_path / "p.md").write_text("规则" * 3000)
    t = wticket()
    for cli in ("claude", "codex", "dsh"):
        argv = adapter_for(cli).argv(session_id="s", prompt_file=tmp_path / "p.md", settings_file=tmp_path / "s",
                           add_dirs=[], first_message="[input:x] 见文件", pb=Path("/p/pb"), resume=False,
                           workdir=tmp_path)
        assert sum(len(a.encode()) for a in argv) < 4000, cli


def test_launch_fails_ticket_after_three_errors(env):
    t = make_ticket(env)

    def boom(*a, **k):
        raise RuntimeError("command too long")
    env.tmux.new = boom
    for i in range(3):
        env.ex.run_once(1e6 + i * 1000)
    assert load(env, t.id).reports[-1].state == ReportState.failed
    assert env.effects.due("launch", 1e9, 10) == []


# I2：投递不会无限循环
def test_delivery_stops_when_start_fails(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    with env.store.tx() as tx:
        env.tickets.assignment_update(tx, t.id, cli_alive=False)
    env.configs.save({"directories": []}, env.configs.current().version, "删目录", 101.0)
    follow_up(env, t)
    for i in range(3):
        env.ex.run_once(200.0 + i * 100)
    assert [r.state for r in load(env, t.id).reports].count(ReportState.failed) == 1
    assert env.effects.due("delivery", 1e9, 10) == []


def test_repaste_is_capped(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    iid = follow_up(env, t)
    for i in range(12):
        env.ex.run_once(110.0 + i * 100)
    assert len([c for c in env.tmux.of("paste") if iid in c[2]]) == 5


def test_codex_confirm_without_thread_id(env):
    t = make_ticket(env, cli="codex")
    env.ex.run_once(env.clock.now)
    iid = follow_up(env, t)
    env.ex.run_once(110.0)
    day = env.tmp / "codex" / "2026" / "11" / "06"
    day.mkdir(parents=True)
    (day / "rollout-2026-11-06T17-00-00-abc.jsonl").write_text(f'{{"text": "[input:{iid}] 补充一下"}}\n')
    env.ex.run_once(111.0)
    assert [i for i in load(env, t.id).inputs if i.id == iid][0].read


# I3：回合结束信号丢失时不永久占槽
def test_dead_pane_ends_turn_and_frees_slot(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    assert env.ex.running_turns("auto") == 1
    env.tmux.dead.add("pb-worker-claude-T-0001")
    env.ex.run_once(120.0)
    a = last(env, t)
    assert not a.cli_alive and a.turn_ended_at == 120.0 and env.ex.running_turns("auto") == 0
    assert load(env, t.id).reports[-1].state == ReportState.waiting


def test_unchanged_screen_ends_stale_turn(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    env.tmux.screen = "同一屏"
    env.ex.run_once(200.0)
    env.ex.run_once(200.0 + 899)
    assert last(env, t).turn_ended_at is None
    env.ex.run_once(200.0 + 901)
    assert last(env, t).turn_ended_at == 1101.0


# I4：worktree 名不能逃出工作根目录、不同工单不共用
def test_worktree_name_cannot_escape(tmp_path):
    repo = git_repo(tmp_path / "repo")
    c = Config(directories=(Directory(str(repo), "code", "d", True),))
    for bad in ("../../x", str(repo), "a/b"):
        p = prepare_dir(wticket(directory=str(repo), name=bad), c, tmp_path / "work")
        assert p.resolve().parent == (tmp_path / "work").resolve()
    p1 = prepare_dir(wticket(directory=str(repo), name="same", id="t1"), c, tmp_path / "work")
    p2 = prepare_dir(wticket(directory=str(repo), name="same", id="t2"), c, tmp_path / "work")
    assert p1 != p2


# I5：dsh 也会续跑
def test_dsh_resumes_after_idle_exit(env):
    t = make_ticket(env, cli="dsh")
    env.ex.run_once(env.clock.now)
    with env.store.tx() as tx:
        env.tickets.assignment_update(tx, t.id, cli_alive=False, turn_ended_at=101.0)
    follow_up(env, t)
    env.ex.run_once(200.0)
    assert env.tmux.of("new")[-1][3][-1] == "-c"


# I6：人的消息恢复已结束工单：续跑原会话、用人工池、不踢掉正在看的人
def test_resumed_ended_ticket_uses_resume_and_human_pool(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    env.tickets.report(t.id, Report(ReportState.ready, "done", 101.0), 101.0)
    make_ticket(env, "om_other")            # 占住自动化池
    env.ex.run_once(102.0)
    tr = follow_up_trigger(env, t)
    with env.store.tx() as tx:
        assert env.tickets.resume_or_reject(tx, t.id, tr, now=103.0)
    env.ex.run_once(104.0)
    new = [c for c in env.tmux.of("new") if c[1] == "pb-worker-claude-T-0001"][-1]
    assert "--resume" in new[3] and last(env, t).pool == "human"


def test_attached_session_is_not_killed_on_restart(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    env.tmux.attached_names.add("pb-worker-claude-T-0001")
    env.tmux.dead.add("pb-worker-claude-T-0001")
    follow_up(env, t)
    env.ex.run_once(200.0)
    assert not env.tmux.of("kill") and len(env.tmux.of("new")) == 1


def follow_up_trigger(env, t, msg="om_resume"):
    from person_bot.model import ActorKind, Trigger
    tr = Trigger(key("feishu", msg), "feishu", msg, (t.subscriptions[0],), "ou_w", ActorKind.person, None, "oc_g",
                 "group", 3.0, "再看下", {})
    with env.store.tx() as tx:
        tx.put("trigger", tr.id, tr.to_json(), at=tr.at)
    return tr


# I7：工单结束后 CLI 退出、token 失效
def test_end_exits_cli_and_invalidates_token(env):
    from person_bot.pbapi import PbApi
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    token = last(env, t).token
    env.tickets.report(t.id, Report(ReportState.ready, "done", 101.0), 101.0)
    assert last(env, t).state == AssignmentState.ended
    assert PbApi(env.store, env.tickets).handle("report", token, {"state": "progress"})[0] == 401
    with env.store.tx() as tx:
        env.tickets.assignment_update(tx, t.id, turn_ended_at=102.0)
    env.ex.run_once(103.0)
    assert ("paste", "pb-worker-claude-T-0001", "/exit") in env.tmux.calls


# I8：屏幕检查只对 claude、只在启动后一分钟内、人在时不按键
def test_screen_watch_scoped(env):
    t = make_ticket(env, cli="codex")
    env.ex.run_once(env.clock.now)
    env.tmux.screen = "Yes, I trust this folder · Not logged in"
    env.ex.run_once(105.0)
    assert not env.tmux.of("keys") and load(env, t.id).reports == ()
    env.tmux.screen = ""
    c = make_ticket(env, "om_c")
    with env.store.tx() as tx:
        env.tickets.assignment_update(tx, t.id, turn_ended_at=105.0)
    env.ex.run_once(300.0)
    env.tmux.screen = "Yes, I trust this folder · Not logged in"   # 启动一分钟之后才出现
    env.ex.run_once(300.0 + 120)
    assert not env.tmux.of("keys") and load(env, c.id).reports == ()


# I9：原地运行的目录（非 git 或不开 worktree）同时只跑一个编码工单
def test_inplace_dir_serialized_even_with_worktree_flag(env, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    cur = env.configs.current()
    env.configs.save({"directories": [{"path": str(plain), "kind": "code", "description": "非 git",
                                       "default_cli": "claude", "worktree": True}], "slots_auto": 4},
                     cur.version, "x", 1.0)
    make_ticket(env, "om_1", worker="coding", directory=str(plain))
    make_ticket(env, "om_2", worker="coding", directory=str(plain))
    env.ex.run_once(env.clock.now)
    assert len(env.tmux.of("new")) == 1


# I10：多行消息用 bracketed paste
def test_paste_uses_bracketed_paste():
    from tests.executor.test_tmux import Run
    from person_bot.executor.tmux import Tmux
    r = Run()
    Tmux(r).paste("s", "第一行\n/第二行")
    assert r.calls[1][0][:3] == ["tmux", "paste-buffer", "-p"]


# 升级的小问题：token 文件权限、路径加引号、回调忽略已结束工单、/admin 防护
def test_pb_wrapper_private_from_creation(tmp_path):
    w = write_pb_wrapper(tmp_path / "run" / "pb", real=Path("/p/pb"), port=1, token="t")
    assert stat.S_IMODE(os.stat(w).st_mode) == 0o700 and stat.S_IMODE(os.stat(w.parent).st_mode) == 0o700


def test_paths_with_spaces_are_quoted(tmp_path):
    import json
    p = adapter_for("claude").write_config(tmp_path, Path("/a b/pb"), guard=False)
    assert json.loads(p.read_text())["hooks"]["Stop"][0]["hooks"][0]["command"] == "'/a b/pb' hook claude-stop"


def test_hooks_ignore_ended_ticket_and_empty_token(env):
    from person_bot.pbapi import Hooks
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    token = last(env, t).token
    env.tickets.report(t.id, Report(ReportState.ready, "done", 101.0), 101.0)
    n = len(load(env, t.id).reports)
    Hooks(env.store, env.tickets, clock=lambda: 150.0).handle("claude-stop", {"token": token, "payload": {}})
    Hooks(env.store, env.tickets).handle("claude-stop", {"token": "", "payload": {}})
    assert len(load(env, t.id).reports) == n
    assert last(env, t).turn_ended_at == 150.0   # 回合结束仍要记下，收尾退出 CLI 靠它


# 用户要求：工单会话保留时长可配置
def test_ended_ticket_session_cleaned_after_keep_time(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    env.configs.save({"session_keep_s": 3600}, env.configs.current().version, "保留 1 小时", 100.0)
    env.tickets.report(t.id, Report(ReportState.ready, "done", 101.0), 101.0)
    env.ex.cleanup(101.0 + 3599)
    assert ("kill", "pb-worker-claude-T-0001") not in env.tmux.calls
    env.tmux.attached_names.add("pb-worker-claude-T-0001")
    env.ex.cleanup(101.0 + 3601)
    assert ("kill", "pb-worker-claude-T-0001") not in env.tmux.calls      # 人在看，不关
    env.tmux.attached_names.clear()
    env.ex.cleanup(101.0 + 3602)
    assert ("kill", "pb-worker-claude-T-0001") in env.tmux.calls


def test_session_keep_must_not_be_negative(env):
    with pytest.raises(ValueError):
        env.configs.save({"session_keep_s": -1}, env.configs.current().version, "x", 1.0)


# 用户要求：直接在指定目录改；非 git 的代码目录由影子仓库在工单前后打快照
def test_inplace_coding_snapshots_non_git_dir_before_and_after(env, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.txt").write_text("v1")
    cur = env.configs.current()
    env.configs.save({"directories": [{"path": str(proj), "kind": "code", "description": "非 git 代码目录",
                                       "default_cli": "claude", "worktree": False}]}, cur.version, "x", 1.0)
    t = make_ticket(env, worker="coding", directory=str(proj))
    env.ex.run_once(env.clock.now)
    assert env.tmux.of("new")[0][2] == str(proj)              # 原地运行
    with env.store.tx() as tx:
        snaps = tx.kv_get(f"shadow:{t.id}")
    assert snaps and snaps["before"]
    env.tickets.report(t.id, Report(ReportState.ready, "done", 101.0), 101.0)
    with env.store.tx() as tx:
        env.tickets.assignment_update(tx, t.id, turn_ended_at=102.0)
    (proj / "a.txt").write_text("v2")
    env.ex.run_once(103.0)
    with env.store.tx() as tx:
        assert tx.kv_get(f"shadow:{t.id}")["after"]


def test_coding_ticket_rejected_on_doc_directory(env):
    from person_bot.evals import Evals
    cur = env.configs.current()
    env.configs.save({"directories": [{"path": str(env.docs), "kind": "doc", "description": "文档",
                                       "default_cli": "claude", "worktree": False}]}, cur.version, "x", 1.0)
    errors = Evals(env.store, env.configs, None, None)._validate(
        {"worker": "coding", "cli": "claude", "directory": str(env.docs)}, env.configs.current(), 0.0)
    assert errors == "docDirectoryReadOnly"
