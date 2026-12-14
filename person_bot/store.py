"""SQLite 存储：每张表是「主键 + JSON value」，外加少量查询列。"""
from __future__ import annotations

import fcntl
import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

# 表名 → 查询列定义
TABLES: dict[str, str] = {
    "trigger": "at REAL",
    "disposition": "",
    "thread": "active INTEGER DEFAULT 0, subscribed INTEGER DEFAULT 0",
    "ticket": "open INTEGER DEFAULT 0, created_at REAL",
    "decision": "at REAL",
    "effect": "kind TEXT, due REAL, seq INTEGER",
    "outbox": "ticket TEXT, channel TEXT, state TEXT, seq INTEGER",
    "card": "ticket TEXT, state TEXT",
    "config_version": "version INTEGER",
}
INDEXES = [
    "CREATE INDEX IF NOT EXISTS thread_active ON thread(active)",
    "CREATE INDEX IF NOT EXISTS ticket_open ON ticket(open)",
    "CREATE INDEX IF NOT EXISTS effect_due ON effect(kind, due)",
    "CREATE INDEX IF NOT EXISTS outbox_state ON outbox(state)",
]


class StoreLocked(RuntimeError):
    """另一个进程（或对象）已持有该状态目录。"""


class StoreClosed(RuntimeError):
    """存储已关闭（进程退出过程中后台线程仍在调用）。"""


class Tx:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def put(self, table: str, id: str, value: dict, **cols: Any) -> None:
        names = ["id", "value", *cols]
        marks = ",".join("?" * len(names))
        updates = ",".join(f"{n}=excluded.{n}" for n in names[1:])
        self.db.execute(
            f"INSERT INTO {table} ({','.join(names)}) VALUES ({marks}) "
            f"ON CONFLICT(id) DO UPDATE SET {updates}",
            (id, json.dumps(value, ensure_ascii=False), *cols.values()),
        )

    def insert_new(self, table: str, id: str, value: dict, **cols: Any) -> bool:
        names = ["id", "value", *cols]
        cur = self.db.execute(
            f"INSERT OR IGNORE INTO {table} ({','.join(names)}) VALUES ({','.join('?' * len(names))})",
            (id, json.dumps(value, ensure_ascii=False), *cols.values()),
        )
        return cur.rowcount == 1

    def get(self, table: str, id: str) -> dict | None:
        row = self.db.execute(f"SELECT value FROM {table} WHERE id=?", (id,)).fetchone()
        return json.loads(row[0]) if row else None

    def delete(self, table: str, id: str) -> None:
        self.db.execute(f"DELETE FROM {table} WHERE id=?", (id,))

    def select(self, table: str, where: str = "1", params: tuple = (), order: str = "rowid") -> list[dict]:
        rows = self.db.execute(f"SELECT value FROM {table} WHERE {where} ORDER BY {order}", params)
        return [json.loads(r[0]) for r in rows]

    def kv_get(self, k: str) -> Any:
        row = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(row[0]) if row else None

    def kv_set(self, k: str, v: Any) -> None:
        self.db.execute(
            "INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (k, json.dumps(v, ensure_ascii=False)),
        )



class Store:
    def __init__(self, state_dir: Path):
        state_dir = Path(state_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
        self._lock = open(state_dir / "lock", "w")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock.close()
            raise StoreLocked(str(state_dir))
        # 一个连接供多个线程共用：最外层事务期间持有可重入锁，当前事务按线程记录
        self.db = sqlite3.connect(state_dir / "person-bot.db", isolation_level=None, check_same_thread=False)
        self._lock_tx = threading.RLock()
        self._local = threading.local()
        self._closed = False
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        for table, cols in TABLES.items():
            extra = f", {cols}" if cols else ""
            self.db.execute(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, value TEXT NOT NULL{extra})")
        self.db.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
        for sql in INDEXES:
            self.db.execute(sql)

    @contextmanager
    def tx(self) -> Iterator[Tx]:
        """开启事务；在事务里再调用时复用外层事务（由外层统一提交或回滚）。"""
        current = getattr(self._local, "tx", None)
        if current is not None:
            yield current
            return
        with self._lock_tx:
            if self._closed:
                raise StoreClosed()
            tx = Tx(self.db)
            self.db.execute("BEGIN IMMEDIATE")
            self._local.tx = tx
            try:
                yield tx
                self.db.execute("COMMIT")
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                raise
            finally:
                self._local.tx = None

    def close(self) -> None:
        with self._lock_tx:  # 等进行中的事务结束，之后的 tx() 抛 StoreClosed
            if self._closed:
                return
            self._closed = True
            self.db.close()
        fcntl.flock(self._lock, fcntl.LOCK_UN)
        self._lock.close()


# ---- 暂停处理（后台开关，spec §11）：存在 kv 里，重启后仍有效 ----
def is_paused(tx: Tx) -> bool:
    return bool((tx.kv_get("paused") or {}).get("on"))


def set_paused(tx: Tx, on: bool, now: float) -> float:
    """切换暂停；从暂停恢复时返回这次暂停了多少秒（研判中的批次据此顺延），其他情况返回 0。"""
    p = tx.kv_get("paused") or {"on": False, "since": None, "total_s": 0.0}
    took = 0.0
    if on and not p["on"]:
        p.update(on=True, since=now)
    elif not on and p["on"]:
        took = max(0.0, now - (p["since"] or now))
        p.update(on=False, since=None, total_s=p["total_s"] + took)
    tx.kv_set("paused", p)
    return took
