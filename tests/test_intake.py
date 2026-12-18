from conftest import ME, get_trigger, pending, ticket, trig

from person_bot.config import OWNER_OPEN_ID
from person_bot.model import Addressed


def test_same_message_twice_is_one_trigger(intake):
    t = trig("om_1", addressed=Addressed.mention_bot)
    assert intake.receive(t, now=1.0) == "queued"
    assert intake.receive(t, now=2.0) == "duplicate"
    assert pending(intake, t.threads[0]) == [t.id]


def test_follow_up_on_ticket_thread_skips_eval(intake, fake_tickets):
    fake_tickets.live["c:om_root"] = [ticket("k1")]
    assert intake.receive(trig("om_2", thread="c:om_root"), now=1.0) == "delivered"
    assert fake_tickets.delivered == [("k1", "om_2", True)]
    assert pending(intake, "c:om_root") == []


def test_outsider_message_is_context_only_and_filtered(intake, fake_tickets):
    fake_tickets.live["c:om_root"] = [ticket("k1")]
    t = trig("om_3", actor="ou_other", thread="c:om_root", addressed=Addressed.mention_bot)
    assert intake.receive(t, now=1.0) == "filtered"
    assert fake_tickets.delivered == [("k1", "om_3", False)]


def test_dm_continuation_within_window(intake, fake_tickets):
    fake_tickets.dm[ME] = ticket("k2")
    assert intake.receive(trig("om_4", chat_type="p2p", addressed=Addressed.direct), now=1.0) == "delivered"
    assert fake_tickets.subscribed == [("k2", "p2p_chat:om_4")]
    assert fake_tickets.delivered == [("k2", "om_4", True)]


def test_bot_added_never_starts_or_continues_work(intake, fake_tickets):
    fake_tickets.live["g1:joined"] = [ticket("k1")]
    for n, actor in enumerate((OWNER_OPEN_ID, OWNER_OPEN_ID, ME, "other"), 1):
        event = trig(f"ev_{n}", actor=actor, addressed=Addressed.bot_added, chat="g1", thread="g1:joined")
        assert intake.receive(event, now=n) == "filtered"
    assert pending(intake, "g1:joined") == []
    assert not fake_tickets.delivered and not fake_tickets.resumed
    with intake.store.tx() as tx:
        assert not tx.select("card") and not tx.select("outbox")
        assert tx.kv_get("summary-joined:g1") is None
    request = trig("om_summary", actor=ME, addressed=Addressed.mention_bot, chat="g1", text="请总结今天的讨论")
    assert intake.receive(request, now=5) == "queued"


def test_purge_text_keeps_summary_fields(intake):
    intake.receive(trig("om_old", addressed=Addressed.mention_bot, at=0.0), now=0.0)
    assert intake.purge_text(now=7 * 86400 + 1) == 1
    row = get_trigger(intake, "om_old")
    assert row["text"] is None and row["actor"] == ME


def test_resume_rejected_falls_back_to_gate(intake, fake_tickets):
    fake_tickets.ended["c:om_root"] = [ticket("k3")]
    fake_tickets.resume_ok = False
    assert intake.receive(trig("om_5", thread="c:om_root", addressed=Addressed.mention_bot), now=1.0) == "queued"
    assert fake_tickets.resumed == ["k3"]


def test_unaddressed_group_reply_on_ended_ticket_goes_to_router(intake, fake_tickets):
    # 引用 bot 的结果卡片对同事说话：没 @ bot，不直接恢复，交 router 判断是不是追问
    fake_tickets.ended["c:om_root"] = [ticket("k3")]
    for i, addressed in enumerate((None, Addressed.mention_owner)):
        t = trig(f"om_q{i}", thread="c:om_root", addressed=addressed)
        assert intake.receive(t, now=1.0) == "queued"
        assert t.id in pending(intake, "c:om_root")
    assert fake_tickets.resumed == []


def test_mention_bot_on_ended_ticket_resumes_directly(intake, fake_tickets):
    fake_tickets.ended["c:om_root"] = [ticket("k3")]
    assert intake.receive(trig("om_6", thread="c:om_root", addressed=Addressed.mention_bot), now=1.0) == "resumed"
    assert fake_tickets.resumed == ["k3"] and pending(intake, "c:om_root") == []


def test_reply_to_direct_card_keeps_original_ticket(intake, fake_tickets):
    from dataclasses import replace
    fake_tickets.live["oc_g:om_root"] = [ticket("k1")]
    with intake.store.tx() as tx:
        tx.kv_set("feishu-reply-thread:om_card", "oc_g:om_root")
    t = replace(trig("om_follow", chat="oc_g", thread="oc_g:om_card"), meta={"parent_id": "om_card"})
    assert intake.receive(t, now=1.0) == "delivered"
    assert fake_tickets.delivered == [("k1", "om_follow", True)]
    assert get_trigger(intake, "om_follow")["threads"] == ["oc_g:om_root"]


def test_reply_mapping_never_crosses_chats(intake, fake_tickets):
    fake_tickets.live["oc_other:om_root"] = [ticket("k1")]
    with intake.store.tx() as tx:
        tx.kv_set("feishu-reply-thread:om_card", "oc_other:om_root")
    intake.receive(trig("om_follow", chat="oc_g", thread="oc_g:om_card"), now=1.0)
    assert fake_tickets.delivered == []


# ---- 没有权限的人 @ bot：@ 他并 @ 林晓加白名单 ----

def test_outsider_mention_gets_notice_and_pings_owner(intake, fake_tickets):
    t = trig("om_d1", actor="ou_x", addressed=Addressed.mention_bot, chat="oc_g", at=100.0)
    assert intake.receive(t, now=101.0) == "filtered"
    [row] = fake_tickets.outbox.queued
    assert row["channel"] == "oc_g" and row["ticket_id"] is None and row["purpose"] == "notice"
    assert '<at user_id="ou_x">' in row["text"] and f'<at user_id="{OWNER_OPEN_ID}">' in row["text"]


def test_outsider_notice_throttled_per_person_and_chat(intake, fake_tickets):
    intake.receive(trig("om_d2", actor="ou_x", addressed=Addressed.mention_bot, chat="oc_g", at=100.0), now=100.0)
    intake.receive(trig("om_d3", actor="ou_x", addressed=Addressed.mention_bot, chat="oc_g", at=200.0), now=200.0)
    intake.receive(trig("om_d4", actor="ou_x", addressed=Addressed.mention_bot, chat="oc_h", at=200.0), now=200.0)
    intake.receive(trig("om_d5", actor="ou_x", addressed=Addressed.mention_bot, chat="oc_g", at=100.0 + 6 * 3600),
                   now=100.0 + 6 * 3600)
    assert [r["channel"] for r in fake_tickets.outbox.queued] == ["oc_g", "oc_h", "oc_g"]


def test_no_notice_without_mention_old_message_or_whitelisted(intake, fake_tickets):
    intake.receive(trig("om_d6", actor="ou_x", chat="oc_g", at=100.0), now=100.0)                 # 没 @ bot
    intake.receive(trig("om_d7", actor="ou_x", addressed=Addressed.mention_bot, chat="oc_g", at=0.0),
                   now=3600.0)                                                                   # 补收的旧消息
    intake.receive(trig("om_d8", actor="ou_x", chat_type="p2p", addressed=Addressed.direct, at=100.0), now=100.0)
    assert intake.receive(trig("om_d9", addressed=Addressed.mention_bot, chat="oc_g", at=100.0), now=100.0) == "queued"
    assert fake_tickets.outbox.queued == []
