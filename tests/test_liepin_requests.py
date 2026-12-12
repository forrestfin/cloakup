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


def auto_env(tmp_path, monkeypatch, *, after_cards=1, after_enabled=False, read_error=None):
    """12-07 自动索要：点击前后会话快照与工具栏按钮。点击后 after_cards 张我方卡片、按钮是否仍可点；read_error 在点击前的复读里抛出。"""
    manager, session, c, clicks = env(tmp_path, monkeypatch)
    monkeypatch.setattr(lr, 'LIEPIN_ASK_RESUME_AUTO', True)
    async def nap(*a):pass
    monkeypatch.setattr(lr.asyncio, 'sleep', nap)
    reads = []
    async def read(*a, **kw):
        reads.append(len(clicks))
        if read_error and len(reads) == 2:raise read_error
        cards = after_cards if clicks else 0
        return {'valid': True, 'messages': [{'direction': 'in', 'text': '你好', 'card': False}] + [{'direction': 'out', 'text': '', 'card': True}] * cards}
    async def inspect(*a):return controls(after_enabled if clicks else True)
    monkeypatch.setattr(lc, 'read_conversation', read);monkeypatch.setattr(lr, 'inspect', inspect)
    async def act(kind, fn):return await fn()
    session._act = act
    # 12-07 现场：点“索要简历”后弹出确认框（标题“确定向对方…简历吗？”，确定是 .ant-im-btn-primary）。默认没有确认框；用例按需打开。
    session.dialog = None
    session.confirms_needed = 1  # 12-11：点几次“确定”确认框才关（现场：第一次点了没关）
    async def confirm_state(*a):return session.dialog if clicks and clicks.count('confirmed') < session.confirms_needed else {'open': False}
    monkeypatch.setattr(lr, '_confirm_state', confirm_state)
    class Loc:
        def __init__(self, sel):self.sel = sel
        async def count(self):return 1
        async def click(self, **kw):clicks.append('confirmed' if self.sel == lr.selector('chat.ask_resume_confirm_ok') else 'click')
    session.page = NS(locator=lambda sel: Loc(sel))
    return manager, session, c, clicks


async def test_auto_ask_resume_clicks_once_and_verifies_by_card_12_07(tmp_path, monkeypatch, writable):
    # 12-07 管理员“索要简历做成自动”：12-06 管理员亲手点过一次并采集了前后页面：按钮 span.action-resume，点后加上 im-ui-action-button-disabled、
    # 会话里出现一条我方居中卡片，没有确认框。自动阶段：先占位，点击前复读会话核实收件人与沟通职位、按钮唯一可点；点一次；
    # 回执＝按钮变为不可点且多了一张我方卡片 → 记 pending（申请已发出），占位 verified；同一位不再申请。
    manager, session, c, clicks = auto_env(tmp_path, monkeypatch)
    p = manager.cases.candidate(c, 'liepin-res:p')
    assert await lr.execute(manager, {'id': 'run'}, session, c, p, 'ask_resume') == 'verified_request'
    assert clicks == ['click']
    action = manager.cases.candidate(manager.cases.load(c['id']), 'liepin-res:p')['platform_actions'][0]
    assert (action['kind'], action['status'], action['source']) == ('ask_resume', 'pending', 'auto')
    assert ActionLedger(manager.cases.db).get(action['operation_id'])['state'] == 'verified'
    assert await lr.execute(manager, {'id': 'run2'}, session, manager.cases.load(c['id']), manager.cases.candidate(manager.cases.load(c['id']), 'liepin-res:p'), 'ask_resume') == 'not_available'
    assert clicks == ['click']


async def test_auto_ask_resume_without_receipt_is_never_clicked_again_12_07(tmp_path, monkeypatch, writable):
    # 点了但没看到回执（按钮仍可点、没有新卡片）：记 awaiting_verification、占位 unknown，不重点；之后会话里出现我方卡片时补记 pending。
    manager, session, c, clicks = auto_env(tmp_path, monkeypatch, after_cards=0, after_enabled=True)
    assert await lr.execute(manager, {'id': 'run'}, session, c, manager.cases.candidate(c, 'liepin-res:p'), 'ask_resume') == 'awaiting_verification'
    fresh = manager.cases.load(c['id']);p = manager.cases.candidate(fresh, 'liepin-res:p');action = p['platform_actions'][0]
    assert clicks == ['click'] and action['status'] == 'awaiting_verification' and ActionLedger(manager.cases.db).get(action['operation_id'])['state'] == 'unknown'
    assert lr.available(fresh, p, controls()) == {}
    p['history'] = [{'direction': 'out', 'text': '', 'card': True, 'observed_at': action['at'] + 5}]
    lr.reconcile(manager.cases, fresh, p, controls(False))
    assert action['status'] == 'pending' and ActionLedger(manager.cases.db).get(action['operation_id'])['state'] == 'verified'


async def test_auto_ask_resume_does_not_click_when_the_conversation_no_longer_verifies_12_07(tmp_path, monkeypatch, writable):
    # 点击前复读会话核不实收件人或沟通职位：不点，占位 failed，记 not_executed（可再决定一次）。
    manager, session, c, clicks = auto_env(tmp_path, monkeypatch, read_error=SourcingError('收件人核不实'))
    with pytest.raises(SourcingError):await lr.execute(manager, {'id': 'run'}, session, c, manager.cases.candidate(c, 'liepin-res:p'), 'ask_resume')
    action = manager.cases.candidate(manager.cases.load(c['id']), 'liepin-res:p')['platform_actions'][0]
    assert clicks == [] and action['status'] == 'not_executed' and ActionLedger(manager.cases.db).get(action['operation_id'])['state'] == 'failed'
    assert set(lr.available(manager.cases.load(c['id']), manager.cases.candidate(manager.cases.load(c['id']), 'liepin-res:p'), controls())) == {'ask_resume'}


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


def test_switching_to_auto_hands_waiting_admin_clicks_back_to_the_system_12_07(tmp_path, monkeypatch):
    # 12-07 现场：转自动时还有 2 位在等管理员点（候选人 95、25）。转自动后这些 admin_pending 改记 superseded、释放占位、待办随之关闭，
    # 之后照常由 Harness 决定、系统自动点；如果管理员其实已经点过，按钮已不可点，available 不会再给出，不会重复申请。管理员已写说明关闭的仍记 admin_confirmed。
    monkeypatch.setattr(lr, 'LIEPIN_ASK_RESUME_AUTO', True)
    store = CaseStore(tmp_path)
    case, p = pending_case(time.time() - 3600);ledger = ActionLedger(store.db)
    op = ledger.claim(task_id='case:' + case['id'], resource='candidate:p:platform-request', capability='ask_resume', identity='ask_resume', run_id='r', expectation={})
    ledger.transition(op, 'unknown', reason='人工阶段');p['platform_actions'][0]['operation_id'] = op
    lr.reconcile(store, case, p, controls())
    assert p['platform_actions'][0]['status'] == 'superseded' and ledger.get(op)['state'] == 'failed'
    assert set(lr.available({'execution': {}, 'autonomy': {}}, p, controls())) == {'ask_resume'} and lr.available({'execution': {}, 'autonomy': {}}, p, controls(False)) == {}
    monkeypatch.setattr(lr, 'LIEPIN_ASK_RESUME_AUTO', False)
    case2, p2 = pending_case(time.time() - 3600);lr.reconcile(store, case2, p2, controls())
    assert p2['platform_actions'][0]['status'] == 'admin_pending'  # 人工阶段照旧等管理员



async def test_auto_ask_resume_confirms_the_dialog_after_the_click_12_07(tmp_path, monkeypatch, writable):
    # 12-07 10:42 现场：第一次自动要简历点了按钮后弹出确认框“确定向对方索要简历吗？”〔取消〕〔确定〕，系统不认识，按看不懂的弹窗停了猎聘任务，申请没发出。
    # 现在：点后认出这个确认框（唯一、标题对得上、确定按钮唯一）就点“确定”，再按回执核验；标题对不上就不点，照旧报错停下。
    manager, session, c, clicks = auto_env(tmp_path, monkeypatch)
    session.dialog = {'open': True, 'title': '确定向对方索要简历吗？', 'ok': True}
    assert await lr.execute(manager, {'id': 'run'}, session, c, manager.cases.candidate(c, 'liepin-res:p'), 'ask_resume') == 'verified_request'
    assert clicks == ['click', 'confirmed']
    manager, session, c, clicks = auto_env(tmp_path / 'b', monkeypatch)
    session.dialog = {'open': True, 'title': '确定删除这条会话吗？', 'ok': True}
    with pytest.raises(SourcingError):await lr.execute(manager, {'id': 'run'}, session, c, manager.cases.candidate(c, 'liepin-res:p'), 'ask_resume')
    action = manager.cases.candidate(manager.cases.load(c['id']), 'liepin-res:p')['platform_actions'][0]
    assert clicks == ['click'] and action['status'] == 'awaiting_verification'
    for bad in ({'open': True, 'title': '确定向对方索要简历吗？', 'ok': False}, {'open': True, 'ok': False}):
        manager, session, c, clicks = auto_env(tmp_path / str(len(str(bad))), monkeypatch);session.dialog = bad
        with pytest.raises(SourcingError):await lr.execute(manager, {'id': 'run'}, session, c, manager.cases.candidate(c, 'liepin-res:p'), 'ask_resume')
        assert clicks == ['click']


def test_confirm_dialog_reader_on_the_captured_structure_12_07():
    # 12-07 采集到的确认框结构：.ant-im-modal-confirm > … .ant-im-modal-confirm-title、.ant-im-modal-confirm-btns 里 default（取消）与 primary（确定）各一个。
    html = ('<html><body><div class="ant-im-modal-root"><div class="ant-im-modal-wrap"><div class="ant-im-modal ant-im-modal-confirm ant-im-modal-confirm-info">'
            '<div class="ant-im-modal-content"><div class="ant-im-modal-body"><div class="ant-im-modal-confirm-body-wrapper"><div class="ant-im-modal-confirm-body">'
            '<span class="ant-im-modal-confirm-title">确定向对方索要简历吗？</span><div class="ant-im-modal-confirm-content"></div></div>'
            '<div class="ant-im-modal-confirm-btns"><button class="ant-im-btn ant-im-btn-default"><span>取 消</span></button>'
            '<button class="ant-im-btn ant-im-btn-primary"><span>确 定</span></button></div></div></div></div></div></div></div></body></html>')
    out = evaluate(html, lr.CONFIRM_JS)
    assert out == {'open': True, 'title': '确定向对方索要简历吗？', 'ok': True} and lr.CONFIRM_TITLE.fullmatch(out['title'])
    assert evaluate('<html><body></body></html>', lr.CONFIRM_JS) == {'open': False}
    assert not lr.CONFIRM_TITLE.fullmatch('确定删除这条会话吗？')


async def test_confirm_dialog_still_open_after_the_click_is_clicked_once_more_12_11(tmp_path, monkeypatch, writable):
    # 12-11 10:10 现场：点了“要简历”、点了确认框的“确定”，两次点击都没报错，确认框却还开着；系统 4.5 秒没看到卡片按“已点击但没看到回执”收尾，
    # 留在页面上的确认框随后被当成看不懂的弹窗，停了整个猎聘任务。框还开着说明申请没发出去：记一条诊断日志，再点一次“确定”（只多这一次）。
    logs = [];monkeypatch.setattr(lr, 'log', lambda category, **fields: logs.append((category, fields)))
    manager, session, c, clicks = auto_env(tmp_path, monkeypatch)
    session.dialog = {'open': True, 'title': '确定向对方索要简历吗？', 'ok': True};session.confirms_needed = 2
    assert await lr.execute(manager, {'id': 'run'}, session, c, manager.cases.candidate(c, 'liepin-res:p'), 'ask_resume') == 'verified_request'
    assert clicks == ['click', 'confirmed', 'confirmed']
    assert [f for cat, f in logs if cat == 'action' and f.get('type') == 'ask_resume_confirm_still_open' and f.get('retry') is True]
    # 第二次点完还开着：不再点，报错停下（留给管理员），记录是“待核验”，不重发。
    manager, session, c, clicks = auto_env(tmp_path / 'b', monkeypatch)
    session.dialog = {'open': True, 'title': '确定向对方索要简历吗？', 'ok': True};session.confirms_needed = 3
    with pytest.raises(SourcingError):await lr.execute(manager, {'id': 'run'}, session, c, manager.cases.candidate(c, 'liepin-res:p'), 'ask_resume')
    assert clicks == ['click', 'confirmed', 'confirmed']
    assert manager.cases.candidate(manager.cases.load(c['id']), 'liepin-res:p')['platform_actions'][0]['status'] == 'awaiting_verification'
    # 再看时变成了别的弹窗：不点。
    manager, session, c, clicks = auto_env(tmp_path / 'c', monkeypatch)
    session.dialog = {'open': True, 'title': '确定向对方索要简历吗？', 'ok': True};session.confirms_needed = 2
    real = lr._confirm_state;looks = []
    async def changing(*a):
        looks.append(1);box = await real(*a)
        return {**box, 'title': '别的提示'} if len(looks) == 2 and box.get('open') else box
    monkeypatch.setattr(lr, '_confirm_state', changing)
    with pytest.raises(SourcingError):await lr.execute(manager, {'id': 'run'}, session, c, manager.cases.candidate(c, 'liepin-res:p'), 'ask_resume')
    assert clicks == ['click', 'confirmed']


def test_daily_message_cap_ignores_handed_over_messages_12_12():
    c = {'execution': {'request_resume': True}, 'autonomy': {'max_messages_per_candidate_day': 1}}
    for flagged in (True, False):
        p = person();p['outbox'] = [{'claimed_at': time.time(), 'status': 'sent', **({'handed_over': True} if flagged else {})}]
        assert bool(lr.available(c, p, controls())) == flagged
