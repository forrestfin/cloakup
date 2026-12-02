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
    if request.node.get_closest_marker('real_limits'):return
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
    monkeypatch.setattr('cloakup.task_policy.LIEPIN_TEMP_EXTENSION', None)
    monkeypatch.setattr('cloakup.account_execution.LIEPIN_TEMP_LIMITS', None)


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
