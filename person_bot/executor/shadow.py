"""影子仓库：非 git 的代码目录由 person-bot 维护一套 git 记录，工单开始前、结束后各打一次快照，便于追溯和回滚。

- git 数据放在 <state>/shadow/<目录哈希>，用 --git-dir + --work-tree，用户目录里不出现 .git。
- 不收：依赖与构建目录、超过 max_bytes 的单个文件、子目录里本身就是 git 仓库的（它们有自己的 git）。
- 目录本身就是 git 仓库的，不维护。
"""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

EXCLUDES = ["node_modules/", ".venv/", "venv/", "dist/", "build/", "target/", ".gradle/", "__pycache__/",
            "*.pyc", ".DS_Store", ".idea/", ".next/", "state/", "state.*/", ".superpowers/"]
MAX_BYTES = 20 * 1024 * 1024
PRUNE = {"node_modules", ".venv", "venv", "dist", "build", "target", ".gradle", "__pycache__", ".git", ".next"}


def is_git(path: Path) -> bool:
    r = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return r.returncode == 0 and Path(r.stdout.strip()).resolve() == Path(path).resolve()


def _walk(base: Path):
    """遍历文件，跳过依赖目录和嵌套仓库；返回 ([(文件路径, 大小)], [嵌套仓库路径])。"""
    nested: list[Path] = []
    out = []
    for root, dirs, names in os.walk(base):
        if Path(root) != base and (".git" in dirs or ".git" in names):
            nested.append(Path(root))
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if d not in PRUNE]
        for n in names:
            p = Path(root) / n
            try:
                out.append((p, p.lstat().st_size))
            except OSError:
                pass
    return out, nested


def check_directory(path: str) -> dict:
    """配置目录前的检测：存在、可读、是否 git、嵌套仓库数、文件数与大小（不含依赖目录和嵌套仓库）。"""
    p = Path(path).expanduser()
    if not p.is_dir():
        return {"path": path, "ok": False, "error": "目录不存在"}
    if not os.access(p, os.R_OK | os.X_OK):
        return {"path": path, "ok": False, "error": "没有读权限"}
    git = is_git(p)
    result = {"path": path, "ok": True, "git": git, "writable": os.access(p, os.W_OK)}
    if not git:
        files, nested = _walk(p)
        big = [str(f.relative_to(p)) for f, s in files if s > MAX_BYTES]
        result.update(files=len(files), size_mb=round(sum(s for _, s in files) / 1048576, 1),
                      nested_git_repos=len(nested), big_files=len(big))
    return result


FALLBACK_ROOT = Path("~/.person-bot/shadow").expanduser()


class Shadow:
    def __init__(self, root: Path, max_bytes: int = MAX_BYTES, fallback: Path = FALLBACK_ROOT):
        self.root, self.max_bytes, self.fallback = Path(root), max_bytes, Path(fallback)

    def needed(self, base: Path) -> bool:
        return not is_git(Path(base))

    def git_dir(self, base: Path) -> Path:
        """git 数据目录不能落在被记录的目录里面（实测会导致 git add 什么都不收），落在里面就改用 fallback。"""
        base = Path(base).resolve()
        root = self.root.resolve() if self.root.exists() else self.root.absolute()
        if root == base or base in root.parents:
            root = self.fallback
        return root / hashlib.sha1(str(base).encode()).hexdigest()[:12]

    def git(self, base: Path, *args: str, timeout: float = 900) -> subprocess.CompletedProcess:
        # cwd 固定为被记录目录的根：进程工作目录在它的子目录里时，git add -A 只看那个子目录（实测）
        return subprocess.run(["git", f"--git-dir={self.git_dir(base)}", f"--work-tree={base}", *args], cwd=base,
                              capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, "GIT_AUTHOR_NAME": "person-bot", "GIT_AUTHOR_EMAIL": "person-bot@local",
                                   "GIT_COMMITTER_NAME": "person-bot", "GIT_COMMITTER_EMAIL": "person-bot@local"})

    def ready(self, base: Path) -> bool:
        return (self.git_dir(base) / "HEAD").exists()

    def _ensure(self, base: Path) -> None:
        gd = self.git_dir(base)
        if not (gd / "HEAD").exists():
            gd.parent.mkdir(parents=True, exist_ok=True)
            self.git(base, "init", "-q")
            (gd / "description").write_text(f"person-bot 影子仓库：{base}\n")

    def _write_excludes(self, base: Path) -> None:
        files, nested = _walk(Path(base))
        big = sorted("/" + str(f.relative_to(base)) for f, s in files if s > self.max_bytes)
        big += sorted("/" + str(n.relative_to(base)) + "/" for n in nested)
        (self.git_dir(base) / "info").mkdir(exist_ok=True)
        (self.git_dir(base) / "info" / "exclude").write_text("\n".join(EXCLUDES + big) + "\n")

    def snapshot(self, base: Path, message: str) -> str | None:
        """打一次快照，返回提交号；目录本身是 git 仓库时返回 None。"""
        base = Path(base)
        if not self.needed(base):
            return None
        self._ensure(base)
        self._write_excludes(base)
        add = self.git(base, "add", "-A", "--ignore-errors")
        if add.returncode not in (0, 1):  # --ignore-errors 下个别文件读不了返回 1，不影响整体；128 是致命错误
            raise RuntimeError(f"影子仓库 add 失败：{add.stderr.strip()[:200]}")
        r = self.git(base, "commit", "-q", "--allow-empty", "-m", message)
        if r.returncode != 0:
            raise RuntimeError(f"影子仓库 commit 失败：{r.stderr.strip()[:200]}")
        return self.git(base, "rev-parse", "HEAD").stdout.strip()
