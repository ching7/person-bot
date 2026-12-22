"""送进 router 会话的消息文本：候选卡片、后续消息通知、worker 报告、规则变更（spec §6.2）。"""
from __future__ import annotations

import re

from ..config import Config
from ..evals import Batch
from ..ids import short
from ..model import Report, Ticket, TicketState, Trigger

TEXT_LIMIT = 1500


def _who(actor: str, config: Config) -> str:
    name = next((p.name for p in config.whitelist if actor in (p.open_id, p.gitee)), None)
    return f"{name}（{actor}）" if name else actor


def _ticket_line(t: Ticket) -> str:
    last = t.reports[-1] if t.reports else None
    status = f"{t.state.value}" + (f"，最近报告 {last.state.value}：{last.summary[:60]}" if last else "")
    return f"- {short(t.id, t.seq)}（{t.id}）「{t.title}」{t.worker.value}，{status}"


def _group_lines(t: Trigger, config: Config, chat_names: dict[str, str]) -> str:
    """群消息附本群群名与人工说明（只放本条消息所在的群）；默认目录是技术判断，只给 worker。"""
    if t.chat_type != "group":
        return ""
    out = f"\n- 群：{chat_names.get(t.chat_id) or '（群名未知）'}（{t.chat_id}）"
    note = config.group(t.chat_id).note.strip()
    return out + (f"\n- 群说明（人工填写，仅供参考）：{note}" if note else "")


def candidate_card(batch: Batch, triggers: list[Trigger], thread_tickets: list[Ticket], config: Config, *,
                   recent: dict[str, list[Ticket]] | None = None, chat_names: dict[str, str] | None = None) -> str:
    lines = [f"[msg:{batch.eval_id}] 候选（eval_id={batch.eval_id}，话题 {batch.thread}，规则版本 v{batch.policy_version}）"]
    for t in triggers:
        text = t.text or ""
        if len(text) > TEXT_LIMIT:
            text = text[:TEXT_LIMIT] + f"……（原文长度 {len(t.text)}，用 pb read {t.id} 读全文）"
        lines.append(f"\n## trigger {t.id}\n- 发起人：{_who(t.actor, config)}\n- 接收方式：{t.addressed.value if t.addressed else '无'}"
                     f"\n- 会话：{t.chat_id}（{t.chat_type}）" + _group_lines(t, config, chat_names or {})
                     + f"\n- 正文：\n{text}")
        if t.source == "feishu" and not re.sub(r"@\S+", "", text).strip() and not t.meta.get("attachments"):
            lines.append(f"这条消息只 @ 了人、没有正文：要说的事多半在同一个人紧挨着发的消息里（图片、文件、上一句话）。"
                         f"先执行 pb read {t.id} --around 看前后各 5 条再决定，确实没有内容才 ignore。")
        unread = [x for x in thread_tickets if x.state == TicketState.ended
                  and any(i.trigger_id == t.id and i.handed_back and not i.read for i in x.inputs)]
        if unread:
            lines.append(f"这条消息在工单 {short(unread[0].id, unread[0].seq)} 结束时 worker 还没读到，所以放回来研判："
                         "是对该工单的追问或补充就 attach 回去（续跑原会话），另一件事才 accept。")
        candidates = (recent or {}).get(t.id, [])
        if candidates:
            lines.append("\n### 同群同发起人的近期工单候选\n" + "\n".join(_ticket_line(c) for c in candidates))
            lines.append("这是时间窗口筛选的候选，不是自动合并决定。即使没有引用或再次 @，明确接着上述任务的补充、"
                         "修改、追问也用 attach 保留原 worker 上下文；新主题用 accept，闲聊用 ignore。"
                         "多个候选无法区分时，用 pb reply --purpose ack --trigger " + t.id
                         + " 询问要继续哪张工单，再 ignore 本条等待澄清，不要猜。")
    if any(t.source == "web" for t in triggers):
        lines.append("\n演练场是本人主动发起的网页对话。闲聊和普通问答也需要回复：新话题用 qa 接单，明确追问接续已有工单。")
    lines.append("\n## 该话题已有的工单\n" + ("\n".join(_ticket_line(t) for t in thread_tickets) or "- 无"))
    lines.append("\n用 pb route 对上面每条 trigger 做一次决定（accept / attach / stop / ignore）。")
    return "\n".join(lines)


def follow_up_card(ticket: Ticket, trigger: Trigger) -> str:
    return (f"[msg:fu-{trigger.id}] 后续消息 {trigger.id} 已直接送给工单 {short(ticket.id, ticket.seq)}（{ticket.id}）"
            f"「{ticket.title}」：{(trigger.text or '')[:200]}\n只有对方明确要求停止时才用 pb route stop，其他情况不用处理。")


def report_card(ticket: Ticket, report: Report, seq: int, private: bool = False) -> str:
    """private：群工单的提问或受阻，程序已私聊林晓（这里只剩「回答某条消息」要 router 转达）。"""
    lines = [f"[msg:rp-{ticket.id}-{seq}] 工单 {short(ticket.id, ticket.seq)}（{ticket.id}）「{ticket.title}」"
             f"（{ticket.worker.value}，来源 {', '.join(ticket.channels)}）报告 {report.state.value}：{report.summary}"]
    if private:
        lines.append("其中的提问或受阻说明已由程序私聊林晓，不要发到群里。")
    elif ticket.attention:
        lines.append(f"待问的问题（attention 原样转发）：{ticket.attention.question}")
    if report.recommend and not report.question and not private:
        lines.append(f"worker 推荐的做法（转述受阻时带上）：{report.recommend}")
    if report.reply_to:
        lines.append(f"这是对 trigger {report.reply_to} 的回答（purpose=answer）。")
    lines.append("按规则用 pb reply 回复；dropped 不回复。")
    return "\n".join(lines)


def policy_card(version: int, note: str) -> str:
    return f"[msg:pol-{version}] 规则已更新到 v{version}：{note}。进行中的研判已作废并重新排队。"
