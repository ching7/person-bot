"""验收：新增一种 CLI 只需要一个适配器类 + 注册，不改任何生产代码。"""
from pathlib import Path
from types import SimpleNamespace

from person_bot import agents
from person_bot.agents.base import CliAdapter
from person_bot.config import ConfigStore
from person_bot.effects import Effects
from person_bot.executor.runner import Executor
from person_bot.outbox import Outbox
from person_bot.tickets import Tickets
from tests.executor.test_runner import PROMPTS, FakeTmux, follow_up, load, make_ticket


class Fake(CliAdapter):
    name = "fake"
    login_hint = "Please run fake login"

    def write_config(self, run_dir: Path, pb: Path, *, guard: bool) -> Path:
        p = run_dir / "fake.json"
        p.write_text("{}")
        return p

    def argv(self, *, session_id, prompt_file, settings_file, add_dirs, first_message, pb, resume, workdir=None,
             model="", effort="", restricted=False):
        return ["fake", first_message]

    def received(self, ids, prefix, *, screen, transcript, started_at, session_id):
        text = screen()
        return {i for i in ids if f"[{prefix}:{i}]" in text}


def test_fake_cli_runs_worker_end_to_end(store, tmp_path, monkeypatch):
    monkeypatch.setitem(agents._ADAPTERS, "fake", Fake)
    cs = ConfigStore(store)
    c = cs.current()
    docs = tmp_path / "docs"
    docs.mkdir()
    cs.save({"directories": [{"path": str(docs), "kind": "doc", "description": "文档", "default_cli": "fake",
                              "worktree": False}],
             "clis": [*c.clis, "fake"],
             "whitelist": [p.to_json() for p in c.whitelist] + [{"name": "王磊", "open_id": "ou_w"}],
             "slots_auto": 1, "slots_human": 1}, c.version, "测试", 0.0)
    fx = Effects(store)
    ob = Outbox(store, fx)
    tk = Tickets(store, cs, fx, ob)
    tmux = FakeTmux()
    clock = SimpleNamespace(now=100.0)
    ex = Executor(store, cs, tk, fx, tmux, state=tmp_path / "state", port=8787, pb=Path("/p/bin/pb"),
                  prompts=PROMPTS, clock=lambda: clock.now, sleep=lambda s: None, codex_sessions=tmp_path / "codex")
    env = SimpleNamespace(store=store, tickets=tk, docs=docs)
    t = make_ticket(env, cli="fake")

    ex.run_once(clock.now)
    [new] = tmux.of("new")
    assert new[3][0] == "fake" and len(new[3]) == 2

    iid = follow_up(env, t)
    clock.now = 110.0
    ex.run_once(clock.now)
    assert [c for c in tmux.of("paste") if c[2].startswith(f"[input:{iid}] ")]
    assert not [i for i in load(env, t.id).inputs if i.id == iid][0].read
    tmux.screen = f"  > [input:{iid}] 补充一下"
    ex.run_once(111.0)
    assert [i for i in load(env, t.id).inputs if i.id == iid][0].read
