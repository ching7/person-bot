"""收消息来源：按固定间隔轮询的一类入口，serve 对列表里每个来源起一个定时线程。"""
from __future__ import annotations

from typing import Protocol


class Source(Protocol):
    name: str
    interval_s: float

    def run_once(self, now: float) -> object: ...
