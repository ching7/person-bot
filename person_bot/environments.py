"""可访问的环境：拼登录命令、测连通、生成专用密钥。密码从不经过这里：装公钥由本人在终端里做。"""
from __future__ import annotations

import re
import shlex
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

from .config import Environment

SSH_OPTS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new")
KEY_DIR = Path("~/.ssh/person-bot")
TEST_TIMEOUT_S = 20


def ssh_argv(e: Environment) -> list[str]:
    """BatchMode：没有可用密钥时立刻失败，不会卡在密码提示上（worker 在 tmux 里也一样）。"""
    return (["ssh"] + (["-i", str(Path(e.key).expanduser())] if e.key else [])
            + (["-p", str(e.port)] if e.port != 22 else []) + list(SSH_OPTS) + [target(e)])


def target(e: Environment) -> str:
    return f"{e.user}@{e.host}" if e.user else e.host


def ssh_command(e: Environment) -> str:
    return " ".join(shlex.quote(a) for a in ssh_argv(e))


def is_url(e: Environment) -> bool:
    return "://" in e.host


# ssh 的英文报错 → 下一步该做什么
HINTS = (("Permission denied", "服务器没认这把密钥：先按「配置密钥」把公钥装到服务器上"),
         ("Host key verification failed", "服务器指纹和上次记录的不一样（重装过系统或地址被换了），确认无误后删掉 ~/.ssh/known_hosts 里这台的旧记录"),
         ("REMOTE HOST IDENTIFICATION HAS CHANGED", "服务器指纹和上次记录的不一样，确认无误后删掉 ~/.ssh/known_hosts 里这台的旧记录"),
         ("UNPROTECTED PRIVATE KEY", "私钥权限过宽，先 chmod 600"),
         ("timed out", "连接超时：网络不通，或要先连 VPN / 跳板机"),
         ("No route to host", "网络不通：地址不可达"),
         ("Connection refused", "端口没开：确认 SSH 端口"),
         ("Could not resolve", "主机名解析不了"))


def check(e: Environment) -> dict:
    """测一次连通：SSH 环境登录后执行 true；网址只测端口能不能连上。不会提示输入密码。"""
    start = time.monotonic()
    if is_url(e):
        u = urlsplit(e.host)
        try:
            socket.create_connection((u.hostname, u.port or (443 if u.scheme == "https" else 80)), timeout=5).close()
        except OSError as err:
            return {"ok": False, "detail": f"连不上 {u.hostname}：{err}"}
        return {"ok": True, "detail": f"端口可达（{_ms(start)}），网址不测登录"}
    try:
        r = subprocess.run(ssh_argv(e) + ["true"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=TEST_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return {"ok": False, "detail": f"{TEST_TIMEOUT_S} 秒没有响应：网络不通，或要先连 VPN / 跳板机"}
    except FileNotFoundError:
        return {"ok": False, "detail": "本机没有 ssh 命令"}
    if r.returncode == 0:
        return {"ok": True, "detail": f"登录成功（{_ms(start)}）"}
    err = (r.stderr or "").strip()
    hint = next((h for k, h in HINTS if k in err), "")
    last = err.splitlines()[-1] if err else f"退出码 {r.returncode}"
    return {"ok": False, "detail": f"{hint}。ssh：{last}" if hint else f"ssh：{last}"}


def _ms(start: float) -> str:
    return f"{(time.monotonic() - start) * 1000:.0f}ms"


def keygen(e: Environment) -> dict:
    """为这台环境生成专用密钥（ed25519，无口令，只有本人可读）；已有就复用。返回私钥路径、公钥和装公钥的命令。"""
    if is_url(e) or not e.host.strip():
        raise ValueError("只有 SSH 环境需要密钥")
    folder = KEY_DIR.expanduser()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder.chmod(0o700)
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{e.user + '_' if e.user else ''}{e.host}").strip("_")
    key = folder / f"{slug}_ed25519"
    if not key.exists():
        r = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"person-bot@{target(e)}", "-f", str(key)],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise RuntimeError(f"ssh-keygen 失败：{r.stderr.strip()}")
    key.chmod(0o600)
    pub = Path(f"{key}.pub").read_text().strip()
    port = ["-p", str(e.port)] if e.port != 22 else []
    copy_id = " ".join(shlex.quote(a) for a in ["ssh-copy-id", "-i", f"{key}.pub", *port, target(e)])
    manual = (" ".join(shlex.quote(a) for a in ["ssh", *port, target(e)])
              + " 'mkdir -p ~/.ssh && chmod 700 ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys'"
              + f" < {shlex.quote(str(key))}.pub")
    return {"key": str(key), "pub": pub, "copy_id": copy_id, "manual": manual}
