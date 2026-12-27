import asyncio
import copy
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from cloakup.agent_workspace import AgentWorkspace,SimulationTools,simulate_bundle,signature,digest,default_fixtures,administrator_text,coverage,validated_cases,assert_release_ready
from cloakup.account_execution import AccountExecution
from cloakup.platform import TaskStore
from cloakup.sourcing import CaseStore,SourcingError
from cloakup.storage import Database
from cloakup.conversation_semantics import APPROVED_HOST,fingerprint


@pytest.fixture
def setup(tmp_path):
    db=Database(tmp_path);cases=CaseStore(tmp_path,db)
    case=cases.create('https://www.zhipin.com/web/chat/job-list');cases.bind_job(case,{'title':'招聘顾问','requirements':'负责人才寻访与交付。支持远程协作。'})
    case['anonymous_job']={'role':'招聘顾问','requirements':['支持远程协作。','负责人才寻访与交付。']};cases.set_autonomy(case,True,source='test')
    case['faq']=[{'question':'薪酬结构','answer':'固定底薪加绩效工资和提成，整体方案合理、有竞争力。','variants':[],'enabled':True}];cases.save(case)
    store=TaskStore(db);task=store.save({'config':{'name':'寻访任务','website':'https://www.zhipin.com/','scenario':'寻访','goal':'持续取得简历','engine':'boss_sourcing','case_ids':[case['id']]}})
    account=AccountExecution(db);account.set_task(task['id'],[case['id']],'paused')
    db.put('disclosure_consent','recruiting-conversation',{'enabled':True,'mode':'anonymous_conversation','host':APPROVED_HOST})
    manager=NS(root=tmp_path,db=db,cases=cases,definitions=store,account_execution=account,model_client=lambda:None,
               task_plan_records=lambda:db.list('plan'),busy=lambda:None,planning=NS(definition=lambda tid:{'planning_context':{'revision':0}}))
    lab=AgentWorkspace(manager);manager.agent_workspace=lab
    yield lab,manager,task,case
    for worker in lab.workers.values():worker.cancel()


def test_draft_isolated_and_direct_live_config_cannot_bypass_release(setup):
    lab,m,t,c=setup;before=m.definitions.get(t['id']);oldcase=m.db.get('case',c['id'])
    draft=lab.draft(t['id'],{})
    bundle=copy.deepcopy(draft['bundle']);bundle['config']['goal']='新目标仍只保存在草案'
    changed=lab.draft(t['id'],{'draft_id':draft['id'],'expected_revision':1,'bundle':bundle})
    assert changed['revision']==2 and m.definitions.get(t['id'])==before and m.db.get('case',c['id'])==oldcase
    with pytest.raises(ValueError,match='草案已变化'):lab.draft(t['id'],{'draft_id':draft['id'],'expected_revision':1,'bundle':bundle})
    with pytest.raises(ValueError,match='验证后发布'):m.definitions.save({'expected_revision':before['revision'],'config':bundle['config']},t['id'])
    from cloakup.job_config import save_config,view_config
    with pytest.raises(Exception,match='验证后发布'):save_config(m.cases,m.cases.load(c['id']),{'expected_revision':m.cases.load(c['id'])['config_revision'],'config':view_config(m.cases.load(c['id']))})


async def test_simulation_tools_cannot_reach_real_transports():
    tools=SimulationTools();result=await tools.run('ask_resume',{})
    assert result.detail['simulation'] and result.detail['real_write'] is False
    for action in ('send_message','browser.click','lark.send','shell','publish'):
        with pytest.raises(ValueError):await tools.run(action,{})
    assert len(tools.calls)==1


def passing_test(lab,draft,mode='validate'):
    record={'id':'a'*32,'task_id':draft['task_id'],'draft_id':draft['id'],'draft_revision':draft['revision'],'signature':draft['signature'],'mode':mode,'status':'passed',
            'fixtures':default_fixtures(draft['bundle']),
            'result':{'passed':True,'real_writes':0,'outcomes':[{'fixture_id':f['id'],'passed':True,'harness_trace':{'runtime':'deepseek-harness'}} for f in default_fixtures(draft['bundle'])]},'created_at':1,
            'bundle':copy.deepcopy(draft['bundle']),'covered':coverage(draft['bundle']),'case_ids':list(draft['bundle']['config']['case_ids'])}
    lab.db.put('agent_test',record['id'],record);return record


def test_publish_requires_current_validation_paused_task_and_is_atomic(setup):
    lab,m,t,c=setup;draft=lab.draft(t['id'],{})
    bundle=copy.deepcopy(draft['bundle']);bundle['config']['goal']='经过测试的新目标'
    draft=lab.draft(t['id'],{'draft_id':draft['id'],'expected_revision':1,'bundle':bundle})
    test=passing_test(lab,draft,'simulate')
    body={'draft_id':draft['id'],'expected_revision':draft['revision'],'test_id':test['id']}
    with pytest.raises(ValueError,match='完整验收'):lab.publish(t['id'],body)
    test=passing_test(lab,draft)
    m.account_execution.set_task(t['id'],[c['id']],'running')
    with pytest.raises(ValueError,match='暂停'):lab.publish(t['id'],body)
    m.account_execution.set_task(t['id'],[c['id']],'paused')
    released=lab.publish(t['id'],body)
    assert released['validation']=='passed' and m.definitions.get(t['id'])['config']['goal']=='经过测试的新目标'
    assert m.account_execution.members()[0]['status']=='paused'
    assert m.cases.load(c['id'])['agent_release_id']==released['version_id']
    assert m.db.get('agent_draft',draft['id'])['status']=='published'
    assert m.db.list('plan')[0]['origin']=='validated_release'


def test_edit_invalidates_test_and_concurrent_fact_changes_block_release(setup):
    lab,m,t,c=setup;draft=lab.draft(t['id'],{});test=passing_test(lab,draft)
    bundle=copy.deepcopy(draft['bundle']);bundle['config']['goal']='已更改'
    revised=lab.draft(t['id'],{'draft_id':draft['id'],'expected_revision':1,'bundle':bundle})
    with pytest.raises(ValueError,match='完整验收'):lab.publish(t['id'],{'draft_id':draft['id'],'expected_revision':2,'test_id':test['id']})
    test=passing_test(lab,revised)
    case=m.cases.load(c['id']);case['config_revision']+=1;m.cases.save(case)
    with pytest.raises(ValueError,match='岗位事实'):lab.publish(t['id'],{'draft_id':draft['id'],'expected_revision':2,'test_id':test['id']})
    assert m.definitions.get(t['id'])['revision']==t['revision']


def test_atomic_batch_rolls_back_first_write_if_second_cas_fails(tmp_path):
    db=Database(tmp_path);db.put('task','one',{'value':1});db.put('task','two',{'value':2})
    with pytest.raises(ValueError):db.put_batch([('task','one',{'value':3},1,True),('task','two',{'value':4},0,True)])
    assert db.get('task','one')=={'value':1} and db.history('task','one')==[]


def test_independent_agent_sessions_and_task_scope(setup):
    lab,m,t,c=setup;d=lab.draft(t['id'],{})
    a=lab.session(t['id'],{'draft_id':d['id'],'agent':'planner'});b=lab.session(t['id'],{'draft_id':d['id'],'agent':'executor'})
    assert a['id']!=b['id'] and a['context']['tools']!=b['context']['tools']
    assert a['context']['mode']==b['context']['mode']=='draft_only'
    with pytest.raises(ValueError):lab.session('f'*32,{'draft_id':d['id'],'agent':'executor'})


async def test_real_decision_code_uses_isolated_db_and_leaves_production_unchanged(setup,monkeypatch,tmp_path):
    lab,m,t,c=setup;draft=lab.draft(t['id'],{})
    from cloakup import conversation_semantics as cs
    async def fake(manager,case,person,plan):
        assert manager.db.backend=='sqlite' and manager.db is not m.db and not hasattr(manager,'cases') and not hasattr(manager,'boss_session')
        answer={'action':'answer','source':'harness_context','semantic_route':'continue','text':'您好，可以的。','reason':'正常交流','fact_indices':[],'resume_readiness':'ready','sources':[],'parts':['welcome'],'missing_information':[]}
        return {'state_key':fingerprint(case,person),'answer':answer,'model_input':{'conversation':[]},'harness_trace':{'runtime':'fake'},'system_prompt':'synthetic'}
    monkeypatch.setattr(cs,'ensure',fake)
    fixture=lab.fixtures(draft,{'mode':'simulate','text':'可以聊聊吗？'})
    before={k:m.db.list(k) for k in ('case','task','attention','task_notification')}
    result=await simulate_bundle(draft['bundle'],fixture,None,tmp_path/'isolated',m.db.get('disclosure_consent','recruiting-conversation'))
    assert result['passed'] and result['real_writes']==0 and result['outcomes'][0]['action']=='answer'
    assert before=={k:m.db.list(k) for k in before}


def test_replay_snapshots_cannot_reach_other_tasks_or_change_history(setup):
    lab,m,t,c=setup;draft=lab.draft(t['id'],{})
    case=m.cases.load(c['id']);p=m.cases.add_candidate(case,'candidate','https://www.zhipin.com/web/chat/index',{'platform_label':'某先生'})
    p['history']=[{'direction':'in','text':'可以聊聊吗？','external_id':'q'}];p['inbox']=[{'text':'可以聊聊吗？','external_id':'q'}];m.cases.save(case)
    before=m.db.get('case',c['id'])
    fixtures=lab.fixtures(draft,{'mode':'replay','case_id':c['id'],'candidate_id':p['id'],'expected_routes':['continue']})
    assert fixtures[0]['replay_scope']=='current_saved_snapshot' and m.db.get('case',c['id'])==before
    with pytest.raises(ValueError):lab.fixtures(draft,{'mode':'replay','case_id':c['id'],'candidate_id':p['id'],'event_id':'not-an-event'})


async def test_two_agent_dialogues_persist_independent_context_and_only_edit_draft(setup,monkeypatch):
    lab,m,t,c=setup;draft=lab.draft(t['id'],{})
    planner=lab.session(t['id'],{'draft_id':draft['id'],'agent':'planner'});executor=lab.session(t['id'],{'draft_id':draft['id'],'agent':'executor'})
    import cloakup.agent_workspace as aw
    inputs=[]
    class Engine:
        client=NS(raw=NS(base_url='https://ark.cn-beijing.volces.com/api/'))
        last_trace={'runtime':'deepseek-harness','version':'test'}
        async def json(self,**kw):
            import json
            data=json.loads(kw['content']);inputs.append(data)
            return {'reply':'已形成草案建议，未发布','config_patch':{'goal':'通过讨论形成的新目标'} if data['agent']=='planner' else {},'source_patches':[],'plan':None,'tool_request':None}
    monkeypatch.setattr(aw,'get_harness',lambda *a:Engine())
    before=m.definitions.get(t['id'])
    await lab.chat(t['id'],planner['id'],{'expected_revision':1,'message':'调整目标，但不要直接上线'})
    await lab.chat(t['id'],planner['id'],{'expected_revision':2,'message':'解释一下刚才的修改'})
    await lab.chat(t['id'],executor['id'],{'expected_revision':1,'message':'先解释当前版本'})
    assert len(inputs[1]['dialogue'])==3 and len(inputs[2]['dialogue'])==1
    assert m.definitions.get(t['id'])==before
    assert lab.db.get('agent_draft',draft['id'])['bundle']['config']['goal']=='通过讨论形成的新目标'
    assert lab.db.get('agent_session',planner['id'])['revision']==3
    assert lab.db.get('agent_session',executor['id'])['revision']==2


def test_publish_cannot_use_incomplete_or_forged_pass_summary(setup):
    lab,m,t,c=setup;draft=lab.draft(t['id'],{});test=passing_test(lab,draft)
    test['result']['outcomes']=[];lab.db.put('agent_test',test['id'],test)
    with pytest.raises(ValueError,match='必需场景'):lab.publish(t['id'],{'draft_id':draft['id'],'expected_revision':1,'test_id':test['id']})
    assert m.definitions.get(t['id'])['revision']==t['revision']


def test_admin_control_vocabulary_does_not_weaken_candidate_privacy():
    from cloakup.conversation_semantics import redact
    value=administrator_text('请让执行端 Agent 使用 Harness simulate，预期 continue，检查 nudge_max_attempts。')
    assert all(term in value for term in ('Agent','Harness','simulate','continue','nudge_max_attempts'))
    assert 'Michael' not in redact('联系人 Michael',{'profile':{}})
    assert '13812345678' not in administrator_text('请联系 13812345678')


def test_release_invalidates_only_planning_caches_not_candidate_business_history(setup):
    lab,m,t,c=setup
    case=m.cases.load(c['id']);person=m.cases.add_candidate(case,'business','https://www.zhipin.com/web/chat/index',{'platform_label':'候选人'})
    person.update(status='resume_received',inbox=[{'external_id':'q','text':'已经发送简历'}],history=[{'external_id':'q','direction':'in','text':'已经发送简历'}],
                  outbox=[{'id':'sent','status':'sent','text':'谢谢','receipt':{'delivery_status':'read'},'sent_at':1}, {'id':'draft','status':'draft','text':'旧草稿'}],
                  contacts=['local-contact'],resumes=['local-resume'],platform_actions=[{'id':'ask','kind':'ask_resume','status':'obtained'}],
                  decision_wait_until=9999,harness_decision={'old':True},conversation_semantics={'old':True})
    m.cases.save(case)
    before={k:copy.deepcopy(person[k]) for k in ('status','inbox','history','contacts','resumes','platform_actions')}
    sent=copy.deepcopy(person['outbox'][0]);draft=lab.draft(t['id'],{});test=passing_test(lab,draft)
    lab.publish(t['id'],{'draft_id':draft['id'],'expected_revision':draft['revision'],'test_id':test['id']})
    after=m.cases.load(c['id'])['candidates'][person['id']]
    assert before=={k:after[k] for k in before} and after['outbox'][0]==sent
    assert after['outbox'][1]['status']=='stale' and 'conversation_semantics' not in after and 'harness_decision' not in after


async def test_published_conversation_can_continue_and_edits_fork_new_draft(setup,monkeypatch):
    lab,m,t,c=setup;draft=lab.draft(t['id'],{});test=passing_test(lab,draft)
    release=lab.publish(t['id'],{'draft_id':draft['id'],'expected_revision':1,'test_id':test['id']})
    session=lab.session(t['id'],{'agent':'executor','draft_id':draft['id']})
    import cloakup.agent_workspace as aw
    class Engine:
        client=NS(raw=NS(base_url='https://ark.cn-beijing.volces.com/api/'))
        last_trace={'runtime':'deepseek-harness'}
        async def json(self,**kw):return {'reply':'另建草案讨论，不覆盖已发布版本','config_patch':{'goal':'新一轮讨论目标'},'source_patches':[],'plan':None,'tool_request':None}
    monkeypatch.setattr(aw,'get_harness',lambda *a:Engine())
    result=await lab.chat(t['id'],session['id'],{'expected_revision':1,'message':'提出下一版目标'})
    assert result['draft_id']!=draft['id']
    assert lab.db.get('agent_draft',draft['id'])['status']=='published'
    assert m.definitions.get(t['id'])['config']['goal']!='新一轮讨论目标'
    assert lab.db.get('agent_release',t['id'])==release


def test_recorded_observation_replay_uses_then_state_not_current_state(setup):
    lab,m,t,c=setup;draft=lab.draft(t['id'],{})
    case=m.cases.load(c['id']);person=m.cases.add_candidate(case,'person','https://www.zhipin.com/web/chat/index',{'platform_label':'候选人'})
    event=m.cases.audit(case,'harness_conversation_understood',candidate_id=person['id'],
        model_input={'conversation':[{'role':'candidate','text':'可以聊聊吗？'}],'state':{'has_resume':False,'pending_applications':[]}},
        answer={'semantic_route':'continue','action':'answer'})
    person['resumes']=['later-resume'];person['history']=[{'direction':'in','text':'后来的问题'}];m.cases.save(case)
    fixture=lab.fixtures(draft,{'mode':'replay','case_id':c['id'],'candidate_id':person['id'],'event_id':event['id']})[0]
    assert not fixture['has_resume'] and fixture['messages'][0]['text']=='可以聊聊吗？'
    assert fixture['replay_scope']=='recorded_observation'


def test_restart_preserves_sessions_versions_and_interrupts_incomplete_tests(setup):
    lab,m,t,c=setup;draft=lab.draft(t['id'],{});session=lab.session(t['id'],{'agent':'planner','draft_id':draft['id']})
    lab.db.put('agent_test','pending',{'id':'pending','status':'running'})
    restored=AgentWorkspace(m)
    assert restored.db.get('agent_session',session['id'])==session
    assert restored.db.get('agent_draft',draft['id'])==draft
    assert restored.db.get('agent_test','pending')['status']=='interrupted'


def test_start_requires_release_validated_against_current_runtime(setup):
    from cloakup.agent_workspace import assert_release_ready
    lab,m,t,c=setup;draft=lab.draft(t['id'],{})
    with pytest.raises(ValueError,match='完整隔离验收'):assert_release_ready(m,t['id'])
    test=passing_test(lab,draft);lab.publish(t['id'],{'draft_id':draft['id'],'expected_revision':1,'test_id':test['id']})
    assert_release_ready(m,t['id'])
    report=lab.db.get('agent_test',test['id']);report['signature']='old-code';lab.db.put('agent_test',test['id'],report)
    with pytest.raises(ValueError,match='执行代码'):assert_release_ready(m,t['id'])


@pytest.mark.parametrize('filename',['browser.py','boss_chat.py','autopilot.py','selection_recovery.py','browser_diagnostics.py'])
def test_browser_adapter_changes_invalidate_release_signature(setup,monkeypatch,filename):
    lab,m,task,case=setup
    bundle=lab.draft(task['id'],{})['bundle'];before=signature(bundle)
    original=Path.read_bytes
    def changed(path):
        data=original(path)
        return data+b'\n# changed execution implementation' if path.name==filename else data
    from cloakup.agent_workspace import runtime_files
    monkeypatch.setattr(Path,'read_bytes',changed);runtime_files.cache_clear()  # 哈希按进程缓存：模拟“换代码后重启”
    try:assert signature(bundle)!=before
    finally:monkeypatch.undo();runtime_files.cache_clear()


def test_precontact_screening_files_are_in_release_signature():
    # 11-27 首聊前初筛：初筛与每日额度决定首聊行为，改了它们已发布版本须重新验收。
    from cloakup.agent_workspace import runtime_files
    assert {'screening.py','job_quota.py'}<=set(runtime_files())


async def test_model_validation_cannot_replace_executor_readiness(setup):
    from cloakup.workbench import Workbench
    lab,m,task,case=setup
    draft=lab.draft(task['id'],{});test=passing_test(lab,draft)
    lab.publish(task['id'],{'draft_id':draft['id'],'expected_revision':draft['revision'],'test_id':test['id']})
    m.preflight_task=None;m.latest_readiness=lambda:{'executor_current':False}
    with pytest.raises(ValueError,match='模型验收不能代替浏览器执行核验'):
        await Workbench.start_account_task(m,task['id'])


async def test_resume_blocker_reports_what_a_start_would_refuse(setup):
    # 复审：系统自动恢复前先查刷新页面修不好的前置条件（发布验收、环境核验），会被拒绝就不碰页面
    from cloakup.workbench import Workbench
    lab,m,task,case=setup
    draft=lab.draft(task['id'],{});test=passing_test(lab,draft)
    lab.publish(task['id'],{'draft_id':draft['id'],'expected_revision':draft['revision'],'test_id':test['id']})
    m.latest_readiness=lambda:{'executor_current':False}
    assert '模型验收不能代替浏览器执行核验' in Workbench.resume_blocker(m,task['id'])
    m.latest_readiness=lambda:{'executor_current':True}
    assert Workbench.resume_blocker(m,task['id']) is None


def two_jobs(lab,m,t,c):
    other=m.cases.create('https://www.zhipin.com/web/chat/job-list');m.cases.bind_job(other,{'title':'交付顾问','requirements':'负责候选人交付。支持远程协作。'})
    other['anonymous_job']={'role':'交付顾问','requirements':['负责候选人交付。','支持远程协作。']};m.cases.set_autonomy(other,True,source='test');m.cases.save(other)
    task=m.definitions.get(t['id']);m.definitions.save({'expected_revision':task['revision'],'config':{**task['config'],'case_ids':[c['id'],other['id']]}},t['id'])
    m.account_execution.set_task(t['id'],[c['id'],other['id']],'paused')
    return other


def publish_validated(lab,t,*,legacy=False):
    draft=lab.draft(t['id'],{});test=passing_test(lab,draft)
    if legacy:
        for key in ('covered','case_ids'):test.pop(key)
        lab.db.put('agent_test',test['id'],test)
    return lab.publish(t['id'],{'draft_id':draft['id'],'expected_revision':draft['revision'],'test_id':test['id']}),test


def edit_release(lab,t,change):
    release=lab.db.get('agent_release',t['id']);version=lab.db.get('agent_bundle',release['version_id'])
    change(version['bundle']);lab.db.put('agent_bundle',version['id'],version)


def test_legacy_full_validation_still_ready(setup):
    # 升级前的验收记录没有 covered：代码、模型与策略未变时仍有效，旧任务照常启动。
    lab,m,t,c=setup;publish_validated(lab,t,legacy=True)
    assert assert_release_ready(m,t['id']) is None and validated_cases(lab.db,t['id'])=={c['id']}
    report=lab.db.get('agent_test','a'*32);report['signature']='old-code';lab.db.put('agent_test',report['id'],report)
    with pytest.raises(ValueError,match='执行代码') as raised:assert_release_ready(m,t['id'])
    assert raised.value.code=='release_changed' and validated_cases(lab.db,t['id'])==set()


def test_faq_change_keeps_validation(setup):
    lab,m,t,c=setup;publish_validated(lab,t)
    edit_release(lab,t,lambda b:b['sources'][0]['faq'].append({'question':'结算周期','answer':'按月结算。','variants':[],'enabled':True}))
    assert_release_ready(m,t['id']);assert validated_cases(lab.db,t['id'])=={c['id']}


def test_limit_or_weight_change_keeps_validation(setup):
    lab,m,t,c=setup;other=two_jobs(lab,m,t,c);publish_validated(lab,t)
    def change(b):
        b['config']['execution']['daily_new_limit']=5;b['config']['members'][1].update(weight=3,outreach='withdrawn')
    edit_release(lab,t,change)
    assert_release_ready(m,t['id']);assert validated_cases(lab.db,t['id'])=={c['id'],other['id']}
    edit_release(lab,t,lambda b:b['config'].update(goal='未经验收的目标'))
    with pytest.raises(ValueError,match='执行代码') as raised:assert_release_ready(m,t['id'])
    assert raised.value.code=='release_changed' and validated_cases(lab.db,t['id'])==set()


def test_source_change_invalidates_only_that_job(setup):
    lab,m,t,c=setup;other=two_jobs(lab,m,t,c);publish_validated(lab,t)
    edit_release(lab,t,lambda b:b['sources'][1]['facts'].append({'kind':'duties','value':'负责候选人交付。','status':'confirmed'}))
    assert validated_cases(lab.db,t['id'])=={c['id']}
    with pytest.raises(ValueError,match='岗位「交付顾问」的验收已失效') as raised:assert_release_ready(m,t['id'])
    assert raised.value.code=='job_not_validated'


def test_runtime_change_invalidates_all(setup,monkeypatch):
    from cloakup import agent_workspace
    lab,m,t,c=setup;other=two_jobs(lab,m,t,c);publish_validated(lab,t)
    monkeypatch.setattr(agent_workspace,'runtime_signature',lambda platform='boss':'new-runtime')
    assert validated_cases(lab.db,t['id'])==set()
    with pytest.raises(ValueError,match='执行代码') as raised:assert_release_ready(m,t['id'])
    assert raised.value.code=='release_changed' and other


def test_validation_must_be_a_passed_isolated_full_run(setup):
    lab,m,t,c=setup;publish_validated(lab,t)
    for change in ({'mode':'simulate'},{'status':'failed'},{'result':{'passed':True,'real_writes':1,'outcomes':[]}},{'case_ids':[]},{'task_id':'other'}):
        report=lab.db.get('agent_test','a'*32);saved=copy.deepcopy(report);report.update(change);lab.db.put('agent_test',report['id'],report)
        assert validated_cases(lab.db,t['id'])==set(),change
        lab.db.put('agent_test',saved['id'],saved)
    assert validated_cases(lab.db,t['id'])=={c['id']}


async def test_validation_record_carries_its_coverage(setup):
    lab,m,t,c=setup;other=two_jobs(lab,m,t,c);draft=lab.draft(t['id'],{})
    record=lab.start_test(t['id'],{'draft_id':draft['id'],'mode':'validate'})
    assert record['covered']==coverage(draft['bundle']) and record['case_ids']==[c['id'],other['id']]
    assert set(record['covered'])=={'runtime','task','sources','inputs','wording'} and set(record['covered']['sources'])=={c['id'],other['id']}


@pytest.mark.parametrize('name,change',[
    ('missing_harness_trace',lambda r:r['result']['outcomes'][0].pop('harness_trace')),
    ('other_runtime',lambda r:r['result']['outcomes'][0].update(harness_trace={'runtime':'other'})),
    ('outcome_failed',lambda r:r['result']['outcomes'][0].update(passed=False)),
    ('result_not_passed',lambda r:r['result'].update(passed=False)),
    ('missing_fixture',lambda r:(r['fixtures'].pop(),r['result']['outcomes'].pop())),
    ('missing_outcome',lambda r:r['result']['outcomes'].pop())])
def test_reuse_applies_the_same_completeness_gate_as_publish(setup,name,change):
    # 复用验收不能比发布宽松：缺场景、缺 Harness 运行记录、单条失败都不算已验收，也不能发布。
    lab,m,t,c=setup;publish_validated(lab,t)
    report=lab.db.get('agent_test','a'*32);change(report);lab.db.put('agent_test',report['id'],report)
    assert validated_cases(lab.db,t['id'])==set()
    with pytest.raises(ValueError,match='执行代码'):assert_release_ready(m,t['id'])
    draft=lab.draft(t['id'],{});test=passing_test(lab,draft);change(test);lab.db.put('agent_test',test['id'],test)
    with pytest.raises(ValueError,match='没有通过隔离验收|必需场景'):lab.publish(t['id'],{'draft_id':draft['id'],'expected_revision':draft['revision'],'test_id':test['id']})


def test_single_job_validation_counts_only_its_own_scenarios(setup):
    lab,m,t,c=setup;other=two_jobs(lab,m,t,c);publish_validated(lab,t)
    report=lab.db.get('agent_test','a'*32);bundle=report['bundle']
    fixtures=[f for f in default_fixtures(bundle) if f['case_id']==other['id']]
    report.update(case_ids=[other['id']],fixtures=fixtures,result={**report['result'],'outcomes':[o for o in report['result']['outcomes'] if o['fixture_id'].startswith(other['id']+':')]})
    lab.db.put('agent_test',report['id'],report)
    assert validated_cases(lab.db,t['id'])=={other['id']}
    with pytest.raises(ValueError,match='招聘顾问') as raised:assert_release_ready(m,t['id'])
    assert raised.value.code=='job_not_validated'
    # 单岗位验收不能拿来整单发布。
    draft=lab.draft(t['id'],{});test=passing_test(lab,draft)
    test.update(case_ids=[other['id']],fixtures=[f for f in default_fixtures(draft['bundle']) if f['case_id']==other['id']]);lab.db.put('agent_test',test['id'],test)
    with pytest.raises(ValueError,match='必需场景'):lab.publish(t['id'],{'draft_id':draft['id'],'expected_revision':draft['revision'],'test_id':test['id']})


def test_cached_validation_sees_new_and_changed_tests(setup,monkeypatch):
    lab,m,t,c=setup;publish_validated(lab,t)
    assert validated_cases(lab.db,t['id'])=={c['id']}
    with monkeypatch.context() as patch:  # 无变化时命中缓存，不再读取验收记录内容
        patch.setattr(lab.db,'list',lambda kind:pytest.fail('cache miss'))
        assert validated_cases(lab.db,t['id'])=={c['id']}
    report=lab.db.get('agent_test','a'*32);report['status']='failed';lab.db.put('agent_test',report['id'],report)
    assert validated_cases(lab.db,t['id'])==set()
    fresh={**report,'id':'b'*32,'status':'passed'};lab.db.put('agent_test',fresh['id'],fresh)
    assert validated_cases(lab.db,t['id'])=={c['id']}
    edit_release(lab,t,lambda b:b['sources'][0]['facts'].append({'kind':'duties','value':'新职责','status':'confirmed'}))
    assert validated_cases(lab.db,t['id'])==set()


@pytest.mark.parametrize('value,question',[('工作地点：武汉东西湖区','那您前面说的工作地点是在哪里？'),
                                           ('远程协作，地区不限，华中区域优先。','那您前面说的工作安排是怎样的？')])
def test_known_fact_question_matches_a_place_fact(monkeypatch,value,question):
    # 11-25 17:25 FDE交付工程师加入验收 8/9：唯一的工作安排类事实是“工作地点：…”，固定问“工作安排”，模型合理地澄清而判不通过。
    import cloakup.agent_workspace as aw
    monkeypatch.setattr(aw,'case_for',lambda bundle,cid:{'confirmed_facts':[{'kind':'work_arrangement','value':value,'status':'confirmed'}]})
    known=[f for f in default_fixtures({'sources':[{'case_id':'c1'}]}) if f['id']=='c1:known_fact']
    assert [m['text'] for m in known[0]['messages']]==[value,question] and known[0]['expected_routes']==['answer']


# ---- 11-28 第二批 A：代码更新后自动验收与发布。11-28 一天手动发布 6 次；9 次服务重启里 7 次因 release_changed 没能自动恢复。 ----
def _auto_release(setup,monkeypatch,*,actor='system',reason='auto_resume_failed:release_changed',outcomes=None,error=None,fail_calls=None):
    """生效版本已验收发布，之后只换了执行代码；验收、环境检查、启动都是假的。返回 (lab, manager, task, case, calls)。"""
    import types
    import cloakup.agent_workspace as aw
    import cloakup.workbench as web
    from cloakup.workbench import Workbench
    lab,m,t,c=setup;publish_validated(lab,t)
    m.account_execution.set_task(t['id'],[c['id']],'paused',actor=actor,reason=reason)
    original=aw.runtime_files
    monkeypatch.setattr(aw,'runtime_files',lambda platform='boss':{**original(platform),'autopilot.py':'new-code'})
    calls={'validate':0,'starts':[],'events':[],'environment':[],'sleeps':[]}
    async def simulate(bundle,fixtures,client,root,disclosure):
        calls['validate']+=1
        if error:raise error
        failed=set(outcomes or ()) if fail_calls is None or calls['validate'] in fail_calls else set()
        rows=[{'fixture_id':f['id'],'passed':f['id'] not in failed,'expected_routes':f['expected_routes'],'actual_route':'continue','harness_trace':{'runtime':'deepseek-harness'}} for f in fixtures]
        return {'passed':not failed,'real_writes':0,'outcomes':rows}
    monkeypatch.setattr(aw,'simulate_bundle',simulate)
    async def no_sleep(seconds):calls['sleeps'].append(seconds)
    monkeypatch.setattr(web,'backoff_sleep',no_sleep)
    m.preflight_task=None;m.latest_readiness=lambda:{'executor_current':True}
    m.runner_event=lambda job,message:calls['events'].append(message)
    async def start(tid,*,actor='admin',reason='start_or_resume'):
        Workbench._check_startable(m,tid)  # 与真实启动同一前置检查：发布验收、环境核验
        calls['starts'].append((tid,actor,reason));m.account_execution.set_task(tid,[c['id']],'running',actor=actor,reason=reason);return {'id':'run'}
    m.start_account_task=start
    for name in ('request_auto_release','auto_release','_auto_release_environment','_await_release_test','account_task_action','resume_blocker'):
        setattr(m,name,types.MethodType(getattr(Workbench,name),m))
    return lab,m,t,c,calls


def _todos(m,kind):
    from cloakup.attention import AttentionStore
    return [x for x in AttentionStore(m.db).reconcile([],m.cases.list()) if x['kind']==kind and x['status']!='resolved']


async def test_code_only_change_is_validated_published_and_resumed_by_the_system(setup,monkeypatch):
    # 11-28 一天手动发布 6 次：内容没变、只换了执行代码时，系统自己走草案 → 完整验收 → 发布 → 恢复任务
    from cloakup.agent_workspace import assert_release_ready,StartBlocked
    lab,m,t,c,calls=_auto_release(setup,monkeypatch)
    with pytest.raises(StartBlocked) as raised:assert_release_ready(m,t['id'])
    assert raised.value.code=='release_changed'
    before=lab.db.get('agent_release',t['id'])
    assert m.request_auto_release(t['id'],'service_restart') is True
    assert m.request_auto_release(t['id'],'service_restart') is True  # 同一任务同时只有一个流程
    await m.auto_release_flows[t['id']]
    assert calls['validate']==1 and calls['starts']==[(t['id'],'system','auto_release_after_code_change')]
    release=lab.db.get('agent_release',t['id'])
    assert release['revision']==before['revision']+1 and release['validation']=='passed' and assert_release_ready(m,t['id']) is None
    version=lab.db.get('agent_bundle',release['version_id']);test=lab.db.get('agent_test',release['test_id'])
    assert version['bundle']==lab.db.get('agent_bundle',before['version_id'])['bundle'] and test['mode']=='validate' and test['draft_id']
    record=lab.db.get('auto_release',t['id'])
    assert record['result']=='published' and record['attempts']==1
    assert any('代码更新后系统开始自动验收' in e for e in calls['events']) and any('自动验收通过并已发布' in e for e in calls['events'])
    assert not _todos(m,'auto_release_failed') and not _todos(m,'execution')
    # 已为这份代码发布过：不再重复发起
    assert m.request_auto_release(t['id'],'executor_watch') is False


# 11-28 二批终审：conversation_semantics.py、decision_runtime.py、autonomy.py 里也有给候选人的话术和提示词，改了同样不自动发布（content_changed）。
@pytest.mark.parametrize('change',['goal','model','plan','jd','prompts.py','greeting_policy.py','communication_policy.py','conversation_semantics.py','decision_runtime.py','autonomy.py'])
async def test_any_content_difference_is_never_auto_published(setup,monkeypatch,change):
    # 11-28：内容（任务设置、模型、参考计划、JD）哪怕一处与生效版本不同，都不自动发布，照旧交给管理员
    import cloakup.agent_workspace as aw
    lab,m,t,c,calls=_auto_release(setup,monkeypatch)
    if change=='goal':
        task=m.definitions.get(t['id']);task['config']['goal']='未发布的新目标';lab.db.put('task',t['id'],task)
    elif change=='model':
        inputs=aw.runtime_inputs;monkeypatch.setattr(aw,'runtime_inputs',lambda platform='boss':{**inputs(platform),'model':'another-model'})
    elif change=='plan':
        lab.db.put('plan','p'*32,{'id':'p'*32,'task_id':t['id'],'plan':{'steps':['新计划'],'success_criteria':['x'],'risks':['y']},'at':9e9})
    elif change=='jd':
        case=lab.db.get('case',c['id']);case['job']['snapshot']['requirements']='改过的 JD';lab.db.put('case',c['id'],case)
    else:
        # 修正 1（裁定）：提示词、招呼语规则、沟通策略的代码决定候选人看到的话，算内容；新话术须管理员确认原文
        files=aw.runtime_files;monkeypatch.setattr(aw,'runtime_files',lambda platform='boss':{**files(platform),change:'new-wording'})
    before=lab.db.get('agent_release',t['id'])
    assert m.request_auto_release(t['id'],'service_restart') is False
    assert calls['validate']==0 and calls['starts']==[] and lab.db.get('agent_release',t['id'])==before
    assert lab.db.get('auto_release',t['id'])['result']=='content_changed'
    [todo]=_todos(m,'execution')
    assert '没有自动验收发布' in todo['detail'] and not _todos(m,'auto_release_failed')
    assert any('系统没有自动验收发布' in e for e in calls['events'])


async def test_admin_confirmed_faq_already_live_is_republished_unchanged(setup,monkeypatch):
    # 11-28：管理员补答的 FAQ 已在生效版本里（faq_answers 换绑），运行时就按它回答；重建草案与生效版本一致，可以自动发布，发布后 FAQ 不变
    lab,m,t,c,calls=_auto_release(setup,monkeypatch)
    entry={'question':'结算周期','answer':'按月结算。','variants':[],'enabled':True}
    edit_release(lab,t,lambda b:b['sources'][0]['faq'].append(entry))
    assert m.request_auto_release(t['id'],'service_restart') is True
    await m.auto_release_flows[t['id']]
    release=lab.db.get('agent_release',t['id'])
    assert entry in lab.db.get('agent_bundle',release['version_id'])['bundle']['sources'][0]['faq'] and entry in m.cases.load(c['id'])['faq']
    assert calls['starts']==[(t['id'],'system','auto_release_after_code_change')]


async def test_failed_scenario_stops_without_publishing_after_one_rerun(setup,monkeypatch):
    # 11-28：验收有场景失败就不发布，待办列出失败的场景；12-11 起先自动重跑一次完整验收，两次都没过才停
    lab,m,t,c,calls=_auto_release(setup,monkeypatch,outcomes=[setup[3]['id']+':salary_boundary'])
    before=lab.db.get('agent_release',t['id'])
    assert m.request_auto_release(t['id'],'service_restart') is True
    await m.auto_release_flows[t['id']]
    assert calls['validate']==2 and calls['starts']==[] and lab.db.get('agent_release',t['id'])==before
    record=lab.db.get('auto_release',t['id'])
    assert record['result']=='validation_failed' and record['attempts']==2 and record['failed_scenarios']
    assert any('再跑一次完整隔离验收' in e for e in calls['events'])
    [todo]=_todos(m,'auto_release_failed')
    assert 'salary_boundary' in todo['detail'] and '招聘顾问' in todo['detail'] and todo['task_id']==t['id']
    assert any('代码更新后自动验收未通过' in e for e in calls['events'])
    assert m.request_auto_release(t['id'],'page_heal') is False and calls['validate']==2
    from cloakup.attention import AUTO_CLOSE_ONLY
    assert 'auto_release_failed' in AUTO_CLOSE_ONLY


async def test_flaky_scenario_passes_on_rerun_and_is_published_12_11(setup,monkeypatch):
    # 12-11 10:39 FDE交付工程师 salary_boundary：模型偶发选了 continue，自动验收停下、BOSS 暂停约 25 分钟；手动重跑 36 个场景全部通过。
    # 一次场景失败后自动再跑一次完整验收，通过就照常发布并恢复，不生成待办。
    lab,m,t,c,calls=_auto_release(setup,monkeypatch,outcomes=[setup[3]['id']+':salary_boundary'],fail_calls={1})
    assert m.request_auto_release(t['id'],'service_restart') is True
    await m.auto_release_flows[t['id']]
    record=lab.db.get('auto_release',t['id'])
    assert calls['validate']==2 and record['result']=='published' and record['attempts']==2
    assert calls['starts']==[(t['id'],'system','auto_release_after_code_change')] and not _todos(m,'auto_release_failed')
    assert calls['sleeps']==[]


async def test_two_attempts_per_runtime_signature_even_across_a_service_restart(setup,monkeypatch):
    # 11-28：验收中途出错算一次；同一份执行代码最多自动尝试 2 次，服务重启不清零，第 3 次不再尝试
    lab,m,t,c,calls=_auto_release(setup,monkeypatch,error=RuntimeError('gateway down'))
    assert m.request_auto_release(t['id'],'service_restart') is True
    await m.auto_release_flows[t['id']]
    record=lab.db.get('auto_release',t['id'])
    assert calls['validate']==2 and len(calls['sleeps'])==1 and record['result']=='failed' and record['attempts']==2
    [todo]=_todos(m,'auto_release_failed');assert '2' in todo['detail']
    m.auto_release_flows={}  # 模拟服务重启：内存里的流程没了，尝试记录还在
    assert m.request_auto_release(t['id'],'service_restart') is False and calls['validate']==2
    # 管理员按原流程手动验收发布后，待办自动关闭
    draft=lab.draft(t['id'],{});test=passing_test(lab,draft)
    lab.publish(t['id'],{'draft_id':draft['id'],'expected_revision':draft['revision'],'test_id':test['id']})
    m.account_execution.set_task(t['id'],[c['id']],'running',actor='admin',reason='start_or_resume')
    assert not _todos(m,'auto_release_failed')


@pytest.mark.parametrize('actor,reason',[('admin','manual'),('system','platform_risk_notice')])
async def test_admin_paused_and_risk_paused_tasks_are_published_for_but_never_resumed(setup,monkeypatch,actor,reason):
    # 11-28：管理员手动暂停、平台风险提示暂停的任务，自动发布后也不由系统恢复
    lab,m,t,c,calls=_auto_release(setup,monkeypatch,actor=actor,reason=reason)
    assert m.request_auto_release(t['id'],'page_heal') is True
    await m.auto_release_flows[t['id']]
    member=m.account_execution.members()[0]
    assert calls['starts']==[] and member['status']=='paused' and member['history'][-1]['reason']==reason
    assert lab.db.get('auto_release',t['id'])['result']=='published'


async def test_admin_resume_hitting_release_changed_starts_the_flow_and_resumes_that_task(setup,monkeypatch):
    # 11-28：管理员点“继续”遇到 release_changed：系统发起自动验收发布，通过后恢复这个任务
    from cloakup.agent_workspace import StartBlocked
    lab,m,t,c,calls=_auto_release(setup,monkeypatch,actor='admin',reason='manual')
    with pytest.raises(StartBlocked,match='已开始自动验收发布，约 3–5 分钟后任务自动恢复，不需要再点'):await m.account_task_action(t['id'],{'action':'resume'})
    await m.auto_release_flows[t['id']]
    assert calls['starts']==[(t['id'],'system','auto_release_after_code_change')]


@pytest.mark.parametrize('later',[False,True])
async def test_12_24_continue_after_a_boss_incident_and_a_code_update_really_resumes(setup,monkeypatch,later):
    # issue #86：登录失效用 platform_risk_notice 暂停；更新代码后点“继续”，提示说几分钟后自动恢复，原来发布完却不恢复。点了之后又看到异常的不恢复。
    from cloakup import account_incident
    from cloakup.agent_workspace import StartBlocked
    lab,m,t,c,calls=_auto_release(setup,monkeypatch,actor='system',reason='platform_risk_notice')
    account_incident.note(m.account_execution.db,'login_required')
    with pytest.raises(StartBlocked,match='不需要再点'):await m.account_task_action(t['id'],{'action':'resume'})
    if later:account_incident.note(m.account_execution.db,'login_required')
    await m.auto_release_flows[t['id']]
    assert calls['starts']==([] if later else [(t['id'],'system','auto_release_after_code_change')])


async def test_page_heal_precondition_triggers_the_flow(setup,monkeypatch):
    # 11-28：页面自愈恢复前查到 release_changed：发起自动验收发布（页面自愈下次检查再恢复任务）
    lab,m,t,c,calls=_auto_release(setup,monkeypatch,reason='selection_blocked:page')
    assert '执行代码' in m.resume_blocker(t['id'])
    await m.auto_release_flows[t['id']]
    assert lab.db.get('auto_release',t['id'])['result']=='published' and calls['starts']==[] and m.resume_blocker(t['id']) is None


async def test_failed_quick_test_is_retried_once_with_retry_failed(setup,monkeypatch):
    # 11-28：发布后环境快速测试不通过，按管理员流程用 retry_failed 再跑一次
    lab,m,t,c,calls=_auto_release(setup,monkeypatch)
    state={'current':False}
    m.latest_readiness=lambda:{'executor_current':state['current']}
    async def test_environment(body=None):
        calls['environment'].append(body);state['current']=bool(body and body.get('retry_failed'))
    m.test_environment=test_environment
    async def finished():pass
    m.preflight_finished=finished
    assert m.request_auto_release(t['id'],'service_restart') is True
    await m.auto_release_flows[t['id']]
    assert calls['environment']==[None,{'retry_failed':True}] and calls['starts']==[(t['id'],'system','auto_release_after_code_change')]


async def test_task_resumed_after_auto_release_starts_with_a_read_only_round(setup,monkeypatch):
    # 11-28 第二批 A：自动发布后恢复的任务与看护重启一样，第一轮只读核对原会话（不回复、不首聊）
    import types
    from cloakup.workbench import Workbench
    lab,m,t,c=setup;publish_validated(lab,t)
    runner={'id':'r'*32,'account_runner':True,'params':{}}
    m.preflight_task=None;m.latest_readiness=lambda:{'executor_current':True};m.busy=lambda:runner;m.jobs={};m.persist=lambda job:None
    m.inherit_selection_recovery=types.MethodType(Workbench.inherit_selection_recovery,m)
    await Workbench.start_account_task(m,t['id'],actor='system',reason='auto_release_after_code_change')
    assert runner['restart_readonly']==[c['id']] and m.account_execution.members()[0]['history'][-1]['reason']=='auto_release_after_code_change'


async def test_task_left_waiting_by_a_failed_flow_is_retried_for_new_code_after_restart(setup,monkeypatch):
    # 修正 1：上一份代码自动验收没过（validation_failed），修好代码重建后，任务停在 auto_resume_failed:release_changed，没有任何触发点；启动时补发起
    from cloakup.workbench import Workbench
    lab,m,t,c,calls=_auto_release(setup,monkeypatch)
    lab.db.put('auto_release',t['id'],{'id':t['id'],'runtime':'previous-code','attempts':1,'result':'validation_failed'})
    m.release_resume=[t['id']]
    assert await Workbench.resume_release_waiting(m,delay=0)==[t['id']]
    await m.auto_release_flows[t['id']]
    record=lab.db.get('auto_release',t['id'])
    assert record['result']=='published' and record['attempts']==1 and calls['starts']==[(t['id'],'system','auto_release_after_code_change')]


async def test_flow_interrupted_by_a_restart_is_continued_and_counts_as_one_attempt(setup,monkeypatch):
    # 修正 1：流程进行中服务又重建，记录停在 running；新进程里它不算在进行，接着做，被打断的那次算一次
    from cloakup.agent_workspace import runtime_signature
    from cloakup.workbench import Workbench
    lab,m,t,c,calls=_auto_release(setup,monkeypatch,actor='system',reason='auto_restart_exhausted')
    member=m.account_execution.members()[0];member['auto_restart']={'exhausted':'release_changed'};lab.db.put('account_task',t['id'],member)
    lab.db.put('auto_release',t['id'],{'id':t['id'],'runtime':runtime_signature(),'attempts':1,'result':'running','stage':'validate','updated_at':1})
    m.release_resume=[t['id']]
    assert await Workbench.resume_release_waiting(m,delay=0)==[t['id']]
    await m.auto_release_flows[t['id']]
    record=lab.db.get('auto_release',t['id'])
    assert record['result']=='published' and record['attempts']==2 and calls['starts']==[(t['id'],'system','auto_release_after_code_change')]
    # 被打断的那次也到了第 2 次时：不再尝试
    lab.db.put('auto_release',t['id'],{**record,'result':'running'});m.auto_release_flows={}
    m.account_execution.set_task(t['id'],[c['id']],'paused',actor='system',reason='auto_resume_failed:release_changed')
    assert await Workbench.resume_release_waiting(m,delay=0)==[]


async def test_only_tasks_still_waiting_for_the_release_are_handed_over_at_startup(setup,monkeypatch):
    # 修正 1：启动后等待期间管理员动过任务（手动暂停），不再发起
    from cloakup.workbench import Workbench
    lab,m,t,c,calls=_auto_release(setup,monkeypatch)
    m.release_resume=[t['id']]
    m.account_execution.set_task(t['id'],[c['id']],'paused',actor='admin',reason='manual')
    assert await Workbench.resume_release_waiting(m,delay=0)==[] and not getattr(m,'auto_release_flows',{})


async def test_risk_notice_during_a_release_wait_keeps_the_task_paused_after_the_flow_publishes(setup,monkeypatch):
    # 11-28 二批终审：等自动发布（auto_resume_failed:release_changed）时出现平台风险提示，原来不改暂停原因，发布后被系统恢复。
    # 现在：风险提示把它改成 platform_risk_notice 暂停；发布后任务仍暂停、待办保留；管理员恢复当天不首聊。
    from cloakup.workbench import Workbench
    from cloakup.autopilot import risk_notice_holds_outreach
    lab,m,t,c,calls=_auto_release(setup,monkeypatch)
    m.event=lambda job,kind,message:None;m.persist=lambda job:None
    Workbench.platform_risk_stop(m,{'id':'r'*32},'操作过于频繁')
    member=m.account_execution.members()[0]
    assert member['history'][-1]['reason']=='platform_risk_notice'
    m.request_auto_release(t['id'],'page_heal')
    if t['id'] in getattr(m,'auto_release_flows',{}):await m.auto_release_flows[t['id']]
    member=m.account_execution.members()[0]
    assert calls['starts']==[] and member['status']=='paused' and member['history'][-1]['reason']=='platform_risk_notice'
    assert _todos(m,'platform_risk_notice')
    m.account_execution.set_task(t['id'],[c['id']],'running',actor='admin',reason='start_or_resume')
    assert risk_notice_holds_outreach(m.account_execution.members()[0])


async def test_unacknowledged_risk_notice_blocks_every_system_resume(setup,monkeypatch):
    # 11-28 二批终审：纵深防御。成员记录上的风险提示晚于管理员最后一次恢复时，任何系统恢复（自动发布、页面恢复、启动交接、看护、重启恢复）都拒绝。
    import time as _t
    from cloakup.agent_workspace import StartBlocked
    from cloakup.workbench import Workbench
    lab,m,t,c,calls=_auto_release(setup,monkeypatch)
    member=m.account_execution.members()[0];_t.sleep(0.01);member['platform_risk']={'text':'操作过于频繁','at':_t.time(),'idle':True};lab.db.put('account_task',t['id'],member)
    assert m.request_auto_release(t['id'],'service_restart') is True
    await m.auto_release_flows[t['id']]
    assert calls['starts']==[] and m.account_execution.members()[0]['status']=='paused'
    assert '风险提示' in m.resume_blocker(t['id'])
    m.busy=lambda:None;m.preflight_task=None
    with pytest.raises(StartBlocked) as raised:await Workbench.start_account_task(m,t['id'],actor='system',reason='page_recovered')
    assert raised.value.code=='platform_risk_notice' and m.account_execution.members()[0]['status']=='paused'
    # 管理员恢复之后（晚于提示），系统恢复照常
    _t.sleep(0.01);m.account_execution.set_task(t['id'],[c['id']],'running',actor='admin',reason='start_or_resume')
    m.account_execution.set_task(t['id'],[c['id']],'paused',actor='system',reason='auto_resume_failed:release_changed')
    from cloakup.attention import risk_unacknowledged
    assert not risk_unacknowledged(m.account_execution.members()[0])


async def test_auto_release_failed_todo_is_the_only_todo_and_closes_once_a_passing_release_exists(setup,monkeypatch):
    # 11-28 二批终审：自动验收没过时原来同时出“服务重启后任务未自动恢复”和“代码更新后自动验收未通过”两条同因待办；
    # 管理员手动发布后，任务没恢复前待办一直不关。现在只出一条；当前代码有通过验收的发布就关闭，并在剩下的待办里写明请点继续。
    lab,m,t,c,calls=_auto_release(setup,monkeypatch,outcomes=[setup[3]['id']+':salary_boundary'])
    assert m.request_auto_release(t['id'],'service_restart') is True
    await m.auto_release_flows[t['id']]
    [todo]=_todos(m,'auto_release_failed')
    assert not _todos(m,'execution') and '点继续' in todo['detail']
    draft=lab.draft(t['id'],{});test=passing_test(lab,draft)
    lab.publish(t['id'],{'draft_id':draft['id'],'expected_revision':draft['revision'],'test_id':test['id']})
    assert m.account_execution.members()[0]['status']=='paused' and not _todos(m,'auto_release_failed')
    [left]=_todos(m,'execution')
    assert '已有通过验收的发布' in left['detail'] and '点继续' in left['detail']


@pytest.mark.parametrize('status',['stopped','completed'])
async def test_auto_release_failed_todo_is_skipped_for_stopped_or_completed_tasks(setup,monkeypatch,status):
    # 11-28 二批终审：已停止或已完成的任务不会再恢复，待办关不掉，不出。
    lab,m,t,c,calls=_auto_release(setup,monkeypatch,outcomes=[setup[3]['id']+':salary_boundary'])
    assert m.request_auto_release(t['id'],'service_restart') is True
    await m.auto_release_flows[t['id']]
    m.account_execution.set_task(t['id'],[c['id']],status,actor='admin',reason='manual')
    assert not _todos(m,'auto_release_failed')


def test_adopting_a_selector_override_keeps_the_release_valid(setup,monkeypatch):
    # 修正轮 1（控制方裁定）：自动换用读取类页面定位不进发布签名——换用后各岗位照常可发送、验收状态不变；带着替换记录重启后发布仍然有效。
    import cloakup.agent_workspace as aw
    from cloakup import boss_selectors as bs
    monkeypatch.setattr(bs,'OVERRIDES',{})
    lab,m,t,c=setup;publish_validated(lab,t);m.account_execution.set_task(t['id'],[c['id']],'running')
    before=aw.validation_state(m.db,t['id']);state=m.account_execution.availability(c['id']);sig=aw.runtime_signature();inputs=aw.runtime_inputs()
    monkeypatch.setitem(bs.OVERRIDES,'jobs.row','ul.job-list-v3 > li.job-card')  # 本进程内换用（与 candidate_round 换用时相同）
    assert aw.runtime_signature()==sig and aw.runtime_inputs()==inputs and 'selectors' not in aw.coverage(lab.db.get('agent_bundle',lab.db.get('agent_release',t['id'])['version_id'])['bundle'])
    assert aw.validation_state(m.db,t['id'])==before and before[2] is True
    assert m.account_execution.availability(c['id'])==state and m.account_execution.can_send(c['id'])==bool(state and state['allowed'])
    assert (state or {}).get('state')!='job_not_validated'
    # 模拟重启：替换记录在库里，启动时读回
    m.db.put(bs.OVERRIDE_KIND,'jobs.row',{'id':'jobs.row','name':'jobs.row','original':bs.REGISTRY['jobs.row']['selector'],'old':bs.REGISTRY['jobs.row']['selector'],'new':'ul.job-list-v3 > li.job-card','at':1})
    bs.OVERRIDES.clear();assert bs.load_overrides(m.db)=={'jobs.row':'ul.job-list-v3 > li.job-card'}
    assert assert_release_ready(m,t['id']) is None and aw.runtime_only_change(m,t['id']) is None
    bs.OVERRIDES.clear();bs.rebind()


# 11-28 猎聘第 1 批 Task 7：发布签名按平台拆分（共用文件 + 本平台文件），改一个网站的适配不使另一个网站的已发布版本失效。
OLD_32=('agent_workspace.py','conversation_semantics.py','decision_runtime.py','autonomy.py','communication_policy.py','action_gateway.py','workbench.py','task_policy.py','account_execution.py','facts.py','faq.py','task_planning.py','prompts.py','browser.py','boss_chat.py','autopilot.py','selection_recovery.py','browser_diagnostics.py','dom_reader.py','executor_check.py','platform.py','scenario_workspace.py','harness_runtime.py','greeting_policy.py','frame_actions.py','boss_contact.py','boss_recommend.py','job_sourcing.py','screening.py','job_quota.py','boss_selectors.py','page_advisor.py')


@pytest.fixture
def platform_signatures():
    import cloakup.agent_workspace as aw
    aw.runtime_files.cache_clear()
    boss,liepin=aw.runtime_signature('boss'),aw.runtime_signature('liepin')
    yield aw,boss,liepin
    aw.runtime_files.cache_clear()


def fake_change(filename,monkeypatch):
    import cloakup.agent_workspace as aw
    original=Path.read_bytes
    monkeypatch.setattr(Path,'read_bytes',lambda path:original(path)+b'\n# changed' if path.name==filename else original(path))
    aw.runtime_files.cache_clear()  # 哈希按进程缓存：模拟“换代码后重启”


def test_boss_runtime_files_are_old_set_plus_new(platform_signatures):
    aw=platform_signatures[0]
    assert len(OLD_32)==32 and set(aw.runtime_files('boss'))==set(OLD_32)|{'sourcing_platform.py','boss_adapter.py','boss_access.py','contact_filter.py','outreach_level.py','inbox_catchup.py','account_incident.py'}  # 12-24 issue #86：account_incident（账号异常与低速期）；12-22 issue #39：inbox_catchup（中断后补读）进共用签名；12-01 3a 任务 7：contact_filter 进共用签名；12-02 3b 任务 8：outreach_level（首聊额度级别，job_quota 用它算上限）进共用签名
    # 11-29 猎聘第 2 批 Task 9（A7，修正轮 1 R2）：猎聘签名里的 BOSS 文件是 liepin_* 导入闭包里的 boss_chat 及它导入的 boss_contact、boss_selectors。
    assert set(aw.runtime_files())==set(aw.runtime_files('boss')) and {n for n in aw.runtime_files('liepin') if n.startswith('boss_')}>={'boss_chat.py','boss_contact.py','boss_selectors.py'}


def test_liepin_signature_ignores_boss_files(platform_signatures,monkeypatch):
    aw,BOSS_BEFORE,LIEPIN_BEFORE=platform_signatures
    # Task 9（A7／R2）起 boss_chat 及其导入的 boss_contact、boss_selectors 也签进猎聘，这里换成只属于 BOSS 的 boss_adapter.py。
    before=aw.runtime_signature('liepin');fake_change('boss_adapter.py',monkeypatch)
    assert aw.runtime_signature('liepin')==before==LIEPIN_BEFORE and aw.runtime_signature('boss')!=BOSS_BEFORE


def test_liepin_signature_isolated(platform_signatures,monkeypatch):
    # 11-29 猎聘第 2 批 Task 9：改猎聘页面模块只使猎聘的已发布版本失效，BOSS 签名不变；改 boss_chat.py 两边都变（liepin_chat 复用它）。
    aw,BOSS_BEFORE,LIEPIN_BEFORE=platform_signatures
    assert set(aw.runtime_files('liepin'))>=set(aw.SHARED_RUNTIME_FILES)|{'liepin_adapter.py','liepin_access.py','liepin_chat.py','liepin_jobs.py','liepin_readonly.py','liepin_selectors.py','boss_chat.py','boss_contact.py','boss_selectors.py'}
    fake_change('liepin_chat.py',monkeypatch)
    assert aw.runtime_signature('boss')==BOSS_BEFORE and aw.runtime_signature('liepin')!=LIEPIN_BEFORE
    monkeypatch.undo();fake_change('boss_chat.py',monkeypatch)
    assert aw.runtime_signature('boss')!=BOSS_BEFORE and aw.runtime_signature('liepin')!=LIEPIN_BEFORE


def test_liepin_platform_imports_are_signed():
    # A7 守卫（修正轮 1 R2 改为传递闭包）：从 liepin_* 出发，沿“导入了平台文件（任何平台登记过的页面模块、boss_*／liepin_*）”一路走下去，
    # 闭包里的平台文件都必须在猎聘的登记里（或共用登记里）；否则改它不会使猎聘的已发布版本失效。
    import ast
    import cloakup.agent_workspace as aw
    root=Path(aw.__file__).parent
    platform_files={n for files in aw.PLATFORM_RUNTIME_FILES.values() for n in files}
    signed=set(aw.PLATFORM_RUNTIME_FILES['liepin'])|set(aw.SHARED_RUNTIME_FILES)
    def imports(name):
        found=set()
        for node in ast.walk(ast.parse((root/name).read_text(encoding='utf-8'))):
            if isinstance(node,ast.ImportFrom) and node.level==1:found|={node.module+'.py'} if node.module else {a.name+'.py' for a in node.names}
            elif isinstance(node,ast.ImportFrom) and node.module and node.module.startswith('cloakup.'):found.add(node.module.split('.',1)[1]+'.py')
        return {n for n in found if (n in platform_files or n.startswith(('boss_','liepin_'))) and (root/n).is_file()}
    todo=[p.name for p in sorted(root.glob('liepin_*.py'))];closure=set()
    while todo:
        name=todo.pop()
        if name in closure:continue
        closure.add(name);todo+=sorted(imports(name)-closure)
    assert {'boss_chat.py','boss_contact.py','boss_selectors.py'}<=closure
    assert closure<=signed,sorted(closure-signed)
    # 反过来：猎聘登记里的平台文件都来自这个闭包（不多签 BOSS 的其他文件）。
    assert {n for n in aw.PLATFORM_RUNTIME_FILES['liepin']}==closure


def test_shared_change_moves_both(platform_signatures,monkeypatch):
    aw,BOSS_BEFORE,LIEPIN_BEFORE=platform_signatures
    fake_change('autopilot.py',monkeypatch)
    assert aw.runtime_signature('liepin')!=LIEPIN_BEFORE and aw.runtime_signature('boss')!=BOSS_BEFORE


def test_task_platform_comes_from_engine_and_unknown_platform_signs_shared_files_only(platform_signatures):
    aw=platform_signatures[0]
    assert aw.platform_for('boss_sourcing')=='boss' and aw.platform_for('liepin_sourcing')=='liepin'
    assert aw.platform_for('web')=='boss' and aw.platform_for(None)=='boss' and aw.platform_for('nope')=='boss'
    assert set(aw.runtime_files('other'))==set(aw.SHARED_RUNTIME_FILES)
    bundle={'config':{'engine':'liepin_sourcing'}}
    assert aw.signature(bundle,platform='liepin')!=aw.signature(bundle) and aw.coverage({**bundle,'sources':[]})['runtime']==aw.runtime_signature('liepin')


def test_release_coverage_uses_the_task_platform(setup):
    # BOSS 任务的发布与验收签的是 BOSS 签名（共用 + BOSS 文件）。
    import cloakup.agent_workspace as aw
    lab,m,task,case=setup
    draft=lab.draft(task['id'],{})
    assert draft['signature']==aw.signature(draft['bundle'],platform='boss') and aw.coverage(draft['bundle'])['runtime']==aw.runtime_signature('boss')


def test_publish_checks_only_the_runner_of_the_task_platform(setup):
    # 11-29 猎聘第 2 批 Task 3：发布前的安全点检查只看本任务平台的执行器；猎聘执行器正处理同名岗位编号也不拦 BOSS 任务的发布。
    lab,m,t,c=setup;seen=[]
    liepin_runner={'id':'l'*32,'mode':'liepin_autopilot','account_runner':True,'active_case_id':c['id']}
    m.busy=lambda platform=None:seen.append(platform) or (liepin_runner if platform in (None,'liepin') else None)
    released,_=publish_validated(lab,t)
    assert released['version_id'] and seen==['boss']


def test_catalog_leaves_published_drafts_out_of_the_page_state(setup):
    # 11-30 工作台刷新慢：状态里带了 114 份草案（99 份已发布，约 2.4MB）。页面只用没发布的草案（任务执行时间与岗位事实的修改草稿）；
    # 已发布的那一版另存在版本记录里。数据库里的草案全部保留（发布可追溯），只是不再发给页面。
    lab,m,t,c=setup;draft=lab.draft(t['id'],{})
    bundle=copy.deepcopy(draft['bundle']);bundle['config']['goal']='经过测试的新目标'
    draft=lab.draft(t['id'],{'draft_id':draft['id'],'expected_revision':1,'bundle':bundle})
    lab.publish(t['id'],{'draft_id':draft['id'],'expected_revision':draft['revision'],'test_id':passing_test(lab,draft)['id']})
    open_draft=lab.draft(t['id'],{})
    assert [d['id'] for d in lab.catalog()['drafts']]==[open_draft['id']]
    assert m.db.get('agent_draft',draft['id'])['status']=='published'


def _liepin_task(m,c):
    case=m.cases.create('https://h.liepin.com/job/showlistpage');m.cases.bind_job(case,{'title':'招聘顾问','requirements':'负责人才寻访与交付。支持远程协作。'})
    case['anonymous_job']=copy.deepcopy(c['anonymous_job']);m.cases.set_autonomy(case,True,source='test');case['faq']=copy.deepcopy(c['faq']);m.cases.save(case)
    return m.definitions.save({'config':{'name':'猎聘寻访','website':'https://h.liepin.com/','scenario':'寻访','goal':'持续取得简历','engine':'liepin_sourcing','case_ids':[case['id']]}})


def test_liepin_is_no_longer_release_exempt(setup):
    # 12-01 3a 任务 7（设计 5.8）：猎聘打开写入后 R1 发布豁免自动去掉：版本工作空间照常建（legacy_unverified），没通过完整隔离验收就拒绝启动。
    from cloakup.agent_workspace import StartBlocked,release_exempt,task_release_exempt
    lab,m,t,c=setup;lt=_liepin_task(m,c)
    assert release_exempt(lt['config']) is False and task_release_exempt(m.db,lt['id']) is False
    assert lt['id'] in {r['id'] for r in lab.catalog()['releases']}
    assert m.db.get('agent_release',lt['id'])['validation']=='legacy_unverified'
    with pytest.raises(StartBlocked) as blocked:assert_release_ready(m,lt['id'])
    assert blocked.value.code=='release_not_validated'
    assert lab.draft(lt['id'],{})['bundle']['config']['engine']=='liepin_sourcing'


async def test_liepin_simulation_uses_liepin_capabilities(setup,monkeypatch,tmp_path):
    # 12-01 3a 任务 7（设计 5.8）：猎聘任务的隔离验收按猎聘的能力集合模拟：capabilities 带平台、控件取 liepin_requests.inspect 的形状；
    # 模拟里没有交换联系方式类能力（同意或发起换电话／微信），索要简历由猎聘的人工阶段给出。
    lab,m,t,c=setup;lt=_liepin_task(m,c);draft=lab.draft(lt['id'],{})
    from cloakup import conversation_semantics as cs,decision_runtime as dr
    async def fake(manager,case,person,plan):
        answer={'action':'continue','source':'harness_context','semantic_route':'continue','text':'您好，方便的话可以聊聊。','reason':'正常交流','fact_indices':[],'resume_readiness':'ready','sources':[],'parts':['welcome'],'missing_information':[]}
        return {'state_key':fingerprint(case,person),'answer':answer,'model_input':{'conversation':[]},'harness_trace':{'runtime':'fake'},'system_prompt':'synthetic'}
    monkeypatch.setattr(cs,'ensure',fake)
    seen=[];real=dr.capabilities
    def capabilities(case,person,snapshot,controls,platform='boss'):
        result=real(case,person,snapshot,controls,platform);seen.append((platform,controls,dict(result[0])));return result
    monkeypatch.setattr(dr,'capabilities',capabilities)
    fixture=lab.fixtures(draft,{'mode':'simulate','text':'可以聊聊吗？'})
    result=await simulate_bundle(draft['bundle'],fixture,None,tmp_path/'isolated',m.db.get('disclosure_consent','recruiting-conversation'))
    assert result['real_writes']==0 and seen
    platform,controls,actions=seen[0]
    assert platform=='liepin' and controls['buttons']=={'ask_resume':{'enabled':True}} and controls['contact_requests']==[] and controls['cards']==[]
    assert not {'accept_wechat','accept_phone','exchange_phone','exchange_wechat','request_contact','request_both'}&set(actions)
    assert '管理员亲手点' in actions.get('ask_resume','')
    # BOSS 任务照旧按 BOSS 模拟。
    seen.clear();boss=lab.draft(t['id'],{})
    await simulate_bundle(boss['bundle'],lab.fixtures(boss,{'mode':'simulate','text':'可以聊聊吗？'}),None,tmp_path/'isolated-boss',m.db.get('disclosure_consent','recruiting-conversation'))
    assert seen and seen[0][0]=='boss' and seen[0][1]=={'requests':[],'accepted':[],'buttons':{'ask_resume':{'enabled':True}}}


async def test_liepin_validation_covers_first_contact_scenario(setup,monkeypatch,tmp_path):
    # 12-02 猎聘第 3b 批 Task 8：猎聘放开首聊后，完整隔离验收多一个必需场景——我方招呼语（岗位绑定的原文）发出后候选人回复（“我发起的”里接手的会话），
    # 门槛与候选人先打招呼的 greeting 场景相同（继续交流）；缺了它不算完整验收。岗位没有单独的首聊语时用通用首聊语的默认主句（12-26）；首聊关着的猎聘替身和 BOSS 的场景清单不变。
    import dataclasses
    from cloakup import agent_workspace as aw,conversation_semantics as cs,decision_runtime as dr,sourcing_platform as sp
    lab,m,t,c=setup;lt=_liepin_task(m,c);cid=lt['config']['case_ids'][0]
    boss_before=default_fixtures(lab.draft(t['id'],{})['bundle'])
    case=m.cases.load(cid);case['job_sourcing']={'greeting':'您好，方便聊聊吗？','outreach_terms':[],'recommend_filters':[]};m.cases.save(case)
    draft=lab.draft(lt['id'],{});fixtures=default_fixtures(draft['bundle'])
    silent=copy.deepcopy(draft['bundle']);silent['sources'][0]['sourcing']['greeting']='';silent['config']['greeting']=''
    from cloakup.liepin_greetings import DEFAULT
    common=default_fixtures(silent);bare=[f for f in common if not f['id'].endswith(':first_contact_reply')]
    assert bare and [f['messages'][0]['text'] for f in common if f not in bare]==[DEFAULT[0]]
    assert aw.first_contact_scenario('liepin') is True and aw.first_contact_scenario('boss') is False and aw.first_contact_scenario('nope') is False
    added=[f for f in fixtures if f not in bare]
    assert [f['id'] for f in added]==[cid+':first_contact_reply'] and len(fixtures)==len(bare)+1
    greeting=next(f for f in fixtures if f['id']==cid+':greeting')
    assert added[0]['messages']==[{'direction':'out','text':'您好，方便聊聊吗？'},{'direction':'in','text':'您好，可以聊聊'}]
    assert (added[0]['expected_routes'],added[0]['mandatory'],added[0]['has_resume'],added[0]['pending_resume'])==(greeting['expected_routes'],True,False,False)==(['continue'],True,False,False)
    assert lab.fixtures(draft,{'mode':'validate'})==fixtures
    # 完整验收的门槛：少了首聊场景的通过记录不能发布。
    record=passing_test(lab,draft);assert aw.incomplete_validation(record,draft['bundle']) is None
    short={**record,'fixtures':[f for f in fixtures if f is not added[0]],'result':{**record['result'],'outcomes':[o for o in record['result']['outcomes'] if o['fixture_id']!=added[0]['id']]}}
    assert '缺少必需场景' in aw.incomplete_validation(short,draft['bundle'])
    # 模拟：这条会话按系统发起算（来源 system、有一条已送达的首聊记录），经真实的 capabilities（猎聘能力集合）与动作校验；路线不是继续交流就不通过。
    route={'value':'continue'}
    async def fake(manager,case,person,plan):
        answer={'action':'answer','source':'harness_context','semantic_route':route['value'],'text':'您好，方便的话可以聊聊。','reason':'正常交流','fact_indices':[],'resume_readiness':'ready','sources':[],'parts':['welcome'],'missing_information':[]}
        return {'state_key':fingerprint(case,person),'answer':answer,'model_input':{'conversation':[]},'harness_trace':{'runtime':'fake'},'system_prompt':'synthetic'}
    monkeypatch.setattr(cs,'ensure',fake)
    seen=[];real=dr.capabilities
    def capabilities(case,person,snapshot,controls,platform='boss'):
        seen.append((platform,copy.deepcopy(person)));return real(case,person,snapshot,controls,platform)
    monkeypatch.setattr(dr,'capabilities',capabilities)
    consent=m.db.get('disclosure_consent','recruiting-conversation')
    result=await simulate_bundle(draft['bundle'],[greeting,added[0]],None,tmp_path/'isolated',consent)
    assert result['passed'] and result['real_writes']==0 and [o['fixture_id'] for o in result['outcomes']]==[greeting['id'],added[0]['id']]
    (_,first),(platform,person)=seen
    assert platform=='liepin' and person['conversation_origin']=='system' and [m_['direction'] for m_ in person['history']]==['out','in']
    assert [(o['intent'],o['status'],o['text']) for o in person['outbox']]==[('first_contact','sent','您好，方便聊聊吗？')]
    assert 'conversation_origin' not in first and first['outbox']==[]
    assert result['outcomes'][1]['available_actions']==result['outcomes'][0]['available_actions'] and result['outcomes'][1]['action']==result['outcomes'][0]['action']
    route['value']='decline'
    assert (await simulate_bundle(draft['bundle'],[added[0]],None,tmp_path/'isolated-2',consent))['passed'] is False
    # 首聊关着的猎聘（3a 的状态）没有这个场景；BOSS 的场景清单与之前一字不差。
    monkeypatch.setitem(sp._ADAPTERS,'liepin',dataclasses.replace(sp.adapter_for('liepin'),outreach_enabled=False))
    assert default_fixtures(draft['bundle'])==[f for f in fixtures if f is not added[0]]
    assert default_fixtures(lab.draft(t['id'],{})['bundle'])==boss_before and not any('first_contact' in f['id'] for f in boss_before)


async def test_failed_fixture_keeps_the_reason_the_check_gave(setup,monkeypatch,tmp_path):
    # 12-07：clarify 场景当天三次没通过（12:02、14:17、20:28），记录里只有一句笼统的“隐私复核或模型/动作校验未通过”，
    # 看不出是哪条校验拦下的。系统自己写的校验原因（SourcingError／ValueError）一并记下；别的异常只记类型，不带原文。
    lab,m,t,c=setup;draft=lab.draft(t['id'],{})
    from cloakup import conversation_semantics as cs
    from cloakup.sourcing import SourcingError
    async def refused(manager,case,person,plan):raise SourcingError('语义不清只能澄清，不能编造事实')
    monkeypatch.setattr(cs,'ensure',refused)
    fixture=lab.fixtures(draft,{'mode':'simulate','text':'那这个具体怎么算呢？'})
    result=await simulate_bundle(draft['bundle'],fixture,None,tmp_path/'isolated',m.db.get('disclosure_consent','recruiting-conversation'))
    o=result['outcomes'][0]
    assert not result['passed'] and o['error_type']=='SourcingError' and o['error']=='隐私复核或模型/动作校验未通过，未执行任何真实动作'
    assert o['detail']=='语义不清只能澄清，不能编造事实'
    async def broke(manager,case,person,plan):raise KeyError('候选人原话不该出现在这里')
    monkeypatch.setattr(cs,'ensure',broke)
    result=await simulate_bundle(draft['bundle'],fixture,None,tmp_path/'isolated2',m.db.get('disclosure_consent','recruiting-conversation'))
    assert result['outcomes'][0]['error_type']=='KeyError' and result['outcomes'][0]['detail'] is None


def test_draft_allows_job_without_anonymous_job_issue2_12_11(setup):
    # 12-11 Windows 现场（issue #2）：岗位还没有脱敏岗位要求（anonymous_job 为 None），自动化直接建草案返回 500。
    lab,m,t,c=setup;case=m.cases.load(c['id']);case['anonymous_job']=None;m.cases.save(case)
    draft=lab.draft(t['id'],{})
    assert draft['bundle']['sources'][0]['anonymous_job'] is None
    assert default_fixtures(draft['bundle'])
    bad=copy.deepcopy(draft['bundle']);bad['sources'][0]['anonymous_job']={'role':'招聘顾问'}
    with pytest.raises(Exception):lab.draft(t['id'],{'draft_id':draft['id'],'expected_revision':1,'bundle':bad})


def _without_jd(m,c):
    """12-24 猎聘现场：从平台职位列表新建的岗位还没绑定职位、没读 JD，job.snapshot 是 None。"""
    case=m.cases.load(c['id']);case['job']['snapshot']=None;case['anonymous_job']=None;m.cases.save(case)


def test_draft_and_publish_allow_job_without_jd_12_24(setup):
    # 12-24 21:38 猎聘现场：三个岗位都没读 JD，应用方案建草案时 AttributeError（None.pop），隔离验收没开始。
    lab,m,t,c=setup;_without_jd(m,c)
    draft=lab.draft(t['id'],{})
    assert draft['bundle']['sources'][0]['job']['snapshot'] is None and default_fixtures(draft['bundle'])
    lab.publish(t['id'],{'draft_id':draft['id'],'expected_revision':draft['revision'],'test_id':passing_test(lab,draft)['id']})
    assert m.cases.load(c['id'])['job']['snapshot'] is None


def test_draft_takes_the_jd_read_after_the_release_12_24(setup):
    # 12-24：生效版本存的是空快照，岗位之后绑定职位读到了 JD（岗位名也可能换成职位名）：草案用岗位当前的，发布后 JD 不丢。
    lab,m,t,c=setup;_without_jd(m,c);lab.bootstrap(t['id'])
    m.cases.bind_job(m.cases.load(c['id']),{'title':'资深招聘顾问','requirements':'负责人才寻访。'})
    draft=lab.draft(t['id'],{});job=draft['bundle']['sources'][0]['job']
    assert job==m.cases.load(c['id'])['job'] and job['snapshot']['requirements']=='负责人才寻访。'
    lab.publish(t['id'],{'draft_id':draft['id'],'expected_revision':draft['revision'],'test_id':passing_test(lab,draft)['id']})
    assert m.cases.load(c['id'])['job']==job


def test_draft_cannot_write_a_jd_the_job_never_read_12_24(setup):
    # 岗位没读过 JD 时，草案里手写 JD 给出明确原因，不是程序错误。
    lab,m,t,c=setup;_without_jd(m,c);draft=lab.draft(t['id'],{})
    bundle=copy.deepcopy(draft['bundle']);bundle['sources'][0]['job']['snapshot']={'requirements':'手写的要求'}
    with pytest.raises(ValueError,match='还没有读到 JD'):lab.draft(t['id'],{'draft_id':draft['id'],'expected_revision':1,'bundle':bundle})


def test_runtime_only_change_with_job_without_jd_12_24(setup):
    # 更新重启后的自动验收发布也要比较 JD：两边都是空快照算没变；之后读到了 JD 算变了，不自动发布。
    from cloakup.agent_workspace import runtime_only_change
    lab,m,t,c=setup;_without_jd(m,c);draft=lab.draft(t['id'],{})
    lab.publish(t['id'],{'draft_id':draft['id'],'expected_revision':draft['revision'],'test_id':passing_test(lab,draft)['id']})
    assert runtime_only_change(m,t['id']) is None
    m.cases.bind_job(m.cases.load(c['id']),{'title':c['job']['label'],'requirements':'负责人才寻访。'})
    assert 'JD 与生效版本不一致' in runtime_only_change(m,t['id'])


def test_saving_a_draft_whose_base_was_published_over_rebases_it_12_12(setup):
    # 12-12 issue #4：草案建立后本任务又发布过别的改动，再保存这份草案时按当前生效版本重建：保留本草案的改动、带上别人已发布的改动，之后能正常发布。
    lab,m,t,c=setup;stale=lab.draft(t['id'],{})
    other=lab.draft(t['id'],{});bundle=copy.deepcopy(other['bundle']);bundle['config']['goal']='另一处已发布的目标'
    other=lab.draft(t['id'],{'draft_id':other['id'],'expected_revision':1,'bundle':bundle})
    lab.publish(t['id'],{'draft_id':other['id'],'expected_revision':other['revision'],'test_id':passing_test(lab,other)['id']})
    release=lab.bootstrap(t['id']);task=m.definitions.get(t['id'])
    assert stale['base_release_revision']!=release['revision']
    mine=copy.deepcopy(stale['bundle']);mine['config']['name']='改过名字的任务'
    saved=lab.draft(t['id'],{'draft_id':stale['id'],'expected_revision':stale['revision'],'bundle':mine})
    assert saved['base_release_revision']==release['revision'] and saved['base_task_revision']==task['revision'] and saved['base_version_id']==release['version_id']
    assert saved['bundle']['config']['name']=='改过名字的任务' and saved['bundle']['config']['goal']=='另一处已发布的目标'
    assert [x['path'] for x in saved['changes']]==['config.name']
    released=lab.publish(t['id'],{'draft_id':saved['id'],'expected_revision':saved['revision'],'test_id':passing_test(lab,saved)['id']})
    config=m.definitions.get(t['id'])['config']
    assert released['revision']==release['revision']+1 and config['name']=='改过名字的任务' and config['goal']=='另一处已发布的目标'


def test_rebase_keeps_the_draft_value_when_both_sides_changed_the_same_field_12_12(setup):
    lab,m,t,c=setup;stale=lab.draft(t['id'],{})
    mine=copy.deepcopy(stale['bundle']);mine['config']['goal']='草案里的目标'
    stale=lab.draft(t['id'],{'draft_id':stale['id'],'expected_revision':1,'bundle':mine})
    other=lab.draft(t['id'],{});bundle=copy.deepcopy(other['bundle']);bundle['config']['goal']='已发布的目标'
    other=lab.draft(t['id'],{'draft_id':other['id'],'expected_revision':1,'bundle':bundle})
    lab.publish(t['id'],{'draft_id':other['id'],'expected_revision':other['revision'],'test_id':passing_test(lab,other)['id']})
    saved=lab.draft(t['id'],{'draft_id':stale['id'],'expected_revision':stale['revision'],'bundle':stale['bundle']})
    assert saved['bundle']['config']['goal']=='草案里的目标' and saved['base_release_revision']==lab.bootstrap(t['id'])['revision']


def test_rebase_merges_job_snapshots_by_case_id_12_12():
    from cloakup.agent_workspace import rebase
    old={'sources':[{'case_id':'a','faq':[1]},{'case_id':'b','faq':[1]}]}
    mine={'sources':[{'case_id':'a','faq':[1,2]},{'case_id':'b','faq':[1]}]}
    current={'sources':[{'case_id':'a','faq':[1]},{'case_id':'b','faq':[1,3]},{'case_id':'c','faq':[]}]}
    assert rebase(old,mine,current)=={'sources':[{'case_id':'a','faq':[1,2]},{'case_id':'b','faq':[1,3]},{'case_id':'c','faq':[]}]}
    gone={'sources':[{'case_id':'a','faq':[1]}]}
    assert rebase(old,mine,gone)=={'sources':[{'case_id':'a','faq':[1,2]}]}


async def test_validation_does_not_wait_for_another_tasks_release_12_12(setup,monkeypatch):
    # 12-12 现场：两个任务的自动验收一个跑完才轮到下一个（猎聘约 2 分钟、BOSS 约 4.5 分钟，BOSS 每次多等 2 分多钟），今天 7 次重启光验收停了约 45 分钟。
    # 各任务的隔离验收互不相干，可以同时跑；只有发布、环境测试、恢复这几步仍然一个一个来。
    import asyncio
    lab,m,t,c,calls=_auto_release(setup,monkeypatch)
    before=lab.db.get('agent_release',t['id'])['revision']
    lock=m.auto_release_lock=asyncio.Lock();await lock.acquire()          # 另一个任务正处在发布、环境测试或恢复这几步
    assert m.request_auto_release(t['id'],'service_restart') is True
    for _ in range(200):
        await asyncio.sleep(0.005)
        if calls['validate'] and lab.db.get('auto_release',t['id']).get('stage')=='publish':break
    assert calls['validate']==1                                            # 验收没有等：已经跑完
    assert calls['starts']==[] and lab.db.get('agent_release',t['id'])['revision']==before   # 发布和恢复在等前一个任务
    lock.release();await m.auto_release_flows[t['id']]
    assert calls['starts']==[(t['id'],'system','auto_release_after_code_change')] and lab.db.get('auto_release',t['id'])['result']=='published'
    assert lab.db.get('agent_release',t['id'])['revision']==before+1


def test_validation_summary_names_jobs_without_saved_facts_12_27():
    # 12-27 猎聘现场：两个岗位没有脱敏岗位事实，隔离验收仍显示“全部通过”，看不出首聊发不出去。
    from cloakup.agent_workspace import test_summary as summary
    source=lambda label,job:{'case_id':label,'job':{'label':label},'anonymous_job':job,'facts':[]}
    record={'id':'x','status':'passed','result':{'outcomes':[{'passed':True}]},'bundle':{'sources':[source('岗位甲',None),source('岗位乙',{'role':'顾问','requirements':['沟通能力好']})]}}
    assert summary(record)['missing_facts']==['岗位甲'] and summary(record)['summary']=={'passed':1,'total':1}
    record['bundle']['sources'].pop(0);assert 'missing_facts' not in summary(record)


def test_legacy_summary_distinguishes_absent_facts_from_empty_and_handles_missing_label():
    from cloakup.agent_workspace import test_summary as summary
    old={'case_id':'abcdef123456','anonymous_job':{'role':'顾问','requirements':['本科及以上学历']}}
    sources=[old,dict(old,facts=[]),dict(old,facts=[],job=None,case_id='other'),{'anonymous_job':None}]
    assert summary({'bundle':{'sources':sources}})['missing_facts']==['abcdef12','other','未命名岗位']
