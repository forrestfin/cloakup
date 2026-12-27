"""One persistent recruiter workflow: sync history -> decide -> send -> receipt.

Policy authorization replaces per-message questions, while identity, context,
quota and delivery checks remain mandatory. Ambiguous delivery is never retried.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import random
import re
import time

from .autonomy import day_key, intent_labels, local_brief, next_step, compose_reply, trace_hash
from .access import ACCESS_NOTICES, access_notice, risk_level, risk_record_level, state_risk
from .account_handover import handed_over, predates, unsettled
from .llm import LLM
from .pacing import jitter, lognormal, stable_fraction
from .logbook import log
from .sourcing import TERMINAL, page_level
from .sourcing_platform import (ChatSelectionUnavailable, GreetingVerificationError, ObservationUnavailable, PlatformRiskNotice, ProfileChanged,
                                SendAborted, SourcingError, adapter_for, adapter_of)
from .account_execution import ACTION_HEADROOM, NAVIGATE_HEADROOM, ActionBudgetExhausted, ScrollLimited, _env_kw, _low_speed, poll_seconds
from . import account_incident, job_members, job_quota, liepin_greetings, outreach_level
from .job_quota import attempted_on
from .task_policy import effective_task


_UNSET=object()


@contextlib.contextmanager
def recovery_pass(params,active,*,accept_inbound=True):
    """会话选择恢复后的核验轮次。

    目标会话尚未重新核实，本轮只读：不回复、不推进；唯一例外是同意接收候选人主动
    发起的简历（inbound_resume_accept）。无论正常结束还是抛错，都把两个参数恢复原值，
    避免只读或接收许可泄漏到后续轮次。
    accept_inbound=False（11-29 猎聘第 2 批：只读接入的平台）连同意接收也不做。
    """
    if not active:
        yield
        return
    saved={k:params.get(k,_UNSET) for k in ('read_only','inbound_resume_accept','recovery_round')}
    # 12-04：recovery_round 标明这是恢复／重启后的只读轮（不是岗位未开启自动的平时只读），收件只打开要核验的会话（_read_only_skip）。
    params.update(read_only=True,inbound_resume_accept=accept_inbound,recovery_round=True)
    try:
        yield
    finally:
        for k,v in saved.items():
            if v is _UNSET:params.pop(k,None)
            else:params[k]=v


def _resume_offer_pending(person,platform:str='boss'):
    """候选人已主动申请发送附件简历，尚未同意，也还没有简历文件。

    平台接收卡记为 platform_control，只写入 history，不进入 inbox。
    """
    if not person or person.get('alias_of') or person.get('resumes'):return False
    if any(a.get('kind')=='accept_resume' for a in person.get('platform_actions',[])):return False
    # 11-30 管理员：近一周没有沟通的候选人不再去扫描，超过 7 天还没接的简历申请不接（不为它滚动查找、打开会话）。
    from .followup import contact_stale
    if contact_stale(person):return False
    is_resume_permission_text=adapter_for(platform).resume.is_resume_permission_text
    texts=[m.get('text','') for m in _since_handover(person,person.get('inbox',[]))]
    texts+=[m.get('text','') for m in _since_handover(person,person.get('history',[])) if m.get('direction')=='in']
    return any(is_resume_permission_text(text) for text in texts)


def _since_handover(person,messages):
    """12-12 终审复审 N-1：去掉这个人交接前看到的消息（observed_at 早于 account_handover.at）。旧账号上的“想发送附件简历／交换联系方式”已在旧会话里处理过
    （accept_resume 随交接挪到 handed_over_platform_actions），新账号的会话里没有可点的同意，不再按申请打开、滚动、核验；交接后新来的申请照常。没交接过的人原样返回。"""
    return [m for m in messages if not predates(person,m.get('observed_at'))]


def _permission_pending(person,is_permission_text):
    """候选人的“想发送附件简历／交换联系方式，是否同意”还在（交接前的不算），且没有同意接收简历的平台记录。"""
    # 12-13 日报：交换微信／电话的申请已点过同意（accept_wechat／accept_phone，未执行的除外）就不再算待同意，回执复查只按 consent.needs_sync 的退避与终点。
    done={a.get('kind') for a in person.get('platform_actions',[]) if a.get('status')!='not_executed'} if person else set()
    def waiting(text):
        exchange=re.search(r'我想要?和您交换(微信|电话)',text)
        return not exchange or ('accept_wechat' if exchange.group(1)=='微信' else 'accept_phone') not in done
    return bool(person and any(is_permission_text(m.get('text','')) and waiting(m.get('text','')) for m in _since_handover(person,person.get('inbox',[]))) and not any(a.get('kind')=='accept_resume' for a in person.get('platform_actions',[])))


def _row_resume_offer(person,row,platform:str='boss'):
    """12-01 3a 终审 I3：按平台判简历申请；列表行上的“对方想发送附件简历”是 BOSS 的文字，只对 BOSS 看。"""
    if person and (person.get('resumes') or any(a.get('kind')=='accept_resume' for a in person.get('platform_actions',[]))):return False
    if _resume_offer_pending(person,platform):return True
    return platform=='boss' and bool(re.search(r'对方想发送(?:加密)?附件简历', row.get('text') or ''))


# 12-03 16:00 现场：重启后的只读轮次把 39 个会话逐个点开（含要回复的来信），一轮耗掉 80 次页面操作、一条没回。
# 只读轮次（恢复核验、重启后第一轮）不打开只为“回复来信”“追聊”才要开的会话：只读轮次不能回也不能追，打开了白花页面操作；
# 同步历史、建立基线、新未读、核验类的照旧打开（只读轮次本来就要靠它们核对原会话）。
WRITE_ONLY_REASONS={'来信待处理','追聊到期'}


# 12-04 9:30 现场：重启后的只读轮把二十多个“新未读／列表摘要变化”会话逐个打开，本小时 80 次页面操作用完、一条没回。
# 恢复／重启后的只读轮只打开这几类要核验的会话，其余留到下一轮正常收件（没打开的行列表摘要不更新，下一轮照旧打开）。
RECOVERY_OPEN_REASONS={'原会话核验','同意接收简历','资料或回执待核验'}


def _read_only_skip(reasons,read_only,writes_enabled=True,recovery=False):
    """可写平台的只读轮次里，这条会话打开的原因只有回复、追聊（只读轮次做不了）时先不打开，留到下一轮。只读接入的平台照旧读。
    recovery：恢复／重启后的只读轮（recovery_pass），只打开 RECOVERY_OPEN_REASONS 里的会话。"""
    if not (read_only and writes_enabled and reasons):return False
    if recovery:return not set(reasons)&RECOVERY_OPEN_REASONS
    return set(reasons)<=WRITE_ONLY_REASONS


def _reply_due(person,platform:str='boss'):
    """12-03 回复优先：这条会话里候选人最近一条该回的来信还没处理过（与 decision_runtime 判断“新来信”同一口径：reply_target 不是 handled_reply_id）。只读。"""
    if not person or person.get('status') in TERMINAL or person.get('alias_of'):return False
    from .decision_runtime import reply_target
    incoming=reply_target(person,platform)
    return bool(incoming and incoming.get('external_id')!=person.get('handled_reply_id'))


def bind_chat(case, row):
    matches = [c for c in case['candidates'].values() if not c.get('alias_of') and c.get('conversation',{}).get('chat_id')==row['chat_id']]
    if len(matches)==1:return matches[0]
    if matches:raise SourcingError('同一会话关联了多份候选档案')
    return None


def professional_identity_matches(profile, identity):
    """Local reconciliation only: name plus multiple exact dated role records."""
    import re
    label=profile.get('platform_label','')
    receiver=identity.get('receiver','')
    if not label or not receiver:return False
    name_matches=label==receiver or (label.endswith(('女士','先生')) and receiver.startswith(label[:-2]) and len(label[:-2])>=1)
    header=identity.get('header','')
    records=re.findall(r'(20\d{2}\.\d{2})\s+(至今|20\d{2}\.\d{2})\n([^\n]+)',profile.get('work_history',''))
    matched=0
    for start,end,work in records:
        company,sep,role=work.rpartition(' ')
        if sep and start in header and end in header and company in header and role in header:
            matched+=1
    # The actual chat header shows only the two most recent jobs. Requiring
    # all three card records makes a valid recipient impossible to reconcile.
    return name_matches and matched>=2


def adopt_platform_identity(store, case, candidate, snapshot):
    """同一 chat_id 上，平台姓名和岗位与本地不一致时，改本地绑定。不拿当前打开的另一条会话来顶替。"""
    binding = candidate.get('conversation') or {}
    receiver = (snapshot.get('receiver') or '').strip()
    job_title = (snapshot.get('job_title') or '').strip()
    chat_id = (snapshot.get('chat_id') or '').strip()
    if not snapshot.get('valid') or not receiver or not job_title or not chat_id or chat_id != binding.get('chat_id'):
        return candidate
    if binding.get('receiver') == receiver and binding.get('job_title') == job_title:
        return candidate
    previous = {'receiver': binding.get('receiver'), 'job_title': binding.get('job_title')}
    candidate['conversation'] = {**binding, 'chat_id': chat_id, 'receiver': receiver, 'job_title': job_title}
    candidate.setdefault('profile', {})['platform_label'] = receiver
    store.audit(case, 'platform_identity_adopted', candidate_id=candidate['id'], previous=previous,
                binding=candidate['conversation'], reason='同一会话的平台姓名或岗位与本地不一致，已按平台更新')
    return store.candidate(store.load(case['id']), candidate['id'])


def counted_unread(data):
    """12-10：未读角标里有数字的行（P.chat.unread_probe 的 counted）。只用来排处理顺序，不进日志；读不出返回 None，顺序照旧。
    现场：BOSS 每一行都有一个空角标，40 行全被判成未读，“有未读的先处理”排不出先后；真带数字的只有几行。
    是否打开、是否算“新未读”都不看它（管理员 12-10：手机上点掉未读的来信仍要处理）。"""
    counted=(data or {}).get('counted') if isinstance(data,dict) else None
    return frozenset(c for c in counted if isinstance(c,str)) if isinstance(counted,list) else None


def import_row_facts(case,row):
    """12-10 诊断：一条没接手的列表行为什么被当成本岗位的行（BOSS 上有两个只差大小写的岗位，“岗位对不上”12-08 四次、12-10 一次都出在其中一个）。
    只有布尔值：行文字里是否原样含岗位名、忽略大小写后是否含；行上读出的职位是否存在、是否与岗位名相同（原样／忽略大小写）。不记行文字。"""
    label=str((case.get('job') or {}).get('label') or '');text=str(row.get('text') or '');shown=str(row.get('job_title') or '').strip()
    return {'label_in_text':bool(label) and label in text,'label_in_text_nocase':bool(label) and label.casefold() in text.casefold(),
            'row_job_present':bool(shown),'row_job_same':bool(shown) and shown==label,'row_job_same_nocase':bool(shown) and shown.casefold()==label.casefold()}


def import_chat_identity(store,case,identity,platform:str='boss'):
    bound=bind_chat(case,identity)
    if bound:return bound
    matches=[c for c in case['candidates'].values() if not c.get('alias_of') and professional_identity_matches(c['profile'],identity)]
    if len(matches)>1:raise SourcingError('已有会话与多份资料相似，停止自动关联')
    if matches:
        c=matches[0]
    else:
        P=adapter_for(platform);cid=P.chat_prefix+identity['chat_id']
        c=store.add_candidate(case,cid,P.chat_url,{
            'display_name':'候选人 '+str(len(case['candidates'])+1),
            'platform_label':identity['receiver'],'source_channel':'conversation',
            'summary':'从沟通菜单读取的已有会话；职业经历待进一步核实',
            'work_history':identity['header'],'coverage':'当前沟通页已加载的历史'})
    c['conversation']={k:identity[k] for k in ('chat_id','receiver','job_title')}
    store.audit(case,'conversation_bound',candidate_id=c['id'],binding=c['conversation'],
                basis='同一打开会话的真实收件人、岗位与平台会话标识；既有推荐档案另核对姓名和多条带日期履历')
    return c


def reconcile_delivery(store, case, candidate, snapshot, binding, platform: str = 'boss'):
    """Read-only receipt matching; a supplied binding must already be verified."""
    # Reconcile a previously ambiguous send from the real bound chat. This
    # only reads delivered messages; it never authorizes or repeats a click.
    # 12-12 账号交接：旧账号的发件（handed_over）不在新账号的会话里核对、也不改写，原样保留。
    for draft in candidate['outbox']:
        if draft['status']!='delivery_unknown' or handed_over(draft):continue
        before_ids=draft.get('pre_send_history_ids')
        if before_ids is None:
            if draft['intent']!='first_contact':continue
            before_ids=[]
        matches=[m for m in snapshot['messages'] if m['direction']=='out' and m['text']==draft['text']
                 and m['status'] in ('delivered','read') and m['external_id'] not in before_ids]
        if len(matches)==1:
            store.confirm_delivery(case,candidate['id'],draft['id'],{
                'evidence':'在已核实收件人及岗位的真实沟通菜单中只读核对待查消息，正文一致且显示送达或已读',
                'conversation':binding,'message_id':matches[0]['external_id'],'delivery_status':matches[0]['status'],'status_evidence':matches[0].get('status_evidence'),
                'url':adapter_for(platform).chat_url,'at':time.time(),'reconciled':True})
    for draft in candidate['outbox']:
        if draft['status']=='delivery_unknown' and not handed_over(draft):
            from .receipt_policy import recovery_status,continuation
            draft['verification']={**recovery_status(draft),'continuation_actions':continuation(candidate,snapshot),'at':time.time(),'state':'not_confirmed',
                'reason':'当前加载的真实会话中尚无唯一新增送达消息；不等于发送失败',
                'coverage':snapshot.get('coverage','当前加载消息')}
    store.save(case)


def can_revisit_question(case,candidate):
    from .answering import answer_question
    incoming=candidate.get('inbox',[])
    question=next((m for m in incoming if m['external_id']==candidate.get('pending_question_id')),None)
    if not question or answer_question(case,question['text'])['action']!='answer':return False
    if incoming[-1]!=question and not incoming[-1].get('resume') and '点击预览附件简历' not in incoming[-1]['text']:return False
    # 12-23 现场（候选人 25 问远程怎么安排）：静态匹配在 JD 里找到“远程”就算能答，同一份资料 Harness 判断缺具体说明、转管理员，
    # 每轮“重新打开 → 又转管理员”来回，一直算“来信没回”、挡住新开聊。理解结果仍有效时以它为准；FAQ、事实一变就过期，照旧重新打开。
    from .conversation_semantics import current as semantic_current
    from .decision_runtime import reply_target
    semantic=semantic_current(case,candidate)
    if semantic and semantic['answer']['action']=='defer' and (reply_target(candidate,case.get('platform') or 'boss') or {}).get('external_id')==question['external_id']:return False
    if candidate.get('planning_answer_ready',{}).get('reply_id')==question['external_id']:return True
    return any(m['status']=='sent' and m.get('decision',{}).get('reply_id')==question['external_id'] and
               (m.get('decision',{}).get('reason')=='需顾问核实' or m.get('decision',{}).get('answer_route',{}).get('action')=='defer') for m in candidate.get('outbox',[]))


def revisit_question(store,case,candidate,snapshot):
    if not can_revisit_question(case,candidate):return
    outgoing=[m for m in snapshot['messages'] if m['direction']=='out' and not m.get('platform_control')]
    ready=candidate.get('planning_answer_ready',{}).get('reply_id')==candidate.get('pending_question_id')
    if not outgoing and not ready:return
    latest=outgoing[-1] if outgoing else None
    deferred=[m for m in candidate['outbox'] if m['status']=='sent' and m.get('decision',{}).get('reply_id')==candidate['pending_question_id']]
    if not deferred and not ready:return
    # Only resume the exact deferred turn. A later manual message wins.
    ids=[m['external_id'] for m in snapshot['messages']]
    before_question=bool(ready and latest and candidate['pending_question_id'] in ids and ids.index(latest['external_id'])<ids.index(candidate['pending_question_id']))
    automated=before_question or latest is None or any(m['status']=='sent' and m.get('approval_actor')=='automation' and m.get('receipt',{}).get('message_id')==latest['external_id'] for m in candidate['outbox'])
    if latest and (not deferred or deferred[-1].get('receipt',{}).get('message_id')!=latest['external_id']) and not automated:
        candidate.pop('pending_question_id',None);store.save(case);return
    candidate.pop('handled_reply_id',None)
    store.audit(case,'answer_reopened',candidate_id=candidate['id'],reply_id=candidate['pending_question_id'],reason='旧问题已获得明确岗位事实依据，且尚无后续人工回复，重新进入答复')


def sync_snapshot(store, case, candidate, snapshot, platform: str = 'boss'):
    if not snapshot.get('valid') or snapshot['chat_id']!=candidate['conversation']['chat_id']:
        raise SourcingError('历史快照会话绑定不一致')
    for sent in candidate.get('outbox',[]):
        receipt=sent.get('receipt') or {}
        if sent['status']!='sent':continue
        matches=[m for m in snapshot['messages'] if m['direction']=='out' and m['external_id']==receipt.get('message_id')]
        if len(matches)==1 and matches[0]['status'] in ('delivered','read'):
            observed=matches[0]
            if receipt.get('delivery_status')!='read':receipt['delivery_status']=observed['status']
            if observed['status']=='read':receipt.setdefault('read_at',time.time())
            receipt['status_evidence']=observed.get('status_evidence');sent['receipt']=receipt
    previous_fingerprint=candidate.get('conversation_fingerprint')
    history=candidate.setdefault('history',[]);known={m['external_id'] for m in history}
    for msg in snapshot['messages']:
        if msg['direction']=='in' and msg.get('resume'):
            store.attach_resume(case,candidate['id'],'platform-message:'+msg['external_id'])
        if msg['external_id'] in known:
            previous=next(m for m in history if m['external_id']==msg['external_id'])
            if previous.get('status')!='read' and msg.get('status') in ('delivered','read'):
                previous['status']=msg['status'];previous['status_evidence']=msg.get('status_evidence')
            continue
        history.append({**copy.deepcopy(msg),'observed_at':time.time()});known.add(msg['external_id'])
        if msg['direction']=='in' and msg.get('resume') and not msg['text']:
            store.receive(case,candidate['id'],msg['external_id'],'附件简历已送达')
        if msg['direction']=='in' and msg['text'] and not msg.get('platform_control'):
            store.receive(case,candidate['id'],msg['external_id'],msg['text'])
        if msg['direction']=='in' and msg.get('resume'):
            store.attach_resume(case,candidate['id'],'platform-message:'+msg['external_id'])
        if msg['direction']=='in' and 'contact' in intent_labels(msg['text']):
            # Store actual contact data locally, not in the model brief.
            import re
            found=re.findall(r'(?<!\d)1[3-9]\d{9}(?!\d)|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}',msg['text'])
            found+=re.findall(r'(?:微信|vx|v信)\s*[:：]\s*([A-Za-z][A-Za-z0-9_-]{4,})',msg['text'],re.I)
            for value in found:
                if value not in candidate.setdefault('contacts',[]):candidate['contacts'].append(value)
    candidate['history_coverage']=snapshot['coverage'];candidate['last_sync_at']=time.time()
    candidate['conversation_fingerprint']=snapshot['fingerprint']
    reconcile_delivery(store,case,candidate,snapshot,candidate['conversation'],platform=platform)
    # A later platform outbound message (including manual replies) already
    # handled earlier inbound history. Never answer that old turn again.
    conversational=[m for m in snapshot['messages'] if m['direction'] in ('in','out') and not m.get('platform_control')]
    if conversational and conversational[-1]['direction']=='out' and candidate['inbox']:
        last_id=candidate['inbox'][-1]['external_id']
        if any(m['external_id']==last_id for m in conversational):
            candidate['handled_reply_id']=last_id
    if conversational and conversational[-1]['direction']=='out' and candidate['status']=='profile_collected':
        candidate['status']='waiting_reply'
    if previous_fingerprint!=snapshot['fingerprint']:
        store.audit(case,'history_synced',candidate_id=candidate['id'],snapshot_sha256=snapshot['fingerprint'],
                    loaded_messages=len(snapshot['messages']),coverage=snapshot['coverage'])
    else:store.save(case)


def daily_attempts(store, intent=None, day=None, *, platform=None):
    """当天占位的消息数。platform 给出时只数该平台的岗位（岗位没有 platform 字段按 BOSS）：各平台账号的首聊各数各的（12-02 猎聘第 3b 批）。"""
    day=day or day_key()
    return sum(attempted_on(m,day,intent) for case in store.list() if platform is None or (case.get('platform') or 'boss')==platform for c in case['candidates'].values() for m in c['outbox'])


# 点发送前中止的原因（平台 chat 模块的 SendAborted.reason）→ 管理员看得懂的说法
ABORT_TEXT={'reply_during_typing':'输入期间收到新消息','text_mismatch':'输入后的正文不一致','send_button_not_unique':'发送按钮不唯一',
            'not_authorized':'发送前授权已停止','changed_before_typing':'读取后会话有变化','existing_draft':'输入框已有人工草稿','editor_unavailable':'找不到唯一输入框',
            'reread_failed':'输入后读取页面失败','action_budget':'页面操作已达上限','typing_failed':'输入文字超时或出错'}
# 12-01 3a 设计 5.5：发出文字含联系方式时的事件说法（daily_report.EVENT_RULES 按此归类）。
CONTACT_BLOCKED='发给候选人的文字里有联系方式，本条未发送'


# 12-02 猎聘第 3b 批 Task 5：首聊相关的事件说法（daily_report.EVENT_RULES 按此归类）。
FIRST_CONTACT_HANDED='猎聘首聊交给管理员代点'
GREETING_CONTACT='首聊招呼语里有联系方式'
CONTACT_SETUP_MISMATCH='猎聘开聊弹窗与岗位记录对不上'


def pick_greeting(case,cid,common=()):
    """这位候选人首聊用哪一句招呼语。12-09 管理员：猎聘在主句和管理员预存的备用句里按候选人稳定地选一句（重试还是同一句，停用的不选）；
    BOSS 的招呼语由平台按职位预设的一句发出，只有主句。没有主句时沿用平台上读到的招呼语。
    12-26 管理员：猎聘岗位没有单独填首聊语时用通用首聊语（common，liepin_greetings.texts），同样按候选人稳定地选一句。"""
    from .job_sourcing import greeting_choices
    choices=greeting_choices(case) or (list(common) if job_quota.case_platform(case)=='liepin' else [])
    if not choices:return case.get('platform_greeting_text')
    if job_quota.case_platform(case)!='liepin' or len(choices)==1:return choices[0]
    return choices[min(len(choices)-1,int(stable_fraction('greeting',case['id'],cid)*len(choices)))]
# 首聊记录的这些状态都不是“已发出”，但这位不再由系统开聊：等管理员代点、代点作废、在平台上已沟通过。
FIRST_CONTACT_SETTLED=('admin_pending','expired','contacted_elsewhere')


# 12-01 3a 终审 I2b：拦下后的冷却按同一位候选人连续被拦的次数拉长（30 分钟、1 小时、4 小时封顶，与决策暂缓 HOLD_STEPS 的上限一致）。
CONTACT_BLOCK_STEPS=(1800,3600,14400)
TYPING_RETRY_STEPS=(1800,3600,14400)


def typing_retry_wait(person):
    """输入失败（一定没发出）后隔多久再试：连续失败逐次拉长、最长约 4 小时，发出过一条就重新计（12-23 候选人 53）。"""
    count=0
    for m in reversed(person.get('outbox') or []):
        if m.get('abort_reason')=='typing_failed':count+=1
        elif m.get('status')=='sent':break
    return jitter(TYPING_RETRY_STEPS[min(max(count,1),len(TYPING_RETRY_STEPS))-1])


def contact_source(case,decision,candidate_id):
    """拦截待办的去重标识：文字来自常见问题按问题、来自已确认事实按事实序号，都不是（模型按对话生成）就按候选人
    （12-01 3a 终审 I2b：以前按草稿 id，每次重试换一个 id、换一条待办）。"""
    if decision.get('faq_question'):return 'faq:'+hashlib.sha256(decision['faq_question'].encode()).hexdigest()[:16]
    indices=sorted({i for i in decision.get('fact_indices') or [] if type(i) is int} | {i for i in (decision.get('answer_route') or {}).get('fact_indices') or [] if type(i) is int})
    return 'fact:'+'-'.join(map(str,indices)) if indices else 'message:'+candidate_id


async def dispatch_reply(manager,job,session,case,candidate,snapshot,step):
    if not case.get('execution',{}).get('follow_up',True):return
    if step['action']=='wait' or (not candidate.get('inbox') and not step.get('nudge') and not step.get('resume_receipt_ack')):
        return
    P=adapter_of(session);ekw=_env_kw(P.environment_id)
    if job.get('account_runner') and not manager.account_execution.can_send(case['id'],**ekw):return
    from .decision_runtime import reply_target
    incoming=reply_target(candidate,case.get('platform') or 'boss')
    if not incoming and not step.get('nudge') and not step.get('resume_receipt_ack'):return
    store=manager.cases;cid=candidate['id'];reply_id=incoming['external_id'] if incoming else 'initial'
    if unsettled(candidate):  # 12-12 终审 I-3：旧账号上回执不明的发件（handed_over）不挡新账号的回复
        from .receipt_policy import continuation
        if not step.get('resume_receipt_ack') or 'acknowledge_resume' not in continuation(candidate,snapshot):return
    if candidate.get('status') in TERMINAL:return
    today=day_key()
    count=sum(1 for m in candidate['outbox'] if m.get('claimed_at') and not handed_over(m) and day_key(m['claimed_at'])==today)
    if count>=case['autonomy']['max_messages_per_candidate_day']:return
    if step['action']=='wait':return
    if step['action']=='stop':
        store._invalidate(candidate);candidate['status']='do_not_contact';candidate['handled_reply_id']=reply_id
        store.audit(case,'candidate_opt_out',candidate_id=cid,reason=step['reason']);return
    if step['action']=='handoff':
        candidate['handoff']={'reason':step['reason'],'at':time.time()};candidate['handled_reply_id']=reply_id
        store.audit(case,'consultant_handoff',candidate_id=cid,reason=step['reason']);return
    incoming_text=incoming['text'] if incoming else ''
    pending=next((m for m in candidate['inbox'] if m['external_id']==candidate.get('pending_question_id')),None)
    if pending and can_revisit_question(case,candidate):incoming_text=pending['text']
    from .decision_runtime import effective_answer
    answer=effective_answer(case,candidate)
    if step.get('semantic_state_key'):
        from .conversation_semantics import current
        semantic=current(case,candidate)
        if not semantic or semantic['state_key']!=step['semantic_state_key'] or step.get('text')!=semantic['answer'].get('text'):
            raise SourcingError('上下文或事实已变化，旧语义回复未发送')
    nudge_state=None;nudge_hash=None
    if step.get('nudge'):
        from .followup import evaluate,render
        nudge_state=evaluate(case,candidate,platform=case.get('platform') or 'boss')
        if not nudge_state['due']:return
        pace=chase_pace_now(store,case.get('platform') or 'boss')
        if not pace['allowed']:
            # 12-11：账号级追聊节奏（每小时、每天、两条间隔）不允许：不发、不占位，之后再看。
            from .logbook import log
            log('action',type='nudge_paced',platform=case.get('platform') or 'boss',case_id=case['id'],candidate_id=cid,actor='executor',reason=pace['why'],next_at=pace['next_at'])
            return
        text,nudge_hash=render(case,candidate,step.get('nudge_variant'),nudge_state)
        from .autonomy import validate_reply
        validate_reply(text,[],[])
        step={**step,'text':text,'labels':[]}
    closure=None
    if step.get('resume_receipt_ack'):
        from .resume_closure import pending,render
        closure=pending(candidate)
        if not closure:return
        closing=render(case,candidate,snapshot)
        if not closing:return
        step={**step,'text':closing['text'],'labels':[]}
        from .autonomy import validate_reply
        validate_reply(step['text'],[],[])
    if step.get('pending_ack'):
        if answer['action']!='defer' or candidate.get('pending_question_id')!=reply_id:return
        from .faq import question_topic
        topic=question_topic(incoming_text)
        subject={'compensation':'薪资福利','cooperation':'合作安排','location':'工作安排'}.get(topic,'具体安排')
        step={**step,'text':answer['text'] if answer.get('source')=='harness_context' else '收到，您关注的'+subject+'我核实清楚后再具体回复您。','labels':[]}
        if any(m.get('decision',{}).get('pending_ack') and m['decision'].get('reply_id')==reply_id and m['status'] in ('sending','delivery_unknown','sent') for m in candidate['outbox']):return
    if step.get('labels') and 'identity' not in step['labels']:
        if answer['action']=='answer':
            step={**step,'action':'send','intent':'follow_up','text':answer['text'],'faq_question':answer.get('faq_question')}
        elif answer['action']=='defer':
            candidate['pending_question_id']=reply_id;candidate['handled_reply_id']=reply_id
            store.audit(case,'answer_waiting_admin',candidate_id=cid,reply_id=reply_id,reason=answer['reason'])
            return
    if step.get('intent')=='request_resume' and not case.get('execution',{}).get('request_resume',True):return
    revision=candidate['context_revision'];job_revision=case['job']['revision']
    policy_revision=case.get('autonomy',{}).get('revision')
    model_trace=None
    if step['action']=='compose':
        brief=local_brief(case,candidate)
        own=[m['text'] for m in candidate['outbox'] if m.get('approval_actor')=='automation' and m['status']=='sent' and not m.get('decision',{}).get('faq_question')]
        data=await compose_reply(LLM(manager.model_client()),brief,step,own)
        if not case.get('execution',{}).get('request_resume',True) and (data.get('question')=='resume' or '简历' in data['text']):return
        model_input=data.pop('model_input')
        text=data['text'];decision={'labels':step['labels'],'fact_indices':data['fact_indices'],
             'anonymous_input_sha256':trace_hash(model_input),'reply_id':reply_id,'policy':'JD facts; no unverified commitments'}
        model_trace={'decision':decision,'model_input':model_input,'output':data}
    else:
        text=step['text'];decision={'labels':step['labels'],'reason':answer['reason'] if answer['action'] in ('answer','defer') else '已确认流程话术','reply_id':reply_id,'faq_question':step.get('faq_question'),'answer_route':answer}
    if step.get('resume_receipt_ack'):decision.update(resume_receipt_ack=True,resume_receipt_key=closure['key'],resume_receipt_refs=closure['refs'],resume_receipt_hashes=closure['hashes'],resume_closure_context=closing['context'],reason=closing['reason'])
    if step.get('resume_invite_for_action'):decision['resume_invite_for_action']=step['resume_invite_for_action']
    if step.get('nudge'):decision.update(nudge=True,nudge_anchor=nudge_state['anchor'],nudge_number=nudge_state['attempts']+1,nudge_variant=step['nudge_variant'],nudge_correction_hash=nudge_hash)
    if step.get('pending_ack'):decision['pending_ack']=True
    if step.get('program_decision_id'):decision['program_decision_id']=step['program_decision_id']
    if step.get('harness_decision_id'):
        decision['harness_decision_id']=step['harness_decision_id']
        decision['fact_indices']=step.get('fact_indices',[])
    if any(m['status']=='sent' and m.get('decision',{}).get('reply_id')==reply_id and m['text']==text for m in candidate['outbox']):
        candidate['handled_reply_id']=reply_id
        store.audit(case,'reply_already_delivered',candidate_id=cid,reply_id=reply_id,reason='相同回复已有送达证据，不重复发送')
        return
    latest=store.load(case['id']);fresh=store.candidate(latest,cid)
    if not latest.get('autonomy',{}).get('enabled') or latest['autonomy']['revision']!=policy_revision:
        return
    if fresh['context_revision']!=revision or latest['job']['revision']!=job_revision:
        raise SourcingError('生成期间岗位或候选信息变化，本轮未发送')
    if step.get('semantic_state_key'):
        from .conversation_semantics import current
        semantic=current(latest,fresh)
        if not semantic or semantic['state_key']!=step['semantic_state_key']:
            raise SourcingError('发送前语义依据已失效，未发送旧回复')
    from .contact_filter import find,LABELS
    hits=find(text) if P.contact_filter else []
    if model_trace and not hits:
        store.audit(latest,'model_decision',candidate_id=cid,**model_trace)
    if step.get('resume_receipt_ack') and not hits:
        store.audit(latest,'resume_closure_composed',candidate_id=cid,reply_id=reply_id,context=closing['context'],reason=closing['reason'],text=text)
    if not hits:store.audit(latest,'answer_decision',candidate_id=cid,reply_id=reply_id,**answer)
    message=store.draft(latest,cid,step['intent'],text)
    if hits:
        # 12-01 3a 设计 5.5：授权、占位之前拦下：草稿作废、不发；这位候选人冷却后再决策，待办由 attention.reconcile 按来源去重生成。
        # 审计、日志、事件、待办只记类别与来源，不记原文（含原文的模型与答复审计也不写）。
        source=contact_source(latest,decision,cid);person=store.candidate(latest,cid)
        store._message(person,message['id']).update(status='stale',abort_reason='contact_blocked',approved_fingerprint=None)
        prior=person.get('contact_blocked') or {}
        count=1 if not prior or any(m.get('status')=='sent' and (m.get('created_at') or 0)>prior.get('at',0) for m in person.get('outbox',[])) else prior.get('count',1)+1
        person['contact_blocked']={'at':time.time(),'categories':hits,'source_id':source,'count':count}
        person['decision_wait_until']=time.time()+jitter(CONTACT_BLOCK_STEPS[min(count,len(CONTACT_BLOCK_STEPS))-1]);person['decision_wait_revision']=latest.get('config_revision',0)
        store.audit(latest,'contact_blocked',candidate_id=cid,message_id=message['id'],categories=hits,source_id=source)
        from .logbook import log
        log('action',type='contact_blocked',case_id=case['id'],candidate_id=cid,message_id=message['id'],categories=hits,source_id=source,actor='system',reason='contact_detail_in_outgoing_text')
        manager.event(job,'step',CONTACT_BLOCKED+'（'+'、'.join(LABELS[h] for h in hits)+'）；已生成待办，'+('这段文字由系统按对话生成，这位候选人稍后重新生成（间隔逐次拉长，最长 4 小时）' if source.startswith('message:') else '请改掉对应的岗位事实或常见问题，这位候选人稍后重新决策'))
        return
    store.authorize_automation(latest,cid,message['id'],decision=decision)
    # Read/think delay, bounded and interruptible. The context is checked again
    # immediately before every send; neither randomness nor a timer authorizes it.
    await manager.checkpoint(job)
    await asyncio.sleep(random.uniform(3,7))
    current=await P.chat.read_conversation(session,**fresh['conversation'])
    latest=store.load(case['id']);fresh=store.candidate(latest,cid)
    if current['fingerprint']!=snapshot['fingerprint']:
        store._invalidate(fresh);store.save(latest);return
    if step.get('nudge'):
        from .followup import evaluate
        if not evaluate(latest,fresh,platform=latest.get('platform') or 'boss')['due']:
            store._invalidate(fresh);store.save(latest);return
    store._message(fresh,message['id'])['pre_send_history_ids']=[m['external_id'] for m in snapshot['messages']]
    store.save(latest)
    if job.get('account_runner') and not manager.account_execution.can_send(case['id'],**ekw):
        store._invalidate(fresh);store.save(latest);return
    store.claim_send(latest,cid,message['id'],run_id=job.get('id'),observed_snapshot=current if step.get('resume_receipt_ack') else None)
    def still_authorized():
        if job.get('account_runner') and not manager.account_execution.can_send(case['id'],**ekw):raise SourcingError('岗位任务已暂停，未点击发送')
        current=store.load(case['id']);m=store._message(store.candidate(current,cid),message['id'])
        if (not current.get('autonomy',{}).get('enabled') or m['status']!='sending'
                or current['autonomy']['revision']!=m.get('policy_revision')):
            raise SourcingError('发送前自动沟通授权已停止，未点击发送')
    try:
        receipt=await P.chat.send_once(session,fresh['conversation'],text,current,pre_send=still_authorized)
    except asyncio.CancelledError:
        latest=store.load(case['id']);fresh=store.candidate(latest,cid)
        store._message(fresh,message['id'])['status']='delivery_unknown';fresh['status']='delivery_unknown'
        store.audit(latest,'delivery_unknown',candidate_id=cid,message_id=message['id'],note='执行被中断，不自动重发')
        raise
    except SendAborted as exc:
        # 11-27 10:28 赵清山：点发送前中止，消息一定没发出。记“未发送”而不是回执未知；
        # 删不掉自己打的字时记下来，页面检查暂停时待办能说清这是系统自己的文字。
        latest=store.load(case['id'])
        store.abort_send(latest,cid,message['id'],exc.reason)
        if exc.reason in ('existing_draft','editor_unavailable'):
            # 人工草稿或输入框异常不会自己消失：这位候选人冷却一段时间再决策，免得每轮认领又中止。
            person=store.candidate(latest,cid)
            person['decision_wait_until']=time.time()+jitter(1800);person['decision_wait_revision']=latest.get('config_revision',0)
        elif exc.reason=='typing_failed':
            person=store.candidate(latest,cid)
            person['decision_wait_until']=time.time()+typing_retry_wait(person);person['decision_wait_revision']=latest.get('config_revision',0)
        store.save(latest)
        note=ABORT_TEXT.get(exc.reason,exc.reason)
        if exc.typed and not exc.cleared:
            conv=fresh.get('conversation') or {}
            manager.db.put('system_draft',P.state_key,{'id':P.state_key,'chat_id':conv.get('chat_id'),'receiver':conv.get('receiver'),'job_label':case['job']['label'],
                'case_id':case['id'],'candidate_id':cid,'text':text,'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'at':time.time()})
        from .logbook import log
        log('action',type='send_aborted',case_id=case['id'],candidate_id=cid,message_id=message['id'],reason=exc.reason,typed=exc.typed,cleared=exc.cleared,error=type(exc.__cause__).__name__ if exc.__cause__ else None)
        manager.event(job,'step','本次未点击发送：'+note+('；已删除未发送的文字' if exc.cleared else '；输入框里的文字未能删除，任务会在页面检查时暂停' if exc.typed else ''))
        return
    except Exception as exc:
        receipt=None;manager.event(job,'step','本次消息回执未核实：'+type(exc).__name__+('：'+str(exc)[:120] if str(exc) else ''))
    latest=store.load(case['id']);fresh=store.candidate(latest,cid)
    if receipt:
        store.confirm_delivery(latest,cid,message['id'],receipt)
        fresh['handled_reply_id']=reply_id
        if step.get('needs_confirmation'):fresh['pending_question_id']=reply_id
        elif answer['action']=='answer' and not step.get('nudge') and not step.get('resume_receipt_ack'):
            fresh.pop('pending_question_id',None);fresh.pop('planning_answer_ready',None)
        store.save(latest)
    else:
        store._message(fresh,message['id'])['status']='delivery_unknown';fresh['status']='delivery_unknown'
        store.audit(latest,'delivery_unknown',candidate_id=cid,message_id=message['id'],note='不会重试发送')
        manager.event(job,'step','该会话回执待核实，将随收件只读核验；不重发，继续处理其他会话')


def resume_collection_due(case,person):
    if not person or person['status'] in TERMINAL or person.get('handoff') or person.get('resumes') or not person.get('inbox') or not case.get('execution',{}).get('request_resume',True):return False
    if set(intent_labels(person['inbox'][-1]['text']))&{'decline','later'}:return False
    from .followup import evaluate
    if evaluate(case,person,platform=case.get('platform') or 'boss')['state']=='exhausted':return False
    if unsettled(person):return False
    pending_request=next((a for a in reversed(person.get('platform_actions',[])) if a.get('kind')=='ask_resume' and a['status'] in ('claimed','awaiting_verification','pending')),None)
    reply=person['inbox'][-1]
    if pending_request and reply['external_id']!=person.get('handled_reply_id') and 'interest' in intent_labels(reply['text']) and reply.get('observed_at',0)>=pending_request.get('at',0) and not unsettled(person):return True
    if any(a.get('kind') in ('ask_resume','exchange_phone','exchange_wechat') and a['status']!='obtained' for a in person.get('platform_actions',[])):return False
    return True


# 连续几次翻到列表最底部仍找不到，才认定会话已不在 BOSS 沟通列表里。
MISSING_AFTER = 3
# 放下的会话按各自失败次数退避重查：约 15 分钟 → 1 小时 → 4 小时 → 每天一次；失败满 8 次停止定时重查，只留待办，
# 列表摘要显示候选人新消息时再查一次（11-26/27 会话 62852874-0 每约 15 分钟重查、连续失败 14 次）。
DEFERRED_RECHECK_STEPS = (900, 3600, 14400, 86400)
DEFERRED_RECHECK_LIMIT = 8


def deferred_recheck_due(case,chat_id,now=None):
    """这条放下的会话是否到了定时重查时间：没满上限、到了它自己的下次时间（旧数据没有时退回岗位级 deferred_chat_check_at）。"""
    if (case.get('deferred_chat_failures') or {}).get(chat_id,0)>=DEFERRED_RECHECK_LIMIT:return False
    next_at=(case.get('deferred_chat_next_at') or {}).get(chat_id)
    return (time.time() if now is None else now)>=(case.get('deferred_chat_check_at',0) if next_at is None else next_at)


def _schedule_deferred_recheck(case,chat_id):
    failures=(case.get('deferred_chat_failures') or {}).get(chat_id,0)
    case.setdefault('deferred_chat_next_at',{})[chat_id]=time.time()+jitter(DEFERRED_RECHECK_STEPS[min(failures,len(DEFERRED_RECHECK_STEPS)-1)])


def note_deferred_not_listed(store,case,rows,reveal):
    """到了重查时间、这一轮滚过列表仍没出现的放下会话：记一次重查失败并按退避排下次时间，返回最新的岗位数据。
    12-14 猎聘现场：一条放下的会话沉到 20 屏以外，找不到就不记失败、不排下次时间，上午 6 轮收件每轮滚 20 屏（120 次页面操作，每小时上限用完两次）。
    只记数和排期，不碰页面；它再出现在列表里（候选人来了新消息）照旧复核。"""
    listed={row.get('chat_id') for row in rows}
    absent=[chat_id for chat_id in case.get('deferred_chat_ids',[]) if chat_id in reveal and chat_id not in listed and deferred_recheck_due(case,chat_id)]
    if not absent:return case
    from .logbook import log
    fresh=store.load(case['id']);failures=fresh.setdefault('deferred_chat_failures',{})
    for chat_id in absent:
        if chat_id not in fresh.get('deferred_chat_ids',[]):continue
        failures[chat_id]=failures.get(chat_id,0)+1
        _schedule_deferred_recheck(fresh,chat_id)
        log('state',type='deferred_chat_check',case_id=case['id'],chat_id=chat_id,result='failed',reason='not_in_list',failures=failures[chat_id])
        if failures[chat_id]==DEFERRED_RECHECK_LIMIT:
            store.audit(fresh,'deferred_chat_recheck_stopped',chat_id=chat_id,reason='放下的会话重查失败满 %d 次，停止定时重查，只在候选人发来新消息时再查一次；待办保留给管理员'%DEFERRED_RECHECK_LIMIT)
            log('state',type='deferred_chat_check',case_id=case['id'],chat_id=chat_id,result='stopped',failures=failures[chat_id])
    store.save(fresh)
    return store.load(case['id'])


async def recheck_deferred_chat(manager,job,session,case,row):
    """只读复核一条隔离会话：核实同一会话身份与消息列表后解除隔离。

    沟通页没打开任何会话时本来就没有编辑框，不能把“没有编辑框”当成页面异常跳过
    （11-21 起 5 条隔离会话一次都没复核成功）。草稿、登录、平台验证仍然不切换会话。
    每次结果都写 state 日志，失败次数记在 deferred_chat_failures，下次重查时间按它退避记在 deferred_chat_next_at。
    """
    from .logbook import log
    store=manager.cases;chat_id=row['chat_id']
    await manager.checkpoint(job)
    fresh=store.load(case['id'])
    _schedule_deferred_recheck(fresh,chat_id)  # 先占下次时间：本次中途出错也不会紧接着再查
    store.save(fresh)
    P=adapter_of(session)
    if not P.writes_enabled:
        # 终审 Important 5：只读接入的平台不打开会话复核（sync_and_follow 已不走到这里，这里再挡一次）。
        log('state',type='deferred_chat_check',case_id=case['id'],chat_id=chat_id,result='skipped',reason='readonly_platform');return None
    page=P.chat._selection_page(session)
    guard=await P.chat._bound_read(page,P.chat.RECOVERY_GUARD_JS)
    notice,source=state_risk(guard)
    if notice:_risk_stop(manager,job,notice,source)
    blocked=next((key for key in ('has_draft','login','challenge') if guard.get(key)),None)
    if blocked:
        log('state',type='deferred_chat_check',case_id=case['id'],chat_id=chat_id,result='skipped',reason=blocked)
        return None  # 页面级问题，没有复核
    try:
        bound=bind_chat(fresh,row)
        if bound:
            snap=await P.chat.open_conversation(session,**bound['conversation'],reload_gate=P.chat.daily_reload_gate(store.db))
            fresh=store.load(case['id'])
            person=bind_chat(fresh,row)
            if person:adopt_platform_identity(store,fresh,person,snap)
            # 12-01 3a 设计 5.3：因读不出来源放下的会话，复核时再判来源；仍读不出按一次重查失败退避，满上限停止。
            if person and P.origin_gate and not decide_origin(manager,job,case['id'],person['id'],snap,P.platform,chat_id):
                raise ChatSelectionUnavailable('读不出会话由谁发起，暂不接手',stage='origin',reason='origin_unknown')
        else:
            identity=await P.chat.inspect_row(session,row,fresh['job']['label'])
            await P.chat.read_conversation(session,identity['chat_id'],identity['receiver'],identity['job_title'])
    except ChatSelectionUnavailable as exc:
        fresh=store.load(case['id'])
        diagnostics=exc.diagnostics or {}
        if diagnostics.get('reload_skipped'):
            # 11-28 三批终审：当天已整页重载过、这次没重载就放下，不算一次重查失败（不吃 8 次上限），下次排到下一个本地日。
            from datetime import datetime,timedelta
            from zoneinfo import ZoneInfo
            tz=ZoneInfo('Asia/Shanghai');midnight=datetime.combine(datetime.now(tz).date()+timedelta(days=1),datetime.min.time(),tz).timestamp()
            fresh.setdefault('deferred_chat_next_at',{})[chat_id]=midnight+jitter(600)
            log('state',type='deferred_chat_check',case_id=case['id'],chat_id=chat_id,result='skipped',reason='reloaded_today')
            store.save(fresh)
            return False
        failures=fresh.setdefault('deferred_chat_failures',{})
        failures[chat_id]=failures.get(chat_id,0)+1
        log('state',type='deferred_chat_check',case_id=case['id'],chat_id=chat_id,result='failed',
            reason=diagnostics.get('reason'),list_end=diagnostics.get('list_end'),failures=failures[chat_id],header_jobs=diagnostics.get('header_jobs'))
        _schedule_deferred_recheck(fresh,chat_id)
        if failures[chat_id]==DEFERRED_RECHECK_LIMIT:
            store.audit(fresh,'deferred_chat_recheck_stopped',chat_id=chat_id,reason='放下的会话重查失败满 %d 次，停止定时重查，只在候选人发来新消息时再查一次；待办保留给管理员'%DEFERRED_RECHECK_LIMIT)
            log('state',type='deferred_chat_check',case_id=case['id'],chat_id=chat_id,result='stopped',failures=failures[chat_id])
        if diagnostics.get('list_end'):
            # 已翻到列表最底部仍找不到：连续 MISSING_AFTER 次就认定会话已不在 BOSS 沟通列表里，
            # 不再反复滚动查找；它若重新出现在列表里，收件同步会自动恢复。
            gone=fresh.setdefault('deferred_chat_gone',{})
            gone[chat_id]=gone.get(chat_id,0)+1
            if gone[chat_id]>=MISSING_AFTER:
                fresh['deferred_chat_ids'].remove(chat_id)
                fresh['missing_chat_ids']=list(dict.fromkeys([*fresh.get('missing_chat_ids',[]),chat_id]))
                fresh.setdefault('missing_chat_since',{})[chat_id]=time.time()
                for key in ('deferred_chat_gone','deferred_chat_failures','deferred_chat_since','deferred_chat_seen','deferred_chat_next_at','deferred_chat_preview'):fresh.get(key,{}).pop(chat_id,None)
                fresh['outreach_isolation_exceptions']=[item for item in fresh.get('outreach_isolation_exceptions',[]) if item!=chat_id]
                store.audit(fresh,'chat_missing_from_list',chat_id=chat_id,reason='多次翻到沟通列表最底部仍找不到这条会话，停止自动查找')
                log('state',type='deferred_chat_check',case_id=case['id'],chat_id=chat_id,result='missing')
                return False
        store.save(fresh)
        return False
    fresh=store.load(case['id'])
    fresh['deferred_chat_ids'].remove(chat_id)
    fresh['outreach_isolation_exceptions']=[item for item in fresh.get('outreach_isolation_exceptions',[]) if item!=chat_id]
    for key in ('deferred_chat_failures','deferred_chat_since','deferred_chat_seen','deferred_chat_next_at','deferred_chat_preview','deferred_chat_gone'):fresh.get(key,{}).pop(chat_id,None)
    store.audit(fresh,'deferred_chat_verified',reason='同一会话身份与消息列表已通过只读复核')
    log('state',type='deferred_chat_check',case_id=case['id'],chat_id=chat_id,result='verified')
    record=job.get('selection_recovery',{}).get(case['id'],{})
    if record.get('status')=='deferred' and record.get('last_failed_chat_id')==chat_id:
        record.update(status='recovered',updated_at=time.time(),reason='隔离会话已通过只读复核')
        manager.persist(job)
    return True


# 11-24..27 索要简历回执不明：会话每 4–8 分钟被重开一次、没有期限。按只为回执重开的次数退避：4–8 分钟 → 约 30 分钟 → 约 2 小时 → 每天一次；
# 自最早一条仍不明的消息认领起满 24 小时，回执本身不再让会话到期。状态、不明标记、待办保持原样，任何情况下不重发；新消息等其他原因照常打开。
RECEIPT_RECHECK_STEPS=(1800,7200,86400);RECEIPT_RECHECK_WINDOW=86400


def _oldest_unknown(person):
    unknown=[m for m in (person or {}).get('outbox',[]) if m['status']=='delivery_unknown' and not handed_over(m)]  # 旧账号的不再为回执复查
    return min(unknown,key=lambda m:m.get('claimed_at') or m.get('created_at') or 0) if unknown else None


def receipt_recheck_due(person,now=None):
    now=time.time() if now is None else now
    oldest=_oldest_unknown(person)
    if not oldest:return False
    since=oldest.get('claimed_at') or oldest.get('created_at')
    if since and now-since>=RECEIPT_RECHECK_WINDOW:return False
    backoff=person.get('receipt_recheck') or {}
    if backoff.get('message_id')==oldest['id'] and backoff.get('next_at'):return now>=backoff['next_at']
    # 第一次复查间隔按“候选人+上次同步时刻”取稳定随机值（4～8 分钟），避免整齐的 5 分钟周期。
    last=person.get('last_sync_at',0)
    return now-last>=240+240*stable_fraction(person['id'],last)


def note_receipt_recheck(person,now=None):
    """记下一次只为核对回执而重开会话；计数跟随最早一条不明消息，换了消息就重新计。"""
    now=time.time() if now is None else now
    oldest=_oldest_unknown(person);backoff=person.get('receipt_recheck') or {}
    checks=backoff.get('checks',0)+1 if backoff.get('message_id')==oldest['id'] else 1
    person['receipt_recheck']={'message_id':oldest['id'],'checks':checks,'next_at':now+jitter(RECEIPT_RECHECK_STEPS[min(checks,len(RECEIPT_RECHECK_STEPS))-1])}


def unread_probe(data):
    """12-09 诊断：整理平台适配读回的未读标记数据（P.chat.unread_probe）：行数、被判未读的行数、命中元素的类名｜标签｜文字长度（最多 5 种）。
    只有计数和类名，不含行文字、称呼、会话标识；没有命中就不记。
    现场：BOSS 80 次打开里 71 次带“新未读”，39 次其间没有新来信，要用真实页面的数据看未读标记是不是把别的角标也算了进去。"""
    import collections
    classes=collections.Counter({str(k)[:80]:int(v) for k,v in ((data or {}).get('classes') or {}).items() if isinstance(v,int)})
    if not classes:return None
    return {'rows':int(data.get('rows') or 0),'unread':int(data.get('unread') or 0),'classes':dict(classes.most_common(5))}


def _row_hash_v1(row):
    """12-09 之前的摘要哈希（只去掉钟点、刚刚、几分钟前）；只用来认出旧算法存下的值（row_unchanged）。"""
    preview=re.sub(r'\b\d{1,2}:\d{2}\b|刚刚|\d+分钟前','',row.get('text',''))
    return hashlib.sha256(json.dumps([preview,row.get('unread',False)],ensure_ascii=False).encode()).hexdigest()


_ROW_TIME=re.compile(r'\b\d{1,2}:\d{2}\b|刚刚|\d+\s*(?:分钟|小时|天)前|昨天|前天|(?:\d{4}[-/年])?\d{1,2}[-/月]\d{1,2}日?|星期[一二三四五六日天]|周[一二三四五六日]')


def _row_hash(row):
    """会话列表行的摘要哈希：去掉时间字样，只在内容或未读变化时改变。
    12-08 猎聘现场：行上的时间隔天从“15:05”变成“昨天”、日期，62 次没有未读的会话只因哈希变了被打开；
    行自带的时间原文（row['time']）和各种日期说法都去掉。"""
    text=row.get('text','');label=str(row.get('time') or '').strip()
    if label:text=text.replace(label,'')
    preview=re.sub(r'[ \t]*\n\s*','\n',_ROW_TIME.sub('',text)).strip()
    return 'v2:'+hashlib.sha256(json.dumps([preview,row.get('unread',False)],ensure_ascii=False).encode()).hexdigest()


def row_unchanged(stored,row):
    """存下的摘要哈希与这一行是否对得上：新旧两种算法都认，换算法不把所有会话重新打开一遍（12-04 现场教训）。"""
    return bool(stored) and stored in (_row_hash(row),_row_hash_v1(row))


# 12-08 BOSS 现场：两个会话因“追聊到期”各被打开 13 次（每个收件轮一次，Harness 每次都选等待，一条没发）；一个已转人工的会话因
# “资料或回执待核验”（致谢发不出去）被打开 15 次。只因这两类原因打开、打开后业务状态一点没变的，按次数退避：约 1 小时 → 4 小时 → 每天一次；
# 状态变了（来了消息、发出了消息、平台动作有进展、追聊状态变了）立即解除。7 天没沟通后由 contact_stale 收口。候选人新消息、来信待处理、回执到期复查不受影响。
IDLE_OPEN_REASONS=frozenset({'追聊到期','资料或回执待核验'})
IDLE_OPEN_STEPS=(3600,14400,86400)


def open_signature(person):
    """会话的业务状态摘要：只含打开一次可能推进的东西，不含决策记录、等待时间、同步时刻。"""
    p=person or {};f=p.get('followup_state') or {}
    basis=[p.get('status'),len(p.get('history') or []),[(m.get('id'),m.get('status')) for m in p.get('outbox') or []],
           [(a.get('kind'),a.get('status')) for a in p.get('platform_actions') or []],list(p.get('resumes') or []),len(p.get('resume_files') or []),
           sorted((k,(v or {}).get('status')) for k,v in (p.get('resume_archives') or {}).items()),len(p.get('contact_records') or []),
           [f.get('state'),f.get('anchor'),f.get('attempts')],bool(p.get('handoff')),bool(p.get('manual_review'))]
    return hashlib.sha256(json.dumps(basis,ensure_ascii=False,default=str).encode()).hexdigest()


def chase_pace_now(store,platform,now=None):
    """该平台账号此刻能不能再发一条主动追聊（followup.chase_pace）。没有设置的平台不读岗位数据，直接允许。"""
    from .followup import CHASE_LIMITS,chase_pace,chase_times
    if not (CHASE_LIMITS or {}).get(platform):return {'allowed':True,'why':None,'next_at':None}
    return chase_pace(chase_times(store.list(),platform),platform,now)


OWN_SEND_REASONS=frozenset({'列表摘要变化','新未读'})


def own_send_row(person,row,reasons,counted=None):
    """列表行的变化只是我方刚发的那条消息：打开原因只有“列表摘要变化”（BOSS 还可带一个角标里没有数字的“新未读”），
    存摘要时读列表之后我方发出过消息、之后没有来信，且行文字里有那条消息的前 8 个字。行上有数字未读、对不上的照常打开。"""
    if '列表摘要变化' not in reasons or not set(reasons)<=OWN_SEND_REASONS:return False
    if '新未读' in reasons and (counted is None or row.get('chat_id') in counted):return False
    seen=(person or {}).get('list_preview_at')
    if not isinstance(seen,(int,float)):return False
    sent=[m for m in person.get('outbox') or [] if m.get('status')=='sent' and isinstance(m.get('sent_at'),(int,float)) and m['sent_at']>seen]
    if not sent or any((m.get('observed_at') or 0)>seen for m in person.get('inbox') or []):return False
    head=re.sub(r'\s+','',max(sent,key=lambda m:m['sent_at']).get('text') or '')[:8]
    return len(head)>=4 and head in re.sub(r'\s+','',str(row.get('text') or ''))


def idle_open_filter(person,reasons,*,now=None,keep=False):
    """退避期内去掉“追聊到期”“资料或回执待核验”这两类打开原因；keep 为真（回执到期复查，自有退避）时保留后者。"""
    backoff=(person or {}).get('idle_open') or {}
    now=time.time() if now is None else now
    if not backoff or backoff.get('next_at',0)<=now or backoff.get('signature')!=open_signature(person):return reasons
    return [r for r in reasons if r not in IDLE_OPEN_REASONS or (keep and r=='资料或回执待核验')]


def note_open_outcome(person,before,reasons,*,now=None):
    """打开并处理完一条会话后调用：业务状态变了就清掉退避；没变且只因退避类原因打开的，记一次并定下次最早时间。返回连续无结果的次数。"""
    now=time.time() if now is None else now
    after=open_signature(person)
    if after!=before:person.pop('idle_open',None);return 0
    if not reasons or not set(reasons)<=IDLE_OPEN_REASONS:return 0
    backoff=person.get('idle_open') or {}
    count=(backoff.get('count',0) if backoff.get('signature')==after else 0)+1
    person['idle_open']={'signature':after,'count':count,'next_at':now+jitter(IDLE_OPEN_STEPS[min(count,len(IDLE_OPEN_STEPS))-1])}
    return count


def claimed_elsewhere(manager,case,chat_id):
    """同一未停止账号任务里，另一岗位已按它自己的岗位名核实绑定这条会话，返回该岗位名；没有或不唯一返回 None。
    11-28 旧 QE：岗位名比较区分大小写，「QE工程师」永远核不过 BOSS 显示「qe工程师」的会话，而新岗位早已接手。"""
    execution=getattr(manager,'account_execution',None)
    if not execution:return None
    others={cid for m in execution.members() if m.get('status') not in ('stopped','completed') and case['id'] in m.get('case_ids',[]) for cid in m.get('case_ids',[]) if cid!=case['id']}
    labels=[]
    for cid in sorted(others):
        try:other=manager.cases.load(cid)
        except (FileNotFoundError,KeyError,ValueError):continue
        label=other.get('job',{}).get('label')
        if label and any(not p.get('alias_of') and (p.get('conversation') or {}).get('chat_id')==chat_id and (p.get('conversation') or {}).get('job_title')==label for p in other.get('candidates',{}).values()):labels.append(label)
    return labels[0] if len(labels)==1 else None


def release_deferred_chat(manager,case,chat_id,owner):
    """只在本机把已由另一岗位接手的放下会话移出本岗位，不操作页面、不发消息；待办随之自动解除。"""
    store=manager.cases;fresh=store.load(case['id'])
    fresh['deferred_chat_ids']=[item for item in fresh.get('deferred_chat_ids',[]) if item!=chat_id]
    fresh['outreach_isolation_exceptions']=[item for item in fresh.get('outreach_isolation_exceptions',[]) if item!=chat_id]
    for key in ('deferred_chat_since','deferred_chat_failures','deferred_chat_gone','deferred_chat_seen','deferred_chat_preview','deferred_chat_next_at','withdrawn_unreadable'):fresh.get(key,{}).pop(chat_id,None)
    store.audit(fresh,'deferred_chat_released',chat_id=chat_id,owner_job=owner,reason='另一岗位已核实接手这条会话，本岗位不再重试，未操作页面、未发送消息')
    from .logbook import log
    log('state',type='deferred_chat_released',case_id=case['id'],chat_id=chat_id,actor='executor',reason='claimed_by_other_job')
    return store.load(case['id'])


def withdrawn_case(manager,case_id):
    """该岗位在未停止的任务里已撤下首聊（outreach=withdrawn）。"""
    from .job_members import normalize
    execution=getattr(manager,'account_execution',None)
    if not execution:return False
    for member in execution.members():
        if member.get('status') in ('stopped','completed') or case_id not in member.get('case_ids',[]):continue
        try:cfg=copy.deepcopy(manager.db.get('task',member['id'])['config']);entry=next((m for m in normalize(cfg) if m['case_id']==case_id),None)
        except (FileNotFoundError,KeyError,ValueError):continue
        if entry and entry['outreach']=='withdrawn':return True
    return False


# 列表摘要里我方消息带送达状态标记（候选人消息没有），据此判断最后一条是不是我方发的。
OWN_PREVIEW=re.compile(r'\[(送达|已读|未读)\]')


def _preview_hash(row):
    """列表摘要文字（去掉时间字样、不含未读）及其哈希：撤下岗位与放下会话共用 deferred_chat_preview。"""
    preview=re.sub(r'\b\d{1,2}:\d{2}\b|刚刚|\d+分钟前','',row.get('text',''))
    return preview,hashlib.sha256(preview.encode()).hexdigest()


async def _paced_recheck(manager,job,session,case,row,old):
    """打开一条放下的会话复核；低速期先等够间隔（12-24）。没真正打开就中断的（滚动或页面操作到上限、任务暂停），列表摘要退回原值，下次仍算有新消息。"""
    store=manager.cases
    try:
        await wait_for_burst(manager,job,case,adapter_of(session))
        return await recheck_deferred_chat(manager,job,session,store.load(case['id']),row)
    except SourcingError:
        fresh=store.load(case['id']);previews=fresh.setdefault('deferred_chat_preview',{})
        if old is None:previews.pop(row['chat_id'],None)
        else:previews[row['chat_id']]=old
        store.save(fresh);raise


async def _recheck_withdrawn_chat(manager,job,session,case,row):
    """撤下岗位的放下会话：摘要文字变了、且最后一条是候选人发的，才复核一次（第一次看到时有未读也复核）。
    摘要只看文字不看未读：打开会话会清掉未读，管理员手动回复只改成我方消息，都不算候选人新消息。
    复核仍认不出就记入 withdrawn_unreadable，由待办交给人工；复核通过则照常恢复。"""
    store=manager.cases;chat_id=row['chat_id']
    preview,row_hash=_preview_hash(row)
    fresh=store.load(case['id']);previews=fresh.setdefault('deferred_chat_preview',{})
    if previews.get(chat_id)==row_hash:return
    first=chat_id not in previews;old=previews.get(chat_id)
    previews[chat_id]=row_hash;store.save(fresh)
    if OWN_PREVIEW.search(preview) or (first and not row.get('unread')):return
    ok=await _paced_recheck(manager,job,session,case,row,old)
    fresh=store.load(case['id'])
    if ok is None:
        # 页面有草稿、掉登录或验证，没真正复核：摘要退回原值，下次再试。
        fresh.setdefault('deferred_chat_preview',{})[chat_id]=old;store.save(fresh);return None
    if ok:
        fresh.get('withdrawn_unreadable',{}).pop(chat_id,None);fresh.get('deferred_chat_preview',{}).pop(chat_id,None)
    elif chat_id in fresh.get('deferred_chat_ids',[]):
        person=bind_chat(fresh,row)
        receiver=((person or {}).get('conversation',{}).get('receiver') or row.get('receiver') or '')[:100]
        fresh.setdefault('withdrawn_unreadable',{})[chat_id]={'at':time.time(),'receiver':receiver}
        from .logbook import log
        log('state',type='withdrawn_chat_unreadable',case_id=case['id'],chat_id=chat_id)
    store.save(fresh)
    return ok


async def _recheck_active_deferred_chat(manager,job,session,case,row):
    """在招岗位的放下会话：到了自己的退避时间才重查；列表摘要显示候选人新消息（文字变了且不是我方消息）时不论时间与上限再查一次。
    第一次看到只记摘要基线；页面有草稿、掉登录或验证没真正复核时摘要退回原值，下次再试。"""
    store=manager.cases;chat_id=row['chat_id']
    preview,row_hash=_preview_hash(row)
    fresh=store.load(case['id']);previews=fresh.setdefault('deferred_chat_preview',{});old=previews.get(chat_id)
    message=old is not None and old!=row_hash and not OWN_PREVIEW.search(preview)
    if old!=row_hash:previews[chat_id]=row_hash;store.save(fresh)
    if not message and not deferred_recheck_due(fresh,chat_id):return
    ok=await _paced_recheck(manager,job,session,case,row,old)
    if ok is None and message:
        fresh=store.load(case['id']);fresh.setdefault('deferred_chat_preview',{})[chat_id]=old;store.save(fresh)
    return ok


STALE_OPEN_REASONS=('新未读','附件待归档')


def stale_open_reasons(person,reasons):
    """11-30 管理员：近一周没有沟通的候选人，列表上看得到也只在候选人来了新消息（新未读）或有附件待归档时打开；
    追聊、各类核验、来信待处理、列表摘要变化（日期字样会变）都不再打开。一周内或对不上候选人的会话照旧。"""
    from .followup import contact_stale
    if not person or not contact_stale(person):return reasons
    return [r for r in reasons if r in STALE_OPEN_REASONS]


def reveal_targets(manager,job,case):
    """本岗位需要从虚拟列表里滚出来的会话：简历申请、待核验原会话、到了重查时间的放下会话。
    返回 (resume_offers, pending_chat_ids, reveal)。11-28 第三批 A：执行器每轮开始用它合并各岗位的目标，只滚一遍。"""
    from .selection_recovery import unresolved
    record=unresolved(job,case['id']) or {}
    # 11-28 19:20：另一岗位已核实接手的会话不再当作本岗位的待核验会话（旧 QE 岗对已移交的 626363397-0 反复报 target_missing）。
    claimed=[chat_id for chat_id in record.get('failures',[]) if claimed_elsewhere(manager,case,chat_id)]
    if claimed:
        record['failures']=[item for item in record['failures'] if item not in claimed]
        for chat_id in claimed:(record.get('chat_attempts') or {}).pop(chat_id,None)
        if not record['failures']:record.update(status='recovered',next_check_at=None)
        from .logbook import log
        log('state',type='selection_failure_released',case_id=case['id'],chat_ids=claimed,actor='executor',reason='claimed_by_other_job')
    # 11-30 管理员：近一周没有沟通的候选人不再去扫描（BOSS、猎聘同一规则）：它们的原会话核验放下、放下的会话不再按时滚出来复核。
    # 候选人再来消息时会话回到列表顶部、标未读，照常处理。
    from .followup import contact_stale
    by_chat={p.get('conversation',{}).get('chat_id'):p for p in case['candidates'].values() if not p.get('alias_of') and p.get('conversation',{}).get('chat_id')}
    stale_chat=lambda chat_id:chat_id in by_chat and contact_stale(by_chat[chat_id])
    stale=[chat_id for chat_id in record.get('failures',[]) if stale_chat(chat_id)]
    if stale:
        record['failures']=[item for item in record['failures'] if item not in stale]
        for chat_id in stale:(record.get('chat_attempts') or {}).pop(chat_id,None)
        if not record['failures']:record.update(status='recovered',next_check_at=None)
        from .logbook import log
        log('state',type='selection_failure_released',case_id=case['id'],chat_ids=stale,actor='executor',reason='no_contact_7d')
    # 12-04 现场：猎聘还没建档的会话点开后认不出岗位改为当天跳过、不进选中恢复；之前留下的这类待核验记录一并释放（本机没有这个人，没有要发的消息）。
    # 12-10 15:00 现场：BOSS 的未建档新会话也改为只放下这一条后，14:16 留下的那条待核验记录还在（2/3），岗位继续停首聊。
    # BOSS 只释放导入闸记过的会话（P.chat.import_noted：今天或以前被记成“别的职位／认不出”），其余未建档的失败照旧核验。
    unbound=[chat_id for chat_id in record.get('failures',[]) if chat_id not in by_chat]
    if unbound and case.get('platform')!='liepin':
        from .sourcing_platform import adapter_for,has_adapter
        name=case.get('platform') or 'boss';noted=getattr(adapter_for(name).chat,'import_noted',None) if has_adapter(name) else None
        db=getattr(manager.cases,'db',None)
        unbound=[chat_id for chat_id in unbound if noted and db is not None and noted(db,chat_id)]
    if unbound:
        record['failures']=[item for item in record['failures'] if item not in unbound]
        for chat_id in unbound:(record.get('chat_attempts') or {}).pop(chat_id,None)
        if not record['failures']:record.update(status='recovered',next_check_at=None)
        from .logbook import log
        log('state',type='selection_failure_released',case_id=case['id'],chat_ids=unbound,actor='executor',reason='never_imported')
    pending_chat_ids=set(record.get('failures',[]))
    resume_offers=[c.get('conversation',{}).get('chat_id') for c in case['candidates'].values() if _resume_offer_pending(c,case.get('platform') or 'boss')]  # 12-01 3a 终审 I3：按岗位所属平台判
    # 待核验的原会话和简历申请一样，可能被虚拟列表滚出可视区。先滚出来再判断缺不缺。
    reveal=[]
    # 隔离会话到了复核时间也要滚出来；滚不出来就永远等不到复核，岗位会一直暂缓新开聊。
    # 已撤下岗位的放下会话不按时复核（11-27 旧 QE：约 7 条旧会话认不出，每约 15 分钟复核一次、次次失败），只在列表摘要变化时复核。
    # 只滚出到了各自重查时间的放下会话；停止重查的不再每轮滚动（候选人新消息会把会话顶到列表上方）。
    deferred_due=[chat_id for chat_id in case.get('deferred_chat_ids',[]) if deferred_recheck_due(case,chat_id) and not stale_chat(chat_id)] if case.get('deferred_chat_ids') and not withdrawn_case(manager,case['id']) else []
    # 12-03 现场：BOSS 21 位的来信没回，会话被后来的消息挤出可视区，系统每轮都看不到它们。有来信没回、不在暂缓、下一步要写回复的会话也滚出来，
    # 每轮最多 REPLY_REVEAL_PER_ROUND 条（来信最早的先），控制滚动次数。
    now=time.time()
    # 12-12 猎聘现场：一条已转人工、对方明确不考虑的旧来信每轮滚 18 屏去找，当天约 160 次页面操作。与 _reply_backlog 用同一个口径（_reply_expected）。
    waiting=[p for p in by_chat.values() if _reply_expected(p,case,case.get('platform') or 'boss',now)]
    waiting.sort(key=lambda p:(p.get('inbox') or [{}])[-1].get('observed_at') or 0)
    reply_due=[p['conversation']['chat_id'] for p in waiting][:REPLY_REVEAL_PER_ROUND]
    # 12-04：本岗位这一轮是只读轮（重启第一轮、会话选择恢复）时不回复，也就不为回复滚动。
    if case['id'] in (job.get('restart_readonly') or []) or unresolved(job,case['id']):reply_due=[]
    for chat_id in [*resume_offers, *pending_chat_ids, *deferred_due, *reply_due]:
        if chat_id and chat_id not in reveal:reveal.append(chat_id)
    return resume_offers,pending_chat_ids,reveal


# 12-03：每轮最多把几条“有来信没回”的会话从虚拟列表里滚出来（只能调小）。
REPLY_REVEAL_PER_ROUND=5


# 12-01 3a 设计 5.3：会话来源。管理员手动发起的会话不接手，计入日报（daily_report.EVENT_RULES 'conversation_origin'）。
ADMIN_MANUAL_SKIPPED='管理员手动发起的会话不接手：最早一条是我方发出、本机没有系统发出的首聊记录；不回复、不追聊、不索要简历，之后也不再打开，不需要处理'


def _automated_first_contact(m,statuses=('sent','sending','delivery_unknown')):
    # 12-02 第 3b 批 Task 6：管理员按系统记录代点的首聊（admin_on_behalf，已在会话里对上）同样算系统发起。
    # 12-12 账号交接：旧账号的首聊（handed_over）不算本账号系统发起，也不再与新账号的会话核对回执。
    return m.get('approval_actor') in ('automation','admin_on_behalf') and m.get('intent')=='first_contact' and m.get('status') in statuses and not handed_over(m)


def _first_contact_matcher(P):
    """首聊记录与“我发起的”会话在本机对上的规则（12-02 第 3b 批 Task 6）：猎聘用 liepin_contact；其他平台没有这一步，返回 None。"""
    if P.platform!='liepin':return None
    from . import liepin_contact
    return liepin_contact


FIRST_CONTACT_MATCHED='猎聘首聊已在“我发起的”里对上'
# 打开了会话但消息还没加载出来、没法核对首聊：同一条会话最多这么多轮只放下不导入，之后按没对上记下、不再为这些记录打开它。
FIRST_CONTACT_UNREADABLE_LIMIT=3


def _note_first_contact_checked(store,case_id,chat_id,ids,kind,reason,why):
    """记下“我发起的”里这条会话对哪些首聊记录有了“没对上／分不清”的结果（first_contact_checked，之后不再为它们打开），写审计和日志（只带标识和条件名）。
    分不清时这条会话先前为其中某条记录待定的凭据一并作废；只是没对上（对的是别的记录）不动待定。"""
    from .logbook import log
    case=store.load(case_id);(case.get('first_contact_unreadable') or {}).pop(chat_id,None)
    held=case.get('first_contact_matches') or {}
    for mid in [mid for mid in ids if kind=='ambiguous' and chat_id in held.get(mid,{})]:
        held[mid].pop(chat_id)
        if not held[mid]:held.pop(mid)
    checked=case.setdefault('first_contact_checked',{});checked[chat_id]=sorted({*(checked.get(chat_id) or []),*ids})
    store.audit(case,'first_contact_checked',chat_id=chat_id,result=kind,condition=reason,message_ids=list(ids),reason=why+'；不按系统发起接手，记录保持原状，不再为这些记录打开它')
    log('event',type='first_contact_'+kind,case_id=case_id,chat_id=chat_id,actor='executor',reason=reason)


def _unexamined_first_contacts(case,chat_id,FM):
    return [m['id'] for _p,m in FM.unreconciled(case) if m['id'] not in FM.examined_ids(case,chat_id)]


def note_first_contact_gate(manager,case_id,chat_id,FM,reason):
    """复核修复第 2 轮（B）：预筛通过的“我发起的”行被原有的导入闸拦下（别的岗位的会话 other_job、另一岗位已接手 claimed_elsewhere）：
    当场记为对这些记录没对上，不再欠结果；这条会话不在本岗位建档、不定来源。"""
    store=manager.cases;ids=_unexamined_first_contacts(store.load(case_id),chat_id,FM)
    if ids:_note_first_contact_checked(store,case_id,chat_id,ids,'mismatch',reason,'“我发起的”里的这条会话不是本岗位的（'+reason+'），与本机未对上的首聊记录对不上')


def _refuse_first_contact(manager,job,case_id,identity,platform,FM,ids,result,reason):
    """“我发起的”里的这条会话没对上（或分不清）：不接手、首聊记录保持原状，记下核对结果。
    之后只有在它不再为任何记录待定、也没有还没核对过又可能对得上的未对上记录时，才记为管理员手动发起（与别处同一规则）；否则先不建档、不定来源，等那些记录核对或决定。
    它是只因为在“我发起的”里才被打开的：不论已加载的最早一条消息是什么方向，都不按候选人发起接手。"""
    from .logbook import log
    store=manager.cases;chat_id=identity['chat_id'];kind='ambiguous' if result=='ambiguous' else 'mismatch'
    _note_first_contact_checked(store,case_id,chat_id,ids,kind,reason,'“我发起的”里的这条会话与本机未对上的首聊记录'+('分不清是哪一条' if kind=='ambiguous' else '对不上'))
    case=store.load(case_id)
    if any(chat_id in found for found in (case.get('first_contact_matches') or {}).values()) or FM.could_match(case,chat_id,identity.get('receiver')):return
    person=import_chat_identity(store,case,{'header':'',**identity},platform=platform)
    if person.get('conversation_origin'):return
    person['conversation_origin']='admin_manual'
    store.audit(case,'conversation_origin',candidate_id=person['id'],origin='admin_manual',chat_id=chat_id)
    manager.event(job,'step',ADMIN_MANUAL_SKIPPED)
    log('state',type='conversation_origin',case_id=case_id,chat_id=chat_id,origin='admin_manual',actor='executor',reason='admin_manual_not_taken_over')


def note_first_contact_unreadable(manager,case_id,chat_id,FM):
    """12-22 issue #37：预筛通过的“我发起的”会话点开后读不出沟通职位（详情没打开、头部没加载出来）：与消息没加载出来一样有上限地重试，
    满 FIRST_CONTACT_UNREADABLE_LIMIT 轮才按没对上（job_unreadable）记下；原来一次就判定，之后再不打开。"""
    from .logbook import log
    store=manager.cases;case=store.load(case_id);tries=(case.get('first_contact_unreadable') or {}).get(chat_id,0)+1
    if tries>=FIRST_CONTACT_UNREADABLE_LIMIT:return note_first_contact_gate(manager,case_id,chat_id,FM,'job_unreadable')
    case.setdefault('first_contact_unreadable',{})[chat_id]=tries;store.save(case)
    log('state',type='first_contact_check',case_id=case_id,chat_id=chat_id,actor='executor',reason='job_unreadable',attempt=tries)


async def claim_first_contact(manager,job,session,P,FM,case_id,identity):
    """“我发起的”里预筛通过、身份已核实的会话：打开后对本岗位未对上的首聊记录核对（FM.match_conversation：称呼第一个字、沟通职位、最早一条是我方消息、时间、资料特征、唯一；招呼语不全等时要有旁证，issue #37）。
    这里只得出这一条会话的结果，不接手、不进决策：对上 → 记下凭据（first_contact_matches），等 settle_first_contacts 在这条记录欠结果的行都有了结果后决定；
    消息没加载出来（或最早一条还在发送中）→ 本轮放下、下轮再看，满 FIRST_CONTACT_UNREADABLE_LIMIT 轮按没核对出来记下、不再为这些记录打开（不导入、不判来源）；
    没对上或分不清 → _refuse_first_contact。日志只带标识和条件名，不带称呼和消息文字。"""
    from .logbook import log
    store=manager.cases;chat_id=identity['chat_id'];binding={k:identity[k] for k in ('chat_id','receiver','job_title')}
    probe=await P.chat.open_conversation(session,**binding,reload_gate=P.chat.daily_reload_gate(store.db))
    case=store.load(case_id);found=FM.match_conversation(case,probe);result=found['result']
    if result=='none':return
    if result=='match':
        (case.get('first_contact_unreadable') or {}).pop(chat_id,None)
        case.setdefault('first_contact_matches',{}).setdefault(found['message']['id'],{})[chat_id]=FM.proof_of(probe,binding,found.get('sent_at'),found['message'])
        store.save(case)
        log('state',type='first_contact_check',case_id=case_id,chat_id=chat_id,actor='executor',reason='matched_pending_decision')
        others=[mid for mid in found['checked'] if mid!=found['message']['id']]  # 同一次核对里没对上的其他记录：记为核对过，这条会话的待定不动
        if others:_note_first_contact_checked(store,case_id,chat_id,others,'mismatch','other_record','“我发起的”里的这条会话对上了另一条首聊记录，与这些记录对不上')
        return
    if result=='unreadable':
        tries=(case.get('first_contact_unreadable') or {}).get(chat_id,0)+1
        if tries<FIRST_CONTACT_UNREADABLE_LIMIT:
            case.setdefault('first_contact_unreadable',{})[chat_id]=tries;store.save(case)
            log('state',type='first_contact_check',case_id=case_id,chat_id=chat_id,actor='executor',reason=found.get('reason') or 'messages_unreadable',attempt=tries)
            return
        # 12-02 终审 C1：消息时间一直读不出（其余条件都成立）同样按没对上记下，条件名 time_unreadable。
        why=found.get('reason') or 'unreadable'
        if FM.note_rivals(case,probe):store.save(case)
        _note_first_contact_checked(store,case_id,chat_id,_unexamined_first_contacts(case,chat_id,FM),'mismatch',why,'“我发起的”里的这条会话连续几轮'+{'time_unreadable':'消息时间都读不出','profile_unreadable':'头部资料都读不出、招呼语又与原文不同'}.get(why,'消息都没加载出来')+'，没法与首聊记录核对；不导入')
        return
    if FM.note_rivals(case,probe):store.save(case)
    _refuse_first_contact(manager,job,case_id,identity,P.platform,FM,found['checked'],result,found.get('reason') or result)


def settle_first_contacts(manager,job,case_id,rows,FM,platform):
    """一轮会话处理完后决定“对上待定”的首聊记录（复核修复，控制方 12-02 裁定）。只在真读了“我发起的”的轮次决定，且这条记录欠结果的行（存在岗位上的
    first_contact_owed，不靠本轮列表推出）都有了结果：恰好一条会话对上 → 接手（绑定、记回执、按系统发起；下一轮起这条会话照常处理）；
    两条及以上 → 都记 first_contact_ambiguous、都不接手，记录留给原有路径收尾。还欠着（页面操作不够、打不开、消息没加载出来、这一轮没读成标签）就先不动。
    记录已经不在未对上之列（作废等）时丢掉待定的凭据。只写本机记录，不碰页面。"""
    store=manager.cases;case=store.load(case_id);held=case.get('first_contact_matches') or {}
    if FM.prune_owed(case):store.save(case)
    if not held or not FM.tab_read(rows):return
    pending={m['id']:(p,m) for p,m in FM.unreconciled(case)}
    for mid in list(held):
        case=store.load(case_id);pair=pending.get(mid)
        if mid not in (case.get('first_contact_matches') or {}) or pair and (FM.owed(case,mid) or FM.reopening(case,mid)):continue
        found=case['first_contact_matches'].pop(mid);store.save(case)
        if not pair:continue
        # 12-22 issue #37：恰好一条会话文字全等（凭据不带 text）时以它为准，其余只靠旁证成立的记为没对上。
        exact=[chat_id for chat_id,proof in found.items() if 'text' not in proof];losers=[]
        if len(exact)==1 and len(found)>1:losers=[proof for chat_id,proof in found.items() if chat_id!=exact[0]];found={exact[0]:found[exact[0]]}
        # 只靠旁证成立时，还有别的会话只差旁证、同样可能是这位（first_contact_rivals）：不算唯一。
        rival=not exact and set((case.get('first_contact_rivals') or {}).get(mid) or [])-set(found)
        if len(found)==1 and not rival and not any(bind_chat(case,{'chat_id':chat_id}) for chat_id in found):
            [proof]=found.values();person=store.candidate(case,pair[0]['id'])
            FM.take_over(store,case,person,store._message(person,mid),proof)
            manager.event(job,'step',f'{FIRST_CONTACT_MATCHED}：{person["profile"].get("display_name","候选人")}（岗位「{case["job"]["label"]}」）的会话称呼、沟通职位和发出时间与首聊记录相符，且只有这一条会话对得上；已记为发出并绑定会话，之后的回复和追聊由系统处理，不需要处理')
        else:
            for proof in found.values():_refuse_first_contact(manager,job,case_id,proof['binding'],platform,FM,[mid],'ambiguous','ambiguous')
        for proof in losers:_refuse_first_contact(manager,job,case_id,proof['binding'],platform,FM,[mid],'mismatch','other_conversation')


def _unreconciled_first_contacts(case,person,snapshot):
    """本岗位其他还没绑定会话、可能就是这条会话的回执不明自动首聊（与收件流程里 reconcile_delivery 的候选同一条件）。"""
    identity={**(person.get('conversation') or {}),'header':snapshot.get('header','')}
    return [p for p in case['candidates'].values() if p['id']!=person['id'] and not p.get('alias_of') and not p.get('conversation')
            and any(_automated_first_contact(m,('delivery_unknown',)) for m in p.get('outbox',[])) and professional_identity_matches(p.get('profile',{}),identity)]


def conversation_origin(case,person,snapshot):
    """会话由谁发起（只看结构不看文字）：最早一条是对方发来 → candidate；是我方发出且本机有自动化首聊（已发出、发送中或回执不明，
    或另一份记录的首聊回执已核实在这条会话里）→ system；是我方发出、没有系统发出记录 → admin_manual；
    读不出（first_direction 为空），或还有可能对得上这条会话的回执不明自动首聊没核对 → None（不判，稍后再判）。"""
    first=snapshot.get('first_direction')
    if first=='in':return 'candidate'
    if first!='out':return None
    chat_id=(person.get('conversation') or {}).get('chat_id')
    if any(_automated_first_contact(m) for m in person.get('outbox',[])):return 'system'
    if any(_automated_first_contact(m,('sent',)) and ((m.get('receipt') or {}).get('conversation') or {}).get('chat_id')==chat_id
           for p in case['candidates'].values() if p['id']!=person['id'] for m in p.get('outbox',[])):return 'system'
    if _unreconciled_first_contacts(case,person,snapshot):return None
    # 12-02 第 3b 批 Task 6：猎聘上还有没与这条会话核对过、称呼第一个字对得上的未对上首聊记录（等管理员代点、已提交、回执不明）时先不判，免得把系统发起的会话定成管理员手动发起。
    if (case.get('platform') or 'boss')=='liepin':
        from . import liepin_contact
        if liepin_contact.could_match(case,chat_id,(person.get('conversation') or {}).get('receiver')):return None
    return 'admin_manual'


def decide_origin(manager,job,case_id,candidate_id,snapshot,platform,chat_id):
    """打开并核实身份后判定会话来源，判定了就写在候选人记录上（一经判定不改）；可能对得上的回执不明首聊先只读核对（reconcile_delivery）再判。
    返回来源；读不出或回执仍不明返回 None，什么都不写。管理员手动发起的计入日报事件。"""
    store=manager.cases;case=store.load(case_id);person=store.candidate(case,candidate_id)
    if person.get('conversation_origin'):return person['conversation_origin']
    pending=_unreconciled_first_contacts(case,person,snapshot) if snapshot.get('first_direction')=='out' else []
    if len(pending)==1:
        reconcile_delivery(store,case,pending[0],snapshot,person['conversation'],platform=platform)
        case=store.load(case_id);person=store.candidate(case,candidate_id)
    origin=conversation_origin(case,person,snapshot)
    if not origin:return None
    person['conversation_origin']=origin
    store.audit(case,'conversation_origin',candidate_id=candidate_id,origin=origin,chat_id=chat_id)
    if origin=='admin_manual':
        manager.event(job,'step',ADMIN_MANUAL_SKIPPED)
        from .logbook import log
        log('state',type='conversation_origin',case_id=case_id,chat_id=chat_id,origin=origin,actor='executor',reason='admin_manual_not_taken_over')
    return origin


def defer_origin_unknown(store,case_id,candidate_id,row):
    """读不出来源：按放下的会话处理（deferred_chat_ids，按 DEFERRED_RECHECK_STEPS 退避重查、满 DEFERRED_RECHECK_LIMIT 次停止、待办交给管理员）。"""
    fresh=store.load(case_id);chat_id=row['chat_id'];now=time.time()
    fresh['deferred_chat_ids']=[*[item for item in fresh.get('deferred_chat_ids',[]) if item!=chat_id],chat_id]
    fresh.setdefault('deferred_chat_since',{}).setdefault(chat_id,now)
    fresh.setdefault('deferred_chat_next_at',{}).setdefault(chat_id,now+jitter(DEFERRED_RECHECK_STEPS[0]))
    seen={'receiver':str(row.get('receiver') or '')[:40],'job_title':str(row.get('job_title') or '')[:60]}
    if any(seen.values()):fresh.setdefault('deferred_chat_seen',{})[chat_id]=seen
    store.audit(fresh,'conversation_origin_unknown',candidate_id=candidate_id,chat_id=chat_id,reason='读不出会话由谁发起（最早一条消息没加载出来、方向未知，或可能对得上的首聊回执仍不明），暂不接手；按放下的会话退避重查')
    from .logbook import log
    log('state',type='conversation_origin_unknown',case_id=case_id,chat_id=chat_id,actor='executor',reason='origin_unknown_deferred')


# 12-01 3a 设计 5.7：候选人发来的卡片类消息（附件简历、平台卡片、交换电话／微信请求）系统看不懂，不自动回复、不点卡片上的按钮，
# 候选人记 manual_review，attention.reconcile 生成待办 liepin_manual_card；管理员写说明关闭待办即清除、恢复处理（daily_report.EVENT_RULES 'manual_card'）。
# 只看结构（direction='in' 且 card），不看内容；BOSS 快照没有 card 字段，不受影响。
CARD_MANUAL_REVIEW='候选人发来卡片类消息（附件、平台卡片或交换联系方式请求），本轮不自动回复，已生成待办请人工查看'


def manual_review_todo_key(case_id,candidate_id,message_id):return 'liepin_manual_card:'+case_id+':'+candidate_id+':'+message_id


def manual_review_todo_id(case_id,candidate_id,message_id):return hashlib.sha256(manual_review_todo_key(case_id,candidate_id,message_id).encode()).hexdigest()[:32]


def unreviewed_card(person,snapshot):
    """快照里最新一条还没由人看过的候选人卡片；没有为 None。"""
    seen=set(person.get('manual_reviewed') or [])
    return next((m for m in reversed(snapshot.get('messages') or []) if m.get('direction')=='in' and m.get('card') and m.get('external_id') not in seen),None)


def hold_for_card(manager,job,case_id,candidate_id,snapshot):
    """有未处理的 manual_review（或这次看到新的候选人卡片就记上）→ True，本轮不进决策；否则 False。"""
    store=manager.cases;case=store.load(case_id);person=store.candidate(case,candidate_id)
    review=person.get('manual_review')
    if review:
        # 12-08 候选人 34、107：修复前转人工的卡片复核一次——现在认成简历（附件或在线简历）就解除转人工（待办随之自动关闭），由归档、致谢接手；否则记下已复核，不再为它打开。
        held=next((m for m in snapshot.get('messages') or [] if m.get('external_id')==review.get('message_id')),None)
        if not (held and held.get('direction')=='in' and held.get('resume')):
            if not review.get('rechecked'):review['rechecked']=True;store.save(case)
            return True
        person.pop('manual_review',None)
        store.audit(case,'manual_review_cleared',candidate_id=candidate_id,message_id=review.get('message_id'),reason='转人工的卡片复核后认出是候选人发来的简历，由系统归档并致谢，待办自动关闭')
        from .logbook import log
        log('state',type='manual_review',case_id=case_id,candidate_id=candidate_id,kind='card',actor='system',reason='held_card_is_resume')
        case=store.load(case_id);person=store.candidate(case,candidate_id)
    card=unreviewed_card(person,snapshot)
    if not card:return False
    person['manual_review']={'kind':'card','at':time.time(),'message_id':card['external_id']}
    store.audit(case,'manual_review',candidate_id=candidate_id,review_kind='card',message_id=card['external_id'],reason='候选人发来卡片类消息，系统看不懂内容，本轮不自动回复，转人工查看')
    manager.event(job,'step',CARD_MANUAL_REVIEW)
    from .logbook import log
    log('state',type='manual_review',case_id=case_id,candidate_id=candidate_id,kind='card',actor='executor',reason='inbound_card_held')
    return True


async def keep_card_scene(manager,session,case_id,candidate_id):
    """12-22 issue #41：转人工的卡片还没有现场截图时趁会话开着截一张，记在 manual_review 上（待办据此给看）；失败下次打开这条会话时再试，不影响转人工。"""
    if 'scene_id' in (manager.cases.candidate(manager.cases.load(case_id),candidate_id).get('manual_review') or {'scene_id':None}):return
    from . import liepin_selectors,todo_scene
    scene=await todo_scene.capture(manager,session,liepin_selectors.selector('chat.container'))
    case=manager.cases.load(case_id);review=manager.cases.candidate(case,candidate_id).get('manual_review')
    if review:review.update(scene);manager.cases.save(case)


def clear_manual_review(store,case,person):
    """管理员在待办里写说明关闭（不是系统自动关闭）→ 清除 manual_review：标记前看到的候选人卡片都算由人处理过，最后一条来信若是这些卡片就不再自动回复。
    返回是否清除；只改本机记录，调用方存盘前 case 必须是 person 所在的那份。"""
    review=person.get('manual_review');db=getattr(store,'db',None)
    if not review or db is None:return False
    try:todo=db.get('attention',manual_review_todo_id(case['id'],person['id'],review.get('message_id','')))
    except FileNotFoundError:return False
    if todo.get('status')!='resolved' or todo.get('auto_resolved'):return False
    cards=[m['external_id'] for m in person.get('history',[]) if m.get('direction')=='in' and m.get('card') and m.get('observed_at',0)<=review.get('at',0)]
    person['manual_reviewed']=list(dict.fromkeys([*(person.get('manual_reviewed') or []),*cards,review.get('message_id')]))
    person.pop('manual_review',None)
    if person.get('inbox') and person['inbox'][-1]['external_id'] in person['manual_reviewed']:person['handled_reply_id']=person['inbox'][-1]['external_id']
    store.audit(case,'manual_review_cleared',candidate_id=person['id'],message_id=review.get('message_id'),reason='管理员关闭了卡片类来信待办，恢复自动处理：'+str(todo.get('note') or '')[:200])
    from .logbook import log
    log('state',type='manual_review',case_id=case['id'],candidate_id=person['id'],kind='card',actor='admin',reason='admin_closed_todo')
    return True


async def _release_selection(P,session,chat_id):
    """处理完一个会话后记下“要让会话区回到未选中”（有 release_selection 的平台，如猎聘），本身不碰页面。
    12-09 检视：原来每个会话后都点“新招呼 → 全部”，12-08 猎聘一天 135 次、约 270 次点击，占当天页面操作近四成，是最固定的一段路径，
    当天页面操作也因此在 16 点用完。下一个会话马上要打开时选中的本来就要换，改为这个岗位的收件循环结束时由 _flush_release 只做一次。"""
    if hasattr(P.chat,'release_selection'):session._release_pending=chat_id


async def _flush_release(P,session):
    """收件循环正常结束时做一次取消选中；中途因页面问题、预算等异常退出的不做（留到下一轮结束，管理员 12-01 接受“先已读、后回复”）。结果只记日志。"""
    chat_id=getattr(session,'_release_pending',None)
    if chat_id is None:return
    session._release_pending=None
    released=await P.chat.release_selection(session)
    from .logbook import log
    log('action',type='release_selection',platform=P.platform,chat_id=chat_id,released=bool(released),actor='executor')


MISSED_SCROLL_ROOM=30  # 为漏掉的新会话滚列表前，本小时至少还剩这么多次页面操作（一段最多 20 屏，余下的留给打开和回复）


def _noted_job(P,db,chat_id):
    """导入闸以前（不论哪天）看到的这条会话的沟通职位；认不出返回空字符串，没看过返回 None。"""
    kind=getattr(P.chat,'IMPORT_SKIP_KIND',None)
    try:return (db.get(kind,chat_id).get('job') or '') if kind else None
    except FileNotFoundError:return None


def missed_chats(manager,case,P,listed):
    """12-22 issue #39：本岗位这一轮要从列表里滚出来的、还没接手的新会话（inbox_catchup.wanted）。已在列表里的、别的岗位已接手的、
    已放下的、以前看过是别的职位的不找；今天还能不能为本岗位点开照旧由导入闸决定。"""
    from . import inbox_catchup
    db=manager.cases.db;gate=getattr(P.chat,'import_gate',None);gate=gate(db) if gate else None
    titles=getattr(P.chat,'import_titles',None);titles=titles(case) if titles else case['job']['label']
    # 与导入闸同一口径的规整：平台自己的 _norm_job。
    norm=getattr(P.chat,'_norm_job',lambda v:re.sub(r'\s+','',str(v or '')));names={norm(t) for t in ((titles,) if isinstance(titles,str) else titles)}
    def allowed(chat_id):
        if chat_id in listed or chat_id in case.get('deferred_chat_ids',[]) or bind_chat(case,{'chat_id':chat_id,'text':''}):return False
        shown=_noted_job(P,db,chat_id)
        if shown and shown not in names or gate and not gate(chat_id,titles):return False
        return not claimed_elsewhere(manager,case,chat_id)
    return inbox_catchup.wanted(db,P.platform,case['id'],allowed)


def _round_strays(session):
    """本轮为补读、为漏掉的会话往下滚时带回来的会话。各岗位共用本轮的列表缓存（_chat_list_round），别的岗位从缓存里拿到它们时不能当成新来信接手。"""
    snap=getattr(session,'_chat_list_round',None)
    return snap.setdefault('strays',set()) if isinstance(snap,dict) else set()


def _platform_job_names(manager,case,P):
    """本岗位和同平台未停止任务里各岗位的职位名（规整后）：会话属于其中之一就还是我们的，不算“别的职位”。"""
    execution=getattr(manager,'account_execution',None);cases=[case]
    for cid in {cid for m in (execution.members() if execution else []) if m.get('status') not in ('stopped','completed') for cid in m.get('case_ids',[]) if cid!=case['id']}:
        try:cases.append(manager.cases.load(cid))
        except (FileNotFoundError,KeyError,ValueError):continue
    titles=getattr(P.chat,'import_titles',None);norm=getattr(P.chat,'_norm_job',lambda v:re.sub(r'\s+','',str(v or '')));names=set()
    for c in cases:
        if (c.get('platform') or 'boss')!=P.platform or not (c.get('job') or {}).get('label'):continue
        found=titles(c) if titles else c['job']['label'];names|={norm(t) for t in ((found,) if isinstance(found,str) else found)}
    return names


def review_missed_chats(manager,case,P):
    """收件做完后过一遍记录：本岗位或同任务其他岗位接手了的清掉，认出是别的职位的不用人看，找过几次仍没着落的留给待办（attention 的 inbox_missed）。"""
    from . import inbox_catchup
    db=manager.cases.db;names=None
    def outcome(chat_id):
        nonlocal names
        if bind_chat(case,{'chat_id':chat_id,'text':''}) or claimed_elsewhere(manager,case,chat_id):return 'taken'
        shown=_noted_job(P,db,chat_id)
        if not shown:return None if shown is None else 'unreadable'
        if names is None:names=_platform_job_names(manager,case,P)
        return None if shown in names else 'other_job'  # 是我们另一个岗位的、那个岗位还没接手：照常计次，找不到要有待办
    inbox_catchup.review(db,P.platform,outcome)


# 12-24 issue #86（设计 4.3）：BOSS 低速期内最近 10 分钟已操作 10 次，下一个会话、下一轮等一会儿；首聊等低速期结束。
BURST_WAIT_MESSAGE='BOSS 低速期内最近 10 分钟的页面操作已较多，等一会儿再打开下一个会话；不需要处理'
LOW_SPEED_NO_OUTREACH='BOSS 账号异常恢复后的低速期内不首聊，收件和回复放慢；低速期结束后自动恢复正常'


async def wait_for_burst(manager,job,case,P):
    """打开下一个会话之前：低速期最近 10 分钟操作较多就原地等（最多约 10 分钟），不碰页面；等的过程中任务暂停、时段结束就停下。"""
    if P.platform!='boss':return
    until=getattr(getattr(manager,'account_execution',None),'burst_until',None)
    if until is None or not until():return
    manager.event(job,'step',BURST_WAIT_MESSAGE)
    from .logbook import log
    log('state',type='low_speed_wait',platform=P.platform,case_id=case['id'],actor='executor',reason='burst',until=until())
    while until():
        await manager.checkpoint(job)
        if job.get('account_runner') and not manager.account_execution.can_send(case['id'],budget=False):raise SourcingError('到达任务执行边界，等待期间没有操作页面')
        await asyncio.sleep(1)


def set_aside_unseen(store,job,case_id,chat_ids):
    """低速期滚动到上限、待核验的原会话没看到：放下这一条、稍后再复核（与其他放下的会话同一套退避），不计失败，也不让整轮算没做完。"""
    from .logbook import log
    fresh=store.load(case_id);now=time.time()
    for chat_id in sorted(chat_ids):
        if chat_id not in fresh.setdefault('deferred_chat_ids',[]):fresh['deferred_chat_ids'].append(chat_id)
        fresh.setdefault('deferred_chat_since',{}).setdefault(chat_id,now)
        fresh.setdefault('deferred_chat_next_at',{})[chat_id]=now+jitter(3600)
    store.save(fresh)
    record=(job.get('selection_recovery') or {}).get(case_id) or {}
    if record.get('failures'):
        record['failures']=[c for c in record['failures'] if c not in chat_ids]
        for chat_id in chat_ids:(record.get('chat_attempts') or {}).pop(chat_id,None)
        if not record['failures']:record.update(status='recovered',next_check_at=None)
    log('state',type='low_speed_set_aside',case_id=case_id,chat_ids=sorted(chat_ids),actor='executor',reason='scroll_limit')


async def sync_and_follow(manager,job,session,case):
    store=manager.cases
    verified=set();P=adapter_of(session)
    is_permission_text=P.resume.is_permission_text
    resume_offers,pending_chat_ids,reveal=reveal_targets(manager,job,case)
    withdrawn=withdrawn_case(manager,case['id'])
    # 12-13 日报：同意交换满 3 天仍没回执的在这个安全点记回执不明（不碰页面；之后不再为它打开会话，attention 生成待办）。
    expire_consent=getattr(P.consent,'expire',None)
    if expire_consent and expire_consent(store,case):case=store.load(case['id'])
    # 11-28 第三批 A：同一轮里列表只读一次、滚一次，各岗位共用（执行器每轮开始 begin_list_round）；发送前的核验照旧逐条在页面上做。
    # 12-02 第 3b 批 Task 6：猎聘岗位里有未对上的首聊记录（或已放开自动首聊）时同一趟再读“我发起的”标签；预筛通过的行才标 pending_first_contact、才会被打开。
    FM=_first_contact_matcher(P) if P.writes_enabled else None
    list_read_at=time.time()  # 12-11：存摘要时一并记下读列表的时刻（own_send_row 用）；列表可能是本轮更早读的，这个时刻只会偏晚、判断偏保守
    # 12-22 issue #39：距上次正常收件超过 1 小时（停机、暂停、隔夜），这一轮多往下读几屏；恢复／重启后的只读轮、已撤下的岗位不做。
    from . import inbox_catchup
    db=getattr(store,'db',None)
    catching=db is not None and P.writes_enabled and not withdrawn and not job['params'].get('recovery_round')
    gap=catching and hasattr(P.chat,'read_further') and inbox_catchup.due(db,P.platform,case['id'])
    slow=P.platform=='boss' and db is not None and account_incident.limited(db)
    owed_gap=gap and slow;gap=gap and not slow  # 12-24：低速期不往下补读、不滚动找漏掉的来信，结束后再补（inbox_catchup.finish 先不记）
    menu={'further':inbox_catchup.GREETING_PAGES} if gap and hasattr(P.chat,'greetings_offscreen') and not inbox_catchup.reusable(P,session) else {}
    if FM and FM.wants_initiated(store.list(),P.outreach_enabled):menu['initiated']=True
    rows=await P.chat.open_menu(session,**menu)
    if FM:
        # 12-07：以前判 ambiguous 的记录重新打开核对一次（之后分不清时还比会话头部）。
        if FM.reopen_ambiguous(case,store.db):store.save(case);case=store.load(case['id'])
        # 12-22 issue #37：旧规则因招呼语不全等或头部没读出来判没对上的，分批重新核对一次（只在真读了“我发起的”的轮次，免得白占一批）。
        if FM.tab_read(rows):
            changed,chats=FM.reopen_unmatched(case,store.db)
            if chats:
                from .logbook import log
                store.audit(case,'first_contact_reopened',chat_ids=chats,reason='旧规则因招呼语不全等或头部没读出沟通职位判没对上，按新规则重新核对一次；当时误标的“管理员手动发起”一并撤销')
                log('state',type='first_contact_reopened',case_id=case['id'],actor='executor',reason='greeting_rule_relaxed',chats=len(chats))
            if changed:store.save(case);case=store.load(case['id'])
        # 复核修复第 2 轮：每条未对上记录“还欠结果的行”存在岗位上；只在真读了“我发起的”的轮次更新（缺席满 3 次的记为 gone）。
        rows=FM.flag_rows(case,rows);changed,gone=FM.note_owed(case,rows)
        if changed:store.save(case)
        for _mid,chat_id in gone:
            from .logbook import log
            log('state',type='first_contact_check',case_id=case['id'],chat_id=chat_id,actor='executor',reason='gone')
    caught_up=False;catch_counted=frozenset();look=[]
    # opened_from：没绑定候选人也照常处理的行：第一屏的、已放下和曾经找不到的（照旧按各自的退避复核）；其余滚动时路过的见下面的过滤。
    opened_from={r['chat_id'] for r in rows}|set(case.get('deferred_chat_ids',[]))|set(case.get('missing_chat_ids',[]))
    strays=_round_strays(session)
    if gap:
        extra,caught_up=await inbox_catchup.read_further(P,session,db,case['id'],rows)
        # 往下读到的、本机没接手的会话只留漏掉的新来信：猎聘在“新招呼”里，BOSS 未读角标带数字；其余多是管理员以前手动聊过的，不接手。
        fresh=[r for r in extra if not bind_chat(case,r) and P.chat.importable(case,r) and (P.platform!='boss' or r.get('counted'))]
        inbox_catchup.note_seen(db,P.platform,[{'chat_id':r['chat_id'],'at':inbox_catchup.row_time(r)} for r in fresh],case['id'] if P.platform=='boss' else None)
        known=inbox_catchup.load(db,P.platform)['chats']  # 超过 7 天的没有记下，也不打开
        opened_from|={r['chat_id'] for r in fresh if r['chat_id'] in known}
        strays|={r['chat_id'] for r in extra}
        rows=[*rows,*extra];catch_counted=frozenset(r['chat_id'] for r in extra if r.get('counted'))
    rows=await P.chat.include_chat_rows(session,rows,reveal);opened_from|=set(reveal)
    if catching:
        listed={r['chat_id'] for r in rows}
        # 猎聘滚出来的行没有“新招呼”标记，路过的不接手（以前也不接手）；BOSS 往下补读时看过没有未读数字的也不接手，其余照旧。
        if P.platform=='boss':opened_from|={r['chat_id'] for r in rows if r.get('counted') is not False and r['chat_id'] not in strays}
        offscreen=getattr(P.chat,'greetings_offscreen',None)
        if offscreen:inbox_catchup.note_seen(db,P.platform,offscreen(session,rows))
        look=missed_chats(manager,case,P,listed&opened_from)
        # 单独滚一次：本小时余量不够整段滚动时先不找；滚到一半预算用完也不影响已经读到的会话。每找一次都计次数。
        room=getattr(session,'page_budget_headroom',None)
        if look and not slow and (room is None or room(MISSED_SCROLL_ROOM)):
            from .account_execution import ActionBudgetExhausted
            inbox_catchup.note_tried(db,P.platform,look,f"{job.get('id')}:{job['autopilot_cycle']}" if job.get('autopilot_cycle') else None)
            try:rows=await P.chat.include_chat_rows(session,rows,look)
            except ActionBudgetExhausted:pass
            strays|={r['chat_id'] for r in rows}-listed
            opened_from|=set(look)
            # 记录里的猎聘会话都来自“新招呼”标签（且不在“我发起的”里）；是不是候选人发起，打开后照旧由会话来源闸门核实。
            if offscreen:rows=[dict(r,new_greeting=True) if r['chat_id'] in look and 'initiated' not in r else r for r in rows]
        rows=[r for r in rows if r['chat_id'] in opened_from or bind_chat(case,r)]
    elif strays:rows=[r for r in rows if r['chat_id'] in opened_from or r['chat_id'] not in strays or bind_chat(case,r)]
    capped=slow and getattr(P.chat,'scroll_capped',lambda s:False)(session)  # 低速期滚动到上限：没看到不等于找不到
    if not capped:case=note_deferred_not_listed(store,case,rows,reveal)  # 12-14：滚过仍没出现的到期放下会话记一次失败并退避，不每轮重滚
    probe=None;counted=None
    if hasattr(P.chat,'unread_probe'):
        # 诊断读取不能影响这一轮：会话对象不完整等读不出的情况直接跳过；风险提示、页面级问题照常抛出。
        try:raw=await P.chat.unread_probe(session);probe=unread_probe(raw);counted=counted_unread(raw)
        except (AttributeError,TypeError,ValueError):probe=None;counted=None
    if counted is not None:counted|=catch_counted
    if probe:
        from .logbook import log
        log('state',type='row_unread_probe',platform=P.platform,case_id=case['id'],actor='executor',**probe)
    if not rows and any(p.get('conversation') for p in case['candidates'].values() if not p.get('alias_of')):raise SourcingError('已有绑定会话但沟通列表未就绪，等待恢复；暂不新增开聊')
    def priority(row):
        person=bind_chat(case,row)
        from .resume_closure import pending as closure_pending
        needs_sync=P.consent.needs_sync
        needs=bool(person and (needs_sync(case,person) or closure_pending(person) or resume_collection_due(case,person) or person.get('pending_question_id') or can_revisit_question(case,person) or _permission_pending(person,is_permission_text)))
        # 候选人主动申请发简历优先于未读和追聊；原会话核验仍先做，避免点到未核实的会话。
        offer=_row_resume_offer(person,row,P.platform)
        # 12-03 现场：已读进来、还没回的来信排在追聊等其他事之前（原来只看“新未读”，读过一次就排到后面，预算总在轮到它们之前用完）。
        # 12-10：读得出“角标里有数字”时按它排（真有未读的在前）；读不出时仍按行上的未读标记。
        fresh=row['chat_id'] in counted if counted is not None else row.get('unread',False)
        return (row['chat_id'] not in pending_chat_ids,not offer,not fresh,not _reply_due(person,P.platform),not needs)
    # 12-01 3a 设计 5.3：已判为管理员手动发起的会话不接手，列表上再出现也不再打开（排序前就跳过）。
    if P.origin_gate:rows=[row for row in rows if (bind_chat(case,row) or {}).get('conversation_origin')!='admin_manual']
    rows=sorted(rows,key=priority)
    deferred_row=None;import_timeouts=0
    for row in rows:
        if not P.writes_enabled:
            # 11-29 猎聘第 2 批终审 Important 5（控制方裁定）：只读接入的平台执行器一条会话都不打开（不读身份、不点开、不复核放下的会话）：
            # 打开过的会话会一直选中，之后到达的来信可能被网站标成已读，候选人看到“已读”却等不到回复。只看列表。
            # 列表上的已读／未读回执不记：本批没有发出的消息可对，回执核对要会话快照（sync_snapshot／reconcile_delivery）。
            # 未读来信只对本岗位已绑定候选人的会话记审计，同一会话每天最多一条；与本岗位无关的会话什么都不写（终审 Minor 11）。
            if not row.get('unread') or not bind_chat(case,row):continue
            day=day_key();fresh=store.load(case['id'])
            if (fresh.get('readonly_unread_skipped') or {}).get(row['chat_id'])!=day:
                fresh['readonly_unread_skipped']={**{k:v for k,v in (fresh.get('readonly_unread_skipped') or {}).items() if v==day},row['chat_id']:day}
                store.audit(fresh,'readonly_unread_skipped',chat_id=row['chat_id'],reason='只读接入期间不打开有未读来信的会话')
                case=store.load(case['id'])
            continue
        if row['chat_id'] in case.get('missing_chat_ids',[]):
            # 之前找不到的会话又出现在列表里：恢复正常处理。
            fresh=store.load(case['id'])
            fresh['missing_chat_ids']=[item for item in fresh.get('missing_chat_ids',[]) if item!=row['chat_id']]
            fresh.get('missing_chat_since',{}).pop(row['chat_id'],None)
            store.audit(fresh,'chat_back_in_list',chat_id=row['chat_id'],reason='会话重新出现在沟通列表里，恢复正常处理')
            case=store.load(case['id'])
        if row['chat_id'] in case.get('deferred_chat_ids',[]):
            # 11-28：放下的会话可能对不上任何已知候选人，记下列表行上的名字和沟通职位，待办才能告诉管理员是哪一条（只存本机，不进模型）。
            seen={'receiver':str(row.get('receiver') or '')[:40],'job_title':str(row.get('job_title') or '')[:60]}
            if any(seen.values()) and (case.get('deferred_chat_seen') or {}).get(row['chat_id'])!=seen:
                fresh=store.load(case['id']);fresh.setdefault('deferred_chat_seen',{})[row['chat_id']]=seen;store.save(fresh);case=store.load(case['id'])
            owner=claimed_elsewhere(manager,case,row['chat_id'])
            if owner:
                case=release_deferred_chat(manager,case,row['chat_id'],owner)
            else:
                recheck=_recheck_withdrawn_chat if withdrawn else _recheck_active_deferred_chat
                try:
                    if await recheck(manager,job,session,case,row) is not None:await _release_selection(P,session,row['chat_id'])
                except ScrollLimited:capped=True  # 12-24：低速期滚动到上限，这条下次再复核
            continue
        await manager.checkpoint(job)
        case=store.load(case['id']);c=bind_chat(case,row)
        # 12-01 3a 设计 5.7：管理员关闭了卡片类来信待办就清除 manual_review，本轮照常判断要不要打开、回复。
        if c and c.get('manual_review') and clear_manual_review(store,case,c):case=store.load(case['id']);c=bind_chat(case,row)
        # 12-01 3a 终审 I2a：等管理员点“索要简历”（猎聘 admin_pending）期间先就地核对（过期、管理员确认、页面线索），解除了追聊照常；
        # 仍在等就不为追聊打开会话（追聊本来就暂缓，打开只会点开、标已读、再取消选中）。没有这一步的平台（BOSS）不变。
        pending_admin=getattr(P.requests,'admin_pending',None)
        if c and pending_admin and pending_admin(c):
            P.requests.reconcile(store,case,c,None);case=store.load(case['id']);c=bind_chat(case,row)  # 有变化时 reconcile 记审计并保存
        awaiting_admin=bool(c and pending_admin and pending_admin(c))
        row_hash=_row_hash(row)
        from .followup import evaluate as nudge_evaluate
        nudge_status=nudge_evaluate(case,c,platform=case.get('platform') or 'boss') if c else {}
        # 12-01 3a 设计 5.7：卡片转人工期间不进决策，不为追聊、要简历打开会话（候选人新消息、列表变化照常打开同步）。
        reviewing=bool(c and c.get('manual_review'))
        if c and nudge_status.get('state')=='exhausted' and c.get('followup_state',{}).get('state')!='exhausted':
            # 12-11 猎聘现场：追聊次数用完的会话只为在本机记一笔“用完”被打开一次（当天 4 条）。“用完”只看本机的次数与回执，直接记下、不打开。
            fresh=store.load(case['id']);store.candidate(fresh,c['id'])['followup_state']=nudge_status
            store.audit(fresh,'followup_exhausted',candidate_id=c['id'],reason='连续追聊达到上限且仍无回应，停止主动追聊；新来信可恢复沟通')
            case=store.load(case['id']);c=bind_chat(case,row)
        # 12-11：账号级追聊节奏不允许时，“追聊到期”不作为打开原因（不为一条发不出的追聊点开会话）；发送前 dispatch_reply 再查一次。
        nudge_due=bool(c and not reviewing and not awaiting_admin and nudge_status.get('due') and chase_pace_now(store,P.platform)['allowed'])
        resume_due=resume_collection_due(case,c) and not reviewing
        from .resume_closure import pending as closure_pending
        receipt_due=bool(c and c.get('resumes') and closure_pending(c))
        contact_pending=P.consent.needs_sync(case,c)
        pending_ack=bool(c and c.get('pending_question_id') and c.get('inbox') and c['inbox'][-1]['external_id']==c['pending_question_id'] and not unsettled(c) and not any((m.get('decision',{}).get('pending_ack') and m['decision'].get('reply_id')==c['pending_question_id'] and m['status']=='sent') for m in c['outbox']))
        from .resume_archive import archive_pending as needs_archive
        archive_pending=needs_archive(c)
        from .decision_runtime import reply_target
        from .answering import answer_question
        hidden=reply_target(c,case.get('platform') or 'boss') if c else None
        hidden_question=bool(hidden and hidden.get('external_id')!=c.get('handled_reply_id') and answer_question(case,hidden.get('text',''),person=c)['action'] in ('answer','defer') and hidden.get('external_id')!=(c.get('inbox') or [{}])[-1].get('external_id'))
        pending_reply=bool(c and c['status'] not in TERMINAL and c.get('inbox') and (next_step(c)['action']!='wait' or can_revisit_question(case,c) or c.get('harness_feedback_pending') or hidden_question) and (not unsettled(c) or any(m.get('verification',{}).get('continuation_actions') for m in c['outbox'] if not handed_over(m))))
        consent_pending=bool(c and _permission_pending(c,is_permission_text) and not c.get('resumes'))
        from .decision_runtime import hold_pending
        # 等管理员答复的暂缓没有重试时间，也算冷却中；候选人来新消息时由“新未读”“列表摘要变化”打开。
        cooling=bool(c and (c.get('decision_wait_until',0)>time.time()
                     and c.get('decision_wait_revision')==case.get('config_revision',0) or hold_pending(c,case) or reviewing))
        delivery_due=bool(c and receipt_recheck_due(c))
        reasons=[label for label,trigger in (
            ('原会话核验',row['chat_id'] in pending_chat_ids),
            ('新未读',row.get('unread',False) and (not c or not row_unchanged(c.get('list_preview_hash'),row))),
            ('建立同步基线',not c or not c.get('list_preview_hash')),
            ('列表摘要变化',c and c.get('list_preview_hash') and not row_unchanged(c['list_preview_hash'],row)),
            ('追聊到期',nudge_due),('附件待归档',archive_pending),
            ('卡片复核',reviewing and not c['manual_review'].get('rechecked')),  # 12-08：修复前转人工的卡片打开复核一次（hold_for_card），认出是简历就解除转人工
            ('同意接收简历',_resume_offer_pending(c,P.platform)),
            ('资料或回执待核验',contact_pending or receipt_due or resume_due or consent_pending or delivery_due),
            ('来信待处理',(pending_reply or pending_ack) and not cooling),
        ) if trigger]
        reasons=stale_open_reasons(c,reasons)
        if c and own_send_row(c,row,reasons,counted):
            # 12-11 猎聘现场：追聊过的约 30 个会话十几到四十分钟后又因“列表摘要变化”各打开一次——行上显示的是我方刚发的那条。只更新摘要、不打开。
            fresh=store.load(case['id']);fc=store.candidate(fresh,c['id']);fc['list_preview_hash']=row_hash;fc['list_preview_at']=list_read_at;store.save(fresh)
            from .logbook import log
            log('action',type='own_send_row',platform=P.platform,case_id=case['id'],candidate_id=c['id'],actor='executor',reason=sorted(reasons))
            case=store.load(case['id']);continue
        reasons=idle_open_filter(c,reasons,keep=delivery_due)  # 12-08：打开后什么都没变的会话按次数退避
        if not reasons:continue
        if _read_only_skip(reasons,job['params'].get('read_only'),P.writes_enabled,recovery=job['params'].get('recovery_round')):continue
        await wait_for_burst(manager,job,case,P)
        if delivery_due:
            # 回执到期是打开原因之一（11-28 终审：不只是唯一原因）就先记次数再打开，打开失败也按退避间隔，不回到每 4–8 分钟。
            fresh=store.load(case['id']);note_receipt_recheck(store.candidate(fresh,c['id']));store.save(fresh)
            case=store.load(case['id']);c=store.candidate(case,c['id'])
        try:
            if not c:
                # 平台决定哪些行可导入：BOSS 看行文字里有本岗位名；猎聘只认“新招呼”标签里的会话（12-01 3a 设计 5.3）。
                if not P.chat.importable(case,row):continue
                # 11-28：同一账号任务里另一岗位已按它自己的岗位名核实接手这条会话，不再导入，免得“导入 → 核对失败放下 → 移交 → 再导入”循环。
                started=bool(FM) and row.get('initiated') is True  # 复核修复第 2 轮（B）：预筛通过的“我发起的”行被下面的闸拦下时当场记结果，不欠着
                if claimed_elsewhere(manager,case,row['chat_id']):
                    if started:note_first_contact_gate(manager,case['id'],row['chat_id'],FM,'claimed_elsewhere')
                    continue
                # 12-01 3a 终审 I1：行上看不出职位的平台（猎聘“新招呼”）今天已看过这条会话、是别的职位的，不再为本岗位点开。
                seen=getattr(P.chat,'import_gate',None);seen=seen(store.db) if seen else None
                # 12-02 终审 I4：猎聘岗位名与绑定的猎聘职位名不同时两个都认（P.chat.import_titles）；BOSS 没有这一项，仍只按岗位名。
                titles=getattr(P.chat,'import_titles',None);titles=titles(case) if titles else case['job']['label']
                # 12-22 issue #37：预筛通过的首聊会话今天只是头部没读出来，不当成别的职位，照常再打开（次数由 note_first_contact_unreadable 限制）。
                retry=started and seen and hasattr(seen,'unreadable') and seen.unreadable(row['chat_id'])
                if seen and not retry and not seen(row['chat_id'],titles):
                    if started:note_first_contact_gate(manager,case['id'],row['chat_id'],FM,'other_job')
                    continue
                try:identity=await P.chat.inspect_row(session,row,titles)
                except ChatSelectionUnavailable as exc:
                    shown=seen and P.chat.import_mismatch(exc,titles)
                    # 12-04 现场：还没建档的会话点开后认不出岗位（头部读不出沟通职位、详情没打开等单条原因）：本机没有这个人、也没有要发的消息，
                    # 交给选中恢复会让整个岗位只读、停首聊；改为记“今天看过、认不出”，今天不再为它点开，明天再看。
                    from .selection_recovery import ISOLATABLE_REASONS
                    why=(exc.diagnostics or {}).get('reason')
                    # 12-10 BOSS 现场：未建档会话在列表里定位超时（P.chat.IMPORT_TIMEOUT_REASON）也只放下这一条；
                    # 同一轮第二次超时就不是这一条的问题了（页面可能卡住），照旧抛出，免得把一串新来信都记成认不出。
                    slow=bool(seen) and not shown and why is not None and why==getattr(P.chat,'IMPORT_TIMEOUT_REASON',None) and not import_timeouts
                    if slow:import_timeouts+=1
                    unreadable=bool(seen) and not shown and (why in ISOLATABLE_REASONS or slow)
                    if not shown and not unreadable:raise
                    # 头部只有一个沟通职位、姓名对得上，只是不是本岗位：不是本岗位的会话，不按身份未核实放下、不进选中恢复；记下今天看到的职位，取消选中。
                    seen.note(row['chat_id'],shown or '')
                    if started and shown:note_first_contact_gate(manager,case['id'],row['chat_id'],FM,'other_job')
                    elif started:note_first_contact_unreadable(manager,case['id'],row['chat_id'],FM)
                    from .logbook import log
                    log('action',type='import_other_job' if shown else 'import_unreadable',platform=P.platform,case_id=case['id'],chat_id=row['chat_id'],actor='executor',
                        reason='header_job_mismatch' if shown else why,**import_row_facts(case,row))
                    await _release_selection(P,session,row['chat_id']);continue
                case=store.load(case['id'])
                if started:
                    # 12-02 第 3b 批 Task 6（设计 4.1 第 12 步）与复核修复：只因在“我发起的”里才打开的行，这里只与本机未对上的首聊记录核对并记下结果，
                    # 不走普通导入、不判“候选人发起”、不进决策；接不接手等本轮同一条记录的行都核对完再定（settle_first_contacts）。
                    await claim_first_contact(manager,job,session,P,FM,case['id'],identity)
                    await _release_selection(P,session,row['chat_id']);continue
                c=import_chat_identity(store,case,identity,platform=P.platform)
                if seen and hasattr(seen,'clear'):seen.clear(row['chat_id'])  # 12-10：接手成功，之前“认不出”的记录作废（连续认不出的待办随之关闭）
            # 11-28 第三批 C：列表行对不上时每条会话每天最多整页重载一次，当天再对不上按单条问题放下。
            opened_as=open_signature(c)
            snap=await P.chat.open_conversation(session,**c['conversation'],reload_gate=P.chat.daily_reload_gate(store.db))
        except ScrollLimited:
            # 12-24：低速期滚动到上限，这一条这次滚不到；不算失败，继续处理其余看得到的会话，下一轮再看。
            from .logbook import log
            log('state',type='low_speed_skip',case_id=case['id'],chat_id=row['chat_id'],actor='executor',reason='scroll_limit');capped=True
            continue
        except ChatSelectionUnavailable as exc:
            store.audit(case,'conversation_visit',chat_id=row['chat_id'],
                        triggers=reasons,result='identity_unverified')
            exc.chat_id=row['chat_id']
            exc.receiver=(row.get('receiver') or (c or {}).get('conversation',{}).get('receiver') or '')[:100]
            # 登录、验证码、草稿、页面丢失仍立刻停止。一条会话暂时对不上或找不到时，先处理其余已核验会话，最后再把这条交给恢复额度。
            from .selection_recovery import ISOLATABLE_REASONS
            if (exc.diagnostics or {}).get('reason') in ISOLATABLE_REASONS:
                deferred_row=exc
                continue
            raise
        verified.add(row['chat_id'])
        case=store.load(case['id']);c=store.candidate(case,c['id'])
        c=adopt_platform_identity(store,case,c,snap)
        case=store.load(case['id']);c=store.candidate(case,c['id'])
        store.audit(case,'conversation_visit',candidate_id=c['id'],chat_id=row['chat_id'],
                    triggers=reasons,result='verified')
        if P.origin_gate and not c.get('conversation_origin'):
            # 12-01 3a 设计 5.3：判定会话来源。读不出来源就不接手，按放下的会话退避重查；管理员手动发起的不接手、之后不再打开。
            origin=decide_origin(manager,job,case['id'],c['id'],snap,P.platform,row['chat_id'])
            if not origin:
                defer_origin_unknown(store,case['id'],c['id'],row)
                await _release_selection(P,session,row['chat_id']);continue
            case=store.load(case['id']);c=store.candidate(case,c['id'])
            if origin=='admin_manual':
                c['list_preview_hash']=row_hash;c['list_preview_at']=list_read_at;store.save(case)
                await _release_selection(P,session,row['chat_id']);continue
        if any(m['direction']=='unknown' and m['text'] and not m.get('platform_control') for m in snap['messages']):
            from .decision_runtime import hold
            hold(manager,case,c,'平台出现无法核实方向的新消息，请在执行浏览器核对后重新决策；未发送',kind='unknown_direction')
            await _release_selection(P,session,row['chat_id']);continue
        sync_snapshot(store,case,c,snap,platform=P.platform)
        if c.get('receipt_recheck') and not _oldest_unknown(c):c.pop('receipt_recheck',None)
        from .followup import evaluate as nudge_evaluate
        followup_state=nudge_evaluate(case,c,platform=case.get('platform') or 'boss')
        old_followup=c.get('followup_state',{})
        c['followup_state']=followup_state
        if followup_state['state']=='exhausted' and old_followup.get('state')!='exhausted':store.audit(case,'followup_exhausted',candidate_id=c['id'],reason='连续追聊达到上限且仍无回应，停止主动追聊；新来信可恢复沟通')
        else:store.save(case)
        from .resume_archive import capture
        if P.writes_enabled:await capture(manager,job,session,case['id'],c['id'],snap)  # 只读接入的平台不下载、不归档附件
        case=store.load(case['id']);c=store.candidate(case,c['id'])
        identity={**c['conversation'],'header':snap.get('header','')}
        pending=[p for p in case['candidates'].values() if p['id']!=c['id'] and not p.get('conversation') and
                 any(m['status']=='delivery_unknown' and not handed_over(m) for m in p.get('outbox',[])) and professional_identity_matches(p['profile'],identity)]
        if len(pending)==1:
            reconcile_delivery(store,case,pending[0],snap,c['conversation'],platform=P.platform)
        if not P.writes_enabled:pass  # 只读接入的平台：不回复、不同意接收，运行参数怎么写都一样
        elif hold_for_card(manager,job,case['id'],c['id'],snap):await keep_card_scene(manager,session,case['id'],c['id'])  # 12-01 3a 设计 5.7：候选人卡片转人工，待办关闭前不进决策；12-22 附现场截图
        elif not job['params'].get('read_only'):
            from .decision_runtime import run_conversation
            try:await run_conversation(manager,job,session,case['id'],c['id'],snap)
            except ChatSelectionUnavailable as exc:
                # 12-10 15:03 现场：会话已打开核验、处理到一半再核对身份时列表里找不到原行，报错没带会话编号，整个岗位当场中断，
                # 后面的新来信等了约一小时。只属于这一条的原因：记到这一条上，先处理其余会话，轮末再交给恢复额度；页面级问题照旧立刻抛出。
                from .selection_recovery import ISOLATABLE_REASONS
                if (exc.diagnostics or {}).get('reason') not in ISOLATABLE_REASONS:raise
                exc.chat_id=row['chat_id'];deferred_row=exc
                store.audit(store.load(case['id']),'conversation_visit',candidate_id=c['id'],chat_id=row['chat_id'],triggers=reasons,result='identity_lost_midway')
                continue
        elif job['params'].get('inbound_resume_accept') and _resume_offer_pending(c,P.platform):
            # 会话已经核验。同意接收是执行边界内的候选人主动沟通，恢复轮次的只读限制不挡住这一步，也不顺带发送其他消息。
            await P.resume.accept_resume_request(manager,job,session,case,c,snap)
            snap=await P.chat.read_conversation(session,**c['conversation'])
            fresh=store.load(case['id']);sync_snapshot(store,fresh,store.candidate(fresh,c['id']),snap,platform=P.platform)
            await capture(manager,job,session,case['id'],c['id'],snap)
        latest=store.load(case['id']);fresh=store.candidate(latest,c['id'])
        fresh['list_preview_hash']=row_hash;fresh['list_preview_at']=list_read_at
        # 只读轮不能发消息，打开没结果不算数。
        idle=0 if job['params'].get('read_only') else note_open_outcome(fresh,opened_as,reasons)
        store.save(latest)
        if idle:
            from .logbook import log
            log('state',type='idle_open_backoff',platform=P.platform,case_id=case['id'],candidate_id=fresh['id'],actor='executor',reason=sorted(reasons),count=idle,next_at=fresh['idle_open']['next_at'])
        await _release_selection(P,session,row['chat_id'])
    await _flush_release(P,session)
    if catching:
        review_missed_chats(manager,store.load(case['id']),P)
        if caught_up or not (gap or owed_gap):inbox_catchup.finish(db,P.platform,case['id'],caught_up=caught_up)  # 预算用完没读完的，下一轮再补读
    if FM:settle_first_contacts(manager,job,case['id'],rows,FM,P.platform)
    if deferred_row:
        raise deferred_row
    if P.writes_enabled and any(chat_id and chat_id not in verified for chat_id in resume_offers):
        job.setdefault('inbound_resume_cases',[])
        if case['id'] not in job['inbound_resume_cases']:job['inbound_resume_cases'].append(case['id'])
        # Fix round 1：记下是哪几条申请还没核验到，快速重读按申请计次（_quick_resume_reread）。
        job.setdefault('inbound_resume_offer_ids',{})[case['id']]=sorted(chat_id for chat_id in resume_offers if chat_id and chat_id not in verified)
    missing=pending_chat_ids-verified
    if missing and capped:set_aside_unseen(store,job,case['id'],missing);missing=set()
    if missing and P.writes_enabled:  # 只读接入的平台不打开会话，待核验的会话无从核验，不按找不到处理
        exc=ChatSelectionUnavailable('待恢复会话仍未从当前列表核验',stage='locate',reason='target_missing')
        exc.chat_id=next(iter(missing))
        raise exc
    return len(verified)


def daily_new_target(case,db=None):
    """当天实际主动联系上限：等于管理员配置值（11-25 管理员：每天要把首聊额度用完，不再按 75%～100% 打折）；超过账号每天上限的按上限算。
    账号每天上限按岗位所在平台：BOSS 为 8，有级别的平台取当前级别（没有库按第 1 级）。"""
    return max(0,min(case['autonomy']['daily_new_limit'],job_quota.account_cap(db,job_quota.case_platform(case))))


def _review_budget(db,platform):
    """一批首聊最多打开几份资料：BOSS 从 FIRST_CONTACT_REVIEWS_PER_BATCH 抽；有级别的平台在 1 到当前级别的每批上限之间抽（_level_reviews）。"""
    level=job_quota.level_limits(db,platform)
    return random.randint(*FIRST_CONTACT_REVIEWS_PER_BATCH) if level is None else _level_reviews(level)


def _level_reviews(level):return random.randint(1,level.batch_reviews)


def new_funnel():
    """一批首聊在列表上的计数器（12-12；现场：猎聘 8 批里 4 批一个没发出，正式批次没有这些数字）。执行器开批时放在 session._outreach_funnel，
    first_contact 往里记；seen 只在内存里用来让同一张卡片只算一次，不写进任何记录。"""
    return {'cards':0,'skipped':{},'opened':0,'rejected':0,'left':None,'seen':set()}


def funnel_counts(funnel):
    """计数器里可以写进记录的部分：只有数字和代码里写死的跳过原因。"""
    return {'cards':funnel['cards'],'skipped':dict(funnel['skipped']),'opened':funnel['opened'],'rejected':funnel['rejected'],'left':funnel['left']}


PLAN_MISSING_MESSAGE='没有有效的任务计划，首聊暂停：没有搜索、没有打开候选人资料，收件照常；已生成待办，计划恢复后系统自行继续'


def _plan_ready(manager,job,case):
    """岗位所属任务现在有没有有效计划；没有就记一条 plan_missing（待办据此生成，计划恢复后自动关闭），同一次缺失只提示一次。"""
    from .decision_runtime import plan_context
    if plan_context(manager,case['id']):job.pop('plan_missing_noted',None);return True
    task=next((m['id'] for m in manager.account_execution.members() if case['id'] in m['case_ids'] and m['status']!='stopped'),None)
    db=getattr(manager,'db',None)
    if db is not None and task:db.put('plan_missing',task,{'id':task,'case_id':case['id'],'at':time.time()})
    if not job.get('plan_missing_noted'):
        job['plan_missing_noted']=True
        log('state',type='plan_missing',task_id=task,case_id=case['id'],actor='executor',reason='no_valid_plan')
        manager.event(job,'step',PLAN_MISSING_MESSAGE)
    return False


FACTS_MISSING='没有可用的脱敏岗位事实，首聊暂停'


def _facts_ready(manager,job,case):
    """岗位有没有可用的脱敏岗位事实。12-27 猎聘现场：两个岗位从没保存过，照样搜索、打开资料，到决策时才被挡下。
    没有就不开批、把机会让给别的岗位；待办由 attention 按岗位状态生成（job_facts_missing），同一次缺失只提示一次。"""
    from .facts import facts_missing
    noted=job.setdefault('facts_missing_noted',[]);cid=case['id']
    if not facts_missing(case):
        if cid in noted:noted.remove(cid)
        return True
    if cid not in noted:
        noted.append(cid)
        log('state',type='job_facts_missing',case_id=cid,actor='executor',reason='no_job_facts')
        manager.event(job,'step','岗位「'+((case.get('job') or {}).get('label') or cid[:8])+'」'+FACTS_MISSING+'：没有搜索、没有打开候选人资料，收件照常；已生成待办，保存并发布后系统自行继续')
    return False


def note_outreach_batch(manager,funnel,case_id,submitted,outcome,platform):
    """批次结束：把这一批在列表上的计数写一条岗位审计 outreach_batch 和一条 action 日志。没有计数器不写；写不进去只记日志，不影响批次。"""
    if not isinstance(funnel,dict):return
    from .logbook import log
    record={**funnel_counts(funnel),'submitted':submitted,'outcome':outcome,'platform':platform}
    try:
        store=manager.cases;store.audit(store.load(case_id),'outreach_batch',**record)
        log('action',type='outreach_batch',case_id=case_id,**record)
    except Exception as exc:
        log('error',type='outreach_batch',step='note_failed',case_id=case_id,error_type=type(exc).__name__)


# 每批评估人数上限的随机区间；每批单独抽取，避免固定次数的规律。
# 11-28 警告后降强度：每批最多打开 3 份推荐资料（原 3–8 份；警告前 45 秒开关了 11 份）；只能调小。
FIRST_CONTACT_REVIEWS_PER_BATCH = (1, 3)


async def _set_aside_changed_profile(manager,job,session,case_id,cid,exc,*,rehearsal=False):
    """打招呼之前发现资料变了：作废这一位的未发送草稿，冷却一段时间，关掉弹层，结束本批。

    招呼还没点出去，没有写入平台，也不会改联系其他人；任务继续，下一批重新进推荐列表。
    """
    store=manager.cases;P=adapter_of(session)
    case=store.load(case_id);c=case['candidates'].get(cid)
    name=(c or {}).get('profile',{}).get('display_name','候选人')
    # 还没建档的人（第一次打开资料就出问题）没有候选人记录可写冷却，记在本次会话里，下一批跳过这一位。
    until=time.time()+jitter(1800)
    if not isinstance(getattr(session,'_outreach_set_aside',None),dict):session._outreach_set_aside={}
    session._outreach_set_aside[cid.removeprefix(P.candidate_prefix)]=until
    if c:
        store._invalidate(c)
        c['decision_wait_until']=until
        store.audit(case,'profile_changed_before_contact',candidate_id=cid,reason=str(exc)[:200])
    session._boss_recommend_detail=None
    try:
        await P.recommend.close_profile(session)
    except Exception:
        pass
    # 终审 Minor 8：演练不写这句（日报会把它算成首聊时的“资料核对时变化”）；演练记录里这一位写“资料核对时变化，已放下”。
    if not rehearsal:manager.event(job,'step',f'{name} 的资料在核对时发生变化，未打招呼；先放下这一位，返回收件检查')
    return False


def _handed_over_list(store,db,platform):
    """设计 §5.7 旧账号联系过的人：该平台交接过（库里有交接记录）才读名单，名单要读全部岗位；没交接过返回空，首聊不多读。"""
    from . import account_handover as AH
    return AH.handed_over_people(store,platform) if db is not None and AH.current(db,platform) else []


async def first_contact(manager,job,session,case,*,rehearsal=None):
    """开一次首聊。返回 'contacted'（已提交）、'no_candidates'（推荐页已打开，本次没有可联系的卡片：空列表或全部被已联系、筛选排除）、
    'screened_out'（本批至少打开 1 位，且打开的全部被首聊前初筛判为不符合必须项或初筛暂不可用）、
    'views_exhausted'（今天打开资料已到上限，本岗位今天不再审阅推荐）
    或 'blocked'（额度、开关、话术、评估上限、资料变化、模型暂缓等其他原因）。
    11-30 猎聘外联演练 Task 6：rehearsal 是本批演练记录（可变 dict，只由 run_outreach_rehearsal 传入；BOSS 执行器从不传）。传入时不看首聊额度、不核对招呼语，
    每位记进 rehearsal['people']；Harness 决定联系后只记下来、关详情、看下一位：不写草稿、不授权、不开聊。之前演练看过（rehearsal_seen_at）的人跳过。
    12-02 猎聘第 3b 批 Task 5：猎聘人工阶段（liepin_contact.LIEPIN_FIRST_CONTACT_AUTO=False）Harness 决定联系后不点任何按钮，记一条 admin_pending 的首聊记录、关详情，
    返回 'handed_to_admin'（执行器按 'blocked' 处理，人工阶段之后不再开批）；自动阶段走 liepin_contact 的开聊页面动作。BOSS 不走这些分支。"""
    store=manager.cases;P=adapter_of(session);ekw=_env_kw(P.environment_id);db=getattr(manager,'db',None)
    FM=_first_contact_matcher(P) if P.writes_enabled else None  # 12-07：同姓的招呼还没对上时先不联系同姓的人
    LC=None
    if P.platform=='liepin':from . import liepin_contact as LC
    manual=LC is not None and not LC.LIEPIN_FIRST_CONTACT_AUTO
    if not case.get('autonomy',{}).get('enabled'):return 'blocked'
    policy_revision=case['autonomy']['revision']
    task=effective_task(manager.db,case['id']) if db is not None else None
    # 寻访任务：账号上限、任务当天目标与岗位权重份额共同决定；无任务（旧命令行）时按岗位自己的上限
    quota_task=task if task and 'execution' in task['config'] else None
    if rehearsal is not None:pass  # 演练不开聊：不看首聊额度（看详情的每天上限照常，在下面）
    elif quota_task:
        if not job_quota.allowed(store,task,case['id'],day_key(),**job_quota.level_kw(db,P.platform)):return 'blocked'
    elif daily_attempts(store,'first_contact',platform=job_quota.case_platform(case))>=daily_new_target(case,db):return 'blocked'
    people=rehearsal.setdefault('people',[]) if rehearsal is not None else None

    def note(cid,**fields):
        """演练记录：每位一条，按候选人编号合并（卡片跳过原因由 skip 只在第一次遇到时记，重新进入列表不覆盖已有结论）。"""
        if people is None:return
        entry=next((p for p in people if p['candidate_id']==cid),None)
        if entry is None:people.append({'candidate_id':cid,'card_outcome':'','screening':None,'decision':None,'reason':'',**fields})
        else:entry.update(fields)

    funnel=getattr(session,'_outreach_funnel',None);funnel=funnel if isinstance(funnel,dict) else None
    def skip(cid,why):
        if funnel is not None and cid not in funnel['seen']:funnel['seen'].add(cid);funnel['skipped'][why]=funnel['skipped'].get(why,0)+1
        if people is not None and not any(p['candidate_id']==cid for p in people):note(cid,card_outcome=why)

    def say(message):
        # 演练只写开始、结束两句；逐人的首聊事件不写，免得日报把演练算成首聊审阅。
        if rehearsal is None:manager.event(job,'step',message)

    def views_exhausted():
        # 每账号每天打开资料有上限（账号合计，且按岗位权重分份额），到上限本岗位当天不再审阅推荐。
        noted=job.get('profile_view_cap_noted') if isinstance(job.get('profile_view_cap_noted'),dict) else {}
        today=list(noted.get(day_key()) or [])
        if case['id'] not in today:
            job['profile_view_cap_noted']={day_key():today+[case['id']]}
            log('state',type='profile_view_cap',case_id=case['id'],task_id=quota_task.get('id'),actor='executor',reason='daily_profile_view_cap')
            manager.event(job,'step','今天打开资料已到上限，本岗位今天不再审阅推荐')
        return 'views_exhausted'

    def park(reason):
        # 本岗位今天不再首聊：记进 job['outreach_exhausted']，执行器据此当天不再选它，次日恢复。
        day=day_key();today=list((job.get('outreach_exhausted') or {}).get(day) or [])
        if case['id'] not in today:job['outreach_exhausted']={day:today+[case['id']]}
        if hasattr(manager,'persist'):manager.persist(job)
        log('state',type='outreach_exhausted',case_id=case['id'],actor='executor',reason=reason)

    def hold(record):
        # 猎聘首聊被放下的原因记在岗位上（attention.reconcile 据此生成待办）；record 为 None：核对通过，清掉（待办随之自动关闭）。
        # fix round 1：记下当时在用的首聊话术和绑定职位（之后任一项改了，待办就关闭、记录在安全点去掉）；同一原因再次出现沿用原来的时间，不换一条待办。
        current=store.load(case['id']);old=current.get('first_contact_hold') or {}
        if record is None and 'first_contact_hold' not in current:return
        if record is None:current.pop('first_contact_hold')
        else:
            record={**record,**LC.hold_basis(current)}
            current['first_contact_hold']={**record,'at':old['at'] if {k:v for k,v in old.items() if k!='at'}==record else time.time()}
        store.save(current)

    def greeting_text(case):
        from .greeting_policy import render as render_greeting
        from .job_sourcing import ALTERNATES,greeting_choices,todays_greeting
        if LC is None and (case.get('job_sourcing') or {}).get(ALTERNATES):
            # 12-09 BOSS 招呼语按天轮换：首聊记录写平台上实际会发出的那一句。今天轮到的那句由 greeting_policy.ensure 写入并读回核对（核对通过后
            # platform_greeting_text 就是它）；写入没成功时（照写不拦）平台上还是上一次核对过的那句，记录跟着平台走。
            seen=store.load(case['id']).get('platform_greeting_text')
            return seen if seen in greeting_choices(case) else todays_greeting(case)
        return render_greeting(case['desired_greeting'],case) if case.get('desired_greeting') else case.get('platform_greeting_text')

    def greeting_refused(text):
        """设计 4.1 第 2 步原为“岗位的招呼语里有联系方式就不开聊”。12-18 与线上机器验证通过的口径一致：首聊招呼语按平台预存原文核对、选用，
        不做联系方式拦截（带网址的岗位招呼语照常发送）。这里只清掉以前留下的 greeting_contact 记录（它对应的待办随之关闭），不再拦。
        候选人对话里模型写的回复仍照 P.contact_filter 拦联系方式（send_reply），不在此列。"""
        if (store.load(case['id']).get('first_contact_hold') or {}).get('kind')=='greeting_contact':hold(None)
        return False

    async def not_sent(exc,mid,cid):
        """猎聘开聊页面动作确定没发出的三种结果（已沟通过、弹窗与岗位记录对不上、点击前详情页变了）：占过发送就释放占位，不记回执不明。
        返回 True：只放下这一位，接着看下一位；False：结束本批。"""
        current=store.load(case['id']);person=store.candidate(current,cid);m=store._message(person,mid)
        reason=('already_contacted' if isinstance(exc,LC.AlreadyContacted) else 'contact_setup_mismatch' if isinstance(exc,LC.ContactSetupMismatch)
                else 'contact_not_submitted' if isinstance(exc,LC.NotSubmitted) else 'profile_changed')
        if m['status']=='sending':store.abort_send(current,cid,mid,reason)
        elif m['status'] in ('draft','approved'):m.update(status='stale',abort_reason=reason,approved_fingerprint=None)
        if isinstance(exc,LC.AlreadyContacted):
            m['status']='contacted_elsewhere'
            store.audit(current,'first_contact_contacted_elsewhere',candidate_id=cid,message_id=mid,reason='详情页的开聊按钮已是“继续沟通”，未点击、未发出')
            say(person['profile'].get('display_name','候选人')+' 在'+P.label+'上已沟通过，没有点击、没有发出消息；继续查看下一位')
            return True
        if isinstance(exc,LC.NotSubmitted):
            # 12-20 issue #42：开聊弹窗里没能完成选择（如“开聊职位”点不到），没点“立即开聊”：一定没发出，不记回执不明、不生成“送达未确认”待办。
            # 不是设置对不上，不放下岗位；这一位冷却一段时间，结束本批，下一批再试（不连着打开下一位的详情）。
            until=time.time()+jitter(1800);person['decision_wait_until']=until;person['decision_wait_revision']=current.get('config_revision',0)
            if not isinstance(getattr(session,'_outreach_set_aside',None),dict):session._outreach_set_aside={}
            session._outreach_set_aside[cid.removeprefix(P.candidate_prefix)]=until
            store.audit(current,'first_contact_not_submitted',candidate_id=cid,message_id=mid,cause=exc.cause_code,reason='开聊弹窗里没能完成选择，未点“立即开聊”、未发出')
            store.save(current)
            log('state',type='first_contact_refused',case_id=case['id'],candidate_id=cid,actor='executor',reason='contact_not_submitted',cause=exc.cause_code,platform=P.platform)
            manager.event(job,'step',f'{P.label}开聊弹窗里没能完成选择（{exc.cause_code}）：未点“立即开聊”，没有发出消息，发送占位已释放；这一位稍后再试，结束本批')
            await P.recommend.close_detail(session)
            return False
        store.save(current)
        from .job_sourcing import UNAVAILABLE,is_alternate
        if isinstance(exc,LC.ContactSetupMismatch) and exc.kind=='greeting' and is_alternate(current,m.get('text')):
            # 12-09 招呼语轮换：对不上的是一句备用招呼语（平台上没有预存、改过或不唯一）。停用这一句、生成待办，岗位不放下，接着用其余句子首聊。
            if m['text'] not in (current.get(UNAVAILABLE) or []):current[UNAVAILABLE]=[*(current.get(UNAVAILABLE) or []),m['text']]
            store.save(current);store.audit(current,'greeting_alternate_unavailable',candidate_id=cid,message_id=mid,reason='开聊弹窗里没有与这句备用招呼语全等且唯一的一条，未点“立即开聊”、未发出')
            log('state',type='first_contact_refused',case_id=case['id'],candidate_id=cid,actor='executor',reason='greeting_alternate_unavailable',mismatch=exc.kind,platform=P.platform)
            manager.event(job,'step',f'{CONTACT_SETUP_MISMATCH}（一句备用招呼语在猎聘上找不到全等且唯一的一条）：没有发出消息，发送占位已释放；已停用这句备用招呼语并生成待办，岗位「{current["job"]["label"]}」继续用其余招呼语首聊')
            return True
        if isinstance(exc,LC.ContactSetupMismatch):
            hold({'kind':'contact_setup','mismatch':exc.kind});park('contact_setup_mismatch')
            today=day_key();job['setup_parked']={today:list(dict.fromkeys([*((job.get('setup_parked') or {}).get(today) or []),case['id']]))}
            log('state',type='first_contact_refused',case_id=case['id'],candidate_id=cid,actor='executor',reason='contact_setup_mismatch',mismatch=exc.kind,platform=P.platform)
            manager.event(job,'step',f'{CONTACT_SETUP_MISMATCH}（{LC.MISMATCH_TEXT[exc.kind]}）：没有发出消息，发送占位已释放；今天放下岗位「{current["job"]["label"]}」的首聊，已生成待办')
            await P.recommend.close_detail(session)
            return False
        await P.recommend.close_detail(session)
        await _set_aside_changed_profile(manager,job,session,case['id'],cid,exc)
        return False
    if LC is not None and rehearsal is None:
        # 人工阶段：已有一条在等管理员代点、或今天已交满 MANUAL_DAILY 条都不再开批（12-03 起代点已对上的不再挡）；不进找人页。
        if manual and LC.manual_hold(store):return 'blocked'
        if greeting_refused(greeting_text(case)):return 'blocked'
    # 打开资料额度与推荐卡片无关：到上限就不再进入推荐页；本次调用内按打开次数递减，不逐张重算。
    views_left=job_quota.views_remaining(store,quota_task,case['id'],day_key(),**job_quota.level_kw(db,P.platform)) if quota_task else None
    if views_left is not None and views_left<=0:return views_exhausted()
    # 11-29 Fix round 2：执行器给的整批审阅额度已用完：在核对招呼语、进入推荐页之前就返回，不为一次必然空手的调用花整页跳转。
    if isinstance(job.get('outreach_review_budget'),int) and job['outreach_review_budget']<=0:return 'blocked'
    # 12-22 issue #75：没有有效的任务计划时 Harness 决策必然被挡下，先查再进找人页，不白搜索、不白打开资料；记下来由 attention 生成待办（plan_missing）。
    if rehearsal is None and not _facts_ready(manager,job,case):return 'blocked'
    if rehearsal is None and not _plan_ready(manager,job,case):return 'blocked'
    # 11-28 第三批 D：招呼语凭证有效（12-09 起每个职位当天有效）、岗位和话术没变、上次写入已核实就复用，不再每批打开设置页；
    # 否则清掉旧凭证再重读。自动首聊不要求凭证（照写不拦），凭证在本批中途过期只影响记录里的核对时间。
    from .greeting_policy import ensure as ensure_greeting
    if rehearsal is None and not P.recommend.greeting_reusable(manager,job,session,case):
        session._boss_greeting=None
        if not await ensure_greeting(manager,job,session,case):return 'blocked'
    case=store.load(case['id'])
    pool=await P.recommend.open_list(session,case)
    if funnel is not None:funnel['cards']=max(funnel['cards'],len(pool or []))
    # Fix round 1：执行器给整批首聊定一个审阅额度（job['outreach_review_budget']，不超过每批上限），本批各次调用共用；没有额度的调用方（旧入口、单次调用）照旧每次抽一个。
    shared=isinstance(job.get('outreach_review_budget'),int)
    reviewed=rejected=failed=0;index=0;review_limit=max(0,job['outreach_review_budget']) if shared else _review_budget(db,P.platform)
    from . import screening
    from .job_sourcing import must_haves_revision

    async def move_on(case,card):
        """放下当前这一位：停留片刻后关弹层，在当前列表接着看；确认不了就重新进入推荐列表。返回 (pool,index)。"""
        # 像人一样在资料上停留一段右偏分布的随机时长再离开，避免“打开即关闭”的固定节奏。
        await asyncio.sleep(lognormal(7,0.5,2.5,25))
        await manager.checkpoint(job)
        # 优先像真人一样关闭弹层、在当前列表接着往下看，避免每跳过一位都整页重载并重新筛选；
        # 只有确认弹层已关闭且仍是本岗位普通推荐时才继续，否则退回重新进入推荐列表。
        fresh_cards=None
        if await P.recommend.close_profile(session):
            try:
                await P.recommend.verify_list(session,P.recommend.job_identity(case),case['job']['label'])
                fresh_cards=await P.recommend.read_cards(session)
            except SourcingError:
                fresh_cards=None
        if fresh_cards:
            ids=[x['geek_id'] for x in fresh_cards]
            say('已关闭资料弹层，在当前推荐列表继续')
            return fresh_cards,ids.index(card['geek_id'])+1 if card['geek_id'] in ids else 0
        say('未确认资料弹层已关闭，重新进入推荐列表')
        return await P.recommend.open_list(session,case),0

    def screening_record(**fields):
        """执行器记录上当天各岗位初筛连续失败次数（只保留当天）；成功时更新 last_ok_at 并清零。"""
        day=day_key();daily=job.get('screening_failures');counts=daily.get(day) if isinstance(daily,dict) else None
        counts=counts if isinstance(counts,dict) else {}
        entry=counts.get(case['id']) if isinstance(counts.get(case['id']),dict) else {'n':0}
        entry={**entry,**fields}
        if 'last_failed_at' in fields:entry['n']=int(entry.get('n') or 0)+1
        if 'last_ok_at' in fields:entry['n']=0
        job['screening_failures']={day:{**counts,case['id']:entry}}
        if hasattr(manager,'persist'):manager.persist(job)

    old_hits=0  # 打开详情后比对出是旧账号联系过的人：与初筛不符合一样算“这一批看过的都不能联系”
    def screened_out():
        return reviewed>0 and rejected+failed+old_hits==reviewed
    # 12-12 账号交接（设计 §5.7）：旧账号联系过的人不再首聊。名单覆盖本平台所有岗位，一批读一次：放在本批的计数器里（只在内存，不写进记录），
    # 同一批的多次调用共用；没有计数器的调用（演练、单次调用）每次调用读一次。日志只记岗位、候选人编号与命中方式。
    from . import account_handover as AH
    if funnel is not None and 'old_people' in funnel:old_people=funnel['old_people']
    else:
        old_people=_handed_over_list(store,db,P.platform)
        if funnel is not None:funnel['old_people']=old_people
    def old_account(cid,by):
        log('action',type='handed_over_contact',platform=P.platform,case_id=case['id'],candidate_id=cid,by=by,actor='executor')
        if by=='card':skip(cid,'旧账号联系过')  # 打开过详情的已算进 opened，不再记成卡片跳过
    while index<len(pool):
        card=pool[index];index+=1
        if funnel is not None:funnel['left']=len(pool)-index  # 这张之后还没看的卡片数
        await manager.checkpoint(job)
        case=store.load(case['id']);cid=P.candidate_prefix+card['geek_id']
        c=case['candidates'].get(cid)
        if any(card.get('platform_label','').startswith(h['prefix']) for h in case.get('identity_holds',[]) if h.get('prefix')):skip(cid,'身份暂缓中');continue
        # 12-07 现场：同一岗位先后给同姓的人打招呼，“我发起的”里分不清是哪一条。本岗位还有同姓的招呼没对上时先不联系这一位，等前一条对上。
        if FM and FM.surname_pending(case,card.get('platform_label')):skip(cid,'同姓的招呼还没对上，先等一轮');continue
        if card.get('contact_label')!='打招呼':skip(cid,'已沟通或不可联系');continue
        if '暂不考虑' in card.get('availability',''):skip(cid,'求职状态暂不考虑');continue
        # 开详情前：卡片编号在名单里（省下看资料额度）；之前打开详情比对出是旧账号联系过的人（handed_over_match）也不再打开。
        if AH.card_seen(old_people,card['geek_id']):old_account(cid,'card');continue
        if c and c.get('handed_over_match'):skip(cid,'旧账号联系过');continue
        if c and (c['status'] in TERMINAL or c.get('conversation') or any(m['status'] in ('sending','sent','delivery_unknown')+FIRST_CONTACT_SETTLED for m in c['outbox'])):skip(cid,'已有沟通记录');continue
        if rehearsal is not None and c and c.get('rehearsal_seen_at'):skip(cid,'之前的演练已看过');continue
        terms=case.get('execution',{}).get('outreach_terms',[])
        if terms and not any(t in (card.get('summary','')+' '+card.get('work_history','')) for t in terms):skip(cid,'卡片不含职业关键词');continue
        # 刚被判定暂不联系或决策暂缓的候选人，冷却期内不再打开详情，直接看下一张卡片。
        from .decision_runtime import hold_pending
        if c and (c.get('decision_wait_until',0)>time.time() or hold_pending(c)):skip(cid,'冷却或决策暂缓中');continue
        if (getattr(session,'_outreach_set_aside',None) or {}).get(card['geek_id'],0)>time.time():skip(cid,'资料变化后先放下');continue
        # 按当前必须项版本已判为不符合的人不再打开资料；必须项改动后版本变化，会重新初筛。
        must=(case.get('job_sourcing') or {}).get('must_haves') or []
        if must and c and (c.get('screening') or {}).get('revision')==must_haves_revision(must) and c['screening'].get('outcome')=='reject':skip(cid,'按当前必须项已判不符合');continue
        # 每批最多评估若干位，避免连续跳过时长时间浏览详情、反复调用模型。
        if reviewed>=review_limit:
            if funnel is not None:funnel['left']+=1  # 这张还没看
            return 'screened_out' if screened_out() else 'blocked'
        if views_left is not None:
            if views_left<=0:return views_exhausted()
            views_left-=1
        reviewed+=1
        if funnel is not None:funnel['opened']+=1
        if shared:job['outreach_review_budget']-=1
        try:
            await P.recommend.open_profile(session,card['geek_id'],P.recommend.job_identity(case),case['job']['label'])
        except ProfileChanged as exc:
            if rehearsal is None:
                await _set_aside_changed_profile(manager,job,session,case['id'],cid,exc);return 'blocked'
            # 演练：只放下这一位，接着看下一位。
            await _set_aside_changed_profile(manager,job,session,case['id'],cid,exc,rehearsal=True)
            note(cid,card_outcome='资料核对时变化，已放下',reason=str(exc)[:120])
            pool,index=await move_on(store.load(case['id']),card);continue
        opened_at=time.time();note(cid,card_outcome='已打开详情')
        case=store.load(case['id']);c=case['candidates'].get(cid)
        if not case.get('autonomy',{}).get('enabled') or case['autonomy']['revision']!=policy_revision:return 'blocked'
        if c and c['status'] in TERMINAL:return 'blocked'
        profile={**card,'display_name':c['profile'].get('display_name') if c else '候选人 '+str(len(case['candidates'])+1),
                 'job_id':P.recommend.job_identity(case),'source_channel':'recommend','review_card_sha256':P.recommend.card_fingerprint(card)}
        c=store.add_candidate(case,cid,P.recommend.RECOMMEND_URL,profile)
        previous_review=c.get('profile_reviewed_at');c['profile_reviewed_at']=time.time()
        if rehearsal is not None:c['rehearsal_seen_at']=time.time()  # 下一次演练跳过，避免重复留下“已查看”
        store.save(case)
        if any(m['status'] in ('draft','approved') for m in c['outbox']):
            store._invalidate(c)
            store.audit(case,'draft_superseded',candidate_id=cid,reason='新的只读核对替换尚未发送的旧草稿')
        must=(case.get('job_sourcing') or {}).get('must_haves') or []
        if must:
            # 首聊前初筛：用 open_profile 已读到的经历概览，脱敏后逐条对照必须项；任何失败只放下这一位。
            overview=(getattr(session,'_boss_recommend_detail',None) or {}).get('overview') or ''
            name=c['profile'].get('display_name','候选人')
            try:
                result=await screening.screen(manager,case,c,overview)
            except Exception as exc:
                reason=str(exc)[:60] if isinstance(exc,screening.ScreeningUnavailable) else '初筛出错：'+type(exc).__name__
                failed+=1
                if views_left is not None:views_left+=1
                case=store.load(case['id']);c=store.candidate(case,cid)
                c['decision_wait_until']=time.time()+jitter(1800)
                # 初筛没做成不算这一位今天的审阅，模型故障不消耗打开资料额度。
                if previous_review is None:c.pop('profile_reviewed_at',None)
                else:c['profile_reviewed_at']=previous_review
                store.save(case)
                screening_record(last_failed_at=time.time(),reason=reason)
                log('state',type='precontact_screening_unavailable',case_id=case['id'],candidate_id=cid,actor='executor',reason=reason)
                note(cid,screening='初筛暂不可用：'+reason)
                say(f'初筛暂不可用（{reason}），先放下这一位')
                pool,index=await move_on(case,card);continue
            screening_record(last_ok_at=time.time())
            case=store.load(case['id']);c=store.candidate(case,cid);c['screening']=result
            note(cid,screening={'outcome':result['outcome'],'items':result['items']})
            if result['outcome']=='reject':
                rejected+=1
                if funnel is not None:funnel['rejected']+=1
                store.audit(case,'precontact_screening',candidate_id=cid,outcome='reject',items=result['items'])
                texts={str(v['id']):v['text'] for v in must}
                miss=next((i for i in result['items'] if i['verdict']=='unmet'),{})
                unmet=texts.get(miss.get('id'),'') or miss.get('evidence','')
                note(cid,reason='不符合必须项'+(f'：{unmet}' if unmet else ''))
                say(f'{name} 不符合本岗位必须项'+(f'（{unmet}）' if unmet else '')+'，不开聊，继续查看下一张推荐卡片')
                pool,index=await move_on(case,card);continue
            store.save(case)
        # 11-26 管理员决定“照写不拦”：首聊记录用本任务的问候语；BOSS 实际发出的是该岗位现有招呼语（写入成功时二者一致）。
        text=pick_greeting(case,cid,liepin_greetings.texts(manager.db)) if LC is not None else greeting_text(case)
        if not text and rehearsal is None:raise SourcingError('任务尚未配置首聊话术')  # 演练不发送，招呼语读自平台设置（run_outreach_rehearsal）
        from .decision_runtime import initial_contact_decision
        harness_id=await initial_contact_decision(manager,job,case,c)
        # False：仅跳过这一位（模型选择暂不联系）；None：全局条件不满足，结束本批。
        if harness_id is False:
            # 被跳过者的资料弹层仍打开，直接打开下一位会被收件人一致性校验拦截，须先关闭弹层；
            # 被跳过者处于冷却期，重新遍历时会在上方被过滤。
            if rehearsal is not None:note(cid,decision='wait',reason=_harness_reason(store,case['id'],cid,opened_at) or '冷却或决策暂缓中')
            say(c['profile'].get('display_name','候选人')+' 暂不联系，继续查看下一张推荐卡片')
            pool,index=await move_on(case,card)
            continue
        if not harness_id:
            if rehearsal is not None:
                note(cid,decision='undecided',reason='Harness 决策未完成或条件不满足（暂缓记录见岗位）')
                rehearsal['stop']='模型决策未完成'
            # 12-02 15:43：决定被挡下（计划、授权等全局条件）就结束本批，猎聘把这位的详情标签页关掉，不留在执行浏览器里。
            elif LC is not None:await _close_detail_quietly(P,session,None)
            return 'blocked'
        # 打开详情、Harness 决定联系之后，起草与占位之前：与名单做本机身份比对（只从会话导入、没有卡片编号的旧候选人靠这一道），对上就不联系、看下一位。
        if old_people and AH.same_person(old_people,P.platform,c['profile']):
            case=store.load(case['id']);c=store.candidate(case,cid);c['handed_over_match']={'at':time.time(),'by':'profile'};store.save(case)
            old_hits+=1;old_account(cid,'profile');note(cid,decision='skip',reason='旧账号联系过')
            pool,index=await move_on(case,card);continue
        if rehearsal is not None:
            # 演练停在发送前：记下 Harness 的决定，关详情，看下一位；不写草稿、不授权、不创建开聊适配、不占位。
            note(cid,decision='contact',reason=_harness_reason(store,case['id'],cid,opened_at))
            pool,index=await move_on(store.load(case['id']),card)
            continue
        case=store.load(case['id']);c=store.candidate(case,cid)
        if not case.get('autonomy',{}).get('enabled') or case['autonomy']['revision']!=policy_revision:return 'blocked'
        if LC is not None:
            if greeting_refused(text):
                await P.recommend.close_detail(session);return 'blocked'
            if manual:
                # 设计 4.3 人工第一次：不建开聊页面动作、不授权、不占发送、不点任何按钮；记一条等管理员代点的首聊记录（招呼语原文、绑定职位、简历标识、详情页地址），
                # 关详情，待办由 attention.reconcile 生成。简历标识取详情页地址里的 res_id_encode（open_profile 已核对与卡片一致），不另读页面。
                detail=getattr(session,'_boss_recommend_detail',None) or {};name=c['profile'].get('display_name','候选人')
                message=store.draft(case,cid,'first_contact',text)
                admin_task={'job_title':str((case.get('platform_job') or {}).get('title') or case['job']['label']),'greeting':text,
                            'resume_no':str(detail.get('res_id_encode') or card['geek_id']),'detail_url':str(getattr(detail.get('page'),'url','') or '')}
                store._message(store.candidate(case,cid),message['id']).update(status='admin_pending',admin_pending_at=time.time(),admin_task=admin_task,harness_decision_id=harness_id)
                store.audit(case,'first_contact_admin_pending',candidate_id=cid,message_id=message['id'],harness_decision_id=harness_id,reason='人工阶段：系统不点击，等管理员在猎聘上亲手打一次招呼')
                log('action',type='liepin_first_contact',step='admin_pending',actor='system',reason='manual_phase',platform=P.platform,case_id=case['id'],candidate_id=cid,status='admin_pending')
                manager.event(job,'step',f'{FIRST_CONTACT_HANDED}：{name}（岗位「{case["job"]["label"]}」）已逐条核对、Harness 决定联系；系统没有点击任何按钮、没有发出消息，已生成待办请管理员亲手打一次招呼，之后不再开首聊批次，回复和追聊照常')
                await P.recommend.close_detail(session)
                return 'handed_to_admin'
            # 一次猎聘开聊最多 LC.ACTION_NEED 次页面点击：余量不够就不起草、不占位，免得点到一半被预算拦下。
            if not manager.account_execution.budget_headroom(LC.ACTION_NEED,**ekw):
                log('state',type='action_budget_wait',case_id=case['id'],actor='executor',reason='action_budget',stage='first_contact',need=LC.ACTION_NEED)
                manager.event(job,'step',f'首聊暂缓：本小时或今天剩下的页面操作不够一次{P.label}开聊（最多 {LC.ACTION_NEED} 次点击），没有起草、没有点击；预算恢复后系统自行继续，不需要处理')
                await P.recommend.close_detail(session);return 'blocked'
        message=store.draft(case,cid,'first_contact',text)
        decision={'reason':'普通推荐卡片；仅依据本岗位要求与职业关键词相关的职业记录发起了解，不作录用决定',
                  'card_sha256':P.recommend.card_fingerprint(card),'job_revision':case['job']['revision'],'harness_decision_id':harness_id}
        store.authorize_automation(case,cid,message['id'],decision=decision)
        adapter=P.recommend.BossRecommendContact(session,require_greeting_proof=False)
        # 猎聘开聊页面动作确定没发出的结果（BOSS 没有，空元组什么都不接）：已沟通过、弹窗与岗位记录对不上；占位之后再加上点击前发现详情页变了。
        refused=(LC.AlreadyContacted,LC.ContactSetupMismatch) if LC is not None else ()
        refused_after_claim=refused+(ProfileChanged,LC.NotSubmitted) if LC is not None else ()  # 12-20 issue #42：点“立即开聊”之前出的单条问题
        try:
            proof=await adapter.prepare(case,c,message)
            await adapter.configure(case['job']['label'],text)
            await adapter.candidate(proof['geek_id'],proof['job_id'])
        except ProfileChanged as exc:
            # 还没占用发送，草稿未写入平台。
            if LC is not None:await P.recommend.close_detail(session)  # 详情是另一个标签页，先关掉再放下这一位
            await _set_aside_changed_profile(manager,job,session,case['id'],cid,exc);return 'blocked'
        except refused as exc:
            if not await not_sent(exc,message['id'],cid):return 'blocked'
            pool,index=await move_on(store.load(case['id']),card);continue
        # 11-28 第二批 D：准备过程的最后一次页面操作可能刚用完页面预算（或任务刚暂停）；占位前再核一次，免得打招呼点击被拒却记成回执未知。
        if job.get('account_runner') and not manager.account_execution.can_send(case['id'],**ekw):
            if LC is not None:await P.recommend.close_detail(session)  # fix round 1：猎聘的详情是另一个标签页，不留着
            return 'blocked'
        case=store.load(case['id']);store._message(store.candidate(case,cid),message['id'])['pre_send_history_ids']=[]
        store.save(case);store.claim_send(case,cid,message['id'],run_id=job.get('id'))
        try:
            submission=await adapter.contact_once(proof)
        except ActionBudgetExhausted:
            # 11-28 二批终审：打招呼点击在 _act 里被页面预算拒绝，一定没点出去：按点击前中止释放占位，不记回执未知，结束本批。
            current=store.load(case['id']);store.abort_send(current,cid,message['id'],'action_budget');store.save(current)
            manager.event(job,'step','页面操作已达上限，本次未点击打招呼、没有发出任何消息；结束本批，预算恢复后再继续首聊')
            if LC is not None:await P.recommend.close_detail(session)
            return 'blocked'
        except refused_after_claim as exc:
            if not await not_sent(exc,message['id'],cid):return 'blocked'
            pool,index=await move_on(store.load(case['id']),card);continue
        except BaseException as exc:
            current=store.load(case['id']);target=store.candidate(current,cid)
            store._message(target,message['id'])['status']='delivery_unknown';target['status']='delivery_unknown'
            store.audit(current,'delivery_unknown',candidate_id=cid,message_id=message['id'],note='开聊过程被中断，不重试')
            if LC is not None:await _close_detail_quietly(P,session,exc)
            raise
        if LC is not None:hold(None)  # 开聊弹窗里的职位和打招呼语这次核对通过：清掉之前“对不上”的记录
        if submission.get('greeting_adopted'):
            # 12-11 issue #1（管理员决定）：弹窗里没有与岗位记录全等的一句，用了猎聘上选中的那一句。起草原文不改，实际发出的记在 sent_text
            # （回执不明也记：可能已发出），“我发起的”对会话按它比；岗位记录跟着平台走，不放下岗位、不生成待办。
            current=store.load(case['id']);target=store.candidate(current,cid);sent=submission['greeting_adopted']
            store._message(target,message['id'])['sent_text']=sent;current['platform_greeting_text']=sent
            store.audit(current,'first_contact_greeting_adopted',candidate_id=cid,message_id=message['id'],reason='猎聘开聊弹窗里没有与岗位招呼语全等且唯一的一条，按平台规则用了弹窗里选中的那一句')
            store.save(current)
            log('action',type='first_contact_greeting_adopted',case_id=case['id'],candidate_id=cid,platform=P.platform)
        case=store.load(case['id']);c=store.candidate(case,cid)
        # 12-02 Task 4 复核：猎聘点了“立即开聊”还不够，详情页按钮变成“继续沟通”（回执第一步）才记为已提交；否则回执不明、不重试。
        turned=LC is None or submission.get('button_after')==LC.CONTINUE
        if not submission.get('click_completed') or not turned:
            store._message(c,message['id'])['status']='delivery_unknown';c['status']='delivery_unknown'
            store.audit(case,'delivery_unknown',candidate_id=cid,message_id=message['id'],note='开聊点击未正常返回，不重试' if not submission.get('click_completed') else '已点“立即开聊”，详情页按钮没有变为“继续沟通”，不重试')
            if LC is None:manager.event(job,'step','首聊点击未正常完成，结束本批并返回收件检查')
            else:
                manager.event(job,'step',P.label+'首聊没有看到“已发出”的页面回执（'+('开聊弹窗没有正常走完' if not submission.get('click_completed') else '点了“立即开聊”后按钮没有变为“继续沟通”')+'），本次消息回执未核实；不重发，结束本批并返回收件检查')
                await P.recommend.close_detail(session)
            return 'blocked'
        c['harness_memory']=[{'action':'contact','result':'submitted'}]
        store.confirm_delivery(case,cid,message['id'],{'evidence':'目标岗位和候选人已核验，打招呼点击正常返回' if LC is None else '绑定职位、打招呼语和候选人已核验，点“立即开聊”后详情页按钮变为“继续沟通”',
                              'delivery_status':'submitted'},submission_only=True)
        if LC is not None:await P.recommend.close_detail(session)  # 设计 4.1 第 11 步：关详情标签
        return 'contacted'
    if funnel is not None:funnel['left']=0  # 列表上的卡片都过了一遍
    return 'screened_out' if screened_out() else 'no_candidates'


def _harness_reason(store,case_id,cid,since):
    """本次打开详情之后 Harness 对这一位的决定理由（岗位审计 harness_decision）；没有（冷却、暂缓未问模型）返回空字符串。"""
    for entry in reversed(__import__('cloakup.case_audit',fromlist=['x']).entries(store.load(case_id),store.db,since=since)):
        if entry.get('kind')=='harness_decision' and entry.get('candidate_id')==cid:return str(((entry.get('details') or {}).get('proposal') or {}).get('reason') or '')[:200]
    return ''


# 11-30 猎聘外联演练 Task 6：每批演练最多打开几份详情（只能调小）。
REHEARSAL_PROFILES = 3
# 终审 Important 2：开批前本小时和今天至少还剩这么多次页面操作（填条件、勾选、搜索约 15 次，3 份详情各开关 2–3 次，读打招呼语 2–3 次），
# 不按通用的 ACTION_HEADROOM（10 次）算，免得做到一半被拦。只能调大。
REHEARSAL_ACTION_NEED = 30


def _rehearsal_blocker(manager,case,P,views_left):
    """开批前的业务条件（不碰页面）：不满足返回给管理员看的原因，代办按失败记。页面预算不在这里（_rehearsal_room，有类型的等待）。"""
    from .decision_runtime import plan_context
    if (case.get('platform') or 'boss')!=P.platform or (case.get('platform_job') or {}).get('platform')!=P.platform:return '岗位不是本平台已绑定职位的岗位，演练不开批；请先在岗位页绑定职位'
    if not case.get('autonomy',{}).get('enabled'):return '岗位没有开启自动沟通，演练不开批（Harness 不做决定）；请先开启后再演练'
    if not (case.get('job_sourcing') or {}).get('must_haves'):return '岗位还没有生效的必须项，演练不开批；请在岗位页核对并保存必须项后再演练'
    from .facts import facts_missing
    if facts_missing(case):return '岗位还没有保存脱敏岗位事实，演练不开批；请在任务的“岗位与事实”里核对并保存后再演练'
    if not plan_context(manager,case['id']):return '岗位所在任务还没有生效的任务计划，演练不开批；请在规划端为任务发起规划并确认后再演练'
    if views_left is None or views_left<=0:return f'今天打开详情已到上限（每天最多 {job_quota.view_cap(getattr(manager,"db",None),P.platform)} 份，按岗位分），演练不开批；明天再演练'
    return None


def _rehearsal_room(manager,env):
    """终审 Important 5：开批前页面预算不够是有类型的等待（ActionBudgetExhausted：代办放回排队、不记失败、不出待办），预算恢复后执行器在安全点重做。
    本小时整页跳转至少剩 NAVIGATE_HEADROOM 次，页面操作本小时和今天都至少剩 REHEARSAL_ACTION_NEED 次。"""
    from .account_execution import _budget_clock
    account=getattr(manager,'account_execution',None);kw=_env_kw(env)
    navigate=getattr(account,'navigation_room',None)
    if navigate is not None and not navigate(NAVIGATE_HEADROOM,**kw):raise ActionBudgetExhausted('navigate',_budget_clock(time.time())[2])
    short=getattr(account,'budget_shortfall',None)
    hit=short(REHEARSAL_ACTION_NEED,**kw) if short is not None else None
    if hit:raise ActionBudgetExhausted(hit[0],hit[1],need=REHEARSAL_ACTION_NEED)


def _budget_used(manager,env):
    budget=getattr(getattr(manager,'account_execution',None),'action_budget',None)
    if not budget:return None
    used=budget(**_env_kw(env));return used.get('day_used',0),used.get('navigate_used',0)


def _title_key(text):
    """职位名比对用：去掉空白和标点、不分大小写（猎聘“按职位设置”里的职位名可能多空格或带标点）。"""
    return re.sub(r'[\W_]+','',str(text or '')).lower()


def _rehearsal_greeting_note(greetings,title,why=None):
    """招呼语来自猎聘预存设置，系统不撰写：本职位在“按职位设置”里有就用它，否则用选中的通用打招呼语。
    终审 Minor 9：没读出来写“未能确定招呼语”；读到了但没有可用的写“没有预存招呼语”；“按职位设置”是读到了没设置（{}）、没有本职位，还是没读出来，写清楚。"""
    if not greetings:return '未能确定招呼语'+(f'（{why}）' if why else '')
    by_job=greetings.get('by_job');selected=greetings.get('selected')
    if isinstance(by_job,dict):
        hit=[text for name,text in by_job.items() if _title_key(name)==_title_key(title)]
        if len(hit)==1:return '将用“按职位设置”里本职位的打招呼语：'+hit[0]
    where='“按职位设置”没读出来' if by_job is None else '“按职位设置”里没有设置任何职位' if not by_job else '“按职位设置”里没有本职位'
    if selected:return f'将用选中的通用打招呼语（{where}）：'+selected
    if by_job is None:return f'未能确定招呼语（{where}，通用打招呼语没有选中的一条）'
    return f'没有预存招呼语（{where}，通用打招呼语也没有选中的一条）'


def _rehearsal_greeting_hint(case,greetings,common=()):
    """12-02 猎聘第 3b 批 Task 5（设计 4.0）：首聊按岗位记录的首聊话术原文在开聊弹窗里找全等的一条。演练读到的平台打招呼语里没有一条与它全等时加一句提示
    （只作提示，不作为开聊依据）；平台设置没读出来、岗位没有记录话术时不提示。比对前去掉空白。"""
    if not greetings:return ''
    if not case.get('desired_greeting'):  # 12-26：没有单独的首聊语，正式首聊先用通用首聊语
        return '；岗位没有单独填首聊语，正式首聊时先在通用首聊语里选一句，猎聘没有预存这一句才照用弹窗里选中的' if common else ''
    from .greeting_policy import render
    try:want=render(case['desired_greeting'],case)
    except ValueError:want=case['desired_greeting']
    flat=lambda text:re.sub(r'\s+','',str(text or ''))
    seen=[greetings.get('selected'),*((greetings.get('by_job') or {}).values())]
    if any(flat(text)==flat(want) for text in seen if text):return ''
    return '；岗位记录的招呼语在猎聘上找不到，首聊时会被放下（这里只比对了选中的通用打招呼语和“按职位设置”里的各条；请让岗位的首聊话术与猎聘上预存的打招呼语原文完全一致）'


def _budget_ended(exc,opened):
    """终审 Important 2：结束原因按 exc.scope 说清是整页跳转还是页面操作的余量用完。"""
    what='本小时整页跳转' if exc.scope=='navigate' else ('今天' if exc.scope=='day' else '本小时')+'页面操作'
    return f'{what}余量用完，已看 {opened} 位'


async def run_outreach_rehearsal(manager,job,session,record):
    """11-30 猎聘外联演练 Task 6：管理员登记的一批演练（浏览器代办 outreach_rehearsal，执行器安全点做）。真实走首聊链路到 Harness 决定为止：
    定条件搜索、读卡片、打开最多 REHEARSAL_PROFILES 份详情、初筛、Harness 决定；停在发送前，不写草稿、不授权、不开聊、不占位。
    结束时还在找人页就直接去读打招呼语（读完回沟通页，共 2 次整页跳转），读不了再收尾回沟通页（关详情 + 最多 1 次整页跳转，不被预算拦下），
    写岗位审计 outreach_rehearsal。开批前业务条件不满足抛单条问题（代办记失败、不碰页面）；开批前页面预算不够抛 ActionBudgetExhausted（放回排队）。
    批中预算用完、定条件的模型暂不可用正常结束本批并写记录；任务暂停、休息、时段结束（_act 按 active_case_id 拒绝）按提前结束写记录，只关详情、不再跳转；
    页面级问题写记录后照常抛出（任务停止）；取消时尽量关掉详情后向上传。返回摘要。"""
    from . import screening
    store=manager.cases;P=adapter_of(session);env=P.environment_id;ekw=_env_kw(env)
    case=store.load(record['case_id'])
    task=effective_task(manager.db,case['id'])
    views_left=job_quota.views_remaining(store,task,case['id'],day_key(),**job_quota.level_kw(manager.db,P.platform)) if task else None
    reason=_rehearsal_blocker(manager,case,P,views_left)
    if reason:
        log('state',type='outreach_rehearsal',step='refused',case_id=case['id'],errand_id=record['id'],actor='admin',reason=reason)
        raise SourcingError(reason,error_level='item',error_code='rehearsal_precondition')
    try:_rehearsal_room(manager,env)
    except ActionBudgetExhausted as exc:
        log('state',type='outreach_rehearsal',step='budget_wait',case_id=case['id'],errand_id=record['id'],actor='system',reason='action_budget',scope=exc.scope)
        raise
    label=case['job'].get('label') or case['id'][:8];limit=min(REHEARSAL_PROFILES,views_left)
    before=_budget_used(manager,env)
    P.recommend.reset(session)
    rec={'people':[]};error=None;page=False;ended=None;budget_exc=None
    manager.event(job,'step',f'开始首聊演练：岗位「{label}」，最多打开 {limit} 份详情；只读页面，不开聊、不发送')
    log('action',type='outreach_rehearsal',step='started',case_id=case['id'],errand_id=record['id'],actor='admin',reason='管理员登记的首聊演练',limit=limit)
    job['outreach_review_budget']=limit
    # 终审 Important 4：演练期间当前岗位就是本岗位：_act 每次页面动作都核对暂停、休息、执行时段（与首聊批次相同），结束后恢复原值。
    had_active='active_case_id' in job;prior_active=job.get('active_case_id');job['active_case_id']=case['id']
    try:
        outcome=await first_contact(manager,job,session,case,rehearsal=rec)
    except ActionBudgetExhausted as exc:
        outcome='budget';budget_exc=exc
    except screening.ScreeningUnavailable as exc:
        outcome='screening';ended='初筛或模型暂不可用：'+str(exc)[:80]
    except asyncio.CancelledError:
        # 终审 Minor 11：停止（取消）不自动重做：代办按“已取消”记失败（browser_errands._run_one）；这里尽量关掉自己开的详情标签页。
        log('state',type='outreach_rehearsal',step='cancelled',case_id=case['id'],errand_id=record['id'],actor='system',reason='cancelled')
        with contextlib.suppress(Exception):await P.recommend.close_detail(session)
        raise
    except Exception as exc:
        page=isinstance(exc,PlatformRiskNotice) or (isinstance(exc,SourcingError) and exc.error_level=='page')
        if not page and isinstance(exc,SourcingError) and not manager.account_execution.can_send(case['id'],budget=False,**ekw):outcome='stopped'
        else:
            outcome='error';error=exc
            ended=('页面问题，任务停止：' if page else '未完成：')+(str(exc)[:80] or type(exc).__name__)
    finally:
        job.pop('outreach_review_budget',None)
        if had_active:job['active_case_id']=prior_active
        else:job.pop('active_case_id',None)
    opened=sum(p['card_outcome']=='已打开详情' for p in rec['people']);contact=sum(p['decision']=='contact' for p in rec['people'])
    if outcome=='budget':ended=_budget_ended(budget_exc,opened)
    elif outcome=='stopped':ended=f'任务暂停、执行器休息或执行时段结束，演练提前结束，已看 {opened} 位'
    elif outcome=='views_exhausted':ended=f'今天打开详情已到上限，已看 {opened} 位'
    elif ended is None:ended=f'{rec["stop"]}，已看 {opened} 位' if rec.get('stop') else '完成' if opened else '没有可看的人'
    greetings=None;why=None
    def page_problem(exc):
        nonlocal error,page,ended
        if isinstance(exc,PlatformRiskNotice) or (isinstance(exc,SourcingError) and exc.error_level=='page'):error=error or exc;page=True;ended='页面问题，任务停止：'+str(exc)[:80];return True
        return False
    if page:why='本批没有正常结束，这次没读打招呼语'
    elif outcome=='stopped':
        # 不能再操作页面：只关掉自己开的详情标签页（收尾），不跳转、不读打招呼语；执行器恢复后自己回沟通页。
        why='任务暂停或不在执行时段，这次没读打招呼语'
        try:
            await P.recommend.close_detail(session)
            await _close_search_list(P,session,'rehearsal_end')  # 12-13 日报：找人标签页也关掉，切回沟通页标签页（不跳转）
        except Exception as exc:page_problem(exc)
    else:
        # 终审 Important 1：还在找人页就先读打招呼语（找人页 → 打招呼语页 → 沟通页），读不了再收尾回沟通页；预算用完或没正常结束就不读。
        if error is None and outcome!='budget':
            try:greetings=await P.recommend.read_greetings(session)
            except ActionBudgetExhausted:why='整页跳转余量不够，这次没读打招呼语'
            except Exception as exc:
                if not page_problem(exc):why='读打招呼语未完成：'+(str(exc)[:60] or type(exc).__name__)
        else:why='本批预算用完，这次没读打招呼语' if outcome=='budget' else '本批没有正常结束，这次没读打招呼语'
        if not page:
            # 收尾：关详情、回沟通页（已在沟通页不跳转），照常计数、不被预算拦下；回不去不影响记录。
            try:await P.recommend.back_to_chat(session)
            except Exception as exc:
                if not page_problem(exc):log('state',type='outreach_rehearsal',step='return_failed',case_id=case['id'],errand_id=record['id'],error_type=type(exc).__name__)
    after=_budget_used(manager,env)
    budget={'actions':max(0,after[0]-before[0]),'navigations':max(0,after[1]-before[1])} if before and after else {'actions':None,'navigations':None}
    state=getattr(session,'_liepin_search',None);searches=[{k:s.get(k) for k in ('conditions','total','skipped')} for s in (state or {}).get('searches') or []] if isinstance(state,dict) else []
    title=(case.get('platform_job') or {}).get('title') or label
    note=_rehearsal_greeting_note(greetings,title,why)+_rehearsal_greeting_hint(store.load(case['id']),greetings,liepin_greetings.texts(manager.db))
    store.audit(store.load(case['id']),'outreach_rehearsal',at=time.time(),record_id=record['id'],searches=searches,people=rec['people'],greetings=greetings,greeting_note=note,budget=budget,ended=ended)
    summary=f'演练完成：搜索 {len(searches)} 次，看了 {opened} 位，建议联系 {contact} 位；未开聊、未发送'+('' if ended=='完成' else f'（{ended}）')
    log('action',type='outreach_rehearsal',step='finished',case_id=case['id'],errand_id=record['id'],actor='admin',reason=ended,searches=len(searches),opened=opened,contact=contact,budget=budget)
    if error is not None:raise error
    return {'summary':summary,'searches':len(searches),'opened':opened,'contact':contact,'ended':ended}


async def run_autopilot(manager,job,session):
    case_id=job['params']['case_id'];cycle=0
    while True:
        await manager.checkpoint(job)
        case=manager.cases.load(case_id)
        from .task_policy import boss_window_status as window_status
        # Fix round 1：没有时段设置的岗位也受执行时段上限约束；执行器休息期间同样只等。
        schedule=case.get('task_policy',{}).get('schedule') or {'enabled':False}
        if schedule:
            availability=window_status(schedule)
            rest=_duty(manager,'duty_rest',adapter_of(session).environment_id)
            if availability['allowed'] and rest:availability={'allowed':False,'next_at':rest}
            if not availability['allowed']:
                job.update(autopilot_stage='outside_window',active_case_id=None,next_check_at=availability['next_at'])
                manager.persist(job)
                await asyncio.sleep(1)
                continue
        if not job['params'].get('read_only') and not case.get('autonomy',{}).get('enabled'):
            return {'status':'succeeded','summary':'自动沟通已停止；浏览器和记录已保留。'}
        cycle+=1;job['autopilot_cycle']=cycle;job['autopilot_stage']='sync_history';manager.persist(job)
        job['active_case_id']=case_id
        try:
            count=await sync_and_follow(manager,job,session,case)
            case=manager.cases.load(case_id)
            if job['params'].get('new_contacts') and case.get('execution',{}).get('new_contacts',True) and not job['params'].get('read_only') and adapter_of(session).writes_enabled and adapter_of(session).outreach_enabled:
                job['autopilot_stage']='first_contact';manager.persist(job)
                await first_contact(manager,job,session,case)
        except SourcingError:
            current_schedule=manager.cases.load(case_id).get('task_policy',{}).get('schedule') or {'enabled':False}
            if not window_status(current_schedule)['allowed']:continue
            raise
        manager.event(job,'step',f'本轮已检查 {count} 条当前加载会话；没有新回复则等待，不连续追聊。')
        if not job['params'].get('continuous'):
            return {'status':'succeeded','summary':'沟通菜单同步与本轮推进完成；可查看候选人记录和完整审计。'}
        # 轮询间隔以配置值为中位数随机抖动，避免每轮准点回到会话页。
        interval=round(jitter(poll_seconds(case)))
        job.update(autopilot_stage='waiting_next_cycle',next_check_at=time.time()+interval)
        manager.persist(job)
        # Short chunks let pause/stop take effect without waiting for a full poll.
        for _ in range(interval):
            await asyncio.sleep(1);await manager.checkpoint(job)
            if not manager.cases.load(case_id).get('autonomy',{}).get('enabled'):
                return {'status':'succeeded','summary':'自动沟通已停止；窗口及会话记录已保留。'}


_run_single = run_autopilot


QUOTA_KIND='platform_quota'
# 12-22 现场（issue #64）：10:40 误读成 0（实际 50），当天只读一次，整天没有首聊。读到 0 先不作数，约 15 分钟后复核；连续两次都是 0 才算用完，之后约每 2 小时再看，当天最多再读这么多次。
QUOTA_ZERO_RECHECK=(900,7200,7200)
# 读一次额度：去首页一次、回沟通页一次，另留一次余量给本轮读列表。
QUOTA_NAVIGATIONS=3


# 12-02 猎聘第 3b 批 Task 7：级别升降的事件说法（daily_report.EVENT_RULES 按“首聊额度从每天”归类）。修正轮 1：降级要管理员核对（设计 6.3），结尾不同。
OUTREACH_LEVEL_REASONS={'clean_day':'{day} 首聊正常：没有风险提示、没有页面级暂停、回执不明不超过 1 条','delivery_unknown_two_days':'连续两天首聊回执不明超过 1 条'}
OUTREACH_LEVEL_ENDINGS={'delivery_unknown_two_days':'已生成待办，请核对'}
# 修正轮 2：已在第 1 级、连续两天回执不明时额度不再下调，但同样写事件、出待办（设计 6.3）。
OUTREACH_LEVEL_FLOOR='{label}首聊连续两天有多条回执不明，额度已是最低档（每天 {daily} 个），未再下调；已生成待办，请核对'


def outreach_day_facts(manager,platform,day):
    """12-02 猎聘第 3b 批 Task 7（设计 6.3）：day 这一天该平台的级别评定依据，只读。
    risk：从 day 起到评定这一刻，该平台有风险提示——成员记录 platform_risk（含一闪而过的、后来升级为硬风控的）、因风险提示暂停的状态历史、
    账号级冷静期记录 platform_risk_cooldown/<平台>、疑似风险字样 platform_risk_suspect/<平台>；别的平台的不算。
    修正轮 1：不只看 day 当天——被评的那天之后、评定之前出现的风险提示同样不让这一天升级。
    paused：当天该平台任务在首聊阶段被系统暂停（成员状态历史里 actor=system、stage=first_contact，workbench 暂停时写；存库，重启后仍在）。
    sent／unknown：当天系统自己发出（approval_actor=automation）的首聊里已确认发出、回执不明的条数，按点下去的时间算日子；管理员代点的不算。
    prev_unknown：前一评定日（级别文档的 last_evaluated_day）的回执不明条数。岗位只扫一遍，只看该平台的岗位。"""
    from .access import COOLDOWN_KIND
    from .account_execution import BOSS_ENV
    db=manager.db;A=adapter_for(platform)
    def stamp(at):return day_key(at) if isinstance(at,(int,float)) and not isinstance(at,bool) and at>0 else ''
    def on(at,which=day):return stamp(at)==which
    def since(at):return stamp(at)>=day
    def doc(kind,key):
        try:found=db.get(kind,key)
        except (FileNotFoundError,KeyError):return {}
        return found if isinstance(found,dict) else {}
    members=[m for m in manager.account_execution.members() if m.get('environment_id',BOSS_ENV)==A.environment_id]
    pauses=[h for m in members for h in m.get('history') or [] if h.get('actor')=='system' and h.get('status')=='paused']
    risk=(any(since(r.get('at')) or since(r.get('upgraded_at')) for r in [*((m.get('platform_risk') or {}) for m in members),doc(COOLDOWN_KIND,platform)])
          or platform=='boss' and any(since(account_incident.current(db).get(k)) for k in ('at','last_seen_at'))  # 12-24：账号异常以账号记录为准，任务记录没了也算
          or any(h.get('reason')=='platform_risk_notice' and since(h.get('at')) for h in pauses) or str(doc('platform_risk_suspect',A.state_key).get('day') or '')>=day)
    prev=doc(outreach_level.KIND,platform).get('last_evaluated_day') or '';sent=unknown=prev_unknown=0
    for case in manager.cases.list():
        if job_quota.case_platform(case)!=platform:continue
        for person in case['candidates'].values():
            for m in person.get('outbox') or []:
                if m.get('intent')!='first_contact' or m.get('approval_actor')!='automation' or m.get('status') not in ('sent','delivery_unknown') or handed_over(m):continue  # 12-12 终审 I-5：旧账号的首聊不算
                at=m.get('claimed_at') or m.get('sent_at')
                if m['status']=='sent':sent+=on(at)
                else:unknown+=on(at);prev_unknown+=bool(prev) and on(at,prev)
    return {'risk':bool(risk),'paused':any(h.get('stage')=='first_contact' and on(h.get('at')) for h in pauses),'sent':sent,'unknown':unknown,'prev_unknown':prev_unknown}


def _level_evaluated(platform):
    """这个平台现在评不评级别：要有级别表；猎聘还在首聊人工阶段（liepin_contact.LIEPIN_FIRST_CONTACT_AUTO=False）时不评，自动首聊开启当天从第 1 级起（设计 6.3）。"""
    if platform not in outreach_level.LEVELS:return False
    if platform!='liepin':return True
    from . import liepin_contact
    return bool(liepin_contact.LIEPIN_FIRST_CONTACT_AUTO)


def evaluate_outreach_level(manager,job,P,now=None):
    """12-02 猎聘第 3b 批 Task 7（设计 6.3）：执行器每天第一轮，对该平台“上一个有执行的日子”评一次首聊级别，然后记下今天有执行。
    两个日子都存在级别文档里（last_active_day、last_evaluated_day），重启、换运行记录后同一天不会再评；当天之后的各轮只看运行记录上的标记，不读库。
    没有级别表的平台（BOSS）和猎聘人工阶段直接返回，什么都不读不写。升降级写一条事件（降级另由 attention 生成待办）；写库与管理员的调整撞上时这一轮不评，下一轮再来。
    修正轮 1：这是只读写本机库的记账，出任何错都只记一条日志、跳过这一轮，不让执行器停下；平台风险提示和带类型的页面错误不在此列，照常上抛。
    返回评定结果 {'from','to','reason'}，没评返回 None。不碰页面。"""
    platform=P.platform
    if platform not in outreach_level.LEVELS:return None
    try:return _evaluate_outreach_level(manager,job,P,now)
    except (PlatformRiskNotice,SourcingError):raise
    except Exception as exc:
        name=type(exc).__name__
        if job.get('outreach_level_error')!=name:job['outreach_level_error']=name;log('error',type='outreach_level_bookkeeping',platform=platform,reason=name)
        return None


def _evaluate_outreach_level(manager,job,P,now):
    platform=P.platform;db=getattr(manager,'db',None);today=day_key(now if now is not None else time.time())
    if db is None or job.get('outreach_level_day')==today or not _level_evaluated(platform):return None
    result=None;day=outreach_level.pending_day(db,platform,today)
    if day:
        result=outreach_level.evaluate(db,platform,day,outreach_day_facts(manager,platform,day))
        if result['reason']=='conflict':return result   # 与管理员的调整同时写：下一轮再评
        # 事件在评定写成功后立刻写出：后面记“今天有执行”即使撞上，也不会漏掉这一条（那一天已评过，不会再评）。
        if result['to']!=result['from']:
            table=outreach_level.LEVELS[platform]
            manager.event(job,'step',f"{P.label or platform}首聊额度从每天 {table[result['from']-1].daily} 个调到 {table[result['to']-1].daily} 个（{OUTREACH_LEVEL_REASONS.get(result['reason'],result['reason']).format(day=day)}）；{OUTREACH_LEVEL_ENDINGS.get(result['reason'],'不需要处理')}")
            manager.persist(job)
        elif result['reason']=='delivery_unknown_two_days':
            manager.event(job,'step',OUTREACH_LEVEL_FLOOR.format(label=P.label or platform,daily=outreach_level.LEVELS[platform][result['to']-1].daily));manager.persist(job)
    try:outreach_level.mark_active(db,platform,today)
    except ValueError:return result   # 与管理员的调整同时写：今天的标记下一轮再记
    job['outreach_level_day']=today;job.pop('outreach_level_error',None)
    return result


async def read_platform_quota(manager,session,now=None):
    """11-29 猎聘第 2 批 Task 8：平台主动沟通额度每个平台每天最多读一次（只在执行器的一轮里、整页跳转余量 ≥ QUOTA_NAVIGATIONS 时），
    记在 platform_quota/<平台> = {day, used, total, remaining, read_at}。开始读之前先记下当天已读，读不到（None）也算读过，当天不再重读。
    读到 0 的例外：按 QUOTA_ZERO_RECHECK 复核（zero_reads 记连续读到几次 0，只读到一次的 job_quota 不当作用完，2026-12-22 issue #64）。
    页面模块没有 read_outreach_quota 的平台（BOSS）什么都不做。本批只记录和显示，不用于首聊（第 3 批）。返回新记录；没读返回 None。"""
    P=adapter_of(session);reader=getattr(P.jobs,'read_outreach_quota',None)
    if not callable(reader):return None
    at=now if now is not None else time.time();db=getattr(manager,'db',None);day=day_key(at)
    if db is None or not hasattr(db,'put'):return None
    try:last=db.get(QUOTA_KIND,P.platform)
    except FileNotFoundError:last=None
    zeros=0
    if isinstance(last,dict) and last.get('day')==day:
        zeros=int(last.get('zero_reads') or 0)
        if last.get('remaining')!=0 or zeros>len(QUOTA_ZERO_RECHECK) or at<(last.get('recheck_at') or 0):return None
    room=getattr(manager.account_execution,'navigation_room',None)
    if room and not room(QUOTA_NAVIGATIONS,now,**_env_kw(P.environment_id)):return None
    # 读额度要离开沟通页：先只读查一次草稿（跳转会丢掉输入框里未发送的文字）；有草稿或读不出来就不读、不记当天，下一轮再试。
    blocker=getattr(P.jobs,'chat_blocker',None)
    if callable(blocker):
        blocked=await blocker(session)
        if blocked:
            log('state',type='platform_quota',platform=P.platform,actor='executor',reason='chat_'+str(blocked),step='deferred');return None
    doc={'id':P.platform,'day':day,'used':None,'total':None,'remaining':None,'read_at':None,'attempted_at':time.time()}
    db.put(QUOTA_KIND,P.platform,doc)
    quota=await reader(session)
    if isinstance(quota,dict):doc.update({k:quota.get(k) for k in ('used','total','remaining')})
    doc['read_at']=time.time()
    if doc['remaining']==0:
        doc['zero_reads']=zeros+1
        if zeros<len(QUOTA_ZERO_RECHECK):doc['recheck_at']=at+jitter(QUOTA_ZERO_RECHECK[zeros])
    db.put(QUOTA_KIND,P.platform,doc)
    log('state',type='platform_quota',platform=P.platform,actor='executor',reason='zero_recheck' if zeros else 'daily_read',found=isinstance(quota,dict),remaining=doc['remaining'],zero_reads=doc.get('zero_reads'),recheck_at=doc.get('recheck_at'))
    return doc


def _raise_access_problem(manager,P,problem):
    """12-24 issue #86：BOSS 只读检查看到登录失效或要求验证（且这个环境登录成功过）：按账号异常处理，抛出 PlatformRiskNotice，由调用方停下任务。
    其他原因、别的平台、从没登录过的环境什么都不做，照原来的页面问题处理。"""
    if P.platform!='boss' or problem not in ACCESS_NOTICES.values():return
    db=getattr(getattr(manager,'account_execution',None),'db',None)
    if db is not None and account_incident.ever_logged_in(db):raise PlatformRiskNotice(access_notice(problem))


async def check_page_health(session):
    page=getattr(session,'page',None)
    if page is None:return None
    from . import page_health
    kind=page_health.kind_of(getattr(page,'url',''))
    if not kind:return None
    try:state=await page_health.heal(session,kind)
    except (asyncio.CancelledError,PlatformRiskNotice):raise
    except Exception as exc:
        from .logbook import log
        log('state',type='page_health',kind=kind,step='check_failed',reason=type(exc).__name__)
        return None
    page_health.raise_if_blank(state,kind)  # 12-24 issue #86：刷新 1 次仍空白，暂停整个 BOSS 任务
    return state


async def _chat_guard(session):
    """自愈后再用恢复核验的同一份只读检查确认沟通页：没有未发送的草稿、没有登录或验证、会话列表或编辑器读得到。返回问题原因或 None。"""
    page=getattr(session,'page',None);P=adapter_of(session)
    if not P.chat.is_chat_page(page):
        # 12-24 BOSS 现场（issue #86）：沟通页被换成验证页时先看页面内容再下结论；猎聘没有这项检查。
        look=getattr(P.chat,'off_chat_problem',None)
        return (await look(session) if look else None) or 'page_changed'
    try:state=await P.chat._settled_guard_state(page,session)
    except (asyncio.CancelledError,PlatformRiskNotice):raise
    except Exception:return 'editor_unavailable'
    if not isinstance(state,dict):return 'editor_unavailable'
    if state.get('login'):return 'login_required'
    if state.get('challenge'):return 'verification_required'
    if state.get('has_draft'):return 'draft_present'
    if state.get('unknown_dialog'):return 'unknown_dialog'  # 11-29 猎聘第 2 批 Task 7 修正轮 1：猎聘检查脚本读出的看不懂的弹窗（BOSS 的检查没有这一项）
    # 与 recover_chat_selection 一致：没读到草稿字段、或列表和编辑器都没有，视为无法核验编辑器。
    if 'has_draft' not in state or (not state.get('editor_count') and not state.get('chat_rows')):return 'editor_unavailable'
    # 12-13 Fix round 2：猎聘的找人页、简历详情在单独的标签页里；上面还是登录、验证或看不懂的弹窗时同样算没处理好（只读，同一份检查脚本）。
    side=getattr(getattr(P,'recommend',None),'tab_problem',None)
    return await side(session) if side else None


def _page_retry_delay(attempts):
    from .selection_recovery import PAGE_RETRY_SECONDS,PAGE_RETRY_MAX,PAGE_BACKOFF_SECONDS,PAGE_BACKOFF_MAX,PAGE_FAST_ATTEMPTS
    if attempts<PAGE_FAST_ATTEMPTS:return min(jitter(PAGE_RETRY_SECONDS),PAGE_RETRY_MAX)
    return min(jitter(PAGE_BACKOFF_SECONDS),PAGE_BACKOFF_MAX)


# 12-03 管理员（BOSS 来信积压，回复优先）：开一批首聊前，除 ACTION_HEADROOM 外再给收件和回复留这么多次页面操作。只能调大（更严）。
OUTREACH_INBOX_RESERVE=20
INBOX_FIRST_MESSAGE='收件因本小时页面操作不够还没读完，先处理来信，本轮不新增开聊；预算恢复后先回复，再按节奏首聊，不需要处理'


REPLY_FIRST_MESSAGE='还有候选人的来信没回，先回复，本轮不新增开聊；来信回完后再按节奏首聊，不需要处理'
# 12-10 BOSS 现场（管理员确认，设计 docs/superpowers/specs/2026-12-10-boss-reply-first-design.md）：登录恢复后的只读轮 13:48 结束，
# 各岗位下一次收件按约 20 分钟排，首聊却先开了三批，第一次可写收件在 14:15。只读轮之后约 1–2 分钟做一轮正常收件，
# 做完之前这个任务不开首聊批次；岗位一直做不了可写收件（如在选中恢复里）时最多等 INBOX_AFTER_RESTART_HOLD 秒。
INBOX_AFTER_RESTART_SECONDS=90
INBOX_AFTER_RESTART_HOLD=1800
INBOX_AFTER_RESTART_MESSAGE='恢复后的只读核对刚做完，先处理来信，本轮不新增开聊；收件做完后再按节奏首聊，不需要处理'


def restart_blocks_outreach(job,case_ids):
    """12-10（管理员确认）：重启后还没做完只读核对、要让整个任务先不首聊的岗位。还没轮到的照旧等；
    这次重启后已经试过（restart_readonly_tried）、仍卡在选中恢复里的不算——它只停自己的首聊（见 outreach_candidates_after_restart）。
    现场：一个没有首聊额度的岗位卡在选中恢复里，整个任务的首聊停了 84 分钟。"""
    from .selection_recovery import unresolved
    waiting=job.get('restart_readonly') or [];tried=job.get('restart_readonly_tried') or []
    return [cid for cid in case_ids if cid in waiting and not (cid in tried and unresolved(job,cid))]
def outreach_candidates_after_restart(job,case_ids):
    """本轮可以挑去首聊的岗位：只读核对没做完的、卡在选中恢复里的都不挑。"""
    from .selection_recovery import unresolved
    waiting=job.get('restart_readonly') or []
    return [cid for cid in case_ids if cid not in waiting and not unresolved(job,cid)]
def outreach_waits_for_inbox(job,case_ids,now=None):
    """这些岗位里有没有只读轮之后还没做过可写收件、且没等过头的（job['inbox_after_restart']：岗位 → 最晚等到的时刻）。只读。"""
    now=time.time() if now is None else now;pending=job.get('inbox_after_restart') or {}
    return any(pending.get(cid,0)>now for cid in case_ids)


def _reply_expected(person,case,platform='boss',now=None):
    """12-12：这位候选人有来信没回、而且系统接下来会回（“来信积压”和“从列表里滚出来”共用的口径）。只读。
    不算的：在暂缓或冷却中；超过 7 天没沟通、已交接、已转人工（12-08 现场，卡片类来信系统不自动回复）、
    有回执不明的消息（不重发、等回执）；下一步是等待、交接或停止沟通。"""
    from .decision_runtime import hold_pending
    from .followup import contact_stale
    now=time.time() if now is None else now
    if not _reply_due(person,platform):return False
    if person.get('decision_wait_until',0)>now or hold_pending(person,case):return False
    if contact_stale(person) or person.get('handoff') or person.get('manual_review') or unsettled(person):return False
    return next_step(person)['action'] not in ('wait','handoff','stop')


def _reply_backlog(manager,case_ids,platform='boss',now=None):
    """12-03 回复优先：这些岗位里有没有“有来信没回”且系统接下来会回的候选人（_reply_expected）。只读。
    12-07 现场：BOSS 自 12-03 起没开过首聊；12-08 现场：猎聘一上午没开首聊，挡住的是已转人工的卡片类来信和下一步是停止沟通的会话。"""
    now=time.time() if now is None else now
    for cid in case_ids:
        try:case=manager.cases.load(cid)
        except Exception:continue
        if any(_reply_expected(person,case,platform,now) for person in (case.get('candidates') or {}).values()):return True
    return False


def _inbox_reserve_room(manager,env='boss:default'):
    """开首聊批次前：本小时和今天都还剩至少 ACTION_HEADROOM + OUTREACH_INBOX_RESERVE 次页面操作（12-03 回复优先）。"""
    room=getattr(getattr(manager,'account_execution',None),'budget_headroom',None)
    return room is None or room(ACTION_HEADROOM+OUTREACH_INBOX_RESERVE,**_env_kw(env))


def _page_room(manager,env='boss:default'):
    """11-28 二批终审：本小时和今天都还剩至少 ACTION_HEADROOM 次页面操作；首聊批次、页面自愈开始前核对，免得做到一半被预算拦下。"""
    account=getattr(manager,'account_execution',None)
    room=getattr(account,'budget_headroom',None);navigate=getattr(account,'navigation_room',None)
    # 11-28 警告后降强度：本小时整页跳转剩下不到 NAVIGATE_HEADROOM 次也不开始。
    return (room is None or room(ACTION_HEADROOM,**_env_kw(env))) and (navigate is None or navigate(NAVIGATE_HEADROOM,**_env_kw(env)))


async def heal_paused_tasks_safely(manager,job,session):
    """执行器每轮都会调自动恢复：这里的任何意外只记日志，不能让执行器整个停掉（取消照常向上传）。
    11-28 第二批 B：同一安全点再只读检查登录、验证、草稿类暂停是否已由管理员处理好；两边各自容错。"""
    budget=getattr(getattr(manager,'account_execution',None),'action_budget',None);P=adapter_of(session);env=P.environment_id
    for kind,check in (('page_recovery',heal_paused_tasks),('page_blank_check',recheck_blank_pause),('page_problem_check',recheck_page_problem_pauses)):
        # 11-29 猎聘第 2 批：没有页面自愈的平台（self_heal=False）不刷新、不重开标签页、不请恢复顾问；页面问题暂停的只读检查照常。
        if kind!='page_problem_check' and not P.self_heal:continue
        # 11-28 第二批 D：页面自愈会刷新、重开标签页，预算用完时这一轮不做（不耗自愈次数）；只读的页面问题检查照常。
        # 11-28 二批终审：剩下的不到 ACTION_HEADROOM 次也不做，免得刷新、重开标签页做到一半被拦。
        if kind!='page_problem_check' and (budget and budget(**_env_kw(env))['exhausted'] or not _page_room(manager,env)):continue
        try:await check(manager,job,session)
        except (asyncio.CancelledError,PlatformRiskNotice):raise
        except Exception as exc:log('state',type=kind,step='error',run_id=(job or {}).get('id'),error_type=type(exc).__name__,error=str(exc)[:200])


async def heal_paused_tasks(manager,job,session):
    """11-24 20:40 沟通页卡在启动页：系统因页面打不开暂停的任务，按间隔自愈；页面确认安全后由系统恢复任务。

    待机和运行中的安全点都会调用。只在执行时段内、暂停前页面检查确实卡住时操作；先查刷新修不好的恢复前置条件；
    次数有上限，用完即停并交给管理员。整个自愈、复核和恢复期间持有浏览器诊断锁。恢复后原会话由 resume_verification 只读复核，不发送任何消息。"""
    from .selection_recovery import page_blocked,page_stuck,page_resumes_today,PAGE_PROBLEMS,PAGE_CAPS,PAGE_MAX_ATTEMPTS,PAGE_DAILY_ATTEMPTS,PAGE_DAILY_RESUMES
    from .task_policy import boss_window_status as window_status
    from . import page_health
    account=manager.account_execution;db=getattr(account,'db',None);now=time.time();P=adapter_of(session);key=P.state_key
    # 11-29 猎聘第 2 批：只管本会话平台环境的任务（没有 environment_id 的旧记录按 BOSS）。
    from .account_execution import BOSS_ENV
    def mine():return [m for m in account.members() if m.get('environment_id',BOSS_ENV)==P.environment_id]
    members=[m for m in mine() if page_blocked(m)]
    if db is None:return None
    try:doc=db.get('page_recovery',key)
    except FileNotFoundError:doc={}
    daily={'day':doc.get('day'),'day_attempts':doc.get('day_attempts',0)}
    if not members:
        if doc.get('task_ids'):db.put('page_recovery',key,{'id':key,'task_ids':[],'updated_at':now,**daily})
        return None
    ids=sorted(m['id'] for m in members);paused_at=max(m['history'][-1]['at'] for m in members)
    def save(**fields):
        doc.update(updated_at=time.time(),**fields);db.put('page_recovery',key,doc)
    def announce(result,message):
        if doc.get('announced')==result:return
        save(announced=result);manager.event(job,'step',message)
    if doc.get('task_ids')!=ids or doc.get('paused_at')!=paused_at:
        try:health=db.get('page_health',key)
        except FileNotFoundError:health=None
        # 刚暂停时页面自愈刚用尽，先隔一个间隔再试；记下暂停前页面检查的结论和已做过的步骤。
        if (health or {}).get('blank') and page_stuck(health,paused_at):_mark_blank(db,members,job);return None
        doc={'id':key,'task_ids':ids,'paused_at':paused_at,'attempts':0,'next_at':paused_at+_page_retry_delay(0),
             'page_stuck':page_stuck(health,paused_at),'steps':list((health or {}).get('steps') or []),**daily}
        save()
    if not doc.get('page_stuck') or doc.get('result')=='capped':return None
    def window(member,at):
        try:schedule=db.get('task',member['id'])['config'].get('schedule')
        except (FileNotFoundError,KeyError):schedule=None
        return window_status(schedule if schedule else {'enabled':False},at)  # 没有时段设置的任务也受执行时段上限约束
    states={m['id']:window(m,now) for m in members}
    ready=[m for m in members if states[m['id']]['allowed']]
    if not ready:
        until=min((s['next_at'] for s in states.values() if s.get('next_at')),default=None)
        if doc.get('outside_window_until')!=until:save(outside_window_until=until)
        return None
    if doc.get('outside_window_until'):save(outside_window_until=None)
    if now<doc.get('next_at',0):return None
    # 刷新页面修不好的前置条件（发布验收、环境核验等）会让恢复被拒绝：不去碰页面，交给管理员。
    blocker=getattr(manager,'resume_blocker',None)
    blockers={m['id']:blocker(m['id']) if blocker else None for m in ready}
    healable=[m for m in ready if not blockers[m['id']]]
    if not healable:
        reason=next(iter(blockers.values()))
        # 11-28 第二批 A：resume_blocker 查到只换了执行代码时已发起自动验收发布；通过后前置条件就满足，下次检查页面正常即自动恢复。
        flows=getattr(manager,'auto_release_flows',None) or {}
        releasing=any(flows.get(m['id']) is not None and not flows[m['id']].done() for m in ready)
        save(result='precondition',reason=reason,auto_release=releasing,next_at=now+_page_retry_delay(doc.get('attempts',0)))
        log('state',type='page_recovery',step='precondition',task_ids=ids,reason=reason,auto_release=releasing)
        if releasing:announce('precondition_release','沟通页暂停期间未自动检查：执行代码已更新，代码更新后系统开始自动验收并发布新版本；通过后下次检查页面正常会自动恢复任务，'
                                                    '未通过会生成待办，暂不需要处理')
        else:announce('precondition','沟通页暂停期间未自动检查：任务恢复会被拒绝（'+str(reason)+'），页面恢复后也无法自动恢复任务；请管理员处理后手动恢复')
        return None
    from .autonomy import day_key
    day=day_key(now)
    if doc.get('day')!=day:doc.update(day=day,day_attempts=0)
    healable=[m for m in healable if page_resumes_today(m,day)<PAGE_DAILY_RESUMES]
    cap=('daily_resumes' if not healable else 'incident' if doc.get('attempts',0)>=PAGE_MAX_ATTEMPTS
         else 'daily_attempts' if doc.get('day_attempts',0)>=PAGE_DAILY_ATTEMPTS else None)
    if cap:
        save(result='capped',cap=cap,reason=PAGE_CAPS[cap])
        log('state',type='page_recovery',step='capped',task_ids=ids,cap=cap,attempts=doc.get('attempts'))
        announce('capped','沟通页自动恢复已停止自动重试：'+PAGE_CAPS[cap]+'；任务保持暂停，请管理员检查执行浏览器后手动恢复')
        return None
    # 环境检查或执行器诊断正在用这个浏览器：这次不碰页面。自己开始后整个过程持有同一把锁。
    lock=getattr(manager,'_browser_diagnostic_lock',None)
    if lock is None:lock=manager._browser_diagnostic_lock=asyncio.Lock()
    preflight=getattr(manager,'preflight_task',None)
    if lock.locked() or (preflight is not None and not preflight.done()):return None
    # 运行中的执行器每轮也会自愈页面：它刚用尽（冷却中）就先不再跑一遍，等冷却过了再试，避免短时间内反复刷新。
    if time.time()-(getattr(session,'_page_health_exhausted_at',None) or 0)<page_health.COOLDOWN_SECONDS:return None
    async with lock:
        save(attempts=doc.get('attempts',0)+1,day_attempts=doc.get('day_attempts',0)+1,last_at=now)
        log('state',type='page_recovery',step='attempt',attempt=doc['attempts'],task_ids=ids)
        try:
            # 11-28 第四批 A 修正轮 1：同一次暂停最多请一次恢复顾问（这里约每 10 分钟重试一次，不能把每天 6 次用光）。
            state=await page_health.heal(session,'chat',force=True,advisor_key='pause:'+str(paused_at))
            if state.get('blank'):_mark_blank(db,members,job);return state
            problem=None if state.get('healthy') and not state.get('has_draft') else state.get('reason') or 'unhealthy'
            if state.get('has_draft'):problem='draft_present'
            if problem is None:problem=await _chat_guard(session)
            _raise_access_problem(manager,P,problem)
        except asyncio.CancelledError:raise
        except PlatformRiskNotice as exc:
            # 自愈时看到平台风险提示：改为风险提示暂停（不再是 page_blocked），提示消失后也不由系统恢复；本次运行随之结束。
            _risk_stop(manager,job,exc.notice)
        except Exception as exc:
            state={'healthy':False,'reason':'heal_failed','needs_admin':False,'has_draft':False,'error':type(exc).__name__};problem='heal_failed'
        now=time.time()
        if problem:
            result='needs_admin' if problem in PAGE_PROBLEMS else 'unhealthy'
            save(result=result,reason=problem,next_at=now+_page_retry_delay(doc['attempts']))
            log('state',type='page_recovery',step='still_blocked',attempt=doc['attempts'],reason=problem,task_ids=ids,next_at=doc['next_at'])
            announce(result,'暂停期间检查沟通页：'+PAGE_PROBLEMS[problem]+'；处理前系统不自动恢复任务，请管理员在执行浏览器处理；处理后下次检查页面正常会自动恢复，也可手动恢复' if result=='needs_admin'
                     else '沟通页仍打不开，任务保持暂停；执行时段内按间隔自动再试（最多 '+str(PAGE_MAX_ATTEMPTS)+' 次），页面恢复且确认没有草稿后自动恢复任务')
            return state
        resumed=[];failed={}
        # 自愈期间管理员可能已手动恢复或暂停、也可能走出了执行时段：恢复前逐项重新核对。
        still={m['id'] for m in mine() if page_blocked(m)}
        for member in healable:
            if member['id'] not in still or not window(member,time.time())['allowed']:continue
            reason=blocker(member['id']) if blocker else None
            if reason:failed[member['id']]=reason;continue
            try:
                # 与管理员恢复走同一入口（发布版本、环境核验等前置检查不变），只是记为系统恢复。
                await manager.start_account_task(member['id'],actor='system',reason='page_recovered')
                resumed.append(member['id'])
            except asyncio.CancelledError:raise
            except Exception as exc:failed[member['id']]=str(exc)[:200] if isinstance(exc,ValueError) else type(exc).__name__
        retrying=doc['attempts']<PAGE_MAX_ATTEMPTS
        save(result='resume_failed' if failed else 'resumed' if resumed else 'unhealthy',reason='；'.join(failed.values()) or None,next_at=now+_page_retry_delay(doc['attempts']))
        log('state',type='page_recovery',step='resumed',attempt=doc['attempts'],task_ids=resumed,failed=failed,healed_by=state.get('healed_by'))
        if resumed:manager.event(job,'step','BOSS 沟通页已恢复正常，系统已自动恢复任务；原会话先只读核验，未发送任何消息')
        if failed:
            announce('resume_failed','沟通页已恢复正常，但任务未能自动恢复（'+'；'.join(failed.values())+'）；'
                     +('系统会在下次检查时再试（已试 '+str(doc['attempts'])+'/'+str(PAGE_MAX_ATTEMPTS)+' 次），也可在任务页手动恢复' if retrying else '已停止自动重试，请管理员在任务页手动恢复'))
        return state


# 12-24 issue #86（设计 4.6）：BOSS 页面空白暂停后隔这么久再看一次；每天由系统这样恢复最多 1 次。只能更严。
BLANK_RECHECK_SECONDS=7200
BLANK_DAILY_RESUMES=1
BLANK_CAPS={'resumes':'今天已因页面空白自动恢复过 '+str(BLANK_DAILY_RESUMES)+' 次','refreshes':'今天因页面空白刷新已满上限','still_blank':'约 2 小时后再看仍不正常'}


def _mark_blank(db,members,job):
    """会话核验中途发现页面空白的暂停，同样按“2 小时后再看一次”处理（recheck_blank_pause），不再约 10 分钟自愈一次。"""
    for m in members:db.put('account_task',m['id'],{**m,'page_pause':{'reason':'page_blank','at':m['history'][-1]['at'],'run_id':(job or {}).get('id')}})


async def recheck_blank_pause(manager,job,session):
    """BOSS 页面空白暂停的任务：约 2 小时后（执行时段内）再看一次出问题的那一页，最多刷新 1 次；正常就由系统恢复，仍不正常不再试、等管理员。
    今天已这样恢复过、或刷新次数用完的不再看。看到登录页、要求验证改按账号异常处理。记录在 page_blank/boss。"""
    from .selection_recovery import blank_paused
    from .task_policy import boss_window_status as window_status
    from . import page_health
    account=manager.account_execution;db=getattr(account,'db',None);P=adapter_of(session)
    if db is None or P.platform!='boss':return None
    from .account_execution import BOSS_ENV
    def mine():return [m for m in account.members() if m.get('environment_id',BOSS_ENV)==BOSS_ENV and blank_paused(m)]
    members=mine()
    if not members:return None
    doc=page_health.blank_doc(db);now=time.time();paused_at=max(m['history'][-1]['at'] for m in members)
    def save(**fields):
        doc.update(updated_at=time.time(),**fields);db.put(page_health.BLANK,'boss',doc)
    def stop(why):
        save(result='stopped',why=why,next_at=None);name=page_health.NAMES[doc.get('kind') or 'chat']
        log('state',type='page_blank',step='stopped',platform='boss',task_ids=sorted(m['id'] for m in members),actor='system',reason=why)
        manager.event(job,'step','BOSS '+name+'空白暂停已停止自动检查：'+(BLANK_CAPS.get(why) or why)+'；任务保持暂停，请管理员在执行浏览器查看页面和账号状态后，在任务页点继续')
        return None
    if doc.get('paused_at')!=paused_at:
        save(paused_at=paused_at,result='waiting',why=None,next_at=paused_at+min(max(BLANK_RECHECK_SECONDS,jitter(BLANK_RECHECK_SECONDS)),BLANK_RECHECK_SECONDS*1.25))
        if doc.get('resumes',0)>=BLANK_DAILY_RESUMES:return stop('resumes')
        if doc.get('refreshes',0)>=page_health.BLANK_REFRESH_DAILY:return stop('refreshes')
        return None
    # checking：上次检查到一半被强行结束，接着看（同时只有一个检查，靠下面的锁）。
    if doc.get('result') not in ('waiting','checking') or now<(doc.get('next_at') or 0):return None
    def allowed(member):
        try:schedule=db.get('task',member['id'])['config'].get('schedule')
        except (FileNotFoundError,KeyError):schedule=None
        return window_status(schedule if schedule else {'enabled':False},time.time())['allowed']
    ready=[m for m in members if allowed(m)]
    if not ready:return None
    blocker=getattr(manager,'resume_blocker',None);blocked=next(filter(None,(blocker(m['id']) for m in ready)),None) if blocker else None
    if blocked:
        # 恢复会被拒绝（例如代码更新后还在自动验收）：不碰页面，过一会儿再看。
        if doc.get('blocked')!=str(blocked):save(blocked=str(blocked)[:200])
        save(next_at=now+jitter(600));return None
    lock=getattr(manager,'_browser_diagnostic_lock',None)
    if lock is None:lock=manager._browser_diagnostic_lock=asyncio.Lock()
    preflight=getattr(manager,'preflight_task',None)
    if lock.locked() or (preflight is not None and not preflight.done()):return None
    async with lock:
        kind=doc.get('kind') or 'chat';save(result='checking',blocked=None,checked_at=now)
        log('state',type='page_blank',step='recheck',platform='boss',page=kind,task_ids=sorted(m['id'] for m in ready),actor='system',reason='two_hours_later')
        # 出错停下的那次运行还记着当时的岗位，任务暂停时按它拦下一切页面动作（WebSession._act）；这次检查不属于哪个岗位，先摘下。
        active=(job or {}).pop('active_case_id',None)
        try:
            problem=await _look_again(manager,P,session,kind)
        except PlatformRiskNotice as exc:_risk_stop(manager,job,exc.notice)
        except asyncio.CancelledError:save(result='waiting');raise
        except ActionBudgetExhausted as exc:
            doc.update(page_health.blank_doc(db));save(result='waiting',next_at=exc.next_at);return None
        except Exception as exc:problem='检查没有完成（'+type(exc).__name__+'）'
        finally:
            if active is not None:job['active_case_id']=active
        fresh=page_health.blank_doc(db);doc.update(refreshes=fresh.get('refreshes',0),day=fresh['day'])  # heal 里记过刷新次数
        if problem:return stop(problem)
        still={m['id'] for m in mine()};resumed=[];failed=[]
        for member in ready:
            if member['id'] not in still or not allowed(member):continue
            try:await manager.start_account_task(member['id'],actor='system',reason='page_recovered');resumed.append(member['id'])
            except asyncio.CancelledError:raise
            except Exception as exc:failed.append(str(exc)[:200] if isinstance(exc,ValueError) else type(exc).__name__)
        if resumed:
            save(result='resumed',resumes=doc.get('resumes',0)+1,next_at=None)
            log('state',type='page_blank',step='resumed',platform='boss',task_ids=resumed,actor='system',reason='page_recovered')
            manager.event(job,'step','BOSS '+page_health.NAMES[kind]+'已恢复正常，系统已自动恢复任务；先只读核对，没有发送任何消息')
        elif failed:return stop('页面已正常，但恢复任务被拒绝（'+'；'.join(failed)+'）')
        else:save(result='waiting',next_at=time.time()+jitter(600))
    return doc


async def _look_again(manager,P,session,kind):
    """再看一次空白的那一页（最多刷新 1 次），推荐页看完回到沟通页。返回没恢复的原因，正常返回 None。"""
    from . import page_health
    from .selection_recovery import PAGE_PROBLEMS
    here=page_health.kind_of(getattr(session.page,'url',''))
    if here!=kind:
        # 离开之前先只读看一眼当前页：登录页、验证、风险提示或没发出去的文字都不动它（管理员可能正在处理）。
        now=await page_health._settle(session,here or 'chat');_raise_access_problem(manager,P,now.get('reason'))
        if now.get('has_draft'):return PAGE_PROBLEMS['draft_present']
        if now.get('needs_admin'):return PAGE_PROBLEMS.get(now.get('reason')) or '页面需要管理员处理'
        await session.navigate(page_health.PAGES[kind][0])
    state=await page_health.heal(session,kind,force=True,advisor=False)
    _raise_access_problem(manager,P,state.get('reason'))
    if state.get('has_draft'):return PAGE_PROBLEMS['draft_present']
    if not state.get('healthy'):return PAGE_PROBLEMS.get(state.get('reason')) or 'still_blank'
    if kind!='chat':
        await session.navigate(page_health.CHAT_URL);await page_health._settle(session,'chat')
    problem=await _chat_guard(session);_raise_access_problem(manager,P,problem)
    return (PAGE_PROBLEMS.get(problem) or '沟通页读不出来') if problem else None


# 11-29 审阅修复 A1a：暂停期间的只读检查看到看不懂的弹窗后的事件（发生了什么、做了什么、要不要人处理）。
UNKNOWN_DIALOG_STOPPED=('页面问题暂停已停止自动检查：只读检查时执行浏览器页面上出现了未识别的弹窗。系统没有点它，任务保持暂停、不会自行继续（弹窗自己消失后也不会）；'
                        '请管理员在执行浏览器查看页面内容、账号状态和平台通知，确认没有问题后在任务页点继续')


def _page_check_delay():
    from .selection_recovery import PAGE_CHECK_SECONDS,PAGE_CHECK_MAX
    return min(jitter(PAGE_CHECK_SECONDS),PAGE_CHECK_MAX)


def page_problem_key(platform):
    """页面问题检查记录（page_recovery 下）的键：BOSS 沿用 page_problem，其他平台 page_problem:<平台>，各自只管本平台的任务。"""
    return 'page_problem' if platform=='boss' else 'page_problem:'+platform


async def recheck_page_problem_pauses(manager,job,session):
    """11-28 第二批 B（11-27 草稿暂停 311 分钟）：因登录失效、平台验证、输入框有未发送文字而暂停的任务（selection_recovery.page_problem），
    执行时段内约每 10 分钟只读查看一次执行浏览器（_chat_guard：只读页面状态，不刷新、不点击、不输入、不清除草稿）。
    登录表单没了、没有验证码、输入框是空的、沟通页正常，就按管理员恢复的同一入口恢复（actor=system、reason=page_recovered，第一轮只读）。
    没处理好就继续等，不新增待办；每次暂停最多查 36 次、每天 72 次，到上限停止并告诉管理员。看到平台风险提示改为风险提示暂停，之后不由系统恢复。
    记录在 page_recovery/page_problem 上（与沟通页打不开的自愈记录分开），服务重启后仍在；每次暂停的次数按任务记在 member_checks 上
    （另一个任务后来暂停不清零这个任务的次数），每天的上限到第二天解除。"""
    from .selection_recovery import page_problem,recheckable_problem,page_resumes_today,PAGE_PROBLEMS,PAGE_CHECK_CAPS,PAGE_CHECK_MAX_ATTEMPTS,PAGE_CHECK_DAILY,PAGE_DAILY_RESUMES
    from .task_policy import boss_window_status as window_status
    account=manager.account_execution;db=getattr(account,'db',None);now=time.time()
    if db is None:return None
    # 11-29 猎聘第 2 批：按会话的平台只管本平台环境的任务（没有 environment_id 的旧记录按 BOSS），记录键 page_problem_key(平台)。
    from .account_execution import BOSS_ENV
    P=adapter_of(session);key=page_problem_key(P.platform)
    def mine():return [m for m in account.members() if m.get('environment_id',BOSS_ENV)==P.environment_id]
    # 11-29 审阅修复 A1a：只能管理员恢复的页面问题暂停（看不懂的弹窗）不在检查范围内，页面看着正常了也不由系统继续。
    members=[m for m in mine() if recheckable_problem(m)]
    try:doc=db.get('page_recovery',key)
    except FileNotFoundError:doc={}
    daily={'day':doc.get('day'),'day_checks':doc.get('day_checks',0)}
    if not members:
        if doc.get('task_ids'):db.put('page_recovery',key,{'id':key,'task_ids':[],'updated_at':now,**daily})
        return None
    ids=sorted(m['id'] for m in members);paused_at=max(m['history'][-1]['at'] for m in members)
    # 每个任务这次暂停已查的次数：同一次暂停（暂停时间不变）沿用，换了一次暂停从 0 起。
    counts={m['id']:{'at':m['history'][-1]['at'],'checks':((doc.get('member_checks') or {}).get(m['id']) or {}).get('checks',0)
                     if ((doc.get('member_checks') or {}).get(m['id']) or {}).get('at')==m['history'][-1]['at'] else 0} for m in members}
    def save(**fields):
        doc.update(updated_at=time.time(),**fields);db.put('page_recovery',key,doc)
    def announce(result,message):
        if doc.get('announced')==result:return
        save(announced=result);manager.event(job,'step',message)
    if doc.get('task_ids')!=ids or doc.get('paused_at')!=paused_at:
        problems=sorted({page_problem(m) for m in members})
        doc={'id':key,'task_ids':ids,'paused_at':paused_at,'problems':problems,'member_checks':counts,'checks':max(c['checks'] for c in counts.values()),
             'next_at':paused_at+_page_check_delay(),**daily}
        save()
        log('state',type='page_problem_check',step='scheduled',task_ids=ids,problems=problems,actor='system',reason='page_problem_paused',next_at=doc['next_at'])
    from .autonomy import day_key
    if doc.get('result')=='capped':
        # 按天的上限（当天检查次数、当天自动恢复次数）到第二天解除；每次暂停的上限不解除。
        if doc.get('cap') in ('daily','daily_resumes') and doc.get('day')!=day_key(now):
            save(result=None,cap=None,reason=None,announced=None,day=day_key(now),day_checks=0)
            log('state',type='page_problem_check',step='cap_lifted',task_ids=ids,actor='system',reason='new_day')
        else:return None
    def window(member,at):
        try:schedule=db.get('task',member['id'])['config'].get('schedule')
        except (FileNotFoundError,KeyError):schedule=None
        return window_status(schedule if schedule else {'enabled':False},at)  # 没有时段设置的任务也受执行时段上限约束
    states={m['id']:window(m,now) for m in members}
    ready=[m for m in members if states[m['id']]['allowed']]
    if not ready:
        until=min((s['next_at'] for s in states.values() if s.get('next_at')),default=None)
        if doc.get('outside_window_until')!=until:save(outside_window_until=until)
        return None
    if doc.get('outside_window_until'):save(outside_window_until=None)
    if now<doc.get('next_at',0):return None
    # 恢复会被前置检查拒绝（发布验收、环境核验等）：看页面也没用，不去碰页面、不计次数。
    blocker=getattr(manager,'resume_blocker',None)
    blockers={m['id']:blocker(m['id']) if blocker else None for m in ready}
    healable=[m for m in ready if not blockers[m['id']]]
    if not healable:
        reason=next(iter(blockers.values()))
        flows=getattr(manager,'auto_release_flows',None) or {}
        releasing=any(flows.get(m['id']) is not None and not flows[m['id']].done() for m in ready)
        save(result='precondition',reason=reason,auto_release=releasing,next_at=now+_page_check_delay())
        log('state',type='page_problem_check',step='precondition',task_ids=ids,reason=reason,auto_release=releasing)
        if releasing:announce('precondition_release','页面问题暂停期间未自动检查：执行代码已更新，系统正在自动验收并发布新版本；通过后下次检查页面正常会自动继续任务，暂不需要处理')
        else:announce('precondition','页面问题暂停期间未自动检查：任务恢复会被拒绝（'+str(reason)+'），页面处理好后也无法自动继续；请管理员处理后在任务页点继续')
        return None
    day=day_key(now)
    if doc.get('day')!=day:doc.update(day=day,day_checks=0)
    healable=[m for m in healable if page_resumes_today(m,day)<PAGE_DAILY_RESUMES]
    fresh=[m for m in healable if counts[m['id']]['checks']<PAGE_CHECK_MAX_ATTEMPTS]
    cap=('daily_resumes' if not healable else 'incident' if not fresh
         else 'daily' if doc.get('day_checks',0)>=PAGE_CHECK_DAILY else None)
    healable=fresh
    if cap:
        save(result='capped',cap=cap,reason=PAGE_CHECK_CAPS[cap])
        log('state',type='page_problem_check',step='capped',task_ids=ids,cap=cap,checks=doc.get('checks'),day_checks=doc.get('day_checks'),actor='system',reason='page_check_capped')
        announce('capped','页面问题暂停已停止自动检查：'+PAGE_CHECK_CAPS[cap]+'；任务保持暂停，请管理员在执行浏览器处理好后在任务页点继续')
        return None
    # 11-28 二批终审：另一个任务在运行时执行器正在操作页面（开着别的会话或别的页面）。草稿暂停的检查读到的输入框不是暂停时那个会话的，
    # 这时不查、不计次数，等执行器待机或停下后再查；登录、验证仍照常查（它们是整页问题）。
    driving=any(m['status']=='running' for m in mine())
    if driving:healable=[m for m in healable if page_problem(m)!='draft_present']
    if not healable:
        if doc.get('result')!='executor_active':
            save(result='executor_active',reason='draft_present')
            log('state',type='page_problem_check',step='executor_active',task_ids=ids,actor='system',reason='draft_present')
        return None
    # 环境检查或诊断正在用这个浏览器：这次不看页面、不计次数。自己开始后整个检查和恢复持有同一把锁。
    lock=getattr(manager,'_browser_diagnostic_lock',None)
    if lock is None:lock=manager._browser_diagnostic_lock=asyncio.Lock()
    preflight=getattr(manager,'preflight_task',None)
    if lock.locked() or (preflight is not None and not preflight.done()):return None
    async with lock:
        for member in healable:counts[member['id']]['checks']+=1
        save(member_checks=counts,checks=max(c['checks'] for c in counts.values()),day_checks=doc.get('day_checks',0)+1,last_at=now)
        log('state',type='page_problem_check',step='check',check=doc['checks'],day_checks=doc['day_checks'],task_ids=ids)
        try:
            problem=await _chat_guard(session)
            _raise_access_problem(manager,P,problem)
        except asyncio.CancelledError:raise
        except PlatformRiskNotice as exc:
            # 改为风险提示暂停（之后不由系统恢复）。用的运行记录上已有风险提示时 platform_risk_stop 会直接返回：剩下的页面问题暂停这里补上。
            stop=getattr(manager,'platform_risk_stop',None)
            if stop and job is not None:stop(job,exc.notice)
            for member in mine():
                if not page_problem(member):continue
                member['platform_risk']={'text':exc.notice,'at':time.time(),'run_id':(job or {}).get('id'),'level':risk_level(exc.notice)};db.put('account_task',member['id'],member)
                account.set_task(member['id'],member['case_ids'],'paused',actor='system',reason='platform_risk_notice')
            log('state',type='page_problem_check',step='risk_notice',task_ids=ids,actor='system',reason='platform_risk_notice',notice=exc.notice)
            raise PlatformRiskNotice(exc.notice) from None
        except Exception as exc:problem='check_failed:'+type(exc).__name__
        now=time.time()
        if problem=='page_changed' and driving:
            # 11-28 二批终审：不在沟通页是执行器自己在操作别的页面，不是管理员要处理的：不算这次检查，也不让管理员去动执行浏览器。
            for member in healable:counts[member['id']]['checks']-=1
            save(member_checks=counts,checks=max(c['checks'] for c in counts.values()),day_checks=max(doc.get('day_checks',0)-1,0),result='executor_active',reason=problem,next_at=now+_page_check_delay())
            log('state',type='page_problem_check',step='executor_active',check=doc['checks'],reason=problem,task_ids=ids,next_at=doc['next_at'])
            return None
        if problem=='unknown_dialog':
            # 11-29 审阅修复 A1a：检查时看到看不懂的弹窗（只有猎聘的检查会读出）。系统不点它；这次暂停从此只能管理员恢复，不再自动检查，
            # 弹窗自己消失后也不继续。文字同步 daily_report.EVENT_RULES（前缀“页面问题暂停已停止自动检查”）。
            for member in healable:
                fresh=next((m for m in mine() if m['id']==member['id'] and page_problem(m)),None)
                if fresh is None:continue
                fresh['page_admin_only']={'reason':problem,'at':fresh['history'][-1]['at'],'run_id':(job or {}).get('id')};db.put('account_task',fresh['id'],fresh)
            save(result='admin_only',reason=problem,next_at=None)
            log('state',type='page_problem_check',step='admin_only',check=doc['checks'],task_ids=[m['id'] for m in healable],actor='system',reason=problem)
            manager.event(job,'step',UNKNOWN_DIALOG_STOPPED)
            return problem
        if problem:
            save(result='waiting',reason=problem,next_at=now+_page_check_delay())
            log('state',type='page_problem_check',step='still_blocked',check=doc['checks'],reason=problem,task_ids=ids,next_at=doc['next_at'])
            what=(PAGE_PROBLEMS.get(problem) or ('执行浏览器不在沟通页（例如登录后停在别的页面），请从左侧菜单“消息”回到沟通页' if problem=='page_changed' else '沟通页还读不到'))
            announce('waiting:'+problem,'暂停期间只读检查执行浏览器：'+what+'，还没处理好；系统不会替你登录、填验证码或动输入框里的文字，'
                               '处理好后系统约 10 分钟内检查到页面正常会自动继续任务（最多查 '+str(PAGE_CHECK_MAX_ATTEMPTS)+' 次），也可在任务页点继续')
            return problem
        resumed=[];failed={}
        # 检查期间管理员可能已手动恢复或暂停、也可能走出了执行时段：恢复前逐项重新核对。
        still={m['id'] for m in mine() if recheckable_problem(m)}
        for member in healable:
            if member['id'] not in still or not window(member,time.time())['allowed']:continue
            reason=blocker(member['id']) if blocker else None
            if reason:failed[member['id']]=reason;continue
            try:
                await manager.start_account_task(member['id'],actor='system',reason='page_recovered')
                resumed.append(member['id'])
            except asyncio.CancelledError:raise
            except Exception as exc:failed[member['id']]=str(exc)[:200] if isinstance(exc,ValueError) else type(exc).__name__
        save(result='resume_failed' if failed else 'resumed' if resumed else 'waiting',reason='；'.join(failed.values()) or None,next_at=now+_page_check_delay())
        log('state',type='page_problem_check',step='resumed',check=doc['checks'],task_ids=resumed,failed=failed,actor='system',reason='page_recovered')
        if resumed:manager.event(job,'step','执行浏览器的页面问题已处理好（没有登录表单和验证码、输入框是空的、沟通页正常），系统已自动继续任务；本轮先只读核对，未发送任何消息')
        if failed:announce('resume_failed','页面问题已处理好，但任务未能自动继续（'+'；'.join(failed.values())+'）；系统下次检查时再试，也可在任务页点继续')
        return None


def _risk_stop(manager,job,notice,source=None):
    """暂停任务（manager.platform_risk_stop）后抛出 PlatformRiskNotice，结束本次运行。"""
    stop=getattr(manager,'platform_risk_stop',None)
    if stop and job is not None:stop(job,notice,**({'source':source} if source else {}))
    raise PlatformRiskNotice(notice)


# 平台风险提示后管理员恢复任务、本轮不首聊时的事件（按级别）；文字同步 daily_report.EVENT_RULES。
RISK_HOLD_MESSAGES={'access':'管理员已在 BOSS 账号异常后恢复任务：今天不再首聊，只收件和回复',
    'general':'管理员已在平台风险提示后恢复任务：今天不再首聊，只收件和回复，明天恢复正常首聊',
    'hard':'管理员已在平台风险提示后恢复任务：这是反自动化类警告，今天和明天都不首聊，只收件和回复，后天恢复正常首聊'}
RISK_HOLD_WAIVED_MESSAGE='管理员对今天破例：反自动化类警告后的第二个不首聊日提前结束，今天恢复首聊，额度和节奏照常；再出现风险提示仍立即停止'


def risk_notice_holds_outreach(member,now=None):
    """11-28 第一批 D：平台风险提示暂停后，管理员恢复任务的那个报告日（day_key）不再首聊，只收件和回复；次日恢复。
    11-28 外挂警告加固 B：硬风控（platform_risk.level=='hard'，反自动化类警告）恢复当天和次日都不首聊。
    依据是成员记录上的 platform_risk 和状态历史，执行器或服务重启后仍有效。"""
    risk=member.get('platform_risk') or {}
    if not risk.get('at'):return False
    resumed=next((h.get('at') for h in member.get('history') or [] if h.get('status')=='running' and h.get('at',0)>risk['at']),None)
    # 风险提示之后还没有恢复过（任务仍暂停）：照样不首聊，保守处理。
    if resumed is None:return True
    today=day_key(now or time.time())
    if today==day_key(resumed):return True
    return risk_record_level(risk)=='hard' and today==day_key(resumed+86400) and today not in HARD_RISK_SECOND_DAY_WAIVED


# 12-03 管理员破例：BOSS 11-28“外挂”硬风控、12-02 恢复，按规则 12-02、12-03 都不首聊；管理员决定 12-03 开首聊。
# 只免硬风控“恢复次日”的那一天，且只在这里列出的日子（上海时间报告日）；恢复当天、一般风控、以后的硬风控都不受影响。过了这一天条目自然无效，可在下次改动时删掉。
HARD_RISK_SECOND_DAY_WAIVED=('2026-12-03',)


def risk_hold_waived(member,now=None):
    """这一刻本该因硬风控“恢复次日”不首聊、但管理员已对这一天破例（HARD_RISK_SECOND_DAY_WAIVED）。只读，供执行器记一次日志和事件。"""
    risk=member.get('platform_risk') or {}
    if not risk.get('at') or risk_record_level(risk)!='hard':return False
    resumed=next((h.get('at') for h in member.get('history') or [] if h.get('status')=='running' and h.get('at',0)>risk['at']),None)
    if resumed is None:return False
    today=day_key(now or time.time())
    return today==day_key(resumed+86400) and today!=day_key(resumed) and today in HARD_RISK_SECOND_DAY_WAIVED



def _outreach_ready(manager,job,cid,held,due,env='boss:default',*,missing_now=None):
    """该岗位本轮能否开首聊批次：未被放下、可发送、无隔离会话、话术核验已到期、自动化与开聊开关打开。只影响本轮，不记作当天无人可联系。"""
    if cid in held or not manager.account_execution.can_send(cid,**_env_kw(env)):return False
    case=manager.cases.load(cid)
    blockers=job.setdefault('outreach_blockers',{})
    from .selection_recovery import outreach_blockers
    if outreach_blockers(case):
        reason='岗位有未核实的隔离会话（隔离不足 2 小时），暂缓新增开聊'
        if blockers.get(cid)!=reason:
            blockers[cid]=reason
            manager.persist(job)
            manager.event(job,'step',reason)
        return False
    blockers.pop(cid,None)
    from .greeting_policy import key as greeting_key
    try:readiness=(manager.db if hasattr(manager,'db') else manager.account_execution.db).get('greeting_readiness',greeting_key(case.get('task_policy',{}).get('task_id','legacy'),cid))
    except FileNotFoundError:readiness={}
    if readiness and (readiness.get('next_check_at')==0 or readiness.get('task_revision')!=case.get('task_policy',{}).get('revision')):due.pop(cid,None)
    if due.get(cid,0)>time.time():return False
    if not case.get('autonomy',{}).get('enabled') or not case.get('execution',{}).get('new_contacts',True):return False
    available=_facts_ready(manager,job,case)
    if not available and missing_now is not None:missing_now.add(cid)
    return available


def _pick_outreach_case(manager,member,ready,drained,day,platform='boss',prefer=None,yielding=None):
    """选该任务本轮开首聊批次的岗位：只在参与首聊（未撤下）的岗位中按当天额度与权重选；账号满 8（有级别的平台按当前级别，只数本平台）或任务达到当天目标时不选。
    没有每日总额设置的旧任务按成员顺序取第一个可开聊的岗位，额度由 first_contact 入口按岗位自己的上限复核。"""
    cfg=copy.deepcopy(manager.definitions.get(member['id'])['config'])
    try:weights={cid:w for cid,w in job_members.weights(cfg).items() if cid in member['case_ids']}
    except ValueError:
        if 'execution' in cfg:return None
        weights={cid:1 for cid in member['case_ids']}
    waiting={cid for cid in weights if cid not in drained and not ready(cid)};skip=waiting|set(drained)
    if 'execution' not in cfg:return next((cid for cid in weights if cid not in skip),None)
    store=manager.cases;db=getattr(manager,'db',None);cap=job_quota.cap_kw(db,platform)
    if job_quota.account_exhausted(store,day,platform=platform,db=db):return None
    usage=job_quota.usage_by_case(store,job_quota.counted_case_ids(cfg,day),day);limit=cfg['execution'].get('daily_new_limit',0)
    # 12-27：没发出首聊的批次也算轮到过一次，下一批先给别的岗位；只影响先后，各岗位份额不变。
    cid=job_quota.pick_case(member['id'],limit,weights,usage,skip,day,empty=job_quota.empty_batches(store,weights,day),**cap)
    if cid is None:return None
    # 只有推荐页当天没人可联系的岗位让出额度；暂时不能开聊（放下、隔离、话术核验未到期等）的岗位还有份额时，不把它的额度给已用完份额的岗位。
    shares=job_quota.allocate(job_quota.task_target(member['id'],limit,day,**cap),weights)
    # 12-27：缺脱敏岗位事实的岗位（yielding，ready 查过之后才读）要等管理员处理，同样让出份额。
    held=waiting-set(yielding() if yielding else ())
    if usage.get(cid,0)>=shares[cid] and any(usage.get(k,0)<shares[k] for k in held):return None
    # 12-12：上一批的找人列表还开着、还有没看的卡片（prefer，猎聘）时先接着做那个岗位，省一次搜索；它能开聊、没让出额度、当天份额还没用完才行，各岗位份额不变。
    if prefer and prefer!=cid and prefer in weights and prefer not in skip and usage.get(prefer,0)<shares.get(prefer,0):return prefer
    return cid


# 11-28 第二批 C：首聊摊到全天（11-27 9–10 点 20 次首聊开了 17 次）。两批首聊之间按账号至少隔 jitter(OUTREACH_BATCH_GAP)；
# 被拦（审阅上限、模型选择暂不联系、全部被初筛筛掉）后该岗位退避 jitter(OUTREACH_BLOCKED_BACKOFF)。数值只能调大（更严）。
OUTREACH_BATCH_GAP=900
OUTREACH_BLOCKED_BACKOFF=720
# 12-04 管理员（“猎聘要尽快把招呼打完”）：每天额度 BATCH_MIN_TWO_FROM_DAILY 个以上的级别（猎聘 L4、L5）每批 2–3 个，不再抽到只发 1 个；
# 本批审阅的人都不合适时，猎聘约 OUTREACH_BLOCKED_BACKOFF 后换一批再找（每批重新定条件搜索），BOSS 仍约 30 分钟。各项上限不变。
BATCH_MIN_TWO_FROM_DAILY=35


def _batch_range(level):
    return (2,3) if level is not None and level.daily>=BATCH_MIN_TWO_FROM_DAILY else (1,3)


def _screened_out_backoff(platform):
    return OUTREACH_BLOCKED_BACKOFF if platform=='liepin' else 1800


async def _close_search_list(P,session,reason,**kw):
    """12-13 日报：关掉找人标签页（只有猎聘有；没开着就什么都不做）。kw 交给 liepin_search.close_list（keep、keep_problem）。"""
    close=getattr(getattr(P,'recommend',None),'close_list',None)
    if close:await close(session,reason,**kw)


async def _close_detail_quietly(P,session,cause):
    """fix round 1：开聊过程出错后尽量关掉猎聘的详情标签页；关不掉只记日志，不盖住原来的错误，也不改已经记下的回执不明。
    页面级问题和风险提示不关：任务会停下，页面原样留给人看，也不再做任何页面动作。"""
    if isinstance(cause,PlatformRiskNotice) or (isinstance(cause,SourcingError) and cause.error_level=='page'):return
    try:await P.recommend.close_detail(session)
    except (Exception,asyncio.CancelledError) as exc:
        log('error',type='liepin_first_contact',step='close_detail_failed',error_type=type(exc).__name__)


def _liepin_manual_hold(manager,P):
    """12-02 猎聘第 3b 批 Task 5：猎聘人工阶段不再开首聊批次的原因（liepin_contact.manual_hold；没有则 None），BOSS 总是 None。
    顺带在这个安全点把 7 天没人处理、或管理员关闭了待办的代点记录作废，把已不成立的“开聊弹窗对不上”记录去掉（都幂等）。岗位只读一遍。"""
    if P.platform!='liepin':return None
    from . import liepin_contact
    cases=manager.cases.list()
    liepin_contact.expire_admin_pending(manager.cases,cases=cases)
    liepin_contact.settle_setup_holds(manager.cases,set(manager.account_execution.case_ids(P.environment_id)),cases=cases)
    return liepin_contact.manual_hold(manager.cases,cases=cases)


def _release_setup_parked(manager,job,day,drained):
    """12-16 issue #13：开聊弹窗对不上时岗位当天放下，这个名单记在运行里；管理员改好（话术、绑定职位改了，或写说明关了待办）后岗位上的记录由
    settle_setup_holds 去掉，这里同时把岗位从当天名单里放出来，下一批重新核对，不必停掉任务再启动。只管因此放下的岗位（setup_parked），没人可联系等原因的不动。"""
    parked=(job.get('setup_parked') or {}).get(day) or []
    free=[cid for cid in parked if not manager.cases.load(cid).get('first_contact_hold')]
    if not free:return drained
    job['setup_parked']={day:[cid for cid in parked if cid not in free]};drained=[cid for cid in drained if cid not in free]
    job['outreach_exhausted']={day:drained} if drained else {}
    manager.persist(job)
    for cid in free:log('state',type='outreach_unparked',case_id=cid,actor='executor',reason='contact_setup_resolved')
    return drained


def _outreach_hour_cap(manager,members,now,platform='boss'):
    """账号本小时首聊上限：ceil(当天额度 ÷ 当天执行时段小时数 × 1.5)。当天额度为运行中任务当天目标之和（不超过账号上限 8，旧任务按 8），再不超过每小时 2 次；
    时段取各运行中任务里最长的一天（时段未知按 7 小时），得到的上限最严。与当天已用多少无关，傍晚不加速。
    12-02 猎聘第 3b 批：有级别的平台，账号上限和每小时封顶取当前级别（account_cap、Level.hourly）；12-03 起 BOSS 也有级别（第 1 级仍是 8 和 2）。"""
    day=day_key(now);total=0;legacy=False;hours=[]
    level=job_quota.level_limits(getattr(manager,'db',None),platform);cap=job_quota.ACCOUNT_DAILY_CAP if level is None else job_quota.todays_cap(platform,level.daily,now);tkw={} if level is None else {'cap':cap}
    for member in members:
        try:cfg=manager.definitions.get(member['id'])['config']
        except Exception:cfg={}
        if isinstance(cfg.get('execution'),dict):total+=job_quota.task_target(member['id'],cfg['execution'].get('daily_new_limit',0),day,**tkw)
        else:legacy=True
        hours.append(job_quota.window_hours(cfg.get('schedule'),now) or job_quota.FALLBACK_WINDOW_HOURS)
    quota=cap if legacy else min(cap,total)
    return job_quota.hourly_cap(quota,max(hours,default=job_quota.FALLBACK_WINDOW_HOURS),ceiling=job_quota.HOURLY_CAP_MAX if level is None else level.hourly)


# 11-28 警告后降强度 Fix round 1（管理员裁定）：候选人申请发简历、会话还没核验到时的快速重读（约 20 秒）每个申请最多这么多次，之后回到收件轮询间隔；只能调小。
RESUME_OFFER_QUICK_REREADS=2


def _quick_resume_reread(job,cid):
    """这个岗位待同意的简历申请里还有没用完快速重读次数的：各记一次并返回 True；都用完了返回 False（按收件轮询间隔再读）。计数在运行记录上，按会话编号。"""
    offers=(job.get('inbound_resume_offer_ids') or {}).get(cid) or ['case:'+cid]
    counts=job.setdefault('resume_offer_rereads',{})
    fresh=[o for o in offers if counts.get(o,0)<RESUME_OFFER_QUICK_REREADS]
    for o in fresh:counts[o]=counts.get(o,0)+1
    return bool(fresh)


def _duty(manager,name,env='boss:default'):
    """调账号执行记录上的休息计时（duty_rest／duty_tick）；没有这套计时的管理器（旧的测试替身）按不休息处理。"""
    call=getattr(getattr(manager,'account_execution',None),name,None)
    return call(**_env_kw(env)) if call else None


def _round_reveal_targets(manager,job,ids,sync_due,env='boss:default'):
    """本轮会收件的岗位要滚出来的会话合起来；算不出来就留空，各岗位读列表时照旧按自己的目标补滚。"""
    targets=[]
    for cid in ids:
        if not manager.account_execution.can_send(cid,**_env_kw(env)) or sync_due.get(cid,0)>time.time():continue
        try:targets+=reveal_targets(manager,job,manager.cases.load(cid))[2]
        except (FileNotFoundError,KeyError,ValueError,AttributeError,TypeError):continue
    return list(dict.fromkeys(targets))


def apply_safe_point_changes(manager,job,platform='boss',*,realign=True):
    # 每轮开始尚未持有任何岗位数据，是写入待办答案（岗位常见问题）的安全点，避免整份岗位数据互相覆盖。
    # 11-29 猎聘第 2 批终审 Critical 1：只应用本平台任务的记录；另一平台的执行器可能正持有那边的岗位（CaseStore.save 后写覆盖先写）。
    from .faq_answers import apply_pending as apply_faq_answers
    # 12-11：执行器每秒经过这里（realign=False）时只查队列；全部岗位的待答指针兜底纠正在每轮开工前做一次。
    if apply_faq_answers(manager,platform=platform,realign=realign):manager.event(job,'step','管理员确认的岗位问答已加入常见问题，等待答复的候选人将按新事实重新理解')
    # 同一安全点应用岗位增量变更（加入、撤下、权重、总额）；恢复核验轮次只读，不在此处。
    from .job_changes import apply_pending as apply_job_changes,describe as describe_job_change
    for change in apply_job_changes(manager,job['params'],platform=platform):manager.event(job,'step','岗位变更已在安全点生效：'+describe_job_change(manager,change))


async def run_account_executor(manager,job,session):
    """Inbox first for each account job; outreach is a separate due queue."""
    P=adapter_of(session);env=P.environment_id;ekw=_env_kw(env)
    from .selection_recovery import failure as selection_failure, recovered as selection_recovered, unresolved, resume_verification, preserve_scene
    from . import browser_errands
    from .account_execution import BOSS_ENV
    # 11-29 猎聘第 2 批：执行器只管自己平台环境的任务成员（没有 environment_id 的旧记录按 BOSS）；沿用 members() 的无参调用形状。
    def mine():return [m for m in manager.account_execution.members() if m.get('environment_id',BOSS_ENV)==env]
    async def run_browser_errands(manager,job,session):
        # 只读接入的平台只做读取类代办（读职位列表、绑定职位：只读页面、写本地）；代办按平台，各执行器只做自己平台的。
        if P.writes_enabled:
            await browser_errands.at_safe_point(manager,job,session)
            # 12-01 3a 设计 5.1：可写但不首聊的平台照常做排队的首聊演练。12-02 第 3b 批 Task 8：放开首聊后演练仍可用（不占首聊额度）；
            # 没有演练链路的平台（BOSS）在 rehearsal_at_safe_point 入口就返回，不碰队列。
            await browser_errands.rehearsal_at_safe_point(manager,job,session)
        else:
            await browser_errands.read_errands_at_safe_point(manager,job,session)
            # 11-30 猎聘外联演练 Task 6：管理员登记的首聊演练（停在发送前）只在这里做，一轮最多一条。
            await browser_errands.rehearsal_at_safe_point(manager,job,session)
    due={};sync_due={};held={};read_failures={};cycle=0
    # 12-13 Fix round 1：开工时（含浏览器重开后）先清掉恢复出来或上次留给人看的找人页、简历详情标签页（先查风险提示再关；只有猎聘有）。
    sweep=getattr(getattr(P,'recommend',None),'sweep',None)
    if sweep:await sweep(session)
    for cid,record in job.get('selection_recovery',{}).items():
        if record['status'] not in ('recovered','deferred'):
            sync_due[cid]=record.get('next_check_at') or 0
            held[cid]={'status':'held','summary':record['reason'],'at':record['updated_at']}
    # 同一运行记录里仍在放下期的岗位（连续读取超时）接着放下到期，不提前重读。
    for cid,info in (job.get('read_recovery') or {}).items():
        if (info.get('held_until') or 0)>time.time():sync_due[cid]=max(sync_due.get(cid,0),info['held_until']);read_failures[cid]=info.get('attempts',3);held[cid]=info.copy()
    # 11-28 终审：放下记录也存在岗位上（read_hold），执行器被看护重启、换了运行记录后同样接着放下到期。
    for cid in dict.fromkeys(cid for m in mine() for cid in m['case_ids']):
        try:info=manager.cases.load(cid).get('read_hold') or {}
        except (FileNotFoundError,KeyError,AttributeError):continue
        if (info.get('held_until') or 0)>time.time() and cid not in held:
            sync_due[cid]=max(sync_due.get(cid,0),info['held_until']);read_failures[cid]=info.get('attempts',3)
            held[cid]={'status':'held','summary':info.get('summary') or '沟通页读取连续超时，岗位放下中','attempts':info.get('attempts',3),'max_attempts':3,'next_check_at':info['held_until'],'held_until':info['held_until'],'at':info.get('at')}
    while True:
        await manager.checkpoint(job)
        # 12-11 现场：休息、等预算时这里每秒执行一次，原先每次把全部岗位整份读出来（约 29MB，两个执行器合计每圈占住事件循环约 2.7 秒，
        # 浏览器读取跟着超时）。等待中只查队列（realign=False）；简历目标只有按目标数停止的任务才数。
        apply_safe_point_changes(manager,job,P.platform,realign=False)
        for member in manager.account_execution.members():
            if member['status']!='running' or member.get('environment_id',BOSS_ENV)!=env:continue  # 只管本平台环境的任务
            definition=manager.definitions.get(member['id'])
            if definition['config'].get('sourcing_mode','continuous')!='quota':continue
            goal=definition['config'].get('target_resumes',1)
            people=[c for cid in member['case_ids'] for c in manager.cases.load(cid)['candidates'].values() if not c.get('alias_of')]
            if sum(bool(c.get('resumes')) for c in people)>=goal:
                manager.account_execution.set_task(member['id'],member['case_ids'],'completed',reason='resume_target_reached')
                manager.event(job,'step','岗位任务已达到简历目标（联系方式非必需），停止该任务新增动作')
        resume_verification(manager,job)
        # 11-28 警告后降强度：连续运行约 50 分钟后休息 10–20 分钟（account_execution.duty_tick）。休息期间这里直接等：不收件、不首聊、不做代办、不做页面检查和自愈。
        rest=_duty(manager,'duty_rest',env)
        if rest:
            await _close_search_list(P,session,'resting')  # 12-13 日报：休息时不留找人标签页
            if job.get('autopilot_stage')!='resting' or job.get('next_check_at')!=rest:
                job.update(autopilot_stage='resting',active_case_id=None,next_check_at=rest)
                manager.event(job,'step',f'执行器已连续运行约 50 分钟，休息约 {max(1,round((rest-time.time())/60))} 分钟；休息期间不读取、不点击、不跳转页面，来信等休息结束后处理，系统自行继续，不需要处理')
                manager.persist(job)
            await asyncio.sleep(1)
            continue
        ids=manager.account_execution.case_ids(env)
        if not ids:
            # 只给本平台或通用网页（平台 None）的排队运行让席位：另一个平台的排队运行有自己的席位，不让本平台执行器退出。
            from .workbench import job_platform
            if any(r['id']!=job['id'] and r.get('status')=='queued' and job_platform(r) in (P.platform,None) for r in getattr(manager,'jobs',{}).values()):
                job['release_requested']=True
                manager.event(job,'step','全部任务已暂停，自动释放席位给排队任务；本地资料保留')
                return {'status':'succeeded','summary':'已释放待机浏览器席位，排队任务接续；任务暂停状态保留'}
            idle_stage='selection_blocked' if any(r['status']=='blocked' for r in job.get('selection_recovery',{}).values()) else 'standby'
            await _close_search_list(P,session,'standby')  # 12-13 日报：任务全部暂停或结束时关掉找人标签页
            if job.get('autopilot_stage')!=idle_stage:
                job.update(autopilot_stage=idle_stage,active_case_id=None,next_check_at=None)
                manager.event(job,'step','所有任务已暂停或结束，执行器待机；保留浏览器，不操作网站')
                manager.persist(job)
            # 管理员登记的浏览器代办（读取、绑定 BOSS 岗位）：执行时段内在此安全点做一条，做完回沟通页。
            await run_browser_errands(manager,job,session)
            # 只有“系统因页面打不开而暂停”的任务会在执行时段内定时自愈，其他暂停不碰网站。
            await heal_paused_tasks_safely(manager,job,session)
            await asyncio.sleep(1)
            continue
        available=[cid for cid in ids if manager.account_execution.can_send(cid,**ekw)]
        # 11-28 警告后降强度：本小时整页跳转用完（round_availability 的 action_budget_navigate）也不开始新的一轮，等下一个整点。
        if available and not getattr(manager.account_execution,'navigation_room',lambda need:True)(1,**ekw):available=[]
        if available and getattr(manager.account_execution,'burst_until',lambda **kw:None)(**ekw):available=[]  # 12-24：低速期最近 10 分钟操作较多，不开始下一轮
        if not available:
            states=[(getattr(manager.account_execution,'round_availability',None) or manager.account_execution.availability)(cid,**ekw) for cid in ids]
            next_at=min((s['next_at'] for s in states if s and s.get('next_at')),default=None)
            stage=('release_changed' if any(s and s.get('state')=='release_changed' for s in states) else
                   'job_not_validated' if any(s and s.get('state')=='job_not_validated' for s in states) else
                   'needs_rebind' if any(s and s.get('state')=='needs_rebind' for s in states) else
                   'action_budget_day' if any(s and s.get('state')=='action_budget_day' for s in states) else 'action_budget_hour' if any(s and s.get('state')=='action_budget_hour' for s in states) else
                   'action_budget_navigate' if any(s and s.get('state')=='action_budget_navigate' for s in states) else
                   'action_budget_burst' if any(s and s.get('state')=='action_budget_burst' for s in states) else
                   'resting' if any(s and s.get('state')=='resting' for s in states) else 'outside_window' if any(s and s.get('state')=='outside_window' for s in states) else 'waiting_policy')
            if job.get('autopilot_stage')!=stage:
                job.update(autopilot_stage=stage,active_case_id=None,next_check_at=next_at)
                # 版本变化不会自己好：必须明确告诉管理员，不能和“等待执行时段”混在一起。
                budget=manager.account_execution.action_budget(**ekw) if stage.startswith('action_budget') else {}
                manager.event(job,'step','发布版本已变化，任务暂停发送；请暂停并恢复任务以绑定新版本' if stage=='release_changed'
                              else '部分岗位验收已失效，这些岗位暂停发送，其他岗位继续' if stage=='job_not_validated'
                              # 12-12 账号交接：岗位还没在新账号里重新绑定职位；待办 account_rebind 由 attention 生成，绑定后自动关闭。
                              else '账号已交接，部分岗位要在新账号里重新绑定职位，这些岗位暂停收件和首聊，其他岗位继续' if stage=='needs_rebind'
                              # 11-28 第二批 D：页面操作预算用完只等不碰页面；当天用完由 attention 生成待办，次日自动关闭。
                              else f'本小时页面操作已达上限（{budget["hour_used"]}/{budget["hour_limit"]}），等到下一个整点再操作页面；期间不点击、不输入、不刷新、不打开会话，整点后收件和回复照常继续，系统自行恢复，不需要处理' if stage=='action_budget_hour'
                              else BURST_WAIT_MESSAGE if stage=='action_budget_burst'
                              else f'本小时整页跳转已达上限（{budget["navigate_used"]}/{budget["navigate_limit"]}），等到下一个整点再操作页面；期间不点击、不输入、不刷新、不打开会话，整点后收件和回复照常继续，系统自行恢复，不需要处理' if stage=='action_budget_navigate'
                              else f'今天的页面操作已达上限（{budget["day_used"]}/{budget["day_limit"]}），今天不再操作页面，任务保持运行，下一个执行时段开始后自动继续，没处理完的来信顺延到那时；已生成待办，过了今天自动关闭，暂不需要处理' if stage=='action_budget_day'
                              else '任务等待允许的执行时段或规划完成；保留登录资料，不操作网站')
                manager.persist(job)
            # 12-13 日报：时段结束、休息、版本或验收失效、等页面操作预算都关掉找人标签页（关是收尾、不被预算拦）：
            # 这些等待里不走到每轮的 tend，留着就没人查它上面的风险提示、列表有效期也没人管（Fix round 1）。
            await _close_search_list(P,session,stage)
            # 12-06 管理员：执行时段外等待时，排队的岗位维护代办（读职位列表、绑定、读 JD）照样在这个安全点做；休息、预算用完时不做。
            if stage=='outside_window':await browser_errands.maintenance_at_safe_point(manager,job,session)
            await asyncio.sleep(1)
            continue
        # 连续运行满约 50 分钟：定下休息，本轮不再碰页面，回到上面等。
        if _duty(manager,'duty_tick',env):continue
        cycle+=1;job['autopilot_cycle']=cycle;restart_pass=False
        # 12-11：每轮开工前（还没持有任何岗位数据）做一次待答指针的兜底纠正，不再每秒做；只看本平台在寻访的岗位，撤下的不读。
        from .faq_answers import realign_owed_questions
        realign_owed_questions(manager,P.platform,case_ids=ids)
        # 12-04 现场：Mac 夜里睡眠，执行浏览器在时段外断开，开窗第一下打开页面报 TargetClosedError，被当成执行器出错、重启后跑只读核对轮。
        # 每轮碰页面之前先看浏览器还在不在：不在就报带类型的单条级错误，看护照常有上限地重启，但不跑只读核对轮（没有进行中的操作）。
        alive=getattr(manager,'browser_alive',None)
        if alive and not alive(session):raise SourcingError('执行浏览器在空闲时已关闭（没有进行中的操作）',error_level='item',error_code='browser_closed_idle')
        # 12-02 猎聘第 3b 批 Task 7：当天第一轮评一次首聊级别（猎聘自动首聊阶段才评；BOSS 没有级别，不做）。只读写本机的库。
        evaluate_outreach_level(manager,job,P)
        job['case_results']=held.copy();job['inbound_resume_cases']=[]
        # 12-13 日报：找人标签页还开着时，列表不能再接着看就关掉，能接着看就只读查一次它上面的风险提示（只有猎聘有）。
        tend=getattr(getattr(P,'recommend',None),'tend',None)
        if tend:await tend(session)
        # 安全点（未持有任何会话）：做一条浏览器代办（读取、绑定 BOSS 岗位），做完回沟通页再做页面检查；页面级问题照常停止。
        await run_browser_errands(manager,job,session)
        # 11-29 猎聘第 2 批 Task 8：当天第一轮读一次平台额度（整页跳转余量够时；BOSS 没有额度读取，不做）。本批只记录。
        await read_platform_quota(manager,session)
        # 每轮开始前对当前 BOSS 页做一次只读健康检查；卡在加载等情况先自愈，掉登录、验证交给后续读取按原流程处理。没有页面自愈的平台不做。
        if P.self_heal:
            health=await check_page_health(session)
            try:_raise_access_problem(manager,P,health.get('reason') if isinstance(health,dict) else None)
            except PlatformRiskNotice as exc:_risk_stop(manager,job,exc.notice)
        # 安全点：其他任务在运行时，系统因页面打不开而暂停的任务同样按间隔自愈、恢复（规则与待机时相同）。
        await heal_paused_tasks_safely(manager,job,session)
        # 11-28 第三批 A：本轮列表只读一次、各岗位要滚出来的会话合并成一张清单滚一遍；本轮结束即作废。
        P.chat.begin_list_round(session,cycle,_round_reveal_targets(manager,job,ids,sync_due,env))
        round_started=time.time();round_read=False
        inbox_waiting=False   # 12-03 回复优先：本轮有岗位的收件因页面操作预算暂缓时，本轮不开首聊批次
        # Paused memberships perform no browser operations, including reads.
        for cid in ids:
            await manager.checkpoint(job)
            if not manager.account_execution.can_send(cid,**ekw):continue
            if sync_due.get(cid,0)>time.time():continue
            case=manager.cases.load(cid);job['active_case_id']=cid
            enabled=manager.account_execution.can_send(cid,**ekw) and case.get('autonomy',{}).get('enabled')
            job['params']['read_only']=not enabled
            job['params'].pop('inbound_resume_accept',None)
            try:
                recovery=unresolved(job,cid)
                if recovery:
                    job.update(autopilot_stage='selection_retry',next_check_at=None)
                    manager.persist(job)
                    repair=await P.chat.recover_chat_selection(session)
                    if repair['status']=='blocked':
                        record=selection_failure(manager,job,case,block_reason=repair['reason'])
                        await preserve_scene(manager,job,record,session)
                        held[cid]=job['case_results'][cid]
                        continue
                    # Recovery of the menu is not proof of the target conversation.
                    # Only a complete verified pass below clears this incident.
                    await manager.checkpoint(job)
                    if not manager.account_execution.can_send(cid,**ekw):continue
                job['autopilot_stage']='sync_history';manager.persist(job)
                # 恢复核验轮次只读；候选人主动申请发简历并已核验会话时，同意接收仍在执行边界内。
                # 看护自动重启的运行（restart_readonly）里，每个岗位第一次收件同样只读；本轮也不首聊。
                first=cid in (job.get('restart_readonly') or [])
                # 11-29 猎聘第 2 批：只读接入的平台每个岗位都按恢复轮次收件，强制只读，连同意接收简历也不做。
                with recovery_pass(job['params'],bool(recovery) or first or not P.writes_enabled,accept_inbound=P.writes_enabled):
                    count=await sync_and_follow(manager,job,session,case)
                # 12-06 现场：恢复记录里没有具体待核的会话（失败时没带会话编号），12-04 起恢复轮一个会话都不打开；这时沟通列表正常读完就算通过，
                # 不再因为“没打开过会话”判失败、第 3 次暂停整个任务。有具体待核会话时照旧要实际核验证据（目标缺失由 sync_and_follow 自己抛出）。
                if recovery and count<1 and (recovery.get('failures') or [])[:1]:
                    raise ChatSelectionUnavailable('恢复后仍缺少实际会话核验证据',stage='recover_verify',reason='target_unverified')
                selection_recovered(manager,job,cid);round_read=True
                if first:
                    job['restart_readonly']=[k for k in job['restart_readonly'] if k!=cid];job['restart_readonly_tried']=[k for k in job.get('restart_readonly_tried') or [] if k!=cid];restart_pass=True
                    job['inbox_after_restart']={**(job.get('inbox_after_restart') or {}),cid:time.time()+INBOX_AFTER_RESTART_HOLD};job.pop('inbox_after_restart_noted',None);manager.persist(job)
                    from .logbook import log
                    log('state',type='restart_read_only_pass',case_id=cid,actor='executor',reason=(job.get('restart_readonly_reasons') or {}).get(cid,'auto_restart_after_error'),loaded_conversations=count)
                elif not recovery and cid in (job.get('inbox_after_restart') or {}):
                    # 12-10：只读轮之后的第一轮正常收件做完了，首聊可以开了。恢复核验轮也是只读，不算。
                    job['inbox_after_restart']={k:v for k,v in job['inbox_after_restart'].items() if k!=cid};manager.persist(job)
                job['params']['read_only']=not enabled
                # 12-10：只读轮之后不等约 20 分钟的收件基准，约 1–2 分钟后就做一轮正常收件。
                sync_due[cid]=time.time()+jitter(INBOX_AFTER_RESTART_SECONDS if first else 20 if cid in job.get('inbound_resume_cases',[]) and _quick_resume_reread(job,cid) else poll_seconds(case))
                held.pop(cid,None)
                read_failures.pop(cid,None)
                job.get('read_recovery',{}).pop(cid,None)
                fresh=manager.cases.load(cid)
                if fresh.get('read_hold'):fresh.pop('read_hold');manager.cases.save(fresh)  # 读取成功：连续放下次数清零，job_read_held 待办随之关闭
                if hasattr(manager,'verify_account_plan'):
                    for member in manager.account_execution.members():
                        if cid in member['case_ids']:manager.verify_account_plan(member['id'],cid,job['id'])
                job['case_results'][cid]={'status':'running' if enabled else 'paused','loaded_conversations':count,'at':time.time()}
            except ChatSelectionUnavailable as exc:
                if not manager.account_execution.can_send(cid,**ekw):continue
                record=selection_failure(manager,job,case,exc)
                if cid in (job.get('restart_readonly') or []) and cid not in (job.get('restart_readonly_tried') or []):
                    job['restart_readonly_tried']=[*(job.get('restart_readonly_tried') or []),cid];manager.persist(job)  # 12-10：这次重启后试过了，之后只停自己的首聊
                await preserve_scene(manager,job,record,session)
                held[cid]=job['case_results'][cid]
                sync_due[cid]=record.get('next_check_at') or 0
            except ObservationUnavailable as exc:
                attempts=read_failures.get(cid,0)+1
                read_failures[cid]=attempts
                retry_at=time.time()+jitter(poll_seconds(case))
                sync_due[cid]=retry_at
                info={'status':'held','summary':str(exc),'attempts':attempts,'max_attempts':3,
                      'next_check_at':retry_at if attempts<3 else None,'at':time.time()}
                held[cid]=job['case_results'][cid]=info
                job.setdefault('read_recovery',{})[cid]=info.copy()
                manager.persist(job)
                if attempts>=3:
                    # 只有所有可运行岗位都已连续 3 次读取超时才是页面级问题（交给页面自愈与执行器看护）；否则只放下这个岗位约 30 分钟，其他岗位照常。
                    if all(read_failures.get(k,0)>=3 for k in available if manager.account_execution.can_send(k,**ekw)):
                        raise SourcingError('沟通页面连续 3 次读取超时，已停止本轮执行；系统会自动重启执行器并先只读核对原会话，不会重复发送已有消息，多次自动重启仍失败时才需要管理员处理。') from exc
                    until=time.time()+jitter(1800);sync_due[cid]=until
                    info.update(next_check_at=until,held_until=until)
                    held[cid]=job['case_results'][cid]=info;job['read_recovery'][cid]=info.copy()
                    manager.persist(job)
                    # 连续放下次数存在岗位上（执行器重启后仍在）；连续 3 次由 attention 生成 job_read_held 待办，读取成功后清零。
                    fresh=manager.cases.load(cid);holds=(fresh.get('read_hold') or {}).get('holds',0)+1
                    fresh['read_hold']={'holds':holds,'held_until':until,'attempts':attempts,'at':time.time(),'summary':str(exc)[:200]};manager.cases.save(fresh)
                    from .logbook import log
                    log('state',type='job_read_held',case_id=cid,actor='executor',reason='consecutive_read_timeouts',attempts=attempts,held_until=until,holds=holds)
                    manager.event(job,'step',f'该岗位沟通页读取已连续 {attempts} 次超时，只放下该岗位约 30 分钟后自动重读，其他岗位照常收件和开聊；'
                                  +(f'这个岗位已连续 {holds} 次被放下，已生成待办，请管理员查看执行浏览器里这个岗位的沟通页' if holds>=3 else '系统自行恢复，暂不需要人处理'))
                    continue
                manager.event(job,'step',f'沟通页面读取暂未完成（{attempts}/3），按任务收件间隔等待后重读；期间不新增开聊')
            except ActionBudgetExhausted as exc:
                # Fix round 1：页面操作预算（含整页跳转子预算）拒绝不是页面或会话的问题：不计恢复次数、不放下、不暂停，等预算恢复后再读这个岗位。
                until=exc.next_at or time.time()+jitter(poll_seconds(case))
                sync_due[cid]=max(sync_due.get(cid,0),until);inbox_waiting=True
                job['case_results'][cid]={'status':'waiting','summary':str(exc),'at':time.time()}
                from .logbook import log
                log('state',type='action_budget_wait',case_id=cid,scope=exc.scope,actor='executor',reason='action_budget',stage='sync',until=until)
                if job.get('budget_wait_noted')!=[exc.scope,until]:
                    job['budget_wait_noted']=[exc.scope,until];manager.persist(job)
                    manager.event(job,'step','收件暂缓：'+str(exc)+'。不算读取失败，不暂停任务，预算恢复后系统自行继续，不需要处理')
            except SourcingError as exc:
                if not manager.account_execution.can_send(cid,**ekw):
                    job['case_results'][cid]={'status':'waiting','summary':'到达任务执行边界，等待下一允许时段','at':time.time()}
                    continue
                if page_level(exc,('登录','校验','过于频繁','账号存在异常'),'autopilot.sync'):raise
                if unresolved(job,cid):
                    # A menu reload followed by an unverifiable target is still
                    # the same failed recovery, not a fresh unlimited loop.
                    failure=ChatSelectionUnavailable('恢复后仍未核验目标会话',stage='recover_verify',reason='target_unverified',exception_type=type(exc).__name__)
                    record=selection_failure(manager,job,case,failure)
                    await preserve_scene(manager,job,record,session)
                    held[cid]=job['case_results'][cid]
                    sync_due[cid]=record.get('next_check_at') or 0
                    continue
                job['case_results'][cid]={'status':'held','summary':str(exc),'at':time.time()}
                held[cid]=job['case_results'][cid]
                sync_due[cid]=time.time()+jitter(poll_seconds(case))
                manager.event(job,'step','岗位读取待下轮核验：'+str(exc))
        job['params']['read_only']=False
        P.chat.end_list_round(session)
        # 12-24 issue #86：管理员恢复后的第一轮正常做完，这次账号异常才算结束，从这时起低速到次日 24 点。
        if round_read and hasattr(manager,'incident_round_done'):manager.incident_round_done(P.platform,round_started)
        # 还有没打开的简历接收申请时，先回到收件，本轮不新增开聊。只读接入的平台不同意接收、不首聊、不排开聊批次。
        if not (P.writes_enabled and P.outreach_enabled):pass  # 12-01 3a 设计 5.1：可写不等于可首聊
        elif P.platform=='boss' and job['params'].get('new_contacts') and _low_speed(env,getattr(manager.account_execution,'db',None)):
            # 12-24 issue #86：账号异常恢复后低速到次日 24 点，期间不首聊；每天说一次。
            if job.get('low_speed_noted')!=day_key():
                job['low_speed_noted']=day_key();manager.persist(job);manager.event(job,'step',LOW_SPEED_NO_OUTREACH)
        elif job.get('inbound_resume_cases'):
            manager.event(job,'step','有候选人正在申请发送简历，先完成同意接收，本轮不新增开聊')
        elif job['params'].get('new_contacts') and not inbox_waiting and _reply_backlog(manager,ids,P.platform):
            # 12-03 14:03 现场：重启后的只读轮把收件读完了但不回复，接着就开了首聊；还有 22 位的来信没回。有来信没回（且没在暂缓）就先不首聊。
            if job.get('reply_first_noted')!=cycle:
                job['reply_first_noted']=cycle;manager.persist(job)
                manager.event(job,'step',REPLY_FIRST_MESSAGE)
        elif inbox_waiting and job['params'].get('new_contacts'):
            # 12-03 管理员：回复优先。收件因页面操作预算没读完时，预算先留给来信，本轮不新增开聊。
            if job.get('inbox_first_noted')!=cycle:
                job['inbox_first_noted']=cycle;manager.persist(job)
                manager.event(job,'step',INBOX_FIRST_MESSAGE)
        elif job['params'].get('new_contacts'):
            # 每个运行中的任务每轮至多开一批：按当天额度与岗位权重选岗位；推荐页今天没人可联系的岗位当天让出额度，次日恢复。
            day=day_key();drained=list((job.get('outreach_exhausted') or {}).get(day) or [])
            job['outreach_exhausted']={day:drained} if drained else {}
            members=mine()
            # 下一批先轮到上一批之后的任务：批次之间要隔约 15 分钟，固定从第一个任务开始会让后面的任务一直等。
            last=job.get('outreach_last_task');order=[m['id'] for m in members]
            if last in order:members=members[order.index(last)+1:]+members[:order.index(last)+1]
            hour_cap=_outreach_hour_cap(manager,[m for m in members if m['status']=='running'],time.time(),P.platform)
            # 每轮算一次本小时占位数与最近一次占位时间（开过一批后再刷新）；都来自岗位上的占位记录，换运行记录（重启、恢复）不清零。
            # 12-02 猎聘第 3b 批：小时计数、批次间隔的锚点都只看本执行器平台的岗位；间隔和每批审阅数有级别的平台按当前级别，BOSS 用原常量。
            level=job_quota.level_limits(getattr(manager,'db',None),P.platform)
            def outreach_clock():return job_quota.hour_attempts(manager.cases,time.time(),platform=P.platform),job_quota.latest_attempt_at(manager.cases,platform=P.platform)
            def gap_until(latest,batch_gap=OUTREACH_BATCH_GAP if level is None else level.batch_gap):
                # 下一批不早于最近一次占位 + jitter(900)；同一锚点只抽一次随机，不每轮重抽。
                if latest is None:return 0
                gap=job.get('outreach_gap') or {}
                if gap.get('anchor')!=latest:gap=job['outreach_gap']={'anchor':latest,'until':latest+jitter(batch_gap)};manager.persist(job)
                return gap['until']
            hour_used,latest=outreach_clock() if hour_cap>0 else (0,None)
            # 12-02 猎聘第 3b 批 Task 5：猎聘人工阶段有首聊在等管理员代点（或今天已交满）时不开批，收件、回复和追聊照常。
            if _liepin_manual_hold(manager,P):members=[]
            drained=_release_setup_parked(manager,job,day,drained)
            for member in members:
                if not job['params'].get('new_contacts'):break
                if member['status']!='running':continue
                # 自动重启后的只读轮次：本轮不首聊；任务里还有岗位没做完只读核对时也不首聊。
                # 12-10：这次重启后已试过、仍卡在选中恢复里的岗位只停自己，不让别的岗位跟着等（restart_blocks_outreach）。
                if restart_pass or restart_blocks_outreach(job,member['case_ids']):continue
                open_ids=outreach_candidates_after_restart(job,member['case_ids'])
                # 12-10：只读轮之后先做一轮正常收件，做完之前不首聊（有上限，见 INBOX_AFTER_RESTART_HOLD）。
                if outreach_waits_for_inbox(job,open_ids):
                    if not job.get('inbox_after_restart_noted'):  # 一次恢复只提示一次，不每轮刷一条
                        job['inbox_after_restart_noted']=True;manager.persist(job)
                        manager.event(job,'step',INBOX_AFTER_RESTART_MESSAGE)
                    continue
                if risk_notice_holds_outreach(member):
                    if (job.get('risk_outreach_held') or {}).get(member['id'])!=day:
                        job['risk_outreach_held']={**(job.get('risk_outreach_held') or {}),member['id']:day};manager.persist(job)
                        from .logbook import log
                        log('state',type='outreach_held',task_id=member['id'],actor='system',reason='platform_risk_notice',day=day,level=risk_record_level(member.get('platform_risk') or {}))
                        manager.event(job,'step',RISK_HOLD_MESSAGES[risk_record_level(member.get('platform_risk') or {})])
                    continue
                if risk_hold_waived(member) and (job.get('risk_hold_waived') or {}).get(member['id'])!=day:
                    job['risk_hold_waived']={**(job.get('risk_hold_waived') or {}),member['id']:day};manager.persist(job)
                    from .logbook import log
                    log('state',type='outreach_hold_waived',task_id=member['id'],actor='admin',reason='admin_waiver_hard_risk_second_day',day=day)
                    manager.event(job,'step',RISK_HOLD_WAIVED_MESSAGE)
                # 两批首聊之间按账号至少隔约 15 分钟；本小时首聊到上限就等下一个整点，收件和回复照常。
                if hour_cap<=0 or time.time()<gap_until(latest):continue
                if hour_used>=hour_cap:
                    hour_end=job_quota.hour_bounds(time.time())[1]
                    if job.get('outreach_hour_wait')!=hour_end:
                        job['outreach_hour_wait']=hour_end;manager.persist(job)
                        from .logbook import log
                        log('state',type='outreach_hour_cap',task_id=member['id'],actor='executor',reason='hourly_first_contact_cap',used=hour_used,cap=hour_cap,until=hour_end)
                        manager.event(job,'step',f'本小时首聊已达上限（{hour_used}/{hour_cap}），等到下一个整点再继续首聊，收件和回复照常；每天额度是上限不是目标，系统自行控制节奏，不需要处理')
                    continue
                # 11-28 二批终审：一批首聊要连着做完；本小时或今天剩下的页面操作不到 ACTION_HEADROOM 次就不开批，收件和回复照常。
                # 12-03 回复优先：另给下一轮收件留 OUTREACH_INBOX_RESERVE 次（一批首聊约用掉 25–30 次，留余量免得来信又排到下一个整点）。
                if not _page_room(manager,env) or not _inbox_reserve_room(manager,env):continue
                open_list_of=getattr(P.recommend,'continuable',None)
                # 仅本轮确认为缺事实的岗位让出份额。历史提示不能覆盖冷却、暂停、隔离等门禁。
                missing_now=set()
                cid=_pick_outreach_case(manager,member,lambda c,open_ids=open_ids:c in open_ids and _outreach_ready(manager,job,c,held,due,env,missing_now=missing_now),drained,day,P.platform,yielding=lambda:missing_now,
                                        prefer=open_list_of(session) if open_list_of else None)
                if cid is None:continue
                case=manager.cases.load(cid)
                job['active_case_id']=cid;job['autopilot_stage']='first_contact'
                from . import screening
                from .greeting_policy import GreetingUnavailable,block as block_greeting
                confirmed=0;outcome=None
                # 每批提交次数在 1～3 次间随机，避免每轮固定连续打招呼 3 次。
                # 11-28 第二批 C：本小时剩余次数不足时截断，不突破每小时上限。
                contact_attempts=min(random.randint(*_batch_range(level)),hour_cap-hour_used)
                # Fix round 1：整批共用一个审阅额度（每批最多打开 3 份资料），不是每次提交各 3 份。
                job['outreach_review_budget']=_review_budget(getattr(manager,'db',None),P.platform)
                manager.event(job,'step',f'开始主动开聊批次，最多提交 {contact_attempts} 次')
                # 12-02 猎聘第 3b 批 Task 5：猎聘每批重新定条件搜索，开批前清掉上一批的找人记录（否则再次进入会被当成同一批、拿到空列表）；BOSS 没有这一步。
                # 12-12：这一批还是上一批的岗位、它的找人列表还能接着看时不清（reset 自己判断），open_list 接着看、不再搜索。
                if getattr(P.recommend,'reset',None):P.recommend.reset(session,cid)
                funnel=new_funnel()  # 12-12：这一批在列表上的计数，批次结束写一条审计
                try:session._outreach_funnel=funnel
                except AttributeError:funnel=None
                try:
                    for _ in range(contact_attempts):
                        if not job['params'].get('new_contacts') or not manager.account_execution.can_send(cid,**ekw):
                            break
                        await manager.checkpoint(job)
                        # 11-29 Fix round 2：本批审阅额度已用完就结束本批，不再进推荐页空跑一次（也不因此记“受阻”退避）。
                        if job.get('outreach_review_budget',1)<=0:break
                        outcome=await first_contact(manager,job,session,manager.cases.load(cid))
                        if outcome!='contacted':
                            break
                        confirmed+=1
                except (GreetingUnavailable,GreetingVerificationError) as exc:
                    block_greeting(manager,job,case,str(exc));due[cid]=time.time()+jitter(600)
                except ActionBudgetExhausted as exc:
                    # Fix round 1：预算（含整页跳转子预算）拒绝不算开聊入口失败：不累计当天入口失败次数，等预算恢复（下一个整点）再开批。
                    until=exc.next_at or time.time()+jitter(900)
                    due[cid]=max(due.get(cid,0),until)
                    from .logbook import log
                    log('state',type='action_budget_wait',case_id=cid,scope=exc.scope,actor='executor',reason='action_budget',stage='first_contact',until=until)
                    manager.event(job,'step','首聊暂缓：'+str(exc)+'。不算开聊入口失败，预算恢复后系统自行继续，不需要处理')
                except (SourcingError,screening.ScreeningUnavailable) as exc:
                    # 12-24 猎聘现场（issue #84）：模型网关断了一下，定不出搜索条件（ScreeningUnavailable）原来没人接，整个执行器跟着退出重启；同样只放下这个岗位的首聊。
                    if manager.account_execution.can_send(cid,**ekw):
                        # 登录、平台验证、频繁、账号异常是页面级问题，仍停止任务等人处理；
                        # 其他开聊入口问题（推荐页没加载出来、控件找不到）只暂缓开聊，收件和回复照常。
                        if isinstance(exc,SourcingError) and page_level(exc,('登录','校验','验证','过于频繁','账号存在异常'),'autopilot.outreach'):raise
                        due[cid]=time.time()+jitter(900)
                        from .logbook import log
                        log('state',type='outreach_deferred',case_id=cid,reason=str(exc)[:200])
                        # 当天该岗位开聊入口失败次数（attention 累计到 3 次生成待办）；只保留当天，次日清零。
                        daily=job.get('outreach_deferrals');counts=daily.get(day) if isinstance(daily,dict) else None
                        counts=counts if isinstance(counts,dict) else {}
                        reasons=(job.get('outreach_deferral_reasons') or {}).get(day) or {}
                        job['outreach_deferral_reasons']={day:{**reasons,cid:str(exc)[:200]}}
                        job['outreach_deferrals']={day:{**counts,cid:counts.get(cid,0)+1}};manager.persist(job)
                        manager.event(job,'step','主动开聊入口暂不可用（'+str(exc)[:60]+'），先继续处理收件，约 15 分钟后重试开聊')
                finally:
                    job.pop('outreach_review_budget',None)
                    note_outreach_batch(manager,funnel,cid,confirmed,outcome,P.platform)
                    # 12-12：这一批是不是接着上一批的列表看的；记下列表上还剩几张没看，下一批同岗位可以接着看（只有猎聘有）。
                    list_continued=bool(getattr(P.recommend,'continued',lambda _s:False)(session))
                    # 12-23 终审：这次搜到的人太少、还能放宽（只有猎聘有）；finish、park 之前先问。
                    list_too_few=bool(getattr(P.recommend,'too_few',lambda _s:False)(session))
                    if getattr(P.recommend,'finish',None):P.recommend.finish(session,funnel.get('left') if isinstance(funnel,dict) and outcome in ('contacted','blocked') else None)
                    if funnel is not None:session._outreach_funnel=None
                    # 11-28 警告后降强度：开聊批次结束后不再立即重读沟通列表（原来每批成功后把各岗位收件时间清零），收件仍按约 20 分钟的轮询间隔。
                    manager.event(job,'step',f'主动开聊批次结束，已提交 {confirmed} 次，收件按轮询间隔继续')
                # 12-13 日报：批次结束切回沟通页标签页（不跳转）；列表还能接着看就留着找人标签页，否则关掉。页面级问题不走到这里，由执行器退出时关。
                park=getattr(P.recommend,'park',None)
                if park:await park(session)
                # 12-02 猎聘第 3b 批 Task 5：first_contact 自己把岗位记入当天 outreach_exhausted（招呼语含联系方式、开聊弹窗对不上）时并进本轮名单。
                for parked in (job.get('outreach_exhausted') or {}).get(day) or []:
                    if parked not in drained:drained.append(parked)
                if drained:job['outreach_exhausted']={day:drained}
                # 12-12：接着上一批的列表看、这次没有可联系的人，只说明这份列表看完了，不算岗位今天没人：不让出额度，下一批重新搜索。
                if outcome=='no_candidates' and not confirmed and not list_continued and list_too_few:
                    # 12-23 终审：收紧后搜到的人太少（800 人收紧成 0 人）不是岗位今天没人：不让出额度，像本批都不合适一样约 12 分钟后放宽一档再找；放宽到头仍没人才走下面。
                    wait=_screened_out_backoff(P.platform);due[cid]=max(due.get(cid,0),time.time()+jitter(wait))
                    from .logbook import log
                    log('state',type='outreach_search_too_few',case_id=cid,task_id=member['id'],actor='executor',reason='too_few_results')
                    manager.event(job,'step',f'该岗位这次搜索结果太少，没有可联系的人，约 {round(wait/60)} 分钟后放宽条件再找')
                elif outcome=='no_candidates' and not confirmed and not list_continued:
                    drained.append(cid);job['outreach_exhausted']={day:drained};manager.persist(job)
                    from .logbook import log
                    log('state',type='outreach_exhausted',case_id=cid,task_id=member['id'],actor='executor',reason='no_candidates')
                    manager.event(job,'step','该岗位今天推荐页暂无可联系的人，额度让给其他岗位')
                if outcome=='views_exhausted':
                    # 今天打开资料已到上限（first_contact 已发事件）：本岗位当天不再进入推荐页，剩余首聊额度让给其他岗位，次日恢复。
                    drained.append(cid);job['outreach_exhausted']={day:drained};manager.persist(job)
                    from .logbook import log
                    log('state',type='outreach_exhausted',case_id=cid,task_id=member['id'],actor='executor',reason='profile_view_cap')
                if outcome=='screened_out':
                    # 本批打开的人都不符合必须项或初筛暂不可用：先让其他岗位开聊，约 30 分钟后再看；不算今天没人可联系，不让出当天额度。
                    wait=_screened_out_backoff(P.platform);due[cid]=max(due.get(cid,0),time.time()+jitter(wait))
                    from .logbook import log
                    log('state',type='outreach_screened_out',case_id=cid,task_id=member['id'],actor='executor',reason='all_reviewed_rejected_or_unscreened')
                    manager.event(job,'step',f'该岗位本批审阅的人不符合必须项或初筛暂不可用，先让其他岗位开聊，约 {round(wait/60)} 分钟后再看')
                if outcome in ('blocked','screened_out','handed_to_admin'):due[cid]=max(due.get(cid,0),time.time()+jitter(OUTREACH_BLOCKED_BACKOFF))
                before=latest;hour_used,latest=outreach_clock()
                # 本批有过占位（含送达未知）就算开过一批：下一批先轮到后面的任务。
                if confirmed or latest!=before:job['outreach_last_task']=member['id'];manager.persist(job)
                due.setdefault(cid,0)
                due[cid]=max(due[cid],time.time()+jitter(30))
                # 首聊已交给管理员代点（猎聘人工阶段）：按受阻处理，本轮其余任务也不再开批；之后每轮由上面的 _liepin_manual_hold 挡住。
                if outcome=='handed_to_admin':break
        # 一轮页面工作结束：记一次活动（定时休息按连续运行算，长轮不清零）。
        _duty(manager,'duty_touch',env)
        active_ids=manager.account_execution.case_ids(env)
        selecting=any(unresolved(job,cid) for cid in active_ids)
        blocked=not active_ids and any(r['status']=='blocked' for r in job.get('selection_recovery',{}).values())
        recovering=bool(available) and all(cid in read_failures for cid in available)
        # 账号执行器的空闲间隔随机抖动，避免每 30 秒整齐醒来一次。
        idle=round(jitter(30))
        next_at=None if blocked else min((sync_due[cid] for cid in available if cid in sync_due),default=time.time()+idle) if recovering or selecting else time.time()+idle
        job.update(active_case_id=None,autopilot_stage='selection_blocked' if blocked else 'selection_retry' if selecting else 'read_retry' if recovering else 'waiting_next_cycle',next_check_at=next_at)
        manager.persist(job)
        for _ in range(idle):
            await asyncio.sleep(1);await manager.checkpoint(job)


async def run_autopilot(manager, job, session):
    if job.get('account_runner'):
        exit_error=None
        try:return await run_account_executor(manager,job,session)
        except BaseException as exc:
            exit_error=exc;raise
        finally:
            adapter_of(session).chat.end_list_round(session)  # 执行器退出（含出错）后不留本轮列表缓存
            # 12-13 日报：执行器退出（出错、浏览器关闭）不留找人标签页；关不掉（管理员接管、已有风险提示、浏览器已关）只记日志。
            # Fix round 1（协调者裁定）：页面级问题退出时原样留给人看（只把沟通页切到前台），找人标签页上是登录、验证、看不懂的弹窗时也留着；下次开工由 sweep 查过风险再关。
            page_exit=isinstance(exit_error,PlatformRiskNotice) or (isinstance(exit_error,SourcingError) and exit_error.error_level=='page')
            try:await _close_search_list(adapter_of(session),session,'executor_exit',keep=page_exit,keep_problem=True)
            except Exception as exc:
                from .logbook import log
                log('state',type='liepin_search',step='tab_close_failed',reason='executor_exit',error_type=type(exc).__name__)
    ids=job['params'].get('case_ids')
    if not ids:return await _run_single(manager,job,session)
    original=dict(job['params']);due={cid:0 for cid in ids};held=set()
    job['case_results']={}
    while True:
        runnable=0
        for cid in ids:
            if cid in held:continue
            case=manager.cases.load(cid)
            if not original.get('read_only') and not case.get('autonomy',{}).get('enabled'):continue
            runnable+=1
            if due[cid]>time.time():continue
            job['active_case_id']=cid
            job['params']={**original,'case_id':cid,'continuous':False}
            try:
                result=await _run_single(manager,job,session)
                job['case_results'][cid]={**result,'at':time.time(),'config_revision':case.get('config_revision',0)}
            except SourcingError as exc:
                job['case_results'][cid]={'status':'held','summary':str(exc),'at':time.time()};held.add(cid)
                manager.cases.audit(manager.cases.load(cid),'batch_case_held',reason=str(exc),run_id=job['id'])
                if page_level(exc,('登录','校验','过于频繁','账号存在异常'),'autopilot.batch_case'):raise
            finally:
                job['params']=original;manager.persist(job)
            due[cid]=time.time()+jitter(poll_seconds(manager.cases.load(cid)))
        if not original.get('continuous') or not runnable or len(held)==len(ids):
            return {'status':'succeeded' if not held else 'failed','summary':f'已处理 {len(ids)} 个岗位；{len(held)} 个岗位待处理异常，详情见分岗位结果。'}
        job.update(autopilot_stage='waiting_next_cycle',next_check_at=min(due[cid] for cid in ids if cid not in held))
        manager.persist(job)
        await asyncio.sleep(1);await manager.checkpoint(job)
