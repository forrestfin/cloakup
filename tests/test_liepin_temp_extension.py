# 12-02 18:00 管理员：为让候选人 12 的回复当晚就能接住，猎聘执行时段临时延长到今晚 21:00，每小时页面操作上限提到 100
# （整页跳转 15、每天 600 按同比例）。只对猎聘、只到 2026-12-02 21:00（上海时间）为止，过后自动恢复；BOSS 不变。
# 不改任务配置里的时段：改了任务修订号会让执行计划失效、回复被挡住。
from datetime import datetime
from zoneinfo import ZoneInfo

from cloakup import account_execution, task_policy
from cloakup.storage import Database

import pytest
pytestmark = pytest.mark.real_limits

SH = ZoneInfo('Asia/Shanghai')
SCHEDULE = {'enabled': True, 'timezone': 'Asia/Shanghai', 'weekdays': [0, 1, 2, 3, 4], 'windows': [{'start': '09:30', 'end': '12:00'}, {'start': '13:30', 'end': '18:00'}]}


def at(day, hm):return datetime.fromisoformat(f'{day}T{hm}:00').replace(tzinfo=SH).timestamp()


def test_liepin_window_is_open_until_nine_tonight_only():
    for hm in ('18:00', '19:30', '20:59'):
        assert task_policy.liepin_window_status(SCHEDULE, at('2026-12-02', hm))['allowed'], hm
    for day, hm in (('2026-12-02', '21:00'), ('2026-12-02', '22:00'), ('2026-12-03', '19:00')):
        assert not task_policy.liepin_window_status(SCHEDULE, at(day, hm))['allowed'], (day, hm)
    assert not task_policy.boss_window_status(SCHEDULE, at('2026-12-02', '19:00'))['allowed']
    # 18:00 前不在时段（午休）时，下一次放行时刻照旧；时段末尾之前算出的下一次放行不会错过今晚的延长。
    assert task_policy.liepin_window_status(SCHEDULE, at('2026-12-02', '12:30'))['next_at'] == at('2026-12-02', '13:30')
    assert task_policy.liepin_window_status(SCHEDULE, at('2026-12-02', '17:59'))['allowed']
    assert task_policy.liepin_window_status(SCHEDULE, at('2026-12-02', '21:00'))['next_at'] == at('2026-12-03', '09:30')


def test_liepin_page_budget_is_raised_until_nine_tonight(tmp_path, monkeypatch):
    db = Database(tmp_path)
    def limits(env, when):
        monkeypatch.setattr(account_execution.time, 'time', lambda: when)
        return account_execution.action_limits(env, db=db), account_execution.navigation_limit(env, db=db)
    assert limits('liepin:default', at('2026-12-02', '19:00')) == ((100, 600), 15)
    assert limits('liepin:default', at('2026-12-02', '16:00')) == ((100, 600), 15)  # 今天放宽从批准起就生效
    assert limits('liepin:default', at('2026-12-02', '21:00')) == ((40, 250), 6)
    assert limits('liepin:default', at('2026-12-03', '10:00')) == ((40, 250), 6)
    assert limits('boss:default', at('2026-12-02', '19:00')) == ((40, 250), 6)
