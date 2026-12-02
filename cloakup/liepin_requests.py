"""猎聘资料申请（12-01 第 3a 批 Task 5，设计 5.6）：成员与 boss_requests 合同相同（inspect／available／reconcile／execute），主循环不分平台。

只做要简历一种；交换电话、微信永不给出。人工阶段（LIEPIN_ASK_RESUME_AUTO=False，上线时的状态）：Harness 决定要简历时 execute 不点任何按钮，
只在 operations／action_leases 占位（能力 ask_resume，占位转为 unknown 保持锁定，服务重启也不释放），platform_actions 记一条 admin_pending，
由 attention.reconcile 生成待办请管理员在猎聘会话里亲手点一次（点之前先通知维护方采集页面结构）。之后每轮只读核对：管理员在待办里写说明关闭（admin_confirmed）、
会话里出现我方新的非文字消息（verified_by_page，形态未摸底，只记录线索）即解除；ADMIN_PENDING_DAYS 天没人处理记 expired、释放占位，之后 Harness 可再决定一次。
等管理员期间 decision_runtime.capabilities 不给平台申请和文字版要简历，追聊（话术也会顺带要简历）一并暂缓到解除；照常回答问题。
自动阶段等管理员点过一次、维护方据采集补好确认弹窗与回执识别后单独上线；开关打开前 execute 按单条问题拒绝。
"""
from __future__ import annotations

import hashlib
import time
import uuid

from . import liepin_chat
from .account_execution import case_env_kw
from .action_gateway import ActionBlocked, ActionLedger
from .liepin_selectors import inject
from .logbook import log
from .sourcing import TERMINAL, SourcingError
from .sourcing_platform import PlatformWriteDisabled

LIEPIN_ASK_RESUME_AUTO = False
ADMIN_PENDING_DAYS = 7
KINDS = ('ask_resume', 'exchange_phone', 'exchange_wechat')
AUTO_NOT_READY = '自动索要简历尚未上线'
# 工具栏上要简历的按钮：可见的恰好一个、没有 disabled 才算可点。只读，本模块从不点击。
INSPECT_JS = inject(r'''(()=>{const vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const found=Array.from(document.querySelectorAll('@@chat.ask_resume@@')).filter(vis);const e=found.length===1?found[0]:null;
 const enabled=!!e&&!e.hasAttribute('disabled')&&e.getAttribute('aria-disabled')!=='true'&&!/(^|[\s-])disabled([\s-]|$)/.test(String(e.getAttribute('class')||''));
 return {buttons:{ask_resume:{enabled}},requests:[],cards:[]};})()''')


async def inspect(session):return await liepin_chat.evaluate(session, INSPECT_JS)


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
        if action.get('kind') != 'ask_resume' or action.get('status') != 'admin_pending':continue
        note = _admin_note(store, case, person, action)
        clue = any(m.get('direction') == 'out' and (m.get('card') or not (m.get('text') or '').strip()) and m.get('observed_at', 0) >= action.get('at', 0) for m in person.get('history', []))
        if note:status, evidence = 'admin_confirmed', '管理员在待办里确认已在猎聘点过：' + str(note)[:200]
        elif clue:status, evidence = 'verified_by_page', '会话里出现我方新的非文字消息（形态未摸底，只记录线索）'
        elif now - action.get('at', now) > ADMIN_PENDING_DAYS * 86400:status, evidence = 'expired', str(ADMIN_PENDING_DAYS) + ' 天没人处理，记为未要到'
        else:continue
        action.update(status=status, verified_at=now, evidence=evidence);changed.append(action)
        db = getattr(store, 'db', None)
        if action.get('operation_id') and db is not None:
            ledger = ActionLedger(db)
            try:
                if status == 'expired':ledger.transition(action['operation_id'], 'failed', reason=evidence)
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
    count = sum(1 for m in person.get('outbox', []) if m.get('claimed_at') and day_key(m['claimed_at']) == day_key()) + sum(1 for a in person.get('platform_actions', []) if a.get('at') and day_key(a['at']) == day_key())
    if count >= case.get('autonomy', {}).get('max_messages_per_candidate_day', 6):return {}
    # 本会话有过申请记录（含等管理员点击）就不再给；过期的不算。
    if any(a.get('kind') in KINDS and a.get('status') != 'expired' for a in person.get('platform_actions', [])):return {}
    return {'ask_resume': '通过平台的要简历按钮发起一次申请（现阶段由管理员亲手点一次，系统不点击）；实际简历到达才计入结果'}


async def execute(manager, job, session, case, person, kind):
    if not liepin_chat._writes_enabled():raise PlatformWriteDisabled()
    if kind != 'ask_resume':raise SourcingError('未知资料申请动作')
    if LIEPIN_ASK_RESUME_AUTO:raise SourcingError(AUTO_NOT_READY, error_level='item', error_code='ask_resume_auto_not_ready')
    await manager.checkpoint(job)
    await liepin_chat.read_conversation(session, **person['conversation'])
    controls = await inspect(session)
    fresh = manager.cases.load(case['id']);person = manager.cases.candidate(fresh, person['id'])
    if not fresh.get('autonomy', {}).get('enabled') or fresh.get('config_revision') != case.get('config_revision'):return 'blocked'
    if job.get('account_runner') and not manager.account_execution.can_send(case['id'], **case_env_kw(case)):return 'blocked'
    reconcile(manager.cases, fresh, person, controls)
    if kind not in available(fresh, person, controls):return 'not_available'
    ledger = ActionLedger(manager.cases.db)
    try:op = ledger.claim(task_id='case:' + case['id'], resource='candidate:' + person['id'] + ':platform-request', capability=kind, identity=kind, run_id=job['id'], expectation={'case_id': case['id'], 'candidate_id': person['id'], 'admin_manual': True})
    except ActionBlocked:return 'blocked'
    reason = '人工阶段：系统不点击，等管理员在猎聘会话里亲手点一次'
    # 占位转为 unknown：执行器结束、服务重启都不会把它当成“没执行”释放；管理员确认、页面线索或过期时才了结。
    ledger.transition(op, 'unknown', reason=reason)
    action = {'id': uuid.uuid4().hex, 'kind': kind, 'status': 'admin_pending', 'operation_id': op, 'at': time.time(), 'source': 'admin_manual'}
    person.setdefault('platform_actions', []).append(action)
    manager.cases.audit(fresh, 'platform_request_admin_pending', candidate_id=person['id'], action_id=action['id'], request_kind=kind, reason=reason)
    log('action', actor='system', reason=reason, capability=kind, platform='liepin', operation_id=op, candidate_id=person['id'], status='admin_pending')
    return 'admin_pending'
