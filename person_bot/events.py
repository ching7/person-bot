"""业务事件日志：一行一个事件写到 state/events/events-YYYYMM.jsonl，不含消息正文，供定期复盘。

与 person-bot.log（运行日志）分开：这里只记「发生了什么业务动作」，用工单号就能串起一张工单的全过程。
事件在业务事务里就写出；事务随后回滚时这条记录仍在，复盘时按 ticket_end 等后续事件判断即可。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

# 事件名 → 含义。新增事件时在这里登记，review 按这张表解释。
EVENTS = {
    "route": "router 做出决定",
    "ticket_open": "开单",
    "ticket_end": "工单结束",
    "turn": "worker 一轮结束",
    "report": "worker 汇报",
    "gap": "worker 说自己做不到某件事",
    "owner_todo": "需本人处理的事：创建、送达、完成",
    "file": "文件交付",
    "effect": "worker 在工单之外留下痕迹",
    "owner_step_in": "本人在工单话题里发话",
    "followup": "请求人在结果后再次发话",
    "notify_fail": "通知或回复没送达",
    "review_item": "本人对复盘里一条建议的处理结论",
    "feedback": "有人在结果卡片上点赞或点踩",
}


class Events:
    def __init__(self, state: Path | None):
        self.dir = Path(state) / "events" if state else None
        self._lock = threading.Lock()

    def log(self, event: str, at: float | None = None, *, ticket: str | None = None, chat: str | None = None,
            actor: str | None = None, **data) -> None:
        """写一条事件。写日志失败不影响业务。data 里不要放消息正文。"""
        if self.dir is None:
            return
        at = time.time() if at is None else at
        row = {"at": round(at, 3), "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at)), "event": event,
               "ticket": ticket, "chat": chat, "actor": actor,
               "data": {k: v for k, v in data.items() if v is not None}}
        try:
            with self._lock:
                self.dir.mkdir(parents=True, exist_ok=True)
                path = self.dir / f"events-{time.strftime('%Y%m', time.localtime(at))}.jsonl"
                with open(path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            log.exception("事件日志写入失败 %s", event)

    def read(self, since: float, until: float | None = None) -> list[dict]:
        """读 [since, until) 内的事件，按时间排序。"""
        if self.dir is None or not self.dir.exists():
            return []
        rows = []
        for path in sorted(self.dir.glob("events-*.jsonl")):
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if row.get("at", 0) >= since and (until is None or row["at"] < until):
                    rows.append(row)
        return sorted(rows, key=lambda r: r["at"])
