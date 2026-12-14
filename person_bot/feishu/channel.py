"""出站发送：Outbox → 飞书（spec §8）。"""
from __future__ import annotations

from ..channels import Outcome


class FeishuChannel:
    def __init__(self, api, store=None):
        self.api, self.store = api, store

    def owns(self, channel: str) -> bool:
        return channel.startswith(("oc_", "user:"))

    def send(self, row: dict) -> Outcome:
        key = row["key"]
        if row["channel"].startswith("user:"):  # 按 open_id 私聊（选仓库问林晓）
            r = self.api.send_to_user(row["channel"][len("user:"):], row["text"], uuid=key)
        else:
            r = self.api.create(row["channel"].split(":")[0], row["text"], uuid=key)
        if r.ok:
            if self.store is not None and r.message_id and row["channel"].startswith("oc_"):
                with self.store.tx() as tx:
                    tx.kv_set(f"feishu-reply-thread:{r.message_id}", row["channel"])
            return Outcome("sent")
        return Outcome("gone" if r.gone else "failed", f"{r.code} {r.msg}")
