import subprocess
from pathlib import Path

import pytest

from person_bot.executor.shadow import Shadow, check_directory


def files(tmp: Path) -> Path:
    d = tmp / "proj"
    (d / "src").mkdir(parents=True)
    (d / "src" / "a.py").write_text("print(1)\n")
    (d / "node_modules" / "x").mkdir(parents=True)
    (d / "node_modules" / "x" / "big.js").write_text("x" * 100)
    (d / "big.bin").write_bytes(b"0" * 64)
    nested = d / "inner"
    nested.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=nested, check=True)
    (nested / "secret.txt").write_text("inner repo file")
    return d


def tracked(shadow: Shadow, base: Path) -> str:
    return shadow.git(base, "ls-files").stdout


def test_snapshot_tracks_files_but_skips_excluded_big_and_nested(tmp_path):
    d = files(tmp_path)
    s = Shadow(tmp_path / "state" / "shadow", max_bytes=32)
    c1 = s.snapshot(d, "工单 T-0001 开始前")
    out = tracked(s, d)
    assert "src/a.py" in out and "node_modules" not in out and "big.bin" not in out and "secret.txt" not in out
    assert not (d / ".git").exists()                       # 不往用户目录里放 .git
    (d / "src" / "a.py").write_text("print(2)\n")
    c2 = s.snapshot(d, "工单 T-0001 结束后")
    assert c1 != c2 and "a.py" in s.git(d, "diff", "--stat", c1, c2).stdout


def test_git_dirs_are_left_alone(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    s = Shadow(tmp_path / "shadow")
    assert s.needed(d) is False and s.snapshot(d, "x") is None


def test_check_directory(tmp_path):
    assert check_directory(str(tmp_path / "missing"))["ok"] is False
    d = files(tmp_path)
    r = check_directory(str(d))
    assert r["ok"] and r["git"] is False and r["nested_git_repos"] == 1 and r["files"] >= 2 and "size_mb" in r
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    assert check_directory(str(d))["git"] is True


def test_shadow_dir_inside_worktree_is_relocated(tmp_path):
    """实测：影子仓库的 git 数据放在被记录目录里面时，git add 什么都不收（ai-pro/person-bot/state 的情况）。"""
    d = files(tmp_path)
    s = Shadow(d / "tool" / "state" / "shadow", max_bytes=32, fallback=tmp_path / "fallback")
    s.snapshot(d, "快照")
    assert "src/a.py" in tracked(s, d)
    assert str(s.git_dir(d)).startswith(str(tmp_path / "fallback"))


def test_snapshot_from_cwd_inside_worktree(tmp_path, monkeypatch):
    """实测根因：进程工作目录在被记录目录的子目录里（person-bot 在 ai-pro 里）时，git add -A 只看那个子目录。"""
    d = files(tmp_path)
    (d / "tool").mkdir()
    monkeypatch.chdir(d / "tool")
    s = Shadow(tmp_path / "shadow", max_bytes=32)
    s.snapshot(d, "快照")
    assert "src/a.py" in tracked(s, d)
