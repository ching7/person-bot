"""后台演练场：复用收件、工单和出站队列。"""
from __future__ import annotations

import re
import secrets

from .channels import Outcome
from .feishu.groups import active_groups
from .model import ActorKind, Addressed, Trigger


class WebChannel:
    def owns(self, channel: str) -> bool:
        return channel.startswith('web:')

    def send(self, row: dict) -> Outcome:
        return Outcome('sent')  # 正文已保存在 outbox，网页从数据库读取


class Playground:
    def __init__(self, store, configs, intake, outbox):
        self.store, self.configs, self.intake, self.outbox = store, configs, intake, outbox

    @staticmethod
    def _valid(session):
        return isinstance(session, str) and bool(re.fullmatch(r'[0-9a-f]{32}', session))

    def send(self, body, now):
        text = body.get('text')
        if not isinstance(text, str) or not text.strip() or len(text) > 12000:
            return 400, {'error': '请输入不超过 12000 字的消息'}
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
        trigger = Trigger(ident, 'web', ident, ('web:' + session,), self.configs.current().owner_open_id,
                          ActorKind.person, Addressed.mention_bot if chat else Addressed.direct,
                          chat or 'web:' + session, 'group' if chat else None, now, text.strip(), {})
        result = self.intake.receive(trigger, now)
        return 200, {'session': session, 'trigger_id': ident, 'status': result}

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
        messages = []
        for r in triggers:
            messages.append({'id': r['id'], 'role': 'user', 'text': r.get('text') or '', 'at': r['at']})
            c = cards.get(r['id'])
            if c:
                messages.append({'id': 'card:' + r['id'], 'role': 'assistant', 'text': c.get('answer') or '',
                                 'ack': c.get('ack'), 'steps': c.get('steps'), 'note': c.get('note'),
                                 'phase': c['phase'], 'at': c['started_at']})
        for r in outgoing:
            messages.append({'id': r['key'], 'role': 'assistant', 'text': r['text'],
                             'phase': 'done', 'purpose': r['purpose'], 'at': r['at']})
        messages.sort(key=lambda x: x['at'])
        return 200, {'messages': messages, 'chat_id': conversation.get('chat_id')}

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
