"""副作用队列：先存后做，失败退避，按 kind 统计健康（spec §10，照搬 superagent effects）。"""
from __future__ import annotations

import dataclasses
from typing import Literal

from .model import Json
from .store import Store, Tx

# kind → (初始秒, 上限秒)
BACKOFF = {"assessment": (2, 60), "launch": (5, 300), "delivery": (2, 60), "cancel": (2, 60), "reply": (5, 300),
          "clone": (60, 600), "card": (2, 60)}
HEALTH_FAILURES = 3
LAUNCH_TRANSIENT_LIMIT = 3


@dataclasses.dataclass(frozen=True)
class Effect(Json):
    kind: str
    key: str
    payload: dict
    seq: int
    generation: int
    attempts: int
    due: float
    error: str | None
    transient_failures: int


def _id(kind: str, key: str) -> str:
    return f"{kind}:{key}"


class Effects:
    def __init__(self, store: Store):
        self.store = store

    @staticmethod
    def _put(tx: Tx, e: Effect) -> None:
        tx.put("effect", _id(e.kind, e.key), e.to_json(), kind=e.kind, due=e.due, seq=e.seq)

    def enqueue(self, tx: Tx, kind: str, key: str, payload: dict, now: float) -> None:
        row = tx.get("effect", _id(kind, key))
        if row:
            old = Effect.from_json(row)
            e = dataclasses.replace(old, payload=payload, generation=old.generation + 1, attempts=0, due=now,
                                    error=None, transient_failures=0)
        else:
            seq = (tx.kv_get("effect-seq") or 0) + 1
            tx.kv_set("effect-seq", seq)
            e = Effect(kind, key, payload, seq, 0, 0, now, None, 0)
        self._put(tx, e)

    def due(self, kind: str, now: float, limit: int) -> list[Effect]:
        with self.store.tx() as tx:
            where = "kind=? AND due<=?"
            if kind == "delivery":
                where += " AND json_extract(value, '$.payload.await_retry') IS NOT 1"
            rows = tx.select("effect", where, (kind, now), order=f"seq LIMIT {int(limit)}")
        return [Effect.from_json(r) for r in rows]

    def block_delivery(self, tx: Tx, effect: Effect, error: str) -> None:
        current = self._current(tx, effect)
        if current:
            self._put(tx, dataclasses.replace(current, payload=current.payload | {"await_retry": True},
                                              attempts=max(current.attempts, HEALTH_FAILURES), error=error))

    def _current(self, tx: Tx, e: Effect) -> Effect | None:
        row = tx.get("effect", _id(e.kind, e.key))
        if row is None:
            return None
        cur = Effect.from_json(row)
        return cur if cur.generation == e.generation else None

    def done(self, e: Effect) -> None:
        with self.store.tx() as tx:
            if self._current(tx, e):
                tx.delete("effect", _id(e.kind, e.key))

    def failed(self, e: Effect, error: str, now: float, transient: bool = False) -> Literal["give_up"] | None:
        with self.store.tx() as tx:
            cur = self._current(tx, e)
            if cur is None:
                return None
            init, cap = BACKOFF[e.kind]
            attempts = cur.attempts + 1
            transient_failures = cur.transient_failures + (1 if transient else 0)
            self._put(tx, dataclasses.replace(cur, attempts=attempts, error=error,
                                              due=now + min(cap, init * 2 ** (attempts - 1)),
                                              transient_failures=transient_failures))
        if e.kind == "launch" and transient and transient_failures >= LAUNCH_TRANSIENT_LIMIT:
            return "give_up"
        return None

    def later(self, e: Effect, now: float) -> None:
        with self.store.tx() as tx:
            cur = self._current(tx, e)
            if cur:
                self._put(tx, dataclasses.replace(cur, due=now + BACKOFF[e.kind][0]))

    def health(self, kind: str) -> Literal["ok", "error"]:
        with self.store.tx() as tx:
            rows = tx.select("effect", "kind=?", (kind,))
        return "error" if any(r["attempts"] >= HEALTH_FAILURES for r in rows) else "ok"

    def remove(self, tx: Tx, kind: str, key: str) -> None:
        tx.delete("effect", _id(kind, key))
