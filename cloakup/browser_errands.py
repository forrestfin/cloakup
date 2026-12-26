# BOSS 专用：直接使用 boss_* 页面模块，不经平台适配（猎聘第 2 批再按需拆分）。
"""浏览器代办（Task 7，11-25）：管理员登记的 BOSS 页面读写之外的小差事——读取已发布岗位列表、绑定岗位。

记录 browser_errand：kind=job_list|job_bind，status=pending|running|done|failed。
- 执行器运行中（含待机）：只在每轮开始的安全点、任务执行时段内做，一轮最多一条，持有浏览器诊断锁；做完回沟通页。
- 执行器未运行：直接起一次 BOSS 操作（mode=boss_errand，与 boss_bind 相同的浏览器占用规则），把排队的代办依次做完。
- 单条失败只标记这一条并生成待办（重试或管理员放弃后关闭）；登录失效、平台校验是页面级问题，照常停止。
读到的岗位列表只存本机（boss_job_list），不发给模型；绑定沿用现有 boss_bind 逻辑（读 JD、建岗位档案、生成计划草稿）。
11-29 猎聘第 2 批 Task 8：记录带 platform（没有的旧记录按 boss，不迁移）；执行器只做自己平台的代办，只读接入的平台只做读取和绑定职位（READ_KINDS）。
猎聘：职位列表存 boss_job_list/liepin；绑定是给已有的工作台岗位（case_id）记下一个猎聘正在发布的职位（case['platform_job']），执行时重读一次职位列表核对仍在发布，
只读页面、写本地；猎聘执行器在跑时由它在安全点处理。
11-30 猎聘外联演练 Task 3：猎聘绑定核对职位仍在发布、记下绑定后再读一次职位详情（JD），写进岗位快照（CaseStore.bind_job），必须项和搜索条件有依据；
JD 没读到（详情页没画出来、读取出错）不撤销绑定，结果里写明“JD 未读到，可在岗位页重读”。已绑定的岗位可由管理员登记补读（kind=jd_read，request_jd_read），只读详情页。
11-29 Task 9b 裁定 R3：没有猎聘执行器时，登记请求直接起一次只读的 liepin_errand 运行（只做读取类代办，过与 boss_errand 相同的账号级闸，按猎聘）；
被闸拦下（时段、冷静期、休息、页面预算）时不起运行，记录保持排队并在 waiting 里写明原因（界面显示）。否则首次接入走不通：启动猎聘任务要求岗位已绑定职位。
"""
import asyncio
import copy
import os
import time
import uuid

from . import boss_jobs
from .boss_recommend import JOB_ID
from .logbook import log
from .sourcing import SourcingError
from .account_execution import ACTION_HEADROOM, NAVIGATE_HEADROOM, ActionBudgetExhausted, _budget_clock, _env_kw
from .pacing import jitter

KIND = 'browser_errand'
LIST = 'boss_job_list'
LIST_ID = 'boss'
KINDS = {'job_list': '读取 BOSS 岗位列表', 'job_bind': '绑定岗位', 'jd_read': '读取职位 JD', 'search_options': '读取猎聘搜索条件选项', 'outreach_rehearsal': '首聊演练'}
# 只读接入的平台只做这几类：都只读页面、写本地。
READ_KINDS = {'job_list', 'job_bind', 'jd_read', 'search_options'}
# 12-06 管理员：加入岗位（读职位列表、绑定职位、读 JD）非常低频、由管理员发起、属于维护，任何时候都可以做，不受执行时段限制；
# 冷静期、未确认的风险提示与页面问题暂停、执行器休息、页面操作预算照旧拦。首聊演练不是维护，仍只在执行时段内做。
MAINTENANCE_KINDS = set(READ_KINDS)


def _maintenance(kinds):
    return kinds is not None and set(kinds) <= MAINTENANCE_KINDS
# 11-30 猎聘外联演练 Task 6：首聊演练（搜索、打开详情、初筛、Harness 决定，停在发送前）。不在 READ_KINDS 里：只由该平台执行器在安全点做（rehearsal_at_safe_point，
# 一轮最多一条），直接代办运行（run_direct）从不做；执行器没在跑时保持排队并写明原因，不另起运行。
REHEARSAL = 'outreach_rehearsal'
REHEARSAL_CANCELLED = '任务暂停或停止，演练已取消'
JD_MISSING = 'JD 未读到，可在岗位页重读'
LIST_LABELS = {'liepin': '读取猎聘职位列表'}
STEPS = {'job_list': '读取推荐页岗位下拉与职位管理列表', 'job_bind': '读取岗位 JD 并生成计划草稿'}
OPEN = ('pending', 'running')
MAX_BIND = 20
STUCK_SECONDS = 30 * 60
# 没有执行器时一次运行最多做几个绑定；剩下的由执行器在安全点做，或到点自动再起一次（_schedule_leftovers），免得长时间占着浏览器挡住任务启动。
# BOSS 每个绑定都要读 JD、调模型；猎聘每个绑定要 4 次整页跳转（职位列表来回、职位详情来回），每小时上限 6 次，一次直接运行只做 1 个（fix round 1）。
DIRECT_BINDS = 3
PLATFORM_DIRECT_BINDS = {'liepin': 1}
# 猎聘绑定记下了职位、读 JD 时遇到页面级问题：代办按失败记（任务停止），原因里写明职位已绑定。
BOUND_NOTE = '职位已绑定；JD 未读到，页面问题处理后可在岗位页重读'
# 11-30 猎聘外联演练 Task 4：读到 JD 后由模型拆必须项草稿（screening.draft_from_jd），存 job_sourcing.must_have_drafts，管理员核对保存后才生效。
DRAFTS_READY = '已读到职位 JD，并生成 {n} 条必须项草稿，请在岗位页核对后保存；保存后请在规划端为{platform}任务发起规划，没有计划时演练不会做决定。'
DRAFTS_MISSING = '必须项草稿暂未生成，可在岗位页重试'
PLATFORM_NAMES = {'liepin': '猎聘'}


def direct_binds(platform):
    return DIRECT_BINDS if platform == 'boss' else PLATFORM_DIRECT_BINDS.get(platform, 1)
RUN_ACTIVE = {'queued', 'running', 'pausing', 'paused', 'waiting', 'compiling', 'cancelling', 'closing'}
DRAFT = '沟通页有未发送的草稿，未离开页面；请管理员在执行浏览器处理草稿后重试'
INTERRUPTED = '上次执行被中断（服务重启或运行已结束），未完成；可在岗位导入页重试'
# 12-18 管理员：只因本小时页面预算（含整页跳转余量）没开始的代办，到预算恢复时刻再随机晚一点（jitter，不准点），本平台空闲时由系统接着做；
# 每条最多 AUTO_RESUME_MAX 次，用完交还管理员（排队提示写明）。今天的预算用完不自动接着做（第二天零点打开网站不像人），只写明几点后可以处理。
AUTO_RESUME_DELAY = 180
AUTO_RESUME_MAX = 3
AUTO_RESUME_GAVE_UP = '已到点自动接着做 {n} 次，页面预算仍不够，未操作网站；请在岗位导入页点“继续处理”'


def latest(db, platform='boss'):
    try:return db.get(LIST, LIST_ID if platform == 'boss' else platform)
    except FileNotFoundError:return None


def platform_of(record):
    """代办所属平台：旧记录没有 platform，按 BOSS。"""
    return record.get('platform') or 'boss'


def label(record):
    name = LIST_LABELS.get(platform_of(record)) if record['kind'] == 'job_list' else None
    return (name or KINDS.get(record['kind'], record['kind'])) + ('「' + record['title'] + '」' if record.get('title') else '')


PLATFORM_STEPS = {'job_list': '读取职位列表', 'job_bind': '重读职位列表、记下绑定并读取 JD', 'jd_read': '读取职位详情（JD）', 'search_options': '读取找人页条件选项（只展开下拉，不选、不搜索）', REHEARSAL: '搜索、打开详情、初筛与 Harness 决定（不开聊、不发送，不占首聊额度）'}


def step_of(record):
    steps = STEPS if platform_of(record) == 'boss' else PLATFORM_STEPS
    return steps.get(record['kind']) or KINDS.get(record['kind'], record['kind'])


def platform_name(record):
    """待办标题里的平台名：BOSS 照旧写 BOSS，其他平台用适配登记的显示名。"""
    platform = platform_of(record)
    if platform == 'boss':return 'BOSS'
    from .sourcing_platform import adapter_for, has_adapter
    return adapter_for(platform).label if has_adapter(platform) else platform


def scope(record):
    """重试判定：同一类代办（绑定按岗位）；BOSS 以外的平台另按平台分开。"""
    return (record['kind'], record.get('encrypt_id')) if platform_of(record) == 'boss' else (record['kind'], record.get('encrypt_id'), platform_of(record))


def _open(db):
    return sorted((r for r in db.list(KIND) if r['status'] in OPEN), key=lambda r: r['at'])


def _queue(db, platform=None):
    return [r for r in _open(db) if r['status'] == 'pending' and (platform is None or platform_of(r) == platform)]


def _complete(case):
    """绑定做完：读到 JD（snapshot）且计划草稿已生成（search_plan）。只建了档的半成品不算，重试时接着用它。"""
    return bool(case['job'].get('snapshot') and case.get('search_plan'))


def _identified(manager):
    """岗位档案按 encryptId 索引（含半成品）。"""
    from .boss_recommend import job_identity
    found = {}
    for case in manager.cases.list():
        try:eid = job_identity(case)
        except Exception:continue
        if eid not in found or _complete(case):found[eid] = case
    return found


def _bound(manager, platform='boss'):
    """已绑定岗位：encryptId -> 绑定做完的岗位档案。猎聘等平台看岗位上记下的职位（platform_job）。"""
    if platform != 'boss':
        return {case['platform_job']['encrypt_id']: case for case in manager.cases.list()
                if isinstance(case.get('platform_job'), dict) and case['platform_job'].get('platform') == platform and case['platform_job'].get('encrypt_id')}
    return {eid: case for eid, case in _identified(manager).items() if _complete(case)}


def settle(manager):
    """停在 running、但所属运行已不在进行中的代办（服务重启、运行结束）：标为失败并生成待办，可重试。"""
    jobs = getattr(manager, 'jobs', None) or {};moved = []
    for record in manager.db.list(KIND):
        if record['status'] != 'running' or (jobs.get(record.get('run_id')) or {}).get('status') in RUN_ACTIVE:continue
        moved.append(_finish(manager, record, 'failed', actor='system', error=INTERRUPTED))
    return moved


def view(manager, task_id=None, platform='boss'):
    """岗位选择器的只读视图：最近一次读取 + 标注已绑定、在本任务／其他任务、平台上尚未可推荐、绑定排队中。platform 选看哪个平台的职位与代办。"""
    settle(manager)
    db = manager.db;doc = latest(db, platform) or {};bound = _bound(manager, platform)
    owners = {}
    for member in manager.account_execution.members():
        if member.get('status') == 'stopped':continue
        for cid in member.get('case_ids', []):owners.setdefault(cid, []).append(member['id'])
    errands = [r for r in _open(db) if platform_of(r) == platform];binding = {r.get('encrypt_id') for r in errands if r['kind'] == 'job_bind'}
    jobs = []
    for item in doc.get('jobs', []):
        eid = item.get('encrypt_id');case = bound.get(eid) if eid else None
        tasks = owners.get(case['id'], []) if case else []
        jobs.append({**item, 'bound_case_id': case['id'] if case else None, 'bound_label': case['job'].get('label') if case else None, 'task_ids': tasks,
                     'in_task': bool(task_id) and task_id in tasks, 'other_task': any(t != task_id for t in tasks), 'binding': bool(eid) and eid in binding,
                     'bindable': bool(eid and item.get('recommendable') and not case and eid not in binding)})
    recent = sorted((r for r in db.list(KIND) if platform_of(r) == platform), key=lambda r: r['at'], reverse=True)[:10]
    brief = lambda r: {**{k: r.get(k) for k in ('id', 'kind', 'title', 'encrypt_id', 'status', 'error', 'at', 'finished_at')},
                       **({'waiting': r['waiting']['reason'], 'next_at': r['waiting'].get('next_at'), 'auto': bool(r['waiting'].get('auto'))} if r.get('waiting') and r['status'] == 'pending' else {})}
    result = {'read_at': doc.get('read_at'), 'truncated': bool(doc.get('truncated')), 'jobs': jobs, 'pending': [brief(r) for r in errands],
              'recent': [brief(r) for r in recent]}
    if platform != 'boss':
        # 本批只记录和显示平台额度（执行器每天读一次），不用于首聊。
        try:result['quota'] = db.get('platform_quota', platform)
        except FileNotFoundError:result['quota'] = None
    return result


def _route(manager, platform='boss'):
    """谁来做：direct（没有浏览器操作在跑）、executor（账号执行器在安全点做）、queued（代办运行正在做）；其他浏览器操作在跑时拒绝。
    只看本平台的浏览器运行（busy_on）。BOSS 以外的平台没有直接运行的代办模式：没有执行器在跑时也排队（queued），等该平台执行器在安全点做。"""
    from .sourcing_platform import busy_on
    owner = busy_on(manager, platform)
    if platform != 'boss':
        if owner is None:return 'direct'
        if owner.get('account_runner'):return 'executor'
        if owner.get('mode') == _errand_mode(platform):return 'queued'
        raise ValueError('浏览器正被其他操作占用，等它结束后再读取或绑定岗位')
    if owner is None:
        # 12-06：岗位维护不受执行时段限制；冷静期照旧不操作网站。
        from .access import cooldown_end
        if cooldown_end(manager.db):raise ValueError(closed_text(manager)+'，不操作网站')
        return 'direct'
    if owner.get('account_runner'):return 'executor'
    if owner.get('mode') == 'boss_errand':return 'queued'
    raise ValueError('浏览器正被其他操作占用，等它结束后再读取或绑定岗位')


def _errand_mode(platform):
    from .workbench import ERRAND_MODES
    return ERRAND_MODES.get(platform)


def _platform_hold(manager, platform):
    """11-29 审阅修复 A4（BOSS 11-28 被警告后）：BOSS 以外的平台上，有任务在平台风险提示之后管理员还没恢复过，或正因页面问题
    （登录失效、平台验证、未发送的文字、看不懂的弹窗）暂停时，浏览器代办也不碰这个平台的页面。返回给管理员看的原因，放行返回 None。
    已停止、已完成的任务不算（它们不会再恢复，否则代办永远做不了）；BOSS 的代办规则不变。"""
    account = getattr(manager, 'account_execution', None)
    if platform == 'boss':
        # 12-24 issue #86：BOSS 账号异常还没由管理员恢复时，代办也不碰页面。没有可恢复的任务时不拦（否则代办永远做不了）。
        from .account_incident import waiting_for_admin
        db = getattr(account, 'db', None)
        if db is None or not waiting_for_admin(db):return None
        from .account_execution import BOSS_ENV
        if not any(m.get('environment_id', BOSS_ENV) == BOSS_ENV and m.get('status') not in ('stopped', 'completed') for m in account.members()):return None
        return '没有在 BOSS 上执行：BOSS 账号异常（登录失效、要求验证或风险提示）后管理员还没有恢复任务；请先登录 BOSS 查看账号状态，在任务页点“继续”'
    if account is None or not hasattr(account, 'members'):return None
    from .account_execution import BOSS_ENV
    from .attention import risk_unacknowledged
    from .selection_recovery import page_problem
    from .sourcing_platform import adapter_for
    adapter = adapter_for(platform);label = adapter.label or platform
    members = [m for m in account.members() if m.get('environment_id', BOSS_ENV) == adapter.environment_id and m.get('status') not in ('stopped', 'completed')]
    if any(risk_unacknowledged(m) for m in members):
        return f'没有在 {label} 上执行：{label} 页面出现过平台风险提示，管理员还没有恢复过任务；请管理员先查看账号状态和平台通知、在任务页恢复任务后，再读取或绑定职位'
    def selection_blocked(m):
        last = (m.get('history') or [{}])[-1]
        return m.get('status') == 'paused' and last.get('actor') == 'system' and str(last.get('reason') or '').startswith('selection_blocked:')
    if any(page_problem(m) or selection_blocked(m) for m in members):
        return f'没有在 {label} 上执行：{label} 任务正因页面问题（登录失效、平台验证、未发送的文字或未识别的弹窗）暂停；请管理员在执行浏览器处理、任务恢复后，再读取或绑定职位'
    return None


def _platform_blocker(manager, platform, session=None, budget=True):
    """BOSS 以外平台直接起代办前（和运行开始后）的账号级闸：冷静期、执行时段上限、执行器休息（run_blocker，按平台），
    未确认的风险提示与页面问题暂停（_platform_hold），再看页面操作预算（含整页跳转余量）。返回给管理员看的原因，放行返回 None。"""
    gate = getattr(manager, 'run_blocker', None)
    blocked = gate(_errand_mode(platform), platform=platform) if gate else None
    if blocked:return blocked[1]
    held = _platform_hold(manager, platform)
    if held:return held
    if not budget:return None
    short = budget_exhausted(manager, session, platform=platform)
    if not short:return None
    from .sourcing_platform import adapter_for
    label = adapter_for(platform).label or platform
    return (f'没有在 {label} 上执行：' + ('本小时的整页跳转（打开、刷新页面）已达上限或剩下不到 ' + str(NAVIGATE_HEADROOM) + ' 次' if short == 'navigate' else
            ('今天' if short == 'day' else '本小时') + '的页面操作已达上限或剩下不到 ' + str(ACTION_HEADROOM) + ' 次'))


def _wait(manager, records, reason, actor='admin', next_at=None, auto=False):
    """代办没能开始：保持排队，记下原因与时间（界面显示）；开始执行时清掉。
    12-18：next_at 为最早能开始的时刻（界面显示），auto 表示到点由系统自动接着做（resume_due）。"""
    for record in records:
        current = manager.db.get(KIND, record['id'])
        if current['status'] != 'pending':continue
        current['waiting'] = {'reason': reason[:300], 'at': time.time(), 'next_at': next_at, 'auto': bool(auto)}
        manager.db.put(KIND, current['id'], current)
        log('state', type='browser_errand', step='waiting', errand_id=current['id'], kind=current['kind'], platform=platform_of(current), actor=actor, reason=reason[:200])


def _clock(at, now=None):
    """给管理员看的时刻（上海时间）：今天的只写时分，其他日子带日期。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    zone = ZoneInfo('Asia/Shanghai');when = datetime.fromtimestamp(at, zone);today = datetime.fromtimestamp(time.time() if now is None else now, zone)
    return when.strftime('%H:%M') if when.date() == today.date() else f'{when.month}月{when.day}日 {when.strftime("%H:%M")}'


def _shortfall_text(short):
    return ('本小时的整页跳转（打开、刷新页面）已达上限或剩下不到 ' + str(NAVIGATE_HEADROOM) + ' 次' if short == 'navigate' else
            ('今天' if short == 'day' else '本小时') + '的页面操作已达上限或剩下不到 ' + str(ACTION_HEADROOM) + ' 次')


def _budget_wait(manager, platform, session=None, now=None, keep=()):
    """12-18：页面预算不够做代办时返回 (原因, 最早开始时刻, 到点是否自动接着做)；够则 None。原因里写明几点、要不要再点。
    keep 为已记下的续做时刻：落在这个整点之后的随机区间里就沿用，免得每点一次界面上的时刻就变一次。"""
    short = budget_exhausted(manager, session, platform=platform) if session is None else budget_exhausted(manager, session)
    if not short:return None
    now = time.time() if now is None else now;_, _, hour_end, day_end = _budget_clock(now)
    auto = short != 'day';kept = [k for k in keep if k and hour_end <= k <= hour_end + AUTO_RESUME_DELAY * 1.8]
    at = (min(kept) if kept else hour_end + jitter(AUTO_RESUME_DELAY)) if auto else day_end
    return _shortfall_text(short) + '，未操作网站；' + ('约 ' + _clock(at, now) + ' 系统自动接着做，不用再点' if auto else _clock(at, now) + ' 后可以处理，到时在岗位导入页点“继续处理”'), at, auto


def _hold_for_budget(manager, platform, session=None, actor='admin'):
    """预算不够：本平台排队中的代办都记下等待原因与时刻（不起运行、不碰页面），返回原因；够则 None。"""
    queued = _queue(manager.db, platform)
    wait = _budget_wait(manager, platform, session, keep=[(r.get('waiting') or {}).get('next_at') for r in queued if (r.get('waiting') or {}).get('auto')])
    if not wait:return None
    reason, at, auto = wait
    _wait(manager, queued, reason, actor=actor, next_at=at, auto=auto)
    return reason


def _rehearsal_budget_wait(manager, records, short, reason=None):
    """演练因页面预算不够保持排队时记下原因（由执行器在安全点接着做，不走 resume_due 另起运行，所以不带 auto）；原因没变不重复写。"""
    text = (reason or _shortfall_text(short)) + '，未操作网站；演练保持排队，' + ('明天' if short == 'day' else '预算恢复后') + '执行器自动在安全点处理，不用再点'
    _wait(manager, [r for r in records if (r.get('waiting') or {}).get('reason') != text[:300]], text, actor='system')


async def resume_due(manager, now=None):
    """12-18 管理员：到点自动接着做。只看因本小时页面预算没开始（waiting.auto）、到了 next_at 的代办；本平台有浏览器运行时
    （执行器在安全点做、代办运行在做）不另起；冷静期、其他浏览器操作照旧拦（_route）。到点预算仍不够就重新排到下一个整点；
    每条最多 AUTO_RESUME_MAX 次，用完交还管理员。返回起了运行的平台。"""
    now = time.time() if now is None else now;started = []
    from .sourcing_platform import busy_on
    platforms = []
    for record in _queue(manager.db):
        if platform_of(record) not in platforms:platforms.append(platform_of(record))
    for platform in platforms:
        records = _queue(manager.db, platform)
        due = [r for r in records if (r.get('waiting') or {}).get('auto') and (r['waiting'].get('next_at') or 0) <= now]
        if not due or busy_on(manager, platform):continue
        spent = [r for r in due if r.get('auto_resumes', 0) >= AUTO_RESUME_MAX]
        if spent:
            n = max(r.get('auto_resumes', 0) for r in spent)
            _wait(manager, records, AUTO_RESUME_GAVE_UP.format(n=n), actor='system')
            log('state', type='browser_errand', step='auto_resume_exhausted', platform=platform, actor='system', reason='auto_resume_max', count=len(records))
            continue
        try:route = _route(manager, platform)
        except ValueError as exc:
            log('state', type='browser_errand', step='auto_resume_skipped', platform=platform, actor='system', reason=str(exc)[:200]);continue
        if route != 'direct':continue
        for record in due:
            current = manager.db.get(KIND, record['id']);current['auto_resumes'] = current.get('auto_resumes', 0) + 1;manager.db.put(KIND, current['id'], current)
        log('state', type='browser_errand', step='auto_resume', platform=platform, actor='system', reason='page_budget_recovered', count=len(records))
        if _hold_for_budget(manager, platform, actor='system'):
            if max(manager.db.get(KIND, r['id']).get('auto_resumes', 0) for r in due) >= AUTO_RESUME_MAX:
                _wait(manager, records, AUTO_RESUME_GAVE_UP.format(n=AUTO_RESUME_MAX), actor='system')
                log('state', type='browser_errand', step='auto_resume_exhausted', platform=platform, actor='system', reason='auto_resume_max', count=len(records))
            continue
        for record in records:
            current = manager.db.get(KIND, record['id'])
            if current['status'] == 'pending' and current.pop('waiting', None) is not None:manager.db.put(KIND, current['id'], current)
        try:await _dispatch(manager, 'direct', records, platform)
        except ValueError as exc:
            log('state', type='browser_errand', step='auto_resume_skipped', platform=platform, actor='system', reason=str(exc)[:200]);continue
        if any(manager.db.get(KIND, r['id']).get('waiting') for r in records):continue  # 被平台闸拦下（_dispatch 已写明原因）
        started.append(platform)
    return started


async def _dispatch(manager, route, records, platform='boss'):
    if route != 'direct':return
    if platform != 'boss':
        reason = _platform_blocker(manager, platform, budget=False)
        if reason:return _wait(manager, records, reason + '；代办保持排队，条件满足后在岗位导入页点“继续处理”，或由运行中的账号执行器在安全点处理')
        if _hold_for_budget(manager, platform):return  # 12-18：预算不够不起运行，写明原因与时刻
        try:await manager.create({'mode': _errand_mode(platform), 'params': {}})
        except ValueError as exc:_wait(manager, records, '未能开始浏览器操作：' + str(exc)[:200] + '；代办保持排队')
        return
    if _hold_for_budget(manager, 'boss'):return  # 12-18 现场：被整页跳转余量挡住仍每次空起一次运行，界面也不说原因
    try:await manager.create({'mode': 'boss_errand', 'params': {}})
    except ValueError as exc:
        for record in records:
            if manager.db.get(KIND, record['id'])['status'] == 'pending':_finish(manager, record, 'failed', error='未能开始浏览器操作：' + str(exc)[:200], actor='admin')
        raise


def _new(manager, kind, **fields):
    record = {'id': uuid.uuid4().hex, 'kind': kind, 'status': 'pending', 'at': time.time(), 'actor': 'admin', **fields}
    manager.db.put(KIND, record['id'], record)
    log('state', type='browser_errand', step='requested', errand_id=record['id'], kind=kind, actor='admin', reason=label(record))
    return record


def _platform(body):
    from .sourcing_platform import has_adapter
    platform = (body.get('platform') if isinstance(body, dict) else None) or 'boss'
    if platform != 'boss' and (not isinstance(platform, str) or not has_adapter(platform)):raise ValueError('不支持的招聘平台')
    return platform


async def request_refresh(manager, body=None):
    """登记一次岗位列表读取。没有浏览器操作在跑时立即开始。body['platform'] 选平台（默认 BOSS）。
    12-18 管理员：本平台已有代办在排队或执行时不再登记新的读取，只推进现有队列（没有执行器、条件满足时起一次运行），
    返回最早的那条，带 reused=True 和排队中各条的名称（queue），界面据此提醒“前面还有几条”。只看读取类代办（READ_KINDS）：首聊演练、写入类只由执行器做，不算。"""
    platform = _platform(body)
    route = _route(manager, platform)
    queued = [r for r in _open(manager.db) if platform_of(r) == platform and r['kind'] in READ_KINDS]
    if queued:
        if not any(r['status'] == 'running' for r in queued):await _dispatch(manager, route, [r for r in queued if r['status'] == 'pending'], platform)
        return {**manager.db.get(KIND, queued[0]['id']), 'reused': True, 'queue': [label(r) for r in queued]}
    fields = {} if platform == 'boss' else {'platform': platform}
    record = _new(manager, 'job_list', **fields)
    await _dispatch(manager, route, [record], platform)
    return manager.db.get(KIND, record['id'])


async def _request_platform_bind(manager, body, platform):
    """猎聘等平台：给一个已有的工作台岗位（case_id）绑定最近一次读取里的一个正在发布的职位；职位、岗位都没被占用、没在排队。不调模型。"""
    from .sourcing_platform import adapter_for
    pages = adapter_for(platform).jobs
    ids = body.get('encrypt_ids');case_id = body.get('case_id')
    if not isinstance(case_id, str) or not case_id:raise ValueError('请先选择要绑定职位的工作台岗位')
    if not isinstance(ids, list) or len(ids) != 1:raise ValueError('一个岗位只绑定一个职位，请选择一个职位')
    if not isinstance(ids[0], str) or not pages.JOB_ID.fullmatch(ids[0]):raise ValueError('职位标识格式不符')
    try:case = manager.cases.load(case_id)
    except (FileNotFoundError, KeyError, ValueError):raise ValueError('工作台岗位不存在') from None
    # 岗位所属平台：只认岗位上记的 platform；没记的是 BOSS 岗位（旧记录不迁移），不能绑其他平台的职位。
    if (case.get('platform') or 'boss') != platform:raise ValueError('岗位属于另一个招聘平台，不能绑定这个平台的职位')
    route = _route(manager, platform)
    doc = latest(manager.db, platform)
    if not doc:raise ValueError('请先刷新职位列表，再选择要绑定的职位')
    jobs = {j['encrypt_id']: j for j in doc.get('jobs', []) if j.get('encrypt_id')}
    eid = ids[0];job = jobs.get(eid)
    if not job:raise ValueError('职位不在最近一次读取的列表里，请刷新后再选')
    bound = _bound(manager, platform);queued = [r for r in _open(manager.db) if r['kind'] == 'job_bind' and platform_of(r) == platform]
    if eid in bound:raise ValueError('职位「' + job['title'] + '」已绑定，不能重复绑定')
    if (case.get('platform_job') or {}).get('platform') == platform:raise ValueError('岗位已绑定职位「' + str(case['platform_job'].get('title')) + '」，不能重复绑定')
    if any(r.get('encrypt_id') == eid or r.get('case_id') == case_id for r in queued):raise ValueError('职位或岗位已有绑定等待执行')
    record = _new(manager, 'job_bind', platform=platform, case_id=case_id, encrypt_id=eid, title=job['title'])
    await _dispatch(manager, route, [record], platform)
    return [manager.db.get(KIND, record['id'])]


async def request_jd_read(manager, body):
    """猎聘等平台：给已绑定职位的工作台岗位登记一次补读职位详情（JD）。只读详情页、写本地岗位快照，不调模型。BOSS 岗位绑定时已读 JD，不走这里。"""
    platform = _platform(body)
    if platform == 'boss':raise ValueError('BOSS 岗位绑定时已读取 JD，不需要补读')
    case_id = body.get('case_id')
    if not isinstance(case_id, str) or not case_id:raise ValueError('请先选择要读取 JD 的工作台岗位')
    try:case = manager.cases.load(case_id)
    except (FileNotFoundError, KeyError, ValueError):raise ValueError('工作台岗位不存在') from None
    if (case.get('platform') or 'boss') != platform:raise ValueError('岗位属于另一个招聘平台，不能读取这个平台的职位 JD')
    job = case.get('platform_job') if isinstance(case.get('platform_job'), dict) else {}
    if job.get('platform') != platform or not job.get('encrypt_id'):raise ValueError('岗位还没有绑定职位，请先绑定职位（绑定时会读取 JD）')
    route = _route(manager, platform)
    queued = [r for r in _open(manager.db) if platform_of(r) == platform and r.get('case_id') == case_id and r['kind'] in ('jd_read', 'job_bind')]
    if queued:raise ValueError('岗位已有读取 JD 或绑定职位的代办等待执行')
    record = _new(manager, 'jd_read', platform=platform, case_id=case_id, encrypt_id=job['encrypt_id'], title=job.get('title') or '')
    await _dispatch(manager, route, [record], platform)
    return manager.db.get(KIND, record['id'])


async def request_rehearsal(manager, body):
    """11-30 猎聘外联演练 Task 6：给已绑定职位的猎聘岗位登记一批首聊演练；同一岗位只排一批。12-02 第 3b 批 Task 8：平台放开首聊后照常可登记，演练不占首聊额度。
    只由该平台执行器在安全点做；执行器没在跑时保持排队，waiting 里写明原因（不另起运行）。"""
    case_id = body.get('case_id') if isinstance(body, dict) else None
    if not isinstance(case_id, str) or not case_id:raise ValueError('请先选择要演练的岗位')
    try:case = manager.cases.load(case_id)
    except (FileNotFoundError, KeyError, ValueError):raise ValueError('工作台岗位不存在') from None
    from .sourcing_platform import adapter_for, busy_on, has_adapter
    platform = case.get('platform') or 'boss'
    if platform == 'boss' or not has_adapter(platform) or not hasattr(adapter_for(platform).recommend, 'read_greetings'):raise ValueError('首聊演练只用于猎聘岗位（BOSS 岗位直接按任务首聊）')
    job = case.get('platform_job') if isinstance(case.get('platform_job'), dict) else {}
    if job.get('platform') != platform or not job.get('encrypt_id'):raise ValueError('岗位还没有绑定职位，请先绑定职位再演练')
    if any(r['kind'] == REHEARSAL and r.get('case_id') == case_id for r in _open(manager.db)):raise ValueError('岗位已有一批首聊演练等待执行，做完后再登记')
    record = _new(manager, REHEARSAL, platform=platform, case_id=case_id, encrypt_id=job['encrypt_id'], title=case['job'].get('label') or job.get('title') or '')
    owner = busy_on(manager, platform)
    if not (owner and owner.get('account_runner')):
        name = adapter_for(platform).label or platform
        _wait(manager, [record], f'{name}执行器没有在运行，演练请求保持排队；启动{name}任务后，执行器在执行时段内的安全点处理（不另起浏览器运行）')
    return manager.db.get(KIND, record['id'])


async def request_search_options(manager, body):
    """登记一次读取猎聘找人页的条件选项（岗位页固定条件用）。不需要岗位；只展开下拉读文字，不选、不搜索、写本地。"""
    if _platform(body) != 'liepin':raise ValueError('只有猎聘有搜索条件选项可读')
    route = _route(manager, 'liepin')
    if any(r['kind'] == 'search_options' for r in _open(manager.db)):raise ValueError('已有读取搜索条件选项的代办等待执行')
    record = _new(manager, 'search_options', platform='liepin')
    await _dispatch(manager, route, [record], 'liepin')
    return manager.db.get(KIND, record['id'])


def search_options_view(db):
    """工作台状态里的 liepin_search_options：上次读到的选项，有代办在排队或执行时另带 pending（和没开始的原因 waiting）。"""
    from .liepin_search_plan import options
    open_ = [r for r in _open(db) if r['kind'] == 'search_options']
    if not open_:return options(db)
    return {**options(db), 'pending': True, **({'waiting': open_[0]['waiting']['reason']} if open_[0].get('waiting') else {})}


def rehearsal_view(manager, case_id, limit=10):
    """11-30 猎聘外联演练 Task 7：岗位页“首聊演练”区。从岗位完整审计里取最近 limit 批 outreach_rehearsal（新的在前），加上本岗位排队中的演练代办
    和最近一次没做成的（开批前检查不满足时不写审计，原因只在代办里）。每位候选人只给编号（岗位候选人顺序），不带姓名或平台标识以外的资料。"""
    case = manager.cases.load(case_id);order = {cid: i + 1 for i, cid in enumerate(case.get('candidates') or {})}
    batches = [copy.deepcopy(a) for a in __import__('cloakup.case_audit',fromlist=['x']).entries(case, manager.db, kinds=REHEARSAL, last=limit)][::-1]
    for a in batches:
        for p in (a.get('details') or {}).get('people') or []:p['number'] = order.get(p.get('candidate_id'))
    mine = [r for r in manager.db.list(KIND) if r['kind'] == REHEARSAL and r.get('case_id') == case_id]
    brief = lambda r: {**{k: r.get(k) for k in ('id', 'status', 'error', 'at', 'finished_at')}, **({'waiting': r['waiting']['reason']} if r.get('waiting') and r['status'] == 'pending' else {})}
    failed = sorted((r for r in mine if r['status'] == 'failed'), key=lambda r: r['at'], reverse=True)[:1]
    return {'case_id': case_id, 'rehearsals': batches, 'pending': [brief(r) for r in sorted(mine, key=lambda r: r['at']) if r['status'] in OPEN], 'failed': [brief(r) for r in failed]}


async def request_bind(manager, body):
    """只接受最近一次读取里可推荐、未绑定、未在排队的岗位；每个岗位一条代办。body['platform'] 选平台（默认 BOSS）。"""
    platform = _platform(body)
    if platform != 'boss':return await _request_platform_bind(manager, body, platform)
    ids = body.get('encrypt_ids') if isinstance(body, dict) else None
    if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_BIND or len(set(map(str, ids))) != len(ids):raise ValueError('请选择1至20个不重复的岗位')
    if any(not isinstance(i, str) or not JOB_ID.fullmatch(i) for i in ids):raise ValueError('岗位标识格式不符')
    if not (os.environ.get('ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN')):
        raise ValueError('尚未配置模型凭据，绑定岗位需要生成计划草稿；请设置 ANTHROPIC_API_KEY 或 ANTHROPIC_AUTH_TOKEN 后重启工作台')
    route = _route(manager)
    doc = latest(manager.db)
    if not doc:raise ValueError('请先刷新岗位列表，再选择要绑定的岗位')
    jobs = {j['encrypt_id']: j for j in doc.get('jobs', []) if j.get('encrypt_id')}
    bound = _bound(manager);queued = {r.get('encrypt_id') for r in _open(manager.db) if r['kind'] == 'job_bind'}
    for eid in ids:
        job = jobs.get(eid)
        if not job:raise ValueError('岗位不在最近一次读取的列表里，请刷新后再选')
        if not job.get('recommendable'):raise ValueError('岗位「' + job['title'] + '」平台上还未生效为可推荐岗位，稍后刷新再试')
        if eid in bound:raise ValueError('岗位「' + job['title'] + '」已绑定，不能重复绑定')
        if eid in queued:raise ValueError('岗位「' + job['title'] + '」已有绑定等待执行')
    records = [_new(manager, 'job_bind', encrypt_id=eid, title=jobs[eid]['title'], job_url=boss_jobs.job_url(eid)) for eid in ids]
    await _dispatch(manager, route, records)
    return [manager.db.get(KIND, r['id']) for r in records]


def window_open_db(db, now=None, platform='boss'):
    """执行时段：有运行中的任务时看运行中任务的时段；否则看暂停（未停止）任务的时段；都没有时按默认时段，不是不限。
    11-29 猎聘第 2 批终审 Important 3：按平台看——只看该平台的冷静期和该平台环境的任务（没有 environment_id 的旧记录按 BOSS）。"""
    from .task_policy import window_status_for  # 11-28 警告后降强度：代办同样只在执行时段上限内做；11-30 按平台取上限
    from .access import cooldown_end
    window_status = lambda schedule, now: window_status_for(platform, schedule, now)
    from .account_execution import BOSS_ENV
    from .sourcing_platform import adapter_for
    env = adapter_for(platform).environment_id
    members = [m for m in db.list('account_task') if m.get('environment_id', BOSS_ENV) == env]
    # 11-28 警告后降强度：硬风控冷静期内账号不做任何自动操作，代办保持排队。
    if (cooldown_end(db, now) if platform == 'boss' else cooldown_end(db, now, platform=platform)):return False
    running = [m for m in members if m.get('status') == 'running']
    pool = running or [m for m in members if m.get('status') == 'paused']
    # 11-30 管理员放宽猎聘时段做全流程验证：猎聘还没有运行中的任务时（绑定要先于启动任务）只按猎聘上限看，不再套默认的 18 点；BOSS 照旧按默认时段。
    if not pool:return window_status(None if platform == 'boss' else {'enabled': False}, now)['allowed']
    for member in pool:
        try:schedule = db.get('task', member['id'])['config'].get('schedule')
        except (FileNotFoundError, KeyError):schedule = None
        if window_status(schedule, now)['allowed']:return True
    return False


def closed_text(manager, platform='boss'):
    """window_open 不放行时给管理员的说明：硬风控冷静期内说明冷静期，否则是执行时段（含系统上限）。BOSS 不传平台，文字与原来相同。"""
    from .access import cooldown_end, cooldown_text
    if platform == 'boss':
        end = cooldown_end(manager.db)
        return cooldown_text(end) if end else '当前不在任务执行时段（BOSS 任务另受系统上限约束：'+__import__('cloakup.task_policy',fromlist=['x']).CEILING_TEXT+'）'
    from .sourcing_platform import adapter_for
    label = adapter_for(platform).label or platform;end = cooldown_end(manager.db, platform=platform)
    return cooldown_text(end, label) if end else f'当前不在任务执行时段（{label} 任务同样受系统上限约束：'+__import__('cloakup.task_policy',fromlist=['x']).CEILING_TEXT+'）'


def window_open(manager, now=None, platform='boss'):
    return window_open_db(manager.db, now) if platform == 'boss' else window_open_db(manager.db, now, platform=platform)


def budget_exhausted(manager, session=None, platform=None):
    """11-28 第二批 D：账号页面操作预算已用完时返回 'hour'／'day'，代办保持排队；否则 None。
    11-28 二批终审：剩下的不到 ACTION_HEADROOM 次也按不够处理，免得一条代办做到一半被拦。
    第 2 批 Task 1：看做代办的会话自己平台的预算（不传会话按 BOSS），与页面操作扣减同一个环境。"""
    account = getattr(manager, 'account_execution', None)
    from .sourcing_platform import adapter_of
    from .sourcing_platform import adapter_for
    kw = _env_kw((adapter_for(platform) if platform else adapter_of(session)).environment_id)
    # 11-28 警告后降强度：本小时整页跳转剩下不到 NAVIGATE_HEADROOM 次同样按不够处理（返回 'navigate'）。
    navigate = getattr(account, 'navigation_room', None)
    if navigate and not navigate(NAVIGATE_HEADROOM, **kw):return 'navigate'
    short = getattr(account, 'budget_shortfall', None)
    if short:return (short(ACTION_HEADROOM, **kw) or (None,))[0]
    budget = getattr(account, 'action_budget', None)
    return budget(**kw)['exhausted'] if budget else None


def _finish(manager, record, status, *, actor, error=None, result=None):
    record.update(status=status, finished_at=time.time(), error=error, result=result)
    manager.db.put(KIND, record['id'], record)
    if status == 'failed':log('state', type='browser_errand', step='failed', errand_id=record['id'], kind=record['kind'], actor=actor, reason=error)
    else:log('action', type='browser_errand', step='done', errand_id=record['id'], kind=record['kind'], actor=actor, reason=label(record))
    return record


def _pages(session):
    """代办用的页面模块：BOSS 照旧用 boss_jobs；其他平台用适配登记的 jobs 模块（liepin_jobs）。"""
    from .sourcing_platform import adapter_of
    adapter = adapter_of(session)
    return boss_jobs if adapter.platform == 'boss' else adapter.jobs


async def _to_chat(session):
    try:await session.navigate(_pages(session).CHAT_URL)
    except Exception as exc:log('error', type='browser_errand', step='return_failed', error_type=type(exc).__name__)


async def _platform_back(session):
    """11-30 猎聘外联演练终审 Important 6：BOSS 以外平台失败后回沟通页走平台自己的 _back（跳转前再查一次登录、验证、风险提示和弹窗；
    页面状态读不出来就不跳转，读取函数自己拒绝离开时同样不跳）。查到页面级问题照常报出；平台没有 _back 时退回直接跳转。"""
    back = getattr(_pages(session), '_back', None)
    if back is None:return await _to_chat(session)
    from .access import PlatformRiskNotice
    try:stuck = await back(session)
    except Exception as exc:
        if isinstance(exc, PlatformRiskNotice) or (isinstance(exc, SourcingError) and exc.error_level == 'page'):raise
        log('error', type='browser_errand', step='return_failed', error_type=type(exc).__name__);return
    if stuck is not None:log('state', type='browser_errand', step='return_skipped', reason='unreadable' if stuck == 'unreadable' else type(stuck).__name__)


async def _chat_blocker(session):
    """离开沟通页之前只读检查一次（约束 5）：跳转会丢掉输入框里未发送的草稿。掉登录、平台校验按页面级问题报出。"""
    pages = _pages(session)
    if pages is not boss_jobs:return await pages.chat_blocker(session)
    from . import page_health
    state = await page_health.check(session, 'chat')
    if state.get('reason') == 'login_required':raise SourcingError(boss_jobs.LOGIN,error_level='page',error_code='login_required')
    if state.get('reason') == 'verification_required':raise SourcingError(boss_jobs.CHALLENGE,error_level='page',error_code='verification_required')
    if state.get('has_draft'):return 'draft'
    if state.get('reason') == 'unreadable':return 'unreadable'
    return None


async def _page_problem(session):
    """绑定失败后核一次页面：掉登录或平台校验才算页面级问题。"""
    try:await boss_jobs._guard(session)
    except SourcingError as exc:return exc
    except Exception:return None
    return None


async def _run_one(manager, job, session, record, actor):
    """做一条代办；沟通页读不出来时不动页面、留着排队（返回 None）。"""
    try:blocked = await _chat_blocker(session)
    except SourcingError as exc:
        _finish(manager, record, 'failed', actor=actor, error=str(exc))
        manager.event(job, 'step', '浏览器代办未完成：' + label(record) + '（' + str(exc)[:80] + '）；页面需要管理员处理，任务停止')
        raise
    if blocked == 'unreadable':
        log('state', type='browser_errand', step='deferred', errand_id=record['id'], kind=record['kind'], actor=actor, reason='chat_unreadable')
        return None
    if blocked == 'draft':
        _finish(manager, record, 'failed', actor=actor, error=DRAFT)
        manager.event(job, 'step', '浏览器代办未完成：' + label(record) + '（沟通页有未发送的草稿，未离开页面）；只标记这一条，任务其他工作照常')
        return record
    record.update(status='running', started_at=time.time(), run_id=job.get('id'))
    record.pop('waiting', None)
    manager.db.put(KIND, record['id'], record)
    log('action', type='browser_errand', step='started', errand_id=record['id'], kind=record['kind'], actor=actor, reason=label(record))
    try:
        if record['kind'] == REHEARSAL:
            from .autopilot import run_outreach_rehearsal
            result = await run_outreach_rehearsal(manager, job, session, record);summary = result['summary']
        elif platform_of(record) != 'boss':
            result, summary = await _run_platform(manager, session, record)
        elif record['kind'] == 'job_list':
            outcome = await boss_jobs.read_published(session)
            manager.db.put(LIST, LIST_ID, {'id': LIST_ID, **outcome, 'errand_id': record['id']})
            result = {'jobs': len(outcome['jobs']), 'recommendable': outcome['option_count'], 'truncated': outcome['truncated']}
            summary = '读到 ' + str(len(outcome['jobs'])) + ' 个岗位，其中 ' + str(outcome['option_count']) + ' 个可在推荐页寻访' + ('；列表只读了第一页' if outcome['truncated'] else '')
        else:
            existing = _identified(manager).get(record['encrypt_id'])
            if existing and _complete(existing):
                result = {'case_id': existing['id'], 'already_bound': True};summary = '该岗位已绑定，未重复绑定'
            else:
                # 上次只建了档（读 JD 或生成计划草稿时失败、被中断）：接着用这份档案，不另建；地址里的岗位标识由绑定入口在建档前核对。
                outcome = await manager.bind_boss_job(job, session, record['job_url'], case_id=existing['id'] if existing else None, encrypt_id=record['encrypt_id'])
                result = {'case_id': outcome['case_id'], 'job_title': outcome['job_title']};summary = outcome['summary']
            await _to_chat(session)
    except asyncio.CancelledError:
        # 被停止：放回排队，下次重做（绑定前会先查是否已绑定，不会重复建档）。
        # 11-30 猎聘外联演练终审 Minor 11：演练不放回排队（否则任务恢复后自己又演练一批）：记为已取消，管理员要再演练就重新登记。
        if record['kind'] == REHEARSAL:_finish(manager, record, 'failed', actor=actor, error=REHEARSAL_CANCELLED)
        else:record.update(status='pending');manager.db.put(KIND, record['id'], record)
        raise
    except ActionBudgetExhausted as exc:
        # 11-28 二批终审：做到一半页面操作预算用完：放回排队，预算恢复后重做（绑定前会先查是否已绑定，不会重复建档）；不记失败。
        record.update(status='pending');manager.db.put(KIND, record['id'], record)
        log('state', type='browser_errand', step='deferred', errand_id=record['id'], kind=record['kind'], actor=actor, reason='action_budget', scope=exc.scope)
        if record['kind'] == REHEARSAL:_rehearsal_budget_wait(manager, [record], exc.scope, str(exc)[:120])
        manager.event(job, 'step', '浏览器代办暂缓：' + label(record) + '（' + str(exc)[:60] + '）；已放回排队，预算恢复后执行器在安全点重做，不需要处理')
        return None
    except Exception as exc:
        if platform_of(record) != 'boss':
            try:return await _platform_failed(manager, job, session, record, actor, exc)
            finally:_after_rebind(manager, record)
        # 12-24 issue #86：推荐牛人页空白（page_blank）同样是页面级问题，暂停整个 BOSS 任务。
        page = exc if isinstance(exc, SourcingError) and (str(exc) in (boss_jobs.LOGIN, boss_jobs.CHALLENGE) or getattr(exc, 'error_code', None) == 'page_blank') else None
        if page is None and record['kind'] == 'job_bind':page = await _page_problem(session)
        error = str(page or exc)[:300] or type(exc).__name__
        _finish(manager, record, 'failed', actor=actor, error=error)
        manager.event(job, 'step', '浏览器代办未完成：' + label(record) + '（' + error[:80] + '）；' + ('页面需要管理员处理，任务停止' if page else '只标记这一条，任务其他工作照常'))
        if page:raise page from exc
        await _to_chat(session)
        return record
    _finish(manager, record, 'done', actor=actor, result=result)
    _after_rebind(manager, record)
    manager.event(job, 'step', '浏览器代办已完成：' + label(record) + '；' + summary)
    if isinstance(result, dict) and result.get('must_have_drafts'):
        manager.event(job, 'step', DRAFTS_READY.format(n=result['must_have_drafts'], platform=PLATFORM_NAMES.get(platform_of(record), platform_of(record))))
    return record


def _after_rebind(manager, record):
    """12-12 账号交接 §5.8：这条绑定代办在交接后重新绑定了职位（读 JD 之后、不论成败）：全部岗位都绑好时系统自动验收发布，不恢复任务。
    放在代办做完之后，免得验收草案取的是读 JD 之前的岗位快照、发布时又因岗位事实变了被拒。"""
    hook = getattr(manager, 'maybe_handover_release', None)
    if record.get('handover_rebound') and callable(hook):hook(platform_of(record))


async def _run_platform(manager, session, record):
    """BOSS 以外平台的代办（只读页面、写本地）：读职位列表；绑定时重读一次列表，核对职位仍在发布后给工作台岗位记下这个职位。
    读取函数自己回沟通页；页面级问题由它报出。返回 (result, summary)。"""
    platform = platform_of(record)
    if record['kind'] == 'jd_read':
        case = manager.cases.load(record['case_id']);current = case.get('platform_job') if isinstance(case.get('platform_job'), dict) else {}
        if current.get('platform') != platform or current.get('encrypt_id') != record['encrypt_id']:raise SourcingError('岗位绑定的职位已变，未读取 JD；请在岗位页重新登记')
        jd = await _read_jd(manager, session, case, record, strict=True)
        result = {'case_id': case['id'], 'jd_read': True, 'lines': jd['lines']}
        return result, '岗位「' + str(case.get('job', {}).get('label') or case['id'][:8]) + '」已读取 JD（' + str(jd['lines']) + ' 行）' + await _draft_must_haves(manager, case, record, result)
    if record['kind'] == 'search_options':return await _read_search_options(manager, session, record)
    outcome = await _pages(session).read_published(session)
    manager.db.put(LIST, platform, {'id': platform, **outcome, 'errand_id': record['id']})
    if record['kind'] == 'job_list':
        return {'jobs': len(outcome['jobs']), 'truncated': outcome['truncated']}, '读到 ' + str(len(outcome['jobs'])) + ' 个正在发布的职位' + ('；列表只读了第一页' if outcome['truncated'] else '')
    job = next((j for j in outcome['jobs'] if j.get('encrypt_id') == record['encrypt_id']), None)
    if job is None:raise SourcingError('职位已不在正在发布的职位列表里，未绑定；请刷新职位列表后重新选择')
    case = manager.cases.load(record['case_id'])
    current = case.get('platform_job') if isinstance(case.get('platform_job'), dict) else {}
    if current.get('platform') == platform and current.get('encrypt_id') != record['encrypt_id']:raise SourcingError('岗位已绑定另一个职位「' + str(current.get('title')) + '」，未重复绑定')
    taken = _bound(manager, platform).get(record['encrypt_id'])
    if taken and taken['id'] != case['id']:raise SourcingError('职位已绑定到另一个岗位，未重复绑定')
    case['platform_job'] = {'platform': platform, 'encrypt_id': job['encrypt_id'], 'title': job['title'], 'city': job.get('city', ''), 'bound_at': time.time(), 'errand_id': record['id']}
    rebound = case.pop('needs_rebind', None)  # 12-12 账号交接 §5.8：交接后在新账号里重新绑定（经 CaseStore.save 换版本号，执行器的 needs_rebind 门槛随之失效）
    manager.cases.save(case)
    log('state', type='browser_errand', step='platform_job_bound', errand_id=record['id'], case_id=case['id'], platform=platform, actor='admin', reason='管理员登记的职位绑定')
    if rebound:
        log('state', type='account_handover', step='rebind', platform=platform, case_id=case['id'], errand_id=record['id'], actor='admin', reason='admin_rebind')
        record['handover_rebound'] = True  # 这条代办做完（含读 JD）后由 _run_one 看要不要发起交接后的自动验收发布（_after_rebind）
    record['platform_job_bound'] = True  # 之后读 JD 遇到页面级问题时，失败原因写明职位已绑定（_platform_failed）
    summary = '岗位「' + str(case.get('job', {}).get('label') or case['id'][:8]) + '」已绑定职位「' + job['title'] + '」'
    jd = await _read_jd(manager, session, case, record)
    result = {'case_id': case['id'], 'job_title': job['title'], 'jd_read': jd['ok']}
    if jd['ok']:return result, summary + '，已读取 JD（' + str(jd['lines']) + ' 行）' + await _draft_must_haves(manager, case, record, result)
    result['jd_note'] = JD_MISSING + '（' + jd['error'][:80] + '）'
    return result, summary + '；' + result['jd_note']


async def _read_search_options(manager, session, record):
    """读找人页条件选项并保存；这次没读到的项保留上次的值、记进 missing。"""
    from .liepin_search import OPTION_FIELDS
    from .liepin_search_plan import OPTIONS_KIND, options
    from .sourcing_platform import adapter_of
    platform = platform_of(record)
    fields = await adapter_of(session).recommend.read_options(session)
    if not fields:raise SourcingError('找人页的条件选项一项都没读到，保留以前读到的', error_level='item', error_code='read_timeout')
    missing = [k for k in OPTION_FIELDS if not fields.get(k)]
    manager.db.put(OPTIONS_KIND, platform, {'id': platform, 'at': time.time(), 'fields': {**(options(manager.db).get('fields') or {}), **fields}, 'missing': missing})
    log('state', type='browser_errand', step='search_options_read', errand_id=record['id'], platform=platform, actor='admin', reason='读取找人页条件选项', read=sorted(fields), missing=missing)
    return {'read': len(fields), 'missing': missing}, '读到 ' + str(len(fields)) + ' 项条件的选项' + ('，' + str(len(missing)) + ' 项没读到' if missing else '')


async def _read_jd(manager, session, case, record, strict=False):
    """读职位详情（JD）写进岗位快照（CaseStore.bind_job）。页面级问题（登录、验证、风险提示、弹窗）照常报出。
    其他失败（详情页没读出职位要求、读取出错、页面操作预算不够）：strict（补读代办）时按单条失败报出；绑定时返回 ok=False，不撤销绑定。"""
    from .access import PlatformRiskNotice
    try:
        # 读详情要 2 次整页跳转（去详情页、回沟通页）；余量不够就不去，免得去了详情页回不来沟通页（fix round 1：补读也查）。
        # 绑定时按 JD 未读到记下（绑定照样成立）；补读时按预算等待放回排队（ActionBudgetExhausted，不记失败）。
        from .sourcing_platform import adapter_of
        from .account_execution import _budget_clock
        room = getattr(getattr(manager, 'account_execution', None), 'navigation_room', None)
        if room and not room(2, **_env_kw(adapter_of(session).environment_id)):raise ActionBudgetExhausted('navigate', _budget_clock(time.time())[2], need=2)
        snapshot = await _pages(session).read_job_detail(session, record['encrypt_id'])
        if not (isinstance(snapshot, dict) and snapshot.get('title') and snapshot.get('requirements')):raise SourcingError('详情页没有读出职位名或职位要求')
        # bind_job 对猎聘岗位的副作用：岗位名改成职位名（label）、修订号加一、stage 设为 greeting_draft、已有候选人上下文失效。
        # 本批猎聘不做发布验收，暂无影响；第 3 批去掉发布豁免前须在发布闸下重新审视（修订号变化会不会让岗位验收失效、改名是否合适）。
        manager.cases.bind_job(case, snapshot)
    except Exception as exc:
        if isinstance(exc, PlatformRiskNotice) or (isinstance(exc, SourcingError) and exc.error_level == 'page'):raise
        if strict and isinstance(exc, ActionBudgetExhausted):raise
        error = str(exc)[:120] or type(exc).__name__
        log('state', type='browser_errand', step='jd_unread', errand_id=record['id'], case_id=case['id'], platform=platform_of(record), actor='admin', reason=error)
        if strict:raise SourcingError(JD_MISSING + '（' + error + '）') from exc
        return {'ok': False, 'error': error, 'lines': 0}
    lines = len(str(snapshot.get('requirements') or '').splitlines())
    log('state', type='browser_errand', step='jd_read', errand_id=record['id'], case_id=case['id'], platform=platform_of(record), actor='admin', reason='读取职位 JD 写进岗位快照', line_count=lines)
    return {'ok': True, 'error': None, 'lines': lines}


async def _draft_must_haves(manager, case, record, result):
    """JD 写进岗位快照后拆必须项草稿，存 job_sourcing.must_have_drafts（不改 must_haves、不参与初筛）。
    生成失败（模型不可用、没拆出条件等）绝不让代办失败：结果写明可在岗位页重试，已有草稿保持不动。返回追加到摘要的文字。"""
    from . import screening, job_sourcing
    try:
        job_sourcing.raw_profile(case)  # 先备好配置再调模型（fix round 1）：不校验，不在猎聘岗位上跑 BOSS 的首聊、推荐条件校验；备不出来就不调模型
        drafts = await screening.draft_from_jd(manager, case)
        # 终审 Minor 10：传进来的岗位在读 JD、调模型之前载入，期间可能已被改过（管理员保存必须项等）：重新载入，只合入草稿这一项。
        current = manager.cases.load(case['id'])
        current['job_sourcing'] = {**job_sourcing.raw_profile(current), job_sourcing.DRAFTS: drafts}
        if not drafts:current['job_sourcing'].pop(job_sourcing.DRAFTS)
        manager.cases.save(current)
    except Exception as exc:
        log('state', type='browser_errand', step='must_have_draft_failed', errand_id=record['id'], case_id=case['id'], platform=platform_of(record), actor='system', reason=str(exc)[:200] or type(exc).__name__)
        result['draft_note'] = DRAFTS_MISSING
        return '；' + DRAFTS_MISSING
    log('state', type='browser_errand', step='must_have_drafted', errand_id=record['id'], case_id=case['id'], platform=platform_of(record), actor='system', reason='由 JD 生成必须项草稿，等管理员核对保存', count=len(drafts))
    result['must_have_drafts'] = len(drafts)
    return '，生成 ' + str(len(drafts)) + ' 条必须项草稿' if drafts else ''


async def _platform_failed(manager, job, session, record, actor, exc):
    """BOSS 以外平台的代办失败：页面级问题（登录、验证、风险提示、弹窗）标记这一条后向上抛出，不再跳转；其他只标记这一条，回沟通页。"""
    from .access import PlatformRiskNotice
    page = isinstance(exc, PlatformRiskNotice) or (isinstance(exc, SourcingError) and exc.error_level == 'page')
    error = str(exc)[:300] or type(exc).__name__
    if page and record.get('platform_job_bound'):error = BOUND_NOTE + '（' + error[:200] + '）'
    _finish(manager, record, 'failed', actor=actor, error=error)
    manager.event(job, 'step', '浏览器代办未完成：' + label(record) + '（' + error[:80] + '）；' + ('页面需要管理员处理，任务停止' if page else '只标记这一条，任务其他工作照常'))
    if page:raise exc
    # 11-30 Task 3：读取函数（read_published、read_job_detail）出错也自己回沟通页；已在沟通页就不再整页跳转一次。
    if not str(getattr(getattr(session, 'page', None), 'url', '') or '').startswith(_pages(session).CHAT_URL):await _platform_back(session)
    return record


async def run_pending(manager, job, session, *, limit=None, actor, ids=None, binds=None, kinds=None):
    """依次做排队的代办：limit 条为止；ids 只做这些记录；binds 限制绑定条数；kinds 只做这几类。只做与会话同平台的记录。沟通页读不出来就停，留着排队。"""
    from .sourcing_platform import platform_of as session_platform
    done = [];bound = 0
    for record in _queue(manager.db, session_platform(session)):
        if limit is not None and len(done) >= limit:break
        if kinds is not None and record['kind'] not in kinds:continue
        if ids is not None and record['id'] not in ids:continue
        if record['kind'] == 'job_bind' and binds is not None:
            if bound >= binds:continue
            bound += 1
        if manager.db.get(KIND, record['id'])['status'] != 'pending':continue
        outcome = await _run_one(manager, job, session, record, actor)
        if outcome is None:break
        done.append(outcome)
    return done


async def at_safe_point(manager, job, session):
    """执行器每轮开始（含待机）调用：有代办、执行时段内、未被管理员接管、浏览器没有被诊断或环境检查占用时，做一条。
    12-01 3a Task 1 修正轮 1：不做首聊演练；演练只走 rehearsal_at_safe_point（有 can_send 闸、每轮一条）。"""
    return await _at_safe_point(manager, job, session, kinds=set(KINDS) - {REHEARSAL})


async def read_errands_at_safe_point(manager, job, session):
    """只读接入平台的执行器调用：同 at_safe_point，但只做读取类代办（READ_KINDS：读职位列表、绑定职位，都只读页面、写本地）。"""
    return await _at_safe_point(manager, job, session, kinds=READ_KINDS)


async def rehearsal_at_safe_point(manager, job, session):
    """11-30 猎聘外联演练 Task 6：只读接入平台的执行器每轮在读取类代办之后调用，做一条首聊演练（同样的时段、风险、页面预算、诊断锁闸）。
    12-01 3a 设计 5.1：可写但不首聊的平台同样做演练。12-02 第 3b 批 Task 8：平台放开首聊后演练仍可用（不开聊、不占首聊额度，打开详情照常计入当天看资料上限）；
    闸改为看平台有没有演练链路（recommend.read_greetings，与 request_rehearsal 同一判断）：BOSS 没有，照旧不碰队列。
    岗位的任务现在不能操作页面（暂停、时段外、休息、预算、规划中，can_send 不放行）就保持排队并写明原因。"""
    from .sourcing_platform import adapter_of
    db = getattr(manager, 'db', None);adapter = adapter_of(session)
    if db is None or not hasattr(db, 'list') or not hasattr(adapter.recommend, 'read_greetings'):return []
    queued = [r for r in _queue(db, adapter.platform) if r['kind'] == REHEARSAL]
    if not queued:return []
    can_send = getattr(getattr(manager, 'account_execution', None), 'can_send', None)
    ready = [r for r in queued if can_send is None or can_send(r.get('case_id'), **_env_kw(adapter.environment_id))]
    if not ready:
        reason = (adapter.label or adapter.platform) + '任务现在不能操作页面（暂停、执行时段外、休息、页面预算或规划中），演练保持排队；条件满足后执行器在安全点处理'
        _wait(manager, [r for r in queued if (r.get('waiting') or {}).get('reason') != reason[:300]], reason, actor='system')
        return []
    return await _at_safe_point(manager, job, session, kinds={REHEARSAL}, ids={ready[0]['id']})


async def _at_safe_point(manager, job, session, kinds=None, ids=None):
    from .sourcing_platform import platform_of as session_platform
    db = getattr(manager, 'db', None)
    if db is None or not hasattr(db, 'list'):return []
    settle(manager)
    platform = session_platform(session);queued = [r for r in _queue(db, platform) if kinds is None or r['kind'] in kinds]
    if not queued:return []
    if job.get('manual_takeover') or job.get('pause_requested'):return []
    if not (_maintenance(kinds) and not _cooling(manager, platform)) and not window_open(manager, platform=platform):
        # 11-29 猎聘第 2 批终审 Important 3：BOSS 以外平台记下没做的原因（本平台冷静期或时段外），界面和等待超时待办能看到；原因没变不重复写。
        if platform != 'boss':
            reason = closed_text(manager, platform) + '；代办保持排队'
            _wait(manager, [r for r in queued if (r.get('waiting') or {}).get('reason') != reason[:300]], reason, actor='system')
        return []
    held = _platform_hold(manager, platform)
    if held:
        # 11-29 审阅修复 A4：本平台有未确认的风险提示或页面问题暂停（例如待机的执行器）：不做，记下原因；原因没变不重复写。
        reason = held + '；代办保持排队'
        _wait(manager, [r for r in queued if (r.get('waiting') or {}).get('reason') != reason[:300]], reason, actor='system')
        return []
    short = budget_exhausted(manager, session)
    if short:
        # 12-16 issue #13：演练因页面预算不够没做时原来不留原因，页面上一直“排队中”；其他代办的等待原因由 _hold_for_budget 记。
        _rehearsal_budget_wait(manager, [r for r in queued if r['kind'] == REHEARSAL and (ids is None or r['id'] in ids)], short)
        return []
    lock = getattr(manager, '_browser_diagnostic_lock', None)
    if lock is None:lock = manager._browser_diagnostic_lock = asyncio.Lock()
    preflight = getattr(manager, 'preflight_task', None)
    if lock.locked() or (preflight is not None and not preflight.done()):return []
    async with lock:
        return await run_pending(manager, job, session, limit=1, actor='executor', kinds=kinds, ids=ids)


def _cooling(manager, platform):
    from .access import cooldown_end
    return cooldown_end(manager.db) if platform == 'boss' else cooldown_end(manager.db, platform=platform)


async def maintenance_at_safe_point(manager, job, session):
    """12-06：执行器在执行时段外等待时调用，只做岗位维护代办（MAINTENANCE_KINDS）；其余闸同 _at_safe_point。"""
    return await _at_safe_point(manager, job, session, kinds=MAINTENANCE_KINDS)


def _schedule_leftovers(manager, platform, session, left, progressed):
    """12-25 现场（第三个猎聘绑定排队一整夜）：一次直接运行有绑定条数上限，起运行时又清掉了整个队列的等待信息，做完一批后剩下的没人再排。
    这里给剩下的写明下次时间：预算不够排到下个整点后，预算还够就过几分钟再起一次（都由 resume_due 起，照旧过各道闸）。
    这次做成或做失败了至少一条就把自动续做次数清零（队列只会变短，不会没完没了）；一条都没做、又不是预算问题的交还管理员。返回写进运行摘要的话。"""
    if progressed:
        for record in left:
            current = manager.db.get(KIND, record['id'])
            if current.pop('auto_resumes', None) is not None:manager.db.put(KIND, current['id'], current)
    reason = _hold_for_budget(manager, platform, session, actor='system')
    if reason:return reason
    if not progressed:
        reason = '沟通页暂时读不出来，这次没有处理；请查看执行浏览器后在岗位导入页点“继续处理”'
        _wait(manager, left, reason, actor='system');return reason
    at = time.time() + jitter(AUTO_RESUME_DELAY);reason = '一次只做几条；约 ' + _clock(at) + ' 系统自动接着做，不用再点'
    _wait(manager, left, reason, actor='system', next_at=at, auto=True)
    return reason


async def run_direct(manager, job, session):
    """执行器未运行时的一次 BOSS 操作：只做开始时已排队的代办，且最多 DIRECT_BINDS 个绑定；时段外不操作网站。"""
    settle(manager)
    from .sourcing_platform import platform_of as session_platform
    if session_platform(session) != 'boss':return await _run_direct_platform(manager, job, session, session_platform(session))
    snapshot = [r['id'] for r in _queue(manager.db, 'boss')];job['errand_snapshot'] = snapshot
    maintenance = _maintenance({r['kind'] for r in _queue(manager.db, 'boss') if r['id'] in snapshot}) and not _cooling(manager, 'boss')  # 12-06：岗位维护不受时段限制
    if not maintenance and not window_open(manager):
        return {'status': 'succeeded', 'summary': closed_text(manager) + '，未操作网站；' + str(len(snapshot)) + ' 条代办保持排队。', 'errand_ids': []}
    held = _platform_hold(manager, 'boss')
    if held:
        _wait(manager, [r for r in _queue(manager.db, 'boss') if r['id'] in snapshot], held + '；代办保持排队', actor='system')
        return {'status': 'succeeded', 'summary': held + '，未操作网站；' + str(len(snapshot)) + ' 条代办保持排队。', 'errand_ids': []}
    if budget_exhausted(manager, session):
        # 12-18：本小时的整页跳转或页面操作不够；原因与时刻写在代办上（界面显示），本小时的到点由系统接着做。
        reason = _hold_for_budget(manager, 'boss', session)
        return {'status': 'succeeded', 'summary': (reason or _shortfall_text(budget_exhausted(manager, session)) + '，未操作网站') + '；' + str(len(snapshot)) + ' 条代办保持排队。', 'errand_ids': []}
    done = await run_pending(manager, job, session, actor='admin', ids=set(snapshot), binds=DIRECT_BINDS)
    failed = [r for r in done if r['status'] == 'failed'];left = [r for r in _queue(manager.db, 'boss') if r['id'] in snapshot]
    summary = '已处理 ' + str(len(done)) + ' 条浏览器代办' + ('，' + str(len(failed)) + ' 条未完成：' + '；'.join(label(r) + '（' + (r.get('error') or '')[:60] + '）' for r in failed) if failed else '，全部完成' if done else '')
    if left:summary += '；还有 ' + str(len(left)) + ' 条在排队：' + _schedule_leftovers(manager, 'boss', session, left, bool(done))
    return {'status': 'failed' if failed else 'succeeded', 'summary': summary + '；平台内容未修改。', 'errand_ids': [r['id'] for r in done]}


async def _run_direct_platform(manager, job, session, platform):
    """BOSS 以外平台的直接代办（liepin_errand，裁定 R3）：只做开始时已排队的本平台读取类代办（READ_KINDS），被账号级闸拦下就不碰页面、留着排队。
    一次最多做 direct_binds(platform) 个绑定（11-29 审阅修复 A5；猎聘每个绑定要重读职位列表并读职位详情，共 4 次整页跳转，只做 1 个）。"""
    snapshot = [r['id'] for r in _queue(manager.db, platform) if r['kind'] in READ_KINDS];job['errand_snapshot'] = snapshot
    reason = _platform_blocker(manager, platform, session, budget=False)
    if reason:
        _wait(manager, [r for r in _queue(manager.db, platform) if r['id'] in snapshot], reason + '；代办保持排队', actor='system')
        return {'status': 'succeeded', 'summary': reason + '，未操作网站；' + str(len(snapshot)) + ' 条代办保持排队。', 'errand_ids': []}
    reason = _hold_for_budget(manager, platform, session, actor='system')
    if reason:return {'status': 'succeeded', 'summary': '没有在 ' + (PLATFORM_NAMES.get(platform) or platform) + ' 上执行：' + reason + '；' + str(len(snapshot)) + ' 条代办保持排队。', 'errand_ids': []}
    done = await run_pending(manager, job, session, actor='admin', ids=set(snapshot), binds=direct_binds(platform), kinds=READ_KINDS)
    failed = [r for r in done if r['status'] == 'failed'];left = [r for r in _queue(manager.db, platform) if r['id'] in snapshot]
    summary = '已处理 ' + str(len(done)) + ' 条浏览器代办' + ('，' + str(len(failed)) + ' 条未完成：' + '；'.join(label(r) + '（' + (r.get('error') or '')[:60] + '）' for r in failed) if failed else '，全部完成' if done else '')
    if left:summary += '；还有 ' + str(len(left)) + ' 条在排队（一次直接运行最多做 ' + str(direct_binds(platform)) + ' 个绑定，整页跳转有上限）：' + _schedule_leftovers(manager, platform, session, left, bool(done))
    return {'status': 'failed' if failed else 'succeeded', 'summary': summary + '；只读页面，平台内容未修改。', 'errand_ids': [r['id'] for r in done]}


async def after_run(manager, job):
    """代办运行结束后：运行期间新登记的代办（不在开始时的快照里）不能被丢下——浏览器空闲、在执行时段内就再起一次（同样有上限）。"""
    if 'errand_snapshot' not in job:
        # 浏览器没起来（如授权未通过），这次运行根本没碰代办：不续跑，否则会无上限地反复启动浏览器（11-26 现场）。
        log('state', type='browser_errand', step='follow_up_skipped', actor='system', reason='run_never_reached_queue');return None
    from .workbench import ERRAND_MODES
    platform = next((k for k, v in ERRAND_MODES.items() if v == job.get('mode')), None)
    if platform:
        # 裁定 R3：猎聘直接代办运行期间新登记的读取类代办，本平台空闲就再起一次（同样过账号级闸，被拦就留着排队并写明原因）。
        from .sourcing_platform import busy_on
        late = [r for r in _queue(manager.db, platform) if r['kind'] in READ_KINDS and r['id'] not in job['errand_snapshot']]
        if not late or busy_on(manager, platform):return None
        return await _dispatch(manager, 'direct', late, platform)  # 预算不够时 _dispatch 写明原因与时刻、不起运行
    late = [r for r in _queue(manager.db, 'boss') if r['id'] not in job['errand_snapshot']]  # 其他平台的代办由该平台执行器做，不为它起 BOSS 运行
    from .sourcing_platform import busy_on
    if not late or busy_on(manager, 'boss') or not ((_maintenance({r['kind'] for r in late}) and not _cooling(manager, 'boss')) or window_open(manager)):return None  # 终审 Minor 8：只看 BOSS 的运行，猎聘执行器在跑不挡；12-06 岗位维护不受时段限制
    if _hold_for_budget(manager, 'boss', actor='system'):return None  # 12-18：预算不够不起空转的运行，到点由 resume_due 接着做
    try:return await manager.create({'mode': 'boss_errand', 'params': {}})
    except ValueError as exc:
        log('state', type='browser_errand', step='follow_up_skipped', actor='system', reason=str(exc)[:200]);return None
