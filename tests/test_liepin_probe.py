# 11-30 猎聘外联演练 Task 1：页面骨架采集。管理员经 noVNC 手动打开猎聘页面，这里只读记下每页的结构（标签、类名、data-* 属性名、层级），
# 文字只留固定界面用词，链接只留路径；不跳转、不点击、不输入，不留候选人文字。页面替身把离线 HTML 装进 node 假 DOM（tests/liepin_dom.py）。
import json
from types import SimpleNamespace as NS

from cloakup import liepin_probe as lp
from tests.liepin_dom import evaluate, fixture

HTML = '''<html><head><title>张某某的简历</title></head><body>
<div class="search-bar" data-tlg-scm="abc" data-v-1x2y="">
  <form class="filter"><label class="filter-label">关键词</label><input class="kw" placeholder="搜索" value="张某某"></form>
</div>
<ul class="result-list">
  <li class="card" data-tlg-ext="%7B%22id%22%3A1%7D"><span class="name">张某某</span><span class="phone">13812345678</span>
    <a class="detail" href="/resume/showresumedetail/?res_id_encode=XYZ&amp;from=1">查看简历</a>
    <button class="btn primary"><span>立即沟通</span></button></li>
</ul>
<a href="https://h.liepin.com/im/showmsgnewpage?imid=SECRET#top">消息</a>
</body></html>'''


class Page:
    def __init__(self, url, html):
        self.url, self.html = url, html
        self._stealth_world = NS(evaluate=self._eval)
    def is_closed(self):return False
    async def _eval(self, expr):
        if expr == '1':return 1
        return evaluate(self.html, expr, self.url)


def session_of(*pages):
    calls = []
    async def forbidden(*a, **k):calls.append(a)
    page = pages[0]
    s = NS(page=page, context=NS(pages=list(pages)), platform='liepin', navigate=forbidden, click=forbidden, _act=forbidden)
    s.calls = calls
    return s


async def test_capture_keeps_structure_and_drops_free_text():
    other = Page('https://www.example.com/x', '<html><body><div class="other">外站</div></body></html>')
    s = session_of(Page('https://h.liepin.com/search/getConditionItem?keyword=%E5%BC%A0', HTML), other)
    capture = await lp.capture_tabs(s)
    assert isinstance(capture['at'], float) and len(capture['tabs']) == 1  # 只采 h.liepin.com 标签页
    tab = capture['tabs'][0]
    assert tab['path'] == '/search/getConditionItem' and tab['title_kind'] == 'search'
    nodes = tab['skeleton']
    card = next(n for n in nodes if 'card' in n['cls'])
    assert card['tag'] == 'li' and card['data'] == ['data-tlg-ext'] and card['n'] == 4
    bar = next(n for n in nodes if 'search-bar' in n['cls'])
    assert set(bar['data']) == {'data-tlg-scm', 'data-v-1x2y'} and (bar['d'], card['d']) == (1, 2)  # body 为第 0 层
    assert next(n for n in nodes if 'btn' in n['cls'])['d'] == card['d'] + 1
    assert {'立即沟通', '关键词', '搜索', '查看简历'} <= set(tab['vocab']) and set(tab['vocab']) <= set(lp.UI_VOCAB)
    assert sorted(tab['link_paths']) == ['/im/showmsgnewpage', '/resume/showresumedetail/']
    dumped = json.dumps(capture, ensure_ascii=False)
    for secret in ('张某某', '13812345678', 'XYZ', 'SECRET', 'abc', '%7B', '消息', '外站', 'keyword'):
        assert secret not in dumped


async def test_capture_never_navigates_or_clicks():
    s = session_of(Page('https://h.liepin.com/im/showmsgnewpage', HTML))
    await lp.capture_tabs(s)
    assert s.calls == []


async def test_capture_limits_depth_and_nodes(monkeypatch):
    # 11-30 上线现场：深度 14 截断了真实猎聘页面（搜索页 91 个节点停在第 14 层，简历页上看得见的“立即沟通”没读到）；控制方裁定深度 40、节点 8000，
    # 每页记 truncated（碰到任一上限为真）。
    assert (lp.MAX_DEPTH, lp.MAX_NODES) == (40, 8000)
    def nested(levels):return '<html><body>' + '<div class="lv">' * levels + '<button>立即沟通</button>' + '</div>' * levels + '</body></html>'
    tab = (await lp.capture_tabs(session_of(Page('https://h.liepin.com/', nested(30)))))['tabs'][0]
    assert tab['truncated'] is False and tab['vocab'] == ['立即沟通'] and max(n['d'] for n in tab['skeleton']) == 31 and tab['title_kind'] == 'home'
    tab = (await lp.capture_tabs(session_of(Page('https://h.liepin.com/', nested(50)))))['tabs'][0]
    assert tab['truncated'] is True and max(n['d'] for n in tab['skeleton']) == lp.MAX_DEPTH and tab['vocab'] == []
    monkeypatch.setattr(lp, 'MAX_NODES', 5)
    tab = (await lp.capture_tabs(session_of(Page('https://h.liepin.com/', nested(30)))))['tabs'][0]
    assert len(tab['skeleton']) == 5 and tab['truncated'] is True


def test_save_capture_writes_analysis_file(tmp_path):
    path = lp.save_capture({'at': 1764460800.0, 'tabs': []}, tmp_path)
    assert path.parent == tmp_path / 'analysis' and path.name.startswith('liepin-pages-') and path.suffix == '.json'
    assert len(path.stem.removeprefix('liepin-pages-')) == len('20251130-080000')
    assert json.loads(path.read_text(encoding='utf-8')) == {'at': 1764460800.0, 'tabs': []}


def _manager(members=(), runner=None, session=None):
    m = NS(account_execution=NS(members=lambda env=None: [x for x in members if env is None or x.get('environment_id') == env]),
           runner_of=lambda p: runner if p == 'liepin' else None, session_for=lambda p: session if p == 'liepin' else None)
    m.browser_alive = lambda s: bool(s)
    return m


def test_blocker_requires_paused_task_idle_executor_and_open_browser():
    s = session_of(Page('https://h.liepin.com/', HTML))
    assert lp.blocker(_manager([{'environment_id': 'liepin:default', 'status': 'paused'}, {'environment_id': 'boss', 'status': 'running'}], session=s)) is None
    assert lp.blocker(_manager([{'environment_id': 'liepin:default', 'status': 'stopped'}], session=s)) is None
    assert '暂停' in lp.blocker(_manager([{'environment_id': 'liepin:default', 'status': 'running'}], session=s))
    assert '执行器' in lp.blocker(_manager([{'environment_id': 'liepin:default', 'status': 'paused'}], runner={'id': 'r'}, session=s))
    assert '浏览器' in lp.blocker(_manager([{'environment_id': 'liepin:default', 'status': 'paused'}]))


def test_blocker_allows_a_standby_executor_when_every_liepin_task_is_paused():
    # 12-02 3b 上线前摸底：猎聘任务全部暂停后执行器待机（autopilot_stage standby／selection_blocked）、不操作网站，
    # 取消它会连浏览器一起关掉；这时允许只读采集。执行器在做事（其他阶段）或有猎聘任务在运行时照旧挡住。
    s = session_of(Page('https://h.liepin.com/', HTML))
    paused = [{'environment_id': 'liepin:default', 'status': 'paused'}]
    assert lp.blocker(_manager(paused, runner={'id': 'r', 'autopilot_stage': 'standby'}, session=s)) is None
    assert lp.blocker(_manager(paused, runner={'id': 'r', 'autopilot_stage': 'selection_blocked'}, session=s)) is None
    for stage in ('resting', 'first_contact', 'inbox', None):
        assert '执行器' in lp.blocker(_manager(paused, runner={'id': 'r', 'autopilot_stage': stage}, session=s))
    assert '暂停' in lp.blocker(_manager([{'environment_id': 'liepin:default', 'status': 'running'}], runner={'id': 'r', 'autopilot_stage': 'standby'}, session=s))
    assert '浏览器' in lp.blocker(_manager(paused, runner={'id': 'r', 'autopilot_stage': 'standby'}))


def test_skeleton_script_is_read_only():
    for word in ('click(', 'dispatchEvent', 'focus(', '.value=', 'innerHTML', 'setAttribute', 'createElement', 'location.href=', 'reload(', 'fetch(', 'scroll', 'document.title', 'innerText'):
        assert word not in lp.SKELETON_JS, word


# ---- 11-30 Task 1 审阅修正：读不到的页要报出来；路径里的平台标识要遮住（约束 7）----
async def test_unreadable_tabs_are_reported_as_skipped():
    import asyncio
    good = Page('https://h.liepin.com/im/showmsgnewpage', HTML)
    bare = NS(url='https://h.liepin.com/job/1234567.shtml', is_closed=lambda: False)  # 新开的标签页还没挂上隔离环境
    slow = Page('https://h.liepin.com/search/getConditionItem', HTML)
    async def hang(expr):
        if expr == '1':return 1
        raise asyncio.TimeoutError()
    slow._stealth_world = NS(evaluate=hang)
    broken = Page('https://h.liepin.com/resume/showresumedetail/', HTML)
    async def odd(expr):return 1 if expr == '1' else {'skeleton': [{'d': 'x'}]}  # 结果形状不对：只放下这一页
    broken._stealth_world = NS(evaluate=odd)
    capture = await lp.capture_tabs(session_of(good, bare, slow, broken))
    assert [t['path'] for t in capture['tabs']] == ['/im/showmsgnewpage']
    assert capture['skipped'] == [{'path': '/job/:id.shtml', 'reason': 'no_isolated_world'}, {'path': '/search/getConditionItem', 'reason': 'timeout'},
                                  {'path': '/resume/showresumedetail/', 'reason': 'ValueError'}]


def test_mask_ids_in_paths():
    assert lp.mask_path('/job/1234567.shtml') == '/job/:id.shtml'
    assert lp.mask_path('/im/showmsgnewpage') == '/im/showmsgnewpage' and lp.mask_path('/search/getConditionItem') == '/search/getConditionItem'
    assert lp.mask_path('/resume/0a1b2c3d4e5f6a7b/x') == '/resume/:id/x' and lp.mask_path('/r/aGVsbG8xMjM0NTY=') == '/r/:id'
    assert lp.mask_path('/page/123') == '/page/123' and lp.mask_path('/') == '/'


async def test_capture_masks_ids_in_tab_and_link_paths():
    html = '<html><body><a href="/job/98765432.shtml?x=1">a</a><a href="/res/abcdef0123456789abcd/">b</a></body></html>'
    tab = (await lp.capture_tabs(session_of(Page('https://h.liepin.com/resume/7f3e9a2b1c4d5e6f/', html))))['tabs'][0]
    assert tab['path'] == '/resume/:id/' and sorted(tab['link_paths']) == ['/job/:id.shtml', '/res/:id/']
    assert '98765432' not in json.dumps(tab) and '7f3e9a2b' not in json.dumps(tab)


def test_vocab_covers_the_ask_resume_toolbar_12_06():
    # 12-06：管理员第一次亲手点“索要简历”，点击前后各采集一次会话页；界面用词表要能留下工具栏按钮与卡片类消息的固定用词（仍不含岗位或行业的词）。
    assert {'索要简历', '索要附件', '附件简历', '索要手机', '索要微信', '同意', '拒绝'} <= set(lp.UI_VOCAB)


# ---- 12-23 猎聘搜索先收紧 Task 6：行业、当前职位、其他城市的弹层只有固定界面用词表的采集看不出有哪些选项；找人页的条件区和弹层里另留选项文字。----
def _search_page(extra):
    # 条件区是夹具原样；结果列表里另插一张带姓名、公司、年龄的卡片；extra 是挂在 body 末尾的弹层。
    card = '<div class="card"><span class="name">赵某某</span><span class="comp">示例隐名公司</span><span class="age">37岁</span></div>'
    html = fixture('search.html').replace('<div class="result-list wrap">', '<div class="result-list wrap">' + card)
    assert card in html
    return html.replace('</body>', extra + '</body>')


def _modal(title, body):
    return '<div class="ant-modal" role="dialog"><div class="ant-modal-content"><div class="ant-modal-title">%s</div><div class="ant-modal-body">%s</div></div></div>' % (title, body)


async def _options(html, url='https://h.liepin.com/search/getConditionItem'):
    capture = await lp.capture_tabs(session_of(Page(url, html)), options=True)
    tab = capture['tabs'][0]
    return [n['option'] for n in tab['skeleton'] if 'option' in n], json.dumps(capture, ensure_ascii=False)


async def test_search_page_capture_keeps_option_texts_but_no_people_12_23():
    popups = (_modal('选择行业', '<ul><li>示例行业甲</li><li>  示例行业乙  </li></ul>') +
              '<div class="antd-lp-city"><span>示例城市戊</span></div>' +
              '<div class="ant-popover"><span>示例职能甲</span></div>' +
              '<div class="ant-select-dropdown"><div class="ant-select-item-option">近三天活跃</div></div>')
    options, dumped = await _options(_search_page(popups).replace('<span class="btn-choose">', '<span class="btn-choose ant-popover-open">', 1))  # 浮层从条件区打开
    assert {'选择行业', '示例行业甲', '示例行业乙', '示例城市戊', '示例职能甲', '近三天活跃', '目前城市', '示例城市甲', '活跃度', '跳槽频率'} <= set(options)
    for secret in ('赵某某', '示例隐名公司', '37岁'):
        assert secret not in dumped
    assert '年龄' not in options and '性别' not in options and all(len(o) <= 20 for o in options)


async def test_age_gender_inputs_and_long_texts_keep_no_option_12_23():
    html = _search_page(_modal('选择行业', '<textarea>管理员打的字</textarea><input value="输入框里的字"><p>' + '长' * 21 + '</p><div class="result-list"><span>结果内的人</span></div>'))
    html = html.replace('class="ant-input ant-input-lg age-input" value=""', 'class="ant-input ant-input-lg age-input" value="31"')
    html = html.replace('<span class="search-item-title">年龄</span>', '<span class="search-item-title">年龄</span><span>25-35岁</span>')
    html = html.replace('sexSelectStyle gray ant-select-single ant-select-show-arrow"><div class="ant-select-selector">', 'sexSelectStyle gray ant-select-single ant-select-show-arrow"><div class="ant-select-selector"><span>女士</span>')
    assert '25-35岁' in html and '女士' in html
    options, dumped = await _options(html)
    for secret in ('25-35岁', '女士', '管理员打的字', '输入框里的字', '长' * 21, '结果内的人'):
        assert secret not in dumped


async def test_gender_dropdown_and_hidden_popups_keep_no_option_12_23():
    drop = '<div class="ant-select-dropdown%s"><div class="ant-select-item-option">%s</div></div>'
    html = _search_page(drop % ('', '性别选项甲')).replace('sexSelectStyle gray', 'sexSelectStyle ant-select-open gray')
    options, dumped = await _options(html)
    assert '性别选项甲' not in dumped and '示例城市甲' in options
    hidden = drop % (' ant-select-dropdown-hidden', '收起的选项') + '<div class="ant-popover ant-popover-hidden"><span>收起的卡片</span></div>'
    options, dumped = await _options(_search_page(hidden))
    assert '收起的选项' not in dumped and '收起的卡片' not in dumped


async def test_resume_and_contact_dialogs_keep_no_option_12_23():
    # 找人页上的弹窗也可能是简历预览或开聊、推荐窗：按登记的定位和弹窗标题认出来，整个弹层不留文字（连同旁边的称呼、标题）。
    preview = _modal('钱某某', '<div class="resume-detail-basic-info"><h4 class="name">钱某某</h4></div><div class="resume-detail-template"><p>示例前公司</p></div><span>在职状态</span>')
    popover = '<div class="ant-popover"><span>孙某某</span><div class="new-resume-personal"><span>示例前单位</span></div></div>'
    contact = _modal('请选择职位开聊', '<span>示例开聊职位</span>')
    recommend = _modal('已向李**发送打招呼语', '<span>周**</span>')
    options, dumped = await _options(_search_page(preview + popover + contact + recommend))
    for secret in ('钱某某', '示例前公司', '在职状态', '孙某某', '示例前单位', '示例开聊职位', '李**', '周**'):
        assert secret not in dumped
    assert '示例城市甲' in options


async def test_other_pages_keep_no_option_and_python_blocks_again_12_23():
    popups = _modal('选择行业', '<li>示例行业甲</li>') + '<div class="antd-lp-city"><span>示例城市戊</span></div>'
    for url in ('https://h.liepin.com/im/showmsgnewpage', 'https://h.liepin.com/resume/showresumedetail/'):
        options, dumped = await _options(_search_page(popups), url)
        assert options == [] and '示例行业甲' not in dumped and '示例城市' not in dumped
    raw = {'skeleton': [{'d': 0, 'tag': 'li', 'option': text} for text in ('示例行业甲', '长' * 21, '', 5)]}
    assert [n.get('option') for n in lp._clean(raw, '/search/getConditionItem')[0]] == ['示例行业甲', None, None, None]
    assert all('option' not in n for n in lp._clean(raw, '/im/showmsgnewpage')[0])


async def test_only_the_admin_capture_keeps_option_texts_12_23(tmp_path):
    # 系统自己记骨架（推荐窗的 × 认不出时，liepin_contact）不带选项文字，只有管理员点的采集带。
    html = _search_page(_modal('选择行业', '<li>示例行业甲</li>'))
    auto = await lp.capture_tabs(session_of(Page('https://h.liepin.com/search/getConditionItem', html)))
    assert all('option' not in n for n in auto['tabs'][0]['skeleton']) and '示例行业甲' not in json.dumps(auto, ensure_ascii=False)
    manager = _manager(session=session_of(Page('https://h.liepin.com/search/getConditionItem', html)))
    manager.root = tmp_path
    summary = await lp.probe(manager)
    assert '示例行业甲' in (tmp_path / summary['file']).read_text(encoding='utf-8')


# ---- 12-23 Task 6 审阅第 1 轮：关掉的弹窗仍在页面里、卡片上点出来的浮层挂在 body 上、antd 多选框把打的字复制到镜像节点。----
async def test_closed_popups_keep_no_option_12_23():
    closed = ('<div class="ant-modal-root"><div class="ant-modal-wrap" style="display: none;">%s</div></div>' % _modal('关掉的弹窗', '<p>甲某某</p>')
              + '<div style="visibility: hidden;"><div class="antd-lp-city"><span>藏着的城市</span></div></div>'
              + '<div class="ant-select-dropdown" style="display:none"><span>藏着的下拉</span></div>')
    options, dumped = await _options(_search_page(closed))
    for secret in ('关掉的弹窗', '甲某某', '藏着的城市', '藏着的下拉'):
        assert secret not in dumped
    assert '示例城市甲' in options


async def test_popover_keeps_options_only_when_opened_from_the_form_12_23():
    popover = '<div class="ant-popover"><span>浮层里的字</span></div>'
    opened = lambda html, cls: html.replace('<%s' % cls, '<span class="ant-popover-open">触发</span><%s' % cls, 1)
    # 触发点认不出（没有打开着的触发节点）：不记。
    options, dumped = await _options(_search_page(popover))
    assert '浮层里的字' not in dumped
    # 从结果卡片上打开的：不记。
    html = _search_page(popover).replace('<span class="name">赵某某</span>', '<span class="name ant-popover-open">赵某某</span>')
    assert 'ant-popover-open' in html
    options, dumped = await _options(html)
    assert '浮层里的字' not in dumped
    # 从条件区打开的：记。
    html = _search_page(popover).replace('<span class="btn-choose">', '<span class="btn-choose ant-popover-open">', 1)
    assert 'ant-popover-open' in html
    options, dumped = await _options(html)
    assert '浮层里的字' in options
    # 两边同时有打开着的触发点：分不清归谁，不记。
    options, dumped = await _options(html.replace('<span class="name">赵某某</span>', '<span class="name ant-popover-open">赵某某</span>'))
    assert '浮层里的字' not in dumped


async def test_popup_naming_a_shown_card_keeps_nothing_12_23():
    # 没登记过类名的弹窗里出现结果列表上正显示着的称呼或单位：整个弹层不记。
    for shown in ('测**', '示例公司A', '示例公司B'):
        popups = (_modal('某个弹窗', '<span> %s </span><span>同一弹窗的别的字</span>' % shown)
                  + '<div class="antd-lp-city"><span>%s</span><span>同一城市层的别的字</span></div>' % shown)
        options, dumped = await _options(_search_page(popups))
        assert '某个弹窗' not in dumped and '同一弹窗的别的字' not in dumped and '同一城市层的别的字' not in dumped, shown
        assert shown not in options and '示例城市甲' in options
    # 城市、学历这类卡片上也有的字不算：弹层照记。
    options, _ = await _options(_search_page(_modal('选择城市', '<li>示例城市甲</li><li>本科</li>')))
    assert '选择城市' in options


async def test_input_mirror_and_card_fields_keep_no_option_12_23():
    mirror = _modal('选择行业', '<span class="ant-select-selection-search-mirror">打了一半的字</span><li>示例行业甲</li>')
    options, dumped = await _options(_search_page(mirror))
    assert '打了一半的字' not in dumped and '示例行业甲' in options
    for cls in ('new-resume-personal-detail', 'new-resume-personal-expect', 'new-resume-status'):
        options, dumped = await _options(_search_page(_modal('乙某某', '<div class="%s"><span>某段资料</span></div>' % cls)))
        assert '乙某某' not in dumped and '某段资料' not in dumped, cls
