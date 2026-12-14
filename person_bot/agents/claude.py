from __future__ import annotations

import json
import shlex
import uuid
from pathlib import Path

from .base import CliAdapter, read_texts


class ClaudeAdapter(CliAdapter):
    name = "claude"
    login_hint = "claude auth login（或 claude setup-token）"
    restricted_ok = True
    trust_prompt = True

    def options(self) -> dict:
        # CLI 接受的强度；自定义模型是否支持由 CLI 校验，不能把配置值当作实际回报。
        return {**super().options(), "efforts": ["low", "medium", "high", "xhigh", "max"],
                "note": "强度为 Claude CLI 选项；自定义模型的支持情况由 CLI 校验。"}

    def new_session_id(self) -> str | None:
        return str(uuid.uuid4())

    def write_config(self, run_dir: Path, pb: Path, *, guard: bool) -> Path:
        """claude 的 hook：回合开始/结束回调；guard=True 时加 PreToolUse 拦截阻塞命令（router 用，实测 7）。"""
        path = run_dir / "claude-settings.json"
        q = shlex.quote(str(pb))

        def hook(source: str) -> list[dict]:
            return [{"hooks": [{"type": "command", "command": f"{q} hook {source}"}]}]
        hooks = {"Stop": hook("claude-stop"), "UserPromptSubmit": hook("claude-prompt")}
        hooks["PreToolUse"] = [{"matcher": "Read|Grep|Glob|Bash|WebSearch|WebFetch|Edit|Write|Agent",
                                "hooks": [{"type": "command", "command": f"{q} hook claude-tool"}]}]
        if guard:
            hooks["PreToolUse"] = [{"matcher": "Bash", "hooks": [{"type": "command", "command": f"{q} guard"}]}]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"hooks": hooks}, ensure_ascii=False, indent=2))
        return path

    def argv(self, *, session_id, prompt_file, settings_file, add_dirs, first_message, pb, resume, workdir=None,
             model="", effort="", restricted=False) -> list[str]:
        argv = ["claude", "--dangerously-skip-permissions", "--settings", str(settings_file),
                "--append-system-prompt-file", str(prompt_file)]
        argv += ["--resume", session_id] if resume else ["--session-id", session_id]
        for d in add_dirs:
            argv += ["--add-dir", d]
        # --add-dir 可接多个目录，必须用 -- 隔开，否则首条消息会被当成目录（冒烟实测）
        if not resume:
            argv += ["--", first_message]
        if restricted:
            # 预先批准 pb；dontAsk 拒绝需要人工审批的调用，CLI 自带只读操作仍可运行。
            argv.remove("--dangerously-skip-permissions")
            argv[1:1] = ["--permission-mode", "dontAsk", "--allowedTools", f"Bash({pb}:*)"]
        if effort:
            argv[1:1] = ["--effort", effort]
        if model:
            argv[1:1] = ["--model", model]
        return argv

    def received(self, ids, prefix, *, screen, transcript, started_at, session_id) -> set[str]:
        text = read_texts([Path(transcript)] if transcript else [])  # 回调里报来的会话记录
        return {i for i in ids if f"[{prefix}:{i}]" in text}
