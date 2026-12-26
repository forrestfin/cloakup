"""12-26 管理员：把每天的平台日报上传到指定的私有仓库，由仓库归并成问题单（设计 docs/superpowers/specs/2026-12-26-ops-report-loop-design.md）。
只送白名单里的数字、时间、固定代号、岗位名和代码位置；上传前再查一遍有没有候选人信息。只读本地记录，不影响寻访。"""
import os
import re
import statistics
import subprocess
from pathlib import Path

from . import platform_report

SCHEMA = 1
RUN_DAY_ACTIONS = 30  # 页面操作满这么多次才算一个运行日
SIGNAL_MIN = 3  # 一般信号当天满这么多次才列成问题
COMPARED = ('page_actions', 'first_contacts', 'max_opens_one_conversation', 'peak_per_5min')
CAUSES = {'admin', 'selection', 'task_error', 'platform_risk', 'service_restart'}
RISK_SIGNALS = ('risk_notice', 'account_incident')  # 这两种只认状态日志（platform_report 的 risks），不按事件文字数
LEVELS = {'low': '低', 'medium': '中', 'high': '高'}


def code_version(root) -> dict:
    """本机代码的提交号和最近 200 个提交（短号）：归并时据此判断修复有没有上线。容器里没有 git，由启动脚本用环境变量传入。"""
    recent = [c for c in os.environ.get('CLOAKUP_CODE_COMMITS', '').split(',') if re.fullmatch(r'[0-9a-f]{7,40}', c)]
    if not recent:
        try:
            out = subprocess.run(['git', 'log', '-200', '--format=%h'], cwd=str(root), capture_output=True, text=True, timeout=10)
            recent = [c for c in out.stdout.split() if re.fullmatch(r'[0-9a-f]{7,40}', c)] if out.returncode == 0 else []
        except (OSError, subprocess.SubprocessError):recent = []
    return {'commit': recent[0] if recent else None, 'recent': recent[:200]}


def _members(db, platform, now):
    """该平台没停止的任务在 now 那一刻的状态：[(成员, 状态, 最后一条历史)]。补交旧日报时看的是当天，不是现在。"""
    from .account_execution import BOSS_ENV
    rows = []
    for m in db.list('account_task'):
        if str(m.get('environment_id', BOSS_ENV)).split(':', 1)[0] != platform:continue
        history = m.get('history') or [];past = [h for h in history if (h.get('at') or 0) <= now]
        if history and not past:continue
        last = past[-1] if past else {}
        status = last.get('status') or m.get('status')
        if status in ('running', 'paused'):rows.append((m, status, last))
    return rows


def platform_state(db, platform: str, now: float):
    rows = _members(db, platform, now)
    if not rows:return None
    if any(status == 'running' for _, status, _ in rows):return 'expected'
    from .access import cooldown_end
    if cooldown_end(db, now, platform=platform):return 'cooldown'
    lasts = [last for _, _, last in rows]
    if any(h.get('reason') == 'manual_stop' for h in lasts):return 'manual_stop'
    return 'system_paused' if any(h.get('actor') != 'admin' for h in lasts) else 'admin_paused'


def _numbers(value):
    """只留数字（含按代号或小时分的数字表）；文字一律去掉。"""
    return {str(k): v for k, v in (value or {}).items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def _problems(report, machine, state, whole_day):
    platform = report['platform'];found = {}
    def add(key, priority, count):
        item = found.setdefault(key, {'key': key, 'priority': priority, 'count': 0});item['count'] += count
    for kind in RISK_SIGNALS:
        if (report.get('risks') or {}).get(kind):add(f'risk:{platform}:{kind}', 'top', report['risks'][kind])
    if state == 'expected' and whole_day and not report['behaviour']['metrics'].get('page_actions'):add(f'idle:{machine}:{platform}', 'top', 1)
    for f in report['behaviour']['flags']:
        if f.get('code'):add(f"behaviour:{platform}:{f['code']}", 'top' if f['level'] == 'high' else 'normal', 1)
    for e in report['errors']:add(f"error:{e['exception']}:{e.get('file') or '-'}:{e.get('function') or '-'}", 'normal', e['count'])
    for s in report['signals']:
        if s.get('code') and s['code'] not in RISK_SIGNALS and s['count'] >= SIGNAL_MIN:add(f"signal:{platform}:{s['code']}", 'normal', s['count'])
    return list(found.values())


def _compared(metrics, history):
    days = [r['behaviour']['metrics'] for r in history if (r['behaviour']['metrics'].get('page_actions') or 0) >= RUN_DAY_ACTIONS][:7]
    return {k: {'today': metrics.get(k), 'median7': statistics.median([d.get(k) or 0 for d in days]) if len(days) >= 3 else None} for k in COMPARED}


def payload(report, *, machine, state, version, history, late=False, whole_day=True) -> dict:
    """可以上传的数据：逐项从日报里取，不认识的一律不带。history 从新到旧。"""
    m, f = report['behaviour']['metrics'], report['funnel'];submit = report.get('submit') or {}
    metrics = {**_numbers(m), 'hours': _numbers(m.get('hours')), **{k: m[k] for k in ('first_action', 'last_action') if re.fullmatch(r'\d\d:\d\d', str(m.get(k) or ''))}}
    return {'schema': SCHEMA, 'machine': machine, 'platform': report['platform'], 'day': report['day'], 'generated_at': report['generated_at'], 'late': bool(late), 'state': state,
            'code': {'commit': version['commit'], 'recent': list(version['recent'])}, 'metrics': metrics, 'level': report['behaviour']['level'], 'jobs': [j for j in f.get('jobs') or [] if j],
            'counts': {'errors': sum(e['count'] for e in report['errors']), 'pauses': len(report['pauses']), 'validations': len(report['validations']),
                       'validations_failed': sum(1 for v in report['validations'] if v.get('failed')), 'handovers': len(report.get('handovers') or []), 'todos': _numbers(report.get('todo_kinds'))},
            'funnel': {**_numbers(f), 'totals': _numbers(f.get('totals')), 'screening': _numbers(f.get('screening')), 'ask_resume': _numbers(f.get('ask_resume')),
                       'rejected_by': sorted((f.get('rejected_by') or {}).values(), reverse=True), 'submit': {k: submit.get(k) or 0 for k in ('submitted', 'refused')}},
            'model': _numbers(report['model']), 'restarts': {'service': report['restarts'].get('service_restarts') or 0, 'auto': _numbers(report['restarts'].get('auto_restart'))},
            'pauses': [{'minutes': p['minutes'], 'cause': p.get('cause') if p.get('cause') in CAUSES else 'other', 'resumed_by': p.get('resumed_by') if p.get('resumed_by') in ('admin', 'system') else None} for p in report['pauses']],
            'problems': _problems(report, machine, state, whole_day), 'compared': _compared(m, history)}


PATTERNS = (('email', re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+')), ('phone', re.compile(r'(?<!\d)(?:\+?86[- ]?)?1[3-9]\d(?:[ -]?\d{4}){2}(?!\d)')),
            ('conversation', re.compile(r'(?<!\d)\d{6,}-\d+(?!\d)')), ('feishu', re.compile(r'\b(?:oc|ou|on|om|cli)_[0-9A-Za-z]{10,}')))


def candidate_names(cases) -> set[str]:
    """本机全部候选人的姓名、平台称呼：上传内容里一个都不能有。"""
    names = {str((p.get('profile') or {}).get(k) or '').strip() for c in cases for p in (c.get('candidates') or {}).values() for k in ('display_name', 'platform_label', 'name')}
    return {n for n in names if len(n) >= 2}


def _strings(value, path=''):
    if isinstance(value, str):yield path, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield f'{path}.{k}#key'.lstrip('.'), str(k)
            yield from _strings(v, f'{path}.{k}'.lstrip('.'))
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):yield from _strings(v, f'{path}[{i}]')


def violations(data: dict, names) -> list[tuple[str, str]]:
    """上传前的最后一道检查：返回（种类，字段位置），不带命中的原文。英文名按整词比，而且只查岗位名，免得撞上代码里的单词。"""
    found = [];chinese = [n for n in names if not n.isascii()];latin = [re.compile(r'(?<![0-9A-Za-z])' + re.escape(n) + r'(?![0-9A-Za-z])') for n in names if n.isascii()]
    for path, text in _strings(data):
        kind = next((k for k, p in PATTERNS if p.search(text)), None)
        if not kind and (any(n in text for n in chinese) or (path.startswith('jobs[') and any(p.search(text) for p in latin))):kind = 'candidate'
        if kind:found.append((kind, re.sub(r'\.[^.\[\]]*#key$', '.*', path)))
    return found


def render(d: dict) -> str:
    """给人看的一页：只用上传数据本身，不读原日报。"""
    show = lambda v:'—' if v is None else str(v)
    listed = lambda x:'、'.join(f'{k} {n}' for k, n in x.items()) or '0'
    m, f = d['metrics'], d['funnel']
    L = [f"# {d['machine']} · {d['platform']} · {d['day']}", '', f"机器人特征风险：**{LEVELS.get(d['level'], d['level'])}**；任务状态 {d['state']}；代码 {show(d['code']['commit'])}" + ('；补交' if d['late'] else ''), '',
         '## 问题', '', *([f"- {'【优先】' if p['priority'] == 'top' else ''}`{p['key']}`：{p['count']} 次" for p in d['problems']] or ['- 没有']), '',
         '## 与前 7 个运行日的中位数比', '', '| 指标 | 当天 | 中位数 |', '| --- | --- | --- |', *[f"| {k} | {show(v['today'])} | {show(v['median7'])} |" for k, v in d['compared'].items()], '',
         '## 运行', '', f"- 岗位：{'、'.join(d['jobs']) or '—'}", f"- 页面操作 {m.get('page_actions', 0)}，整页跳转 {m.get('navigations', 0)}，定时休息 {m.get('rests', 0)} 次，时段外操作 {m.get('outside_window_actions', 0)}",
         f"- 首聊 {f['totals'].get('first_contacts', 0)}，其他消息 {f['totals'].get('messages_sent', 0)}，回执不明 {f['totals'].get('delivery_unknown', 0)}，收到简历 {f['totals'].get('resumes_archived', 0)}",
         f"- 程序错误 {d['counts']['errors']} 次；服务重启 {d['restarts']['service']} 次；执行器自动重启 {listed(d['restarts']['auto'])}；模型调用 {d['model'].get('calls', 0)}，失败 {d['model'].get('failed', 0)}",
         f"- 暂停 {len(d['pauses'])} 次" + (('（' + '；'.join(f"{p['cause']} {p['minutes']} 分钟" for p in d['pauses']) + '）') if d['pauses'] else ''), f"- 未处理待办：{listed(d['counts']['todos'])}"]
    return '\n'.join(L) + '\n'
