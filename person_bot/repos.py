"""Gitee 仓库目录：6 小时缓存的「我能访问的仓库」、模糊搜索、本地已有克隆识别。"""
from __future__ import annotations

import dataclasses
import glob
import os
import re
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Callable

from .config import Config, ConfigStore
from .gitee.api import GiteeApi, GiteeError
from .model import Json
from .store import Store

KV, KV_ERR = "gitee-repos", "gitee-repos-error"
PER_PAGE, MAX_PAGES, RETRY_S = 100, 50, 300
CLONE_TIMEOUT_S = 600
PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")


class CloneFailed(RuntimeError):
    """克隆失败（含超时、目标目录都被别的仓库占用）。"""


@dataclasses.dataclass(frozen=True)
class Repo(Json):
    path: str
    desc: str
    http: str
    active_at: str
    local: str | None = None


def norm_remote(url: str) -> str | None:
    """远程地址 → "namespace/path"：去 .git、协议、用户名、主机与端口。"""
    u = (url or "").strip()
    if not u:
        return None
    u = re.sub(r"^[a-z+]+://", "", u)
    u = u.split("@", 1)[-1] if "@" in u.split("/", 1)[0] else u
    if ":" in u.split("/", 1)[0]:        # host:port/path 或 scp 式 host:path
        u = u.split(":", 1)[1]
        u = re.sub(r"^\d+/", "", u)
    elif "/" in u:
        u = u.split("/", 1)[1]
    u = u.removesuffix("/").removesuffix(".git").strip("/")
    return u if "/" in u else None


def under_root(directory: str, config: Config) -> bool:
    """目录是否在 repos_root 之下（不含 repos_root 本身）。"""
    root = Path(config.repos_root).expanduser().resolve()
    p = Path(directory).expanduser().resolve()
    return p != root and p.is_relative_to(root)


def _origin(d: Path, run: Callable) -> str | None:
    try:
        r = run(["git", "-C", str(d), "remote", "get-url", "origin"], capture_output=True, text=True,
                stdin=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return norm_remote(r.stdout) if r.returncode == 0 else None


def _has_commit(d: Path, run: Callable) -> bool:
    try:
        return run(["git", "-C", str(d), "rev-parse", "--verify", "--quiet", "HEAD"], capture_output=True, text=True,
                   stdin=subprocess.DEVNULL, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _names(repo: Repo, root: Path) -> tuple[Path, Path]:
    ns, tail = repo.path.rsplit("/", 1)
    return root / tail, root / f"{ns.replace('/', '-')}-{tail}"


def _target(repo: Repo, root: Path, run: Callable) -> tuple[Path, bool]:
    """选克隆目标：<root>/<末段>，被别的仓库占用时 <namespace 用 - 连接>-<末段>。返回 (目录, 是否已是同一仓库的克隆)。
    克隆先进临时目录、成功才改名，所以目标路径上不会有半截克隆；已存在的非空目录除同一仓库外一律当作占用，绝不删除。"""
    names = _names(repo, root)
    for d in names:
        if not d.exists() or (d.is_dir() and not any(d.iterdir())):
            return d, False
        if (d / ".git").is_dir() and _origin(d, run) == repo.path and _has_commit(d, run):
            return d, True
    raise CloneFailed(f"{names[0]} 与 {names[1]} 都已被其他内容占用")


def clone(repo: Repo, root: Path, run: Callable = subprocess.run) -> Path:
    """把仓库部分克隆（--filter=blob:none）到 repos_root 下；已有同一仓库的克隆就直接用。不走代理。
    先克隆到 <目标>.partial-<随机>，git 成功退出后才改名为目标；开始前清掉上次中断留下的 .partial-* 目录。"""
    root = Path(root).expanduser()
    for d in _names(repo, root):
        for left in root.glob(glob.escape(d.name) + ".partial-*") if root.is_dir() else ():
            shutil.rmtree(left, ignore_errors=True)
    target, done = _target(repo, root, run)
    if done:
        return target
    root.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.partial-{secrets.token_hex(4)}")
    env = {k: v for k, v in os.environ.items() if k not in PROXY_VARS} | {"GIT_TERMINAL_PROMPT": "0"}
    try:
        r = run(["git", "-c", "http.proxy=", "clone", "--filter=blob:none", repo.http, str(tmp)],
                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=CLONE_TIMEOUT_S, env=env)
    except subprocess.TimeoutExpired:
        shutil.rmtree(tmp, ignore_errors=True)
        raise CloneFailed(f"超时（{CLONE_TIMEOUT_S} 秒）")
    except OSError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise CloneFailed(str(e))
    if r.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        raise CloneFailed((r.stderr or r.stdout or f"git 退出码 {r.returncode}").strip()[-300:])
    try:
        if target.is_dir():
            target.rmdir()   # 只会是空目录（非空的在 _target 里已排除）
        os.rename(tmp, target)
    except OSError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise CloneFailed(f"克隆完成但改名失败：{e}")
    return target


def _score(r: Repo, words: list[str]) -> int:
    path, tail, desc = r.path.lower(), r.path.lower().rsplit("/", 1)[-1], (r.desc or "").lower()
    return sum((100 if tail == w else 0) + (10 if w in path else 0) + (1 if w in desc else 0) for w in words)


class RepoCatalog:
    TTL_S = 6 * 3600

    def __init__(self, store: Store, configs: ConfigStore, api: GiteeApi, run: Callable = subprocess.run):
        self.store, self.configs, self.api, self.run = store, configs, api, run

    def _fetch(self) -> list[dict]:
        """按 meta.total_pages 翻页（没有就翻到空页为止），按 path 去重；翻满 MAX_PAGES 仍没结束视为失败。"""
        seen: dict[str, dict] = {}
        for page in range(1, MAX_PAGES + 1):
            rows, total = self.api.list_repos(page, PER_PAGE)
            for r in rows:
                if r.get("path_with_namespace"):
                    seen.setdefault(r["path_with_namespace"], r)
            if not rows or (total is not None and page >= total):
                return list(seen.values())
        raise GiteeError(f"仓库列表超过 {MAX_PAGES} 页，疑似翻页异常")

    def _scan(self, root: str) -> dict[str, str]:
        """repos_root 下一级的 git 仓库：规范化后的 origin → 目录。扫描失败只当没有本地信息。"""
        found: dict[str, str] = {}
        try:
            base = Path(root).expanduser()
            dirs = sorted(base.iterdir()) if base.is_dir() else []
        except OSError:
            return found
        for d in dirs:
            try:
                if not (d / ".git").exists():
                    continue
                r = self.run(["git", "-C", str(d), "remote", "get-url", "origin"], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                continue
            n = norm_remote(r.stdout) if r.returncode == 0 else None
            if n:
                found.setdefault(n, str(d))
        return found

    def _cached(self) -> dict | None:
        with self.store.tx() as tx:
            return tx.kv_get(KV)

    def _overlay(self, rows: list[dict], config: Config) -> list[Repo]:
        out = []
        for r in rows:
            d = self._resolve(r["path"], r.get("local"), config)
            out.append(Repo.from_json(r | {"local": str(d) if d else None}))
        return out

    @staticmethod
    def _resolve(path: str, scanned: str | None, config: Config) -> Path | None:
        d = next((d for d in config.directories if d.gitee_repo == path), None)
        if d:
            return Path(d.path).expanduser()
        # 扫描结果须仍在当前 repos_root 下（改过根目录后旧缓存作废）且目录还在
        return Path(scanned) if scanned and under_root(scanned, config) and Path(scanned).is_dir() else None

    def all(self, now: float, refresh: bool = False) -> list[Repo]:
        cache = self._cached()
        config = self.configs.current()
        if cache and not refresh and now - cache["at"] < self.TTL_S:
            return self._overlay(cache["repos"], config)
        with self.store.tx() as tx:
            err = tx.kv_get(KV_ERR)
        stale = self._overlay(cache["repos"], config) if cache else []
        if err and not refresh and now - err["at"] < RETRY_S:
            return stale   # 刚失败过，别每次调用都去敲 gcode
        try:
            rows = self._fetch()
        except GiteeError as e:
            with self.store.tx() as tx:
                tx.kv_set(KV_ERR, {"at": now, "error": str(e)[:300]})
            return stale
        local = self._scan(config.repos_root)
        raw = [Repo(r["path_with_namespace"], r.get("description") or "", r.get("http_url_to_repo") or "",
                    r.get("last_activity_at") or r.get("updated_at") or "", local.get(r["path_with_namespace"])).to_json()
               for r in rows]
        with self.store.tx() as tx:
            tx.kv_set(KV, {"at": now, "repos": raw})
            tx.kv_set(KV_ERR, None)
        return self._overlay(raw, config)

    def remember_local(self, path: str, directory: Path) -> None:
        """新克隆完成后立刻记进缓存的扫描结果，不等 6 小时。"""
        with self.store.tx() as tx:
            cache = tx.kv_get(KV)
            if cache:
                for r in cache["repos"]:
                    if r["path"] == path:
                        r["local"] = str(directory)
                tx.kv_set(KV, cache)

    def search(self, keyword: str, now: float, limit: int = 10) -> list[Repo]:
        words = keyword.lower().split()
        if not words:
            return []
        scored = [(s, r) for r in self.all(now) if (s := _score(r, words)) > 0]
        scored.sort(key=lambda x: x[1].active_at, reverse=True)   # 稳定排序：先按活跃时间，再按分数
        scored.sort(key=lambda x: x[0], reverse=True)
        return [r for _, r in scored[:limit]]

    def get(self, path: str, now: float) -> Repo | None:
        return next((r for r in self.all(now) if r.path == path), None)

    def cached(self, path: str) -> Repo | None:
        """只查缓存（不论新旧），绝不联网、不扫描；给事务内的校验用。"""
        cache = self._cached()
        return next((r for r in self._overlay(cache["repos"], self.configs.current()) if r.path == path), None) \
            if cache else None

    def local_dir(self, path: str, config: Config) -> Path | None:
        """唯一口径：允许目录（gitee_repo 相同）优先，其次缓存里的 repos_root 扫描结果（目录须仍在）。不触发拉取。"""
        scanned = next((r.get("local") for r in (self._cached() or {}).get("repos", []) if r["path"] == path), None)
        return self._resolve(path, scanned, config)
