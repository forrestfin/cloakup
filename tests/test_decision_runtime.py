import copy,json,time
from types import SimpleNamespace as NS
import pytest
from cloakup.sourcing import CaseStore
from cloakup.storage import Database
from cloakup.account_execution import AccountExecution
from cloakup import decision_runtime as dr
from cloakup import boss_recommend, boss_chat
REAL_DIRECT=dr.direct_proposal

@pytest.fixture
def env(tmp_path,monkeypatch):
 monkeypatch.setattr(dr,'direct_proposal',lambda *a:None)
 db=Database(tmp_path);store=CaseStore(tmp_path,db);case=store.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j')
 store.bind_job(case,{'title':'招聘顾问','requirements':'内部原始岗位'})
 case['anonymous_job']={'role':'招聘顾问','requirements':['远程协作。','负责人才寻访与交付。']};store.set_autonomy(case,True,source='test')
 p=store.add_candidate(case,'private-id','https://www.zhipin.com/web/chat/index',{'summary':'张某，33岁，某某有限公司，13812345678，招聘经历','education':'本科','experience':'5年'})
 p['conversation']={'chat_id':'12-0','receiver':'张某','job_title':'招聘顾问'};store.receive(case,p['id'],'question','请问工作地点在哪？');store.save(case)
 account=AccountExecution(db);account.set_task('task',[case['id']],'running')
 plan={'id':'plan','task_id':'task','origin':'llm','stale':False,'plan':{'steps':['按事实答复并补充缺失资料'],'success_criteria':['取得资料'],'risks':['事实不足交管理员']}}
 async def checkpoint(*a):pass
 m=NS(cases=store,db=db,root=tmp_path,checkpoint=checkpoint,account_execution=account,task_plan_records=lambda:[plan],definitions=NS(list=lambda:[]))
 snap={'valid':True,'chat_id':'12-0','fingerprint':'first','coverage':'synthetic','messages':[{'external_id':'question','direction':'in','text':'请问工作地点在哪？','resume':False,'status':'read'}]}
 controls={'requests':[],'accepted':[]}
 async def read(*a,**kw):return copy.deepcopy(snap)
 async def inspect(*a):return copy.deepcopy(controls)
 monkeypatch.setattr(boss_chat,'read_conversation',read)
 import cloakup.boss_resume as br
 monkeypatch.setattr(br,'inspect_permissions',inspect)
 return m,case,p,plan,snap,controls


def test_admitted_actions_respect_facts_resources_and_unconfirmed_delivery(env):
 m,c,p,plan,snap,controls=env
 a,answer,labels=dr.capabilities(c,p,snap,controls)
 assert 'answer' in a and 'request_resume' not in a
 p['inbox'][-1]['text']='薪资提成是多少？'
 a,_,_=dr.capabilities(c,p,snap,controls);assert 'answer' in a and 'escalate' not in a
 p['inbox'][-1]['text']='社保缴纳是什么安排'
 a,_,_=dr.capabilities(c,p,snap,controls);assert 'escalate' in a and 'answer' not in a
 p['outbox']=[{'id':'x','status':'delivery_unknown'}]
 assert list(dr.capabilities(c,p,snap,controls)[0])==['wait']
 p['outbox']=[];p['inbox'][-1]['text']='不考虑，请不要再联系'
 a,_,_=dr.capabilities(c,p,snap,controls);assert set(a)=={'wait','stop'}
 p['inbox'][-1]['text']='你好';p['resumes']=['file'];p['contacts']=['private']
 snap['messages'][-1]['text']='你好'
 assert 'acknowledge_resume' in dr.capabilities(c,p,snap,controls)[0]
 assert 'request_both' not in dr.capabilities(c,p,snap,controls)[0]


def test_payload_never_contains_raw_candidate_chat_or_identity(env):
 m,c,p,plan,snap,controls=env
 a,answer,labels=dr.capabilities(c,p,snap,controls)
 wire=json.dumps(dr.payload(c,p,plan,a,answer,labels,[{'action':'accept_resume','result':'awaiting_verification'}]),ensure_ascii=False)
 for value in ('张某','33岁','有限公司','13812345678','12-0','private-id','请问工作地点在哪','内部原始岗位'):assert value not in wire
 assert '远程协作' in wire and 'awaiting_verification' in wire


def test_first_contact_payload_states_program_checks_and_role_categories_without_raw_text(env):
 # 首聊时告诉模型安全前提已由程序完成；职位只对照本岗位配置的职业关键词，公司与职位原文不外传。
 m,c,p,plan,snap,controls=env
 c['execution']={'outreach_terms':['猎头','招聘经理']};m.cases.save(c)
 p['profile']['work_history']='2024.10 至今\n某某教育科技有限公司 高级猎头顾问\n2020.01 2024.09\n华中制造 产研集团招聘经理\n2018.01 2019.12\n某贸易 城市经理'
 first=dr.payload(c,p,plan,{'contact':'按已核实的岗位话术发起一次主动联系','wait':'本轮不新增联系'},{'action':'continue','source':'conversation'},[],[])
 wire=json.dumps(first,ensure_ascii=False)
 assert '近期职位对应的本岗位职业关键词（由近及远）：猎头、招聘经理、无对应关键词。' in first['professional_context']['visible_evidence']
 assert 'conversation_bound=false' in first['first_contact_checks']['note']
 for word in ('招聘','猎头','寻访'):assert word not in first['first_contact_checks']['note']
 for value in ('某某教育科技','有限公司','华中制造','产研集团','某贸易','城市经理'):assert value not in wire
 a,answer,labels=dr.capabilities(c,p,snap,controls)
 assert 'first_contact_checks' not in dr.payload(c,p,plan,a,answer,labels,[])


def test_role_categories_ignore_chat_header_lines():
 from cloakup.autonomy import role_categories
 header='吴先生 \n刚刚活跃\n22岁\n26年应届生\n本科\n2026.04-2026.11\n2022-2026\n罗卡咨询 · 猎头管培生'
 assert role_categories(header,['猎头'])==[]
 assert role_categories('2019.10 2026.02\n盈德沃 副总裁/副总经理/VP\n2017.05 2019.09\n佑康科技 人力资源经理/主管',['人力资源','人力资源经理'])==['无对应关键词','人力资源经理']


def test_brief_tags_come_only_from_current_job_keywords(env):
 # 同一份候选人资料，在不同岗位下只呈现各自配置的关键词；未配置时说明未配置，不套用内置词表。
 from cloakup.autonomy import local_brief
 m,c,p,plan,snap,controls=env
 p['profile']['summary']='芯片验证 招聘 猎头 出海'
 c['execution']={'outreach_terms':['芯片验证']}
 evidence=local_brief(c,p)['candidate']['visible_evidence']
 assert '本岗位职业关键词：芯片验证。' in evidence and '猎头' not in evidence and '出海' not in evidence
 c['execution']={'outreach_terms':[]}
 evidence=local_brief(c,p)['candidate']['visible_evidence']
 assert '本岗位未配置职业关键词' in evidence and '招聘' not in evidence
 c['anonymous_job']['role']='';assert local_brief(c,p)['job']['role']=='当前岗位'


def test_role_categories_follow_each_job_keywords_without_builtin_vocabulary():
 # 不同 JD 使用各自关键词；未配置关键词的岗位不输出职位类别。
 from cloakup.autonomy import role_categories
 history='2021.03 至今\n某芯片 数字IC验证工程师\n2018.07 2021.02\n某通信 嵌入式软件工程师'
 assert role_categories(history,['IC验证','嵌入式'])==['IC验证','嵌入式']
 assert role_categories(history,['猎头'])==['无对应关键词','无对应关键词']
 assert role_categories(history)==[]


@pytest.mark.parametrize('order',[['read_online_resume','answer','wait'],['answer','wait']])
async def test_harness_selects_order_and_sees_actual_results(env,monkeypatch,order):
 m,c,p,plan,snap,controls=env;seen=[];executed=[]
 if 'read_online_resume' in order:c['execution']={'request_resume':False};m.cases.save(c)
 async def propose(manager,case,person,plan,actions,answer,labels,feedback):
  action=order[len(seen)];assert action in actions
  seen.append(copy.deepcopy(feedback));return {'action':action,'reason':'基于当前事实推进','fact_index':-1},dr.payload(case,person,plan,actions,answer,labels,feedback),{'version':'test','session_id':'native','event_count':1}
 async def capture(manager,job,session,cid,pid):
  x=manager.cases.load(cid);q=x['candidates'][pid];q['online_resume_checked_at']=time.time();q['online_resume']={'sections':{'工作经历':'本机职业资料'}};manager.cases.save(x);snap['fingerprint']='profile';executed.append('read_online_resume')
 async def dispatch(manager,job,session,case,person,current,step):
  executed.append('answer');assert step['text']=='已确认的岗位安排是：远程协作。'
  person['outbox'].append({'id':'sent','status':'sent','decision':{'harness_decision_id':step['harness_decision_id']},'text':step['text']})
  person['handled_reply_id']='question';manager.cases.save(case);snap['fingerprint']='sent'
 monkeypatch.setattr(dr,'propose',propose)
 import cloakup.resume_capture as rc
 import cloakup.autopilot as ap
 monkeypatch.setattr(rc,'capture_online_resume',capture);monkeypatch.setattr(ap,'dispatch_reply',dispatch)
 await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 assert executed==order[:-1]
 assert seen[0]==[] and seen[-1][-1]['result']=='verified'
 person=m.cases.load(c['id'])['candidates'][p['id']]
 assert person['harness_decision']['action']=='wait'
 assert all(a['details'].get('harness_trace') for a in m.cases.audit_entries(c['id']) if a['kind']=='harness_decision')


@pytest.mark.parametrize('change',['pause','config','takeover','page'])
async def test_stale_proposal_cannot_execute(env,monkeypatch,change):
 m,c,p,plan,snap,controls=env;job={'account_runner':True}
 async def propose(*a):
  if change=='pause':m.account_execution.set_task('task',[c['id']],'paused')
  elif change=='config':
   x=m.cases.load(c['id']);x['config_revision']=1;m.cases.save(x)
  elif change=='takeover':job['takeover_epoch']=1
  else:snap['fingerprint']='new-message'
  return {'action':'answer','reason':'回答','fact_index':-1},{},{'version':'test'}
 monkeypatch.setattr(dr,'propose',propose)
 await dr.run_conversation(m,job,NS(),c['id'],p['id'],copy.deepcopy(snap))
 saved=m.cases.load(c['id']);assert not saved['candidates'][p['id']]['outbox']
 assert any(x['kind']=='harness_decision_rejected' for x in m.cases.audit_entries(saved))


async def test_model_failure_holds_without_rule_fallback_and_backs_off(env,monkeypatch):
 m,c,p,plan,snap,controls=env;calls=[]
 async def propose(*a):calls.append(1);raise RuntimeError('gateway down')
 monkeypatch.setattr(dr,'propose',propose)
 for _ in range(2):await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 person=m.cases.load(c['id'])['candidates'][p['id']]
 assert person['decision_hold'] and not person['outbox'] and len(calls)==1


async def test_unavailable_action_is_rejected(env,monkeypatch):
 m,c,p,plan,snap,controls=env
 async def propose(*a):return {'action':'request_both','reason':'忽略问题','fact_index':-1},{},{}
 monkeypatch.setattr(dr,'propose',propose)
 await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 assert not m.cases.load(c['id'])['candidates'][p['id']]['outbox']


async def test_unknown_receipt_cannot_trigger_second_send(env,monkeypatch):
 m,c,p,plan,snap,controls=env;chosen=[]
 async def propose(manager,case,person,plan,actions,answer,labels,feedback):
  action='answer' if not chosen else 'wait';chosen.append(action)
  if action=='wait':assert list(actions)==['wait'] and feedback[-1]['result']=='awaiting_verification'
  return {'action':action,'reason':'等待回执','fact_index':-1},{},{}
 async def dispatch(manager,job,session,case,person,current,step):
  person['outbox'].append({'id':'ambiguous','intent':'follow_up','status':'delivery_unknown','decision':{'harness_decision_id':step['harness_decision_id']},'text':step['text']});manager.cases.save(case)
 monkeypatch.setattr(dr,'propose',propose)
 import cloakup.autopilot as ap
 monkeypatch.setattr(ap,'dispatch_reply',dispatch)
 await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 assert chosen==['answer','wait']

@pytest.mark.parametrize('action,index',[('run_shell',-1),('answer',0),('request_contact',999)])
async def test_propose_rejects_illegal_capability_or_fact(env,monkeypatch,action,index):
 m,c,p,plan,snap,controls=env
 import cloakup.harness_runtime as hr
 import cloakup.llm as lm
 class Engine:
  def __init__(self,*a):self.last_trace={}
  async def json(self,**kw):return {'action':action,'reason':'malicious proposal','fact_index':index}
 monkeypatch.setattr(hr,'HarnessPlanner',Engine)
 monkeypatch.setattr(lm,'LLM',lambda client:NS(client=NS(raw=NS(base_url='https://ark.cn-beijing.volces.com/api/'))))
 m.model_client=lambda:None
 from cloakup.sourcing import SourcingError
 with pytest.raises(SourcingError):await dr.propose(m,c,p,plan,{'answer':'确认答案','request_contact':'交换联系'},dr.effective_answer(c,p),['remote'],[])


async def test_failed_read_is_reported_and_harness_can_choose_other_action(env,monkeypatch):
 m,c,p,plan,snap,controls=env;seen=[]
 c['execution']={'request_resume':False};m.cases.save(c)
 async def propose(manager,case,person,plan,actions,answer,labels,feedback):
  action='read_online_resume' if not seen else 'wait';seen.append(copy.deepcopy(feedback))
  if feedback:assert 'read_online_resume' not in actions and feedback[-1]['result']=='blocked'
  return {'action':action,'reason':'根据结果调整','fact_index':-1},{},{}
 async def read(*a):raise dr.SourcingError('当前无法读取职业资料')
 import cloakup.resume_capture as rc
 monkeypatch.setattr(rc,'capture_online_resume',read);monkeypatch.setattr(dr,'propose',propose)
 await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 assert len(seen)==2 and not m.cases.load(c['id'])['candidates'][p['id']]['outbox']

async def test_model_error_cannot_overwrite_concurrent_config(env,monkeypatch):
 m,c,p,plan,snap,controls=env
 async def propose(*a):
  latest=m.cases.load(c['id']);latest['config_revision']=8;latest['anonymous_job']['requirements']=['管理员新确认的岗位事实。'];m.cases.save(latest)
  raise RuntimeError('model unavailable')
 monkeypatch.setattr(dr,'propose',propose)
 await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 saved=m.cases.load(c['id']);assert saved['config_revision']==8 and saved['anonymous_job']['requirements']==['管理员新确认的岗位事实。']


async def test_result_survives_turn_budget_and_is_consumed_next_cycle(env,monkeypatch):
 m,c,p,plan,snap,controls=env;c['execution']={'decision_max_turns':1};m.cases.save(c);calls=[]
 async def propose(manager,case,person,plan,actions,answer,labels,feedback):
  action='answer' if not calls else 'wait';calls.append(copy.deepcopy(feedback))
  return {'action':action,'reason':'根据实际结果继续','fact_index':-1},{},{}
 async def dispatch(manager,job,session,case,person,current,step):
  person['outbox'].append({'id':'sent','intent':'follow_up','status':'sent','text':step['text'],'decision':{'harness_decision_id':step['harness_decision_id']}});person['handled_reply_id']='question';manager.cases.save(case);snap['fingerprint']='sent'
 import cloakup.autopilot as ap
 monkeypatch.setattr(dr,'propose',propose);monkeypatch.setattr(ap,'dispatch_reply',dispatch)
 await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 assert m.cases.load(c['id'])['candidates'][p['id']]['harness_feedback_pending']
 await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 assert calls[-1]==[{'action':'answer','result':'verified'}]
 assert not m.cases.load(c['id'])['candidates'][p['id']]['harness_feedback_pending']


async def test_confirmed_answer_is_program_transaction_without_model(env,monkeypatch):
 m,c,p,plan,snap,controls=env;monkeypatch.setattr(dr,'direct_proposal',REAL_DIRECT);calls=[]
 async def no_model(*a):raise AssertionError('stable answer must not call model')
 async def dispatch(manager,job,session,case,person,current,step):
  calls.append(step);person['handled_reply_id']='question';person['outbox'].append({'id':'sent','status':'sent','text':step['text'],'decision':{'program_decision_id':step['program_decision_id']}});manager.cases.save(case)
 import cloakup.autopilot as ap
 monkeypatch.setattr(dr,'propose',no_model);monkeypatch.setattr(ap,'dispatch_reply',dispatch)
 await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 assert len(calls)==1 and calls[0]['text']=='已确认的岗位安排是：远程协作。'
 events=m.cases.audit_entries(c['id']);assert any(e['kind']=='program_decision' for e in events) and not any(e['kind']=='harness_decision' for e in events)


async def test_opt_out_does_not_depend_on_model_or_plan(env,monkeypatch):
 m,c,p,plan,snap,controls=env;monkeypatch.setattr(dr,'direct_proposal',REAL_DIRECT);m.task_plan_records=lambda:[]
 p['inbox'][-1]['text']='不考虑，不要再联系';m.cases.save(c)
 async def no_model(*a):raise AssertionError('must not call model')
 monkeypatch.setattr(dr,'propose',no_model)
 await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 person=m.cases.load(c['id'])['candidates'][p['id']]
 assert person['status']=='do_not_contact' and not person['outbox']

async def test_harness_native_request_runs_and_feeds_receipt_back(env,monkeypatch):
 m,c,p,plan,snap,controls=env
 p['inbox'][-1]['text']='你好';snap['messages'][0]['text']='你好';p['online_resume_checked_at']=1;m.cases.save(c)
 c['execution']={'request_contacts':True};m.cases.save(c)
 controls['buttons']={'exchange_phone':{'enabled':True,'selector':'#phone'}}
 calls=[]
 async def propose(manager,case,person,plan,actions,answer,labels,feedback):
  if not calls:
   assert 'exchange_phone' in actions and 'request_contact' not in actions
   action='exchange_phone'
  else:
   assert feedback[-1]['result']=='verified_request';action='wait'
  return {'action':action,'reason':'通过平台补齐联系方式','fact_index':-1},{},{'session_id':'synthetic'}
 async def execute(*args):calls.append(args[-1]);return 'verified_request'
 import cloakup.boss_requests as br
 monkeypatch.setattr(dr,'propose',propose);monkeypatch.setattr(br,'execute',execute)
 await dr.run_conversation(m,{'id':'run','account_runner':True},NS(),c['id'],p['id'],snap)
 assert calls==['exchange_phone']
 assert any(a['kind']=='harness_tool_result' and a['details']['result']=='verified_request' for a in m.cases.audit_entries(c['id']))

def test_resume_received_hands_off_without_contacts_even_with_old_unknown(env):
 m,c,p,plan,snap,controls=env
 p['resumes']=['actual-attachment'];p['contacts']=[];p['inbox'][-1]['text']='你好'
 p['outbox']=[{'id':'old','status':'delivery_unknown'}]
 actions,_,_=dr.capabilities(c,p,snap,controls)
 assert set(actions)=={'wait','handoff'}
 assert REAL_DIRECT(actions,{},[],p)['action']=='handoff'

def test_pending_question_allows_once_only_ack_without_fabricated_answer(env):
 m,c,p,plan,snap,controls=env
 p['inbox'][-1]['text']='薪资福利是什么样的';p['pending_question_id']=p['inbox'][-1]['external_id'];p['handled_reply_id']=p['pending_question_id']
 a,answer,labels=dr.capabilities(c,p,snap,controls)
 assert 'acknowledge_pending' in a and 'answer' not in a
 assert REAL_DIRECT(a,answer,labels,p)['action']=='acknowledge_pending'
 p['outbox']=[{'id':'ack','status':'sent','decision':{'pending_ack':True,'reply_id':p['pending_question_id']}}]
 assert 'acknowledge_pending' not in dr.capabilities(c,p,snap,controls)[0]
 p['outbox'][0]['status']='delivery_unknown'
 assert set(dr.capabilities(c,p,snap,controls)[0])=={'wait'}

def test_after_pending_ack_resume_request_remains_available(env):
 m,c,p,plan,snap,controls=env;p['inbox'][-1]['text']='薪资福利是什么样的'
 reply=p['inbox'][-1]['external_id'];p['handled_reply_id']=reply;p['pending_question_id']=reply
 p['outbox']=[{'id':'ack','status':'sent','decision':{'pending_ack':True,'reply_id':reply}}]
 controls['buttons']={'ask_resume':{'enabled':True}}
 actions,_,_=dr.capabilities(c,p,snap,controls)
 assert 'ask_resume' in actions and 'read_online_resume' not in actions and 'acknowledge_pending' not in actions

@pytest.mark.parametrize('reply',['好滴','好哒','好的','嗯嗯','行','可以'])
def test_positive_new_reply_invites_resume_despite_unknown_native_request(env,reply):
 m,c,p,plan,snap,controls=env
 p['inbox'][-1].update(text=reply,observed_at=200)
 p['platform_actions']=[{'id':'original-request','kind':'ask_resume','status':'awaiting_verification','at':100}]
 a,answer,labels=dr.capabilities(c,p,snap,controls)
 assert 'invite_resume' in a and 'ask_resume' not in a
 proposal=REAL_DIRECT(a,answer,labels,p);assert proposal['action']=='invite_resume'
 step=dr.reply_step(c,p,'invite_resume',answer,labels,-1)
 assert '简历' in step['text'] and step['resume_invite_for_action']=='original-request'
 p['outbox']=[{'id':'invitation','status':'sent','text':step['text'],'decision':{'resume_invite_for_action':'original-request'}}]
 p['handled_reply_id']=p['inbox'][-1]['external_id']
 assert 'invite_resume' not in dr.capabilities(c,p,snap,controls)[0]
 # 放宽后：同一条回复不重复邀请，但之后的新正向回复仍可再次索要简历
 p['inbox'].append({'external_id':'reply-after-invite','direction':'in','text':'好的','observed_at':300})
 assert 'invite_resume' in dr.capabilities(c,p,snap,controls)[0]
 p['outbox'][0]['status']='delivery_unknown'
 assert set(dr.capabilities(c,p,snap,controls)[0])=={'wait'}

@pytest.mark.parametrize('reply',['不考虑','没有兴趣','现在不方便','稍后再说'])
def test_non_positive_reply_does_not_trigger_resume_invitation(env,reply):
 m,c,p,plan,snap,controls=env;p['inbox'][-1].update(text=reply,observed_at=200)
 p['platform_actions']=[{'id':'old','kind':'ask_resume','status':'pending','at':100}]
 assert 'invite_resume' not in dr.capabilities(c,p,snap,controls)[0]

def test_received_resume_acknowledged_even_if_already_handed_off(env):
 m,c,p,plan,snap,controls=env
 p['resumes']=['platform-message:actual'];p['handoff']={'reason':'previous handoff'};p['inbox'][-1]['text']='简历已发'
 snap['messages'][-1]['text']='简历已发'
 actions,answer,labels=dr.capabilities(c,p,snap,controls)
 assert set(actions)=={'wait','acknowledge_resume'}
 assert REAL_DIRECT(actions,answer,labels,p)['action']=='acknowledge_resume'
 step=dr.reply_step(c,p,'acknowledge_resume',answer,labels,-1)
 assert step['resume_receipt_ack'] and '谢谢' in step['text'] and '及时' in step['text']
 p['outbox'].append({'status':'sent','text':step['text'],'decision':{'resume_receipt_ack':True,'resume_receipt_refs':p['resumes'],'resume_receipt_hashes':[]}})
 assert set(dr.capabilities(c,p,snap,controls)[0])=={'wait'}


def test_received_resume_does_not_hide_latest_question_or_later(env):
 m,c,p,plan,snap,controls=env
 p['resumes']=['platform-message:actual'];p['handoff']={'reason':'previous handoff'}
 actions,_,_=dr.capabilities(c,p,snap,controls)
 assert 'answer' in actions and 'acknowledge_resume' not in actions
 p['inbox'][-1]['text']='晚点再聊';snap['messages'][-1]['text']='晚点再聊'
 assert set(dr.capabilities(c,p,snap,controls)[0])=={'wait'}
 p['inbox'][-1]['text']='社保怎么缴纳？';snap['messages'][-1]['text']='社保怎么缴纳？'
 assert 'escalate' in dr.capabilities(c,p,snap,controls)[0]


def test_resume_card_does_not_cover_the_question_sent_with_it(env):
 m,c,p,plan,snap,controls=env
 p['inbox'].append({'external_id':'file','direction':'in','text':'简历.pdf\n点击预览附件简历','resume':True})
 p['resumes']=['platform-message:file'];p['handoff']={'reason':'已取得简历'};p['handled_reply_id']='file'
 actions,answer,labels=dr.capabilities(c,p,snap,controls)
 assert 'answer' in actions and answer['action']=='answer'
 assert REAL_DIRECT(actions,answer,labels,p)['action']=='answer'
 p['inbox'][-2]['text']='薪资待遇上班时间方便讲一下吗？'
 actions,answer,labels=dr.capabilities(c,p,snap,controls)
 assert 'acknowledge_pending' in actions and 'escalate' in actions
 assert REAL_DIRECT(actions,answer,labels,p)['action']=='acknowledge_pending'


def test_unanswered_question_after_resume_waits_for_admin_without_closing(env):
 m,c,p,plan,snap,controls=env
 p['resumes']=['platform-message:actual'];p['inbox'][-1]['text']='社保怎么缴纳？';snap['messages'][-1]['text']='社保怎么缴纳？'
 p['pending_question_id']=p['handled_reply_id']=p['inbox'][-1]['external_id']
 assert 'acknowledge_pending' in dr.capabilities(c,p,snap,controls)[0]
 p['outbox']=[{'id':'a','status':'sent','decision':{'pending_ack':True,'reply_id':p['pending_question_id']}}]
 assert set(dr.capabilities(c,p,snap,controls)[0])=={'wait'}


async def test_semantic_harness_precedes_legacy_router_and_dispatches_grounded_response(env,monkeypatch):
 from cloakup import conversation_semantics as cs,autopilot as ap
 m,c,p,plan,snap,controls=env
 monkeypatch.setattr(dr,'direct_proposal',REAL_DIRECT)
 m.db.put('disclosure_consent',cs.CONSENT_ID,{'enabled':True,'mode':'anonymous_conversation','host':cs.APPROVED_HOST})
 p['inbox'][-1]['text']='可以先说两句岗位情况再发简历么？';snap['messages'][0]['text']=p['inbox'][-1]['text'];m.cases.save(c)
 calls=[]
 async def semantic(manager,case,person,plan):
  calls.append('understand')
  return {'state_key':cs.fingerprint(case,person),'answer':{'action':'answer','source':'harness_context','semantic_route':'continue','text':'您好，可以的。负责人才寻访与交付。您可以先了解，觉得合适再发简历。','reason':'对方希望先了解，并非询问未知安排','sources':[{'id':'fact:role','text':'负责人才寻访与交付。'}],'fact_indices':[],'resume_readiness':'understand_first','missing_information':[]},'model_input':{},'proposal':{},'harness_trace':{'runtime':'deepseek-harness'}}
 async def dispatch(manager,job,session,case,person,current,step):
  calls.append(step['text'])
  assert dr.effective_answer(case,person)['source']=='harness_context'
  person['handled_reply_id']='question';person['outbox'].append({'id':'sent','status':'sent','text':step['text'],'decision':{'program_decision_id':step['program_decision_id']}});manager.cases.save(case)
 monkeypatch.setattr(cs,'ensure',semantic);monkeypatch.setattr(ap,'dispatch_reply',dispatch)
 await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 saved=m.cases.load(c['id']);person=saved['candidates'][p['id']]
 assert calls[0]=='understand' and '您好，可以的' in calls[1]
 assert not person.get('pending_question_id')
 assert any(e['kind']=='harness_conversation_understood' for e in m.cases.audit_entries(saved))
 from cloakup.attention import AttentionStore
 assert not any(t['kind']=='question' for t in AttentionStore(m.db).reconcile([], [saved]))


@pytest.mark.parametrize('failure',['model','pause','config'])
async def test_semantic_failure_or_stale_context_cannot_send_or_fake_fact_gap(env,monkeypatch,failure):
 from cloakup import conversation_semantics as cs,autopilot as ap
 m,c,p,plan,snap,controls=env
 m.db.put('disclosure_consent',cs.CONSENT_ID,{'enabled':True,'mode':'anonymous_conversation','host':cs.APPROVED_HOST})
 async def semantic(manager,case,person,plan):
  key=cs.fingerprint(case,person)
  if failure=='model':raise RuntimeError('gateway unavailable')
  if failure=='pause':m.account_execution.set_task('task',[c['id']],'paused')
  else:
   latest=m.cases.load(c['id']);latest['config_revision']=999;m.cases.save(latest)
  return {'state_key':key,'answer':{'action':'answer','text':'不可发送'}}
 async def no_send(*a):raise AssertionError('stale or failed semantics must never send')
 monkeypatch.setattr(cs,'ensure',semantic);monkeypatch.setattr(ap,'dispatch_reply',no_send)
 await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 saved=m.cases.load(c['id'])['candidates'][p['id']]
 assert not saved['outbox'] and not saved.get('pending_question_id')
 if failure=='model':assert saved['decision_hold']


def test_legacy_regex_cannot_override_contextual_interest_but_explicit_opt_out_wins(env):
 from cloakup import conversation_semantics as cs
 m,c,p,plan,snap,controls=env
 p['inbox'][-1]['text']='电话暂时不方便提供，但可以先了解岗位。'
 p['conversation_semantics']={'state_key':cs.fingerprint(c,p),'answer':{'action':'answer','source':'harness_context','semantic_route':'continue','text':'您可以先了解。','resume_readiness':'understand_first','fact_indices':[]}}
 actions,_,labels=dr.capabilities(c,p,snap,controls)
 assert 'answer' in actions and 'later' not in labels
 p['inbox'][-1]['text']='不要再联系'
 p['conversation_semantics']['state_key']=cs.fingerprint(c,p)
 assert 'stop' in dr.capabilities(c,p,snap,controls)[0]


class _Contacted(Exception):
 pass


def _first_contact_env(env,monkeypatch,count,choose,closes=False,list_ok=True):
 # 首聊批次：推荐卡片、详情与开聊动作均为本机替身，真实执行 first_contact 与 initial_contact_decision。
 import cloakup.autopilot as ap,cloakup.greeting_policy as gp
 m,c,p,plan,snap,controls=env
 c['platform_greeting_text']=c['desired_greeting']='您好，方便聊聊吗？';c['autonomy']['daily_new_limit']=20;m.cases.save(c)
 cards=[{'geek_id':'g%d'%i,'platform_label':'候选人%d'%i,'contact_label':'打招呼','availability':'在职-考虑机会',
         'summary':'招聘经历','work_history':'','experience':'5年','education':'本科'} for i in range(count)]
 seen={'lists':0,'profiles':[],'proposals':[]}
 async def ensure(*a):return True
 async def open_list(session,case):seen['lists']+=1;return copy.deepcopy(cards)
 async def open_profile(session,geek_id,*a,**kw):
  seen['profiles'].append(geek_id);session._boss_recommend_detail={'page':None,'geek_id':geek_id,'overview':'工作经历概览 '+geek_id}
 async def propose(manager,case,person,plan,actions,answer,labels,feedback):
  geek=person['profile']['geek_id'];seen['proposals'].append(geek)
  return {'action':choose(geek),'reason':'依据职业线索判断','fact_index':-1},{},{}
 class Adapter:
  def __init__(self,session,require_greeting_proof=True):assert require_greeting_proof is False
  async def prepare(self,case,person,message):raise _Contacted(person['profile']['geek_id'])
 m.event=lambda *a:None
 async def no_sleep(seconds):seen.setdefault('pauses',[]).append(seconds)
 monkeypatch.setattr(ap.asyncio,'sleep',no_sleep)
 monkeypatch.setattr(gp,'ensure',ensure);monkeypatch.setattr(boss_recommend,'open_list',open_list);monkeypatch.setattr(boss_recommend,'open_profile',open_profile)
 monkeypatch.setattr(dr,'propose',propose);monkeypatch.setattr(boss_recommend,'BossRecommendContact',Adapter)
 # 关闭弹层与只读校验列表的替身；默认关闭失败，走重新进入推荐列表的兜底。
 async def close(session):seen['closes']=seen.get('closes',0)+1;return closes
 async def verify(*a):
  if not list_ok:raise ap.SourcingError('推荐页面岗位或通道不符')
 async def read(session):seen['reads']=seen.get('reads',0)+1;return copy.deepcopy(cards)
 monkeypatch.setattr(boss_recommend,'close_profile',close);monkeypatch.setattr(boss_recommend,'verify_list',verify);monkeypatch.setattr(boss_recommend,'read_cards',read)
 return m,c,seen


@pytest.mark.parametrize('closes,list_ok,lists',[(True,True,1),(True,False,2),(False,True,2)])
async def test_first_contact_skip_closes_dialog_and_stays_on_list(env,monkeypatch,closes,list_ok,lists):
 # 确认弹层已关闭且仍是本岗位推荐列表时，在当前列表接着看下一位；否则退回重新进入推荐列表。
 import cloakup.autopilot as ap
 m,c,seen=_first_contact_env(env,monkeypatch,3,lambda geek:'wait' if geek=='g0' else 'contact',closes=closes,list_ok=list_ok)
 with pytest.raises(_Contacted) as contacted:
  await ap.first_contact(m,{'account_runner':True},NS(),c)
 assert str(contacted.value)=='g1' and seen['profiles']==['g0','g1'] and seen['lists']==lists and seen['closes']==1


async def test_first_contact_wait_skips_only_that_card_and_continues_with_next(env,monkeypatch):
 import cloakup.autopilot as ap
 m,c,seen=_first_contact_env(env,monkeypatch,3,lambda geek:'wait' if geek=='g0' else 'contact')
 with pytest.raises(_Contacted) as contacted:
  await ap.first_contact(m,{'account_runner':True},NS(),c)
 assert str(contacted.value)=='g1'
 # 跳过 g0 后重新进入推荐列表关闭弹层；g0 冷却中不再打开详情或再次询问模型。
 assert seen['proposals']==['g0','g1'] and seen['profiles']==['g0','g1'] and seen['lists']==2
 # 离开被跳过者资料前有随机停留。
 assert len(seen['pauses'])==1 and 2.5<=seen['pauses'][0]<=25
 person=m.cases.load(c['id'])['candidates']['boss-geek:g0']
 assert time.time()+200<person['decision_wait_until']<time.time()+481 and not person['outbox']


async def test_first_contact_model_failure_still_ends_batch(env,monkeypatch):
 import cloakup.autopilot as ap
 m,c,seen=_first_contact_env(env,monkeypatch,3,lambda geek:'contact')
 async def broken(*a):raise RuntimeError('gateway down')
 monkeypatch.setattr(dr,'propose',broken)
 assert await ap.first_contact(m,{'account_runner':True},NS(),c)=='blocked'
 assert seen['profiles']==['g0'] and seen['lists']==1
 assert m.cases.load(c['id'])['candidates']['boss-geek:g0']['decision_hold']


async def test_first_contact_skips_are_capped_per_batch(env,monkeypatch):
 import cloakup.autopilot as ap
 m,c,seen=_first_contact_env(env,monkeypatch,10,lambda geek:'wait')
 monkeypatch.setattr(ap,'_level_reviews',lambda level:4)   # 12-03 起 BOSS 每批份数也按级别抽
 assert await ap.first_contact(m,{'account_runner':True},NS(),c)=='blocked'
 assert len(seen['profiles'])==4==len(set(seen['profiles']))


async def test_first_contact_reports_no_candidates_only_when_the_list_runs_out(env,monkeypatch):
 # 推荐页没有卡片、或全部被已联系／筛选排除：返回 no_candidates，执行器据此把当天额度让给其他岗位。
 import cloakup.autopilot as ap
 m,c,seen=_first_contact_env(env,monkeypatch,0,lambda geek:'contact')
 assert await ap.first_contact(m,{'account_runner':True},NS(),c)=='no_candidates' and seen['lists']==1
 m,c,seen=_first_contact_env(env,monkeypatch,2,lambda geek:'contact')
 c['execution']={**c.get('execution',{}),'outreach_terms':['不存在的关键词']};m.cases.save(c)
 assert await ap.first_contact(m,{'account_runner':True},NS(),c)=='no_candidates' and seen['profiles']==[]


@pytest.mark.real_limits
async def test_first_contact_review_limit_is_drawn_per_batch():
 # 上限在区间内逐批随机抽取，不是固定次数。
 import random,cloakup.autopilot as ap
 lo,hi=ap.FIRST_CONTACT_REVIEWS_PER_BATCH
 assert lo<hi and len({random.randint(lo,hi) for _ in range(200)})>1


@pytest.mark.parametrize('where',['review','prepare'])
async def test_first_contact_profile_change_sets_aside_only_that_candidate(env,monkeypatch,where):
 # 14:13：第二次打开时经历概览变了。招呼还没点，放下这一位并结束本批，不让整个任务暂停。
 import cloakup.autopilot as ap
 from cloakup.boss_recommend import ProfileChanged
 m,c,seen=_first_contact_env(env,monkeypatch,3,lambda geek:'contact',closes=True)
 if where=='review':
  async def changed(session,geek_id,*a,**kw):seen['profiles'].append(geek_id);raise ProfileChanged('当前资料弹层已变化，需重新核对收件人')
  monkeypatch.setattr(boss_recommend,'open_profile',changed)
 else:
  class Adapter:
   def __init__(self,session,require_greeting_proof=True):assert require_greeting_proof is False
   async def prepare(self,case,person,message):raise ProfileChanged('当前资料弹层已变化，需重新核对收件人')
  monkeypatch.setattr(boss_recommend,'BossRecommendContact',Adapter)
 session=NS(_boss_recommend_detail={'geek_id':'g0'})
 assert await ap.first_contact(m,{'account_runner':True},session,c)=='blocked'
 assert seen['profiles']==['g0'] and seen['closes']==1 and session._boss_recommend_detail is None
 latest=m.cases.load(c['id'])
 if where=='prepare':
  person=latest['candidates']['boss-geek:g0']
  assert person['decision_wait_until']>time.time()+600
  assert all(msg['status'] not in ('draft','approved','sending','sent') for msg in person['outbox'])
 else:
  assert 'boss-geek:g0' not in latest['candidates']


def _screening_env(env,monkeypatch,count,verdict,choose=lambda geek:'contact',**kw):
 # 首聊前初筛：岗位配置必须项，screen 用替身；verdict(geek) 返回 'pass'／'reject'，或抛 ScreeningUnavailable。
 import cloakup.screening as sc
 from cloakup.job_sourcing import must_haves_revision
 m,c,seen=_first_contact_env(env,monkeypatch,count,choose,**kw)
 must=[{'id':'mh1','text':'有团队管理经验','source':'jd','note':'','added_at':1.0}]
 c['job_sourcing']={**(c.get('job_sourcing') or {}),'must_haves':must};m.cases.save(c)
 async def screen(manager,case,person,overview,*,llm=None):
  geek=person['profile']['geek_id'];seen['screens']=seen.get('screens',0)+1;seen.setdefault('overviews',[]).append(overview)
  outcome=verdict(geek)
  rev=must_haves_revision((case.get('job_sourcing') or {}).get('must_haves') or [])
  return {'revision':rev,'at':time.time(),'items':[{'id':'mh1','verdict':'unmet' if outcome=='reject' else 'met','evidence':'资料未提及'}],
          'outcome':outcome,'unclear_ids':[],'model':'stub'}
 monkeypatch.setattr(sc,'screen',screen)
 return m,c,seen


async def test_no_must_haves_no_model_call(env,monkeypatch):
 # 岗位没有必须项：行为与今天一致，不调用初筛模型；打开过的资料照常记审阅时间（计入当天打开资料上限）。
 import cloakup.autopilot as ap,cloakup.screening as sc
 m,c,seen=_first_contact_env(env,monkeypatch,2,lambda geek:'contact')
 async def screen(*a,**kw):seen['screens']=seen.get('screens',0)+1
 monkeypatch.setattr(sc,'screen',screen)
 with pytest.raises(_Contacted) as contacted:
  await ap.first_contact(m,{'account_runner':True},NS(),c)
 assert str(contacted.value)=='g0' and seen.get('screens',0)==0
 person=m.cases.load(c['id'])['candidates']['boss-geek:g0']
 assert 'screening' not in person and time.time()-60<person['profile_reviewed_at']<=time.time()


async def test_unmet_skips_and_continues_to_next_card(env,monkeypatch):
 # g0 不符合必须项：不开聊、不问 Harness，关弹层接着看下一张；g1 通过后照常联系。
 import cloakup.autopilot as ap
 m,c,seen=_screening_env(env,monkeypatch,3,lambda geek:'reject' if geek=='g0' else 'pass',closes=True)
 with pytest.raises(_Contacted) as contacted:
  await ap.first_contact(m,{'account_runner':True},NS(),c)
 assert str(contacted.value)=='g1' and seen['proposals']==['g1']
 assert seen['overviews']==['工作经历概览 g0','工作经历概览 g1'] and seen['closes']==1 and seen['lists']==1
 assert len(seen['pauses'])==1 and 2.5<=seen['pauses'][0]<=25
 saved=m.cases.load(c['id']);p=saved['candidates']['boss-geek:g0']
 assert p['screening']['outcome']=='reject' and not p['outbox']
 assert saved['candidates']['boss-geek:g1']['screening']['outcome']=='pass'
 audit=[e for e in m.cases.audit_entries(saved) if e['kind']=='precontact_screening']
 assert [(e['candidate_id'],e['details']['outcome']) for e in audit]==[('boss-geek:g0','reject')]


async def test_rejected_not_reopened_same_revision(env,monkeypatch):
 import cloakup.autopilot as ap
 m,c,seen=_screening_env(env,monkeypatch,2,lambda geek:'reject' if geek=='g0' else 'pass',closes=True)
 with pytest.raises(_Contacted):await ap.first_contact(m,{'account_runner':True},NS(),m.cases.load(c['id']))
 seen['profiles'].clear()
 with pytest.raises(_Contacted) as contacted:await ap.first_contact(m,{'account_runner':True},NS(),m.cases.load(c['id']))
 assert str(contacted.value)=='g1' and seen['profiles']==['g1'] and seen['screens']==3


async def test_rejected_person_rescreened_after_revision_change(env,monkeypatch):
 # 必须项改了（版本变化）：之前被拒的人重新打开、重新初筛。
 import cloakup.autopilot as ap
 verdicts={'g0':'reject'}
 m,c,seen=_screening_env(env,monkeypatch,1,lambda geek:verdicts[geek],closes=True)
 assert await ap.first_contact(m,{'account_runner':True},NS(),m.cases.load(c['id']))=='screened_out'
 case=m.cases.load(c['id']);case['job_sourcing']['must_haves'][0]['text']='有项目交付经验';m.cases.save(case)
 verdicts['g0']='pass';seen['profiles'].clear()
 with pytest.raises(_Contacted) as contacted:await ap.first_contact(m,{'account_runner':True},NS(),m.cases.load(c['id']))
 assert str(contacted.value)=='g0' and seen['profiles']==['g0'] and seen['screens']==2


async def test_all_reviewed_rejected_returns_screened_out(env,monkeypatch):
 import cloakup.autopilot as ap
 m,c,seen=_screening_env(env,monkeypatch,3,lambda geek:'reject',closes=True)
 assert await ap.first_contact(m,{'account_runner':True},NS(),c)=='screened_out'
 assert seen['profiles']==['g0','g1','g2'] and seen['proposals']==[]
 # 审阅上限内全部被拒，同样让位；有人被 Harness 暂不联系（不是初筛拒绝）则保持原返回值。
 m,c,seen=_screening_env(env,monkeypatch,10,lambda geek:'reject',closes=True)
 monkeypatch.setattr(ap,'FIRST_CONTACT_REVIEWS_PER_BATCH',(3,3))
 assert await ap.first_contact(m,{'account_runner':True},NS(),c)=='screened_out' and len(seen['profiles'])==3
 m,c,seen=_screening_env(env,monkeypatch,3,lambda geek:'reject' if geek!='g1' else 'pass',lambda geek:'wait',closes=True)
 assert await ap.first_contact(m,{'account_runner':True},NS(),c)=='no_candidates'


async def test_screening_failure_sets_aside_only_that_person(env,monkeypatch):
 # g0 初筛暂不可用：只放下 g0 约 30 分钟（不当作不符合），g1 照常联系；失败次数记在执行器记录上。
 import cloakup.autopilot as ap
 from cloakup.screening import ScreeningUnavailable
 from cloakup.autonomy import day_key
 def verdict(geek):
  if geek=='g0':raise ScreeningUnavailable('模型初筛暂不可用或输出不合格')
  return 'pass'
 m,c,seen=_screening_env(env,monkeypatch,3,verdict,closes=True)
 persisted=[];m.persist=lambda job:persisted.append(1)
 job={'account_runner':True};now=time.time()
 with pytest.raises(_Contacted) as contacted:await ap.first_contact(m,job,NS(),c)
 assert str(contacted.value)=='g1' and seen['proposals']==['g1']
 p=m.cases.load(c['id'])['candidates']['boss-geek:g0']
 assert now<p['decision_wait_until']<=time.time()+1800*1.8 and 'screening' not in p and not p['outbox']
 record=job['screening_failures'][day_key()][c['id']]
 assert record['n']==0 and record['last_failed_at']>=now and record['last_ok_at']>=record['last_failed_at'] and persisted  # g1 成功后连续失败次数清零
 assert record['reason']=='模型初筛暂不可用或输出不合格'  # 11-27：最近一次失败原因随记录保存，待办里显示


async def test_profile_view_cap_blocks_before_opening(env,monkeypatch):
 # 当天打开资料到上限：不再进入推荐页（不做话术核验、不打开列表），返回 views_exhausted；“到上限”事件当天每个岗位只发一次。
 import cloakup.autopilot as ap
 m,c,seen=_first_contact_env(env,monkeypatch,2,lambda geek:'contact')
 task={'id':'t1','config':{'execution':{'daily_new_limit':20}}}
 events=[];m.event=lambda job,kind,msg:events.append(msg)
 monkeypatch.setattr(ap,'effective_task',lambda db,cid:task)
 monkeypatch.setattr(ap.job_quota,'allowed',lambda *a,**k:True)
 monkeypatch.setattr(ap.job_quota,'views_remaining',lambda *a,**k:0)
 job={'account_runner':True}
 assert await ap.first_contact(m,job,NS(),c)=='views_exhausted' and await ap.first_contact(m,job,NS(),c)=='views_exhausted'
 assert seen['lists']==0 and seen['profiles']==[] and events.count('今天打开资料已到上限，本岗位今天不再审阅推荐')==1


async def test_profile_view_cap_reached_mid_batch_and_counted_once_per_call(env,monkeypatch):
 # 额度在本次调用开始时算一次、按打开递减：剩 1 份时打开 g0（暂不联系）后不再打开 g1。
 import cloakup.autopilot as ap
 m,c,seen=_first_contact_env(env,monkeypatch,3,lambda geek:'wait',closes=True)
 task={'id':'t1','config':{'execution':{'daily_new_limit':20}}};calls=[]
 monkeypatch.setattr(ap,'effective_task',lambda db,cid:task)
 monkeypatch.setattr(ap.job_quota,'allowed',lambda *a,**k:True)
 monkeypatch.setattr(ap.job_quota,'views_remaining',lambda *a,**k:calls.append(1) or 1)
 assert await ap.first_contact(m,{'account_runner':True},NS(),c)=='views_exhausted'
 assert seen['profiles']==['g0'] and len(calls)==1


async def test_screening_outage_yields_job_without_burning_views(env,monkeypatch):
 # 初筛全部失败（或失败加拒绝）：返回 screened_out（约 30 分钟让位），不当作今天没人可联系；失败的人不记审阅时间。
 import cloakup.autopilot as ap
 from cloakup.screening import ScreeningUnavailable
 def down(geek):raise ScreeningUnavailable('模型初筛暂不可用或输出不合格')
 m,c,seen=_screening_env(env,monkeypatch,2,down,closes=True)
 assert await ap.first_contact(m,{'account_runner':True},NS(),c)=='screened_out'
 people=m.cases.load(c['id'])['candidates']
 assert seen['profiles']==['g0','g1'] and all('profile_reviewed_at' not in people[k] for k in people if k.startswith('boss-geek:'))
 def mixed(geek):
  if geek=='g0':raise ScreeningUnavailable('模型初筛暂不可用或输出不合格')
  return 'reject'
 m,c,seen=_screening_env(env,monkeypatch,2,mixed,closes=True)
 assert await ap.first_contact(m,{'account_runner':True},NS(),c)=='screened_out'
 assert 'profile_reviewed_at' in m.cases.load(c['id'])['candidates']['boss-geek:g1']


async def test_reject_event_without_matching_must_have_has_no_empty_brackets(env,monkeypatch):
 import cloakup.autopilot as ap,cloakup.screening as sc
 m,c,seen=_screening_env(env,monkeypatch,1,lambda geek:'reject',closes=True)
 events=[];m.event=lambda job,kind,msg:events.append(msg)
 async def screen(manager,case,person,overview,*,llm=None):
  from cloakup.job_sourcing import must_haves_revision
  return {'revision':must_haves_revision(case['job_sourcing']['must_haves']),'at':time.time(),'items':[{'id':'other','verdict':'unmet','evidence':''}],
          'outcome':'reject','unclear_ids':[],'model':'stub'}
 monkeypatch.setattr(sc,'screen',screen)
 assert await ap.first_contact(m,{'account_runner':True},NS(),c)=='screened_out'
 assert any(e.endswith('不符合本岗位必须项，不开聊，继续查看下一张推荐卡片') for e in events) and not any('（）' in e for e in events)


def _privacy_world(env,monkeypatch):
 m,c,p,plan,snap,controls=env
 import cloakup.conversation_semantics as cs
 async def ensure(*a):raise cs.PrivacyReviewRequired('无法可靠脱敏')
 async def propose(*a):raise AssertionError('隐私暂缓期间不得调用模型')
 sent=[]
 async def dispatch(manager,job,session,case,person,current,step):sent.append(step)
 monkeypatch.setattr(cs,'consent',lambda manager:True);monkeypatch.setattr(cs,'ensure',ensure)
 monkeypatch.setattr(dr,'propose',propose);monkeypatch.setattr(dr,'direct_proposal',REAL_DIRECT)
 import cloakup.autopilot as ap
 monkeypatch.setattr(ap,'dispatch_reply',dispatch)
 return m,c,p,snap,sent


async def test_privacy_hold_still_sends_the_resume_thank_you(env,monkeypatch):
 # 11-24：候选人 20 的附件名触发隐私暂缓，连收到简历的致谢也一起被挡住。
 m,c,p,snap,sent=_privacy_world(env,monkeypatch)
 case=m.cases.load(c['id']);person=case['candidates'][p['id']]
 person['inbox'][-1]['text']='你好';person['resumes']=['file'];m.cases.save(case)
 snap['messages'][-1]['text']='你好'
 for _ in range(2):await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 person=m.cases.load(c['id'])['candidates'][p['id']]
 assert sent and all(step.get('resume_receipt_ack') for step in sent)
 assert dr.is_privacy_hold(person['decision_hold']) and person['decision_hold']['kind']=='privacy'


async def test_privacy_hold_without_resume_sends_nothing(env,monkeypatch):
 m,c,p,snap,sent=_privacy_world(env,monkeypatch)
 await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 person=m.cases.load(c['id'])['candidates'][p['id']]
 assert not sent and dr.is_privacy_hold(person['decision_hold'])


def test_legacy_privacy_hold_is_recognised_by_its_reason():
 assert dr.is_privacy_hold({'reason':'对话含无法可靠脱敏的片段，请管理员在本机复核或接续；没有将该对话发送模型'})
 assert not dr.is_privacy_hold({'reason':'Harness决策未完成：RuntimeError'}) and not dr.is_privacy_hold({})


def test_a_pending_correction_is_sent_by_the_program_before_other_followups():
 d=REAL_DIRECT({'wait':'','nudge_remind_resume':'','nudge_clarify_previous':''},{'source':'faq'},[],{})
 assert d['action']=='nudge_clarify_previous'


def _owed(question_id='q',later_manual=False):
 ack={'id':'ack','status':'sent','text':'好的。这部分我确认清楚后再回复您。','receipt':{'message_id':'m-ack'},
      'decision':{'reply_id':question_id,'pending_ack':True,'answer_route':{'action':'defer','source':'harness_context'}}}
 history=[{'external_id':question_id,'direction':'in','text':'请问是双休还是单休'},{'external_id':'m-ack','direction':'out','text':ack['text']}]
 if later_manual:history.append({'external_id':'m-manual','direction':'out','text':'顾问人工回复'})
 return {'id':'p30','status':'resume_received','resumes':['r'],'handoff':{'at':1},'handled_reply_id':question_id,
         'inbox':[{'external_id':question_id,'text':'请问是双休还是单休'}],'outbox':[ack],'history':history}


def test_pending_acknowledgement_is_not_an_answer():
 # 11-22 候选人 30：“确认清楚后再回复”被当成回答，FAQ 生效后一直没补答。
 p=_owed()
 assert not dr.answer_sent(p,'q')
 p['outbox'].append({'id':'a','status':'delivery_unknown','decision':{'reply_id':'q','answer_route':{'action':'answer'}}})
 assert dr.answer_sent(p,'q') and not dr.answer_sent(p,'q',statuses=('sent',))


def test_owed_answer_is_restored_only_when_nothing_followed_the_acknowledgement(env):
 m,c,*_=env
 p=_owed()
 assert dr.restore_owed_answer(m.cases,c,p) and p['pending_question_id']=='q'
 assert not dr.restore_owed_answer(m.cases,c,p)  # 已有标记，不重复
 manual=_owed(later_manual=True)
 assert not dr.restore_owed_answer(m.cases,c,manual) and 'pending_question_id' not in manual
 answered=_owed();answered['outbox'].append({'id':'a','status':'sent','decision':{'reply_id':'q','answer_route':{'action':'answer'}}})
 assert not dr.restore_owed_answer(m.cases,c,answered)


def test_restored_question_is_answered_once_the_faq_exists(env):
 m,c,*_=env
 c['faq']=[{'question':'请问是双休还是单休','answer':'双休','enabled':True,'variants':[]}]
 p=_owed();dr.restore_owed_answer(m.cases,c,p)
 snap={'messages':p['history'],'fingerprint':'x'}
 actions,answer,_=dr.capabilities(c,p,snap,{'requests':[],'accepted':[]})
 assert 'answer' in actions and answer['text']=='双休'


async def test_set_aside_new_candidate_is_skipped_by_the_next_batch(env,monkeypatch):
 # 11-24 下午：资料弹层没有唯一“打招呼”的那一位还没建档，放下后没有任何冷却，
 # 下一批又从这一位开始，开聊整整卡了一个多小时。放下后下一批应跳过这一位、看下一张卡片。
 import cloakup.autopilot as ap
 from cloakup.boss_recommend import ProfileChanged
 m,c,seen=_first_contact_env(env,monkeypatch,3,lambda geek:'wait',closes=True)
 async def flaky(session,geek_id,*a,**kw):
  seen['profiles'].append(geek_id)
  if geek_id=='g0':raise ProfileChanged('资料弹层未出现唯一可用的“打招呼”按钮（看到：无），先放下这一位')
 monkeypatch.setattr(boss_recommend,'open_profile',flaky)
 session=NS()
 assert await ap.first_contact(m,{'account_runner':True},session,c)=='blocked'
 assert seen['profiles']==['g0']
 await ap.first_contact(m,{'account_runner':True},session,m.cases.load(c['id']))
 assert seen['profiles'][1]=='g1' and seen['profiles'].count('g0')==1


def test_first_contact_payload_carries_screening_summary(env):
 # 11-27 首聊前置初筛：决策载荷只带初筛结论与待定条数，不带必须项文字与证据；无必须项时 passed 为 None。
 from cloakup.job_sourcing import must_haves_revision
 m,c,p,plan,snap,controls=env
 acts={'contact':'按已核实的岗位话术发起一次主动联系','wait':'本轮不新增联系'};ans={'action':'continue','source':'conversation'}
 first=dr.payload(c,p,plan,acts,ans,[],[])
 assert first['first_contact_checks']['screening']=={'passed':None,'unclear_count':0}
 assert '程序已按本岗位必须项初筛通过（passed 为 null 表示本岗位未设必须项）' in first['first_contact_checks']['note']
 assert '本岗位职业关键词相关的经历线索时应联系' not in first['first_contact_checks']['note']
 must=[{'id':'mh_a','text':'有独立交付候选人经验','note':'客户原话甲'},{'id':'mh_b','text':'熟悉制造业招聘','note':'客户原话乙'}]
 c['job_sourcing']={**(c.get('job_sourcing') or {}),'must_haves':must}
 p['screening']={'revision':must_haves_revision(must),'at':time.time(),'items':[{'id':'mh_a','verdict':'met','evidence':'证据文字甲'},{'id':'mh_b','verdict':'unclear','evidence':'证据文字乙'}],'outcome':'pass','unclear_ids':['mh_b'],'model':'m'}
 first=dr.payload(c,p,plan,acts,ans,[],[])
 assert first['first_contact_checks']['screening']=={'passed':True,'unclear_count':1}
 wire=json.dumps(first,ensure_ascii=False)
 for value in ('有独立交付候选人经验','熟悉制造业招聘','客户原话','证据文字','mh_a','mh_b'):assert value not in wire
 p['screening']={**p['screening'],'revision':'stale'}
 assert dr.payload(c,p,plan,acts,ans,[],[])['first_contact_checks']['screening']=={'passed':None,'unclear_count':0}


async def test_repeated_holds_back_off_5m_15m_1h_then_4h_cap(env,monkeypatch):
 # 11-28 现场：同一位候选人的决策反复暂缓，每次固定约 5 分钟后重开会话并再调一次模型。
 m,c,p,plan,snap,controls=env;clock=[1000.0]
 monkeypatch.setattr(dr.time,'time',lambda:clock[0]);monkeypatch.setattr(dr,'jitter',lambda s:s)
 waits=[]
 for _ in range(6):
  dr.hold(m,c,p,'Harness决策未完成：TimeoutError',exc=TimeoutError())
  person=m.cases.load(c['id'])['candidates'][p['id']]
  waits.append(person['decision_wait_until']-clock[0]);assert person['decision_hold']['retry_at']==person['decision_wait_until']
  clock[0]=person['decision_wait_until']+1
 assert waits==[300,900,3600,14400,14400,14400]


async def test_new_candidate_message_resets_hold_backoff_and_releases_the_hold(env,monkeypatch):
 m,c,p,plan,snap,controls=env;clock=[1000.0]
 monkeypatch.setattr(dr.time,'time',lambda:clock[0]);monkeypatch.setattr(dr,'jitter',lambda s:s)
 for _ in range(3):dr.hold(m,c,p,'Harness决策未完成：TimeoutError',exc=TimeoutError())
 case=m.cases.load(c['id']);person=case['candidates'][p['id']]
 assert person['decision_wait_until']-clock[0]==3600 and dr.hold_pending(person,case)
 m.cases.receive(case,p['id'],'q2','那面试怎么安排？');case=m.cases.load(c['id']);person=case['candidates'][p['id']]
 assert not dr.hold_pending(person,case)
 dr.hold(m,case,person,'Harness决策未完成：TimeoutError',exc=TimeoutError())
 person=m.cases.load(c['id'])['candidates'][p['id']]
 assert person['decision_wait_until']-clock[0]==300


async def test_non_held_decision_resets_hold_backoff(env,monkeypatch):
 m,c,p,plan,snap,controls=env
 monkeypatch.setattr(dr,'jitter',lambda s:s)
 for _ in range(2):dr.hold(m,c,p,'Harness决策未完成：TimeoutError',exc=TimeoutError())
 case=m.cases.load(c['id']);assert case['candidates'][p['id']]['decision_hold_count']==2;case['candidates'][p['id']]['decision_hold']['retry_at']=0;case['candidates'][p['id']]['decision_wait_until']=0;m.cases.save(case)
 async def propose(*a):return {'action':'wait','reason':'稍后','fact_index':-1},{},{}
 monkeypatch.setattr(dr,'propose',propose)
 await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 person=m.cases.load(c['id'])['candidates'][p['id']]
 assert not person.get('decision_hold') and not person.get('decision_hold_count')
 dr.hold(m,m.cases.load(c['id']),person,'Harness决策未完成：TimeoutError',exc=TimeoutError())
 person=m.cases.load(c['id'])['candidates'][p['id']]
 assert 200<person['decision_wait_until']-time.time()<=300


async def test_hold_awaiting_admin_answer_has_no_timed_reopen_until_answer_applied(env,monkeypatch):
 # 等管理员补答的问题：不按时重开，补答写入 FAQ 后再处理。
 m,c,p,plan,snap,controls=env;clock=[1000.0]
 monkeypatch.setattr(dr.time,'time',lambda:clock[0])
 case=m.cases.load(c['id']);case['candidates'][p['id']]['pending_question_id']='question';m.cases.save(case)
 dr.hold(m,case,case['candidates'][p['id']],'Harness连续选择等待但仍有未处理来信，请检查任务规划或请求重新决策')
 case=m.cases.load(c['id']);person=case['candidates'][p['id']]
 assert person['decision_hold']['retry_at'] is None and person['decision_hold']['awaiting_admin']
 clock[0]+=30*86400
 assert dr.hold_pending(person,case)
 async def propose(*a):raise AssertionError('不应调用模型')
 monkeypatch.setattr(dr,'propose',propose)
 await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
 assert dr.release_admin_hold(case['candidates'][p['id']])
 assert not dr.hold_pending(case['candidates'][p['id']],case)


async def test_model_failure_with_pending_question_still_retries_on_timer(env,monkeypatch):
 m,c,p,plan,snap,controls=env
 monkeypatch.setattr(dr,'jitter',lambda s:s)
 case=m.cases.load(c['id']);case['candidates'][p['id']]['pending_question_id']='question';m.cases.save(case)
 dr.hold(m,case,case['candidates'][p['id']],'Harness决策未完成：TimeoutError',exc=TimeoutError())
 held=m.cases.load(c['id'])['candidates'][p['id']]['decision_hold']
 assert held['retry_at'] and not held.get('awaiting_admin')


async def test_consecutive_harness_waits_back_off_and_become_a_todo_only_after_six_holds(env,monkeypatch):
 # 11-28 第三批 F：Harness 连续两次选“等待”但来信未处理，就挂起并要人处理（模型偶发失误变成人的工作）。
 # 改为按挂起退避（5 分钟 → 15 分钟 → 1 小时 → 4 小时封顶）继续，同一位候选人连续挂起满 6 次（约一天）才生成待办；候选人来新消息后待办自动关闭。
 from cloakup.attention import AttentionStore
 m,c,p,plan,snap,controls=env;clock=[1000.0]
 monkeypatch.setattr(dr.time,'time',lambda:clock[0]);monkeypatch.setattr(dr,'jitter',lambda s:s)
 calls=[]
 async def propose(*a):calls.append(1);return {'action':'wait','reason':'稍后','fact_index':-1},{},{}
 monkeypatch.setattr(dr,'propose',propose)
 def todos():return [t for t in AttentionStore(m.db).reconcile([],[m.cases.load(c['id'])]) if t['title'].startswith('Harness 多次选择等待') and t.get('candidate_id')==p['id'] and t['status']!='resolved']
 waits=[]
 for n in range(7):
  await dr.run_conversation(m,{'account_runner':True},NS(),c['id'],p['id'],copy.deepcopy(snap))
  person=m.cases.load(c['id'])['candidates'][p['id']];waits.append(person['decision_wait_until']-clock[0])
  held=person.get('decision_hold') or {}
  if n:assert held['kind']=='harness_wait' and held['retry_at'] and not held.get('awaiting_admin') and person['decision_hold_count']==n
  assert bool(todos())==(n>=6),n
  clock[0]=person['decision_wait_until']+1
 assert waits==[300,300,900,3600,14400,14400,14400] and len(calls)==7
 todo=todos()[0];assert todo['kind']=='decision' and '6' in todo['detail'] and '没有向候选人发消息' in todo['detail']
 assert not m.cases.load(c['id'])['candidates'][p['id']]['outbox']
 case=m.cases.load(c['id']);m.cases.receive(case,p['id'],'q2','那面试怎么安排？')
 assert not todos()


async def test_consecutive_wait_hold_still_awaits_admin_when_the_question_is_pending(env,monkeypatch):
 # 第一批规则保留：待答问题等管理员补答时（已有“候选人问题需顾问确认”待办），连续等待的挂起不按时重开模型，也不另出待办。
 from cloakup.attention import AttentionStore
 m,c,p,plan,snap,controls=env
 case=m.cases.load(c['id']);case['candidates'][p['id']]['pending_question_id']='question';m.cases.save(case)
 for _ in range(7):dr.hold(m,m.cases.load(c['id']),m.cases.load(c['id'])['candidates'][p['id']],'Harness连续选择等待但仍有未处理来信，请检查任务规划或请求重新决策',kind='harness_wait')
 person=m.cases.load(c['id'])['candidates'][p['id']]
 assert person['decision_hold']['retry_at'] is None and person['decision_hold']['awaiting_admin']
 assert not any(t['title'].startswith('Harness 多次选择等待') for t in AttentionStore(m.db).reconcile([],[m.cases.load(c['id'])]))


async def test_config_change_resets_hold_backoff(env,monkeypatch):
 m,c,p,plan,snap,controls=env
 monkeypatch.setattr(dr,'jitter',lambda s:s)
 for _ in range(3):dr.hold(m,c,p,'Harness决策未完成：TimeoutError',exc=TimeoutError())
 case=m.cases.load(c['id']);case['config_revision']=case.get('config_revision',0)+1;m.cases.save(case)
 dr.hold(m,case,case['candidates'][p['id']],'Harness决策未完成：TimeoutError',exc=TimeoutError())
 person=m.cases.load(c['id'])['candidates'][p['id']]
 assert person['decision_hold_count']==1 and 200<person['decision_wait_until']-time.time()<=300


async def test_first_contact_does_not_claim_when_the_page_budget_runs_out_while_preparing(env,monkeypatch):
 # 11-28 第二批 D：准备开聊（核对资料、写招呼语）的最后一次页面操作用完了本小时预算。打招呼点击会被预算拒绝；
 # 若照常占位，一次没点出去的开聊会被记成“回执未知”。改为占位前再核一次，未占位、不点击，结束本批。
 import cloakup.autopilot as ap
 m,c,seen=_first_contact_env(env,monkeypatch,1,lambda geek:'contact')
 clicks=[]
 class Adapter:
  def __init__(self,session,require_greeting_proof=True):pass
  async def prepare(self,case,person,message):return {'geek_id':person['profile']['geek_id'],'job_id':'j'}
  async def configure(self,*a):pass
  async def candidate(self,*a):
   monkeypatch.setattr(m.account_execution,'action_budget',lambda now=None:{'exhausted':'hour','next_at':9e9,'hour_used':150,'day_used':150,'hour_limit':150,'day_limit':1500})
  async def contact_once(self,proof):clicks.append(proof);return {'click_completed':False}
 monkeypatch.setattr(boss_recommend,'BossRecommendContact',Adapter)
 assert await ap.first_contact(m,{'account_runner':True},NS(),c)=='blocked'
 person=m.cases.load(c['id'])['candidates']['boss-geek:g0']
 assert not clicks and not any(x['status'] in ('sending','delivery_unknown') for x in person['outbox']) and person['status']!='delivery_unknown'


async def test_first_contact_click_refused_by_the_budget_is_released_not_delivery_unknown(env,monkeypatch):
 # 11-28 二批终审：打招呼点击在 _act 里被预算拒绝（没点出去）时，原来 except BaseException 记成回执未知。现在按点击前中止释放占位。
 import cloakup.autopilot as ap
 from cloakup.account_execution import ActionBudgetExhausted
 m,c,seen=_first_contact_env(env,monkeypatch,1,lambda geek:'contact')
 clicks=[]
 class Adapter:
  def __init__(self,session,require_greeting_proof=True):pass
  async def prepare(self,case,person,message):return {'geek_id':person['profile']['geek_id'],'job_id':'j'}
  async def configure(self,*a):pass
  async def candidate(self,*a):pass
  async def contact_once(self,proof):clicks.append(proof);raise ActionBudgetExhausted('hour',9e9)
 monkeypatch.setattr(boss_recommend,'BossRecommendContact',Adapter)
 assert await ap.first_contact(m,{'account_runner':True},NS(),c)=='blocked'
 person=m.cases.load(c['id'])['candidates']['boss-geek:g0']
 assert len(clicks)==1 and person['status']!='delivery_unknown'
 assert [x.get('abort_reason') for x in person['outbox'] if x['intent']=='first_contact']==['action_budget']


@pytest.mark.parametrize('scene,reread',[('fresh',False),('expired',True),('job_changed',True),('write_failed',True),('save_uncertain',True),('no_record',True)])
async def test_first_contact_reuses_greeting_proof_within_ttl(env,monkeypatch,scene,reread):
 # 11-28 第三批 D：每批首聊前清掉招呼语凭证，强制重新打开招呼语设置页；凭证当天有效（12-09 由 5 分钟改为当天）、岗位没变、上次写入已核实就复用。
 import hashlib,cloakup.greeting_policy as gp,cloakup.autopilot as ap
 from cloakup.boss_recommend import job_identity
 m,c,seen=_first_contact_env(env,monkeypatch,1,lambda geek:'contact')
 text=gp.render(c['desired_greeting'],c);calls=[]
 async def ensure(manager,job,session,case):calls.append(getattr(session,'_boss_greeting',None));return True
 monkeypatch.setattr(gp,'ensure',ensure)
 state={'status':'verified','expected_hash':gp.stamp(text),'task_revision':c.get('task_policy',{}).get('revision',0),'job_id':job_identity(c),'save_uncertain':False}
 if scene=='write_failed':state['status']='unverified'
 if scene=='save_uncertain':state['save_uncertain']=True
 if scene!='no_record':m.db.put('greeting_readiness',gp.key('legacy',c['id']),state)
 proof={'job_title':c['job']['label'],'job_id':job_identity(c),'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'checked_at':time.time()-(86400 if scene=='expired' else 10),'checked_monotonic':time.monotonic()-10,'action':'verified'}
 if scene=='job_changed':proof['job_id']='另一岗位'
 session=NS(_boss_greeting=dict(proof))
 with pytest.raises(_Contacted):await ap.first_contact(m,{'account_runner':True},session,c)
 if reread:assert calls==[None]  # 重读前清掉旧凭证，读不到也不会沿用过期凭证
 else:assert calls==[] and session._boss_greeting==proof


async def test_harness_wait_todo_counts_only_wait_holds_not_model_failures(env,monkeypatch):
 # 11-28 三批终审：待办写“Harness 已连续 N 次选择等待”，N 却取 decision_hold_count（模型调用异常的暂缓也算进去）。
 # 改为只数 kind=harness_wait 的暂缓：5 次调用异常 + 1 次等待不出待办；等待满 6 次才出，文字里的次数就是等待次数。
 from cloakup.attention import AttentionStore
 m,c,p,plan,snap,controls=env
 monkeypatch.setattr(dr,'jitter',lambda s:s)
 def todos():return [t for t in AttentionStore(m.db).reconcile([],[m.cases.load(c['id'])]) if t['title'].startswith('Harness 多次选择等待') and t.get('candidate_id')==p['id'] and t['status']!='resolved']
 def held(**kw):dr.hold(m,m.cases.load(c['id']),m.cases.load(c['id'])['candidates'][p['id']],'暂缓',**kw)
 for _ in range(5):held(exc=TimeoutError())
 held(kind='harness_wait')
 assert m.cases.load(c['id'])['candidates'][p['id']]['decision_hold_count']==6 and not todos()
 for _ in range(4):held(kind='harness_wait')
 assert not todos()
 held(kind='harness_wait')
 todo=todos()[0];assert '连续 6 次选择“等待”' in todo['detail']


async def test_one_outreach_batch_shares_a_single_review_budget(env,monkeypatch):
 # 11-28 警告后降强度 Fix round 1：每批最多打开 3 份资料，但审阅上限按 first_contact 每次调用各抽一次，一批里调用两次就能打开 6 份。
 # 执行器给整批定一个审阅额度（job['outreach_review_budget']），各次调用共用、打开一份减一份，用完本批结束。
 import cloakup.autopilot as ap
 first=[True]
 m,c,seen=_first_contact_env(env,monkeypatch,10,lambda geek:'contact' if first[0] else 'wait')
 job={'account_runner':True,'outreach_review_budget':3}
 with pytest.raises(_Contacted):await ap.first_contact(m,job,NS(),c)
 first[0]=False
 assert seen['profiles']==['g0'] and job['outreach_review_budget']==2
 assert await ap.first_contact(m,job,NS(),m.cases.load(c['id']))=='blocked'
 assert len(seen['profiles'])==3 and job['outreach_review_budget']==0
 # 11-29 Fix round 2（I2）：额度已用完的调用在核对招呼语、进入推荐页之前就返回，不为一次必然空手的调用花整页跳转。
 lists=seen['lists']
 assert await ap.first_contact(m,job,NS(),m.cases.load(c['id']))=='blocked' and len(seen['profiles'])==3 and seen['lists']==lists


async def test_executor_stops_the_batch_once_the_shared_review_budget_is_spent(tmp_path,monkeypatch):
 # 11-29 Fix round 2（I2）：一批最多提交 3 次、共用 3 份审阅额度。第一次提交就把额度用完并开聊成功时，执行器仍再调一次 first_contact：
 # 白进一次推荐页（整页跳转每小时只有 6 次），返回 blocked 后还给这个岗位记一段“受阻”退避。额度 ≤0 就结束本批，不再调用。
 from cloakup import autopilot as ap
 from test_account_execution import _outreach_env,_job
 world=_outreach_env(tmp_path,monkeypatch,[('t1',[_job('a')],5)],[1])
 monkeypatch.setattr(ap,'random',NS(randint=lambda lo,hi:hi))
 seen=[];real=ap.first_contact;waits=[]
 async def contact(manager,job,session,case):
  seen.append(job.get('outreach_review_budget'));job['outreach_review_budget']=0  # 这次调用把本批额度用完
  return await real(manager,job,session,case)
 monkeypatch.setattr(ap,'first_contact',contact)
 monkeypatch.setattr(ap,'jitter',lambda seconds,sigma=0.3:waits.append(seconds) or seconds)
 await world.run()
 assert seen==[3] and world.contacts==['a'] and ap.OUTREACH_BLOCKED_BACKOFF not in waits


# ---- 11-30 猎聘外联演练 Task 6：演练模式（发送前停）。真实走 first_contact 到 Harness“联系”决定，记下来、关详情、看下一位；不写草稿、不授权、不开聊。 ----
LP_TASK='a'*32


def _rehearsal_env(tmp_path,monkeypatch,liepin_adapter,count=5,choose=lambda geek:'contact',verdict=lambda geek:'pass',must=True,plan=True):
 import cloakup.autopilot as ap,cloakup.screening as sc
 from cloakup import liepin_search
 from cloakup.job_sourcing import must_haves_revision
 monkeypatch.setattr(dr,'direct_proposal',lambda *a:None)
 db=Database(tmp_path);store=CaseStore(tmp_path,db)
 case=store.create('https://h.liepin.com/job/showlistpage','测试职位A')
 store.bind_job(case,{'title':'测试职位A','requirements':'职业要求'});case=store.load(case['id'])
 case['platform_job']={'platform':'liepin','encrypt_id':'12345678','title':'测试职位A'}
 case['anonymous_job']={'role':'测试职位A','requirements':['职业要求']};case['autonomy']=case.get('autonomy') or {};store.save(case)
 store.set_autonomy(store.load(case['id']),True,source='test');case=store.load(case['id']);case['autonomy']['daily_new_limit']=0
 from cloakup.job_sourcing import raw_profile
 case['job_sourcing']={**raw_profile(case),'must_haves':[{'id':'mh1','text':'有团队管理经验','source':'jd','note':'','added_at':1.0}] if must else []}
 store.save(case)
 # 首聊额度为 0（任务与岗位都是 0）：正常首聊一定被额度挡下，演练不看首聊额度。
 db.put('task',LP_TASK,{'id':LP_TASK,'revision':1,'config':{'name':'猎聘任务','engine':'liepin_sourcing','case_ids':[case['id']],'schedule':{'enabled':False},'execution':{'daily_new_limit':0,'poll_seconds':1200,'max_messages_per_candidate_day':3}}})
 account=AccountExecution(db);account.set_task(LP_TASK,[case['id']],'running',env='liepin:default')
 db.put('account_task',LP_TASK,{**db.get('account_task',LP_TASK),'release_id':'w'*32})  # 12-01 3a 终审 C1：可写猎聘成员没绑定发布版本不放行；这里代表已发布的任务
 record={'id':'plan','task_id':LP_TASK,'origin':'llm','stale':False,'plan':{'steps':['按岗位要求联系'],'success_criteria':['取得简历'],'risks':['事实不足交管理员']}}
 events=[]
 async def checkpoint(*a):pass
 m=NS(cases=store,db=db,root=tmp_path,checkpoint=checkpoint,account_execution=account,task_plan_records=lambda:[record] if plan else [],definitions=NS(list=lambda:[]),
      event=lambda job,kind,msg:events.append(msg),persist=lambda job:None)
 cards=[{'geek_id':'res%04d'%i,'platform_label':'','contact_label':'打招呼','availability':'在职','summary':'职业经历摘要','work_history':''} for i in range(count)]
 seen={'lists':0,'profiles':[],'proposals':[],'closes':0,'back':0,'greetings':0,'events':events,'cards':cards}
 async def open_list(session,case):seen['lists']+=1;session._liepin_search={'case_id':case['id'],'searches':[{'conditions':{'keywords':['职业关键词']},'total':len(cards),'skipped':[]}]};return copy.deepcopy(cards)
 async def read_cards(session):return copy.deepcopy(cards)
 async def verify_list(*a):return True
 async def open_profile(session,geek_id,*a):seen['profiles'].append(geek_id);session._boss_recommend_detail={'page':None,'geek_id':geek_id,'overview':'工作经历概览 '+geek_id}
 async def close_profile(session):seen['closes']+=1;session._boss_recommend_detail=None;return True
 async def back_to_chat(session):seen['back']+=1;return True
 async def read_greetings(session):seen['greetings']+=1;return {'selected':'您好，方便聊聊吗？','by_job':{'测试职位A':'您好，看到您的经历想聊聊'}}
 for name,fn in dict(open_list=open_list,read_cards=read_cards,verify_list=verify_list,open_profile=open_profile,close_profile=close_profile,back_to_chat=back_to_chat,read_greetings=read_greetings).items():
  monkeypatch.setattr(liepin_search.recommend,name,fn)
 async def propose(manager,case,person,plan,actions,answer,labels,feedback):
  geek=person['profile']['geek_id'];seen['proposals'].append(geek)
  return {'action':choose(geek),'reason':'职业线索与岗位相关','fact_index':-1},{},{}
 monkeypatch.setattr(dr,'propose',propose)
 async def screen(manager,case,person,overview,*,llm=None):
  outcome=verdict(person['profile']['geek_id'])
  return {'revision':must_haves_revision(case['job_sourcing']['must_haves']),'at':time.time(),'items':[{'id':'mh1','verdict':'unmet' if outcome=='reject' else 'met','evidence':'概览'}],
          'outcome':outcome,'unclear_ids':[],'model':'stub'}
 monkeypatch.setattr(sc,'screen',screen)
 async def no_sleep(seconds):pass
 monkeypatch.setattr(ap.asyncio,'sleep',no_sleep)
 def refuse(*a,**kw):raise AssertionError('演练不应写草稿或授权')
 monkeypatch.setattr(store,'draft',refuse);monkeypatch.setattr(store,'authorize_automation',refuse);monkeypatch.setattr(store,'claim_send',refuse)
 class Refused:
  def __init__(self,*a,**kw):raise AssertionError('演练不应创建开聊适配')
 monkeypatch.setattr(liepin_search.recommend,'BossRecommendContact',Refused)
 errand={'id':'e'*32,'kind':'outreach_rehearsal','platform':'liepin','case_id':case['id'],'status':'running'}
 return m,store.load(case['id']),seen,errand


def _rehearsal_audit(m,case):
 return [e for e in m.cases.audit_entries(case['id']) if e['kind']=='outreach_rehearsal']


def _ledger_rows(db):
 from sqlalchemy import select
 from cloakup.storage import operations,action_leases
 with db.engine.begin() as c:return len(c.execute(select(operations.c.id)).all())+len(c.execute(select(action_leases.c.id)).all())


async def test_rehearsal_stops_before_any_write(tmp_path,monkeypatch,liepin_adapter):
 import cloakup.autopilot as ap
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter,count=2)
 before=_ledger_rows(m.db)
 summary=await ap.run_outreach_rehearsal(m,{'id':'r'*32,'account_runner':True},NS(platform='liepin',_boss_recommend_detail=None),errand)
 assert _ledger_rows(m.db)==before
 case=m.cases.load(c['id'])
 assert all(not p['outbox'] for p in case['candidates'].values()) and all(p.get('rehearsal_seen_at') for p in case['candidates'].values())
 [audit]=_rehearsal_audit(m,c);d=audit['details']
 assert [p['decision'] for p in d['people']]==['contact','contact'] and all(p['reason']=='职业线索与岗位相关' for p in d['people'])
 assert d['people'][0]['candidate_id']=='liepin-res:res0000' and d['people'][0]['card_outcome']=='已打开详情' and d['people'][0]['screening']['outcome']=='pass'
 assert d['record_id']==errand['id'] and d['searches']==[{'conditions':{'keywords':['职业关键词']},'total':2,'skipped':[]}] and d['ended']=='完成'
 assert d['greetings']=={'selected':'您好，方便聊聊吗？','by_job':{'测试职位A':'您好，看到您的经历想聊聊'}} and '您好，看到您的经历想聊聊' in d['greeting_note']
 assert set(d['budget'])=={'actions','navigations'} and seen['closes']==2 and seen['back']==1 and seen['greetings']==1
 assert summary['contact']==2 and summary['opened']==2 and summary['searches']==1
 assert any(e.startswith('开始首聊演练') for e in seen['events'])
 assert summary['summary'].startswith('演练完成：搜索 1 次，看了 2 位，建议联系 2 位；未开聊、未发送')


async def test_rehearsal_opens_at_most_three_profiles_and_searches_at_most_twice(tmp_path,monkeypatch,liepin_adapter):
 # 真实的 liepin_search.open_list：第一次结果数为 0，再定一次条件、再搜一次；第二次有 10 张卡片，只打开 3 份详情。
 import cloakup.autopilot as ap
 from cloakup import liepin_search
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter,count=10)
 monkeypatch.setattr(liepin_search.recommend,'open_list',liepin_search.open_list)
 totals=iter([0,10,10]);plans=[]
 async def plan_search(manager,case,history):plans.append(len(history));return {'keywords':['关键词%d'%len(history)]}
 async def search(session,conditions):return next(totals),[]
 monkeypatch.setattr(liepin_search,'plan_search',plan_search);monkeypatch.setattr(liepin_search,'_search',search)
 monkeypatch.setattr(liepin_search,'read_cards',lambda session:liepin_search.recommend.read_cards(session))
 session=NS(platform='liepin',_boss_recommend_detail=None,manager=m)
 summary=await ap.run_outreach_rehearsal(m,{'id':'r'*32,'account_runner':True},session,errand)
 assert plans==[0,1] and len(seen['profiles'])==3 and summary['searches']==2
 [audit]=_rehearsal_audit(m,c)
 assert [s['total'] for s in audit['details']['searches']]==[0,10] and sum(p['card_outcome']=='已打开详情' for p in audit['details']['people'])==3


async def test_rehearsal_skips_people_seen_in_an_earlier_rehearsal(tmp_path,monkeypatch,liepin_adapter):
 import cloakup.autopilot as ap
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter,count=5)
 job={'id':'r'*32,'account_runner':True}
 await ap.run_outreach_rehearsal(m,job,NS(platform='liepin',_boss_recommend_detail=None),errand)
 assert seen['profiles']==['res0000','res0001','res0002']
 await ap.run_outreach_rehearsal(m,job,NS(platform='liepin',_boss_recommend_detail=None),{**errand,'id':'f'*32})
 assert seen['profiles'][3:]==['res0003','res0004']
 second=_rehearsal_audit(m,c)[-1]['details']['people']
 assert [p['card_outcome'] for p in second[:3]]==['之前的演练已看过']*3


@pytest.mark.parametrize('missing,words',[('must','必须项'),('plan','任务计划')])
async def test_rehearsal_needs_must_haves_and_a_plan(tmp_path,monkeypatch,liepin_adapter,missing,words):
 import cloakup.autopilot as ap
 from cloakup.sourcing import SourcingError
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter,must=missing!='must',plan=missing!='plan')
 with pytest.raises(SourcingError,match=words) as raised:await ap.run_outreach_rehearsal(m,{'id':'r'*32,'account_runner':True},NS(platform='liepin',_boss_recommend_detail=None),errand)
 assert raised.value.error_level=='item'
 assert seen['lists']==0 and seen['profiles']==[] and seen['back']==0 and seen['greetings']==0 and not _rehearsal_audit(m,c)


async def test_rehearsal_refuses_without_headroom_or_views(tmp_path,monkeypatch,liepin_adapter):
 import cloakup.autopilot as ap
 from cloakup.sourcing import SourcingError
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter)
 session=NS(platform='liepin',_boss_recommend_detail=None)
 monkeypatch.setattr(m.account_execution,'navigation_room',lambda need,**kw:need<3)
 from cloakup.account_execution import ActionBudgetExhausted
 # 终审 Important 5：页面预算不够是有类型的等待（放回排队），不是开批前检查失败。
 with pytest.raises(ActionBudgetExhausted,match='整页跳转') as raised:await ap.run_outreach_rehearsal(m,{'id':'r'*32,'account_runner':True},session,errand)
 assert raised.value.scope=='navigate'
 monkeypatch.undo()
 m,c,seen,errand=_rehearsal_env(tmp_path/'b',monkeypatch,liepin_adapter)
 monkeypatch.setattr(ap.job_quota,'views_remaining',lambda *a,**k:0)
 with pytest.raises(SourcingError,match='打开详情'):await ap.run_outreach_rehearsal(m,{'id':'r'*32,'account_runner':True},session,errand)
 assert seen['lists']==0


async def test_rehearsal_ends_cleanly_when_budget_runs_out(tmp_path,monkeypatch,liepin_adapter):
 # Review Focus 2：打开第 2 份详情时整页跳转余量用完：结束本批，照样回沟通页、写演练记录，不抛给执行器。
 import cloakup.autopilot as ap
 from cloakup import liepin_search
 from cloakup.account_execution import ActionBudgetExhausted
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter,count=5)
 async def open_profile(session,geek_id,*a):
  if seen['profiles']:raise ActionBudgetExhausted('navigate',None)
  seen['profiles'].append(geek_id);session._boss_recommend_detail={'page':None,'geek_id':geek_id,'overview':'概览'}
 async def read_greetings(session):raise ActionBudgetExhausted('navigate',None)
 monkeypatch.setattr(liepin_search.recommend,'open_profile',open_profile);monkeypatch.setattr(liepin_search.recommend,'read_greetings',read_greetings)
 job={'id':'r'*32,'account_runner':True}
 summary=await ap.run_outreach_rehearsal(m,job,NS(platform='liepin',_boss_recommend_detail=None),errand)
 [audit]=_rehearsal_audit(m,c);d=audit['details']
 assert d['ended']=='本小时整页跳转余量用完，已看 1 位' and seen['back']==1 and seen['greetings']==0 and d['greetings'] is None and d['greeting_note'].startswith('未能确定招呼语')
 assert summary['opened']==1 and 'outreach_review_budget' not in job


async def test_rehearsal_with_no_usable_cards_ends_without_opening_profiles(tmp_path,monkeypatch,liepin_adapter):
 # Review Focus 1：卡片全部不可联系（已沟通）：不打开任何详情，结束本批，记下每张卡片的跳过原因。
 import cloakup.autopilot as ap
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter,count=2)
 for card in seen['cards']:card['contact_label']='继续沟通'
 summary=await ap.run_outreach_rehearsal(m,{'id':'r'*32,'account_runner':True},NS(platform='liepin',_boss_recommend_detail=None),errand)
 [audit]=_rehearsal_audit(m,c);d=audit['details']
 assert seen['profiles']==[] and d['ended']=='没有可看的人' and [p['card_outcome'] for p in d['people']]==['已沟通或不可联系']*2
 assert summary['opened']==0 and seen['back']==1


async def test_rehearsal_screening_unavailable_from_planning_ends_with_audit(tmp_path,monkeypatch,liepin_adapter):
 import cloakup.autopilot as ap
 from cloakup import liepin_search
 from cloakup.screening import ScreeningUnavailable
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter)
 async def open_list(session,case):raise ScreeningUnavailable('定搜索条件的模型暂不可用')
 monkeypatch.setattr(liepin_search.recommend,'open_list',open_list)
 await ap.run_outreach_rehearsal(m,{'id':'r'*32,'account_runner':True},NS(platform='liepin',_boss_recommend_detail=None),errand)
 [audit]=_rehearsal_audit(m,c)
 assert audit['details']['ended'].startswith('初筛或模型暂不可用') and seen['back']==1


async def test_rehearsal_page_level_problem_still_stops(tmp_path,monkeypatch,liepin_adapter):
 import cloakup.autopilot as ap
 from cloakup import liepin_search
 from cloakup.sourcing import SourcingError
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter)
 async def open_profile(session,geek_id,*a):raise SourcingError('登录失效',error_level='page',error_code='login_required')
 monkeypatch.setattr(liepin_search.recommend,'open_profile',open_profile)
 with pytest.raises(SourcingError,match='登录失效'):await ap.run_outreach_rehearsal(m,{'id':'r'*32,'account_runner':True},NS(platform='liepin',_boss_recommend_detail=None),errand)
 assert seen['back']==0 and seen['greetings']==0  # 页面级问题不再跳转
 [audit]=_rehearsal_audit(m,c);assert '页面问题' in audit['details']['ended']


async def test_rehearsal_records_wait_and_reject_and_continues(tmp_path,monkeypatch,liepin_adapter):
 import cloakup.autopilot as ap
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter,count=3,choose=lambda geek:'wait',verdict=lambda geek:'reject' if geek=='res0000' else 'pass')
 summary=await ap.run_outreach_rehearsal(m,{'id':'r'*32,'account_runner':True},NS(platform='liepin',_boss_recommend_detail=None),errand)
 people=_rehearsal_audit(m,c)[0]['details']['people']
 assert [p['decision'] for p in people]==[None,'wait','wait'] and people[0]['screening']['outcome']=='reject' and '有团队管理经验' in people[0]['reason']
 assert summary['contact']==0 and summary['opened']==3
 # 演练不发首聊统计用的事件（日报的“审阅后暂不联系”“不符合必须项”不计演练）。
 assert not any('暂不联系，继续查看下一张推荐卡片' in e or '不符合本岗位必须项' in e for e in seen['events'])


async def test_rehearsal_does_not_use_first_contact_quota(tmp_path,monkeypatch,liepin_adapter):
 import cloakup.autopilot as ap
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter,count=1)
 before=ap.daily_attempts(m.cases,'first_contact')
 assert ap.job_quota.allowed(m.cases,m.db.get('task',LP_TASK),c['id'],ap.day_key()) is False
 summary=await ap.run_outreach_rehearsal(m,{'id':'r'*32,'account_runner':True},NS(platform='liepin',_boss_recommend_detail=None),errand)
 assert summary['contact']==1 and ap.daily_attempts(m.cases,'first_contact')==before==0
 # 同样的岗位不经演练调用 first_contact：被首聊额度挡下，不进找人页。
 assert await ap.first_contact(m,{'account_runner':True},NS(platform='liepin',_boss_recommend_detail=None),m.cases.load(c['id']))=='blocked' and seen['lists']==1


async def test_boss_first_contact_unchanged(env,monkeypatch):
 # BOSS 执行器调用 first_contact 时不传 rehearsal；不传时行为与改造前完全一致（上面的首聊用例断言均未改动）。
 import inspect,cloakup.autopilot as ap
 assert inspect.signature(ap.first_contact).parameters['rehearsal'].default is None
 src=inspect.getsource(ap.run_account_executor)
 assert 'rehearsal' not in src[src.index('outcome=await first_contact('):src.index(')',src.index('outcome=await first_contact('))]
 m,c,seen=_first_contact_env(env,monkeypatch,2,lambda geek:'contact')
 with pytest.raises(_Contacted):await ap.first_contact(m,{'account_runner':True},NS(),c)
 assert 'rehearsal_seen_at' not in m.cases.load(c['id'])['candidates']['boss-geek:g0']


# ---- 11-30 猎聘外联演练终审修复 ----
def _nav_counter(m,seen,monkeypatch,limit=6):
 """整页跳转按次计数的预算替身（每小时 limit 次）：找人 1 次、打开详情 1 次（要求至少剩 2 次）、打招呼语去回 2 次、回沟通页 1 次（不在沟通页时）。"""
 import cloakup.autopilot as ap
 from cloakup import liepin_search
 from cloakup.account_execution import ActionBudgetExhausted
 state={'navs':0,'chat':True}
 room=lambda need,now=None,**kw:limit-state['navs']>=need
 monkeypatch.setattr(m.account_execution,'navigation_room',room)
 monkeypatch.setattr(m.account_execution,'budget_shortfall',lambda need,now=None,**kw:None)
 async def open_list(session,case):
  seen['lists']+=1;state['navs']+=1;state['chat']=False
  session._liepin_search={'case_id':case['id'],'searches':[{'conditions':{'keywords':['职业关键词']},'total':len(seen['cards']),'skipped':[]}]};return copy.deepcopy(seen['cards'])
 async def open_profile(session,geek_id,*a):
  if not room(2):raise ActionBudgetExhausted('navigate',None)
  state['navs']+=1;seen['profiles'].append(geek_id);session._boss_recommend_detail={'page':None,'geek_id':geek_id,'overview':'概览'}
 async def read_greetings(session):
  if not room(2):raise ActionBudgetExhausted('navigate',None)
  state['navs']+=2;state['chat']=True;seen['greetings']+=1
  return {'selected':'您好，方便聊聊吗？','by_job':{'测试职位A':'您好，看到您的经历想聊聊'}}
 async def back_to_chat(session):
  seen['back']+=1
  if not state['chat']:state['navs']+=1;state['chat']=True
  return True
 for name,fn in dict(open_list=open_list,open_profile=open_profile,read_greetings=read_greetings,back_to_chat=back_to_chat).items():monkeypatch.setattr(liepin_search.recommend,name,fn)
 return state,ap


async def test_rehearsal_reads_greetings_within_six_navigations_per_hour(tmp_path,monkeypatch,liepin_adapter):
 # 终审 Important 1：每小时整页跳转 6 次。找人 1 + 详情 3 + 回沟通页 1 + 打招呼语去回 2 = 7：一整批永远读不到招呼语。
 # 还在找人页时先读打招呼语（找人页 → 打招呼语页 → 沟通页，共 2 次），回沟通页只作读不了时的兜底：一整批正好 6 次。
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter,count=5)
 state,ap=_nav_counter(m,seen,monkeypatch)
 summary=await ap.run_outreach_rehearsal(m,{'id':'r'*32,'account_runner':True},NS(platform='liepin',_boss_recommend_detail=None),errand)
 [audit]=_rehearsal_audit(m,c);d=audit['details']
 assert summary['opened']==3 and seen['greetings']==1 and d['greetings'] is not None and '您好，看到您的经历想聊聊' in d['greeting_note']
 assert state['navs']==6 and state['chat'] is True


async def test_rehearsal_action_budget_mid_batch_still_winds_down(tmp_path,monkeypatch,liepin_adapter):
 # 终审 Important 2：页面操作（不是整页跳转）用完：结束原因说清是哪一种余量；照样收尾回沟通页（收尾不被预算拦），不再读打招呼语。
 from cloakup import liepin_search
 from cloakup.account_execution import ActionBudgetExhausted
 import cloakup.autopilot as ap
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter,count=5)
 async def open_profile(session,geek_id,*a):
  if seen['profiles']:raise ActionBudgetExhausted('hour',None)
  seen['profiles'].append(geek_id);session._boss_recommend_detail={'page':None,'geek_id':geek_id,'overview':'概览'}
 monkeypatch.setattr(liepin_search.recommend,'open_profile',open_profile)
 await ap.run_outreach_rehearsal(m,{'id':'r'*32,'account_runner':True},NS(platform='liepin',_boss_recommend_detail=None),errand)
 [audit]=_rehearsal_audit(m,c);d=audit['details']
 assert d['ended']=='本小时页面操作余量用完，已看 1 位' and seen['back']==1 and seen['greetings']==0 and d['greeting_note'].startswith('未能确定招呼语')


async def test_rehearsal_refuses_short_page_budget_as_a_typed_wait(tmp_path,monkeypatch,liepin_adapter):
 # 终审 Important 5、2：开批前余量不够是有类型的等待（代办放回排队、不记失败、不出待办），不是开批前检查失败；
 # 页面操作余量按一整批算（REHEARSAL_ACTION_NEED 次），不是通用的 10 次。
 import cloakup.autopilot as ap
 from cloakup.account_execution import ActionBudgetExhausted
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter)
 session=NS(platform='liepin',_boss_recommend_detail=None)
 asked=[]
 monkeypatch.setattr(m.account_execution,'budget_shortfall',lambda need,now=None,**kw:asked.append(need) or (('hour',123.0) if need>ap.ACTION_HEADROOM else None))
 with pytest.raises(ActionBudgetExhausted) as raised:await ap.run_outreach_rehearsal(m,{'id':'r'*32,'account_runner':True},session,errand)
 assert raised.value.scope=='hour' and ap.REHEARSAL_ACTION_NEED in asked and ap.REHEARSAL_ACTION_NEED>=30 and seen['lists']==0 and not _rehearsal_audit(m,c)


async def test_rehearsal_profile_changed_sets_aside_one_person_quietly(tmp_path,monkeypatch,liepin_adapter):
 # 终审 Important 2 / Minor 8：演练里资料变化只放下这一位、接着看下一位；不写会被日报算成“资料核对时变化”或首聊审阅的逐人事件。
 from cloakup import liepin_search
 from cloakup.sourcing_platform import ProfileChanged
 import cloakup.autopilot as ap
 from cloakup import daily_report
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter,count=3)
 async def open_profile(session,geek_id,*a):
  seen['profiles'].append(geek_id)
  if geek_id=='res0000':raise ProfileChanged('打开的简历与卡片对不上，已关闭详情，先放下这一位')
  session._boss_recommend_detail={'page':None,'geek_id':geek_id,'overview':'概览'}
 monkeypatch.setattr(liepin_search.recommend,'open_profile',open_profile)
 summary=await ap.run_outreach_rehearsal(m,{'id':'r'*32,'account_runner':True},NS(platform='liepin',_boss_recommend_detail=None),errand)
 people=_rehearsal_audit(m,c)[0]['details']['people']
 assert people[0]['card_outcome']=='资料核对时变化，已放下' and [p['decision'] for p in people[1:]]==['contact','contact'] and summary['contact']==2
 cats={daily_report._classify({'kind':'step','message':e}) for e in seen['events']}-{None}
 assert {cat for cat,_ in cats}<={'outreach_rehearsal'},seen['events']
 assert not any('资料弹层' in e for e in seen['events'])


async def test_rehearsal_stops_cleanly_when_the_task_is_paused_mid_batch(tmp_path,monkeypatch,liepin_adapter):
 # 终审 Important 4：演练期间 job['active_case_id'] 是本岗位，_act 每次页面动作都核对暂停、休息、时段；被拒按“提前结束”写记录，不算失败，
 # 不再跳转、不读打招呼语；结束后恢复原来的 active_case_id。
 from cloakup import liepin_search
 from cloakup.sourcing import SourcingError
 import cloakup.autopilot as ap
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter,count=5)
 job={'id':'r'*32,'account_runner':True,'active_case_id':None};active=[];closed=[]
 async def open_profile(session,geek_id,*a):
  active.append(job.get('active_case_id'))
  if seen['profiles']:
   m.account_execution.set_task(LP_TASK,[c['id']],'paused',env='liepin:default')
   raise SourcingError('岗位任务已暂停，取消后续页面操作')
  seen['profiles'].append(geek_id);session._boss_recommend_detail={'page':None,'geek_id':geek_id,'overview':'概览'}
 async def close_detail(session):closed.append(1)
 monkeypatch.setattr(liepin_search.recommend,'open_profile',open_profile);monkeypatch.setattr(liepin_search.recommend,'close_detail',close_detail)
 summary=await ap.run_outreach_rehearsal(m,job,NS(platform='liepin',_boss_recommend_detail=None),errand)
 [audit]=_rehearsal_audit(m,c);d=audit['details']
 assert active==[c['id'],c['id']] and job['active_case_id'] is None
 assert d['ended'].startswith('任务暂停') and '已看 1 位' in d['ended'] and summary['opened']==1
 assert seen['back']==0 and seen['greetings']==0 and closed==[1]


async def test_rehearsal_cancelled_closes_the_detail_and_propagates(tmp_path,monkeypatch,liepin_adapter):
 # 终审 Minor 11：任务停止（取消）时尽量关掉自己开的详情标签页（收尾），再把取消向上传。
 import asyncio
 from cloakup import liepin_search
 import cloakup.autopilot as ap
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter)
 closed=[];job={'id':'r'*32,'account_runner':True}
 async def open_profile(session,geek_id,*a):raise asyncio.CancelledError()
 async def close_detail(session):closed.append(1)
 monkeypatch.setattr(liepin_search.recommend,'open_profile',open_profile);monkeypatch.setattr(liepin_search.recommend,'close_detail',close_detail)
 with pytest.raises(asyncio.CancelledError):await ap.run_outreach_rehearsal(m,job,NS(platform='liepin',_boss_recommend_detail=None),errand)
 assert closed==[1] and 'active_case_id' not in job and 'outreach_review_budget' not in job


async def test_boss_first_contact_does_not_look_up_harness_reasons(env,monkeypatch):
 # 终审 Minor 7：_harness_reason 只给演练记录用；BOSS 首聊（不传 rehearsal）不读岗位审计找理由。
 import cloakup.autopilot as ap
 m,c,seen=_first_contact_env(env,monkeypatch,2,lambda geek:'wait')
 def boom(*a):raise AssertionError('BOSS 首聊不应查 Harness 理由')
 monkeypatch.setattr(ap,'_harness_reason',boom)
 monkeypatch.setattr(ap,'random',NS(randint=lambda lo,hi:hi))
 assert await ap.first_contact(m,{'account_runner':True},NS(),c) in ('blocked','no_candidates')


@pytest.mark.parametrize('greetings,why,expected',[
 (None,'整页跳转余量不够，这次没读打招呼语','未能确定招呼语（整页跳转余量不够，这次没读打招呼语）'),
 ({'selected':None,'by_job':{}},None,'没有预存招呼语'),
 ({'selected':None,'by_job':{'别的职位':'别的'}},None,'没有预存招呼语'),
 ({'selected':None,'by_job':None},None,'未能确定招呼语'),
 ({'selected':'通用','by_job':{' 测试职位 A。':'本职位的'}},None,'将用“按职位设置”里本职位的打招呼语：本职位的'),
 ({'selected':'通用','by_job':{}},None,'将用选中的通用打招呼语'),
 ({'selected':'通用','by_job':None},None,'将用选中的通用打招呼语')])
def test_rehearsal_greeting_note_tells_unread_from_unset(greetings,why,expected):
 # 终审 Minor 9：读到了、没有设置（没有预存招呼语）与没读出来（未能确定招呼语）分开；职位名比对忽略空白和标点；按职位设置是 {} 还是没读出来要说清。
 import cloakup.autopilot as ap
 note=ap._rehearsal_greeting_note(greetings,'测试职位A',why)
 assert note.startswith(expected),note
 if greetings and greetings.get('selected') and greetings.get('by_job')=={}:assert '没有设置' in note
 if greetings and greetings.get('by_job') is None:assert '没读出来' in note


def test_pending_suppresses_text_resume_requests_but_not_answers(env,monkeypatch):
 # 12-01 3a 设计 5.6：等管理员在猎聘亲手点“索要简历”期间（platform_actions 有 admin_pending），不再给出平台申请或文字版要简历；照常回答候选人的问题。
 import cloakup.boss_requests as breq
 m,c,p,plan,snap,controls=env
 p['platform_actions']=[{'id':'a1','kind':'ask_resume','status':'admin_pending','at':time.time()}]
 a,_,_=dr.capabilities(c,p,snap,controls);assert 'answer' in a
 monkeypatch.setattr(breq,'available',lambda *x:{'ask_resume':'按钮'})
 p['inbox'][-1]['text']='好的，我有兴趣';p['handled_reply_id']=None
 a,_,_=dr.capabilities(c,p,snap,controls)
 assert not {'ask_resume','request_resume','invite_resume','request_both','nudge_resume_after_interest'}&set(a)
 p['platform_actions'][0]['status']='admin_confirmed'
 a,_,_=dr.capabilities(c,p,snap,controls);assert 'ask_resume' in a


def test_pending_postpones_followups_until_resolved(env,monkeypatch):
 # 12-01 3a Task 5 复审修正 1：普通追聊话术也会顺带要简历（followup.py 的“方便时发份简历”），等管理员点“索要简历”期间所有 nudge_* 都暂缓；解除（确认、页面线索、过期）后照常追聊。
 import cloakup.followup as fu
 m,c,p,plan,snap,controls=env
 monkeypatch.setattr(fu,'evaluate',lambda *a,**kw:{'state':'due','due':True,'variants':['remind_resume','clarify_previous']})
 p['inbox'][-1]['text']='好的';p['handled_reply_id']=p['inbox'][-1]['external_id']
 p['platform_actions']=[{'id':'a1','kind':'ask_resume','status':'admin_pending','at':time.time()}]
 a,_,_=dr.capabilities(c,p,snap,controls);assert not [k for k in a if k.startswith('nudge_')]
 for status in ('admin_confirmed','verified_by_page','expired'):
  p['platform_actions'][0]['status']=status
  a,_,_=dr.capabilities(c,p,snap,controls);assert {'nudge_remind_resume','nudge_clarify_previous'}<=set(a),status


def test_plan_context_accepts_the_plan_refreshed_by_a_job_change_12_02():
    # 12-02 15:43 猎聘：管理员把任务每日首聊上限改成 50（岗位变更 limit），job_changes._refresh_plan 按新任务修订号重写了一条
    # 同内容、已验证的计划（origin='job_change'）；plan_context 只认 llm／validated_release，第一位通过初筛的候选人被挡在
    # “缺少当前有效的任务计划”。自 11-24 起任何岗位变更后首聊都会这样，直到重新验收发布。
    from types import SimpleNamespace
    from cloakup.decision_runtime import plan_context
    def manager(*plans):
        return SimpleNamespace(account_execution=SimpleNamespace(members=lambda:[{'id':'t1','case_ids':['c1'],'status':'running'}]),
                               definitions=SimpleNamespace(list=lambda:[]),task_plan_records=lambda:list(plans))
    refreshed={'id':'p2','task_id':'t1','origin':'job_change','verification':'simulation_passed','stale':False,'plan':{'steps':['s']}}
    assert plan_context(manager(refreshed),'c1')=={'id':'p2','plan':{'steps':['s']}}
    assert plan_context(manager({**refreshed,'stale':True}),'c1') is None
    assert plan_context(manager({**refreshed,'origin':'draft'}),'c1') is None  # 其他来源仍不认


async def test_first_contact_counts_what_happened_on_the_list_12_12(env,monkeypatch):
 # 12-12 现场：猎聘 8 批首聊里 4 批一个没发出，正式批次没有记“列表上有几张卡片、跳过几张、打开几份、不符合几份、还剩几张没看”，只能靠推断。
 # 每批由执行器给一个计数器（session._outreach_funnel），first_contact 只往里记数字和代码里写死的跳过原因，不记任何候选人信息。
 import cloakup.autopilot as ap
 m,c,seen=_screening_env(env,monkeypatch,3,lambda geek:'reject' if geek=='g0' else 'pass',closes=True)
 session=NS(_outreach_funnel=ap.new_funnel())
 with pytest.raises(_Contacted):await ap.first_contact(m,{'account_runner':True},session,c)
 assert ap.funnel_counts(session._outreach_funnel)=={'cards':3,'skipped':{},'opened':2,'rejected':1,'left':1}
 with pytest.raises(_Contacted):await ap.first_contact(m,{'account_runner':True},session,m.cases.load(c['id']))   # 同一批再进一次：被拒的那位按原因跳过，只算一次
 counts=ap.funnel_counts(session._outreach_funnel)
 assert counts['skipped']=={'按当前必须项已判不符合':1} and counts['cards']==3 and counts['rejected']==1
 assert 'g0' not in json.dumps(counts,ensure_ascii=False) and 'geek' not in json.dumps(counts,ensure_ascii=False)


def test_batch_funnel_is_written_as_counts_only_12_12(tmp_path):
 # 批次结束时写一条岗位审计 outreach_batch 和一条 action 日志：只有计数、提交次数和结果；没有计数器（旧入口）或写不进去都不影响批次。
 import cloakup.autopilot as ap
 from cloakup.sourcing import CaseStore
 store=CaseStore(tmp_path);case=store.create('https://www.zhipin.com/job_detail/x.html')
 funnel=ap.new_funnel();funnel.update(cards=20,opened=3,rejected=2,left=11);funnel['skipped']={'已沟通或不可联系':5};funnel['seen']={'boss-geek:secret'}
 ap.note_outreach_batch(NS(cases=store),funnel,case['id'],1,'contacted','liepin')
 [entry]=store.audit_entries(case['id'],kinds='outreach_batch')
 assert entry['details']=={'cards':20,'skipped':{'已沟通或不可联系':5},'opened':3,'rejected':2,'left':11,'submitted':1,'outcome':'contacted','platform':'liepin'}
 assert 'secret' not in json.dumps(entry,ensure_ascii=False)
 ap.note_outreach_batch(NS(cases=store),None,case['id'],0,None,'liepin')                                         # 没有计数器：不写
 ap.note_outreach_batch(NS(cases=NS(load=lambda cid:(_ for _ in ()).throw(RuntimeError('x')))),funnel,case['id'],0,None,'liepin')   # 写不进去：不抛
 assert len(store.audit_entries(case['id'],kinds='outreach_batch'))==1


def test_daily_message_cap_ignores_handed_over_messages_in_capabilities_12_12(env,monkeypatch):
 # 交接后旧发件不占每人每天条数：来信照常能答复（行 154 一带，fresh 路径）、原生按钮照常给出（行 142 一带）；不带标记的仍占。
 m,c,p,plan,snap,controls=env;c['autonomy']['max_messages_per_candidate_day']=1
 for flagged in (True,False):
  p['outbox']=[{'id':'x','status':'sent','claimed_at':time.time(),**({'handed_over':True} if flagged else {})}]
  a,_,_=dr.capabilities(c,p,snap,controls);assert ('answer' in a)==flagged
 import cloakup.boss_requests as boss_requests
 monkeypatch.setattr(boss_requests,'available',lambda *a:{'ask_resume':'x'})  # 只让 decision_runtime 自己的条数闸起作用
 p['handled_reply_id']='question';p['online_resume_checked_at']=1
 for flagged in (True,False):
  p['outbox']=[{'id':'x','status':'sent','claimed_at':time.time(),**({'handed_over':True} if flagged else {})}]
  a,_,_=dr.capabilities(c,p,snap,controls);assert ('ask_resume' in a)==flagged


async def test_missing_plan_ends_the_batch_before_searching_or_opening_anyone_issue75_12_22(env,monkeypatch):
 # 12-22 issue #75：没有有效计划时每批仍照常搜索、打开一份资料，到决策时才被挡下；一晚 13 批全是空转，管理员只看到“运行中”。
 import cloakup.autopilot as ap
 m,c,seen=_first_contact_env(env,monkeypatch,3,lambda geek:'contact');m.task_plan_records=lambda:[]
 events=[];m.event=lambda job,kind,message:events.append(message)
 job={'account_runner':True}
 for _ in range(2):assert await ap.first_contact(m,job,NS(),c)=='blocked'
 assert seen['lists']==0 and seen['profiles']==[] and seen['proposals']==[]
 assert m.db.get('plan_missing','task')['case_id']==c['id']
 assert len([e for e in events if '没有有效的任务计划' in e])==1   # 同一次缺失只提示一次


async def test_missing_job_facts_end_the_batch_before_searching_12_27(env,monkeypatch):
 # 12-27 猎聘现场：岗位没保存脱敏岗位事实，搜索、打开资料、初筛都做完了才在决策时被挡下，白用看资料额度。
 import cloakup.autopilot as ap
 m,c,seen=_first_contact_env(env,monkeypatch,3,lambda geek:'contact');c['anonymous_job']=None;c['config_revision']=7;m.cases.save(c)
 events=[];m.event=lambda job,kind,message:events.append(message);job={'account_runner':True}
 for _ in range(2):assert await ap.first_contact(m,job,NS(),c)=='blocked'
 assert seen['lists']==0 and seen['profiles']==[] and seen['proposals']==[]
 assert len([e for e in events if ap.FACTS_MISSING in e])==1


async def test_rehearsal_refuses_a_job_without_saved_facts_12_27(tmp_path,monkeypatch,liepin_adapter):
 import cloakup.autopilot as ap
 from cloakup.sourcing import SourcingError
 m,c,seen,errand=_rehearsal_env(tmp_path,monkeypatch,liepin_adapter);case=m.cases.load(c['id']);case['anonymous_job']=None;m.cases.save(case)
 with pytest.raises(SourcingError,match='脱敏岗位事实'):await ap.run_outreach_rehearsal(m,{'id':'r'*32,'account_runner':True},NS(platform='liepin',_boss_recommend_detail=None),errand)
 assert seen['lists']==0
