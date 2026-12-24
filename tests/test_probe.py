import json
import re
import subprocess
from types import SimpleNamespace

import pytest

from person_bot.probe import PROBES, probe, probe_all


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch, tmp_path):
    monkeypatch.setattr("person_bot.probe.POLL_S", 0.01)
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "dsh-home"))   # 测试不碰真实的 ~/.dsh


def answer(text: str) -> str:
    a, b = map(int, re.search(r"(\d+)\+(\d+)", text).groups())
    return str(a + b)


def fake(outputs: dict, work=None):
    """outputs: {子命令参数: (退出码, 输出) | 'timeout'}；work：回合探测的 (退出码, 输出, 错误)，默认如实回答"""
    def run(argv, **kw):
        assert kw["stdin"] == subprocess.DEVNULL and "HTTPS_PROXY" not in kw["env"]
        prompt = next((a for a in argv if "连通性探测" in a), None)
        if prompt:
            assert kw["cwd"].name.startswith("pb-probe-")   # 在临时空目录里跑
            rc, out, err = work or (0, f"{answer(prompt)}\n", "")
            return SimpleNamespace(returncode=rc, stdout=out, stderr=err)
        k = " ".join(argv[1:])
        v = outputs.get(k, (0, ""))
        if v == "timeout":
            raise subprocess.TimeoutExpired(argv, 10)
        return SimpleNamespace(returncode=v[0], stdout=v[1], stderr="")
    return run


class FakeTmux:
    """screen(argv) 返回画面；alive=False 模拟进程已退出。"""
    def __init__(self, screen=lambda argv: f"❯ 题目\n{answer(argv[-1])}", alive=True, existing=()):
        self.screen, self.alive, self.argv, self.killed = screen, alive, None, []
        self.existing = set(existing)

    def sessions(self):
        return set(self.existing)

    def new(self, name, cwd, argv, env):
        self.name, self.argv = name, argv

    def capture(self, name, lines=60):
        return self.screen(self.argv)

    def pane_alive(self, name):
        return self.alive

    def kill(self, name):
        self.killed.append(name)


def test_probe_ok(tmp_path):
    b = tmp_path / "claude"
    b.write_text("")
    spec = {**PROBES["claude"], "bin": str(b)}
    r = probe("claude", run=fake({"--version": (0, "2.1.318 (Claude Code)\n"),
                                  "auth status": (0, json.dumps({"loggedIn": True, "authMethod": "claude.ai"}))}),
              spec=spec)
    assert r["status"] == "ok" and r["version"] == "2.1.318 (Claude Code)" and "已登录" in r["identity"]
    assert r["work"].startswith("回合正常")


def test_work_failure_is_broken(tmp_path):
    b = tmp_path / "codex"
    b.write_text("")
    r = probe("codex", run=fake({"--version": (0, "codex-cli 0.167.0")}, work=(1, "", "warn\n401 Unauthorized")),
              spec={**PROBES["codex"], "bin": str(b)})
    assert r["status"] == "broken" and r["detail"] == r["work"] == "退出码 1：401 Unauthorized"


def test_work_wrong_answer_is_broken(tmp_path):
    b = tmp_path / "claude"
    b.write_text("")
    r = probe("claude", run=fake({"auth status": (0, json.dumps({"loggedIn": True}))}, work=(0, "好的\n", "x\n38,008")),
              spec={**PROBES["claude"], "bin": str(b)})
    assert r["status"] == "broken" and r["detail"].startswith("回答不对") and r["detail"].endswith("：好的")


def test_work_accepts_thousands_separator(tmp_path):
    b = tmp_path / "codex"
    b.write_text("")

    def run(argv, **kw):
        prompt = next((a for a in argv if "连通性探测" in a), None)
        out = f"{int(answer(prompt)):,}\n" if prompt else ""
        return SimpleNamespace(returncode=0, stdout=out, stderr="")
    r = probe("codex", run=run, spec={**PROBES["codex"], "bin": str(b)})
    assert r["status"] == "ok"


def test_work_result_overrides_identity(tmp_path):
    """codex 走自配模型通道时 login status 说未登录，但回合能跑：以回合为准。"""
    b = tmp_path / "codex"
    b.write_text("")
    r = probe("codex", run=fake({"login status": (1, "Not logged in")}), spec={**PROBES["codex"], "bin": str(b)})
    assert r["status"] == "ok" and r["identity"] == "Not logged in" and r["work"].startswith("回合正常")
    r = probe("codex", run=fake({"login status": (1, "Not logged in")}, work=(1, "", "401")),
              spec={**PROBES["codex"], "bin": str(b)})
    assert r["status"] == "broken" and r["detail"] == "退出码 1：401"


def test_dsh_tui_ok(tmp_path):
    b = tmp_path / "dst"
    b.write_text("")
    tmux = FakeTmux()
    r = probe("dsh", run=fake({"--version": (0, "dsh-tui 0.20.1")}), spec={**PROBES["dsh"], "bin": str(b)}, tmux=tmux)
    assert r["status"] == "ok" and r["work"].startswith("回合正常")
    # 同 worker：经 --patch 叠加配置、显式工作区、-- 后是提示词；会话不用 pb- 前缀，结束后关掉
    assert tmux.argv[0] == str(b) and tmux.argv[1] == "--patch" and tmux.argv[4] == "--"
    assert not tmux.name.startswith("pb-") and tmux.killed == [tmux.name]


def test_dsh_tui_incompatible_plugin(tmp_path, monkeypatch):
    """2026-11-26：DSH 引擎升级后 dsh-TUI 插件被跳过，--version 照常，回合跑不起来。"""
    monkeypatch.setattr("person_bot.probe.WORK_TIMEOUT_S", 0.05)
    b = tmp_path / "dst"
    b.write_text("")
    screen = ('dsh: skipping profile bundle "@deepseek-harness-tui/dsh-tui": Error: Plugin '
              '@deepseek-harness-tui/dsh-tui@0.20.1 is incompatible with dsh 0.2.2-rc.5\n'
              'dsh: warning: 1 entry did not activate\n')
    tmux = FakeTmux(screen=lambda argv: screen)
    r = probe("dsh", run=fake({"--version": (0, "dsh-tui 0.20.1")}), spec={**PROBES["dsh"], "bin": str(b)}, tmux=tmux)
    assert r["status"] == "broken" and "is incompatible with dsh 0.2.2-rc.5" in r["detail"]
    assert tmux.killed == [tmux.name]


def test_dsh_tui_exited(tmp_path):
    b = tmp_path / "dst"
    b.write_text("")
    tmux = FakeTmux(screen=lambda argv: "Error: no profile\n", alive=False)
    r = probe("dsh", run=fake({}), spec={**PROBES["dsh"], "bin": str(b)}, tmux=tmux)
    assert r["status"] == "broken" and r["detail"] == "进程已退出：Error: no profile"


def test_gcode_identity_matches_example_host(tmp_path):
    b = tmp_path / "gcode"
    b.write_text("")
    spec = {**PROBES["gcode"], "bin": str(b)}
    r = probe("gcode", run=fake({"auth status": (0, "Logged in to gitee.example.com")}), spec=spec)
    assert r["status"] == "ok" and r["identity"] == "已登录 gitee.example.com"


def test_probe_identity_warn(tmp_path):
    b = tmp_path / "gcode"
    b.write_text("")
    r = probe("gcode", run=fake({"auth status": (1, "未登录")}), spec={**PROBES["gcode"], "bin": str(b)})
    assert r["status"] == "warn" and r["identity"] == "未登录"


def test_identity_timeout_is_warn_not_failing(tmp_path):
    """身份检查连不上对端（不在公司网络）：版本已经查到，只算身份异常，不触发自动修复。"""
    b = tmp_path / "gcode"
    b.write_text("")
    r = probe("gcode", run=fake({"version": (0, "0.7.2"), "auth status": "timeout"}), spec={**PROBES["gcode"], "bin": str(b)})
    assert r["status"] == "warn" and r["version"] == "0.7.2" and "无响应" in r["identity"]


def test_lark_cli_checks_owner_identity(tmp_path):
    b = tmp_path / "lark-cli"
    b.write_text("")
    k, spec = "api GET /open-apis/authen/v1/user_info", {**PROBES["lark-cli"], "bin": str(b)}
    r = probe("lark-cli", run=fake({k: (0, json.dumps({"code": 0, "data": {"name": "林晓"}}))}), spec=spec)
    assert r["status"] == "ok" and r["identity"] == "本人：林晓"
    r = probe("lark-cli", run=fake({k: (1, json.dumps({"code": 99991668, "msg": "token expired"}))}), spec=spec)
    assert r["status"] == "warn" and r["identity"] == "token expired"


def test_probe_can_run_a_script_with_an_interpreter(tmp_path):
    """pre：由解释器执行的脚本排在所有参数前面；脚本不在算未安装。"""
    def parse(out):
        try:
            return True, json.loads(out)["account"]
        except json.JSONDecodeError:
            return False, out.strip()[:80]
    node, script = tmp_path / "node", tmp_path / "tool.mjs"
    node.write_text("")
    spec = {"use": "示例", "bin": str(node), "pre": [str(script)], "version": None, "identity": ["whoami"], "parse": parse}
    assert probe("tool", spec=spec)["status"] == "missing"
    script.write_text("")
    r = probe("tool", run=fake({f"{script} whoami": (0, json.dumps({"account": "linxiao"}))}), spec=spec)
    assert r["status"] == "ok" and r["identity"] == "linxiao" and r["path"] == str(script)
    r = probe("tool", run=fake({f"{script} whoami": (2, "会话失效")}), spec=spec)
    assert r["status"] == "warn" and r["identity"] == "会话失效"


def test_probe_missing_binary():
    r = probe("git", spec={**PROBES["git"], "bin": "/nope/git"})
    assert r["status"] == "missing"


def test_probe_timeout(tmp_path):
    b = tmp_path / "tmux"
    b.write_text("")
    r = probe("tmux", run=fake({"-V": "timeout"}), spec={**PROBES["tmux"], "bin": str(b)})
    assert r["status"] == "timeout"


def test_tmux_counts_pb_sessions(tmp_path):
    b = tmp_path / "tmux"
    b.write_text("")
    r = probe("tmux", run=fake({"-V": (0, "tmux 3.6a"), "ls": (0, "x: 1\npb-T-0001: 1\npb-router: 1\n")}),
              spec={**PROBES["tmux"], "bin": str(b)})
    assert r["identity"] == "pb 会话 2 个"


def test_probe_all_writes_kv_and_single_merges(store):
    rows = probe_all(store, 5.0, run=fake({}), tmux=FakeTmux())
    assert {r["name"] for r in rows} == set(PROBES) and len(PROBES) == 11
    probe_all(store, 9.0, only="git", run=fake({}))
    with store.tx() as tx:
        kv = tx.kv_get("cli-probe")
    assert len(kv) == 11 and next(r for r in kv if r["name"] == "git")["at"] == 9.0


def test_dsh_reaps_leftover_probe_sessions(tmp_path):
    """进程被看门狗 os._exit 时 finally 不执行，上一轮的探测会话留着：下次探测先清掉，别人的会话不动。"""
    b = tmp_path / "dst"
    b.write_text("")
    tmux = FakeTmux(existing={"pbprobe-dsh-old1", "pbprobe-dsh-old2", "pb-worker-codex-T-0019", "clauden-x"})
    probe("dsh", run=fake({}), spec={**PROBES["dsh"], "bin": str(b)}, tmux=tmux)
    assert set(tmux.killed) == {"pbprobe-dsh-old1", "pbprobe-dsh-old2", tmux.name}


def test_dsh_reap_spares_sessions_in_use(tmp_path, monkeypatch):
    """同一进程里另一个探测正在用的会话（手动探测撞上定时探测）不清。"""
    b = tmp_path / "dst"
    b.write_text("")
    monkeypatch.setattr("person_bot.probe._live", {"pbprobe-dsh-busy"})
    tmux = FakeTmux(existing={"pbprobe-dsh-busy", "pbprobe-dsh-old"})
    probe("dsh", run=fake({}), spec={**PROBES["dsh"], "bin": str(b)}, tmux=tmux)
    assert set(tmux.killed) == {"pbprobe-dsh-old", tmux.name}


# ---- 便宜模型、临时对话、耗时与自动选 CLI ----

def test_work_uses_cheap_model_and_temporary_session(tmp_path):
    seen = {}

    def run(argv, **kw):
        prompt = next((a for a in argv if "连通性探测" in a), None)
        if prompt:
            seen[argv[0].rsplit("/", 1)[-1]] = argv
            return SimpleNamespace(returncode=0, stdout=answer(prompt), stderr="")
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")
    for name, model in (("claude", "haiku"), ("codex", "mini")):
        b = tmp_path / name
        b.write_text("")
        r = probe(name, run=run, spec={**PROBES[name], "bin": str(b), "identity": None}, model=model)
        assert r["status"] == "ok" and r["probe_model"] == model and r["latency_s"] is not None
    assert "--no-session-persistence" in seen["claude"] and seen["claude"][-2:] == ["--model", "haiku"]
    assert "--ephemeral" in seen["codex"] and "连通性探测" in seen["codex"][-1]   # 提示词仍是最后一个参数
    assert seen["codex"][-3:-1] == ["-m", "mini"]


def test_dsh_probe_keeps_session_in_temp_dir(tmp_path):
    b = tmp_path / "dst"
    b.write_text("")
    tmux = FakeTmux()
    envs = []
    tmux.new = lambda name, cwd, argv, env: (envs.append(env), setattr(tmux, "argv", argv))
    r = probe("dsh", run=fake({}), spec={**PROBES["dsh"], "bin": str(b)}, tmux=tmux, model="x")
    assert r["status"] == "ok" and r["probe_model"] == ""           # dsh 不能指定模型
    assert "pb-probe-" in envs[0]["DSH_TUI_SESSION_ROOT"]


def test_fastest_picks_quickest_healthy_recent_cli():
    from person_bot.probe import FRESH_S, fastest
    rows = [{"name": "claude", "status": "ok", "latency_s": 9.0, "at": 100.0},
            {"name": "codex", "status": "ok", "latency_s": 4.0, "at": 100.0},
            {"name": "dsh", "status": "broken", "latency_s": None, "at": 100.0},
            {"name": "git", "status": "ok", "latency_s": None, "at": 100.0}]
    clis = ("claude", "codex", "dsh")
    assert fastest(rows, clis, 200.0) == "codex"
    assert fastest(rows, ("claude", "dsh"), 200.0) == "claude"
    assert fastest(rows, clis, 100.0 + FRESH_S + 1) is None      # 结果太旧不信
    assert fastest(rows, clis, 100.0 + 30 * 86400, None) == "codex"   # 定时探测关着：以最近一次手动探测为准
    assert fastest(None, clis, 200.0) is None


def test_scheduled_probe_is_off_by_default_and_runs_once_per_interval(store):
    from person_bot.config import Config, _validate
    from person_bot.probe import INTERVAL_S, probe_due
    ran = []

    def tick(config, now):
        def run():
            ran.append(now)
            with store.tx() as tx:
                tx.kv_set("cli-probe", [{"name": n, "status": "ok", "at": now} for n in PROBES])
        return probe_due(store, config, now, run)
    off, on = Config(), Config(probe_auto=True)
    assert off.probe_auto is False and tick(off, 1e6) is False and ran == []      # 默认关：启动时也不探测
    assert tick(on, 1e6) is True                                                  # 打开后没有结果：马上补一次
    assert tick(on, 1e6 + INTERVAL_S - 1) is False                                # 没到点（含重启后）：不重复
    assert tick(on, 1e6 + INTERVAL_S) is True and len(ran) == 2
    assert tick(off, 1e6 + 9 * INTERVAL_S) is False
    with pytest.raises(ValueError):
        _validate(Config(probe_auto="yes"))


def test_dsh_probe_reuses_one_workspace_and_sweeps_its_cache(tmp_path, monkeypatch):
    from person_bot.probe import _dsh_workspace, _sweep_dsh_cache
    monkeypatch.setattr("person_bot.probe.tempfile.gettempdir", lambda: str(tmp_path))
    wd = _dsh_workspace()
    assert wd == _dsh_workspace() and wd.is_dir()          # 每次都是同一个目录：工作区索引只有一条
    cache = tmp_path / "home" / "storages" / "session_projcache" / "sessions"
    cache.mkdir(parents=True)
    mine, other, broken = cache / "a.json", cache / "b.json", cache / "c.json"
    mine.write_text(json.dumps({"record": {"identity": {"cwd": str(wd)}}}))
    other.write_text(json.dumps({"record": {"identity": {"cwd": "/Users/x/project"}}}))
    broken.write_text("{")
    assert _sweep_dsh_cache(wd, home=tmp_path / "home") == 1
    assert not mine.exists() and other.exists() and broken.exists()


def test_codex_goes_through_wrapper_for_both_worker_and_probe(tmp_path, monkeypatch):
    """本机有专线包装脚本时，worker 的启动命令和探测都经它走（同一条线路），模型等参数仍插在 codex 参数的最前面。"""
    from person_bot.agents import adapter_for
    wrapper = tmp_path / "cxline"
    wrapper.write_text("")
    monkeypatch.setattr("person_bot.agents.codex.WRAPPER", wrapper)
    argv = adapter_for("codex", codex_sessions=tmp_path / "sessions").argv(
        session_id=None, prompt_file=tmp_path / "p.md", settings_file=tmp_path / "s.json", add_dirs=[], first_message="hi",
        pb=tmp_path / "pb", resume=False, model="m", effort="low")
    assert argv[:4] == [str(wrapper), "run", "-m", "m"] and argv[-1] == "hi"
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        prompt = next((a for a in argv if "连通性探测" in a), None)
        return SimpleNamespace(returncode=0, stdout=f"{answer(prompt)}\n" if prompt else "codex-cli 1.0", stderr="")
    r = probe("codex", run=run)
    assert r["status"] == "ok" and r["path"] == str(wrapper) and "经专线" in r["use"]
    assert all(a[:2] == [str(wrapper), "run"] for a in seen) and seen[0][2:] == ["--version"] and seen[-1][2] == "exec"


def test_codex_without_wrapper_is_broken_and_never_runs_direct(tmp_path, monkeypatch):
    """规定外网只走本机代理：专线脚本不在时探测直接判跑不通、不真跑回合；worker 的启动命令也不是直接调 codex。"""
    from person_bot.agents import adapter_for
    monkeypatch.setattr("person_bot.config.LOCAL_PROXY_ONLY", True)
    b = tmp_path / "codex"
    b.write_text("")
    monkeypatch.setitem(PROBES, "codex", {**PROBES["codex"], "bin": str(b)})
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return SimpleNamespace(returncode=0, stdout="codex-cli 1.0", stderr="")
    r = probe("codex", run=run)
    assert r["status"] == "broken" and "专线脚本不在" in r["detail"] and r["version"] == "codex-cli 1.0"
    assert not any("exec" in a for a in seen)
    argv = adapter_for("codex", codex_sessions=tmp_path / "sessions").argv(
        session_id=None, prompt_file=tmp_path / "p.md", settings_file=tmp_path / "s.json", add_dirs=[], first_message="hi",
        pb=tmp_path / "pb", resume=False)
    assert argv[0] == "/bin/sh" and "codex" not in argv[:1] and "专线脚本不在" in argv[3]
    assert subprocess.run(argv[:4], capture_output=True, text=True).returncode == 1


def test_claude_must_use_a_reachable_local_proxy(tmp_path):
    import socket
    from person_bot.probe import claude_line
    f = tmp_path / "settings.json"
    assert "读不到" in claude_line(f)
    f.write_text(json.dumps({"env": {}}))
    assert "没有配置代理" in claude_line(f)
    f.write_text(json.dumps({"env": {"HTTPS_PROXY": "http://10.1.2.3:8080"}}))
    assert "不是本机地址" in claude_line(f)
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
    port = srv.getsockname()[1]
    f.write_text(json.dumps({"env": {"HTTPS_PROXY": f"http://127.0.0.1:{port}"}}))
    assert claude_line(f) is None
    srv.close()
    assert f"端口 {port} 不通" in claude_line(f)


def test_line_problem_marks_broken_without_running_a_turn(tmp_path):
    b = tmp_path / "claude"
    b.write_text("")
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"loggedIn": True, "authMethod": "x"}) if "auth" in argv else "2.0", stderr="")
    r = probe("claude", run=run, spec={**PROBES["claude"], "bin": str(b), "line": lambda: "本机代理端口 1 不通"})
    assert r["status"] == "broken" and r["detail"] == "本机代理端口 1 不通" and not any("-p" in a for a in seen)


def test_claude_line_check_only_when_local_proxy_required(monkeypatch):
    from person_bot.probe import _spec, claude_line
    assert "line" not in _spec("claude")
    monkeypatch.setattr("person_bot.config.LOCAL_PROXY_ONLY", True)
    assert _spec("claude")["line"] is claude_line
