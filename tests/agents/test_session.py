import os
from pathlib import Path

from person_bot.agents import adapter_for
from person_bot.agents.session import Launched, TmuxAgent
from tests.executor.test_runner import FakeTmux

PB = Path("/p/bin/pb")


def _launch(cli, screen="", tmp=Path("/w")):
    tmux = FakeTmux()
    tmux.screen = screen
    r = TmuxAgent(tmux, sleep=lambda s: None).launch(adapter_for(cli), "pb-x", tmp, ["x"], {}, PB)
    return tmux, r


def test_launch_answers_trust_for_claude():
    tmux, r = _launch("claude", "Do you trust this folder?")
    assert r == Launched(trusted=True, login_failed=False)
    assert tmux.of("keys") == [("keys", "pb-x", ("Down",)), ("keys", "pb-x", ("Enter",))]
    tmux, r = _launch("codex", "Do you trust this folder?")  # 只有 claude 答框
    assert r == Launched(trusted=False, login_failed=False) and not tmux.of("keys")


def test_launch_kills_existing_session():
    tmux = FakeTmux()
    tmux.sessions.add("pb-x")
    TmuxAgent(tmux, sleep=lambda s: None).launch(adapter_for("codex"), "pb-x", Path("/w"), ["x"], {}, PB)
    assert [c[0] for c in tmux.calls] == ["kill", "new"]


def test_launch_sets_bell_hook_for_dsh():
    tmux, _ = _launch("dsh")
    assert tmux.of("bell") == [("bell", "pb-x", f"{PB} hook dst-bell </dev/null")]
    tmux, _ = _launch("claude")
    assert not tmux.of("bell")


def test_launch_reports_login_failed():
    _, r = _launch("claude", "Not logged in · Please run /login")
    assert r == Launched(trusted=False, login_failed=True)


def test_codex_received_before_first_callback(tmp_path):
    started = 1_000_000.0
    new, old = tmp_path / "2026" / "rollout-a.jsonl", tmp_path / "rollout-b.jsonl"
    new.parent.mkdir()
    new.write_text('{"text": "[input:i1] 你好"}')
    old.write_text('{"text": "[input:i2] 旧"}')
    os.utime(new, (started + 1, started + 1))
    os.utime(old, (started - 10, started - 10))
    ad = adapter_for("codex", codex_sessions=tmp_path)
    got = ad.received(["i1", "i2"], "input", screen=lambda: "", transcript=None, started_at=started, session_id=None)
    assert got == {"i1"}


def test_codex_received_by_session_id(tmp_path):
    (tmp_path / "rollout-x-sid1.jsonl").write_text("[msg:m1]")
    os.utime(tmp_path / "rollout-x-sid1.jsonl", (1.0, 1.0))  # 有 id 时不看 mtime
    ad = adapter_for("codex", codex_sessions=tmp_path)
    assert ad.received(["m1"], "msg", screen=lambda: "", transcript=None, started_at=1e9, session_id="sid1") == {"m1"}


def test_claude_received_reads_transcript(tmp_path):
    tr = tmp_path / "t.jsonl"
    tr.write_text("[msg:m1] 候选")
    ad = adapter_for("claude")
    kw = dict(screen=lambda: "[msg:m2]", started_at=0.0, session_id=None)
    assert ad.received(["m1", "m2"], "msg", transcript=str(tr), **kw) == {"m1"}
    assert ad.received(["m1"], "msg", transcript=None, **kw) == set()
    assert ad.received(["m1"], "msg", transcript=str(tmp_path / "missing"), **kw) == set()


def test_dsh_received_needs_prompt_mark():
    ad = adapter_for("dsh")
    kw = dict(transcript=None, started_at=0.0, session_id=None)
    assert ad.received(["i1"], "input", screen=lambda: "[input:i1] 排队中", **kw) == set()
    assert ad.received(["i1"], "input", screen=lambda: "❯ [input:i1] 你好", **kw) == {"i1"}


def test_dsh_router_receipt_uses_message_marker():
    ad = adapter_for('dsh')
    got = ad.received(['r1'], 'msg', screen=lambda: '❯ [msg:r1] 候选', transcript=None, started_at=0, session_id=None)
    assert got == {'r1'}
