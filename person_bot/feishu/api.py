"""lark-oapi 薄封装：返回普通 dict，集中做错误分类（spec §8）。"""
from __future__ import annotations

import dataclasses
import json
import os
from typing import Literal

import lark_oapi as lark
from lark_oapi.api.im.v1 import (CreateMessageRequest, CreateMessageRequestBody, GetMessageRequest,
                                 ListMessageRequest, ReplyMessageRequest, ReplyMessageRequestBody)
from lark_oapi.api.cardkit.v1 import (Card, ContentCardElementRequest, ContentCardElementRequestBody,
                                      CreateCardRequest, CreateCardRequestBody, SettingsCardRequest,
                                      SettingsCardRequestBody, UpdateCardRequest, UpdateCardRequestBody)

DOMAIN = "https://open.feishu.cn"
GONE_CODES = {230011, 230002, 99992354}
SEQ_CONFLICT = 300317  # CardKit：sequence 没有比上一次大


def classify(code: int, msg: str) -> Literal["ok", "gone", "retry"]:
    if code == 0:
        return "ok"
    if code in GONE_CODES or (230000 <= code < 231000 and "not found" in (msg or "").lower()):
        return "gone"
    return "retry"


@dataclasses.dataclass(frozen=True)
class Sent:
    ok: bool
    gone: bool
    code: int
    msg: str
    message_id: str | None

    @classmethod
    def of(cls, code: int, msg: str, message_id: str | None) -> "Sent":
        kind = classify(code, msg)
        return cls(kind == "ok", kind == "gone", code, msg, message_id)


class ApiError(RuntimeError):
    def __init__(self, code: int, msg: str):
        super().__init__(f"{code} {msg}")
        self.code = code
        self.msg = msg


def _dict(obj) -> dict:
    return json.loads(lark.JSON.marshal(obj))


def _text(text: str) -> str:
    return json.dumps({"text": text}, ensure_ascii=False)


class FeishuApi:
    def __init__(self, app_id: str, app_secret: str, domain: str = DOMAIN):
        self.client = (lark.Client.builder().app_id(app_id).app_secret(app_secret).domain(domain)
                       .log_level(lark.LogLevel.WARNING).build())

    def reply(self, message_id: str, text: str, uuid: str, in_thread: bool = True) -> Sent:
        body = (ReplyMessageRequestBody.builder().content(_text(text)).msg_type("text")
                .reply_in_thread(in_thread).uuid(uuid).build())
        try:
            r = self.client.im.v1.message.reply(
                ReplyMessageRequest.builder().message_id(message_id).request_body(body).build())
        except Exception as e:  # 网络层异常一律可重试
            return Sent(False, False, -1, str(e), None)
        return Sent.of(r.code, r.msg, r.data.message_id if r.success() and r.data else None)

    def create(self, chat_id: str, text: str, uuid: str) -> Sent:
        return self._create("chat_id", chat_id, text, uuid)

    def send_to_user(self, open_id: str, text: str, uuid: str) -> Sent:
        """按 open_id 私聊某人（不需要先有会话）。"""
        return self._create("open_id", open_id, text, uuid)

    def _create(self, id_type: str, receive_id: str, text: str, uuid: str) -> Sent:
        body = (CreateMessageRequestBody.builder().receive_id(receive_id).content(_text(text)).msg_type("text")
                .uuid(uuid).build())
        try:
            r = self.client.im.v1.message.create(
                CreateMessageRequest.builder().receive_id_type(id_type).request_body(body).build())
        except Exception as e:
            return Sent(False, False, -1, str(e), None)
        return Sent.of(r.code, r.msg, r.data.message_id if r.success() and r.data else None)

    def send_file(self, reply_to: str, path, uuid: str) -> Sent:
        """机器人身份把本地文件作为文件消息回复到某条消息（先上传拿 file_key，再回复）。单文件上限 30 MB。"""
        from lark_oapi.api.im.v1 import CreateFileRequest, CreateFileRequestBody
        try:
            with open(path, "rb") as f:
                up = self.client.im.v1.file.create(CreateFileRequest.builder().request_body(
                    CreateFileRequestBody.builder().file_type("stream").file_name(os.path.basename(str(path)))
                    .file(f).build()).build())
            if not up.success() or not up.data:
                return Sent.of(up.code, up.msg, None)
            body = (ReplyMessageRequestBody.builder().content(json.dumps({"file_key": up.data.file_key}))
                    .msg_type("file").reply_in_thread(False).uuid(uuid).build())
            r = self.client.im.v1.message.reply(
                ReplyMessageRequest.builder().message_id(reply_to).request_body(body).build())
        except Exception as e:  # 网络层异常一律可重试
            return Sent(False, False, -1, str(e), None)
        return Sent.of(r.code, r.msg, r.data.message_id if r.success() and r.data else None)

    # ---- CardKit 卡片（流式卡片设计 §4.4）----
    @staticmethod
    def _call(fn, req, field: str | None = None) -> Sent:
        try:
            r = fn(req)
        except Exception as e:  # 网络层异常一律可重试
            return Sent(False, False, -1, str(e), None)
        value = getattr(r.data, field, None) if field and r.success() and r.data else None
        return Sent.of(r.code, r.msg, value)

    def card_create(self, card: dict) -> Sent:
        """建卡片实体；成功时 Sent.message_id 放 card_id。"""
        body = CreateCardRequestBody.builder().type("card_json").data(json.dumps(card, ensure_ascii=False)).build()
        return self._call(self.client.cardkit.v1.card.create, CreateCardRequest.builder().request_body(body).build(),
                          "card_id")

    def card_send(self, card_id: str, *, reply_to: str | None, chat_id: str | None, open_id: str | None,
                  uuid: str) -> Sent:
        content = json.dumps({"type": "card", "data": {"card_id": card_id}})
        if reply_to:
            body = (ReplyMessageRequestBody.builder().content(content).msg_type("interactive").reply_in_thread(True)
                    .uuid(uuid).build())
            return self._call(self.client.im.v1.message.reply,
                              ReplyMessageRequest.builder().message_id(reply_to).request_body(body).build(),
                              "message_id")
        id_type, receive_id = ("chat_id", chat_id) if chat_id else ("open_id", open_id)
        body = (CreateMessageRequestBody.builder().receive_id(receive_id).content(content).msg_type("interactive")
                .uuid(uuid).build())
        return self._call(self.client.im.v1.message.create,
                          CreateMessageRequest.builder().receive_id_type(id_type).request_body(body).build(),
                          "message_id")

    def card_update(self, card_id: str, card: dict, seq: int) -> Sent:
        c = Card.builder().type("card_json").data(json.dumps(card, ensure_ascii=False)).build()
        body = UpdateCardRequestBody.builder().card(c).sequence(seq).build()
        return self._call(self.client.cardkit.v1.card.update,
                          UpdateCardRequest.builder().card_id(card_id).request_body(body).build())

    def card_streaming(self, card_id: str, on: bool, seq: int) -> Sent:
        body = (SettingsCardRequestBody.builder().settings(json.dumps({"config": {"streaming_mode": on}}))
                .sequence(seq).build())
        return self._call(self.client.cardkit.v1.card.settings,
                          SettingsCardRequest.builder().card_id(card_id).request_body(body).build())

    def card_text(self, card_id: str, element_id: str, text: str, seq: int) -> Sent:
        body = ContentCardElementRequestBody.builder().content(text).sequence(seq).build()
        return self._call(self.client.cardkit.v1.card_element.content,
                          ContentCardElementRequest.builder().card_id(card_id).element_id(element_id)
                          .request_body(body).build())

    def list_messages(self, container_type: Literal["chat", "thread"], container_id: str, *,
                      start_time: int | None = None, end_time: int | None = None,
                      sort: Literal["ByCreateTimeAsc", "ByCreateTimeDesc"] = "ByCreateTimeAsc",
                      page_token: str | None = None, page_size: int = 50) -> tuple[list[dict], str | None]:
        b = (ListMessageRequest.builder().container_id_type(container_type).container_id(container_id)
             .sort_type(sort).page_size(page_size))
        if start_time is not None:
            b = b.start_time(str(start_time))
        if end_time is not None:
            b = b.end_time(str(end_time))
        if page_token:
            b = b.page_token(page_token)
        try:
            r = self.client.im.v1.message.list(b.build())
        except Exception as e:
            raise ApiError(-1, str(e)) from e
        if not r.success():
            raise ApiError(r.code, r.msg)
        items = [_dict(i) for i in (r.data.items or [])]
        return items, (r.data.page_token if r.data.has_more else None)

    def get_message(self, message_id: str) -> dict | None:
        try:
            r = self.client.im.v1.message.get(GetMessageRequest.builder().message_id(message_id).build())
        except Exception as e:
            raise ApiError(-1, str(e)) from e
        if not r.success():
            if classify(r.code, r.msg) == "gone":
                return None
            raise ApiError(r.code, r.msg)
        items = r.data.items or []
        return _dict(items[0]) if items else None

    def chat_name(self, chat_id: str) -> str | None:
        """群名（后台对话摘要显示用）；群不可达时返回 None。"""
        from lark_oapi.api.im.v1 import GetChatRequest
        try:
            r = self.client.im.v1.chat.get(GetChatRequest.builder().chat_id(chat_id).build())
        except Exception as e:
            raise ApiError(-1, str(e)) from e
        if not r.success():
            if classify(r.code, r.msg) == "gone":
                return None
            raise ApiError(r.code, r.msg)
        return getattr(r.data, "name", None)

    def download_resource(self, message_id: str, key: str, kind: str) -> bytes:
        """消息里的图片或文件（kind 为 image / file），机器人身份；机器人须在该群。"""
        from lark_oapi.api.im.v1 import GetMessageResourceRequest
        try:
            r = self.client.im.v1.message_resource.get(
                GetMessageResourceRequest.builder().message_id(message_id).file_key(key).type(kind).build())
        except Exception as e:
            raise ApiError(-1, str(e)) from e
        if not r.success():
            raise ApiError(r.code, r.msg)
        return r.file.read()

    def list_chats(self) -> list[dict]:
        """机器人所在的全部群（分页取完）：[{chat_id, name}]。任何一页失败都抛错，调用方据此放弃整轮对账。"""
        from lark_oapi.api.im.v1 import ListChatRequest
        out: list[dict] = []
        token = None
        while True:
            b = ListChatRequest.builder().page_size(100)
            if token:
                b = b.page_token(token)
            try:
                r = self.client.im.v1.chat.list(b.build())
            except Exception as e:
                raise ApiError(-1, str(e)) from e
            if not r.success():
                raise ApiError(r.code, r.msg)
            out += [{"chat_id": c.chat_id, "name": c.name} for c in (r.data.items or [])]
            if not r.data.has_more:
                return out
            token = r.data.page_token

    def chat_members(self, chat_id: str) -> dict[str, str]:
        """群成员 open_id → 显示名。本租户显示名是「姓名 域账号」（如「周航 hangzhou1」）；机器人查不了通讯录，只能从群里拿。"""
        from lark_oapi.api.im.v1 import GetChatMembersRequest
        out: dict[str, str] = {}
        token = None
        while True:
            b = GetChatMembersRequest.builder().chat_id(chat_id).member_id_type("open_id").page_size(100)
            if token:
                b = b.page_token(token)
            try:
                r = self.client.im.v1.chat_members.get(b.build())
            except Exception as e:
                raise ApiError(-1, str(e)) from e
            if not r.success():
                if classify(r.code, r.msg) == "gone":
                    return out
                raise ApiError(r.code, r.msg)
            out.update({i.member_id: i.name for i in (r.data.items or []) if i.member_id and i.name})
            if not r.data.has_more or not r.data.page_token:
                return out
            token = r.data.page_token
