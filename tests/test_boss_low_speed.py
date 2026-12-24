"""12-24 issue #86：BOSS 账号异常恢复后低速到次日 24 点（设计 4.3）。现场：12-24 17:24 自动恢复后约 11 分钟操作 61 次，17:35 被拦。"""
import asyncio
import time
from datetime import datetime
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest

from cloakup import account_execution as ax, account_incident as ai, boss_chat
from cloakup.account_execution import AccountExecution, ActionBudgetExhausted, ScrollLimited
from cloakup.storage import Database

NOON = datetime(2026, 12, 24, 14, 5, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()


@pytest.fixture
def low(tmp_path):
    db = Database(tmp_path); ai.note(db, 'login_required', now=NOON - 100); ai.resumed(db, NOON - 50); ai.close(db, NOON - 40, now=NOON)
    return AccountExecution(db)


def test_low_speed_takes_the_smallest_limits_until_midnight_of_the_next_day(low):
    state = low.action_budget(NOON)
    assert (state['hour_limit'], state['day_limit'], state['navigate_limit']) == (20, 100, 4)
    end = datetime(2026, 12, 26, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
    assert low.action_budget(end - 1)['hour_limit'] == 20 and low.action_budget(end + 1)['hour_limit'] > 20
    assert low.action_budget(NOON, env='liepin:default')['hour_limit'] != 20


def test_a_lower_configured_limit_still_wins(low, monkeypatch):
    monkeypatch.setattr(ax, '_level_limit', lambda env, db, field, configured, ceiling: 3)
    assert ax.action_limits(db=low.db, now=NOON) == (3, 3) and ax.navigation_limit(db=low.db, now=NOON) == 3


def test_scrolling_down_is_capped_at_five_screens_an_hour_but_the_top_is_free(low):
    for i in range(5): low.spend_action('scroll_down', now=NOON + i)
    with pytest.raises(ScrollLimited) as hit: low.spend_action('scroll_down', now=NOON + 6)
    assert isinstance(hit.value, ActionBudgetExhausted) and hit.value.next_at == datetime(2026, 12, 24, 15, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
    low.spend_action('scroll', now=NOON + 7); assert low.action_budget(NOON + 8)['hour_used'] == 6
    low.spend_action('scroll_down', now=hit.value.next_at + 1)


def test_normal_speed_does_not_cap_scrolling_or_bursts(tmp_path):
    account = AccountExecution(Database(tmp_path))
    for i in range(12): account.spend_action('scroll_down', now=NOON + i)
    assert account.burst_until(NOON + 13) is None


def test_ten_actions_in_ten_minutes_hold_the_next_conversation_and_the_next_round(low):
    for i in range(9): low.spend_action('click', now=NOON + i * 10)
    assert low.burst_until(NOON + 100) is None
    low.spend_action('click', now=NOON + 100)
    assert low.burst_until(NOON + 101) == NOON + 600   # 最早一次满 10 分钟就少于 10 次
    assert low.burst_until(NOON + 601) is None
    low.spend_action('click', now=NOON + 102)          # 已经开始的会话照常做完，不拦动作


def test_next_round_waits_with_its_own_reason(low, monkeypatch):
    monkeypatch.setattr(low, '_availability', lambda *a, **k: {'allowed': True})
    for i in range(10): low.spend_action('click', now=NOON + i)
    state = low.round_availability('c', NOON + 20)
    assert state['allowed'] is False and state['state'] == 'action_budget_burst' and state['next_at'] == NOON + 600 and '低速' in state['reason']
    assert low.availability('c', NOON + 20)['allowed']


# ---- 列表滚动到上限：按“这次没看到”处理，不算找不到，不计失败 ----
def _list_session(room):
    left = {'n': room}
    def spend(kind, **kw):
        if kind != 'scroll_down': return
        if not left['n']: raise ScrollLimited(NOON + 3600)
        left['n'] -= 1
    s = NS(spend_page_action=spend, pacer=None); boss_chat.begin_list_round(s, 1, ['9-0']); return s


@pytest.fixture
def list_page(monkeypatch):
    async def sleep(_): pass
    monkeypatch.setattr(boss_chat.asyncio, 'sleep', sleep)
    calls = []
    async def evaluate(session, expr):
        if expr == boss_chat.ROWS_JS: return [{'chat_id': '1-0', 'text': 'x'}]
        calls.append(expr); return {'pos': 1, 'end': False, 'moved': True}
    monkeypatch.setattr(boss_chat, 'evaluate', evaluate); return calls


def test_scroll_cap_keeps_the_rows_already_read(list_page):
    s = _list_session(5)
    rows = asyncio.run(boss_chat.include_chat_rows(s, [{'chat_id': '1-0', 'text': 'x'}], ['9-0']))
    assert [r['chat_id'] for r in rows] == ['1-0'] and boss_chat.scroll_capped(s)
    boss_chat.begin_list_round(s, 2); assert not boss_chat.scroll_capped(s)


def test_a_conversation_beyond_the_cap_is_a_wait_not_a_missing_row(list_page, monkeypatch):
    s = _list_session(2)
    async def open_menu(session): return [{'chat_id': '1-0', 'text': 'x'}]
    monkeypatch.setattr(boss_chat, 'open_menu', open_menu)
    with pytest.raises(ScrollLimited): asyncio.run(boss_chat.open_conversation(s, '9-0', '甲', '岗位'))


# ---- 执行器 ----
def test_wait_between_conversations_is_in_place_and_ends_with_the_burst(monkeypatch):
    from cloakup import autopilot
    held = [NOON + 5] * 4 + [None]; slept = []; events = []
    async def sleep(s): slept.append(s)
    async def checkpoint(job): pass
    monkeypatch.setattr(autopilot.asyncio, 'sleep', sleep)
    account = NS(burst_until=lambda **kw: held.pop(0), can_send=lambda cid, **kw: True)
    manager = NS(account_execution=account, checkpoint=checkpoint, event=lambda job, kind, message: events.append(message), persist=lambda job: None)
    asyncio.run(autopilot.wait_for_burst(manager, {'account_runner': True}, {'id': 'c'}, NS(platform='boss')))
    assert len(slept) == 2 and len(events) == 1 and '低速' in events[0]


def test_wait_between_conversations_stops_when_the_task_may_no_longer_run(monkeypatch):
    from cloakup import autopilot
    from cloakup.sourcing import SourcingError
    async def checkpoint(job): pass
    account = NS(burst_until=lambda **kw: NOON, can_send=lambda cid, **kw: False)
    manager = NS(account_execution=account, checkpoint=checkpoint, event=lambda *a: None, persist=lambda job: None)
    with pytest.raises(SourcingError): asyncio.run(autopilot.wait_for_burst(manager, {'account_runner': True}, {'id': 'c'}, NS(platform='boss')))


def test_liepin_never_waits():
    from cloakup import autopilot
    asyncio.run(autopilot.wait_for_burst(NS(), {'account_runner': True}, {'id': 'c'}, NS(platform='liepin')))


def test_unseen_targets_are_set_aside_instead_of_failing_the_round(tmp_path):
    # 恢复后的只读轮有一条老会话在 5 屏以外：先放下这一条，这一轮照样算做完（否则异常永远结束不了）。
    from cloakup import autopilot
    from cloakup.sourcing import CaseStore
    store = CaseStore(tmp_path); case = store.create('https://www.zhipin.com/web/chat/job/edit?encryptId=x', '岗位')
    job = {'selection_recovery': {case['id']: {'status': 'retrying', 'failures': ['9-0'], 'chat_attempts': {'9-0': 1}}}}
    autopilot.set_aside_unseen(store, job, case['id'], {'9-0'})
    fresh = store.load(case['id'])
    assert fresh['deferred_chat_ids'] == ['9-0'] and fresh['deferred_chat_next_at']['9-0'] > time.time() and not fresh.get('deferred_chat_failures')
    assert job['selection_recovery'][case['id']]['failures'] == []


def test_first_contact_run_is_refused_during_low_speed(tmp_path, monkeypatch):
    import cloakup.workbench as web
    manager = web.Workbench(tmp_path)
    try:
        ai.note(manager.db, 'login_required'); ai.resumed(manager.db); ai.close(manager.db, time.time() + 1)
        code, text = web.Workbench.run_blocker(manager, 'boss_contact')
        assert code == 'low_speed' and '不首聊' in text
    finally: manager.close()


def test_daily_report_and_home_page_know_the_low_speed_wait():
    from cloakup import daily_report as dr, today
    from cloakup.autopilot import BURST_WAIT_MESSAGE, LOW_SPEED_NO_OUTREACH
    assert dr._classify({'kind': 'step', 'message': BURST_WAIT_MESSAGE}) == ('action_budget', 'waiting')
    assert dr._classify({'kind': 'step', 'message': LOW_SPEED_NO_OUTREACH})[0] == 'platform_risk'
    status, text, _ = today._status({'status': 'running'}, ['c'], lambda cid: {'state': 'action_budget_burst', 'next_at': NOON}, [], ZoneInfo('Asia/Shanghai'))
    assert status == 'resting' and '低速' in text


@pytest.mark.parametrize('slow', [True, False])
def test_used_up_day_todo_names_the_low_speed_limit(low, tmp_path, monkeypatch, slow):
    from cloakup.attention import AttentionStore
    account = low
    account.db.put('account_incident', 'boss', {'id': 'boss', 'open': False, 'low_speed_until': time.time() + 3600 if slow else 0})
    monkeypatch.setattr(AccountExecution, 'action_budget', lambda self, now=None, env=None: {'exhausted': 'day' if env is None else None, 'day_limit': 100, 'day': '2026-12-24'})
    todo = next(t for t in AttentionStore(account.db).reconcile([], []) if t['kind'] == 'action_budget')
    assert ('低速期' in todo['detail']) is slow
