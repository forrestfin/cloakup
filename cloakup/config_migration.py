"""12-03 Windows 迁移：只导出、导入配置，不迁过程数据（管理员 2026-12-03 决定）。

白名单出自设计文档 §2（docs/superpowers/specs/2026-12-03-windows-native-migration-design.md）。岗位文档 case 里配置和候选人、审计混在一起，
所以按字段挑出配置；白名单外的字段和类别一律不导。导入只往空库写，写完所有账号任务都是“管理员暂停”、每日首聊额度置 0（原值记进
migration_cutover/current，观察期后由管理员恢复）。
"""
import copy,time
from sqlalchemy import select
from .storage import documents,versions

CASE_FIELDS=('id','created_at','job','anonymous_job','platform_job','source_job_snapshot','faq','confirmed_facts','task_policy','execution','autonomy','send_policy',
 'search_plan','recommend_filters','recommend_pool','job_sourcing','sourcing_channel','outreach_isolation_exceptions','platform','platform_source','greeting_draft',
 'desired_greeting','platform_greeting_text','conversation_prompt','ai_data_policy','config_revision','stage')
# recommend_pool 是 {'cards': 推荐卡片（候选人，过程数据）, 'filters': 当时的筛选条件, 'observed_at'}：只有 filters 是配置。
RECOMMEND_POOL_FIELDS=('filters',)
CONFIG_KINDS=('followup_policy','disclosure_consent','scenario_template','scenario_version','scenario_binding','first_contact_greetings')  # 12-26 猎聘通用首聊语
# revision 跟着导：任务保存按它核对库里的修订号（platform.TaskStore.save），scenario_binding 也记着它。
TASK_FIELDS=('id','config','created_at','revision')
ACCOUNT_TASK_FIELDS=('id','case_ids','environment_id','work_factor','auto_restart')
OUTREACH_LEVEL_FIELDS=('level','locked')
# 任务的参考计划（发布内容之一）：每个已导出任务只导最新一条（与 agent_workspace 比对生效版本时相同，按 at 取最大），
# 不带核验、验收、发布记录和模型原始输入输出（verification、test_id、release_id、harness_trace、model_input、system_prompt、reply 等）。
PLAN_FIELDS=('id','task_id','task_revision','origin','plan','at','signature','goal_enforced','original_success_criteria','planning_context_revision')
CUTOVER=('migration_cutover','current')
FORMAT=1


def _rows(db,kinds):
 """按 (kind, id) 读出文档；Database.list 不带记录标识，这里直接只读查询。"""
 with db.engine.connect() as c:
  return [(r.kind,r.id,copy.deepcopy(r.payload)) for r in c.execute(select(documents.c.kind,documents.c.id,documents.c.payload).where(documents.c.kind.in_(kinds)).order_by(documents.c.kind,documents.c.id))]


def _pick(payload,fields):return {k:copy.deepcopy(payload[k]) for k in fields if k in payload}


def _case(payload):
 item=_pick(payload,CASE_FIELDS)
 if isinstance(item.get('recommend_pool'),dict):item['recommend_pool']=_pick(item['recommend_pool'],RECOMMEND_POOL_FIELDS)
 return item


PICK={'plan':lambda p:_pick(p,PLAN_FIELDS),'case':_case,'task':lambda p:_pick(p,TASK_FIELDS),'account_task':lambda p:_pick(p,ACCOUNT_TASK_FIELDS),'outreach_level':lambda p:_pick(p,OUTREACH_LEVEL_FIELDS),
      **{k:copy.deepcopy for k in CONFIG_KINDS}}


def export_config(db)->dict:
 docs=[];rows=_rows(db,tuple(PICK))
 tasks={key for kind,key,_ in rows if kind=='task'};latest={}
 for kind,key,payload in rows:
  if kind=='plan' and payload.get('task_id') in tasks and (payload.get('task_id') not in latest or (payload.get('at') or 0)>(latest[payload['task_id']][1].get('at') or 0)):latest[payload['task_id']]=(key,payload)
 keep={key for key,_ in latest.values()}
 for kind,key,payload in rows:
  if kind=='plan' and key not in keep:continue
  docs.append({'kind':kind,'id':key,'payload':PICK[kind](payload)})
 return {'format':FORMAT,'exported_at':time.time(),'documents':docs}


def manifest(bundle:dict)->dict:
 result={}
 for d in bundle['documents']:result.setdefault(d['kind'],{})[d['id']]=sorted(d['payload'])
 return result


def _zero(container,label,originals):
 if isinstance(container,dict) and 'daily_new_limit' in container:originals[label]=container['daily_new_limit'];container['daily_new_limit']=0


def _plan(bundle,now):
 """把包里的配置变成要写入的文档（不读库）；重导时用来算出同样的 manifest。"""
 if bundle.get('format')!=FORMAT:raise ValueError(f"配置包格式 {bundle.get('format')} 不认识，没有导入任何内容")
 docs=[];originals={};platforms=set()
 for d in bundle['documents']:
  kind,key,payload=d['kind'],d['id'],copy.deepcopy(d['payload'])
  if kind not in PICK:raise ValueError(f'配置包里有白名单外的类别 {kind}，没有导入任何内容')
  payload=PICK[kind](payload)
  if kind=='case':
   payload.update(candidates={},audit=[],events=[],updated_at=now);payload.pop('agent_release_id',None);platforms.add(payload.get('platform') or 'boss')
   _zero(payload.get('execution'),'case:'+key,originals);_zero(payload.get('autonomy'),'case:'+key+':autonomy',originals)
  elif kind=='task':
   payload['updated_at']=now;_zero((payload.get('config') or {}).get('execution'),'task:'+key,originals)
  elif kind=='account_task':
   payload.update(status='paused',history=[{'at':now,'actor':'admin','reason':'migration_import','status':'paused'}],updated_at=now)
  docs.append({'kind':kind,'id':key,'payload':payload})
 _resign(docs)
 cutover={'at':now,'exported_at':bundle['exported_at'],'platforms':sorted(platforms),'original_daily_new_limit':originals}
 docs.append({'kind':CUTOVER[0],'id':CUTOVER[1],'payload':cutover})
 return docs


def _resign(docs):
 """导入后任务修订号、首聊额度（置 0）和规划对话（不迁）都变了，参考计划签名必然过期，草案和决策就用不上它。
 按导入后的配置重签同内容计划（与岗位变更后 job_changes._refresh_plan 的做法相同）；签名算法与 workbench.task_plan_records 一致。"""
 from .task_planning import planning_signature
 from .task_policy import effective_task,overlay
 tasks=[d['payload'] for d in docs if d['kind']=='task'];members=[d['payload'] for d in docs if d['kind']=='account_task'];cases={d['id']:d['payload'] for d in docs if d['kind']=='case'}
 for d in docs:
  if d['kind']!='plan':continue
  task=next((t for t in tasks if t['id']==d['payload']['task_id']),None);loaded=[]
  if task is None:raise ValueError('配置包里的计划 '+str(d['id'])+' 对应的任务 '+str(d['payload'].get('task_id'))+' 不在包里（配置包可能被改过或不完整），没有导入任何内容；请在旧机器上重新导出')
  for cid in task['config'].get('case_ids',[]):
   if cid not in cases:continue
   case=copy.deepcopy(cases[cid]);owner=effective_task(None,cid,tasks=tasks,account_tasks=members)
   loaded.append(overlay(case,owner) if owner else case)
  d['payload'].update(task_revision=task.get('revision'),signature=planning_signature({**task,'planning_context':{'revision':0,'messages':[]}},loaded))


def import_config(db,bundle:dict,*,now:float)->dict:
 docs=_plan(bundle,now);result=manifest({'documents':docs})
 try:existing=db.get(*CUTOVER)
 except FileNotFoundError:existing=None
 if existing is not None:
  # 同一个包重导（脚本重跑）：什么都不改。
  if existing.get('at')==now or existing.get('exported_at')==bundle['exported_at']:return result
  raise ValueError('这个库已经导入过另一份配置包（迁移分界时间不同），没有导入任何内容；请换一个空库，或核对要用哪一份配置包')
 taken=[(d['kind'],d['id']) for d in docs if db.revision(d['kind'],d['id'])]
 if taken:raise ValueError(f'目标库不是空库（已有 {len(taken)} 条同名配置，例如 {taken[0][0]}/{taken[0][1]}），没有导入任何内容；配置只往新建的空库导入')
 # 库里的修订号沿用文档自带的 revision（任务、通用方案保存时按它核对库里的修订号，见 TaskStore.save、ScenarioWorkspace.save）；没有的从 1 开始。全部在一个事务里写。
 with db.engine.begin() as c:
  for d in docs:
   revision=d['payload'].get('revision');revision=revision if type(revision) is int and revision>=1 else 1
   c.execute(documents.insert().values(kind=d['kind'],id=d['id'],revision=revision,updated_at=now,payload=copy.deepcopy(d['payload'])))
   if d['kind']=='task':c.execute(versions.insert().values(kind=d['kind'],id=d['id'],revision=revision,at=now,payload=copy.deepcopy(d['payload'])))
 from .logbook import log
 cut=docs[-1]['payload']
 log('state',type='migration_import',actor='admin',reason='migration_import',task_ids=[d['id'] for d in docs if d['kind']=='account_task'],
     case_count=sum(d['kind']=='case' for d in docs),platforms=cut['platforms'],original_daily_new_limit=cut['original_daily_new_limit'])
 return result
