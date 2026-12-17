from tests.test_views import env, NOW
from person_bot.playground import Playground, WebChannel
from person_bot.model import Report, ReportState


def test_message_uses_real_intake_and_web_card(env):
    p = Playground(env.store, env.configs, env.intake, env.outbox)
    code, data = p.send({'text': '请查一下'}, NOW)
    assert code == 200
    thread = 'web:' + data['session']
    with env.store.tx() as tx:
        trigger = tx.get('trigger', data['trigger_id'])
        assert trigger['source'] == 'web' and trigger['threads'] == [thread]
        assert data['trigger_id'] in tx.get('thread', thread)['pending']
    assert p.read(data['session'])[1]['messages'][0]['text'] == '请查一下'


def test_share_requires_real_answer_and_active_group(env):
    p = Playground(env.store, env.configs, env.intake, env.outbox)
    _, d = p.send({'text': '问题'}, NOW)
    assert p.share({'session': d['session'], 'answer_id': 'invalid', 'chat_id': 'oc_g'}, NOW)[0] == 404
    with env.store.tx() as tx:
        env.outbox.queue(tx, key='answer1', ticket_id=None, worker=None, channel='web:' + d['session'],
                         purpose='result', text='答案', reply_to=None, now=NOW, limit=100)
    assert p.share({'session': d['session'], 'answer_id': 'answer1', 'chat_id': 'oc_p'}, NOW)[0] == 400
    code, data = p.share({'session': d['session'], 'answer_id': 'answer1', 'chat_id': 'oc_g'}, NOW)
    assert code == 200
    with env.store.tx() as tx:
        row = tx.get('outbox', data['key'])
        assert row['channel'] == 'oc_g' and row['text'] == '答案' and row['state'] == 'pending'


def test_web_channel_only_claims_web():
    c = WebChannel()
    assert c.owns('web:abc') and not c.owns('oc_group')
    assert c.send({}).state == 'sent'


def test_real_router_worker_card_and_followup(env):
    from person_bot.cards import Cards
    from person_bot.router.commands import RouterCommands
    cards = Cards(env.store, env.effects, env.outbox)
    env.tickets.cards = env.evals.cards = cards
    p = Playground(env.store, env.configs, env.intake, env.outbox)
    _, d = p.send({'text': '请查一下'}, NOW)
    batch = env.evals.start_thread('web:' + d['session'], NOW + 1)
    env.evals.mark_delivered(batch.eval_id, NOW + 2)
    [result] = env.evals.decide(batch.eval_id, [{'trigger_id': d['trigger_id'], 'kind': 'accept',
        'worker': 'qa', 'title': '查询', 'ack': '正在查', 'reason': '请求'}], NOW + 3)
    assert result['ok']
    ticket = result['ticket_id']
    with env.store.tx() as tx:
        assert cards.answer(tx, ticket, '完整回答', NOW + 4)
        assert not tx.select('effect', "kind='card'")
    env.tickets.report(ticket, Report(ReportState.ready, '完整回答', NOW + 5), NOW + 5)
    router = RouterCommands(env.store, env.configs, env.evals, env.tickets, env.outbox, cards=cards)
    assert router.cmd_reply({'ticket_id': ticket, 'purpose': 'result', 'text': '简要回复'}, NOW + 6)[0] == 200
    messages = p.read(d['session'])[1]['messages']
    assert messages[-1]['text'] == '完整回答' and messages[-1]['phase'] == 'done'
    assert p.share({'session': d['session'], 'answer_id': messages[-1]['id'], 'chat_id': 'oc_g'}, NOW + 7)[0] == 200
    code, follow = p.send({'session': d['session'], 'text': '再解释一下'}, NOW + 8)
    assert code == 200 and follow['status'] in ('delivered', 'resumed')
    with env.store.tx() as tx:
        assert any(i.trigger_id == follow['trigger_id'] for i in env.tickets.load(tx, ticket).inputs)


def test_share_status_reports_pending_sent_and_failure(env):
    p = Playground(env.store, env.configs, env.intake, env.outbox)
    _, session = p.send({'text': '问题'}, NOW)
    with env.store.tx() as tx:
        env.outbox.queue(tx, key='answer2', ticket_id=None, worker=None, channel='web:' + session['session'],
                         purpose='result', text='答复', reply_to=None, now=NOW, limit=100)
    _, sent = p.share({'session': session['session'], 'answer_id': 'answer2', 'chat_id': 'oc_g'}, NOW)
    assert p.share_status(session['session'], sent['key'])[1]['state'] == 'pending'
    env.outbox.failed(sent['key'], '网络错误', NOW)
    assert p.share_status(session['session'], sent['key'])[1]['error'] == '网络错误'
    env.outbox.sent(sent['key'], NOW)
    assert p.share_status(session['session'], sent['key'])[1]['state'] == 'sent'
    assert p.share_status('0' * 32, sent['key'])[0] == 404


def test_router_receives_web_conversation_instruction(env):
    from person_bot.model import Trigger
    from person_bot.router.cards import candidate_card
    p = Playground(env.store, env.configs, env.intake, env.outbox)
    _, d = p.send({'text': '你好'}, NOW)
    batch = env.evals.start_thread('web:' + d['session'], NOW + 1)
    with env.store.tx() as tx:
        trigger = Trigger.from_json(tx.get('trigger', d['trigger_id']))
    text = candidate_card(batch, [trigger], [], env.configs.current())
    assert '演练场' in text and 'qa' in text and '闲聊' in text


def test_repo_question_for_web_stays_in_web(env):
    p = Playground(env.store, env.configs, env.intake, env.outbox)
    _, d = p.send({'text': '改一下代码'}, NOW)
    batch = env.evals.start_thread('web:' + d['session'], NOW + 1)
    [result] = env.evals.decide(batch.eval_id, [{'trigger_id': d['trigger_id'], 'kind': 'accept',
        'worker': 'coding', 'title': '修改', 'ack': '收到', 'reason': '请求'}], NOW + 2)
    assert result['ok']
    with env.store.tx() as tx:
        ticket = env.tickets.load(tx, result['ticket_id'])
        env.tickets.ask_owner_repo(tx, ticket, NOW + 3)
        rows = tx.select('outbox', "ticket=?", (ticket.id,))
    assert all(row['channel'].startswith('web:') for row in rows)


def test_group_simulation_is_isolated_and_uses_group_context(env):
    from tests.conftest import trig
    from person_bot.model import Addressed, Trigger
    p = Playground(env.store, env.configs, env.intake, env.outbox)
    env.intake.receive(trig('real', chat='oc_g', addressed=Addressed.mention_bot, at=NOW - 10, text='真实群上下文'), NOW - 10)
    assert p.send({'text': '你好', 'chat_id': 'oc_unknown'}, NOW)[0] == 400
    _, first = p.send({'text': '演练一', 'chat_id': 'oc_g'}, NOW)
    with env.store.tx() as tx:
        simulated = Trigger.from_json(tx.get('trigger', first['trigger_id']))
        assert simulated.chat_id == 'oc_g' and simulated.chat_type == 'group' and simulated.source == 'web'
        assert [x['message'] for x in env.tickets.group_rounds(tx, simulated, env.configs.current())] == ['真实群上下文']
    assert p.read(first['session'])[1]['chat_id'] == 'oc_g'
    assert p.send({'session': first['session'], 'text': '换群', 'chat_id': 'oc_other'}, NOW + 1)[0] == 400
    actual = trig('later', chat='oc_g', addressed=Addressed.mention_bot, at=NOW + 2, text='真实群消息')
    env.intake.receive(actual, NOW + 2)
    with env.store.tx() as tx:
        messages = [x['message'] for x in env.tickets.group_rounds(tx, actual, env.configs.current())]
    assert '真实群上下文' in messages and '演练一' not in messages


def test_simulated_context_does_not_include_other_playground_sessions(env):
    from person_bot.model import Trigger
    p = Playground(env.store, env.configs, env.intake, env.outbox)
    p.send({'text': '另一个演练的问题', 'chat_id': 'oc_g'}, NOW)
    _, second = p.send({'text': '本次演练', 'chat_id': 'oc_g'}, NOW + 1)
    with env.store.tx() as tx:
        trigger = Trigger.from_json(tx.get('trigger', second['trigger_id']))
        assert '另一个演练的问题' not in [r['message'] for r in env.tickets.group_rounds(tx, trigger, env.configs.current())]


# ---- 重构后：附件、会话列表、幕后信息 ----
import base64


def _pg(env, tmp_path):
    p = Playground(env.store, env.configs, env.intake, env.outbox, files_root=tmp_path / 'attachments')
    p.views = env.views
    return p


def test_send_image_saves_file_and_worker_sees_local_path(env, tmp_path):
    from person_bot.feishu.attachments import Attachments
    p = _pg(env, tmp_path)
    png = b'\x89PNG\r\n\x1a\n' + b'0' * 20
    files = [{'name': '../截 图.png', 'data': base64.b64encode(png).decode()},
             {'name': '../截 图.png', 'data': base64.b64encode(png).decode()},
             {'name': 'log.txt', 'data': base64.b64encode(b'boom').decode()}]
    code, d = p.send({'text': '', 'files': files}, NOW)          # 只发图不写字也可以
    assert code == 200
    folder = tmp_path / 'attachments' / d['trigger_id']
    assert sorted(f.name for f in folder.iterdir()) == ['log.txt', '截_图-2.png', '截_图.png']   # 去掉路径，重名加序号
    [m] = p.read(d['session'])[1]['messages']
    assert m['text'] == '（见附件）' and m['files'] == [{'name': '截_图.png', 'image': True}, {'name': '截_图-2.png', 'image': True},
                                                    {'name': 'log.txt', 'image': False}]
    assert m['route'] == {'state': 'queued', 'label': '等待研判'}
    # worker 拿到的是本地路径：和飞书附件同一个入口
    lines = Attachments(env.store, None, tmp_path / 'attachments').describe(d['trigger_id']).splitlines()
    assert lines == [f'- 文件：{folder / "log.txt"}', f'- 图片：{folder / "截_图-2.png"}', f'- 图片：{folder / "截_图.png"}']
    code, (data, ctype) = p.file(d['session'], d['trigger_id'], '截_图.png')
    assert code == 200 and data == png and ctype == 'image/png'
    other = p.send({'text': '另一段'}, NOW)[1]['session']
    assert p.file(other, d['trigger_id'], '截_图.png')[0] == 404          # 别的会话读不到
    assert p.file(d['session'], d['trigger_id'], '../../person-bot.db')[0] == 404


def test_send_rejects_bad_attachments(env, tmp_path):
    p = _pg(env, tmp_path)
    b64 = lambda n: base64.b64encode(b'x' * n).decode()
    assert p.send({'text': '', 'files': []}, NOW)[0] == 400                                   # 既没字也没附件
    assert p.send({'text': 'a', 'files': [{'name': 'a', 'data': '不是 base64'}]}, NOW)[0] == 400
    assert p.send({'text': 'a', 'files': [{'name': 'a', 'data': b64(1)}] * 7}, NOW)[0] == 400
    assert '10 MB' in p.send({'text': 'a', 'files': [{'name': 'a', 'data': b64(10 * 1024 * 1024 + 1)}]}, NOW)[1]['error']
    assert Playground(env.store, env.configs, env.intake, env.outbox).send(
        {'text': 'a', 'files': [{'name': 'a', 'data': b64(1)}]}, NOW)[0] == 400              # 没接附件目录


def test_sessions_list_rename_delete(env, tmp_path):
    p = _pg(env, tmp_path)
    a = p.send({'text': '第一段对话，问一个比较长的问题看看标题会不会被截断处理'}, NOW)[1]['session']
    b = p.send({'text': '第二段', 'chat_id': 'oc_g'}, NOW + 10)[1]['session']
    p.send({'text': '追问', 'session': a}, NOW + 20)
    rows = p.sessions()[1]['sessions']
    assert [r['id'] for r in rows] == [a, b]                                                  # 最近说过话的在前
    assert rows[0]['title'].endswith('…') and len(rows[0]['title']) == 25 and rows[0]['count'] == 2
    assert rows[1]['title'] == '第二段' and rows[1]['chat_name'] == '研发群'
    assert p.rename({'session': b, 'title': '  登录  报错  '})[0] == 200
    assert p.read(b)[1]['title'] == '登录 报错' and p.sessions()[1]['sessions'][1]['title'] == '登录 报错'
    assert p.rename({'session': b, 'title': ''})[0] == 400
    assert p.delete({'session': a})[0] == 200 and p.read(a)[0] == 404
    assert [r['id'] for r in p.sessions()[1]['sessions']] == [b]
    assert p.delete({'session': a})[0] == 404


def test_read_shows_router_decision_ticket_and_pending(env, tmp_path):
    from person_bot.cards import Cards
    cards = Cards(env.store, env.effects, env.outbox)
    env.tickets.cards = env.evals.cards = cards
    p = _pg(env, tmp_path)
    _, d = p.send({'text': '请查一下'}, NOW)
    batch = env.evals.start_thread('web:' + d['session'], NOW + 1)
    assert p.read(d['session'])[1]['messages'][0]['route']['state'] == 'evaluating'
    env.evals.mark_delivered(batch.eval_id, NOW + 2)
    [result] = env.evals.decide(batch.eval_id, [{'trigger_id': d['trigger_id'], 'kind': 'accept', 'worker': 'qa',
        'cli': 'claude', 'directory': env.dir, 'title': '查询', 'ack': '正在查', 'category': '咨询', 'reason': '明确的请求'}], NOW + 9)
    tid = result['ticket_id']
    with env.store.tx() as tx:
        cards.step(tx, tid, '搜代码', NOW + 10)
    data = p.read(d['session'])[1]
    user, card = data['messages']
    assert user['route']['label'] == '接单' and user['route']['reason'] == '明确的请求' and user['ticket_id'] == tid
    assert card['steps'] == ['搜代码'] and card['phase'] == 'running' and card['ticket_id'] == tid
    brief = data['tickets'][tid]
    assert brief['short'] == 'T-0001' and brief['title'] == '查询' and brief['cli'] == 'claude' and brief['worker'] == 'qa'
    assert data['pending'] == []
    env.tickets.report(tid, Report(ReportState.progress, '要确认一下', NOW + 20, question='是测试环境吗？'), NOW + 20)
    data = p.read(d['session'])[1]
    assert [(x['kind'], x['ticket']['id']) for x in data['pending']] == [('answer', tid)]
