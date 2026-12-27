"""12-26 管理员：把每天的平台日报上传到指定的私有仓库，由仓库归并成问题单（设计 docs/superpowers/specs/2026-12-26-ops-report-loop-design.md）。
只送白名单里的数字、时间、固定代号、岗位名和代码位置；上传前再查一遍有没有候选人信息。只读本地记录，不影响寻访。"""
import base64
import hashlib
import json
import os
import re
import statistics
import subprocess
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from urllib import error, request

from . import platform_report
from .task_notifications import NoRedirect

SCHEMA = 1
RUN_DAY_ACTIONS = 30  # 页面操作满这么多次才算一个运行日
SIGNAL_MIN = 3  # 一般信号当天满这么多次才列成问题
COMPARED = {'page_actions': '页面操作', 'first_contacts': '首聊', 'max_opens_one_conversation': '同一会话最多打开', 'peak_per_5min': '5 分钟内最多操作'}
CAUSES = {'admin': '管理员暂停', 'selection': '会话核验', 'task_error': '执行出错', 'platform_risk': '平台风险', 'service_restart': '服务重启', 'other': '其他'}
STATES = {'expected': '应运行', 'admin_paused': '管理员暂停', 'cooldown': '风控冷静期', 'manual_stop': '人工停机', 'system_paused': '系统暂停'}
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
    out = {}
    for k in COMPARED:
        vals = [d[k] for d in days if k in d and d[k] is not None]
        out[k] = {'today': metrics.get(k), 'median7': statistics.median(vals) if len(vals) >= 3 else None}
    return out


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
    kinds = len({item['key'] for item in d['problems']})
    total = sum(item['count'] for item in d['problems'])
    L = [f"# {d['machine']} · {d['platform']} · {d['day']}", '', f"机器人特征风险：**{LEVELS.get(d['level'], d['level'])}**；任务状态 {STATES.get(d['state'], d['state'])}；代码 {show(d['code']['commit'])}" + ('；补交' if d['late'] else ''), '',
         '## 问题', '', f'问题概览：{kinds} 类，共 {total} 次', '', *([f"- {'【优先】' if p['priority'] == 'top' else ''}`{p['key']}`：{p['count']} 次" for p in d['problems']] or ['- 没有']), '',
         '## 与前 7 个运行日的中位数比', '', '| 指标 | 当天 | 中位数 |', '| --- | --- | --- |', *[f"| {COMPARED[k]} | {show(v['today'])} | {show(v['median7'])} |" for k, v in d['compared'].items()], '',
         '## 运行', '', f"- 岗位：{'、'.join(d['jobs']) or '—'}", f"- 页面操作 {m.get('page_actions', 0)}，整页跳转 {m.get('navigations', 0)}，定时休息 {m.get('rests', 0)} 次，时段外操作 {m.get('outside_window_actions', 0)}",
         f"- 首聊 {f['totals'].get('first_contacts', 0)}，其他消息 {f['totals'].get('messages_sent', 0)}，回执不明 {f['totals'].get('delivery_unknown', 0)}，收到简历 {f['totals'].get('resumes_archived', 0)}",
         f"- 程序错误 {d['counts']['errors']} 次；服务重启 {d['restarts']['service']} 次；执行器自动重启 {listed(d['restarts']['auto'])}；模型调用 {d['model'].get('calls', 0)}，失败 {d['model'].get('failed', 0)}；慢调用（≥30秒） {platform_report.latency_text(d['model'], 'slow_calls', '次')}",
         f"- 模型累计耗时 {platform_report.latency_text(d['model'], 'total_seconds', '秒')}",
         f"- 暂停 {len(d['pauses'])} 次" + (('（' + '；'.join(f"{CAUSES[p['cause']]} {p['minutes']} 分钟" for p in d['pauses']) + '）') if d['pauses'] else ''), f"- 未处理待办：{listed(d['counts']['todos'])}"]
    return '\n'.join(L) + '\n'


CODE_ROOT = Path(__file__).resolve().parents[1]
SETTINGS, UPLOADS, MACHINE = 'ops_report_settings', 'ops_report_upload', 'ops_report_machine'
TOKEN = 'CLOAKUP_OPS_TOKEN'
_OPENER = request.build_opener(NoRedirect)  # 令牌不跟随重定向


class UploadError(Exception):
    """上传没成功。文字只有状态码和固定说明，不带网址、响应正文和令牌。"""
    def __init__(self, message, retryable):super().__init__(message);self.retryable = retryable


class GitHub:
    """私有仓库的读写（Contents 接口）；令牌只留在内存里。"""
    def __init__(self, repo, token):self.repo = repo;self._token = token

    def _call(self, method, path, body=None):
        req = request.Request(f'https://api.github.com/repos/{self.repo}{path}', method=method, data=json.dumps(body).encode() if body is not None else None,
                              headers={'Authorization': 'Bearer ' + self._token, 'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'ops-report'})
        try:
            with _OPENER.open(req, timeout=30) as reply:return json.loads(reply.read())
        except error.HTTPError as exc:
            headers = exc.headers or {};limited = exc.code == 429 or exc.code == 403 and (headers.get('Retry-After') or headers.get('X-RateLimit-Remaining') == '0')
            why = '请求太频繁' if limited else {401: '令牌无效或已过期', 403: '令牌没有这个仓库的读写权限', 404: '找不到仓库，或令牌没有选中这个仓库', 409: '文件刚被改过', 422: '仓库不接受这次写入'}.get(exc.code, 'GitHub 暂时不可用')
            failure = UploadError(f'{why}（{exc.code}）', bool(limited) or exc.code not in (401, 403, 404, 422));failure.code = exc.code
        except (OSError, ValueError):failure = UploadError('连不上 GitHub 或回应读不懂', True)
        raise failure

    def is_private(self) -> bool:return self._call('GET', '').get('private') is True

    def read(self, path):
        try:reply = self._call('GET', '/contents/' + path)
        except UploadError as exc:
            if getattr(exc, 'code', None) == 404:return None, None
            raise
        return base64.b64decode(reply.get('content') or ''), reply.get('sha')

    def write(self, path, data: bytes, message: str) -> None:
        for last in (False, True):
            current, sha = self.read(path)
            if current == data:
                return
            try:self._call('PUT', '/contents/' + path, {'message': message, 'content': base64.b64encode(data).decode(), **({'sha': sha} if sha else {})});return
            except UploadError as exc:
                if last or getattr(exc, 'code', None) != 409:raise


def _doc(db, kind, ident):
    try:return db.get(kind, ident) or {}
    except (FileNotFoundError, KeyError):return {}


def settings(db):
    """仓库、机器名和开关存本机库；令牌只在 data/docker/ops.env，这里只说有没有。默认不上传。"""
    doc = _doc(db, SETTINGS, 'default')
    return {'enabled': bool(doc.get('enabled')), 'repo': doc.get('repo') or None, 'machine': doc.get('machine') or None, 'since': doc.get('since'), 'install_id': doc.get('install_id'), 'token_ready': bool(os.environ.get(TOKEN))}


def overview(db):
    """页面用：设置和最近 14 条上传记录。不含令牌和安装编号。"""
    rows = sorted(db.list(UPLOADS), key=lambda r: r['id'], reverse=True)[:14]
    return {'settings': {k: v for k, v in settings(db).items() if k != 'install_id'}, 'uploads': [{'id': r['id'], 'status': r.get('status'), 'at': r.get('at'), 'error': r.get('error')} for r in rows]}


def _client(cfg):return GitHub(cfg['repo'], os.environ.get(TOKEN) or '')


def _require_private(client):
    if not client.is_private():raise UploadError('这个仓库不是私有的，没有上传；请改成私有仓库', False)


def _require_ready(cfg):
    if not cfg['repo']:raise ValueError('请先填写仓库（格式：账号/仓库名）')
    if not cfg['machine']:raise ValueError('请先填写机器名（小写字母、数字和短横线，2–31 个字符）')
    if not cfg['token_ready']:raise ValueError(f'还没有令牌：请在 data/docker/ops.env 填写 {TOKEN} 后重启')


def save_settings(db, body, *, client=None):
    cfg = settings(db);before = dict(cfg)
    if 'repo' in body:
        repo = str(body.get('repo') or '').strip()
        if repo and not re.fullmatch(r'[\w.-]+/[\w.-]+', repo, re.A):raise ValueError('仓库格式不对，应为 账号/仓库名')
        cfg['repo'] = repo or None
    if 'machine' in body:
        machine = str(body.get('machine') or '').strip()
        if machine and not re.fullmatch(r'[a-z0-9][a-z0-9-]{1,30}', machine):raise ValueError('机器名只能用小写字母、数字和短横线，2–31 个字符；不要写人名或公司名')
        cfg['machine'] = machine or None
    if 'enabled' in body:
        if bool(body['enabled']) and not cfg['enabled']:cfg['since'] = datetime.now(platform_report._tz()).date().isoformat()  # 只上传打开当天及以后的日报
        cfg['enabled'] = bool(body['enabled'])
    if cfg['enabled']:_require_ready(cfg)
    if cfg['enabled'] or (cfg['repo'] and cfg['repo'] != before['repo'] and cfg['token_ready']):
        try:_require_private(client or _client(cfg))
        except UploadError as exc:raise ValueError(str(exc)) from None
    cfg['install_id'] = cfg['install_id'] or uuid.uuid4().hex
    db.put(SETTINGS, 'default', {'id': 'default', **{k: cfg[k] for k in ('enabled', 'repo', 'machine', 'since', 'install_id')}})
    return cfg


def _platforms(db, now):
    states = {p: platform_state(db, p, now) for p in platform_report.PLATFORMS}
    return {p: s for p, s in states.items() if s}


def _register(manager, client, cfg, now, *, force=False):
    """登记这台机器（漏报检查据此知道该等谁的日报）。名字已被另一台机器占用就拒绝，不覆盖它的日报。"""
    path = f"machines/{cfg['machine']}.json";raw, _ = client.read(path)
    try:owner = json.loads(raw) if raw else {}
    except ValueError:owner = {}
    if isinstance(owner, dict) and owner.get('install_id') not in (None, cfg['install_id']):raise UploadError('这个机器名已被另一台机器使用，请换一个；如果就是这台机器重装过，请先在仓库里删掉它的登记文件', False)
    body = {'machine': cfg['machine'], 'install_id': cfg['install_id'], 'platforms': _platforms(manager.db, now), 'updated_at': now}
    if force or not raw or not isinstance(owner, dict) or owner.get('platforms') != body['platforms']:
        client.write(path, (json.dumps(body, ensure_ascii=False, indent=1) + '\n').encode(), f"{cfg['machine']} machine")
    manager.db.put(MACHINE, 'default', {'id': 'default', 'machine': cfg['machine'], 'repo': cfg['repo'], 'platforms': sorted(body['platforms'])})


def _at(day, hh, mm):return datetime.combine(day, datetime.min.time(), platform_report._tz()).replace(hour=hh, minute=mm).timestamp()


def _whole_day(db, platform, day):
    """当天中午和收工时任务都在运行，而且当天是执行日：一次页面操作都没有才算空转。"""
    evening = {m['id'] for m, status, _ in _members(db, platform, _at(day, *platform_report.READY_AT)) if status == 'running'}
    for m, status, _ in _members(db, platform, _at(day, 12, 0)):
        if status != 'running' or m['id'] not in evening:continue
        schedule = (_doc(db, 'task', m['id']).get('config') or {}).get('schedule') or {}
        if not schedule.get('enabled', True) or day.weekday() in (schedule.get('weekdays') or range(7)):return True
    return False


def _history(db, platform, day):
    return sorted((r for r in db.list(platform_report.KIND) if r['platform'] == platform and r['day'] < day), key=lambda r: r['day'], reverse=True)


def ensure(manager, *, now=None, client=None) -> list[str]:
    """上传还没上传、内容变了或到了重试时间的日报。返回本次上传的日报编号；没打开就什么都不做。"""
    from .logbook import log
    now = time.time() if now is None else now;db = manager.db;cfg = settings(db);done = []
    if not (cfg['enabled'] and cfg['repo'] and cfg['machine']):return done
    today = datetime.fromtimestamp(now, platform_report._tz()).date()
    # 之前失败、测试上传通过后要补的，超过 3 天也补。
    idents = {f'{d.isoformat()}:{p}' for d in platform_report._due_days(now, platform_report._tz()) for p in platform_report.PLATFORMS} | {r['id'] for r in db.list(UPLOADS) if r.get('status') == 'retrying'}
    shared = {}  # 这一轮只查一次仓库、登记一次机器；查不过去的，这一轮每份都算没传成
    def ready():
        if 'error' in shared:raise shared['error']
        if 'client' not in shared:
            try:
                hub = client or _client(cfg);_require_private(hub);_register(manager, hub, cfg, now, force=True);shared['client'] = hub
            except UploadError as exc:shared['error'] = exc;raise
        return shared['client']
    for ident in sorted(idents):
        day_text, platform = ident.split(':');day = date.fromisoformat(day_text);report = _doc(db, platform_report.KIND, ident);prior = _doc(db, UPLOADS, ident)
        if not report.get('complete') or day_text < (cfg['since'] or ''):continue
        if prior.get('regenerate'):report = platform_report.generate(manager, day, platform, now=now)
        elif report.get('version') != platform_report.VERSION or prior.get('source') == report['generated_at'] and prior.get('status') != 'retrying' or (prior.get('next_at') or 0) > now:continue
        past = day < today;late = prior['late'] if prior.get('digest') else past  # 当晚交过、零点后按全天数据再传的，不算补交
        state = platform_state(db, platform, _at(day, *platform_report.READY_AT) if past else now)
        if not state:continue
        record = {'id': ident, 'at': now, 'source': report['generated_at'], 'attempts': prior.get('attempts', 0) if prior.get('status') == 'retrying' else 0, 'late': late, 'digest': prior.get('digest')}
        try:
            if 'names' not in shared:shared['names'] = candidate_names(manager.cases.list())
            data = payload(report, machine=cfg['machine'], state=state, version=report.get('code') or {'commit': None, 'recent': []}, history=_history(db, platform, day_text), late=late, whole_day=_whole_day(db, platform, day))
            digest = hashlib.sha256(json.dumps({**data, 'generated_at': None, 'repo': cfg['repo']}, sort_keys=True).encode()).hexdigest()
            if prior.get('digest') == digest and prior.get('status') == 'sent':db.put(UPLOADS, ident, {**prior, 'source': report['generated_at']});continue
            record['attempts'] += 1;hub = ready();found = violations(data, shared['names'])
            # The path carries only the registered alias, day and platform.
            # Never publish matched values, hashes, field names or counts.
            marker = f"status/{cfg['machine']}/{day_text}-{platform}.json"
            if found:
                # If killed after the remote write, retry rather than abandoning a stale marker.
                record['blocked_marker'] = True
                db.put(UPLOADS, ident, {**record, 'status': 'retrying'})
                hub.write(marker, b'{"blocked":true}', 'report blocked')
                record.update(status='blocked', violations=[list(v) for v in found])
            else:
                stem = f"reports/{cfg['machine']}/{day_text}-{platform}";note = f"{cfg['machine']} {day_text} {platform}"
                hub.write(stem + '.md', render(data).encode(), note);hub.write(stem + '.json', (json.dumps(data, ensure_ascii=False, indent=1) + '\n').encode(), note)
                if prior.get('blocked_marker') or hub.read(marker)[0] is not None:
                    hub.write(marker, b'{"blocked":false}', 'report restored')
                    record.pop('blocked_marker', None)
                record.update(status='sent', digest=digest);done.append(ident)
        except UploadError as exc:
            if prior.get('blocked_marker'):
                record['blocked_marker'] = True
            waits = platform_report.SEND_RETRY_SECONDS;final = not exc.retryable or record['attempts'] > len(waits)
            record.update(status='failed' if final else 'retrying', error=str(exc), next_at=None if final else now + waits[record['attempts'] - 1])
        db.put(UPLOADS, ident, record)
        log('state', type='ops_report', step='upload', report_id=ident, status=record['status'], attempts=record['attempts'], actor='system', reason=record.get('error') or record['status'])
    last = _doc(db, MACHINE, 'default')
    if not shared.get('client') and not shared.get('error') and last.get('machine') == cfg['machine'] and last.get('platforms') != sorted(_platforms(db, now)):
        try:ready()  # 任务停止或新开了平台：更新登记，停掉的平台不再等它的日报
        except UploadError as exc:log('state', type='ops_report', step='register', status='failed', actor='system', reason=str(exc))
    return done


def test_upload(manager, *, now=None, client=None) -> dict:
    """管理员点“测试上传”：查仓库、写一次本机登记。通过后，之前没传成的重新排上；因隐私检查拦下的先重新生成再查。"""
    now = time.time() if now is None else now;db = manager.db;cfg = settings(db);_require_ready(cfg)
    if not cfg['install_id']:cfg = save_settings(db, {}, client=client)
    try:hub = client or _client(cfg);_require_private(hub);_register(manager, hub, cfg, now, force=True)
    except UploadError as exc:raise ValueError(str(exc)) from None
    again = [r for r in db.list(UPLOADS) if r.get('status') in ('failed', 'blocked')]
    for r in again:db.put(UPLOADS, r['id'], {**r, 'status': 'retrying', 'attempts': 0, 'next_at': None, 'regenerate': r['status'] == 'blocked'})
    return {'ok': True, 'requeued': len(again)}


test_upload.__test__ = False  # 名字以 test_ 开头，不让 pytest 当成用例
