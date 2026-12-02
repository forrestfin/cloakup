from copy import deepcopy

import pytest

from cloakup.sourcing import CaseStore, SourcingError


@pytest.fixture
def case_data(tmp_path):
    store = CaseStore(tmp_path)
    case = store.create('https://www.zhipin.com/web/boss/job/position-1')
    store.bind_job(case, {'title': '知识架构工程师', 'requirements': ['知识库项目经验']})
    store.add_candidate(case, 'person-1', 'https://www.zhipin.com/candidate/1', {'project': '知识库项目'})
    return store, case


def approved(store, case, intent='first_contact'):
    message = store.draft(case, 'person-1', intent, '你好，想和你交流岗位。')
    shown = store.preview(case, 'person-1', message['id'])
    store.approve(case, 'person-1', message['id'], shown['fingerprint'])
    return message


def test_claim_requires_exact_approved_content(case_data):
    store, case = case_data
    m = store.draft(case, 'person-1', 'first_contact', '原文')
    with pytest.raises(SourcingError): store.claim_send(case, 'person-1', m['id'])
    shown = store.preview(case, 'person-1', m['id'])
    m['text'] = '已变化的正文'
    with pytest.raises(SourcingError): store.approve(case, 'person-1', m['id'], shown['fingerprint'])
    shown = store.preview(case, 'person-1', m['id'])
    store.approve(case, 'person-1', m['id'], shown['fingerprint'])
    m['text'] = '确认后再次变化'
    with pytest.raises(SourcingError): store.claim_send(case, 'person-1', m['id'])


def test_new_reply_invalidates_old_draft_and_deduplicates(case_data):
    store, case = case_data
    m = approved(store, case)
    assert store.receive(case, 'person-1', 'reply-1', '请介绍一下岗位')
    assert not store.receive(case, 'person-1', 'reply-1', '请介绍一下岗位')
    assert len(case['candidates']['person-1']['inbox']) == 1
    with pytest.raises(SourcingError): store.claim_send(case, 'person-1', m['id'])
    assert m['status'] == 'stale'


def test_crash_after_claim_does_not_repeat_send(case_data, tmp_path):
    store, case = case_data
    m = approved(store, case)
    store.claim_send(case, 'person-1', m['id'])
    # Normal reads must not declare an in-progress send failed.
    assert store.load(case['id'])['candidates']['person-1']['outbox'][0]['status'] == 'sending'
    restarted = CaseStore(tmp_path)
    recovered = restarted.load(case['id'])
    assert recovered['candidates']['person-1']['status'] == 'delivery_unknown'
    with pytest.raises(SourcingError): restarted.claim_send(recovered, 'person-1', m['id'])
    with pytest.raises(SourcingError): restarted.draft(recovered, 'person-1', 'first_contact', '再次打招呼')
    restarted.confirm_delivery(recovered, 'person-1', m['id'], {'evidence': '人工核实真实会话中存在相同消息'})
    assert recovered['candidates']['person-1']['status'] == 'waiting_reply'


def test_full_conversation_resume_and_human_decision(case_data):
    store, case = case_data
    m = approved(store, case)
    store.claim_send(case, 'person-1', m['id'])
    store.confirm_delivery(case, 'person-1', m['id'], {'evidence': '会话消息ID: first'})
    store.receive(case, 'person-1', 'reply-1', '可以聊聊')
    request = approved(store, case, 'request_resume')
    store.claim_send(case, 'person-1', request['id'])
    store.confirm_delivery(case, 'person-1', request['id'], {'evidence': '会话消息ID: resume-request'})
    assert case['candidates']['person-1']['status'] == 'resume_requested'
    store.attach_resume(case, 'person-1', 'document:resume-1')
    assert case['candidates']['person-1']['status'] == 'resume_received'
    store.decide(case, 'person-1', 'recommended', '顾问已核实相关项目经历')
    store.receive(case, 'person-1', 'reply-2', '谢谢')
    assert case['candidates']['person-1']['status'] == 'recommended'
    assert store.load(case['id'])['candidates']['person-1']['decision']['actor'] == 'consultant'
    with pytest.raises(SourcingError): store.draft(case, 'person-1', 'follow_up', '额外跟进')


def test_job_change_and_opt_out_revoke_send(case_data):
    store, case = case_data
    m = approved(store, case)
    store.bind_job(case, {'title': '另一岗位', 'requirements': ['另一项要求']})
    with pytest.raises(SourcingError): store.claim_send(case, 'person-1', m['id'])
    fresh = approved(store, case)
    store.decide(case, 'person-1', 'do_not_contact', '候选人明确拒绝继续联系')
    with pytest.raises(SourcingError): store.claim_send(case, 'person-1', fresh['id'])


def test_binding_and_identifiers_validated(tmp_path):
    store = CaseStore(tmp_path)
    for link in ('http://www.zhipin.com/job', 'https://www.zhipin.com.attacker.test/job', 'https://attacker.test/job'):
        with pytest.raises(SourcingError): store.create(link)
    with pytest.raises(SourcingError): store.load('../state')
    case = store.create('https://www.zhipin.com/')
    with pytest.raises(SourcingError): store.bind_job(case, {'title': '只有名称，没有JD'})


def test_existing_contact_revokes_pending_draft_without_fabricated_approval(case_data):
    store, case = case_data
    pending = approved(store, case)
    receipt = {'candidate_id': 'person-1', 'job_revision': case['job']['revision'],
               'evidence': '会话中逐字核对正文，显示送达',
               'identity_evidence': '打开的会话履历与已审阅资料一致',
               'delivery_status': 'delivered'}
    observed = store.record_existing_contact(case, 'person-1', 'observed-1', '已有首聊', receipt)
    assert pending['status'] == 'stale'
    assert observed['approved_fingerprint'] is None
    assert 'approved_at' not in observed and 'claimed_at' not in observed
    assert observed['origin'] == 'external_observed'
    assert case['candidates']['person-1']['status'] == 'waiting_reply'
    assert store.record_existing_contact(case, 'person-1', 'observed-1', '已有首聊', receipt) is observed
    with pytest.raises(SourcingError): store.claim_send(case, 'person-1', pending['id'])
    with pytest.raises(SourcingError): store.draft(case, 'person-1', 'first_contact', '重复开聊')
    with pytest.raises(SourcingError): store.record_existing_contact(case, 'person-1', 'observed-1', '不同正文', receipt)


def test_existing_contact_requires_recipient_and_job_evidence(case_data):
    store, case = case_data
    receipt = {'candidate_id': 'person-1', 'job_revision': case['job']['revision'],
               'evidence': '正文与送达标识', 'identity_evidence': '履历核对',
               'delivery_status': 'delivered'}
    for key, bad in [('candidate_id', 'other'), ('job_revision', -1),
                     ('evidence', ''), ('identity_evidence', ''), ('delivery_status', 'unknown')]:
        with pytest.raises(SourcingError):
            store.record_existing_contact(case, 'person-1', 'observed-1', '已有首聊', {**receipt, key: bad})
    assert not case['candidates']['person-1']['outbox']


def test_orphaned_send_claim_recovers_into_candidate_history(tmp_path):
 from cloakup.action_gateway import ActionLedger
 store=CaseStore(tmp_path);case=store.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j')
 store.bind_job(case,{'title':'岗位','requirements':'确认岗位'})
 p=store.add_candidate(case,'p','https://www.zhipin.com/web/chat/index',{'summary':'职业资料'})
 m=store.draft(case,p['id'],'follow_up','您好')
 ledger=ActionLedger(store.db)
 ident=ledger.claim(task_id='case:'+case['id'],resource='candidate:p',capability='send_message',identity='synthetic',run_id='interrupted',expectation={'case_id':case['id'],'candidate_id':p['id'],'message_id':m['id']})
 ledger.transition(ident,'executing')
 restored=CaseStore(tmp_path).load(case['id'])['candidates']['p']
 assert restored['outbox'][0]['status']=='delivery_unknown' and restored['outbox'][0]['operation_id']==ident


def _ledger_state(store, op):
    from cloakup.storage import operations, action_leases
    from sqlalchemy import select
    with store.db.engine.begin() as c:
        state = c.execute(select(operations.c.state).where(operations.c.id == op)).scalar()
        leased = c.execute(select(action_leases.c.operation_id).where(action_leases.c.operation_id == op)).first()
    return state, leased


def test_abort_restores_pre_claim_status(case_data):
    # 11-27 10:28 赵清山：点发送前中止，消息一定没发出，不能记成回执未知、卡住候选人。
    store, case = case_data
    m = approved(store, case)
    before = case['candidates']['person-1']['status']; revision = case['candidates']['person-1']['context_revision']
    store.claim_send(case, 'person-1', m['id'])
    op = m['operation_id'] if 'operation_id' in m else store._message(case['candidates']['person-1'], m['id'])['operation_id']
    store.abort_send(case, 'person-1', m['id'], 'reply_during_typing')
    person = case['candidates']['person-1']; message = store._message(person, m['id'])
    assert message['status'] == 'stale' and message['abort_reason'] == 'reply_during_typing'
    assert person['status'] == before and person['context_revision'] == revision + 1
    assert _ledger_state(store, op) == ('failed', None)
    assert any(a.get('kind') == 'send_aborted' for a in case.get('audit', []))


def test_aborted_send_can_be_reclaimed(case_data):
    store, case = case_data
    m = approved(store, case)
    store.claim_send(case, 'person-1', m['id'])
    store.abort_send(case, 'person-1', m['id'], 'reply_during_typing')
    again = approved(store, case)
    store.claim_send(case, 'person-1', again['id'])
    assert store._message(case['candidates']['person-1'], again['id'])['status'] == 'sending'


def test_abort_after_status_changed_only_fails_ledger(case_data):
    # 评审：发送前授权检查发现消息已不在发送中，中止时不能再抛错，账本也不能停在 executing。
    store, case = case_data
    m = approved(store, case)
    store.claim_send(case, 'person-1', m['id'])
    message = store._message(case['candidates']['person-1'], m['id']); op = message['operation_id']
    message['status'] = 'stale'
    store.abort_send(case, 'person-1', m['id'], 'not_authorized')
    assert _ledger_state(store, op) == ('failed', None)


# 11-28 第三批 E：暂停整单还是只放下一条、看护能不能重启、页面问题原因码，改为按错误类型判断（重构，行为不变）。
# 下表的期望值是改动前在旧代码上实跑记录的（未带类型的同一条文字跑 autopilot 三处关键词、workbench.error_needs_admin、page_problem_of），
# 带类型后必须一致。SYNC/BATCH = autopilot 收件同步与分岗位批处理的关键词；OUTREACH = 开聊批次（多一个“验证”）；GREETING = greeting_policy。
def _error_table():
    from cloakup.access import PlatformRiskNotice
    from cloakup.boss_chat import ChatSelectionUnavailable, SendAborted
    from cloakup.boss_contact import ObservationUnavailable
    login = 'BOSS 已显示登录表单，请在专用窗口重新登录后继续；未执行联系'
    # (错误, 分类, SYNC/BATCH 暂停整单, OUTREACH 暂停整单, GREETING 暂停整单, 看护不重启, 页面问题原因码)
    return [
        (SourcingError(login, error_level='page', error_code='login_required'), ('page', 'login_required'), True, True, True, True, 'login_required'),
        (SourcingError('平台出现校验，自动沟通已停止', error_level='page', error_code='verification_required'), ('page', 'verification_required'), True, True, None, True, 'verification_required'),
        (ObservationUnavailable('沟通页面读取超时，等待下轮重新读取；本次未继续执行后续动作'), ('item', 'read_timeout'), False, False, False, False, None),
        (ObservationUnavailable('岗位内嵌页面尚未加载；未读取或修改'), ('item', 'read_timeout'), False, False, False, False, None),
        (PlatformRiskNotice('操作过于频繁'), ('page', 'platform_risk_notice'), True, True, True, True, None),
        # 没有类型的旧错误：按原关键词表兜底。
        (SourcingError('沟通页尚未就绪，未执行读写；请查看浏览器和登录待办'), (None, None), True, True, True, True, 'login_required'),
        (SourcingError('未找到唯一的实际页面控件：发送'), (None, None), False, False, False, False, None),
        (SendAborted('输入框已有人工草稿，自动沟通未覆盖', reason='existing_draft', typed=False, cleared=False), (None, None), False, False, False, True, 'draft_present'),
        (ChatSelectionUnavailable('平台要求验证，未刷新页面', stage='recover_guard', reason='verification_required'), (None, None), False, True, True, True, 'verification_required'),
        (ChatSelectionUnavailable('发现未发送的草稿，已保留原内容，未刷新页面', stage='recover_guard', reason='draft_present'), (None, None), False, False, False, True, 'draft_present'),
        (SourcingError('页面出现账号存在异常'), (None, None), True, True, True, True, None),
        (RuntimeError('Target closed'), (None, None), False, False, False, False, None),
    ]


SYNC = ('登录', '校验', '过于频繁', '账号存在异常')
OUTREACH = ('登录', '校验', '验证', '过于频繁', '账号存在异常')
GREETING = ('登录', '账号存在异常', '过于频繁', '平台要求验证')


def test_error_types_keep_pause_restart_and_page_problem_decisions(monkeypatch):
    from cloakup import sourcing
    from cloakup.workbench import error_needs_admin, page_problem_of
    monkeypatch.setattr(sourcing, '_UNTYPED_SEEN', set())
    for exc, kind, sync, outreach, greeting, needs_admin, problem in _error_table():
        assert sourcing.classify(exc) == kind, exc
        assert sourcing.page_level(exc, SYNC, 'test') is sync, exc
        assert sourcing.page_level(exc, OUTREACH, 'test') is outreach, exc
        # 平台校验（带类型）不会走到 greeting_policy 的容错里（话术设置页只读内嵌页面和控件），这一格不适用。
        if greeting is not None:assert sourcing.page_level(exc, GREETING, 'test') is greeting, exc
        assert error_needs_admin(exc) is needs_admin, exc
        assert page_problem_of(exc) == problem, exc


def test_typed_page_errors_pause_even_if_reworded():
    # 改措辞不再改变行为：带类型的页面级错误不看文字。
    from cloakup.sourcing import page_level
    from cloakup.workbench import error_needs_admin, page_problem_of
    for code in ('login_required', 'verification_required', 'draft_present', 'page_changed'):
        exc = SourcingError('页面状态异常', error_level='page', error_code=code)
        assert page_level(exc, SYNC, 'test') and page_level(exc, OUTREACH, 'test') and error_needs_admin(exc)
        assert page_problem_of(exc) == (None if code == 'page_changed' else code)
    for code in ('chat_unavailable', 'identity_mismatch', 'read_timeout'):
        exc = SourcingError('登录 校验 过于频繁', error_level='item', error_code=code)
        assert not page_level(exc, OUTREACH, 'test') and not error_needs_admin(exc) and page_problem_of(exc) is None
    with pytest.raises(ValueError):SourcingError('x', error_level='page', error_code='read_timeout')


def test_untyped_errors_log_fallback_once_per_message(monkeypatch):
    from cloakup import sourcing
    logs = []
    monkeypatch.setattr(sourcing, '_UNTYPED_SEEN', set())
    monkeypatch.setattr('cloakup.logbook.log', lambda category, **fields: logs.append((category, fields)))
    old = SourcingError('平台出现校验，自动沟通已停止')
    assert sourcing.page_level(old, SYNC, 'autopilot.sync') and sourcing.page_level(old, SYNC, 'autopilot.sync')
    assert not sourcing.page_level(SourcingError('未找到唯一的实际页面控件：发送'), SYNC, 'autopilot.sync')
    assert sourcing.page_level(SourcingError('平台出现校验，自动沟通已停止', error_level='page', error_code='verification_required'), SYNC, 'autopilot.sync')
    assert [(c, f['type'], f['where'], f['page_level']) for c, f in logs] == [('state', 'untyped_error_fallback', 'autopilot.sync', True), ('state', 'untyped_error_fallback', 'autopilot.sync', False)]


def test_page_level_raise_sites_carry_types():
    # 登录表单、平台校验的报错点直接带类型；文字不变（给管理员的报错与旧记录里的文字保持一致）。
    import pathlib
    import re
    root = pathlib.Path(__file__).parent.parent / 'cloakup'
    for name in ('boss_chat.py', 'boss_recommend.py', 'boss_contact.py'):
        for line in (root / name).read_text().splitlines():
            if re.search(r"raise SourcingError\('(BOSS 已显示登录表单|平台出现校验)", line):assert "error_level='page'" in line, (name, line)
    for name in ('autopilot.py', 'decision_runtime.py', 'greeting_policy.py'):
        assert not re.search(r"any\((t|word) in str\(exc\)", (root / name).read_text()), name


def test_attention_failure_marks_follow_error_type():
    from cloakup.attention import failure_needs_admin
    assert failure_needs_admin({'error': 'SourcingError: 平台出现校验，自动沟通已停止', 'error_class': {'level': 'page', 'code': 'verification_required'}})
    assert not failure_needs_admin({'error': 'ObservationUnavailable: 登录', 'error_class': {'level': 'item', 'code': 'read_timeout'}})
    # 没有类型的旧记录仍按 FAILURE_MARKS。
    assert failure_needs_admin({'error': 'SourcingError: BOSS 已显示登录表单'}) and not failure_needs_admin({'error': 'SourcingError: 平台出现校验，自动沟通已停止'})
