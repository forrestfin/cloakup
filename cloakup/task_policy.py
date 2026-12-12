"""Task-owned policies and business-hour gates; no browser keepalive actions."""
import copy,hashlib,json,re,time,uuid
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo,ZoneInfoNotFoundError

DEFAULT_SCHEDULE={'enabled':True,'timezone':'Asia/Shanghai','weekdays':[0,1,2,3,4],
 'windows':[{'start':'09:00','end':'12:00'},{'start':'13:30','end':'18:00'}]}
# 11-29 管理员决定去掉：休息由系统统一安排（account_execution.duty_tick），按任务的“连续工作／休息分钟”早已不起作用。
# 旧配置和旧页面还会带着这三项提交：照常接受，只是不再保存。
LEGACY_SCHEDULE_KEYS=('work_minutes','rest_min_minutes','rest_max_minutes')

# 11-28 警告后降强度（管理员选定低强度自动）；11-30 管理员把下午起点从 14:00 提前到 13:30：BOSS 账号任务的执行时段上限——工作日 9:30–12:00、13:30–18:00（上海时间），周末不运行。
# 实际执行时段是任务自己配置的时段与它的交集（boss_window_status），现有任务配置不用改；时段外不操作网站。只能改得更严（更短）。
# 12-05 管理员：统一调整为一周 7 天，9:30–12:00、13:30–20:00（BOSS、猎聘相同）。
CEILING_TEXT='每天 9:30–12:00、13:30–20:00'
BOSS_WINDOW_CEILING_DEFAULT={'enabled':True,'timezone':'Asia/Shanghai','weekdays':[0,1,2,3,4,5,6],'windows':[{'start':'09:30','end':'12:00'},{'start':'13:30','end':'20:00'}]}
BOSS_WINDOW_CEILING=BOSS_WINDOW_CEILING_DEFAULT
BOSS_WINDOW_REASON='当前不在系统允许的执行时段（'+CEILING_TEXT+'），保留登录资料，不操作网站'
# 11-30 18:22 管理员为尽快验证猎聘全流程临时放宽到 23:30；12-01 验证结束改回与 BOSS 相同。仍按平台各自取上限（以后可单独调）。
LIEPIN_WINDOW_CEILING_DEFAULT=copy.deepcopy(BOSS_WINDOW_CEILING_DEFAULT)
LIEPIN_WINDOW_CEILING=LIEPIN_WINDOW_CEILING_DEFAULT
LIEPIN_WINDOW_REASON=BOSS_WINDOW_REASON


def checked_schedule(value):
 if not isinstance(value,dict):raise ValueError('任务时间窗口必须为对象')
 cfg={**copy.deepcopy(DEFAULT_SCHEDULE),**{k:v for k,v in value.items() if k not in LEGACY_SCHEDULE_KEYS}}
 if set(cfg)!=set(DEFAULT_SCHEDULE) or type(cfg['enabled']) is not bool:raise ValueError('任务时间窗口字段不合法')
 try:ZoneInfo(cfg['timezone'])
 except (ZoneInfoNotFoundError,TypeError):raise ValueError('请选择有效时区')
 days=cfg['weekdays']
 if not isinstance(days,list) or not days or any(type(d) is not int or not 0<=d<=6 for d in days) or len(set(days))!=len(days):raise ValueError('请选择有效工作日')
 if not isinstance(cfg['windows'],list) or not 1<=len(cfg['windows'])<=6:raise ValueError('请设置1至6个每日工作时间段')
 spans=[]
 for window in cfg['windows']:
  if not isinstance(window,dict) or set(window)!={'start','end'}:raise ValueError('时间段格式应为开始和结束时间')
  if any(not isinstance(v,str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',v) for v in window.values()) or window['start']>=window['end']:raise ValueError('时间段必须同日且开始早于结束')
  spans.append((window['start'],window['end']))
 spans.sort()
 if any(b[0]<a[1] for a,b in zip(spans,spans[1:])):raise ValueError('工作时间段不能重叠')
 cfg['windows']=[{'start':a,'end':b} for a,b in spans]
 return cfg


def normalize_config(db,cfg):
 """Normalize operational rules; legacy business fields remain compatibility only."""
 from .job_config import DEFAULT_EXECUTION,execution_schema,limit_error
 from .agent_workspace import platform_for
 from .sourcing_platform import adapter_for
 checked_filters=adapter_for('boss').recommend.checked_filters  # 推荐筛选条件目前只有 BOSS 一套校验
 from .autonomy import validate_reply
 import jsonschema
 cfg['execution']={**copy.deepcopy(DEFAULT_EXECUTION),**copy.deepcopy(cfg.get('execution',{}))}
 # 追聊有独立的白天时段（9–20 点），不跟随执行时段延到深夜；次数与间隔收敛到体验底线。
 from .followup import limits
 cfg['execution'].update(limits(cfg['execution']))
 if 'execution' not in cfg:raise ValueError('缺少执行策略')
 # 12-02 第 3b 批 Task 8：每日首聊上限的最大值按任务所在平台（平台取自 engine）；BOSS 的校验与报错不变。
 platform=platform_for(cfg.get('engine'))
 try:jsonschema.validate(cfg['execution'],execution_schema(platform))
 except jsonschema.ValidationError as e:raise ValueError(limit_error(e,platform) or '任务执行策略格式不合法：'+e.message) from e
 if cfg['execution']['nudge_start_hour']>=cfg['execution']['nudge_end_hour']:raise ValueError('追聊开始时间必须早于结束时间')
 validate_reply(cfg['execution']['resume_receipt_message'],[],[])
 cfg['schedule']=checked_schedule(cfg.get('schedule',{}))
 cfg.setdefault('recommend_filters',[]);checked_filters(cfg['recommend_filters'])
 cfg.setdefault('greeting','')
 if not isinstance(cfg['greeting'],str) or len(cfg['greeting'])>100:raise ValueError('任务首聊话术最多100字')
 if cfg['greeting']:
  validate_reply(cfg['greeting'],[],[])
  from .greeting_policy import render
  for cid in cfg.get('case_ids',[]):
   render(cfg['greeting'],db.get('case',cid))
 return cfg


def effective_task(db,cid,tasks=None,account_tasks=None):
 """tasks/account_tasks 可传入已读的整表，批量计算时避免逐岗位重读。"""
 from .scenarios import is_sourcing
 tasks=[t for t in (db.list('task') if tasks is None else tasks) if is_sourcing(t['config'].get('engine')) and cid in t['config'].get('case_ids',[])]
 members={m['id']:m for m in (db.list('account_task') if account_tasks is None else account_tasks) if m['status']!='stopped' and cid in m['case_ids']}
 tasks.sort(key=lambda t:(t['id'] in members,members.get(t['id'],{}).get('status')=='running',t.get('updated_at',0)),reverse=True)
 return tasks[0] if tasks else None


def overlay(case,task):
 cfg=task['config']
 if 'execution' not in cfg:return case
 from .job_sourcing import resolve,apply
 profile=resolve(case,cfg)
 case['execution']=copy.deepcopy(cfg['execution'])
 apply(case,profile)
 case['task_policy']={'task_id':task['id'],'revision':task['revision'],'schedule':copy.deepcopy(cfg.get('schedule',DEFAULT_SCHEDULE))}
 case.setdefault('autonomy',{}).update({k:case['execution'][k] for k in ('poll_seconds','daily_new_limit','max_messages_per_candidate_day')})
 return case


def apply_to_cases(db,task):
 for cid in task['config'].get('case_ids',[]):
  try:case=db.get('case',cid)
  except FileNotFoundError:continue
  before={k:copy.deepcopy(case.get(k)) for k in ('execution','recommend_filters','desired_greeting','task_policy')}
  overlay(case,task)
  if before=={k:case.get(k) for k in before}:continue
  case['config_revision']=case.get('config_revision',0)+1
  case.setdefault('autonomy',{})['revision']=case.get('autonomy',{}).get('revision',0)+1
  for p in case.get('candidates',{}).values():
   p.pop('decision_wait_until',None);p.pop('harness_decision',None)
   for m in p.get('outbox',[]):
    if m['status'] in ('draft','approved'):m.update(status='stale',approved_fingerprint=None)
  from .case_audit import detach
  def build(previous):
   entry={'id':uuid.uuid4().hex,'at':time.time(),'kind':'task_policy_changed','candidate_id':None,'details':{'task_id':task['id'],'task_revision':task['revision'],'reason':'执行策略和追聊规则由所属任务统一管理；岗位只维护事实差异'},'previous_hash':previous}
   entry['hash']=hashlib.sha256(json.dumps(entry,sort_keys=True,ensure_ascii=False).encode()).hexdigest();return entry
  case['updated_at']=time.time();doc=detach(db,case);db.audit_append(cid,build);db.put('case',cid,doc)  # 12-12：审计记录在自己的表里，文档不带 audit


def window_status(schedule,now=None):
 cfg=schedule or DEFAULT_SCHEDULE;now=time.time() if now is None else now
 if not cfg.get('enabled',True):return {'allowed':True,'state':'open','next_at':None}
 local=datetime.fromtimestamp(now,ZoneInfo(cfg['timezone']));clock=local.strftime('%H:%M')
 if local.weekday() in cfg['weekdays'] and any(w['start']<=clock<w['end'] for w in cfg['windows']):return {'allowed':True,'state':'open','next_at':None}
 starts=[]
 for days in range(8):
  day=local+timedelta(days=days)
  if day.weekday() not in cfg['weekdays']:continue
  for w in cfg['windows']:
   h,m=map(int,w['start'].split(':'));start=day.replace(hour=h,minute=m,second=0,microsecond=0).timestamp()
   if start>now:starts.append(start)
 return {'allowed':False,'state':'outside_window','reason':'当前不在任务执行时段，保留登录资料，不操作网站','next_at':min(starts) if starts else None}


def window_status_for(platform,schedule,now=None,*,trim=True):
 """按平台取执行时段：BOSS 用 BOSS_WINDOW_CEILING，猎聘用 LIEPIN_WINDOW_CEILING（12-01 起与 BOSS 相同）；未登记的平台抛 KeyError。
 trim=False 不带每天的开工、收工偏移（WINDOW_EDGE），日报判断“时段外有没有操作”用。"""
 check={'boss':boss_window_status,'liepin':liepin_window_status}[platform]
 return check(schedule,now) if trim else check(schedule,now,trim=False)


# 12-09 管理员确认（12-08 现场：下午第一次页面操作在 13:30:01，上午 9:30 整启动，每天一样）：执行时段上限的每个时段，每天各取一次——
# 开工晚 3–20 分钟、收工早 0–15 分钟（秒：开工下限、开工上限、收工下限、收工上限）。按“平台 + 日期 + 时段”取稳定随机值，重启不重取；
# 只往里收，不越过上限；两头加起来不超过时段的一半。None 为不偏移。
WINDOW_EDGE=(180,1200,0,900)


def _ceiling_status(cfg,now,key):
 """执行时段上限在此刻的状态，带当天的开工、收工偏移；上限没启用或 WINDOW_EDGE 为 None 时同 window_status。"""
 status=window_status(cfg,now)
 if not WINDOW_EDGE or not cfg.get('enabled',True):return status
 from .pacing import stable_fraction
 zone=ZoneInfo(cfg['timezone'])
 def edges(start,end):
  day=datetime.fromtimestamp(start,zone).strftime('%Y-%m-%d %H:%M')
  lead=WINDOW_EDGE[0]+(WINDOW_EDGE[1]-WINDOW_EDGE[0])*stable_fraction('window_edge',key,day,'lead')
  tail=WINDOW_EDGE[2]+(WINDOW_EDGE[3]-WINDOW_EDGE[2])*stable_fraction('window_edge',key,day,'tail')
  scale=min(1,(end-start)/2/(lead+tail)) if lead+tail>0 else 1
  return start+lead*scale,end-tail*scale
 def span(start):
  local=datetime.fromtimestamp(start,zone);clock=local.strftime('%H:%M')
  w=next(w for w in cfg['windows'] if w['start']==clock)
  h,m=map(int,w['end'].split(':'));return start,local.replace(hour=h,minute=m,second=0,microsecond=0).timestamp()
 def opening(start):return edges(*span(start))[0]
 if not status['allowed']:return status if status['next_at'] is None else {**status,'next_at':opening(status['next_at'])}
 local=datetime.fromtimestamp(now,zone);clock=local.strftime('%H:%M')
 w=next(w for w in cfg['windows'] if w['start']<=clock<w['end'])
 h,m=map(int,w['start'].split(':'));start,end=span(local.replace(hour=h,minute=m,second=0,microsecond=0).timestamp())
 first,last=edges(start,end)
 if first<=now<last:return status
 closed={'allowed':False,'state':'outside_window','reason':'当前不在任务执行时段，保留登录资料，不操作网站'}
 if now<first:return {**closed,'next_at':first}
 later=window_status(cfg,end)['next_at'] if not window_status(cfg,end)['allowed'] else end  # 两个时段首尾相接时下一段就从 end 开始
 return {**closed,'next_at':None if later is None else opening(later)}


# 12-02 18:00 管理员：为让候选人 12 的回复当晚就能接住，猎聘执行时段临时延长到当晚 21:00（上海时间），只这一晚、只猎聘；
# 到点自动失效。不改任务配置里的时段（改了任务修订号会让执行计划失效、回复被挡住）。那次未上线，已于 12-02 23:00 收回；格式 (起, 止) 时间戳。
LIEPIN_TEMP_EXTENSION=None
# 12-03 19:40 管理员：今天两个平台的执行时间都延长到 21:00（上海时间），只今天；到点自动失效。不改任务配置里的时段。追聊另受 9–20 点限制不变。
EXTEND_12_03=(1796292000.0,1796302800.0)  # [2026-12-03 18:00, 21:00)
LIEPIN_TEMP_EXTENSION=None  # 12-03 的临时延长已过期，12-05 去掉
BOSS_TEMP_EXTENSION=None


def liepin_window_status(schedule,now=None,*,trim=True):
 """猎聘账号任务此刻能否操作网站：与 boss_window_status 同一算法，上限换成 LIEPIN_WINDOW_CEILING；LIEPIN_TEMP_EXTENSION 内另外放行。"""
 now=time.time() if now is None else now
 ext=LIEPIN_TEMP_EXTENSION
 if ext and ext[0]<=now<ext[1]:return {'allowed':True,'state':'open','next_at':None}
 status=boss_window_status(schedule,now,ceiling=LIEPIN_WINDOW_CEILING,ceiling_reason=LIEPIN_WINDOW_REASON,trim=trim)
 if ext and not status['allowed'] and now<ext[0] and (status['next_at'] is None or ext[0]<status['next_at']):status={**status,'next_at':ext[0]}
 return status


def boss_window_status(schedule,now=None,*,ceiling=None,ceiling_reason=None,trim=True):
 """BOSS 账号任务此刻能否操作网站：任务自己的时段（schedule，None 按默认时段）与 BOSS_WINDOW_CEILING 都放行才放行；
 不放行时 next_at 为两者同时放行的最早时刻（永远不相交时为 None）。"""
 now=time.time() if now is None else now;at=now;reason=None
 ext=BOSS_TEMP_EXTENSION if ceiling is None else None   # 只给 BOSS 自己用；猎聘走 liepin_window_status 的 LIEPIN_TEMP_EXTENSION
 if ext and ext[0]<=now<ext[1]:return {'allowed':True,'state':'open','next_at':None}
 for _ in range(64):
  limit=BOSS_WINDOW_CEILING if ceiling is None else ceiling
  own=window_status(schedule,at);cap=_ceiling_status(limit,at,'boss' if ceiling is None else 'liepin') if trim else window_status(limit,at)
  if own['allowed'] and cap['allowed']:break
  reason=reason or (own['reason'] if not own['allowed'] else ceiling_reason or BOSS_WINDOW_REASON)
  waits=[s['next_at'] for s in (own,cap) if not s['allowed']]
  if None in waits:at=None;break
  at=max(waits)
 else:at=None
 if at==now:return {'allowed':True,'state':'open','next_at':None}
 return {'allowed':False,'state':'outside_window','reason':reason,'next_at':at}
