"""One authenticated BOSS account owns one serialized browser executor.

Membership is durable; process/run ownership is live and never inferred from a
saved 'running' flag. Other sites keep their existing isolated task profiles.
"""
import time

from .sourcing import SourcingError

BOSS_ENV = 'boss:default'
# 11-28 第二批 D：账号页面操作预算的计数文档（每小时、每天，上海时间），存库里，重启不清零。
ACTION_BUDGET = 'action_budget'
# 11-28 二批终审：开始一批首聊、一次页面自愈或一条浏览器代办前，本小时和今天都至少还剩这么多次页面操作，免得做到一半被预算拦下。
ACTION_HEADROOM = 10
# 11-28 警告后降强度：开始一批首聊、一次页面自愈或一条浏览器代办前，本小时至少还剩这么多次整页跳转（去、回各一次再留一次）。
NAVIGATE_HEADROOM = 3
# 11-28 警告后降强度：整页跳转（打开网址、刷新、后退，kind=navigate）是最重的页面请求，在页面操作预算里另设每小时子预算（scope='navigate'）。
# 用完后本小时不再整页跳转（手头这一页上已经开始的操作照常做完），执行器下一轮起只等下一个整点、不碰页面；收尾和停止类处理（exempt）照常计数、不拦。
NAVIGATE_KIND = 'navigate'
# 11-28 警告后降强度：收件轮询下限。岗位／任务配置的 poll_seconds 低于它按它算：沟通列表约每 20 分钟读一次（原约 2 分钟），仍经 pacing.jitter；只能调大（更严）。
POLL_FLOOR_SECONDS = 1200
# 11-28 警告后降强度：执行器连续运行约 50 分钟后休息 jitter(900)（限制在 10–20 分钟内），休息期间不读页面、不点击、不跳转。
# 计时文档按账号存库，重启、换运行记录不清零：到点的休息不会被跳过；两轮之间已经停了至少 10 分钟（时段外、预算等待、暂停）算歇过，重新计时。
# 数值只能更严（连续运行更短、休息更长）。
DUTY = 'executor_duty'
DUTY_WORK_SECONDS = 3000
DUTY_REST_SECONDS = 900
DUTY_REST_BOUNDS = (600, 1200)
BUDGET_TEXT = {'hour':'本小时页面操作已达上限，等到下一个整点','day':'今天的页面操作已达上限，下一个执行时段开始后自动继续','navigate':'本小时整页跳转已达上限，等到下一个整点',
    'burst':'BOSS 低速期内最近 10 分钟的页面操作已较多，等一会儿再继续','scroll':'BOSS 低速期内本小时往下滚动沟通列表已达上限，等到下一个整点'}


class ActionBudgetExhausted(SourcingError):
    """页面操作预算已用完：本次页面操作没有执行。scope 为 hour 或 day，next_at 为预算恢复时刻。"""
    # Fix round 1：有明确类型（单条级），不走关键词兜底：预算拒绝不是页面出了问题，也不是哪条会话坏了。
    error_level='item';error_code='action_budget'
    def __init__(self,scope,next_at,need=None):
        # need：开始多步页面操作前余量不够（还没到上限）时，说清是“剩下的不够”而不是“已达上限”。
        text=BUDGET_TEXT[scope] if need is None or scope=='navigate' else ('本小时' if scope=='hour' else '今天')+f'剩下的页面操作不够这次连续操作（需要 {need} 次）'
        super().__init__(text+'；未执行页面操作');self.scope,self.next_at=scope,next_at


class ScrollLimited(ActionBudgetExhausted):
    """12-24 issue #86：BOSS 低速期内本小时往下滚动列表的次数已用完；只是这次滚不到，不是会话找不到。"""
    def __init__(self,next_at):super().__init__('scroll',next_at)


# 往下滚动列表一段的操作类型；滚回顶部仍记 'scroll'，不占低速期的滚动次数。
SCROLL_KIND = 'scroll_down'

# 12-09 管理员确认（12-08 现场：收件间隔天天落在同一档）：收件基准每个平台每天取一次，在原基准的 1–1.5 倍之间（约 20–30 分钟），再照常经 pacing.jitter；只会更慢。None 为不变。
POLL_DAY_SPREAD = (1.0, 1.5)
# 12-09：连续运行时长每段取一次，在 DUTY_WORK_SECONDS 的 0.8–1 倍之间（约 40–50 分钟）；只会更短。None 为固定取 DUTY_WORK_SECONDS。
DUTY_WORK_SPREAD = (0.8, 1.0)


def poll_seconds(case,now=None):
    """该岗位收件轮询间隔的基准秒数：配置值不低于 POLL_FLOOR_SECONDS（配置缺失或不合法按下限），再乘当天的系数（POLL_DAY_SPREAD）。"""
    value=(case.get('autonomy') or {}).get('poll_seconds')
    base=max(POLL_FLOOR_SECONDS,value) if isinstance(value,(int,float)) and not isinstance(value,bool) else POLL_FLOOR_SECONDS
    if not POLL_DAY_SPREAD:return base
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from .pacing import stable_fraction
    day=datetime.fromtimestamp(time.time() if now is None else now,ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d')
    return base*(POLL_DAY_SPREAD[0]+(POLL_DAY_SPREAD[1]-POLL_DAY_SPREAD[0])*stable_fraction('poll_day',case.get('platform') or 'boss',day))


# 12-02 18:00 管理员：猎聘每小时页面操作临时提到 100（整页跳转 15、每天 600 同比例），到 2026-12-02 21:00（上海时间）自动失效，
# 与 task_policy.LIEPIN_TEMP_EXTENSION 同一晚；只猎聘。那次未上线，已于 12-02 23:00 收回；格式 {'until','actions_hour','actions_day','navigations_hour'}。
LIEPIN_TEMP_LIMITS=None
# 12-03 15:05 管理员：BOSS 今天页面操作已用 305/350，还有 21 位来信没回（下午多次上线重启，每次重启后的只读核对轮次耗掉不少）。
# 只今天、只 BOSS：每天上限 350 → 500，每小时仍按级别（60）；到 2026-12-04 00:00（上海时间）自动失效。收回时设为 None。
# 20:05 管理员：再加 150（500 → 650），仍只到今天 24 点。
BOSS_TEMP_LIMITS={'until':1796313600.0,'actions_day':650}


def _level_limit(env,db,field,configured,ceiling):
    """有级别表的平台（猎聘）且给了 db：取当前级别的值；配置显式调得比内置值（第 1 级）低时取配置。其余情况照配置。"""
    if db is None:return configured
    from .outreach_level import limits
    platform=str(env).split(':',1)[0];level=limits(db,platform)
    if level is None or configured<ceiling:return configured
    temp={'liepin':LIEPIN_TEMP_LIMITS,'boss':BOSS_TEMP_LIMITS}.get(platform)
    if temp and time.time()<temp['until'] and field in temp:return max(getattr(level,field),temp[field])
    return getattr(level,field)


def _low_speed(env,db,now=None):
    """BOSS 账号异常还没结束或在恢复后的低速期内（account_incident，12-24 issue #86）。"""
    if env!=BOSS_ENV or db is None:return False
    from .account_incident import limited
    return limited(db,now)


def action_limits(env=BOSS_ENV,*,db=None,now=None):
    """(每小时, 每天) 页面操作上限，取自配置（只能调低）。12-02 第 3b 批：猎聘按首聊级别（outreach_level，设计 6.2），BOSS 不变。"""
    from .config import ACTION_BUDGET_CEILING,PacingConfig
    cfg=PacingConfig()
    hour,day=_level_limit(env,db,'actions_hour',cfg.max_actions_per_hour,ACTION_BUDGET_CEILING['hour']),_level_limit(env,db,'actions_day',cfg.max_actions_per_day,ACTION_BUDGET_CEILING['day'])
    if not _low_speed(env,db,now):return hour,day
    from .account_incident import LOW_ACTIONS_DAY,LOW_ACTIONS_HOUR
    return min(hour,LOW_ACTIONS_HOUR),min(day,LOW_ACTIONS_DAY)  # 低速期：与级别、配置、临时放宽取最小值


def navigation_limit(env=BOSS_ENV,*,db=None,now=None):
    """每小时整页跳转上限，取自配置（只能调低）。12-02 第 3b 批：猎聘按首聊级别，BOSS 不变。"""
    from .config import ACTION_BUDGET_CEILING,PacingConfig
    limit=_level_limit(env,db,'navigations_hour',PacingConfig().max_navigations_per_hour,ACTION_BUDGET_CEILING['navigate_hour'])
    if not _low_speed(env,db,now):return limit
    from .account_incident import LOW_NAVIGATIONS_HOUR
    return min(limit,LOW_NAVIGATIONS_HOUR)


def _budget_clock(now):
    """now 所在的本地日、小时键，以及下一个整点、下一个零点（上海时间，与 autonomy.day_key 一致）。"""
    from datetime import datetime,timedelta
    from zoneinfo import ZoneInfo
    local=datetime.fromtimestamp(now,ZoneInfo('Asia/Shanghai'));hour=local.replace(minute=0,second=0,microsecond=0)
    return local.strftime('%Y-%m-%d'),hour.strftime('%Y-%m-%d %H'),hour.timestamp()+3600,(hour.replace(hour=0)+timedelta(days=1)).timestamp()

def _env_kw(env):
    """BOSS 环境不显式传 env：沿用改造前的调用形状，测试替身（lambda now=None 等）照常可用。"""
    return {} if env==BOSS_ENV else {'env':env}

def case_env_kw(case):
    """12-01 3a 设计 5.2：按岗位所属平台的执行环境核对（没有 platform 的旧岗位按 BOSS；BOSS 不传环境，调用形状不变）。"""
    from .sourcing_platform import adapter_for
    return _env_kw(adapter_for((case or {}).get('platform') or 'boss').environment_id)


class AccountExecution:
    def __init__(self,db):self.db=db
    def members(self,env=None):
        """env 为 None 返回全部成员；否则只返回该平台环境的成员（改造前没有 environment_id 的记录按 BOSS 算）。"""
        items=self.db.list('account_task')
        return items if env is None else [m for m in items if m.get('environment_id',BOSS_ENV)==env]
    def set_task(self,task_id,case_ids,status,*,actor='system',reason=None,env=None):
        """actor：admin（工作台操作）或 system（执行器自己）；reason 写进状态历史，日报和日志据此说明暂停原因。
        env：平台环境；不传时沿用已有记录的环境，新记录按 BOSS。"""
        if status not in ('running','paused','stopped','completed'):raise ValueError('任务状态不合法')
        prior=next((m for m in self.members() if m['id']==task_id),{})
        item={**prior,'id':task_id,'environment_id':env or prior.get('environment_id') or BOSS_ENV,'case_ids':list(case_ids),'status':status,'updated_at':time.time()}
        if status=='running':
            from .agent_workspace import task_release_exempt
            # 11-29 猎聘第 2 批 Task 9 修正轮 1（R1）：只读接入平台的任务不绑定发布版本（不按发布版本或岗位验收停岗位）。
            if task_release_exempt(self.db,task_id):item.pop('release_id',None)
            else:
                try:item['release_id']=self.db.get('agent_release',task_id)['version_id']
                except FileNotFoundError:pass
        item['history']=[*prior.get('history',[]),{'at':time.time(),'status':status,'actor':actor,'reason':reason}]
        self.db.put('account_task',task_id,item)
        from .logbook import log
        log('state',type='task_status',task_id=task_id,case_ids=list(case_ids),before=prior.get('status'),after=status,
            actor=actor,reason=reason,release_id=item.get('release_id'))
        return item
    def case_ids(self,env=None):
        """运行中成员的岗位；env 为 None 返回全部环境（与改造前一致），否则只看该平台环境的成员。"""
        return list(dict.fromkeys(cid for m in self.members(env) if m['status']=='running' for cid in m['case_ids']))
    def availability(self,cid,now=None,*,budget=True,env=BOSS_ENV):
        now=time.time() if now is None else now
        state=self._availability(cid,now,env);kw=_env_kw(env)
        # 11-28 警告后降强度：执行器休息期间（duty_tick 定下的 10–20 分钟）不放行任何页面操作。
        rest=self.duty_rest(now,**kw) if state and state.get('allowed') else None
        if rest:return {'allowed':False,'state':'resting','reason':'执行器休息中，保留登录资料，不操作网站','next_at':rest}
        if not budget or not state or not state.get('allowed'):return state
        # 11-28 第二批 D：账号页面操作预算用完，本小时（或今天）不再操作页面；执行器只等，不碰网站。
        budget=self.action_budget(now,**kw)
        if budget['exhausted']:return {'allowed':False,'state':'action_budget_'+budget['exhausted'],'reason':BUDGET_TEXT[budget['exhausted']],'next_at':budget['next_at']}
        return state
    def round_availability(self,cid,now=None,*,env=BOSS_ENV):
        """11-28 警告后降强度：执行器开始新的一轮前用。在 availability 之上再看整页跳转子预算：本小时用完就不开始新的一轮，等下一个整点；
        can_send（已开始动作中途的核对）不看这一条，手头这一页上的操作照常做完。"""
        now=time.time() if now is None else now
        kw=_env_kw(env);state=self.availability(cid,now,**kw)
        if state and state.get('allowed') and not self.navigation_room(1,now,**kw):return {'allowed':False,'state':'action_budget_navigate','reason':BUDGET_TEXT['navigate'],'next_at':_budget_clock(now)[2]}
        burst=self.burst_until(now,**kw) if state and state.get('allowed') else None
        if burst:return {'allowed':False,'state':'action_budget_burst','reason':BUDGET_TEXT['burst'],'next_at':burst}
        return state
    def _availability(self,cid,now,env=BOSS_ENV):
        from .task_policy import window_status_for
        boss_window_status=lambda schedule,now:window_status_for(env.split(':',1)[0],schedule,now)  # 按平台取执行时段上限（猎聘与 BOSS 相同）
        # 11-28 警告后降强度：没有时段设置的旧任务同样受执行时段上限约束（工作日 9:30–12:00、13:30–18:00）。
        unscheduled=lambda:boss_window_status({'enabled':False},now)
        if any(cid in r.get('case_ids',[]) and r['status'] in ('queued','running','failed') for r in self.db.list('planning_request')):return {'allowed':False,'state':'planning','reason':'等待任务规划完成','next_at':None}
        member=next((m for m in self.members(env) if m['status']=='running' and cid in m['case_ids']),None)  # 只在本平台环境的成员里找：别的平台的岗位对本执行器算暂停
        if not member:return {'allowed':False,'state':'paused','reason':'任务已暂停','next_at':None}
        # 12-12 账号交接：岗位还没在新账号里重新绑定职位，只停这个岗位（与 job_not_validated 相同），任务不暂停，其他岗位照常。
        if self._needs_rebind(cid,env.split(':',1)[0]):return {'allowed':False,'state':'needs_rebind','reason':'账号已交接，请在新账号里重新绑定职位','next_at':None}
        from .agent_workspace import task_release_exempt,task_platform
        # 12-01 3a 终审 C1：非 BOSS 平台、不豁免发布门槛的在跑成员没绑定发布版本（只读期间启动、打开写入后没重新启动）按发布版本已变化不放行；BOSS 不变。
        if not member.get('release_id') and task_platform(self.db,member['id'])!='boss' and not task_release_exempt(self.db,member['id']):return {'allowed':False,'state':'release_changed','reason':'发布版本已变化，请暂停并恢复任务以绑定新版本','next_at':None}
        if member.get('release_id') and not task_release_exempt(self.db,member['id']):
            try:release=self.db.get('agent_release',member['id'])
            except FileNotFoundError:release=None
            if release and release['version_id']!=member['release_id']:return {'allowed':False,'state':'release_changed','reason':'发布版本已变化，请暂停并恢复任务以绑定新版本','next_at':None}
            # 绑定的就是生效版本：再逐岗位核对验收仍有效（代码、模型、任务设置或该岗位事实变了即失效），只停失效的岗位。
            from .agent_workspace import validated_cases
            if release and cid not in validated_cases(self.db,member['id']):return {'allowed':False,'state':'job_not_validated','reason':'该岗位验收已失效，只停这个岗位','next_at':None}
        try:task=self.db.get('task',member['id'])
        except FileNotFoundError:return unscheduled()
        # Legacy definitions are upgraded when saved; new tasks default to work hours.
        if 'schedule' not in task['config']:return unscheduled()
        state=boss_window_status(task['config']['schedule'],now)
        if not state['allowed']:return state
        return state
    def _needs_rebind(self,cid,platform):
        """岗位带 needs_rebind（账号交接后还没重新绑定职位）。执行器等待时每秒经过这里，岗位文档很大：该平台从没交接过就不读；
        交接过的按岗位修订号缓存，岗位没改动不重读。"""
        db=self.db
        if not hasattr(db,'revision') or not db.revision('account_handover_current',platform):return False
        rev=db.revision('case',cid);cache=self.__dict__.setdefault('_rebind_cache',{});hit=cache.get(cid)
        if hit and hit[0]==rev:return hit[1]
        try:flag=bool(db.get('case',cid).get('needs_rebind'))
        except (FileNotFoundError,KeyError):flag=False
        cache[cid]=(rev,flag);return flag
    def _duty(self,env=BOSS_ENV):
        try:return self.db.get(DUTY,env)
        except (FileNotFoundError,KeyError):return {}
    def duty_rest(self,now=None,*,env=BOSS_ENV):
        """执行器正在休息时返回休息结束时刻，否则 None。"""
        now=time.time() if now is None else now
        until=self._duty(env).get('rest_until') or 0
        return until if until>now else None
    def duty_tick(self,now=None,*,env=BOSS_ENV):
        """执行器每开始一轮页面工作前调用：记一次活动；连续运行满 DUTY_WORK_SECONDS 就定下一段休息并返回结束时刻（本轮不再碰页面），否则返回 None。"""
        now=time.time() if now is None else now
        doc=self._duty(env)
        if (doc.get('rest_until') or 0)>now:return doc['rest_until']
        if not doc.get('work_started_at') or doc.get('rest_until') or now-(doc.get('last_active_at') or 0)>=DUTY_REST_BOUNDS[0]:
            doc={'id':env,'work_started_at':now,'rest_until':0}
            if DUTY_WORK_SPREAD:
                import random
                doc['work_limit']=DUTY_WORK_SECONDS*random.uniform(*DUTY_WORK_SPREAD)
        doc['last_active_at']=now;worked=now-doc['work_started_at']
        if worked>=min(doc.get('work_limit') or DUTY_WORK_SECONDS,DUTY_WORK_SECONDS):
            from .pacing import jitter
            doc['rest_until']=now+min(max(jitter(DUTY_REST_SECONDS),DUTY_REST_BOUNDS[0]),DUTY_REST_BOUNDS[1])
        self.db.put(DUTY,env,doc)
        if doc['rest_until']:
            from .logbook import log
            log('state',type='executor_rest',actor='system',reason='duty_cycle',worked_seconds=round(worked),rest_seconds=round(doc['rest_until']-now),until=doc['rest_until'])
        return doc['rest_until'] or None
    def duty_touch(self,now=None,*,env=BOSS_ENV):
        """Fix round 1：一轮页面工作结束时再记一次活动。只在每轮开始记的话，一轮超过 10 分钟的长轮会被当成“已经歇过”而把连续运行计时清零。"""
        now=time.time() if now is None else now
        doc=self._duty(env)
        if doc.get('work_started_at') and not doc.get('rest_until'):
            doc['last_active_at']=now;self.db.put(DUTY,env,doc)
    def action_budget(self,now=None,*,env=BOSS_ENV):
        """账号本小时、今天已用的页面操作次数与上限；exhausted 为 'day'／'hour'／None，next_at 为预算恢复时刻。"""
        now=time.time() if now is None else now
        hour_limit,day_limit=action_limits(env,db=self.db,now=now);day,hour,hour_end,day_end=_budget_clock(now)
        try:doc=self.db.get(ACTION_BUDGET,env)
        except (FileNotFoundError,KeyError):doc={}
        day_used=doc.get('day_used',0) if doc.get('day')==day else 0
        hour_used=doc.get('hour_used',0) if doc.get('hour')==hour else 0
        exhausted='day' if day_used>=day_limit else 'hour' if hour_used>=hour_limit else None
        navigate_used=doc.get('navigate_used',0) if doc.get('hour')==hour else 0;navigate_limit=navigation_limit(env,db=self.db,now=now)
        return {'day':day,'hour':hour,'day_used':day_used,'hour_used':hour_used,'day_limit':day_limit,'hour_limit':hour_limit,
                'navigate_used':navigate_used,'navigate_limit':navigate_limit,'navigate_exhausted':navigate_used>=navigate_limit,
                'exhausted':exhausted,'next_at':day_end if exhausted=='day' else hour_end if exhausted=='hour' else None}
    def spend_action(self,kind,*,exempt=False,now=None,env=BOSS_ENV):
        """页面操作前调用：预算用完时抛 ActionBudgetExhausted（不计数、不操作）；否则计 1 次并立即写库。
        exempt 用于收尾和停止类处理（删自己刚打的字、登录后回原页面）：照常计数，但不拦。"""
        now=time.time() if now is None else now
        state=self.action_budget(now,**_env_kw(env))
        if state['exhausted'] and not exempt:raise ActionBudgetExhausted(state['exhausted'],state['next_at'])
        navigate=kind==NAVIGATE_KIND
        if navigate and state['navigate_exhausted'] and not exempt:raise ActionBudgetExhausted('navigate',_budget_clock(now)[2])
        low={}
        if _low_speed(env,self.db,now):
            # 12-24 issue #86：低速期另外数本小时往下滚动列表几屏、最近 10 分钟操作几次（burst_until）。
            from .account_incident import BURST_SECONDS,LOW_SCROLLS_HOUR
            used=self._low_used(now,env)
            if kind==SCROLL_KIND and used['scroll_used']>=LOW_SCROLLS_HOUR and not exempt:raise ScrollLimited(_budget_clock(now)[2])
            low={'recent':[*(t for t in used['recent'] if t>now-BURST_SECONDS),now],'scroll_used':used['scroll_used']+(kind==SCROLL_KIND)}
        state['day_used']+=1;state['hour_used']+=1;state['navigate_used']+=navigate
        self.db.put(ACTION_BUDGET,env,{'id':env,'day':state['day'],'day_used':state['day_used'],'hour':state['hour'],'hour_used':state['hour_used'],'navigate_used':state['navigate_used'],'last_kind':kind,'updated_at':now,**low})
        if navigate and state['navigate_used']==state['navigate_limit']:
            from .logbook import log
            log('state',type='action_budget_exhausted',scope='navigate',actor='system',reason='hourly_navigation_budget',used=state['navigate_used'],limit=state['navigate_limit'],until=_budget_clock(now)[2],kind=kind)
        state['navigate_exhausted']=state['navigate_used']>=state['navigate_limit']
        hit='day' if state['day_used']==state['day_limit'] else 'hour' if state['hour_used']==state['hour_limit'] else None
        state['exhausted']='day' if state['day_used']>=state['day_limit'] else 'hour' if state['hour_used']>=state['hour_limit'] else None
        if hit:
            _,_,hour_end,day_end=_budget_clock(now)
            state['next_at']=day_end if hit=='day' else hour_end
            from .logbook import log
            log('state',type='action_budget_exhausted',scope=hit,actor='system',reason='daily_action_budget' if hit=='day' else 'hourly_action_budget',
                used=state['day_used' if hit=='day' else 'hour_used'],limit=state['day_limit' if hit=='day' else 'hour_limit'],until=state['next_at'],kind=kind)
        return state
    def _low_used(self,now,env):
        try:doc=self.db.get(ACTION_BUDGET,env)
        except (FileNotFoundError,KeyError):doc={}
        return {'recent':list(doc.get('recent') or []),'scroll_used':doc.get('scroll_used',0) if doc.get('hour')==_budget_clock(now)[1] else 0}
    def burst_until(self,now=None,*,env=BOSS_ENV):
        """低速期内最近 10 分钟已操作 10 次：返回少于 10 次的时刻；不用等返回 None。只用于打开下一个会话、开始下一轮之前，已经开始的会话照常做完。"""
        now=time.time() if now is None else now
        if not _low_speed(env,self.db,now):return None
        from .account_incident import BURST_ACTIONS,BURST_SECONDS
        recent=[t for t in self._low_used(now,env)['recent'] if t>now-BURST_SECONDS]
        return recent[-BURST_ACTIONS]+BURST_SECONDS if len(recent)>=BURST_ACTIONS else None
    def budget_shortfall(self,need,now=None,*,env=BOSS_ENV):
        """11-28 二批终审：本小时或今天剩下的页面操作不够 need 次时返回 (scope, 预算恢复时刻)，够则返回 None。"""
        now=time.time() if now is None else now
        state=self.action_budget(now,**_env_kw(env));_,_,hour_end,day_end=_budget_clock(now)
        if state['day_limit']-state['day_used']<need:return 'day',day_end
        if state['hour_limit']-state['hour_used']<need:return 'hour',hour_end
        return None
    def navigation_room(self,need,now=None,*,env=BOSS_ENV):
        """11-28 警告后降强度：本小时是否至少还剩 need 次整页跳转。"""
        state=self.action_budget(now,**_env_kw(env));return state.get('navigate_limit',need)-state.get('navigate_used',0)>=need
    def budget_headroom(self,need,now=None,*,env=BOSS_ENV):
        """11-28 二批终审：本小时和今天都至少还剩 need 次页面操作（多步平台写入开始前核对，免得做到一半被拦）。"""
        return self.budget_shortfall(need,now,**_env_kw(env)) is None
    def can_send(self,cid,*,budget=True,env=BOSS_ENV):
        """budget=False 只用于收尾一个已经开始的平台动作（例如申请的确认点击）：照常核对暂停、时段、版本，不看页面预算。"""
        state=self.availability(cid,**_env_kw(env)) if budget else self.availability(cid,budget=False,**_env_kw(env))
        return bool(state and state['allowed'])
    def view(self,owner,browser_alive,*,env=BOSS_ENV):
        members=self.members(env)
        from .sourcing_platform import adapter_for, registered
        from .browser_view import browser_url,desk_hint
        adapter=next((a for a in registered() if a.environment_id==env),None)  # 显示名取自该环境的平台适配（BOSS 为“BOSS · 当前招聘账号”）
        return {'id':env,'label':(adapter.label or adapter.platform)+' · 当前招聘账号' if adapter else env,'owner_run_id':owner.get('id') if owner else None,
                'active_case_id':owner.get('active_case_id') if owner else None,
                'executor_heartbeat_at':owner.get('executor_heartbeat_at') if owner else None,
                'last_business_action_at':owner.get('events',[])[-1]['at'] if owner and owner.get('events') else None,
                'session_policy':'保留窗口与登录资料；恢复前核验，过期转登录待办',
                'status':'standby' if owner and not owner.get('manual_takeover') and not any(m['status']=='running' for m in members) else 'manual' if owner and owner.get('manual_takeover') else 'running' if owner and owner.get('status') in ('running','waiting') else 'idle',
                'browser_alive':browser_alive,'browser_url':browser_url(adapter or adapter_for('boss')),'browser_hint':desk_hint(adapter or adapter_for('boss')),
                'members':[{**m,'availability':self.round_availability(m['case_ids'][0],**_env_kw(env)) if m['case_ids'] else None} for m in members]}
