"""回复卡片的状态（流式卡片设计 §4）：飞书工单的 ack / 思路与进展 / 答案落在一张卡片上，
推送由 feishu/cardsync.py 按 `card` 副作用完成。所有方法在调用方事务里执行。"""
from __future__ import annotations

from .effects import Effects
from .feishu.card import AGENT_LABELS, CLOSE_TEXT, CLOSED_DEFAULT, DISMISS_TEXT, VOTES
from .ids import key
from .model import Trigger
from .outbox import LIMITS, Outbox
from .store import Store, Tx

CARD_WORKERS = ("coding", "qa", "summary")
STEP_LIMIT = 120
ANSWER_LIMIT = 6000  # Markdown 卡片正文；独立于纯文本渠道的短回复限制
OPEN = ("running", "waiting")


class Cards:
    def __init__(self, store: Store, effects: Effects, outbox: Outbox):
        self.store, self.effects, self.outbox = store, effects, outbox

    @staticmethod
    def uses_card(worker: str | None, trigger: Trigger) -> bool:
        return worker in CARD_WORKERS and trigger.source in ("feishu", "web")

    # ---- 存取 ----
    @staticmethod
    def get(tx: Tx, trigger_id: str) -> dict | None:
        return tx.get("card", trigger_id)

    @staticmethod
    def put(tx: Tx, row: dict) -> None:
        """只存，不增 rev、不入队（CardSync 回写 card_id / seq 等用）。"""
        tx.put("card", row["trigger_id"], row, ticket=row["ticket_id"], state=row["phase"])

    def _changed(self, tx: Tx, row: dict, now: float) -> None:
        row["updated_at"] = now  # 真实内容变化才更新，供群聊续接判断最近有效交互。
        row["rev"] += 1
        self.put(tx, row)
        if not row["fallback"] and not row["channel"].startswith("web:"):
            self.effects.enqueue(tx, "card", row["trigger_id"], {"trigger_id": row["trigger_id"]}, now)

    def _of_ticket(self, tx: Tx, ticket_id: str) -> list[dict]:
        return sorted(tx.select("card", "ticket=?", (ticket_id,)), key=lambda r: r["started_at"])

    def _latest_open(self, tx: Tx, ticket_id: str) -> dict | None:
        """没指明消息的进度和结果写在哪张卡片：worker 已经在上面写过东西（确认、步骤或正文）的最近一张；
        刚到还没接手的消息不抢。"""
        rows = [r for r in self._of_ticket(tx, ticket_id) if r["phase"] in OPEN]
        return ([r for r in rows if r["ack"] or r["steps"] or r.get("answer")] or rows or [None])[-1]

    # ---- 状态变化 ----
    def open(self, tx: Tx, *, trigger: Trigger, ticket_id: str, worker: str, ack: str, now: float) -> bool:
        """一个 trigger 一张卡片。已有卡片时：空 ack 补上第一句（不覆盖已有的）；
        换了工单（交回后被重新接单）则改归新工单、重新开始。"""
        ack = ack or ""
        if len(ack) > LIMITS.get(worker, LIMITS[None]):  # 与纯文本 ack 同一上限
            raise ValueError("tooLong")
        row = self.get(tx, trigger.id)
        if row is not None and row["ticket_id"] != ticket_id:
            # 回执卡片（receipt，还没有工单）被接单：原地变成工单卡片，用时仍从收到消息算起
            started = row["started_at"] if row["ticket_id"] is None and row["phase"] in OPEN else now
            row.update(ticket_id=ticket_id, worker=worker, ack=ack, steps=[], phase="running", answer=None,
                       note=None, started_at=started, ended_at=None, streamed_rev=None, keys=[])
            self._changed(tx, row, now)
            return True
        if row is not None:
            if row["phase"] == "closed":  # 工单结束时随手收掉的卡片，消息又回到本工单：接着用
                row.update(phase="running", note=None, ended_at=None, ack=row["ack"] or ack)
            elif row["ack"] or not ack:
                return False
            else:
                row["ack"] = ack
            self._changed(tx, row, now)
            return True
        self._changed(tx, self._new(trigger, ticket_id, worker, ack, now), now)
        return True

    @staticmethod
    def _new(trigger: Trigger, ticket_id: str | None, worker: str | None, ack: str, now: float) -> dict:
        return {"trigger_id": trigger.id, "ticket_id": ticket_id, "worker": worker, "channel": trigger.threads[0],
                "reply_to": trigger.source_ref, "ack": ack, "steps": [], "phase": "running", "answer": None,
                "note": None, "started_at": now, "ended_at": None, "rev": 0, "card_id": None, "message_id": None,
                "seq": 1, "streamed_rev": None, "fallback": False, "keys": []}

    def receipt(self, tx: Tx, trigger: Trigger, now: float) -> bool:
        """收到就先回一张「正在处理」卡片，不等 router 研判（此时还没有工单）。
        之后接单 / 送入工单由 open 原地接管；没接单由 dismiss 收尾成一句说明。"""
        if self.get(tx, trigger.id) is not None:
            return False
        self._changed(tx, self._new(trigger, None, None, "", now), now)
        return True

    def dismiss(self, tx: Tx, trigger_id: str, reason: str, now: float) -> bool:
        """回执卡片没等到接单（忽略、研判失败、这条消息是叫停）：收尾成灰色的友好提示。已归工单的卡片不动。"""
        row = self.get(tx, trigger_id)
        if row is None or row["ticket_id"] is not None or row["phase"] not in OPEN:
            return False
        title, body = DISMISS_TEXT[reason]
        row.update(phase="closed", note=title, answer=body, ended_at=now)
        self._changed(tx, row, now)
        return True

    def step(self, tx: Tx, ticket_id: str, text: str, now: float, trigger_id: str | None = None) -> bool:
        if len(text) > STEP_LIMIT:
            raise ValueError("tooLong")
        row = self.get(tx, trigger_id) if trigger_id else self._latest_open(tx, ticket_id)
        if row is None or row["ticket_id"] != ticket_id or row["phase"] not in OPEN:
            return False
        if row["phase"] == "waiting":  # 有人回答后 worker 继续干活
            row.update(phase="running", note=None)
        if row["steps"] and row["steps"][-1] == text:
            return False
        row["steps"] = row["steps"] + [text]
        self._changed(tx, row, now)
        return True

    def answer(self, tx: Tx, ticket_id: str, text: str, now: float, trigger_id: str | None = None) -> bool:
        """接收生成中的累计正文；重试与迟到的旧前缀不重复推送，也不能覆盖新内容。"""
        row = self.get(tx, trigger_id) if trigger_id else self._latest_open(tx, ticket_id)
        if row is None or row["ticket_id"] != ticket_id or row["phase"] not in OPEN or row["fallback"]:
            return False
        if not isinstance(text, str) or not text.strip():
            raise ValueError("emptyAnswer")
        if len(text) > ANSWER_LIMIT:
            raise ValueError("tooLong")
        previous = row.get("answer") or ""
        if previous.startswith(text):
            return False
        if not text.startswith(previous):
            raise ValueError("answerConflict")
        row.update(answer=text, phase="running", note=None)
        self._changed(tx, row, now)
        return True

    def waiting(self, tx: Tx, ticket_id: str, question: str, now: float) -> None:
        row = self._latest_open(tx, ticket_id)
        if row is not None:
            row.update(phase="waiting", note=question)
            self._changed(tx, row, now)

    def finish(self, tx: Tx, ticket_id: str, *, ok: bool, text: str, now: float, trigger: Trigger | None = None,
               worker: str, key: str | None = None) -> bool:
        """推答案（ok）或失败说明到卡片。返回 False：该工单没有任何卡片（调用方照旧发纯文本），
        或 key 已经处理过（同一条回复的重试，与 outbox 按 key 去重一致）。"""
        if len(text) > ANSWER_LIMIT:
            raise ValueError("tooLong")
        ticket = tx.get("ticket", ticket_id) or {}
        if trigger is not None:
            if self.get(tx, trigger.id) is None:
                self.open(tx, trigger=trigger, ticket_id=ticket_id, worker=worker, ack="", now=now)
            row = self.get(tx, trigger.id)
        else:  # result：原请求的卡片还开着就落在它上面，否则最近一张开着的，都结束了就恢复原请求那张
            mandate = self.get(tx, (ticket.get("mandate") or {}).get("trigger_id") or "")
            if mandate is not None and mandate["ticket_id"] != ticket_id:
                mandate = None
            row = mandate if mandate is not None and mandate["phase"] in OPEN else \
                self._latest_open(tx, ticket_id) or mandate
            if row is None:
                return False
        if key is not None and key in row.get("keys", []):
            return False
        row.update(phase="done" if ok else "failed", answer=text if ok else row["answer"],
                   note=None if ok else text, ended_at=now, streamed_rev=None, votes={},  # 新结果，旧票不沿用
                   keys=row.get("keys", []) + ([key] if key else []))
        if row["fallback"]:
            row["rev"] += 1  # 没给 key 时纯文本的去重键带 rev：同一卡片的第二次结果不能被当成重复
            self.put(tx, row)
            self._text(tx, row, "answer", text, now, key)
        else:
            self._changed(tx, row, now)
        if ticket.get("state") == "ended":  # 工单已结束：其他还开着的卡片不会再有结果，收尾
            for other in self._of_ticket(tx, ticket_id):
                if other["trigger_id"] != row["trigger_id"] and other["phase"] in OPEN:
                    other.update(phase="closed", note=CLOSED_DEFAULT, ended_at=now)
                    self._changed(tx, other, now)
        return True

    # ---- 点赞、点踩 ----
    def vote(self, tx: Tx, trigger_id: str, open_id: str, vote: str, now: float,
             message_id: str | None = None) -> bool:
        """一张卡片只收一票，先点的算；记上后刷新卡片，把按钮换成「第几个赞（或踩）」。返回这一票记没记上：
        已经有人评价过、不是已完成的卡片，都不记。message_id 是被点的那条消息：卡片被转发到别处后，转发件上的点击不算。"""
        row = self.get(tx, trigger_id)
        if row is None or row["phase"] != "done" or vote not in VOTES or not open_id or row.get("votes"):
            return False
        if message_id and row["message_id"] and message_id != row["message_id"]:
            return False
        # 第几个：所有卡片上现有的同类票数加一。点的时候定下来，之后重新渲染不变
        row["vote_no"] = sum(vote in (r.get("votes") or {}).values() for r in tx.select("card")) + 1
        row["votes"] = {open_id: vote}
        row["rev"] += 1  # 投票不算对话里的新内容，不动 updated_at
        self.put(tx, row)
        if not row["fallback"] and not row["channel"].startswith("web:"):
            self.effects.enqueue(tx, "card", row["trigger_id"], {"trigger_id": row["trigger_id"]}, now)
        return True

    def close(self, tx: Tx, *, reason: str, now: float, ticket_id: str | None = None,
              trigger_id: str | None = None) -> None:
        """收尾成灰色。给了 trigger_id 时只关那一张（若同时给了 ticket_id，须属于该工单）。"""
        if trigger_id is not None:
            rows = [r for r in [self.get(tx, trigger_id)] if r and ticket_id in (None, r["ticket_id"])]
        else:
            rows = self._of_ticket(tx, ticket_id or "")
        for row in rows:
            if row["phase"] in OPEN:
                row.update(phase="closed", note=CLOSE_TEXT.get(reason, CLOSED_DEFAULT), ended_at=now)
                self._changed(tx, row, now)

    # ---- 退回纯文本 ----
    def _text(self, tx: Tx, row: dict, purpose: str, text: str, now: float, k: str | None = None) -> None:
        if k is None:
            k = key("ack", row["trigger_id"]) if purpose == "ack" else \
                key("card-text", row["trigger_id"], str(row["rev"]))
        if purpose == "answer":
            agent = AGENT_LABELS.get((tx.get("ticket", row["ticket_id"]) or {}).get("cli"))
            if agent:
                text += f"\n\n🤖 输出 Agent：{agent}"
        self.outbox.queue(tx, key=k, ticket_id=row["ticket_id"], worker=row["worker"], channel=row["channel"],
                          purpose=purpose, text=text, reply_to=row["reply_to"], now=now,
                          limit=ANSWER_LIMIT + 80 if purpose == "answer" else None)

    def fall_back(self, tx: Tx, trigger_id: str, now: float) -> None:
        """卡片发不出去或答案推不上去：之后该卡片的内容一律走纯文本。"""
        row = self.get(tx, trigger_id)
        if row is None:
            return
        if row["ack"] and not row["message_id"]:
            self._text(tx, row, "ack", row["ack"], now)
        if row["phase"] in ("done", "failed"):
            last = (row.get("keys") or [None])[-1]
            self._text(tx, row, "answer", row["answer"] if row["phase"] == "done" else row["note"], now, last)
        row["fallback"] = True
        self.put(tx, row)
