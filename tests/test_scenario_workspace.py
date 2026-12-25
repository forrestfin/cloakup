import asyncio,copy,json,uuid
from types import SimpleNamespace as NS
import pytest
from test_agent_workspace import setup,passing_test
from cloakup.scenario_workspace import ScenarioWorkspace,DEFAULT_POLICY
from cloakup.task_policy import overlay

@pytest.fixture
def scene(setup):
 lab,m,t,c=setup
 s=ScenarioWorkspace(m);m.scenario_workspace=s
 return s,lab,m,t,c

def test_bootstrap_abstracts_jobs_without_changing_task(scene):
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0]
 assert c['job']['label'] not in json.dumps(template,ensure_ascii=False)
 assert m.definitions.get(t['id'])==t
 assert not s.catalog()['bindings']
 assert set(template['policy']['execution'])==set(DEFAULT_POLICY['execution'])
 assert any(item['engine']=='liepin_sourcing' for item in s.catalog()['available'])

def test_save_cas_and_scope_guard(scene):
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0];policy=copy.deepcopy(template['policy']);policy['instructions']='针对招聘顾问，先回复再索取简历'
 saved=s.save(template['id'],{'expected_revision':1,'policy':policy})
 assert saved['revision']==2 and '{{岗位名称}}' in saved['policy']['instructions']
 with pytest.raises(ValueError,match='修改'):s.save(template['id'],{'expected_revision':1,'policy':policy})
 policy['execution']['daily_new_limit']=20
 with pytest.raises(ValueError,match='通用'):s.save(template['id'],{'expected_revision':2,'policy':policy})
 assert m.definitions.get(t['id'])==t

def test_contexts_are_role_mode_and_fact_snapshot_isolated(scene):
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0];ident=template['id']
 planner=s.session(ident,{'agent':'planner'});executor=s.session(ident,{'agent':'executor'})
 assert planner['mode']=='discuss' and 'facts' not in planner
 facts=copy.deepcopy(executor['facts']);facts['location']='支持远程办公'
 s.test_context(ident,{'expected_revision':1,'facts':facts})
 assert s.db.get('scenario_session',executor['id'])['facts']['location']!='支持远程办公'
 assert s.session(ident,{'agent':'executor'})['facts']['location']=='支持远程办公'
 with pytest.raises(ValueError):s.session(ident,{'agent':'planner','mode':'simulate'})

def test_composition_preserves_task_local_parameters_and_jobs(scene):
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0];prior=lab.db.get('agent_bundle',lab.bootstrap(t['id'])['version_id'])['bundle'];bundle=s.compose(template,t)
 for key in ('name','schedule','notifications','case_ids','recommend_filters'):
  assert bundle['config'][key]==prior['config'][key]
 assert bundle['sources']==prior['sources']
 case=overlay(copy.deepcopy(c),{'id':t['id'],'revision':t['revision'],'config':bundle['config']})
 assert case['desired_greeting']==c.get('desired_greeting','') # Generic template cannot replace a job greeting.

async def test_discussion_sends_no_production_job_and_keeps_roles_isolated(scene,monkeypatch):
 import cloakup.scenario_workspace as mod
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0];ident=template['id'];seen=[]
 class Engine:
  client=NS(raw=NS(base_url='https://ark.cn-beijing.volces.com/api/v3'));last_trace={'runtime':'deepseek-harness'}
  async def json(self,**kw):
   seen.append(json.loads(kw['content']));return {'reply':'已调整通用推进方式','policy_patch':{'instructions':'先理解上下文，再自然推进'}}
 monkeypatch.setattr(mod,'get_harness',lambda *a:Engine());monkeypatch.setattr(mod,'LLM',lambda v:v)
 p=s.session(ident,{'agent':'planner'});x=s.session(ident,{'agent':'executor','mode':'discuss'})
 for text in ['请先回答问题','再索取简历']:
  result=await s.chat(ident,{'session_id':p['id'],'expected_revision':p['revision'],'message':text});p=result['session']
 await s.chat(ident,{'session_id':x['id'],'expected_revision':1,'message':'讨论沟通原则'})
 assert len(p['messages'])==4 and len(seen[-1]['dialogue'])==1
 assert c['job']['label'] not in json.dumps(seen,ensure_ascii=False)
 assert t['id'] not in json.dumps(seen) and m.definitions.get(t['id'])==t
 assert s.db.revision('scenario_session',p['id'])==p['revision']

async def test_multiturn_simulation_uses_only_synthetic_facts_and_no_writes(scene,monkeypatch):
 import cloakup.scenario_workspace as mod
 s,lab,m,t,c=scene;ident=s.catalog()['templates'][0]['id'];seen=[]
 async def simulate(bundle,fixtures,*args):
  seen.append((bundle,fixtures));return {'outcomes':[{'actual_route':'continue','action':'ask_resume','answer':{'text':'您好，方便发份简历吗？','sources':[]}}],'real_writes':0}
 monkeypatch.setattr(mod,'simulate_bundle',simulate)
 session=s.session(ident,{'agent':'executor'})
 for text in ['可以聊聊吗','好的']:
  result=await s.chat(ident,{'session_id':session['id'],'expected_revision':session['revision'],'message':text});session=result['session']
 assert len(seen[-1][1][0]['messages'])==3 and result['real_writes']==0
 assert seen[0][0]['sources'][0]['case_id']=='scenario-synthetic'
 assert c['id'] not in json.dumps(seen) and c['job']['label'] not in json.dumps(seen,ensure_ascii=False)
 assert s.db.revision('scenario_session',session['id'])==3
 assert m.definitions.get(t['id'])==t

async def test_apply_validates_before_publishing_and_does_not_start(scene,monkeypatch):
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0]
 def test_start(tid,body):
  d=s.db.get('agent_draft',body['draft_id']);r=passing_test(lab,d);r['id']=uuid.uuid4().hex;s.db.put('agent_test',r['id'],r)
  lab.workers[r['id']]=asyncio.create_task(asyncio.sleep(0));return r
 monkeypatch.setattr(lab,'start_test',test_start)
 job=s.apply(template['id'],{'expected_revision':1,'task_ids':[t['id']]});await s.workers[job['id']]
 done=s.db.get('scenario_apply',job['id'])
 assert done['status']=='applied',done
 assert s.db.get('scenario_binding',t['id'])['template_id']==template['id']
 assert m.account_execution.members()[0]['status']=='paused'
 assert m.definitions.get(t['id'])['config']['schedule']==t['config']['schedule']

async def test_failed_validation_keeps_live_config(scene,monkeypatch):
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0]
 def test_start(tid,body):
  r={'id':uuid.uuid4().hex,'status':'failed','result':{'outcomes':[]}};s.db.put('agent_test',r['id'],r);lab.workers[r['id']]=asyncio.create_task(asyncio.sleep(0));return r
 monkeypatch.setattr(lab,'start_test',test_start)
 job=s.apply(template['id'],{'expected_revision':1,'task_ids':[t['id']]});await s.workers[job['id']]
 assert s.db.get('scenario_apply',job['id'])['status']=='failed'
 assert m.definitions.get(t['id'])==t and not s.catalog()['bindings']

async def test_unexpected_apply_error_is_logged_and_says_validation_never_started_12_24(scene,monkeypatch):
 # 12-24 现场：建草案时程序出错，页面只说“请查看各任务验证记录”，而验证根本没开始，日志里也没有。
 import cloakup.logbook as logbook
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0];seen=[]
 monkeypatch.setattr(logbook,'exception',lambda category,exc,**fields:seen.append((category,type(exc).__name__,fields)))
 def broken(tid,body):raise AttributeError('boom')
 monkeypatch.setattr(lab,'draft',broken)
 job=s.apply(template['id'],{'expected_revision':1,'task_ids':[t['id']]});await s.workers[job['id']]
 done=s.db.get('scenario_apply',job['id'])
 assert done['status']=='failed' and '隔离验收还没有开始' in done['error'] and 'AttributeError' in done['error']
 assert seen==[('error','AttributeError',{'type':'scenario_apply_failed','apply_id':job['id'],'template_id':template['id'],'task_ids':[t['id']]})]

def test_running_and_incompatible_tasks_cannot_apply(scene):
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0]
 m.account_execution.set_task(t['id'],[c['id']],'running')
 with pytest.raises(ValueError,match='暂停'):s.apply(template['id'],{'expected_revision':1,'task_ids':[t['id']]})
 assert not s.catalog()['applications']

async def test_multiple_jobs_in_one_task_keep_own_sources(scene,monkeypatch):
 # 一个网站 + 一个场景只有一个任务；多个岗位作为任务参数并存，各自事实不串。
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0]
 second=m.cases.create('https://www.zhipin.com/web/chat/job-list');m.cases.bind_job(second,{'title':'人才顾问','requirements':'负责人才管理。'})
 second['anonymous_job']={'role':'人才顾问','requirements':['负责人才管理。']};m.cases.set_autonomy(second,True,source='test');m.cases.save(second)
 t=m.definitions.save({'expected_revision':t['revision'],'config':{**copy.deepcopy(t['config']),'case_ids':[c['id'],second['id']]}},t['id'])
 def start(tid,body):
  d=s.db.get('agent_draft',body['draft_id']);r=passing_test(lab,d);r['id']=uuid.uuid4().hex;s.db.put('agent_test',r['id'],r);lab.workers[r['id']]=asyncio.create_task(asyncio.sleep(0));return r
 monkeypatch.setattr(lab,'start_test',start)
 job=s.apply(template['id'],{'expected_revision':1,'task_ids':[t['id']]});await s.workers[job['id']]
 assert s.db.get('scenario_apply',job['id'])['status']=='applied'
 release=s.db.get('agent_release',t['id']);bundle=s.db.get('agent_bundle',release['version_id'])['bundle']
 assert m.definitions.get(t['id'])['config']['case_ids']==[c['id'],second['id']]
 assert {src['case_id']:src['job']['label'] for src in bundle['sources']}=={c['id']:c['job']['label'],second['id']:second['job']['label']}
 assert len(s.catalog()['versions'])==1 and len(s.catalog()['bindings'])==1


def test_new_job_in_draft_is_covered_by_source_cas(scene):
 s,lab,m,t,c=scene
 second=m.cases.create('https://www.zhipin.com/web/chat/job-list');m.cases.bind_job(second,{'title':'人才顾问','requirements':'负责人才管理。'})
 second['anonymous_job']={'role':'人才顾问','requirements':['负责人才管理。']};m.cases.save(second)
 from cloakup.agent_workspace import source
 d=lab.draft(t['id'],{});bundle=copy.deepcopy(d['bundle']);bundle['config']['case_ids'].append(second['id']);bundle['sources'].append(source(second))
 d=lab.draft(t['id'],{'draft_id':d['id'],'expected_revision':d['revision'],'bundle':bundle})
 assert second['id'] in d['base_source_digests']

async def test_failed_validation_keeps_the_single_task_unchanged(scene,monkeypatch):
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0]
 def start(tid,body):
  d=s.db.get('agent_draft',body['draft_id']);r=passing_test(lab,d);r['id']=uuid.uuid4().hex;r['status']='failed'
  s.db.put('agent_test',r['id'],r);lab.workers[r['id']]=asyncio.create_task(asyncio.sleep(0));return r
 monkeypatch.setattr(lab,'start_test',start)
 job=s.apply(template['id'],{'expected_revision':1,'task_ids':[t['id']]});await s.workers[job['id']]
 assert s.db.get('scenario_apply',job['id'])['status']=='failed'
 assert m.definitions.get(t['id'])==t and not s.catalog()['bindings']

def test_simulation_uses_job_owned_profile_not_task_greeting(scene):
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0]
 bundle=s.synthetic_bundle(template,{'role':'测试研发岗位','duties':'研发分布式系统'})
 profile=bundle['sources'][0]['sourcing']
 assert profile['greeting']==template['policy']['greeting_template']
 assert profile['outreach_terms']==[] and profile['recommend_filters']==[]
 assert bundle['config']['greeting']==''
 from cloakup.agent_workspace import case_for
 assert '测试研发岗位' in case_for(bundle,'scenario-synthetic')['desired_greeting']


# 11-29 批次 1 终审：猎聘默认网站改为 h.liepin.com 后，线上已有的 www.liepin.com 模板（旧记录可能没有 engine）
# 仍是同一个已登记场景：不能再建第二份模板，也不能另起一份；同场景的任务仍可应用。
LEGACY_LIEPIN={'website':'https://www.liepin.com','scenario':'候选人寻访与跟进','name':'猎聘 · 脱敏寻访'}

@pytest.mark.parametrize('engine',[None,'liepin_sourcing'])
def test_existing_liepin_template_blocks_duplicate_on_new_default_site(scene,engine):
 s,lab,m,t,c=scene;s.bootstrap()
 legacy={'id':'legacy-liepin',**LEGACY_LIEPIN,**({'engine':engine} if engine else {})};s.db.put('scenario_template',legacy['id'],legacy,expected=0)
 with pytest.raises(ValueError,match='该网站与场景已有场景模板，请直接使用它'):s.create({'website':'https://h.liepin.com/','scenario':'候选人寻访与跟进','name':'猎聘 · 脱敏寻访'})
 assert [x['id'] for x in s.db.list('scenario_template') if 'liepin' in x['website']]==['legacy-liepin']
 task={'id':'liepin-task','config':{'engine':'liepin_sourcing','website':'https://h.liepin.com/','scenario':'候选人寻访与跟进','execution':{}}}
 assert s.compatible(legacy,task)
 assert not s.compatible(legacy,{'id':'boss','config':{**task['config'],'engine':'boss_sourcing','website':'https://www.zhipin.com/'}})
 listed=m.definitions.list;m.definitions.list=lambda:listed()+[task]
 try:s.bootstrap()
 finally:m.definitions.list=listed
 assert [x['id'] for x in s.db.list('scenario_template') if 'liepin' in x['website']]==['legacy-liepin']

def test_boss_template_still_blocks_duplicate_and_other_scenario_text_is_allowed(scene):
 s,lab,m,t,c=scene;s.bootstrap()
 with pytest.raises(ValueError,match='该网站与场景已有场景模板'):s.create({'website':'https://www.zhipin.com/','scenario':t['config']['scenario']})
 assert s.create({'website':'https://h.liepin.com/','scenario':'候选人寻访与跟进'})['engine']=='liepin_sourcing'

def test_scenario_page_matches_legacy_liepin_template_by_registered_scenario():
 import shutil,subprocess
 from pathlib import Path
 node=shutil.which('node')
 if not node:pytest.skip('node unavailable')
 source=Path('cloakup/web/agents.js').read_text()
 harness=r'''
const document={addEventListener(){}};const ui={};const esc=v=>String(v??'');const stamp=()=>'';const pageHead=(a,b,c)=>'';const empty=()=>'';
const state={definitions:[{id:'lp',config:{engine:'liepin_sourcing',website:'https://h.liepin.com/',scenario:'候选人寻访与跟进'}},{id:'bs',config:{engine:'boss_sourcing',website:'https://www.zhipin.com/',scenario:'候选人寻访与跟进'}}],scenario_workspace:{templates:[],sessions:[],test_contexts:[],versions:[],applications:[],bindings:[],available:[{engine:'boss_sourcing',label:'BOSS · 脱敏寻访',website:'https://www.zhipin.com/',scenario:'候选人寻访与跟进',hosts:['zhipin.com']},{engine:'liepin_sourcing',label:'猎聘 · 脱敏寻访',website:'https://h.liepin.com/',scenario:'候选人寻访与跟进',hosts:['liepin.com']}]}};
'''+source+r'''
for(const legacy of [{id:'old',website:'https://www.liepin.com',scenario:'候选人寻访与跟进',name:'猎聘 · 脱敏寻访'},{id:'old',website:'https://www.liepin.com',scenario:'候选人寻访与跟进',name:'猎聘 · 脱敏寻访',engine:'liepin_sourcing'}]){
 state.scenario_workspace.templates=[legacy];const html=scenarioTemplates();
 if(html.includes('data-sc-establish="liepin_sourcing"'))throw Error('liepin offered again');
 if(!html.includes('data-sc-establish="boss_sourcing"'))throw Error('boss pending missing');
 if(!scenarioCompatible(legacy,state.definitions[0]))throw Error('liepin task not compatible');
 if(scenarioCompatible(legacy,state.definitions[1]))throw Error('boss task compatible with liepin');
}
state.scenario_workspace.available=undefined;state.scenario_workspace.templates=[{id:'old',website:'https://www.liepin.com',scenario:'候选人寻访与跟进',name:'x'}];
if(scenarioTemplates().includes('data-sc-establish="liepin_sourcing"'))throw Error('fallback list offers liepin again');
'''
 run=subprocess.run([node,'-e',harness],capture_output=True,text=True,timeout=30)
 assert run.returncode==0,run.stderr


def test_scenario_select_switches_at_once_without_refetching_state():
 # 11-30 管理员：规划端顶部场景下拉“筛选时都没变化”。原来切换走 guarded：先重拉整个 /api/state（线上约 20MB、30 秒）才重画；
 # 另有操作在进行（ui.pending）时这次切换被直接丢掉。场景切换只是页面选择：没有未保存的编辑时立即切换、立即重画，不请求接口。
 import shutil,subprocess
 from pathlib import Path
 node=shutil.which('node')
 if not node:pytest.skip('node unavailable')
 source=Path('cloakup/web/agents.js').read_text()
 harness=r'''
const handlers=[];const document={addEventListener(t,f){handlers.push([t,f]);}};const ui={pending:true};let renders=0,calls=0,guards=0;
const esc=v=>String(v??'');const stamp=()=>'';const pageHead=()=>'';const empty=()=>'';function render(){renders++;}async function api(){calls++;return {};}async function guarded(fn){guards++;}
const store={};const localStorage={getItem:k=>store[k]??null,setItem:(k,v)=>{store[k]=v;}};
const state={definitions:[],scenario_workspace:{templates:[{id:'b',name:'BOSS'},{id:'l',name:'猎聘'}],sessions:[],test_contexts:[],versions:[],applications:[],bindings:[]}};
'''+source+r'''
ui.scenarioId='b';
for(const [t,f] of handlers)if(t==='change')f({target:{id:'scenario-select',value:'l',matches:()=>false}});
if(ui.scenarioId!=='l')throw Error('did not switch: '+ui.scenarioId);
if(renders<1)throw Error('not re-rendered');
if(calls||guards)throw Error('switch went through the network: calls='+calls+' guards='+guards);
if(store['cloakup-scenario']!=='l')throw Error('choice not remembered');
'''
 run=subprocess.run([node,'-e',harness],capture_output=True,text=True,timeout=30)
 assert run.returncode==0,run.stderr


def test_must_have_editor_shows_jd_drafts_marked_pending():
 # 11-30 猎聘外联演练 Task 4：读到 JD 后生成的必须项草稿在编辑框里标“来自 JD，待确认”，核对保存后才生效；
 # 猎聘岗位另有“重读 JD”（登记 jd_read 代办，执行器安全点读取），BOSS 岗位不显示。
 import shutil,subprocess
 from pathlib import Path
 node=shutil.which('node')
 if not node:pytest.skip('node unavailable')
 source=Path('cloakup/web/agents.js').read_text()
 harness=r'''
const handlers=[];const document={addEventListener(t,f){handlers.push([t,f]);},getElementById(){return null;}};const ui={forms:{}};const calls=[],notes=[];
const esc=v=>String(v??'');const stamp=()=>'';const pageHead=()=>'';const empty=()=>'';function render(){}async function api(url,body){calls.push([url,body]);return {};}
async function guarded(fn){await fn();}function notify(t){notes.push(t);}const readonlyTask=t=>t.config.engine==='liepin_sourcing';
const drafts=[{id:'mh_d1',text:'五年以上相关经验',source:'jd',note:'',added_at:1}];
const lp={id:'c-lp',platform:'liepin',job:{label:'猎聘岗位'},job_sourcing:{must_haves:[{id:'mh_a',text:'已有条件',source:'client_feedback',note:''}],must_have_drafts:drafts}};
const bs={id:'c-bs',platform:'boss',job:{label:'BOSS 岗位'},job_sourcing:{must_haves:[],must_have_drafts:[]}};
const state={definitions:[{id:'lpt',config:{engine:'liepin_sourcing',case_ids:['c-lp']}},{id:'bst',config:{engine:'boss_sourcing',case_ids:['c-bs']}}],cases:[lp,bs],scenario_workspace:{templates:[],sessions:[],test_contexts:[],versions:[],applications:[],bindings:[]}};
'''+source+r'''
const [lpt,bst]=state.definitions;
let html=mustHavePanel(lpt,lp);
if(!html.includes('五年以上相关经验')||!html.includes('来自 JD，待确认'))throw Error('drafts not shown as pending: '+html);
if(!html.includes('data-jd-reread="c-lp"'))throw Error('liepin reread button missing');
if(mustHavePanel(bst,bs).includes('data-jd-reread'))throw Error('boss shows reread');
if(mustHavePanel(bst,bs).includes('来自 JD，待确认'))throw Error('boss shows drafts');
const el=(data)=>({dataset:data,closest(sel){if(sel==='form')return null;return Object.keys(data).some(k=>sel.includes('[data-'+k.replace(/[A-Z]/g,m=>'-'+m.toLowerCase())+']'))?this:null;}});
const click=data=>{for(const [t,f] of handlers)if(t==='click')f({target:el(data)});};
click({mhEdit:'',task:'lpt',mhCase:'c-lp'});
if(!ui.mustHaveEdit||ui.mustHaveEdit.items.map(v=>v.text).join('|')!=='已有条件|五年以上相关经验')throw Error('edit does not include drafts: '+JSON.stringify(ui.mustHaveEdit));
html=mustHavePanel(lpt,lp);
if(!/第 2 条 <span class="meta">来自 JD，待确认<\/span>/.test(html))throw Error('draft row not marked: '+html);
if(/第 1 条 <span class="meta">来自 JD/.test(html))throw Error('existing row marked as draft');
if(!html.includes('>保存</button>')||html.includes('保存并验收'))throw Error('liepin save is direct, no isolation wording');
if(!mustHavePanel(bst,bs).includes('data-mh-edit'))throw Error('boss panel broken');
// 岗位页：猎聘岗位在所在任务的编辑框里核对；12-07 起还没加入任务时也能在岗位页直接编辑保存（加入时随岗位一起验收），不出“录入客户反馈”（要任务）。
if(!platformMustHaves(lp).includes('data-mh-save'))throw Error('case page has no editor for a liepin job in a task');
const loose={...lp,id:'c-free'};const free=platformMustHaves(loose);
if(!free.includes('来自 JD，待确认')||!free.includes('data-jd-reread="c-free"')||!free.includes('data-mh-edit')||!free.includes('岗位还没加入任务')||free.includes('data-mh-feedback'))throw Error('loose liepin job: '+free);
ui.mustHaveEdit=null;
// fix round 1 Minor 6：猎聘删除确认不说“先验收”，BOSS 照旧。
const asked=[];globalThis.confirm=t=>{asked.push(t);return false;};
click({mhDelete:'mh_a',task:'lpt',mhCase:'c-lp'});
if(!asked[0]||asked[0].includes('验收')||!asked[0].includes('直接生效'))throw Error('liepin delete confirm: '+asked[0]);
bs.job_sourcing.must_haves=[{id:'mh_b',text:'b',source:'jd'}];click({mhDelete:'mh_b',task:'bst',mhCase:'c-bs'});
if(!asked[1]||!asked[1].includes('先验收本岗位'))throw Error('boss delete confirm: '+asked[1]);
click({jdReread:'c-lp',platform:'liepin'});
setTimeout(()=>{
 if(JSON.stringify(calls)!==JSON.stringify([['/api/boss/jobs/jd',{platform:'liepin',case_id:'c-lp'}]]))throw Error('reread call: '+JSON.stringify(calls));
 if(!notes.some(n=>n.includes('已排队，执行器在安全点读取职位 JD')))throw Error('notice: '+JSON.stringify(notes));
},0);
'''
 run=subprocess.run([node,'-e',harness],capture_output=True,text=True,timeout=30)
 assert run.returncode==0,run.stderr


def _passing(s,lab,monkeypatch):
 def start(tid,body):
  d=s.db.get('agent_draft',body['draft_id']);r=passing_test(lab,d);r['id']=uuid.uuid4().hex;s.db.put('agent_test',r['id'],r)
  lab.workers[r['id']]=asyncio.create_task(asyncio.sleep(0));return r
 monkeypatch.setattr(lab,'start_test',start)

async def test_pending_apply_lists_unbound_and_outdated_tasks(scene,monkeypatch):
 # 12-04 管理员“以仓库为准”：方案更新后（或任务还没用上方案）列为待应用；应用后清空；方案再变又待应用。
 from cloakup.scenario_workspace import pending_apply
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0];_passing(s,lab,monkeypatch)
 assert pending_apply(s.db)=={template['id']:[t['id']]}
 job=s.apply(template['id'],{'expected_revision':1,'task_ids':[t['id']]});await s.workers[job['id']]
 assert pending_apply(s.db)=={}
 policy=copy.deepcopy(template['policy']);policy['instructions']='新的沟通策略，先回复再邀请简历'
 s.save(template['id'],{'expected_revision':1,'policy':policy})
 assert pending_apply(s.db)=={template['id']:[t['id']]}

async def test_apply_all_pauses_applies_and_resumes_running_tasks(scene,monkeypatch):
 # 一键应用：先暂停运行中的任务、等安全点，隔离验收通过后发布，再恢复原来在运行的任务；全程记日志。
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0];_passing(s,lab,monkeypatch)
 m.account_execution.set_task(t['id'],[c['id']],'running');resumed=[];logs=[]
 async def start_account_task(tid,actor=None,reason=None):resumed.append((tid,actor,reason));m.account_execution.set_task(tid,[c['id']],'running')
 m.start_account_task=start_account_task
 monkeypatch.setattr('cloakup.logbook.log',lambda category,**f:logs.append(f))
 record=s.apply_all(template['id'],{'expected_revision':1})
 assert record['paused']==[t['id']] and m.account_execution.members()[0]['history'][-1]['reason']=='scheme_apply'
 await s.workers['all:'+template['id']]
 assert s.db.get('scenario_binding',t['id'])['template_id']==template['id']
 assert resumed==[(t['id'],'system','scheme_applied')]
 done=s.db.get('scheme_apply_all',template['id']);assert done['status']=='applied' and done['resumed']==[t['id']]
 assert any(f.get('type')=='scheme_apply_all' and f.get('actor') and f.get('reason') for f in logs)

async def test_apply_all_failure_resumes_on_the_old_version(scene,monkeypatch):
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0]
 def failing(tid,body):
  r={'id':uuid.uuid4().hex,'status':'failed','result':{'outcomes':[]}};s.db.put('agent_test',r['id'],r);lab.workers[r['id']]=asyncio.create_task(asyncio.sleep(0));return r
 monkeypatch.setattr(lab,'start_test',failing)
 m.account_execution.set_task(t['id'],[c['id']],'running');resumed=[]
 async def start_account_task(tid,actor=None,reason=None):resumed.append(tid)
 m.start_account_task=start_account_task
 s.apply_all(template['id'],{'expected_revision':1});await s.workers['all:'+template['id']]
 assert s.db.get('scheme_apply_all',template['id'])['status']=='failed' and resumed==[t['id']] and not s.catalog()['bindings']
 with pytest.raises(ValueError,match='没有待应用'):
  _passing(s,lab,monkeypatch);job=s.apply(template['id'],{'expected_revision':1,'task_ids':[t['id']]})
  await s.workers[job['id']];s.apply_all(template['id'],{'expected_revision':1})

async def test_pending_apply_todo_opens_and_closes(scene,monkeypatch):
 from cloakup.attention import AttentionStore
 s,lab,m,t,c=scene;template=s.catalog()['templates'][0];_passing(s,lab,monkeypatch)
 todo=[x for x in AttentionStore(s.db).reconcile([],[c]) if x['kind']=='scheme_pending_apply']
 assert len(todo)==1 and '1 个任务待应用' in todo[0]['title'] and '应用到全部待更新任务' in todo[0]['detail']
 job=s.apply(template['id'],{'expected_revision':1,'task_ids':[t['id']]});await s.workers[job['id']]
 assert not [x for x in AttentionStore(s.db).reconcile([],[c]) if x['kind']=='scheme_pending_apply' and x.get('status','open')=='open']


def _second_template(s,scenario='候选人寻访与跟进'):
 ident='9'*32;now=1.0
 s.db.put('scenario_template',ident,{'id':ident,'name':'BOSS · 候选人寻访','website':'https://www.zhipin.com','scenario':scenario,'engine':'boss_sourcing','revision':1,
          'policy':copy.deepcopy(DEFAULT_POLICY),'created_at':now,'updated_at':now,'origin':'administrator'})
 s.db.put('scenario_test_context',ident,{'id':ident,'revision':1,'facts':{'role':'示例岗位','location':'','duties':'','requirements':'','compensation':'','faq':''}})
 return s.db.get('scenario_template',ident)

async def test_merge_moves_tasks_to_one_scheme_and_removes_the_other(scene,monkeypatch):
 # 12-04 管理员：一个网站 + 场景一份方案。同网站两份方案合并：目标方案换成来源方案的内容（留历史），任务改到目标场景，
 # 隔离验收通过后发布到目标方案，再删掉来源方案；原来在运行的任务恢复。先给预览，确认后再做。
 s,lab,m,t,c=scene;source=s.catalog()['templates'][0];target=_second_template(s);_passing(s,lab,monkeypatch)
 policy=copy.deepcopy(source['policy']);policy['instructions']='第三版沟通策略，先回复再邀请简历';source=s.save(source['id'],{'expected_revision':1,'policy':policy})
 preview=s.merge_preview(source['id'],target['id'])
 assert preview['tasks']==[{'id':t['id'],'name':t['config']['name'],'status':'paused'}] and '沟通策略' in preview['changed'] and preview['target_scenario']=='候选人寻访与跟进'
 m.account_execution.set_task(t['id'],[c['id']],'running');resumed=[]
 async def start_account_task(tid,actor=None,reason=None):resumed.append(tid)
 m.start_account_task=start_account_task
 s.merge(source['id'],{'target_id':target['id'],'expected_revision':source['revision'],'target_revision':1});await s.workers['merge:'+source['id']]
 assert s.db.get('scheme_merge',source['id'])['status']=='merged',s.db.get('scheme_merge',source['id'])
 merged=s.db.get('scenario_template',target['id']);assert merged['policy']==source['policy'] and merged['revision']==2
 assert m.definitions.get(t['id'])['config']['scenario']=='候选人寻访与跟进' and s.db.get('scenario_binding',t['id'])['template_id']==target['id']
 assert [x['id'] for x in s.db.list('scenario_template')]==[target['id']] and resumed==[t['id']]

async def test_failed_merge_puts_tasks_back(scene,monkeypatch):
 s,lab,m,t,c=scene;source=s.catalog()['templates'][0];target=_second_template(s)
 def failing(tid,body):
  r={'id':uuid.uuid4().hex,'status':'failed','result':{'outcomes':[]}};s.db.put('agent_test',r['id'],r);lab.workers[r['id']]=asyncio.create_task(asyncio.sleep(0));return r
 monkeypatch.setattr(lab,'start_test',failing)
 m.start_account_task=lambda *a,**k:asyncio.sleep(0)
 s.merge(source['id'],{'target_id':target['id'],'expected_revision':1,'target_revision':1});await s.workers['merge:'+source['id']]
 assert s.db.get('scheme_merge',source['id'])['status']=='failed',s.db.get('scheme_merge',source['id'])
 assert m.definitions.get(t['id'])['config']['scenario']==t['config']['scenario'],json.dumps(s.db.get('scheme_merge',source['id']),ensure_ascii=False)
 assert {x['id'] for x in s.db.list('scenario_template')}=={source['id'],target['id']}


def test_adding_a_job_without_anonymous_job_keeps_the_snapshot_field_12_19():
 # 12-19 issue #28 现场：刚绑定的「高端猎聘交付达人」还没有脱敏岗位要求（状态里没有 anonymous_job），在任务参数里加入任务保存时，
 # 页面拼的快照 anonymous_job 是 undefined，JSON 把字段丢掉，后台按“岗位快照字段不完整”拒绝。空值要以 null 带上（12-11 issue #2：空状态合法）。
 import json,shutil,subprocess
 from pathlib import Path
 node=shutil.which('node')
 if not node:pytest.skip('node unavailable')
 source=Path('cloakup/web/agents.js').read_text()
 harness=r'''
const handlers=[];const document={addEventListener(t,f){handlers.push([t,f]);}};const ui={};const sent=[];
const esc=v=>String(v??'');const stamp=()=>'';const pageHead=()=>'';const empty=()=>'';function render(){}function notify(){}
const store={};const localStorage={getItem:k=>store[k]??null,setItem:(k,v)=>{store[k]=v;}};
let done;const finished=new Promise(r=>done=r);
async function guarded(fn){try{await fn();}finally{done();}}
async function api(url,body){sent.push([url,JSON.parse(JSON.stringify(body))]);return {id:'d2',revision:2,bundle:body.bundle};}
class FormData{constructor(form){this.v=form.values;}get(k){return (this.v[k]||[])[0]??null;}getAll(k){return this.v[k]||[];}}
const old={case_id:'c-old',config_revision:1,job_revision:1,job:{label:'qe工程师'},anonymous_job:null,facts:[],faq:[],sourcing:{}};
const fresh={id:'c-new',job:{label:'新绑定岗位',revision:1},anonymous_draft:{facts:[]}};
const state={definitions:[{id:'t1',config:{case_ids:['c-old']}}],cases:[{id:'c-old',job:{label:'qe工程师'},anonymous_job:null},fresh],scenario_workspace:{templates:[],sessions:[],test_contexts:[],versions:[],applications:[],bindings:[]}};
'''+source+r'''
taskScheduleDraft=()=>({id:'d1',revision:1,bundle:{config:{case_ids:['c-old']},sources:[old]}});readTaskPolicy=()=>({});jobSourcingView=()=>({});
const form={id:'task-parameters-form',dataset:{task:'t1'},values:{name:['任务'],goal:['目标'],case_ids:['c-old','c-new']}};
for(const [t,f] of handlers)if(t==='submit')f({target:form,preventDefault(){}});
finished.then(()=>{const draft=sent.find(([u])=>u.endsWith('/draft'));if(!draft)throw Error('draft not saved');
 console.log(JSON.stringify(draft[1].bundle.sources));});
'''
 run=subprocess.run([node,'-e',harness],capture_output=True,text=True,timeout=30)
 assert run.returncode==0,run.stderr
 sources=json.loads(run.stdout.strip().splitlines()[-1])
 keys={'case_id','config_revision','job_revision','job','anonymous_job','facts','faq','sourcing'}
 assert [s['case_id'] for s in sources]==['c-old','c-new'] and all(set(s)==keys for s in sources),sources
 assert sources[1]['anonymous_job'] is None
