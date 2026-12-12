"""Workbench orchestration tests: no model calls or real browser required."""
import asyncio
import json
import logging
import threading
import time
import urllib.error
import uuid
import urllib.request
from pathlib import Path

import pytest

from cloakup import workbench as web
from cloakup.agent import AgentResult
from cloakup.recipe import Recipe


@pytest.fixture
def manager(tmp_path, monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'test-only')
    m = web.Workbench(tmp_path)
    yield m
    m.close()


def sample_recipe():
    return Recipe.from_dict({
        'id': 'books_test', 'name': 'Books', 'goal': 'Read {{category}}',
        'inputs': {'type': 'object', 'properties': {'category': {'type': 'string'}}, 'required': ['category']},
        'outputs': web.BOOK_SCHEMA,
        'steps': [{'id': 'read', 'action': 'extract', 'intent': 'Read books', 'schema': web.BOOK_SCHEMA, 'merge': True}],
    })


def test_explore_compile_preview_save_restart(manager, monkeypatch):
    closed = []
    class Session:
        def __init__(self, m, job): self.job = job
        async def start(self): pass
        async def close(self): closed.append(self.job['id'])
    class Agent:
        def __init__(self, m, job, **kw): self.m, self.job = m, job
        async def run(self, task, url, params, schema):
            (self.m.directory(self.job) / 'trace').mkdir()
            return AgentResult(True, 'Collected', {'books': [{'title': 'Book', 'price': '£1', 'in_stock': 2}]})
    async def compile_trace(*a, **kw):
        r = sample_recipe()
        r.id = kw['recipe_id']
        return r
    monkeypatch.setattr(web, 'WebSession', Session)
    monkeypatch.setattr(web, 'TracedAgent', Agent)
    monkeypatch.setattr(web, 'compile_trace', compile_trace)
    async def scenario():
        created = await manager.create({'params': {'category': 'Poetry', 'max_items': 1}})
        jid = created['id']
        await manager.tasks[jid]
        job = manager.jobs[jid]
        assert job['status'] == 'succeeded' and closed == [jid]
        await manager.action(jid, {'action': 'compile'})
        await manager.tasks[jid]
        assert job['draft'] and not list((manager.root / 'recipes').glob('*'))
        await manager.action(jid, {'action': 'save', 'name': '我的图书'})
        await manager.action(jid, {'action': 'save', 'name': '重复保存'})
        r = manager.recipe(job['saved_recipe'])
        assert r.name == '我的图书'
        assert r.validate_params({'category': 'Travel'}) == {'category': 'Travel'}
        snapshot = await manager.snapshot()
        snapshot['runs'][0]['status'] = 'mutated'
        assert job['status'] == 'succeeded'
        return jid
    jid = manager.call(scenario())
    restored = web.Workbench(manager.root)
    try:
        assert restored.jobs[jid]['result']['result']['books'][0]['title'] == 'Book'
        assert len(restored.recipes()) == 1
    finally: restored.close()


def test_pause_resume_and_stale_human_answer(manager):
    async def scenario():
        jid = 'a' * 32
        job = {'id': jid, 'status': 'running', 'pause_requested': False, 'events': []}
        manager.jobs[jid] = job
        manager.gates[jid] = asyncio.Event()
        manager.gates[jid].set()
        await manager.action(jid, {'action': 'pause'})
        checkpoint = asyncio.create_task(manager.checkpoint(job))
        await asyncio.sleep(0)
        assert job['status'] == 'paused' and not checkpoint.done()
        await manager.action(jid, {'action': 'resume'})
        await checkpoint
        answer = asyncio.create_task(manager.question(job, 'confirm', 'Continue?'))
        await asyncio.sleep(0)
        qid = job['interaction']['id']
        with pytest.raises(ValueError):
            await manager.action(jid, {'action': 'answer', 'interaction_id': 'old', 'value': True})
        with pytest.raises(ValueError):
            await manager.action(jid, {'action': 'answer', 'interaction_id': qid, 'value': 'yes'})
        await manager.action(jid, {'action': 'answer', 'interaction_id': qid, 'value': False})
        assert await answer is False
        assert job['interaction'] is None and job['status'] == 'running'
        job['status'] = 'cancelled'
    manager.call(scenario())


def test_cancellation_releases_browser_and_worker(manager, monkeypatch):
    closed = []
    class Session:
        def __init__(self, *a): pass
        async def start(self): await asyncio.Event().wait()
        async def close(self): closed.append(True)
    monkeypatch.setattr(web, 'WebSession', Session)
    async def scenario():
        jid = (await manager.create({'params': {'category': 'Travel', 'max_items': 1}}))['id']
        await asyncio.sleep(0)
        with pytest.raises(ValueError, match='已有任务'):
            await manager.create({'params': {'category': 'Travel', 'max_items': 1}})
        task = manager.tasks[jid]
        await manager.action(jid, {'action': 'cancel'})
        await task
        assert closed and manager.jobs[jid]['status'] == 'cancelled'
        assert manager.busy() is None
    manager.call(scenario())


def test_invalid_inputs_and_path_rejected(manager):
    async def scenario():
        for params in ({'category': 'Poetry', 'max_items': True}, {'category': 'Poetry', 'max_items': 0}, {'category': 'Other', 'max_items': 1}):
            with pytest.raises(ValueError): await manager.create({'params': params})
    manager.call(scenario())
    for filename in ('../example.yaml', '/tmp/x.yaml', None):
        with pytest.raises(ValueError): manager.recipe(filename)


def test_restart_marks_active_runs_interrupted(tmp_path):
    p = tmp_path / 'runs/workbench' / ('b' * 32) / 'state.json'
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({'id': 'b'*32, 'status': 'waiting', 'interaction': {'prompt': 'test'}}))
    m = web.Workbench(tmp_path)
    try:
        assert m.jobs['b'*32]['status'] == 'interrupted'
        assert m.jobs['b'*32]['interaction'] is None
    finally: m.close()


def test_http_localhost_boundary_and_csv(manager):
    server = web.make_server(manager, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    def request(path, data=None, headers=None):
        req = urllib.request.Request(base+path, data=json.dumps(data).encode() if data is not None else None, headers=headers or {})
        return urllib.request.urlopen(req)
    try:
        assert request('/').status == 200
        assert request('/app.js').headers['Content-Type'].startswith('text/javascript')
        snapshot = json.load(request('/api/state'))
        for headers in ({'Host': 'attacker.example'}, {'Origin': 'https://attacker.example'}):
            with pytest.raises(urllib.error.HTTPError) as exc: request('/api/state', headers=headers)
            assert exc.value.code == 403
        with pytest.raises(urllib.error.HTTPError) as exc: request('/api/runs', data={})
        assert exc.value.code == 403
        with pytest.raises(urllib.error.HTTPError) as exc:
            request('/api/runs', data={'params': {}}, headers={'X-Cloakup-Token': snapshot['token']})
        assert exc.value.code == 400
        async def add_result():
            manager.jobs['c'*32] = {'id': 'c'*32, 'created': 0, 'status': 'succeeded', 'result': {'result': {'books': [{'title': '=1+1', 'price': '£1', 'in_stock': 2}]}}}
        manager.call(add_result())
        csv = request('/api/runs/'+('c'*32)+'/csv').read().decode('utf-8-sig')
        assert "'=1+1" in csv and '£1' in csv
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_boss_login_waits_without_model_or_login_capture(manager, monkeypatch):
    from types import SimpleNamespace
    calls = []
    # Separate persistent identity; doesn't inherit the book demo's browser data.
    session = web.WebSession(manager, {'mode': 'login'})
    assert session.cfg.profile_dir.endswith('profiles/boss')
    class Session:
        def __init__(self, *a): pass
        async def start(self): calls.append('start')
        async def navigate(self, url): calls.append(url)
        async def observe(self, screenshot):
            assert screenshot is False
            calls.append('observe-after-reply')
            return SimpleNamespace(url='https://www.zhipin.com/web/boss/job')
        async def close(self): calls.append('close')
    monkeypatch.setattr(web, 'WebSession', Session)
    async def scenario():
        jid = (await manager.create({'mode': 'login'}))['id']
        task = manager.tasks[jid]
        await asyncio.sleep(0)
        job = manager.jobs[jid]
        assert job['status'] == 'waiting'
        assert 'observe-after-reply' not in calls
        assert manager.client is None
        await manager.action(jid, {'action': 'answer', 'interaction_id': job['interaction']['id'], 'value': '已登录'})
        await task
        assert job['status'] == 'succeeded'
        assert calls[-2:] == ['observe-after-reply', 'close']
        assert manager.client is None
    manager.call(scenario())


def test_boss_binding_persists_job_and_plan_without_platform_write(manager, monkeypatch):
    class Session:
        def __init__(self, *a): pass
        async def start(self): pass
        async def close(self): pass
    async def read_job(session, url):
        return {'title':'高端猎聘交付达人', 'requirements':'至少5年经验', 'source_url':url}
    async def plan(llm, snapshot):
        return {'greeting':'你好，请问方便交流吗？', 'keywords':['猎头顾问'], 'requirements':[], 'follow_up_questions':['请介绍交付经验']}
    monkeypatch.setattr(web,'WebSession',Session)
    monkeypatch.setattr(web,'read_job',read_job)
    monkeypatch.setattr(web,'prepare_plan',plan)
    async def scenario():
        jid=(await manager.create({'mode':'boss_bind','params':{'job_url':'https://www.zhipin.com/web/chat/job/edit?encryptId=test'}}))['id']
        await manager.tasks[jid]
        job=manager.jobs[jid]
        assert job['status']=='succeeded'
        case=manager.cases.load(job['case_id'])
        assert case['greeting_draft'] == '你好，请问方便交流吗？'
        assert case['stage']=='plan_review'
        assert case['candidates']=={}
        assert (await manager.snapshot())['cases'][0]['id']==case['id']
    manager.call(scenario())


def test_recommend_read_needs_no_model_and_preserves_new_replies(manager, monkeypatch):
    monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
    monkeypatch.delenv('ANTHROPIC_AUTH_TOKEN', raising=False)
    case=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=test')
    manager.cases.bind_job(case,{'title':'交付顾问','requirements':'五年招聘经验'})
    manager.cases.add_candidate(case,'existing','https://www.zhipin.com/web/chat/recommend',{})
    closed=[]
    class Session:
        def __init__(self,*args):pass
        async def start(self):pass
        async def close(self):closed.append(True)
    async def read(session, snapshot):
        latest=manager.cases.load(snapshot['id'])
        manager.cases.receive(latest,'existing','reply-1','方便交流')
        return [{'geek_id':'g-1','summary':'招聘经历'}]
    monkeypatch.setattr(web,'WebSession',Session)
    monkeypatch.setattr(web,'read_recommendations',read)
    async def scenario():
        jid=(await manager.create({'mode':'boss_recommend','params':{'case_id':case['id']}}))['id']
        await manager.tasks[jid]
        assert manager.jobs[jid]['status']=='succeeded' and closed==[True]
        latest=manager.cases.load(case['id'])
        assert latest['recommend_pool']['cards'][0]['geek_id']=='g-1'
        assert latest['candidates']['existing']['inbox'][0]['text']=='方便交流'
        assert manager.client is None
    manager.call(scenario())


@pytest.mark.parametrize('read_failure',[False,True])
def test_live_boss_browser_survives_login_and_next_task_until_shutdown(manager,monkeypatch,read_failure):
    from types import SimpleNamespace
    instances=[];calls=[]
    class Session:
        def __init__(self,m,job):self.job=job;self.context=None;self.page=None;instances.append(self)
        async def start(self):
            calls.append('start');self.context=object();self.page=SimpleNamespace(is_closed=lambda:False)
        async def navigate(self,url):pass
        async def observe(self,screenshot):return SimpleNamespace(url='https://www.zhipin.com/web/chat/index')
        async def close(self):calls.append('close');self.context=None
    async def read(session,case):
        assert session is instances[0] and session.context is not None
        if read_failure:raise ValueError('只读核对失败')
        return []
    monkeypatch.setattr(web,'WebSession',Session);monkeypatch.setattr(web,'read_recommendations',read)
    case=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=test')
    manager.cases.bind_job(case,{'title':'交付顾问','requirements':'五年招聘经验'})
    async def scenario():
        jid=(await manager.create({'mode':'login'}))['id'];task=manager.tasks[jid]
        await asyncio.sleep(0)
        await manager.action(jid,{'action':'answer','interaction_id':manager.jobs[jid]['interaction']['id'],'value':'已登录'})
        await task
        assert manager.jobs[jid]['browser_kept_open'] and calls==['start']
        next_id=(await manager.create({'mode':'boss_recommend','params':{'case_id':case['id']}}))['id']
        await manager.tasks[next_id]
        assert manager.jobs[next_id]['status']==('failed' if read_failure else 'succeeded')
        assert manager.jobs[next_id]['browser_kept_open'] and calls==['start'] and len(instances)==1
        assert instances[0].job['id']==next_id and manager.client is None
        await manager.shutdown()
        assert calls==['start','close'] and manager.boss_session is None
    manager.call(scenario())


def test_autopilot_runs_without_per_message_questions_and_read_only_cannot_send(manager,monkeypatch):
    calls=[]
    class Session:
        def __init__(self,*a):pass
        async def start(self):pass
        async def close(self):calls.append('close')
    async def run(manager,job,session):
        calls.append(dict(job['params']))
        return {'status':'succeeded','summary':'已同步'}
    async def forbidden(*a):raise AssertionError('no per-message human confirmation')
    monkeypatch.setattr(web,'WebSession',Session)
    monkeypatch.setattr(web,'run_autopilot',run)
    monkeypatch.setattr(manager,'question',forbidden)
    async def scenario():
        c=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j1')
        manager.cases.bind_job(c,{'title':'招聘顾问','requirements':'招聘经历'})
        with pytest.raises(ValueError):
            await manager.create({'mode':'boss_autopilot','params':{'case_id':c['id']}})
        j=(await manager.create({'mode':'boss_autopilot','params':{'case_id':c['id'],'read_only':True,'continuous':True,'new_contacts':True}}))['id']
        await manager.tasks[j]
        assert calls[0]['read_only'] and not calls[0]['continuous'] and not calls[0]['new_contacts']
        manager.cases.set_autonomy(c,True,source='explicit user authorization')
        # 11-28 警告后降强度 Fix round 1：非只读的自动沟通只由账号任务（内部启动）运行。
        j=(await manager.create({'mode':'boss_autopilot','params':{'case_id':c['id'],'continuous':False}},internal=True))['id']
        await manager.tasks[j]
        assert manager.jobs[j]['status']=='succeeded'
    manager.call(scenario())


def test_legacy_browser_restore_record_does_not_break_state(manager):
    async def scenario():
        manager.jobs['d'*32]={'id':'d'*32,'status':'interrupted','events':[]}
        record=(await manager.snapshot())['runs'][0]
        assert record['created']==0 and record['params']=={} and record['mode']=='login'
    manager.call(scenario())


def test_unknown_action_requires_explicit_evidence_and_cannot_override_messages(manager):
    from cloakup.action_gateway import ActionLedger
    ledger=ActionLedger(manager.db)
    def unknown(capability,resource):
        ident=ledger.claim(task_id='task',resource=resource,capability=capability,identity='test',run_id='test-run')
        ledger.transition(ident,'executing');ledger.transition(ident,'unknown')
        return ident
    ident=unknown('web_click','web')
    with pytest.raises(ValueError):manager.call(manager.verify_action(ident,{'state':'verified','evidence':'record 123'}))
    assert ledger.get(ident)['state']=='unknown'
    result=manager.call(manager.verify_action(ident,{'state':'verified','evidence':'record 123 confirmed','confirmed':True}))
    assert result['state']=='verified' and ledger.get(ident)['payload']['verification']=='administrator'
    message=unknown('send_message','candidate')
    with pytest.raises(ValueError):manager.call(manager.verify_action(message,{'state':'verified','evidence':'manual claim','confirmed':True}))
    assert ledger.get(message)['state']=='unknown'


def test_legacy_global_followup_update_is_rejected_without_changing_jobs(manager):
 from cloakup.followup import DEFAULTS
 c=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=one')
 previous_execution=dict(c['execution'])
 previous_policy=manager.followup_policy()
 policy={**DEFAULTS,'nudge_unread_hours':12,'nudge_read_hours':24}
 with pytest.raises(ValueError,match='追聊策略已迁移到各任务'):
  manager.call(manager.configure_followup_policy({'expected_revision':0,'policy':policy}))
 assert manager.cases.load(c['id'])['execution']==previous_execution
 assert manager.followup_policy()==previous_policy
 assert not manager.db.list('planning_request')
 new=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=two')
 assert new['execution']['nudge_unread_hours']==previous_execution['nudge_unread_hours']
 assert new['execution']['nudge_read_hours']==previous_execution['nudge_read_hours']


def test_daily_report_endpoints_require_token_to_generate(manager):
    server = web.make_server(manager, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    def request(path, data=None, headers=None):
        req = urllib.request.Request(base+path, data=json.dumps(data).encode() if data is not None else None, headers=headers or {})
        return urllib.request.urlopen(req)
    try:
        token = json.load(request('/api/state'))['token']
        with pytest.raises(urllib.error.HTTPError) as exc: request('/api/daily-reports/2026-11-20', data={})
        assert exc.value.code == 403
        report = json.load(request('/api/daily-reports/2026-11-20', data={}, headers={'X-Cloakup-Token': token}))
        assert report['day'] == '2026-11-20'
        assert json.load(request('/api/daily-reports'))['reports'][0]['day'] == '2026-11-20'
        markdown = request('/api/daily-reports/2026-11-20.md')
        assert markdown.headers['Content-Type'].startswith('text/markdown') and markdown.read().decode().startswith('# 执行日报')
        with pytest.raises(urllib.error.HTTPError) as exc: request('/api/daily-reports/2026-11-19')
        assert exc.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_snapshot_carries_job_overview_for_sourcing_tasks(manager, monkeypatch):
    # 任务岗位区随状态轮询拿到额度与岗位行；单个任务算不出来时只给该任务带上原因，不拖垮整个状态
    case=manager.cases.create('https://www.zhipin.com/web/chat/job-list');manager.cases.bind_job(case,{'title':'交付顾问','requirements':'支持远程协作。'});manager.cases.save(case)
    task=manager.definitions.save({'config':{'name':'寻访任务','website':'https://www.zhipin.com/','scenario':'寻访','goal':'持续取得简历','engine':'boss_sourcing','case_ids':[case['id']]}})
    async def scenario():return (await manager.snapshot())['job_overview']
    assert 'quota' not in manager.call(scenario())[task['id']]  # 不在账号执行器里的任务不算额度
    manager.account_execution.set_task(task['id'],[case['id']],'paused')
    view=manager.call(scenario())[task['id']]
    assert [j['case_id'] for j in view['jobs']]==[case['id']] and view['quota']['account_cap']==8
    from cloakup import job_changes
    monkeypatch.setattr(job_changes,'overview',lambda *a:(_ for _ in ()).throw(RuntimeError('boom')))
    assert manager.call(scenario())[task['id']]=={'jobs':[],'changes':[],'error':'岗位视图暂时无法读取：boom'}


def test_snapshot_includes_today(manager, monkeypatch):
    # 11-25 Task 2：首页“今天”随状态下发；today.build 出错只给兜底文字，不把整个工作台拖垮
    async def scenario():return await manager.snapshot()
    state=manager.call(scenario())
    assert 'today' in state and state['today']['tasks']==[]
    from cloakup import today
    monkeypatch.setattr(today,'build',lambda *a,**k:(_ for _ in ()).throw(RuntimeError('boom')))
    state=manager.call(scenario())
    assert state['today']=={'error':'今天的数据暂时算不出来'} and 'attention' in state


def test_restart_settles_job_adds_whose_validation_was_interrupted(manager):
    # 11-24 复审：重启时隔离验收被标为中断，排队中的加入请求随之结算为失败（生成待办、可重新加入），不再停在“验收中”
    manager.db.put('agent_test','a'*32,{'id':'a'*32,'task_id':'b'*32,'status':'running','mode':'validate','bundle':{},'fixtures':[]})
    manager.db.put('job_change','c'*32,{'id':'c'*32,'task_id':'b'*32,'action':'add','case_id':'d'*32,'payload':{'weight':1},'status':'testing','test_id':'a'*32,'at':1})
    restarted=web.Workbench(manager.root)
    try:
        record=restarted.db.get('job_change','c'*32)
        assert record['status']=='failed' and '中断' in record['error']
    finally:restarted.close()


def test_boss_job_picker_routes_read_then_bind_through_the_shared_binding(manager, monkeypatch):
    # 11-25 Task 7：没有执行器时，刷新与绑定各起一次 BOSS 操作（boss_errand）；绑定复用 boss_bind 的读 JD → 建档 → 计划草稿。
    from types import SimpleNamespace
    from cloakup import boss_jobs
    eid = 'abcDEF123456~~'
    class Session:
        def __init__(self, *a): self.page = SimpleNamespace(url='about:blank', frames=[]); self.context = None
        async def start(self): pass
        async def navigate(self, url): self.page.url = url
        async def close(self): pass
    async def read_published(session):
        return {'jobs': [{'encrypt_id': eid, 'title': '数据顾问', 'detail': '上海', 'status': 'open', 'status_text': '开放中', 'recommendable': True, 'option_text': '数据顾问 上海'},
                         {'encrypt_id': None, 'title': '交付顾问', 'detail': '北京', 'status': 'open', 'status_text': '开放中', 'recommendable': False, 'option_text': None}],
                'read_at': 1.0, 'truncated': False, 'option_count': 1, 'row_count': 2, 'total_rows': 2}
    async def read_job(session, url):
        assert url == boss_jobs.job_url(eid)
        return {'title': '数据顾问', 'requirements': '负责数据整理', 'company': '', 'location': '上海', 'source_url': url, 'source_type': 'visible_job_form', 'platform_fields': []}
    async def prepare_plan(llm, snapshot):
        return {'greeting': '您好，方便聊聊吗？', 'keywords': [], 'requirements': [], 'follow_up_questions': []}
    async def guard(session): return None
    monkeypatch.setattr(web, 'WebSession', Session);monkeypatch.setattr(boss_jobs, 'read_published', read_published)
    monkeypatch.setattr(boss_jobs, '_guard', guard);monkeypatch.setattr(web, 'read_job', read_job);monkeypatch.setattr(web, 'prepare_plan', prepare_plan)
    from cloakup import browser_errands, page_health
    async def chat_check(session, kind): return {'healthy': True, 'reason': None, 'has_draft': False}
    monkeypatch.setattr(browser_errands, 'window_open', lambda *a, **k: True);monkeypatch.setattr(page_health, 'check', chat_check)
    server = web.make_server(manager, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    def request(path, data=None, token=None):
        req = urllib.request.Request(base+path, data=json.dumps(data).encode() if data is not None else None, headers={'X-Cloakup-Token': token} if token else {})
        return json.load(urllib.request.urlopen(req))
    def wait_idle():
        async def idle():
            while manager.busy(): await asyncio.sleep(0.01)
        manager.call(idle())
    try:
        token = request('/api/state')['token']
        assert request('/api/boss/jobs')['jobs'] == []
        with pytest.raises(urllib.error.HTTPError) as exc: request('/api/boss/jobs/refresh', {})
        assert exc.value.code == 403
        assert request('/api/boss/jobs/refresh', {}, token)['kind'] == 'job_list'
        wait_idle()
        listed = request('/api/boss/jobs')
        assert [j['bindable'] for j in listed['jobs']] == [True, False] and listed['read_at'] == 1.0
        with pytest.raises(urllib.error.HTTPError) as exc: request('/api/boss/jobs/bind', {'encrypt_ids': ['zzzzzz999999']}, token)
        assert exc.value.code == 400
        request('/api/boss/jobs/bind', {'encrypt_ids': [eid]}, token)
        wait_idle()
        job = request('/api/boss/jobs')['jobs'][0]
        assert job['bound_case_id'] and manager.cases.load(job['bound_case_id'])['greeting_draft'] == '您好，方便聊聊吗？'
        assert [r['mode'] for r in manager.jobs.values()] == ['boss_errand', 'boss_errand']
        assert all(r['status'] == 'succeeded' for r in manager.jobs.values())
        # 11-30 Task 3：补读 JD 的入口同样要令牌；BOSS 岗位绑定时已读 JD，补读被拒（400，中文原因）。
        with pytest.raises(urllib.error.HTTPError) as exc: request('/api/boss/jobs/jd', {'case_id': job['bound_case_id']})
        assert exc.value.code == 403
        with pytest.raises(urllib.error.HTTPError) as exc: request('/api/boss/jobs/jd', {'case_id': job['bound_case_id']}, token)
        assert exc.value.code == 400 and 'JD' in json.load(exc.value)['error']
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


async def test_bind_checks_the_job_identity_before_creating_and_resumes_a_stub(manager, monkeypatch):
    # 11-25 审阅：读到的岗位地址没有或换了 encryptId 时不建档（重试不会多出一份）；上次只建了档时接着用那份档案。
    from types import SimpleNamespace
    from cloakup import boss_jobs
    eid = 'abcDEF123456~~';url = boss_jobs.job_url(eid)
    source = {'url': 'https://www.zhipin.com/web/chat/job/edit'}
    async def read_job(session, job_url):
        return {'title': '数据顾问', 'requirements': '负责数据整理', 'company': '', 'location': '上海', 'source_url': source['url'], 'source_type': 'visible_job_form', 'platform_fields': []}
    async def prepare_plan(llm, snapshot): return {'greeting': '您好', 'keywords': [], 'requirements': [], 'follow_up_questions': []}
    monkeypatch.setattr(web, 'read_job', read_job);monkeypatch.setattr(web, 'prepare_plan', prepare_plan)
    job = {'id': 'e'*32, 'events': [], 'status': 'running'}
    with pytest.raises(web.SourcingError, match='岗位标识'):await manager.bind_boss_job(job, SimpleNamespace(), url, encrypt_id=eid)
    assert manager.cases.list() == []
    stub = manager.cases.create(url, '待绑定岗位');source['url'] = url
    outcome = await manager.bind_boss_job(job, SimpleNamespace(), url, case_id=stub['id'], encrypt_id=eid)
    assert outcome['case_id'] == stub['id'] and len(manager.cases.list()) == 1 and manager.cases.load(stub['id'])['search_plan']


async def test_finished_errand_run_starts_a_follow_up_for_late_requests(manager, monkeypatch):
    # 11-25 审阅：代办运行结束时还有运行中新登记的代办，浏览器空闲就再起一次，不被丢下。
    from cloakup import browser_errands
    calls = []
    async def after_run(m, job): calls.append(job['id'])
    async def run_direct(m, job, session): return {'status': 'succeeded', 'summary': 'ok'}
    class Session:
        def __init__(self, *a): self.context = None
        async def start(self): pass
        async def close(self): pass
    monkeypatch.setattr(browser_errands, 'after_run', after_run);monkeypatch.setattr(browser_errands, 'run_direct', run_direct);monkeypatch.setattr(web, 'WebSession', Session)
    jid = (await manager.create({'mode': 'boss_errand', 'params': {}}))['id']
    await manager.tasks[jid]
    assert calls == [jid]


def test_snapshot_reads_lock_tables_once(manager, monkeypatch):
    # 11-25 岗位锁定随 /api/state 轮询下发：每次快照只批量算一次（两处 cases 共用），结果与逐个 locked_task 一致
    cases=[manager.cases.create(f'https://www.zhipin.com/web/chat/job/edit?encryptId=j{i}') for i in range(3)]
    task=manager.definitions.save({'config':{'name':'寻访任务','website':'https://www.zhipin.com/','scenario':'寻访','goal':'持续取得简历','engine':'boss_sourcing','case_ids':[cases[0]['id']]}})
    manager.db.put('agent_release',task['id'],{'id':task['id'],'version_id':'v1'})
    from cloakup import job_config
    locks={c['id']:job_config.locked_task(manager.db,c['id']) for c in cases}
    calls=[]
    real_batch=job_config.locked_tasks
    monkeypatch.setattr(web,'locked_tasks',lambda db,ids:(calls.append(list(ids)),real_batch(db,ids))[1])
    snap=manager.call(manager.snapshot())
    assert len(calls)==1 and {c['id']:c['config_locked_by'] for c in snap['cases']}==locks
    assert locks[cases[0]['id']]=={'id':task['id'],'name':'寻访任务'} and locks[cases[1]['id']] is None


def test_state_lists_jd_review_per_case(manager):
    # 11-26 管理员问“基于 JD 的岗位事实从哪看到”：状态里逐岗位给出 JD 句可用／被拦。
    case=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=jd')
    case['job']['snapshot']={'location':'','requirements':'1、直接向品质负责人汇报。 2、8-12K＋绩效奖金。'};manager.cases.save(case)
    async def scenario():
        view=next(c for c in (await manager.snapshot())['cases'] if c['id']==case['id'])
        assert [(r['id'],r['text'],r['reason']) for r in view['jd_review']]==[('jd:0','直接向品质负责人汇报。',None),(None,'8-12K＋绩效奖金','含薪酬数字')]
    manager.call(scenario())


def test_split_endpoint_previews_without_saving(manager, monkeypatch):
    # 11-27 必须项：客户反馈拆成草案只预览，不写岗位；模型不可用、校验不过给 400 中文原因
    from cloakup import screening
    case=manager.cases.create('https://www.zhipin.com/web/chat/job-list');manager.cases.bind_job(case,{'title':'交付顾问','requirements':'支持远程协作。'})
    case['job_sourcing']={'greeting':'您好','outreach_terms':[],'recommend_filters':[],'must_haves':[{'id':'mh_1','text':'本科及以上','source':'jd','note':'','added_at':1.0}]};manager.cases.save(case)
    other=manager.cases.create('https://www.zhipin.com/web/chat/job-list?x=2')
    task=manager.definitions.save({'config':{'name':'寻访任务','website':'https://www.zhipin.com/','scenario':'寻访','goal':'持续取得简历','engine':'boss_sourcing','case_ids':[case['id']]}})
    seen=[];outcome={'raise':None}
    async def split(m, text, existing, *, llm=None):
        seen.append((text,existing))
        if outcome['raise']:raise outcome['raise']
        return [{'id':'mh_2','text':'有分布式系统研发经历','source':'client_feedback','note':text,'added_at':2.0}]
    monkeypatch.setattr(screening,'split_feedback',split)
    before=manager.cases.load(case['id'])
    server = web.make_server(manager, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    def request(path, data=None, token=None):
        req = urllib.request.Request(base+path, data=json.dumps(data).encode() if data is not None else None, headers={'X-Cloakup-Token': token} if token else {})
        return json.load(urllib.request.urlopen(req))
    path=f"/api/tasks/{task['id']}/must-haves/split"
    try:
        token = request('/api/state')['token']
        with pytest.raises(urllib.error.HTTPError) as exc: request(path, {'case_id': case['id'], 'text': '要做过分布式'})
        assert exc.value.code == 403 and not seen
        result = request(path, {'case_id': case['id'], 'text': '要做过分布式'}, token)
        assert result == {'items': [{'id':'mh_2','text':'有分布式系统研发经历','source':'client_feedback','note':'要做过分布式','added_at':2.0}]}
        assert seen == [('要做过分布式', before['job_sourcing']['must_haves'])]
        assert manager.cases.load(case['id'])['job_sourcing'] == before['job_sourcing'] and not manager.db.list('job_change')
        for error, message in ((screening.ScreeningUnavailable('模型拆分客户反馈暂不可用或输出不合格'), '模型拆分客户反馈暂不可用或输出不合格'), (ValueError('每个岗位最多10条必须项'), '每个岗位最多10条必须项')):
            outcome['raise'] = error
            with pytest.raises(urllib.error.HTTPError) as exc: request(path, {'case_id': case['id'], 'text': '要做过分布式'}, token)
            assert exc.value.code == 400 and json.load(exc.value)['error'] == message
        with pytest.raises(urllib.error.HTTPError) as exc: request(path, {'case_id': other['id'], 'text': '要做过分布式'}, token)
        assert exc.value.code == 400 and json.load(exc.value)['error'] == '岗位不属于当前任务'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_snapshot_cases_carry_week_screening_stats(manager):  # 11-27 Task 9：任务页必须项区块的“近 7 天初筛”统计行
    import time
    case=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=test')
    manager.cases.bind_job(case,{'title':'交付顾问','requirements':'五年招聘经验'})
    person=manager.cases.add_candidate(case,'p1','https://www.zhipin.com/web/chat/index',{'summary':'职业资料'})
    person['profile_reviewed_at']=time.time()-3600
    old=manager.cases.add_candidate(case,'p2','https://www.zhipin.com/web/chat/index',{'summary':'职业资料'})
    old['profile_reviewed_at']=time.time()-8*86400
    manager.cases.save(case)
    view=next(c for c in manager.call(manager.snapshot())['cases'] if c['id']==case['id'])
    assert view['screening_stats']['reviewed']==1 and view['screening_stats']['by_item']=={}


def test_snapshot_does_not_block_the_browser_event_loop(manager, monkeypatch):
    # 11-28：/api/state 有 27 MB，每次在执行器的事件循环上算约 2.2 秒，工作台页面每 2.5 秒拉一次，
    # 事件循环近九成时间被占，浏览器点击（首聊 3 次）和环境快速测试（4 次）因此超时。快照必须在工作线程里算。
    import asyncio, time
    original = manager.cases.list
    def slow_list():
        time.sleep(0.4)
        return original()
    monkeypatch.setattr(manager.cases, 'list', slow_list)
    async def scenario():
        gaps = []; done = asyncio.Event()
        async def ticker():
            last = time.perf_counter()
            while not done.is_set():
                await asyncio.sleep(0.01)
                now = time.perf_counter(); gaps.append(now - last); last = now
        task = asyncio.create_task(ticker())
        first, second = await asyncio.gather(manager.snapshot(), manager.snapshot())
        done.set(); await task
        return max(gaps), first, second
    worst, first, second = manager.call(scenario())
    assert worst < 0.2, f'事件循环被快照占用 {worst:.2f}s'
    # 16:10 积压修复后：并发请求共用同一次计算的结果（只读），不再各算一份。
    assert first['database'] == second['database'] and first is second


# ---- 11-28 第一批 A：执行器看护。11-27 17:08 TargetClosedError 后任务停了 7.8 个工作小时；11-28 三次 TimeoutError 每次都等管理员恢复。 ----
class TargetClosedError(Exception):pass


def _runner(manager, monkeypatch, error=None):
    """一个在运行的账号任务和它的执行器；error 是执行器抛出的异常。返回 (岗位, 启动执行器的协程函数, 重启记录)。"""
    from types import SimpleNamespace
    manager.attention_monitor_future.cancel()  # 测试自己驱动看护，不让后台循环抢先
    class Session:
        def __init__(self,*a):pass
        async def start(self):pass
        async def close(self):pass
    async def run(m,job,session):
        if error:raise error
        return {'status':'succeeded','summary':'已同步'}
    monkeypatch.setattr(web,'WebSession',Session);monkeypatch.setattr(web,'run_autopilot',run)
    monkeypatch.setattr(manager,'definitions',SimpleNamespace(get=lambda tid:{'id':tid,'config':{'plan':'x'}}))
    monkeypatch.setattr(manager,'latest_readiness',lambda:{'executor_current':True})
    c=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j1')
    manager.cases.bind_job(c,{'title':'招聘顾问','requirements':'招聘经历'})
    manager.cases.set_autonomy(c,True,source='explicit user authorization')
    manager.account_execution.set_task('task',[c['id']],'running',actor='admin',reason='start_or_resume')
    starts=[]
    async def start_account_task(tid,*,actor='admin',reason='start_or_resume'):
        starts.append((tid,actor,reason))
        manager.account_execution.set_task(tid,[c['id']],'running',actor=actor,reason=reason)
        return {'id':'none'}
    monkeypatch.setattr(manager,'start_account_task',start_account_task)
    async def crash():
        jid=(await manager.create({'mode':'boss_autopilot','params':{'case_id':c['id'],'continuous':False}},internal=True))['id']
        manager.jobs[jid]['account_runner']=True
        await manager.tasks[jid]
        return manager.jobs[jid]
    return c,crash,starts


def _member(manager):return manager.account_execution.members()[0]
def _fail_again(manager,error='TimeoutError',healthy=False):
    """重启后的执行器又出错：与 execute 的异常分支做同样的两步。"""
    m=_member(manager);manager.account_execution.set_task(m['id'],m['case_ids'],'paused',reason='executor_error:'+error)
    manager.plan_auto_restart(m['id'],error,healthy=healthy)
def _exhausted_todos(manager):
    return [t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['kind']=='auto_restart_exhausted']


@pytest.mark.parametrize('error',[TimeoutError('Timeout 30000ms exceeded'),TargetClosedError('Target page, context or browser has been closed')])
def test_executor_error_is_restarted_by_the_system_after_a_short_wait(manager,monkeypatch,error):
    c,crash,starts=_runner(manager,monkeypatch,error)
    delays=[];monkeypatch.setattr(web,'restart_delay',lambda attempt:delays.append(attempt) or 120)
    async def scenario():
        job=await crash()
        member=_member(manager);state=member['auto_restart']
        assert member['status']=='paused' and member['history'][-1]['reason']=='executor_error:'+type(error).__name__
        assert delays==[0] and 100<state['next_at']-member['history'][-1]['at']<140 and not job.get('restart_blocked')
        assert '自动重启执行器' in job['events'][-1]['message'] and '不重发' in job['events'][-1]['message']
        # 还没到点：不动。
        assert await manager.watch_executor()==[] and starts==[]
        assert await manager.watch_executor(now=state['next_at']+1)==['task']
        assert starts==[('task','system','auto_restart_after_error')]
        member=_member(manager)
        assert member['status']=='running' and member['history'][-1]['actor']=='system' and member['auto_restart']['next_at'] is None
        assert member['auto_restart']['streak']==1 and member['auto_restart']['day_count']==1
        # 自动重启进行期间和重启成功后都没有“任务异常”或“多次重启失败”待办。
        assert not [t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['kind'] in ('execution','auto_restart_exhausted') and t['status']!='resolved']
    manager.call(scenario())


def test_browser_closed_while_idle_restarts_without_a_read_only_pass_12_04(manager,monkeypatch):
    # 12-04 现场：浏览器在时段外断开（Mac 睡眠），开窗时执行器报 browser_closed_idle。没有进行中的操作，重启后不跑只读核对轮（READONLY_RESUME_REASONS 之外的原因），
    # 照常收件回复；仍按执行器出错有上限地重启，不生成“任务异常”待办。
    from cloakup.sourcing import SourcingError
    c,crash,starts=_runner(manager,monkeypatch,SourcingError('执行浏览器在空闲时已关闭',error_level='item',error_code='browser_closed_idle'))
    monkeypatch.setattr(web,'restart_delay',lambda attempt:120)
    async def scenario():
        job=await crash()
        member=_member(manager);state=member['auto_restart']
        assert state['browser_closed'] and not job.get('restart_blocked')
        assert '空闲时' in job['events'][-1]['message'] and '后自动重启执行器' in job['events'][-1]['message'] and '只读核对' not in job['events'][-1]['message']
        assert await manager.watch_executor(now=state['next_at']+1)==['task']
        assert starts==[('task','system','auto_restart_browser_closed')] and 'auto_restart_browser_closed' not in web.READONLY_RESUME_REASONS
        assert _member(manager)['auto_restart'].get('browser_closed') is None
        assert not [t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['kind'] in ('execution','auto_restart_exhausted') and t['status']!='resolved']
    manager.call(scenario())


def test_unreachable_licence_server_is_restarted_like_any_executor_error_12_04(manager,monkeypatch):
    # 12-03 17:36、17:50 与 12-04 11:01、11:07 现场：CloakBrowser 运行中核验授权时连不上授权服务器（退出码 78），浏览器被关掉、重开也被拒；
    # 授权错误一律等管理员，两个任务停了一个半小时，12:47 再试授权已正常。连不上授权服务器是暂时的网络问题：按执行器出错有上限、带退避地自动重启。
    # 授权无效、席位用满（76、77）仍只能管理员处理（上面的 test_login_verification_draft_and_licence_errors_are_never_restarted）。
    class CloakBrowserLicenseError(Exception):pass
    error=CloakBrowserLicenseError("CloakBrowser Pro: couldn't verify your license (license server unreachable or a connection problem).")
    assert not web.error_needs_admin(error) and web.error_needs_admin(CloakBrowserLicenseError('CloakBrowser Pro: license key is invalid, expired, or missing.'))
    c,crash,starts=_runner(manager,monkeypatch,error)
    monkeypatch.setattr(web,'restart_delay',lambda attempt:120)
    async def scenario():
        job=await crash()
        state=_member(manager)['auto_restart']
        assert not job.get('restart_blocked') and state['next_at']
        assert await manager.watch_executor(now=state['next_at']+1)==['task'] and starts==[('task','system','auto_restart_after_error')]
    manager.call(scenario())


def test_watchdog_does_not_restart_a_task_with_an_unacknowledged_risk_notice(manager,monkeypatch):
    # 11-28 二批终审：成员记录上有晚于管理员最后一次恢复的风险提示（例如待机时记下的 idle 提示），看护不重启，取消这次重启。
    c,crash,starts=_runner(manager,monkeypatch,TimeoutError('x'))
    async def scenario():
        await crash()
        member=_member(manager);member['platform_risk']={'text':'操作过于频繁','at':time.time(),'idle':True};manager.account_execution.db.put('account_task',member['id'],member)
        assert await manager.watch_executor(now=member['auto_restart']['next_at']+1)==[] and starts==[]
        assert _member(manager)['auto_restart']['next_at'] is None
    manager.call(scenario())


def test_restart_backs_off_and_stops_after_four_consecutive_failures(manager,monkeypatch):
    c,crash,starts=_runner(manager,monkeypatch,TimeoutError('x'))
    delays=[];monkeypatch.setattr(web,'restart_delay',lambda attempt:delays.append(web.RESTART_BACKOFF_SECONDS[attempt]) or 0)
    async def scenario():
        await crash()
        for n in range(4):
            assert not _exhausted_todos(manager)
            assert await manager.watch_executor()==['task'] and len(starts)==n+1
            _fail_again(manager)
        assert delays==[120,300,900,1800]
        member=_member(manager)
        assert member['status']=='paused' and member['history'][-1]['reason']=='auto_restart_exhausted' and member['history'][-1]['actor']=='system'
        assert member['auto_restart']['next_at'] is None
        assert await manager.watch_executor()==[] and len(starts)==4
        [todo]=_exhausted_todos(manager)
        assert todo['status']=='pending' and todo['title']=='任务多次自动重启仍失败' and 'TimeoutError' in todo['detail'] and '没有重发' in todo['detail']
        with pytest.raises(ValueError):manager.attention.update(todo['id'],{'status':'resolved','note':'x'})
        # 管理员恢复后待办自动关闭；之后再出错，连续次数从头算。
        manager.account_execution.set_task('task',[c['id']],'running',actor='admin',reason='start_or_resume')
        assert _exhausted_todos(manager)[0]['status']=='resolved'
        await crash()
        assert _member(manager)['auto_restart']['streak']==0 and _member(manager)['auto_restart']['next_at'] and delays[-1]==120
        assert _member(manager)['auto_restart']['day_count']==0  # 修正轮 1-3：管理员恢复后当天次数也清零
    manager.call(scenario())


def test_restart_stops_after_six_restarts_in_one_day_and_counts_again_next_day(manager,monkeypatch):
    c,crash,starts=_runner(manager,monkeypatch,TimeoutError('x'))
    monkeypatch.setattr(web,'restart_delay',lambda attempt:0)
    async def scenario():
        await crash()
        for _ in range(6):
            assert await manager.watch_executor()==['task']
            _fail_again(manager,healthy=True)  # 每次都正常运行过 30 分钟：连续次数清零，但当天总数照算
        member=_member(manager)
        assert len(starts)==6 and member['history'][-1]['reason']=='auto_restart_exhausted' and member['auto_restart']['day_count']==6
        assert '今天' in _exhausted_todos(manager)[0]['detail']
        # 修正轮 1-3：管理员手动恢复后两个计数都清零，系统可以再次自动重启；清零只发生一次。
        manager.account_execution.set_task('task',[c['id']],'running',actor='admin',reason='start_or_resume')
        await crash()
        assert _member(manager)['auto_restart']['day_count']==0 and _member(manager)['auto_restart']['next_at']
        assert await manager.watch_executor()==['task'] and len(starts)==7
        _fail_again(manager)
        assert _member(manager)['auto_restart']['day_count']==1 and _member(manager)['auto_restart']['streak']==1
        # 第二天重新计数。
        import time
        manager.account_execution.set_task('task',[c['id']],'paused',reason='executor_error:TimeoutError')
        manager.plan_auto_restart('task','TimeoutError',healthy=True,now=time.time()+86400)
        assert _member(manager)['auto_restart']['day_count']==0 and _member(manager)['auto_restart']['next_at']
    manager.call(scenario())


def test_thirty_minutes_of_normal_running_resets_the_consecutive_count(manager,monkeypatch):
    c,crash,starts=_runner(manager,monkeypatch,TimeoutError('x'))
    delays=[];monkeypatch.setattr(web,'restart_delay',lambda attempt:delays.append(attempt) or 0)
    async def scenario():
        member=manager.account_execution.set_task('task',[c['id']],'running',actor='system',reason='auto_restart_after_error')
        member['auto_restart']={'day':web.day_key(),'day_count':3,'streak':3,'last_at':member['updated_at']};member['history'][-1]['at']-=1700
        manager.db.put('account_task','task',member)
        await crash()  # 只跑了 28 分钟：仍算连续
        assert _member(manager)['auto_restart']['streak']==3 and delays==[3]
        member=manager.account_execution.set_task('task',[c['id']],'running',actor='system',reason='auto_restart_after_error')
        member['history'][-1]['at']-=1900;manager.db.put('account_task','task',member)
        await crash()  # 正常跑了 31 分钟后才出错
        assert _member(manager)['auto_restart']['streak']==0 and delays==[3,0] and _member(manager)['auto_restart']['day_count']==3
    manager.call(scenario())


@pytest.mark.parametrize('action',['pause','stop'])
def test_admin_pause_or_stop_cancels_the_pending_restart(manager,monkeypatch,action):
    c,crash,starts=_runner(manager,monkeypatch,TimeoutError('x'))
    monkeypatch.setattr(web,'restart_delay',lambda attempt:0)
    async def scenario():
        await crash()
        assert _member(manager)['auto_restart']['next_at']
        await manager.account_task_action('task',{'action':action})
        assert await manager.watch_executor()==[] and starts==[]
        member=_member(manager)
        assert member['status']==('paused' if action=='pause' else 'stopped') and member['history'][-1]['actor']=='admin' and member['auto_restart']['next_at'] is None
        assert await manager.watch_executor()==[] and starts==[]
    manager.call(scenario())


def _blocked_errors():
    from cloakup.sourcing import SourcingError
    from cloakup.boss_chat import SendAborted,ChatSelectionUnavailable
    class CloakBrowserLicenseError(Exception):pass
    return [SourcingError('BOSS 已显示登录表单，请在专用窗口重新登录后继续；未执行联系'),SourcingError('平台出现校验，自动沟通已停止'),
            SendAborted('输入框已有人工草稿，自动沟通未覆盖',reason='existing_draft',typed=False,cleared=False),
            ChatSelectionUnavailable('发现未发送的草稿，已保留原内容，未刷新页面',stage='recover_guard',reason='draft_present'),
            CloakBrowserLicenseError('license rejected'),ValueError('尚未配置模型凭据')]


@pytest.mark.parametrize('error',_blocked_errors(),ids=lambda e:type(e).__name__+':'+str(e)[:6])
def test_login_verification_draft_and_licence_errors_are_never_restarted(manager,monkeypatch,error):
    c,crash,starts=_runner(manager,monkeypatch,error)
    monkeypatch.setattr(web,'restart_delay',lambda attempt:0)
    async def scenario():
        job=await crash()
        member=_member(manager)
        assert member['status']=='paused' and not (member.get('auto_restart') or {}).get('next_at') and job['restart_blocked']
        assert await manager.watch_executor()==[] and starts==[]
        assert [t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['title']=='任务异常待处理' and t['status']=='pending']
        # 11-28 第二批 B：登录、验证、草稿这类页面问题在成员记录上标明同一次暂停，处理好后由系统只读确认并恢复；授权、凭据类不标。
        from cloakup.selection_recovery import page_problem
        expected=web.page_problem_of(error)
        assert page_problem(member)==expected and (member.get('page_pause') or {}).get('run_id')==(job['id'] if expected else None)
    manager.call(scenario())


def test_11_26_page_problem_errors_are_classified_for_the_automatic_check():
    # 11-26 10:37 “BOSS 已显示登录表单”执行器出错：登录、验证、草稿可由系统确认后恢复，授权、凭据、风险提示、浏览器关闭不行
    from cloakup.sourcing import SourcingError
    from cloakup.access import PlatformRiskNotice
    errors=_blocked_errors()
    assert [web.page_problem_of(e) for e in errors]==['login_required','verification_required','draft_present','draft_present',None,None]
    assert web.page_problem_of(PlatformRiskNotice('账号存在异常')) is None
    assert web.page_problem_of(ValueError('操作浏览器已关闭，请恢复任务后重新登录')) is None
    assert web.page_problem_of(SourcingError('操作过于频繁')) is None and web.page_problem_of(TimeoutError('x')) is None


def test_11_26_login_pause_is_checked_by_the_workbench_when_no_executor_runs(manager,monkeypatch):
    # 11-26 10:37 登录失效：执行器出错停下后没有执行器在运行，暂停期间的只读检查由 workbench 看护做；有任务在进行就不做
    from cloakup import autopilot
    from cloakup.sourcing import SourcingError
    c,crash,starts=_runner(manager,monkeypatch,SourcingError('BOSS 已显示登录表单，请在专用窗口重新登录后继续；未执行联系'))
    calls=[]
    async def recheck(m,job,session):calls.append((job['id'],session))
    monkeypatch.setattr(autopilot,'recheck_page_problem_pauses',recheck)
    session=object()
    async def scenario():
        job=await crash()
        manager.boss_session=session;monkeypatch.setattr(manager,'browser_alive',lambda s:s is session)
        await manager.watch_page_problems()
        assert calls==[(job['id'],session)]
        monkeypatch.setattr(web,'auto_restart_enabled',lambda:False)
        await manager.watch_page_problems()
        monkeypatch.setattr(web,'auto_restart_enabled',lambda:True)
        manager.boss_session=None
        await manager.watch_page_problems()
        manager.boss_session=session
        job['status']='running'  # 有任务在进行：交给它在安全点做
        await manager.watch_page_problems()
        job['status']='failed'
        manager.account_execution.set_task('task',[c['id']],'paused',actor='admin',reason='manual')
        await manager.watch_page_problems()
        assert len(calls)==1
        manager.boss_session=None
    manager.call(scenario())


def test_restart_blocked_reasons():
    assert not web.restart_blocked('executor_error:TimeoutError')
    for reason in ('platform_risk_notice','manual','service_restart','auto_restart_exhausted','selection_blocked:login_required','auto_resume_failed:release_changed','临时停一下',None,''):
        assert web.restart_blocked(reason)


def test_failed_environment_check_counts_as_a_failed_restart_and_changed_release_stops_at_once(manager,monkeypatch):
    from cloakup.agent_workspace import StartBlocked
    c,crash,starts=_runner(manager,monkeypatch,TimeoutError('x'))
    monkeypatch.setattr(web,'restart_delay',lambda attempt:0)
    checks=[]
    async def test_environment():checks.append(1)
    monkeypatch.setattr(manager,'latest_readiness',lambda:{'executor_current':False});monkeypatch.setattr(manager,'test_environment',test_environment)
    async def scenario():
        await crash()
        assert await manager.watch_executor()==[] and checks==[1] and starts==[]
        member=_member(manager)
        assert member['status']=='paused' and member['auto_restart']['streak']==1 and member['auto_restart']['next_at']
        assert member['auto_restart']['failure']=='environment_check_failed' and member['auto_restart']['error']=='TimeoutError'
        # 版本变了重试没有用：立即停止并交给管理员。
        monkeypatch.setattr(manager,'latest_readiness',lambda:{'executor_current':True})
        async def blocked(tid,**kw):raise StartBlocked('模型、执行代码或策略依据已变化','release_changed')
        monkeypatch.setattr(manager,'start_account_task',blocked)
        assert await manager.watch_executor()==[]
        assert _member(manager)['history'][-1]['reason']=='auto_restart_exhausted' and _member(manager)['auto_restart']['next_at'] is None
        # 修正轮 1-7：待办和记录里“执行器出的错”仍是 TimeoutError，release_changed 是重启被拒绝的原因，分开写。
        state=_member(manager)['auto_restart'];[todo]=_exhausted_todos(manager)
        assert state['error']=='TimeoutError' and state['exhausted']=='release_changed' and state['failure']=='release_changed' and state['streak']==2
        assert '重新建立草案' in todo['detail'] and '执行器出错（TimeoutError）' in todo['detail'] and '执行器出错（release_changed）' not in todo['detail'] and todo['failure_code']=='release_changed'
    manager.call(scenario())


def test_watchdog_stopped_by_release_changed_hands_over_to_the_auto_release_once(manager,monkeypatch):
    # 11-28 第二批 A：看护重启被 release_changed 拒绝时停止重试，并交给代码更新后的自动验收发布；看护自己不再循环重启
    from cloakup.agent_workspace import StartBlocked
    c,crash,starts=_runner(manager,monkeypatch,TimeoutError('x'))
    monkeypatch.setattr(web,'restart_delay',lambda attempt:0)
    requests=[]
    monkeypatch.setattr(manager,'request_auto_release',lambda tid,trigger,**kw:requests.append((tid,trigger)) or True)
    async def blocked(tid,**kw):raise StartBlocked('模型、执行代码或策略依据已变化','release_changed')
    monkeypatch.setattr(manager,'start_account_task',blocked)
    async def scenario():
        await crash()
        assert await manager.watch_executor()==[] and requests==[('task','executor_watch')]
        assert await manager.watch_executor()==[] and requests==[('task','executor_watch')]  # 看护不再重试，也不再重复发起
        assert _member(manager)['auto_restart']['next_at'] is None
    manager.call(scenario())


def test_request_auto_release_needs_a_release_changed_task_and_the_auto_resume_switch(manager,monkeypatch):
    # 11-28 第二批 A：没有生效版本（不是 release_changed）或关闭了自动恢复时不发起
    manager.attention_monitor_future.cancel()
    assert manager.request_auto_release('no-such-task','page_heal') is False
    monkeypatch.setenv('CLOAKUP_AUTO_RESUME','0')
    assert manager.request_auto_release('no-such-task','page_heal') is False


def test_pending_restart_and_counts_survive_a_service_restart(tmp_path,monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY','test-only')
    monkeypatch.setattr(web,'restart_delay',lambda attempt:0)
    first=web.Workbench(tmp_path)
    try:
        first.account_execution.set_task('task',['case'],'paused',reason='executor_error:TimeoutError')
        first.plan_auto_restart('task','TimeoutError');first.plan_auto_restart('task','TimeoutError')
        member=first.account_execution.members()[0];member['auto_restart'].update(streak=2,day_count=2);first.db.put('account_task','task',member)
    finally:first.close()
    second=web.Workbench(tmp_path)
    try:
        second.attention_monitor_future.cancel()
        starts=[]
        async def start_account_task(tid,*,actor,reason):
            starts.append((tid,actor,reason));second.account_execution.set_task(tid,['case'],'running',actor=actor,reason=reason);return {'id':'none'}
        monkeypatch.setattr(second,'start_account_task',start_account_task);monkeypatch.setattr(second,'latest_readiness',lambda:{'executor_current':True})
        assert second.restart_resume==[] and second.call(second.watch_executor())==['task']
        state=second.account_execution.members()[0]['auto_restart']
        assert starts==[('task','system','auto_restart_after_error')] and state['streak']==3 and state['day_count']==3
    finally:second.close()


# ---- 11-28 修正轮 1 ----
def test_watcher_runs_as_its_own_task_and_never_overlaps(manager,monkeypatch):
    # 修正轮 1-1：看护原先在待办循环里直接 await，环境检查慢或卡住时心跳、待办对账、通知一起停。
    manager.attention_monitor_future.cancel()
    gate=asyncio.Event();runs=[]
    async def watch_executor():
        runs.append(1);await gate.wait()
    monkeypatch.setattr(manager,'watch_executor',watch_executor)
    async def scenario():
        first=manager.start_executor_watch()
        await asyncio.sleep(0)
        assert manager.start_executor_watch() is first and runs==[1] and not first.done()  # 上一轮没跑完：不等它，也不再起新的
        gate.set();await first
        second=manager.start_executor_watch();await second
        assert second is not first and runs==[1,1]
    manager.call(scenario())
    import inspect
    assert 'start_executor_watch()' in inspect.getsource(web.Workbench.monitor_attention) and 'await self.watch_executor' not in inspect.getsource(web.Workbench.monitor_attention)


def test_hung_environment_check_times_out_and_counts_as_one_failed_restart(manager,monkeypatch):
    c,crash,starts=_runner(manager,monkeypatch,TimeoutError('x'))
    monkeypatch.setattr(web,'restart_delay',lambda attempt:0);monkeypatch.setattr(web,'RESTART_PREFLIGHT_WAIT_SECONDS',0.05)
    monkeypatch.setattr(manager,'latest_readiness',lambda:{'executor_current':False})
    async def test_environment():manager.preflight_task=asyncio.create_task(asyncio.sleep(3600))
    monkeypatch.setattr(manager,'test_environment',test_environment)
    async def scenario():
        await crash()
        assert await asyncio.wait_for(manager.watch_executor(),5)==[] and starts==[]
        state=_member(manager)['auto_restart']
        assert state['streak']==1 and state['day_count']==1 and state['failure']=='environment_check_timeout' and state['next_at']
        # 环境检查还挂着：只等待，不再计数。
        assert await manager.watch_executor()==[] and _member(manager)['auto_restart']['streak']==1
        manager.preflight_task.cancel()
    manager.call(scenario())


def test_admin_change_during_the_environment_check_consumes_no_count(manager,monkeypatch):
    # 修正轮 1-6：环境检查期间管理员暂停了任务，这次重启没有发生，不应占用次数。
    c,crash,starts=_runner(manager,monkeypatch,TimeoutError('x'))
    monkeypatch.setattr(web,'restart_delay',lambda attempt:0)
    readiness={'executor_current':False};monkeypatch.setattr(manager,'latest_readiness',lambda:readiness)
    async def test_environment():
        readiness['executor_current']=True
        manager.account_execution.set_task('task',[c['id']],'paused',actor='admin',reason='manual')
    monkeypatch.setattr(manager,'test_environment',test_environment)
    async def scenario():
        await crash()
        assert await manager.watch_executor()==[] and starts==[]
        state=_member(manager)['auto_restart']
        assert state['streak']==0 and state['day_count']==0 and _member(manager)['history'][-1]['reason']=='manual'
        assert await manager.watch_executor()==[] and _member(manager)['auto_restart']['next_at'] is None
    manager.call(scenario())


def test_auto_restart_is_off_when_auto_resume_is_disabled(manager,monkeypatch):
    # 修正轮 1-4：CLOAKUP_AUTO_RESUME=0 时看护不重启，与服务重启后的自动恢复同一个开关。
    c,crash,starts=_runner(manager,monkeypatch,TimeoutError('x'))
    monkeypatch.setattr(web,'restart_delay',lambda attempt:0)
    async def scenario():
        await crash()
        assert _member(manager)['auto_restart']['next_at']
        monkeypatch.setenv('CLOAKUP_AUTO_RESUME','0')
        assert await manager.watch_executor()==[] and starts==[]
        manager.account_execution.set_task('task',[c['id']],'running',actor='admin',reason='start_or_resume')
        await crash()
        member=_member(manager)
        assert member['history'][-1]['reason']=='executor_error:TimeoutError' and await manager.watch_executor()==[] and starts==[]
    manager.call(scenario())


def test_successful_restart_keeps_what_the_start_wrote_to_the_member_record(manager,monkeypatch):
    # 修正轮 1-8：启动成功后按最新记录清 next_at，不回写启动前的副本。
    c,crash,starts=_runner(manager,monkeypatch,TimeoutError('x'))
    monkeypatch.setattr(web,'restart_delay',lambda attempt:0)
    async def start_account_task(tid,*,actor,reason):
        member=manager.account_execution.set_task(tid,[c['id']],'running',actor=actor,reason=reason)
        member['auto_restart']['marker']='written_by_start';manager.db.put('account_task',tid,member)
        return {'id':'none'}
    monkeypatch.setattr(manager,'start_account_task',start_account_task)
    async def scenario():
        await crash()
        assert await manager.watch_executor()==['task']
        state=_member(manager)['auto_restart']
        assert state['marker']=='written_by_start' and state['next_at'] is None and state['streak']==1
    manager.call(scenario())


# ---- 11-28 第一批 D。诊断：频繁提示消失后照常继续。平台风险提示暂停后，看护、页面自愈、服务重启后的自动恢复都不能把任务拉起来，只能管理员恢复。 ----
def test_platform_risk_notice_pause_is_only_ever_lifted_by_an_admin(manager,monkeypatch):
    from cloakup.access import PlatformRiskNotice
    from cloakup.selection_recovery import page_blocked
    c,crash,starts=_runner(manager,monkeypatch,PlatformRiskNotice('环境存在异常'))
    monkeypatch.setattr(web,'restart_delay',lambda attempt:0)
    def todos(kind):return [t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['kind']==kind]
    async def scenario():
        job=await crash()
        member=_member(manager)
        assert member['status']=='paused' and member['history'][-1]['actor']=='system' and member['history'][-1]['reason']=='platform_risk_notice'
        assert job['restart_blocked'] and job['platform_risk_notice']['text']=='环境存在异常' and not (member.get('auto_restart') or {}).get('next_at')
        assert not [e for e in job['events'] if e['kind']=='error'] and any('平台出现风险提示' in e['message'] for e in job['events'])
        # 看护（Task 1）不重启：既没有排重启，即使有残留的重启时间也会取消。
        assert await manager.watch_executor()==[] and starts==[]
        member['auto_restart']={'next_at':1,'streak':0,'day':web.day_key(),'day_count':0};manager.db.put('account_task','task',member)
        assert await manager.watch_executor()==[] and starts==[] and _member(manager)['auto_restart']['next_at'] is None
        # 页面自愈只处理“系统因页面打不开而暂停”；服务重启后的自动恢复只处理 service_restart。
        assert not page_blocked(_member(manager))
        manager.restart_resume=['task']
        assert await manager.resume_after_restart(delay=0)==[] and starts==[]
        assert _member(manager)['history'][-1]['reason']=='platform_risk_notice'
        # 待办只随真实状态解除：不能手动关闭，不另出“任务异常待处理”；管理员恢复任务后自动关闭。
        [todo]=todos('platform_risk_notice')
        assert todo['status']=='pending' and '环境存在异常' in todo['detail'] and '今天不再首聊' in todo['detail'] and todo['task_id']=='task'
        assert not [t for t in todos('execution') if t['status']=='pending']
        with pytest.raises(ValueError):manager.attention.update(todo['id'],{'status':'resolved','note':'x'})
        manager.account_execution.set_task('task',[c['id']],'running',actor='admin',reason='start_or_resume')
        assert todos('platform_risk_notice')[0]['status']=='resolved'
    manager.call(scenario())


def test_platform_risk_notice_also_holds_tasks_waiting_for_a_system_resume(manager,monkeypatch):
    # 同一账号的其他任务若正等系统拉起（执行器出错待重启、页面自愈、服务重启后恢复），一并改成风险提示暂停；管理员自己暂停的不动。
    from cloakup.selection_recovery import PAGE_BLOCK_REASON
    manager.attention_monitor_future.cancel()
    for tid,reason,actor in (('a','executor_error:TimeoutError','system'),('b',PAGE_BLOCK_REASON,'system'),('c','service_restart','system'),('d','manual','admin'),('f','selection_blocked:draft_present','system')):
        manager.account_execution.set_task(tid,['case-'+tid],'paused',actor=actor,reason=reason)
    manager.account_execution.set_task('e',['case-e'],'running',actor='admin',reason='start_or_resume')
    job={'id':'r'*32,'events':[],'mode':'boss_autopilot','account_runner':True,'status':'running'};manager.jobs[job['id']]=job
    manager.platform_risk_stop(job,'账号存在异常')
    reasons={m['id']:(m['history'][-1]['actor'],m['history'][-1]['reason']) for m in manager.account_execution.members()}
    # 11-28 第二批 B：等系统只读确认后恢复的页面问题暂停（f）也一并改成风险提示暂停
    assert reasons=={'a':('system','platform_risk_notice'),'b':('system','platform_risk_notice'),'c':('system','platform_risk_notice'),'d':('admin','manual'),'e':('system','platform_risk_notice'),'f':('system','platform_risk_notice')}
    manager.platform_risk_stop(job,'账号存在异常')  # 重复命中不重复暂停
    assert all(len(m['history'])==2 for m in manager.account_execution.members() if m['id']!='d')
    job['status']='failed'


def test_risk_notice_seen_by_the_chat_recovery_guard_in_a_run_is_a_risk_pause_with_todo_and_day_hold(manager,monkeypatch):
    # 11-28 第一批 D 修正轮 1：运行中沟通页恢复核验（RECOVERY_GUARD_JS）看到风险提示，原来按 selection_blocked:verification_required 暂停，
    # 待办让管理员“完成验证”，也没有当天不首聊。现在与 observe 一样走平台风险提示即停。
    from types import SimpleNamespace
    from cloakup import boss_chat as bc
    from cloakup import autopilot as ap
    from cloakup.access import PlatformRiskNotice
    manager.attention_monitor_future.cancel()
    manager.account_execution.set_task('task',['case'],'running',actor='admin',reason='start_or_resume')
    job={'id':'g'*32,'events':[],'mode':'boss_autopilot','account_runner':True,'status':'running','params':{}};manager.jobs[job['id']]=job
    async def read(page,expression):
        assert expression==bc.RECOVERY_GUARD_JS
        return {'editor_count':1,'chat_rows':5,'has_draft':False,'login':False,'challenge':False,'risk_notice':'操作过于频繁'}
    monkeypatch.setattr(bc,'_bound_read',read)
    page=SimpleNamespace(url='https://www.zhipin.com/web/chat/index',is_closed=lambda:False)
    session=SimpleNamespace(manager=manager,job=job,page=page)
    with pytest.raises(PlatformRiskNotice):manager.call(ap._chat_guard(session))
    with pytest.raises(PlatformRiskNotice):manager.call(bc.refresh_chat_list(session))
    member=manager.account_execution.members()[0]
    assert member['status']=='paused' and member['history'][-1]==({**member['history'][-1],'actor':'system','reason':'platform_risk_notice'})
    todos=[t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['status']=='pending']
    assert [t['kind'] for t in todos]==['platform_risk_notice'] and '验证' not in todos[0]['title']
    manager.account_execution.set_task('task',['case'],'running',actor='admin',reason='start_or_resume')
    assert ap.risk_notice_holds_outreach(manager.account_execution.members()[0])
    job['status']='failed'


def test_risk_notice_seen_while_no_task_runs_is_recorded_with_a_todo_and_a_day_hold(manager,monkeypatch):
    # 11-28 终审：所有任务都已由管理员暂停时（待机保留会话、管理员做环境检查），页面出现风险提示既不出待办，也没有当天不首聊。
    # 改为：给账号下每个没停止的任务记下 platform_risk（状态不变），出“平台出现风险提示”待办；管理员恢复后当天不首聊，待办随恢复关闭。
    from cloakup.autopilot import risk_notice_holds_outreach
    from cloakup import daily_report as dr
    manager.attention_monitor_future.cancel()
    logs=[];monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
    manager.account_execution.set_task('a',['case-a'],'paused',actor='admin',reason='manual')
    manager.account_execution.set_task('b',['case-b'],'stopped',actor='admin',reason='manual')
    job={'id':'k'*32,'events':[],'mode':'boss_autopilot','account_runner':True,'status':'running','params':{'new_contacts':False}};manager.jobs[job['id']]=job
    manager.platform_risk_stop(job,'操作过于频繁')
    members={m['id']:m for m in manager.account_execution.members()}
    assert members['a']['status']=='paused' and members['a']['history'][-1]['reason']=='manual' and members['a']['platform_risk']['text']=='操作过于频繁'
    assert 'platform_risk' not in members['b'] and job['platform_risk_notice']['text']=='操作过于频繁'
    assert any(c=='state' and f.get('type')=='platform_risk_notice' and f.get('step')=='recorded' and f.get('task_ids')==['a'] and f.get('actor')=='system' for c,f in logs)
    message=job['events'][-1]['message']
    assert '没有在运行的任务' in message and dr._classify({'kind':'step','message':message})==('platform_risk','manual')
    def todos():return [t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['kind']=='platform_risk_notice']
    [todo]=todos()
    assert todo['status']=='pending' and todo['task_id']=='a' and '操作过于频繁' in todo['detail'] and '今天不再首聊' in todo['detail'] and todo['manual_close'] is False
    manager.account_execution.set_task('a',['case-a'],'running',actor='admin',reason='start_or_resume')
    assert risk_notice_holds_outreach(_member_by(manager,'a'))
    assert todos()[0]['status']=='resolved'
    job['status']='failed'


def _member_by(manager,tid):return next(m for m in manager.account_execution.members() if m['id']==tid)


def test_any_start_refusal_except_the_environment_check_stops_auto_restart_at_once(manager,monkeypatch):
    # 11-28 终审：看护只在 release_* 时立即停止，岗位验收失效（job_not_validated）等启动拒绝会白白耗完 4 次退避；事件里“；当初的执行器错误（X）”读不通。
    from cloakup.agent_workspace import StartBlocked
    c,crash,starts=_runner(manager,monkeypatch,TimeoutError('x'))
    monkeypatch.setattr(web,'restart_delay',lambda attempt:0)
    async def scenario():
        job=await crash()
        async def busy(tid,**kw):raise ValueError('执行环境正被其他操作占用，请待当前操作完成')
        monkeypatch.setattr(manager,'start_account_task',busy)
        assert await manager.watch_executor()==[]
        member=_member(manager)
        assert member['history'][-1]['reason']=='executor_error:TimeoutError' and member['auto_restart']['next_at'] and member['auto_restart']['failure']=='ValueError'
        async def refused(tid,**kw):raise StartBlocked('岗位「招聘顾问」的验收已失效，请重新验收该岗位','job_not_validated')
        monkeypatch.setattr(manager,'start_account_task',refused)
        assert await manager.watch_executor()==[]
        member=_member(manager);state=member['auto_restart']
        assert member['history'][-1]['reason']=='auto_restart_exhausted' and state['next_at'] is None and state['exhausted']=='job_not_validated' and state['error']=='TimeoutError'
        [todo]=_exhausted_todos(manager)
        assert '执行器出错（TimeoutError）' in todo['detail'] and 'job_not_validated' in todo['detail'] and '重新验收' in todo['detail'] and todo['failure_code']=='job_not_validated'
        message=job['events'][-1]['message']
        assert '执行器当初的错误是 TimeoutError' in message and '当初的执行器错误（' not in message and '已停止自动重启' in message
    manager.call(scenario())


def test_idle_risk_record_skips_completed_and_already_risk_paused_members(manager,monkeypatch):
    # 11-28 终审复核：没有任务在运行时记下风险提示，跳过已完成和已因风险提示暂停的任务（前者待办关不掉，后者重复）。
    manager.attention_monitor_future.cancel()
    manager.account_execution.set_task('p',['case-p'],'paused',actor='admin',reason='manual')
    manager.account_execution.set_task('c',['case-c'],'completed',actor='system',reason='resume_target_reached')
    manager.account_execution.set_task('r',['case-r'],'paused',actor='system',reason='platform_risk_notice')
    job={'id':'q'*32,'events':[],'mode':'boss_autopilot','account_runner':True,'status':'running','params':{}};manager.jobs[job['id']]=job
    manager.platform_risk_stop(job,'账号存在异常')
    assert [m['id'] for m in manager.account_execution.members() if (m.get('platform_risk') or {}).get('idle')]==['p']
    job['status']='failed'


def test_concurrent_snapshots_share_one_computation_and_never_queue(manager, monkeypatch):
    # 11-28 16:10 起 /api/state 全部超时：调用方 20 秒超时离开后，排队的快照仍在锁后逐个计算；
    # 页面每 2.5 秒拉一次、每次计算 2.5 秒以上，积压只增不减。并发请求必须共用同一次计算，不排队。
    import asyncio, time
    runs = []
    original = manager._snapshot_now
    def slow():
        runs.append(time.perf_counter()); time.sleep(0.3)
        return original()
    monkeypatch.setattr(manager, '_snapshot_now', slow)
    async def scenario():
        results = await asyncio.gather(*(manager.snapshot() for _ in range(8)))
        return results
    results = manager.call(scenario())
    assert len(runs) == 1 and all(r['database'] == results[0]['database'] for r in results)


def test_timed_out_caller_does_not_leave_a_queued_snapshot(manager, monkeypatch):
    # 同一现场：调用方超时后，它的请求不能留在队列里继续占用计算。
    import concurrent.futures, time
    runs = []
    original = manager._snapshot_now
    def slow():
        runs.append(1); time.sleep(0.5)
        return original()
    monkeypatch.setattr(manager, '_snapshot_now', slow)
    for _ in range(4):
        try: manager.call(manager.snapshot(), timeout=0.05)
        except (TimeoutError, concurrent.futures.TimeoutError): pass
    time.sleep(1.5)
    assert len(runs) <= 2


def test_hard_risk_notice_is_recorded_as_hard_with_an_anti_automation_todo(manager,monkeypatch):
    # 11-28 外挂警告加固 B：另一套环境出现“不要使用外挂插件工具”。硬风控即停，成员记录 level=hard，事件与待办写明是反自动化类警告、
    # 建议先人工登录 BOSS 查看账号状态和平台通知，恢复后当天和次日都不首聊；日志带 level。
    from cloakup import daily_report as dr
    manager.attention_monitor_future.cancel()
    logs=[];monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
    manager.account_execution.set_task('task',['case'],'running',actor='admin',reason='start_or_resume')
    job={'id':'h'*32,'events':[],'mode':'boss_autopilot','account_runner':True,'status':'running','params':{}};manager.jobs[job['id']]=job
    manager.platform_risk_stop(job,'外挂')
    member=_member(manager)
    assert member['platform_risk']['level']=='hard' and job['platform_risk_notice']['level']=='hard'
    assert any(c=='state' and f.get('type')=='platform_risk_notice' and f.get('level')=='hard' and f.get('notice')=='外挂' and f.get('actor')=='system' for c,f in logs)
    message=job['events'][-1]['message']
    assert '反自动化' in message and '明天' in message and dr._classify({'kind':'step','message':message})==('platform_risk','stopped')
    [todo]=[t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['kind']=='platform_risk_notice']
    assert '反自动化' in todo['detail'] and '平台通知' in todo['detail'] and '账号状态' in todo['detail'] and '今天和明天都不首聊' in todo['detail'] and todo['level']=='hard'
    job['status']='failed'


def test_general_risk_notice_keeps_its_level_and_todo_text(manager,monkeypatch):
    manager.attention_monitor_future.cancel()
    manager.account_execution.set_task('task',['case'],'running',actor='admin',reason='start_or_resume')
    job={'id':'q'*32,'events':[],'mode':'boss_autopilot','account_runner':True,'status':'running','params':{}};manager.jobs[job['id']]=job
    manager.platform_risk_stop(job,'操作过于频繁')
    assert _member(manager)['platform_risk']['level']=='general' and '反自动化' not in job['events'][-1]['message']
    [todo]=[t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['kind']=='platform_risk_notice']
    assert '反自动化' not in todo['detail'] and '今天不再首聊' in todo['detail']
    job['status']='failed'


def test_hard_risk_notice_while_no_task_runs_records_hard_level_and_todo(manager,monkeypatch):
    from cloakup import daily_report as dr
    manager.attention_monitor_future.cancel()
    manager.account_execution.set_task('a',['case-a'],'paused',actor='admin',reason='manual')
    job={'id':'w'*32,'events':[],'mode':'boss_autopilot','account_runner':True,'status':'running','params':{}};manager.jobs[job['id']]=job
    manager.platform_risk_stop(job,'封禁')
    assert _member_by(manager,'a')['platform_risk']['level']=='hard'
    message=job['events'][-1]['message']
    assert '反自动化' in message and dr._classify({'kind':'step','message':message})==('platform_risk','manual')
    [todo]=[t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['kind']=='platform_risk_notice']
    assert '反自动化' in todo['detail'] and '今天和明天都不首聊' in todo['detail']
    job['status']='failed'


def test_a_later_hard_warning_upgrades_earlier_general_records(manager,monkeypatch):
    # 11-28 外挂警告加固 Fix round 1：先出一般风控（任务已暂停、管理员还没恢复），后来又出硬风控：已有记录一律升级为 hard，恢复后当天和次日都不首聊。
    from cloakup.autopilot import risk_notice_holds_outreach
    manager.attention_monitor_future.cancel()
    logs=[];monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
    manager.account_execution.set_task('a',['case-a'],'running',actor='admin',reason='start_or_resume')
    manager.account_execution.set_task('b',['case-b'],'paused',actor='admin',reason='manual')
    job={'id':'u'*32,'events':[],'mode':'boss_autopilot','account_runner':True,'status':'running','params':{}};manager.jobs[job['id']]=job
    manager.platform_risk_stop(job,'操作过于频繁')
    assert _member_by(manager,'a')['platform_risk']['level']=='general'
    # 同一次运行再见到硬风控：运行记录和成员记录都升级。
    manager.platform_risk_stop(job,'外挂',source='flash')
    assert job['platform_risk_notice']['level']=='hard' and _member_by(manager,'a')['platform_risk']['level']=='hard'
    # 另一次运行（没有任务在运行，b 记过 idle 一般提示）再见到硬风控：b 的记录也升级。
    b=_member_by(manager,'b');b['platform_risk']={'text':'环境存在异常','at':time.time()-5,'idle':True,'level':'general'};manager.db.put('account_task','b',b)
    other={'id':'v'*32,'events':[],'mode':'boss_autopilot','account_runner':True,'status':'running','params':{}};manager.jobs[other['id']]=other
    manager.platform_risk_stop(other,'封禁')
    assert _member_by(manager,'b')['platform_risk']['level']=='hard'
    assert any(f.get('step')=='upgraded' and f.get('level')=='hard' for c,f in logs)
    manager.account_execution.set_task('a',['case-a'],'running',actor='admin',reason='start_or_resume')
    assert risk_notice_holds_outreach(_member_by(manager,'a'),time.time()+86400)
    job['status']='failed';other['status']='failed'


def test_a_later_general_hit_never_downgrades_an_unacknowledged_hard_record(manager,monkeypatch):
    # 11-28 外挂警告加固 Fix round 2：硬风控记下后（管理员还没确认）再来一般风控，不能把 level 覆盖回 general、缩短停首聊的天数。
    manager.attention_monitor_future.cancel()
    manager.account_execution.set_task('a',['case-a'],'paused',actor='admin',reason='manual')
    manager.platform_risk_stop(None,'外挂',source='flash')
    first=_member_by(manager,'a')['platform_risk']
    assert first['level']=='hard' and first['idle']
    manager.platform_risk_stop(None,'操作过于频繁',source='surface')
    risk=_member_by(manager,'a')['platform_risk']
    assert risk['level']=='hard' and risk['text']=='外挂' and risk['at']==first['at']
    # 等系统拉起的暂停任务被一般风控暂停时，也保留未确认的硬风控记录。
    manager.account_execution.set_task('w',['case-w'],'paused',actor='system',reason='service_restart')
    w=_member_by(manager,'w');w['platform_risk']={'text':'封禁','at':time.time()-10,'level':'hard'};manager.db.put('account_task','w',w)
    job={'id':'x'*32,'events':[],'mode':'boss_autopilot','account_runner':True,'status':'running','params':{}};manager.jobs[job['id']]=job
    manager.platform_risk_stop(job,'环境存在异常')
    w=_member_by(manager,'w')
    assert w['history'][-1]['reason']=='platform_risk_notice' and w['platform_risk']['level']=='hard' and w['platform_risk']['text']=='封禁'
    job['status']='failed'


def test_repeated_idle_hits_on_the_same_day_do_not_reopen_the_todo(manager,monkeypatch):
    # Fix round 2：诊断、登录会话每次读到同一个常驻提示都会调 platform_risk_stop(None)；原来每次重写 platform_risk.at，待办换 key 关了又开、日志刷屏。
    manager.attention_monitor_future.cancel()
    logs=[];monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
    manager.account_execution.set_task('a',['case-a'],'paused',actor='admin',reason='manual')
    def todos():return [t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['kind']=='platform_risk_notice']
    keys=[]
    for _ in range(3):
        manager.platform_risk_stop(None,'操作过于频繁',source='surface')
        keys.append([t['id'] for t in todos()])
    assert keys[0]==keys[1]==keys[2] and len(keys[0])==1 and [t['status'] for t in todos()]==['pending']
    assert len([f for c,f in logs if f.get('type')=='platform_risk_notice' and f.get('step')=='recorded'])==1
    assert _member_by(manager,'a')['platform_risk']['repeat']==2


def test_hard_risk_cooldown_refuses_every_start_for_three_natural_days(manager,monkeypatch):
    # 11-28 警告后降强度：硬风控后 3 个自然日内，系统和管理员的启动／恢复都被拒绝（platform_risk_cooldown），说明何时结束、期间请人工在 BOSS 处理消息；
    # 冷静期满后按原规则（只能管理员恢复）。待办写明冷静期结束时间。
    from cloakup.agent_workspace import StartBlocked
    from cloakup.access import risk_cooldown_until
    manager.attention_monitor_future.cancel()
    logs=[];monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
    manager.account_execution.set_task('task',['case'],'running',actor='admin',reason='start_or_resume')
    job={'id':'c'*32,'events':[],'mode':'boss_autopilot','account_runner':True,'status':'running','params':{}};manager.jobs[job['id']]=job
    manager.platform_risk_stop(job,'外挂')
    end=risk_cooldown_until(_member(manager)['platform_risk'])
    assert manager.risk_cooldown()==end and '冷静期' in job['events'][-1]['message']
    for actor in ('admin','system'):
        with pytest.raises(StartBlocked) as caught:manager.call(manager.start_account_task('task',actor=actor,reason='start_or_resume'))
        if actor=='admin':assert caught.value.code=='platform_risk_cooldown' and '冷静期' in str(caught.value) and '人工' in str(caught.value)
    assert '冷静期' in manager.resume_blocker('task')
    assert any(f.get('type')=='platform_risk_cooldown' and f.get('actor')=='admin' and f.get('until')==end for c,f in logs)
    [todo]=[t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['kind']=='platform_risk_notice']
    from datetime import datetime
    from zoneinfo import ZoneInfo
    first=datetime.fromtimestamp(end,ZoneInfo('Asia/Shanghai'))
    assert '冷静期' in todo['detail'] and f'{first.month}月{first.day}日 0 点' in todo['detail']
    # 提示在 3 天前（D+3 日）：仍在冷静期；4 天前：冷静期已满，不再因冷静期拒绝。
    def moved(days):
        member=_member(manager);member['platform_risk']['at']=time.time()-days*86400;manager.db.put('account_task','task',member)
        manager.db.put('platform_risk_cooldown','boss',{**manager.db.get('platform_risk_cooldown','boss'),'at':time.time()-days*86400})
    moved(3)
    assert manager.risk_cooldown()
    moved(4)
    assert manager.risk_cooldown() is None
    try:manager.call(manager.start_account_task('task',actor='admin',reason='start_or_resume'))
    except Exception as exc:assert getattr(exc,'code',None)!='platform_risk_cooldown'
    job['status']='failed'


def _hard_risk_now(manager,tid='task',cid='case',status='paused'):
    manager.account_execution.set_task(tid,[cid],status,actor='admin',reason='manual')
    member=_member_by(manager,tid);member['platform_risk']={'text':'外挂','at':time.time(),'level':'hard'};manager.db.put('account_task',tid,member)


def _bound_case(manager,autonomy=True):
    c=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j1')
    manager.cases.bind_job(c,{'title':'招聘顾问','requirements':'招聘经历'})
    if autonomy:manager.cases.set_autonomy(c,True,source='explicit user authorization')
    return c


def test_run_entry_refuses_every_boss_mode_during_the_cooldown_except_login_and_browser(manager,monkeypatch):
    # 11-28 警告后降强度 Fix round 1：/api/runs（Workbench.create）绕过了 start_account_task：冷静期内只读同步、读推荐、绑定、代办、会话待机、
    # 未托管的寻访任务都能启动。冷静期内除管理员登录和打开浏览器外，BOSS 上的任何运行都拒绝（platform_risk_cooldown）。
    from cloakup.agent_workspace import StartBlocked
    manager.attention_monitor_future.cancel()
    c=_bound_case(manager)
    task=manager.definitions.save({'config':{'name':'寻访任务','website':'https://www.zhipin.com/','scenario':'寻访','goal':'持续取得简历','engine':'boss_sourcing','case_ids':[c['id']]}})
    _hard_risk_now(manager,tid=task['id'],cid=c['id'])
    bodies=[{'mode':'boss_autopilot','params':{'case_id':c['id'],'read_only':True}},{'mode':'boss_recommend','params':{'case_id':c['id']}},
            {'mode':'boss_bind','params':{'job_url':'https://www.zhipin.com/web/chat/job/edit?encryptId=j2'}},{'mode':'boss_errand','params':{}},
            {'mode':'automation_task','task_id':task['id'],'params':{'explore_only':True}}]
    for body in bodies:
        with pytest.raises(StartBlocked) as caught:manager.call(manager.create(body))
        assert caught.value.code=='platform_risk_cooldown' and '冷静期' in str(caught.value),body['mode']
    with pytest.raises(StartBlocked) as caught:manager.call(manager.account_task_action(task['id'],{'action':'keep_session'}))
    assert caught.value.code=='platform_risk_cooldown' and not manager.jobs


def test_run_entry_refuses_legacy_continuous_autopilot_and_unmanaged_sourcing_tasks(manager,monkeypatch):
    # Fix round 1：旧的“持续自动沟通”运行（boss_autopilot 非只读、未托管的寻访 automation_task；任务页“启动”按钮会重发旧参数）不经过账号任务的
    # 风险确认、每小时首聊上限、批次间隔、定时休息：一律拒绝并指向账号任务。只读同步照常可用。
    from cloakup.agent_workspace import StartBlocked
    manager.attention_monitor_future.cancel()
    c=_bound_case(manager)
    task=manager.definitions.save({'config':{'name':'寻访任务','website':'https://www.zhipin.com/','scenario':'寻访','goal':'持续取得简历','engine':'boss_sourcing','case_ids':[c['id']]}})
    for body in ({'mode':'boss_autopilot','params':{'case_id':c['id']}},{'mode':'boss_autopilot','params':{'case_id':c['id'],'continuous':False,'new_contacts':False}},
                 {'mode':'boss_autopilot','params':{'case_ids':[c['id']],'continuous':True,'new_contacts':False}},{'mode':'automation_task','task_id':task['id'],'params':{}}):
        with pytest.raises(StartBlocked) as caught:manager.call(manager.create(body))
        assert caught.value.code=='account_task_required' and '账号任务' in str(caught.value),body
    assert not manager.jobs


@pytest.mark.real_limits
def test_run_entry_respects_the_window_ceiling_and_the_duty_rest(manager,monkeypatch):
    # Fix round 1：单次 BOSS 运行（只读同步、读推荐、绑定、代办）没有时段设置时不受执行时段上限约束，也不看执行器是否在休息。
    # 上限外（周六）和休息期间都不启动；登录、打开浏览器不受影响（这里只核对它们不被这道闸拒绝）。
    import cloakup.account_execution as ae
    from cloakup import task_policy as tp
    manager.attention_monitor_future.cancel()
    c=_bound_case(manager)
    body={'mode':'boss_recommend','params':{'case_id':c['id']}}
    monkeypatch.setattr(tp,'BOSS_WINDOW_CEILING',{**tp.BOSS_WINDOW_CEILING_DEFAULT,'weekdays':[]})
    with pytest.raises(ValueError,match='执行时段'):manager.call(manager.create(body))
    assert manager.boss_run_blocker('login') is None and manager.boss_run_blocker('browser_open') is None
    # 12-06 管理员：岗位维护的代办运行（读职位列表、绑定、读 JD）任何时候都可以，不受执行时段上限；冷静期、休息照旧拦（休息见下）。
    assert manager.boss_run_blocker('boss_errand') is None and manager.run_blocker('liepin_errand',platform='liepin') is None
    monkeypatch.setattr(tp,'BOSS_WINDOW_CEILING',{'enabled':False})
    manager.db.put(ae.DUTY,ae.BOSS_ENV,{'id':ae.BOSS_ENV,'work_started_at':None,'last_active_at':time.time(),'rest_until':time.time()+600})
    with pytest.raises(ValueError,match='休息'):manager.call(manager.create(body))
    assert not manager.jobs and manager.boss_run_blocker('login') is None and manager.boss_run_blocker('boss_errand')[0]=='resting'


def test_every_hard_notice_refreshes_an_account_level_cooldown_record(manager,monkeypatch):
    # 11-28 警告后降强度 Fix round 1：冷静期原来只看任务成员记录：任务全部停止／完成时没处可记；任务已因风险提示暂停时，D+3 日再来一次硬风控也不会延长。
    # 改为账号级记录（platform_risk_cooldown/boss），任何一次硬风控都刷新并记日志：D+3 日的第二次提示 → 冷静期到 D+7 日 0 点。
    from cloakup.access import risk_cooldown_until,COOLDOWN_KIND
    manager.attention_monitor_future.cancel()
    logs=[];monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
    manager.account_execution.set_task('done',['case-x'],'stopped',actor='admin',reason='manual')
    assert manager.risk_cooldown() is None
    manager.platform_risk_stop(None,'操作过于频繁');assert manager.risk_cooldown() is None  # 一般风控没有冷静期
    manager.platform_risk_stop(None,'外挂')
    now=time.time();assert manager.risk_cooldown()==risk_cooldown_until({'text':'外挂','at':now,'level':'hard'})
    assert any(f.get('type')=='platform_risk_cooldown' and f.get('step')=='started' and f.get('notice')=='外挂' and f.get('until')==manager.risk_cooldown() for c,f in logs)
    # 第一次提示在 3 天前（D+3 日还在冷静期），任务已因风险提示暂停；今天又出现硬风控：从今天重新算。
    manager.account_execution.set_task('task',['case'],'running',actor='admin',reason='start_or_resume')
    old=now-3*86400
    manager.db.put(COOLDOWN_KIND,'boss',{'id':'boss','text':'外挂','at':old,'level':'hard'})
    job={'id':'e'*32,'events':[],'mode':'boss_autopilot','account_runner':True,'status':'running','params':{}};manager.jobs[job['id']]=job
    member=_member_by(manager,'task');member['platform_risk']={'text':'外挂','at':old,'level':'hard'};manager.db.put('account_task','task',member)
    manager.account_execution.set_task('task',['case'],'paused',actor='system',reason='platform_risk_notice')
    first_end=risk_cooldown_until({'text':'外挂','at':old,'level':'hard'});assert manager.risk_cooldown()==first_end
    manager.platform_risk_stop(job,'封禁')
    assert manager.risk_cooldown()==risk_cooldown_until({'text':'封禁','at':time.time(),'level':'hard'})==first_end+3*86400
    job['status']='failed'


@pytest.mark.real_limits
def test_watchdog_restarts_only_inside_the_window_ceiling(manager,monkeypatch):
    # 11-28 警告后降强度 Fix round 1（真实上限）：执行器出错后的自动重启到点了，但在执行时段上限外（任务没有时段设置）：只等，不启动、不计次；回到上限内才重启。
    from cloakup import task_policy as tp
    c,crash,starts=_runner(manager,monkeypatch,TimeoutError('Timeout 30000ms exceeded'))
    monkeypatch.setattr(web,'restart_delay',lambda attempt:120)
    async def scenario():
        await crash()
        due=_member(manager)['auto_restart']['next_at']+1
        monkeypatch.setattr(tp,'BOSS_WINDOW_CEILING',{**tp.BOSS_WINDOW_CEILING_DEFAULT,'weekdays':[]})
        assert await manager.watch_executor(now=due)==[] and starts==[] and _member(manager)['auto_restart'].get('day_count',0)==0
        monkeypatch.setattr(tp,'BOSS_WINDOW_CEILING',{**tp.BOSS_WINDOW_CEILING_DEFAULT,'weekdays':[0,1,2,3,4,5,6],'windows':[{'start':'00:00','end':'23:59'}]})
        assert await manager.watch_executor(now=due)==['task'] and starts==[('task','system','auto_restart_after_error')]
    manager.call(scenario())


def _queued_boss_job(manager,mode='boss_recommend',**extra):
    import uuid
    job={'id':uuid.uuid4().hex,'created':time.time(),'status':'queued','mode':mode,'params':{},'task':'t','events':[],'result':None,'error':None,
         'interaction':None,'page':None,'pause_requested':False,**extra}
    manager.jobs[job['id']]=job
    return job


def test_queued_boss_run_ends_without_touching_boss_once_a_cooldown_or_rest_began(manager,monkeypatch):
    # 11-29 Fix round 2（I1a）：冷静期／时段上限／休息的闸只在 create 里查。排在执行器后面的运行（allow_queue）轮到时不再核对：
    # 排队期间来了硬风控，它照样启动浏览器去操作 BOSS。_execute 开头再查一次：不启动浏览器、不操作页面，运行以说明结束并记日志；
    # 不算要管理员处理的任务异常（冷静期另有风险待办）、不排自动重启。登录、打开浏览器不拦；执行器自己的运行只看冷静期。
    import cloakup.account_execution as ae
    from cloakup.attention import failure_needs_admin
    from cloakup import daily_report as dr
    manager.attention_monitor_future.cancel()
    logs=[];monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
    started=[]
    class Session:
        def __init__(self,m,job):started.append(job['mode'])
        async def close(self):pass
    monkeypatch.setattr(web,'WebSession',Session)
    restarts=[];monkeypatch.setattr(manager,'plan_auto_restart',lambda *a,**k:restarts.append(a))
    manager.db.put(ae.DUTY,ae.BOSS_ENV,{'id':ae.BOSS_ENV,'work_started_at':None,'last_active_at':time.time(),'rest_until':time.time()+600})
    resting=_queued_boss_job(manager);manager.call(manager._execute(resting,None))
    assert not started and resting['status']=='failed' and '休息' in resting['error'] and resting.get('finished') and not failure_needs_admin(resting)
    assert dr._classify(resting['events'][-1])==('executor_rest','waiting')
    manager.platform_risk_stop(None,'外挂')
    for extra in ({},{'account_runner':True,'mode':'boss_autopilot'}):
        job=_queued_boss_job(manager,**extra);manager.tasks[job['id']]=object();manager.call(manager._execute(job,None))
        assert not started and job['status']=='failed' and '冷静期' in job['error'] and job['events'][-1]['message']==job['error']
        assert job['id'] not in manager.tasks and not failure_needs_admin(job) and not restarts
        assert dr._classify(job['events'][-1])==('platform_risk','waiting')
    assert sum(f.get('type')=='platform_risk_cooldown' and f.get('step')=='run_refused' and f.get('stage')=='execute' for c,f in logs)==2
    assert any(f.get('type')=='run_refused' and f.get('reason')=='resting' for c,f in logs)
    login=_queued_boss_job(manager,mode='login');manager.call(manager._execute(login,None))
    assert started==['login'] and '冷静期' not in (login.get('error') or '')


def test_day_budget_stage_label_points_at_the_next_window_not_tomorrow():
    # 11-29 Fix round 2（M3）：周五用完当天预算，下一次执行在周一（周末不运行）；界面上“明天继续”与其他说明（下一个执行时段）不一致。
    text=(Path(web.__file__).parent/'web'/'app.js').read_text(encoding='utf-8')
    assert "action_budget_day:'今天页面操作已达上限 · 下一个执行时段继续'" in text and '明天继续' not in text


def _liepin_task(manager):
    case=manager.cases.create('https://www.liepin.com/job/example');manager.cases.bind_job(case,{'title':'猎聘岗位','requirements':'猎聘岗位事实'});manager.cases.save(case)
    return manager.definitions.save({'config':{'name':'猎聘寻访','website':'https://www.liepin.com/','scenario':'候选人寻访与跟进','goal':'持续取得简历','engine':'liepin_sourcing','case_ids':[case['id']]}})


def _unregistered_scenario(monkeypatch):
    from cloakup import scenarios
    monkeypatch.setitem(scenarios.SCENARIOS,'zz_sourcing',{'engine':'zz_sourcing','kind':'sourcing','label':'临时 · 脱敏寻访','hosts':('example.org',),'platform':'zz',
                                                           'default_website':'https://www.example.org/','default_scenario':'临时寻访','page_adapter':None})


async def test_unregistered_platform_still_refused_text(manager,monkeypatch):
    # 11-28 猎聘第 1 批起：页面适配未注册的寻访场景启动仍按原文拒绝（账号任务与非托管两条入口）。Task 9 猎聘已注册，改用临时场景测。
    _unregistered_scenario(monkeypatch)
    case=manager.cases.create('https://www.example.org/job/x');manager.cases.bind_job(case,{'title':'临时岗位','requirements':'临时岗位事实'})
    task=manager.definitions.save({'config':{'name':'临时寻访','website':'https://www.example.org/','scenario':'临时寻访','goal':'持续取得简历','engine':'zz_sourcing','case_ids':[case['id']]}})
    for params in ({'account_managed':True},{}):
        with pytest.raises(ValueError) as caught:
            await manager.create({'mode':'automation_task','task_id':task['id'],'params':params})
        assert str(caught.value)=='该寻访场景的页面动作尚未接入，任务与岗位已按场景保存'
    with pytest.raises(ValueError) as caught:web.Workbench._check_startable(manager,task['id'])
    assert str(caught.value)=='该寻访场景的页面动作尚未接入，任务与岗位已按场景保存'


def test_boss_session_platform_and_profile(manager,monkeypatch):
    _unregistered_scenario(monkeypatch)
    # 11-28 猎聘第 1 批：BOSS 模式与 boss_sourcing 的会话平台为 boss、配置目录仍是 profiles/boss；其他任务没有平台。
    s=web.WebSession(manager,{'mode':'boss_autopilot','id':'x'})
    assert s.platform=='boss' and s.cfg.profile_dir.endswith('profiles/boss') and s.is_boss_task() and s.is_sourcing_task()
    boss={'mode':'automation_task','task_id':'t1','task_snapshot':{'config':{'engine':'boss_sourcing'}}}
    s=web.WebSession(manager,boss)
    assert s.platform=='boss' and s.cfg.profile_dir==str(manager.root/'profiles/boss') and s.is_sourcing_task()
    for engine in ('web','zz_sourcing'):  # Task 9：猎聘已注册，未接入的寻访场景换成临时场景
        s=web.WebSession(manager,{'mode':'automation_task','task_id':'t2','task_snapshot':{'config':{'engine':engine}}})
        assert s.platform is None and not s.is_sourcing_task() and not s.is_boss_task() and s.cfg.profile_dir==str(manager.root/'profiles/tasks/t2')
    s=web.WebSession(manager,{'mode':'explore','id':'y'})
    assert s.platform is None and s.cfg.profile_dir.endswith('profiles/default')


def test_boss_session_profile_comes_from_the_adapter(manager, monkeypatch):
    from cloakup import sourcing_platform as sp
    import dataclasses
    # 配置目录取自平台适配（root / adapter.profile_dir），不再在工作台里写死。
    monkeypatch.setitem(sp._ADAPTERS,'boss',dataclasses.replace(sp.adapter_for('boss'),profile_dir='profiles/elsewhere'))
    assert web.WebSession(manager,{'mode':'login'}).cfg.profile_dir==str(manager.root/'profiles/elsewhere')


def test_boss_only_checks_stay_boss_only_for_other_sourcing_platforms(manager, monkeypatch):
    # 11-29 批次 1 终审：is_boss_task 只指 BOSS；已注册的其他寻访平台（这里临时注册假的猎聘适配）是寻访任务，但不跑 BOSS 专属的登录、验证、风险与回到沟通页检查。
    from cloakup import sourcing_platform as sp
    import dataclasses
    monkeypatch.setitem(sp._ADAPTERS,'liepin',dataclasses.replace(sp.adapter_for('boss'),platform='liepin',hosts=('liepin.com',),profile_dir='profiles/liepin'))
    s=web.WebSession(manager,{'mode':'automation_task','task_id':'t3','task_snapshot':{'config':{'engine':'liepin_sourcing'}}})
    assert s.platform=='liepin' and s.is_sourcing_task() and not s.is_boss_task()
    s=web.WebSession(manager,{'mode':'automation_task','task_id':'t1','task_snapshot':{'config':{'engine':'boss_sourcing'}}})
    assert s.platform=='boss' and s.is_sourcing_task() and s.is_boss_task()


def test_liepin_click_is_counted_only_on_liepin(manager, monkeypatch, liepin_adapter):
    # 第 2 批 Task 1：页面操作计入会话自己平台的预算；猎聘的点击不占 BOSS 的预算，检查与扣减用同一个环境。
    from types import SimpleNamespace as NS
    from cloakup.browser import BrowserSession
    done = []
    async def act(self, kind, fn):done.append(kind);return await fn()
    monkeypatch.setattr(BrowserSession, '_act', act)
    j = {'id': 'c' * 32, 'mode': 'automation_task', 'task_id': 't-liepin', 'status': 'running', 'events': [], 'params': {}, 'task_snapshot': {'config': {'engine': 'liepin_sourcing'}}}
    manager.jobs[j['id']] = j
    session = web.WebSession(manager, j);session.page = NS(url='https://h.liepin.com/im/showmsgnewpage')
    assert session.platform == 'liepin'
    async def fn():return None
    asyncio.run(session._act('click', fn))
    assert done == ['click']
    assert manager.account_execution.action_budget(env='liepin:default')['hour_used'] == 1
    assert manager.account_execution.action_budget()['hour_used'] == 0
    assert session.page_budget_headroom(39) and not session.page_budget_headroom(40)
    j['status'] = 'succeeded'


def _liepin_job(manager):
    job={'id':'f'*32,'events':[],'mode':'automation_task','task_snapshot':{'config':{'engine':'liepin_sourcing'}},'account_runner':True,'status':'running','params':{}}
    manager.jobs[job['id']]=job
    return job


def test_liepin_hard_risk_cooldown_does_not_block_boss(manager,liepin_adapter):
    # 11-29 猎聘第 2 批 Task 2：冷静期按平台各自记；猎聘的硬风控不让 BOSS 冷静，反之亦然。
    manager.attention_monitor_future.cancel()
    job=_liepin_job(manager)
    manager.platform_risk_stop(job,'外挂')
    assert manager.risk_cooldown(platform='boss') is None and manager.risk_cooldown() is None
    assert manager.risk_cooldown(platform='liepin')
    assert manager.boss_run_blocker('boss_recommend',internal=True) is None
    code,text=manager.run_blocker('liepin_read',internal=True,platform='liepin')
    assert code=='platform_risk_cooldown' and text.startswith('没有在 猎聘 上执行：')
    job['status']='failed'


def test_liepin_risk_stop_pauses_only_liepin_members(manager,liepin_adapter):
    manager.attention_monitor_future.cancel()
    manager.account_execution.set_task('boss-task',['case-b'],'running',actor='admin',reason='start_or_resume')
    manager.account_execution.set_task('lp-task',['case-l'],'running',actor='admin',reason='start_or_resume',env='liepin:default')
    job=_liepin_job(manager)
    manager.platform_risk_stop(job,'操作过于频繁')
    assert _member_by(manager,'boss-task')['status']=='running' and not _member_by(manager,'boss-task').get('platform_risk')
    lp=_member_by(manager,'lp-task')
    assert lp['status']=='paused' and lp['history'][-1]['reason']=='platform_risk_notice' and lp['platform_risk']['text']=='操作过于频繁'
    job['status']='failed'


def test_boss_keys_unchanged(manager,liepin_adapter):
    # BOSS 的冷静期、风险嫌疑、页面问题检查记录键原样保留（不做数据迁移）；猎聘用自己的键。
    from cloakup import autopilot
    from cloakup.access import COOLDOWN_KIND
    manager.attention_monitor_future.cancel()
    assert autopilot.page_problem_key('boss')=='page_problem' and autopilot.page_problem_key('liepin')=='page_problem:liepin'
    boss={'id':'e'*32,'events':[],'mode':'boss_autopilot','account_runner':True,'status':'running','params':{}};manager.jobs[boss['id']]=boss
    manager.platform_risk_stop(boss,'外挂')
    assert manager.db.get(COOLDOWN_KIND,'boss')['text']=='外挂'
    manager.note_risk_suspect(boss,'封禁')
    assert manager.db.get('platform_risk_suspect','boss')['phrase']=='封禁'
    lp=_liepin_job(manager)
    manager.note_risk_suspect(lp,'违规')
    assert manager.db.get('platform_risk_suspect','liepin')['phrase']=='违规' and manager.db.get('platform_risk_suspect','boss')['phrase']=='封禁'
    boss['status']=lp['status']='failed'


def test_liepin_hard_risk_cooldown_refuses_liepin_start_and_resume_but_not_boss(manager,liepin_adapter):
    # 11-29 猎聘第 2 批 Task 2 修正 1：冷静期按平台分键后，启动／恢复按任务所在平台查冷静期；猎聘硬风控拒绝猎聘任务，BOSS 任务不受影响。
    from cloakup.agent_workspace import StartBlocked
    manager.attention_monitor_future.cancel()
    manager.account_execution.set_task('bosstask',['case-b'],'paused',actor='admin',reason='manual')
    manager.account_execution.set_task('lptask',['case-l'],'paused',actor='admin',reason='manual',env='liepin:default')
    job=_liepin_job(manager)
    manager.platform_risk_stop(job,'外挂')
    for actor in ('admin','system'):
        with pytest.raises(StartBlocked) as caught:manager.call(manager.start_account_task('lptask',actor=actor,reason='start_or_resume'))
        if actor=='admin':assert caught.value.code=='platform_risk_cooldown'  # 系统入口先被“风险提示未确认”拦下
    assert '冷静期' in manager.resume_blocker('lptask')
    try:manager.call(manager.start_account_task('bosstask',actor='admin',reason='start_or_resume'))
    except Exception as exc:assert getattr(exc,'code',None)!='platform_risk_cooldown'
    assert '冷静期' not in (manager.resume_blocker('bosstask') or '')
    job['status']='failed'


# ---- 11-29 猎聘第 2 批 Task 3：工作台按平台持有浏览器会话与执行器。 ----
def _two_platform_world(manager, monkeypatch):
    """一个 BOSS 账号任务、一个猎聘账号任务（各一个岗位）；启动前置检查与真实执行替换掉，运行只建出来、停在排队（活动）状态。"""
    manager.attention_monitor_future.cancel()
    ids={}
    for tid,engine,title in (('boss-task','boss_sourcing','招聘顾问'),('lp-task','liepin_sourcing','寻访顾问')):
        c=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId='+tid)
        manager.cases.bind_job(c,{'title':title,'requirements':'招聘经历'})
        manager.cases.set_autonomy(c,True,source='explicit user authorization')
        if engine=='liepin_sourcing':  # Task 9：猎聘执行器只收记为猎聘、已绑定猎聘职位的岗位
            c=manager.cases.load(c['id']);c.update(platform='liepin',platform_job={'platform':'liepin','encrypt_id':'12345678','title':title});manager.cases.save(c)
        manager.db.put('task',tid,{'id':tid,'config':{'engine':engine,'case_ids':[c['id']]}})
        ids[tid]=c['id']
    monkeypatch.setattr(web.Workbench,'_check_startable',lambda self,tid:([ids[tid]],[ids[tid]]))
    async def idle(job,recipe):pass
    monkeypatch.setattr(manager,'execute',idle)
    return ids


def _finish(manager):
    for job in manager.jobs.values():job['status']='failed'


def test_two_platform_runners_coexist(manager, monkeypatch, liepin_adapter):
    # BOSS 执行器运行中启动猎聘账号任务：新建 liepin_autopilot 运行，猎聘成员不进 BOSS 执行器。
    ids=_two_platform_world(manager,monkeypatch)
    boss=manager.call(manager.start_account_task('boss-task'))
    lp=manager.call(manager.start_account_task('lp-task'))
    assert boss['environment_id']=='boss:default' and lp['environment_id']=='liepin:default' and lp['id']!=boss['id']
    br,lr=manager.jobs[boss['id']],manager.jobs[lp['id']]
    assert br['mode']=='boss_autopilot' and lr['mode']=='liepin_autopilot' and br['account_runner'] and lr['account_runner']
    assert br['params']['case_id']==ids['boss-task'] and br['params'].get('case_ids',[ids['boss-task']])==[ids['boss-task']]
    assert lr['params']['case_id']==ids['lp-task'] and lr['params'].get('case_ids',[ids['lp-task']])==[ids['lp-task']]
    assert br['environment_label']=='BOSS · 当前招聘账号' and lr['environment_id']=='liepin:default' and lr['environment_label']=='猎聘 · 当前招聘账号'
    assert _member_by(manager,'lp-task')['environment_id']=='liepin:default' and _member_by(manager,'boss-task')['environment_id']=='boss:default'
    # 暂停后再恢复 BOSS 任务：并回 BOSS 执行器，不进猎聘执行器。
    manager.call(manager.account_task_action('boss-task',{'action':'pause'}))
    again=manager.call(manager.start_account_task('boss-task',actor='system',reason='auto_restart_after_error'))
    assert again['id']==br['id'] and br['restart_readonly']==[ids['boss-task']] and not lr.get('restart_readonly')
    _finish(manager)


def test_boss_start_ignores_liepin_runner(manager, monkeypatch, liepin_adapter):
    # 反过来：猎聘执行器运行中启动 BOSS 账号任务，新建 boss_autopilot 运行，猎聘执行器不变。
    ids=_two_platform_world(manager,monkeypatch)
    lp=manager.call(manager.start_account_task('lp-task'))
    lr=manager.jobs[lp['id']];before=json.dumps(lr['params'],sort_keys=True)
    boss=manager.call(manager.start_account_task('boss-task'))
    br=manager.jobs[boss['id']]
    assert boss['id']!=lp['id'] and br['mode']=='boss_autopilot' and boss['environment_id']=='boss:default'
    assert br['params']['case_id']==ids['boss-task'] and ids['lp-task'] not in json.dumps(br['params'])
    assert json.dumps(lr['params'],sort_keys=True)==before and ids['boss-task'] not in before
    # 会话待机也按任务自己的平台：BOSS 任务的保留会话交给 BOSS 执行器。
    assert manager.call(manager.account_task_action('boss-task',{'action':'keep_session'}))['id']==br['id']
    _finish(manager)


def test_busy_platform_scope(manager, liepin_adapter):
    boss=_queued_boss_job(manager,mode='boss_autopilot',status='running')
    assert manager.busy() is boss and manager.busy('boss') is boss and manager.busy('liepin') is None
    lp=_queued_boss_job(manager,mode='liepin_autopilot',status='running')
    assert manager.busy('liepin') is lp and manager.busy('boss') is boss
    boss['status']=lp['status']='failed'
    # 通用网页运行（没有平台）与所有平台都冲突。
    generic=_queued_boss_job(manager,mode='explore',status='running')
    assert manager.busy() is generic and manager.busy('boss') is generic and manager.busy('liepin') is generic
    generic['status']='failed'


def test_login_job_platform_param(manager, monkeypatch, liepin_adapter):
    job={'mode':'login','params':{'platform':'liepin'}}
    assert web.job_platform(job)=='liepin' and web.job_platform({'mode':'liepin_autopilot'})=='liepin'
    assert web.job_platform({'mode':'browser_open','params':{}})=='boss' and web.job_platform({'mode':'login','params':{'platform':'nowhere'}}) is None
    s=web.WebSession(manager,job)
    assert s.platform=='liepin' and s.cfg.profile_dir==str(manager.root/'profiles/liepin')
    async def idle(job,recipe):pass
    monkeypatch.setattr(manager,'execute',idle)
    for mode in ('login','browser_open'):
        lp=manager.jobs[manager.call(manager.create({'mode':mode,'params':{'platform':'liepin'}}))['id']]
        assert lp['params']=={'platform':'liepin'} and lp['environment_id']=='liepin:default' and lp['environment_label']=='猎聘 · 当前招聘账号'
        lp['status']='succeeded'
        boss=manager.jobs[manager.call(manager.create({'mode':mode}))['id']]
        assert boss['params']=={} and boss['environment_id']=='boss:default' and boss['environment_label']=='BOSS · 当前招聘账号'
        boss['status']='succeeded'
    with pytest.raises(ValueError):manager.call(manager.create({'mode':'login','params':{'platform':'nowhere'}}))


def test_liepin_autopilot_mode_needs_a_registered_platform(manager,monkeypatch):
    from cloakup import sourcing_platform as sp
    monkeypatch.delitem(sp._ADAPTERS,'liepin')  # Task 9 起猎聘在导入时登记；这里撤掉登记，测未注册时的行为
    with pytest.raises(ValueError,match='未知执行方式'):manager.call(manager.create({'mode':'liepin_autopilot','params':{'case_id':'x'}},internal=True))


def test_account_environments_view_has_both(manager, liepin_adapter):
    manager.attention_monitor_future.cancel()
    manager.account_execution.set_task('boss-task',[],'paused',actor='admin',reason='manual')
    manager.account_execution.set_task('lp-task',[],'paused',actor='admin',reason='manual',env='liepin:default')
    lp=_queued_boss_job(manager,mode='liepin_autopilot',status='running',account_runner=True)
    state=manager._snapshot_now()
    envs={e['id']:e for e in state['account_environments']}
    assert set(envs)=={'boss:default','liepin:default'}
    assert envs['boss:default']['label']=='BOSS · 当前招聘账号' and envs['liepin:default']['label']=='猎聘 · 当前招聘账号'
    assert [m['id'] for m in envs['boss:default']['members']]==['boss-task'] and [m['id'] for m in envs['liepin:default']['members']]==['lp-task']
    assert envs['liepin:default']['owner_run_id']==lp['id'] and envs['boss:default']['owner_run_id'] is None
    # 11-29 猎聘第 2 批 Task 9b：执行环境卡片显示各账号自己的页面操作预算（按环境分开记）。
    assert {'hour_used','hour_limit','day_used','day_limit','navigate_used','navigate_limit'}<=set(envs['liepin:default']['budget']) and 'budget' not in state['account_execution']
    # 原来的 account_execution 字段仍是 BOSS，形状不变。
    assert state['account_execution']['id']=='boss:default' and state['account_execution']['owner_run_id'] is None
    assert web.platform_label('liepin')=='猎聘' and web.platform_label('boss')=='BOSS' and web.platform_label('nowhere')=='nowhere'
    lp['status']='failed'


def test_execution_slots_are_per_platform_and_web_runs_exclude_all():
    async def scenario():
        slots=web.ExecutionSlots();order=[];gate=asyncio.Event()
        async def run(key,name,wait=False):
            async with slots.hold(key):
                order.append(('in',name))
                if wait:await gate.wait()
                order.append(('out',name))
        boss=asyncio.create_task(run('boss','boss',True));await asyncio.sleep(0.01)
        lp=asyncio.create_task(run('liepin','lp'));await asyncio.sleep(0.01)
        assert ('out','lp') in order  # 猎聘不等 BOSS
        boss2=asyncio.create_task(run('boss','boss2'));generic=asyncio.create_task(run(None,'web'));await asyncio.sleep(0.01)
        assert ('in','boss2') not in order and ('in','web') not in order
        gate.set();await asyncio.gather(boss,lp,boss2,generic)
        assert order.index(('out','boss'))<order.index(('in','boss2')) and order.index(('out','boss'))<order.index(('in','web'))
        # 通用网页运行进行中：任何平台都要等它结束。
        order.clear();gate=asyncio.Event()
        async def hold_web():
            async with slots.hold(None):
                order.append(('in','web'));await gate.wait();order.append(('out','web'))
        web_run=asyncio.create_task(hold_web());await asyncio.sleep(0.01)
        lp=asyncio.create_task(run('liepin','lp'));await asyncio.sleep(0.01)
        assert ('in','lp') not in order
        gate.set();await asyncio.gather(web_run,lp)
        assert order.index(('out','web'))<order.index(('in','lp'))
    asyncio.run(scenario())


def test_boss_executor_error_leaves_liepin_members_running(manager, monkeypatch, liepin_adapter):
    c,crash,starts=_runner(manager,monkeypatch,TimeoutError('x'))
    manager.account_execution.set_task('lp-task',['case-l'],'running',actor='admin',reason='start_or_resume',env='liepin:default')
    async def scenario():
        await crash()
        assert _member_by(manager,'task')['status']=='paused' and _member_by(manager,'lp-task')['status']=='running'
        assert not _member_by(manager,'lp-task').get('auto_restart')
    manager.call(scenario())


def test_running_liepin_task_does_not_block_releasing_the_boss_browser(manager, liepin_adapter):
    from types import SimpleNamespace
    manager.account_execution.set_task('lp-task',['case-l'],'running',actor='admin',reason='start_or_resume',env='liepin:default')
    closed=[]
    class Session:
        context=object();page=SimpleNamespace(is_closed=lambda:False)
        async def close(self):closed.append(True);self.context=None
    manager.boss_session=Session()
    assert manager.sessions['boss'] is manager.boss_session and manager.session_for('boss') is manager.boss_session and manager.session_for('liepin') is None
    assert manager.capacity_status()['can_release_boss']
    assert manager.call(manager.release_browser_seat())['status']=='released' and closed and manager.boss_session is None
    assert _member_by(manager,'lp-task')['status']=='running'


def test_risk_seen_without_a_run_stops_only_the_given_platform(manager, liepin_adapter):
    manager.attention_monitor_future.cancel()
    manager.account_execution.set_task('boss-task',['case-b'],'running',actor='admin',reason='start_or_resume')
    manager.account_execution.set_task('lp-task',['case-l'],'running',actor='admin',reason='start_or_resume',env='liepin:default')
    boss={'id':'e'*32,'events':[],'mode':'boss_autopilot','account_runner':True,'status':'running','params':{},'created':1};manager.jobs[boss['id']]=boss
    lp=_liepin_job(manager);lp['created']=2
    manager.platform_risk_stop(None,'操作过于频繁',source='flash',platform='liepin')
    assert _member_by(manager,'lp-task')['status']=='paused' and _member_by(manager,'boss-task')['status']=='running'
    # 不给平台（诊断等 BOSS 调用方）：按 BOSS，即使猎聘执行器更新。
    manager.platform_risk_stop(None,'环境存在异常',source='surface')
    assert _member_by(manager,'boss-task')['status']=='paused' and boss.get('platform_risk_notice')
    boss['status']=lp['status']='failed'


def test_boss_login_session_flash_does_not_stop_a_newer_liepin_runner(manager, liepin_adapter):
    manager.attention_monitor_future.cancel()
    manager.account_execution.set_task('boss-task',['case-b'],'running',actor='admin',reason='start_or_resume')
    manager.account_execution.set_task('lp-task',['case-l'],'running',actor='admin',reason='start_or_resume',env='liepin:default')
    boss={'id':'e'*32,'events':[],'mode':'boss_autopilot','account_runner':True,'status':'running','params':{},'created':1};manager.jobs[boss['id']]=boss
    lp=_liepin_job(manager);lp['created']=2
    s=web.WebSession(manager,{'id':'l'*32,'mode':'login','params':{},'events':[]})
    async def flash():return '操作过于频繁'
    s.read_risk_flash=flash
    manager.call(s.check_risk_flash())
    assert _member_by(manager,'boss-task')['status']=='paused' and _member_by(manager,'lp-task')['status']=='running' and not lp.get('platform_risk_notice')
    boss['status']=lp['status']='failed'


def test_new_tab_note_and_chat_url_memory_are_per_platform(manager, monkeypatch, liepin_adapter):
    from cloakup.browser import BrowserSession
    async def nav(self,url):return url
    monkeypatch.setattr(BrowserSession,'navigate',nav)
    lp=web.WebSession(manager,{'mode':'login','params':{'platform':'liepin'}});lp._notes=[]
    boss=web.WebSession(manager,{'mode':'login','params':{}});boss._notes=[]
    lp._on_new_page(object());boss._on_new_page(object())
    assert lp._notes[-1].startswith('猎聘 打开了新标签页') and boss._notes[-1].startswith('BOSS 打开了新标签页，保留当前沟通页')
    asyncio.run(lp.navigate('https://h.liepin.com/web/chat/x'))
    assert not hasattr(lp,'_requested_boss_url')
    asyncio.run(boss.navigate('https://www.zhipin.com/web/chat/index'))
    assert boss._requested_boss_url=='https://www.zhipin.com/web/chat/index'


# ---- 11-29 猎聘第 2 批 Task 4：只读平台的写入硬闸。 ----
def test_write_disabled_pauses_member_as_page_level(manager, monkeypatch, liepin_adapter):
    # 只读平台的替身写入动作（send_once）抛 PlatformWriteDisabled：猎聘成员按页面级暂停、不自动重启，生成“任务异常”待办；BOSS 成员照常运行。
    from cloakup.sourcing_platform import PlatformWriteDisabled
    c,_,starts=_runner(manager,monkeypatch)
    def send_once(*a):raise PlatformWriteDisabled()
    async def run(m,job,session):send_once()
    monkeypatch.setattr(web,'run_autopilot',run)
    lc=manager.cases.create('https://h.liepin.com/im/showmsgnewpage');manager.cases.bind_job(lc,{'title':'寻访顾问','requirements':'招聘经历'});manager.cases.set_autonomy(lc,True,source='explicit user authorization')
    lc=manager.cases.load(lc['id']);lc['platform_job']={'platform':'liepin','encrypt_id':'12345678','title':'寻访顾问'};manager.cases.save(lc)  # Task 9：猎聘执行器要求已绑定猎聘职位
    manager.account_execution.set_task('lp-task',[lc['id']],'running',actor='admin',reason='start_or_resume',env='liepin:default')
    async def scenario():
        jid=(await manager.create({'mode':'liepin_autopilot','params':{'case_id':lc['id'],'continuous':False}},internal=True))['id']
        manager.jobs[jid]['account_runner']=True
        await manager.tasks[jid]
        job=manager.jobs[jid]
        lp=_member_by(manager,'lp-task')
        assert lp['status']=='paused' and lp['history'][-1]['reason']=='executor_error:PlatformWriteDisabled' and not lp.get('auto_restart')
        assert job['restart_blocked'] and job['error_class']=={'level':'page','code':'platform_write_disabled'} and '该平台当前只读接入，系统没有执行任何写入动作' in job['error']
        assert _member_by(manager,'task')['status']=='running' and starts==[]
        todos=[t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['kind']=='execution' and t['status']=='pending']
        assert [t['run_id'] for t in todos]==[jid] and '该平台当前只读接入' in todos[0]['detail']
    manager.call(scenario())


def test_execution_slot_release_wakes_waiters_even_if_cancelled_again():
    # Task 3 遗留：放开席位后等条件锁时再被取消，唤醒仍要发出，否则同平台排队的运行永远等下去。
    async def scenario():
        slots=web.ExecutionSlots();gate=asyncio.Event();entered=asyncio.Event()
        async def first():
            async with slots.hold('boss'):await gate.wait()
        async def second():
            async with slots.hold('boss'):entered.set()
        a=asyncio.create_task(first());await asyncio.sleep(0.01)
        b=asyncio.create_task(second());await asyncio.sleep(0.01)
        await slots.cond.acquire()  # 占住条件锁：first 的 finally 只能排队等锁
        a.cancel();await asyncio.sleep(0.01)
        a.cancel();await asyncio.sleep(0.01)  # 等锁途中再次取消
        slots.cond.release()
        await asyncio.wait_for(entered.wait(),1)
        await asyncio.gather(a,b,return_exceptions=True)
        assert 'boss' not in slots.held
    asyncio.run(scenario())


def test_liepin_unknown_dialog_pause_is_admin_only_and_the_todo_says_so(manager,monkeypatch):
    # 11-29 审阅修复 A1a（BOSS 11-28 被警告后；猎聘真实风控字样没见过）：看不懂的弹窗按页面级问题暂停，成员记录标 page_pause=unknown_dialog，
    # 任何自动路径都不恢复（看护不重启、暂停期间的只读检查不看它）；待办写出脱敏后的弹窗标题、系统已停下不会自行继续、请管理员查看猎聘页面后手动继续。
    from cloakup.sourcing import SourcingError
    from cloakup.selection_recovery import page_problem,admin_only_pause
    error=SourcingError('猎聘页面出现未识别的弹窗（温馨提示），系统已停下、不会自行继续；未点击、未发送',error_level='page',error_code='unknown_dialog')
    assert web.page_problem_of(error)=='unknown_dialog' and web.error_needs_admin(error)
    c,crash,starts=_runner(manager,monkeypatch,error)
    monkeypatch.setattr(web,'restart_delay',lambda attempt:0)
    async def scenario():
        job=await crash()
        member=_member(manager)
        assert member['status']=='paused' and job['restart_blocked'] and page_problem(member)=='unknown_dialog' and admin_only_pause(member)
        assert await manager.watch_executor()==[] and starts==[]
        # 就算成员记录上留着排好的自动重启，看护也不重启这种暂停。
        member['auto_restart']={'next_at':1,'streak':0,'day_count':0};manager.account_execution.db.put('account_task',member['id'],member)
        assert await manager.watch_executor()==[] and starts==[]
        for kept in (False,True):
            job['browser_kept_open']=kept
            [todo]=[t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['title']=='任务异常待处理' and t['status']=='pending']
            assert '温馨提示' in todo['detail'] and '不会自行继续' in todo['detail'] and '弹窗自己消失' in todo['detail'] and '任务页点继续' in todo['detail']
            assert '约每 10 分钟' not in todo['detail'] and '自动继续任务' not in todo['detail']
        # 系统的恢复入口（页面恢复、看护、自动发布等）直接被拒绝；只有管理员能恢复。
        for reason in ('page_recovered','auto_restart_after_error','auto_resume_after_restart'):
            with pytest.raises(web.StartBlocked) as caught:await web.Workbench.start_account_task(manager,member['id'],actor='system',reason=reason)
            assert caught.value.code=='admin_only_pause' and '管理员' in str(caught.value)
        assert starts==[]
        # 执行浏览器还开着、没有运行在跑：暂停期间的看护检查也不碰这种暂停。
        seen=[]
        async def recheck(*a):seen.append(a)
        from cloakup import autopilot
        monkeypatch.setattr(autopilot,'recheck_page_problem_pauses',recheck);monkeypatch.setattr(manager,'browser_alive',lambda session:True)
        job['status']='failed'
        await manager.watch_page_problems()
        assert seen==[] and starts==[]
        # 管理员恢复后（新的执行器运行）待办自动关闭。
        manager.account_execution.set_task('task',[c['id']],'running',actor='admin',reason='start_or_resume')
        newer={'id':'n'*32,'mode':'boss_autopilot','account_runner':True,'status':'running','created':job['created']+1,'params':dict(job['params']),**({'task_id':job['task_id']} if job.get('task_id') else {})}
        assert all(t['status']=='resolved' for t in manager.attention.reconcile([*manager.jobs.values(),newer],manager.cases.list()) if t['title']=='任务异常待处理')
    manager.call(scenario())


# ---- 11-29 猎聘第 2 批 Task 9：注册猎聘只读适配，接通启动入口。 ----
def _liepin_case(manager,title='寻访顾问',eid='12345678',bound=True,autonomy=True):
    c=manager.cases.create('https://h.liepin.com/job/showlistpage',title)
    c=manager.cases.load(c['id'])
    if bound:c['platform_job']={'platform':'liepin','encrypt_id':eid,'title':title}
    manager.cases.save(c)
    if autonomy:manager.cases.set_autonomy(manager.cases.load(c['id']),True,source='explicit user authorization');
    return manager.cases.load(c['id'])


def _liepin_definition(manager,case_ids):
    return manager.definitions.save({'config':{'name':'猎聘寻访','website':'https://h.liepin.com/','scenario':'候选人寻访与跟进','goal':'持续取得简历','engine':'liepin_sourcing','case_ids':case_ids}})


def test_create_accepts_liepin_task(manager,monkeypatch):
    # 猎聘适配注册后，账号任务入口不再拒绝猎聘任务：启动后是 liepin_autopilot 运行，环境为 liepin:default。
    # 12-01 第 3a 批 Task 7：猎聘可写不首聊，任务说明写明只回复候选人发起的会话、不首聊（发布门槛另有用例，这里不测）。
    # 12-02 第 3b 批 Task 8：猎聘放开首聊（人工阶段）后，任务说明写明平台、收件回复与首聊、首聊由管理员亲手打招呼；
    # 探索和非托管运行照旧不支持（原来的闸只看首聊开关，开关打开后不能因此放行）。
    manager.attention_monitor_future.cancel()
    monkeypatch.setattr('cloakup.agent_workspace.assert_release_ready',lambda m,tid:None)  # 12-01 3a 终审 C1：没有发布记录的猎聘任务不再放行；本用例不测发布门槛（另有用例）
    async def idle(job,recipe):pass
    monkeypatch.setattr(manager,'execute',idle)
    case=_liepin_case(manager);task=_liepin_definition(manager,[case['id']])
    result=manager.call(manager.create({'mode':'automation_task','task_id':task['id'],'params':{'account_managed':True}}))
    run=manager.jobs[result['id']]
    assert result['environment_id']=='liepin:default' and run['mode']=='liepin_autopilot' and run['environment_id']=='liepin:default' and run['account_runner']
    assert run['task']=='猎聘账号执行器 · 收件、回复与首聊：回复、跟进与索要简历，首聊在人工阶段（系统找人、逐条核对，不点击，交给管理员亲手打招呼）'
    member=_member_by(manager,task['id'])
    assert member['status']=='running' and member['environment_id']=='liepin:default' and member['case_ids']==[case['id']]
    # 会话待机的说明相同。
    run['status']='failed';manager.call(manager.account_task_action(task['id'],{'action':'pause'}))
    kept=manager.jobs[manager.call(manager.account_task_action(task['id'],{'action':'keep_session'}))['id']]
    assert kept['mode']=='liepin_autopilot' and kept['task']=='猎聘账号执行器 · 收件、回复与首聊：回复、跟进与索要简历，首聊在人工阶段（系统找人、逐条核对，不点击，交给管理员亲手打招呼） · 会话待机'
    kept['status']='failed'
    # 非托管的猎聘寻访运行（探索、不带 account_managed 的运行）不支持：放开首聊后仍只由账号任务运行，不建运行。
    runs=len(manager.jobs)
    for params in ({'explore_only':True},{}):
        with pytest.raises(ValueError,match='猎聘只能在任务页启动账号任务（收件、回复与首聊）；不支持探索或非托管运行'):manager.call(manager.create({'mode':'automation_task','task_id':task['id'],'params':params}))
    assert len(manager.jobs)==runs
    # 说明按开关写：开自动后写“按首聊级别”，首聊关着的替身（3a 的状态）仍是原说明与原拒绝文字；BOSS 一直是原文。
    import dataclasses
    from cloakup import liepin_contact,sourcing_platform as sp
    assert web.runner_task('boss','招聘账号执行器 · 统一收件与岗位调度')=='招聘账号执行器 · 统一收件与岗位调度' and web.first_contact_manual('boss') is False
    monkeypatch.setattr(liepin_contact,'LIEPIN_FIRST_CONTACT_AUTO',True)
    assert web.runner_task('liepin','x',' · 会话待机')=='猎聘账号执行器 · 收件、回复与首聊：回复、跟进与索要简历，按首聊级别找人打招呼 · 会话待机' and 'first_contact_manual' not in web.platform_flags()['liepin']
    monkeypatch.setitem(sp._ADAPTERS,'liepin',dataclasses.replace(sp.adapter_for('liepin'),outreach_enabled=False))
    assert web.runner_task('liepin','x')=='猎聘账号执行器 · 收件与回复：处理候选人发起的会话，回复、跟进与索要简历，不首聊'
    with pytest.raises(ValueError,match='猎聘只能在任务页启动账号任务（收件与回复，不首聊）'):manager.call(manager.create({'mode':'automation_task','task_id':task['id'],'params':{'explore_only':True}}))


def test_liepin_start_needs_liepin_cases_bound_to_a_liepin_job(manager,monkeypatch):
    # A8：猎聘岗位绑定的是平台上正在发布的职位（case['platform_job']），不要求 JD 快照；任务里每个岗位都必须明确记为猎聘岗位。
    manager.attention_monitor_future.cancel()
    monkeypatch.setattr('cloakup.agent_workspace.assert_release_ready',lambda m,tid:None)  # 12-01 3a 终审 C1：没有发布记录的猎聘任务不再放行；本用例不测发布门槛（另有用例）
    unbound=_liepin_case(manager,bound=False);task=_liepin_definition(manager,[unbound['id']])
    with pytest.raises(ValueError) as caught:web.Workbench._check_startable(manager,task['id'])
    assert str(caught.value)=='请先绑定猎聘职位并启用自动化'
    off=_liepin_case(manager,title='另一个',eid='87654321',autonomy=False);task2=manager.db.get('task',task['id'])
    manager.db.put('task',task['id'],{**task2,'config':{**task2['config'],'case_ids':[off['id']]}})
    with pytest.raises(ValueError,match='请先绑定猎聘职位并启用自动化'):web.Workbench._check_startable(manager,task['id'])
    boss=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=x');manager.cases.bind_job(boss,{'title':'招聘顾问','requirements':'招聘经历'})
    manager.cases.set_autonomy(manager.cases.load(boss['id']),True,source='explicit user authorization')
    manager.db.put('task',task['id'],{**task2,'config':{**task2['config'],'case_ids':[boss['id']]}})
    with pytest.raises(ValueError) as caught:web.Workbench._check_startable(manager,task['id'])
    assert str(caught.value)=='岗位「招聘顾问」不是猎聘岗位，不能由猎聘任务运行'
    good=_liepin_case(manager,title='第三个',eid='11112222')
    manager.db.put('task',task['id'],{**task2,'config':{**task2['config'],'case_ids':[good['id']]}})
    assert web.Workbench._check_startable(manager,task['id'])==([good['id']],[good['id']])
    # BOSS 任务的检查不变：没有 JD 快照照旧按原文拒绝。
    bt=manager.definitions.save({'config':{'name':'BOSS 寻访','website':'https://www.zhipin.com/','scenario':'候选人寻访与跟进','goal':'持续取得简历','engine':'boss_sourcing','case_ids':[boss['id']]}})
    raw=manager.cases.load(boss['id']);raw['job']['snapshot']=None;manager.cases.save(raw)
    with pytest.raises(ValueError) as caught:web.Workbench._check_startable(manager,bt['id'])
    assert str(caught.value)=='请先绑定岗位并启用自动化'


def test_liepin_start_does_not_need_the_boss_environment_quick_test(manager,monkeypatch):
    # 本批裁定：猎聘任务照样走草案 → 验收 → 发布（assert_release_ready），但不要求会打开 BOSS 页面的环境快速测试 executor_current；BOSS 任务照旧要求。
    import cloakup.agent_workspace as aw
    manager.attention_monitor_future.cancel()
    monkeypatch.setattr(aw,'assert_release_ready',lambda m,tid:None)
    monkeypatch.setattr(manager,'latest_readiness',lambda:None)
    case=_liepin_case(manager);task=_liepin_definition(manager,[case['id']])
    manager.db.put('agent_release',task['id'],{'id':task['id'],'validation':'passed','version_id':'v'*32})  # 发布包不存在：岗位照旧按本机记录读取
    assert web.Workbench._check_startable(manager,task['id'])==([case['id']],[case['id']])
    boss=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=x');manager.cases.bind_job(boss,{'title':'招聘顾问','requirements':'招聘经历'})
    bt=manager.definitions.save({'config':{'name':'BOSS 寻访','website':'https://www.zhipin.com/','scenario':'候选人寻访与跟进','goal':'持续取得简历','engine':'boss_sourcing','case_ids':[boss['id']]}})
    manager.db.put('agent_release',bt['id'],{'id':bt['id'],'validation':'passed','version_id':'w'*32})
    with pytest.raises(ValueError,match='环境检查运行快速测试'):web.Workbench._check_startable(manager,bt['id'])


def test_same_job_name_on_two_platforms_does_not_block_start(manager,monkeypatch):
    # 同名岗位只在同一平台的执行器里分不清；BOSS 已有同名岗位在跑，不拦猎聘任务。
    manager.attention_monitor_future.cancel()
    monkeypatch.setattr('cloakup.agent_workspace.assert_release_ready',lambda m,tid:None)  # 12-01 3a 终审 C1：没有发布记录的猎聘任务不再放行；本用例不测发布门槛（另有用例）
    boss=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=x');manager.cases.bind_job(boss,{'title':'寻访顾问','requirements':'招聘经历'})
    manager.account_execution.set_task('boss-task',[boss['id']],'running',actor='admin',reason='start_or_resume')
    case=_liepin_case(manager,title='寻访顾问');task=_liepin_definition(manager,[case['id']])
    ids,all_ids=web.Workbench._check_startable(manager,task['id'])
    assert ids==[case['id']] and boss['id'] in all_ids


# A1：猎聘会话的登录、验证、风险提示与一闪提示检查走猎聘的访问检查，只停猎聘成员。
def _liepin_session(manager,monkeypatch,raw,url='https://h.liepin.com/im/showmsgnewpage',mode='liepin_autopilot',labels=('首页','沟通','找人','职位'),elements=None):
    from types import SimpleNamespace as NS
    from cloakup.browser import BrowserSession
    obs=NS(url=url,title='猎聘',elements=elements if elements is not None else [NS(label=t,tag='a',raw={}) for t in labels],raw=dict(raw),screenshot=None)
    async def observe(self,screenshot=True,text_limit=3500):return obs
    monkeypatch.setattr(BrowserSession,'observe',observe)
    job={'id':'d'*32,'events':[],'mode':mode,'params':{'platform':'liepin'} if mode in ('login','browser_open') else {},'account_runner':mode=='liepin_autopilot','status':'running','created':time.time()}
    manager.jobs[job['id']]=job
    session=web.WebSession(manager,job)
    return session,job


def _two_running_members(manager):
    manager.attention_monitor_future.cancel()
    manager.account_execution.set_task('boss-task',['case-b'],'running',actor='admin',reason='start_or_resume')
    manager.account_execution.set_task('lp-task',['case-l'],'running',actor='admin',reason='start_or_resume',env='liepin:default')


def test_liepin_observe_risk_notice_stops_only_liepin(manager,monkeypatch):
    from cloakup.access import PlatformRiskNotice
    _two_running_members(manager)
    session,job=_liepin_session(manager,monkeypatch,{'risk_notice':'操作过于频繁','risk_flash':None})
    with pytest.raises(PlatformRiskNotice):asyncio.run(session.observe(False))
    assert _member_by(manager,'lp-task')['status']=='paused' and _member_by(manager,'lp-task')['history'][-1]['reason']=='platform_risk_notice'
    assert _member_by(manager,'boss-task')['status']=='running' and job['platform_risk_notice']['text']=='操作过于频繁'
    # 硬风控：冷静期记在猎聘上，待办文字说人工登录猎聘；BOSS 不冷静。
    manager.platform_risk_stop(job,'外挂')
    assert manager.risk_cooldown(platform='liepin') and manager.risk_cooldown() is None
    job['status']='failed'


def test_liepin_observe_candidate_or_notice_text_is_not_a_risk(manager,monkeypatch):
    # 页面脚本已排除常驻公告与候选人区域：只有兜底提醒（risk_suspect），记在猎聘的键上，不暂停。
    _two_running_members(manager)
    session,job=_liepin_session(manager,monkeypatch,{'risk_notice':None,'risk_flash':None,'risk_suspect':'违规','unknown_dialog':None,'login_notice':False})
    asyncio.run(session.observe(False))
    assert _member_by(manager,'lp-task')['status']=='running' and manager.db.get('platform_risk_suspect','liepin')['phrase']=='违规'
    with pytest.raises(FileNotFoundError):manager.db.get('platform_risk_suspect','boss')
    job['status']='failed'


@pytest.mark.parametrize('raw,url,code',[({'login_notice':True},'https://h.liepin.com/im/showmsgnewpage','login_required'),
                                         ({},'https://passport.liepin.com/account/login','login_required'),
                                         ({'challenge':True},'https://h.liepin.com/im/showmsgnewpage','verification_required'),
                                         ({'unknown_dialog':'温馨提示'},'https://h.liepin.com/im/showmsgnewpage','unknown_dialog')])
def test_liepin_observe_login_loss_is_a_page_level_problem(manager,monkeypatch,raw,url,code):
    # 猎聘不在运行里等人登录：按页面级问题抛出，执行器停下、只暂停猎聘成员并记页面问题（系统在执行时段内只读复查后自动恢复）。
    from cloakup.sourcing import SourcingError
    session,job=_liepin_session(manager,monkeypatch,{'risk_notice':None,'risk_flash':None,**raw},url=url)
    with pytest.raises(SourcingError) as caught:asyncio.run(session.observe(False))
    assert caught.value.error_level=='page' and caught.value.error_code==code and '猎聘' in str(caught.value) and 'BOSS' not in str(caught.value)
    assert web.page_problem_of(caught.value)==code and web.error_needs_admin(caught.value)
    assert not job.get('access_wait') and job['status']=='running'
    job['status']='failed'


def test_new_task_without_a_member_record_uses_its_own_platform_for_the_cooldown(manager,liepin_adapter):
    # 11-29 审阅修复 B2：还没有成员记录的新任务原来一律按 BOSS：BOSS 冷静期里新建的猎聘任务被 BOSS 冷静期拒绝（文字还写“请人工登录 BOSS”），
    # 猎聘冷静期里新建的猎聘任务反而没被拦。现在没有成员记录时按任务自己的平台（任务配置的场景）；BOSS 任务、没有任务记录或平台不明的仍按 BOSS。
    from cloakup.access import note_hard_risk
    from cloakup.agent_workspace import StartBlocked
    manager.attention_monitor_future.cancel()
    manager.db.put('task','newlp',{'id':'newlp','config':{'engine':'liepin_sourcing','case_ids':['case-l']}})
    manager.db.put('task','newboss',{'id':'newboss','config':{'engine':'boss_sourcing','case_ids':['case-b']}})
    assert web.member_platform(manager,'newlp')=='liepin' and web.member_platform(manager,'newboss')=='boss'
    assert web.member_platform(manager,'no-such-task')=='boss'
    manager.db.put('task','odd',{'id':'odd','config':{'engine':'web','case_ids':[]}})
    assert web.member_platform(manager,'odd')=='boss'
    # 有成员记录的照旧按成员的环境；没有 environment_id 的旧成员记录按 BOSS。
    manager.account_execution.set_task('newlp2',['case-x'],'paused',actor='admin',reason='manual')
    manager.db.put('task','newlp2',{'id':'newlp2','config':{'engine':'liepin_sourcing','case_ids':['case-x']}})
    assert web.member_platform(manager,'newlp2')=='boss'
    legacy=_member_by(manager,'newlp2');legacy.pop('environment_id',None);manager.db.put('account_task','newlp2',legacy)
    assert web.member_platform(manager,'newlp2')=='boss'
    note_hard_risk(manager.db,'外挂')  # BOSS 冷静期
    assert web.task_cooldown(manager,'newboss') and web.task_cooldown(manager,'no-such-task') and web.task_cooldown(manager,'newlp') is None
    with pytest.raises(StartBlocked) as caught:manager.call(manager.start_account_task('newboss'))
    assert caught.value.code=='platform_risk_cooldown' and '人工登录 BOSS' in str(caught.value)
    try:manager.call(manager.start_account_task('newlp'))
    except Exception as exc:assert getattr(exc,'code',None)!='platform_risk_cooldown'
    assert '冷静期' not in (manager.resume_blocker('newlp') or '')
    note_hard_risk(manager.db,'外挂',platform='liepin')  # 猎聘冷静期：新建的猎聘任务按猎聘拒绝
    with pytest.raises(StartBlocked) as caught:manager.call(manager.start_account_task('newlp'))
    assert caught.value.code=='platform_risk_cooldown' and '人工登录 猎聘' in str(caught.value) and 'BOSS' not in str(caught.value)


def test_liepin_admin_session_flash_is_recorded_on_liepin(manager,monkeypatch):
    # 管理员的猎聘登录／打开浏览器会话读到一闪提示：交给 platform_risk_stop 记下，只停猎聘上运行中的执行器，不停管理员自己的会话。
    _two_running_members(manager)
    runner={'id':'a'*32,'events':[],'mode':'liepin_autopilot','account_runner':True,'status':'running','params':{},'created':time.time()-5};manager.jobs[runner['id']]=runner
    session,job=_liepin_session(manager,monkeypatch,{'risk_notice':None,'risk_flash':'操作过于频繁'},mode='login')
    asyncio.run(session.observe(False))
    assert runner['platform_risk_notice']['text']=='操作过于频繁' and _member_by(manager,'lp-task')['status']=='paused' and _member_by(manager,'boss-task')['status']=='running'
    assert not job.get('platform_risk_notice')
    runner['status']='failed';job['status']='failed'


def test_liepin_check_risk_flash_before_navigation(manager,monkeypatch):
    from cloakup.access import PlatformRiskNotice
    _two_running_members(manager)
    session,job=_liepin_session(manager,monkeypatch,{})
    async def flash():return '外挂'
    monkeypatch.setattr(session,'read_risk_flash',flash)
    with pytest.raises(PlatformRiskNotice):asyncio.run(session.check_risk_flash())
    assert _member_by(manager,'lp-task')['history'][-1]['reason']=='platform_risk_notice' and _member_by(manager,'boss-task')['status']=='running'
    assert manager.risk_cooldown(platform='liepin') and manager.risk_cooldown() is None
    job['status']='failed'


def test_liepin_texts_name_liepin(manager):
    # A4：冷静期说明、风险提示事件、启动拒绝都写猎聘；BOSS 原文不变。
    from cloakup.access import cooldown_text
    manager.attention_monitor_future.cancel()
    end=time.time()+86400
    assert cooldown_text(end).endswith('请人工登录 BOSS 处理消息') and cooldown_text(end,'猎聘').endswith('请人工登录 猎聘 处理消息')
    assert web.platform_cooldown_text(end)==cooldown_text(end) and web.platform_cooldown_text(end,'liepin')==cooldown_text(end,'猎聘')
    manager.account_execution.set_task('lp-task',['case-l'],'running',actor='admin',reason='start_or_resume',env='liepin:default')
    job=_liepin_job(manager);manager.platform_risk_stop(job,'外挂')
    message=job['events'][-1]['message']
    assert '人工登录 猎聘' in message and 'BOSS' not in message
    assert manager.resume_blocker('lp-task').endswith('请人工登录 猎聘 处理消息')
    job['status']='failed'


WRITE_PATHS={
    'accept_resume_request':lambda P:P.resume.accept_resume_request(None,{},None,{},{},{}),
    'consent.execute':lambda P:P.consent.execute(None,{},None,{},{},'accept_wechat'),
    'recommend.switch_job':lambda P:P.recommend.switch_job(None,'j','t'),  # 11-30 Task 5b：找人 open_list 改为只读实现，换用仍拒绝的写入占位
    'contact.run_first_contact':lambda P:P.contact.run_first_contact(None),
}  # 12-01 第 3a 批 Task 7：发送（chat.send_once）与要简历（requests.execute）已是真实现，换用仍拒绝的首聊占位


@pytest.mark.parametrize('path',sorted(WRITE_PATHS))
def test_real_liepin_write_path_pauses_only_liepin_with_a_todo(manager,monkeypatch,path):
    # A2／A3：执行器经真的猎聘适配走到写入入口：抛 PlatformWriteDisabled，猎聘成员按页面级暂停、不自动重启；
    # 待办说清发生了什么、做了什么、要不要人处理，标【猎聘】；BOSS 成员照常运行。
    from cloakup import sourcing_platform as sp
    c,_,starts=_runner(manager,monkeypatch)
    async def run(m,job,session):await WRITE_PATHS[path](sp.adapter_for(web.job_platform(job)))
    monkeypatch.setattr(web,'run_autopilot',run)
    lc=_liepin_case(manager)
    manager.account_execution.set_task('lp-task',[lc['id']],'running',actor='admin',reason='start_or_resume',env='liepin:default')
    async def scenario():
        jid=(await manager.create({'mode':'liepin_autopilot','params':{'case_id':lc['id'],'continuous':False}},internal=True))['id']
        manager.jobs[jid]['account_runner']=True
        await manager.tasks[jid]
        job=manager.jobs[jid]
        lp=_member_by(manager,'lp-task')
        assert lp['status']=='paused' and lp['history'][-1]['reason']=='executor_error:PlatformWriteDisabled' and not lp.get('auto_restart') and not lp.get('page_pause')
        assert job['restart_blocked'] and job['error_class']=={'level':'page','code':'platform_write_disabled'}
        assert _member_by(manager,'task')['status']=='running' and starts==[]
        todos=[t for t in manager.attention.reconcile(list(manager.jobs.values()),manager.cases.list()) if t['kind']=='execution' and t['status']=='pending']
        assert [t['run_id'] for t in todos]==[jid] and todos[0]['title']=='【猎聘】任务异常待处理'
        detail=todos[0]['detail']
        # 12-01 第 3a 批 Task 7 修正轮 1：猎聘已可写，仍拒绝的占位写明是本批未开放的哪类动作，不再说“只读接入”。
        assert '系统被调用了该平台没有开放的写入动作，已拦下、没有发出任何内容' in detail and '该任务已暂停' in detail and '只读接入' not in detail
        assert '需要管理员告知维护方核查后再继续' in detail and '猎聘本批未开放这项写入动作（首聊、接收附件简历或交换联系方式）' in detail and 'BOSS' not in detail
    manager.call(scenario())


def test_create_liepin_case_from_a_published_job(manager):
    # A9：从最近一次读到的猎聘职位给猎聘任务建岗位：沿用现有建岗位代码，岗位名取职位名，岗位明确记为猎聘（A8）；不读 JD、不调模型、不碰页面。
    import time as _t
    manager.attention_monitor_future.cancel()
    first=_liepin_case(manager,title='已有岗位',eid='11110000');task=_liepin_definition(manager,[first['id']])
    manager.db.put('boss_job_list','liepin',{'id':'liepin','read_at':_t.time(),'jobs':[{'encrypt_id':'12345678','title':'数据工程师','city':'上海','status':'正在发布','recommendable':True}]})
    result=manager.create_platform_case(task['id'],{'encrypt_id':'12345678'})
    case=manager.cases.load(result['case_id'])
    assert case['platform']=='liepin' and case['job']['label']=='数据工程师' and case['job']['snapshot'] is None and not case.get('platform_job')
    assert case['platform_source']['encrypt_id']=='12345678' and result['attached'] and result['job_label']=='数据工程师'
    assert manager.definitions.get(task['id'])['config']['case_ids']==[first['id'],case['id']]
    assert '绑定' in result['summary']
    # 同一职位不重复建；不在最近一次读取里的职位、BOSS 任务都拒绝。
    with pytest.raises(ValueError,match='已用这个职位建过岗位'):manager.create_platform_case(task['id'],{'encrypt_id':'12345678'})
    for bad in ({'encrypt_id':'99999999'},{},{'encrypt_id':12345678}):
        with pytest.raises(ValueError,match='最近一次读取'):manager.create_platform_case(task['id'],bad)
    boss=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=x');manager.cases.bind_job(boss,{'title':'招聘顾问','requirements':'招聘经历'})
    bt=manager.definitions.save({'config':{'name':'BOSS 寻访','website':'https://www.zhipin.com/','scenario':'候选人寻访与跟进','goal':'持续取得简历','engine':'boss_sourcing','case_ids':[boss['id']]}})
    with pytest.raises(ValueError,match='不从平台职位列表建岗位'):manager.create_platform_case(bt['id'],{'encrypt_id':'12345678'})


def test_create_liepin_case_attaches_even_with_a_stale_release(manager,liepin_readonly):
    # 修正轮 1（R1）：只读接入平台的任务不纳入验证后发布；即使库里留着早先自动建的发布记录，岗位也直接并入任务（attached 恒为 True）。
    # 12-01 第 3a 批 Task 7：真猎聘适配已可写、不再豁免，这里用 liepin_readonly 替身钉回只读，只测 R1 本身。
    import time as _t
    manager.attention_monitor_future.cancel()
    first=_liepin_case(manager,title='已有岗位',eid='11110000');task=_liepin_definition(manager,[first['id']])
    manager.db.put('agent_release',task['id'],{'id':task['id'],'validation':'legacy_unverified','version_id':'v'*32})
    manager.db.put('boss_job_list','liepin',{'id':'liepin','read_at':_t.time(),'jobs':[{'encrypt_id':'12345678','title':'数据工程师','status':'正在发布','recommendable':True}]})
    result=manager.create_platform_case(task['id'],{'encrypt_id':'12345678'})
    assert result['attached'] is True and '草案' not in result['summary'] and manager.cases.load(result['case_id'])['platform']=='liepin'
    assert manager.definitions.get(task['id'])['config']['case_ids']==[first['id'],result['case_id']]


def test_platform_case_route(manager,monkeypatch):
    # HTTP 入口：POST /api/tasks/<id>/platform-cases（带 X-Cloakup-Token）。
    # 12-01 第 3a 批 Task 7：猎聘不再豁免发布门槛：读 /api/state 后任务纳入验证后发布，新岗位建好但不直接并入任务（要在草案里加入并验收发布）。
    import time as _t
    import urllib.request
    manager.attention_monitor_future.cancel()
    first=_liepin_case(manager,title='已有岗位',eid='11110000');task=_liepin_definition(manager,[first['id']])
    manager.db.put('boss_job_list','liepin',{'id':'liepin','read_at':_t.time(),'jobs':[{'encrypt_id':'12345678','title':'数据工程师','status':'正在发布','recommendable':True}]})
    server=web.make_server(manager,0);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        base=f'http://127.0.0.1:{server.server_port}'
        token=json.loads(urllib.request.urlopen(base+'/api/state').read())['token']
        req=urllib.request.Request(base+f"/api/tasks/{task['id']}/platform-cases",data=json.dumps({'encrypt_id':'12345678'}).encode(),method='POST',headers={'Content-Type':'application/json','X-Cloakup-Token':token})
        body=json.loads(urllib.request.urlopen(req).read())
        assert manager.cases.load(body['case_id'])['job']['label']=='数据工程师' and manager.cases.load(body['case_id'])['platform']=='liepin'
        assert body['attached'] is False and '验证后发布' in body['summary'] and task['id'] in {r['id'] for r in manager.db.list('agent_release')}
        assert manager.definitions.get(task['id'])['config']['case_ids']==[first['id']]
    finally:
        server.shutdown();server.server_close()


def test_new_liepin_job_from_the_jobs_page_without_a_task(manager):
    # 11-30 上线现场：第一个猎聘任务保存不了（任务须至少 1 个岗位，猎聘岗位原来只能在已有任务里建，互相等）。管理员：新增岗位要能选猎聘来源。
    # 岗位页按平台从最近一次读到的职位建岗位，不要求先有任务；有本平台任务时照旧并入，没有就留着，建任务时选上。BOSS 不从这里建。
    import time as _t
    manager.attention_monitor_future.cancel()
    manager.db.put('boss_job_list','liepin',{'id':'liepin','read_at':_t.time(),'jobs':[{'encrypt_id':'12345678','title':'数据工程师','status':'正在发布','recommendable':True},{'encrypt_id':'87654321','title':'算法工程师','status':'正在发布','recommendable':True}]})
    result=manager.create_platform_case(None,{'platform':'liepin','encrypt_id':'12345678'})
    case=manager.cases.load(result['case_id'])
    assert case['platform']=='liepin' and case['job']['label']=='数据工程师' and case['platform_source']['encrypt_id']=='12345678'
    assert result['attached'] is False and '新建猎聘任务' in result['summary'] and manager.db.list('task')==[]
    with pytest.raises(ValueError,match='已用这个职位建过岗位'):manager.create_platform_case(None,{'platform':'liepin','encrypt_id':'12345678'})
    for bad in ({'platform':'boss','encrypt_id':'12345678'},{'platform':'nope','encrypt_id':'12345678'},{'encrypt_id':'12345678'}):
        with pytest.raises(ValueError,match='不从平台职位列表建岗位'):manager.create_platform_case(None,bad)
    # 建好的岗位可以直接保存进新的猎聘任务；已有猎聘任务时，从岗位页建的岗位并入它。
    task=_liepin_definition(manager,[case['id']])
    assert manager.definitions.get(task['id'])['config']['case_ids']==[case['id']]
    second=manager.create_platform_case(None,{'platform':'liepin','encrypt_id':'87654321'})
    assert second['attached'] is True and manager.definitions.get(task['id'])['config']['case_ids']==[case['id'],second['case_id']]


def test_platform_case_route_without_a_task(manager):
    # HTTP 入口：POST /api/platform-cases {platform, encrypt_id}（带 X-Cloakup-Token）。
    import time as _t
    import urllib.request
    manager.attention_monitor_future.cancel()
    manager.db.put('boss_job_list','liepin',{'id':'liepin','read_at':_t.time(),'jobs':[{'encrypt_id':'12345678','title':'数据工程师','status':'正在发布','recommendable':True}]})
    server=web.make_server(manager,0);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        base=f'http://127.0.0.1:{server.server_port}'
        token=json.loads(urllib.request.urlopen(base+'/api/state').read())['token']
        req=urllib.request.Request(base+'/api/platform-cases',data=json.dumps({'platform':'liepin','encrypt_id':'12345678'}).encode(),method='POST',headers={'Content-Type':'application/json','X-Cloakup-Token':token})
        body=json.loads(urllib.request.urlopen(req).read())
        assert manager.cases.load(body['case_id'])['platform']=='liepin' and body['attached'] is False
    finally:
        server.shutdown();server.server_close()


# ---- Task 9a 修正轮 1 ----
def _page_paused(manager,tid,case_id,env=None):
    item=manager.account_execution.set_task(tid,[case_id],'paused',actor='system',reason='executor_error:SourcingError',**({'env':env} if env else {}))
    item['page_pause']={'reason':'login_required','at':item['history'][-1]['at'],'run_id':'r'*32};manager.account_execution.db.put('account_task',tid,item)


def test_liepin_page_problem_pause_is_rechecked_and_resumed_by_the_workbench(manager,monkeypatch):
    # Important #1：执行器因猎聘登录失效停下后没有执行器在运行：workbench 看护按平台用猎聘自己的会话和运行记录只读复查；
    # 没处理好就继续暂停，处理好后按 page_recovered 恢复（第一轮只读）。BOSS 的复查照旧用 BOSS 会话，猎聘执行器在跑也不挡 BOSS。
    from types import SimpleNamespace as NS
    from cloakup import autopilot
    manager.attention_monitor_future.cancel()
    monkeypatch.setattr('cloakup.agent_workspace.assert_release_ready',lambda m,tid:None)  # 12-01 3a 终审 C1：没有发布记录的猎聘任务不再放行；本用例不测发布门槛（另有用例）
    async def idle(job,recipe):pass
    monkeypatch.setattr(manager,'execute',idle)
    monkeypatch.setattr(autopilot,'_page_check_delay',lambda:0)
    import cloakup.task_policy as tp
    monkeypatch.setattr(tp,'boss_window_status',lambda schedule,now=None:{'allowed':True,'next_at':None,'reason':''})
    lc=_liepin_case(manager);lt=_liepin_definition(manager,[lc['id']])
    bc=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=x');manager.cases.bind_job(bc,{'title':'招聘顾问','requirements':'招聘经历'})
    manager.cases.set_autonomy(manager.cases.load(bc['id']),True,source='explicit user authorization')
    bt=manager.definitions.save({'config':{'name':'BOSS 寻访','website':'https://www.zhipin.com/','scenario':'候选人寻访与跟进','goal':'持续取得简历','engine':'boss_sourcing','case_ids':[bc['id']]}})
    _page_paused(manager,lt['id'],lc['id'],env='liepin:default');_page_paused(manager,bt['id'],bc['id'])
    for mode in ('liepin_autopilot','boss_autopilot'):
        rid=uuid.uuid4().hex;manager.jobs[rid]={'id':rid,'events':[],'mode':mode,'account_runner':True,'status':'failed','params':{},'created':time.time()-60}
    class Fake:
        def __init__(self,platform):self.platform=platform
        async def close(self):pass
    lp_session,boss_session=Fake('liepin'),Fake('boss')
    manager.sessions['liepin']=lp_session;manager.sessions['boss']=boss_session
    monkeypatch.setattr(manager,'browser_alive',lambda s:s in (lp_session,boss_session))
    seen=[];state={'liepin':'login_required'}
    async def guard(session):seen.append(session.platform);return state.get(session.platform,'login_required')
    monkeypatch.setattr(autopilot,'_chat_guard',guard)
    manager.call(manager.watch_page_problems())
    assert sorted(seen)==['boss','liepin'] and _member_by(manager,lt['id'])['status']=='paused' and _member_by(manager,bt['id'])['status']=='paused'
    state['liepin']=None;seen.clear()
    manager.call(manager.watch_page_problems())
    lp=_member_by(manager,lt['id'])
    assert lp['status']=='running' and lp['history'][-1]['reason']=='page_recovered' and lp['history'][-1]['actor']=='system'
    runner=next(j for j in manager.jobs.values() if j['mode']=='liepin_autopilot' and j['status']=='queued')
    assert runner['restart_readonly']==[lc['id']] and runner['restart_readonly_reasons']=={lc['id']:'page_recovered'}
    assert 'boss' in seen and _member_by(manager,bt['id'])['status']=='paused'
    # 猎聘执行器在跑：BOSS 的复查不受影响，猎聘的交给它自己的执行器在安全点做。
    seen.clear();manager.call(manager.watch_page_problems())
    assert seen==['boss']
    runner['status']='failed'


def test_readonly_platform_task_starts_end_to_end_without_release_governance(manager,monkeypatch,liepin_readonly):
    # 12-01 第 3a 批 Task 7：真猎聘适配已可写、不再豁免（见 test_writable_liepin_task_start_needs_a_validated_release），这里用 liepin_readonly 替身钉回只读测 R1。
    # R1：只读接入平台（writes_enabled=False）的任务本批不纳入验证后发布：不自动建 legacy 发布，assert_release_ready 不拦，
    # 用 A9 建岗位直接并入任务，启动走到 liepin_autopilot 执行器（不打补丁绕过发布检查）；每次启动记一条 release_gate_exempt 日志。
    import time as _t
    logs=[];monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
    manager.attention_monitor_future.cancel()
    async def idle(job,recipe):pass
    monkeypatch.setattr(manager,'execute',idle)
    first=_liepin_case(manager,title='已有岗位',eid='11110000')
    task=manager.call(manager.save_definition({'config':{'name':'猎聘寻访','website':'https://h.liepin.com/','scenario':'候选人寻访与跟进','goal':'持续取得简历','engine':'liepin_sourcing','case_ids':[first['id']]}}))
    manager._snapshot_now()  # 读状态会给寻访任务建发布，只读平台的不建
    assert task['id'] not in {r['id'] for r in manager.db.list('agent_release')}
    manager.db.put('boss_job_list','liepin',{'id':'liepin','read_at':_t.time(),'jobs':[{'encrypt_id':'12345678','title':'数据工程师','status':'正在发布','recommendable':True}]})
    created=manager.create_platform_case(task['id'],{'encrypt_id':'12345678'})
    assert created['attached'] is True and '草案' not in created['summary']
    case=manager.cases.load(created['case_id']);case['platform_job']={'platform':'liepin','encrypt_id':'12345678','title':'数据工程师'};manager.cases.save(case)
    manager.cases.set_autonomy(manager.cases.load(case['id']),True,source='explicit user authorization')
    from cloakup.agent_workspace import assert_release_ready
    assert assert_release_ready(manager,task['id']) is None
    result=manager.call(manager.create({'mode':'automation_task','task_id':task['id'],'params':{'account_managed':True}}))
    run=manager.jobs[result['id']]
    assert run['mode']=='liepin_autopilot' and result['environment_id']=='liepin:default'
    member=_member_by(manager,task['id'])
    assert member['status']=='running' and member['case_ids']==[first['id'],case['id']] and not member.get('release_id')
    assert manager.account_execution.availability(case['id'],env='liepin:default').get('state') not in ('release_changed','job_not_validated')
    exempt=[f for c,f in logs if f.get('type')=='release_gate_exempt']
    assert exempt==[{'type':'release_gate_exempt','task_id':task['id'],'platform':'liepin','actor':'admin','reason':'readonly_platform'}]
    run['status']='failed'


def test_state_exposes_platform_write_and_first_contact_flags(manager):
    # 12-01 第 3a 批 Task 7 修正轮 1：页面不再写死“猎聘只读”，按 /api/state 的 platforms 显示：BOSS 可写可首聊，猎聘可写不首聊；只读替身时两项都是 False。
    manager.attention_monitor_future.cancel()
    flags=manager._snapshot_now()['platforms']
    # 12-02 第 3b 批 Task 7：有级别表的平台另带当前首聊级别；12-03 起 BOSS 也有（第 1 级每天 8，任务最多填 20）。
    # Task 8：猎聘放开首聊，另标首聊人工阶段（first_contact_manual），并给出任务每日首聊总额能填的最大值（级别表最高一级，50）。
    assert flags=={'boss':{'label':flags['boss']['label'],'writes_enabled':True,'outreach_enabled':True,'outreach_level':{'level':1,'locked':False,'daily':8},'daily_limit_max':20},
                   'liepin':{'label':'猎聘','writes_enabled':True,'outreach_enabled':True,'first_contact_manual':True,'outreach_level':{'level':1,'locked':False,'daily':5},'daily_limit_max':50}}
    assert web.platform_flags()['liepin']=={'label':'猎聘','writes_enabled':True,'outreach_enabled':True,'first_contact_manual':True}


def test_state_platform_flags_follow_the_adapter(manager,liepin_readonly):
    manager.attention_monitor_future.cancel()
    assert web.platform_flags()['liepin']=={'label':'猎聘','writes_enabled':False,'outreach_enabled':False}


def test_writable_liepin_task_start_needs_a_validated_release(manager,monkeypatch):
    # 12-01 第 3a 批 Task 7（设计 5.8）：猎聘打开写入后 R1 豁免去掉：保存任务即纳入验证后发布（legacy_unverified），没通过完整隔离验收就拒绝启动，
    # 启动不再记 release_gate_exempt；直接改配置同样被发布锁拦下。
    from cloakup.agent_workspace import StartBlocked
    logs=[];monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
    manager.attention_monitor_future.cancel()
    lt=manager.call(manager.save_definition({'config':{'name':'猎聘寻访','website':'https://h.liepin.com/','scenario':'候选人寻访与跟进','goal':'持续取得简历','engine':'liepin_sourcing','case_ids':[_liepin_case(manager)['id']]}}))
    assert manager.db.get('agent_release',lt['id'])['validation']=='legacy_unverified'
    with pytest.raises(StartBlocked) as caught:manager.call(manager.start_account_task(lt['id']))
    assert caught.value.code=='release_not_validated' and not any(f.get('type')=='release_gate_exempt' for c,f in logs)
    assert not any(m['id']==lt['id'] and m['status']=='running' for m in manager.account_execution.members())
    with pytest.raises(ValueError,match='已启用验证后发布'):manager.definitions.save({'expected_revision':lt['revision'],'config':lt['config']},lt['id'])


def test_boss_task_still_needs_a_validated_release(manager,monkeypatch):
    # R1：BOSS 的发布门槛一点不变：读状态后自动纳入（legacy_unverified），没通过完整隔离验收就拒绝启动。
    from cloakup.agent_workspace import StartBlocked
    manager.attention_monitor_future.cancel()
    boss=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=x');manager.cases.bind_job(boss,{'title':'招聘顾问','requirements':'招聘经历'})
    manager.cases.set_autonomy(manager.cases.load(boss['id']),True,source='explicit user authorization')
    bt=manager.call(manager.save_definition({'config':{'name':'BOSS 寻访','website':'https://www.zhipin.com/','scenario':'候选人寻访与跟进','goal':'持续取得简历','engine':'boss_sourcing','case_ids':[boss['id']]}}))
    assert manager.db.get('agent_release',bt['id'])['validation']=='legacy_unverified'
    with pytest.raises(StartBlocked) as caught:manager.call(manager.start_account_task(bt['id']))
    assert caught.value.code=='release_not_validated'
    with pytest.raises(ValueError,match='已启用验证后发布'):manager.definitions.save({'expected_revision':bt['revision'],'config':bt['config']},bt['id'])
    # 11-29 猎聘第 2 批终审 Minor 7：已发布的 BOSS 任务改存成猎聘任务也绕不过发布锁（新旧配置都豁免才放行）。
    with pytest.raises(ValueError,match='已启用验证后发布'):
        manager.definitions.save({'expected_revision':bt['revision'],'config':{**bt['config'],'engine':'liepin_sourcing','website':'https://h.liepin.com/','case_ids':[_liepin_case(manager)['id']]}},bt['id'])
    assert manager.definitions.get(bt['id'])['config']['engine']=='boss_sourcing'


def test_liepin_errand_mode_belongs_to_liepin():
    # 11-29 Task 9b 裁定 R3：直接运行的猎聘代办（liepin_errand）是猎聘的运行：用猎聘的浏览器资料、会话与账号级闸。
    assert web.job_platform({'mode':'liepin_errand','params':{}})=='liepin' and web.job_platform({'mode':'boss_errand','params':{}})=='boss'


def test_first_liepin_job_list_is_read_by_a_direct_errand_without_a_runner(manager,monkeypatch):
    # 11-29 Task 9b 裁定 R3：首次接入的死结——猎聘的读职位、绑定只能由猎聘执行器做，而启动猎聘任务要求岗位已绑定职位。
    # 没有猎聘执行器时，登记读取直接起一次 liepin_errand：只做猎聘的读取类代办，用猎聘的会话；BOSS 的代办不碰，写入类代办不做。
    import time as _t
    from types import SimpleNamespace
    from cloakup import browser_errands, liepin_jobs
    manager.attention_monitor_future.cancel()
    sessions=[]
    class Session:
        def __init__(self,m,job):self.platform=web.job_platform(job);self.page=SimpleNamespace(url='about:blank',frames=[]);self.context=None;sessions.append(self)
        async def start(self):pass
        async def navigate(self,url):self.page.url=url
        async def close(self):pass
    reads=[]
    async def read_published(session):
        reads.append(session.platform)
        return {'jobs':[{'encrypt_id':'12345678','title':'数据工程师','city':'上海','detail':'上海','status':'正在发布','status_text':'正在发布','recommendable':True,'option_text':None}],'read_at':_t.time(),'truncated':False,'option_count':1,'row_count':1,'total_rows':1}
    async def chat_blocker(session):return None
    monkeypatch.setattr(web,'WebSession',Session);monkeypatch.setattr(liepin_jobs,'read_published',read_published);monkeypatch.setattr(liepin_jobs,'chat_blocker',chat_blocker)
    monkeypatch.setattr(manager,'run_blocker',lambda mode,*,internal=False,platform='boss':None)
    boss=browser_errands._new(manager,'job_list')
    write=browser_errands._new(manager,'job_greeting',platform='liepin')
    record=manager.call(browser_errands.request_refresh(manager,{'platform':'liepin'}))
    async def idle():
        while manager.busy('liepin'):await asyncio.sleep(0.01)
    manager.call(idle())
    runs=list(manager.jobs.values())
    assert [r['mode'] for r in runs]==['liepin_errand'] and runs[0]['status']=='succeeded',[(r['mode'],r['status'],r.get('error')) for r in runs]
    assert reads==['liepin'] and [s.platform for s in sessions]==['liepin']
    assert manager.db.get(browser_errands.KIND,record['id'])['status']=='done' and browser_errands.latest(manager.db,'liepin')['jobs'][0]['encrypt_id']=='12345678'
    assert manager.db.get(browser_errands.KIND,boss['id'])['status']=='pending' and manager.db.get(browser_errands.KIND,write['id'])['status']=='pending'


def test_liepin_errand_refused_outside_the_window_leaves_the_request_pending(manager,monkeypatch):
    # 11-29 Task 9b 裁定 R3：账号级闸（时段、冷静期、休息、页面预算）拦下时不起运行、不碰页面；记录保持排队，写明原因给界面看。
    from cloakup import browser_errands, task_policy
    manager.attention_monitor_future.cancel()
    # 12-06 管理员：岗位维护不受执行时段限制，这里改用执行器休息（同样是账号级闸）核对“拦下时保持排队并写明原因”。
    import cloakup.account_execution as ae
    from cloakup.liepin_adapter import LIEPIN
    monkeypatch.setattr(task_policy,'liepin_window_status',lambda schedule,now=None:{'allowed':False,'reason':task_policy.LIEPIN_WINDOW_REASON,'next_at':None})
    manager.db.put(ae.DUTY,LIEPIN.environment_id,{'id':LIEPIN.environment_id,'work_started_at':None,'last_active_at':time.time(),'rest_until':time.time()+600})
    record=manager.call(browser_errands.request_refresh(manager,{'platform':'liepin'}))
    assert not manager.jobs and record['status']=='pending' and '没有在 猎聘 上执行' in record['waiting']['reason']
    with pytest.raises(ValueError,match='没有在 猎聘 上执行'):manager.call(manager.create({'mode':'liepin_errand','params':{}}))
    view=browser_errands.view(manager,platform='liepin')
    assert view['pending'][0]['id']==record['id'] and '休息' in view['pending'][0]['waiting']


def test_state_carries_only_recent_audit_and_audit_loads_per_candidate(manager):
    # 11-30 工作台刷新慢：/api/state 每 2.5 秒一次、线上 33MB，其中 23MB 是各岗位完整审计记录（单岗位 7325 条、14MB）。
    # 状态里每个岗位只带最近 100 条，加上最近 12 条决策（“持续决策”面板用），另给总条数；完整记录仍在库里，
    # 候选人的“执行依据”按候选人从 GET /api/cases/<id>/audit?candidate_id= 取，审计页导出照旧。
    manager.attention_monitor_future.cancel()
    case=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=x')
    full=manager.cases.load(case['id'])
    full['audit']=[{'kind':'harness_decision','at':i,'candidate_id':'p1','details':{}} for i in range(20)]+[{'kind':'conversation_visit','at':100+i,'candidate_id':'p2' if i%2 else 'p1','details':{}} for i in range(300)]
    manager.cases.save(full)
    view=next(c for c in manager.call(manager.snapshot())['cases'] if c['id']==case['id'])
    ats=[a['at'] for a in view['audit']]
    assert view['audit_total']==320 and len(view['audit'])==112
    assert ats==sorted(ats) and ats[-100:]==list(range(300,400)) and ats[:12]==list(range(8,20))
    assert len(manager.cases.audit_entries(case['id']))==320
    server=web.make_server(manager,0);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        base=f'http://127.0.0.1:{server.server_port}'
        body=json.loads(urllib.request.urlopen(base+f"/api/cases/{case['id']}/audit?candidate_id=p2").read())
        assert body['candidate_id']=='p2' and len(body['audit'])==150 and all(a['candidate_id']=='p2' for a in body['audit'])
        whole=json.loads(urllib.request.urlopen(base+f"/api/cases/{case['id']}/audit").read())
        assert len(whole['audit'])==320
    finally:
        server.shutdown();server.server_close()


def test_snapshot_reads_jobs_from_the_database_once(manager,monkeypatch):
    # 11-30 工作台刷新慢：一次状态快照读了两遍全部岗位（线上一遍约 0.7 秒）。只读一遍，待办推导用深拷贝，输出内容不变。
    from cloakup.sourcing import CaseStore
    manager.attention_monitor_future.cancel()
    case=manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=x')
    before=manager.call(manager.snapshot())['cases']
    calls=[];orig=CaseStore.list
    monkeypatch.setattr(CaseStore,'list',lambda self,*a,**k:calls.append(1) or orig(self,*a,**k))
    manager._snapshot_task=None
    after=manager.call(manager.snapshot())['cases']
    assert len(calls)==1 and [c['id'] for c in after]==[case['id']] and after==before


def test_state_runs_carry_only_recent_events(manager):
    # 11-30 工作台刷新慢：运行记录的事件占了 1.4MB（执行器一次运行上百条）。状态里每条运行只带最近 STATE_RUN_EVENTS 条事件和总数，
    # 运行详情页按总数显示条数；完整事件仍在运行记录里，“导出完整记录”（/api/runs/<id>/trace）照旧。
    manager.attention_monitor_future.cancel()
    manager.jobs['r'*32]={'id':'r'*32,'mode':'boss_autopilot','status':'succeeded','created':1,'params':{},'events':[{'at':i,'kind':'step','message':str(i)} for i in range(500)]}
    run=next(r for r in manager.call(manager.snapshot())['runs'] if r['id']=='r'*32)
    assert run['events_total']==500 and [e['at'] for e in run['events']]==list(range(500-web.STATE_RUN_EVENTS,500))
    assert len(manager.jobs['r'*32]['events'])==500


def test_platform_probe_route(manager):
    # 11-30 猎聘外联演练 Task 1：POST /api/platform-probe（带 X-Cloakup-Token）只读采集管理员手动打开的猎聘页面结构，写到 analysis/liepin-pages-*.json；
    # 猎聘任务在运行时返回 409 和中文原因，不读页面。
    import urllib.error
    import urllib.request
    from types import SimpleNamespace as NS
    manager.attention_monitor_future.cancel()
    reads=[]
    async def evaluate(expr):
        reads.append(expr)
        return 1 if expr=='1' else {'skeleton':[{'d':0,'tag':'body','cls':[],'data':[],'n':0}],'vocab':['立即沟通'],'link_paths':['/im/showmsgnewpage']}
    page=NS(url='https://h.liepin.com/im/showmsgnewpage?x=1',_stealth_world=NS(evaluate=evaluate),is_closed=lambda:False)
    async def close():pass
    manager.sessions['liepin']=NS(page=page,context=NS(pages=[page]),close=close)
    case=_liepin_case(manager);task=_liepin_definition(manager,[case['id']])
    manager.account_execution.set_task(task['id'],[case['id']],'running',env='liepin:default')
    server=web.make_server(manager,0);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        base=f'http://127.0.0.1:{server.server_port}'
        token=json.loads(urllib.request.urlopen(base+'/api/state').read())['token']
        def post(headers):
            req=urllib.request.Request(base+'/api/platform-probe',data=b'{}',method='POST',headers={'Content-Type':'application/json',**headers})
            try:return 200,json.loads(urllib.request.urlopen(req).read())
            except urllib.error.HTTPError as exc:return exc.code,json.loads(exc.read())
        assert post({})[0]==403
        code,body=post({'X-Cloakup-Token':token})
        assert code==409 and '暂停' in body['error'] and reads==[]
        manager.account_execution.set_task(task['id'],[case['id']],'paused',actor='admin',reason='admin_pause')
        code,body=post({'X-Cloakup-Token':token})
        assert code==200 and body['file'].startswith('analysis/liepin-pages-') and body['tabs']==[{'path':'/im/showmsgnewpage','title_kind':'chat','nodes':1,'truncated':False,'vocab':['立即沟通']}]
        saved=json.loads((manager.root/body['file']).read_text(encoding='utf-8'))
        assert saved['tabs'][0]['link_paths']==['/im/showmsgnewpage']
    finally:
        server.shutdown();server.server_close()


def test_platform_probe_route_reports_in_call_conflict_and_unreadable_tabs(manager,monkeypatch):
    # 11-30 Task 1 审阅修正：入口检查通过后、读页面前任务又跑起来（ProbeUnavailable）→ 409；猎聘页都读不出来 → 400，说明有几页读不到、稍等再试。
    import urllib.error
    import urllib.request
    from types import SimpleNamespace as NS
    from cloakup import liepin_probe as lp
    manager.attention_monitor_future.cancel()
    async def close():pass
    page=NS(url='https://h.liepin.com/im/showmsgnewpage',is_closed=lambda:False)  # 没有隔离环境：读不出来
    manager.sessions['liepin']=NS(page=page,context=NS(pages=[page]),close=close)
    # 第 1 次请求：入口检查通过（第 1 次调用），读页面前再查（第 2 次调用）时任务已在运行；之后都通过。
    answers=[None,'猎聘任务正在运行，请先暂停或停止猎聘任务再采集页面结构']
    monkeypatch.setattr(lp,'blocker',lambda m:answers.pop(0) if answers else None)
    server=web.make_server(manager,0);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        base=f'http://127.0.0.1:{server.server_port}'
        token=json.loads(urllib.request.urlopen(base+'/api/state').read())['token']
        def post():
            req=urllib.request.Request(base+'/api/platform-probe',data=b'{}',method='POST',headers={'Content-Type':'application/json','X-Cloakup-Token':token})
            try:return 200,json.loads(urllib.request.urlopen(req).read())
            except urllib.error.HTTPError as exc:return exc.code,json.loads(exc.read())
        code,body=post()
        assert code==409 and '暂停' in body['error']
        code,body=post()
        assert code==400 and '1 个' in body['error'] and '稍等' in body['error']
        assert not (manager.root/'analysis').exists() or not list((manager.root/'analysis').glob('liepin-pages-*'))
    finally:
        server.shutdown();server.server_close()


def test_liepin_must_haves_save_applies_directly_and_clears_jd_drafts(manager,liepin_readonly):
    # 12-01 第 3a 批 Task 7：真猎聘适配已可写、必须项改走本岗位隔离验收；这里用 liepin_readonly 替身钉回只读，只测只读期的直接生效。
    # 11-30 猎聘外联演练 Task 4：猎聘任务本批不过发布门槛（没有版本工作空间），原来保存必须项报“没有版本工作空间”。
    # 只读接入的任务保存必须项不验收、直接生效（执行器在跑时排到它的安全点），生效后清空 JD 必须项草稿。
    from cloakup import job_changes as jc
    manager.attention_monitor_future.cancel()
    task=_liepin_task(manager);cid=task['config']['case_ids'][0]
    case=manager.cases.load(cid);case['job_sourcing']={'greeting':'您好','outreach_terms':[],'recommend_filters':[],'must_haves':[],'must_have_drafts':[{'id':'mh_d1','text':'本科及以上学历','source':'jd','note':'','added_at':1.0}]};manager.cases.save(case)
    record=jc.request(manager,task['id'],{'action':'must_haves','case_id':cid,'must_haves':[{'id':'mh_d1','text':'本科及以上学历','source':'jd','note':'','added_at':1.0}]})
    case=manager.cases.load(cid)
    assert record['status']=='applied' and [v['text'] for v in case['job_sourcing']['must_haves']]==['本科及以上学历']
    assert 'must_have_drafts' not in case['job_sourcing'] and case['job_sourcing']['greeting']=='您好'
    with pytest.raises(ValueError,match='岗位不在任务中'):jc.request(manager,task['id'],{'action':'must_haves','case_id':'nope','must_haves':[]})
    with pytest.raises(ValueError,match='没有版本工作空间'):jc.request(manager,task['id'],{'action':'withdraw','case_id':cid})  # 其他岗位变更照旧不开放
    # 猎聘执行器在跑：排队到它的安全点生效。
    manager.busy=lambda platform=None:{'id':'lp-run'} if platform in (None,'liepin') else None
    record=jc.request(manager,task['id'],{'action':'must_haves','case_id':cid,'must_haves':[]})
    assert record['status']=='pending' and manager.cases.load(cid)['job_sourcing']['must_haves']
    [applied]=jc.apply_pending(manager,platform='liepin')
    assert applied['status']=='applied' and manager.cases.load(cid)['job_sourcing']['must_haves']==[]



def test_liepin_exempt_must_haves_fail_when_task_or_membership_changed_before_apply(manager,liepin_readonly):
    # 12-01 第 3a 批 Task 7：同上，钉回只读测豁免期的失败分支。
    # 11-30 Task 4 fix round 1 Minor 2/3：排队到安全点期间任务不再豁免发布门槛、或岗位已移出任务：这一条按失败记，不写岗位。
    from cloakup import job_changes as jc
    manager.attention_monitor_future.cancel()
    task=_liepin_task(manager);cid=task['config']['case_ids'][0]
    manager.busy=lambda platform=None:{'id':'lp-run'} if platform in (None,'liepin') else None
    record=jc.request(manager,task['id'],{'action':'must_haves','case_id':cid,'must_haves':[{'text':'本科及以上学历','source':'jd'}]})
    definition=manager.db.get('task',task['id']);definition['config']['case_ids']=[];manager.db.put('task',task['id'],definition)
    assert jc.apply_pending(manager,platform='liepin')==[]
    failed=manager.db.get(jc.KIND,record['id'])
    assert failed['status']=='failed' and '不在任务中' in failed['error'] and not (manager.cases.load(cid).get('job_sourcing') or {}).get('must_haves')
    definition['config']['case_ids']=[cid];manager.db.put('task',task['id'],definition)
    record=jc.request(manager,task['id'],{'action':'must_haves','case_id':cid,'must_haves':[{'text':'本科及以上学历','source':'jd'}]})
    import cloakup.agent_workspace as aw
    real=aw.task_release_exempt
    try:
        aw.task_release_exempt=lambda db,tid:False
        assert jc.apply_pending(manager,platform='liepin')==[]
    finally:aw.task_release_exempt=real
    failed=manager.db.get(jc.KIND,record['id'])
    assert failed['status']=='failed' and '发布' in failed['error'] and not (manager.cases.load(cid).get('job_sourcing') or {}).get('must_haves')


def test_platform_case_rehearsal_route_queues_for_the_executor(manager):
    # 11-30 猎聘外联演练 Task 6：POST /api/platform-cases/<岗位>/rehearsal（带 X-Cloakup-Token）排一条演练代办；没有猎聘执行器时保持排队并写明原因。
    manager.attention_monitor_future.cancel()
    case=_liepin_case(manager)
    server=web.make_server(manager,0);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        base=f'http://127.0.0.1:{server.server_port}'
        token=json.loads(urllib.request.urlopen(base+'/api/state').read())['token']
        req=urllib.request.Request(base+f"/api/platform-cases/{case['id']}/rehearsal",data=b'{}',method='POST',headers={'Content-Type':'application/json','X-Cloakup-Token':token})
        body=json.loads(urllib.request.urlopen(req).read())
        assert body['errand']['kind']=='outreach_rehearsal' and body['errand']['status']=='pending' and '执行器没有在运行' in body['errand']['waiting']['reason']
        assert manager.jobs=={} or all(j.get('mode')!='liepin_errand' for j in manager.jobs.values())
    finally:
        server.shutdown();server.server_close()


def test_rehearsal_results_route_returns_recent_batches(manager):
    # 11-30 猎聘外联演练 Task 7：岗位页“首聊演练”区按岗位取最近 10 批 outreach_rehearsal 审计（状态快照只带最近的审计，不另加）。
    # 每位候选人只给编号（按岗位候选人顺序），不带姓名；排队中的演练代办一并返回，页面据此显示“排队中”。
    from cloakup import browser_errands
    manager.attention_monitor_future.cancel()
    case=_liepin_case(manager)
    full=manager.cases.load(case['id'])
    full['candidates']={k:{'id':k,'profile':{'display_name':n},'outbox':[],'status':'new'} for k,n in (('a1','张三'),('a2','李四'))}
    manager.cases.save(full)
    for i in range(12):
        manager.cases.audit(manager.cases.load(case['id']),'outreach_rehearsal',at=100+i,record_id=f'r{i}',searches=[{'conditions':{'keywords':{'mode':'all','words':['x']}},'total':30,'skipped':[]}],
                            people=[{'candidate_id':'a2','card_outcome':'已打开详情','screening':None,'decision':'contact','reason':'r'}],greetings={'selected':'你好','by_job':None},greeting_note='将用选中的通用打招呼语：你好',budget={'actions':5,'navigations':2},ended='完成')
        manager.cases.audit(manager.cases.load(case['id']),'conversation_visit',candidate_id='a1')
    record=manager.call(browser_errands.request_rehearsal(manager,{'case_id':case['id']}))
    server=web.make_server(manager,0);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        base=f'http://127.0.0.1:{server.server_port}'
        body=json.loads(urllib.request.urlopen(base+f"/api/cases/{case['id']}/rehearsals").read())
        assert body['case_id']==case['id'] and [r['details']['record_id'] for r in body['rehearsals']]==[f'r{i}' for i in range(11,1,-1)]
        person=body['rehearsals'][0]['details']['people'][0]
        assert person['number']==2 and '李四' not in json.dumps(body,ensure_ascii=False) and '张三' not in json.dumps(body,ensure_ascii=False)
        assert [e['id'] for e in body['pending']]==[record['id']] and '执行器没有在运行' in body['pending'][0]['waiting']
        assert all('number' not in p for a in manager.cases.audit_entries(case['id']) for p in a['details'].get('people') or [])  # 编号只在返回里加，不改库里的审计
    finally:
        server.shutdown();server.server_close()


def test_liepin_task_saved_while_readonly_cannot_start_writing_without_a_release(manager,monkeypatch,liepin_readonly):
    # 12-01 3a 终审 C1：只读期间（R1）保存的猎聘任务没有发布记录；打开写入后服务重启，重启恢复（actor=system）在任何人读状态（catalog 建发布）之前
    # 就恢复了它，assert_release_ready 因为没有发布记录直接放行，set_task 不记 release_id，执行器之后永不核对发布与验收。现在：没有发布记录的非豁免猎聘任务
    # 当场纳入验证后发布（legacy_unverified）并以 release_not_validated 拒绝；已在跑、没绑定发布版本的成员按 release_changed 不放行。
    from cloakup import sourcing_platform as sp
    from cloakup.liepin_adapter import LIEPIN
    from cloakup.agent_workspace import StartBlocked
    manager.attention_monitor_future.cancel()
    async def idle(job,recipe):pass
    monkeypatch.setattr(manager,'execute',idle)
    case=_liepin_case(manager)
    task=manager.call(manager.save_definition({'config':{'name':'猎聘寻访','website':'https://h.liepin.com/','scenario':'候选人寻访与跟进','goal':'持续取得简历','engine':'liepin_sourcing','case_ids':[case['id']]}}))
    assert task['id'] not in {r['id'] for r in manager.db.list('agent_release')}
    manager.account_execution.set_task(task['id'],[case['id']],'running',actor='admin',env='liepin:default')  # 只读期间在跑，没有 release_id
    monkeypatch.setitem(sp._ADAPTERS,'liepin',LIEPIN)  # 打开写入（真适配）
    state=manager.account_execution.availability(case['id'],env='liepin:default',budget=False)
    assert state['allowed'] is False and state['state']=='release_changed'
    with pytest.raises(StartBlocked) as caught:manager.call(manager.start_account_task(task['id'],actor='system',reason='service_restart'))
    assert caught.value.code=='release_not_validated'
    assert manager.db.get('agent_release',task['id'])['validation']=='legacy_unverified'


def test_liepin_exempt_must_haves_queued_before_writes_open_fail_after_deploy(manager,monkeypatch,liepin_readonly):
    # 12-01 3a 终审 M4：只读期间（豁免）排队到安全点的必须项（release_exempt=True），上线打开写入后才轮到应用：不能不验收就生效。
    # 用真适配换掉只读替身（等同上线后的进程），应用时重新核对豁免：已纳入验证后发布 → 记失败、不写岗位，待办说清原因（要走本岗位隔离验收、请重新提交）。
    from cloakup import job_changes as jc,sourcing_platform as sp
    from cloakup.liepin_adapter import LIEPIN
    manager.attention_monitor_future.cancel()
    task=_liepin_task(manager);cid=task['config']['case_ids'][0]
    manager.busy=lambda platform=None:{'id':'lp-run'} if platform in (None,'liepin') else None
    record=jc.request(manager,task['id'],{'action':'must_haves','case_id':cid,'must_haves':[{'text':'本科及以上学历','source':'jd'}]})
    assert record['status']=='pending' and record['release_exempt'] is True
    monkeypatch.setitem(sp._ADAPTERS,'liepin',LIEPIN)  # 上线：猎聘打开写入
    assert jc.apply_pending(manager,platform='liepin')==[]
    failed=manager.db.get(jc.KIND,record['id'])
    assert failed['status']=='failed' and '隔离验收' in failed['error'] and not (manager.cases.load(cid).get('job_sourcing') or {}).get('must_haves')
    todo=next(t for t in manager.attention.reconcile(list(manager.jobs.values()),[manager.cases.load(cid)]) if t['kind']=='job_change')
    assert '隔离验收' in todo['detail'] and '重新提交' in todo['detail']


@pytest.mark.parametrize('writable',[True,False])
def test_writable_liepin_runner_generates_the_missing_task_plan(manager,monkeypatch,writable):
    # 12-01 3a 终审 T7（补测试）：猎聘打开写入后要做回复决策，猎聘执行器开始时和 BOSS 一样给没有参考计划的在跑任务生成计划（尚未操作页面）；
    # 只读接入（liepin_readonly 替身）时不生成（11-29 第 2 批 Task 9）。生成计划时就停下这次运行，不启动浏览器。
    import asyncio as _asyncio
    import dataclasses
    from cloakup import sourcing_platform as sp
    from cloakup.liepin_adapter import LIEPIN
    manager.attention_monitor_future.cancel()
    monkeypatch.setitem(sp._ADAPTERS,'liepin',dataclasses.replace(LIEPIN,writes_enabled=writable))
    case=_liepin_case(manager);task=_liepin_definition(manager,[case['id']])
    manager.account_execution.set_task(task['id'],[case['id']],'running',env='liepin:default')
    monkeypatch.setattr(web.Workbench,'run_blocker',lambda self,mode,**kw:None)
    class Stub:
        def __init__(self,m,job):pass
        async def close(self):pass
    monkeypatch.setattr(web,'WebSession',Stub)
    planned=[]
    async def generate(tid):planned.append(tid);raise _asyncio.CancelledError  # 到这里就停下这次运行
    monkeypatch.setattr(manager,'generate_definition_plan',generate)
    job={'id':uuid.uuid4().hex,'mode':'liepin_autopilot','account_runner':True,'events':[],'params':{},'status':'queued','created':time.time()}
    manager.jobs[job['id']]=job
    manager.call(manager._execute(job,None))  # 只读时跳过计划，后面替身会话打不开浏览器，这次运行按出错结束（不影响断言）
    assert planned==([task['id']] if writable else [])
    assert (job.get('autopilot_stage')=='planning')==writable


# ---- 12-02 猎聘第 3b 批 Task 7：风险提示后管理员恢复时级别退回第 1 级；管理员调低／锁定的接口；首聊阶段的暂停记在状态历史上。 ----
def _level(manager,platform='liepin'):
    from cloakup import outreach_level
    return outreach_level.current(manager.db,platform)


def test_resuming_after_a_risk_notice_resets_level(manager,monkeypatch,liepin_adapter):
    # 级别 3 → 恢复后 1。只在管理员恢复“风险提示之后还没恢复过”的猎聘任务时回退；BOSS 的风险提示与恢复不动猎聘的级别。
    from cloakup.agent_workspace import StartBlocked
    _two_platform_world(manager,monkeypatch)
    manager.db.put('outreach_level','liepin',{'id':'liepin','level':3,'locked':True})
    boss=manager.call(manager.start_account_task('boss-task'));lp=manager.call(manager.start_account_task('lp-task'))
    assert _level(manager)==3
    # 普通的暂停、恢复不回退。
    manager.call(manager.account_task_action('lp-task',{'action':'pause'}));manager.call(manager.start_account_task('lp-task'))
    assert _level(manager)==3
    # BOSS 出风险提示、管理员恢复 BOSS：猎聘级别不动（BOSS 也没有级别文档）。
    manager.platform_risk_stop(manager.jobs[boss['id']],'操作过于频繁')
    assert _member_by(manager,'boss-task')['status']=='paused' and _member_by(manager,'lp-task')['status']=='running'
    manager.jobs[boss['id']]['status']='failed'
    manager.call(manager.start_account_task('boss-task'))
    assert _level(manager)==3
    assert manager.db.get('outreach_level','boss')['level']==1   # 12-03 起 BOSS 也有级别：风险提示同样退回第 1 级
    # 猎聘出风险提示：任务暂停，级别此时不动；系统的恢复入口被拒绝，也不回退。
    manager.platform_risk_stop(manager.jobs[lp['id']],'操作过于频繁')
    assert _member_by(manager,'lp-task')['status']=='paused' and _level(manager)==3
    with pytest.raises(StartBlocked):manager.call(manager.start_account_task('lp-task',actor='system',reason='auto_restart_after_error'))
    assert _level(manager)==3
    manager.jobs[lp['id']]['status']='failed'
    # 管理员恢复：退回第 1 级，锁定不动，历史里记下原因。
    manager.call(manager.start_account_task('lp-task'))
    doc=manager.db.get('outreach_level','liepin')
    assert _member_by(manager,'lp-task')['status']=='running' and (doc['level'],doc['locked'])==(1,True) and doc['history'][-1]['from']==3 and doc['history'][-1]['reason']=='platform_risk'
    _finish(manager)


def test_resuming_after_an_idle_risk_record_also_resets_level(manager,monkeypatch,liepin_adapter):
    # 风险提示出现时猎聘任务没有在运行（管理员暂停着，只记下 platform_risk.idle）：管理员之后恢复同样退回第 1 级。
    _two_platform_world(manager,monkeypatch)
    manager.db.put('outreach_level','liepin',{'id':'liepin','level':4,'last_active_day':'2026-11-30'})
    manager.account_execution.set_task('lp-task',['x'],'paused',actor='admin',reason='manual',env='liepin:default')
    manager.platform_risk_stop(None,'操作过于频繁',source='flash',platform='liepin')
    # 12-02 终审 I3：没有运行中的执行器时读到风险提示，当场退回第 1 级（不等管理员恢复）；恢复时仍是第 1 级。
    assert _member_by(manager,'lp-task')['platform_risk']['idle'] is True and _level(manager)==1
    manager.call(manager.start_account_task('lp-task'))
    assert _level(manager)==1
    # 修正轮 1：回退同时记下“已评到今天”，恢复后的第一轮不会拿之前干净的执行日把级别升回去。
    from cloakup import outreach_level
    from cloakup.autonomy import day_key
    assert manager.db.get('outreach_level','liepin')['last_evaluated_day']==day_key() and outreach_level.pending_day(manager.db,'liepin',day_key()) is None
    _finish(manager)


def test_risk_notice_while_every_liepin_task_is_stopped_resets_level_12_02_终审(manager,monkeypatch,liepin_adapter):
    # 12-02 终审 I3：猎聘任务全部停止时读到一般风险提示，成员上不记（停止的任务不会再恢复），以前之后再启动也不回退级别。
    # 现在：这条路径（没有运行中的成员）当场退回第 1 级；BOSS 的同一条路径不建级别文档。
    _two_platform_world(manager,monkeypatch)
    manager.db.put('outreach_level','liepin',{'id':'liepin','level':4})
    manager.account_execution.set_task('lp-task',['x'],'stopped',actor='admin',reason='manual',env='liepin:default')
    manager.account_execution.set_task('boss-task',['y'],'stopped',actor='admin',reason='manual')
    manager.platform_risk_stop(None,'操作过于频繁',source='flash',platform='liepin')
    assert not _member_by(manager,'lp-task').get('platform_risk') and _level(manager)==1
    assert manager.db.get('outreach_level','liepin')['history'][-1]['reason']=='platform_risk'
    manager.platform_risk_stop(None,'操作过于频繁',source='flash',platform='boss')
    assert manager.db.get('outreach_level','boss')['level']==1   # 12-03 起 BOSS 也有级别：风险提示同样退回第 1 级
    _finish(manager)


def test_level_reset_conflict_does_not_block_the_risk_stop_12_02_终审(manager,monkeypatch,liepin_adapter):
    # 风险提示路径上的级别回退与管理员调整撞上写不进去：只记日志，风险提示照常记下。
    from cloakup import outreach_level
    _two_platform_world(manager,monkeypatch)
    manager.account_execution.set_task('lp-task',['x'],'paused',actor='admin',reason='manual',env='liepin:default')
    def clash(*a,**k):raise ValueError('conflict')
    monkeypatch.setattr(outreach_level,'reset',clash)
    assert manager.platform_risk_stop(None,'操作过于频繁',platform='liepin')['text']=='操作过于频繁'
    assert _member_by(manager,'lp-task')['platform_risk']['idle'] is True
    _finish(manager)


def test_level_reset_by_a_risk_notice_writes_an_event_12_02_终审(manager,monkeypatch,liepin_adapter):
    # 12-02 终审：风险提示让级别退回第 1 级时写一条事件（日报归到“首聊额度调整”的 reset，不需要处理）；已在第 1 级不写。
    from cloakup import daily_report as dr
    _two_platform_world(manager,monkeypatch)
    manager.db.put('outreach_level','liepin',{'id':'liepin','level':3})
    lp=manager.call(manager.start_account_task('lp-task'))
    manager.platform_risk_stop(manager.jobs[lp['id']],'操作过于频繁');manager.jobs[lp['id']]['status']='failed'
    again=manager.call(manager.start_account_task('lp-task'))
    text='猎聘首聊额度因平台风险提示退回每天 5 个（第 1 档）；不需要处理'
    [event]=[e['message'] for e in manager.jobs[again['id']]['events'] if '退回每天' in e['message']]
    assert event==text and dr._classify({'kind':'step','message':event})==('outreach_level','reset')
    # 没有运行中的执行器、风险提示当场回退时，事件写在给出的运行上。
    manager.jobs[again['id']]['status']='failed';manager.db.put('outreach_level','liepin',{'id':'liepin','level':2})
    manager.account_execution.set_task('lp-task',['x'],'stopped',actor='admin',reason='manual',env='liepin:default')
    job=_liepin_job(manager);job['status']='done'
    manager.platform_risk_stop(job,'操作过于频繁')
    assert [e['message'] for e in job['events'] if '退回每天' in e['message']]==[text] and _level(manager)==1
    manager.platform_risk_stop(None,'操作过于频繁',platform='liepin')
    assert sum('退回每天' in e['message'] for j in {id(j):j for j in manager.jobs.values()}.values() for e in j['events'])==2
    _finish(manager)


@pytest.fixture
def client(manager,liepin_adapter):
    """本机工作台的 HTTP 入口：post(path, body, token=True) → (状态码, 响应)。"""
    from types import SimpleNamespace as NS
    manager.attention_monitor_future.cancel()
    server=web.make_server(manager,0);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    base=f'http://127.0.0.1:{server.server_port}'
    def state():return json.loads(urllib.request.urlopen(base+'/api/state').read())
    token=state()['token']
    def post(path,body,with_token=True):
        req=urllib.request.Request(base+path,data=json.dumps(body).encode(),method='POST',headers={'Content-Type':'application/json',**({'X-Cloakup-Token':token} if with_token else {})})
        try:return 200,json.loads(urllib.request.urlopen(req).read())
        except urllib.error.HTTPError as exc:return exc.code,json.loads(exc.read())
    yield NS(post=post,state=state,manager=manager)
    server.shutdown();server.server_close()


def test_admin_cannot_raise_level_via_api(client):
    # 400，文字“级别只能在 1 到 5 之间，且不能调高”
    m=client.manager;m.db.put('outreach_level','liepin',{'id':'liepin','level':3})
    assert client.post('/api/outreach-level/liepin',{'level':2},with_token=False)[0]==403 and _level(m)==3
    for bad in ({'level':4},{'level':0},{'level':6},{'level':'2'},{'level':True},{'level':2.0}):
        assert client.post('/api/outreach-level/liepin',bad)==(400,{'error':'级别只能在 1 到 5 之间，且不能调高'}),bad
    for bad in ({},{'locked':'yes'},{'level':2,'locked':1},{'level':None,'locked':None}):
        code,body=client.post('/api/outreach-level/liepin',bad);assert code==400 and '请给出' in body['error'],bad
    assert _level(m)==3 and m.db.get('outreach_level','liepin')=={'id':'liepin','level':3}
    # 未登记的平台没有级别；12-03 起 BOSS 有三级，只能调低或锁定，表外的级别拒绝并写明最大值。
    code,body=client.post('/api/outreach-level/zhilian',{'level':1});assert code==400 and '没有分级首聊额度' in body['error']
    assert client.post('/api/outreach-level/boss',{'level':4})==(400,{'error':'级别只能在 1 到 3 之间，且不能调高'})
    assert client.post('/api/outreach-level/boss',{'level':2})==(400,{'error':'级别只能在 1 到 3 之间，且不能调高'})   # 还在第 1 级，2 是调高
    assert client.post('/api/outreach-level/boss',{'locked':True})==(200,{'platform':'boss','level':1,'locked':True,'daily':8})
    assert client.post('/api/outreach-level/liepin',{'level':2,'locked':True})==(200,{'platform':'liepin','level':2,'locked':True,'daily':10})
    assert client.state()['platforms']['liepin']['outreach_level']=={'level':2,'locked':True,'daily':10} and client.state()['platforms']['boss']['outreach_level']=={'level':1,'locked':True,'daily':8}
    assert client.post('/api/outreach-level/liepin',{'locked':False})==(200,{'platform':'liepin','level':2,'locked':False,'daily':10})
    assert client.post('/api/outreach-level/liepin',{'level':3})[0]==400 and _level(m)==2
    # 12-03 管理员：显式带 "raise": true 才能调高，一步到位到平台额度那一级。
    assert client.post('/api/outreach-level/liepin',{'level':5,'raise':True})==(200,{'platform':'liepin','level':5,'locked':False,'daily':50}) and _level(m)==5


@pytest.mark.parametrize('platform,stage,recorded',[('liepin','first_contact','first_contact'),('liepin','sync_history',None),('boss','first_contact','first_contact'),('boss','sync_history',None)])
def test_executor_error_during_first_contact_is_recorded_on_the_pause(manager,monkeypatch,liepin_adapter,platform,stage,recorded):
    # 级别评定要知道“当天首聊阶段有没有页面级暂停”：有级别表的平台（猎聘）执行器在首聊阶段出错暂停时，把阶段记在成员状态历史那一条上（存库，重启后仍在）。
    # 其他阶段不记；12-03 起 BOSS 也有级别，同样记。
    from types import SimpleNamespace
    manager.attention_monitor_future.cancel()
    class Session:
        def __init__(self,*a):pass
        async def start(self):pass
        async def close(self):pass
    async def run(m,job,session):
        job['autopilot_stage']=stage;raise TimeoutError('Timeout 30000ms exceeded')
    monkeypatch.setattr(web,'WebSession',Session);monkeypatch.setattr(web,'run_autopilot',run)
    monkeypatch.setattr(manager,'definitions',SimpleNamespace(get=lambda tid:{'id':tid,'config':{'plan':'x'}}))
    monkeypatch.setattr(manager,'latest_readiness',lambda:{'executor_current':True,'fresh':True,'id':'r'})
    c=_liepin_case(manager) if platform=='liepin' else manager.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j1')
    if platform=='boss':manager.cases.bind_job(c,{'title':'招聘顾问','requirements':'招聘经历'});manager.cases.set_autonomy(c,True,source='explicit user authorization')
    manager.account_execution.set_task('task',[c['id']],'running',actor='admin',reason='start_or_resume',**({'env':'liepin:default'} if platform=='liepin' else {}))
    async def scenario():
        jid=(await manager.create({'mode':web.ACCOUNT_RUNNER_MODES[platform],'params':{'case_id':c['id'],'continuous':False}},internal=True))['id']
        manager.jobs[jid]['account_runner']=True
        await manager.tasks[jid]
    manager.call(scenario())
    last=_member(manager)['history'][-1]
    assert last['status']=='paused' and last['actor']=='system' and last['reason']=='executor_error:TimeoutError' and last.get('stage')==recorded
    assert set(last)=={'at','status','actor','reason'}|({'stage'} if recorded else set())


def test_browser_view_is_served_on_the_workbench_port(manager, tmp_path, monkeypatch):
    # 12-02 管理员：执行浏览器画面和工作台一个端口，用链接区分。/browser/<平台>/ 下是 noVNC 页面，
    # 同样只允许本机访问；没登记的平台、目录外的文件都是 404。
    from cloakup import browser_view as BV
    novnc=tmp_path/'novnc';novnc.mkdir();(novnc/'vnc.html').write_text('<html>vnc</html>')
    monkeypatch.setattr(BV,'NOVNC_ROOT',novnc)
    monkeypatch.setattr(BV.static_file,'__defaults__',None)
    monkeypatch.setattr(BV.static_file,'__kwdefaults__',{'root':novnc})
    server=web.make_server(manager,0);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    base=f'http://127.0.0.1:{server.server_port}'
    try:
        for platform in ('boss','liepin'):
            r=urllib.request.urlopen(base+f'/browser/{platform}/vnc.html?autoconnect=1')
            assert r.status==200 and r.read()==b'<html>vnc</html>' and "connect-src 'self' ws: wss:" in r.headers['Content-Security-Policy']
        for bad in ('/browser/nope/vnc.html','/browser/boss/missing.js','/browser/boss/..%2f..%2fetc%2fpasswd'):
            with pytest.raises(urllib.error.HTTPError) as exc:urllib.request.urlopen(base+bad)
            assert exc.value.code==404,bad
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(urllib.request.Request(base+'/browser/boss/vnc.html',headers={'Host':'attacker.example'}))
        assert exc.value.code==403
    finally:
        server.shutdown()


@pytest.mark.parametrize('terminal', ['succeeded', 'failed', 'cancelled', 'interrupted'])
async def test_checkpoint_does_not_revive_a_finished_run_12_02(manager, terminal):
    # 12-02 16:19 BOSS：“打开浏览器”运行 16:19 已完成（succeeded，浏览器保留），16:20 环境快速测试借用这个保留的浏览器检查 BOSS 页面，
    # 每次页面动作都经 checkpoint(该运行)，checkpoint 无条件把状态写回 running：已结束的运行又成了“运行中”，busy('boss') 一直挡住
    # 恢复 BOSS 任务（“执行环境正被其他操作占用”），取消也取消不了（“任务已结束或正在停止”），只能重启服务。
    job = {'id': 'f' * 32, 'mode': 'browser_open', 'params': {'platform': 'boss'}, 'status': terminal, 'browser_kept_open': True}
    manager.jobs[job['id']] = job
    await manager.checkpoint(job)
    assert job['status'] == terminal and manager.busy('boss') is None
    running = {'id': 'e' * 32, 'mode': 'browser_open', 'params': {'platform': 'boss'}, 'status': 'queued'}
    await manager.checkpoint(running)
    assert running['status'] == 'running'  # 还在跑的运行照旧


def test_shutdown_keeps_closing_after_one_session_close_fails(manager, monkeypatch):
    # 12-04 Windows 迁移终审 I-2：一个浏览器会话关闭出错，其余会话和模型客户端照常关闭（启动器停服时不留残余进程），错误记日志。
    from types import SimpleNamespace
    calls = []
    class Bad:
        async def close(self): calls.append('bad'); raise RuntimeError('boom')
    class Good:
        async def close(self): calls.append('good')
    async def raw_close(): calls.append('client')
    async def close_harnesses(client): calls.append('harness')
    monkeypatch.setattr('cloakup.harness_runtime.close_harnesses', close_harnesses)
    manager.sessions = {'a': Bad(), 'b': Good()}; manager.client = SimpleNamespace(raw=SimpleNamespace(close=raw_close))
    warned = []
    monkeypatch.setattr(web.logging.getLogger('cloakup'), 'warning', lambda *a, **k: warned.append(a))
    manager.call(manager.shutdown())
    assert calls == ['bad', 'good', 'harness', 'client'] and manager.sessions == {} and warned


def test_navigation_logs_where_the_page_was_and_where_it_ended(manager, monkeypatch, liepin_adapter):
    # 12-07 BOSS 掉登录排查：事件里的“浏览器操作：navigate”不带网址，只能靠代码反推页面被平台带去了哪里。
    # 整页跳转另记一条 page_navigation：跳转前、后的主机和路径（不带参数和片段，长编号打码）；点击等其他操作不记。
    from types import SimpleNamespace as NS
    from cloakup.browser import BrowserSession
    from cloakup import logbook
    logs = []
    monkeypatch.setattr(logbook, 'log', lambda category, **kw: logs.append((category, kw)))
    async def act(self, kind, fn):return await fn()
    monkeypatch.setattr(BrowserSession, '_act', act)
    j = {'id': 'd' * 32, 'mode': 'automation_task', 'task_id': 't-liepin', 'status': 'running', 'events': [], 'params': {}, 'task_snapshot': {'config': {'engine': 'liepin_sourcing'}}}
    manager.jobs[j['id']] = j
    session = web.WebSession(manager, j);session.page = NS(url='https://h.liepin.com/resume/showresumedetail/8f3a9c21d4e5b6a7?res_id=secret#top')
    async def go():session.page.url = 'https://h.liepin.com/account/login?backurl=https%3A%2F%2Fh.liepin.com%2Fim'
    asyncio.run(session._act('navigate', go))
    nav = [kw for c, kw in logs if c == 'state' and kw.get('type') == 'page_navigation']
    assert len(nav) == 1
    assert nav[0]['before'] == 'h.liepin.com/resume/showresumedetail/X' and nav[0]['after'] == 'h.liepin.com/account/login'
    assert nav[0]['run_id'] == j['id'] and nav[0]['platform'] == 'liepin' and nav[0]['completed'] is True
    assert 'secret' not in json.dumps(nav[0]) and 'backurl' not in json.dumps(nav[0])
    # 跳转中途出错也记（completed=False），错误照常抛出。
    async def boom():session.page.url = 'https://h.liepin.com/';raise TimeoutError('slow')
    with pytest.raises(TimeoutError):asyncio.run(session._act('navigate', boom))
    nav = [kw for c, kw in logs if c == 'state' and kw.get('type') == 'page_navigation']
    assert len(nav) == 2 and nav[1]['completed'] is False and nav[1]['after'] == 'h.liepin.com/'
    async def fn():return None
    asyncio.run(session._act('click', fn))
    assert len([kw for c, kw in logs if c == 'state' and kw.get('type') == 'page_navigation']) == 2
    j['status'] = 'succeeded'


def test_slow_snapshot_logs_where_the_time_went_12_10(manager, monkeypatch):
    # 12-10 现场：工作台状态一次要 16–18 秒（空闲时 8–9 秒），和岗位数据有关的部分单独跑只要约 3 秒，剩下的不知道花在哪一步。
    # 快照超过 SNAPSHOT_SLOW_SECONDS 秒时记一条分步耗时（只有步骤名和秒数），两条之间至少隔 SNAPSHOT_TIMING_GAP 秒；不慢不记。
    from cloakup import workbench as wb
    manager.attention_monitor_future.cancel()
    logs = []; monkeypatch.setattr('cloakup.logbook.log', lambda category, **fields: logs.append((category, fields)))
    manager._snapshot_now()
    assert not [f for c, f in logs if f.get('type') == 'snapshot_timing']
    monkeypatch.setattr(wb, 'SNAPSHOT_SLOW_SECONDS', 0)
    state = manager._snapshot_now(); manager._snapshot_now()
    timed = [f for c, f in logs if c == 'state' and f.get('type') == 'snapshot_timing']
    assert len(timed) == 1 and 'cases' in state
    steps = timed[0]['steps']
    assert {'cases_list', 'attention', 'today', 'job_overview', 'agent_workspace', 'final_copy'} <= set(steps)
    assert all(isinstance(v, float) for v in steps.values()) and timed[0]['seconds'] >= 0


def _count_snapshots(manager, monkeypatch):
    runs = []
    original = manager._snapshot_now
    monkeypatch.setattr(manager, '_snapshot_now', lambda: runs.append(1) or original())
    return runs


def test_unchanged_state_is_not_recomputed_12_11(manager, monkeypatch):
    # 12-11 现场：页面每 2.5 秒拉一次完整状态，服务端每次从头算 5–7 秒（返回 10MB），数据没变也照算。
    # 没变化就沿用上一份；有变化也要隔够 SNAPSHOT_MIN_GAP 才重算；超过 SNAPSHOT_MAX_AGE 无论如何重算（有的内容随时间变）。
    monkeypatch.setattr(web, 'SNAPSHOT_REUSE', True)
    runs = _count_snapshots(manager, monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(web.time, 'time', lambda: clock[0])
    first = manager.call(manager.snapshot_entry())
    clock[0] += 30
    assert manager.call(manager.snapshot_entry()) is first and len(runs) == 1          # 隔了 30 秒但没变化：不重算
    manager.db.put('probe_12_11', 'x', {'id': 'x'})
    clock[0] += 3
    second = manager.call(manager.snapshot_entry())
    assert second is not first and second['etag'] != first['etag'] and len(runs) == 2   # 库里有变化：重算
    manager.db.put('probe_12_11', 'y', {'id': 'y'})
    clock[0] += 3
    assert manager.call(manager.snapshot_entry()) is second and len(runs) == 2          # 刚算过不到 10 秒：先用上一份
    clock[0] += web.SNAPSHOT_MIN_GAP
    third = manager.call(manager.snapshot_entry())
    assert third is not second and len(runs) == 3
    clock[0] += web.SNAPSHOT_MAX_AGE + 1
    assert manager.call(manager.snapshot_entry()) is not third and len(runs) == 4       # 太旧：没变化也重算


def test_fresh_request_always_recomputes_and_run_changes_count_12_11(manager, monkeypatch):
    # 管理员刚点了操作，页面带 fresh 要最新的；运行记录在内存里的变化（persist／event）也算变化。
    monkeypatch.setattr(web, 'SNAPSHOT_REUSE', True)
    runs = _count_snapshots(manager, monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(web.time, 'time', lambda: clock[0])
    first = manager.call(manager.snapshot_entry())
    assert manager.call(manager.snapshot_entry(fresh=True)) is not first and len(runs) == 2
    job = {'id': 'c' * 32, 'status': 'running', 'mode': 'login', 'params': {}, 'events': [], 'created': 1}
    manager.jobs[job['id']] = job
    clock[0] += web.SNAPSHOT_MIN_GAP + 1
    manager.call(manager.snapshot_entry())
    count = len(runs)
    job['autopilot_stage'] = 'resting'
    clock[0] += web.SNAPSHOT_MIN_GAP + 1
    manager.call(manager.snapshot_entry())
    assert len(runs) == count + 1


def test_state_endpoint_answers_not_modified_when_the_page_has_the_latest_12_11(manager, monkeypatch):
    monkeypatch.setattr(web, 'SNAPSHOT_REUSE', True)
    runs = _count_snapshots(manager, monkeypatch)
    server = web.make_server(manager, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{server.server_port}'
    try:
        first = urllib.request.urlopen(base + '/api/state')
        etag = first.headers['ETag'];body = json.load(first)
        assert etag and body['database']
        with pytest.raises(urllib.error.HTTPError) as same:
            urllib.request.urlopen(urllib.request.Request(base + '/api/state', headers={'If-None-Match': etag}))
        assert same.value.code == 304 and len(runs) == 1
        fresh = urllib.request.urlopen(urllib.request.Request(base + '/api/state?fresh=1', headers={'If-None-Match': etag}))
        assert fresh.status == 200 and fresh.headers['ETag'] != etag and len(runs) == 2
    finally:
        server.shutdown();server.server_close()


def test_snapshots_are_computed_on_one_dedicated_thread_12_12(manager, monkeypatch):
    # 12-12 现场：工作台进程运行 12 小时后占 2.9GB，其中 1.7GB 落在 32 块 64MB 的分配器内存区里；
    # 快照在默认线程池（最多 22 个线程）里算，每次搬动几十 MB，哪个线程算过就留下一块。固定在一个专用线程里算。
    seen = []
    original = manager._snapshot_now
    monkeypatch.setattr(manager, '_snapshot_now', lambda: seen.append(threading.current_thread().name) or original())
    for _ in range(4):
        manager.call(manager.snapshot_entry(fresh=True))
    assert len(seen) == 4 and len(set(seen)) == 1 and seen[0].startswith('cloakup-snapshot')


def _kill_loop(manager):
    # 12-11 issue #3 现场：事件循环线程不在了，HTTP 线程还在接请求。这里直接让循环停下来模拟。
    manager.loop.call_soon_threadsafe(manager.loop.stop);manager.thread.join(timeout=3)
    assert not manager.thread.is_alive()


def test_call_fails_fast_and_logs_when_the_event_loop_has_stopped_12_11(manager, caplog):
    caplog.set_level(logging.WARNING, logger='cloakup.web')
    _kill_loop(manager)
    assert any('事件循环' in r.getMessage() for r in caplog.records)
    started = time.monotonic()
    with pytest.raises(web.LoopStopped):manager.call(asyncio.sleep(0))
    assert time.monotonic() - started < 1
    manager.close();manager.close()  # 循环已停也能关，重复关不报错


def test_health_and_state_answer_503_right_away_when_the_event_loop_is_dead_12_11(manager):
    server = web.make_server(manager, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True);thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    try:
        health = json.load(urllib.request.urlopen(base + '/api/health'))
        assert health['status'] == 'ok' and health['loop_thread_alive'] is True
        _kill_loop(manager)
        for path in ('/api/health', '/api/state'):
            started = time.monotonic()
            with pytest.raises(urllib.error.HTTPError) as exc:urllib.request.urlopen(base + path)
            assert exc.value.code == 503 and time.monotonic() - started < 5
    finally:
        server.shutdown();server.server_close()


def test_loop_watch_stops_the_server_once_when_the_event_loop_dies_12_11(manager):
    stops = []
    watcher = web.watch_loop(manager, lambda: stops.append(1), interval=0.05)
    time.sleep(0.2);assert stops == []
    _kill_loop(manager)
    watcher.join(timeout=2)
    assert stops == [1] and not watcher.is_alive()


def test_loop_watch_ignores_an_orderly_close_12_11(tmp_path, monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'test-only')
    m = web.Workbench(tmp_path);stops = []
    watcher = web.watch_loop(m, lambda: stops.append(1), interval=0.05)
    m.close();watcher.join(timeout=2)
    assert stops == [] and not watcher.is_alive()


def test_summaries_read_only_new_or_changed_records_12_12(manager):
    # 12-12 现场：隔离验收记录 254 条、50MB，每次状态快照整份读两遍，只为取状态和通过数。
    # 摘要按记录缓存：只读有变化的记录正文，顺序与 list 相同，删掉的记录不再出现。
    calls = []
    view = lambda r: calls.append(r['id']) or {'id': r['id'], 'status': r['status']}
    manager.db.put('probe_12_12', 'a', {'id': 'a', 'status': 'passed', 'big': 'x' * 1000})
    manager.db.put('probe_12_12', 'b', {'id': 'b', 'status': 'running'})
    assert manager.db.summaries('probe_12_12', 'v', view) == [{'id': 'b', 'status': 'running'}, {'id': 'a', 'status': 'passed'}] and sorted(calls) == ['a', 'b']
    first = manager.db.summaries('probe_12_12', 'v', view)
    first[0]['status'] = 'tampered'                                   # 调用方改返回值不影响缓存
    assert manager.db.summaries('probe_12_12', 'v', view)[0]['status'] == 'running' and len(calls) == 2
    manager.db.put('probe_12_12', 'b', {'id': 'b', 'status': 'failed'})
    assert [r['id'] for r in manager.db.summaries('probe_12_12', 'v', view)] == [r['id'] for r in manager.db.list('probe_12_12')]
    assert manager.db.summaries('probe_12_12', 'v', view)[0] == {'id': 'b', 'status': 'failed'} and sorted(calls) == ['a', 'b', 'b']
    manager.db.delete('probe_12_12', 'a')
    assert manager.db.summaries('probe_12_12', 'v', view) == [{'id': 'b', 'status': 'failed'}]


def test_snapshot_does_not_load_full_validation_records_12_12(manager, monkeypatch):
    # 状态快照里的验收列表和岗位区的验收状态都从摘要取，内容与原来一致，不再整份读 agent_test。
    record = {'id': 'a' * 32, 'task_id': 'b' * 32, 'status': 'passed', 'mode': 'validate', 'bundle': {'config': {}}, 'fixtures': [{'id': 'f'}],
              'result': {'outcomes': [{'passed': True}, {'passed': False}, {'passed': True}]}}
    manager.db.put('agent_test', record['id'], record)
    original = manager.db.list
    def guarded(kind):
        assert kind != 'agent_test', '快照不应整份读取隔离验收记录'
        return original(kind)
    monkeypatch.setattr(manager.db, 'list', guarded)
    state = manager.call(manager.snapshot(fresh=True))
    assert state['agent_workspace']['tests'] == [{'id': 'a' * 32, 'task_id': 'b' * 32, 'status': 'passed', 'mode': 'validate', 'summary': {'passed': 2, 'total': 3}}]
    from cloakup import job_changes
    assert job_changes.overview_context(manager.db, [])['tests'] == {'a' * 32: 'passed'}


def test_task_plan_records_use_the_jobs_already_loaded_12_12(manager, monkeypatch):
    # 快照已经把全部岗位读了一遍（线上约 1.2 秒、29MB），任务计划判断是否过期时不再从库里重读。
    case = manager.cases.create('https://www.zhipin.com/job_detail/x.html')
    monkeypatch.setattr(manager.planning, 'definition', lambda key: {'id': key, 'revision': 1, 'config': {'case_ids': [case['id']], 'engine': 'boss_autopilot'}})
    manager.db.put('plan', 'p1', {'id': 'p1', 'task_id': 't1', 'signature': 'old'})
    expected = manager.task_plan_records()
    loaded = manager.cases.list()
    monkeypatch.setattr(manager.cases, 'load', lambda *a, **k: (_ for _ in ()).throw(AssertionError('不应重读岗位')))
    assert manager.task_plan_records(loaded) == expected and expected[0]['stale'] is True


def test_execution_metrics_fold_only_new_audit_rows_12_12(manager, monkeypatch):
    # 12-12 岗位文档瘦身第 2 批：累计数字按岗位记住数到第几条，只读新增的行；数字与全部扫一遍相同，不重复计。
    case = manager.cases.create('https://www.zhipin.com/job_detail/x.html')
    manager.cases.audit(case, 'program_decision')
    manager.cases.audit(case, 'harness_decision', harness_trace={'session_id': 's1', 'gateway_requests': 2, 'input_tokens': 10, 'output_tokens': 3, 'runtime_reused': True})
    first = manager.execution_metrics()
    assert (first['program_decisions'], first['model_decisions'], first['gateway_requests'], first['input_tokens'], first['runtime_reuses']) == (1, 1, 2, 10, 1)
    reads = []
    original = manager.db.audit_query
    monkeypatch.setattr(manager.db, 'audit_query', lambda cid, **kw: reads.append(kw) or original(cid, **kw))
    assert manager.execution_metrics() == first and reads == []                                   # 没有新记录：不读
    manager.cases.audit(manager.cases.load(case['id']), 'program_decision')
    manager.cases.audit(manager.cases.load(case['id']), 'harness_decision', harness_trace={'session_id': 's2', 'gateway_requests': 1})
    again = manager.execution_metrics()
    assert (again['program_decisions'], again['model_decisions'], again['gateway_requests']) == (2, 2, 3) and len(reads) == 1 and reads[0]['after'] > 0
