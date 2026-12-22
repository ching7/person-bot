"""worker 的 pb 命令与 CLI 回调的服务端实现（spec §7.3，替代 superagent 的 orchestrator_* worker 工具）。"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Callable

from .model import AssignmentState, Report, ReportState, Ticket
from .cards import CARD_WORKERS
from .workers import profile
from .store import Store

SUMMARY_LIMIT = 500
# 最终结果只写要素（结论、依据、下一步、注意）。超了退回让 worker 精简：光靠提示词挡不住长篇大论（T-0014）。
# 群里按类型表的 result_limit；私聊可以稍详细，但也有上限
DM_RESULT_LIMIT = 1500
# 提问、受阻都要带推荐做法：对方（群工单是林晓本人）看到的不能只是一个问句（2026-12-21，T-0054）
QUESTION_LIMIT, RECOMMEND_LIMIT = 300, 200
NEED_RECOMMEND = ("提问或报 blocked 时必须带 --recommend \"<你推荐怎么办，带一句理由>\"。"
                  "先自己判断出一个推荐做法，对方只需要同意或改一句。")
TOO_LONG = ("{where}的最终结果最多 {limit} 字，现在 {n} 字。按「结论 → 依据（≤3 条）→ 下一步 → 注意」重写，"
            "去掉排查经过、已做检查清单、文件路径与行号、代码片段；细节等对方追问再答。")


def last_assistant_text(transcript: str | None) -> str:
    """claude 会话记录（JSONL）里最后一条 assistant 文本。"""
    if not transcript:
        return ""
    try:
        lines = Path(transcript).read_text(errors="ignore").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("type") != "assistant":
            continue
        content = (d.get("message") or {}).get("content")
        texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"] \
            if isinstance(content, list) else [content or ""]
        text = "".join(texts).strip()
        if text:
            return text
    return ""


NOTE_KINDS = {"gap": ("send_file", "no_access", "no_repo", "need_decision", "tool_missing", "other"),
              "effect": ("ssh", "drive_upload", "permission_change", "local_service", "write_outside", "other")}
NOTE_LIMIT = 120
WORKER_CMDS = {"ack", "report", "handback", "unrelated", "read", "step", "answer", "workspace", "repos", "grant", "file", "gap", "effect"}
# router 只做路由：查仓库、选目录是技术判断，交给 worker（分工设计 2026-11-10）
ROUTER_CMDS = {"route", "reply", "read", "tickets", "ticket", "requeue", "unsubscribe", "stop"}


class PbApi:
    def __init__(self, store: Store, tickets, clock: Callable[[], float] = time.time, router=None,
                 is_router: Callable[[str], bool] = lambda token: False, cards=None):
        self.store, self.tickets, self.clock = store, tickets, clock
        self.router, self.is_router = router, is_router
        self.cards = cards  # pb step 写到回复卡片（流式卡片设计 §4.2）
        self.grant = None   # Admin.grant：林晓在工单里让 bot 加白名单（启动时接上）
        self.files = None   # FileDelivery：worker 把产出的文件发回原话题（启动时接上）
        self.attachments = None  # Attachments：pb read --around 给相邻消息的附件补本地路径（启动时接上）

    def _ticket(self, token: str) -> Ticket | None:
        if not token:
            return None
        with self.store.tx() as tx:
            t = self.tickets.find(tx, token=token)
        if t is None or t.assignments[-1].state != AssignmentState.running:
            return None
        return t

    def _too_long(self, t: Ticket, text: str) -> str | None:
        """最终结果（含分段推送的累计正文）超过字数上限时返回退回说明。PR 等非飞书来源不限。"""
        with self.store.tx() as tx:
            trigger = tx.get("trigger", t.mandate.trigger_id) or {}
        chat = trigger.get("chat_type")
        if chat not in ("group", "p2p"):
            return None
        group = profile(t.worker).result_limit
        limit, where = (group, "群里") if chat == "group" else (max(group, DM_RESULT_LIMIT), "私聊")
        return TOO_LONG.format(where=where, limit=limit, n=len(text)) if len(text) > limit else None

    def _grant(self, t: Ticket, body: dict, now: float) -> tuple[int, dict]:
        """只认这张工单里的消息：开单那条或送达的后续消息；是不是林晓本人由 Admin.grant 判断。"""
        if self.grant is None:
            return 503, {"error": "授权未接入"}
        tid = body.get("trigger_id") or ""
        own = {t.mandate.trigger_id} | {i.trigger_id for i in t.inputs if i.kind == "trigger" and i.trigger_id}
        if tid not in own:
            return 403, {"error": "--trigger 必须是本工单里林晓发的那条消息"}
        with self.store.tx() as tx:
            trigger = tx.get("trigger", tid) or {}
        who = body.get("who") or []
        return self.grant(trigger, [who] if isinstance(who, str) else list(who), now)

    def handle(self, cmd: str, token: str, body: dict) -> tuple[int, dict]:
        if self.is_router(token):
            if cmd == "repos":
                return 403, {"error": "pb repos 已移给 worker：在哪个仓库干由 worker 判断，router 只决定接不接、接什么活"}
            if cmd not in ROUTER_CMDS or self.router is None:
                return 403, {"error": f"router 不能用 {cmd}"}
            return self.router.handle(cmd, body)
        t = self._ticket(token)
        if t is None:
            return 401, {"error": "badToken"}
        if cmd not in WORKER_CMDS:
            return 403, {"error": f"worker 不能用 {cmd}"}
        target = body.get("reply_to") if cmd == "report" else body.get("trigger_id")
        if cmd in {"ack", "handback", "grant"} or (cmd in {"report", "answer", "step"} and target):
            if not target or not t.owns(target):
                return 403, {"error": "消息不属于本工单，或仅作上下文"}
        if cmd == "read":
            ident = body["id"]
            if ident != t.id and ident not in t.subscriptions and not any(
                    i.kind == "trigger" and i.trigger_id == ident for i in t.inputs):
                return 403, {"error": "只能读取本工单的输入和订阅话题"}
        now = self.clock()
        with self.store.tx() as tx:  # 活动心跳：执行器据此判断疑似卡住
            self.tickets.assignment_update(tx, t.id, active_at=now)
        if cmd == "ack":
            return 200, {"queued": self.tickets.ack(t.id, body["trigger_id"], body["text"], now)}
        if cmd == "report":
            err = self._too_long(t, body.get("summary") or "") if body.get("state") == "ready" else None
            question, recommend = (body.get("question") or "").strip(), (body.get("recommend") or "").strip()
            if not err and (question or body.get("state") == "blocked") and not recommend:
                err = NEED_RECOMMEND
            if not err and len(question) > QUESTION_LIMIT:
                err = f"--question 最多 {QUESTION_LIMIT} 字，现在 {len(question)} 字。只问一件事，背景放 --summary。"
            if not err and len(recommend) > RECOMMEND_LIMIT:
                err = f"--recommend 最多 {RECOMMEND_LIMIT} 字，现在 {len(recommend)} 字。写做法和一句理由即可。"
            if err:
                return 400, {"error": err}
            try:
                r = Report(ReportState(body["state"]), body.get("summary") or "", now, question or None,
                           body.get("reply_to"), body.get("pr"), body.get("owner_todo"), body.get("owner_options"),
                           recommend or None)
                self.tickets.report(t.id, r, now)
            except (ValueError, KeyError) as e:
                return 400, {"error": str(e)}
            with self.store.tx() as tx:
                self.tickets.assignment_update(tx, t.id, reported_at=now)
            return 200, {"ok": True}
        if cmd == "handback":
            if not self.tickets.handback(t.id, body["trigger_id"], body.get("reason", ""), now):
                return 403, {"error": "只能交回本工单仍持有的后续消息"}
            return 200, {"ok": True}
        if cmd == "unrelated":
            with self.store.tx() as tx:
                self.tickets.unsubscribe(tx, t.id, body["thread"])
            return 200, {"ok": True}
        if cmd == "read":
            return 200, self._read(t, body["id"], bool(body.get("around")))
        if cmd == "grant":
            return self._grant(t, body, now)
        if cmd in ("gap", "effect"):  # 只进事件日志，供复盘；text 是 worker 自己写的一句话，不是消息正文
            kind, text = str(body.get("kind") or "").strip(), str(body.get("text") or "").strip()
            if kind not in NOTE_KINDS[cmd] or not text:
                return 400, {"error": f"用法：pb {cmd} --kind <{'|'.join(NOTE_KINDS[cmd])}> --text \"<一句话>\""}
            with self.store.tx() as tx:
                self.tickets.event(tx, t, cmd, now, "worker", kind=kind, text=text[:NOTE_LIMIT])
            return 200, {"ok": True}
        if cmd == "file":
            if self.files is None:
                return 503, {"error": "文件交付未接入"}
            return self.files.deliver(t, body, now)
        if cmd == "workspace":
            return self.tickets.request_workspace(t.id, body, now)
        if cmd == "repos":
            repos = getattr(self.tickets, "repos", None)
            found = repos.search(str(body.get("keyword") or ""), now) if repos else []
            return 200, {"repos": [{"path": r.path, "desc": r.desc, "active_at": getattr(r, "active_at", None),
                                    "local": bool(r.local)} for r in found]}
        if cmd == "answer":
            if self.cards is None:
                return 200, {"ok": True, "shown": False}
            err = self._too_long(t, body.get("text") or "")
            if err:
                return 400, {"error": err}
            try:
                with self.store.tx() as tx:
                    shown = self.cards.answer(tx, t.id, body.get("text"), now, body.get("trigger_id"))
            except ValueError as e:
                return 400, {"error": str(e)}
            return 200, {"ok": True, "shown": shown}
        if cmd == "step":  # 飞书工单把步骤写到同一张卡片
            if self.cards is None or t.worker.value not in CARD_WORKERS:
                return 200, {"ok": True, "shown": False}
            try:
                with self.store.tx() as tx:
                    shown = self.cards.step(tx, t.id, body.get("text") or "", now, body.get("trigger_id"))
            except ValueError as e:
                return 400, {"error": str(e)}
            return 200, {"ok": True, "shown": shown}
        return 404, {"error": f"未知命令 {cmd}"}

    def _read(self, t: Ticket, ident: str, around: bool = False) -> dict:
        inputs = {i.trigger_id for i in t.inputs if i.kind == "trigger"}
        with self.store.tx() as tx:
            if ident == t.id:
                return {"ticket": t.to_json()}
            if ident not in inputs:
                msgs = [r for r in tx.select("trigger", order="at")
                        if r["id"] in inputs and ident in r.get("threads", [])][-50:]
                return {"thread": ident, "messages": msgs}
            row = tx.get("trigger", ident)
            turns = self.tickets.around(tx, row, self.tickets.configs.current()) if around else None
        if turns is None:
            return {"trigger": row}
        for turn in turns if self.attachments is not None else []:  # 附件下载要联网，放在事务外
            listed = self.attachments.describe(turn["trigger_id"])
            if listed:
                turn["attachments"] = [line.lstrip("- ") for line in listed.splitlines()]
        return {"trigger": row, "around": turns}


def last_screen_reply(screen: str) -> str:
    """dsh-TUI 画面里最后一条回复（以 ⏺ 开头的行）。"""
    lines = [l.strip() for l in screen.splitlines() if "⏺" in l]
    return lines[-1].split("⏺", 1)[1].strip() if lines else ""


def tool_activity(payload: dict) -> str | None:
    """只提取动作类别，不外发命令参数、文件路径、工具结果或内部推理。"""
    name = payload.get("tool_name") or ""
    if name == "Bash":
        command = (payload.get("tool_input") or {}).get("command") or ""
        if re.search(r'''(?:^|[/\s])pb(?:[\s'"]|$)''', command):
            return None  # 自身的进度/答案上报不覆盖当前步骤
        if re.search(r"\b(pytest|test|build|analyze|lint|check)\b", command):
            return "正在运行检查，确认当前结果"
        if re.search(r"\b(lark-cli|larkbot)\b", command):
            return "正在查询飞书资料"
        if re.search(r"\b(rg|grep|cat|sed|head)\b", command):
            return "正在检索和核对资料"
        return "正在执行当前任务的操作"
    return {"Read": "正在阅读资料，核对依据", "Grep": "正在检索相关内容", "Glob": "正在定位相关文件",
            "WebSearch": "正在搜索公开资料", "WebFetch": "正在读取网页资料", "Edit": "正在修改实现",
            "Write": "正在整理并写入任务产物", "Agent": "正在处理分解后的任务"}.get(name)


class Hooks:
    def __init__(self, store: Store, tickets, clock: Callable[[], float] = time.time,
                 screen: Callable[[str], str] | None = None, router=None):
        self.store, self.tickets, self.clock, self.screen = store, tickets, clock, screen
        self.router = router  # RouterSession：router 的回调只用来记会话记录路径

    def handle(self, source: str, body: dict) -> None:
        payload, token = body.get("payload") or {}, body.get("token") or ""
        if not token:
            return
        if self.router is not None and self.router.is_router_token(token):
            self.router.on_hook(source, payload)
            return
        with self.store.tx() as tx:
            t = self.tickets.find(tx, token=token)
            if t is not None and t.assignments[-1].state == AssignmentState.running:
                self.tickets.assignment_update(tx, t.id, active_at=self.clock())  # 活动心跳
        if t is None:
            return
        if source in ("codex-session", "codex-prompt", "codex-stop", "codex-interrupt"):
            self._codex(t, source, payload)
            return
        if source == "codex-notify":
            if payload.get("type") != "agent-turn-complete":
                return
            a = t.assignments[-1]
            if a.cli_turn_id or (a.cli_session and a.cli_session != payload.get("thread-id")):
                return
        if t.assignments[-1].state != AssignmentState.running:
            # 工单已结束：只记回合结束（执行器据此收尾退出 CLI），不再补记汇报
            if source in ("claude-stop", "codex-notify", "dst-bell"):
                a, now = t.assignments[-1], self.clock()
                with self.store.tx() as tx:
                    self.tickets.assignment_update(tx, t.id, turn_ended_at=now)
                    if a.turn_started_at and (a.turn_ended_at or 0) < a.turn_started_at and hasattr(self.tickets, "event"):
                        self.tickets.event(tx, t, "turn", now, "worker", duration_s=round(now - a.turn_started_at),
                                           cli=a.cli, pool=a.pool)  # 汇报即结束的那一轮也记，复盘才算得出 worker 干了多久
            return
        a, now = t.assignments[-1], self.clock()
        if source == "claude-tool":
            text = tool_activity(payload)
            cards = getattr(self.tickets, "cards", None)
            if text and cards is not None:
                with self.store.tx() as tx:
                    cards.step(tx, t.id, text, now)
        elif source == "claude-prompt":
            with self.store.tx() as tx:
                self.tickets.assignment_update(tx, t.id, turn_started_at=now,
                                               transcript=payload.get("transcript_path") or a.transcript)
        elif source == "claude-stop":
            transcript = payload.get("transcript_path") or a.transcript
            self._turn_end(t, now, transcript=transcript, summary=lambda: last_assistant_text(transcript))
        elif source == "dst-bell":
            self._turn_end(t, now, summary=lambda: last_screen_reply(self.screen(a.session) if self.screen else ""))
        elif source == "codex-notify":
            fields = {"cli_session": payload.get("thread-id") or a.cli_session}
            self._turn_end(t, now, summary=lambda: payload.get("last-assistant-message") or "", **fields)

    def _codex(self, t: Ticket, source: str, payload: dict) -> None:
        """关联主会话与当前回合；人工 Esc/继续和迟到的结束回调都按真实生命周期处理。"""
        with self.store.tx() as tx:
            t = self.tickets.load(tx, t.id)
            a, now = t.assignments[-1], self.clock()
            sid, turn = payload.get("session_id"), payload.get("turn_id")
            if a.cli != "codex":
                return
            if not sid or (a.cli_session and sid != a.cli_session):
                return
            if source == "codex-session":
                if a.state == AssignmentState.running:
                    with self.store.tx() as tx:
                        self.tickets.assignment_update(tx, t.id, cli_session=sid,
                                                       transcript=payload.get("transcript_path") or a.transcript)
                return
            if not turn:
                return
            if source == "codex-prompt":
                if a.state != AssignmentState.running or a.cli_turn_id == turn:
                    return
                with self.store.tx() as tx:
                    self.tickets.assignment_update(tx, t.id, cli_session=sid, cli_turn_id=turn, cli_alive=True,
                                                   turn_started_at=now,
                                                   transcript=payload.get("transcript_path") or a.transcript)
                return
            if turn != a.cli_turn_id or (a.turn_ended_at is not None and a.turn_ended_at >= (a.turn_started_at or 0)):
                return
            if a.state != AssignmentState.running:
                with self.store.tx() as tx:
                    self.tickets.assignment_update(tx, t.id, turn_ended_at=now)
                return
            summary = "人工中断当前回合，等待继续" if source == "codex-interrupt" else payload.get("last_assistant_message") or "本回合已结束"
            self._turn_end(t, now, summary=lambda: summary)

    def _turn_end(self, t: Ticket, now: float, summary: Callable[[], str], **fields) -> None:
        a = t.assignments[-1]
        with self.store.tx() as tx:
            self.tickets.assignment_update(tx, t.id, turn_ended_at=now, **fields)
            if hasattr(self.tickets, "event"):
                took = round(now - a.turn_started_at) if a.turn_started_at else None
                self.tickets.event(tx, t, "turn", now, "worker", duration_s=took, cli=a.cli, pool=a.pool,
                                   recovery=a.recovery or None)
        reported = a.reported_at is not None and (a.turn_started_at is None or a.reported_at >= a.turn_started_at)
        if not reported:
            self.tickets.report(t.id, Report(ReportState.waiting, summary()[:SUMMARY_LIMIT], now), now)
