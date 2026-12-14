"""tmux 会话操作的薄封装。会话名一律用 `=name` 精确匹配，避免前缀误中。"""
from __future__ import annotations

import shlex
import subprocess
from pathlib import Path
from typing import Callable


def _pane(name: str) -> str:
    """窗格类命令的目标：`=名称:` 精确匹配会话、取当前窗口（`=名称` 不带冒号会找不到窗格，实测）。"""
    return f"={name}:"


class Tmux:
    def __init__(self, run: Callable[..., subprocess.CompletedProcess] = subprocess.run):
        self._run = run

    def _tmux(self, *args: str, input: str | None = None) -> subprocess.CompletedProcess:
        return self._run(["tmux", *args], input=input, capture_output=True, text=True)

    def has(self, name: str) -> bool:
        return self._tmux("has-session", "-t", f"={name}").returncode == 0

    def new(self, name: str, cwd: Path, argv: list[str], env: dict[str, str]) -> None:
        envs = [x for k, v in env.items() for x in ("-e", f"{k}={v}")]
        r = self._tmux("new-session", "-d", "-s", name, "-c", str(cwd), "-x", "200", "-y", "50", *envs, "--", *argv)
        if r.returncode != 0:
            raise RuntimeError(f"tmux new-session 失败：{r.stderr.strip()}")
        # CLI 退出后窗格保留但不再有 shell：粘贴进来的文字不会被当成命令执行
        self._tmux("set-option", "-w", "-t", _pane(name), "remain-on-exit", "on")

    def pane_alive(self, name: str) -> bool:
        r = self._tmux("display-message", "-p", "-t", _pane(name), "#{pane_dead}")
        return r.returncode == 0 and r.stdout.strip() == "0"

    def paste(self, name: str, text: str) -> None:
        self._tmux("load-buffer", "-b", f"pb-{name}", "-", input=text)
        # -p：bracketed paste，多行消息作为一次输入，不会逐行提交
        self._tmux("paste-buffer", "-p", "-d", "-b", f"pb-{name}", "-t", _pane(name))
        self._tmux("send-keys", "-t", _pane(name), "Enter")

    def keys(self, name: str, *keys: str) -> None:
        self._tmux("send-keys", "-t", _pane(name), *keys)

    def kill(self, name: str) -> None:
        self._tmux("kill-session", "-t", f"={name}")

    def rename(self, old: str, new: str) -> None:
        r = self._tmux("rename-session", "-t", f"={old}", new)
        if r.returncode != 0:
            raise RuntimeError(f"tmux rename-session 失败：{r.stderr.strip()}")

    def hook_bell(self, name: str, command: str) -> None:
        """会话里响铃时执行 command（tmux 服务进程执行，拿不到会话的环境变量）。"""
        # set-option / set-hook 的目标也要写 =名称:（=名称 会报找不到，实测）；monitor-bell 是窗口选项
        self._tmux("set-option", "-w", "-t", _pane(name), "monitor-bell", "on")
        self._tmux("set-option", "-t", _pane(name), "bell-action", "any")
        self._tmux("set-hook", "-t", _pane(name), "alert-bell", f"run-shell {shlex.quote(command)}")

    def sessions(self) -> set[str]:
        """所有会话名；tmux 服务没起时为空。一次调用查全部，列表页不用逐行 has-session。"""
        r = self._tmux("list-sessions", "-F", "#{session_name}")
        return set(r.stdout.split()) if r.returncode == 0 else set()

    def attached(self, name: str) -> bool:
        return bool(self._tmux("list-clients", "-t", f"={name}").stdout.strip())

    def capture(self, name: str, lines: int = 60) -> str:
        return self._tmux("capture-pane", "-p", "-t", _pane(name), "-S", f"-{lines}").stdout
