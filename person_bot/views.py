"""后台各页的数据（spec §11）：只读库，算成页面要的字典。
列表、统计、配置都只有摘要，不含消息正文；只有 Views.ticket 给一张工单自己的提问原文，且沿用 7 天保留期。"""
from __future__ import annotations

import csv
import io
import json
import time
from collections import Counter
from statistics import median
from pathlib import Path
from typing import Any, Callable

from .agents import adapter_for
from .config import ConfigStore
from .effects import HEALTH_FAILURES
from .executor.launch import team_defaults
from .feishu.groups import groups as feishu_groups
from . import review, version
from .gate import admit
from .intake import TEXT_KEEP_S
from .gitee.api import parse_pr
from .ids import short
from .model import Decision, DecisionKind, ReportState, Stage, Strength, Ticket, TicketState, Trigger
from .store import Store, is_paused

PROMPTS = Path(__file__).resolve().parents[1] / "prompts"

PENDING_KINDS = {Stage.answer: "answer", Stage.review: "review", Stage.blocked: "blocked", Stage.failed: "failed",
                 Stage.delivery: "delivery", Stage.choose_repo: "choose_repo"}
STAGE_LABEL = {"delivery": "投递失败", "choose_repo": "等选仓库", "cloning": "克隆中", "answer": "等你回答", "review": "等你审阅", "blocked": "受阻",
               "failed": "失败", "queued": "排队", "idle": "等待后续", "working": "执行中", "ended": "已结束"}
DECISION_LABEL = {"accept": "接单", "attach": "送入工单", "ignore": "忽略", "stop": "停止工单", "unavailable": "研判失败"}
DISPOSITION_LABEL = {"repo-choice": "选仓库", "repair": "CLI 修复确认", "filtered": "已拦下", "delivered": "送入工单", "resumed": "送入工单", "queued": "待研判",
                     "context": "只当背景"}
# 库里存的旧版判定原因换成白话显示（gate.py 已改用新说法；旧记录最长保留 HISTORY_S）
OLD_REASON = {"非人工消息": "机器人或系统发的消息", "本人拉 bot 进群": "本人把 bot 拉进群", "非本人拉群": "别人把 bot 拉进群",
              "白名单寻址": "白名单里的人找 bot（@ 或私聊）", "白名单未寻址": "白名单里的人，但没找 bot"}
HOW_LABEL = {"direct": "私聊", "mention_bot": "@bot", "mention_owner": "@本人", "bot_added": "拉群"}
SUCCESS = {"completed", "merged"}
UNAVAILABLE_SHOW_S = 86400
RECENT_DONE_S, RECENT_DONE_N = 48 * 3600, 10
HISTORY_S = 90 * 86400  # 工作台最多列 90 天内的工单；统计要和上一期比，按需读更早的
MISSED_DAYS = 7         # 「没接的消息」默认看几天
MISSED_MAX = 500
# 本人私聊里对 bot 的操作答复（选仓库、确认修复、处理待办……）：不算提问，也不算没接
CONTROL_RESULTS = {"repo-choice", "repair", "owner-todo", "owner-answer", "ambiguous", "deferred"}
REPORT_LABEL = {"progress": "进度", "ready": "结果", "blocked": "受阻", "failed": "失败", "dropped": "无需处理"}


def day_start(now: float) -> float:
    lt = time.localtime(now)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def worker_seconds(t: Ticket) -> float | None:
    finals = [r.at for r in t.reports if r.state in (ReportState.ready, ReportState.blocked, ReportState.failed)]
    if not finals or not t.assignments:
        return None
    return max(0.0, finals[-1] - t.assignments[0].started_at)


def WEB_BUILD() -> int:
    try:
        web = Path(__file__).parent / "web"
        return max((web / f).stat().st_mtime_ns // 1_000_000 for f in ("app.js", "admin.html"))
    except OSError:
        return 0


class Views:
    def __init__(self, store: Store, configs: ConfigStore, tickets, relay, *, router_info: Callable[[], dict] = dict,
                 running_turns: Callable[[str], int] = lambda pool: 0, snapshot: Callable[[], dict] | None = None,
                 clock: Callable[[], float] = time.time, sessions: Callable[[], set] = set):
        self.store, self.configs, self.tickets, self.relay = store, configs, tickets, relay
        self.sessions = sessions
        self.router_info, self.running_turns, self.snapshot, self.clock = router_info, running_turns, snapshot, clock

    # ---- 读库 ----
    def _load(self, history: bool = True, span: float = HISTORY_S) -> dict[str, Any]:
        """读库。只取进行中的工单和近 span 秒内的历史（全局锁内，量要可控）；history=False 时不读工单和决定。"""
        since = self.clock() - span
        with self.store.tx() as tx:
            self._people = self._names(tx.kv_get("feishu-user-names"))
            return {
                "tickets": [Ticket.from_json(r) for r in tx.select("ticket", "open=1 OR created_at >= ?", (since,),
                                                                   order="created_at DESC")] if history else [],
                "decisions": [Decision.from_json(r) for r in tx.select("decision", "at >= ?", (since,),
                                                                       order="at DESC")] if history else [],
                "effects": tx.select("effect"),
                "kv": {k: tx.kv_get(k) for k in ("feishu-chat-names", "feishu-chats", "dismissed", "cli-probe",
                                                  "router-problem", "stats-duplicates", "paused", "gitee-repos-error",
                                                  "relay-dropped", "owner-todos")},
                "paused": is_paused(tx),
            }

    def _names(self, feishu: dict | None) -> dict[str, str]:
        """open_id / Gitee 账号 → 「域账号 姓名」。飞书群成员名（「姓名 域账号」）优先，其次白名单里填的姓名。"""
        people = {k: p.name for p in self.configs.current().whitelist for k in (p.open_id, p.gitee) if k}
        for open_id, name in (feishu or {}).items():
            head, _, tail = name.rpartition(" ")
            people[open_id] = f"{tail} {head}" if head and tail.isascii() else name
        return people

    def _who(self, actor: str) -> str:
        people = getattr(self, "_people", None)
        if people is None:  # 没走过 _load：可能正在事务里，不再开库，只用白名单
            people = self._names(None)
        return people.get(actor) or (actor[:10] + "…" if len(actor) > 11 else actor)

    @staticmethod
    def _delivery_failed(t: Ticket, effects: list[dict]) -> bool:
        return any(e["kind"] == "delivery" and e["payload"].get("ticket_id") == t.id
                   and e["attempts"] >= HEALTH_FAILURES for e in effects)

    def _stage(self, t: Ticket, effects: list[dict]) -> str:
        if t.state == TicketState.ended:
            return "ended"
        return self.tickets.stage(t, self._delivery_failed(t, effects)).value

    def _ticket_row(self, t: Ticket, effects: list[dict], router_s: dict[str, float]) -> dict:
        a = t.assignments[-1] if t.assignments else None
        stage = self._stage(t, effects)
        return {"id": t.id, "short": short(t.id, t.seq), "title": t.title, "who": self._who(t.mandate.actor),
                "worker": t.worker.value, "cli": t.cli, "model": t.model, "effort": t.effort, "directory": t.directory, "stage": stage,
                "stage_label": STAGE_LABEL[stage], "end_reason": t.end_reason, "router_s": router_s.get(t.id),
                "worker_s": worker_seconds(t), "prs": list(t.prs), "created_at": t.created_at,
                "ended_at": t.ended_at, "category": t.category,
                "question": t.attention.question if t.attention else None,
                "recommend": t.attention.recommend if t.attention else (t.reports[-1].recommend if t.reports else None),
                "summary": (t.reports[-1].summary[:120] if t.reports else ""),
                "from_gitee": bool(t.gitee_repo) and not any(d.path == t.directory for d in self.configs.current().directories),
                "attach": f"tmux attach -t {a.session}" if a and a.session else None}

    @staticmethod
    def _router_seconds(decisions: list[Decision]) -> dict[str, float]:
        return {d.ticket_id: d.router_seconds for d in decisions if d.ticket_id and d.router_seconds is not None
                and d.kind == DecisionKind.accept}

    def for_tickets(self, ids: set[str]) -> dict:
        """演练场的「幕后」：这几张工单的概况，以及其中等本人处理的事（与工作台「等你处理」同一份）。"""
        with self.store.tx() as tx:
            self._people = self._names(tx.kv_get("feishu-user-names"))
            rows = [r for r in (tx.get("ticket", i) for i in ids) if r]
            effects = tx.select("effect")
        tickets = {r["id"]: self._ticket_row(Ticket.from_json(r), effects, {}) for r in rows}
        pending = [x for x in self._items(self.clock())[0]
                   if x["group"] == "need" and (x["ticket"] or {}).get("id") in ids] if any(
                       t["stage"] != "ended" for t in tickets.values()) else []
        return {"tickets": tickets, "pending": pending}

    # ---- 首页 ----
    def home(self, now: float | None = None, data: dict | None = None) -> dict:
        """后台概况，也是工作台「等你处理」的来源。"""
        now = self.clock() if now is None else now
        data = data or self._load()
        tickets, effects = data["tickets"], data["effects"]
        rs = self._router_seconds(data["decisions"])
        pending = []
        for t in tickets:
            if t.state != TicketState.open:
                continue
            stage = self._stage(t, effects)
            if stage in PENDING_KINDS.values():
                row = self._ticket_row(t, effects, rs)
                last = t.reports[-1].at if t.reports else t.created_at
                item = {"kind": stage, "ticket": row, "since": last}
                if stage == "answer" and t.channels:
                    item["where"] = self._where_thread(t.channels[0], data)
                if stage == "choose_repo":  # 卡片：候选仓库按钮 + 允许目录下拉（编码工单只能选代码目录）
                    item["candidates"] = list(t.attention.candidates) if t.attention else []
                    item["directories"] = [{"path": d.path, "description": d.description}
                                           for d in self.configs.current().directories
                                           if d.kind == "code" or t.worker.value != "coding"]
                pending.append(item)
        dismissed = set(data["kv"]["dismissed"] or [])
        latest_by_thread: dict[str, Decision] = {}
        for d in data["decisions"]:
            latest_by_thread.setdefault(d.thread, d)
        with self.store.tx() as tx:
            busy = set()
            for d in latest_by_thread.values():
                if d.kind == DecisionKind.unavailable:
                    row = tx.get("thread", d.thread) or {}
                    busy |= set(row.get("pending") or []) | set((row.get("evaluating") or {}).get("trigger_ids") or [])
        for d in latest_by_thread.values():
            if d.kind == DecisionKind.unavailable and now - d.at <= UNAVAILABLE_SHOW_S and d.id not in dismissed \
                    and not busy & set(d.trigger_ids):  # 已被放回队列（改配置、首次超时）的不算失败
                pending.append({"kind": "unavailable", "decision_id": d.id, "trigger_ids": list(d.trigger_ids),
                                "reason": d.reason, "since": d.at, "where": self._where_thread(d.thread, data)})
        with self.store.tx() as tx:  # 疑似卡住：执行器预警过、之后没有新活动的当前回合
            for t in tickets:
                a = t.assignments[-1] if t.state == TicketState.open and t.assignments else None
                stall = tx.kv_get(f"stall:{t.id}") if a is not None and a.in_turn else None
                if (stall and stall["assignment"] == a.id and stall["turn"] == a.turn_started_at
                        and (a.active_at or 0) <= stall["at"]):
                    pending.append({"kind": "stalled", "ticket": self._ticket_row(t, effects, rs),
                                    "since": max(a.turn_started_at or 0, a.active_at or 0), "error": stall["error"]})
        by_id = {t.id: t for t in tickets}
        for x in data["kv"]["relay-dropped"] or []:  # router 没收到的工单报告：结果还没告诉对方
            t = by_id.get(x["ref"].get("ticket_id"))
            pending.append({"kind": "relay", "msg_id": x["msg_id"], "since": x["at"],
                            "ticket": self._ticket_row(t, effects, rs) if t else None})
        for x in data["kv"]["owner-todos"] or []:  # worker 留给本人的事（pb report --owner-todo）
            if not x.get("done_at"):
                pending.append({"kind": "owner_todo", "todo_id": x["id"], "ticket_id": x["ticket_id"], "since": x["at"],
                                "text": x["text"],
                                "where": x.get("chat"), "short": x["short"], "title": x["title"],
                                "options": self.tickets.todo_options(x)})
        with self.store.tx() as tx:
            problems = [r for r in tx.select("outbox", "state='pending'", order="seq") if r["failures"] >= HEALTH_FAILURES]
        for r in problems:
            pending.append({"kind": "outbox", "key": r["key"], "error": r["error"], "failures": r["failures"], "since": r["at"],
                            "ticket": r["ticket_id"], "purpose": r["purpose"]})
        pending.sort(key=lambda p: p["since"])
        active = []   # 进行中的工单，不含本轮已交付、话题尚未过期的记录
        for t in tickets:
            if t.state == TicketState.open:
                s = self._stage(t, effects)
                if s != "idle":   # idle = 这一轮已经交差，只是话题还没过期
                    active.append({"id": t.id, "short": short(t.id, t.seq), "title": t.title, "cli": t.cli, "model": t.model,
                                   "worker": t.worker.value, "stage": s, "step": None})
        with self.store.tx() as tx:
            for a in active:   # worker 最近报的一步（pb step）；编码工单不报步骤，为 None
                cards = sorted(tx.select("card", "ticket=?", (a["id"],)), key=lambda r: r["started_at"])
                steps = [r["steps"][-1] for r in cards if r["phase"] in ("running", "waiting") and r.get("steps")]
                a["step"] = steps[-1] if steps else None
            evaluating = sum(1 for (v,) in tx.db.execute("SELECT value FROM thread WHERE active=1").fetchall()
                             if json.loads(v).get("evaluating"))
        return {"pending": pending, "build": WEB_BUILD(),  # 页面脚本的版本：变了页面自己刷新，免得开着的标签页一直用旧脚本
                "clis": data["kv"]["cli-probe"] or [], "health": self._health(data, problems),
                "policy_version": self.configs.current().version, "recent_done": self._recent_done(tickets, data, now),
                "active": active, "evaluating": evaluating}

    def _recent_done(self, tickets: list[Ticket], data: dict, now: float) -> list[dict]:
        today = day_start(now)
        rows = []
        for t in sorted((t for t in tickets if t.ended_at and t.end_reason in SUCCESS and now - RECENT_DONE_S <= t.ended_at <= now),
                        key=lambda t: -t.ended_at)[:RECENT_DONE_N]:
            pr = parse_pr(t.prs[-1]) if t.prs else None
            where = self._where_thread(t.channels[0], data) if t.channels else ""
            lt = time.localtime(t.ended_at)
            when = (f"{lt.tm_hour:02d}:{lt.tm_min:02d}" if t.ended_at >= today
                    else "昨天" if t.ended_at >= today - 86400 else f"{lt.tm_mon}月{lt.tm_mday}日")
            rows.append({"id": t.id, "short": short(t.id, t.seq), "worker": t.worker.value, "title": t.title,
                         "result": f"PR !{pr[1]}" if pr else (t.reports[-1].summary[:30] if t.reports else ""),
                         "who": self._who(t.mandate.actor),
                         "where": "PR" if where.startswith("PR ") else "私聊" if where.startswith("私聊") else where,
                         "worker_s": worker_seconds(t), "ended_at": t.ended_at, "when": when})
        return rows

    def _slots(self) -> dict:
        c = self.configs.current()
        return {"auto": {"limit": c.slots_auto, "used": self.running_turns("auto")},
                "human": {"limit": c.slots_human, "used": self.running_turns("human")}}

    def _health(self, data: dict, problems: list) -> dict:
        if data["paused"]:
            return {"state": "paused", "reasons": ["已暂停处理"]}
        reasons = []
        snap = self.snapshot() if self.snapshot else {}
        if snap and not snap.get("live", True):
            reasons.append("飞书长连接断开")
        if snap and not snap.get("router_alive", True):
            reasons.append("router 不在线")
        elif failure := self.router_info().get("failure"):
            reasons.append(failure)
        if problems:
            reasons.append(f"{len(problems)} 条回复发送失败")
        if data["kv"]["gitee-repos-error"]:
            reasons.append("Gitee 仓库列表拉取失败")
        return {"state": "degraded" if reasons else "ok", "reasons": reasons}

    # ---- 会话 ----
    def _where_thread(self, thread: str, data: dict) -> str:
        if thread.startswith("gitee:"):
            return "PR " + thread[len("gitee:"):]
        if thread.startswith("web:"):
            return "演练场"
        if thread.startswith("user:"):
            return "私聊 " + self._who(thread[len("user:"):])
        chat = thread.split(":", 1)[0]
        if (data["kv"]["feishu-chats"] or {}).get(chat) == "p2p":
            return "私聊"
        return (data["kv"]["feishu-chat-names"] or {}).get(chat) or f"群 {chat[:10]}…"

    @staticmethod
    def _chat(where: str) -> str:
        """工作台按会话筛选用的名字：群用群名，私聊、PR 各归成一项。"""
        return "私聊" if where.startswith("私聊") else "PR" if where.startswith("PR ") else where

    # ---- 工作台 ----
    def _list_row(self, t: Ticket, data: dict, rs: dict, live: set) -> dict:
        row = self._ticket_row(t, data["effects"], rs)
        a = t.assignments[-1] if t.assignments else None
        where = self._where_thread(t.channels[0], data) if t.channels else ""
        if row["stage"] in ("ended", "idle"):   # 排在「已完成」里：按结束（或最后一次汇报）的时间
            at = t.ended_at or (t.reports[-1].at if t.reports else t.created_at)
        else:
            at = max(t.created_at, (a.active_at or a.turn_started_at or a.started_at) if a else 0)
        return row | {"where": where, "chat": self._chat(where), "at": at, "build": t.build,
                      "session_alive": bool(a and a.session) and a.session in live}

    def _repairs_waiting(self) -> list[dict]:
        """等本人确认的 CLI 修复：私聊里回「同意 / 拒绝」，或在工作台点。"""
        return [{"kind": "repair", "repair_id": r["id"], "since": r["at"], "name": r["name"], "fault": r["fault"],
                 "cause": r["cause"], "commands": r["commands"], "risk": r["risk"]}
                for r in self._kv("cli-repairs") or [] if r["state"] == "pending"]

    def workbench(self, now: float | None = None) -> dict:
        """工作台的列表：等你处理（首页 pending 的全部种类，加上等确认的 CLI 修复）、正在处理、排队、已完成。
        一张工单只出现在一组里：有事等本人的归「等你处理」。只有摘要，不含消息原文。"""
        now = self.clock() if now is None else now
        items, home, data = self._items(now)
        since = day_start(now) - (MISSED_DAYS - 1) * 86400
        return {"now": now, "build": home["build"], "items": items,
                "missed": sum(x["outcome"] == "missed" for x in self._addressed(data, since, now)),
                "health": home["health"], "clis": home["clis"], "policy_version": home["policy_version"],
                "queue": self.queue(now), "version": {"text": version.TEXT, "stale": version.info()["stale"]}}

    def _items(self, now: float) -> tuple[list[dict], dict, dict]:
        data = self._load()
        home = self.home(now, data)
        rs, live = self._router_seconds(data["decisions"]), self.sessions()
        rows = {t.id: self._list_row(t, data, rs, live) for t in data["tickets"]}
        steps = {a["id"]: a["step"] for a in home["active"]}
        need, taken = [], set()
        for p in home["pending"] + self._repairs_waiting():
            ref = p.get("ticket")
            tid = ref["id"] if isinstance(ref, dict) else ref or p.get("ticket_id")
            item = {k: v for k, v in p.items() if k not in ("ticket", "key")}
            ident = (p.get("todo_id") or p.get("msg_id") or p.get("decision_id") or p.get("key")
                     or p.get("repair_id") or tid)
            item |= {"key": f"{p['kind']}:{ident}", "group": "need", "ticket": rows.get(tid)}
            if p["kind"] == "outbox":
                item["outbox_key"] = p["key"]
            if p["kind"] == "unavailable":   # 涉及谁的几条消息（只有人名和条数）
                with self.store.tx() as tx:
                    actors = [(tx.get("trigger", i) or {}).get("actor") for i in p["trigger_ids"]]
                item["people"] = [[self._who(a), n] for a, n in Counter(a for a in actors if a).most_common()]
            where = item["ticket"]["where"] if item["ticket"] else p.get("where") or ""
            item |= {"where": where, "chat": self._chat(where)}
            need.append(item)
            taken.add(tid)
        rest = [{"key": "t:" + t.id, "kind": "ticket", "ticket": rows[t.id], "since": rows[t.id]["at"],
                 "step": steps.get(t.id), "where": rows[t.id]["where"], "chat": rows[t.id]["chat"],
                 "group": {"ended": "done", "idle": "done", "queued": "queue"}.get(rows[t.id]["stage"], "run")}
                for t in data["tickets"] if t.id not in taken]
        pick = lambda g, reverse: sorted((x for x in rest if x["group"] == g), key=lambda x: x["since"], reverse=reverse)
        return need + pick("run", True) + pick("queue", False) + pick("done", True), home, data

    # ---- 找过 bot 或本人的消息 ----
    def _addressed(self, data: dict, since: float, until: float) -> list[dict]:
        """这段时间里找过 bot 或本人的消息（@bot、@本人、私聊）和各自的去向，新的在前。
        outcome：ticket 进了工单；missed 没接；pending 还在研判；control 本人对 bot 的操作答复。只有摘要。"""
        by_trigger: dict[str, Decision] = {}
        for d in data["decisions"]:   # 新的在前：同一条消息被判多次时以最后一次为准
            for tid in d.trigger_ids:
                by_trigger.setdefault(tid, d)
        with self.store.tx() as tx:
            triggers = tx.select("trigger", """at >= ? AND at < ? AND json_extract(value, '$.source')='feishu'
                AND json_extract(value, '$.actor_kind')='person'
                AND json_extract(value, '$.addressed') IN ('direct', 'mention_bot', 'mention_owner')""",
                                 (since, until), order="at DESC")
            disps = {r["id"]: tx.get("disposition", r["id"]) or {} for r in triggers}
            queued = set()   # 正在排队或研判中的（含被重新放回队列的）
            for (v,) in tx.db.execute("SELECT value FROM thread WHERE active=1").fetchall():
                row = json.loads(v)
                queued |= set(row.get("pending") or []) | set((row.get("evaluating") or {}).get("trigger_ids") or [])
        out = []
        for row in triggers:
            d, disp = by_trigger.get(row["id"]), disps[row["id"]]
            ticket = (d.ticket_id if d else None) or (disp.get("ticket_ids") or [None])[0]
            if row["id"] in queued:
                outcome, result, reason = "pending", "", ""
            elif ticket or (d and d.kind == DecisionKind.stop):
                outcome, result, reason = "ticket", "", ""
            elif d:
                outcome, result, reason = "missed", DECISION_LABEL[d.kind.value], d.reason
            elif disp.get("result") in ("filtered", "context"):
                outcome, result, reason = "missed", DISPOSITION_LABEL[disp["result"]], disp.get("reason") or ""
            elif disp.get("result") in CONTROL_RESULTS:
                outcome, result, reason = "control", "", ""
            else:
                outcome, result, reason = "pending", "", ""
            out.append({"trigger": row, "outcome": outcome, "result": result, "reason": OLD_REASON.get(reason, reason)})
        return out

    def missed(self, days: int = MISSED_DAYS, now: float | None = None) -> dict:
        """工作台「没接的消息」：找过 bot 或本人、但没开工单的。只给谁、在哪、什么时候、为什么没接，不给原文；
        没找 bot 的普通群聊不列。能重新处理的标出来：不在白名单的可以加白名单再研判，已过准入的可以重新研判。"""
        now = self.clock() if now is None else now
        days = days if days in (7, 30, 90) else MISSED_DAYS
        data = self._load()
        config, rows = self.configs.current(), []
        hits = [x for x in self._addressed(data, day_start(now) - (days - 1) * 86400, now) if x["outcome"] == "missed"]
        for x in hits[:MISSED_MAX]:
            t = Trigger.from_json(x["trigger"])
            where = self._where_thread(t.threads[0], data)
            fresh = t.text is not None and now - t.at <= TEXT_KEEP_S   # 原文过了保留期，重新处理也读不到内容
            listed = config.is_whitelisted(t.actor)
            rows.append({"id": t.id, "at": t.at, "who": self._who(t.actor), "where": where, "chat": self._chat(where),
                         "chat_id": t.chat_id if t.chat_type == "group" else None,
                         "how": HOW_LABEL[t.addressed.value], "result": x["result"], "reason": x["reason"],
                         "can_grant": fresh and not listed,
                         "can_requeue": fresh and listed and admit(t, config)[0] == Strength.explicit})
        return {"rows": rows, "total": len(hits), "days": days}

    # ---- 一张工单的来龙去脉 ----
    def ticket(self, ticket_id: str, now: float | None = None) -> dict | None:
        """一张工单的来龙去脉：提问原文、研判、步骤、每次汇报、回复有没有发出去、PR 状态。
        原文只给这张工单拥有的消息（最初的提问和后来接进来的补充），并沿用收件的 7 天保留期：
        过了期的，库里还没清掉也不给。别的消息（没开工单的、只当背景的）一律不在这里。"""
        now = self.clock() if now is None else now
        with self.store.tx() as tx:
            raw = tx.get("ticket", ticket_id or "")
            if raw is None:
                return None
            t = Ticket.from_json(raw)
            self._people = self._names(tx.kv_get("feishu-user-names"))
            owned = dict.fromkeys([t.mandate.trigger_id] + [i.trigger_id for i in t.inputs
                                                            if i.kind == "trigger" and i.owned and i.trigger_id])
            triggers = [r for r in (tx.get("trigger", i) for i in owned) if r]
            decisions = tx.select("decision", "json_extract(value, '$.ticket_id')=?", (t.id,), order="at")
            cards = sorted(tx.select("card", "ticket=?", (t.id,)), key=lambda r: r["started_at"])
            sent = tx.select("outbox", "ticket=?", (t.id,), order="seq")
            data = {"effects": tx.select("effect"),
                    "kv": {k: tx.kv_get(k) for k in ("feishu-chats", "feishu-chat-names")}}
            prs = []
            for url in t.prs:
                pr = parse_pr(url)
                bound = tx.kv_get(f"gitee-pr:{pr[0]}!{pr[1]}") if pr else None
                prs.append({"url": url, "label": f"!{pr[1]}" if pr else url, "state": (bound or {}).get("state") or "opened"})
        keep = lambda at, text: text if text is not None and now - at <= TEXT_KEEP_S else None
        owner = self.configs.current().owner_open_id
        events = [{"type": "ask", "at": r["at"], "who": self._who(r["actor"]), "me": r["actor"] == owner,
                   "text": keep(r["at"], r.get("text"))} for r in triggers]
        events += [{"type": "route", "at": d["at"], "label": DECISION_LABEL.get(d["kind"], d["kind"]), "reason": d.get("reason") or "",
                    "seconds": d.get("router_seconds"), "category": d.get("category")} for d in decisions]
        for i in t.inputs:   # 本人在后台或私聊里的答复（保留期同原文）、程序给 worker 的通知
            if i.kind != "trigger" and i.text:
                events.append({"type": "note", "at": i.at, "me": i.owned, "text": keep(i.at, i.text) if i.owned else i.text})
        told = lambda row: {"state": row["state"] if row["state"] != "pending" or not row["failures"] else "failing",
                            "error": row.get("error"), "dm": row["channel"].startswith("user:")}
        used = set()
        for c in cards:
            if c["ack"] or c["steps"] or c.get("note"):
                events.append({"type": "steps", "at": c["started_at"], "ack": c["ack"], "items": c["steps"],
                               "note": c.get("note"), "running": c["phase"] in ("running", "waiting") and t.state == TicketState.open})
        for n, r in enumerate(t.reports, 1):
            if r.state == ReportState.waiting:
                continue
            card = next((c for c in cards if c["phase"] == "done" and c.get("answer") == r.summary), None)
            row = next((x for x in sent if x["key"] not in used and (x["text"].startswith(r.summary) if r.summary else False)
                        and x["purpose"] in ("result", "answer")), None)
            asked = next((x for x in sent if x["key"] not in used and x["purpose"] == "attention"
                          and abs(x["at"] - r.at) < 5), None) if r.question or r.state == ReportState.blocked else None
            if card is not None:
                used.add("card:" + card["trigger_id"])
            if card is not None and not card["fallback"]:   # 结果在卡片上：卡片发出去过（有消息号），或演练场直接显示
                how = {"state": "sent" if card.get("message_id") or card["channel"].startswith("web:") else "pending",
                       "error": None, "dm": False}
            else:
                how = told(row) if row else told(asked) if asked else None
            used |= {x["key"] for x in (row, asked) if x}
            events.append({"type": "report", "at": r.at, "state": r.state.value, "label": REPORT_LABEL[r.state.value],
                           "text": r.summary, "question": r.question, "recommend": r.recommend, "pr": r.pr,
                           "owner_todo": r.owner_todo, "sent": how})
        for c in cards:   # router 改写过的回复：和 worker 的汇报不是同一段话
            if c["phase"] == "done" and c.get("answer") and "card:" + c["trigger_id"] not in used:
                events.append({"type": "reply", "at": c.get("ended_at") or c["started_at"], "purpose": "answer", "text": c["answer"],
                               "sent": {"state": "sent" if c.get("message_id") or c["channel"].startswith("web:") or c["fallback"]
                                        else "pending", "error": None, "dm": False}})
        for x in sent:
            if x["key"] not in used and x["purpose"] in ("ack", "result", "answer"):
                events.append({"type": "reply", "at": x["at"], "purpose": x["purpose"], "text": x["text"], "sent": told(x)})
        if t.state == TicketState.ended:
            events.append({"type": "end", "at": t.ended_at, "reason": t.end_reason})
        events.sort(key=lambda e: e["at"])   # 稳定排序：同一时刻的保持上面的先后
        row = self._list_row(t, data, {d["ticket_id"]: d["router_seconds"] for d in decisions
                                       if d["kind"] == "accept" and d.get("router_seconds") is not None}, self.sessions())
        return {"ticket": row, "events": events, "prs": prs, "now": now}

    # ---- 消息队列 ----
    def queue(self, now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        data = self._load(history=False)
        waiting, evaluating = [], []
        with self.store.tx() as tx:
            threads = [{**json.loads(v), "id": i}
                       for i, v in tx.db.execute("SELECT id, value FROM thread WHERE active=1").fetchall()]
            outbox = tx.select("outbox", "state='pending'", order="seq")
            triggers = {r["id"]: r for r in tx.select("trigger", "at >= ?", params=(now - 7 * 86400,))}
        for row in threads:
            where = self._where_thread(row["id"], data)
            if row.get("pending"):
                first = min((triggers.get(t, {}).get("at") or now) for t in row["pending"])
                waiting.append({"thread": row["id"], "where": where, "count": len(row["pending"]), "since": first,
                                "blocked_by_eval": row.get("evaluating") is not None})
            if row.get("evaluating"):
                ev = row["evaluating"]
                evaluating.append({"thread": row["id"], "where": where, "eval_id": ev["eval_id"],
                                   "count": len(ev["trigger_ids"]), "started_at": ev["started_at"],
                                   "delivered_at": ev.get("delivered_at")})
        deliveries = [{"key": e["key"], "ticket": e["payload"].get("ticket_id"), "attempts": e["attempts"],
                       "due": e["due"], "error": e["error"]} for e in data["effects"] if e["kind"] in ("delivery", "launch")]
        out = [{"key": r["key"], "purpose": r["purpose"], "channel": self._where_thread(r["channel"], data),
                "failures": r["failures"], "error": r["error"], "at": r["at"]} for r in outbox]
        info = self.router_info() or {}
        snap = self.snapshot() if self.snapshot else {}
        return {"paused": data["paused"], "waiting": waiting, "evaluating": evaluating, "deliveries": deliveries,
                "outbox": out, "slots": self._slots(),
                "duplicates": data["kv"]["stats-duplicates"] or 0,
                "router": {"alive": snap.get("router_alive"), "started_at": info.get("started_at"),
                           "restarts": info.get("restarts", 0), "attach": "tmux attach -t " + (info.get("session") or
                               ("pb-router" if "pb-router" in self.sessions() else f"pb-router-{info.get('cli', 'claude')}")),
                           "relay_pending": len(self.relay.pending()),
                           "problems": (data["kv"]["router-problem"] or [])[-5:]}}

    # ---- 统计 ----
    # 口径（与每周复盘 review.summarize 一致，两处数字对得上）：
    # - 工单按「结束时间」归到时间段；追问后续跑、结束过多次的只算最后一次。
    # - 完成＝结束原因是 completed 或 merged（PR 已合并）；停止、无需处理、PR 关闭不算完成。
    # - 处理时长＝开单到（最后一次）结束，取中位数：个别挂了十几个小时的工单会把平均值拉得很高。
    # - 没再追问＝结束的工单里，对方没有在结果之后再发话的（事件 followup，review.followed_up）。
    # - 你主动介入＝本人在工单话题里主动发话的工单数；答复 bot 的提问、受阻、待办不算（review.stepped_in）。
    # - 每天接的工单按「开单时间」；消息去向按「消息时间」，只数找过 bot 或本人的消息（_addressed）。
    #   消息去向的最后一格只数「完成且没再追问」的，四格才是一层比一层少；指标里的「没再追问」按全部结束的工单算。
    # 工单数和时长读库；介入、追问只有事件日志里有，日志晚于时间段起点时页面会注明从哪天开始。
    def _period(self, tickets: list[Ticket], events: list[dict], since: float, until: float) -> dict:
        ended = [t for t in tickets if t.state == TicketState.ended and since <= (t.ended_at or 0) < until]
        shorts = {short(t.id, t.seq) for t in ended}
        mine = [e for e in events if since <= e["at"] < until]
        took = [t.ended_at - t.created_at for t in ended]
        asked_again = review.followed_up(mine)
        return {"ended": ended, "tickets": len(ended), "completed": sum(t.end_reason in SUCCESS for t in ended),
                "quiet": len(shorts - asked_again), "step_in": len(review.stepped_in(mine)),
                "quiet_completed": sum(t.end_reason in SUCCESS and short(t.id, t.seq) not in asked_again for t in ended),
                "median_s": median(took) if took else None}

    def _groups_by(self, ended: list[Ticket], keyf) -> list[dict]:
        g: dict[str, list[Ticket]] = {}
        for t in ended:
            g.setdefault(keyf(t) or "（无）", []).append(t)
        return [{"key": k, "tickets": len(v), "completed": sum(t.end_reason in SUCCESS for t in v),
                 "median_s": median(t.ended_at - t.created_at for t in v)}
                for k, v in sorted(g.items(), key=lambda kv: (-len(kv[1]), kv[0]))]

    def stats(self, days: int, now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        days = days if days in (7, 30, 90) else 7
        since = day_start(now) - (days - 1) * 86400   # 含今天在内的 days 个自然日
        before = since - days * 86400                 # 上一期：紧挨着的同样长的一段
        data = self._load(span=now - before)
        logged = self.tickets.events.read(0)
        events = [e for e in logged if e["at"] >= before]
        with self.store.tx() as tx:
            first_ticket = tx.db.execute("SELECT MIN(created_at) FROM ticket").fetchone()[0]
        first_event = logged[0]["at"] if logged else None
        cur, old = self._period(data["tickets"], events, since, now + 1), self._period(data["tickets"], events, before, since)
        # 上一期开始时还没有数据，就不比较（页面写「没有更早的数据」），不拿半截数字硬算
        has_old = first_ticket is not None and first_ticket <= before
        has_old_events = has_old and first_event is not None and first_event <= before
        kpi = {k: cur[k] for k in ("tickets", "completed", "quiet", "step_in", "median_s")}
        kpi["previous"] = ({k: old[k] for k in ("tickets", "completed", "median_s")} if has_old else {}) | (
            {k: old[k] for k in ("quiet", "step_in")} | {"quiet_tickets": old["tickets"]} if has_old_events else {})
        kpi["events_since"] = first_event if first_event is None or first_event > since else None
        opened = [t.created_at for t in data["tickets"] if t.created_at >= since]
        step = 7 if days == 90 else 1   # 90 天按周：91 天分成 13 段，最后一段到今天
        daily = []
        for i in range(-(-days // step)):
            a = since + i * step * 86400
            day = time.strftime("%m-%d", time.localtime(a))
            daily.append({"day": day, "tip": day + (" 起一周" if step == 7 else ""),
                          "tickets": sum(a <= x < a + step * 86400 for x in opened)})
        asked = Counter(x["outcome"] for x in self._addressed(data, since, now + 1))
        where = lambda t: self._chat(self._where_thread(t.channels[0], data)) if t.channels else ""
        return {"days": days, "since": since, "kpi": kpi, "daily": daily, "weekly": step == 7,
                "flow": {"asked": asked["ticket"] + asked["missed"] + asked["pending"], "accepted": asked["ticket"],
                         "missed": asked["missed"], "completed": cur["completed"], "quiet": cur["quiet_completed"]},
                "by_chat": self._groups_by(cur["ended"], where),
                "by_person": self._groups_by(cur["ended"], lambda t: self._who(t.mandate.actor)),
                "by_worker": self._groups_by(cur["ended"], lambda t: t.worker.value),
                "by_cli": self._groups_by(cur["ended"], lambda t: t.cli),
                "by_directory": self._groups_by(cur["ended"], lambda t: t.directory)}

    def stats_csv(self, days: int, now: float | None = None) -> str:
        s = self.stats(days, now)
        k = s["kpi"]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["指标", "数值"])
        for label, value in (("结束的工单", k["tickets"]), ("其中完成", k["completed"]), ("答完没再追问", k["quiet"]),
                             ("本人主动介入", k["step_in"]),
                             ("处理时长中位数（秒）", "" if k["median_s"] is None else round(k["median_s"])),
                             ("找过小助手或本人的消息", s["flow"]["asked"]), ("其中接单", s["flow"]["accepted"]),
                             ("其中没接", s["flow"]["missed"])):
            w.writerow([label, value])
        w.writerow([])
        w.writerow(["维度", "取值", "工单数", "完成", "处理时长中位数（秒）"])
        for dim, label in (("by_chat", "会话"), ("by_person", "人"), ("by_worker", "类型"), ("by_cli", "CLI"),
                           ("by_directory", "目录")):
            for r in s[dim]:
                w.writerow([label, r["key"], r["tickets"], r["completed"], round(r["median_s"])])
        w.writerow([])
        w.writerow(["每周起始日" if s["weekly"] else "日期", "接的工单"])
        for d in s["daily"]:
            w.writerow([d["day"], d["tickets"]])
        return buf.getvalue()

    # ---- 复盘 ----
    def reviews(self, period: str | None = None, now: float | None = None) -> dict:
        """统计页「值得改进的地方」和周报全文：各期列表，和选中那一期的指标、建议、处理结论。默认看最近一份周报那一期。
        数字每次从事件日志重算，记下来的只有本人对每条建议的结论（review_item 事件）。"""
        now = self.clock() if now is None else now
        events = self.tickets.events.read(0)
        periods = review.periods(events[0]["at"] if events else None, now)
        cur = next((p for p in periods if p["id"] == period), periods[min(1, len(periods) - 1)])
        s = review.build(events, cur["since"], cur["until"], now)
        involved = review.item_tickets([e for e in events if cur["since"] <= e["at"] < cur["until"]])
        for x in s["items"]:
            x["tickets"] = involved.get(x["key"], [])
        return {"periods": periods, "period": cur["id"], "summary": s, "states": review.STATES,
                "text": review.render(s, cur["since"], cur["until"])}

    # ---- 配置 ----
    def config(self) -> dict:
        history = self.configs.history()
        config = self.configs.current()
        routers = {n: adapter_for(n) for n in config.clis}  # 每个 CLI 能否当 router（配置页置灰并显示原因）
        with self.store.tx() as tx:
            cache = tx.kv_get("gitee-repos")
        info = self.router_info() or {}
        snap = self.snapshot() if self.snapshot else {}
        session = info.get("session") or ("pb-router" if "pb-router" in self.sessions() else f"pb-router-{info.get('cli', 'claude')}")
        runtime = {"cli": info.get("cli"), "model": info.get("model"), "effort": info.get("effort"),
                   "session": session, "alive": snap.get("router_alive"),
                   "pending": bool(info) and (info.get("cli", "claude"), info.get("model", ""), info.get("effort", "")) !=
                       (config.router_cli, config.router_model, config.router_effort)}
        return {"config": config.to_json(), "router_runtime": runtime,
                "repos": {"at": cache["at"] if cache else None, "count": len(cache["repos"]) if cache else 0},
                "clis": [{"name": n, "router_ok": a.restricted_ok, "router_why": a.restricted_why, **a.options()}
                         for n, a in routers.items()],
                "history": [{"version": h["version"], "at": h["at"], "note": h["note"]} for h in history],
                "groups": self._groups(), "groups_reconcile": self._kv("feishu-groups-reconcile"),
                "probe": self._kv("cli-probe") or [],
                "team_defaults": team_defaults(PROMPTS)}

    def _kv(self, k: str):
        with self.store.tx() as tx:
            return tx.kv_get(k)

    def _groups(self) -> list[dict]:
        """配置页「群」：机器人所在的群（含已退出），附最近工单。在群的排前面，各自按最近消息倒序。"""
        facts = feishu_groups(self.store)
        with self.store.tx() as tx:
            names = tx.kv_get("feishu-chat-names") or {}
            tickets = [Ticket.from_json(r) for r in tx.select("ticket", order="created_at DESC")]
            self._people = self._names(tx.kv_get("feishu-user-names"))
        by_chat: dict[str, list[Ticket]] = {}
        for t in tickets:
            by_chat.setdefault(t.channels[0].split(":", 1)[0], []).append(t)
        rows = []
        for chat_id, g in facts.items():
            ts = by_chat.get(chat_id, [])
            rows.append({"chat_id": chat_id, "name": names.get(chat_id) or "", "joined_at": g["joined_at"],
                         "added_by": self._who(g["added_by"]) if g["added_by"] else None,
                         "left_at": g["left_at"], "left_reason": g["left_reason"], "seen_at": g["seen_at"],
                         "open_tickets": sum(t.state == TicketState.open for t in ts),
                         "recent": [{"short": short(t.id, t.seq), "title": t.title, "open": t.state == TicketState.open,
                                     "at": t.created_at} for t in ts[:5]]})
        rows.sort(key=lambda r: (r["left_at"] is not None, -(r["seen_at"] or 0)))
        return rows
