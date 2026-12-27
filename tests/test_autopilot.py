"""执行器首聊节奏里按平台取上限的几个小函数（12-02 猎聘第 3b 批 Task 2）。执行器整轮的用例在 test_account_execution.py。"""
import copy
import time
from types import SimpleNamespace as NS

import pytest

from cloakup import autopilot as ap
from cloakup.autonomy import day_key
from test_decision_runtime import _first_contact_env, env  # noqa: F401  env 是 fixture（BOSS 首聊批次的场景）


class FakeDb:
    def __init__(self, level=None):
        self.docs = {} if level is None else {('outreach_level', 'liepin'): {'id': 'liepin', 'level': level}}
    def get(self, kind, key):
        if (kind, key) not in self.docs: raise FileNotFoundError(f'未找到 {kind} 记录')
        return copy.deepcopy(self.docs[(kind, key)])
    def put(self, kind, key, payload, **_): self.docs[(kind, key)] = copy.deepcopy(payload)


def _case(cid, claims=0, **extra):
    return {'id': cid, 'candidates': {'p': {'outbox': [{'intent': 'first_contact', 'status': 'sent', 'claimed_at': time.time()} for _ in range(claims)]}}, **extra}


def _manager(db, cases, limit=50):
    cfg = {'members': [{'case_id': c['id'], 'weight': 1, 'outreach': 'active'} for c in cases], 'case_ids': [c['id'] for c in cases], 'execution': {'daily_new_limit': limit}}
    return NS(db=db, cases=NS(list=lambda: cases), definitions=NS(get=lambda tid: {'id': tid, 'config': cfg}))


def test_pick_outreach_case_prefers_the_job_whose_list_is_still_open_12_12():
    # 12-12：上一批的找人列表还开着、还有没看的卡片时，下一批先做同一个岗位（不用重新搜索）；它的当天份额用完、暂时不能开聊或已让出额度时照旧按权重选。
    day = day_key();ready = lambda cid: True
    cases = [_case('a', 0, platform='liepin'), _case('b', 3, platform='liepin')]
    m = _manager(FakeDb(5), cases);member = {'id': 't', 'case_ids': ['a', 'b']}
    assert ap._pick_outreach_case(m, member, ready, [], day, 'liepin') == 'a'
    assert ap._pick_outreach_case(m, member, ready, [], day, 'liepin', prefer='b') == 'b'
    assert ap._pick_outreach_case(m, member, ready, [], day, 'liepin', prefer='x') == 'a'
    assert ap._pick_outreach_case(m, member, lambda cid: cid != 'b', [], day, 'liepin', prefer='b') == 'a'
    assert ap._pick_outreach_case(m, member, ready, ['b'], day, 'liepin', prefer='b') == 'a'
    cases[1]['candidates']['p']['outbox'] *= 9  # b 27 次，已超过当天份额（各 25）
    assert ap._pick_outreach_case(m, member, ready, [], day, 'liepin', prefer='b') == 'a'


def _with_batches(m, batches, at=None):
    """给替身管理器配上岗位审计：batches 是 [(岗位, 本批提交数)]。"""
    rows = [(cid, {'kind': 'outreach_batch', 'at': at or time.time(), 'details': {'submitted': n}}) for cid, n in batches]
    def audit_entries(case, *, kinds=None, since=None, **_):
        cid = case['id'] if isinstance(case, dict) else case
        return [e for c, e in rows if c == cid and (not kinds or e['kind'] in kinds) and (since is None or e['at'] >= since)]
    m.cases.audit_entries = audit_entries;return m


def test_job_without_a_suitable_person_lets_the_other_jobs_go_first_12_27():
    # 12-27 猎聘现场：三个岗位都还没发出首聊，每小时只够开一批，3 批全给了编号最小的岗位，另两个岗位一次没搜过
    # （没合适人的岗位只退避约 12 分钟，到下个整点早过了）。没发出首聊的批次也算轮到过一次。
    day = day_key();ready = lambda cid: True
    cases = [_case(c, platform='liepin') for c in 'abc'];member = {'id': 't', 'case_ids': ['a', 'b', 'c']}
    def order(rounds):
        done = []
        for _ in range(rounds):done.append((ap._pick_outreach_case(_with_batches(_manager(FakeDb(), cases), done), member, ready, [], day, 'liepin'), 0))
        return ''.join(c for c, _ in done)
    assert order(8) == 'abcababc'  # 第 1 级每天 5 次，份额 a 2、b 2、c 1：先各轮一次，之后按份额
    # 昨天的批次不算；别的岗位暂时不能开聊时，还是轮到能开的那个。
    m = _with_batches(_manager(FakeDb(), cases), [('a', 0)], at=time.time() - 86400 * 2)
    assert ap._pick_outreach_case(m, member, ready, [], day, 'liepin') == 'a'
    m = _with_batches(_manager(FakeDb(), cases), [('a', 0)] * 3)
    assert ap._pick_outreach_case(m, member, lambda cid: cid == 'a', [], day, 'liepin') == 'a'


def test_empty_batches_only_change_the_order_not_the_quota_12_27():
    # 没发出首聊的批次只影响先后，不占当天额度；发出过的批次按首聊数算，不重复计。
    day = day_key();ready = lambda cid: True
    cases = [_case('a', platform='liepin'), _case('b', 2, platform='liepin')];member = {'id': 't', 'case_ids': ['a', 'b']}  # 第 1 级每天 5 次：a 3、b 2，b 已用完
    m = _with_batches(_manager(FakeDb(), cases), [('a', 0)] * 9 + [('b', 2)])
    assert ap._pick_outreach_case(m, member, ready, [], day, 'liepin') == 'a'
    cases[1]['candidates']['p']['outbox'].pop()  # b 发出过 1 次（份额 2），a 发出 0 次、空了 1 批（份额 3）
    m = _with_batches(_manager(FakeDb(), cases), [('a', 0), ('b', 1)])
    assert ap._pick_outreach_case(m, member, ready, [], day, 'liepin') == 'a'


def test_empty_batches_are_read_from_the_real_audit_records_12_27(tmp_path):
    # 记录由批次结束时的 note_outreach_batch 写进岗位审计，重启后还在；发出过首聊的批次、别的审计不算。
    from cloakup import job_quota
    from cloakup.sourcing import CaseStore
    store = CaseStore(tmp_path)
    ids = [store.create(f'https://www.zhipin.com/job_detail/rotation{n}.html')['id'] for n in '12']
    for cid, sent, outcome in ((ids[0], 0, 'screened_out'), (ids[0], 0, 'no_candidates'), (ids[0], 1, 'contacted'), (ids[1], 2, 'contacted')):
        ap.note_outreach_batch(NS(cases=store), ap.new_funnel(), cid, sent, outcome, 'liepin')
    store.audit(store.load(ids[1]), 'search_run', total=0)
    assert job_quota.empty_batches(store, ids, day_key()) == {ids[0]: 2, ids[1]: 0}
    assert job_quota.empty_batches(store, ids, '2026-01-01') == {ids[0]: 0, ids[1]: 0}


def test_unreadable_batch_records_fall_back_to_the_old_order_12_27():
    # 审计读不出来不能停首聊：按原来的顺序选。
    cases = [_case(c, platform='liepin') for c in 'ab'];m = _manager(FakeDb(), cases)
    def broken(*_a, **_k):raise RuntimeError('读不出')
    m.cases.audit_entries = broken
    assert ap._pick_outreach_case(m, {'id': 't', 'case_ids': ['a', 'b']}, lambda cid: True, [], day_key(), 'liepin') == 'a'


def test_hour_cap_uses_the_level_ceiling_for_liepin_and_two_for_boss():
    # 时段未知按 7 小时：第 5 级 ceil(50 ÷ 7 × 1.5)=11，封顶 11；第 3 级 ceil(20 ÷ 7 × 1.5)=5；第 1 级当天只有 5 次，封顶 2。BOSS 配置再大也是 8 次、每小时 2 次。
    members = [{'id': 't1', 'case_ids': ['l']}];now = time.time()
    assert ap._outreach_hour_cap(_manager(FakeDb(5), [_case('l', platform='liepin')]), members, now, 'liepin') == 11
    assert ap._outreach_hour_cap(_manager(FakeDb(3), [_case('l', platform='liepin')]), members, now, 'liepin') == 5
    assert ap._outreach_hour_cap(_manager(FakeDb(), [_case('l', platform='liepin')]), members, now, 'liepin') == 2
    assert ap._outreach_hour_cap(_manager(FakeDb(5), [_case('l')]), members, now, 'boss') == 2 == ap._outreach_hour_cap(_manager(FakeDb(5), [_case('l')]), members, now)


def test_pick_outreach_case_counts_only_its_own_platform():
    # 12-02 Review Focus 3：BOSS 当天 8 次已满不挡猎聘选岗位；猎聘第 1 级 5 次已满不挡 BOSS。
    day = day_key();ready = lambda cid: True
    cases = [_case('b', 8), _case('l', 0, platform='liepin')]
    m = _manager(FakeDb(), [cases[1]]);m.cases = NS(list=lambda: cases)
    assert ap._pick_outreach_case(m, {'id': 't2', 'case_ids': ['l']}, ready, [], day, 'liepin') == 'l'
    m = _manager(FakeDb(), [cases[0]], limit=8);m.cases = NS(list=lambda: cases)
    assert ap._pick_outreach_case(m, {'id': 't1', 'case_ids': ['b']}, ready, [], day) is None
    cases = [_case('b', 0), _case('l', 5, platform='liepin')]
    m = _manager(FakeDb(), [cases[0]], limit=8);m.cases = NS(list=lambda: cases)
    assert ap._pick_outreach_case(m, {'id': 't1', 'case_ids': ['b']}, ready, [], day) == 'b'
    m = _manager(FakeDb(), [cases[1]]);m.cases = NS(list=lambda: cases)
    assert ap._pick_outreach_case(m, {'id': 't2', 'case_ids': ['l']}, ready, [], day, 'liepin') is None
    m.db = FakeDb(2);assert ap._pick_outreach_case(m, {'id': 't2', 'case_ids': ['l']}, ready, [], day, 'liepin') == 'l'  # 第 2 级每天 10 次，还有余量


@pytest.mark.real_limits
def test_review_budget_range_follows_the_level(monkeypatch):
    # 每批最多打开几份资料：BOSS 仍从 (1, 3) 抽；猎聘在 1 到当前级别的每批上限之间抽（第 1 级 3 份、第 4 级 6 份），没有库按第 1 级。
    monkeypatch.setattr(ap, 'random', NS(randint=lambda lo, hi: (lo, hi)))
    assert ap.FIRST_CONTACT_REVIEWS_PER_BATCH == (1, 3) and ap._review_budget(FakeDb(4), 'boss') == (1, 3) and ap._review_budget(None, 'boss') == (1, 3)
    assert ap._review_budget(FakeDb(), 'liepin') == (1, 3) and ap._review_budget(FakeDb(4), 'liepin') == (1, 6) and ap._review_budget(None, 'liepin') == (1, 3)


def test_legacy_daily_target_caps_by_the_case_platform():
    assert ap.daily_new_target({'autonomy': {'daily_new_limit': 20}}) == 8 and ap.daily_new_target({'autonomy': {'daily_new_limit': 20}}, FakeDb(5)) == 8
    liepin = {'platform': 'liepin', 'autonomy': {'daily_new_limit': 20}}
    assert ap.daily_new_target(liepin) == 5 and ap.daily_new_target(liepin, FakeDb(5)) == 20 and ap.daily_new_target(liepin, FakeDb(2)) == 10


# ---- 12-02 猎聘第 3b 批 Task 5：首聊链路接入猎聘。人工阶段（LIEPIN_FIRST_CONTACT_AUTO=False，上线时的状态）Harness 决定联系后不点任何按钮，
# 记一条 admin_pending 的首聊记录交给管理员；自动阶段走开聊页面动作（替身），没发出的释放占位、说不清的记回执不明。场景沿用 test_decision_runtime._rehearsal_env 的搭法。 ----
LP_TASK = 'a' * 32
GREETING = '您好，看到您的经历想聊聊'
DETAIL = 'https://h.liepin.com/resume/showresumedetail?res_id_encode='


@pytest.fixture
def liepin_env(tmp_path, monkeypatch, liepin_adapter):
    import cloakup.screening as sc
    from cloakup import decision_runtime as dr, liepin_search
    from cloakup.account_execution import AccountExecution
    from cloakup.job_sourcing import must_haves_revision, raw_profile
    from cloakup.sourcing import CaseStore
    from cloakup.storage import Database
    monkeypatch.setattr(dr, 'direct_proposal', lambda *a: None)
    db = Database(tmp_path);store = CaseStore(tmp_path, db)
    case = store.create('https://h.liepin.com/job/showlistpage', '测试职位A')
    store.bind_job(case, {'title': '测试职位A', 'requirements': '职业要求'});case = store.load(case['id'])
    case['platform_job'] = {'platform': 'liepin', 'encrypt_id': '12345678', 'title': '测试职位A'}
    case['anonymous_job'] = {'role': '测试职位A', 'requirements': ['职业要求']};case['desired_greeting'] = GREETING;store.save(case)
    store.set_autonomy(store.load(case['id']), True, source='test');case = store.load(case['id']);case['autonomy']['daily_new_limit'] = 5
    case['job_sourcing'] = {**raw_profile(case), 'must_haves': [{'id': 'mh1', 'text': '有团队管理经验', 'source': 'jd', 'note': '', 'added_at': 1.0}]}
    store.save(case)
    assert store.load(case['id']).get('platform') == 'liepin'
    db.put('task', LP_TASK, {'id': LP_TASK, 'revision': 1, 'config': {'name': '猎聘任务', 'engine': 'liepin_sourcing', 'case_ids': [case['id']], 'schedule': {'enabled': False},
                                                                     'execution': {'daily_new_limit': 5, 'poll_seconds': 1200, 'max_messages_per_candidate_day': 3}}})
    account = AccountExecution(db);account.set_task(LP_TASK, [case['id']], 'running', env='liepin:default')
    db.put('account_task', LP_TASK, {**db.get('account_task', LP_TASK), 'release_id': 'w' * 32})
    record = {'id': 'plan', 'task_id': LP_TASK, 'origin': 'llm', 'stale': False, 'plan': {'steps': ['按岗位要求联系'], 'success_criteria': ['取得简历'], 'risks': ['事实不足交管理员']}}
    events = []
    async def checkpoint(*a): pass
    m = NS(cases=store, db=db, root=tmp_path, checkpoint=checkpoint, account_execution=account, task_plan_records=lambda: [record], definitions=NS(list=lambda: []),
           event=lambda job, kind, msg: events.append(msg), persist=lambda job: None)
    cards = [{'geek_id': 'res%04d' % i, 'platform_label': '', 'contact_label': '打招呼', 'availability': '在职', 'summary': '职业经历摘要', 'work_history': ''} for i in range(3)]
    seen = NS(lists=0, profiles=[], closes=0, detail_closes=0, events=events, built=0, steps=[], claims=[])
    async def open_list(session, case): seen.lists += 1;return copy.deepcopy(cards)
    async def read_cards(session): return copy.deepcopy(cards)
    async def verify_list(*a): return True
    async def open_profile(session, geek_id, *a):
        seen.profiles.append(geek_id);session._boss_recommend_detail = {'page': NS(url=DETAIL + geek_id), 'geek_id': geek_id, 'res_id_encode': geek_id, 'overview': '工作经历概览 ' + geek_id}
    async def close_profile(session): seen.closes += 1;session._boss_recommend_detail = None;return True
    async def close_detail(session): seen.detail_closes += 1;session._boss_recommend_detail = None;return True
    for name, fn in dict(open_list=open_list, read_cards=read_cards, verify_list=verify_list, open_profile=open_profile, close_profile=close_profile, close_detail=close_detail).items():
        monkeypatch.setattr(liepin_search.recommend, name, fn)
    async def propose(manager, case, person, plan, actions, answer, labels, feedback): return {'action': 'contact', 'reason': '职业线索与岗位相关', 'fact_index': -1}, {}, {}
    monkeypatch.setattr(dr, 'propose', propose)
    async def screen(manager, case, person, overview, *, llm=None):
        return {'revision': must_haves_revision(case['job_sourcing']['must_haves']), 'at': time.time(), 'items': [{'id': 'mh1', 'verdict': 'met', 'evidence': '概览'}], 'outcome': 'pass', 'unclear_ids': [], 'model': 'stub'}
    monkeypatch.setattr(sc, 'screen', screen)
    async def no_sleep(seconds): pass
    monkeypatch.setattr(ap.asyncio, 'sleep', no_sleep)
    real_claim = store.claim_send
    def claim(case, cid, mid, **kw): seen.claims.append(cid);return real_claim(case, cid, mid, **kw)
    monkeypatch.setattr(store, 'claim_send', claim)
    # 开聊页面动作的替身：默认一切顺利（点了“立即开聊”，按钮变成“继续沟通”）；用例按候选人改 seen.fail / seen.result。
    seen.fail = {};seen.result = {'click_completed': True, 'button_after': '继续沟通', 'recommend_closed': True}
    class Contact:
        def __init__(self, session, require_greeting_proof=True): assert require_greeting_proof is False;seen.built += 1;self.s = session
        def _step(self, step, geek):
            seen.steps.append((step, geek))
            if seen.fail.get((step, geek)): raise seen.fail[(step, geek)]
        async def prepare(self, case, person, message):
            geek = person['profile']['geek_id'];self._step('prepare', geek)
            return {'geek_id': geek, 'job_id': case['platform_job']['encrypt_id'], 'job_title': case['platform_job']['title'], 'greeting': message['text']}
        async def configure(self, label, text): self.text = text
        async def candidate(self, geek_id, job_id): self._step('candidate', geek_id)
        async def contact_once(self, proof): self._step('contact_once', proof['geek_id']);return dict(seen.result)
    monkeypatch.setattr(liepin_search.recommend, 'BossRecommendContact', Contact)
    session = NS(platform='liepin', _boss_recommend_detail=None)
    return NS(m=m, store=store, db=db, case_id=case['id'], seen=seen, session=session, job={'id': 'r' * 32, 'account_runner': True}, account=account,
              case=lambda: store.load(case['id']), contact=lambda: ap.first_contact(m, env_job(), session, store.load(case['id'])))


def env_job(): return {'id': 'r' * 32, 'account_runner': True}


def _first_contacts(env):
    return [(p, m) for p in env.case()['candidates'].values() for m in p['outbox'] if m['intent'] == 'first_contact']


def _ledger_rows(db):
    from sqlalchemy import select
    from cloakup.storage import action_leases, operations
    with db.engine.begin() as c: return len(c.execute(select(operations.c.id)).all()) + len(c.execute(select(action_leases.c.id)).all())


def _auto(monkeypatch):
    from cloakup import liepin_contact
    monkeypatch.setattr(liepin_contact, 'LIEPIN_FIRST_CONTACT_AUTO', True)


async def test_manual_phase_hands_first_contact_to_admin_without_clicking(liepin_env):
    from cloakup import daily_report, liepin_contact
    env = liepin_env;assert liepin_contact.LIEPIN_FIRST_CONTACT_AUTO is False and liepin_contact.ADMIN_PENDING_DAYS == 7 and liepin_contact.MANUAL_DAILY == 5
    out = await ap.first_contact(env.m, env.job, env.session, env.case())
    [(person, msg)] = _first_contacts(env)
    assert out == 'handed_to_admin' and msg['status'] == 'admin_pending' and msg['text'] == GREETING and abs(msg['admin_pending_at'] - time.time()) < 5
    assert msg['admin_task'] == {'job_title': '测试职位A', 'greeting': env.case()['desired_greeting'], 'resume_no': 'res0000', 'detail_url': DETAIL + 'res0000'}
    # 没有点任何按钮：不建开聊页面动作、不占发送、账本没有记录；不算系统发出的首聊，也不计入当天首聊次数；详情已关。
    assert env.seen.built == 0 and env.seen.claims == [] and _ledger_rows(env.db) == 0 and not msg.get('claimed_at') and msg.get('approval_actor') is None
    assert person['status'] == 'profile_collected' and not ap._automated_first_contact(msg) and ap.daily_attempts(env.store, 'first_contact', platform='liepin') == 0
    assert env.seen.detail_closes == 1 and env.session._boss_recommend_detail is None and env.seen.profiles == ['res0000']
    [audit] = [a for a in env.store.audit_entries(env.case()) if a['kind'] == 'first_contact_admin_pending']
    assert audit['candidate_id'] == person['id'] and audit['details']['message_id'] == msg['id']
    [event] = [e for e in env.seen.events if '交给管理员代点' in e]
    assert person['profile']['display_name'] in event and daily_report._classify({'kind': 'step', 'message': event}) == ('first_contact_admin', 'manual')


async def test_manual_phase_hands_out_one_at_a_time_up_to_the_daily_count(liepin_env, monkeypatch):
    # 12-03 管理员：猎聘不能只盯一个人。人工阶段每天最多交出 MANUAL_DAILY（5）位，一次一位：有一条在等管理员代点就不开批；
    # 管理员代点的已被系统对上（matched）不再挡后面的交出。这里把每天条数钉成 1，看“当天交满”这一条规则。
    from cloakup import liepin_contact
    assert liepin_contact.MANUAL_DAILY == 5
    monkeypatch.setattr(liepin_contact, 'MANUAL_DAILY', 1)
    env = liepin_env
    assert await env.contact() == 'handed_to_admin' and env.seen.lists == 1
    # 第二次：入口就返回，不进找人页、不打开详情、不问模型。
    assert liepin_contact.manual_hold(env.store) == 'pending' and await env.contact() == 'blocked' and env.seen.lists == 1 and env.seen.profiles == ['res0000']
    case = env.case();[(person, msg)] = [(p, m) for p in case['candidates'].values() for m in p['outbox']]
    # 当天交出的那条不论现在什么状态（这里已作废），今天都不再交第二条；隔天没有在等的才放开。
    msg['status'] = 'expired';env.store.save(case)
    assert liepin_contact.manual_hold(env.store) == 'handed_today' and await env.contact() == 'blocked'
    msg['admin_pending_at'] -= 86400;env.store.save(case)
    assert liepin_contact.manual_hold(env.store) is None
    # 还在等管理员的（哪天交出的都算）不再开批；管理员代点已被系统对上的（12-03 起）不挡。
    msg['status'] = 'admin_pending';env.store.save(case);assert liepin_contact.manual_hold(env.store) == 'pending'
    msg.update(status='sent', approval_actor='admin_on_behalf');env.store.save(case);assert liepin_contact.manual_hold(env.store) is None
    # 作废的那一位之后不再联系：放开后看的是下一位。
    msg['status'] = 'expired';env.store.save(case)
    assert await env.contact() == 'handed_to_admin' and env.seen.profiles == ['res0000', 'res0001']


async def test_greeting_with_contact_info_is_not_refused_12_18(liepin_env):
    # 12-18 与线上机器验证通过的口径一致：首聊招呼语按平台预存原文选用，不做联系方式拦截（带网址的岗位招呼语照常发送）。
    from cloakup.attention import AttentionStore
    env = liepin_env;case = env.case();case['job_sourcing']['greeting'] = '您好，详情见 www.example-site.com 方便聊聊吗';env.store.save(case)
    assert 'example-site' in env.case()['desired_greeting']
    assert await env.contact() == 'handed_to_admin' and 'first_contact_hold' not in env.case()
    assert not [e for e in env.seen.events if '联系方式' in e]
    assert not [t for t in AttentionStore(env.db).reconcile([], [env.case()]) if t['kind'] == 'liepin_greeting_contact']


async def test_an_old_greeting_contact_hold_is_cleared_12_18(liepin_env):
    # 以前因话术含联系方式留下的记录：下一次首聊时清掉，岗位照常首聊，对应的待办随之关闭。
    from cloakup.attention import AttentionStore
    env = liepin_env;case = env.case();case['job_sourcing']['greeting'] = '您好，详情见 www.example-site.com 方便聊聊吗'
    case['first_contact_hold'] = {'kind': 'greeting_contact', 'categories': ['url'], 'at': 1};env.store.save(case)
    s = AttentionStore(env.db)
    assert [t['status'] for t in s.reconcile([], [env.case()]) if t['kind'] == 'liepin_greeting_contact'] == ['pending']
    assert await env.contact() == 'handed_to_admin' and 'first_contact_hold' not in env.case()
    assert [t['status'] for t in s.reconcile([], [env.case()]) if t['kind'] == 'liepin_greeting_contact'] == ['resolved']


@pytest.mark.parametrize('step,kind,word', [('contact_once', 'greeting', '打招呼语'), ('contact_once', 'job', '职位'), ('contact_once', 'verify', '复核'), ('prepare', 'job', '职位')])
async def test_auto_phase_setup_mismatch_releases_claim_and_parks_job(liepin_env, monkeypatch, step, kind, word):
    from cloakup import daily_report, liepin_contact
    from cloakup.action_gateway import ActionLedger
    from cloakup.attention import AttentionStore
    env = liepin_env;_auto(monkeypatch);env.seen.fail[(step, 'res0000')] = liepin_contact.ContactSetupMismatch(kind)
    job = env_job()
    assert await ap.first_contact(env.m, job, env.session, env.case()) == 'blocked'
    [(person, msg)] = _first_contacts(env)
    # 一定没发出：释放占位（不是回执不明），候选人回到占位前的状态；岗位今天放下。
    assert msg['status'] == 'stale' and msg['abort_reason'] == 'contact_setup_mismatch' and person['status'] == 'profile_collected'
    if step == 'contact_once': assert env.seen.claims == [person['id']] and ActionLedger(env.db).get(msg['operation_id'])['state'] == 'failed'
    else: assert env.seen.claims == []
    assert not any(a['kind'] == 'delivery_unknown' for a in env.store.audit_entries(env.case())) and ap.daily_attempts(env.store, 'first_contact', platform='liepin') == 0
    assert job['outreach_exhausted'] == {ap.day_key(): [env.case_id]} and env.case()['first_contact_hold']['kind'] == 'contact_setup' and env.case()['first_contact_hold']['mismatch'] == kind
    # fix round 1：记下当时在用的首聊话术和绑定职位（之后任一项改了待办就关闭）；同一原因再出现沿用原来的时间，不换一条待办。
    held = env.case()['first_contact_hold'];assert held['greeting'] == GREETING and held['job_id'] == '12345678'
    assert env.seen.detail_closes == 1 and env.session._boss_recommend_detail is None
    [event] = [e for e in env.seen.events if '对不上' in e]
    assert daily_report._classify({'kind': 'step', 'message': event}) == ('contact_setup', 'manual')
    s = AttentionStore(env.db)
    [todo] = [t for t in s.reconcile([], [env.case()]) if t['kind'] == 'liepin_contact_setup']
    assert todo['status'] == 'pending' and word in todo['detail'] and '没有发出' in todo['detail']
    assert await env.contact() == 'blocked' and env.case()['first_contact_hold'] == held
    assert [t['status'] for t in s.reconcile([], [env.case()]) if t['kind'] == 'liepin_contact_setup'] == ['pending']
    # 改好后下一次核对通过（开聊弹窗里选好并发出）：记录清掉，待办自动关闭。
    env.seen.fail.clear()
    assert await env.contact() == 'contacted' and 'first_contact_hold' not in env.case()
    assert [t['status'] for t in s.reconcile([], [env.case()]) if t['kind'] == 'liepin_contact_setup'] == ['resolved']


@pytest.mark.parametrize('step', ['candidate', 'contact_once'])
async def test_auto_phase_already_contacted_moves_on(liepin_env, monkeypatch, step):
    from cloakup import liepin_contact
    env = liepin_env;_auto(monkeypatch);env.seen.fail[(step, 'res0000')] = liepin_contact.AlreadyContacted()
    assert await env.contact() == 'contacted'
    people = {p['profile']['geek_id']: p for p in env.case()['candidates'].values()}
    first = people['res0000']['outbox'][-1];second = people['res0001']['outbox'][-1]
    # 这一位在猎聘上已沟通过：没点、没发，记为 contacted_elsewhere（不是回执不明、不算当天首聊），接着看下一位并发出。
    assert first['status'] == 'contacted_elsewhere' and people['res0000']['status'] == 'profile_collected' and not any(a['kind'] == 'delivery_unknown' for a in env.store.audit_entries(env.case()))
    assert second['status'] == 'sent' and second['receipt']['delivery_status'] == 'submitted' and people['res0001']['status'] == 'waiting_reply'
    assert env.seen.profiles == ['res0000', 'res0001'] and ap.daily_attempts(env.store, 'first_contact', platform='liepin') == 1
    # 之后的批次不再打开这一位。
    assert await env.contact() == 'contacted' and env.seen.profiles == ['res0000', 'res0001', 'res0002']


async def test_auto_phase_submits_only_when_the_button_turned(liepin_env, monkeypatch):
    # 12-02 Task 4 复核带来的要求：click_completed 为真还不够，详情页按钮变成“继续沟通”才记为已提交；发出后关掉详情标签。
    env = liepin_env;_auto(monkeypatch)
    assert await env.contact() == 'contacted'
    [(person, msg)] = _first_contacts(env)
    assert msg['status'] == 'sent' and msg['approval_actor'] == 'automation' and msg['text'] == GREETING and person['status'] == 'waiting_reply'
    assert env.seen.steps == [('prepare', 'res0000'), ('candidate', 'res0000'), ('contact_once', 'res0000')] and env.seen.detail_closes == 1


@pytest.mark.parametrize('button', ['继续沟通', '立即沟通'])
async def test_auto_phase_records_the_adopted_platform_greeting_issue1_12_11(liepin_env, monkeypatch, button):
    # 12-11 issue #1：弹窗里没有与岗位记录全等的一句，用了选中的那一句发出：起草原文不改，实际发出的原文记在 sent_text（回执不明也记），
    # 留一条岗位审计，岗位不放下、不生成待办；“我发起的”对会话时按 sent_text 比。
    from cloakup import liepin_contact
    env = liepin_env;_auto(monkeypatch);adopted = '你好，平台上选中的打招呼语。'
    env.seen.result = {'click_completed': True, 'button_after': button, 'recommend_closed': True, 'greeting_adopted': adopted}
    out = await env.contact()
    [(person, msg)] = _first_contacts(env)
    assert msg['text'] == GREETING and msg['sent_text'] == adopted and env.case()['platform_greeting_text'] == adopted
    assert msg['status'] == ('sent' if button == '继续沟通' else 'delivery_unknown') and out == ('contacted' if button == '继续沟通' else 'blocked')
    [audit] = [a for a in env.store.audit_entries(env.case()) if a['kind'] == 'first_contact_greeting_adopted']
    assert audit['candidate_id'] == person['id'] and audit['details']['message_id'] == msg['id']
    assert 'first_contact_hold' not in env.case() and not env.case().get('first_contact_parked')
    assert not liepin_contact._failed_greeting(msg, {'direction': 'out', 'text': adopted})


@pytest.mark.parametrize('result', [{'click_completed': True, 'button_after': '立即沟通'}, {'click_completed': True, 'button_after': ''}, {'click_completed': False, 'button_after': '继续沟通', 'error': 'dialog_not_shown'}])
async def test_auto_phase_unclear_outcome_is_delivery_unknown_and_ends_the_batch(liepin_env, monkeypatch, result):
    from cloakup import daily_report
    env = liepin_env;_auto(monkeypatch);env.seen.result = result
    assert await env.contact() == 'blocked'
    [(person, msg)] = _first_contacts(env)
    assert msg['status'] == 'delivery_unknown' and person['status'] == 'delivery_unknown' and env.seen.profiles == ['res0000']
    assert any(daily_report._classify({'kind': 'step', 'message': e}) == ('delivery_unknown', 'manual') for e in env.seen.events)
    # 不重试：这一位之后不再打开。
    env.seen.result = {'click_completed': True, 'button_after': '继续沟通'}
    assert await env.contact() == 'contacted' and env.seen.steps.count(('contact_once', 'res0000')) == 1


async def test_auto_phase_other_errors_stay_delivery_unknown_and_certain_misses_release(liepin_env, monkeypatch):
    from cloakup.account_execution import ActionBudgetExhausted
    from cloakup.liepin_search import _item
    from cloakup.sourcing import SourcingError
    from cloakup.sourcing_platform import ProfileChanged
    env = liepin_env;_auto(monkeypatch)
    # 说不清有没有点出去的（上面几种之外的任何错误）：回执不明，不重试，照常向上抛。
    env.seen.fail[('contact_once', 'res0000')] = _item('开聊弹窗已经变了，未点击')
    with pytest.raises(SourcingError): await env.contact()
    people = lambda: {p['profile']['geek_id']: p for p in env.case()['candidates'].values()}
    assert people()['res0000']['outbox'][-1]['status'] == 'delivery_unknown'
    # 点击前发现详情页不是预期的样子（ProfileChanged）、页面预算拒绝：一定没发出，释放占位。
    env.seen.fail[('contact_once', 'res0001')] = ProfileChanged('简历详情页上还有没关掉的弹窗')
    assert await env.contact() == 'blocked'
    msg = people()['res0001']['outbox'][-1]
    assert msg['status'] == 'stale' and msg['abort_reason'] == 'profile_changed' and people()['res0001']['status'] == 'profile_collected' and env.session._boss_recommend_detail is None
    people()  # res0001 冷却中，下一批看 res0002
    env.seen.fail[('contact_once', 'res0002')] = ActionBudgetExhausted('hour', time.time() + 600)
    assert await env.contact() == 'blocked'
    msg = people()['res0002']['outbox'][-1]
    assert msg['status'] == 'stale' and msg['abort_reason'] == 'action_budget'


async def test_auto_phase_needs_page_room_before_drafting(liepin_env, monkeypatch):
    # 一次猎聘开聊最多 6 次页面点击：本小时剩下的不够就不起草、不占位，结束本批。
    from cloakup import liepin_contact
    env = liepin_env;_auto(monkeypatch);asked = []
    monkeypatch.setattr(env.account, 'budget_headroom', lambda need, now=None, *, env='boss:default': asked.append((need, env)) or False)
    assert await env.contact() == 'blocked'
    assert asked == [(liepin_contact.ACTION_NEED, 'liepin:default')] and liepin_contact.ACTION_NEED == 6
    assert _first_contacts(env) == [] and env.seen.built == 0 and env.seen.claims == []


def test_expired_admin_handoff_is_voided_at_the_safe_point(liepin_env):
    from cloakup import liepin_contact
    env = liepin_env;case = env.case()
    person = env.store.add_candidate(case, 'liepin-res:res0009', 'https://h.liepin.com/search/getConditionItem', {'geek_id': 'res0009', 'display_name': '候选人 1'})
    msg = env.store.draft(case, person['id'], 'first_contact', GREETING)
    env.store._message(env.store.candidate(case, person['id']), msg['id']).update(status='admin_pending', admin_pending_at=time.time() - 6.9 * 86400);env.store.save(case)
    assert liepin_contact.expire_admin_pending(env.store) == 0
    assert liepin_contact.expire_admin_pending(env.store, now=time.time() + 86400) == 1 and liepin_contact.expire_admin_pending(env.store, now=time.time() + 86400) == 0
    [(p, m)] = _first_contacts(env)
    assert m['status'] == 'expired' and any(a['kind'] == 'first_contact_admin_expired' for a in env.store.audit_entries(env.case()))


async def test_boss_first_contact_unchanged(env, monkeypatch):  # noqa: F811
    # BOSS 仍用 boss_recommend.BossRecommendContact：不看猎聘的开关、不查联系方式、不要求按钮文字，点击正常返回就记为已提交。
    from cloakup import boss_recommend
    m, c, seen = _first_contact_env(env, monkeypatch, 2, lambda geek: 'contact')
    c = m.cases.load(c['id']);c['platform_greeting_text'] = c['desired_greeting'] = '您好，方便聊聊吗？微信 wx_abcde12';m.cases.save(c)
    steps = []
    class Adapter:
        def __init__(self, session, require_greeting_proof=True): assert require_greeting_proof is False
        async def prepare(self, case, person, message): steps.append('prepare');return {'geek_id': person['profile']['geek_id'], 'job_id': 'j'}
        async def configure(self, label, text): steps.append('configure')
        async def candidate(self, geek_id, job_id): steps.append('candidate')
        async def contact_once(self, proof): steps.append('contact_once');return {'click_completed': True}
    monkeypatch.setattr(boss_recommend, 'BossRecommendContact', Adapter)
    assert await ap.first_contact(m, {}, NS(), m.cases.load(c['id'])) == 'contacted'
    assert steps == ['prepare', 'configure', 'candidate', 'contact_once']
    sent = [x for p in m.cases.load(c['id'])['candidates'].values() for x in p['outbox'] if x['intent'] == 'first_contact']
    assert [x['status'] for x in sent] == ['sent'] and sent[0]['receipt']['evidence'] == '目标岗位和候选人已核验，打招呼点击正常返回' and 'first_contact_hold' not in m.cases.load(c['id'])


def test_rehearsal_hint_when_the_recorded_greeting_is_not_on_the_platform():
    # 设计 4.0：演练结束读到的平台招呼语里没有一条与岗位记录全等时加一句提示；读不出来、岗位没记录时不提示。
    case = {'job': {'label': '测试职位A'}, 'desired_greeting': GREETING}
    assert ap._rehearsal_greeting_hint(case, {'selected': GREETING, 'by_job': None}) == '' == ap._rehearsal_greeting_hint(case, {'selected': '别的', 'by_job': {'测试职位A': ' ' + GREETING + ' '}})
    hint = ap._rehearsal_greeting_hint(case, {'selected': '您好，方便聊聊吗？', 'by_job': {}})
    assert '岗位记录的招呼语在猎聘上找不到，首聊时会被放下' in hint
    assert ap._rehearsal_greeting_hint(case, None) == '' == ap._rehearsal_greeting_hint({'job': {'label': 'x'}}, {'selected': 'a', 'by_job': {}})


async def test_manual_phase_five_handoffs_a_day_12_03(liepin_env):
    # 12-03 管理员：人工阶段每天最多交出 5 位，一次一位。前一位管理员代点、系统对上之后交下一位；当天交满 5 位后不再开批。
    import copy
    from cloakup import liepin_contact
    env = liepin_env
    for _n in range(2):
        assert liepin_contact.manual_hold(env.store) is None and await env.contact() == 'handed_to_admin'
        assert liepin_contact.manual_hold(env.store) == 'pending' and await env.contact() == 'blocked'
        case = env.case()
        for p in case['candidates'].values():
            for m in p['outbox']:
                if m.get('status') == 'admin_pending':m.update(status='sent', approval_actor='admin_on_behalf')
        env.store.save(case)
    assert env.seen.profiles[:2] == ['res0000', 'res0001']
    # 当天再交出 3 位（都已对上）：合计 5 位，今天不再开批。
    case = env.case();[person] = [p for p in case['candidates'].values() if p['outbox']][:1]
    for k in range(3):
        extra = copy.deepcopy(person);extra['id'] = f'extra{k}';extra['outbox'] = [{**copy.deepcopy(person['outbox'][0]), 'id': f'm{k}'}]
        case['candidates'][extra['id']] = extra
    env.store.save(case)
    assert liepin_contact.manual_hold(env.store) == 'handed_today' and await env.contact() == 'blocked'


async def test_dismissed_admin_handoff_is_skipped_afterwards(liepin_env, monkeypatch):
    # 12-02 Task 5 fix round 1（复核 Minor 2）：管理员决定不联系、写说明关闭待办 → 安全点把记录作废，不再挡 7 天；当天交满后不再交，隔天交的是下一位。
    from cloakup import liepin_contact
    monkeypatch.setattr(liepin_contact, 'MANUAL_DAILY', 1)   # 12-03 起每天 5 位；这里看“当天交满”
    from cloakup.attention import AttentionStore
    env = liepin_env;s = AttentionStore(env.db)
    assert await env.contact() == 'handed_to_admin'
    [todo] = [t for t in s.reconcile([], [env.case()]) if t['kind'] == 'liepin_first_contact']
    s.update(todo['id'], {'status': 'resolved', 'note': '不联系这一位'})
    assert ap._liepin_manual_hold(env.m, ap.adapter_of(env.session)) == 'handed_today' and await env.contact() == 'blocked'
    [(person, msg)] = _first_contacts(env);assert msg['status'] == 'expired'
    case = env.case();env.store._message(env.store.candidate(case, person['id']), msg['id'])['admin_pending_at'] -= 86400;env.store.save(case)
    assert liepin_contact.manual_hold(env.store) is None and await env.contact() == 'handed_to_admin' and env.seen.profiles == ['res0000', 'res0001']


async def test_auto_phase_closes_the_detail_tab_on_the_remaining_exits(liepin_env, monkeypatch):
    # 12-02 Task 5 fix round 1（复核 Minor 3）：占位前发现任务不能发送（暂停、时段外、预算）而返回，以及开聊过程中出错记回执不明，都把详情标签页关掉。
    # 关不掉不盖住原来的错误、不改回执不明；页面级问题不关（任务停下，页面留给人看）。
    from cloakup.liepin_search import _item
    from cloakup.sourcing import SourcingError
    from cloakup import liepin_search
    env = liepin_env;_auto(monkeypatch);allowed = [False]
    # 准备阶段（开聊按钮核对）做完之后任务才变得不能发送：正是占位前再核一次的那个出口。
    monkeypatch.setattr(env.account, 'can_send', lambda cid, **kw: allowed[0] or ('candidate', 'res0000') not in env.seen.steps)
    assert await env.contact() == 'blocked' and env.seen.detail_closes == 1 and env.session._boss_recommend_detail is None and env.seen.claims == []
    allowed[0] = True
    people = lambda: {p['profile']['geek_id']: p for p in env.case()['candidates'].values()}
    env.seen.fail[('contact_once', 'res0000')] = _item('开聊弹窗已经变了，未点击')
    with pytest.raises(SourcingError, match='开聊弹窗已经变了'): await env.contact()
    assert people()['res0000']['outbox'][-1]['status'] == 'delivery_unknown' and env.seen.detail_closes == 2 and env.session._boss_recommend_detail is None
    # 关详情自己出错：原来的错误照常抛出，记录仍是回执不明。
    async def broken(session): env.seen.detail_closes += 1;raise RuntimeError('标签页关不掉')
    monkeypatch.setattr(liepin_search.recommend, 'close_detail', broken)
    env.seen.fail[('contact_once', 'res0001')] = _item('开聊弹窗已经变了，未点击')
    with pytest.raises(SourcingError, match='开聊弹窗已经变了'): await env.contact()
    assert people()['res0001']['outbox'][-1]['status'] == 'delivery_unknown' and env.seen.detail_closes == 3
    # 页面级问题（点了开聊按钮却没有弹窗、像是已发出）：什么都不再动，详情页留给人看。
    env.seen.fail[('contact_once', 'res0002')] = SourcingError('点立即沟通后没有出现选择职位的窗口', error_level='page', error_code='contact_dialog_missing')
    with pytest.raises(SourcingError, match='没有出现选择职位的窗口'): await env.contact()
    assert people()['res0002']['outbox'][-1]['status'] == 'delivery_unknown' and env.seen.detail_closes == 3 and env.session._boss_recommend_detail is not None


# ---- 12-02 猎聘第 3b 批 Task 6：管理员按系统记录代点后，系统在“我发起的”里对上并接手（设计 4.3）。 ----
async def test_admin_handoff_is_matched_in_the_initiated_tab_and_the_todo_closes(liepin_env, monkeypatch):
    # 人工阶段交出一条 → 管理员在猎聘上按记录的职位和招呼语打了招呼 → 下一轮读“我发起的”：称呼第一个字、沟通职位、首条我方消息＝招呼语原文都对上，
    # 记录转 sent（admin_on_behalf）、待办自动关闭、会话按系统发起接手；计入当天和当小时的猎聘首聊次数（不重复计），不算系统发出的；开关改自动之前仍不开批。
    import dataclasses
    from cloakup import decision_runtime as dr, followup, job_quota, liepin_contact, resume_archive, sourcing_platform as sp
    from cloakup.attention import AttentionStore
    from test_conversation_origin import _Chat, _msg, _shown_now  # 12-02 终审 C1：时间读不出不再放过，替身写当下的时分
    env = liepin_env;s = AttentionStore(env.db)
    assert await env.contact() == 'handed_to_admin'
    case = env.case();[(person, msg)] = _first_contacts(env)
    case['candidates'][person['id']]['profile']['platform_label'] = '对**';env.store.save(case)  # 找人卡片上的脱敏姓名；替身的会话称呼是“对方<会话>”
    assert [t['status'] for t in s.reconcile([], [env.case()]) if t['kind'] == 'liepin_first_contact'] == ['pending']
    asked, talked = [], []
    class Chat(_Chat):
        async def open_menu(self, session, initiated=False): asked.append(initiated);return [dict(r) for r in self.rows]
    chat = Chat([{'chat_id': 'i1', 'text': '您好', 'receiver': '对方i1', 'unread': False, 'new_greeting': False, 'initiated': True, 'time': _shown_now()}],
                {'i1': {'messages': [_msg(1, 'out', GREETING)], 'first_direction': 'out', 'first_time': _shown_now()}})
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(sp.adapter_for('liepin'), chat=chat))
    async def noop(*a, **k): pass
    async def run_conversation(manager, job, session, case_id, candidate_id, snap): talked.append(candidate_id)
    monkeypatch.setattr(resume_archive, 'capture', noop);monkeypatch.setattr(dr, 'run_conversation', run_conversation)
    assert ap.daily_attempts(env.store, 'first_contact', platform='liepin') == 0
    await ap.sync_and_follow(env.m, {'id': 'run', 'params': {}}, env.session, env.case())
    [(person, msg)] = _first_contacts(env)
    assert asked == [True] and msg['status'] == 'sent' and msg['approval_actor'] == 'admin_on_behalf' and not msg.get('claimed_at') and msg['receipt']['conversation']['chat_id'] == 'i1'
    assert person['conversation_origin'] == 'system' and person['conversation']['job_title'] == '测试职位A' and talked == [] and len(env.case()['candidates']) == 1
    await ap.sync_and_follow(env.m, {'id': 'run', 'params': {}}, env.session, env.case())  # 接手在上一轮末尾才定，这一轮起照常处理这条会话
    assert talked == [person['id']] and asked == [True, False]
    assert [t['status'] for t in s.reconcile([], [env.case()]) if t['kind'] == 'liepin_first_contact'] == ['resolved']
    # 计数：当天、当小时各 1 次；与系统发出的分得开（Task 7 的级别评估只数 automation）。
    assert ap.daily_attempts(env.store, 'first_contact', platform='liepin') == 1 == job_quota.hour_attempts(env.store, time.time(), platform='liepin')
    assert ap.daily_attempts(env.store, 'first_contact', platform='boss') == 0 and ap._automated_first_contact(msg) and msg['approval_actor'] != 'automation'
    # 12-03 管理员：对上之后不再挡，人工阶段可以接着交下一位（当天不超过 MANUAL_DAILY）。
    assert liepin_contact.manual_hold(env.store) is None and _ledger_rows(env.db) == 0
    # 追聊：这条会话归系统，代点的首聊与系统发出的一样是追聊的起点（不再是 no_verified_send）。
    assert followup.evaluate(env.case(), person, platform='liepin')['state'] not in ('no_verified_send', 'closed', 'disabled')


def test_admin_on_behalf_first_contact_counts_once_by_its_sent_time():
    from cloakup import job_quota
    now = time.time();day = day_key(now)
    done = {'intent': 'first_contact', 'status': 'sent', 'approval_actor': 'admin_on_behalf', 'sent_at': now, 'admin_pending_at': now - 2 * 86400}
    assert job_quota.attempted_on(done, day, 'first_contact') and not job_quota.attempted_on(done, day_key(now - 2 * 86400), 'first_contact') and not job_quota.attempted_on(done, day, 'reply')
    # 还在等管理员、已作废的不计；系统占位的仍只按占位时间计一次。
    for status in ('admin_pending', 'expired'): assert not job_quota.attempted_on({**done, 'status': status}, day, 'first_contact'), status
    assert job_quota.attempted_on({'intent': 'first_contact', 'status': 'sent', 'approval_actor': 'automation', 'claimed_at': now - 86400, 'sent_at': now}, day, 'first_contact') is False
    store = NS(list=lambda: [{'id': 'l', 'platform': 'liepin', 'candidates': {'p': {'outbox': [done]}}}])
    assert job_quota.hour_attempts(store, now, platform='liepin') == 1 and job_quota.hour_attempts(store, now + 7200, platform='liepin') == 0 and job_quota.hour_attempts(store, now, platform='boss') == 0


# ---- 12-02 猎聘第 3b 批 Task 7：级别的每日评定（设计 6.3）。执行器每天第一轮对“上一个有执行的日子”评一次；人工阶段不评；BOSS 没有级别。 ----
D1, D2, D3 = 1796176800.0, 1796263200.0, 1796349600.0   # 上海时间 2026-12-02、12-03、12-04 的 10:00（周三到周五）


def _add_first_contact(env, at, status='sent', actor='automation', **extra):
    case = env.case();n = len(case['candidates']) + 1
    case['candidates']['p%d' % n] = {'id': 'p%d' % n, 'status': 'waiting_reply', 'inbox': [], 'outbox': [
        {'id': 'm%d' % n, 'intent': 'first_contact', 'status': status, 'approval_actor': actor, 'claimed_at': at, **({'sent_at': at} if status == 'sent' else {}), **extra}]}
    env.store.save(case)


@pytest.fixture
def liepin_runner(liepin_env, monkeypatch):
    """猎聘自动首聊阶段的执行器场景：12-02 这天已经有执行（级别文档的 last_active_day），当天系统发出 2 条首聊。"""
    from cloakup import outreach_level
    _auto(monkeypatch)
    liepin_env.db.put('outreach_level', 'liepin', {'id': 'liepin', 'level': 1, 'last_active_day': day_key(D1)})
    _add_first_contact(liepin_env, D1);_add_first_contact(liepin_env, D1 + 600)
    liepin_env.P = ap.adapter_for('liepin');liepin_env.level = lambda: outreach_level.current(liepin_env.db, 'liepin')
    return liepin_env


async def test_level_is_evaluated_once_on_the_first_round_of_a_new_day(liepin_runner):
    # 12-02 Review Focus 5：重启后同一天不再评
    from cloakup import daily_report
    env = liepin_runner;job = {'id': 'r1'}
    assert ap.evaluate_outreach_level(env.m, job, env.P, now=D1 + 3600) is None and env.level() == 1   # 当天不评当天
    assert ap.evaluate_outreach_level(env.m, job, env.P, now=D2) == {'from': 1, 'to': 2, 'reason': 'clean_day'} and env.level() == 2
    assert [e for e in env.seen.events if '首聊额度' in e] == ['猎聘首聊额度从每天 5 个调到 10 个（2026-12-02 首聊正常：没有风险提示、没有页面级暂停、回执不明不超过 1 条）；不需要处理']
    assert daily_report._classify({'message': env.seen.events[-1]}) == ('outreach_level', 'raised')
    doc = env.db.get('outreach_level', 'liepin');assert (doc['last_evaluated_day'], doc['last_active_day']) == ('2026-12-02', '2026-12-03')
    revision = env.db.revision('outreach_level', 'liepin')
    # 同一天后面的每一轮、以及重启后换了运行记录的第一轮都不再评、不再写库。
    assert ap.evaluate_outreach_level(env.m, job, env.P, now=D2 + 1800) is None
    assert ap.evaluate_outreach_level(env.m, {'id': 'r2'}, env.P, now=D2 + 3600) is None
    assert env.level() == 2 and env.db.revision('outreach_level', 'liepin') == revision and len([e for e in env.seen.events if '首聊额度' in e]) == 1
    # 12-03 没有系统发出的首聊：12-04 评 12-03，保持原级，不写事件。
    assert ap.evaluate_outreach_level(env.m, {'id': 'r3'}, env.P, now=D3) == {'from': 2, 'to': 2, 'reason': 'no_outreach'}
    assert env.level() == 2 and len([e for e in env.seen.events if '首聊额度' in e]) == 1


async def test_no_evaluation_while_first_contact_is_manual(liepin_runner, monkeypatch):
    from cloakup import liepin_contact
    env = liepin_runner;monkeypatch.setattr(liepin_contact, 'LIEPIN_FIRST_CONTACT_AUTO', False)
    before = env.db.get('outreach_level', 'liepin');revision = env.db.revision('outreach_level', 'liepin')
    assert ap.evaluate_outreach_level(env.m, {'id': 'r1'}, env.P, now=D2) is None
    # 人工阶段整个跳过：不评、不记“有执行的日子”、不写库、不写事件。
    assert env.db.get('outreach_level', 'liepin') == before and env.db.revision('outreach_level', 'liepin') == revision and not [e for e in env.seen.events if '首聊额度' in e]


def test_boss_level_is_evaluated_and_liepin_waits_for_automatic_first_contact(monkeypatch):
    # 12-03 管理员：BOSS 首聊分级快升 8 → 12 → 20，BOSS 一直评级；猎聘仍在人工阶段（LIEPIN_FIRST_CONTACT_AUTO=False）时不评。没有级别表的平台不评。
    from cloakup import liepin_contact
    assert ap._level_evaluated('boss') is True and ap._level_evaluated('other') is False
    monkeypatch.setattr(liepin_contact, 'LIEPIN_FIRST_CONTACT_AUTO', False);assert ap._level_evaluated('liepin') is False
    monkeypatch.setattr(liepin_contact, 'LIEPIN_FIRST_CONTACT_AUTO', True);assert ap._level_evaluated('liepin') is True


def test_day_facts_count_only_system_first_contacts_of_that_day(liepin_runner):
    # 设计 6.3：管理员代点的那一次不计入级别判断；回执不明按当天系统首聊数；前一评定日另数。
    env = liepin_runner
    _add_first_contact(env, D1 + 60, actor='admin_on_behalf');_add_first_contact(env, D1 + 120, status='delivery_unknown')
    _add_first_contact(env, D1 + 180, status='admin_pending', actor=None);_add_first_contact(env, D1 + 240, status='expired', actor=None)
    _add_first_contact(env, D2, status='delivery_unknown');_add_first_contact(env, D2 + 60)
    _add_first_contact(env, D1 - 86400, status='delivery_unknown');_add_first_contact(env, D1 - 86400 + 60, status='delivery_unknown')
    case = env.case();case['candidates']['p1']['outbox'].append({'id': 'r', 'intent': 'reply', 'status': 'sent', 'approval_actor': 'automation', 'claimed_at': D1, 'sent_at': D1});env.store.save(case)
    assert ap.outreach_day_facts(env.m, 'liepin', '2026-12-02') == {'risk': False, 'paused': False, 'sent': 2, 'unknown': 1, 'prev_unknown': 0}
    env.db.put('outreach_level', 'liepin', {**env.db.get('outreach_level', 'liepin'), 'last_evaluated_day': '2026-12-01'})
    assert ap.outreach_day_facts(env.m, 'liepin', '2026-12-02')['prev_unknown'] == 2
    assert ap.outreach_day_facts(env.m, 'liepin', '2026-12-03') == {'risk': False, 'paused': False, 'sent': 1, 'unknown': 1, 'prev_unknown': 2}
    # BOSS 岗位上的首聊不算进猎聘。
    boss = env.store.create('https://www.zhipin.com/job_detail/x.html', '测试职位B');boss = env.store.load(boss['id'])
    boss['candidates']['b'] = {'id': 'b', 'outbox': [{'id': 'bm', 'intent': 'first_contact', 'status': 'sent', 'approval_actor': 'automation', 'claimed_at': D1, 'sent_at': D1}]};env.store.save(boss)
    assert ap.outreach_day_facts(env.m, 'liepin', '2026-12-02')['sent'] == 2


def test_day_facts_see_that_days_risk_on_this_platform_only(liepin_runner):
    env = liepin_runner;clean = {'risk': False, 'paused': False}
    def facts(day='2026-12-02'): return {k: v for k, v in ap.outreach_day_facts(env.m, 'liepin', day).items() if k in clean}
    # BOSS 的风险提示、冷静期、疑似字样都不算猎聘的。
    env.account.set_task('boss-task', ['b1'], 'running')
    env.db.put('account_task', 'boss-task', {**env.db.get('account_task', 'boss-task'), 'platform_risk': {'text': '操作过于频繁', 'at': D1}})
    env.db.put('platform_risk_cooldown', 'boss', {'id': 'boss', 'text': '外挂', 'at': D1, 'level': 'hard'});env.db.put('platform_risk_suspect', 'boss', {'id': 'boss', 'day': '2026-12-02'})
    assert facts() == clean
    member = env.db.get('account_task', LP_TASK)
    # 成员记录上的风险提示（含一闪而过的，source=flash）按出现那天算；后来升级为硬风控的那天也算。
    env.db.put('account_task', LP_TASK, {**member, 'platform_risk': {'text': '操作过于频繁', 'at': D1 + 60, 'source': 'flash', 'idle': True}})
    assert facts()['risk'] is True and facts('2026-12-03')['risk'] is False
    env.db.put('account_task', LP_TASK, {**member, 'platform_risk': {'text': '操作过于频繁', 'at': D1 - 86400, 'upgraded_at': D1 + 60, 'level': 'hard'}})
    assert facts()['risk'] is True
    # 成员记录没有了（或被改写）：当天因风险提示暂停的历史仍在。修正轮 1 起风险按“从那天到评定这一刻”算，之后的日子不受更早的记录影响。
    env.db.put('account_task', LP_TASK, {**member, 'history': [*member['history'], {'at': D1 + 60, 'status': 'paused', 'actor': 'system', 'reason': 'platform_risk_notice'}]})
    assert facts()['risk'] is True and facts('2026-12-03')['risk'] is False
    env.db.put('account_task', LP_TASK, member);assert facts() == clean
    # 账号级记录：没有任务可记时的硬风控、疑似风险字样。
    env.db.put('platform_risk_cooldown', 'liepin', {'id': 'liepin', 'text': '外挂', 'at': D1 + 60, 'level': 'hard'});assert facts()['risk'] is True and facts('2026-12-03')['risk'] is False
    env.db.delete('platform_risk_cooldown', 'liepin');env.db.put('platform_risk_suspect', ap.adapter_for('liepin').state_key, {'day': '2026-12-02', 'phrase': '账号存在异常'})
    assert facts()['risk'] is True and facts('2026-12-03')['risk'] is False


def test_day_facts_see_a_system_pause_during_first_contact(liepin_runner):
    # 首聊阶段的页面级暂停记在成员的状态历史上（stage='first_contact'，workbench 暂停时写）：重启后仍在。别的阶段、管理员暂停、别的日子不算。
    env = liepin_runner;member = env.db.get('account_task', LP_TASK)
    def paused(history, day='2026-12-02'):
        env.db.put('account_task', LP_TASK, {**member, 'history': [*member['history'], *history]});return ap.outreach_day_facts(env.m, 'liepin', day)['paused']
    assert paused([{'at': D1, 'status': 'paused', 'actor': 'system', 'reason': 'executor_error:SourcingError'}]) is False
    assert paused([{'at': D1, 'status': 'paused', 'actor': 'admin', 'reason': 'manual', 'stage': 'first_contact'}]) is False
    assert paused([{'at': D1, 'status': 'paused', 'actor': 'system', 'reason': 'executor_error:SourcingError', 'stage': 'first_contact'}]) is True
    assert paused([{'at': D1, 'status': 'paused', 'actor': 'system', 'reason': 'executor_error:SourcingError', 'stage': 'first_contact'}], '2026-12-03') is False


async def test_risk_pause_or_unknown_receipts_hold_or_lower_the_level(liepin_runner):
    env = liepin_runner;member = env.db.get('account_task', LP_TASK)
    env.db.put('outreach_level', 'liepin', {**env.db.get('outreach_level', 'liepin'), 'level': 3})
    env.db.put('account_task', LP_TASK, {**member, 'history': [*member['history'], {'at': D1, 'status': 'paused', 'actor': 'system', 'reason': 'executor_error:SourcingError', 'stage': 'first_contact'}]})
    assert ap.evaluate_outreach_level(env.m, {'id': 'r1'}, env.P, now=D2)['reason'] == 'paused' and env.level() == 3
    # 12-03、12-04 连续两天回执不明超过 1 条：下一个有执行的日子退一级，事件写明原因。
    for at in (D2, D2 + 60, D2 + 120, D3, D3 + 60): _add_first_contact(env, at, status='delivery_unknown')
    _add_first_contact(env, D2 + 180);_add_first_contact(env, D3 + 120)
    assert ap.evaluate_outreach_level(env.m, {'id': 'r2'}, env.P, now=D3)['reason'] == 'delivery_unknown' and env.level() == 3
    assert ap.evaluate_outreach_level(env.m, {'id': 'r3'}, env.P, now=D3 + 3 * 86400) == {'from': 3, 'to': 2, 'reason': 'delivery_unknown_two_days'}
    assert [e for e in env.seen.events if '首聊额度' in e] == ['猎聘首聊额度从每天 20 个调到 10 个（连续两天首聊回执不明超过 1 条）；已生成待办，请核对']   # 修正轮 1：降级要人核对（设计 6.3）


# ---- 12-02 Task 7 修正轮 1 ----
async def test_idle_risk_notice_the_morning_after_a_clean_day_keeps_the_level_at_one(liepin_runner, monkeypatch):
    # 评审复现：级别 3，12-02 干净；12-03 早上第一轮之前出现风险提示（任务当时没在运行，只记下 idle），管理员恢复 → 退回 1。
    # 第一轮不能再拿 12-02 这个干净的日子把级别升回去；12-03（恢复当天）也不评；12-04 干净，12-05 才升到 2。
    from cloakup import outreach_level
    env = liepin_runner;member = env.db.get('account_task', LP_TASK)
    env.db.put('outreach_level', 'liepin', {**env.db.get('outreach_level', 'liepin'), 'level': 3})
    env.db.put('account_task', LP_TASK, {**member, 'platform_risk': {'text': '操作过于频繁', 'at': D2 - 3600, 'idle': True, 'source': 'flash'}})
    # 即使没有回退，评 12-02 时也看得到之后（到评定这一刻为止）的风险记录：不升。
    assert ap.outreach_day_facts(env.m, 'liepin', '2026-12-02')['risk'] is True
    monkeypatch.setattr(outreach_level, 'day_key', lambda *a: '2026-12-03');outreach_level.reset(env.db, 'liepin', 'platform_risk')
    assert env.level() == 1
    assert ap.evaluate_outreach_level(env.m, {'id': 'r1'}, env.P, now=D2) is None and env.level() == 1
    _add_first_contact(env, D2 + 600);_add_first_contact(env, D3 + 600)
    assert ap.evaluate_outreach_level(env.m, {'id': 'r2'}, env.P, now=D3) is None and env.level() == 1
    assert ap.evaluate_outreach_level(env.m, {'id': 'r3'}, env.P, now=D3 + 86400) == {'from': 1, 'to': 2, 'reason': 'clean_day'}
    assert not [e for e in env.seen.events if '调到 5 个' in e]


def test_day_facts_count_risk_records_from_that_day_up_to_now(liepin_runner):
    # 修正轮 1：被评的那天之后、评定之前出现的风险记录也算（成员记录、冷静期、疑似字样、风险暂停历史）；更早的不算。
    env = liepin_runner;member = env.db.get('account_task', LP_TASK)
    def risk(day): return ap.outreach_day_facts(env.m, 'liepin', day)['risk']
    env.db.put('account_task', LP_TASK, {**member, 'platform_risk': {'text': '操作过于频繁', 'at': D2}})
    assert risk('2026-12-02') and risk('2026-12-03') and not risk('2026-12-04')
    env.db.put('account_task', LP_TASK, {**member, 'history': [*member['history'], {'at': D2, 'status': 'paused', 'actor': 'system', 'reason': 'platform_risk_notice'}]})
    assert risk('2026-12-02') and not risk('2026-12-04')
    env.db.put('account_task', LP_TASK, member);env.db.put('platform_risk_cooldown', 'liepin', {'id': 'liepin', 'text': '外挂', 'at': D2, 'level': 'hard'})
    assert risk('2026-12-02') and not risk('2026-12-04')
    env.db.delete('platform_risk_cooldown', 'liepin');env.db.put('platform_risk_suspect', ap.adapter_for('liepin').state_key, {'day': '2026-12-03'})
    assert risk('2026-12-02') and risk('2026-12-03') and not risk('2026-12-04')
    # 首聊阶段的暂停仍只看当天。
    env.db.put('account_task', LP_TASK, {**member, 'history': [*member['history'], {'at': D2, 'status': 'paused', 'actor': 'system', 'reason': 'executor_error:X', 'stage': 'first_contact'}]})
    assert ap.outreach_day_facts(env.m, 'liepin', '2026-12-02')['paused'] is False and ap.outreach_day_facts(env.m, 'liepin', '2026-12-03')['paused'] is True


async def test_level_change_event_is_emitted_even_when_marking_today_conflicts(liepin_runner, monkeypatch):
    # 修正轮 1（M1）：评定已写成功、接着记“今天有执行”时与管理员的调整撞上：升降级事件照样写出；今天的标记下一轮再记，不会再评一次。
    from cloakup import outreach_level
    env = liepin_runner;job = {'id': 'r1'};real = outreach_level.mark_active;fails = [1]
    def mark(db, platform, day):
        if fails:fails.pop();raise ValueError('配置已被其他操作修改，请刷新后再保存')
        return real(db, platform, day)
    monkeypatch.setattr(outreach_level, 'mark_active', mark)
    assert ap.evaluate_outreach_level(env.m, job, env.P, now=D2)['to'] == 2
    assert len([e for e in env.seen.events if '首聊额度从每天 5 个调到 10 个' in e]) == 1 and 'outreach_level_day' not in job
    assert ap.evaluate_outreach_level(env.m, job, env.P, now=D2 + 60) is None and job['outreach_level_day'] == '2026-12-03'
    assert env.level() == 2 and len([e for e in env.seen.events if '首聊额度' in e]) == 1 and env.db.get('outreach_level', 'liepin')['last_active_day'] == '2026-12-03'


async def test_level_bookkeeping_errors_never_stop_the_executor(liepin_runner, monkeypatch):
    # 修正轮 1（M2）：评定的记账（读事实、读写级别文档）出任何错都只记一条日志、跳过这一轮，不抛到执行器外面；平台风险提示和页面级错误不吞。
    from cloakup.sourcing_platform import PlatformRiskNotice, SourcingError
    env = liepin_runner;job = {'id': 'r1'};logs = []
    monkeypatch.setattr(ap, 'log', lambda category, **fields: logs.append((category, fields)))
    def boom(*a): raise KeyError('candidates')
    monkeypatch.setattr(ap, 'outreach_day_facts', boom)
    assert ap.evaluate_outreach_level(env.m, job, env.P, now=D2) is None and ap.evaluate_outreach_level(env.m, job, env.P, now=D2 + 60) is None
    assert logs == [('error', {'type': 'outreach_level_bookkeeping', 'platform': 'liepin', 'reason': 'KeyError'})]
    assert env.level() == 1 and 'outreach_level_day' not in job and not env.db.get('outreach_level', 'liepin').get('last_evaluated_day')
    for exc in (PlatformRiskNotice('操作过于频繁'), SourcingError('登录已失效')):
        def stop(*a, exc=exc): raise exc
        monkeypatch.setattr(ap, 'outreach_day_facts', stop)
        with pytest.raises(type(exc)): ap.evaluate_outreach_level(env.m, job, env.P, now=D2 + 120)


async def test_two_day_unknown_streak_at_level_one_emits_an_event(liepin_runner):
    # 修正轮 2（设计 6.3）：第 1 级连续两天回执不明：额度不再下调，但事件照写、待办照出（自动首聊就是从第 1 级开始的）。
    from cloakup import daily_report
    env = liepin_runner
    for at in (D1 + 60, D1 + 120, D2, D2 + 60): _add_first_contact(env, at, status='delivery_unknown')
    _add_first_contact(env, D2 + 120)
    assert ap.evaluate_outreach_level(env.m, {'id': 'r1'}, env.P, now=D2)['reason'] == 'delivery_unknown'
    assert ap.evaluate_outreach_level(env.m, {'id': 'r2'}, env.P, now=D3) == {'from': 1, 'to': 1, 'reason': 'delivery_unknown_two_days'}
    events = [e for e in env.seen.events if '首聊' in e and '额度' in e]
    assert events == ['猎聘首聊连续两天有多条回执不明，额度已是最低档（每天 5 个），未再下调；已生成待办，请核对']
    assert daily_report._classify({'kind': 'step', 'message': events[0]}) == ('outreach_level', 'kept_lowest')
    assert env.db.get('outreach_level', 'liepin')['demoted'] == {'day': '2026-12-03', 'from': 1, 'to': 1} and env.level() == 1


@pytest.mark.parametrize('auto', [False, True])
async def test_detail_tab_is_closed_when_the_contact_decision_is_held_12_02(liepin_env, monkeypatch, auto):
    # 12-02 15:43 猎聘：候选人通过初筛，但首聊决定因“缺少当前有效的任务计划”被挡下（initial_contact_decision 返回 None），
    # 这一批直接结束，候选人的简历详情标签页留在执行浏览器里（noVNC 里看到鼠标停在“立即沟通”上）。人工、自动阶段都要关掉详情页。
    from cloakup import decision_runtime
    env = liepin_env
    if auto:_auto(monkeypatch)
    async def held(*_a, **_k):return None
    monkeypatch.setattr(decision_runtime, 'initial_contact_decision', held)
    assert await env.contact() == 'blocked'
    assert env.seen.detail_closes == 1 and env.session._boss_recommend_detail is None and env.seen.claims == []


def test_reply_due_marks_unhandled_incoming_ahead_of_follow_ups_12_03():
    # 12-03 现场：BOSS 22 位候选人的最新来信没处理过（读过一次后不再是“新未读”），每轮预算都先花在追聊上。
    # 打开会话的顺序里，“有来信还没回”（与 decision_runtime 判断新来信同一口径）排在追聊等其他事之前。
    due = {'status': 'replied', 'inbox': [{'external_id': 'm1', 'text': '请问工作地点在哪？'}], 'handled_reply_id': None}
    handled = {**due, 'handled_reply_id': 'm1'}
    assert ap._reply_due(due) and not ap._reply_due(handled) and not ap._reply_due(None)
    assert not ap._reply_due({**due, 'status': 'do_not_contact'}) and not ap._reply_due({**due, 'alias_of': 'x'})
    assert not ap._reply_due({'status': 'waiting_reply', 'inbox': []})
    import inspect
    src = inspect.getsource(ap.sync_and_follow)
    # 12-10：未读一项改为“角标里有数字”优先（读不出时仍按行上的未读标记），来信待回仍紧随其后。
    assert "not fresh,not _reply_due(person,P.platform),not needs" in src and "row.get('unread',False)" in src


def test_unanswered_replies_are_revealed_from_the_virtual_list_12_03():
    # 12-03 现场：BOSS 21 位的来信没回，会话被后来的消息挤出沟通列表可视区；系统每轮只滚出简历申请、待核验、到期复核的会话，看不到它们。
    # 有来信没回、下一步要写回复的会话也滚出来，来信最早的先，每轮最多 REPLY_REVEAL_PER_ROUND 条；已处理、在暂缓、交给人的不滚。
    import time as _t
    def person(i, **kw):
        return {'id': f'p{i}', 'status': 'replied', 'outbox': [], 'conversation': {'chat_id': f'{i}-0', 'receiver': f'候选人{i}', 'job_title': '测试职位A'},
                'inbox': [{'external_id': f'm{i}', 'text': '请问工作地点在哪？', 'observed_at': _t.time() - 3600 * (10 - i)}], **kw}
    people = {f'p{i}': person(i) for i in range(7)}
    people['p0']['handled_reply_id'] = 'm0'
    people['p1']['decision_wait_until'] = _t.time() + 3600
    case = {'id': 'c', 'candidates': people, 'execution': {}}
    m = NS(cases=NS(load=lambda cid: case), account_execution=NS())
    _, _, reveal = ap.reveal_targets(m, {'id': 'job'}, case)
    assert reveal == ['2-0', '3-0', '4-0', '5-0', '6-0'][:ap.REPLY_REVEAL_PER_ROUND] and ap.REPLY_REVEAL_PER_ROUND == 5


def test_conversations_the_system_will_not_answer_are_not_scrolled_into_view_12_12():
    # 12-12 猎聘现场：一条 12-07 的来信（对方已明确不考虑、已转人工）每轮都被从列表里滚出来，一次 18 屏、当天 9 轮约 160 次页面操作，
    # 16:08 当天 750 次用完。12-08 起“有没有来信积压”已不算转人工、下一步是停止、有回执不明消息、已交接的会话，滚出来的口径没跟着改。
    # 两处用同一个口径（ap._reply_expected）：系统本来就不会回的不滚。
    import time as _t
    def person(i, **kw):
        return {'id': f'p{i}', 'status': 'replied', 'outbox': [], 'conversation': {'chat_id': f'{i}-0', 'receiver': f'候选人{i}', 'job_title': '测试职位A'},
                'inbox': [{'external_id': f'm{i}', 'text': '请问工作地点在哪？', 'observed_at': _t.time() - 3600 * (10 - i)}], **kw}
    people = {f'p{i}': person(i) for i in range(5)}
    people['p0']['manual_review'] = {'reason': 'card'}
    people['p1']['handoff'] = {'at': 1}
    people['p2']['outbox'] = [{'status': 'delivery_unknown', 'text': 'x'}]
    people['p3']['inbox'][-1]['text'] = '不考虑了，请不要再联系'
    case = {'id': 'c', 'candidates': people, 'execution': {}}
    assert ap.next_step(people['p3'])['action'] == 'stop'
    m = NS(cases=NS(load=lambda cid: case), account_execution=NS())
    _, _, reveal = ap.reveal_targets(m, {'id': 'job'}, case)
    assert reveal == ['4-0']
    assert ap._reply_backlog(m, ['c']) is True
    del people['p4']
    assert not ap._reply_backlog(m, ['c']) and ap.reveal_targets(m, {'id': 'job'}, case)[2] == []


def test_recovery_round_opens_only_the_conversations_it_must_verify_12_04():
    # 12-04 9:30 现场：Mac 夜里睡眠，执行浏览器断开，开窗后执行器出错重启；重启后的只读轮把 qe 岗位二十多个“新未读／列表摘要变化”会话逐个打开，
    # 9:38 本小时 80 次页面操作用完，10:00 又打开 25 个，一条没回。恢复／重启后的只读轮（recovery_pass）只打开要核验的：原会话核验、同意接收简历、资料或回执待核验；
    # 其余留到下一轮正常收件时打开（没打开的行列表摘要不更新，下一轮照旧按“列表摘要变化”打开）。只读接入的平台、平时的只读（岗位未开启自动）照旧。
    for reasons in (['新未读'], ['列表摘要变化', '来信待处理'], ['建立同步基线'], ['附件待归档'], ['追聊到期']):
        assert ap._read_only_skip(reasons, True, recovery=True), reasons
    for reasons in (['原会话核验', '新未读'], ['同意接收简历'], ['资料或回执待核验', '列表摘要变化']):
        assert not ap._read_only_skip(reasons, True, recovery=True), reasons
    assert not ap._read_only_skip(['新未读'], True, writes_enabled=False, recovery=True)
    assert not ap._read_only_skip(['新未读'], True) and not ap._read_only_skip(['新未读'], False, recovery=False)
    params = {'read_only': False}
    with ap.recovery_pass(params, True):
        assert params['read_only'] and params['recovery_round']
    assert params == {'read_only': False}
    with ap.recovery_pass(params, False):
        assert 'recovery_round' not in params
    import inspect
    assert "if _read_only_skip(reasons,job['params'].get('read_only'),P.writes_enabled,recovery=job['params'].get('recovery_round')):continue" in inspect.getsource(ap.sync_and_follow)


def test_recovery_round_does_not_scroll_out_replies_it_cannot_send_12_04():
    # 12-04 现场：重启后的只读轮不回复，却照样把有来信没回的会话从虚拟列表滚出来（每次 8 步滚动）。只读轮（重启第一轮、会话选择恢复轮）不为回复滚动。
    import time as _t
    p = {'id': 'p1', 'status': 'replied', 'outbox': [], 'conversation': {'chat_id': '1-0', 'receiver': '候选人1', 'job_title': '测试职位A'},
         'inbox': [{'external_id': 'm1', 'text': '请问工作地点在哪？', 'observed_at': _t.time() - 3600}]}
    case = {'id': 'c', 'candidates': {'p1': p}, 'execution': {}}
    m = NS(cases=NS(load=lambda cid: case), account_execution=NS())
    assert ap.reveal_targets(m, {'id': 'job'}, case)[2] == ['1-0']
    assert ap.reveal_targets(m, {'id': 'job', 'restart_readonly': ['c']}, case)[2] == []


def test_liepin_recovery_releases_chats_that_were_never_imported_12_04():
    # 12-04 现场：猎聘一条没建档的新会话（2198b4b1…）认不出岗位，已进了选中恢复（2/3），整个猎聘岗位只读、停首聊。
    # 这类会话改为当天跳过后，留下的待核验记录也释放：本机没有这个人，没有要发的消息。BOSS 不变。
    import time as _t
    def setup(platform):
        p = {'id': 'p1', 'status': 'waiting_reply', 'outbox': [], 'inbox': [], 'conversation': {'chat_id': 'known', 'receiver': '谌先生'}}
        case = {'id': 'c', 'platform': platform, 'candidates': {'p1': p}, 'execution': {}}
        job = {'id': 'job', 'selection_recovery': {'c': {'status': 'retrying', 'failures': ['ghost'], 'chat_attempts': {'ghost': 2}, 'attempts': 2, 'updated_at': _t.time()}}}
        return case, job
    case, job = setup('liepin')
    m = NS(cases=NS(load=lambda cid: case), account_execution=NS(members=lambda: []))
    assert ap.reveal_targets(m, job, case)[1] == set() and job['selection_recovery']['c']['status'] == 'recovered'
    # 12-10 15:00 现场：BOSS 新会话也改为只放下这一条后，14:16 留下的那条未建档会话的待核验记录还在（“待恢复会话仍未从当前列表核验”2/3），
    # 岗位继续停首聊、再失败一次就要生成待办。BOSS 只释放导入闸记过的会话；没记过的未建档失败照旧核验。
    import tempfile
    from pathlib import Path
    from cloakup import boss_chat
    from cloakup.storage import Database
    db = Database(Path(tempfile.mkdtemp())); m = NS(cases=NS(load=lambda cid: case, db=db), account_execution=NS(members=lambda: []))
    for platform in ('boss', None):
        case, job = setup(platform)
        assert ap.reveal_targets(m, job, case)[1] == {'ghost'}
    boss_chat.import_gate(db).note('ghost', '别的岗位')
    for platform in ('boss', None):
        case, job = setup(platform)
        assert ap.reveal_targets(m, job, case)[1] == set() and job['selection_recovery']['c']['status'] == 'recovered'


def test_read_only_round_opens_only_what_it_must_verify_12_03():
    # 12-03 16:00 现场：重启后的只读轮次把 39 个会话逐个点开（含要回复的来信），一轮耗掉 80 次页面操作、一条没回。
    # 可写平台的只读轮次不打开只为回复来信、追聊才要开的会话；同步历史、新未读、核验类照旧。只读接入的平台照旧读。
    assert ap._read_only_skip(['来信待处理'], True) and ap._read_only_skip(['来信待处理', '追聊到期'], True)
    assert not ap._read_only_skip(['新未读', '追聊到期'], True) and not ap._read_only_skip(['列表摘要变化'], True)
    assert not ap._read_only_skip(['来信待处理', '原会话核验'], True) and not ap._read_only_skip(['资料或回执待核验'], True)
    assert not ap._read_only_skip(['同意接收简历'], True) and not ap._read_only_skip(['来信待处理'], False)
    assert not ap._read_only_skip(['来信待处理'], True, writes_enabled=False)
    import inspect
    assert "if _read_only_skip(reasons,job['params'].get('read_only'),P.writes_enabled,recovery=" in inspect.getsource(ap.sync_and_follow)


def test_liepin_outreach_speeds_up_without_raising_any_cap_12_04():
    # 12-04 管理员“猎聘要尽快把招呼打完”（选了推荐的两处）：14:32 一批只抽到 1 个；15:06 一批看的人都不符必须项，等 30 分钟才再开批。
    # 每天额度 35 个以上的级别（猎聘 L4、L5）每批 2–3 个，不再抽到 1 个；猎聘本批都不合适时约 12 分钟（OUTREACH_BLOCKED_BACKOFF）后换一批再找。
    # 每小时、每天首聊上限、页面操作预算、批次间隔都不变；BOSS 不变。
    from cloakup import outreach_level
    liepin = outreach_level.LEVELS['liepin']
    assert [ap._batch_range(level) for level in liepin] == [(1, 3), (1, 3), (1, 3), (2, 3), (2, 3)]
    assert ap._batch_range(None) == (1, 3) and all(ap._batch_range(level) == (1, 3) for level in outreach_level.LEVELS['boss'])
    assert ap._screened_out_backoff('liepin') == ap.OUTREACH_BLOCKED_BACKOFF == 720 and ap._screened_out_backoff('boss') == 1800
    import inspect
    src = inspect.getsource(ap.run_account_executor)
    assert 'random.randint(*_batch_range(level))' in src and 'wait=_screened_out_backoff(P.platform)' in src


def _idle_person(**kw):
    base = {'id': 'p1', 'status': 'waiting_reply', 'history': [{'external_id': 'h1'}], 'outbox': [{'id': 'm1', 'status': 'sent'}], 'platform_actions': [{'kind': 'ask_resume', 'status': 'awaiting_verification'}],
            'followup_state': {'state': 'due', 'anchor': 'a1', 'attempts': 0}}
    return {**base, **kw}


def test_fruitless_opens_back_off_until_something_changes_12_08(monkeypatch):
    # 12-08 BOSS 现场：两个会话因“追聊到期”各被打开 13 次（每个收件轮一次，Harness 每次都选等待，一条没发）；
    # 一个已转人工的会话因“资料或回执待核验”（致谢发不出去）被打开 15 次。打开后什么都没变就按次数退避，状态变了重新来。
    from cloakup import autopilot as A
    monkeypatch.setattr(A, 'jitter', lambda v: v)
    p = _idle_person(); now = 1_000_000.0
    assert A.idle_open_filter(p, ['追聊到期'], now=now) == ['追聊到期']
    before = A.open_signature(p)
    assert A.note_open_outcome(p, before, ['追聊到期'], now=now) == 1 and p['idle_open']['next_at'] == now + 3600
    assert A.idle_open_filter(p, ['追聊到期', '资料或回执待核验'], now=now + 1200) == []
    assert A.idle_open_filter(p, ['追聊到期', '新未读', '列表摘要变化'], now=now + 1200) == ['新未读', '列表摘要变化']  # 候选人来消息照常打开
    assert A.idle_open_filter(p, ['资料或回执待核验'], now=now + 1200, keep=True) == ['资料或回执待核验']  # 回执复查有自己的退避，不受这里影响
    assert A.idle_open_filter(p, ['追聊到期'], now=now + 3601) == ['追聊到期']
    assert A.note_open_outcome(p, A.open_signature(p), ['追聊到期'], now=now + 3601) == 2 and p['idle_open']['next_at'] == now + 3601 + 14400
    assert A.note_open_outcome(p, A.open_signature(p), ['资料或回执待核验'], now=now + 20000) == 3 and p['idle_open']['next_at'] == now + 20000 + 86400
    assert A.note_open_outcome(p, A.open_signature(p), ['追聊到期'], now=now + 200000) == 4 and p['idle_open']['next_at'] == now + 200000 + 86400  # 封顶每天一次，7 天没沟通后由 contact_stale 收口
    # 状态变了（发出了消息）：退避解除，重新计。
    before = A.open_signature(p); p['outbox'].append({'id': 'm2', 'status': 'sent'})
    assert A.idle_open_filter(p, ['追聊到期'], now=now + 200001) == ['追聊到期']
    assert A.note_open_outcome(p, before, ['追聊到期'], now=now + 200001) == 0 and 'idle_open' not in p
    # 因别的原因（新未读等）打开且没变化：不计数。
    assert A.note_open_outcome(p, A.open_signature(p), ['新未读', '追聊到期'], now=now) == 0 and 'idle_open' not in p


def test_open_signature_tracks_only_business_state():
    from cloakup import autopilot as A
    p = _idle_person(); base = A.open_signature(p)
    p['harness_decision'] = {'id': 'x'}; p['decision_wait_until'] = 5; p['last_sync_at'] = 9; p['list_preview_hash'] = 'h'
    assert A.open_signature(p) == base
    for change in ({'status': 'resume_received'}, {'history': [{'external_id': 'h1'}, {'external_id': 'h2'}]}, {'platform_actions': [{'kind': 'ask_resume', 'status': 'obtained'}]},
                   {'followup_state': {'state': 'waiting', 'anchor': 'a2', 'attempts': 1}}, {'handoff': {'at': 1}}, {'resumes': ['r1']}):
        assert A.open_signature({**p, **change}) != base, change


def test_row_hash_ignores_the_time_label_12_08():
    # 12-08 猎聘：62 次只因“列表摘要变化”的打开集中在 9–10 点、没有未读——行文字里的时间隔天从“15:05”变成“昨天”或日期，摘要哈希跟着变。
    from cloakup import autopilot as A
    row = {'text': '候选人丙\n15:05\n[已读] 你好', 'time': '15:05', 'unread': False}
    assert A._row_hash(row) == A._row_hash({**row, 'text': '候选人丙\n昨天\n[已读] 你好', 'time': '昨天'}) == A._row_hash({**row, 'text': '候选人丙\n12-07\n[已读] 你好', 'time': '12-07'})
    assert A._row_hash(row) == A._row_hash({'text': '候选人丙\n前天\n[已读] 你好', 'unread': False}) == A._row_hash({'text': '候选人丙\n12月07日\n[已读] 你好', 'unread': False})
    assert A._row_hash(row) != A._row_hash({**row, 'text': '候选人丙\n15:05\n[已读] 好的'}) and A._row_hash(row) != A._row_hash({**row, 'unread': True})
    # 旧算法存下的哈希：内容没变时认得出，不因换算法把所有会话打开一遍（12-04 现场：二十多个会话逐个打开、预算用完）。
    assert A._row_hash_v1(row) != A._row_hash(row) and A.row_unchanged(A._row_hash_v1(row), row) and A.row_unchanged(A._row_hash(row), row)
    assert not A.row_unchanged(A._row_hash_v1(row), {**row, 'unread': True}) and not A.row_unchanged('', row)


async def test_liepin_greeting_rotates_and_a_missing_alternate_is_switched_off_12_09(liepin_env, monkeypatch):
    # 12-09 管理员：猎聘招呼语轮换（12-08 日报：同一句招呼语当天 5 次首聊里用了 4 次）。每位候选人在主句和备用句里稳定地选一句；
    # 选中的备用句在开聊弹窗里找不到全等且唯一的一条：这次不发、停用这一句并生成待办，岗位不放下，继续用其余句子首聊。
    from cloakup import daily_report, job_sourcing, liepin_contact
    from cloakup.attention import AttentionStore
    env = liepin_env;_auto(monkeypatch)
    case = env.case();case['job_sourcing'][job_sourcing.ALTERNATES] = ['备用一句', '备用二句'];env.store.save(case)
    assert {ap.pick_greeting(env.case(), f'c{i}') for i in range(60)} == {GREETING, '备用一句', '备用二句'}
    assert ap.pick_greeting(env.case(), 'c1') == ap.pick_greeting(env.case(), 'c1')
    assert ap.pick_greeting({**env.case(), 'platform': 'boss'}, 'c1') == GREETING   # BOSS 的招呼语由平台发出，不轮换
    monkeypatch.setattr(ap, 'stable_fraction', lambda *key: 0.5)   # 三句里取中间一句；停用后两句里取后一句
    env.seen.fail[('contact_once', 'res0000')] = liepin_contact.ContactSetupMismatch('greeting')
    job = env_job()
    assert await ap.first_contact(env.m, job, env.session, env.case()) == 'contacted'
    texts = {p['profile'].get('geek_id'): (m['text'], m['status']) for p, m in _first_contacts(env)}
    assert texts['res0000'] == ('备用一句', 'stale') and texts['res0001'][0] == '备用二句' and texts['res0001'][1] not in ('stale', 'delivery_unknown')
    case = env.case()
    assert case[job_sourcing.UNAVAILABLE] == ['备用一句'] and 'first_contact_hold' not in case and not job.get('outreach_exhausted')
    [event] = [e for e in env.seen.events if '备用招呼语' in e]
    assert '备用一句' not in event and daily_report._classify({'kind': 'step', 'message': event}) == ('contact_setup', 'manual')
    s = AttentionStore(env.db)
    [todo] = [t for t in s.reconcile([], [env.case()]) if t['kind'] == 'liepin_greeting_alternate']
    assert todo['status'] == 'pending' and '备用一句' in todo['detail'] and '测试职位A' in todo['detail']
    case = env.case();case.pop(job_sourcing.UNAVAILABLE);env.store.save(case)
    assert [t['status'] for t in s.reconcile([], [env.case()]) if t['kind'] == 'liepin_greeting_alternate'] == ['resolved']


def test_unread_probe_summarises_marker_classes_without_row_content_12_09():
    # 12-09 日报：BOSS 80 次打开里 71 次带“新未读”，其中 39 次其间没有新来信。未读标记按“行里任何带 badge／unread／red-dot 类名的可见元素”判定，
    # 可能把别的角标当成未读，但要真实页面的数据才能定论：每轮记一条诊断，只有计数和命中元素的类名｜标签｜文字长度，不含行文字、称呼、会话标识。
    from cloakup import boss_chat
    probe = ap.unread_probe({'rows': 4, 'unread': 3, 'classes': {'badge-count|span|1': 2, 'source-badge|i|0': 1}})
    assert probe == {'rows': 4, 'unread': 3, 'classes': {'badge-count|span|1': 2, 'source-badge|i|0': 1}}
    assert ap.unread_probe({'rows': 5, 'unread': 0, 'classes': {}}) is None and ap.unread_probe(None) is None
    assert len(ap.unread_probe({'rows': 9, 'unread': 9, 'classes': {f'c{i}|span|1': i + 1 for i in range(8)}})['classes']) == 5
    # 页面脚本只取计数、类名、标签和文字长度，不取行文字。
    js = boss_chat.UNREAD_PROBE_JS
    assert 'innerText||\'\').trim().length' in js and 'chat_id' not in js and 'receiver' not in js and '@@' not in js


def test_counted_unread_is_only_a_set_of_rows_and_never_logged_12_10():
    # 12-10：带未读数字的行只用来排序；诊断日志（unread_probe）里不出现会话标识。
    from cloakup import boss_chat
    assert ap.counted_unread({'counted': ['1-0', '2-0', 7, None]}) == frozenset({'1-0', '2-0'})
    assert ap.counted_unread({'rows': 3}) is None and ap.counted_unread(None) is None and ap.counted_unread({'counted': []}) == frozenset()
    assert 'counted' not in ap.unread_probe({'rows': 2, 'unread': 2, 'classes': {'badge|span|1': 1}, 'counted': ['1-0']})
    assert "getAttribute('data-id')" in boss_chat.UNREAD_PROBE_JS and 'counted' in boss_chat.UNREAD_PROBE_JS


def test_own_send_row_skips_reopening_for_our_own_last_message_12_11():
    # 12-11 猎聘现场：追聊过的约 30 个会话十几到四十分钟后又因“列表摘要变化”各打开一次，行上显示的是我方刚发的那条。
    import cloakup.autopilot as A
    text = '您好，想再确认一下您是否愿意了解这个机会'
    p = {'list_preview_at': 100.0, 'inbox': [{'observed_at': 50}], 'outbox': [{'status': 'sent', 'sent_at': 150.0, 'text': text}]}
    row = {'chat_id': 'x', 'text': '候选人\n您好，想再确认一下您是否…\n[已送达]'}
    assert A.own_send_row(p, row, ['列表摘要变化'])
    assert A.own_send_row(p, row, ['列表摘要变化', '新未读'], frozenset())            # BOSS 空角标：没有数字
    assert not A.own_send_row(p, row, ['列表摘要变化', '新未读'], frozenset({'x'}))   # 角标有数字：真有来信
    assert not A.own_send_row(p, row, ['列表摘要变化', '新未读'])                     # 读不出角标：照常打开
    assert not A.own_send_row(p, row, ['列表摘要变化', '来信待处理'])
    assert not A.own_send_row(p, {'chat_id': 'x', 'text': '好的，我考虑一下'}, ['列表摘要变化'])  # 行上是别的话
    assert not A.own_send_row({**p, 'inbox': [{'observed_at': 160}]}, row, ['列表摘要变化'])    # 之后有来信
    assert not A.own_send_row({**p, 'list_preview_at': 200.0}, row, ['列表摘要变化'])           # 消息早于读列表：是别的变化（如已读）
    assert not A.own_send_row({k: v for k, v in p.items() if k != 'list_preview_at'}, row, ['列表摘要变化'])  # 旧记录没有时刻


def test_dispatch_holds_a_nudge_when_the_account_chase_pace_says_no_12_11(monkeypatch):
    # 12-11 猎聘现场：一分钟一条追聊。发送前再查一次账号级节奏，不允许就不发、不占位。
    import asyncio
    import cloakup.autopilot as A
    import cloakup.followup as F
    monkeypatch.setattr(F, 'evaluate', lambda case, person, now=None, platform='boss': {'due': True, 'anchor': 'initial', 'attempts': 0, 'variants': ['remind_resume']})
    monkeypatch.setattr(A, 'chase_pace_now', lambda store, platform, now=None: {'allowed': False, 'why': 'gap', 'next_at': 1.0})
    rendered = []
    monkeypatch.setattr(F, 'render', lambda *a: rendered.append(a) or ('x', None))
    logs = []
    monkeypatch.setattr('cloakup.logbook.log', lambda *a, **k: logs.append(k))
    monkeypatch.setattr(A, 'adapter_of', lambda session: type('P', (), {'environment_id': None})())
    monkeypatch.setattr(A, '_env_kw', lambda env: {})
    monkeypatch.setattr('cloakup.decision_runtime.reply_target', lambda c, platform: None)
    monkeypatch.setattr('cloakup.decision_runtime.effective_answer', lambda case, c: {'action': 'none'})
    case = {'id': 'k', 'platform': 'liepin', 'execution': {}, 'autonomy': {'max_messages_per_candidate_day': 6}}
    cand = {'id': 'c', 'inbox': [], 'outbox': [], 'status': 'waiting_reply'}
    manager = type('M', (), {'cases': object()})()
    step = {'action': 'send', 'intent': 'follow_up', 'nudge': True, 'nudge_variant': 'remind_resume', 'labels': []}
    asyncio.run(A.dispatch_reply(manager, {}, object(), case, cand, {}, step))
    assert not rendered and cand['outbox'] == [] and logs[-1]['type'] == 'nudge_paced' and logs[-1]['reason'] == 'gap'


def test_chase_pace_now_reads_jobs_only_when_the_platform_is_limited_12_11(monkeypatch):
    import cloakup.autopilot as A
    import cloakup.followup as F
    class Store:
        calls = 0
        def list(self):
            Store.calls += 1
            return []
    monkeypatch.setattr(F, 'CHASE_LIMITS', None)
    assert A.chase_pace_now(Store(), 'liepin')['allowed'] and Store.calls == 0
    monkeypatch.setattr(F, 'CHASE_LIMITS', {'liepin': (4, 20)})
    assert A.chase_pace_now(Store(), 'liepin')['allowed'] and Store.calls == 1


def test_handed_over_first_contact_is_never_confirmed_against_the_new_chat_12_12():
    # 12-12 账号交接：同一个人在旧账号有回执不明的系统首聊（handed_over），现在在新账号有了会话。旧记录不能在新会话里被核实送达，
    # 也不能让新会话被判成“系统发起”；记录原样不动。
    old = {'id': 'old', 'intent': 'first_contact', 'status': 'delivery_unknown', 'approval_actor': 'automation', 'text': '您好，想聊聊这个机会', 'claimed_at': 1000.0, 'handed_over': True}
    person = {'id': 'p', 'outbox': [copy.deepcopy(old)], 'account_handover': {'at': 2000.0, 'id': 'h1'}, 'conversation': {'chat_id': 'new-1', 'receiver': '王某'}, 'profile': {}}
    case = {'id': 'c' * 32, 'platform': 'boss', 'job': {'label': 'J'}, 'candidates': {'p': person}}
    snapshot = {'first_direction': 'out', 'messages': [{'direction': 'out', 'text': old['text'], 'status': 'read', 'external_id': 'x1'}]}
    confirmed = []
    store = NS(save=lambda c: None, confirm_delivery=lambda *a: confirmed.append(a))
    ap.reconcile_delivery(store, case, person, snapshot, person['conversation'])
    assert confirmed == [] and person['outbox'][0] == old
    assert not ap._automated_first_contact(person['outbox'][0], ('delivery_unknown',))
    assert ap.conversation_origin(case, person, snapshot) == 'admin_manual'
    # 不带标记的同一条记录照旧会被核实（对照）。
    fresh = {**copy.deepcopy(old)}; fresh.pop('handed_over'); person['outbox'] = [fresh]
    ap.reconcile_delivery(store, case, person, snapshot, person['conversation'])
    assert len(confirmed) == 1


async def test_auto_phase_not_submitted_releases_claim_and_cools_the_candidate_issue42_12_20(liepin_env, monkeypatch):
    # 12-20 issue #42：开聊弹窗里没能完成选择、没点“立即开聊”（liepin_contact.NotSubmitted）：一定没发出。释放占位，不记回执不明，
    # 不生成“送达未确认”待办；这一位冷却一段时间，结束本批（下一批再试，不连着打开下一位）。
    from cloakup import daily_report, liepin_contact
    from cloakup.action_gateway import ActionLedger
    from cloakup.attention import AttentionStore
    from cloakup.liepin_search import _item
    env = liepin_env;_auto(monkeypatch)
    env.seen.fail[('contact_once', 'res0000')] = liepin_contact.NotSubmitted(_item('猎聘页面目标不唯一或不在（contact.job_option），未点击'))
    job = env_job()
    assert await ap.first_contact(env.m, job, env.session, env.case()) == 'blocked'
    [(person, msg)] = _first_contacts(env)
    assert msg['status'] == 'stale' and msg['abort_reason'] == 'contact_not_submitted' and person['status'] == 'profile_collected'
    assert ActionLedger(env.db).get(msg['operation_id'])['state'] == 'failed' and person['decision_wait_until'] > time.time()
    assert not any(a['kind'] == 'delivery_unknown' for a in env.store.audit_entries(env.case())) and ap.daily_attempts(env.store, 'first_contact', platform='liepin') == 0
    assert 'first_contact_hold' not in env.case() and not job.get('outreach_exhausted')
    assert env.seen.detail_closes == 1 and env.session._boss_recommend_detail is None
    [event] = [e for e in env.seen.events if '没有发出消息' in e]
    assert daily_report._classify({'kind': 'step', 'message': event}) == ('contact_not_submitted', 'retry')
    assert not [t for t in AttentionStore(env.db).reconcile([], [env.case()]) if t['kind'] in ('delivery_unconfirmed', 'liepin_contact_setup')]


async def test_fixed_contact_setup_releases_the_job_the_same_day_12_16(liepin_env, monkeypatch):
    # issue #13 第 2 项：弹窗对不上当天放下岗位，名单只记在运行里；管理员改好后岗位记录已去掉，旧运行仍整天不首聊，只有停止再启动才恢复。
    from cloakup import liepin_contact
    env = liepin_env;_auto(monkeypatch);env.seen.fail[('contact_once', 'res0000')] = liepin_contact.ContactSetupMismatch('job')
    job = env_job();day = ap.day_key()
    assert await ap.first_contact(env.m, job, env.session, env.case()) == 'blocked'
    assert ap._release_setup_parked(env.m, job, day, [env.case_id, 'x']) == [env.case_id, 'x']  # 还没改好：照旧放下
    case = env.case();case.pop('first_contact_hold');env.store.save(case)
    assert ap._release_setup_parked(env.m, job, day, [env.case_id, 'x']) == ['x'] and job['outreach_exhausted'] == {day: ['x']}  # 别的原因让出的岗位不动
    assert ap._release_setup_parked(env.m, job, day, [env.case_id]) == [env.case_id]  # 只解除一次


def test_question_waiting_for_the_admin_is_not_reopened_against_the_current_understanding_12_23():
    # 12-23 BOSS 现场（高端猎聘交付达人 候选人 25 问远程怎么安排）：静态匹配在 JD 里找到“远程”就算能答，每轮把已处理的问题重新打开；
    # Harness 看过同一份资料判断缺具体说明、转管理员。两天里来回 19 次，每次只等约 5 分钟，之后一直算“来信没回”，新开聊停了约 100 分钟。
    # 同一份资料下以当前有效的对话理解为准；资料（FAQ、事实）变了，理解过期，照旧重新打开。
    import time as _t
    from cloakup.conversation_semantics import fingerprint
    q = {'external_id': 'q', 'text': '薪资结构是什么？', 'observed_at': _t.time() - 3600}
    person = {'id': 'p', 'status': 'waiting_reply', 'inbox': [q], 'conversation': {'chat_id': '1-0', 'receiver': '候选人'}, 'pending_question_id': 'q', 'handled_reply_id': 'q',
              'outbox': [{'status': 'sent', 'approval_actor': 'automation', 'decision': {'reply_id': 'q', 'reason': '需顾问核实'}, 'receipt': {'message_id': 'o'}}]}
    case = {'id': 'c', 'config_revision': 1, 'candidates': {'p': person}, 'execution': {}, 'job': {'label': '测试职位A', 'revision': 1},
            'confirmed_facts': [], 'faq': [{'question': q['text'], 'answer': '底薪加提成', 'variants': [], 'enabled': True}]}
    store = NS(load=lambda cid: case, save=lambda c: None, audit=lambda *a, **k: None)
    snap = {'messages': [{'external_id': 'q', 'direction': 'in', 'text': q['text']}, {'external_id': 'o', 'direction': 'out', 'text': '我确认后回复您'}]}
    assert ap.can_revisit_question(case, person)  # 没有理解结果时照旧按静态匹配
    person['conversation_semantics'] = {'state_key': fingerprint(case, person), 'answer': {'action': 'defer'}}
    assert not ap.can_revisit_question(case, person)
    ap.revisit_question(store, case, person, snap)
    assert person['handled_reply_id'] == 'q' and not ap._reply_backlog(NS(cases=store), ['c'])
    person['conversation_semantics']['answer']['action'] = 'answer'
    assert ap.can_revisit_question(case, person)
    person['conversation_semantics']['answer']['action'] = 'defer'
    case['faq'][0]['answer'] = '底薪加提成，按月结算'  # 管理员补了答案：理解过期
    assert ap.can_revisit_question(case, person)


def _ready_manager(case, db):
    events = []
    m = NS(db=db, cases=NS(load=lambda cid: case), account_execution=NS(can_send=lambda cid, **_: True, db=db), persist=lambda job: None, event=lambda job, kind, message: events.append(message))
    return m, events


def test_job_without_saved_facts_is_not_picked_for_outreach_12_27():
    # 12-27 猎聘现场：两个岗位从建任务起就没保存脱敏岗位事实，照样搜索、打开 2 份资料，到最后一步才被挡下，没有待办。
    case = {'id': 'a', 'job': {'label': '岗位甲'}, 'candidates': {}, 'autonomy': {'enabled': True}, 'execution': {'new_contacts': True}, 'config_revision': 7, 'anonymous_job': None, 'confirmed_facts': []}
    m, events = _ready_manager(case, FakeDb());job = {}
    for _ in range(3):assert ap._outreach_ready(m, job, 'a', set(), {}) is False
    assert len(events) == 1 and ap.FACTS_MISSING in events[0] and '岗位甲' in events[0]  # 同一次缺失只提示一次
    case.update(anonymous_job={'role': '顾问', 'requirements': ['沟通能力好']})
    assert ap._outreach_ready(m, job, 'a', set(), {}) is True
    case['anonymous_job'] = None                      # 补上之后又被清空（JD 更新）：再提示一次
    assert ap._outreach_ready(m, job, 'a', set(), {}) is False and len(events) == 2


def test_job_without_saved_facts_gives_its_share_to_the_other_jobs_12_27():
    # 12-27 复核：缺事实要等管理员处理，不像隔离、话术核验那样很快解除；还留着它的份额，别的岗位当天只能用到自己那一份。
    day = day_key();facts = {'role': '顾问', 'requirements': ['沟通能力好']}
    on = {'platform': 'liepin', 'job': {'label': '岗位'}, 'autonomy': {'enabled': True}, 'execution': {}, 'config_revision': 7}
    a = _case('a', 0, **on, anonymous_job=None);b = _case('b', 2, **on, anonymous_job=facts)  # 第 1 级每天 5 次
    b['candidates']['p']['outbox'] *= 2                                                      # b 已 4 次，超过自己的份额
    m = _manager(FakeDb(), [a, b]);member = {'id': 't', 'case_ids': ['a', 'b']}
    m.cases.load = lambda cid: {'a': a, 'b': b}[cid];m.account_execution = NS(can_send=lambda cid, **_: True, db=m.db);m.persist = lambda job: None;m.event = lambda *_: None
    job = {};ready = lambda cid: ap._outreach_ready(m, job, cid, set(), {}, 'liepin:default')
    pick = lambda: ap._pick_outreach_case(m, member, ready, [], day, 'liepin', yielding=lambda: job.get('facts_missing_noted') or [])
    assert pick() == 'b'
    a['anonymous_job'] = facts;assert pick() == 'a'                                          # 补上之后照常按份额
    a['autonomy']['enabled'] = False;assert pick() is None                                   # 暂时不能开聊的岗位仍留着份额


def test_only_current_missing_facts_yield_not_stale_notices():
    case={'id':'a','job':{'label':'岗位甲'},'candidates':{},'autonomy':{'enabled':True},'execution':{},
          'anonymous_job':{'role':'顾问','requirements':['  ']}}
    m,events=_ready_manager(case,FakeDb());job={};current=set()
    assert not ap._outreach_ready(m,job,'a',set(),{},missing_now=current)
    assert current=={'a'} and len(events)==1
    case['anonymous_job']['requirements']=['沟通能力好']
    current=set()
    assert not ap._outreach_ready(m,job,'a',{'a'},{},missing_now=current)
    assert not current
    assert ap._outreach_ready(m,job,'a',set(),{},missing_now=current)
    assert not current and not job['facts_missing_noted']
