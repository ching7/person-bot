"""router 不做技术判断：CLI 按配置、目录由 worker 经 pb workspace 判断；两阶段启动保证仓库指令自动加载。"""
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.executor.test_runner import FakeTmux, PROMPTS

from person_bot.config import ConfigStore
from person_bot.effects import Effects
from person_bot.evals import Evals
from person_bot.executor.runner import Executor
from person_bot.intake import Intake
from person_bot.model import Addressed, ActorKind, Ticket, Trigger
from person_bot.ids import key
from person_bot.outbox import Outbox
from person_bot.pbapi import PbApi
from person_bot.tickets import Tickets


class Repos:
    def __init__(self, local=None):
        self.local = local or {}

    def cached(self, path):
        return SimpleNamespace(path=path, desc="仓库描述", http=f"https://code/{path}.git", local=self.local.get(path)) \
            if path in ("team/agent", "team/clone-me") else None

    def local_dir(self, path, config):
        return Path(self.local[path]) if path in self.local else None

    def search(self, keyword, now):
        return [self.cached("team/agent")] if "agent" in keyword else []


@pytest.fixture
def env(store, tmp_path):
    cs = ConfigStore(store)
    c = cs.current()
    code, docs = tmp_path / "code", tmp_path / "docs"
    code.mkdir(); docs.mkdir()
    (code / "AGENTS.md").write_text("仓库约定")
    cs.save({"directories": [{"path": str(code), "kind": "code", "description": "代码", "default_cli": "claude", "worktree": False},
                             {"path": str(docs), "kind": "doc", "description": "文档", "default_cli": "claude", "worktree": False}],
             "whitelist": [p.to_json() for p in c.whitelist] + [{"name": "王磊", "open_id": "ou_w"}],
             "worker_cli": {"qa": "codex"}}, c.version, "测试", 0.0)
    fx = Effects(store)
    ob = Outbox(store, fx)
    tk = Tickets(store, cs, fx, ob, repos=Repos())
    ev = Evals(store, cs, tk, ob, repos=tk.repos)
    tmux = FakeTmux()
    clock = SimpleNamespace(now=100.0)
    ex = Executor(store, cs, tk, fx, tmux, state=tmp_path / "state", port=8787, pb=Path("/p/bin/pb"),
                  prompts=PROMPTS, clock=lambda: clock.now, sleep=lambda s: None, codex_sessions=tmp_path / "codex")
    pb = PbApi(store, tk, clock=lambda: clock.now)
    return SimpleNamespace(store=store, configs=cs, tickets=tk, evals=ev, effects=fx, outbox=ob, tmux=tmux, ex=ex,
                           pb=pb, clock=clock, code=code, docs=docs, intake=Intake(store, cs, tk), tmp=tmp_path)


def route(env, msg="om_1", worker="coding", chat="oc_g", **extra):
    t = Trigger(key("feishu", msg), "feishu", msg, (f"{chat}:{msg}",), "ou_w", ActorKind.person, Addressed.mention_bot,
                chat, "group", 1.0, "帮忙看下压测报错", {})
    env.intake.receive(t, now=1.0)
    [b] = [b for b in env.evals.start_ready(2.0) if b.thread == f"{chat}:{msg}"]
    [r] = env.evals.decide(b.eval_id, [{"trigger_id": t.id, "kind": "accept", "worker": worker, "title": "看压测报错",
                                         "ack": "收到", "category": "线上故障", **extra}], 3.0)
    return r


def load(env, tid) -> Ticket:
    with env.store.tx() as tx:
        return env.tickets.load(tx, tid)


def token(env, tid):
    return load(env, tid).assignments[-1].token


def test_router_technical_fields_are_ignored_and_cli_comes_from_config(env):
    r = route(env, cli="dsh", directory=str(env.code), related_directories=[str(env.docs)], gitee_repo="team/agent")
    assert r["ok"] and set(r["ignored"]) == {"cli", "directory", "related_directories", "gitee_repo"}
    t = load(env, r["ticket_id"])
    assert t.cli == "claude" and t.directory is None and t.gitee_repo is None
    assert load(env, route(env, msg="om_2", worker="qa")["ticket_id"]).cli == "codex"   # 配置里 qa 固定 codex


def test_group_default_directory_skips_locating(env):
    c = env.configs.current()
    env.configs.save({"groups": [{"chat_id": "oc_g", "directory": str(env.code)}]}, c.version, "群", 1.0)
    t = load(env, route(env)["ticket_id"])
    assert t.directory == str(env.code)
    env.ex.run_once(100.0)
    assert env.tmux.of("new")[0][2] == str(env.code)   # 直接在仓库里启动


def test_coding_ticket_starts_locating_in_its_own_empty_dir(env):
    tid = route(env)["ticket_id"]
    env.ex.run_once(100.0)
    [new] = env.tmux.of("new")
    assert new[2] == str(env.tmp / "state" / "work" / tid)
    prompt = (env.tmp / "state" / "run" / tid / "prompt.md").read_text()
    assert "定位阶段" in prompt and "pb workspace" in prompt


def test_workspace_relaunches_cli_in_repo_with_handoff(env):
    tid = route(env)["ticket_id"]
    env.ex.run_once(100.0)
    code, data = env.pb.handle("workspace", token(env, tid), {"directory": str(env.code), "note": "怀疑 JWT 过期，先看 auth.py"})
    assert code == 200 and data["status"] == "ready" and data["path"] == str(env.code)
    t = load(env, tid)
    assert t.directory == str(env.code) and t.handoff == "怀疑 JWT 过期，先看 auth.py"
    with env.store.tx() as tx:   # 第一阶段报告后结束本回合
        env.tickets.assignment_update(tx, tid, turn_ended_at=105.0)
    env.ex.run_once(110.0)
    news = env.tmux.of("new")
    assert len(news) == 2 and news[-1][2] == str(env.code)          # 以仓库为启动目录：CLI 自动加载 AGENTS.md
    assert ("kill", news[0][1]) in env.tmux.calls
    task = (env.tmp / "state" / "run" / tid / "task.md").read_text()
    assert "帮忙看下压测报错" in task and "怀疑 JWT 过期，先看 auth.py" in task
    assert len(load(env, tid).assignments) == 2


def test_relaunch_waits_for_locating_turn_to_end(env):
    tid = route(env)["ticket_id"]
    env.ex.run_once(100.0)
    env.pb.handle("workspace", token(env, tid), {"directory": str(env.code), "note": "n"})
    env.ex.run_once(110.0)                       # 第一阶段还在回合中：不打断
    assert len(env.tmux.of("new")) == 1
    env.ex.run_once(100.0 + 601)                 # 超过 10 分钟仍没结束：照样切换
    assert len(env.tmux.of("new")) == 2


def test_workspace_rejects_doc_dir_for_coding_and_unknown_dirs(env):
    tid = route(env)["ticket_id"]
    env.ex.run_once(100.0)
    assert env.pb.handle("workspace", token(env, tid), {"directory": str(env.docs)})[0] == 400
    assert env.pb.handle("workspace", token(env, tid), {"directory": "/etc"})[0] == 400
    assert env.pb.handle("workspace", token(env, tid), {"gitee": "team/unknown"})[0] == 400
    assert load(env, tid).directory is None


def test_workspace_gitee_clones_then_relaunches(env):
    tid = route(env)["ticket_id"]
    env.ex.run_once(100.0)
    code, data = env.pb.handle("workspace", token(env, tid), {"gitee": "team/clone-me", "note": "n"})
    assert code == 200 and data == {"status": "pending", "reason": "cloning"}
    t = load(env, tid)
    assert t.waiting == "cloning" and t.gitee_repo == "team/clone-me"
    with env.store.tx() as tx:
        assert tx.get("effect", "clone:" + tid) is not None


def test_workspace_ask_goes_to_owner(env):
    tid = route(env)["ticket_id"]
    env.ex.run_once(100.0)
    code, data = env.pb.handle("workspace", token(env, tid), {"ask": "是 agent 还是 portal？", "candidates": ["team/agent"]})
    assert code == 200 and data == {"status": "pending", "reason": "asked"}
    t = load(env, tid)
    assert t.waiting == "choose_repo" and t.attention.question == "是 agent 还是 portal？"
    with env.store.tx() as tx:
        assert any(r["channel"].startswith("user:") for r in tx.select("outbox"))
        env.tickets.resolve_repo(tx, tid, {"directory": str(env.code)}, 120.0)
    assert load(env, tid).directory == str(env.code)
    with env.store.tx() as tx:
        e = tx.get("effect", "launch:" + tid)
    assert e["payload"].get("relocate") is True


def test_repos_moved_from_router_to_worker(env):
    tid = route(env)["ticket_id"]
    env.ex.run_once(100.0)
    code, data = env.pb.handle("repos", token(env, tid), {"keyword": "agent"})
    assert code == 200 and data["repos"][0]["path"] == "team/agent"


def test_group_result_too_long_is_sent_back(env):
    """群里的最终结果超过上限退回让 worker 精简（T-0014 写了三千多字）；进度汇报和私聊不受限。"""
    tid = route(env, worker="qa")["ticket_id"]
    env.ex.run_once(100.0)
    tok = token(env, tid)
    code, data = env.pb.handle("report", tok, {"state": "ready", "summary": "字" * 801})
    assert code == 400 and "最多 800 字" in data["error"] and "结论" in data["error"]
    assert env.pb.handle("report", tok, {"state": "progress", "summary": "字" * 801})[0] == 200
    assert env.pb.handle("report", tok, {"state": "ready", "summary": "**结论**：是登录会话过期。"})[0] == 200


def test_dm_result_has_looser_limit(env):
    t = Trigger(key("feishu", "om_dm"), "feishu", "om_dm", ("oc_p:om_dm",), "ou_w", ActorKind.person, Addressed.direct,
                "oc_p", "p2p", 1.0, "帮忙看下", {})
    env.intake.receive(t, now=1.0)
    [b] = [b for b in env.evals.start_ready(2.0) if b.thread == "oc_p:om_dm"]
    [r] = env.evals.decide(b.eval_id, [{"trigger_id": t.id, "kind": "accept", "worker": "qa", "title": "看看",
                                         "ack": "收到", "category": "其他"}], 3.0)
    env.ex.run_once(100.0)
    tok = token(env, r["ticket_id"])
    assert env.pb.handle("report", tok, {"state": "ready", "summary": "字" * 1501})[0] == 400  # 私聊也有上限
    assert env.pb.handle("report", tok, {"state": "ready", "summary": "字" * 900})[0] == 200
