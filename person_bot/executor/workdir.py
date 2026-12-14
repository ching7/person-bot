"""工作目录：编码工单在 git 仓库里开 worktree，其余情况用目录本身或 <work>/<工单>（spec §7.1）。"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Callable

from ..config import Config
from ..model import Ticket
from ..repos import norm_remote, under_root
from ..workers import profile


class PrepareFailed(RuntimeError):
    """工作目录准备失败；工单记 failed，不自动重试。"""


def _git(run: Callable, *args: str) -> subprocess.CompletedProcess:
    return run(["git", *args], capture_output=True, text=True)


def _cloned_repo(ticket: Ticket, config: Config, run: Callable) -> Path | None:
    """repos_root 下 origin 与工单 gitee_repo 一致的 git 仓库；不是就返回 None。"""
    if not ticket.gitee_repo or not ticket.directory or not under_root(ticket.directory, config):
        return None
    d = Path(ticket.directory).expanduser()
    if not d.is_dir():
        return None
    r = _git(run, "-C", str(d), "remote", "get-url", "origin")
    return d if r.returncode == 0 and norm_remote(r.stdout) == ticket.gitee_repo else None


def prepare_dir(ticket: Ticket, config: Config, work_root: Path,
                run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> Path:
    work_root.mkdir(parents=True, exist_ok=True)
    if ticket.directory is None:  # 定位阶段（编码）或不需要仓库（问答、群总结）：自己的空目录
        own = work_root / ticket.id
        own.mkdir(exist_ok=True)
        return own
    d = config.directory(ticket.directory or "")
    if d is None:
        cloned = _cloned_repo(ticket, config, run)
        if cloned is None:
            raise PrepareFailed(f"目录不在配置里：{ticket.directory}")
        return cloned  # 克隆下来的仓库：原地工作，不开 worktree
    base = Path(d.path).expanduser()
    if not base.is_dir():
        raise PrepareFailed(f"目录不存在：{base}")
    is_git = _git(run, "-C", str(base), "rev-parse", "--is-inside-work-tree").returncode == 0
    if not profile(ticket.worker).writes or not d.worktree or not is_git:
        return base
    # 名字只取安全字符并带上工单号：不会逃出工作根目录，不同工单也不会共用一个 worktree
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", ticket.worktree_name or "").strip(".-")[:40] or "t"
    name = f"{safe}-{ticket.id[:8]}"
    path = work_root / name
    if path.resolve().parent != work_root.resolve():
        raise PrepareFailed(f"worktree 路径不在工作根目录下：{path}")
    if path.exists():
        listed = _git(run, "-C", str(base), "worktree", "list", "--porcelain").stdout
        if f"worktree {path.resolve()}" not in listed and f"worktree {path}" not in listed:
            raise PrepareFailed(f"{path} 已存在但不是 {base} 的 worktree")
        return path
    branch = f"pb/{name}"
    exists = _git(run, "-C", str(base), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
    args = ["worktree", "add", str(path), branch] if exists else ["worktree", "add", "-b", branch, str(path), "HEAD"]
    r = _git(run, "-C", str(base), *args)
    if r.returncode != 0:
        raise PrepareFailed(f"git worktree 失败：{r.stderr.strip()}")
    return path
