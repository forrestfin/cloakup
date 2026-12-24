"""12-24 issue #86：合并前审阅复现过的边界情形（用真实的 WebSession／Workbench，不替换导航和准入）。"""
import asyncio
import time
from types import SimpleNamespace as NS

import pytest

import cloakup.workbench as web
from cloakup import account_handover as ah, account_incident as ai, autopilot as ap, page_health as ph
from cloakup.access import PlatformRiskNotice
from cloakup.account_execution import ActionBudgetExhausted, ScrollLimited
from cloakup.browser import BrowserSession
from cloakup.sourcing import CaseStore, SourcingError
from cloakup.storage import Database
from test_account_handover import _world as _handover_world
from test_boss_access_recovery import _run_world, _stopped, manager  # noqa: F401
from test_page_health import Browser, frame, world  # noqa: F401
from test_workbench import _member_by


def test_blank_recommend_page_is_rechecked_by_the_stopped_run_s_own_session(manager, monkeypatch, liepin_adapter):  # noqa: F811
    # 出错停下的运行还记着岗位，任务已暂停：原来 2 小时后的导航被“岗位任务已暂停”拦下，永远恢复不了。
    ids = _run_world(manager, monkeypatch, None); acts = []; starts = []
    async def boom(m, job, session): job['active_case_id'] = ids['boss-task']; raise SourcingError('空白', error_level='page', error_code='page_blank')
    monkeypatch.setattr(web, 'run_autopilot', boom)
    async def scenario():
        out = await manager.start_account_task('boss-task'); await asyncio.wait_for(manager.tasks[out['id']], 10); return manager.jobs[out['id']]
    job = manager.call(scenario()); session = web.WebSession(manager, job); session.page = NS(url=ph.RECOMMEND_URL)
    async def act(self, kind, fn): acts.append(kind)
    async def none(*a, **k): return None
    async def fine(*a, **k): return {'healthy': True, 'reason': None, 'needs_admin': False, 'has_draft': False}
    async def start(tid, *, actor, reason): starts.append((tid, actor, reason))
    monkeypatch.setattr(BrowserSession, '_act', act); monkeypatch.setattr(web.WebSession, 'check_risk_flash', none)
    monkeypatch.setattr(ph, '_settle', fine); monkeypatch.setattr(ap, '_chat_guard', none)
    monkeypatch.setattr(manager, 'resume_blocker', lambda t: None); monkeypatch.setattr(manager, 'start_account_task', start)
    monkeypatch.setattr('cloakup.task_policy.boss_window_status', lambda *a, **k: {'allowed': True})  # 不受跑测试的钟点影响
    db = manager.account_execution.db; db.put(ph.BLANK, 'boss', {**ph.blank_doc(db), 'refreshes': 1, 'kind': 'recommend', 'cause': 'loading_stuck'})
    manager.call(ap.recheck_blank_pause(manager, job, session)); db.put(ph.BLANK, 'boss', {**ph.blank_doc(db), 'next_at': time.time() - 1, 'result': 'checking'})
    manager.call(ap.recheck_blank_pause(manager, job, session))
    assert acts == ['navigate'] and starts == [('boss-task', 'system', 'page_recovered')] and ph.blank_doc(db)['result'] == 'resumed'
    assert job['active_case_id'] == ids['boss-task'] and _member_by(manager, 'boss-task')['status'] == 'paused'


@pytest.mark.parametrize('state,expected', [({'reason': 'login_required', 'needs_admin': True, 'has_draft': False}, '登录'), ({'reason': None, 'needs_admin': False, 'has_draft': True}, '没发出去的文字')])
async def test_recheck_never_leaves_a_login_page_or_a_draft(monkeypatch, state, expected):
    navs = []; seen = []
    async def navigate(url): navs.append(url)
    async def settle(session, kind): return {'healthy': False, **state}
    monkeypatch.setattr(ph, '_settle', settle); monkeypatch.setattr(ap, '_raise_access_problem', lambda m, P, reason: seen.append(reason))
    why = await ap._look_again(NS(), NS(), NS(page=NS(url='https://www.zhipin.com/web/user/'), navigate=navigate), 'recommend')
    assert expected in why and navs == [] and seen == [state['reason']]


def test_blank_page_met_by_an_errand_stops_the_run_too(manager, monkeypatch):  # noqa: F811
    from cloakup import boss_jobs, browser_errands as be
    async def none(s): return None
    async def blank(s): raise SourcingError('BOSS 推荐牛人页一直停在“加载中”', error_level='page', error_code='page_blank')
    monkeypatch.setattr(be, '_chat_blocker', none); monkeypatch.setattr(boss_jobs, 'read_published', blank); monkeypatch.setattr(manager, 'event', lambda *a: None)
    record = {'id': 'e1', 'kind': 'job_list', 'status': 'pending', 'platform': 'boss'}; manager.db.put(be.KIND, 'e1', record)
    with pytest.raises(SourcingError) as caught: manager.call(be._run_one(manager, {'id': 'r'}, NS(), record, 'executor'))
    assert caught.value.error_code == 'page_blank' and manager.db.get(be.KIND, 'e1')['status'] == 'failed'


def test_handover_drops_the_old_account_s_incident_but_not_a_running_low_speed(tmp_path, liepin_adapter):
    # 不清掉的话：没点“继续”不能重新绑定职位，没重新绑定又点不了“继续”。
    m = _handover_world(tmp_path); ai.note(m.db, 'login_required', now=4000.0); snap = ah.snapshot(m, 'boss')
    ah.apply(m, 'boss', 'h1', 5000.0, snap); assert ai.current(m.db) == {} and not ai.waiting_for_admin(m.db)
    ah.restore(m, snap); assert ai.waiting_for_admin(m.db)
    ai.resumed(m.db, 4100.0); ai.close(m.db, 4200.0, now=4300.0); low = ai.current(m.db)['low_speed_until']
    ah.apply(m, 'boss', 'h2', 5000.0, ah.snapshot(m, 'boss'))
    assert ai.limited(m.db, 5001.0) and not ai.limited(m.db, low + 1) and not ai.current(m.db).get('at')


def test_a_continue_that_did_not_start_anything_does_not_count(manager, monkeypatch, liepin_adapter):  # noqa: F811
    _stopped(manager, monkeypatch)
    monkeypatch.setattr(web, 'busy_on', lambda m, p: {'id': 'x', 'mode': 'login', 'status': 'waiting'})
    with pytest.raises(ValueError, match='占用'): manager.call(manager.start_account_task('boss-task'))
    assert ai.waiting_for_admin(manager.db) and _member_by(manager, 'boss-task')['status'] == 'paused'


@pytest.mark.parametrize('error', [ScrollLimited(9e9), SourcingError('到达任务执行边界')])
async def test_an_interrupted_recheck_keeps_the_new_message_mark_and_waits_for_the_burst(tmp_path, monkeypatch, error):
    store = CaseStore(tmp_path, Database(tmp_path)); case = store.create('https://www.zhipin.com/web/chat/job/edit?encryptId=x', '岗位')
    case.update(deferred_chat_ids=['1-0'], deferred_chat_preview={'1-0': 'old'}); store.save(case); order = []
    async def wait(*a): order.append('wait')
    async def recheck(*a): order.append('open'); raise error
    monkeypatch.setattr(ap, 'wait_for_burst', wait); monkeypatch.setattr(ap, 'recheck_deferred_chat', recheck)
    for run in (ap._recheck_withdrawn_chat, ap._recheck_active_deferred_chat):
        with pytest.raises(SourcingError): await run(NS(cases=store), {'params': {}}, NS(), store.load(case['id']), {'chat_id': '1-0', 'text': '王 新消息 您好', 'unread': True})
        assert store.load(case['id'])['deferred_chat_preview'] == {'1-0': 'old'}
    assert order == ['wait', 'open'] * 2


async def test_a_refresh_refused_by_the_budget_is_not_counted(world, tmp_path):  # noqa: F811
    b = Browser([[frame(text_len=10, loading=True)]]); world.install(b); b.manager = NS(db=Database(tmp_path))
    async def refused(url): raise ActionBudgetExhausted('navigate', 9e9)
    b.navigate = refused
    with pytest.raises(ActionBudgetExhausted): await ph.heal(b, 'chat')
    assert ph.blank_doc(b.manager.db)['refreshes'] == 0


async def test_page_turning_blank_after_a_reload_is_not_reloaded_again(world):  # noqa: F811
    b = Browser([[frame(text_len=10, loading=True)]], url='https://www.zhipin.com/web/chat/else'); world.install(b)
    result = await ph.heal(b, 'chat')
    assert b.navs == 1 and result['blank'] and result['steps'] == ['reload']


async def test_login_met_at_the_recheck_raises_the_platform_stop(monkeypatch):
    async def settle(session, kind): return {'healthy': False, 'reason': 'login_required', 'needs_admin': True, 'has_draft': False}
    def stop(m, P, reason): raise PlatformRiskNotice('登录失效')
    monkeypatch.setattr(ph, '_settle', settle); monkeypatch.setattr(ap, '_raise_access_problem', stop)
    with pytest.raises(PlatformRiskNotice): await ap._look_again(NS(), NS(), NS(page=NS(url='https://www.zhipin.com/web/user/')), 'recommend')
