import subprocess
from pathlib import Path

from person_bot.executor.tmux import Tmux


class Run:
    def __init__(self, out="", code=0):
        self.calls, self.out, self.code = [], out, code

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw.get("input")))
        return subprocess.CompletedProcess(argv, self.code, stdout=self.out, stderr="")


def test_has_uses_exact_match():
    r = Run()
    assert Tmux(r).has("pb-T-0001") is True
    assert r.calls[0][0] == ["tmux", "has-session", "-t", "=pb-T-0001"]


def test_has_false_on_nonzero():
    assert Tmux(Run(code=1)).has("x") is False


def test_new_session_argv():
    r = Run()
    Tmux(r).new("pb-T-0001", Path("/w"), ["claude", "--x", "hi there"], {"PB_ROLE": "worker", "PB_PORT": "8787"})
    assert r.calls[0][0] == ["tmux", "new-session", "-d", "-s", "pb-T-0001", "-c", "/w", "-x", "200", "-y", "50",
                             "-e", "PB_ROLE=worker", "-e", "PB_PORT=8787", "--", "claude", "--x", "hi there"]


def test_paste_loads_buffer_from_stdin_then_enter():
    r = Run()
    Tmux(r).paste("s", "[input:1] 你好")
    assert r.calls[0] == (["tmux", "load-buffer", "-b", "pb-s", "-"], "[input:1] 你好")
    assert r.calls[1][0] == ["tmux", "paste-buffer", "-p", "-d", "-b", "pb-s", "-t", "=s:"]
    assert r.calls[2][0] == ["tmux", "send-keys", "-t", "=s:", "Enter"]


def test_attached_reads_list_clients():
    assert Tmux(Run(out="/dev/ttys003: pb-T-1\n")).attached("pb-T-1") is True
    assert Tmux(Run(out="")).attached("pb-T-1") is False


def test_kill_ignores_missing():
    Tmux(Run(code=1)).kill("gone")


def test_capture_and_keys():
    r = Run(out="screen")
    t = Tmux(r)
    assert t.capture("s", 80) == "screen"
    assert r.calls[0][0] == ["tmux", "capture-pane", "-p", "-t", "=s:", "-S", "-80"]
    t.keys("s", "Down", "Enter")
    assert r.calls[1][0] == ["tmux", "send-keys", "-t", "=s:", "Down", "Enter"]


def test_real_tmux_pane_target_works():
    """真实 tmux：窗格类命令必须用 =名称: 才能精确命中（实测：=名称 不带冒号会找不到窗格）。"""
    import shutil
    import uuid

    import pytest
    if not shutil.which("tmux"):
        pytest.skip("没有 tmux")
    name = f"pbtest-{uuid.uuid4().hex[:6]}"
    t = Tmux()
    t.new(name, Path("/tmp"), ["sh", "-c", "echo READY-MARK; sleep 30"], {})
    try:
        import time
        for _ in range(20):
            if "READY-MARK" in t.capture(name):
                break
            time.sleep(0.1)
        assert "READY-MARK" in t.capture(name)
        pid = t._tmux("display-message", "-p", "-t", f"={name}:", "#{pane_pid}").stdout.strip()
        old = name
        t.rename(old, old + "-renamed")
        name = old + "-renamed"
        assert not t.has(old) and t.has(name)
        assert t._tmux("display-message", "-p", "-t", f"={name}:", "#{pane_pid}").stdout.strip() == pid
        assert "READY-MARK" in t.capture(name)
    finally:
        t.kill(name)


def test_real_tmux_bell_hook_is_set():
    import shutil
    import uuid

    import pytest
    if not shutil.which("tmux"):
        pytest.skip("没有 tmux")
    name = f"pbtest-{uuid.uuid4().hex[:6]}"
    t = Tmux()
    t.new(name, Path("/tmp"), ["sh", "-c", "sleep 30"], {})
    try:
        t.hook_bell(name, "echo hi")
        hooks = subprocess.run(["tmux", "show-hooks", "-t", f"={name}:"], capture_output=True, text=True).stdout
        opts = subprocess.run(["tmux", "show-options", "-w", "-t", f"={name}:"], capture_output=True, text=True).stdout
        assert "alert-bell" in hooks and "echo hi" in hooks and "monitor-bell on" in opts
    finally:
        t.kill(name)


def test_rename_uses_exact_target_and_reports_failure():
    import pytest
    r = Run()
    Tmux(r).rename('pb-router', 'pb-router-claude')
    assert r.calls[0][0] == ['tmux', 'rename-session', '-t', '=pb-router', 'pb-router-claude']
    with pytest.raises(RuntimeError, match='rename-session'):
        Tmux(Run(code=1)).rename('old', 'new')
