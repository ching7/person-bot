import dataclasses
import subprocess
from pathlib import Path

import pytest

from person_bot.config import Config, Directory
from person_bot.executor.workdir import PrepareFailed, prepare_dir
from person_bot.model import (Assignment, AssignmentState, Mandate, Strength, Ticket, TicketState, WorkerKind)


def git_repo(path: Path) -> Path:
    path.mkdir()
    for argv in (["git", "init", "-q"], ["git", "commit", "-q", "--allow-empty", "-m", "init"]):
        subprocess.run(argv, cwd=path, check=True, env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                                                        "PATH": "/usr/bin:/bin:/opt/homebrew/bin"})
    return path


def ticket(worker="coding", directory=None, name="fix-csv", id="tk1", running=False):
    m = Mandate(1, "ou_me", Strength.explicit, None, WorkerKind(worker), directory, "tr")
    a = (Assignment("a", AssignmentState.running, 0.0, None, False),) if running else ()
    return Ticket(id, 1, "t", WorkerKind(worker), "claude", directory, name, m, TicketState.open, 0.0, None, None,
                  False, (), (), (), a, (), None, (), None, "")


def cfg(*dirs: Directory) -> Config:
    return Config(directories=dirs)


def test_worktree_created_and_reused(tmp_path):
    repo = git_repo(tmp_path / "repo")
    c = cfg(Directory(str(repo), "code", "d", True))
    p = prepare_dir(ticket(directory=str(repo)), c, tmp_path / "work")
    assert p == tmp_path / "work" / "fix-csv-tk1" and (p / ".git").exists()
    out = subprocess.run(["git", "-C", str(p), "branch", "--show-current"], capture_output=True, text=True).stdout
    assert out.strip() == "pb/fix-csv-tk1"
    assert prepare_dir(ticket(directory=str(repo)), c, tmp_path / "work") == p


def test_existing_branch_reused(tmp_path):
    repo = git_repo(tmp_path / "repo")
    subprocess.run(["git", "-C", str(repo), "branch", "pb/fix-csv-tk1"], check=True)
    c = cfg(Directory(str(repo), "code", "d", True))
    assert prepare_dir(ticket(directory=str(repo)), c, tmp_path / "work").exists()


def test_non_git_dir_used_directly(tmp_path):
    d = tmp_path / "notes"
    d.mkdir()
    c = cfg(Directory(str(d), "doc", "d", True))
    assert prepare_dir(ticket(directory=str(d)), c, tmp_path / "work") == d


def test_qa_and_summary_paths(tmp_path):
    d = tmp_path / "docs"
    d.mkdir()
    c = cfg(Directory(str(d), "doc", "d", False))
    assert prepare_dir(ticket("qa", str(d)), c, tmp_path / "work") == d
    assert prepare_dir(ticket("qa", None, id="q2"), c, tmp_path / "work") == tmp_path / "work" / "q2"
    assert prepare_dir(ticket("summary", None, id="s1"), c, tmp_path / "work").is_dir()


def test_missing_directory_raises(tmp_path):
    c = cfg(Directory(str(tmp_path / "gone"), "code", "d", True))
    with pytest.raises(PrepareFailed):
        prepare_dir(ticket(directory=str(tmp_path / "gone")), c, tmp_path / "work")


def test_unknown_directory_raises(tmp_path):
    with pytest.raises(PrepareFailed):
        prepare_dir(ticket(directory="/not/configured"), cfg(), tmp_path / "work")


def test_existing_non_worktree_path_rejected(tmp_path):
    repo = git_repo(tmp_path / "repo")
    (tmp_path / "work" / "fix-csv-tk1").mkdir(parents=True)
    c = cfg(Directory(str(repo), "code", "d", True))
    with pytest.raises(PrepareFailed):
        prepare_dir(ticket(directory=str(repo)), c, tmp_path / "work")


# ---- 克隆下来的仓库（第 7 份 Task 3）----
def with_origin(path: Path, url: str) -> Path:
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", url], check=True)
    return path


def test_prepare_dir_accepts_cloned_repo(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    repo = with_origin(git_repo(root / "x"), "https://gitee.example.com/ns/x.git")
    t = dataclasses.replace(ticket(directory=str(repo)), gitee_repo="ns/x")
    assert prepare_dir(t, Config(repos_root=str(root)), tmp_path / "work") == repo   # 原地工作，不开 worktree
    assert not (tmp_path / "work" / "fix-csv-tk1").exists()


def test_prepare_dir_rejects_unrelated_dir_under_root(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    other = with_origin(git_repo(root / "y"), "https://gitee.example.com/ns/y.git")
    outside = with_origin(git_repo(tmp_path / "x"), "https://gitee.example.com/ns/x.git")
    c = Config(repos_root=str(root))
    for d in (other, outside):
        with pytest.raises(PrepareFailed):
            prepare_dir(dataclasses.replace(ticket(directory=str(d)), gitee_repo="ns/x"), c, tmp_path / "work")
    with pytest.raises(PrepareFailed):   # 没有 gitee_repo 的工单照旧只认允许目录
        prepare_dir(ticket(directory=str(other)), c, tmp_path / "work")
