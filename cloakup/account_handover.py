"""账号交接（设计 docs/superpowers/specs/2026-12-12-account-handover-design.md）：判断函数与记录入口。
交接时旧发件逐条标 handed_over=True、岗位标 account_handover={'at','id'}；计数一律跳过带标记的发件（按条，不按人，候选人以后在新账号出现仍计新账号的数）。"""
from __future__ import annotations

KIND='account_handover'
CURRENT='account_handover_current'


def handed_over(message:dict)->bool:return message.get('handed_over') is True


def case_handover_at(case:dict)->float|None:return (case.get('account_handover') or {}).get('at')


def retired(person:dict)->bool:
    """旧账号的人：交接时标过（account_handover），还没在新账号出现（没有新会话）。候选人层面的待办对这样的人一律不生成；他在新账号来信后有了新会话，只按条跳过带 handed_over 的旧发件。"""
    return bool((person or {}).get('account_handover')) and not person.get('conversation')


def predates(person:dict,at)->bool:
    """这件事（来信 observed_at、简历归档失败 at）发生在这个人交接之前：旧账号上的事，新账号不再为它出待办。人没交接过返回 False；交接过而时间缺失的按旧的算。"""
    handed=((person or {}).get('account_handover') or {}).get('at')
    if not handed:return False
    return not isinstance(at,(int,float)) or at<handed


def old_chat(case:dict,chat_id,since=None)->bool:
    """岗位上记着的这条会话是旧账号的：是某位候选人交接前的会话（handed_over_conversation），或开始记录的时间（since）早于岗位的交接时间。新账号看不到这些会话，不再为它们生成待办。"""
    at=case_handover_at(case)
    if not at:return False
    if isinstance(since,(int,float)) and since<at:return True
    return any(((p or {}).get('handed_over_conversation') or {}).get('chat_id')==chat_id for p in (case.get('candidates') or {}).values())


def current(db,platform:str)->dict|None:
    """该平台当前的交接记录（CURRENT/<平台> 指向的 KIND 记录）；没有交接过返回 None。"""
    try:return db.get(KIND,db.get(CURRENT,platform)['id'])
    except (FileNotFoundError,KeyError,TypeError):return None


def gate_id(db,platform:str)->str|None:
    """§5.8 发布门槛：该平台交接已写完库（waiting_login／done）时的交接编号，生效版本要带着它（agent_release.handover_id）才能启动；其他情况 None。"""
    rec=current(db,platform)
    return rec.get('id') if rec and rec.get('state') in ('waiting_login','done') else None


def in_use(db,platform:str)->set:
    """终审 I-2：该平台在用的岗位——还没停止、没完成的账号任务的成员。只有这些岗位交接时要重新绑定（needs_rebind、待办、发布门槛）。"""
    from . import sourcing_platform as sp
    from .account_execution import BOSS_ENV
    env=sp.adapter_for(platform).environment_id
    return {cid for m in db.list('account_task') if m.get('environment_id',BOSS_ENV)==env and m.get('status') not in ('stopped','completed') for cid in m.get('case_ids') or []}


def all_rebound(db,platform:str)->bool:
    """§5.8：该平台在用的岗位都已在新账号里重新绑定职位（没有 needs_rebind）；停止、完成的任务里的岗位不挡。"""
    used=in_use(db,platform)
    return not any(c.get('needs_rebind') and c['id'] in used for c in _platform_cases(db,platform))


def flag_stale_binding(case:dict)->bool:
    """终审 I-2：交接时不在用、没标 needs_rebind 的岗位加入任务时，职位仍是旧账号的（BOSS job.url 等于 handed_over_job_url；猎聘只有 handed_over_platform_job、没有 platform_job）
    就标上 needs_rebind。在岗位进任务的安全点调用（岗位变更“加入岗位”、完整发布），就地改 case，返回是否新标上。"""
    if not case.get('account_handover') or case.get('needs_rebind'):return False
    if (case.get('platform') or 'boss')=='boss':
        url=(case.get('job') or {}).get('url');stale=bool(url) and url==case.get('handed_over_job_url')
    else:stale=bool(case.get('handed_over_platform_job')) and not case.get('platform_job')
    if stale:case['needs_rebind']=True
    return stale


def unsettled(person:dict)->bool:
    """终审 I-3：这位候选人还有发送中或回执不明的发件（不算旧账号的 handed_over 发件：它们不再核对、不重发，也不挡新账号上的回复）。"""
    return any(m.get('status') in ('sending','delivery_unknown') and not handed_over(m) for m in (person or {}).get('outbox') or [])


def lease_key(person:dict,pid=None)->str:
    """终审 I-3：发件与平台申请占位（action_leases）里的候选人键。交接过的人用“编号@交接编号”：旧账号上结果未知的占位留着（不重发），新账号上另起一份。没交接过的人与原来相同。"""
    hid=((person or {}).get('account_handover') or {}).get('id')
    return str(pid if pid is not None else person['id'])+('@'+str(hid) if hid else '')


def handed_over_people(store,platform:str)->list[dict]:
    """设计 §5.7 首聊防重的名单：本平台所有岗位里带 account_handover 的候选人（名单不另存）。"""
    return [p for case in store.list() if (case.get('platform') or 'boss')==platform for p in (case.get('candidates') or {}).values() if p and p.get('account_handover')]


def _card_id(person:dict)->str:
    """旧候选人的卡片编号：资料里的 geek_id（BOSS data-geekid、猎聘 res_id_encode）；没有时取候选人编号去掉平台前缀（只从会话导入的 boss-chat: 等没有卡片编号，返回空）。"""
    from . import sourcing_platform as sp
    found=(person.get('profile') or {}).get('geek_id')
    if found:return str(found)
    pid=str(person.get('id') or '')
    return next((pid[len(A.candidate_prefix):] for A in sp.registered() if pid.startswith(A.candidate_prefix)),'')


def card_seen(people:list[dict],geek_id:str)->bool:
    """开详情前：卡片编号与名单里某位旧候选人的卡片编号相同。"""
    return bool(geek_id) and any(_card_id(p)==str(geek_id) for p in people)


def same_person(people:list[dict],platform:str,profile:dict)->bool:
    """打开详情、Harness 决定联系之后：新资料与名单里某位旧候选人是同一个人（只在本机比，不进模型、不进日志）。
    BOSS：autopilot.professional_identity_matches（称呼对上、至少两段带年月的工作经历全等），两个方向任一对上即算。
    猎聘（professional_identity_matches 在猎聘上永远对不上）：脱敏称呼首字相同，年龄、工作年限、学历两边都读到的至少一项、且没有明显不同（liepin_contact._traits_differ）。宁缺毋滥。"""
    profile=profile or {}
    if platform=='liepin':
        from .liepin_contact import _traits_differ,surname,traits
        name=surname(profile.get('platform_label'));own=traits(profile.get('summary'))
        if not name:return False
        for p in people:
            # 只从会话导入的旧候选人摘要是占位文字，年龄等在会话头部（存在 work_history）；两处都有的项以摘要为准。
            old=p.get('profile') or {};theirs={**traits(old.get('work_history')),**traits(old.get('summary'))}
            if surname(old.get('platform_label'))==name and set(own)&set(theirs) and not _traits_differ(theirs,own):return True
        return False
    from .autopilot import professional_identity_matches as matches
    ident=lambda x:{'receiver':x.get('platform_label',''),'header':x.get('work_history','')}
    return any(matches(old,ident(profile)) or matches(profile,ident(old)) for old in ((p.get('profile') or {}) for p in people))


def pending_resumes(store,platform:str)->list[tuple[str,str]]:
    """该平台岗位里还有简历没收完的候选人（候选人已申请发简历未同意、简历待归档、归档失败）：[(case_id, candidate_id)]。"""
    from .autopilot import _resume_offer_pending
    from .resume_archive import archive_pending
    found=[]
    for case in store.list():
        if (case.get('platform') or 'boss')!=platform:continue
        for cid,person in (case.get('candidates') or {}).items():
            if not person:continue
            failed=any((s or {}).get('status')=='failed' for s in (person.get('resume_archives') or {}).values())
            if _resume_offer_pending(person,platform) or archive_pending(person) or failed:found.append((case['id'],person.get('id') or cid))
    return found


def refusals(manager,platform:str,*,abandon_resumes:bool=False,now:float|None=None)->list[dict]:
    """交接该平台账号前必须先解决的事（设计 §5.2）：[{'code','text','count'}]，空表示可以交接。abandon_resumes=True 时管理员已决定放弃未收完的简历，不再拦。"""
    import time
    from . import access,autopilot,sourcing_platform as sp
    from .account_execution import BOSS_ENV
    from .agent_workspace import task_platform
    now=time.time() if now is None else now;db=manager.db;A=sp.adapter_for(platform);out=[]
    def add(code,text,count=None):out.append({'code':code,'text':text,'count':count})
    label=A.label
    if any(t.get('status') in ('queued','running') and task_platform(db,t.get('task_id'))==platform for t in db.list('agent_test')):
        add('test_running',f'{label}有隔离验收正在运行。请等验收结束后再交接账号。')
    flows=getattr(manager,'auto_release_flows',None) or {}
    if any(f is not None and not f.done() and task_platform(db,tid)==platform for tid,f in flows.items()):
        add('auto_release_running',f'{label}有任务正在自动验收发布。请等它结束后再交接账号。')
    pre=getattr(manager,'preflight_task',None);lock=getattr(manager,'_browser_diagnostic_lock',None)
    if (pre is not None and not pre.done()) or (lock is not None and lock.locked()):add('environment_check_running','环境检查或执行器核验正在使用浏览器。请等它结束后再交接账号。')
    if access.cooldown_end(db,now,platform=platform):add('risk_cooldown',f'{label}账号处在平台风控冷静期。请等冷静期结束并由管理员恢复后再交接账号。')
    # 疑似风险字样的文档永远留着 day；“还没处理”以待办为准：该平台有 kind=platform_risk_suspect 且未 resolved 的待办（BOSS 待办没有 platform 字段，按 boss）。
    if any(t.get('kind')=='platform_risk_suspect' and t.get('status')!='resolved' and (t.get('platform') or 'boss')==platform for t in db.list('attention')):
        add('risk_suspect',f'{label}页面出现过疑似风险提示的字样，待办还没关闭。请先看一眼平台账号状态并关闭该待办，再交接账号。')
    members=[m for m in manager.account_execution.members() if m.get('environment_id',BOSS_ENV)==A.environment_id]
    # 12-24：登录失效、要求验证不拦交接——换新账号正是处理办法之一；真正的风险提示照旧要先过恢复期。
    if any(autopilot.risk_notice_holds_outreach(m,now) for m in members if access.risk_record_level(m.get('platform_risk'))!='access'):add('risk_hold',f'{label}账号在平台风险提示后的暂停首聊期内。请等恢复期过去后再交接账号。')
    sending=sum(1 for c in manager.cases.list() if (c.get('platform') or 'boss')==platform for p in (c.get('candidates') or {}).values() for m in p.get('outbox') or [] if m.get('status')=='sending')
    if sending:add('sending',f'{label}还有 {sending} 条消息处于发送中。请等回执核验完成后再交接账号。',sending)
    busy=sp.busy_on(manager,platform)
    if busy and busy.get('manual_takeover'):add('manual_takeover',f'{label}浏览器正由管理员接管。请先交还自动化后再交接账号。')
    cur=current(db,platform)
    if cur and cur.get('state') not in ('done','aborted','rolled_back'):add('handover_open',f'{label}已有一次未结束的交接。请先完成、放弃或回滚它。')
    if not abandon_resumes:
        pend=pending_resumes(manager.cases,platform)
        if pend:add('resumes_pending',f'{label}还有 {len(pend)} 位候选人的简历没收完（已申请未同意、待归档或归档失败）。请先处理，或在交接时选择放弃这些简历。',len(pend))
    return out


# ---- 标记、清理、存档快照与恢复（设计 §5.5、§5.9）----
ERRAND_ERROR='账号已交接'
UNSENT=('draft','approved')


def _platform_cases(db,platform:str)->list[dict]:
    """本平台的岗位原文档（不叠任务配置，快照与写回都按库里的原样）。"""
    return [c for c in db.list('case') if (c.get('platform') or 'boss')==platform]


def _has_contact(person:dict)->bool:
    """有会话、有任何发件、或有首聊记录（猎聘首聊记录就是 outbox 里 intent=first_contact 的发件，含 admin_pending）。"""
    return bool(person.get('conversation') or person.get('outbox'))


def _marked(case:dict)->list[dict]:return [p for p in (case.get('candidates') or {}).values() if p and _has_contact(p)]


def _open_item(person:dict)->bool:
    """还有未完成事项：未发出的草稿、回执待核实、等管理员代点（admin_pending）、或首聊记录 sent 但没在会话里对上。"""
    bound=bool(person.get('conversation'))
    return any(m.get('status') in ('draft','approved','awaiting_verification','delivery_unknown','sending','admin_pending') or m.get('status')=='sent' and m.get('intent')=='first_contact' and not bound and not ((m.get('receipt') or {}).get('conversation') or {}).get('chat_id') for m in person.get('outbox') or [])


def _account_docs(db,platform:str)->list[tuple[str,str]]:
    """要删除的按账号文档 [(kind,id)]（只列库里存在的）。"""
    from . import sourcing_platform as sp
    from .autopilot import page_problem_key
    from .browser_errands import LIST,LIST_ID
    from .agent_workspace import task_platform
    from .greeting_policy import key as greeting_key
    A=sp.adapter_for(platform);env=A.environment_id
    want=[('action_budget',env),('executor_duty',env),('platform_quota',platform),('outreach_level',platform),(LIST,LIST_ID if platform=='boss' else platform),
          ('page_health',A.state_key),('page_recovery',page_problem_key(platform)),('system_draft',A.state_key),('inbox_catchup',platform),('account_incident',platform)]
    found=[(k,i) for k,i in want if db.revision(k,i)]
    for kind in ('chat_import_job_'+platform,'chat_reload_day' if platform=='boss' else 'chat_reload_day_'+platform):found+=[(kind,i) for i,_ in db.revisions(kind)]
    cases={c['id'] for c in _platform_cases(db,platform)}
    for task in db.list('task'):
        if task_platform(db,task.get('id'))!=platform:continue
        for cid in (task.get('config') or {}).get('case_ids') or []:
            if cid in cases and db.revision('greeting_readiness',greeting_key(task['id'],cid)):found.append(('greeting_readiness',greeting_key(task['id'],cid)))
    return found


def _errands(db,platform:str)->list[dict]:
    from .browser_errands import KIND,OPEN,platform_of
    return [r for r in db.list(KIND) if r.get('status') in OPEN and platform_of(r)==platform]


def plan_counts(manager,platform:str)->dict:
    """确认框的数字（设计 §5.10）：将暂停的任务数（还没暂停、停止、完成的）、受影响岗位数、将标记的候选人数、其中还有未完成事项的人数、将清零的计数文档种类。"""
    from . import sourcing_platform as sp
    from .account_execution import BOSS_ENV
    db=manager.db;A=sp.adapter_for(platform);cases=_platform_cases(db,platform);people=[p for c in cases for p in _marked(c)]
    pend=pending_resumes(manager.cases,platform)
    return {'tasks':sum(1 for m in manager.account_execution.members() if m.get('environment_id',BOSS_ENV)==A.environment_id and m.get('status') not in ('paused','stopped','completed')),'jobs':len(cases),'candidates':len(people),
            'open_items':len({(c['id'],p.get('id')) for c in cases for p in _marked(c) if _open_item(p)}|set(pend)),'pending_resumes':len(pend),
            'counters':sorted({k for k,_ in _account_docs(db,platform)})}


def snapshot(manager,platform:str)->dict:
    """§5.4：只读，抓下要删除、要改写的原样 {'platform','docs':{kind:{id:原文档}},'cases':{case_id:原岗位整份},'errands':{id:原代办}}，可 JSON 化；Task 4 写盘后再交给 apply。"""
    import copy
    db=manager.db;snap={'platform':platform,'docs':{},'cases':{},'errands':{}}
    for kind,key in _account_docs(db,platform):snap['docs'].setdefault(kind,{})[key]=db.get(kind,key)
    for rec in _errands(db,platform):snap['errands'][rec['id']]=copy.deepcopy(rec)
    for case in _platform_cases(db,platform):snap['cases'][case['id']]=copy.deepcopy(case)
    return snap


def apply(manager,platform:str,handover_id:str,now:float,snapshot:dict)->None:
    """§5.5：按快照删按账号的文档、标记候选人与岗位、未完成代办标失败。所有改写都从快照里的原样算出、不重新抓取，所以中途出错后用同一份快照再跑一遍结果与一次跑完相同（不重复标记、不覆盖 handed_over_* 备份）。
    岗位走 CaseStore.save（带发送账本不变量），其余文档逐个写。"""
    import copy
    from .logbook import log
    db=manager.db;mark={'at':now,'id':handover_id};used=in_use(db,platform)
    for kind,docs in snapshot['docs'].items():
        for key in docs:db.delete(kind,key)
    # 12-24 issue #86：旧账号的异常不带给新账号（否则没点过“继续”就不能重新绑定职位，没重新绑定又点不了“继续”）；还没过完的低速期照旧过完。
    low=((snapshot['docs'].get('account_incident') or {}).get(platform) or {}).get('low_speed_until') or 0
    if low>now:db.put('account_incident',platform,{'id':platform,'open':False,'low_speed_until':low})
    for rid,rec in snapshot['errands'].items():db.put('browser_errand',rid,{**rec,'status':'failed','finished_at':now,'error':ERRAND_ERROR})
    marked=0
    for raw in snapshot['cases'].values():
        case=copy.deepcopy(raw);case['account_handover']=dict(mark)
        for person in (case.get('candidates') or {}).values():
            if not person or not _has_contact(person):continue
            person['account_handover']=dict(mark);marked+=1
            if person.get('conversation'):person['handed_over_conversation']=person.pop('conversation')
            for m in person.get('outbox') or []:
                if m.get('status') in UNSENT:m.update(status='stale',approved_fingerprint=None)
                m['handed_over']=True
            # 旧账号上的平台申请（要简历、换电话微信、同意接收简历）挪开并标上：新账号的会话看不到它们，不再挡新的申请、不再核对回执。
            if person.get('platform_actions'):person['handed_over_platform_actions']=[{**a,'handed_over':True} for a in person.pop('platform_actions')]
            person['followup_state']={'state':'exhausted','reason':'account_handover','due':False,'attempts':(person.get('followup_state') or {}).get('attempts',0),'at':now}
        if platform=='liepin' and case.get('platform_job') is not None:case['handed_over_platform_job']=case.pop('platform_job')
        if platform=='boss':case['handed_over_job_url']=(case.get('job') or {}).get('url')
        if case['id'] in used:case['needs_rebind']=True  # 终审 I-2：只有在用的岗位要重新绑定；其他岗位以后进任务时由 flag_stale_binding 补标
        manager.cases.save(case)
    log('state',type='account_handover',step='marked',platform=platform,actor='system',reason='account_handover',handover_id=handover_id,jobs=len(snapshot['cases']),rebind=len(used&set(snapshot['cases'])),candidates=marked,counters=sorted(snapshot['docs']),docs=sum(len(v) for v in snapshot['docs'].values()))


def restore(manager,snapshot:dict)->None:
    """§5.9：先删本平台 apply 清掉的按账号文档（新账号交接后可能新建了），再把快照里的文档、代办与岗位整份写回；交接时还在 running 的代办没有执行体，写回为 failed。同一份快照可重复执行。"""
    import copy
    from .logbook import log
    db=manager.db;platform=snapshot.get('platform')
    if platform:
        for kind,key in _account_docs(db,platform):db.delete(kind,key)
    for kind,docs in (snapshot.get('docs') or {}).items():
        for key,doc in docs.items():db.put(kind,key,copy.deepcopy(doc))
    for rid,rec in (snapshot.get('errands') or {}).items():
        db.put('browser_errand',rid,{**rec,'status':'failed','error':ERRAND_ERROR} if rec.get('status')=='running' else copy.deepcopy(rec))
    for case in (snapshot.get('cases') or {}).values():manager.cases.save(copy.deepcopy(case))
    log('state',type='account_handover',step='restored',platform=platform,actor='system',reason='account_handover_rollback',jobs=len(snapshot.get('cases') or {}))


# ---- 流程编排（设计 §5.1、§5.3、§5.4、§5.8、§5.9；Workbench 的同名方法只转到这里，浏览器的关闭由 Workbench.close_platform_browser 做）----
HANDOVER_EXECUTOR_WAIT=600  # 等执行器到安全点退出的上限（秒）
HANDOVER_POLL_SECONDS=5  # 每次查看之间等 jitter(5)，约 3–9 秒
IDLE_STAGES=('standby','selection_blocked','resting')  # 执行器没有运行中的任务、只在待机或休息：可以请它让出浏览器
OPEN_STATES=('preparing','archived','waiting_login')


def platform_of_env(env_id)->str:
    """执行环境编号（boss:default、liepin:default，网址里可能编码成 %3A）→ 平台；没有这个环境报 ValueError（接口回 400）。"""
    from urllib.parse import unquote
    from . import sourcing_platform as sp
    env=unquote(str(env_id or ''))
    found=next((a.platform for a in sp.registered() if a.environment_id==env),None)
    if not found:raise ValueError('没有这个执行环境')
    return found


def states(db)->dict:
    """/api/state 的 account_handovers：{环境编号: 该平台当前的交接记录}（没交接过的平台不列）。"""
    from . import sourcing_platform as sp
    return {a.environment_id:rec for a in sp.registered() for rec in [current(db,a.platform)] if rec}


def waiting_login(db,platform:str)->bool:return (current(db,platform) or {}).get('state')=='waiting_login'


def logged_in(platform:str,obs)->bool:
    """登录运行结束时判断新账号已登录：平台的完整登录检查通过；或页面在该平台网址上、没有登录表单、没有验证、没有风险提示（管理员可能停在职位页而不是沟通页）。"""
    from . import sourcing_platform as sp
    a=sp.adapter_for(platform).access
    try:
        if a.access_ready(obs):return True
        # 空观察（页面还没加载出任何元素）不算已登录。
        return bool(getattr(obs,'elements',None)) and a.is_url(obs.url) and not a.login_required(obs) and not a.verification_required(obs) and not a.risk_notice(obs)
    except Exception:return False


def _log(rec,step,actor='system',reason='account_handover',**kw):
    from .logbook import log
    log('state',type='account_handover',step=step,actor=actor,reason=reason,platform=rec['platform'],handover_id=rec['id'],**kw)


def _save(db,rec):db.put(KIND,rec['id'],rec)


def _profile(manager,platform):
    from pathlib import Path
    from . import sourcing_platform as sp
    return Path(manager.root)/sp.adapter_for(platform).profile_dir


def _stamp(now):
    import time
    return time.strftime('%Y%m%d-%H%M%S',time.localtime(now))


def _abort(db,rec,error,step):
    import time
    rec.update(state='aborted',step=step,error=error,finished_at=time.time());_save(db,rec)
    _log(rec,'aborted',failed_step=step)  # 错误原文（可能含路径）只留在交接记录里，日志只记步骤
    return rec


def preview(manager,env_id)->dict:
    """确认框：拒绝原因与数字（只读）。"""
    platform=platform_of_env(env_id)
    return {'platform':platform,'refusals':refusals(manager,platform),'counts':plan_counts(manager,platform),'current':current(manager.db,platform)}


def begin(manager,env_id,body,now=None)->dict:
    """收到交接请求：核对确认、查第一次拒绝条件，建交接记录（preparing）并指向它；后面的步骤由 run 在后台做。"""
    import time
    import uuid
    from . import sourcing_platform as sp
    platform=platform_of_env(env_id);body=body if isinstance(body,dict) else {}
    if body.get('confirm') is not True:raise ValueError('请先勾选“旧账号已交给他人，本机不再使用”，再确认交接账号')
    abandon=body.get('abandon_resumes') is True
    flow=(getattr(manager,'account_handover_flows',None) or {}).get(platform)
    if flow is not None and not flow.done():raise ValueError(f'{sp.adapter_for(platform).label}已有一次交接正在进行，请等它结束')
    found=refusals(manager,platform,abandon_resumes=abandon,now=now)
    if found:raise ValueError('现在不能交接账号：'+'；'.join(r['text'] for r in found))
    now=time.time() if now is None else now;counts=plan_counts(manager,platform)
    rec={'id':uuid.uuid4().hex,'platform':platform,'environment_id':sp.adapter_for(platform).environment_id,'state':'preparing','step':'requested','requested_at':now,'actor':'admin',
         'archived_dir':None,'snapshot_path':None,'counts':counts,'error':None,'finished_at':None,'abandon_resumes':abandon,
         'abandoned_resumes':[list(x) for x in pending_resumes(manager.cases,platform)] if abandon else [],'paused_tasks':[]}
    _save(manager.db,rec);manager.db.put(CURRENT,platform,{'id':rec['id']})
    _log(rec,'requested',actor='admin',tasks=counts['tasks'],jobs=counts['jobs'],candidates=counts['candidates'],abandon_resumes=abandon)
    return rec


def _pause(manager,env)->list[dict]:
    """暂停该平台环境的任务：运行中的、以及系统暂停的（改成管理员暂停，交接期间和之后任何自动路径都不恢复）；已是管理员暂停、停止、完成的不动。返回原状态。"""
    from .account_execution import BOSS_ENV
    out=[]
    for m in manager.account_execution.members():
        if m.get('environment_id',BOSS_ENV)!=env or m.get('status') not in ('running','paused'):continue
        last=(m.get('history') or [{}])[-1]
        if m['status']=='paused' and last.get('actor')=='admin':continue
        out.append({'id':m['id'],'status':m['status'],'reason':last.get('reason')})
        manager.account_execution.set_task(m['id'],m['case_ids'],'paused',actor='admin',reason='account_handover')
    return out


def _idle_runner(manager,platform,busy)->bool:
    """占着浏览器的是本平台执行器，已没有运行中的任务（待机或休息），也没在做浏览器代办：这是安全点，可以请它让出浏览器。"""
    return bool(busy.get('account_runner') and busy.get('autopilot_stage') in IDLE_STAGES and not busy.get('release_requested')
                and not any(r.get('status')=='running' for r in _errands(manager.db,platform)))


def _write_snapshot(path,snap):
    import json
    import os
    path.parent.mkdir(parents=True,exist_ok=True);tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(snap,ensure_ascii=False),encoding='utf-8');os.replace(tmp,path)


def _finish(manager,rec,snap,snapshot_seconds=None):
    """archived → waiting_login：按快照清理与标记（可重复执行）。在工作线程里跑（asyncio.to_thread），不占事件循环；期间该平台的运行和任务启动被 handover_blocker 挡住。"""
    import time
    t0=time.monotonic()
    apply(manager,rec['platform'],rec['id'],rec['handover_at'],snap)
    _log(rec,'apply_timing',seconds=round(time.monotonic()-t0,3),snapshot_seconds=snapshot_seconds,jobs=len(snap.get('cases') or {}))
    rec.update(state='waiting_login',step='waiting_login',error=None,waiting_login_at=time.time());_save(manager.db,rec)
    _log(rec,'waiting_login')


def _snapshot_to_disk(manager,platform,path):
    """工作线程里：抓快照并写盘，返回 (快照, 秒数)。"""
    import time
    t0=time.monotonic();snap=snapshot(manager,platform);_write_snapshot(path,snap)
    return snap,round(time.monotonic()-t0,3)


def blocker(db,platform,rollbacks=(),*,head='没有在 {label} 上执行',tail='不启动该平台的任何运行或任务')->str|None:
    """交接进行中（preparing/archived）或正在回滚时（工作线程在整份写本平台岗位），该平台不开始任何运行或任务（含管理员登录、打开浏览器），
    也不从别处整份写本平台的岗位（head/tail 换成岗位的说法）；waiting_login 时不拦。返回说明或 None。"""
    from . import sourcing_platform as sp
    if not platform or db is None:return None
    label=sp.adapter_for(platform).label if sp.has_adapter(platform) else platform;head=head.format(label=label)
    if platform in rollbacks:return f'{head}：{label}账号交接正在回滚（关浏览器、换回登录资料、恢复记录），完成前{tail}，请稍后再试'
    if rolling_back(db,platform):
        return f'{head}：{label}账号交接回滚未完成（登录资料已换回旧账号，记录还没恢复），完成前{tail}；请在执行环境卡片再点一次“回滚”，或重启工作台接着完成'
    if (current(db,platform) or {}).get('state') in ('preparing','archived'):
        return f'{head}：{label}账号交接正在进行（暂停任务、存档登录资料、清理计数），完成前{tail}，请稍后再试'
    return None


def rolling_back(db,platform)->bool:
    """终审 I-4：回滚已换回登录资料目录（step=rollback_dirs）、恢复记录还没完成（中途出错或服务停了）。"""
    rec=current(db,platform) or {}
    return rec.get('state')=='waiting_login' and rec.get('step')=='rollback_dirs'


def writes_held(manager,platform)->bool:
    """排队的岗位写入（问答、岗位变更）现在要不要等：该平台有活动运行，或账号交接正在进行／回滚（工作线程在整份写本平台岗位，CaseStore.save 没有版本检查，会互相覆盖）。
    等的记录留在队列里，由执行器安全点或交接结束时（drain_pending）应用。"""
    from . import sourcing_platform as sp
    if sp.busy_on(manager,platform):return True
    fn=getattr(manager,'handover_blocker',None)
    held=fn(platform) if callable(fn) else None
    return isinstance(held,str) and bool(held)


def drain_pending(manager,platform):
    """交接写完（waiting_login）或回滚完：交接期间排队的问答与岗位变更，平台空闲就立即应用（与提交时没有活动运行相同）。"""
    import logging
    from . import faq_answers,job_changes
    if writes_held(manager,platform):return
    for name,fn in (('faq_answers',faq_answers.apply_pending),('job_changes',job_changes.apply_pending)):
        try:fn(manager,platform=platform)
        except Exception as exc:logging.getLogger('cloakup').warning('账号交接后应用排队的%s失败：%s',name,exc,exc_info=True)


async def run(manager,handover_id:str)->dict:
    """§5.3–§5.5：暂停 → 等执行器到安全点 → 关浏览器 → 再查一次拒绝条件 → 改名登录资料目录 → 存快照（archived）→ 清理标记（waiting_login）。
    改名之前任何一步不成就 aborted、什么都不改（任务保持暂停）；改名之后存快照失败把目录改回。"""
    from . import sourcing_platform as sp
    db=manager.db;rec=db.get(KIND,handover_id);platform=rec['platform'];A=sp.adapter_for(platform)
    try:return await _run(manager,handover_id,db,rec,platform,A)
    finally:drain_pending(manager,platform)  # 写完、中止（aborted）都要把交接期间排队的问答与岗位变更应用掉；archived 带错误时仍被挡着、不应用


async def _run(manager,handover_id,db,rec,platform,A):
    import asyncio
    import os
    import time
    from pathlib import Path
    from . import sourcing_platform as sp
    from .pacing import jitter
    try:
        rec['paused_tasks']=_pause(manager,A.environment_id);rec['step']='paused';_save(db,rec)
        _log(rec,'paused',actor='admin',tasks=len(rec['paused_tasks']))
        deadline=time.monotonic()+HANDOVER_EXECUTOR_WAIT
        while True:
            busy=sp.busy_on(manager,platform)
            if not busy:break
            if _idle_runner(manager,platform,busy):
                await manager.close_platform_browser(platform);_log(rec,'executor_release')
            left=deadline-time.monotonic()
            if left<=0:
                return _abort(db,rec,f'等了 {HANDOVER_EXECUTOR_WAIT//60} 分钟，{A.label}浏览器仍被运行占用（执行器没到安全点，或有登录、代办等运行没结束），没有改动登录资料和数据；任务保持暂停。请结束那次运行后重新发起交接。','wait_executor')
            await asyncio.sleep(min(jitter(HANDOVER_POLL_SECONDS),left))
        rec['step']='executor_idle';_save(db,rec);_log(rec,'executor_idle')
        await manager.close_platform_browser(platform)
        if manager.browser_alive(manager.session_for(platform)):return _abort(db,rec,f'{A.label}浏览器没能关闭，没有改动登录资料和数据；任务保持暂停。','close_browser')
        rec['step']='browser_closed';_save(db,rec);_log(rec,'browser_closed')
        # 第二次查拒绝条件（等待期间可能出了新情况）；本次交接自己的记录不算。之后快照、写库在工作线程里做、会让出事件循环：
        # 交接记录从 begin 起就是 preparing/archived，blocker 挡住本平台的新运行、任务启动和从别处整份写本平台岗位（writes_held、case_write_blocker）。
        left=[r for r in refusals(manager,platform,abandon_resumes=rec.get('abandon_resumes',False)) if r['code']!='handover_open']
        if left:return _abort(db,rec,'暂停任务后再次核对，现在不能交接：'+'；'.join(r['text'] for r in left)+'。没有改动登录资料和数据；任务保持暂停。','recheck')
        if sp.busy_on(manager,platform) or manager.browser_alive(manager.session_for(platform)):return _abort(db,rec,f'{A.label}浏览器又被其他运行占用，没有改动登录资料和数据；任务保持暂停。','recheck')
        profile=_profile(manager,platform);now=time.time()
        if not profile.is_dir():return _abort(db,rec,f'没有找到{A.label}的登录资料目录（{profile}），没有改动数据；任务保持暂停。','rename')
        archived=profile.with_name(f'{profile.name}.handed-over-{_stamp(now)}')
        rec.update(planned_dir=str(archived),step='renaming');_save(db,rec)  # 改名前先记下目标：改名后、记录写入前中断，重启时据此改回
        try:os.replace(profile,archived)
        except OSError as exc:return _abort(db,rec,f'{A.label}登录资料目录改名失败（{exc}），原目录没有动、没有改动数据；任务保持暂停。常见原因是文件被占用，请确认浏览器已完全关闭后重新发起交接。','rename')
        rec.update(archived_dir=str(archived),step='renamed');_save(db,rec);_log(rec,'renamed')
        # 抓快照、写盘、写库放到工作线程（另一个平台的执行器共用事件循环）；期间本平台的运行与任务启动由 blocker 挡住。
        path=Path(manager.root)/'account_handover'/rec['id']/'snapshot.json'
        try:snap,snap_seconds=await asyncio.to_thread(_snapshot_to_disk,manager,platform,path)
        except (OSError,TypeError,ValueError) as exc:
            try:os.replace(archived,profile);back='登录资料目录已改回原名'
            except OSError as err:back=f'登录资料目录改回原名也失败（{err}），存档目录在 {archived}，请先把它改回 {profile} 再启动浏览器'
            if back.startswith('登录资料目录已改回'):rec.update(archived_dir=None,planned_dir=None)
            return _abort(db,rec,f'交接存档写入失败（{exc}），{back}，没有改动数据；任务保持暂停。','snapshot')
        rec.update(snapshot_path=str(path),state='archived',step='archived',handover_at=now);_save(db,rec)
        _log(rec,'archived',docs=sum(len(v) for v in snap['docs'].values()),jobs=len(snap['cases']))
        await asyncio.to_thread(_finish,manager,rec,snap,snap_seconds)
        return rec
    except asyncio.CancelledError:raise
    except Exception as exc:
        import logging
        logging.getLogger('cloakup').warning('账号交接出错：%s',exc,exc_info=True)
        rec=db.get(KIND,handover_id)
        if rec.get('state')=='preparing':
            # 还没写库：改过名就改回，如实标 aborted。
            note=_undo_rename(manager,rec)
            return _abort(db,rec,f'交接中途出错（{type(exc).__name__}: {str(exc)[:300]}），{note}没有改动数据；任务保持暂停。','error')
        # 已存档、写库没完成：留在 archived，服务重启时按快照接着写完。
        rec['error']=f'清理与标记中途出错（{type(exc).__name__}: {str(exc)[:300]}），快照已保存，服务重启后会按快照接着完成。';_save(db,rec);_log(rec,'apply_failed')
        return rec


def _undo_rename(manager,rec)->str:
    """preparing 状态下目录已改名：改回原名。返回给管理员看的一句话。"""
    import os
    from pathlib import Path
    target=rec.get('archived_dir') or rec.get('planned_dir')  # planned_dir：改名后、记下 archived_dir 前中断
    if not target:return ''
    profile=_profile(manager,rec['platform']);archived=Path(target)
    if not archived.exists() and profile.is_dir():rec.update(archived_dir=None,planned_dir=None);return ''  # 还没改名
    if archived.is_dir() and not profile.exists():
        try:os.replace(archived,profile);rec.update(archived_dir=None,planned_dir=None);return '登录资料目录已改回原名，'
        except OSError as exc:return f'登录资料目录改回原名失败（{exc}），存档目录在 {archived}，请把它改回 {profile}；'
    return f'存档目录 {archived} 与登录资料目录 {profile} 的状态对不上，请人工核对；'


def resume_open(manager)->list[dict]:
    """服务启动时：preparing（还没写库）的改回目录、标 aborted；archived（快照已存、写库可能没完成）按快照接着写完到 waiting_login；
    回滚换回了目录、恢复记录没完成的（终审 I-4）按快照接着恢复到 rolled_back，恢复不了就把原因记在交接记录上（attention 出卡住待办，平台继续被挡住）。"""
    import json
    from pathlib import Path
    from . import sourcing_platform as sp
    db=manager.db;out=[]
    for a in sp.registered():
        rec=current(db,a.platform)
        if rec and rolling_back(db,a.platform):
            _log(rec,'resume_rollback',reason='account_handover_rollback')
            try:out.append(_restore_records(manager,rec,_load_snapshot(rec)))
            except Exception as exc:
                rec['error']=f'服务重启后接着恢复记录仍没完成（{type(exc).__name__}: {str(exc)[:300]}）';_save(db,rec);_log(rec,'rollback_restore_failed',reason='account_handover_rollback');out.append(rec)
            drain_pending(manager,a.platform)
            continue
        if not rec or rec.get('state') not in ('preparing','archived'):continue
        if rec['state']=='preparing':
            note=_undo_rename(manager,rec)
            out.append(_abort(db,rec,f'服务在交接准备中重启，{note}没有改动数据；任务保持暂停，需要时请重新发起交接。','restart'))
        else:
            try:snap=json.loads(Path(rec['snapshot_path']).read_text(encoding='utf-8'))
            except (OSError,TypeError,ValueError) as exc:
                rec['error']=f'服务重启后读不到交接快照（{exc}），清理与标记没能接着完成，请人工处理。';_save(db,rec);_log(rec,'resume_failed');out.append(rec);continue
            _log(rec,'resume_apply');_finish(manager,rec,snap);out.append(rec)
        drain_pending(manager,a.platform)  # 写完或中止：交接期间排队的问答与岗位变更现在应用
    return out


def note_login_ok(db,platform:str)->bool:
    """新账号登录检查通过：waiting_login → done（其他状态不动）。"""
    import time
    rec=current(db,platform)
    if not rec or rec.get('state')!='waiting_login' or rec.get('step')=='rollback_dirs':return False  # 回滚没完成：登录资料已是旧账号的，不算新账号登录
    rec.update(state='done',step='login_ok',finished_at=time.time());_save(db,rec);_log(rec,'done')
    return True


def new_writes(manager,platform:str,since:float)->int:
    """交接之后本平台的新发件占位与首聊记录（不带 handed_over、claimed_at 或 admin_pending_at 不早于交接时间），
    以及新平台申请（要简历、同意接收简历、交换联系方式等 platform_actions，at 不早于交接时间；12-12 终审复审）。"""
    people=[p for c in manager.cases.list() if (c.get('platform') or 'boss')==platform for p in (c.get('candidates') or {}).values() if p]
    return (sum(1 for p in people for m in p.get('outbox') or [] if not handed_over(m) and max(m.get('claimed_at') or 0,m.get('admin_pending_at') or 0)>=since)
            +sum(1 for p in people for a in p.get('platform_actions') or [] if not handed_over(a) and isinstance(a.get('at'),(int,float)) and a['at']>=since))


def lost_changes(db,rec)->int:
    """终审 M-3：交接写完（waiting_login）之后应用到本平台岗位的问答与岗位变更条数；回滚按交接时的快照整份恢复岗位，这些改动会丢失。"""
    from . import faq_answers,job_changes
    path=rec.get('snapshot_path');since=rec.get('waiting_login_at') or rec.get('handover_at') or rec.get('requested_at') or 0
    try:cases=set(_load_snapshot(rec).get('cases') or {}) if path else set()
    except (OSError,TypeError,ValueError):cases=set()
    return sum(1 for kind in (faq_answers.KIND,job_changes.KIND) for r in db.list(kind)
               if r.get('status')=='applied' and r.get('case_id') in cases and isinstance(r.get('applied_at'),(int,float)) and r['applied_at']>=since)


def _load_snapshot(rec)->dict:
    import json
    from pathlib import Path
    return json.loads(Path(rec['snapshot_path']).read_text(encoding='utf-8'))


async def rollback(manager,env_id,now=None,*,accept_lost_changes=False)->dict:
    """§5.9：只在 waiting_login、新账号还没写过平台时：关浏览器 → 新账号目录改名 rejected → 存档目录改回 → 按快照恢复 → rolled_back。任务保持暂停。
    回滚期间（manager.account_handover_rollbacks 里有该平台）该平台不开始任何运行或任务（blocker）。换回目录后恢复记录没完成的（step=rollback_dirs），再调用一次接着完成。
    交接之后已应用到本平台岗位的问答、岗位变更会随快照恢复而丢失（终审 M-3）：有这样的改动时先拒绝并说明条数，管理员确认（accept_lost_changes）后再回滚。"""
    from . import sourcing_platform as sp
    platform=platform_of_env(env_id);db=manager.db;A=sp.adapter_for(platform);rec=current(db,platform)
    if not rec or rec.get('state')!='waiting_login':raise ValueError('只有交接完成、正在等新账号登录时才能回滚')
    wrote=new_writes(manager,platform,rec['requested_at'])
    if wrote:raise ValueError(f'交接之后新账号已有 {wrote} 条发件、首聊或平台申请记录，不能回滚（回滚会让这些记录和旧账号的数据混在一起）；没有改动任何东西。')
    lost=lost_changes(db,rec)
    if lost and not accept_lost_changes and rec.get('step')!='rollback_dirs':
        raise ValueError(f'交接之后已有 {lost} 条问答或岗位变更应用到{A.label}岗位，回滚按交接时的快照恢复岗位，这些改动会丢失（回滚后需要重新提交）；没有改动任何东西。确认仍要回滚请再确认一次。')
    if sp.busy_on(manager,platform):raise ValueError(f'{A.label}浏览器正被运行占用（如登录运行还在等回复），请先结束那次运行再回滚')
    rollbacks=getattr(manager,'account_handover_rollbacks',None)
    if rollbacks is None:rollbacks=set()
    if platform in rollbacks:raise ValueError(f'{A.label}的交接回滚正在进行，请等它结束')
    rollbacks.add(platform)
    try:return await _rollback(manager,platform,rec,now)
    finally:
        rollbacks.discard(platform)
        drain_pending(manager,platform)  # 回滚成功或失败，标记清掉后都把排队的问答与岗位变更应用掉


async def _rollback(manager,platform,rec,now):
    import asyncio
    import os
    import time
    from pathlib import Path
    from . import sourcing_platform as sp
    db=manager.db;A=sp.adapter_for(platform)
    now=time.time() if now is None else now
    try:snap=_load_snapshot(rec)
    except (OSError,TypeError,ValueError) as exc:raise ValueError(f'读不到交接快照（{exc}），不能回滚；没有改动任何东西') from None
    if rec.get('step')!='rollback_dirs':
        await manager.close_platform_browser(platform)
        # 改名前再查一次（与交接流程同一检查）：关浏览器时让出过事件循环。
        if sp.busy_on(manager,platform) or manager.browser_alive(manager.session_for(platform)):raise ValueError(f'{A.label}浏览器没能关闭或又被其他运行占用，没有回滚')
        profile=_profile(manager,platform);archived=Path(rec['archived_dir'] or '')
        if not rec.get('archived_dir') or not archived.is_dir():raise ValueError(f'找不到存档的登录资料目录（{archived}），没有回滚')
        rejected=profile.with_name(f'{profile.name}.rejected-{_stamp(now)}') if profile.exists() else None
        try:
            if rejected:os.replace(profile,rejected)
        except OSError as exc:raise ValueError(f'新账号的登录资料目录改名失败（{exc}），没有回滚') from None
        try:os.replace(archived,profile)
        except OSError as exc:
            if rejected:
                try:os.replace(rejected,profile)
                except OSError as err:raise ValueError(f'存档目录改回原名失败（{exc}），新账号目录放回原名也失败（{err}）：新账号目录现在在 {rejected}，旧账号存档在 {archived}，登录资料目录 {profile} 不存在；没有恢复任何记录，请人工把其中一个改回 {profile}') from None
            raise ValueError(f'存档目录改回原名失败（{exc}），新账号目录已放回，没有回滚') from None
        rec.update(step='rollback_dirs',rejected_dir=str(rejected) if rejected else None);_save(db,rec);_log(rec,'rollback_dirs',actor='admin',reason='account_handover_rollback')
    lost=lost_changes(db,rec)
    try:return await asyncio.to_thread(_restore_records,manager,rec,snap,lost,'admin')
    except Exception as exc:
        # 终审 I-4：目录已换回旧账号、记录没恢复完：留在 rollback_dirs（blocker 挡住除回滚外的一切运行），记下原因（attention 出卡住待办），再点一次回滚或重启接着完成。
        rec=db.get(KIND,rec['id']);rec['error']=f'回滚已把登录资料换回旧账号，但恢复记录中途出错（{type(exc).__name__}: {str(exc)[:300]}）';_save(db,rec)
        _log(rec,'rollback_restore_failed',actor='admin',reason='account_handover_rollback')
        raise ValueError(rec['error']+'；该平台在回滚完成前不启动任何运行，请在执行环境卡片再点一次“回滚”接着完成，或重启工作台') from None


def _restore_records(manager,rec,snap,lost=None,actor='system'):
    """回滚的最后一步（工作线程或启动时）：按快照恢复记录 → rolled_back。"""
    import time
    db=manager.db;lost=lost_changes(db,rec) if lost is None else lost
    t0=time.monotonic();restore(manager,snap)
    _log(rec,'restore_timing',actor=actor,reason='account_handover_rollback',seconds=round(time.monotonic()-t0,3))
    rec=db.get(KIND,rec['id']);rec.update(state='rolled_back',step='rolled_back',error=None,finished_at=time.time(),lost_changes=lost);_save(db,rec)
    _log(rec,'rolled_back',actor=actor,reason='account_handover_rollback',lost_changes=lost)
    return rec
