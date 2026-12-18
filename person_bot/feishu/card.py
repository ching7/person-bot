"""回复卡片：卡片状态 → CardKit 2.0 卡片 JSON（纯函数，见流式卡片设计 §3）。"""
from __future__ import annotations

import re

CLOSE_TEXT = {"stopped": "已停止", "dropped": "已有人处理，无需回复", "handback": "已转到其他话题处理"}
CLOSED_DEFAULT = "已结束"
# 研判前先发的回执卡片（还没有工单）最后没接单时的收尾：标题 + 正文。不写 router 的内部理由。
DISMISS_TEXT = {
    "ignored": ("这条我先不单独回复", "这条消息我没有单独处理：可能已和相邻的消息并在一起处理，或者看起来不需要我跟进。\n"
                                 "需要我帮忙的话，请再 @ 我一次，把要做的事说具体一些。"),
    "unavailable": ("暂时没能处理", "这条消息我暂时没能处理，请稍后再 @ 我一次；着急的话请直接找本人。"),
    "stopped": ("已停止", "已按这条消息停止处理。"),
}
MAX_STEPS = 8
AGENT_LABELS = {"claude": "Claude Code", "codex": "Codex", "dsh": "DSH"}
COLORS = {"running": "blue", "waiting": "blue", "done": "green", "failed": "red", "closed": "grey"}


def _clock(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 60}:{s % 60:02d}"


def _title(row: dict, now: float) -> str:
    phase = row["phase"]
    if phase == "running":
        return f"正在处理 · {_clock(now - row['started_at'])}"
    if phase == "waiting":
        return "等待回复"
    if phase == "done":
        s = max(0, int((row.get("ended_at") or now) - row["started_at"]))
        return f"已完成 · {len(row['steps'])} 步 · 用时 {s // 60}分{s % 60}秒"
    if phase == "failed":
        return "没能完成"
    return row.get("note") or CLOSED_DEFAULT


def _plain(text: str) -> str:
    """ack、步骤、问题当纯文本显示：转义尖括号，防止 <at>、<a> 等标签被渲染（例如借步骤 @ 全员）。"""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def steps_text(row: dict) -> str:
    """过程使用统一的图标、序号与短标题；保留工作说明的 Markdown 强调。"""
    steps, phase = row["steps"], row["phase"]
    blocks = ["**🧭 思路与进展**"]
    if row.get("ack"):
        blocks.append("> 💬 " + _plain(" ".join(row["ack"].split())))
    hidden = max(0, len(steps) - MAX_STEPS)
    if hidden:
        blocks.append(f"_前面还有 {hidden} 步，仅展示最近进展。_")
    for index, text in enumerate(steps[hidden:], hidden + 1):
        current = phase == "running" and index == len(steps)
        icon, label = ("🔄", "当前处理") if current else ("✅", "已完成")
        if index == len(steps) and phase in ("failed", "closed"):
            icon, label = ("⚠️", "处理受阻") if phase == "failed" else ("⏹️", "已停止")
        text = _plain(" ".join(text.split()))
        parts = re.split(r"[：:]", text, maxsplit=1)
        if len(parts) == 2 and 0 < len(parts[0]) <= 18 and parts[1].strip():
            label, text = parts[0], parts[1].strip()
        blocks.append(f"{icon} **{index}. {label}**\n{text}")
    if phase == "waiting":
        blocks.append(f"⏳ **等待回复**\n{_plain(row.get('note') or '')}")
    return "\n\n".join(blocks)


def render(row: dict, now: float) -> dict:
    steps = {"tag": "markdown", "element_id": "steps", "content": steps_text(row)}
    if row["phase"] == "done":
        steps = {"tag": "collapsible_panel", "element_id": "panel", "expanded": False,
                 "header": {"title": {"tag": "markdown", "content": f"✅ 处理过程 · {len(row['steps'])} 步"}},
                 "elements": [steps]}
    if row["phase"] in ("running", "waiting", "done", "closed"):
        body = row.get("answer") or " "
    elif row["phase"] == "failed":
        body = row.get("note") or " "
    else:
        body = " "
    elements = [steps, {"tag": "hr"}]
    if row["phase"] == "closed" and not row.get("ack") and not row["steps"] and row.get("answer"):
        elements = []  # 没接单的回执卡片：只留一句说明，不摆空的「思路与进展」
    if elements and (row.get("answer") or row["phase"] == "done"):
        elements.append({"tag": "markdown", "element_id": "answer_title",
                         "content": "**📋 处理结果**" if row["phase"] == "done" else "**📝 正在整理**"})
    elements.append({"tag": "markdown", "element_id": "answer", "content": body})
    agent = AGENT_LABELS.get(row.get("agent"))
    if agent and row["phase"] in ("done", "failed"):
        elements.append({"tag": "markdown", "element_id": "agent", "content": f"🤖 **输出 Agent：{agent}**"})
    return {"schema": "2.0", "config": {"update_multi": True, "streaming_mode": False},
            "header": {"template": COLORS[row["phase"]], "title": {"tag": "plain_text", "content": _title(row, now)}},
            "body": {"elements": elements}}
