"""出站发送：Outbox → PR 评论（channel 以 gitee: 开头的行，spec §8）。"""
from __future__ import annotations

from ..channels import Outcome
from .api import GiteeError, mark


class GiteeChannel:
    def __init__(self, api):
        self.api = api

    def owns(self, channel: str) -> bool:
        return channel.startswith("gitee:")

    def _already_posted(self, repo: str, iid: int, ref: str) -> bool:
        m = mark(ref)
        return any(m in (n.get("note") or "") for n in self.api.notes(repo, iid))

    def send(self, row: dict) -> Outcome:
        repo, iid = row["channel"][len("gitee:"):].rsplit("!", 1)
        try:
            if row["failures"] and self._already_posted(repo, int(iid), row["key"]):
                return Outcome("sent")  # 上次其实发出去了（超时或进程中断），不重发
            self.api.comment(repo, int(iid), row["text"], ref=row["key"])
        except GiteeError as e:
            return Outcome("gone" if e.gone else "failed", str(e))
        return Outcome("sent")
