"""平台日报（2026-12-07 管理员，设计 docs/superpowers/specs/2026-12-07-platform-daily-report-design.md）。

每个平台（BOSS、猎聘）每天一份：概览、程序错误与中断、业务漏斗、机器人特征分析（从平台风控角度，规则化计算）、需要处理的事。
执行时段结束后（READY_AT）生成当天的；停机错过的下次补生成，最多回补 BACKFILL_DAYS 天。
只读本地记录（结构化日志、任务状态历史、岗位审计与候选人记录、待办），不访问网站、不调用模型、不改业务状态。
对外发送（飞书）：报告里没有候选人姓名、称呼、联系方式、简历文件名与内容，只有数字、候选人编号与岗位名；错误只留异常类型与代码位置。
"""
from __future__ import annotations

import html
import json
import re
import statistics
import threading
import time
from fractions import Fraction
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

KIND = 'platform_report'
SETTINGS = 'platform_report_settings'
VERSION = 2  # 12-26：日报入库要用的固定代号、风险次数、暂停分类和待办类型
PLATFORMS = ('boss', 'liepin')
# Protect the checkpoint across the scheduler and workbench threads in one process.
_DELIVERY_LOCKS = {name: threading.Lock() for name in PLATFORMS}
LABELS = {'boss': 'BOSS', 'liepin': '猎聘'}
READY_AT = (20, 30)
BACKFILL_DAYS = 3
CHECK_INTERVAL = 600
SEND_RETRY_SECONDS = (600, 1800, 3600)

# 机器人特征的判定门槛（只用来给出提示，不自动改任何参数）。
INTERVAL_MECHANICAL_CV = 0.35      # 相邻操作间隔的变异系数低于它且中位数短：节奏过于均匀
INTERVAL_FAST_MEDIAN = 8.0          # 秒
BURST_PER_5MIN = 40                 # 5 分钟内的页面操作
READ_WITHOUT_REPLY_RATIO = 0.5      # 当天打开的会话里没有我方新消息的比例
IDLE_OPEN_REASONS = frozenset({'追聊到期', '资料或回执待核验'})   # 与 autopilot.IDLE_OPEN_REASONS 相同（日报不导入执行器）
REOPEN_ONE_CONVERSATION = 6         # 同一会话当天被打开的次数
GREETING_REPEAT = 20                # 同一句招呼语当天发出次数
CHASE_PEAK_HOUR = 5                 # 12-11：一个小时里的主动追聊条数（账号级上限猎聘 4、BOSS 3，超过说明节奏没生效）
CHASE_TEXT_REPEAT = 15              # 12-11：同一句主动追聊当天发出次数（当天猎聘同一句 38 次）
PATH_REPEAT_SHARE = 0.35            # 最常见的 6 步操作序列占比
VIEW_WITHOUT_CONTACT_RATIO = 0.8    # 看过资料却没开聊的比例


def _tz():
    from .daily_report import report_timezone
    return report_timezone()


def _day_bounds(day: date, tz):
    start = datetime.combine(day, datetime.min.time(), tz).timestamp()
    return start, start + 86400


def _clock(ts, tz):
    return datetime.fromtimestamp(ts, tz).strftime('%H:%M') if ts else '—'


def read_logs(root, day: date, category: str) -> list[dict]:
    path = Path(root) / 'logs' / f'{category}-{day.isoformat()}.jsonl'
    rows = []
    if not path.exists():return rows
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        try:rows.append(json.loads(line))
        except ValueError:continue
    return rows


class Attribution:
    """把日志行归到平台：事件的 mode（boss_*／liepin_*）、记录上的 platform、任务（成员的环境）、岗位（岗位的 platform）、运行（同一运行的其他行）。"""
    def __init__(self, db, cases, events):
        from .account_execution import BOSS_ENV
        self.tasks = {m['id']: ('liepin' if str(m.get('environment_id', BOSS_ENV)).startswith('liepin') else 'boss') for m in db.list('account_task')}
        self.cases = {c['id']: (c.get('platform') or 'boss') for c in cases}
        self.runs = {}
        for e in events:
            p = self._mode(e)
            if p and e.get('run_id'):self.runs.setdefault(e['run_id'], p)

    @staticmethod
    def _mode(entry):
        mode = str(entry.get('mode') or '')
        return 'liepin' if mode.startswith('liepin') else 'boss' if mode.startswith('boss') else None

    def of(self, entry):
        p = self._mode(entry)
        if p:return p
        if entry.get('platform') in PLATFORMS:return entry['platform']
        for key, table in (('task_id', self.tasks), ('case_id', self.cases), ('run_id', self.runs)):
            value = entry.get(key)
            if value in table:return table[value]
        task = str(entry.get('task_id') or '')
        if task.startswith('case:') and task[5:] in self.cases:return self.cases[task[5:]]
        return None


def _pct(part, whole):
    return round(100 * part / whole) if whole else 0


def _top_frame(entry):
    frames = entry.get('frames') or []
    if not frames:return '—'
    last = frames[-1]
    return f"{last.get('file')}:{last.get('function')}:{last.get('line')}"


def errors_section(errors, platform, attr):
    """程序错误：按异常类型与出错位置汇总（不带异常文字，避免带出页面内容）。"""
    groups = {}
    for e in errors:
        if not e.get('exception') or attr.of(e) != platform:continue
        key = (e['exception'], _top_frame(e))
        last = (e.get('frames') or [{}])[-1]
        g = groups.setdefault(key, {'exception': key[0], 'where': key[1], 'file': last.get('file') or '', 'function': last.get('function') or '', 'count': 0, 'first': e['at'], 'last': e['at'], 'stage': e.get('stage')})
        g['count'] += 1;g['first'] = min(g['first'], e['at']);g['last'] = max(g['last'], e['at'])
    return sorted(groups.values(), key=lambda g: -g['count'])


# 每项：固定代号（日报入库按它跨天认同一个问题，不改名）、名称、事件文字里的关键词。
SIGNALS = (
    ('browser_idle_closed', '浏览器在空闲时断开', ('执行浏览器在空闲时已关闭',)),
    ('browser_license', '浏览器授权未通过', ('CloakBrowser 授权未通过', '浏览器授权校验暂未通过')),
    ('unknown_popup', '看不懂的弹窗', ('未识别的弹窗',)),
    ('login', '登录失效', ('登录已失效', '需要重新登录')),
    ('risk_notice', '平台风险提示', ('风险提示',)),
    ('account_incident', 'BOSS 账号异常（登录失效、要求验证）', ('BOSS 账号异常：',)),
    ('verify_failed', '会话核验失败', ('恢复核验',)),
    ('action_budget', '页面操作额度用满', ('页面操作已达上限',)),
    ('navigate_budget', '整页跳转额度用满', ('整页跳转已达上限',)),
    ('executor_error', '执行器出错', ('执行器出错',)),
    ('auto_restart', '自动重启', ('系统已自动重启执行器',)),
)


def signals_section(events, platform, attr):
    counts = Counter()
    for e in events:
        if attr.of(e) != platform:continue
        message = str(e.get('message') or '')
        for code, _, marks in SIGNALS:
            if any(m in message for m in marks):counts[code] += 1
    return [{'code': code, 'name': name, 'count': counts[code]} for code, name, _ in SIGNALS if counts[code]]


SUBMIT_ALERT = 3  # 没有提交满这么多次、且比成功的多：报告里标出来
MISMATCH_LABEL = {'job': '职位对不上', 'greeting': '招呼语对不上', 'verify': '选好后复核不一致'}


def submit_section(states, platform, attr, submitted):
    """12-20 issue #42：点到“立即开聊”的首聊与停在弹窗里没提交的次数、原因（first_contact_refused 日志；没提交的一定没发出）。"""
    causes = Counter()
    for s in states:
        if s.get('type') != 'first_contact_refused' or (s.get('platform') or attr.of(s)) != platform:continue
        causes['备用招呼语对不上' if s.get('reason') == 'greeting_alternate_unavailable' else '没能完成选择（' + str(s.get('cause') or '原因未记录') + '）' if s.get('reason') == 'contact_not_submitted'
               else MISMATCH_LABEL.get(s.get('mismatch'), '弹窗与岗位记录对不上')] += 1
    return {'submitted': submitted, 'refused': sum(causes.values()), 'causes': dict(causes.most_common())}


def restarts_section(states, platform, attr):
    steps = Counter(s.get('step') for s in states if s.get('type') == 'auto_restart' and attr.of(s) == platform)
    service = sum(1 for s in states if s.get('type') == 'task_status' and s.get('reason') == 'service_restart' and attr.of(s) == platform)
    return {'service_restarts': service, 'auto_restart': dict(steps)}


def handovers_section(states, platform, db=None):
    """12-12 账号交接：当天本平台每次交接一行（来源 state 日志 account_handover：marked 带候选人数与清零的计数种类，rolled_back／aborted 标注结果）。
    未完成的原因读交接记录的 error（日志里不放错误原文）；读不到就用日志里失败的步骤。"""
    rows = {}
    for s in states:
        if s.get('type') != 'account_handover' or s.get('platform') != platform or not s.get('handover_id'):continue
        row = rows.setdefault(s['handover_id'], {'id': s['handover_id'], 'marked': None, 'at': None, 'candidates': 0, 'counters': [], 'outcome': None})
        step = s.get('step')
        if step == 'marked':row.update(marked=s.get('at'), at=row['at'] or s.get('at'), candidates=s.get('candidates') or 0, counters=list(s.get('counters') or []))
        elif step == 'rolled_back':row['at'] = row['at'] or s.get('at');row['outcome'] = ('rolled_back', None)
        elif step == 'aborted':
            try:rec = (db.get('account_handover', s['handover_id']) if db is not None else None) or {}
            except (FileNotFoundError, KeyError):rec = {}  # 交接记录读不到：用日志里失败的步骤，不让整份日报失败
            row['at'] = row['at'] or s.get('at');row['outcome'] = ('aborted', str(rec.get('error') or s.get('failed_step') or '')[:30])
    return [r for r in rows.values() if r['marked'] or r['outcome']]


def model_section(models):
    calls = [m for m in models if m.get('type') == 'harness_call']
    failed = [m for m in calls if m.get('finish_reason') == 'failed']
    elapsed = []
    for call in calls:
        ms = call.get('elapsed_ms')
        if type(ms) in (int, float) and 0 <= ms < float('inf'):
            elapsed.append(Fraction(ms))
    return {'calls': len(calls), 'failed': len(failed), 'timeouts': sum(1 for m in failed if 'Timeout' in str(m.get('error'))),
            'latency_samples': len(elapsed), 'slow_calls': sum(ms >= 30_000 for ms in elapsed),
            'total_seconds': round(sum(elapsed) / 1000) if elapsed else 0,
            'max_seconds': round(max(elapsed) / 1000) if elapsed else 0,
            'median_seconds': round(statistics.median(elapsed) / 1000) if elapsed else 0}


def latency_text(model, key, unit):
    value = model.get(key)
    if model.get('latency_samples') == 0 or type(value) is not int or value < 0:
        return '未采集'
    return f'{value} {unit}'


def validations_section(db, platform, attr, start, end):
    out = []
    for t in db.list('agent_test'):
        at = t.get('finished_at') or t.get('created_at') or 0
        if not start <= at < end or attr.tasks.get(t.get('task_id')) != platform:continue
        outcomes = (t.get('result') or {}).get('outcomes') or []
        failed = [o for o in outcomes if not o.get('passed')]
        out.append({'at': at, 'status': t.get('status'), 'scenarios': len(outcomes), 'failed': len(failed),
                    'causes': dict(Counter(o.get('error_type') or '校验未通过' for o in failed))})
    return sorted(out, key=lambda v: v['at'])


def _actions(events, platform, attr):
    return [e for e in events if attr.of(e) == platform and str(e.get('message') or '').startswith('浏览器操作')]


def behaviour_section(events, cases, platform, attr, start, end, tz, db=None):
    """机器人特征：节奏、行为模式、时间分布、平台信号。返回指标与触发的提示。"""
    from .task_policy import window_status_for
    acts = _actions(events, platform, attr)
    times = [e['at'] for e in acts]
    kinds = [str(e['message']).split('：', 1)[-1] for e in acts]
    gaps = [b - a for a, b in zip(times, times[1:]) if 0 < b - a < 300]
    median = statistics.median(gaps) if gaps else 0
    cv = (statistics.pstdev(gaps) / statistics.mean(gaps)) if len(gaps) > 5 and statistics.mean(gaps) else None
    per5 = Counter(int(t // 300) for t in times);per_hour = Counter(datetime.fromtimestamp(t, tz).hour for t in times)
    # 时段外的页面操作：岗位维护代办（12-06 起任何时候都可以；执行器在时段外等待时做，阶段是 outside_window，或单独的代办运行 *_errand）单独计，不算异常。
    late = [e for e in acts if not window_status_for(platform, {'enabled': False}, e['at'], trim=False)['allowed']]
    maintenance = [e for e in late if e.get('stage') == 'outside_window' or str(e.get('mode') or '').endswith('_errand')]
    outside = len(late) - len(maintenance)
    navigations = sum(1 for k in kinds if k == 'navigate')
    grams = Counter(tuple(kinds[i:i + 6]) for i in range(max(0, len(kinds) - 5)))
    path_share = (grams.most_common(1)[0][1] / sum(grams.values())) if grams and len(kinds) >= 30 else 0  # 最常见的 6 步序列在所有 6 步窗口里的占比
    rests = sum(1 for e in events if attr.of(e) == platform and '休息约' in str(e.get('message') or ''))
    active_minutes = len({int(t // 60) for t in times})
    # 行为模式：打开的会话里没有我方新消息的比例；看资料与开聊；同一句招呼语重复。
    pcases = [c for c in cases if (c.get('platform') or 'boss') == platform]
    visited, replied, viewed, contacted, greetings = set(), set(), 0, 0, Counter()
    chases, chase_texts = [], Counter()  # 12-11：主动追聊（decision.nudge）的时刻与原文
    idle = Counter()  # 只因“追聊到期”“资料或回执待核验”打开的次数；当天这条会话没发出任何消息的算没有结果的打开
    opens, open_reasons = Counter(), Counter()  # 12-09：同一会话当天打开几次、因为什么（12-08 现场：两个会话因“追聊到期”各 13 次，日报看不出来）
    for c in pcases:
        for a in __import__('cloakup.case_audit',fromlist=['x']).entries(c, db, kinds='conversation_visit', since=start, until=end):
            if (a.get('details') or {}).get('result') == 'verified':
                visited.add((c['id'], a.get('candidate_id')));opens[(c['id'], a.get('candidate_id'))] += 1
                open_reasons.update(str(t) for t in (a.get('details') or {}).get('triggers') or [])
                if (a.get('details') or {}).get('triggers') and set((a.get('details') or {}).get('triggers')) <= IDLE_OPEN_REASONS:idle[(c['id'], a.get('candidate_id'))] += 1
        for p in (c.get('candidates') or {}).values():
            if start <= (p.get('profile_reviewed_at') or 0) < end:viewed += 1
            for m in p.get('outbox') or []:
                at = m.get('claimed_at') or m.get('sent_at') or 0
                if not start <= at < end or m.get('status') not in ('sent', 'delivery_unknown'):continue
                replied.add((c['id'], p['id']))
                if m.get('intent') == 'first_contact':contacted += 1;greetings[m.get('text') or ''] += 1
                if (m.get('decision') or {}).get('nudge'):chases.append(at);chase_texts[m.get('text') or ''] += 1
    read_no_reply = len(visited - replied)
    metrics = {'page_actions': len(acts), 'navigations': navigations, 'active_minutes': active_minutes,
               'median_gap_seconds': round(median, 1), 'gap_cv': round(cv, 2) if cv is not None else None,
               'peak_per_5min': max(per5.values()) if per5 else 0, 'peak_hour': max(per_hour.items(), key=lambda kv: kv[1]) if per_hour else None,
               'outside_window_actions': outside, 'maintenance_outside_window': len(maintenance), 'rests': rests, 'path_repeat_share': round(path_share, 2),
               'conversations_opened': len(visited), 'opened_without_reply': read_no_reply,
               'conversation_opens': sum(opens.values()), 'max_opens_one_conversation': max(opens.values()) if opens else 0, 'open_reasons': dict(open_reasons.most_common(6)), 'idle_opens': sum(n for k, n in idle.items() if k not in replied),
               'first_action': _clock(times[0], tz) if times else None, 'last_action': _clock(times[-1], tz) if times else None,
               'profiles_viewed': viewed, 'first_contacts': contacted, 'same_greeting_max': max(greetings.values()) if greetings else 0,
               'chases': len(chases), 'chase_peak_hour': max((sum(1 for u in chases if t <= u < t + 3600) for t in chases), default=0),
               'same_chase_max': max(chase_texts.values()) if chase_texts else 0,
               'hours': {f'{h:02d}': n for h, n in sorted(per_hour.items())}}
    flags = []
    def flag(code, level, name, value, advice):flags.append({'code': code, 'level': level, 'name': name, 'value': value, 'advice': advice})
    if outside:flag('outside_window', 'high', '执行时段外有页面操作', f'{outside} 次', '核对是不是岗位维护代办；不是的话立即查原因')
    if cv is not None and cv < INTERVAL_MECHANICAL_CV and median < INTERVAL_FAST_MEDIAN:
        flag('uniform_gap', 'medium', '操作间隔过于均匀', f'中位数 {median:.1f} 秒，变异系数 {cv:.2f}', '加大 pacing 的随机范围')
    if metrics['peak_per_5min'] > BURST_PER_5MIN:flag('burst', 'medium', '短时操作过密', f"5 分钟最多 {metrics['peak_per_5min']} 次", '降低每小时页面操作上限或拉长单次停顿')
    if len(visited) >= 6 and read_no_reply / len(visited) > READ_WITHOUT_REPLY_RATIO:
        flag('read_no_reply', 'medium', '打开会话却没回复偏多（已读不回）', f'{read_no_reply}/{len(visited)}', '检查只读核对轮与重复打开的原因')
    if viewed >= 10 and contacted / viewed < 1 - VIEW_WITHOUT_CONTACT_RATIO:
        flag('view_no_contact', 'low', '看了资料大多没开聊', f'看 {viewed}、开聊 {contacted}', '收紧搜索条件，减少无效查看')
    if metrics['max_opens_one_conversation'] >= REOPEN_ONE_CONVERSATION:flag('reopen', 'medium', '同一会话反复打开', f"最多 {metrics['max_opens_one_conversation']} 次", '看打开原因分布，查是哪一类原因没有退避')
    if metrics['chase_peak_hour'] >= CHASE_PEAK_HOUR:flag('chase_burst', 'medium', '主动追聊集中发送', f"1 小时最多 {metrics['chase_peak_hour']} 条", '查账号级追聊节奏（followup.CHASE_LIMITS）为什么没拦住')
    if metrics['same_chase_max'] >= CHASE_TEXT_REPEAT:flag('chase_repeat', 'low', '同一句追聊重复', f"{metrics['same_chase_max']} 次", '追聊话术再加几句轮换')
    if metrics['same_greeting_max'] >= GREETING_REPEAT:flag('greeting_repeat', 'low', '同一句招呼语重复', f"{metrics['same_greeting_max']} 次", '准备两三句招呼语轮换')
    if path_share > PATH_REPEAT_SHARE:flag('path_repeat', 'low', '操作路径高度重复', f'{path_share:.0%}', '在可选步骤上加入随机顺序')
    if active_minutes > 100 and rests == 0:flag('no_rest', 'medium', '长时间运行没有休息', f'{active_minutes} 分钟', '核对定时休息是否生效')
    level = 'high' if any(f['level'] == 'high' for f in flags) else 'medium' if sum(f['level'] == 'medium' for f in flags) >= 1 else 'low'
    return {'metrics': metrics, 'flags': flags, 'level': level}


def funnel_section(cases, platform, start, end, db=None):
    from .daily_report import outcomes
    from .screening import stats
    pcases = [c for c in cases if (c.get('platform') or 'boss') == platform]
    _per_job, _latency, unanswered = outcomes(pcases, start, end, db)
    totals = Counter()
    for row in _per_job:
        for key in ('first_contacts', 'messages_sent', 'replies', 'resumes_archived', 'delivery_unknown'):totals[key] += row[key]
    screen = Counter();rejected_by = Counter();searches = 0;results = []
    for c in pcases:
        s = stats(c, start)
        screen['reviewed'] += s['reviewed'];screen['rejected'] += s['rejected']
        must = {str(v.get('id')): v.get('text') for v in (c.get('job_sourcing') or {}).get('must_haves') or []}
        for mid, n in s['by_item'].items():rejected_by[must.get(mid) or '已删除的条目'] += n
        for a in __import__('cloakup.case_audit',fromlist=['x']).entries(c, db, kinds='search_run', since=start, until=end):
            searches += 1;results.append((a.get('details') or {}).get('total') or 0)
    asks = Counter()
    for c in pcases:
        for p in (c.get('candidates') or {}).values():
            for a in [*(p.get('platform_actions') or []), *(p.get('handed_over_platform_actions') or [])]:  # 12-12：交接时挪开的旧申请当天照常计数
                if a.get('kind') == 'ask_resume' and start <= (a.get('at') or 0) < end:asks[a.get('status')] += 1
    return {'jobs': [r.get('job') for r in _per_job], 'totals': dict(totals), 'unanswered_replies': unanswered,
            'screening': dict(screen), 'rejected_by': dict(rejected_by.most_common()), 'searches': searches,
            'search_results_median': int(statistics.median(results)) if results else None, 'ask_resume': dict(asks)}


def pauses_section(db, platform, attr, start, end, now, events, tz):
    from .daily_report import _pauses
    rows = []
    for p in _pauses(db, start, end, events, now):
        if attr.tasks.get(p['task_id']) != platform:continue
        rows.append({'paused': _clock(p['paused_at'], tz), 'resumed': _clock(p['resumed_at'], tz) if p['resumed_at'] else '未恢复',
                     'minutes': p['minutes'], 'reason': p.get('reason') or '—', 'resumed_by': p.get('resumed_by') or '—', 'cause': p.get('cause')})
    return rows


def risks_section(states, platform, attr):
    """12-26 当天真正出现的平台风险提示、BOSS 账号异常（登录失效、要求验证）各几次：取状态日志，不按事件文字数（说明文字里也常带“风险提示”）。"""
    counts = Counter()
    for s in states:
        if s.get('type') == 'platform_risk_notice' and s.get('step') in ('paused', 'recorded') and s.get('level') != 'access':
            owner = attr.of(s) or next((attr.tasks[t] for t in s.get('task_ids') or [] if t in attr.tasks), None)
            if owner == platform:counts['risk_notice'] += 1
        elif s.get('type') == 'account_incident' and s.get('step') == 'opened' and s.get('platform') == platform and s.get('reason') != 'platform_risk':counts['account_incident'] += 1
    return dict(counts)


def todos_section(db, platform, attr, field='title'):
    counts = Counter()
    for a in db.list('attention'):
        if a.get('status') == 'resolved':continue
        if attr.of(a) == platform:counts[a.get(field) or a.get('kind')] += 1
    return dict(counts.most_common())


def build(db, cases, root, day: date, platform: str, *, now=None):
    tz = _tz();now = time.time() if now is None else now
    start, end = _day_bounds(day, tz)
    events = [e for e in read_logs(root, day, 'event') if start <= e.get('at', 0) < end]
    states = read_logs(root, day, 'state');errors = read_logs(root, day, 'error');models = read_logs(root, day, 'model')
    attr = Attribution(db, cases, events)
    behaviour = behaviour_section(events, cases, platform, attr, start, end, tz, db)
    report = {'id': f'{day.isoformat()}:{platform}', 'version': VERSION, 'day': day.isoformat(), 'platform': platform, 'label': LABELS[platform],
              'generated_at': now, 'complete': now >= end or datetime.fromtimestamp(now, tz) >= datetime.combine(day, datetime.min.time(), tz).replace(hour=READY_AT[0], minute=READY_AT[1]),
              'errors': errors_section(errors, platform, attr), 'signals': signals_section(events, platform, attr),
              'submit': submit_section(states, platform, attr, behaviour['metrics']['first_contacts']),
              'restarts': restarts_section(states, platform, attr), 'handovers': handovers_section(states, platform, db), 'pauses': pauses_section(db, platform, attr, start, end, now, events, tz),
              'validations': validations_section(db, platform, attr, start, end), 'model': model_section(models),
              'funnel': funnel_section(cases, platform, start, end, db), 'behaviour': behaviour, 'todos': todos_section(db, platform, attr),
              'todo_kinds': todos_section(db, platform, attr, 'kind'), 'risks': risks_section(states, platform, attr)}
    report['markdown'] = render_markdown(report)
    report['html'] = render_html(report['markdown'], f"{LABELS[platform]} 平台日报 {day.isoformat()}")
    return report


LEVEL_TEXT = {'low': '低', 'medium': '中', 'high': '高'}


def _handover_line(h):
    t = _clock(h['at'], _tz()) if h['at'] else '—'
    kind, why = h['outcome'] or (None, None)
    if not h['marked']:return f"- 账号交接（{t}）" + ('已回滚' if kind == 'rolled_back' else f"未完成：{why}")
    return f"- 账号交接：{t}，标记候选人 {h['candidates']} 位，清零 {'、'.join(h['counters']) or '—'}" + ('（已回滚）' if kind == 'rolled_back' else f"（未完成：{why}）" if kind else '')


def _submit_lines(s):
    if not s or not s['refused']:return []
    line = f"- 开聊提交：成功 {s['submitted']}，没有提交 {s['refused']}（" + '、'.join(f'{k} {n}' for k, n in s['causes'].items()) + '）；没提交的都没有发出消息'
    return [line] + (['- ⚠️ 多数开聊没有提交：看 state 日志里的 job_option_unresolved，核对岗位绑定的职位是否还在招、开聊弹窗是否改版'] if s['refused'] >= SUBMIT_ALERT and s['refused'] > s['submitted'] else [])


def render_markdown(r):
    m, b, f = r['behaviour']['metrics'], r['behaviour'], r['funnel']
    L = [f"# {r['label']} 平台日报 {r['day']}", '',
         f"**机器人特征风险：{LEVEL_TEXT[b['level']]}**　程序错误 {sum(e['count'] for e in r['errors'])} 次　暂停 {len(r['pauses'])} 次　首聊 {f['totals'].get('first_contacts', 0)}　回复 {f['totals'].get('messages_sent', 0)}　收到简历 {f['totals'].get('resumes_archived', 0)}", '',
         '## 一、程序错误与中断', '']
    if r['errors']:
        L += ['| 异常 | 次数 | 首次 | 末次 | 出错位置 | 阶段 |', '| --- | --- | --- | --- | --- | --- |']
        L += [f"| {e['exception']} | {e['count']} | {_clock(e['first'], _tz())} | {_clock(e['last'], _tz())} | {e['where']} | {e.get('stage') or '—'} |" for e in r['errors']]
    else:L.append('- 当天没有程序异常')
    L += ['', '### 暂停', '']
    L += [f"- {p['paused']} → {p['resumed']}（{p['minutes']} 分钟）：{p['reason']}，恢复：{p['resumed_by']}" for p in r['pauses']] or ['- 当天没有暂停']
    rs = r['restarts']
    L += ['', f"### 重启：服务重启 {rs['service_restarts']} 次；执行器自动重启 " + ('、'.join(f'{k} {v}' for k, v in rs['auto_restart'].items()) or '0'), '']
    L += ['### 账号交接', ''] + [_handover_line(h) for h in r['handovers']] if r.get('handovers') else []
    L += ['### 异常信号', ''] + ([f"- {s['name']}：{s['count']} 次" for s in r['signals']] or ['- 无'])
    mo = r['model']
    L += ['', f"### 模型网关（两个平台共用）：调用 {mo['calls']}，失败 {mo['failed']}（超时 {mo['timeouts']}），耗时中位 {latency_text(mo, 'median_seconds', '秒')}、最长 {latency_text(mo, 'max_seconds', '秒')}，累计耗时 {latency_text(mo, 'total_seconds', '秒')}，慢调用（≥30秒） {latency_text(mo, 'slow_calls', '次')}", '']
    L += ['### 隔离验收', ''] + ([f"- {_clock(v['at'], _tz())} {v['status']}：{v['scenarios'] - v['failed']}/{v['scenarios']} 通过" + (f"（失败原因：{'、'.join(f'{k} {n}' for k, n in v['causes'].items())}）" if v['failed'] else '') for v in r['validations']] or ['- 当天没有验收'])
    L += ['', '## 二、业务漏斗', '',
          f"- 岗位：{'、'.join(j for j in f['jobs'] if j) or '—'}",
          f"- 搜索 {f['searches']} 次" + (f"，结果人数中位 {f['search_results_median']}" if f['search_results_median'] is not None else ''),
          f"- 看资料 {f['screening'].get('reviewed', 0)}，初筛不符 {f['screening'].get('rejected', 0)}" + (('（' + '；'.join(f'{k} {n}' for k, n in f['rejected_by'].items()) + '）') if f['rejected_by'] else ''),
          f"- 首聊 {f['totals'].get('first_contacts', 0)}，其他消息 {f['totals'].get('messages_sent', 0)}，回执不明 {f['totals'].get('delivery_unknown', 0)}，日终未回来信 {f['unanswered_replies']}",
          *_submit_lines(r.get('submit')),
          "- 索要简历：" + ('、'.join(f'{k} {n}' for k, n in f['ask_resume'].items()) or '0') + f"；收到简历 {f['totals'].get('resumes_archived', 0)}", '',
          '## 三、机器人特征分析（平台风控视角）', '',
          f"- 页面操作 {m['page_actions']} 次，其中整页跳转 {m['navigations']} 次；有操作的分钟数 {m['active_minutes']}；定时休息 {m['rests']} 次",
          f"- 相邻操作间隔中位 {m['median_gap_seconds']} 秒，变异系数 {m['gap_cv'] if m['gap_cv'] is not None else '—'}；5 分钟内最多 {m['peak_per_5min']} 次；最忙的小时 " + (f"{m['peak_hour'][0]:02d} 点 {m['peak_hour'][1]} 次" if m['peak_hour'] else '—'),
          f"- 执行时段外的页面操作 {m['outside_window_actions']} 次（另有岗位维护 {m['maintenance_outside_window']} 次，时段外允许）",
          f"- 打开会话 {m['conversations_opened']} 个，其中没有我方新消息 {m['opened_without_reply']} 个；看资料 {m['profiles_viewed']}、开聊 {m['first_contacts']}；同一句招呼语最多重复 {m['same_greeting_max']} 次；最常见 6 步操作序列占比 {m['path_repeat_share']:.0%}",
          f"- 主动追聊 {m.get('chases', 0)} 条，1 小时内最多 {m.get('chase_peak_hour', 0)} 条，同一句最多重复 {m.get('same_chase_max', 0)} 次",
          f"- 会话共打开 {m['conversation_opens']} 次，同一会话最多 {m['max_opens_one_conversation']} 次，没有结果的打开 {m.get('idle_opens', 0)} 次；打开原因：" + ('、'.join(f'{k} {n}' for k, n in m['open_reasons'].items()) or '—'),
          f"- 第一次操作 {m['first_action'] or '—'}，最后一次操作 {m['last_action'] or '—'}",
          "- 每小时操作量：" + ('、'.join(f'{h} 点 {n}' for h, n in m['hours'].items()) or '—'), '']
    if b['flags']:
        L += ['| 等级 | 现象 | 当天数值 | 建议 |', '| --- | --- | --- | --- |']
        L += [f"| {LEVEL_TEXT[x['level']]} | {x['name']} | {x['value']} | {x['advice']} |" for x in b['flags']]
    else:L.append('- 没有触发任何机器人特征提示')
    L += ['', '## 四、需要处理的事', ''] + ([f'- {k}：{n} 条' for k, n in r['todos'].items()] or ['- 没有未关闭的待办'])
    L += ['', f"_生成于 {datetime.fromtimestamp(r['generated_at'], _tz()).strftime('%Y-%m-%d %H:%M')}；只读本地记录；不含候选人身份信息。_"]
    return '\n'.join(L) + '\n'


def render_html(markdown, title):
    """把本模块生成的 Markdown（标题、列表、表格、加粗、斜体）转成独立的 HTML 附件。"""
    out, table = [], []
    def inline(text):
        text = html.escape(text)
        text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
        return re.sub(r'(?<![\w*])_(.+?)_(?![\w*])', r'<em>\1</em>', text)
    def flush():
        if table:
            rows = [r for r in table if not re.fullmatch(r'\|(\s*-+\s*\|)+', r)]
            cells = [[c.strip() for c in r.strip('|').split('|')] for r in rows]
            out.append('<table><thead><tr>' + ''.join(f'<th>{inline(c)}</th>' for c in cells[0]) + '</tr></thead><tbody>' +
                       ''.join('<tr>' + ''.join(f'<td>{inline(c)}</td>' for c in row) + '</tr>' for row in cells[1:]) + '</tbody></table>')
            table.clear()
    in_list = False
    for line in markdown.splitlines():
        if line.startswith('|'):table.append(line);continue
        flush()
        if line.startswith('- '):
            if not in_list:out.append('<ul>');in_list = True
            out.append(f'<li>{inline(line[2:])}</li>');continue
        if in_list:out.append('</ul>');in_list = False
        level = len(line) - len(line.lstrip('#'))
        if level and line[level:level + 1] == ' ':out.append(f'<h{level}>{inline(line[level + 1:])}</h{level}>')
        elif line.strip():out.append(f'<p>{inline(line)}</p>')
    flush()
    if in_list:out.append('</ul>')
    style = ('body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;max-width:960px;margin:24px auto;padding:0 16px;color:#1f2329;line-height:1.6}'
             'table{border-collapse:collapse;width:100%;margin:8px 0}th,td{border:1px solid #dee0e3;padding:6px 8px;text-align:left;font-size:14px}th{background:#f5f6f7}')
    return f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>{html.escape(title)}</title><style>{style}</style></head><body>' + ''.join(out) + '</body></html>'


# ---------- 保存、补生成、发送 ----------

def settings(db):
    """收件人与是否自动发送（存本机库，不写进代码）。默认不发送：管理员看过样例后打开。"""
    try:doc = db.get(SETTINGS, 'default')
    except FileNotFoundError:doc = {}
    return {'enabled': bool(doc.get('enabled')), 'recipient': doc.get('recipient') or None, 'since': doc.get('since')}


def save_settings(db, body):
    cfg = settings(db)
    if 'recipient' in body:
        email = str(body.get('recipient') or '').strip()
        if email and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email):raise ValueError('收件邮箱格式不对')
        cfg['recipient'] = email or None
    if 'enabled' in body:
        # 只自动发送打开当天及以后的报告（回补的旧报告不一下子发一串；需要时在工作台手动发）。
        if bool(body['enabled']) and not cfg['enabled']:cfg['since'] = datetime.now(_tz()).date().isoformat()
        cfg['enabled'] = bool(body['enabled'])
    if cfg['enabled'] and not cfg['recipient']:raise ValueError('打开自动发送前请先设置收件邮箱')
    db.put(SETTINGS, 'default', {'id': 'default', **cfg})
    return cfg


def _write(root, report):
    folder = Path(root) / 'reports';folder.mkdir(parents=True, exist_ok=True)
    stem = f"{report['day']}-{report['platform']}"
    for ext in ('md', 'html'):
        tmp = folder / f'{stem}.{ext}.tmp';tmp.write_text(report['markdown' if ext == 'md' else 'html'], encoding='utf-8');tmp.replace(folder / f'{stem}.{ext}')


def generate(manager, day: date, platform: str, *, now=None):
    report = build(manager.db, manager.cases.list(), manager.root, day, platform, now=now)
    with _DELIVERY_LOCKS[platform]:
        try:prior = manager.db.get(KIND, report['id'])
        except FileNotFoundError:prior = {}
        report['delivery'] = prior.get('delivery')
        # 12-26 日报上传：记下当天跑的代码。之后重算、补传都沿用；事后才生成、不知道当天代码的就写不知道，免得没跑过修复的日子被算成验证过。
        from .ops_report import CODE_ROOT, code_version
        today = datetime.fromtimestamp(report['generated_at'], _tz()).date()
        report['code'] = prior['code'] if prior.get('code') and (prior.get('complete') or day < today) else code_version(CODE_ROOT) if day == today else {'commit': None, 'recent': []}
        manager.db.put(KIND, report['id'], report);_write(manager.root, report)
    return report


def _due_days(now, tz):
    local = datetime.fromtimestamp(now, tz)
    today = local.date()
    last = today if (local.hour, local.minute) >= READY_AT else today - timedelta(days=1)
    return [last - timedelta(days=i) for i in range(BACKFILL_DAYS - 1, -1, -1)]


def summary_text(report):
    b, f = report['behaviour'], report['funnel']
    flags = '；'.join(x['name'] + '（' + x['value'] + '）' for x in b['flags'][:4]) or '无'
    return (f"{report['label']} 平台日报 {report['day']}\n机器人特征风险：{LEVEL_TEXT[b['level']]}；提示：{flags}\n"
            f"程序错误 {sum(e['count'] for e in report['errors'])} 次，暂停 {len(report['pauses'])} 次\n"
            f"首聊 {f['totals'].get('first_contacts', 0)}，回复 {f['totals'].get('messages_sent', 0)}，收到简历 {f['totals'].get('resumes_archived', 0)}，回执不明 {f['totals'].get('delivery_unknown') or 0}\n完整报告见附件。")


def deliver(manager, report, *, client=None, now=None, manual=False, verified=False):
    """人工发送也在锁内复核状态；结果不明须核对回执后显式确认。"""
    requested = report.get('delivery')
    with _DELIVERY_LOCKS[report['platform']]:
        try:
            report = manager.db.get(KIND, report['id'])
        except FileNotFoundError:
            pass
        if manual and requested != report.get('delivery'):
            raise ValueError('投递状态已变化，请刷新并核对回执')
        return _deliver(manager, report, client=client, now=now, manual=manual, verified=verified)


def _deliver(manager, report, *, client, now, manual, verified):
    import hashlib
    from .task_notifications import DeliveryError, FeishuClient
    now = time.time() if now is None else now;cfg = settings(manager.db)
    ident = report['id']

    def save(progress):
        try:
            fresh = manager.db.get(KIND, ident)
        except FileNotFoundError:
            fresh = None
        manager.db.put(KIND, ident, {**(fresh or report), 'delivery': dict(progress)})

    def before_send(part):
        # A crash after the external write may lose the acknowledgement.
        # Leave an actionable failure rather than automatically replaying it.
        save({**record, 'status': 'failed', 'uncertain_part': part,
              'error': '发送结果未确认，请人工核对飞书回执'})

    prior = report.get('delivery') or {}
    if not cfg['recipient']:
        raise ValueError('请先设置收件邮箱')
    legacy = bool(prior) and prior.get('delivery_version') != 2
    changed = bool(prior) and prior.get('recipient') != cfg['recipient']
    if manual:
        if (legacy or changed or prior.get('uncertain_part') or prior.get('status') == 'sent') and verified is not True:
            raise ValueError('请核对收件人与飞书回执，确认需要重发后提交 verified=true')
        if prior.get('status') == 'sent' or changed:
            prior = {}
    else:
        if prior.get('status') in ('sent', 'failed'):
            return prior
        # Legacy retries may have sent the text with an older UUID before failing.
        if legacy or changed or prior.get('uncertain_part'):
            stopped = {**prior, 'status': 'failed', 'next_at': None,
                       'error': '旧版投递状态、收件人变更或回执未确认，请人工核对后重新发送'}
            save(stopped)
            return stopped
        if (prior.get('next_at') or 0) > now:
            return prior
    attempts = 1 if manual else prior.get('attempts', 0) + 1
    record = {'delivery_version': 2, 'status': 'pending', 'attempts': attempts, 'recipient': cfg['recipient'], 'at': now}
    if prior.get('recipient') == cfg['recipient'] and prior.get('text_id'):
        record['text_id'] = prior['text_id']
    try:
        client = client or getattr(manager, '_report_client', None) or FeishuClient();manager._report_client = client
        def stable(part):
            return hashlib.sha256(f"{report['id']}:{cfg['recipient']}:{part}".encode()).hexdigest()[:32]
        key = client.upload({'extension': 'html', 'filename': f"{report['label']}平台日报-{report['day']}.html"}, report['html'].encode('utf-8'))
        first = record.get('text_id')
        if not first:
            before_send('text')
            first = client.send(cfg['recipient'], 'email', 'text', {'text': summary_text(report)}, stable('text'))
        record['text_id'] = first
        before_send('file')
        second = client.send(cfg['recipient'], 'email', 'file', {'file_key': key}, stable('file'))
        record.update(status='sent', message_ids=[first, second])
    except DeliveryError as exc:
        if exc.ambiguous:
            record['uncertain_part'] = 'file' if record.get('text_id') else 'text'
        final = exc.ambiguous or exc.rejected or not exc.retryable or record['attempts'] > len(SEND_RETRY_SECONDS)
        record.update(status='failed' if final else 'retrying', error='发送结果未确认，请人工核对飞书回执' if exc.ambiguous else '飞书投递失败，请检查接收人和应用权限',
                      next_at=None if final else now + SEND_RETRY_SECONDS[record['attempts'] - 1])
    save(record)
    from .logbook import log
    log('state', type='platform_report', step='delivery', report_id=report['id'], status=record['status'], attempts=record['attempts'], actor='system', reason=record.get('error') or 'sent')
    return record


def ensure(manager, *, now=None, client=None):
    """生成到期还没有（或版本旧了）的平台日报；打开自动发送时发出还没发、或到了重试时间的。返回本次生成与发送的报告标识。"""
    now = time.time() if now is None else now;tz = _tz();cfg = settings(manager.db);done = []
    for day in _due_days(now, tz):
        for platform in PLATFORMS:
            ident = f'{day.isoformat()}:{platform}'
            try:prior = manager.db.get(KIND, ident)
            except FileNotFoundError:prior = None
            # 12-26：20:30 定稿后还可能有风险提示、时段外操作；过了零点再按全天数据重算一次（飞书已发的不重发）。
            partial = prior and prior.get('generated_at', 0) < _day_bounds(day, tz)[1] <= now
            if not prior or not prior.get('complete') or partial or prior.get('version') != VERSION:prior = generate(manager, day, platform, now=now);done.append(ident)
            delivery = prior.get('delivery') or {}
            if cfg['enabled'] and cfg['recipient'] and day.isoformat() >= (cfg.get('since') or '') and delivery.get('status') != 'sent' and delivery.get('status') != 'failed' and (delivery.get('next_at') or 0) <= now:
                result = deliver(manager, prior, client=client, now=now)
                if result['status'] == 'sent':done.append(ident + ':sent')
    return done


def listing(db):
    rows = []
    for r in db.list(KIND):
        rows.append({'id': r['id'], 'day': r['day'], 'platform': r['platform'], 'label': r['label'], 'level': r['behaviour']['level'],
                     'errors': sum(e['count'] for e in r['errors']), 'pauses': len(r['pauses']), 'delivery': (r.get('delivery') or {}).get('status')})
    return sorted(rows, key=lambda r: (r['day'], r['platform']), reverse=True)
