"""11-29 猎聘第 2 批 Task 10：平台隔离端到端用例。

同一个工作台里同时有一个在运行的 BOSS 成员和一个在运行的猎聘成员，各自的账号执行器经 start_account_task → execute 真的在跑；
只替换浏览器页面层（WebSession、run_autopilot 里的页面工作、只读页面检查 _chat_guard）。每个用例都核对两边：
猎聘出事只改猎聘的状态，BOSS 成员的状态、页面操作预算、休息计时、冷静期、页面问题检查记录、执行器和浏览器会话原样不动（需要时反过来也核对）。"""
import asyncio
import json
import time
import uuid
from types import SimpleNamespace

import pytest

from cloakup import workbench as web
from tests.test_workbench import _liepin_case, _member_by

RealWebSession = web.WebSession  # world 会把 web.WebSession 换成页面层替身；预算用例要用真的会话类
BOSS_ENV, LP_ENV = 'boss:default', 'liepin:default'


@pytest.fixture
def manager(tmp_path, monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'test-only')
    m = web.Workbench(tmp_path)
    yield m
    m.close()


class _Session:
    """页面层替身：一个开着的浏览器会话（browser_alive 为真，运行结束后由工作台按平台保留、下次运行复用）。"""
    def __init__(self, m, job):
        self.platform = web.job_platform(job); self.job = job; self.context = object()
        self.page = SimpleNamespace(url='about:blank', is_closed=lambda: False)
    async def start(self): pass
    async def close(self): self.context = None


@pytest.fixture
def world(manager, monkeypatch, liepin_adapter):
    """一个 BOSS 账号任务、一个猎聘账号任务，各一个岗位，经 start_account_task 各起一个真执行器运行，等到两边都在运行。
    执行器的页面工作：behave[平台] 有值时新起的运行直接做它；否则一直运行，直到用例用 _strike 交给它一段页面工作。"""
    manager.attention_monitor_future.cancel()  # 用例自己驱动看护
    w = SimpleNamespace(behave={'boss': None, 'liepin': None}, queues={'boss': asyncio.Queue(), 'liepin': asyncio.Queue()}, task={}, case={})
    async def run(m, job, session):
        platform = web.job_platform(job)
        work = w.behave[platform] or await w.queues[platform].get()
        return await work(m, job, session)
    monkeypatch.setattr(web, 'WebSession', _Session); monkeypatch.setattr(web, 'run_autopilot', run)
    monkeypatch.setattr(manager, 'latest_readiness', lambda: {'executor_current': True})
    boss = manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=iso')
    manager.cases.bind_job(boss, {'title': '招聘顾问', 'requirements': '招聘经历'})
    manager.cases.set_autonomy(manager.cases.load(boss['id']), True, source='explicit user authorization')
    lp = _liepin_case(manager)
    for platform, engine, case in (('boss', 'boss_sourcing', boss), ('liepin', 'liepin_sourcing', lp)):
        tid = uuid.uuid4().hex; w.task[platform] = tid; w.case[platform] = case['id']
        manager.db.put('task', tid, {'id': tid, 'config': {'engine': engine, 'case_ids': [case['id']], 'plan': '已有参考计划'}})
    by_task = {w.task[p]: w.case[p] for p in w.task}
    monkeypatch.setattr(web.Workbench, '_check_startable', lambda self, tid: ([by_task[tid]], [by_task[tid]]))
    for platform in ('boss', 'liepin'): manager.call(manager.start_account_task(w.task[platform]))
    # 12-01 3a 终审 C1：可写猎聘的在跑成员没绑定发布版本按 release_changed 不放行；这个世界替身代表已发布的猎聘任务（发布门槛另有用例）。
    member = next(m for m in manager.account_execution.members() if m['id'] == w.task['liepin']); manager.db.put('account_task', member['id'], {**member, 'release_id': 'w' * 32})
    _wait(manager, lambda: all((manager.busy(p) or {}).get('status') == 'running' for p in ('boss', 'liepin')))
    assert manager.busy('boss')['mode'] == 'boss_autopilot' and manager.busy('liepin')['mode'] == 'liepin_autopilot'
    assert manager.busy('boss')['id'] != manager.busy('liepin')['id']
    return w


def _wait(manager, done, timeout=5):
    async def poll():
        end = time.monotonic() + timeout
        while not done():
            if time.monotonic() > end: raise AssertionError('等待超时')
            await asyncio.sleep(0.01)
    manager.call(poll(), timeout=timeout + 5)


def _finished(manager, run_id):
    _wait(manager, lambda: manager.jobs[run_id]['status'] in ('succeeded', 'failed', 'cancelled') and (run_id not in manager.tasks or manager.tasks[run_id].done()))
    return manager.jobs[run_id]


def _strike(manager, w, platform, work):
    """把一段页面工作交给该平台正在运行的执行器，等这次运行结束，返回它的运行记录。"""
    run = manager.busy(platform)
    manager.loop.call_soon_threadsafe(w.queues[platform].put_nowait, work)
    return _finished(manager, run['id'])


def _doc(db, kind, key):
    try: return db.get(kind, key)
    except (FileNotFoundError, KeyError): return None


def _side(manager, w, platform):
    """一个平台的全部账号级状态：成员记录、页面操作预算、休息计时、冷静期、风险嫌疑、页面问题检查记录、执行器运行、保留的浏览器会话。"""
    from cloakup.autopilot import page_problem_key
    env = BOSS_ENV if platform == 'boss' else LP_ENV
    account = manager.account_execution; budget = account.action_budget(env=env); runner = manager.busy(platform) or {}
    return {'member': json.dumps(_member_by(manager, w.task[platform]), sort_keys=True, ensure_ascii=False),
            'budget': (budget['hour_used'], budget['day_used'], budget['navigate_used']),
            'duty': _doc(account.db, 'executor_duty', env), 'rest': account.duty_rest(env=env),
            'cooldown': manager.risk_cooldown(platform=platform), 'suspect': _doc(manager.db, 'platform_risk_suspect', platform),
            'page_problem': _doc(manager.db, 'page_recovery', page_problem_key(platform)),
            'runner': (runner.get('id'), runner.get('mode'), runner.get('status')), 'session': manager.session_for(platform)}


def _member(manager, w, platform): return _member_by(manager, w.task[platform])


def _todos(manager):
    return [t for t in manager.attention.reconcile(list(manager.jobs.values()), manager.cases.list()) if t['status'] == 'pending']


def test_liepin_risk_stop_leaves_boss_running(manager, world):
    # 猎聘执行器在页面上看到反自动化类警告（硬风控）：只停猎聘成员、只给猎聘记冷静期；BOSS 成员和执行器照常运行，BOSS 仍可开始运行。
    from cloakup.access import PlatformRiskNotice
    boss_before = _side(manager, world, 'boss')
    async def risk(m, job, session): raise PlatformRiskNotice('外挂')
    run = _strike(manager, world, 'liepin', risk)
    lp = _member(manager, world, 'liepin')
    assert run['status'] == 'failed' and run['platform_risk_notice']['text'] == '外挂' and run['restart_blocked']
    assert lp['status'] == 'paused' and lp['history'][-1]['reason'] == 'platform_risk_notice' and lp['platform_risk']['level'] == 'hard'
    assert manager.risk_cooldown(platform='liepin') and manager.run_blocker('liepin_autopilot', internal=True, platform='liepin')[0] == 'platform_risk_cooldown'
    assert _side(manager, world, 'boss') == boss_before
    assert manager.risk_cooldown() is None and manager.boss_run_blocker('boss_recommend', internal=True) is None
    # 风险提示不让看护重启任何一边；待办只针对猎聘任务。
    assert manager.call(manager.watch_executor()) == [] and _side(manager, world, 'boss') == boss_before
    risk_todos = [t for t in _todos(manager) if 'platform_risk' in t['kind']]
    assert risk_todos and all(t['title'].startswith('【猎聘】') for t in risk_todos)


def test_budgets_counted_separately(manager, world, monkeypatch):
    # 两个执行器经真实的 WebSession._act（只换掉最底层的浏览器动作）做页面操作：各计各的账号预算；
    # 猎聘把本小时页面操作用完后只拦猎聘，BOSS 照常能操作，BOSS 的计数、成员、执行器都不变。
    from cloakup.account_execution import ActionBudgetExhausted, action_limits
    from cloakup.browser import BrowserSession
    async def act(self, kind, fn): return await fn()
    monkeypatch.setattr(BrowserSession, '_act', act)
    sessions = {}
    for platform in ('boss', 'liepin'):
        s = RealWebSession(manager, manager.busy(platform)); s.page = SimpleNamespace(url='https://example.invalid/chat'); sessions[platform] = s
    assert sessions['liepin'].platform == 'liepin' and sessions['boss'].platform == 'boss'
    async def noop(): return None
    def click(platform): return manager.call(sessions[platform]._act('click', noop))
    boss_before = _side(manager, world, 'boss')
    for _ in range(3): click('liepin')
    assert _side(manager, world, 'liepin')['budget'] == (3, 3, 0) and _side(manager, world, 'boss') == boss_before
    lp_before = _side(manager, world, 'liepin')
    click('boss'); click('boss')
    assert _side(manager, world, 'boss')['budget'] == (2, 2, 0) and _side(manager, world, 'liepin') == lp_before
    hour_limit, _ = action_limits()
    for _ in range(hour_limit - 3): click('liepin')
    with pytest.raises(ActionBudgetExhausted): click('liepin')
    assert manager.account_execution.action_budget(env=LP_ENV)['exhausted'] == 'hour' and not manager.account_execution.action_budget()['exhausted']
    assert not sessions['liepin'].page_budget_headroom(1) and sessions['boss'].page_budget_headroom(hour_limit - 2)
    boss_before = _side(manager, world, 'boss')
    click('boss')
    after = _side(manager, world, 'boss')
    assert after['budget'] == (3, 3, 0) and {k: v for k, v in after.items() if k != 'budget'} == {k: v for k, v in boss_before.items() if k != 'budget'}
    assert _side(manager, world, 'liepin')['budget'] == (hour_limit, hour_limit, 0) and _member(manager, world, 'liepin')['status'] == 'running'


def test_duty_rest_separate(manager, world, monkeypatch):
    # 执行器连续运行约 50 分钟后休息：经执行器自己用的 autopilot._duty 记活动；猎聘进入休息只让猎聘的单次运行等，BOSS 不休息；反过来也一样。
    from cloakup import account_execution, autopilot
    monkeypatch.setattr(account_execution, 'DUTY_WORK_SECONDS', 3000)  # conftest 默认不让定时休息插进来，这里用真实的 50 分钟
    def work(env):
        # 执行器每轮开始前记一次活动（每 5 分钟一轮，连续 50 分钟）；最后一轮经执行器自己用的 autopilot._duty。
        start = time.time() - 3000
        for k in range(10): assert manager.account_execution.duty_tick(now=start + 300 * k, env=env) is None
        return autopilot._duty(manager, 'duty_tick', env)
    boss_before = _side(manager, world, 'boss')
    rest = work(LP_ENV)
    assert rest and autopilot._duty(manager, 'duty_rest', LP_ENV) == rest
    assert manager.account_execution.availability(world.case['liepin'], env=LP_ENV)['state'] == 'resting'
    assert manager.run_blocker('liepin_read', platform='liepin')[0] == 'resting'
    assert _side(manager, world, 'boss') == boss_before and autopilot._duty(manager, 'duty_rest', BOSS_ENV) is None
    assert manager.boss_run_blocker('boss_recommend') is None
    assert manager.account_execution.availability(world.case['boss']).get('state') != 'resting'
    # 反过来：BOSS 开始计时并休息，猎聘的休息记录不变。
    lp_before = _side(manager, world, 'liepin')
    boss_rest = work(BOSS_ENV)
    assert boss_rest and manager.boss_run_blocker('boss_recommend')[0] == 'resting'
    assert _side(manager, world, 'liepin') == lp_before
    assert _member(manager, world, 'boss')['status'] == 'running' and _member(manager, world, 'liepin')['status'] == 'running'


def test_liepin_restart_does_not_restart_boss(manager, world, monkeypatch):
    # 猎聘执行器反复出错：看护只重启猎聘任务，退避按猎聘成员自己的连续次数走，连续 4 次后只停猎聘；BOSS 执行器一直是原来那次运行。
    # 之后 BOSS 执行器出错：BOSS 的自动重启从第 1 次（2 分钟）开始，不受猎聘已用完的次数影响，猎聘的计数也不变。
    delays = []; monkeypatch.setattr(web, 'restart_delay', lambda attempt: delays.append(web.RESTART_BACKOFF_SECONDS[attempt]) or 0)
    boss_before = _side(manager, world, 'boss')
    async def boom(m, job, session): raise TimeoutError('x')
    world.behave['liepin'] = boom  # 重启后的新运行同样出错
    first = _strike(manager, world, 'liepin', boom)
    assert first['status'] == 'failed' and not first.get('restart_blocked')
    runs = [first['id']]
    for n in range(4):
        lp = _member(manager, world, 'liepin')
        assert lp['status'] == 'paused' and lp['history'][-1]['reason'] == 'executor_error:TimeoutError' and lp['auto_restart']['next_at'] and lp['auto_restart']['streak'] == n
        assert _side(manager, world, 'boss') == boss_before and not _member(manager, world, 'boss').get('auto_restart')
        assert manager.call(manager.watch_executor()) == [world.task['liepin']]
        run = max((j for j in manager.jobs.values() if j['mode'] == 'liepin_autopilot'), key=lambda j: j['created'])
        assert run['id'] not in runs and run['restart_readonly'] == [world.case['liepin']]; runs.append(run['id'])
        _finished(manager, run['id'])
    lp = _member(manager, world, 'liepin')
    assert delays == [120, 300, 900, 1800] and lp['history'][-1]['reason'] == 'auto_restart_exhausted' and lp['auto_restart']['exhausted'] == 'streak'
    assert manager.call(manager.watch_executor()) == [] and _side(manager, world, 'boss') == boss_before
    assert [t for t in _todos(manager) if t['kind'] == 'auto_restart_exhausted']
    assert len([j for j in manager.jobs.values() if j['mode'] == 'boss_autopilot']) == 1
    # 反过来：BOSS 出错，按 BOSS 成员自己的次数从头排；猎聘的记录不动。
    lp_before = _side(manager, world, 'liepin')
    _strike(manager, world, 'boss', boom)
    boss = _member(manager, world, 'boss')
    assert boss['status'] == 'paused' and boss['auto_restart']['streak'] == 0 and delays[-1] == 120 and boss['auto_restart']['next_at']
    assert _side(manager, world, 'liepin') == lp_before
    assert manager.call(manager.watch_executor()) == [world.task['boss']]
    _wait(manager, lambda: (manager.busy('boss') or {}).get('status') == 'running')
    assert _member(manager, world, 'boss')['status'] == 'running' and _side(manager, world, 'liepin') == lp_before


def test_liepin_page_problem_does_not_pause_boss(manager, world, monkeypatch):
    # 猎聘登录失效（页面级问题）：只暂停猎聘成员并在它上面标页面问题，不自动重启；BOSS 照常运行。
    # 看护按平台只读复查：BOSS 执行器在跑不挡猎聘的复查，复查只用猎聘的会话、只写猎聘的检查记录；猎聘页面好了按 page_recovered 起新的猎聘执行器。
    from cloakup import autopilot
    from cloakup.selection_recovery import page_problem
    from cloakup.sourcing import SourcingError
    import cloakup.task_policy as tp
    monkeypatch.setattr(autopilot, '_page_check_delay', lambda: 0)
    monkeypatch.setattr(tp, 'boss_window_status', lambda schedule, now=None: {'allowed': True, 'next_at': None, 'reason': ''})
    boss_before = _side(manager, world, 'boss')
    async def logged_out(m, job, session):
        raise SourcingError('猎聘已显示登录页面，请管理员在执行浏览器重新登录；未执行任何联系', error_level='page', error_code='login_required')
    run = _strike(manager, world, 'liepin', logged_out)
    lp = _member(manager, world, 'liepin')
    assert run['restart_blocked'] and run['error_class'] == {'level': 'page', 'code': 'login_required'}
    assert lp['status'] == 'paused' and page_problem(lp) == 'login_required' and not lp.get('auto_restart')
    assert manager.session_for('liepin') is not None and manager.session_for('liepin') is not boss_before['session']
    assert _side(manager, world, 'boss') == boss_before
    assert manager.call(manager.watch_executor()) == [] and _side(manager, world, 'boss') == boss_before
    seen = []; state = {'liepin': 'login_required'}
    async def guard(session): seen.append(session.platform); return state.get(session.platform)
    monkeypatch.setattr(autopilot, '_chat_guard', guard)
    manager.call(manager.watch_page_problems())
    assert seen == ['liepin'] and _member(manager, world, 'liepin')['status'] == 'paused'
    assert _doc(manager.db, 'page_recovery', 'page_problem:liepin') and _side(manager, world, 'boss') == boss_before
    state['liepin'] = None; seen.clear()
    manager.call(manager.watch_page_problems())
    lp = _member(manager, world, 'liepin')
    assert seen == ['liepin'] and lp['status'] == 'running' and lp['history'][-1]['reason'] == 'page_recovered' and lp['history'][-1]['actor'] == 'system'
    _wait(manager, lambda: (manager.busy('liepin') or {}).get('status') == 'running')
    fresh = manager.busy('liepin')
    assert fresh['id'] != run['id'] and fresh['restart_readonly'] == [world.case['liepin']]
    assert _side(manager, world, 'boss') == boss_before and _doc(manager.db, 'page_recovery', 'page_problem') is None


@pytest.mark.parametrize('path', ['consent.execute', 'resume.accept_resume_request', 'recommend.switch_job'])
def test_liepin_write_attempt_pauses_only_liepin(manager, world, path):
    # 猎聘执行器经真的猎聘适配走到写入入口：PlatformWriteDisabled 按页面级问题只暂停猎聘成员、不自动重启，生成【猎聘】任务异常待办；
    # BOSS 成员、预算、执行器都不变，也没有 BOSS 的任务异常待办。
    # 12-01 第 3a 批 Task 7：发送与要简历已是真实现（可写），换用仍拒绝的写入占位（接受交换、接收简历；3a 都不做）。
    from cloakup import sourcing_platform as sp
    calls = {'consent.execute': lambda P: P.consent.execute(None, {}, None, {}, {}, 'accept_wechat'),
             'resume.accept_resume_request': lambda P: P.resume.accept_resume_request(None, {}, None, {}, {}, {}),
             'recommend.switch_job': lambda P: P.recommend.switch_job(None, 'j', 't')}  # 11-30 Task 5b：open_list 改为只读实现，换用仍拒绝的写入占位
    boss_before = _side(manager, world, 'boss')
    async def write(m, job, session): await calls[path](sp.adapter_for(web.job_platform(job)))
    run = _strike(manager, world, 'liepin', write)
    lp = _member(manager, world, 'liepin')
    assert run['restart_blocked'] and run['error_class'] == {'level': 'page', 'code': 'platform_write_disabled'}
    assert lp['status'] == 'paused' and lp['history'][-1]['reason'] == 'executor_error:PlatformWriteDisabled' and not lp.get('auto_restart')
    assert manager.call(manager.watch_executor()) == [] and _side(manager, world, 'boss') == boss_before
    execution = [t for t in _todos(manager) if t['kind'] == 'execution']
    assert [t['run_id'] for t in execution] == [run['id']] and execution[0]['title'] == '【猎聘】任务异常待处理'
    assert _side(manager, world, 'liepin')['budget'] == (0, 0, 0)  # 写入被拦在页面动作之前，没有计任何页面操作


def test_liepin_safe_point_leaves_boss_changes_alone(manager, world):
    # 11-29 猎聘第 2 批终审 Critical 1：两个执行器都在跑时，猎聘执行器每轮安全点（autopilot.apply_safe_point_changes）
    # 只应用猎聘任务的问答与岗位变更；排队中的 BOSS 记录原样留着（不改 BOSS 岗位、发布版本），等 BOSS 执行器自己的安全点。
    from cloakup import autopilot, faq_answers, job_changes
    now = time.time()
    manager.db.put(faq_answers.KIND, 'faq-boss', {'id': 'faq-boss', 'task_id': world.task['boss'], 'case_id': world.case['boss'], 'todo_id': 't', 'candidate_id': 'p',
                                                 'question': '候选人询问结算周期', 'answer': '按月结算。', 'status': 'pending', 'at': now})
    manager.db.put(job_changes.KIND, 'jc-boss', {'id': 'jc-boss', 'task_id': world.task['boss'], 'case_id': world.case['boss'], 'action': 'withdraw', 'payload': {}, 'status': 'pending', 'at': now})
    boss_case = manager.cases.load(world.case['boss']); boss_before = _side(manager, world, 'boss')
    autopilot.apply_safe_point_changes(manager, manager.busy('liepin'), 'liepin')
    assert manager.db.get(faq_answers.KIND, 'faq-boss')['status'] == 'pending' and manager.db.get(job_changes.KIND, 'jc-boss')['status'] == 'pending'
    assert manager.cases.load(world.case['boss']) == boss_case and _side(manager, world, 'boss') == boss_before
    # 猎聘在跑不挡 BOSS 判断忙不忙：BOSS 执行器在跑，所以 BOSS 记录仍排队；BOSS 自己的安全点才处理它们。
    assert web.busy_on(manager, 'boss')['mode'] == 'boss_autopilot'
    autopilot.apply_safe_point_changes(manager, manager.busy('boss'), 'boss')
    assert manager.db.get(faq_answers.KIND, 'faq-boss')['status'] != 'pending' and manager.db.get(job_changes.KIND, 'jc-boss')['status'] != 'pending'


def test_liepin_task_does_not_block_boss_environment_check(manager, world, monkeypatch):
    # 11-29 猎聘第 2 批终审 Important 2：环境检查只看 BOSS 的运行与 BOSS 成员。BOSS 成员在跑照样拒绝；
    # BOSS 成员暂停后，猎聘任务还在跑也能做环境检查（BOSS 自动重启前置检查、重启后自动恢复、管理员手动检查都走这里）。
    seen = []
    async def preflight(m, report, reuse=None): seen.append(report['id'])
    monkeypatch.setattr(web, 'preflight', preflight)
    with pytest.raises(ValueError, match='请先暂停全部账号任务'): manager.call(manager.test_environment())
    manager.account_execution.set_task(world.task['boss'], [world.case['boss']], 'paused')
    assert _member(manager, world, 'liepin')['status'] == 'running' and manager.busy('liepin')
    result = manager.call(manager.test_environment())
    _wait(manager, lambda: seen == [result['id']])


# ---- 11-29 审阅修复 B1（BOSS 11-28 被警告后）：看护自动重启猎聘任务前会跑环境检查（test_environment），
# 环境检查的“BOSS 页面可用”会用保留的 BOSS 浏览器打开沟通页、推荐页：猎聘出错却去碰 BOSS 页面。BOSS 任务在跑时环境检查直接报错，
# 猎聘的重启还白白算一次失败。现在非 BOSS 任务的自动重启不做任何 BOSS 环境检查（与 _check_startable 对非 BOSS 任务的要求一致）。
def test_liepin_auto_restart_runs_no_boss_environment_check(manager, world, monkeypatch):
    monkeypatch.setattr(web, 'restart_delay', lambda attempt: 0)
    monkeypatch.setattr(manager, 'latest_readiness', lambda: {'executor_current': False})  # BOSS 环境还没通过快速测试
    checks = []
    async def test_environment(body=None): checks.append(body); raise ValueError('请先暂停全部账号任务并等待安全点，再测试环境')
    monkeypatch.setattr(manager, 'test_environment', test_environment)
    boss_before = _side(manager, world, 'boss')
    async def boom(m, job, session): raise TimeoutError('x')
    first = _strike(manager, world, 'liepin', boom)
    assert first['status'] == 'failed' and _member(manager, world, 'liepin')['auto_restart']['next_at']
    # BOSS 任务在跑：猎聘照常重启，不跑环境检查，不白算一次失败。
    assert manager.call(manager.watch_executor()) == [world.task['liepin']] and checks == []
    lp = _member(manager, world, 'liepin')
    assert lp['status'] == 'running' and lp['auto_restart']['streak'] == 1 and not lp['auto_restart'].get('failure')
    assert _side(manager, world, 'boss') == boss_before
    # 反过来：BOSS 任务的自动重启仍要先通过环境检查（没通过算一次失败、不启动）。
    _strike(manager, world, 'boss', boom)
    assert manager.call(manager.watch_executor()) == [] and len(checks) == 1
    boss = _member(manager, world, 'boss')
    assert boss['status'] == 'paused' and boss['auto_restart']['streak'] == 1 and boss['auto_restart']['failure']


def test_liepin_resume_after_service_restart_runs_no_boss_environment_check(manager, world, monkeypatch):
    # 服务重启后的自动恢复同理：只有猎聘任务等恢复时不跑 BOSS 环境检查；BOSS 任务等恢复而环境检查没过时，猎聘任务照常恢复、BOSS 任务保持暂停。
    monkeypatch.setattr(manager, 'latest_readiness', lambda: {'executor_current': False})
    checks = []
    async def test_environment(body=None): checks.append(body)
    async def no_wait(seconds): pass
    monkeypatch.setattr(manager, 'test_environment', test_environment); monkeypatch.setattr(web, 'backoff_sleep', no_wait)
    async def ended(m, job, session): return {'status': 'succeeded', 'summary': '已同步'}
    def restarted(*platforms):
        for platform in ('boss', 'liepin'):
            if manager.busy(platform): _strike(manager, world, platform, ended)
        manager.restart_resume = []
        for platform in platforms:
            member = _member(manager, world, platform)
            manager.account_execution.set_task(member['id'], member['case_ids'], 'paused', reason='service_restart'); manager.restart_resume.append(member['id'])
    restarted('liepin')
    assert manager.call(manager.resume_after_restart(delay=0)) == [world.task['liepin']] and checks == []
    assert _member(manager, world, 'liepin')['history'][-1]['reason'] == 'auto_resume_after_restart'
    restarted('boss', 'liepin')
    resumed = manager.call(manager.resume_after_restart(delay=0), timeout=30)
    assert resumed == [world.task['liepin']] and len(checks) == 1 + len(web.RESUME_RETRY_SECONDS)
    boss, lp = _member(manager, world, 'boss'), _member(manager, world, 'liepin')
    assert lp['status'] == 'running' and boss['status'] == 'paused' and boss['history'][-1]['reason'] == 'auto_resume_failed:environment_check_failed'


# ---- 12-01 3a 设计 5.1–5.2：可写与可首聊拆开；猎聘岗位的准入、追聊、回复对象都按岗位所属平台判断，不再默认成 BOSS。 ----
def _writable_no_outreach(monkeypatch, liepin_adapter, **changes):
    import dataclasses
    from cloakup import sourcing_platform as sp
    adapter = dataclasses.replace(liepin_adapter, writes_enabled=True, outreach_enabled=False, **changes)
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', adapter)
    return adapter


async def test_outreach_switch_is_separate_from_writes(tmp_path, monkeypatch, liepin_adapter):
    # 12-01 3a 设计 5.1：可写但不可首聊的平台：一轮里不首聊、不排开聊批次，安全点照常做代办，并照常做排队的首聊演练。
    from tests.test_account_execution import _liepin_executor
    from cloakup import browser_errands as be, sourcing_platform as sp
    w = _liepin_executor(tmp_path, monkeypatch, _writable_no_outreach(monkeypatch, liepin_adapter), new_contacts=True)
    rehearsed = []; real_rehearsal = be.rehearsal_at_safe_point
    async def rehearsal(manager, job, session): rehearsed.append(1); return []
    monkeypatch.setattr(be, 'rehearsal_at_safe_point', rehearsal)
    await w.run()
    assert w.calls.contact == [] and not any('开聊' in e for e in w.calls.events)
    assert w.calls.errands and rehearsed == [1]
    assert sp.adapter_for('boss').outreach_enabled is True
    # 演练代办的闸只看可不可首聊：可写不可首聊的平台排队的演练会被取出来做；BOSS（可首聊）照旧不碰。
    queued = []
    monkeypatch.setattr(be, '_queue', lambda db, platform=None: queued.append(platform) or [])
    manager = SimpleNamespace(db=SimpleNamespace(list=lambda *a: []))
    assert await real_rehearsal(manager, {}, SimpleNamespace(platform='liepin')) == [] and queued == ['liepin']
    assert await real_rehearsal(manager, {}, SimpleNamespace(platform='boss')) == [] and queued == ['liepin']


async def test_liepin_member_can_send_uses_its_own_environment(tmp_path, monkeypatch, liepin_adapter):
    # 12-01 3a 设计 5.2：猎聘成员在跑、BOSS 成员暂停时，猎聘岗位的会话决策按猎聘环境核对，不因 BOSS 暂停提前返回。
    import dataclasses
    from cloakup import decision_runtime as dr, sourcing_platform as sp
    from cloakup.account_execution import AccountExecution
    from cloakup.sourcing import CaseStore
    from cloakup.storage import Database
    db = Database(tmp_path); store = CaseStore(tmp_path, db)
    case = store.create('https://h.liepin.com/job/showlistpage', '猎聘岗位'); store.set_autonomy(store.load(case['id']), True, source='test')
    case = store.load(case['id']); assert case['platform'] == 'liepin'
    person = store.add_candidate(case, 'lp-1', 'https://h.liepin.com/im/showmsgnewpage', {'summary': '资料'})
    account = AccountExecution(db); account.set_task('boss-task', ['b1'], 'paused', actor='admin', reason='manual')
    account.set_task('lp-task', [case['id']], 'running', env=LP_ENV)
    calls = []
    real = account.can_send
    def can_send(cid, **kw): calls.append((cid, kw)); return real(cid, **kw)
    class Reached(Exception): pass
    async def inspect(session): raise Reached
    resume = SimpleNamespace(inspect_permissions=inspect, reconcile_permission=None, accept_resume_request=None)
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(liepin_adapter, resume=resume))
    async def checkpoint(job): pass
    manager = SimpleNamespace(cases=store, db=db, checkpoint=checkpoint, account_execution=SimpleNamespace(can_send=can_send))
    with pytest.raises(Reached): await dr.run_conversation(manager, {'account_runner': True}, SimpleNamespace(platform='liepin'), case['id'], person['id'], {})
    assert calls == [(case['id'], {'env': LP_ENV})]


async def test_followup_and_reply_target_get_the_case_platform(tmp_path, monkeypatch, liepin_adapter):
    # 12-01 3a 设计 5.2：猎聘岗位上收件流程判断追聊与回复对象时带 platform='liepin'（不再按 BOSS 的简历申请文字判断）。
    import dataclasses
    from cloakup import autopilot as ap, boss_chat, decision_runtime, followup, resume_archive, sourcing_platform as sp
    from cloakup.sourcing import CaseStore
    adapter = dataclasses.replace(sp.adapter_for('boss'), platform='liepin', environment_id=LP_ENV, state_key='liepin', hosts=('liepin.com',), label='猎聘', outreach_enabled=False, self_heal=False)
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', adapter)
    store = CaseStore(tmp_path)
    case = store.create('https://h.liepin.com/job/showlistpage', '测试岗位'); case = store.load(case['id'])
    person = store.add_candidate(case, 'candidate:12-0', 'https://h.liepin.com/im/showmsgnewpage', {'summary': '资料'})
    person['conversation'] = {'chat_id': '12-0', 'receiver': '测试候选人', 'job_title': '测试岗位'}; store.save(case)
    async def menu(session): return [{'chat_id': '12-0', 'text': '测试岗位', 'unread': False}]
    async def open_chat(session, **binding): return {'valid': True, 'chat_id': binding['chat_id'], 'fingerprint': 'f', 'coverage': '当前加载', 'messages': []}
    async def noop(*a, **k): pass
    monkeypatch.setattr(boss_chat, 'open_menu', menu); monkeypatch.setattr(boss_chat, 'open_conversation', open_chat)
    monkeypatch.setattr(resume_archive, 'capture', noop); monkeypatch.setattr(decision_runtime, 'run_conversation', noop)
    seen = {'evaluate': [], 'reply_target': []}
    real_evaluate, real_target = followup.evaluate, decision_runtime.reply_target
    def evaluate(case, person, now=None, platform='boss'): seen['evaluate'].append(platform); return real_evaluate(case, person, now, platform)
    def reply_target(person, platform='boss'): seen['reply_target'].append(platform); return real_target(person, platform)
    monkeypatch.setattr(followup, 'evaluate', evaluate); monkeypatch.setattr(decision_runtime, 'reply_target', reply_target)
    manager = SimpleNamespace(cases=store, checkpoint=noop, event=lambda *a: None)
    await ap.sync_and_follow(manager, {'id': 'run', 'params': {'read_only': True}}, SimpleNamespace(platform='liepin'), store.load(case['id']))
    assert seen['evaluate'] and set(seen['evaluate']) == {'liepin'}
    assert seen['reply_target'] and set(seen['reply_target']) == {'liepin'}


# ---- 12-01 3a 设计 5.7：候选人发来的卡片类消息（附件、平台卡片、交换联系方式请求）不自动回复，转人工（待办 liepin_manual_card）。 ----
@pytest.fixture
def card_world(tmp_path, monkeypatch, liepin_adapter):
    """猎聘收件替身（适配 writes_enabled=True、origin_gate=True；真猎聘适配在任务 7 之前仍只读）：记下进入决策的候选人与事件。"""
    import dataclasses
    from cloakup import autopilot as ap, decision_runtime, resume_archive, sourcing_platform as sp
    from cloakup.sourcing import CaseStore
    from cloakup.storage import Database
    from tests.test_conversation_origin import _Chat
    w = SimpleNamespace(conversations=[], events=[])
    async def noop(*a, **k): pass
    async def run_conversation(manager, job, session, case_id, candidate_id, snap): w.conversations.append(candidate_id)
    monkeypatch.setattr(resume_archive, 'capture', noop); monkeypatch.setattr(decision_runtime, 'run_conversation', run_conversation)
    w.db = Database(tmp_path); w.store = CaseStore(tmp_path, w.db)
    w.manager = SimpleNamespace(cases=w.store, checkpoint=noop, event=lambda job, kind, message: w.events.append(message))
    case = w.store.create('https://h.liepin.com/job/showlistpage', '测试岗位'); w.store.set_autonomy(w.store.load(case['id']), True, source='test')
    w.case_id = case['id']
    def install(rows, snapshots):
        w.chat = _Chat(rows, snapshots)
        monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(liepin_adapter, chat=w.chat, writes_enabled=True, origin_gate=True))
    w.install = install
    async def round_():return await ap.sync_and_follow(w.manager, {'id': 'run', 'params': {}}, SimpleNamespace(platform='liepin'), w.store.load(w.case_id))
    w.round = round_
    def person(chat_id):return next(p for p in w.store.load(w.case_id)['candidates'].values() if (p.get('conversation') or {}).get('chat_id') == chat_id)
    w.person = person
    def todos():
        from cloakup.attention import AttentionStore
        return [t for t in AttentionStore(w.db).reconcile([], [w.store.load(w.case_id)]) if t['kind'] == 'liepin_manual_card']
    w.todos = todos
    return w


def _card(i, direction, text='附件简历.pdf'):
    from tests.test_conversation_origin import _msg
    return {**_msg(i, direction, text), 'card': True}


async def test_inbound_card_holds_the_chat_and_raises_a_todo(card_world):
    # 12-01 3a 设计 5.7：候选人发来卡片（附件简历等）→ 这一轮不进决策（不回复），候选人记 manual_review，事件计入日报，生成待办；
    # 待办在关闭前一直在；列表摘要没变时下一轮不再为“来信待处理”反复打开。
    from cloakup import autopilot as ap, daily_report as dr
    from tests.test_conversation_origin import _msg
    w = card_world
    w.install([{'chat_id': 'k1', 'text': '[卡片]', 'unread': True, 'new_greeting': True}], {'k1': {'messages': [_msg(1, 'in', '您好'), _card(2, 'in')], 'first_direction': 'in'}})
    await w.round()
    person = w.person('k1')
    assert w.conversations == [] and person['manual_review']['kind'] == 'card' and person['manual_review']['message_id'] == 'm2' and person['manual_review']['at']
    assert w.chat.released == [1]
    event = next(e for e in w.events if ap.CARD_MANUAL_REVIEW in e)
    assert dr._classify({'kind': 'step', 'message': event}) == ('manual_card', 'manual')
    [todo] = w.todos()
    assert todo['status'] == 'pending' and todo['manual_close'] and todo['candidate_id'] == person['id']
    from cloakup.attention import AttentionStore
    assert not any(t['kind'] == 'question' and t.get('reply_id') == 'm2' for t in AttentionStore(w.db).reconcile([], [w.store.load(w.case_id)]))
    assert '请人工查看并下载归档' in todo['detail'] and '由顾问处理' in todo['detail'] and '没有自动回复' in todo['detail']
    # 12-08：转人工的卡片复核一次（看它现在是不是认得出的简历），仍认不出就记下已复核，之后不再为它打开。
    await w.round()
    assert w.chat.opened == ['k1', 'k1'] and w.conversations == [] and w.person('k1')['manual_review']['rechecked'] is True
    await w.round()
    assert w.chat.opened == ['k1', 'k1'] and w.conversations == []


async def test_closing_the_todo_resumes_the_chat(card_world):
    # 12-01 3a 设计 5.7：管理员写说明关闭待办 → 清除 manual_review、恢复处理；已看过的卡片不再触发转人工，卡片本身不再当作待回复的来信；
    # 候选人之后发来的文字照常进决策。
    from cloakup.attention import AttentionStore
    from tests.test_conversation_origin import _msg
    w = card_world
    rows = [{'chat_id': 'k2', 'text': '[卡片]', 'unread': True, 'new_greeting': True}]
    w.install(rows, {'k2': {'messages': [_msg(1, 'in', '您好'), _card(2, 'in')], 'first_direction': 'in'}})
    await w.round()
    [todo] = w.todos()
    AttentionStore(w.db).update(todo['id'], {'status': 'resolved', 'note': '已下载归档'})
    w.chat.rows = [{**rows[0], 'text': '请问什么时候面试'}]
    w.chat.snapshots['k2'] = {'messages': [_msg(1, 'in', '您好'), _card(2, 'in'), _msg(3, 'in', '请问什么时候面试')], 'first_direction': 'in'}
    await w.round()
    person = w.person('k2')
    assert 'manual_review' not in person and w.conversations == [person['id']]
    assert 'm2' in person['manual_reviewed']
    assert all(t['status'] == 'resolved' for t in w.todos())
    assert any(a['kind'] == 'manual_review_cleared' for a in w.store.load(w.case_id)['audit'])


async def test_card_closed_without_new_message_does_not_reply_to_the_card(card_world):
    # 12-01 3a 设计 5.7：管理员关闭待办后候选人没有新消息：卡片已由人处理，不再对卡片本身自动回复。
    from cloakup.attention import AttentionStore
    w = card_world
    w.install([{'chat_id': 'k5', 'text': '[卡片]', 'unread': True, 'new_greeting': True}], {'k5': {'messages': [_card(1, 'in')], 'first_direction': 'in'}})
    await w.round()
    [todo] = w.todos()
    AttentionStore(w.db).update(todo['id'], {'status': 'resolved', 'note': '已处理'})
    await w.round()
    person = w.person('k5')
    assert 'manual_review' not in person and person['handled_reply_id'] == 'm1'


async def test_outbound_card_does_not_trigger_review(card_world):
    # 12-01 3a 设计 5.7：我方发出的卡片（如索要简历卡片）不转人工，照常进决策。
    from tests.test_conversation_origin import _msg
    w = card_world
    w.install([{'chat_id': 'k3', 'text': '你好', 'unread': True, 'new_greeting': True}], {'k3': {'messages': [_msg(1, 'in', '您好'), _card(2, 'out', '索要简历')], 'first_direction': 'in'}})
    await w.round()
    person = w.person('k3')
    assert 'manual_review' not in person and w.conversations == [person['id']] and w.todos() == []


async def test_first_message_card_still_counts_as_candidate_origin(card_world):
    # 12-01 3a 设计 5.3：候选人发来的第一条是卡片（投递、简历卡片）→ 仍算候选人发起；卡片本身按 5.7 转人工、不回复。
    w = card_world
    w.install([{'chat_id': 'k4', 'text': '[卡片]', 'unread': True, 'new_greeting': True}], {'k4': {'messages': [_card(1, 'in', '投递了您的职位')], 'first_direction': 'in'}})
    await w.round()
    person = w.person('k4')
    assert person['conversation_origin'] == 'candidate' and person['manual_review']['message_id'] == 'm1' and w.conversations == []
    assert len(w.todos()) == 1


async def test_liepin_resume_controls_use_the_liepin_inspect(monkeypatch):
    # 12-01 3a Task 6：猎聘 resume.inspect_permissions 返回 liepin_requests.inspect 的结果（P.requests.available 能看到“索要简历”按钮），
    # 并保留 boss_resume 合并后的全部键（空）；申请发简历的文字仍按“不是”判断。
    from cloakup import liepin_readonly, liepin_requests
    async def inspect(session): return {'buttons': {'ask_resume': {'enabled': True}}, 'requests': [], 'cards': []}
    monkeypatch.setattr(liepin_requests, 'inspect', inspect)
    controls = await liepin_readonly.resume.inspect_permissions(object())
    assert controls['buttons'] == {'ask_resume': {'enabled': True}}
    assert set(controls) >= {'requests', 'accepted', 'debug', 'buttons', 'cards', 'confirmations', 'contact_requests', 'contact_accepted'}
    assert liepin_readonly.resume.is_permission_text('我想要一份您的附件简历，您是否同意') is False


async def test_liepin_outreach_opens_behind_the_admin_first_switch(tmp_path, monkeypatch, liepin_adapter):
    # 12-01 3a 任务 7（设计 5.1）：真猎聘适配打开写入（回复、追聊、索要简历）；会话按发起方准入、发出文字查联系方式。
    # 12-02 第 3b 批 Task 8：真适配放开首聊——执行器这一轮排首聊批次（只开猎聘岗位，不碰 BOSS 岗位），安全点照常做代办，也照常做排队的首聊演练；
    # 第一次“立即沟通”仍由管理员亲手点（人工阶段开关不动）。运行参数关掉主动寻访时不开批。
    from tests.test_account_execution import _liepin_executor
    from cloakup import browser_errands as be, liepin_contact
    assert (liepin_adapter.writes_enabled, liepin_adapter.outreach_enabled, liepin_adapter.origin_gate, liepin_adapter.contact_filter, liepin_adapter.self_heal) == (True, True, True, True, False)
    assert liepin_contact.LIEPIN_FIRST_CONTACT_AUTO is False
    rehearsed = []
    async def rehearsal(manager, job, session): rehearsed.append(session.platform); return []
    monkeypatch.setattr(be, 'rehearsal_at_safe_point', rehearsal)
    w = _liepin_executor(tmp_path, monkeypatch, liepin_adapter, new_contacts=True)
    w.cases['l1']['platform'] = 'liepin'
    await w.run()
    assert w.calls.contact and set(w.calls.contact) == {'l1'} and sum('开始主动开聊批次' in e for e in w.calls.events) == 1
    assert w.calls.errands and rehearsed == ['liepin']
    quiet = _liepin_executor(tmp_path / 'quiet', monkeypatch, liepin_adapter, new_contacts=False)
    quiet.cases['l1']['platform'] = 'liepin'
    await quiet.run()
    assert quiet.calls.contact == [] and not any('开聊' in e for e in quiet.calls.events)
    assert w.calls.sync and all(read_only is not True for cid, read_only, _ in w.calls.sync if cid == 'l1')
