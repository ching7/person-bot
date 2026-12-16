from person_bot.config import OWNER_OPEN_ID, Config, Person
from person_bot.gate import admit
from person_bot.model import ActorKind, Addressed, Strength, Trigger

CFG = Config(whitelist=(Person("林晓", OWNER_OPEN_ID), Person("王磊", "ou_w")))


def t(actor="ou_w", kind=ActorKind.person, addressed=Addressed.mention_bot):
    return Trigger("id", "feishu", "om", ("c:om",), actor, kind, addressed, "c", "group", 1.0, "x", {})


def test_bot_message_is_context():
    assert admit(t(kind=ActorKind.bot), CFG)[0] == Strength.context


def test_bot_added_by_owner_is_explicit():
    assert admit(t(actor=OWNER_OPEN_ID, addressed=Addressed.bot_added), CFG)[0] == Strength.explicit


def test_bot_added_by_other_is_filtered():
    assert admit(t(actor="ou_w", addressed=Addressed.bot_added), CFG)[0] == Strength.filtered


def test_whitelisted_and_addressed_is_explicit():
    assert admit(t(), CFG) == (Strength.explicit, "白名单里的人找 bot（@ 或私聊）")


def test_whitelisted_unaddressed_is_context():
    assert admit(t(addressed=None), CFG)[0] == Strength.context


def test_outsider_is_filtered():
    assert admit(t(actor="ou_x"), CFG) == (Strength.filtered, "不在白名单")


def test_owner_mention_follows_group_receive():
    from person_bot.config import GroupSetting
    assert admit(t(addressed=Addressed.mention_owner), CFG)[0] == Strength.context   # 默认仅 @bot：@本人 不触发
    cfg = Config(whitelist=CFG.whitelist, groups=(GroupSetting("c", receive="all"),))
    assert admit(t(addressed=Addressed.mention_owner), cfg)[0] == Strength.explicit
    assert admit(t(), CFG)[0] == Strength.explicit


def test_group_receive_off_filters_new_requests():
    from person_bot.config import GroupSetting
    cfg = Config(whitelist=CFG.whitelist, groups=(GroupSetting("c", receive="off"),))
    assert admit(t(), cfg) == (Strength.filtered, "该群已关闭接收")
    assert admit(t(actor=OWNER_OPEN_ID, addressed=Addressed.bot_added), cfg)[0] == Strength.explicit  # 进群不受影响
