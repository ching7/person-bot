"""回复卡片推送：按 `card` 副作用把卡片状态推到飞书 CardKit（流式卡片设计 §4.4、§4.5）。

网络调用不在事务里；回写只改同步字段（card_id / message_id / seq / streamed_rev），不覆盖推送期间的新状态。
连续失败 HEALTH_FAILURES 次：卡片没发出去或答案没推上去 → 退回纯文本；只是过程更新 → 丢弃。"""
from __future__ import annotations

import logging

from ..cards import Cards
from ..effects import HEALTH_FAILURES, Effect, Effects
from ..ids import key
from ..store import Store, is_paused
from .api import SEQ_CONFLICT, Sent
from .card import steps_text, render

log = logging.getLogger(__name__)
SEE_NEXT = "答案见下一条"


class _Fail(Exception):
    def __init__(self, sent: Sent):
        super().__init__(f"{sent.code} {sent.msg}")
        self.sent = sent


class CardSync:
    def __init__(self, store: Store, cards: Cards, effects: Effects, api):
        self.store, self.cards, self.effects, self.api = store, cards, effects, api

    def run_once(self, now: float) -> dict[str, int]:
        stats = {"pushed": 0, "failed": 0, "fallback": 0, "gone": 0}
        with self.store.tx() as tx:
            if is_paused(tx):
                return stats
        for e in self.effects.due("card", now, limit=4):
            with self.store.tx() as tx:
                row = self.cards.get(tx, e.key)
                if row is not None:
                    row = row | {"agent": (tx.get("ticket", row["ticket_id"]) or {}).get("cli")}
            if row is None or row["fallback"]:
                self.effects.done(e)
                continue
            try:
                self._push(row, now)
            except _Fail as f:
                stats[self._failed(e, row, f.sent, now)] += 1
                continue
            except Exception as ex:  # 意外异常也按失败计数，不让一张卡片无限重试、卡住后面的卡片
                log.exception("卡片 %s 推送异常", e.key)
                stats[self._failed(e, row, Sent(False, False, -1, repr(ex), None), now)] += 1
                continue
            self.effects.done(e)
            stats["pushed"] += 1
        return stats

    # ---- 推送 ----
    def _save(self, trigger_id: str, **fields) -> None:
        with self.store.tx() as tx:
            cur = self.cards.get(tx, trigger_id)
            if cur is not None:
                self.cards.put(tx, cur | fields)

    def _seq_call(self, row: dict, fn, *args) -> None:
        """带 sequence 的 CardKit 调用：每次调用后 seq+1 落库；sequence 冲突时跳 100 重试一次。"""
        for attempt in range(2):
            seq = row["seq"]
            row["seq"] = seq + 1
            s = fn(row["card_id"], *args, seq)
            self._save(row["trigger_id"], seq=row["seq"])
            if s.ok:
                return
            if s.code == SEQ_CONFLICT and attempt == 0:
                row["seq"] += 100
                self._save(row["trigger_id"], seq=row["seq"])
                continue
            raise _Fail(s)

    def _push(self, row: dict, now: float) -> None:
        # 只推已经生成的内容；完成时不切片回放，不在发送线程里 sleep。
        active = row["phase"] == "running" and bool(row.get("answer"))
        created = not row["card_id"]
        if created:
            card = render(row, now)
            card["config"]["streaming_mode"] = active
            s = self.api.card_create(card)
            if not s.ok:
                raise _Fail(s)
            row["card_id"] = s.message_id
            row["streaming"] = active
            self._save(row["trigger_id"], card_id=row["card_id"], streaming=active)
        if not row["message_id"]:
            ch = row["channel"]
            s = self.api.card_send(row["card_id"], reply_to=None,
                                   chat_id=None if ch.startswith("user:") else ch.split(":")[0],
                                   open_id=ch[len("user:"):] if ch.startswith("user:") else None,
                                   uuid=key("card", row["trigger_id"]))
            if not s.ok:
                raise _Fail(s)
            row["message_id"] = s.message_id
            with self.store.tx() as tx:
                cur = self.cards.get(tx, row["trigger_id"])
                if cur is not None:
                    self.cards.put(tx, cur | {"message_id": s.message_id})
                if s.message_id and ch.startswith("oc_"):
                    tx.kv_set(f"feishu-reply-thread:{s.message_id}", ch)
        if not created:
            if active:
                if not row.get("streaming"):
                    self._seq_call(row, self.api.card_streaming, True)
                    self._save(row["trigger_id"], streaming=True)
                self._seq_call(row, self.api.card_text, "steps", steps_text(row))
                self._seq_call(row, self.api.card_text, "answer", row["answer"])
            else:
                # 收尾、等待或失败都退出流式状态；最终答案一次写入。
                if row.get("streaming"):
                    self._seq_call(row, self.api.card_streaming, False)
                    self._save(row["trigger_id"], streaming=False)
                self._seq_call(row, self.api.card_update, render(row, now))
        self._save(row["trigger_id"], streamed_rev=row["rev"])

    # ---- 失败 ----
    def _failed(self, e: Effect, row: dict, sent: Sent, now: float) -> str:
        tid = row["trigger_id"]
        if sent.gone:  # 原消息撤回、bot 不在群：这条回复永远到不了，不改发别处
            self._save(tid, phase="closed")
            self.effects.done(e)
            return "gone"
        if e.attempts + 1 < HEALTH_FAILURES:
            self.effects.failed(e, f"{sent.code} {sent.msg}", now)
            return "failed"
        log.warning("卡片 %s 推送失败 %d 次：%s %s", tid, HEALTH_FAILURES, sent.code, sent.msg)
        with self.store.tx() as tx:
            cur = self.cards.get(tx, tid)
        sent_out, finished = bool(cur and cur["message_id"]), bool(cur and cur["phase"] in ("done", "failed"))
        if sent_out and cur["phase"] == "closed":  # 收尾不能丢，否则卡片一直挂蓝色：继续按上限退避重试
            self.effects.failed(e, f"{sent.code} {sent.msg}", now)
            return "failed"
        if sent_out and not finished:  # 只是过程更新：丢弃，等下一次状态变化
            self.effects.done(e)
            return "failed"
        with self.store.tx() as tx:
            self.cards.fall_back(tx, tid, now)
        self.effects.done(e)
        if sent_out:  # 尽力把卡片标成「答案见下一条」，失败不管
            note = {"answer": SEE_NEXT} if cur["phase"] == "done" else {"note": SEE_NEXT}
            try:
                self._seq_call(cur, self.api.card_update, render(cur | note, now))
            except _Fail:
                pass
        return "fallback"
