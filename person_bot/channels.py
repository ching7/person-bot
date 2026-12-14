"""出站分发：Outbox 里待发的行按 channel 前缀交给对应平台发送，结果统一回写（spec §8）。"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal, Protocol

from .outbox import Outbox

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Outcome:
    state: Literal["sent", "gone", "failed"]
    detail: str = ""


class Channel(Protocol):
    def owns(self, channel: str) -> bool: ...

    def send(self, row: dict) -> Outcome:
        """平台异常在内部转成 Outcome；未知异常允许抛出，由分发器记为失败。"""


class OutboxDispatcher:
    def __init__(self, outbox: Outbox, channels: list[Channel]):
        self.outbox, self.channels = outbox, channels

    def run_once(self, now: float) -> dict[str, int]:
        stats = {"sent": 0, "gone": 0, "failed": 0}
        for row in self.outbox.sendable(now):  # 暂停时 sendable 返回空
            ch = next((c for c in self.channels if c.owns(row["channel"])), None)
            if ch is None:
                continue
            key = row["key"]
            try:
                out = ch.send(row)
            except Exception as e:
                log.warning("发送 %s 异常：%s", key, e)
                out = Outcome("failed", f"-1 {e}")
            if out.state == "sent":
                self.outbox.sent(key, now)
            elif out.state == "gone":
                self.outbox.gone(key, out.detail, now)
            else:
                self.outbox.failed(key, out.detail, now)
            stats[out.state] += 1
        return stats
