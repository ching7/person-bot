"""飞书长连接：事件 → Trigger → Intake（spec §5.1）。SDK 的 start() 阻塞，且必须在主线程调用。"""
from __future__ import annotations

import json
import logging
import random
import time
from typing import Callable

import lark_oapi as lark
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

from ..config import ConfigStore
from ..intake import Intake
from ..store import Store
from .api import DOMAIN
from .card import VOTE_TAKEN, VOTE_TOAST
from . import groups
from .groups import remember_chat
from .poll import remember_thread
from .translate import from_bot_added, from_event

log = logging.getLogger(__name__)
frames = logging.getLogger("person_bot.feishu.frame")  # 不在限频名单里：每次卡片回调都要留一行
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


def _age(create_time, now: float) -> str:
    """飞书生成这条回调到本机收到隔了多久。create_time 的单位各接口不一（秒、毫秒、微秒），按位数认。"""
    try:
        at = float(create_time)
    except (TypeError, ValueError):
        return "未知"
    while at > 1e11:
        at /= 1000
    return f"{now - at:.1f} 秒"


class _Client(lark.ws.Client):
    """给卡片回调留痕。对方说「点了报超时」时，凭这几行分清三种情况：飞书没把这次点击推过来（一行都没有）；
    推来的不是 event 帧（SDK 对 card 等类型直接丢弃，不应答也不留日志）；到了但处理慢了。"""

    async def _handle_data_frame(self, frame) -> None:
        head = {h.key: h.value for h in frame.headers}
        kind, payload, started = head.get("type"), bytes(frame.payload), time.monotonic()  # super 会把 payload 改成应答
        try:
            header = json.loads(payload).get("header") or {} if head.get("sum") in (None, "", "1") else {}
        except ValueError:
            header = {}
        await super()._handle_data_frame(frame)
        took = time.monotonic() - started
        where = f"message_id={head.get('message_id')} trace_id={head.get('trace_id')}"
        if kind != "event":  # 点击的载荷里没有聊天内容，留下来看格式
            frames.warning("长连接收到 SDK 不处理的 %s 帧 %s 载荷：%s", kind, where, payload[:800].decode("utf-8", "replace"))
        elif header.get("event_type") == "card.action.trigger":
            frames.info("卡片回调帧 %s 飞书生成后 %s收到，处理 %d 毫秒", where, _age(header.get("create_time"), time.time()),
                        took * 1000)
        if took > 1:  # 处理函数是同步的，慢的时候后面的帧（包括只等 3 秒的卡片回调）都得排队
            frames.warning("长连接 %s 帧（%s）处理了 %.1f 秒 %s", kind, header.get("event_type"), took, where)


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

    def on_card_action(self, event: dict) -> dict:
        """结果卡片上的点赞、点踩（card.action.trigger）。飞书只等 3 秒：这里只记一笔并应答，卡片由 CardSync 随后刷新。"""
        e = event.get("event") or {}
        value = (e.get("action") or {}).get("value") or {}
        vote = value.get("vote")
        ok = self.intake.tickets.feedback(str(value.get("card") or ""), (e.get("operator") or {}).get("open_id") or "",
                                          vote, self.clock(), (e.get("context") or {}).get("open_message_id"))
        if not ok:
            return {"toast": {"type": "info", "content": VOTE_TAKEN}}
        return {"toast": {"type": "success" if vote == "up" else "info", "content": random.choice(VOTE_TOAST[vote])}}

    def _wrap_callback(self, fn: Callable[[dict], dict]):
        def handler(data) -> P2CardActionTriggerResponse:
            started = time.monotonic()
            try:
                out = fn(json.loads(lark.JSON.marshal(data)))
            except Exception:
                log.exception("处理卡片回调失败")
                out = {"toast": {"type": "error", "content": "没记上，请稍后再试"}}
            took = time.monotonic() - started
            if took > 1:  # 飞书只等 3 秒，超了对方会看到「目标回调服务超时未响应」
                log.warning("卡片回调处理用了 %.1f 秒", took)
            return P2CardActionTriggerResponse(out)
        return handler

    def _wrap(self, fn: Callable[[dict], str]):
        def handler(data) -> None:
            event = json.loads(lark.JSON.marshal(data))
            try:
                fn(event)
            except Exception:
                log.exception("处理飞书事件失败 event_id=%s", (event.get("header") or {}).get("event_id"))
        return handler

    def dispatcher(self):
        return (lark.EventDispatcherHandler.builder("", "")
                .register_p2_im_message_receive_v1(self._wrap(self.on_message))
                .register_p2_im_chat_member_bot_added_v1(self._wrap(self.on_bot_added))
                .register_p2_im_chat_member_bot_deleted_v1(self._wrap(self.on_bot_deleted))
                .register_p2_im_chat_disbanded_v1(self._wrap(self.on_disbanded))
                .register_p2_card_action_trigger(self._wrap_callback(self.on_card_action))
                .build())

    def start(self) -> None:
        self.client = _Client(self.app_id, self.app_secret, event_handler=self.dispatcher(), domain=self.domain,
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
