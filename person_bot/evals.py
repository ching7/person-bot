"""研判：每个 Thread 串行批处理、超时、规则版本作废，以及 router 决定的校验与执行（spec §6）。"""
from __future__ import annotations

import dataclasses
import json
from typing import Any

from .config import AUTO_CLI, LAUNCH_SETTINGS, Config, ConfigStore
from .gate import JOIN_REASON
from .probe import FRESH_S, fastest
from .ids import key
from .intake import empty_thread
from .workers import profile
from .model import ActorKind, Addressed, Decision, DecisionKind, Trigger, WorkerKind
from .store import Store, Tx

ACK_LIMIT = 100
# router 不做技术判断（分工设计 2026-11-10）：这些字段由配置或 worker 决定，router 传来就忽略并提示
TECHNICAL_FIELDS = ("cli", "directory", "related_directories", "gitee_repo", "repo_question", "repo_candidates", "question")
MAX_EXPIRED_RETRIES = 2


@dataclasses.dataclass(frozen=True)
class Batch:
    eval_id: str
    thread: str
    trigger_ids: tuple[str, ...]
    policy_version: int
    started_at: float


def _save_thread(tx: Tx, thread: str, row: dict) -> None:
    active = int(bool(row["pending"]) or row["evaluating"] is not None)
    tx.put("thread", thread, row, active=active, subscribed=int(bool(row["subscriptions"])))


class Evals:
    def __init__(self, store: Store, configs: ConfigStore, tickets: Any, outbox: Any, repos: Any = None,
                 cards: Any = None):
        self.store = store
        self.cards = cards  # 问答、群总结的 ack 落到卡片（流式卡片设计 §4.1）
        self.configs = configs
        self.tickets = tickets
        self.outbox = outbox
        self.repos = repos

    # ---- 批次 ----
    def start_ready(self, now: float) -> list[Batch]:
        version = self.configs.current().version
        with self.store.tx() as tx:
            return [b for thread, row in self._threads(tx) if (b := self._start(tx, thread, row, version, now))]

    def start_thread(self, thread: str, now: float) -> Batch | None:
        """只给一个话题开批次（人工接单用），不碰其他话题。"""
        version = self.configs.current().version
        with self.store.tx() as tx:
            row = tx.get("thread", thread)
            return self._start(tx, thread, {**empty_thread(), **row}, version, now) if row else None

    @staticmethod
    def _start(tx: Tx, thread: str, row: dict, version: int, now: float) -> Batch | None:
        if row["evaluating"] is not None or not row["pending"]:
            return None
        # 旧版本可能在切换 Router 前就把入群事件排进队列。恢复时仅保留真实请求。
        kept = []
        for tid in row["pending"]:
            if (tx.get("trigger", tid) or {}).get("addressed") == Addressed.bot_added:
                disposition = tx.get("disposition", tid)
                if disposition:
                    tx.put("disposition", tid, disposition | {"result": "filtered", "reason": JOIN_REASON})
            else:
                kept.append(tid)
        row["pending"] = []
        if not kept:
            _save_thread(tx, thread, row)
            return None
        ids = tuple(kept)
        eval_id = key("eval", thread, str(version), repr(now), *ids)
        row["evaluating"] = {"eval_id": eval_id, "trigger_ids": list(ids), "decided": [],
                             "version": version, "started_at": now, "delivered_at": None}
        _save_thread(tx, thread, row)
        return Batch(eval_id, thread, ids, version, now)

    def mark_delivered(self, eval_id: str, now: float) -> None:
        with self.store.tx() as tx:
            found = self._find(tx, eval_id)
            if found:
                thread, row = found
                row["evaluating"]["delivered_at"] = now
                _save_thread(tx, thread, row)

    def expire(self, now: float, paused_s: float = 0) -> list[str]:
        timeout = self.configs.current().eval_timeout_s
        expired = []
        with self.store.tx() as tx:
            for thread, row in self._threads(tx):
                ev = row["evaluating"]
                if not ev or ev["delivered_at"] is None or now - ev["delivered_at"] <= timeout + paused_s:
                    continue
                expired.append(ev["eval_id"])
                row["expired"] += 1
                if row["expired"] <= MAX_EXPIRED_RETRIES:
                    self._requeue(row)
                else:
                    self._unavailable(tx, thread, row, "timeout", now, requeue=False)
                    row["expired"] = 0
                _save_thread(tx, thread, row)
        return expired

    def relay_dropped(self, eval_id: str, now: float) -> None:
        """候选没能送进 router（已丢弃）：记研判失败、清出研判中，后台首页可重新研判或忽略。不自动重排。"""
        with self.store.tx() as tx:
            found = self._find(tx, eval_id)
            if found:
                thread, row = found
                self._unavailable(tx, thread, row, "relayDropped", now, requeue=False)
                _save_thread(tx, thread, row)

    def shift_delivered(self, by_s: float) -> None:
        """暂停恢复后：研判中的批次送达时间顺延暂停时长，不因暂停超时。"""
        with self.store.tx() as tx:
            for thread, row in self._threads(tx):
                ev = row["evaluating"]
                if ev and ev.get("delivered_at") is not None:
                    ev["delivered_at"] += by_s
                    _save_thread(tx, thread, row)

    def policy_changed(self, new_version: int, now: float) -> None:
        with self.store.tx() as tx:
            for thread, row in self._threads(tx):
                ev = row["evaluating"]
                if ev and ev["version"] != new_version:
                    self._unavailable(tx, thread, row, "policyChanged", now, requeue=True)
                    _save_thread(tx, thread, row)

    # ---- router 决定 ----
    def decide(self, eval_id: str, items: list[dict], now: float) -> list[dict]:
        config = self.configs.current()
        results = []
        with self.store.tx() as tx:
            found = self._find(tx, eval_id)
            if found is None:
                return [self._result(i, "evalFinished") for i in items]
            thread, row = found
            ev = row["evaluating"]
            old = tx.get("config_version", str(ev["version"])) if ev["version"] != config.version else None
            # 模型/CLI 启动设置只影响下一次启动，允许当前研判自然完成。
            comparable = lambda c: {k: v for k, v in c.to_json().items() if k not in LAUNCH_SETTINGS | {"version"}}
            same_policy = old is not None and comparable(Config.from_json(old["config"])) == comparable(config)
            if ev["version"] != config.version and not same_policy:
                self._unavailable(tx, thread, row, "policyChanged", now, requeue=True)
                _save_thread(tx, thread, row)
                return [self._result(i, "policyChanged") for i in items]
            for item in items:
                results.append(self._apply_isolated(tx, thread, ev, item, config, now))
            # 接单、挂接会改订阅和队列，以库里最新的话题记录为准，只写回研判状态
            row = {**empty_thread(), **tx.get("thread", thread), "evaluating": ev}
            if set(ev["decided"]) >= set(ev["trigger_ids"]):
                row["evaluating"] = None
                row["expired"] = 0
            _save_thread(tx, thread, row)
        return results

    def _apply_isolated(self, tx: Tx, thread: str, ev: dict, item: dict, config: Config, now: float) -> dict:
        """每条决定一个 SAVEPOINT：被拒的那条不留下任何部分写入，也不影响同批其他条。"""
        tx.db.execute("SAVEPOINT item")
        try:
            result = self._apply(tx, thread, ev, item, config, now)
        except KeyError:
            result = self._result(item, "unknownTicket")
        except (RuntimeError, ValueError) as e:
            result = self._result(item, type(e).__name__)
        if not result["ok"]:
            tx.db.execute("ROLLBACK TO item")
        tx.db.execute("RELEASE item")
        return result

    def outstanding(self) -> list[Batch]:
        """所有仍在研判中的批次（含尚未送进 router 的），router 重启时据此重新投递。"""
        with self.store.tx() as tx:
            return [Batch(r["evaluating"]["eval_id"], thread, tuple(r["evaluating"]["trigger_ids"]),
                          r["evaluating"]["version"], r["evaluating"]["started_at"])
                    for thread, r in self._threads(tx) if r["evaluating"]]

    def _apply(self, tx: Tx, thread: str, ev: dict, item: dict, config: Config, now: float) -> dict:
        tid = item.get("trigger_id")
        if tid not in ev["trigger_ids"] or tid in ev["decided"]:
            return self._result(item, "unknownTrigger")
        trigger = Trigger.from_json(tx.get("trigger", tid))
        if trigger.addressed == Addressed.bot_added:
            # 升级前已交给旧 Router 的批次仍可能返回 accept，按忽略收尾。
            item = {"trigger_id": tid, "kind": "ignore", "reason": JOIN_REASON}
        kind = item.get("kind")
        ignored = []
        if kind == "accept":
            # 人工接单（后台）可以直接指定目录；router 的技术字段一律忽略。CLI 按 worker 类型取配置，默认 claude
            keep = ("directory",) if item.get("by_person") else ()
            ignored = [f for f in TECHNICAL_FIELDS if item.get(f) and f not in keep]
            item = {k: v for k, v in item.items() if k not in TECHNICAL_FIELDS or k in keep}
            item["cli"] = (config.worker_cli or {}).get(item.get("worker")) or "claude"
            if item["cli"] == AUTO_CLI:  # 取探测回合正常、耗时最短的；没有可信结果就用 claude
                item["cli"] = fastest(tx.kv_get("cli-probe"), config.clis, now, FRESH_S if config.probe_auto else None) or "claude"
        error = self._validate(item, config, now) if kind == "accept" else None
        if kind not in ("accept", "attach", "stop", "ignore"):
            error = "badKind"
        if error:
            return self._result(item, error)
        group_message = (trigger.chat_type == "group" and trigger.actor_kind == ActorKind.person
                         and (trigger.addressed in (Addressed.mention_bot, Addressed.mention_owner)
                              or trigger.meta.get("group_continuation")))
        if kind != "ignore":
            # 重新排队时，入队前的白名单或群设置可能已失效。保留合法的引用和同群接续。
            if trigger.actor_kind != ActorKind.person or not config.is_whitelisted(trigger.actor):
                return self._result(item, "notWhitelisted")
            if trigger.chat_type == "group" and trigger.source == "feishu":
                mode = config.group(trigger.chat_id).receive
                if mode == "off" or (mode != "all" and (trigger.addressed == Addressed.mention_owner
                                                          or trigger.meta.get("group_continuation"))):
                    return self._result(item, "groupDisabled")
        ticket_id = None
        if kind == "accept":
            if tx.db.execute("SELECT 1 FROM ticket WHERE json_extract(value,'$.mandate.trigger_id')=? LIMIT 1",
                             (tid,)).fetchone():
                return self._result(item, "alreadyAccepted")
            t = self.tickets.accept(tx, trigger=trigger, item=item | {"eval_id": ev["eval_id"]},
                                    policy_version=ev["version"], now=now)
            ticket_id = t.id
            if self.cards is not None and self.cards.uses_card(item["worker"], trigger):
                self.cards.open(tx, trigger=trigger, ticket_id=t.id, worker=item["worker"], ack=item.get("ack") or "",
                                now=now)
            elif item.get("ack"):
                self.outbox.queue(tx, key=key("ack", tid), ticket_id=t.id, worker=item["worker"],
                                  channel=t.channels[0] if t.channels else trigger.threads[0], purpose="ack",
                                  text=item["ack"], reply_to=trigger.source_ref, now=now)
        elif kind in ("attach", "stop"):
            ticket_id = item.get("ticket_id")
            if kind == "stop":
                row = tx.get("ticket", ticket_id or "")
                if row is None or not set(trigger.threads) & set(row.get("subscriptions", [])):
                    return self._result(item, "stopOtherThread")  # 只能停这条消息所在话题上的工单
            if kind == "attach":
                if group_message:
                    allowed = {t.id for t in self.tickets.group_candidates(tx, trigger, trigger.at, config.group_window_s)}
                    ticket = self.tickets.load(tx, ticket_id)
                    if ticket_id not in allowed and not set(trigger.threads) & set(ticket.subscriptions):
                        return self._result(item, "continuationMismatch")
                self.tickets.attach(tx, ticket_id, tid, now)
            else:
                self.tickets.stop(tx, ticket_id, by_person=True, now=now)
        if self.cards is not None and kind in ("ignore", "stop"):  # 研判前先发的回执卡片：没接单，收尾成说明
            self.cards.dismiss(tx, tid, "ignored" if kind == "ignore" else "stopped", now)
        delivered = ev["delivered_at"]
        self._record(tx, ev["eval_id"], thread, (tid,), DecisionKind(kind), item.get("reason", ""), now,
                     ticket_id, item.get("category"), now - delivered if delivered is not None else None)
        ev["decided"].append(tid)
        result = {"trigger_id": tid, "ok": True, "error": None, "ticket_id": ticket_id}
        if ignored:
            result["ignored"] = ignored
            result["note"] = "这些字段已废弃并被忽略：CLI 按配置，目录与仓库由 worker 判断"
        return result

    def _validate(self, item: dict, config: Config, now: float) -> str | None:
        if item.get("worker") not in {w.value for w in WorkerKind}:
            return "badWorker"
        directory = item.get("directory")   # 只有人工接单会带
        if directory is not None:
            d = config.directory(directory)
            if d is None:
                return "badDirectory"
            if profile(item["worker"]).writes and d.kind == "doc":
                return "docDirectoryReadOnly"
        if item.get("cli") not in config.clis:
            return "badCli"
        if len(item.get("ack") or "") > ACK_LIMIT:
            return "ackTooLong"
        return None

    # ---- 内部 ----
    @staticmethod
    def _result(item: dict, error: str) -> dict:
        return {"trigger_id": item.get("trigger_id"), "ok": False, "error": error, "ticket_id": None}

    @staticmethod
    def _threads(tx: Tx) -> list[tuple[str, dict]]:
        rows = tx.db.execute("SELECT id, value FROM thread WHERE active=1 ORDER BY rowid").fetchall()
        return [(r[0], {**empty_thread(), **json.loads(r[1])}) for r in rows]

    def _find(self, tx: Tx, eval_id: str) -> tuple[str, dict] | None:
        for thread, row in self._threads(tx):
            if row["evaluating"] and row["evaluating"]["eval_id"] == eval_id:
                return thread, row
        return None

    @staticmethod
    def _requeue(row: dict) -> None:
        ev = row["evaluating"]
        rest = [t for t in ev["trigger_ids"] if t not in ev["decided"]]
        row["pending"] = rest + [t for t in row["pending"] if t not in rest]
        row["evaluating"] = None

    def _unavailable(self, tx: Tx, thread: str, row: dict, reason: str, now: float, requeue: bool) -> None:
        ev = row["evaluating"]
        rest = tuple(t for t in ev["trigger_ids"] if t not in ev["decided"])
        self._record(tx, ev["eval_id"], thread, rest, DecisionKind.unavailable, reason, now, None, None, None)
        if requeue:
            self._requeue(row)
        else:
            row["evaluating"] = None
            if self.cards is not None:  # 不再自动重试：回执卡片别一直挂着「正在处理」
                for tid in rest:
                    self.cards.dismiss(tx, tid, "unavailable", now)

    def _record(self, tx: Tx, eval_id: str, thread: str, trigger_ids: tuple[str, ...], kind: DecisionKind,
                reason: str, now: float, ticket_id: str | None, category: str | None,
                router_seconds: float | None) -> None:
        d = Decision(key("decision", eval_id, *trigger_ids, kind.value, repr(now)), eval_id, thread, trigger_ids,
                     kind, reason, now, ticket_id, category, router_seconds)
        tx.put("decision", d.id, d.to_json(), at=now)
        events = getattr(self.tickets, "events", None)
        if events is not None:  # 路由决定：工单号此时可能还没有，用群名和决定类型串联
            chat_id = thread.split(":", 1)[0]
            name = "后台" if chat_id == "web" else (tx.kv_get("feishu-chat-names") or {}).get(chat_id) or chat_id
            seq = (tx.get("ticket", ticket_id) or {}).get("seq") if ticket_id else None
            events.log("route", now, ticket=f"T-{seq:04d}" if seq else None, chat=name, actor="router",
                       kind=kind.value, category=category, messages=len(trigger_ids),
                       router_s=round(router_seconds, 1) if router_seconds is not None else None)
