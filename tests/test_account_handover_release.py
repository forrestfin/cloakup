"""12-12 账号交接 Task 7（设计 §5.8）：发布门槛、BOSS 重新绑定与交接后自动验收发布（不自动恢复）。"""
import asyncio
import types

import pytest

from cloakup import account_handover as ah
from cloakup.agent_workspace import StartBlocked, assert_release_ready
from cloakup.attention import AUTO_RESUME_FAILURES
from cloakup.boss_jobs import job_url
from tests.test_agent_workspace import publish_validated, setup  # noqa: F401  复用发布用例的夹具

NEW_EID = 'newEncryptId01'


def _handover(db, hid='h1', state='waiting_login', platform='boss'):
    db.put('account_handover', hid, {'id': hid, 'platform': platform, 'state': state}); db.put('account_handover_current', platform, {'id': hid})


def _bind(m, *names):
    from cloakup.workbench import Workbench
    for name in names: setattr(m, name, types.MethodType(getattr(Workbench, name), m))


def _after_handover(lab, m, t, c, monkeypatch, *, fail=None, error=None):
    """生效版本已验收发布；之后 BOSS 账号交接（waiting_login），岗位带 needs_rebind；新账号职位列表里有同名职位。验收是假的。"""
    import cloakup.agent_workspace as aw
    import cloakup.workbench as web
    publish_validated(lab, t)
    _handover(m.db)
    raw = m.db.get('case', c['id']); raw.update(needs_rebind=True, handed_over_job_url=raw['job']['url'], account_handover={'at': 1.0, 'id': 'h1'}); m.cases.save(raw)
    m.db.put('boss_job_list', 'boss', {'id': 'boss', 'jobs': [{'encrypt_id': NEW_EID, 'title': raw['job']['label']}, {'encrypt_id': 'otherJobId02', 'title': '别的职位'}]})
    calls = {'validate': 0, 'events': [], 'sleeps': [], 'logs': []}
    async def simulate(bundle, fixtures, client, root, disclosure):
        calls['validate'] += 1
        if error: raise error
        rows = [{'fixture_id': f['id'], 'passed': not fail, 'expected_routes': f['expected_routes'], 'actual_route': 'continue', 'harness_trace': {'runtime': 'deepseek-harness'}} for f in fixtures]
        return {'passed': not fail, 'real_writes': 0, 'outcomes': rows}
    monkeypatch.setattr(aw, 'simulate_bundle', simulate)
    async def no_sleep(seconds): calls['sleeps'].append(seconds)
    monkeypatch.setattr(web, 'backoff_sleep', no_sleep)
    real = __import__('cloakup.logbook', fromlist=['log']).log
    def log(*a, **k):
        if k.get('type') == 'account_handover': calls['logs'].append(k)
        return real(*a, **k)
    monkeypatch.setattr('cloakup.logbook.log', log)
    m.runner_event = lambda job, message: calls['events'].append(message)
    async def never(*a, **k): pytest.fail('交接后的自动发布不能恢复任务')
    m.start_account_task = never
    _bind(m, 'rebind_boss_job', 'maybe_handover_release', 'handover_release', '_await_release_test', 'request_auto_release', 'auto_release')
    return calls


def test_release_before_handover_is_blocked_with_account_handover_code_12_12(setup, monkeypatch):
    lab, m, t, c = setup; publish_validated(lab, t)
    assert assert_release_ready(m, t['id']) is None
    _handover(m.db, state='preparing')
    assert assert_release_ready(m, t['id']) is None   # 写库还没完成：门槛只看 waiting_login／done
    for state in ('waiting_login', 'done'):
        _handover(m.db, state=state)
        with pytest.raises(StartBlocked) as raised: assert_release_ready(m, t['id'])
        assert raised.value.code == 'account_handover' and str(raised.value) == '账号已交接：请在新账号里重新绑定岗位，系统验收发布后再恢复任务'
    _handover(m.db, state='rolled_back')
    assert assert_release_ready(m, t['id']) is None
    _handover(m.db, hid='hl', platform='liepin')   # 别的平台交接不挡 BOSS 任务
    assert assert_release_ready(m, t['id']) is None
    assert '账号已交接' in AUTO_RESUME_FAILURES['account_handover']
    # 代码更新后的自动发布只管 release_changed：交接挡下的任务不由它发起
    _handover(m.db, hid='h2', state='done'); monkeypatch.setenv('CLOAKUP_AUTO_RESUME', '1')
    _bind(m, 'request_auto_release', 'auto_release')
    assert m.request_auto_release(t['id'], 'admin_resume', admin=True) is False and not getattr(m, 'auto_release_flows', {}).get(t['id'])


def test_release_after_handover_carries_the_handover_id_12_12(setup):
    lab, m, t, c = setup
    released, _ = publish_validated(lab, t)
    assert released['handover_id'] is None and m.db.get('agent_release', t['id'])['handover_id'] is None
    _handover(m.db, state='done')
    released, _ = publish_validated(lab, t)
    assert released['handover_id'] == 'h1' and m.db.get('agent_release', t['id'])['handover_id'] == 'h1'
    assert assert_release_ready(m, t['id']) is None
    _handover(m.db, hid='h0', state='rolled_back')
    assert publish_validated(lab, t)[0]['handover_id'] is None


async def test_boss_rebind_swaps_only_the_url_and_requires_same_title_12_12(setup, monkeypatch):
    lab, m, t, c = setup; calls = _after_handover(lab, m, t, c, monkeypatch)
    triggered = []; m.maybe_handover_release = lambda platform: triggered.append(platform) or []
    before = m.db.get('case', c['id']); rev = m.db.revision('case', c['id'])
    with pytest.raises(ValueError, match='新账号的职位名称与岗位不同，请新建岗位'): m.rebind_boss_job(c['id'], {'encrypt_id': 'otherJobId02'})
    with pytest.raises(ValueError, match='职位列表'): m.rebind_boss_job(c['id'], {'encrypt_id': 'missingJob03'})
    m.busy = lambda platform=None: {'id': 'run', 'task_id': t['id']}
    with pytest.raises(ValueError, match='执行器尚未到达安全点，请等待'): m.rebind_boss_job(c['id'], {'encrypt_id': NEW_EID})
    m.busy = lambda platform=None: None
    assert m.db.get('case', c['id']) == before and triggered == []
    result = m.rebind_boss_job(c['id'], {'encrypt_id': NEW_EID})
    after = m.db.get('case', c['id'])
    assert after['job']['url'] == job_url(NEW_EID) == result['job_url'] and 'needs_rebind' not in after and m.db.revision('case', c['id']) > rev
    assert {k: v for k, v in after['job'].items() if k != 'url'} == {k: v for k, v in before['job'].items() if k != 'url'}
    assert {k: v for k, v in after.items() if k not in ('job', 'needs_rebind', 'updated_at')} == {k: v for k, v in before.items() if k not in ('job', 'needs_rebind', 'updated_at')}
    assert triggered == ['boss'] and [(l['step'], l['actor'], l['case_id']) for l in calls['logs']] == [('rebind', 'admin', c['id'])]
    with pytest.raises(ValueError, match='不需要重新绑定'): m.rebind_boss_job(c['id'], {'encrypt_id': NEW_EID})
    raw = m.db.get('case', c['id']); raw.update(platform='liepin', needs_rebind=True); m.cases.save(raw)
    with pytest.raises(ValueError, match='猎聘'): m.rebind_boss_job(c['id'], {'encrypt_id': NEW_EID})


async def test_last_rebind_triggers_validate_and_publish_without_resuming_12_12(setup, monkeypatch):
    lab, m, t, c = setup; calls = _after_handover(lab, m, t, c, monkeypatch); m.loop = asyncio.get_running_loop()
    other = m.cases.create('https://www.zhipin.com/web/chat/job-list', '另一个岗位'); other['needs_rebind'] = True; m.cases.save(other)
    m.account_execution.set_task('other-task', [other['id']], 'paused')   # 终审 I-2：只有在用（未停止的任务成员）的岗位挡自动发布
    with pytest.raises(StartBlocked): assert_release_ready(m, t['id'])
    m.rebind_boss_job(c['id'], {'encrypt_id': NEW_EID})
    assert m.maybe_handover_release('boss') == [] and not getattr(m, 'handover_release_flows', {})   # 本平台还有在用的岗位没绑：不发起
    raw = m.db.get('case', other['id']); raw.pop('needs_rebind'); m.cases.save(raw)
    assert m.maybe_handover_release('boss') == [t['id']]
    assert m.maybe_handover_release('boss') == []   # 同一任务同时只有一个流程
    record = await m.handover_release_flows[t['id']]
    release = m.db.get('agent_release', t['id'])
    assert record['result'] == 'published' and record['handover_id'] == 'h1' and calls['validate'] == 1
    assert release['handover_id'] == 'h1' and assert_release_ready(m, t['id']) is None
    bundle = m.db.get('agent_bundle', release['version_id'])['bundle']
    assert bundle['sources'][0]['job']['url'] == job_url(NEW_EID) and m.db.get('agent_test', release['test_id'])['mode'] == 'validate'
    member = next(x for x in m.account_execution.members() if x['id'] == t['id'])
    assert member['status'] == 'paused'   # 不自动恢复：管理员确认新账号正常后自己点恢复
    steps = [l['step'] for l in calls['logs']]
    assert steps == ['rebind', 'release_start', 'release_validate', 'release_published'] and all(l['actor'] == 'system' for l in calls['logs'][1:])
    assert any('账号交接后系统开始自动验收' in e for e in calls['events']) and any('账号交接后自动验收通过并已发布' in e for e in calls['events'])
    assert m.maybe_handover_release('boss') == []   # 已为这次交接发布过：不再发起


async def test_handover_release_failure_raises_a_todo_and_never_resumes_12_12(setup, monkeypatch):
    from cloakup.attention import AttentionStore
    from cloakup.daily_report import _classify
    lab, m, t, c = setup; calls = _after_handover(lab, m, t, c, monkeypatch, fail=True); m.loop = asyncio.get_running_loop()
    m.rebind_boss_job(c['id'], {'encrypt_id': NEW_EID})
    record = await m.handover_release_flows[t['id']]
    assert record['result'] == 'validation_failed' and record['attempts'] == 2 and calls['validate'] == 2
    assert m.db.get('agent_release', t['id']).get('handover_id') is None and m.account_execution.members()[0]['status'] == 'paused'
    todos = [x for x in AttentionStore(m.db).reconcile([], m.cases.list()) if x['kind'] == 'auto_release_failed' and x['status'] != 'resolved']
    assert len(todos) == 1 and '账号交接' in todos[0]['title'] + todos[0]['detail'] and todos[0]['task_id'] == t['id']
    assert m.maybe_handover_release('boss') == []   # 已试满：不再自动重试
    for e in calls['events']: assert _classify({'message': e}) and _classify({'message': e})[0] == 'account_handover_release'
    # 管理员手动验收发布后待办自动关闭
    publish_validated(lab, t)
    assert not [x for x in AttentionStore(m.db).reconcile([], m.cases.list()) if x['kind'] == 'auto_release_failed' and x['status'] != 'resolved']


async def test_handover_release_error_retries_with_backoff_then_gives_up_12_12(setup, monkeypatch):
    lab, m, t, c = setup; calls = _after_handover(lab, m, t, c, monkeypatch, error=RuntimeError('gateway down')); m.loop = asyncio.get_running_loop()
    m.rebind_boss_job(c['id'], {'encrypt_id': NEW_EID})
    record = await m.handover_release_flows[t['id']]
    assert record['result'] == 'failed' and record['attempts'] == 2 and len(calls['sleeps']) == 1
    assert [l['step'] for l in calls['logs']].count('release_error') == 2 and calls['logs'][-1]['step'] == 'release_failed'


async def test_interrupted_handover_release_continues_after_a_restart_12_12(setup, monkeypatch):
    # 服务在验收中途重启：记录停在 running、第 1 次；重启后接着做（算第 2 次），不从头再试 2 次。
    lab, m, t, c = setup; calls = _after_handover(lab, m, t, c, monkeypatch); m.loop = asyncio.get_running_loop()
    raw = m.db.get('case', c['id']); raw['job']['url'] = job_url(NEW_EID); raw.pop('needs_rebind'); m.cases.save(raw)
    m.db.put('handover_release', t['id'], {'id': t['id'], 'handover_id': 'h1', 'attempts': 1, 'result': 'running', 'stage': 'validate'})
    assert m.maybe_handover_release('boss') == [t['id']]
    record = await m.handover_release_flows[t['id']]
    assert record['result'] == 'published' and record['attempts'] == 2 and m.db.get('agent_release', t['id'])['handover_id'] == 'h1'


def test_manual_redraft_after_rebind_takes_the_new_job_and_keeps_jd_edits_12_12(setup, monkeypatch):
    # 待办让管理员在 Agent 工作空间重新验收：按生效版本建的草案里岗位地址还是旧的，不能因此被当成改了岗位地址拒绝；草案里改过的 JD 正文照旧保留。
    import copy
    lab, m, t, c = setup; _after_handover(lab, m, t, c, monkeypatch); m.maybe_handover_release = lambda platform: []
    m.rebind_boss_job(c['id'], {'encrypt_id': NEW_EID})
    draft = lab.draft(t['id'], {})
    assert draft['bundle']['sources'][0]['job']['url'] == job_url(NEW_EID)
    bundle = copy.deepcopy(lab.db.get('agent_bundle', lab.db.get('agent_release', t['id'])['version_id'])['bundle'])
    bundle['sources'][0]['job']['snapshot']['requirements'] = '改过的 JD 正文'; bundle['sources'][0]['anonymous_job']['requirements'] = ['改过的 JD 正文。']
    edited = lab.draft(t['id'], {'draft_id': draft['id'], 'expected_revision': draft['revision'], 'bundle': bundle})
    assert edited['bundle']['sources'][0]['job']['url'] == job_url(NEW_EID) and edited['bundle']['sources'][0]['job']['snapshot']['requirements'] == '改过的 JD 正文'
    stale = copy.deepcopy(bundle); stale['sources'][0]['job'].update(url='https://www.zhipin.com/web/chat/job/edit?encryptId=thirdJob003', revision=99)
    with pytest.raises(ValueError, match='不能修改岗位标识、地址'): lab.draft(t['id'], {'bundle': stale})   # 地址之外还改了别的：不替换，照旧拒绝
    raw = m.db.get('case', c['id']); raw.pop('handed_over_job_url'); m.cases.save(raw)   # 没交接过的岗位：地址不同照旧拒绝
    with pytest.raises(ValueError, match='不能修改岗位标识、地址'): lab.draft(t['id'], {})


async def test_rebind_refuses_a_job_already_bound_elsewhere_by_its_id_12_12(setup, monkeypatch):
    lab, m, t, c = setup; _after_handover(lab, m, t, c, monkeypatch); m.maybe_handover_release = lambda platform: []
    other = m.cases.create('https://www.zhipin.com/web/chat/job/edit?from=x&encryptId=' + NEW_EID, '别的岗位')   # 同一个岗位标识，地址写法不同
    with pytest.raises(ValueError, match='已绑定到另一个岗位'): m.rebind_boss_job(c['id'], {'encrypt_id': NEW_EID})
    assert m.db.get('case', c['id'])['needs_rebind'] and other['id']


async def test_stopped_tasks_get_no_handover_release_12_12(setup, monkeypatch):
    lab, m, t, c = setup; _after_handover(lab, m, t, c, monkeypatch); m.loop = asyncio.get_running_loop()
    m.account_execution.set_task(t['id'], [c['id']], 'stopped', actor='admin', reason='stop')
    m.rebind_boss_job(c['id'], {'encrypt_id': NEW_EID})
    assert m.maybe_handover_release('boss') == [] and not getattr(m, 'handover_release_flows', {})


async def test_restart_during_the_last_attempt_fails_the_record_and_raises_a_todo_12_12(setup, monkeypatch):
    # 修正轮 1：最后一次尝试中途重启，记录停在 running、次数已满：不能就此一直挡着没人知道，记为失败并生成待办。
    from cloakup.attention import AttentionStore
    from cloakup.workbench import AUTO_RELEASE_MAX_ATTEMPTS
    lab, m, t, c = setup; calls = _after_handover(lab, m, t, c, monkeypatch); m.loop = asyncio.get_running_loop()
    raw = m.db.get('case', c['id']); raw['job']['url'] = job_url(NEW_EID); raw.pop('needs_rebind'); m.cases.save(raw)
    m.db.put('handover_release', t['id'], {'id': t['id'], 'handover_id': 'h1', 'attempts': AUTO_RELEASE_MAX_ATTEMPTS, 'result': 'running', 'stage': 'validate'})
    assert m.maybe_handover_release('boss') == [] and calls['validate'] == 0
    record = m.db.get('handover_release', t['id'])
    assert record['result'] == 'failed' and record['error'] == '服务重启中断了自动验收' and calls['logs'][-1]['step'] == 'release_failed'
    todos = [x for x in AttentionStore(m.db).reconcile([], m.cases.list()) if x['kind'] == 'auto_release_failed' and x['status'] != 'resolved']
    assert len(todos) == 1 and '服务重启中断了自动验收' in todos[0]['detail']


def test_publish_before_all_jobs_rebound_carries_no_handover_id_12_12(setup):
    # 终审 M-2：还有在用的岗位没重新绑定时完整验收发布，不带交接编号；最后一个岗位绑定后系统的自动验收发布照常发起。
    lab, m, t, c = setup
    other = m.cases.create('https://www.zhipin.com/web/chat/job-list', '另一个岗位'); other['needs_rebind'] = True; m.cases.save(other)
    m.account_execution.set_task('other-task', [other['id']], 'paused')
    _handover(m.db, state='done')
    assert publish_validated(lab, t)[0]['handover_id'] is None
    raw = m.db.get('case', other['id']); raw.pop('needs_rebind'); m.cases.save(raw)
    assert publish_validated(lab, t)[0]['handover_id'] == 'h1'


def test_publish_flags_a_job_still_on_the_old_account_12_12(setup):
    # 终审 I-2：交接时不在用的岗位，之后经完整发布进任务、职位地址仍是旧账号的：标 needs_rebind，这次发布不带交接编号。
    lab, m, t, c = setup
    _handover(m.db, state='done')
    raw = m.db.get('case', c['id']); raw.update(handed_over_job_url=raw['job']['url'], account_handover={'at': 1.0, 'id': 'h1'}); m.cases.save(raw)
    released, _ = publish_validated(lab, t)
    assert m.db.get('case', c['id'])['needs_rebind'] is True and released['handover_id'] is None


def test_second_publish_with_an_own_job_still_on_the_old_account_carries_no_handover_id_12_12(setup):
    # 12-12 终审复审 N-2：任务不在用（停止）时，第一次发布标上 needs_rebind；第二次发布 flag_stale_binding 不再新标、all_rebound 又不看不在用的岗位，
    # 原来就带上了交接编号。本次发布的岗位自己还要重新绑定时一律不带。
    lab, m, t, c = setup; m.account_execution.set_task(t['id'], [c['id']], 'stopped')
    _handover(m.db, state='done')
    raw = m.db.get('case', c['id']); raw.update(handed_over_job_url=raw['job']['url'], account_handover={'at': 1.0, 'id': 'h1'}); m.cases.save(raw)
    assert publish_validated(lab, t)[0]['handover_id'] is None and m.db.get('case', c['id'])['needs_rebind'] is True
    assert publish_validated(lab, t)[0]['handover_id'] is None
    raw = m.db.get('case', c['id']); raw.pop('needs_rebind'); raw['job']['url'] = job_url(NEW_EID); m.cases.save(raw)
    assert publish_validated(lab, t)[0]['handover_id'] == 'h1'


async def test_interrupted_rollback_blocks_auto_release_and_rebind_12_12(setup, monkeypatch):
    # 12-12 终审复审 N-3：回滚换回了登录资料、记录还没恢复（waiting_login + step=rollback_dirs）时 gate_id 仍返回交接编号；
    # 这时不发起交接后的自动验收发布，已起的流程也不建草案；BOSS 重新绑定按 account_handover_in_progress 拒绝（回滚未完成）。
    lab, m, t, c = setup; calls = _after_handover(lab, m, t, c, monkeypatch); m.loop = asyncio.get_running_loop(); m.account_handover_rollbacks = set()
    rec = m.db.get('account_handover', 'h1'); rec['step'] = 'rollback_dirs'; m.db.put('account_handover', 'h1', rec)
    with pytest.raises(StartBlocked) as raised: m.rebind_boss_job(c['id'], {'encrypt_id': NEW_EID})
    assert raised.value.code == 'account_handover_in_progress' and '回滚未完成' in str(raised.value) and m.db.get('case', c['id'])['needs_rebind'] is True
    raw = m.db.get('case', c['id']); raw.pop('needs_rebind'); m.cases.save(raw)
    assert m.maybe_handover_release('boss') == [] and not getattr(m, 'handover_release_flows', {})
    await m.handover_release(t['id'])
    assert calls['validate'] == 0 and not [l for l in calls['logs'] if l['step'].startswith('release_')]
