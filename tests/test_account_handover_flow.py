"""12-12 账号交接 Task 4：工作台上的交接流程、回滚、重启续做与接口。"""
import asyncio
import json
import os
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace as NS

import pytest

from cloakup import account_handover as ah
from cloakup import workbench as web
from cloakup.storage import Database

CB = 'b' * 32


class Session:
    def __init__(self): self.context = object(); self.page = NS(is_closed=lambda: False); self.closed = False
    async def close(self): self.closed = True; self.context = None


def _seed(root):
    """BOSS 岗位一位联系过的候选人；BOSS 任务三条：运行中、系统暂停、管理员暂停；猎聘任务一条运行中。"""
    db = Database(root)
    person = {'id': 'a', 'inbox': [], 'outbox': [{'id': 'm1', 'status': 'sent', 'intent': 'first_contact', 'claimed_at': 1000.0}], 'conversation': {'chat_id': 'c1', 'receiver': 'A', 'job_title': 'J'}}
    db.put('case', CB, {'id': CB, 'platform': 'boss', 'job': {'url': 'https://www.zhipin.com/job_detail/x.html', 'label': 'J', 'snapshot': {}}, 'candidates': {'a': person}, 'updated_at': 1.0})
    db.put('platform_quota', 'boss', {'id': 'boss', 'v': 1})
    hist = lambda actor, reason: [{'at': 1.0, 'status': 'paused', 'actor': actor, 'reason': reason}]
    db.put('account_task', 'run', {'id': 'run', 'environment_id': 'boss:default', 'status': 'running', 'case_ids': [CB], 'history': [{'at': 1.0, 'status': 'running', 'actor': 'admin', 'reason': 'start'}]})
    db.put('account_task', 'sys', {'id': 'sys', 'environment_id': 'boss:default', 'status': 'paused', 'case_ids': [], 'history': hist('system', 'page_problem')})
    db.put('account_task', 'adm', {'id': 'adm', 'environment_id': 'boss:default', 'status': 'paused', 'case_ids': [], 'history': hist('admin', 'manual')})
    db.put('account_task', 'lp', {'id': 'lp', 'environment_id': 'liepin:default', 'status': 'running', 'case_ids': [], 'history': []})
    profile = root / 'profiles' / 'boss'; profile.mkdir(parents=True); (profile / 'marker').write_text('old')


def _rerun(m):
    """工作台启动时把运行中的任务标成 service_restart 暂停；用例要的是交接时正在运行。"""
    m.account_execution.set_task('run', [CB], 'running', actor='admin', reason='start'); m.account_execution.set_task('lp', [], 'running', actor='admin', reason='start')


@pytest.fixture
def wb(tmp_path, monkeypatch, liepin_adapter):
    monkeypatch.setenv('CLOAKUP_AUTO_RESUME', '0')
    monkeypatch.setattr(ah, 'HANDOVER_POLL_SECONDS', 0.01)
    _seed(tmp_path)
    logs = []
    real = __import__('cloakup.logbook', fromlist=['log']).log
    def log(*a, **k):
        if k.get('type') == 'account_handover': logs.append(k)
        return real(*a, **k)
    monkeypatch.setattr('cloakup.logbook.log', log)
    m = web.Workbench(tmp_path); m.attention_monitor_future.cancel()
    _rerun(m)
    m.sessions['boss'] = Session(); m.logs = logs
    yield m
    m.close()


def _handover(m, body=None):
    async def go():
        rec = await m.start_account_handover('boss:default', body or {'confirm': True})
        assert rec['state'] == 'preparing'
        await m.account_handover_flows['boss']
        return rec['id']
    return m.db.get('account_handover', m.call(go(), timeout=30))


def _member(m, tid): return next(x for x in m.account_execution.members() if x['id'] == tid)


def _profile(m): return m.root / 'profiles' / 'boss'


def test_handover_pauses_tasks_closes_browser_archives_and_waits_for_login_12_12(wb):
    session = wb.sessions['boss']; adm_before = _member(wb, 'adm')
    rec = _handover(wb)
    assert rec['state'] == 'waiting_login' and ah.current(wb.db, 'boss')['id'] == rec['id']
    for tid in ('run', 'sys'):
        last = _member(wb, tid)['history'][-1]
        assert _member(wb, tid)['status'] == 'paused' and (last['actor'], last['reason']) == ('admin', 'account_handover')
    assert _member(wb, 'adm') == adm_before and _member(wb, 'lp')['status'] == 'running'   # 管理员已暂停的不动；猎聘不动
    assert sorted(t['id'] for t in rec['paused_tasks']) == ['run', 'sys']
    assert session.closed and 'boss' not in wb.sessions
    archived = wb.root / 'profiles' / os.path.basename(rec['archived_dir'])
    assert not _profile(wb).exists() and archived.name.startswith('boss.handed-over-') and (archived / 'marker').read_text() == 'old'
    snap = json.loads((wb.root / 'account_handover' / rec['id'] / 'snapshot.json').read_text())
    assert rec['snapshot_path'] and snap['cases'][CB]['candidates']['a']['outbox'][0].get('handed_over') is None
    case = wb.db.get('case', CB)
    assert case['candidates']['a']['outbox'][0]['handed_over'] is True and case['needs_rebind'] and case['account_handover']['id'] == rec['id']
    assert not wb.db.revision('platform_quota', 'boss')
    steps = [l['step'] for l in wb.logs]
    assert steps == ['requested', 'paused', 'executor_idle', 'browser_closed', 'renamed', 'archived', 'marked', 'apply_timing', 'waiting_login']
    assert all(l['platform'] == 'boss' for l in wb.logs) and all(l.get('handover_id') == rec['id'] for l in wb.logs if l['step'] != 'marked')
    assert wb.call(wb.snapshot(fresh=True))['account_handovers']['boss:default']['state'] == 'waiting_login'


def test_handover_releases_an_idle_executor_and_times_out_on_a_busy_run_12_12(wb, monkeypatch):
    released = []
    async def setup():
        job = {'id': 'r' * 32, 'mode': 'boss_autopilot', 'account_runner': True, 'status': 'running', 'autopilot_stage': 'standby', 'params': {}, 'events': []}
        async def runner():
            try: await asyncio.sleep(60)
            except asyncio.CancelledError: released.append(job['release_requested']); job['status'] = 'cancelled'
        wb.jobs[job['id']] = job; wb.tasks[job['id']] = asyncio.create_task(runner())
    wb.call(setup())
    rec = _handover(wb)
    assert released == [True] and rec['state'] == 'waiting_login' and 'executor_release' in [l['step'] for l in wb.logs]


def test_handover_times_out_on_a_busy_run_and_changes_nothing_12_12(wb, monkeypatch):
    # 浏览器被不是执行器的运行（登录运行在等回复）占着：等到上限就 aborted，什么都不改（任务保持暂停）。
    wb.jobs['l' * 32] = {'id': 'l' * 32, 'mode': 'login', 'status': 'waiting', 'params': {'platform': 'boss'}, 'events': []}
    monkeypatch.setattr(ah, 'HANDOVER_EXECUTOR_WAIT', 0.1)
    case_before = wb.db.get('case', CB)
    rec2 = _handover(wb)
    assert rec2['state'] == 'aborted' and rec2['step'] == 'wait_executor' and '任务保持暂停' in rec2['error']
    assert (_profile(wb) / 'marker').read_text() == 'old' and wb.db.get('case', CB) == case_before and _member(wb, 'run')['status'] == 'paused'


def test_rename_failure_aborts_and_changes_nothing_12_12(wb, monkeypatch):
    real = os.replace
    def replace(src, dst):
        if 'profiles' in str(src): raise PermissionError(32, '另一个程序正在使用此文件', str(src))
        return real(src, dst)
    monkeypatch.setattr(os, 'replace', replace)
    case_before = wb.db.get('case', CB)
    rec = _handover(wb)
    assert rec['state'] == 'aborted' and rec['step'] == 'rename' and '另一个程序正在使用此文件' in rec['error'] and not rec['archived_dir']
    assert (_profile(wb) / 'marker').read_text() == 'old' and wb.db.get('case', CB) == case_before and wb.db.revision('platform_quota', 'boss')
    assert _member(wb, 'run')['status'] == 'paused' and not (wb.root / 'account_handover' / rec['id']).exists()
    assert ah.refusals(wb, 'boss') == []   # aborted 不再挡下一次交接


def test_restart_after_rename_finishes_the_database_step_12_12(tmp_path, monkeypatch, liepin_adapter):
    monkeypatch.setenv('CLOAKUP_AUTO_RESUME', '0'); monkeypatch.setattr(ah, 'HANDOVER_POLL_SECONDS', 0.01)
    _seed(tmp_path)
    real_apply = ah.apply
    def boom(*a, **k): raise RuntimeError('写库中途断了')
    monkeypatch.setattr(ah, 'apply', boom)
    m = web.Workbench(tmp_path); m.attention_monitor_future.cancel(); _rerun(m)
    try:
        rec = _handover(m)
        assert rec['state'] == 'archived' and '服务重启后会按快照接着完成' in rec['error'] and not _profile(m).exists()
        assert not m.db.get('case', CB).get('account_handover') and m.db.revision('platform_quota', 'boss')
    finally: m.close()
    monkeypatch.setattr(ah, 'apply', real_apply)
    m = web.Workbench(tmp_path)
    try:
        rec = m.db.get('account_handover', rec['id'])
        assert rec['state'] == 'waiting_login' and rec['error'] is None
        case = m.db.get('case', CB)
        assert case['account_handover']['id'] == rec['id'] and case['candidates']['a']['outbox'][0]['handed_over'] and not m.db.revision('platform_quota', 'boss')
    finally: m.close()


def test_restart_while_preparing_renames_back_and_aborts_12_12(tmp_path, monkeypatch, liepin_adapter):
    monkeypatch.setenv('CLOAKUP_AUTO_RESUME', '0')
    _seed(tmp_path); db = Database(tmp_path)
    archived = tmp_path / 'profiles' / 'boss.handed-over-20261212-100000'; os.replace(tmp_path / 'profiles' / 'boss', archived)
    db.put('account_handover', 'h1', {'id': 'h1', 'platform': 'boss', 'state': 'preparing', 'step': 'renamed', 'archived_dir': str(archived), 'requested_at': 1.0})
    db.put('account_handover_current', 'boss', {'id': 'h1'})
    m = web.Workbench(tmp_path)
    try:
        rec = m.db.get('account_handover', 'h1')
        assert rec['state'] == 'aborted' and '已改回原名' in rec['error'] and (tmp_path / 'profiles' / 'boss' / 'marker').read_text() == 'old'
        assert not m.db.get('case', CB).get('account_handover')
    finally: m.close()


def test_rollback_restores_profile_and_records_12_12(wb):
    case_before = wb.db.get('case', CB)
    rec = _handover(wb)
    new = _profile(wb); new.mkdir(); (new / 'marker').write_text('new')
    wb.db.put('platform_quota', 'boss', {'id': 'boss', 'v': 'new'})
    out = wb.call(wb.rollback_account_handover('boss%3Adefault'))
    assert out['state'] == 'rolled_back' and (_profile(wb) / 'marker').read_text() == 'old'
    assert (wb.root / 'profiles' / os.path.basename(out['rejected_dir'])).joinpath('marker').read_text() == 'new' and '.rejected-' in out['rejected_dir']
    case = wb.db.get('case', CB)
    assert not case.get('account_handover') and not case.get('needs_rebind') and case['candidates'] == case_before['candidates']
    assert wb.db.get('platform_quota', 'boss')['v'] == 1 and _member(wb, 'run')['status'] == 'paused'
    assert [l['step'] for l in wb.logs][-4:] == ['rollback_dirs', 'restored', 'restore_timing', 'rolled_back']


def test_rollback_refused_after_new_account_wrote_12_12(wb):
    rec = _handover(wb)
    case = wb.cases.load(CB)
    case['candidates']['a']['outbox'].append({'id': 'm2', 'status': 'sent', 'intent': 'reply', 'claimed_at': time.time()})
    wb.cases.save(case)
    before = wb.db.get('case', CB)
    with pytest.raises(ValueError, match='新账号已有 1 条发件'):
        wb.call(wb.rollback_account_handover('boss:default'))
    assert wb.db.get('account_handover', rec['id'])['state'] == 'waiting_login' and wb.db.get('case', CB) == before
    assert not _profile(wb).exists() and os.path.isdir(rec['archived_dir'])


def test_login_ok_marks_handover_done_12_12(wb, monkeypatch):
    rec = _handover(wb)
    assert not wb.note_platform_login_ok('liepin') and wb.db.get('account_handover', rec['id'])['state'] == 'waiting_login'
    # 登录运行：管理员回复后页面在 BOSS 上、没有登录表单 → done
    class Fake:
        def __init__(self, *a): pass
        async def start(self): pass
        async def navigate(self, url): pass
        async def observe(self, screenshot): return NS(url='https://www.zhipin.com/web/boss/job', elements=[NS(label='职位管理', raw={})], raw={}, title='')
        async def close(self): pass
    monkeypatch.setattr(web, 'WebSession', Fake)
    async def scenario():
        jid = (await wb.create({'mode': 'login'}))['id']
        task = wb.tasks[jid]
        while wb.jobs[jid].get('status') != 'waiting' or not wb.jobs[jid].get('interaction'): await asyncio.sleep(0.01)
        assert wb.db.get('account_handover', rec['id'])['state'] == 'waiting_login'
        await wb.action(jid, {'action': 'answer', 'interaction_id': wb.jobs[jid]['interaction']['id'], 'value': '已登录'})
        await task
    wb.call(scenario(), timeout=30)
    done = wb.db.get('account_handover', rec['id'])
    assert done['state'] == 'done' and done['finished_at'] and wb.logs[-1]['step'] == 'done'
    assert not wb.note_platform_login_ok('boss')


def test_empty_observation_is_not_a_login_12_12():
    assert not ah.logged_in('boss', NS(url='https://www.zhipin.com/web/boss/job', elements=[], raw={}))
    assert ah.logged_in('boss', NS(url='https://www.zhipin.com/web/boss/job', elements=[NS(label='职位管理', raw={})], raw={}))
    assert not ah.logged_in('boss', NS(url='https://www.zhipin.com/web/user/', elements=[NS(label='扫码登录', raw={})], raw={}))


def test_handover_endpoint_requires_confirm_and_token_12_12(wb):
    server = web.make_server(wb, 0); thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    def req(path, body=None, token=True):
        r = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), method='GET' if body is None else 'POST',
                                   headers={'Content-Type': 'application/json', **({'X-Cloakup-Token': wb.token} if token else {})})
        try: return 200, json.loads(urllib.request.urlopen(r).read())
        except urllib.error.HTTPError as exc: return exc.code, json.loads(exc.read())
    try:
        code, preview = req('/api/account-envs/boss:default/handover')
        assert code == 200 and preview['refusals'] == [] and preview['counts']['candidates'] == 1 and preview['counts']['tasks'] == 1
        assert req('/api/account-envs/zhilian:default/handover')[0] == 400
        assert req('/api/account-envs/boss:default/handover', {'confirm': True}, token=False)[0] == 403
        code, body = req('/api/account-envs/boss:default/handover', {'confirm': False})
        assert code == 400 and '旧账号已交给他人' in body['error'] and ah.current(wb.db, 'boss') is None
        assert req('/api/account-envs/boss:default/handover/rollback', {})[0] == 400   # 没有交接可回滚
        code, rec = req('/api/account-envs/boss%3Adefault/handover', {'confirm': True, 'abandon_resumes': False})
        assert code == 200 and rec['state'] == 'preparing' and rec['actor'] == 'admin'
        async def wait(): await wb.account_handover_flows['boss']
        wb.call(wait(), timeout=30)
        assert wb.db.get('account_handover', rec['id'])['state'] == 'waiting_login'
        code, body = req('/api/account-envs/boss:default/handover', {'confirm': True})
        assert code == 400 and '未结束的交接' in body['error']
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=2)


def test_release_browser_seat_still_closes_only_boss_12_12(wb):
    wb.sessions['liepin'] = Session(); wb.account_execution.set_task('run', [CB], 'paused')
    assert wb.call(wb.release_browser_seat())['status'] == 'released' and 'boss' not in wb.sessions and not wb.sessions['liepin'].closed


def test_runs_and_task_starts_are_refused_while_the_handover_is_in_progress_12_12(wb, monkeypatch):
    from cloakup.agent_workspace import StartBlocked
    wb.db.put('task', 'run', {'id': 'run', 'config': {'engine': 'boss_sourcing', 'case_ids': [CB]}})
    wb.db.put('account_handover', 'h1', {'id': 'h1', 'platform': 'boss', 'state': 'archived'}); wb.db.put('account_handover_current', 'boss', {'id': 'h1'})
    for body in ({'mode': 'login'}, {'mode': 'browser_open'}, {'mode': 'boss_errand', 'params': {}}):
        with pytest.raises(StartBlocked, match='账号交接正在进行') as exc: wb.call(wb.create(body))
        assert exc.value.code == 'account_handover_in_progress'
    with pytest.raises(StartBlocked, match='任务没有启动：BOSS账号交接正在进行') as exc: wb.call(wb.start_account_task('run'))
    assert exc.value.code == 'account_handover_in_progress'
    with pytest.raises(StartBlocked, match='账号交接正在进行'): wb.call(wb.account_task_action('run', {'action': 'resume'}))
    assert wb.handover_blocker('liepin') is None   # 另一个平台照常
    wb.db.put('account_handover', 'h1', {'id': 'h1', 'platform': 'boss', 'state': 'waiting_login'})
    assert wb.handover_blocker('boss') is None     # 等新账号登录时登录、打开浏览器照常
    wb.account_handover_rollbacks.add('boss')
    with pytest.raises(StartBlocked, match='正在回滚'): wb.call(wb.create({'mode': 'login'}))


def test_handover_refuses_runs_while_it_applies_off_the_loop_12_12(wb, monkeypatch):
    """写库在工作线程里做；这期间事件循环照常转，但本平台的运行被拒绝。"""
    import threading as th
    from cloakup.agent_workspace import StartBlocked
    entered, go = th.Event(), th.Event(); real = ah.apply
    def slow(*a, **k): entered.set(); go.wait(10); return real(*a, **k)
    monkeypatch.setattr(ah, 'apply', slow)
    async def scenario():
        rec = await wb.start_account_handover('boss:default', {'confirm': True})
        while not entered.is_set(): await asyncio.sleep(0.01)
        assert wb.db.get('account_handover', rec['id'])['state'] == 'archived'
        with pytest.raises(StartBlocked, match='账号交接正在进行'): await wb.create({'mode': 'login'})
        go.set(); await wb.account_handover_flows['boss']
        return rec['id']
    hid = wb.call(scenario(), timeout=30)
    assert wb.db.get('account_handover', hid)['state'] == 'waiting_login'


def test_restart_between_rename_and_record_write_restores_the_dir_12_12(tmp_path, monkeypatch, liepin_adapter):
    monkeypatch.setenv('CLOAKUP_AUTO_RESUME', '0')
    _seed(tmp_path); db = Database(tmp_path)
    planned = tmp_path / 'profiles' / 'boss.handed-over-20261212-100000'; os.replace(tmp_path / 'profiles' / 'boss', planned)
    db.put('account_handover', 'h1', {'id': 'h1', 'platform': 'boss', 'state': 'preparing', 'step': 'renaming', 'archived_dir': None, 'planned_dir': str(planned), 'requested_at': 1.0})
    db.put('account_handover_current', 'boss', {'id': 'h1'})
    m = web.Workbench(tmp_path)
    try:
        rec = m.db.get('account_handover', 'h1')
        assert rec['state'] == 'aborted' and '已改回原名' in rec['error'] and (tmp_path / 'profiles' / 'boss' / 'marker').read_text() == 'old' and not planned.exists()
    finally: m.close()


def test_rollback_second_rename_failure_names_both_dirs_12_12(wb, monkeypatch):
    rec = _handover(wb)
    new = _profile(wb); new.mkdir(); (new / 'marker').write_text('new')
    real = os.replace
    def replace(src, dst):
        if '.handed-over-' in str(src) or '.rejected-' in str(src): raise PermissionError(32, '文件被占用', str(src))
        return real(src, dst)
    monkeypatch.setattr(os, 'replace', replace)
    with pytest.raises(ValueError) as exc: wb.call(wb.rollback_account_handover('boss:default'))
    text = str(exc.value)
    assert '新账号目录放回原名也失败' in text and rec['archived_dir'] in text and '.rejected-' in text
    assert wb.db.get('account_handover', rec['id'])['state'] == 'waiting_login' and 'boss' not in wb.account_handover_rollbacks


def test_faq_answer_submitted_while_apply_runs_is_queued_not_lost_12_12(wb, monkeypatch):
    """12-12 fix round 2：写库在工作线程里时，管理员补答的问答不能和交接的整份写入互相覆盖：先排队，交接写完后再应用，两边都在。"""
    import threading as th
    from cloakup import faq_answers as fa
    from cloakup.attention import AttentionStore
    from cloakup.conversation_semantics import APPROVED_HOST
    cases = wb.cases
    case = cases.create('https://www.zhipin.com/web/chat/job-list'); cases.bind_job(case, {'title': '交付顾问', 'requirements': '支持远程协作。'})
    case['anonymous_job'] = {'role': '交付顾问', 'requirements': ['支持远程协作。']}
    p = cases.add_candidate(case, 'p', 'https://www.zhipin.com/web/chat/index', {'summary': '职业资料', 'display_name': '甲'})
    p['conversation'] = {'chat_id': '12-0', 'receiver': '甲', 'job_title': '交付顾问'}
    cases.receive(case, p['id'], 'q', '结算周期是多久？'); p['pending_question_id'] = 'q'; p['handled_reply_id'] = 'q'
    cases.save(case)
    task = wb.definitions.save({'config': {'name': '寻访任务', 'website': 'https://www.zhipin.com/', 'scenario': '寻访', 'goal': '持续取得简历', 'engine': 'boss_sourcing', 'case_ids': [case['id']]}})
    wb.account_execution.set_task(task['id'], [case['id']], 'paused', actor='admin', reason='manual')
    wb.db.put('disclosure_consent', 'recruiting-conversation', {'enabled': True, 'mode': 'anonymous_conversation', 'host': APPROVED_HOST})
    todo = next(t for t in AttentionStore(wb.db).reconcile([], [cases.load(case['id'])]) if t['kind'] == 'question' and t['candidate_id'] == p['id'])
    entered, go = th.Event(), th.Event(); real = ah.apply
    def parked(*a, **k): entered.set(); go.wait(10); return real(*a, **k)
    monkeypatch.setattr(ah, 'apply', parked)
    body = {'todo_id': todo['id'], 'question': '候选人询问合作结算周期', 'answer': '按月结算，次月上旬到账。', 'reviewed': True}
    async def scenario():
        rec = await wb.start_account_handover('boss:default', {'confirm': True})
        while not entered.is_set(): await asyncio.sleep(0.01)
        record = fa.submit(wb, task['id'], body)   # 与 /api/tasks/<id>/faq-answers 路由相同（在事件循环上）
        assert record['status'] == 'pending'
        go.set(); await wb.account_handover_flows['boss']
        return rec['id'], record['id']
    hid, fid = wb.call(scenario(), timeout=60)
    saved = wb.db.get('case', case['id'])
    assert wb.db.get('account_handover', hid)['state'] == 'waiting_login'
    assert saved['account_handover']['id'] == hid and saved['needs_rebind'] and saved['candidates'][p['id']]['account_handover']['id'] == hid
    assert saved['faq'][0]['answer'] == '按月结算，次月上旬到账。' and wb.db.get('faq_application', fid)['status'] == 'applied'


def test_case_routes_are_refused_while_the_handover_writes_12_12(wb):
    wb.db.put('account_handover', 'h1', {'id': 'h1', 'platform': 'boss', 'state': 'archived'}); wb.db.put('account_handover_current', 'boss', {'id': 'h1'})
    assert '岗位没有改动：BOSS账号交接正在进行' in wb.case_write_blocker(CB)
    server = web.make_server(wb, 0); thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    try:
        r = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/api/cases/{CB}/autonomy', data=json.dumps({'enabled': True}).encode(), method='POST',
                                   headers={'Content-Type': 'application/json', 'X-Cloakup-Token': wb.token})
        with pytest.raises(urllib.error.HTTPError) as exc: urllib.request.urlopen(r)
        assert exc.value.code == 400 and '账号交接正在进行' in json.loads(exc.value.read())['error']
    finally: server.shutdown(); server.server_close(); thread.join(timeout=2)
    wb.db.put('account_handover', 'h1', {'id': 'h1', 'platform': 'boss', 'state': 'waiting_login'})
    assert wb.case_write_blocker(CB) is None and wb.case_write_blocker('c' * 32) is None


def test_queued_writes_are_drained_after_abort_and_failed_rollback_12_12(wb, monkeypatch):
    # Task 4 审阅：交接中止（任一 _abort）和回滚失败之后，交接期间排队的问答与岗位变更同样要应用（drain_pending），不能一直挂着。
    drained = []; real = ah.drain_pending
    monkeypatch.setattr(ah, 'drain_pending', lambda m, p: (drained.append(p), real(m, p)))
    wb.jobs['l' * 32] = {'id': 'l' * 32, 'mode': 'login', 'status': 'waiting', 'params': {'platform': 'boss'}, 'events': []}
    monkeypatch.setattr(ah, 'HANDOVER_EXECUTOR_WAIT', 0.1)
    assert _handover(wb)['state'] == 'aborted' and drained == ['boss']
    del wb.jobs['l' * 32]; monkeypatch.setattr(ah, 'HANDOVER_EXECUTOR_WAIT', 600)
    rec = _handover(wb); assert rec['state'] == 'waiting_login'
    drained.clear(); os.remove(rec['snapshot_path'])
    with pytest.raises(ValueError, match='读不到交接快照'): wb.call(wb.rollback_account_handover('boss:default'))
    assert drained == ['boss'] and 'boss' not in wb.account_handover_rollbacks


def test_boss_rebind_route_swaps_the_job_url_after_the_handover_12_12(wb):
    # Task 7：POST /api/cases/<id>/rebind {encrypt_id}；标题不同报 400；交接写库期间由 case_write_blocker 拦（另有用例）
    _handover(wb)
    wb.db.put('boss_job_list', 'boss', {'id': 'boss', 'jobs': [{'encrypt_id': 'newJobId001', 'title': 'J'}, {'encrypt_id': 'otherJob002', 'title': 'K'}]})
    server = web.make_server(wb, 0); thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    def post(body):
        r = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/api/cases/{CB}/rebind', data=json.dumps(body).encode(), method='POST',
                                   headers={'Content-Type': 'application/json', 'X-Cloakup-Token': wb.token})
        try: return 200, json.loads(urllib.request.urlopen(r).read())
        except urllib.error.HTTPError as exc: return exc.code, json.loads(exc.read())
    try:
        code, body = post({'encrypt_id': 'otherJob002'})
        assert code == 400 and body['error'] == '新账号的职位名称与岗位不同，请新建岗位' and wb.db.get('case', CB)['needs_rebind']
        code, body = post({'encrypt_id': 'newJobId001'})
        assert code == 200 and body['job_url'].endswith('encryptId=newJobId001')
    finally: server.shutdown(); server.server_close(); thread.join(timeout=2)
    case = wb.db.get('case', CB)
    assert case['job']['url'] == body['job_url'] and 'needs_rebind' not in case and case['job']['label'] == 'J' and wb.logs[-1]['step'] == 'rebind'


# ---- 终审修正（12-12 final review）----
def _done_world(tmp_path, attempts):
    """BOSS 交接已完成（done）、岗位已重新绑定；交接后的自动验收发布在第 attempts 次尝试中途被重启打断。"""
    _seed(tmp_path); db = Database(tmp_path)
    db.put('task', 'run', {'id': 'run', 'config': {'name': '寻访', 'website': 'https://www.zhipin.com/', 'scenario': '寻访', 'goal': '持续取得简历', 'engine': 'boss_sourcing', 'case_ids': [CB]}})
    db.put('account_handover', 'h1', {'id': 'h1', 'platform': 'boss', 'state': 'done', 'step': 'login_ok', 'requested_at': 1.0}); db.put('account_handover_current', 'boss', {'id': 'h1'})
    db.put('handover_release', 'run', {'id': 'run', 'handover_id': 'h1', 'attempts': attempts, 'result': 'running', 'stage': 'validate'})


def _until(m, check):
    async def wait():
        for _ in range(300):
            if check(): return True
            await asyncio.sleep(0.01)
        return False
    return m.call(wait())


def test_startup_continues_an_interrupted_handover_release_12_12(tmp_path, monkeypatch, liepin_adapter):
    # 终审 I-1：启动时按平台（而不是交接编号）接着做交接后的自动验收发布。
    monkeypatch.setenv('CLOAKUP_AUTO_RESUME', '0'); _done_world(tmp_path, 1)
    started = []
    async def fake(self, tid): started.append(tid)
    monkeypatch.setattr(web.Workbench, 'handover_release', fake)
    m = web.Workbench(tmp_path)
    try: assert _until(m, lambda: started) and started == ['run']
    finally: m.close()


def test_startup_fails_a_release_interrupted_on_its_last_attempt_12_12(tmp_path, monkeypatch, liepin_adapter):
    from cloakup.attention import AttentionStore
    from cloakup.workbench import AUTO_RELEASE_MAX_ATTEMPTS
    monkeypatch.setenv('CLOAKUP_AUTO_RESUME', '0'); _done_world(tmp_path, AUTO_RELEASE_MAX_ATTEMPTS)
    m = web.Workbench(tmp_path)
    try:
        assert _until(m, lambda: m.db.get('handover_release', 'run').get('result') == 'failed')
        todos = [t for t in AttentionStore(m.db).reconcile([], m.cases.list()) if t['kind'] == 'auto_release_failed' and t['status'] != 'resolved']
        assert len(todos) == 1 and '服务重启中断了自动验收' in todos[0]['detail']
    finally: m.close()


def _boom(*a, **k): raise RuntimeError('恢复记录中途断了')


def test_interrupted_rollback_blocks_runs_and_is_finished_by_the_endpoint_12_12(wb, monkeypatch):
    # 终审 I-4：登录资料目录已换回旧账号、恢复记录没完成：除回滚外一律不启动，登录检查也不把交接记成完成；再点一次回滚接着完成。
    from cloakup.agent_workspace import StartBlocked
    from cloakup.attention import AttentionStore
    rec = _handover(wb); real = ah.restore
    monkeypatch.setattr(ah, 'restore', _boom)
    with pytest.raises(ValueError, match='回滚'): wb.call(wb.rollback_account_handover('boss:default'))
    rec = wb.db.get('account_handover', rec['id'])
    assert (rec['state'], rec['step']) == ('waiting_login', 'rollback_dirs') and rec['error'] and (_profile(wb) / 'marker').read_text() == 'old'
    with pytest.raises(StartBlocked, match='回滚未完成') as exc: wb.call(wb.create({'mode': 'login'}))
    assert exc.value.code == 'account_handover_in_progress' and 'boss' not in wb.account_handover_rollbacks
    assert not wb.note_platform_login_ok('boss') and wb.db.get('account_handover', rec['id'])['state'] == 'waiting_login'
    stuck = [t for t in AttentionStore(wb.db).reconcile([], wb.cases.list()) if t['kind'] == 'account_handover_stuck' and t['status'] != 'resolved']
    assert len(stuck) == 1 and not stuck[0]['manual_close']
    monkeypatch.setattr(ah, 'restore', real)
    out = wb.call(wb.rollback_account_handover('boss:default'))
    assert out['state'] == 'rolled_back' and not wb.db.get('case', CB).get('account_handover') and wb.handover_blocker('boss') is None


def test_restart_finishes_an_interrupted_rollback_12_12(tmp_path, monkeypatch, liepin_adapter):
    monkeypatch.setenv('CLOAKUP_AUTO_RESUME', '0'); monkeypatch.setattr(ah, 'HANDOVER_POLL_SECONDS', 0.01)
    _seed(tmp_path)
    m = web.Workbench(tmp_path); m.attention_monitor_future.cancel(); _rerun(m); m.sessions['boss'] = Session()
    try:
        rec = _handover(m); real = ah.restore
        monkeypatch.setattr(ah, 'restore', _boom)
        with pytest.raises(ValueError): m.call(m.rollback_account_handover('boss:default'))
    finally: m.close()
    monkeypatch.setattr(ah, 'restore', real)
    m = web.Workbench(tmp_path)
    try:
        rec = m.db.get('account_handover', rec['id'])
        assert rec['state'] == 'rolled_back' and not m.db.get('case', CB).get('account_handover') and m.db.revision('platform_quota', 'boss')
        assert m.handover_blocker('boss') is None
    finally: m.close()


def test_restart_keeps_the_block_when_the_rollback_cannot_finish_12_12(tmp_path, monkeypatch, liepin_adapter):
    from cloakup.attention import AttentionStore
    monkeypatch.setenv('CLOAKUP_AUTO_RESUME', '0'); monkeypatch.setattr(ah, 'HANDOVER_POLL_SECONDS', 0.01)
    _seed(tmp_path)
    m = web.Workbench(tmp_path); m.attention_monitor_future.cancel(); _rerun(m); m.sessions['boss'] = Session()
    monkeypatch.setattr(ah, 'restore', _boom)
    try:
        rec = _handover(m)
        with pytest.raises(ValueError): m.call(m.rollback_account_handover('boss:default'))
    finally: m.close()
    m = web.Workbench(tmp_path)
    try:
        rec = m.db.get('account_handover', rec['id'])
        assert rec['step'] == 'rollback_dirs' and rec['error'] and '回滚未完成' in m.handover_blocker('boss')
        assert [t['kind'] for t in AttentionStore(m.db).reconcile([], m.cases.list()) if t['kind'] == 'account_handover_stuck' and t['status'] != 'resolved'] == ['account_handover_stuck']
    finally: m.close()


def test_rollback_names_the_changes_it_would_lose_12_12(wb):
    # 终审 M-3：交接写完之后应用到本平台岗位的问答、岗位变更，回滚会按交接时的快照丢掉：先说清条数，管理员确认后才回滚。
    rec = _handover(wb); now = time.time()
    wb.db.put('faq_application', 'f1', {'id': 'f1', 'task_id': 'run', 'case_id': CB, 'status': 'applied', 'applied_at': now, 'at': now})
    wb.db.put('job_change', 'j1', {'id': 'j1', 'task_id': 'run', 'case_id': CB, 'action': 'weights', 'status': 'applied', 'applied_at': now, 'at': now})
    wb.db.put('job_change', 'j0', {'id': 'j0', 'task_id': 'run', 'case_id': CB, 'action': 'weights', 'status': 'applied', 'applied_at': rec['requested_at'] - 10, 'at': 1.0})   # 交接前的不算
    with pytest.raises(ValueError, match='2 条问答或岗位变更') as exc: wb.call(wb.rollback_account_handover('boss:default'))
    assert '会丢失' in str(exc.value) and wb.db.get('account_handover', rec['id'])['state'] == 'waiting_login' and not _profile(wb).exists()
    out = wb.call(wb.rollback_account_handover('boss:default', {'accept_lost_changes': True}))
    assert out['state'] == 'rolled_back' and out['lost_changes'] == 2
    assert next(l for l in wb.logs if l['step'] == 'rolled_back')['lost_changes'] == 2


def test_single_runs_for_a_job_awaiting_rebind_are_refused_12_12(wb):
    # 终审 M-5：岗位还没在新账号里重新绑定时，管理员对它的单次运行（读推荐、只读同步等）直接拒绝。
    case = wb.db.get('case', CB); case['needs_rebind'] = True; case['job']['snapshot'] = {'title': 'J'}; wb.cases.save(case)
    for body in ({'mode': 'boss_recommend', 'params': {'case_id': CB}}, {'mode': 'boss_autopilot', 'params': {'case_ids': [CB], 'read_only': True}}):
        with pytest.raises(ValueError, match='账号已交接，请先在新账号里重新绑定职位'): wb.call(wb.create(body))
