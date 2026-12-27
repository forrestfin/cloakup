"""Persistent operator inbox; reminders never authorize candidate sends."""
import copy,hashlib,json,threading,time,re
from pathlib import Path
from .autonomy import intent_labels,day_key
from .access import risk_record_level
from .faq import question_topic
from .answering import answer_question
from .sourcing_platform import adapter_for
from . import account_handover as AH

# 自动恢复失败原因（任务状态历史里的 auto_resume_failed:<code>）→ 给管理员的处理说明。
AUTO_RESUME_FAILURES={
    'release_changed':'执行代码或模型更新后，已发布版本的验收签名不再匹配，按发布规则不能直接启动。请在 Agent 工作空间重新建立草案、完成隔离验收并发布，然后恢复任务。',
    'release_not_validated':'该任务的发布版本尚未通过完整隔离验收。请在 Agent 工作空间验证并发布，然后恢复任务。',
    'release_diverged':'生效版本除常见问题外与已验收版本不一致。请重新建立草案、验证并发布，然后恢复任务。',
    'environment_check_failed':'服务重启后的环境检查未通过。请在执行环境 → 环境检查查看失败项，处理后恢复任务。',
    'account_handover_in_progress':'账号交接正在进行（暂停任务、存档旧登录资料、写库或回滚）：期间不启动该平台的任何任务。交接进入“等待新账号登录”后这一限制自动解除，再按交接待办登录、重新绑定岗位。',
    'account_handover':'账号已交接，交接前发布的版本作废：请在新账号里读职位列表、在岗位页重新绑定全部岗位，系统随后自动验收发布；发布后任务不会自动恢复，确认新账号正常后在任务页点继续。',
    'job_not_validated':'任务里有岗位的隔离验收已失效（岗位或必须项改动后需要重新验收），按发布规则不能直接启动。请在 Agent 工作空间重新验收这些岗位，然后恢复任务。',
}

def release_waiting(member):
    """11-28 第二批 A：任务是否因“版本变了”被系统挡下、等代码更新后的自动发布由系统恢复：服务重启后自动恢复失败（release_changed），
    或执行器看护重启时被 release_changed 拒绝而停止。管理员暂停／停止、平台风险提示暂停、页面问题暂停（由页面自愈恢复）都不算。"""
    last=((member or {}).get('history') or [{}])[-1]
    if not member or member.get('status')!='paused' or last.get('actor')!='system':return False
    return last.get('reason')=='auto_resume_failed:release_changed' or last.get('reason')=='auto_restart_exhausted' and (member.get('auto_restart') or {}).get('exhausted')=='release_changed'


def risk_unacknowledged(member,acknowledged_at=None):
    """11-28 二批终审：成员记录上的平台风险提示晚于管理员最后一次恢复（以及 acknowledged_at，管理员点继续的时间）：系统不得自己恢复这个任务。"""
    risk=(member or {}).get('platform_risk') or {}
    if not risk.get('at'):return False
    admin=max([h.get('at',0) for h in (member or {}).get('history') or [] if h.get('status')=='running' and h.get('actor')=='admin']+[acknowledged_at or 0])
    return risk['at']>admin


def _auto_release_note(db,task_id):
    """release_changed 待办后面补一句代码更新后自动验收发布的进展：正在进行，或为什么没有自动发布。"""
    try:record=db.get('auto_release',task_id)
    except FileNotFoundError:return ''
    from .agent_workspace import runtime_signature,task_platform
    if record.get('runtime')!=runtime_signature(task_platform(db,task_id)):return ''
    # 服务在流程中途重启时记录会停在 running：超过 1 小时没有进展就不再说“正在进行”。
    if record.get('result')=='running' and time.time()-(record.get('updated_at') or 0)<3600:return '系统正在自动验收发布（只换了执行代码、内容未变），通过后自动恢复任务，可先等待。'
    if record.get('result')=='content_changed':return '系统没有自动验收发布：'+str(record.get('reason') or '内容与生效版本不一致')+'。'
    return ''


def answered(person,reply_id):
    """这条来信已有实质回答送达（以回执为准）。"""
    from .decision_runtime import answer_sent
    return answer_sent(person,reply_id,statuses=('sent',))

# 让管理员在执行浏览器里点击、输入时，说明怎样拿到控制权（noVNC 默认只读）。
# 12-02 管理员：执行浏览器画面经工作台端口查看，链接按平台生成（browser_view.browser_url）。
# 12-09 Windows 专用机不提供画面：改为指向专用机桌面上该平台的浏览器窗口（browser_view.where_to_operate／desk_hint）。
def browser_control(platform='boss'):
    from .browser_view import where_to_operate
    from .sourcing_platform import adapter_for
    return where_to_operate(adapter_for(platform),control=True)
def browser_view_url(platform='boss',*,control=False):
    from .browser_view import browser_url,desk_hint
    from .sourcing_platform import adapter_for
    return browser_url(adapter_for(platform),control=control) or desk_hint(adapter_for(platform))

# 会话被隔离超过这么久仍打不开，才提醒管理员（之前一直由系统自动重试）。
ISOLATED_TODO_SECONDS = 24 * 3600
# 岗位变更排队超过这么久仍未到执行器安全点才提醒；同一岗位当天推荐页入口失败达到这么多次才提醒。
JOB_CHANGE_STUCK_SECONDS = 30 * 60
OUTREACH_BLOCKED_DEFERRALS = 3
SCREENING_UNAVAILABLE_FAILURES = 3

# 只能由真实状态解除的待办：手动关闭会让没解决的问题从列表里消失。其余待办写一句说明即可手动关闭（页面按 manual_close 显示按钮）。
# 11-28 外挂警告加固 B：平台风险提示待办按级别写（hard：反自动化类警告，恢复后当天和次日都不首聊）。
RISK_KIND={'general':'','hard':'（这是反自动化类警告，平台可能认为账号在用外挂或第三方工具）'}
RISK_NEED={'general':'请在执行浏览器查看账号状态','hard':'建议先人工登录 BOSS，查看账号状态和平台通知（是否有违规、限制或封禁记录）'}
RISK_HOLD={'general':'恢复后今天不再首聊，只收件和回复，明天恢复正常首聊。','hard':'恢复后今天和明天都不首聊，只收件和回复，后天恢复正常首聊。'}


# 12-24 issue #86：BOSS 的登录失效、要求验证、一般风险提示（一次“账号异常”）恢复后低速到次日 24 点。
INCIDENT_HOLD=('恢复后先只读核对一轮，再低速运行到次日 24 点：不首聊、收件和回复都放慢，滚动补找漏掉的来信也暂停；这期间请每天人工登录 BOSS 看一遍来信，以免回复太晚。'
               '多个 BOSS 任务要各自点“继续”。')


def _incident_todo(db,member,risk,idle):
    """BOSS 登录失效、要求人工验证的待办：发生了什么、第几次、要人做什么。返回 (标题, 正文)。"""
    from .account_incident import current
    from .daily_report import report_timezone
    from datetime import datetime
    doc=current(db);at=risk.get('at') or doc.get('last_seen_at') or time.time();count=doc.get('count') or 0
    when=datetime.fromtimestamp(at,report_timezone()).strftime('%m-%d %H:%M')
    what='BOSS '+str(risk.get('text') or '登录失效')+'（'+when+('，第 '+str(count)+' 次账号异常' if count else '')+'）'
    return ('BOSS 账号异常，任务已停止' if not idle else 'BOSS 账号异常（当时任务没有在运行）',
            what+('。系统已立即暂停 BOSS 任务并结束本次执行' if not idle else '，当时这个任务没有在运行。系统已停止当时的浏览器操作，任务保持原状态')+'，不会自动恢复；可能是平台踢下线，也可能只是登录过期，系统分不出来。'
            '需要：'+_cooldown_note(db,risk)+browser_control()+'登录 BOSS，查看账号状态和平台通知，再到任务页点“继续”；'+INCIDENT_HOLD+'任务恢复运行后此待办自动关闭。')


def _blank_todo(db,members):
    """12-24 issue #86：BOSS 页面空白暂停的待办正文、暂停时刻、系统下次再看的时刻（不再看时为 None）。"""
    from .autopilot import BLANK_CAPS
    from .page_health import NAMES,REASON_TEXT,blank_doc
    from .daily_report import report_timezone
    from datetime import datetime
    doc=blank_doc(db);at=max(m['history'][-1]['at'] for m in members)
    if doc.get('paused_at')!=at:doc={**doc,'result':'waiting','next_at':at+7200}
    clock=lambda ts:datetime.fromtimestamp(ts,report_timezone()).strftime('%m-%d %H:%M')
    waiting=doc.get('result') in ('waiting','checking')
    text=('BOSS '+NAMES.get(doc.get('kind'),'页面')+(REASON_TEXT.get(doc.get('cause')) or '一直空白')+'，系统刷新后仍不正常，已于 '+clock(at)+' 暂停 BOSS 任务（收件和回复也停），没有发送任何消息。')
    manual=browser_control()+'看一下页面和账号状态，正常后在任务页点“继续”；任务恢复运行后此待办自动关闭。'
    if not waiting:return text+'系统不再自动检查：'+(BLANK_CAPS.get(doc.get('why')) or str(doc.get('why') or '仍不正常'))+'。需要：'+manual,at,None
    return (text+'系统约 '+clock(doc['next_at'])+' 后、在执行时段内再看一次（最多刷新 1 次），正常就自动恢复；仍不正常会在这里写明，等您处理。'
            +('现在恢复任务会被拒绝（'+doc['blocked']+'），处理后系统才会再看。' if doc.get('blocked') else '')
            +'如果这期间重启过服务、执行浏览器没开着，系统不会自动检查。不想等可以'+manual),at,doc['next_at']


def _cooldown_note(db,risk,platform='boss'):
    """11-28 警告后降强度：硬风控待办写明冷静期到哪天结束（期间任何启动／恢复都被拒绝）；一般风控没有冷静期。
    11-29 Fix round 2：冷静期按账号算（access.cooldown_end：账号级记录和各任务成员记录里最晚的一个），后来的硬风控顺延后待办跟着写新日期；
    账号在冷静期内时，只记了一般风控的任务同样写明（它的启动／恢复一样被拒绝）。冷静期已过、这条记录是硬风控的，照旧写当时的结束日。"""
    from .access import cooldown_text,cooldown_end,risk_cooldown_until
    if platform!='boss':  # 11-29 第 2 批 Task 9：猎聘按自己平台的冷静期，写明人工登录猎聘
        end=cooldown_end(db,platform=platform) or (cooldown_end(db,0,platform=platform) if risk_cooldown_until(risk) else None)
        return cooldown_text(end,adapter_for(platform).label)+'。冷静期满后恢复前，' if end else ''
    end=cooldown_end(db) or (cooldown_end(db,0) if risk_cooldown_until(risk) else None)
    return cooldown_text(end)+'。冷静期满后恢复前，' if end else ''


def _env_platform(member):
    """任务成员所在平台：按 environment_id 对照登记的适配（没有 environment_id 的旧记录、找不到的按 BOSS）。"""
    from .account_execution import BOSS_ENV
    from .sourcing_platform import registered
    env=(member or {}).get('environment_id',BOSS_ENV)
    return next((a.platform for a in registered() if a.environment_id==env),'boss')


def label_platform_todos(desired,members,cases,runs,errands):
    """11-29 猎聘第 2 批 Task 9：属于其他平台（猎聘）的待办，标题加前缀【猎聘】、正文里的“BOSS”换成平台显示名、记上 platform；BOSS 待办一字不动。
    平台按待办的引用判断：显式 platform、任务成员（task_id）、岗位（case_id）、运行（run_id）、浏览器代办（errand_id）；判断不出的按 BOSS。可重复调用（不会叠加前缀）。"""
    from .sourcing_platform import has_adapter
    by_member={m['id']:_env_platform(m) for m in members}
    by_case={c['id']:c.get('platform') or 'boss' for c in cases}
    by_errand={e['id']:e.get('platform') or 'boss' for e in errands}
    def run_platform(rid):
        run=next((r for r in runs if r.get('id')==rid),None)
        if not run:return None
        from .workbench import job_platform
        return job_platform(run)
    for item in desired.values():
        platform=(item.get('platform') or by_member.get(item.get('task_id')) or (run_platform(item['run_id']) if item.get('run_id') else None)
                  or by_errand.get(item.get('errand_id')) or by_case.get(item.get('case_id')) or 'boss')
        if platform=='boss' or not has_adapter(platform):continue
        item['platform']=platform  # 12-09 终审：页面按待办所属平台给浏览器窗口或画面链接（登录／校验待办原来一律指向 BOSS）
        label=adapter_for(platform).label or platform;prefix='【'+label+'】'
        title=str(item.get('title') or '')
        if not title.startswith(prefix):
            if title.startswith(label+' '):title=title[len(label)+1:]  # 浏览器代办的标题原来就以平台名开头
            item['title']=prefix+title
        if isinstance(item.get('detail'),str):item['detail']=item['detail'].replace('BOSS',label)


AUTO_CLOSE_ONLY=('manual_stop','plan_missing','job_facts_missing','schedule_never_runs','notifications_unconfigured','notifications_rejected','launcher_halted','audit_migration_failed','platform_report_failed','ops_report_failed','ops_report_blocked','scheme_pending_apply','auto_release_failed','login','verification','capacity','delivery','execution','execution_recovery','greeting','platform_action','decision','operator','planning','action','browser_health','job_change_stuck','job_not_validated','task_not_validated','job_outreach_blocked','screening_unavailable','browser_errand_stuck','auto_restart_exhausted','platform_risk_notice','job_read_held','action_budget','selector_drift','browser_isolation',
                 # 12-02 猎聘第 3b 批 Task 5：招呼语含联系方式的待办只随岗位话术改好关闭。fix round 1：代点待办、开聊弹窗对不上的待办可以写说明手动关闭
                 # （分别是决定不联系这一位、让下一批在页面上重新核对；执行器在安全点照此处理记录）。
                 'liepin_greeting_contact',
                 # 12-12 账号交接：重新绑定待办随岗位绑定关闭，登录待办随新账号登录检查通过关闭（放弃的简历、交接没完成两种可写说明关闭）。
                 'account_rebind','account_handover_login',
                 # 终审 M-6：交接写库没完成、回滚恢复记录没完成（平台一直被挡着）只随状态解除关闭；中止（aborted）的仍可写说明关闭。
                 'account_handover_stuck')
# 出错信息带这些字样的失败运行要管理员处理（登录、验证码、未配置、授权、凭据、输入框里有未发送文字）；workbench 的执行器看护也据此不自动重启。
FAILURE_MARKS=('登录','验证码','未配置','授权','凭据','输入框已有')


def failure_needs_admin(run):
    """11-28 第三批 E：失败运行是否要管理员处理。运行记录带错误类型（workbench 记的 error_class）时按类型：页面级要处理、单条级不要；
    没有类型的（旧记录、非执行器运行、没有类型的报错）仍按 FAILURE_MARKS 判断报错文字。"""
    level=(run.get('error_class') or {}).get('level')
    if level in ('page','item'):return level=='page'
    return any(mark in (run.get('error') or '') for mark in FAILURE_MARKS)


def order(t):
    """待办排序：未解决在前，登录／验证等优先，同类按创建时间新到旧（待办中心与首页共用）。"""
    return (t['status']=='resolved',{'login':0,'verification':0,'platform_risk_notice':0,'delivery':0,'capacity':1,'execution':1,'execution_recovery':1,'question':2,'handoff':3}.get(t['kind'],4),-t['created_at'])

def _own_draft_note(db,platform:str='boss'):
    """11-27 10:43：输入框里是系统自己点发送前中止、又没删掉的文字时，说清是谁的会话、可以直接删。24 小时内有效。"""
    try:draft=db.get('system_draft',adapter_for(platform).state_key)
    except FileNotFoundError:return ''
    if time.time()-(draft.get('at') or 0)>24*3600:return ''
    text=(draft.get('text') or '')[:200]
    # 只凭时间判断不了框里现在是谁的字：写出原文，让管理员比对；不是这段就按人工草稿处理。
    return ('系统给'+(draft.get('receiver') or '一位候选人')+'（'+(draft.get('job_label') or '岗位')+'）准备过一段回复，点发送前中止、删除失败：「'+text+'」。'
            '如果输入框里正是这段，那是系统自己没发出的文字，没有发给候选人，确认后删除即可继续，下一轮系统会按最新对话重新回复；'
            '如果不是这段文字，就是人工草稿，请按下面的说明处理。')


def _page_check_note(db,member,runs):
    """11-28 第二批 B：登录失效、平台验证、输入框有未发送文字暂停的待办，补一句系统会不会自动检查；到上限时写明已停止自动检查、处理后请点继续。"""
    from .selection_recovery import page_problem,admin_only_pause,PAGE_CHECK_MAX_ATTEMPTS
    if not member or not page_problem(member):return ''
    if admin_only_pause(member):
        # 11-29 审阅修复 A1a：看不懂的弹窗（标题已在报错里，只用固定界面用词），或暂停期间的只读检查看到过它：只能管理员恢复，系统不再检查、不自行继续。
        seen='' if page_problem(member)=='unknown_dialog' else '暂停期间系统只读检查执行浏览器时，页面上出现过未识别的弹窗。'
        return (seen+'已做：系统没有点弹窗上的任何按钮，任务已暂停，不会自行继续（弹窗自己消失后也不会），也不再自动检查。'
                '需要：请管理员在执行浏览器查看这个平台的页面（弹窗内容、账号状态和平台通知），确认没有问题后在任务页点继续；任务恢复运行后此待办自动关闭。')
    # 11-29 猎聘第 2 批：页面问题检查记录按平台分键（autopilot.page_problem_key），按任务所在平台环境读。
    from .autopilot import page_problem_key
    from .account_execution import BOSS_ENV
    from .sourcing_platform import registered
    env=member.get('environment_id',BOSS_ENV);platform=next((a.platform for a in registered() if a.environment_id==env),'boss')
    try:doc=db.get('page_recovery',page_problem_key(platform))
    except FileNotFoundError:doc={}
    mine=member['id'] in (doc.get('task_ids') or [])
    if mine and doc.get('result')=='capped':
        return '系统已停止自动检查（'+str(doc.get('reason') or '自动检查次数已用完')+'），处理后请在任务页点继续。'
    if mine and ((doc.get('member_checks') or {}).get(member['id']) or {}).get('checks',0)>=PAGE_CHECK_MAX_ATTEMPTS:
        return '系统已停止自动检查（本次暂停已自动检查 '+str(PAGE_CHECK_MAX_ATTEMPTS)+' 次仍未处理好），处理后请在任务页点继续。'
    # 检查由运行中的执行器、或执行器停下后仍开着的执行浏览器上的看护来做；都没有（例如服务刚重启，启动时清掉 browser_kept_open）就照实说。
    latest=max((r for r in runs if r.get('account_runner')),key=lambda r:r.get('created',0),default=None)
    if not latest or not (latest.get('status') in ('running','waiting') or latest.get('browser_kept_open')):
        return '现在执行器没有在运行、执行浏览器也没开着，系统不会自动检查；处理好后请在任务页点继续。'
    # 11-28 二批终审：其他任务在运行时执行器正在操作页面：不查输入框草稿暂停，看到别的页面也不是管理员要处理的。
    busy='其他任务在运行时执行器正在操作页面，系统暂不检查输入框里的文字，等执行器待机或停下后再查。' if mine and doc.get('result')=='executor_active' and page_problem(member)=='draft_present' else ''
    hint=busy or ('最近一次检查发现执行浏览器不在沟通页（例如登录后停在别的页面），请从左侧菜单“消息”回到沟通页，系统才能确认。' if mine and doc.get('reason')=='page_changed' and doc.get('result')!='executor_active' else '')
    return (hint+'处理好后不用回工作台：系统在执行时段内约每 10 分钟只读查看一次执行浏览器（不会替你登录、填验证码或动输入框里的文字），'
            '没有登录表单和验证码、输入框是空的、沟通页正常就自动继续任务（最多查 '+str(PAGE_CHECK_MAX_ATTEMPTS)+' 次）；也可以直接在任务页点继续。')


class AttentionStore:
    # root：工作台的 --root 目录（Windows 启动器在其下写 launcher/halted.json）；没给就不看启动器状态。
    def __init__(self,db,root=None):self.db=db;self.root=Path(root) if root else None;self._lock=threading.RLock()
    def reconcile(self,runs,cases):
        # 状态快照在工作线程里算，执行器也会在事件循环上对账：串行化，避免同一条待办被两边各建一次。
        with self._lock:return self._reconcile(runs,cases)
    def _reconcile(self,runs,cases):
        desired={};P=adapter_for('boss')  # 账号级待办目前只有 BOSS 一个账号
        existing={t['id']:t for t in self.db.list('attention')}
        planning=self.db.list('planning_request')

        def add(key,kind,title,detail,**refs):
            ident=hashlib.sha256(key.encode()).hexdigest()[:32]
            desired[ident]={'id':ident,'kind':kind,'title':title,'detail':detail,**refs}
        # Only persist bounded recovery context. Internal conversation IDs and
        # locator diagnostics must not leak into operator or Feishu reminders.
        case_labels={c['id']:c.get('job',{}).get('label','') for c in cases}
        members=self.db.list('account_task')
        recovery_states={}
        for run in runs:
            for case_id,state in (run.get('selection_recovery') or {}).items():
                if not isinstance(state,dict):continue
                explicit=state.get('task_id') or run.get('task_id')
                owners=[explicit] if explicit else [m['id'] for m in members if case_id in m.get('case_ids',[]) and m.get('status') not in ('stopped','completed')]
                for owner in owners:
                    scope=(owner,case_id)
                    stamp=(state.get('updated_at') or run.get('created',0),run.get('created',0))
                    if scope not in recovery_states or stamp>recovery_states[scope][0]:
                        recovery_states[scope]=(stamp,run,state)
        for (task_id,case_id),(_,run,state) in recovery_states.items():
            episode=state.get('incident_id') or run['id']
            key='execution_recovery:'+task_id+':'+case_id+':'+str(episode)
            ident=hashlib.sha256(key.encode()).hexdigest()[:32]
            prior=existing.get(ident)
            still_open=bool(prior and prior['status']!='resolved')
            blocked=state.get('status')=='blocked'
            # 点选、超时、详情没画出来，执行器自己重试，不发给管理员。
            # 只有登录、验证码、未发送草稿、沟通页缺失才需要人处理。
            from .selection_recovery import ISOLATABLE_REASONS
            diagnostics=state.get('diagnostics') if isinstance(state.get('diagnostics'),dict) else {}
            browser_reasons=set(ISOLATABLE_REASONS)|{'timeout','target_unverified','page_changed','page_ambiguous','editor_unavailable','selected_target_mismatch','message_list_unavailable','outside_viewport','moving_or_obscured','row_not_unique','list_identity_mismatch'}
            if diagnostics.get('reason') in browser_reasons or state.get('status')=='deferred':
                continue
            if not (blocked or state.get('status')=='retrying' and still_open):continue
            member=next((m for m in members if m['id']==task_id),None)
            resumed=bool(member and member['status']=='running')
            detail=('任务已重新启用，旧异常仍待核验；进入允许的执行时段后先只读检查目标会话，成功后自动关闭待办。' if resumed else '自动恢复未能安全完成，已暂停关联任务。请打开任务执行浏览器，接管检查页面和会话列表，再恢复任务核验。' if blocked else '任务正在重新核验会话选择；核验成功后自动关闭此待办。')
            if blocked and not resumed and diagnostics.get('reason')=='draft_present':detail=_own_draft_note(self.db)+detail
            if blocked and not resumed:detail+=_page_check_note(self.db,member,runs)
            def count(value,default):return max(0,min(value,100)) if type(value) is int else default
            add(key,'execution_recovery','会话选择恢复需要管理员处理',detail,
                task_id=task_id,case_id=case_id,run_id=run['id'],job_label=case_labels.get(case_id,''),
                incident_id=episode,recovery_status=state.get('status'),
                recovery_attempts=count(state.get('attempts'),0),recovery_max_attempts=count(state.get('max_attempts'),3))
        # Losing a process snapshot is not evidence that a blocked selector was
        # repaired. Keep an existing incident until its recovery state clears.
        for ident,todo in existing.items():
            if todo.get('kind')=='execution_recovery' and todo['status']!='resolved' and (todo.get('task_id'),todo.get('case_id')) not in recovery_states:
                desired[ident]={k:v for k,v in todo.items() if k not in ('status','created_at','updated_at','history','note','auto_resolved')}
        # 11-28 第二批 A：代码更新后自动验收没通过（场景失败，或同一份执行代码试满 2 次）且当前代码还没有通过验收的发布的任务。
        # 11-28 二批终审：这些任务只出“代码更新后自动验收未通过”一条，不再同时出同一原因的“服务重启后任务未自动恢复”“多次自动重启仍失败”。
        failed_release={}
        releases=[r for r in self.db.list('auto_release') if r.get('result') in ('failed','validation_failed')]
        if releases:
            from .agent_workspace import runtime_signature,task_platform,validation_state
            for record in releases:
                member=next((m for m in members if m['id']==record['id']),None)
                if not member or member.get('status') in ('stopped','completed') or record.get('runtime')!=runtime_signature(task_platform(self.db,record['id'])) or validation_state(self.db,record['id'])[2]:continue
                failed_release[record['id']]=record
        def release_note(member):
            # release_changed 待办：当前代码已有通过验收的发布（管理员手动发布过）时，剩下的只是点继续。
            from .agent_workspace import validation_state
            if validation_state(self.db,member['id'])[2]:return '当前执行代码已有通过验收的发布，任务还没有恢复：请在任务页点继续。'
            return _auto_release_note(self.db,member['id'])
        # 服务重启后自动恢复没成功：任务保持暂停，必须有人处理，否则只在状态历史里留一行原因，没人看得到。
        # 任务恢复运行或被管理员改成其他状态后，这条待办自动解除。
        for member in members:
            last=(member.get('history') or [{}])[-1]
            reason=last.get('reason') or ''
            if member.get('status')!='paused' or not reason.startswith('auto_resume_failed:'):continue
            code=reason.split(':',1)[1]
            if code=='release_changed' and member['id'] in failed_release:continue
            detail=AUTO_RESUME_FAILURES.get(code,'服务重启后自动恢复失败（'+code+'）。请查看任务详情和 data/logs 中的错误日志，处理后手动恢复任务。')
            if code=='release_changed':
                note=release_note(member);detail=note if note.startswith('当前执行代码已有') else detail+note
            add('auto_resume:'+member['id']+':'+str(last.get('at')),'execution','服务重启后任务未自动恢复',detail+'任务一直保持暂停，没有操作网站。',
                task_id=member['id'],failure_code=code,job_label='、'.join(filter(None,(case_labels.get(cid,'') for cid in member.get('case_ids',[])))))
        # 执行器出错后系统自动重启到了上限（连续 4 次或当天 6 次）或重试没有用：任务保持暂停，必须有人处理。任务恢复运行后自动解除。
        for member in members:
            last=(member.get('history') or [{}])[-1]
            if member.get('status')!='paused' or last.get('reason')!='auto_restart_exhausted':continue
            state=member.get('auto_restart') or {};code=str(state.get('error') or '未知错误');limit=state.get('exhausted');capped=limit in ('streak','daily')
            if limit=='release_changed' and member['id'] in failed_release:continue
            why=('系统已连续自动重启 '+str(state.get('streak',0))+' 次仍未恢复' if limit=='streak' else '今天已自动重启 '+str(state.get('day_count',0))+' 次，达到每天上限' if limit=='daily'
                 else '系统自动重启时被启动前置检查拒绝（'+str(limit)+'），重试没有用。'+AUTO_RESUME_FAILURES.get(limit,'请查看任务详情和 data/logs 中的错误日志。')
                 +(release_note(member) if limit=='release_changed' else ''))
            if capped and state.get('failure'):why+='（最近一次自动重启没有成功：'+str(state['failure'])+'）'
            add('auto_restart:'+member['id']+':'+str(last.get('at')),'auto_restart_exhausted','任务多次自动重启仍失败',
                '执行器出错（'+code+'）后，'+why+('，' if capped else '')+'已停止自动重启。任务保持暂停，没有操作网站，也没有重发任何消息。'
                +('请查看执行浏览器和 data/logs 中的错误日志，处理后手动恢复任务；' if capped else '处理后手动恢复任务；')+'任务恢复运行后此待办自动关闭。',
                task_id=member['id'],failure_code=code if capped else str(limit),job_label='、'.join(filter(None,(case_labels.get(cid,'') for cid in member.get('case_ids',[])))))
        # 11-28 第二批 A：代码更新后自动验收没通过：任务保持暂停，交给管理员按原流程处理。11-28 二批终审：任务不在、已停止或已完成时不出；
        # 当前执行代码有了通过验收的发布（即使任务还没恢复），或执行代码又换了，就自动关闭。
        if failed_release:
            for tid,record in failed_release.items():
                member=next((m for m in members if m['id']==tid),None)
                stage={'draft':'建草案','validate':'完整隔离验收','publish':'发布','environment':'环境快速测试','resume':'恢复任务'}.get(record.get('stage'),str(record.get('stage') or ''))
                what=('执行代码更新后系统自动跑了完整隔离验收，以下场景没有通过：'+'、'.join('岗位「'+str(f.get('job_label') or '')+'」的 '+str(f.get('scenario'))+' 场景' for f in record.get('failed_scenarios') or [])+'。已做：没有发布新版本、不再自动重试'
                      if record['result']=='validation_failed' else
                      '执行代码更新后系统自动验收发布已尝试 '+str(record.get('attempts',0))+' 次仍没有完成（最后一次在'+stage+'出错：'+str(record.get('error') or '未知错误')+'）。已做：停止自动尝试')
                add('auto_release:'+tid+':'+record['runtime'][:16],'auto_release_failed','代码更新后自动验收未通过',
                    what+'，任务保持暂停，没有发送任何消息。需要：在 Agent 工作空间查看这次验收结果，按原流程建立草案、完成隔离验收并发布；'
                    '当前执行代码有了通过验收的发布后此待办自动关闭，但任务不会自动恢复，发布后请在任务页点继续。',
                    task_id=tid,failure_code=record['result'],job_label='、'.join(filter(None,(case_labels.get(cid,'') for cid in (member or {}).get('case_ids',[])))))
        # 12-12 账号交接 §5.8：全部岗位重新绑定后系统自动验收发布没成功（场景失败，或试满 2 次）：任务保持暂停，交给管理员按原流程处理。
        # 这次交接的版本发布了（生效版本带上交接编号）、交接被回滚或又交接了一次、任务停止或完成后自动关闭。
        for record in self.db.list('handover_release'):
            if record.get('result') not in ('failed','validation_failed'):continue
            tid=record['id'];member=next((m for m in members if m['id']==tid),None)
            if not member or member.get('status') in ('stopped','completed'):continue
            from .agent_workspace import task_platform
            if AH.gate_id(self.db,task_platform(self.db,tid))!=record.get('handover_id'):continue
            try:
                if self.db.get('agent_release',tid).get('handover_id')==record.get('handover_id'):continue
            except FileNotFoundError:pass
            stage={'draft':'建草案','validate':'完整隔离验收','publish':'发布'}.get(record.get('stage'),str(record.get('stage') or ''))
            what=('账号交接、全部岗位重新绑定后，系统自动跑了完整隔离验收，以下场景没有通过：'+'、'.join('岗位「'+str(f.get('job_label') or '')+'」的 '+str(f.get('scenario'))+' 场景' for f in record.get('failed_scenarios') or [])+'。已做：没有发布新版本、不再自动重试'
                  if record['result']=='validation_failed' else
                  '账号交接、全部岗位重新绑定后，系统自动验收发布已尝试 '+str(record.get('attempts',0))+' 次仍没有完成（最后一次在'+stage+'出错：'+str(record.get('error') or '未知错误')+'）。已做：停止自动尝试')
            add('handover_release:'+tid+':'+str(record.get('handover_id')),'auto_release_failed','账号交接后自动验收未通过',
                what+'，任务保持暂停，没有发送任何消息。需要：在 Agent 工作空间查看这次验收结果，建立草案、完成隔离验收并发布；'
                '发布后此待办自动关闭，但任务不会自动恢复，确认新账号正常后请在任务页点继续。',
                task_id=tid,failure_code=record['result'],job_label='、'.join(filter(None,(case_labels.get(cid,'') for cid in member.get('case_ids',[])))))
        # 平台风险提示（操作过于频繁／环境存在异常／账号存在异常／异常访问行为）：系统已立即暂停任务，看护、自愈、重启后恢复都不会拉起，只能管理员处理。
        # 任务恢复运行（或管理员改成其他状态）后自动解除。
        for member in members:
            last=(member.get('history') or [{}])[-1]
            if member.get('status')!='paused' or last.get('reason')!='platform_risk_notice':continue
            risk=member.get('platform_risk') or {};notice=risk.get('text') or '风险提示';level=risk_record_level(risk)
            boss_low=level!='hard' and _env_platform(member)=='boss'
            if level=='access':
                title,detail=_incident_todo(self.db,member,risk,False)
                add('platform_risk:'+member['id']+':'+str(last.get('at')),'platform_risk_notice',title,detail,
                    task_id=member['id'],notice=notice,level=level,job_label='、'.join(filter(None,(case_labels.get(cid,'') for cid in member.get('case_ids',[])))));continue
            add('platform_risk:'+member['id']+':'+str(last.get('at')),'platform_risk_notice','平台出现风险提示，任务已停止',
                'BOSS 页面出现“'+notice+'”提示'+RISK_KIND[level]+'。系统已立即暂停任务并停止本次执行，没有等提示消失后继续，也不会自动重启。'
                '需要：'+_cooldown_note(self.db,risk,_env_platform(member))+RISK_NEED[level]+'，确认可以继续后手动恢复任务；'+(INCIDENT_HOLD if boss_low else RISK_HOLD[level])+'任务恢复运行后此待办自动关闭。',
                task_id=member['id'],notice=notice,level=level,job_label='、'.join(filter(None,(case_labels.get(cid,'') for cid in member.get('case_ids',[])))))
        # 11-28 终审：风险提示出现时这个任务没有在运行（管理员暂停、待机）：状态没改，只记下提示（platform_risk.idle）。管理员恢复任务后自动解除。
        for member in members:
            risk=member.get('platform_risk') or {}
            if not risk.get('idle') or member.get('status') in ('stopped','completed') or (member.get('history') or [{}])[-1].get('reason')=='platform_risk_notice':continue
            if any(h.get('status')=='running' and h.get('at',0)>risk.get('at',0) for h in member.get('history') or []):continue
            notice=risk.get('text') or '风险提示';level=risk_record_level(risk);boss_low=level!='hard' and _env_platform(member)=='boss'
            if level=='access':
                title,detail=_incident_todo(self.db,member,risk,True)
                add('platform_risk_idle:'+member['id']+':'+str(risk.get('at')),'platform_risk_notice',title,detail,
                    task_id=member['id'],notice=notice,level=level,job_label='、'.join(filter(None,(case_labels.get(cid,'') for cid in member.get('case_ids',[])))));continue
            add('platform_risk_idle:'+member['id']+':'+str(risk.get('at')),'platform_risk_notice','平台出现风险提示，已记录',
                'BOSS 页面出现“'+notice+'”提示'+RISK_KIND[level]+'，当时这个任务没有在运行。系统已记下这次提示并停止了当时的浏览器操作，任务保持原状态，不会自动恢复。'
                '需要：'+_cooldown_note(self.db,risk,_env_platform(member))+RISK_NEED[level]+'，确认可以继续后再恢复任务；'+(INCIDENT_HOLD if boss_low else RISK_HOLD[level])+'任务恢复运行后此待办自动关闭。',
                task_id=member['id'],notice=notice,level=level,job_label='、'.join(filter(None,(case_labels.get(cid,'') for cid in member.get('case_ids',[])))))
        # 11-29 Fix round 2：硬风控出现时没有可恢复的任务（都已停止／完成，或还没有任务）：成员记录上没处可记，上面两类待办都不会有，
        # 但账号级冷静期照记、启动照拒。账号在冷静期内而没有任务级风险待办时出一条账号级待办；冷静期结束（或有了任务级待办）后自动关闭。
        from .access import cooldown_end,cooldown_text,COOLDOWN_KIND
        from .sourcing_platform import registered
        # 11-29 猎聘第 2 批 Task 9（A5）：账号级的冷静期、疑似风险字样待办按每个已登记平台各读各的键（platform_risk_cooldown／platform_risk_suspect/<state_key>）；
        # BOSS 的键、待办 key 和文字不变，其他平台的待办 key 带平台名，由 label_platform_todos 标上【猎聘】。
        member_platforms={m['id']:_env_platform(m) for m in members}
        for A in registered():
            boss=A.platform=='boss';refs={} if boss else {'platform':A.platform};tag='' if boss else A.platform+':'
            cooling=cooldown_end(self.db) if boss else cooldown_end(self.db,platform=A.platform)
            if cooling and not any(t['kind']=='platform_risk_notice' and (t.get('platform') or member_platforms.get(t.get('task_id'),'boss'))==A.platform for t in desired.values()):
                try:account=self.db.get(COOLDOWN_KIND,A.state_key)
                except (FileNotFoundError,KeyError):account={}
                notice=(account or {}).get('text') or '风险提示'
                add('platform_risk_cooldown:'+tag+str(int(cooling)),'platform_risk_notice','平台出现反自动化类警告，账号在冷静期',
                    'BOSS 页面出现“'+notice+'”提示'+RISK_KIND['hard']+'，当时没有可以恢复的任务（任务都已停止或完成）。系统已记下这次提示并停止了当时的浏览器操作。'
                    +cooldown_text(cooling)+'，新任务也不能启动。需要：'+RISK_NEED['hard']+'。冷静期结束后此待办自动关闭。',notice=notice,level='hard',**refs)
            # 11-28 终审复核：整页文字有风险词、但不在认得出的平台提示位置上（可能是候选人自己的话）：任务照常，出一条可手动关闭的待办，每个账号每天最多一条。
            try:suspect=self.db.get('platform_risk_suspect',A.state_key)
            except FileNotFoundError:suspect=None
            if suspect and suspect.get('day'):
                add('platform_risk_suspect:'+tag+str(suspect['day']),'platform_risk_suspect','页面出现疑似风险提示的字样',
                    'BOSS 页面文字里出现了“'+str(suspect.get('phrase') or '')+'”，但不在认得出的平台提示（弹窗、提示条）里，系统没有暂停，任务照常运行。'
                    '需要：请看一眼执行浏览器或 BOSS，确认平台是否真的给了风险提示；如果只是候选人自己的话（例如简历或消息里的内容），直接写一句说明关闭即可。今天之内同类情况不再重复提醒。',**refs)
        # 网页动作结果未知由执行器保留、不重试，也不发给管理员。
        greeting_states=[]
        from .greeting_policy import render,stamp
        from .job_sourcing import todays_greeting
        for record in self.db.list('greeting_readiness'):
            try:task=self.db.get('task',record['task_id']);case=next(c for c in cases if c['id']==record['case_id'])
            except (FileNotFoundError,StopIteration):continue
            if record['case_id'] not in task['config'].get('case_ids',[]):continue
            # 已撤出首聊的岗位不再挂话术待办（11-26 FDE 撤出后仍显示“待核验”）。
            from .job_members import outreach_ids
            if record['case_id'] not in outreach_ids(task['config']):continue
            if stamp(todays_greeting(case) if (case.get('job_sourcing') or {}).get('greeting_alternates') else render(case.get('job_sourcing',{}).get('greeting',case.get('desired_greeting','')),case))!=record.get('expected_hash'):continue  # 12-09：有备用招呼语的岗位按今天轮到的那一句
            greeting_states.append(record)
            if record['status']=='unverified':
                add('greeting:'+record['task_id']+':'+record['case_id']+':'+record['expected_hash'],'greeting','首聊话术未能写入 BOSS',record['reason']+'；首聊照常进行，候选人收到的是 BOSS 上该岗位现有的招呼语。系统约 10 分钟后会再试写入；如需立即一致，可在 BOSS 后台“按职位设置招呼语”里改成本任务的问候语，写入成功后此待办自动解除。',task_id=record['task_id'],case_id=record['case_id'],job_label=record.get('job_label',''),greeting_state_id=record['id'])
            elif record['status']=='blocked':
                add('greeting:'+record['task_id']+':'+record['case_id']+':'+record['expected_hash'],'greeting','本岗位首聊话术待核验',record['reason']+'；仅限制该岗位新增开聊，已有会话和其他岗位继续处理。',task_id=record['task_id'],case_id=record['case_id'],job_label=record.get('job_label',''),greeting_state_id=record['id'])
        active_cases={r.get('params',{}).get('case_id') for r in runs if r.get('mode')=='boss_autopilot' and r.get('status')=='running' and r.get('params',{}).get('case_id')}
        latest={}
        for r in sorted(runs,key=lambda r:r.get('created',0),reverse=True):
            latest.setdefault(r.get('task_id') or (r.get('mode','')+str(r.get('params',{}).get('case_id',''))),r['id'])
        for r in runs:
            key=r.get('task_id') or (r.get('mode','')+str(r.get('params',{}).get('case_id','')))
            q=r.get('interaction') or {}
            if q.get('kind')=='browser_capacity':
                add('access:'+r['id']+':capacity','capacity','浏览器需要处理',q.get('prompt',''),run_id=r['id'])
            elif q.get('kind') in ('reply','confirm'):
                add('operator:'+r['id']+':'+str(q.get('id','current')),'operator','任务需要管理员处理',q.get('prompt','请打开关联任务补充信息或确认操作'),run_id=r['id'])
            elif r.get('status')=='failed' and r.get('params',{}).get('case_id') in active_cases and r.get('mode') in ('boss_contact','boss_recommend') and any(t in (r.get('error') or '') for t in ('未进行联系','请选择该候选人当前有效的首聊草稿')):
                continue
            elif r.get('status')=='failed' and r.get('error') and latest.get(key)==r['id'] and '预算内未达到' not in r['error']:
                if '本地话术与平台话术不同' in r['error'] and any(g['case_id']==r.get('params',{}).get('case_id') for g in greeting_states):continue
                # 页面超时、目标关闭这类执行器错误不会“下轮自己重做”（任务已暂停）：由 workbench 的看护有上限地自动重启，
                # 重启进行期间不发给管理员，到上限另有“任务多次自动重启仍失败”待办。看护判定不能自动重启的（restart_blocked）和带下列字样的才在这里生成待办。
                if not (r.get('restart_blocked') or failure_needs_admin(r)):continue
                if r.get('platform_risk_notice'):continue  # 已有“平台出现风险提示”待办，不重复出“任务异常”
                if (r.get('error_class') or {}).get('code')=='browser_isolation' or 'BrowserIsolationError' in r['error']:continue  # 12-09：已有浏览器资料共用的待办，不重复出“任务异常”
                from .selection_recovery import page_problem
                if (r.get('error_class') or {}).get('code')=='page_blank':continue  # 12-24：另有“BOSS 页面空白”待办
                marked=next((m for m in members if (m.get('page_pause') or {}).get('run_id')==r['id'] and page_problem(m)),None)
                if (r.get('error_class') or {}).get('code')=='platform_write_disabled':
                    # 11-29 猎聘第 2 批 Task 9（A3）：平台没有开放的写入动作被调用：说清发生了什么、做了什么、要不要人处理。
                    # 12-01 第 3a 批：猎聘已可写，仍未开放的是首聊、接收简历、交换联系方式；具体是哪类写在括号里的原因中。
                    add('failure:'+r['id'],'execution','任务异常待处理',
                        '系统被调用了该平台没有开放的写入动作，已拦下、没有发出任何内容（'+r['error']+'）。已做：该任务已暂停，不会自动重启，其他平台的任务照常运行。'
                        '需要管理员告知维护方核查后再继续：核查前不要在任务页点继续；任务恢复运行后此待办自动关闭。',run_id=r['id'])
                    continue
                add('failure:'+r['id'],'execution','任务异常待处理',r['error']+('。'+_page_check_note(self.db,marked,runs) if marked else ''),run_id=r['id'])
        for request in planning:
            # 11-28 第三批 F：模型调用失败的规划先自动重试（planning_dialogue.RETRY_STEPS），等待重试期间不生成待办；用完后待办写明已自动重试几次。
            if request['status']=='failed' and not request.get('retry_at'):
                add('planning:'+request['id'],'planning','Harness 重规划未完成',request.get('error','请在任务规划对话中重试')+('（系统已自动重试 '+str(request['auto_retries'])+' 次仍未完成，没有向候选人发消息；请检查模型网关后在任务规划对话中重试）' if request.get('auto_retries') else ''),task_id=request['task_id'],planning_request_id=request['id'])
        # 岗位变更未生效：同一任务同一岗位（或同类任务级变更）有了更新的请求（重试）后自动解除；管理员标记放弃（记录处理完成）后保持关闭。
        changes=self.db.list('job_change')
        from .job_changes import ACTIONS
        def change_label(change):return ACTIONS.get(change['action'],'岗位变更')+('「'+case_labels.get(change.get('case_id'),'')+'」' if change.get('case_id') else '')
        for change in changes:
            if change['status']!='failed':continue
            scope=lambda r:(r['task_id'],r.get('case_id') or r['action'])
            if any(r['at']>change['at'] and scope(r)==scope(change) for r in changes):continue
            head='岗位「'+case_labels.get(change.get('case_id'),'')+'」加入未完成' if change['action']=='add' else change_label(change)+'未完成'
            add('job_change:'+change['id'],'job_change','岗位变更未生效',head+'：'+(change.get('error') or '原因未记录')+'。已做：未改动正在运行的任务。需要：'+('查看失败场景后重试或放弃。' if change['action']=='add' else '查看失败原因后重试或放弃。'),
                task_id=change['task_id'],case_id=change.get('case_id'),job_label=case_labels.get(change.get('case_id'),''),job_change_id=change['id'])
        # 岗位变更排队超过 30 分钟仍未到执行器安全点（任务在运行）：生效或任务不再运行后自动解除。
        running={m['id']:m for m in members if m.get('status')=='running'}
        for change in changes:
            if change['status']!='pending' or change['task_id'] not in running or time.time()-change['at']<JOB_CHANGE_STUCK_SECONDS:continue
            add('job_change_stuck:'+change['id'],'job_change_stuck','岗位变更等待超时','岗位变更等待执行器安全点超过 30 分钟：'+change_label(change)+'仍未生效。已做：变更保持排队，任务其他工作照常，没有向候选人发消息。需要：查看任务运行状态与执行器日志，确认执行器仍在推进；生效后此待办自动解除。',
                task_id=change['task_id'],case_id=change.get('case_id'),job_label=case_labels.get(change.get('case_id'),''),job_change_id=change['id'])
        # 11-30 猎聘外联演练 Task 4：读到 JD 后生成的必须项草稿等管理员核对保存（再发起规划）；草稿清空（保存生效）后自动关闭。
        # 待办 key 带草稿内容：重读 JD 生成了不同的草稿时重新提醒。其他平台由 label_platform_todos 标上【猎聘】。
        for case in cases:
            drafts=(case.get('job_sourcing') or {}).get('must_have_drafts') or []
            if not drafts:continue
            digest=hashlib.sha256('\n'.join(str(d.get('text')) for d in drafts).encode()).hexdigest()[:12]
            add('must_have_drafts:'+case['id']+':'+digest,'must_have_drafts','岗位必须项草稿待确认',
                '岗位「'+case_labels.get(case['id'],'')+'」已读到职位 JD，系统由 JD 生成了 '+str(len(drafts))+' 条必须项草稿。已做：草稿只存在本机，未生效、不参与首聊前初筛，没有向候选人发消息。'
                '需要：在岗位页的必须项里点“直接编辑”逐条核对、增删后保存；保存后在规划端为该任务发起规划（没有计划时演练不会做决定）。保存生效后此待办自动关闭。',
                case_id=case['id'],job_label=case_labels.get(case['id'],''))
        # 浏览器代办（读取/绑定 BOSS 岗位）未完成：同类（绑定按岗位）有更新的请求（重试）后自动解除；管理员标记已处理（放弃）后保持关闭。
        # 停在 running 但所属运行已不在进行中（服务重启、运行结束）也算未完成（下次结算标为失败，沿用同一待办）。
        from .browser_errands import KIND as ERRAND_KIND,step_of as errand_step,platform_name as errand_platform,STUCK_SECONDS as ERRAND_STUCK,INTERRUPTED,RUN_ACTIVE,label as errand_label,scope as errand_scope,window_open_db
        errands=self.db.list(ERRAND_KIND);live_runs={r.get('id') for r in runs if r.get('status') in RUN_ACTIVE}
        for errand in errands:
            orphan=errand['status']=='running' and errand.get('run_id') not in live_runs
            if not (errand['status']=='failed' or orphan) or any(r['at']>errand['at'] and errand_scope(r)==errand_scope(errand) for r in errands):continue
            if errand['kind']=='outreach_rehearsal':
                # 11-30 猎聘外联演练 Task 6：演练只读页面、不开聊；重新登记同一类（同平台）演练后自动解除。
                add('browser_errand:'+errand['id'],'browser_errand',errand_platform(errand)+' 首聊演练未完成',errand_label(errand)+'未完成，卡在“'+errand_step(errand)+'”：'+((INTERRUPTED if orphan else errand.get('error')) or '原因未记录')+'。已做：只标记这一条演练，没有开聊、没有向候选人发消息，任务其他工作照常。需要：按原因处理后在岗位页重新登记演练，或把此待办标记为已处理（放弃）。',
                    errand_id=errand['id'],job_label=errand.get('title') or '')
                continue
            if errand['kind']=='search_options':
                # 12-23：读取找人页条件选项。任务里任何一条更新的同类代办（再点一次“读取猎聘选项”）自动解除。
                add('browser_errand:'+errand['id'],'browser_errand',errand_platform(errand)+'搜索条件选项读取未完成',errand_label(errand)+'未完成，卡在“'+errand_step(errand)+'”：'+((INTERRUPTED if orphan else errand.get('error')) or '原因未记录')+'。已做：只标记这一条代办，没有搜索、没有向候选人发消息；搜索照常用现有的条件。需要：按原因处理后在岗位页的猎聘搜索条件里再点“读取猎聘选项”，或把此待办标记为已处理（放弃）。',
                    errand_id=errand['id'],job_label='')
                continue
            add('browser_errand:'+errand['id'],'browser_errand',errand_platform(errand)+' 岗位读取或绑定未完成',errand_label(errand)+'未完成，卡在“'+errand_step(errand)+'”：'+((INTERRUPTED if orphan else errand.get('error')) or '原因未记录')+'。已做：只标记这一条代办，任务其他工作照常，没有向候选人发消息。需要：查看原因后在岗位导入页重试，或把此待办标记为已处理（放弃）。',
                errand_id=errand['id'],job_label=errand.get('title') or '')
        # 代办在执行时段内排队超过 30 分钟仍未执行（执行器被接管、已停止等）：执行后自动解除；时段外排队是正常等待，不提醒。
        # 11-29 猎聘第 2 批终审 Important 3：时段与冷静期按代办所在平台看（BOSS 冷静期不压住猎聘代办的提醒，反之亦然）。
        windows={}
        def errand_window(platform):
            if platform not in windows:windows[platform]=window_open_db(self.db) if platform=='boss' else window_open_db(self.db,platform=platform)
            return windows[platform]
        if errands:
            for errand in errands:
                if errand['status']!='pending' or time.time()-errand['at']<ERRAND_STUCK or not errand_window(errand.get('platform') or 'boss'):continue
                if errand['kind']=='outreach_rehearsal':
                    name=errand_platform(errand);waiting=(errand.get('waiting') or {}).get('reason')
                    add('browser_errand_stuck:'+errand['id'],'browser_errand_stuck',name+' 首聊演练等待超时',errand_label(errand)+'在执行时段内排队超过 30 分钟仍未执行'+('（最近一次没能开始：'+waiting+'）' if waiting else '')+'。已做：演练保持排队，只由运行中的'+name+'账号执行器在安全点处理，不另起浏览器运行。'
                        '需要：启动或恢复'+name+'账号任务，确认没有被管理员接管；执行后此待办自动解除。',errand_id=errand['id'],job_label=errand.get('title') or '')
                    continue
                if errand['kind']=='search_options':
                    waiting=(errand.get('waiting') or {}).get('reason')
                    add('browser_errand_stuck:'+errand['id'],'browser_errand_stuck',errand_platform(errand)+'搜索条件选项读取等待超时',errand_label(errand)+'在执行时段内排队超过 30 分钟仍未执行'+('（最近一次没能开始：'+waiting+'）' if waiting else '')+'。已做：代办保持排队，搜索照常用现有的条件。'
                        '需要：在任务页的'+errand_platform(errand)+'岗位区点“继续处理”，或启动'+errand_platform(errand)+'账号任务，确认没有被管理员接管；执行后此待办自动解除。',errand_id=errand['id'],job_label='')
                    continue
                if (errand.get('platform') or 'boss')!='boss':
                    # 11-29 猎聘第 2 批 Task 9b 裁定 R3：没有该平台执行器时，再点刷新或绑定会直接起一次只读代办运行（过账号级闸）；被拦的原因记在 waiting 里。
                    name=errand_platform(errand);waiting=(errand.get('waiting') or {}).get('reason')
                    add('browser_errand_stuck:'+errand['id'],'browser_errand_stuck',name+' 岗位读取或绑定等待超时',errand_label(errand)+'在执行时段内排队超过 30 分钟仍未执行'+('（最近一次没能开始：'+waiting+'）' if waiting else '')+'。已做：代办保持排队，'+name+'账号执行器在运行时会在安全点处理；没有执行器时，在岗位区点“继续处理”会直接起一次只读操作（只读页面，不发送消息）。'
                        '需要：在任务页的'+name+'岗位区点“继续处理”，或启动'+name+'账号任务，确认没有被管理员接管；执行后此待办自动解除。',errand_id=errand['id'],job_label=errand.get('title') or '')
                    continue
                add('browser_errand_stuck:'+errand['id'],'browser_errand_stuck',errand_platform(errand)+' 岗位读取或绑定等待超时',errand_label(errand)+'在执行时段内排队超过 30 分钟仍未执行。已做：代办保持排队，执行时段内执行器会在安全点处理；没有执行器时，点“继续处理”会带起执行。需要：确认执行器在运行、没有被管理员接管，或在岗位导入页点“继续处理”；执行后此待办自动解除。',
                    errand_id=errand['id'],job_label=errand.get('title') or '')
        # 运行中且绑定当前生效版本的任务：验收已失效的岗位只停发送。版本不一致属于 release_changed，不在这里重复提醒。
        from . import agent_workspace
        for member in running.values():
            try:release=self.db.get('agent_release',member['id'])
            except FileNotFoundError:continue
            if not member.get('release_id') or release.get('version_id')!=member['release_id']:continue
            _,validated,shared=agent_workspace.validation_state(self.db,member['id'])
            if not shared:
                # 生效版本未通过完整验收，或代码、模型、任务设置在运行中变了：执行器对该任务全部岗位停发，提醒一条任务级待办。
                add('task_not_validated:'+member['id']+':'+release['version_id'],'task_not_validated','任务验收已全部失效',('该任务的验收与当前执行代码、模型或任务设置不再一致，任务内全部岗位已停止发送。已做：收件读取照常，没有向候选人发送任何消息。需要：在任务岗位区点“重新验收”（按当前生效版本跑一次完整隔离验收，无需发布、不暂停任务）；通过后自动恢复发送，此待办自动解除。' if release.get('validation')=='passed' else '该任务的生效版本未通过完整隔离验收，任务内全部岗位已停止发送。已做：收件读取照常，没有向候选人发送任何消息。需要：在 Agent 工作空间重新建立草案、完成隔离验收并发布；验收恢复后此待办自动解除。'),
                    task_id=member['id'],job_label='、'.join(filter(None,(case_labels.get(cid,'') for cid in member.get('case_ids',[])))))
                continue
            for cid in member.get('case_ids',[]):
                if cid in validated:continue
                add('job_not_validated:'+member['id']+':'+cid+':'+release['version_id'],'job_not_validated','岗位验收已失效','岗位「'+case_labels.get(cid,'')+'」验收已失效，已只停这个岗位的发送；需要重新验收该岗位。',
                    task_id=member['id'],case_id=cid,job_label=case_labels.get(cid,''))
        # 12-22 issue #75：运行中的任务没有有效计划，首聊和要模型决定的来信答复都被挡下，原来只有日志。有这样的迹象时才核对计划，计划恢复即自动关闭。
        from .task_planning import MISSING_HOLD,has_valid_plan
        noted={p['id'] for p in self.db.list('plan_missing')} if running else set();known={c['id']:c for c in cases}
        for member in running.values():
            held=member['id'] in noted or any(str((p.get('decision_hold') or {}).get('reason') or '').startswith(MISSING_HOLD) for cid in member.get('case_ids',[]) for p in (known.get(cid) or {}).get('candidates',{}).values())
            if not held or has_valid_plan(self.db,member['id'],cases):continue
            add('plan_missing:'+member['id'],'plan_missing','任务没有有效的计划，首聊已停',
                '发生了什么：任务配置或岗位资料变化后，原来的任务计划已过期，系统没有可用的计划。'
                '已做：首聊暂停，不搜索、不打开候选人资料；需要模型决定的来信答复也暂缓，收件照常。'
                '需要：在任务页按当前生效版本重新建立草案、完成隔离验收并发布（没有启用草案发布的任务在任务规划对话里重新规划）；计划恢复后首聊自动继续，此待办自动关闭。',
                task_id=member['id'],job_label='、'.join(filter(None,(case_labels.get(cid,'') for cid in member.get('case_ids',[])))))
        # 12-27 猎聘现场：岗位没有脱敏岗位事实，首聊和要模型决定的回复一直被挡下，三天没有任何提醒。按岗位现状生成，保存并发布后自动关闭。
        from .facts import facts_missing
        for member in running.values():
            for cid in member.get('case_ids',[]):
                if cid not in known or not facts_missing(known[cid]):continue
                add('job_facts_missing:'+member['id']+':'+cid,'job_facts_missing','岗位缺少脱敏岗位事实',
                    '发生了什么：岗位「'+case_labels.get(cid,'')+'」'+('保存过脱敏岗位事实，但没有一条已确认的可用。' if known[cid].get('anonymous_job') else '没有脱敏岗位事实（从未保存，或 JD 更新后被清空）。')+
                    '已做：这个岗位不搜索、不打开候选人资料、不首聊；需要模型决定的来信回复也暂缓，收件和其他岗位照常。'
                    '需要：在任务的“岗位与事实”里打开这个岗位，点“编辑岗位资料”，核对并确认脱敏岗位事实（没保存过的会先按 JD 拼好草稿），保存、验证并应用到任务；之后系统自动继续，此待办自动关闭。',
                    task_id=member['id'],case_id=cid,job_label=case_labels.get(cid,''))
        # 同一岗位当天推荐页入口（切换、核对）失败累计次数：各执行器记录相加（重启前后合计），按日期计，次日自然清零。
        today=day_key();deferrals={}
        for r in runs:
            daily=r.get('outreach_deferrals');counts=daily.get(today) if isinstance(daily,dict) else None
            for cid,n in (counts.items() if isinstance(counts,dict) else ()):
                if type(n) is int:deferrals[cid]=deferrals.get(cid,0)+n
        why={}  # 12-22 issue #75：写明最近一次失败的原因（如城市没选上），不让管理员猜
        for r in sorted(runs,key=lambda r:r.get('created') or 0):why.update((r.get('outreach_deferral_reasons') or {}).get(today) or {})
        for cid,n in deferrals.items():
            if n<OUTREACH_BLOCKED_DEFERRALS:continue
            add('job_outreach_blocked:'+today+':'+cid,'job_outreach_blocked','岗位首聊入口反复失败','岗位「'+case_labels.get(cid,'')+'」今天进入推荐或找人页失败 '+str(n)+' 次'+('，最近一次：'+why[cid] if why.get(cid) else '')+'。已做：只停这个岗位的首聊（稍后自动重试），收件、回复与其他岗位照常。需要：打开执行浏览器查看推荐或找人页能否正常使用、能否选到该岗位；提示城市没有选上的，请核对岗位搜索条件里的城市在找人页的选项里有没有；提示上次的条件清不掉的，请在找人页点“清空”，看旧条件能不能消失；提示模型定搜索条件或搜索条件不合格的，请查看模型网关是否可用；当天累计次数次日清零，此待办次日自动解除。',
                case_id=cid,job_label=case_labels.get(cid,''))
        # 同一岗位当天首聊前初筛连续失败：执行器在成功时清零；各执行器记录合计（只加最近一次失败晚于全部成功的记录），之后有过成功或次日即自动解除。
        screening={};num=lambda v:v if type(v) in (int,float) else 0
        for r in runs:
            daily=r.get('screening_failures');counts=daily.get(today) if isinstance(daily,dict) else None
            for cid,entry in (counts.items() if isinstance(counts,dict) else ()):
                if not isinstance(entry,dict) or type(entry.get('n',0)) is not int:continue
                acc=screening.setdefault(cid,{'n':0,'last_failed_at':0,'last_ok_at':0,'entries':[]})
                acc['entries'].append(entry)
                if num(entry.get('last_failed_at'))>=acc['last_failed_at'] and isinstance(entry.get('reason'),str):acc['reason']=entry['reason'][:60]
                acc['last_failed_at']=max(acc['last_failed_at'],num(entry.get('last_failed_at')));acc['last_ok_at']=max(acc['last_ok_at'],num(entry.get('last_ok_at')))
        for cid,acc in screening.items():
            acc['n']=sum(e.get('n',0) for e in acc['entries'] if num(e.get('last_failed_at'))>acc['last_ok_at'])
            if acc['n']<SCREENING_UNAVAILABLE_FAILURES or acc['last_failed_at']<=acc['last_ok_at']:continue
            add('screening_unavailable:'+today+':'+cid,'screening_unavailable','岗位初筛暂不可用','岗位「'+case_labels.get(cid,'')+'」今天首聊前初筛已连续失败 '+str(acc['n'])+' 次'+(f'（最近一次：{acc["reason"]}）' if acc.get('reason') else '')+'。已做：失败的候选人先放下、稍后再看，其他工作照常，没有向候选人发消息。需要：查看模型网关是否可用、执行浏览器里推荐牛人详情能否打开；恢复后此待办自动解除。',
                case_id=cid,job_label=case_labels.get(cid,''))
        # 提示：已撤下首聊且没有进行中会话的岗位可以移除；移除后或恢复首聊、来了新会话时自动解除。
        from .job_changes import OPEN as CHANGE_OPEN,_open_conversations
        from .job_members import normalize as normalize_members
        by_id={c['id']:c for c in cases}
        for member in members:
            if member.get('status') in ('stopped','completed'):continue
            try:config=copy.deepcopy(self.db.get('task',member['id'])['config'])
            except (FileNotFoundError,KeyError):continue
            try:jobs=normalize_members(config)
            except ValueError:continue
            for entry in jobs:
                cid=entry['case_id']
                if entry['outreach']!='withdrawn' or cid not in by_id or _open_conversations(by_id[cid]):continue
                if any(r['task_id']==member['id'] and r.get('case_id')==cid and r['action']=='remove' and r['status'] in CHANGE_OPEN for r in changes):continue
                add('job_removable:'+member['id']+':'+cid,'job_removable','岗位可以移除','岗位「'+case_labels.get(cid,'')+'」已撤下首聊，目前没有进行中的会话。已做：仅提示，任务照常运行。需要：不再需要时可在任务岗位区移除该岗位；不处理也不影响其他岗位。',
                    task_id=member['id'],case_id=cid,job_label=case_labels.get(cid,''))
        # 执行浏览器页面：自动刷新、重置都没修好，或页面上有没发出去的文字（系统不会替你删或发）。
        try:health=self.db.get('page_health',P.state_key)
        except FileNotFoundError:health=None
        # 11-24 20:40 沟通页卡在启动页：系统因页面打不开暂停的任务，按暂停期间自愈的真实状态写明会不会自动恢复。
        from .selection_recovery import page_blocked,page_stuck,PAGE_PROBLEMS,PAGE_MAX_ATTEMPTS
        from .page_health import done_steps
        from .page_advisor import note as advisor_note
        page_members=[m for m in members if page_blocked(m)]
        from .selection_recovery import blank_paused
        blank_members=[m for m in members if blank_paused(m)]
        if blank_members:
            detail,at,next_at=_blank_todo(self.db,blank_members)
            labels='、'.join(filter(None,(case_labels.get(cid,'') for m in blank_members for cid in m.get('case_ids',[]))))
            add('browser_health:blank:'+str(at),'browser_health','BOSS 页面空白，任务已暂停',detail,task_id=blank_members[0]['id'],job_label=labels,
                screenshot=(health or {}).get('screenshot'),next_check_at=next_at)
        elif page_members:
            try:recovery=self.db.get('page_recovery',P.state_key)
            except FileNotFoundError:recovery={}
            paused_at=max(m['history'][-1]['at'] for m in page_members)
            # 执行器还没为这次暂停建立记录时，按当前页面检查推断，不沿用旧的尝试次数与结果。
            if recovery.get('paused_at')!=paused_at:
                recovery={'attempts':0,'next_at':paused_at+600,'page_stuck':page_stuck(health,paused_at),'steps':(health or {}).get('steps') or []}
            # 暂停期间的自愈由运行中的账号执行器完成；执行器没在运行（例如服务重启后）就没有人重试，必须照实说。
            runner=any(r.get('account_runner') and r.get('status') in ('running','waiting') for r in runs)
            from datetime import datetime
            from .daily_report import report_timezone
            def clock(ts):return datetime.fromtimestamp(ts,report_timezone()).strftime('%H:%M') if ts else '稍后'
            labels='、'.join(filter(None,(case_labels.get(cid,'') for m in page_members for cid in m.get('case_ids',[]))))
            attempts=recovery.get('attempts',0)
            done=done_steps(recovery.get('steps')) or '自动处理页面'
            detail=('BOSS 沟通页打不开（停在启动页、“加载中”或内容读不到），系统无法确认输入框里有没有没发出去的文字，已于 '+clock(paused_at)+' 暂停任务'+('「'+labels+'」' if labels else '')+'，没有发送任何消息。'
                    '已做：'+done+('；暂停后又自动检查 '+str(attempts)+' 次' if attempts else '')+'。'+advisor_note(health))
            manual='需要：'+browser_control()+'，确认沟通页正常（可从左侧菜单“消息”进入）后，在任务页手动恢复任务；恢复时会先检查页面并只读核对原会话，恢复后此待办自动解除。'
            result=recovery.get('result')
            if not runner:
                detail+='现在账号执行器没有在运行（例如服务刚重启），系统不会自动重试。'+manual
            elif not recovery.get('page_stuck'):
                detail+='暂停前的页面检查没有显示页面卡住（可能是编辑器本身读不到），这种情况系统不会自动重试。'+manual
            elif result=='capped':
                detail+=str(recovery.get('reason') or '自动尝试次数已用完')+'，系统已停止自动重试。'+manual
            elif result=='precondition' and recovery.get('auto_release'):
                detail+='执行代码已更新，系统正在自动验收并发布新版本（内容未变），期间没有去碰页面；通过后下次检查页面正常会自动恢复任务。未通过会另外生成“代码更新后自动验收未通过”待办，届时按其说明处理后在任务页手动恢复。'
            elif result=='precondition':
                detail+='任务恢复会被拒绝（'+str(recovery.get('reason'))+'），刷新页面解决不了，所以页面恢复后也无法自动恢复任务，系统没有再去碰页面。需要：先按原因处理（例如重新验收发布、运行环境检查），再在任务页手动恢复。'
            elif result=='needs_admin':
                detail+=('暂停期间检查发现：'+PAGE_PROBLEMS.get(recovery.get('reason'),str(recovery.get('reason')))+'。在你处理之前系统不会自动恢复任务。'
                         '需要：'+browser_control()+'处理；处理好后，系统下次检查（约 '+clock(recovery.get('next_at'))+'）确认页面正常就会自动恢复，也可以直接在任务页手动恢复。恢复后此待办自动解除。')
            elif result=='resume_failed':
                detail+=('页面已恢复正常，但任务未能自动恢复（'+str(recovery.get('reason') or '原因未记录')+'）。'
                         +('系统会在下次检查时再试（约 '+clock(recovery.get('next_at'))+'，已试 '+str(attempts)+'/'+str(PAGE_MAX_ATTEMPTS)+' 次）；也可以按原因处理后在任务页手动恢复。' if attempts<PAGE_MAX_ATTEMPTS
                           else '自动尝试次数已用完，系统已停止自动重试。需要：按原因处理后在任务页手动恢复。')+'恢复后此待办自动解除。')
            else:
                when=('现在不在任务执行时段，系统不操作网站；进入时段后（约 '+clock(recovery.get('outside_window_until'))+'）自动再试。' if recovery.get('outside_window_until')
                      else '执行时段内前 3 次约每 10 分钟、之后约每 30 分钟自动再试，最多 '+str(PAGE_MAX_ATTEMPTS)+' 次（已试 '+str(attempts)+' 次，下次约 '+clock(recovery.get('next_at'))+'）。')
                detail+=(when+'页面恢复、并确认没有草稿、没有掉登录或验证后，系统会自动恢复任务并先只读核对原会话，此待办自动解除。'
                         '一般不用处理；如长时间未恢复，可以'+browser_control()+'，从左侧菜单“消息”进入沟通页，页面正常后系统会自动恢复。')
            add('browser_health:paused:'+','.join(sorted(m['id'] for m in page_members))+':'+str(paused_at),'browser_health','BOSS 沟通页打不开，任务已暂停',detail,
                task_id=page_members[0]['id'],job_label=labels,screenshot=(health or {}).get('screenshot'))
        elif health and not health.get('healthy') and time.time()-health.get('at',0)<24*3600:
            if health.get('reason')=='draft_present':
                add('browser_health:draft:'+str(int(health['at']//3600)),'browser_health','执行浏览器里有一段没发出去的文字',
                    _own_draft_note(self.db)+'BOSS 沟通页的输入框里有一段还没发送的文字。为了不丢掉它，系统不会刷新页面，也不会替你发送，这期间自动处理会受影响。'
                    '请'+browser_control()+'，看一下这段文字：需要就手动发出去，不需要就删掉。处理完系统会自动继续，此待办自动解除。',screenshot=health.get('screenshot'))
            elif health.get('exhausted'):
                running=any(m.get('status')=='running' for m in members)
                add('browser_health:exhausted:'+str(int(health['at']//3600)),'browser_health','执行浏览器的 BOSS 页面打不开',
                    'BOSS '+('沟通页' if health.get('kind')=='chat' else '推荐牛人页')+'一直停在“加载中”或内容出不来。系统已'+(done_steps(health.get('steps')) or '自动处理')+'，仍然不行；'+advisor_note(health)
                    +('任务仍在运行，执行器约 10 分钟后会自动再试。收件、回复或开聊会暂时受影响。' if running else '目前没有运行中的任务，系统不会自动重试；恢复任务后执行器会先检查页面。')+
                    '请'+browser_control()+'，看一下画面：可以从左侧菜单“消息”进入沟通页；如果 BOSS 提示网络异常或要求重新登录，按页面提示处理；页面恢复正常后此待办自动解除。',screenshot=health.get('screenshot'))
        for case in cases:
            # 11-27 旧 QE：撤下岗位的旧会话认不出，候选人来了新消息系统也不会回，交给人工。每次新消息一条，管理员回复后可记录处理完成。
            for chat_id,info in (case.get('withdrawn_unreadable') or {}).items():
                if chat_id not in case.get('deferred_chat_ids',[]) or AH.old_chat(case,chat_id,info.get('at')):continue  # 已恢复正常处理或不在列表里了；12-12 旧账号的会话不再提醒
                label=case.get('job',{}).get('label','')
                add('withdrawn_chat:'+case['id']+':'+chat_id+':'+str(int(info.get('at') or 0)),'withdrawn_chat','旧岗位会话需人工回复',
                    (info.get('receiver') or '一位候选人')+'在已撤下的岗位「'+label+'」的会话里有新消息，但系统认不出这条旧会话（会话头部的沟通职位和岗位名对不上），不会自动回复。'
                    '已做：不再定时复核，只在这条会话再有新消息时复核一次。需要：在 BOSS 手动回复这位候选人，处理后填写说明并“记录处理完成”；系统复核通过时此待办自动关闭。',
                    case_id=case['id'],job_label=label)
        # 11-28 警告后降强度 Fix round 1：任务自己的时段和 BOSS 执行时段上限没有交集：任务永远等不到执行时段，不能默默等。时段改到有交集或任务停止后自动关闭。
        from .task_policy import window_status_for
        for member in members:
            if member.get('status') not in ('running','paused'):continue
            try:schedule=self.db.get('task',member['id'])['config'].get('schedule')
            except (FileNotFoundError,KeyError):continue
            if not isinstance(schedule,dict) or not schedule.get('enabled',True):continue
            try:state=window_status_for((member.get('environment_id') or 'boss').split(':',1)[0],schedule)  # 11-30 按平台取上限
            except (KeyError,TypeError,ValueError):continue
            if state['allowed'] or state['next_at'] is not None:continue
            add('schedule_never_runs:'+member['id'],'schedule_never_runs','任务的执行时段落在系统允许的时段之外',
                '这个任务配置的执行时段（'+'、'.join(w['start']+'–'+w['end'] for w in schedule.get('windows') or [])+'）和系统允许的执行时段（'+__import__('cloakup.task_policy',fromlist=['x']).CEILING_TEXT+'）没有重合，任务会一直等待、不会运行。'
                '已做：没有操作网站，任务保持原状态。需要：在任务设置里把执行时段改到与上面的时段有重合，或停止这个任务；改好后此待办自动关闭。',
                task_id=member['id'],job_label='、'.join(filter(None,(case_labels.get(cid,'') for cid in member.get('case_ids',[])))))
        # 11-28 第二批 D：账号当天页面操作用满上限，当天不再操作页面；只有当天用满才出待办（本小时用满系统自己等整点），次日自动关闭。
        from .account_execution import AccountExecution
        # 12-02 第 3b 批 Task 7（Task 3 评审）：每个登记的平台各看各的预算（猎聘的上限随首聊级别）；BOSS 的 key 和文字不变，其他平台的 key 带平台名，由 label_platform_todos 标上【猎聘】。
        from .sourcing_platform import registered as budget_platforms
        from .account_incident import limited as low_speed
        for A in budget_platforms():
            boss=A.platform=='boss';budget=AccountExecution(self.db).action_budget() if boss else AccountExecution(self.db).action_budget(env=A.environment_id)
            if budget['exhausted']!='day':continue
            add('action_budget:day:'+('' if boss else A.platform+':')+budget['day'],'action_budget','今天的页面操作已达上限',
                    '这个 BOSS 账号今天的页面操作（点击、输入、打开或刷新页面、打开会话、滚动列表一段各算 1 次）已用满每天 '+str(budget['day_limit'])+' 次的上限'+('（BOSS 账号异常恢复后的低速期，次日 24 点后恢复原来的上限）' if boss and low_speed(self.db) else '')+'。'
                    '已做：今天不再操作页面，收件、回复和首聊都停下，任务保持运行，下一个执行时段（工作日）开始后自动继续；今天没处理完的来信顺延到那时。登录、验证和风险提示的检查不受影响。'
                    '需要：一般不需要处理；如果今天的操作量明显异常（例如来信不多却很早用满），请看一下日报。此待办过了今天自动关闭。',**({} if boss else {'platform':A.platform}))
        # 12-02 猎聘第 3b 批 Task 7 修正轮 1（设计 6.3）：连续两天回执不明、首聊级别退了一级（级别文档的 demoted，outreach_level.evaluate 记）。
        # 管理员核对后写说明关闭；级别下一次变化（升级、风险回退、管理员调低）时记录清掉，待办自动关闭。只有有级别表的平台会有（猎聘；12-03 起 BOSS 也有），猎聘的由 label_platform_todos 标上【猎聘】。
        from . import outreach_level
        from .sourcing_platform import adapter_for as level_adapter,has_adapter as level_has_adapter
        for platform,table in outreach_level.LEVELS.items():
            try:level_doc=self.db.get(outreach_level.KIND,platform) or {}
            except (FileNotFoundError,KeyError):continue
            demoted=level_doc.get('demoted')
            if not isinstance(demoted,dict):continue
            day,was,now_level=demoted.get('day'),demoted.get('from'),demoted.get('to')
            # 修正轮 2：from == to 只在第 1 级成立（额度已是最低档，没有再降），标题和正文另写。
            if not isinstance(day,str) or not day or any(not isinstance(v,int) or isinstance(v,bool) or not 1<=v<=len(table) for v in (was,now_level)) or now_level>was or (now_level==was and was!=1):continue
            label=(level_adapter(platform).label if level_has_adapter(platform) else '') or platform
            happened=f'{label}连续两天有多条招呼拿不到回执（到 {day} 为止的两个执行日，系统发出的首聊各有超过 1 条回执不明）。'
            need=f'需要：请在{label}'+('“我发起的”' if platform=='liepin' else '沟通列表')+'里核对这些会话是否真的发出；确认无碍后写一句说明关闭本待办。'
            if now_level==was:
                # 12-02 终审 L1：同一段逐日连续的不明只留一条待办（key 用这一段的起始日 since）；第 1 级只有升级会清掉记录，锁定时不会升级，说清楚。
                since=demoted.get('since') if isinstance(demoted.get('since'),str) and demoted.get('since') else day
                ending=('额度现在已锁定，不会自动调高，本待办不会自动关闭，请核对后写一句说明关闭。' if level_doc.get('locked')
                        else '之后哪天首聊正常、额度从最低档调高时，本待办也会自动关闭；额度被锁定期间不会调高，只能写一句说明关闭。')
                add('outreach_level_demoted:'+platform+':'+since,'outreach_level_demoted','首聊回执连续两天不明',
                    happened+f'已做：额度已是最低档，每天上限保持 {table[0].daily} 个，未再下调；不重发这些招呼，收件和回复照常。'+need+ending,platform=platform,since=since)
                continue
            add('outreach_level_demoted:'+platform+':'+day,'outreach_level_demoted','首聊额度已下调',
                happened+f'已做：每天首聊上限从 {table[was-1].daily} 个调到 {table[now_level-1].daily} 个，不重发这些招呼，收件和回复照常。'
                +need+'之后首聊正常的一天过去、额度调回时，本待办也会自动关闭。',platform=platform)
        # 11-28 第四批 B：页面已确认打开正常、某个登记的页面定位今天连续失效（读取类 3 次、发送类 1 次）：BOSS 可能改了页面结构。再次看到它正常或第二天自动关闭。
        S=P.selectors;open_drifts,PAGE_NAMES,candidates,adopted,suppressed,ROUNDS,OVERRIDES,REGISTRY=S.open_drifts,S.PAGE_NAMES,S.candidates,S.adopted,S.suppressed,S.ROUNDS,S.OVERRIDES,S.REGISTRY
        selectors_file='cloakup/'+S.__name__.split('.')[-1]+'.py'  # BOSS：cloakup/boss_selectors.py，与改造前逐字相同
        for drift in open_drifts(self.db):
            send=drift.get('use')=='send';label=drift.get('label') or drift['name'];active=OVERRIDES.get(drift['name'])
            # 11-28 四批终审：正在用的是自动换用的写法时写明是哪个写法、怎么撤销（原写法再次通过只读校验时系统会自己撤下）。
            override=('当前在用的是系统自动换用的写法 '+active+'（原写法 '+REGISTRY[drift['name']]['selector']+'），失效的是这个换用写法；系统会先用原写法只读核对，原写法又能用就自动撤下换用。'
                      '如需立即恢复原写法，在工作台以管理员身份请求 POST /api/selector-overrides/'+drift['name']+'/revert（带 X-Cloakup-Token，请求体 {}）。') if active else ''
            add('selector_drift:'+drift['name']+':'+drift['day'],'selector_drift','BOSS 页面结构可能变了：'+label,
                '在'+PAGE_NAMES.get(drift.get('page'),'BOSS 页面')+'上（地址和页面标志都确认无误、没有掉登录或验证），系统用来找「'+label+'」的页面定位（登记名 '+drift['name']+'）今天已连续 '+str(drift.get('streak'))+' 次一个都没找到或不符合预期，很可能是 BOSS 改了页面结构。'
                +('已做：这是发送用的定位，为免发错人，任务已按页面问题暂停，没有输入或发送任何消息；系统不会自动替换发送用的定位。' if send else '已做：系统照常按原有规则重试，读不到的内容会显示为空或像“加载卡住”，没有因此向候选人发送任何消息。'
                  +(('管理员撤销过这一项自动换用的写法，在登记写法更新之前系统不再自动提议新写法。' if suppressed(self.db,drift['name']) else
                     '系统同时请模型只看页面结构（不含候选人内容）提议新写法，在页面上只读核对连续 '+str(ROUNDS)+' 轮都符合预期才会自动换用（换用时另有提示）。') if drift['name'] in candidates() else '')+override)
                +'需要：请维护者打开执行浏览器（'+browser_view_url()+'）对照页面，在 '+selectors_file+' 更新这一项的定位并按发布流程上线'+('，然后在任务页恢复任务' if send else '')+'；系统再次看到它正常、或第二天不再出现时，此待办自动关闭。')
        # 11-28 第四批 Task 3：读取类页面定位已自动换用新写法：提示管理员（可手动关闭）；删除替换记录后自动关闭。
        for done in adopted(self.db):
            label=done.get('label') or done['name']
            add('selector_override:'+done['name']+':'+str(int(done.get('at') or 0)),'selector_override','BOSS 页面定位已自动更新：'+label,
                '在'+PAGE_NAMES.get(done.get('page'),'BOSS 页面')+'上，系统用来找「'+label+'」的页面定位（登记名 '+done['name']+'）原写法连续失效，模型只看页面结构（不含候选人内容）提议了新写法，'
                '系统在页面上只读核对连续 '+str(done.get('rounds') or ROUNDS)+' 轮都符合预期，已自动换用：原写法 '+str(done.get('old'))+' → 新写法 '+str(done.get('new'))+'。'
                '已做：只换了这一项读取用的定位，发送用的定位和发送前核验都没变，任务照常运行，没有因此向候选人发送任何消息。'
                '需要：请维护者在执行浏览器（'+browser_view_url()+'）对照页面确认新写法，再改进 '+selectors_file+'；'
                '如果新写法不对，在工作台以管理员身份请求 POST /api/selector-overrides/'+done['name']+'/revert（带 X-Cloakup-Token，请求体 {}）即恢复原写法，立即生效（此待办随之关闭）。确认后可手动关闭此待办。')
        # 11-28 终审复核：仍在没停止、没完成的任务里且未撤下首聊的岗位；岗位不再运行后 job_read_held 待办随之关闭（read_hold 只在读取成功时清掉）。
        live_jobs=set()
        for member in members:
            if member.get('status') in ('stopped','completed'):continue
            try:withdrawn={e['case_id'] for e in normalize_members(copy.deepcopy(self.db.get('task',member['id'])['config'])) if e['outreach']=='withdrawn'}
            except (FileNotFoundError,KeyError,ValueError):withdrawn=set()
            live_jobs|={cid for cid in member.get('case_ids',[]) if cid not in withdrawn}
        for case in cases:
            # 会话相关待办只发管理员能处理的，并用大白话写清楚“发生了什么、系统做了什么、你可以做什么”。
            def person_of(chat_id,case=case):
                return next((p for p in case.get('candidates',{}).values() if not p.get('alias_of') and (p.get('conversation') or {}).get('chat_id')==chat_id),None)
            def name_of(person):return (person or {}).get('profile',{}).get('display_name') or '一位候选人'
            for chat_id in case.get('missing_chat_ids') or []:
                if AH.old_chat(case,chat_id):continue  # 12-12 账号交接：旧账号的会话新账号本来就看不到
                person=person_of(chat_id)
                add('missing_chat:'+case['id']+':'+chat_id,'missing_chat',name_of(person)+' 的会话在 BOSS 上找不到了',
                    '系统多次把 BOSS 沟通列表翻到最底部，都找不到和这位候选人的会话。常见原因：会话超过 30 天被平台收起、被删除，或对方换了沟通岗位。'
                    '系统已停止自动查找，也不会再自动回复或追聊这位候选人；其他候选人和新开聊不受影响。'
                    '你可以：在 BOSS 上搜索这位候选人，还想继续沟通就由顾问手动联系；不需要的话，在这里写一句处理说明后关闭即可。会话如果重新出现在列表里，系统会自动恢复处理。',
                    case_id=case['id'],candidate_id=person['id'] if person else None,job_label=case.get('job',{}).get('label',''))
            # 11-28 终审：一个岗位连续 3 次因读取超时被放下（autopilot 写 read_hold），系统只会每 30 分钟再试，要人看一眼。读取成功后自动关闭。
            hold=case.get('read_hold') or {}
            if hold.get('holds',0)>=3 and case['id'] in live_jobs:
                label=case.get('job',{}).get('label','')
                add('job_read_held:'+case['id'],'job_read_held','岗位「'+label+'」的沟通页一直读不出来',
                    '岗位「'+label+'」的沟通页已连续 '+str(hold['holds'])+' 次被放下（每次都是连续 3 次读取超时）。已做：系统只放下这个岗位，其他岗位照常收件和开聊；'
                    '这个岗位约 30 分钟后还会自动重读，期间不收件、不首聊。需要：请打开执行浏览器查看这个岗位的沟通页能否正常打开（例如一直卡在加载）；读取成功后此待办自动关闭。',
                    case_id=case['id'],job_label=label,holds=hold['holds'])
            since=case.get('deferred_chat_since') or {}
            from .autopilot import DEFERRED_RECHECK_LIMIT
            for chat_id in case.get('deferred_chat_ids') or []:
                if AH.old_chat(case,chat_id,since.get(chat_id)):continue  # 12-12 账号交接：旧账号的会话不再提醒
                stopped=(case.get('deferred_chat_failures') or {}).get(chat_id,0)>=DEFERRED_RECHECK_LIMIT
                if time.time()-since.get(chat_id,0)<ISOLATED_TODO_SECONDS and not stopped:continue
                person=person_of(chat_id)
                # 11-28：对不上已知候选人时用列表行上看到的名字和沟通职位，并写明起始时间，管理员才能在 BOSS 上找到这条会话。
                from datetime import datetime
                from .daily_report import report_timezone
                row=(case.get('deferred_chat_seen') or {}).get(chat_id) or {}
                name=name_of(person) if person else (row.get('receiver') or '一位候选人')
                where=('在 BOSS 沟通列表里名字是「'+row['receiver']+'」' if row.get('receiver') else '')+(('、' if row.get('receiver') else '在 BOSS 沟通列表里')+'沟通职位显示「'+row['job_title']+'」' if row.get('job_title') else '')
                where=(where+'，' if where else '')+'本系统岗位「'+case.get('job',{}).get('label','')+'」，从 '+datetime.fromtimestamp(since.get(chat_id,0),report_timezone()).strftime('%m-%d %H:%M')+' 起打不开。'
                # 12-01 3a Task 3 复核遗留：因读不出会话由谁发起放下的（审计 conversation_origin_unknown），写明真实原因，不说成人或岗位对不上。
                if any(a.get('kind')=='conversation_origin_unknown' and (a.get('details') or {}).get('chat_id')==chat_id and a.get('at',0)>=since.get(chat_id,0)-1 for a in __import__('cloakup.case_audit',fromlist=['x']).entries(case,self.db,kinds='conversation_origin_unknown')):
                    add('isolated_chat:'+case['id']+':'+chat_id,'isolated_chat',name+' 的会话一天多都没能接手',
                        '这条会话'+where.replace('起打不开','起暂不接手').replace('BOSS','猎聘')+'系统打开了这条会话，但读不出这条会话由谁发起（最早一条消息没加载出来或看不出是谁发的，或可能对得上的系统首聊回执还不明）；'
                        '为免接手管理员手动发起的会话，系统没有回复或追聊这位候选人，'+('自动重查了 '+str(DEFERRED_RECHECK_LIMIT)+' 次仍读不出，已停止自动重查，只在这位候选人发来新消息时再查一次；' if stopped else '一直在按间隔自动重查；')+'其他候选人和新开聊不受影响。'
                        '你可以：在猎聘打开这条会话看最早一条消息是谁发的；是候选人主动来的可以由顾问手动接续，确认不需要处理的话写一句说明后关闭。系统之后读出来源时会自动解除。',
                        case_id=case['id'],candidate_id=person['id'] if person else None,job_label=case.get('job',{}).get('label',''))
                    continue
                add('isolated_chat:'+case['id']+':'+chat_id,'isolated_chat',name+' 的会话一天多都没能打开',
                    '这条会话'+where+('系统自动重查了 '+str(DEFERRED_RECHECK_LIMIT)+' 次都没能打开（页面上显示的人或岗位和记录对不上），已停止自动重查，只在这位候选人发来新消息时再查一次；' if stopped else '系统一直在自动重试打开这条会话，但页面上显示的人或岗位和记录对不上，')+'所以暂停了对这位候选人的自动回复和追聊；其他候选人和新开聊不受影响。'
                    '你可以：在 BOSS 上找到这位候选人的会话看一眼，如果对方改了名字或换了岗位，由顾问手动接续即可；确认不需要处理的话，写一句说明后关闭。系统之后能正常打开这条会话时会自动解除。',
                    case_id=case['id'],candidate_id=person['id'] if person else None,job_label=case.get('job',{}).get('label',''))
            # 12-01 3a 设计 5.5：发出文字含联系方式被拦下（autopilot.dispatch_reply 记 contact_blocked）。同一条事实／问答只出一条待办（按来源去重），
            # 列出涉及的候选人编号与命中类别，不写号码原文；这些候选人之后都有消息成功发出时自动关闭，管理员也可写说明关闭。
            blocked={}
            for number,c in enumerate(case.get('candidates',{}).values(),1):
                hit=c.get('contact_blocked') or {}
                if c.get('alias_of') or AH.retired(c) or not hit.get('source_id') or any(m.get('status')=='sent' and (m.get('created_at') or 0)>hit.get('at',0) for m in c.get('outbox',[])):continue
                group=blocked.setdefault(hit['source_id'],{'numbers':[],'categories':[],'candidate_ids':[]})
                group['numbers'].append(number);group['candidate_ids'].append(c['id'])
                group['categories']+=[k for k in hit.get('categories') or [] if k not in group['categories']]
            for source,group in blocked.items():
                from .contact_filter import LABELS,CATEGORIES
                label=case.get('job',{}).get('label','');kinds='、'.join(LABELS[k] for k in CATEGORIES if k in group['categories'])
                faq=next((f for f in case.get('faq') or [] if source=='faq:'+hashlib.sha256(str(f.get('question','')).encode()).hexdigest()[:16]),None)
                where=('这段文字来自岗位常见问题「'+faq['question']+'」的答案' if faq else '这段文字来自岗位常见问题（问题已改动或删除）' if source.startswith('faq:')
                       else '这段文字引用了已确认岗位事实或岗位要求（来源序号 '+source[5:].replace('-','、')+'）' if source.startswith('fact:') else '这段文字由系统按对话生成')
                add('contact_blocked:'+case['id']+':'+source,'contact_blocked','发给候选人的回复里有联系方式，已拦下未发送',
                    '岗位「'+label+'」准备发给候选人（编号 '+'、'.join(map(str,group['numbers']))+'）的回复里含有'+kinds+'；按规则不在对话里发联系方式，系统没有发送这条回复，也没有占用发送记录，这些候选人稍后会重新决策。'+where+'。'+
                    ('需要：系统会按逐次拉长的间隔（最长 4 小时）重新生成回复，通常不用处理；如果反复被拦，请看看岗位事实、常见问题或任务规划里有没有联系方式，或由顾问在猎聘手动接续；' if source.startswith('message:')  # 12-01 3a 终审 I2b
                     else '需要：请在岗位页把对应的事实或常见问题里的联系方式改掉（岗位事实两个平台共用，确需保留时请告诉维护方）；')+'这些候选人之后有消息成功发出时此待办自动关闭，也可以写一句说明后关闭。',
                    case_id=case['id'],job_label=label,source_id=source,candidate_ids=group['candidate_ids'],categories=[k for k in CATEGORIES if k in group['categories']])
            # 12-02 猎聘第 3b 批 Task 5：猎聘首聊被放下的两种岗位级原因（autopilot.first_contact 记在 case['first_contact_hold']，核对通过后清掉，待办随之自动关闭）。
            from . import liepin_contact as LC
            held=case.get('first_contact_hold') or {}
            # 12-09 招呼语轮换：开聊弹窗里找不到的备用招呼语（autopilot.first_contact 记在 case['greeting_unavailable']）。管理员重新保存备用招呼语后清掉，待办随之关闭。
            from .job_sourcing import ALTERNATES,UNAVAILABLE
            missing=[t for t in case.get(UNAVAILABLE) or [] if t in ((case.get('job_sourcing') or {}).get(ALTERNATES) or [])]
            if missing:
                label=case.get('job',{}).get('label','')
                add('liepin_greeting_alternate:'+case['id'],'liepin_greeting_alternate','猎聘上找不到岗位「'+label+'」的备用招呼语，已停用',
                    '发生了什么：系统给岗位「'+label+'」开聊时，开聊弹窗的打招呼语里没有与下面的备用招呼语原文完全相同且唯一的一条：'+'；'.join('「'+t+'」' for t in missing)+'。'
                    '已做：那一次没有点“立即开聊”、没有发出消息，发送占位已释放；这句备用招呼语已停用，岗位继续用主句和其余备用句首聊，回复和追聊照常。'
                    '需要：请在猎聘的打招呼语设置里预存这段原文（要完全一致），然后在岗位页重新保存备用招呼语；不想用这一句就在岗位页删掉它再保存。保存生效后此待办自动关闭。',
                    case_id=case['id'],job_label=label,count=len(missing))
            if held.get('kind')=='greeting_contact':
                # 岗位的首聊招呼语里有联系方式：只写类别，不写原文。岗位话术改好（现在的话术查不出联系方式）就关闭，不必等下一批。
                from .contact_filter import LABELS,CATEGORIES,find
                # 12-02 终审：与开聊前的检查（autopilot.first_contact 的 greeting_text）一样查代入岗位名之后的文字；模板不合法时退回原文。
                from .greeting_policy import render as render_greeting
                try:text=render_greeting(case['desired_greeting'],case) if case.get('desired_greeting') else case.get('platform_greeting_text') or ''
                except (ValueError,KeyError):text=case.get('desired_greeting') or ''
                hits=find(text);label=case.get('job',{}).get('label','')
                if hits:
                    add('liepin_greeting_contact:'+case['id'],'liepin_greeting_contact','岗位的首聊招呼语里有联系方式，猎聘首聊已放下',
                        '发生了什么：岗位「'+label+'」记录的首聊招呼语里含有'+'、'.join(LABELS[k] for k in CATEGORIES if k in hits)+'；按规则不在对话里发联系方式。'
                        '已做：系统没有开聊、没有点击任何按钮，也没有建发送记录；这个岗位当天不再首聊，其他岗位的首聊、回复和追聊照常。'
                        '需要：请在岗位页把首聊话术里的联系方式去掉，并把猎聘上预存的打招呼语改成同一段文字（两处原文要完全一致，系统按原文全等选用）。'
                        '岗位话术改好后此待办自动关闭，之后的首聊批次照常进行。',case_id=case['id'],job_label=label,categories=hits)
            # fix round 1：“对不上”的记录只在仍然成立时提醒：岗位的首聊话术或绑定职位已与当时不同（管理员改过）、或岗位不在运行中的任务里了，就不再提醒
            # （记录由执行器在安全点去掉）；管理员也可以写说明关闭，下一批在页面上重新核对。
            elif LC.setup_hold(case) is not None and any(m.get('status')=='running' and case['id'] in m.get('case_ids',[]) for m in members):
                label=case.get('job',{}).get('label','');title=str((case.get('platform_job') or {}).get('title') or label)
                what={'job':'把开聊弹窗的“开聊职位”下拉从头滚到底读完了全部选项，没有岗位绑定的猎聘职位「'+title+'」，或同名的不止一个、分不清是哪一个',
                      'greeting':'开聊弹窗的打招呼语里，没有与岗位首聊话术原文完全相同且唯一的一条（猎聘上的打招呼语与岗位记录不一致）' if held.get('greeting') else '开聊弹窗里找不到这次要用的通用首聊语，也没有唯一选中的一条打招呼语可以直接用',
                      'verify':'在开聊弹窗里选好开聊职位和打招呼语后，系统重读弹窗复核，显示的职位或选中的打招呼语与岗位记录不一致'}.get(held.get('mismatch'),'开聊弹窗里的职位或打招呼语与岗位记录对不上')
                need={'job':'请在猎聘给任意一位候选人点“立即沟通”，看“开聊职位”下拉里有没有「'+title+'」、是不是只有一个：没有就确认它还在招聘中，职位换了就在岗位页重新绑定；有同名的请改名区分',
                      'greeting':'请在猎聘的打招呼语设置里选中一条要用的打招呼语（系统会照用），或者预存与任务概览里“通用首聊语”完全一致的原文' if not held.get('greeting') else '请二选一：① 在猎聘的打招呼语设置里存一条与岗位页完全一致的原文'+('「'+str(held['greeting'])+'」' if held.get('greeting') else '')+'；② 把岗位页的首聊话术改成猎聘上已有的一句（系统不自动跟随平台上的改动）。'
                                 '也可以在猎聘上把要用的那一条设为默认选中（是主招呼语时系统照用选中的那一句）',
                      'verify':'请告知维护方对照页面核对开聊弹窗的结构'}.get(held.get('mismatch'),'请核对岗位绑定的职位和首聊话术')
                add(LC.setup_todo_key(case['id'],held.get('at')),'liepin_contact_setup','猎聘开聊弹窗与岗位记录对不上，岗位「'+label+'」的首聊已放下',
                    '发生了什么：系统给岗位「'+label+'」的一位候选人开聊时，'+what+'。'
                    '已做：系统没有点“立即开聊”、没有发出消息，已关掉弹窗并释放发送占位；这个岗位当天不再首聊，其他岗位的首聊、回复和追聊照常，之后的批次会再核对一次。'
                    '需要：'+need+'。岗位的首聊话术或绑定职位改动后此待办自动关闭；平台那边改好的，下一次开聊核对通过时自动关闭，也可以写一句说明后关闭（下一批会在页面上重新核对）。',case_id=case['id'],job_label=label,mismatch=held.get('mismatch'))
            for c in case.get('candidates',{}).values():
                # 12-12 账号交接：还没在新账号出现的旧候选人不再生成任何候选人层面的待办；在新账号来信的，下面只跳过带 handed_over 的旧发件。
                if c.get('alias_of') or AH.retired(c):continue
                refs={'case_id':case['id'],'candidate_id':c['id'],'job_label':case['job']['label']}
                # 决策暂缓和平台回执核验由执行器自己重试，不发给管理员。
                # 知识库没有答案的问题在下面单独生成待办。
                incoming=c.get('inbox',[])
                # 11-26 周全起：简历归档失败只留在候选人记录里，管理员不知道这份简历没推到飞书群。
                for source,state in (c.get('resume_archives') or {}).items():
                    from .resume_archive import retryable
                    if state.get('status')=='failed' and not retryable(state) and not AH.predates(c,state.get('at')):  # 12-12 交接前的归档失败不再提醒
                        add('resume_archive:'+case['id']+':'+c['id']+':'+source,'resume_archive','简历未能归档','已收到候选人的附件简历，但系统没能下载存档（'+str(state.get('error') or '原因未知')[:120]+'），因此也没有推送到飞书简历群。请在候选人详情的“简历归档”里点重新归档，系统会在下次拜访该会话时重新下载并推送；存档成功后此待办自动解除。',**refs)
                # 11-28 终审：回执不明满 24 小时后系统不再重开会话核对（autopilot.RECEIPT_RECHECK_WINDOW），也不重发；这位候选人的自动回复一直卡着，必须告诉管理员。
                # 管理员在 BOSS 看过后可写说明关闭；消息离开“回执不明”（核实送达或未送达）后自动关闭。
                from .autopilot import RECEIPT_RECHECK_WINDOW
                for m in c.get('outbox',[]):
                    since=m.get('claimed_at') or m.get('created_at')
                    if m.get('status')!='delivery_unknown' or AH.handed_over(m) or not since or time.time()-since<RECEIPT_RECHECK_WINDOW:continue
                    # 11-30 管理员：回执不明超过 7 天不再核对、直接放下（仍记回执不明、不重发），待办随之自动关闭。
                    from .followup import STALE_CONTACT_DAYS
                    if time.time()-since>STALE_CONTACT_DAYS*86400:continue
                    from datetime import datetime
                    from .daily_report import report_timezone
                    who=c.get('profile',{}).get('display_name') or '一位候选人'
                    add('delivery_unconfirmed:'+case['id']+':'+c['id']+':'+str(m['id']),'delivery_unconfirmed',who+' 的一条消息 24 小时仍未确认送达',
                        '系统在 '+datetime.fromtimestamp(since,report_timezone()).strftime('%m-%d %H:%M')+' 给这位候选人（岗位「'+case['job']['label']+'」）发送的一条消息，超过 24 小时仍没拿到平台回执，不知道是否已送达。'
                        '已做：系统已停止自动重开会话核对回执，也不会重发这条消息；在回执确认前不会给这位候选人自动回复。'
                        '需要：请在'+(' BOSS ' if (case.get('platform') or 'boss')=='boss' else adapter_for(case['platform']).label)+'打开和这位候选人的会话，看这条消息是否已发出，必要时由顾问手动接续；看过后写一句说明关闭即可。系统之后核实到回执时此待办自动关闭。',
                        message_id=m['id'],**refs)
                # 12-13 日报：BOSS 同意候选人交换微信／电话后满 3 天仍没看到回执（boss_contact_consent.receipt_unknown），系统不再为它打开会话。
                # 管理员看过后可写说明关闭；之后看到回执（已同意／已交换）或读到对应联系方式时自动关闭。
                PC=adapter_for(case.get('platform') or 'boss').consent;consent_unknown=getattr(PC,'receipt_unknown',None)
                for a in c.get('platform_actions',[]):
                    if not consent_unknown or not consent_unknown(c,a):continue
                    RECEIPT_UNKNOWN_DAYS=PC.RECEIPT_UNKNOWN_DAYS
                    from datetime import datetime
                    from .daily_report import report_timezone
                    from . import browser_view as BV
                    who=c.get('profile',{}).get('display_name') or '一位候选人';word='微信' if a['kind']=='accept_wechat' else '电话'
                    clicked=datetime.fromtimestamp(a['at'],report_timezone()).strftime('%m-%d %H:%M') if a.get('at') else '之前'
                    add('contact_consent_unconfirmed:'+case['id']+':'+c['id']+':'+str(a.get('id') or a.get('at')),'contact_consent_unconfirmed',who+' 的交换'+word+'请求同意后 '+str(RECEIPT_UNKNOWN_DAYS)+' 天仍未看到回执',
                        '发生了什么：'+who+'（岗位「'+case['job']['label']+'」）在 BOSS 上请求交换'+word+'，系统在 '+clicked+' 点了一次“同意”，之后满 '+str(RECEIPT_UNKNOWN_DAYS)+' 天都没在会话里看到“已同意／已交换”的回执，也没读到对方的'+word+'。'
                        '已做：系统已记为回执不明，不会再点“同意”，也不再为核对这条回执打开会话；候选人再来消息时照常处理。'
                        '需要：请'+BV.where_to_operate(adapter_for(case.get('platform') or 'boss'))+'，打开和这位候选人的会话，看交换'+word+'实际显示什么（是否已交换、对方的'+word+'），必要时由顾问手动接续；看过后写一句说明关闭即可。系统之后看到回执或读到'+word+'时此待办自动关闭。',
                        action_id=a.get('id'),**refs)
                # 12-01 3a 设计 5.6：猎聘要简历人工阶段，系统没点按钮，记了“等管理员点击”（liepin_requests.execute）。管理员写说明关闭即确认已点；
                # 页面线索（我方新的非文字消息）或 7 天没人处理（记为未要到）由 liepin_requests.reconcile 解除，待办随之自动关闭。
                from .liepin_requests import ADMIN_PENDING_DAYS,todo_key
                for a in c.get('platform_actions',[]):
                    if a.get('kind')!='ask_resume' or a.get('status')!='admin_pending' or time.time()-(a.get('at') or 0)>ADMIN_PENDING_DAYS*86400:continue
                    who=c.get('profile',{}).get('display_name') or '一位候选人'
                    add(todo_key(case['id'],c['id'],a['id']),'liepin_ask_resume','请在猎聘会话里点一次‘索要简历’',
                        '发生了什么：系统决定向'+who+'（岗位「'+case['job']['label']+'」）要一份简历。猎聘的“索要简历”按钮系统还没见过点了之后的样子，按管理员 12-01 的决定先由人点一次。'
                        '已做：系统没有点击任何按钮，也没有发消息，只记下“等管理员点击”；期间照常回答这位候选人的问题，但不会再用文字要简历，追聊也暂缓到此待办解除后再按底线进行。'
                        '需要：点之前先通知维护方采集页面结构；然后在猎聘打开和这位候选人的会话，亲手点一次“索要简历”（只点这一个，不点索要手机、微信），点完在这里写一句说明关闭，系统据此记为已要过。'
                        '系统看到会话里出现我方新的卡片类消息时也会自动关闭此待办；'+str(ADMIN_PENDING_DAYS)+' 天没人处理会自动关闭、记为没要到，之后系统可能再决定一次。',
                        action_id=a['id'],**refs)
                # 12-02 猎聘第 3b 批 Task 5（设计 4.3）：猎聘首聊人工阶段，Harness 决定联系后系统没点任何按钮，记了一条等管理员代点的首聊记录（autopilot.first_contact）。
                # 系统在“我发起的”里对上后记录转 sent，或 7 天没人处理作废（liepin_contact.expire_admin_pending），待办随之自动关闭。
                from . import liepin_contact as LC,browser_view as BV
                for _p,m in LC.admin_handoffs({'candidates':{c['id']:c}}):
                    if m.get('status')!='admin_pending' or time.time()-m['admin_pending_at']>LC.ADMIN_PENDING_DAYS*86400:continue
                    who=c.get('profile',{}).get('display_name') or '一位候选人';info=m.get('admin_task') or {}
                    add(LC.todo_key(case['id'],c['id'],m['id']),'liepin_first_contact','请在猎聘上亲手打一次招呼',
                        '发生了什么：系统在猎聘上逐条核对后决定联系'+who+'（岗位「'+case['job']['label']+'」）。猎聘的开聊弹窗系统还没在真实页面上点过，第一次先由人来点。'
                        '已做：系统没有点击任何按钮、没有发出消息，只记下“等管理员代点”，并关掉了这位的简历详情页；在这条处理完、维护方核对好页面之前不再开新的首聊批次，回复和追聊照常。'
                        '需要（请按顺序）：① 先告知维护方，由维护方暂停猎聘任务（猎聘只能单机登录，维护方要在你操作的几个停顿只读采集页面）。'
                        +(('② 用可操作模式打开猎聘的执行浏览器：'+browser_view_url('liepin',control=True)+'（默认的 noVNC 只能看）。'
                        '在执行浏览器里新开一个标签页（不要在沟通页标签里操作）；打开 noVNC 左侧工具栏的“剪贴板”，把下面的详情页地址粘贴进去，再点进新标签页的地址栏按 Ctrl+V、回车：')
                          if BV.viewer_available() else '② 在'+BV.desk_hint(adapter_for('liepin'))+'里新开一个标签页（不要在沟通页标签里操作），把下面的详情页地址粘贴到地址栏、回车：')
                        +str(info.get('detail_url') or '（地址未记到，请按简历标识在猎聘找人页查找）')+'（简历标识 '+str(info.get('resume_no') or '未记到')+'，即详情页地址里的 res_id_encode；详情页上的“简历编号”与它相同）。'
                        '③ 点“立即沟通”，弹窗出现后停一下，等维护方采集。'
                        '④ 开聊职位选「'+str(info.get('job_title') or '')+'」，打招呼语选与这段原文完全一致的那一条：「'+str(info.get('greeting') or m.get('text') or '')+'」，然后点“立即开聊”。'
                        '⑤ 发出后停一下，等维护方采集；发出后弹出的“一键免费开聊”请点 × 关闭，不要点“免费开聊”，也不要动里面的任何勾选框。'
                        '⑥ 发出后请关闭您打开的简历详情页，再告诉维护方恢复任务。'
                        '交出后到您亲手打招呼前，请不要用同一条招呼语在同一职位上联系其他同姓的人，否则系统可能认不清是哪一位。'
                        '之后系统在沟通列表“我发起的”里对上这位、首条消息与上面的招呼语一致时，会把记录转为已发出并自动关闭此待办；'+str(LC.ADMIN_PENDING_DAYS)+' 天没人处理，此待办自动关闭、记录作废，这位不再联系。'
                        '如已发出，关闭时备注写“已发”；如决定不联系，备注写别的内容。写“已发”的，记录继续等系统在“我发起的”里核对；写别的，记录作废、这位不再联系，第二天起系统可以再交出下一位。',
                        message_id=m['id'],**refs)
                # 12-02 终审 I2：系统发出的首聊（approval_actor=automation）已提交、回执里没有会话（详情页按钮变了），或欠核对结果的行一直没有结果，
                # 超过 24 小时还没在“我发起的”里对上：候选人在那条会话里回复也不会被处理，要人看。记录拿到会话回执（或不再未对上）时自动关闭，也可以写说明关闭。
                # 12-02 终审复审：只看猎聘岗位；BOSS 首聊在对方回复前本来就没有会话，不出这条待办（BOSS 行为不变）。
                owed=case.get('first_contact_owed') or {}
                for _p,m in (LC._first_contacts({'candidates':{c['id']:c}}) if (case.get('platform') or 'boss')=='liepin' else ()):
                    unmatched=m.get('approval_actor')=='automation' and not (c.get('conversation') or {}).get('chat_id') and not ((m.get('receipt') or {}).get('conversation') or {}).get('chat_id') and (
                        m.get('status')=='sent' or m['id'] in owed and m.get('status') in ('sent','delivery_unknown'))
                    if not unmatched or time.time()-LC.reference_at(m)<86400:continue
                    number=list(case.get('candidates',{})).index(c['id'])+1;url=(m.get('admin_task') or {}).get('detail_url') or (m.get('receipt') or {}).get('url') or ''
                    url=url if '/resume/' in url else '';resume=str((c.get('profile') or {}).get('geek_id') or c['id'].split(':',1)[-1])
                    add(LC.unmatched_todo_key(case['id'],c['id'],m['id']),'liepin_first_contact_unmatched','已发出的招呼没能在沟通页对上',
                        '发生了什么：系统给岗位「'+case['job']['label']+'」的候选人（编号 '+str(number)+'）发出的首聊招呼，超过 24 小时还没能在猎聘沟通列表“我发起的”里对上是哪一条会话'
                        +('（有几条可能的会话一直没核对出结果）' if m['id'] in owed else '')+'；这位在那条会话里回复的话，系统不会看到、也不会回复。'
                        '已做：系统没有重发，也没有接手任何会话；之后每轮仍会在“我发起的”里核对，'+str(LC.ADMIN_PENDING_DAYS)+' 天后不再找。'
                        '需要：请在猎聘“我发起的”里找到这位，如对方已回复请人工接续（'+('简历详情页：'+url+'，' if url else '')+'简历标识 '+resume+'，即详情页地址里的 res_id_encode）；看过后写一句说明关闭即可。系统之后对上这条会话时此待办自动关闭。',
                        message_id=m['id'],**refs)
                # 12-01 3a 设计 5.7：候选人发来卡片类消息（autopilot.hold_for_card 记 manual_review），系统不回复、不点卡片按钮；
                # 管理员写说明关闭即由 autopilot.clear_manual_review 清除、恢复处理；字段被清除后此待办随之自动关闭。
                review=c.get('manual_review') or {}
                if review.get('kind')=='card':
                    from .autopilot import manual_review_todo_key
                    who=c.get('profile',{}).get('display_name') or '一位候选人'
                    add(manual_review_todo_key(case['id'],c['id'],str(review.get('message_id') or '')),'liepin_manual_card','请人工查看'+who+'发来的卡片类消息',
                        '发生了什么：'+who+'（岗位「'+case['job']['label']+'」）在猎聘会话里发来一条卡片类消息（可能是附件简历、平台卡片或交换电话／微信的请求），系统看不懂它的内容。'
                        '已做：系统没有自动回复，也没有点卡片上的任何按钮（不同意交换联系方式）；此待办关闭前不会自动回复这位候选人。'
                        '需要：请在猎聘打开和这位候选人的会话查看：是附件简历就请人工查看并下载归档；是交换联系方式请求或其他卡片就由顾问处理。'
                        '处理完在这里写一句说明关闭，系统随后恢复对这位候选人的自动处理（这条卡片本身不再自动回复）。',
                        message_id=review.get('message_id'),**{k:review[k] for k in ('scene_id','scene_at','scene_failed') if k in review},**refs)
                # 对话因隐私规则暂缓时，候选人来信不会自动回复：必须让管理员看到，由顾问在平台接续。
                from .decision_runtime import is_privacy_hold
                if is_privacy_hold(c.get('decision_hold')) and c.get('status') not in ('closed','do_not_contact'):
                    add('privacy_hold:'+case['id']+':'+c['id'],'decision','对话需要隐私复核后人工接续',
                        '这段对话里有系统无法可靠隐去的身份或机构信息，按隐私规则没有发给模型，候选人的来信暂时不会自动回复（收到简历的致谢仍会照常发送）。请在沟通记录中查看，由顾问在平台上回复；对话有新消息后系统会自动重新检查，恢复正常后此待办自动解除。',**refs)
                # 11-28 第三批 F：Harness 连续选“等待”但来信未处理的挂起由执行器按退避重开模型；同一位连续挂起满 6 次（约一天）才要人看。
                # 候选人来新消息、配置变化、模型改选其他动作（挂起清除）后自动关闭。等管理员补答的挂起已有问题待办，不在这里重复。
                from .decision_runtime import HARNESS_WAIT_TODO_HOLDS,latest_incoming
                held=c.get('decision_hold') or {}
                if held.get('kind')=='harness_wait' and not held.get('awaiting_admin') and c.get('decision_hold_waits',0)>=HARNESS_WAIT_TODO_HOLDS and held.get('reply_id')==(latest_incoming(c) or {}).get('external_id') and held.get('config_revision')==case.get('config_revision',0) and c.get('status') not in ('closed','do_not_contact'):
                    add('harness_wait:'+case['id']+':'+c['id'],'decision','Harness 多次选择等待，来信仍未处理',
                        '这位候选人的最新来信还没处理，Harness 已连续 '+str(c['decision_hold_waits'])+' 次选择“等待”。已做：系统按 5 分钟、15 分钟、1 小时、4 小时逐次拉长间隔自动重新决策，期间没有向候选人发消息。'
                        '需要：请在沟通记录中查看这条来信，检查任务规划是否覆盖这种情况（可在任务规划对话里补充后重规划），或由顾问在平台上接续；候选人来新消息、配置更新或系统改选其他动作后此待办自动解除。',**refs)
                # 11-26 17:36 伍礼鹏：问题后面跟着简历卡片时，语义判断针对的是卡片前的问题（与回复用同一个 reply_target），不是最后一条。
                from .decision_runtime import reply_target,_resume_card
                target=reply_target(c,case.get('platform') or 'boss')  # 12-01 3a 终审 M1：按岗位所属平台
                cards={m.get('external_id') for m in c.get('history',[]) if m.get('direction')=='in' and m.get('card')}  # 12-01 3a 设计 5.7：卡片转人工另有待办
                for last in incoming:
                    if last.get('external_id') in cards or AH.predates(c,last.get('observed_at')):continue  # 12-12 交接前的来信属于旧账号，不再出待办
                    # 已对这条问题发出实质回答并确认送达：管理员补充的答案已经给到候选人，待办完成。
                    if answered(c,last['external_id']):continue
                    if _resume_card(last):continue
                    from .conversation_semantics import current as semantic_current
                    semantic=semantic_current(case,c)
                    if semantic and (not target or last['external_id']!=target.get('external_id') or semantic['answer']['action']!='defer'):continue
                    # 知识库答不上就立刻生成待办，不等模型分类，也不等浏览器把会话点开。
                    is_permission_text=P.resume.is_permission_text
                    text=last.get('text','').strip()
                    platform_card=last.get('platform_control') or is_permission_text(text) or bool(re.fullmatch(r'我想要?和您交换(?:微信|电话)[，,]?\s*您是否同意\s*(?:拒绝\s*同意)?',text))
                    routine_interest='对这份工作很感兴趣' in text and bool(re.search(r'深入沟通|进一步沟通',text)) and not bool(re.search(r'薪|待遇|提成|底薪|地点|地址|工作时间|合作|合同',text))
                    if platform_card or routine_interest:continue
                    labels=intent_labels(last.get('text',''))
                    feedback=next((r for r in reversed(planning) if r.get('case_id')==case['id'] and r.get('candidate_id')==c['id'] and r.get('reply_id')==last['external_id']),None)
                    waiting=feedback and (feedback['status']!='succeeded' or c.get('pending_question_id')==last['external_id'])
                    route=semantic['answer']['action'] if semantic else answer_question(case,last.get('text',''))['action']
                    if (waiting or route=='defer') and not set(labels)&{'decline','identity','later'} and c.get('status') not in ('closed','do_not_contact'):
                        add('question:'+case['id']+':'+c['id']+':'+last['external_id'],'question','候选人问题需顾问确认','请在沟通记录中查看原问题，补充已确认的岗位事实或由顾问接续；系统不会猜测具体条件。',planning_request_id=feedback['id'] if feedback else None,question=last.get('text',''),reply_id=last['external_id'],topic=question_topic(last.get('text','')),**refs)
                # 已取得简历后转顾问接续属于正常流程：简历已由飞书简历群交付，不再生成“待顾问接续”待办，也不推送给管理员。
                # 候选人上的 handoff 标记保留，用于阻止后续追聊；异常（发送失败、问题待答等）仍照常生成待办。
        self._handover_todos(add,cases)
        # 12-09 Windows 去掉 VNC Task 2：平台浏览器资料和另一个平台共用目录或种子相同，启动前被拒绝（browser_isolation.prepare 记库）；下一次启动校验通过（记 ok）自动关闭。
        from .browser_isolation import KIND as BI_KIND, todos as bi_todos
        for item in bi_todos(self.db.list(BI_KIND)):
            # 不用 platform 引用：正文里同时写着两个平台，不能被 label_platform_todos 换掉。
            add(item['key'],'browser_isolation',item['title'],item['detail'])
        # 12-20 issue #40：任务启用了飞书通知但运行环境缺应用凭据：待办和简历一条都推不出去，原来只在任务设置里有一句话，积压了 32 条没人发现。
        from .task_notifications import enabled_tasks,missing_credentials,rejected
        missing=missing_credentials();waiting=enabled_tasks(self.db) if missing else []
        if waiting:
            add('notifications_unconfigured','notifications_unconfigured','飞书通知没有配置好，提醒和简历都推不出去',
                '发生了什么：任务'+'、'.join('「'+str((t.get('config') or {}).get('name') or t['id'][:8])+'」' for t in waiting[:5])+'启用了飞书通知，但运行环境缺少 '+'、'.join(missing)+'。'
                '已做：通知先存着，没有发送；补齐后仍有效的会自动补推，已处理的待办不再推。'
                '需要：在飞书开放平台的自建应用“凭证与基础信息”里取 App ID 和 App Secret；Windows 专用机写进部署目录的 data/docker/lark.env（LARK_APP_ID=、LARK_APP_SECRET= 各一行），Docker 部署设成环境变量，然后重启工作台。不要把 Secret 填进页面或发给别人。'
                '不需要飞书通知的，在任务设置里关掉即可。配置好或关掉后此待办自动关闭。')
        # 12-22 日报 issue #65、#67：凭据有、但飞书一直拒收（应用不在群里、没有权限、接收目标不对），原来只会每小时重试，管理员不知道。
        refused=[] if missing else rejected(self.db)
        if refused:
            names={t['id']:str((t.get('config') or {}).get('name') or t['id'][:8]) for t in self.db.list('task')};resumes=sum(i['kind']=='resume' for i in refused)
            why=max(refused,key=lambda i:i.get('updated_at') or 0).get('rejected_error') or ''
            add('notifications_rejected','notifications_rejected','飞书一直拒收通知，提醒或简历推不出去',
                '发生了什么：任务'+'、'.join('「'+x+'」' for x in dict.fromkeys(names.get(i['task_id'],i['task_id'][:8]) for i in refused[:50]))+'的飞书通知多次被拒收，积压'
                +'、'.join(filter(None,(str(resumes)+' 份简历' if resumes else '',str(len(refused)-resumes)+' 条待办提醒' if len(refused)>resumes else '')))+'。最近一次：'+why+'。'
                '已做：通知都留着，系统约每小时再试一次，没有丢；寻访不受影响。'
                '需要：'+'；'.join(filter(None,('确认飞书应用机器人还在简历群里、群没有换过' if resumes else '','确认任务设置里的待办接收人属于这个飞书应用' if len(refused)>resumes else '','确认飞书开放平台里应用已启用、有发消息和上传文件的权限，凭据没有更换过')))
                +'。处理好后系统自动补推，全部推出去后此待办自动关闭；不再需要飞书通知的，在任务设置里关掉。')
        # 12-24 issue #86：人工停机后再启动，任务保持暂停（workbench.hold_after_manual_stop）；任务恢复或停止后自动关闭。
        for member in self.db.list('account_task'):
            last=(member.get('history') or [{}])[-1]
            if member.get('status')!='paused' or last.get('reason')!='manual_stop':continue
            labels='、'.join(filter(None,(case_labels.get(cid,'') for cid in member.get('case_ids',[]))))
            add('manual_stop:'+member['id']+':'+str(last.get('at')),'manual_stop','人工停机后任务保持暂停',
                '上次是人工停机，服务已重新启动。'+('任务「'+labels+'」' if labels else '这个任务')+'没有自动恢复，期间不收件、不回复。需要：确认可以继续后在任务页点“继续”；任务恢复后此待办自动关闭。',
                task_id=member['id'],job_label=labels)
        # 12-03 Windows 本机迁移 Task 3：启动器 1 小时内满 5 次意外退出后停止自动重启（scripts/windows_run.py 写 halted.json），
        # 标记在就出待办，不在就自动关闭（管理员手动重启后，启动器等工作台连续运行满 10 分钟才删掉标记）。
        from datetime import datetime
        from .daily_report import report_timezone
        halted=self.root/'launcher'/'halted.json' if self.root else None
        if halted and halted.exists():
            try:info=json.loads(halted.read_text(encoding='utf-8'))
            except (OSError,ValueError):info={}
            info=info if isinstance(info,dict) else {}
            at=info.get('at') if isinstance(info.get('at'),(int,float)) else None
            day=datetime.fromtimestamp(at,report_timezone()).date().isoformat() if at else datetime.now(report_timezone()).date().isoformat()
            add('launcher_halted:'+str(at),'launcher_halted','工作台多次意外退出，启动器已停止自动重启',
                '工作台 1 小时内意外退出 '+str(info.get('restarts','多'))+' 次（最近一次退出码 '+str(info.get('last_exit','未知'))+'），启动器已停止自动重启，期间没有操作网站。'
                '请查看 data/logs/error-'+day+'.jsonl（以及同日的 data/logs/workbench-console-'+day+'.log）找到原因，处理后在任务计划程序里手动运行 cloakup-workbench；重新运行后工作台连续正常运行约 10 分钟，此待办自动关闭。')
        # 12-12 岗位文档瘦身第 2 批：某个岗位的审计记录没能全部搬进审计表（case_audit.migrate）。原记录仍在岗位文档里，迁移成功后记录删除、待办自动关闭。
        for r in self.db.list('audit_migration'):
            if r.get('status')!='failed':continue
            add('audit_migration:'+str(r.get('id')),'audit_migration_failed','岗位审计记录迁移没有完成',
                '岗位「'+str(r.get('label') or '')+'」的审计记录搬到新的存放位置时，有 '+str(r.get('missing','若干'))+' 条没有写进去（共 '+str(r.get('entries','若干'))+' 条）。原记录仍留在岗位里，一条没删，岗位照常运行；'
                '系统每次启动会再试一次，成功后此待办自动关闭。连续几次都不成功，请把 data/logs/state-<日期>.jsonl 里的 audit_migration 记录交给维护人员。',case_id=r.get('id'))
        # 12-10 BOSS 现场改动 2：还没建档的新来信认不出只放下这一条（autopilot.sync_and_follow），连续两个自然日都认不出才请管理员看一眼。
        # 只写条数：会话标识和称呼不进待办。接手成功（记录清掉）或今天没再看到这条会话后自动关闭。
        from .autonomy import day_key as _today
        from .sourcing_platform import registered
        for adapter in registered():
            streaks=getattr(adapter.chat,'unreadable_streaks',None);unreadable=streaks(self.db) if streaks else 0
            if not unreadable:continue
            add('new_chat_unreadable:'+adapter.platform+':'+_today(),'new_chat_unreadable',adapter.label+' 上有新来信连续两天认不出岗位',
                '发生了什么：'+adapter.label+' 沟通列表里有 '+str(unreadable)+' 条本机还没接手的新会话，系统昨天和今天点开后都没能核实它属于哪个岗位（列表里定位超时、详情没打开或头部读不出沟通职位）。'
                '已做：这几条没有接手、没有回复，今天不再点开；其他来信、回复和首聊照常，任务没有暂停。'
                '需要：请在 '+adapter.label+' 沟通页看一下带未读的新会话，属于在招岗位的由顾问直接回复；系统明天还会再试，接手成功后此待办自动关闭，也可以写一句说明后关闭。',
                count=unreadable,platform=adapter.platform)
        # 12-22 issue #39：中断后补读仍没找到、或点开后认不出岗位的新来信。只写条数和中断时段；接手成功（记录清掉）或一周没再看到后自动关闭。
        from . import inbox_catchup
        for adapter in registered():
            missed=inbox_catchup.stuck(self.db,adapter.platform)
            if not missed:continue
            stamp=lambda at:datetime.fromtimestamp(at,report_timezone()).strftime('%m-%d %H:%M')
            gap=missed['gap'];span='（最近一次中断：'+stamp(gap['from'])+' 到 '+stamp(gap['to'])+'）' if gap.get('from') and gap.get('to') else ''
            add('inbox_missed:'+adapter.platform+':'+str(int(missed['latest'])),'inbox_missed',adapter.label+' 上有新来信没能接手',
                '发生了什么：'+adapter.label+' 上有 '+str(missed['count'])+' 条新来信，系统往下翻沟通列表没找到，或点开后认不出属于哪个岗位'+span+'。'
                '已做：这几条没有接手、没有回复；其他来信、回复和首聊照常，任务没有暂停。'
                '需要：请在 '+adapter.label+' 沟通页'+('的“新招呼”里' if adapter.platform=='liepin' else '')+'查看还没回的新会话，属于在招岗位的由顾问直接回复。系统还会有限次再找，接手成功后此待办自动关闭，也可以写一句说明后关闭。',
                count=missed['count'],platform=adapter.platform)
        # 12-07 管理员：平台日报用飞书发给管理员；重试用完仍没发出就生成待办，之后发出或关掉自动发送即自动关闭。
        from .platform_report import KIND as PR_KIND, settings as pr_settings
        if pr_settings(self.db)['enabled']:
            for report in self.db.list(PR_KIND):
                delivery=report.get('delivery') or {}
                if delivery.get('status')=='failed':
                    add('platform_report_failed:'+report['id'],'platform_report_failed',report['label']+' 平台日报 '+report['day']+' 没能发出',
                        '系统按设置用飞书把这份日报发给 '+str(delivery.get('recipient') or '收件人')+'，重试 '+str(delivery.get('attempts'))+' 次仍失败：'+str(delivery.get('error') or '原因未记录')+'。报告已保存在 data/reports/'+report['day']+'-'+report['platform']+'.html。'
                        '需要：检查飞书应用的可用范围是否包含收件人、是否有给用户发消息和按邮箱查用户的权限；处理好后在工作台“日报”里重新发送，发出后此待办自动关闭。')
        # 12-26 日报上传：没传上去、或查出可能含候选人信息没有上传，各一条；补传成功或关掉上传后自动关闭。
        from .ops_report import UPLOADS as OPS_UPLOADS, settings as ops_settings
        if ops_settings(self.db)['enabled']:
            uploads=sorted(self.db.list(OPS_UPLOADS),key=lambda r:r['id'])
            days=lambda rows:'、'.join(r['id'].replace(':boss',' BOSS').replace(':liepin',' 猎聘') for r in rows[-6:])
            failed=[r for r in uploads if r.get('status')=='failed'];blocked=[r for r in uploads if r.get('status')=='blocked']
            if failed:
                add('ops_report_failed','ops_report_failed',f'{len(failed)} 份日报没能上传到仓库',
                    '发生了什么：'+days(failed)+' 的日报没能上传，原因：'+str(failed[-1].get('error') or '未记录')+'。已做：系统已停止重试这几份，寻访不受影响，日报仍在本机 data/reports/。'
                    '需要：按原因处理（令牌写在 data/docker/ops.env，改完要重启），然后在“执行环境”的“日报上传”点“测试上传”；通过后系统自动补传，此待办自动关闭。',count=len(failed))
            if blocked:
                kinds={'phone':'手机号','email':'邮箱','conversation':'会话编号','feishu':'飞书编号','candidate':'候选人姓名或称呼'}
                hits='、'.join(sorted({('岗位名' if str(path).startswith('jobs') else '其他字段')+'里像'+kinds.get(kind,'身份信息') for r in blocked for kind,path in r.get('violations') or []}))
                add('ops_report_blocked','ops_report_blocked',f'{len(blocked)} 份日报可能含候选人信息，没有上传',
                    '发生了什么：上传前检查 '+days(blocked)+' 的日报，发现'+hits+'。已做：这几份没有上传，寻访不受影响。'
                    '需要：是岗位名的，请改掉岗位名里的这类文字；其他字段请把这条待办告诉开发者。改好后在“执行环境”的“日报上传”点“测试上传”，系统重新检查并补传，此待办自动关闭。',count=len(blocked))
        # 12-04 管理员“以仓库为准”：方案更新（或任务还没用上方案）后提醒管理员核对原文并一键应用；全部用上后自动关闭。
        # 方案里有发给候选人的话术和提示词，按约束 6 和“新话术先给管理员确认”，不由系统自动应用。
        from .scenario_workspace import pending_apply
        policy_labels={'goal':'目标','instructions':'沟通策略','greeting_template':'问候语模板','planning_prompt':'规划提示词','conversation_prompt':'对话提示词','execution':'通用执行参数','plan':'通用计划'}
        task_names={t['id']:t['config'].get('name') or t['id'] for t in self.db.list('task')}
        for template_id,task_ids in pending_apply(self.db).items():
            try:template=self.db.get('scenario_template',template_id)
            except FileNotFoundError:continue
            changed=set();unbound=[]
            for tid in task_ids:
                try:old=self.db.get('scenario_version',self.db.get('scenario_binding',tid)['version_id'])['policy']
                except (FileNotFoundError,KeyError):unbound.append(tid);continue
                changed|={k for k in policy_labels if old.get(k)!=template['policy'].get(k)}
            last=next((r for r in self.db.list('scheme_apply_all') if r['id']==template_id),None)
            note=('上次一键应用没有完成（'+str(last.get('error') or last['status'])+'），任务已按原版本恢复或保持暂停。') if last and last.get('status') in ('failed','partial','interrupted') else ''
            add('scheme_pending_apply:'+template_id+':'+str(template['revision']),'scheme_pending_apply',
                str(template.get('name') or '场景方案')+'方案有更新，'+str(len(task_ids))+' 个任务待应用',
                '待应用的任务：'+'、'.join(str(task_names.get(t,t)) for t in task_ids)+'。'
                +('这次方案改了：'+'、'.join(policy_labels[k] for k in policy_labels if k in changed)+'。' if changed else '')
                +('其中 '+str(len(unbound))+' 个任务还没用上这份方案。' if unbound else '')+note
                +'这些内容会影响发给候选人的话术，系统不会自动应用。请在“高级 → 场景模板”打开这份方案核对原文，然后点“应用到全部待更新任务”：'
                '系统会先暂停其中运行中的任务、等安全点，隔离验收通过后发布并恢复运行；没通过的保持原版本。全部任务用上新方案后这条待办自动关闭。')
        label_platform_todos(desired,members,cases,runs,errands)
        for item in desired.values():
            if item['kind']=='question':
                item['related_count']=sum(1 for other in desired.values() if other['kind']=='question' and other['case_id']==item['case_id'] and other['topic']==item['topic'])
        now=time.time()
        for ident,item in desired.items():
            old=existing.get(ident)
            if not old:
                self.db.put('attention',ident,{**item,'status':'pending','created_at':now,'updated_at':now,'history':[{'at':now,'action':'created'}]})
            elif old.get('auto_resolved'):
                old.update(status='pending',auto_resolved=False,updated_at=now)
                old['history'].append({'at':now,'action':'reopened'})
                self.db.put('attention',ident,old)
            # 12-11：内容没变就不重写（原先每次对账把全部在册待办原样写一遍，约 10 秒一次、线上约 65 条）。
            if old and not old.get('auto_resolved') and any(old.get(k)!=v for k,v in item.items()):
                old.update(item)
                self.db.put('attention',ident,old)
        for ident,old in existing.items():
            if ident not in desired and old['status']!='resolved':
                old.update(status='resolved',auto_resolved=True,updated_at=now)
                retired_delivery=old.get('kind')=='delivery'
                note='消息回执转为后台会话同步，不再按时间生成异常待办；仅清理提醒，未改变发送状态或防重发记录。' if retired_delivery else None
                if retired_delivery:old.update(note=note,retired_reason='routine_delivery_observation')
                old['history'].append({'at':now,'action':'source_cleared',**({'note':note} if note else {})})
                self.db.put('attention',ident,old)
        return sorted(({**t,'manual_close':t.get('kind') not in AUTO_CLOSE_ONLY} for t in self.db.list('attention')),key=order)

    def _handover_todos(self,add,cases):
        """12-12 账号交接（设计 §5.5、§5.8）：每个待重新绑定的岗位一条；当前交接记录在等新账号登录、放弃了简历、或没完成时各一条。"""
        used={}
        for case in cases:
            if not case.get('needs_rebind'):continue
            platform=case.get('platform') or 'boss'
            if platform not in used:used[platform]=AH.in_use(self.db,platform)
            if case['id'] not in used[platform]:continue  # 终审 I-2：停止、完成的任务里的岗位不再出待办（以后再进任务时仍要先重新绑定）
            A=adapter_for(platform);label=case.get('job',{}).get('label','')
            how='在岗位页点重新绑定，选新账号职位列表里与岗位名称相同的职位（名称不同时请新建岗位）' if platform=='boss' else '在岗位页重新选择猎聘职位'
            add('account_rebind:'+case['id'],'account_rebind','岗位「'+label+'」要在新账号里重新绑定职位',
                '发生了什么：'+A.label+'招聘账号已交接，岗位「'+label+'」原来绑定的是旧账号的职位，已解除。'
                '已做：系统不为这个岗位收件、回复和首聊，其他已绑定的岗位不受影响，没有向候选人发消息。'
                '需要：新账号登录后读一次职位列表，'+how+'；绑定后此待办自动关闭。',case_id=case['id'],job_label=label,platform=platform)
        from .sourcing_platform import registered
        for A in registered():
            rec=AH.current(self.db,A.platform)
            if not rec:continue
            refs={'platform':A.platform,'handover_id':rec['id']};state=rec.get('state')
            if AH.rolling_back(self.db,A.platform):
                error=str(rec.get('error') or '回滚在换回登录资料后中断')
                add('account_handover_stuck:'+rec['id']+':rollback','account_handover_stuck',A.label+'账号交接回滚没有完成',
                    '发生了什么：'+A.label+'账号交接回滚已把登录资料目录换回旧账号，但按快照恢复记录没有完成：'+error+'。'
                    '已做：该平台在回滚完成前不启动任何运行或任务，任务保持暂停，没有向候选人发消息。'
                    '需要：在执行环境卡片再点一次“回滚”接着完成，或重启一次工作台（重启时会接着完成）；仍不行请把 data/logs/state-<日期>.jsonl 里 type=account_handover 的记录交给维护人员。完成后此待办自动关闭。',error=error[:300],**refs)
            elif state=='waiting_login':
                add('account_handover_login:'+rec['id'],'account_handover_login',A.label+'账号已交接，请登录新账号',
                    '发生了什么：'+A.label+'账号交接已完成，旧账号的登录资料已存档，旧候选人已标为已交接（不再首聊，来信照常回复），按账号的计数已清零。'
                    '已做：该平台的任务保持暂停，系统不会自动恢复。'
                    '需要（按顺序）：① 在执行环境卡片点“打开浏览器登录”，用新账号登录；② 在岗位页读一次职位列表；③ 逐个岗位重新绑定职位；'
                    '④ 全部岗位绑定后系统自动对任务跑隔离验收并发布，不需要手动；⑤ 确认新账号正常后，在任务页点恢复任务。'
                    '登录检查通过后此待办自动关闭，重新绑定的待办留到各岗位绑定为止。交接错了且新账号还没发过消息时，可以在执行环境卡片点“回滚”。',**refs)
            if rec.get('abandoned_resumes'):
                by_case={c['id']:c for c in cases};groups={}
                for cid,pid in rec['abandoned_resumes']:
                    people=list((by_case.get(cid) or {}).get('candidates') or {})
                    groups.setdefault(cid,[]).append(str(people.index(pid)+1) if pid in people else '（已不在岗位里）')
                where='；'.join('岗位「'+str((by_case.get(cid) or {}).get('job',{}).get('label') or cid)+'」候选人编号 '+'、'.join(nums) for cid,nums in groups.items())
                add('account_handover_resumes:'+rec['id'],'account_handover_resumes',A.label+'账号交接时放弃了 '+str(len(rec['abandoned_resumes']))+' 位候选人的简历',
                    '发生了什么：交接'+A.label+'账号时，管理员选择放弃还没收完的简历（候选人已申请发简历未同意、待归档或归档失败）。涉及：'+where+'。'
                    '已做：这些人已随旧账号交接，系统不会在新账号里接收或归档这些简历，没有向候选人发消息。'
                    '需要：仍需要这些简历的话请另行联系获取；看过后写一句说明关闭即可。',count=len(rec['abandoned_resumes']),**refs)
            if state=='aborted':
                error=str(rec.get('error') or '原因未记录')
                add('account_handover_failed:'+rec['id']+':'+state,'account_handover_failed',A.label+'账号交接没有完成',
                    '发生了什么：'+A.label+'账号交接中止了：'+error+'需要：按上面的说明处理后，在执行环境卡片重新发起交接；不再交接的话写一句说明关闭即可（任务仍保持暂停，需要时在任务页恢复）。下一次交接开始后此待办自动关闭。',error=error[:300],**refs)
            elif state=='archived' and rec.get('error'):
                error=str(rec.get('error'))
                add('account_handover_stuck:'+rec['id']+':'+state,'account_handover_stuck',A.label+'账号交接没有完成',
                    '发生了什么：'+A.label+'账号交接已存档旧账号的登录资料，但清理与标记没有完成：'+error+
                    '已做：该平台的运行和任务启动都被挡住，任务保持暂停，没有向候选人发消息。'
                    '需要：先重启一次工作台（重启时会按快照接着完成）；重启后仍是这样，请把 data/logs/state-<日期>.jsonl 里 type=account_handover 的记录交给维护人员。完成后此待办自动关闭。',error=error[:300],**refs)

    def update(self,ident,body):
        with self._lock:return self._update(ident,body)
    def _update(self,ident,body):
        todo=self.db.get('attention',ident)
        status=body.get('status');note=body.get('note','')
        if status not in ('pending','in_progress','resolved') or not isinstance(note,str) or len(note)>4000:raise ValueError('待办状态或处理说明不合法')
        if status=='resolved' and todo['kind'] in AUTO_CLOSE_ONLY:
            raise ValueError('请先在关联任务或平台核实并处理；该类待办由真实状态自动解除')
        if status=='resolved' and not note.strip():raise ValueError('请填写处理结果，便于追溯')
        todo.update(status=status,updated_at=time.time(),note=note)
        todo['history'].append({'at':time.time(),'action':status,'note':note})
        self.db.put('attention',ident,todo)
        return todo


def sourcing_overview(cases,runs,db=None):
    from .job_quota import account_cap,case_platform  # Fix round 1：显示的每日上限不超过账号每天上限 8
    # 12-02 猎聘第 3b 批：每日上限和当天首聊数按岗位所在平台算（BOSS 仍是 8；有级别的平台取当前级别，没有库按第 1 级）。
    today=day_key();rows=[];caps={}
    for case in cases:
        platform=case_platform(case)
        if platform not in caps:caps[platform]=account_cap(db,platform)
        cap=caps[platform]
        people=[c for c in case['candidates'].values() if not c.get('alias_of')]
        attempts=[m for c in people for m in c.get('outbox',[]) if m.get('intent')=='first_contact' and m.get('claimed_at') and day_key(m['claimed_at'])==today]
        rows.append({'case_id':case['id'],'name':case['job']['label'],'platform':platform,'enabled':case.get('autonomy',{}).get('enabled',False),
            'daily_limit':min(case.get('autonomy',{}).get('daily_new_limit',cap),cap),'today_claimed':len(attempts),
            'today_delivered':sum(m['status']=='sent' for m in attempts),'reply_count':sum(bool(c.get('inbox')) for c in people),
            'resume_count':sum(bool(c.get('resumes')) for c in people),'handoff_count':sum(bool(c.get('handoff')) for c in people),
            'execution':case.get('editable_config',{}).get('execution',case.get('execution',{}))})
    claimed={p:sum(r['today_claimed'] for r in rows if r['platform']==p) for p in caps}
    return {'date':today,'jobs':rows,'account_claimed':sum(r['today_claimed'] for r in rows),'claimed_by_platform':claimed,'scope':'本机已记录的尝试次数，回执未知也占用本机预算；平台可用余额未实时核实'}
