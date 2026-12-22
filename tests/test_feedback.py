"""结果卡片的点赞、点踩：卡片底部两个按钮，一张卡片只收一票，记票，进复盘（2026-12-22）。

按钮靠卡片回调（card.action.trigger）。点击偶尔超时（原因还没定位），对方看到「目标回调服务超时未响应」，
按钮还在，再点一次即可；到了服务的那一次记票并撤掉按钮，所以一张卡片最多记一票。"""
import json

import lark_oapi as lark

from tests.feishu.test_cardsync import FakeApi
from tests.test_owner_asks import accept, card, env, load  # noqa: F401

from person_bot import review
from person_bot.events import Events
from person_bot.feishu.api import Sent
from person_bot.feishu.card import VOTE_DONE, VOTE_REDO, VOTE_STYLES, VOTE_TAKEN, VOTE_TOAST, render
from person_bot.feishu.cardsync import CardSync
from person_bot.feishu.live import LiveFeed
from person_bot.model import Report, ReportState


def done(env, tmp_path, msg="om_src", chat_type="group", actor="ou_w"):
    """一张已出结果的工单，它的卡片已经发到飞书（消息号 om_card_<msg>）；事件日志接到临时目录。"""
    env.tickets.events = Events(tmp_path / "ev")
    env.feed = LiveFeed(env.store, env.configs, env.intake, "cli_x", "secret", clock=lambda: 100.0)
    t = accept(env, msg, chat_type=chat_type, actor=actor)
    env.tickets.report(t.id, Report(ReportState.ready, "**结论**：把超时调到 120 秒", 10.0), 10.0)
    api = FakeApi()
    api.card_send = lambda card_id, **kw: Sent(True, False, 0, "success", "om_card_" + msg)
    CardSync(env.store, env.cards, env.cards.effects, api).run_once(11.0)
    env.api = api
    return load(env, t.id)


def click(env, t, vote, who="ou_w", message_id=None):
    """飞书的 card.action.trigger：有人点了卡片上的按钮。返回给点的人看的提示。"""
    event = {"schema": "2.0", "header": {"event_type": "card.action.trigger"},
             "event": {"operator": {"open_id": who}, "action": {"value": {"vote": vote, "card": t.mandate.trigger_id}, "tag": "button"},
                       "context": {"open_message_id": message_id or card(env, t)["message_id"]}}}
    return env.feed.on_card_action(event)["toast"]["content"]


def votes(env):
    return [(r["actor"], r["data"]["vote"]) for r in env.tickets.events.read(0) if r["event"] == "feedback"]


# ---- 样式：已完成卡片底部一行，左边一句问话，右边点赞、点踩 ----
def test_done_card_ends_with_an_ask_and_two_buttons():
    row = dict(trigger_id="tr1", ack="收到", steps=["查日志"], phase="done", answer="结论", note=None, started_at=0.0,
               ended_at=9.0, agent="claude")
    *_, agent, hr, line = render(row, 20.0)["body"]["elements"]
    assert agent["element_id"] == "agent" and hr == {"tag": "hr"} and line["element_id"] == "feedback"
    ask, up, down = line["columns"]
    style = next(x for x in VOTE_STYLES if x["ask"] in ask["elements"][0]["content"])   # 图标和问句成套取
    buttons = [c["elements"][0] for c in (up, down)]
    assert [b["text"]["content"] for b in buttons] == [style["up"], style["down"]]
    assert all(x["up"].endswith(" 帮大忙了") and x["down"].endswith(" 没啥用") for x in VOTE_STYLES)
    assert [b["behaviors"] for b in buttons] == [[{"type": "callback", "value": {"vote": v, "card": "tr1"}}]
                                                 for v in ("up", "down")]
    assert render(row, 20.0) == render(row, 20.0)                            # 同一张卡片每次渲染都一样
    assert len({json.dumps(render(row | {"trigger_id": f"tr{i}"}, 20.0)["body"]["elements"][-1]["columns"][0])
                for i in range(30)}) == len(VOTE_STYLES)                     # 不同卡片轮着用


def test_after_a_vote_the_buttons_give_way_to_which_number_it_is():
    row = dict(trigger_id="tr1", ack="收到", steps=["查日志"], phase="done", answer="结论", note=None, started_at=0.0,
               ended_at=9.0, agent="claude", votes={"ou_a": "down"}, vote_no=3)
    line = render(row, 20.0)["body"]["elements"][-1]
    assert line["tag"] == "markdown" and "第 3 个踩" in line["content"]
    assert "第 12 个赞" in render(row | {"votes": {"ou_a": "up"}, "vote_no": 12}, 20.0)["body"]["elements"][-1]["content"]
    text = json.dumps(render(row, 20.0), ensure_ascii=False)
    assert "callback" not in text and "ou_a" not in text                     # 没有可点的东西，也不写是谁点的


def test_only_done_cards_ask():
    row = dict(trigger_id="tr1", ack="收到", steps=[], phase="done", answer="结论", note="x", started_at=0.0, ended_at=9.0)
    has = lambda r: "feedback" in json.dumps(render(r, 20.0))
    assert has(row) and not any(has(row | {"phase": p}) for p in ("running", "waiting", "failed", "closed"))


# ---- 记票 ----
def test_a_click_is_recorded_and_the_card_is_refreshed_without_buttons(env, tmp_path):
    t = done(env, tmp_path)
    before = card(env, t)
    assert " 帮大忙了" in json.dumps(env.api.calls[0][1], ensure_ascii=False)       # 发出去的卡片带按钮
    env.api.calls.clear()
    assert click(env, t, "up") in VOTE_TOAST["up"]
    c = card(env, t)
    assert c["votes"] == {"ou_w": "up"} and c["rev"] == before["rev"] + 1    # 刷新卡片，撤掉按钮
    assert c["updated_at"] == before["updated_at"]                           # 投票不算对话里的新内容，不延长续接窗口
    CardSync(env.store, env.cards, env.cards.effects, env.api).run_once(101.0)
    pushed = json.dumps(env.api.calls[-1][1], ensure_ascii=False)
    assert env.api.calls[-1][0] == "card_update" and "第 1 个赞" in pushed and "callback" not in pushed
    row = [r for r in env.tickets.events.read(0) if r["event"] == "feedback"][0]
    assert (row["ticket"], row["actor"], row["data"]["vote"], row["data"]["cli"]) == ("T-0001", "requester", "up", "claude")
    assert row["data"]["card"] == t.mandate.trigger_id and "ou_w" not in json.dumps(row)    # 日志里不放 open_id


def test_a_card_takes_one_vote_and_later_clicks_change_nothing(env, tmp_path):
    """卡片刷新前手快又点了一下，或者别人跟着点：都不再记，只提示已经评价过。"""
    t = done(env, tmp_path)
    assert click(env, t, "down") in VOTE_TOAST["down"] and VOTE_REDO in VOTE_TOAST["down"][0]
    rev = card(env, t)["rev"]
    assert click(env, t, "up") == VOTE_TAKEN                                 # 本人想改：不改
    assert click(env, t, "up", who="ou_other") == VOTE_TAKEN                 # 别人再点：不记
    assert card(env, t)["votes"] == {"ou_w": "down"} and card(env, t)["rev"] == rev
    assert votes(env) == [("requester", "down")]


def test_votes_are_numbered_across_cards_ups_and_downs_apart(env, tmp_path):
    a, b, c = (done(env, tmp_path, msg=m) for m in ("om_a", "om_b", "om_c"))
    click(env, a, "up"), click(env, b, "down"), click(env, c, "up", who="ou_other")
    assert [card(env, t)["vote_no"] for t in (a, b, c)] == [1, 1, 2]         # 赞和踩各数各的，不分是谁点的
    assert VOTE_DONE["up"].format(n=2) in json.dumps(render(card(env, c), 200.0), ensure_ascii=False)


def test_clicks_that_do_not_count(env, tmp_path):
    t = done(env, tmp_path)
    assert click(env, t, "up", message_id="om_forwarded") == VOTE_TAKEN      # 转发到别处的卡片
    assert click(env, t, "maybe") == VOTE_TAKEN                              # 不认识的值
    assert click(env, t, "up", who="") == VOTE_TAKEN                         # 不知道是谁点的
    running = accept(env, "om_run")
    assert click(env, running, "up") == VOTE_TAKEN                           # 还没出结果
    assert votes(env) == [] and not card(env, t).get("votes")


def test_a_new_result_on_the_same_card_can_be_rated_again(env, tmp_path):
    t = done(env, tmp_path)
    click(env, t, "down")
    env.tickets.report(t.id, Report(ReportState.ready, "**结论**：改成 180 秒", 20.0), 20.0)
    assert card(env, t)["votes"] == {}
    assert click(env, t, "up") in VOTE_TOAST["up"]
    assert votes(env) == [("requester", "down"), ("requester", "up")]


def test_callback_goes_through_the_sdk_dispatcher_and_answers_with_a_toast(env, tmp_path):
    """长连接收到的原始回调：经 SDK 分发到处理函数，应答里带给点的人看的提示。"""
    t = done(env, tmp_path)
    frame = {"schema": "2.0", "header": {"event_id": "e1", "event_type": "card.action.trigger", "app_id": "cli_x"},
             "event": {"operator": {"open_id": "ou_w"}, "token": "c-1",
                       "action": {"value": {"vote": "down", "card": t.mandate.trigger_id}, "tag": "button"},
                       "context": {"open_message_id": card(env, t)["message_id"], "open_chat_id": "oc_1"}}}
    resp = env.feed.dispatcher()._do_without_validation(json.dumps(frame).encode())
    assert VOTE_REDO in json.loads(lark.JSON.marshal(resp))["toast"]["content"]
    assert card(env, t)["votes"] == {"ou_w": "down"}


def test_a_failing_handler_still_answers(env, tmp_path, monkeypatch, caplog):
    t = done(env, tmp_path)
    monkeypatch.setattr(env.tickets, "feedback", lambda *a, **k: 1 / 0)
    frame = {"schema": "2.0", "header": {"event_id": "e1", "event_type": "card.action.trigger", "app_id": "cli_x"},
             "event": {"operator": {"open_id": "ou_w"}, "action": {"value": {"vote": "up", "card": t.mandate.trigger_id}}}}
    resp = env.feed.dispatcher()._do_without_validation(json.dumps(frame).encode())
    assert json.loads(lark.JSON.marshal(resp))["toast"] == {"type": "error", "content": "没记上，请稍后再试"}
    assert "处理卡片回调失败" in caplog.text


# ---- 进复盘 ----
def fb(at, ticket, vote, by="requester", card=None, voter="v1", cli="claude"):
    return {"at": at, "event": "feedback", "ticket": ticket, "chat": "某群", "actor": by,
            "data": {"vote": vote, "card": card or "card-of-" + ticket, "voter": voter, "cli": cli}}


def test_review_sums_votes_per_ticket_and_lists_the_ones_voted_down():
    end = lambda at, t: {"at": at, "event": "ticket_end", "ticket": t, "chat": "某群", "actor": "system",
                         "data": {"reason": "completed", "duration_s": 60}}
    events = [end(1, "T-1"), end(2, "T-2"), end(3, "T-3"), end(4, "T-4"),
              fb(10, "T-1", "up"), fb(11, "T-1", "down"),                     # 出了新结果后同一人重新评价：只算最后一次
              fb(12, "T-1", "up", by="other", voter="v2"),
              fb(13, "T-2", "up"), fb(14, "T-2", "up", card="c2"),            # 追问后的第二张卡片另算
              fb(15, "T-3", "down", by="owner", voter="v3", cli="codex")]
    s = review.summarize(events, now=100)
    assert (s["feedback_tickets"], s["feedback_rate"], s["votes_up"], s["votes_down"]) == (3, 0.75, 3, 2)
    assert [(x["ticket"], x["up"], x["down"], x["requester_down"], x["cli"]) for x in s["feedback_down"]] == [
        ("T-1", 1, 1, True, "claude"), ("T-3", 0, 1, False, "codex")]
    text = review.render(s, 0, 100)
    assert "点赞点踩：收到反馈的工单 3 张（占本期结束工单的 75%），👍 3 票，👎 2 票。" in text
    assert "被点踩：T-1 [claude]（某群）👍 1 👎 1，其中发起人点了踩" in text
    assert "2 张工单的结果被点了踩" in text.split("建议立项")[1]                   # 达到 2 张：列为建议
    # 标为已修之后没有新的点踩就不提；又被踩一张就再提
    fixed = events + [{"at": 50, "event": "review_item", "ticket": None, "chat": None, "actor": "owner",
                       "data": {"key": "feedback_down", "state": "fixed"}}]
    raised = lambda ev: [x["text"] for x in review.build(ev, 0, 1000, 1000)["items"] if x["raised"]]
    assert raised(fixed) == [] and raised(fixed + [fb(60, "T-4", "down")]) == ["点踩标为已修后又有 1 张工单被点踩"]
    assert "还没有收到反馈" in review.render(review.summarize(events[:4], now=100), 0, 100)
