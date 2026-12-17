"""定期复盘：读业务事件日志（events.py），出一页周报，用来决定下一步改什么。

迭代规则：同一类 gap 在周期内出现 GAP_ALERT 次及以上，或本人下场的工单比例超过 STEP_IN_ALERT，就该立一项改进；
改完后看下一期同一指标有没有降。
"""
from __future__ import annotations

import re
import time
from collections import Counter

GAP_ALERT = 2
STEP_IN_ALERT = 0.2
TODO_SLOW_S = 30 * 60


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


def summarize(events: list[dict], now: float) -> dict:
    """把一段时间的事件汇成指标。只统计本段时间内结束的工单；待办的未处理数按 now 判断。"""
    by = lambda name: [e for e in events if e["event"] == name]
    ended = by("ticket_end")
    tickets = {e["ticket"] for e in ended if e.get("ticket")}
    completed = [e for e in ended if e["data"].get("reason") in ("completed", "merged")]
    stepped = {e["ticket"] for e in by("owner_step_in") if e.get("ticket")}
    followed = {e["ticket"] for e in by("followup") if e.get("ticket")}
    created = [e for e in by("owner_todo") if e["data"].get("stage") == "created"]
    done = [e for e in by("owner_todo") if e["data"].get("stage") == "done"]
    done_tickets = Counter(e["ticket"] for e in done)
    open_todos = []
    for e in created:  # 按工单号配对：一条完成记录抵一条创建记录
        if done_tickets[e["ticket"]] > 0:
            done_tickets[e["ticket"]] -= 1
        else:
            open_todos.append(e)
    files = by("file")
    gaps = Counter(e["data"].get("kind") or "未分类" for e in by("gap"))
    return {
        "tickets": len(tickets), "completed": len(completed),
        "avg_duration_s": _avg([e["data"]["duration_s"] for e in ended if e["data"].get("duration_s") is not None]),
        "by_chat": Counter(e.get("chat") or "未知" for e in ended).most_common(),
        "gaps": gaps.most_common(),
        "gap_notes": [(e.get("ticket"), e["data"].get("kind"), e["data"].get("text")) for e in by("gap")][-10:],
        "todo_created": len(created), "todo_done": len(done),
        "todo_avg_s": _avg([e["data"]["took_s"] for e in done if e["data"].get("took_s") is not None]),
        "todo_slow": sum(1 for e in done if (e["data"].get("took_s") or 0) > TODO_SLOW_S),
        "todo_open": [(e.get("ticket"), e.get("chat"), now - e["at"]) for e in open_todos],
        "step_in": len(stepped), "step_in_rate": len(stepped & tickets) / len(tickets) if tickets else 0.0,
        "followup": len(followed), "followup_rate": len(followed & tickets) / len(tickets) if tickets else 0.0,
        "files_sent": sum(1 for e in files if e["data"].get("sent")),
        "files_refused": sum(1 for e in files if not e["data"].get("sent")),
        "archive_failed": sum(1 for e in files if e["data"].get("archive_error")),
        "effects": Counter(e["data"].get("kind") or "未分类" for e in by("effect")).most_common(),
        "effect_notes": [(e.get("ticket"), e["data"].get("kind"), e["data"].get("text")) for e in by("effect")][-10:],
        "notify_fail": len(by("notify_fail")),
        "rewrites": sum(1 for e in by("report") if e["data"].get("rejected")),
    }


def render(s: dict, since: float, now: float) -> str:
    day = lambda t: time.strftime("%m-%d", time.localtime(t))
    lines = [f"person-bot 复盘（{day(since)} 至 {day(now)}）", ""]
    if not s["tickets"] and not s["todo_created"] and not s["gaps"]:
        return "\n".join(lines + ["这段时间没有结束的工单，也没有待办和能力缺口记录。"])
    lines += [f"工单 {s['tickets']} 张，完成 {s['completed']} 张，平均用时 {_dur(s['avg_duration_s'])}。"]
    if s["by_chat"]:
        lines.append("按会话：" + "、".join(f"{c} {n}" for c, n in s["by_chat"][:6]))
    lines += ["", f"本人下场 {s['step_in']} 张（{s['step_in_rate']:.0%}），"
                  f"对方在结果后追问 {s['followup']} 张（{s['followup_rate']:.0%}）。"]
    lines += ["", f"本人待办：新增 {s['todo_created']} 条，处理 {s['todo_done']} 条，平均响应 {_dur(s['todo_avg_s'])}，"
                  f"超过 30 分钟才处理的 {s['todo_slow']} 条。"]
    for ticket, chat, age in s["todo_open"]:
        lines.append(f"  还没处理：{ticket}（{chat}），已等 {_dur(age)}")
    lines += ["", "能力缺口（worker 说做不到的事）：" + ("、".join(f"{k} {n} 次" for k, n in s["gaps"]) or "无")]
    for ticket, kind, text in s["gap_notes"]:
        lines.append(f"  {ticket} [{kind}] {text or ''}")
    lines += ["", f"文件交付：发出 {s['files_sent']} 个，拦下 {s['files_refused']} 个，留档失败 {s['archive_failed']} 个。"]
    lines += ["", "工单之外的动作：" + ("、".join(f"{k} {n} 次" for k, n in s["effects"]) or "无")]
    for ticket, kind, text in s["effect_notes"]:
        lines.append(f"  {ticket} [{kind}] {text or ''}")
    lines += ["", f"没送达的通知或回复：{s['notify_fail']} 条。"]
    todo = [f"「{k}」出现 {n} 次" for k, n in s["gaps"] if n >= GAP_ALERT]
    if s["tickets"] and s["step_in_rate"] > STEP_IN_ALERT:
        todo.append(f"本人下场比例 {s['step_in_rate']:.0%}，超过 {STEP_IN_ALERT:.0%}")
    if s["todo_open"]:
        todo.append(f"{len(s['todo_open'])} 条本人待办还没处理")
    lines += ["", "建议立项：" + ("；".join(todo) if todo else "本期没有达到阈值的项。")]
    return "\n".join(lines)


def week_id(now: float) -> str:
    return time.strftime("%G-W%V", time.localtime(now))


def weekly_due(now: float, last: str | None) -> bool:
    """每周一 9 点之后发一次；服务周一没开的，本周内补发。"""
    lt = time.localtime(now)
    return week_id(now) != last and (lt.tm_wday > 0 or lt.tm_hour >= 9)
