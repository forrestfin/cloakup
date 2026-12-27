import copy
from types import SimpleNamespace as NS
import pytest
from cloakup.sourcing import CaseStore,SourcingError
from cloakup.job_config import view_config,save_config,locked_task,locked_tasks
from cloakup.autonomy import local_brief
from cloakup import autopilot as ap

@pytest.fixture
def data(tmp_path):
 s=CaseStore(tmp_path);c=s.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j1')
 s.bind_job(c,{'title':'招聘顾问','requirements':'原始招聘要求'})
 c['anonymous_job']={'role':'招聘顾问','requirements':['原始招聘要求']}
 s.add_candidate(c,'p1','https://www.zhipin.com/web/chat/recommend',{'experience':'5年','education':'本科'})
 s.set_autonomy(c,True,source='user')
 c['greeting_draft']='您好，方便聊一下吗？';s.save(c)
 return s,c

def body(c):
 cfg=view_config(c);rev=cfg.pop('revision');return {'expected_revision':rev,'config':cfg}

def test_edit_versions_effective_job_and_invalidates_old_message(data):
 s,c=data;m=s.draft(c,'p1','follow_up','旧消息');s.authorize_automation(c,'p1',m['id'],decision={'reply':'x'})
 b=body(c);b['config']['jd']='修改后的要求';b['config']['anonymous_job']={'role':'招聘顾问','requirements':['更新后的匿名要求']}
 b['config']['execution']['daily_new_limit']=3
 save_config(s,c,b)
 assert c['config_revision']==1 and c['source_job_snapshot']['requirements']=='原始招聘要求'
 assert c['job']['snapshot']['requirements']=='修改后的要求' and m['status']=='stale'
 assert c['autonomy']['daily_new_limit']==3 and c['config_history'][0]['revision']==0
 with pytest.raises(SourcingError):s.claim_send(c,'p1',m['id'])
 with pytest.raises(SourcingError):save_config(s,c,b)
 s.set_autonomy(c,False,source='user');s.set_autonomy(c,True,source='user')
 assert c['autonomy']['daily_new_limit']==3

def test_save_config_keeps_must_haves(data):
 # 11-27 评审：保存沟通配置重建 job_sourcing 时只写三项，未锁定岗位的必须项被悄悄清空
 s,c=data;c['job_sourcing']={'greeting':'您好','outreach_terms':[],'recommend_filters':[],'must_haves':[{'id':'mh_1','text':'有分布式经验','source':'jd','note':'','added_at':1.0}]};s.save(c)
 save_config(s,c,body(c))
 assert c['job_sourcing']['must_haves']==[{'id':'mh_1','text':'有分布式经验','source':'jd','note':'','added_at':1.0}]

def test_new_jd_cannot_reuse_old_anonymous_model_facts(data):
 s,c=data;b=body(c);b['config']['jd']='新JD';save_config(s,c,b)
 assert c['anonymous_job'] is None
 with pytest.raises(SourcingError,match="还没有保存脱敏岗位事实"):local_brief(c,c["candidates"]["p1"])

def test_invalid_edit_or_inflight_send_does_not_partially_save(data):
 s,c=data;old=copy.deepcopy(c);b=body(c);b['config']['execution']['daily_new_limit']=200
 with pytest.raises(SourcingError):save_config(s,c,b)
 assert c==old
 m=s.draft(c,'p1','follow_up','消息');s.authorize_automation(c,'p1',m['id'],decision={'reply':'x'});s.claim_send(c,'p1',m['id'])
 with pytest.raises(SourcingError):save_config(s,c,body(c))
 assert not c.get('config_revision')

async def test_multiple_jobs_use_one_session_and_isolate_case_failure(data,monkeypatch):
 s,c=data;c2=s.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j2');s.bind_job(c2,{'title':'另一岗位','requirements':'经验'})
 s.set_autonomy(c2,True,source='user');seen=[];session=object()
 async def run(m,j,ss):
  assert ss is session;seen.append(j['params']['case_id'])
  if seen[-1]==c['id']:raise SourcingError('岗位配置需核对')
  return {'status':'succeeded','summary':'done'}
 monkeypatch.setattr(ap,'_run_single',run)
 class Manager:
  cases=s
  def persist(self,*a):pass
  async def checkpoint(self,*a):pass
 job={'id':'run','params':{'case_id':c['id'],'case_ids':[c['id'],c2['id']],'continuous':False},'events':[]}
 r=await ap.run_autopilot(Manager(),job,session)
 assert seen==[c['id'],c2['id']] and job['case_results'][c['id']]['status']=='held'
 assert job['case_results'][c2['id']]['status']=='succeeded' and len(job['params']['case_ids'])==2


def test_confirmed_faq_requeues_only_latest_pending_question(data):
 s,c=data;s.receive(c,'p1','q1','需要坐班吗？')
 p=c['candidates']['p1'];p.update(handled_reply_id='q1',pending_question_id='q1');s.save(c)
 b=body(c);b['config']['faq']=[{'question':'需要坐班吗？','answer':'该岗位支持远程协作。','variants':[],'enabled':True}]
 save_config(s,c,b)
 assert p.get('handled_reply_id') is None and view_config(c)['faq'][0]['enabled']


def test_typed_facts_edit_is_versioned_and_old_jd_invalidates_unchanged_facts(data):
 s,c=data;c['anonymous_job']={'role':'招聘顾问','requirements':['远程协作。']};s.save(c)
 b=body(c);assert b['config']['facts'][0]['kind']=='work_arrangement'
 b['config']['facts'][0]['value']='工作地点在武汉。';save_config(s,c,b)
 fact=c['confirmed_facts'][0];assert fact['source']=='administrator' and fact['revision']==1
 b=body(c);b['config']['jd']='新的JD';save_config(s,c,b)
 assert c['confirmed_facts'][0]['status']=='unconfirmed'


@pytest.mark.parametrize('requirements,kinds',[
 (['Java 后端开发经验 3 年以上，本科及以上学历。','负责交易系统的设计与开发。','有金融科技背景优先。'],
  {0:{'experience','education'},1:{'duties'},2:{'requirements'}}),
 (['招聘或猎头从业经验至少五年，甲方招聘或乙方猎头背景均可。','只负责寻访触达也可商议。'],
  {0:{'experience','requirements'},1:{'duties'}}),
])
def test_fact_anchors_are_job_agnostic(requirements,kinds):
 # 事实锚点不内置岗位词：不同 JD 用同一套通用句式识别事实类型。
 from cloakup.facts import facts_for
 found={}
 for f in facts_for({'anonymous_job':{'role':'岗位','requirements':requirements}}):found.setdefault(f['anonymous_index'],set()).add(f['kind'])
 assert found==kinds

def test_locked_task_matches_save_config(data):
 # 11-25 岗位页与任务「岗位与事实」两处可改：锁定条件须与 save_config 拒绝保存的条件一致
 s,c=data;assert locked_task(s.db,c['id']) is None
 save_config(s,c,body(c))
 s.db.put('task','t1',{'id':'t1','config':{'name':'多岗位寻访','engine':'boss_sourcing','case_ids':[c['id']]}})
 assert locked_task(s.db,c['id']) is None
 save_config(s,c,body(c))
 s.db.put('agent_release','t1',{'id':'t1','version_id':'v1'})
 assert locked_task(s.db,c['id'])=={'id':'t1','name':'多岗位寻访'}
 with pytest.raises(SourcingError,match='^该岗位已纳入验证后发布，请在关联任务的岗位资料与寻访配置中修改并验证，不能直接覆盖生效事实$'):save_config(s,c,body(c))

def test_locked_tasks_batch_matches_locked_task(data):
 # 11-25 状态轮询批量算锁定：结果须与逐个 locked_task 一致（无发布／已锁定／未锁定）
 s,c=data;c2=s.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j2');s.bind_job(c2,{'title':'另一岗位','requirements':'经验'})
 ids=[c['id'],c2['id']]
 s.db.put('task','t1',{'id':'t1','config':{'name':'多岗位寻访','engine':'boss_sourcing','case_ids':[c['id']]}})
 assert locked_tasks(s.db,ids)=={cid:locked_task(s.db,cid) for cid in ids}=={c['id']:None,c2['id']:None}
 s.db.put('agent_release','t1',{'id':'t1','version_id':'v1'})
 assert locked_tasks(s.db,ids)=={cid:locked_task(s.db,cid) for cid in ids}=={c['id']:{'id':'t1','name':'多岗位寻访'},c2['id']:None}
 reads=[];real=s.db.list
 s.db.list=lambda kind:(reads.append(kind),real(kind))[1]
 locked_tasks(s.db,ids);assert sorted(reads)==['account_task','agent_release','task']
 s.db.list=real


def test_must_haves_can_be_saved_before_the_job_joins_a_task_12_07(data):
 # 12-07 管理员“猎聘和 BOSS 加入岗位统一逻辑”：岗位还没加入任何任务时，必须项（含 JD 拆出的草稿）可以在岗位页直接核对保存，
 # 加入时随岗位快照一起验收，加入后立即按必须项初筛；以前要先加入、再走一次必须项验收，中间可能先联系到不合适的人。
 # 已纳入验证后发布的任务的岗位照旧只能在任务里改（先验收）。保存后清空 JD 必须项草稿，之后保存沟通配置不丢必须项。
 from cloakup.job_config import save_must_haves
 s,c=data
 c['job_sourcing']={'greeting':'您好','outreach_terms':[],'recommend_filters':[],'must_haves':[],'must_have_drafts':[{'id':'mh_d','text':'草稿','source':'jd'}],'search_preset':{'fixed':{},'note':'x'}};s.save(c)
 out=save_must_haves(s,c,{'must_haves':[{'text':'本科及以上学历','source':'jd'}]})
 fresh=s.load(c['id'])
 assert [v['text'] for v in fresh['job_sourcing']['must_haves']]==['本科及以上学历'] and 'must_have_drafts' not in fresh['job_sourcing']
 assert fresh['job_sourcing']['search_preset']=={'fixed':{},'note':'x'} and out['must_haves'][0]['text']=='本科及以上学历'
 save_config(s,fresh,body(fresh))
 assert [v['text'] for v in s.load(c['id'])['job_sourcing']['must_haves']]==['本科及以上学历']
 bare=s.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j2');s.bind_job(bare,{'title':'运营','requirements':'要求'})
 save_must_haves(s,bare,{'must_haves':[{'text':'有运营经验','source':'jd'}]})
 assert [v['text'] for v in s.load(bare['id'])['job_sourcing']['must_haves']]==['有运营经验']
 with pytest.raises(ValueError):save_must_haves(s,c,{'must_haves':[{'text':'','source':'jd'}]})
 with pytest.raises(ValueError):save_must_haves(s,c,{'must_haves':'x'})


def test_only_a_liepin_job_may_leave_its_greeting_empty_12_26(data):
 # 12-26 管理员：猎聘岗位可以不填首聊语，留空用通用首聊语；BOSS 仍必填（原 issue #13 第 3 项的“去哪里抄”提示不再需要）。
 s,c=data;b=body(c);b['config']['greeting']=''
 with pytest.raises(SourcingError,match='^首聊话术必须为1至100字$'):save_config(s,c,b)
 c['platform']='liepin';b['config']['greeting']='好'*101
 with pytest.raises(SourcingError,match='^首聊话术最多100字$'):save_config(s,c,b)
 b['config']['greeting']='';save_config(s,c,b)
 assert s.load(c['id'])['desired_greeting']==''


@pytest.mark.parametrize('blank',['', ' ', '\t', '\u3000'])
def test_blank_requirement_cannot_be_saved(data,blank):
 s,c=data;before=copy.deepcopy(c);b=body(c)
 b['config']['anonymous_job']['requirements']=['正常要求',blank]
 with pytest.raises(SourcingError,match='空白条目'):save_config(s,c,b)
 assert c==before


@pytest.mark.parametrize('requirements',[[],[''],[' '],['正常要求',None],['正常要求',' '],None,'invalid',[False]])
def test_malformed_requirements_never_reuse_reviewed_brief(data,requirements):
 from cloakup.facts import facts_missing
 _,c=data;c['anonymous_job']['requirements']=requirements
 candidate=c['candidates']['p1']
 candidate['disclosure']={'brief':{'job':{'role':'旧岗位','requirements':['旧要求']},
     'candidate':dict.fromkeys(('experience','availability','visible_evidence','coverage'),'')}}
 for legacy in (True,False):
  if legacy:c.pop('confirmed_facts',None)
  else:c['confirmed_facts']=[]
  assert facts_missing(c)
  with pytest.raises(SourcingError,match='脱敏岗位事实'):local_brief(c,candidate)


def test_invalid_confirmed_fact_stays_blocked(data):
 from cloakup.facts import facts_missing
 _,c=data
 for raw in [None,[None],[{'status':'confirmed','scope':'job','value':' '}],[{'status':'confirmed','scope':'job'}]]:
  c['confirmed_facts']=raw
  assert facts_missing(c)


def test_paused_incoming_retains_id_across_reload_and_recovery(data):
 s,c=data;c['config_revision']=2;c['anonymous_job']['requirements']=[' ']
 p=c['candidates']['p1'];p['inbox']=[{'external_id':'msg-1','text':'想了解岗位信息'}]
 s.save(c)
 with pytest.raises(SourcingError):local_brief(c,p)
 restored=s.load(c['id']);person=restored['candidates']['p1']
 assert ap._reply_due(person) and not person['outbox']
 restored['anonymous_job']['requirements']=['沟通能力好']
 s.save(restored);restored=s.load(c['id']);person=restored['candidates']['p1']
 assert local_brief(restored,person)['job']['requirements']==['沟通能力好']
 assert ap._reply_due(person)
 person['handled_reply_id']='msg-1';s.save(restored)
 assert not ap._reply_due(s.load(c['id'])['candidates']['p1'])


def test_published_or_cleared_facts_never_fall_back_to_old_candidate_brief():
 brief={'job':{'role':'顾问','requirements':['旧要求']},
        'candidate':dict.fromkeys(('experience','availability','visible_evidence','coverage'),'')}
 person={'disclosure':{'brief':brief}}
 # Explicitly reviewed legacy disclosure, with no saved job source.
 assert local_brief({},person)==brief
 for case in [{'config_revision':0,'anonymous_job':None,'confirmed_facts':[]},
              {'anonymous_job':None,'confirmed_facts':[]},
              {'agent_release_id':'v1','config_revision':0},
              {'agent_release_id':'v2','anonymous_job':None},
              {'confirmed_facts':[]}]:
  with pytest.raises(SourcingError,match='脱敏岗位事实'):local_brief(case,person)
 legacy={'anonymous_job':{'role':'顾问','requirements':['本科及以上学历']}}
 assert local_brief(legacy,person)['job']==legacy['anonymous_job']
 with pytest.raises(SourcingError):local_brief(dict(legacy,confirmed_facts=[]),person)
 brief['job']['requirements']=[' ']
 with pytest.raises(SourcingError):local_brief({},person)


@pytest.mark.parametrize('value',[None,42,{},False])
def test_malformed_fact_save_is_atomic(data,value):
 s,c=data;before=copy.deepcopy(c);b=body(c)
 b['config']['facts']=[{'kind':'education','status':'confirmed','value':value}]
 with pytest.raises(ValueError,match='每条事实'):save_config(s,c,b)
 assert c==before
