"""12-24 issue #86 现场：BOSS 登录失效后登录一好系统就自动继续、照常强度操作，当天和次日又接连掉登录、要求验证。
改为：看到就立即停下、结束本次运行，只能管理员恢复；恢复后第一轮只读。"""
import asyncio
import time
from types import SimpleNamespace as NS

import pytest

import cloakup.workbench as web
from cloakup import access, account_incident as ai
from cloakup.access import PlatformRiskNotice
from cloakup.agent_workspace import StartBlocked
from cloakup.browser import BrowserSession
from cloakup.boss_chat import ChatSelectionUnavailable
from cloakup.sourcing import SourcingError
from test_access import _runner_job, observation
from test_workbench import _finish, _member_by, _two_platform_world


@pytest.fixture
def manager(tmp_path):
    m = web.Workbench(tmp_path); m.attention_monitor_future.cancel()
    yield m
    m.close()


def _seen_before(m, cid='5' * 32):
    """本机有过 BOSS 会话：这个环境登录成功过。"""
    c = m.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=seen', '以前的岗位')
    c['candidates']['x'] = {'id': 'x', 'profile': {}, 'status': 'contacted', 'inbox': [], 'outbox': [], 'conversation': {'chat_id': '1'}}; m.cases.save(c)


def _observe(m, monkeypatch, j, *seen):
    pages = list(seen); acts = []
    async def read(self, screenshot, *args, **kwargs): return pages[0] if len(pages) == 1 else pages.pop(0)
    async def navigate(self, url): acts.append(url); return ''
    monkeypatch.setattr(BrowserSession, 'observe', read); monkeypatch.setattr(BrowserSession, 'navigate', navigate)
    return web.WebSession(m, j), acts


LOGIN = observation()
CAPTCHA = observation('/web/chat/index', ('沟通',), challenge=['captcha'])


@pytest.mark.parametrize('page,notice,kind', [(LOGIN, '登录失效', 'login_required'), (CAPTCHA, '要求人工验证', 'verification_required')])
def test_login_page_seen_by_the_executor_stops_the_run_at_once_12_24(manager, monkeypatch, page, notice, kind):
    _seen_before(manager); j = _runner_job(manager); session, acts = _observe(manager, monkeypatch, j, page)
    with pytest.raises(PlatformRiskNotice) as caught: manager.call(session.observe(False))
    assert caught.value.notice == notice and not acts and j['status'] == 'running' and not j.get('interaction')
    member = manager.account_execution.members()[0]; last = member['history'][-1]
    assert (member['status'], last['actor'], last['reason']) == ('paused', 'system', 'platform_risk_notice')
    assert member['platform_risk']['level'] == 'access'
    doc = ai.current(manager.db); assert doc['open'] and doc['kind'] == kind and doc['count'] == 1
    message = j['events'][-1]['message']
    assert notice in message and '登录 BOSS' in message and '点“继续”' in message and '次日 24 点' in message and '第 1 次' in message
    # 同一次运行里后面的安全点直接停下，不再重复记。
    with pytest.raises(PlatformRiskNotice): manager.call(manager.checkpoint(j))
    j['status'] = 'failed'


def test_level_goes_back_to_one_at_once(manager, monkeypatch):
    _seen_before(manager); manager.db.put('outreach_level', 'boss', {'level': 3, 'locked': False, 'since_day': '2026-12-20', 'last_evaluated_day': '', 'history': []})
    j = _runner_job(manager); session, _ = _observe(manager, monkeypatch, j, LOGIN)
    with pytest.raises(PlatformRiskNotice): manager.call(session.observe(False))
    assert manager.db.get('outreach_level', 'boss')['level'] == 1
    from cloakup.autopilot import outreach_day_facts
    from cloakup.autonomy import day_key
    manager.db.put('account_task', 'task', {**manager.account_execution.members()[0], 'platform_risk': None, 'history': []})
    assert outreach_day_facts(manager, 'boss', day_key())['risk']   # 出过异常的日子不算正常日，任务记录没了也一样
    j['status'] = 'failed'


def test_an_environment_that_never_logged_in_keeps_the_old_check(manager, monkeypatch):
    # 从没登录成功过的新环境：不算账号异常，按页面问题暂停，登录好后由原来的只读检查继续。
    j = _runner_job(manager); session, _ = _observe(manager, monkeypatch, j, LOGIN)
    with pytest.raises(SourcingError) as caught: manager.call(session.observe(False))
    assert (caught.value.error_level, caught.value.error_code) == ('page', 'login_required') and not ai.current(manager.db)
    j['status'] = 'failed'


def test_admin_login_session_does_not_count(manager, monkeypatch):
    _seen_before(manager); j = {**_runner_job(manager), 'id': 'b' * 32, 'mode': 'login', 'account_runner': False}
    manager.jobs = {j['id']: j}
    session, _ = _observe(manager, monkeypatch, j, LOGIN)
    manager.call(session.observe(False)); assert not ai.current(manager.db)
    j['status'] = 'succeeded'


@pytest.mark.parametrize('reason', ['login_required', 'verification_required'])
def test_selection_recovery_meeting_the_login_page_stops_the_same_way(manager, reason):
    # 恢复核验、读会话先看到登录页时，不走“会话核验未通过”的暂停，也不等三次。
    from cloakup.selection_recovery import failure
    _seen_before(manager); j = _runner_job(manager); case = {'id': 'c1', 'job': {'label': '岗位'}, 'candidates': {}}
    failure(manager, j, case, ChatSelectionUnavailable('登录已失效，未刷新页面', stage='recover_guard', reason=reason))
    assert manager.account_execution.members()[0]['history'][-1]['reason'] == 'platform_risk_notice' and ai.current(manager.db)['open']
    with pytest.raises(PlatformRiskNotice): manager.call(manager.checkpoint(j))
    j['status'] = 'failed'


def _run_world(manager, monkeypatch, error):
    """真实的 _execute 收尾：执行器跑到一半抛出 error。"""
    _seen_before(manager); ids = _two_platform_world(manager, monkeypatch); monkeypatch.undo()
    monkeypatch.setattr(web.Workbench, '_check_startable', lambda self, tid: ([ids[tid]], [ids[tid]]))
    async def boom(m, job, session): raise error
    async def start(self, job, session): return None
    monkeypatch.setattr(web, 'run_autopilot', boom); monkeypatch.setattr(web.Workbench, 'start_browser', start)
    monkeypatch.setattr(web.Workbench, 'browser_alive', lambda self, session: False)
    async def planned(self, tid, conversation=False): return None
    monkeypatch.setattr(web.Workbench, 'generate_definition_plan', planned)
    monkeypatch.setattr(manager.definitions, 'get', lambda tid: {'plan': {'steps': []}, **manager.db.get('task', tid)})
    return ids


def test_page_level_login_error_from_any_adapter_ends_the_run_as_an_incident(manager, monkeypatch, liepin_adapter):
    # 代办、读推荐、绑定职位等在页面适配里先报“登录表单”：同样结束并记一次，不排自动重启、不走约 10 分钟的自动检查。
    _run_world(manager, monkeypatch, SourcingError('BOSS 已显示登录表单，请在专用窗口重新登录后继续；未执行联系', error_level='page', error_code='login_required'))
    async def scenario():
        out = await manager.start_account_task('boss-task'); await asyncio.wait_for(manager.tasks[out['id']], 10); return manager.jobs[out['id']]
    job = manager.call(scenario()); member = _member_by(manager, 'boss-task')
    assert job['status'] == 'failed' and '登录失效' in job['error'] and '登录 BOSS' in job['error']
    assert member['status'] == 'paused' and member['history'][-1]['reason'] == 'platform_risk_notice' and not member.get('page_pause')
    assert not (member.get('auto_restart') or {}).get('next_at') and ai.current(manager.db)['count'] == 1


def _stopped(manager, monkeypatch):
    _seen_before(manager); ids = _two_platform_world(manager, monkeypatch)
    out = manager.call(manager.start_account_task('boss-task')); job = manager.jobs[out['id']]
    assert manager.access_problem_stop(job, 'login_required'); job['status'] = 'failed'
    return ids


@pytest.mark.parametrize('reason', ['auto_restart_after_error', 'auto_resume_after_restart', 'page_recovered', web.AUTO_RELEASE_REASON])
def test_no_automatic_path_resumes_the_task(manager, monkeypatch, liepin_adapter, reason):
    _stopped(manager, monkeypatch)
    with pytest.raises(StartBlocked): manager.call(manager.start_account_task('boss-task', actor='system', reason=reason))
    # 任务记录上没有这次提示的（例如当时已停止、后来重新加入的）同样拒绝：以账号记录为准。
    member = _member_by(manager, 'boss-task'); member.pop('platform_risk'); manager.db.put('account_task', 'boss-task', member)
    with pytest.raises(StartBlocked): manager.call(manager.start_account_task('boss-task', actor='system', reason=reason))
    manager.call(manager.start_account_task('lp-task', actor='system', reason=reason))   # 猎聘照常
    _finish(manager)


def test_admin_resume_starts_with_a_read_only_round_then_low_speed(manager, monkeypatch, liepin_adapter):
    ids = _stopped(manager, monkeypatch)
    before = time.time(); out = manager.call(manager.start_account_task('boss-task')); job = manager.jobs[out['id']]
    assert job['restart_readonly'] == [ids['boss-task']] and ai.current(manager.db)['resumed_at'] >= before
    assert ai.current(manager.db)['open']
    manager.incident_round_done('boss', time.time())
    doc = ai.current(manager.db); assert not doc['open'] and ai.limited(manager.db)
    assert any('低速' in e['message'] and '次日' not in e['message'] and '24 点' in e['message'] for e in job['events'])
    # 登录又掉：7 天内第二次，管理员也不能恢复。
    assert manager.access_problem_stop(job, 'verification_required'); job['status'] = 'failed'
    assert ai.current(manager.db)['count'] == 2 and '7 天内第二次' in job['events'][-1]['message']
    with pytest.raises(StartBlocked, match='7 天内第二次'): manager.call(manager.start_account_task('boss-task'))
    _finish(manager)


def test_resuming_too_early_is_still_the_same_incident(manager, monkeypatch, liepin_adapter):
    _stopped(manager, monkeypatch)
    job = manager.jobs[manager.call(manager.start_account_task('boss-task'))['id']]
    assert manager.access_problem_stop(job, 'login_required'); job['status'] = 'failed'
    doc = ai.current(manager.db); assert doc['open'] and doc['count'] == 1 and not doc.get('low_speed_until')
    manager.call(manager.start_account_task('boss-task')); _finish(manager)


def test_a_pause_left_from_before_the_update_waits_for_the_admin(tmp_path, monkeypatch):
    # 更新前因登录失效暂停、等自动检查的任务：更新后同样只能管理员恢复；不算一次异常。
    m = web.Workbench(tmp_path); m.attention_monitor_future.cancel(); _seen_before(m)
    item = m.account_execution.set_task('task', ['c1'], 'running', actor='admin', reason='start_or_resume')
    item = m.account_execution.set_task('task', ['c1'], 'paused', reason='executor_error:SourcingError')
    item['page_pause'] = {'reason': 'login_required', 'at': item['history'][-1]['at'], 'run_id': 'r'}; m.db.put('account_task', 'task', item); m.close()
    m = web.Workbench(tmp_path); m.attention_monitor_future.cancel()
    try:
        member = m.account_execution.members()[0]
        assert member['history'][-1]['reason'] == 'platform_risk_notice' and web.risk_unacknowledged(member)
        doc = ai.current(m.db); assert doc['open'] and doc['count'] == 0
    finally: m.close()


@pytest.mark.parametrize('ever', [True, False])
async def test_timed_check_of_a_draft_pause_turns_into_an_incident_when_it_sees_the_login_page(tmp_path, monkeypatch, ever):
    from cloakup import autopilot
    from test_selection_recovery import _check_due, _problem_world
    w = _problem_world(tmp_path, monkeypatch); w.guard_result = 'login_required'
    w.manager.platform_risk_stop = lambda job, notice, **kw: web.Workbench.platform_risk_stop(w.manager, job, notice, **kw)
    await _check_due(w)
    if not ever:   # 从没登录过的环境照原来的检查
        await autopilot.recheck_page_problem_pauses(w.manager, w.job, w.session)
        assert w.account.members()[0]['history'][-1]['reason'] == 'selection_blocked:draft_present'; return
    w.db.put('case', 'seen', {'id': 'seen', 'candidates': {'x': {'conversation': {'chat_id': '1'}}}})
    with pytest.raises(PlatformRiskNotice): await autopilot.recheck_page_problem_pauses(w.manager, w.job, w.session)
    member = w.account.members()[0]
    assert member['history'][-1]['reason'] == 'platform_risk_notice' and member['platform_risk']['level'] == 'access' and ai.current(w.db)['open']


def test_todo_says_what_happened_and_closes_after_the_admin_resumes(manager, monkeypatch, liepin_adapter):
    _stopped(manager, monkeypatch)
    def todos(): return [t for t in manager.db.list('attention') if t.get('kind') == 'platform_risk_notice' and t.get('status') != 'resolved']
    manager.attention.reconcile(list(manager.jobs.values()), manager.cases.list()); [todo] = todos()
    text = todo['title'] + todo['detail']
    assert 'BOSS' in text and '登录失效' in text and '第 1 次' in text and '点“继续”' in text and '低速' in text and '风险提示' not in todo['title']
    assert '人工' in text   # 低速期内要人登录看一遍来信
    manager.call(manager.start_account_task('boss-task')); manager.attention.reconcile(list(manager.jobs.values()), manager.cases.list())
    assert not todos(); _finish(manager)


def test_login_loss_does_not_block_handing_the_account_over(manager, monkeypatch, liepin_adapter):
    from cloakup import account_handover as ah
    _stopped(manager, monkeypatch)
    codes = {r['code'] for r in ah.refusals(manager, 'boss')}
    assert 'risk_hold' not in codes and 'risk_cooldown' not in codes


def test_automatic_errands_wait_for_the_admin(manager, monkeypatch, liepin_adapter):
    from cloakup.browser_errands import _platform_hold
    assert _platform_hold(manager, 'boss') is None
    _stopped(manager, monkeypatch); assert '点“继续”' in _platform_hold(manager, 'boss')
    manager.call(manager.start_account_task('boss-task')); assert _platform_hold(manager, 'boss') is None
    _finish(manager)


def test_new_account_login_after_a_handover_is_noted_when_the_first_round_finishes(manager):
    # 交接后直接在执行浏览器里登录、没走“登录”会话的：第一轮正常做完就算登录好了，否则以后掉登录一直不算账号异常。
    manager.db.put('account_handover', 'h1', {'id': 'h1', 'platform': 'boss', 'state': 'waiting_login'})
    manager.db.put('account_handover_current', 'boss', {'id': 'h1'})
    manager.incident_round_done('boss', time.time())
    assert manager.db.get('account_handover', 'h1')['state'] == 'done'


def test_daily_report_recognises_the_incident_events(manager):
    from cloakup import daily_report as dr
    _seen_before(manager)
    manager.account_execution.set_task('a', ['case'], 'running', actor='admin', reason='start_or_resume')
    job = _runner_job(manager); manager.access_problem_stop(job, 'login_required')
    assert dr._classify(job['events'][-1]) == ('platform_risk', 'stopped')
    ai.resumed(manager.db); events = []
    manager.runner_event = lambda kind, message, **kw: events.append({'kind': kind or 'step', 'message': message})
    manager.incident_round_done('boss', time.time() + 1)
    assert dr._classify(events[-1]) == ('platform_risk', 'auto_recovered')
