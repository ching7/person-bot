"""历史补收与话题轮询（spec §5.1，照搬 superagent feishu-loops / poll）。

- 按群补收：每个群一个时间游标，整轮成功才前进到 now - 5 秒。
- 话题轮询：话题回复不出现在群容器里，所以近 14 天活跃的话题、以及有工单订阅的话题都要单独轮询。
  每个话题一个时间游标；thread 容器不支持按时间筛选，按新到旧翻页直到早于游标。
- 单条消息翻译失败只跳过该条；入库失败或接口失败只影响当前群 / 话题，游标不前进。
"""
from __future__ import annotations

import logging

from ..config import ConfigStore
from ..intake import Intake
from ..model import Ticket, TicketState
from ..store import Store, Tx
from .groups import left, remember_chat  # noqa: F401  remember_chat 供旧调用方沿用此处导入
from .api import ApiError, classify
from .translate import from_rest

log = logging.getLogger(__name__)

OVERLAP_S = 5
THREAD_FORGET_S = 14 * 86400


def remember_thread(tx: Tx, thread_key: str, thread_id: str | None, now: float | None = None) -> None:
    """记下话题键对应的飞书 thread_id；带 now 时同时记为「活跃」，供话题轮询使用。"""
    if not thread_id:
        return
    if tx.kv_get(f"feishu-thread:{thread_key}") != thread_id:
        tx.kv_set(f"feishu-thread:{thread_key}", thread_id)
    if now is not None:
        active = tx.kv_get("feishu-threads") or {}
        active[thread_key] = max(now, active.get(thread_key, 0))
        tx.kv_set("feishu-threads", active)
        if tx.kv_get(f"feishu-thread-cursor:{thread_key}") is None:
            tx.kv_set(f"feishu-thread-cursor:{thread_key}", now - OVERLAP_S)


class HistoryPoller:
    name = "history"
    interval_s = 60

    def __init__(self, store: Store, configs: ConfigStore, intake: Intake, api):
        self.store = store
        self.configs = configs
        self.intake = intake
        self.api = api

    def _receive_items(self, items: list[dict], chat_type: str, now: float) -> int:
        """翻译并入库。翻译出错的单条跳过；入库出错向上抛，由调用方决定游标不前进。"""
        config = self.configs.current()
        new = 0
        for item in items:
            if item.get("deleted"):
                continue
            try:
                t = from_rest(item, chat_type, config)
            except Exception:
                log.exception("跳过无法翻译的消息 %s", item.get("message_id"))
                continue
            if t is None:
                continue
            with self.store.tx() as tx:
                remember_thread(tx, t.threads[0], item.get("thread_id"), now)
            if self.intake.receive(t, now) != "duplicate":
                new += 1
        return new

    def _forget_chat(self, chat_id: str, now: float) -> None:
        with self.store.tx() as tx:
            left(tx, chat_id, now, "gone")

    def _record_error(self, where: str, now: float, error: Exception) -> None:
        log.warning("轮询 %s 失败：%s", where, error)
        with self.store.tx() as tx:
            tx.kv_set(f"feishu-poll-error:{where}", {"at": now, "error": str(error)})

    # ---- 按群补收 ----
    def poll_chats(self, now: float) -> int:
        with self.store.tx() as tx:
            chats = tx.kv_get("feishu-chats") or {}
            cursors = {c: tx.kv_get(f"feishu-history:{c}") or now for c in chats}
        new = 0
        for chat_id, chat_type in chats.items():
            try:
                items, token = [], None
                while True:
                    page, token = self.api.list_messages("chat", chat_id, start_time=int(cursors[chat_id]),
                                                         end_time=int(now), sort="ByCreateTimeAsc",
                                                         page_token=token)
                    items += page
                    if not token:
                        break
                new += self._receive_items(items, chat_type, now)
            except ApiError as e:
                if classify(e.code, e.msg) == "gone":  # bot 已不在群里：不再补收，重新进群时由进群事件重新登记
                    log.info("群 %s 已不可达（%s），停止补收", chat_id, e)
                    self._forget_chat(chat_id, now)
                else:
                    self._record_error(chat_id, now, e)
                continue
            except Exception as e:
                self._record_error(chat_id, now, e)
                continue
            with self.store.tx() as tx:
                tx.kv_set(f"feishu-history:{chat_id}", now - OVERLAP_S)
        return new

    # ---- 话题轮询 ----
    def _threads_to_poll(self, now: float) -> list[str]:
        out = []
        with self.store.tx() as tx:
            active = tx.kv_get("feishu-threads") or {}
            out += [k for k, seen in active.items() if seen >= now - THREAD_FORGET_S]
            for (thread,) in tx.db.execute("SELECT id FROM thread WHERE subscribed=1").fetchall():
                if thread in out or not thread.startswith("oc_") or thread.endswith(":joined"):
                    continue
                subs = (tx.get("thread", thread) or {}).get("subscriptions", [])
                tickets = [Ticket.from_json(r) for r in (tx.get("ticket", i) for i in subs) if r]
                if any(t.state == TicketState.open or (t.ended_at or 0) >= now - THREAD_FORGET_S for t in tickets):
                    out.append(thread)
        return [t for t in out if t.startswith("oc_")]

    def _poll_thread(self, thread: str, chat_type: str, now: float) -> int:
        with self.store.tx() as tx:
            omt = tx.kv_get(f"feishu-thread:{thread}")
            since = tx.kv_get(f"feishu-thread-cursor:{thread}")
        if not omt:
            omt = (self.api.get_message(thread.split(":", 1)[1]) or {}).get("thread_id")
            if not omt:
                return 0  # 还没人回复过，没有话题可读
            with self.store.tx() as tx:
                remember_thread(tx, thread, omt)
        if since is None:
            since = now - THREAD_FORGET_S
        fresh, token = [], None
        while True:
            page, token = self.api.list_messages("thread", omt, sort="ByCreateTimeDesc", page_token=token)
            older = False
            for item in page:
                if int(item.get("create_time") or 0) / 1000 < since - OVERLAP_S:
                    older = True
                    break
                fresh.append(item)
            if older or not token:
                break
        new = self._receive_items(list(reversed(fresh)), chat_type, now)
        with self.store.tx() as tx:
            tx.kv_set(f"feishu-thread-cursor:{thread}", now - OVERLAP_S)
        return new

    def poll_threads(self, now: float) -> int:
        with self.store.tx() as tx:
            chats = tx.kv_get("feishu-chats") or {}
        new = 0
        for thread in self._threads_to_poll(now):
            try:
                new += self._poll_thread(thread, chats.get(thread.split(":", 1)[0], "group"), now)
            except Exception as e:
                self._record_error(thread, now, e)
        return new

    def run_once(self, now: float) -> dict[str, int]:
        return {"chats": self.poll_chats(now), "threads": self.poll_threads(now)}


def fill_chat_names(store: Store, api, now: float) -> int:
    """补齐 kv feishu-chat-names 里缺的群名（后台显示用，失败下次再试）。"""
    with store.tx() as tx:
        chats = tx.kv_get("feishu-chats") or {}
        names = tx.kv_get("feishu-chat-names") or {}
    n = 0
    for chat_id, kind in chats.items():
        if kind == "p2p" or chat_id in names:
            continue
        try:
            name = api.chat_name(chat_id)
        except Exception as e:
            log.info("取群名 %s 失败：%s", chat_id, e)
            continue
        if name:
            names[chat_id] = name
            n += 1
    if n:
        with store.tx() as tx:
            tx.kv_set("feishu-chat-names", {**(tx.kv_get("feishu-chat-names") or {}), **names})
    return n


def fill_user_names(store: Store, api, now: float) -> int:
    """从机器人所在的群拉成员名单，存 kv feishu-user-names（open_id → 「姓名 域账号」），后台把 open_id 显示成人。
    每次全量刷新（有人改名、新进群都能跟上）；单个群失败就跳过，沿用旧名字。"""
    with store.tx() as tx:
        chats = tx.kv_get("feishu-chats") or {}
    names: dict[str, str] = {}
    for chat_id, kind in chats.items():
        if kind == "p2p":
            continue
        try:
            names.update(api.chat_members(chat_id))
        except Exception as e:
            log.info("取群成员 %s 失败：%s", chat_id, e)
    if names:
        with store.tx() as tx:
            tx.kv_set("feishu-user-names", {**(tx.kv_get("feishu-user-names") or {}), **names})
    return len(names)
