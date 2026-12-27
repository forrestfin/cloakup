"""寻访任务的每日首聊额度：账号硬上限、任务当天目标、按岗位权重分份额并选出下一个首聊岗位。

计数按占位：当天占位的消息（含送达未知）与平台外观察到的当天首聊，口径与 `autopilot.daily_attempts` 共用 `attempted_on`。
"""
from __future__ import annotations

import copy
import math
from datetime import datetime
from zoneinfo import ZoneInfo

from . import job_members, outreach_level
from .account_handover import case_handover_at, handed_over
from .autonomy import day_key
from .logbook import log
from .pacing import stable_fraction

# 11-28 警告后降强度（管理员选定低强度自动）：账号每天首聊 20 → 8，任务配置的 daily_new_limit 更大时按 8 算（现有配置不用改）；只能调小（更严）。
# 12-03 起 BOSS 也按级别表（outreach_level.LEVELS['boss']：8 → 12 → 20）；这里只在没有级别表的平台上用到，与 BOSS 第 1 级相同。
ACCOUNT_DAILY_CAP=8
# 每账号每天最多打开的推荐资料数（首聊前审阅）；任务配置 execution.profile_view_cap 只能更严。11-28 警告后降强度：80 → 24。
PROFILE_VIEW_CAP=24
# 11-28 第二批 C：首聊摊到全天。每小时首聊上限 = ceil(当天额度 ÷ 当天执行时段小时数 × 倍数)，20 次、13 小时原为 4 次；倍数只能调小（更严）。
# 11-28 外挂警告加固：倍数 2 → 1.5，20 次、13 小时为 3 次。
HOURLY_CAP_MULTIPLIER=1.5
# 11-28 警告后降强度：不管额度和时段怎么算，每小时首聊最多 2 次；只能调小。
HOURLY_CAP_MAX=2
# 执行时段未知（未配置、未启用时段或今天不在执行日）时按 7 小时算（9:30–12:00、13:30–18:00；11-30 下午起点从 14:00 提前到 13:30 前为 6.5，11-28 警告后降强度前为 13 小时）。
FALLBACK_WINDOW_HOURS=7
# 12-09 管理员（设计 2026-12-09 第 9 项，由 70%–100% 收窄）：每天首聊上限在当前级别的 85%–100% 里取，按平台 + 日期取稳定值，同一天不变；只会更少。
# None 表示不起伏（测试默认，见 tests/conftest.py）。
DAILY_VOLUME_SPREAD=(0.85,1.0)
HOUR_TZ=ZoneInfo('Asia/Shanghai')
# 平台自己显示的“主动沟通”额度记录（autopilot.read_platform_quota 每天读一次存库，kind 同 autopilot.QUOTA_KIND）。
PLATFORM_QUOTA_KIND='platform_quota'
_unreadable_logged:dict[str,str]={}  # 平台 → 已记过“平台额度读不到”的那一天（每天一条）


def case_platform(case:dict)->str:
    """岗位所属平台；没有 platform 字段的岗位按 BOSS。"""
    return case.get('platform') or 'boss'


def _on(case:dict,platform:str|None)->bool:return platform is None or case_platform(case)==platform


def _store_platform(store,case_id:str)->str:return next((case_platform(c) for c in store.list() if c['id']==case_id),'boss')


def level_limits(db,platform:str):
    """12-02 猎聘第 3b 批：有级别表的平台（猎聘）当前级别的各项上限；没有表的平台（BOSS）返回 None，沿用本文件的固定上限。
    调用方没有库（旧命令行、部分测试）时按第 1 级算，不放开。"""
    if platform not in outreach_level.LEVELS:return None
    return outreach_level.LEVELS[platform][0] if db is None else outreach_level.limits(db,platform)


def todays_cap(platform:str,cap:int,now=None)->int:
    """当天实际用的首聊上限：级别值 cap 乘以当天的比例（DAILY_VOLUME_SPREAD），四舍五入，不超过 cap、cap 大于 0 时至少 1。"""
    if not DAILY_VOLUME_SPREAD or cap<=0:return max(0,cap)
    low,high=DAILY_VOLUME_SPREAD
    return max(1,min(cap,round(cap*(low+(high-low)*stable_fraction('daily_volume',platform,day_key(now))))))


def account_cap(db,platform:str)->int:
    """账号每天首聊上限：有级别的平台取当前级别的每天首聊数，否则 ACCOUNT_DAILY_CAP；再按当天比例收一点（todays_cap）。"""
    level=level_limits(db,platform);return todays_cap(platform,ACCOUNT_DAILY_CAP if level is None else level.daily)


def limit_ceiling(platform:str,default:int)->int:
    """任务每日首聊总额能填的最大值：有级别表的平台取最高一级的每天首聊数（猎聘 50，即平台额度；12-02 管理员决定），实际上限仍由当前级别、平台剩余压住；
    没有级别表的平台（BOSS）用调用方原来的上限 default，与分平台之前一字不差。"""
    levels=outreach_level.LEVELS.get(platform);return levels[-1].daily if levels else default


def level_kw(db,platform:str)->dict:
    """给 allowed、views_remaining 的关键字参数：有级别的平台才带上库；BOSS 为空，调用与分平台之前一字不差。"""
    return {} if platform not in outreach_level.LEVELS else {'db':db}


def cap_kw(db,platform:str)->dict:
    """给 task_target、pick_case 的关键字参数：有级别的平台带上当前级别的每天首聊数；BOSS 为空，沿用 ACCOUNT_DAILY_CAP。"""
    level=level_limits(db,platform);return {} if level is None else {'cap':todays_cap(platform,level.daily)}


def view_cap(db,platform:str)->int:
    """账号每天打开资料上限：有级别的平台取当前级别的每天打开详情数，否则 PROFILE_VIEW_CAP。"""
    level=level_limits(db,platform);return PROFILE_VIEW_CAP if level is None else level.views


def _platform_quota(db,platform:str,day:str|None=None)->dict|None:
    if db is None:return None
    try:doc=db.get(PLATFORM_QUOTA_KIND,platform)
    except FileNotFoundError:return None
    remaining=doc.get('remaining') if isinstance(doc,dict) else None
    if remaining==0 and (doc.get('zero_reads') or 0)<2:return None  # 12-22 issue #64：只读到一次 0 多半是页面还没画好，复核前按读不到处理
    return doc if isinstance(remaining,int) and not isinstance(remaining,bool) and doc.get('day')==(day or day_key()) else None


def platform_remaining(db,platform:str)->int|None:
    """平台当天读到的“主动沟通”剩余次数；没有记录、读不到或不是当天的返回 None（调用方忽略这一项，不因此停首聊）。"""
    doc=_platform_quota(db,platform);return doc['remaining'] if doc else None


def _admin_sent(m:dict)->bool:
    """管理员按系统记录代点、已在会话里对上的猎聘首聊（12-02 第 3b 批 Task 6）：没有占位时间，按发出时间计入当天和当小时的首聊次数；
    approval_actor 是 admin_on_behalf，不是系统发出的（级别评估只数 automation）。"""
    return m.get('approval_actor')=='admin_on_behalf' and m.get('status')=='sent' and isinstance(m.get('sent_at'),(int,float))


def attempted_on(m:dict,day:str,intent:str|None=None)->bool:
    """这条消息是否算作 day 当天的一次占位。"""
    if handed_over(m) or intent and m.get('intent')!=intent:return False
    if m.get('abort_reason'):return False  # 点发送前中止，一定没发出
    if m.get('claimed_at'):return day_key(m['claimed_at'])==day
    if _admin_sent(m):return day_key(m['sent_at'])==day
    return m.get('origin')=='external_observed' and m.get('intent')=='first_contact' and str(m.get('receipt',{}).get('platform_time','')).startswith(day)


def hour_bounds(now:float)->tuple[float,float]:
    """now 所在的本地整点小时 [开始, 结束)（与 day_key 同为上海时间）。"""
    start=datetime.fromtimestamp(now,HOUR_TZ).replace(minute=0,second=0,microsecond=0).timestamp();return start,start+3600


def hour_attempts(store,now:float,*,platform:str|None=None)->int:
    """账号在 now 所在本地小时的首聊占位数，口径同 attempted_on（按占位时间；平台外观察到的首聊按平台时间的小时），重启后不清零。
    platform：只数这个平台的岗位（12-02 猎聘第 3b 批：各平台账号各算各的小时）。"""
    start,end=hour_bounds(now);local=datetime.fromtimestamp(start,HOUR_TZ);prefix=local.strftime('%Y-%m-%d %H:')
    def counted(m):
        if handed_over(m) or m.get('intent')!='first_contact' or m.get('abort_reason'):return False
        if m.get('claimed_at'):return start<=m['claimed_at']<end
        if _admin_sent(m):return start<=m['sent_at']<end
        return m.get('origin')=='external_observed' and str(m.get('receipt',{}).get('platform_time','')).startswith(prefix)
    return sum(counted(m) for case in store.list() if _on(case,platform) for c in case['candidates'].values() for m in c['outbox'])


def latest_attempt_at(store,*,platform:str|None=None)->float|None:
    """账号最近一次首聊占位时间（含送达未知；点发送前中止的不算）；批次间隔以它为锚，存在岗位记录里，换运行记录也不丢。
    platform：只看这个平台的岗位（另一个平台刚占位不推迟这个平台的下一批）。"""
    return max((m['claimed_at'] for case in store.list() if _on(case,platform) for c in case['candidates'].values() for m in c['outbox']
                if not handed_over(m) and m.get('intent')=='first_contact' and not m.get('abort_reason') and isinstance(m.get('claimed_at'),(int,float))),default=None)


def window_hours(schedule,now:float)->float:
    """当天执行时段总时长（小时）；未配置、未启用时段或今天不执行时返回 0，由调用方按 FALLBACK_WINDOW_HOURS 处理。
    11-28 警告后降强度：只算落在 BOSS 执行时段上限（task_policy.BOSS_WINDOW_CEILING）内的部分，上限当天不运行（周末）为 0。"""
    from . import task_policy
    ceiling=task_policy.BOSS_WINDOW_CEILING;spans=None
    if ceiling.get('enabled',True):spans=[tuple(int(v[:2])*60+int(v[3:]) for v in (w['start'],w['end'])) for w in ceiling['windows']]
    if not isinstance(schedule,dict) or not schedule.get('enabled',True):return 0
    try:local=datetime.fromtimestamp(now,ZoneInfo(schedule.get('timezone') or 'Asia/Shanghai'))
    except Exception:return 0
    if local.weekday() not in schedule.get('weekdays',range(7)) or spans is not None and local.weekday() not in ceiling['weekdays']:return 0
    total=0
    for w in schedule.get('windows') or []:
        try:sh,sm=map(int,w['start'].split(':'));eh,em=map(int,w['end'].split(':'))
        except (KeyError,ValueError,AttributeError,TypeError):continue
        start,end=sh*60+sm,eh*60+em
        total+=max(0,end-start) if spans is None else sum(max(0,min(end,b)-max(start,a)) for a,b in spans)
    return total/60


def hourly_cap(quota:int,hours:float,*,ceiling:int=HOURLY_CAP_MAX)->int:
    """每小时首聊上限：按全天额度和执行时段算，与当天已用多少无关，额度没用完也不在傍晚加速（宁缺毋滥）。
    ceiling：每小时封顶，BOSS 为 HOURLY_CAP_MAX，有级别的平台取当前级别的每小时首聊数。"""
    if quota<=0:return 0
    return min(ceiling,max(1,math.ceil(quota/(hours if hours and hours>0 else FALLBACK_WINDOW_HOURS)*HOURLY_CAP_MULTIPLIER)))


def task_target(task_id:str,limit:int,day:str,*,cap:int=ACCOUNT_DAILY_CAP)->int:
    """任务当天首聊目标：等于管理员配置的上限（超过账号每天上限 cap 的按它算；BOSS 为 ACCOUNT_DAILY_CAP，有级别的平台由调用方给 account_cap），是上限不是目标：初筛不过宁可不开聊（2026-11-27 管理员：宁缺毋滥）。"""
    return max(0,min(limit,cap))


def allocate(total:int,weights:dict[str,int])->dict[str,int]:
    """最大余数法按权重分 total；余数相同按 case_id 排序，结果稳定且合计恰为 total。"""
    if not weights:return {}
    whole=sum(weights.values());raw={k:total*w/whole for k,w in weights.items()}
    shares={k:int(v) for k,v in raw.items()};rest=total-sum(shares.values())
    for k in sorted(raw,key=lambda k:(-(raw[k]-shares[k]),k))[:rest]:shares[k]+=1
    return shares


def usage_by_case(store,case_ids:list[str],day:str)->dict[str,int]:
    """给定岗位当天的首聊占位数。"""
    usage={cid:0 for cid in case_ids}
    for case in store.list():
        if case['id'] not in usage:continue
        usage[case['id']]+=sum(attempted_on(m,day,'first_contact') for c in case['candidates'].values() for m in c['outbox'])
    return usage


def pick_case(task_id:str,limit:int,weights:dict[str,int],usage:dict[str,int],exhausted:set[str],day:str,*,cap:int|None=None,empty:dict[str,int]|None=None)->str|None:
    """选下一个首聊岗位；usage 含当天属于本任务的全部岗位（包括已撤下的），合计达到任务目标即不再选。
    empty：各岗位当天没发出首聊的批次数，只用来排先后（算轮到过一次），不占额度、不改份额。"""
    empty=empty or {};turns=lambda k:usage.get(k,0)+empty.get(k,0)
    target=task_target(task_id,limit,day,**({} if cap is None else {'cap':cap}))
    if sum(usage.values())>=target:return None
    shares=allocate(target,weights);open_=[k for k in weights if k not in exhausted]
    under=[k for k in open_ if usage.get(k,0)<shares[k]]
    if under:return min(under,key=lambda k:(turns(k)/shares[k],-weights[k],k))
    # 份额都已用完但任务未达目标：其他岗位让出的额度按权重再分
    return min(open_,key=lambda k:(turns(k)/weights[k],-weights[k],k)) if open_ else None


def empty_batches(store,case_ids,day:str)->dict[str,int]:
    """各岗位 day 当天没发出首聊的批次数（岗位审计 outreach_batch，重启后不清）。12-27 猎聘现场：每小时只够开一批，三个岗位都还没发出首聊，
    没合适人的岗位只退避约 12 分钟，到下个整点又排第一，另两个岗位一次没轮到。读不出来只记日志、按没有空批次算，不挡首聊。"""
    read=getattr(store,'audit_entries',None)
    if read is None:return {}
    since=datetime.strptime(day,'%Y-%m-%d').replace(tzinfo=HOUR_TZ).timestamp()
    try:return {cid:sum(not (e.get('details') or {}).get('submitted') for e in read({'id':cid},kinds=('outreach_batch',),since=since,until=since+86400)) for cid in case_ids}
    except Exception as exc:
        log('error',type='outreach_rotation',step='read_failed',error_type=type(exc).__name__);return {}


def counted_case_ids(cfg:dict,day:str)->list[str]:
    """当天计入任务合计的岗位：全部成员（含已撤下）加上当天被移除的岗位，移除后当天额度不重置。"""
    ids=[m['case_id'] for m in job_members.normalize(copy.deepcopy(cfg))]
    removed=[e['case_id'] for e in cfg.get('removed_today') or [] if isinstance(e,dict) and e.get('day')==day and isinstance(e.get('case_id'),str)]
    return list(dict.fromkeys(ids+removed))


def account_left(store,day:str,*,platform:str='boss',db=None)->int:
    """该平台账号当天还能首聊几次：账号上限（有级别的平台按级别）减该平台当天已占位的次数，只数该平台的岗位。
    有级别的平台再不超过平台自己显示的“主动沟通”剩余：那是读取那一刻的数，读取之后本机占位的次数从里面扣掉。
    平台剩余读不到（没有记录、不是当天、数字读不出）时忽略这一项、只按级别算，每天记一条日志，不因此停首聊（设计 6.2）。"""
    from .autopilot import daily_attempts
    left=account_cap(db,platform)-daily_attempts(store,'first_contact',day,platform=platform)
    if db is None or platform not in outreach_level.LEVELS or not reads_platform_quota(platform):return left
    doc=_platform_quota(db,platform,day)
    if doc is None:
        if _unreadable_logged.get(platform)!=day:
            _unreadable_logged[platform]=day;log('event',type='platform_quota_unreadable',platform=platform,day=day)
        return left
    since=doc.get('read_at')
    before=lambda m:isinstance(since,(int,float)) and isinstance(m.get('claimed_at'),(int,float)) and m['claimed_at']<since
    spent=sum(attempted_on(m,day,'first_contact') and not before(m) for case in store.list() if _on(case,platform) for c in case['candidates'].values() for m in c['outbox'])
    if left>0 and doc['remaining']-spent<=0 and _unreadable_logged.get((platform,'exhausted'))!=day:
        # 12-22 issue #64：首聊停在平台剩余上时说清依据和读数时间，便于和误读区分；每天一条。
        _unreadable_logged[platform,'exhausted']=day;log('event',type='platform_quota_exhausted',platform=platform,day=day,remaining=doc['remaining'],read_at=since,used_since=spent)
    return min(left,doc['remaining']-spent)


def reads_platform_quota(platform:str)->bool:
    """这个平台的页面模块会不会读平台自己显示的“主动沟通”剩余（autopilot.read_platform_quota）。12-03 BOSS 有了级别表但不读平台剩余：
    不读的平台只按级别算，也不每天记“平台额度读不到”。"""
    from .sourcing_platform import adapter_for,has_adapter
    return has_adapter(platform) and callable(getattr(adapter_for(platform).jobs,'read_outreach_quota',None))


def account_exhausted(store,day:str,*,platform:str='boss',db=None)->bool:
    return account_left(store,day,platform=platform,db=db)<=0


def allowed(store,task:dict,case_id:str,day:str,*,db=None)->bool:
    """首聊入口的保守复核：账号未满、任务未达目标，且该岗位参与首聊、在其他岗位都无人可联系时可被选中。
    账号上限与当天已用按该岗位所在平台算（12-02 猎聘第 3b 批）；db 用来读有级别平台的当前级别和平台剩余，没有时按第 1 级。"""
    platform=_store_platform(store,case_id)
    if account_exhausted(store,day,platform=platform,db=db):return False
    cfg=copy.deepcopy(task['config']);job_members.normalize(cfg);weights=job_members.weights(cfg)
    if case_id not in weights:return False
    usage=usage_by_case(store,counted_case_ids(cfg,day),day)
    limit=cfg.get('execution',{}).get('daily_new_limit',0)
    return pick_case(task['id'],limit,weights,usage,set(weights)-{case_id},day,**cap_kw(db,platform))==case_id


def views_by_case(store,case_ids:list[str]|None,day:str,*,platform:str|None=None)->dict[str,int]:
    """当天打开过资料的候选人数（按 profile_reviewed_at 落在当天计数）；case_ids 为 None 时统计账号下全部岗位。
    platform：只数这个平台的岗位（没有 platform 的岗位按 BOSS），各平台账号各自的上限互不占用（11-30 猎聘外联演练终审 Important 3）。"""
    views={cid:0 for cid in case_ids} if case_ids is not None else {}
    for case in store.list():
        if case_ids is not None and case['id'] not in views:continue
        if not _on(case,platform):continue
        views[case['id']]=views.get(case['id'],0)+sum(isinstance(c.get('profile_reviewed_at'),(int,float)) and day_key(c['profile_reviewed_at'])==day and c['profile_reviewed_at']>=(case_handover_at(case) or 0) for c in case['candidates'].values())
    return views


def views_remaining(store,task:dict,case_id:str,day:str,*,db=None)->int:
    """该岗位当天还能打开几份推荐资料：账号当天合计不超过上限，且本岗位不超过按权重分得的份额。

    上限为 PROFILE_VIEW_CAP（有级别的平台取当前级别的每天打开详情数，view_cap），任务配置 execution.profile_view_cap 更小时取配置（只能更严）。
    账号合计只数与该岗位同一平台的岗位：猎聘演练打开的详情不占 BOSS 账号的份额，反之亦然（11-30 猎聘外联演练终审 Important 3）。
    """
    cfg=copy.deepcopy(task['config']);job_members.normalize(cfg);weights=job_members.weights(cfg)
    if case_id not in weights:return 0
    configured=cfg.get('execution',{}).get('profile_view_cap')
    platform=_store_platform(store,case_id);base=view_cap(db,platform)
    cap=min(configured,base) if isinstance(configured,int) and not isinstance(configured,bool) and configured>=0 else base
    views=views_by_case(store,None,day,platform=platform)
    return max(0,min(cap-sum(views.values()),allocate(cap,weights)[case_id]-views.get(case_id,0)))


def views_allowed(store,task:dict,case_id:str,day:str,*,db=None)->bool:
    return views_remaining(store,task,case_id,day,db=db)>0


def task_quota(store,task:dict,day:str,*,usage:dict[str,int]|None=None,account_used:int|None=None,db=None)->dict:
    """界面用的只读额度视图：任务总额、今日目标、任务与账号当天已用，各参与首聊岗位的份额与各岗位已用（含已撤下、当天移除）。

    usage（全部岗位当天占位数）与 account_used 可由调用方一次算好后在多个任务间共用，口径与 usage_by_case、daily_attempts 相同。
    账号已用与账号上限按任务所在平台算（平台取自任务的 engine）：account_used 由调用方给时须是该平台的数。
    """
    from .agent_workspace import platform_for
    from .autopilot import daily_attempts
    cfg=copy.deepcopy(task['config']);job_members.normalize(cfg)
    platform=platform_for(cfg.get('engine'))
    limit=cfg.get('execution',{}).get('daily_new_limit',0);target=task_target(task['id'],limit,day,**cap_kw(db,platform));counted=counted_case_ids(cfg,day)
    usage={cid:usage.get(cid,0) for cid in counted} if usage is not None else usage_by_case(store,counted,day)
    return {'limit':limit,'target':target,'used':sum(usage.values()),'account_used':daily_attempts(store,'first_contact',day,platform=platform) if account_used is None else account_used,
            'account_cap':account_cap(db,platform),'shares':allocate(target,job_members.weights(cfg)),'usage':usage}
