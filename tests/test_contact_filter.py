"""12-01 3a 设计 5.5：发给候选人的文字在起草后、授权前做联系方式检查；命中就不发、记日志、生成待办（只写类别，不写号码原文）。
只对开了 contact_filter 的平台（猎聘，任务 7 起）生效；页面层用替身适配（contact_filter=True），BOSS 不变。"""
import dataclasses

import pytest

from cloakup import autopilot, boss_chat, contact_filter, sourcing_platform as sp
from cloakup.attention import AttentionStore
from cloakup.autonomy import next_step
from tests.test_planning_dialogue import env  # noqa: F401  复用规划对话的场景夹具（已确认答案发送）


@pytest.mark.parametrize('text', ['加我 wx: abc_123', '１３８ ００１３ ８０００', '138-0013-8000', 'h t t p s://x.cn', 'a@b.com', '微博@某某'])
def test_contact_variants_are_blocked(text):
    # 12-01 3a Review Focus 5：全角数字、空格或横线隔开的手机号、wx 加字母数字等变体仍拦截。
    assert contact_filter.find(text)


@pytest.mark.parametrize('text', ['5 年以上', '2021.09-2025.09', '薪资面议', '您好，方便的话在平台上继续沟通', '欢迎加微信沟通'])
def test_ordinary_text_is_not_blocked(text):
    assert contact_filter.find(text) == []


def test_categories_are_named_not_numbers():
    assert contact_filter.find('邮箱 a@b.com，电话 13800138000，网址 www.x.cn') == ['url', 'email', 'phone']
    assert contact_filter.find('微信号：abc_123') == ['wechat'] and contact_filter.find('微博@某某') == ['weibo']
    assert contact_filter.find('座机 010-12345678') == ['phone']


def _faq_world(env, monkeypatch, answer, *, filtered):
    """已确认问答的回复场景：常见问题答案里带联系方式（旧数据，没过保存校验）。"""
    m, s, c, p, t = env; m.account_execution.set_task(t['id'], [c['id']], 'running')
    c = m.cases.load(c['id']); c['faq'] = [{'question': '结算周期是多久？', 'answer': answer, 'variants': [], 'enabled': True}]
    p = c['candidates'][p['id']]; p.pop('pending_question_id'); p.pop('handled_reply_id'); m.cases.save(c)
    sent, events = [], []
    snap = {'messages': [{'external_id': 'q', 'direction': 'in', 'text': '结算周期是多久？'}], 'fingerprint': 'same'}
    async def read(*a, **kw): return snap
    async def send(*a, **kw): sent.append(a); return {'evidence': 'synthetic verified delivery', 'message_id': 'out', 'delivery_status': 'delivered'}
    async def noop(*a, **kw): pass
    m.checkpoint = noop; m.event = lambda job, kind, message: events.append(message)
    monkeypatch.setattr(boss_chat, 'read_conversation', read); monkeypatch.setattr(boss_chat, 'send_once', send); monkeypatch.setattr(autopilot.asyncio, 'sleep', noop)
    if filtered: monkeypatch.setitem(sp._ADAPTERS, 'boss', dataclasses.replace(sp.adapter_for('boss'), contact_filter=True))
    logged = []
    from cloakup import logbook
    monkeypatch.setattr(logbook, 'log', lambda category, **fields: logged.append((category, fields)))
    async def run():
        case = m.cases.load(c['id']); person = case['candidates'][p['id']]
        await autopilot.dispatch_reply(m, {'account_runner': True}, object(), case, person, snap, next_step(person))
    return m, c['id'], p['id'], sent, events, logged, run


async def test_blocked_reply_is_not_sent_and_raises_a_todo(env, monkeypatch):
    # 12-01 3a 设计 5.5：命中联系方式 → 不调 send_once、不写 operations 占位、不留已授权草稿；logbook 记 contact_blocked；待办不含号码原文。
    # 12-01 3a 任务 7：原用例查 '138' 不在转储里，转储含 time.time()（约 1796138xxx）时偶发失败。号码改成带横线的写法，
    # 只查横线分段与连写的完整号码（时间戳与十六进制标识里不会出现横线，也几乎不可能连出这 11 位）。
    m, cid, pid, sent, events, logged, run = _faq_world(env, monkeypatch, '按月结算，详情可电话 139-7531-2468 咨询。', filtered=True)
    await run()
    case = m.cases.load(cid); person = case['candidates'][pid]
    from cloakup.action_gateway import ActionLedger
    assert sent == [] and ActionLedger(m.db).list() == []
    assert not any(x['status'] in ('draft', 'approved', 'sending') for x in person['outbox'])
    assert person['contact_blocked']['categories'] == ['phone'] and person['contact_blocked']['source_id'].startswith('faq:')
    entry = next(f for c, f in logged if f.get('type') == 'contact_blocked')
    assert entry['categories'] == ['phone'] and entry['actor'] == 'system' and entry['reason']
    assert any(autopilot.CONTACT_BLOCKED in e for e in events)
    todos = [x for x in AttentionStore(m.db).reconcile([], [case]) if x['kind'] == 'contact_blocked']
    assert len(todos) == 1 and todos[0]['status'] == 'pending'
    import json
    dump = json.dumps([todos, logged, m.cases.audit_entries(case), events], ensure_ascii=False)
    assert not any(part in dump for part in ('139-7531', '7531-2468', '13975312468', '7531 2468')) and '电话号码' in todos[0]['detail']


async def test_todo_closes_after_a_later_message_is_sent(env, monkeypatch):
    m, cid, pid, sent, events, logged, run = _faq_world(env, monkeypatch, '按月结算，详情见 www.x.cn', filtered=True)
    await run()
    store = AttentionStore(m.db); assert any(x['kind'] == 'contact_blocked' and x['status'] == 'pending' for x in store.reconcile([], [m.cases.load(cid)]))
    case = m.cases.load(cid); case['faq'][0]['answer'] = '按月结算。'; case['candidates'][pid].pop('decision_wait_until', None); m.cases.save(case)
    await run()
    assert len(sent) == 1
    assert all(x['status'] == 'resolved' for x in store.reconcile([], [m.cases.load(cid)]) if x['kind'] == 'contact_blocked')


async def test_filter_off_for_boss(env, monkeypatch):
    # BOSS 适配 contact_filter=False：行为不变，照常发送。
    m, cid, pid, sent, events, logged, run = _faq_world(env, monkeypatch, '按月结算，详情见 www.x.cn', filtered=False)
    await run()
    person = m.cases.load(cid)['candidates'][pid]
    assert len(sent) == 1 and 'contact_blocked' not in person and not any(f.get('type') == 'contact_blocked' for c, f in logged)


async def test_repeated_blocks_back_off_up_to_four_hours(env, monkeypatch):
    # 12-01 3a 终审 I2b：拦下后冷却原来固定约 30 分钟、没有上限，同一位候选人一整天每半小时重开一次会话、再调一次模型。
    # 现在按次数拉长：30 分钟、1 小时、4 小时封顶（与决策暂缓 HOLD_STEPS 的 4 小时上限一致）；之后成功发出消息就重新计数。
    m, cid, pid, sent, events, logged, run = _faq_world(env, monkeypatch, '按月结算，详情见 www.x.cn', filtered=True)
    monkeypatch.setattr(autopilot, 'jitter', lambda seconds, *a, **k: seconds)
    waits = []
    for _ in range(4):
        before = __import__('time').time(); await run()
        person = m.cases.load(cid)['candidates'][pid]; waits.append(round((person['decision_wait_until'] - before) / 60))
    assert waits == [30, 60, 240, 240] and person['contact_blocked']['count'] == 4 and sent == []


def test_model_generated_text_has_a_stable_source_and_its_own_todo_text(tmp_path):
    # 12-01 3a 终审 I2b（账本 T4）：模型按对话生成的文字以前按草稿 id 去重（message:<草稿 id>），每次重试换一个 id、换一条待办；
    # 现在按候选人（message:<候选人 id>）去重，待办说明这是系统生成的文字，不只叫管理员去改事实或常见问题。
    case = {'id': 'c' * 32, 'job': {'label': '测试岗位'}, 'faq': []}
    assert autopilot.contact_source(case, {'fact_indices': []}, 'p1') == 'message:p1' == autopilot.contact_source(case, {}, 'p1')
    assert autopilot.contact_source(case, {'fact_indices': [2]}, 'p1') == 'fact:2'
    blocked = {'id': 'p1', 'inbox': [], 'outbox': [], 'contact_blocked': {'at': 100, 'categories': ['url'], 'source_id': 'message:p1'}}
    todo = next(t for t in AttentionStore(__import__('cloakup.storage', fromlist=['Database']).Database(tmp_path)).reconcile([], [{**case, 'candidates': {'p1': blocked}}]) if t['kind'] == 'contact_blocked')
    assert '由系统按对话生成' in todo['detail'] and '把对应的事实或常见问题里的联系方式改掉' not in todo['detail'] and '4 小时' in todo['detail']


@pytest.mark.parametrize('text,kind', [('QQ 12345678', 'qq'), ('qq号：123456789', 'qq'), ('ＱＱ：１２３４５６７８', 'qq'), ('扣扣 1234567890', 'qq'),
                                       ('138.0013.8000', 'phone'), ('138．0013．8000', 'phone'), ('手机 138. 0013. 8000', 'phone')])
def test_qq_and_dot_separated_mobiles_are_blocked(text, kind):
    # 12-01 3a 终审 T4（上线前补）：QQ 号与点隔开的手机号以前漏拦。QQ 单列一类（待办、日报写“QQ 号”）。
    assert kind in contact_filter.find(text)


@pytest.mark.parametrize('text', ['2019.07-2022.02', '薪资 13.5-18.0 万', '有 QQ 群可以交流', '版本 1.3.8', '工作 5.5 天'])
def test_dotted_numbers_and_bare_qq_words_are_not_blocked(text):
    assert contact_filter.find(text) == []


def test_qq_category_is_named_in_the_todo(tmp_path):
    # 12-01 3a 终审 T4：QQ 单列一类，待办写“QQ 号”，不写号码原文。
    from cloakup.storage import Database
    blocked = {'id': 'p1', 'inbox': [], 'outbox': [], 'contact_blocked': {'at': 100, 'categories': ['phone', 'qq'], 'source_id': 'fact:1'}}
    case = {'id': 'c' * 32, 'job': {'label': '测试岗位'}, 'faq': [], 'candidates': {'p1': blocked}}
    todo = next(t for t in AttentionStore(Database(tmp_path)).reconcile([], [case]) if t['kind'] == 'contact_blocked')
    assert '含有电话号码、QQ 号' in todo['detail'] and todo['categories'] == ['phone', 'qq']
