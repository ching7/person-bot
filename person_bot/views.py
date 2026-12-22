"""后台各页的数据（spec §11）：只读库，算成页面要的字典。任何返回值都不含消息正文。"""
from __future__ import annotations

import csv
import io
import json
import math
import time
from pathlib import Path
from typing import Any, Callable

from .agents import adapter_for
from .config import ConfigStore
from .effects import HEALTH_FAILURES
from .executor.launch import team_defaults
from .feishu.groups import groups as feishu_groups
from . import review
from .gitee.api import parse_pr
from .ids import short
from .model import Decision, DecisionKind, ReportState, Stage, Ticket, TicketState, Trigger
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
HISTORY_S = 90 * 86400  # 统计最长 90 天，更早的已结束工单不再读


def p95(xs: list[float]) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return xs[max(0, math.ceil(0.95 * len(xs)) - 1)]


def avg(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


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
    def _load(self, history: bool = True) -> dict[str, Any]:
        """读库。只取进行中的工单和近 HISTORY_S 内的历史（全局锁内，量要可控）；history=False 时不读工单和决定。"""
        since = self.clock() - HISTORY_S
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
        """演练场的「幕后」：这几张工单的概况，以及其中等本人处理的事（与首页「待处理」同一份）。"""
        with self.store.tx() as tx:
            self._people = self._names(tx.kv_get("feishu-user-names"))
            rows = [r for r in (tx.get("ticket", i) for i in ids) if r]
            effects = tx.select("effect")
        tickets = {r["id"]: self._ticket_row(Ticket.from_json(r), effects, {}) for r in rows}
        pending = [p for p in self.home()["pending"]
                   if ((p.get("ticket") or {}).get("id") or p.get("ticket_id")) in ids] if any(
                       t["stage"] != "ended" for t in tickets.values()) else []
        return {"tickets": tickets, "pending": pending}

    # ---- 首页 ----
    def home(self, now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        data = self._load()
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
                pending.append({"kind": "owner_todo", "todo_id": x["id"], "since": x["at"], "text": x["text"],
                                "where": x.get("chat"), "short": x["short"], "title": x["title"],
                                "options": self.tickets.todo_options(x)})
        with self.store.tx() as tx:
            problems = [r for r in tx.select("outbox", "state='pending'", order="seq") if r["failures"] >= HEALTH_FAILURES]
        for r in problems:
            pending.append({"kind": "outbox", "key": r["key"], "error": r["error"], "since": r["at"],
                            "ticket": r["ticket_id"], "purpose": r["purpose"]})
        pending.sort(key=lambda p: p["since"])
        counts: dict[str, int] = {}
        active = []   # 进行中的工单，不含本轮已交付、话题尚未过期的记录
        for t in tickets:
            if t.state == TicketState.open:
                s = self._stage(t, effects)
                counts[s] = counts.get(s, 0) + 1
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
        return {"pending": pending, "today": self._kpis(tickets, data["decisions"], day_start(now), now),
                "week": self._kpis(tickets, data["decisions"], now - 7 * 86400, now), "counts": counts,
                "build": WEB_BUILD(),  # 页面脚本的版本：变了页面自己刷新，免得开着的标签页一直用旧脚本
                "slots": self._slots(), "clis": data["kv"]["cli-probe"] or [], "health": self._health(data, problems),
                "policy_version": self.configs.current().version, "now": now,
                "today_candidates": self._today_candidates(data["decisions"], day_start(now), now),
                "recent_done": self._recent_done(tickets, data, now),
                "active": active, "evaluating": evaluating}

    @staticmethod
    def _today_candidates(decisions: list[Decision], since: float, now: float) -> dict:
        """今天（本地 0 点起）router 判过的候选条数：接单与忽略各记一次，研判失败不计。"""
        n = {DecisionKind.accept: 0, DecisionKind.ignore: 0}
        for d in decisions:
            if d.kind in n and since <= d.at <= now:
                n[d.kind] += len(d.trigger_ids) or 1
        return {"accepted": n[DecisionKind.accept], "ignored": n[DecisionKind.ignore]}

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

    def _kpis(self, tickets: list[Ticket], decisions: list[Decision], since: float, now: float) -> dict:
        ts = [t for t in tickets if since <= t.created_at <= now]
        ended = [t for t in ts if t.state == TicketState.ended and t.end_reason != "dropped"]
        rsec = [d.router_seconds for d in decisions if since <= d.at <= now and d.router_seconds is not None]
        wsec = [s for s in (worker_seconds(t) for t in ts) if s is not None]
        return {"tickets": len(ts), "success_rate": (sum(t.end_reason in SUCCESS for t in ended) / len(ended)
                                                     if ended else None),
                "router_avg": avg(rsec), "router_p95": p95(rsec), "worker_avg": avg(wsec), "worker_p95": p95(wsec)}

    # ---- 翻页 ----
    @staticmethod
    def _paging(q: dict) -> tuple[int, int]:
        def num(k, default):
            v = str(q.get(k) or "")
            return int(v) if v.isdigit() else default
        return max(num("page", 1), 1), min(max(num("size", 10), 1), 100)

    # ---- 工单 ----
    def tickets_page(self, q: dict) -> dict:
        data = self._load()
        rs = self._router_seconds(data["decisions"])
        rows = [self._ticket_row(t, data["effects"], rs) for t in data["tickets"]]
        if q.get("state"):
            rows = [r for r in rows if r["stage"] == q["state"] or (q["state"] == "open" and r["stage"] != "ended")]
        if q.get("worker"):
            rows = [r for r in rows if r["worker"] == q["worker"]]
        if q.get("directory"):
            rows = [r for r in rows if r["directory"] == q["directory"]]
        if q.get("search"):
            s = q["search"].lower()
            rows = [r for r in rows if s in r["short"].lower() or s in r["title"].lower() or s in r["id"]]
        page, size = self._paging(q)
        rows_page = rows[(page - 1) * size:page * size]
        live = self.sessions()
        sess = {t.id: t.assignments[-1].session for t in data["tickets"] if t.assignments}
        for r in rows_page:  # tmux 会话还在才能 attach / 关闭会话
            r["session_alive"] = bool(sess.get(r["id"])) and sess[r["id"]] in live
        return {"rows": rows_page, "total": len(rows), "page": page, "size": size,
                "directories": [d.path for d in self.configs.current().directories]}

    # ---- 对话摘要 ----
    def _where_thread(self, thread: str, data: dict) -> str:
        if thread.startswith("gitee:"):
            return "PR " + thread[len("gitee:"):]
        if thread.startswith("user:"):
            return "私聊 " + self._who(thread[len("user:"):])
        chat = thread.split(":", 1)[0]
        if (data["kv"]["feishu-chats"] or {}).get(chat) == "p2p":
            return "私聊"
        return (data["kv"]["feishu-chat-names"] or {}).get(chat) or f"群 {chat[:10]}…"

    def conversations(self, q: dict) -> dict:
        data = self._load()
        page, size = self._paging(q)
        by_trigger: dict[str, Decision] = {}
        for d in data["decisions"]:
            for tid in d.trigger_ids:
                by_trigger.setdefault(tid, d)
        seq = {t.id: short(t.id, t.seq) for t in data["tickets"]}
        rows = []
        with self.store.tx() as tx:
            total = tx.db.execute("SELECT COUNT(*) FROM trigger").fetchone()[0]
            triggers = tx.select("trigger", order="at DESC LIMIT ? OFFSET ?", params=(size, (page - 1) * size))
            disps = {t["id"]: tx.get("disposition", t["id"]) or {} for t in triggers}
        for row in triggers:
            t = Trigger.from_json(row)
            d, disp = by_trigger.get(t.id), disps[t.id]
            ticket = (d.ticket_id if d and d.ticket_id else (disp.get("ticket_ids") or [None])[0])
            if t.source == "gitee":
                how = "PR 评论"
            elif t.addressed is not None:
                how = HOW_LABEL[t.addressed.value]
            else:
                how = "话题内" if not t.threads[0].endswith(f":{t.source_ref}") else "群消息"
            rows.append({"at": t.at, "who": self._who(t.actor), "where": self._where_thread(t.threads[0], data),
                         "chat": t.chat_id if t.chat_type == "group" else None,
                         "how": how, "category": (d.category if d else None) or "",
                         "result": DECISION_LABEL[d.kind.value] if d else DISPOSITION_LABEL.get(disp.get("result"), disp.get("result") or ""),
                         "reason": OLD_REASON.get(r := (d.reason if d else disp.get("reason")) or "", r),
                         "ticket": seq.get(ticket) if ticket else None})
        return {"rows": rows, "total": total, "page": page, "size": size}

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
        events = []
        with self.store.tx() as tx:
            for d in tx.select("disposition", order="rowid DESC LIMIT 20"):
                if "at" in d:
                    events.append({"at": d["at"], "result": DISPOSITION_LABEL.get(d.get("result"), d.get("result")),
                                   "reason": OLD_REASON.get(d.get("reason") or "", d.get("reason") or "")})
        events.sort(key=lambda e: -e["at"])
        snap = self.snapshot() if self.snapshot else {}
        return {"paused": data["paused"], "waiting": waiting, "evaluating": evaluating, "deliveries": deliveries,
                "outbox": out, "slots": self._slots(), "events": events[:20],
                "duplicates": data["kv"]["stats-duplicates"] or 0,
                "router": {"alive": snap.get("router_alive"), "started_at": info.get("started_at"),
                           "restarts": info.get("restarts", 0), "attach": "tmux attach -t " + (info.get("session") or
                               ("pb-router" if "pb-router" in self.sessions() else f"pb-router-{info.get('cli', 'claude')}")),
                           "relay_pending": len(self.relay.pending()),
                           "problems": (data["kv"]["router-problem"] or [])[-5:]}}

    # ---- 统计 ----
    def stats(self, days: int, now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        days = days if days in (7, 30, 90) else 7
        since = day_start(now) - (days - 1) * 86400
        data = self._load()
        ts = [t for t in data["tickets"] if t.created_at >= since]
        daily = []
        for i in range(days):
            a = since + i * 86400
            daily.append({"day": time.strftime("%m-%d", time.localtime(a)),
                          "tickets": sum(a <= t.created_at < a + 86400 for t in ts)})

        def group(keyf) -> list[dict]:
            g: dict[str, list[Ticket]] = {}
            for t in ts:
                g.setdefault(keyf(t) or "（无）", []).append(t)
            out = []
            for k, v in sorted(g.items(), key=lambda kv: -len(kv[1])):
                ended = [t for t in v if t.state == TicketState.ended and t.end_reason != "dropped"]
                ws = [s for s in (worker_seconds(t) for t in v) if s is not None]
                out.append({"key": k, "tickets": len(v),
                            "success_rate": sum(t.end_reason in SUCCESS for t in ended) / len(ended) if ended else None,
                            "worker_avg": avg(ws)})
            return out
        return {"days": days, "kpi": self._kpis(data["tickets"], data["decisions"], since, now), "daily": daily,
                "by_worker": group(lambda t: t.worker.value), "by_cli": group(lambda t: t.cli),
                "by_person": group(lambda t: self._who(t.mandate.actor)), "by_directory": group(lambda t: t.directory)}

    def stats_csv(self, days: int, now: float | None = None) -> str:
        s = self.stats(days, now)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["维度", "取值", "工单数", "成功率", "worker 平均耗时（秒）"])
        for dim, label in (("by_worker", "worker"), ("by_cli", "CLI"), ("by_person", "人"), ("by_directory", "目录")):
            for r in s[dim]:
                w.writerow([label, r["key"], r["tickets"],
                            "" if r["success_rate"] is None else f"{r['success_rate']:.0%}",
                            "" if r["worker_avg"] is None else round(r["worker_avg"])])
        w.writerow([])
        w.writerow(["日期", "工单数"])
        for d in s["daily"]:
            w.writerow([d["day"], d["tickets"]])
        return buf.getvalue()

    # ---- 复盘 ----
    def reviews(self, period: str | None = None, now: float | None = None) -> dict:
        """统计页「复盘」：各期列表，和选中那一期的指标、建议、处理结论。默认看最近一份周报那一期。
        数字每次从事件日志重算，记下来的只有本人对每条建议的结论（review_item 事件）。"""
        now = self.clock() if now is None else now
        events = self.tickets.events.read(0)
        periods = review.periods(events[0]["at"] if events else None, now)
        cur = next((p for p in periods if p["id"] == period), periods[min(1, len(periods) - 1)])
        s = review.build(events, cur["since"], cur["until"], now)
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
                "history": [{"version": h["version"], "at": h["at"], "note": h["note"]} for h in history[:50]],
                "groups": self._groups(), "groups_reconcile": self._kv("feishu-groups-reconcile"),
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
