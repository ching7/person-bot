"""worker 类型表：三种工单类型的差异集中在这一张数据表里。"""
from __future__ import annotations

from dataclasses import dataclass

from .model import WorkerKind


@dataclass(frozen=True)
class WorkerProfile:
    kind: WorkerKind
    label: str
    prompt: str
    reply_limit: int    # router 写的纯文本回复（PR 评论、没有卡片时）字数上限
    result_limit: int   # worker 最终结果在群里的字数上限（结论、依据、下一步、注意），超了退回重写
    writes: bool


PROFILES: dict[WorkerKind, WorkerProfile] = {p.kind: p for p in (
    WorkerProfile(WorkerKind.coding, "编码", "worker-coding.md", 100, 800, writes=True),
    WorkerProfile(WorkerKind.qa, "问答", "worker-qa.md", 500, 800, writes=False),
    WorkerProfile(WorkerKind.summary, "群总结", "worker-summary.md", 1000, 1500, writes=False),
)}


def profile(kind: WorkerKind | str | None) -> WorkerProfile | None:
    try:
        return PROFILES[WorkerKind(kind)] if kind is not None else None
    except ValueError:
        return None
