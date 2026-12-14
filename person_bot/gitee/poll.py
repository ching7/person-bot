"""轮询已绑定到工单的 PR（spec §9、§7.6）：新评论作为 Trigger 回流，PR 全部合并或关闭后结束工单。"""
from __future__ import annotations

import logging
from datetime import datetime

from ..config import Config, ConfigStore
from ..ids import key
from ..model import ActorKind, TicketState, Trigger
from ..store import Store
from .api import MARK_PREFIX, GiteeError, pr_thread

log = logging.getLogger(__name__)

BIND_SKEW_S = 60  # 绑定前这么久之内的评论也收（两边时钟差）
DONE_TEXT = {"merged": "已合并", "closed": "已关闭"}


def _ts(s: str | None) -> float:
    try:
        return datetime.fromisoformat(s).timestamp() if s else 0.0
    except ValueError:
        return 0.0


def from_note(repo: str, iid: int, note: dict, config: Config) -> Trigger | None:
    body = (note.get("note") or note.get("body") or "").strip()
    if not body or MARK_PREFIX in body:
        return None
    author = note.get("author") or {}
    user = author.get("username") or author.get("login") or author.get("user_name") or ""
    kind = ActorKind.bot if user.endswith("_bot") else ActorKind.person
    nid = note["id"]
    return Trigger(key("gitee", repo, str(iid), str(nid)), "gitee", f"{repo}!{iid}#{nid}", (pr_thread(repo, iid),),
                   user, kind, None, None, "gitee", _ts(note.get("created_at")), body,
                   {"author_name": author.get("name") or user, "pr": f"{repo}!{iid}"})


class PrPoller:
    name = "gitee"
    interval_s = 10

    def __init__(self, store: Store, configs: ConfigStore, intake, tickets, outbox, api):
        self.store, self.configs, self.intake, self.tickets, self.outbox, self.api = \
            store, configs, intake, tickets, outbox, api
        self._last = None

    def run_once(self, now: float) -> dict:
        if self._last is not None and now - self._last < self.configs.current().gitee_poll_s:
            return {"skipped": 1}
        self._last = now
        with self.store.tx() as tx:
            keys = tx.kv_get("gitee-prs") or []
            bindings = {k: tx.kv_get(f"gitee-pr:{k}") for k in keys}
        stats = {"notes": 0, "closed": 0, "errors": 0}
        for k, b in bindings.items():
            if not b or b["state"] != "opened":
                continue
            try:
                stats["notes"] += self._notes(k, b, now)
                state = self.api.pr(b["repo"], b["iid"]).get("state") or "opened"
            except GiteeError as e:
                if e.gone:  # PR 被删除或仓库改名：当作关闭
                    log.info("PR %s 已不可达（%s），按关闭处理", k, e)
                    self._closed(k, "closed", now)
                    stats["closed"] += 1
                    continue
                self._error(k, e, now)
                stats["errors"] += 1
                continue
            except (OSError, ValueError) as e:
                log.warning("轮询 PR %s 失败：%s", k, e)
                with self.store.tx() as tx:
                    tx.kv_set(f"gitee-poll-error:{k}", {"at": now, "error": str(e)})
                stats["errors"] += 1
                continue
            if state in DONE_TEXT:
                self._closed(k, state, now)
                stats["closed"] += 1
        return stats

    def _error(self, k: str, e: Exception, now: float) -> None:
        log.warning("轮询 PR %s 失败：%s", k, e)
        with self.store.tx() as tx:
            tx.kv_set(f"gitee-poll-error:{k}", {"at": now, "error": str(e)})

    def _echoes(self, thread: str) -> set[str]:
        """发到这个 PR 的回复正文：PR 用的是本人账号，Gitee 若吞掉了标记，靠正文认出自己的话。"""
        with self.store.tx() as tx:
            return {r["text"].strip() for r in tx.select("outbox", "channel=?", (thread,))}

    def _notes(self, k: str, b: dict, now: float) -> int:
        notes = self.api.notes(b["repo"], b["iid"])
        cursor = b.get("cursor")
        fresh = [n for n in notes if (n["id"] > cursor if cursor is not None
                                      else _ts(n.get("created_at")) >= b["bound_at"] - BIND_SKEW_S)]
        config = self.configs.current()
        owner = next((p.gitee for p in config.whitelist if p.open_id == config.owner_open_id and p.gitee), None)
        echoes = self._echoes(pr_thread(b["repo"], b["iid"])) if owner else set()
        new = 0
        for n in fresh:
            t = from_note(b["repo"], b["iid"], n, config)
            if t is not None and t.actor == owner and (t.text or "").strip() in echoes:
                continue
            if t is not None and self.intake.receive(t, now) != "duplicate":
                new += 1
        if notes:
            with self.store.tx() as tx:
                cur = tx.kv_get(f"gitee-pr:{k}")
                cur["cursor"] = max([cursor or 0] + [n["id"] for n in notes])
                tx.kv_set(f"gitee-pr:{k}", cur)
        return new

    def _closed(self, k: str, state: str, now: float) -> None:
        with self.store.tx() as tx:
            b = tx.kv_get(f"gitee-pr:{k}")
            b["state"] = state
            tx.kv_set(f"gitee-pr:{k}", b)
            for tid in b["tickets"]:
                t = self.tickets.load(tx, tid)
                source = tx.get("trigger", t.mandate.trigger_id) or {}
                self.outbox.queue(tx, key=key("notice", "pr", k, tid), ticket_id=tid, worker=t.worker.value,
                                  channel=t.channels[0], purpose="notice", text=f"PR !{b['iid']} {DONE_TEXT[state]}",
                                  reply_to=source.get("source_ref"), now=now)
                if t.state == TicketState.open:
                    reason = self.tickets.prs_done(tx, t)
                    if reason:
                        self.tickets.end(tx, tid, reason, now)
