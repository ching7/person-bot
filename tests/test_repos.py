import subprocess

import pytest

from person_bot.config import Directory
from person_bot.gitee.api import GiteeError
from person_bot.repos import RepoCatalog, norm_remote

H = 3600


def row(path, desc="", at="2026-01-01T00:00:00Z"):
    return {"path_with_namespace": path, "description": desc, "http_url_to_repo": f"https://gitee.example.com/{path}.git",
            "last_activity_at": at}


class FakeApi:
    def __init__(self, rows):
        self.rows, self.calls, self.fail, self.meta = rows, 0, False, True

    def list_repos(self, page, per_page):
        if self.fail:
            raise GiteeError("boom")
        self.calls += 1
        n = -(-len(self.rows) // per_page)
        return self.rows[(page - 1) * per_page: page * per_page], (n if self.meta else None)


@pytest.fixture
def cat(store, configs, tmp_path):
    configs.save({"repos_root": str(tmp_path / "root")}, 2, "t", 0.0)
    return RepoCatalog(store, configs, FakeApi([row("a/x"), row("b/y")]))


def test_cache_ttl(cat):
    cat.all(0)
    cat.all(5 * H)
    assert cat.api.calls == 1
    cat.all(7 * H)
    assert cat.api.calls == 2


def test_paging_fetches_all_pages(store, configs):
    api = FakeApi([row(f"g/r{i}") for i in range(230)])
    assert len(RepoCatalog(store, configs, api).all(0)) == 230


def test_refresh_failure_keeps_old_cache(cat, store):
    old = cat.all(0)
    cat.api.fail = True
    assert cat.all(7 * H) == old
    with store.tx() as tx:
        assert tx.kv_get("gitee-repos-error")
    cat.api.fail = False
    cat.all(8 * H, refresh=True)
    with store.tx() as tx:
        assert not tx.kv_get("gitee-repos-error")


def test_search_ranks_and_caps_at_ten(store, configs):
    rows = [row(f"g/foo-{i}", at=f"2026-02-{i + 1:02d}") for i in range(30)] + [row("h/foo")]
    res = RepoCatalog(store, configs, FakeApi(rows)).search("foo", 0)
    assert len(res) == 10 and res[0].path == "h/foo"
    assert res[1].path == "g/foo-29"   # 同分按活跃时间新的在前


def test_search_description_and_multiword(store, configs):
    rows = [row("a/one", "机器人网关"), row("a/two", "无关"), row("b/gateway", "机器人")]
    res = RepoCatalog(store, configs, FakeApi(rows)).search("机器人 gateway", 0)
    assert [r.path for r in res] == ["b/gateway", "a/one"]


def test_norm_remote():
    assert norm_remote("https://gitee.example.com/a/b.git") == "a/b"
    assert norm_remote("ssh://git@gitee.example.com:30004/a/b.git") == "a/b"
    assert norm_remote("git@gitee.example.com:a/b.git") == "a/b"
    assert norm_remote("https://user:pw@gitee.example.com/a/b/c") == "a/b/c"
    assert norm_remote("") is None


def test_local_dir_finds_existing_clone(cat, tmp_path):
    d = tmp_path / "root" / "x-clone"
    d.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    subprocess.run(["git", "-C", str(d), "remote", "add", "origin", "ssh://git@gitee.example.com:30004/a/x.git"], check=True)
    (tmp_path / "root" / "plain").mkdir()
    cat.all(0)
    c = cat.configs.current()
    assert cat.local_dir("a/x", c) == d
    assert cat.local_dir("b/y", c) is None


def test_local_dir_ignores_scan_from_previous_repos_root(cat, tmp_path):
    d = tmp_path / "root" / "x-clone"
    d.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    subprocess.run(["git", "-C", str(d), "remote", "add", "origin", "ssh://git@gitee.example.com:30004/a/x.git"], check=True)
    cat.all(0)
    c = cat.configs.current()
    assert cat.local_dir("a/x", c) == d
    (tmp_path / "other").mkdir()
    moved = c.from_json(c.to_json() | {"repos_root": str(tmp_path / "other")})   # 改了仓库根目录，缓存未刷新
    assert cat.local_dir("a/x", moved) is None
    assert [r.local for r in cat._overlay(cat._cached()["repos"], moved)] == [None, None]


def test_local_dir_prefers_allowed_directory(cat, tmp_path):
    cat.all(0)
    c = cat.configs.current()
    c = c.from_json(c.to_json() | {"directories": [Directory(str(tmp_path / "mine"), "code", "", False, "b/y").to_json()]})
    assert cat.local_dir("b/y", c) == tmp_path / "mine"


def test_paging_without_meta_stops_on_empty_page(store, configs):
    api = FakeApi([row(f"g/r{i}") for i in range(200)])
    api.meta = False
    assert len(RepoCatalog(store, configs, api).all(0)) == 200


def test_duplicates_removed_and_runaway_paging_is_error(store, configs):
    class Loop:
        def list_repos(self, page, per_page):
            return [row(f"g/p{page}")], None
    c = RepoCatalog(store, configs, Loop())
    assert c.all(0) == []   # 翻页不收敛 -> 失败，没有旧缓存
    with store.tx() as tx:
        assert tx.kv_get("gitee-repos-error") and tx.kv_get("gitee-repos") is None
    api = FakeApi([row("a/x"), row("a/x")])
    assert [r.path for r in RepoCatalog(store, configs, api).all(0, refresh=True)] == ["a/x"]


def test_scan_error_does_not_fail_refresh(cat, monkeypatch):
    from pathlib import Path
    def boom(self):
        raise PermissionError("denied")
    monkeypatch.setattr(Path, "iterdir", boom)
    import os
    os.makedirs(os.path.expanduser(cat.configs.current().repos_root), exist_ok=True)
    assert len(cat.all(0)) == 2
    with cat.store.tx() as tx:
        assert not tx.kv_get("gitee-repos-error")


def test_failed_fetch_not_retried_within_interval(cat):
    cat.api.fail = True
    cat.all(0)
    cat.api.fail = False
    assert cat.all(60) == [] and cat.api.calls == 0
    assert len(cat.all(400)) == 2


def test_search_get_overlay_config_directory_and_remember_local(cat, tmp_path):
    cat.all(0)
    mine = tmp_path / "mine"
    mine.mkdir()
    cfg = cat.configs.current()
    cat.configs.save({"directories": [Directory(str(mine), "code", "", False, "b/y").to_json()]}, cfg.version, "t", 1.0)
    assert cat.get("b/y", 1).local == str(mine)
    assert cat.search("y", 1)[0].local == str(mine)
    clone = tmp_path / "root" / "fresh"
    clone.mkdir(parents=True)
    cat.remember_local("a/x", clone)
    assert cat.get("a/x", 2).local == str(clone)
    assert cat.local_dir("a/x", cat.configs.current()) == clone
    clone.rmdir()
    assert cat.local_dir("a/x", cat.configs.current()) is None


def test_cached_never_calls_api(store, configs):
    api = FakeApi([row("a/x")])
    cat = RepoCatalog(store, configs, api)
    assert cat.cached("a/x") is None and api.calls == 0   # 冷缓存：不拉取
    cat.all(0)
    api.fail, calls = True, api.calls
    assert cat.cached("a/x").path == "a/x" and cat.cached("a/nope") is None
    assert cat.cached("a/x") is not None and api.calls == calls   # 过期缓存也直接用，不联网


# ---- 克隆（第 7 份 Task 3）----
from pathlib import Path

from person_bot.repos import CloneFailed, Repo, clone

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "PATH": "/usr/bin:/bin:/opt/homebrew/bin"}


def git_repo(path: Path, origin: str | None = None) -> Path:
    path.mkdir(parents=True)
    for argv in (["git", "init", "-q"], ["git", "commit", "-q", "--allow-empty", "-m", "init"]):
        subprocess.run(argv, cwd=path, check=True, env=GIT_ENV)
    if origin:
        subprocess.run(["git", "remote", "add", "origin", origin], cwd=path, check=True, env=GIT_ENV)
    return path


def is_clone_of(d: Path, src: Path) -> bool:
    r = subprocess.run(["git", "-C", str(d), "remote", "get-url", "origin"], capture_output=True, text=True)
    return r.returncode == 0 and r.stdout.strip() == str(src)


def test_clone_into_root_by_last_segment(tmp_path):
    src = git_repo(tmp_path / "src")
    d = clone(Repo("ns/sub/x", "", str(src), ""), tmp_path / "root")
    assert d == tmp_path / "root" / "x" and is_clone_of(d, src)


def test_clone_name_conflict(tmp_path):
    src = git_repo(tmp_path / "src")
    git_repo(tmp_path / "root" / "x", origin="https://gitee.example.com/other/x.git")
    d = clone(Repo("ns/sub/x", "", str(src), ""), tmp_path / "root")
    assert d == tmp_path / "root" / "ns-sub-x" and is_clone_of(d, src)


def test_clone_reuses_existing_clone_of_same_repo(tmp_path):
    existing = git_repo(tmp_path / "root" / "x", origin="https://gitee.example.com/ns/x.git")
    assert clone(Repo("ns/x", "", str(tmp_path / "nowhere"), ""), tmp_path / "root") == existing


def test_partial_leftovers_removed_before_retry(tmp_path):
    src = git_repo(tmp_path / "src")
    root = tmp_path / "root"
    for name in ("x.partial-old1", "ns-x.partial-old2"):
        (root / name / ".git").mkdir(parents=True)
        (root / name / "junk").write_text("x")
    d = clone(Repo("ns/x", "", str(src), ""), root)
    assert d == root / "x" and is_clone_of(d, src)
    assert sorted(p.name for p in root.iterdir()) == ["x"]


def test_interrupted_clone_never_appears_at_target(tmp_path):
    root = tmp_path / "root"

    def killed_in_checkout(argv, **kw):   # git 已写好 HEAD、正在检出时被超时杀掉
        dest = Path(argv[-1])
        git_repo(dest, origin="https://gitee.example.com/ns/x.git")
        raise subprocess.TimeoutExpired(argv, 600)

    with pytest.raises(CloneFailed, match="超时"):
        clone(Repo("ns/x", "", "https://gitee.example.com/ns/x.git", ""), root, run=killed_in_checkout)
    assert not (root / "x").exists() and list(root.iterdir()) == []


def test_broken_git_dir_at_target_is_left_alone(tmp_path):
    src = git_repo(tmp_path / "src")
    odd = tmp_path / "root" / "x"
    (odd / ".git").mkdir(parents=True)
    (odd / "junk").write_text("x")
    assert clone(Repo("ns/x", "", str(src), ""), tmp_path / "root") == tmp_path / "root" / "ns-x"
    assert (odd / "junk").exists()


def test_clone_never_deletes_non_git_folder(tmp_path):
    src = git_repo(tmp_path / "src")
    mine = tmp_path / "root" / "x"
    mine.mkdir(parents=True)
    (mine / "notes.txt").write_text("别删")
    d = clone(Repo("ns/x", "", str(src), ""), tmp_path / "root")
    assert d == tmp_path / "root" / "ns-x" and (mine / "notes.txt").exists()


def test_clone_command_and_env(tmp_path, monkeypatch):
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(k, "http://127.0.0.1:1")
    calls = []

    def run(argv, **kw):
        calls.append((argv, kw))
        return subprocess.CompletedProcess(argv, 128, "", "fatal: could not read\n")

    with pytest.raises(CloneFailed, match="fatal: could not read"):
        clone(Repo("ns/x", "", "https://gitee.example.com/ns/x.git", ""), tmp_path / "root", run=run)
    [(argv, kw)] = calls
    assert argv[:-1] == ["git", "-c", "http.proxy=", "clone", "--filter=blob:none", "https://gitee.example.com/ns/x.git"]
    assert argv[-1].startswith(str(tmp_path / "root" / "x.partial-"))
    assert not (tmp_path / "root" / "x").exists()
    assert kw["timeout"] == 600 and kw["stdin"] == subprocess.DEVNULL
    assert not {"HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"} & set(kw["env"])


def test_clone_timeout_is_clone_failed(tmp_path):
    def run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 600)

    with pytest.raises(CloneFailed, match="超时"):
        clone(Repo("ns/x", "", "https://h/ns/x.git", ""), tmp_path / "root", run=run)


def test_git_file_worktree_is_never_deleted(tmp_path):
    src = git_repo(tmp_path / "src")
    wt = tmp_path / "root" / "x"
    wt.mkdir(parents=True)
    (wt / ".git").write_text("gitdir: /somewhere/else\n")
    assert clone(Repo("ns/x", "", str(src), ""), tmp_path / "root") == tmp_path / "root" / "ns-x"
    assert (wt / ".git").exists()
