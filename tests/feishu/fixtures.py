"""脱敏后的飞书样例。字段形状取自 2026-11-06 实测收到的事件与 REST 结果。"""
import json

from person_bot.config import Config

CFG = Config()
BOT = CFG.bot_open_id
OWNER = CFG.owner_open_id
APP = CFG.bot_app_id


def _event(message: dict, sender_open_id: str = OWNER, sender_type: str = "user", event_id: str = "ev_1") -> dict:
    base = {"message_id": "om_1", "create_time": "1793952530891", "chat_id": "oc_g1", "chat_type": "group",
            "message_type": "text", "content": json.dumps({"text": "hi"}), "mentions": None,
            "root_id": None, "parent_id": None, "thread_id": None}
    return {"schema": "2.0",
            "header": {"event_id": event_id, "create_time": "1793952531034", "event_type": "im.message.receive_v1",
                       "app_id": APP},
            "event": {"sender": {"sender_id": {"open_id": sender_open_id, "user_id": "u"}, "sender_type": sender_type},
                      "message": base | message}}


def _mention(key: str, open_id: str, name: str) -> dict:
    return {"key": key, "id": {"open_id": open_id, "user_id": ""}, "name": name}


EV_AT_BOT = _event({"content": json.dumps({"text": "@_user_1 测试一下"}, ensure_ascii=False),
                    "mentions": [_mention("@_user_1", BOT, "林晓的数字分身")]})
EV_AT_OWNER = _event({"message_id": "om_3", "content": json.dumps({"text": "@_user_1 测试2"}, ensure_ascii=False),
                      "mentions": [_mention("@_user_1", OWNER, "林晓")]}, sender_open_id="ou_x")
EV_P2P = _event({"message_id": "om_p", "chat_id": "oc_p", "chat_type": "p2p",
                 "content": json.dumps({"text": "测试3"}, ensure_ascii=False)})
EV_BOT_SELF = _event({"message_id": "om_b"}, sender_open_id=BOT, sender_type="app")
EV_SYSTEM_INVITE = _event({"message_id": "om_s", "message_type": "system",
                           "content": json.dumps({"template": "{from_user} invited {to_chatters}"})},
                          sender_open_id="ou_y")
EV_POST = _event({"message_id": "om_post", "message_type": "post", "content": json.dumps({
    "title": "", "content": [[{"tag": "at", "user_id": "@_user_1", "user_name": "林晓的数字分身"},
                              {"tag": "text", "text": " 看下这个报错"}],
                             [{"tag": "a", "text": "日志链接", "href": "https://x"}]]}, ensure_ascii=False),
    "mentions": [_mention("@_user_1", BOT, "林晓的数字分身")]})
EV_IMAGE = _event({"message_id": "om_img", "message_type": "image", "content": json.dumps({"image_key": "img_1"})})
EV_REPLY_IN_THREAD = _event({"message_id": "om_2", "root_id": "om_1", "parent_id": "om_1", "thread_id": "omt_1",
                             "content": json.dumps({"text": "补充一下日志"}, ensure_ascii=False)}, event_id="ev_2")
EV_BOT_ADDED = {"schema": "2.0",
                "header": {"event_id": "ev_add", "create_time": "1793952600000",
                           "event_type": "im.chat.member.bot.added_v1", "app_id": APP},
                "event": {"chat_id": "oc_g2", "operator_id": {"open_id": OWNER, "user_id": "u"},
                          "external": False, "name": "某某项目群"}}

REST_USER = {"message_id": "om_r1", "root_id": None, "parent_id": None, "thread_id": None, "chat_id": "oc_g1",
             "msg_type": "text", "create_time": "1793952700000",
             "sender": {"id": "ou_x", "id_type": "open_id", "sender_type": "user"},
             "body": {"content": json.dumps({"text": "@_user_1 帮忙看下"}, ensure_ascii=False)},
             "mentions": [{"key": "@_user_1", "id": BOT, "id_type": "open_id", "name": "林晓的数字分身"}]}
REST_SAME_AS_EV_AT_BOT = REST_USER | {"message_id": "om_1", "sender": {"id": OWNER, "id_type": "open_id",
                                                                     "sender_type": "user"}}
REST_BOT_REPLY = {"message_id": "om_r2", "root_id": "om_1", "parent_id": "om_1", "thread_id": "omt_1",
                  "chat_id": "oc_g1", "msg_type": "text", "create_time": "1793952800000",
                  "sender": {"id": APP, "id_type": "app_id", "sender_type": "app"},
                  "body": {"content": json.dumps({"text": "收到"}, ensure_ascii=False)}}
REST_THREAD_HUMAN = {"message_id": "om_r3", "root_id": "om_1", "parent_id": "om_1", "thread_id": "omt_1",
                     "chat_id": "oc_g1", "msg_type": "text", "create_time": "1793952900000",
                     "sender": {"id": OWNER, "id_type": "open_id", "sender_type": "user"},
                     "body": {"content": json.dumps({"text": "再补充一点"}, ensure_ascii=False)}}
