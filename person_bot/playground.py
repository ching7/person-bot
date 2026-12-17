"""后台演练场：在网页上模拟某个群里的对话。复用收件、研判、工单和出站队列，只有出站不发飞书（正文留在库里由网页读）。

除了对话本身，还给出每条消息的「幕后」：router 怎么判的、开了哪张工单、worker 走了哪些步骤。
图片和文件存到 state/attachments/<消息 ID>/，和飞书附件走同一条路交给 worker，7 天后一起清理。
"""
from __future__ import annotations

import base64
import binascii
import mimetypes
import re
import secrets
from pathlib import Path

from .channels import Outcome
from .feishu.groups import active_groups
from .ids import short
from .model import ActorKind, Addressed, Trigger

MAX_FILES, MAX_FILE_BYTES, MAX_TOTAL_BYTES = 6, 10 * 1024 * 1024, 25 * 1024 * 1024
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
TITLE_LEN = 24
ROUTE_LABEL = {"accept": "接单", "attach": "送入已有工单", "ignore": "忽略", "stop": "停止工单", "unavailable": "研判失败"}


def _safe(name: str) -> str:
    name = Path(str(name or "")).name   # 去掉路径，不能写出附件目录
    return re.sub(r"[\s/\\:*?\"<>|]+", "_", name).strip("._")[:80] or "file"


class WebChannel:
    def owns(self, channel: str) -> bool:
        return channel.startswith('web:')

    def send(self, row: dict) -> Outcome:
        return Outcome('sent')  # 正文已保存在 outbox，网页从数据库读取


class Playground:
    def __init__(self, store, configs, intake, outbox, files_root: Path | None = None):
        self.store, self.configs, self.intake, self.outbox = store, configs, intake, outbox
        self.files_root = Path(files_root) if files_root else None
        self.views = None   # Views：工单概况和等本人处理的事（启动时接上；没有也能用，只是没有幕后信息）

    @staticmethod
    def _valid(session):
        return isinstance(session, str) and bool(re.fullmatch(r'[0-9a-f]{32}', session))

    # ---- 发消息 ----
    def _decode(self, files) -> tuple[list[tuple[str, bytes]], str | None]:
        if not files:
            return [], None
        if self.files_root is None:
            return [], '这里不能发附件'
        if not isinstance(files, list) or len(files) > MAX_FILES:
            return [], f'一次最多发 {MAX_FILES} 个附件'
        out, total, used = [], 0, set()
        for f in files:
            try:
                data = base64.b64decode(str(f.get('data') or ''), validate=True)
            except (binascii.Error, ValueError, AttributeError):
                return [], '附件内容无法读取'
            if not data:
                return [], '附件是空的'
            if len(data) > MAX_FILE_BYTES:
                return [], f'单个附件不能超过 {MAX_FILE_BYTES // 1024 // 1024} MB'
            total += len(data)
            name, n = _safe(f.get('name')), 1
            stem, dot, ext = name.rpartition('.')
            while name in used:   # 同名的（比如连着粘贴两张截图）加序号
                n += 1
                name = f'{stem}-{n}.{ext}' if dot else f'{name}-{n}'
            used.add(name)
            out.append((name, data))
        if total > MAX_TOTAL_BYTES:
            return [], f'附件合计不能超过 {MAX_TOTAL_BYTES // 1024 // 1024} MB'
        return out, None

    def send(self, body, now):
        text = body.get('text') or ''
        files, err = self._decode(body.get('files'))
        if err:
            return 400, {'error': err}
        if not isinstance(text, str) or len(text) > 12000 or not (text.strip() or files):
            return 400, {'error': '请输入不超过 12000 字的消息，或附上图片、文件'}
        session = body.get('session') or secrets.token_hex(16)
        if not self._valid(session):
            return 400, {'error': '会话无效'}
        chat = body.get('chat_id')
        if chat and chat not in dict(active_groups(self.store)):
            return 400, {'error': '请选择机器人当前所在的群'}
        with self.store.tx() as tx:
            exists = tx.kv_get('playground:' + session)
            if body.get('session') and not exists:
                return 404, {'error': '会话不存在'}
            if exists and chat and chat != exists.get('chat_id'):
                return 400, {'error': '当前对话已绑定群聊，请新建对话后切换'}
            if not exists:
                exists = {'created_at': now, 'chat_id': chat}
                tx.kv_set('playground:' + session, exists)
            chat = exists.get('chat_id')
        ident = secrets.token_hex(16)
        meta = {}
        if files:
            folder = self.files_root / ident
            folder.mkdir(parents=True, exist_ok=True)
            for name, data in files:
                (folder / name).write_bytes(data)
            meta['attachments'] = [{'kind': 'image' if name.lower().endswith(IMAGE_EXT) else 'file', 'name': name}
                                   for name, _ in files]
        shown = text.strip() or '（见附件）'
        trigger = Trigger(ident, 'web', ident, ('web:' + session,), self.configs.current().owner_open_id,
                          ActorKind.person, Addressed.mention_bot if chat else Addressed.direct,
                          chat or 'web:' + session, 'group' if chat else None, now, shown, meta)
        result = self.intake.receive(trigger, now)
        return 200, {'session': session, 'trigger_id': ident, 'status': result}

    def file(self, session, trigger_id, name):
        """对话里的附件原件（给网页显示缩略图、点开看）。只认属于这个会话的消息。"""
        if not self._valid(session) or not self._valid(trigger_id) or self.files_root is None:
            return 400, {'error': '参数无效'}
        with self.store.tx() as tx:
            row = tx.get('trigger', trigger_id)
        if not row or 'web:' + session not in row.get('threads', []):
            return 404, {'error': '附件不存在'}
        path = self.files_root / trigger_id / _safe(name)
        if not path.is_file():
            return 404, {'error': '附件已过期清理'}
        return 200, (path.read_bytes(), mimetypes.guess_type(path.name)[0] or 'application/octet-stream')

    # ---- 读对话 ----
    def read(self, session):
        if not self._valid(session):
            return 400, {'error': '会话无效'}
        thread = 'web:' + session
        with self.store.tx() as tx:
            conversation = tx.kv_get('playground:' + session)
            if not conversation:
                return 404, {'error': '会话不存在'}
            triggers = [r for r in tx.select('trigger', order='at') if thread in r.get('threads', [])]
            cards = {r['trigger_id']: r for r in tx.select('card') if r['channel'] == thread}
            outgoing = tx.select('outbox', 'channel=?', (thread,), order='seq')
            decisions = [d for d in tx.select('decision', order='at') if d.get('thread') == thread]
            row = tx.get('thread', thread) or {}
            names = tx.kv_get('feishu-chat-names') or {}
        waiting = set(row.get('pending') or [])
        judging = set((row.get('evaluating') or {}).get('trigger_ids') or [])
        route = {}
        for d in decisions:   # 同一条消息可能被判多次（重新研判），以最后一次为准
            for t in d.get('trigger_ids') or []:
                route[t] = {'state': d['kind'], 'label': ROUTE_LABEL.get(d['kind'], d['kind']), 'reason': d.get('reason') or '',
                            'seconds': d.get('router_seconds'), 'category': d.get('category'), 'ticket_id': d.get('ticket_id')}
        messages, ticket_ids = [], set()
        for r in triggers:
            c = cards.get(r['id'])
            how = route.get(r['id']) or ({'state': 'evaluating', 'label': '研判中'} if r['id'] in judging
                                         else {'state': 'queued', 'label': '等待研判'} if r['id'] in waiting else None)
            tid = (how or {}).get('ticket_id') or (c or {}).get('ticket_id')
            if tid:
                ticket_ids.add(tid)
            files = [{'name': a['name'], 'image': a.get('kind') == 'image'}
                     for a in (r.get('meta') or {}).get('attachments') or [] if a.get('name')]
            messages.append({'id': r['id'], 'role': 'user', 'text': r.get('text') or '', 'at': r['at'], 'files': files,
                             'route': how, 'ticket_id': tid})
            if c:
                messages.append({'id': 'card:' + r['id'], 'role': 'assistant', 'text': c.get('answer') or '',
                                 'ack': c.get('ack'), 'steps': c.get('steps') or [], 'note': c.get('note'),
                                 'phase': c['phase'], 'at': c['started_at'], 'ended_at': c.get('ended_at'),
                                 'ticket_id': c.get('ticket_id'), 'trigger_id': r['id']})
        for r in outgoing:
            if r.get('ticket_id'):
                ticket_ids.add(r['ticket_id'])
            messages.append({'id': r['key'], 'role': 'assistant', 'text': r['text'], 'steps': [],
                             'phase': 'done', 'purpose': r['purpose'], 'at': r['at'], 'ticket_id': r.get('ticket_id')})
        messages.sort(key=lambda x: x['at'])
        extra = self.views.for_tickets(ticket_ids) if self.views is not None and ticket_ids else {'tickets': {}, 'pending': []}
        chat = conversation.get('chat_id')
        return 200, {'messages': messages, 'chat_id': chat, 'chat_name': names.get(chat) or chat,
                     'title': conversation.get('title') or self._title(triggers), **extra}

    @staticmethod
    def _title(triggers) -> str:
        first = next((r.get('text') or '' for r in triggers), '')
        first = ' '.join(first.split())
        return (first[:TITLE_LEN] + '…' if len(first) > TITLE_LEN else first) or '新对话'

    # ---- 会话列表 ----
    def sessions(self):
        with self.store.tx() as tx:
            rows = tx.db.execute("SELECT k FROM kv WHERE k LIKE 'playground:%'").fetchall()
            names = tx.kv_get('feishu-chat-names') or {}
            found = {}
            for (k,) in rows:
                sid = k.partition(':')[2]
                if self._valid(sid):
                    found[sid] = tx.kv_get(k) or {}
            by_thread: dict[str, list] = {}
            for r in tx.select('trigger', order='at') if found else []:
                if r.get('source') != 'web':
                    continue
                for th in r.get('threads', []):
                    by_thread.setdefault(th, []).append(r)
        out = []
        for sid, conv in found.items():
            ts = by_thread.get('web:' + sid, [])
            out.append({'id': sid, 'title': conv.get('title') or self._title(ts), 'chat_id': conv.get('chat_id'),
                        'chat_name': names.get(conv.get('chat_id')) or conv.get('chat_id') or '',
                        'created_at': conv.get('created_at'), 'last_at': ts[-1]['at'] if ts else conv.get('created_at'),
                        'count': len(ts)})
        out.sort(key=lambda s: -(s['last_at'] or 0))
        return 200, {'sessions': out}

    def rename(self, body):
        session, title = body.get('session'), ' '.join(str(body.get('title') or '').split())
        if not self._valid(session) or not title or len(title) > 60:
            return 400, {'error': '名称要在 1 到 60 个字之间'}
        with self.store.tx() as tx:
            conv = tx.kv_get('playground:' + session)
            if not conv:
                return 404, {'error': '会话不存在'}
            tx.kv_set('playground:' + session, {**conv, 'title': title})
        return 200, {'ok': True}

    def delete(self, body):
        """从列表里删掉这段对话。已经开出的工单不受影响，仍在「工单」页。"""
        session = body.get('session')
        if not self._valid(session):
            return 400, {'error': '会话无效'}
        with self.store.tx() as tx:
            if not tx.kv_get('playground:' + session):
                return 404, {'error': '会话不存在'}
            tx.db.execute("DELETE FROM kv WHERE k=?", ('playground:' + session,))
        return 200, {'ok': True}

    def groups(self):
        with self.store.tx() as tx:
            names = tx.kv_get('feishu-chat-names') or {}
        return 200, {'groups': [{'id': c, 'name': names.get(c) or c} for c, _ in active_groups(self.store)]}

    def share(self, body, now):
        session, answer_id, chat = body.get('session'), body.get('answer_id'), body.get('chat_id')
        if not self._valid(session) or not isinstance(answer_id, str):
            return 400, {'error': '会话或回复无效'}
        if chat not in dict(active_groups(self.store)):
            return 400, {'error': '请选择机器人当前所在的群'}
        thread = 'web:' + session
        with self.store.tx() as tx:
            if not tx.kv_get('playground:' + session):
                return 404, {'error': '会话不存在'}
            if answer_id.startswith('card:'):
                row = tx.get('card', answer_id[5:])
                text = row.get('answer') if row and row.get('phase') == 'done' else None
            else:
                row = tx.get('outbox', answer_id)
                text = row.get('text') if row and row.get('purpose') in ('answer', 'result') else None
            if not row or row.get('channel') != thread or not text:
                return 404, {'error': '回复不存在或尚未完成'}
            send_key = secrets.token_hex(16)
            self.outbox.queue(tx, key=send_key, ticket_id=None, worker=None, channel=chat, purpose='result',
                              text=text, reply_to=None, now=now, limit=len(text))
            tx.kv_set('playground-share:' + send_key, session)
        return 200, {'key': send_key}

    def share_status(self, session, send_key):
        if not self._valid(session) or not self._valid(send_key):
            return 400, {'error': '参数无效'}
        with self.store.tx() as tx:
            row = tx.get('outbox', send_key)
            if not row or tx.kv_get('playground-share:' + send_key) != session:
                return 404, {'error': '发送记录不存在'}
            return 200, {'state': row['state'], 'error': row.get('error')}
