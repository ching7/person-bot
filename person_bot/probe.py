"""本机 CLI 探测（spec §11）：版本、身份，以及 worker 用的 CLI 能不能真跑完一个回合。

默认只在后台手动触发；配置里打开 probe_auto 后每 INTERVAL_S 秒定时探测一次。结果存 kv cli-probe。
只查版本会漏掉「装着但起不来」：DSH 引擎升级后 dsh-TUI 插件不兼容，`dst --version`、`dst doctor` 都正常，
worker 却一直起不来（2026-11-26 群总结工单 T-0020）。所以 worker 用的 CLI 还要真跑一个回合。"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import socket
import subprocess
import urllib.parse
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from .store import Store

TIMEOUT_S = 10
INTERVAL_S = 3600    # 定时探测间隔：每次真跑回合会花一点模型额度
TICK_S = 60          # 定时探测打开后，多久看一次到没到点
WORK_TIMEOUT_S = 300   # dsh-TUI 冷启动加模型回话实测会超过 2 分钟
POLL_S = 2           # TUI 回合探测看画面的间隔
FRESH_S = 2 * INTERVAL_S   # 定时探测开着时，自动选 CLI 只信这段时间内的探测结果
PROBE_MODELS = {"claude": "haiku"}   # 探测用的便宜模型；没列出的沿用 CLI 默认模型（后台可改）
PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")


def _claude(out: str) -> tuple[bool, str]:
    try:
        d = json.loads(out)
    except json.JSONDecodeError:
        return False, out.strip()[:80]
    return bool(d.get("loggedIn")), f"已登录（{d.get('authMethod')}）" if d.get("loggedIn") else "未登录"


def _larkbot(out: str) -> tuple[bool, str]:
    try:
        bot = json.loads(out).get("bot") or {}
    except json.JSONDecodeError:
        return False, out.strip()[:80]
    return bool(bot.get("app_name")), f"bot：{bot.get('app_name')}" if bot else "换 token 失败"


def _gcode(out: str) -> tuple[bool, str]:
    ok = "gitee.example.com" in out
    return ok, "已登录 gitee.example.com" if ok else out.strip()[:80]


def _lark_user(out: str) -> tuple[bool, str]:
    try:
        d = json.loads(out)
    except json.JSONDecodeError:
        return False, out.strip()[:80]
    name = (d.get("data") or {}).get("name")
    return bool(d.get("code") == 0 and name), f"本人：{name}" if name else str(d.get("msg") or "本人身份不可用")[:80]


def _tmux(out: str) -> tuple[bool, str]:
    return True, f"pb 会话 {sum(1 for l in out.splitlines() if l.startswith('pb-'))} 个"


def _work_prompt() -> tuple[str, str]:
    """回合探测的提示词与期望回答：答案不在提示词里原样出现，屏幕上看到它就说明模型真回了话。"""
    a, b = random.randint(1000, 4999), random.randint(1000, 4999)
    return f"这是连通性探测。只回复 {a}+{b} 的计算结果（一个整数），不要调用任何工具，不要做别的事。", str(a + b)


# 用途 · 可执行文件 · 版本参数 · 身份检查参数与解析（解析返回 (通过, 说明)；退出码非 0 也算不通过）
# pre：固定排在最前面的参数（由解释器执行的脚本，或包装脚本的子命令）；其中的文件路径不存在算未安装
# work：真跑一个回合。列表 = 非交互命令（{prompt} 处换成提示词）；"tmux" = 按 worker 的真实路径在 tmux 里起 TUI
PROBES: dict[str, dict] = {
    "claude": {"use": "router 与 worker", "bin": "~/.local/bin/claude", "version": ["--version"],
               "identity": ["auth", "status"], "parse": _claude,
               # 临时对话：不落会话记录，免得每次探测都在 ~/.claude 里多一条
               # 思考强度压到最低：探测只看连通，不看答得好不好
               "work": ["-p", "{prompt}", "--max-turns", "1", "--no-session-persistence", "--effort", "low"],
               "model_flag": "--model"},
    "codex": {"use": "worker", "bin": "~/.local/bin/codex", "version": ["--version"],
              "identity": ["login", "status"], "parse": lambda out: (True, out.strip()[:80]),
              "work": ["exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only",
                       "-c", 'model_reasoning_effort="low"', "{prompt}"], "model_flag": "-m"},
    "dsh": {"use": "worker（dsh-TUI）", "version": ["--version"], "work": "tmux"},
    "tmux": {"use": "worker 会话", "bin": "/opt/homebrew/bin/tmux", "version": ["-V"], "identity": ["ls"],
             "parse": _tmux, "identity_rc_ok": True},
    "lark-cli": {"use": "本人身份读飞书文档", "bin": "/usr/local/bin/lark-cli", "version": ["--version"],
                 "identity": ["api", "GET", "/open-apis/authen/v1/user_info"], "parse": _lark_user},
    "larkbot": {"use": "bot 身份收发消息", "bin": "~/.local/bin/larkbot", "version": None,
                "identity": ["api", "GET", "/open-apis/bot/v3/info"], "parse": _larkbot},
    "gcode": {"use": "Gitee（gitee.example.com）", "bin": "~/.local/bin/gcode", "version": ["version"],
              "identity": ["auth", "status"], "parse": _gcode},
    "git": {"use": "代码与影子仓库", "bin": "/usr/bin/git", "version": ["--version"]},
    "ssh": {"use": "登录可访问的环境", "bin": "/usr/bin/ssh", "version": ["-V"]},
    "python3": {"use": "worker 跑脚本", "bin": "/opt/homebrew/bin/python3", "version": ["--version"]},
    "node": {"use": "worker 跑脚本", "bin": "/opt/homebrew/bin/node", "version": ["--version"]},
}


def claude_line(settings: Path | None = None) -> str | None:
    """claude 必须经本机代理出网：它自己从 settings.json 的 env 读代理（服务启动时已清掉继承来的代理变量）。
    没配、配的不是本机地址、或端口不通，都算线路不合规，返回原因。"""
    settings = settings or Path("~/.claude/settings.json").expanduser()
    try:
        env = json.loads(settings.read_text()).get("env") or {}
    except (OSError, ValueError):
        return f"读不到 {settings}，无法确认 claude 的代理"
    proxy = next((env[k] for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy") if env.get(k)), None)
    if not proxy:
        return "claude 没有配置代理（settings.json 的 env.HTTPS_PROXY），按规定不直连"
    u = urllib.parse.urlsplit(proxy if "//" in proxy else "//" + proxy)
    if u.hostname not in ("127.0.0.1", "localhost", "::1"):
        return f"claude 的代理不是本机地址（{u.hostname}），按规定要走本机代理"
    try:
        socket.create_connection((u.hostname, u.port or 80), timeout=2).close()
    except OSError:
        return f"claude 的本机代理端口 {u.port} 不通"
    return None


def _spec(name: str) -> dict:
    """探测要和 worker 走同一条启动路径：codex 经专线包装脚本启动，否则探测通过了 worker 也可能起不来。
    line：对外的 CLI 必须走本机代理，返回不合规的原因时直接判跑不通，不真跑回合（不给它直连的机会）。"""
    spec = PROBES[name]
    from . import config
    if name == "dsh":
        from .agents.dsh import DshAdapter
        return {**spec, "bin": DshAdapter.launcher}
    if name == "claude" and config.LOCAL_PROXY_ONLY:
        spec = {**spec, "line": claude_line}
    if name == "codex":
        from .agents.codex import WRAPPER, launcher, line_problem
        spec = {**spec, "line": line_problem}
        if WRAPPER.is_file():
            head = launcher()
            spec = {**spec, "bin": head[0], "pre": head[1:], "use": spec["use"] + "（经专线）"}
    return spec


def _clean(text: str) -> str:
    return "\n".join(l for l in (text or "").splitlines() if "RESTY" not in l).strip()


def _reason(screen: str) -> str:
    """从 TUI 画面里挑出最能说明问题的一行。"""
    lines = [l.strip() for l in screen.splitlines() if l.strip()]
    hit = next((l for l in lines if re.search(r"incompatible|Error|失败|错误", l)), None)
    return (hit or (lines[-1] if lines else "画面为空"))[:160]


TUI_PREFIX = "pbprobe-"   # 不用 pb- 前缀：不算进 worker 会话
_live: set[str] = set()   # 本进程正在用的探测会话
_live_lock = threading.Lock()


def _reap(tmux) -> None:
    """关掉不是本进程正在用的探测会话。finally 不总能执行：探测刚起会话 Mac 就睡了（计时停走），醒来时
    飞书断线已超时，看门狗 os._exit 直接退出进程，会话就留下了（2026-11 积了十几个）。"""
    with _live_lock:
        stale = {n for n in tmux.sessions() if n.startswith(TUI_PREFIX)} - _live
    for n in stale:
        tmux.kill(n)


def _dsh_workspace() -> Path:
    """dsh 探测固定用这一个空目录。DSH 每见到一个新工作区就往 ~/.dsh/storages/workspace.json 记一条，
    又没有配置能关掉；原先每次探测换一个临时目录，两周记了 240 条（全部工作区才 250 条）。"""
    wd = Path(tempfile.gettempdir()) / "pb-probe-dsh" / "w"
    wd.mkdir(parents=True, exist_ok=True)
    return wd


def _sweep_dsh_cache(wd: Path, home: Path | None = None) -> int:
    """删掉探测会话在 DSH 里留下的会话缓存（每个会话一个独立文件，只认工作目录是探测目录的）。
    会话记录本身已经写进临时目录；工作区索引是 DSH 自己的共享文件，不去改它。"""
    home = home or Path(os.environ.get("DSH_HOME") or "~/.dsh").expanduser()
    target, n = os.path.realpath(wd), 0
    for f in (home / "storages" / "session_projcache" / "sessions").glob("*.json"):
        try:
            if time.time() - f.stat().st_mtime > 2 * 86400:   # 只看近两天的，免得每次把所有缓存读一遍
                continue
            cwd = json.loads(f.read_text())["record"]["identity"].get("cwd") or ""
            if os.path.realpath(cwd) == target:
                f.unlink()
                n += 1
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return n


def _work_tui(path: str, cwd: Path, prompt: str, answer: str, tmux) -> tuple[bool, str]:
    """dsh：同 worker 一样经 tmux 起 dst（同一份叠加配置），等画面出现答案。"""
    from .agents import adapter_for
    _reap(tmux)
    overlay = adapter_for("dsh").write_config(cwd, cwd / "pb", guard=False)
    wd = _dsh_workspace()
    _sweep_dsh_cache(wd)   # 上一次探测在会话结束后才落盘的缓存
    session = f"{TUI_PREFIX}dsh-{random.randint(0, 1 << 30):x}"
    with _live_lock:
        _live.add(session)
    try:
        # 会话记录写进临时目录，探测完随目录删掉（与 router 的独立会话目录同一做法）
        tmux.new(session, wd, [path, "--patch", str(overlay), str(wd), "--", prompt],
                 {"DSH_TUI_SESSION_ROOT": str(cwd / "sessions")})
        deadline = time.monotonic() + WORK_TIMEOUT_S
        screen = ""
        while time.monotonic() < deadline:
            time.sleep(POLL_S)
            screen = tmux.capture(session, 200)
            if answer in re.sub(r"[,，]", "", screen):
                return True, ""
            if not tmux.pane_alive(session):
                return False, "进程已退出：" + _reason(screen)
        return False, f"{WORK_TIMEOUT_S} 秒内没有回话：" + _reason(screen)
    finally:
        tmux.kill(session)
        with _live_lock:
            _live.discard(session)
        _sweep_dsh_cache(wd)


def work(spec: dict, path: str, env: dict, run: Callable = subprocess.run, tmux=None,
         model: str = "") -> tuple[bool, str, float | None]:
    """真跑一个回合，返回 (通过, 说明, 耗时秒)。在临时空目录里跑，不碰任何仓库。
    model：探测用的便宜模型，只对有 model_flag 的 CLI 生效；耗时含 CLI 启动，自动选 CLI 用它比快慢。"""
    prompt, answer = _work_prompt()
    cwd = Path(tempfile.mkdtemp(prefix="pb-probe-"))
    started = time.monotonic()
    try:
        if spec["work"] == "tmux":
            if tmux is None:
                from .executor.tmux import Tmux
                tmux = Tmux()
            ok, why = _work_tui(path, cwd, prompt, answer, tmux)
        else:
            args = [prompt if a == "{prompt}" else a for a in spec["work"]]
            if model and spec.get("model_flag"):
                args = [*args[:-1], spec["model_flag"], model, args[-1]] if args[-1] == prompt else [*args, spec["model_flag"], model]
            try:
                p = run([path, *(spec.get("pre") or ()), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                        timeout=WORK_TIMEOUT_S, cwd=cwd, env=env)
            except subprocess.TimeoutExpired:
                return False, f"{WORK_TIMEOUT_S} 秒内没有回话", None
            out = _clean(p.stdout)
            ok = p.returncode == 0 and answer in re.sub(r"[,，\s]", "", out)   # 模型可能写成 5,123
            if ok:
                why = ""
            elif p.returncode == 0:
                why = f"回答不对（应为 {answer}）：{out.splitlines()[-1][:120] if out else '没有输出'}"
            else:
                why = f"退出码 {p.returncode}：" + ((_clean(p.stderr) or out).splitlines() or [""])[-1][:140]
    finally:
        shutil.rmtree(cwd, ignore_errors=True)
    took = round(time.monotonic() - started, 1)
    return ok, (f"回合正常（{took:.0f} 秒）" if ok else why), (took if ok else None)


def probe(name: str, run: Callable = subprocess.run, spec: dict | None = None, tmux=None, model: str = "") -> dict:
    spec = spec or _spec(name)
    path = str(Path(spec["bin"]).expanduser())
    r = {"name": name, "use": spec["use"], "path": path, "version": None, "identity": None, "work": None,
         "latency_s": None, "probe_model": None, "status": "ok", "detail": None}
    pre = [str(Path(a).expanduser()) if "/" in a else a for a in spec.get("pre") or ()]
    files = [a for a in pre if "/" in a]
    if files:
        r["path"] = files[0]
    if not all(Path(f).exists() for f in (path, *files)):
        return {**r, "status": "missing", "detail": "找不到可执行文件"}
    env = {k: v for k, v in os.environ.items() if k not in PROXY_VARS}

    def call(args: list[str]):
        p = run([path, *pre, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT_S, env=env)
        return p.returncode, _clean(p.stdout) or _clean(p.stderr)
    try:
        if spec.get("version"):
            rc, out = call(spec["version"])
            r["version"] = out.splitlines()[0] if out else None
            if rc != 0:
                return {**r, "status": "error", "detail": out[:120]}
        if spec.get("identity"):
            try:
                rc, out = call(spec["identity"])
                ok, text = spec["parse"](out)
            except subprocess.TimeoutExpired:   # 装着、只是连不上对端（不在公司网络等）：算身份异常，不交给自动修复
                rc, ok, text = 1, False, f"身份检查 {TIMEOUT_S} 秒无响应"
            r["identity"] = text
            if not ok or (rc != 0 and not spec.get("identity_rc_ok")):
                r["status"] = "warn"
        why = spec["line"]() if spec.get("line") else None
        if why:
            return {**r, "status": "broken", "work": why, "detail": why}
        if spec.get("work"):
            # 能不能干活以真跑回合为准：身份检查会误报（codex 走自配模型通道时 login status 也说未登录）
            ok, text, took = work(spec, path, env, run=run, tmux=tmux, model=model)
            r["work"], r["latency_s"] = text, took
            r["probe_model"] = model if model and spec.get("model_flag") else ""
            r["status"] = "ok" if ok else "broken"
            if not ok:
                r["detail"] = text
    except subprocess.TimeoutExpired:
        return {**r, "status": "timeout", "detail": f"{TIMEOUT_S} 秒无响应"}
    except (OSError, RuntimeError) as e:   # RuntimeError：tmux 起不了会话
        return {**r, "status": "error", "detail": str(e)[:120]}
    return r


def fastest(rows: list[dict], clis, now: float, fresh_s: float | None = FRESH_S) -> str | None:
    """自动选 CLI：探测回合正常的里面耗时最短的；没有可信结果时返回 None，由调用方用默认值。
    fresh_s：结果多久内可信；None 不限（定时探测关着时结果不会自己更新，以最近一次手动探测为准）。"""
    ok = [r for r in rows or [] if r.get("name") in clis and r.get("status") == "ok"
          and r.get("latency_s") is not None and (fresh_s is None or now - (r.get("at") or 0) <= fresh_s)]
    return min(ok, key=lambda r: (r["latency_s"], r["name"]))["name"] if ok else None


def probe_due(store: Store, config, now: float, run_all: Callable[[], object]) -> bool:
    """定时探测的一拍：开关关着、或上次全部探测还没满一个间隔，就什么都不做。返回这次有没有探测。
    重启不会重新探测；从关到开时，结果已经过期的一分钟内补一次。"""
    if not config.probe_auto:
        return False
    with store.tx() as tx:
        at = {r["name"]: r.get("at") or 0 for r in tx.kv_get("cli-probe") or []}
    if min(at.get(n, 0) for n in PROBES) + INTERVAL_S > now:
        return False
    run_all()
    return True


def probe_all(store: Store, now: float, only: str | None = None, run: Callable = subprocess.run,
              tmux=None, models: dict | None = None) -> list[dict]:
    models = PROBE_MODELS if models is None else models
    names = [only] if only in PROBES else list(PROBES)
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        results = list(pool.map(lambda n: {**probe(n, run=run, tmux=tmux, model=models.get(n) or ""), "at": now}, names))
    with store.tx() as tx:
        old = {r["name"]: r for r in (tx.kv_get("cli-probe") or [])}
        old.update({r["name"]: r for r in results})
        rows = [old[n] for n in PROBES if n in old]
        tx.kv_set("cli-probe", rows)
    return rows
