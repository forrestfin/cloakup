# 12-01 第 3a 批 Task 5（设计 5.6）：猎聘要简历先人工一次。Harness 第一次决定要简历时系统不点按钮，只占位、记 admin_pending、生成待办请管理员亲手点一次；
# 等管理员期间不再给出平台申请或文字版要简历，照常回答问题；管理员确认、页面线索或 7 天过期即解除。写入路径用替身（_writes_enabled=True；真适配任务 7 前仍只读）。
import time
from types import SimpleNamespace as NS

import pytest

from cloakup import liepin_chat as lc, liepin_requests as lr
from cloakup.action_gateway import ActionLedger
from cloakup.attention import AttentionStore
from cloakup.sourcing import CaseStore, SourcingError
from cloakup.sourcing_platform import PlatformWriteDisabled
from tests.liepin_dom import evaluate, fixture


@pytest.fixture
def writable(monkeypatch):
    monkeypatch.setattr(lc, '_writes_enabled', lambda: True)


def person():return {'id': 'p', 'status': 'waiting_reply', 'inbox': [{'external_id': 'r1', 'text': '你好'}], 'outbox': [], 'resumes': [], 'contacts': [], 'platform_actions': []}
def controls(enabled=True):return {'buttons': {'ask_resume': {'enabled': enabled}}, 'requests': [], 'cards': []}


def env(tmp_path, monkeypatch):
    store = CaseStore(tmp_path);c = store.create('https://h.liepin.com/job/showlistpage', '测试职位A')
    store.bind_job(c, {'title': '测试职位A', 'requirements': '要求'});store.set_autonomy(c, True, source='test');c['platform'] = 'liepin'
    p = store.add_candidate(c, 'liepin-res:p', 'https://h.liepin.com/im/showmsgnewpage', {'summary': '经历'})
    p['conversation'] = {'chat_id': '0' * 32, 'receiver': '甲', 'job_title': '测试职位A'};store.receive(c, p['id'], 'r1', '你好');store.save(c)
    clicks = []
    class Loc:
        async def count(self):return 1
        async def click(self, **kw):clicks.append('click')
    session = NS(page=NS(locator=lambda *a: Loc()), platform='liepin')
    async def checkpoint(*a):pass
    async def read(*a, **kw):return {'valid': True, 'messages': []}
    async def inspect(*a):return controls()
    monkeypatch.setattr(lc, 'read_conversation', read);monkeypatch.setattr(lr, 'inspect', inspect)
    return NS(cases=store, checkpoint=checkpoint), session, store.load(c['id']), clicks


async def test_execute_records_admin_pending_and_never_clicks(tmp_path, monkeypatch, writable):
    # 12-01 3a 设计 5.6 人工阶段：不点击；operations 占位（能力 ask_resume、资源 candidate:<id>:platform-request），platform_actions 记 admin_pending。
    manager, session, c, clicks = env(tmp_path, monkeypatch)
    p = manager.cases.candidate(c, 'liepin-res:p')
    assert await lr.execute(manager, {'id': 'run'}, session, c, p, 'ask_resume') == 'admin_pending'
    assert clicks == []
    saved = manager.cases.candidate(manager.cases.load(c['id']), 'liepin-res:p')
    action = saved['platform_actions'][0]
    assert (action['kind'], action['status']) == ('ask_resume', 'admin_pending') and action['operation_id']
    op = ActionLedger(manager.cases.db).get(action['operation_id'])
    assert (op['capability'], op['resource'], op['state']) == ('ask_resume', 'candidate:liepin-res:p:platform-request', 'unknown')  # 保持占位，服务重启不会释放
    # 同一候选人不重复：再决定一次也只是 not_available，不再占位。
    assert await lr.execute(manager, {'id': 'run2'}, session, manager.cases.load(c['id']), saved, 'ask_resume') == 'not_available'
    assert len(manager.cases.candidate(manager.cases.load(c['id']), 'liepin-res:p')['platform_actions']) == 1 and clicks == []


async def test_execute_refused_while_adapter_readonly(tmp_path, monkeypatch, liepin_readonly):
    # 适配 writes_enabled=False（任务 7 前的真适配；任务 7 起用 liepin_readonly 替身钉回只读）：写入口第二道闸，什么都不做。
    manager, session, c, clicks = env(tmp_path, monkeypatch)
    with pytest.raises(PlatformWriteDisabled):await lr.execute(manager, {'id': 'run'}, session, c, manager.cases.candidate(c, 'liepin-res:p'), 'ask_resume')
    assert not manager.cases.candidate(manager.cases.load(c['id']), 'liepin-res:p').get('platform_actions')


async def test_auto_switch_on_raises_item_error(tmp_path, monkeypatch, writable):
    manager, session, c, clicks = env(tmp_path, monkeypatch)
    monkeypatch.setattr(lr, 'LIEPIN_ASK_RESUME_AUTO', True)
    with pytest.raises(SourcingError) as exc:await lr.execute(manager, {'id': 'run'}, session, c, manager.cases.candidate(c, 'liepin-res:p'), 'ask_resume')
    assert (exc.value.error_level, exc.value.error_code) == ('item', 'ask_resume_auto_not_ready') and clicks == []
    assert not manager.cases.candidate(manager.cases.load(c['id']), 'liepin-res:p').get('platform_actions')


def test_available_offers_only_resume_and_not_twice():
    c = {'execution': {'request_contacts': True, 'request_resume': True}, 'autonomy': {'max_messages_per_candidate_day': 6}}
    p = person()
    assert set(lr.available(c, p, controls())) == {'ask_resume'}  # 交换电话／微信永不给出
    assert lr.available(c, p, controls(False)) == {} and lr.available(c, p, {'buttons': {}}) == {} and lr.available(c, p, {}) == {}
    p['platform_actions'] = [{'kind': 'ask_resume', 'status': 'admin_pending', 'at': time.time()}]
    assert lr.available(c, p, controls()) == {}
    p['platform_actions'][0]['status'] = 'admin_confirmed';assert lr.available(c, p, controls()) == {}
    p['platform_actions'][0]['status'] = 'expired';assert set(lr.available(c, p, controls())) == {'ask_resume'}  # 过期记为未要到，之后可再决定一次
    p['resumes'] = ['file'];assert lr.available(c, p, controls()) == {}
    assert lr.available({'execution': {'request_resume': False}}, person(), controls()) == {}
    declined = person();declined['inbox'][-1]['text'] = '不考虑了，谢谢'
    assert lr.available(c, declined, controls()) == {}


def test_inspect_reads_the_unique_toolbar_button():
    html = fixture('chat_inbound.html')
    assert evaluate(html, lr.INSPECT_JS) == {'buttons': {'ask_resume': {'enabled': True}}, 'requests': [], 'cards': []}
    two = html.replace('</body>', '<div class="im-ui-chat-input"><span class="im-ui-action-button action-item action-resume">x</span></div></body>')
    assert evaluate(two, lr.INSPECT_JS)['buttons']['ask_resume']['enabled'] is False
    off = html.replace('action-item action-resume"', 'action-item action-resume" disabled=""')
    assert evaluate(off, lr.INSPECT_JS)['buttons']['ask_resume']['enabled'] is False


def pending_case(at):
    p = person();p['platform_actions'] = [{'id': 'a1', 'kind': 'ask_resume', 'status': 'admin_pending', 'at': at}]
    return {'id': 'c' * 32, 'platform': 'liepin', 'job': {'label': '测试职位A'}, 'candidates': {'p': p}}, p


def test_pending_expires_after_seven_days_and_closes_todo(tmp_path):
    db = CaseStore(tmp_path).db;store = NS(db=db, audit=lambda *a, **kw: None);s = AttentionStore(db)
    c, p = pending_case(time.time() - 6 * 86400)
    todo = [t for t in s.reconcile([], [c]) if t['kind'] == 'liepin_ask_resume']
    assert len(todo) == 1 and todo[0]['status'] == 'pending'
    lr.reconcile(store, c, p, {});assert p['platform_actions'][0]['status'] == 'admin_pending'
    p['platform_actions'][0]['at'] = time.time() - lr.ADMIN_PENDING_DAYS * 86400 - 60
    assert all(t['status'] == 'resolved' for t in s.reconcile([], [c]) if t['kind'] == 'liepin_ask_resume')
    lr.reconcile(store, c, p, {});assert p['platform_actions'][0]['status'] == 'expired'


def test_page_clue_records_verified_by_page(tmp_path):
    store = NS(db=CaseStore(tmp_path).db, audit=lambda *a, **kw: None);c, p = pending_case(time.time() - 60)
    p['history'] = [{'direction': 'out', 'text': '旧消息', 'card': False, 'observed_at': time.time() - 30}, {'direction': 'out', 'text': '', 'card': True, 'observed_at': time.time() - 3600}]
    lr.reconcile(store, c, p, {});assert p['platform_actions'][0]['status'] == 'admin_pending'  # 文字消息、更早的卡片都不算
    p['history'].append({'direction': 'out', 'text': '', 'card': True, 'observed_at': time.time()})
    lr.reconcile(store, c, p, {});assert p['platform_actions'][0]['status'] == 'verified_by_page'


def test_attention_todo_opens_and_closes(tmp_path):
    db = CaseStore(tmp_path).db;s = AttentionStore(db);store = NS(db=db, audit=lambda *a, **kw: None)
    c, p = pending_case(time.time() - 60)
    todo = next(t for t in s.reconcile([], [c]) if t['kind'] == 'liepin_ask_resume')
    assert todo['title'].endswith('请在猎聘会话里点一次‘索要简历’') and '点之前先通知维护方采集页面结构' in todo['detail'] and '没有点击' in todo['detail']
    assert todo['manual_close'] and todo['candidate_id'] == 'p' and todo['id'] == lr.todo_id(c['id'], 'p', 'a1')
    # 管理员在待办里写说明关闭 = 确认已点：下一轮核对把 admin_pending 记为已确认，待办不再打开。
    s.update(todo['id'], {'status': 'resolved', 'note': '已在猎聘点了'})
    lr.reconcile(store, c, p, {});assert p['platform_actions'][0]['status'] == 'admin_confirmed'
    assert all(t['status'] == 'resolved' for t in s.reconcile([], [c]) if t['kind'] == 'liepin_ask_resume')
    # 页面线索解除后待办自动关闭。
    c2, p2 = pending_case(time.time() - 60);c2['id'] = 'd' * 32;p2['platform_actions'][0]['id'] = 'a2'
    assert any(t['status'] == 'pending' for t in s.reconcile([], [c2]) if t['kind'] == 'liepin_ask_resume')
    p2['platform_actions'][0]['status'] = 'verified_by_page'
    assert all(t['status'] == 'resolved' for t in s.reconcile([], [c2]) if t['kind'] == 'liepin_ask_resume')


def test_admin_confirmation_releases_the_placeholder(tmp_path):
    db = CaseStore(tmp_path).db;ledger = ActionLedger(db);s = AttentionStore(db);store = NS(db=db, audit=lambda *a, **kw: None)
    op = ledger.claim(task_id='case:x', resource='candidate:p:platform-request', capability='ask_resume', identity='ask_resume');ledger.transition(op, 'unknown', reason='等管理员')
    c, p = pending_case(time.time() - 60);p['platform_actions'][0]['operation_id'] = op
    todo = next(t for t in s.reconcile([], [c]) if t['kind'] == 'liepin_ask_resume')
    s.update(todo['id'], {'status': 'resolved', 'note': '已点'})
    lr.reconcile(store, c, p, {});assert ledger.get(op)['state'] == 'verified'
    c3, p3 = pending_case(time.time() - 8 * 86400);c3['id'] = 'e' * 32
    op3 = ledger.claim(task_id='case:y', resource='candidate:q:platform-request', capability='ask_resume', identity='ask_resume');ledger.transition(op3, 'unknown', reason='等管理员')
    p3['platform_actions'][0]['operation_id'] = op3;lr.reconcile(store, c3, p3, {})
    assert ledger.get(op3)['state'] == 'failed'  # 过期释放占位，之后可再决定一次
