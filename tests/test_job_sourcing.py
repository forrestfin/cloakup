import copy
import pytest
from test_agent_workspace import setup,passing_test
from cloakup.job_sourcing import checked,resolve
import cloakup.job_sourcing as js
from cloakup.agent_workspace import case_for,source
from cloakup.task_policy import overlay
from cloakup.scenario_workspace import ScenarioWorkspace

@pytest.fixture
def jobs(setup):
 lab,m,t,first=setup
 first['job_sourcing']={'greeting':'您好，想交流招聘交付岗位。','outreach_terms':['招聘','人才交付'],'recommend_filters':['本科','5-10年'],'must_haves':[]};m.cases.save(first)
 second=m.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=engineering')
 m.cases.bind_job(second,{'title':'研发工程师','requirements':'负责分布式系统研发。'})
 second['anonymous_job']={'role':'研发工程师','requirements':['负责分布式系统研发。']};m.cases.set_autonomy(second,True,source='test')
 second['job_sourcing']={'greeting':'您好，想交流分布式研发岗位。','outreach_terms':['分布式','后端'],'recommend_filters':['硕士','10年以上'],'must_haves':[]};m.cases.save(second)
 cfg=copy.deepcopy(t['config']);cfg['case_ids']=[first['id'],second['id']];cfg['greeting']='遗留任务话术';cfg['execution']['outreach_terms']=['旧的共用词'];cfg['recommend_filters']=['博士']
 t=m.definitions.save({'expected_revision':t['revision'],'config':cfg},t['id'])
 return lab,m,t,first,second

def test_task_overlay_never_overwrites_job_business_settings(jobs):
 lab,m,t,a,b=jobs
 for case in (a,b):
  live=m.cases.load(case['id']);own=case['job_sourcing']
  assert live['desired_greeting']==own['greeting'] and live['execution']['outreach_terms']==own['outreach_terms'] and live['recommend_filters']==own['recommend_filters']
  assert live['job']['snapshot']['requirements']==case['job']['snapshot']['requirements']
 cfg=copy.deepcopy(t['config']);cfg['execution']['daily_new_limit']=7;cfg['greeting']='另一个遗留任务值'
 t=m.definitions.save({'expected_revision':t['revision'],'config':cfg},t['id'])
 assert m.cases.load(a['id'])['desired_greeting']==a['job_sourcing']['greeting']
 assert m.cases.load(b['id'])['execution']['daily_new_limit']==7
 assert m.cases.load(b['id'])['execution']['outreach_terms']==['分布式','后端']

def test_job_profiles_and_jd_enter_each_execution_context_separately(jobs):
 lab,m,t,a,b=jobs;d=lab.draft(t['id'],{})
 for case in (a,b):
  runtime=case_for(d['bundle'],case['id'])
  assert runtime['job_sourcing']==case['job_sourcing']
  assert runtime['job']['snapshot']['requirements']==case['job']['snapshot']['requirements']
  assert runtime['desired_greeting']==case['job_sourcing']['greeting']
 assert case_for(d['bundle'],a['id'])['execution']['outreach_terms']!=case_for(d['bundle'],b['id'])['execution']['outreach_terms']

def test_publishing_one_job_changes_no_other_job(jobs):
 lab,m,t,a,b=jobs;d=lab.draft(t['id'],{});bundle=copy.deepcopy(d['bundle']);before_b=copy.deepcopy(next(s for s in bundle['sources'] if s['case_id']==b['id']))
 one=next(s for s in bundle['sources'] if s['case_id']==a['id']);one['sourcing']['greeting']='您好，交流高端人才交付的机会。';one['sourcing']['outreach_terms']=['高端招聘'];one['sourcing']['recommend_filters']=['本科']
 d=lab.draft(t['id'],{'draft_id':d['id'],'expected_revision':d['revision'],'bundle':bundle});test=passing_test(lab,d)
 lab.publish(t['id'],{'draft_id':d['id'],'expected_revision':d['revision'],'test_id':test['id']})
 assert m.cases.load(a['id'])['desired_greeting']==one['sourcing']['greeting']
 assert m.cases.load(b['id'])['job_sourcing']==before_b['sourcing']
 assert m.cases.load(b['id'])['job']['snapshot']==before_b['job']['snapshot']
 assert m.definitions.get(t['id'])['config']==t['config']

def test_generic_template_application_preserves_every_job_profile(jobs):
 lab,m,t,a,b=jobs;s=ScenarioWorkspace(m);template=s.catalog()['templates'][0];template['policy']['greeting_template']='新的通用参考，不是岗位正文';bundle=s.compose(template,t)
 for case in (a,b):assert next(v for v in bundle['sources'] if v['case_id']==case['id'])['sourcing']==case['job_sourcing']
 assert bundle['config']['greeting']==t['config']['greeting']

def test_old_bundle_sources_upgrade_without_losing_effective_job_values(jobs):
 lab,m,t,a,b=jobs;d=lab.draft(t['id'],{});old=copy.deepcopy(d['bundle'])
 for value in old['sources']:value.pop('sourcing')
 normalized=lab.normalize(t['id'],old)
 assert normalized['sources'][0]['sourcing']==a['job_sourcing'] and normalized['sources'][1]['sourcing']==b['job_sourcing']

def test_profile_validation_does_not_accept_unknown_fields_or_filters():
 case={'job':{'label':'研发岗位'}};p={'greeting':'您好，{{岗位名称}}','outreach_terms':['研发','研发'],'recommend_filters':['本科']}
 assert checked(p,case)['outreach_terms']==['研发']
 for bad in ({**p,'shared':True},{**p,'recommend_filters':['未知条件']},{**p,'outreach_terms':[1]}):
  with pytest.raises(Exception):checked(bad,case)

def test_checked_accepts_missing_must_haves(): # 11-27 旧版本 sourcing 无必须项键
 case={'job':{'label':'研发岗位'}}
 out=js.checked({'greeting':'您好','outreach_terms':[],'recommend_filters':[]},case)
 assert out['must_haves']==[]
 with pytest.raises(ValueError):js.checked({'greeting':'您好','outreach_terms':[]},case)

def test_must_haves_validation():
 items=js.checked_must_haves([{'text':' 有 SQE／供应商质量相关工作经历 ','source':'client_feedback','note':'客户 11-27'}])
 assert items[0]['text']=='有 SQE／供应商质量相关工作经历' and items[0]['id'].startswith('mh_')
 assert len(js.checked_must_haves([{'text':'甲','source':'jd'},{'text':' 甲','source':'jd'}]))==1
 with pytest.raises(ValueError):js.checked_must_haves([{'text':'x'*61,'source':'jd'}])
 with pytest.raises(ValueError):js.checked_must_haves([{'text':f'条件{i}','source':'jd'} for i in range(11)])
 with pytest.raises(ValueError):js.checked_must_haves([{'text':'a','source':'other'}])
 with pytest.raises(ValueError):js.checked_must_haves([{'text':'a','source':'jd','note':'n'*121}])

def test_must_haves_reject_duplicate_ids(): # 11-27 评审：不同文字共用同一标识，初筛结论会对错条
 with pytest.raises(ValueError,match='岗位必须项标识重复'):js.checked_must_haves([{'id':'mh_1','text':'甲','source':'jd'},{'id':'mh_1','text':'乙','source':'jd'}])
 assert len(js.checked_must_haves([{'id':'mh_1','text':'甲','source':'jd'},{'id':'mh_1','text':'甲','source':'jd'}]))==1

def test_revision_ignores_note_and_order():
 a=[{'id':'mh_1','text':'甲','source':'jd','note':'x'},{'id':'mh_2','text':'乙','source':'jd'}]
 b=[{'id':'mh_2','text':'乙','source':'jd'},{'id':'mh_1','text':'甲','source':'jd','note':'y'}]
 assert js.must_haves_revision(a)==js.must_haves_revision(b)!=js.must_haves_revision(a[:1])
 assert js.must_haves_revision([])==''

def test_apply_and_resolve_carry_must_haves():
 case={'job':{'label':'研发岗位'}};p={'greeting':'您好','outreach_terms':[],'recommend_filters':[],'must_haves':[{'text':'有分布式经验','source':'jd'}]}
 js.apply(case,p);assert case['job_sourcing']['must_haves'][0]['text']=='有分布式经验'
 assert js.resolve(case)['must_haves']==case['job_sourcing']['must_haves']

@pytest.mark.parametrize('agent',['planner','executor'])
async def test_agent_job_patch_is_scoped_partial_and_only_changes_draft(jobs,monkeypatch,agent):
 import json
 from types import SimpleNamespace as NS
 import cloakup.agent_workspace as aw
 lab,m,t,a,b=jobs;d=lab.draft(t['id'],{});session=lab.session(t['id'],{'draft_id':d['id'],'agent':agent})
 seen=[]
 class Engine:
  client=NS(raw=NS(base_url='https://ark.cn-beijing.volces.com/api/'));last_trace={}
  async def json(self,**kw):
   data=json.loads(kw['content']);seen.append(data)
   assert 'greeting' not in data['task_config'] and 'recommend_filters' not in data['task_config']
   assert 'outreach_terms' not in data['task_config']['execution']
   assert len(data['facts'])==2 and all(v['job_configuration']['scope']=='per_job' for v in data['facts'])
   assert a['job_sourcing']['greeting'] not in kw['content']
   return {'reply':'仅调整指定岗位首聊，尚未发布。','config_patch':{},'source_patches':[{'case_id':a['id'],'sourcing':{'greeting':'您好，欢迎了解人才交付机会。'}}],'plan':None,'tool_request':None}
 monkeypatch.setattr(aw,'get_harness',lambda *args:Engine())
 await lab.chat(t['id'],session['id'],{'expected_revision':1,'message':'仅调整指定岗位首聊，不改其他字段'})
 updated=m.db.get('agent_draft',d['id'])['bundle'];one=next(s for s in updated['sources'] if s['case_id']==a['id']);two=next(s for s in updated['sources'] if s['case_id']==b['id'])
 assert one['sourcing']=={**a['job_sourcing'],'greeting':'您好，欢迎了解人才交付机会。'}
 assert two['sourcing']==b['job_sourcing'] and updated['config']==d['bundle']['config']
 assert m.cases.load(a['id'])['job_sourcing']==a['job_sourcing'] and len(seen)==1

async def test_agent_cannot_reintroduce_task_level_job_keywords(jobs,monkeypatch):
 from types import SimpleNamespace as NS
 import cloakup.agent_workspace as aw
 lab,m,t,a,b=jobs;d=lab.draft(t['id'],{});session=lab.session(t['id'],{'draft_id':d['id'],'agent':'planner'})
 class Engine:
  client=NS(raw=NS(base_url='https://ark.cn-beijing.volces.com/api/'));last_trace={}
  async def json(self,**kw):return {'reply':'修改任务关键词','config_patch':{'execution':{'outreach_terms':['错误共用词']}},'source_patches':[],'plan':None,'tool_request':None}
 monkeypatch.setattr(aw,'get_harness',lambda *args:Engine())
 with pytest.raises(ValueError,match='职业关键词属于岗位'):await lab.chat(t['id'],session['id'],{'expected_revision':1,'message':'解释岗位配置'})
 assert m.db.get('agent_draft',d['id'])==d


def test_search_preset_stays_local_and_survives_saves_and_release_loads(jobs):
 # 12-04 管理员：岗位页“猎聘搜索条件”（job_sourcing.search_preset）只存在本机岗位上，不进寻访配置与发布快照（不改发布签名、不走隔离验收）；
 # 保存岗位配置、按生效版本加载岗位（CaseStore.load 用快照里的 sourcing 覆盖）都不能把它冲掉。
 lab,m,t,a,b=jobs
 preset={'fixed':{'years':[7,50]},'note':'优先猎头公司出身'}
 assert js.PRESET in js.LOCAL_KEYS and js.DRAFTS in js.LOCAL_KEYS
 profile={**a['job_sourcing'],js.PRESET:preset}
 assert js.PRESET not in checked(profile,a)
 case={'job':{'label':'研发岗位'},'job_sourcing':{js.PRESET:preset}}
 js.apply(case,{'greeting':'您好','outreach_terms':[],'recommend_filters':[],'must_haves':[]})
 assert case['job_sourcing'][js.PRESET]==preset
 live=m.cases.load(a['id']);live['job_sourcing'][js.PRESET]=preset;m.cases.save(live)
 d=lab.draft(t['id'],{})
 assert all(js.PRESET not in (s.get('sourcing') or {}) for s in d['bundle']['sources'])
 test=passing_test(lab,d);lab.publish(t['id'],{'draft_id':d['id'],'expected_revision':d['revision'],'test_id':test['id']})
 assert m.cases.load(a['id'])['job_sourcing'][js.PRESET]==preset and js.PRESET not in m.cases.load(b['id'])['job_sourcing']


def test_greeting_alternates_are_checked_and_stay_local_12_09(jobs):
 # 12-09 管理员：猎聘招呼语轮换。备用招呼语（job_sourcing.greeting_alternates，最多 2 句）由管理员在猎聘预存、原文填到岗位页；
 # 与搜索条件一样只存在本机岗位上，保存配置、发布、按生效版本加载都不冲掉。
 lab,m,t,a,b=jobs
 case={'job':{'label':'研发岗位'},'desired_greeting':'您好，方便聊聊吗'}
 assert js.checked_alternates([' 看到您的经历，想和您聊聊 ','看到您的经历，想和您聊聊','您好，方便聊聊吗'],case)==['看到您的经历，想和您聊聊']
 for bad,match in [('x','列表'),(['a','b','c'],'最多 2 句'),([''],'1 至 100 字'),(['字'*101],'1 至 100 字'),([1],'文字')]:
  with pytest.raises(ValueError,match=match):js.checked_alternates(bad,case)
 # 12-18 与线上口径一致：首聊招呼语不做联系方式拦截，备用句可以带网址。
 assert js.checked_alternates(['详情见 www.example-site.com 方便聊聊吗'],case)==['详情见 www.example-site.com 方便聊聊吗']
 assert js.ALTERNATES in js.LOCAL_KEYS and js.KEPT==(js.PRESET,js.ALTERNATES)
 assert js.greeting_choices({**case,'job_sourcing':{js.ALTERNATES:['甲','乙']},js.UNAVAILABLE:['乙']})==['您好，方便聊聊吗','甲']
 assert js.greeting_choices(case)==['您好，方便聊聊吗'] and js.greeting_choices({'job':{'label':'x'}})==[]
 live=m.cases.load(a['id']);live['job_sourcing'][js.ALTERNATES]=['甲'];m.cases.save(live)
 d=lab.draft(t['id'],{})
 assert all(js.ALTERNATES not in (s.get('sourcing') or {}) for s in d['bundle']['sources'])
 test=passing_test(lab,d);lab.publish(t['id'],{'draft_id':d['id'],'expected_revision':d['revision'],'test_id':test['id']})
 assert m.cases.load(a['id'])['job_sourcing'][js.ALTERNATES]==['甲']
