"""猎聘资料申请（12-01 第 3a 批 Task 5，设计 5.6）：成员与 boss_requests 合同相同（inspect／available／reconcile／execute），主循环不分平台。

只做要简历一种；交换电话、微信永不给出。人工阶段（LIEPIN_ASK_RESUME_AUTO=False，上线时的状态）：Harness 决定要简历时 execute 不点任何按钮，
只在 operations／action_leases 占位（能力 ask_resume，占位转为 unknown 保持锁定，服务重启也不释放），platform_actions 记一条 admin_pending，
由 attention.reconcile 生成待办请管理员在猎聘会话里亲手点一次（点之前先通知维护方采集页面结构）。之后每轮只读核对：管理员在待办里写说明关闭（admin_confirmed）、
会话里出现我方新的非文字消息（verified_by_page，形态未摸底，只记录线索）即解除；ADMIN_PENDING_DAYS 天没人处理记 expired、释放占位，之后 Harness 可再决定一次。
等管理员期间 decision_runtime.capabilities 不给平台申请和文字版要简历，追聊（话术也会顺带要简历）一并暂缓到解除；照常回答问题。
自动阶段等管理员点过一次、维护方据采集补好确认弹窗与回执识别后单独上线；开关打开前 execute 按单条问题拒绝。
"""
from __future__ import annotations

import asyncio
import hashlib
import re
import time
import uuid

from . import liepin_chat
from .account_handover import handed_over, lease_key
from .account_execution import case_env_kw
from .action_gateway import ActionBlocked, ActionLedger
from .liepin_selectors import inject, selector
from .logbook import log
from .sourcing import TERMINAL, SourcingError
from .sourcing_platform import PlatformWriteDisabled

# 12-07 管理员：转自动。12-06 管理员亲手点过一次并采集了前后页面（按钮 span.action-resume，点后加上 im-ui-action-button-disabled、会话里出现一条我方居中卡片，没有确认框）。
LIEPIN_ASK_RESUME_AUTO = True
ADMIN_PENDING_DAYS = 7
KINDS = ('ask_resume', 'exchange_phone', 'exchange_wechat')
AUTO_NOT_READY = '自动索要简历尚未上线'
# 工具栏上要简历的按钮：可见的恰好一个、没有 disabled 才算可点。只读，本模块从不点击。
INSPECT_JS = inject(r'''(()=>{const vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const found=Array.from(document.querySelectorAll('@@chat.ask_resume@@')).filter(vis);const e=found.length===1?found[0]:null;
 const enabled=!!e&&!e.hasAttribute('disabled')&&e.getAttribute('aria-disabled')!=='true'&&!/(^|[\s-])disabled([\s-]|$)/.test(String(e.getAttribute('class')||''));
 return {buttons:{ask_resume:{enabled}},requests:[],cards:[]};})()''')


async def inspect(session):return await liepin_chat.evaluate(session, INSPECT_JS)


# 12-07 现场：点要简历按钮后弹出确认框。只读：可见的确认框恰好一个时给出标题（去掉空白）和“确定”是否唯一；没有确认框 open=False。
CONFIRM_JS = inject(r'''(()=>{const vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const boxes=Array.from(document.querySelectorAll('@@chat.ask_resume_confirm@@')).filter(vis);if(!boxes.length)return {open:false};
 if(boxes.length!==1)return {open:true,ok:false};const b=boxes[0],t=b.querySelector('.ant-im-modal-confirm-title');
 const oks=Array.from(b.querySelectorAll('@@chat.ask_resume_confirm_ok@@')).filter(vis);
 return {open:true,title:String(t?t.textContent:'').replace(/\s+/g,''),ok:oks.length===1};})()''')
# 标题“确定向对方…简历吗？”：两字动词不写死（本模块不出现那两个字），前后固定。
CONFIRM_TITLE = re.compile(r'确定向对方..简历吗[？?]?')


async def _confirm_state(session):
    return await liepin_chat._bound_read(liepin_chat._selection_page(session), CONFIRM_JS)


def todo_key(case_id, candidate_id, action_id):return 'liepin_ask_resume:' + case_id + ':' + candidate_id + ':' + action_id
def todo_id(case_id, candidate_id, action_id):return hashlib.sha256(todo_key(case_id, candidate_id, action_id).encode()).hexdigest()[:32]


def admin_pending(person):return any(a.get('kind') == 'ask_resume' and a.get('status') == 'admin_pending' for a in (person or {}).get('platform_actions', []))


def _admin_note(store, case, person, action):
    """管理员在待办里写说明关闭（不是系统自动关闭）即视为确认已点；返回说明，没有为 None。"""
    db = getattr(store, 'db', None)
    if db is None:return None
    try:todo = db.get('attention', todo_id(case.get('id', ''), person['id'], action['id']))
    except FileNotFoundError:return None
    return (todo.get('note') or '已确认') if todo.get('status') == 'resolved' and not todo.get('auto_resolved') else None


def reconcile(store, case, person, observed):
    now = time.time();changed = []
    for action in person.get('platform_actions', []):
        if action.get('kind') != 'ask_resume' or action.get('status') not in ('admin_pending', 'awaiting_verification'):continue
        auto = action['status'] == 'awaiting_verification'  # 12-07：自动点过、当时没看到回执的申请，之后会话里出现我方卡片就补记
        note = None if auto else _admin_note(store, case, person, action)
        clue = any(m.get('direction') == 'out' and (m.get('card') or not (m.get('text') or '').strip()) and m.get('observed_at', 0) >= action.get('at', 0) for m in person.get('history', []))
        if note:status, evidence = 'admin_confirmed', '管理员在待办里确认已在猎聘点过：' + str(note)[:200]
        elif clue and auto:status, evidence = 'pending', '会话里出现我方的要简历卡片（点击当时没看到，事后补记）'
        elif clue:status, evidence = 'verified_by_page', '会话里出现我方新的非文字消息（形态未摸底，只记录线索）'
        elif now - action.get('at', now) > ADMIN_PENDING_DAYS * 86400:status, evidence = 'expired', str(ADMIN_PENDING_DAYS) + ' 天没人处理，记为未要到'
        # 12-07 转自动：还在等管理员点的交还系统（占位释放、待办关闭），之后照常由 Harness 决定、系统点；管理员其实点过的按钮已不可点，不会重复申请。
        elif LIEPIN_ASK_RESUME_AUTO and not auto:status, evidence = 'superseded', '已转为系统自动要简历，不再等管理员点击'
        else:continue
        action.update(status=status, verified_at=now, evidence=evidence);changed.append(action)
        db = getattr(store, 'db', None)
        if action.get('operation_id') and db is not None:
            ledger = ActionLedger(db)
            try:
                if status in ('expired', 'superseded'):ledger.transition(action['operation_id'], 'failed', reason=evidence)
                else:ledger.transition(action['operation_id'], 'verified', evidence=evidence, verification='admin_confirmed' if status == 'admin_confirmed' else 'page_clue')
            except (ActionBlocked, FileNotFoundError):pass
        log('action', actor='admin' if status == 'admin_confirmed' else 'system', reason=evidence, capability='ask_resume', platform='liepin', candidate_id=person['id'], status=status)
    for action in changed:store.audit(case, 'platform_request_admin_resolved', candidate_id=person['id'], action_id=action.get('id'), status=action['status'], reason=action['evidence'])


def available(case, person, observed):
    if not (((observed or {}).get('buttons') or {}).get('ask_resume') or {}).get('enabled'):return {}
    if not case.get('execution', {}).get('request_resume', True):return {}
    if not person.get('inbox') or person.get('status') in TERMINAL or person.get('resumes'):return {}
    from .autonomy import day_key, intent_labels
    if set(intent_labels(person['inbox'][-1]['text'])) & {'decline', 'later'}:return {}
    # 与 boss_requests 同类上限（每位候选人每天的发送与平台申请合计），按本平台的记录计。
    count = sum(1 for m in person.get('outbox', []) if m.get('claimed_at') and not handed_over(m) and day_key(m['claimed_at']) == day_key()) + sum(1 for a in person.get('platform_actions', []) if a.get('at') and day_key(a['at']) == day_key())
    if count >= case.get('autonomy', {}).get('max_messages_per_candidate_day', 6):return {}
    # 本会话有过申请记录（含等管理员点击）就不再给；过期的不算。
    if any(a.get('kind') in KINDS and a.get('status') not in ('expired', 'not_executed', 'superseded') for a in person.get('platform_actions', [])):return {}
    return {'ask_resume': '通过平台的要简历按钮发起一次申请' + ('' if LIEPIN_ASK_RESUME_AUTO else '（现阶段由管理员亲手点一次，系统不点击）') + '；实际简历到达才计入结果'}


async def execute(manager, job, session, case, person, kind):
    if not liepin_chat._writes_enabled():raise PlatformWriteDisabled()
    if kind != 'ask_resume':raise SourcingError('未知资料申请动作')
    if LIEPIN_ASK_RESUME_AUTO:return await _execute_auto(manager, job, session, case, person, kind)
    await manager.checkpoint(job)
    await liepin_chat.read_conversation(session, **person['conversation'])
    controls = await inspect(session)
    fresh = manager.cases.load(case['id']);person = manager.cases.candidate(fresh, person['id'])
    if not fresh.get('autonomy', {}).get('enabled') or fresh.get('config_revision') != case.get('config_revision'):return 'blocked'
    if job.get('account_runner') and not manager.account_execution.can_send(case['id'], **case_env_kw(case)):return 'blocked'
    reconcile(manager.cases, fresh, person, controls)
    if kind not in available(fresh, person, controls):return 'not_available'
    ledger = ActionLedger(manager.cases.db)
    try:op = ledger.claim(task_id='case:' + case['id'], resource='candidate:' + lease_key(person) + ':platform-request', capability=kind, identity=kind, run_id=job['id'], expectation={'case_id': case['id'], 'candidate_id': person['id'], 'admin_manual': True})
    except ActionBlocked:return 'blocked'
    reason = '人工阶段：系统不点击，等管理员在猎聘会话里亲手点一次'
    # 占位转为 unknown：执行器结束、服务重启都不会把它当成“没执行”释放；管理员确认、页面线索或过期时才了结。
    ledger.transition(op, 'unknown', reason=reason)
    action = {'id': uuid.uuid4().hex, 'kind': kind, 'status': 'admin_pending', 'operation_id': op, 'at': time.time(), 'source': 'admin_manual'}
    person.setdefault('platform_actions', []).append(action)
    manager.cases.audit(fresh, 'platform_request_admin_pending', candidate_id=person['id'], action_id=action['id'], request_kind=kind, reason=reason)
    log('action', actor='system', reason=reason, capability=kind, platform='liepin', operation_id=op, candidate_id=person['id'], status='admin_pending')
    return 'admin_pending'


def _out_cards(snapshot):
    return sum(1 for m in (snapshot or {}).get('messages') or [] if m.get('direction') == 'out' and m.get('card'))


def _enabled(controls):
    return bool((((controls or {}).get('buttons') or {}).get('ask_resume') or {}).get('enabled'))


async def _execute_auto(manager, job, session, case, person, kind):
    """12-07 自动要简历（与 boss_requests.execute 同一套核验）：先占位；点击前复读会话核实收件人与沟通职位、任务没暂停、配置没变、按钮唯一可点；
    只点会话工具栏的要简历按钮一次（不点要手机、要微信）；回执＝按钮变为不可点且会话里多了一张我方卡片 → pending、占位 verified。
    没看到回执记 awaiting_verification、占位 unknown，不重点不重发（之后会话里出现我方卡片时 reconcile 补记）；点击前校验没过记 not_executed、占位 failed，可再决定一次。"""
    await manager.checkpoint(job)
    snapshot = await liepin_chat.read_conversation(session, **person['conversation'])
    controls = await inspect(session)
    fresh = manager.cases.load(case['id']);person = manager.cases.candidate(fresh, person['id'])
    if not fresh.get('autonomy', {}).get('enabled') or fresh.get('config_revision') != case.get('config_revision'):return 'blocked'
    if job.get('account_runner') and not manager.account_execution.can_send(case['id'], **case_env_kw(case)):return 'blocked'
    reconcile(manager.cases, fresh, person, controls)
    if kind not in available(fresh, person, controls):return 'not_available'
    headroom = getattr(session, 'page_budget_headroom', None)
    if headroom and not headroom(1):return 'blocked'
    ledger = ActionLedger(manager.cases.db)
    try:op = ledger.claim(task_id='case:' + case['id'], resource='candidate:' + lease_key(person) + ':platform-request', capability=kind, identity=kind, run_id=job['id'], expectation={'case_id': case['id'], 'candidate_id': person['id']})
    except ActionBlocked:return 'blocked'
    action = {'id': uuid.uuid4().hex, 'kind': kind, 'status': 'claimed', 'operation_id': op, 'at': time.time(), 'source': 'auto'}
    person.setdefault('platform_actions', []).append(action)
    manager.cases.audit(fresh, 'platform_request_claimed', candidate_id=person['id'], action_id=action['id'], request_kind=kind)
    before = _out_cards(snapshot);started = False
    async def click():
        nonlocal started
        await liepin_chat.read_conversation(session, **person['conversation'])  # 收件人、沟通职位核不实就抛出，不点
        latest = manager.cases.load(case['id']);p = manager.cases.candidate(latest, person['id'])
        if not latest.get('autonomy', {}).get('enabled') or latest.get('config_revision') != case.get('config_revision') or p['status'] in TERMINAL:raise SourcingError('申请授权或候选人状态已变化，未点击')
        if job.get('account_runner') and not manager.account_execution.can_send(case['id'], **case_env_kw(case)):raise SourcingError('岗位已暂停，未点击')
        if not _enabled(await inspect(session)):raise SourcingError('要简历按钮不可用，未点击')
        loc = session.page.locator(selector('chat.ask_resume'))
        if await loc.count() != 1:raise SourcingError('要简历按钮不唯一，未点击')
        ledger.transition(op, 'executing');started = True
        await asyncio.wait_for(loc.click(timeout=5000), timeout=12)
    try:
        await session._act('click', click)
        # 12-07 现场：点后弹出确认框。认出（唯一、标题对得上、“确定”唯一）就点确定；对不上就不点，报错停下（之后的读取按看不懂的弹窗暂停）。
        await asyncio.sleep(1)
        box = await _confirm_state(session) or {}
        if box.get('open'):
            if not (box.get('ok') and CONFIRM_TITLE.fullmatch(box.get('title') or '')):raise SourcingError('要简历后弹出的确认框对不上，未确认')
            async def confirm():
                loc = session.page.locator(selector('chat.ask_resume_confirm_ok'))
                if await loc.count() != 1:raise SourcingError('确认按钮不唯一，未确认')
                await asyncio.wait_for(loc.click(timeout=5000), timeout=12)
            # 确认是收尾已经点出去的申请：照常计数，不被页面预算拦下（与 BOSS 申请的确认相同）。
            await (getattr(session, 'act_exempt', None) or session._act)('click', confirm)
            # 12-11 10:10 现场：“确定”点了没报错，确认框却还开着，申请没发出去，留下的框随后被当成看不懂的弹窗停了整个任务。
            # 再看一眼：还是同一个确认框就记诊断、再点一次“确定”（只多这一次）；变成别的弹窗或第二次点完还开着就不再点，报错停下。
            await asyncio.sleep(1)
            again = await _confirm_state(session) or {}
            if again.get('open'):
                same = bool(again.get('ok') and CONFIRM_TITLE.fullmatch(again.get('title') or ''))
                log('action', type='ask_resume_confirm_still_open', platform='liepin', actor='system', operation_id=op, candidate_id=person['id'], retry=same, reason='confirm_click_had_no_effect' if same else 'dialog_changed')
                if not same:raise SourcingError('点“确定”后弹窗变了，未再点击')
                await (getattr(session, 'act_exempt', None) or session._act)('click', confirm)
                await asyncio.sleep(1)
                if (await _confirm_state(session) or {}).get('open'):raise SourcingError('确认框点了两次“确定”仍未关闭，未再点击')
        for _ in range(3):
            await asyncio.sleep(1.5)
            after = await liepin_chat.read_conversation(session, **person['conversation'], required=False)
            if _out_cards(after) > before and not _enabled(await inspect(session)):
                latest = manager.cases.load(case['id']);p = manager.cases.candidate(latest, person['id']);a = next(x for x in p['platform_actions'] if x['id'] == action['id'])
                evidence = '要简历按钮变为不可点，会话里出现我方要简历卡片'
                a.update(status='pending', verified_at=time.time(), evidence=evidence)
                ledger.transition(op, 'verified', evidence=evidence, verification='page')
                manager.cases.audit(latest, 'platform_request_verified', candidate_id=p['id'], action_id=a['id'], request_kind=kind, reason=evidence)
                log('action', actor='system', reason=evidence, capability=kind, platform='liepin', operation_id=op, candidate_id=p['id'], status='pending')
                return 'verified_request'
    finally:
        latest = manager.cases.load(case['id']);p = manager.cases.candidate(latest, person['id']);a = next(x for x in p['platform_actions'] if x['id'] == action['id'])
        if a['status'] == 'claimed':
            a['status'] = 'awaiting_verification' if started else 'not_executed'
            ledger.transition(op, 'unknown' if started else 'failed', reason='已点击但没看到回执，禁止重复' if started else '点击前校验未通过')
            manager.cases.audit(latest, 'platform_request_unknown' if started else 'platform_request_blocked', candidate_id=p['id'], action_id=a['id'])
            log('action', actor='system', reason=a['status'], capability=kind, platform='liepin', operation_id=op, candidate_id=p['id'], status=a['status'])
    return 'awaiting_verification'
