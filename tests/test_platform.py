"""Persistence, phase gates and isolation. No external sites or candidate sends."""
import asyncio
import copy
import json
import time
from types import SimpleNamespace
import pytest
from cloakup.storage import Database
from cloakup.platform import TaskStore, ExplorationExecutor, PublicPageAgentMixin, PLAN_SCHEMA, environment_signature, run_task
from cloakup.workbench import Workbench
from cloakup.agent import AgentResult

@pytest.fixture(autouse=True)
def synthetic_planning(monkeypatch):
    async def plan(manager,key,conversation=False):
        return {'id':'synthetic-plan','plan':{'steps':['Inspect before execution'],'success_criteria':['Verify results'],'risks':[]},'harness_trace':{'runtime':'deepseek-harness'}}
    monkeypatch.setattr(Workbench,'generate_definition_plan',plan)


def config(**kw):
    return {'name':'公开目录采集','website':'https://books.toscrape.com/','scenario':'图书采集','goal':'采集首本书名并返回真实页面证据',**kw}


def test_database_revision_cas_and_restart(tmp_path):
    db=Database(tmp_path); store=TaskStore(db)
    one=store.save({'config':config()})
    two=store.save({'expected_revision':1,'config':config(goal='采集两本')},one['id'])
    with pytest.raises(ValueError,match='版本'):store.save({'expected_revision':1,'config':config()},one['id'])
    assert len(db.history('task',one['id']))==2
    restored=TaskStore(Database(tmp_path)).get(one['id'])
    assert restored['revision']==2 and restored['config']['goal']=='采集两本'
    for i in range(270):db.append('a'*32,{'step':i})
    assert len(Database(tmp_path).trace('a'*32))==270
    assert db.probe()=='sqlite'


@pytest.mark.parametrize('changes',[
    {'website':'https://www.zhipin.com/'},
    {'website':'https://foo.zhipin.com/'},
    {'website':'https://user:password@example.com'},
    {'website':'javascript:alert(1)'},
    {'engine':'boss_sourcing','sourcing_mode':'quota'},
    {'params':[]}, {'max_steps':True}, {'max_steps':201},
    {'plan':{'steps':[]}}, {'output_schema':{'type':'wrong'}},
    {'data_policy':'raw_candidates'},
])
def test_invalid_task_configs(tmp_path,changes):
    with pytest.raises(ValueError):TaskStore(Database(tmp_path)).save({'config':config(**changes)})


def test_migrate_once_database_is_primary(tmp_path):
    folder=tmp_path/'runs/workbench'/('a'*32);folder.mkdir(parents=True)
    p=folder/'state.json';p.write_text(json.dumps({'id':'a'*32,'status':'waiting','events':[]}))
    m=Workbench(tmp_path)
    assert m.jobs['a'*32]['status']=='interrupted'
    m.jobs['a'*32]['status']='succeeded';m.persist(m.jobs['a'*32]);m.close()
    p.write_text(json.dumps({'id':'a'*32,'status':'failed','events':[]}))
    m=Workbench(tmp_path)
    assert m.jobs['a'*32]['status']=='succeeded'
    m.close()


@pytest.mark.asyncio
async def test_exploration_executor_blocks_mutations():
    invoked=[]
    b=SimpleNamespace(last_obs=SimpleNamespace(find=lambda i:SimpleNamespace(label='Button',css='button',raw={'tag':'button','href':None})))
    e=ExplorationExecutor(b,SimpleNamespace())
    for name,args in [('type_text',{}),('press_key',{}),('click_at',{}),('select_option',{}),('click',{'element_id':0})]:
        assert (await e.run(name,args)).is_error
    assert not invoked


def test_redirect_never_enters_model():
    class Parent:
        def _obs_blocks(self,o):return ['would send']
    class Agent(PublicPageAgentMixin,Parent):pass
    a=Agent();a.cfg=SimpleNamespace(allowed_domains=['books.toscrape.com'])
    for url in ['https://zhipin.com/','https://www.zhipin.com/web/chat','https://outside.test/']:
        with pytest.raises(ValueError):a._obs_blocks(SimpleNamespace(url=url,elements=[],raw={}))


def test_failed_readiness_prevents_business_browser(tmp_path,monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY','test')
    m=Workbench(tmp_path)
    t=m.definitions.save({'config':config()})
    started=[]
    class Browser:
        def __init__(self,*args):pass
        async def start(self):started.append(True)
        async def close(self):pass
    async def failed(manager,report):
        report.update(status='failed',finished_at=time.time());manager.db.put('readiness',report['id'],report)
    monkeypatch.setattr('cloakup.workbench.WebSession',Browser)
    monkeypatch.setattr('cloakup.workbench.preflight',failed)
    async def scenario():
        r=await m.create({'mode':'automation_task','task_id':t['id'],'params':{}})
        await m.tasks[r['id']]
        assert m.jobs[r['id']]['status']=='failed'
        assert m.jobs[r['id']]['phase']=='readiness'
    try:m.call(scenario());assert not started
    finally:m.close()


def test_full_task_phases_snapshot_and_result(tmp_path,monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY','test')
    m=Workbench(tmp_path);t=m.definitions.save({'config':config()})
    m.db.put('readiness','b'*32,{'id':'b'*32,'status':'passed','started_at':time.time(),'finished_at':time.time(),'signature':environment_signature(),'checks':[]})
    seen=[]
    class Browser:
        def __init__(self,*args):pass
        async def start(self):pass
        async def close(self):pass
    class Agent:
        def __init__(self,manager,job,**kwargs):
            self.guard=SimpleNamespace();self.job=job
        async def run(self,task,url,params,schema):
            seen.append(self.job['phase'])
            if schema==PLAN_SCHEMA:return AgentResult(True,'路径已核验',{'steps':['阅读书名'],'success_criteria':['返回真实标题'],'risks':[]})
            return AgentResult(True,'采集成功',{'title':'真实标题'})
    monkeypatch.setattr('cloakup.workbench.WebSession',Browser)
    monkeypatch.setattr('cloakup.workbench.TracedAgent',Agent)
    async def scenario():
        r=await m.create({'mode':'automation_task','task_id':t['id'],'params':{}})
        await m.tasks[r['id']]
        j=m.jobs[r['id']]
        assert j['status']=='succeeded'
        assert [p['phase'] for p in j['phases']]==['readiness','exploration','implementation','result']
        assert j['task_snapshot']['revision']==1
        assert j['result']['result']['title']=='真实标题'
        assert m.db.get('plan',r['id'])['task_revision']==1
        assert len(m.db.trace(r['id']))>3
    try:m.call(scenario());assert seen==['exploration','implementation']
    finally:m.close()


@pytest.mark.parametrize('pages',['skipped','failing'])
def test_preflight_real_checks_with_fake_components(tmp_path,monkeypatch,pages):
    from cloakup.platform import preflight
    if pages=='failing':
        # 复审决定：BOSS 页面检查只提醒、不拦启动；不通过时报告仍为通过，executor_current 仍为真
        async def stuck(manager):raise ValueError('沟通页不正常：内容没出来（停在启动页或空白）')
        monkeypatch.setattr('cloakup.platform.boss_pages',stuck)
    monkeypatch.setenv('ANTHROPIC_API_KEY','test');monkeypatch.setenv('CLOAKBROWSER_LICENSE_KEY','test')
    m=Workbench(tmp_path)
    class Client:
        async def create(self,**kw):
            assert 'synthetic connectivity test' in kw['messages'][0]['content']
            return SimpleNamespace(content=[SimpleNamespace(type='text',text='CLOAKUP_OK')])
    class Browser:
        def __init__(self,cfg,*a):assert '/profiles/preflight-' in cfg.profile_dir;self.page=self
        async def start(self):pass
        async def goto(self,url):assert url.startswith('data:')
        async def observe(self,*a):return SimpleNamespace(title='Cloakup readiness',elements=[1])
        async def close(self):pass
    monkeypatch.setattr('cloakup.platform.BrowserSession',Browser)
    async def executor_probe(session):return {'contract':'executor-v1','status':'passed','steps':[],'business_writes':0}
    monkeypatch.setattr('cloakup.executor_check.verify',executor_probe)
    monkeypatch.setattr(m,'model_client',lambda:Client())
    class Harness:
        def __init__(self,*a):pass
        async def json(self,**kw):return {'ready':True}
    monkeypatch.setattr('cloakup.harness_runtime.HarnessPlanner',Harness)
    report={'id':'c'*32,'status':'running','started_at':time.time(),'signature':environment_signature(),'checks':[]}
    try:
        m.call(preflight(m,report))
        assert report['status']=='passed' and len(report['checks'])==7
        item=next(c for c in report['checks'] if c['key']=='boss_pages')
        if pages=='skipped':assert item['status']=='passed' and '未检查' in item['detail']   # 没有执行浏览器时不打开 BOSS 页面
        else:assert item['status']=='warning' and '沟通页不正常' in item['detail'] and report.get('warnings')==['boss_pages']
        assert m.latest_readiness()['fresh'] and m.latest_readiness()['executor_current']
        monkeypatch.setenv('CLOAKUP_MODEL','changed')
        assert not m.latest_readiness()['fresh']
    finally:m.close()


def test_unmanaged_boss_sourcing_run_only_explores_read_only(tmp_path,monkeypatch,target=1):
    monkeypatch.setenv('ANTHROPIC_API_KEY','test')
    m=Workbench(tmp_path)
    c=m.cases.create('https://www.zhipin.com/web/chat/job-list')
    m.cases.bind_job(c,{'title':'寻访顾问','requirements':'高端寻访交付'})
    m.cases.set_autonomy(c,True,source='test')
    c['candidates']['person']={'id':'person','resumes':['platform-reference'],'contacts':[],'outbox':[]}
    c['candidates']['alias']={**c['candidates']['person'],'id':'alias','alias_of':'person'}
    m.cases.save(c)
    t=m.definitions.save({'config':config(website='https://www.zhipin.com/',engine='boss_sourcing',sourcing_mode='quota',case_ids=[c['id']],target_resumes=target,max_cycles=1)})
    m.db.put('readiness','b'*32,{'id':'b'*32,'status':'passed','started_at':time.time(),'finished_at':time.time(),'signature':environment_signature(),'checks':[]})
    called=[]
    async def autopilot(manager,job,session):
        called.append(copy.deepcopy(job['params']))
        return {'status':'succeeded','summary':'只读核验完成'}
    class Browser:
        def __init__(self,*a):self.context=None
        async def start(self):pass
        async def close(self):pass
    monkeypatch.setattr('cloakup.autopilot.run_autopilot',autopilot)
    monkeypatch.setattr('cloakup.workbench.WebSession',Browser)
    # 11-28 警告后降强度 Fix round 1：未托管的寻访运行（旧的持续循环，不经过账号任务的各道闸）不再从运行入口启动；只读探索照常。
    from cloakup.agent_workspace import StartBlocked
    async def scenario():
        with pytest.raises(StartBlocked) as caught:await m.create({'mode':'automation_task','task_id':t['id'],'params':{}})
        assert caught.value.code=='account_task_required' and not called
        r=await m.create({'mode':'automation_task','task_id':t['id'],'params':{'explore_only':True}})
        await m.tasks[r['id']]
        assert m.jobs[r['id']]['status']=='succeeded'
    try:
        m.call(scenario())
        assert len(called)==1 and called[0]['read_only'] and not called[0]['new_contacts']
    finally:m.close()


def test_preflight_reuses_one_seat_without_touching_business_page(tmp_path,monkeypatch):
    from cloakup.platform import preflight
    monkeypatch.setenv('CLOAKBROWSER_LICENSE_KEY','test')
    monkeypatch.setenv('ANTHROPIC_API_KEY','test')
    m=Workbench(tmp_path);closed=[];started=[]
    original=SimpleNamespace(is_closed=lambda:False)
    temporary=SimpleNamespace()
    async def goto(url):assert url.startswith('data:')
    async def close():closed.append('tab')
    temporary.goto=goto;temporary.close=close
    live=SimpleNamespace(page=original,last_obs='previous observation',_observed_frames={'one':'frame'})
    async def new_page():live.page=temporary;return temporary
    live.context=SimpleNamespace(new_page=new_page)
    m.boss_session=live
    class Browser:
        def __init__(self,*a):self.context=None
        async def start(self):started.append(True)
        async def observe(self,*a):return SimpleNamespace(title='Cloakup readiness',elements=[1])
        async def close(self):closed.append('process')
    class Client:
        async def create(self,**kw):return SimpleNamespace(content=[SimpleNamespace(type='text',text='CLOAKUP_OK')])
    monkeypatch.setattr('cloakup.platform.BrowserSession',Browser)
    async def executor_probe(session):return {'contract':'executor-v1','status':'passed','steps':[],'business_writes':0}
    monkeypatch.setattr('cloakup.executor_check.verify',executor_probe)
    monkeypatch.setattr(m,'model_client',lambda:Client())
    class Harness:
        def __init__(self,*a):pass
        async def json(self,**kw):return {'ready':True}
    monkeypatch.setattr('cloakup.harness_runtime.HarnessPlanner',Harness)
    pages=[]
    async def check_pages(session):
        assert session is live and live.page is original  # 合成测试页已关、业务页已还原后才检查 BOSS 页面
        pages.append(True);return [{'kind':'chat','healthy':True,'needs_admin':False,'has_draft':False},{'kind':'recommend','healthy':True,'needs_admin':False,'has_draft':False}]
    monkeypatch.setattr('cloakup.page_health.check_pages',check_pages)
    report={'id':'d'*32,'status':'running','started_at':time.time(),'signature':environment_signature(),'checks':[]}
    try:
        m.call(preflight(m,report))
        assert report['status']=='passed' and pages==[True]
        assert live.page is original and live.last_obs=='previous observation'
        assert live._observed_frames=={'one':'frame'}
        assert not started and closed==['tab']
    finally:m.boss_session=None;m.close()


@pytest.mark.parametrize('schedule,expected',[(None,'failed'),('closed','passed')])
def test_preflight_reports_where_a_boss_page_is_stuck(tmp_path,monkeypatch,schedule,expected):
    # 11-24 20:40 沟通页卡在启动页：环境检查写明哪一页、卡在哪一步、做了什么；时段外不打开 BOSS 页面
    from cloakup import platform
    m=Workbench(tmp_path)
    live=SimpleNamespace(page=SimpleNamespace(is_closed=lambda:False,url='https://www.zhipin.com/web/chat/index'),context=SimpleNamespace(pages=[]))
    m.boss_session=live
    if schedule:
        m.account_execution.set_task('task',['case'],'paused')
        m.db.put('task','task',{'id':'task','config':{'schedule':{'enabled':True,'timezone':'Asia/Shanghai','weekdays':[],'windows':[{'start':'09:00','end':'12:00'}]}}})
    async def check_pages(session):
        return [{'kind':'chat','healthy':False,'reason':'menu_missing','cause':'content_missing','exhausted':True,'needs_admin':False,'has_draft':False,'steps':['reload','reload','tab_reset','menu_entry']}]
    monkeypatch.setattr('cloakup.page_health.check_pages',check_pages)
    try:
        if expected=='failed':
            with pytest.raises(ValueError) as caught:m.call(platform.boss_pages(m))
            assert '沟通页不正常' in str(caught.value) and '菜单' in str(caught.value)
        else:assert '执行时段' in m.call(platform.boss_pages(m))
    finally:m.boss_session=None;m.close()


def test_retry_preflight_reuses_only_fresh_matching_success_and_browser_pair():
    from cloakup.platform import reusable_preflight
    report={'signature':'current','status':'failed','finished_at':100,
            'checks':[{'key':'model','status':'failed','checked_at':100},
                      {'key':'database','status':'passed','checked_at':98},
                      {'key':'browser','status':'passed','checked_at':99},
                      {'key':'executor','status':'failed','checked_at':100}]}
    reuse=reusable_preflight(report,'current',105)
    assert list(reuse)==['database'] and reuse['database']['checked_at']==98
    assert reuse['database']['reused']
    assert reusable_preflight(report,'changed',105)=={}
    assert reusable_preflight(report,'current',700)=={}
    report['executor']={'status':'passed','contract':'executor-v1'}
    report['checks'][-1]['status']='passed'
    assert set(reusable_preflight(report,'current',105))=={'database','browser','executor'}


def test_task_save_normalizes_members(tmp_path):
    db=Database(tmp_path);store=TaskStore(db)
    members=[{'case_id':'a','weight':3,'outreach':'active'},{'case_id':'b','weight':1,'outreach':'withdrawn'}]
    t=store.save({'config':config(website='https://www.zhipin.com/',engine='boss_sourcing',members=members)})
    saved=store.get(t['id'])['config']
    assert saved['members']==members and saved['case_ids']==['a','b']
    legacy=store.save({'config':config(name='旧任务',scenario='旧寻访',website='https://www.zhipin.com/',engine='boss_sourcing',case_ids=['c'])})
    assert store.get(legacy['id'])['config']['members']==[{'case_id':'c','weight':1,'outreach':'active'}]
    with pytest.raises(ValueError,match='权重'):store.save({'config':config(name='坏任务',scenario='新寻访',website='https://www.zhipin.com/',engine='boss_sourcing',members=[{'case_id':'d','weight':0,'outreach':'active'}])})


def test_task_form_resave_without_members_keeps_weight_and_outreach(tmp_path):
    # 11-24 评审：任务表单只提交 case_ids，不能把撤下的岗位重置为权重 1、参与首聊
    db=Database(tmp_path);store=TaskStore(db)
    members=[{'case_id':'a','weight':3,'outreach':'active'},{'case_id':'b','weight':2,'outreach':'withdrawn'}]
    t=store.save({'config':config(website='https://www.zhipin.com/',engine='boss_sourcing',members=members)})
    again=store.save({'expected_revision':t['revision'],'config':config(website='https://www.zhipin.com/',engine='boss_sourcing',case_ids=['a','b','c'])},t['id'])
    assert again['config']['members']==[*members,{'case_id':'c','weight':1,'outreach':'active'}]


@pytest.mark.parametrize('replies,expected,calls',[(['CLOAKUP_OK'],'passed',1),(['OK?','CLOAKUP_OK'],'passed',2),([TimeoutError,'CLOAKUP_OK'],'passed',2),(['OK?','OK?'],'failed',2)])
def test_preflight_reruns_only_the_model_check_once(tmp_path,monkeypatch,replies,expected,calls):
    # 11-28 快速测试“模型网关响应”偶发失败 3 次，每次管理员只重跑这一项就通过。改为这一项自动只重跑一次，仍不过才判失败；不重跑其他项。
    from cloakup.platform import preflight
    monkeypatch.setenv('ANTHROPIC_API_KEY','test')
    m=Workbench(tmp_path);seen=[]
    class Client:
        async def create(self,**kw):
            reply=replies[len(seen)];seen.append(kw)
            if reply is TimeoutError:raise TimeoutError()
            return SimpleNamespace(content=[SimpleNamespace(type='text',text=reply)])
    monkeypatch.setattr(m,'model_client',lambda:Client())
    reuse={k:{'key':k,'title':k,'status':'passed','checked_at':time.time()} for k in ('database','storage','harness','browser','executor','boss_pages')}
    report={'id':'e'*32,'status':'running','started_at':time.time(),'signature':environment_signature(),'checks':[]}
    try:
        m.call(preflight(m,report,reuse=reuse))
        item=next(c for c in report['checks'] if c['key']=='model')
        assert report['status']==expected and item['status']==expected and len(seen)==calls
        assert len([c for c in report['checks'] if c['key']=='model'])==1
        assert bool(item.get('retried'))==(calls==2)
        if expected=='failed':assert '已自动重跑一次' in item['detail']
    finally:m.close()


@pytest.mark.real_limits
@pytest.mark.parametrize('state',['cooldown','rest','ceiling'])
def test_boss_page_check_opens_nothing_during_cooldown_rest_or_outside_the_ceiling(tmp_path,monkeypatch,state):
    # 11-28 警告后降强度 Fix round 1：环境检查的“BOSS 页面可用”会打开沟通页、推荐页；冷静期、执行器休息、执行时段上限外（没有时段设置的任务也算）都不打开。
    import time
    from cloakup import platform,task_policy as tp
    import cloakup.account_execution as ae
    m=Workbench(tmp_path)
    m.boss_session=SimpleNamespace(page=SimpleNamespace(is_closed=lambda:False,url='https://www.zhipin.com/web/chat/index'),context=SimpleNamespace(pages=[]))
    opened=[]
    async def check_pages(session):opened.append(1);return []
    monkeypatch.setattr('cloakup.page_health.check_pages',check_pages)
    monkeypatch.setattr(tp,'BOSS_WINDOW_CEILING',{**tp.BOSS_WINDOW_CEILING_DEFAULT,'weekdays':[]} if state=='ceiling' else {'enabled':False})
    m.account_execution.set_task('task',['case'],'paused')
    if state=='cooldown':
        member=m.account_execution.members()[0];member['platform_risk']={'text':'外挂','at':time.time(),'level':'hard'};m.db.put('account_task','task',member)
    if state=='rest':m.db.put(ae.DUTY,ae.BOSS_ENV,{'id':ae.BOSS_ENV,'rest_until':time.time()+600})
    try:
        text=m.call(platform.boss_pages(m))
        assert not opened and {'cooldown':'冷静期','rest':'休息','ceiling':'执行时段'}[state] in text and '未打开 BOSS 页面' in text
    finally:m.boss_session=None;m.close()


def test_boss_page_check_opens_nothing_while_a_boss_risk_notice_is_unacknowledged(tmp_path,monkeypatch):
    # 11-29 审阅修复 B1（BOSS 11-28 被警告后）：BOSS 任务因平台风险提示暂停（一般风控，没有冷静期）、管理员还没恢复过时，
    # 环境检查的“BOSS 页面可用”（自动重启、重启后恢复、自动发布都会带起）原来照样打开沟通页、推荐页。现在不打开，只说明原因；管理员恢复任务后照常检查。
    # 猎聘成员的风险提示不影响 BOSS 页面检查；已停止的任务不算。
    import time
    from cloakup import platform
    m=Workbench(tmp_path)
    m.boss_session=SimpleNamespace(page=SimpleNamespace(is_closed=lambda:False,url='https://www.zhipin.com/web/chat/index'),context=SimpleNamespace(pages=[]))
    opened=[]
    async def check_pages(session):opened.append(1);return [{'healthy':True,'has_draft':False,'kind':'chat'},{'healthy':True,'has_draft':False,'kind':'recommend'}]
    monkeypatch.setattr('cloakup.page_health.check_pages',check_pages);monkeypatch.setattr('cloakup.page_health.describe',lambda results:'页面正常')
    def risk(tid,**kw):
        m.account_execution.set_task(tid,['case-'+tid],'running',actor='admin',reason='start_or_resume',**kw)
        m.account_execution.set_task(tid,['case-'+tid],'paused',actor='system',reason='platform_risk_notice',**kw)
        member=next(x for x in m.account_execution.members() if x['id']==tid);member['platform_risk']={'text':'操作过于频繁','at':time.time(),'level':'general'};m.db.put('account_task',tid,member)
    try:
        risk('lp',env='liepin:default')
        assert m.call(platform.boss_pages(m))=='页面正常' and len(opened)==1  # 只有猎聘成员有风险提示：BOSS 页面检查照常
        risk('task')
        text=m.call(platform.boss_pages(m))
        assert len(opened)==1 and '风险提示' in text and '管理员' in text and '未打开 BOSS 页面' in text
        m.account_execution.set_task('task',['case-task'],'stopped',actor='admin',reason='stop')
        assert m.call(platform.boss_pages(m))=='页面正常' and len(opened)==2  # 已停止的任务不会再恢复，不算
        risk('task2')
        assert '未打开 BOSS 页面' in m.call(platform.boss_pages(m)) and len(opened)==2
        time.sleep(0.01);m.account_execution.set_task('task2',['case-task2'],'running',actor='admin',reason='start_or_resume')
        m.account_execution.set_task('task2',['case-task2'],'paused',actor='admin',reason='pause')
        assert m.call(platform.boss_pages(m))=='页面正常' and len(opened)==3  # 管理员恢复过：照常检查
    finally:m.boss_session=None;m.close()


# ---- 11-29 猎聘第 2 批 Task 9：任务范围按场景登记的平台比对，不再精确比较主机名。 ----
def test_scope_matches_by_platform_hosts(tmp_path):
    store=TaskStore(Database(tmp_path))
    lp=dict(name='猎聘寻访',scenario='候选人寻访与跟进',goal='持续取得简历',engine='liepin_sourcing',case_ids=['a'*32])
    first=store.save({'config':{**lp,'website':'https://www.liepin.com/'}})
    for website in ('https://h.liepin.com/','https://liepin.com/'):
        with pytest.raises(ValueError,match='同一网站与场景已有任务「猎聘寻访」'):store.save({'config':{**lp,'website':website,'name':'另一个'}})
    assert TaskStore._scope(first)==TaskStore._scope({'config':{'website':'https://h.liepin.com/x','scenario':'候选人寻访与跟进'}})
    # 不同平台、不同场景各是一个范围；BOSS 照旧。
    assert TaskStore._scope(first)!=TaskStore._scope({'config':{'website':'https://www.zhipin.com/','scenario':'候选人寻访与跟进'}})
    assert TaskStore._scope(first)!=TaskStore._scope({'config':{'website':'https://h.liepin.com/','scenario':'别的场景'}})
    assert TaskStore._scope({'config':{'website':'https://www.zhipin.com/','scenario':'s'}})==TaskStore._scope({'config':{'website':'https://zhipin.com/','scenario':'s'}})
    # 没登记的网站仍按主机名精确比较。
    assert TaskStore._scope({'config':{'website':'https://books.toscrape.com/','scenario':'s'}})!=TaskStore._scope({'config':{'website':'https://www.books.toscrape.com/','scenario':'s'}})


def test_import_cases_joins_the_liepin_task_whatever_its_host(tmp_path):
    # 导入岗位按平台范围找任务：猎聘任务网站写的是 www.liepin.com，场景登记的是 h.liepin.com，也并入同一任务。
    db=Database(tmp_path);store=TaskStore(db)
    task=store.save({'config':dict(name='猎聘寻访',website='https://www.liepin.com/',scenario='候选人寻访与跟进',goal='持续取得简历',engine='liepin_sourcing',case_ids=['a'*32])})
    case={'id':'c'*32,'platform':'liepin','job':{'url':'https://h.liepin.com/job/showlistpage','label':'寻访顾问','snapshot':{'title':'寻访顾问'}}}
    assert store.import_cases([case])==[] and store.get(task['id'])['config']['case_ids']==['a'*32,'c'*32] and len(db.list('task'))==1


def test_preflight_survives_a_guarded_rmtree_on_the_probe_profile_issue39_12_20(tmp_path,monkeypatch):
    # 12-20 issue #39 现场 10:11：清理 preflight 浏览器资料目录时沙箱 shim 抛 SystemExit(1)，在事件循环线程里打断 run_forever，服务退出重启。
    from cloakup.platform import preflight
    monkeypatch.setenv('ANTHROPIC_API_KEY','test');monkeypatch.setenv('CLOAKBROWSER_LICENSE_KEY','test')
    def guarded(*a,**k):raise SystemExit(1)
    m=Workbench(tmp_path)
    class Client:
        async def create(self,**kw):return SimpleNamespace(content=[SimpleNamespace(type='text',text='CLOAKUP_OK')])
    class Browser:
        def __init__(self,cfg,*a):self.page=self
        async def start(self):pass
        async def goto(self,url):pass
        async def observe(self,*a):return SimpleNamespace(title='Cloakup readiness',elements=[1])
        async def close(self):pass
    monkeypatch.setattr('cloakup.platform.BrowserSession',Browser)
    async def executor_probe(session):return {'contract':'executor-v1','status':'passed','steps':[],'business_writes':0}
    monkeypatch.setattr('cloakup.executor_check.verify',executor_probe)
    monkeypatch.setattr(m,'model_client',lambda:Client())
    class Harness:
        def __init__(self,*a):pass
        async def json(self,**kw):return {'ready':True}
    monkeypatch.setattr('cloakup.harness_runtime.HarnessPlanner',Harness)
    monkeypatch.setattr('shutil.rmtree',guarded)
    report={'id':'d'*32,'status':'running','started_at':time.time(),'signature':environment_signature(),'checks':[]}
    try:
        m.call(preflight(m,report))
        assert report['status']=='passed' and m.thread.is_alive()
        assert m.call(asyncio.sleep(0,result='alive'))=='alive'
    finally:m.close()
