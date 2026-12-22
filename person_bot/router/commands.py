"""router 的 pb 命令（spec §6.3，替代 superagent 的 orchestrator_* 工具）。回话规则照搬 superagent replies.md。"""
from __future__ import annotations

import time
from typing import Callable

from ..gate import admit
from ..ids import key
from ..intake import queue_on_thread
from ..model import Strength
from ..model import Input, ReportState, Ticket, TicketState, Trigger
from ..store import Store

NOTE_LIMIT = 100
REPLYABLE = (ReportState.ready, ReportState.blocked, ReportState.failed)


class RouterCommands:
    def __init__(self, store: Store, configs, evals, tickets, outbox, clock: Callable[[], float] = time.time,
                 cards=None):
        self.store, self.configs, self.evals, self.tickets, self.outbox, self.clock = (
            store, configs, evals, tickets, outbox, clock)
        self.cards = cards  # 问答、群总结的回复卡片（流式卡片设计 §4）

    def handle(self, cmd: str, body: dict) -> tuple[int, dict]:
        fn = getattr(self, f"cmd_{cmd}", None)
        if fn is None:
            return 404, {"error": f"未知命令 {cmd}"}
        try:
            return fn(body, self.clock())
        except KeyError as e:
            return 400, {"error": f"缺少或找不到：{e}"}
        except ValueError as e:
            return 400, {"error": str(e)}

    def cmd_route(self, body: dict, now: float) -> tuple[int, dict]:
        items = body.get("items")
        if not isinstance(items, list) or not 1 <= len(items) <= 20 or not all(isinstance(i, dict) for i in items):
            return 400, {"error": "items 必须是 1–20 个决定组成的列表"}
        # 人工接单只来自后台入口。不要信任模型给出的身份或工作树名称。
        items = [{k: v for k, v in i.items() if k not in ("by_person", "worktree_name")} for i in items]
        return 200, {"results": self.evals.decide(body["eval_id"], items, now)}

    def _batched(self, tx, trigger: Trigger) -> bool:
        """这条消息进入过研判（在研判中的批次里，或已有研判决定）。"""
        row = tx.get("thread", trigger.threads[0]) or {}
        if trigger.id in ((row.get("evaluating") or {}).get("trigger_ids") or []):
            return True
        return bool(tx.db.execute("SELECT 1 FROM decision WHERE value LIKE ? LIMIT 1",
                                  (f'%"{trigger.id}"%',)).fetchone())

    def cmd_stop(self, body: dict, now: float) -> tuple[int, dict]:
        """后续消息里有人要求停止：消息必须是白名单的人发在该工单话题上、已送给该工单的。"""
        with self.store.tx() as tx:
            t = self.tickets.load(tx, body["ticket_id"])
            trig = self._trigger(tx, body["trigger_id"])
            owned = any(i.trigger_id == trig.id and i.owned for i in t.inputs)
            if t.state != TicketState.open or not owned or not self.configs.current().is_whitelisted(trig.actor):
                return 400, {"error": "只能根据白名单的人发在该工单话题上的消息停止该工单"}
            self.tickets.stop(tx, t.id, by_person=True, now=now)
        return 200, {"ok": True}

    def _card(self, t: Ticket, trigger: Trigger) -> bool:
        return self.cards is not None and self.cards.uses_card(t.worker.value, trigger)

    def _trigger(self, tx, trigger_id: str) -> Trigger:
        row = tx.get("trigger", trigger_id)
        if row is None:
            raise KeyError(trigger_id)
        return Trigger.from_json(row)

    def cmd_reply(self, body: dict, now: float) -> tuple[int, dict]:
        purpose, limit = body["purpose"], None
        with self.store.tx() as tx:
            t = self.tickets.load(tx, body["ticket_id"]) if body.get("ticket_id") else None
            if purpose == "ack":
                trig = self._trigger(tx, body["trigger_id"])
                if not self._batched(tx, trig):
                    return 400, {"error": "只能对进入过研判的消息发确认语"}
                k, text, reply_to, channel = key("ack", trig.id), body["text"], trig.source_ref, trig.threads[0]
                if t is not None and self._card(t, trig):
                    return 200, {"queued": self.cards.open(tx, trigger=trig, ticket_id=t.id, worker=t.worker.value,
                                                           ack=text, now=now)}
            else:
                if t is None:
                    raise KeyError("ticket_id")
                source = self._trigger(tx, t.mandate.trigger_id)
                last = t.reports[-1] if t.reports else None
                if purpose == "result":
                    if last is None or last.state not in REPLYABLE:
                        return 400, {"error": "工单还没有 ready / blocked / failed 的报告，不能发结果"}
                    if last.state == ReportState.blocked and self.tickets.asks_owner(tx, t):
                        return 400, {"error": "群工单的受阻详情已由程序私聊林晓，群里只留状态，不要再发"}
                    k, text, reply_to, channel = key("result", t.id, str(len(t.reports))), body["text"], \
                        source.source_ref, t.channels[0]
                    if self._card(t, source) and self.cards.get(tx, source.id) is not None:
                        if last.state == ReportState.ready and not last.reply_to and last.summary:
                            text = last.summary  # 卡片用 worker 按要素写好的结果，不再经 router 改写
                        return 200, {"queued": self.cards.finish(tx, t.id, ok=last.state == ReportState.ready,
                                                                 text=text, now=now, worker=t.worker.value, key=k)}
                elif purpose == "attention":
                    if t.waiting:
                        return 400, {"error": "工单在等选仓库或克隆中：仓库只由林晓在后台或私聊里选，不要问发起人"}
                    if t.attention is None or body.get("human_action") != t.attention.question:
                        return 400, {"error": "human_action 必须原样复制工单当前的问题"}
                    if t.attention.trigger_id and not t.owns(t.attention.trigger_id):
                        return 403, {"error": "提问对象不属于本工单"}
                    if self.tickets.asks_owner(tx, t):
                        return 400, {"error": "群工单的问题已由程序私聊林晓，不在群里问，不用转发"}
                    asker = self._trigger(tx, t.attention.trigger_id) if t.attention.trigger_id else source
                    k, text = key("attention", t.attention.id), t.attention.question  # 只发原问题，不接受改写
                    if t.attention.recommend:
                        text += f"\n推荐：{t.attention.recommend}"
                    limit = len(text)  # 长度已在 pb report 时校验，不再按回复字数上限退回
                    reply_to, channel = asker.source_ref, asker.threads[0]
                    if self._card(t, asker):  # 问题照旧发文本（要提醒人）；卡片显示「等待回复」
                        self.cards.waiting(tx, t.id, text, now)
                elif purpose == "answer":
                    tid = body["trigger_id"]
                    if not t.owns(tid):
                        return 403, {"error": "回复对象不属于本工单"}
                    if not any(r.reply_to == tid for r in t.reports):
                        return 400, {"error": "worker 没有报告过对这条消息的回答"}
                    trig = self._trigger(tx, tid)
                    k, text, reply_to, channel = key("answer", tid), body["text"], trig.source_ref, trig.threads[0]
                    if self._card(t, trig):
                        answer_report = next(r for r in reversed(t.reports) if r.reply_to == tid)
                        if answer_report.state == ReportState.ready and t.worker.value in ("qa", "summary") and answer_report.summary:
                            text = answer_report.summary
                        return 200, {"queued": self.cards.finish(tx, t.id, ok=True, text=text, now=now, trigger=trig,
                                                                 worker=t.worker.value, key=k)}
                else:
                    return 400, {"error": f"未知 purpose：{purpose}"}
            worker = t.worker.value if t else None
            queued = self.outbox.queue(tx, key=k, ticket_id=t.id if t else None, worker=worker, channel=channel,
                                       purpose=purpose, text=text, reply_to=reply_to, now=now, limit=limit)
        return 200, {"queued": queued}

    def cmd_read(self, body: dict, now: float) -> tuple[int, dict]:
        ident = body["id"]
        with self.store.tx() as tx:
            row = tx.get("trigger", ident) or tx.get("ticket", ident)
            if row and body.get("around") and "actor" in row:  # 消息前后各几条；附件只看标记，不下载
                return 200, {"item": row, "around": self.tickets.around(tx, row, self.configs.current())}
            if row:
                return 200, {"item": row}
            msgs = [r for r in tx.select("trigger", order="at") if ident in r.get("threads", [])][-50:]
        return 200, {"thread": ident, "messages": msgs}

    @staticmethod
    def _summary(t: Ticket) -> dict:
        last = t.reports[-1] if t.reports else None
        return {"id": t.id, "seq": t.seq, "title": t.title, "worker": t.worker.value, "state": t.state.value,
                "channels": list(t.channels), "last_report": last.to_json() if last else None,
                "attention": t.attention.question if t.attention else None}

    def cmd_tickets(self, body: dict, now: float) -> tuple[int, dict]:
        with self.store.tx() as tx:
            rows = [Ticket.from_json(r) for r in tx.select("ticket", order="created_at DESC")]
        return 200, {"open": [self._summary(t) for t in rows if t.state == TicketState.open],
                     "recent_ended": [self._summary(t) for t in rows if t.state == TicketState.ended][:20]}

    def cmd_ticket(self, body: dict, now: float) -> tuple[int, dict]:
        action, tid = body["action"], body["ticket_id"]
        with self.store.tx() as tx:
            t = self.tickets.load(tx, tid)
            if action == "retry":
                self.tickets.effects.enqueue(tx, "launch", tid,
                                             {"ticket_id": tid, "resume": True, "pool": "auto", "manual": True}, now)
            elif action in ("status", "note"):
                text = ("router 请求状态：请用 pb report 汇报当前进展。" if action == "status"
                        else f"router 补充的事实（只作上下文）：{body['text'][:NOTE_LIMIT]}")
                self.tickets._add_input(tx, t, Input(key("input", tid, action, repr(now)), "note", None, text, now), now)
            else:
                return 400, {"error": f"未知 action：{action}"}
        return 200, {"ok": True}

    def cmd_requeue(self, body: dict, now: float) -> tuple[int, dict]:
        with self.store.tx() as tx:
            trig = self._trigger(tx, body["trigger_id"])
            strength, why = admit(trig, self.configs.current())
            if strength != Strength.explicit:
                return 400, {"error": f"这条消息没有通过准入（{why}），不能重新研判"}
            accepted = tx.db.execute("SELECT 1 FROM ticket WHERE json_extract(value,'$.mandate.trigger_id')=?",
                                     (trig.id,)).fetchone()
            row = tx.get("thread", trig.threads[0]) or {}
            busy = trig.id in row.get("pending", []) or trig.id in ((row.get("evaluating") or {}).get("trigger_ids") or [])
            if accepted or busy:
                return 400, {"error": "这条消息已经开过工单或正在研判"}
            queue_on_thread(tx, trig.threads[0], [trig.id])
        return 200, {"ok": True}

    def cmd_unsubscribe(self, body: dict, now: float) -> tuple[int, dict]:
        with self.store.tx() as tx:
            row = tx.get("thread", body["thread"]) or {}
            for tid in list(row.get("subscriptions", [])):
                self.tickets.unsubscribe(tx, tid, body["thread"])
        return 200, {"ok": True}
