"""飞书事件 / REST 消息 → Trigger（spec §5.1、§5.2）。纯函数，不做 IO。"""
from __future__ import annotations

import json
import re

from ..config import Config
from ..ids import key
from ..model import ActorKind, Addressed, Trigger


def _mention_open_id(m: dict) -> str | None:
    """事件里 mention.id 是 {"open_id": ...}，REST 里是字符串。"""
    i = m.get("id")
    return i.get("open_id") if isinstance(i, dict) else i


LABEL = {"image": "图片", "file": "文件", "media": "视频", "audio": "语音"}


def attachments_of(message_type: str, content: str | None) -> list[dict]:
    """消息里的附件标识（图片、文件、视频、语音，含富文本里夹的图片）。下载由 feishu/attachments.py 在交给 worker 前做。"""
    try:
        body = json.loads(content or "{}")
    except json.JSONDecodeError:
        return []
    if not isinstance(body, dict):
        return []
    if message_type == "image" and body.get("image_key"):
        return [{"kind": "image", "key": body["image_key"], "name": None}]
    if message_type in ("file", "media", "audio") and body.get("file_key"):
        return [{"kind": message_type, "key": body["file_key"], "name": body.get("file_name")}]
    if message_type == "post":
        out = []
        for para in body.get("content") or []:
            for node in para if isinstance(para, list) else []:
                if node.get("tag") == "img" and node.get("image_key"):
                    out.append({"kind": "image", "key": node["image_key"], "name": None})
                elif node.get("tag") == "media" and node.get("file_key"):
                    out.append({"kind": "media", "key": node["file_key"], "name": node.get("file_name")})
        return out
    return []


def _text(message_type: str, content: str | None, mentions: list[dict]) -> str:
    if message_type == "system":
        return "[system]"
    try:
        body = json.loads(content or "{}")
    except json.JSONDecodeError:
        return f"[{message_type}]"
    if not isinstance(body, dict):
        body = {}
    names = {m.get("key"): m.get("name") for m in mentions}
    if message_type == "text":
        return re.sub(r"@_user_\d+", lambda x: f"@{names.get(x.group(0), x.group(0))}", body.get("text", ""))
    if message_type == "post":
        lines = []
        for para in body.get("content") or []:
            parts = []
            for node in para:
                tag = node.get("tag")
                if tag in ("text", "a"):
                    parts.append(node.get("text", ""))
                elif tag == "at":
                    parts.append(f"@{node.get('user_name') or names.get(node.get('user_id'), '')}")
                elif tag == "img":
                    parts.append("[图片]")
                elif tag == "media":
                    parts.append("[视频]")
            lines.append("".join(parts))
        title = body.get("title")
        return "\n".join(([title] if title else []) + lines)
    if message_type in LABEL:
        name = body.get("file_name")
        return f"[{LABEL[message_type]}{' ' + name if name else ''}]"
    return f"[{message_type}]"


def _build(*, message_id: str, root_id: str | None, chat_id: str, chat_type: str, message_type: str,
           content: str | None, mentions: list[dict], sender_id: str, sender_type: str, create_time: str,
           thread_id: str | None, parent_id: str | None, config: Config) -> Trigger | None:
    if sender_id in (config.bot_open_id, config.bot_app_id):
        return None
    if message_type == "system":
        actor_kind = ActorKind.system
    elif sender_type == "app":
        actor_kind = ActorKind.bot
    else:
        actor_kind = ActorKind.person
    ids = {_mention_open_id(m) for m in mentions}
    if chat_type == "p2p":
        addressed = Addressed.direct
    elif config.bot_open_id in ids:
        addressed = Addressed.mention_bot
    elif config.owner_open_id in ids:
        addressed = Addressed.mention_owner
    else:
        addressed = None
    return Trigger(
        id=key("feishu", message_id), source="feishu", source_ref=message_id,
        threads=(f"{chat_id}:{root_id or message_id}",), actor=sender_id, actor_kind=actor_kind,
        addressed=addressed, chat_id=chat_id, chat_type=chat_type, at=int(create_time) / 1000,
        text=_text(message_type, content, mentions),
        meta={"message_type": message_type, "thread_id": thread_id, "parent_id": parent_id, "chat_type": chat_type,
              "mentioned_ids": sorted(i for i in ids if isinstance(i, str) and i),
              "attachments": attachments_of(message_type, content)},
    )


def from_event(event: dict, config: Config) -> Trigger | None:
    ev = event["event"]
    m, s = ev["message"], ev["sender"]
    return _build(message_id=m["message_id"], root_id=m.get("root_id"), chat_id=m["chat_id"],
                  chat_type=m.get("chat_type") or "group", message_type=m.get("message_type") or "text",
                  content=m.get("content"), mentions=m.get("mentions") or [],
                  sender_id=(s.get("sender_id") or {}).get("open_id") or "", sender_type=s.get("sender_type") or "",
                  create_time=m["create_time"], thread_id=m.get("thread_id"), parent_id=m.get("parent_id"),
                  config=config)


def from_rest(item: dict, chat_type: str, config: Config) -> Trigger | None:
    s = item.get("sender") or {}
    return _build(message_id=item["message_id"], root_id=item.get("root_id"), chat_id=item["chat_id"],
                  chat_type=chat_type, message_type=item.get("msg_type") or "text",
                  content=(item.get("body") or {}).get("content"), mentions=item.get("mentions") or [],
                  sender_id=s.get("id") or "", sender_type=s.get("sender_type") or "",
                  create_time=item["create_time"], thread_id=item.get("thread_id"), parent_id=item.get("parent_id"),
                  config=config)


def from_bot_added(event: dict) -> Trigger:
    h, ev = event["header"], event["event"]
    chat_id = ev["chat_id"]
    return Trigger(
        id=key("feishu-bot-added", h["event_id"]), source="feishu", source_ref=h["event_id"],
        threads=(f"{chat_id}:joined",), actor=(ev.get("operator_id") or {}).get("open_id") or "",
        actor_kind=ActorKind.person, addressed=Addressed.bot_added, chat_id=chat_id, chat_type="group",
        at=int(h["create_time"]) / 1000, text=None, meta={"chat_name": ev.get("name")},
    )
