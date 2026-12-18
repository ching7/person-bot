"""router 常驻会话（spec §6.2）：tmux 会话 `pb-router-<CLI>`，复用 worker 的启动、粘贴、送达确认手段。

每轮：会话不在或窗格已死 → 续跑（首次新开），未决批次重新排入 relay；新批次 → 候选卡片入 relay；
推进 relay（保序粘贴、确认）；relay 卡住 → 重启 router 并记一条问题。人 attach 时不粘贴。
"""
from __future__ import annotations

import logging
import secrets
import time
from pathlib import Path
from typing import Callable

from ..config import Config, ConfigStore
from ..agents import UnknownCli, adapter_for
from ..agents.claude import last_auth_failure
from ..agents.session import TmuxAgent
from ..executor.launch import private_dir, team_section, write_pb_wrapper
from ..executor.tmux import Tmux
from ..model import Ticket, Trigger
from ..store import Store, is_paused
from ..tickets import needs_router
from .cards import candidate_card, report_card
from .relay import Relay

log = logging.getLogger(__name__)

LEGACY_SESSION = "pb-router"
RESTART_MIN_S, RESTART_MAX_S = 10, 300   # 连续重启的退避：10 秒起翻倍，最多 5 分钟
TRUST_WATCH_S = 60
CLAUDE_AUTH_FAILURE = "Router 的 Claude 登录已失效，请重新登录或切换 CLI"


def router_prompt(config: Config, prompts_dir: Path, pb: Path | str) -> str:
    """router 的完整提示词：内置 router.md + pb 位置 + 团队段（沟通、范围）+ 研判补充规则。后台预览也用它。"""
    parts = [(prompts_dir / "router.md").read_text(),
             f"## pb 命令的位置\n\n下文所有 `pb` 都指 `{pb}`，请用这个完整路径调用。",
             team_section(config, "router", prompts_dir)]
    if config.router_rules.strip():
        parts.append(f"## 补充规则（后台配置，v{config.version}）\n\n{config.router_rules.strip()}")
    return "\n\n".join(p for p in parts if p)


RESEND_WINDOW_S = 86400   # 只补送 24 小时内的报告：更早的早已过时，不再打扰人


class RouterSession:
    def __init__(self, store: Store, configs: ConfigStore, tmux: Tmux, relay: Relay, evals, tickets, *, state: Path,
                 port: int, pb: Path, prompts: Path, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 codex_sessions: Path = Path("~/.codex/sessions").expanduser()):
        self.store, self.configs, self.tmux, self.relay, self.evals, self.tickets = store, configs, tmux, relay, evals, tickets
        self.state, self.port, self.pb, self.prompts = Path(state), port, Path(pb), Path(prompts)
        self.clock, self.sleep, self.codex_sessions = clock, sleep, Path(codex_sessions)
        self.agent = TmuxAgent(tmux, sleep)

    def _adapter(self, cli: str):
        return adapter_for(cli, codex_sessions=self.codex_sessions)

    # ---- 状态 ----
    def info(self) -> dict:
        with self.store.tx() as tx:
            return tx.kv_get("router") or {}

    def session_name(self) -> str:
        info = self.info()
        name = f"pb-router-{info.get('cli', 'claude')}"
        if info.get("session"):
            return info["session"]
        return LEGACY_SESSION if info and self.tmux.has(LEGACY_SESSION) else name

    def _migrate_name(self) -> str:
        info = self.info()
        old = self.session_name()
        name = f"pb-router-{info.get('cli', 'claude')}"
        if old != name and self.tmux.has(old):
            if self.tmux.has(name):
                return old  # 不覆盖已有会话
            self.tmux.rename(old, name)
        if info and self.tmux.has(name):
            if info.get("session") != name:
                self._save_info(session=name)
            return name
        return old

    def _save_info(self, **fields) -> None:
        with self.store.tx() as tx:
            i = tx.kv_get("router") or {}
            i.update(fields)
            tx.kv_set("router", i)

    def is_router_token(self, token: str) -> bool:
        return bool(token) and token == self.info().get("token")

    def on_hook(self, source: str, payload: dict) -> None:
        """登记三种 CLI 的回合结束与会话标识；DSH 从独立记录目录取得会话 ID。"""
        if source in ("claude-prompt", "claude-stop", "claude-failure"):
            with self.store.tx() as tx:
                i = tx.kv_get("router") or {}
                if i.get("cli", "claude") != "claude" or payload.get("agent_id"):
                    return
                if payload.get("session_id") and payload["session_id"] != i.get("session_id"):
                    return
                if source == "claude-prompt":
                    i.update(busy=True, busy_since=self.clock())
                elif source == "claude-failure":
                    if not payload.get("session_id") or not i.get("busy"):
                        return
                    reason = CLAUDE_AUTH_FAILURE if payload.get("error") == "authentication_failed" else "Router 的 Claude 回合失败，请检查 CLI"
                    i.update(busy=False, failure=reason)
                else:
                    i.update(busy=False, failure=None)
                if payload.get("transcript_path"):
                    i["transcript"] = payload["transcript_path"]
                tx.kv_set("router", i | {"callback_seen": True})
            return
        if source in ("codex-notify", "dst-bell"):
            self._save_info(busy=False, callback_seen=True)
        if source == "dst-bell":
            info = self.info()
            sid = self._adapter(info.get("cli", "claude")).resume_id(info.get("session_id"), self.state / "run" / "router")
            if sid:
                self._save_info(session_id=sid)
        if payload.get("transcript_path"):
            self._save_info(transcript=payload["transcript_path"])
        if source == "codex-notify" and payload.get("thread-id"):
            self._save_info(session_id=payload["thread-id"])

    def _recover_claude_failure(self, i: dict, session: str, now: float) -> dict:
        """旧版 Claude 或失败回调丢失时，按本轮实际结果补记，不能按空闲时长猜测。"""
        since = i.get("busy_since", i.get("started_at", 0))
        if not last_auth_failure(i.get("transcript"), i.get("session_id"), since, now):
            return i
        if self.tmux.attached(session):
            return i
        with self.store.tx() as tx:
            current = tx.kv_get("router") or {}
            # 读文件期间新来了 prompt/stop，或还有卡片未确认，保留最新状态。
            if current != i or tx.kv_get("relay-queue"):
                return current
            current.update(busy=False, failure=CLAUDE_AUTH_FAILURE, callback_seen=True)
            tx.kv_set("router", current)
        log.warning("Claude 认证失败且未收到结束回调，已按本轮记录解除 router 忙碌状态")
        return current

    def _router_cli(self, config) -> tuple[str, str | None]:
        """实际用来跑 router 的 CLI：配置的 CLI 不能受限运行（如旧库里直接写入）→ 改用 claude，并给出原因。"""
        try:
            adapter = self._adapter(config.router_cli)
        except UnknownCli as e:
            return "claude", f"{config.router_cli} 不能当 router，已改用 claude（{e}）"
        if adapter.restricted_ok:
            return config.router_cli, None
        return "claude", f"{config.router_cli} 不能当 router，已改用 claude（{adapter.restricted_why}）"

    # ---- 主循环 ----
    def run_once(self, now: float) -> str:
        self._now = now
        session = self._migrate_name()
        i = self.info()
        if not i or not self.tmux.has(session) or not self.tmux.pane_alive(session):
            if self.tmux.has(session) and self.tmux.attached(session):
                return "attached"  # 人在看已退出的 router，先不重启
            if i and now < i.get("next_start_at", 0):
                return "backoff"
            # 上次是续跑、却一次回调都没有就死了：续跑失败，改开新会话（spec §6.2）
            resume_failed = i.get("resumed") and not i.get("callback_seen", bool(i.get("transcript")))
            sid = self._adapter(i.get("cli", "claude")).resume_id(i.get("session_id"), self.state / "run" / "router")
            if sid and not i.get("session_id"):
                self._save_info(session_id=sid)
            self.start(now, resume=bool(sid) and not resume_failed)
            return "started"
        if i.get("busy") and i.get("cli", "claude") == "claude":
            i = self._recover_claude_failure(i, session, now)
        config = self.configs.current()
        pending = (i.get("cli", "claude"), i.get("model", ""), i.get("effort", "")) != (
            self._router_cli(config)[0], config.router_model, config.router_effort)
        # 等当前回合与研判结束；有人接管时不切换。更换参数新开会话，不挪用旧模型的会话设置。
        if pending and not i.get("busy", True) and not self.evals.outstanding() and not self.tmux.attached(session):
            self.start(now, resume=False)
            return "started"
        with self.store.tx() as tx:
            if is_paused(tx):  # 暂停处理：不出卡片、不粘贴、不判超时（恢复时批次顺延）
                return "paused"
        self.evals.expire(now)  # 超时的批次回到队列，下面会重新出卡片
        if (now - i.get("started_at", 0) <= TRUST_WATCH_S and not i.get("transcript")
                and self._adapter(i.get("cli", "claude")).trust_prompt):
            self.agent.answer_trust(session)
        # Store.tx 嵌套复用同一事务，生成卡片失败时，输入仍留在 pending。
        with self.store.tx() as tx:
            if is_paused(tx):
                return "paused"
            for b in ([] if pending else self.evals.start_ready(now)):
                self._enqueue_card(b, b.eval_id, now)
        if self.tmux.attached(session):
            return "attached"
        def paste(text):
            self._save_info(busy=True, busy_since=now)
            self.tmux.paste(session, text)
        r = self.relay.step(now, paste=paste, seen=self._seen,
                            on_seen=self._on_seen)
        if r == "stuck":
            head = self.relay.pending()[0]
            # 候选在 router 重启时换新 msg id 重排，按研判批次认同一条；其他消息按 msg id
            ident = head["ref"].get("eval_id") or head["msg_id"]
            twice = i.get("stuck_head") == ident
            reason = f"消息 {head['msg_id']} 重启后仍未确认，已丢弃" if twice else "relay 卡住，已重启"
            log.error("router 没有确认收到 %s：%s", head["msg_id"], reason)
            self._add_problem(now, reason)
            if twice:
                with self.store.tx():
                    self.relay.remove(head["msg_id"], now)
                    self._save_info(stuck_head=None)
                    self._dropped(head, now)
            else:
                self._save_info(stuck_head=ident)
                self.tmux.kill(session)
        return r

    def _dropped(self, head: dict, now: float) -> None:
        """router 两次都没收到、已出队的消息：候选记研判失败（没送达就不会超时，话题会一直卡在研判中），
        工单报告留给后台首页重发（否则结果永远不会告诉对方）。后续消息已直达 worker、规则变更随重启生效，只记问题。"""
        if head["kind"] == "candidate":
            self.evals.relay_dropped(head["ref"]["eval_id"], now)
        elif head["kind"] == "report":
            with self.store.tx() as tx:
                kept = [x for x in (tx.kv_get("relay-dropped") or []) if x["msg_id"] != head["msg_id"]]
                entry = {k: head[k] for k in ("msg_id", "kind", "ref", "text")} | {"at": now}
                tx.kv_set("relay-dropped", (kept + [entry])[-20:])

    def _add_problem(self, now: float, reason: str) -> None:
        with self.store.tx() as tx:
            problems = tx.kv_get("router-problem") or []
            tx.kv_set("router-problem", (problems + [{"at": now, "reason": reason}])[-20:])

    def _enqueue_card(self, batch, msg_id: str, now: float) -> None:
        config = self.configs.current()
        with self.store.tx() as tx:
            triggers = [Trigger.from_json(tx.get("trigger", t)) for t in batch.trigger_ids if tx.get("trigger", t)]
            row = tx.get("thread", batch.thread) or {}
            tickets = [Ticket.from_json(tx.get("ticket", i)) for i in row.get("subscriptions", []) if tx.get("ticket", i)]
            recent = {t.id: self.tickets.group_candidates(tx, t, now, config.group_window_s) for t in triggers}
            card = candidate_card(batch, triggers, tickets, config, recent=recent,
                                  chat_names=tx.kv_get("feishu-chat-names") or {})
            card = card.replace(f"[msg:{batch.eval_id}]", f"[msg:{msg_id}]", 1)
            self.relay.enqueue(tx, msg_id, card, "candidate", {"eval_id": batch.eval_id}, now)

    def _on_seen(self, item: dict) -> None:
        if item["kind"] == "candidate":
            self.evals.mark_delivered(item["ref"]["eval_id"], self._now)

    def _seen(self, ids: list[str]) -> set:
        i = self.info()
        return self._adapter(i.get("cli", "claude")).received(
            ids, "msg", screen=lambda: self.tmux.capture(self.session_name(), 400), transcript=i.get("transcript"),
            started_at=i.get("started_at", 0), session_id=i.get("session_id"))

    # ---- 启动 ----
    def start(self, now: float, resume: bool) -> None:
        try:
            self._start(now, resume)
        except Exception as e:  # 起不来（如 tmux 拒绝过长的命令行、CLI 配置读不懂）：记一条问题并退避，不静默每轮重试
            log.exception("router 启动失败")
            delay = min(RESTART_MAX_S, self.info().get("restart_delay", RESTART_MIN_S // 2) * 2)
            self._save_info(restart_delay=delay, next_start_at=now + delay)
            self._add_problem(now, f"router 启动失败：{e}")

    def _start(self, now: float, resume: bool) -> None:
        config = self.configs.current()
        cli, problem = self._router_cli(config)
        if problem:
            log.error("%s", problem)
            self._add_problem(now, problem)
        run_dir = private_dir(self.state / "run" / "router")
        token = secrets.token_hex(32)
        pb = write_pb_wrapper(run_dir / "pb", real=self.pb, port=self.port, token=token)
        prompt_file = run_dir / "prompt.md"
        prompt_file.write_text(router_prompt(config, self.prompts, pb))
        adapter = self._adapter(cli)
        settings_file = adapter.write_config(run_dir, pb, guard=True)
        prev = self.info()
        previous_session = self.session_name()
        session = f"pb-router-{cli}"
        resume = (resume and prev.get("cli", "claude") == cli
                  and (prev.get("model", ""), prev.get("effort", "")) == (config.router_model, config.router_effort))
        session_id = adapter.resume_id(prev.get("session_id"), run_dir) if resume else adapter.new_session_id()
        resume = bool(resume and session_id and adapter.can_resume(session_id))
        if not resume and session_id is None:
            session_id = adapter.new_session_id()
        boot = f"[msg:boot] 你是 person-bot 的 router。规则在 {prompt_file}，先完整读一遍；然后等待送来的卡片，手上没事就结束这一轮。"
        argv = adapter.argv(session_id=session_id, prompt_file=prompt_file, settings_file=settings_file,
                            add_dirs=[], first_message=boot, pb=pb, resume=resume, workdir=run_dir,
                            model=config.router_model, effort=config.router_effort, restricted=True)
        env = {"PB_ROLE": "router", "PB_TOKEN": token, "PB_PORT": str(self.port),
               **adapter.router_environment(run_dir)}
        restarts = prev.get("restarts", -1) + 1
        # 短时间内反复重启说明起不来：退避，避免重启风暴（冒烟实测：卡在信任确认框时每 2 秒重启一次）
        quick = prev.get("started_at") is not None and now - prev["started_at"] < RESTART_MAX_S
        delay = min(RESTART_MAX_S, prev.get("restart_delay", RESTART_MIN_S // 2) * 2) if quick else RESTART_MIN_S
        if previous_session != session and self.tmux.has(previous_session):
            if self.tmux.attached(previous_session):
                raise RuntimeError("router 正在被人工接管，稍后应用配置")
            self.tmux.kill(previous_session)
        self._save_info(token=token, session_id=session_id, cli=cli, session=session,
                        model=config.router_model, effort=config.router_effort, busy=True, busy_since=now, failure=None,
                        started_at=now, transcript=None if not resume
                        else prev.get("transcript"), restarts=restarts, restart_delay=delay,
                        next_start_at=now + delay, resumed=resume, callback_seen=False)
        # 先存 token 再起 CLI：答信任框的轮询期间新 router 的回调就可能到达，token 不在库里会被丢弃
        self.agent.launch(adapter, session, run_dir, argv, env, pb)
        # 未决批次重新送达：先丢掉队列里的旧卡片，再用新 msg id 排入（避免被「已确认」记录挡住）
        with self.store.tx():
            self.relay.drop("candidate")
            self.relay.reset_pastes()
            for b in self.evals.outstanding():
                self._enqueue_card(b, f"{b.eval_id}-r{restarts}" if restarts else b.eval_id, now)
        self._resend_unanswered_reports(restarts, now)

    def _resend_unanswered_reports(self, restarts: int, now: float) -> None:
        """已送达旧 router、但它还没回复就被重启（崩溃）的工单报告，重新送一遍（11-10 T-0014 的结论因此丢失）。
        是否回复过看证据：出站队列里有结果 / 提问 / 回答，或卡片被收尾成完成 / 失败，时间在报告之后。"""
        with self.store.tx() as tx:
            queued = {x["ref"].get("ticket_id") for x in self.relay.pending() if x["kind"] == "report"}
            replies: dict[str, float] = {}
            for r in tx.select("outbox"):
                if r["purpose"] in ("result", "attention", "answer") and r.get("ticket_id"):
                    replies[r["ticket_id"]] = max(replies.get(r["ticket_id"], 0), r["at"])
            for c in tx.select("card"):
                if c.get("phase") in ("done", "failed") and c.get("ticket_id"):
                    replies[c["ticket_id"]] = max(replies.get(c["ticket_id"], 0), c.get("updated_at") or 0)
            for row in tx.select("ticket"):
                t = Ticket.from_json(row)
                n = max((i for i, r in enumerate(t.reports, 1) if needs_router(r)), default=0)
                if (not n or t.id in queued or now - t.reports[n - 1].at > RESEND_WINDOW_S
                        or replies.get(t.id, 0) >= t.reports[n - 1].at
                        or not tx.kv_get(f"relay-done:rp-{t.id}-{n}")):  # 没送达的仍在队列里，或已转首页「router 漏收」
                    continue
                msg = f"rp-{t.id}-{n}-r{restarts}"
                text = report_card(t, t.reports[n - 1], n).replace(f"[msg:rp-{t.id}-{n}]", f"[msg:{msg}]", 1)
                if self.relay.enqueue(tx, msg, text, "report", {"ticket_id": t.id}, now):
                    log.warning("router 重启前没回复工单 %s 的报告，重新送达", t.id)
