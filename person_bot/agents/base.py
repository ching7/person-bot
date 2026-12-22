"""CLI 适配器：每个 CLI（claude / codex / dsh）的启动参数、配置文件、会话 id、送达确认规则。适配器无状态。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Callable


class UnknownCli(ValueError):
    def __init__(self, name: str):
        super().__init__(f"不支持的 CLI：{name}")


def read_texts(paths: list[Path]) -> str:
    """把若干会话记录文件的内容拼起来；读不到的跳过。"""
    out = []
    for p in paths:
        try:
            out.append(Path(p).read_text(errors="ignore"))
        except OSError:
            pass
    return "\n".join(out)


class CliAdapter(ABC):
    name: str
    login_hint: str
    restricted_ok: bool = False  # 是否实现 router 模式：只读上下文、pb 业务操作、防阻塞
    restricted_why: str = ""     # 不能受限运行的原因（配置页与校验报错用）
    trust_prompt: bool = False   # 启动时会弹「信任此目录」确认框、需要代答
    bell_hook: bool = False      # 回合结束靠终端响铃通知（tmux alert-bell 钩子回调）

    def taken(self, ids, prefix, *, transcript) -> set[str]:
        """received 确认送进 CLI 的消息里，模型已经读到的那些。只有会把回合中收到的消息先排队、
        且排队也写进会话记录的 CLI 才需要区分（Claude）。"""
        return set(ids)

    def options(self) -> dict:
        return {"model_supported": True, "models": [], "efforts": [],
                "default_model": "", "default_effort": "", "note": ""}

    def validate_options(self, model: str, effort: str) -> None:
        if not isinstance(model, str) or not isinstance(effort, str):
            raise ValueError("模型和思考强度必须是文本")
        if any(c in model + effort for c in "\n\r\x00") or len(model) > 200:
            raise ValueError("模型或思考强度格式不合法")
        options = self.options()
        if (model or effort) and not options["model_supported"]:
            raise ValueError(options["note"])
        selected = next((m for m in options["models"] if m["id"] == (model or options["default_model"])), None)
        levels = selected["efforts"] if selected is not None else options["efforts"]
        if effort and effort not in levels:
            raise ValueError(f"{self.name} 当前模型没有可确认的 {effort} 强度，请选择列出的强度或跟随 CLI 默认")

    def router_environment(self, run_dir: Path) -> dict[str, str]:
        return {}

    def resume_id(self, session_id: str | None, run_dir: Path) -> str | None:
        return session_id

    def new_session_id(self) -> str | None:
        return None

    def can_resume(self, session_id: str | None) -> bool:
        return bool(session_id)

    @abstractmethod
    def write_config(self, run_dir: Path, pb: Path, *, guard: bool) -> Path: ...

    @abstractmethod
    def argv(self, *, session_id: str | None, prompt_file: Path, settings_file: Path, add_dirs: list[str],
             first_message: str, pb: Path, resume: bool, workdir: Path | None = None,
             model: str = "", effort: str = "", restricted: bool = False) -> list[str]: ...

    @abstractmethod
    def received(self, ids: list[str], prefix: str, *, screen: Callable[[], str], transcript: str | None,
                 started_at: float, session_id: str | None) -> set[str]:
        """送达确认：ids 里哪些已被 CLI 接收（看到 `[{prefix}:{id}]`）。prefix 为 input（worker）或 msg（router）。"""
