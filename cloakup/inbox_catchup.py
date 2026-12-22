"""中断后的收件补读（12-20 现场，issue #39；2026-12-22 管理员确认）。

工作台停机、暂停、隔夜之后，期间到的新来信常被后来的会话挤出沟通列表第一屏：已接手的会话有各自的滚动查找，还没接手的新会话没有，
于是没人看到、也没有待办。这里按平台存一份记录（数据库 KIND，编号为平台名）：
- last：每个岗位上次做完正常收件的时刻；隔了 GAP_SECONDS 以上，下一轮正常收件多往下读几屏（PAGES），每次中断只做一次。
- chats：看到过、但还没接手的新会话（猎聘“新招呼”里读到而第一屏没有的；往下读时读到的），每轮最多滚出 PER_ROUND 条，
  每条每天最多找 TRIES 次、一共 TOTAL_TRIES 次；找过 TRIES 次仍没接手、或点开后认不出岗位的记 stuck_at，由 attention 生成待办 inbox_missed。
只存会话标识、时间和次数，不存称呼和文字；会话标识不进待办、不进模型。打开、核验、回复照旧走 autopilot 的收件循环。"""
from __future__ import annotations

import re
import time

from .autonomy import day_key

KIND = 'inbox_catchup'
GAP_SECONDS = 3600     # 距上次正常收件超过这么久算中断；None 关闭
PAGES = 4              # 每次中断每个平台最多往下多读几屏（只能调小）
GREETING_PAGES = 2     # 其中猎聘“新招呼”标签里最多几屏
REUSE_SECONDS = 900    # 往下读到的行给同一平台其他岗位用多久，不各读一遍
PER_ROUND = 5          # 每轮最多滚出几条
TRIES = 2              # 同一条当天最多找几次
TOTAL_TRIES = 6        # 同一条一共最多找几次
KEEP_SECONDS = 7 * 86400  # 超过 7 天的来信不补（与“近一周没有沟通不再扫描”同一口径）


def clock(): return time.time()


def load(db, platform):
    try: doc = db.get(KIND, platform)
    except FileNotFoundError: doc = {}
    return {'platform': platform, **doc, 'last': dict(doc.get('last') or {}), 'chats': {k: dict(v) for k, v in (doc.get('chats') or {}).items()}}


def _save(db, doc, before):
    if doc != before: db.put(KIND, doc['platform'], doc)


def due(db, platform, case_id):
    """这个岗位距上次正常收件是不是中断过（没有记录也算：第一次用上时补读一次）。"""
    if GAP_SECONDS is None or db is None: return False
    return clock() - (load(db, platform)['last'].get(case_id) or 0) > GAP_SECONDS


def finish(db, platform, case_id, *, caught_up=False):
    """正常收件做完一轮。caught_up：这一轮做过中断补读，记下中断时段给待办用。"""
    before = load(db, platform); doc = load(db, platform); now = clock()
    if caught_up: doc['gap'] = {'from': doc['last'].get(case_id), 'to': now}
    doc['last'][case_id] = now
    _save(db, doc, before)


def row_time(row):
    """列表行上显示的时间（有单独的时间就用它，否则取整行恰好是时间写法的第一行）；读不出返回 None。"""
    from .liepin_contact import shown_time
    for text in [str(row.get('time') or '').strip(), *(line.strip() for line in re.split(r'[\n\t]+', str(row.get('text') or ''))[:4])]:
        found = shown_time(text, clock()) if text else None
        if found: return found[0]
    return None


def note_seen(db, platform, found, case_id=None):
    """记下看到的、还没接手的新会话 found：[{'chat_id', 'at'}]；at 是行上的时间，读不出为 None。超过 7 天的不记；一周没再看到的清掉。"""
    before = load(db, platform); doc = load(db, platform); now = clock(); chats = doc['chats']
    for item in found:
        at = item.get('at')
        if at and now - at > KEEP_SECONDS: chats.pop(item['chat_id'], None); continue
        entry = chats.setdefault(item['chat_id'], {'at': at or now, 'first_at': now, 'case_id': case_id})
        if now - (entry.get('seen_at') or 0) > 86400 / 2: entry['seen_at'] = now  # 半天更新一次，不每轮重写
    for chat_id in [k for k, v in chats.items() if now - (v.get('seen_at') or 0) > KEEP_SECONDS]: del chats[chat_id]
    _save(db, doc, before)


def wanted(db, platform, case_id, allowed):
    """这个岗位本轮要滚出来的新会话，来得早的在前，最多 PER_ROUND 条。allowed(chat_id)：导入闸等是否允许再为本岗位打开。"""
    now = clock(); today = day_key(now); out = []
    for chat_id, e in sorted(load(db, platform)['chats'].items(), key=lambda kv: kv[1].get('at') or 0):
        if e.get('case_id') not in (None, case_id) or (e.get('total') or 0) >= TOTAL_TRIES or now - (e.get('at') or 0) > KEEP_SECONDS: continue
        if e.get('day') == today and (e.get('tries') or 0) >= TRIES: continue
        if allowed(chat_id): out.append(chat_id)
        if len(out) >= PER_ROUND: break
    return out


def note_tried(db, platform, chat_ids, round_token=None):
    """为它们滚过一次列表：不管找没找到都计一次（接手成功的随后由 review 清掉）。同一轮里各岗位共用一次滚动，round_token 相同只计一次。"""
    before = load(db, platform); doc = load(db, platform); today = day_key(clock())
    for chat_id in chat_ids:
        e = doc['chats'].get(chat_id)
        if not e or round_token and e.get('round') == round_token: continue
        e.update(tries=(e.get('tries') or 0) + 1 if e.get('day') == today else 1, day=today, total=(e.get('total') or 0) + 1, round=round_token)
    _save(db, doc, before)


def review(db, platform, outcome):
    """收件做完一轮后逐条过一遍。outcome(chat_id)：'taken' 已接手，清掉；'other_job' 认出是别的职位，不用人看；'unreadable' 点开过、认不出岗位，记 stuck_at；None 还没着落，找过 TRIES 次的记 stuck_at。
    stuck_latest 是待办编号用的时刻，只往后走，全部有着落才清掉：接手其中一条不会让管理员已关掉的旧待办重新打开。"""
    before = load(db, platform); doc = load(db, platform); chats = doc['chats']
    for chat_id in list(chats):
        result = outcome(chat_id); e = chats[chat_id]
        if result == 'taken': del chats[chat_id]
        elif result == 'other_job': e.pop('stuck_at', None)
        # 每天只轮到找一次的按总次数算；页面操作一直不够、满一天都没轮到找的也要人看。
        elif result == 'unreadable' or (e.get('total') or 0) >= TRIES or clock() - (e.get('first_at') or clock()) > 86400: e.setdefault('stuck_at', clock())
    times = [e['stuck_at'] for e in chats.values() if e.get('stuck_at')]
    if times: doc['stuck_latest'] = max(doc.get('stuck_latest') or 0, *times)
    else: doc.pop('stuck_latest', None)
    _save(db, doc, before)


def stuck(db, platform):
    """待办用：没能接手的新会话（条数、待办编号用的时刻、中断时段）；没有或都超过 7 天返回 None。"""
    doc = load(db, platform); now = clock()
    count = sum(1 for e in doc['chats'].values() if e.get('stuck_at') and now - (e.get('at') or 0) <= KEEP_SECONDS)
    return {'count': count, 'latest': doc.get('stuck_latest') or 0, 'gap': doc.get('gap') or {}} if count else None


async def read_further(P, session, db, case_id, rows):
    """中断后第一轮正常收件：往下多读几屏，返回（读到的新行，是否做完）。同一平台其他岗位 REUSE_SECONDS 内直接用，不再滚。"""
    kept = getattr(session, '_inbox_catch_up', None)
    if not kept or kept['platform'] != P.platform or clock() - kept['at'] > REUSE_SECONDS:
        extra, complete, used = await P.chat.read_further(session, rows, PAGES)
        from .logbook import log
        log('state', type='inbox_catch_up', platform=P.platform, case_id=case_id, actor='executor', reason='gap', pages=used, rows=len(extra), complete=complete)
        kept = {'platform': P.platform, 'at': clock(), 'rows': extra}
        if complete:
            try: session._inbox_catch_up = kept
            except AttributeError: pass
        else: return extra, False
    seen = {r['chat_id'] for r in rows}
    return [dict(r) for r in kept['rows'] if r['chat_id'] not in seen], True


def reusable(P, session):
    kept = getattr(session, '_inbox_catch_up', None)
    return bool(kept and kept['platform'] == P.platform and clock() - kept['at'] <= REUSE_SECONDS)
