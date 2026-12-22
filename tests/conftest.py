import pytest


@pytest.fixture
def no_jitter(monkeypatch):
    """把调度抖动替换为原值，供校验退避/重试逻辑的用例使用；随机性本身另有用例覆盖。"""
    from cloakup import autopilot, decision_runtime, greeting_policy, pacing, platform, selection_recovery
    identity = lambda seconds, sigma=0.3: seconds
    for module in (pacing, autopilot, decision_runtime, greeting_policy, platform, selection_recovery):
        monkeypatch.setattr(module, 'jitter', identity)


def pytest_configure(config):
    config.addinivalue_line('markers', 'real_limits: 用真实的降强度设置（每批审阅份数的随机区间、定时休息等），不套用下面的固定值')


@pytest.fixture(autouse=True)
def _pinned_limits(request, monkeypatch):
    """每批审阅份数在生产中从 FIRST_CONTACT_REVIEWS_PER_BATCH 随机抽取（11-28 警告后降强度：1–3 份）；
    用例默认固定取区间上限，不依赖随机结果。标了 real_limits 的用例看真实取值。"""
    # 临时延长执行时段（task_policy.*_TEMP_EXTENSION，如 12-03 当晚到 21:00）按真实钟点生效；所有用例（含 real_limits）都关掉，免得随运行测试的时刻变化。专门的用例自己打开。
    monkeypatch.setattr('cloakup.task_policy.LIEPIN_TEMP_EXTENSION', None)
    monkeypatch.setattr('cloakup.task_policy.BOSS_TEMP_EXTENSION', None)
    # 12-09：每天开工晚一点、收工早一点（WINDOW_EDGE）、收件间隔按天取基准（POLL_DAY_SPREAD）、连续运行时长随机（DUTY_WORK_SPREAD）另有用例；
    # 所有用例（含 real_limits）都关掉，时段边界、轮询与休息的时间点才不随日期和随机数变化。
    monkeypatch.setattr('cloakup.task_policy.WINDOW_EDGE', None)
    monkeypatch.setattr('cloakup.account_execution.POLL_DAY_SPREAD', None)
    monkeypatch.setattr('cloakup.account_execution.DUTY_WORK_SPREAD', None)
    monkeypatch.setattr('cloakup.job_quota.DAILY_VOLUME_SPREAD', None)   # 12-09：每天首聊上限取 85%–100% 另有用例
    monkeypatch.setattr('cloakup.inbox_catchup.GAP_SECONDS', None)   # 12-22：中断后往下多读几屏另有用例（tests/test_inbox_catchup.py）
    # 12-11：状态快照没变化就沿用上一份、两次重算至少隔约 10 秒（workbench.SNAPSHOT_REUSE）另有用例；默认关掉，用例改完数据马上能读到新状态。
    monkeypatch.setattr('cloakup.workbench.SNAPSHOT_REUSE', False, raising=False)
    if request.node.get_closest_marker('real_limits'):return
    # 12-11：主动追聊的账号级节奏（followup.CHASE_LIMITS／CHASE_GAP）另有用例；其他用例一轮里会连发多条追聊，这里不限。
    monkeypatch.setattr('cloakup.followup.CHASE_LIMITS', None)
    from cloakup import autopilot
    monkeypatch.setattr(autopilot, 'FIRST_CONTACT_REVIEWS_PER_BATCH', (autopilot.FIRST_CONTACT_REVIEWS_PER_BATCH[1],) * 2)
    # 有级别的平台（猎聘）每批审阅份数在 1 到当前级别的每批上限之间抽（12-02 第 3b 批）；同样固定取上限。
    monkeypatch.setattr(autopilot, '_level_reviews', lambda level: level.batch_reviews)
    # 执行器连续运行约 50 分钟后的定时休息另有用例；用模拟时钟跑很久的其他用例不让它插进来改变时间点。
    monkeypatch.setattr('cloakup.account_execution.DUTY_WORK_SECONDS', 10 ** 9)
    # BOSS 执行时段上限（工作日 9:30–12:00、13:30–18:00）另有用例；其他用例不该随运行测试的钟点（晚上、周末）变化，这里不设上限。
    monkeypatch.setattr('cloakup.task_policy.BOSS_WINDOW_CEILING', {'enabled': False})
    monkeypatch.setattr('cloakup.task_policy.LIEPIN_WINDOW_CEILING', {'enabled': False})
    # 12-02 猎聘当晚临时放宽（时段到 21:00、每小时页面操作 100）按真实钟点生效；其他用例不该随运行测试的时刻变化，这里关掉。
    monkeypatch.setattr('cloakup.account_execution.LIEPIN_TEMP_LIMITS', None)
    monkeypatch.setattr('cloakup.account_execution.BOSS_TEMP_LIMITS', None)   # 12-03 BOSS 当天临时放宽同理
    # 12-03 管理员为 BOSS 回复积压把第 1 级页面操作提到 60／350；测预算机制本身的用例仍按原来的 40／250 写，这里钉回去。看真实值的用例标 real_limits。
    # 12-03 管理员：猎聘首聊转自动（LIEPIN_FIRST_CONTACT_AUTO=True）。写在人工阶段的用例（交给管理员、待办、接手管理员代点的会话等）照旧按人工阶段跑；
    # 自动阶段的用例自己 setattr True。看真实开关的用例标 real_limits。
    monkeypatch.setattr('cloakup.liepin_contact.LIEPIN_FIRST_CONTACT_AUTO', False)
    # 12-07 管理员：猎聘索要简历转自动（LIEPIN_ASK_RESUME_AUTO=True）。写在人工阶段的用例照旧按人工阶段跑；自动阶段的用例自己打开开关。
    monkeypatch.setattr('cloakup.liepin_requests.LIEPIN_ASK_RESUME_AUTO', False)
    from cloakup import outreach_level
    boss=outreach_level.LEVELS['boss']
    monkeypatch.setitem(outreach_level.LEVELS,'boss',(boss[0]._replace(actions_hour=40,actions_day=250),*boss[1:]))


@pytest.fixture
def liepin_adapter(monkeypatch):
    """猎聘适配（第 2 批 Task 1 起的用例用）：Task 9 起真适配在导入时已登记，这里返回真适配 liepin_adapter.LIEPIN。
    仍用 setitem 放回登记表（不调 register，重复登记会报错）：用例里用 setitem 换成 dataclasses.replace 的替身后，结束时自动换回真适配。"""
    from cloakup import sourcing_platform as sp
    from cloakup.liepin_adapter import LIEPIN
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', LIEPIN)
    return LIEPIN


@pytest.fixture
def liepin_readonly(monkeypatch):
    """12-01 第 3a 批 Task 7：真猎聘适配已打开写入（writes_enabled=True；12-02 第 3b 批 Task 8 起 outreach_enabled=True）。专测“只读接入”行为的用例
    （第 2 批的只读闸、PlatformWriteDisabled 第二道闸、R1 发布豁免）用这份只读替身：其余字段与真适配相同，只把 writes_enabled 钉回 False。"""
    import dataclasses
    from cloakup import sourcing_platform as sp
    from cloakup.liepin_adapter import LIEPIN
    adapter = dataclasses.replace(LIEPIN, writes_enabled=False)
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', adapter)
    return adapter
