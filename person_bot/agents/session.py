"""tmux 里拉起 CLI：router 与 worker 共用的启动流程（杀旧会话、新开、dsh 响铃钩子、答信任框、查登录）。"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..executor.tmux import Tmux
from .base import CliAdapter

TRUST_MARK = "trust this folder"
LOGIN_MARKS = ("Please run /login", "Not logged in", "claude auth login", "Invalid API key")


@dataclass(frozen=True)
class Launched:
    trusted: bool        # 启动时答过信任确认框（确认框会吞掉命令行里的首条消息）
    login_failed: bool   # 屏幕上出现登录失效提示


class TmuxAgent:
    def __init__(self, tmux: Tmux, sleep: Callable[[float], None] = time.sleep):
        self.tmux, self.sleep = tmux, sleep

    def launch(self, adapter: CliAdapter, session: str, workdir: Path, argv: list[str], env: dict,
               pb: Path) -> Launched:
        if self.tmux.has(session):
            self.tmux.kill(session)
        self.tmux.new(session, workdir, argv, env)
        if adapter.bell_hook:  # dsh-TUI 回合结束会响铃
            self.tmux.hook_bell(session, f"{pb} hook dst-bell </dev/null")
        for _ in range(6 if adapter.trust_prompt else 0):
            screen = self.tmux.capture(session)
            if self._answer(session, screen):
                return Launched(trusted=True, login_failed=False)
            if login_failed(screen):
                return Launched(trusted=False, login_failed=True)
            self.sleep(0.5)
        return Launched(trusted=False, login_failed=False)

    def answer_trust(self, session: str, screen: str | None = None) -> bool:
        """屏幕上有信任确认框 → 选「信任」（Down、Enter），返回 True。screen 为已抓好的画面（省一次抓屏）。"""
        return self._answer(session, self.tmux.capture(session) if screen is None else screen)

    def _answer(self, session: str, screen: str) -> bool:
        if TRUST_MARK not in screen:
            return False
        self.tmux.keys(session, "Down")
        self.tmux.keys(session, "Enter")
        return True


def login_failed(screen: str) -> bool:
    return any(m in screen for m in LOGIN_MARKS)
