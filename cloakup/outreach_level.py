"""分级首聊额度：按平台的级别表，以及按天升降级的规则。

2026-12-02 管理员决定（猎聘第 3b 批，设计 6.2／6.3）：猎聘首聊从第 1 级起步，干净的一天升一级，
连续两天送达不明退一级，平台风险提示退回第 1 级（`reset`）；管理员只能调低或锁定，不能调高。
表里的数字只能改得更严（更小的额度、更长的间隔）；没有级别表的平台不受本模块影响。
2026-12-03 管理员：BOSS 首聊提到每天 20，分级快升 8 → 12 → 20，规则与猎聘相同；BOSS 第 1 级就是分级之前的固定上限。
存库文档 kind='outreach_level'、id=<平台>：level、locked、since_day、last_evaluated_day、last_active_day（执行器上一个有执行的日子）、
demoted（最近一次连续两天回执不明 {day, from, to}，第 1 级时 from == to，第 1 级上逐日连续时另带这一段的起始日 since；级别下一次变化时清掉）、history（最多 30 条，每条 {day, from, to, reason}）。
"""
from __future__ import annotations

from typing import NamedTuple

from .autonomy import day_key
from .logbook import log


class Level(NamedTuple):
    daily:int             # 每天首聊
    hourly:int            # 每小时首聊
    views:int             # 每天打开详情
    batch_reviews:int     # 每批最多详情
    batch_gap:int         # 两批最少间隔（秒，jitter 中值）
    actions_hour:int      # 页面操作 每小时
    actions_day:int       # 页面操作 每天
    navigations_hour:int  # 整页跳转 每小时


# 设计 6.2 原样；第 5 级对齐平台每天的首聊配额。只能改得更严。
LEVELS:dict[str,tuple[Level,...]]={'liepin':(
    Level(5,2,24,3,900,40,250,6),
    Level(10,3,30,3,900,50,300,6),
    Level(20,5,60,4,720,80,450,8),
    Level(35,8,105,6,600,110,600,10),
    Level(50,11,150,6,480,140,750,12),
),
# 12-03 管理员：BOSS 平台额度每天 20。第 1 级的首聊各项与之前的固定上限一字不差（页面操作见下）；第 3 级与猎聘同额度那一级（L3）相同。
# 12-03 管理员（BOSS 来信积压，回复优先）：第 1 级页面操作每小时 40 → 60、每天 250 → 350（与第 2 级相同），整页跳转不变。
'boss':(
    Level(8,2,24,3,900,60,350,6),
    Level(12,3,36,3,900,60,350,6),
    Level(20,5,60,4,720,80,450,8),
)}
KIND='outreach_level'
HISTORY_LIMIT=30
def level_error(platform:str)->str:return f'级别只能在 1 到 {len(LEVELS[platform])} 之间，且不能调高'


def _doc(db,platform:str)->dict:
    try:doc=db.get(KIND,platform)
    except FileNotFoundError:doc={}
    top=len(LEVELS[platform]);level=doc.get('level')
    # 读到表外的值按更严处理：超出取最高一级，其余回到第 1 级。
    level=min(level,top) if isinstance(level,int) and not isinstance(level,bool) and level>=1 else 1
    return {**doc,'level':level,'locked':bool(doc.get('locked')),'since_day':str(doc.get('since_day') or ''),'last_evaluated_day':str(doc.get('last_evaluated_day') or ''),
            'last_active_day':str(doc.get('last_active_day') or ''),'history':list(doc.get('history') or [])}


def _require(platform:str)->None:
    if platform not in LEVELS:raise ValueError(f'{platform} 没有分级首聊额度')


def _change(db,platform:str,apply,attempts:int=2):
    """读出文档 → apply(doc, 第几次) 改它并返回 (是否要写, 历史条目或 None, 返回值) → 带修订号写回。
    12-02 Task 7：管理员在接口上调低／锁定与执行器的每日评定可能同时写这份文档；写回时核对读出时的修订号（storage.Database.put 的 expected），
    对不上就按最新内容重算一次，谁也不覆盖谁：管理员的调低或锁定不会被评定盖掉。重算后仍对不上时抛 ValueError（由调用方决定怎么办）。
    没有修订号的库（测试替身）照常直接写。"""
    for attempt in range(attempts):
        revision=getattr(db,'revision',None);expected=revision(KIND,platform) if callable(revision) else None
        doc=_doc(db,platform);write,entry,result=apply(doc,attempt)
        if not write:return result
        if entry:doc['history']=[*doc['history'],entry][-HISTORY_LIMIT:]
        try:db.put(KIND,platform,doc,expected=expected)
        except ValueError:
            if attempt+1>=attempts:raise
            continue
        return result


def current(db,platform:str)->int|None:
    """当前级别；没有级别表的平台返回 None，有表但还没记录的从第 1 级起。"""
    return _doc(db,platform)['level'] if platform in LEVELS else None


def limits(db,platform:str)->Level|None:
    level=current(db,platform)
    return None if level is None else LEVELS[platform][level-1]


def evaluate(db,platform:str,day:str,facts:dict)->dict:
    """按 day 这一天的事实评一次级别；每天只评一次，重复调用不写库、不记日志。
    12-02 Task 7：day 不晚于已评过的那一天（last_evaluated_day）一律算已评过，时钟回拨或补评旧日期不会再动级别。
    写回时与管理员的调整撞上、重算后仍写不进去：这次不评（reason='conflict'），下一轮再来。"""
    _require(platform);top=len(LEVELS[platform])
    def apply(doc,attempt):
        level=doc['level'];prev_day=doc['last_evaluated_day']
        if prev_day and day<=prev_day:return False,None,{'from':level,'to':level,'reason':'already_evaluated'}
        unknown=int(facts.get('unknown') or 0);prev_unknown=int(facts.get('prev_unknown') or 0);sent=int(facts.get('sent') or 0);to=level
        # 12-02 Task 7 修正轮 1：先看连续两天回执不明，再看“当天没有首聊”——一条都没确认发出、全是回执不明的日子不算没有首聊。
        if facts.get('risk'):reason='risk_notice'   # 不升；退回第 1 级由 reset 做
        elif unknown>1 and prev_unknown>1:to,reason=max(1,level-1),'delivery_unknown_two_days'   # 锁定只拦升级，不拦降级
        elif sent<=0 and unknown<=0:reason='no_outreach'
        elif doc['locked']:reason='locked'
        elif facts.get('paused'):reason='paused'
        elif unknown>1 or sent<=0:reason='delivery_unknown'
        else:to,reason=min(top,level+1),'clean_day'
        doc['last_evaluated_day']=day
        if to!=level:doc['level']=to;doc['since_day']=day
        # 连续两天回执不明记在 demoted 上（attention.reconcile 据此生成待办，设计 6.3）；已在第 1 级、降无可降时照样记（from == to == 1，修正轮 2）。
        # 下一次升级时清掉；之后级别被风险回退或管理员调低改掉时也清（reset、set_level）。
        # 12-02 终审 L1：第 1 级上一个评定日也是“连续两天不明”（同一段没断）：记下这一段的起始日 since，attention 按它只留一条待办，不每天换一条。
        if reason=='delivery_unknown_two_days':
            prev=doc.get('demoted') if isinstance(doc.get('demoted'),dict) else {}
            going=level==to==1 and prev.get('from')==prev.get('to')==1 and prev.get('day')==prev_day and bool(prev_day)
            doc['demoted']={'day':day,'from':level,'to':to,**({'since':str(prev.get('since') or prev['day'])} if going else {})}
        elif to>level:doc.pop('demoted',None)
        return True,{'day':day,'from':level,'to':to,'reason':reason} if to!=level else None,{'from':level,'to':to,'reason':reason}
    try:result=_change(db,platform,apply)
    except ValueError:
        level=_doc(db,platform)['level'];log('state',type='outreach_level',platform=platform,actor='system',reason='conflict',day=day,from_level=level,to_level=level)
        return {'from':level,'to':level,'reason':'conflict'}
    if result['reason']!='already_evaluated':log('state',type='outreach_level',platform=platform,actor='system',reason=result['reason'],day=day,from_level=result['from'],to_level=result['to'])
    return result


def pending_day(db,platform:str,today:str)->str|None:
    """要评的那一天：该平台执行器上一个有执行的日子（last_active_day），早于 today 且还没评过；没有返回 None。只读。"""
    _require(platform);doc=_doc(db,platform);last=doc['last_active_day']
    return last if last and last<today and last>doc['last_evaluated_day'] else None


def mark_active(db,platform:str,day:str)->None:
    """记下该平台执行器在 day 这天有执行（每天第一轮写一次）；评定按这个日子找“上一个有执行的工作日”，重启不丢。"""
    _require(platform)
    def apply(doc,attempt):
        if doc['last_active_day']>=day:return False,None,None
        doc['last_active_day']=day;return True,None,None
    _change(db,platform,apply)


def reset(db,platform:str,reason:str)->None:
    """级别回到第 1 级（平台风险提示等）；锁定状态不动。已在第 1 级时不记日志、不加历史。
    12-02 Task 7 修正轮 1：同时把“已评到今天”记下（last_evaluated_day 不早于今天）：回退之前的日子不再评、回退当天也不评，
    否则风险提示出现在当天第一轮之前时，管理员一恢复，第一轮就会拿前一个干净的日子把级别又升上去。最早由回退后的第一个完整日升级。"""
    _require(platform);seen={}
    def apply(doc,attempt):
        level=doc['level'];at=day_key();seen.clear()
        if level==1 and doc['last_evaluated_day']>=at:return False,None,None
        doc['last_evaluated_day']=max(doc['last_evaluated_day'],at)
        if level==1:return True,None,None
        seen['from']=level;doc['level']=1;doc['since_day']=at;doc.pop('demoted',None)
        return True,{'day':at,'from':level,'to':1,'reason':reason},None
    _change(db,platform,apply,attempts=3)
    if seen:log('state',type='outreach_level',platform=platform,actor='system',reason=reason,from_level=seen['from'],to_level=1)


def set_level(db,platform:str,level:int|None=None,locked:bool|None=None,*,raise_:bool=False)->dict:
    """管理员调整：只能调到不高于当前的级别，或加／解锁；None 表示那一项不动。返回存库文档。
    12-03 管理员（“以平台的额度为上限，一步到位”）：显式带 raise_=True 时可以直接调高到表内任意一级，历史记 admin_raise；风险提示照样退回第 1 级。
    与执行器的评定撞上时按最新内容重做一次：那时级别已比要调到的更低就保持更低的（不调高），加／解锁照做。"""
    _require(platform);seen={}
    def apply(doc,attempt):
        old=doc['level'];was_locked=doc['locked']
        if level is not None and (not isinstance(level,int) or isinstance(level,bool) or not 1<=level<=len(LEVELS[platform]) or (attempt==0 and level>old and not raise_)):raise ValueError(level_error(platform))
        to=old if level is None else (level if raise_ else min(level,old));lock=was_locked if locked is None else bool(locked)
        seen.clear()
        if to==old and lock==was_locked:return False,None,doc
        at=day_key();doc['locked']=lock;seen.update(old=old,to=to,lock=lock)
        if to!=old:doc['level']=to;doc['since_day']=at;doc.pop('demoted',None)
        return True,{'day':at,'from':old,'to':to,'reason':'admin_raise' if to>old else 'admin'} if to!=old else None,doc
    doc=_change(db,platform,apply)
    if seen:log('state',type='outreach_level',platform=platform,actor='admin',reason=('admin_raise' if seen['to']>seen['old'] else 'admin_set_level') if seen['to']!=seen['old'] else ('admin_lock' if seen['lock'] else 'admin_unlock'),from_level=seen['old'],to_level=seen['to'],locked=seen['lock'])
    return doc
