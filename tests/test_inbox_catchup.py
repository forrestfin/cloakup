"""12-20 现场（issue #39）：工作台停机约 5 小时，期间候选人主动打招呼发来简历，恢复后没被看到、也没有待办。
“新招呼”里读到、但不在“全部”第一屏的会话被丢掉；滚出来的行又没有“新招呼”标记。中断后第一轮正常收件多往下读几屏，找不到的生成待办。"""
import time
from types import SimpleNamespace as NS

import pytest

from cloakup import autopilot as ap, boss_chat as bc, inbox_catchup as cu, liepin_chat as lc
from cloakup.account_execution import ActionBudgetExhausted
from cloakup.attention import AttentionStore
from cloakup.storage import Database
from tests.liepin_dom import fixture
from tests.test_boss_chat import _list_world
from tests.test_conversation_origin import _Chat, _msg, world  # noqa: F401
from tests.test_liepin_chat import BING, DING, JIA, YI, fast, greeting_rows, tab_session, writable  # noqa: F401

DAY = 86400


@pytest.fixture
def gap_on(monkeypatch): monkeypatch.setattr(cu, 'GAP_SECONDS', 3600)


# ---- 页面读取：猎聘 ----

def _without(html, *chat_ids):
    for chat_id in chat_ids:
        at = html.index(chat_id); start = html.rindex('<div class="im-ui-contact-info">', 0, at)
        end = html.index('</p></div></div></div></div>', at) + len('</p></div></div></div></div>')
        html = html[:start] + html[end:]
    return html


async def test_greeting_below_the_first_screen_is_reported_with_its_row_12_20(writable):
    full = fixture('chat_list.html'); first = _without(full, BING, DING)
    s = tab_session(first, {1: greeting_rows(BING), 0: first}); lc.begin_list_round(s, 'r1')
    rows = await lc.open_menu(s)
    assert [r['chat_id'] for r in rows] == [JIA, YI]
    assert [g['chat_id'] for g in lc.greetings_offscreen(s, rows)] == [BING]
    s.page.html = full  # 滚下去之后
    found = await lc.include_chat_rows(s, rows, [BING])
    assert BING in [r['chat_id'] for r in found] and lc.greetings_offscreen(s, found) == []


async def test_greeting_tab_read_goes_further_only_when_asked_12_20(writable):
    lst = fixture('chat_list.html')
    s = tab_session(lst, {1: greeting_rows(BING), 0: lst})
    await lc.open_menu(s); plain = len(s.spent)
    s = tab_session(lst, {1: greeting_rows(BING), 0: lst})
    rows = await lc.open_menu(s, further=2)
    assert plain < len(s.spent) <= plain + 3  # 最多往下 2 屏，再回顶部
    assert [r['chat_id'] for r in rows if r['new_greeting']] == [BING]


# ---- 页面读取：BOSS ----

async def test_boss_reads_at_most_the_given_pages_and_marks_numbered_badges_12_20(monkeypatch):
    pages = [[{'chat_id': f'{i}-0', 'text': '甲'}] for i in range(1, 9)]
    state, log = _list_world(monkeypatch, pages); inner = bc.evaluate
    async def evaluate(session, expr):
        return {'counted': ['3-0']} if expr == bc.UNREAD_PROBE_JS else await inner(session, expr)
    monkeypatch.setattr(bc, 'evaluate', evaluate)
    session = NS(page=NS(url=bc.CHAT_URL)); bc.begin_list_round(session, 1, [])
    rows = await bc.open_menu(session); log.clear()
    extra, complete, used = await bc.read_further(session, rows, 4)
    assert [r['chat_id'] for r in extra] == ['2-0', '3-0', '4-0', '5-0'] and complete and used == 4
    assert [r['chat_id'] for r in extra if r['counted']] == ['3-0']
    assert [e for e in log if e != 'rows'] == [('scroll', '"next"')] * 4


async def test_boss_further_read_stops_at_the_end_and_reports_a_spent_budget_12_20(monkeypatch):
    pages = [[{'chat_id': '1-0', 'text': '甲'}], [{'chat_id': '2-0', 'text': '乙'}]]
    _list_world(monkeypatch, pages); session = NS(page=NS(url=bc.CHAT_URL))
    extra, complete, used = await bc.read_further(session, await bc.open_menu(session), 4)
    assert [r['chat_id'] for r in extra] == ['2-0'] and complete and used == 1
    rows = await bc.open_menu(session)
    def spend(kind, **kw): raise ActionBudgetExhausted('hour', time.time() + 60)
    session.spend_page_action = spend
    assert await bc.read_further(session, rows, 4) == ([], False, 0)


# ---- 收件循环 ----

class _Further(_Chat):
    """第一屏 rows；below 是要滚才看得到的行；greetings 是“新招呼”里读到、第一屏没有的。"""
    def __init__(self, rows, snapshots, below=(), greetings=(), complete=True, findable=True, passing=(), **kw):
        super().__init__(rows, snapshots, **kw)
        self.below, self.greetings, self.complete, self.findable = list(below), list(greetings), complete, findable
        self.passing, self.budget = list(passing), None  # passing：滚动时路过的行；budget：滚动时抛出
        self.reveals, self.further = [], []
    IMPORT_SKIP_KIND = lc.IMPORT_SKIP_KIND
    async def open_menu(self, session, further=0): return [dict(r) for r in self.rows]
    def greetings_offscreen(self, session, rows):
        seen = {r['chat_id'] for r in rows}
        return [dict(g) for g in self.greetings if g['chat_id'] not in seen]
    async def include_chat_rows(self, session, rows, reveal):
        self.reveals.append(list(reveal)); seen = {r['chat_id'] for r in rows}
        if not [i for i in reveal if i not in seen]: return rows
        if self.budget: raise self.budget
        # 与真实页面读取一致：滚出来的行没有“新招呼”标记，路过的行也一并带回。
        hit = [r for r in self.below if r['chat_id'] in reveal and r['chat_id'] not in seen] if self.findable else []
        return rows + [{k: v for k, v in r.items() if k != 'new_greeting'} for r in [*hit, *self.passing] if r['chat_id'] not in seen]
    async def read_further(self, session, rows, pages):
        self.further.append(pages); seen = {r['chat_id'] for r in rows}
        return [dict(r) for r in self.below if r['chat_id'] not in seen], self.complete, pages


def _row(chat_id, **kw): return {'chat_id': chat_id, 'text': '你好', 'unread': True, 'new_greeting': True, **kw}
def _inbound(*ids): return {i: {'messages': [_msg(1, 'in')], 'first_direction': 'in'} for i in ids}


async def test_greeting_missed_during_downtime_is_taken_over_12_20(world):
    case = world.case()
    chat = _Further([_row('top', new_greeting=False)], _inbound('late'), below=[_row('late')], greetings=[{'chat_id': 'late', 'at': time.time() - 3600}])
    world.install(chat); await world.round(case['id'])
    assert [r for r in chat.reveals if r] == [['late']] and chat.opened == ['late'] and len(world.conversations) == 1
    await world.round(case['id'])
    assert chat.inspected == ['late'] and cu.load(world.store.db, 'liepin')['chats'] == {}


async def test_offscreen_greetings_are_limited_per_round_by_age_and_by_known_job_12_20(world):
    case = world.case(); now = time.time(); ids = [f'n{i}' for i in range(7)]
    greetings = [{'chat_id': i, 'at': now - 100 + k} for k, i in enumerate(ids)] + [{'chat_id': 'old', 'at': now - 8 * DAY}, {'chat_id': 'other', 'at': now - 200}]
    lc.import_gate(world.store.db, today=lambda: '2020-01-01').note('other', '别的岗位')  # 以前看过、是别的职位
    chat = _Further([_row('top', new_greeting=False)], _inbound(*ids), below=[_row(i) for i in ids], greetings=greetings)
    world.install(chat)
    await world.round(case['id']); assert chat.inspected == ids[:5]
    await world.round(case['id']); assert chat.inspected == ids


async def test_greeting_that_cannot_be_found_is_tried_twice_a_day_then_becomes_a_todo_12_20(world, tmp_path, monkeypatch):
    case = world.case(); now = {'t': time.time()}; monkeypatch.setattr(cu, 'clock', lambda: now['t'])
    chat = _Further([_row('top', new_greeting=False)], _inbound('gone'), below=[_row('gone')], greetings=[{'chat_id': 'gone', 'at': None}], findable=False)
    world.install(chat); todos = lambda: [t for t in AttentionStore(world.store.db, root=tmp_path).reconcile([], []) if t['kind'] == 'inbox_missed']
    await world.round(case['id']); assert not todos()
    for _ in range(3): now['t'] += 600; await world.round(case['id'])
    assert [r for r in chat.reveals if r] == [['gone'], ['gone']]
    [todo] = todos()
    assert todo['status'] == 'pending' and '1 条' in todo['detail'] and 'gone' not in todo['title'] + todo['detail']
    for _ in range(12): now['t'] += DAY / 2; await world.round(case['id'])
    assert len([r for r in chat.reveals if r]) == cu.TOTAL_TRIES  # 有终点
    chat.rows.append(_row('gone')); await world.round(case['id'])  # 又回到第一屏，接手成功
    [todo] = todos(); assert todo['status'] == 'resolved' and todo['auto_resolved']


async def test_recovery_round_does_not_look_for_missed_greetings_12_20(world, gap_on):
    case = world.case(); chat = _Further([_row('top', new_greeting=False)], _inbound('late'), below=[_row('late')], greetings=[{'chat_id': 'late', 'at': None}])
    world.install(chat); params = {'read_only': True, 'recovery_round': True}
    await ap.sync_and_follow(world.manager, {'id': 'run', 'params': params}, NS(platform='liepin'), world.store.load(case['id']))
    assert chat.reveals == [[]] and chat.further == [] and chat.opened == []
    assert cu.due(world.store.db, 'liepin', case['id'])  # 只读核对不算正常收件


async def test_further_read_happens_once_per_gap_12_20(world, gap_on, monkeypatch):
    now = {'t': time.time()}; monkeypatch.setattr(cu, 'clock', lambda: now['t'])
    case = world.case(); chat = _Further([_row('top', new_greeting=False)], {}); world.install(chat)
    for step, want in ((0, 1), (1800, 1), (1800, 1), (3700, 2), (60, 2)):
        now['t'] += step; await world.round(case['id']); assert len(chat.further) == want, step
    assert set(chat.further) == {cu.PAGES}


async def test_two_jobs_share_one_further_read_and_a_spent_budget_is_retried_12_20(world, gap_on):
    a, b = world.case(), world.case(url='https://h.liepin.com/job/showlistpage?x=2', label='另一岗位')
    chat = _Further([_row('top', new_greeting=False)], {}, complete=False); world.install(chat); session = NS(platform='liepin')
    async def run(c): await ap.sync_and_follow(world.manager, {'id': 'run', 'params': {}}, session, world.store.load(c['id']))
    await run(a); assert len(chat.further) == 1 and cu.due(world.store.db, 'liepin', a['id'])
    chat.complete = True
    await run(a); await run(b)
    assert len(chat.further) == 2 and not cu.due(world.store.db, 'liepin', a['id']) and not cu.due(world.store.db, 'liepin', b['id'])


async def test_boss_further_rows_open_new_chats_only_with_a_numbered_badge_12_20(world, gap_on):
    # BOSS 每一行都有空角标；往下读会碰到管理员以前手动聊过的老会话，没有未读数字的不接手。
    case = world.case(url='https://www.zhipin.com/web/chat/job/edit?encryptId=j')
    row = lambda i, counted: {'chat_id': i, 'text': '测试岗位 你好', 'unread': True, 'counted': counted}
    chat = _Further([], _inbound('1-0', '2-0'), below=[row('1-0', False), row('2-0', True)], importable=bc.importable)
    world.install(chat, 'boss'); await world.round(case['id'], 'boss')
    assert chat.opened == ['2-0']


async def test_passed_by_rows_are_not_opened_12_22(world):
    # 独立审阅：为一条新招呼往下滚，路过的老会话（猎聘以前的新招呼、BOSS 管理员手动聊过的）不能顺带被打开、回复。
    case = world.case(); old = [_row(f'o{i}') for i in range(8)]
    chat = _Further([_row('top', new_greeting=False)], _inbound('new', *[r['chat_id'] for r in old]), below=[_row('new')], greetings=[{'chat_id': 'new', 'at': time.time()}], passing=old)
    world.install(chat); await world.round(case['id'])
    assert chat.opened == ['new']
    boss = world.case(url='https://www.zhipin.com/web/chat/job/edit?encryptId=j'); row = {'text': '测试岗位 你好', 'unread': True}
    cu.note_seen(world.store.db, 'boss', [{'chat_id': '9-0', 'at': None}], boss['id'])
    chat = _Further([], _inbound('1-0', '2-0', '9-0'), below=[{'chat_id': '9-0', **row}], passing=[{'chat_id': '1-0', **row}, {'chat_id': '2-0', 'counted': False, **row}], importable=bc.importable)
    world.install(chat, 'boss'); await world.round(boss['id'], 'boss')
    assert chat.opened == ['9-0']


async def test_every_search_counts_even_when_the_chat_is_found_but_not_taken_over_12_22(world, tmp_path, monkeypatch):
    # 独立审阅：找到了却没接手（头部认不出）以前不计次数，每轮都滚。
    now = {'t': time.time()}; monkeypatch.setattr(cu, 'clock', lambda: now['t'])
    case = world.case(); chat = _Further([_row('top', new_greeting=False)], {}, below=[_row('x')], greetings=[{'chat_id': 'x', 'at': None}])
    async def inspect(session, row, titles): raise lc.ChatSelectionUnavailable('认不出', stage='verify_identity', reason='header_identity_unverified')
    chat.inspect_row = inspect; chat.import_gate = lc.import_gate; chat.import_mismatch = lc.import_mismatch; world.install(chat)
    for _ in range(100): now['t'] += 3600; await world.round(case['id'])
    assert len([r for r in chat.reveals if r]) <= cu.TOTAL_TRIES
    todos = lambda: [t for t in AttentionStore(world.store.db, root=tmp_path).reconcile([], []) if t['kind'] == 'inbox_missed']
    assert todos()[0]['status'] == 'pending'
    lc.import_gate(world.store.db).note('x', '别的岗位'); await world.round(case['id'])  # 后来认出是别的职位
    assert [t['status'] for t in todos()] == ['resolved']


async def test_spent_budget_while_searching_does_not_stop_the_visible_chats_12_22(world):
    case = world.case(); chat = _Further([_row('top')], _inbound('top'), greetings=[{'chat_id': 'far', 'at': None}])
    chat.budget = ActionBudgetExhausted('hour', time.time() + 60); world.install(chat)
    await world.round(case['id'])
    assert chat.opened == ['top'] and cu.load(world.store.db, 'liepin')['chats']['far']['tries'] == 1
    # 余量不够整段滚动时不开始，也不计次数。
    session = NS(platform='liepin', page_budget_headroom=lambda need: False); before = len(chat.reveals)
    await ap.sync_and_follow(world.manager, {'id': 'run', 'params': {}}, session, world.store.load(case['id']))
    assert all('far' not in r for r in chat.reveals[before:]) and cu.load(world.store.db, 'liepin')['chats']['far']['tries'] == 1


def test_todo_key_never_goes_back_and_old_records_expire_12_22(tmp_path, monkeypatch):
    now = {'t': 1_800_000_000.0}; monkeypatch.setattr(cu, 'clock', lambda: now['t']); db = Database(tmp_path); store = AttentionStore(db, root=tmp_path)
    todos = lambda: {t['id']: t for t in store.reconcile([], []) if t['kind'] == 'inbox_missed' and t['status'] != 'resolved'}
    def fail(chat_id):
        cu.note_seen(db, 'liepin', [{'chat_id': chat_id, 'at': None}])
        for _ in range(cu.TRIES): cu.note_tried(db, 'liepin', [chat_id])
        cu.review(db, 'liepin', lambda c: None)
    fail('a'); now['t'] += 60; fail('b'); [ident] = todos()
    store.update(ident, {'status': 'resolved', 'note': '已处理'})
    cu.review(db, 'liepin', lambda c: 'taken' if c == 'b' else None); assert not todos()  # 接手一条后，关掉的待办不重新打开
    now['t'] += 8 * DAY; assert cu.stuck(db, 'liepin') is None and cu.wanted(db, 'liepin', 'c', lambda c: True) == []


def test_two_jobs_in_one_round_count_one_search_12_22(tmp_path):
    db = Database(tmp_path); cu.note_seen(db, 'liepin', [{'chat_id': 'a', 'at': None}])
    for token in ('r:1', 'r:1', 'r:2'): cu.note_tried(db, 'liepin', ['a'], token)
    assert cu.load(db, 'liepin')['chats']['a']['tries'] == 2


async def test_chat_of_another_of_our_jobs_that_cannot_be_found_becomes_a_todo_12_22(world):
    # 复核：甲岗位打开时头部是乙岗位，乙岗位之后找不到它，不能当成“别的职位”悄悄放掉。
    a, b = world.case(), world.case(url='https://h.liepin.com/job/showlistpage?x=2', label='另一岗位'); db = world.store.db
    world.manager.db = db; world.manager.account_execution = NS(members=lambda: [{'id': 't', 'status': 'running', 'case_ids': [a['id'], b['id']]}])
    lc.import_gate(db, today=lambda: '2020-01-01').note('x', '另一岗位')
    chat = _Further([_row('top', new_greeting=False)], {}, greetings=[{'chat_id': 'x', 'at': None}], findable=False); world.install(chat)
    for _ in range(2): await world.round(b['id']); await world.round(a['id'])
    assert cu.stuck(db, 'liepin')['count'] == 1


@pytest.mark.parametrize('withdrawn', [False, True])
async def test_rows_cached_by_another_job_are_not_taken_over_12_22(world, monkeypatch, withdrawn):
    # 复核：甲岗位往下滚带回的老会话留在本轮缓存里，乙岗位（包括已撤下的）拿到时也不能当新来信打开。
    case = world.case(url='https://www.zhipin.com/web/chat/job/edit?encryptId=j'); row = {'text': '测试岗位 你好', 'unread': True}
    monkeypatch.setattr(ap, 'withdrawn_case', lambda manager, case_id: withdrawn)
    monkeypatch.setattr(ap, 'reveal_targets', lambda manager, job, case: ([], set(), ['7-0']))
    chat = _Further([], _inbound('6-0', '7-0'), below=[{'chat_id': '7-0', **row}], passing=[{'chat_id': '6-0', **row}], importable=bc.importable); world.install(chat, 'boss')
    session = NS(platform='boss', _chat_list_round={'strays': {'6-0', '7-0'}})
    await ap.sync_and_follow(world.manager, {'id': 'run', 'params': {}}, session, world.store.load(case['id']))
    assert '6-0' not in chat.opened and '7-0' in chat.opened


async def test_passed_by_deferred_chat_is_still_rechecked_12_22(world, monkeypatch):
    case = world.case(); case['deferred_chat_ids'] = ['d']; world.store.save(case); seen = []
    async def recheck(manager, job, session, case, row): seen.append(row['chat_id'])
    monkeypatch.setattr(ap, '_recheck_active_deferred_chat', recheck); monkeypatch.setattr(ap, 'reveal_targets', lambda manager, job, case: ([], set(), ['due']))
    chat = _Further([_row('top', new_greeting=False)], {}, passing=[_row('d')]); world.install(chat); await world.round(case['id'])
    assert seen == ['d']


def test_one_try_a_day_or_no_room_for_a_day_still_becomes_a_todo_12_22(tmp_path, monkeypatch):
    now = {'t': 1_800_000_000.0}; monkeypatch.setattr(cu, 'clock', lambda: now['t']); db = Database(tmp_path)
    cu.note_seen(db, 'boss', [{'chat_id': 'a', 'at': None}]); cu.note_seen(db, 'liepin', [{'chat_id': 'b', 'at': None}])
    cu.note_tried(db, 'boss', ['a']); now['t'] += DAY / 2 + 60; cu.review(db, 'liepin', lambda c: None); assert not cu.stuck(db, 'liepin')
    cu.note_tried(db, 'boss', ['a']); cu.review(db, 'boss', lambda c: None); now['t'] += DAY / 2; cu.review(db, 'liepin', lambda c: None)
    assert cu.stuck(db, 'boss')['count'] == cu.stuck(db, 'liepin')['count'] == 1


def test_handover_clears_the_catch_up_record_12_20(tmp_path):
    from cloakup.account_handover import _account_docs
    db = Database(tmp_path); cu.finish(db, 'liepin', 'c1')
    assert (cu.KIND, 'liepin') in _account_docs(db, 'liepin') and (cu.KIND, 'liepin') not in _account_docs(db, 'boss')
