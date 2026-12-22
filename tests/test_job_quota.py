import time
from types import SimpleNamespace as NS

from cloakup import job_quota as jq
from cloakup.autonomy import day_key


def _store(cases):
    return NS(list=lambda: cases)


def _case(cid, claims=0, intent='first_contact', **extra):
    now = time.time()
    outbox = [{'intent': intent, 'status': 'sent', 'claimed_at': now} for _ in range(claims)]
    return {'id': cid, 'candidates': {'p': {'outbox': outbox}}, **extra}


def _task(members, limit=20, tid='t1'):
    return {'id': tid, 'config': {'members': members, 'case_ids': [m['case_id'] for m in members], 'execution': {'daily_new_limit': limit}}}


def test_task_target_uses_the_whole_limit_every_day():
    # 11-25 17:4x 管理员：每天要把首聊额度用完（原为上限的 75%～100%，当天上限 20 只开了 15）。
    # 11-28 警告后降强度：配置 20 的旧任务按账号每天上限 8 算。
    assert all(jq.task_target('t%d' % i, 20, '2026-11-%02d' % d) == 8 for i in range(20) for d in range(1, 29))
    assert jq.task_target('t1', 0, '2026-11-24') == 0 and jq.task_target('t1', 1, '2026-11-24') == 1 and jq.task_target('t1', 7, '2026-11-24') == 7


def test_allocate_by_weight_largest_remainder():
    assert jq.allocate(10, {'a': 3, 'b': 1}) == {'a': 8, 'b': 2}
    first = jq.allocate(7, {'a': 1, 'b': 1, 'c': 1})
    assert sum(first.values()) == 7 and sorted(first.values()) == [2, 2, 3] and first == jq.allocate(7, {'c': 1, 'b': 1, 'a': 1})
    assert jq.allocate(0, {'a': 1}) == {'a': 0} and jq.allocate(5, {}) == {}


def _limit_for(target, day='2026-11-24', tid='t1'):
    # 找一个当天目标恰为 target 的上限，便于按份额断言
    return next(n for n in range(1, 21) if jq.task_target(tid, n, day) == target)


def test_pick_prefers_lowest_share_ratio():
    day = '2026-11-24';limit = _limit_for(8, day)
    assert jq.allocate(8, {'a': 3, 'b': 1}) == {'a': 6, 'b': 2}
    # 比值 a=3/6, b=1/2 相等时取权重大的 a；b 比值更低时选 b
    assert jq.pick_case('t1', limit, {'a': 3, 'b': 1}, {'a': 3, 'b': 1}, set(), day) == 'a'
    assert jq.pick_case('t1', limit, {'a': 3, 'b': 1}, {'a': 4, 'b': 1}, set(), day) == 'b'
    assert jq.pick_case('t1', limit, {'a': 3, 'b': 1}, {'a': 1, 'b': 1}, set(), day) == 'a'


def test_exhausted_job_yields_share():
    day = '2026-11-24';limit = _limit_for(8, day)
    # b 当天无人可联系，a 份额已满但任务未达目标：b 让出的额度给 a
    assert jq.pick_case('t1', limit, {'a': 3, 'b': 1}, {'a': 6, 'b': 0}, {'b'}, day) == 'a'
    assert jq.pick_case('t1', limit, {'a': 3, 'b': 1}, {'a': 6, 'b': 0}, {'a', 'b'}, day) is None


def test_task_target_reached_returns_none():
    day = '2026-11-24';limit = _limit_for(8, day)
    assert jq.pick_case('t1', limit, {'a': 3, 'b': 1}, {'a': 6, 'b': 2}, set(), day) is None
    assert jq.pick_case('t1', 0, {'a': 1}, {}, set(), day) is None


def test_withdraw_and_readd_same_day_keeps_usage():
    # 当天 b 已占位 2 次后撤下再加回：任务合计仍算上 b 的占位，不会因撤下而重新发满额度
    day = day_key();cases = [_case('a', 3), _case('b', 2)];store = _store(cases)
    limit = 20;target = jq.task_target('t1', limit, day)
    cases[0]['candidates']['p']['outbox'] += [{'intent': 'first_contact', 'status': 'sent', 'claimed_at': time.time()} for _ in range(target - 5)]
    usage = jq.usage_by_case(store, ['a', 'b'], day)
    assert usage == {'a': target - 2, 'b': 2} and sum(usage.values()) == target
    withdrawn = _task([{'case_id': 'a', 'weight': 1, 'outreach': 'active'}, {'case_id': 'b', 'weight': 1, 'outreach': 'withdrawn'}])
    readded = _task([{'case_id': 'a', 'weight': 1, 'outreach': 'active'}, {'case_id': 'b', 'weight': 1, 'outreach': 'active'}])
    for task in (withdrawn, readded):
        assert jq.usage_by_case(store, task['config']['case_ids'], day) == usage
        assert jq.pick_case('t1', limit, {'a': 1}, usage, set(), day) is None
        assert not jq.allowed(store, task, 'a', day) and not jq.allowed(store, task, 'b', day)
    # 合计未满时，撤下的岗位不被选中，加回后才参与
    cases[0]['candidates']['p']['outbox'].pop()
    assert jq.allowed(store, withdrawn, 'a', day) and not jq.allowed(store, withdrawn, 'b', day)
    assert jq.allowed(store, readded, 'b', day)


def test_account_cap_blocks_every_task():
    # 11-28 警告后降强度：账号每天首聊上限 20 → 8。
    day = day_key();store = _store([_case('other', 8), _case('a', 0)])
    task = _task([{'case_id': 'a', 'weight': 1, 'outreach': 'active'}])
    assert jq.account_exhausted(store, day) and not jq.allowed(store, task, 'a', day)
    assert not jq.account_exhausted(_store([_case('other', 7)]), day)
    assert jq.allowed(_store([_case('other', 7), _case('a', 0)]), task, 'a', day)


def test_usage_counts_delivery_unknown_and_external_first_contacts():
    day = day_key();now = time.time()
    outbox = [{'intent': 'first_contact', 'status': 'delivery_unknown', 'claimed_at': now},
              {'intent': 'first_contact', 'status': 'sent', 'origin': 'external_observed', 'receipt': {'platform_time': day + ' 10:00'}},
              {'intent': 'first_contact', 'status': 'sent', 'claimed_at': now - 3 * 86400},
              {'intent': 'reply', 'status': 'sent', 'claimed_at': now}]
    store = _store([{'id': 'a', 'candidates': {'p': {'outbox': outbox}}}, _case('x', 4)])
    assert jq.usage_by_case(store, ['a', 'missing'], day) == {'a': 2, 'missing': 0}
    from cloakup import autopilot as ap
    assert ap.daily_attempts(store, 'first_contact', day) == 6


async def test_first_contact_entry_uses_task_quota(monkeypatch):
    # 属于寻访任务的岗位：入口按任务额度复核，未选中时不打开推荐页；无任务时仍按岗位自己的上限
    from cloakup import autopilot as ap
    case = _case('a', 0, autonomy={'enabled': True, 'revision': 1, 'daily_new_limit': 20})
    task = _task([{'case_id': 'a', 'weight': 1, 'outreach': 'active'}]);task['config']['engine'] = 'boss_sourcing'
    seen = []
    monkeypatch.setattr(ap.job_quota, 'allowed', lambda store, t, cid, day, **kw: seen.append((t['id'], cid)) or False)
    def missing(kind, key):raise FileNotFoundError(kind)   # 12-03 起 BOSS 也读首聊级别；假库里没有级别记录，按第 1 级算
    db = NS(list=lambda kind: [task] if kind == 'task' else [], get=missing)
    manager = NS(cases=_store([case]), db=db)
    assert await ap.first_contact(manager, {}, NS(), case) == 'blocked' and seen == [('t1', 'a')]
    case['autonomy']['daily_new_limit'] = 0
    assert await ap.first_contact(NS(cases=_store([case]), db=NS(list=lambda kind: [], get=missing)), {}, NS(), case) == 'blocked' and len(seen) == 1


def test_job_removed_today_still_counts_toward_task_total():
    # 当天 b 已占位 2 次后被彻底移除：任务合计仍算上 b 的占位，不会因移除而多发
    day = day_key();cases = [_case('a', 0), _case('b', 2)];store = _store(cases)
    # 目标低于账号每天 8 的硬上限，才能单独看任务合计（目标等于上限后会同时撞上账号上限）
    limit = 6;target = jq.task_target('t1', limit, day)
    cases[0]['candidates']['p']['outbox'] += [{'intent': 'first_contact', 'status': 'sent', 'claimed_at': time.time()} for _ in range(target - 2)]
    task = _task([{'case_id': 'a', 'weight': 1, 'outreach': 'active'}]);task['config']['execution']['daily_new_limit'] = limit
    assert jq.allowed(store, task, 'a', day)
    task['config']['removed_today'] = [{'case_id': 'b', 'day': day}]
    assert jq.counted_case_ids(task['config'], day) == ['a', 'b']
    assert not jq.allowed(store, task, 'a', day)
    # 前一天移除的岗位不再计入
    task['config']['removed_today'] = [{'case_id': 'b', 'day': '2000-01-01'}]
    assert jq.allowed(store, task, 'a', day)


def test_task_quota_view_reports_target_shares_and_usage():
    # 界面只读视图：今日目标与算法同源，份额只分给参与首聊的岗位，已撤下岗位的占位仍计入任务已用，账号已用含其他任务
    day = day_key();store = _store([_case('a', 2), _case('b', 1), _case('c', 3), _case('other', 4)])
    task = _task([{'case_id': 'a', 'weight': 3, 'outreach': 'active'}, {'case_id': 'b', 'weight': 1, 'outreach': 'active'},
                  {'case_id': 'c', 'weight': 2, 'outreach': 'withdrawn'}], limit=6)
    view = jq.task_quota(store, task, day)
    target = jq.task_target('t1', 6, day)
    assert view == {'limit': 6, 'target': target, 'used': 6, 'account_used': 10, 'account_cap': 8,
                    'shares': jq.allocate(target, {'a': 3, 'b': 1}), 'usage': {'a': 2, 'b': 1, 'c': 3}}
    assert task['config']['members'][2]['outreach'] == 'withdrawn'  # 不改动传入的任务
    # 当天移除的岗位仍计入任务已用；没有配置总额时按 0（与入口复核一致）
    task['config']['removed_today'] = [{'case_id': 'other', 'day': day}];del task['config']['execution']['daily_new_limit']
    view = jq.task_quota(store, task, day)
    assert view['used'] == 10 and view['usage']['other'] == 4 and view['limit'] == 0 and view['target'] == 0 and view['shares'] == {'a': 0, 'b': 0}


def test_views_allowed_by_weight():
    # 每账号每天打开资料上限 24（11-28 警告后降强度，原 80），按岗位权重分份额：3:1 → 18/6；权重 1 的岗位打开第 6 位后不再打开。
    day = day_key()
    task = _task([{'case_id': 'a', 'weight': 3, 'outreach': 'active'}, {'case_id': 'b', 'weight': 1, 'outreach': 'active'}])
    assert jq.PROFILE_VIEW_CAP == 24 and jq.allocate(jq.PROFILE_VIEW_CAP, {'a': 3, 'b': 1}) == {'a': 18, 'b': 6}
    def viewed(cid, n, at=None):
        return {'id': cid, 'candidates': {f'p{i}': {'outbox': [], 'profile_reviewed_at': at or time.time()} for i in range(n)}}
    yesterday = time.time() - 86400 * 2
    store = _store([viewed('a', 5), {'id': 'b', 'candidates': {**viewed('b', 5)['candidates'], 'old': {'outbox': [], 'profile_reviewed_at': yesterday}, 'none': {'outbox': []}}}])
    assert jq.views_by_case(store, ['a', 'b', 'c'], day) == {'a': 5, 'b': 5, 'c': 0}
    assert jq.views_allowed(store, task, 'b', day) and jq.views_allowed(store, task, 'a', day)
    store = _store([viewed('a', 17), viewed('b', 6)])
    assert not jq.views_allowed(store, task, 'b', day) and jq.views_allowed(store, task, 'a', day)
    assert not jq.views_allowed(_store([viewed('a', 18)]), task, 'a', day)
    # 任务配置只能更严：profile_view_cap 12 → 9/3；配置得比 24 宽仍按 24。
    task['config']['execution']['profile_view_cap'] = 12
    assert not jq.views_allowed(_store([viewed('b', 3)]), task, 'b', day) and jq.views_allowed(_store([viewed('b', 2)]), task, 'b', day)
    task['config']['execution']['profile_view_cap'] = 500
    assert not jq.views_allowed(_store([viewed('b', 6)]), task, 'b', day)
    assert not jq.views_allowed(store, task, 'missing', day)


def test_view_cap_is_per_account_across_tasks():
    # 账号每天打开资料合计 24：两个任务各自份额未满，但合计已到 24 时都不再打开。
    day = day_key()
    t1 = _task([{'case_id': 'a', 'weight': 1, 'outreach': 'active'}], tid='t1')
    t2 = _task([{'case_id': 'b', 'weight': 1, 'outreach': 'active'}], tid='t2')
    def viewed(cid, n):
        return {'id': cid, 'candidates': {f'p{i}': {'outbox': [], 'profile_reviewed_at': time.time()} for i in range(n)}}
    assert jq.views_allowed(_store([viewed('a', 12), viewed('b', 11)]), t1, 'a', day)
    store = _store([viewed('a', 12), viewed('b', 12)])
    assert not jq.views_allowed(store, t1, 'a', day) and not jq.views_allowed(store, t2, 'b', day)
    assert jq.views_remaining(_store([viewed('a', 20), viewed('b', 2)]), t1, 'a', day) == 2


def _local(text):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.strptime(text, '%Y-%m-%d %H:%M').replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()


def test_hourly_cap_spreads_the_daily_quota_over_the_execution_window():
    # 11-27 9–10 点 20 次首聊开了 17 次（11-25 17 次里 15 次）：每小时上限 = ceil(当天额度 ÷ 执行时段小时数 × 2)，20 次、13 小时为 4 次。
    schedule = {'enabled': True, 'timezone': 'Asia/Shanghai', 'weekdays': [0, 1, 2, 3, 4, 5, 6], 'windows': [{'start': '09:00', 'end': '12:00'}, {'start': '13:30', 'end': '23:30'}]}
    assert jq.window_hours(schedule, _local('2026-11-27 09:10')) == 13
    # 11-28 外挂警告加固：倍数 2 → 1.5，20 次、13 小时为 3 次。警告后降强度：再封顶每小时 2 次。
    assert jq.hourly_cap(20, 13) == 2 and jq.hourly_cap(13, 13) == 2 and jq.hourly_cap(1, 13) == 1 and jq.hourly_cap(0, 13) == 0
    # 时段未知或为零（未配置、未启用、今天不执行）按 7 小时算（11-30 下午起点提前到 13:30 前为 6.5）。
    assert jq.window_hours(None, _local('2026-11-27 09:10')) == 0 and jq.window_hours({**schedule, 'enabled': False}, _local('2026-11-27 09:10')) == 0
    assert jq.window_hours({**schedule, 'weekdays': [0]}, _local('2026-11-27 09:10')) == 0 and jq.hourly_cap(8, 0) == 2 and jq.hourly_cap(3, 0) == 1
    # 额度是上限不是目标：上限只看全天额度与时段，傍晚剩多少都不加速。
    assert jq.HOURLY_CAP_MULTIPLIER == 1.5 and jq.FALLBACK_WINDOW_HOURS == 7


def test_hour_attempts_counts_claims_in_the_current_local_hour_and_survives_restart():
    # 11-28 第二批 C：按占位口径（同 attempted_on）数本小时的首聊，存在岗位记录里，执行器重启不清零。
    now = _local('2026-11-27 09:40')
    outbox = [{'intent': 'first_contact', 'status': 'sent', 'claimed_at': _local('2026-11-27 09:05')},
              {'intent': 'first_contact', 'status': 'delivery_unknown', 'claimed_at': _local('2026-11-27 09:59')},
              {'intent': 'first_contact', 'status': 'sent', 'claimed_at': _local('2026-11-27 08:59')},
              {'intent': 'first_contact', 'status': 'aborted', 'claimed_at': _local('2026-11-27 09:10'), 'abort_reason': 'x'},
              {'intent': 'reply', 'status': 'sent', 'claimed_at': _local('2026-11-27 09:20')},
              {'intent': 'first_contact', 'status': 'sent', 'origin': 'external_observed', 'receipt': {'platform_time': '2026-11-27 09:30'}},
              {'intent': 'first_contact', 'status': 'sent', 'origin': 'external_observed', 'receipt': {'platform_time': '2026-11-27 10:30'}}]
    store = _store([{'id': 'a', 'candidates': {'p': {'outbox': outbox}}}])
    assert jq.hour_attempts(store, now) == 3
    assert jq.hour_bounds(now) == (_local('2026-11-27 09:00'), _local('2026-11-27 10:00'))


def test_latest_attempt_anchors_the_batch_gap_including_delivery_unknown():
    # 复审 Fix 1：批次间隔以岗位上最近一次首聊占位为锚（含送达未知，中止的不算），换运行记录也不丢。
    outbox = [{'intent': 'first_contact', 'status': 'sent', 'claimed_at': 100.0},
              {'intent': 'first_contact', 'status': 'delivery_unknown', 'claimed_at': 300.0},
              {'intent': 'first_contact', 'status': 'aborted', 'claimed_at': 500.0, 'abort_reason': 'x'},
              {'intent': 'reply', 'status': 'sent', 'claimed_at': 900.0}]
    assert jq.latest_attempt_at(_store([{'id': 'a', 'candidates': {'p': {'outbox': outbox}}}])) == 300.0
    assert jq.latest_attempt_at(_store([])) is None


def test_low_intensity_caps_after_the_platform_warning():
    # 11-28 警告后降强度：账号每天首聊最多 8 次（任务配置更大按 8 算）、每小时最多 2 次；每天最多打开 24 份推荐资料。只能更严。
    assert jq.ACCOUNT_DAILY_CAP == 8 and jq.PROFILE_VIEW_CAP == 24 and jq.HOURLY_CAP_MAX == 2 and jq.FALLBACK_WINDOW_HOURS == 7
    assert jq.task_target('t', 20, '2026-11-30') == 8 and jq.task_target('t', 5, '2026-11-30') == 5 and jq.task_target('t', -1, '2026-11-30') == 0
    assert jq.hourly_cap(8, 6.5) == 2 and jq.hourly_cap(8, 1) == 2 and jq.hourly_cap(20, 0) == 2 and jq.hourly_cap(1, 6.5) == 1 and jq.hourly_cap(0, 6.5) == 0
    assert jq.allocate(jq.PROFILE_VIEW_CAP, {'a': 3, 'b': 1}) == {'a': 18, 'b': 6}


def test_window_hours_count_only_time_inside_the_boss_ceiling(monkeypatch):
    # 11-28 警告后降强度：每小时首聊上限按实际执行时段算：任务时段 9:00–12:00、13:30–23:30 与上限（工作日 9:30–12:00、13:30–18:00，11-30 起）的交集是 7 小时，周末为 0。
    from cloakup import task_policy as tp
    monkeypatch.setattr(tp, 'BOSS_WINDOW_CEILING', tp.BOSS_WINDOW_CEILING_DEFAULT)
    schedule = {'enabled': True, 'timezone': 'Asia/Shanghai', 'weekdays': [0, 1, 2, 3, 4, 5, 6], 'windows': [{'start': '09:00', 'end': '12:00'}, {'start': '13:30', 'end': '23:30'}]}
    # 12-05 起上限每天 9:30–12:00、13:30–20:00：交集 9 小时，周末同样 9 小时。
    assert jq.window_hours(schedule, _local('2026-11-27 09:10')) == 9 and jq.window_hours(schedule, _local('2026-11-28 10:00')) == 9
    assert jq.window_hours({**schedule, 'windows': [{'start': '15:00', 'end': '21:00'}]}, _local('2026-11-27 09:10')) == 5


def test_liepin_profile_views_do_not_use_the_boss_daily_view_cap():
    # 11-30 猎聘外联演练终审 Important 3：每天打开资料上限按平台（账号环境）算。猎聘演练打开的详情不占 BOSS 的 24 份，反之亦然；只有 BOSS 岗位时与原来完全一样。
    day = day_key()
    boss = _task([{'case_id': 'a', 'weight': 1, 'outreach': 'active'}], tid='t1')
    liepin = _task([{'case_id': 'l', 'weight': 1, 'outreach': 'active'}], tid='t2')
    def viewed(cid, n, platform=None):
        return {'id': cid, **({'platform': platform} if platform else {}), 'candidates': {f'p{i}': {'outbox': [], 'profile_reviewed_at': time.time()} for i in range(n)}}
    assert jq.views_remaining(_store([viewed('a', 4)]), boss, 'a', day) == 20
    assert jq.views_remaining(_store([viewed('a', 4), viewed('l', 10, 'liepin')]), boss, 'a', day) == 20
    assert jq.views_remaining(_store([viewed('a', 4), viewed('l', 10, 'liepin')]), liepin, 'l', day) == 14
    assert jq.views_remaining(_store([viewed('a', 20), viewed('b', 2), viewed('l', 10, 'liepin')]), boss, 'a', day) == 2


# ---- 12-02 猎聘第 3b 批 Task 2：首聊计数与上限按平台分开，猎聘的上限跟级别走 ----
import copy  # noqa: E402

import pytest  # noqa: E402

DAY = day_key()


class FakeDb:
    """内存假库：get 找不到抛 FileNotFoundError，与 storage.Database 一致。"""
    def __init__(self): self.docs = {}
    def get(self, kind, key):
        if (kind, key) not in self.docs: raise FileNotFoundError(f'未找到 {kind} 记录')
        return copy.deepcopy(self.docs[(kind, key)])
    def put(self, kind, key, payload, **_): self.docs[(kind, key)] = copy.deepcopy(payload)


@pytest.fixture
def db(): return FakeDb()


@pytest.fixture
def quota_logs(monkeypatch):
    seen = [];monkeypatch.setattr(jq, 'log', lambda category, **fields: seen.append((category, fields)));monkeypatch.setattr(jq, '_unreadable_logged', {})
    return seen


@pytest.fixture
def store_with_boss_and_liepin_cases():
    def build(boss=0, liepin=0, at=None):
        def case(cid, n, **extra):
            return {'id': cid, 'candidates': {'p': {'outbox': [{'intent': 'first_contact', 'status': 'sent', 'claimed_at': at or time.time()} for _ in range(n)]}}, **extra}
        return _store([case('b', boss), case('l', liepin, platform='liepin')])
    return build


def quota_record(remaining, day, read_at=None, **kw):
    return {**kw, 'id': 'liepin', 'day': day, 'used': None, 'total': 50, 'remaining': remaining, 'read_at': read_at}


def test_first_contact_counts_are_per_platform(store_with_boss_and_liepin_cases):
    # 12-02 Review Focus 3：BOSS 当天 8 次首聊占位，猎聘 0 次；两个平台各数各的，互不占用。
    from cloakup.autopilot import daily_attempts
    s = store_with_boss_and_liepin_cases(boss=8, liepin=0)
    assert daily_attempts(s, 'first_contact', DAY, platform='boss') == 8 and daily_attempts(s, 'first_contact', DAY, platform='liepin') == 0
    assert daily_attempts(s, 'first_contact', DAY) == 8  # 不给平台：全部岗位，与原来一样
    assert jq.account_exhausted(s, DAY, platform='boss') and not jq.account_exhausted(s, DAY, platform='liepin', db=FakeDb())
    # 反过来：猎聘第 1 级 5 次用完，BOSS 不受影响；没有库的调用方（旧命令行）猎聘按第 1 级，不放开。
    s = store_with_boss_and_liepin_cases(boss=0, liepin=5)
    assert jq.account_exhausted(s, DAY, platform='liepin', db=FakeDb()) and jq.account_exhausted(s, DAY, platform='liepin') and not jq.account_exhausted(s, DAY)
    task = _task([{'case_id': 'l', 'weight': 1, 'outreach': 'active'}], limit=20)
    assert not jq.allowed(s, task, 'l', DAY, db=FakeDb()) and jq.allowed(store_with_boss_and_liepin_cases(boss=8, liepin=4), task, 'l', DAY, db=FakeDb())


def test_liepin_cap_follows_level_and_boss_stays_eight(db, store_with_boss_and_liepin_cases):
    assert jq.account_cap(db, 'boss') == 8 and jq.account_cap(db, 'liepin') == 5 and jq.account_cap(None, 'boss') == 8 and jq.account_cap(None, 'liepin') == 5
    db.put('outreach_level', 'liepin', {'id': 'liepin', 'level': 5});assert jq.account_cap(db, 'liepin') == 50 and jq.account_cap(db, 'boss') == 8
    # 任务当天目标与岗位份额跟着级别上限走；BOSS 任务配置再大仍按 8。
    assert jq.task_target('t', 60, DAY, cap=50) == 50 and jq.task_target('t', 60, DAY) == 8 and jq.task_target('t', 3, DAY, cap=50) == 3
    s = store_with_boss_and_liepin_cases(boss=0, liepin=9);task = _task([{'case_id': 'l', 'weight': 1, 'outreach': 'active'}], limit=20)
    assert jq.allowed(s, task, 'l', DAY, db=db) and not jq.allowed(s, task, 'l', DAY)  # 第 5 级还有余量；没有库按第 1 级已满
    view = jq.task_quota(s, {**task, 'config': {**task['config'], 'engine': 'liepin_sourcing'}}, DAY, db=db)
    assert (view['account_used'], view['account_cap'], view['target']) == (9, 50, 20)
    assert jq.task_quota(s, _task([{'case_id': 'b', 'weight': 1, 'outreach': 'active'}]), DAY, db=db)['account_cap'] == 8


def test_platform_remaining_caps_the_day_and_none_is_ignored(db, store_with_boss_and_liepin_cases, quota_logs):
    db.put('platform_quota', 'liepin', quota_record(remaining=3, day=DAY));assert jq.platform_remaining(db, 'liepin') == 3
    s = store_with_boss_and_liepin_cases(liepin=0)
    assert jq.account_left(s, DAY, platform='liepin', db=db) == 3 and not jq.account_exhausted(s, DAY, platform='liepin', db=db)
    db.put('platform_quota', 'liepin', quota_record(remaining=0, day=DAY, zero_reads=1));assert not jq.account_exhausted(s, DAY, platform='liepin', db=db)  # 12-22 issue #64：只读到一次 0 不作数
    quota_logs.clear();db.put('platform_quota', 'liepin', quota_record(remaining=0, day=DAY, zero_reads=2, read_at=5.0));assert jq.account_exhausted(s, DAY, platform='liepin', db=db)
    assert jq.account_exhausted(s, DAY, platform='liepin', db=db) and quota_logs == [('event', {'type': 'platform_quota_exhausted', 'platform': 'liepin', 'day': DAY, 'remaining': 0, 'read_at': 5.0, 'used_since': 0})]  # 说清是平台剩余挡住的，每天一条
    quota_logs.clear();jq._unreadable_logged.clear()
    # 平台剩余是读取那一刻的数：读取之后本机占位的首聊要从里面扣掉，读取之前的平台已经算进去了。
    now = time.time();used = store_with_boss_and_liepin_cases(liepin=2, at=now)
    db.put('platform_quota', 'liepin', quota_record(remaining=3, day=DAY, read_at=now - 60));assert jq.account_left(used, DAY, platform='liepin', db=db) == 1
    db.put('platform_quota', 'liepin', quota_record(remaining=3, day=DAY, read_at=now + 60));assert jq.account_left(used, DAY, platform='liepin', db=db) == 3
    assert quota_logs == []
    db.put('platform_quota', 'liepin', quota_record(remaining=None, day=DAY));assert jq.platform_remaining(db, 'liepin') is None   # 读不到：按级别算，不停首聊
    assert jq.account_left(s, DAY, platform='liepin', db=db) == 5 and not jq.account_exhausted(s, DAY, platform='liepin', db=db)
    db.put('platform_quota', 'liepin', quota_record(remaining=0, day='2000-01-01'));assert jq.platform_remaining(db, 'liepin') is None and jq.account_left(s, DAY, platform='liepin', db=db) == 5
    assert jq.platform_remaining(FakeDb(), 'liepin') is None and jq.platform_remaining(None, 'liepin') is None
    # 读不到每天只记一条日志；BOSS 没有平台额度记录，不记。
    jq.account_left(s, DAY, platform='boss', db=db)
    assert quota_logs == [('event', {'type': 'platform_quota_unreadable', 'platform': 'liepin', 'day': DAY})]


def test_hourly_cap_ceiling_by_level():
    assert jq.hourly_cap(50, 7, ceiling=11) == 11 and jq.hourly_cap(5, 7, ceiling=2) == 2 and jq.hourly_cap(8, 7) == 2


def test_hour_and_gap_clock_ignore_other_platform(store_with_boss_and_liepin_cases):
    # 猎聘刚占位不推迟 BOSS 下一批、不占 BOSS 本小时次数，反之亦然。
    now = time.time();s = store_with_boss_and_liepin_cases(boss=0, liepin=2, at=now)
    assert jq.hour_attempts(s, now, platform='boss') == 0 and jq.latest_attempt_at(s, platform='boss') is None
    assert jq.hour_attempts(s, now, platform='liepin') == 2 and jq.latest_attempt_at(s, platform='liepin') == now
    s = store_with_boss_and_liepin_cases(boss=1, liepin=0, at=now)
    assert jq.hour_attempts(s, now, platform='liepin') == 0 and jq.latest_attempt_at(s, platform='liepin') is None
    assert jq.hour_attempts(s, now, platform='boss') == 1 and jq.latest_attempt_at(s, platform='boss') == now
    assert jq.hour_attempts(s, now) == 1 and jq.latest_attempt_at(s) == now  # 不给平台：全部岗位，与原来一样


def test_liepin_view_cap_follows_level(db):
    # 级别 3 → 每天 60 份；任务配置 profile_view_cap=10 时仍是 10；BOSS 不看级别，仍是 24。
    db.put('outreach_level', 'liepin', {'id': 'liepin', 'level': 3})
    def viewed(cid, n, platform=None):
        return {'id': cid, **({'platform': platform} if platform else {}), 'candidates': {f'p{i}': {'outbox': [], 'profile_reviewed_at': time.time()} for i in range(n)}}
    liepin = _task([{'case_id': 'l', 'weight': 1, 'outreach': 'active'}], tid='t2');s = _store([viewed('a', 4), viewed('l', 10, 'liepin')])
    assert jq.view_cap(db, 'liepin') == 60 and jq.view_cap(db, 'boss') == 24 and jq.view_cap(None, 'liepin') == 24
    assert jq.views_remaining(s, liepin, 'l', DAY, db=db) == 50 and jq.views_remaining(s, liepin, 'l', DAY) == 14
    liepin['config']['execution']['profile_view_cap'] = 10;assert jq.views_remaining(s, liepin, 'l', DAY, db=db) == 0
    liepin['config']['execution']['profile_view_cap'] = 12;assert jq.views_remaining(s, liepin, 'l', DAY, db=db) == 2
    boss = _task([{'case_id': 'a', 'weight': 1, 'outreach': 'active'}]);assert jq.views_remaining(s, boss, 'a', DAY, db=db) == 20


def test_daily_cap_varies_by_day_within_85_to_100_percent_12_09(monkeypatch, db):
    """12-09 管理员：每天首聊上限在当前级别的 85%–100% 里取（设计第 9 项，收窄后），只会更少；同一天同一平台不变，不同天有起伏。"""
    monkeypatch.setattr(jq, 'DAILY_VOLUME_SPREAD', (0.85, 1.0))
    base = 1796800000.0
    for cap in (5, 8, 20, 50):
        seen = {jq.todays_cap('liepin', cap, base + 86400 * i) for i in range(60)}
        assert min(seen) >= max(1, round(cap * 0.85)) and max(seen) <= cap and (len(seen) > 1 or cap == 5)
    assert jq.todays_cap('liepin', 50, base) == jq.todays_cap('liepin', 50, base + 60)
    assert any(jq.todays_cap('liepin', 50, base + 86400 * i) != jq.todays_cap('boss', 50, base + 86400 * i) for i in range(10))
    assert jq.todays_cap('boss', 0, base) == 0 and jq.todays_cap('boss', 1, base) == 1
    db.put('outreach_level', 'liepin', {'id': 'liepin', 'level': 5})
    assert 43 <= jq.account_cap(db, 'liepin') <= 50 and jq.cap_kw(db, 'liepin') == {'cap': jq.account_cap(db, 'liepin')}
    monkeypatch.setattr(jq, 'DAILY_VOLUME_SPREAD', None)
    assert jq.account_cap(db, 'liepin') == 50 and jq.todays_cap('liepin', 50, base) == 50
