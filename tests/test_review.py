"""定期复盘：从事件日志汇总指标；时间按北京时间。"""
from datetime import datetime

from person_bot import review


def ev(event, at, ticket="T-0042", chat="项目交付群", **data):
    return {"at": at, "event": event, "ticket": ticket, "chat": chat, "actor": "x", "data": data}


def bj(day, hour, minute=0) -> float:
    """2026 年 12 月某天的北京时间。21 日是周一。"""
    return datetime(2026, 12, day, hour, minute, tzinfo=review.BEIJING).timestamp()


def test_parse_since():
    assert review.parse_since("7d") == 7 * 86400 and review.parse_since("24h") == 86400
    assert review.parse_since(" 90m ") == 5400


def test_summary_of_a_week_like_t0042():
    """T-0042：「发不了文件」记了两笔、请求人追问、本人下场；另一张工单留了待办还没处理。"""
    events = [
        ev("gap", 10, kind="send_file", text="pb 发不了文件"), ev("gap", 20, kind="send_file", text="同上"),
        ev("followup", 30, since_result_s=600), ev("owner_step_in", 40, since_result_s=720),
        ev("effect", 45, kind="drive_upload", text="上传两个文件到本人云空间根目录"),
        ev("file", 46, sent=True, name="a.sh", archived=True), ev("file", 47, sent=False, refused="敏感"),
        ev("ticket_end", 50, reason="completed", duration_s=1255),
        ev("ticket_end", 60, ticket="T-0043", chat="消保产研沟通", reason="completed", duration_s=300),
        ev("owner_todo", 61, ticket="T-0043", chat="消保产研沟通", stage="created"),
        ev("owner_todo", 62, ticket="T-0041", stage="created"), ev("owner_todo", 3000, ticket="T-0041", stage="done", took_s=2938),
        ev("notify_fail", 70, ticket=None, purpose="attention"),
    ]
    s = review.summarize(events, now=4000)
    assert s["tickets"] == 2 and s["completed"] == 2
    assert s["gaps"] == [("send_file", 1)]                              # 同一张工单的同一类缺口只算一次
    assert s["step_in"] == 1 and s["step_in_rate"] == 0.5 and s["followup_rate"] == 0.5
    assert s["todo_created"] == 2 and s["todo_done"] == 1 and s["todo_slow"] == 1
    assert [(t, c) for t, c, _ in s["todo_open"]] == [("T-0043", "消保产研沟通")]
    assert s["files_sent"] == 1 and s["files_refused"] == 1 and s["notify_fail"] == 1
    text = review.render(s, since=0, until=4000)
    assert "send_file 1 张" in text and "「send_file」" not in text       # 只有一张工单，不到立项阈值
    assert "本人主动下场比例 50%" in text and "还没处理：T-0043" in text


def test_a_ticket_resumed_by_followups_is_one_ticket():
    """T-0055：一个话题追问了 8 次，结束 8 次，时长是累计值。算一张工单，用时取最后一次。"""
    events = [ev("ticket_end", 10 * i, ticket="T-0055", reason="completed", duration_s=100 * i) for i in range(1, 9)]
    events += [ev("ticket_end", 90, ticket="T-0044", reason="completed", duration_s=200),
               ev("turn", 5, ticket="T-0055", duration_s=40), ev("turn", 15, ticket="T-0055", duration_s=20)]
    s = review.summarize(events, now=100)
    assert (s["tickets"], s["completed"], s["ends"]) == (2, 2, 9)
    assert s["avg_duration_s"] == 500 and s["by_chat"] == [("项目交付群", 2)]
    assert s["work_avg_s"] == 60                                         # 只算有回合记录的工单
    text = review.render(s, since=0, until=100)
    assert "工单 2 张，完成 2 张（追问后续跑，共结束 9 次）" in text and "worker 干活平均 1 分钟" in text


def test_files_queued_as_links_count_as_sent_and_one_held_file_counts_once():
    """T-0055 的脚本走云文档链接（只有 queued）；T-0045 的 db.env 被拦两次，放行后发出。"""
    events = [ev("file", 1, ticket="T-0055", queued=True, name="a.sh"), ev("file", 2, ticket="T-0055", queued=True, name="b.sh"),
              ev("file", 3, ticket="T-0045", sent=False, refused="疑似口令"), ev("file", 4, ticket="T-0045", sent=False, refused="疑似口令"),
              ev("file", 5, ticket="T-0045", queued=True, name="db.env"), ev("file", 6, ticket="T-0045", sent=True, name="db.env"),
              ev("file", 7, ticket="T-0046", sent=False, name="c.sh", held="疑似口令"),
              ev("file", 8, ticket="T-0047", sent=False, name="d.sh", error="230002 no permission")]
    s = review.summarize(events, now=10)
    assert (s["files_sent"], s["files_refused"], s["files_failed"]) == (3, 2, 1)


def test_owner_answering_the_bot_is_not_stepping_in():
    """T-0045：worker 报受阻并留了待办，本人来答复，不算主动下场；T-0055 出了结果她又发话，才算。"""
    events = [ev("report", 1, ticket="T-0045", state="blocked", owner_todo=True), ev("owner_step_in", 2, ticket="T-0045"),
              ev("report", 3, ticket="T-0055", state="ready"), ev("owner_step_in", 4, ticket="T-0055"),
              ev("ticket_end", 5, ticket="T-0045", reason="completed"), ev("ticket_end", 6, ticket="T-0055", reason="completed")]
    s = review.summarize(events, now=10)
    assert (s["step_in"], s["step_in_asked"], s["step_in_rate"]) == (1, 1, 0.5)
    assert "本人主动下场 1 张（50%），另有 1 张是她在答复 bot" in review.render(s, 0, 10)


def test_todos_pair_by_id():
    """T-0045：同一件事记了两条待办，各有各的完成记录；按 id 配对，不会把另一条的完成算到自己头上。"""
    events = [ev("owner_todo", 1, stage="created", todo="a"), ev("owner_todo", 2, stage="created", todo="b"),
              ev("owner_todo", 3, stage="done", todo="b", took_s=1)]
    assert [e["data"]["todo"] for e in review._open_todos(events)] == ["a"]
    assert review.summarize(events + [ev("owner_todo", 4, stage="done", todo="a", took_s=3)], now=5)["todo_open"] == []
    # 升级前留下的待办（创建事件没有 id）在升级后处理：完成事件带了 id 也配得上
    assert review._open_todos([ev("owner_todo", 1, stage="created"), ev("owner_todo", 9, stage="done", todo="z")]) == []


def gaps(kind, *tickets, at=10):
    return [ev("gap", at + i, ticket=t, kind=kind, text="x") for i, t in enumerate(tickets)]


def decide(key, state, at, note=None):
    return ev("review_item", at, ticket=None, key=key, state=state, note=note)


def test_decisions_carry_over_to_later_periods():
    base = gaps("no_access", "T-1", "T-2") + gaps("send_file", "T-1", "T-3")
    raised = lambda events: [x["text"] for x in review.build(events, 0, 1000, 1000)["items"] if x["raised"]]
    assert raised(base) == ["「no_access」出现在 2 张工单", "「send_file」出现在 2 张工单"]
    # 不做：不再提，但页面上还看得到这条和当时的备注
    s = review.build(base + [decide("gap:no_access", "dropped", 100, "客户现场的机器")], 0, 1000, 1000)
    item = next(x for x in s["items"] if x["key"] == "gap:no_access")
    assert (item["raised"], item["state"], item["note"]) == (False, "dropped", "客户现场的机器")
    # 已修：之后没再出现就不提；再出现一张就提，哪怕不到阈值
    fixed = base + [decide("gap:send_file", "fixed", 100)]
    assert raised(fixed) == ["「no_access」出现在 2 张工单"]
    assert "「send_file」标为已修后又出现在 1 张工单" in raised(fixed + gaps("send_file", "T-9", at=200))
    # 立项：仍然列着，看它降没降；改回待定也行，以最后一次为准
    assert "「send_file」出现在 2 张工单（已立项）" in raised(base + [decide("gap:send_file", "planned", 100)])
    assert raised(fixed + [decide("gap:send_file", "pending", 300)]) == raised(base)


def test_step_in_marked_fixed_only_looks_at_what_came_after():
    old = [ev("report", 1, state="ready"), ev("owner_step_in", 2), ev("ticket_end", 3, reason="completed")]
    assert [x["key"] for x in review.build(old, 0, 1000, 1000)["items"] if x["raised"]] == ["step_in"]
    fixed = old + [decide("step_in", "fixed", 100), ev("ticket_end", 200, ticket="T-9", reason="completed")]
    assert not any(x["raised"] for x in review.build(fixed, 0, 1000, 1000)["items"])
    again = fixed + [ev("report", 300, ticket="T-9", state="ready"), ev("owner_step_in", 301, ticket="T-9")]
    assert [x["text"] for x in review.build(again, 0, 1000, 1000)["items"] if x["raised"]] == ["本人主动下场比例标为已修后仍有 100%"]


def test_empty_period_renders_plainly():
    text = review.render(review.summarize([], now=100), since=0, until=100)
    assert "没有结束的工单" in text


def test_weekly_due_once_per_week_after_monday_9_beijing():
    assert review.weekly_due(bj(21, 8, 59), last="2026-W51") is False            # 周一 9 点前不发
    assert review.weekly_due(bj(21, 9), last="2026-W51") is True
    assert review.weekly_due(bj(21, 9, 1), last=review.week_id(bj(21, 9))) is False   # 本周发过
    assert review.weekly_due(bj(23, 3), last="2026-W51") is True                 # 周一没开机，周三补发
    assert review.weekly_due(bj(28, 8), last="2026-W52") is False                # 下周一 9 点前仍算上一期


def test_periods_cut_at_monday_9_beijing_and_dates_read_in_beijing_time():
    now = bj(22, 9, 8)                                                           # 周二上午
    ps = review.periods(bj(17, 13), now)                                         # 最早的事件在上周四
    assert [p["id"] for p in ps] == ["current", "2026-W52"]
    assert (ps[0]["since"], ps[0]["until"]) == (bj(21, 9), now)
    assert (ps[1]["since"], ps[1]["until"], ps[1]["label"]) == (bj(14, 9), bj(21, 9), "12-14 至 12-21")
    assert review.periods(None, now) == ps[:1]                                   # 还没有事件：只有本周
    assert "（12-14 至 12-21，北京时间）" in review.render(review.summarize([], now), bj(14, 9), bj(21, 9))
