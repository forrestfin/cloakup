import asyncio,copy,json
from types import SimpleNamespace as NS
import pytest
from cloakup.storage import Database
from cloakup.sourcing import CaseStore
from cloakup.platform import TaskStore
from cloakup.account_execution import AccountExecution
from cloakup.attention import AttentionStore
from cloakup.planning_dialogue import PlanningDialogue
from cloakup import boss_chat
from cloakup.task_planning import generate_boss_plan,planning_signature

@pytest.fixture
def env(tmp_path,monkeypatch):
 from datetime import datetime
 from zoneinfo import ZoneInfo
 # Planning/send tests run at a known business-hour instant. Separate policy
 # tests exercise lunch, weekends, off-hours and break boundaries.
 fixed_now=datetime(2026,11,16,10,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
 availability=AccountExecution.availability
 monkeypatch.setattr(AccountExecution,'availability',lambda self,cid,now=None:availability(self,cid,fixed_now if now is None else now))
 db=Database(tmp_path);cases=CaseStore(tmp_path,db);defs=TaskStore(db)
 c=cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=job')
 cases.bind_job(c,{'title':'招聘顾问','requirements':'实际招聘经历，远程协作'})
 c['anonymous_job']={'role':'招聘顾问','requirements':['远程协作。']};c['desired_greeting']='您好，欢迎沟通';cases.set_autonomy(c,True,source='test')
 p=cases.add_candidate(c,'p','https://www.zhipin.com/web/chat/index',{'summary':'职业资料'})
 p['conversation']={'chat_id':'12-0','receiver':'甲','job_title':'招聘顾问'}
 cases.receive(c,p['id'],'q','结算周期是多久？');p['pending_question_id']='q';p['handled_reply_id']='q';cases.save(c)
 t=defs.save({'config':{'name':'寻访','website':'https://www.zhipin.com/','scenario':'寻访','goal':'取得资料','engine':'boss_sourcing','case_ids':[c['id']],'schedule':{'enabled':True,'timezone':'Asia/Shanghai','weekdays':[0,1,2,3,4],'windows':[{'start':'09:00','end':'12:00'},{'start':'13:30','end':'18:00'}]}}})
 m=NS(db=db,cases=cases,definitions=defs,account_execution=AccountExecution(db));service=PlanningDialogue(m);m.planning=service
 return m,service,c,p,t

async def finish(service):
 await asyncio.gather(*list(service.workers.values()))

async def test_answer_replans_before_release_and_preserves_pause(env):
 m,s,c,p,t=env;m.account_execution.set_task(t['id'],[c['id']],'paused');seen=[]
 todo=next(x for x in AttentionStore(m.db).reconcile([],[c]) if x['kind']=='question')
 async def generate(key,conversation=False):
  assert conversation and not m.account_execution.can_send(c['id'])
  d=s.definition(key);seen.append(d['planning_context']);return {'id':'newplan','reply':'已纳入确认的结算周期，并保留资料获取目标。'}
 m.generate_definition_plan=generate
 req=await s.submit(t['id'],{'reviewed':True,'message':'候选人询问结算周期','answer':'按月结算。'},todo)
 await finish(s)
 assert m.db.get('planning_request',req['id'])['status']=='succeeded'
 saved=m.cases.load(c['id']);assert saved['faq'][0]['answer']=='按月结算。'
 assert saved['candidates'][p['id']]['planning_answer_ready']['plan_id']=='newplan'
 assert seen[0]['messages'][0]['content'].endswith('答案：按月结算。')
 assert '甲' not in json.dumps(seen,ensure_ascii=False)
 assert m.account_execution.members()[0]['status']=='paused'
 assert len(s.definition(t['id'])['planning_context']['messages'])==2
 assert next(x for x in AttentionStore(m.db).reconcile([],[saved]) if x['id']==todo['id'])['status']!='resolved'

async def test_failure_is_durable_retry_does_not_duplicate_faq_or_turn(env):
 m,s,c,p,t=env;m.account_execution.set_task(t['id'],[c['id']],'running')
 todo=next(x for x in AttentionStore(m.db).reconcile([],[c]) if x['kind']=='question')
 calls=[]
 async def generate(key,conversation=False):
  calls.append(key)
  if len(calls)==1:raise ValueError('网关不可用')
  return {'id':'plan','reply':'已更新'}
 m.generate_definition_plan=generate
 req=await s.submit(t['id'],{'reviewed':True,'message':'结算周期','answer':'按月结算。'},todo);await finish(s)
 assert m.db.get('planning_request',req['id'])['status']=='failed'
 assert not m.account_execution.can_send(c['id'])
 await s.retry(req['id']);await finish(s)
 assert m.account_execution.can_send(c['id'])
 assert len(m.cases.load(c['id'])['faq'])==1
 assert len(s.definition(t['id'])['planning_context']['messages'])==2

async def test_chat_history_passes_to_harness_without_raw_candidate(env):
 m,s,c,p,t=env;wire=[]
 class Model:
  client=NS(raw=NS(base_url='https://ark.cn-beijing.volces.com/api/'))
  async def json(self,**kw):
   wire.append(json.loads(kw['content']))
   return {'reply':'先处理待答问题，再获取缺失资料。','plan':{'steps':['先回复已有事实支持的问题'],'success_criteria':['取得资料'],'risks':['事实不足转待办']}}
 d=copy.deepcopy(t);d['planning_context']={'revision':2,'messages':[{'role':'user','content':'先回复问题'},{'role':'assistant','content':'已调整顺序'},{'role':'user','content':'不要重复索取简历'}]}
 result=await generate_boss_plan(Model(),d,[c],conversation=True)
 assert len(wire[0]['planning_conversation'])==3
 assert '结算周期是多久' not in json.dumps(wire,ensure_ascii=False)
 assert result['reply'] and result['planning_context_revision']==2
 d['planning_context']['revision']=3
 assert result['signature']!=planning_signature(d,[c])

async def test_review_and_concurrency_are_required(env):
 m,s,c,p,t=env
 with pytest.raises(ValueError,match='复核'):await s.submit(t['id'],{'message':'先回复问题'})
 gate=asyncio.Event()
 async def generate(*a,**kw):await gate.wait();return {'id':'plan','reply':'已更新'}
 m.generate_definition_plan=generate
 await s.submit(t['id'],{'message':'先回复问题','reviewed':True})
 with pytest.raises(ValueError,match='已有'):await s.submit(t['id'],{'message':'下一轮','reviewed':True})
 gate.set();await finish(s)
 assert len(s.definition(t['id'])['planning_context']['messages'])==2

async def test_unknown_answer_waits_for_admin_without_sending(env):
 from cloakup.autopilot import dispatch_reply
 from cloakup.autonomy import next_step
 m,s,c,p,t=env
 m.cases=cstore=m.cases
 p.pop('handled_reply_id',None)
 await dispatch_reply(m,{},object(),c,p,{},next_step(p))
 saved=cstore.load(c['id'])['candidates'][p['id']]
 assert saved['pending_question_id']=='q' and not saved['outbox']

async def test_confirmed_answer_reopens_after_plan_and_resolves_only_on_receipt(env,monkeypatch):
 from cloakup import autopilot
 from cloakup.autonomy import next_step
 m,s,c,p,t=env;m.account_execution.set_task(t['id'],[c['id']],'running')
 todo=next(x for x in AttentionStore(m.db).reconcile([],[c]) if x['kind']=='question')
 async def generate(*a,**kw):return {'id':'plan','reply':'已纳入确认答案'}
 m.generate_definition_plan=generate
 await s.submit(t['id'],{'reviewed':True,'message':'结算周期','answer':'按月结算。'},todo);await finish(s)
 c=m.cases.load(c['id']);p=c['candidates'][p['id']]
 snap={'messages':[{'external_id':'q','direction':'in','text':'结算周期是多久？'}],'fingerprint':'same'}
 autopilot.revisit_question(m.cases,c,p,snap)
 assert 'handled_reply_id' not in p
 async def read(*a,**kw):return snap
 async def send(*a,**kw):return {'evidence':'synthetic verified delivery','message_id':'out','delivery_status':'delivered'}
 async def checkpoint(*a):pass
 async def sleep(*a):pass
 m.checkpoint=checkpoint
 monkeypatch.setattr(boss_chat,'read_conversation',read);monkeypatch.setattr(boss_chat,'send_once',send);monkeypatch.setattr(autopilot.asyncio,'sleep',sleep)
 await autopilot.dispatch_reply(m,{'account_runner':True},object(),c,p,snap,next_step(p))
 c=m.cases.load(c['id']);p=c['candidates'][p['id']]
 assert p['outbox'][-1]['text']=='按月结算。' and p['outbox'][-1]['status']=='sent'
 assert 'pending_question_id' not in p
 assert next(x for x in AttentionStore(m.db).reconcile([],[c]) if x['id']==todo['id'])['status']=='resolved'


async def _send_with(env,monkeypatch,send):
 from cloakup import autopilot
 from cloakup.autonomy import next_step
 m,s,c,p,t=env;m.account_execution.set_task(t['id'],[c['id']],'running')
 todo=next(x for x in AttentionStore(m.db).reconcile([],[c]) if x['kind']=='question')
 async def generate(*a,**kw):return {'id':'plan','reply':'已纳入确认答案'}
 m.generate_definition_plan=generate
 await s.submit(t['id'],{'reviewed':True,'message':'结算周期','answer':'按月结算。'},todo);await finish(s)
 c=m.cases.load(c['id']);p=c['candidates'][p['id']]
 snap={'messages':[{'external_id':'q','direction':'in','text':'结算周期是多久？'}],'fingerprint':'same'}
 autopilot.revisit_question(m.cases,c,p,snap)
 events=[]
 async def read(*a,**kw):return snap
 async def checkpoint(*a):pass
 async def sleep(*a):pass
 m.checkpoint=checkpoint;m.event=lambda job,kind,text,**kw:events.append(text)
 monkeypatch.setattr(boss_chat,'read_conversation',read);monkeypatch.setattr(boss_chat,'send_once',send);monkeypatch.setattr(autopilot.asyncio,'sleep',sleep)
 await autopilot.dispatch_reply(m,{'account_runner':True},object(),c,p,snap,next_step(p))
 c=m.cases.load(c['id']);return m,c,c['candidates'][p['id']],events


async def test_aborted_send_marks_stale_and_does_not_mark_unknown(env,monkeypatch):
 # 11-27 10:28 赵清山：点发送前收到新消息而中止，不记回执未知、不留草稿记录。
 from cloakup import boss_chat
 async def send(*a,**kw):raise boss_chat.SendAborted('x',reason='reply_during_typing',typed=True,cleared=True)
 m,c,p,events=await _send_with(env,monkeypatch,send)
 assert p['outbox'][-1]['status']=='stale' and p['status']!='delivery_unknown'
 assert '本次未点击发送：输入期间收到新消息；已删除未发送的文字' in events
 with pytest.raises(FileNotFoundError):m.db.get('system_draft','boss')


async def test_aborted_send_not_cleared_records_system_draft(env,monkeypatch):
 from cloakup import boss_chat
 async def send(*a,**kw):raise boss_chat.SendAborted('x',reason='reply_during_typing',typed=True,cleared=False)
 m,c,p,events=await _send_with(env,monkeypatch,send)
 draft=m.db.get('system_draft','boss')
 assert draft['chat_id']=='12-0' and draft['receiver']=='甲' and draft['text']=='按月结算。' and draft['job_label']==c['job']['label'] and draft['case_id']==c['id']
 assert events[-1].endswith('未能删除，任务会在页面检查时暂停')


async def test_other_send_errors_still_mark_unknown(env,monkeypatch):
 from cloakup.sourcing import SourcingError
 async def send(*a,**kw):raise SourcingError('发送后读取失败')
 m,c,p,events=await _send_with(env,monkeypatch,send)
 assert p['outbox'][-1]['status']=='delivery_unknown'
 assert any('发送后读取失败' in e for e in events)


async def test_existing_draft_abort_cools_candidate_down(env,monkeypatch):
 # 评审：人工草稿留在框里时，每轮都会重新认领再中止；按候选人冷却一段时间，中止也不占当天额度。
 import time
 from cloakup import boss_chat
 from cloakup.job_quota import attempted_on,day_key
 async def send(*a,**kw):raise boss_chat.SendAborted('x',reason='existing_draft',typed=False,cleared=False)
 m,c,p,events=await _send_with(env,monkeypatch,send)
 assert p['decision_wait_until']>time.time()+600 and p['decision_wait_revision']==c.get('config_revision',0)
 assert not attempted_on(p['outbox'][-1],day_key(time.time()))


async def test_typing_failure_is_retried_later_with_growing_gaps_12_23(env,monkeypatch):
 # 12-23 候选人 53：打字超时记未发送，稍后重试；连续失败间隔拉长、有上限，日志写明错误类型（不写正文）。
 import time
 from cloakup import autopilot,boss_chat,logbook
 logs=[];monkeypatch.setattr(logbook,'log',lambda category,**f:logs.append(f));monkeypatch.setattr(autopilot,'jitter',lambda x:x)
 async def send(*a,**kw):raise boss_chat.SendAborted('x',reason='typing_failed',typed=True,cleared=True) from TimeoutError()
 m,c,p,events=await _send_with(env,monkeypatch,send)
 assert p['outbox'][-1]['status']=='stale' and p['outbox'][-1]['abort_reason']=='typing_failed' and p['status']!='delivery_unknown'
 assert 1700<p['decision_wait_until']-time.time()<=1800
 assert any('本次未点击发送：输入文字超时或出错；已删除未发送的文字' in e for e in events)
 assert [f['error'] for f in logs if f.get('type')=='send_aborted']==['TimeoutError']
 failed={'status':'stale','abort_reason':'typing_failed'}
 waits=[autopilot.typing_retry_wait({'outbox':[{'status':'sent'},*[failed]*n]}) for n in (1,2,3,9)]
 assert waits==[1800,3600,14400,14400]
 assert autopilot.typing_retry_wait({'outbox':[failed,failed,{'status':'sent'},failed]})==1800


async def test_failed_planning_retries_twice_automatically_before_a_todo(env,monkeypatch):
 # 11-28 第三批 F：规划请求失败直接生成待办“Harness 重规划未完成”（模型偶发失败变成人的工作）。
 # 改为只重跑模型调用、自动重试 2 次（约 jitter(600)、jitter(1800) 后），都失败才生成待办；重试次数存在请求记录上，不发任何候选人消息。
 import cloakup.planning_dialogue as pd
 m,s,c,p,t=env;m.account_execution.set_task(t['id'],[c['id']],'running');clock=[1000.0]
 monkeypatch.setattr(pd.time,'time',lambda:clock[0]);monkeypatch.setattr(pd,'jitter',lambda x:x)
 calls=[]
 async def generate(key,conversation=False):calls.append(key);raise TimeoutError()
 m.generate_definition_plan=generate
 def todo():return [x for x in AttentionStore(m.db).reconcile([],[m.cases.load(c['id'])]) if x['kind']=='planning' and x['status']!='resolved']
 req=await s.submit(t['id'],{'reviewed':True,'message':'先回复问题'});await finish(s)
 r=m.db.get('planning_request',req['id'])
 assert r['status']=='failed' and r['retry_at']==1600 and r.get('auto_retries',0)==0 and not todo()
 assert not m.account_execution.can_send(c['id'])
 s.resume_due();assert not s.workers and len(calls)==1  # 未到时间不重试
 clock[0]=1601;s.resume_due();await finish(s)
 r=m.db.get('planning_request',req['id'])
 assert r['status']=='failed' and r['auto_retries']==1 and r['retry_at']==1601+1800 and not todo() and len(calls)==2
 # 重启不丢重试计数与时间
 s=pd.PlanningDialogue(m);m.planning=s
 r=m.db.get('planning_request',req['id']);assert r['status']=='failed' and r['retry_at']==3401
 clock[0]=3402;s.resume_due();await finish(s)
 r=m.db.get('planning_request',req['id'])
 assert r['status']=='failed' and r['auto_retries']==2 and not r.get('retry_at') and len(calls)==3
 todos=todo();assert len(todos)==1 and todos[0]['title']=='Harness 重规划未完成' and '已自动重试 2 次' in todos[0]['detail']
 clock[0]=99999;s.resume_due();assert not s.workers and len(calls)==3  # 到上限不再自动重试
 assert not any(x['outbox'] for x in m.cases.load(c['id'])['candidates'].values())
 async def ok(key,conversation=False):return {'id':'plan','reply':'已更新'}
 m.generate_definition_plan=ok
 await s.retry(req['id']);await finish(s)
 assert m.db.get('planning_request',req['id'])['status']=='succeeded' and not todo()


async def test_planning_auto_retry_succeeds_without_a_todo(env,monkeypatch):
 import cloakup.planning_dialogue as pd
 m,s,c,p,t=env;clock=[1000.0]
 monkeypatch.setattr(pd.time,'time',lambda:clock[0]);monkeypatch.setattr(pd,'jitter',lambda x:x)
 calls=[]
 async def generate(key,conversation=False):
  calls.append(key)
  if len(calls)==1:raise ValueError('网关不可用')
  return {'id':'plan','reply':'已更新'}
 m.generate_definition_plan=generate
 req=await s.submit(t['id'],{'reviewed':True,'message':'先回复问题'});await finish(s)
 assert not [x for x in AttentionStore(m.db).reconcile([],[c]) if x['kind']=='planning']
 clock[0]=2000;s.resume_due();await finish(s)
 assert m.db.get('planning_request',req['id'])['status']=='succeeded'
 assert len(s.definition(t['id'])['planning_context']['messages'])==2  # 重试不重复写入规划对话


async def test_planning_failure_before_the_model_call_still_needs_admin_at_once(env,monkeypatch):
 # 不是模型调用失败（例如还有消息在等回执）不自动重试，照旧直接生成待办。
 m,s,c,p,t=env
 c=m.cases.load(c['id']);c['candidates'][p['id']]['outbox']=[{'id':'x','status':'sending'}];m.cases.save(c)
 async def sleep(*a):pass
 import cloakup.planning_dialogue as pd
 monkeypatch.setattr(pd.asyncio,'sleep',sleep)
 async def generate(*a,**kw):raise AssertionError('不应调用模型')
 m.generate_definition_plan=generate
 req=await s.submit(t['id'],{'reviewed':True,'message':'先回复问题'});await finish(s)
 r=m.db.get('planning_request',req['id'])
 assert r['status']=='failed' and not r.get('retry_at') and [x for x in AttentionStore(m.db).reconcile([],[c]) if x['kind']=='planning']
