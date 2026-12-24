"""领域模型（spec §4）。全部 frozen dataclass，以 JSON 存库。"""
from __future__ import annotations

import dataclasses
import types
import typing
from enum import Enum, StrEnum
from typing import Any, Self


def _dump(v: Any) -> Any:
    if isinstance(v, Enum):
        return v.value
    if dataclasses.is_dataclass(v):
        return {f.name: _dump(getattr(v, f.name)) for f in dataclasses.fields(v)}
    if isinstance(v, (list, tuple)):
        return [_dump(x) for x in v]
    if isinstance(v, dict):
        return {k: _dump(x) for k, x in v.items()}
    return v


def _load(tp: Any, v: Any) -> Any:
    if v is None:
        return None
    origin = typing.get_origin(tp)
    if origin in (typing.Union, types.UnionType):
        args = [a for a in typing.get_args(tp) if a is not type(None)]
        return _load(args[0], v) if len(args) == 1 else v
    if origin is tuple:
        inner = typing.get_args(tp)[0]
        return tuple(_load(inner, x) for x in v)
    if origin is dict or tp is dict:
        return dict(v)
    if origin is typing.Literal:
        return v
    if isinstance(tp, type) and issubclass(tp, Enum):
        return tp(v)
    if isinstance(tp, type) and dataclasses.is_dataclass(tp):
        return tp.from_json(v)
    return v


class Json:
    def to_json(self) -> dict:
        return _dump(self)

    @classmethod
    def from_json(cls, d: dict) -> Self:
        hints = typing.get_type_hints(cls)
        names = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: _load(hints[k], v) for k, v in d.items() if k in names})


class Addressed(StrEnum):
    direct = "direct"
    mention_bot = "mention_bot"
    mention_owner = "mention_owner"
    bot_added = "bot_added"


class ActorKind(StrEnum):
    person = "person"
    bot = "bot"
    system = "system"


class Strength(StrEnum):
    explicit = "explicit"
    context = "context"
    filtered = "filtered"


class DecisionKind(StrEnum):
    accept = "accept"
    attach = "attach"
    stop = "stop"
    ignore = "ignore"
    unavailable = "unavailable"


class WorkerKind(StrEnum):
    coding = "coding"
    qa = "qa"
    summary = "summary"


class ReportState(StrEnum):
    progress = "progress"
    waiting = "waiting"
    ready = "ready"
    blocked = "blocked"
    failed = "failed"
    dropped = "dropped"


class Stage(StrEnum):
    delivery = "delivery"
    choose_repo = "choose_repo"    # 等林晓选仓库（worker 用 pb workspace --ask 问，或克隆失败）
    cloning = "cloning"            # 克隆中
    answer = "answer"
    review = "review"
    blocked = "blocked"
    failed = "failed"
    queued = "queued"
    idle = "idle"
    working = "working"


class TicketState(StrEnum):
    open = "open"
    ended = "ended"


class AssignmentState(StrEnum):
    pending = "pending"
    running = "running"
    ended = "ended"


@dataclasses.dataclass(frozen=True)
class Trigger(Json):
    id: str
    source: str
    source_ref: str
    threads: tuple[str, ...]
    actor: str
    actor_kind: ActorKind
    addressed: Addressed | None
    chat_id: str | None
    chat_type: str | None
    at: float
    text: str | None
    meta: dict


@dataclasses.dataclass(frozen=True)
class Mandate(Json):
    policy_version: int
    actor: str
    strength: Strength
    addressed: Addressed | None
    worker: WorkerKind
    directory: str | None
    trigger_id: str


@dataclasses.dataclass(frozen=True)
class Attention(Json):
    id: str
    question: str
    trigger_id: str | None
    candidates: tuple[str, ...] = ()   # 等选仓库时的候选仓库（namespace/path）
    recommend: str | None = None       # worker 推荐的做法：和问题一起给被问的人看


@dataclasses.dataclass(frozen=True)
class Report(Json):
    state: ReportState
    summary: str
    at: float
    question: str | None = None
    reply_to: str | None = None
    pr: str | None = None
    owner_todo: str | None = None     # 只有本人能做的事：程序会私聊本人并列进后台「工作台」
    owner_options: str | None = None  # 给本人的两个选项，"A|B"；她选的那个会送回工单
    recommend: str | None = None      # 提问或受阻时 worker 推荐的做法（带理由），不能只丢一个问句


@dataclasses.dataclass(frozen=True)
class Input(Json):
    id: str
    kind: str  # trigger | policy_changed | resume | note
    trigger_id: str | None
    text: str | None
    at: float
    delivered_at: float | None = None
    read: bool = False
    acked: bool = False
    handed_back: bool = False
    owned: bool = False


@dataclasses.dataclass(frozen=True)
class Assignment(Json):
    id: str
    state: AssignmentState
    started_at: float
    ended_at: float | None
    recovery: bool
    session: str = ""                 # tmux 会话名
    cli: str = ""                     # claude | codex
    cli_session: str | None = None    # claude session_id / codex thread-id，续跑用
    cli_turn_id: str | None = None    # 原生回调的回合标识，防止旧回合/子会话结束信号覆盖当前状态
    cli_alive: bool = True            # CLI 进程是否还在（空闲退出后为 False）
    token: str = ""                   # PB_TOKEN
    pool: str = "auto"                # auto | human
    workdir: str | None = None
    transcript: str | None = None     # claude 会话记录路径
    turn_started_at: float | None = None
    turn_ended_at: float | None = None
    reported_at: float | None = None  # 本回合内最近一次 pb report 的时间
    active_at: float | None = None    # 最近一次活动（CLI 工具回调、worker 的 pb 命令），判断疑似卡住

    @property
    def in_turn(self) -> bool:
        """CLI 活着且有一个已开始、未结束的回合（占槽位）。"""
        return (self.state == AssignmentState.running and self.cli_alive and self.turn_started_at is not None
                and (self.turn_ended_at is None or self.turn_ended_at < self.turn_started_at))


@dataclasses.dataclass(frozen=True)
class Ticket(Json):
    id: str
    seq: int
    title: str
    worker: WorkerKind
    cli: str
    directory: str | None
    worktree_name: str | None
    mandate: Mandate
    state: TicketState
    created_at: float
    ended_at: float | None
    end_reason: str | None
    stopped_by_person: bool
    subscriptions: tuple[str, ...]
    channels: tuple[str, ...]
    inputs: tuple[Input, ...]
    assignments: tuple[Assignment, ...]
    reports: tuple[Report, ...]
    attention: Attention | None
    prs: tuple[str, ...]
    hold: str | None
    category: str
    gitee_repo: str | None = None     # 编码工单对应的 Gitee 仓库（namespace/path）
    model: str = ""                # 接单时固定的启动设置，恢复工单时不套用新配置
    effort: str = ""
    waiting: str | None = None        # choose_repo | cloning：等待中，没有 Assignment，不占槽位
    handoff: str | None = None        # 定位阶段 worker 写给仓库阶段自己的交接说明（pb workspace --note）
    build: str = ""                # 开始执行时的程序版本（version.TEXT）；旧工单没有


    def owns(self, trigger_id: str) -> bool:
        """上下文只读；已交回的追问不再是本工单的答复目标。"""
        return trigger_id == self.mandate.trigger_id or any(
            i.kind == "trigger" and i.trigger_id == trigger_id and i.owned and not i.handed_back
            for i in self.inputs)


@dataclasses.dataclass(frozen=True)
class Decision(Json):
    id: str
    eval_id: str
    thread: str
    trigger_ids: tuple[str, ...]
    kind: DecisionKind
    reason: str
    at: float
    ticket_id: str | None
    category: str | None
    router_seconds: float | None
