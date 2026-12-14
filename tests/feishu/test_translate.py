from tests.feishu.fixtures import (CFG, EV_AT_BOT, EV_AT_OWNER, EV_BOT_ADDED, EV_BOT_SELF, EV_IMAGE, EV_P2P, EV_POST,
                                   EV_REPLY_IN_THREAD, EV_SYSTEM_INVITE, OWNER, REST_BOT_REPLY,
                                   REST_SAME_AS_EV_AT_BOT)

from person_bot.feishu.translate import from_bot_added, from_event, from_rest
from person_bot.ids import key
from person_bot.model import ActorKind, Addressed


def test_at_bot_is_mention_bot():
    t = from_event(EV_AT_BOT, CFG)
    assert t.addressed == Addressed.mention_bot and t.threads == ("oc_g1:om_1",) and t.id == key("feishu", "om_1")
    assert t.text == "@林晓的数字分身 测试一下"
    assert t.actor == OWNER and t.actor_kind == ActorKind.person and t.at == 1793952530.891


def test_at_owner_is_mention_owner():
    assert from_event(EV_AT_OWNER, CFG).addressed == Addressed.mention_owner


def test_p2p_is_direct():
    t = from_event(EV_P2P, CFG)
    assert t.addressed == Addressed.direct and t.chat_type == "p2p" and t.threads == ("oc_p:om_p",)


def test_bot_own_message_is_dropped():
    assert from_event(EV_BOT_SELF, CFG) is None and from_rest(REST_BOT_REPLY, "group", CFG) is None


def test_reply_in_thread_uses_root():
    t = from_event(EV_REPLY_IN_THREAD, CFG)
    assert t.threads == ("oc_g1:om_1",) and t.meta["thread_id"] == "omt_1" and t.addressed is None


def test_post_and_image_contents():
    assert from_event(EV_POST, CFG).text == "@林晓的数字分身 看下这个报错\n日志链接"
    assert from_event(EV_POST, CFG).addressed == Addressed.mention_bot
    assert from_event(EV_IMAGE, CFG).text == "[图片]"


def test_system_message_is_system_actor():
    t = from_event(EV_SYSTEM_INVITE, CFG)
    assert t.actor_kind == ActorKind.system and t.text == "[system]"


def test_rest_and_event_give_same_trigger_id():
    a, b = from_event(EV_AT_BOT, CFG), from_rest(REST_SAME_AS_EV_AT_BOT, "group", CFG)
    assert (a.id, a.threads, a.addressed) == (b.id, b.threads, b.addressed)


def test_bot_added():
    t = from_bot_added(EV_BOT_ADDED)
    assert t.addressed == Addressed.bot_added and t.actor == OWNER and t.threads == ("oc_g2:joined",)
    assert t.id == key("feishu-bot-added", "ev_add") and t.meta["chat_name"] == "某某项目群"


def test_null_content_does_not_crash():
    from tests.feishu.fixtures import REST_USER
    assert from_rest(REST_USER | {"body": {"content": "null"}}, "group", CFG).text == ""
