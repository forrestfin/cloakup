"""12-03 Windows 迁移 Task 4：只迁配置，不迁候选人、会话、审计、运行和发布验收记录。"""
import pytest
from cloakup import config_migration as M
from cloakup.account_execution import AccountExecution
from cloakup.platform import TaskStore
from cloakup.sourcing import CaseStore
from cloakup.storage import Database

NOW=1_800_000_000.0


def _source(root):
 db=Database(root);store=CaseStore(root,db)
 case=store.create('https://www.zhipin.com/web/chat/job-list');store.bind_job(case,{'title':'岗位甲','requirements':'招聘要求'})
 store.set_autonomy(case,True,source='test')
 task=TaskStore(db).save({'config':{'name':'任务','schedule':{'enabled':False},'website':'https://www.zhipin.com/','scenario':'寻访','goal':'取得简历','engine':'boss_sourcing','sourcing_mode':'quota','case_ids':[case['id']]}})
 AccountExecution(db).set_task(task['id'],[case['id']],'running')
 case=store.load(case['id'])
 case['candidates']={'p1':{'id':'p1','profile':{'name':'张三'},'outbox':[],'conversation_origin':'admin_manual','conversation':{'chat_id':'chat-1','receiver':'张三','job_title':'岗位甲'}},
                     'p2':{'id':'p2','profile':{},'outbox':[],'conversation':{'chat_id':'chat-2','receiver':'李四','job_title':'岗位甲'}}}
 case.update(deferred_chat_ids=['chat-9'],first_contact_checked={'x':1},agent_release_id='r1',
             recommend_pool={'cards':[{'geek_id':'g-1','name':'王五'}],'filters':[{'k':'v'}],'observed_at':1.0})
 store.audit(case,'note',detail='审计')
 for kind,key,payload in [('run','r1',{'id':'r1'}),('attention','a1',{'id':'a1'}),('resume_file','f1',{'id':'f1'}),('agent_release',task['id'],{'version_id':'v'}),
                          ('followup_policy','default',{'id':'default','policy':{'x':1}}),('outreach_level','boss',{'level':2,'locked':True,'since_day':'2026-12-01','history':[{'a':1}]}),
                          ('disclosure_consent','recruiting-conversation',{'enabled':True}),('scenario_template','t1',{'id':'t1','revision':3,'policy':{}})]:
  db.put(kind,key,payload)
 PROCESS={'verification':'menu_observed','verified_at':2.0,'verification_run_id':'run','observed_case_ids':[case['id']],'test_id':'t','release_id':'v','harness_trace':{'x':1},
          'model_input':{'x':1},'system_prompt':'提示词','prompt_sha256':'h','reply':'r','goal_checked_at':3.0}
 for ident,at,extra in [('a'*32,10.0,{}),('b'*32,20.0,PROCESS),('c'*32,5.0,{})]:
  db.put('plan',ident,{'id':ident,'task_id':task['id'],'task_revision':task['revision'],'origin':'llm','plan':{'steps':[ident],'success_criteria':[],'risks':[]},'at':at,'signature':'old',
                       'goal_enforced':True,'planning_context_revision':2,**extra})
 db.put('plan','d'*32,{'id':'d'*32,'task_id':'f'*32,'plan':{'steps':[]},'at':99.0})  # 不存在（未导出）的任务
 return db,case,task


def test_export_keeps_only_whitelisted_fields(tmp_path):
 db,case,task=_source(tmp_path)
 bundle=M.export_config(db)
 kinds={d['kind'] for d in bundle['documents']}
 assert kinds<=set(M.CONFIG_KINDS)|{'case','task','account_task','outreach_level','plan'}
 assert {'run','attention','resume_file','agent_release'}.isdisjoint(kinds)
 exported=next(d['payload'] for d in bundle['documents'] if d['kind']=='case')
 assert set(exported)<=set(M.CASE_FIELDS) and 'job_sourcing' in exported
 assert exported['recommend_pool']=={'filters':[{'k':'v'}]}
 member=next(d['payload'] for d in bundle['documents'] if d['kind']=='account_task')
 assert set(member)<=set(M.ACCOUNT_TASK_FIELDS) and 'history' not in member and 'release_id' not in member
 assert next(d['payload'] for d in bundle['documents'] if d['kind']=='outreach_level')=={'level':2,'locked':True}
 assert set(next(d['payload'] for d in bundle['documents'] if d['kind']=='task'))=={'id','config','created_at','revision'}
 assert M.manifest(bundle)['case'][case['id']]==sorted(exported)
 plans=[d for d in bundle['documents'] if d['kind']=='plan']
 assert [d['id'] for d in plans]==['b'*32]  # 每个已导出任务只导最新一条，旧计划和别的任务的计划不导
 assert set(plans[0]['payload'])=={'id','task_id','task_revision','origin','plan','at','signature','goal_enforced','planning_context_revision'}


def test_export_carries_no_conversation_identifiers(tmp_path):
 # 12-04 管理员：只迁配置，不带候选人会话；配置包里没有会话标识列表。
 _source(tmp_path)
 assert set(M.export_config(Database(tmp_path)))=={'format','exported_at','documents'}


def test_import_pauses_tasks_and_zeroes_first_contact(tmp_path):
 db,case,task=_source(tmp_path/'old');bundle=M.export_config(db)
 new=Database(tmp_path/'new');M.import_config(new,bundle,now=NOW)
 member=new.get('account_task',task['id'])
 assert member['status']=='paused' and member['history']==[{'at':NOW,'actor':'admin','reason':'migration_import','status':'paused'}]
 assert new.get('task',task['id'])['config']['execution']['daily_new_limit']==0
 imported=new.get('case',case['id'])
 assert imported['execution']['daily_new_limit']==0 and imported['autonomy']['daily_new_limit']==0
 cut=new.get('migration_cutover','current')
 assert cut['at']==NOW and cut['platforms']==['boss'] and 'rehearsal' not in cut and 'admin_manual_chats' not in cut
 assert cut['original_daily_new_limit']=={'task:'+task['id']:task['config']['execution']['daily_new_limit'],
                                          'case:'+case['id']:case['execution']['daily_new_limit'],'case:'+case['id']+':autonomy':case['autonomy']['daily_new_limit']}
 assert task['config']['execution']['daily_new_limit']>0


def test_import_is_idempotent(tmp_path):
 db,_case,_task=_source(tmp_path/'old');bundle=M.export_config(db)
 new=Database(tmp_path/'new');first=M.import_config(new,bundle,now=NOW)
 before={(d['kind'],d['id']):new.revision(d['kind'],d['id']) for d in bundle['documents']}
 assert M.import_config(new,bundle,now=NOW)==first
 assert M.import_config(new,bundle,now=NOW+60)==first  # 同一个包隔一会儿重跑脚本，也不重复写
 assert {k:new.revision(*k) for k in before}==before and 'migration_cutover' in first


def test_import_refuses_different_cutover(tmp_path):
 db,_case,_task=_source(tmp_path/'old');bundle=M.export_config(db)
 new=Database(tmp_path/'new');new.put('migration_cutover','current',{'at':NOW-1,'exported_at':1.0})
 with pytest.raises(ValueError,match='已经导入过'):M.import_config(new,bundle,now=NOW)


def test_import_refuses_non_empty_database(tmp_path):
 db,_case,_task=_source(tmp_path/'old');bundle=M.export_config(db)
 with pytest.raises(ValueError,match='不是空库'):M.import_config(db,bundle,now=NOW)
 with pytest.raises(FileNotFoundError):db.get('migration_cutover','current')


def test_imported_case_loads(tmp_path):
 db,case,_task=_source(tmp_path/'old');bundle=M.export_config(db)
 M.import_config(Database(tmp_path/'new'),bundle,now=NOW)
 store=CaseStore(tmp_path/'new');loaded=store.load(case['id'])
 assert [c['id'] for c in store.list()]==[case['id']]  # 工作台按 updated_at 排序列出岗位，导入时要补上
 assert loaded['candidates']=={} and loaded['audit']==[] and loaded['events']==[] and 'agent_release_id' not in loaded
 assert loaded['autonomy']['daily_new_limit']==0 and loaded['job_sourcing']


def test_imported_revisions_match_payload_so_admin_can_save(tmp_path):
 """任务、通用方案保存时按文档里的 revision 核对库里的修订号；导入后两者必须一致，否则管理员一保存就报“已被修改”。"""
 db,_case,task=_source(tmp_path/'old');bundle=M.export_config(db)
 new=Database(tmp_path/'new');M.import_config(new,bundle,now=NOW)
 assert new.revision('scenario_template','t1')==3 and new.revision('task',task['id'])==task['revision']==new.get('task',task['id'])['revision']
 saved=TaskStore(new).save({'config':new.get('task',task['id'])['config'],'expected_revision':task['revision']},task['id'])
 assert saved['revision']==task['revision']+1


def test_imported_plan_is_the_latest_and_current(tmp_path):
 """导入后 agent_workspace 用 max(at) 取到的就是导出的最新计划；按导入后的配置重签，工作台不把它当成“依据已变化”。"""
 from cloakup.workbench import Workbench
 db,_case,task=_source(tmp_path/'old');bundle=M.export_config(db)
 M.import_config(Database(tmp_path/'new'),bundle,now=NOW)
 new=Database(tmp_path/'new')
 latest=max((p for p in new.list('plan') if p.get('task_id')==task['id']),key=lambda p:p.get('at') or 0)
 assert latest['id']=='b'*32 and latest['plan']['steps']==['b'*32] and latest['signature']!='old'
 m=Workbench(tmp_path/'new')
 try:records=[p for p in m.task_plan_records() if p['task_id']==task['id']]
 finally:m.close()
 assert [(p['id'],p['stale']) for p in records]==[('b'*32,False)]


def test_import_refuses_plan_for_missing_task_in_chinese(tmp_path):
 # 12-04 终审第 7 条：配置包里有计划对应的任务不在包里（手改或拷坏），报中文原因，不抛 StopIteration。
 db,_case,_task=_source(tmp_path/'old');bundle=M.export_config(db)
 plan=next(d for d in bundle['documents'] if d['kind']=='plan')
 bundle['documents'].append({**plan,'id':'e'*32,'payload':{**plan['payload'],'id':'e'*32,'task_id':'0'*32}})
 with pytest.raises(ValueError,match='任务'):M.import_config(Database(tmp_path/'new'),bundle,now=NOW)


def test_import_script_prints_restore_values_by_task(tmp_path):
 # 12-04 终审第 7 条：工作台只按任务恢复每日首聊总额；case:* 原值只作参考，单独列出、提示不要手动改。
 import runpy
 from pathlib import Path
 restore=runpy.run_path(str(Path(__file__).resolve().parents[1]/'scripts'/'import_config.py'))['restore_text']
 text=restore({'task:t1':20,'case:c1':5,'case:c1:autonomy':3})
 head,_,tail=text.partition('仅供参考，不要手动改')
 assert '观察期结束后，在工作台「岗位与首聊额度 → 每日首聊总额」恢复为：' in head and 'task:t1 = 20' in head and 'case:' not in head
 assert 'case:c1 = 5' in tail and 'case:c1:autonomy = 3' in tail and 'task:' not in tail
