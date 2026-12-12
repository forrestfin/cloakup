import time
from types import SimpleNamespace as NS

from cloakup import account_handover as ah, followup, job_quota
from cloakup.autopilot import daily_attempts


def _msg(handed=False, nudge=False, at=None, intent='first_contact'):
    m = {'intent': intent, 'status': 'sent', 'claimed_at': at or time.time()}
    if handed: m['handed_over'] = True
    if nudge: m['decision'] = {'nudge': True}
    return m


def _store(cases): return NS(list=lambda: cases)


def test_handed_over_messages_leave_daily_hour_latest_and_chase_counts_12_12():
    now = job_quota.hour_bounds(time.time())[0] + 1800  # 小时中点，避免跨整点
    old = _msg(True, at=now - 10); new = _msg(False, at=now - 100)
    cases = [{'id': 'c1', 'platform': 'liepin', 'candidates': {'p': {'outbox': [old, new, _msg(True, True, now - 5), _msg(False, True, now - 50)]}}}]
    store = _store(cases)
    assert daily_attempts(store, 'first_contact', platform='liepin') == 2  # 两条首聊里一条带标记；nudge 也是 first_contact 意图，一条带标记
    from cloakup.autonomy import day_key
    assert job_quota.usage_by_case(store, ['c1'], day_key()) == {'c1': 2}
    assert job_quota.hour_attempts(store, now, platform='liepin') == 2
    assert job_quota.latest_attempt_at(store, platform='liepin') == max(new['claimed_at'], cases[0]['candidates']['p']['outbox'][3]['claimed_at'])
    assert len(followup.chase_times(cases, 'liepin')) == 1


def test_views_after_handover_only_12_12():
    T = time.time() - 600
    case = {'id': 'c1', 'platform': 'liepin', 'account_handover': {'at': T, 'id': 'h1'},
            'candidates': {'a': {'profile_reviewed_at': T - 60}, 'b': {'profile_reviewed_at': T + 60}}}
    from cloakup.autonomy import day_key
    assert job_quota.views_by_case(_store([case]), None, day_key(T + 60), platform='liepin') == {'c1': 1}


def test_new_message_to_a_handed_over_person_counts_12_12():
    cand = {'outbox': [_msg(True), _msg(False)]}
    case = {'id': 'c1', 'account_handover': {'at': 1, 'id': 'h1'}, 'candidates': {'p': cand}}
    assert daily_attempts(_store([case]), 'first_contact') == 1


def test_current_reads_the_pointed_record_12_12():
    class DB:
        def get(self, kind, key):
            d = {('account_handover_current', 'boss'): {'id': 'h1'}, ('account_handover', 'h1'): {'id': 'h1', 'step': 'done'}}
            if (kind, key) not in d: raise FileNotFoundError(key)
            return d[(kind, key)]
    assert ah.current(DB(), 'boss')['step'] == 'done' and ah.current(DB(), 'liepin') is None
    assert ah.case_handover_at({}) is None and ah.case_handover_at({'account_handover': {'at': 5}}) == 5


def _dispatch_reaches_past_the_daily_gate(monkeypatch, flagged):
    """走真实 dispatch_reply：每人每天最多 1 条，已有一条今天占位的旧发件；返回是否越过了每天条数闸（越过后被追聊节奏拦下并记 nudge_paced）。"""
    import asyncio
    import cloakup.autopilot as A
    import cloakup.followup as F
    monkeypatch.setattr(F, 'evaluate', lambda case, person, now=None, platform='boss': {'due': True, 'anchor': 'initial', 'attempts': 0, 'variants': ['remind_resume']})
    monkeypatch.setattr(A, 'chase_pace_now', lambda store, platform, now=None: {'allowed': False, 'why': 'gap', 'next_at': 1.0})
    monkeypatch.setattr(F, 'render', lambda *a: ('x', None))
    logs = []
    monkeypatch.setattr('cloakup.logbook.log', lambda *a, **k: logs.append(k))
    monkeypatch.setattr(A, 'adapter_of', lambda session: type('P', (), {'environment_id': None})())
    monkeypatch.setattr(A, '_env_kw', lambda env: {})
    monkeypatch.setattr('cloakup.decision_runtime.reply_target', lambda c, platform: None)
    monkeypatch.setattr('cloakup.decision_runtime.effective_answer', lambda case, c: {'action': 'none'})
    case = {'id': 'k', 'platform': 'liepin', 'execution': {}, 'autonomy': {'max_messages_per_candidate_day': 1}}
    cand = {'id': 'c', 'inbox': [], 'outbox': [_msg(flagged)], 'status': 'waiting_reply'}
    manager = type('M', (), {'cases': object()})()
    step = {'action': 'send', 'intent': 'follow_up', 'nudge': True, 'nudge_variant': 'remind_resume', 'labels': []}
    asyncio.run(A.dispatch_reply(manager, {}, object(), case, cand, {}, step))
    return any(l.get('type') == 'nudge_paced' for l in logs)


def test_dispatch_ignores_handed_over_messages_in_the_daily_message_cap_12_12(monkeypatch):
    assert _dispatch_reaches_past_the_daily_gate(monkeypatch, True)


def test_dispatch_daily_message_cap_still_blocks_without_the_flag_12_12(monkeypatch):
    assert not _dispatch_reaches_past_the_daily_gate(monkeypatch, False)


def test_followup_daily_limit_ignores_handed_over_messages_12_12(monkeypatch):
    monkeypatch.setattr(followup, 'contact_stale', lambda *a, **k: False)
    at = time.mktime(time.strptime('2026-12-12 10:30', '%Y-%m-%d %H:%M'))
    state = []
    for flagged in (True, False):
        case = {'id': 'k', 'autonomy': {'max_messages_per_candidate_day': 1}, 'execution': {}}
        p = {'id': 'p', 'status': 'waiting_reply', 'inbox': [], 'resumes': [], 'platform_actions': [],
             'outbox': [{'id': 'initial', 'status': 'sent', 'approval_actor': 'automation', 'sent_at': at - 100 * 3600, 'claimed_at': at - 100 * 3600, 'text': '岗位问候', 'receipt': {'delivery_status': 'read', 'message_id': 'm'}},
                        {'claimed_at': at - 60, 'status': 'sent', **({'handed_over': True} if flagged else {})}]}
        state.append(followup.evaluate(case, p, now=at)['state'])
    assert state[1] == 'daily_limit' and state[0] != 'daily_limit'


# ---- Task 2 拒绝条件 ----
import pytest  # noqa: E402

from cloakup.storage import Database  # noqa: E402


class _Flow:
    def __init__(self, done): self._d = done
    def done(self): return self._d


class _Lock:
    def __init__(self, locked): self._l = locked
    def locked(self): return self._l


def _manager(tmp_path, cases=(), members=(), busy=None, **extra):
    db = Database(tmp_path)
    for m in members: db.put('account_task', m['id'], m)
    base = dict(db=db, cases=NS(list=lambda: list(cases)), account_execution=NS(members=lambda: db.list('account_task')),
                busy=lambda platform=None: busy, auto_release_flows={}, preflight_task=None, _browser_diagnostic_lock=_Lock(False))
    return NS(**{**base, **extra})


def _liepin_case(outbox=(), person=None):
    return {'id': 'cl', 'platform': 'liepin', 'candidates': {'p': {'id': 'p', 'outbox': list(outbox), **(person or {})}}}


def _codes(m, platform='liepin', **kw): return [r['code'] for r in ah.refusals(m, platform, **kw)]


def _suspect_todo(m, platform, status='open'):
    m.db.put('attention', 't' + platform + status, {'id': 't' + platform + status, 'kind': 'platform_risk_suspect', 'status': status, **({} if platform == 'boss' else {'platform': platform})})


def _build(tmp_path, code):
    now = time.time()
    if code == 'test_running':
        m = _manager(tmp_path); m.db.put('task', 't1', {'id': 't1', 'config': {'engine': 'liepin_sourcing'}}); m.db.put('agent_test', 'x', {'id': 'x', 'task_id': 't1', 'status': 'running'}); return m
    if code == 'auto_release_running':
        m = _manager(tmp_path); m.db.put('task', 't1', {'id': 't1', 'config': {'engine': 'liepin_sourcing'}}); m.auto_release_flows = {'t1': _Flow(False)}; return m
    if code == 'environment_check_running': return _manager(tmp_path, preflight_task=None, _browser_diagnostic_lock=_Lock(True))
    if code == 'risk_cooldown':
        m = _manager(tmp_path); from cloakup.access import note_hard_risk; note_hard_risk(m.db, '外挂', now, platform='liepin'); return m
    if code == 'risk_suspect':
        m = _manager(tmp_path); m.db.put('platform_risk_suspect', 'liepin', {'id': 'liepin', 'day': '2026-12-12', 'phrase': 'x'}); _suspect_todo(m, 'liepin'); return m
    if code == 'risk_hold':
        return _manager(tmp_path, members=[{'id': 'lp', 'environment_id': 'liepin:default', 'status': 'paused', 'platform_risk': {'at': now - 60, 'level': 'general'}, 'history': []}])
    if code == 'sending': return _manager(tmp_path, cases=[_liepin_case([{'status': 'sending'}])])
    if code == 'manual_takeover': return _manager(tmp_path, busy={'manual_takeover': True})
    if code == 'handover_open':
        m = _manager(tmp_path); m.db.put('account_handover', 'h1', {'id': 'h1', 'state': 'running'}); m.db.put('account_handover_current', 'liepin', {'id': 'h1'}); return m
    if code == 'resumes_pending':
        return _manager(tmp_path, cases=[_liepin_case(person={'resume_archive_requested': True, 'resumes': ['platform-message:m1']})])


CODES = ['test_running', 'auto_release_running', 'environment_check_running', 'risk_cooldown', 'risk_suspect', 'risk_hold', 'sending', 'manual_takeover', 'handover_open', 'resumes_pending']


@pytest.mark.parametrize('code', CODES)
def test_refusals_name_each_blocking_condition_12_12(tmp_path, liepin_adapter, code):
    result = ah.refusals(_build(tmp_path, code), 'liepin')
    assert [r['code'] for r in result] == [code] and result[0]['text']
    assert (result[0]['count'] is not None) == (code in ('sending', 'resumes_pending'))


def test_clean_state_has_no_refusals_12_12(tmp_path, liepin_adapter):
    assert ah.refusals(_manager(tmp_path), 'liepin') == []


def test_abandon_resumes_drops_only_the_resume_refusal_12_12(tmp_path, liepin_adapter):
    m = _manager(tmp_path, cases=[_liepin_case([{'status': 'sending'}], person={'resume_archive_requested': True, 'resumes': ['platform-message:m1']})])
    assert _codes(m) == ['sending', 'resumes_pending'] and _codes(m, abandon_resumes=True) == ['sending']


def test_refusals_ignore_the_other_platform_12_12(tmp_path, liepin_adapter):
    boss = {'id': 'cb', 'platform': 'boss', 'candidates': {'p': {'id': 'p', 'outbox': [{'status': 'sending'}], 'resume_archive_requested': True, 'resumes': ['platform-message:m1']}}}
    m = _manager(tmp_path, cases=[boss]); from cloakup.access import note_hard_risk; note_hard_risk(m.db, '外挂', time.time())
    assert _codes(m) == [] and 'risk_cooldown' in _codes(m, 'boss')


def test_resolved_suspect_todo_does_not_block_despite_old_doc_12_12(tmp_path, liepin_adapter):
    m = _manager(tmp_path); m.db.put('platform_risk_suspect', 'liepin', {'id': 'liepin', 'day': '2026-12-01', 'phrase': 'x'}); _suspect_todo(m, 'liepin', 'resolved')
    assert _codes(m) == []


def test_open_suspect_todo_of_the_other_platform_does_not_block_12_12(tmp_path, liepin_adapter):
    m = _manager(tmp_path); _suspect_todo(m, 'boss')
    assert _codes(m) == [] and _codes(m, 'boss') == ['risk_suspect']


# ---- Task 3 标记、清理、存档快照与恢复 ----
import copy  # noqa: E402
import json  # noqa: E402

from cloakup.sourcing import CaseStore  # noqa: E402

CB, CL, CT = 'b' * 32, 'c' * 32, 'd' * 32


def _person(pid, outbox=(), conversation=None, **kw):
    return {'id': pid, 'outbox': list(outbox), 'inbox': [], **({'conversation': conversation} if conversation else {}), **kw}


def _m(mid, status, **kw): return {'id': mid, 'status': status, 'intent': 'first_contact', 'claimed_at': 1000.0, **kw}


def _world(tmp_path):
    from cloakup.autopilot import page_problem_key
    db = Database(tmp_path)
    boss = {'id': CB, 'platform': 'boss', 'job': {'url': 'https://www.zhipin.com/job_detail/x.html'}, 'candidates': {
        'a': _person('a', [_m('m1', 'sent', approval_actor='automation'), _m('m2', 'draft'), _m('m3', 'approved', approved_fingerprint='fp3'), _m('m4', 'delivery_unknown')], {'chat_id': 'c1', 'receiver': 'A', 'job_title': 'J'}, followup_state={'state': 'waiting', 'attempts': 1}),
        'z': _person('z')}}
    liepin = {'id': CL, 'platform': 'liepin', 'platform_job': {'job_id': 'j1', 'title': 'T'}, 'candidates': {
        'p': _person('p', [_m('l1', 'sent', approval_actor='admin_on_behalf'), _m('l2', 'admin_pending', admin_pending_at=5.0)]),
        'q': _person('q', conversation={'chat_id': 'lc', 'receiver': 'Q', 'job_title': 'T'}), 'n': _person('n')}}
    other = {'id': CT, 'platform': 'liepin', 'candidates': {}}
    for c in (boss, liepin, other): db.put('case', c['id'], {**c, 'updated_at': 1.0})
    store = CaseStore(tmp_path, db)
    docs = [('action_budget', 'boss:default'), ('action_budget', 'liepin:default'), ('executor_duty', 'boss:default'), ('executor_duty', 'liepin:default'),
            ('platform_quota', 'boss'), ('platform_quota', 'liepin'), ('outreach_level', 'boss'), ('outreach_level', 'liepin'),
            ('boss_job_list', 'boss'), ('boss_job_list', 'liepin'), ('page_health', 'boss'), ('page_health', 'liepin'), ('page_recovery', page_problem_key('boss')), ('page_recovery', page_problem_key('liepin')),
            ('system_draft', 'boss'), ('system_draft', 'liepin'), ('chat_import_job_boss', 'x1'), ('chat_import_job_liepin', 'y1'), ('chat_import_job_liepin', 'y2'),
            ('chat_reload_day', 'r1'), ('chat_reload_day_liepin', 'r2'),
            ('platform_risk_cooldown', 'boss'), ('platform_risk_cooldown', 'liepin')]
    for k, i in docs: db.put(k, i, {'id': i, 'v': k})
    from cloakup.greeting_policy import key
    db.put('task', 'tb', {'id': 'tb', 'config': {'engine': 'boss_sourcing', 'case_ids': [CB]}}); db.put('task', 'tl', {'id': 'tl', 'config': {'engine': 'liepin_sourcing', 'case_ids': [CL]}})
    db.put('greeting_readiness', key('tb', CB), {'id': 'gb'}); db.put('greeting_readiness', key('tl', CL), {'id': 'gl'})
    db.put('browser_errand', 'e1', {'id': 'e1', 'kind': 'job_list', 'status': 'pending', 'at': 1.0}); db.put('browser_errand', 'e2', {'id': 'e2', 'kind': 'job_list', 'status': 'pending', 'platform': 'liepin', 'at': 1.0})
    db.put('browser_errand', 'e3', {'id': 'e3', 'kind': 'job_list', 'status': 'done', 'platform': 'liepin', 'at': 1.0})
    # 终审 I-2：只有在用的岗位（未停止、未完成的任务成员）才标 needs_rebind；CT 不在任何任务里。
    for t in ({'id': 'mb', 'environment_id': 'boss:default', 'status': 'running', 'case_ids': [CB]}, {'id': 'ml', 'environment_id': 'liepin:default', 'status': 'running', 'case_ids': [CL]}): db.put('account_task', t['id'], t)
    return NS(db=db, cases=store, account_execution=NS(members=lambda: db.list('account_task')))


def _everything(m):
    return {k: sorted([(i, copy.deepcopy(db_get)) for i, db_get in ((i, m.db.get(k, i)) for i, _ in m.db.revisions(k))]) for k in
            ('case', 'action_budget', 'executor_duty', 'platform_quota', 'outreach_level', 'boss_job_list', 'page_health', 'page_recovery', 'system_draft', 'chat_import_job_boss',
             'chat_import_job_liepin', 'chat_reload_day', 'chat_reload_day_liepin', 'greeting_readiness', 'browser_errand', 'platform_risk_cooldown')}


def _strip(snapshot_state):
    out = copy.deepcopy(snapshot_state)
    for _, c in out['case']: c.pop('updated_at', None)
    return out


@pytest.mark.parametrize('platform', ['liepin', 'boss'])
def test_apply_marks_candidates_unbinds_jobs_and_deletes_account_docs_12_12(tmp_path, liepin_adapter, platform):
    m = _world(tmp_path); other = 'boss' if platform == 'liepin' else 'liepin'; env = platform + ':default'
    snap = ah.snapshot(m, platform); json.dumps(snap)  # 能写盘
    ah.apply(m, platform, 'h1', 5000.0, snap)
    for kind, i in [('action_budget', env), ('executor_duty', env), ('platform_quota', platform), ('outreach_level', platform), ('boss_job_list', platform), ('page_health', platform), ('system_draft', platform)]:
        assert not m.db.revision(kind, i) and i in snap['docs'][kind]
    assert not m.db.revisions('chat_import_job_' + platform) and not m.db.revisions('chat_reload_day' if platform == 'boss' else 'chat_reload_day_liepin')
    assert m.db.revision('action_budget', other + ':default') and m.db.revisions('chat_import_job_' + other)
    assert [i for i, _ in m.db.revisions('greeting_readiness')] != [] and len(m.db.revisions('greeting_readiness')) == 1
    errands = {e['id']: e for e in m.db.list('browser_errand')}
    mine, theirs = ('e1', 'e2') if platform == 'boss' else ('e2', 'e1')
    assert errands[mine]['status'] == 'failed' and errands[mine]['error'] == '账号已交接' and errands[theirs]['status'] == 'pending' and errands['e3']['status'] == 'done'
    cid = CB if platform == 'boss' else CL
    case = m.db.get('case', cid)
    assert case['account_handover'] == {'at': 5000.0, 'id': 'h1'} and case['needs_rebind'] is True
    if platform == 'liepin':
        assert 'platform_job' not in case and case['handed_over_platform_job']['job_id'] == 'j1'
        p, q, n = (case['candidates'][k] for k in 'pqn')
        assert p['account_handover'] == {'at': 5000.0, 'id': 'h1'} and all(x['handed_over'] is True for x in p['outbox']) and [x['status'] for x in p['outbox']] == ['sent', 'admin_pending']
        assert q['handed_over_conversation']['chat_id'] == 'lc' and 'conversation' not in q and q['account_handover']
        assert 'account_handover' not in n and 'handed_over' not in str(n)
        assert m.db.get('case', CT)['account_handover']['id'] == 'h1'  # 同平台没候选人的岗位也解绑
    else:
        assert case['handed_over_job_url'] == 'https://www.zhipin.com/job_detail/x.html'
        a, z = case['candidates']['a'], case['candidates']['z']
        assert a['handed_over_conversation']['chat_id'] == 'c1' and 'conversation' not in a
        assert [x['status'] for x in a['outbox']] == ['sent', 'stale', 'stale', 'delivery_unknown']
        assert [x.get('handed_over') for x in a['outbox']] == [True, True, True, True]
        assert a['followup_state']['state'] == 'exhausted' and a['followup_state']['reason'] == 'account_handover' and 'account_handover' not in z
    assert 'account_handover' not in m.db.get('case', CB if platform == 'liepin' else CL)


def test_apply_keeps_risk_cooldown_and_resume_files_12_12(tmp_path, liepin_adapter):
    m = _world(tmp_path); ah.apply(m, 'liepin', 'h1', 5000.0, ah.snapshot(m, 'liepin'))
    assert m.db.revision('platform_risk_cooldown', 'liepin') and m.db.revision('platform_risk_cooldown', 'boss')
    resume = tmp_path / 'resumes' / 'x.pdf'; resume.parent.mkdir(); resume.write_bytes(b'%PDF')
    ah.apply(m, 'boss', 'h2', 6000.0, ah.snapshot(m, 'boss'))
    assert resume.read_bytes() == b'%PDF'


@pytest.mark.parametrize('platform', ['liepin', 'boss'])
def test_restore_puts_everything_back_12_12(tmp_path, liepin_adapter, platform):
    m = _world(tmp_path); before = _strip(_everything(m))
    snap = json.loads(json.dumps(ah.snapshot(m, platform))); ah.apply(m, platform, 'h1', 5000.0, snap)
    assert _strip(_everything(m)) != before
    ah.restore(m, snap)
    assert _strip(_everything(m)) == before
    ah.restore(m, snap)  # 可重复
    assert _strip(_everything(m)) == before


def test_handover_leaves_the_other_platform_untouched_12_12(tmp_path, liepin_adapter):
    from cloakup.greeting_policy import key as _gk
    ah_liepin_key = _gk('tl', CL)
    m = _world(tmp_path); before = _strip(_everything(m))
    ah.apply(m, 'liepin', 'h1', 5000.0, ah.snapshot(m, 'liepin'))
    after = _strip(_everything(m))
    boss_case = next(c for i, c in before['case'] if i == CB)
    assert next(c for i, c in after['case'] if i == CB) == boss_case
    boss_docs = ('action_budget', 'executor_duty', 'platform_quota', 'outreach_level', 'boss_job_list', 'page_health', 'page_recovery', 'system_draft', 'chat_import_job_boss', 'chat_reload_day', 'platform_risk_cooldown', 'greeting_readiness')
    keep = lambda kind, rows: [(i, d) for i, d in rows if kind in ('chat_import_job_boss', 'chat_reload_day') or 'liepin' not in i and i != ah_liepin_key]
    for kind in boss_docs: assert keep(kind, after[kind]) == keep(kind, before[kind]), kind
    assert any(i == 'e1' and c['status'] == 'pending' for i, c in after['browser_errand'])


def test_plan_counts_12_12(tmp_path, liepin_adapter):
    m = _world(tmp_path)
    c = ah.plan_counts(m, 'boss')
    assert (c['tasks'], c['jobs'], c['candidates'], c['pending_resumes']) == (1, 1, 1, 0) and c['open_items'] == 1 and 'action_budget' in c['counters'] and 'platform_risk_cooldown' not in c['counters']
    c = ah.plan_counts(m, 'liepin')
    assert (c['jobs'], c['candidates']) == (2, 2) and c['open_items'] == 1  # admin_pending 的 sent 记录算未完成


# ---- 追聊评估忽略交接前的发件（Task 3 复审）----
def _chase_person(extra=(), handed_sent=True):
    at = time.mktime(time.strptime('2026-12-12 10:30', '%Y-%m-%d %H:%M'))
    old = {'id': 'old', 'status': 'sent', 'approval_actor': 'automation', 'sent_at': at - 200 * 3600, 'claimed_at': at - 200 * 3600, 'text': '招呼',
           'receipt': {'delivery_status': 'read', 'message_id': 'm0', 'read_at': at - 199 * 3600}, **({'handed_over': True} if handed_sent else {})}
    nudge = {'id': 'n0', 'status': 'sent', 'approval_actor': 'automation', 'sent_at': at - 150 * 3600, 'claimed_at': at - 150 * 3600, 'decision': {'nudge': True, 'nudge_anchor': 'initial'}, 'receipt': {'delivery_status': 'read', 'message_id': 'm1'}, **({'handed_over': True} if handed_sent else {})}
    return at, {'id': 'p', 'status': 'waiting_reply', 'inbox': [], 'resumes': [], 'platform_actions': [], 'outbox': [old, nudge, *extra]}


def test_followup_has_no_anchor_for_handed_over_sends_12_12(monkeypatch):
    monkeypatch.setattr(followup, 'contact_stale', lambda *a, **k: False)
    at, p = _chase_person()
    st = followup.evaluate({'id': 'k', 'execution': {}}, p, now=at)
    assert st['state'] == 'no_verified_send' and not st['due'] and st['attempts'] == 0
    # 同样的发件不带标记：照常到期（对照）
    at, p = _chase_person(handed_sent=False)
    assert followup.evaluate({'id': 'k', 'execution': {}}, p, now=at)['state'] != 'no_verified_send'


def test_followup_after_handover_counts_only_new_messages_12_12(monkeypatch):
    monkeypatch.setattr(followup, 'contact_stale', lambda *a, **k: False)
    at, p = _chase_person()
    new = {'id': 'new', 'status': 'sent', 'approval_actor': 'automation', 'sent_at': at - 100 * 3600, 'claimed_at': at - 100 * 3600, 'text': '新账号招呼', 'receipt': {'delivery_status': 'read', 'message_id': 'mn', 'read_at': at - 99 * 3600}}
    p['outbox'].append(new)
    st = followup.evaluate({'id': 'k', 'execution': {}}, p, now=at)
    assert st['state'] not in ('no_verified_send', 'exhausted')  # 新发件作锚点，旧追聊不占次数
    assert st['attempts'] == 0
    # 旧发件有 delivery_unknown 也不再把状态判成回执待核
    p['outbox'][0].update(status='delivery_unknown'); assert followup.evaluate({'id': 'k', 'execution': {}}, p, now=at)['state'] != 'receipt_unknown'


def test_apply_is_resumable_with_the_same_snapshot_12_12(tmp_path, liepin_adapter, monkeypatch):
    m = _world(tmp_path); before = _strip(_everything(m)); snap = json.loads(json.dumps(ah.snapshot(m, 'liepin')))
    clean = _world(tmp_path / 'clean'); ah.apply(clean, 'liepin', 'h1', 5000.0, ah.snapshot(clean, 'liepin')); want = _strip(_everything(clean))
    real = CaseStore.save; calls = []
    def boom(self, case):
        if calls: raise RuntimeError('crash')
        calls.append(1); return real(self, case)
    monkeypatch.setattr(CaseStore, 'save', boom)
    with pytest.raises(RuntimeError): ah.apply(m, 'liepin', 'h1', 5000.0, snap)
    monkeypatch.setattr(CaseStore, 'save', real)
    ah.apply(m, 'liepin', 'h1', 5000.0, snap)
    assert _strip(_everything(m)) == want
    q = m.db.get('case', CL)['candidates']['q']; assert q['handed_over_conversation']['chat_id'] == 'lc' and m.db.get('case', CL)['handed_over_platform_job']['job_id'] == 'j1'
    ah.restore(m, snap)
    assert _strip(_everything(m)) == before


def test_restore_removes_docs_the_new_account_created_and_fails_running_errands_12_12(tmp_path, liepin_adapter):
    m = _world(tmp_path); m.db.put('browser_errand', 'e4', {'id': 'e4', 'kind': 'job_list', 'status': 'running', 'platform': 'liepin', 'at': 1.0})
    snap = ah.snapshot(m, 'liepin'); ah.apply(m, 'liepin', 'h1', 5000.0, snap)
    m.db.put('action_budget', 'liepin:default', {'id': 'liepin:default', 'new': True}); m.db.put('chat_import_job_liepin', 'fresh', {'id': 'fresh'})
    ah.restore(m, snap)
    assert m.db.get('action_budget', 'liepin:default') == {'id': 'liepin:default', 'v': 'action_budget'} and m.db.revision('chat_import_job_liepin', 'fresh') == 0
    e = {r['id']: r for r in m.db.list('browser_errand')}
    assert e['e4']['status'] == 'failed' and e['e4']['error'] == '账号已交接' and e['e2']['status'] == 'pending'


def test_plan_counts_tasks_exclude_already_paused_12_12(tmp_path, liepin_adapter):
    m = _world(tmp_path); assert ah.plan_counts(m, 'liepin')['tasks'] == 1
    m.db.put('account_task', 'ml', {'id': 'ml', 'environment_id': 'liepin:default', 'status': 'paused', 'case_ids': []})
    assert ah.plan_counts(m, 'liepin')['tasks'] == 0


# ---- Task 5：执行器门槛、首聊对账与待办 ----
def test_unbound_job_after_handover_is_skipped_not_paused_12_12(tmp_path):
    # needs_rebind 的岗位按岗位不放行（像 job_not_validated 一样只停这个岗位），任务不暂停，其他岗位照常。
    from cloakup.account_execution import AccountExecution
    db = Database(tmp_path); ax = AccountExecution(db); A, B = 'a' * 32, 'b' * 32
    for cid, flag in ((A, True), (B, False)):
        db.put('case', cid, {'id': cid, 'platform': 'boss', 'job': {'label': cid[0]}, 'candidates': {}, **({'needs_rebind': True} if flag else {})})
    ax.set_task('t1', [A, B], 'running', actor='admin', reason='start')
    assert ax.can_send(A) and ax.can_send(B)   # 没交接过：不读岗位，照常放行
    db.put('account_handover_current', 'boss', {'id': 'h1'})
    assert ax.availability(A) == {'allowed': False, 'state': 'needs_rebind', 'reason': '账号已交接，请在新账号里重新绑定职位', 'next_at': None}
    assert not ax.can_send(A) and ax.can_send(B) and ax.members()[0]['status'] == 'running'
    case = db.get('case', A); case.pop('needs_rebind'); db.put('case', A, case)   # 重新绑定后立即放行
    assert ax.can_send(A)


def _lp_case(handed):
    now = time.time()
    sent = {'id': 'm1', 'intent': 'first_contact', 'status': 'sent', 'approval_actor': 'automation', 'claimed_at': now - 25 * 3600, 'sent_at': now - 25 * 3600, 'text': '您好', 'receipt': {'delivery_status': 'submitted'}}
    pend = {'id': 'm2', 'intent': 'first_contact', 'status': 'admin_pending', 'claimed_at': now - 3600, 'admin_pending_at': now - 3600, 'text': '您好', 'admin_task': {}}
    mark = {'account_handover': {'at': now, 'id': 'h1'}} if handed else {}
    for m in (sent, pend):
        if handed: m['handed_over'] = True
    return {'id': 'c' * 32, 'platform': 'liepin', 'job': {'label': '测试职位A'}, 'candidates': {
        'p1': {'id': 'p1', 'inbox': [], 'outbox': [sent], 'profile': {'platform_label': '王**'}, **mark},
        'p2': {'id': 'p2', 'inbox': [], 'outbox': [pend], 'profile': {'platform_label': '李**'}, **mark}}}


def test_handed_over_first_contact_records_leave_matching_and_todos_12_12(tmp_path, liepin_adapter):
    from cloakup import liepin_contact as LC
    from cloakup.attention import AttentionStore
    kinds = lambda case: sorted(t['kind'] for t in AttentionStore(Database(tmp_path / str(id(case)))).reconcile([], [case]) if t['kind'].startswith('liepin_first_contact'))
    before = _lp_case(False)
    assert len(LC.unreconciled(before)) == 2 and len(LC.admin_handoffs(before)) == 1 and LC.manual_hold(None, cases=[before]) == 'pending'
    assert kinds(before) == ['liepin_first_contact', 'liepin_first_contact_unmatched']
    after = _lp_case(True)
    assert LC.unreconciled(after) == [] and LC.admin_handoffs(after) == [] and LC.manual_hold(None, cases=[after]) is None
    assert not LC.wants_initiated([after]) and LC.flag_rows(after, [{'chat_id': 'x', 'initiated': True, 'receiver': '王**', 'time': '10:00'}])[0].get('pending_first_contact') is None
    after['candidates']['p2']['outbox'][0]['admin_pending_at'] = time.time() - 8 * 86400
    assert LC.expire_admin_pending(None, cases=[after]) == 0 and after['candidates']['p2']['outbox'][0]['status'] == 'admin_pending'   # 不改状态值
    assert kinds(after) == []


# ---- Task 6（设计 §5.7）：旧账号联系过的人不再首聊。名单＝本平台所有带 account_handover 的候选人（覆盖所有岗位）。 ----
from test_decision_runtime import _Contacted, _first_contact_env, env  # noqa: E402,F401  env 是 fixture（BOSS 首聊批次的场景）
from test_autopilot import _first_contacts, liepin_env  # noqa: E402,F401  猎聘首聊场景

HANDED = {'at': 1000.0, 'id': 'h1'}
WORK = '2020.01 至今\n甲有限公司 经理\n2015.03 2019.12\n乙有限公司 主管'


def _old(store, case, cid, profile, conversation=None):
    """在岗位上放一位交接过的旧候选人；库里记下该平台的交接记录（执行器据此才读名单）。"""
    p = store.add_candidate(case, cid, 'https://example.invalid/old', profile);p['account_handover'] = dict(HANDED)
    if conversation: p['conversation'] = conversation
    store.save(case);store.db.put(ah.KIND, 'h1', {'id': 'h1', 'state': 'waiting_login'});store.db.put(ah.CURRENT, case.get('platform') or 'boss', {'id': 'h1'})
    return p


def _logs(monkeypatch):
    from cloakup import autopilot as ap
    seen = [];monkeypatch.setattr(ap, 'log', lambda kind, **kw: seen.append((kind, kw)))
    return seen


def _hits(seen): return [kw for kind, kw in seen if kind == 'action' and kw.get('type') == 'handed_over_contact']


def test_card_seen_compares_geek_ids_without_prefix_12_12(liepin_adapter):
    people = [{'id': 'boss-geek:g0', 'profile': {}}, {'id': 'boss-chat:c1', 'profile': {'geek_id': 'g7'}}, {'id': 'liepin-res:r5', 'profile': {}}]
    assert ah.card_seen(people, 'g0') and ah.card_seen(people, 'g7') and ah.card_seen(people, 'r5')
    assert not ah.card_seen(people, 'c1') and not ah.card_seen(people, 'g1') and not ah.card_seen(people, '') and not ah.card_seen([], 'g0')


async def test_card_on_the_old_list_is_skipped_before_opening_12_12(env, monkeypatch):
    from cloakup import autopilot as ap
    m, c, seen = _first_contact_env(env, monkeypatch, 3, lambda geek: 'contact');logs = _logs(monkeypatch)
    _old(m.cases, c, 'boss-geek:g0', {'platform_label': '候选人0', 'geek_id': 'g0'})
    with pytest.raises(_Contacted) as contacted: await ap.first_contact(m, {'account_runner': True}, NS(), m.cases.load(c['id']))
    # 卡片编号在名单里：不打开详情、不问模型，直接看下一位。
    assert str(contacted.value) == 'g1' and seen['profiles'] == ['g1'] and seen['proposals'] == ['g1']
    assert _hits(logs) == [{'type': 'handed_over_contact', 'platform': 'boss', 'case_id': c['id'], 'candidate_id': 'boss-geek:g0', 'by': 'card', 'actor': 'executor'}]


def test_boss_same_person_uses_the_local_identity_match_12_12():
    old = [{'id': 'boss-geek:old', 'profile': {'platform_label': '张先生', 'work_history': WORK}}]
    assert ah.same_person(old, 'boss', {'platform_label': '张先生', 'work_history': WORK})
    assert ah.same_person(old, 'boss', {'platform_label': '张某某', 'work_history': WORK})   # 旧称呼“张先生”对新全名：另一个方向对上
    assert not ah.same_person(old, 'boss', {'platform_label': '李先生', 'work_history': WORK})
    assert not ah.same_person(old, 'boss', {'platform_label': '张先生', 'work_history': '2020.01 至今\n甲有限公司 经理'})   # 只有一段经历对上不算
    assert not ah.same_person([], 'boss', {'platform_label': '张先生', 'work_history': WORK})


async def test_boss_profile_match_blocks_first_contact_12_12(env, monkeypatch):
    from cloakup import autopilot as ap, boss_recommend
    m, c, seen = _first_contact_env(env, monkeypatch, 2, lambda geek: 'contact');logs = _logs(monkeypatch)
    cards = [{'geek_id': 'g0', 'platform_label': '张先生', 'contact_label': '打招呼', 'availability': '在职-考虑机会', 'summary': '招聘经历', 'work_history': WORK},
             {'geek_id': 'g1', 'platform_label': '李先生', 'contact_label': '打招呼', 'availability': '在职-考虑机会', 'summary': '招聘经历', 'work_history': WORK}]
    async def open_list(session, case): seen['lists'] += 1;return copy.deepcopy(cards)
    async def read(session): return copy.deepcopy(cards)
    monkeypatch.setattr(boss_recommend, 'open_list', open_list);monkeypatch.setattr(boss_recommend, 'read_cards', read)
    # 只从会话导入、没有卡片编号的旧候选人：卡片一道拦不住，打开详情后靠身份比对。
    _old(m.cases, c, 'boss-chat:old', {'platform_label': '张先生', 'work_history': WORK})
    claims = [];real = m.cases.claim_send;monkeypatch.setattr(m.cases, 'claim_send', lambda *a, **kw: claims.append(a[1]) or real(*a, **kw))
    with pytest.raises(_Contacted) as contacted: await ap.first_contact(m, {'account_runner': True}, NS(), m.cases.load(c['id']))
    assert str(contacted.value) == 'g1' and seen['profiles'] == ['g0', 'g1'] and claims == []
    person = m.cases.load(c['id'])['candidates']['boss-geek:g0']
    assert not person['outbox'] and person['handed_over_match']['by'] == 'profile'   # 没起草、没授权、没占位
    assert _hits(logs) == [{'type': 'handed_over_contact', 'platform': 'boss', 'case_id': c['id'], 'candidate_id': 'boss-geek:g0', 'by': 'profile', 'actor': 'executor'}]
    # 下一批：这张卡片不再打开详情。
    seen['profiles'].clear()
    with pytest.raises(_Contacted): await ap.first_contact(m, {'account_runner': True}, NS(), m.cases.load(c['id']))
    assert 'g0' not in seen['profiles']


def test_liepin_surname_and_traits_block_first_contact_12_12():
    old = [{'id': 'liepin-res:old', 'profile': {'platform_label': '张**', 'summary': '41岁 工作19年 本科 石家庄'}}]
    new = lambda label, summary: {'platform_label': label, 'summary': summary}
    assert ah.same_person(old, 'liepin', new('张**', '42岁 本科 北京'))            # 同首字、年龄差 1 → 拦
    assert not ah.same_person(old, 'liepin', new('张**', '41岁 工作19年 硕士'))     # 同首字、学历不同 → 不拦
    assert not ah.same_person(old, 'liepin', new('张**', '期望 北京'))             # 同首字、两边都有的项一项都没有 → 不拦
    assert not ah.same_person(old, 'liepin', new('李**', '41岁 工作19年 本科'))     # 首字不同 → 不拦
    assert not ah.same_person(old, 'liepin', new('**', '41岁 工作19年 本科'))       # 读不出首字 → 不拦
    assert not ah.same_person([{'id': 'x', 'profile': {'platform_label': '张**'}}], 'liepin', new('张**', '41岁'))


async def test_liepin_profile_match_skips_without_handing_to_admin_12_12(liepin_env, monkeypatch):
    from cloakup import liepin_search
    env = liepin_env;logs = _logs(monkeypatch)
    cards = [{'geek_id': 'res%04d' % i, 'platform_label': label, 'contact_label': '打招呼', 'availability': '在职', 'summary': summary, 'work_history': ''}
             for i, (label, summary) in enumerate((('张**', '41岁 工作19年 本科'), ('张**', '41岁 工作19年 硕士')))]
    async def open_list(session, case): env.seen.lists += 1;return copy.deepcopy(cards)
    async def read_cards(session): return copy.deepcopy(cards)
    monkeypatch.setattr(liepin_search.recommend, 'open_list', open_list);monkeypatch.setattr(liepin_search.recommend, 'read_cards', read_cards)
    case = env.case();_old(env.store, case, 'liepin-res:old', {'platform_label': '张**', 'summary': '42岁 工作20年 本科'})
    assert await env.contact() == 'handed_to_admin'
    assert env.seen.profiles == ['res0000', 'res0001'] and [p['id'] for p, m in _first_contacts(env)] == ['liepin-res:res0001']
    assert [h['by'] for h in _hits(logs)] == ['profile'] and _hits(logs)[0]['candidate_id'] == 'liepin-res:res0000'


async def test_handed_over_person_who_writes_in_is_still_not_first_contacted_12_12(env, monkeypatch):
    # 交接后这位来信给新账号：同一条记录（按平台编号）有了新会话、仍带 account_handover；岗位里按会话导入的编号与卡片编号不同，“已有沟通记录”拦不住。
    from cloakup import autopilot as ap
    m, c, seen = _first_contact_env(env, monkeypatch, 2, lambda geek: 'contact');logs = _logs(monkeypatch)
    p = _old(m.cases, c, 'boss-chat:new-chat', {'platform_label': '候选人0', 'geek_id': 'g0'}, conversation={'chat_id': 'new-chat', 'receiver': '候选人0', 'job_title': '招聘顾问'})
    assert not ah.retired(p)
    with pytest.raises(_Contacted) as contacted: await ap.first_contact(m, {'account_runner': True}, NS(), m.cases.load(c['id']))
    assert str(contacted.value) == 'g1' and seen['profiles'] == ['g1'] and [h['by'] for h in _hits(logs)] == ['card']


async def test_old_list_covers_every_job_on_the_platform_12_12(env, monkeypatch):
    from cloakup import autopilot as ap
    m, c, seen = _first_contact_env(env, monkeypatch, 3, lambda geek: 'contact');logs = _logs(monkeypatch)
    other = m.cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=k');_old(m.cases, other, 'boss-geek:g0', {'platform_label': '候选人0', 'geek_id': 'g0'})
    # 别的平台的同号候选人不算。
    lp = {'id': 'l' * 32, 'platform': 'liepin', 'job': {'label': 'x'}, 'candidates': {'liepin-res:g1': {'id': 'liepin-res:g1', 'profile': {'geek_id': 'g1'}, 'account_handover': dict(HANDED), 'outbox': []}}}
    real = m.cases.list;monkeypatch.setattr(m.cases, 'list', lambda: real() + [lp])
    assert [p['id'] for p in ah.handed_over_people(m.cases, 'boss')] == ['boss-geek:g0'] and [p['id'] for p in ah.handed_over_people(m.cases, 'liepin')] == ['liepin-res:g1']
    with pytest.raises(_Contacted) as contacted: await ap.first_contact(m, {'account_runner': True}, NS(), m.cases.load(c['id']))
    assert str(contacted.value) == 'g1' and seen['profiles'] == ['g1'] and [h['by'] for h in _hits(logs)] == ['card']


def test_no_handover_record_reads_no_list_12_12(tmp_path):
    # 没交接过（库里没有该平台的交接记录）：首聊不为名单读全部岗位。
    from cloakup.autopilot import _handed_over_list
    calls = []
    store = NS(list=lambda: calls.append(1) or [])
    assert _handed_over_list(store, Database(tmp_path), 'boss') == [] and calls == []


# ---- Task 6 fix round 1 ----
def test_liepin_chat_imported_old_person_matches_by_header_traits_12_12():
    # 只从会话导入的旧候选人：摘要是占位文字，年龄等在会话头部（存在 work_history）。
    old = [{'id': 'liepin-chat:c1', 'profile': {'platform_label': '张**', 'summary': '从沟通菜单读取的已有会话；职业经历待进一步核实', 'work_history': '张** 北京 45岁 本科 工作21年 某公司'}}]
    assert ah.same_person(old, 'liepin', {'platform_label': '张**', 'summary': '46岁 期望 北京'})
    assert not ah.same_person(old, 'liepin', {'platform_label': '张**', 'summary': '46岁 硕士'})
    # 摘要与头部都有的项以摘要为准。
    both = [{'id': 'x', 'profile': {'platform_label': '张**', 'summary': '30岁', 'work_history': '张** 45岁'}}]
    assert ah.same_person(both, 'liepin', {'platform_label': '张**', 'summary': '31岁'}) and not ah.same_person(both, 'liepin', {'platform_label': '张**', 'summary': '45岁'})


def _liepin_cards(monkeypatch, env, rows):
    from cloakup import liepin_search
    cards = [{'geek_id': 'res%04d' % i, 'platform_label': label, 'contact_label': '打招呼', 'availability': '在职', 'summary': summary, 'work_history': ''} for i, (label, summary) in enumerate(rows)]
    async def open_list(session, case): env.seen.lists += 1;return copy.deepcopy(cards)
    async def read_cards(session): return copy.deepcopy(cards)
    monkeypatch.setattr(liepin_search.recommend, 'open_list', open_list);monkeypatch.setattr(liepin_search.recommend, 'read_cards', read_cards)


async def test_batch_of_only_handed_over_people_is_screened_out_12_12(liepin_env, monkeypatch):
    from cloakup import autopilot as ap
    env = liepin_env;logs = _logs(monkeypatch)
    _liepin_cards(monkeypatch, env, [('张**', '41岁 工作19年 本科'), ('张**', '42岁 本科')])
    _old(env.store, env.case(), 'liepin-res:old', {'platform_label': '张**', 'summary': '42岁 工作20年 本科'})
    env.session._outreach_funnel = ap.new_funnel()
    assert await env.contact() == 'screened_out' and env.seen.profiles == ['res0000', 'res0001'] and _first_contacts(env) == []
    funnel = env.session._outreach_funnel
    assert funnel['opened'] == 2 and '旧账号联系过' not in funnel['skipped'] and [h['by'] for h in _hits(logs)] == ['profile', 'profile']
    assert 'old_people' not in ap.funnel_counts(funnel)   # 名单只在内存，不写进批次记录


async def test_old_list_is_read_once_per_batch_12_12(liepin_env, monkeypatch):
    from cloakup import autopilot as ap
    from test_autopilot import _auto
    env = liepin_env;calls = [];_auto(monkeypatch)   # 自动阶段：每次调用都进找人页（人工阶段第二次在入口就停）
    real = ah.handed_over_people;monkeypatch.setattr(ah, 'handed_over_people', lambda *a: calls.append(1) or real(*a))
    _old(env.store, env.case(), 'liepin-res:res0000', {'platform_label': '张**', 'geek_id': 'res0000'})
    env.session._outreach_funnel = ap.new_funnel()
    assert await env.contact() == 'contacted' and await env.contact() == 'contacted' and env.seen.lists == 2   # 同一批的两次调用
    assert calls == [1]
    env.session._outreach_funnel = ap.new_funnel()   # 下一批重新读
    await env.contact();assert calls == [1, 1]


# ---- 终审修正（12-12 final review）----
def test_only_jobs_in_use_need_a_rebind_12_12(tmp_path, liepin_adapter):
    # 终审 I-2：只有未停止、未完成的任务里的岗位才要重新绑定（needs_rebind、待办、all_rebound）；不在用的岗位照样标交接、记下旧绑定，但不挡自动验收发布。
    from cloakup.attention import AttentionStore
    m = _world(tmp_path); ah.apply(m, 'liepin', 'h1', 5000.0, ah.snapshot(m, 'liepin'))
    for i, _ in m.db.revisions('greeting_readiness'): m.db.delete('greeting_readiness', i)   # 夹具里的占位文档不是真的核对凭证，待办对账读不懂
    for cid in (CB, CL, CT): c = m.db.get('case', cid); c['job'] = {**c.get('job', {}), 'label': '岗位' + cid[0]}; m.cases.save(c)
    ct = m.db.get('case', CT)
    assert ct['account_handover']['id'] == 'h1' and not ct.get('needs_rebind')
    assert m.db.get('case', CL)['needs_rebind'] and m.db.get('case', CL)['handed_over_platform_job']['job_id'] == 'j1'
    rebind = lambda: [t['case_id'] for t in AttentionStore(m.db).reconcile([], m.cases.list()) if t['kind'] == 'account_rebind' and t['status'] != 'resolved']
    assert rebind() == [CL] and not ah.all_rebound(m.db, 'liepin')
    cl = m.db.get('case', CL); cl.pop('needs_rebind'); cl['platform_job'] = {'job_id': 'j2', 'title': 'T'}; m.cases.save(cl)
    assert ah.all_rebound(m.db, 'liepin') and rebind() == []
    # 任务停止后，它的岗位即使还没重新绑定也不再挡发布、不再出待办。
    cl = m.db.get('case', CL); cl['needs_rebind'] = True; m.cases.save(cl)
    assert not ah.all_rebound(m.db, 'liepin')
    m.db.put('account_task', 'ml', {**m.db.get('account_task', 'ml'), 'status': 'stopped'})
    assert ah.all_rebound(m.db, 'liepin') and rebind() == []


def test_stale_binding_is_flagged_when_the_job_joins_a_task_12_12():
    # 终审 I-2：交接时不在用的岗位，之后加入任务时仍是旧账号的职位 → 标 needs_rebind。
    boss = {'platform': 'boss', 'account_handover': {'at': 1, 'id': 'h1'}, 'job': {'url': 'u-old'}, 'handed_over_job_url': 'u-old'}
    assert ah.flag_stale_binding(boss) and boss['needs_rebind'] is True
    rebound = {**boss, 'job': {'url': 'u-new'}}; rebound.pop('needs_rebind')
    assert not ah.flag_stale_binding(rebound) and 'needs_rebind' not in rebound
    lp = {'platform': 'liepin', 'account_handover': {'at': 1, 'id': 'h1'}, 'handed_over_platform_job': {'job_id': 'j1'}}
    assert ah.flag_stale_binding(lp) and lp['needs_rebind']
    assert not ah.flag_stale_binding({'platform': 'liepin', 'account_handover': {'at': 1}, 'handed_over_platform_job': {'job_id': 'j1'}, 'platform_job': {'job_id': 'j2'}})
    assert not ah.flag_stale_binding({'platform': 'boss', 'job': {'url': 'u'}})


def test_stale_approved_draft_loses_its_fingerprint_12_12(tmp_path, liepin_adapter):
    # 终审 M-1：交接把未发出的草稿作废，同时清掉 approved_fingerprint（与发布、岗位变更作废草稿一致）；回滚按快照恢复原值。
    m = _world(tmp_path); snap = json.loads(json.dumps(ah.snapshot(m, 'boss')))
    ah.apply(m, 'boss', 'h1', 5000.0, snap)
    m3 = next(x for x in m.db.get('case', CB)['candidates']['a']['outbox'] if x['id'] == 'm3')
    assert m3['status'] == 'stale' and m3['approved_fingerprint'] is None
    ah.restore(m, snap)
    m3 = next(x for x in m.db.get('case', CB)['candidates']['a']['outbox'] if x['id'] == 'm3')
    assert m3['status'] == 'approved' and m3['approved_fingerprint'] == 'fp3'


def test_outreach_day_facts_skip_handed_over_first_contacts_12_12(tmp_path):
    # 终审 I-5：首聊级别的评定依据只算新账号的首聊；交接前（带 handed_over）的发出与回执不明不算。
    from cloakup import autopilot as ap
    from cloakup.autonomy import day_key
    now = time.time(); day = day_key(now)
    out = lambda status, handed: {'intent': 'first_contact', 'approval_actor': 'automation', 'status': status, 'claimed_at': now - 5, **({'handed_over': True} if handed else {})}
    case = {'id': 'c', 'platform': 'boss', 'candidates': {'p': {'outbox': [out('sent', True), out('delivery_unknown', True), out('delivery_unknown', True), out('sent', False)]}}}
    m = NS(db=Database(tmp_path), cases=NS(list=lambda: [case]), account_execution=NS(members=lambda: []))
    facts = ap.outreach_day_facts(m, 'boss', day)
    assert (facts['sent'], facts['unknown']) == (1, 0)


def test_handovers_section_survives_a_missing_record_12_12(tmp_path):
    # 终审 T9：交接记录读不到（被清理或从没写成）时，日报用日志里失败的步骤，不让整份日报失败。
    from cloakup.platform_report import handovers_section
    rows = handovers_section([{'type': 'account_handover', 'platform': 'boss', 'handover_id': 'gone', 'step': 'aborted', 'failed_step': 'rename', 'at': 1.0}], 'boss', Database(tmp_path))
    assert rows[0]['outcome'] == ('aborted', 'rename')


def _old_candidate_world(tmp_path, platform):
    """旧账号上：一条回执不明的回复（占位 unknown），一次待核实的平台要简历（占位 unknown）；然后交接。"""
    from cloakup.action_gateway import ActionLedger
    db = Database(tmp_path); store = CaseStore(tmp_path, db); ledger = ActionLedger(db)
    c = store.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j'); store.bind_job(c, {'title': '岗位', 'requirements': '要求'}); store.set_autonomy(c, True, source='test')
    c['platform'] = platform
    p = store.add_candidate(c, 'person', 'https://www.zhipin.com/web/chat/index', {'summary': '招聘经历'})
    p['conversation'] = {'chat_id': 'old-1', 'receiver': '甲', 'job_title': '岗位'}; store.receive(c, p['id'], 'q0', '你好'); store.save(c)
    c = store.load(c['id']); d = store.draft(c, p['id'], 'follow_up', '您好，这是远程岗位。'); store.authorize_automation(c, p['id'], d['id'], decision={'reply_id': 'q0'}); store.save(c)
    c = store.load(c['id']); store.claim_send(c, p['id'], d['id'], run_id='r0'); store.save(c)
    c = store.load(c['id']); msg = c['candidates'][p['id']]['outbox'][-1]
    ledger.transition(msg['operation_id'], 'unknown', reason='回执不明'); msg['status'] = 'delivery_unknown'; c['candidates'][p['id']]['status'] = 'delivery_unknown'
    op = ledger.claim(task_id='case:' + c['id'], resource='candidate:' + p['id'] + ':platform-request', capability='ask_resume', identity='ask_resume'); ledger.transition(op, 'executing'); ledger.transition(op, 'unknown')
    c['candidates'][p['id']]['platform_actions'] = [{'id': 'a0', 'kind': 'ask_resume', 'status': 'awaiting_verification', 'operation_id': op, 'at': time.time() - 3600}]
    store.save(c)
    m = NS(db=db, cases=store, account_execution=NS(members=lambda: db.list('account_task')))
    db.put('account_task', 't', {'id': 't', 'environment_id': platform + ':default', 'status': 'paused', 'case_ids': [c['id']]})
    ah.apply(m, platform, 'h1', time.time() - 60, ah.snapshot(m, platform))
    # 候选人在新账号里来信：新会话建档。
    c = store.load(c['id']); person = c['candidates'][p['id']]; person['conversation'] = {'chat_id': 'new-1', 'receiver': '甲', 'job_title': '岗位'}; store.save(c)
    c = store.load(c['id']); store.receive(c, p['id'], 'q1', '好的，有兴趣，请问工作地点在哪？'); store.save(c)
    return store, ledger, store.load(c['id']), p['id']


@pytest.mark.parametrize('platform', ['boss', 'liepin'])
def test_old_candidate_writing_in_gets_replies_and_a_new_resume_request_12_12(tmp_path, liepin_adapter, platform):
    # 终审 I-3：旧账号上回执不明的发件、待核实的平台要简历不再挡新账号：回复照常起草、授权、占位发送；可以再申请一次简历。
    from cloakup import decision_runtime as dr
    from cloakup.autopilot import _reply_expected, resume_collection_due
    from cloakup.sourcing_platform import adapter_for
    store, ledger, case, pid = _old_candidate_world(tmp_path, platform)
    person = case['candidates'][pid]
    assert not ah.unsettled(person) and person.get('platform_actions', []) == [] and person['handed_over_platform_actions'][0]['handed_over'] is True
    controls = {'buttons': {'ask_resume': {'enabled': True}}, 'cards': [], 'requests': []}
    assert 'ask_resume' in adapter_for(platform).requests.available(case, person, controls)
    actions, _, _ = dr.capabilities(case, person, {}, controls, platform)
    assert set(actions) != {'wait'}
    assert resume_collection_due(case, person) and _reply_expected(person, case, platform)
    d = store.draft(case, pid, 'follow_up', '工作地点是远程。'); store.authorize_automation(case, pid, d['id'], decision={'reply_id': 'q1'}); store.save(case)
    case = store.load(case['id']); store.claim_send(case, pid, d['id'], run_id='r1'); store.save(case)
    assert store.load(case['id'])['candidates'][pid]['outbox'][-1]['status'] == 'sending'
    # 新账号的平台申请用自己的占位，不被旧账号那次待核实的申请挡住。
    key = ah.lease_key(store.load(case['id'])['candidates'][pid])
    assert key != pid and ledger.claim(task_id='case:' + case['id'], resource='candidate:' + key + ':platform-request', capability='ask_resume', identity='ask_resume')


def _offer_person(handed=True):
    """12-12 终审复审 N-1：旧账号上同意过简历申请（accept_resume 已随交接挪走），申请原文还留在 inbox／history；之后在新账号来了一条普通消息。"""
    from cloakup.boss_resume import is_resume_permission_text
    T = time.time() - 600; offer = '对方想发送附件简历给您，您是否同意'
    assert is_resume_permission_text(offer)
    p = {'id': 'p', 'status': 'contacted', 'conversation': {'chat_id': 'new-1'}, 'outbox': [],
         'inbox': [{'external_id': 'x0', 'text': offer, 'observed_at': T - 100}, {'external_id': 'x1', 'text': '你好，请问在哪上班？', 'observed_at': T + 60}],
         'history': [{'external_id': 'x0', 'direction': 'in', 'text': offer, 'observed_at': T - 100}]}
    if handed: p.update(account_handover={'at': T, 'id': 'h1'}, handed_over_platform_actions=[{'kind': 'accept_resume', 'status': 'sent', 'at': T - 90, 'handed_over': True}])
    return p, T, offer


def _offer_case(p): return {'id': 'c1', 'platform': 'boss', 'candidates': {'p': p}, 'deferred_chat_ids': []}


def test_pre_handover_resume_offer_is_not_pending_on_the_new_account_12_12():
    # 12-12 终审复审 N-1：交接前的“想发送附件简历”是旧账号上的申请（已同意、记录已挪到 handed_over_platform_actions），新账号会话里没有可点的同意：
    # 不再算简历申请（不排“同意接收简历”、不滚出来、不进资料核验）；交接后新来的申请照常处理；没交接过的人不变。
    from cloakup import autopilot as ap
    from cloakup.boss_resume import is_permission_text
    m = NS(cases=NS(db=None)); job = {'params': {}}
    p, T, offer = _offer_person()
    assert not ap._resume_offer_pending(p) and not ap._row_resume_offer(p, {'text': '你好，请问在哪上班？'})
    assert not ap._permission_pending(p, is_permission_text) and ap.reveal_targets(m, job, _offer_case(p))[0] == []
    p['inbox'].append({'external_id': 'x2', 'text': offer, 'observed_at': T + 120})   # 新账号上再申请一次
    assert ap._resume_offer_pending(p) and ap._permission_pending(p, is_permission_text) and ap.reveal_targets(m, job, _offer_case(p))[0] == ['new-1']
    q, _, _ = _offer_person(handed=False)
    assert ap._resume_offer_pending(q) and ap._permission_pending(q, is_permission_text) and ap.reveal_targets(m, job, _offer_case(q))[0] == ['new-1']
    q['platform_actions'] = [{'kind': 'accept_resume', 'status': 'sent', 'at': T}]
    assert not ap._resume_offer_pending(q) and not ap._permission_pending(q, is_permission_text)


def test_new_platform_requests_block_rollback_12_12():
    # 12-12 终审复审 new_writes：交接之后新账号上的平台申请（要简历、同意接收简历、交换联系方式）也算写过平台，回滚要拒绝。
    T = 1000.0
    p = {'outbox': [{'status': 'sent', 'claimed_at': T - 10, 'handed_over': True}],
         'handed_over_platform_actions': [{'kind': 'ask_resume', 'at': T - 5, 'handed_over': True}],
         'platform_actions': [{'kind': 'accept_resume', 'at': T - 1}]}
    m = NS(cases=NS(list=lambda: [{'id': 'c1', 'platform': 'liepin', 'candidates': {'p': p}}]))
    assert ah.new_writes(m, 'liepin', T) == 0
    p['platform_actions'].append({'kind': 'ask_resume', 'at': T + 5})
    assert ah.new_writes(m, 'liepin', T) == 1 and ah.new_writes(m, 'boss', T) == 0
