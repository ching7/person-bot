"""工单执行中又来了消息：worker 没读到就结束时不能丢，结论落在对应的卡片上（2026-12-21，T-0055）。

当时的经过：补充消息在 worker 提交最终结果前 5 秒贴进会话，Claude 把它排在当前动作后面，还没给模型看；
程序却按「会话记录里出现过」记成已读，工单结束时没有放回研判。令牌失效后 worker 才看到这条消息，
得出的结论发不出去；上一条的结论还被写到了这条消息的卡片上。
"""
from tests.conftest import trig
from tests.test_owner_asks import accept, env, load  # noqa: F401  env 是 fixture

from person_bot.ids import key
from person_bot.model import Addressed, Report, ReportState, TicketState
from person_bot.tickets import AROUND


def follow_up(env, t, msg="om_more", text="具体的报错可以参考这个", now=5.0, pasted=True):
    """请求人引用工单话题又 @ 了一次：程序直接投给 worker，并先开一张「正在处理」卡片。"""
    more = trig(msg, actor="ou_w", chat="oc_g", thread=t.channels[0], at=now, addressed=Addressed.mention_bot, text=text)
    with env.store.tx() as tx:
        tx.put("trigger", more.id, more.to_json(), at=more.at)
        env.tickets.deliver(tx, t.id, more, True, now)
        if pasted:
            env.tickets.mark_delivered(tx, t.id, key("input", t.id, "trigger", more.id), now + 1)
    return more


def ready(env, t, summary="结论：超时上限是 10 分钟", now=9.0):
    env.tickets.report(t.id, Report(ReportState.ready, summary, now), now)


def card_of(env, trigger_id):
    with env.store.tx() as tx:
        return env.cards.get(tx, trigger_id)


def effect(env, kind, ident):
    with env.store.tx() as tx:
        return tx.get("effect", f"{kind}:{ident}")


def waiting_for_router(env, thread):
    with env.store.tx() as tx:
        return (tx.get("thread", thread) or {}).get("pending", [])


# ---- 没读到的消息：工单结束时放回研判，接回来后重新送 ----
def test_message_the_worker_never_read_goes_back_to_the_router_when_the_ticket_ends(env):
    t = accept(env)
    more = follow_up(env, t)
    ready(env, t)
    done = load(env, t.id)
    assert done.state == TicketState.ended and [i.handed_back for i in done.inputs] == [False, True]
    assert waiting_for_router(env, t.channels[0]) == [more.id]


def test_worker_is_stopped_at_once_when_an_unread_message_sits_in_its_session(env):
    """消息已经贴进会话：worker 接着处理也发不出去（token 已失效），不等它把回合跑完。"""
    t = accept(env)
    follow_up(env, t)
    ready(env, t)
    assert effect(env, "cancel", t.id)["payload"]["graceful"] is False


def test_worker_finishes_its_turn_when_nothing_unread_was_pasted(env):
    t = accept(env)
    follow_up(env, t, pasted=False)
    ready(env, t)
    assert effect(env, "cancel", t.id)["payload"]["graceful"] is True


def test_message_read_but_left_without_action_stays_with_the_ticket(env):
    """致谢之类：worker 读过、不用 ack，结束时不放回研判。"""
    t = accept(env)
    more = follow_up(env, t, text="好的谢谢")
    with env.store.tx() as tx:
        env.tickets.mark_read(tx, t.id, [key("input", t.id, "trigger", more.id)], 7.0)
    ready(env, t)
    assert waiting_for_router(env, t.channels[0]) == [] and not load(env, t.id).inputs[-1].handed_back


def test_router_attaching_it_back_resumes_the_ticket_and_delivers_it_again(env):
    t = accept(env)
    more = follow_up(env, t)
    ready(env, t)
    with env.store.tx() as tx:
        env.tickets.attach(tx, t.id, more.id, 12.0)
    back = load(env, t.id)
    first, again = [i for i in back.inputs if i.trigger_id == more.id]
    assert back.state == TicketState.open and first.handed_back and not again.handed_back and not again.read
    assert again.id != first.id                      # 换了 id：worker 不会把它当成重复消息忽略
    assert effect(env, "delivery", again.id) and effect(env, "launch", t.id)["payload"]["resume"]
    assert back.owns(more.id)


def test_its_card_reopens_and_takes_the_new_result(env):
    t = accept(env)
    more = follow_up(env, t)
    ready(env, t, summary="第一版结论")
    assert card_of(env, more.id)["phase"] == "closed"
    with env.store.tx() as tx:
        env.tickets.attach(tx, t.id, more.id, 12.0)
    assert card_of(env, more.id)["phase"] == "running" and card_of(env, more.id)["note"] is None
    env.tickets.ack(t.id, more.id, "看新发的报错截图", 13.0)
    ready(env, t, summary="第二版结论", now=14.0)
    assert (card_of(env, more.id)["phase"], card_of(env, more.id)["answer"]) == ("done", "第二版结论")
    assert card_of(env, t.mandate.trigger_id)["answer"] == "第一版结论"


def test_message_the_worker_handed_back_itself_counts_as_read(env):
    """worker 主动交回的消息它读过；router 的候选卡片据此不把它当成「结束时没读到」。"""
    t = accept(env)
    more = follow_up(env, t)
    assert env.tickets.handback(t.id, more.id, "另一件事", 6.0)
    assert load(env, t.id).inputs[-1].read


def test_message_delivered_once_is_not_delivered_twice(env):
    t = accept(env)
    more = follow_up(env, t)
    with env.store.tx() as tx:
        env.tickets.deliver(tx, t.id, more, True, 6.0)
    assert len(load(env, t.id).inputs) == 2


# ---- 结论落在哪张卡片 ----
def second_question(env, t):
    """第一版结论已发、工单结束；请求人引用话题追问，工单恢复，worker 已 ack。"""
    ready(env, t, summary="第一版结论", now=3.0)
    second = trig("om_2", actor="ou_w", chat="oc_g", thread=t.channels[0], at=4.0, addressed=Addressed.mention_bot)
    with env.store.tx() as tx:
        tx.put("trigger", second.id, second.to_json(), at=second.at)
        assert env.tickets.resume_or_reject(tx, t.id, second, 4.0)
    env.tickets.ack(t.id, second.id, "看两张日志截图", 5.0)
    return second


def test_result_lands_on_the_card_the_worker_took_up(env):
    """第二条已 ack，第三条刚到还没读：结论写在第二条的卡片上，不写到第三条下面。"""
    t = accept(env)
    second = second_question(env, t)
    third = follow_up(env, t, msg="om_3", now=6.0)
    ready(env, t, summary="第二版结论", now=7.0)
    assert (card_of(env, second.id)["phase"], card_of(env, second.id)["answer"]) == ("done", "第二版结论")
    assert card_of(env, third.id)["phase"] == "closed" and not card_of(env, third.id)["answer"]


def test_result_lands_on_the_card_the_worker_wrote_on_even_without_an_ack(env):
    """T-0057：worker 没发确认，直接在第二条的卡片上写了正文；第三条刚到还没读。结论仍落在第二条的卡片上。"""
    t = accept(env)
    ready(env, t, summary="第一版结论", now=3.0)                              # 原请求的卡片已完成
    second = follow_up(env, t, msg="om_2", now=4.0)
    with env.store.tx() as tx:
        assert env.cards.answer(tx, t.id, "第二版", 5.0, second.id)
    third = follow_up(env, t, msg="om_3", now=6.0)
    ready(env, t, summary="第二版结论", now=7.0)
    assert (card_of(env, second.id)["phase"], card_of(env, second.id)["answer"]) == ("done", "第二版结论")
    assert card_of(env, third.id)["phase"] == "closed" and not card_of(env, third.id)["answer"]


def test_progress_without_a_trigger_goes_to_the_card_being_worked_on(env):
    t = accept(env)
    second = second_question(env, t)
    third = follow_up(env, t, msg="om_3", now=6.0)
    with env.store.tx() as tx:
        assert env.cards.step(tx, t.id, "正在核对日志", 6.5)
    assert card_of(env, second.id)["steps"][-1] == "正在核对日志" and not card_of(env, third.id)["steps"]


# ---- 要看的东西在相邻消息里：pb read <trigger_id> --around ----
def said(env, msg, text, at, actor="ou_w", chat="oc_g", addressed=None, meta=None):
    t = trig(msg, actor=actor, chat=chat, at=at, addressed=addressed, text=text)
    with env.store.tx() as tx:
        tx.put("trigger", t.id, t.to_json() | {"meta": meta or {}}, at=t.at)
    return t


class LocalFiles:
    def __init__(self, *with_image):
        self.with_image = with_image

    def describe(self, trigger_id):
        return f"- 图片：/att/{trigger_id}.jpg" if trigger_id in self.with_image else ""


def test_worker_reads_the_messages_around_a_follow_up_with_their_attachments(env):
    """「都搜不到，可以参考以上 2 张日志」：图片是另外两条没 @ 的消息，worker 自己去取，不用绕开 pb 翻群。"""
    t = accept(env)
    said(env, "om_other", "隔壁群的消息", 3.5, chat="oc_other")
    one, two = said(env, "img_1", "[图片]", 4.0), said(env, "img_2", "[图片]", 4.1)
    more = follow_up(env, t, text="都搜不到，可以参考以上2张日志", now=5.0)
    after = said(env, "om_next", "我再跑一遍", 6.0)
    env.pb.attachments = LocalFiles(one.id, two.id)
    code, out = env.pb.handle("read", "tok-om_src", {"id": more.id, "around": True})
    assert code == 200 and out["trigger"]["id"] == more.id
    assert [x["trigger_id"] for x in out["around"]] == [t.mandate.trigger_id, one.id, two.id, more.id, after.id]
    assert [x.get("attachments") for x in out["around"]][1:3] == [[f"图片：/att/{one.id}.jpg"], [f"图片：/att/{two.id}.jpg"]]
    assert [x for x in out["around"] if x.get("here")][0]["trigger_id"] == more.id
    assert out["around"][1]["sender"] == "王磊"


def test_around_is_limited_to_a_few_messages_each_side(env):
    t = accept(env, now=100.0)
    for n in range(AROUND + 3):
        said(env, f"b{n}", f"前 {n}", 50.0 + n)
        said(env, f"a{n}", f"后 {n}", 150.0 + n)
    out = env.pb.handle("read", "tok-om_src", {"id": t.mandate.trigger_id, "around": True})[1]["around"]
    assert len(out) == 2 * AROUND + 1 and out[0]["message"] == "前 3" and out[-1]["message"] == f"后 {AROUND - 1}"


def test_plain_read_is_unchanged_and_other_messages_stay_out_of_reach(env):
    t = accept(env)
    stranger = said(env, "om_else", "别的事", 2.0)
    assert set(env.pb.handle("read", "tok-om_src", {"id": t.mandate.trigger_id})[1]) == {"trigger"}
    assert env.pb.handle("read", "tok-om_src", {"id": stranger.id, "around": True})[0] == 403


def test_router_reads_around_an_empty_mention(env):
    """只 @ 了机器人、随后单独发了两张图：router 看得到相邻消息，不再按「正文为空」直接忽略。"""
    empty = said(env, "om_at", "@数字分身 ", 4.0, addressed=Addressed.mention_bot)
    said(env, "img_1", "[图片]", 4.1)
    code, out = env.rc.handle("read", {"id": empty.id, "around": True})
    assert code == 200 and [x["message"] for x in out["around"]] == ["@数字分身 ", "[图片]"]
    assert "around" not in env.rc.handle("read", {"id": empty.id})[1]
