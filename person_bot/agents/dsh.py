from __future__ import annotations

import re
from pathlib import Path

from .base import CliAdapter


class DshAdapter(CliAdapter):
    # 独立引擎包装脚本，避免 tmux 的 PATH 选中使用 Desktop 引擎的 Homebrew 启动器。
    launcher = str(Path.home() / ".local/bin/dst")
    name = "dsh"
    login_hint = "dst 里的 /auth login"
    bell_hook = True
    restricted_ok = True
    restricted_why = ""

    def router_environment(self, run_dir: Path) -> dict[str, str]:
        root = run_dir / "dsh-sessions"
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        return {"DSH_PERMISSION_MODE": "read-only", "DSH_TUI_PRESET": "minimal", "DSH_TUI_BACKEND": "dsh",
                "DSH_TUI_SESSION_ROOT": str(root)}

    def resume_id(self, session_id: str | None, run_dir: Path) -> str | None:
        # 只在 router 独立记录目录查找，绝不读取 DSH 全局的“上次会话”。
        root = run_dir / "dsh-sessions"
        sessions = []
        for folder in root.glob("**/session-*"):
            sid = folder.name.removeprefix("session-")
            if not folder.is_dir() or not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", sid):
                continue
            logs = [p for p in folder.glob("session.*.jsonl*") if p.is_file()]
            if logs:
                sessions.append((max(p.stat().st_mtime for p in logs), sid))
        if session_id:
            return session_id if any(sid == session_id for _, sid in sessions) else None
        return max(sessions)[1] if sessions else None

    def options(self) -> dict:
        return {**super().options(), "model_supported": False,
                "note": "DSH 的已保存会话偏好会覆盖启动默认值，当前适配器暂不能可靠指定模型或强度；沿用 DSH 自身设置。"}

    def can_resume(self, session_id: str | None) -> bool:
        return True  # worker 保留 -c；router 另行要求独立目录内的明确会话 id

    def write_config(self, run_dir: Path, pb: Path, *, guard: bool) -> Path:
        """dsh-TUI 叠加配置：每个回合结束都响铃，tmux 的 alert-bell 钩子据此回调（实测 6d）。"""
        path = run_dir / "dst-overlay.yml"
        path.parent.mkdir(parents=True, exist_ok=True)
        config = "- id: dsh-tui\n  config:\n    taskNotifications: always\n    notificationMethod: bel\n"
        if guard:
            config += ("    preset: minimal\n    backend: dsh\n"
                       "- id: sandbox-policy\n  config:\n    mode: read-only\n"
                       "- id: approval\n  config:\n    policy: never\n")
        path.write_text(config)
        return path

    def argv(self, *, session_id, prompt_file, settings_file, add_dirs, first_message, pb, resume, workdir=None,
             model="", effort="", restricted=False) -> list[str]:
        if model or effort:
            raise ValueError(self.options()["note"])
        # 经 dsh-TUI（dst）；settings_file 传的是叠加配置；dsh 没有追加系统提示词的参数，规则附在首条消息后
        # 显式传工作区路径：不传时 dsh-TUI 会落到 git 主工作区（实测改到了原仓库的 master）
        target = [str(workdir)] if workdir else []
        if resume:
            if restricted:
                if not session_id:
                    raise ValueError("DSH router 恢复必须指定自己的会话 ID")
                return [self.launcher, "--patch", str(settings_file), *target, "--resume", session_id]
            return [self.launcher, "--patch", str(settings_file), *target, "-c"]
        return [self.launcher, "--patch", str(settings_file), *target, "--",
                f"{first_message}\n你的工作规则在 {prompt_file}，开始任何工作前先完整阅读并严格遵守。"]

    def received(self, ids, prefix, *, screen, transcript, started_at, session_id) -> set[str]:
        # 无明文会话记录：看画面，被接收的输入显示为「❯ [input:…]」，排队中的不算
        text = screen()
        return {i for i in ids if f"❯ [{prefix}:{i}]" in text}
