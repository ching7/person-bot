import pytest
from conftest import trig

from person_bot.cards import Cards
from person_bot.effects import Effects
from person_bot.ids import key
from person_bot.outbox import Outbox

T1, T2, T3 = trig("om_1", chat="oc_g"), trig("om_2", chat="oc_g"), trig("om_3", chat="oc_g")
GITEE_T = trig("g1").__class__(**(trig("g1").__dict__ | {"source": "gitee"}))


@pytest.fixture
def cards(store):
    with store.tx() as tx:
        tx.put("ticket", "t1", {"id": "t1", "mandate": {"trigger_id": T1.id}})
    return Cards(store, Effects(store), Outbox(store, Effects(store)))


def opened(cards, store, *triggers, now=1.0):
    with store.tx() as tx:
        for i, t in enumerate(triggers):
            cards.open(tx, trigger=t, ticket_id="t1", worker="qa", ack=f"ack{i}", now=now + i)


def get(cards, store, t):
    with store.tx() as tx:
        return cards.get(tx, t.id)


def outbox_rows(store):
    with store.tx() as tx:
        return tx.select("outbox", order="seq")


def test_open_is_idempotent(cards, store):
    with store.tx() as tx:
        assert cards.open(tx, trigger=T1, ticket_id="t1", worker="qa", ack="收到", now=1.0)
        assert not cards.open(tx, trigger=T1, ticket_id="t1", worker="qa", ack="另一句", now=2.0)
        row = cards.get(tx, T1.id)
    assert row["ack"] == "收到" and row["phase"] == "running" and row["reply_to"] == T1.source_ref
    assert row["channel"] == T1.threads[0] and row["seq"] == 1 and row["card_id"] is None


def test_uses_card_for_all_feishu_workers():
    assert Cards.uses_card("qa", T1) and Cards.uses_card("summary", T1)
    assert Cards.uses_card("coding", T1) and not Cards.uses_card(None, T1)
    assert not Cards.uses_card("qa", GITEE_T)


def test_mutations_enqueue_card_effect(cards, store):
    opened(cards, store, T1)
    with store.tx() as tx:
        assert tx.get("effect", f"card:{T1.id}") is not None


def test_step_goes_to_latest_open_card(cards, store):
    opened(cards, store, T1, T2)
    with store.tx() as tx:
        cards.finish(tx, "t1", ok=True, text="答一", now=5.0, trigger=T1, worker="qa")
        assert cards.step(tx, "t1", "查日志", 6.0)
    assert get(cards, store, T2)["steps"] == ["查日志"] and get(cards, store, T1)["steps"] == []


def test_step_with_trigger_and_no_card(cards, store):
    opened(cards, store, T1, T2)
    with store.tx() as tx:
        assert cards.step(tx, "t1", "读话题", 3.0, trigger_id=T1.id)
        assert not cards.step(tx, "t9", "x", 3.0)
    assert get(cards, store, T1)["steps"] == ["读话题"]


def test_step_too_long_rejected(cards, store):
    opened(cards, store, T1)
    with store.tx() as tx, pytest.raises(ValueError, match="tooLong"):
        cards.step(tx, "t1", "字" * 121, 1.0)


def test_waiting_marks_latest_open(cards, store):
    opened(cards, store, T1)
    with store.tx() as tx:
        cards.waiting(tx, "t1", "用哪个环境？", 2.0)
    r = get(cards, store, T1)
    assert r["phase"] == "waiting" and r["note"] == "用哪个环境？"


def test_result_lands_on_followup_card_not_finished_one(cards, store):
    opened(cards, store, T1, T2)
    with store.tx() as tx:
        cards.finish(tx, "t1", ok=True, text="答一", now=5.0, trigger=T1, worker="qa")
        assert cards.finish(tx, "t1", ok=True, text="答二", now=6.0, worker="qa")
    assert get(cards, store, T1)["answer"] == "答一"
    r = get(cards, store, T2)
    assert r["phase"] == "done" and r["answer"] == "答二" and r["ended_at"] == 6.0


def test_result_failed_marks_red(cards, store):
    opened(cards, store, T1)
    with store.tx() as tx:
        cards.finish(tx, "t1", ok=False, text="缺权限", now=5.0, worker="qa")
    r = get(cards, store, T1)
    assert r["phase"] == "failed" and r["note"] == "缺权限"


def test_result_reopens_mandate_card_when_all_ended(cards, store):
    opened(cards, store, T1)
    with store.tx() as tx:
        cards.finish(tx, "t1", ok=False, text="缺权限", now=5.0, worker="qa")
        row = cards.get(tx, T1.id)
        cards.put(tx, row | {"streamed_rev": row["rev"]})
        cards.finish(tx, "t1", ok=True, text="好了", now=9.0, worker="qa")
    r = get(cards, store, T1)
    assert r["phase"] == "done" and r["answer"] == "好了" and r["streamed_rev"] is None


def test_finish_without_any_card_returns_false(cards, store):
    with store.tx() as tx:
        assert cards.finish(tx, "t1", ok=True, text="答", now=1.0, worker="qa") is False


def test_finish_too_long_rejected(cards, store):
    opened(cards, store, T1)
    with store.tx() as tx, pytest.raises(ValueError, match="tooLong"):
        cards.finish(tx, "t1", ok=True, text="字" * 6001, now=1.0, worker="qa")


def test_answer_without_card_creates_one_done(cards, store):
    with store.tx() as tx:
        assert cards.finish(tx, "t1", ok=True, text="答三", now=3.0, trigger=T3, worker="qa")
    r = get(cards, store, T3)
    assert r["phase"] == "done" and r["ack"] == "" and r["answer"] == "答三"


def test_close_ticket_closes_only_open_cards(cards, store):
    opened(cards, store, T1, T2)
    with store.tx() as tx:
        cards.finish(tx, "t1", ok=True, text="答一", now=5.0, trigger=T1, worker="qa")
        cards.close(tx, ticket_id="t1", reason="stopped", now=6.0)
    assert get(cards, store, T1)["phase"] == "done"
    r = get(cards, store, T2)
    assert r["phase"] == "closed" and r["note"] == "已停止"


def test_close_trigger_and_unknown_reason(cards, store):
    opened(cards, store, T1, T2)
    with store.tx() as tx:
        cards.close(tx, trigger_id=T2.id, reason="handback", now=6.0)
        cards.close(tx, trigger_id=T3.id, reason="handback", now=6.0)  # 没有卡片：不报错
        cards.close(tx, ticket_id="t1", reason="timeout", now=7.0)
    assert get(cards, store, T2)["note"] == "已转到其他话题处理"
    assert get(cards, store, T1)["note"] == "已结束"


def test_fall_back_queues_ack_and_answer_text(cards, store):
    opened(cards, store, T1)
    with store.tx() as tx:
        cards.finish(tx, "t1", ok=True, text="答一", now=5.0, worker="qa")
        cards.fall_back(tx, T1.id, 6.0)
    rows = outbox_rows(store)
    assert [(r["purpose"], r["text"], r["reply_to"]) for r in rows] == \
        [("ack", "ack0", T1.source_ref), ("answer", "答一", T1.source_ref)]
    assert rows[0]["key"] == key("ack", T1.id)
    assert get(cards, store, T1)["fallback"] is True


def test_fall_back_after_sent_skips_ack(cards, store):
    opened(cards, store, T1)
    with store.tx() as tx:
        row = cards.get(tx, T1.id)
        cards.put(tx, row | {"message_id": "om_card"})
        cards.finish(tx, "t1", ok=True, text="答一", now=5.0, worker="qa")
        cards.fall_back(tx, T1.id, 6.0)
    assert [r["purpose"] for r in outbox_rows(store)] == ["answer"]


def test_finish_on_fallback_card_goes_to_text(cards, store):
    opened(cards, store, T1)
    with store.tx() as tx:
        cards.fall_back(tx, T1.id, 2.0)
        tx.delete("effect", f"card:{T1.id}")
        assert cards.finish(tx, "t1", ok=True, text="答一", now=5.0, worker="qa")
        assert tx.get("effect", f"card:{T1.id}") is None
    assert [r["text"] for r in outbox_rows(store)] == ["ack0", "答一"]


def test_fallback_card_second_result_not_deduped(cards, store):
    opened(cards, store, T1)
    with store.tx() as tx:
        cards.fall_back(tx, T1.id, 2.0)
        cards.finish(tx, "t1", ok=False, text="缺权限", now=5.0, worker="qa")
        cards.finish(tx, "t1", ok=True, text="好了", now=9.0, worker="qa")
    assert [r["text"] for r in outbox_rows(store)] == ["ack0", "缺权限", "好了"]


def test_open_ack_too_long_rejected(cards, store):
    with store.tx() as tx, pytest.raises(ValueError, match="tooLong"):
        cards.open(tx, trigger=T1, ticket_id="t1", worker="qa", ack="字" * 501, now=1.0)


# ---- 最终审查修复 ----
def test_finish_same_key_is_idempotent(cards, store):
    opened(cards, store, T1)
    with store.tx() as tx:
        assert cards.finish(tx, "t1", ok=True, text="答", now=5.0, worker="qa", key="k-result-1")
        rev = cards.get(tx, T1.id)["rev"]
        assert cards.finish(tx, "t1", ok=True, text="答", now=6.0, worker="qa", key="k-result-1") is False
        assert cards.get(tx, T1.id)["rev"] == rev


def test_fallback_text_uses_given_key_once(cards, store):
    opened(cards, store, T1)
    with store.tx() as tx:
        cards.fall_back(tx, T1.id, 2.0)
        cards.finish(tx, "t1", ok=True, text="答", now=5.0, worker="qa", key="k-result-1")
        cards.finish(tx, "t1", ok=True, text="答", now=6.0, worker="qa", key="k-result-1")
    rows = outbox_rows(store)
    assert [r["text"] for r in rows] == ["ack0", "答"] and rows[1]["key"] == "k-result-1"


def test_result_prefers_open_mandate_card(cards, store):
    opened(cards, store, T1, T2)
    with store.tx() as tx:
        cards.finish(tx, "t1", ok=True, text="总答案", now=5.0, worker="qa")
    assert get(cards, store, T1)["answer"] == "总答案" and get(cards, store, T2)["phase"] == "running"


def test_finish_on_ended_ticket_closes_other_open_cards(cards, store):
    opened(cards, store, T1, T2)
    with store.tx() as tx:
        tx.put("ticket", "t1", {"id": "t1", "state": "ended", "mandate": {"trigger_id": T1.id}})
        cards.finish(tx, "t1", ok=True, text="总答案", now=5.0, worker="qa")
    r = get(cards, store, T2)
    assert r["phase"] == "closed" and r["note"] == "已结束"


def test_open_fills_empty_ack(cards, store):
    with store.tx() as tx:
        cards.open(tx, trigger=T1, ticket_id="t1", worker="qa", ack="", now=1.0)
        assert cards.open(tx, trigger=T1, ticket_id="t1", worker="qa", ack="收到，查一下", now=2.0)
        assert not cards.open(tx, trigger=T1, ticket_id="t1", worker="qa", ack="第三句", now=3.0)
    assert get(cards, store, T1)["ack"] == "收到，查一下"


def test_open_reassigns_handed_back_card_to_new_ticket(cards, store):
    opened(cards, store, T2)
    with store.tx() as tx:
        cards.close(tx, trigger_id=T2.id, reason="handback", now=2.0)
        assert cards.open(tx, trigger=T2, ticket_id="t2", worker="qa", ack="新工单收到", now=3.0)
    r = get(cards, store, T2)
    assert (r["ticket_id"], r["phase"], r["ack"], r["steps"], r["note"]) == ("t2", "running", "新工单收到", [], None)


def test_step_with_foreign_trigger_rejected(cards, store):
    with store.tx() as tx:
        cards.open(tx, trigger=T3, ticket_id="other", worker="qa", ack="", now=1.0)
        assert not cards.step(tx, "t1", "乱写", 2.0, trigger_id=T3.id)
    assert get(cards, store, T3)["steps"] == []


def test_close_trigger_checks_ticket(cards, store):
    with store.tx() as tx:
        cards.open(tx, trigger=T3, ticket_id="other", worker="qa", ack="", now=1.0)
        cards.close(tx, trigger_id=T3.id, reason="handback", now=2.0, ticket_id="t1")
    assert get(cards, store, T3)["phase"] == "running"


def test_step_after_waiting_resumes_running(cards, store):
    opened(cards, store, T1)
    with store.tx() as tx:
        cards.waiting(tx, "t1", "用哪个环境？", 2.0)
        cards.step(tx, "t1", "拿到回复，继续查", 3.0)
    r = get(cards, store, T1)
    assert r["phase"] == "running" and r["note"] is None


def test_answer_snapshots_are_visible_before_finish_and_idempotent(cards, store):
    opened(cards, store, T1)
    with store.tx() as tx:
        assert cards.answer(tx, "t1", "第一段", 2.0, T1.id)
        assert cards.answer(tx, "t1", "第一段\n\n第二段", 3.0, T1.id)
        rev = cards.get(tx, T1.id)["rev"]
        assert not cards.answer(tx, "t1", "第一段", 4.0, T1.id)
        assert cards.get(tx, T1.id)["rev"] == rev
        with pytest.raises(ValueError, match="answerConflict"):
            cards.answer(tx, "t1", "不同的开头", 5.0, T1.id)
    r = get(cards, store, T1)
    assert r["phase"] == "running" and r["answer"] == "第一段\n\n第二段"


def test_answer_cannot_update_another_ticket_or_finished_card(cards, store):
    opened(cards, store, T1)
    with store.tx() as tx:
        assert not cards.answer(tx, "other", "答案", 2.0, T1.id)
        cards.finish(tx, "t1", ok=True, text="最终答案", now=3.0, worker="qa")
        assert not cards.answer(tx, "t1", "迟到的答案", 4.0, T1.id)
