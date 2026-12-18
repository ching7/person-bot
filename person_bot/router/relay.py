"""送进 router 会话的消息队列：严格保序，前一条没确认，后一条不粘贴（照搬 superagent relay 并发 1、保序）。

队列只有 router 会话一个消费者，所以直接存在 kv 里，不走 effects。
"""
from __future__ import annotations

from typing import Callable

from ..store import Store, Tx

CONFIRM_TIMEOUT_S = 60
MAX_PASTES = 5


class Relay:
    def __init__(self, store: Store):
        self.store = store

    def enqueue(self, tx: Tx, msg_id: str, text: str, kind: str, ref: dict, now: float) -> bool:
        queue = tx.kv_get("relay-queue") or []
        if tx.kv_get(f"relay-done:{msg_id}") or any(x["msg_id"] == msg_id for x in queue):
            return False
        queue.append({"msg_id": msg_id, "text": text, "kind": kind, "ref": ref, "at": now,
                      "pasted_at": None, "pastes": 0})
        tx.kv_set("relay-queue", queue)
        return True

    def pending(self) -> list[dict]:
        with self.store.tx() as tx:
            return tx.kv_get("relay-queue") or []

    def drop(self, kind: str) -> None:
        """丢掉队列里某一类还没确认的消息（router 重启时用新卡片替换旧卡片）。"""
        with self.store.tx() as tx:
            tx.kv_set("relay-queue", [x for x in (tx.kv_get("relay-queue") or []) if x["kind"] != kind])

    def remove(self, msg_id: str, now: float) -> None:
        with self.store.tx() as tx:
            tx.kv_set("relay-queue", [x for x in (tx.kv_get("relay-queue") or []) if x["msg_id"] != msg_id])
            tx.kv_set(f"relay-done:{msg_id}", now)

    def reset_pastes(self) -> None:
        """router 重启后：未确认的消息都要重新粘贴。"""
        with self.store.tx() as tx:
            queue = tx.kv_get("relay-queue") or []
            for x in queue:
                x["pasted_at"], x["pastes"] = None, 0
            tx.kv_set("relay-queue", queue)

    def step(self, now: float, *, paste: Callable[[str], None], seen: Callable[[list[str]], set],
             on_seen: Callable[[dict], None]) -> str:
        """推进队首：已确认的出队（可连续多条），未确认的按需粘贴。返回 ok / stuck（队首粘贴 5 次仍未确认）。"""
        while True:
            with self.store.tx() as tx:
                queue = tx.kv_get("relay-queue") or []
            if not queue:
                return "ok"
            head = queue[0]
            if head["pasted_at"] is not None and seen([head["msg_id"]]):
                with self.store.tx() as tx:
                    q = tx.kv_get("relay-queue") or []
                    tx.kv_set("relay-queue", [x for x in q if x["msg_id"] != head["msg_id"]])
                    tx.kv_set(f"relay-done:{head['msg_id']}", now)
                    on_seen(head)  # 送达标记与出队一起提交，失败后仍可用同一回执确认。
                continue
            if head["pasted_at"] is not None and now - head["pasted_at"] < CONFIRM_TIMEOUT_S:
                return "ok"
            if head["pastes"] >= MAX_PASTES:
                return "stuck"
            paste(head["text"])
            with self.store.tx() as tx:
                q = tx.kv_get("relay-queue") or []
                for x in q:
                    if x["msg_id"] == head["msg_id"]:
                        x["pasted_at"], x["pastes"] = now, x["pastes"] + 1
                tx.kv_set("relay-queue", q)
            return "ok"
