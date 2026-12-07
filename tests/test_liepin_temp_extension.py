# 12-02 18:00 管理员：为让候选人 12 的回复当晚就能接住，猎聘执行时段临时延长到今晚 21:00，每小时页面操作上限提到 100
# （整页跳转 15、每天 600 按同比例）。只对猎聘、只到 2026-12-02 21:00（上海时间）为止，过后自动恢复；BOSS 不变。
# 不改任务配置里的时段：改了任务修订号会让执行计划失效、回复被挡住。
# 12-02 23:00 管理员要求限制参数恢复正常：两项已设为 None；机制保留，下面用例自己设上当晚的值来验证。
from datetime import datetime
from zoneinfo import ZoneInfo

from cloakup import account_execution, task_policy
from cloakup.storage import Database

import pytest
pytestmark = pytest.mark.real_limits

SH = ZoneInfo('Asia/Shanghai')
SCHEDULE = {'enabled': True, 'timezone': 'Asia/Shanghai', 'weekdays': [0, 1, 2, 3, 4], 'windows': [{'start': '09:30', 'end': '12:00'}, {'start': '13:30', 'end': '18:00'}]}


def at(day, hm):return datetime.fromisoformat(f'{day}T{hm}:00').replace(tzinfo=SH).timestamp()


@pytest.fixture
def tonight(monkeypatch):
    monkeypatch.setattr(task_policy, 'LIEPIN_TEMP_EXTENSION', (at('2026-12-02', '18:00'), at('2026-12-02', '21:00')))
    monkeypatch.setattr(account_execution, 'LIEPIN_TEMP_LIMITS', {'until': at('2026-12-02', '21:00'), 'actions_hour': 100, 'actions_day': 600, 'navigations_hour': 15})


def test_no_temporary_relaxation_is_left_on(tmp_path, monkeypatch):
    # 12-02 23:00 管理员：所有限制参数恢复正常。默认不带任何临时放宽，时段与页面预算都按正常值。
    # 12-03 起当天另有临时延长（见下面的用例），只覆盖 12-03 18:00–21:00，12-02 晚上不受影响。
    assert account_execution.LIEPIN_TEMP_LIMITS is None
    assert not task_policy.liepin_window_status(SCHEDULE, at('2026-12-02', '19:00'))['allowed']
    db = Database(tmp_path)
    monkeypatch.setattr(account_execution.time, 'time', lambda: at('2026-12-02', '16:00'))
    assert (account_execution.action_limits('liepin:default', db=db), account_execution.navigation_limit('liepin:default', db=db)) == ((40, 250), 6)


def test_liepin_window_is_open_until_nine_tonight_only(tonight):
    for hm in ('18:00', '19:30', '20:59'):
        assert task_policy.liepin_window_status(SCHEDULE, at('2026-12-02', hm))['allowed'], hm
    for day, hm in (('2026-12-02', '21:00'), ('2026-12-02', '22:00'), ('2026-12-03', '19:00')):
        assert not task_policy.liepin_window_status(SCHEDULE, at(day, hm))['allowed'], (day, hm)
    assert not task_policy.boss_window_status(SCHEDULE, at('2026-12-02', '19:00'))['allowed']
    # 18:00 前不在时段（午休）时，下一次放行时刻照旧；时段末尾之前算出的下一次放行不会错过今晚的延长。
    assert task_policy.liepin_window_status(SCHEDULE, at('2026-12-02', '12:30'))['next_at'] == at('2026-12-02', '13:30')
    assert task_policy.liepin_window_status(SCHEDULE, at('2026-12-02', '17:59'))['allowed']
    assert task_policy.liepin_window_status(SCHEDULE, at('2026-12-02', '21:00'))['next_at'] == at('2026-12-03', '09:30')


def test_liepin_page_budget_is_raised_until_nine_tonight(tonight, tmp_path, monkeypatch):
    monkeypatch.setattr(account_execution, 'BOSS_TEMP_LIMITS', None)   # 只看猎聘那一晚的放宽
    db = Database(tmp_path)
    def limits(env, when):
        monkeypatch.setattr(account_execution.time, 'time', lambda: when)
        return account_execution.action_limits(env, db=db), account_execution.navigation_limit(env, db=db)
    assert limits('liepin:default', at('2026-12-02', '19:00')) == ((100, 600), 15)
    assert limits('liepin:default', at('2026-12-02', '16:00')) == ((100, 600), 15)  # 今天放宽从批准起就生效
    assert limits('liepin:default', at('2026-12-02', '21:00')) == ((40, 250), 6)
    assert limits('liepin:default', at('2026-12-03', '10:00')) == ((40, 250), 6)
    assert limits('boss:default', at('2026-12-02', '19:00')) == ((60, 350), 6)   # BOSS 不受猎聘放宽影响；12-03 起 BOSS 第 1 级为 60／350


def test_boss_daily_budget_is_raised_to_500_only_on_12_03(tmp_path, monkeypatch):
    # 12-03 15:05 管理员：BOSS 当天页面操作已用 305/350、21 位来信没回；只今天、只 BOSS，每天上限 350 → 500，每小时不变，12-04 0 点起恢复。
    assert account_execution.BOSS_TEMP_LIMITS == {'until': at('2026-12-04', '00:00'), 'actions_day': 650}   # 20:05 再加 150
    db = Database(tmp_path)
    def limits(env, when):
        monkeypatch.setattr(account_execution.time, 'time', lambda: when)
        return account_execution.action_limits(env, db=db), account_execution.navigation_limit(env, db=db)
    assert limits('boss:default', at('2026-12-03', '15:10')) == ((60, 650), 6)
    assert limits('boss:default', at('2026-12-04', '00:00')) == ((60, 350), 6)
    assert limits('liepin:default', at('2026-12-03', '15:10')) == ((40, 250), 6)


def test_both_platforms_run_until_nine_on_12_03(monkeypatch):
    # 12-03 19:40 管理员：今天两个平台的执行时间都延长到 21:00，只今天；12-04 晚上照常 18:00 收。
    import inspect
    from cloakup import task_policy as tp
    assert tp.EXTEND_12_03 == (at('2026-12-03', '18:00'), at('2026-12-03', '21:00'))
    assert tp.LIEPIN_TEMP_EXTENSION is None and tp.BOSS_TEMP_EXTENSION is None  # 12-05 去掉已过期的延长；下面钉住延长机制本身
    monkeypatch.setattr(tp, 'BOSS_WINDOW_CEILING', {**tp.BOSS_WINDOW_CEILING_DEFAULT, 'windows': [{'start': '09:30', 'end': '12:00'}, {'start': '13:30', 'end': '18:00'}]})
    monkeypatch.setattr(tp, 'LIEPIN_WINDOW_CEILING', {**tp.LIEPIN_WINDOW_CEILING_DEFAULT, 'windows': [{'start': '09:30', 'end': '12:00'}, {'start': '13:30', 'end': '18:00'}]})
    monkeypatch.setattr(tp, 'LIEPIN_TEMP_EXTENSION', tp.EXTEND_12_03);monkeypatch.setattr(tp, 'BOSS_TEMP_EXTENSION', tp.EXTEND_12_03)
    for hm in ('18:00', '19:45', '20:59'):
        assert tp.boss_window_status(SCHEDULE, at('2026-12-03', hm))['allowed'] and tp.liepin_window_status(SCHEDULE, at('2026-12-03', hm))['allowed'], hm
    for day, hm in (('2026-12-03', '21:00'), ('2026-12-04', '19:00')):
        assert not tp.boss_window_status(SCHEDULE, at(day, hm))['allowed'] and not tp.liepin_window_status(SCHEDULE, at(day, hm))['allowed'], (day, hm)
