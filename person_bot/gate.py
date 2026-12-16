"""准入：程序写死、结果确定（spec §5.3）。"""
from .config import Config
from .model import ActorKind, Addressed, Strength, Trigger


def admit(trigger: Trigger, config: Config) -> tuple[Strength, str]:
    if trigger.actor_kind != ActorKind.person:
        return Strength.context, "机器人或系统发的消息"
    if trigger.addressed == Addressed.bot_added:
        if trigger.actor == config.owner_open_id:
            return Strength.explicit, "本人把 bot 拉进群"
        return Strength.filtered, "别人把 bot 拉进群"
    if not config.is_whitelisted(trigger.actor):
        return Strength.filtered, "不在白名单"
    if trigger.chat_type == "group" and config.group(trigger.chat_id).receive == "off":
        return Strength.filtered, "该群已关闭接收"
    if trigger.addressed == Addressed.mention_owner and config.group(trigger.chat_id).receive != "all":
        return Strength.context, "@ 本人没 @ bot，该群仅 @bot 才接"
    if trigger.addressed is not None:
        return Strength.explicit, "白名单里的人找 bot（@ 或私聊）"
    return Strength.context, "白名单里的人，但没找 bot"
