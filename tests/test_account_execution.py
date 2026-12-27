import asyncio
import time
from types import SimpleNamespace as NS
import pytest
from cloakup.account_execution import AccountExecution
from cloakup.storage import Database
from cloakup.workbench import Workbench
from test_agent_workspace import setup,two_jobs,publish_validated,edit_release  # noqa: F401  setup 是 fixture


def test_independent_pause_persistence_and_truthful_live_owner(tmp_path):
 a=AccountExecution(Database(tmp_path))
 a.set_task('first',['one'],'running');a.set_task('second',['two'],'running')
 a.set_task('first',['one'],'paused')
 assert not a.can_send('one') and a.can_send('two')
 assert a.case_ids()==['two']
 restored=AccountExecution(Database(tmp_path))
 assert restored.members()[0]['history']
 assert restored.view(None,False)['status']=='idle'
 assert restored.view({'id':'owner','status':'running','active_case_id':'two'},True)['active_case_id']=='two'


def test_two_tasks_join_one_executor_and_pause_does_not_stop_other(tmp_path,monkeypatch):
 m=Workbench(tmp_path);started=[];gate=None
 async def execute(job,recipe):
  started.append(job['id']);job['status']='running'
  try:await asyncio.Event().wait()
  finally:job['status']='cancelled'
 monkeypatch.setattr(m,'execute',execute)
 async def generate(key):return {}
 monkeypatch.setattr(m,'generate_definition_plan',generate)
 async def scenario():
  ids=[]
  for name in ['岗位一','岗位二']:
   c=m.cases.create('https://www.zhipin.com/web/chat/job-list');m.cases.bind_job(c,{'title':name,'requirements':'招聘'})
   m.cases.set_autonomy(c,True,source='test')
   # 同一网站的不同场景才是不同任务；同一场景只能一个任务。
   d=m.definitions.save({'config':{'name':name,'schedule':{'enabled':False},'website':'https://www.zhipin.com/','scenario':'寻访-'+name,'goal':'取得简历','engine':'boss_sourcing','sourcing_mode':'quota','case_ids':[c['id']]}})
   ids.append((d['id'],c['id']))
  r1=await m.start_account_task(ids[0][0]);await asyncio.sleep(0)
  r2=await m.start_account_task(ids[1][0]);assert r1['id']==r2['id']
  await m.account_task_action(ids[0][0],{'action':'pause'})
  assert not m.account_execution.can_send(ids[0][1]) and m.account_execution.can_send(ids[1][1])
  assert len(started)==1
  await m.account_task_action(ids[0][0],{'action':'resume'})
  assert m.account_execution.can_send(ids[0][1])
  await m.action(r1['id'],{'action':'takeover'})
  assert m.jobs[r1['id']]['manual_takeover'] and m.jobs[r1['id']]['pause_requested']
 try:m.call(scenario())
 finally:m.close()


async def test_browser_closed_while_idle_is_reported_before_any_page_work_12_04(tmp_path,monkeypatch):
 # 12-04 现场：Mac 夜里睡眠（8:52 才醒），两个执行浏览器在时段外断开；9:30 开窗第一下打开页面报 TargetClosedError。
 # 每轮开始碰页面之前先看浏览器还在不在：不在就报带类型的单条级错误 browser_closed_idle（看护据此重启、不跑只读核对轮），不读、不写。
 from cloakup import autopilot as ap
 from cloakup.sourcing import SourcingError,classify
 a=AccountExecution(Database(tmp_path));a.set_task('task',['case'],'running')
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':True},'candidates':{}}
 synced=[]
 async def checkpoint(job):pass
 async def sync(manager,job,session,loaded):synced.append(loaded['id']);return 1
 monkeypatch.setattr(ap,'sync_and_follow',sync)
 manager=NS(account_execution=a,cases=NS(load=lambda cid:case,list=lambda:[case]),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),
            checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:None,browser_alive=lambda session:False)
 with pytest.raises(SourcingError) as caught:await ap.run_account_executor(manager,{'params':{'new_contacts':True}},object())
 assert classify(caught.value)==('item','browser_closed_idle') and synced==[]


async def test_unseen_resume_offer_skips_outreach_until_inbox_returns(tmp_path,monkeypatch):
 from cloakup import autopilot as ap
 a=AccountExecution(Database(tmp_path));a.set_task('task',['case'],'running')
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':True},'candidates':{}}
 contacts=[];events=[]
 async def checkpoint(job):pass
 async def sync(manager,job,session,loaded):
  job.setdefault('inbound_resume_cases',[]).append(loaded['id']);return 1
 async def contact(*args):contacts.append(args[-1]['id'])
 class EndPass(Exception):pass
 async def sleep(seconds):raise EndPass
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap,'first_contact',contact);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 manager=NS(account_execution=a,cases=NS(load=lambda cid:case,list=lambda:[case]),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:events.append(args[-1]))
 job={'params':{'new_contacts':True}}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,object())
 assert contacts==[] and any('同意接收' in text for text in events)


async def test_account_pass_prioritizes_all_inboxes_and_paused_job_is_read_only(tmp_path,monkeypatch):
 from cloakup import autopilot as ap
 a=AccountExecution(Database(tmp_path));a.set_task('task-one',['one'],'paused');a.set_task('task-two',['two'],'running')
 cases={cid:{'id':cid,'anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True},'candidates':{}} for cid in ['one','two']}
 calls=[]
 async def checkpoint(job):pass
 async def sync(manager,job,session,case):calls.append((case['id'],job['params']['read_only']));return 1
 class EndPass(Exception):pass
 async def sleep(seconds):raise EndPass
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 manager=NS(account_execution=a,cases=NS(load=lambda cid:cases[cid]),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None)
 job={'params':{'new_contacts':False}}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,object())
 assert calls==[('two',False)]
 assert job['active_case_id'] is None


async def test_all_paused_executor_has_heartbeat_but_no_browser_work(tmp_path,monkeypatch):
 from cloakup import autopilot as ap
 a=AccountExecution(Database(tmp_path));a.set_task('one',['case'],'paused')
 class EndIdle(Exception):pass
 async def sleep(n):raise EndIdle
 async def checkpoint(job):pass
 async def sync(*args):raise AssertionError('paused task must not read browser')
 monkeypatch.setattr(ap.asyncio,'sleep',sleep);monkeypatch.setattr(ap,'sync_and_follow',sync)
 manager=NS(account_execution=a,checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:None)
 job={'params':{}}
 with pytest.raises(EndIdle):await ap.run_account_executor(manager,job,object())
 assert job['autopilot_stage']=='standby' and job['active_case_id'] is None and job['next_check_at'] is None
 assert a.view({'id':'owner','status':'running'},True)['status']=='standby'


def test_completed_goal_cannot_start_until_target_increased(tmp_path,monkeypatch):
 m=Workbench(tmp_path)
 async def scenario():
  c=m.cases.create('https://www.zhipin.com/web/chat/job-list');m.cases.bind_job(c,{'title':'岗位','requirements':'招聘'})
  m.cases.set_autonomy(c,True,source='test');p=m.cases.add_candidate(c,'person','https://www.zhipin.com/web/chat/index',{'summary':'职业经历'});m.cases.attach_resume(c,p['id'],'platform-message:file')
  d=m.definitions.save({'config':{'name':'任务','website':'https://www.zhipin.com/','scenario':'寻访','goal':'取得简历','engine':'boss_sourcing','sourcing_mode':'quota','case_ids':[c['id']]}})
  m.account_execution.set_task(d['id'],[c['id']],'completed')
  history=list(m.account_execution.members()[0]['history'])
  with pytest.raises(ValueError,match='请先调整目标人数'):
   await m.start_account_task(d['id'])
  assert m.account_execution.members()[0]['status']=='completed' and m.account_execution.members()[0]['history']==history
  d['config']['target_resumes']=2;m.definitions.save({'expected_revision':d['revision'],'config':d['config']},d['id'])
  async def create(*a,**k):return {'id':'new-owner'}
  m.jobs['new-owner']={'id':'new-owner','status':'succeeded'};monkeypatch.setattr(m,'create',create)
  await m.start_account_task(d['id']);assert m.account_execution.members()[0]['status']=='running'
 try:m.call(scenario())
 finally:m.close()


async def test_continuous_task_remains_running_after_any_resume_count(tmp_path,monkeypatch):
 from cloakup import autopilot as ap
 a=AccountExecution(Database(tmp_path));a.set_task('continuous',['case'],'running')
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True},'execution':{},'candidates':{'p':{'id':'p','resumes':['file']}}}
 async def checkpoint(*a):pass
 async def sync(*a):return 1
 class EndPass(Exception):pass
 async def sleep(*a):raise EndPass
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 manager=NS(account_execution=a,cases=NS(load=lambda cid:case,list=lambda:[case]),definitions=NS(get=lambda tid:{'config':{'sourcing_mode':'continuous','target_resumes':1}}),checkpoint=checkpoint,persist=lambda job:None)
 with pytest.raises(EndPass):await ap.run_account_executor(manager,{'params':{'new_contacts':False}},object())
 assert a.members()[0]['status']=='running'


@pytest.mark.parametrize('error,stops',[('未找到唯一的实际页面控件：推荐',False),('平台出现校验，自动沟通已停止',True),('BOSS 已显示登录表单，请在专用窗口重新登录后继续',True)])
async def test_outreach_entry_failure_does_not_stop_the_inbox(tmp_path,monkeypatch,error,stops):
 # 11-24 13:35：推荐页卡在“加载中”，开聊报“未找到唯一的实际页面控件：推荐”，整个任务被停，收件也跟着停了。
 from cloakup import autopilot as ap
 from cloakup.sourcing import SourcingError
 a=AccountExecution(Database(tmp_path));a.set_task('task',['case'],'running')
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':True},'candidates':{}}
 events=[]
 async def checkpoint(job):pass
 async def sync(manager,job,session,loaded):return 1
 async def contact(*args):raise SourcingError(error)
 class EndPass(Exception):pass
 async def sleep(seconds):raise EndPass
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap,'first_contact',contact);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 import cloakup.greeting_policy as gp
 monkeypatch.setattr(gp,'key',lambda *a:'k')
 manager=NS(account_execution=a,db=NS(get=lambda *a:{}),cases=NS(load=lambda cid:case,list=lambda:[case]),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:events.append(args[-1]))
 job={'params':{'new_contacts':True},'outreach_deferrals':{'2000-01-01':{'case':5}}}
 if stops:
  with pytest.raises(SourcingError):await ap.run_account_executor(manager,job,object())
 else:
  with pytest.raises(EndPass):await ap.run_account_executor(manager,job,object())
  assert any('开聊入口暂不可用' in text for text in events)
  # 11-24 Task 9：当天该岗位入口失败次数记在执行器记录上，attention 累计到 3 次生成待办；旧日期的计数在写入时清掉
  from cloakup.autonomy import day_key
  assert job['outreach_deferrals']=={day_key():{'case':1}}


async def test_each_cycle_checks_the_current_boss_page(monkeypatch):
 from cloakup import autopilot as ap, page_health
 seen=[]
 async def heal(session,kind):seen.append(kind);return {'healthy':True}
 monkeypatch.setattr(page_health,'heal',heal)
 await ap.check_page_health(NS(page=NS(url='https://www.zhipin.com/web/chat/index')))
 await ap.check_page_health(NS(page=NS(url='about:blank')))
 await ap.check_page_health(object())
 assert seen==['chat']


def test_unvalidated_job_stops_alone(setup):
 # 岗位 b 的事实在验收后变了：只停 b 的发送，a 照常；任务不暂停。
 lab,m,t,c=setup;other=two_jobs(lab,m,t,c);release,_=publish_validated(lab,t)
 edit_release(lab,t,lambda b:b['sources'][1]['facts'].append({'kind':'duties','value':'新职责','status':'confirmed'}))
 a=m.account_execution;a.set_task(t['id'],[c['id'],other['id']],'running')
 assert a.availability(c['id'])['state']!='job_not_validated' and a.availability(c['id'])['state']!='release_changed'
 assert a.availability(other['id'])=={'allowed':False,'state':'job_not_validated','reason':'该岗位验收已失效，只停这个岗位','next_at':None}
 m.db.put('agent_release',t['id'],{**m.db.get('agent_release',t['id']),'version_id':'other'})
 assert a.availability(c['id'])['state']=='release_changed'


async def test_lapsed_job_validation_is_reported_as_its_own_stage(tmp_path,monkeypatch):
 from cloakup import autopilot as ap
 a=AccountExecution(Database(tmp_path));a.set_task('task',['b'],'running')
 monkeypatch.setattr(a,'availability',lambda cid,now=None:{'allowed':False,'state':'job_not_validated','reason':'该岗位验收已失效，只停这个岗位','next_at':None})
 events=[]
 async def checkpoint(job):pass
 class EndPass(Exception):pass
 async def sleep(seconds):raise EndPass
 monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 manager=NS(account_execution=a,cases=NS(load=lambda cid:{'id':cid,'anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True},'candidates':{}}),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),
            checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:events.append(args[-1]))
 job={'params':{'new_contacts':True}}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,object())
 assert job['autopilot_stage']=='job_not_validated' and events==['部分岗位验收已失效，这些岗位暂停发送，其他岗位继续']


def _outreach_env(tmp_path,monkeypatch,tasks,rounds,outcome=lambda cid:'contacted',start=1_000_000.0,step=1000,schedule=None):
 # 首聊调度：tasks 为 [(任务编号,成员表,每日总额)]；first_contact 用替身，入口照常按任务额度复核，成功时在岗位上记一次当天占位。
 # 时钟由 sleep 推进，跑满 rounds 轮后结束；任务当天目标固定为总额，便于按份额断言。
 from cloakup import autopilot as ap, job_quota
 import cloakup.greeting_policy as gp
 a=AccountExecution(Database(tmp_path));defs={};cases={}
 for tid,members,limit in tasks:
  ids=[m['case_id'] for m in members];a.set_task(tid,ids,'running')
  defs[tid]={'id':tid,'config':{'members':members,'case_ids':ids,'execution':{'daily_new_limit':limit},'target_resumes':99,**({'schedule':schedule} if schedule else {})}}
  for cid in ids:cases[cid]={'id':cid,'anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':True},'candidates':{}}
 store=NS(load=lambda cid:cases[cid],list=lambda:list(cases.values()))
 clock=[start];synced=[];contacts=[];events=[];attempts=[];attempt_at=[]
 monkeypatch.setattr(ap,'time',NS(time=lambda:clock[0]))
 # 占位时间跟替身时钟走（每小时上限、批次间隔以占位时间为准）。给定 start 时“今天”也跟替身时钟走；
 # 默认时钟每轮前进很多天，“今天”固定为真实当天，占位都算当天，便于按份额断言。
 timed=start!=1_000_000.0
 if timed:monkeypatch.setattr(ap,'day_key',lambda now=None,_d=ap.day_key:_d(now or clock[0]))
 else:
  today=ap.day_key();monkeypatch.setattr(ap,'day_key',lambda now=None:today);monkeypatch.setattr(job_quota,'day_key',lambda now=None:today)
 monkeypatch.setattr(job_quota,'task_target',lambda tid,limit,day,**kw:limit)
 monkeypatch.setattr(ap,'random',NS(randint=lambda lo,hi:1))
 monkeypatch.setattr(gp,'key',lambda *a:'k')
 async def checkpoint(job):pass
 async def sync(manager,job,session,case):synced.append(case['id']);return 1
 async def contact(manager,job,session,case):
  attempts.append(case['id']);attempt_at.append(clock[0]);task=next(t for t in defs.values() if case['id'] in t['config']['case_ids'])
  if not job_quota.allowed(store,task,case['id'],ap.day_key()):return 'blocked'
  result=outcome(case['id'])
  if result=='claimed_blocked':
   # 已占位、点了发送但拿不到回执（delivery_unknown）：first_contact 返回 'blocked'。
   case['candidates']['u%d'%len(attempts)]={'outbox':[{'intent':'first_contact','status':'delivery_unknown','claimed_at':clock[0]}]};return 'blocked'
  if result=='contacted':
   contacts.append(case['id'])
   case['candidates']['p%d'%len(contacts)]={'outbox':[{'intent':'first_contact','status':'sent','claimed_at':clock[0]}]}
  return result
 class EndPass(Exception):pass
 job={'params':{'new_contacts':True}}
 async def sleep(seconds):
  clock[0]+=step
  if job.get('autopilot_cycle',0)>=rounds[0]:raise EndPass
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap,'first_contact',contact);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 manager=NS(account_execution=a,db=NS(get=lambda *a:{}),cases=store,definitions=NS(get=lambda tid:defs[tid]),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:events.append(args[-1]))
 async def run():
  with pytest.raises(EndPass):await ap.run_account_executor(manager,job,object())
 def restart():job.clear();job['params']={'new_contacts':True}
 return NS(job=job,run=run,restart=restart,synced=synced,contacts=contacts,attempts=attempts,attempt_at=attempt_at,events=events,cases=cases,rounds=rounds,clock=clock,account=a)


def _job(cid,weight=1,outreach='active'):
 return {'case_id':cid,'weight':weight,'outreach':outreach}


async def test_outreach_picks_job_by_weight_share(tmp_path,monkeypatch):
 # 权重 a=3、b=1，任务当天目标 8：份额 6:2；多轮后按份额分配，任务合计不超过目标。
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a',3),_job('b',1)],8)],[20])
 await env.run()
 assert env.contacts.count('a')==6 and env.contacts.count('b')==2 and len(env.contacts)==8


async def test_exhausted_job_yields_to_others_until_next_day(tmp_path,monkeypatch):
 # a 推荐页今天没人可联系：当天不再尝试，额度让给 b，直到任务目标；次日 a 重新参与。
 from cloakup import autopilot as ap
 calls=[]
 def outcome(cid):calls.append(cid);return 'no_candidates' if cid=='a' else 'contacted'
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a'),_job('b')],4)],[12],outcome)
 await env.run()
 today=ap.day_key()
 assert calls.count('a')==1 and env.contacts==['b']*4
 assert env.job['outreach_exhausted']=={today:['a']} and env.events.count('该岗位今天推荐页暂无可联系的人，额度让给其他岗位')==1
 monkeypatch.setattr(ap,'day_key',lambda now=None:'2099-01-01')
 env.rounds[0]+=2;del env.job['autopilot_cycle']
 calls.clear();await env.run()
 assert 'a' in calls and today not in env.job['outreach_exhausted']


async def test_screened_out_job_yields_for_now_but_not_for_the_day(tmp_path,monkeypatch):
 # 11-27 首聊前初筛：a 本批审阅的人都不符合必须项，先让 b 开聊、约 30 分钟后再看 a；不算“今天没人可联系”，不让出当天额度。
 from cloakup import autopilot as ap,logbook
 logged=[];monkeypatch.setattr(logbook,'log',lambda *a,**kw:logged.append(kw))
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a'),_job('b')],4)],[4],lambda cid:'screened_out' if cid=='a' else 'contacted')
 # 替身时钟每次 sleep 前进很多；把 30 分钟的让位放大，确认让位期间 a 不再被选中。
 waits=[];monkeypatch.setattr(ap,'jitter',lambda s,*a:waits.append(s) or (s*10**4 if s==1800 else s))
 await env.run()
 assert 1800 in waits and env.attempts.count('a')==1 and env.contacts==['b','b']
 assert not env.job.get('outreach_exhausted')
 assert env.events.count('该岗位本批审阅的人不符合必须项或初筛暂不可用，先让其他岗位开聊，约 30 分钟后再看')==1
 assert any(e.get('type')=='outreach_screened_out' and e.get('case_id')=='a' and e.get('task_id')=='t1' and e.get('actor')=='executor' and e.get('reason')=='all_reviewed_rejected_or_unscreened' for e in logged)


async def test_view_cap_drains_job_for_the_rest_of_the_day(tmp_path,monkeypatch):
 # 打开资料到当天上限：执行器当天不再为该岗位进入推荐页（不再调用首聊/打开列表），首聊额度让给其他岗位；次日恢复。
 from cloakup import autopilot as ap
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a'),_job('b')],4)],[8],lambda cid:'views_exhausted' if cid=='a' else 'contacted')
 await env.run()
 assert env.attempts.count('a')==1 and env.contacts==['b']*4
 assert env.job['outreach_exhausted']=={ap.day_key():['a']}


async def test_withdrawn_job_still_syncs_inbox_but_no_outreach(tmp_path,monkeypatch):
 # 撤下的 b：收件照常同步与回复，从不进入首聊；额度全部给 a。
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('b',5,'withdrawn'),_job('a')],3)],[8])
 await env.run()
 assert 'b' in env.synced and 'b' not in env.attempts and env.contacts==['a']*3


async def test_no_round_ends_after_first_success(tmp_path,monkeypatch):
 # a 首聊成功后，另一任务的 b 仍会被调度，不再“成功一次就结束”。
 # 11-28 第二批 C：两批首聊之间按账号隔约 15 分钟，b 在间隔过后的下一轮开聊；下一批先轮到上一批之后的任务，a 不会一直抢先。
 # 成员表按最近更新在前排列：后登记的 t1 排在前面（Fix round 1 去掉按任务的休息计时后，不再每轮改写成员记录的顺序）。
 env=_outreach_env(tmp_path,monkeypatch,[('t2',[_job('b')],5),('t1',[_job('a')],5)],[2])
 await env.run()
 assert env.contacts==['a','b']


def _aligned(text):
 from datetime import datetime
 from zoneinfo import ZoneInfo
 return datetime.strptime(text,'%Y-%m-%d %H:%M').replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()


def _hour_of(t):
 return int((t-_aligned('2026-11-27 00:00'))//3600)


async def test_hourly_first_contact_cap_holds_even_late_in_the_day(tmp_path,monkeypatch):
 # 11-27 9–10 点 20 次首聊开了 17 次：每小时最多 ceil(20 ÷ 13 × 2)=4 次（每批照常 1–3 次，到上限截断），到上限等下一个整点；
 # 22 点额度还剩 20 次也不加速（宁缺毋滥）。批次间隔设为 0，只看每小时上限。11-28 外挂警告加固：倍数 2→1.5，ceil(20 ÷ 13 × 1.5)=3。
 from cloakup import autopilot as ap
 monkeypatch.setattr(ap,'jitter',lambda s,*a:s);monkeypatch.setattr(ap,'OUTREACH_BATCH_GAP',0)
 # 11-28 警告后降强度：账号每天 8 次、每小时再封顶 2 次（8 ÷ 13 × 1.5 取整为 1，这里用 5.5 小时的时段：ceil(8 ÷ 5.5 × 1.5)=3，封顶为 2）。
 schedule={'enabled':True,'timezone':'Asia/Shanghai','weekdays':[0,1,2,3,4,5,6],'windows':[{'start':'18:00','end':'23:30'}]}
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a')],20)],[24],start=_aligned('2026-11-27 22:00'),step=10,schedule=schedule)
 monkeypatch.setattr(ap,'random',NS(randint=lambda lo,hi:3))  # 每批抽到 3 次：到上限截成 2 次
 await env.run()
 claims=[m['claimed_at'] for c in env.cases['a']['candidates'].values() for m in c['outbox']]
 per_hour={}
 for t in claims:per_hour[_hour_of(t)]=per_hour.get(_hour_of(t),0)+1
 assert sorted(per_hour.values())==[2,2] and len(claims)==4
 assert env.events.count('本小时首聊已达上限（2/2），等到下一个整点再继续首聊，收件和回复照常；每天额度是上限不是目标，系统自行控制节奏，不需要处理')==2
 assert '开始主动开聊批次，最多提交 2 次' in env.events and '开始主动开聊批次，最多提交 3 次' not in env.events


async def test_first_contact_batches_are_spaced_about_fifteen_minutes(tmp_path,monkeypatch):
 # 11-27 9–10 点首聊批次约 30 秒一批连着开：两批之间至少 jitter(900)；按账号算，跨任务也一样。
 from cloakup import autopilot as ap
 waits=[];monkeypatch.setattr(ap,'jitter',lambda s,*a:waits.append(s) or s)
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a')],20),('t2',[_job('b')],20)],[30],start=_aligned('2026-11-27 09:00'),step=10)
 await env.run()
 assert 900 in waits and len(env.attempt_at)>=3
 assert all(b-a>=900 for a,b in zip(env.attempt_at,env.attempt_at[1:]))


async def test_liepin_claims_do_not_delay_or_use_up_boss_first_contacts(tmp_path,monkeypatch):
 # 12-02 猎聘第 3b 批 Task 2（Review Focus 3）：猎聘岗位本小时刚占位 8 次首聊。BOSS 执行器的当天计数、本小时计数、批次间隔都只看 BOSS 岗位，照常开第一批。
 from cloakup import autopilot as ap
 monkeypatch.setattr(ap,'jitter',lambda s,*a:s);start=_aligned('2026-11-27 09:00')
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a')],20)],[3],start=start,step=10)
 env.cases['l']={'id':'l','platform':'liepin','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True},'execution':{},'candidates':{'p%d'%i:{'outbox':[{'intent':'first_contact','status':'sent','claimed_at':start}]} for i in range(8)}}
 await env.run()
 assert env.contacts==['a'] and env.attempt_at[0]-start<900 and not any('本小时首聊已达上限' in e for e in env.events)


async def test_batch_gap_counts_a_delivery_unknown_submission(tmp_path,monkeypatch):
 # 复审 Fix 1：a 的提交回执不明（delivery_unknown，first_contact 返回 'blocked'），也算一次首聊批次；另一任务的 b 要等约 15 分钟，不是约 30 秒后就开。
 from cloakup import autopilot as ap
 monkeypatch.setattr(ap,'jitter',lambda s,*a:s)
 env=_outreach_env(tmp_path,monkeypatch,[('t2',[_job('b')],20),('t1',[_job('a')],20)],[6],lambda cid:'claimed_blocked' if cid=='a' else 'contacted',start=_aligned('2026-11-27 09:00'),step=10)
 await env.run()
 assert env.attempts[:2]==['a','b'] and env.attempt_at[1]-env.attempt_at[0]>=900


async def test_batch_gap_survives_a_new_run_record(tmp_path,monkeypatch):
 # 复审 Fix 1：看护重启、自动发布恢复、页面恢复、管理员启动都会建新的运行记录；间隔按岗位上已存的占位时间算，刚开完一批就重启也照样等约 15 分钟。
 from cloakup import autopilot as ap
 monkeypatch.setattr(ap,'jitter',lambda s,*a:s)
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a')],20)],[1],start=_aligned('2026-11-27 09:00'),step=10)
 await env.run()
 assert len(env.attempt_at)==1
 env.restart();env.rounds[0]=6;await env.run()
 assert len(env.attempt_at)>=2 and env.attempt_at[1]-env.attempt_at[0]>=900


async def test_zero_quota_does_not_report_the_hourly_cap(tmp_path,monkeypatch):
 # 复审 Minor 2：账号当天额度为 0 时不发“本小时首聊已达上限（0/0）”。
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a')],0)],[3],start=_aligned('2026-11-27 09:00'),step=10)
 await env.run()
 assert not env.attempts and not any('本小时首聊已达上限' in e for e in env.events)


async def test_blocked_batch_backs_off_about_ten_to_fifteen_minutes(tmp_path,monkeypatch):
 # 11-27 审阅上限／模型选择暂不联系后约 30 秒就重来：被拦后退避 jitter(720)，不再约 30 秒重试。
 from cloakup import autopilot as ap
 waits=[];monkeypatch.setattr(ap,'jitter',lambda s,*a:waits.append(s) or s)
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a')],20)],[12],lambda cid:'blocked',start=_aligned('2026-11-27 09:00'),step=10)
 await env.run()
 assert 720 in waits and len(env.attempt_at)>=2
 assert all(b-a>=720 for a,b in zip(env.attempt_at,env.attempt_at[1:]))


async def test_temporarily_unavailable_job_keeps_its_share(tmp_path,monkeypatch):
 # a 暂时不能开聊（开关关闭、隔离、话术核验未到期等）不是“今天没人可联系”：b 用完自己的份额就停，不占 a 的额度。
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a',3),_job('b',1)],8)],[10])
 env.cases['a']['execution']['new_contacts']=False
 await env.run()
 assert env.contacts==['b','b'] and 'a' not in env.attempts and not env.job.get('outreach_exhausted')


@pytest.mark.parametrize('seed',['oops',{'2000-01-01':'bad'},None])
async def test_outreach_deferral_counter_tolerates_malformed_record(tmp_path,monkeypatch,seed):
 # 复审 Minor 4：执行器记录上的计数被写坏（旧版本或手改）时不崩，按当天重新计数
 from cloakup import autopilot as ap
 from cloakup.sourcing import SourcingError
 from cloakup.autonomy import day_key
 a=AccountExecution(Database(tmp_path));a.set_task('task',['case'],'running')
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':True},'candidates':{}}
 async def checkpoint(job):pass
 async def sync(manager,job,session,loaded):return 1
 async def contact(*args):raise SourcingError('未找到唯一的实际页面控件：推荐')
 class EndPass(Exception):pass
 async def sleep(seconds):raise EndPass
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap,'first_contact',contact);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 import cloakup.greeting_policy as gp
 monkeypatch.setattr(gp,'key',lambda *a:'k')
 manager=NS(account_execution=a,db=NS(get=lambda *a:{}),cases=NS(load=lambda cid:case,list=lambda:[case]),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:None)
 job={'params':{'new_contacts':True},'outreach_deferrals':seed}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,object())
 assert job['outreach_deferrals']=={day_key():{'case':1}}


def _risk_member(a,notice_at,resume_at):
 """11-28 第一批 D：平台风险提示暂停（notice_at），管理员恢复（resume_at）后的成员记录。"""
 m=a.set_task('task',['case'],'running');m['platform_risk']={'text':'操作过于频繁','at':notice_at}
 m['history']=[{'at':notice_at,'status':'paused','actor':'system','reason':'platform_risk_notice'},{'at':resume_at,'status':'running','actor':'admin','reason':'start_or_resume'}]
 a.db.put('account_task','task',m);return m


def _shanghai(text):
 from datetime import datetime
 from zoneinfo import ZoneInfo
 return datetime.strptime(text,'%Y-%m-%d %H:%M').replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()


def test_outreach_is_held_for_the_rest_of_the_resume_day_after_a_risk_notice(tmp_path):
 from cloakup.autopilot import risk_notice_holds_outreach
 a=AccountExecution(Database(tmp_path))
 m=_risk_member(a,_shanghai('2026-11-28 10:00'),_shanghai('2026-11-28 15:00'))
 assert risk_notice_holds_outreach(m,_shanghai('2026-11-28 23:20')) and not risk_notice_holds_outreach(m,_shanghai('2026-11-29 09:00'))
 # 晚上出提示、第二天上午才恢复：按恢复那天算，当天不首聊，再下一天正常。
 m=_risk_member(a,_shanghai('2026-11-28 23:00'),_shanghai('2026-11-29 09:10'))
 assert risk_notice_holds_outreach(m,_shanghai('2026-11-29 20:00')) and not risk_notice_holds_outreach(m,_shanghai('2026-11-30 09:00'))
 assert not risk_notice_holds_outreach({'history':m['history']},_shanghai('2026-11-29 20:00'))


@pytest.mark.parametrize('days_ago',[0,2])
async def test_risk_notice_resume_day_keeps_inbox_and_replies_but_no_first_contact(tmp_path,monkeypatch,days_ago):
 # 11-28 第一批 D：管理员恢复后当天收件、回复照常，不进推荐页首聊；次日恢复正常首聊。
 from cloakup import autopilot as ap
 a=AccountExecution(Database(tmp_path))
 now=time.time()-days_ago*86400;_risk_member(a,now-120,now-60)
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':True},'candidates':{}}
 contacts=[];events=[];synced=[]
 async def checkpoint(job):pass
 async def sync(manager,job,session,loaded):synced.append(loaded['id']);return 1
 async def contact(*args):contacts.append(args[-1]['id'])
 class EndPass(Exception):pass
 async def sleep(seconds):raise EndPass
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap,'first_contact',contact);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 manager=NS(account_execution=a,cases=NS(load=lambda cid:case,list=lambda:[case]),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:events.append(args[-1]))
 job={'params':{'new_contacts':True}}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,object())
 assert synced==['case']
 if days_ago:assert contacts==['case'] and not any('今天不再首聊' in text for text in events)
 else:assert contacts==[] and any('今天不再首聊' in text for text in events)


def test_auto_restart_run_marks_its_jobs_for_a_read_only_first_pass(tmp_path,monkeypatch):
 # 11-28 终审：看护在 TimeoutError／TargetClosedError 后重启执行器，事件说“先只读核对原会话”，但新运行的第一轮照常回复和首聊。
 # 系统自动重启（auto_restart_after_error）启动或加入执行器时，在运行记录上标出这个任务的岗位，第一轮按只读恢复轮次处理；管理员启动不标。
 m=Workbench(tmp_path)
 async def execute(job,recipe):
  job['status']='running'
  try:await asyncio.Event().wait()
  finally:job['status']='cancelled'
 monkeypatch.setattr(m,'execute',execute)
 async def generate(key):return {}
 monkeypatch.setattr(m,'generate_definition_plan',generate)
 async def scenario():
  ids=[]
  for name in ['岗位一','岗位二','岗位三']:
   c=m.cases.create('https://www.zhipin.com/web/chat/job-list');m.cases.bind_job(c,{'title':name,'requirements':'招聘'})
   m.cases.set_autonomy(c,True,source='test')
   d=m.definitions.save({'config':{'name':name,'schedule':{'enabled':False},'website':'https://www.zhipin.com/','scenario':'寻访-'+name,'goal':'取得简历','engine':'boss_sourcing','sourcing_mode':'quota','case_ids':[c['id']]}})
   ids.append((d['id'],c['id']))
  r=await m.start_account_task(ids[0][0],actor='system',reason='auto_restart_after_error');await asyncio.sleep(0)
  assert m.jobs[r['id']]['restart_readonly']==[ids[0][1]]
  await m.start_account_task(ids[1][0])
  assert m.jobs[r['id']]['restart_readonly']==[ids[0][1]]
  await m.start_account_task(ids[2][0],actor='system',reason='auto_restart_after_error')
  assert m.jobs[r['id']]['restart_readonly']==[ids[0][1],ids[2][1]]
  # 11-28 第二批 B（11-27 草稿暂停 311 分钟）：页面问题处理好后系统恢复（page_recovered），第一轮同样只读
  m.account_execution.set_task(ids[1][0],[ids[1][1]],'paused',actor='system',reason='selection_blocked:draft_present')
  await m.start_account_task(ids[1][0],actor='system',reason='page_recovered')
  assert m.jobs[r['id']]['restart_readonly']==[ids[0][1],ids[2][1],ids[1][1]]
  assert m.jobs[r['id']]['restart_readonly_reasons']=={ids[0][1]:'auto_restart_after_error',ids[2][1]:'auto_restart_after_error',ids[1][1]:'page_recovered'}
  await m.action(r['id'],{'action':'takeover'})
 try:m.call(scenario())
 finally:m.close()


async def test_first_cycle_after_an_auto_restart_is_read_only_and_the_next_is_normal(tmp_path,monkeypatch):
 # 11-28 终审：自动重启后的第一轮只读：不回复、不做模型驱动的发送、不首聊，只允许同意接收候选人主动发起的简历；下一轮恢复正常。
 from cloakup import autopilot as ap
 a=AccountExecution(Database(tmp_path));a.set_task('task',['case'],'running',actor='system',reason='auto_restart_after_error')
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':True},'candidates':{}}
 contacts=[];synced=[];logs=[]
 class EndPass(Exception):pass
 async def checkpoint(job):pass
 async def sync(manager,job,session,loaded):synced.append((job['params'].get('read_only'),job['params'].get('inbound_resume_accept')));return 1
 async def contact(*args):contacts.append(len(synced));raise EndPass
 async def sleep(seconds):pass
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap,'first_contact',contact);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 monkeypatch.setattr(ap,'jitter',lambda value,*a,**k:0)
 monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
 manager=NS(account_execution=a,cases=NS(load=lambda cid:case,list=lambda:[case]),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:None)
 job={'params':{'new_contacts':True},'restart_readonly':['case'],'restart_readonly_reasons':{'case':'page_recovered'}}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,object())
 assert synced==[(True,True),(False,None)] and contacts==[2]
 assert job['restart_readonly']==[] and 'read_only' in job['params']
 # 修正轮 1：日志写实际的恢复原因（页面问题处理好后系统恢复 page_recovered）
 assert any(c=='state' and f.get('type')=='restart_read_only_pass' and f.get('case_id')=='case' and f.get('actor')=='executor' and f.get('reason')=='page_recovered' for c,f in logs)


async def test_writable_inbox_runs_before_outreach_after_the_read_only_pass_12_10(tmp_path,monkeypatch):
 # 12-10 BOSS 现场：登录恢复后的只读轮 13:48 结束，各岗位下一次收件按约 20 分钟排，首聊批次却在 13:50、13:53、14:08 先开了三批，
 # 第一次可写收件在 14:15；列表里 8 条带未读数字的来信一直没人看。只读轮之后要先做一轮正常收件，之后才开首聊。
 from cloakup import autopilot as ap
 a=AccountExecution(Database(tmp_path));a.set_task('task',['case'],'running',actor='system',reason='page_recovered')
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':1200},'execution':{'new_contacts':True},'candidates':{}}
 contacts=[];synced=[];clock=[1_800_000_000.0];events=[]
 class EndPass(Exception):pass
 async def checkpoint(job):pass
 async def sync(manager,job,session,loaded):synced.append((round(clock[0]-1_800_000_000),job['params'].get('read_only')));return 1
 async def contact(*args):contacts.append(len(synced));raise EndPass
 async def sleep(seconds):clock[0]+=seconds
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap,'first_contact',contact);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 monkeypatch.setattr(ap.time,'time',lambda:clock[0]);monkeypatch.setattr(ap,'jitter',lambda value,*a,**k:value)
 monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:None)
 manager=NS(account_execution=a,cases=NS(load=lambda cid:case,list=lambda:[case]),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda job,kind,message:events.append(message))
 job={'params':{'new_contacts':True},'restart_readonly':['case'],'restart_readonly_reasons':{'case':'page_recovered'}}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,object())
 # 只读轮之后约 1–2 分钟就是一轮可写收件（不等 20 分钟），首聊在它之后。
 assert [r for _,r in synced]==[True,False] and synced[1][0]<=ap.INBOX_AFTER_RESTART_SECONDS+60 and contacts==[2]
 assert events.count(ap.INBOX_AFTER_RESTART_MESSAGE)==1 and not job.get('inbox_after_restart')


async def test_outreach_is_not_held_forever_when_the_inbox_cannot_run_after_the_read_only_pass_12_10(tmp_path,monkeypatch):
 # 只读轮之后这个岗位一直做不了可写收件（如一直在选中恢复）：首聊最多等 INBOX_AFTER_RESTART_HOLD 秒，不无限期停。
 from cloakup import autopilot as ap
 assert ap.outreach_waits_for_inbox({'inbox_after_restart':{'case':1000+ap.INBOX_AFTER_RESTART_HOLD}},['case'],now=1000)
 assert not ap.outreach_waits_for_inbox({'inbox_after_restart':{'case':1000+ap.INBOX_AFTER_RESTART_HOLD}},['case'],now=1001+ap.INBOX_AFTER_RESTART_HOLD)
 assert not ap.outreach_waits_for_inbox({'inbox_after_restart':{'other':9e12}},['case'],now=1000) and not ap.outreach_waits_for_inbox({},['case'],now=1000)


# ---- 11-28 第二批 D：全局页面操作预算。11-24..27 实测每天 556–1430 次浏览器操作，11-27 9 点一小时 404 次；
# 除 _act 每分钟 18 次外没有任何每小时、每天上限，程序滚动列表和直接刷新连这一条都绕过。按账号每小时 150 次、每天 1500 次（11-28 外挂警告加固下调为 120／1000）。 ----
def _at(text):
 from datetime import datetime
 from zoneinfo import ZoneInfo
 return datetime.strptime(text,'%Y-%m-%d %H:%M').replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()


@pytest.mark.real_limits   # 12-03 BOSS 第 1 级页面操作的真实值 60／350
def test_action_budget_caps_an_hour_and_survives_restart(tmp_path,monkeypatch):
 # 11-27 9 点一小时 404 次操作：超过每小时上限（11-28 外挂警告加固：150→120；警告后降强度：120→40；12-03 BOSS 回复积压，管理员提到 60）的那次在本小时内被拒绝，下一个整点恢复；计数存在库里，重启不清零。
 from cloakup.account_execution import ActionBudgetExhausted
 logs=[];monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
 a=AccountExecution(Database(tmp_path));a.set_task('task',['c1'],'running')
 t=_at('2026-11-27 10:05')   # 标了 real_limits，执行时段上限生效：放在 10 点这个时段内
 for i in range(60):a.spend_action('click',now=t+i)
 state=a.action_budget(now=t+200)
 assert state['hour_used']==60 and state['day_used']==60 and state['exhausted']=='hour' and state['next_at']==_at('2026-11-27 11:00')
 with pytest.raises(ActionBudgetExhausted):a.spend_action('click',now=t+201)
 restored=AccountExecution(Database(tmp_path))
 assert restored.action_budget(now=t+300)['exhausted']=='hour'
 assert restored.availability('c1',now=t+300)=={'allowed':False,'state':'action_budget_hour','reason':'本小时页面操作已达上限，等到下一个整点','next_at':_at('2026-11-27 11:00')}
 # 下一个整点：小时计数从零开始，当天累计保留。
 after=restored.spend_action('navigate',now=_at('2026-11-27 11:00'))
 assert after['hour_used']==1 and after['day_used']==61 and after['exhausted'] is None
 hits=[f for c,f in logs if c=='state' and f.get('type')=='action_budget_exhausted']
 assert len(hits)==1 and hits[0]['scope']=='hour' and hits[0]['actor']=='system' and hits[0]['reason']=='hourly_action_budget' and hits[0]['used']==60 and hits[0]['limit']==60


@pytest.mark.real_limits   # 12-03 BOSS 第 1 级页面操作的真实值 60／350
def test_action_budget_stops_the_day_and_resets_next_day(tmp_path,monkeypatch):
 monkeypatch.setattr('cloakup.account_execution.BOSS_TEMP_LIMITS',None)   # 12-03 当天临时放宽另有用例
 # 11-28 外挂警告加固：每天 1500→1000、每小时 150→120；警告后降强度：250／40；12-03 BOSS 回复积压，管理员提到 350／60（5 个整小时 300 次，第 6 小时再 50 次到 350）。
 from cloakup.account_execution import ActionBudgetExhausted
 logs=[];monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
 a=AccountExecution(Database(tmp_path))
 for hour in range(9):
  for i in range(max(0,min(60,350-hour*60))):a.spend_action('click',now=_at('2026-11-27 %02d:00'%(9+hour))+i)
 state=a.action_budget(now=_at('2026-11-27 19:30'))
 assert state['day_used']==350 and state['exhausted']=='day' and state['next_at']==_at('2026-11-28 00:00')
 with pytest.raises(ActionBudgetExhausted) as err:a.spend_action('click',now=_at('2026-11-27 19:31'))
 assert err.value.scope=='day' and '今天的页面操作已达上限' in str(err.value)
 nxt=a.action_budget(now=_at('2026-11-28 09:00'))
 assert (nxt['day_used'],nxt['hour_used'],nxt['exhausted'])==(0,0,None)
 assert any(f.get('scope')=='day' and f.get('reason')=='daily_action_budget' and f.get('actor')=='system' for c,f in logs if f.get('type')=='action_budget_exhausted')


def test_budget_exempt_actions_count_but_are_never_blocked(tmp_path):
 # 删自己刚打的字、登录后回到原页面这类收尾动作照常计数，但预算用完也不拦（否则字留在框里，恢复后又会暂停任务）。
 a=AccountExecution(Database(tmp_path));t=_at('2026-11-27 09:00')
 for i in range(40):a.spend_action('click',now=t+i)
 assert a.spend_action('type',exempt=True,now=t+200)['hour_used']==41


def test_action_budget_values_may_only_be_made_stricter(monkeypatch):
 # 11-28 外挂警告加固：上限常量 150/1500 → 120/1000；警告后降强度：40/250，整页跳转每小时 6 次。配置仍只能更严。
 from cloakup.config import PacingConfig
 assert (PacingConfig().max_actions_per_hour,PacingConfig().max_actions_per_day)==(40,250)
 assert (PacingConfig(max_actions_per_hour=500,max_actions_per_day=10**6).max_actions_per_hour,PacingConfig(max_actions_per_day=10**6).max_actions_per_day)==(40,250)
 assert PacingConfig(max_actions_per_hour=20,max_actions_per_day=100).max_actions_per_hour==20
 monkeypatch.setenv('CLOAKUP_MAX_ACTIONS_PER_HOUR','30');monkeypatch.setenv('CLOAKUP_MAX_ACTIONS_PER_DAY','99999')
 assert (PacingConfig().max_actions_per_hour,PacingConfig().max_actions_per_day)==(30,250)


def test_full_page_navigations_have_an_hourly_sub_budget_of_six(tmp_path,monkeypatch):
 # 11-28 警告后降强度：整页跳转（打开网址、刷新、后退）每小时最多 6 次（11-28 当天 124 次）。第 7 次不执行；这一页上已开始的点击照常做完，
 # 执行器下一轮起等下一个整点（round_availability 不放行，can_send 中途核对不受影响）；收尾类（exempt）照常计数、不拦；配置只能更严；重启不清零。
 from cloakup.account_execution import ActionBudgetExhausted
 from cloakup.config import PacingConfig
 logs=[];monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
 a=AccountExecution(Database(tmp_path));a.set_task('task',['c1'],'running')
 t=_at('2026-11-27 09:05')
 for i in range(5):a.spend_action('navigate',now=t+i)
 assert a.navigation_room(1,now=t+9) and not a.navigation_room(2,now=t+9) and a.availability('c1',now=t+9)['allowed']
 state=a.spend_action('navigate',now=t+10)
 assert (state['navigate_used'],state['navigate_limit'],state['navigate_exhausted'],state['exhausted'],state['hour_used'])==(6,6,True,None,6)
 with pytest.raises(ActionBudgetExhausted) as err:a.spend_action('navigate',now=t+20)
 assert err.value.scope=='navigate' and err.value.next_at==_at('2026-11-27 10:00') and '整页跳转' in str(err.value)
 assert a.spend_action('click',now=t+21)['hour_used']==7  # 手头这一页上的操作不拦
 assert a.spend_action('navigate',exempt=True,now=t+22)['navigate_used']==7
 restored=AccountExecution(Database(tmp_path))
 assert restored.round_availability('c1',now=t+30)=={'allowed':False,'state':'action_budget_navigate','reason':'本小时整页跳转已达上限，等到下一个整点','next_at':_at('2026-11-27 10:00')}
 assert restored.availability('c1',now=t+30)['allowed'] and restored.can_send('c1') is not None
 after=restored.action_budget(now=_at('2026-11-27 10:00'))
 assert (after['navigate_used'],after['navigate_exhausted'])==(0,False)
 hits=[f for c,f in logs if c=='state' and f.get('type')=='action_budget_exhausted' and f.get('scope')=='navigate']
 assert len(hits)==1 and hits[0]['reason']=='hourly_navigation_budget' and hits[0]['actor']=='system' and (hits[0]['used'],hits[0]['limit'])==(6,6)
 assert PacingConfig().max_navigations_per_hour==6 and PacingConfig(max_navigations_per_hour=50).max_navigations_per_hour==6 and PacingConfig(max_navigations_per_hour=3).max_navigations_per_hour==3


async def test_executor_waits_for_the_next_hour_once_navigations_are_used_up(tmp_path,monkeypatch):
 # 11-28 警告后降强度：本小时整页跳转用完，执行器不收件、不首聊、不碰页面，只等下一个整点；事件只发一次并归入页面操作上限。
 from cloakup import autopilot as ap,daily_report as dr
 a=AccountExecution(Database(tmp_path));a.set_task('task',['case'],'running')
 for _ in range(6):a.spend_action('navigate')
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':True},'candidates':{}}
 synced=[];events=[];loops=[0]
 class EndPass(Exception):pass
 async def checkpoint(job):
  loops[0]+=1
  if loops[0]>5:raise EndPass
 async def sync(*args):synced.append(1);return 1
 async def sleep(seconds):pass
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap,'first_contact',sync);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 manager=NS(account_execution=a,cases=NS(load=lambda cid:case,list=lambda:[case]),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:events.append(args[-1]))
 job={'params':{'new_contacts':True}}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,NS())
 assert not synced and job['autopilot_stage']=='action_budget_navigate' and job['next_check_at']
 hits=[e for e in events if '本小时整页跳转已达上限（6/6）' in e]
 assert len(hits)==1 and '不需要处理' in hits[0] and dr._classify({'kind':'step','message':hits[0]})==('action_budget','waiting')


@pytest.mark.parametrize('scope,text',[('hour','本小时页面操作已达上限（40/40），等到下一个整点再操作页面'),('day','今天的页面操作已达上限（250/250），今天不再操作页面')])
async def test_executor_does_no_page_work_while_the_budget_is_used_up(tmp_path,monkeypatch,scope,text):
 # 本小时预算用完：执行器不收件、不首聊、不碰页面，只等下一个整点；事件只发一次。当天用完同理，事件写明已生成待办。
 from cloakup import autopilot as ap
 a=AccountExecution(Database(tmp_path));a.set_task('task',['case'],'running')
 monkeypatch.setattr(a,'action_budget',lambda now=None:{'hour_used':40 if scope=='hour' else 10,'day_used':250 if scope=='day' else 10,'hour_limit':40,'day_limit':250,'exhausted':scope,'next_at':9e9})
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':True},'candidates':{}}
 synced=[];events=[];loops=[0]
 class EndPass(Exception):pass
 async def checkpoint(job):
  loops[0]+=1
  if loops[0]>5:raise EndPass
 async def sync(*args):synced.append(1);return 1
 async def contact(*args):synced.append(2);return 'contacted'
 async def sleep(seconds):pass
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap,'first_contact',contact);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 manager=NS(account_execution=a,cases=NS(load=lambda cid:case,list=lambda:[case]),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:events.append(args[-1]))
 job={'params':{'new_contacts':True}}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,object())
 assert not synced and job['autopilot_stage']=='action_budget_'+scope and job['next_check_at']==9e9
 assert len(events)==1 and events[0].startswith(text)
 assert ('已生成待办' in events[0])==(scope=='day')


async def test_first_contact_batch_waits_for_page_budget_headroom(tmp_path,monkeypatch):
 # 11-28 二批终审：一批首聊要连着做完（打开推荐页、看资料、写招呼语、打招呼）。本小时或今天剩下的页面操作不到 ACTION_HEADROOM 次就不开批，收件照常。
 from cloakup.account_execution import ACTION_HEADROOM
 asked=[]
 monkeypatch.setattr(AccountExecution,'budget_headroom',lambda self,need,now=None:asked.append(need) or False)
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a')],4)],[3])
 await env.run()
 assert env.attempts==[] and env.synced and ACTION_HEADROOM in asked and ACTION_HEADROOM>=10


async def test_first_contact_batch_keeps_an_inbox_reserve_12_03(tmp_path,monkeypatch):
 # 12-03 现场：10 点这一小时一批首聊用掉 28 次页面操作，收件剩下几次就到顶，BOSS 来信积压。管理员选定回复优先：
 # 开一批首聊前，本小时和今天剩下的页面操作至少要有 ACTION_HEADROOM + OUTREACH_INBOX_RESERVE 次，给下一轮收件留出余量。
 from cloakup import autopilot as ap
 from cloakup.account_execution import ACTION_HEADROOM
 asked=[]
 monkeypatch.setattr(AccountExecution,'budget_headroom',lambda self,need,now=None:asked.append(need) or need<=ACTION_HEADROOM)
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a')],4)],[3])
 await env.run()
 assert ap.OUTREACH_INBOX_RESERVE>=20 and ACTION_HEADROOM+ap.OUTREACH_INBOX_RESERVE in asked and env.attempts==[] and env.synced


async def test_no_first_contact_while_inbox_waits_for_page_budget_12_03(tmp_path,monkeypatch):
 # 12-03 管理员：回复优先。这一轮有岗位的收件因页面操作预算没读成（收件暂缓），本轮不开首聊批次，先等预算恢复把来信处理完。
 from cloakup import autopilot as ap
 from cloakup.account_execution import ActionBudgetExhausted
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a')],4)],[3])
 async def sync(manager,job,session,case):env.synced.append(case['id']);raise ActionBudgetExhausted('hour',env.clock[0]+10)
 monkeypatch.setattr(ap,'sync_and_follow',sync)
 await env.run()
 assert env.synced and env.attempts==[] and any('先处理来信' in e for e in env.events)


async def test_no_first_contact_while_a_reply_is_unanswered_12_03(tmp_path,monkeypatch):
 # 12-03 14:03 现场：重启后的只读轮读完收件（只读不回），接着就开了首聊，22 位的来信还没回。管理员选定回复优先：有来信没回就先不首聊。
 from cloakup import autopilot as ap
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a')],4)],[3])
 env.cases['a']['candidates']['p1']={'id':'p1','status':'replied','outbox':[],'inbox':[{'external_id':'m1','text':'请问工作地点在哪？'}]}
 await env.run()
 assert env.synced and env.attempts==[] and any('先回复，本轮不新增开聊' in e for e in env.events)
 # 正在暂缓（等重试）的来信不挡首聊；回过了也不挡。
 env.restart();env.cases['a']['candidates']['p1']['decision_wait_until']=env.clock[0]+10**9
 await env.run();assert env.attempts
 assert not ap._reply_backlog(NS(cases=NS(load=lambda cid:{'candidates':{'p':{'status':'replied','inbox':[{'external_id':'m1','text':'x'}],'handled_reply_id':'m1'}}})),['a'])


async def test_one_list_round_per_cycle_merges_every_jobs_reveal_targets(tmp_path,monkeypatch):
 # 11-28 诊断：4 个岗位各扫一遍同一份列表。执行器每轮开始合并各岗位要滚出来的会话，开一轮共用的列表读取；本轮结束即作废。
 from cloakup import autopilot as ap, boss_chat
 a=AccountExecution(Database(tmp_path));a.set_task('task',['one','two','three'],'running')
 cases={'one':{'id':'one','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True},'candidates':{},'deferred_chat_ids':['31-0'],'deferred_chat_check_at':0},
        'two':{'id':'two','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True},'candidates':{},'deferred_chat_ids':['32-0','31-0'],'deferred_chat_check_at':0},
        'three':{'id':'three','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True},'candidates':{}}}
 seen=[]
 async def checkpoint(job):pass
 async def sync(manager,job,session,case):seen.append((case['id'],dict(boss_chat._chat_round(session))));return 1
 class EndPass(Exception):pass
 async def sleep(seconds):raise EndPass
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap.asyncio,'sleep',sleep);monkeypatch.setattr(ap,'withdrawn_case',lambda *a:False)
 manager=NS(account_execution=a,cases=NS(load=lambda cid:cases[cid]),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None)
 session=NS()
 with pytest.raises(EndPass):await ap.run_account_executor(manager,{'params':{'new_contacts':False}},session)
 assert [cid for cid,_ in seen]==['one','two','three']
 assert all(r['round']==seen[0][1]['round'] and r['targets']==['31-0','32-0'] for _,r in seen)
 assert boss_chat._chat_round(session) is None


def test_hard_risk_notice_holds_outreach_on_the_resume_day_and_the_next_day(tmp_path):
 # 11-28 外挂警告加固 B：硬风控（反自动化类警告）后管理员恢复，当天和次日都不首聊，第三天恢复；一般风控仍只停恢复当天。
 from cloakup.autopilot import risk_notice_holds_outreach
 a=AccountExecution(Database(tmp_path))
 m=_risk_member(a,_shanghai('2026-11-28 10:00'),_shanghai('2026-11-28 15:00'));m['platform_risk']={**m['platform_risk'],'text':'外挂','level':'hard'}
 assert risk_notice_holds_outreach(m,_shanghai('2026-11-28 23:20')) and risk_notice_holds_outreach(m,_shanghai('2026-11-29 22:00'))
 assert not risk_notice_holds_outreach(m,_shanghai('2026-11-30 09:00'))
 m['platform_risk']['level']='general'
 assert not risk_notice_holds_outreach(m,_shanghai('2026-11-29 09:00'))


def test_admin_waives_the_second_hard_risk_hold_day_only_on_that_day_12_03(tmp_path,monkeypatch):
 # 12-03 管理员：BOSS 11-28“外挂”硬风控、12-02 恢复，按规则 12-02、12-03 都不首聊；管理员决定 12-03 破例开首聊。
 # 只免“次日”这一天：恢复当天照样不首聊，别的日子、一般风控不受影响；破例的日子写在 HARD_RISK_SECOND_DAY_WAIVED 里，过了就无效。
 import cloakup.autopilot as ap
 a=AccountExecution(Database(tmp_path))
 m=_risk_member(a,_shanghai('2026-11-28 23:02'),_shanghai('2026-12-02 09:00'));m['platform_risk']={**m['platform_risk'],'text':'外挂','level':'hard'}
 assert ap.HARD_RISK_SECOND_DAY_WAIVED==('2026-12-03',)
 assert ap.risk_notice_holds_outreach(m,_shanghai('2026-12-02 15:00'))   # 恢复当天不免
 assert not ap.risk_notice_holds_outreach(m,_shanghai('2026-12-03 10:00')) and ap.risk_hold_waived(m,_shanghai('2026-12-03 10:00'))
 monkeypatch.setattr(ap,'HARD_RISK_SECOND_DAY_WAIVED',())
 assert ap.risk_notice_holds_outreach(m,_shanghai('2026-12-03 10:00')) and not ap.risk_hold_waived(m,_shanghai('2026-12-03 10:00'))
 # 另一次硬风控的次日不在破例名单里：照旧不首聊。
 monkeypatch.setattr(ap,'HARD_RISK_SECOND_DAY_WAIVED',('2026-12-03',))
 m2=_risk_member(a,_shanghai('2026-12-05 10:00'),_shanghai('2026-12-09 10:00'));m2['platform_risk']={**m2['platform_risk'],'text':'外挂','level':'hard'}
 assert ap.risk_notice_holds_outreach(m2,_shanghai('2026-12-10 10:00')) and not ap.risk_hold_waived(m2,_shanghai('2026-12-10 10:00'))


def test_inbox_poll_interval_has_a_floor_of_twenty_minutes():
 # 11-28 警告后降强度：沟通列表约每 20 分钟读一次（原约 2 分钟）。岗位／任务配置的 poll_seconds 低于 1200 按 1200 算，更大的照配置；现有配置不用改。
 from cloakup.account_execution import POLL_FLOOR_SECONDS,poll_seconds
 from cloakup.job_config import DEFAULT_EXECUTION
 assert POLL_FLOOR_SECONDS==1200 and DEFAULT_EXECUTION['poll_seconds']==1200 and DEFAULT_EXECUTION['daily_new_limit']==8
 assert poll_seconds({'autonomy':{'poll_seconds':120}})==1200 and poll_seconds({})==1200 and poll_seconds({'autonomy':{'poll_seconds':'x'}})==1200
 assert poll_seconds({'autonomy':{'poll_seconds':3600}})==3600


@pytest.mark.real_limits
def test_first_contact_batch_reviews_at_most_three_profiles():
 # 11-28 警告后降强度：每批最多打开 3 份推荐资料（原 3–8 份；警告前 45 秒开关了 11 份资料）。
 from cloakup import autopilot as ap
 assert ap.FIRST_CONTACT_REVIEWS_PER_BATCH==(1,3)


async def test_executor_reads_the_inbox_list_about_every_twenty_minutes(tmp_path,monkeypatch,no_jitter):
 # 11-28 警告后降强度：配置仍是 120 秒的岗位，执行器两次读列表之间至少隔 1200 秒；中间各轮不读列表。
 from cloakup import autopilot as ap
 a=AccountExecution(Database(tmp_path));a.set_task('task',['case'],'running')
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':False},'candidates':{}}
 clock=[1_800_000_000.0];synced=[]
 class EndPass(Exception):pass
 async def checkpoint(job):
  if clock[0]>1_800_000_000.0+1500:raise EndPass
 async def sync(*args):synced.append(clock[0]);return 1
 async def sleep(seconds):clock[0]+=seconds
 async def nothing(*args,**kwargs):return []
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap.asyncio,'sleep',sleep);monkeypatch.setattr(ap.time,'time',lambda:clock[0])
 monkeypatch.setattr(ap,'check_page_health',nothing);monkeypatch.setattr(ap,'heal_paused_tasks_safely',nothing)
 monkeypatch.setattr(a,'availability',lambda cid,now=None,budget=True:{'allowed':True,'state':'open','next_at':None})
 manager=NS(account_execution=a,cases=NS(load=lambda cid:case,list=lambda:[case],save=lambda c:None),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:None)
 job={'params':{'new_contacts':False}}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,NS())
 assert len(synced)==2 and synced[1]-synced[0]>=1200


@pytest.mark.real_limits
def test_executor_duty_cycle_rests_after_about_fifty_minutes_and_survives_restart(tmp_path,monkeypatch):
 # 11-28 警告后降强度：执行器连续运行约 50 分钟后休息 jitter(900)（限制在 10–20 分钟），休息期间 availability 不放行（不读、不点、不跳转）。
 # 计时按账号存库：重启、换运行记录后到点的休息不会被跳过；中间已经停了 10 分钟以上（时段外、预算等待、暂停）就重新计时。
 import cloakup.account_execution as ae
 logs=[];monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
 assert (ae.DUTY_WORK_SECONDS,ae.DUTY_REST_SECONDS,ae.DUTY_REST_BOUNDS)==(3000,900,(600,1200))
 a=AccountExecution(Database(tmp_path));a.set_task('task',['c1'],'running');t=_at('2026-11-27 10:00')
 for i in range(0,3000,30):assert a.duty_tick(now=t+i) is None
 assert a.duty_rest(now=t+2990) is None and a.availability('c1',now=t+2990)['allowed']
 monkeypatch.setattr('cloakup.pacing.jitter',lambda seconds,sigma=0.3:seconds*1.8)  # 抽到 27 分钟：封顶 20 分钟
 until=a.duty_tick(now=t+3000)
 assert until==t+3000+1200
 hits=[f for c,f in logs if c=='state' and f.get('type')=='executor_rest']
 assert len(hits)==1 and hits[0]['actor']=='system' and hits[0]['reason']=='duty_cycle' and hits[0]['until']==until and hits[0]['worked_seconds']==3000
 restarted=AccountExecution(Database(tmp_path))  # 重启：休息照旧
 assert restarted.duty_rest(now=t+3100)==until and restarted.duty_tick(now=t+3100)==until and len(hits)==1
 assert restarted.availability('c1',now=t+3100)=={'allowed':False,'state':'resting','reason':'执行器休息中，保留登录资料，不操作网站','next_at':until}
 # 休息结束：重新计时，再满 50 分钟才休息；抽到 9 分钟按下限 10 分钟。
 assert restarted.duty_rest(now=until) is None and restarted.duty_tick(now=until) is None
 monkeypatch.setattr('cloakup.pacing.jitter',lambda seconds,sigma=0.3:seconds*0.6)
 for i in range(30,3000,30):assert restarted.duty_tick(now=until+i) is None
 assert restarted.duty_tick(now=until+3000)==until+3000+600
 # 中间停了 10 分钟以上：算已经歇过，从头计时。
 b=AccountExecution(Database(tmp_path/'b'))
 for i in range(0,2400,30):b.duty_tick(now=t+i)
 assert b.duty_tick(now=t+2400+700) is None and b.duty_tick(now=t+3300) is None and b.duty_tick(now=t+2400+700+2990) is None


@pytest.mark.real_limits
async def test_executor_does_nothing_on_the_page_while_resting(tmp_path,monkeypatch):
 # 11-28 警告后降强度：休息期间执行器不收件、不首聊、不做代办、不做页面检查和自愈；事件只发一次，写明休息到几点、不需要处理。
 from cloakup import autopilot as ap,daily_report as dr
 import cloakup.account_execution as ae
 a=AccountExecution(Database(tmp_path));a.set_task('task',['case'],'running')
 clock=[_at('2026-11-27 10:00')];touched=[];events=[];logs=[]
 monkeypatch.setattr(ap.time,'time',lambda:clock[0]);monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
 monkeypatch.setattr('cloakup.pacing.jitter',lambda seconds,sigma=0.3:seconds)
 a.db.put(ae.DUTY,ae.BOSS_ENV,{'id':ae.BOSS_ENV,'work_started_at':clock[0]-2990,'last_active_at':clock[0]-20,'rest_until':0})
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':True},'candidates':{}}
 class EndPass(Exception):pass
 async def checkpoint(job):
  if clock[0]>_at('2026-11-27 10:00')+1000:raise EndPass
 def touch(name):
  async def run(*args,**kwargs):touched.append((name,clock[0]));return 1
  return run
 async def sleep(seconds):clock[0]+=seconds
 for name in ('sync_and_follow','first_contact','check_page_health','heal_paused_tasks_safely'):monkeypatch.setattr(ap,name,touch(name))
 monkeypatch.setattr('cloakup.browser_errands.at_safe_point',touch('errand'));monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 monkeypatch.setattr(a,'availability',lambda cid,now=None,budget=True:{'allowed':True,'state':'open','next_at':None})
 manager=NS(account_execution=a,cases=NS(load=lambda cid:case,list=lambda:[case],save=lambda c:None),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:events.append(args[-1]))
 job={'params':{'new_contacts':False}}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,NS())
 rest=[f for c,f in logs if f.get('type')=='executor_rest']
 assert len(rest)==1 and rest[0]['rest_seconds']==900
 started=rest[0]['until']-900
 assert touched and not [name for name,at in touched if started<=at<rest[0]['until']]
 assert any(at>=rest[0]['until'] for name,at in touched)  # 休息结束后照常继续
 hits=[e for e in events if '执行器已连续运行约 50 分钟' in e]
 assert len(hits)==1 and '休息' in hits[0] and '不需要处理' in hits[0] and dr._classify({'kind':'step','message':hits[0]})==('executor_rest','waiting')
 assert dr.CATEGORIES['executor_rest'][1]=='auto'


# ---- 11-29 猎聘第一批 Task 2：页面操作预算、休息计时与任务成员按平台环境计；BOSS 的文档键（'boss:default'）与行为不变。 ----
def test_budgets_are_counted_per_environment(tmp_path):
 a=AccountExecution(Database(tmp_path));t=_at('2026-11-27 09:05')
 a.spend_action('click',env='liepin:default',now=t)
 assert a.action_budget(env='liepin:default',now=t)['hour_used']==1
 assert a.action_budget(now=t)['hour_used']==0  # BOSS 不受影响
 for i in range(39):a.spend_action('click',env='liepin:default',now=t+i+1)
 assert a.budget_shortfall(1,now=t+60,env='liepin:default')[0]=='hour' and not a.budget_headroom(1,now=t+60,env='liepin:default')
 assert a.budget_shortfall(1,now=t+60) is None and a.budget_headroom(1,now=t+60)
 for i in range(6):a.spend_action('navigate',env='boss:default',now=t+100+i)
 assert not a.navigation_room(1,now=t+200) and a.navigation_room(1,now=t+200,env='liepin:default')


def test_legacy_budget_doc_still_read_as_boss(tmp_path):
 # 改造前写入的 ACTION_BUDGET/'boss:default' 文档：BOSS 余量与改造前一致。
 from cloakup.account_execution import ACTION_BUDGET
 d=Database(tmp_path);t=_at('2026-11-27 09:30')
 d.put(ACTION_BUDGET,'boss:default',{'id':'boss:default','day':'2026-11-27','day_used':30,'hour':'2026-11-27 09','hour_used':7,'navigate_used':2,'last_kind':'click','updated_at':t-60})
 a=AccountExecution(d);state=a.action_budget(now=t)
 assert (state['hour_used'],state['day_used'],state['navigate_used'])==(7,30,2)
 assert a.action_budget(env='liepin:default',now=t)['hour_used']==0
 assert a.spend_action('click',now=t)['hour_used']==8 and d.get(ACTION_BUDGET,'boss:default')['hour_used']==8


@pytest.mark.real_limits
def test_duty_cycle_is_kept_per_environment(tmp_path,monkeypatch):
 import cloakup.account_execution as ae
 monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:None)
 monkeypatch.setattr('cloakup.pacing.jitter',lambda seconds,sigma=0.3:seconds)
 a=AccountExecution(Database(tmp_path));t=_at('2026-11-27 10:00')
 for i in range(0,3000,30):a.duty_tick(now=t+i,env='liepin:default')
 until=a.duty_tick(now=t+3000,env='liepin:default')
 assert until==t+3900 and a.duty_rest(now=t+3100,env='liepin:default')==until
 assert a.duty_rest(now=t+3100) is None
 with pytest.raises(FileNotFoundError):a.db.get(ae.DUTY,ae.BOSS_ENV)
 b=AccountExecution(Database(tmp_path/'b'));b.duty_tick(now=t,env='liepin:default');b.duty_touch(now=t+600,env='liepin:default')
 assert b.db.get(ae.DUTY,'liepin:default')['last_active_at']==t+600
 with pytest.raises(FileNotFoundError):b.db.get(ae.DUTY,ae.BOSS_ENV)


def test_members_filter_by_environment(tmp_path):
 a=AccountExecution(Database(tmp_path))
 a.set_task('t1',['c1'],'running');a.set_task('t2',['c2'],'running',env='liepin:default')
 assert [m['id'] for m in a.members('liepin:default')]==['t2']
 assert {m['id'] for m in a.members()}=={'t1','t2'}
 assert [m['id'] for m in a.members('boss:default')]==['t1']
 # 不带 env 改状态（工作台暂停）不会把猎聘任务改成 BOSS。
 a.set_task('t2',['c2'],'paused')
 assert [m['id'] for m in a.members('liepin:default')]==['t2']
 # 改造前写入、没有 environment_id 的成员记录按 BOSS 算。
 a.db.put('account_task','old',{'id':'old','case_ids':['c3'],'status':'paused','history':[]})
 assert {m['id'] for m in a.members('boss:default')}=={'t1','old'}


def test_view_is_per_environment_and_boss_view_is_unchanged(tmp_path):
 a=AccountExecution(Database(tmp_path))
 a.set_task('t1',['c1'],'running');a.set_task('t2',['c2'],'running',env='liepin:default')
 boss=a.view(None,False)
 assert boss['id']=='boss:default' and boss['label']=='BOSS · 当前招聘账号' and [m['id'] for m in boss['members']]==['t1']
 other=a.view(None,False,env='liepin:default')
 assert other['id']=='liepin:default' and [m['id'] for m in other['members']]==['t2']


@pytest.mark.real_limits
def test_a_long_round_does_not_reset_the_duty_timer(tmp_path,monkeypatch):
 # 11-28 警告后降强度 Fix round 1：duty_tick 只在每轮开始记活动，又把“距上次活动 ≥10 分钟”当成歇过：40 分钟的短轮之后来一轮 11 分钟的长轮，
 # 计时被清零、不休息。每轮结束（duty_touch）也记一次活动：这个序列在长轮之后的下一轮就该休息。
 monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:None);monkeypatch.setattr('cloakup.pacing.jitter',lambda seconds,sigma=0.3:seconds)
 a=AccountExecution(Database(tmp_path));t=_at('2026-11-27 10:00')
 for i in range(0,2400,30):
  assert a.duty_tick(now=t+i) is None
  a.duty_touch(now=t+i+5)
 assert a.duty_tick(now=t+2400) is None  # 长轮开始
 a.duty_touch(now=t+2400+660)             # 11 分钟后才结束
 assert a.duty_tick(now=t+2400+690)==t+2400+690+900
 # 两轮之间真的停了 10 分钟以上（从上一轮结束算）才算歇过。
 b=AccountExecution(Database(tmp_path/'b'))
 b.duty_tick(now=t);b.duty_touch(now=t+2500)
 assert b.duty_tick(now=t+2500+601) is None and b.duty_tick(now=t+2500+601+2999) is None


def test_only_the_account_level_rest_timer_remains(tmp_path):
 # Fix round 1：原来按任务的休息计时（begin_work／finish_cycle，成员记录 rest_until）与账号级的定时休息并存，界面上有两套；只保留账号级的。
 a=AccountExecution(Database(tmp_path));a.set_task('task',['c1'],'running')
 assert not hasattr(a,'begin_work') and not hasattr(a,'finish_cycle')
 member=a.members()[0];member['rest_until']=_at('2026-11-27 10:00')+600;a.db.put('account_task','task',member)
 assert a.availability('c1',now=_at('2026-11-27 10:00'))['allowed']


async def test_executor_sets_one_review_budget_per_outreach_batch(tmp_path,monkeypatch):
 # Fix round 1：一批首聊（最多提交 1–3 次）共用一个审阅额度，批次结束后清掉；额度不超过每批上限 3。
 from cloakup import autopilot as ap
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a')],5)],[2])
 monkeypatch.setattr(ap,'random',NS(randint=lambda lo,hi:hi))
 seen=[];real=ap.first_contact
 async def contact(manager,job,session,case):
  seen.append(job.get('outreach_review_budget'));job['outreach_review_budget']-=2  # 这次调用打开了 2 份
  return await real(manager,job,session,case)
 monkeypatch.setattr(ap,'first_contact',contact)
 await env.run()
 assert seen[:2]==[3,1] and 'outreach_review_budget' not in env.job


def test_budget_refusal_is_a_typed_item_level_error():
 # Fix round 1：预算（含整页跳转子预算）拒绝有明确类型（item/action_budget），不走关键词兜底、不记 untyped_error_fallback，也不是页面级问题。
 from cloakup.account_execution import ActionBudgetExhausted
 from cloakup.sourcing import classify,page_level
 exc=ActionBudgetExhausted('navigate',123.0)
 assert classify(exc)==('item','action_budget') and not page_level(exc,('登录','校验','过于频繁','账号存在异常'),'test')


async def test_navigation_refusal_during_sync_is_a_wait_not_a_failed_recovery(tmp_path,monkeypatch):
 # Fix round 1：收件或会话恢复中途被整页跳转子预算拒绝，原来落进通用的 SourcingError 分支：恢复中的岗位被记成又一次失败的恢复（会走到暂停），
 # 普通岗位被记成“待下轮核验”。现在只是等：不计恢复次数、不放下、不暂停、不记 untyped_error_fallback，等到下一个整点再读。
 from cloakup import autopilot as ap,boss_chat
 from cloakup.account_execution import ActionBudgetExhausted
 logs=[];monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append((category,fields)))
 a=AccountExecution(Database(tmp_path));a.set_task('task',['case'],'running')
 clock=[_at('2026-11-27 10:05')];events=[];synced=[]
 monkeypatch.setattr(ap.time,'time',lambda:clock[0])
 case={'id':'case','job':{'label':'岗位'},'anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':False},'candidates':{}}
 class EndPass(Exception):pass
 async def checkpoint(job):
  if clock[0]>_at('2026-11-27 10:05')+400:raise EndPass
 async def sync(*args):synced.append(clock[0]);raise ActionBudgetExhausted('navigate',_at('2026-11-27 11:00'))
 async def sleep(seconds):clock[0]+=seconds
 async def nothing(*args,**kwargs):return []
 async def repair(session):return {'status':'recovered'}
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 monkeypatch.setattr(ap,'check_page_health',nothing);monkeypatch.setattr(ap,'heal_paused_tasks_safely',nothing);monkeypatch.setattr(boss_chat,'recover_chat_selection',repair)
 monkeypatch.setattr(a,'availability',lambda cid,now=None,budget=True:{'allowed':True,'state':'open','next_at':None})
 manager=NS(account_execution=a,cases=NS(load=lambda cid:case,list=lambda:[case],save=lambda c:None),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:events.append(args[-1]))
 prior={'incident_id':'i','task_id':'task','status':'retrying','attempts':2,'next_check_at':0,'updated_at':1,'failures':['123-0'],'reason':'等待恢复'}
 job={'id':'run','params':{'new_contacts':False},'selection_recovery':{'case':dict(prior)}}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,NS())
 assert len(synced)==1  # 只试了一次，之后等到整点
 assert job['selection_recovery']['case']['attempts']==2 and job['selection_recovery']['case']['status']=='retrying'
 assert a.members()[0]['status']=='running'
 assert not [f for c,f in logs if f.get('type')=='untyped_error_fallback']
 assert [f for c,f in logs if f.get('type')=='action_budget_wait' and f.get('scope')=='navigate' and f.get('case_id')=='case']
 hits=[e for e in events if '整页跳转' in e];assert len(hits)==1 and '下一个整点' in hits[0] and '不需要处理' in hits[0]


async def test_navigation_refusal_during_outreach_waits_for_the_next_hour(tmp_path,monkeypatch):
 # Fix round 1：首聊中途被整页跳转子预算拒绝，原来算一次“开聊入口失败”（累计 3 次出待办）并写“约 15 分钟后重试”。
 # 现在不计入口失败，说明等到下一个整点，本小时不再开批。
 from cloakup import autopilot as ap,daily_report as dr
 from cloakup.account_execution import ActionBudgetExhausted
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a')],5)],[3],start=_aligned('2026-11-27 10:05'),step=10)
 calls=[]
 async def contact(manager,job,session,case):calls.append(env.clock[0]);raise ActionBudgetExhausted('navigate',_aligned('2026-11-27 11:00'))
 monkeypatch.setattr(ap,'first_contact',contact)
 await env.run()
 assert len(calls)==1 and not env.job.get('outreach_deferrals')
 assert not [e for e in env.events if '约 15 分钟后重试' in e]
 hits=[e for e in env.events if '整页跳转' in e and '首聊' in e];assert len(hits)==1 and '下一个整点' in hits[0]
 assert dr._classify({'kind':'step','message':hits[0]})==('action_budget','waiting')


async def test_pending_resume_offer_gets_two_quick_rereads_then_the_poll_floor(tmp_path,monkeypatch,no_jitter):
 # 11-28 警告后降强度 Fix round 1（管理员裁定）：候选人申请发简历、会话还没核验到时，约 20 秒快速重读每个申请最多 2 次，之后回到约 20 分钟的收件间隔；
 # 新的申请（另一条会话）重新有 2 次。
 from cloakup import autopilot as ap
 a=AccountExecution(Database(tmp_path));a.set_task('task',['case'],'running')
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':False},'candidates':{}}
 start=1_800_000_000.0;clock=[start];synced=[];offers=['chat-1']
 class EndPass(Exception):pass
 async def checkpoint(job):
  if clock[0]>start+6000:raise EndPass
 async def sync(manager,job,session,case):
  synced.append(clock[0]);job['inbound_resume_cases']=['case'];job['inbound_resume_offer_ids']={'case':list(offers)}
  if len(synced)==4:offers[:]=['chat-2']
  return 1
 async def sleep(seconds):clock[0]+=seconds
 async def nothing(*args,**kwargs):return []
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap.asyncio,'sleep',sleep);monkeypatch.setattr(ap.time,'time',lambda:clock[0])
 monkeypatch.setattr(ap,'check_page_health',nothing);monkeypatch.setattr(ap,'heal_paused_tasks_safely',nothing)
 monkeypatch.setattr(a,'availability',lambda cid,now=None,budget=True:{'allowed':True,'state':'open','next_at':None})
 manager=NS(account_execution=a,cases=NS(load=lambda cid:case,list=lambda:[case],save=lambda c:None),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:None)
 job={'params':{'new_contacts':False}}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,NS())
 gaps=[b-a_ for a_,b in zip(synced,synced[1:])]
 assert ap.RESUME_OFFER_QUICK_REREADS==2
 assert all(g<120 for g in gaps[:2]) and gaps[2]>=1200 and gaps[3]>=1200  # chat-1：两次快读后回到轮询下限
 assert len(gaps)>=7 and all(g<120 for g in gaps[4:6]) and gaps[6]>=1200  # chat-2 是新的申请：又有两次


@pytest.mark.real_limits
async def test_legacy_single_job_loop_waits_outside_the_ceiling_and_during_a_rest(tmp_path,monkeypatch):
 # 11-28 警告后降强度 Fix round 1（真实上限）：旧的单岗位循环（只读同步、探索仍会走到）对没有时段设置的岗位不看执行时段，也不看执行器休息。
 from cloakup import autopilot as ap,task_policy as tp
 import cloakup.account_execution as ae
 a=AccountExecution(Database(tmp_path))
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True},'candidates':{}};synced=[]
 class Waited(Exception):pass
 async def sleep(seconds):raise Waited()
 async def sync(*args):synced.append(1);return 1
 async def checkpoint(job):pass
 monkeypatch.setattr(ap.asyncio,'sleep',sleep);monkeypatch.setattr(ap,'sync_and_follow',sync)
 manager=NS(account_execution=a,cases=NS(load=lambda cid:case),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:None)
 def job():return {'params':{'case_id':'case','read_only':True,'continuous':False,'new_contacts':False}}
 monkeypatch.setattr(tp,'BOSS_WINDOW_CEILING',{**tp.BOSS_WINDOW_CEILING_DEFAULT,'weekdays':[]})
 j=job()
 with pytest.raises(Waited):await ap.run_autopilot(manager,j,NS())
 assert not synced and j['autopilot_stage']=='outside_window'
 monkeypatch.setattr(tp,'BOSS_WINDOW_CEILING',{'enabled':False})
 a.db.put(ae.DUTY,ae.BOSS_ENV,{'id':ae.BOSS_ENV,'rest_until':time.time()+600})
 with pytest.raises(Waited):await ap.run_autopilot(manager,job(),NS())
 assert not synced
 a.db.put(ae.DUTY,ae.BOSS_ENV,{'id':ae.BOSS_ENV,'rest_until':0})
 assert (await ap.run_autopilot(manager,job(),NS()))['status']=='succeeded' and synced==[1]


def test_case_ids_by_env(tmp_path):
 # 第 2 批 Task 1：执行器只看自己平台环境的成员岗位；不传 env 仍是全部环境（与改造前一致）。
 a=AccountExecution(Database(tmp_path))
 a.set_task('boss-task',['b1'],'running');a.set_task('liepin-task',['l1'],'running',env='liepin:default')
 assert a.case_ids('boss:default')==['b1'] and a.case_ids('liepin:default')==['l1'] and sorted(a.case_ids())==['b1','l1']


def test_boss_executor_does_not_see_liepin_member(tmp_path):
 a=AccountExecution(Database(tmp_path))
 a.set_task('liepin-task',['l1'],'running',env='liepin:default')
 assert a.availability('l1',env='boss:default')['state']=='paused'
 assert a.availability('l1',env='liepin:default')['allowed'] and a.can_send('l1',env='liepin:default') and not a.can_send('l1')


# ---- 11-29 猎聘第 2 批 Task 4：执行器按平台运行，只读平台（writes_enabled=False、self_heal=False）没有任何写平台的路径。 ----
def _liepin_executor(tmp_path,monkeypatch,adapter,*,sync=None,new_contacts=True,boss_member=True):
 """一个猎聘成员（可选再加一个 BOSS 成员）和猎聘执行器；收件、首聊、代办、页面检查和自愈都换成记录调用的替身，跑一轮后结束。"""
 import dataclasses
 from cloakup import autopilot as ap, browser_errands, sourcing_platform as sp
 a=AccountExecution(Database(tmp_path))
 if boss_member:a.set_task('boss-task',['b1'],'running')
 a.set_task('lp-task',['l1'],'running',env='liepin:default')
 cases={cid:{'id':cid,'anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':True},'candidates':{}} for cid in ('b1','l1')}
 calls=NS(sync=[],contact=[],errands=[],health=[],heal=[],recheck=[],events=[])
 async def checkpoint(job):pass
 async def default_sync(manager,job,session,case):
  calls.sync.append((case['id'],job['params'].get('read_only'),job['params'].get('inbound_resume_accept')))
  job.setdefault('inbound_resume_cases',[])
  return 1
 async def contact(*args):calls.contact.append(args[-1]['id']);return 'contacted'
 async def errands(manager,job,session):calls.errands.append(1)
 async def health(session):calls.health.append(1)
 async def heal(manager,job,session):calls.heal.append(1)
 async def recheck(manager,job,session):calls.recheck.append(1)
 class EndPass(Exception):pass
 async def sleep(seconds):raise EndPass
 monkeypatch.setattr(ap,'sync_and_follow',sync or default_sync);monkeypatch.setattr(ap,'first_contact',contact);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 monkeypatch.setattr(browser_errands,'at_safe_point',errands);monkeypatch.setattr(ap,'check_page_health',health)
 monkeypatch.setattr(ap,'heal_paused_tasks',heal);monkeypatch.setattr(ap,'recheck_page_problem_pauses',recheck)
 monkeypatch.setattr(ap,'withdrawn_case',lambda *a:False)
 import cloakup.greeting_policy as gp
 monkeypatch.setattr(gp,'key',lambda *a:'k')
 chat=NS(begin_list_round=lambda *a:None,end_list_round=lambda *a:None)
 monkeypatch.setitem(sp._ADAPTERS,'liepin',dataclasses.replace(adapter,chat=chat))
 manager=NS(account_execution=a,db=NS(get=lambda *a:{}),cases=NS(load=lambda cid:cases[cid],list=lambda:list(cases.values())),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),
            checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:calls.events.append(args[-1]),jobs={})
 job={'id':'lp-run','params':{'new_contacts':new_contacts}}
 async def run():
  with pytest.raises(EndPass):await ap.run_account_executor(manager,job,NS(platform='liepin'))
 return NS(account=a,cases=cases,calls=calls,manager=manager,job=job,run=run,EndPass=EndPass)


async def test_readonly_platform_never_replies(tmp_path,monkeypatch,liepin_readonly):
 # 只读平台：每个岗位都在恢复轮次里收件，强制只读、不同意接收简历（即使岗位开着自动化、来信待处理）；只读写回原值。
 w=_liepin_executor(tmp_path,monkeypatch,liepin_readonly)
 await w.run()
 assert w.calls.sync==[('l1',True,False)]
 assert 'inbound_resume_accept' not in w.job['params'] and w.job['params']['read_only'] is False


async def test_readonly_platform_no_outreach(tmp_path,monkeypatch,liepin_readonly):
 # 只读平台：不首聊、不排开聊批次、不做浏览器代办，不做页面健康检查和自愈；页面问题暂停的只读检查照常。
 w=_liepin_executor(tmp_path,monkeypatch,liepin_readonly,new_contacts=True)
 await w.run()
 assert w.calls.contact==[] and w.calls.errands==[] and w.calls.health==[] and w.calls.heal==[]
 assert w.calls.recheck==[1] and not any('开聊' in e for e in w.calls.events)


async def test_readonly_platform_standby_does_no_errands_or_healing(tmp_path,monkeypatch,liepin_readonly):
 # 猎聘任务全部暂停（执行器待机）：同样不做代办、不自愈，只读检查页面问题暂停。
 w=_liepin_executor(tmp_path,monkeypatch,liepin_readonly)
 w.account.set_task('lp-task',['l1'],'paused',actor='admin',reason='manual')
 await w.run()
 assert w.job['autopilot_stage']=='standby' and w.calls.sync==[] and w.calls.errands==[] and w.calls.heal==[] and w.calls.recheck==[1]


async def test_write_disabled_error_from_sync_stops_the_run_as_page_level(tmp_path,monkeypatch,liepin_adapter):
 # 替身的写入动作（send_once）抛 PlatformWriteDisabled：不是单条问题，执行器不把岗位放下了事，向上抛出由工作台按页面级暂停。
 from cloakup.sourcing_platform import PlatformWriteDisabled
 from cloakup.sourcing import classify
 def send_once(*a):raise PlatformWriteDisabled()
 async def sync(manager,job,session,case):send_once()
 w=_liepin_executor(tmp_path,monkeypatch,liepin_adapter,sync=sync)
 with pytest.raises(PlatformWriteDisabled) as caught:
  from cloakup import autopilot as ap
  await ap.run_account_executor(w.manager,w.job,NS(platform='liepin'))
 assert classify(caught.value)==('page','platform_write_disabled') and str(caught.value)=='该平台当前只读接入，系统没有执行任何写入动作'  # 12-01 3a 任务 7 修正轮 1：“本批”改“当前”


async def test_boss_executor_unchanged_when_liepin_registered(tmp_path,monkeypatch,liepin_adapter):
 # 猎聘已登记、还有一个运行中的猎聘任务：BOSS 执行器照旧按权重首聊（同 test_outreach_picks_job_by_weight_share），不读猎聘岗位、不算它的额度。
 env=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a',3),_job('b',1)],8)],[20])
 env.account.set_task('lp-task',['l1'],'running',env='liepin:default')
 await env.run()
 assert env.contacts.count('a')==6 and env.contacts.count('b')==2 and len(env.contacts)==8
 assert 'l1' not in env.synced and 'l1' not in env.attempts


async def test_boss_executor_unchanged_inbox_pass_when_liepin_registered(tmp_path,monkeypatch,liepin_adapter):
 # 同 test_account_pass_prioritizes_all_inboxes_and_paused_job_is_read_only：BOSS 收件照旧，可写、不强制只读；做代办和页面检查。
 from cloakup import autopilot as ap
 a=AccountExecution(Database(tmp_path));a.set_task('task-one',['one'],'paused');a.set_task('task-two',['two'],'running');a.set_task('lp-task',['l1'],'running',env='liepin:default')
 cases={cid:{'id':cid,'anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True},'candidates':{}} for cid in ['one','two']}
 calls=[];seen=[]
 async def checkpoint(job):pass
 async def sync(manager,job,session,case):calls.append((case['id'],job['params']['read_only'],job['params'].get('inbound_resume_accept')));return 1
 async def health(session):seen.append('health')
 class EndPass(Exception):pass
 async def sleep(seconds):raise EndPass
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap.asyncio,'sleep',sleep);monkeypatch.setattr(ap,'check_page_health',health)
 manager=NS(account_execution=a,cases=NS(load=lambda cid:cases[cid]),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None)
 job={'params':{'new_contacts':False}}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,object())
 assert calls==[('two',False,None)] and seen==['health']


async def test_standby_releases_only_for_queued_runs_of_its_own_platform(tmp_path,monkeypatch,liepin_adapter):
 # 待机的执行器只给本平台或通用网页（平台 None）的排队运行让席位：排队的猎聘运行不让 BOSS 执行器退出，反过来也一样。
 from cloakup import autopilot as ap
 for runner,other,own in ((object(),'liepin_autopilot','boss_autopilot'),(NS(platform='liepin'),'boss_autopilot','liepin_autopilot')):
  a=AccountExecution(Database(tmp_path/own))
  a.set_task('paused',['c'],'paused',env='liepin:default' if own=='liepin_autopilot' else None)
  class EndIdle(Exception):pass
  async def sleep(n):raise EndIdle
  async def checkpoint(job):pass
  async def noop(*a):pass
  monkeypatch.setattr(ap.asyncio,'sleep',sleep);monkeypatch.setattr(ap,'heal_paused_tasks_safely',noop)
  from cloakup import browser_errands
  monkeypatch.setattr(browser_errands,'at_safe_point',noop)
  me={'id':'me','params':{},'mode':own}
  jobs={'me':me,'q':{'id':'q','status':'queued','mode':other,'params':{}}}
  manager=NS(account_execution=a,checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:None,jobs=jobs)
  with pytest.raises(EndIdle):await ap.run_account_executor(manager,me,runner)
  assert not me.get('release_requested') and me['autopilot_stage']=='standby'
  # 同平台的排队运行、通用网页排队运行仍让出席位。
  for mode in (own,'web'):
   me={'id':'me','params':{},'mode':own};jobs.update(me=me,q={'id':'q','status':'queued','mode':mode,'params':{}})
   result=await ap.run_account_executor(manager,me,runner)
   assert me['release_requested'] and result['status']=='succeeded'


def test_week_old_conversations_are_not_scrolled_for(monkeypatch):
 # 11-30 管理员：近一周没有沟通的候选人不再去扫描（BOSS、猎聘同一规则，尽量减少机器化动作）。执行器为找会话在列表里一屏屏往下滚
 # （11-2x 共 102 次、336 屏）。超过 7 天没收发消息的：简历申请不接、原会话核验放下、放下的会话不再滚出来复核；一周内的照旧。
 import time as _t
 from cloakup import autopilot as ap
 now=_t.time();old=now-8*86400;new=now-2*86400
 def person(pid,chat,at,**kw):return {'id':pid,'conversation':{'chat_id':chat},'inbox':[{'external_id':'m'+pid,'text':'可以发简历给您吗','observed_at':at}],'outbox':[],'history':[],'platform_actions':[],'resumes':[],**kw}
 monkeypatch.setattr(ap,'withdrawn_case',lambda *a:False)
 monkeypatch.setattr(ap,'claimed_elsewhere',lambda *a:None)
 monkeypatch.setattr(ap.adapter_for('boss').resume,'is_resume_permission_text',lambda t:'简历' in t)
 case={'id':'case','candidates':{'p_old':person('p_old','1-0',old),'p_new':person('p_new','2-0',new),'q_old':person('q_old','3-0',old),'q_new':person('q_new','4-0',new)},
       'deferred_chat_ids':['3-0','4-0','9-0'],'deferred_chat_check_at':0}
 job={'selection_recovery':{'case':{'status':'retry','failures':['1-0','2-0'],'chat_attempts':{'1-0':1,'2-0':1}}}}
 assert ap._resume_offer_pending(case['candidates']['p_new']) and not ap._resume_offer_pending(case['candidates']['p_old'])
 offers,pending,reveal=ap.reveal_targets(NS(),job,case)
 assert offers==['2-0','4-0'] and pending=={'2-0'} and reveal==['2-0','4-0','9-0']
 assert job['selection_recovery']['case']['failures']==['2-0'] and '1-0' not in job['selection_recovery']['case']['chat_attempts']


def test_week_old_conversation_is_opened_only_for_a_new_message_or_a_resume_to_archive():
 # 11-30：列表上看得到的一周没沟通的会话，只在候选人来了新消息（新未读）或有附件待归档时打开；追聊、核验、来信待处理、摘要变化都不再打开。
 from cloakup.autopilot import stale_open_reasons
 reasons=['原会话核验','新未读','建立同步基线','列表摘要变化','追聊到期','附件待归档','同意接收简历','资料或回执待核验','来信待处理']
 import time as _t
 old={'inbox':[{'observed_at':_t.time()-8*86400}],'outbox':[]};fresh={'inbox':[{'observed_at':_t.time()-86400}],'outbox':[]}
 assert stale_open_reasons(old,reasons)==['新未读','附件待归档']
 assert stale_open_reasons(fresh,reasons)==reasons and stale_open_reasons(None,reasons)==reasons


@pytest.mark.real_limits
def test_liepin_page_budget_follows_level(tmp_path, monkeypatch):
    monkeypatch.setattr('cloakup.account_execution.LIEPIN_TEMP_LIMITS', None)  # 12-02 当晚临时放宽不影响级别表本身的断言
    # 12-02 第 3b 批（设计 6.2）：猎聘页面操作与整页跳转上限跟首聊级别走；没有记录时是第 1 级，与原来的固定上限相同。
    from cloakup import account_execution as ae
    db = Database(tmp_path / 'db.sqlite')
    assert ae.action_limits('liepin:default', db=db) == (40, 250) and ae.navigation_limit('liepin:default', db=db) == 6
    db.put('outreach_level', 'liepin', {'id': 'liepin', 'level': 4})
    assert ae.action_limits('liepin:default', db=db) == (110, 600) and ae.navigation_limit('liepin:default', db=db) == 10
    assert ae.action_limits('liepin:default') == (40, 250) and ae.navigation_limit('liepin:default') == 6  # 没给 db：照配置
    budget = AccountExecution(db).action_budget(env='liepin:default')
    assert (budget['hour_limit'], budget['day_limit'], budget['navigate_limit']) == (110, 600, 10)


@pytest.mark.real_limits
@pytest.mark.real_limits   # 12-03 BOSS 第 1 级页面操作的真实值 60／350
def test_boss_page_budget_ignores_liepin_levels(tmp_path, monkeypatch):
    monkeypatch.setattr('cloakup.account_execution.BOSS_TEMP_LIMITS', None)   # 12-03 当天临时放宽另有用例
    # 12-02 第 3b 批：猎聘升到最高级也不影响 BOSS。12-03 起 BOSS 有自己的级别，第 1 级页面操作 60／350（管理员为回复积压提高）、整页跳转 6。
    from cloakup import account_execution as ae
    db = Database(tmp_path / 'db.sqlite'); db.put('outreach_level', 'liepin', {'id': 'liepin', 'level': 5})
    assert ae.action_limits('boss:default', db=db) == (60, 350) and ae.action_limits(db=db) == (60, 350) and ae.navigation_limit('boss:default', db=db) == 6
    budget = AccountExecution(db).action_budget()
    assert (budget['hour_limit'], budget['day_limit'], budget['navigate_limit']) == (60, 350, 6)


@pytest.mark.real_limits
def test_config_can_only_tighten_liepin_level_budget(tmp_path, monkeypatch):
    monkeypatch.setattr('cloakup.account_execution.LIEPIN_TEMP_LIMITS', None)  # 12-02 当晚临时放宽不影响级别表本身的断言
    # 12-02 第 3b 批：配置（环境变量）显式调得比内置值低时取配置，级别再高也不放宽；没调低的那几项照级别表。
    from cloakup import account_execution as ae
    db = Database(tmp_path / 'db.sqlite'); db.put('outreach_level', 'liepin', {'id': 'liepin', 'level': 4})
    monkeypatch.setenv('CLOAKUP_MAX_ACTIONS_PER_HOUR', '30')
    assert ae.action_limits('liepin:default', db=db) == (30, 600) and ae.navigation_limit('liepin:default', db=db) == 10
    monkeypatch.setenv('CLOAKUP_MAX_ACTIONS_PER_DAY', '200'); monkeypatch.setenv('CLOAKUP_MAX_NAVIGATIONS_PER_HOUR', '4')
    assert ae.action_limits('liepin:default', db=db) == (30, 200) and ae.navigation_limit('liepin:default', db=db) == 4
    monkeypatch.setenv('CLOAKUP_MAX_ACTIONS_PER_HOUR', '9999')  # 配置调高不算数：仍是级别表的值
    assert ae.action_limits('liepin:default', db=db)[0] == 110


def test_liepin_resume_offers_use_the_liepin_permission_text(monkeypatch):
 # 12-01 3a 终审 I3：reveal_targets 与 _row_resume_offer 调 _resume_offer_pending 时没传平台，猎聘候选人按 BOSS 的“对方想发送附件简历”文字判，
 # 猎聘上可能触发接收简历的快速重读。现在按岗位所属平台判（猎聘没有这种文字，不算简历申请）；BOSS 不变。
 import time as _t
 from cloakup import autopilot as ap
 text='对方想发送附件简历给您，您是否同意'
 def person(pid,chat):return {'id':pid,'conversation':{'chat_id':chat},'inbox':[{'external_id':'m'+pid,'text':text,'observed_at':_t.time()}],'outbox':[],'history':[],'platform_actions':[],'resumes':[]}
 monkeypatch.setattr(ap,'withdrawn_case',lambda *a:False);monkeypatch.setattr(ap,'claimed_elsewhere',lambda *a:None)
 boss={'id':'b','candidates':{'p':person('p','1-0')}};liepin={'id':'l','platform':'liepin','candidates':{'p':person('p','a'*32)}}
 assert ap.reveal_targets(NS(),{},boss)[0]==['1-0'] and ap.reveal_targets(NS(),{},liepin)[0]==[]
 row={'chat_id':'a'*32,'text':text}
 assert ap._row_resume_offer(boss['candidates']['p'],{'chat_id':'1-0','text':text}) and not ap._row_resume_offer(liepin['candidates']['p'],row,'liepin')


async def test_liepin_handoff_to_admin_ends_outreach_and_later_rounds_hold(tmp_path,monkeypatch,liepin_adapter):
 # 12-02 猎聘第 3b 批 Task 5：first_contact 返回 'handed_to_admin'（人工阶段交给管理员代点）按受阻处理、本轮不再开批；
 # 之后只要有一条在等管理员代点，执行器就不开首聊批次（不进 first_contact、不写开批事件），收件照常。开批前清掉上一批的找人记录。
 import dataclasses,time
 from cloakup import autopilot as ap
 w=_liepin_executor(tmp_path,monkeypatch,dataclasses.replace(liepin_adapter,outreach_enabled=True),boss_member=False)
 w.account.set_task('lp-task-2',['l2'],'running',env='liepin:default')
 for cid in ('l1','l2'):w.cases[cid]={'id':cid,'platform':'liepin','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':True},'candidates':{}}
 waits=[];monkeypatch.setattr(ap,'jitter',lambda seconds,sigma=0.3:waits.append(seconds) or seconds)
 async def contact(*args):w.calls.contact.append(args[-1]['id']);return 'handed_to_admin'
 monkeypatch.setattr(ap,'first_contact',contact)
 session=NS(platform='liepin',_liepin_search={'case_id':'l1'})
 async def run():
  with pytest.raises(w.EndPass):await ap.run_account_executor(w.manager,w.job,session)
 await run()
 assert len(w.calls.contact)==1 and ap.OUTREACH_BLOCKED_BACKOFF in waits and session._liepin_search is None
 assert sum('开始主动开聊批次' in e for e in w.calls.events)==1
 handed=w.calls.contact[0]
 w.cases[handed]['candidates']={'p':{'id':'p','outbox':[{'id':'m','intent':'first_contact','status':'admin_pending','admin_pending_at':time.time()}]}}
 w.calls.sync.clear();await run()
 assert len(w.calls.contact)==1 and sum('开始主动开聊批次' in e for e in w.calls.events)==1 and w.calls.sync
 # BOSS 执行器不看猎聘的人工阶段。
 from cloakup.sourcing_platform import adapter_for
 assert ap._liepin_manual_hold(w.manager,adapter_for('boss')) is None and ap._liepin_manual_hold(w.manager,adapter_for('liepin'))=='pending'


def _search_batches(tmp_path,monkeypatch,adapter,totals,outcome,count):
 """12-23 终审：执行器连着开几批猎聘首聊，找人用真的 liepin_search（页面、模型是替身，结果数按 totals）。时钟每次 sleep 前进 10 秒，
 开满 count 批、或过了 2 小时没有新的一批就结束。batches 每批一条：(开批时刻, 列表结果数, 档位, 卡片数)。"""
 import dataclasses
 from cloakup import autopilot as ap, liepin_search as ls
 from test_liepin_search import CASE, COND, Session
 w=_liepin_executor(tmp_path,monkeypatch,dataclasses.replace(adapter,outreach_enabled=True),boss_member=False)
 case=w.cases['l1'];case.update(CASE,id='l1',platform='liepin',audit=[])
 clock=[time.time()];state=NS(opening=False,batches=[],last=clock[0]);planned=[]
 monkeypatch.setattr(ap,'time',NS(time=lambda:clock[0]));monkeypatch.setattr(ap,'jitter',lambda seconds,sigma=0.3:seconds)
 monkeypatch.setattr(ap,'random',NS(randint=lambda lo,hi:1));today=ap.day_key();monkeypatch.setattr(ap,'day_key',lambda now=None:today)
 async def plan(manager,case,history,*,llm=None):
  planned.append(history);return {**COND,'keywords':{'mode':'all','words':['示例词%d'%(len(planned)%2)]}}   # 每次都与刚才不同
 monkeypatch.setattr(ls,'plan_search',plan)
 s=Session(totals=totals,left=99);s.manager.cases=NS(audit=lambda c,kind,**d:case['audit'].append({'kind':kind,'at':clock[0],'details':d}))
 async def sleep(seconds):
  if state.opening:return
  clock[0]+=10
  if len(state.batches)>=count or clock[0]-state.last>7200:raise w.EndPass
 monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 async def contact(manager,job,session,case):
  at=state.last=clock[0];state.opening=True
  try:cards=await ap.adapter_of(session).recommend.open_list(session,case)
  finally:state.opening=False
  state.batches.append((at,session._liepin_search['total'],session._liepin_search['level'],len(cards)))
  session._outreach_funnel['left']=20 if cards else 0
  return outcome(cards)
 monkeypatch.setattr(ap,'first_contact',contact)
 async def run():
  with pytest.raises(w.EndPass):await ap.run_account_executor(w.manager,w.job,s)
 return NS(run=run,batches=state.batches,events=w.calls.events,job=w.job,session=s,today=today)


FEW_EVENT='该岗位这次搜索结果太少，没有可联系的人，约 12 分钟后放宽条件再找'
DRAINED_EVENT='该岗位今天推荐页暂无可联系的人，额度让给其他岗位'


async def test_too_narrow_search_does_not_end_the_day_12_23(tmp_path,monkeypatch,liepin_adapter):
 # 12-23 终审：800 人 → 收紧重搜 0 人，岗位被当成“今天没人可联系”停到明天。现在约 12 分钟后放宽再找，用那份 800 人的列表，再下一批接着看、不再搜索。
 from cloakup import logbook
 logged=[];monkeypatch.setattr(logbook,'log',lambda *a,**kw:logged.append(kw))
 w=_search_batches(tmp_path,monkeypatch,liepin_adapter,(800,0,800),lambda cards:'contacted' if cards else 'no_candidates',3)
 await w.run()
 assert [b[1:] for b in w.batches]==[(0,1,0),(800,0,4),(800,0,4)] and w.batches[1][0]-w.batches[0][0]>=720
 assert not w.job.get('outreach_exhausted') and w.events.count(FEW_EVENT)==1 and DRAINED_EVENT not in w.events
 assert w.session.kinds.count('navigate')==3 and w.session._liepin_search['batches']==2
 assert [(e['case_id'],e['actor'],e['reason']) for e in logged if e.get('type')=='outreach_search_too_few']==[('l1','executor','too_few_results')]


async def test_few_results_loosen_to_the_lowest_level_before_the_job_yields_12_23(tmp_path,monkeypatch,liepin_adapter):
 # 每次 20 人、全部已沟通：每约 12 分钟放宽一档，最低一档仍没人才让出当天额度，之后不再开批。
 w=_search_batches(tmp_path,monkeypatch,liepin_adapter,(20,20,20,20),lambda cards:'no_candidates',9)
 await w.run()
 assert [b[1:] for b in w.batches]==[(20,0,4),(20,-1,4),(20,-2,4)] and all(b[0]-a[0]>=720 for a,b in zip(w.batches,w.batches[1:]))
 assert w.job['outreach_exhausted']=={w.today:['l1']} and w.events.count(FEW_EVENT)==2 and w.events.count(DRAINED_EVENT)==1


async def test_enough_results_with_nobody_to_contact_still_ends_the_day_12_23(tmp_path,monkeypatch,liepin_adapter):
 # 结果不少、只是都联系过了：照旧当天让出额度。BOSS 没有这个入口，照旧（test_exhausted_job_yields_to_others_until_next_day）。
 from cloakup.sourcing_platform import adapter_for
 w=_search_batches(tmp_path,monkeypatch,liepin_adapter,(200,),lambda cards:'no_candidates',9)
 await w.run()
 assert len(w.batches)==1 and w.job['outreach_exhausted']=={w.today:['l1']} and FEW_EVENT not in w.events
 assert not hasattr(adapter_for('boss').recommend,'too_few')


async def test_executor_keeps_the_search_tab_only_while_the_list_can_be_continued_12_13(tmp_path,monkeypatch,liepin_adapter):
 # 12-13 日报：找人页单独一个标签页。每轮开工前（收件之前）tend 看一眼或关掉；批次结束 park 切回沟通页标签页；
 # 任务全部暂停（待机）、执行器退出时 close_list 关掉。BOSS 没有这些入口，照旧。
 import dataclasses
 from cloakup import autopilot as ap
 order=[]
 async def tend(session):order.append('tend')
 async def park(session):order.append('park')
 async def close_list(session,reason='closed',**kw):order.append('close:'+reason)
 rec=NS(**vars(liepin_adapter.recommend))
 rec.tend,rec.park,rec.close_list=tend,park,close_list
 w=_liepin_executor(tmp_path,monkeypatch,dataclasses.replace(liepin_adapter,outreach_enabled=True,recommend=rec),boss_member=False)
 real_sync=ap.sync_and_follow
 async def sync(*a):order.append('sync');return await real_sync(*a)
 monkeypatch.setattr(ap,'sync_and_follow',sync)
 async def contact(*args):order.append('contact');return 'contacted'
 monkeypatch.setattr(ap,'first_contact',contact)
 monkeypatch.setattr(ap,'_page_room',lambda *a:True);monkeypatch.setattr(ap,'_inbox_reserve_room',lambda *a:True)
 await w.run()
 assert order[0]=='tend' and order.index('tend')<order.index('sync') and 'contact' in order and order[order.index('contact')+1:].count('park')==1
 order.clear();w.account.set_task('lp-task',['l1'],'paused',actor='admin',reason='manual')
 job={**w.job,'account_runner':True}
 with pytest.raises(w.EndPass):await ap.run_autopilot(w.manager,job,NS(platform='liepin'))
 assert order==['close:standby','close:executor_exit']


async def test_budget_wait_closes_the_search_tab_too_12_13(tmp_path,monkeypatch,liepin_adapter):
 # 12-13 Fix round 1（Important 1）：等页面操作预算时执行器不走到每轮的 tend，找人标签页留着就最多一小时没人看（一闪提示记录器 10 分钟后断开、列表也过期）：同样关掉。
 import dataclasses
 order=[]
 async def close_list(session,reason='closed',**kw):order.append(reason)
 rec=NS(**vars(liepin_adapter.recommend));rec.close_list=close_list
 w=_liepin_executor(tmp_path,monkeypatch,dataclasses.replace(liepin_adapter,outreach_enabled=True,recommend=rec),boss_member=False)
 monkeypatch.setattr(w.account,'can_send',lambda *a,**k:False)
 monkeypatch.setattr(w.account,'round_availability',lambda *a,**k:{'state':'action_budget_hour','next_at':time.time()+600})
 monkeypatch.setattr(w.account,'action_budget',lambda **k:{'hour_used':40,'hour_limit':40,'day_used':1,'day_limit':2,'navigate_used':1,'navigate_limit':6})
 await w.run()
 assert order==['action_budget_hour'] and w.job['autopilot_stage']=='action_budget_hour'


@pytest.mark.parametrize('error',['page','other'])
async def test_executor_exit_closes_the_search_tab_unless_a_page_problem_needs_a_human_12_13(tmp_path,monkeypatch,liepin_adapter,error):
 # 12-13 Fix round 1（Important 2、3，Minor 7）：用真的 liepin_search（sweep／close_list／_tidy）走一遍执行器：开工先清掉恢复出来的找人标签页；
 # 一批里开的找人标签页在执行器出错退出时关掉（走 _tidy）；页面级问题退出时原样留给人看，只把沟通页切到前台。
 import dataclasses
 from cloakup import autopilot as ap, liepin_search as ls
 from cloakup.sourcing import SourcingError
 from test_liepin_search import Page, Session, search_html
 w=_liepin_executor(tmp_path,monkeypatch,dataclasses.replace(liepin_adapter,outreach_enabled=True),boss_member=False)
 s=Session();chat=s.page;restored=Page(s.context,ls.SEARCH_URL,search_html());s.context.pages.append(restored);s.page=restored
 tidied=[]
 async def tidy(kind,fn):tidied.append(kind);return await fn()
 s._tidy=tidy
 async def sync(manager,job,session,case):
  assert restored not in s.context.pages and session.page is chat  # 开工时已查过风险、关掉
  tab=Page(s.context,ls.SEARCH_URL,search_html());s.context.pages.append(tab);session._liepin_search_tab=tab;session.page=tab
  if error=='page':raise SourcingError('猎聘登录已失效',error_level='page',error_code='login_required')
  raise RuntimeError('执行器意外出错')
 monkeypatch.setattr(ap,'sync_and_follow',sync)
 with pytest.raises((SourcingError,RuntimeError)):await ap.run_autopilot(w.manager,{**w.job,'account_runner':True},s)
 assert s.page is chat
 if error=='page':assert len(s.context.pages)==2 and tidied==['close_tab']   # 只关了恢复出来的那个；这一个留给人看
 else:assert s.context.pages==[chat] and tidied==['close_tab','close_tab']


async def test_executor_round_runs_the_level_evaluation_before_page_work(tmp_path,monkeypatch,liepin_adapter):
 # 12-02 猎聘第 3b 批 Task 7：执行器每一轮开头（碰页面之前）过一次级别评定的钩子；待机、休息、时段外不开新一轮时不过。
 from cloakup import autopilot as ap
 w=_liepin_executor(tmp_path,monkeypatch,liepin_adapter)
 seen=[];real=ap.evaluate_outreach_level
 def hook(manager,job,P):seen.append((P.platform,list(w.calls.sync)));return real(manager,job,P)
 monkeypatch.setattr(ap,'evaluate_outreach_level',hook)
 await w.run()
 # 人工阶段（上线时的状态）：钩子直接返回，不读写级别文档（替身库没有 put，写了会报错），运行记录上也不留标记。
 assert seen==[('liepin',[])] and w.calls.sync==[('l1',False,None)] and 'outreach_level_day' not in w.job
 w.account.set_task('lp-task',['l1'],'paused',actor='admin',reason='manual');seen.clear()
 await w.run()
 assert seen==[] and w.job['autopilot_stage']=='standby'


async def test_executor_round_evaluates_the_level_in_the_auto_phase(tmp_path,monkeypatch,liepin_adapter):
 # 自动首聊阶段：第一轮记下今天有执行（没有更早的执行日可评），之后各轮不再读写级别文档。
 from cloakup import autopilot as ap, liepin_contact, outreach_level
 from cloakup.autonomy import day_key
 monkeypatch.setattr(liepin_contact,'LIEPIN_FIRST_CONTACT_AUTO',True)
 w=_liepin_executor(tmp_path,monkeypatch,liepin_adapter)
 docs={};puts=[]
 def get(kind,key):
  if kind!='outreach_level':return {}
  if key not in docs:raise FileNotFoundError(key)
  return dict(docs[key])
 w.manager.db=NS(get=get,put=lambda kind,key,doc,**kw:(puts.append(kind),docs.__setitem__(key,dict(doc))))
 async def no_quota(manager,session,now=None):return None
 monkeypatch.setattr(ap,'read_platform_quota',no_quota)  # 替身库能写了，平台额度的每日读取会去碰页面：本用例不测它
 await w.run()
 assert puts==['outreach_level'] and docs['liepin']['last_active_day']==day_key() and docs['liepin']['last_evaluated_day']=='' and w.job['outreach_level_day']==day_key()
 assert outreach_level.current(w.manager.db,'liepin')==1 and not any('首聊额度' in e for e in w.calls.events)
 await w.run()
 assert puts==['outreach_level']


def test_executor_does_job_maintenance_while_waiting_outside_the_window_12_06():
    # 12-06 管理员：执行器在跑、但在执行时段外等待时，排队的岗位维护代办（读职位列表、绑定、读 JD）照样在这个安全点做；休息、预算用完时不做。
    import inspect
    from cloakup import autopilot as ap
    src = inspect.getsource(ap.run_account_executor)
    assert "if stage=='outside_window':await browser_errands.maintenance_at_safe_point(manager,job,session)" in src


def test_replies_the_system_will_never_send_do_not_hold_first_contact_12_07():
    # 12-07 14:03 现场：BOSS 自 12-03 起一个招呼都没打（当天“还有候选人的来信没回”180 次）。回复优先的积压判定把系统本来就不会再回的候选人也算了：
    # 已交接（handoff，收到简历后）、超过 7 天没沟通（contact_stale）、有回执不明的消息（不重发、等回执）、下一步是等待或交接。
    # 现在与“滚出要回复的会话”（reveal_targets）同一口径：只有系统真会回复的来信才挡首聊。
    import time as _t
    from cloakup import autopilot as ap
    now = _t.time()
    def person(**kw):
        return {'id': 'p', 'status': 'replied', 'outbox': [], 'inbox': [{'external_id': 'm1', 'text': '请问工作地点在哪？', 'observed_at': now - 600}], **kw}
    load = lambda p: NS(cases=NS(load=lambda cid: {'id': 'a', 'candidates': {'p': p}}))
    assert ap._reply_backlog(load(person()), ['a'], now=now)  # 真要回的来信照旧挡
    assert not ap._reply_backlog(load(person(handoff={'at': now - 86400, 'reason': '已取得简历'}, status='resume_received')), ['a'], now=now)
    stale = person();stale['inbox'][0]['observed_at'] = now - 9 * 86400
    assert not ap._reply_backlog(load(stale), ['a'], now=now)
    assert not ap._reply_backlog(load(person(outbox=[{'id': 'o1', 'status': 'delivery_unknown', 'claimed_at': now - 3600}])), ['a'], now=now)


def test_conversations_handed_to_a_person_or_stopped_do_not_hold_first_contact_12_08(monkeypatch):
    # 12-08 09:31–12:00 现场：猎聘一上午没开过首聊（“还有候选人的来信没回”73 次）。挡住的两位都发来了卡片类消息，
    # 已转人工（manual_review，待办“请人工查看候选人 34／107 发来的卡片类消息”），系统不会自动回复；其中一位下一步是停止沟通。
    import time as _t
    from cloakup import autopilot as ap
    now = _t.time()
    def person(**kw):
        return {'id': 'p', 'status': 'replied', 'outbox': [], 'inbox': [{'external_id': 'm1', 'text': '请问工作地点在哪？', 'observed_at': now - 600}], **kw}
    load = lambda p: NS(cases=NS(load=lambda cid: {'id': 'a', 'candidates': {'p': p}}))
    assert ap._reply_backlog(load(person()), ['a'], 'liepin', now=now)
    assert not ap._reply_backlog(load(person(manual_review={'kind': 'card', 'at': now - 600, 'message_id': 'm1'})), ['a'], 'liepin', now=now)
    monkeypatch.setattr(ap, 'next_step', lambda p, *a, **k: {'action': 'stop', 'reason': '对方明确不考虑或要求停止'})
    assert not ap._reply_backlog(load(person()), ['a'], 'liepin', now=now)


@pytest.mark.real_limits
def test_poll_base_and_work_stretch_vary_but_never_loosen_12_09(tmp_path,monkeypatch):
    # 12-08 现场：收件间隔天天落在同一档（约 20 分钟），连续运行固定约 50 分钟。收件基准每天在下限的 1–1.5 倍里取一次；连续运行时长每段在 40–50 分钟里取。只会更严。
    import cloakup.account_execution as ae
    monkeypatch.setattr(ae,'POLL_DAY_SPREAD',(1.0,1.5))
    case={'platform':'boss','autonomy':{'poll_seconds':60}}
    values={round(ae.poll_seconds(case,now=_at(f'2026-12-{d:02d} 10:00'))) for d in range(1,15)}
    assert len(values)>=10 and all(1200<=v<=1800 for v in values)
    assert ae.poll_seconds(case,now=_at('2026-12-08 09:40'))==ae.poll_seconds(case,now=_at('2026-12-08 19:40'))
    assert ae.poll_seconds(case,now=_at('2026-12-08 10:00'))!=ae.poll_seconds({**case,'platform':'liepin'},now=_at('2026-12-08 10:00'))
    assert ae.poll_seconds({'autonomy':{'poll_seconds':7200}},now=_at('2026-12-08 10:00'))>=7200
    monkeypatch.setattr(ae,'DUTY_WORK_SPREAD',(0.8,1.0))
    from cloakup.storage import Database
    limits=set()
    for i in range(12):
        x=ae.AccountExecution(Database(tmp_path/str(i)));t=1_000_000.0
        assert x.duty_tick(t) is None
        limit=x._duty(ae.BOSS_ENV)['work_limit'];limits.add(round(limit));assert 2400<=limit<=3000
        t2=t
        while t2-t<limit-300:t2+=300;assert x.duty_tick(t2) is None
        assert x.duty_tick(t+limit+1)
    assert len(limits)>=8


def test_job_stuck_in_verification_stops_only_its_own_outreach_after_a_restart_12_10():
 # 12-10 现场：BOSS 14:57 重启后，“QE工程师”（没有首聊额度）卡在选中恢复里，它的只读核对 16:21 才做完，整个任务的首聊停了 84 分钟。
 # 现在：还没轮到做只读核对的岗位照旧让整个任务等；这次重启后已经试过、仍卡在选中恢复里的只停自己，其余岗位做完只读轮和一轮收件后照常首聊。
 from cloakup import autopilot as ap
 stuck={'status':'retrying','failures':[],'attempts':1}
 job={'restart_readonly':['a','b'],'selection_recovery':{'b':stuck}}
 assert ap.restart_blocks_outreach(job,['a','b','c'])==['a','b']  # b 这次重启后还没试过：照旧等
 job['restart_readonly']=['b'];job['restart_readonly_tried']=['b']
 assert ap.restart_blocks_outreach(job,['a','b','c'])==[] and ap.outreach_candidates_after_restart(job,['a','b','c'])==['a','c']
 job['selection_recovery']['b']={'status':'recovered'}  # 恢复了但只读核对还没记完：仍等它
 assert ap.restart_blocks_outreach(job,['a','b','c'])==['b']
 assert ap.restart_blocks_outreach({},['a'])==[] and ap.outreach_candidates_after_restart({},['a'])==['a']
 # 只读轮之后等收件：卡在选中恢复里的岗位不让别的岗位跟着等。
 hold={'inbox_after_restart':{'b':9e12},'selection_recovery':{'b':stuck}}
 assert ap.outreach_waits_for_inbox(hold,ap.outreach_candidates_after_restart(hold,['a','b']),now=1000) is False
 assert ap.outreach_waits_for_inbox({'inbox_after_restart':{'b':9e12}},ap.outreach_candidates_after_restart({'inbox_after_restart':{'b':9e12}},['a','b']),now=1000) is True


async def test_outreach_opens_for_other_jobs_while_one_job_stays_in_verification_12_10(tmp_path,monkeypatch):
 # 12-10 现场（执行器级别）：两个岗位重启后各做只读核对，其中一个一直核不上（进选中恢复）。
 # 另一个岗位做完只读轮和一轮正常收件后就开首聊，而且挑中的是它，不是卡住的那个。
 from cloakup import autopilot as ap
 a=AccountExecution(Database(tmp_path));a.set_task('task',['good','stuck'],'running',actor='system',reason='page_recovered')
 cases={cid:{'id':cid,'anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':1200},'execution':{'new_contacts':True},'candidates':{}} for cid in ('good','stuck')}
 contacted=[];synced=[];clock=[1_800_000_000.0]
 class EndPass(Exception):pass
 async def checkpoint(job):pass
 async def sync(manager,job,session,loaded):
  synced.append((loaded['id'],job['params'].get('read_only')))
  if loaded['id']=='stuck':raise ap.ChatSelectionUnavailable('未核实',stage='verify_identity',reason='header_name_unverified')
  return 1
 async def contact(manager,job,session,loaded):contacted.append(loaded['id']);raise EndPass
 async def sleep(seconds):clock[0]+=seconds
 async def scene(*a,**k):pass
 def failure(manager,job,case,exc):
  job.setdefault('selection_recovery',{})[case['id']]={'status':'retrying','failures':[],'attempts':1,'next_check_at':clock[0]+1080}
  job.setdefault('case_results',{})[case['id']]={'status':'held'};return job['selection_recovery'][case['id']]
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap,'first_contact',contact);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 monkeypatch.setattr('cloakup.selection_recovery.failure',failure);monkeypatch.setattr('cloakup.selection_recovery.preserve_scene',scene)
 monkeypatch.setattr(ap.time,'time',lambda:clock[0]);monkeypatch.setattr(ap,'jitter',lambda value,*a,**k:value)
 monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:None)
 manager=NS(account_execution=a,cases=NS(load=lambda cid:cases[cid],list=lambda:list(cases.values())),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda job,kind,message:None)
 job={'params':{'new_contacts':True},'restart_readonly':['good','stuck'],'restart_readonly_reasons':{'good':'page_recovered','stuck':'page_recovered'}}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,object())
 assert contacted==['good'] and ('good',False) in synced and job['restart_readonly']==['stuck'] and job['restart_readonly_tried']==['stuck']
 assert clock[0]-1_800_000_000<ap.INBOX_AFTER_RESTART_HOLD


async def test_waiting_executor_does_not_reload_every_job_each_second_12_11(tmp_path,monkeypatch):
 # 12-11 现场：执行器休息、等预算时每秒把全部岗位（29MB）整份读一遍（待答指针纠正 cases.list + 简历目标检查 cases.load），
 # 占住操作浏览器的同一个线程约 80%。等待期间只查队列，不读岗位数据。
 from cloakup import autopilot as ap
 a=AccountExecution(Database(tmp_path));a.set_task('continuous',['case'],'running')
 monkeypatch.setattr(a,'duty_rest',lambda **kw:time.time()+600,raising=False)
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True},'execution':{},'candidates':{'p':{'id':'p','resumes':['file']}}}
 reads=[];waits=[]
 async def checkpoint(*a):pass
 class EndPass(Exception):pass
 async def sleep(*args):
  waits.append(1)
  if len(waits)==1:reads.clear()   # 启动阶段的读取不算，只数等待中的
  if len(waits)>=4:raise EndPass
 monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 manager=NS(account_execution=a,db=a.db,cases=NS(load=lambda cid:reads.append('load') or case,list=lambda:reads.append('list') or [case]),
            definitions=NS(get=lambda tid:{'config':{'sourcing_mode':'continuous','target_resumes':1}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:None)
 with pytest.raises(EndPass):await ap.run_account_executor(manager,{'params':{'new_contacts':False}},object())
 assert len(waits)==4 and reads==[]


async def test_quota_task_still_stops_at_its_resume_target_12_11(tmp_path,monkeypatch):
 # 按简历目标数停止的任务照旧每圈数一次，达到目标就结束任务。
 from cloakup import autopilot as ap
 a=AccountExecution(Database(tmp_path));a.set_task('quota',['case'],'running')
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True},'execution':{},'candidates':{'p':{'id':'p','resumes':['file']}}}
 async def checkpoint(*a):pass
 class EndPass(Exception):pass
 async def sleep(*args):raise EndPass
 monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 manager=NS(account_execution=a,db=a.db,cases=NS(load=lambda cid:case,list=lambda:[case]),jobs={},
            definitions=NS(get=lambda tid:{'config':{'sourcing_mode':'quota','target_resumes':1}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:None)
 with pytest.raises(EndPass):await ap.run_account_executor(manager,{'id':'j','params':{'new_contacts':False}},object())
 assert a.members()[0]['status']=='completed'


async def test_owed_question_pointer_is_realigned_once_when_a_round_starts_12_11(tmp_path,monkeypatch):
 # 待答指针的兜底纠正移到每轮开工前做一次（还没持有任何岗位数据），不再每秒做。
 from cloakup import autopilot as ap, faq_answers as fa
 a=AccountExecution(Database(tmp_path));a.set_task('continuous',['case'],'running')
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True},'execution':{},'candidates':{}}
 order=[]
 async def checkpoint(*a):pass
 async def sync(*a):order.append('sync');return 1
 class EndPass(Exception):pass
 async def sleep(*a):raise EndPass
 monkeypatch.setattr(fa,'realign_owed_questions',lambda manager,platform=None,case_ids=None:order.append('realign:'+str(platform)+':'+','.join(case_ids)) or 0)
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 manager=NS(account_execution=a,db=a.db,cases=NS(load=lambda cid:case,list=lambda:[case]),definitions=NS(get=lambda tid:{'config':{'sourcing_mode':'continuous'}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:None)
 with pytest.raises(EndPass):await ap.run_account_executor(manager,{'params':{'new_contacts':False}},object())
 assert order==['realign:boss:case','sync']   # 只看在寻访的岗位


@pytest.mark.parametrize('text',['模型定搜索条件暂不可用','模型给出的搜索条件不合格，未使用'])
async def test_search_plan_model_failure_only_defers_first_contact_issue84_12_24(tmp_path,monkeypatch,text):
 # 12-24 猎聘现场 09:57（issue #84）：模型网关断了一下（APIConnectionError），定不出搜索条件，整个执行器跟着退出，任务暂停 2 分钟、重启后再只读一轮。
 # 只该放下这个岗位的首聊约 15 分钟，收件照常；计入当天开聊入口失败（满 3 次由 attention 生成待办），原因写明是模型。
 from cloakup import autopilot as ap
 from cloakup.daily_report import _classify
 from cloakup.job_quota import day_key
 from cloakup.screening import ScreeningUnavailable
 a=AccountExecution(Database(tmp_path));a.set_task('task',['case'],'running')
 case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'execution':{'new_contacts':True},'candidates':{}}
 synced=[];tries=[];events=[];loops=[0]
 class EndPass(Exception):pass
 async def checkpoint(job):
  loops[0]+=1
  if loops[0]>8:raise EndPass
 async def sync(*args):synced.append(1);return 1
 async def contact(*args):tries.append(1);raise ScreeningUnavailable(text)
 async def sleep(seconds):pass
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap,'first_contact',contact);monkeypatch.setattr(ap.asyncio,'sleep',sleep)
 manager=NS(account_execution=a,cases=NS(load=lambda cid:case,list=lambda:[case]),definitions=NS(get=lambda tid:{'config':{'target_resumes':2}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda job,kind,message,**kw:events.append(message))
 job={'params':{'new_contacts':True}}
 with pytest.raises(EndPass):await ap.run_account_executor(manager,job,object())
 today=day_key()
 assert synced and tries==[1] and a.members()[0]['status']=='running'
 assert job['outreach_deferrals']=={today:{'case':1}} and job['outreach_deferral_reasons']=={today:{'case':text}}
 [hit]=[e for e in events if text in e];assert '约 15 分钟后重试' in hit and _classify({'kind':'step','message':hit})==('outreach_entry','retry')
