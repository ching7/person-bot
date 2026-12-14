"""机器人所在的群（事实层）：进群、被移出、群解散、定时对账。

只记事实，存 kv（不进配置、不触发规则版本）：
- `feishu-chats`（chat_id → 类型）照旧是「当前在监听的会话」，补收、成员名刷新读它；
- `feishu-groups`（chat_id → {joined_at, added_by, left_at, left_reason, seen_at}）只记群，退群后保留，后台据此列出。
早于本功能的群只在 `feishu-chats` 里，读的时候补成「在群、进群时间未知」，不写库。
"""
from __future__ import annotations

import logging

from ..store import Store, Tx

log = logging.getLogger(__name__)

RECONCILE_S = 3600


def remember_chat(tx: Tx, chat_id: str, chat_type: str, now: float) -> None:
    """登记一个在监听的会话（群或私聊）；首次见到的不回溯旧历史。"""
    chats = tx.kv_get("feishu-chats") or {}
    if chat_id not in chats:
        tx.kv_set(f"feishu-history:{chat_id}", now)
    if chats.get(chat_id) != chat_type:
        chats[chat_id] = chat_type
        tx.kv_set("feishu-chats", chats)


def _record(groups: dict, chat_id: str) -> dict:
    return groups.get(chat_id) or {"joined_at": None, "added_by": None, "left_at": None, "left_reason": None,
                                   "seen_at": None}


def joined(tx: Tx, chat_id: str, now: float, *, by: str | None = None, name: str | None = None) -> None:
    """机器人进群（事件或对账发现）：开始监听，不回溯旧消息；重新进群清掉退群记录。"""
    remember_chat(tx, chat_id, "group", now)
    gs = tx.kv_get("feishu-groups") or {}
    g = _record(gs, chat_id)
    if g["left_at"] is not None or g["joined_at"] is None:
        g = g | {"joined_at": now, "left_at": None, "left_reason": None}
    if by:
        g["added_by"] = by
    tx.kv_set("feishu-groups", gs | {chat_id: g})
    if name:
        tx.kv_set("feishu-chat-names", (tx.kv_get("feishu-chat-names") or {}) | {chat_id: name})


def left(tx: Tx, chat_id: str, now: float, reason: str) -> None:
    """机器人不在群里了（removed / disbanded / reconcile / gone）：停止补收，保留记录。"""
    chats = tx.kv_get("feishu-chats") or {}
    if chat_id in chats:
        chats.pop(chat_id)
        tx.kv_set("feishu-chats", chats)
    gs = tx.kv_get("feishu-groups") or {}
    g = _record(gs, chat_id)
    if g["left_at"] is None:
        tx.kv_set("feishu-groups", gs | {chat_id: g | {"left_at": now, "left_reason": reason}})


def seen(tx: Tx, chat_id: str, now: float) -> None:
    gs = tx.kv_get("feishu-groups") or {}
    tx.kv_set("feishu-groups", gs | {chat_id: _record(gs, chat_id) | {"seen_at": now}})


def groups(store: Store) -> dict[str, dict]:
    """全部群（含已退出）；早于记录、只在 feishu-chats 里的群补成在群。"""
    with store.tx() as tx:
        gs = dict(tx.kv_get("feishu-groups") or {})
        chats = tx.kv_get("feishu-chats") or {}
    for chat_id, kind in chats.items():
        if kind == "group" and chat_id not in gs:
            gs[chat_id] = _record({}, chat_id)
    return gs


def active_groups(store: Store) -> list[tuple[str, dict]]:
    return [(c, g) for c, g in groups(store).items() if g["left_at"] is None]


class GroupReconciler:
    """每小时用「机器人所在的群」列表对账。整份列表分页全部成功才判断退群，任何失败都不改名单。"""
    name, interval_s = "groups", RECONCILE_S

    def __init__(self, store: Store, api):
        self.store, self.api = store, api

    def run_once(self, now: float) -> dict:
        try:
            listed = {c["chat_id"]: c.get("name") for c in self.api.list_chats()}
        except Exception as e:
            log.warning("群对账失败：%s", e)
            with self.store.tx() as tx:
                tx.kv_set("feishu-groups-reconcile", {"at": now, "ok": False, "error": str(e)})
            return {"ok": False, "error": str(e)}
        known = dict(active_groups(self.store))
        added = [c for c in listed if c not in known]
        gone = [c for c in known if c not in listed]
        with self.store.tx() as tx:
            gs = tx.kv_get("feishu-groups") or {}
            for chat_id, g in known.items():
                if chat_id not in gs and chat_id in listed:   # 早于记录的群：落一条记录
                    gs[chat_id] = g
            tx.kv_set("feishu-groups", gs)
            for chat_id in added:
                joined(tx, chat_id, now)
            for chat_id in gone:
                left(tx, chat_id, now, "reconcile")
            names = {c: n for c, n in listed.items() if n}
            if names:
                tx.kv_set("feishu-chat-names", (tx.kv_get("feishu-chat-names") or {}) | names)
            result = {"ok": True, "count": len(listed), "added": added, "left": gone}
            tx.kv_set("feishu-groups-reconcile", {"at": now} | result)
        if added or gone:
            log.info("群对账：新增 %s，退出 %s", added, gone)
        return result
