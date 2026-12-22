"""worker 交付文件（pb file）：机器人身份把文件回复到工单的原话题，并在本人云空间按会话 ID 分组留档。

可以直接发的条件：文件在本工单的工作目录里（本工单产出或修改的）、发往工单的原话题、没扫出敏感内容、不超过 20 MB。
其余情况退回，让 worker 用 `pb report --owner-todo` 交给本人决定。
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
from pathlib import Path

from .ids import key, short
from .model import Ticket
from .store import is_paused

log = logging.getLogger(__name__)

MAX_BYTES = 20 * 1024 * 1024
SCAN_BYTES = 2 * 1024 * 1024
ARCHIVE_ROOT_NAME = "机器人对话文件"
# 起步清单，会有漏报，不能当成安全保证。命中后不发文件，交给本人决定。
SENSITIVE = [
    ("私钥", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("口令或密钥赋值", re.compile(
        r"(?i)\b\w*(?:pass(?:word|wd)?|pwd|secret|access[_-]?key|api[_-]?key|token|_sk|_ak)\w*"
        r"\s*[=:]\s*[\"']?(?!<|\$|\{|\*{3}|x{3,}|your|example|changeme|none|null|true|false)[^\s\"'<>{}$]{6,}")),
    ("Cookie", re.compile(r"(?i)\bcookie\s*[=:]\s*[\"']?[^\s\"']{20,}")),
    ("连接串里的口令", re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/:@<>{}$]{4,}@")),
]
RELEASE_OPTIONS = ("放行，发给对方", "不发")
HELD_NOTE = ("文件已拦下并转给林晓决定（已私聊她，后台也有），不要重试，不要换别的办法发，也不用再报 --owner-todo。"
             "照常 pb report ready，结果里写明「文件待林晓确认后发出」。她放行后程序会自动把链接发到本话题。")


class Refused(ValueError):
    """这个文件不存在或是空的，发不了。"""


def scan(path: Path) -> str | None:
    """文本文件里有没有疑似敏感内容：返回命中的类别，没有或不是文本返回 None。"""
    data = path.read_bytes()[:SCAN_BYTES]
    if b"\0" in data:
        return None
    text = data.decode("utf-8", errors="ignore")
    return next((name for name, pattern in SENSITIVE if pattern.search(text)), None)


class Archive:
    """本人云空间的「机器人对话文件/<群名>/」：用本人身份的 lark-cli 上传。目录 token 记在 state/bot-files.json。"""

    def __init__(self, state: Path, run=subprocess.run):
        self.path, self.run = Path(state) / "bot-files.json", run
        self._lock = threading.Lock()

    def _cli(self, args: list[str], cwd: str | None = None, group: str = "drive") -> dict:
        env = os.environ | {"LARK_CLI_NO_PROXY": "1"}
        r = self.run(["lark-cli", group, *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=120)
        out = r.stdout or ""
        try:
            return json.loads(out[out.index("{"):])
        except ValueError:
            raise RuntimeError((r.stderr or out or "lark-cli 没有输出").strip()[:200])

    def _folder(self, reg: dict, name: str, chat_id: str | None) -> str:
        if not reg.get("root"):
            reg["root"] = self._token(self._cli(["+create-folder", "--name", ARCHIVE_ROOT_NAME]))
        # 旧 folders 按群名索引，无法证明历史授权归属。保留原记录，不复用旧目录。
        folders = reg.setdefault("by_chat", {})
        scope = f"group:{chat_id}" if chat_id else "private"
        if scope not in folders:
            folders[scope] = self._token(self._cli(["+create-folder", "--name", name, "--folder-token", reg["root"]]))
        return folders[scope]

    @staticmethod
    def _token(resp: dict) -> str:
        data = resp.get("data") or {}
        token = data.get("token") or data.get("folder_token") or data.get("file_token")
        if not token:
            raise RuntimeError(json.dumps(resp, ensure_ascii=False)[:200])
        return token

    def _grant(self, reg: dict, folder: str, chat_id: str) -> None:
        """把群加为文件夹的阅读协作者（静默，不发通知）：里面的文件自动继承，群成员都能看。每个文件夹只做一次。
        2026-12-16 实测：member_type=openchat 可用，文件夹授权会被新文件继承。"""
        granted = reg.setdefault("granted", {})
        if granted.get(folder) == chat_id:
            return
        resp = self._cli(["POST", f"/open-apis/drive/v1/permissions/{folder}/members",
                          "--params", json.dumps({"type": "folder", "need_notification": False}),
                          "--data", json.dumps({"member_type": "openchat", "member_id": chat_id, "perm": "view"})],
                         group="api")
        if resp.get("code") != 0:
            raise RuntimeError("给群授权失败：" + json.dumps(resp, ensure_ascii=False)[:160])
        granted[folder] = chat_id

    def put(self, file: Path, chat: str, chat_id: str | None = None) -> dict:
        """上传一份到对应群的文件夹，返回 {token, url}。给了群 chat_id 时文件夹对该群成员可读；私聊的留档仅本人可见。
        授权失败不影响上传（只是群成员打不开链接，会记日志）。"""
        name = re.sub(r"[/\\\n\r]", " ", chat).strip()[:80] or "未知会话"
        with self._lock:
            reg = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
            folder = self._folder(reg, name, chat_id)
            if chat_id:
                try:
                    self._grant(reg, folder, chat_id)
                except Exception as e:
                    log.warning("留档文件夹「%s」给群授权失败：%s", name, str(e)[:160])
            self.path.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
        resp = self._cli(["+upload", "--file", f"./{file.name}", "--folder-token", folder], cwd=str(file.parent))
        token = self._token(resp)
        return {"token": token, "url": (resp.get("data") or {}).get("url") or ""}

    def grant_user(self, token: str, open_id: str) -> None:
        """私聊工单：把文件单独授权给对方阅读（静默）。"""
        resp = self._cli(["POST", f"/open-apis/drive/v1/permissions/{token}/members",
                          "--params", json.dumps({"type": "file", "need_notification": False}),
                          "--data", json.dumps({"member_type": "openid", "member_id": open_id, "perm": "view"})],
                         group="api")
        if resp.get("code") != 0:
            raise RuntimeError("给对方授权失败：" + json.dumps(resp, ensure_ascii=False)[:160])


class FileDelivery:
    """默认交付方式：传到本人云空间对应群的文件夹（该群成员可读），在原话题里发链接。云空间不可用时退回发文件消息。"""

    def __init__(self, store, tickets, api, archive: Archive | None = None, outbox=None):
        self.store, self.tickets, self.api, self.archive = store, tickets, api, archive
        self.outbox = outbox if outbox is not None else getattr(tickets, "outbox", None)

    def _resolve(self, t: Ticket, raw: str) -> tuple[Path, list[Path]]:
        a = t.assignments[-1] if t.assignments else None
        roots = [Path(p).expanduser().resolve() for p in (a.workdir if a else None, t.directory) if p]
        path = Path(raw).expanduser()
        path = (path if path.is_absolute() else (roots[0] / path if roots else path)).resolve()
        if not path.is_file():
            raise Refused(f"找不到文件：{raw}")
        if path.stat().st_size == 0:
            raise Refused("文件是空的")
        return path, roots

    @staticmethod
    def _hold_reason(path: Path, roots: list[Path]) -> str | None:
        """要本人决定才能发的原因；可以直接发时返回 None。"""
        if not any(path == r or r in path.parents for r in roots):
            return "不在本工单的工作目录里（不是本工单产出的文件）"
        size = path.stat().st_size
        if size > MAX_BYTES:
            return f"文件 {size // 1024 // 1024} MB，超过 20 MB"
        hit = scan(path)
        return f"疑似含敏感内容（{hit}）" if hit else None

    def deliver(self, t: Ticket, body: dict, now: float) -> tuple[int, dict]:
        channel = t.channels[0] if t.channels else ""
        if not channel.startswith("oc_") or ":" not in channel:
            return 400, {"error": "这张工单不在飞书会话里，发不了文件。把内容写进结果，或用 --owner-todo 交给林晓。"}
        try:
            path, roots = self._resolve(t, str(body.get("path") or ""))
        except Refused as e:
            return 400, {"error": str(e)}
        reason = self._hold_reason(path, roots)
        if reason:  # 程序直接转给本人，带两个选项；本人放行后由程序发出，不再经过 worker
            with self.store.tx() as tx:
                who = self.tickets.requester_name(tx, t)
                self.tickets.add_owner_todo(
                    tx, self.tickets.load(tx, t.id), f"要发给{who}的文件 {path.name} 被拦下：{reason}。是否放行？", now,
                    options=RELEASE_OPTIONS, action={"type": "file", "path": str(path), "name": path.name})
                self.tickets.event(tx, t, "file", now, "worker", sent=False, name=path.name, held=reason[:40])
            return 202, {"ok": True, "held": True, "note": HELD_NOTE}
        return self._publish(t, path, now, "worker")

    def _publish(self, t: Ticket, path: Path, now: float, actor: str, release: str | None = None) -> tuple[int, dict]:
        send_key = key("file", t.id, path.name, release or repr(now))
        channel = t.channels[0]
        chat_id, _, root = channel.partition(":")
        with self.store.tx() as tx:
            if is_paused(tx):
                return 409, {"error": "已暂停处理，未发送文件"}
            chat = self.tickets.chat_name(tx, t) or chat_id
            group = (tx.get("trigger", t.mandate.trigger_id) or {}).get("chat_type") == "group"
            owner = self.tickets.configs.current().owner_open_id
        url, error = None, None
        if self.archive is not None:
            try:
                up = self.archive.put(path, chat, chat_id if group else None)
                url = up["url"]
                if not group and t.mandate.actor and t.mandate.actor != owner:
                    self.archive.grant_user(up["token"], t.mandate.actor)
            except Exception as e:
                error = str(e)[:120]
                log.warning("工单 %s 的文件传云文档失败：%s", short(t.id, t.seq), error)
        if url:
            text = f"文件 {path.name}：{url}"
            with self.store.tx() as tx:
                self.outbox.queue(tx, key=send_key, ticket_id=None, worker=None,
                                  channel=channel, purpose="notice", text=text, reply_to=None, now=now,
                                  limit=len(text))
                if release:
                    jobs = tx.kv_get("file-releases") or []
                    for job in jobs:
                        if job["todo_id"] == release:
                            job["outbox_key"] = send_key
                    tx.kv_set("file-releases", jobs)
                self.tickets.event(tx, t, "file", now, actor, queued=True, name=path.name, bytes=path.stat().st_size,
                                   to="云文档链接", grant_error=error)
            return 200, {"ok": True, "queued": path.name, "url": url,
                         "note": "文件已传到云文档，原话题的链接已排队发送。结果里不用再贴链接，也不要让人转发。"}
        # 云文档不可用：退回发文件消息，保证对方拿得到
        with self.store.tx() as tx:
            if is_paused(tx):
                return 409, {"error": "已暂停处理，未发送文件"}
        sent = self.api.send_file(root, path, uuid=send_key)
        with self.store.tx() as tx:
            if sent.ok and sent.message_id:
                tx.kv_set(f"feishu-reply-thread:{sent.message_id}", channel)
            self.tickets.event(tx, t, "file", now, actor, sent=sent.ok, name=path.name, to="文件消息",
                               archive_error=error, error=None if sent.ok else f"{sent.code} {sent.msg}"[:80])
        if not sent.ok:
            return 502, {"error": f"云文档和文件消息都没发出去（{error}；{sent.code} {sent.msg}）。"
                                  "稍后重试一次，仍不行就用 --owner-todo 交给林晓。"}
        return 200, {"ok": True, "sent": path.name, "note": "云文档暂时不可用，文件已作为消息发到原话题。"}

    def run_once(self, now: float) -> int:
        """处理本人已放行的文件（Tickets.finish_owner_todo 记在 kv 的 file-releases 里）：上传、发链接。"""
        with self.store.tx() as tx:
            queue = tx.kv_get("file-releases") or []
        processed = 0
        for job in queue:
            path = Path(job["path"])
            with self.store.tx() as tx:
                if is_paused(tx):
                    break
                t = self.tickets.load(tx, job["ticket_id"])
                if job.get("outbox_key"):
                    receipt = tx.get("outbox", job["outbox_key"])
                    if not receipt or receipt["state"] == "pending":
                        continue
                    ok = receipt["state"] == "sent"
                    code, out = (200, {}) if ok else (502, {"error": "链接未送达"})
                    self.tickets.event(tx, t, "file", now, "owner", sent=ok, name=path.name, to="云文档链接")
                else:
                    code = None
            if code is None:
                code, out = (self._publish(t, path, now, "owner", job["todo_id"]) if path.is_file()
                             else (404, {"error": f"文件已不在原处：{path.name}"}))
                if code == 409:
                    break
                if out.get("queued"):
                    processed += 1
                    continue
            # 单项完成后再出队。发送途中中断不会清掉其他文件，也不会覆盖并发放行的记录。
            with self.store.tx() as tx:
                jobs = [x for x in tx.kv_get("file-releases") or [] if x["todo_id"] != job["todo_id"]]
                tx.kv_set("file-releases", jobs)
                if code == 200:
                    self.tickets.settle_after_owner(tx, t.id, now)
                else:
                    text = f"{short(t.id, t.seq)} 的文件 {path.name} 放行后没发出去：{out.get('error')}"
                    self.outbox.queue(tx, key=key("file-release-fail", job["todo_id"]), ticket_id=None,
                                      worker=None, channel=f"user:{self.tickets.configs.current().owner_open_id}",
                                      purpose="notice", text=text, reply_to=None, now=now, limit=len(text))
            processed += 1
        return processed
