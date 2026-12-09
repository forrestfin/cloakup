from datetime import datetime
from zoneinfo import ZoneInfo
import copy
import pytest
from cloakup.task_policy import DEFAULT_SCHEDULE,checked_schedule,window_status
from cloakup.storage import Database
from cloakup.sourcing import CaseStore
from cloakup.platform import TaskStore
from cloakup.account_execution import AccountExecution


def timestamp(text):return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()


def test_work_window_lunch_weekend_and_end_boundary():
 cfg=checked_schedule({})
 assert window_status(cfg,timestamp('2026-11-16T09:00:00'))['allowed']
 assert not window_status(cfg,timestamp('2026-11-16T12:00:00'))['allowed']
 assert window_status(cfg,timestamp('2026-11-16T12:00:00'))['next_at']==timestamp('2026-11-16T13:30:00')
 assert not window_status(cfg,timestamp('2026-11-16T18:00:00'))['allowed']
 assert window_status(cfg,timestamp('2026-11-21T10:00:00'))['next_at']==timestamp('2026-11-23T09:00:00')
 with pytest.raises(ValueError):checked_schedule({'windows':[{'start':'09:00','end':'12:00'},{'start':'11:00','end':'13:00'}]})
 with pytest.raises(ValueError):checked_schedule({'weekdays':[True]})


def setup(tmp_path):
 db=Database(tmp_path);cases=CaseStore(tmp_path,db);store=TaskStore(db);ids=[]
 for label in ['甲岗位','乙岗位','丙岗位']:
  c=cases.create('https://www.zhipin.com/web/chat/job-list');cases.bind_job(c,{'title':label,'requirements':label+'事实'});cases.set_autonomy(c,True,source='test');ids.append(c['id'])
 def task(case_ids,**extra):return store.save({'config':{'name':'多岗位寻访','scenario':'寻访','website':'https://www.zhipin.com/','goal':'收取简历','engine':'boss_sourcing','case_ids':case_ids,**extra}})
 return db,cases,store,ids,task


def test_task_policy_isolated_ordered_and_case_facts_retained(tmp_path):
 db,cases,store,ids,task=setup(tmp_path)
 first=task(ids[:2],execution={'nudge_unread_hours':72,'daily_new_limit':4},greeting='您好，方便交流吗？')
 # 不同场景才是另一个任务；同一网站与场景只能有一个任务。
 second=task(ids[2:],scenario='另一场景',execution={'nudge_unread_hours':12})
 assert first['config']['case_ids']==ids[:2]
 for i,cid in enumerate(ids[:2]):
  c=cases.load(cid);assert c['execution']['nudge_unread_hours']==72 and c['autonomy']['daily_new_limit']==4
  assert c['job']['snapshot']['requirements']==['甲岗位事实','乙岗位事实'][i]
  assert c['desired_greeting']=='您好，方便交流吗？'
 assert cases.load(ids[2])['execution']['nudge_unread_hours']==12
 first['config']['execution']['nudge_unread_hours']=48
 store.save({'expected_revision':first['revision'],'config':first['config']},first['id'])
 assert cases.load(ids[1])['execution']['nudge_unread_hours']==48
 assert cases.load(ids[2])['execution']['nudge_unread_hours']==12


def test_same_website_and_scenario_allows_only_one_task(tmp_path):
 # 一个网站 + 一个场景只对应一个任务；新岗位并入该任务，不另建。
 db,cases,store,ids,task=setup(tmp_path)
 first=task(ids[:1])
 with pytest.raises(ValueError,match='不另建任务'):task(ids[1:2])
 # 同一任务自己保存（新增岗位）不受影响。
 cfg=copy.deepcopy(first['config']);cfg['case_ids']=ids[:2]
 assert store.save({'expected_revision':first['revision'],'config':cfg},first['id'])['config']['case_ids']==ids[:2]


def test_imported_jobs_join_the_scope_task_and_published_task_reports_them(tmp_path):
 db,cases,store,ids,task=setup(tmp_path)
 scope_task=task(ids[:1],scenario='候选人寻访与跟进')
 # 未发布的任务：新岗位直接并入，不新建任务。
 assert store.import_cases([cases.load(ids[1])])==[]
 assert store.get(scope_task['id'])['config']['case_ids']==ids[:2] and len(store.list())==1
 # 已启用验证后发布的任务不能直接修改：新岗位返回为未并入，交由草案发布流程处理。
 db.put('agent_release',scope_task['id'],{'id':scope_task['id'],'revision':1,'version_id':'v1','validation':'passed'})
 assert store.import_cases([cases.load(ids[2])])==[ids[2]]
 assert ids[2] not in store.get(scope_task['id'])['config']['case_ids'] and len(store.list())==1


def test_liepin_sourcing_is_its_own_task_and_keeps_boss_jobs_apart(tmp_path):
 db,cases,store,ids,task=setup(tmp_path)
 boss=task(ids[:1],scenario='候选人寻访与跟进')
 liepin=cases.create('https://www.liepin.com/job/example')
 cases.bind_job(liepin,{'title':'猎聘岗位','requirements':'猎聘岗位事实'})
 assert liepin['platform']=='liepin'
 assert store.import_cases([cases.load(liepin['id'])])==[]
 tasks=store.list()
 assert len(tasks)==2
 copied=next(t for t in tasks if t['id']!=boss['id'])
 assert copied['config']['engine']=='liepin_sourcing' and copied['config']['case_ids']==[liepin['id']]
 assert liepin['id'] not in store.get(boss['id'])['config']['case_ids']
 mixed=copy.deepcopy(store.get(boss['id'])['config']);mixed['case_ids']=[*mixed['case_ids'],liepin['id']]
 with pytest.raises(ValueError,match='另一个寻访场景'):
  store.save({'expected_revision':boss['revision'],'config':mixed},boss['id'])
 with pytest.raises(ValueError,match='寻访适配器'):
  store.save({'config':{'name':'网页','scenario':'采集','website':'https://www.zhipin.com/','goal':'采集公开文字','engine':'web'}})


def test_global_legacy_record_does_not_infect_new_case(tmp_path):
 db=Database(tmp_path);db.put('followup_policy','default',{'policy':{'nudge_unread_hours':99}})
 c=CaseStore(tmp_path,db).create('https://www.zhipin.com/web/chat/job-list')
 assert c['execution']['nudge_unread_hours']!=99


def test_break_at_cycle_boundary_and_schedule_gate(tmp_path):
 db,cases,store,ids,task=setup(tmp_path);t=task(ids[:2]);a=AccountExecution(db);a.set_task(t['id'],ids[:2],'running')
 start=timestamp('2026-11-16T09:00:00');assert a.availability(ids[0],start)['allowed']
 # 11-28 警告后降强度 Fix round 1：按任务的休息计时已去掉，只剩账号级的定时休息（test_account_execution 里另有用例）；这里只看时段闸。
 assert not a.availability(ids[0],timestamp('2026-11-16T20:00:00'))['allowed']


async def test_offhours_account_executor_keeps_session_without_page_work(tmp_path,monkeypatch):
 from types import SimpleNamespace as NS
 from cloakup import autopilot as ap
 db,cases,store,ids,task=setup(tmp_path);t=task(ids[:2]);a=AccountExecution(db);a.set_task(t['id'],ids[:2],'running')
 monkeypatch.setattr('cloakup.account_execution.time.time',lambda:timestamp('2026-11-16T22:00:00'))
 class EndIdle(Exception):pass
 async def sleep(n):raise EndIdle
 async def checkpoint(job):pass
 async def sync(*args):raise AssertionError('offhours must not operate browser')
 monkeypatch.setattr(ap.asyncio,'sleep',sleep);monkeypatch.setattr(ap,'sync_and_follow',sync)
 m=NS(account_execution=a,cases=cases,definitions=store,checkpoint=checkpoint,persist=lambda j:None,event=lambda *a:None)
 job={'params':{}}
 with pytest.raises(EndIdle):await ap.run_account_executor(m,job,object())
 assert job['active_case_id'] is None and job['autopilot_stage']=='outside_window'
 assert a.members()[0]['status']=='running'


async def test_multiple_jobs_traversed_in_configured_order(tmp_path,monkeypatch):
 from types import SimpleNamespace as NS
 from cloakup import autopilot as ap
 db,cases,store,ids,task=setup(tmp_path);ordered=[ids[1],ids[0]];t=task(ordered,schedule={'enabled':False});a=AccountExecution(db);a.set_task(t['id'],ordered,'running');seen=[]
 class EndCycle(Exception):pass
 async def sleep(n):raise EndCycle
 async def checkpoint(job):pass
 async def sync(m,j,s,c):seen.append(c['id']);return 1
 monkeypatch.setattr(ap.asyncio,'sleep',sleep);monkeypatch.setattr(ap,'sync_and_follow',sync)
 m=NS(account_execution=a,cases=cases,definitions=store,checkpoint=checkpoint,persist=lambda j:None,event=lambda *a:None)
 with pytest.raises(EndCycle):await ap.run_account_executor(m,{'params':{'new_contacts':False}},object())
 assert seen==ordered


@pytest.mark.real_limits
def test_boss_window_ceiling_limits_every_task_to_weekday_office_hours(tmp_path):
 # 11-28 警告后降强度：BOSS 账号任务的执行时段上限为工作日 9:30–12:00、13:30–18:00（11-30 管理员把下午起点从 14:00 提前到 13:30）（上海时间），周末不运行。实际时段 = 任务自己的时段 ∩ 上限，
 # 任务配置（现为 9:00–12:00、13:30–23:30、每天）不用改；时段外不操作网站，下一段开始时间按交集算。
 from cloakup import task_policy as tp
 # 12-05 管理员：上限改为一周 7 天，9:30–12:00、13:30–20:00。
 assert tp.BOSS_WINDOW_CEILING['weekdays']==[0,1,2,3,4,5,6] and tp.BOSS_WINDOW_CEILING['windows']==[{'start':'09:30','end':'12:00'},{'start':'13:30','end':'20:00'}]
 wide={'enabled':True,'timezone':'Asia/Shanghai','weekdays':[0,1,2,3,4,5,6],'windows':[{'start':'09:00','end':'12:00'},{'start':'13:30','end':'23:30'}],'work_minutes':50,'rest_min_minutes':5,'rest_max_minutes':10}
 status=lambda text,schedule=wide:tp.boss_window_status(schedule,timestamp(text))
 # 2026-11-30 周一
 assert status('2026-11-30T09:10:00')=={'allowed':False,'state':'outside_window','reason':tp.BOSS_WINDOW_REASON,'next_at':timestamp('2026-11-30T09:30:00')}
 assert status('2026-11-30T09:30:00')=={'allowed':True,'state':'open','next_at':None} and status('2026-11-30T11:59:00')['allowed']
 assert status('2026-11-30T12:00:00')['next_at']==timestamp('2026-11-30T13:30:00') and status('2026-11-30T13:20:00')['next_at']==timestamp('2026-11-30T13:30:00') and status('2026-11-30T13:30:00')['allowed']  # 11-30 管理员：下午 13:30 起
 assert status('2026-11-30T18:00:00')['allowed'] and status('2026-11-30T19:59:00')['allowed'] and status('2026-11-30T20:00:00')['next_at']==timestamp('2026-12-01T09:30:00') and not status('2026-11-30T21:00:00')['allowed']
 # 12-05 起周末照常：周五 20 点后等到周六 9:30。
 assert status('2026-11-27T20:00:00')['next_at']==timestamp('2026-11-28T09:30:00') and status('2026-11-28T10:00:00')['allowed'] and status('2026-11-29T15:00:00')['allowed']
 # 任务自己更严的时段照旧生效（交集）：只在下午 15–17 点的任务；自己的时段外沿用原来的说明。
 narrow={**wide,'windows':[{'start':'15:00','end':'17:00'}]}
 assert not status('2026-11-30T10:00:00',narrow)['allowed'] and status('2026-11-30T10:00:00',narrow)['next_at']==timestamp('2026-11-30T15:00:00') and status('2026-11-30T15:30:00',narrow)['allowed']
 assert '任务执行时段' in status('2026-11-30T10:00:00',narrow)['reason'] and '9:30' in tp.BOSS_WINDOW_REASON and '每天' in tp.BOSS_WINDOW_REASON
 # 没启用时段的任务也受上限约束；不相交的时段永远不放行。
 assert not status('2026-11-30T20:00:00',{**wide,'enabled':False})['allowed'] and status('2026-11-30T10:00:00',{**wide,'enabled':False})['allowed']
 assert status('2026-11-30T10:00:00',{**wide,'windows':[{'start':'20:30','end':'23:00'}]})=={'allowed':False,'state':'outside_window','reason':'当前不在任务执行时段，保留登录资料，不操作网站','next_at':None}
 # 账号执行入口：配置时段内、上限外不放行；没有时段设置的旧任务同样受上限约束。
 db=Database(tmp_path);a=AccountExecution(db)
 db.put('task','t',{'id':'t','config':{'schedule':wide}});db.put('task','legacy',{'id':'legacy','config':{}})
 a.set_task('t',['c1'],'running');a.set_task('legacy',['c2'],'running')
 for cid in ('c1','c2'):
  assert a.availability(cid,timestamp('2026-11-30T10:00:00'))['allowed']
  late=a.availability(cid,timestamp('2026-11-30T20:00:00'))
  assert (late['allowed'],late['state'],late['next_at'])==(False,'outside_window',timestamp('2026-12-01T09:30:00'))
  assert a.availability(cid,timestamp('2026-11-28T10:00:00'))['allowed'] and not a.availability(cid,timestamp('2026-11-28T12:30:00'))['allowed']  # 12-05 起周六照常


def test_schedule_drops_the_dead_work_rest_minutes():
 # 11-29 管理员决定去掉任务设置里的“连续工作／休息分钟”：休息由系统统一安排（account_execution.duty_tick），这三项早已不起作用。
 # 旧配置和旧页面带着它们提交时照常通过，只是不再保存；乱填也不报错。
 assert not {'work_minutes','rest_min_minutes','rest_max_minutes'}&set(DEFAULT_SCHEDULE)
 cfg=checked_schedule({'weekdays':[0,1],'work_minutes':50,'rest_min_minutes':5,'rest_max_minutes':10})
 assert set(cfg)=={'enabled','timezone','weekdays','windows'} and cfg['weekdays']==[0,1]
 assert set(checked_schedule({'work_minutes':'x','rest_min_minutes':99,'rest_max_minutes':None}))=={'enabled','timezone','weekdays','windows'}
 with pytest.raises(ValueError):checked_schedule({'unknown':1})


def test_task_form_no_longer_offers_work_rest_minutes():
 # 11-29：界面不再显示这三个输入框，改为一句说明休息由系统安排。
 from pathlib import Path
 js=(Path(__file__).parents[1]/'cloakup/web/platform.js').read_text()
 assert 'schedule_work_minutes' not in js and 'rest_min_minutes' not in js and '连续工作（分钟）' not in js
 assert '休息由系统统一安排' in js


@pytest.mark.real_limits
def test_window_status_for_liepin_uses_its_own_ceiling():
 # 第 2 批 Task 1：猎聘周末任何时刻都不操作；未知平台直接报错。
 # 11-30 18:22 管理员为验证猎聘全流程临时放宽到 23:30；12-01 验证结束改回与 BOSS 相同（工作日 9:30–12:00、13:30–18:00），仍按平台各自取上限。
 from cloakup import task_policy as tp
 for hour in range(24):
  for minute in (0,30):
   clock=f'{hour:02d}:{minute:02d}'  # 12-05 起周末同工作日：9:30–12:00、13:30–20:00
   assert tp.window_status_for('liepin',{'enabled':False},timestamp(f'2026-11-28T{clock}:00'))['allowed']==('09:30'<=clock<'12:00' or '13:30'<=clock<'20:00')
 at=timestamp('2026-11-30T10:00:00')
 assert tp.window_status_for('liepin',None,at)==tp.boss_window_status(None,at)==tp.window_status_for('boss',None,at)
 evening=timestamp('2026-11-30T20:00:00')
 assert not tp.window_status_for('liepin',{'enabled':False},evening)['allowed'] and not tp.window_status_for('boss',{'enabled':False},evening)['allowed']
 assert tp.window_status_for('liepin',{'enabled':False},timestamp('2026-11-30T17:30:00'))['allowed']
 assert not tp.window_status_for('liepin',{'enabled':False},timestamp('2026-11-30T12:30:00'))['allowed']
 assert tp.LIEPIN_WINDOW_CEILING_DEFAULT['windows']==tp.BOSS_WINDOW_CEILING_DEFAULT['windows']
 assert '20:00' in tp.window_status_for('liepin',{'enabled':False},evening)['reason']
 with pytest.raises(KeyError):tp.window_status_for('nowhere',None,at)


def test_liepin_task_daily_limit_ceiling_is_the_top_level_and_boss_keeps_its_own(tmp_path):
 # 12-02 猎聘第 3b 批 Task 8（管理员 12-02 决定：猎聘每天最多 50）：任务配置里的每日首聊上限按任务所在平台校验——猎聘到级别表最高一级，
 # 超过时用中文写明最大值；BOSS 的范围（0–20）和报错与之前一字不差。任务上限随岗位下发，岗位自己的配置校验同样按岗位平台。
 from cloakup import outreach_level
 from cloakup.job_config import EXECUTION_SCHEMA,execution_schema,save_config,view_config
 from cloakup.sourcing import SourcingError
 db,cases,store,ids,task=setup(tmp_path);top=outreach_level.LEVELS['liepin'][-1].daily
 assert top==50 and execution_schema('boss') is EXECUTION_SCHEMA and execution_schema() is EXECUTION_SCHEMA and EXECUTION_SCHEMA['properties']['daily_new_limit']=={'type':'integer','minimum':0,'maximum':20}
 assert execution_schema('liepin')['properties']['daily_new_limit']=={'type':'integer','minimum':0,'maximum':top}
 assert {k:v for k,v in execution_schema('liepin')['properties'].items() if k!='daily_new_limit'}=={k:v for k,v in EXECUTION_SCHEMA['properties'].items() if k!='daily_new_limit'}
 boss=task(ids[:1],execution={'daily_new_limit':20});assert store.get(boss['id'])['config']['execution']['daily_new_limit']==20
 over=copy.deepcopy(store.get(boss['id'])['config']);over['execution']['daily_new_limit']=21
 with pytest.raises(ValueError,match='^任务执行策略格式不合法：21 is greater than the maximum of 20$'):store.save({'expected_revision':boss['revision'],'config':over},boss['id'])
 lp=cases.create('https://www.liepin.com/job/example');cases.bind_job(lp,{'title':'猎聘岗位','requirements':'猎聘岗位事实'});cases.set_autonomy(lp,True,source='test')
 config={'name':'猎聘寻访','scenario':'寻访','website':'https://h.liepin.com/','goal':'收取简历','engine':'liepin_sourcing','case_ids':[lp['id']]}
 with pytest.raises(ValueError,match='^每日首聊上限须为0至50的整数$'):store.save({'config':{**config,'execution':{'daily_new_limit':top+1}}})
 with pytest.raises(ValueError,match='任务执行策略格式不合法'):store.save({'config':{**config,'execution':{'daily_new_limit':top,'poll_seconds':5}}})
 saved=store.save({'config':{**config,'execution':{'daily_new_limit':top}}})
 assert saved['config']['execution']['daily_new_limit']==top
 from cloakup.task_policy import overlay
 case=overlay(cases.load(lp['id']),saved);assert case['autonomy']['daily_new_limit']==top
 # 岗位自己的配置保存（未纳入发布的岗位）：猎聘岗位 50 合法、51 用中文拒绝；BOSS 岗位 21 照旧拒绝。
 free=CaseStore(tmp_path/'free')
 def job(url):
  c=free.create(url);free.bind_job(c,{'title':'岗位','requirements':'岗位事实'});c['anonymous_job']={'role':'岗位','requirements':['岗位事实']};c['greeting_draft']='您好，方便聊一下吗？';free.save(c);return c
 def body(c,limit):
  cfg=view_config(c);rev=cfg.pop('revision');cfg['execution']['daily_new_limit']=limit;return {'expected_revision':rev,'config':cfg}
 lj,bj=job('https://www.liepin.com/job/example'),job('https://www.zhipin.com/web/chat/job-list')
 assert lj['platform']=='liepin' and (bj.get('platform') or 'boss')=='boss'
 with pytest.raises(SourcingError,match='^每日首聊上限须为0至50的整数$'):save_config(free,lj,body(lj,top+1))
 save_config(free,lj,body(lj,top));assert lj['autonomy']['daily_new_limit']==top
 with pytest.raises(SourcingError,match='^配置格式不合法：21 is greater than the maximum of 20$'):save_config(free,bj,body(bj,21))
 save_config(free,bj,body(bj,20));assert bj['autonomy']['daily_new_limit']==20


def test_window_ceiling_is_every_day_until_eight_pm_12_05():
    # 12-05 管理员：执行时段上限统一调整为一周 7 天，9:30–12:00、13:30–20:00（BOSS、猎聘相同）；12-03 的临时延长已过期，一并去掉。
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import cloakup.task_policy as tp
    for ceiling in (tp.BOSS_WINDOW_CEILING_DEFAULT, tp.LIEPIN_WINDOW_CEILING_DEFAULT):
        assert ceiling['weekdays'] == [0, 1, 2, 3, 4, 5, 6] and ceiling['windows'] == [{'start': '09:30', 'end': '12:00'}, {'start': '13:30', 'end': '20:00'}]
    at = lambda s: datetime.fromisoformat(s).replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
    assert tp.window_status(tp.BOSS_WINDOW_CEILING_DEFAULT, at('2026-12-05 16:20'))['allowed']   # 周六下午
    assert tp.window_status(tp.BOSS_WINDOW_CEILING_DEFAULT, at('2026-12-06 19:59'))['allowed']
    assert not tp.window_status(tp.BOSS_WINDOW_CEILING_DEFAULT, at('2026-12-06 20:00'))['allowed']
    assert not tp.window_status(tp.BOSS_WINDOW_CEILING_DEFAULT, at('2026-12-07 12:30'))['allowed']
    assert '每天 9:30–12:00、13:30–20:00' in tp.BOSS_WINDOW_REASON and '周末' not in tp.BOSS_WINDOW_REASON and tp.LIEPIN_WINDOW_REASON == tp.BOSS_WINDOW_REASON
    assert tp.LIEPIN_TEMP_EXTENSION is None and tp.BOSS_TEMP_EXTENSION is None


def _ts(text):return datetime.strptime(text,'%Y-%m-%d %H:%M:%S').replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()


@pytest.mark.real_limits
def test_window_edges_shift_every_day_and_only_inward_12_09(monkeypatch):
    # 12-08 现场：下午第一次页面操作在 13:30:01，上午 9:30 整启动，每天一样。每天、每个时段各取一次：开工晚 3–20 分钟、收工早 0–15 分钟；只往里收，不越过上限。
    from cloakup import task_policy as tp
    monkeypatch.setattr(tp,'WINDOW_EDGE',(180,1200,0,900))
    open_=lambda text,platform='boss',**kw:tp.window_status_for(platform,{'enabled':False},_ts(text),**kw)
    leads=set();tails=set()
    for day in range(1,15):
        d=f'2026-12-{day:02d}'
        assert not open_(d+' 09:29:59')['allowed'] and not open_(d+' 09:32:59')['allowed'] and open_(d+' 09:50:00')['allowed']
        assert open_(d+' 19:44:59')['allowed'] and not open_(d+' 20:00:00')['allowed'] and open_(d+' 11:44:59')['allowed'] and not open_(d+' 12:00:00')['allowed']
        closed=open_(d+' 08:00:00');start=closed['next_at']
        assert _ts(d+' 09:33:00')<=start<=_ts(d+' 09:50:00') and open_(d+' 09:50:00')['allowed']
        assert not tp.window_status_for('boss',{'enabled':False},start-1)['allowed'] and tp.window_status_for('boss',{'enabled':False},start)['allowed']
        leads.add(round(start-_ts(d+' 09:30:00')))
        lo,hi=_ts(d+' 19:45:00'),_ts(d+' 20:00:00')
        while hi-lo>1:
            mid=(lo+hi)/2
            if tp.window_status_for('boss',{'enabled':False},mid)['allowed']:lo=mid
            else:hi=mid
        tails.add(round(_ts(d+' 20:00:00')-hi))
        # 同一天重算不变（重启不重取）；午休前收工后，下一次开门是下午时段开始再加当天的偏移。
        assert open_(d+' 08:00:00')['next_at']==start
        noon=open_(d+' 12:10:00');assert not noon['allowed'] and _ts(d+' 13:33:00')<=noon['next_at']<=_ts(d+' 13:50:00')
    assert len(leads)>=10 and len(tails)>=10 and all(0<=t<=900 for t in tails)
    # 两个平台各取各的；日报按原上限判断“时段外”，不带偏移。
    assert open_('2026-12-08 08:00:00')['next_at']!=open_('2026-12-08 08:00:00','liepin')['next_at']
    assert open_('2026-12-08 09:30:30',trim=False)['allowed'] and open_('2026-12-08 19:59:30','liepin',trim=False)['allowed']
    # 任务自己的时段更窄时照常取交集。
    own={'enabled':True,'timezone':'Asia/Shanghai','weekdays':[0,1,2,3,4,5,6],'windows':[{'start':'10:30','end':'11:00'}]}
    assert tp.boss_window_status(own,_ts('2026-12-08 10:29:00'))['next_at']==_ts('2026-12-08 10:30:00') and tp.boss_window_status(own,_ts('2026-12-08 10:40:00'))['allowed']
