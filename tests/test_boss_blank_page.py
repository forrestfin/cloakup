"""12-24 issue #86 现场：12-23 10:27 推荐牛人页空白，系统反复刷新、重开标签页，33 分钟后登录失效。
改为：只刷新 1 次，仍空白就暂停整个 BOSS 任务，约 2 小时后再看一次；每天最多这样自动恢复 1 次。"""
import asyncio

import pytest

from cloakup import account_incident, autopilot as ap, page_health as ph
from cloakup.access import PlatformRiskNotice
from cloakup.attention import AttentionStore
from cloakup.selection_recovery import blank_paused, page_blocked, recheckable_problem
from cloakup.sourcing import SourcingError
from test_boss_access_recovery import _run_world, manager  # noqa: F401
from test_selection_recovery import STUCK, _page_blocked_world
from test_workbench import _member_by

BLANK = {'healthy': False, 'reason': 'loading_stuck', 'cause': 'loading_stuck', 'needs_admin': False, 'has_draft': False, 'exhausted': True, 'blank': True, 'steps': ['reload']}


def _world(tmp_path, monkeypatch, *, kind='chat', refreshes=1, resumes=0, **kw):
    w = _page_blocked_world(tmp_path, monkeypatch, reason='executor_error:SourcingError', health=None, **kw)
    member = w.account.members()[0]
    w.db.put('account_task', 'task', {**member, 'page_pause': {'reason': 'page_blank', 'at': member['history'][-1]['at'], 'run_id': 'run'}})
    w.db.put(ph.BLANK, 'boss', {**ph.blank_doc(w.db), 'refreshes': refreshes, 'resumes': resumes, 'kind': kind, 'cause': 'loading_stuck', 'at': w.now[0]})
    w.navs = []
    async def navigate(url): w.navs.append(url); w.session.page.url = url
    async def settle(session, kind): return {'healthy': True}
    w.session.navigate = navigate; monkeypatch.setattr(ph, '_settle', settle)
    return w


def _todos(w): return [t for t in AttentionStore(w.db).reconcile([], []) if t['kind'] == 'browser_health' and t['status'] != 'resolved']
async def _check(w): return await ap.recheck_blank_pause(w.manager, w.job, w.session)


def test_a_blank_page_pauses_the_whole_boss_task_and_is_not_restarted_12_23(manager, monkeypatch, liepin_adapter):  # noqa: F811
    _run_world(manager, monkeypatch, SourcingError('BOSS 推荐牛人页一直停在“加载中”', error_level='page', error_code='page_blank'))
    async def scenario():
        out = await manager.start_account_task('boss-task'); await asyncio.wait_for(manager.tasks[out['id']], 10); return manager.jobs[out['id']]
    assert manager.call(scenario())['status'] == 'failed'; member = _member_by(manager, 'boss-task')
    assert member['status'] == 'paused' and blank_paused(member) and not page_blocked(member) and not recheckable_problem(member)
    assert not (member.get('auto_restart') or {}).get('next_at') and not account_incident.current(manager.account_execution.db)  # 空白本身不算账号异常


async def test_it_is_looked_at_again_after_two_hours_and_resumed(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch); at = w.now[0]
    await _check(w); w.now[0] = at + 7100; await _check(w)
    assert w.heals == [] and w.starts == [] and '再看一次' in _todos(w)[0]['detail']
    w.now[0] = at + 7200 * 1.25 + 1; await _check(w)
    assert w.heals == [('chat', True)] and w.starts == [('task', 'system', 'page_recovered')] and any('系统已自动恢复任务' in e for e in w.events)
    assert ph.blank_doc(w.db)['resumes'] == 1 and _todos(w) == []


async def test_a_blank_recommend_page_is_rechecked_there_and_ends_on_the_chat_page(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch, kind='recommend'); await _check(w); w.now[0] += 9001; await _check(w)
    assert w.heals == [('recommend', True)] and w.navs == [ph.RECOMMEND_URL, ph.CHAT_URL] and len(w.starts) == 1


async def test_still_blank_two_hours_later_waits_for_the_admin(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch, heal=BLANK); await _check(w); w.now[0] += 9001
    for _ in range(3): await _check(w); w.now[0] += 9001
    assert len(w.heals) == 1 and w.starts == [] and '不再自动检查' in _todos(w)[0]['detail'] and sum('已停止自动检查' in e for e in w.events) == 1


@pytest.mark.parametrize('used', [{'resumes': 1}, {'refreshes': 3}])
async def test_second_blank_of_the_day_or_used_up_refreshes_go_straight_to_the_admin(tmp_path, monkeypatch, used):
    w = _world(tmp_path, monkeypatch, **used); await _check(w); w.now[0] += 9001; await _check(w)
    assert w.heals == [] and w.starts == [] and '不再自动检查' in _todos(w)[0]['detail']


async def test_login_page_seen_at_the_recheck_becomes_an_account_incident(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch, heal={'healthy': False, 'reason': 'login_required', 'needs_admin': True, 'has_draft': False}); seen = []
    monkeypatch.setattr(ap, '_risk_stop', lambda m, j, notice: (_ for _ in ()).throw(PlatformRiskNotice(notice)))
    w.manager.access_problem_stop = lambda job, code, **kw: seen.append(code) or True
    monkeypatch.setattr(account_incident, 'ever_logged_in', lambda *a, **kw: True)
    await _check(w); w.now[0] += 9001
    with pytest.raises(PlatformRiskNotice): await _check(w)
    assert w.starts == []


async def test_blank_found_while_recovering_a_chat_follows_the_same_rule(tmp_path, monkeypatch):
    w = _page_blocked_world(tmp_path, monkeypatch, health={**STUCK, 'blank': True})
    await ap.heal_paused_tasks(w.manager, w.job, w.session)
    assert w.heals == [] and blank_paused(w.account.members()[0]) and not page_blocked(w.account.members()[0])
