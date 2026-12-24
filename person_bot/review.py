"""定期复盘：读业务事件日志（events.py），出一页周报，用来决定下一步改什么。

迭代规则：同一类 gap 在周期内出现在 GAP_ALERT 张及以上工单、被点踩的工单达到 DOWN_ALERT 张，
或本人主动下场的工单比例超过 STEP_IN_ALERT，就该立一项改进；
本人对每条建议的处理结论（立项、已修、不做）记成 review_item 事件，标了已修的只看之后有没有再出现。

时间一律按北京时间，与本机时区无关：每周一 9 点切一期，周报在这之后发。
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))
GAP_ALERT = 2
STEP_IN_ALERT = 0.2
DOWN_ALERT = 2
TODO_SLOW_S = 30 * 60
STATES = {"pending": "待定", "planned": "立项", "fixed": "已修", "dropped": "不做"}  # 对一条建议的处理结论
ITEM_KEY = re.compile(r"gap:\w+|step_in|feedback_down")
NOTE_LIMIT = 200
PERIODS = 26  # 后台最多列多少期


def parse_since(text: str) -> float:
    """「7d」「24h」「90m」→ 秒。"""
    m = re.fullmatch(r"\s*(\d+)\s*([dhm])\s*", text or "")
    if not m:
        raise ValueError("--since 写成 7d、24h、90m 这样")
    return int(m.group(1)) * {"d": 86400, "h": 3600, "m": 60}[m.group(2)]


def _dur(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} 秒"
    if seconds < 3600:
        return f"{seconds // 60} 分钟"
    return f"{seconds / 3600:.1f} 小时"


def _avg(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def _day(t: float) -> str:
    return datetime.fromtimestamp(t, BEIJING).strftime("%m-%d")


def decisions(events: list[dict]) -> dict[str, dict]:
    """每条建议最近一次的处理结论（后台「统计」里记的 review_item 事件）。"""
    out = {}
    for e in events:
        if e["event"] == "review_item" and e["data"].get("key"):
            out[e["data"]["key"]] = {"state": e["data"].get("state"), "note": e["data"].get("note") or "", "at": e["at"]}
    return out


def _step_ins(events: list[dict]) -> list[tuple[float, str, bool]]:
    """本人在工单话题里发话：(时间, 工单, 是不是被请来的)。
    bot 刚向她提过问、报过受阻或留了待办，她来答复是流程的一部分；其余才算主动下场。"""
    asked, out = {}, []
    for e in events:
        if e["event"] == "report":
            d = e["data"]
            asked[e.get("ticket")] = d.get("state") == "blocked" or bool(d.get("question") or d.get("owner_todo"))
        elif e["event"] == "owner_step_in" and e.get("ticket"):
            out.append((e["at"], e["ticket"], asked.get(e["ticket"], False)))
    return out


def stepped_in(events: list[dict]) -> set[str]:
    """本人主动下场的工单（不含她在答复 bot 的提问、受阻或待办）。统计页「你主动介入」用同一口径。"""
    return {t for _, t, asked in _step_ins(events) if not asked}


def followed_up(events: list[dict]) -> set[str]:
    """对方在结果之后又追问的工单。统计页「答完没再追问」用同一口径。"""
    return {e["ticket"] for e in events if e["event"] == "followup" and e.get("ticket")}


def item_tickets(events: list[dict]) -> dict[str, list[str]]:
    """每条建议涉及哪些工单（后台「统计」里点「看这几张」用），键与 _items 的 key 一致。"""
    out: dict[str, set] = {"step_in": stepped_in(events),
                           "feedback_down": {t for t, x in _feedback(events).items() if x["down"] and t}}
    for e in events:
        if e["event"] == "gap" and e.get("ticket"):
            out.setdefault(f"gap:{e['data'].get('kind') or '未分类'}", set()).add(e["ticket"])
    return {k: sorted(v) for k, v in out.items() if v}


def _open_todos(todos: list[dict]) -> list[dict]:
    """还没处理的待办：创建和完成都带待办 id 的按 id 配对；旧事件没有 id，按工单号一条完成抵一条创建。"""
    stage = lambda name: [e for e in todos if e["data"].get("stage") == name]
    ids = {e["data"].get("todo") for e in stage("created")} - {None}
    done_ids = {e["data"].get("todo") for e in stage("done")} & ids
    spare = Counter(e.get("ticket") for e in stage("done") if e["data"].get("todo") not in ids)
    out = []
    for e in stage("created"):
        if e["data"].get("todo") in done_ids:
            continue
        if not e["data"].get("todo") and spare[e.get("ticket")] > 0:
            spare[e.get("ticket")] -= 1
            continue
        out.append(e)
    return out


def _feedback(events: list[dict]) -> dict[str, dict]:
    """结果卡片上的点赞、点踩，按工单汇总。一张卡片出了新结果可以重新评价：同一个人在同一张卡片上只算最后一次。"""
    last = {(e["data"].get("card"), e["data"].get("voter")): e for e in events if e["event"] == "feedback"}
    out: dict[str, dict] = {}
    for e in last.values():
        x = out.setdefault(e.get("ticket"), {"ticket": e.get("ticket"), "chat": e.get("chat"), "cli": e["data"].get("cli"),
                                             "up": 0, "down": 0, "requester_down": False, "down_at": 0})
        vote = e["data"]["vote"]
        x[vote] += 1
        if vote == "down":
            x["down_at"] = max(x["down_at"], e["at"])
            x["requester_down"] = x["requester_down"] or e.get("actor") == "requester"
    return out


def _items(gaps: list[tuple[float, str, str]], steps: list[tuple[float, str, bool]], ends: dict[str, float],
           decided: dict[str, dict], downs: list[float] = ()) -> list[dict]:
    """达到阈值的建议。raised 的进周报；标了不做的不再提，标了已修的只看标记之后。"""
    def item(key: str, text: str, again: str | None, hit: bool) -> dict | None:
        d = decided.get(key) or {}
        state = d.get("state") if d.get("state") in STATES else "pending"
        if state == "fixed" and again:
            text, raised = again, True
        elif not hit:
            return None
        else:
            raised = state in ("pending", "planned")
        return {"key": key, "text": text + ("（已立项）" if state == "planned" else ""), "raised": raised,
                "state": state, "note": d.get("note") or "", "decided_at": d.get("at")}

    def rate(since: float) -> float:
        tickets = {t for t, at in ends.items() if at > since}
        active = {t for at, t, asked in steps if at > since and not asked}
        return len(active & tickets) / len(tickets) if tickets else 0.0

    out = []
    for kind in sorted({k for _, _, k in gaps}):
        n = len({t for _, t, k in gaps if k == kind})
        fixed_at = (decided.get(f"gap:{kind}") or {}).get("at") or 0
        m = len({t for at, t, k in gaps if k == kind and at > fixed_at})
        out.append(item(f"gap:{kind}", f"「{kind}」出现在 {n} 张工单",
                        f"「{kind}」标为已修后又出现在 {m} 张工单" if m else None, n >= GAP_ALERT))
    fixed_at = (decided.get("step_in") or {}).get("at") or 0
    out.append(item("step_in", f"本人主动下场比例 {rate(0):.0%}，超过 {STEP_IN_ALERT:.0%}",
                    f"本人主动下场比例标为已修后仍有 {rate(fixed_at):.0%}" if rate(fixed_at) > STEP_IN_ALERT else None,
                    rate(0) > STEP_IN_ALERT))
    fixed_at = (decided.get("feedback_down") or {}).get("at") or 0
    m = sum(1 for at in downs if at > fixed_at)
    out.append(item("feedback_down", f"{len(downs)} 张工单的结果被点了踩",
                    f"点踩标为已修后又有 {m} 张工单被点踩" if m else None, len(downs) >= DOWN_ALERT))
    return [x for x in out if x]


def summarize(events: list[dict], now: float, decided: dict[str, dict] | None = None) -> dict:
    """把一段时间的事件汇成指标。只统计本段时间内结束的工单；待办的未处理数按 now 判断。
    追问续跑会让一张工单结束多次：工单数、用时、按会话都按工单算，取最后一次结束。"""
    by = lambda name: [e for e in events if e["event"] == name]
    ended = by("ticket_end")
    last = {e["ticket"]: e for e in ended if e.get("ticket")}
    tickets = set(last)
    work = Counter()
    for e in by("turn"):
        work[e.get("ticket")] += e["data"].get("duration_s") or 0
    steps = _step_ins(events)
    active, asked = stepped_in(events), {t for _, t, a in steps if a}
    followed = followed_up(events)
    todos = by("owner_todo")
    created = [e for e in todos if e["data"].get("stage") == "created"]
    done = [e for e in todos if e["data"].get("stage") == "done"]
    files = by("file")
    name = lambda e: (e.get("ticket"), e["data"].get("name"))
    holds = [e for e in files if e["data"].get("held") or e["data"].get("refused")]  # 拦下等本人决定，不算发送失败
    held = {(e.get("ticket"), e["data"].get("name") or e["data"].get("held") or e["data"].get("refused")) for e in holds}
    failed = {name(e) for e in files if e["data"].get("sent") is False and e not in holds}
    sent = {name(e) for e in files if e["data"].get("sent")} | ({name(e) for e in files if e["data"].get("queued")} - failed)
    gaps = {(e.get("ticket"), e["data"].get("kind") or "未分类"): e for e in by("gap")}  # 同一工单同一类只算一次
    voted = _feedback(events)
    downs = [x for x in voted.values() if x["down"]]
    return {
        "tickets": len(tickets), "ends": len(ended),
        "completed": sum(1 for e in last.values() if e["data"].get("reason") in ("completed", "merged")),
        "avg_duration_s": _avg([e["data"]["duration_s"] for e in last.values() if e["data"].get("duration_s") is not None]),
        "work_avg_s": _avg([work[t] for t in tickets if work[t]]),
        "by_chat": Counter(e.get("chat") or "未知" for e in last.values()).most_common(),
        "gaps": Counter(kind for _, kind in gaps).most_common(),
        "gap_notes": [(t, kind, e["data"].get("text")) for (t, kind), e in gaps.items()][-10:],
        "todo_created": len(created), "todo_done": len(done),
        "todo_avg_s": _avg([e["data"]["took_s"] for e in done if e["data"].get("took_s") is not None]),
        "todo_slow": sum(1 for e in done if (e["data"].get("took_s") or 0) > TODO_SLOW_S),
        "todo_open": [(e.get("ticket"), e.get("chat"), now - e["at"]) for e in _open_todos(todos)],
        "step_in": len(active), "step_in_rate": len(active & tickets) / len(tickets) if tickets else 0.0,
        "step_in_asked": len(asked - active),
        "followup": len(followed), "followup_rate": len(followed & tickets) / len(tickets) if tickets else 0.0,
        "feedback_tickets": len(voted), "feedback_rate": len(set(voted) & tickets) / len(tickets) if tickets else 0.0,
        "votes_up": sum(x["up"] for x in voted.values()), "votes_down": sum(x["down"] for x in voted.values()),
        "feedback_down": downs,
        "files_sent": len(sent), "files_refused": len(held), "files_failed": len(failed - sent),
        "archive_failed": sum(1 for e in files if e["data"].get("archive_error")),
        "effects": Counter(e["data"].get("kind") or "未分类" for e in by("effect")).most_common(),
        "effect_notes": [(e.get("ticket"), e["data"].get("kind"), e["data"].get("text")) for e in by("effect")][-10:],
        "notify_fail": len(by("notify_fail")),
        "items": _items([(e["at"], t, kind) for (t, kind), e in gaps.items()], steps,
                        {t: e["at"] for t, e in last.items()}, decided or {}, [x["down_at"] for x in downs]),
    }


def build(events: list[dict], since: float, until: float, now: float) -> dict:
    """events 是全部事件：处理结论要看历史上记过的，指标只算 [since, until)。"""
    return summarize([e for e in events if since <= e["at"] < until], now, decisions(events))


def render(s: dict, since: float, until: float) -> str:
    lines = [f"person-bot 复盘（{_day(since)} 至 {_day(until)}，北京时间）", ""]
    if not s["tickets"] and not s["todo_created"] and not s["gaps"] and not s["feedback_tickets"]:
        return "\n".join(lines + ["这段时间没有结束的工单，也没有待办和能力缺口记录。"])
    again = f"（追问后续跑，共结束 {s['ends']} 次）" if s["ends"] > s["tickets"] else ""
    work = f"，其中 worker 干活平均 {_dur(s['work_avg_s'])}" if s["work_avg_s"] is not None else ""
    lines += [f"工单 {s['tickets']} 张，完成 {s['completed']} 张{again}，从开单到结束平均 {_dur(s['avg_duration_s'])}{work}。"]
    if s["by_chat"]:
        lines.append("按会话：" + "、".join(f"{c} {n}" for c, n in s["by_chat"][:6]))
    asked = f"另有 {s['step_in_asked']} 张是她在答复 bot 的提问、受阻或待办；" if s["step_in_asked"] else ""
    lines += ["", f"本人主动下场 {s['step_in']} 张（{s['step_in_rate']:.0%}），{asked}"
                  f"对方在结果后追问 {s['followup']} 张（{s['followup_rate']:.0%}）。"]
    lines += ["", f"点赞点踩：收到反馈的工单 {s['feedback_tickets']} 张（占本期结束工单的 {s['feedback_rate']:.0%}），"
                  f"👍 {s['votes_up']} 票，👎 {s['votes_down']} 票。" if s["feedback_tickets"] else "点赞点踩：还没有收到反馈。"]
    for x in s["feedback_down"]:
        who = "，其中发起人点了踩" if x["requester_down"] else ""
        lines.append(f"  被点踩：{x['ticket']} [{x['cli'] or '未知'}]（{x['chat']}）👍 {x['up']} 👎 {x['down']}{who}")
    lines += ["", f"本人待办：新增 {s['todo_created']} 条，处理 {s['todo_done']} 条，平均响应 {_dur(s['todo_avg_s'])}，"
                  f"超过 30 分钟才处理的 {s['todo_slow']} 条。"]
    for ticket, chat, age in s["todo_open"]:
        lines.append(f"  还没处理：{ticket}（{chat}），已等 {_dur(age)}")
    lines += ["", "能力缺口（worker 说做不到的事，按工单计）：" + ("、".join(f"{k} {n} 张" for k, n in s["gaps"]) or "无")]
    for ticket, kind, text in s["gap_notes"]:
        lines.append(f"  {ticket} [{kind}] {text or ''}")
    lines += ["", f"文件交付：发出 {s['files_sent']} 个，拦下等本人决定 {s['files_refused']} 个，"
                  f"没发出去 {s['files_failed']} 个，留档失败 {s['archive_failed']} 个。"]
    lines += ["", "工单之外的动作：" + ("、".join(f"{k} {n} 次" for k, n in s["effects"]) or "无")]
    for ticket, kind, text in s["effect_notes"]:
        lines.append(f"  {ticket} [{kind}] {text or ''}")
    lines += ["", f"没送达的通知或回复：{s['notify_fail']} 条。"]
    todo = [x["text"] for x in s["items"] if x["raised"]]
    if s["todo_open"]:
        todo.append(f"{len(s['todo_open'])} 条本人待办还没处理")
    lines += ["", "建议立项：" + ("；".join(todo) if todo else "本期没有达到阈值的项。"),
              "每条建议的处理结论记在后台「统计」，标了已修或不做的下期不再重复提。"]
    return "\n".join(lines)


def week_id(now: float) -> str:
    return datetime.fromtimestamp(now, BEIJING).strftime("%G-W%V")


def week_start(now: float) -> float:
    """now 所在这一期的起点：最近一个已经过去的周一 9 点。"""
    dt = datetime.fromtimestamp(now, BEIJING)
    start = (dt - timedelta(days=dt.weekday())).replace(hour=9, minute=0, second=0, microsecond=0)
    return (start if start <= dt else start - timedelta(days=7)).timestamp()


def weekly_due(now: float, last: str | None) -> bool:
    """每周一 9 点之后发一次；服务周一没开的，本周内补发。"""
    return week_id(week_start(now)) != last


def periods(first: float | None, now: float) -> list[dict]:
    """后台列的各期，新的在前：第一项是本周至今，其后每期是一份周报覆盖的 7 天，直到最早的事件。"""
    start = week_start(now)
    out = [{"id": "current", "since": start, "until": now, "label": "本周至今"}]
    while first is not None and start > first and len(out) < PERIODS:
        out.append({"id": week_id(start), "since": start - 7 * 86400, "until": start,
                    "label": f"{_day(start - 7 * 86400)} 至 {_day(start)}"})
        start -= 7 * 86400
    return out
