"""收件：去重、扇出、私聊接续、恢复、入研判队列（spec §5、§7.4、§7.4.1）。"""
from __future__ import annotations

import re

from typing import Any
from dataclasses import replace

from .config import ConfigStore
from .gate import admit
from .ids import key
from .model import ActorKind, Addressed, Strength, Trigger
from .store import Store, Tx, is_paused

TEXT_KEEP_S = 7 * 86400
DENY_NOTICE_GAP_S = 6 * 3600   # 同一人在同一群被拦，6 小时内只提示一次
DENY_NOTICE_FRESH_S = 600      # 重启补收的旧消息不提示
RECEIPT_FRESH_S = 600          # 重启补收的旧消息不补发「正在处理」卡片
DENY_RECENT_KEEP_S = 86400     # 被拦的 @ 记录保留一天，供 pb grant 找「刚才的人」


def empty_thread() -> dict:
    return {"pending": [], "evaluating": None, "expired": 0, "subscriptions": []}


def queue_on_thread(tx: Tx, thread: str, trigger_ids: list[str], front: bool = False) -> None:
    row = tx.get("thread", thread) or empty_thread()
    new = [t for t in trigger_ids if t not in row["pending"]]
    row["pending"] = new + row["pending"] if front else row["pending"] + new
    tx.put("thread", thread, row, active=1, subscribed=int(bool(row["subscriptions"])))


def parse_repo_choice(text: str, candidates: list[str]) -> dict | None:
    """林晓私聊里的选仓库回复 → resolve_repo 的选择；不是选择就返回 None。"""
    text = text.strip()
    if text == "不涉及代码":
        return {"no_code": True}
    if text == "放弃":
        return {"give_up": True}
    if text.isdecimal() and 1 <= int(text) <= len(candidates):
        return {"repo": candidates[int(text) - 1]}
    if text in candidates:
        return {"repo": text}
    return None


def chosen_text(choice: dict) -> str:
    if choice.get("no_code"):
        return "已改为问答处理"
    if choice.get("give_up"):
        return "已放弃"
    return f"已选 {choice.get('repo') or choice.get('directory')}，开始处理"


# 本人对待办的口头答复：第一项（做 / 放行）和第二项（不做 / 不发）
OWNER_YES = re.compile(r"(?:1|①|一|确认|同意|可以|放行|发吧?|好的?|行|是|ok|okay|yes|已处理|处理了|已完成|done)", re.I)
OWNER_NO = re.compile(r"(?:2|②|二|不|否|不发|不行|不同意|不可以|拒绝|不处理|不用|算了|no)", re.I)


# 本人答复群工单的提问：「按推荐」即采纳 worker 推荐的做法；以工单号开头指明答哪一张
TAKE_RECOMMEND = re.compile(r"就?(?:按|照|同意|采纳)你?的?(?:推荐|建议)(?:办|来|做|执行|处理)?")
ASK_LABEL = re.compile(r"(?:T-?|#)(\d{1,6})[\s:：,，]*", re.I)


class Intake:
    def __init__(self, store: Store, configs: ConfigStore, tickets: Any, repairs: Any = None):
        self.store = store
        self.configs = configs
        self.tickets = tickets
        self.repairs = repairs   # CLI 修复确认：本人私聊回「同意 / 拒绝」

    def receive(self, trigger: Trigger, now: float) -> str:
        config = self.configs.current()
        with self.store.tx() as tx:
            if trigger.source == "feishu" and trigger.chat_id:
                refs = [trigger.meta.get("parent_id"), *(t.partition(":")[2] for t in trigger.threads)]
                for ref in refs:
                    original = tx.kv_get(f"feishu-reply-thread:{ref}") if ref else None
                    if original and original.split(":")[0] == trigger.chat_id:
                        trigger = replace(trigger, threads=(original,))
                        break
            if not tx.insert_new("trigger", trigger.id, trigger.to_json(), at=trigger.at):
                tx.kv_set("stats-duplicates", (tx.kv_get("stats-duplicates") or 0) + 1)  # 后台「重复推送已去重」
                return "duplicate"
            result, reason, ticket_ids = self._route(tx, trigger, config, now)
            self._receipt(tx, trigger, result, config, now)
            tx.put("disposition", trigger.id,
                   {"trigger_id": trigger.id, "result": result, "reason": reason, "ticket_ids": ticket_ids, "at": now})
            return result

    def _route(self, tx: Tx, trigger: Trigger, config, now: float) -> tuple[str, str, list[str]]:
        if trigger.addressed == Addressed.bot_added:
            # LiveFeed 已经登记群信息。进群不投递给旧工单，也不发回执或创建新工单。
            strength, reason = admit(trigger, config)
            return strength.value, reason, []
        # 只接受真实本人私聊。不能让同一句「1」或「同意」按分支顺序碰巧批准一项操作。
        if (trigger.source == "feishu" and trigger.actor_kind == ActorKind.person and
                trigger.chat_type == "p2p" and trigger.actor == config.owner_open_id):
            said = (trigger.text or "").strip().rstrip("。.!！，,")
            if OWNER_YES.fullmatch(said) or OWNER_NO.fullmatch(said):
                repo = tx.kv_get(f"repo-choice:{trigger.actor}") or {}
                todos = self._dm_todos(tx)
                selecting = repo and not repo.get("resolved_at") and parse_repo_choice(said, repo["candidates"])
                repairing = self.repairs and said in ("同意", "拒绝") and any(
                    x.get("dm") and x["state"] == "pending" for x in tx.kv_get("cli-repairs") or [])
                if todos and (selecting or repairing):
                    self._tell_owner(tx, todos[-1]["ticket_id"], trigger,
                                     "这条回复可能对应多项操作。请在后台「待处理」里选择具体事项。", now)
                    return "ambiguous", "本人回复对应多项操作", []
        # 0. 林晓私聊回复选仓库（编号 / 候选 / 不涉及代码 / 放弃）；不匹配就照常处理
        chosen = self._repo_choice(tx, trigger, config, now)
        if chosen is not None:
            return chosen
        decided = self.repairs.dm_reply(tx, trigger, config, now) if self.repairs else None
        if decided is not None:
            return decided
        answered = self._owner_ask_reply(tx, trigger, config, now)
        if answered is not None:
            return answered
        done = self._owner_todo_reply(tx, trigger, config, now)
        if done is not None:
            return done
        person_allowed = trigger.actor_kind == ActorKind.person and config.is_whitelisted(trigger.actor)

        # 1. 订阅扇出：任何消息都作为上下文送达活工单；白名单的人的消息由工单拥有
        delivered: list[str] = []
        expired_followup = False
        for thread in trigger.threads:
            for t in self.tickets.live_on_thread(tx, thread):
                if config.followup_window_s and not self.tickets.followup_allowed(tx, t, trigger, now, config.followup_window_s):
                    expired_followup = True
                    continue
                if t.id not in delivered:
                    self.tickets.deliver(tx, t.id, trigger, person_allowed, now)
                    delivered.append(t.id)

        if person_allowed:
            if delivered:
                return "delivered", "工单话题上的后续消息", delivered
            # 2. 恢复已结束（非人工停止）的工单
            for thread in trigger.threads:
                for t in self.tickets.ended_resumable_on_thread(tx, thread):
                    if config.followup_window_s and not self.tickets.followup_allowed(tx, t, trigger, now, config.followup_window_s):
                        expired_followup = True
                        continue
                    if (trigger.source == "feishu" and trigger.chat_type == "group"
                            and trigger.addressed != Addressed.mention_bot):
                        # 群里没 @ bot：可能只是引用 bot 的结果对同事说话，是不是追问交 router 判断
                        queue_on_thread(tx, trigger.threads[0], [trigger.id])
                        return "queued", "已结束工单话题上未 @ bot 的消息，研判是否接续", []
                    if is_paused(tx):
                        return self._defer(tx, t.id, trigger)
                    if self.tickets.resume_or_reject(tx, t.id, trigger, now):
                        return "resumed", "恢复已结束工单", [t.id]
                    break
            if expired_followup:
                queue_on_thread(tx, trigger.threads[0], [trigger.id])
                return "queued", "引用追问超出自动接续窗口，重新研判", []
            # 同群同发起人：先找候选，语义判断交给 router；只 @ 其他人的新消息保持普通群聊。
            if (trigger.chat_type == "group" and config.group(trigger.chat_id).receive == "all"
                    and not (trigger.addressed is None and trigger.meta.get("mentioned_ids"))):
                candidates = self.tickets.group_candidates(tx, trigger, now, config.group_window_s)
                if candidates:
                    trigger = replace(trigger, meta=trigger.meta | {"group_continuation": True})
                    tx.put("trigger", trigger.id, trigger.to_json(), at=trigger.at)
                    queue_on_thread(tx, trigger.threads[0], [trigger.id])
                    return "queued", "同群同发起人的近期任务候选，研判接续或新主题", []
            # 3. 私聊接续
            if trigger.chat_type == "p2p":
                t = self.tickets.dm_continuation(tx, trigger.chat_id, trigger.actor, now, config.dm_window_s)
                if t is not None and getattr(t, "state", "open") == "ended":
                    if is_paused(tx):
                        return self._defer(tx, t.id, trigger)
                    if self.tickets.resume_or_reject(tx, t.id, trigger, now):
                        self.tickets.subscribe(tx, t.id, trigger.threads[0])
                        return "resumed", "私聊接续并恢复工单", [t.id]
                elif t is not None:
                    self.tickets.subscribe(tx, t.id, trigger.threads[0])
                    self.tickets.deliver(tx, t.id, trigger, True, now)
                    return "delivered", "私聊接续", [t.id]

        # 4. 准入
        strength, reason = admit(trigger, config)
        if strength == Strength.explicit:
            queue_on_thread(tx, trigger.threads[0], [trigger.id])
            return "queued", reason, delivered
        if strength == Strength.filtered and not person_allowed:
            self._deny_notice(tx, trigger, config, now)
        return strength.value, reason, delivered

    @staticmethod
    def _defer(tx: Tx, ticket_id: str, trigger: Trigger) -> tuple[str, str, list[str]]:
        pause = tx.kv_get("paused")
        pause.setdefault("followups", []).append([ticket_id, trigger.id])
        tx.kv_set("paused", pause)
        return "deferred", "恢复处理时复核接续权限", [ticket_id]

    def _receipt(self, tx: Tx, trigger: Trigger, result: str, config, now: float) -> None:
        """白名单的人明确找 bot（@ 或私聊）、消息要先过 router 研判：先回一张「正在处理」卡片，
        不让对方干等研判那几秒。router 没接单时卡片会改成一句说明（Cards.dismiss）。"""
        cards = getattr(self.tickets, "cards", None)
        if (cards is None or result != "queued" or trigger.source != "feishu"
                or trigger.actor_kind != ActorKind.person or not config.is_whitelisted(trigger.actor)
                or trigger.addressed not in (Addressed.mention_bot, Addressed.direct)
                or now - trigger.at > RECEIPT_FRESH_S):
            return
        cards.receipt(tx, trigger, now)

    def _deny_notice(self, tx: Tx, trigger: Trigger, config, now: float) -> None:
        """群里没有权限的人 @ bot：@ 他说明情况，同时 @ 林晓去加白名单。"""
        if (trigger.source != "feishu" or trigger.chat_type != "group" or trigger.addressed != Addressed.mention_bot
                or trigger.actor_kind != ActorKind.person or not trigger.actor or not trigger.chat_id
                or config.group(trigger.chat_id).receive == "off" or now - trigger.at > DENY_NOTICE_FRESH_S):
            return
        recent = [r for r in tx.kv_get(f"deny-recent:{trigger.chat_id}") or [] if now - r["at"] < DENY_RECENT_KEEP_S]
        tx.kv_set(f"deny-recent:{trigger.chat_id}",  # 林晓说「给刚才的人加权限」时据此找人（pb grant）
                  (recent + [{"actor": trigger.actor, "trigger_id": trigger.id, "at": trigger.at}])[-20:])
        k = f"deny-notice:{trigger.chat_id}:{trigger.actor}"
        last = tx.kv_get(k)
        if last is not None and now - last < DENY_NOTICE_GAP_S:
            return
        tx.kv_set(k, now)
        names = tx.kv_get("feishu-user-names") or {}
        owner = next((p.name for p in config.whitelist if p.open_id == config.owner_open_id), "")
        actor = (names.get(trigger.actor) or "").split(" ")[0]
        text = (f'<at user_id="{trigger.actor}">{actor}</at> 你还没有开通我的使用权限，已请 '
                f'<at user_id="{config.owner_open_id}">{owner}</at> 帮你开通，开通后重新 @ 我即可。')
        self.tickets.outbox.queue(tx, key=key("notice", "deny", trigger.id), ticket_id=None, worker=None,
                                  channel=trigger.chat_id, purpose="notice", text=text, reply_to=None,
                                  now=now, limit=len(text))

    def _repo_choice(self, tx: Tx, trigger: Trigger, config, now: float) -> tuple[str, str, list[str]] | None:
        owner = config.owner_open_id
        if (trigger.source != "feishu" or trigger.actor_kind != ActorKind.person
                or trigger.chat_type != "p2p" or trigger.actor != owner):
            return None
        rk = f"repo-choice:{owner}"
        pending = tx.kv_get(rk)
        if not pending:
            return None
        tid = pending["ticket_id"]
        try:
            t = self.tickets.load(tx, tid)
            still_waiting = t.state == "open" and t.waiting == "choose_repo"
        except KeyError:
            tx.kv_set(rk, None)
            return None
        resolved_at = pending.get("resolved_at")
        if not still_waiting and (resolved_at is None or now - resolved_at > config.dm_window_s):
            tx.kv_set(rk, None)   # 已处理且过了窗口（或工单已不在等）：记录作废，照常处理
            return None
        choice = parse_repo_choice(trigger.text or "", pending["candidates"])
        if choice is None:
            return None
        if trigger.at < pending.get("at", t.created_at):
            return "filtered", "消息早于选仓库请求", []
        if not still_waiting:      # 后台刚处理过：窗口内回一句
            tx.kv_set(rk, None)
            self._tell_owner(tx, tid, trigger, "已在后台处理", now)
            return "repo-choice", "已在后台处理", [tid]
        try:
            self.tickets.resolve_repo(tx, tid, choice, now)
        except ValueError as e:
            self._tell_owner(tx, tid, trigger, f"没选成：{e}。可以在后台「待处理」里选。", now)
            return "repo-choice", f"没选成：{e}", [tid]
        tx.kv_set(rk, None)
        self._tell_owner(tx, tid, trigger, chosen_text(choice), now)
        return "repo-choice", "私聊选仓库", [tid]

    def _dm_todos(self, tx: Tx) -> list[dict]:
        """私聊只处理确实会发到本人私聊的待办，演练场的待办单独留在后台。"""
        if not hasattr(self.tickets, "open_owner_todos"):
            return []
        pending = []
        for todo in self.tickets.open_owner_todos(tx):
            ticket = tx.get("ticket", todo["ticket_id"])
            if ticket and not any(c.startswith("web:") for c in ticket.get("channels", [])):
                pending.append(todo)
        return pending

    def _owner_todo_reply(self, tx: Tx, trigger: Trigger, config, now: float) -> tuple[str, str, list[str]] | None:
        """林晓私聊回「1 / 2」、选项原文，或「确认 / 同意 / 放行」「不发 / 拒绝」这类话：对本人待办二选一。
        多项待办可带工单号（「1 T-0045」）。没有待办、或说的不是这类话时照常处理这条消息。"""
        if (trigger.source != "feishu" or trigger.actor_kind != ActorKind.person
                or trigger.chat_type != "p2p" or trigger.actor != config.owner_open_id):
            return None
        pending = self._dm_todos(tx)
        if not pending:
            return None
        text = (trigger.text or "").strip()
        m = re.search(r"(?:T-?|#)(\d{1,6})", text, re.I)
        label = f"T-{int(m.group(1)):04d}" if m else None
        said = re.sub(r"\s+", "", (text[:m.start()] + text[m.end():]) if m else text).strip("。.!！，,")
        target = next((x for x in reversed(pending) if label is None or x["short"] == label), None)
        if target is None:
            choice = 0 if OWNER_YES.fullmatch(said) else 1 if OWNER_NO.fullmatch(said) else None
            if choice is None:
                return None
            reply = f"没有找到 {label} 的待办。还没处理的：" + "、".join(sorted({x["short"] for x in pending}))
            hit = []
        else:
            options = self.tickets.todo_options(target)
            choice = (0 if said == options[0] or OWNER_YES.fullmatch(said)
                      else 1 if said == options[1] or OWNER_NO.fullmatch(said) else None)
            if choice is None:
                return None
            if trigger.at < target["at"]:
                return "filtered", "消息早于本人待办", []
            if sum(label is None or x["short"] == label for x in pending) != 1:
                self._tell_owner(tx, target["ticket_id"], trigger,
                                 "有多条待办，请带上工单号回复。同一工单有多条时，请在后台「待处理」里选择。", now)
                return "ambiguous", "本人回复没有唯一待办", []
            hit = self.tickets.finish_owner_todo(tx, now, "dm", todo_id=target["id"], choice=choice)
            rest = [x["short"] for x in pending if x["id"] != target["id"]]
            reply = f"{target['short']} 已按「{options[choice]}」处理。"
            if rest:
                reply += f"还有 {len(rest)} 条待处理：" + "、".join(rest)
        self.tickets.outbox.queue(tx, key=key("notice", "owner-todo", trigger.id), ticket_id=None, worker=None,
                                  channel=f"user:{trigger.actor}", purpose="notice", text=reply, reply_to=None,
                                  now=now, limit=max(len(reply), 100))
        return "owner-todo", "私聊处理本人待办", [x["ticket_id"] for x in hit]

    def _owner_ask_reply(self, tx: Tx, trigger: Trigger, config, now: float) -> tuple[str, str, list[str]] | None:
        """林晓私聊里答复群工单的提问或受阻（程序此前私聊问过她）：引用那条消息，或以工单号开头；
        只有一条在等、且还在私聊接续窗口内时，直接回也算。她的话送回工单，回「按推荐」即采纳推荐做法。"""
        if (trigger.source != "feishu" or trigger.actor_kind != ActorKind.person or trigger.chat_type != "p2p"
                or trigger.actor != config.owner_open_id or not hasattr(self.tickets, "owner_asks")):
            return None
        asks, text = self.tickets.owner_asks(tx), (trigger.text or "").strip()
        if not asks or not text:
            return None
        parent, m = trigger.meta.get("parent_id"), ASK_LABEL.match(text)
        if parent:
            quoted = tx.kv_get(f"owner-ask:{parent}")
            target = next((a for a in asks if a["ticket_id"] == quoted), None)
        elif m:
            target = next((a for a in asks if a["short"] == f"T-{int(m.group(1)):04d}"), None)
            text = text[m.end():].strip()
        else:
            if self._dm_todos(tx):  # 还有二选一的待办在等：这句短答复先归它
                return None
            fresh = [a for a in asks if now - a["at"] <= config.dm_window_s]
            if len(fresh) > 1:
                labels = "、".join(a["short"] for a in fresh)
                self._notice_owner(tx, trigger, f"有 {len(fresh)} 个工单在等你答复（{labels}），分不清这条是答哪个。"
                                                "请引用对应那条消息回复，或以工单号开头。", now)
                return "ambiguous", "本人回复没有唯一的待答工单", []
            target = fresh[0] if fresh else None
        if target is None or not text:
            return None  # 引用的是别的消息、工单号对不上、过了窗口：照常处理
        if trigger.at < target["at"]:
            return "filtered", "消息早于提问", []
        if TAKE_RECOMMEND.fullmatch(text.strip("。.!！，, ")) and target["recommend"]:
            text = f"按推荐办：{target['recommend']}"
        self.tickets.owner_reply(tx, target["ticket_id"], text, now)
        self._notice_owner(tx, trigger, f"{target['short']} 已收到你的答复，继续处理。", now)
        return "owner-answer", "私聊答复群工单", [target["ticket_id"]]

    def _notice_owner(self, tx: Tx, trigger: Trigger, text: str, now: float) -> None:
        self.tickets.outbox.queue(tx, key=key("notice", "owner-ask", trigger.id), ticket_id=None, worker=None,
                                  channel=f"user:{trigger.actor}", purpose="notice", text=text, reply_to=None,
                                  now=now, limit=max(len(text), 100))

    def _tell_owner(self, tx: Tx, ticket_id: str, trigger: Trigger, text: str, now: float) -> None:
        self.tickets.outbox.queue(tx, key=key("notice", "repo-choice", trigger.id), ticket_id=ticket_id, worker=None,
                                  channel=f"user:{trigger.actor}", purpose="notice", text=text, reply_to=None,
                                  now=now, limit=max(len(text), 100))

    def purge_text(self, now: float, keep_s: int = TEXT_KEEP_S) -> int:
        n = 0
        with self.store.tx() as tx:
            for row in tx.select("trigger", "at < ?", (now - keep_s,)):
                if row.get("text") is not None:
                    row["text"] = None
                    tx.put("trigger", row["id"], row, at=row["at"])
                    n += 1
        return n
