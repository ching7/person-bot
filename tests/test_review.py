"""定期复盘：从事件日志汇总指标。"""
import time

from person_bot import review


def ev(event, at, ticket="T-0042", chat="项目交付群", **data):
    return {"at": at, "event": event, "ticket": ticket, "chat": chat, "actor": "x", "data": data}


def test_parse_since():
    assert review.parse_since("7d") == 7 * 86400 and review.parse_since("24h") == 86400
    assert review.parse_since(" 90m ") == 5400


def test_summary_of_a_week_like_t0042():
    """T-0042：两次「发不了文件」、请求人追问、本人下场；另一张工单留了待办还没处理。"""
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
    assert s["gaps"] == [("send_file", 2)]
    assert s["step_in"] == 1 and s["step_in_rate"] == 0.5 and s["followup_rate"] == 0.5
    assert s["todo_created"] == 2 and s["todo_done"] == 1 and s["todo_slow"] == 1
    assert [(t, c) for t, c, _ in s["todo_open"]] == [("T-0043", "消保产研沟通")]
    assert s["files_sent"] == 1 and s["files_refused"] == 1 and s["notify_fail"] == 1
    text = review.render(s, since=0, now=4000)
    assert "send_file 2 次" in text and "「send_file」出现 2 次" in text       # 达到阈值，建议立项
    assert "本人下场比例 50%" in text and "还没处理：T-0043" in text


def test_empty_period_renders_plainly():
    text = review.render(review.summarize([], now=100), since=0, now=100)
    assert "没有结束的工单" in text


def test_weekly_due_once_per_week_after_monday_9():
    monday_8 = time.mktime((2026, 12, 21, 8, 0, 0, 0, 0, -1))
    monday_9 = monday_8 + 3600
    assert review.weekly_due(monday_8, last="2026-W51") is False       # 周一 9 点前不发
    assert review.weekly_due(monday_9, last="2026-W51") is True
    assert review.weekly_due(monday_9 + 60, last=review.week_id(monday_9)) is False   # 本周发过
    assert review.weekly_due(monday_9 + 2 * 86400, last="2026-W51") is True  # 周一没开机，周三补发
