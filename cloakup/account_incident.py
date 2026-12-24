"""账号异常（12-24 issue #86，设计 docs/superpowers/specs/2026-12-24-boss-access-recovery-design.md）：目前只有 BOSS。

登录失效、要求人工验证、一般风险提示各算一次“账号异常”。按账号记（库里 account_incident/boss），不按任务记：
管理员点“继续”、并且之后第一轮只读核对正常做完才算结束，在这之前不管看到几次、几种都是同一次。
结束后到次日 24 点（上海时间）低速运行、不首聊；距上一次不到 7×24 小时又出现一次，停到第 3 天 24 点。
反自动化警告（硬风控）另有自己的冷静期，不算次数，但恢复后同样低速。"""
import time
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo

from .logbook import log

KIND='account_incident'
PLATFORM='boss'
AGAIN_SECONDS=7*24*3600   # 距上一次异常不到这么久又出现：停到第 3 天 24 点
# 低速期上限；只能调小（更严）。与级别、配置、临时放宽取最小值（account_execution.action_limits／navigation_limit）。
LOW_ACTIONS_HOUR=20
LOW_ACTIONS_DAY=100
LOW_NAVIGATIONS_HOUR=4
LOW_SCROLLS_HOUR=5        # 往下滚动沟通列表，每小时最多几屏
BURST_SECONDS=600         # 最近 10 分钟已满 BURST_ACTIONS 次：不打开下一个会话、不开始下一轮
BURST_ACTIONS=10


def current(db)->dict:
    try:doc=db.get(KIND,PLATFORM)
    except (FileNotFoundError,KeyError):return {}
    return doc if isinstance(doc,dict) else {}


def _midnight(now,days):
    day=datetime.fromtimestamp(now,ZoneInfo('Asia/Shanghai')).replace(hour=0,minute=0,second=0,microsecond=0)
    return (day+timedelta(days=days)).timestamp()


def note(db,kind,*,now=None,counted=True)->dict:
    """看到一次异常。已有没结束的就是同一次（只记最近看到的时间，之前的“继续”作废）；返回记录，fresh 表示新的一次。
    kind：login_required／verification_required／platform_risk。counted=False：反自动化警告、更新前留下的暂停，不算次数也不触发冷静期。"""
    now=time.time() if now is None else now;doc=current(db);fresh=not doc.get('open');cooling=None
    if fresh:doc={**doc,'open':True,'opened_at':now,'kind':kind,'counted':False,'low_speed_until':None,'closed_at':None}
    doc.update(id=PLATFORM,last_seen_at=now,resumed_at=None)
    if counted and not doc['counted']:
        previous=doc.get('at')
        # 只有新的一次才和上一次比；反自动化警告处理期间接着掉登录，仍是同一件事。
        if fresh and previous and now-previous<AGAIN_SECONDS:
            from .access import HARD_RISK_COOLDOWN_DAYS
            cooling=doc['cooldown_until']=_midnight(now,HARD_RISK_COOLDOWN_DAYS+1)
        doc.update(counted=True,at=now,kind=kind,previous_at=previous,count=doc.get('count',0)+1)
    doc.setdefault('count',0);db.put(KIND,PLATFORM,doc)
    if fresh:log('state',type='account_incident',step='opened',platform=PLATFORM,actor='system',reason=kind,counted=counted,count=doc['count'],previous_at=doc.get('previous_at') if counted else doc.get('at'),cooldown_until=cooling)
    return {**doc,'fresh':fresh}


def resumed(db,now=None):
    """管理员点了“继续”（任务已启动）。没有未结束的异常就什么都不做。"""
    doc=current(db)
    if not doc.get('open'):return None
    doc['resumed_at']=time.time() if now is None else now;db.put(KIND,PLATFORM,doc)
    log('state',type='account_incident',step='resumed',platform=PLATFORM,actor='admin',reason=doc.get('kind'),count=doc.get('count'))
    return doc


def close(db,started_at,*,now=None):
    """一轮收件正常做完（started_at：这一轮开始的时刻）。管理员恢复之后才开始的一轮，才算这次异常结束；从这时起低速到次日 24 点。"""
    now=time.time() if now is None else now;doc=current(db)
    if not doc.get('open') or not doc.get('resumed_at') or started_at<doc['resumed_at']:return None
    doc.update(open=False,closed_at=now,low_speed_until=_midnight(now,2));db.put(KIND,PLATFORM,doc)
    log('state',type='account_incident',step='closed',platform=PLATFORM,actor='executor',reason=doc.get('kind'),count=doc.get('count'),low_speed_until=doc['low_speed_until'])
    return doc


def limited(db,now=None)->bool:
    """现在按低速上限运行：异常还没结束（含恢复后的第一轮只读），或还在低速期内。"""
    doc=current(db)
    return bool(doc.get('open')) or (doc.get('low_speed_until') or 0)>(time.time() if now is None else now)


def cooldown_until(db)->float|None:return current(db).get('cooldown_until')


def waiting_for_admin(db)->bool:
    """异常还没处理、管理员还没点过“继续”。"""
    doc=current(db);return bool(doc.get('open')) and not doc.get('resumed_at')


def ever_logged_in(db)->bool:
    """这个环境的 BOSS 登录成功过：本机有过 BOSS 会话或已核实的发送，或已经记过账号异常。账号交接后等新账号首次登录时不算。
    从没登录过的新环境看到登录页不是账号异常。"""
    from .account_handover import waiting_login
    if waiting_login(db,PLATFORM):return False
    if current(db).get('at'):return True
    return any((p.get('conversation') or {}).get('chat_id') or p.get('handed_over_conversation') or any(m.get('status')=='sent' for m in p.get('outbox') or [])
               for case in db.list('case') if (case.get('platform') or PLATFORM)==PLATFORM for p in (case.get('candidates') or {}).values())
