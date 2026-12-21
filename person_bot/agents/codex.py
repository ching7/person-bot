from __future__ import annotations

import json
import os
import re
import shlex
import tomllib
from pathlib import Path

from .. import config
from .base import CliAdapter, read_texts

# router 模式：文件只读，允许本机 pb 和公司域名；钩子拒绝阻塞等待。
# 不再把「只允许 pb、禁止一切其他工具」当作接入条件。沙箱负责禁止文件写入。
PROFILE = "pb_router"
LOCKED = ["-c", f'default_permissions="{PROFILE}"',
          "-c", f'permissions.{PROFILE}.filesystem={{":root"="read"}}',
          "-c", f'permissions.{PROFILE}.network={{enabled=true, allow_local_binding=true, '
                'domains={"127.0.0.1"="allow", "localhost"="allow", "*.example.com"="allow"}}',
          "--enable", "network_proxy", "--enable", "hooks"]
# 这些功能会带来钩子之外的工具（插件、MCP、子代理、看图等），一律关掉
DISABLED = ("plugins", "apps", "browser_use", "computer_use", "multi_agent", "image_generation", "memories", "goals",
            "view_image")


# 本机给 codex 配了专线包装脚本时（`<脚本> run <codex 参数>`，自己设好代理再 exec codex），服务也经它启动。
# 终端里的 codex 是 ~/.zshrc 里包了这层的函数，而 tmux 和子进程不读 ~/.zshrc，直接调二进制走的是另一条线路：
# 2026-12-17 直连报 workspace routing discovery timed out，同一时刻经专线 16 秒正常。
WRAPPER = Path("~/.cx-line/cxline").expanduser()


def line_problem() -> str | None:
    """codex 现在不能按规定的线路启动时，返回原因；否则 None。"""
    if WRAPPER.is_file() or not config.LOCAL_PROXY_ONLY:
        return None
    return f"codex 专线脚本不在（{WRAPPER}），按规定不直连"


def launcher() -> list[str]:
    if WRAPPER.is_file():
        return [str(WRAPPER), "run"]
    if not config.LOCAL_PROXY_ONLY:
        return ["codex"]
    # 不悄悄退回直连：窗格里留下原因后退出，巡检会按「CLI 起不来」处理
    return ["/bin/sh", "-c", 'echo "$0" >&2; exit 1', line_problem()]


class CodexAdapter(CliAdapter):
    name = "codex"
    login_hint = "codex login"
    restricted_ok = True
    restricted_why = ""

    def __init__(self, sessions: Path | None = None):
        self.sessions = sessions or Path.home() / ".codex" / "sessions"  # 会话记录目录（其上一级是 codex 主目录）

    def options(self) -> dict:
        result = super().options()
        root = Path(os.environ.get("CODEX_HOME") or self.sessions.parent)
        try:
            config = tomllib.loads((root / "config.toml").read_text())
            result.update(default_model=config.get("model", ""), default_effort=config.get("model_reasoning_effort", ""))
            path = Path(config["model_catalog_json"]).expanduser() if config.get("model_catalog_json") else root / "models_cache.json"
            if not path.is_absolute():
                path = root / path
            catalog = json.loads(path.read_text())
            if not isinstance(catalog, dict) or not isinstance(catalog.get("models"), list):
                raise ValueError("模型目录格式不正确")
            result["models"] = [{"id": m["slug"], "efforts": [r["effort"] for r in (m.get("supported_reasoning_levels") or [])
                                      if isinstance(r, dict) and isinstance(r.get("effort"), str)]}
                                for m in catalog["models"] if isinstance(m, dict) and isinstance(m.get("slug"), str)]
        except (OSError, ValueError, TypeError, KeyError):
            result["note"] = "本机模型目录不可用；可填写模型，思考强度暂时跟随 CLI 默认。"
        return result

    def write_config(self, run_dir: Path, pb: Path, *, guard: bool) -> Path:
        return run_dir / "codex-none"  # codex 没有配置文件，只返回占位路径

    def argv(self, *, session_id, prompt_file, settings_file, add_dirs, first_message, pb, resume, workdir=None,
             model="", effort="", restricted=False) -> list[str]:
        if restricted:
            # 规则全文直接放进开发者指令，恢复时也保持相同的 router 职责
            rules = Path(prompt_file).read_text()
            mode = ["-a", "never", *LOCKED, *(x for f in DISABLED for x in ("--disable", f)), *self._mcp_off(),
                    "--dangerously-bypass-hook-trust", "-c", "hooks.PreToolUse=" + _guard_hook(pb)]
        else:
            # 规则放文件里，命令行只放指引：tmux 拒绝超过约 16KB 的命令行（审阅实测）
            rules = f"你的工作规则在 {prompt_file}，开始任何工作前先完整阅读并严格遵守。"
            # 用户自己的配置开了 memories：worker 会去整理 ~/.codex/memories，被「只写工作目录」拦下后报 blocked（T-0053）
            mode = ["--dangerously-bypass-approvals-and-sandbox", "--enable", "hooks", "--disable", "memories",
                    "--dangerously-bypass-hook-trust"]
        opts = ["-c", "developer_instructions=" + json.dumps(rules, ensure_ascii=False)]
        if workdir:
            # 没信任过的目录会弹「Trust this folder?」，免审批参数跳不过，没人在场就一直停着（2026-12-21 T-0053）。
            # 只对本次启动生效，不写 config.toml。用内联表：点号写法会被按点切开，路径里有点就报错退出。
            opts += ["-c", f'projects={{{json.dumps(str(workdir), ensure_ascii=False)}={{trust_level="trusted"}}}}']
        if restricted:
            opts += ["-c", "notify=" + json.dumps([str(pb), "hook", "codex-notify"], ensure_ascii=False)]
        else:
            # worker 用原生生命周期回调，notify 可能包含其他会话，且没有人工新回合开始信号。
            opts += ["-c", "notify=[]"]
            # PreToolUse 只作活动心跳（判断疑似卡住），pb hook 不输出、退出码 0，不拦任何工具
            for event, source in (("SessionStart", "codex-session"), ("UserPromptSubmit", "codex-prompt"),
                                  ("Stop", "codex-stop"), ("Interrupt", "codex-interrupt"), ("PreToolUse", "codex-tool")):
                command = json.dumps(shlex.join([str(pb), "hook", source]), ensure_ascii=False)
                opts += ["-c", f'hooks.{event}=[{{hooks=[{{type="command", command={command}}}]}}]']
        head = launcher()
        if resume:
            argv = [*head, "resume", session_id, *mode, *opts]
        else:
            argv = [*head, *mode, *opts, first_message]
        at = len(head)
        if effort:
            argv[at:at] = ["-c", "model_reasoning_effort=" + json.dumps(effort)]
        if model:
            argv[at:at] = ["-m", model]
        return argv

    def _mcp_off(self) -> list[str]:
        """用户 config.toml 里的每个 MCP 服务逐个关掉（`-c mcp_servers={}` 是合并，关不掉，实测 e3）。"""
        path = self.sessions.parent / "config.toml"
        if not path.exists():
            return []
        servers = tomllib.loads(path.read_text()).get("mcp_servers") or {}  # 读不懂就报错：宁可起不来也不放开
        return [x for name in servers
                for x in ("-c", f"mcp_servers.{name if re.fullmatch(r'[A-Za-z0-9_-]+', name) else json.dumps(name)}"
                                ".enabled=false")]

    def received(self, ids, prefix, *, screen, transcript, started_at, session_id) -> set[str]:
        paths = [Path(transcript)] if transcript else []
        if session_id:
            paths += list(self.sessions.glob(f"**/rollout-*{session_id}*.jsonl"))
        else:  # 第一次回调前还不知道 thread-id：看启动之后写过的会话记录
            paths += [p for p in self.sessions.glob("**/rollout-*.jsonl") if p.stat().st_mtime >= started_at - 5]
        text = read_texts(paths)
        return {i for i in ids if f"[{prefix}:{i}]" in text}


def _guard_hook(pb: Path) -> str:
    """不写 matcher，工具调用统一经过 router 防阻塞检查。文件写入另由只读沙箱拒绝。"""
    command = shlex.join([str(pb), "guard"])
    return f"[{{hooks=[{{type=\"command\", command={json.dumps(command, ensure_ascii=False)}}}]}}]"
