"""12-01 3a 设计 5.3：会话来源闸门。猎聘只接手候选人发起（最早一条是对方发来）和系统发起（本机有自动化首聊发送记录）的会话；
管理员手动发起的会话不回复、不追聊、不索要、不初筛，之后列表上再出现也不再打开；读不出来源就什么都不写、稍后再试。BOSS 不变。
页面层用替身（适配 origin_gate=True、writes_enabled=True；真猎聘适配在任务 7 之前仍只读）。"""
import dataclasses
from types import SimpleNamespace

import pytest

from cloakup import autopilot as ap, decision_runtime, liepin_chat, resume_archive, sourcing_platform as sp
from cloakup.sourcing import CaseStore


class _Chat:
    """猎聘沟通页替身：一轮返回 rows；打开会话返回 snapshots[chat_id]（可被用例改）；记下打开、取消选中的次数。"""
    def __init__(self, rows, snapshots, importable=liepin_chat.importable, release=True):
        self.rows, self.snapshots, self.importable = rows, snapshots, importable
        self.opened, self.inspected, self.released = [], [], []
        if release: self.release_selection = self._release
    RECOVERY_GUARD_JS = ''
    def _selection_page(self, session): return None
    async def _bound_read(self, page, js): return {}
    async def open_menu(self, session): return [dict(r) for r in self.rows]
    async def include_chat_rows(self, session, rows, reveal): return rows
    def daily_reload_gate(self, db): return None
    async def inspect_row(self, session, row, job_title):
        self.inspected.append(row['chat_id'])
        return {'chat_id': row['chat_id'], 'receiver': '对方' + row['chat_id'], 'job_title': job_title, 'header': ''}
    async def open_conversation(self, session, **binding):
        self.opened.append(binding['chat_id'])
        return {'valid': True, 'chat_id': binding['chat_id'], 'receiver': binding.get('receiver'), 'job_title': binding.get('job_title'), 'fingerprint': 'f', 'coverage': '当前加载', **self.snapshots[binding['chat_id']]}
    async def _release(self, session): self.released.append(1); return True


def _msg(i, direction, text='你好'):
    return {'external_id': f'm{i}', 'direction': direction, 'text': text, 'status': 'delivered' if direction == 'out' else 'received', 'card': False}


@pytest.fixture
def world(tmp_path, monkeypatch, liepin_adapter):
    w = SimpleNamespace(conversations=[], events=[])
    async def noop(*a, **k): pass
    async def run_conversation(manager, job, session, case_id, candidate_id, snap): w.conversations.append(candidate_id)
    monkeypatch.setattr(resume_archive, 'capture', noop); monkeypatch.setattr(decision_runtime, 'run_conversation', run_conversation)
    w.store = CaseStore(tmp_path)
    w.manager = SimpleNamespace(cases=w.store, checkpoint=noop, event=lambda job, kind, message: w.events.append(message))
    def install(chat, platform='liepin'):
        base = liepin_adapter if platform == 'liepin' else sp.adapter_for('boss')
        changes = {'writes_enabled': True, 'origin_gate': True} if platform == 'liepin' else {}
        monkeypatch.setitem(sp._ADAPTERS, platform, dataclasses.replace(base, chat=chat, **changes))
    w.install = install
    def case(url='https://h.liepin.com/job/showlistpage', label='测试岗位'):
        c = w.store.create(url, label); w.store.set_autonomy(w.store.load(c['id']), True, source='test'); return w.store.load(c['id'])
    w.case = case
    async def round_(case_id, platform='liepin'):
        return await ap.sync_and_follow(w.manager, {'id': 'run', 'params': {}}, SimpleNamespace(platform=platform), w.store.load(case_id))
    w.round = round_
    return w


def _person(store, case_id, chat_id):
    case = store.load(case_id)
    return next(p for p in case['candidates'].values() if (p.get('conversation') or {}).get('chat_id') == chat_id)


def _audits(store, case_id, kind):
    return [a for a in store.audit_entries(case_id) if a['kind'] == kind]


async def test_candidate_started_chat_is_taken_over(world):
    # 12-01 3a 设计 5.3：最早一条是候选人发来的 → candidate，接手（进入决策），处理完取消选中。
    case = world.case()
    chat = _Chat([{'chat_id': 'g1', 'text': '你好', 'unread': True, 'new_greeting': True}], {'g1': {'messages': [_msg(1, 'in')], 'first_direction': 'in'}})
    world.install(chat)
    await world.round(case['id'])
    person = _person(world.store, case['id'], 'g1')
    assert person['conversation_origin'] == 'candidate' and world.conversations == [person['id']]
    assert chat.released == [1]


async def test_selection_is_released_once_per_round_not_per_conversation_12_09(world):
    # 12-09 检视，猎聘 12-08 现场：每处理完一个会话都点“新招呼 → 全部”，一天 135 次、约 270 次点击，占当天 707 次页面操作近四成，
    # 当天页面操作 16:06 用完。下一个会话马上要打开，选中的本来就要换：一轮处理几个会话都只在最后取消选中一次。
    case = world.case()
    rows = [{'chat_id': f'g{i}', 'text': '你好', 'unread': True, 'new_greeting': True} for i in range(3)]
    chat = _Chat(rows, {f'g{i}': {'messages': [_msg(i, 'in')], 'first_direction': 'in'} for i in range(3)})
    world.install(chat)
    await world.round(case['id'])
    assert chat.opened == ['g0', 'g1', 'g2'] and len(world.conversations) == 3 and chat.released == [1]


async def test_admin_started_chat_stays_untouched_after_candidate_replies(world):
    # 12-01 3a Review Focus 1，现场：12-01 周先生会话——管理员手动打的招呼，候选人后来回了消息；最早一条仍是我方、本机没有系统发送记录。
    # → admin_manual：不回复（不进决策），计入日报事件；下一轮列表上再出现（摘要已变）也不再打开。
    case = world.case()
    rows = [{'chat_id': 'g2', 'text': '在吗', 'unread': True, 'new_greeting': True}]
    chat = _Chat(rows, {'g2': {'messages': [_msg(1, 'out', '您好，看到您的简历'), _msg(2, 'in', '在的')], 'first_direction': 'out'}})
    world.install(chat)
    await world.round(case['id'])
    person = _person(world.store, case['id'], 'g2')
    assert person['conversation_origin'] == 'admin_manual' and world.conversations == []
    assert any(ap.ADMIN_MANUAL_SKIPPED in e for e in world.events)
    from cloakup import daily_report as dr
    assert dr._classify({'kind': 'step', 'message': next(e for e in world.events if ap.ADMIN_MANUAL_SKIPPED in e)}) == ('conversation_origin', 'admin_manual')
    assert chat.opened == ['g2'] and chat.released == [1]
    chat.rows = [{**rows[0], 'text': '又来一条'}]
    await world.round(case['id'])
    assert chat.opened == ['g2'] and world.conversations == []
    assert _person(world.store, case['id'], 'g2')['conversation_origin'] == 'admin_manual'


async def test_system_started_chat_is_taken_over(world):
    # 12-01 3a 设计 5.3：最早一条是我方、本机 outbox 有自动化首聊已发送 → system，接手。
    case = world.case()
    person = world.store.add_candidate(case, 'liepin-res:s1', 'https://h.liepin.com/im/showmsgnewpage', {'summary': '资料'})
    person['conversation'] = {'chat_id': 's1', 'receiver': '对方s1', 'job_title': '测试岗位'}
    person['outbox'] = [{'id': 'o1', 'intent': 'first_contact', 'status': 'sent', 'approval_actor': 'automation', 'text': '您好', 'sent_at': 1}]
    world.store.save(case)
    chat = _Chat([{'chat_id': 's1', 'text': '谢谢', 'unread': True, 'new_greeting': False}], {'s1': {'messages': [_msg(1, 'out', '您好'), _msg(2, 'in', '谢谢')], 'first_direction': 'out'}})
    world.install(chat)
    await world.round(case['id'])
    person = _person(world.store, case['id'], 's1')
    assert person['conversation_origin'] == 'system' and world.conversations == [person['id']]


async def test_admin_manual_origin_is_never_changed(world):
    # 12-01 3a 设计 5.3：来源一经判定不改；已判 admin_manual 的候选人即使之后本机有自动化发送记录也不接手。
    case = world.case()
    person = world.store.add_candidate(case, 'liepin-res:a1', 'https://h.liepin.com/im/showmsgnewpage', {'summary': '资料'})
    person['conversation'] = {'chat_id': 'a1', 'receiver': '对方a1', 'job_title': '测试岗位'}; person['conversation_origin'] = 'admin_manual'
    world.store.save(case)
    chat = _Chat([{'chat_id': 'a1', 'text': '你好', 'unread': True, 'new_greeting': True}], {'a1': {'messages': [_msg(1, 'in')], 'first_direction': 'in'}})
    world.install(chat)
    await world.round(case['id'])
    assert chat.opened == [] and world.conversations == [] and _person(world.store, case['id'], 'a1')['conversation_origin'] == 'admin_manual'


async def test_unknown_origin_writes_nothing_and_retries_later(world):
    # 12-01 3a 设计 5.3：读不出（first_direction 为空）→ 不写来源、不进决策，审计 conversation_origin_unknown，按放下的会话处理；
    # 没到退避时间不再打开；到时间复核时读出来源才解除放下，下一轮照常接手。
    case = world.case()
    chat = _Chat([{'chat_id': 'u1', 'text': '你好', 'unread': True, 'new_greeting': True}], {'u1': {'messages': [], 'first_direction': None}})
    world.install(chat)
    await world.round(case['id'])
    person = _person(world.store, case['id'], 'u1')
    assert 'conversation_origin' not in person and world.conversations == []
    assert _audits(world.store, case['id'], 'conversation_origin_unknown') and chat.released == [1]
    assert world.store.load(case['id'])['deferred_chat_ids'] == ['u1']
    await world.round(case['id'])
    assert chat.opened == ['u1']
    chat.snapshots['u1'] = {'messages': [_msg(1, 'in')], 'first_direction': 'in'}
    fresh = world.store.load(case['id']); fresh['deferred_chat_next_at']['u1'] = 0; world.store.save(fresh)
    await world.round(case['id'])
    assert chat.opened == ['u1', 'u1'] and _person(world.store, case['id'], 'u1')['conversation_origin'] == 'candidate'
    assert 'u1' not in world.store.load(case['id'])['deferred_chat_ids'] and chat.released == [1, 1]
    await world.round(case['id'])
    assert world.conversations == [person['id']]


async def test_unknown_origin_follows_deferred_backoff_and_stops(world, monkeypatch):
    # 12-01 3a 审阅修复 1：一直读不出来源时按放下会话的退避（DEFERRED_RECHECK_STEPS）重查，满 DEFERRED_RECHECK_LIMIT 次停止定时重查；
    # 没有新的计数器，不会因为列表摘要以外的原因无止境地重开（每次打开都会让对方看到已读却等不到回复）。
    import time
    monkeypatch.setattr(ap, 'jitter', lambda seconds: seconds)
    case = world.case()
    chat = _Chat([{'chat_id': 'u2', 'text': '你好', 'unread': True, 'new_greeting': True}], {'u2': {'messages': [], 'first_direction': None}})
    world.install(chat)
    await world.round(case['id'])
    fresh = world.store.load(case['id'])
    assert fresh['deferred_chat_next_at']['u2'] - time.time() == pytest.approx(ap.DEFERRED_RECHECK_STEPS[0], abs=5)
    for attempt in range(1, ap.DEFERRED_RECHECK_LIMIT + 3):
        fresh = world.store.load(case['id']); fresh['deferred_chat_next_at']['u2'] = 0; world.store.save(fresh)
        await world.round(case['id'])
        fresh = world.store.load(case['id']); failures = min(attempt, ap.DEFERRED_RECHECK_LIMIT)
        assert fresh['deferred_chat_failures']['u2'] == failures
        if attempt <= ap.DEFERRED_RECHECK_LIMIT:
            step = ap.DEFERRED_RECHECK_STEPS[min(failures, len(ap.DEFERRED_RECHECK_STEPS) - 1)]
            assert fresh['deferred_chat_next_at']['u2'] - time.time() == pytest.approx(step, abs=5)
    assert len(chat.opened) == 1 + ap.DEFERRED_RECHECK_LIMIT and world.conversations == []
    assert 'conversation_origin' not in _person(world.store, case['id'], 'u2')
    assert _audits(world.store, case['id'], 'deferred_chat_recheck_stopped') and not hasattr(ap, 'ORIGIN_UNKNOWN_RETRIES')


def _system_case(world, status, *, bound=True, chat_id='s2'):
    case = world.case()
    person = world.store.add_candidate(case, 'liepin-res:' + chat_id, 'https://h.liepin.com/im/showmsgnewpage', {'summary': '资料', 'platform_label': '对方' + chat_id})
    if bound: person['conversation'] = {'chat_id': chat_id, 'receiver': '对方' + chat_id, 'job_title': '测试岗位'}
    person['outbox'] = [{'id': 'o1', 'intent': 'first_contact', 'status': status, 'approval_actor': 'automation', 'text': '您好，想和您聊聊', 'sent_at': 1}]
    world.store.save(case)
    return world.store.load(case['id']), person


async def test_unknown_or_sending_first_contact_counts_as_system(world):
    # 12-01 3a 审阅修复 2：本机自动化首聊回执不明或发送中也算系统发起（outbox 没有 delivered 状态）。
    for status in ('delivery_unknown', 'sending'):
        case, person = _system_case(world, status)
        chat = _Chat([{'chat_id': 's2', 'text': '谢谢', 'unread': True}], {'s2': {'messages': [_msg(1, 'out', '您好，想和您聊聊'), _msg(2, 'in', '谢谢')], 'first_direction': 'out'}})
        world.install(chat)
        await world.round(case['id'])
        assert _person(world.store, case['id'], 's2')['conversation_origin'] == 'system', status


async def test_unreconciled_first_contact_is_reconciled_before_origin(world, monkeypatch):
    # 12-01 3a 审阅修复 2：另一份还没绑定会话的记录有回执不明的自动首聊、可能就是这条会话：先只读核对回执再判来源。
    # 核对上了 → system；核对不上 → 不写来源（按放下的会话稍后再判），不判成管理员手动发起。
    # 导入时（列表行身份、没有会话头部履历）对不上那份记录，打开后带上头部才可能对得上：与收件流程里 reconcile_delivery 的候选同一条件。
    monkeypatch.setattr(ap, 'professional_identity_matches', lambda profile, identity: identity.get('header') == '头部履历')
    for text, expected in (('您好，想和您聊聊', 'system'), ('管理员自己写的话', None)):
        case, pending = _system_case(world, 'delivery_unknown', bound=False, chat_id='p1')
        chat = _Chat([{'chat_id': 'n1', 'text': '谢谢', 'unread': True, 'new_greeting': True}], {'n1': {'messages': [_msg(1, 'out', text), _msg(2, 'in', '谢谢')], 'first_direction': 'out', 'header': '头部履历'}})
        world.install(chat)
        await world.round(case['id'])
        person = _person(world.store, case['id'], 'n1')
        assert person.get('conversation_origin') == expected, text
        draft = world.store.candidate(world.store.load(case['id']), pending['id'])['outbox'][0]
        if expected:
            assert draft['status'] == 'sent' and draft['receipt']['conversation']['chat_id'] == 'n1'
        else:
            assert draft['status'] == 'delivery_unknown' and 'n1' in world.store.load(case['id'])['deferred_chat_ids']
            assert not any(ap.ADMIN_MANUAL_SKIPPED in e for e in world.events)


async def test_import_uses_platform_importable(world):
    # 12-01 3a 设计 5.3：猎聘只从“新招呼”标签导入（行上 new_greeting=False 不导入，不打开）；BOSS 照旧按岗位名导入。
    case = world.case()
    chat = _Chat([{'chat_id': 'x1', 'text': '测试岗位 你好', 'unread': True, 'new_greeting': False}], {'x1': {'messages': [_msg(1, 'in')], 'first_direction': 'in'}})
    world.install(chat)
    await world.round(case['id'])
    assert chat.inspected == [] and chat.opened == [] and not world.store.load(case['id'])['candidates']
    from cloakup import boss_chat
    boss = world.case('https://www.zhipin.com/web/chat/job/edit?encryptId=o1', '招聘顾问')
    bchat = _Chat([{'chat_id': 'b1', 'text': '别的岗位', 'unread': True}, {'chat_id': 'b2', 'text': '招聘顾问 你好', 'unread': True}],
                  {'b2': {'messages': [_msg(1, 'in')]}}, importable=boss_chat.importable, release=False)
    world.install(bchat, 'boss')
    await world.round(boss['id'], 'boss')
    assert bchat.inspected == ['b2'] and bchat.opened == ['b2']


async def test_origin_gate_off_keeps_boss_behaviour(world):
    # 12-01 3a 设计 5.3：只对猎聘开启；BOSS 不写 conversation_origin，最早一条是我方也照常进入决策，也不调取消选中。
    from cloakup import boss_chat
    boss = world.case('https://www.zhipin.com/web/chat/job/edit?encryptId=o2', '招聘顾问')
    bchat = _Chat([{'chat_id': 'b3', 'text': '招聘顾问 你好', 'unread': True}], {'b3': {'messages': [_msg(1, 'out'), _msg(2, 'in')], 'first_direction': 'out'}},
                  importable=boss_chat.importable, release=False)
    world.install(bchat, 'boss')
    await world.round(boss['id'], 'boss')
    person = _person(world.store, boss['id'], 'b3')
    assert 'conversation_origin' not in person and world.conversations == [person['id']]
    assert not _audits(world.store, boss['id'], 'conversation_origin')


def test_owed_question_uses_the_case_platform(monkeypatch):
    # 12-01 3a 任务 1 审阅遗留：restore_owed_answer 判断欠答问题时按岗位所属平台取回复对象。
    seen = []
    real = decision_runtime.reply_target
    monkeypatch.setattr(decision_runtime, 'reply_target', lambda person, platform='boss': seen.append(platform) or real(person, platform))
    decision_runtime.restore_owed_answer(None, {'platform': 'liepin'}, {'inbox': [], 'outbox': []})
    assert seen == ['liepin']


class _JobHeaderChat(_Chat):
    """12-01 3a 终审 I1：点开后会话头部显示的沟通职位按 headers[chat_id] 给；与期望岗位不同就像真 inspect_row 一样以 header_identity_unverified 放下。"""
    import_mismatch = staticmethod(liepin_chat.import_mismatch)
    import_gate = staticmethod(liepin_chat.import_gate)
    def __init__(self, rows, snapshots, headers):
        super().__init__(rows, snapshots); self.headers = headers; self.looks = []
    async def inspect_row(self, session, row, job_title):
        self.looks.append((row['chat_id'], job_title))
        shown = self.headers[row['chat_id']]
        if shown != job_title:
            error = liepin_chat.ChatSelectionUnavailable('历史会话的收件人或岗位尚未核实，未发送', stage='verify_identity', reason='header_identity_unverified')
            probe = {'reason_code': 'header_identity_unverified', 'evidence': {'header_jobs': [shown], 'job_matched': False, 'name_matched': True}}
            error.diagnostics['identity_evidence'] = probe; liepin_chat._note_header_jobs(error, probe['evidence'])
            raise error
        return await super().inspect_row(session, row, job_title)


async def test_greeting_for_another_or_unbound_job_is_not_churned(world):
    # 12-01 3a 终审 I1：“新招呼”行上没有沟通职位，每个猎聘岗位都会把任何新招呼当成可导入；对不上岗位要点开后才看得出，以前按身份未核实放下
    # → 交给选中恢复 → 之后每轮、每个岗位都再点开（标已读）。现在：点开后头部只有一个沟通职位且姓名对得上、只是不是本岗位 → 记“今天这条会话是 X 岗位的”，
    # 不抛、不进选中恢复；今天其他岗位不再为它点开（未绑定岗位的会话今天只看一次），本岗位的那条由对应岗位照常接手。
    a, b = world.case(label='岗位A'), world.case(label='岗位B')
    rows = [{'chat_id': 'b1', 'text': '你好', 'unread': True, 'new_greeting': True}, {'chat_id': 'u1', 'text': '你好', 'unread': True, 'new_greeting': True}]
    chat = _JobHeaderChat(rows, {'b1': {'messages': [_msg(1, 'in')], 'first_direction': 'in'}}, {'b1': '岗位B', 'u1': '未绑定岗位'})
    world.install(chat)
    for _ in range(2):  # 两轮执行器：每轮按岗位 A、B 的顺序各同步一次
        await world.round(a['id']); await world.round(b['id'])
    assert not [p for p in world.store.load(a['id'])['candidates'].values()]  # 岗位 A 没有导入任何会话
    assert _person(world.store, b['id'], 'b1')['conversation_origin'] == 'candidate'
    assert chat.looks.count(('b1', '岗位A')) == 1 and chat.looks.count(('b1', '岗位B')) == 1  # A 只看过一次（看了才知道是 B 的），之后不再为 A 点开
    assert [look for look in chat.looks if look[0] == 'u1'] == [('u1', '岗位A')]  # 未绑定岗位的会话今天只点开一次
    assert len(chat.released) >= 2  # 看过不是本岗位的会话后取消选中


class _NoJobHeaderChat(_JobHeaderChat):
    """12-04：点开后头部读不出沟通职位（header_jobs 为空）的会话。"""
    async def inspect_row(self, session, row, job_title):
        self.looks.append((row['chat_id'], job_title))
        if self.headers[row['chat_id']] is None:
            error = liepin_chat.ChatSelectionUnavailable('历史会话的收件人或岗位尚未核实，未发送', stage='verify_identity', reason='header_identity_unverified')
            error.diagnostics['identity_evidence'] = {'reason_code': 'header_identity_unverified', 'evidence': {'header_jobs': [], 'job_matched': False, 'name_matched': True}}
            raise error
        return await _Chat.inspect_row(self, session, row, job_title)


async def test_new_chat_without_a_readable_job_is_skipped_for_today_12_04(world):
    # 12-04 10:52、13:31 现场：猎聘沟通列表里一条本机没有建档的新会话（2198b4b1…），点开后头部姓名对得上、却读不出沟通职位，
    # 按身份未核实交给选中恢复 → 整个猎聘岗位只读（不回复、不首聊）等核验 3 次，放下后还要再停 2 小时首聊。
    # 现在：还没建档的会话点开后认不出岗位，记“今天看过、认不出”，不抛、不进选中恢复，今天不再为它点开，其余会话照常处理。
    case = world.case(label='岗位A')
    rows = [{'chat_id': 'n1', 'text': '你好', 'unread': True, 'new_greeting': True}, {'chat_id': 'g1', 'text': '你好', 'unread': True, 'new_greeting': True}]
    chat = _NoJobHeaderChat(rows, {'g1': {'messages': [_msg(1, 'in')], 'first_direction': 'in'}}, {'n1': None, 'g1': '岗位A'})
    world.install(chat)
    for _ in range(2):await world.round(case['id'])
    assert [look for look in chat.looks if look[0] == 'n1'] == [('n1', '岗位A')]
    assert _person(world.store, case['id'], 'g1')['conversation_origin'] == 'candidate'
    assert not [p for p in world.store.load(case['id'])['candidates'].values() if p.get('conversation', {}).get('chat_id') == 'n1']


async def test_pending_admin_resume_request_does_not_reopen_for_follow_ups(world, monkeypatch):
    # 12-01 3a 终审 I2a：等管理员在猎聘点“索要简历”期间（admin_pending）追聊一并暂缓（裁定），但列表循环仍按 followup.evaluate 算“追聊到期”，
    # 每轮都打开会话（点开 + 两次取消选中）却什么都不做；过期又只在 run_conversation 里才算。现在：等管理员期间不因追聊到期打开；
    # 列表循环里按 liepin_requests.reconcile 当场核对（过期、管理员确认），解除后追聊照常。
    from cloakup import followup
    case = world.case()
    chat = _Chat([{'chat_id': 'g1', 'text': '你好', 'unread': False, 'new_greeting': True}], {'g1': {'messages': [_msg(1, 'in')], 'first_direction': 'in'}})
    world.install(chat)
    await world.round(case['id'])
    fresh = world.store.load(case['id']); person = _person(world.store, case['id'], 'g1')
    fresh['candidates'][person['id']].update(handled_reply_id='m1', platform_actions=[{'id': 'a1', 'kind': 'ask_resume', 'status': 'admin_pending', 'at': __import__('time').time() - 60}])
    world.store.save(fresh)
    monkeypatch.setattr(followup, 'evaluate', lambda case, person, now=None, platform='boss': {'state': 'due', 'due': True})
    opened = len(chat.opened)
    await world.round(case['id'])
    visits = [a for a in _audits(world.store, case['id'], 'conversation_visit') if '追聊到期' in (a['details'].get('triggers') or [])]
    assert len(chat.opened) == opened and not visits
    # 过了 7 天没人处理：列表循环当场记为过期（不必等打开会话），之后追聊照常到期打开。
    fresh = world.store.load(case['id']); fresh['candidates'][person['id']]['platform_actions'][0]['at'] -= 8 * 86400; world.store.save(fresh)
    await world.round(case['id'])
    assert _person(world.store, case['id'], 'g1')['platform_actions'][0]['status'] == 'expired'
    assert len(chat.opened) == opened + 1


# ---- 12-02 第 3b 批 Task 6（设计 4.1 第 12 步、4.2、4.3；控制方 12-02 裁定）：系统（或管理员按系统记录代点）发起的会话落在“我发起的”里。
# 预筛通过的行才打开；打开后沟通职位、最早一条我方消息与招呼语原文全等、时间、称呼第一个字都成立且只对得上一条记录才接手；管理员自己发起的会话仍不接手。 ----
import time

GREETING = '您好，看到您的经历想聊聊'


class _TabChat(_Chat):
    """另记下每轮是否被要求读“我发起的”标签。"""
    def __init__(self, *a, **k): super().__init__(*a, **k); self.asked = []
    async def open_menu(self, session, initiated=False): self.asked.append(initiated); return [dict(r) for r in self.rows]


def _pending(world, case, pid='res1', label='对**', status='admin_pending', at=None, **extra):
    """一条还没在会话里对上的首聊记录：admin_pending（人工阶段交给管理员代点）、delivery_unknown、或已提交（sent，回执里没有会话）。替身的收件人称呼是“对方<会话>”。"""
    at = time.time() - 600 if at is None else at
    person = world.store.add_candidate(case, 'liepin-res:' + pid, 'https://h.liepin.com/search/getConditionItem', {'summary': '资料', 'platform_label': label, 'display_name': '候选人 ' + pid})
    stamp = {'admin_pending_at': at} if status == 'admin_pending' else {'claimed_at': at, 'approval_actor': 'automation'}
    person['outbox'] = [{'id': 'fc-' + pid, 'intent': 'first_contact', 'status': status, 'text': GREETING, 'created_at': at, **stamp, **extra}]
    if status != 'admin_pending': person['status'] = 'delivery_unknown' if status == 'delivery_unknown' else 'waiting_reply'
    world.store.save(case)
    return person['id']


def _shown_now():
    """12-02 终审 C1：时间读不出不再放过，替身的行时间和消息时间默认写当下的时分（上海时间），与真页面一样能读出。"""
    from datetime import datetime
    from cloakup.liepin_contact import TZ
    return datetime.fromtimestamp(time.time(), TZ).strftime('%H:%M')


def _row(chat_id, **extra):
    return {'chat_id': chat_id, 'text': '您好', 'receiver': '对方' + chat_id, 'unread': False, 'new_greeting': False, 'initiated': True, 'time': _shown_now(), **extra}


def _started(text=GREETING, *more, **extra):
    return {'messages': [_msg(1, 'out', text), *more], 'first_direction': 'out', 'first_time': _shown_now(), **extra}


def _record(world, case_id, pid):
    person = world.store.load(case_id)['candidates']['liepin-res:' + pid]
    return person, person['outbox'][0]


async def test_admin_on_behalf_contact_is_taken_over(world):
    # 设计 4.3：管理员按系统记录代点后，系统在“我发起的”里对上（首条我方消息＝记录的招呼语）→ 记录转 sent、approval_actor=admin_on_behalf，
    # 会话绑到那条记录的候选人上、按系统发起接手；不另建一份“从沟通菜单读取”的档案。复核修复：接手在本轮末尾（所有预筛通过的行都核对完）才定，下一轮起进入决策。
    case = world.case(); pid = _pending(world, case)
    chat = _TabChat([_row('i1')], {'i1': _started(GREETING, _msg(2, 'in', '可以聊聊'))}); world.install(chat)
    await world.round(case['id'])
    person, msg = _record(world, case['id'], 'res1')
    assert chat.asked == [True] and chat.inspected == ['i1']
    assert msg['status'] == 'sent' and msg['approval_actor'] == 'admin_on_behalf' and abs(msg['sent_at'] - time.time()) < 65  # 消息时间只到分钟
    assert msg['receipt']['conversation'] == {'chat_id': 'i1', 'receiver': '对方i1', 'job_title': '测试岗位'} and msg['receipt']['message_id'] == 'm1' and msg['receipt']['reconciled'] is True
    assert person['conversation']['chat_id'] == 'i1' and person['conversation_origin'] == 'system' and person['status'] != 'profile_collected'
    assert world.conversations == [] and len(world.store.load(case['id'])['candidates']) == 1 and ap._automated_first_contact(msg) and not world.store.load(case['id']).get('first_contact_matches')
    assert [a['details'].get('chat_id') for a in _audits(world.store, case['id'], 'first_contact_admin_matched')] == ['i1']
    [event] = [e for e in world.events if ap.FIRST_CONTACT_MATCHED in e]
    from cloakup import daily_report as dr
    assert '候选人 res1' in event and '对方' not in event and dr._classify({'kind': 'step', 'message': event}) == ('first_contact_admin', 'matched')
    # 之后没有未对上的记录：不再读“我发起的”，这条会话照常按已绑定的会话处理。
    await world.round(case['id'])
    assert chat.asked == [True, False] and world.conversations == [pid] and chat.inspected == ['i1']
    chat.rows = [_row('i1', text='新消息', unread=True)]
    await world.round(case['id'])
    assert chat.asked == [True, False, False] and world.conversations == [pid, pid]


async def test_admin_changed_greeting_is_not_taken_over(world, monkeypatch):
    # 12-02 Review Focus 4：管理员代点时换了招呼语（首条我方消息与记录不等）→ 不接手、不回复，记录仍是 admin_pending（7 天后照常作废）；
    # 日志只带标识和条件名，不带称呼和消息文字；这条会话核对过就按 3a 规则判为管理员手动发起，之后不再打开。
    from cloakup import logbook
    logs = []; monkeypatch.setattr(logbook, 'log', lambda level, **kw: logs.append((level, kw)))
    case = world.case(); _pending(world, case)
    chat = _TabChat([_row('i2')], {'i2': _started('管理员自己写的话', _msg(2, 'in', '可以聊聊'))}); world.install(chat)
    await world.round(case['id'])
    person, msg = _record(world, case['id'], 'res1')
    assert msg['status'] == 'admin_pending' and 'approval_actor' not in msg and not person.get('conversation') and world.conversations == []
    [(level, entry)] = [(lv, kw) for lv, kw in logs if kw.get('type') == 'first_contact_mismatch']
    assert level == 'event' and entry == {'type': 'first_contact_mismatch', 'case_id': case['id'], 'chat_id': 'i2', 'actor': 'executor', 'reason': 'greeting'}
    fresh = world.store.load(case['id'])
    assert fresh['first_contact_checked'] == {'i2': ['fc-res1']} and _person(world.store, case['id'], 'i2')['conversation_origin'] == 'admin_manual'
    [audit] = _audits(world.store, case['id'], 'first_contact_checked')
    assert audit['details']['condition'] == 'greeting' and '管理员自己写的话' not in str(audit) and '对方' not in str(audit)
    await world.round(case['id'])
    assert chat.opened.count('i2') == 1 and chat.inspected == ['i2'] and world.conversations == []  # 只在第一轮为核对打开过一次


@pytest.mark.parametrize('status', ['delivery_unknown', 'sent'])
async def test_system_first_contact_receipt_confirmed_from_initiated_tab(world, status):
    # 设计 4.1 第 12 步：系统发出的首聊（回执不明，或详情页按钮已变、回执只有第一步）在“我发起的”里对上 → 记 sent 与会话回执，会话按系统发起接手。
    case = world.case(); SENT = time.time() - 590
    pid = _pending(world, case, status=status, **({'receipt': {'evidence': '按钮变为继续沟通', 'delivery_status': 'submitted'}, 'sent_at': SENT} if status == 'sent' else {}))
    chat = _TabChat([_row('i3')], {'i3': _started()}); world.install(chat)
    await world.round(case['id'])
    person, msg = _record(world, case['id'], 'res1')
    assert msg['status'] == 'sent' and msg['approval_actor'] == 'automation' and msg['receipt']['conversation']['chat_id'] == 'i3' and msg['receipt']['delivery_status'] == 'delivered'
    assert msg['receipt']['message_id'] == 'm1' and person['conversation_origin'] == 'system' and person['status'] == 'waiting_reply' and world.conversations == []
    await world.round(case['id']);assert world.conversations == [pid]
    assert _audits(world.store, case['id'], 'delivery_verified') and (status != 'sent' or msg['sent_at'] == SENT)


async def test_admin_manual_chat_still_not_taken_over(world):
    # 3a 行为不变（控制方裁定第 5 条）：管理员自己发起的会话即使出现在“我发起的”里也不接手。称呼第一个字对不上任何记录的行根本不打开；
    # 对得上但消息不是招呼语的，打开核对一次后判为管理员手动发起：不回复，之后不再打开；首聊记录保持原状。
    case = world.case(); _pending(world, case)
    rows = [_row('m1', receiver='李先生', unread=True), _row('m2', unread=True)]
    chat = _TabChat(rows, {'m1': _started('别的话', _msg(2, 'in', '在的')), 'm2': _started('管理员写的另一段话', _msg(2, 'in', '在的'))}); world.install(chat)
    for _ in range(3): await world.round(case['id'])
    assert chat.inspected == ['m2'] and 'm1' not in chat.opened and world.conversations == []
    assert _person(world.store, case['id'], 'm2')['conversation_origin'] == 'admin_manual' and _record(world, case['id'], 'res1')[1]['status'] == 'admin_pending'
    assert any(ap.ADMIN_MANUAL_SKIPPED in e for e in world.events) and not any(ap.FIRST_CONTACT_MATCHED in e for e in world.events)
    # 没有首聊记录时“我发起的”里的行一条都不标、不打开（不要求读这个标签）。
    other = world.case(label='另一个岗位'); world.install(chat2 := _TabChat([_row('m3', unread=True)], {'m3': _started()}))
    case_two = world.store.load(case['id']); case_two['candidates']['liepin-res:res1']['outbox'][0]['status'] = 'expired'; world.store.save(case_two)
    await world.round(other['id'])
    assert chat2.asked == [False] and chat2.inspected == [] and chat2.opened == []


async def test_two_matching_records_are_ambiguous_and_not_taken_over(world, monkeypatch):
    # 裁定第 3 条：同一岗位两条同姓、同招呼语的未对上记录，一条会话 → 分不清是哪一条，不接手，两条记录保持原状，写 first_contact_ambiguous。
    from cloakup import logbook
    logs = []; monkeypatch.setattr(logbook, 'log', lambda level, **kw: logs.append((level, kw)))
    case = world.case(); _pending(world, case, 'res1'); _pending(world, world.store.load(case['id']), 'res2')
    chat = _TabChat([_row('a1')], {'a1': _started()}); world.install(chat)
    await world.round(case['id']); await world.round(case['id'])
    assert [_record(world, case['id'], p)[1]['status'] for p in ('res1', 'res2')] == ['admin_pending'] * 2 and world.conversations == []
    assert [kw for lv, kw in logs if kw.get('type') == 'first_contact_ambiguous'] == [{'type': 'first_contact_ambiguous', 'case_id': case['id'], 'chat_id': 'a1', 'actor': 'executor', 'reason': 'ambiguous'}]
    assert world.store.load(case['id'])['first_contact_checked'] == {'a1': ['fc-res1', 'fc-res2']} and chat.inspected == ['a1']


async def test_first_message_older_than_the_record_is_a_mismatch(world):
    # 裁定第 3 条：会话最早一条我方消息的时间早于记录（昨天发的，记录是十分钟前交出的）→ 不是这条记录。
    # 12-02 终审 C1：时间读不出来不再按其余条件对上：按消息没加载出来一样本轮放下、下轮再看；时间提示出来后照常对上。
    case = world.case(); _pending(world, case)
    chat = _TabChat([_row('t1')], {'t1': _started(first_time='昨天 10:00')}); world.install(chat)
    await world.round(case['id'])
    assert _record(world, case['id'], 'res1')[1]['status'] == 'admin_pending' and _audits(world.store, case['id'], 'first_contact_checked')[0]['details']['condition'] == 'time'
    chat.rows = [_row('t1'), _row('t2')]; chat.snapshots['t2'] = _started(first_time='看不懂的时间')
    await world.round(case['id'])
    assert _record(world, case['id'], 'res1')[1]['status'] == 'admin_pending' and world.store.load(case['id'])['first_contact_unreadable'] == {'t2': 1}
    chat.snapshots['t2'] = _started()
    await world.round(case['id'])
    person, msg = _record(world, case['id'], 'res1')
    assert msg['status'] == 'sent' and person['conversation']['chat_id'] == 't2' and chat.inspected == ['t1', 't2', 't2']


async def test_unloaded_messages_are_retried_a_few_rounds_then_set_aside(world):
    # 打开了但消息没加载出来：没法核对，本轮放下、不导入；连续 FIRST_CONTACT_UNREADABLE_LIMIT 轮都这样就按没对上记下，不再为这些记录打开它。
    case = world.case(); _pending(world, case)
    chat = _TabChat([_row('u9')], {'u9': {'messages': [], 'first_direction': None}}); world.install(chat)
    for attempt in range(1, ap.FIRST_CONTACT_UNREADABLE_LIMIT):
        await world.round(case['id'])
        fresh = world.store.load(case['id'])
        assert fresh['first_contact_unreadable'] == {'u9': attempt} and len(fresh['candidates']) == 1 and len(chat.released) == attempt
    chat.snapshots['u9'] = _started()
    await world.round(case['id'])
    assert _record(world, case['id'], 'res1')[1]['status'] == 'sent' and not world.store.load(case['id']).get('first_contact_unreadable')
    other = world.case(label='岗位二'); _pending(world, other, 'res7')
    chat = _TabChat([_row('u8')], {'u8': {'messages': [], 'first_direction': None}}); world.install(chat)
    for _ in range(ap.FIRST_CONTACT_UNREADABLE_LIMIT + 2): await world.round(other['id'])
    fresh = world.store.load(other['id'])
    assert fresh['first_contact_checked'] == {'u8': ['fc-res7']} and _record(world, other['id'], 'res7')[1]['status'] == 'admin_pending' and world.conversations.count('liepin-chat:u8') == 0


def test_origin_stays_undecided_while_an_unchecked_record_could_match(world):
    # 派工说明：还有没与这条会话核对过、称呼第一个字对得上的未对上首聊记录时不把会话定成 admin_manual；核对过、记录作废或不是猎聘岗位时照 3a 规则。
    case = world.case(); _pending(world, case)
    case = world.store.load(case['id'])
    person = {'id': 'x', 'conversation': {'chat_id': 'q1', 'receiver': '对方q1', 'job_title': '测试岗位'}, 'outbox': []}
    snap = {'first_direction': 'out', 'messages': [_msg(1, 'out', '别的话')]}
    assert ap.conversation_origin(case, person, snap) is None
    assert ap.conversation_origin(case, {**person, 'conversation': {**person['conversation'], 'receiver': '李先生'}}, snap) == 'admin_manual'
    assert ap.conversation_origin({**case, 'first_contact_checked': {'q1': ['fc-res1']}}, person, snap) == 'admin_manual'
    assert ap.conversation_origin({**case, 'platform': 'boss'}, person, snap) == 'admin_manual'
    assert ap.conversation_origin(case, person, {**snap, 'first_direction': 'in'}) == 'candidate'


# ---- 12-02 Task 6 复核修复（控制方裁定）：一条记录要等本轮所有预筛通过的行都核对完才决定接不接手；只因在“我发起的”里才被打开的行永远不会按候选人发起接手。 ----
async def test_two_conversations_matching_one_record_are_both_refused(world, monkeypatch):
    # 复核 Important 1：一条等管理员代点的记录，两条同姓、首条消息都等于招呼语的“我发起的”会话（平台招呼语对同岗位的手动开聊是同一段话）。
    # 不能谁排在前面就归谁：两条都核对完再决定，对上不止一条 → 两条都记 first_contact_ambiguous、都不接手、都不回复，记录保持原状。
    from cloakup import logbook
    logs = []; monkeypatch.setattr(logbook, 'log', lambda level, **kw: logs.append((level, kw)))
    case = world.case(); _pending(world, case)
    chat = _TabChat([_row('z1'), _row('z2')], {'z1': _started(), 'z2': _started(GREETING, _msg(2, 'in', '可以'))}); world.install(chat)
    await world.round(case['id'])
    assert chat.inspected == ['z1', 'z2'] and world.conversations == []
    person, msg = _record(world, case['id'], 'res1')
    assert msg['status'] == 'admin_pending' and not person.get('conversation')
    assert sorted(kw['chat_id'] for _lv, kw in logs if kw.get('type') == 'first_contact_ambiguous') == ['z1', 'z2']
    fresh = world.store.load(case['id'])
    assert fresh['first_contact_checked'] == {'z1': ['fc-res1'], 'z2': ['fc-res1']} and not fresh.get('first_contact_matches')
    assert [_person(world.store, case['id'], c)['conversation_origin'] for c in ('z1', 'z2')] == ['admin_manual'] * 2
    for _ in range(2): await world.round(case['id'])
    assert chat.inspected == ['z1', 'z2'] and world.conversations == [] and _record(world, case['id'], 'res1')[1]['status'] == 'admin_pending'


@pytest.mark.parametrize('order', [('y1', 'y2'), ('y2', 'y1')])
async def test_takeover_waits_until_every_flagged_row_is_checked(world, order):
    # 复核 Important 1：同姓两条会话，只有一条的首条消息是招呼语 → 两条都核对完（不论先后）才接手对上的那一条；接手发生在本轮末尾，下一轮起照常处理。
    case = world.case(); pid = _pending(world, case)
    chat = _TabChat([_row(c) for c in order], {'y1': _started(), 'y2': _started('别的话')}); world.install(chat)
    await world.round(case['id'])
    person, msg = _record(world, case['id'], 'res1')
    assert sorted(chat.inspected) == ['y1', 'y2'] and msg['status'] == 'sent' and msg['approval_actor'] == 'admin_on_behalf' and person['conversation']['chat_id'] == 'y1'
    assert _person(world.store, case['id'], 'y2')['conversation_origin'] == 'admin_manual' and world.conversations == []
    await world.round(case['id'])
    assert world.conversations == [pid] and sorted(chat.inspected) == ['y1', 'y2']


async def test_no_takeover_while_another_flagged_row_has_no_result(world):
    # 控制方裁定：本轮有一条预筛通过的行还没核对出结果（这里是消息没加载出来）→ 这条记录本轮不接手；已核对的保留结果，等那一行有了结果再决定。
    case = world.case(); pid = _pending(world, case)
    chat = _TabChat([_row('w1'), _row('w2')], {'w1': _started(), 'w2': {'messages': [], 'first_direction': None}}); world.install(chat)
    await world.round(case['id'])
    fresh = world.store.load(case['id'])
    assert _record(world, case['id'], 'res1')[1]['status'] == 'admin_pending' and list(fresh['first_contact_matches']['fc-res1']) == ['w1'] and world.conversations == []
    assert chat.inspected == ['w1', 'w2']
    # 下一轮：已有结果的 w1 不再打开；w2 加载出来、也等于招呼语 → 两条都对上，分不清，都不接手。
    chat.snapshots['w2'] = _started()
    await world.round(case['id'])
    assert chat.inspected == ['w1', 'w2', 'w2'] and _record(world, case['id'], 'res1')[1]['status'] == 'admin_pending' and world.conversations == []
    assert world.store.load(case['id'])['first_contact_checked'] == {'w1': ['fc-res1'], 'w2': ['fc-res1']}
    # 另一个岗位：没结果的那一行后来核对为没对上 → 这时才接手先前对上的那一条。
    other = world.case(label='岗位二'); pid = _pending(world, other, 'res5')
    chat = _TabChat([_row('v1'), _row('v2')], {'v1': _started(), 'v2': {'messages': [], 'first_direction': None}}); world.install(chat)
    await world.round(other['id'])
    assert _record(world, other['id'], 'res5')[1]['status'] == 'admin_pending'
    chat.snapshots['v2'] = _started('别的话')
    await world.round(other['id'])
    person, msg = _record(world, other['id'], 'res5')
    assert msg['status'] == 'sent' and person['conversation']['chat_id'] == 'v1' and chat.inspected == ['v1', 'v2', 'v2']


async def test_later_matching_row_is_not_taken_over_after_the_record_was_reconciled(world):
    # 控制方裁定：记录已在一条会话里对上之后，后来才出现的另一条同样对得上的会话不接手（没有未对上的记录时根本不打开；有另一条同姓记录时判分不清）。
    case = world.case(); pid = _pending(world, case)
    chat = _TabChat([_row('k1')], {'k1': _started()}); world.install(chat)
    await world.round(case['id'])
    assert _record(world, case['id'], 'res1')[0]['conversation']['chat_id'] == 'k1'
    chat.rows = [_row('k1'), _row('k2')]; chat.snapshots['k2'] = _started(GREETING, _msg(2, 'in', '可以'))
    await world.round(case['id'])
    assert chat.inspected == ['k1'] and 'k2' not in chat.opened and world.conversations == [pid]
    _pending(world, world.store.load(case['id']), 'res2')
    await world.round(case['id'])
    assert chat.inspected == ['k1', 'k2'] and _record(world, case['id'], 'res2')[1]['status'] == 'admin_pending' and _record(world, case['id'], 'res1')[0]['conversation']['chat_id'] == 'k1'
    assert _person(world.store, case['id'], 'k2')['conversation_origin'] == 'admin_manual' and 'liepin-chat:k2' not in world.conversations


@pytest.mark.parametrize('extra', [{}, {'new_greeting': True}])
async def test_initiated_row_never_becomes_a_candidate_chat(world, extra):
    # 复核 Important 2：“我发起的”里的会话按定义是我方发起的；已加载的最早一条是对方发来（历史没加载全）时核对为没对上，
    # 但绝不能按“候选人发起”接手、回复。同时出现在“新招呼”里（不应发生）也按“我发起的”处理。
    case = world.case(); _pending(world, case)
    chat = _TabChat([_row('n9', unread=True, **extra)], {'n9': {'messages': [_msg(1, 'in', '你好'), _msg(2, 'out', GREETING)], 'first_direction': 'in', 'first_time': ''}}); world.install(chat)
    for _ in range(3): await world.round(case['id'])
    assert world.conversations == [] and chat.inspected == ['n9']
    assert _person(world.store, case['id'], 'n9')['conversation_origin'] == 'admin_manual' and _record(world, case['id'], 'res1')[1]['status'] == 'admin_pending'
    assert _audits(world.store, case['id'], 'first_contact_checked')[0]['details']['condition'] == 'first_message'


async def test_first_message_still_sending_is_retried_not_refused(world):
    # 复核 Minor 3：最早一条我方消息还在发送中不是永久的“没对上”：按消息没加载出来处理，下一轮再看。
    case = world.case(); _pending(world, case)
    sending = {**_msg(1, 'out', GREETING), 'status': 'sending'}
    chat = _TabChat([_row('s9')], {'s9': {'messages': [sending], 'first_direction': 'out', 'first_time': ''}}); world.install(chat)
    await world.round(case['id'])
    fresh = world.store.load(case['id'])
    assert fresh['first_contact_unreadable'] == {'s9': 1} and not fresh.get('first_contact_checked') and _record(world, case['id'], 'res1')[1]['status'] == 'admin_pending'
    chat.snapshots['s9'] = _started()
    await world.round(case['id'])
    assert _record(world, case['id'], 'res1')[1]['status'] == 'sent'


async def test_held_match_is_dropped_when_the_same_chat_matches_a_newer_record(world):
    # 复核修复自查：h1 对上记录 res1，但同姓的另一行 h2 一直没核对出来（消息没加载），res1 还没定；这时又交出同姓的 res2，h1 对 res2 也成立 →
    # h1 分不清：先前的待定作废，两条记录都不接手这条会话，h1 不会被绑到两份档案上。
    case = world.case(); _pending(world, case, 'res1')
    chat = _TabChat([_row('h1'), _row('h2')], {'h1': _started(), 'h2': {'messages': [], 'first_direction': None}}); world.install(chat)
    await world.round(case['id'])
    assert list(world.store.load(case['id'])['first_contact_matches']['fc-res1']) == ['h1']
    _pending(world, world.store.load(case['id']), 'res2')
    await world.round(case['id'])
    fresh = world.store.load(case['id'])
    assert not fresh.get('first_contact_matches') and fresh['first_contact_checked']['h1'] == ['fc-res1', 'fc-res2']
    assert [_record(world, case['id'], p)[1]['status'] for p in ('res1', 'res2')] == ['admin_pending'] * 2
    assert [p['id'] for p in fresh['candidates'].values() if (p.get('conversation') or {}).get('chat_id') == 'h1'] == ['liepin-chat:h1'] and world.conversations == []


# ---- 12-02 Task 6 复核修复第 2 轮（控制方裁定）：每条记录“还欠结果的行”存在岗位上（first_contact_owed），不靠本轮列表推出；
# 只在真读了“我发起的”的轮次、且欠的行都有了结果时才决定；别的岗位的行当场得结果；为记录 A 待定的会话不因对不上 B 而被定成管理员手动发起。 ----
class _TabJob(_JobHeaderChat):
    def __init__(self, *a, **k): super().__init__(*a, **k); self.asked = []
    async def open_menu(self, session, initiated=False): self.asked.append(initiated); return [dict(r) for r in self.rows]


async def test_no_takeover_in_a_round_where_the_initiated_tab_was_not_read(world):
    # 不变量 1、2（复核 A）：第 1 轮 w1 对上（待定）、w2 消息没加载（还欠结果）。第 2 轮没读成“我发起的”（余量不够、标签不在：行上 initiated 为 None）→ 什么都不变、不接手。
    case = world.case(); _pending(world, case)
    chat = _TabChat([_row('w1'), _row('w2')], {'w1': _started(), 'w2': {'messages': [], 'first_direction': None}}); world.install(chat)
    await world.round(case['id'])
    fresh = world.store.load(case['id'])
    assert list(fresh['first_contact_matches']['fc-res1']) == ['w1'] and fresh['first_contact_owed'] == {'fc-res1': {'w2': 0}}
    chat.rows = [_row('w1', initiated=None), _row('w2', initiated=None)]
    for _ in range(4): await world.round(case['id'])
    fresh = world.store.load(case['id'])
    assert _record(world, case['id'], 'res1')[1]['status'] == 'admin_pending' and fresh['first_contact_owed'] == {'fc-res1': {'w2': 0}} and chat.inspected == ['w1', 'w2']
    # 读了标签但 w2 不在里面：一次不算数，仍不接手。
    chat.rows = [_row('w1')]
    await world.round(case['id'])
    assert _record(world, case['id'], 'res1')[1]['status'] == 'admin_pending' and world.store.load(case['id'])['first_contact_owed'] == {'fc-res1': {'w2': 1}}


async def test_owed_row_that_disappears_is_dropped_after_three_absent_reads(world, monkeypatch):
    # 不变量 4：欠结果的行在读了标签的轮次里连续 3 次不在 → 记为 gone、不再等它，记录这时才决定（这里只剩 w1 一条对上 → 接手）；中间再出现则重新计数。
    from cloakup import logbook
    logs = []; monkeypatch.setattr(logbook, 'log', lambda level, **kw: logs.append((level, kw)))
    case = world.case(); _pending(world, case)
    chat = _TabChat([_row('w1'), _row('w2')], {'w1': _started(), 'w2': {'messages': [], 'first_direction': None}}); world.install(chat)
    await world.round(case['id'])
    chat.rows = [_row('w1')]
    await world.round(case['id']); await world.round(case['id'])
    assert world.store.load(case['id'])['first_contact_owed'] == {'fc-res1': {'w2': 2}}
    chat.rows = [_row('w1'), _row('w2')]                   # 又出现：重新计数（这一轮它还是没加载出来）
    await world.round(case['id'])
    assert world.store.load(case['id'])['first_contact_owed'] == {'fc-res1': {'w2': 0}} and _record(world, case['id'], 'res1')[1]['status'] == 'admin_pending'
    chat.rows = [_row('w1')]
    for _ in range(2): await world.round(case['id'])
    assert _record(world, case['id'], 'res1')[1]['status'] == 'admin_pending'
    await world.round(case['id'])
    person, msg = _record(world, case['id'], 'res1')
    assert msg['status'] == 'sent' and person['conversation']['chat_id'] == 'w1' and not world.store.load(case['id']).get('first_contact_owed')
    assert [kw for _lv, kw in logs if kw.get('reason') == 'gone'] == [{'type': 'first_contact_check', 'case_id': case['id'], 'chat_id': 'w2', 'actor': 'executor', 'reason': 'gone'}]


async def test_other_job_row_gets_a_result_and_does_not_block_the_record(world):
    # 不变量 3（复核 B）：同姓的 o1 是别的岗位的会话（点开后头部职位不是本岗位）→ 当场记为没对上（other_job），不再欠着；w1 是唯一对上的 → 接手。
    case = world.case(); pid = _pending(world, case)
    chat = _TabJob([_row('o1'), _row('w1')], {'w1': _started()}, {'w1': '测试岗位', 'o1': '别的岗位'}); world.install(chat)
    await world.round(case['id'])
    person, msg = _record(world, case['id'], 'res1')
    assert msg['status'] == 'sent' and person['conversation']['chat_id'] == 'w1' and world.store.load(case['id'])['first_contact_checked'] == {'o1': ['fc-res1']}
    assert [a['details']['condition'] for a in _audits(world.store, case['id'], 'first_contact_checked')] == ['other_job']
    assert not any((p.get('conversation') or {}).get('chat_id') == 'o1' for p in world.store.load(case['id'])['candidates'].values())  # 别的岗位的会话不在本岗位建档、不定来源
    await world.round(case['id'])
    assert world.conversations == [pid] and [c for c, _ in chat.looks] == ['o1', 'w1']


async def test_chat_held_for_one_record_survives_a_mismatch_against_another(world):
    # 不变量 5（复核 C）：h1 为三天前交出的 res1 待定（h2 还没结果）；之后交出同姓的 res2，h1 的首条消息早于 res2（时间对不上）→ 只记“已与 res2 核对”，
    # h1 不被定成管理员手动发起、待定保留；h2 有了结果（没对上）后 res1 唯一对上 → 接手 h1。
    case = world.case(); _pending(world, case, 'res1', at=time.time() - 3 * 86400)
    chat = _TabChat([_row('h1'), _row('h2')], {'h1': _started(first_time='前天 10:00'), 'h2': {'messages': [], 'first_direction': None}}); world.install(chat)
    await world.round(case['id'])
    _pending(world, world.store.load(case['id']), 'res2')
    await world.round(case['id'])
    fresh = world.store.load(case['id'])
    assert fresh['first_contact_checked'] == {'h1': ['fc-res2']} and list(fresh['first_contact_matches']['fc-res1']) == ['h1']
    assert not any((p.get('conversation') or {}).get('chat_id') == 'h1' for p in fresh['candidates'].values())
    chat.snapshots['h2'] = _started('别的话')
    await world.round(case['id'])
    person, msg = _record(world, case['id'], 'res1')
    assert msg['status'] == 'sent' and person['conversation']['chat_id'] == 'h1' and _record(world, case['id'], 'res2')[1]['status'] == 'admin_pending'
    assert _person(world.store, case['id'], 'h2')['conversation_origin'] == 'admin_manual'


def test_settle_time_ambiguity_leaves_origin_undecided_while_another_record_is_unchecked(world):
    # 复核 D：决定时两条会话都对上 res1 → 都只记“已与 res1 核对”；它们还没与同姓的 res2 核对过，所以先不定成管理员手动发起（不建档），之后照常与 res2 核对。
    from cloakup import liepin_contact
    case = world.case(); _pending(world, case, 'res1'); _pending(world, world.store.load(case['id']), 'res2')
    case = world.store.load(case['id'])
    proof = lambda c: {'binding': {'chat_id': c, 'receiver': '对方' + c, 'job_title': '测试岗位'}, 'message_id': 'm1', 'status': 'delivered', 'status_evidence': None, 'sent_at': None, 'at': time.time()}
    case['first_contact_matches'] = {'fc-res1': {'z1': proof('z1'), 'z2': proof('z2')}}; world.store.save(case)
    ap.settle_first_contacts(world.manager, {'id': 'run', 'params': {}}, case['id'], [_row('z1'), _row('z2')], liepin_contact, 'liepin')
    fresh = world.store.load(case['id'])
    assert fresh['first_contact_checked'] == {'z1': ['fc-res1'], 'z2': ['fc-res1']} and not fresh.get('first_contact_matches') and len(fresh['candidates']) == 2
    assert [_record(world, case['id'], p)[1]['status'] for p in ('res1', 'res2')] == ['admin_pending'] * 2
    assert [r.get('pending_first_contact') for r in liepin_contact.flag_rows(fresh, [_row('z1'), _row('z2')])] == [True, True]


async def test_unreadable_time_is_retried_then_refused_as_time_unreadable_12_02_终审(world):
    # 12-02 终审 C1 探针：管理员交出“对**”后，早先亲手发起的同姓、同职位、同招呼语的会话消息时间读不出（空）→ 以前对上并接手。
    # 现在：与消息没加载出来一样有上限地重试，用完按没对上记下（条件名 time_unreadable），不接手、记录保持 admin_pending，不按候选人发起进决策。
    case = world.case(); _pending(world, case)
    chat = _TabChat([_row('h1')], {'h1': _started(first_time='')}); world.install(chat)
    for _ in range(ap.FIRST_CONTACT_UNREADABLE_LIMIT + 1): await world.round(case['id'])
    fresh = world.store.load(case['id'])
    assert _record(world, case['id'], 'res1')[1]['status'] == 'admin_pending' and fresh['first_contact_checked'] == {'h1': ['fc-res1']} and world.conversations == []
    assert [a['details']['condition'] for a in _audits(world.store, case['id'], 'first_contact_checked')] == ['time_unreadable']
    assert chat.opened.count('h1') == ap.FIRST_CONTACT_UNREADABLE_LIMIT
    # 行上时间读不出：预筛不通过，根本不打开。
    other = world.case(label='岗位二'); _pending(world, other, 'res8')
    chat2 = _TabChat([_row('h2', time='')], {'h2': _started()}); world.install(chat2)
    await world.round(other['id'])
    assert chat2.opened == [] and _record(world, other['id'], 'res8')[1]['status'] == 'admin_pending'


class _TitlesChat(_TabJob):
    """真 inspect_row 的写法：job_title 可以是一组可接受的职位名，头部职位等于其中一个就核实通过，返回的 job_title 是对上的那个。"""
    import_titles = staticmethod(liepin_chat.import_titles)
    async def inspect_row(self, session, row, job_title):
        titles = (job_title,) if isinstance(job_title, str) else tuple(job_title)
        shown = self.headers[row['chat_id']]
        return await super().inspect_row(session, row, shown if shown in titles else titles[0])


async def test_platform_job_title_differing_from_the_label_is_still_reconciled_12_02_终审(world):
    # 12-02 终审 I4：岗位名“A”、绑定的猎聘职位名“A（杭州）”，会话头部显示“A（杭州）”：以前导入闸按岗位名判成别的职位（other_job），交出的记录永远对不上。
    # 现在：头部职位等于岗位名或绑定职位名都算本岗位 → 对上；头部是不相干的职位仍是 other_job。
    case = world.case(label='A'); case['platform_job'] = {'platform': 'liepin', 'encrypt_id': '1', 'title': 'A（杭州）'}; world.store.save(case)
    _pending(world, world.store.load(case['id']), admin_task={'job_title': 'A（杭州）', 'greeting': GREETING})
    chat = _TitlesChat([_row('k1'), _row('k2')], {'k1': _started(), 'k2': _started()}, {'k1': '无关职位', 'k2': 'A（杭州）'}); world.install(chat)
    await world.round(case['id'])
    person, msg = _record(world, case['id'], 'res1')
    assert msg['status'] == 'sent' and person['conversation'] == {'chat_id': 'k2', 'receiver': '对方k2', 'job_title': 'A（杭州）'}
    assert [a['details']['condition'] for a in _audits(world.store, case['id'], 'first_contact_checked')] == ['other_job']
    assert world.store.load(case['id'])['first_contact_checked'] == {'k1': ['fc-res1']}
    # 系统发出的记录（没有 admin_task）同样认绑定职位名。
    from cloakup import liepin_contact as lc
    fresh = world.store.load(case['id'])
    assert lc._failed(fresh, *_record(world, case['id'], 'res1'), {'receiver': '对方', 'job_title': 'A（杭州）'}, time.time()) != 'job'
    sys_msg = {'id': 'x', 'text': GREETING, 'claimed_at': time.time()}
    assert lc._failed(fresh, {'profile': {'platform_label': '对**'}}, sys_msg, {'receiver': '对方', 'job_title': 'A（杭州）'}, time.time()) != 'job'


# ---- 12-10 BOSS 现场：还没建档的新会话核不上只放下这一条（设计 docs/superpowers/specs/2026-12-10-boss-reply-first-design.md 改动 2）----
class _BossNewChat(_Chat):
    """BOSS 沟通页替身：fails[chat_id] 给出点开这条未建档会话时的放下原因（'timeout'、'other_job'、'no_header'），没有就正常读出。"""
    def __init__(self, rows, snapshots, fails):
        from cloakup import boss_chat
        super().__init__(rows, snapshots, importable=boss_chat.importable, release=False)
        self.fails = fails; self.looks = []
        self.import_gate, self.import_mismatch, self.IMPORT_TIMEOUT_REASON = boss_chat.import_gate, boss_chat.import_mismatch, boss_chat.IMPORT_TIMEOUT_REASON
    async def inspect_row(self, session, row, job_title):
        from cloakup import boss_chat
        self.looks.append(row['chat_id']); why = self.fails.get(row['chat_id'])
        if why == 'timeout': raise boss_chat.ChatSelectionUnavailable('会话选择超时，下轮重新读取；未执行发送', stage='locate', reason='timeout', exception_type='TimeoutError')
        if why:
            error = boss_chat.ChatSelectionUnavailable('历史会话的收件人或岗位尚未核实，未发送', stage='verify_identity', reason='header_job_unverified')
            probe = {'reason_code': 'header_job_unverified', 'evidence': {'selected_rows': 1, 'target_row_present': True, 'header_candidates': 1, 'job_matched': 0, 'name_matched': 0,
                                                                         'header_jobs': ['沟通职位', '别的岗位'] if why == 'other_job' else []}}
            error.diagnostics['identity_evidence'] = probe; boss_chat._note_header_jobs(error, probe['evidence'])
            raise error
        return await super().inspect_row(session, row, job_title)


def _boss_world(world, fails, extra=()):
    boss = world.case('https://www.zhipin.com/web/chat/job/edit?encryptId=o9', '招聘顾问')
    rows = [{'chat_id': c, 'text': '招聘顾问 你好', 'unread': True} for c in ('11-0', '22-0', *extra)]
    chat = _BossNewChat(rows, {c: {'messages': [_msg(1, 'in')], 'first_direction': 'in'} for c in ('11-0', '22-0', *extra)}, fails)
    world.install(chat, 'boss')
    return boss, chat


async def test_boss_new_chat_that_times_out_is_set_aside_and_the_rest_are_handled_12_10(world):
    # 12-10 14:16:08 现场：“高端猎聘交付达人”第 2 条新会话在列表里定位超时，这一轮当场中断，后面带未读数字的来信都没看。
    # 现在：只放下这一条，继续看后面的；当天最多点开 2 次，之后今天不再点。
    boss, chat = _boss_world(world, {'11-0': 'timeout'})
    for _ in range(3): await world.round(boss['id'], 'boss')
    assert chat.looks.count('11-0') == 2 and _person(world.store, boss['id'], '22-0')
    assert not [p for p in world.store.load(boss['id'])['candidates'].values() if p.get('conversation', {}).get('chat_id') == '11-0']


async def test_boss_second_timeout_in_one_round_still_stops_the_round_12_10(world):
    # 同一轮第二条也超时就不是单条问题（页面可能卡住）：照旧抛出，不把一串新来信都记成认不出。
    from cloakup import boss_chat
    boss, chat = _boss_world(world, {'11-0': 'timeout', '22-0': 'timeout'})
    with pytest.raises(boss_chat.ChatSelectionUnavailable): await world.round(boss['id'], 'boss')
    assert boss_chat.import_gate(world.store.db)('22-0', '招聘顾问')


async def test_boss_new_chat_of_another_job_is_not_reopened_today_and_does_not_hold_the_job_12_10(world, monkeypatch):
    # 12-10 14:16:16 现场（12-08 也有 4 次）：一个岗位点开一条头部写着另一个职位的新会话，“岗位对不上”让整个岗位进选中恢复、停首聊。
    # 现在：记“今天看过，是别的职位”，今天不再为本岗位点开，不抛；日志只有布尔诊断，没有行文字。
    logs = []; monkeypatch.setattr('cloakup.logbook.log', lambda category, **fields: logs.append((category, fields)))
    boss, chat = _boss_world(world, {'11-0': 'other_job'})
    for _ in range(2): await world.round(boss['id'], 'boss')
    assert chat.looks.count('11-0') == 1 and _person(world.store, boss['id'], '22-0')
    noted = [f for c, f in logs if c == 'action' and f.get('type') == 'import_other_job']
    assert len(noted) == 1 and noted[0]['label_in_text'] is True and noted[0]['row_job_present'] is False and '你好' not in str(noted[0])


async def test_boss_new_chat_unreadable_two_days_running_is_counted_until_it_is_taken_over_12_10(world, monkeypatch):
    # 连续两个自然日都认不出：attention 用这个条数生成一条待办；接手成功后清掉。
    from cloakup import boss_chat
    days = ['d1']; monkeypatch.setattr(boss_chat, 'import_gate', lambda db, real=boss_chat.import_gate: real(db, today=lambda: days[0], previous_day=lambda: 'd1'))
    boss, chat = _boss_world(world, {'11-0': 'no_header'}); chat.import_gate = boss_chat.import_gate
    await world.round(boss['id'], 'boss')
    assert boss_chat.unreadable_streaks(world.store.db, today=lambda: 'd1') == 0
    days[0] = 'd2'; await world.round(boss['id'], 'boss')
    assert boss_chat.unreadable_streaks(world.store.db, today=lambda: 'd2') == 1
    chat.fails.clear(); days[0] = 'd3'; await world.round(boss['id'], 'boss')
    assert _person(world.store, boss['id'], '11-0') and boss_chat.unreadable_streaks(world.store.db, today=lambda: 'd3') == 0


@pytest.mark.parametrize('counted,first', [(['22-0'], '22-0'), (None, '11-0'), ([], '11-0')])
async def test_rows_with_a_numbered_unread_badge_are_handled_first_12_10(world, counted, first):
    # 12-10 诊断：BOSS 每一行都有一个空角标，40 行里 40 行被判成未读，“有未读的先处理”排序形同虚设；真带未读数字的只有 4–8 行。
    # 另读“角标里有数字”的行只用来排序：有数字的排前面；读不出（None）时顺序与原来一致。是否打开、是否算“新未读”都不看它。
    boss, chat = _boss_world(world, {})
    async def probe(session): return {'rows': 2, 'unread': 2, 'classes': {'badge|span|0': 2}, **({} if counted is None else {'counted': counted})}
    chat.unread_probe = probe
    await world.round(boss['id'], 'boss')
    assert chat.looks[0] == first and sorted(chat.looks) == ['11-0', '22-0']


async def test_identity_miss_after_a_chat_is_opened_sets_aside_that_chat_only_12_10(world, monkeypatch):
    # 12-10 15:03 现场：“qe工程师”回复完一条后再核对身份，列表里找不到原行（target_row_missing），报错没带会话编号，
    # 整个岗位当场中断、进恢复轮，后面 8 条新来信等了约一小时。现在：记到这一条上，继续处理后面的，轮末再交给恢复。
    from cloakup import boss_chat, decision_runtime
    boss, chat = _boss_world(world, {})
    await world.round(boss['id'], 'boss')
    first = _person(world.store, boss['id'], '11-0')['id']; handled = []
    async def run_conversation(manager, job, session, case_id, candidate_id, snap):
        if candidate_id == first: raise boss_chat.ChatSelectionUnavailable('会话收件人或岗位未核实', stage='verify_identity', reason='target_row_missing')
        handled.append(candidate_id)
    monkeypatch.setattr(decision_runtime, 'run_conversation', run_conversation)
    for row in chat.rows: row['text'] += ' 新消息'
    with pytest.raises(boss_chat.ChatSelectionUnavailable) as caught: await world.round(boss['id'], 'boss')
    assert caught.value.chat_id == '11-0' and handled == [_person(world.store, boss['id'], '22-0')['id']]


async def test_page_level_error_after_a_chat_is_opened_still_stops_the_round_12_10(world, monkeypatch):
    # 登录失效、草稿等页面级问题不属于某一条：照旧当场抛出，后面的不处理。
    from cloakup import boss_chat, decision_runtime
    boss, chat = _boss_world(world, {})
    await world.round(boss['id'], 'boss'); handled = []
    async def run_conversation(manager, job, session, case_id, candidate_id, snap):
        if not handled: handled.append(candidate_id); raise boss_chat.ChatSelectionUnavailable('登录已失效，未刷新页面', stage='recover_guard', reason='login_required')
        handled.append(candidate_id)
    monkeypatch.setattr(decision_runtime, 'run_conversation', run_conversation)
    for row in chat.rows: row['text'] += ' 新消息'
    with pytest.raises(boss_chat.ChatSelectionUnavailable) as caught: await world.round(boss['id'], 'boss')
    assert len(handled) == 1 and not getattr(caught.value, 'chat_id', None)


# ---- 12-11 追聊节奏方案（docs/superpowers/specs/2026-12-11-followup-pacing-design.md）：少开没有结果的会话 ----
def _chased(world, case, *, nudged_hours_ago=None, first_hours_ago=100, **extra):
    import time
    now = time.time()
    person = world.store.add_candidate(case, 'liepin-res:s1', 'https://h.liepin.com/im/showmsgnewpage', {'summary': '资料'})
    person.update(conversation={'chat_id': 's1', 'receiver': '对方s1', 'job_title': '测试岗位'}, conversation_origin='system', status='waiting_reply', **extra)
    person['outbox'] = [{'id': 'o1', 'intent': 'first_contact', 'status': 'sent', 'approval_actor': 'automation', 'text': '您好', 'claimed_at': now - first_hours_ago * 3600,
                         'sent_at': now - first_hours_ago * 3600, 'receipt': {'delivery_status': 'read'}}]
    if nudged_hours_ago is not None:
        at = now - nudged_hours_ago * 3600
        person['outbox'].append({'id': 'n1', 'intent': 'follow_up', 'status': 'sent', 'approval_actor': 'automation', 'text': '您好，想再确认一下您是否愿意了解这个机会',
                                 'claimed_at': at, 'sent_at': at, 'decision': {'nudge': True, 'nudge_anchor': 'initial'}, 'receipt': {'delivery_status': 'read'}})
    world.store.save(case)
    return person


@pytest.fixture
def all_day(monkeypatch):
    from cloakup import followup
    monkeypatch.setattr(followup, 'QUIET_START', 0);monkeypatch.setattr(followup, 'QUIET_END', 24)
    monkeypatch.setitem(followup.DEFAULTS, 'nudge_start_hour', 0);monkeypatch.setitem(followup.DEFAULTS, 'nudge_end_hour', 24)


async def test_exhausted_followup_is_recorded_without_opening_12_11(world, all_day):
    # 12-11 猎聘现场：追聊次数用完的 4 个会话各被打开一次，只为在本机记一笔“用完”。“用完”只看本机次数与回执，直接记下。
    case = world.case();row = {'chat_id': 's1', 'text': '您好', 'unread': False, 'new_greeting': False}
    _chased(world, case, nudged_hours_ago=100, first_hours_ago=160, list_preview_hash=ap._row_hash(row))
    chat = _Chat([row], {});world.install(chat)
    await world.round(case['id'])
    assert chat.opened == [] and _person(world.store, case['id'], 's1')['followup_state']['state'] == 'exhausted'
    assert len(_audits(world.store, case['id'], 'followup_exhausted')) == 1
    await world.round(case['id'])
    assert chat.opened == [] and len(_audits(world.store, case['id'], 'followup_exhausted')) == 1


async def test_due_followup_does_not_open_while_the_account_chase_pace_says_no_12_11(world, all_day, monkeypatch):
    # 12-11 猎聘现场：一分钟一条追聊。节奏不允许时不为追聊点开会话；允许了照常打开。
    case = world.case();row = {'chat_id': 's1', 'text': '您好', 'unread': False, 'new_greeting': False}
    _chased(world, case, list_preview_hash=ap._row_hash(row))
    chat = _Chat([row], {'s1': {'messages': [_msg(1, 'out', '您好')], 'first_direction': 'out'}});world.install(chat)
    allowed = [False]
    monkeypatch.setattr(ap, 'chase_pace_now', lambda store, platform, now=None: {'allowed': allowed[0], 'why': 'gap', 'next_at': None})
    await world.round(case['id'])
    assert chat.opened == []
    allowed[0] = True
    await world.round(case['id'])
    assert chat.opened == ['s1']


async def test_row_showing_our_own_new_message_is_not_reopened_12_11(world, monkeypatch):
    # 12-11 猎聘现场：追聊过的约 30 个会话十几到四十分钟后又因“列表摘要变化”各打开一次。
    import time
    case = world.case();old = {'chat_id': 's1', 'text': '您好', 'unread': False, 'new_greeting': False}
    _chased(world, case, nudged_hours_ago=0, first_hours_ago=100, list_preview_hash=ap._row_hash(old), list_preview_at=time.time() - 60)
    logs = []
    monkeypatch.setattr('cloakup.logbook.log', lambda *a, **k: logs.append(k))
    row = {**old, 'text': '您好，想再确认一下您是否…'}
    chat = _Chat([row], {});world.install(chat)
    await world.round(case['id'])
    person = _person(world.store, case['id'], 's1')
    assert chat.opened == [] and person['list_preview_hash'] == ap._row_hash(row) and [k['type'] for k in logs if k.get('type') == 'own_send_row'] == ['own_send_row']
    # 之后行上变成候选人的话：照常打开。
    chat.rows = [{**old, 'text': '好的我看看'}];chat.snapshots['s1'] = {'messages': [_msg(1, 'out', '您好'), _msg(2, 'in', '好的我看看')], 'first_direction': 'out'}
    await world.round(case['id'])
    assert chat.opened == ['s1'] and isinstance(_person(world.store, case['id'], 's1').get('list_preview_at'), float)


# ---- 12-22 issue #37：招呼语与岗位原文不同的首聊会话按旁证认领；头部读不出沟通职位有上限地重试；旧的“没对上”重新核对一次。 ----
_KNOWN = ['石家庄', '41岁', '本科', '工作19年']


def _with_traits(world, case_id, pid='res1'):
    case = world.store.load(case_id);case['candidates']['liepin-res:' + pid]['profile']['summary'] = '41岁 工作19年 本科 石家庄';world.store.save(case)


async def test_replaced_greeting_is_taken_over_and_actual_text_recorded_issue37_12_22(world):
    case = world.case();pid = _pending(world, case, status='sent', receipt={'evidence': '按钮变了'});_with_traits(world, case['id'])
    chat = _TabChat([_row('i1')], {'i1': _started('平台通用语', _msg(2, 'in', '可以聊聊'), header_info=_KNOWN)});world.install(chat)
    await world.round(case['id'])
    person, msg = _record(world, case['id'], 'res1')
    assert person['conversation']['chat_id'] == 'i1' and person['conversation_origin'] == 'system' and msg['receipt']['conversation']['chat_id'] == 'i1'
    assert msg['text'] == GREETING and msg['sent_text'] == '平台通用语' and '原文一致' not in msg['receipt']['evidence']
    assert '平台通用语' not in str(_audits(world.store, case['id'], 'conversation_bound')) and '原文一致' not in str(_audits(world.store, case['id'], 'conversation_bound'))
    await world.round(case['id'])
    assert world.conversations == [pid]


async def test_exact_conversation_wins_over_a_corroborated_one_issue37_12_22(world):
    case = world.case();_pending(world, case, status='sent', receipt={'evidence': '按钮变了'});_with_traits(world, case['id'])
    chat = _TabChat([_row('i1'), _row('i2')], {'i1': _started('管理员写的', header_info=_KNOWN), 'i2': _started(header_info=_KNOWN)});world.install(chat)
    await world.round(case['id'])
    person, msg = _record(world, case['id'], 'res1')
    assert person['conversation']['chat_id'] == 'i2' and 'sent_text' not in msg and '原文一致' in msg['receipt']['evidence']
    assert _person(world.store, case['id'], 'i1')['conversation_origin'] == 'admin_manual'


class _TabNoJob(_NoJobHeaderChat):
    async def open_menu(self, session, initiated=False): return [dict(r) for r in self.rows]


async def test_unreadable_header_is_retried_before_refusal_issue37_12_22(world):
    case = world.case();_pending(world, case)
    chat = _TabNoJob([_row('n1')], {'n1': _started()}, {'n1': None});world.install(chat)
    for _ in range(ap.FIRST_CONTACT_UNREADABLE_LIMIT - 1):await world.round(case['id'])
    assert len(chat.looks) == ap.FIRST_CONTACT_UNREADABLE_LIMIT - 1 and not world.store.load(case['id']).get('first_contact_checked')
    chat.headers['n1'] = '测试岗位'
    await world.round(case['id'])
    assert _record(world, case['id'], 'res1')[0]['conversation']['chat_id'] == 'n1'
    # 一直读不出：到上限才记没对上，之后不再打开。
    other = world.case(label='岗位二');_pending(world, other, 'res2')
    chat = _TabNoJob([_row('n2')], {}, {'n2': None});world.install(chat)
    for _ in range(ap.FIRST_CONTACT_UNREADABLE_LIMIT + 2):await world.round(other['id'])
    assert len(chat.looks) == ap.FIRST_CONTACT_UNREADABLE_LIMIT
    assert [a['details']['condition'] for a in _audits(world.store, other['id'], 'first_contact_checked')] == ['job_unreadable']


async def test_earlier_refusal_is_reopened_and_taken_over_issue37_12_22(world):
    # 现场：旧规则已判没对上并建档为管理员手动发起；只去掉“核对过”救不回来，要一并撤销那份档案的绑定。
    case = world.case();_pending(world, case, status='sent', receipt={'evidence': '按钮变了'})
    chat = _TabChat([_row('i1')], {'i1': _started('平台通用语', header_info=_KNOWN)});world.install(chat)
    await world.round(case['id'])  # 本机资料里没有年龄学历：旁证不够 → 没对上、管理员手动发起
    assert _person(world.store, case['id'], 'i1')['conversation_origin'] == 'admin_manual'
    _with_traits(world, case['id']);fresh = world.store.load(case['id']);fresh.pop('greeting_reopen', None);world.store.save(fresh)
    await world.round(case['id'])
    assert _record(world, case['id'], 'res1')[0]['conversation']['chat_id'] == 'i1'
    assert [a['details']['chat_ids'] for a in _audits(world.store, case['id'], 'first_contact_reopened')] == [['i1']]


async def test_reopened_batches_settle_only_after_every_chat_is_rechecked_issue37_12_22(world, monkeypatch):
    # 审查发现：分批重开时，同一条记录的另一条会话还没轮到，就把先核对的那条当成唯一的接手了。
    from cloakup import liepin_contact as lc
    case = world.case();_pending(world, case, status='sent', receipt={'evidence': '按钮变了'})
    chat = _TabChat([_row('i1'), _row('i2')], {c: _started('平台通用语', header_info=_KNOWN) for c in ('i1', 'i2')});world.install(chat)
    await world.round(case['id'])
    _with_traits(world, case['id']);fresh = world.store.load(case['id']);fresh.pop('greeting_reopen', None);fresh.pop('first_contact_rivals', None);world.store.save(fresh)
    monkeypatch.setattr(lc, 'REOPEN_BATCH', 1)
    await world.round(case['id'])
    assert not _record(world, case['id'], 'res1')[0].get('conversation') and world.store.load(case['id'])['first_contact_matches']
    for _ in range(2):await world.round(case['id'])
    assert not _record(world, case['id'], 'res1')[0].get('conversation') and not world.store.load(case['id']).get('first_contact_matches')
    assert _audits(world.store, case['id'], 'first_contact_checked')[-1]['details']['condition'] == 'ambiguous'


async def test_uncorroborated_rival_blocks_a_corroborated_takeover_issue37_12_22(world):
    # 审查发现：i1 只是资料一直读不出，同样可能是这位；不能因为 i2 读得出就接手 i2。
    case = world.case();_pending(world, case, status='sent', receipt={'evidence': '按钮变了'});_with_traits(world, case['id'])
    chat = _TabChat([_row('i1'), _row('i2')], {'i1': _started('平台通用语'), 'i2': _started('别人写的', header_info=['本科'])});world.install(chat)
    for _ in range(ap.FIRST_CONTACT_UNREADABLE_LIMIT + 1):await world.round(case['id'])
    fresh = world.store.load(case['id'])
    assert not _record(world, case['id'], 'res1')[0].get('conversation') and not fresh.get('first_contact_matches') and set(fresh['first_contact_checked']) == {'i1', 'i2'}


async def test_blank_header_profile_is_retried_issue37_12_22(world):
    case = world.case();_pending(world, case, status='sent', receipt={'evidence': '按钮变了'});_with_traits(world, case['id'])
    chat = _TabChat([_row('i1')], {'i1': _started('平台通用语')});world.install(chat)
    await world.round(case['id'])
    chat.snapshots['i1'] = _started('平台通用语', header_info=_KNOWN)
    await world.round(case['id'])
    assert _record(world, case['id'], 'res1')[0]['conversation']['chat_id'] == 'i1'
