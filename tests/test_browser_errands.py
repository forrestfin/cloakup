"""11-25 Task 7：读取/绑定 BOSS 岗位的浏览器代办。执行器运行中只在安全点、执行时段内做，一轮一条；失败只标记这一条。"""
import asyncio
import time
from types import SimpleNamespace as NS

import pytest

from cloakup import boss_jobs as bj
from cloakup import browser_errands as be
from cloakup.account_execution import AccountExecution
from cloakup.attention import AttentionStore
from cloakup.platform import TaskStore
from cloakup.sourcing import CaseStore, SourcingError
from cloakup.storage import Database

ID_A='abcDEF123456~~';ID_B='xyzXYZ987654__';ID_C='qwePOI555666--'
CLOSED={'enabled':True,'timezone':'Asia/Shanghai','weekdays':[],'windows':[{'start':'09:00','end':'10:00'}]}


class Session:
    def __init__(self):self.navigations=[];self.page=NS(url=bj.CHAT_URL,frames=[])
    async def navigate(self,url):self.navigations.append(url);self.page.url=url


@pytest.fixture
def env(tmp_path,monkeypatch):
    db=Database(tmp_path);cases=CaseStore(tmp_path,db);store=TaskStore(db);account=AccountExecution(db)
    bound=cases.create(bj.job_url(ID_B),'交付顾问');cases.bind_job(bound,{'title':'交付顾问','requirements':'职业要求'});bound['search_plan']={'greeting':'您好'};cases.save(bound)
    other=cases.create(bj.job_url(ID_C),'运营专员');cases.bind_job(other,{'title':'运营专员','requirements':'职业要求'});other['search_plan']={'greeting':'您好'};cases.save(other)
    task=store.save({'config':{'name':'寻访任务','website':'https://www.zhipin.com/','scenario':'寻访','goal':'取得简历','engine':'boss_sourcing','case_ids':[bound['id']],'schedule':{'enabled':False}}})
    # 同一网站只能有一个寻访任务；另一个任务直接写库，只用来标注“由其他任务管理”。
    task2={**task,'id':'2'*32,'config':{**task['config'],'name':'另一任务','case_ids':[other['id']]}};db.put('task',task2['id'],task2)
    account.set_task(task['id'],[bound['id']],'running');account.set_task(task2['id'],[other['id']],'paused')
    state={'busy':None,'created':[],'events':[],'binds':[],'bind_error':None,'read_error':None,'stub_error':None,'chat':{'healthy':True,'reason':None,'has_draft':False}}
    async def create(body):state['created'].append(body);return {'id':'r'*32}
    async def bind_boss_job(job,session,url,case_id=None,encrypt_id=None):
        state['binds'].append((url,case_id))
        if state['bind_error']:raise state['bind_error']
        case=cases.load(case_id) if case_id else cases.create(url,'数据顾问')
        cases.bind_job(case,{'title':'数据顾问','requirements':'职业要求'})
        if state['stub_error']:raise state['stub_error']  # 已建档、计划草稿未生成
        case=cases.load(case['id']);case['search_plan']={'greeting':'您好'};cases.save(case)
        return {'case_id':case['id'],'job_title':'数据顾问','summary':'岗位已绑定'}
    manager=NS(root=tmp_path,db=db,cases=cases,definitions=store,account_execution=account,busy=lambda:state['busy'],create=create,jobs={},
               bind_boss_job=bind_boss_job,event=lambda job,kind,message:state['events'].append(message),persist=lambda job:None)
    async def read_published(session):
        if state['read_error']:raise state['read_error']
        await session.navigate(bj.CHAT_URL)
        return {'jobs':[{'encrypt_id':ID_A,'title':'数据顾问','detail':'上海','status':'open','status_text':'开放中','recommendable':True,'option_text':'数据顾问 上海'},
                        {'encrypt_id':ID_B,'title':'交付顾问','detail':'北京','status':'open','status_text':'开放中','recommendable':True,'option_text':'交付顾问 北京'},
                        {'encrypt_id':ID_C,'title':'运营专员','detail':'杭州','status':'open','status_text':'开放中','recommendable':True,'option_text':'运营专员 杭州'},
                        {'encrypt_id':None,'title':'测试岗','detail':'深圳','status':'open','status_text':'开放中','recommendable':False,'option_text':None}],
                'read_at':time.time(),'truncated':False,'option_count':3,'row_count':4}
    async def guard(session):return None
    async def check(session,kind):assert kind=='chat';state.setdefault('checks',0);state['checks']+=1;return state['chat']
    from cloakup import page_health
    monkeypatch.setattr(bj,'read_published',read_published);monkeypatch.setattr(bj,'_guard',guard);monkeypatch.setattr(page_health,'check',check)
    monkeypatch.setenv('ANTHROPIC_API_KEY','test-key')
    return NS(m=manager,state=state,task=task,task2=task2,bound=bound,other=other,db=db)


def executor(**extra):return {'id':'e'*32,'account_runner':True,'status':'running',**extra}


async def _read(env):
    env.state['busy']=executor()
    await be.request_refresh(env.m)
    return await be.at_safe_point(env.m,env.state['busy'],Session())


async def test_refresh_runs_directly_when_no_executor(env):
    record=await be.request_refresh(env.m)
    assert record['kind']=='job_list' and record['status']=='pending'
    assert env.state['created']==[{'mode':'boss_errand','params':{}}]


async def test_refresh_waits_for_the_executor_safe_point(env):
    env.state['busy']=executor()
    record=await be.request_refresh(env.m)
    assert record['status']=='pending' and env.state['created']==[]
    again=await be.request_refresh(env.m)
    assert again['id']==record['id']  # 同一读取只排一条


async def test_refresh_is_refused_while_another_browser_operation_runs(env):
    env.state['busy']={'id':'x'*32,'mode':'boss_contact','status':'running'}
    with pytest.raises(ValueError,match='浏览器'):await be.request_refresh(env.m)
    assert env.db.list(be.KIND)==[]


async def test_safe_point_runs_one_errand_per_cycle_and_returns_to_chat(env):
    env.state['busy']=executor()
    await be.request_refresh(env.m);await be.request_refresh(env.m)
    done=await be.at_safe_point(env.m,env.state['busy'],Session())
    assert [r['status'] for r in done]==['done'] and be.latest(env.db)['jobs'][0]['encrypt_id']==ID_A
    assert any('浏览器代办已完成' in e for e in env.state['events'])


async def test_job_maintenance_runs_at_the_safe_point_outside_the_execution_window_12_06(env):
    # 12-06 管理员：加入岗位（读职位列表、绑定职位、读 JD）非常低频、属于维护，任何时候都可以做，不受执行时段限制；
    # 冷静期、未确认的风险提示与页面问题暂停、休息、页面预算照旧拦（另有测试）。首聊演练不是维护，仍只在执行时段内做。
    for t in (env.task,env.task2):
        current=env.db.get('task',t['id']);env.db.put('task',t['id'],{**current,'config':{**current['config'],'schedule':CLOSED}})
    env.state['busy']=executor()
    record=await be.request_refresh(env.m)
    assert [r['status'] for r in await be.at_safe_point(env.m,env.state['busy'],Session())]==['done']
    assert env.db.get(be.KIND,record['id'])['status']=='done' and be.MAINTENANCE_KINDS=={'job_list','job_bind','jd_read','search_options'} and be.REHEARSAL not in be.MAINTENANCE_KINDS


async def test_safe_point_skips_during_manual_takeover_or_a_held_browser_lock(env):
    env.state['busy']=executor(manual_takeover=True)
    await be.request_refresh(env.m)
    assert await be.at_safe_point(env.m,env.state['busy'],Session())==[]
    env.m._browser_diagnostic_lock=asyncio.Lock()
    async with env.m._browser_diagnostic_lock:
        assert await be.at_safe_point(env.m,executor(),Session())==[]


async def test_errands_wait_while_the_page_budget_is_used_up(env,monkeypatch):
    # 11-28 第二批 D：管理员登记的浏览器代办也计入账号页面操作预算；预算用完时代办保持排队，不做一半、不记失败。
    used={'exhausted':'hour','next_at':9e9,'hour_used':150,'day_used':150,'hour_limit':150,'day_limit':1500}
    monkeypatch.setattr(env.m.account_execution,'action_budget',lambda now=None:used)
    env.state['busy']=executor()
    record=await be.request_refresh(env.m)
    assert await be.at_safe_point(env.m,env.state['busy'],Session())==[]
    assert env.db.get(be.KIND,record['id'])['status']=='pending'
    env.state['busy']=None
    result=await be.run_direct(env.m,{'id':'d'*32},Session())
    assert result['status']=='succeeded' and '页面操作已达上限' in result['summary'] and result['errand_ids']==[]
    assert env.db.get(be.KIND,record['id'])['status']=='pending'


async def test_errands_wait_for_page_budget_headroom_and_a_budget_refusal_puts_the_errand_back(env,monkeypatch):
    # 11-28 二批终审：代办要连着做完（读岗位列表、打开岗位、读 JD）。本小时或今天剩下的页面操作不到 ACTION_HEADROOM 次就不开始；
    # 做到一半被预算拦下时放回排队（pending），不记失败、不生成失败待办。
    from cloakup.account_execution import ACTION_HEADROOM,ActionBudgetExhausted
    used={'exhausted':None,'next_at':None,'hour_used':150-ACTION_HEADROOM+1,'day_used':200,'hour_limit':150,'day_limit':1500}
    monkeypatch.setattr(env.m.account_execution,'action_budget',lambda now=None:used)
    env.state['busy']=executor()
    record=await be.request_refresh(env.m)
    assert await be.at_safe_point(env.m,env.state['busy'],Session())==[]
    assert env.db.get(be.KIND,record['id'])['status']=='pending'
    env.state['busy']=None
    result=await be.run_direct(env.m,{'id':'d'*32},Session())
    assert result['status']=='succeeded' and result['errand_ids']==[] and str(ACTION_HEADROOM) in result['summary']
    used['hour_used']=0
    env.state['read_error']=ActionBudgetExhausted('hour',9e9)
    env.state['busy']=executor()
    assert await be.at_safe_point(env.m,env.state['busy'],Session())==[]
    assert env.db.get(be.KIND,record['id'])['status']=='pending' and not any('浏览器代办未完成' in e for e in env.state['events'])


async def test_bind_accepts_only_recommendable_unbound_ids_from_the_latest_read(env):
    with pytest.raises(ValueError,match='刷新'):await be.request_bind(env.m,{'encrypt_ids':[ID_A]})
    await _read(env)
    with pytest.raises(ValueError,match='已绑定'):await be.request_bind(env.m,{'encrypt_ids':[ID_B]})
    with pytest.raises(ValueError,match='最近一次'):await be.request_bind(env.m,{'encrypt_ids':['zzzzzz999999']})
    with pytest.raises(ValueError):await be.request_bind(env.m,{'encrypt_ids':[]})
    with pytest.raises(ValueError):await be.request_bind(env.m,{'encrypt_ids':['bad"id']})
    records=await be.request_bind(env.m,{'encrypt_ids':[ID_A]})
    assert [r['kind'] for r in records]==['job_bind'] and records[0]['job_url']==bj.job_url(ID_A) and records[0]['title']=='数据顾问'
    with pytest.raises(ValueError,match='等待执行'):await be.request_bind(env.m,{'encrypt_ids':[ID_A]})


async def test_bind_runs_through_the_existing_binding_and_marks_the_errand_done(env):
    await _read(env)
    await be.request_bind(env.m,{'encrypt_ids':[ID_A]})
    session=Session()
    done=await be.at_safe_point(env.m,env.state['busy'],session)
    assert env.state['binds']==[(bj.job_url(ID_A),None)] and done[0]['status']=='done' and done[0]['result']['case_id']
    assert session.navigations[-1]==bj.CHAT_URL
    view=be.view(env.m)
    assert next(j for j in view['jobs'] if j['encrypt_id']==ID_A)['bound_case_id']==done[0]['result']['case_id']


async def test_failure_marks_only_that_errand_and_opens_a_todo_that_retry_closes(env):
    await _read(env)
    env.state['bind_error']=SourcingError('岗位名称或完整 JD 未读到')
    first=(await be.request_bind(env.m,{'encrypt_ids':[ID_A]}))[0]
    await be.request_refresh(env.m)
    done=await be.at_safe_point(env.m,env.state['busy'],Session())
    assert done[0]['status']=='failed' and 'JD 未读到' in done[0]['error']
    assert [r['status'] for r in env.db.list(be.KIND) if r['kind']=='job_list' and r['status']!='done']==[]  # 12-18：绑定排着时刷新不再多排一条读取
    assert any('浏览器代办未完成' in e for e in env.state['events'])
    todos=[t for t in AttentionStore(env.db).reconcile([],env.m.cases.list()) if t['kind']=='browser_errand']
    assert len(todos)==1 and '数据顾问' in todos[0]['detail'] and 'JD 未读到' in todos[0]['detail'] and todos[0]['status']=='pending'
    env.state['bind_error']=None
    retry=(await be.request_bind(env.m,{'encrypt_ids':[ID_A]}))[0]
    assert retry['id']!=first['id']
    todo=next(t for t in AttentionStore(env.db).reconcile([],env.m.cases.list()) if t['kind']=='browser_errand')
    assert todo['status']=='resolved'


async def test_page_level_problem_fails_the_errand_and_stops_the_executor(env):
    env.state['busy']=executor()
    record=await be.request_refresh(env.m)
    env.state['read_error']=SourcingError('BOSS 已显示登录表单，请在专用窗口重新登录后继续；未读取岗位')
    with pytest.raises(SourcingError,match='登录'):await be.at_safe_point(env.m,env.state['busy'],Session())
    assert env.db.get(be.KIND,record['id'])['status']=='failed'


async def test_direct_run_processes_every_pending_errand(env):
    env.state['busy']=None
    await be.request_refresh(env.m)
    env.state['busy']={'id':'r'*32,'mode':'boss_errand','status':'running'}
    result=await be.run_direct(env.m,env.state['busy'],Session())
    assert result['status']=='succeeded' and be.latest(env.db)
    await be.request_bind(env.m,{'encrypt_ids':[ID_A]})  # 代办运行中：排队，由同一运行接着做
    result=await be.run_direct(env.m,env.state['busy'],Session())
    assert result['status']=='succeeded' and all(r['status']=='done' for r in env.db.list(be.KIND))


async def test_view_annotates_bound_task_ownership_and_unrecommendable_rows(env):
    await _read(env)
    view=be.view(env.m,env.task['id'])
    jobs={j['title']:j for j in view['jobs']}
    assert jobs['交付顾问']['bound_case_id']==env.bound['id'] and jobs['交付顾问']['in_task'] and not jobs['交付顾问']['other_task']
    assert jobs['运营专员']['other_task'] and not jobs['运营专员']['in_task'] and not jobs['运营专员']['bindable']
    assert jobs['数据顾问']['bindable'] and not jobs['测试岗']['bindable'] and jobs['测试岗']['recommendable'] is False
    assert view['read_at'] and view['pending']==[]


async def test_standby_executor_runs_an_errand_at_its_safe_point(env,monkeypatch):
    from cloakup import autopilot as ap
    env.m.account_execution.set_task(env.task['id'],[env.bound['id']],'paused')
    class EndIdle(Exception):pass
    async def sleep(n):raise EndIdle
    async def checkpoint(job):pass
    monkeypatch.setattr(ap.asyncio,'sleep',sleep);env.m.checkpoint=checkpoint
    env.state['busy']=executor()
    record=await be.request_refresh(env.m)
    with pytest.raises(EndIdle):await ap.run_account_executor(env.m,{'id':'e'*32,'params':{}},Session())
    assert env.db.get(be.KIND,record['id'])['status']=='done'


async def test_running_executor_does_one_errand_before_the_inbox_pass(env,monkeypatch):
    from cloakup import autopilot as ap
    order=[]
    class EndPass(Exception):pass
    async def sleep(n):raise EndPass
    async def checkpoint(job):pass
    async def health(session):order.append('health')
    async def sync(manager,job,session,case):order.append('sync');return 1
    async def read_published(session):order.append('errand');raise SourcingError('职位管理列表未加载出来，未读取岗位')
    monkeypatch.setattr(ap.asyncio,'sleep',sleep);monkeypatch.setattr(ap,'check_page_health',health);monkeypatch.setattr(ap,'sync_and_follow',sync)
    monkeypatch.setattr(bj,'read_published',read_published);env.m.checkpoint=checkpoint
    monkeypatch.setattr(env.m.account_execution,'can_send',lambda cid:True)
    env.state['busy']=executor()
    record=await be.request_refresh(env.m)
    with pytest.raises(EndPass):await ap.run_account_executor(env.m,{'id':'e'*32,'params':{'new_contacts':False}},Session())
    # 非页面级失败只标记这一条，收件照常
    assert order[:3]==['errand','health','sync'] and env.db.get(be.KIND,record['id'])['status']=='failed'


async def test_errand_waiting_too_long_opens_a_todo_that_closes_once_done(env):
    env.state['busy']=executor()
    record=await be.request_refresh(env.m)
    env.db.put(be.KIND,record['id'],{**record,'at':time.time()-be.STUCK_SECONDS-5})
    assert any(t['kind']=='browser_errand_stuck' for t in AttentionStore(env.db).reconcile([],env.m.cases.list()))
    await be.at_safe_point(env.m,env.state['busy'],Session())
    assert next(t for t in AttentionStore(env.db).reconcile([],env.m.cases.list()) if t['kind']=='browser_errand_stuck')['status']=='resolved'


DRAFT={'healthy':True,'reason':None,'has_draft':True}


async def test_draft_on_chat_page_blocks_errand_in_standby(env,monkeypatch):
    # 11-25 审阅：任务因草稿暂停时管理员点刷新——代办不能先跳转把沟通页未发送的草稿冲掉（约束 5）。
    from cloakup import autopilot as ap
    env.m.account_execution.set_task(env.task['id'],[env.bound['id']],'paused')
    class EndIdle(Exception):pass
    async def sleep(n):raise EndIdle
    async def checkpoint(job):pass
    monkeypatch.setattr(ap.asyncio,'sleep',sleep);env.m.checkpoint=checkpoint
    env.state['busy']=executor();env.state['chat']=DRAFT
    record=await be.request_refresh(env.m);session=Session()
    with pytest.raises(EndIdle):await ap.run_account_executor(env.m,{'id':'e'*32,'params':{}},session)
    saved=env.db.get(be.KIND,record['id'])
    assert session.navigations==[] and saved['status']=='failed' and '草稿' in saved['error']


async def test_draft_on_chat_page_blocks_errand_in_running_cycle(env,monkeypatch):
    # 11-25 审阅：运行中同样先只读检查沟通页，有草稿就不离开页面，收件照常。
    from cloakup import autopilot as ap
    class EndPass(Exception):pass
    async def sleep(n):raise EndPass
    async def checkpoint(job):pass
    async def health(session):pass
    async def sync(manager,job,session,case):return 1
    monkeypatch.setattr(ap.asyncio,'sleep',sleep);monkeypatch.setattr(ap,'check_page_health',health);monkeypatch.setattr(ap,'sync_and_follow',sync)
    monkeypatch.setattr(env.m.account_execution,'can_send',lambda cid:True);env.m.checkpoint=checkpoint
    env.state['busy']=executor();env.state['chat']=DRAFT
    record=await be.request_refresh(env.m);session=Session()
    with pytest.raises(EndPass):await ap.run_account_executor(env.m,{'id':'e'*32,'params':{'new_contacts':False}},session)
    assert session.navigations==[] and env.db.get(be.KIND,record['id'])['status']=='failed'


async def test_direct_run_checks_the_chat_page_before_leaving_it(env):
    # 11-25 审阅：没有执行器时同样先查草稿；读不出页面就留着排队，不跳转。
    await be.request_refresh(env.m)
    env.state['chat']={'healthy':False,'reason':'unreadable','has_draft':False}
    session=Session();job={'id':'r'*32,'mode':'boss_errand'}
    await be.run_direct(env.m,job,session)
    assert session.navigations==[] and [r['status'] for r in env.db.list(be.KIND)]==['pending']
    env.state['chat']=DRAFT
    await be.run_direct(env.m,job,session)
    assert session.navigations==[] and [r['status'] for r in env.db.list(be.KIND)]==['failed']


async def test_login_seen_before_leaving_chat_stays_page_level(env):
    # 11-25 审阅：起跳前发现掉登录，按页面级问题停止，不跳转。
    env.state['busy']=executor();env.state['chat']={'healthy':False,'reason':'login_required','has_draft':False}
    record=await be.request_refresh(env.m);session=Session()
    with pytest.raises(SourcingError,match='登录'):await be.at_safe_point(env.m,env.state['busy'],session)
    assert session.navigations==[] and env.db.get(be.KIND,record['id'])['status']=='failed'


async def test_half_finished_bind_can_be_retried_and_resumes_the_stub(env):
    # 11-25 审阅：建档后、计划草稿前失败（JD 不全、模型超时）留下的半成品不算已绑定；重试接着用这份档案，不另建。
    await _read(env)
    env.state['stub_error']=SourcingError('模型调用超时')
    await be.request_bind(env.m,{'encrypt_ids':[ID_A]})
    done=await be.at_safe_point(env.m,env.state['busy'],Session())
    assert done[0]['status']=='failed'
    stub=next(c for c in env.m.cases.list() if c['job']['url']==bj.job_url(ID_A))
    assert next(j for j in be.view(env.m)['jobs'] if j['encrypt_id']==ID_A)['bindable']
    env.state['stub_error']=None
    await be.request_bind(env.m,{'encrypt_ids':[ID_A]})
    done=await be.at_safe_point(env.m,env.state['busy'],Session())
    assert done[0]['status']=='done' and done[0]['result']['case_id']==stub['id'] and env.state['binds'][-1]==(bj.job_url(ID_A),stub['id'])
    assert sum(c['job']['url']==bj.job_url(ID_A) for c in env.m.cases.list())==1
    assert not [t for t in AttentionStore(env.db).reconcile([],env.m.cases.list()) if t['kind']=='browser_errand' and t['status']!='resolved']


async def _five_binds(env,monkeypatch):
    await _read(env);env.state['busy']=None
    jobs=be.latest(env.db)
    extra=[{'encrypt_id':'more%08dxx'%i,'title':'岗位'+str(i),'detail':None,'status':'open','status_text':'','recommendable':True,'option_text':'岗位'+str(i)} for i in range(5)]
    env.db.put(be.LIST,be.LIST_ID,{**jobs,'jobs':jobs['jobs']+extra})
    await be.request_bind(env.m,{'encrypt_ids':[j['encrypt_id'] for j in extra]})


async def test_direct_run_is_capped_and_only_takes_records_present_at_start(env,monkeypatch):
    # 11-25 审阅：没有执行器时一次运行最多做 3 个绑定，剩下的留给执行器或下一次请求，不长时间占着浏览器。
    await _five_binds(env,monkeypatch)
    job={'id':'r'*32,'mode':'boss_errand'};env.state['busy']=job
    result=await be.run_direct(env.m,job,Session())
    statuses=[r['status'] for r in env.db.list(be.KIND) if r['kind']=='job_bind']
    assert statuses.count('done')==be.DIRECT_BINDS and statuses.count('pending')==5-be.DIRECT_BINDS and '排队' in result['summary']


async def test_direct_run_leaves_late_requests_to_a_follow_up_run(env):
    # 11-25 审阅：运行快结束时登记的代办不能被丢下——运行结束后浏览器空闲就再起一次（同样有上限）。
    await _read(env);env.state['busy']=None
    await be.request_refresh(env.m)
    job={'id':'r'*32,'mode':'boss_errand'};env.state['busy']=job
    original=bj.read_published
    async def read_then_late_request(session):
        result=await original(session);await be.request_bind(env.m,{'encrypt_ids':[ID_A]});return result
    bj.read_published=read_then_late_request
    try:await be.run_direct(env.m,job,Session())
    finally:bj.read_published=original
    assert [r['status'] for r in sorted(env.db.list(be.KIND),key=lambda r:r['at'])]==['done','done','pending']
    env.state['busy']=None;env.state['created'].clear()
    await be.after_run(env.m,job)
    assert env.state['created']==[{'mode':'boss_errand','params':{}}]


async def test_run_that_never_reached_the_queue_does_not_start_another(env):
    # 11-26 09:33 现场：CloakBrowser 授权未通过，浏览器起不来，run_direct 没跑到、没有快照；
    # after_run 把所有排队代办都当成“新登记”，每 35 秒再起一次，一直重试授权。起不来的运行不续跑。
    await _read(env);env.state['busy']=None
    await be.request_refresh(env.m)
    job={'id':'r'*32,'mode':'boss_errand','status':'failed'};env.state['created'].clear()
    await be.after_run(env.m,job)
    assert env.state['created']==[]


async def test_direct_maintenance_runs_outside_the_execution_window_12_06(env):
    # 11-25 审阅原来：没有执行器时也只在执行时段内操作网站。12-06 管理员：岗位维护任何时候都可以，没有执行器时照样直接起一次只读操作。
    for t in (env.task,env.task2):
        current=env.db.get('task',t['id']);env.db.put('task',t['id'],{**current,'config':{**current['config'],'schedule':CLOSED}})
    record=await be.request_refresh(env.m)
    assert record['status']=='pending' and env.state['created']==[{'mode':'boss_errand','params':{}}]


def test_window_needs_a_running_task_window_and_defaults_when_no_task(env):
    # 11-25 审阅：有运行中的任务时看运行中任务的时段；没有任务时按默认时段，而不是不限。
    running=env.db.get('task',env.task['id']);env.db.put('task',env.task['id'],{**running,'config':{**running['config'],'schedule':CLOSED}})
    assert not be.window_open(env.m)  # 暂停任务的时段（全天）不算
    for t in (env.task,env.task2):env.m.account_execution.set_task(t['id'],[],'stopped')
    from datetime import datetime
    from zoneinfo import ZoneInfo
    night=datetime(2026,11,25,3,0,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp();noon=datetime(2026,11,25,10,0,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
    assert not be.window_open(env.m,night) and be.window_open(env.m,noon)


async def test_interrupted_running_errand_is_settled_and_gets_a_todo(env):
    # 11-25 审阅：服务重启或运行结束时停在 running 的代办，不能一直显示“绑定中”。
    env.state['busy']=executor()
    record=await be.request_refresh(env.m)
    env.db.put(be.KIND,record['id'],{**record,'status':'running','run_id':'x'*32})
    todos=[t for t in AttentionStore(env.db).reconcile([],env.m.cases.list()) if t['kind']=='browser_errand']
    assert len(todos)==1 and '中断' in todos[0]['detail']
    be.settle(env.m)
    saved=env.db.get(be.KIND,record['id'])
    assert saved['status']=='failed' and '中断' in saved['error'] and be.view(env.m)['pending']==[]


async def test_stuck_todo_waits_quietly_outside_the_window(env):
    # 11-25 审阅：时段外排队是正常等待，不提醒；进入时段仍未执行才提醒，并说明时段内会执行。
    env.state['busy']=executor()
    record=await be.request_refresh(env.m)
    env.db.put(be.KIND,record['id'],{**record,'at':time.time()-be.STUCK_SECONDS-5})
    for t in (env.task,env.task2):
        current=env.db.get('task',t['id']);env.db.put('task',t['id'],{**current,'config':{**current['config'],'schedule':CLOSED}})
    assert not [t for t in AttentionStore(env.db).reconcile([],env.m.cases.list()) if t['kind']=='browser_errand_stuck']


def test_errands_wait_during_the_hard_risk_cooldown():
    # 11-28 警告后降强度：硬风控冷静期内账号不做任何自动操作，浏览器代办同样不做（保持排队）。
    import time
    from types import SimpleNamespace as NS
    members=[{'id':'t','status':'paused','platform_risk':{'text':'外挂','at':time.time(),'level':'hard'}}]
    db=NS(list=lambda kind:members,get=lambda kind,key:{'config':{'schedule':{'enabled':False}}})
    assert not be.window_open_db(db)
    members[0]['platform_risk']['at']=time.time()-5*86400
    assert be.window_open_db(db)


def test_errand_summary_names_navigations_when_that_is_the_shortfall():
    # 11-28 警告后降强度 Fix round 1：代办因整页跳转子预算不够而排队时，说明写的是“页面操作已达上限或剩下不到 10 次”，对不上。
    from types import SimpleNamespace as NS
    account=NS(navigation_room=lambda need:False,budget_shortfall=lambda need:None)
    assert be.budget_exhausted(NS(account_execution=account))=='navigate'
    import inspect
    assert '整页跳转' in inspect.getsource(be.run_direct)


# ---- 11-29 猎聘第 2 批 Task 8：代办按平台执行。记录上的 platform 默认 boss（旧记录不迁移）；执行器只做自己平台的代办，只读平台只做读取、绑定职位。 ----
LP_A='12345678';LP_B='87654321'


class LiepinSession:
    platform='liepin'
    def __init__(self):self.navigations=[];self.page=NS(url='https://h.liepin.com/im/showmsgnewpage',frames=[])
    async def navigate(self,url):self.navigations.append(url);self.page.url=url


@pytest.fixture
def liepin(env,liepin_adapter,monkeypatch):
    """猎聘替身：职位列表读两个职位，离开沟通页前的检查默认放行；记下读取次数。"""
    import dataclasses
    from cloakup import sourcing_platform as sp
    calls={'reads':0,'blocker':None}
    async def read_published(session):
        calls['reads']+=1
        return {'jobs':[{'encrypt_id':LP_A,'title':'测试职位A','city':'示例城市甲','detail':'示例城市甲','status':'正在发布','status_text':'正在发布','recommendable':True,'option_text':None},
                        {'encrypt_id':LP_B,'title':'测试职位B','city':'','detail':None,'status':'正在发布','status_text':'正在发布','recommendable':True,'option_text':None}],
                'read_at':time.time(),'truncated':False,'option_count':2,'row_count':2,'total_rows':2}
    async def chat_blocker(session):return calls['blocker']
    # 11-30 Task 3：职位详情（JD）读取替身；detail 可换成异常或别的快照。
    calls.update(details=[],detail={'title':'测试职位A','company':'示例企业甲','location':'示例城市甲','requirements':'工作年限：5-10年\n岗位职责：负责示例业务'})
    async def read_job_detail(session,encrypt_id):
        calls['details'].append(encrypt_id)
        if isinstance(calls['detail'],Exception):raise calls['detail']
        return dict(calls['detail'])
    from cloakup import liepin_jobs
    jobs=NS(read_published=read_published,chat_blocker=chat_blocker,read_job_detail=read_job_detail,CHAT_URL=liepin_jobs.CHAT_URL,JOB_ID=liepin_jobs.JOB_ID)
    monkeypatch.setitem(sp._ADAPTERS,'liepin',dataclasses.replace(liepin_adapter,jobs=jobs))
    case=env.m.cases.create('https://h.liepin.com/job/showlistpage','猎聘岗位');case['platform']='liepin';env.m.cases.save(case)
    # 终审 Important 3 起代办时段按平台看：猎聘执行器在跑意味着有一个运行中的猎聘任务（时段不限，与 BOSS 任务一样）。
    lp_task={'id':'3'*32,'config':{'name':'猎聘任务','engine':'liepin_sourcing','case_ids':[case['id']],'schedule':{'enabled':False}}};env.db.put('task',lp_task['id'],lp_task)
    env.m.account_execution.set_task(lp_task['id'],[case['id']],'running',env='liepin:default')
    # 12-01 3a 终审 C1：可写猎聘的在跑成员没绑定发布版本按 release_changed 不放行；这里代表已发布的猎聘任务（发布门槛另有用例）。
    member=env.db.get('account_task',lp_task['id']);env.db.put('account_task',lp_task['id'],{**member,'release_id':'w'*32})
    return NS(calls=calls,case=case)


def _record(env,kind='job_list',**fields):
    record={'id':__import__('uuid').uuid4().hex,'kind':kind,'status':'pending','at':time.time(),'actor':'admin',**fields}
    env.db.put(be.KIND,record['id'],record);return record


async def test_boss_runner_skips_liepin_errand(env,liepin):
    lp=_record(env,platform='liepin');old=_record(env)  # 旧记录没有 platform：按 BOSS
    done=await be.at_safe_point(env.m,executor(),Session())
    assert [r['id'] for r in done]==[old['id']] and liepin.calls['reads']==0
    assert env.db.get(be.KIND,lp['id'])['status']=='pending'
    assert await be.at_safe_point(env.m,executor(),Session())==[]  # BOSS 执行器再来也不碰猎聘代办


async def test_liepin_runner_skips_boss_errand(env,liepin):
    boss=_record(env);lp=_record(env,platform='liepin')
    session=LiepinSession()
    done=await be.read_errands_at_safe_point(env.m,executor(),session)
    assert [r['id'] for r in done]==[lp['id']] and done[0]['status']=='done' and liepin.calls['reads']==1
    assert env.db.get(be.KIND,boss['id'])['status']=='pending'
    assert be.latest(env.db,'liepin')['jobs'][0]['encrypt_id']==LP_A
    assert be.latest(env.db) is None  # BOSS 的岗位列表没被猎聘读取覆盖
    assert session.navigations==[]  # 读取本身由 liepin_jobs.read_published 回沟通页（替身未跳转），代办不另外跳转
    assert await be.read_errands_at_safe_point(env.m,executor(),session)==[]


async def test_readonly_platform_runs_only_read_errands(env,liepin):
    other=_record(env,kind='job_greeting',platform='liepin')  # 将来的写入类代办：只读平台不做
    lp=_record(env,platform='liepin')
    done=await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    assert [r['id'] for r in done]==[lp['id']]
    assert env.db.get(be.KIND,other['id'])['status']=='pending'
    assert be.READ_KINDS=={'job_list','job_bind','jd_read','search_options'}


async def test_liepin_refresh_and_bind_queue_for_the_liepin_executor(env,liepin):
    # 猎聘执行器在跑：登记后由它在安全点处理，不另起运行（11-29 Task 9b R3 起，没有猎聘执行器时才直接起 liepin_errand）。
    env.state['busy']=executor()
    record=await be.request_refresh(env.m,{'platform':'liepin'})
    assert record['platform']=='liepin' and record['status']=='pending' and env.state['created']==[]
    await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    with pytest.raises(ValueError,match='岗位'):await be.request_bind(env.m,{'platform':'liepin','encrypt_ids':[LP_A]})  # 猎聘绑定要指明工作台岗位
    with pytest.raises(ValueError,match='格式'):await be.request_bind(env.m,{'platform':'liepin','case_id':liepin.case['id'],'encrypt_ids':['abc']})
    with pytest.raises(ValueError,match='一个'):await be.request_bind(env.m,{'platform':'liepin','case_id':liepin.case['id'],'encrypt_ids':[LP_A,LP_B]})
    with pytest.raises(ValueError,match='另一个'):await be.request_bind(env.m,{'platform':'liepin','case_id':env.bound['id'],'encrypt_ids':[LP_A]})  # BOSS 岗位不能绑猎聘职位
    with pytest.raises(ValueError,match='平台'):await be.request_bind(env.m,{'platform':'zhaopin','case_id':liepin.case['id'],'encrypt_ids':[LP_A]})
    [bind]=await be.request_bind(env.m,{'platform':'liepin','case_id':liepin.case['id'],'encrypt_ids':[LP_A]})
    assert bind['platform']=='liepin' and bind['case_id']==liepin.case['id'] and bind['status']=='pending' and env.state['created']==[]
    view=be.view(env.m,platform='liepin')
    assert [j['binding'] for j in view['jobs']]==[True,False] and view['pending'][0]['id']==bind['id']
    done=await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    assert [r['status'] for r in done]==['done']
    case=env.m.cases.load(liepin.case['id'])
    assert {k:case['platform_job'][k] for k in ('platform','encrypt_id','title','city')}=={'platform':'liepin','encrypt_id':LP_A,'title':'测试职位A','city':'示例城市甲'}
    view=be.view(env.m,platform='liepin')
    assert view['jobs'][0]['bound_case_id']==liepin.case['id'] and not view['jobs'][0]['bindable'] and view['jobs'][1]['bindable']
    with pytest.raises(ValueError,match='已绑定'):await be.request_bind(env.m,{'platform':'liepin','case_id':liepin.case['id'],'encrypt_ids':[LP_B]})
    assert be.view(env.m)['jobs']==[]  # BOSS 视图不显示猎聘职位


async def test_liepin_bind_fails_only_that_errand_when_the_job_is_gone(env,liepin):
    _record(env,platform='liepin');await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    record=_record(env,kind='job_bind',platform='liepin',case_id=liepin.case['id'],encrypt_id='99999999',title='已下线职位')
    [done]=await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    assert done['id']==record['id'] and done['status']=='failed' and '正在发布' in done['error']
    assert 'platform_job' not in env.m.cases.load(liepin.case['id'])


async def test_liepin_draft_blocks_leaving_the_chat_page(env,liepin):
    liepin.calls['blocker']='draft'
    record=_record(env,platform='liepin')
    [done]=await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    assert done['id']==record['id'] and done['status']=='failed' and liepin.calls['reads']==0


async def test_liepin_bind_refuses_cases_without_a_liepin_mark(env,liepin):
    # 复审 Important #1：没有记 platform 的岗位一律按 BOSS（裁定 5），不能绑猎聘职位——地址不是 BOSS 岗位也一样；只接受 platform=='liepin' 的岗位。
    _record(env,platform='liepin');await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    plain=env.m.cases.create('https://h.liepin.com/job/showlistpage','未标平台的岗位')
    plain.pop('platform');env.m.cases.save(plain)  # 旧记录：没有 platform，地址也不是 BOSS 岗位
    with pytest.raises(ValueError,match='另一个'):await be.request_bind(env.m,{'platform':'liepin','case_id':plain['id'],'encrypt_ids':[LP_B]})
    with pytest.raises(ValueError,match='另一个'):await be.request_bind(env.m,{'platform':'liepin','case_id':env.other['id'],'encrypt_ids':[LP_A]})
    assert 'platform_job' not in env.m.cases.load(plain['id']) and not [r for r in env.db.list(be.KIND) if r['kind']=='job_bind']
    [bind]=await be.request_bind(env.m,{'platform':'liepin','case_id':liepin.case['id'],'encrypt_ids':[LP_B]})
    assert bind['case_id']==liepin.case['id']


# ---- 11-29 猎聘第 2 批 Task 9b 裁定 R3：首次接入的死结（读职位、绑定只能由猎聘执行器做，启动执行器又要求已绑定职位）。
# 没有猎聘执行器时，登记读取类代办直接起一次只读的 liepin_errand 运行（与 BOSS 的 boss_errand 同样过账号级闸）；被拦时记录保持排队并写明原因。
async def test_liepin_request_starts_a_direct_errand_when_no_liepin_runner(env,liepin):
    env.state['busy']=None
    record=await be.request_refresh(env.m,{'platform':'liepin'})
    assert record['status']=='pending' and not record.get('waiting') and env.state['created']==[{'mode':'liepin_errand','params':{}}]
    env.state['created'].clear();await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    [bind]=await be.request_bind(env.m,{'platform':'liepin','case_id':liepin.case['id'],'encrypt_ids':[LP_A]})
    assert bind['status']=='pending' and env.state['created']==[{'mode':'liepin_errand','params':{}}]


async def test_liepin_direct_errand_runs_only_its_read_kinds(env,liepin):
    boss=_record(env);write=_record(env,kind='job_greeting',platform='liepin');lp=_record(env,platform='liepin')
    job={'id':'l'*32,'mode':'liepin_errand'}
    result=await be.run_direct(env.m,job,LiepinSession())
    assert result['status']=='succeeded' and result['errand_ids']==[lp['id']] and liepin.calls['reads']==1
    assert env.db.get(be.KIND,lp['id'])['status']=='done' and env.db.get(be.KIND,write['id'])['status']=='pending' and env.db.get(be.KIND,boss['id'])['status']=='pending'
    assert '平台内容未修改' in result['summary'] and env.state['created']==[]


async def test_liepin_direct_errand_refused_keeps_the_record_pending_with_a_reason(env,liepin):
    env.state['busy']=None
    env.m.run_blocker=lambda mode,*,internal=False,platform='boss':('outside_window','没有在 猎聘 上执行：当前不在系统允许的执行时段')
    record=await be.request_refresh(env.m,{'platform':'liepin'})
    assert env.state['created']==[] and record['status']=='pending' and '执行时段' in record['waiting']['reason']
    assert be.view(env.m,platform='liepin')['pending'][0]['waiting']==record['waiting']['reason']
    # 页面操作预算（含整页跳转余量）不够时同样不起运行，留着排队并写明
    env.m.run_blocker=lambda mode,*,internal=False,platform='boss':None
    env.m.account_execution.navigation_room=lambda need,**kw:False
    record=await be.request_refresh(env.m,{'platform':'liepin'})
    assert env.state['created']==[] and record['status']=='pending' and '整页跳转' in record['waiting']['reason']
    # 运行开始后再查一次：被拦就不碰页面
    result=await be.run_direct(env.m,{'id':'l'*32,'mode':'liepin_errand'},LiepinSession())
    assert result['errand_ids']==[] and liepin.calls['reads']==0 and env.db.get(be.KIND,record['id'])['status']=='pending'


# ---- 11-29 猎聘第 2 批终审 Important 3：代办的时段与冷静期按平台看。 ----
def _cool(env,platform):
    from cloakup.access import note_hard_risk
    note_hard_risk(env.db,'外挂',platform=platform)


async def test_boss_cooldown_does_not_hold_liepin_read_errands(env,liepin):
    _cool(env,'boss');assert not be.window_open_db(env.db)
    assert be.window_open_db(env.db,platform='liepin')
    lp=_record(env,platform='liepin')
    done=await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    assert [r['id'] for r in done]==[lp['id']] and done[0]['status']=='done' and liepin.calls['reads']==1


async def test_liepin_cooldown_holds_liepin_errands_with_a_reason(env,liepin):
    _cool(env,'liepin');assert be.window_open_db(env.db) and not be.window_open_db(env.db,platform='liepin')
    lp=_record(env,platform='liepin')
    assert await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())==[]
    saved=env.db.get(be.KIND,lp['id'])
    assert saved['status']=='pending' and '冷静期' in saved['waiting']['reason'] and '猎聘' in saved['waiting']['reason'] and liepin.calls['reads']==0
    at=saved['waiting']['at'];await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    assert env.db.get(be.KIND,lp['id'])['waiting']['at']==at  # 原因没变不重复写


def test_liepin_stuck_todo_still_raised_during_boss_cooldown(env,liepin):
    _cool(env,'boss')
    _record(env,platform='liepin',at=time.time()-be.STUCK_SECONDS-5);_record(env,at=time.time()-be.STUCK_SECONDS-5)
    stuck=[t for t in AttentionStore(env.db).reconcile([],env.m.cases.list()) if t['kind']=='browser_errand_stuck']
    assert [t['title'] for t in stuck]==['【猎聘】岗位读取或绑定等待超时']  # BOSS 冷静期内 BOSS 代办排队是正常等待，不提醒


async def test_boss_follow_up_errand_not_held_by_a_liepin_runner(env):
    # 11-29 猎聘第 2 批终审 Minor 8：BOSS 代办运行结束后有新登记的 BOSS 代办，只看 BOSS 的运行；猎聘执行器在跑不挡再起一次。
    env.m.busy=lambda platform=None:{'id':'l'*32,'account_runner':True,'status':'running','mode':'liepin_autopilot'} if platform in (None,'liepin') else None
    late=_record(env)
    await be.after_run(env.m,{'id':'r'*32,'mode':'boss_errand','errand_snapshot':[]})
    assert env.state['created']==[{'mode':'boss_errand','params':{}}] and env.db.get(be.KIND,late['id'])['status']=='pending'


# ---- 11-29 审阅修复 A4／A5（BOSS 11-28 被警告后）：猎聘浏览器代办的账号级闸原来只看冷静期、时段、休息和预算。
# 猎聘任务因风险提示暂停、管理员还没恢复过，或因页面问题（登录、验证、草稿、看不懂的弹窗）暂停时，代办也不该再去碰猎聘页面。
def _liepin_member(env):
    return next(m for m in env.m.account_execution.members() if m.get('environment_id')=='liepin:default')


async def test_liepin_errands_wait_while_a_liepin_risk_notice_is_unacknowledged(env,liepin):
    env.state['busy']=None
    member=_liepin_member(env)
    env.m.account_execution.set_task(member['id'],member['case_ids'],'paused',actor='system',reason='platform_risk_notice')
    member=_liepin_member(env);member['platform_risk']={'text':'操作过于频繁','at':time.time(),'level':'general'};env.db.put('account_task',member['id'],member)
    record=await be.request_refresh(env.m,{'platform':'liepin'})
    assert env.state['created']==[] and record['status']=='pending'
    assert '风险提示' in record['waiting']['reason'] and '管理员' in record['waiting']['reason'] and '猎聘' in record['waiting']['reason']
    # 直接代办运行开始后再查一次、待机的执行器在安全点也一样：都不碰页面，记录保持排队并写明原因。
    result=await be.run_direct(env.m,{'id':'l'*32,'mode':'liepin_errand'},LiepinSession())
    assert result['errand_ids']==[] and '风险提示' in result['summary'] and liepin.calls['reads']==0
    assert await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())==[] and liepin.calls['reads']==0
    assert env.db.get(be.KIND,record['id'])['status']=='pending' and '风险提示' in env.db.get(be.KIND,record['id'])['waiting']['reason']
    # BOSS 的代办不受猎聘的风险提示影响。
    assert be._platform_hold(env.m,'boss') is None
    # 管理员恢复任务后（晚于风险提示）放行。
    time.sleep(0.01);env.m.account_execution.set_task(member['id'],member['case_ids'],'running',actor='admin',reason='start_or_resume')
    assert be._platform_hold(env.m,'liepin') is None
    [done]=await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    assert done['status']=='done' and liepin.calls['reads']==1


@pytest.mark.parametrize('reason,mark',[('selection_blocked:login_required',None),('selection_blocked:draft_present',None),('selection_blocked:unknown_dialog',None),('selection_blocked:editor_unavailable',None),
                                        ('executor_error:SourcingError','unknown_dialog'),('executor_error:SourcingError','verification_required')])
async def test_liepin_errands_wait_while_a_liepin_task_is_paused_for_a_page_problem(env,liepin,reason,mark):
    env.state['busy']=None
    member=_liepin_member(env)
    item=env.m.account_execution.set_task(member['id'],member['case_ids'],'paused',actor='system',reason=reason)
    if mark:item['page_pause']={'reason':mark,'at':item['history'][-1]['at'],'run_id':'run'};env.db.put('account_task',item['id'],item)
    record=await be.request_refresh(env.m,{'platform':'liepin'})
    assert env.state['created']==[] and record['status']=='pending' and '页面问题' in record['waiting']['reason'] and '管理员' in record['waiting']['reason']
    result=await be.run_direct(env.m,{'id':'l'*32,'mode':'liepin_errand'},LiepinSession())
    assert result['errand_ids']==[] and liepin.calls['reads']==0
    assert await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())==[] and liepin.calls['reads']==0
    # 管理员自己暂停的任务不算页面问题：照常可读。
    env.m.account_execution.set_task(member['id'],member['case_ids'],'paused',actor='admin',reason='pause')
    assert be._platform_hold(env.m,'liepin') is None


async def test_liepin_direct_errand_binds_are_capped_like_boss(env,liepin):
    # A5：没有猎聘执行器时一次直接运行最多做 direct_binds('liepin') 个绑定（11-30 Task 3 fix round 1：每个绑定重读职位列表并读职位详情，共 4 次整页跳转，只做 1 个），剩下的保持排队。
    _record(env,platform='liepin');await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    cases=[]
    assert be.direct_binds('liepin')==1 and be.direct_binds('boss')==be.DIRECT_BINDS
    for i in range(be.direct_binds('liepin')+2):
        case=env.m.cases.create('https://h.liepin.com/job/showlistpage','猎聘岗位'+str(i));case['platform']='liepin';env.m.cases.save(case);cases.append(case)
        _record(env,kind='job_bind',platform='liepin',case_id=case['id'],encrypt_id='9000000'+str(i),title='职位'+str(i))
    liepin.calls['reads']=0
    result=await be.run_direct(env.m,{'id':'l'*32,'mode':'liepin_errand'},LiepinSession())
    binds=[r for r in env.db.list(be.KIND) if r['kind']=='job_bind']
    assert liepin.calls['reads']==1 and len(result['errand_ids'])==1
    assert sum(r['status']=='pending' for r in binds)==2 and '最多做 1 个绑定' in result['summary']


@pytest.mark.real_limits
def test_liepin_errands_use_the_liepin_window(env):
    # 11-30 18:22 管理员临时把猎聘上限放宽到工作日 23:30；12-01 验证结束改回 18:00。代办仍按平台取各自的上限。
    from datetime import datetime
    from zoneinfo import ZoneInfo
    evening=datetime(2026,11,30,20,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp();afternoon=datetime(2026,11,30,17,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
    assert not be.window_open_db(env.db,evening,platform='liepin') and not be.window_open_db(env.db,evening)
    assert be.window_open_db(env.db,afternoon,platform='liepin')


# ---- 11-30 猎聘外联演练 Task 3：绑定职位时读职位详情（JD），写进岗位的 snapshot（CaseStore.bind_job）；已绑定的岗位可由管理员登记补读（jd_read）。
async def _bind_liepin(env,liepin,session=None):
    _record(env,platform='liepin');await be.read_errands_at_safe_point(env.m,executor(),session or LiepinSession())
    [bind]=await be.request_bind(env.m,{'platform':'liepin','case_id':liepin.case['id'],'encrypt_ids':[LP_A]})
    env.state['busy']=executor()
    [done]=await be.read_errands_at_safe_point(env.m,executor(),session or LiepinSession())
    assert done['id']==bind['id'];return done


async def test_job_bind_reads_the_jd_after_confirming_the_job_is_published(env,liepin):
    done=await _bind_liepin(env,liepin)
    case=env.m.cases.load(liepin.case['id'])
    assert done['status']=='done' and liepin.calls['details']==[LP_A] and liepin.calls['reads']==2  # 先重读职位列表核对仍在发布，再读详情
    assert case['job']['snapshot']['requirements'].startswith('工作年限') and case['job']['snapshot']['title']=='测试职位A'
    assert case['platform_job']['encrypt_id']==LP_A and case['platform_job']['title']=='测试职位A'
    assert done['result']['jd_read'] is True


async def test_jd_read_failure_does_not_undo_the_binding(env,liepin):
    liepin.calls['detail']={'title':'测试职位A','company':'','location':'','requirements':''}
    session=LiepinSession()
    done=await _bind_liepin(env,liepin,session)
    case=env.m.cases.load(liepin.case['id'])
    assert done['status']=='done' and case['platform_job']['encrypt_id']==LP_A and not case['job'].get('snapshot')
    assert done['result']['jd_read'] is False and 'JD 未读到，可在岗位页重读' in done['result']['jd_note']
    assert any('JD 未读到，可在岗位页重读' in e for e in env.state['events'])
    assert session.navigations==[]  # 读取函数自己回沟通页，代办不另外跳转
    # 详情页读取出错（非页面级）也一样：绑定成立，不抛页面级问题。
    liepin.calls['detail']=SourcingError('猎聘职位详情读取未完成');case['platform_job']=None;env.m.cases.save(case)
    done=await _bind_liepin(env,liepin)
    assert done['status']=='done' and env.m.cases.load(liepin.case['id'])['platform_job']['encrypt_id']==LP_A and done['result']['jd_read'] is False


async def test_jd_read_failure_page_level_still_stops(env,liepin):
    # 详情页掉登录、风险提示等页面级问题照常报出（绑定已记下，不撤销）。
    liepin.calls['detail']=SourcingError('猎聘登录已失效',error_level='page',error_code='login_required')
    _record(env,platform='liepin');await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    await be.request_bind(env.m,{'platform':'liepin','case_id':liepin.case['id'],'encrypt_ids':[LP_A]})
    with pytest.raises(SourcingError):await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    assert env.m.cases.load(liepin.case['id'])['platform_job']['encrypt_id']==LP_A
    # fix round 1：代办按失败记（任务停止），原因和事件里写明职位已绑定、JD 可在页面问题处理后重读。
    [bind]=[r for r in env.db.list(be.KIND) if r['kind']=='job_bind']
    assert bind['status']=='failed' and bind['error'].startswith('职位已绑定；JD 未读到，页面问题处理后可在岗位页重读') and '登录' in bind['error']
    assert any('职位已绑定；JD 未读到' in e and '任务停止' in e for e in env.state['events'])


async def test_jd_read_errand_for_an_already_bound_job(env,liepin):
    liepin.calls['detail']={'title':'测试职位A','company':'','location':'','requirements':''}
    await _bind_liepin(env,liepin)
    with pytest.raises(ValueError,match='^岗位还没有绑定职位'):await be.request_jd_read(env.m,{'platform':'liepin','case_id':env.m.cases.create('https://h.liepin.com/job/showlistpage','未绑定')['id']})
    with pytest.raises(ValueError,match='^岗位属于另一个招聘平台'):await be.request_jd_read(env.m,{'platform':'liepin','case_id':env.bound['id']})  # BOSS 岗位
    with pytest.raises(ValueError,match='^BOSS 岗位绑定时已读取 JD'):await be.request_jd_read(env.m,{'platform':'boss','case_id':env.bound['id']})
    with pytest.raises(ValueError,match='^工作台岗位不存在'):await be.request_jd_read(env.m,{'platform':'liepin','case_id':'nope'})
    with pytest.raises(ValueError,match='^请先选择要读取 JD 的工作台岗位'):await be.request_jd_read(env.m,{'platform':'liepin'})
    liepin.calls['detail']={'title':'测试职位A','company':'示例企业甲','location':'示例城市甲','requirements':'工作年限：5-10年'}
    record=await be.request_jd_read(env.m,{'platform':'liepin','case_id':liepin.case['id']})
    assert (record['kind'],record['platform'],record['case_id'],record['encrypt_id'],record['status'])==('jd_read','liepin',liepin.case['id'],LP_A,'pending')
    with pytest.raises(ValueError,match='^岗位已有读取 JD 或绑定职位的代办等待执行'):await be.request_jd_read(env.m,{'platform':'liepin','case_id':liepin.case['id']})
    reads=liepin.calls['reads']
    [done]=await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    assert done['id']==record['id'] and done['status']=='done' and liepin.calls['reads']==reads  # 补读只读详情，不重读职位列表
    assert env.m.cases.load(liepin.case['id'])['job']['snapshot']['requirements']=='工作年限：5-10年'
    assert be.step_of(done)=='读取职位详情（JD）'
    # 补读时详情页仍读不出：只标记这一条失败（待办可重试），岗位绑定不动。
    liepin.calls['detail']={'title':'测试职位A','company':'','location':'','requirements':''}
    await be.request_jd_read(env.m,{'platform':'liepin','case_id':liepin.case['id']})
    session=LiepinSession()
    [done]=await be.read_errands_at_safe_point(env.m,executor(),session)
    assert done['status']=='failed' and 'JD 未读到' in done['error'] and session.navigations==[]
    case=env.m.cases.load(liepin.case['id'])
    assert case['platform_job']['encrypt_id']==LP_A and case['job']['snapshot']['requirements']=='工作年限：5-10年'


async def test_job_bind_skips_the_jd_when_navigations_run_short(env,liepin,monkeypatch):
    # 绑定本身已用 2 次整页跳转；本小时余量不够再去详情页并回来（2 次）时不去，绑定照样成立，结果写明可重读。
    monkeypatch.setattr(env.m.account_execution,'navigation_room',lambda need,now=None,**kw:need!=2)  # 安全点的 3 次余量判定放行，只拦读详情前的 2 次
    done=await _bind_liepin(env,liepin)
    assert done['status']=='done' and liepin.calls['details']==[] and done['result']['jd_read'] is False and '整页跳转' in done['result']['jd_note']


async def test_jd_read_errand_waits_when_navigations_run_short(env,liepin,monkeypatch):
    # fix round 1 Important 1：补读也查整页跳转余量（2 次）；不够时放回排队（预算等待，不记失败），不去详情页。
    await _bind_liepin(env,liepin)
    record=await be.request_jd_read(env.m,{'platform':'liepin','case_id':liepin.case['id']})
    monkeypatch.setattr(env.m.account_execution,'navigation_room',lambda need,now=None,**kw:need!=2)
    details=list(liepin.calls['details'])
    assert await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())==[]
    assert env.db.get(be.KIND,record['id'])['status']=='pending' and liepin.calls['details']==details
    assert any('暂缓' in e for e in env.state['events'])


async def test_search_options_errand_saves_and_keeps_missing_fields_12_23(env,liepin,monkeypatch):
    # 12-23 现场：固定条件的选项从找人页读回；读不到的一项保留上次的值并记进 missing。不需要任何猎聘岗位。
    from cloakup import sourcing_platform as sp
    from cloakup.liepin_search import OPTION_FIELDS
    from cloakup.liepin_search_plan import options
    read={k:[k+'甲'] for k in OPTION_FIELDS}
    async def read_options(session):
        if isinstance(read,Exception):raise read
        return dict(read)
    monkeypatch.setattr(sp.adapter_for('liepin').recommend,'read_options',read_options)
    assert options(env.db)=={}
    with pytest.raises(ValueError,match='^只有猎聘'):await be.request_search_options(env.m,{'platform':'boss'})
    env.state['busy']=executor()
    record=await be.request_search_options(env.m,{'platform':'liepin'})
    assert (record['kind'],record['platform'],record['status'])==('search_options','liepin','pending') and 'case_id' not in record
    with pytest.raises(ValueError,match='^已有读取搜索条件选项的代办等待执行'):await be.request_search_options(env.m,{'platform':'liepin'})
    assert be.search_options_view(env.db)['pending'] is True
    [done]=await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    first=options(env.db)
    assert done['status']=='done' and first['fields']==read and first['missing']==[] and first['at'] and 'pending' not in be.search_options_view(env.db)
    assert be.step_of(done).startswith('读取找人页条件选项') and be.label(done)=='读取猎聘搜索条件选项'
    read={k:[k+'乙'] for k in OPTION_FIELDS if k!='school'}
    await be.request_search_options(env.m,{'platform':'liepin'});await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    second=options(env.db)
    assert second['fields']=={**read,'school':['school甲']} and second['missing']==['school'] and second['at']>=first['at']
    read=SourcingError('猎聘登录已失效',error_level='page',error_code='login_required')
    record=await be.request_search_options(env.m,{'platform':'liepin'})
    with pytest.raises(SourcingError,match='登录已失效'):await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    assert env.db.get(be.KIND,record['id'])['status']=='failed' and options(env.db)==second


async def test_search_options_errand_reports_a_dialog_that_appears_while_reading_12_23(env,liepin,monkeypatch):
    # 12-23 复审：真正的读取函数走一遍代办；读到一半弹出看不懂的弹窗，代办记失败并按页面级问题停下，不能记成功。
    from cloakup import liepin_search as ls
    from cloakup.liepin_search_plan import options
    from tests import test_liepin_search as page
    async def sleep(_):pass
    monkeypatch.setattr(ls.asyncio,'sleep',sleep)
    env.state['busy']=executor()
    session=page.options_session()
    record=await be.request_search_options(env.m,{'platform':'liepin'})
    [done]=await be.read_errands_at_safe_point(env.m,executor(),session)
    assert done['status']=='done' and options(env.db)['fields']==page.EXPECTED
    first=options(env.db)
    session=page.options_session();session.clicks[ls.SEARCH_URL]=page.dialog_after_first_dropdown
    record=await be.request_search_options(env.m,{'platform':'liepin'})
    with pytest.raises(SourcingError,match='未识别的弹窗'):await be.read_errands_at_safe_point(env.m,executor(),session)
    assert env.db.get(be.KIND,record['id'])['status']=='failed' and options(env.db)==first and len(session.context.pages)==2


async def test_search_options_errand_fails_when_nothing_was_read_12_23(env,liepin,monkeypatch):
    from cloakup import sourcing_platform as sp
    from cloakup.liepin_search_plan import options
    async def read_options(session):return {}
    monkeypatch.setattr(sp.adapter_for('liepin').recommend,'read_options',read_options)
    env.db.put('liepin_search_options','liepin',{'id':'liepin','at':1.0,'fields':{'city':['示例城市甲']},'missing':[]})
    env.state['busy']=executor()
    record=await be.request_search_options(env.m,{'platform':'liepin'})
    [done]=await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    assert done['id']==record['id'] and done['status']=='failed' and '一项都没读到' in done['error']
    assert options(env.db)=={'id':'liepin','at':1.0,'fields':{'city':['示例城市甲']},'missing':[]}


def test_step_of_tolerates_a_boss_jd_read_record():
    # fix round 1 Minor 6：BOSS 记录（旧记录没有 platform）出现 jd_read 时不报 KeyError。
    assert be.step_of({'kind':'jd_read'})=='读取职位 JD' and be.step_of({'kind':'odd'})=='odd'


# ---- 11-30 猎聘外联演练 Task 4：JD 写进岗位快照后由模型拆出必须项草稿（job_sourcing.must_have_drafts），管理员核对保存后才生效。
class _DraftLLM:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.prompts, self.model = result, error, [], 'test-model'
    async def json(self, *, system, content, schema, effort='low', structured=True):
        self.prompts.append(content)
        if self.error:raise self.error
        return self.result


DRAFTS_EVENT = '已读到职位 JD，并生成 2 条必须项草稿，请在岗位页核对后保存；保存后请在规划端为猎聘任务发起规划，没有计划时演练不会做决定。'


async def test_jd_draft_is_saved_as_drafts_not_must_haves(env,liepin,monkeypatch):
    from cloakup import screening
    llm=_DraftLLM({'items':[{'text':'5-10 年相关工作经验'},{'text':'负责过示例业务'}]})
    monkeypatch.setattr(screening,'_model',lambda manager,given:llm)
    case=env.m.cases.load(liepin.case['id']);have=[{'id':'mh_keep','text':'已有条件','source':'client_feedback','note':'','added_at':1.0}]
    case['job_sourcing']={'greeting':'您好','outreach_terms':[],'recommend_filters':[],'must_haves':have};env.m.cases.save(case)
    done=await _bind_liepin(env,liepin)
    case=env.m.cases.load(liepin.case['id'])
    assert done['status']=='done' and done['result']['jd_read'] is True and done['result']['must_have_drafts']==2
    assert case['job_sourcing']['must_haves']==have  # 不改已生效的必须项，初筛照旧
    drafts=case['job_sourcing']['must_have_drafts']
    assert [d['text'] for d in drafts]==['5-10 年相关工作经验','负责过示例业务'] and {d['source'] for d in drafts}=={'jd'} and all(not d['note'] for d in drafts)
    assert DRAFTS_EVENT in env.state['events']
    # 草稿不进寻访配置校验与快照（job_sourcing.resolve 只认四项），也不参与初筛。
    from cloakup import job_sourcing
    assert 'must_have_drafts' not in job_sourcing.resolve(case) and job_sourcing.resolve(case)['must_haves']==have


async def test_jd_draft_failure_leaves_a_retry_note(env,liepin,monkeypatch):
    from cloakup import screening
    monkeypatch.setattr(screening,'_model',lambda manager,given:_DraftLLM(error=RuntimeError('gateway down')))
    done=await _bind_liepin(env,liepin)
    case=env.m.cases.load(liepin.case['id'])
    assert done['status']=='done' and done['result']['jd_read'] is True and case['job']['snapshot']['title']=='测试职位A'
    assert done['result']['draft_note']=='必须项草稿暂未生成，可在岗位页重试'
    assert any('必须项草稿暂未生成，可在岗位页重试' in e for e in env.state['events'])
    assert not (case.get('job_sourcing') or {}).get('must_have_drafts')


async def test_jd_reread_errand_also_drafts_must_haves(env,liepin,monkeypatch):
    # 岗位页“重读 JD”（jd_read 代办）读到 JD 后同样生成草稿；重读失败时不动已有草稿。
    from cloakup import screening
    llm=_DraftLLM({'items':[{'text':'5-10 年相关工作经验'},{'text':'负责过示例业务'}]})
    monkeypatch.setattr(screening,'_model',lambda manager,given:llm)
    await _bind_liepin(env,liepin)
    env.state['events'].clear()
    await be.request_jd_read(env.m,{'platform':'liepin','case_id':liepin.case['id']})
    [done]=await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    assert done['status']=='done' and done['result']['must_have_drafts']==2 and DRAFTS_EVENT in env.state['events']
    assert len(env.m.cases.load(liepin.case['id'])['job_sourcing']['must_have_drafts'])==2



async def test_jd_draft_does_not_run_boss_config_checks_on_a_liepin_job(env,liepin,monkeypatch):
    # 11-30 Task 4 fix round 1 Minor 4：草稿落在不经校验的原样配置上（raw_profile，不跑 BOSS 首聊、推荐条件校验），且配置在调模型之前备好：
    # 备配置出错时不调模型（不为必然失败的写入付一次模型调用），代办照常完成并写明可重试。
    import sys
    from cloakup import screening, job_sourcing
    llm=_DraftLLM({'items':[{'text':'5-10 年相关工作经验'}]})
    monkeypatch.setattr(screening,'_model',lambda manager,given:llm)
    real_resolve=job_sourcing.resolve
    def resolve(*a,**k):
        assert sys._getframe(1).f_code.co_name!='_draft_must_haves','草稿不应走 resolve 校验'
        return real_resolve(*a,**k)
    monkeypatch.setattr(job_sourcing,'resolve',resolve)
    done=await _bind_liepin(env,liepin)
    case=env.m.cases.load(liepin.case['id'])
    assert done['result']['must_have_drafts']==1 and [d['text'] for d in case['job_sourcing']['must_have_drafts']]==['5-10 年相关工作经验'] and case['job_sourcing']['must_haves']==[]
    real=job_sourcing.raw_profile
    def broken(case,*a):
        if sys._getframe(1).f_code.co_name=='_draft_must_haves':raise ValueError('配置读不出')
        return real(case,*a)
    monkeypatch.setattr(job_sourcing,'raw_profile',broken)
    calls=len(llm.prompts)
    await be.request_jd_read(env.m,{'platform':'liepin','case_id':liepin.case['id']})
    [done]=await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())
    assert done['status']=='done' and done['result']['draft_note']=='必须项草稿暂未生成，可在岗位页重试' and len(llm.prompts)==calls


# ---- 11-30 猎聘外联演练 Task 6：演练代办（outreach_rehearsal）只由猎聘执行器在安全点做，一轮最多一条；没有执行器时保持排队并写明原因，不另起运行。 ----
def _bound_liepin(env,liepin,title='测试职位A',eid=LP_A):
    case=env.m.cases.load(liepin.case['id']);case['platform_job']={'platform':'liepin','encrypt_id':eid,'title':title};env.m.cases.save(case);return case


async def test_rehearsal_errand_waits_for_the_executor(env,liepin):
    case=_bound_liepin(env,liepin)
    record=await be.request_rehearsal(env.m,{'case_id':case['id']})
    assert record['kind']=='outreach_rehearsal' and record['platform']=='liepin' and record['status']=='pending' and env.state['created']==[]
    assert '执行器没有在运行' in record['waiting']['reason'] and '保持排队' in record['waiting']['reason']
    with pytest.raises(ValueError,match='演练'):await be.request_rehearsal(env.m,{'case_id':case['id']})  # 同一岗位只排一批
    with pytest.raises(ValueError,match='猎聘'):await be.request_rehearsal(env.m,{'case_id':env.bound['id']})  # BOSS 岗位不演练
    unbound=env.m.cases.create('https://h.liepin.com/job/showlistpage','未绑定')
    with pytest.raises(ValueError,match='绑定职位'):await be.request_rehearsal(env.m,{'case_id':unbound['id']})
    # 没有执行器时起的直接代办运行只做读取类代办，不做演练。
    result=await be.run_direct(env.m,{'id':'d'*32},LiepinSession())
    assert result['errand_ids']==[] and env.db.get(be.KIND,record['id'])['status']=='pending'
    assert be.label(record)=='首聊演练「猎聘岗位」'


async def test_rehearsal_runs_at_the_liepin_executor_safe_point_one_per_round(env,liepin,monkeypatch):
    from cloakup import autopilot as ap
    case=_bound_liepin(env,liepin)
    other=env.m.cases.create('https://h.liepin.com/job/showlistpage','猎聘岗位二');other['platform_job']={'platform':'liepin','encrypt_id':LP_B,'title':'测试职位B'};env.m.cases.save(other)
    lp_task=env.db.get('task','3'*32);lp_task['config']['case_ids'].append(other['id']);env.db.put('task',lp_task['id'],lp_task)
    env.m.account_execution.set_task(lp_task['id'],[case['id'],other['id']],'running',env='liepin:default')
    env.state['busy']=executor()
    calls=[]
    async def rehearse(manager,job,session,record):
        calls.append(record['case_id'])
        return {'summary':'演练完成：搜索 1 次，看了 1 位，建议联系 1 位；未开聊、未发送','searches':1,'opened':1,'contact':1,'ended':'完成'}
    monkeypatch.setattr(ap,'run_outreach_rehearsal',rehearse)
    first=await be.request_rehearsal(env.m,{'case_id':case['id']});second=await be.request_rehearsal(env.m,{'case_id':other['id']})
    assert 'waiting' not in first
    assert await be.read_errands_at_safe_point(env.m,executor(),LiepinSession())==[]  # 读取类代办的安全点不做演练
    assert await be.at_safe_point(env.m,executor(),Session())==[]  # BOSS 执行器不碰
    done=await be.rehearsal_at_safe_point(env.m,executor(),LiepinSession())
    assert [r['id'] for r in done]==[first['id']] and done[0]['status']=='done' and calls==[case['id']]
    assert env.db.get(be.KIND,second['id'])['status']=='pending'
    assert any(e.startswith('浏览器代办已完成：首聊演练「猎聘岗位」；演练完成：') for e in env.state['events'])


async def test_rehearsal_stays_queued_while_the_task_cannot_operate(env,liepin,monkeypatch):
    from cloakup import autopilot as ap
    case=_bound_liepin(env,liepin)
    env.state['busy']=executor()
    record=await be.request_rehearsal(env.m,{'case_id':case['id']})
    env.m.account_execution.set_task('3'*32,[case['id']],'paused',env='liepin:default')
    async def rehearse(*a):raise AssertionError('任务暂停时不演练')
    monkeypatch.setattr(ap,'run_outreach_rehearsal',rehearse)
    assert await be.rehearsal_at_safe_point(env.m,executor(),LiepinSession())==[]
    current=env.db.get(be.KIND,record['id'])
    assert current['status']=='pending' and '演练保持排队' in current['waiting']['reason']


async def test_rehearsal_precondition_failure_marks_only_that_errand(env,liepin,monkeypatch):
    from cloakup import autopilot as ap
    case=_bound_liepin(env,liepin)
    env.state['busy']=executor()
    record=await be.request_rehearsal(env.m,{'case_id':case['id']})
    async def rehearse(manager,job,session,record):raise SourcingError('岗位还没有生效的必须项，演练不开批',error_level='item',error_code='rehearsal_precondition')
    monkeypatch.setattr(ap,'run_outreach_rehearsal',rehearse)
    session=LiepinSession()
    [done]=await be.rehearsal_at_safe_point(env.m,executor(),session)
    assert done['id']==record['id'] and done['status']=='failed' and '必须项' in done['error'] and session.navigations==[]


async def test_writable_platform_safe_point_never_takes_a_rehearsal(env,liepin,monkeypatch):
    # 12-01 3a Task 1 修正轮 1：可写但不首聊的平台（任务 7 后的猎聘）每轮先做 at_safe_point：它不能取走演练，
    # 否则演练绕过 rehearsal_at_safe_point 的 can_send 闸（暂停、时段外、休息、预算、规划中仍会演练），同一轮还可能做两条。
    import dataclasses
    from cloakup import autopilot as ap, sourcing_platform as sp
    monkeypatch.setitem(sp._ADAPTERS,'liepin',dataclasses.replace(sp.adapter_for('liepin'),writes_enabled=True,outreach_enabled=False))
    case=_bound_liepin(env,liepin)
    other=env.m.cases.create('https://h.liepin.com/job/showlistpage','猎聘岗位二');other['platform_job']={'platform':'liepin','encrypt_id':LP_B,'title':'测试职位B'};env.m.cases.save(other)
    lp_task=env.db.get('task','3'*32);lp_task['config']['case_ids'].append(other['id']);env.db.put('task',lp_task['id'],lp_task)
    env.state['busy']=executor()
    calls=[]
    async def rehearse(manager,job,session,record):
        calls.append(record['case_id'])
        return {'summary':'演练完成：搜索 1 次，看了 1 位，建议联系 1 位；未开聊、未发送','searches':1,'opened':1,'contact':1,'ended':'完成'}
    monkeypatch.setattr(ap,'run_outreach_rehearsal',rehearse)
    first=await be.request_rehearsal(env.m,{'case_id':case['id']});second=await be.request_rehearsal(env.m,{'case_id':other['id']})
    # 任务暂停：一轮（at_safe_point 再 rehearsal_at_safe_point）都不演练，演练保持排队并写明原因。
    env.m.account_execution.set_task(lp_task['id'],[case['id'],other['id']],'paused',env='liepin:default')
    assert await be.at_safe_point(env.m,executor(),LiepinSession())==[] and await be.rehearsal_at_safe_point(env.m,executor(),LiepinSession())==[]
    current=env.db.get(be.KIND,first['id'])
    assert calls==[] and current['status']=='pending' and '演练保持排队' in current['waiting']['reason']
    # 任务在跑：一轮只做一条演练。
    env.m.account_execution.set_task(lp_task['id'],[case['id'],other['id']],'running',env='liepin:default')
    done=await be.at_safe_point(env.m,executor(),LiepinSession())+await be.rehearsal_at_safe_point(env.m,executor(),LiepinSession())
    assert [r['id'] for r in done]==[first['id']] and calls==[case['id']] and env.db.get(be.KIND,second['id'])['status']=='pending'


# ---- 11-30 猎聘外联演练终审修复 ----
async def test_platform_failure_returns_to_chat_only_through_the_leave_check(env,liepin,monkeypatch):
    # 终审 Important 6：BOSS 以外平台的代办失败后回沟通页走平台自己的 _back（跳转前再查一次页面，状态读不出来就不跳转），不直接整页跳转。
    from cloakup.sourcing_platform import adapter_for
    jobs=adapter_for('liepin').jobs;backs=[]
    async def back(session):backs.append(session.page.url);return 'unreadable'
    async def read_published(session):session.page.url='https://h.liepin.com/job/showlistpage';raise SourcingError('猎聘职位列表读取未完成')
    monkeypatch.setattr(jobs,'_back',back,raising=False);monkeypatch.setattr(jobs,'read_published',read_published)
    _record(env,platform='liepin');session=LiepinSession()
    [done]=await be.read_errands_at_safe_point(env.m,executor(),session)
    assert done['status']=='failed' and backs==['https://h.liepin.com/job/showlistpage'] and session.navigations==[]


async def test_cancelled_rehearsal_is_finished_as_cancelled_not_requeued(env,liepin,monkeypatch):
    # 终审 Minor 11：任务暂停或停止取消了演练：记为已取消（失败），不放回排队、不在恢复后自动重做。
    from cloakup import autopilot as ap
    case=_bound_liepin(env,liepin);env.state['busy']=executor()
    record=await be.request_rehearsal(env.m,{'case_id':case['id']})
    async def rehearse(*a):raise asyncio.CancelledError()
    monkeypatch.setattr(ap,'run_outreach_rehearsal',rehearse)
    with pytest.raises(asyncio.CancelledError):await be.rehearsal_at_safe_point(env.m,executor(),LiepinSession())
    current=env.db.get(be.KIND,record['id'])
    assert current['status']=='failed' and current['error']=='任务暂停或停止，演练已取消'


async def test_rehearsal_short_of_page_budget_goes_back_to_the_queue(env,liepin,monkeypatch):
    # 终审 Important 5：开批前页面预算不够（有类型的等待）：放回排队，不记失败（不出待办），预算恢复后重做。
    from cloakup import autopilot as ap
    from cloakup.account_execution import ActionBudgetExhausted
    case=_bound_liepin(env,liepin);env.state['busy']=executor()
    record=await be.request_rehearsal(env.m,{'case_id':case['id']})
    async def rehearse(*a):raise ActionBudgetExhausted('hour',None,need=ap.REHEARSAL_ACTION_NEED)
    monkeypatch.setattr(ap,'run_outreach_rehearsal',rehearse)
    assert await be.rehearsal_at_safe_point(env.m,executor(),LiepinSession())==[]
    current=env.db.get(be.KIND,record['id'])
    assert current['status']=='pending' and '页面操作' in current['waiting']['reason'] and '自动' in current['waiting']['reason']


async def test_rehearsal_says_why_it_waits_when_the_budget_is_used_up_12_16(env,liepin,monkeypatch):
    # issue #13 第 4 项：页面预算用完时演练一直排队、页面上没有原因。
    from cloakup import autopilot as ap
    case=_bound_liepin(env,liepin);env.state['busy']=executor()
    record=await be.request_rehearsal(env.m,{'case_id':case['id']})
    async def rehearse(*a):raise AssertionError('预算不够时不演练')
    monkeypatch.setattr(ap,'run_outreach_rehearsal',rehearse)
    for short,word in (('hour','本小时的页面操作'),('day','今天的页面操作'),('navigate','整页跳转')):
        monkeypatch.setattr(be,'budget_exhausted',lambda *a,_s=short,**k:_s)
        assert await be.rehearsal_at_safe_point(env.m,executor(),LiepinSession())==[]
        current=env.db.get(be.KIND,record['id']);first=current['waiting']['at']
        assert current['status']=='pending' and word in current['waiting']['reason'] and not current['waiting']['auto']
        await be.rehearsal_at_safe_point(env.m,executor(),LiepinSession())
        assert env.db.get(be.KIND,record['id'])['waiting']['at']==first  # 原因没变不重复写


async def test_jd_draft_does_not_overwrite_changes_saved_during_the_model_call(env,liepin,monkeypatch):
    # 终审 Minor 10：拆草稿前载入的岗位在读 JD、调模型期间可能已被改过（管理员保存必须项等）：调完模型重新载入，只合入 must_have_drafts。
    from cloakup import screening
    have=[{'id':'mh_new','text':'模型调用期间保存的条件','source':'client_feedback','note':'','added_at':2.0}]
    class LLM(_DraftLLM):
        async def json(self,**kw):
            current=env.m.cases.load(liepin.case['id']);current['job_sourcing']={**(current.get('job_sourcing') or {'greeting':'','outreach_terms':[],'recommend_filters':[]}),'must_haves':have}
            current['note_saved_meanwhile']=True;env.m.cases.save(current)
            return await super().json(**kw)
    llm=LLM({'items':[{'text':'5-10 年相关工作经验'}]})
    monkeypatch.setattr(screening,'_model',lambda manager,given:llm)
    done=await _bind_liepin(env,liepin)
    case=env.m.cases.load(liepin.case['id'])
    assert done['result']['must_have_drafts']==1 and case['job_sourcing']['must_haves']==have and case.get('note_saved_meanwhile') is True
    assert [d['text'] for d in case['job_sourcing']['must_have_drafts']]==['5-10 年相关工作经验']


@pytest.mark.parametrize('outreach',[True,False])
async def test_rehearsal_errand_still_available_when_outreach_enabled(env,liepin,monkeypatch,outreach):
    # 12-01 3a 任务 7：真猎聘适配打开写入后（不首聊），首聊演练照常排队、在猎聘执行器的安全点做一条；常规代办安全点不取演练。
    # 12-02 第 3b 批 Task 8：真适配放开首聊后演练仍可登记、仍由执行器在安全点做（不会因为闸只看首聊开关而一直排队没人做）；
    # 给管理员看的步骤写明不占首聊额度。首聊关着的替身（3a 的状态）行为相同。
    import dataclasses
    from cloakup import autopilot as ap, sourcing_platform as sp
    adapter=sp.adapter_for('liepin')
    assert adapter.writes_enabled is True and adapter.outreach_enabled is True
    if not outreach:monkeypatch.setitem(sp._ADAPTERS,'liepin',dataclasses.replace(adapter,outreach_enabled=False))
    assert '不占首聊额度' in be.PLATFORM_STEPS[be.REHEARSAL] and '不开聊' in be.PLATFORM_STEPS[be.REHEARSAL]
    case=_bound_liepin(env,liepin);env.state['busy']=executor()
    calls=[]
    async def rehearse(manager,job,session,record):
        calls.append(record['case_id'])
        return {'summary':'演练完成：搜索 1 次，看了 1 位，建议联系 1 位；未开聊、未发送','searches':1,'opened':1,'contact':1,'ended':'完成'}
    monkeypatch.setattr(ap,'run_outreach_rehearsal',rehearse)
    record=await be.request_rehearsal(env.m,{'case_id':case['id']})
    assert await be.at_safe_point(env.m,executor(),LiepinSession())==[] and calls==[]
    [done]=await be.rehearsal_at_safe_point(env.m,executor(),LiepinSession())
    assert done['id']==record['id'] and done['status']=='done' and calls==[case['id']]


async def test_liepin_rebind_after_handover_clears_needs_rebind_and_asks_for_the_release_12_12(env,liepin):
    # 12-12 账号交接 §5.8：交接后绑定新账号的职位即为重新绑定：去掉 needs_rebind（换版本号），代办做完（读过 JD）后看要不要发起自动验收发布。
    case=env.db.get('case',liepin.case['id']);case['needs_rebind']=True;env.m.cases.save(case);rev=env.db.revision('case',case['id'])
    asked=[];env.m.maybe_handover_release=lambda platform:asked.append((platform,list(liepin.calls['details'])))
    done=await _bind_liepin(env,liepin)
    case=env.db.get('case',liepin.case['id'])
    assert done['status']=='done' and 'needs_rebind' not in case and env.db.revision('case',case['id'])>rev
    assert asked==[('liepin',[LP_A])]   # 读过 JD 之后才发起


async def test_liepin_ordinary_bind_does_not_ask_for_a_handover_release_12_12(env,liepin):
    asked=[];env.m.maybe_handover_release=lambda platform:asked.append(platform)
    assert (await _bind_liepin(env,liepin))['status']=='done' and asked==[]


# ---- 12-18 管理员（现场：22:09 读完岗位列表后排了两个绑定，被本小时整页跳转余量挡住；排队提示让“再点一次刷新”，点了 5 次：
# 每次都空起一次运行、界面不说原因，其中一次又多排了一条读取岗位列表）。前面有代办在排队或执行时，刷新不再登记新的读取，只推进现有队列；
# 被页面预算挡住时不起运行，写明原因和最早开始时间；只因本小时预算不够的，到点由系统自动接着做（有上限）。 ----
def _short_navigate(env):env.m.account_execution.navigation_room=lambda need,**kw:False


async def test_refresh_with_queued_binds_adds_no_new_read_12_18(env):
    await _read(env)
    [bind]=await be.request_bind(env.m,{'encrypt_ids':[ID_A]})
    env.state['busy']=None
    record=await be.request_refresh(env.m)
    assert record['id']==bind['id'] and record['reused'] is True and record['queue']==['绑定岗位「数据顾问」']
    assert sorted(r['kind'] for r in env.db.list(be.KIND) if r['status']=='pending')==['job_bind'] and len(env.db.list(be.KIND))==2
    assert env.state['created']==[{'mode':'boss_errand','params':{}}]  # 没有执行器、预算够：照常推进现有队列


async def test_refresh_while_a_queued_errand_runs_only_reports_it_12_18(env):
    await _read(env)
    env.state['busy']={'id':'r'*32,'mode':'boss_errand','status':'running'}
    [bind]=await be.request_bind(env.m,{'encrypt_ids':[ID_A]})
    current=env.db.get(be.KIND,bind['id']);current['status']='running';env.db.put(be.KIND,bind['id'],current)
    record=await be.request_refresh(env.m)
    assert record['reused'] is True and record['status']=='running' and env.state['created']==[] and len(env.db.list(be.KIND))==2


async def test_navigate_shortfall_queues_without_starting_a_run_and_says_when_12_18(env):
    env.state['busy']=None;_short_navigate(env)
    from cloakup.account_execution import _budget_clock
    record=await be.request_refresh(env.m)
    w=record['waiting']
    assert env.state['created']==[] and record['status']=='pending'
    assert '整页跳转' in w['reason'] and '自动接着做' in w['reason'] and '再点一次刷新' not in w['reason']
    assert w['auto'] is True and _budget_clock(time.time())[2]<=w['next_at']<=_budget_clock(time.time())[2]+be.AUTO_RESUME_DELAY*1.8
    again=await be.request_refresh(env.m)
    assert again['reused'] is True and again['id']==record['id'] and env.state['created']==[] and len(env.db.list(be.KIND))==1
    brief=be.view(env.m)['pending'][0]
    assert brief['waiting']==w['reason'] and brief['next_at']==w['next_at'] and brief['auto'] is True


async def test_day_budget_shortfall_waits_for_the_admin_not_auto_12_18(env):
    env.state['busy']=None
    env.m.account_execution.budget_shortfall=lambda need,**kw:('day',9e9)
    record=await be.request_refresh(env.m)
    assert env.state['created']==[] and record['waiting']['auto'] is False and '今天' in record['waiting']['reason']
    assert await be.resume_due(env.m,now=time.time()+86400*2)==[] and env.state['created']==[]


async def test_resume_due_continues_the_queue_once_the_hour_turns_12_18(env):
    env.state['busy']=None;_short_navigate(env)
    record=await be.request_refresh(env.m);due=record['waiting']['next_at']
    assert await be.resume_due(env.m,now=due-1)==[] and env.state['created']==[]
    env.m.account_execution.navigation_room=lambda need,**kw:True
    env.state['busy']=executor()  # 执行器在跑：由它在安全点做，不另起运行
    assert await be.resume_due(env.m,now=due+1)==[] and env.state['created']==[]
    env.state['busy']=None
    assert await be.resume_due(env.m,now=due+1)==['boss'] and env.state['created']==[{'mode':'boss_errand','params':{}}]
    saved=env.db.get(be.KIND,record['id'])
    assert saved['auto_resumes']==1 and not saved.get('waiting')


async def test_resume_due_is_bounded_and_then_hands_back_to_the_admin_12_18(env):
    env.state['busy']=None;_short_navigate(env)
    record=await be.request_refresh(env.m)
    for _ in range(be.AUTO_RESUME_MAX):
        now=env.db.get(be.KIND,record['id'])['waiting']['next_at']+1
        assert await be.resume_due(env.m,now=now)==[]  # 到点仍不够：不起运行，重新排到下一个整点
    saved=env.db.get(be.KIND,record['id'])
    assert env.state['created']==[] and saved['auto_resumes']==be.AUTO_RESUME_MAX and saved['waiting']['auto'] is False
    assert '继续处理' in saved['waiting']['reason']
    assert await be.resume_due(env.m,now=time.time()+86400)==[]


async def test_resume_due_respects_the_cooldown_12_18(env,monkeypatch):
    env.state['busy']=None;_short_navigate(env)
    record=await be.request_refresh(env.m)
    env.m.account_execution.navigation_room=lambda need,**kw:True
    from cloakup import access
    monkeypatch.setattr(access,'cooldown_end',lambda db,now=None,platform='boss':9e9)
    assert await be.resume_due(env.m,now=record['waiting']['next_at']+1)==[] and env.state['created']==[]


async def test_boss_follow_up_run_is_not_started_while_the_budget_is_short_12_18(env):
    await _read(env);env.state['busy']=None
    [bind]=await be.request_bind(env.m,{'encrypt_ids':[ID_A]})
    _short_navigate(env)
    assert await be.after_run(env.m,{'id':'d'*32,'mode':'boss_errand','errand_snapshot':[]}) is None
    assert env.state['created']==[{'mode':'boss_errand','params':{}}] and env.db.get(be.KIND,bind['id'])['waiting']['auto'] is True


# ---- 12-25 现场：23:11 排了 3 个猎聘绑定，00:03 自动继续做完第二个（一次只做 1 个），第三个的等待信息在起运行时被清掉、之后没人再排，
# 一直“排队中”到第二天。做完一批后剩下的要接着排下次时间；没有进展的不自动反复。 ----
def _liepin_binds(env,n):
    records=[]
    for i in range(n):
        case=env.m.cases.create('https://h.liepin.com/job/showlistpage','猎聘岗位'+str(i));case['platform']='liepin';env.m.cases.save(case)
        records.append(_record(env,kind='job_bind',platform='liepin',case_id=case['id'],encrypt_id='9000000'+str(i),title='职位'+str(i),at=time.time()+i/1000))
    return records


async def _run_liepin(env):
    env.state['busy']=None
    return await be.run_direct(env.m,{'id':'l'*32,'mode':'liepin_errand'},LiepinSession())


async def test_liepin_leftover_binds_resume_until_the_queue_is_empty_12_25(env,liepin):
    records=_liepin_binds(env,be.AUTO_RESUME_MAX+3)  # 比每条的自动续做上限还多：有进展就不算用掉次数
    env.m.account_execution.navigation_room=lambda need,**kw:True
    result=await _run_liepin(env)
    assert '自动接着做' in result['summary'] and '点“继续处理”' not in result['summary']
    for turn in range(len(records)-1):
        left=[r for r in env.db.list(be.KIND) if r['kind']=='job_bind' and r['status']=='pending']
        assert left and all(r['waiting']['auto'] is True and r['waiting']['next_at']>time.time() for r in left),turn
        due=max(r['waiting']['next_at'] for r in left)+1
        assert await be.resume_due(env.m,now=due)==['liepin'],turn
        await _run_liepin(env)
    assert not be._queue(env.db,'liepin')


async def test_liepin_leftover_bind_waits_for_the_next_hour_when_the_run_used_the_budget_12_25(env,liepin):
    from cloakup.account_execution import _budget_clock
    records=_liepin_binds(env,2)
    env.m.account_execution.navigation_room=lambda need,**kw:not liepin.calls['details'] and not liepin.calls['reads']  # 做完一个就不够了
    await _run_liepin(env)
    left=env.db.get(be.KIND,records[1]['id'])
    assert left['status']=='pending' and left['waiting']['auto'] is True and '整页跳转' in left['waiting']['reason']
    assert left['waiting']['next_at']>=_budget_clock(time.time())[2]


async def test_boss_leftover_binds_resume_by_themselves_12_25(env):
    records=[_record(env,kind='job_bind',encrypt_id='bossJOB00000'+str(i),title='岗位'+str(i),job_url=bj.job_url('bossJOB00000'+str(i))) for i in range(be.DIRECT_BINDS+1)]
    await be.run_direct(env.m,{'id':'d'*32},Session())
    [left]=[r for r in env.db.list(be.KIND) if r['status']=='pending']
    assert len(records)==be.DIRECT_BINDS+1 and left['waiting']['auto'] is True and left['waiting']['next_at']>time.time()


async def test_a_run_without_progress_hands_the_queue_back_12_25(env,liepin):
    [record]=_liepin_binds(env,1);liepin.calls['blocker']='unreadable'
    result=await _run_liepin(env)
    left=env.db.get(be.KIND,record['id'])
    assert result['errand_ids']==[] and left['status']=='pending' and left['waiting']['auto'] is False and '继续处理' in left['waiting']['reason']
    assert await be.resume_due(env.m,now=time.time()+86400)==[] and env.state['created']==[]
