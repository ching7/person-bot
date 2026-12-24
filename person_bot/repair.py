"""探测失败后的自动修复：先复测排除偶发，再按固定配方修；配方修不了的交给 claude 只读诊断，给出原因和修复命令，
私聊本人确认（或在后台点）后才执行。每一次处理都记进 kv cli-repairs，后台「配置 → 模型与 CLI」能看到全部记录。

只有配方里写死的动作会不经确认就执行；模型给出的命令一律原样展示给本人，同意后才跑。"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable

from .ids import key
from .probe import PROBES
from .store import Store, Tx

log = logging.getLogger(__name__)

KV = "cli-repairs"
KV_REQUEST = "cli-repair-request"   # 后台手动要求诊断的 CLI，下一轮处理
FAILING = {"broken", "error", "timeout", "missing"}   # warn（身份异常）不算：能不能干活以回合为准
OPEN = {"pending", "manual", "approved", "running"}
COOLDOWN_S = 86400       # 同一故障修复失败或被拒绝后，这段时间内不再自动诊断（后台可手动再诊断）
KEEP = 100
CMD_TIMEOUT_S = 900
DIAG_TIMEOUT_S = 600
DM_LIMIT = 3000          # 私聊里放不下的修复命令不在私聊里确认，改到后台看全文
LOG_KEEP = 4000
VPN = "http://127.0.0.1:7897"   # 本机外网出口；服务进程自己不带代理
TUI_PKG = "@deepseek-harness-tui/dsh-tui"
# 诊断能用的工具：读文件、搜索和下面这些只读命令；dontAsk 模式下没列出的一律被拒（实测连 Read 也要显式放行）
DIAG_TOOLS = ["Read", "Grep", "Glob"] + [f"Bash({c}:*)" for c in (
    "ls", "cat", "head", "tail", "grep", "rg", "wc", "stat", "file", "which", "readlink", "ps", "lsof",
    "npm view", "npm ls", "pnpm ls", "dst doctor", "dst --version", "dst version", "dsh --version",
    "claude --version", "codex --version", "tmux -V", "tmux ls", "git --version")]
STATE_TEXT = {"fixed": "已修复", "failed": "修复失败", "pending": "等待确认", "manual": "需人工处理", "approved": "已同意，等待执行",
              "running": "执行中", "rejected": "已拒绝", "resolved": "已自行恢复"}
REPLY = re.compile(r"^\s*(同意|拒绝)\s*(R-?\d+)?\s*[。.！!]?\s*$", re.I)


class AlreadyDecided(Exception):
    pass


def _shell_env() -> dict:
    """修复命令的环境：服务进程的 PATH 不一定有 homebrew 和 ~/.local/bin。"""
    extra = ["/opt/homebrew/bin", str(Path("~/.local/bin").expanduser()), "/usr/local/bin"]
    return {**os.environ, "PATH": os.pathsep.join(extra + [os.environ.get("PATH", "/usr/bin:/bin")])}


# ---- 固定配方：返回要执行的命令；不适用返回 None。只放动作固定、适用条件能事先核对的 ----
def _dsh_tui_upgrade(row: dict, run: Callable) -> list[str] | None:
    """dsh 引擎升级后 TUI 插件不兼容：npm 上的最新 TUI 已声明支持当前引擎才升级，否则不适用（交给诊断和人工）。"""
    m = re.search(r"incompatible with dsh (\d[\w.\-]*)", row.get("detail") or "")
    if row.get("name") != "dsh" or not m:
        return None
    engine = m.group(1).rstrip(".:")
    p = run(["npm", "view", TUI_PKG, "version", "peerDependencies", "--json"], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=60, env={**_shell_env(), "HTTPS_PROXY": VPN, "HTTP_PROXY": VPN})
    if p.returncode != 0:
        return None
    try:
        info = json.loads(p.stdout)
        latest = info["version"]
        supported = {v.strip() for v in info["peerDependencies"]["@deepseek-ai/dsh-agent"].split("||")}
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if engine not in supported or latest in (row.get("version") or ""):
        return None
    proxy = f"HTTPS_PROXY={VPN} HTTP_PROXY={VPN}"
    return [f"{proxy} dst update", f"{proxy} npm i -g {TUI_PKG}@{latest}"]


RECIPES: list[tuple[str, Callable[[dict, Callable], list[str] | None]]] = [("升级 dsh-TUI", _dsh_tui_upgrade)]


def parse_plan(text: str) -> dict | None:
    """从诊断输出里取最后一个带 cause 的 JSON 对象；命令必须全是非空字符串。"""
    dec, plan = json.JSONDecoder(), None
    for m in re.finditer(r"\{", text or ""):
        try:
            obj, _ = dec.raw_decode(text, m.start())
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("cause"), str):
            plan = obj
    if plan is None:
        return None
    cmds = plan.get("commands") or []
    if not isinstance(cmds, list) or not all(isinstance(c, str) and c.strip() for c in cmds):
        return None
    return {"cause": plan["cause"].strip()[:1500], "commands": [c.strip() for c in cmds],
            "risk": str(plan.get("risk") or "").strip()[:800]}


def diagnose(row: dict, prompt_file: Path, run: Callable = subprocess.run, note: str = "") -> dict:
    """起一个 claude 只读诊断（dontAsk：需要审批的调用一律拒绝，改不了东西），返回 {cause, commands, risk}。"""
    fault = {k: row.get(k) for k in ("name", "use", "path", "version", "identity", "status", "detail")}
    prompt = prompt_file.read_text().replace("{fault}", json.dumps(fault, ensure_ascii=False, indent=2)) \
        .replace("{note}", note or "无")
    cwd = Path(tempfile.mkdtemp(prefix="pb-repair-"))
    try:
        p = run([str(Path(PROBES["claude"]["bin"]).expanduser()), "-p", prompt, "--permission-mode", "dontAsk",
                 "--no-session-persistence", "--allowedTools", *DIAG_TOOLS],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=DIAG_TIMEOUT_S, cwd=cwd,
                env={**_shell_env(), "npm_config_proxy": VPN, "npm_config_https_proxy": VPN})   # 只给 npm 配外网出口，不动 claude 自己的线路
    finally:
        shutil.rmtree(cwd, ignore_errors=True)
    if p.returncode != 0:
        raise RuntimeError(f"claude 退出码 {p.returncode}：{((p.stderr or p.stdout).strip().splitlines() or [''])[-1][:160]}")
    plan = parse_plan(p.stdout)
    if plan is None:
        raise RuntimeError("诊断没有给出可解析的结论")
    return plan


class Repairs:
    def __init__(self, store: Store, configs, outbox, probe: Callable[[str], list], *, prompt: Path,
                 run: Callable = subprocess.run, clock: Callable[[], float] = time.time):
        self.store, self.configs, self.outbox, self.probe = store, configs, outbox, probe
        self.prompt, self.run, self.clock = prompt, run, clock

    # ---- 记录 ----
    def history(self) -> list[dict]:
        with self.store.tx() as tx:
            return list(reversed(tx.kv_get(KV) or []))

    @staticmethod
    def _put(tx: Tx, rec: dict) -> None:
        rows = [r for r in tx.kv_get(KV) or [] if r["id"] != rec["id"]] + [rec]
        rows.sort(key=lambda r: r["seq"])
        tx.kv_set(KV, rows[-KEEP:])

    def _new(self, row: dict, **fields) -> dict:
        now = self.clock()
        with self.store.tx() as tx:
            seq = (tx.kv_get("cli-repair-seq") or 0) + 1
            tx.kv_set("cli-repair-seq", seq)
            rec = {"id": f"R-{seq:04d}", "seq": seq, "name": row["name"], "fault": row.get("detail") or row.get("status"),
                   "sig": _sig(row), "at": now, "how": "", "cause": "", "commands": [], "risk": "", "state": "fixed",
                   "log": "", "via": None, "decided_at": None, "done_at": None, **fields}
            if rec["state"] in ("fixed", "failed"):
                rec["done_at"] = now
            self._put(tx, rec)
            self._notify(tx, rec, now)
        log.info("CLI 修复 %s %s：%s（%s）", rec["id"], rec["name"], STATE_TEXT[rec["state"]], rec["how"])
        return rec

    # ---- 私聊本人 ----
    def _tell(self, tx: Tx, k: str, text: str, now: float, purpose: str = "notice") -> None:
        owner = self.configs.current().owner_open_id
        self.outbox.queue(tx, key=k, ticket_id=None, worker=None, channel=f"user:{owner}", purpose=purpose,
                          text=text, reply_to=None, now=now, limit=len(text))

    def _notify(self, tx: Tx, rec: dict, now: float) -> None:
        head = f"本机 CLI「{rec['name']}」探测失败（{rec['id']}）：{rec['fault']}"
        if rec["state"] == "pending":
            lines = [head, f"原因：{rec['cause']}", "拟执行："] + [f"{i}. {c}" for i, c in enumerate(rec["commands"], 1)]
            if rec["risk"]:
                lines.append(f"风险：{rec['risk']}")
            lines.append(f"回复「同意」执行，回复「拒绝」不处理（有多条待确认时带上编号，如「同意 {rec['id']}」）；也可以在后台「配置 → 模型与 CLI」处理。")
            text = "\n".join(lines)
            rec["dm"] = len(text) <= DM_LIMIT
            if not rec["dm"]:
                text = f"{head}\n原因：{rec['cause']}\n修复命令较长，请到后台「配置 → 模型与 CLI」查看全文并确认。"
            self._put(tx, rec)
            self._tell(tx, key("repair", rec["id"], "ask"), text, now, "attention")
        elif rec["state"] == "manual":
            self._tell(tx, key("repair", rec["id"], "ask"), f"{head}\n{rec['cause']}\n没有能自动执行的修复，需要你手动处理。",
                       now, "attention")
        elif rec["state"] == "fixed" and rec["commands"]:   # 复测通过的偶发故障只记历史，不打扰
            self._tell(tx, key("repair", rec["id"], "done"),
                       f"本机 CLI「{rec['name']}」探测失败，已自动修复（{rec['id']}，{rec['how']}）：{rec['fault']}", now)
        elif rec["state"] == "failed":
            self._tell(tx, key("repair", rec["id"], "done"),
                       f"{rec['id']} 执行后「{rec['name']}」仍然跑不通：{rec.get('after') or ''}\n执行记录见后台「配置 → 模型与 CLI」。", now)

    # ---- 确认：私聊回复与后台按钮共用，先到者生效 ----
    def decide(self, tx: Tx, rid: str, approve: bool, via: str, now: float) -> dict:
        rec = next((r for r in tx.kv_get(KV) or [] if r["id"] == rid), None)
        if rec is None:
            raise KeyError(rid)
        if rec["state"] != "pending":
            raise AlreadyDecided(STATE_TEXT[rec["state"]])
        rec.update(state="approved" if approve else "rejected", via=via, decided_at=now)
        if not approve:
            rec["done_at"] = now
        self._put(tx, rec)
        return rec

    def dm_reply(self, tx: Tx, trigger, config, now: float) -> tuple[str, str, list[str]] | None:
        """本人私聊回「同意 / 拒绝」；不是这种回复、或没有待确认的修复，返回 None 照常处理。"""
        if (trigger.source != "feishu" or trigger.actor_kind != "person" or trigger.chat_type != "p2p"
                or trigger.actor != config.owner_open_id):
            return None
        m = REPLY.match(trigger.text or "")
        if not m:
            return None
        recs = tx.kv_get(KV) or []
        waiting = [r for r in recs if r["state"] == "pending" and r.get("dm")]
        rid = m.group(2) and "R-" + m.group(2).upper().lstrip("R-").zfill(4)
        if rid is None:
            if not waiting:
                return None
            if len(waiting) > 1:
                ids = "、".join(r["id"] for r in waiting)
                return self._answer(tx, trigger, f"有 {len(waiting)} 条待确认的修复（{ids}），请带上编号，如「{m.group(1)} {waiting[-1]['id']}」。", now)
            rid = waiting[0]["id"]
        elif not any(r["id"] == rid for r in recs):
            return None
        target = next((r for r in recs if r["id"] == rid), None)
        if target and (trigger.at < target["at"] or not target.get("dm")):
            return "filtered", "消息早于修复请求或该请求只能在后台处理", []
        try:
            rec = self.decide(tx, rid, m.group(1) == "同意", "私聊", now)
        except AlreadyDecided as e:
            return self._answer(tx, trigger, f"{rid} 已处理过（{e}）。", now)
        return self._answer(tx, trigger, f"{rid} 开始执行，结果稍后告诉你。" if rec["state"] == "approved"
                            else f"{rid} 已拒绝，不处理。", now)

    def _answer(self, tx: Tx, trigger, text: str, now: float) -> tuple[str, str, list[str]]:
        self._tell(tx, key("notice", "repair", trigger.id), text, now)
        return "repair", text, []

    def request(self, name: str) -> None:
        """后台手动要求诊断：不受冷却限制；已有处理中的记录或当前探测正常时拒绝。"""
        with self.store.tx() as tx:
            row = next((r for r in tx.kv_get("cli-probe") or [] if r["name"] == name), None)
            if row is None or row["status"] not in FAILING:
                raise ValueError("这个 CLI 当前探测正常，不需要修复")
            busy = next((r for r in tx.kv_get(KV) or [] if r["name"] == name and r["state"] in OPEN), None)
            if busy:
                raise ValueError(f"已有处理中的修复 {busy['id']}（{STATE_TEXT[busy['state']]}）")
            tx.kv_set(KV_REQUEST, sorted({*(tx.kv_get(KV_REQUEST) or []), name}))

    # ---- 修复线程 ----
    def run_once(self, now: float) -> None:
        with self.store.tx() as tx:
            recs = tx.kv_get(KV) or []
            rows = {r["name"]: r for r in tx.kv_get("cli-probe") or []}
            forced = set(tx.kv_get(KV_REQUEST) or [])
            if forced:
                tx.kv_set(KV_REQUEST, [])
            for rec in recs:
                row = rows.get(rec["name"])
                if rec["state"] == "running":   # 只有本线程会执行：还标着执行中说明上次执行到一半服务重启了
                    rec.update(state="failed", done_at=now, after="执行中服务重启，结果未知")
                    self._put(tx, rec)
                    self._notify(tx, rec, now)
                elif rec["state"] in ("pending", "manual") and row and row["status"] not in FAILING and row["at"] > rec["at"]:
                    rec.update(state="resolved", done_at=now)
                    self._put(tx, rec)
        for rec in recs:
            if rec["state"] == "approved":
                self._apply(rec)
        for name, row in rows.items():
            mine = [r for r in recs if r["name"] == name]
            if row["status"] not in FAILING or any(r["state"] in OPEN for r in mine):
                continue
            if name not in forced:
                if mine and row["at"] <= (mine[-1].get("done_at") or mine[-1]["at"]):
                    continue   # 上次处理之后还没有新的探测结果
                if any(r["sig"] == _sig(row) and r["state"] in ("failed", "rejected") and now - r["at"] < COOLDOWN_S
                       for r in mine):
                    continue
            try:
                self._attempt(row)
            except Exception:   # 一个 CLI 的修复出错不影响其它
                log.exception("CLI %s 自动修复出错", name)

    def _reprobe(self, name: str) -> dict:
        return next(r for r in self.probe(name) if r["name"] == name)

    def _execute(self, commands: list[str]) -> tuple[bool, str]:
        out = []
        for cmd in commands:
            try:
                p = self.run(["/bin/zsh", "-c", cmd], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             timeout=CMD_TIMEOUT_S, env=_shell_env())
                rc, text = p.returncode, (p.stdout or "") + (p.stderr or "")
            except subprocess.TimeoutExpired:
                rc, text = -1, f"{CMD_TIMEOUT_S} 秒未结束，已终止"
            except OSError as e:
                rc, text = -1, str(e)
            out.append(f"$ {cmd}\n" + "\n".join(text.strip().splitlines()[-20:]) + f"\n[退出码 {rc}]")
            if rc != 0:
                return False, "\n".join(out)[-LOG_KEEP:]
        return True, "\n".join(out)[-LOG_KEEP:]

    def _attempt(self, row: dict) -> None:
        name = row["name"]
        fresh = self._reprobe(name)
        if fresh["status"] not in FAILING:
            self._new(row, how="复测", cause="复测通过，判断为偶发故障")
            return
        note = ""
        for title, recipe in RECIPES:
            try:
                cmds = recipe(fresh, self.run)
            except (OSError, subprocess.SubprocessError):
                cmds = None
            if not cmds:
                continue
            _, text = self._execute(cmds)
            after = self._reprobe(name)
            if after["status"] not in FAILING:
                self._new(fresh, how=f"配方：{title}", cause="命中固定配方", commands=cmds, log=text)
                return
            note = f"已按配方「{title}」执行过下列命令，仍未修好：\n{text}"
            fresh = after
            break
        if name == "claude":
            self._new(fresh, state="manual", how="诊断", cause="claude 自身跑不通，无法自动诊断。", log=note)
            return
        try:
            plan = diagnose(fresh, self.prompt, self.run, note)
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            self._new(fresh, state="manual", how="诊断", cause=f"自动诊断没有成功：{str(e)[:200]}", log=note)
            return
        self._new(fresh, state="pending" if plan["commands"] else "manual", how="诊断", log=note, **plan)

    def _apply(self, rec: dict) -> None:
        with self.store.tx() as tx:
            rec["state"] = "running"
            self._put(tx, rec)
        _, text = self._execute(rec["commands"])
        after = self._reprobe(rec["name"])
        ok = after["status"] not in FAILING
        now = self.clock()
        with self.store.tx() as tx:
            rec.update(state="fixed" if ok else "failed", done_at=now, after=after.get("detail") or "",
                       log=((rec.get("log") or "") + "\n" + text).strip()[-LOG_KEEP:])
            self._put(tx, rec)
            if ok:
                self._tell(tx, key("repair", rec["id"], "done"), f"{rec['id']} 已执行，「{rec['name']}」探测恢复正常。", now)
            else:
                self._notify(tx, rec, now)
        log.info("CLI 修复 %s %s：执行后%s", rec["id"], rec["name"], "恢复正常" if ok else "仍然失败")


def _sig(row: dict) -> str:
    return f"{row['name']}|{row.get('version')}|{row['status']}"
