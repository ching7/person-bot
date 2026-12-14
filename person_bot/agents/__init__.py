"""各 CLI 的适配器注册表。"""
from __future__ import annotations

from pathlib import Path

from .base import CliAdapter, UnknownCli
from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .dsh import DshAdapter

_ADAPTERS = {"claude": ClaudeAdapter, "codex": CodexAdapter, "dsh": DshAdapter}


def adapter_for(name: str, *, codex_sessions: Path | None = None) -> CliAdapter:
    if name not in _ADAPTERS:
        raise UnknownCli(name)
    return CodexAdapter(codex_sessions) if name == "codex" else _ADAPTERS[name]()


__all__ = ["CliAdapter", "UnknownCli", "adapter_for"]
