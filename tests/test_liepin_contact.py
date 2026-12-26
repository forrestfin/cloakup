# 12-02 猎聘第 3b 批 Task 4：简历详情页的开聊页面动作（liepin_contact）。
# 页面替身把简历详情夹具加上开聊弹窗、职位下拉、推荐窗装进 node 假 DOM（tests/liepin_dom.py）。弹窗与推荐窗的 DOM 合成自 11-28 视频，待核实。
# 点击经替身记录成界面上的名字（“立即沟通”“开聊职位”“弹窗×”“推荐窗×”……），并按被点元素改写页面。
import dataclasses
import re
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from cloakup import agent_workspace, liepin_chat, liepin_contact as lc, liepin_search as ls, liepin_selectors
from cloakup.access import PlatformRiskNotice
from cloakup.account_execution import ActionBudgetExhausted
from cloakup.liepin_contact import AlreadyContacted, ContactSetupMismatch, LiepinContact
from cloakup.sourcing import SourcingError, classify
from cloakup.sourcing_platform import PlatformWriteDisabled, ProfileChanged
from tests.liepin_dom import SENT_TOAST, contact_dialog, evaluate, fixture, job_dropdown, recommend_popup, run

GID = 'a1b2c3d4e5f6'
URL = 'https://h.liepin.com/resume/showresumedetail/?res_id_encode=' + GID + '&index=0&cur_page=0'
JOB_A = {'id': '11111111', 'title': '测试职位A'}
JOB_B = {'id': '12345678', 'title': '测试职位B'}
G_OTHER = '你好，示例打招呼语一。'
G_URL = '你好，详情见 https://example.test/jd 。'
G_BOUND = '你好，测试职位B 的示例打招呼语，方便聊聊吗？'
NEVER = ('免费开聊', '全选', '不再提示', '修改打招呼语', '去发职位', '继续沟通', '超级聊聊', '推荐职位', '索要附件', '查看联系方式', '收藏', '转发')

# 替身点击：按 chain 找到唯一目标，返回它的文字、类名、所在弹窗的标题，以及它是第几个单选项／下拉选项。
TARGET_JS = r'''setup(V.html,V.url);let set=[document];for(const [css,n] of V.chain){const next=[];for(const p of set)for(const e of Array.from(p.querySelectorAll(css)))if(!next.includes(e))next.push(e);set=n==null?next:(next[n]?[next[n]]:[])}
 if(set.length!==1)return {count:set.length};const e=set[0];const c=s=>String(s||'').replace(/\s+/g,'');const d=e.closest('[role="dialog"]');const h=d?d.querySelector(V.title):null;
 return {count:1,text:c(e.innerText),cls:e.getAttribute('class')||'',tag:e.tagName,title:h?c(h.innerText):null,footer:!!e.closest(V.footer),
  radio:Array.from(document.querySelectorAll(V.radio)).indexOf(e),option:Array.from(document.querySelectorAll(V.option)).indexOf(e)}'''


class Page:
    """简历详情标签页的替身。spec 是点开聊按钮后弹出的开聊弹窗；direct_send：点了不弹窗、直接发出；popup：开聊后出不出推荐窗（popup_reads 次读取之后才出）。"""
    def __init__(self, **spec):
        self.url, self.closed, self.clicked = URL, False, []
        self.button = '立即沟通'
        self.spec = None;self.dlg = None;self.recommend = False;self.toast = False;self.extra = ''
        self.direct_send = False;self.popup = True;self.popup_reads = 2;self._popup_in = None
        self.recommend_close = True;self.escape_closes = True  # 12-03 现场：真实推荐窗上没找到 ×；Esc 能不能收起它
        self.stick = None  # 'greeting'／'job'：点了以后页面显示的仍是原来的那一项
        self.sent = None;self.sent_job = None;self.side_panel = False
        self.submit_error = None;self.after_submit = None  # 点开聊按钮时抛的异常（点击已落到页面上）；点完之后页面上发生的事
        self._stealth_world = NS(evaluate=self._eval)
        self.keyboard = NS(press=self._press);self.mouse = NS(wheel=self._wheel)
        self.dialog(**spec)
    def dialog(self, jobs=(JOB_A, JOB_B), greetings=(G_OTHER, G_URL, G_BOUND), checked=0, job=None, title='请选择职位开聊', prefix='ant', header=True, ids=False, window=None):
        # window：12-20 issue #46，下拉是虚拟列表，只渲染从第 top 项起的 window 项；滚轮每次挪 3 项。
        self.spec = {'jobs': list(jobs), 'greetings': list(greetings), 'checked': checked, 'job': job, 'title': title, 'prefix': prefix, 'header': header, 'ids': ids, 'open': False, 'window': window, 'top': 0}
    @property
    def prefix(self):return self.spec['prefix']
    def html(self):
        parts = []
        if self.dlg:
            d = self.dlg
            parts.append(contact_dialog(d['greetings'], d['checked'], d['job'], d['title'], d['prefix'], d['header'], ids=d['ids'] and d.get('value_ids', True)))
            if d['open']:
                w = d.get('window')
                parts.append(job_dropdown(d['jobs'][d['top']:d['top'] + w] if w else d['jobs'], d['prefix'], d['ids'], holder=bool(w)))
        if self.recommend:parts.append(recommend_popup(prefix=self.prefix, header=self.spec['header'], close=self.recommend_close))
        if self.toast:parts.append(SENT_TOAST)
        base = fixture('resume.html').replace('<span>立即沟通</span>', '<span>' + self.button + '</span>')
        return base.replace('<!--PROMO-->', ''.join(parts) + self.extra + '<!--PROMO-->')
    def is_closed(self):return self.closed
    async def close(self):self.closed = True
    async def _press(self, key):
        self.clicked.append('key:' + key)
        if key == 'Escape' and self.recommend and self.escape_closes:self.recommend = False
    async def _wheel(self, dx, dy):
        d = self.dlg
        if d and d['open'] and d.get('window'):
            self.clicked.append('滚轮' + ('↓' if dy > 0 else '↑'))
            d['top'] = max(0, min(len(d['jobs']) - d['window'], d['top'] + (3 if dy > 0 else -3)))
    async def _eval(self, expr):
        if expr == '1':return 1
        if self._popup_in is not None:
            self._popup_in -= 1
            if self._popup_in <= 0:self._popup_in = None;self.recommend = True
        return evaluate(self.html(), expr, self.url)
    def locator(self, css):return Loc(self, [[css, None]])
    def on_click(self, info):
        cls, text, title, p = info['cls'], info['text'], info['title'] or '', self.prefix
        if 'chat-btn' in cls:
            self.clicked.append(text)
            if text == '继续沟通':self.side_panel = True
            elif self.direct_send:self.button, self.toast = '继续沟通', True
            elif self.spec.get('show', True):self.dlg = dict(self.spec)
        elif p + '-modal-close' in cls:
            if self.dlg and title == re.sub(r'\s+', '', self.dlg['title']) and title == '请选择职位开聊':self.clicked.append('弹窗×');self.dlg = None
            elif '发送打招呼语' in title:self.clicked.append('推荐窗×');self.recommend = False
            else:self.clicked.append('其他×')
        elif p + '-select-selector' in cls:
            self.clicked.append('开聊职位');self.dlg['open'] = True
        elif info['option'] >= 0:
            job = self.dlg['jobs'][info['option'] + (self.dlg['top'] if self.dlg.get('window') else 0)];self.clicked.append(job['title'] if not self.dlg['ids'] else job['title'] + '#' + job['id'])
            self.dlg['open'] = False;self.dlg['top'] = 0;self.dlg['job'] = self.dlg['jobs'][0] if self.stick == 'job' else job
        elif info['radio'] >= 0 and self.dlg and title == '请选择职位开聊':
            self.clicked.append(self.dlg['greetings'][info['radio']])
            if self.stick != 'greeting':self.dlg['checked'] = info['radio']
        elif info['footer'] and text == '立即开聊' and self.dlg:
            self.clicked.append(text);self.sent = ((self.dlg['job'] or {}).get('title'), self.dlg['greetings'][self.dlg['checked']]);self.sent_job = (self.dlg['job'] or {}).get('id')
            self.dlg = None;self.button = '继续沟通';self.toast = True
            if self.popup:self._popup_in = self.popup_reads
            if self.after_submit:self.after_submit(self)
            if self.submit_error:raise self.submit_error
        else:self.clicked.append(text)


class Loc:
    def __init__(self, page, chain):self.page, self.chain = page, chain
    def nth(self, i):return Loc(self.page, self.chain[:-1] + [[self.chain[-1][0], i]])
    def locator(self, css):return Loc(self.page, self.chain + [[css, None]])
    async def hover(self, **_kw):
        info = run('setup(V.html,V.url);return document.querySelectorAll(V.css).length', html=self.page.html(), url=self.page.url, css=self.chain[-1][0])
        assert info == 1, (self.chain, info)
    async def click(self, **_kw):
        p = self.page.prefix
        info = run(TARGET_JS, html=self.page.html(), url=self.page.url, chain=self.chain, title='.' + p + '-modal-title, .pop-head', footer='.' + p + '-modal-footer, .btn-bar',
                   radio='.hpublic-message-select-box-new .li-item', option='.' + p + '-select-item-option')
        assert info['count'] == 1, (self.chain, info)
        self.page.on_click(info)


class Session:
    """会话替身：会话所在标签页停在找人页，详情标签页是 page。refuse(已做过几次页面操作, 种类) 返回 True 时这次页面操作被预算拒绝。"""
    def __init__(self, page, refuse=None):
        self.page = NS(url=ls.SEARCH_URL, is_closed=lambda: False)
        self.context = NS(pages=[self.page, page])
        self._boss_recommend_detail = {'page': page, 'geek_id': GID, 'res_id_encode': GID, 'overview': ''}
        self.kinds, self.risks, self.refuse, self.before_act = [], [], refuse, None
        self.manager = NS(platform_risk_stop=lambda job, notice, **kw: self.risks.append(notice))
        self.job = {'id': 'run1'};self.platform = 'liepin'
    async def _act(self, kind, fn):
        if self.refuse and self.refuse(len(self.kinds), kind):raise ActionBudgetExhausted('hour', 0)
        self.kinds.append(kind)
        if self.before_act:self.before_act(len(self.kinds), kind)  # 节奏等待期间页面可能变了
        return await fn()


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    async def sleep(_):pass
    monkeypatch.setattr(ls.asyncio, 'sleep', sleep)


@pytest.fixture(autouse=True)
def auto_phase(monkeypatch):
    """12-02 Task 8 修正轮 1：本文件测的是开聊弹窗的页面动作，属于自动阶段——开关显式打开；人工阶段（上线时的状态）的用例自己把它关回去。"""
    monkeypatch.setattr(lc, 'LIEPIN_FIRST_CONTACT_AUTO', True)


@pytest.fixture
def page():return Page()


def case_for(job):return {'id': 'case1', 'platform': 'liepin', 'platform_job': {'platform': 'liepin', 'encrypt_id': job['id'], 'title': job['title']}, 'job': {'label': '测试岗位'}}


def adapter(page, session=None):return LiepinContact(session or Session(page), require_greeting_proof=False)


async def contact(page, job=JOB_B, greeting=G_BOUND, session=None):
    """照 autopilot.first_contact 的顺序走：prepare → configure → candidate → contact_once。"""
    a = adapter(page, session)
    proof = await a.prepare(case_for(job), {'profile': {'geek_id': GID}}, {'text': greeting})
    assert proof == {'geek_id': GID, 'job_id': job['id'], 'job_title': job['title'], 'greeting': greeting}
    assert await a.configure('测试岗位', greeting) is None and page.clicked == []
    assert await a.candidate(proof['geek_id'], proof['job_id']) is None
    return await a.contact_once(proof)


async def test_selects_bound_job_and_greeting_when_default_greeting_differs(page):
    # 12-02 Review Focus 1：弹窗默认选中第一条，岗位那条是第三条。
    page.dialog(jobs=[JOB_A, JOB_B], greetings=[G_OTHER, G_URL, G_BOUND], checked=0)
    s = Session(page)
    out = await contact(page, job=JOB_B, greeting=G_BOUND, session=s)
    assert page.clicked == ['立即沟通', '开聊职位', JOB_B['title'], G_BOUND, '立即开聊', '推荐窗×']
    assert out == {'click_completed': True, 'button_after': '继续沟通', 'recommend_closed': True}
    assert page.sent == (JOB_B['title'], G_BOUND) and not page.recommend and not page.side_panel
    assert s.kinds == ['click'] * 6  # 每次点击都经 session._act 计入猎聘页面操作预算


async def test_other_class_prefix_and_untitled_header_still_work():
    # 站内 antd 类名前缀不止一种；标题不在 antd 标题元素里时按弹窗里第一段短文字认。
    page = Page(prefix='ant-teno', header=False)
    out = await contact(page)
    assert page.clicked == ['立即沟通', '开聊职位', JOB_B['title'], G_BOUND, '立即开聊', '推荐窗×'] and out['button_after'] == '继续沟通' and out['recommend_closed']


async def test_job_is_chosen_by_bound_id_when_options_expose_it():
    # 两个职位同名：选项带职位标识时按绑定的标识选；不带标识时职位名不唯一，不选、不发。
    twin = {'id': '87654321', 'title': JOB_B['title']}
    page = Page(jobs=[twin, JOB_B], ids=True)
    await contact(page)
    assert page.clicked[2] == JOB_B['title'] + '#' + JOB_B['id'] and '立即开聊' in page.clicked and page.sent_job == JOB_B['id']
    page = Page(jobs=[twin, JOB_B])
    with pytest.raises(ContactSetupMismatch) as e:await contact(page)
    assert e.value.kind == 'job' and page.clicked == ['立即沟通', '开聊职位', '弹窗×'] and page.sent is None


async def test_prefilled_same_title_job_is_not_trusted(page):
    # fix round 1（审阅 Important 1）：弹窗打开时已经填着一个同名的别的职位，显示的值不带职位标识。只凭职位名全等不算数：
    # 一定打开下拉再选——选项带标识时按绑定的标识选对的那个；不带标识时两个同名分不出来，不发。
    twin = {'id': '87654321', 'title': JOB_B['title']}
    page.dialog(jobs=[twin, JOB_B], job=twin, ids=True)
    out = await contact(page)
    assert page.clicked[:3] == ['立即沟通', '开聊职位', JOB_B['title'] + '#' + JOB_B['id']] and out['click_completed'] and page.sent_job == JOB_B['id']
    # fix round 2（复审现场）：按标识从两个同名职位里选，点了却没选上（显示的仍是同名的另一个）：显示的值带标识时看得出不是绑定的那个，不发。
    page = Page(jobs=[twin, JOB_B], job=twin, ids=True);page.stick = 'job'
    with pytest.raises(ContactSetupMismatch) as e:await contact(page)
    assert e.value.kind == 'verify' and '立即开聊' not in page.clicked and page.clicked[-1] == '弹窗×' and page.sent is None
    # 同一现场、显示的值不带标识：职位名分不出两个同名职位，选上没选上都不认，不发（修复前这里把同名的另一个职位发了出去）。
    for stick in ('job', None):
        page = Page(jobs=[twin, JOB_B], job=twin, ids=True);page.spec['value_ids'] = False;page.stick = stick
        with pytest.raises(ContactSetupMismatch) as e:await contact(page)
        assert e.value.kind == 'verify' and '立即开聊' not in page.clicked and page.clicked[-1] == '弹窗×' and page.sent is None, stick
    # 按标识选、职位名在下拉里也唯一时，显示的值不带标识也认（职位名唯一已在这个弹窗的下拉里证实）。
    page = Page(jobs=[JOB_A, JOB_B], ids=True);page.spec['value_ids'] = False
    await contact(page)
    assert page.sent_job == JOB_B['id']
    page = Page(jobs=[twin, JOB_B], job=twin)
    with pytest.raises(ContactSetupMismatch) as e:await contact(page)
    assert e.value.kind == 'job' and page.clicked == ['立即沟通', '开聊职位', '弹窗×'] and page.sent is None
    # 已经填着的就是唯一同名的那个：照样经下拉选一次再发。
    page = Page(jobs=[JOB_A, JOB_B], job=JOB_B)
    await contact(page)
    assert page.clicked[:3] == ['立即沟通', '开聊职位', JOB_B['title']] and page.sent_job == JOB_B['id']
    # 复核不认“没经过下拉、只凭职位名”的匹配。
    page = Page(job=JOB_B);page.dlg = dict(page.spec);a = adapter(page)
    index = (await lc._look(a.s, page))['dialogs'][0]['index'];proof = {'geek_id': GID, 'job_id': JOB_B['id'], 'job_title': JOB_B['title'], 'greeting': G_OTHER}
    with pytest.raises(ContactSetupMismatch):await a._verify(page, index, proof, False)
    assert await a._verify(page, index, proof, True) == 0


async def test_send_click_raising_reports_an_uncertain_outcome_not_a_clean_failure(page):
    # fix round 1（审阅 Important 3）：点开聊按钮时点击本身报错（可能已经点到）：不重试、不当成“一定没发出”，照旧收尾并如实返回。
    page.submit_error = TimeoutError('Locator.click: Timeout 15000ms exceeded.')
    out = await contact(page)
    assert out == {'click_completed': False, 'button_after': '继续沟通', 'recommend_closed': True, 'error': 'TimeoutError'}
    assert page.clicked == ['立即沟通', '开聊职位', JOB_B['title'], G_BOUND, '立即开聊', '推荐窗×'] and page.clicked.count('立即开聊') == 1


@pytest.mark.parametrize('after', ['unknown_dialog', 'page_changed'])
async def test_trouble_after_the_send_click_is_never_reported_as_certainly_not_sent(page, after):
    # fix round 1（审阅 Important 3）：点了开聊按钮之后页面上出现认不得的弹窗、或页面换了：按页面级问题抛出（调用方记回执不明），
    # 不能是“一定没发出”的那几种（已沟通、资料变了、设置对不上、预算拒绝），也不再点任何东西。
    def unknown(p):p.extra = contact_dialog([G_OTHER], title='示例标题').replace('ant-modal-root', 'ant-modal-root second')
    def moved(p):p.url = 'https://h.liepin.com/im/showmsgnewpage'
    page.after_submit = unknown if after == 'unknown_dialog' else moved
    with pytest.raises(SourcingError) as e:await contact(page)
    assert not isinstance(e.value, (AlreadyContacted, ContactSetupMismatch, ProfileChanged, ActionBudgetExhausted))
    assert (e.value.error_level, e.value.error_code) == ('page', after) and page.clicked[-1] == '立即开聊' and page.sent is not None


async def test_recommend_title_must_start_like_the_recommend_popup(page):
    # fix round 1：推荐窗按“已向…发送打招呼语”认，不按子串认；别的弹窗标题里带这几个字也不归本模块关。
    for title in ('是否发送打招呼语', '已向发送打招呼语', '发送打招呼语'):
        page.dlg = {**page.spec, 'title': title}
        with pytest.raises(SourcingError) as e:await lc.dismiss_leftovers(Session(page))
        assert e.value.error_code == 'unknown_dialog' and page.clicked == [], title


async def test_greeting_containing_a_url_as_plain_text_can_be_chosen(page):
    # 打招呼语原文里有网址、单选项里是纯文字（没有链接元素）：照常按全等选中。
    out = await contact(page, greeting=G_URL)
    assert out['click_completed'] and page.sent == (JOB_B['title'], G_URL)


async def test_never_clicks_free_chat_or_checkboxes(page):
    s = Session(page)
    await contact(page, session=s)
    assert not any(w in c for c in page.clicked for w in NEVER), page.clicked
    # 推荐窗还开着时，把推荐窗底部按钮当成开聊按钮去点也点不下去：它在禁区里，文字也不全等。
    page.recommend = True
    state = await lc._look(s, page)
    index = [d['index'] for d in state['dialogs'] if d['kind'] == 'recommend'][0]
    before = list(page.clicked)
    with pytest.raises(SourcingError):await ls._click(s, page, ls.RESUME_PATH, [('areas.dialogs', index), ('contact.submit', None)], rules=lc.RULES)
    with pytest.raises(SourcingError):await ls._click(s, page, ls.RESUME_PATH, [('areas.dialogs', index), ('contact.submit', None)], rules=lc.SUBMIT_RULES, expect_text=lc.SUBMIT)
    # 找人、读详情的点击入口（不带 rules）不认 contact.* 的任何条目。
    with pytest.raises(SourcingError):await ls._click(s, page, ls.RESUME_PATH, [('contact.start', None)])
    assert page.clicked == before
    # 推荐窗里的免费开聊、全选、各勾选框、七天内不再提示，开聊弹窗的修改打招呼语，下拉里的去发职位：都落在登记的禁区里。
    html = fixture('resume.html').replace('<!--PROMO-->', recommend_popup() + contact_dialog([G_OTHER]) + job_dropdown([JOB_A]))
    hit = run('''setup(V.html,V.url);const c=s=>String(s||'').replace(/\\s+/g,'');const out={};
     for(const e of document.querySelectorAll('button,label,a')){const t=c(e.innerText);for(const w of V.words)if(t.includes(w))out[w]=(out[w]===undefined?true:out[w])&&!!e.closest(V.forbid)}return out''',
              html=html, url=URL, forbid=liepin_selectors.CONTACT_FORBIDDEN, words=['免费开聊', '全选', '不再提示', '修改打招呼语', '去发职位', '示**'])
    assert hit == {'免费开聊': True, '全选': True, '不再提示': True, '修改打招呼语': True, '去发职位': True, '示**': True}


async def test_greeting_missing_closes_dialog_without_sending(page):
    # 12-11 issue #1 起：找不到全等的一条时改用弹窗里选中的那一句；这里没有任何一句被选中，照旧放下。
    page.dialog(greetings=[G_OTHER], checked=None)
    with pytest.raises(ContactSetupMismatch) as e:await contact(page)
    assert e.value.kind == 'greeting' and '立即开聊' not in page.clicked and page.clicked[-1] == '弹窗×' and page.sent is None and page.dlg is None
    assert classify(e.value) == ('item', 'contact_setup_mismatch')


async def test_duplicate_greeting_text_is_a_mismatch(page):
    page.dialog(greetings=[G_BOUND, G_OTHER, G_BOUND], checked=None)
    with pytest.raises(ContactSetupMismatch) as e:await contact(page)
    assert e.value.kind == 'greeting' and G_BOUND not in page.clicked and '立即开聊' not in page.clicked and page.clicked[-1] == '弹窗×'


async def test_greeting_differing_by_one_character_is_a_mismatch(page):
    # 全等才算：平台上那条比岗位记录多一个字就不选。首尾空白和不可见字符不算差别。
    page.dialog(greetings=[G_OTHER, G_BOUND + '！'], checked=None)
    with pytest.raises(ContactSetupMismatch) as e:await contact(page)
    assert e.value.kind == 'greeting' and page.sent is None
    page = Page(greetings=[G_OTHER, ' ' + G_BOUND + '​ '])
    assert (await contact(page))['click_completed'] and page.sent[1].strip(' ​') == G_BOUND


async def test_default_greeting_that_is_already_the_bound_one_is_not_clicked_again(page):
    page.dialog(greetings=[G_BOUND, G_OTHER], checked=0)
    out = await contact(page)
    assert page.clicked == ['立即沟通', '开聊职位', JOB_B['title'], '立即开聊', '推荐窗×'] and out['click_completed'] and page.sent == (JOB_B['title'], G_BOUND)


async def test_job_missing_closes_dialog_without_sending(page):
    page.dialog(jobs=[JOB_A])
    with pytest.raises(ContactSetupMismatch) as e:await contact(page)
    assert e.value.kind == 'job' and page.clicked == ['立即沟通', '开聊职位', '弹窗×'] and page.sent is None


@pytest.mark.parametrize('stick', ['greeting', 'job'])
async def test_verify_mismatch_after_selection_does_not_send(page, stick):
    # 点选后页面显示的仍是别的招呼语（或别的职位）：复核不一致，关弹窗，不发。
    page.stick = stick
    with pytest.raises(ContactSetupMismatch) as e:await contact(page)
    assert e.value.kind == 'verify' and '立即开聊' not in page.clicked and page.clicked[-1] == '弹窗×' and page.sent is None


async def test_selection_changed_during_the_wait_before_the_send_click_does_not_send(page):
    # 先核验再发送：节奏等待之后、点开聊按钮之前当场再核对一次；这时选中的招呼语变了就不点。
    s = Session(page)
    def flip(n, kind):
        if n == 5:page.dlg['checked'] = 0
    s.before_act = flip
    with pytest.raises(ContactSetupMismatch) as e:await contact(page, session=s)
    assert e.value.kind == 'verify' and '立即开聊' not in page.clicked and page.clicked[-1] == '弹窗×' and page.sent is None


async def test_already_contacted_button_is_not_clicked(page):
    page.button = '继续沟通'
    with pytest.raises(AlreadyContacted) as e:await adapter(page).candidate(GID, JOB_B['id'])
    assert page.clicked == [] and classify(e.value) == ('item', 'already_contacted')
    # 跳过 candidate 直接开聊也一样：不点，右侧“我的沟通”面板不会被打开。
    a = adapter(page)
    with pytest.raises(AlreadyContacted):await a.contact_once({'geek_id': GID, 'job_id': JOB_B['id'], 'job_title': JOB_B['title'], 'greeting': G_BOUND})
    assert page.clicked == [] and not page.side_panel


async def test_continue_chat_side_panel_is_never_opened(page):
    # 核对时还是“立即沟通”，节奏等待期间按钮变成了“继续沟通”：点击前当场按文字全等再核对，不点。
    s = Session(page)
    def flip(n, kind):page.button = '继续沟通'
    s.before_act = flip
    with pytest.raises(SourcingError) as e:await contact(page, session=s)
    assert page.clicked == [] and not page.side_panel and page.sent is None and e.value.error_level == 'item'
    assert 'contact.start' not in ls.CLICKABLE and '继续沟通' in liepin_selectors.CONTACT_NEVER_CLICK_WORDS


async def test_sent_without_dialog_is_page_level(page):
    page.direct_send = True
    with pytest.raises(SourcingError) as e:await contact(page)
    assert e.value.error_level == 'page' and e.value.error_code == 'contact_dialog_missing' and page.clicked == ['立即沟通']
    assert str(e.value) == '点立即沟通后没有出现选择职位的窗口，消息可能已直接发出；已停止首聊，请人工查看'


async def test_no_dialog_and_nothing_sent_reports_an_incomplete_click(page):
    page.spec['show'] = False
    out = await contact(page)
    assert out == {'click_completed': False, 'button_after': '立即沟通', 'recommend_closed': True, 'error': 'dialog_not_shown'} and page.clicked == ['立即沟通']


async def test_late_recommend_popup_is_dismissed_before_next_contact(page):
    # 12-02 Review Focus 2：推荐窗晚到、上次没关掉，下一次开聊前先只点它的 ×。
    page.recommend = True
    await adapter(page).candidate(GID, JOB_B['id'])
    assert page.clicked == ['推荐窗×'] and not page.recommend


async def test_leftover_contact_dialog_is_dismissed_before_next_contact(page):
    page.dlg = dict(page.spec)
    s = Session(page)
    assert await lc.dismiss_leftovers(s) is True and page.clicked == ['弹窗×'] and page.dlg is None
    assert await lc.dismiss_leftovers(s) is False and page.clicked == ['弹窗×']


@pytest.mark.parametrize('escapes', [True, False])
async def test_recommend_popup_without_a_known_close_is_escaped_and_recorded_12_03(page, monkeypatch, escapes):
    # 12-03 14:06 第一次自动开聊现场：推荐窗认出来了，但里面没有认得的 ×（closes=0），系统什么都没点、推荐窗留在页面上。
    # 现在按一次 Esc 收起（不点任何按钮，免费开聊永远不碰），并只读记下页面骨架，供补准 × 的定位；Esc 收不掉也不硬点。
    recorded = []
    async def remember(session):recorded.append(1)
    monkeypatch.setattr(lc, '_remember_popup', remember)
    page.recommend_close = False;page.escape_closes = escapes
    out = await contact(page)
    assert out['click_completed'] is True and out['button_after'] == '继续沟通' and out['recommend_closed'] is escapes
    assert page.clicked[:-1][-1] == '立即开聊' and page.clicked[-1] == 'key:Escape' and recorded == [1]
    assert '免费开聊' not in ''.join(page.clicked) and '推荐窗×' not in page.clicked


async def test_recommend_popup_absent_is_fine(page):
    page.popup = False
    out = await contact(page)
    assert out == {'click_completed': True, 'button_after': '继续沟通', 'recommend_closed': True} and page.clicked[-1] == '立即开聊'


async def test_budget_refusing_the_first_click_sends_nothing(page):
    s = Session(page, refuse=lambda n, kind: True)
    with pytest.raises(ActionBudgetExhausted):await contact(page, session=s)
    assert page.clicked == [] and page.sent is None and page.dlg is None


async def test_budget_refusing_the_send_click_sends_nothing_and_the_dialog_is_closed_later(page):
    s = Session(page, refuse=lambda n, kind: n >= 4)  # 立即沟通、开聊职位、职位、招呼语之后预算用完
    with pytest.raises(ActionBudgetExhausted):await contact(page, session=s)
    assert page.clicked == ['立即沟通', '开聊职位', JOB_B['title'], G_BOUND] and page.sent is None and page.dlg is not None
    s.refuse = None
    assert await lc.dismiss_leftovers(s) is True and page.clicked[-1] == '弹窗×' and page.sent is None


async def test_budget_refusing_the_popup_close_is_reported_not_swallowed(page):
    s = Session(page, refuse=lambda n, kind: n >= 5)
    out = await contact(page, session=s)
    assert out == {'click_completed': True, 'button_after': '继续沟通', 'recommend_closed': False} and page.clicked[-1] == '立即开聊' and page.recommend
    s.refuse = None
    assert await lc.dismiss_leftovers(s) is True and page.clicked[-1] == '推荐窗×'


async def test_modal_with_an_unknown_title_is_left_alone(page):
    # 认不出标题的弹窗不归本模块关：照旧按页面级问题停下，什么都不点。
    page.dlg = {**page.spec, 'title': '示例标题'}
    with pytest.raises(SourcingError) as e:await adapter(page).candidate(GID, JOB_B['id'])
    assert (e.value.error_level, e.value.error_code) == ('page', 'unknown_dialog') and page.clicked == []
    with pytest.raises(SourcingError):await lc.dismiss_leftovers(Session(page))
    assert page.clicked == []
    # 点开聊按钮后出来的弹窗标题不对：不选职位、不选招呼语、不发、不关。
    page = Page(title='示例标题')
    with pytest.raises(SourcingError) as e:await contact(page)
    assert (e.value.error_level, e.value.error_code) == ('page', 'unknown_dialog') and page.clicked == ['立即沟通'] and page.sent is None
    # 认得的弹窗旁边还有一个认不得的：一个都不碰。
    page = Page();page.recommend = True;page.extra = contact_dialog([G_OTHER], title='示例标题').replace('ant-modal-root', 'ant-modal-root second')
    with pytest.raises(SourcingError):await adapter(page).candidate(GID, JOB_B['id'])
    assert page.clicked == [] and await lc.close_known(Session(page), page) is False and page.clicked == []


async def test_risk_words_in_a_dialog_stop_at_once(page):
    page.spec['greetings'] = [G_OTHER, G_BOUND + '账号异常请处理']
    s = Session(page)
    with pytest.raises(PlatformRiskNotice):await contact(page, session=s)
    assert page.clicked == ['立即沟通'] and s.risks and page.sent is None


async def test_detail_tab_must_still_be_this_person(page):
    for change in ('geek', 'url', 'closed', 'none'):
        s = Session(page);a = adapter(page, s);page.url, page.closed = URL, False
        if change == 'geek':s._boss_recommend_detail['geek_id'] = 'b2c3d4e5f6a1'
        if change == 'url':page.url = URL.replace(GID, 'b2c3d4e5f6a1')
        if change == 'closed':page.closed = True
        if change == 'none':s._boss_recommend_detail = None
        with pytest.raises(ProfileChanged):await a.prepare(case_for(JOB_B), {'profile': {'geek_id': GID}}, {'text': G_BOUND})
        with pytest.raises(ProfileChanged):await a.candidate(GID, JOB_B['id'])
        with pytest.raises(ProfileChanged):await a.contact_once({'geek_id': GID, 'job_id': JOB_B['id'], 'job_title': JOB_B['title'], 'greeting': G_BOUND})
    assert page.clicked == []


async def test_unbound_job_or_empty_greeting_never_reaches_the_page(page):
    a = adapter(page)
    with pytest.raises(ContactSetupMismatch) as e:await a.prepare({'id': 'case1', 'job': {'label': '测试岗位'}}, {'profile': {'geek_id': GID}}, {'text': G_BOUND})
    assert e.value.kind == 'job'
    with pytest.raises(ContactSetupMismatch) as e:await a.prepare(case_for(JOB_B), {'profile': {'geek_id': GID}}, {'text': ' '})
    assert e.value.kind == 'greeting' and page.clicked == []
    # candidate 的职位标识要与 prepare 时岗位绑定的一致。
    await a.prepare(case_for(JOB_B), {'profile': {'geek_id': GID}}, {'text': G_BOUND})
    with pytest.raises(ProfileChanged):await a.candidate(GID, JOB_A['id'])
    assert page.clicked == []


async def test_closing_the_detail_tab_first_dismisses_a_late_recommend_popup(page):
    # 推荐窗在开聊步骤等完之后才出来：关详情标签前的页面检查按标题认出它，只点它的 ×，不把它当成未识别的弹窗停下整个任务。
    s = Session(page);page.recommend = True
    assert await ls.close_profile(s) is True
    assert page.clicked == ['推荐窗×'] and page.closed and s._boss_recommend_detail is None


def test_promo_detection_goes_by_title_first():
    # 带开聊弹窗或推荐窗标题的弹窗，即使正文里有促销弹窗的用词，也不算促销弹窗。
    promo_words = '<p>金领券低至3.4折</p><span>立即抢!</span>'
    for html in (contact_dialog([G_OTHER + promo_words]), recommend_popup().replace('<p class="sub-title">', promo_words + '<p class="sub-title">')):
        assert evaluate(fixture('resume.html').replace('<!--PROMO-->', html), ls.PROMO_JS, URL) == {'promo': False, 'reason': 'contact'}
    untitled = contact_dialog([G_OTHER + promo_words], title='')
    assert evaluate(fixture('resume.html').replace('<!--PROMO-->', untitled), ls.PROMO_JS, URL)['promo'] is True


def test_forbidden_selectors_registered():
    for name in ('contact.free_chat', 'contact.recommend_check', 'contact.no_remind', 'contact.edit_greeting', 'contact.post_job'):
        assert liepin_selectors.REGISTRY[name].get('forbidden') is True and not liepin_selectors.REGISTRY[name].get('click'), name
        assert name not in lc.CLICKABLE and liepin_selectors.REGISTRY[name]['selector'] in liepin_selectors.CONTACT_FORBIDDEN
    # 可点的只有这六项，全是 never_replace；详情页其余按钮（resume.actions）照旧不可点。
    assert lc.CLICKABLE == {'contact.start', 'contact.close', 'contact.job_select', 'contact.job_option', 'contact.greeting', 'contact.submit'}
    assert all(liepin_selectors.REGISTRY[n]['never_replace'] is True for n in liepin_selectors.REGISTRY if n.startswith('contact.'))
    assert not liepin_selectors.REGISTRY['resume.actions'].get('click') and not any(n.startswith('contact.') for n in ls.CLICKABLE)
    # 开聊按钮的放行名单只去掉“弹窗里 × 以外的按钮”这一条，其余禁区照旧。
    assert lc.SUBMIT_RULES[0] == {'contact.submit'} and liepin_selectors.REGISTRY['contact.recommend_check']['selector'] in lc.SUBMIT_RULES[1]
    assert liepin_selectors.REGISTRY['contact.free_chat']['selector'] not in lc.SUBMIT_RULES[1]


def test_liepin_contact_is_in_release_signature():
    assert 'liepin_contact.py' in agent_workspace.PLATFORM_RUNTIME_FILES['liepin']


def test_recommend_namespace_builds_the_liepin_contact_only_when_outreach_is_open(page, monkeypatch):
    # fix round 1（审阅 Important 2）：猎聘适配没放开首聊时建不出开聊适配（第二道闸）；放开后才是 LiepinContact。
    from cloakup import sourcing_platform as sp
    s = Session(page)
    # 12-02 第 3b 批 Task 8：真适配已放开首聊；没放开的状态用替身。
    assert sp.adapter_for('liepin').outreach_enabled is True
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(sp.adapter_for('liepin'), outreach_enabled=False))
    with pytest.raises(PlatformWriteDisabled):ls.recommend.BossRecommendContact(s, require_greeting_proof=False)
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(sp.adapter_for('liepin'), writes_enabled=False, outreach_enabled=True))
    with pytest.raises(PlatformWriteDisabled):ls.recommend.BossRecommendContact(s, require_greeting_proof=False)
    monkeypatch.setitem(sp._ADAPTERS, 'liepin', dataclasses.replace(sp.adapter_for('liepin'), writes_enabled=True, outreach_enabled=True))
    # 12-02 Task 8 修正轮 1（审阅 Important 1）：适配放开了、首聊还在人工阶段时同样建不出（开关在调用时读，不是导入时的值）。
    monkeypatch.setattr(lc, 'LIEPIN_FIRST_CONTACT_AUTO', False)
    with pytest.raises(PlatformWriteDisabled, match='猎聘首聊仍在人工阶段，系统没有点击任何按钮'):ls.recommend.BossRecommendContact(s, require_greeting_proof=False)
    monkeypatch.setattr(lc, 'LIEPIN_FIRST_CONTACT_AUTO', True)
    built = ls.recommend.BossRecommendContact(s, require_greeting_proof=False)
    assert isinstance(built, LiepinContact) and built.s is s
    assert (lc.DIALOG_TITLE, lc.RECOMMEND_TITLE_PART, lc.START, lc.CONTINUE, lc.SUBMIT) == ('请选择职位开聊', '发送打招呼语', '立即沟通', '继续沟通', '立即开聊')


def test_contact_module_only_clicks_through_the_checked_click_path():
    # 静态守卫：liepin_contact 自己不直接点击、输入、按键，所有页面操作只经 liepin_search._click（当场核对、计预算）；页面脚本只读。
    text = Path(lc.__file__).read_text(encoding='utf-8')
    assert 'guard' not in lc.SHAPE_JS and liepin_chat.RECOVERY_GUARD_JS in lc.STATE_JS  # 点击前的当场重认不取走一闪而过的风险提示记录
    assert not re.search(r'\.(click|dblclick|tap|fill|type|type_text|press|press_sequentially|check|select_option|set_input_files|dispatch_event|focus)\(|dispatchEvent|\.value\s*=|_act\(', text)
    for js in (lc.STATE_JS, lc.SHAPE_JS, lc.DIALOG_JS, lc.OPTIONS_JS, lc.LIST_JS):
        for word in ('click(', 'dispatchEvent', 'focus(', '.value=', 'innerHTML=', 'setAttribute', 'createElement', 'location.href=', 'reload(', 'fetch('):assert word not in js, word


# ---- 12-02 第 3b 批 Task 6（控制方 12-02 裁定）：首聊记录与“我发起的”会话在本机对上的纯函数。行、会话头部、时间写法都没采到真实页面，待核实。 ----
async def test_contact_once_refuses_in_the_manual_phase_before_touching_the_page(page, monkeypatch):
    # 12-02 Task 8 修正轮 1（审阅 Important 1）：适配开关打开后，人工阶段只靠 autopilot.first_contact 里的一个判断挡着；
    # 开聊对象自己也要挡：开关关着时 contact_once 第一句就拒绝，不读页面、不点任何按钮（即使对象是开关打开时建出来的）。
    s = Session(page);a = adapter(page, s)
    proof = await a.prepare(case_for(JOB_B), {'profile': {'geek_id': GID}}, {'text': G_BOUND})
    seen = []
    async def look(*args, **kwargs):seen.append('look');raise AssertionError('manual phase read the page')
    monkeypatch.setattr(lc, '_look', look)
    monkeypatch.setattr(lc, 'LIEPIN_FIRST_CONTACT_AUTO', False)
    with pytest.raises(PlatformWriteDisabled, match='^猎聘首聊仍在人工阶段，系统没有点击任何按钮$') as refused:await a.contact_once(proof)
    assert classify(refused.value)[0] == 'page' and seen == [] and page.clicked == [] and page.sent is None
    assert lc.MANUAL_PHASE == '猎聘首聊仍在人工阶段，系统没有点击任何按钮'


import time as _time
from datetime import datetime as _dt

M_NOW = _dt(2026, 12, 2, 15, 0, tzinfo=lc.TZ).timestamp()
M_GREETING = '您好，看到您的经历想聊聊'


def _record(pid, label='周**', status='admin_pending', at=M_NOW - 3600, **extra):
    stamp = {'admin_pending_at': at} if status == 'admin_pending' else {'claimed_at': at, 'approval_actor': 'automation'}
    return {'id': pid, 'profile': {'platform_label': label}, 'outbox': [{'id': 'm-' + pid, 'intent': 'first_contact', 'status': status, 'text': M_GREETING, **stamp, **extra}]}


def _match_case(*people, **extra):
    return {'id': 'c1', 'platform': 'liepin', 'job': {'label': '测试职位A'}, 'candidates': {p['id']: p for p in people}, **extra}


def _conv(chat_id='x1', receiver='周先生', text=M_GREETING, first_time='今天 14:10', job='测试职位A', direction='out', **extra):
    return {'valid': True, 'chat_id': chat_id, 'receiver': receiver, 'job_title': job, 'first_direction': direction if direction != 'unknown' else None, 'first_time': first_time,
            'messages': [{'external_id': 'e1', 'direction': direction, 'text': text, 'status': 'delivered', 'card': False}], **extra}


def test_shown_time_reads_the_known_spellings_only():
    day = _dt(2026, 12, 2, tzinfo=lc.TZ).timestamp()
    assert lc.shown_time('今天 14:10', M_NOW) == (day + 14 * 3600 + 600, 60) == lc.shown_time('14:10', M_NOW)
    assert lc.shown_time('昨天 10:00', M_NOW) == (day - 86400 + 10 * 3600, 60) and lc.shown_time('昨天', M_NOW) == (day - 86400, 86400)
    assert lc.shown_time('11月27日', M_NOW) == (_dt(2026, 11, 27, tzinfo=lc.TZ).timestamp(), 86400) == lc.shown_time('2026-11-27', M_NOW)
    assert lc.shown_time('12-30 09:05', M_NOW) == (_dt(2025, 12, 30, 9, 5, tzinfo=lc.TZ).timestamp(), 60)  # 没写年份又落在将来：去年的
    for text in ('', None, '刚刚', '2月30日', '25:00', '3天前', '星期', '星期八', '下午', '14:10:05'):assert lc.shown_time(text, M_NOW) is None, text
    # 12-02 终审 C1：常见写法逐一核对。星期几（M_NOW 是星期三）取今天之前最近的那一天（1 到 7 天前；今天在列表上写时分），可带时分；年月日斜杠、中文月日都认。
    assert lc.shown_time('星期一', M_NOW) == (day - 2 * 86400, 86400) == lc.shown_time('周一', M_NOW)
    assert lc.shown_time('星期三', M_NOW) == (day - 7 * 86400, 86400) and lc.shown_time('星期日', M_NOW) == (day - 3 * 86400, 86400) == lc.shown_time('星期天', M_NOW)
    assert lc.shown_time('星期二 09:30', M_NOW) == (day - 86400 + 9 * 3600 + 1800, 60)
    assert lc.shown_time('2026/11/27', M_NOW) == lc.shown_time('11-27', M_NOW) == lc.shown_time('2026年11月27日', M_NOW) == (_dt(2026, 11, 27, tzinfo=lc.TZ).timestamp(), 86400)
    assert lc.surname('周**') == '周' == lc.surname(' 周先生') and lc.surname('**') == '' == lc.surname('') == lc.surname(None)


def test_prefilter_marks_only_the_surname_matching_row():
    # 裁定第 2 条：只有称呼第一个字与某条未对上记录的脱敏姓名第一个字相同的“我发起的”行才标 pending_first_contact；不是把所有没绑定的行都标上。
    bound = {'id': 'b', 'profile': {'platform_label': '周先生'}, 'conversation': {'chat_id': 'r4'}, 'outbox': []}
    case = _match_case(_record('p1'), bound)
    rows = [{'chat_id': 'r1', 'receiver': '周先生', 'initiated': True, 'time': '14:10'}, {'chat_id': 'r2', 'receiver': '盛女士', 'initiated': True, 'time': '14:10'},
            {'chat_id': 'r3', 'receiver': '周女士', 'initiated': False}, {'chat_id': 'r4', 'receiver': '周先生', 'initiated': True}, {'chat_id': 'r5', 'receiver': '', 'initiated': True}]
    out = lc.flag_rows(case, rows, M_NOW)
    assert [r['chat_id'] for r in out if r.get('pending_first_contact')] == ['r1'] and out[1:] == rows[1:] and 'pending_first_contact' not in rows[0]
    # 脱敏姓名一个字都没露出：谁都不通过。没有未对上的记录：原样返回。
    assert not any(r.get('pending_first_contact') for r in lc.flag_rows(_match_case(_record('p1', label='**')), rows, M_NOW))
    assert lc.flag_rows(_match_case(_record('p1', status='expired')), rows, M_NOW) is rows
    # 行上的时间明显早于记录（昨天、上周的日期）不通过；读不懂的时间不排除；当天的时分早于交出时间两分钟以上也不通过。
    flagged = lambda shown: bool(lc.flag_rows(case, [{'chat_id': 'r1', 'receiver': '周先生', 'initiated': True, 'time': shown}], M_NOW)[0].get('pending_first_contact'))
    # 12-02 终审 C1：行上时间读不出（空、看不懂）也不通过（fail closed）；星期几按日期比。
    assert [flagged(t) for t in ('昨天', '11月27日', '13:00', '13:59', '14:10', '星期一', '', '看不懂')] == [False, False, False, True, True, False, False, False]
    # 已经与这条记录核对过的会话不再标（不再为它打开）；另一条没核对过的同姓记录仍可以让它通过。
    case['first_contact_checked'] = {'r1': ['m-p1']};assert flagged('14:10') is False
    case['candidates']['p2'] = _record('p2');assert flagged('14:10') is True


def test_unreconciled_covers_handoffs_submitted_and_unknown_within_a_week(monkeypatch):
    monkeypatch.setattr(lc, 'LIEPIN_FIRST_CONTACT_AUTO', False)  # 人工阶段：只有未对上的记录才让这一轮多读“我发起的”
    monkeypatch.setattr(lc.time, 'time', lambda: M_NOW)  # 12-09：wants_initiated 按真实时钟算“一周内”，记录的日期固定，过了 12-09 15:00 这条用例就挂
    submitted = _record('s', status='sent', receipt={'evidence': 'x', 'delivery_status': 'submitted'})
    confirmed = _record('k', status='sent', receipt={'evidence': 'x', 'conversation': {'chat_id': 'z9'}})
    old = _record('o', at=M_NOW - 8 * 86400);bound = {**_record('b'), 'conversation': {'chat_id': 'y'}};aborted = _record('a', status='delivery_unknown', abort_reason='x')
    case = _match_case(_record('h'), submitted, _record('u', status='delivery_unknown'), confirmed, old, bound, aborted, _record('e', status='expired'))
    assert [p['id'] for p, _m in lc.unreconciled(case, M_NOW)] == ['h', 's', 'u']
    assert lc.wants_initiated([case]) and not lc.wants_initiated([{**case, 'platform': 'boss'}]) and not lc.wants_initiated([_match_case(confirmed)], outreach=True)


def test_conversation_matches_exactly_one_pending_record():
    case = _match_case(_record('p1'), _record('p2', label='盛**'))
    found = lc.match_conversation(case, _conv(), M_NOW)
    assert found['result'] == 'match' and found['person']['id'] == 'p1' and found['message']['id'] == 'm-p1' and found['checked'] == ['m-p1', 'm-p2']
    assert found['sent_at'] == _dt(2026, 12, 2, 14, 10, tzinfo=lc.TZ).timestamp()
    # 12-02 终审 C1：时间读不出来不放过：其余条件都成立时按“还没法核对”（unreadable，条件名 time_unreadable，由调用方在有上限的重试里再看）；其余条件不成立照样 mismatch。
    assert lc.match_conversation(case, _conv(first_time=''), M_NOW) == {'result': 'unreadable', 'reason': 'time_unreadable'}
    # 12-22 issue #37：文字不同不再先否决；时间读不出时同样先重试。
    assert lc.match_conversation(case, _conv(first_time='', text='别的话'), M_NOW) == {'result': 'unreadable', 'reason': 'time_unreadable'}
    # 空白和不可见字符按 liepin_chat 的规整处理，其余必须全等。
    assert lc.match_conversation(case, _conv(text=' ' + M_GREETING + '​'), M_NOW)['result'] == 'match'
    for conv, why in ((_conv(receiver='李先生'), 'surname'), (_conv(job='别的职位'), 'job'), (_conv(direction='in'), 'first_message'), (_conv(text=M_GREETING + '！'), 'greeting'),
                      (_conv(first_time='今天 13:50'), 'time'), (_conv(first_time='昨天 16:00'), 'time')):
        got = lc.match_conversation(case, conv, M_NOW)
        assert got == {'result': 'mismatch', 'checked': ['m-p1', 'm-p2'], 'reason': why}, why
    # 首条消息早于记录两分钟以内算时钟误差；管理员代点的没有上限（可以隔天再点）。
    assert lc.match_conversation(case, _conv(first_time='今天 13:58'), M_NOW)['result'] == 'match'
    assert lc.match_conversation(_match_case(_record('p1', at=M_NOW - 2 * 86400)), _conv(first_time='今天 09:30'), M_NOW)['result'] == 'match'
    # 没有未对上的记录、消息没加载出来：各有各的结果，不当成没对上。
    assert lc.match_conversation(_match_case(), _conv(), M_NOW) == {'result': 'none'} and lc.match_conversation(case, {**_conv(), 'messages': []}, M_NOW) == {'result': 'unreadable'}
    # 已经与这条会话核对过的记录不再核对。
    case['first_contact_checked'] = {'x1': ['m-p1', 'm-p2']};assert lc.match_conversation(case, _conv(), M_NOW) == {'result': 'none'}


def test_unreadable_time_never_matches_another_same_surname_chat_12_02_终审():
    # 12-02 终审 C1 探针：交给管理员的“王**”记录，碰上管理员早先亲手发起、同姓同职位同招呼语的“王先生”会话，消息时间是“星期一”或空 → 以前时间检查放过、对上了。
    # 现在：“星期一”按日期比（早于交出时间）→ mismatch（time）；空 → 没法核对（unreadable），不接手；行上时间读不出也不预筛通过。
    case = _match_case(_record('w1', label='王**'))
    old = _conv(receiver='王先生', first_time='星期一')
    assert lc.match_conversation(case, old, M_NOW) == {'result': 'mismatch', 'checked': ['m-w1'], 'reason': 'time'}
    assert lc.match_conversation(case, _conv(receiver='王先生', first_time=''), M_NOW)['result'] == 'unreadable'
    assert lc.match_conversation(case, _conv(receiver='王先生', first_time='看不懂的时间'), M_NOW)['result'] == 'unreadable'
    for shown in ('星期一', '', '看不懂'):
        assert not lc.flag_rows(case, [{'chat_id': 'r1', 'receiver': '王先生', 'initiated': True, 'time': shown}], M_NOW)[0].get('pending_first_contact'), shown
    # 对得上的那条（今天交出后的时分）照常对上。
    assert lc.match_conversation(case, _conv(receiver='王先生', first_time='今天 14:10'), M_NOW)['result'] == 'match'


def test_system_send_must_fall_inside_the_claim_window():
    # 系统发出的首聊：消息时间不早于占位（两分钟误差）、不晚于占位后 15 分钟。
    case = _match_case(_record('p1', status='delivery_unknown', at=_dt(2026, 12, 2, 14, 0, tzinfo=lc.TZ).timestamp()))
    assert [lc.match_conversation(case, _conv(first_time=t), M_NOW)['result'] for t in ('今天 13:56', '今天 13:57', '今天 14:15', '今天 14:16', '')] == ['mismatch', 'match', 'match', 'mismatch', 'unreadable']
    assert lc.match_conversation(case, _conv(first_time='今天 14:16'), M_NOW)['reason'] == 'time' and lc.match_conversation(case, _conv(), M_NOW)['sent_at'] is not None


def test_two_records_or_a_second_conversation_are_ambiguous():
    # 裁定第 3 条：两条记录都对得上同一条会话，或这条会话还对得上一条已经在别的会话里对上的记录 → 分不清，不接手。
    case = _match_case(_record('p1'), _record('p2'))
    assert lc.match_conversation(case, _conv(), M_NOW) == {'result': 'ambiguous', 'checked': ['m-p1', 'm-p2']}
    done = _record('p3', status='sent', receipt={'evidence': 'x', 'conversation': {'chat_id': 'other'}});done['conversation'] = {'chat_id': 'other'}
    assert lc.match_conversation(_match_case(_record('p1'), done), _conv(), M_NOW) == {'result': 'ambiguous', 'checked': ['m-p1']}
    # 已对上的那条时间对不上（前一天交出、当时就对上了）就不算：照常对上。
    done['outbox'][0]['admin_pending_at'] = M_NOW - 86400;done['outbox'][0]['claimed_at'] = M_NOW - 86400;done['outbox'][0].pop('admin_pending_at')
    assert lc.match_conversation(_match_case(_record('p1'), done), _conv(), M_NOW)['result'] == 'match'
    assert lc.could_match(case, 'x1', '周先生', M_NOW) and not lc.could_match(case, 'x1', '李先生', M_NOW) and not lc.could_match({**case, 'first_contact_checked': {'x1': ['m-p1', 'm-p2']}}, 'x1', '周先生', M_NOW)


def test_sending_first_message_is_unreadable_and_day_only_time_keeps_its_day():
    # 12-02 Task 6 复核 Minor 3：最早一条我方消息还在发送中 → 没法核对（unreadable），不是没对上。
    case = _match_case(_record('p1', at=M_NOW - 2 * 86400))
    conv = _conv();conv['messages'][0]['status'] = 'sending'
    assert lc.match_conversation(case, conv, M_NOW) == {'result': 'unreadable'}
    # 复核 Minor 1：消息时间只有日期时发出时间留在那一天（不早于交出时间），不换成现在；是今天或读不出才用现在（None）。
    day = _dt(2026, 12, 1, tzinfo=lc.TZ).timestamp()
    assert lc.match_conversation(case, _conv(first_time='昨天'), M_NOW)['sent_at'] == day
    assert lc.match_conversation(_match_case(_record('p1', at=day + 3600)), _conv(first_time='昨天'), M_NOW)['sent_at'] == day + 3600
    assert lc.match_conversation(case, _conv(first_time='今天'), M_NOW)['sent_at'] is None and lc.match_conversation(case, _conv(first_time=''), M_NOW)['result'] == 'unreadable'  # 12-02 终审 C1
    assert lc.match_conversation(case, _conv(first_time='昨天 10:00'), M_NOW)['sent_at'] == day + 10 * 3600
    # 已有结果（对上待定、或没对上）的会话不再为这条记录标行；还有一行没结果时这条记录不能定。
    rows = [{'chat_id': 'r1', 'receiver': '周先生', 'initiated': True, 'time': '14:10'}, {'chat_id': 'r2', 'receiver': '周女士', 'initiated': True, 'time': '14:10'}]
    held = {**case, 'first_contact_matches': {'m-p1': {'r1': {'binding': {'chat_id': 'r1'}}}}}
    assert [bool(r.get('pending_first_contact')) for r in lc.flag_rows(held, rows, M_NOW)] == [False, True]


def test_row_in_both_tabs_is_treated_as_initiated():
    # 控制方裁定：同时在“新招呼”和“我发起的”里的行（不应发生）按“我发起的”处理：没通过预筛就不导入。
    case = {'job': {'label': '测试职位A'}}
    assert liepin_chat.importable(case, {'new_greeting': True, 'initiated': True}) is False
    assert liepin_chat.importable(case, {'new_greeting': True, 'initiated': True, 'pending_first_contact': True}) is True and liepin_chat.importable(case, {'new_greeting': True, 'initiated': False}) is True


def test_conversation_held_for_one_record_cannot_also_match_a_newer_record():
    # 复核修复自查：一条会话已经对上记录 A、还在等 A 的其他行核对完；这时又来了同姓的记录 B，这条会话对 B 也成立 → 分不清，不能两条记录各接手一次同一条会话。
    a = _record('p1');b = _record('p2')
    case = _match_case(a, b, first_contact_matches={'m-p1': {'x1': {'binding': {'chat_id': 'x1'}}}})
    assert lc.match_conversation(case, _conv(), M_NOW) == {'result': 'ambiguous', 'checked': ['m-p2', 'm-p1']}
    assert lc.match_conversation(case, _conv(text='别的话'), M_NOW) == {'result': 'mismatch', 'checked': ['m-p2'], 'reason': 'greeting'}


def test_owed_rows_are_tracked_per_record_only_when_the_tab_was_read():
    # 12-02 Task 6 复核修复第 2 轮：每条记录还欠结果的行记在岗位上；没读“我发起的”的轮次（行上 initiated 为 None）什么都不变。
    case = _match_case(_record('p1'), _record('p2', label='盛**'))
    read = [{'chat_id': c, 'receiver': r, 'initiated': True, 'time': '14:10'} for c, r in (('r1', '周先生'), ('r2', '周女士'), ('r3', '李先生'))]
    unread = [dict(r, initiated=None) for r in read]
    assert lc.tab_read(read) and not lc.tab_read(unread) and not lc.tab_read([]) and lc.tab_read([{'chat_id': 'r1', 'initiated': False}])
    assert lc.note_owed(case, unread, M_NOW) == (False, []) and 'first_contact_owed' not in case
    assert lc.note_owed(case, read, M_NOW) == (True, []) and case['first_contact_owed'] == {'m-p1': {'r1': 0, 'r2': 0}} and lc.owed(case, 'm-p1') == ['r1', 'r2'] and lc.owed(case, 'm-p2') == []
    # 有了结果（没对上，或对上待定）的不再欠；不在标签里的记一次缺席，没读标签的轮次不记。
    case['first_contact_checked'] = {'r1': ['m-p1']}
    assert lc.owed(case, 'm-p1') == ['r2'] and lc.note_owed(case, unread, M_NOW) == (False, [])
    assert lc.note_owed(case, read[:1], M_NOW) == (True, []) and case['first_contact_owed'] == {'m-p1': {'r2': 1}}
    assert lc.note_owed(case, read, M_NOW) == (True, []) and case['first_contact_owed'] == {'m-p1': {'r2': 0}}  # 又出现：重新计数
    for expected in ((True, []), (True, []), (True, [('m-p1', 'r2')])):assert lc.note_owed(case, read[:1], M_NOW) == expected
    assert 'first_contact_owed' not in case and lc.ABSENT_READS == 3
    # 记录不再是未对上的（作废、已对上）：欠的行一并清掉。
    case = _match_case(_record('p1'));lc.note_owed(case, read, M_NOW);case['candidates']['p1']['outbox'][0]['status'] = 'expired'
    assert lc.note_owed(case, read, M_NOW) == (True, []) and 'first_contact_owed' not in case


# 12-07 现场：同一岗位几分钟内先后给两位同姓的人打招呼（张 12-04 16:05／16:06、陈 12-06 13:47／13:49、王），“我发起的”里称呼、职位、招呼语、时间都一样，
# 判 ambiguous 后不再打开，这几位回复了系统也看不到。两步：防止（同姓的还没对上时先不联系同姓的人）＋补救（分不清时再比会话头部的年龄、工作年限、学历）。
def test_profile_traits_from_header_and_summary_12_07():
    assert lc.traits(['北京', '45岁', '本科', '工作21年']) == {'age': 45, 'years': 21, 'edu': '本科'}
    assert lc.traits('41岁 工作19年 本科 石家庄 求职期望： 石家庄猎头顾问/助理') == {'age': 41, 'years': 19, 'edu': '本科'}
    assert lc.traits('') == {} and lc.traits(None) == {} and lc.traits(['上海']) == {}


def test_header_profile_tells_same_surname_records_apart_12_07():
    a = _record('p1', label='张**');a['profile']['summary'] = '41岁 工作19年 本科 石家庄 求职期望： 石家庄猎头顾问/助理'
    b = _record('p2', label='张**');b['profile']['summary'] = '34岁 工作12年 本科 重庆 求职期望： 重庆招聘专员/助理'
    case = _match_case(a, b)
    assert lc.match_conversation(case, _conv(receiver='张先生'), M_NOW)['result'] == 'ambiguous'  # 头部读不出：照旧分不清
    out = lc.match_conversation(case, _conv(receiver='张先生', header_info=['石家庄', '41岁', '本科', '工作19年']), M_NOW)
    assert out['result'] == 'match' and out['person']['id'] == 'p1'
    # 生日、跨年：年龄、工作年限差 1 也认；差 2 不认。都对不上 → mismatch（profile）。
    assert lc.match_conversation(case, _conv(receiver='张先生', header_info=['重庆', '35岁', '本科', '工作13年']), M_NOW)['person']['id'] == 'p2'
    assert lc.match_conversation(case, _conv(receiver='张先生', header_info=['北京', '45岁', '本科', '工作21年']), M_NOW) == {'result': 'mismatch', 'checked': ['m-p1', 'm-p2'], 'reason': 'profile'}
    # 本机资料里没有这些字段：不拿它排除（照旧按前面的条件）。
    c = _record('p3', label='张**');d = _record('p4', label='张**')
    assert lc.match_conversation(_match_case(c, d), _conv(receiver='张先生', header_info=['北京', '45岁', '本科', '工作21年']), M_NOW)['result'] == 'ambiguous'


def test_same_surname_waits_while_another_greeting_is_unmatched_12_07():
    case = _match_case(_record('p1', label='张**', status='delivery_unknown', at=M_NOW - 600))
    assert lc.surname_pending(case, '张**', M_NOW) and lc.surname_pending(case, '张先生', M_NOW)
    assert not lc.surname_pending(case, '李**', M_NOW) and not lc.surname_pending(case, '**', M_NOW)
    old = _match_case(_record('p1', label='张**', status='delivery_unknown', at=M_NOW - lc.SURNAME_WAIT_SECONDS - 60))
    assert not lc.surname_pending(old, '张**', M_NOW)  # 卡了很久的旧记录不挡人（它本来就对不上了）
    import inspect
    from cloakup import autopilot as ap
    assert "FM.surname_pending(case,card.get('platform_label'))" in inspect.getsource(ap.first_contact)


def test_ambiguous_checks_from_before_are_reopened_once_12_07():
    # 已经判过 ambiguous、不再打开的会话：12-07 起有了头部比对，按岗位审计里的 ambiguous 结论把这些记录从“核对过”里拿掉一次，下一轮重新打开核对；只做一次。
    case = _match_case(_record('p1'), _record('p2'), first_contact_checked={'x1': ['m-p1', 'm-p2', 'm-other'], 'x2': ['m-p1']},
                       audit=[{'kind': 'first_contact_checked', 'details': {'chat_id': 'x1', 'result': 'ambiguous', 'message_ids': ['m-p1', 'm-p2']}},
                              {'kind': 'first_contact_checked', 'details': {'chat_id': 'x2', 'result': 'mismatch', 'message_ids': ['m-p1']}}])
    assert lc.reopen_ambiguous(case) is True
    assert case['first_contact_checked'] == {'x1': ['m-other'], 'x2': ['m-p1']} and case['ambiguous_reopened'] == 1
    assert lc.reopen_ambiguous(case) is False



# 12-11 issue #1（任务 ae81a427 岗位“高端猎聘交付岗”15:31）：平台上的打招呼语与岗位记录不全等，整个岗位放下一天。
# 管理员决定按猎聘自己的规则：找不到全等且唯一的一条时，用弹窗里恰好一条被选中、非空、不含联系方式的那一句发出，并如实报告实际用的原文。
async def test_adopts_the_single_checked_greeting_when_none_matches_issue1_12_11(page):
    page.dialog(greetings=[G_OTHER, G_BOUND + '！'], checked=0)
    out = await contact(page)
    assert out == {'click_completed': True, 'button_after': '继续沟通', 'recommend_closed': True, 'greeting_adopted': G_OTHER}
    assert page.sent == (JOB_B['title'], G_OTHER) and G_OTHER not in page.clicked  # 已选中，不再点
    assert page.clicked == ['立即沟通', '开聊职位', JOB_B['title'], '立即开聊', '推荐窗×']


async def test_adopts_checked_one_even_when_the_record_text_appears_twice_issue1_12_11(page):
    page.dialog(greetings=[G_BOUND, G_OTHER, G_BOUND], checked=1)
    out = await contact(page)
    assert out['greeting_adopted'] == G_OTHER and page.sent == (JOB_B['title'], G_OTHER)


async def test_checked_greeting_with_a_url_is_adopted_like_production_12_18(page):
    # 12-11 issue #1 起含联系方式的选中句不照用；12-18 与线上口径一致：平台预存的打招呼语照原文使用，带网址的照常发送。
    page.dialog(greetings=[G_URL, G_OTHER], checked=0)
    out = await contact(page)
    assert lc._norm(out['greeting_adopted']) == lc._norm(G_URL) and page.sent == (JOB_B['title'], G_URL)  # 照用的原文按页面读到的记（去掉空白）


async def test_an_alternate_greeting_is_never_replaced_by_the_checked_one_issue1_12_11(page):
    # 备用招呼语对不上仍按 12-09 的规则停用这一句（autopilot.not_sent），不能被默认那句悄悄顶替，否则轮换形同虚设。
    page.dialog(greetings=[G_OTHER], checked=0)
    a = adapter(page);case = {**case_for(JOB_B), 'desired_greeting': '岗位主句', 'job_sourcing': {'greeting_alternates': [G_BOUND]}}
    proof = await a.prepare(case, {'profile': {'geek_id': GID}}, {'text': G_BOUND})
    await a.configure('测试岗位', G_BOUND);await a.candidate(proof['geek_id'], proof['job_id'])
    with pytest.raises(ContactSetupMismatch) as e:await a.contact_once(proof)
    assert e.value.kind == 'greeting' and page.sent is None


def test_reconcile_matches_the_adopted_text_not_the_draft_issue1_12_11():
    # 对上“我发起的”会话时按实际发出的那一句（sent_text）比首条我方消息。
    first = {'direction': 'out', 'text': G_OTHER}
    assert lc._failed_greeting({'text': G_BOUND, 'sent_text': G_OTHER}, first) is False
    assert lc._failed_greeting({'text': G_BOUND}, first) is True


# 12-18 issue #17：真实下拉选项是“截断职位名...公司经验薪资城市”的拼接串，不带职位标识；全等与别名都认不出。按截断前缀认，仍要唯一。
JOB_LONG = {'id': '12345678', 'title': '测试职位B高级研发工程师（示例城市甲）'}
SHOWN_LONG = {'id': '12345678', 'title': '测试职位B高级研发...'}


async def test_truncated_job_option_is_chosen_by_its_prefix_issue17_12_18():
    page = Page(jobs=[JOB_A, SHOWN_LONG], greetings=[G_OTHER, G_BOUND])
    out = await contact(page, job=JOB_LONG)
    assert out['click_completed'] and page.clicked[:3] == ['立即沟通', '开聊职位', SHOWN_LONG['title']] and page.sent == (SHOWN_LONG['title'], G_BOUND)
    # 省略号写成单个“…”也认（NFKC 规整后同样是省略号）。
    page = Page(jobs=[JOB_A, {**SHOWN_LONG, 'title': '测试职位B高级研发…'}], greetings=[G_OTHER, G_BOUND])
    assert (await contact(page, job=JOB_LONG))['click_completed'] and page.sent_job == JOB_LONG['id']


async def test_two_options_truncated_to_the_same_prefix_send_nothing_issue17_12_18():
    twin = {'id': '87654321', 'title': SHOWN_LONG['title']}
    page = Page(jobs=[twin, SHOWN_LONG])
    with pytest.raises(ContactSetupMismatch) as e:await contact(page, job=JOB_LONG)
    assert e.value.kind == 'job' and page.clicked == ['立即沟通', '开聊职位', '弹窗×'] and page.sent is None


@pytest.mark.parametrize('shown', ['测试职...', '测试职位B高...', '测试职位C高级研发...', JOB_LONG['title'] + '...', '测试职位B高级研发'])
async def test_short_or_foreign_prefixes_are_not_the_bound_job_issue17_12_18(shown):
    # 太短（不到 6 个字，或不到 8 个字且不到职位名的 60%）、不是职位名的前缀、不比职位名短、没有省略号：都不认。
    page = Page(jobs=[JOB_A, {'id': '12345678', 'title': shown}])
    with pytest.raises(ContactSetupMismatch) as e:await contact(page, job=JOB_LONG)
    assert e.value.kind == 'job' and page.sent is None


async def test_job_and_greeting_mismatches_are_logged_apart_issue17_12_18(page, monkeypatch):
    seen = []
    monkeypatch.setattr(lc, 'log', lambda _category, **kw: seen.append(kw))
    page.dialog(jobs=[JOB_A])
    with pytest.raises(ContactSetupMismatch):await contact(page)
    assert {'type': 'liepin_contact', 'step': 'job_mismatch', 'options': 1, 'id': 0, 'title': 0, 'prefix': 0} in seen
    seen.clear();page = Page(greetings=[G_OTHER, G_URL], checked=None)
    with pytest.raises(ContactSetupMismatch):await contact(page)
    hit = [s for s in seen if s.get('step') == 'greeting_mismatch']
    assert hit == [{'type': 'liepin_contact', 'step': 'greeting_mismatch', 'options': 2, 'visible': 2, 'matched': 0, 'checked': 0, 'adoptable': True, 'checked_clean': None}]
    assert not any(G_OTHER in str(s) for s in seen)  # 不记打招呼语原文


async def test_checked_greeting_is_recognised_by_its_circle_mark_issue17_12_18():
    # 选中只体现在圆点（select-circle-wrap-active）上、整项没有 li-select-active 时也算选中，照 issue #1 的规则照用这一句。
    page = Page(greetings=[G_OTHER, G_BOUND + '！'], checked=0)
    real = page.html
    page.html = lambda: real().replace('li-item li-select-new li-select-active', 'li-item li-select-new')
    out = await contact(page)
    assert out['greeting_adopted'] == G_OTHER and page.sent == (JOB_B['title'], G_OTHER)


# 12-18 issue #13：绑定时存下的职位名本身是截断名（带省略号），下拉显示完整名，或也被截断（长短不一）。反过来按截断前缀认，仍要唯一。
BOUND_CUT = {'id': '12345678', 'title': '测试职位B高级研发...'}


@pytest.mark.parametrize('shown', [JOB_LONG['title'], '测试职位B高级研发工程...', '测试职位B高级研发…'])
async def test_truncated_bound_title_matches_the_full_or_truncated_option_issue13_12_18(shown):
    page = Page(jobs=[JOB_A, {'id': '12345678', 'title': shown}], greetings=[G_OTHER, G_BOUND])
    out = await contact(page, job=BOUND_CUT)
    assert out['click_completed'] and page.clicked[:3] == ['立即沟通', '开聊职位', shown] and page.sent == (shown, G_BOUND)


async def test_truncated_bound_title_with_two_options_sharing_it_sends_nothing_issue13_12_18():
    page = Page(jobs=[JOB_LONG, {'id': '87654321', 'title': '测试职位B高级研发主管'}])
    with pytest.raises(ContactSetupMismatch) as e:await contact(page, job=BOUND_CUT)
    assert e.value.kind == 'job' and page.clicked == ['立即沟通', '开聊职位', '弹窗×'] and page.sent is None


@pytest.mark.parametrize('bound', ['测试...', '测试职位C高级研发...'])
async def test_short_or_foreign_truncated_bound_title_is_not_matched_issue13_12_18(bound):
    page = Page(jobs=[JOB_A, JOB_LONG])
    with pytest.raises(ContactSetupMismatch) as e:await contact(page, job={'id': '12345678', 'title': bound})
    assert e.value.kind == 'job' and page.sent is None


# 12-18 与线上口径一致：前缀不短于 6 个字，并且不短于 8 个字或职位名的 60%（原为 4 个字、40%）。正反两个方向都按这条线。
@pytest.mark.parametrize('bound, shown, ok', [
    ('示例职位甲乙丙', '示例职位甲乙...', True),                 # 6 个字，且 ≥ 7×60%
    ('示例职位甲乙丙', '示例职位甲...', False),                  # 5 个字（原口径认）
    ('示例职位甲乙丙丁戊己庚辛', '示例职位甲乙丙...', False),    # 7 个字，< 8 且 < 12×60%（原口径认）
    ('示例职位甲乙丙丁戊己庚辛', '示例职位甲乙丙丁...', True),   # 8 个字
    ('示例职位甲乙...', '示例职位甲乙丙', True),                 # 反向：绑定名截断前 6 个字
    ('示例职位甲...', '示例职位甲乙丙', False),                  # 反向：只有 5 个字（原口径认）
])
async def test_prefix_thresholds_match_the_production_rule_12_18(bound, shown, ok):
    page = Page(jobs=[JOB_A, {'id': '12345678', 'title': shown}], greetings=[G_OTHER, G_BOUND])
    job = {'id': '12345678', 'title': bound}
    if ok:
        assert (await contact(page, job=job))['click_completed'] and page.sent == (shown, G_BOUND)
    else:
        with pytest.raises(ContactSetupMismatch) as e:await contact(page, job=job)
        assert e.value.kind == 'job' and page.sent is None


async def test_job_option_unresolvable_is_certainly_not_sent_issue42_12_20(page, monkeypatch):
    # 12-20 issue #42：开聊弹窗里“开聊职位”选项点不到（目标不唯一或不在 contact.job_option）发生在点“立即开聊”之前，一定没发出。
    # 原来抛普通单条错误，调用方分不清有没有点出去，记成回执不明，24 小时后变成“送达未确认”待办（8 条在猎聘里都找不到）。
    seen = []
    monkeypatch.setattr(lc, 'log', lambda _category, **kw: seen.append(kw))
    real = lc._click
    async def click(session, page_, path, chain, **kw):
        if chain[-1][0] == 'contact.job_option':raise ls._item('猎聘页面目标不唯一或不在（contact.job_option），未点击')
        return await real(session, page_, path, chain, **kw)
    monkeypatch.setattr(lc, '_click', click)
    with pytest.raises(lc.NotSubmitted) as e:await contact(page)
    assert (e.value.error_level, e.value.error_code, e.value.cause_code) == ('item', 'contact_not_submitted', 'read_timeout')
    assert not isinstance(e.value, ContactSetupMismatch) and page.sent is None and '立即开聊' not in page.clicked
    [diag] = [s for s in seen if s.get('step') == 'job_option_unresolved']
    assert diag == {'type': 'liepin_contact', 'step': 'job_option_unresolved', 'pick': 1, 'by': 'title', 'total': 2, 'options': 2, 'id': 0, 'title': 1, 'prefix': 0}
    assert any(s.get('step') == 'abandoned' for s in seen)


# 12-20 issue #46：猎聘账号有 10 个在招职位，开聊弹窗的“开聊职位”下拉是虚拟列表、首屏只渲染 7 项；HRVP/CHO 排第 8 位，原来只读首屏，永远对不上，
# 报 contact_setup_mismatch 并生成“职位可能不在招聘”的待办。现在滚动下拉读全所有选项，全部读完再按原规则（标识优先、职位名全等或前缀且唯一）选。
TEN = [{'id': str(83000000 + i), 'title': '示例职位%02d' % i} for i in range(10)]
HRVP = TEN[7]


async def test_bound_job_below_the_first_screen_is_found_by_scrolling_issue46_12_20():
    page = Page(jobs=TEN, greetings=[G_OTHER, G_BOUND], window=7)
    out = await contact(page, job=HRVP)
    assert out['click_completed'] and page.sent == (HRVP['title'], G_BOUND)
    assert '滚轮↓' in page.clicked and page.clicked.index('滚轮↓') < page.clicked.index(HRVP['title'])


async def test_bound_job_on_the_first_screen_still_checks_the_rest_for_a_twin_issue46_12_20():
    # 首屏里认出的职位要在整个下拉里唯一：下面还有一个同名的就不选、不发。
    jobs = [*TEN[:9], {'id': '89999999', 'title': TEN[2]['title']}]
    page = Page(jobs=jobs, window=7)
    with pytest.raises(ContactSetupMismatch) as e:await contact(page, job=TEN[2])
    assert e.value.kind == 'job' and page.sent is None and '立即开聊' not in page.clicked and '滚轮↓' in page.clicked


async def test_bound_job_absent_from_the_whole_list_is_a_setup_mismatch_issue46_12_20(monkeypatch):
    seen = []
    monkeypatch.setattr(lc, 'log', lambda _category, **kw: seen.append(kw))
    page = Page(jobs=TEN, window=7)
    with pytest.raises(ContactSetupMismatch) as e:await contact(page, job={'id': '81111111', 'title': '另一个职位'})
    assert e.value.kind == 'job' and page.sent is None and '立即开聊' not in page.clicked
    [diag] = [s for s in seen if s.get('step') == 'job_mismatch']
    assert diag['options'] == 10 and diag['complete'] is True and diag['scrolls'] >= 1


async def test_list_too_long_to_read_through_is_retried_not_a_setup_mismatch_issue46_12_20(monkeypatch):
    # 滚到上限还没读完就找不到：不是职位不在，不生成设置待办；按“没能完成选择”放下这一位，稍后再试。
    monkeypatch.setattr(lc, 'JOB_SCROLLS', 1)
    page = Page(jobs=TEN, window=4)
    with pytest.raises(lc.NotSubmitted) as e:await contact(page, job=TEN[9])
    assert not isinstance(e.value, ContactSetupMismatch) and page.sent is None and '立即开聊' not in page.clicked


async def test_short_list_is_not_scrolled_issue46_12_20():
    page = Page(greetings=[G_OTHER, G_BOUND])
    assert (await contact(page))['click_completed'] and not any(c.startswith('滚轮') for c in page.clicked)


# 12-22 issue #37（12-18 至 12-21 现场：38 条核对全部没对上，29 条卡在招呼语全等）：平台显示的首条消息与岗位原文不同。
# 文字不同时改看旁证：消息时间精确到分钟，且年龄、工作年限、学历至少一项两边都有、没有明显不同；文字全等的规则不变。
_SEEN = ['石家庄', '41岁', '本科', '工作19年']


def _known(pid, **extra):
    person = _record(pid, **{'status': 'sent', **extra});person['profile']['summary'] = '41岁 工作19年 本科 石家庄';return person


def test_different_greeting_matches_only_with_corroboration_issue37_12_22():
    case = _match_case(_known('p1'))
    out = lc.match_conversation(case, _conv(text='平台通用语', header_info=_SEEN), M_NOW)
    assert out['result'] == 'match' and out['message']['id'] == 'm-p1'
    result = lambda **kw: lc.match_conversation(case, _conv(**{'text': '平台通用语', 'header_info': _SEEN, **kw}), M_NOW)
    refused = lambda why: {'result': 'mismatch', 'checked': ['m-p1'], 'reason': why}
    # 头部还没加载出来：先按没法核对重试；本机没有可比的资料、时间只到日期：旁证不够。
    assert result(header_info=[]) == {'result': 'unreadable', 'reason': 'profile_unreadable'} == result(header_info=['石家庄'])
    assert lc.match_conversation(_match_case(_record('p1', status='sent')), _conv(text='平台通用语', header_info=_SEEN), M_NOW) == refused('greeting')
    # 等管理员代点的记录没有时间上限：仍要求文字全等。
    assert lc.match_conversation(_match_case(_known('p1', status='admin_pending')), _conv(text='平台通用语', header_info=_SEEN), M_NOW) == refused('greeting')
    assert lc.match_conversation(_match_case(_known('p1', at=M_NOW - 86400)), _conv(text='平台通用语', header_info=_SEEN, first_time='昨天'), M_NOW) == refused('greeting')
    # 其余条件照旧否决；没有文字的首条消息不算。
    assert result(receiver='李先生') == refused('surname') and result(job='别的职位') == refused('job') and result(direction='in') == refused('first_message')
    assert result(first_time='今天 13:50') == refused('time') and result(header_info=['30岁', '工作5年']) == refused('profile') and result(text='') == refused('greeting')
    assert result(first_time='') == {'result': 'unreadable', 'reason': 'time_unreadable'}
    # 文字全等时不要求旁证。
    assert result(text=M_GREETING, header_info=[])['result'] == 'match'


def test_different_greeting_stays_ambiguous_and_yields_to_an_exact_one_issue37_12_22():
    # 两条记录都靠旁证成立：分不清，不接手。
    assert lc.match_conversation(_match_case(_known('p1'), _known('p2')), _conv(text='平台通用语', header_info=_SEEN), M_NOW)['result'] == 'ambiguous'
    # 同一条会话还可能是另一条缺资料的记录：也分不清。
    assert lc.match_conversation(_match_case(_known('p1'), _record('p2', status='sent')), _conv(text='平台通用语', header_info=_SEEN), M_NOW)['result'] == 'ambiguous'
    # 有文字全等的记录时只看全等的，不因另一条只靠旁证成立的记录变成分不清（与原来的结果一样）。
    other = _known('p2');other['outbox'][0]['text'] = '备用招呼语'
    out = lc.match_conversation(_match_case(_known('p1'), other), _conv(header_info=_SEEN), M_NOW)
    assert out['result'] == 'match' and out['person']['id'] == 'p1'
    done = _known('p3', status='sent', receipt={'conversation': {'chat_id': 'z'}});done['outbox'][0]['text'] = '备用招呼语';done['conversation'] = {'chat_id': 'z'}
    assert lc.match_conversation(_match_case(_known('p1'), done), _conv(header_info=_SEEN), M_NOW)['result'] == 'match'
    # 这条会话已经为 p1 全等待定：只靠旁证成立的新记录不动它的待定。
    held = _match_case(_known('p1'), other, first_contact_matches={'m-p1': {'x1': {'binding': {'chat_id': 'x1'}}}})
    assert lc.match_conversation(held, _conv(header_info=_SEEN), M_NOW) == {'result': 'mismatch', 'checked': ['m-p2'], 'reason': 'greeting'}


def _refused_case(count=1, **extra):
    people = [];audit = [];checked = {}
    for i in range(count):
        chat = f'x{i}'
        people += [_known(f'p{i}', status='sent', at=M_NOW - 3600), {'id': 'liepin-chat:' + chat, 'profile': {'platform_label': '周先生'}, 'outbox': [], 'conversation': {'chat_id': chat}, 'conversation_origin': 'admin_manual'}]
        audit.append({'kind': 'first_contact_checked', 'details': {'chat_id': chat, 'result': 'mismatch', 'condition': 'greeting', 'message_ids': [f'm-p{i}']}});checked[chat] = [f'm-p{i}']
    return _match_case(*people, first_contact_checked=checked, audit=audit, **extra)


def test_refused_greetings_are_reopened_once_in_small_batches_issue37_12_22():
    case = _refused_case(lc.REOPEN_BATCH + 1);row = lambda c: {'chat_id': c, 'receiver': '周先生', 'initiated': True, 'time': '14:10'}
    flagged = lambda c: bool(lc.flag_rows(case, [row(c)], M_NOW)[0].get('pending_first_contact'))
    assert not flagged('x0')
    changed, chats = lc.reopen_unmatched(case, now=M_NOW)
    assert changed and chats == [f'x{i}' for i in range(lc.REOPEN_BATCH)] and flagged('x0') and not flagged(f'x{lc.REOPEN_BATCH}')
    stub = case['candidates']['liepin-chat:x0'];assert 'conversation' not in stub and 'conversation_origin' not in stub  # 误标的“管理员手动发起”一并撤销
    assert lc.reopen_unmatched(case, now=M_NOW) == (True, [f'x{lc.REOPEN_BATCH}'])
    case['first_contact_checked'] = {'x0': ['m-p0']}  # 重新核对仍没对上：不再重开
    assert lc.reopen_unmatched(case, now=M_NOW) == (False, []) and case['first_contact_checked'] == {'x0': ['m-p0']}


def test_reopening_leaves_old_settled_and_other_verdicts_alone_issue37_12_22():
    case = _refused_case(3)
    case['candidates']['p0']['outbox'][0]['claimed_at'] = M_NOW - 8 * 86400  # 超过 7 天
    case['candidates']['p1']['conversation'] = {'chat_id': 'elsewhere'}      # 已对上
    case['audit'][2]['details']['condition'] = 'time'                       # 别的条件
    before = {k: list(v) for k, v in case['first_contact_checked'].items()}
    assert lc.reopen_unmatched(case, now=M_NOW) == (True, []) and case['first_contact_checked'] == before
    assert all(case['candidates'][f'liepin-chat:x{i}']['conversation_origin'] == 'admin_manual' for i in range(3))
    # 有过往来的档案不撤销绑定；头部没读出来（job_unreadable）的同样重开。
    case = _refused_case(2);case['audit'][1]['details']['condition'] = 'job_unreadable';case['candidates'].pop('liepin-chat:x1')
    case['candidates']['liepin-chat:x0']['outbox'] = [{'id': 'm', 'status': 'sent'}]
    assert lc.reopen_unmatched(case, now=M_NOW) == (True, ['x1']) and case['first_contact_checked'] == {'x0': ['m-p0']}
