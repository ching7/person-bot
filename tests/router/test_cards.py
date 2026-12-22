import dataclasses

from person_bot.config import Config, Directory, Person
from person_bot.evals import Batch
from person_bot.ids import key
from person_bot.model import ActorKind, Addressed, Attention, Input, Report, ReportState, TicketState, Trigger
from person_bot.router.cards import candidate_card, follow_up_card, policy_card, report_card
from tests.executor.test_workdir import ticket

CFG = Config(whitelist=(Person("王磊", "ou_w"),),
             directories=(Directory("~/work/billing", "code", "计费后端", True),))


def trig(msg="om_1", text="帮忙看下导出错位", actor="ou_w"):
    return Trigger(key("feishu", msg), "feishu", msg, ("oc_g:om_1",), actor, ActorKind.person, Addressed.mention_bot,
                   "oc_g", "group", 1.0, text, {})


def test_candidate_card_fields():
    t = trig()
    card = candidate_card(Batch("ev1", "oc_g:om_1", (t.id,), 3, 1.0), [t], [ticket()], CFG)
    assert card.startswith("[msg:ev1] ")
    for s in ("eval_id=ev1", "规则版本 v3", t.id, "王磊", "mention_bot", "帮忙看下导出错位"):
        assert s in card
    assert "~/work/billing" not in card and "计费后端" not in card   # router 不选目录：卡片不列工作目录


def test_candidate_card_truncates_long_text():
    t = trig(text="字" * 3000)
    card = candidate_card(Batch("ev1", "th", (t.id,), 1, 1.0), [t], [], CFG)
    assert f"pb read {t.id}" in card and card.count("字") <= 1500


def test_candidate_card_lists_existing_tickets():
    card = candidate_card(Batch("ev1", "th", (), 1, 1.0), [], [ticket()], CFG)
    assert "T-0001" in card and "t" in card


def test_candidate_card_points_at_neighbours_of_an_empty_mention():
    """只 @ 了人、没有正文：提示 router 先看前后消息（T-0055 前一条就这样被忽略了）。"""
    empty, normal = trig("om_e", text="@林晓的数字分身 "), trig("om_n")
    with_file = dataclasses.replace(trig("om_f", text="@林晓的数字分身 "), meta={"attachments": [{"kind": "image"}]})
    hint = lambda t: f"pb read {t.id} --around" in candidate_card(Batch("ev1", "th", (t.id,), 1, 1.0), [t], [], CFG)  # noqa: E731
    assert hint(empty) and not hint(normal) and not hint(with_file)


def test_candidate_card_says_when_a_ticket_ended_before_its_worker_read_the_message():
    t = trig("om_late", text="具体的报错可以参考这个")
    unread = Input(key("input", "k", "trigger", t.id), "trigger", t.id, None, 2.0, handed_back=True, owned=True)
    ended = dataclasses.replace(ticket(), inputs=(unread,), state=TicketState.ended)
    card = lambda x: candidate_card(Batch("ev1", "th", (t.id,), 1, 1.0), [t], [x], CFG)  # noqa: E731
    assert "worker 还没读到" in card(ended) and "attach" in card(ended)
    # worker 自己交回的（读过）、工单还开着的，都不是这种情况：不提示挂回去
    handed_back = dataclasses.replace(ended, inputs=(dataclasses.replace(unread, read=True),))
    assert "worker 还没读到" not in card(handed_back) and "worker 还没读到" not in card(ticket())


def test_follow_up_card():
    card = follow_up_card(ticket(), trig("om_9"))
    assert card.startswith(f"[msg:fu-{key('feishu', 'om_9')}] ") and "T-0001" in card and "stop" in card


def test_report_card_with_attention():
    import dataclasses
    tk = dataclasses.replace(ticket(), attention=Attention("a1", "要发版本说明吗？", None))
    card = report_card(tk, Report(ReportState.progress, "查到原因", 2.0, question="要发版本说明吗？"), seq=2)
    assert card.startswith(f"[msg:rp-{tk.id}-2] ") and "要发版本说明吗？" in card and "pb reply" in card


def test_policy_card():
    assert policy_card(5, "白名单移除王磊").startswith("[msg:pol-5] ")
