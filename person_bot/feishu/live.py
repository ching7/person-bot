"""飞书长连接：事件 → Trigger → Intake（spec §5.1）。SDK 的 start() 阻塞，且必须在主线程调用。"""
from __future__ import annotations

import json
import logging
import time
from typing import Callable

import lark_oapi as lark

from ..config import ConfigStore
from ..intake import Intake
from ..store import Store
from .api import DOMAIN
from . import groups
from .groups import remember_chat
from .poll import remember_thread
from .translate import from_bot_added, from_event

log = logging.getLogger(__name__)
DISCONNECT_LIMIT_S = 300


class ConnectionState:
    """长连接状态，供看门狗判断「进程活着但收不到消息」。"""

    def __init__(self, now: float):
        self.lost_at: float | None = None

    def lost(self, now: float) -> None:
        if self.lost_at is None:
            self.lost_at = now

    def restored(self) -> None:
        self.lost_at = None

    def healthy(self, now: float, limit: float = DISCONNECT_LIMIT_S) -> bool:
        return self.lost_at is None or now - self.lost_at <= limit


class LiveFeed:
    def __init__(self, store: Store, configs: ConfigStore, intake: Intake, app_id: str, app_secret: str,
                 domain: str = DOMAIN, clock: Callable[[], float] = time.time):
        self.store = store
        self.configs = configs
        self.intake = intake
        self.app_id = app_id
        self.app_secret = app_secret
        self.domain = domain
        self.clock = clock
        self.state = ConnectionState(clock())
        self.client = None

    def on_message(self, event: dict) -> str:
        now = self.clock()
        m = event["event"]["message"]
        with self.store.tx() as tx:
            remember_chat(tx, m["chat_id"], m.get("chat_type") or "group", now)
            if (m.get("chat_type") or "group") == "group":
                groups.seen(tx, m["chat_id"], now)
            remember_thread(tx, f"{m['chat_id']}:{m.get('root_id') or m['message_id']}", m.get("thread_id"), now)
        t = from_event(event, self.configs.current())
        return "dropped" if t is None else self.intake.receive(t, now)

    def on_bot_added(self, event: dict) -> str:
        now = self.clock()
        ev = event["event"]
        chat_id = ev["chat_id"]
        with self.store.tx() as tx:
            groups.joined(tx, chat_id, now, by=(ev.get("operator_id") or {}).get("open_id"), name=ev.get("name"))
            tx.kv_set(f"feishu-history:{chat_id}", now)  # 重新进群：不补收离群期间的旧消息
        return self.intake.receive(from_bot_added(event), now)

    def on_bot_deleted(self, event: dict) -> str:
        with self.store.tx() as tx:
            groups.left(tx, event["event"]["chat_id"], self.clock(), "removed")
        return "left"

    def on_disbanded(self, event: dict) -> str:
        with self.store.tx() as tx:
            groups.left(tx, event["event"]["chat_id"], self.clock(), "disbanded")
        return "left"

    def _wrap(self, fn: Callable[[dict], str]):
        def handler(data) -> None:
            event = json.loads(lark.JSON.marshal(data))
            try:
                fn(event)
            except Exception:
                log.exception("处理飞书事件失败 event_id=%s", (event.get("header") or {}).get("event_id"))
        return handler

    def start(self) -> None:
        handler = (lark.EventDispatcherHandler.builder("", "")
                   .register_p2_im_message_receive_v1(self._wrap(self.on_message))
                   .register_p2_im_chat_member_bot_added_v1(self._wrap(self.on_bot_added))
                   .register_p2_im_chat_member_bot_deleted_v1(self._wrap(self.on_bot_deleted))
                   .register_p2_im_chat_disbanded_v1(self._wrap(self.on_disbanded))
                   .build())
        self.client = lark.ws.Client(self.app_id, self.app_secret, event_handler=handler, domain=self.domain,
                                     log_level=lark.LogLevel.INFO)

        def reconnecting() -> None:
            log.warning("飞书长连接断开，重连中")
            self.state.lost(self.clock())

        def reconnected() -> None:
            log.info("飞书长连接已恢复")
            self.state.restored()
        self.client.on_reconnecting = reconnecting
        self.client.on_reconnected = reconnected
        self.client.start()

    def check(self) -> bool:
        """看门狗：SDK 内部连接对象为空即视为断开（依赖 lark-oapi 私有属性 _conn）。"""
        now = self.clock()
        if self.client is not None and getattr(self.client, "_conn", None) is None:
            self.state.lost(now)
        elif self.client is not None:
            self.state.restored()
        return self.state.healthy(now)
