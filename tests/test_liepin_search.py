# 11-30 猎聘外联演练 Task 5b：猎聘找人页、简历详情、打招呼语的只读页面动作（liepin_search）。
# 页面替身把夹具装进 node 假 DOM（tests/liepin_dom.py）；点击、输入经替身记录，并按被点元素改写页面（下拉展开、勾选、开新标签页、关弹窗、切标签）。
import json
import re
from types import SimpleNamespace as NS

import pytest

from cloakup import liepin_chat, liepin_search as ls
from cloakup.access import PlatformRiskNotice
from cloakup.account_execution import ActionBudgetExhausted
from cloakup.sourcing import SourcingError
from cloakup.sourcing_platform import PlatformWriteDisabled, ProfileChanged
from tests.liepin_dom import fixture, evaluate, run

COND = {'keywords': {'mode': 'any', 'words': ['示例词一', '示例词二']}, 'titles': {'scope': 'current', 'words': ['示例职位甲']}, 'companies': {'scope': 'all', 'words': []},
        'city': '示例城市甲', 'years': '5-10年', 'education': '本科', 'unified': True, 'industry': '示例行业', 'current_title': None, 'active': '3天内活跃'}
CASE = {'id': 'case1', 'platform_job': {'platform': 'liepin', 'encrypt_id': '12345678'}, 'job': {'label': '测试职位A'}}
OPTIONS = {'switch-keyword-type': ['包含全部关键词', '包含任意关键词'], 'switch-type': ['全部', '目前', '过往'], 'sfilter-other-select': ['不限', '今天活跃', '3天内活跃', '一周内活跃'], 'edu-tz-select': ['不限', '示例统招甲', '示例统招乙']}
PROMO = ('<div class="ant-modal-root"><div class="ant-modal-mask"></div><div tabindex="-1" class="ant-modal-wrap" role="dialog"><div role="document" class="ant-modal" aria-modal="true"><div class="ant-modal-content">'
         '<button type="button" aria-label="Close" class="ant-modal-close"><span class="ant-modal-close-x">×</span></button><div class="ant-modal-body"><div class="coupon"><p>TEXT</p>'
         '<button type="button" class="ant-btn ant-btn-primary"><span>立即抢!</span></button></div></div></div></div></div></div>')
WRITE_WORDS = ('立即沟通', '继续沟通', '立即开聊', '超级聊聊', '立即抢', '查看联系方式', '索要附件', '收藏', '转发', '推荐职位', '保存条件', '新增', '批量查看', '设置', '编辑')

# 替身点击：按 chain 找到唯一目标，返回它的文字、类名、所在卡片行类名，以及它是否落在写入按钮或年龄、性别区域里。
TARGET_JS = r'''setup(V.html,V.url);let set=[document];for(const [css,n] of V.chain){const next=[];for(const p of set)for(const e of Array.from(p.querySelectorAll(css)))if(!next.includes(e))next.push(e);set=n==null?next:(next[n]?[next[n]]:[])}
 if(set.length!==1)return {count:set.length};const e=set[0];const tr=e.closest('tr');const sel=e.closest('.ant-select');
 return {count:1,text:String(e.innerText||'').replace(/\s+/g,''),cls:e.getAttribute('class')||'',tag:e.tagName,row:tr?tr.getAttribute('class'):null,select:sel?sel.getAttribute('class'):null,
  forbidden:!!e.closest(V.forbid)||!!e.querySelector(V.forbid),title:e.closest('.search-item')?String((e.closest('.search-item').querySelector('.search-item-title')||{}).innerText||''):''}'''


KEYWORD_INPUT = re.compile(r'(auto-input-wrap-v3.*?<input[^>]* value=")([^"]*)(")', re.S)  # 关键词框


class Ctx:
    def __init__(self):self.pages, self.clicks, self.fills, self.chosen, self.keys = [], [], [], [], []
    async def new_page(self):
        """12-13 日报：开一个空白标签页（找人页单独一个标签页）。"""
        page = Page(self, 'about:blank', '<html><body></body></html>');self.pages.append(page);return page


class Page:
    def __init__(self, ctx, url, html):
        self.ctx, self.url, self.html, self.closed = ctx, url, html, False
        self._stealth_world = NS(evaluate=self._eval)
        async def press(key):
            ctx.keys.append(key)
            if key == 'Escape':
                self.suggest_open = False
                if self.keyword_focused:self.set_keyword('')  # 12-27 现场：关键词框是 type="search"，Chromium 按 Esc 会清空它
                if self.cover_escapes:self.cover = set()
            self.html = self.html.replace(self._dropdown(), '') if '<div class="ant-select-dropdown"' in self.html else self.html
        self.keyboard = NS(press=press)
        self.on_click = None
        self.keyword_focused = False
        self.box_open, self.dd_kind, self.dd_title = False, None, None  # 职位／公司条件框是否展开（展开时才看得到“确定”）；当前展开的是哪个下拉
        self.loading_reads = 0  # 12-01 第五批现场：勾选“隐藏已查看”后结果区转圈加载（ant-spin-blur），这几次读取期间点击被遮罩挡住
        self.cover, self.cover_escapes, self.cover_by = set(), True, 'help-child'
        async def wheel(dx, dy):
            ctx.keys.append(('wheel', dy))
            if self.cover_by == 'suck-top-box' and dy < 0:self.cover = set()  # 滚回上面，吸顶栏不再压着工具栏
        self.mouse = NS(wheel=wheel)
        self.suggest_open = False  # 12-01 现场：关键词输入后的联想下拉，盖住下面职位名称一行，开着时点别处被它挡住
    def keyword(self):return KEYWORD_INPUT.search(self.html).group(2)
    def set_keyword(self, text):self.html = KEYWORD_INPUT.sub(lambda m: m.group(1) + text + m.group(3), self.html, count=1)
    def _dropdown(self):
        start = self.html.index('<div class="ant-select-dropdown"');return self.html[start:self.html.index('<!--/DD-->') + len('<!--/DD-->')]
    def is_closed(self):return self.closed
    async def _eval(self, expr):
        if expr == '1':return 1
        value = evaluate(self.html, expr, self.url)
        if self.cover and isinstance(value, dict) and value.get('count') == 1 and 'elementFromPoint' in expr and any(c in expr for c in self.cover):value.update(covered=True, cover=self.cover_by)
        if self.loading_reads:
            self.loading_reads -= 1
            if not self.loading_reads:self.html = self.html.replace(SPIN_BLUR, SPIN)
        return value
    def locator(self, css):return Loc(self, [[css, None]])
    async def close(self):
        self.closed = True
        if self in self.ctx.pages:self.ctx.pages.remove(self)
    async def bring_to_front(self):pass


class Loc:
    def __init__(self, page, chain):self.page, self.chain = page, chain
    def nth(self, i):return Loc(self.page, self.chain[:-1] + [[self.chain[-1][0], i]])
    def locator(self, css):return Loc(self.page, self.chain + [[css, None]])
    def _target(self):
        info = run(TARGET_JS, html=self.page.html, url=self.page.url, chain=self.chain, forbid=ls.FORBIDDEN)
        assert info['count'] == 1, (self.chain, info)
        return info
    async def click(self, **_kw):
        info = self._target();info['page'] = self.page.url
        if SPIN_BLUR in self.page.html:
            raise TimeoutError('Locator.click: Timeout 15000ms exceeded. ant-spin-nested-loading subtree intercepts pointer events')
        if self.page.suggest_open and 'ant-select-item-option' not in info['cls'] and 'search-btn' not in info['cls']:  # “搜索”按钮在关键词框右边，不在下拉下面
            raise TimeoutError('Locator.click: Timeout 15000ms exceeded. ant-select-item-option-content subtree intercepts pointer events')
        # 12-01 现场：条件框收起后“确定”不可见，真实页面上点击等 15 秒超时。
        if 'shadow-box-submit-btn' in info['cls'] and not any('year-custom-box' in css for css, _ in self.chain):
            if not self.page.box_open:raise TimeoutError('Locator.click: Timeout 15000ms exceeded. element is not visible')
            self.page.box_open = False
        self.page.ctx.clicks.append(info);self.page.keyword_focused = self.page.suggest_open = False  # 点到框外，焦点离开、联想下拉自己收起
        if self.page.on_click:self.page.on_click(self.page, info)
    async def fill(self, text, **_kw):
        info = self._target();self.page.ctx.fills.append((info, text))
        self.page.keyword_focused = self.page.suggest_open = any('auto-input-wrap' in css for css, _ in self.chain)
        if self.page.keyword_focused:self.page.set_keyword(text)  # 输关键词弹出联想；在别处输入会收起它
        if 'auto-select-base' in str(info['select']):self.page.box_open = True  # 在条件框里输入会展开它


class Account:
    def __init__(self, left=6):self.left = left
    def navigation_room(self, need, **_kw):return self.left >= need


SPIN = '<div class="ant-spin-container"><div class="resume-spin-box">'
SPIN_BLUR = '<div class="ant-spin-container ant-spin-blur"><div class="resume-spin-box">'
CHIP = '<div class="swiper-slide"><label>上次的条件甲<span class="text-choose ellipsis">5-10年</span><span class="anticon icon-close"><svg></svg></span></label></div>'


CITY_OFF, CITY_ON = '<label class="tag-item">示例城市甲</label>', '<label class="tag-item selected">示例城市甲</label>'


def search_html(total='128'):
    return fixture('search.html').replace('>128</i>', '>' + str(total) + '</i>')


def _marked(html, title, old, new):
    """在标题为 title 的条件行里换上选中后的样子（行标题之后第一处）。"""
    i = html.index('>' + title + '<');return html[:i] + html[i:].replace(old, new, 1)


def _select_title(info):
    return '统招要求' if 'edu-tz-select' in str(info['select']) else info['title'].strip()


def search_clicks(totals):
    """找人页的点击效果：下拉展开／选中、勾选框勾上、点搜索换结果数、点卡片姓名开新标签页。活跃度、跳槽频率、统招、期望城市、院校选中后留在页面上（换结果不清）。"""
    totals = list(totals);picked = []
    def pick(page, title, old, new):picked.append((title, old, new));page.html = _marked(page.html, title, old, new)
    def on_click(page, info):
        ctx = page.ctx;cls = info['cls']
        if 'ant-select-item-option' in cls:
            ctx.chosen.append(info['text']);page.html = page.html.replace(page._dropdown(), '')
            if page.dd_kind == 'switch-type':page.box_open = False  # 12-01 现场：选了“全部／目前／过往”，条件框随即收起
            if page.dd_title:pick(page, page.dd_title, 'title="不限">不限<', 'title="%s">%s<' % (info['text'], info['text']))
            return
        if info['select'] and 'ant-select-dropdown' not in cls:
            kind = next(k for k in OPTIONS if k in info['select'])
            page.dd_kind, page.dd_title = kind, _select_title(info) if kind in ('sfilter-other-select', 'edu-tz-select') else None
            options = HOPS if page.dd_title == '跳槽频率' else OPTIONS[kind]
            if kind == 'switch-type':page.box_open = True  # 点范围下拉会展开条件框
            dd = '<div class="ant-select-dropdown">' + ''.join('<div class="ant-select-item ant-select-item-option" title="%s">%s</div>' % (o, o) for o in options) + '</div><!--/DD-->'
            page.html = page.html.replace('<!--DROPDOWN-->', dd + '<!--DROPDOWN-->');return
        for name in ('hide-view-checkbox', 'hide-chat-checkbox'):
            if name in cls:
                page.html = page.html.replace('ant-checkbox-wrapper ' + name + '"', 'ant-checkbox-wrapper ' + name + ' ant-checkbox-wrapper-checked"').replace(SPIN, SPIN_BLUR, 1)
                page.loading_reads = 6  # 勾选后结果区重新加载（真实页面上持续一两秒）
        if 'search-clear' in cls:page.html = page.html.replace(CHIP, '').replace(CITY_ON, CITY_OFF)
        if 'tag-item' in cls and info['title'].strip() in ('期望城市', '院校要求'):
            if info['title'].strip() == '院校要求':pick(page, '院校要求', '<label class="tag-item selected">不限', '<label class="tag-item">不限')  # 单选：选了别的，“不限”就不再选中
            pick(page, info['title'].strip(), '<label class="tag-item">' + info['text'], '<label class="tag-item selected">' + info['text']);return
        if 'tag-item' in cls and info['text'] == COND['city']:page.html = page.html.replace(CITY_OFF, CITY_ON, 1)  # 点中的城市标签带 selected
        if 'search-btn' in cls:
            html = search_html(totals.pop(0));kept = page.keyword()
            for name in ('hide-view-checkbox', 'hide-chat-checkbox'):  # 换结果不清勾选框
                if 'ant-checkbox-wrapper ' + name + ' ant-checkbox-wrapper-checked"' in page.html:html = html.replace('ant-checkbox-wrapper ' + name + '"', 'ant-checkbox-wrapper ' + name + ' ant-checkbox-wrapper-checked"')
            if CITY_ON in page.html:html = html.replace(CITY_OFF, CITY_ON, 1)  # 换结果不清已选的城市
            for mark in picked:html = _marked(html, *mark)
            page.html = html;page.set_keyword(kept)  # 换结果不清关键词框
        if 'new-resume-personal-name' in cls:
            rid = info['row'].split()[0][2:]
            url = ctx.detail_url or 'https://h.liepin.com/resume/showresumedetail/?res_id_encode=' + ctx.detail_ids.get(rid, rid) + '&index=0&cur_page=0'
            detail = Page(ctx, url, ctx.resume_html)
            detail.on_click = resume_clicks;ctx.pages.append(detail)
    return on_click


def resume_clicks(page, info):
    if 'ant-modal-close' in info['cls']:page.html = page.html[:page.html.index('<div class="ant-modal-root">')] + page.html[page.html.index('<!--/PROMO-->'):]


def greeting_clicks(by_job):
    def on_click(page, info):
        if info['text'] == '按职位设置':page.html = by_job
    return on_click


class Session:
    def __init__(self, totals=(128,), *, left=6, resume_html=None, pages=None, by_job=None, job=True):
        self.context = ctx = Ctx();ctx.detail_ids = {};ctx.detail_url = None;self.before_act = None;ctx.resume_html = resume_html or fixture('resume.html')
        self.page = Page(ctx, liepin_chat.CHAT_URL, fixture('chat_list.html'));ctx.pages.append(self.page)
        self.navs, self.kinds, self.risks, self.exempt_kinds = [], [], [], []
        self.pages = {ls.SEARCH_URL: lambda: search_html(), ls.GREETING_URL: lambda: fixture('greetings.html'), liepin_chat.CHAT_URL: lambda: fixture('chat_list.html'), **(pages or {})}
        self.clicks = {ls.SEARCH_URL: search_clicks(totals), ls.GREETING_URL: greeting_clicks(by_job or fixture('greetings_by_job.html'))}
        self.manager = NS(cases=NS(audit=lambda *a, **k: None), account_execution=Account(left), platform_risk_stop=lambda job, notice, **kw: self.risks.append(notice))
        if job:self.job = {'id': 'run1'}
        self.platform = 'liepin'
    async def navigate(self, url):
        if getattr(self, '_budget_exempt', False) and type(self) is Session:self.exempt_kinds.append('navigate')
        self.navs.append(url);self.kinds.append('navigate')
        self.page.url, self.page.html = url, self.pages[url]()
        self.page.on_click = self.clicks.get(url)
    async def _act(self, kind, fn):
        if getattr(self, '_budget_exempt', False) and type(self) is Session:self.exempt_kinds.append(kind)
        self.kinds.append(kind)
        if self.before_act:self.before_act(kind)  # 节奏等待期间页面可能变了
        return await fn()


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    async def sleep(_):pass
    monkeypatch.setattr(ls.asyncio, 'sleep', sleep)
    from cloakup import liepin_jobs
    monkeypatch.setattr(liepin_jobs.asyncio, 'sleep', sleep)


@pytest.fixture
def plans(monkeypatch):
    calls = []
    outputs = [COND, {**COND, 'keywords': {'mode': 'all', 'words': ['示例词一']}}, {**COND, 'city': None}]
    async def plan_search(manager, case, history, *, llm=None):
        calls.append(json.loads(json.dumps(history, ensure_ascii=False)));return outputs[len(calls) - 1]
    monkeypatch.setattr(ls, 'plan_search', plan_search)
    return calls


def clicked_texts(s):return [c['text'] for c in s.context.clicks]


async def test_open_list_fills_conditions_and_hides_contacted(plans):
    s = Session()
    cards = await ls.open_list(s, CASE)
    assert plans == [[]]
    # 填入的值等于 plan_search 输出：关键词（任意）、职位名称（目前）、城市、年限、学历、活跃度。
    assert [(f[0]['cls'], f[1]) for f in s.context.fills] == [('ant-select-selection-search-input', '示例职位甲'), ('ant-select-selection-search-input', '示例词一 示例词二')]  # 12-27：关键词最后填
    assert s.context.fills[0][0]['select'].startswith('ant-select ant-select-lg ant-select-auto-complete auto-select-base')
    assert s.context.chosen == ['包含任意关键词', '目前', '3天内活跃']
    assert {'示例城市甲', '5-10年', '本科', '搜索', '隐藏已查看', '隐藏已沟通'} <= set(clicked_texts(s))
    assert '隐藏已沟通' in clicked_texts(s) and 'ant-checkbox-wrapper-checked' in s.page.html.split('hide-chat-checkbox', 1)[1][:40]
    # 预算：1 次整页跳转加若干次页面操作；年龄、性别、写入按钮都没碰。
    assert s.navs == [ls.SEARCH_URL] and s.kinds.count('navigate') == 1 and s.kinds.count('click') >= 9 and s.kinds.count('type') == 2
    assert not any(c['forbidden'] for c in s.context.clicks) and not any(f[0]['forbidden'] for f in s.context.fills)
    assert not any('age' in (c['cls'] + str(c['select'])) or 'sexSelectStyle' in str(c['select']) for c in s.context.clicks)
    # 页面表达不了的条件跳过并记下；条件与结果数存在会话上。
    assert s._liepin_search['searches'] == [{'conditions': COND, 'total': 128, 'skipped': ['unified', 'industry']}] and s._liepin_search['job_id'] == '12345678'
    assert [(c['geek_id'], c['id_source'], c['contact_label']) for c in cards] == [
        ('a1b2c3d4e5f6', 'ext', '打招呼'), ('b2c3d4e5f6a1', 'ext', '打招呼'), ('c3d4e5f6a1b2', 'ext', '继续沟通'), ('d4e5f6a1b2c3', 'class', '打招呼')]
    assert cards[0]['platform_label'] == '测**' and '示例公司A' in cards[0]['work_history'] and '立即沟通' not in cards[0]['work_history']
    assert '暂不考虑' in cards[3]['availability'] and '6年' in cards[0]['summary']


async def test_title_scope_is_chosen_before_typing_so_the_box_stays_open(plans):
    # 12-01 首次演练现场：第二次搜索的职位名称范围选“目前”后条件框收起，“确定”不可见，点击超时，整批演练失败。
    # 先选范围、再输入职位名称（输入会重新展开条件框），最后点“确定”。
    s = Session()
    await ls.open_list(s, CASE)
    order = [('choose', c['text']) if 'ant-select-item-option' in c['cls'] else ('submit', None) for c in s.context.clicks if 'ant-select-item-option' in c['cls'] or 'shadow-box-submit-btn' in c['cls']]
    assert order == [('choose', '包含任意关键词'), ('choose', '目前'), ('submit', None), ('choose', '3天内活跃')]
    assert s.context.fills[0][1] == '示例职位甲'


async def test_hidden_box_submit_after_typing_skips_that_condition_12_03(plans, monkeypatch):
    # 12-03 13:33 现场（转自动后第一批）：输完职位名称后条件框没有展开，“确定”不可见，点击 15 秒超时，执行器出错暂停。
    # 现在只跳过这一项条件（按一次 Esc 收起、记下），其余条件照填、照常搜索，不让整批失败。
    s = Session()
    real_fill = Loc.fill
    async def fill(self, text, **kw):
        await real_fill(self, text, **kw)
        self.page.box_open = False   # 真实页面这次输入后没有展开条件框
    monkeypatch.setattr(Loc, 'fill', fill)
    await ls.open_list(s, CASE)
    search = s._liepin_search['searches'][0]
    assert 'titles' in search['skipped'] and 'Escape' in s.context.keys
    assert '搜索' in clicked_texts(s) and search['total'] == 128


async def test_keyword_suggestions_never_cover_the_conditions_below(plans):
    # 12-01 第三批演练现场：关键词输入后联想下拉没收起，盖住职位名称一行的“全部／目前／过往”，点击 15 秒超时、整批失败。
    # 12-27 起关键词最后填，不靠按 Esc 收下拉（Esc 会清空关键词）。
    s = Session()
    await ls.open_list(s, CASE)
    assert s.context.keys == [] and s.context.chosen[:2] == ['包含任意关键词', '目前']


def _keyword_at_submit(s):
    """记下每次点“搜索”那一刻关键词框里的字。"""
    seen = [];normal = s.clicks[ls.SEARCH_URL]
    def on_click(page, info):
        if 'search-btn' in info['cls']:seen.append(page.keyword())
        normal(page, info)
    s.clicks[ls.SEARCH_URL] = on_click;return seen


async def test_keywords_are_still_there_when_search_is_clicked_12_27(plans):
    # 12-27 14:01 猎聘现场：输完关键词按 Esc 收联想下拉，type="search" 的输入框被浏览器清空，两次搜索都没带关键词。
    s = Session();audits = _audited(s);seen = _keyword_at_submit(s)
    await ls.open_list(s, CASE)
    assert seen == ['示例词一 示例词二'] and audits[0]['applied']['keyword'] == '示例词一 示例词二' and audits[0]['not_applied'] == []


async def test_covered_condition_does_not_cost_the_keywords_12_27(plans):
    # 只去掉输完关键词的那次 Esc 不够：后面的条件被浮层盖住时还会按一次。关键词要在其他条件之后填。
    s = Session();seen = _keyword_at_submit(s);real = s.navigate
    async def navigate(url):
        await real(url)
        if url == ls.SEARCH_URL:s.page.cover = {'switch-type'}
    s.navigate = navigate
    await ls.open_list(s, CASE)
    assert 'Escape' in s.context.keys and seen == ['示例词一 示例词二']


@pytest.mark.parametrize('lost, tries, kept', [(1, 2, True), (9, 2, False)])
async def test_lost_keywords_are_refilled_once_then_searched_anyway_12_27(plans, monkeypatch, lost, tries, kept):
    # 点“搜索”前读回核对：没留住再填一次；还是没留住就照常搜索，记为没生效。
    s = Session();audits = _audited(s);normal = Loc.fill;left = [lost]
    async def fill(self, text, **kw):
        await normal(self, text, **kw)
        if self.page.keyword_focused and left[0]:left[0] -= 1;self.page.set_keyword('')
    monkeypatch.setattr(Loc, 'fill', fill)
    assert len(await ls.open_list(s, CASE)) == 4
    [kw] = audits
    assert sum(text == '示例词一 示例词二' for _, text in s.context.fills) == tries and len(_submits(s)) == 1
    assert ('keywords' in kw['skipped'], kw['not_applied']) == ((False, []) if kept else (True, ['keywords']))


async def test_old_keywords_do_not_stay_when_the_plan_has_none_12_27(monkeypatch):
    # 关键词现在真的会留在页面上：这次计划没有关键词，框里还留着上次的，就清掉再搜。
    async def plan_search(manager, case, history, *, llm=None):return {**COND, 'keywords': {'mode': 'any', 'words': []}}
    monkeypatch.setattr(ls, 'plan_search', plan_search)
    old = lambda: KEYWORD_INPUT.sub(lambda m: m.group(1) + '上次的词' + m.group(3), search_html(), count=1)
    s = Session(pages={ls.SEARCH_URL: old});seen = _keyword_at_submit(s)
    await ls.open_list(s, CASE)
    assert seen == ['']


async def test_ticks_wait_for_the_result_list_to_finish_loading(plans):
    # 12-01 第五批演练现场：勾上“隐藏已查看”后结果区转圈重新加载，紧接着点“隐藏已沟通”被加载遮罩挡住，15 秒超时、整批失败。
    s = Session()
    await ls.open_list(s, CASE)
    assert '隐藏已查看' in clicked_texts(s) and '隐藏已沟通' in clicked_texts(s)
    assert 'ant-spin-blur' not in s.page.html


@pytest.mark.parametrize('escapes', [True, False])
async def test_a_covered_condition_is_escaped_once_then_skipped(plans, escapes):
    # 12-01 第七批演练现场：关键词下方的帮助面板（不是 antd 下拉，Esc 未必收得掉）盖住职位名称的范围下拉，点击 15 秒超时、整批失败。
    # 现在点之前先看目标有没有被盖住：盖住先按一次 Esc；还盖住就只跳过这一项条件、记下，其余条件照填、照常搜索。
    s = Session()
    real = s.navigate
    async def navigate(url):
        await real(url)
        if url == ls.SEARCH_URL:s.page.cover, s.page.cover_escapes = {'switch-type'}, escapes
    s.navigate = navigate
    await ls.open_list(s, CASE)
    search = s._liepin_search['searches'][0]
    if escapes:assert 'titles' not in search['skipped'] and '目前' in s.context.chosen
    else:assert 'titles' in search['skipped'] and '目前' not in s.context.chosen and '示例职位甲' not in [f[1] for f in s.context.fills]
    assert '搜索' in clicked_texts(s) and search['total'] == 128


async def test_a_covered_hide_checkbox_is_recorded_unticked_not_a_failure(plans):
    # 12-01 第八批演练现场：“隐藏已沟通”被浮层盖住，按 Esc 后仍盖住，整批失败。勾选框只是筛选，没勾上记下、照常读卡片。
    s = Session()
    real = s.navigate
    async def navigate(url):
        await real(url)
        if url == ls.SEARCH_URL:s.page.cover, s.page.cover_escapes = {'label.hide-chat-checkbox\"'}, False
    s.navigate = navigate
    cards = await ls.open_list(s, CASE)
    assert 'unticked_hide_chat' in s._liepin_search['searches'][0]['skipped'] and cards


async def test_sticky_search_bar_over_the_toolbar_is_scrolled_away(plans):
    # 12-01 第九批演练现场：页面往下滚过后，找人页顶部吸顶的搜索栏（suck-top-box）压在结果工具栏上，“隐藏已沟通”一直没勾上。
    # 盖住它的是吸顶栏时先往上滚一点再看；滚开了就照常勾上。
    s = Session()
    real = s.navigate
    async def navigate(url):
        await real(url)
        if url == ls.SEARCH_URL:s.page.cover, s.page.cover_escapes, s.page.cover_by = {'label.hide-chat-checkbox\"'}, False, 'suck-top-box'
    s.navigate = navigate
    await ls.open_list(s, CASE)
    assert 'unticked_hide_chat' not in s._liepin_search['searches'][0]['skipped'] and '隐藏已沟通' in clicked_texts(s)
    assert any(isinstance(k, tuple) and k[0] == 'wheel' and k[1] < 0 for k in s.context.keys) and 'scroll' in s.kinds


async def test_first_search_learns_from_previous_batches(plans):
    # 12-01 演练现场：每批都从零定条件，连续几批都是 3000+。第一次定条件就带上本岗位以往几批的条件、结果数和通过初筛的人数（不带任何候选人资料）。
    old = {**COND, 'city': None}
    audit = [{'kind': 'outreach_rehearsal', 'details': {'searches': [{'conditions': old, 'total': 3001, 'skipped': ['industry']}, {'conditions': COND, 'total': 300, 'skipped': []}],
                                                        'people': [{'screening': {'outcome': 'pass'}}, {'screening': {'outcome': 'reject'}}, {'screening': None}]}},
             {'kind': 'search_plan', 'details': {}}]
    s = Session()
    await ls.open_list(s, {**CASE, 'audit': audit})
    assert plans[0] == [{'conditions': old, 'total': 3001, 'passed': 0, 'skipped': ['industry']}, {'conditions': COND, 'total': 300, 'passed': 1, 'skipped': []}]


async def test_open_list_retries_once_when_results_are_empty(plans):
    s = Session(totals=(0, 0))
    assert await ls.open_list(s, CASE) == []
    # 第 2 次带着 history：只有本批 plan_search 的输出、读到的结果数和没用上的条件名，没有页面文字；第 3 次不会发生。
    assert plans == [[], [{'conditions': COND, 'total': 0, 'passed': 0, 'reviewed': 0, 'rejected_by': {}, 'skipped': ['unified', 'industry'], 'level': 0}]]  # 12-01 起也带没用上的条件名；12-23 起带档位
    assert s.navs == [ls.SEARCH_URL, ls.SEARCH_URL] and [x['total'] for x in s._liepin_search['searches']] == [0, 0]


def _audited(s):
    runs = [];s.manager.cases = NS(audit=lambda case, kind, **d: runs.append(d) if kind == 'search_run' else None);return runs


async def test_wide_result_is_searched_once_more_before_reading_people_12_23(plans, monkeypatch):
    # 12-17～12-19 日报：猎聘搜索结果中位数 3000+，每批照样从第 1 页看人。超过 500 人先收紧重搜一次，再读卡片。
    reads = [];real = ls.read_cards
    async def read_cards(session):
        reads.append(session._liepin_search['total']);return await real(session)
    monkeypatch.setattr(ls, 'read_cards', read_cards)
    s = Session(totals=(501, 60));runs = _audited(s)
    assert len(await ls.open_list(s, CASE)) == 4 and reads == [60]
    assert [(r['total'], r['level'], r['narrowed']) for r in runs] == [(501, 0, False), (60, 1, True)]
    assert plans[1][-1]['total'] == 501 and plans[1][-1]['level'] == 0
    # 12-22 issue #75：审计另记页面读回的实际条件和没生效的条件名
    assert runs[0]['applied']['total'] == 501 and runs[0]['not_applied'] == []
    assert runs[0]['conditions'] == COND and runs[0]['skipped'] == ['unified', 'industry'] and runs[0]['reused'] is False


async def test_result_of_500_is_not_searched_again_12_23(plans):
    s = Session(totals=(500,));await ls.open_list(s, CASE);assert len(plans) == 1


async def test_still_wide_after_the_retry_is_used_12_23(plans):
    s = Session(totals=('3000+', '3000+', 60))
    assert len(await ls.open_list(s, CASE)) == 4 and len(plans) == 2 and s._liepin_search['level'] == 1
    ls.finish(s, 20);assert ls.continuable(s) == 'case1'   # 档位已到头：照旧接着看


async def test_retry_that_finds_nobody_ends_the_batch_12_23(plans):
    s = Session(totals=(3000, 0, 60));runs = _audited(s)
    assert await ls.open_list(s, CASE) == [] and len(plans) == 2
    assert ls.next_level(runs) == 0                        # 1 档搜到 0 人，下一批回到 0 档


@pytest.mark.parametrize('why', ['navigation', 'actions'])
async def test_no_retry_without_budget_and_the_wide_list_is_not_continued_12_23(plans, monkeypatch, why):
    logs = [];monkeypatch.setattr(ls, 'log', lambda category, **kw: logs.append(kw))
    s = Session(totals=(3000, 60), left=3 if why == 'navigation' else 6)
    if why == 'actions':s.manager.account_execution.budget_headroom = lambda need, **_kw: need < 50
    assert len(await ls.open_list(s, CASE)) == 4 and len(plans) == 1 and s._liepin_search['level'] == 0
    assert [x['reason'] for x in logs if x.get('step') == 'narrow_skipped'] == [why]
    ls.finish(s, 20);assert ls.continuable(s) is None and ls._why_not(s) == 'too_wide'


@pytest.fixture
def batches(monkeypatch):
    """12-23 终审：几批连着跑。真的定条件（liepin_search_plan），模型替身照抄历史里最后一次的条件（历史里没有的字段填 fill）；页面搜索换成按顺序给结果数。
    run(*totals) 跑一批，返回这批写的 search_run 审计；审计留在岗位上给下一批用。给了结果数就重新搜索（当作上一批的列表已过期），不给就接着看上一批的。"""
    from cloakup import liepin_search_plan as sp
    case = {**CASE, 'job': {'label': '测试职位A', 'snapshot': {'title': '测试职位A'}}, 'job_sourcing': {}, 'candidates': {}, 'audit': []}
    env = NS(case=case, histories=[], logs=[], fill={**COND, 'unified': None, 'industry': None, 'active': None}, session=Session())
    class Echo:
        async def json(self, *, content, **_kw):
            history = json.loads(content)['history'];env.histories.append(history)
            return {**env.fill, **(history[-1]['conditions'] if history else {})}
    monkeypatch.setattr(sp, '_model', lambda manager, llm:Echo())
    monkeypatch.setattr(ls, 'log', lambda category, **kw:env.logs.append(kw))
    env.session.manager.cases = NS(audit=lambda c, kind, **d:case['audit'].append({'kind': kind, 'at': 100.0 * (len(case['audit']) + 1), 'details': json.loads(json.dumps(d))}))
    async def run(*totals):
        left = list(totals);before = len(case['audit'])
        async def search(session, conditions):
            session.page = Page(session.context, ls.SEARCH_URL, search_html(left[0]));return left.pop(0), []
        monkeypatch.setattr(ls, '_search', search)
        if totals:env.session._liepin_search = None
        ls.reset(env.session, 'case1');env.cards = await ls.open_list(env.session, case);env.few = ls.too_few(env.session);ls.finish(env.session, 20)
        assert not left
        return [a['details'] for a in case['audit'][before:] if a['kind'] == 'search_run']
    env.run = run
    env.passed = lambda:case['candidates'].update({str(i):{'screening': {'at': case['audit'][-1]['at'] + 1, 'outcome': 'pass', 'items': []}} for i in range(2)})
    env.fix = lambda **fixed:case['job_sourcing'].update(search_preset={'fixed': fixed, 'note': ''})
    return env


async def test_a_list_kept_because_narrower_found_nobody_is_used_and_continued_12_23(batches):
    # 终审：0 档 800 人 → +1 档 0 人 → 0 档 800 人 → 又收紧……永远没人可看。上一次收紧后太少时，这次不再收紧，用这份列表，下一批接着看。
    first = await batches.run(800, 0)
    assert [(r['total'], r['level']) for r in first] == [(800, 0), (0, 1)] and batches.cards == [] and batches.few is True
    second = await batches.run(800)
    assert [(r['total'], r['level']) for r in second] == [(800, 0)] and len(batches.cards) == 4 and batches.few is False
    assert [x['reason'] for x in batches.logs if x.get('step') == 'narrow_skipped'] == ['too_few']
    assert ls.continuable(batches.session) == 'case1'
    assert await batches.run() == [] and batches.session._liepin_search['batches'] == 2
    # 再下一次重新搜索从 +1 档起，又是 0 人：当批放宽回 0 档，这份 800 人的列表同样可以接着看
    assert [(r['total'], r['level']) for r in await batches.run(0, 800)] == [(0, 1), (800, 0)] and ls.continuable(batches.session) == 'case1'


async def test_wide_result_is_still_narrowed_when_the_last_few_was_not_one_level_up_12_23(batches):
    assert len(await batches.run(20)) == 1 and batches.few is True         # 0 档 20 人
    assert len(await batches.run(30)) == 1 and batches.few is True         # -1 档 30 人
    assert len(await batches.run(20)) == 1 and batches.few is False        # -2 档：到头，不能再放宽
    assert [r['level'] for r in await batches.run(800, 60)] == [-2, -1]    # 上一次就是 -2 档：800 人照常收紧


async def test_raised_years_are_counted_once_across_batches_12_23(batches):
    # 终审：历史里带着加过 2 年的工龄，模型照抄后又加 2 年：5-10年 → 7 → 9 → 11……
    years = lambda runs:[(r['level'], r['conditions']['years'], r.get('years_base')) for r in runs]
    raised = (1, [7, 50], '5-10年')
    assert years(await batches.run(800, 800)) == [(0, '5-10年', None), raised]
    for _ in range(2):
        assert years(await batches.run(300)) == [raised]
    assert all(h['conditions']['years'] == '5-10年' for sent in batches.histories for h in sent)
    # 直接沿用的条件也带着原值，不会从这一批起丢掉
    batches.passed();asked = len(batches.histories);reused = await batches.run(20)
    assert years(reused) == [raised] and reused[0]['reused'] is True and len(batches.histories) == asked
    assert years(await batches.run(200)) == [(0, '5-10年', None)]           # 20 人太少，回到 0 档：也回到原来的工龄


async def test_unfixed_conditions_are_planned_again_and_not_echoed_12_23(batches):
    # 终审：上一批效果好就沿用条件，管理员取消固定的城市、公司、职位名称一直留着；重新定条件时历史里也不能带着旧值让模型照抄。
    batches.fix(city='示例城市乙', companies={'scope': 'all', 'words': ['示例公司乙']}, education='硕士')
    [first] = await batches.run(200)
    assert first['fixed'] == ['city', 'companies', 'education'] and first['conditions']['city'] == '示例城市乙'
    batches.passed();[again] = await batches.run(200)
    assert again['reused'] is True and again['fixed'] == first['fixed']     # 还固定着：照旧沿用
    batches.case['candidates'].clear();batches.passed();batches.fix(education='硕士');batches.fill['city'] = None
    [planned] = await batches.run(200)
    assert planned['reused'] is False and planned['fixed'] == ['education']
    assert planned['conditions']['city'] is None and planned['conditions']['companies']['words'] == [] and planned['conditions']['education'] == '硕士'
    assert all(not {'city', 'companies'} & set(h['conditions']) and h['conditions']['education'] == '硕士' for h in batches.histories[-1])


async def test_same_conditions_are_not_searched_again_12_23(monkeypatch):
    async def plan_search(manager, case, history, *, llm=None):return COND
    monkeypatch.setattr(ls, 'plan_search', plan_search)
    s = Session(totals=(3000, 60))
    assert len(await ls.open_list(s, CASE)) == 4 and s.navs == [ls.SEARCH_URL]
    ls.finish(s, 20);assert ls.continuable(s) == 'case1'   # 已经没有更窄的条件：别每批都重搜


async def test_wide_result_is_kept_when_replanning_fails_12_23(monkeypatch):
    calls = []
    async def plan_search(manager, case, history, *, llm=None):
        calls.append(1)
        if len(calls) > 1:raise ls.ScreeningUnavailable('模型定搜索条件暂不可用')
        return COND
    monkeypatch.setattr(ls, 'plan_search', plan_search)
    s = Session(totals=(3000,))
    assert len(await ls.open_list(s, CASE)) == 4 and s.navs == [ls.SEARCH_URL] and len(calls) == 2


async def test_replanning_failure_after_nobody_found_still_raises_12_23(monkeypatch):
    calls = []
    async def plan_search(manager, case, history, *, llm=None):
        calls.append(1)
        if len(calls) > 1:raise ls.ScreeningUnavailable('模型定搜索条件暂不可用')
        return COND
    monkeypatch.setattr(ls, 'plan_search', plan_search)
    with pytest.raises(ls.ScreeningUnavailable):await ls.open_list(Session(totals=(0,)), CASE)


def test_retry_room_covers_the_search_and_the_usual_reserve_12_23():
    from cloakup import autopilot
    assert ls.RESEARCH_ACTION_NEED == 20 + autopilot.ACTION_HEADROOM + autopilot.OUTREACH_INBOX_RESERVE


async def test_good_conditions_from_the_last_batch_are_reused_12_04(plans):
    # 统一方案第 3 条：上一批的搜索结果在 50～500、审阅至少 2 人且通过过半，这一批直接沿用这组条件，不问模型；第 1 条：正式批次的历史来自 search_run 审计与初筛结论。
    case = {**CASE, 'job_sourcing': {'must_haves': []}, 'audit': [{'kind': 'search_run', 'at': 100.0, 'details': {'conditions': COND, 'total': 128, 'skipped': []}}],
            'candidates': {'a': {'screening': {'at': 110.0, 'outcome': 'pass', 'items': []}}, 'b': {'screening': {'at': 120.0, 'outcome': 'pass', 'items': []}}}}
    audits = []
    s = Session();s.manager.cases = NS(audit=lambda c, kind, **d: audits.append((kind, d)))
    assert len(await ls.open_list(s, case)) == 4 and plans == [] and audits[0][1]['reused'] is True and audits[0][1]['conditions'] == COND
    assert audits[0][1]['level'] == 0 and audits[0][1]['narrowed'] is False
    narrower = {**case, 'audit': [{**case['audit'][0], 'details': {**case['audit'][0]['details'], 'level': -1}}]}
    s2 = Session();runs = _audited(s2);await ls.open_list(s2, narrower)
    assert plans == [] and runs[0]['reused'] is True and runs[0]['level'] == -1  # 12-23：沿用的条件照样记档位，下一批不会掉回 0 档
    bad = {**case, 'candidates': {'a': {'screening': {'at': 110.0, 'outcome': 'reject', 'items': []}}, 'b': {'screening': {'at': 120.0, 'outcome': 'pass', 'items': []}}}}
    s = Session();await ls.open_list(s, bad)
    assert len(plans) == 1 and plans[0][-1]['reviewed'] == 2 and plans[0][-1]['passed'] == 1


async def test_back_to_chat_ends_the_batch_so_the_next_open_list_searches_again(plans):
    # fix round 1 Minor 4：调用方忘了 reset，回沟通页后下一批照样重新定条件、搜索；本批记录仍留着给调用方。
    s = Session(totals=(128, 128))
    await ls.open_list(s, CASE)
    assert await ls.back_to_chat(s) is True and s._liepin_search['ended'] is True and s._liepin_search['searches']
    assert len(await ls.open_list(s, CASE)) == 4 and len(plans) == 2


async def test_back_to_chat_winds_down_past_the_navigation_budget(plans):
    # 终审 Important 2：回沟通页是收尾（与登录后回原页面相同）：照常计数、不被整页跳转余量拦下。
    # 12-13 日报：找人页在单独的标签页里，回沟通页不再跳转：关掉找人标签页（收尾）、切回沟通页标签页。
    s = Session()
    await ls.open_list(s, CASE)
    s.manager.account_execution.left = 0
    assert await ls.back_to_chat(s) is True and s.navs == [ls.SEARCH_URL] and s.exempt_kinds == ['close_tab']
    assert len(s.context.pages) == 1 and liepin_chat.is_chat_page(s.page)
    # 找不到沟通页（只有一个标签页、停在找人页）时照旧在这个标签页里跳回沟通页，最多 1 次。
    s = Session();s.page.url = ls.SEARCH_URL;s.page.html = search_html()
    await ls.open_list(s, CASE)
    s.manager.account_execution.left = 0
    assert await ls.back_to_chat(s) is True and s.navs == [ls.SEARCH_URL, liepin_chat.CHAT_URL] and s.exempt_kinds == ['navigate'] and len(s.context.pages) == 1


class BudgetSession(Session):
    """页面操作预算替身：exhausted 后非收尾的页面动作抛 ActionBudgetExhausted；收尾（_budget_exempt）照常做并记下。整页跳转按 6 次每小时计。"""
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw);self.exhausted = False
        self.manager.account_execution = NS(navigation_room=lambda need, **_kw: 6 - self.kinds.count('navigate') >= need)
    def _gate(self, kind):
        if getattr(self, '_budget_exempt', False):self.exempt_kinds.append(kind)
        elif self.exhausted:raise ActionBudgetExhausted('hour', None)
    async def navigate(self, url):
        self._gate('navigate');await super().navigate(url)
    async def _act(self, kind, fn):
        self._gate(kind);return await super()._act(kind, fn)


async def test_action_budget_running_out_still_closes_the_detail_and_returns_to_chat(plans):
    # 终审 Important 2：详情开着时页面操作用完：关详情、回沟通页走收尾，不被拦，不留标签页、会话不停在找人页。
    s = BudgetSession()
    cards = await ls.open_list(s, CASE)
    await ls.open_profile(s, cards[0]['geek_id'], '12345678', '测试职位A')
    s.exhausted = True
    with pytest.raises(ActionBudgetExhausted):await ls.close_profile(s)
    assert await ls.back_to_chat(s) is True
    assert len(s.context.pages) == 1 and s._boss_recommend_detail is None and liepin_chat.is_chat_page(s.page) and s.exempt_kinds == ['close_tab', 'close_tab']  # 详情、找人标签页（12-13 日报）


async def test_a_full_batch_reads_greetings_within_six_navigations(plans):
    # 终审 Important 1：找人 1 次 + 3 份详情 3 次 + 从找人页去打招呼语页再回沟通页 2 次 = 6 次，正好在每小时 6 次以内；回沟通页不再跳转。
    # 12-13 日报：打招呼语页开在找人标签页里，读完关掉它、切回沟通页标签页，不再跳回沟通页：共 5 次。
    s = BudgetSession()
    cards = await ls.open_list(s, CASE)
    for card in [c for c in cards if c['contact_label'] == '打招呼'][:3]:
        await ls.open_profile(s, card['geek_id'], '12345678', '测试职位A')
        assert await ls.close_profile(s) is True
    assert (await ls.read_greetings(s))['by_job']
    assert len(s.context.pages) == 1 and liepin_chat.is_chat_page(s.page) and s.context.pages[0] is s.page
    assert await ls.back_to_chat(s) is True and s.kinds.count('navigate') == 5 and s.navs[-1] == ls.GREETING_URL and s.exempt_kinds == ['close_tab']


async def test_read_greetings_closes_a_leftover_detail_first(plans):
    s = BudgetSession()
    cards = await ls.open_list(s, CASE)
    await ls.open_profile(s, cards[0]['geek_id'], '12345678', '测试职位A')
    await ls.read_greetings(s)
    assert len(s.context.pages) == 1 and s._boss_recommend_detail is None and liepin_chat.is_chat_page(s.page) and s.exempt_kinds == ['close_tab', 'close_tab']


async def test_open_list_skips_the_retry_without_navigation_headroom(plans):
    s = Session(totals=(0,), left=3)  # 第 1 次够（搜索 + 回沟通页），再搜一次还要留打开详情的余量：不够就不再搜
    assert await ls.open_list(s, CASE) == [] and len(plans) == 1 and s.navs == [ls.SEARCH_URL]


async def test_reentry_in_the_same_batch_does_not_search_again(plans):
    s = Session()
    await ls.open_list(s, CASE)
    assert len(await ls.open_list(s, CASE)) == 4 and len(plans) == 1 and s.navs == [ls.SEARCH_URL]
    s.page.url = liepin_chat.CHAT_URL
    assert await ls.open_list(s, CASE) == [] and len(plans) == 1
    ls.reset(s)
    assert s._liepin_search is None


async def test_leftover_conditions_are_cleared_and_unlisted_options_skipped(monkeypatch, plans):
    # 打开找人页时带着上次留下的条件：先点一次“清空”；页面上没有的活跃度选项按 Esc 收起下拉、记为跳过；页面文字（条件标签）不进 history。
    s = Session(totals=(0, 60), pages={ls.SEARCH_URL: lambda: search_html().replace('<!--CHIPS-->', CHIP)})
    async def plan_search(manager, case, history, *, llm=None):
        plans.append(json.loads(json.dumps(history, ensure_ascii=False)));return {**COND, 'active': '半年内活跃', 'education': '页面没有的学历'}
    monkeypatch.setattr(ls, 'plan_search', plan_search)
    await ls.open_list(s, CASE)
    assert clicked_texts(s).count('清空') == 2 and s.context.keys == ['Escape'] * 2  # 每次搜索：活跃度没这一项收起 1 次
    assert s._liepin_search['searches'][0]['skipped'] == ['education', 'unified', 'industry', 'active']
    assert '上次的条件甲' not in json.dumps(plans, ensure_ascii=False) and plans[1][0]['total'] == 0


async def test_custom_year_range_uses_the_custom_inputs(monkeypatch):
    async def plan_search(manager, case, history, *, llm=None):return {**COND, 'years': [2, 4], 'titles': {'scope': 'all', 'words': []}, 'keywords': {'mode': 'all', 'words': ['示例词一']}}
    monkeypatch.setattr(ls, 'plan_search', plan_search)
    s = Session()
    await ls.open_list(s, CASE)
    assert [(f[0]['cls'], f[1]) for f in s.context.fills][:2] == [('ant-input ant-input-disabled ant-input-lg interval-input', '2'), ('ant-input ant-input-disabled ant-input-lg interval-input', '4')]
    assert '自定义' in clicked_texts(s) and s.context.chosen == ['3天内活跃']  # 关键词方式已是“全部”、职位名称没有词：不动这两个下拉


async def test_detail_in_new_tab_is_closed_and_chat_tab_stays(plans):
    s = Session()
    chat_page = s.page
    cards = await ls.open_list(s, CASE)
    search_page = s.page
    # 12-13 日报：找人页开在单独的标签页里，沟通页标签页留着、没被跳走。
    assert search_page is not chat_page and s.context.pages == [chat_page, search_page] and liepin_chat.is_chat_page(chat_page)
    out = await ls.open_profile(s, cards[0]['geek_id'], '12345678', '测试职位A')
    assert out['geek_id'] == 'a1b2c3d4e5f6' and len(s.context.pages) == 3 and s.page is search_page
    detail = s._boss_recommend_detail
    assert detail['page'] is s.context.pages[2] and detail['res_id_encode'] == 'a1b2c3d4e5f6'
    assert '负责示例工作一' in detail['overview'] and '示例大学' in detail['overview'] and '求职意向' in detail['overview']
    assert '对方尚未授权' not in detail['overview'] and '测**' not in detail['overview'] and '联系方式' not in detail['overview']
    # 打开详情按 1 次整页跳转计（点击以 navigate 计），关闭标签页是页面操作；开找人标签页计 1 次页面操作。
    assert s.kinds[:2] == ['open_tab', 'navigate'] and s.kinds.count('navigate') == 2 and s.navs == [ls.SEARCH_URL]
    assert await ls.close_profile(s) is True
    assert s.context.pages == [chat_page, search_page] and s._boss_recommend_detail is None and s.kinds[-1] == 'close_tab'
    await ls.verify_list(s, '12345678', '测试职位A')
    assert len(await ls.read_cards(s)) == 4
    # 演练收尾回沟通页：关掉找人标签页、切回沟通页标签页，不跳转；执行器下一轮能找到唯一的沟通页。
    assert await ls.back_to_chat(s) is True and s.navs == [ls.SEARCH_URL] and s.context.pages == [chat_page]
    assert liepin_chat._selection_page(s) is chat_page
    assert await ls.back_to_chat(s) is True and len(s.navs) == 1  # 已在沟通页：不再跳转


async def test_detail_open_needs_navigation_headroom(plans):
    s = Session()
    cards = await ls.open_list(s, CASE)
    s.manager.account_execution.left = 1
    clicks = len(s.context.clicks)
    with pytest.raises(ActionBudgetExhausted) as caught:await ls.open_profile(s, cards[0]['geek_id'], '12345678', '测试职位A')
    assert caught.value.scope == 'navigate' and caught.value.error_code == 'action_budget'
    assert len(s.context.clicks) == clicks and len(s.context.pages) == 2  # 沟通页 + 找人标签页（12-13 日报），没有开详情


async def test_open_profile_refuses_contacted_or_missing_cards(plans):
    s = Session()
    await ls.open_list(s, CASE)
    with pytest.raises(ProfileChanged):await ls.open_profile(s, 'c3d4e5f6a1b2', '12345678', '测试职位A')  # 继续沟通
    with pytest.raises(ProfileChanged):await ls.open_profile(s, 'zzzzzzzzzzzz', '12345678', '测试职位A')
    with pytest.raises(SourcingError):await ls.open_profile(s, 'a1b2c3d4e5f6', '99999999', '别的职位')  # 不是本岗位这一批
    assert len(s.context.pages) == 2


async def test_open_profile_closes_a_detail_that_does_not_match_the_card(plans):
    s = Session()
    s.context.detail_ids['a1b2c3d4e5f6'] = 'ffffffffffff'
    await ls.open_list(s, CASE)
    with pytest.raises(ProfileChanged):await ls.open_profile(s, 'a1b2c3d4e5f6', '12345678', '测试职位A')
    assert len(s.context.pages) == 2 and s._boss_recommend_detail is None


async def test_class_source_card_with_a_different_detail_id_is_refused(plans):
    # fix round 1 Important 1：标识取自行类名的卡片，详情网址里的 res_id_encode 不同也要放下（失败即关），不再接受。
    s = Session()
    s.context.detail_ids['d4e5f6a1b2c3'] = 'ffffffffffff'
    cards = await ls.open_list(s, CASE)
    assert cards[3]['id_source'] == 'class'
    with pytest.raises(ProfileChanged):await ls.open_profile(s, 'd4e5f6a1b2c3', '12345678', '测试职位A')
    assert len(s.context.pages) == 2 and s._boss_recommend_detail is None and s.kinds[-1] == 'close_tab'
    s.context.detail_ids.clear()
    assert (await ls.open_profile(s, 'd4e5f6a1b2c3', '12345678', '测试职位A'))['geek_id'] == 'd4e5f6a1b2c3'


async def test_list_redrawn_before_the_click_opens_nobody(plans):
    # fix round 1 Important 1：节奏等待期间列表重画、同一位置换了人：点击前当场核对卡片行标识，对不上就不点。
    s = Session()
    cards = await ls.open_list(s, CASE)
    def swap(kind):
        if kind == 'navigate':s.page.html = s.page.html.replace('r-a1b2c3d4e5f6 ', 'r-zzzzzzzzzzzz ').replace('%22a1b2c3d4e5f6%22', '%22zzzzzzzzzzzz%22')
    s.before_act = swap
    clicks = len(s.context.clicks)
    with pytest.raises(ProfileChanged):await ls.open_profile(s, cards[0]['geek_id'], '12345678', '测试职位A')
    assert len(s.context.clicks) == clicks and len(s.context.pages) == 2


async def test_click_that_opens_no_resume_tab_closes_what_it_opened(plans):
    # fix round 1 Minor 1：点开后不是唯一的简历标签页：关掉这次新开的标签页，不留没人看着的标签页。
    s = Session()
    s.context.detail_url = 'https://h.liepin.com/other/page'
    cards = await ls.open_list(s, CASE)
    with pytest.raises(SourcingError) as caught:await ls.open_profile(s, cards[0]['geek_id'], '12345678', '测试职位A')
    assert caught.value.error_level == 'item' and len(s.context.pages) == 2 and s.context.pages[1] is s.page and s.kinds[-1] == 'close_tab'


async def test_write_buttons_are_never_clicked(plans):
    s = Session(resume_html=fixture('resume.html').replace('<!--PROMO-->', PROMO.replace('TEXT', '金领券低至3.4折') + '<!--/PROMO-->'))
    html = fixture('search.html') + fixture('resume.html')
    assert all(w in html for w in ('立即沟通', '立即开聊', '超级聊聊', '保存条件', '批量查看', '查看联系方式', '索要附件'))
    cards = await ls.open_list(s, CASE)
    for card in (cards[0], cards[1]):
        await ls.open_profile(s, card['geek_id'], '12345678', '测试职位A')
        assert await ls.close_profile(s) is True
    await ls.read_greetings(s)
    assert s.context.clicks and not any(c['forbidden'] for c in s.context.clicks)
    assert not any(w in c['text'] for c in s.context.clicks for w in WRITE_WORDS if c['text'] != '按职位设置'), clicked_texts(s)  # 分类标签“按职位设置”是只读点击
    # 写入按钮不在允许点击的登记项里；当场核对挡住落在年龄区域里的目标。
    with pytest.raises(SourcingError):await ls._click(s, s.page, ls.GREETING_PATH, [('search.card_button', None)])
    await ls.back_to_chat(s);await s.navigate(ls.SEARCH_URL)
    with pytest.raises(SourcingError, match='写入按钮或不使用的条件'):await ls._click(s, s.page, ls.SEARCH_PATH, [('search.other_item', 0), ('search.box_submit', None)])


async def test_promo_popup_is_closed_only_via_its_close(plans):
    s = Session(resume_html=fixture('resume.html').replace('<!--PROMO-->', PROMO.replace('TEXT', '金领券低至3.4折') + '<!--/PROMO-->'))
    cards = await ls.open_list(s, CASE)
    await ls.open_profile(s, cards[0]['geek_id'], '12345678', '测试职位A')
    on_detail = [c for c in s.context.clicks if 'resume' in c['page']]
    assert [(c['cls'], c['text']) for c in on_detail] == [('ant-modal-close', '×')]
    assert 'ant-modal-root' not in s.context.pages[1].html and s._boss_recommend_detail['overview']


@pytest.mark.parametrize('text,error', [('金领券低至3.4折，账号异常请处理', PlatformRiskNotice), ('您有一条新的服务通知', SourcingError)])
async def test_risky_or_unknown_popup_on_the_detail_still_stops(plans, text, error):
    s = Session(resume_html=fixture('resume.html').replace('<!--PROMO-->', PROMO.replace('TEXT', text).replace('立即抢!', '我知道了') + '<!--/PROMO-->'))
    cards = await ls.open_list(s, CASE)
    with pytest.raises(error) as caught:await ls.open_profile(s, cards[0]['geek_id'], '12345678', '测试职位A')
    assert not any('resume' in c['page'] for c in s.context.clicks)  # 弹窗上什么都没点
    if error is SourcingError:assert caught.value.error_level == 'page' and caught.value.error_code == 'unknown_dialog'
    else:assert s.risks


@pytest.mark.parametrize('variant', ['two_closes', 'two_dialogs', 'challenge'])
async def test_promo_like_popups_that_do_not_fit_are_not_touched(plans, variant):
    # fix round 1 Minor 2、5：两个关闭、两个弹窗都不算促销弹窗，按未识别弹窗停下；页面要求验证时先按验证停下，不去关弹窗。
    promo = PROMO.replace('TEXT', '金领券低至3.4折')
    if variant == 'two_closes':promo = promo.replace('<div class="ant-modal-body">', '<div class="ant-modal-body"><button type="button" class="ant-modal-close"><span>×</span></button>')
    if variant == 'two_dialogs':promo = promo + PROMO.replace('TEXT', '示例券').replace('ant-modal-root', 'ant-modal-root second')
    if variant == 'challenge':promo = promo + '<div class="nc-captcha-box">拖动滑块</div>'
    s = Session(resume_html=fixture('resume.html').replace('<!--PROMO-->', promo + '<!--/PROMO-->'))
    cards = await ls.open_list(s, CASE)
    with pytest.raises(SourcingError) as caught:await ls.open_profile(s, cards[0]['geek_id'], '12345678', '测试职位A')
    assert not any('resume' in c['page'] for c in s.context.clicks) and not s.risks
    assert caught.value.error_level == 'page' and caught.value.error_code == ('verification_required' if variant == 'challenge' else 'unknown_dialog')


async def test_risk_dialog_on_search_page_stops(plans):
    s = Session(pages={ls.SEARCH_URL: lambda: fixture('risk_dialog.html')})
    with pytest.raises(PlatformRiskNotice):await ls.open_list(s, CASE)
    assert s.risks and s.navs == [ls.SEARCH_URL] and not s.context.clicks and not s.context.fills


async def test_draft_in_the_chat_editor_keeps_us_on_the_chat_page(plans):
    s = Session()
    s.page.html = fixture('chat_read.html').replace('im-ui-textarea"></textarea>', 'im-ui-textarea">没发出去的文字</textarea>')
    with pytest.raises(SourcingError) as caught:await ls.open_list(s, CASE)
    assert caught.value.error_code == 'draft_present' and s.navs == []


@pytest.mark.parametrize('by_job,expected', [
    ('greetings_by_job_empty.html', {}),
    ('one', {'测试职位A': '你好，测试职位A 的示例打招呼语。'}),
    ('greetings_by_job.html', {'测试职位A': '你好，测试职位A 的示例打招呼语。', '测试职位B': '你好，测试职位B 的示例打招呼语。'})])
async def test_read_greetings_returns_all_texts(by_job, expected):
    html = fixture('greetings_by_job.html')
    if by_job == 'one':html = html[:html.index('<div class="by-position-setting-item">', html.index('by-position-setting-item') + 10)] + html[html.index('<span class="ant-typography'):]
    else:html = fixture(by_job)
    s = Session(by_job=html)
    s.page.url = ls.SEARCH_URL;s.page.html = search_html()
    assert await ls.read_greetings(s) == {'selected': '你好，看了你的简历，方便聊聊吗？', 'by_job': expected}
    assert s.navs == [ls.GREETING_URL, liepin_chat.CHAT_URL] and clicked_texts(s) == ['按职位设置']


async def test_read_greetings_without_a_selected_one_and_budget():
    s = Session(pages={ls.GREETING_URL: lambda: fixture('greetings.html').replace(' text-radio-active', '')})
    assert (await ls.read_greetings(s))['selected'] is None
    # fix round 1 Minor 3：“按职位设置”标签找不到、或条目读不全：by_job 为 None（{} 表示读到了、没有设置）。
    s = Session(pages={ls.GREETING_URL: lambda: fixture('greetings.html').replace('按职位设置', '别的分类')})
    assert await ls.read_greetings(s) == {'selected': '你好，看了你的简历，方便聊聊吗？', 'by_job': None} and not s.context.clicks
    s = Session(by_job=fixture('greetings_by_job.html').replace('<div class="by-position-setting-item-content">你好，测试职位B 的示例打招呼语。</div>', ''))
    assert (await ls.read_greetings(s))['by_job'] is None
    s = Session(left=1)
    with pytest.raises(ActionBudgetExhausted):await ls.read_greetings(s)
    assert s.navs == []


async def test_greeting_is_reusable_and_write_members_refuse(monkeypatch):
    import dataclasses
    from cloakup import sourcing_platform as sp
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(sp.adapter_for('liepin'), outreach_enabled=False))  # 12-02 第 3b 批 Task 8：真适配已放开首聊，这里测没放开时的第二道闸
    r = ls.recommend
    assert r.greeting_reusable(None, {}, None, {}) is True and r.RECOMMEND_URL == ls.SEARCH_URL
    # 12-02 第 3b 批 Task 4 fix round 1：首聊页面动作已有真实现（liepin_contact），但猎聘适配没放开首聊（outreach_enabled=False）时照旧一建就拒绝。
    with pytest.raises(PlatformWriteDisabled):r.BossRecommendContact(None, require_greeting_proof=False)
    with pytest.raises(PlatformWriteDisabled):await r.switch_job(None, 'j', 't')
    with pytest.raises(PlatformWriteDisabled):r.checked_filters([])
    assert r.job_identity(CASE) == '12345678' and r.card_fingerprint({'geek_id': 'a'}) == r.card_fingerprint({'geek_id': 'a', 'id_source': 'ext'})
    assert await r.close_profile(None) is False


def test_adapter_uses_the_search_namespace():
    from cloakup import sourcing_platform as sp
    assert sp.adapter_for('liepin').recommend is ls.recommend


def test_search_page_never_lists_age_or_gender_targets():
    # 年龄、性别条件所在区域都在禁区里；允许点击的登记项不包括它们。
    assert {'search.age', 'search.gender'}.isdisjoint(ls.CLICKABLE)
    page = fixture('search.html')
    assert run('setup(V.html,V.url);return document.querySelectorAll(V.f).length', html=page, url=ls.SEARCH_URL, f=ls.FORBIDDEN) >= 10
    assert evaluate(page, ls.FORM_JS, ls.SEARCH_URL)['other'][1]['title'] == '活跃度'


async def test_search_page_is_brought_to_front_after_navigating_12_02(plans, monkeypatch):
    # 12-02 16:18／16:27：找人页在后台标签页里（前台是恢复出来的空白页或详情页），后台不跑动画帧，“全部／目前／过往”下拉点击 15 秒超时。
    # 跳到找人页后先把它切到前台，再填条件。
    s = Session()
    order = []
    async def front(page):order.append(('front', page.url))
    monkeypatch.setattr(Page, 'bring_to_front', front)  # 12-13 日报：找人页在新开的标签页里，切前台的是那个标签页
    real_click = ls._click
    async def click(session, page, path, chain, **kw):
        order.append(('click', page.url));return await real_click(session, page, path, chain, **kw)
    monkeypatch.setattr(ls, '_click', click)
    await ls.open_list(s, CASE)
    first_click = next(i for i, e in enumerate(order) if e[0] == 'click')
    assert ('front', ls.SEARCH_URL) in order[:first_click]


async def test_search_records_what_the_page_remembered_without_extra_page_actions_12_11(plans, monkeypatch):
    # 12-11 采集（方案第 0 步）：猎聘找人页会留着上次的条件，现在每批都清空重填（搜索设置占首聊页面操作的一半以上）。
    # 清空之前、搜索之后各读一眼页面上的条件，和上一批填的比对后记日志；只读，不多点一下，读不出来也不影响这一批。
    logs = []
    monkeypatch.setattr(ls, 'log', lambda category, **kw: logs.append((category, kw)))
    plain = Session();await ls.open_list(plain, CASE)
    logs.clear();plans.clear()
    s = Session(totals=(128, 128));await ls.open_list(s, CASE)
    assert s.kinds == plain.kinds                                   # 页面操作一下不多
    [first] = [kw for cat, kw in logs if kw.get('step') == 'condition_memory']
    assert first['case_id'] == 'case1' and first['had_last'] is False and first['same_conditions'] is None and first['left_same_as_last'] is None
    assert isinstance(first['left']['chips'], list) and isinstance(first['filled']['chips'], list) and first['filled']['total'] == 128
    assert set(first['left']) == {'chips', 'keyword', 'mode', 'city', 'expected_city', 'years', 'education', 'school', 'enrollment', 'active', 'job_hop', 'total', 'cards', 'loading'}
    ls.reset(s);logs.clear()
    async def same(manager, case, history, *, llm=None):return COND
    monkeypatch.setattr(ls, 'plan_search', same)
    await ls.open_list(s, CASE)
    [second] = [kw for cat, kw in logs if kw.get('step') == 'condition_memory']
    assert second['had_last'] is True and second['same_conditions'] is True and second['left_same_as_last'] in (True, False)


async def test_condition_memory_read_failure_does_not_stop_the_search_12_11(plans, monkeypatch):
    async def broken(page):raise RuntimeError('probe failed')
    monkeypatch.setattr(ls, '_memory', broken)
    s = Session()
    assert len(await ls.open_list(s, CASE)) == 4 and s._liepin_search['total'] == 128


async def test_next_batch_of_the_same_job_continues_the_open_list_12_12(plans):
    # 12-12 猎聘现场：当天 750 次页面操作 16:08 用完；有记录的 5 批每批搜出 29–30 张卡片、只看了 1–5 张，剩 24–29 张没看，
    # 下一批又重新填一遍条件搜索（一次约 19 次页面操作）。上一批的列表还开着、还有没看的卡片时，同一岗位的下一批接着看，不再搜索。
    audits = [];s = Session(totals=(128, 128));s.manager.cases = NS(audit=lambda case, kind, **kw: audits.append(kind))
    assert ls.continuable(s) is None
    first = await ls.open_list(s, CASE)
    assert ls.continuable(s) is None  # 批次还没结束
    ls.finish(s, 24)
    assert ls.continuable(s) == 'case1'
    kinds = list(s.kinds);ls.reset(s, 'case1')
    cards = await ls.open_list(s, CASE)
    assert [c['geek_id'] for c in cards] == [c['geek_id'] for c in first] and len(plans) == 1 and s.navs == [ls.SEARCH_URL] and s.kinds == kinds
    assert audits == ['search_run'] and s._liepin_search['batches'] == 2 and s._liepin_search['searches'] == [] and ls.continued(s)
    assert len(await ls.open_list(s, CASE)) == 4 and len(plans) == 1  # 同一批里再次进入照旧只重读
    # 连着做满 LIST_CONTINUE_BATCHES 批后不再接着看，重新搜索
    ls.finish(s, 20);assert ls.continuable(s) == 'case1'
    ls.reset(s, 'case1');await ls.open_list(s, CASE);ls.finish(s, 16)
    assert s._liepin_search['batches'] == 3 == ls.LIST_CONTINUE_BATCHES and ls.continuable(s) is None
    ls.reset(s, 'case1');assert s._liepin_search is None


async def test_open_list_is_not_continued_when_it_should_not_be_12_12(monkeypatch):
    plans = []
    async def plan_search(manager, case, history, *, llm=None):
        plans.append(1);return COND
    monkeypatch.setattr(ls, 'plan_search', plan_search)
    async def batch(s, left=24):
        await ls.open_list(s, CASE);ls.finish(s, left);return s
    assert ls.continuable(await batch(Session(), 0)) is None and ls.continuable(await batch(Session(), None)) is None  # 看完了，或没有计数
    s = await batch(Session());s._liepin_search['started_at'] -= ls.LIST_CONTINUE_SECONDS + 1
    assert ls.continuable(s) is None  # 列表太旧
    s = await batch(Session());await s.navigate(liepin_chat.CHAT_URL)
    assert ls.continuable(s) is None  # 中间去读了沟通列表，结果页已经不在
    s = await batch(Session(totals=(128, 128)));ls.reset(s, 'other')
    assert s._liepin_search is None  # 换了岗位：清掉，照旧搜索
    s = await batch(Session(totals=(128, 128)));ls.reset(s)
    assert s._liepin_search is None  # 演练等不带岗位的调用：清掉
    await ls.open_list(s, CASE);assert len(plans) == 7 and not ls.continued(s)  # 六次各搜一次，清掉之后这一次也重新搜


async def test_continued_list_that_cannot_be_read_falls_back_to_a_fresh_search_12_12(plans):
    s = Session(totals=(128, 128));await ls.open_list(s, CASE);ls.finish(s, 24);ls.reset(s, 'case1')
    s.page.html = '<html><body></body></html>'
    cards = await ls.open_list(s, CASE)
    assert len(cards) == 4 and len(plans) == 2 and s.navs == [ls.SEARCH_URL] * 2 and not ls.continued(s)


def test_executor_can_reach_the_list_continuation_through_the_adapter_12_13():
    """12-13 现场：上线后一上午 6 批首聊 6 次搜索、没有一批接着看。执行器用的是适配器上的 recommend 清单，
    continuable／finish／continued 没登记进去，getattr 取不到就静默跳过。"""
    from cloakup import liepin_search
    from cloakup.sourcing_platform import adapter_for
    rec = adapter_for('liepin').recommend
    for name in ('continuable', 'finish', 'continued', 'reset', 'too_few'):
        assert getattr(rec, name, None) is getattr(liepin_search, name), name


async def test_inbox_read_between_batches_keeps_the_open_list_12_13(plans, monkeypatch):
    # 12-13 日报现场：12-12 上线的“接着看上一批的列表”一次也没生效，16 批首聊全部重新搜索（约 300 次页面操作，占猎聘全天约 40%）：
    # 两批之间执行器在同一标签页读沟通列表，找人结果页就不在了。现在找人页单独一个标签页，批次结束切回沟通页标签页（不跳转），收件在沟通页标签页上做。
    logs = [];monkeypatch.setattr(ls, 'log', lambda category, **kw: logs.append(kw))
    s = Session(totals=(128, 128));chat = s.page
    ls.reset(s, 'case1');first = await ls.open_list(s, CASE);tab = s.page
    ls.finish(s, 24);await ls.park(s)
    assert s.page is chat and s.context.pages == [chat, tab] and ls._on(tab, ls.SEARCH_PATH)
    assert await liepin_chat.evaluate(s, '1') == 1 and s.page is chat and s.navs == [ls.SEARCH_URL]  # 收件：沟通页标签页上读，不跳转
    assert ls.continuable(s) == 'case1'
    kinds = list(s.kinds);ls.reset(s, 'case1')
    cards = await ls.open_list(s, CASE)
    assert [c['geek_id'] for c in cards] == [c['geek_id'] for c in first] and len(plans) == 1 and s.navs == [ls.SEARCH_URL]
    assert s.page is tab and s.kinds == kinds  # 切回找人标签页不跳转、不点击
    [fresh] = [kw for kw in logs if kw.get('type') == 'liepin_search' and kw.get('attempt') == 1]
    [again] = [kw for kw in logs if kw.get('type') == 'liepin_search' and kw.get('continued') is True]
    assert fresh['continued'] is False and fresh['tab'] is True and fresh['why'] == 'no_list' and again['tab'] is True and again['batches'] == 2


@pytest.mark.parametrize('reason', ['list_done', 'expired', 'batches_full', 'tab_missing', 'result_changed'])
async def test_search_tab_goes_when_the_list_cannot_be_continued_12_13(plans, monkeypatch, reason):
    # 12-13 日报：列表不能再接着看时不留找人标签页（看完、过期、批数满在批次结束或下一轮开工前关掉）；接着看没做成时记下原因，在找人标签页里重新搜索。
    logs = [];monkeypatch.setattr(ls, 'log', lambda category, **kw: logs.append(kw))
    s = Session(totals=(128, 128, 128, 128));chat = s.page
    await ls.open_list(s, CASE);tab = s.page
    ls.finish(s, 0 if reason == 'list_done' else 24);await ls.park(s)
    if reason == 'batches_full':
        for _ in range(ls.LIST_CONTINUE_BATCHES - 1):
            ls.reset(s, 'case1');await ls.open_list(s, CASE);ls.finish(s, 24);await ls.park(s)
    if reason == 'expired':
        assert tab in s.context.pages
        s._liepin_search['started_at'] -= ls.LIST_CONTINUE_SECONDS + 1;await ls.tend(s)
    if reason in ('list_done', 'expired', 'batches_full'):
        assert s.context.pages == [chat] and s.page is chat and s._liepin_search_tab is None and s.exempt_kinds == ['close_tab']
        assert any(kw.get('step') == 'tab_closed' and kw.get('reason') == reason for kw in logs)
        ls.reset(s, 'case1');assert s._liepin_search_why == reason and s._liepin_search is None
        return
    if reason == 'tab_missing':await tab.close()                      # 有人把找人标签页关了
    else:tab.html = search_html(99)                                     # 结果数变了
    assert ls.continuable(s) == (None if reason == 'tab_missing' else 'case1')
    ls.reset(s, 'case1');await ls.open_list(s, CASE)
    assert len(plans) == 2 and s.navs == [ls.SEARCH_URL] * 2 and not ls.continued(s) and len(s.context.pages) == 2 and s.context.pages[0] is chat
    assert (s.page is tab) == (reason == 'result_changed')  # 结果变了：在原找人标签页里重新搜；标签页不在了：新开一个
    [fresh] = [kw for kw in logs if kw.get('type') == 'liepin_search' and kw.get('attempt') == 1 and kw.get('why') not in (None, 'no_list')]
    assert fresh['why'] == reason and fresh['tab'] is True and fresh['continued'] is False


async def test_risk_notice_on_the_search_tab_is_not_left_unwatched_12_13(plans):
    # 12-13 日报：找人标签页在后台留着时，每轮开工前（tend）与关掉之前都在它上面查风险提示（当场的与一闪提示记录器取出的），命中即停。
    for step in ('tend', 'close_list'):
        s = Session();await ls.open_list(s, CASE);tab = s.page
        ls.finish(s, 24);await ls.park(s)
        tab.html = fixture('risk_dialog.html')
        with pytest.raises(PlatformRiskNotice):await getattr(ls, step)(s)
        assert s.risks and tab in s.context.pages  # 停下，不在风险提示下面再关页面（管理员会看到这个标签页）


async def test_closing_the_search_tab_uses_tidy_so_a_paused_task_still_closes_it_12_13(plans):
    # 12-13 日报：暂停、休息、时段结束时也要关掉找人标签页：走 session._tidy（与清掉自己没发出的文字相同：不看任务暂停与预算，管理员接管、风险提示时拒绝）。
    s = Session();await ls.open_list(s, CASE)
    tidied = []
    async def tidy(kind, fn):tidied.append(kind);return await fn()
    s._tidy = tidy
    assert await ls.close_list(s, 'standby') is True and tidied == ['close_tab'] and len(s.context.pages) == 1 and liepin_chat.is_chat_page(s.page)
    async def refused(kind, fn):raise SourcingError('管理员接管中，未清理输入框')
    s = Session();await ls.open_list(s, CASE);s._tidy = refused
    assert await ls.close_list(s, 'executor_exit') is False and len(s.context.pages) == 2 and liepin_chat.is_chat_page(s.page)


async def test_restored_search_and_detail_tabs_are_risk_checked_then_closed_at_start_12_13(plans):
    # 12-13 日报 Fix round 1（Important 2）：--restore-last-session 会把重启前的找人页、简历详情标签页恢复出来，没人引用、没人查风险，
    # 下一批又开一个，越积越多。执行器开工时 sweep 先在这些标签页上查风险提示，再关掉（收尾，不被预算拦；不接手，恢复出来的列表已过时）。沟通页标签页永不关。
    s = Session();chat = s.page
    restored = [Page(s.context, ls.SEARCH_URL, search_html()),
                Page(s.context, 'https://h.liepin.com/resume/showresumedetail/?res_id_encode=a1b2c3d4e5f6', fixture('resume.html')),
                Page(s.context, 'https://h.liepin.com/other/page', '<html><body></body></html>')]
    s.context.pages += restored;s.page = restored[0]  # 浏览器恢复时前台可能是找人页
    tidied = []
    async def tidy(kind, fn):tidied.append(kind);return await fn()
    s._tidy = tidy
    assert await ls.sweep(s) == 2
    assert s.context.pages == [chat, restored[2]] and s.page is chat and tidied == ['close_tab', 'close_tab'] and getattr(s, '_liepin_search_tab', None) is None
    s = Session();tab = Page(s.context, ls.SEARCH_URL, fixture('risk_dialog.html'));s.context.pages.append(tab)
    with pytest.raises(PlatformRiskNotice):await ls.sweep(s)
    assert s.risks and tab in s.context.pages


async def test_search_tab_is_left_for_the_admin_on_page_level_problems_12_13(plans, monkeypatch):
    # 12-13 日报 Fix round 1（Important 3，协调者裁定）：页面级问题退出时，找人标签页原样留给人看（与 _close_detail_quietly 相同），只把沟通页切到前台；
    # 找人标签页上是登录、验证或看不懂的弹窗时同样留着。下次执行器开工时由 sweep 查过风险再关。
    logs = [];monkeypatch.setattr(ls, 'log', lambda category, **kw: logs.append(kw))
    s = Session();await ls.open_list(s, CASE);tab = s.page
    assert await ls.close_list(s, 'executor_exit', keep=True) is False and tab in s.context.pages and liepin_chat.is_chat_page(s.page)
    assert any(kw.get('step') == 'tab_left_for_admin' for kw in logs)
    s.page = tab
    async def odd(page):return {'unknown_dialog': '某个看不懂的弹窗'}
    monkeypatch.setattr(ls, '_guard_state', odd)
    assert await ls.close_list(s, 'executor_exit', keep_problem=True) is False and tab in s.context.pages and liepin_chat.is_chat_page(s.page)


async def test_close_failures_are_logged_once_not_every_loop_pass_12_13(plans, monkeypatch):
    # 12-13 日报 Fix round 1（Minor 4）：待机、时段外每秒都会调 close_list；管理员接管时 _tidy 每次都拒绝，日志只在状态变化时写一条。
    logs = [];monkeypatch.setattr(ls, 'log', lambda category, **kw: logs.append(kw))
    s = Session();await ls.open_list(s, CASE)
    async def refused(kind, fn):raise SourcingError('管理员接管中，未清理输入框')
    s._tidy = refused
    for _ in range(5):assert await ls.close_list(s, 'standby') is False
    assert [kw.get('step') for kw in logs if kw.get('step', '').startswith('tab_')].count('tab_close_failed') == 1
    async def ok(kind, fn):return await fn()
    s._tidy = ok
    assert await ls.close_list(s, 'standby') is True and [kw.get('step') for kw in logs].count('tab_closed') == 1


@pytest.mark.parametrize('state,code', [({'challenge': True}, 'verification_required'), ({'login': True}, 'login_required'), ({'unknown_dialog': '看不懂的弹窗'}, 'unknown_dialog')])
async def test_sweep_keeps_a_tab_with_a_page_problem_and_pauses_12_13(plans, monkeypatch, state, code):
    # 12-13 Fix round 2：找人标签页上出现验证、登录或看不懂的弹窗时，任务按页面级问题暂停、标签页留给人看；
    # 之前开工时的 sweep 只查风险提示，会把还停在验证页的标签页关掉，下一批又撞上同一道验证。现在留着它，按同样的页面级问题报出。
    s = Session();chat = s.page;tab = Page(s.context, ls.SEARCH_URL, search_html());s.context.pages.append(tab)
    async def guard(page):return dict(state) if page is tab else {}
    monkeypatch.setattr(ls, '_guard_state', guard)
    with pytest.raises(SourcingError) as caught:await ls.sweep(s)
    assert caught.value.error_level == 'page' and caught.value.error_code == code and tab in s.context.pages and s.page is chat


async def test_automatic_page_check_also_looks_at_the_search_tab_12_13(plans, monkeypatch):
    # 12-13 Fix round 2：页面问题暂停后约每 10 分钟的自动检查（_chat_guard）原来只看沟通页；找人标签页上还是验证页时也算没处理好，不自动恢复。
    # 人处理好（验证没了）之后照常恢复，开工时 sweep 查过风险把它关掉。
    from cloakup import autopilot as ap
    s = Session();chat = s.page;chat.html = fixture('chat_read.html')
    assert await ap._chat_guard(s) is None
    tab = Page(s.context, ls.SEARCH_URL, search_html());s.context.pages.append(tab)
    shown = {'challenge': True}
    real = ls._guard_state
    async def guard(page):return dict(shown) if page is tab else await real(page)
    monkeypatch.setattr(ls, '_guard_state', guard)
    assert await ap._chat_guard(s) == 'verification_required' and tab in s.context.pages
    shown.clear()
    assert await ap._chat_guard(s) is None
    tidied = []
    async def tidy(kind, fn):tidied.append(kind);return await fn()
    s._tidy = tidy
    assert await ls.sweep(s) == 1 and s.context.pages == [chat] and tidied == ['close_tab']


async def test_takeover_skips_the_page_read_and_sweep_logs_again_12_13(plans, monkeypatch):
    # 12-13 Fix round 2（Minor 2、3）：管理员接管时不去读找人标签页（_tidy 反正会拒绝）；sweep 开工时清掉上一次的日志记号，之后同样的失败会再记一条。
    logs = [];monkeypatch.setattr(ls, 'log', lambda category, **kw: logs.append(kw))
    s = Session();await ls.open_list(s, CASE);s.job = {'id': 'run1', 'manual_takeover': True}
    reads = []
    async def guard(page):reads.append(page);return {}
    monkeypatch.setattr(ls, '_guard_state', guard)
    assert await ls.close_list(s, 'standby') is False and reads == [] and len(s.context.pages) == 2
    assert await ls.close_list(s, 'standby') is False and [kw.get('step') for kw in logs].count('tab_close_failed') == 1
    s.job = {'id': 'run1'}
    async def refused(kind, fn):raise SourcingError('管理员接管中，未清理输入框')
    s._tidy = refused
    assert await ls.sweep(s) == 0
    assert await ls.close_list(s, 'standby') is False and [kw.get('step') for kw in logs].count('tab_close_failed') == 2


async def test_unreadable_side_tab_keeps_the_pause_and_is_not_swept_12_13(plans, monkeypatch):
    # 12-13 Fix round 3：找人页、简历详情标签页读不出来时不放过（与沟通页读不出来按 editor_unavailable 继续等相同）：
    # 自动检查返回 tab_unreadable（继续等，受每次暂停的检查上限约束），开工时 sweep 不关它、按页面级问题 tab_unreadable 报出；已经关掉的标签页不算。
    from cloakup import autopilot as ap
    from cloakup.workbench import page_problem_of
    s = Session();chat = s.page;chat.html = fixture('chat_read.html')
    tab = Page(s.context, ls.SEARCH_URL, search_html());s.context.pages.append(tab)
    readable = {'ok': False}
    real = ls._guard_state
    async def guard(page):
        if page is tab and not readable['ok']:return None   # _guard_state 读失败时返回 None
        return await real(page)
    monkeypatch.setattr(ls, '_guard_state', guard)
    assert await ap._chat_guard(s) == 'tab_unreadable'
    with pytest.raises(SourcingError) as caught:await ls.sweep(s)
    assert caught.value.error_level == 'page' and caught.value.error_code == 'tab_unreadable' and tab in s.context.pages and s.page is chat
    assert page_problem_of(caught.value) == 'tab_unreadable'  # 按可只读确认、自动恢复的页面问题暂停
    readable['ok'] = True
    assert await ap._chat_guard(s) is None
    # 读的时候刚好关掉了：不算问题，也不报错
    readable['ok'] = False
    async def closing(page):
        if page is tab:await tab.close()
        return None
    monkeypatch.setattr(ls, '_guard_state', closing)
    assert await ap._chat_guard(s) is None and await ls.sweep(s) == 0 and s.context.pages == [chat]


# 12-18 issue #19：点“搜索”时结果区的加载转圈遮罩（ant-spin ant-spin-spinning）盖住按钮。Esc 收不掉，原来每批都在这里放弃。
# 现在盖住的是加载遮罩时只读等它消失（有上限）再点；等不到就照旧按 Esc、报出，不在遮挡下硬点。
def _loading_over_submit(s, reads):
    real = s.navigate
    async def navigate(url):
        await real(url)
        if url != ls.SEARCH_URL:return
        page = s.page;page.cover, page.cover_escapes, page.cover_by = {'search-btn'}, False, 'ant-spin ant-spin-spinning'
        left = {'n': reads};inner = page._stealth_world.evaluate
        async def evaluate(expr):
            value = await inner(expr)
            if page.cover and isinstance(value, dict) and value.get('covered') and left['n'] is not None:
                left['n'] -= 1
                if left['n'] <= 0:page.cover = set()  # 加载完，遮罩消失
            return value
        page._stealth_world.evaluate = evaluate
    s.navigate = navigate


async def test_loading_spinner_over_search_is_waited_out_issue19_12_18(plans, monkeypatch):
    seen = []
    monkeypatch.setattr(ls, 'log', lambda _category, **kw: seen.append(kw))
    s = Session();_loading_over_submit(s, 3)
    await ls.open_list(s, CASE)
    assert '搜索' in clicked_texts(s) and s._liepin_search['searches'][0]['total'] == 128
    steps = [k.get('step') for k in seen if k.get('type') == 'liepin_search']
    assert 'loading_cover_wait' in steps and 'target_covered' not in steps
    assert {'type': 'liepin_search', 'step': 'loading_cover_done', 'target': 'search.submit', 'cleared': True} in seen


async def test_loading_spinner_that_never_clears_is_not_clicked_through_issue19_12_18(plans):
    s = Session();_loading_over_submit(s, None)
    with pytest.raises(SourcingError) as e:await ls.open_list(s, CASE)
    assert e.value.error_code == 'covered' and '搜索' not in clicked_texts(s) and 'Escape' in s.context.keys


@pytest.mark.parametrize('cover, loading', [('ant-spin ant-spin-spinning', True), ('ant-spin-container ant-spin-blur', True), ('ant-teno-spin-dot-item', True),
                                            ('help-child', False), ('suck-top-box', False), ('spinner-like-name', False), (None, False)])
def test_loading_cover_is_told_by_class_name_issue19_12_18(cover, loading):
    assert ls._cover_is_loading({'cover': cover}) is loading


# 12-20 issue #42：开聊弹窗里的目标（“开聊职位”下拉里的选项、打招呼语、立即开聊）被盖住时原来按一次 Esc，
# Esc 会收起下拉或关掉开聊弹窗，再找就“猎聘页面目标不唯一或不在（contact.job_option）”。现在不按 Esc，只把目标滚进可见区域再看一次。
class _ClickSpy:
    def __init__(self, infos):
        self.infos, self.acts, self.keys, self.scrolled, self.clicked = list(infos), [], [], 0, 0
        spy = self
        class Loc:
            async def scroll_into_view_if_needed(self, timeout=None):spy.scrolled += 1
            async def click(self, timeout=None):spy.clicked += 1
        self.loc = Loc()
        async def press(key):spy.keys.append(key)
        self.page = NS(keyboard=NS(press=press))
    async def _act(self, kind, fn):
        self.acts.append(kind);return await fn()
    async def resolve(self, page, path, chain, expect_row=None, **kw):
        return self.loc, dict(self.infos.pop(0) if len(self.infos) > 1 else self.infos[0])


@pytest.mark.parametrize('target', ['contact.job_option', 'contact.greeting', 'contact.submit'])
async def test_covered_target_in_the_contact_dialog_is_scrolled_not_escaped_issue42_12_20(monkeypatch, target):
    seen = []
    async def still(*a, **k):pass
    monkeypatch.setattr(ls, 'log', lambda _category, **kw: seen.append(kw));monkeypatch.setattr(ls, '_pause', still)
    spy = _ClickSpy([{'count': 1, 'covered': True, 'cover': 'rc-virtual-list-holder'}, {'count': 1, 'covered': False}])
    monkeypatch.setattr(ls, '_resolve', spy.resolve)
    await ls._click(spy, spy.page, ls.RESUME_PATH, [('contact.dropdown', None), (target, 1)])
    assert spy.keys == [] and spy.scrolled == 1 and spy.clicked == 1 and spy.acts == ['scroll', 'click']
    assert {'type': 'liepin_search', 'step': 'target_covered_seen', 'target': target, 'cover': 'rc-virtual-list-holder', 'escape': False} in seen


async def test_contact_target_still_covered_after_scrolling_is_not_clicked_issue42_12_20(monkeypatch):
    seen = []
    async def still(*a, **k):pass
    monkeypatch.setattr(ls, 'log', lambda _category, **kw: seen.append(kw));monkeypatch.setattr(ls, '_pause', still)
    spy = _ClickSpy([{'count': 1, 'covered': True, 'cover': 'ant-modal-wrap'}])
    monkeypatch.setattr(ls, '_resolve', spy.resolve)
    with pytest.raises(SourcingError) as e:await ls._click(spy, spy.page, ls.RESUME_PATH, [('contact.dropdown', None), ('contact.job_option', 0)])
    assert e.value.error_code == 'covered' and spy.keys == [] and spy.clicked == 0 and spy.scrolled == 1
    assert {'type': 'liepin_search', 'step': 'target_covered', 'target': 'contact.job_option', 'cover': 'ant-modal-wrap'} in seen


# ---- 12-22 issue #75：19:38 猎聘找人页还在加载（loading=true、城市选项没画出来）就开始填，城市没选上、关键词也没了，仍按全国搜出 3001 人，审计里还写着计划的城市。 ----
def _late_page(s, reads):
    """打开找人页后前 reads 次读到的是还在加载、城市选项没画出来的页面。"""
    full = search_html();late = full.replace(SPIN, SPIN_BLUR, 1)
    for city in ('甲', '乙', '丙', '丁'):late = late.replace('<label class="tag-item">示例城市' + city + '</label>', '')
    s.pages[ls.SEARCH_URL] = lambda: late
    seen = {'n': 0};original = Page._eval
    async def _eval(page, expr):
        if page.html is late:
            seen['n'] += 1
            if seen['n'] > reads:page.html = full
        return await original(page, expr)
    return _eval


def _submits(s):return [c for c in s.context.clicks if 'search-btn' in c['cls']]


async def test_form_is_filled_only_after_the_page_finished_loading_issue75_12_22(plans, monkeypatch):
    s = Session();monkeypatch.setattr(Page, '_eval', _late_page(s, 5))
    assert len(await ls.open_list(s, CASE)) == 4
    [search] = s._liepin_search['searches']
    assert 'city' not in search['skipped'] and COND['city'] in clicked_texts(s) and len(_submits(s)) == 1


def _slow_clear(s, monkeypatch, reads):
    """点“清空”后，旧条件标签过 reads 次读取才消失（None：一直不消失）；这期间页面看起来已经加载好、没有在转圈。"""
    normal = s.clicks[ls.SEARCH_URL];original = Page._eval;state = {'left': None}
    def on_click(page, info):
        normal(page, info)
        if 'search-clear' in info['cls']:page.html = page.html.replace('<!--CHIPS-->', CHIP + '<!--CHIPS-->');state['left'] = reads
    async def _eval(page, expr):
        value = await original(page, expr)
        if state['left']:
            state['left'] -= 1
            if not state['left']:page.html = page.html.replace(CHIP, '')
        return value
    s.clicks[ls.SEARCH_URL] = on_click;monkeypatch.setattr(Page, '_eval', _eval)


def _leftover_session():return Session(pages={ls.SEARCH_URL: lambda: search_html().replace('<!--CHIPS-->', CHIP + '<!--CHIPS-->')})


async def test_slow_clear_is_waited_for_before_giving_up_issue96_12_25(plans, monkeypatch):
    # 12-25 猎聘现场（issue #96）：一天 4 次“上次留下的条件清不掉”。点“清空”后只等页面加载完、不等旧条件消失，页面反应慢一点就误判、这一批白跑。
    s = _leftover_session();_slow_clear(s, monkeypatch, 4)
    assert len(await ls.open_list(s, CASE)) == 4
    assert clicked_texts(s).count('清空') == 1 and len(_submits(s)) == 1


async def test_conditions_that_never_clear_still_stop_the_search_issue96_12_25(plans, monkeypatch):
    logs = [];monkeypatch.setattr(ls, 'log', lambda kind, **kw: logs.append(kw))
    s = _leftover_session();_slow_clear(s, monkeypatch, None)
    with pytest.raises(SourcingError, match='清不掉，未搜索') as e:await ls.open_list(s, CASE)
    assert e.value.error_level == 'item' and clicked_texts(s).count('清空') == 1 and _submits(s) == [] and s.context.fills == []
    [note] = [x for x in logs if x.get('step') == 'conditions_not_cleared']
    assert note['chips'] == 1 and note['loading'] is False and '上次的条件甲' not in json.dumps(note, ensure_ascii=False)  # 只记个数，不记文字


async def test_city_that_cannot_be_picked_never_searches_everywhere_issue75_12_22(monkeypatch):
    audits = []
    async def plan_search(manager, case, history, *, llm=None):return {**COND, 'city': '别的城市'}
    monkeypatch.setattr(ls, 'plan_search', plan_search)
    s = Session();s.manager.cases.audit = lambda case, kind, **kw: audits.append(kind)
    with pytest.raises(SourcingError, match='城市.*别的城市.*没有搜索') as e:await ls.open_list(s, CASE)
    assert e.value.error_level == 'item' and _submits(s) == [] and audits == []


async def test_city_lost_to_a_redraw_is_filled_once_more_issue75_12_22(plans):
    s = Session();normal = s.clicks[ls.SEARCH_URL];lost = []
    def redraw(page, info):
        normal(page, info)
        if info['text'] == COND['city'] and not lost:lost.append(1);page.html = page.html.replace(CITY_ON, CITY_OFF)
    s.clicks[ls.SEARCH_URL] = redraw
    assert len(await ls.open_list(s, CASE)) == 4
    assert clicked_texts(s).count(COND['city']) == 2 and len(_submits(s)) == 1


async def test_city_that_never_stays_selected_stops_before_searching_issue75_12_22(plans):
    s = Session();normal = s.clicks[ls.SEARCH_URL]
    def redraw(page, info):normal(page, info);page.html = page.html.replace(CITY_ON, CITY_OFF)
    s.clicks[ls.SEARCH_URL] = redraw
    with pytest.raises(SourcingError, match='没有搜索'):await ls.open_list(s, CASE)
    assert clicked_texts(s).count(COND['city']) == 2 and _submits(s) == []


async def test_search_audit_records_what_the_page_actually_applied_issue75_12_22(plans):
    audits = [];s = Session();s.manager.cases.audit = lambda case, kind, **kw: audits.append((kind, kw))
    await ls.open_list(s, CASE)
    [(kind, kw)] = audits
    assert kind == 'search_run' and kw['conditions'] == COND and kw['applied']['city'] == [COND['city']] and kw['applied']['total'] == 128
    assert kw['applied']['keyword'] == '示例词一 示例词二' and kw['not_applied'] == []


# 12-23 现场：岗位页固定条件要能从找人页的选项里挑。只读页面上的选项文字：不选任何一项、不点搜索，年龄、性别不碰。
ENROLLMENT, ACTIVE, HOPS = ['不限', '示例统招甲', '示例统招乙'], ['不限', '今天活跃', '3天内活跃'], ['不限', '示例跳槽甲', '示例跳槽乙']


def option_clicks(page, info):
    """按下拉所在行区分选项：两个 sfilter-other-select 同类名，看行标题。"""
    select = str(info['select']);title = info['title'].strip()
    options = ENROLLMENT if 'edu-tz-select' in select else {'活跃度': ACTIVE, '跳槽频率': HOPS}[title]
    dd = '<div class="ant-select-dropdown">' + ''.join('<div class="ant-select-item ant-select-item-option" title="%s">%s</div>' % (o, o) for o in options) + '</div><!--/DD-->'
    page.html = page.html.replace('<!--DROPDOWN-->', dd + '<!--DROPDOWN-->')


def options_session(**kw):
    s = Session(**kw);s.clicks[ls.SEARCH_URL] = option_clicks;return s


EXPECTED = {'city': ['示例城市甲', '示例城市乙', '示例城市丙', '示例城市丁'], 'expected_city': ['示例城市甲', '示例城市乙', '示例城市丙', '示例城市丁'],
            'enrollment': ENROLLMENT[1:], 'school': ['示例院校甲', '示例院校乙'], 'active': ACTIVE[1:], 'job_hop': HOPS[1:]}


async def test_read_options_never_searches_or_picks_12_23():
    s = options_session()
    assert await ls.read_options(s) == EXPECTED and set(EXPECTED) == set(ls.OPTION_FIELDS)
    assert s.navs == [ls.SEARCH_URL]
    clicks = s.context.clicks
    assert len(clicks) == 3 and all('ant-select' in c['cls'] and 'ant-select-item-option' not in c['cls'] for c in clicks)
    assert not any('search-btn' in c['cls'] or 'sexSelectStyle' in str(c['select']) or 'age' in c['cls'] or c['forbidden'] for c in clicks) and s.context.fills == []
    assert all(s.kinds[i + 1] == 'key' for i, k in enumerate(s.kinds) if k == 'click') and s.context.keys == ['Escape'] * 3
    assert s.context.pages == [s.page] and liepin_chat.is_chat_page(s.page)


async def test_read_options_keeps_going_when_one_dropdown_is_covered_12_23():
    s = options_session();go = s.navigate
    async def navigate(url):
        await go(url);s.page.cover, s.page.cover_escapes = {'.edu-tz-select'}, False
    s.navigate = navigate
    assert await ls.read_options(s) == {k: v for k, v in EXPECTED.items() if k != 'enrollment'}
    assert liepin_chat.is_chat_page(s.page) and len(s.context.pages) == 1


async def test_read_options_goes_back_to_chat_without_a_chat_tab_12_23():
    # 直接运行的代办：浏览器里没有沟通页标签页时在当前标签页打开，读完回沟通页。
    s = options_session();s.page.url = 'https://h.liepin.com/job/showlistpage';s.page.html = fixture('jobs.html')
    assert await ls.read_options(s) == EXPECTED and s.navs == [ls.SEARCH_URL, liepin_chat.CHAT_URL]


async def test_read_options_leaves_the_tab_for_the_admin_on_a_page_problem_12_23():
    s = options_session(pages={ls.SEARCH_URL: lambda: fixture('unknown_dialog.html')})
    with pytest.raises(SourcingError) as raised:await ls.read_options(s)
    assert raised.value.error_level == 'page' and len(s.context.pages) == 2 and liepin_chat.is_chat_page(s.page)


# 12-23 复审：页面打开之后才弹出的登录、验证、看不懂的弹窗必须按页面级问题报出；个别控件不在、点击超时只缺那一项。
DIALOG = PROMO.replace('TEXT', '示例提示').replace('立即抢!', '知道了')


def dialog_after_first_dropdown(page, info):
    option_clicks(page, info)
    if 'ant-modal-root' not in page.html:page.html = page.html.replace('</body>', DIALOG + '</body>')


async def test_read_options_item_error_is_replaced_by_the_page_problem_12_23(monkeypatch):
    async def broken(session, page):
        page.html = page.html.replace('</body>', DIALOG + '</body>');raise ls._item('示例单项失败')
    monkeypatch.setattr(ls, '_options', broken)
    with pytest.raises(SourcingError) as raised:await ls.read_options(options_session())
    assert raised.value.error_level == 'page' and raised.value.error_code == 'unknown_dialog'


async def test_read_options_skips_a_missing_control_12_23():
    s = options_session(pages={ls.SEARCH_URL: lambda: search_html().replace('edu-tz-select', 'edu-tz-gone')})
    assert await ls.read_options(s) == {k: v for k, v in EXPECTED.items() if k != 'enrollment'}
    assert s.context.keys == ['Escape'] * 2 and len(s.context.pages) == 1


async def test_read_options_skips_a_dropdown_whose_click_times_out_12_23():
    def on_click(page, info):
        if 'edu-tz-select' in str(info['select']):raise TimeoutError('Locator.click: Timeout 15000ms exceeded.')
        option_clicks(page, info)
    s = options_session();s.clicks[ls.SEARCH_URL] = on_click
    assert await ls.read_options(s) == {k: v for k, v in EXPECTED.items() if k != 'enrollment'}
    assert s.context.keys == ['Escape'] * 3


async def test_read_options_still_raises_when_the_page_budget_runs_out_12_23():
    s = options_session()
    def gate(kind):
        if kind == 'click':raise ActionBudgetExhausted('hour', 0)
    s.before_act = gate
    with pytest.raises(ActionBudgetExhausted):await ls.read_options(s)


async def test_read_options_stops_on_a_stop_error_without_a_type_12_23():
    # 12-23 复审：管理员接管、任务已暂停、冷静期拒绝都是没标类型的错误（workbench.WebSession._act），不能当成“这一项没读到”接着点下一个。
    s = options_session();stops = []
    def gate(kind):
        if kind == 'click':stops.append(kind);raise SourcingError('岗位任务已暂停，取消后续页面操作')
    s.before_act = gate
    with pytest.raises(SourcingError, match='任务已暂停'):await ls.read_options(s)
    assert len(stops) == 1 and s.context.clicks == []


async def test_read_options_reports_the_dialog_behind_a_click_timeout_12_23():
    # 12-23 复审：点击超时是弹窗盖住造成的：先查页面、报出弹窗，不能先按 Esc 把它关掉。
    def on_click(page, info):
        page.html = page.html.replace('</body>', DIALOG + '</body>');raise TimeoutError('Locator.click: Timeout 15000ms exceeded.')
    s = options_session();s.clicks[ls.SEARCH_URL] = on_click
    with pytest.raises(SourcingError) as raised:await ls.read_options(s)
    assert raised.value.error_level == 'page' and raised.value.error_code == 'unknown_dialog' and s.context.keys == []


# 12-23 管理员“目前猎聘中支持的搜索条件都要能去设置”：期望城市、统招、院校、跳槽频率由管理员固定，填进页面并读回核对。
ADMIN = {'expected_city': '示例城市乙', 'enrollment': '示例统招乙', 'school': '示例院校甲', 'job_hop': '示例跳槽甲'}


def _planned(monkeypatch, **conditions):
    async def plan_search(manager, case, history, *, llm=None):return {**COND, **conditions}
    monkeypatch.setattr(ls, 'plan_search', plan_search)


async def test_admin_conditions_are_filled_on_the_page_12_23(monkeypatch):
    _planned(monkeypatch, **ADMIN);s = Session();audits = _audited(s)
    assert len(await ls.open_list(s, CASE)) == 4
    tags = [(c['title'].strip(), c['text']) for c in s.context.clicks if 'tag-item' in c['cls']]
    assert tags == [('目前城市', '示例城市甲'), ('期望城市', '示例城市乙'), ('工作年限', '5-10年'), ('教育经历', '本科'), ('院校要求', '示例院校甲')]
    # 活跃度和跳槽频率是同类下拉，按行标题点对
    opened = [_select_title(c) for c in s.context.clicks if 'sfilter-other-select' in str(c['select']) or 'edu-tz-select' in str(c['select'])]
    assert opened == ['统招要求', '活跃度', '跳槽频率'] and s.context.chosen[2:] == ['示例统招乙', '3天内活跃', '示例跳槽甲']
    [kw] = audits
    assert kw['applied']['city'] == ['示例城市甲'] and kw['applied']['expected_city'] == ['示例城市乙'] and kw['applied']['school'] == ['示例院校甲']
    assert (kw['applied']['enrollment'], kw['applied']['active'], kw['applied']['job_hop']) == ('示例统招乙', '3天内活跃', '示例跳槽甲')
    assert kw['not_applied'] == [] and kw['skipped'] == ['unified', 'industry'] and len(_submits(s)) == 1
    assert not any(c['forbidden'] for c in s.context.clicks)


async def test_expected_city_that_cannot_be_picked_never_searches_12_23(monkeypatch):
    _planned(monkeypatch, expected_city='别的城市');s = Session();audits = _audited(s)
    with pytest.raises(SourcingError, match='期望城市「别的城市」.*没有搜索') as e:await ls.open_list(s, CASE)
    assert e.value.error_level == 'item' and _submits(s) == [] and audits == []


async def test_expected_city_that_never_stays_selected_stops_before_searching_12_23(monkeypatch):
    # 目前城市选上了、期望城市没选上：再完整填一次，已选上的目前城市不重点（再点会取消），仍没选上就不搜。
    _planned(monkeypatch, expected_city='示例城市乙');s = Session();normal = s.clicks[ls.SEARCH_URL]
    def redraw(page, info):normal(page, info);page.html = page.html.replace('<label class="tag-item selected">示例城市乙', '<label class="tag-item">示例城市乙')
    s.clicks[ls.SEARCH_URL] = redraw
    with pytest.raises(SourcingError, match='期望城市「示例城市乙」没有选上.*没有搜索'):await ls.open_list(s, CASE)
    assert clicked_texts(s).count('示例城市乙') == 2 and clicked_texts(s).count(COND['city']) == 1 and _submits(s) == []


async def test_missing_school_option_is_recorded_and_the_search_goes_on_12_23(monkeypatch):
    _planned(monkeypatch, school='页面没有的院校', job_hop='页面没有的频率');s = Session();audits = _audited(s)
    assert len(await ls.open_list(s, CASE)) == 4
    [kw] = audits
    assert {'school', 'job_hop'} <= set(kw['skipped']) and kw['not_applied'] == ['school', 'job_hop'] and len(_submits(s)) == 1


async def test_missing_enrollment_control_is_recorded_and_the_search_goes_on_12_23(monkeypatch):
    _planned(monkeypatch, **ADMIN);s = Session(pages={ls.SEARCH_URL: lambda: search_html().replace('edu-tz-select', 'edu-tz-gone')});audits = _audited(s)
    monkeypatch.setitem(globals(), 'search_html', lambda total='128', real=search_html: real(total).replace('edu-tz-select', 'edu-tz-gone'))
    assert len(await ls.open_list(s, CASE)) == 4
    assert 'enrollment' in audits[0]['skipped'] and audits[0]['not_applied'] == ['enrollment']


async def test_refill_does_not_click_a_selected_school_again_12_23(monkeypatch):
    # 12-23 审查：期望城市没留住、整份再填一次时，已选上的院校不能再点（再点会取消）。
    _planned(monkeypatch, **ADMIN);s = Session();audits = _audited(s);normal = s.clicks[ls.SEARCH_URL];lost = []
    def redraw(page, info):
        normal(page, info)
        if info['title'].strip() == '期望城市' and not lost:lost.append(1);page.html = page.html.replace('<label class="tag-item selected">示例城市乙', '<label class="tag-item">示例城市乙')
    s.clicks[ls.SEARCH_URL] = redraw
    assert len(await ls.open_list(s, CASE)) == 4
    assert clicked_texts(s).count('示例城市乙') == 2 and clicked_texts(s).count('示例院校甲') == 1 and audits[0]['not_applied'] == []


def _is_control(info, field):
    title = {'school': '院校要求', 'enrollment': '统招要求', 'active': '活跃度', 'job_hop': '跳槽频率'}[field]
    return bool(info['select'] or 'tag-item' in info['cls']) and _select_title(info) == title


@pytest.mark.parametrize('field', ['school', 'enrollment', 'active', 'job_hop'])
async def test_click_timeout_on_an_optional_condition_only_skips_it_12_23(monkeypatch, field):
    # 12-23 审查：院校、统招、活跃度、跳槽频率点击超时只记没生效，其余条件照填、照常搜索。
    _planned(monkeypatch, **ADMIN);s = Session();audits = _audited(s);normal = s.clicks[ls.SEARCH_URL]
    def on_click(page, info):
        if _is_control(info, field):raise TimeoutError('Locator.click: Timeout 15000ms exceeded.')
        normal(page, info)
    s.clicks[ls.SEARCH_URL] = on_click
    assert len(await ls.open_list(s, CASE)) == 4
    [kw] = audits
    assert field in kw['skipped'] and kw['not_applied'] == [field] and len(_submits(s)) == 1 and s.context.keys == ['Escape']  # 超时收起 1 次


async def test_page_problem_or_stop_behind_an_optional_condition_still_stops_12_23(monkeypatch):
    # 超时是弹窗盖住的：报出弹窗、不按 Esc 关它；管理员接管、任务暂停这类没标类型的停止照常抛出。两种都不搜索。
    def dialog(page, info):page.html = page.html.replace('</body>', DIALOG + '</body>');raise TimeoutError('Locator.click: Timeout 15000ms exceeded.')
    def stop(page, info):raise SourcingError('岗位任务已暂停，取消后续页面操作')
    for act, match in ((dialog, None), (stop, '任务已暂停')):
        _planned(monkeypatch, **ADMIN);s = Session();normal = s.clicks[ls.SEARCH_URL]
        s.clicks[ls.SEARCH_URL] = lambda page, info, act=act, normal=normal: (act if _is_control(info, 'enrollment') else normal)(page, info)
        with pytest.raises(SourcingError, match=match) as raised:await ls.open_list(s, CASE)
        assert raised.value.error_code == ('unknown_dialog' if act is dialog else None)
        assert _submits(s) == [] and s.context.keys == []


async def test_reused_list_conditions_follow_the_page_activity_options_12_23(monkeypatch):
    # 沿用上一批条件时，活跃度不在读到的选项里就去掉（open_list 把选项带给 reusable）。
    from cloakup import liepin_search_plan as sp
    s = Session();audits = _audited(s);s.manager.db = NS(get=lambda kind, key: {'fields': {'active': ['今天活跃']}} if kind == sp.OPTIONS_KIND else {})
    monkeypatch.setattr(ls, '_prior_history', lambda case, db=None: [{'conditions': COND, 'total': 200, 'passed': 2, 'reviewed': 2, 'level': 0}])
    await ls.open_list(s, CASE)
    assert audits[0]['reused'] and audits[0]['conditions'] == {**COND, 'active': None}


async def test_read_options_leaves_out_texts_too_long_to_save_12_23():
    from cloakup.liepin_search_plan import OPTION_TEXT_LIMIT
    fits, over = '长' * OPTION_TEXT_LIMIT, '长' * (OPTION_TEXT_LIMIT + 1)
    s = options_session(pages={ls.SEARCH_URL: lambda: search_html().replace('示例院校甲', fits).replace('示例院校乙', over)})
    assert (await ls.read_options(s))['school'] == [fits]
