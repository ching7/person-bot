"""gcode 子进程封装：读 PR、读评论、发评论（格式见计划第 4 份「实测格式」）。

- gitee.example.com 是内网：清掉代理变量；stdin 给 DEVNULL（否则 `gcode api` 会把 stdin 当请求体）。
- 输出不是终端时 JSON 在 stderr；还会混入 gcode 检查更新的 RESTY 日志行。
- 出错时退出码仍是 0，输出纯文本「错误: …」。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.parse
from pathlib import Path
from typing import Callable

MARK = "<!-- person-bot -->"
MARK_PREFIX = "<!-- person-bot"


def mark(ref: str | None = None) -> str:
    """person-bot 发出的 PR 评论末尾的标记；带出站 key 时可据此确认「这条已经发过」。"""
    return f"<!-- person-bot:{ref} -->" if ref else MARK
PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
_URL = re.compile(r"gitee\.example\.com/(?:osc/_source/)?(.+?)/(?:-/)?(?:pull_requests|merge_requests|pulls|pull)/(\d+)")
_SHORT = re.compile(r"^([\w.\-]+(?:/[\w.\-]+)+)!(\d+)$")


def parse_pr(ref: str) -> tuple[str, int] | None:
    ref = (ref or "").strip()
    m = _URL.search(ref) or _SHORT.match(ref)
    return (m.group(1), int(m.group(2))) if m else None


def pr_thread(repo: str, iid: int) -> str:
    return f"gitee:{repo}!{iid}"


class GiteeError(RuntimeError):
    def __init__(self, msg: str, text: bool = False):
        super().__init__(msg)
        self.text = text  # 输出不是 JSON（纯文本）
        self.gone = "未找到" in msg or "404" in msg or "not found" in msg.lower()


class GiteeApi:
    def __init__(self, run: Callable = subprocess.run, gcode: str = "~/.local/bin/gcode", timeout: float = 30):
        self.run, self.gcode, self.timeout = run, str(Path(gcode).expanduser()), timeout

    def _call(self, *args: str) -> object:
        env = {k: v for k, v in os.environ.items() if k not in PROXY_VARS}
        try:
            r = self.run([self.gcode, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                         timeout=self.timeout, env=env)
        except subprocess.TimeoutExpired:
            raise GiteeError(f"gcode 超时（{self.timeout} 秒）") from None
        out = "\n".join(l for l in ((r.stdout or "").strip() or (r.stderr or "")).splitlines() if "RESTY" not in l)
        out = out.strip()
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            raise GiteeError(out[:300] or f"gcode 无输出（退出码 {r.returncode}）", text=True) from None
        if isinstance(data, dict) and data.get("ok") is False:
            raise GiteeError(str(data.get("error") or data)[:300])
        return data

    @staticmethod
    def _path(repo: str, iid: int) -> str:
        return f"/api/gitlab/projects/{urllib.parse.quote(repo, safe='')}/merge_requests/{iid}"

    def user(self, account: str) -> dict | None:
        """按精确账号核对，避免把显示名或相似账号加入白名单。"""
        data = self._call("api", "/api/gitlab/users?" + urllib.parse.urlencode({"username": account}))
        rows = data if isinstance(data, list) else (data or {}).get("data") or []
        return next((r for r in rows if r.get("username") == account), None)

    def pr(self, repo: str, iid: int) -> dict:
        data = self._call("api", self._path(repo, iid))
        if not isinstance(data, dict):
            raise GiteeError(f"PR 返回格式不对：{str(data)[:100]}")
        return data

    def notes(self, repo: str, iid: int) -> list[dict]:
        out, page = [], 1
        while True:
            data = self._call("api", f"{self._path(repo, iid)}/notes?sort=asc&order_by=created_at&per_page=100&page={page}")
            out += (data or {}).get("data") or []
            if page >= int(((data or {}).get("meta") or {}).get("total_pages") or 0):
                break
            page += 1
        return sorted(out, key=lambda n: n.get("id", 0))

    def list_repos(self, page: int, per_page: int) -> tuple[list[dict], int | None]:
        """有权限的仓库，一页，返回 (行, 总页数或 None)。`gcode repo list` 只有 -L 没有翻页参数，
        所以走原始接口 `gcode api /api/gitlab/projects?per_page=N&page=P&order_by=updated_at&sort=desc`。
        2026-11-06 22:4x 实测：返回 {"data": [...], "meta": {"current_page", "total_pages", "total_count"}}
        （本人 800 个仓库、8 页）；`order_by=last_activity_at` 会被拒（「order parameter is invalid」），
        updated_at 可用。"""
        data = self._call("api", f"/api/gitlab/projects?per_page={per_page}&page={page}&order_by=updated_at&sort=desc")
        rows = data if isinstance(data, list) else (data or {}).get("data")
        if not isinstance(rows, list):
            raise GiteeError(f"仓库列表返回格式不对：{str(data)[:100]}")
        total = ((data.get("meta") or {}).get("total_pages") if isinstance(data, dict) else None)
        return rows, (int(total) if total else None)

    def comment(self, repo: str, iid: int, body: str, ref: str | None = None) -> None:
        """成功时的输出格式未实测：只有明确的错误才抛（误判失败会重发，造成重复评论）。"""
        try:
            self._call("pr", "comment", str(iid), "-R", repo, "--body", f"{body}\n\n{mark(ref)}", "--json")
        except GiteeError as e:
            if not e.text or str(e).startswith(("错误", "Error", "error")) or e.gone:
                raise
