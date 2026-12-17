"""群聊附件交给 worker：按消息里记下的附件标识，用机器人身份下载到 state/attachments/<消息 ID>/。

在执行器拉起 worker、投递后续消息时调用，不在数据库事务里联网。上线前收到的消息没有附件标识，
按消息 ID 回飞书查一次原始内容（结果记在 kv，下次不再查）。附件与正文一样，7 天后清理。
"""
from __future__ import annotations

import logging
import re
import shutil
import time
from pathlib import Path

from ..store import Store
from .translate import LABEL, attachments_of

log = logging.getLogger(__name__)

MAX_BYTES = 50 * 1024 * 1024
KEEP_S = 7 * 86400
MAGIC = ((b"\xff\xd8\xff", ".jpg"), (b"\x89PNG", ".png"), (b"GIF8", ".gif"), (b"RIFF", ".webp"))


def _safe(name: str) -> str:
    name = Path(name).name                       # 去掉路径，不能写出附件目录
    return re.sub(r"[\s/\\:*?\"<>|]+", "_", name).strip("._") or "file"


class Attachments:
    def __init__(self, store: Store, api, root: Path):
        self.store, self.api, self.root = store, api, Path(root)
        self._errors: dict[str, list[str]] = {}

    def _list(self, trigger_id: str) -> tuple[str | None, list[dict]]:
        with self.store.tx() as tx:
            row = tx.get("trigger", trigger_id)
            cached = tx.kv_get(f"attachments:{row['source_ref']}") if row else None
        if not row or row.get("source") != "feishu":
            return None, []
        mid, meta = row["source_ref"], row.get("meta") or {}
        if "attachments" in meta:
            return mid, meta["attachments"]
        if cached is not None:
            return mid, cached
        if meta.get("message_type") not in (*LABEL, "post"):
            return mid, []
        try:  # 上线前的消息：回飞书查原始内容
            msg = self.api.get_message(mid) or {}
            found = attachments_of(msg.get("msg_type") or meta.get("message_type"), (msg.get("body") or {}).get("content"))
        except Exception as e:
            log.info("查消息 %s 的附件失败：%s", mid, e)
            return mid, []
        with self.store.tx() as tx:
            tx.kv_set(f"attachments:{mid}", found)
        return mid, found

    def local(self, trigger_id: str) -> list[Path]:
        """下载（已有就复用）并返回本地路径；失败的记下原因，供 describe 说明。"""
        with self.store.tx() as tx:
            row = tx.get("trigger", trigger_id)
        if row and row.get("source") == "web":   # 演练场发的附件上传时就存在本地了
            folder = self.root / row["source_ref"]
            self._errors[trigger_id] = []
            return sorted(p for p in folder.iterdir() if p.is_file()) if folder.is_dir() else []
        mid, items = self._list(trigger_id)
        paths, errors = [], []
        for att in items:
            folder = self.root / mid
            kind = "image" if att["kind"] == "image" else "file"
            existing = sorted(folder.glob(f"{_safe(att['key'])}.*")) if kind == "image" else []
            target = existing[0] if existing else folder / (_safe(att["name"]) if att.get("name") else _safe(att["key"]))
            if target.exists():
                paths.append(target)
                continue
            try:
                data = self.api.download_resource(mid, att["key"], kind)
                if len(data) > MAX_BYTES:
                    raise ValueError(f"超过 {MAX_BYTES // 1024 // 1024}MB，未下载")
                if kind == "image":
                    target = folder / (_safe(att["key"]) + next((ext for sig, ext in MAGIC if data.startswith(sig)), ".img"))
                folder.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                paths.append(target)
            except Exception as e:
                errors.append(f"{LABEL.get(att['kind'], att['kind'])}（下载失败：{e}）")
        self._errors[trigger_id] = errors
        return paths

    def describe(self, trigger_id: str) -> str:
        """给 worker 看的附件说明：每个附件一行本地路径；没有附件返回空串。"""
        paths = self.local(trigger_id)
        lines = [f"- {'图片' if p.suffix in ('.jpg', '.png', '.gif', '.webp', '.img') else '文件'}：{p}" for p in paths]
        lines += [f"- {e}" for e in self._errors.get(trigger_id, [])]
        return "\n".join(lines)


def purge_attachments(root: Path, now: float | None = None) -> int:
    """删除 7 天前的附件目录（和消息正文的保留期一致）。"""
    now = time.time() if now is None else now
    root = Path(root)
    n = 0
    for d in root.iterdir() if root.is_dir() else []:
        if d.is_dir() and now - d.stat().st_mtime > KEEP_S:
            shutil.rmtree(d, ignore_errors=True)
            n += 1
    return n
