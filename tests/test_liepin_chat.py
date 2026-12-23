# 11-29 猎聘第 2 批 Task 7：猎聘沟通页只读。读会话列表、点开后的会话和单条已读状态；有未读来信的会话不打开（候选人会看到“已读”却等不到回复）；
# 发送入口只抛 PlatformWriteDisabled。12-01 第 3a 批 Task 7 起真适配可写，专测只读闸的用例用 liepin_readonly 替身钉回只读。页面替身把夹具装进 node 假 DOM（tests/liepin_dom.py），页面脚本照原样执行。
import dataclasses
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from cloakup import boss_chat as bc, liepin_access as la, liepin_chat as lc
from cloakup.sourcing import SourcingError, classify
from cloakup.sourcing_platform import ChatSelectionUnavailable, PlatformWriteDisabled
from tests.liepin_dom import count, evaluate, fixture

CHAT_URL = 'https://h.liepin.com/im/showmsgnewpage'
JIA, YI, BING, DING = '0123456789abcdef0123456789abcdef', '1' * 32, '2' * 32, '3' * 32


class Loc:
    def __init__(self, page, selector, index=None):self.page, self.selector, self.index = page, selector, index
    def nth(self, index):return Loc(self.page, self.selector, index)
    async def count(self):
        n = count(self.page.html, self.selector.replace(':visible', ''), self.page.url)
        return n if self.index is None else int(self.index < n)
    async def click(self, **kw):
        self.page.clicks.append(self.selector if self.index is None else (self.selector, self.index))
        if self.page.on_click:self.page.on_click(self.selector, self.index)
    async def fill(self, text, **kw):
        self.page.fills.append(text)
        self.page.html = re.sub(r'(im-ui-textarea">)[^<]*(</textarea>)', lambda m: m.group(1) + text + m.group(2), self.page.html)
        if self.page.on_fill:self.page.on_fill(text)


class Page:
    """沟通页替身：DOM 读取在假 DOM 里执行夹具；记下点击、跳转。"""
    def __init__(self, html, url=CHAT_URL):
        self.html, self.url, self.clicks, self.gotos, self.reads, self.fills = html, url, [], [], [], []
        self.on_click = self.on_fill = None
        self._stealth_world = NS(evaluate=self._eval)
    def is_closed(self):return False
    async def _eval(self, expr):
        if expr == '1':return 1
        self.reads.append(expr)
        return evaluate(self.html, expr, self.url)
    def locator(self, selector):return Loc(self, selector)
    async def bring_to_front(self):pass
    async def goto(self, url, **kw):self.gotos.append(url)


def session_for(html, url=CHAT_URL):
    page = Page(html, url)
    acts, spent, navs = [], [], []
    async def act(kind, fn):
        acts.append(kind);return await fn()
    async def navigate(url):navs.append(url);page.url = url
    s = NS(page=page, context=NS(pages=[page]), platform='liepin', _act=act, navigate=navigate, spend_page_action=lambda kind, **kw: spent.append(kind), pacer=None)
    s.acts, s.spent, s.navs = acts, spent, navs
    return s


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    async def sleep(_):pass
    monkeypatch.setattr(lc.asyncio, 'sleep', sleep)


def opened(session, name):
    """select_chat_row 的替身：点开会话 = 换成点开后的夹具（真实点击走 session._act('click')，另有用例）。"""
    calls = []
    async def select(s, chat_id):
        calls.append(chat_id);s.page.html = fixture(name)
    return calls, select


async def test_rows_exclude_non_candidate(monkeypatch, liepin_readonly):
    # 控制方裁定：列表行上没有沟通职位，候选人和其他猎头在列表上分不出来，列表不过滤；行的 job_title 为空，主循环“行文字含岗位名才导入”不会导入猎聘行。
    # 点开后头部没有沟通职位（非候选人会话）按身份未核实放下，不会被当成候选人。
    s = session_for(fixture('chat_list.html'))
    rows = await lc.open_menu(s)
    assert [r['chat_id'] for r in rows] == [JIA, YI, BING, DING]
    assert [r['receiver'] for r in rows] == ['候选人甲', '候选人乙', '候选人丙', '猎头丁']
    assert [r['unread'] for r in rows] == [False, False, True, False]
    assert all(r['job_title'] == '' and r['new_greeting'] is False and set(r) == {'chat_id', 'text', 'receiver', 'job_title', 'unread', 'class_name', 'time', 'new_greeting', 'initiated'} and r['initiated'] is None for r in rows)
    assert all(re.fullmatch(lc.CHAT_ID_PATTERN, r['chat_id']) for r in rows)
    assert s.spent == ['scroll'] and not s.navs and not s.page.clicks  # 只滚动列表回顶部（计 1 次页面操作），不跳转、不点击
    calls, select = opened(s, 'chat_conv_no_job.html')
    monkeypatch.setattr(lc, 'select_chat_row', select)
    with pytest.raises(ChatSelectionUnavailable) as caught:await lc.open_conversation(s, DING, '猎头丁', '测试职位A')
    assert caught.value.diagnostics['stage'] == 'verify_identity' and caught.value.diagnostics['reason'] == 'header_identity_unverified'
    assert calls == [DING]
    from cloakup.selection_recovery import ISOLATABLE_REASONS
    assert 'header_identity_unverified' in ISOLATABLE_REASONS


async def test_open_verified_conversation(monkeypatch):
    s = session_for(fixture('chat_list.html'))
    lc.begin_list_round(s, 'r1')
    calls, select = opened(s, 'chat_read.html')
    monkeypatch.setattr(lc, 'select_chat_row', select)
    snap = await lc.open_conversation(s, JIA, '候选人甲', '测试职位A', reload_gate=lc.daily_reload_gate(NS(get=lambda *a: {}, put=lambda *a: None)))
    assert calls == [JIA] and snap['valid'] and snap['chat_id'] == JIA and snap['receiver'] == '候选人甲' and snap['job_title'] == '测试职位A'
    assert [(m['direction'], m['text']) for m in snap['messages']] == [('out', '你好，看了您的经历，方便聊聊吗？'), ('in', '可以的，请问工作地点在哪？'), ('out', '在上海，方便发一份简历吗？')]
    assert snap['editor_count'] == 1 and snap['editor_value'] == ''
    # 已经点开并核实的会话不再点第二次。
    again = await lc.open_conversation(s, JIA, '候选人甲', '测试职位A')
    assert calls == [JIA] and again['fingerprint'] == snap['fingerprint']
    lc.end_list_round(s)


async def test_header_job_still_loading_is_waited_for_not_set_aside_12_03(monkeypatch):
    # 12-03 现场（候选人 12）：点开会话后头部姓名先出来、“沟通职位”还是空的，消息区还在转圈；第一次读就按身份未核实放下，
    # 连续三轮都撞上这个时机，会话被放下。头部职位还空着时按“还在加载”有上限地再读，出来以后与岗位一致就照常核实通过。
    s = session_for(fixture('chat_list.html'))
    full = fixture('chat_read.html');loading = full.replace('<span>测试职位A</span>', '<span></span>')
    assert loading != full
    reads = []
    async def select(sess, chat_id):sess.page.html = loading
    monkeypatch.setattr(lc, 'select_chat_row', select)
    original = lc.read_conversation
    async def read(*a, **kw):
        reads.append(1)
        if len(reads) == 3:s.page.html = full   # 第 3 次读（点击后第 2 次）时职位画出来
        return await original(*a, **kw)
    monkeypatch.setattr(lc, 'read_conversation', read)
    snap = await lc.open_conversation(s, JIA, '候选人甲', '测试职位A')
    assert snap['valid'] and snap['job_title'] == '测试职位A' and len(reads) == 3


async def test_header_job_that_stays_empty_is_still_set_aside_after_bounded_reads(monkeypatch):
    # 头部职位一直空着：读满上限后照旧按身份未核实放下，不无限等；职位显示了但不是本岗位的，第一次读就放下。
    s = session_for(fixture('chat_list.html'))
    loading = fixture('chat_read.html').replace('<span>测试职位A</span>', '<span></span>')
    async def select(sess, chat_id):sess.page.html = loading
    monkeypatch.setattr(lc, 'select_chat_row', select)
    reads = []
    original = lc.read_conversation
    async def read(*a, **kw):reads.append(1);return await original(*a, **kw)
    monkeypatch.setattr(lc, 'read_conversation', read)
    with pytest.raises(ChatSelectionUnavailable) as caught:await lc.open_conversation(s, JIA, '候选人甲', '测试职位A')
    assert caught.value.diagnostics['reason'] == 'header_identity_unverified' and len(reads) == 1 + 5
    s2 = session_for(fixture('chat_list.html'));reads.clear()
    async def select2(sess, chat_id):sess.page.html = fixture('chat_read.html')
    monkeypatch.setattr(lc, 'select_chat_row', select2)
    with pytest.raises(ChatSelectionUnavailable) as caught:await lc.open_conversation(s2, JIA, '候选人甲', '别的职位')
    assert caught.value.diagnostics['header_jobs'] == ['测试职位A'] and len(reads) == 2


async def test_unread_row_open_refused(monkeypatch, liepin_readonly):
    s = session_for(fixture('chat_list.html'))
    calls, select = opened(s, 'chat_read.html')
    monkeypatch.setattr(lc, 'select_chat_row', select)
    with pytest.raises(ChatSelectionUnavailable) as caught:await lc.open_conversation(s, BING, '候选人丙', '测试职位A')
    assert caught.value.diagnostics == {'stage': 'readonly_guard', 'reason': 'readonly_unread', 'exception_type': None}
    rows = await lc.open_menu(s)
    with pytest.raises(ChatSelectionUnavailable) as caught:await lc.inspect_row(s, next(r for r in rows if r['chat_id'] == BING), '测试职位A')
    assert caught.value.diagnostics['reason'] == 'readonly_unread'
    assert calls == [] and s.page.clicks == []


async def test_select_rechecks_unread_on_the_page_before_clicking(liepin_readonly):
    # 第二道闸在点击前当场再读一次这一行：列表读完后才来的新消息同样不打开。
    s = session_for(fixture('chat_list.html'))
    with pytest.raises(ChatSelectionUnavailable) as caught:await lc.select_chat_row(s, BING)
    assert caught.value.diagnostics['reason'] == 'readonly_unread' and s.page.clicks == [] and s.acts == []
    with pytest.raises(SourcingError):await lc.select_chat_row(s, '12-0')


async def test_readonly_unread_is_isolatable_not_a_task_pause(tmp_path):
    from cloakup.account_execution import AccountExecution
    from cloakup.selection_recovery import ISOLATABLE_REASONS, failure
    from cloakup.storage import Database
    assert 'readonly_unread' in ISOLATABLE_REASONS
    account = AccountExecution(Database(tmp_path));account.set_task('task', ['case'], 'running')
    store = {'case': {'id': 'case'}}
    manager = NS(account_execution=account, cases=NS(load=lambda cid: dict(store[cid]), save=lambda c: store.__setitem__(c['id'], c)), persist=lambda job: None, event=lambda *a: None)
    job = {'id': 'run'}
    for _ in range(3):
        exc = ChatSelectionUnavailable('只读接入期间不打开有未读来信的会话', stage='readonly_guard', reason='readonly_unread')
        exc.chat_id = BING
        record = failure(manager, job, {'id': 'case'}, exc)
    assert record['status'] == 'deferred' and store['case']['deferred_chat_ids'] == [BING]
    assert next(m for m in account.members() if m['id'] == 'task')['status'] == 'running'


BOSS_SNAPSHOT_KEYS = {'valid', 'chat_id', 'receiver', 'job_title', 'header', 'messages', 'editor_count', 'editor_value', 'coverage', 'fingerprint'}
BOSS_MESSAGE_KEYS = {'platform_id', 'platform_control', 'direction', 'text', 'status', 'timestamp', 'resume_selector', 'attachment', 'resume', 'external_id'}


async def test_read_snapshot_shape_matches_boss():
    # 键名取自 boss_chat.SNAPSHOT_JS／MESSAGE_STATUS_JS（同步代码不分平台）。
    for key in (BOSS_SNAPSHOT_KEYS | BOSS_MESSAGE_KEYS) - {'fingerprint', 'external_id', 'status'}:assert re.search(r'[{,]\s*' + key + r'\b', bc.SNAPSHOT_JS), key
    assert 'status:' in bc.MESSAGE_STATUS_JS and 'status_evidence:' in bc.MESSAGE_STATUS_JS
    s = session_for(fixture('chat_read.html'))
    snap = await lc.read_conversation(s, JIA, '候选人甲', '测试职位A')
    assert set(snap) == BOSS_SNAPSHOT_KEYS | {'first_direction', 'first_time', 'header_info'}  # 12-07：头部的城市、年龄、学历、工作年限（header_info，只在本机分辨同姓的首聊记录）； 12-01 3a 设计 5.3：猎聘另带会话来源判定用的 first_direction；12-02 3b Task 6：最早一条消息的时间提示原文 first_time（不进消息和指纹）
    assert snap['first_time'] == '昨天 10:00' and all('first_time' not in m and m['timestamp'] == '' for m in snap['messages'])
    for m in snap['messages']:assert BOSS_MESSAGE_KEYS | {'card', 'resume_kind'} <= set(m) <= BOSS_MESSAGE_KEYS | {'status_evidence', 'card', 'resume_kind'}, m  # 12-08：简历是附件还是在线简历（resume_kind）
    assert all(m['platform_id'] == '' and m['external_id'].startswith('observed:') for m in snap['messages'])
    # external_id 与 BOSS 同一种内容哈希：同一会话、方向、正文、时间、附件 + 第几次出现。
    import json
    m = snap['messages'][0]
    basis = json.dumps([JIA, m['direction'], m['text'], m['timestamp'], m['attachment']], ensure_ascii=False)
    assert m['external_id'] == 'observed:' + hashlib.sha256((basis + '1').encode()).hexdigest()
    assert snap['fingerprint'] == hashlib.sha256(json.dumps(snap['messages'], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    # 时间是“昨天 10:00”这类相对说法，第二天会变：不进 external_id，免得同一条消息隔天被当成新消息。
    assert all(m['timestamp'] == '' for m in snap['messages'])
    # 系统提示（时间、沟通职位）不算消息；右侧面板不读。
    assert not any('沟通职位' in m['text'] for m in snap['messages'])


async def test_identity_mismatch_raises():
    s = session_for(fixture('chat_read.html'))
    with pytest.raises(ChatSelectionUnavailable) as caught:await lc.read_conversation(s, JIA, '候选人甲', '别的职位')
    assert caught.value.diagnostics['reason'] == 'header_identity_unverified' and caught.value.diagnostics['header_jobs'] == ['测试职位A']
    with pytest.raises(ChatSelectionUnavailable) as caught:await lc.read_conversation(s, JIA, '候选人乙', '测试职位A')
    assert caught.value.diagnostics['reason'] == 'header_identity_unverified'
    # 选中的行不是目标会话。
    with pytest.raises(ChatSelectionUnavailable) as caught:await lc.read_conversation(s, YI, '候选人甲', '测试职位A')
    assert caught.value.diagnostics['reason'] == 'selected_target_mismatch'
    # 头部和系统提示的沟通职位不一致：不认。
    html = fixture('chat_read.html').replace('<span>测试职位A</span></a></div></div>\n<div class="im-ui-message-item im-ui-message-item-wrapper time-continuous hasAvatar', '<span>测试职位B</span></a></div></div>\n<div class="im-ui-message-item im-ui-message-item-wrapper time-continuous hasAvatar', 1)
    assert '测试职位B' in html
    with pytest.raises(ChatSelectionUnavailable):await lc.read_conversation(session_for(html), JIA, '候选人甲', '测试职位A')
    # 右侧面板里的“沟通职位”不算：会话头部没有沟通职位就不认（非候选人会话）。
    data = await lc.read_conversation(session_for(fixture('chat_conv_no_job.html')), DING, '猎头丁', '测试职位A', required=False)
    assert data['valid'] is False and data['reason_code'] == 'header_identity_unverified'
    # 没点开会话（列表页）：详情没打开。
    data = await lc.read_conversation(session_for(fixture('chat_list.html')), JIA, '候选人甲', '测试职位A', required=False)
    assert data['valid'] is False and data['reason_code'] == 'detail_not_open'


async def test_read_receipt_only_own_node():
    s = session_for(fixture('chat_read.html'))
    snap = await lc.read_conversation(s, JIA, '候选人甲', '测试职位A')
    statuses = [(m['direction'], m['status'], (m.get('status_evidence') or {}).get('label')) for m in snap['messages']]
    # 上一条已读、本条未读：本条记为未读（送达未读），不借上一条的“已读”。
    assert statuses == [('out', 'read', '已读'), ('in', 'unverified', None), ('out', 'delivered', '未读')]
    # 本条自身没有已读状态节点：未核实，不借别的消息。
    html = fixture('chat_read.html').replace('<span class="im-ui-message-read-status">未读</span>', '')
    snap = await lc.read_conversation(session_for(html), JIA, '候选人甲', '测试职位A')
    assert snap['messages'][2]['status'] == 'unverified' and snap['messages'][0]['status'] == 'read'


async def test_send_once_disabled(liepin_readonly):
    touched = []
    session = NS(click=lambda *a: touched.append('click'), type_text=lambda *a, **k: touched.append('type'), _act=lambda *a: touched.append('act'))
    with pytest.raises(PlatformWriteDisabled) as caught:
        await lc.send_once(session, {'chat_id': JIA, 'receiver': '候选人甲', 'job_title': '测试职位A'}, '正文', {'fingerprint': 'f'}, pre_send=lambda: touched.append('claim'))
    assert classify(caught.value) == ('page', 'platform_write_disabled') and touched == []


async def test_unknown_dialog_pauses_page_level():
    from cloakup.workbench import error_needs_admin
    s = session_for(fixture('unknown_dialog.html'))
    with pytest.raises(SourcingError) as caught:await lc.open_menu(s)
    assert classify(caught.value) == ('page', 'unknown_dialog') and '温馨提示' in str(caught.value)
    assert error_needs_admin(caught.value)  # 页面级：暂停、不自动重启
    dialog = fixture('unknown_dialog.html')
    modal = dialog[dialog.index('<div class="ant-modal-root">'):dialog.index('</body>')]
    html = fixture('chat_read.html').replace('</body>', modal + '</body>')
    with pytest.raises(SourcingError) as caught:await lc.read_conversation(session_for(html), JIA, '候选人甲', '测试职位A')
    assert classify(caught.value) == ('page', 'unknown_dialog') and '温馨提示' in str(caught.value)


async def test_risk_and_login_on_chat_page_stop():
    from cloakup.access import PlatformRiskNotice
    stops = []
    s = session_for(fixture('risk_dialog.html'))
    s.manager, s.job = NS(platform_risk_stop=lambda job, notice, **kw: stops.append(notice)), {'id': 'run'}
    with pytest.raises(PlatformRiskNotice):await lc.open_menu(s)
    assert stops == ['违规']
    # 终审 Important 4（控制方裁定）：公告条只在首页排除；同样的提示条出现在沟通页上照常按风险提示即停。
    notice = fixture('home_notice.html')
    alert = notice[notice.index('<section'):notice.index('</section>') + len('</section>')]
    s = session_for(fixture('chat_list.html').replace('<header>', alert + '<header>'))
    s.manager, s.job, stops[:] = NS(platform_risk_stop=lambda job, notice, **kw: stops.append(notice)), {'id': 'run'}, []
    with pytest.raises(PlatformRiskNotice):await lc.open_menu(s)
    assert stops == ['违规']
    # 跳到登录页：页面级登录失效。
    s = session_for(fixture('login.html'), 'https://h.liepin.com/account/login')
    with pytest.raises(SourcingError) as caught:await lc.open_menu(s)
    assert classify(caught.value) == ('page', 'login_required')
    # 被挤下线的弹窗：同样是登录失效，不是看不懂的弹窗。
    kicked = fixture('chat_list.html').replace('</body>', '<div role="dialog" aria-modal="true"><div class="ant-modal-title">提示</div><div>您的账号已在其他设备登录</div></div></body>')
    with pytest.raises(SourcingError) as caught:await lc.open_menu(session_for(kicked))
    assert classify(caught.value) == ('page', 'login_required')
    # 11-29 审阅修复 A1b：标题或正文带可疑词（下线、风险、异常、警告等）的弹窗按风险提示即停，不当成登录失效或看不懂的弹窗等它自己恢复。
    for title, word in (('下线通知', '下线'), ('账号异常', '异常'), ('风险提示', '风险')):
        s = session_for(fixture('chat_list.html').replace('</body>', '<div role="dialog" aria-modal="true"><div class="ant-modal-title">' + title + '</div><div>请查看详情</div></div></body>'))
        s.manager, s.job, stops[:] = NS(platform_risk_stop=lambda job, notice, **kw: stops.append((notice, kw.get('source')))), {'id': 'run'}, []
        with pytest.raises(PlatformRiskNotice):await lc.open_menu(s)
        assert stops == [(word, 'surface')], title


async def test_recover_chat_selection_only_reads():
    s = session_for(fixture('chat_list.html'))
    assert (await lc.recover_chat_selection(s))['status'] == 'recovered'
    assert s.page.gotos == [] and s.page.clicks == []
    s = session_for(fixture('chat_list.html'), 'https://h.liepin.com/')
    result = await lc.recover_chat_selection(s)
    assert result['status'] == 'recovered' and s.navs == [CHAT_URL]
    s = session_for(fixture('login.html'), 'https://h.liepin.com/account/login')
    assert (await lc.recover_chat_selection(s)) == {'status': 'blocked', 'reason': 'login_required', 'requires_admin': True, 'page_reloaded': False}
    s = session_for(fixture('unknown_dialog.html'))
    assert (await lc.recover_chat_selection(s))['reason'] == 'unknown_dialog'


async def test_include_rows_and_round_cache_reuse():
    s = session_for(fixture('chat_list.html'))
    lc.begin_list_round(s, 'r1')
    rows = await lc.open_menu(s)
    reads = len(s.page.reads)
    again = await lc.open_menu(s)
    assert again == rows and len(s.page.reads) == reads + 1  # 本轮复用列表：只做登录、风险、弹窗检查这一次读取
    assert await lc.include_chat_rows(s, rows, [JIA]) == rows
    lc.end_list_round(s)


def test_daily_reload_gate_is_keyed_by_platform():
    saved = {}
    db = NS(get=lambda kind, key: saved[(kind, key)], put=lambda kind, key, doc: saved.__setitem__((kind, key), doc))
    def get(kind, key):
        if (kind, key) not in saved:raise FileNotFoundError
        return saved[(kind, key)]
    db.get = get
    gate = lc.daily_reload_gate(db, today=lambda: '2026-11-29')
    assert gate(JIA);gate.consume(JIA)
    assert not gate(JIA) and list(saved) == [(lc.RELOAD_KIND, JIA)] and lc.RELOAD_KIND != bc.RELOAD_KIND
    assert bc.daily_reload_gate(db, today=lambda: '2026-11-29')(JIA)  # BOSS 的键照旧，不受猎聘记录影响


def test_is_chat_page():
    assert lc.CHAT_URL == CHAT_URL and lc.is_chat_page(NS(url=CHAT_URL, is_closed=lambda: False))
    for url in ('https://h.liepin.com/', 'https://h.liepin.com/im/other', 'https://evil.test/im/showmsgnewpage', 'https://www.zhipin.com/web/chat/index'):
        assert not lc.is_chat_page(NS(url=url, is_closed=lambda: False)), url


def test_liepin_modules_have_no_write_clicks():
    # 静态守卫：猎聘页面模块（登记表除外）不点击、不输入发送类控件，也不点“立即沟通”“索要…”“超级聊聊”“同意”。
    root = Path(lc.__file__).parent
    files = [p for p in sorted(root.glob('liepin_*.py')) if p.name != 'liepin_selectors.py']
    assert {p.name for p in files} >= {'liepin_chat.py', 'liepin_access.py'}
    acting = re.compile(r'\.(click|dblclick|tap|fill|type|type_text|press|press_sequentially|check|select_option|set_input_files|dispatch_event|focus)\(|dispatchEvent|\.value\s*=')
    targets = re.compile(r"chat\.(send|editor|actions)|立即沟通|索要|超级聊聊|同意")
    for path in files:
        text = path.read_text(encoding='utf-8')
        for no, line in enumerate(text.splitlines(), 1):
            assert not (acting.search(line) and targets.search(line)), f'{path.name}:{no}: {line.strip()[:120]}'
        if path.name == 'liepin_chat.py':
            # 12-01 第 3a 批：沟通页可以输入、点发送和切标签，但只能对 _target 当场核对过的定位（或 select_chat_row 核对过的会话行）点击、输入。
            receivers = re.findall(r'(\w+)\.(?:click|fill|dblclick|tap|type|press|press_sequentially|check|select_option|set_input_files|dispatch_event|focus)\(', text)
            assert set(receivers) == {'loc', 'editor', 'button'}, receivers
            for no, line in enumerate(text.splitlines(), 1):
                if re.match(r'\s*(?:try:)?(loc|editor|button)\b[^=]*=[^=]', line):
                    assert '_target(' in line or line.strip() == "loc = page.locator(selector + ':visible')", f'{no}: {line.strip()[:120]}'
            assert text.count('page.locator(') == 3  # _target 的两种写法 + select_chat_row 的会话行
        assert not re.search(r"(?:locator|selector|registered)\(\s*['\"]chat\.(?:send|editor|actions)['\"]", text), path.name
        # 11-30 外联演练 Task 1：骨架采集的界面用词表（UI_VOCAB，只用来留下页面文字）可以含“立即沟通”，表外照常不许出现。
        if path.name == 'liepin_probe.py':text = re.sub(r'\nUI_VOCAB = \([^)]*\)', '', text)
        # 11-30 外联演练 Task 5b：找人页的“永不点击”用词表（NEVER_CLICK_WORDS，点击前核对用）和判断能否联系的按钮文字（CONTACTABLE，只读）可以含这些词。
        if path.name == 'liepin_search.py':text = re.sub(r"\nNEVER_CLICK_WORDS = \([^)]*\)|\nCONTACTABLE = '[^']*'", '', text)
        # 12-01 第 3a 批 Task 5：自动要简历未上线时的报错文字（AUTO_NOT_READY，只抛错，不点击）可以含“索要”。
        if path.name == 'liepin_requests.py':text = re.sub(r"\nAUTO_NOT_READY = '[^']*'", '', text)
        for word in ('立即沟通', '索要', '超级聊聊', '同意'):assert word not in text, (path.name, word)
        if path.name == 'liepin_requests.py':
            # 12-07 管理员：要简历转自动。只能点登记表里的 chat.ask_resume（会话工具栏的要简历按钮），不点别的定位。
            assert set(re.findall(r'(\w+)\.click\(', text)) == {'loc'} and set(re.findall(r"selector\('([\w.]+)'\)", text)) == {'chat.ask_resume', 'chat.ask_resume_confirm_ok'}, path.name
    # 页面脚本只读。
    for js in (lc.ROWS_JS, lc.RECOVERY_GUARD_JS, lc.LIST_SCROLL_JS, lc.SNAPSHOT_JS, lc.TABS_JS, lc.TARGET_JS):
        for word in ('click(', 'dispatchEvent', 'focus(', '.value=', 'innerHTML=', 'setAttribute', 'createElement', 'location.href=', 'reload(', 'fetch('):
            assert word not in js, word


def test_guard_script_uses_liepin_scripts():
    # 猎聘自己的检查脚本用猎聘的风险检查（排除常驻公告）和弹窗识别，不用 BOSS 的 RECOVERY_GUARD_JS；也不调 page_health。
    assert la.RISK_NOTICE_JS in lc.RECOVERY_GUARD_JS and la.RISK_FLASH_JS in lc.RECOVERY_GUARD_JS and la.STATE_JS in lc.RECOVERY_GUARD_JS
    text = Path(lc.__file__).read_text(encoding='utf-8')
    assert lc.RECOVERY_GUARD_JS != bc.RECOVERY_GUARD_JS and not re.search(r'import page_health|page_health\.|page_advisor\.|boss_chat import[^\n]*RECOVERY_GUARD_JS', text)


# ---- observe.py：猎聘页面的观察用猎聘的风险检查并带上弹窗状态；BOSS 的观察脚本一字不变 ----

def test_observe_script_boss_unchanged():
    from cloakup import boss_access
    from cloakup.observe import observe_script
    assert hashlib.sha256(observe_script(10).encode()).hexdigest() == 'a7ff4422eda6831efa81c331994420bdee781f2255eccf1ee941d5fe2bb1f253'
    assert hashlib.sha256(observe_script(220, 18000).encode()).hexdigest() == '18966747134e6804ba4ad2e7589b04887d30f75199a0fa217840108a0043de47'
    assert observe_script(10, access=boss_access) == observe_script(10)
    js = observe_script(10, access=la)
    assert la.RISK_NOTICE_JS in js and la.RISK_FLASH_JS in js and '...(' + la.STATE_JS + ')' in js


async def test_observe_picks_scripts_by_page_platform(monkeypatch, liepin_adapter):
    from cloakup import dom_reader, sourcing_platform as sp
    from cloakup.browser import BrowserSession
    from cloakup.config import BrowserConfig, PacingConfig
    from cloakup.observe import observe_script
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(liepin_adapter, access=la))
    seen = []
    async def read_dom(page, expr, **kw):
        seen.append(expr)
        return {'url': page.url, 'title': '', 'elements': [], 'total': 0, 'text': '', 'textLen': 0, 'challenge': [], 'risk_notice': None, 'risk_flash': None}
    monkeypatch.setattr(dom_reader, 'read_dom', read_dom)
    b = BrowserSession(BrowserConfig(profile_dir='x'), PacingConfig())
    async def loaded(*a, **k):pass
    for url, expected in ((CHAT_URL, observe_script(b.max_elements, 3500, access=la)), ('https://www.zhipin.com/web/chat/index', observe_script(b.max_elements, 3500))):
        b.page = NS(url=url, wait_for_load_state=loaded, _stealth_world=NS(), frames=[])
        await b.observe(False)
        assert seen[-1] == expected, url


def test_liepin_observe_raw_has_dialog_state():
    # 在假 DOM 里只跑合进观察结果的那一段：看不懂的弹窗、兜底提醒有值，常驻公告不算风险。
    state = evaluate(fixture('unknown_dialog.html'), la.STATE_JS, CHAT_URL)
    assert state == {'unknown_dialog': '温馨提示', 'login_notice': False, 'risk_suspect': None}


async def test_chat_guard_reports_unknown_dialog_on_liepin_only(monkeypatch, liepin_adapter):
    # 修正轮 1：暂停期间的只读复查（autopilot._chat_guard）在猎聘页面上读出看不懂的弹窗；弹窗不在、列表正常返回 None。
    from cloakup import autopilot as ap, sourcing_platform as sp
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(liepin_adapter, chat=lc, access=la))
    assert await ap._chat_guard(session_for(fixture('unknown_dialog.html'))) == 'unknown_dialog'
    assert await ap._chat_guard(session_for(fixture('chat_list.html'))) is None
    s = session_for(fixture('chat_list.html'));s.page.reads.clear()
    await ap._chat_guard(s)
    assert s.page.clicks == [] and s.page.gotos == [] and s.navs == []


async def test_read_conversation_guard_checks_login_and_challenge():
    # 11-29 猎聘第 2 批终审 Minor 9：读会话那一次读取里的检查与列表检查同样看登录（密码框、登录页地址）和平台验证。
    login = fixture('chat_read.html').replace('</body>', '<form><input type="password" name="pw"></form></body>')
    with pytest.raises(SourcingError) as caught:await lc.read_conversation(session_for(login), JIA, '候选人甲', '测试职位A')
    assert classify(caught.value) == ('page', 'login_required')
    captcha = fixture('chat_read.html').replace('</body>', '<div class="geetest-captcha-box" style="width:10px;height:10px">请完成安全验证</div></body>')
    with pytest.raises(SourcingError) as caught:await lc.read_conversation(session_for(captcha), JIA, '候选人甲', '测试职位A')
    assert classify(caught.value) == ('page', 'verification_required')


# ---- 12-01 猎聘第 3a 批 Task 2：沟通页写入（替身适配 writes_enabled=True；真适配在任务 7 之前仍只读）----

@pytest.fixture
def writable(monkeypatch):
    monkeypatch.setattr(lc, '_writes_enabled', lambda: True)


@pytest.fixture
def readonly(monkeypatch):
    monkeypatch.setattr(lc, '_writes_enabled', lambda: False)


BINDING = {'chat_id': BING, 'receiver': '候选人丙', 'job_title': '测试职位A'}
TEXT = '工作地点在上海，方便的话发一份简历？'


AVATAR = '<div class="userAvatar"><div><div class="im-ui-avatar"></div></div></div>'


def bubble(text, *, out=True, status='未读', sending=False, avatar=True):
    """一条消息（结构同 chat_inbound.html）：我方带 im-ui-message-item-send、已读状态和发送中图标；对方（合成，待核实）都没有。两边都有头像。"""
    extra = ('<svg class="im-ui-message-item-loadingicon im-ui-message-item-loadingicon-send' + ('' if sending else ' hide') + '"><g></g></svg>'
             '<span class="im-ui-message-read-status' + (' im-ui-message-item-opposite-readed' if status == '已读' else '') + '">' + status + '</span>') if out else ''
    return ('<div class="im-ui-message-item im-ui-message-item-wrapper time-continuous hasAvatar consequence im-ui-message-item-impro"><div class="im-ui-system-tip format-time">今天 11:00</div>'
            '<div class="im-ui-message-item-body' + (' im-ui-message-item-send' if out else '') + '">' + (AVATAR if avatar else '') + '<div class="im-ui-message-item-content-wrap"><div class="im-ui-message-item-normal-message-wrapper"><div>'
            '<div class="im-ui-txt' + (' send' if out else '') + '"><div class="im-ui-txt-content"><div class="text">' + text + '</div></div></div></div>'
            '<div class="im-ui-message-item-extra-info">' + extra + '</div></div></div></div></div>\n')


def add(page, html):page.html = page.html.replace('<!--NEW-->', html + '<!--NEW-->', 1)


async def test_unread_row_opens_when_writes_enabled(monkeypatch, writable):
    # 12-01 3a 设计 5.4：可写时解除“未读行不打开”的保护（与 BOSS 一致：打开后候选人看到已读）。
    s = session_for(fixture('chat_list.html'))
    calls, select = opened(s, 'chat_inbound.html')
    monkeypatch.setattr(lc, 'select_chat_row', select)
    snap = await lc.open_conversation(s, BING, '候选人丙', '测试职位A')
    assert calls == [BING] and snap['valid'] and snap['chat_id'] == BING
    s = session_for(fixture('chat_list.html'))
    calls, select = opened(s, 'chat_inbound.html')
    monkeypatch.setattr(lc, 'select_chat_row', select)
    rows = await lc.open_menu(s)
    identity = await lc.inspect_row(s, next(r for r in rows if r['chat_id'] == BING), '测试职位A')
    assert calls == [BING] and identity['chat_id'] == BING
    # 点开后行上仍带未读标记（网站还没来得及改）：可写时同样认。
    html = fixture('chat_inbound.html').replace('%22unread%22%3Afalse%2C%22to_imid%22%3A%222222', '%22unread%22%3Atrue%2C%22to_imid%22%3A%222222', 1)
    assert (await lc.read_conversation(session_for(html), BING, '候选人丙', '测试职位A'))['valid']


async def test_unread_row_still_refused_when_read_only(monkeypatch, readonly):
    s = session_for(fixture('chat_list.html'))
    with pytest.raises(ChatSelectionUnavailable) as caught:await lc.select_chat_row(s, BING)
    assert caught.value.diagnostics['reason'] == 'readonly_unread' and s.page.clicks == []
    calls, select = opened(s, 'chat_inbound.html')
    monkeypatch.setattr(lc, 'select_chat_row', select)
    with pytest.raises(ChatSelectionUnavailable) as caught:await lc.open_conversation(s, BING, '候选人丙', '测试职位A')
    assert caught.value.diagnostics['reason'] == 'readonly_unread' and calls == []
    # 点开后行上仍带未读标记：只读时照旧不认。
    html = fixture('chat_inbound.html').replace('%22unread%22%3Afalse%2C%22to_imid%22%3A%222222', '%22unread%22%3Atrue%2C%22to_imid%22%3A%222222', 1)
    assert (await lc.read_conversation(session_for(html), BING, '候选人丙', '测试职位A', required=False))['reason_code'] == 'readonly_unread'


async def test_snapshot_marks_direction_read_and_first_direction(writable):
    s = session_for(fixture('chat_inbound.html'))
    snap = await lc.read_conversation(s, BING, '候选人丙', '测试职位A')
    assert [(m['direction'], m['status'], m['card']) for m in snap['messages']] == [('in', 'unverified', False), ('out', 'read', False)]
    assert snap['first_direction'] == 'in'
    # 发送中图标没带 hide：还没发完（sending）；非文字气泡记 card；系统提示（时间、沟通职位）不计入。
    add(s.page, bubble('还在发', sending=True))
    add(s.page, bubble('x', out=False).replace('<div class="im-ui-txt"><div class="im-ui-txt-content"><div class="text">x</div></div></div>', '<div class="im-ui-card-message"><span>卡片</span></div>'))
    # 12-01 审阅修复 2：不带 -send、也没有头像的气泡（平台卡片、系统气泡）看不出是谁发的：unknown，不当成候选人来信。
    add(s.page, bubble('x', out=False, avatar=False).replace('<div class="im-ui-txt"><div class="im-ui-txt-content"><div class="text">x</div></div></div>', '<div class="im-ui-card-message"><span>平台卡片</span></div>'))
    snap = await lc.read_conversation(s, BING, '候选人丙', '测试职位A')
    assert [(m['direction'], m['status'], m['card']) for m in snap['messages'][2:]] == [('out', 'sending', False), ('in', 'unverified', True), ('unknown', 'unverified', True)]
    # 最早一条看不出方向：first_direction 为 None（任务 3 按读不出放下）。
    html = fixture('chat_inbound.html').replace('<div class="im-ui-message-item-body"><div class="userAvatar">', '<div class="im-ui-message-item-body"><div class="no-avatar">', 1)
    snap = await lc.read_conversation(session_for(html), BING, '候选人丙', '测试职位A')
    assert snap['messages'][0]['direction'] == 'unknown' and snap['first_direction'] is None
    # 最早一条是我方：first_direction 为 out（管理员手动发起的会话由任务 3 判定）。
    snap = await lc.read_conversation(session_for(fixture('chat_read.html')), JIA, '候选人甲', '测试职位A')
    assert snap['first_direction'] == 'out'


def send_session(html=None):
    s = session_for(html or fixture('chat_inbound.html'))
    s.page.html = s.page.html.replace('<span>发送</span></button>', '<span>发送</span></button>')
    def on_fill(text):
        s.page.html = s.page.html.replace('im-ui-basic-send-btn ant-im-teno-btn" disabled=""', 'im-ui-basic-send-btn ant-im-teno-btn"') if text else s.page.html
    s.page.on_fill = on_fill
    return s


def on_send(s, html):
    def click(selector, index):
        if 'im-ui-basic-send-btn' in selector:
            s.page.html = re.sub(r'(im-ui-textarea">)[^<]*(</textarea>)', r'\1\2', s.page.html);add(s.page, html)
    s.page.on_click = click


async def test_send_types_once_clicks_once_and_returns_receipt(writable):
    s = send_session()
    before = await lc.read_conversation(s, BING, '候选人丙', '测试职位A')
    on_send(s, bubble(TEXT))
    claims = []
    receipt = await lc.send_once(s, BINDING, TEXT, before, pre_send=lambda: claims.append(1) or True)
    assert s.page.fills == [TEXT] and claims == [1]
    assert s.page.clicks == [lc.selector('chat.send') + ':visible'] and s.acts == ['type', 'click']
    assert receipt['delivery_status'] in ('delivered', 'read') and receipt['delivery_status'] == 'delivered' and receipt['status_evidence'] == {'label': '未读', 'scope': 'message'}
    after = await lc.read_conversation(s, BING, '候选人丙', '测试职位A')
    assert receipt['message_id'] == after['messages'][-1]['external_id'] and after['messages'][-1]['text'] == TEXT and receipt['chat_id'] == BING


async def test_send_aborts_when_conversation_changes_before_click(writable):
    # 12-01 3a Review Focus 2：输入后、点发送前候选人又来一条（指纹变化）→ 不点发送，删掉自己打的字，不留草稿。
    s = send_session()
    before = await lc.read_conversation(s, BING, '候选人丙', '测试职位A')
    def on_fill(text):
        s.page.html = s.page.html.replace('im-ui-basic-send-btn ant-im-teno-btn" disabled=""', 'im-ui-basic-send-btn ant-im-teno-btn"')
        if text and '又来一条' not in s.page.html:add(s.page, bubble('又来一条', out=False))
    s.page.on_fill = on_fill
    with pytest.raises(bc.SendAborted) as caught:await lc.send_once(s, BINDING, TEXT, before, pre_send=lambda: True)
    assert caught.value.reason == 'reply_during_typing' and caught.value.typed and caught.value.cleared
    assert s.page.fills == [TEXT, ''] and not any('im-ui-basic-send-btn' in str(c) for c in s.page.clicks)


async def test_typing_timeout_is_not_sent_and_own_partial_text_is_removed_12_23(writable):
    # 12-23 BOSS 现场的同一问题：打字阶段超时一定没点发送，记未发送、删掉自己打了一半的字，不记回执不明。
    s = send_session()
    before = await lc.read_conversation(s, BING, '候选人丙', '测试职位A')
    real = s._act
    async def act(kind, fn):
        if s.page.fills:return await real(kind, fn)
        s.page.fills.append('partial')
        s.page.html = re.sub(r'(im-ui-textarea">)[^<]*(</textarea>)', lambda m: m.group(1) + TEXT[:4] + m.group(2), s.page.html)
        raise TimeoutError()
    s._act = act
    with pytest.raises(bc.SendAborted) as caught:await lc.send_once(s, BINDING, TEXT, before, pre_send=lambda: True)
    assert (caught.value.reason, caught.value.typed, caught.value.cleared) == ('typing_failed', True, True)
    assert s.page.fills == ['partial', ''] and s.page.clicks == []


async def test_send_without_matching_bubble_is_unknown(writable):
    # 12-01 3a Review Focus 3：点了发送，新出现的我方消息文字与输入不同（平台过滤或截断）→ 不算回执，返回 None；只点一次，不重发。
    s = send_session()
    before = await lc.read_conversation(s, BING, '候选人丙', '测试职位A')
    on_send(s, bubble(TEXT[:6]))
    assert await lc.send_once(s, BINDING, TEXT, before, pre_send=lambda: True) is None
    assert [c for c in s.page.clicks if 'im-ui-basic-send-btn' in str(c)] == [lc.selector('chat.send') + ':visible'] and s.page.fills == [TEXT]
    # 文字相同但还在发送中（图标没隐藏）：同样不算回执。
    s = send_session()
    before = await lc.read_conversation(s, BING, '候选人丙', '测试职位A')
    on_send(s, bubble(TEXT, sending=True))
    assert await lc.send_once(s, BINDING, TEXT, before, pre_send=lambda: True) is None


async def test_send_refuses_draft_two_editors_or_pre_send_false(writable):
    for case in ('draft', 'two_editors', 'pre_send'):
        html = fixture('chat_inbound.html')
        if case == 'draft':html = html.replace('im-ui-textarea"></textarea>', 'im-ui-textarea">人工草稿</textarea>')
        s = send_session(html)
        before = await lc.read_conversation(s, BING, '候选人丙', '测试职位A')
        if case == 'two_editors':s.page.html = s.page.html.replace('</textarea></div>', '</textarea><textarea class="ant-im-input im-ui-textarea"></textarea></div>', 1)
        with pytest.raises(bc.SendAborted) as caught:await lc.send_once(s, BINDING, TEXT, before, pre_send=lambda case=case: case != 'pre_send')
        assert caught.value.reason == {'draft': 'existing_draft', 'two_editors': 'changed_before_typing', 'pre_send': 'not_authorized'}[case], case
        assert not any('im-ui-basic-send-btn' in str(c) for c in s.page.clicks), case
        if case == 'pre_send':assert caught.value.typed and caught.value.cleared and s.page.fills == [TEXT, '']
        else:assert s.page.fills == [] and not caught.value.typed, case


async def test_send_disabled_when_read_only(readonly):
    s = send_session()
    with pytest.raises(PlatformWriteDisabled):await lc.send_once(s, BINDING, TEXT, {'fingerprint': 'f', 'messages': []}, pre_send=lambda: True)
    assert s.page.fills == [] and s.page.clicks == [] and s.acts == []


async def test_never_click_targets_are_forbidden(writable):
    # 12-01 3a 全局约束：切换沟通职位、索要手机、索要微信、超级聊聊、推荐职位、图片上传永不点击。
    from cloakup import liepin_selectors as ls
    never = ('chat.switch_job', 'chat.ask_phone', 'chat.ask_wechat', 'chat.super_chat', 'chat.recommend', 'chat.upload')
    assert lc.CLICKABLE == {'chat.row', 'chat.tab', 'chat.editor', 'chat.send'}
    page = Page(fixture('chat_inbound.html'))
    for name in never:
        entry = ls.ENTRIES[name]
        assert entry.get('forbidden') and entry['use'] == 'send' and not entry.get('click') and entry['page'] == 'chat', name
        assert count(fixture('chat_inbound.html'), entry['selector']) >= 1, name
        with pytest.raises(SourcingError):await lc._target(page, name)
        # 页面脚本层：哪怕定位写法指到它（或它里面），也判为不安全。
        info = evaluate(page.html, '(' + lc.TARGET_JS + ')(' + json.dumps(entry['selector']) + ',0,' + json.dumps(ls.CHAT_FORBIDDEN) + ',' + json.dumps(ls.CHAT_NEVER_CLICK_WORDS, ensure_ascii=False) + ')', CHAT_URL)
        assert info['safe'] is False, name
    for name in ('chat.editor', 'chat.send'):
        loc, info = await lc._target(page, name)
        assert loc is not None and info['safe'] is True, name
    assert page.clicks == []


def tab_session(start, views):
    """标签切换替身：点第 i 个标签换成 views[i] 的夹具（真实页面上是两次普通点击，不跳转）。"""
    s = session_for(start)
    def click(selector, index):
        if 'ant-im-segmented-item' in selector and index in views:s.page.html = views[index]
    s.page.on_click = click
    return s


def greeting_rows(*rows):
    page = fixture('chat_greeting_tab.html')
    lst = fixture('chat_list.html')
    found = [re.search(r'<div class="im-ui-contact-info"><div class="im-ui-contact-list-item[^>]*' + chat_id + r'.*?</p></div></div></div></div>', lst).group(0) for chat_id in rows]
    return page.replace('<!--GREETING_ROWS-->', ''.join(found)).replace('<div class="nest-result"><div class="nest-result-img"><img src="https://concat.lietou-static.com/fe-im-pc/v6/images/empty.X.X.png" height="160"></div><div class="nest-result-text">暂无会话</div></div></div></div></div>', '</div></div></div>', 1) if rows else page


async def test_new_greeting_rows_are_flagged(writable):
    # 12-01 3a 设计 5.3：只从“新招呼”标签里取要打开的会话。读完点回“全部”（两次点击，计页面操作，不跳转）。
    s = tab_session(fixture('chat_list.html'), {1: greeting_rows(BING), 0: fixture('chat_list.html')})
    lc.begin_list_round(s, 'r1')
    rows = await lc.open_menu(s)
    assert {r['chat_id']: r['new_greeting'] for r in rows} == {JIA: False, YI: False, BING: True, DING: False}
    assert [c[1] for c in s.page.clicks] == [1, 0] and s.acts == ['click', 'click'] and not s.navs
    # 本轮再读：用缓存的标记，不再点标签。
    again = await lc.open_menu(s)
    assert again == rows and len(s.page.clicks) == 2
    lc.end_list_round(s)
    # “新招呼”为空（任务 0 现场：全部的行还在 DOM 里但不可见）：一个都不标。
    s = tab_session(fixture('chat_list.html'), {1: fixture('chat_greeting_tab.html'), 0: fixture('chat_list.html')})
    rows = await lc.open_menu(s)
    assert not any(r['new_greeting'] for r in rows) and len(rows) == 4 and [c[1] for c in s.page.clicks] == [1, 0]
    # 上次停在“新招呼”上：先点回“全部”再读行。
    s = tab_session(greeting_rows(BING), {1: greeting_rows(BING), 0: fixture('chat_list.html')})
    rows = await lc.open_menu(s)
    assert [r['chat_id'] for r in rows] == [JIA, YI, BING, DING] and [r['new_greeting'] for r in rows] == [False, False, True, False]
    # 只读平台：不点标签，一律 False（第 2 批行为）。
    lc._writes_enabled = lambda: False
    s = tab_session(fixture('chat_list.html'), {1: greeting_rows(BING), 0: fixture('chat_list.html')})
    assert not any(r['new_greeting'] for r in await lc.open_menu(s)) and s.page.clicks == []


async def test_new_greeting_tab_missing_imports_nothing(writable):
    # 12-01 3a Review Focus 4：“新招呼”标签不在或点不开 → 不导入新会话、不报页面级问题。
    lst = fixture('chat_list.html')
    missing = re.sub(r'<label class="ant-im-segmented-item"><input class="ant-im-segmented-item-input" type="radio"><div class="ant-im-segmented-item-label" title="新招呼">新招呼</div></label>', '', lst)
    assert '新招呼' not in missing
    s = tab_session(missing, {})
    rows = await lc.open_menu(s)
    assert len(rows) == 4 and not any(r['new_greeting'] for r in rows) and s.page.clicks == []
    # 点了没反应（一直停在“全部”）：有上限地等，然后放弃，不点回。
    s = tab_session(lst, {})
    rows = await lc.open_menu(s)
    assert len(rows) == 4 and not any(r['new_greeting'] for r in rows) and [c[1] for c in s.page.clicks] == [1]
    # 页面操作余量不够两次点击：不点。
    s = tab_session(lst, {1: greeting_rows(BING), 0: lst});s.page_budget_headroom = lambda need: False
    assert not any(r['new_greeting'] for r in await lc.open_menu(s)) and s.page.clicks == []


def initiated_rows(*rows):
    """“我发起的”标签下的样子（合成，待核实：没有采到真实页面，按与“新招呼”相同的结构——选中态换到第三个标签、可见的行同构——写）。"""
    page = greeting_rows(*rows)
    marked = 'ant-im-segmented-item ant-im-segmented-item-selected"><input class="ant-im-segmented-item-input" type="radio" checked=""><div class="ant-im-segmented-item-label" title="'
    plain = 'ant-im-segmented-item"><input class="ant-im-segmented-item-input" type="radio"><div class="ant-im-segmented-item-label" title="'
    assert marked + '新招呼"' in page and plain + '我发起的"' in page
    return page.replace(marked + '新招呼"', plain + '新招呼"').replace(plain + '我发起的"', marked + '我发起的"')


async def test_reads_greeting_and_initiated_tabs_in_one_pass(writable):
    # 12-02 第 3b 批 Task 6（设计 4.2）：调用方要求时同一趟读“新招呼”和“我发起的”，三次点击（新招呼 → 我发起的 → 全部），不跳转；行上分别标 new_greeting、initiated。
    lst = fixture('chat_list.html')
    s = tab_session(lst, {1: greeting_rows(BING), 2: initiated_rows(YI), 0: lst})
    lc.begin_list_round(s, 'r1')
    rows = await lc.open_menu(s, initiated=True)
    assert [c[1] for c in s.page.clicks] == [1, 2, 0] and s.acts == ['click'] * 3 and not s.navs
    assert [r['chat_id'] for r in rows if r['initiated']] == [YI] and [r['chat_id'] for r in rows if r['new_greeting']] == [BING]
    # 本轮再读（另一个岗位）：用缓存的标记，不再点标签。
    assert await lc.open_menu(s, initiated=True) == rows and len(s.page.clicks) == 3
    lc.end_list_round(s)
    # “我发起的”为空：一个都不标 initiated，“新招呼”照常。
    s = tab_session(lst, {1: greeting_rows(BING), 2: initiated_rows(), 0: lst})
    rows = await lc.open_menu(s, initiated=True)
    assert not any(r['initiated'] for r in rows) and [r['chat_id'] for r in rows if r['new_greeting']] == [BING] and [c[1] for c in s.page.clicks] == [1, 2, 0]
    # 点“我发起的”没反应：有上限地等，放弃这个标签，仍点回“全部”，“新招呼”的结果保留。
    s = tab_session(lst, {1: greeting_rows(BING), 0: lst})
    rows = await lc.open_menu(s, initiated=True)
    assert not any(r['initiated'] for r in rows) and [r['chat_id'] for r in rows if r['new_greeting']] == [BING] and [c[1] for c in s.page.clicks] == [1, 2, 0]


async def test_initiated_tab_skipped_without_pending_first_contacts(writable):
    # 12-02 第 3b 批 Task 6：调用方没要求（没有未对上的首聊记录、没放开自动首聊）时不点“我发起的”，仍是 3a 的两次点击。
    lst = fixture('chat_list.html')
    s = tab_session(lst, {1: greeting_rows(BING), 2: initiated_rows(YI), 0: lst})
    rows = await lc.open_menu(s)
    assert [c[1] for c in s.page.clicks] == [1, 0] and not any(r['initiated'] for r in rows) and [r['chat_id'] for r in rows if r['new_greeting']] == [BING]
    # 余量够两次、不够三次点击：这一趟要三次，两个标签都不读（不退成只读“新招呼”）。
    s = tab_session(lst, {1: greeting_rows(BING), 2: initiated_rows(YI), 0: lst});asked = []
    s.page_budget_headroom = lambda need: asked.append(need) or need <= 2
    rows = await lc.open_menu(s, initiated=True)
    assert s.page.clicks == [] and asked == [3] and not any(r['initiated'] or r['new_greeting'] for r in rows)
    # 页面上没有“我发起的”标签：只读“新招呼”（两次点击）。
    gone = lst.replace('<label class="ant-im-segmented-item"><input class="ant-im-segmented-item-input" type="radio"><div class="ant-im-segmented-item-label" title="我发起的">我发起的</div></label>', '')
    assert '我发起的' not in gone
    s = tab_session(gone, {1: greeting_rows(BING), 0: gone})
    rows = await lc.open_menu(s, initiated=True)
    assert [c[1] for c in s.page.clicks] == [1, 0] and not any(r['initiated'] for r in rows) and [r['chat_id'] for r in rows if r['new_greeting']] == [BING]
    # 只读平台：不点标签。
    lc._writes_enabled = lambda: False
    s = tab_session(lst, {1: greeting_rows(BING), 2: initiated_rows(YI), 0: lst})
    assert not any(r['initiated'] for r in await lc.open_menu(s, initiated=True)) and s.page.clicks == []


async def test_initiated_is_none_when_the_tab_was_not_read(writable):
    # 12-02 Task 6 复核修复第 2 轮：调用方要分清“读了‘我发起的’、这一行不在里面”（False）和“这一轮没读成”（None：没要求、余量不够、标签不在、点了没画出来、出错），
    # 没读成的轮次不能据此决定首聊记录接不接手。
    lst = fixture('chat_list.html')
    views = {1: greeting_rows(BING), 2: initiated_rows(YI), 0: lst}
    rows = await lc.open_menu(tab_session(lst, views), initiated=True)
    assert {r['chat_id']: r['initiated'] for r in rows} == {JIA: False, YI: True, BING: False, DING: False}
    rows = await lc.open_menu(tab_session(lst, {1: greeting_rows(BING), 2: initiated_rows(), 0: lst}), initiated=True)
    assert all(r['initiated'] is False for r in rows)  # 读了，是空的
    assert all(r['initiated'] is None for r in await lc.open_menu(tab_session(lst, views)))  # 没要求
    s = tab_session(lst, views);s.page_budget_headroom = lambda need: need <= 2
    assert all(r['initiated'] is None for r in await lc.open_menu(s, initiated=True))  # 余量不够
    assert all(r['initiated'] is None for r in await lc.open_menu(tab_session(lst, {1: greeting_rows(BING), 0: lst}), initiated=True))  # 点了没画出来
    gone = lst.replace('<label class="ant-im-segmented-item"><input class="ant-im-segmented-item-input" type="radio"><div class="ant-im-segmented-item-label" title="我发起的">我发起的</div></label>', '')
    assert all(r['initiated'] is None for r in await lc.open_menu(tab_session(gone, {1: greeting_rows(BING), 0: gone}), initiated=True))  # 标签不在
    def boom(selector, index):raise TimeoutError('click intercepted')
    s = tab_session(lst, {});s.page.on_click = boom
    assert all(r['initiated'] is None for r in await lc.open_menu(s, initiated=True))  # 出错
    # 本轮缓存：读成了的标记照样复用。
    s = tab_session(lst, views);lc.begin_list_round(s, 'r9');first = await lc.open_menu(s, initiated=True)
    assert await lc.open_menu(s, initiated=True) == first and [r['initiated'] for r in first] == [False, True, False, False];lc.end_list_round(s)


def test_initiated_row_importable_only_with_pending_record():
    # 12-02 第 3b 批 Task 6：“我发起的”里的行只有调用方按未对上的首聊记录预筛通过（pending_first_contact）才可导入；本模块不看岗位记录。
    case = {'job': {'label': '测试职位A'}}
    assert lc.importable(case, {'initiated': True, 'pending_first_contact': True}) and not lc.importable(case, {'initiated': True})
    for row in ({'pending_first_contact': True}, {'initiated': False, 'pending_first_contact': True}, {'initiated': 1, 'pending_first_contact': True}, {'initiated': True, 'pending_first_contact': 1}):
        assert lc.importable(case, row) is False, row
    assert lc.importable(case, {'new_greeting': True, 'initiated': False}) is True


async def test_rows_carry_the_shown_time(writable):
    # 12-02 第 3b 批 Task 6：行上的时间原文（预筛用：明显早于首聊记录的行不打开）。
    rows = await lc.open_menu(session_for(fixture('chat_list.html')))
    assert [r['time'] for r in rows] == ['昨天', '11月27日', '10:05', '09:40']


def test_importable_boss_unchanged_liepin_by_tab():
    case = {'job': {'label': '测试职位A'}}
    assert bc.importable(case, {'text': '候选人 测试职位A 10:00'}) and not bc.importable(case, {'text': '候选人 别的'})
    assert lc.importable(case, {'new_greeting': True}) is True
    for row in ({'new_greeting': False}, {}, {'text': '测试职位A'}, {'new_greeting': 1}):assert lc.importable(case, row) is False, row


async def test_tab_click_errors_do_not_escape(writable):
    # 12-01 审阅修复 1：标签点不开（点击超时、被浮层挡住）→ 本轮不导入、不报错，已接手会话照常；回复后取消选中失败只返回 False。
    from cloakup.access import PlatformRiskNotice
    def boom(selector, index):raise TimeoutError('click intercepted')
    s = tab_session(fixture('chat_list.html'), {});s.page.on_click = boom
    rows = await lc.open_menu(s)
    assert len(rows) == 4 and not any(r['new_greeting'] for r in rows)
    s = tab_session(fixture('chat_inbound.html'), {});s.page.on_click = boom
    assert await lc.release_selection(s) is False
    # 目标不安全（_target 抛 SourcingError）同样只放下。
    async def unsafe(page, name, nth=None):raise SourcingError('沟通页目标落在永不点击的按钮上')
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(lc, '_target', unsafe)
        assert not any(r['new_greeting'] for r in await lc.open_menu(tab_session(fixture('chat_list.html'), {})))
        assert await lc.release_selection(tab_session(fixture('chat_inbound.html'), {})) is False
    # 风险提示和页面级问题照常抛出。
    for exc in (PlatformRiskNotice('违规'), SourcingError('登录失效', error_level='page', error_code='login_required')):
        def stop(selector, index, exc=exc):raise exc
        s = tab_session(fixture('chat_list.html'), {});s.page.on_click = stop
        with pytest.raises(type(exc)):await lc.open_menu(s)
        s = tab_session(fixture('chat_inbound.html'), {});s.page.on_click = stop
        with pytest.raises(type(exc)):await lc.release_selection(s)


async def test_release_selection_returns_to_no_conversation(writable):
    # 12-01 任务 0：点“新招呼”再点回“全部”，会话区回到“未选中会话”（两次普通点击，不耗整页跳转）。
    s = tab_session(fixture('chat_inbound.html'), {1: fixture('chat_greeting_tab.html'), 0: fixture('chat_list.html')})
    assert await lc.release_selection(s) is True
    assert [c[1] for c in s.page.clicks] == [1, 0] and s.acts == ['click', 'click'] and not s.navs and not s.page.gotos
    # 本来就没选中：什么都不点。
    s = tab_session(fixture('chat_list.html'), {})
    assert await lc.release_selection(s) is True and s.page.clicks == []
    # 没有标签可切：什么都不做，返回 False。
    html = re.sub(r'<label class="ant-im-segmented-item"><input class="ant-im-segmented-item-input" type="radio"><div class="ant-im-segmented-item-label" title="新招呼">新招呼</div></label>', '', fixture('chat_inbound.html'))
    s = tab_session(html, {})
    assert await lc.release_selection(s) is False and s.page.clicks == []


def test_import_mismatch_only_for_a_readable_other_job():
    # 12-01 3a 终审 I1：只有“姓名对得上、头部只有一个沟通职位且不是本岗位”算别的岗位的会话；头部读不出、姓名对不上、多个职位照旧按身份未核实放下。
    def error(evidence, reason='header_identity_unverified'):
        e = lc.ChatSelectionUnavailable('x', stage='verify_identity', reason=reason)
        e.diagnostics['identity_evidence'] = {'reason_code': reason, 'evidence': evidence}; return e
    assert lc.import_mismatch(error({'header_jobs': ['岗位 B'], 'name_matched': True}), '岗位A') == '岗位B'
    assert lc.import_mismatch(error({'header_jobs': ['岗位A'], 'name_matched': True}), '岗位 A') is None
    assert lc.import_mismatch(error({'header_jobs': ['岗位B'], 'name_matched': False}), '岗位A') is None
    assert lc.import_mismatch(error({'header_jobs': [], 'name_matched': True}), '岗位A') is None
    assert lc.import_mismatch(error({'header_jobs': ['岗位B', '岗位C'], 'name_matched': True}), '岗位A') is None
    assert lc.import_mismatch(error({'header_jobs': ['岗位B'], 'name_matched': True}, reason='detail_not_open'), '岗位A') is None
    days = iter(['d1', 'd1', 'd2'])
    import tempfile
    from cloakup.storage import Database
    gate = lc.import_gate(Database(Path(tempfile.mkdtemp())), today=lambda: next(days))
    assert gate('c1', '岗位A')
    gate.note('c1', '岗位 B')  # d1
    assert not gate('c1', '岗位A')  # d1：今天看过，是别的职位
    assert gate('c1', '岗位A')  # d2：第二天可以再看一次


async def test_release_selection_errors_switch_back_and_do_not_escape(writable, monkeypatch):
    # 12-01 3a 终审 M2：取消选中时点回“全部”出错，以前停在“新招呼”上（之后的行在列表里找不到，误报 target_row_missing 放下会话）；
    # 开头找沟通页、读标签出错也会抛出去。现在：出错后再试一次点回“全部”；开头读不到只返回 False；风险提示和页面级问题照常抛出。
    calls = []
    s = tab_session(fixture('chat_inbound.html'), {1: fixture('chat_greeting_tab.html'), 0: fixture('chat_list.html')})
    views = {1: fixture('chat_greeting_tab.html'), 0: fixture('chat_list.html')}
    def flaky(selector, index):
        calls.append(index)
        if index == 0 and calls.count(0) == 1:raise TimeoutError('click intercepted')
        if 'ant-im-segmented-item' in selector and index in views:s.page.html = views[index]
    s.page.on_click = flaky
    assert await lc.release_selection(s) is False
    assert [c[1] for c in s.page.clicks][-1] == 0 and s.page.html == fixture('chat_list.html')  # 已点回“全部”
    async def lost(page, expression):raise lc.ChatSelectionUnavailable('沟通标签页已变化', stage='resolve_page', reason='page_changed')
    s = tab_session(fixture('chat_inbound.html'), {})
    monkeypatch.setattr(lc, '_bound_read', lost)
    assert await lc.release_selection(s) is False and s.page.clicks == []
    async def odd(page, expression):return 'not-a-dict'
    monkeypatch.setattr(lc, '_bound_read', odd)
    assert await lc.release_selection(tab_session(fixture('chat_inbound.html'), {})) is False
    from cloakup.access import PlatformRiskNotice
    async def risk(page, expression):raise PlatformRiskNotice('违规')
    monkeypatch.setattr(lc, '_bound_read', risk)
    with pytest.raises(PlatformRiskNotice):await lc.release_selection(tab_session(fixture('chat_inbound.html'), {}))


async def test_import_accepts_the_label_or_the_bound_platform_title_12_02_终审(monkeypatch, writable):
    # 12-02 终审 I4：猎聘岗位名与绑定的猎聘职位名不同（“A”与“A（杭州）”）时，导入闸、别的职位判断和头部核实都认这两个名字之一。
    assert lc.import_titles({'job': {'label': '岗位A'}}) == '岗位A' == lc.import_titles({'job': {'label': '岗位A'}, 'platform_job': {'title': ' 岗位A '}})
    assert lc.import_titles({'job': {'label': '岗位A'}, 'platform_job': {'title': '岗位A（杭州）'}}) == ('岗位A', '岗位A（杭州）')
    def error(evidence):
        e = lc.ChatSelectionUnavailable('x', stage='verify_identity', reason='header_identity_unverified')
        e.diagnostics['identity_evidence'] = {'reason_code': 'header_identity_unverified', 'evidence': evidence}; return e
    both = ('岗位A', '岗位A（杭州）')
    assert lc.import_mismatch(error({'header_jobs': ['岗位A（杭州）'], 'name_matched': True}), both) is None
    assert lc.import_mismatch(error({'header_jobs': ['岗位B'], 'name_matched': True}), both) == '岗位B'
    import tempfile
    from cloakup.storage import Database
    gate = lc.import_gate(Database(Path(tempfile.mkdtemp())), today=lambda: 'd1')
    gate.note('c1', '岗位A（杭州）')
    assert gate('c1', both) and not gate('c1', '岗位A')
    # 头部核实：给一组名字时头部职位等于其中一个就通过，返回对上的那个名字。
    s = session_for(fixture('chat_list.html'))
    calls, select = opened(s, 'chat_inbound.html')
    monkeypatch.setattr(lc, 'select_chat_row', select)
    rows = await lc.open_menu(s)
    identity = await lc.inspect_row(s, next(r for r in rows if r['chat_id'] == BING), ('别的职位', '测试职位A'))
    assert identity['chat_id'] == BING and identity['job_title'] == '测试职位A' and calls == [BING]


def resume_card(text, items=('在线简历', '附件简历')):
    """12-07 陈姓候选人现场：候选人发来的简历消息，正文 .text 后面并列一张附件卡片（标题 + 每项一个图标和文字）。"""
    card = ('<div class="im-ui-send-attachment-card"><p class="im-ui-send-attachment-card-info-title">简历</p><div class="im-ui-send-attachment-card-info-content">'
            + ''.join('<div class="im-ui-send-attachment-card-info-item"><div class="im-ui-send-attachment-card-item-icon"><img></div><p class="im-ui-send-attachment-card-info-item-content">' + i + '</p></div>' for i in items)
            + '</div></div>')
    return bubble(text, out=False).replace('<div class="text">' + text + '</div></div>', '<div class="text">' + text + '</div>' + card + '</div>')


async def test_inbound_resume_card_is_marked_as_resume_with_stable_message_id(writable):
    # 12-07 陈姓候选人：候选人发来附件简历卡片，系统只读到正文、当成普通文字回了“好的。”，没记收到简历。
    s = session_for(fixture('chat_inbound.html'))
    add(s.page, bubble('这是我的简历', out=False))
    plain = (await lc.read_conversation(s, BING, '候选人丙', '测试职位A'))['messages'][-1]
    s = session_for(fixture('chat_inbound.html'))
    add(s.page, resume_card('这是我的简历'))
    msg = (await lc.read_conversation(s, BING, '候选人丙', '测试职位A'))['messages'][-1]
    assert msg['resume'] is True and msg['resume_selector'] == 'liepin-attachment:1' and msg['card'] is False and msg['text'] == '这是我的简历'
    assert msg['external_id'] == plain['external_id']  # 已存的历史不因补上简历标记而变成“新消息”
    assert msg['resume_kind'] == 'attachment'
    # 12-08 张先生：只有“在线简历”一项的卡片记为收到在线简历（resume_kind='online'，入口是这一项），不再按卡片转人工；我方发出的卡片不算。
    s = session_for(fixture('chat_inbound.html'))
    add(s.page, resume_card('', items=('在线简历',)));add(s.page, resume_card('x').replace('im-ui-message-item-body"', 'im-ui-message-item-body im-ui-message-item-send"', 1))
    last = (await lc.read_conversation(s, BING, '候选人丙', '测试职位A'))['messages'][-2:]
    assert [(m['direction'], m['resume'], m['card'], m['resume_kind']) for m in last] == [('in', True, False, 'online'), ('out', False, True, '')]
    assert last[0]['resume_selector'] == 'liepin-attachment:0'


async def test_unrecognized_inbound_card_leaves_a_content_free_probe_12_08(writable, monkeypatch):
    # 12-08 候选人 34、107：发来“这是我的简历……”卡片，却没认成附件简历（card=True、resume=False，转人工）；同一句话别的候选人认出来了。
    # 当时没留下卡片里列了哪几项、几项、结构如何，查不出原因。之后读到认不出的来信卡片就记一条诊断：只记平台固定用词、项数、文字长度与样式名，不记候选人写的文字和文件名。
    logged = []
    monkeypatch.setattr('cloakup.logbook.log', lambda category, **kw: logged.append((category, kw)))
    monkeypatch.setattr(lc, '_PROBED', set())  # 进程内去重：别的用例读过同一条消息不影响这里
    s = session_for(fixture('chat_inbound.html'))
    add(s.page, resume_card('这是我的简历', items=('在线简历', '候选人丙简历.pdf')))
    add(s.page, resume_card('这是我的简历', items=('附件简历', '附件简历')))
    add(s.page, resume_card('这是我的简历'))  # 认得出的不记
    data = await lc.read_conversation(s, BING, '候选人丙', '测试职位A')
    assert 'card_probes' not in data
    probes = [kw for cat, kw in logged if kw.get('type') == 'liepin_card_probe']
    assert [p['probe']['labels'] for p in probes] == [['在线简历', '文件'], ['附件简历', '附件简历']]
    assert all(p['probe']['has_card'] and p['probe']['item_count'] == 2 and p['probe']['classes'] for p in probes)
    assert all(p['external_id'].startswith('observed:') and p['platform'] == 'liepin' for p in probes)
    assert '候选人丙' not in json.dumps(probes, ensure_ascii=False) and '这是我的简历' not in json.dumps(probes, ensure_ascii=False)
    # 同一条消息再读不重复记。
    await lc.read_conversation(s, BING, '候选人丙', '测试职位A')
    assert len([kw for cat, kw in logged if kw.get('type') == 'liepin_card_probe']) == 2
