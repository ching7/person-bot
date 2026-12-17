"""出站队列：先存后发，同一工单发往同一会话保序，永久失败不再重发（spec §8）。"""
from __future__ import annotations

from typing import Literal

from .effects import HEALTH_FAILURES, Effect, Effects
from .workers import PROFILES
from .store import Store, Tx, is_paused

LIMITS = {k.value: p.reply_limit for k, p in PROFILES.items()} | {None: 100}
Purpose = Literal["ack", "result", "attention", "answer", "notice"]


class Outbox:
    def __init__(self, store: Store, effects: Effects):
        self.store = store
        self.effects = effects
        self.events = None  # Events：启动时接上，记录没送达的通知

    @staticmethod
    def _put(tx: Tx, row: dict) -> None:
        tx.put("outbox", row["key"], row, ticket=row["ticket_id"], channel=row["channel"], state=row["state"],
               seq=row["seq"])

    def queue(self, tx: Tx, *, key: str, ticket_id: str | None, worker: str | None, channel: str, purpose: Purpose,
              text: str, reply_to: str | None, now: float, limit: int | None = None) -> bool:
        """limit：bot 自己拼的长文（如选仓库私聊列候选）不受 worker 回复字数限制时给出。"""
        if len(text) > (limit or LIMITS.get(worker, LIMITS[None])):
            raise ValueError("tooLong")
        if tx.get("outbox", key) is not None:
            return False
        seq = (tx.kv_get("outbox-seq") or 0) + 1
        tx.kv_set("outbox-seq", seq)
        self._put(tx, {"key": key, "ticket_id": ticket_id, "worker": worker, "channel": channel, "purpose": purpose,
                       "text": text, "reply_to": reply_to, "state": "pending", "failures": 0, "error": None,
                       "at": now, "seq": seq})
        self.effects.enqueue(tx, "reply", key, {"key": key}, now)
        return True

    def sendable(self, now: float) -> list[dict]:
        with self.store.tx() as tx:
            if is_paused(tx):  # 暂停处理：回话也停（飞书与 Gitee）
                return []
            pending = tx.select("outbox", "state='pending'", order="seq")
            dues = {r["key"]: r["due"] for r in tx.select("effect", "kind='reply'")}
        out, blocking = [], set()
        for row in pending:
            lane = (row["ticket_id"], row["channel"])
            blocked = row["ticket_id"] is not None and lane in blocking
            if row["ticket_id"] is not None and row["failures"] < HEALTH_FAILURES:
                blocking.add(lane)
            if not blocked and dues.get(row["key"], row["at"]) <= now:
                out.append(row)
        return out

    def _update(self, key: str, now: float, **fields) -> dict | None:
        with self.store.tx() as tx:
            row = tx.get("outbox", key)
            if row is None:
                return None
            row.update(fields)
            self._put(tx, row)
            if row["state"] != "pending":
                self.effects.remove(tx, "reply", key)
            return row

    def sent(self, key: str, now: float) -> None:
        self._update(key, now, state="sent", sent_at=now)

    def failed(self, key: str, error: str, now: float) -> None:
        with self.store.tx() as tx:
            row = tx.get("outbox", key)
            if row is None or row["state"] != "pending":
                return
            row["failures"] += 1
            row["error"] = error
            self._put(tx, row)
            if row["failures"] == HEALTH_FAILURES:  # 连续失败到进入「待处理」的那一次记一条
                self._notify_fail(row, "failing")
            effect = tx.get("effect", f"reply:{key}")
            if effect:
                self.effects.failed(Effect.from_json(effect), error, now)

    def gone(self, key: str, reason: str, now: float) -> None:
        row = self._update(key, now, state="dropped", error=reason, dropped_at=now)
        if row is not None:
            self._notify_fail(row, "dropped")

    def _notify_fail(self, row: dict, state: str) -> None:
        if self.events is not None:
            channel = "私聊" if row["channel"].startswith("user:") else row["channel"].split(":", 1)[0]
            self.events.log("notify_fail", ticket=None, chat=channel, actor="system", state=state,
                            purpose=row["purpose"], failures=row["failures"], error=(row.get("error") or "")[:120])

    def withdraw(self, key: str, now: float) -> None:
        with self.store.tx() as tx:
            row = tx.get("outbox", key)
            if row and row["state"] == "pending":
                self._update(key, now, state="withdrawn", withdrawn_at=now)

    def problems(self) -> list[dict]:
        with self.store.tx() as tx:
            rows = tx.select("outbox", "state='pending'", order="seq")
        return [r for r in rows if r["failures"] >= HEALTH_FAILURES]
