"""11-28 第四批 A：页面恢复顾问。

现场（11-28 诊断）：固定自愈只会刷新两次、重置标签页、点左侧“消息”，遇到没见过的弹窗、改版后的菜单位置就用尽，任务暂停，
Harness 看不到页面也帮不上。管理员 11-28 同意：把只含页面结构（不含任何候选人内容）的快照作为独立调用送给模型，
由它在程序给定的只读导航动作里选一步，程序核对后执行、复查；每次最多 3 步、每天最多 6 次。
"""
import json
import shutil
import subprocess
import time
from types import SimpleNamespace as NS

import pytest

from cloakup import page_advisor as pa
from cloakup import page_health as ph
from cloakup.access import PlatformRiskNotice

CHAT = 'https://www.zhipin.com/web/chat/index'
RECOMMEND = 'https://www.zhipin.com/web/chat/recommend'
CANDIDATE = ('张三丰', '李四的简历', '我想了解薪资', '13800138000', '王五', '负责质量体系')


class DB:
    def __init__(self):self.docs = {}
    def get(self, kind, ident):
        try:return json.loads(json.dumps(self.docs[(kind, ident)]))
        except KeyError:raise FileNotFoundError(ident) from None
    def put(self, kind, ident, doc):self.docs[(kind, ident)] = json.loads(json.dumps(doc))
    def list(self, kind):return [json.loads(json.dumps(v)) for (k, _), v in self.docs.items() if k == kind]


class FakeLLM:
    def __init__(self, *results, host='ark.cn-beijing.volces.com', error=None):
        self.client = NS(raw=NS(base_url='https://%s/api/v3' % host));self.model = 'fake'
        self.results = list(results);self.error = error;self.calls = []
    async def json(self, *, system, content, schema, effort='low', structured=True):
        self.calls.append(json.loads(content))
        if self.error:raise self.error
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]


def raw(nav=('消息', '推荐牛人', '职位管理'), dialogs=(), regions=(), path='/web/chat/index', title='BOSS直聘'):
    return {'path': path, 'title': title, 'nav': list(nav), 'dialogs': [dict(d) for d in dialogs], 'regions': list(regions)}


def dialog(title='提示', buttons=('我知道了',), danger=False, hit=True):
    return {'title': title, 'danger': danger, 'buttons': [{'name': b, 'x': 600 + 10 * i, 'y': 400, 'hit': hit} for i, b in enumerate(buttons)]}


def healthy():return {'healthy': True, 'reason': None, 'needs_admin': False, 'has_draft': False}
def stuck(reason='content_missing'):return {'healthy': False, 'reason': reason, 'needs_admin': False, 'has_draft': False}


class Session:
    def __init__(self, url=CHAT):
        self.page = NS(url=url, mouse=NS(click=self._click), go_back=self._back, is_closed=lambda: False)
        self.clicks = [];self.navs = [];self.acts = [];self.backs = 0
        self.job = {'id': 'run'};self.events = []
        self.manager = NS(db=DB(), model_client=lambda: None, event=lambda job, kind, msg: self.events.append(msg))
    async def _click(self, x, y):self.clicks.append((x, y))
    async def _back(self, **kw):self.backs += 1
    async def navigate(self, url):self.navs.append(url);self.page.url = url
    async def _act(self, kind, fn):self.acts.append(kind);await fn()


@pytest.fixture
def world(monkeypatch):
    """按调用次数给出页面检查结果；快照读取、菜单定位、模型都由测试注入。"""
    logged = [];reads = [];state = NS(checks=[], raws=[raw()], menu=[{'label': '消息', 'x': 40, 'y': 300, 'hit': True}], llm=FakeLLM({'action': 'give_up', 'reason': '看不出问题'}))
    async def no_sleep(*a):pass
    monkeypatch.setattr(ph.asyncio, 'sleep', no_sleep);monkeypatch.setattr(pa.asyncio, 'sleep', no_sleep)
    monkeypatch.setattr(ph, 'SETTLE_READS', 1)
    monkeypatch.setattr(pa, 'log', lambda category, **f: logged.append((category, f)))
    monkeypatch.setattr(ph, 'log', lambda category, **f: logged.append((category, f)))
    async def check(session, kind):
        s = state.checks.pop(0) if len(state.checks) > 1 else state.checks[0]
        if isinstance(s, Exception):raise s
        return dict(s)
    async def read(session):
        reads.append(1);return json.loads(json.dumps(state.raws.pop(0) if len(state.raws) > 1 else state.raws[0]))
    async def targets(session, kind, labels=None):return [dict(t, label=(labels or ['消息'])[0]) for t in state.menu]
    monkeypatch.setattr(ph, 'check', check);monkeypatch.setattr(pa, '_read', read);monkeypatch.setattr(ph, '_menu_targets', targets)
    model = pa._model
    monkeypatch.setattr(pa, '_model', lambda manager, llm: model(manager, llm or state.llm))
    state.logged = logged;state.reads = reads
    return state


# ---- 快照：只含结构，候选人内容整块排除 ----

FAKE_DOM = r'''
function one(e,s){let m;
 if(m=s.match(/^\[([\w-]+)(?:(\*?=)"([^"]*)")?\]$/)){const v=e.getAttribute(m[1]);if(v==null)return false;if(!m[2])return true;return m[2]==='='?v===m[3]:v.includes(m[3]);}
 if(m=s.match(/^\.([\w-]+)$/))return (e.getAttribute('class')||'').split(/\s+/).includes(m[1]);
 if(/^[a-z][a-z0-9]*$/.test(s))return e.tagName===s.toUpperCase();
 throw new Error('unsupported selector '+s);}
function desc(e){return e.children.flatMap(c=>[c,...desc(c)])}
function el(tag,attrs,text,children,rect){const e={tagName:tag.toUpperCase(),attrs:attrs||{},own:text||'',children:children||[],parentElement:null,rect:rect||[500,300,100,20]};
 e.children.forEach(c=>c.parentElement=e);e.getAttribute=n=>n in e.attrs?e.attrs[n]:null;
 Object.defineProperty(e,'innerText',{get(){return [e.own,...e.children.map(c=>c.innerText)].filter(Boolean).join('\n')}});
 e.getBoundingClientRect=()=>{const [x,y,w,h]=e.attrs.hidden?[0,0,0,0]:e.rect;return {x,y,width:w,height:h,right:x+w,bottom:y+h}};
 e.matches=sel=>sel.split(',').some(s=>one(e,s.trim()));
 e.closest=sel=>{let n=e;while(n){if(n.matches(sel))return n;n=n.parentElement}return null};
 e.contains=n=>{while(n){if(n===e)return true;n=n.parentElement}return false};
 e.querySelectorAll=sel=>desc(e).filter(d=>d.matches(sel));e.querySelector=sel=>e.querySelectorAll(sel)[0]||null;return e;}
const L=(t,y)=>el('li',{},t,[],[10,y,100,30]);
const body=el('body',{},'',[
 el('nav',{'aria-label':'主菜单'},'',[L('消息',100),L('推荐牛人',140),L('职位管理',180),L('张三',220)],[0,80,120,600]),
 el('div',{class:'header'},'',[el('a',{},'帮助',[],[900,10,40,20]),el('li',{},'孙七',[],[1100,10,60,20])],[0,0,1280,60]),
 el('div',{class:'chat-popup'},'',[el('div',{class:'popup-title'},'赵六'),el('button',{},'关闭')]),
 el('div',{role:'region','aria-label':'周八的会话'},''),
 el('div',{class:'user-list'},'',[el('li',{class:'geek-item','data-id':'1-0'},'张三丰',[],[10,300,100,40]),el('li',{},'',[el('span',{class:'geek-name'},'王五')],[10,350,100,40])],[0,300,120,200]),
 el('div',{class:'chat-conversation'},'',[el('div',{class:'chat-message-list'},'',[el('div',{class:'message-item'},'我想了解薪资',[el('a',{},'13800138000')])]),
  el('div',{role:'dialog'},'',[el('div',{class:'dialog-title'},'王五'),el('button',{},'关闭')])]),
 el('div',{role:'dialog'},'',[el('div',{class:'dialog-title'},'李四的简历'),el('div',{class:'resume-detail'},'负责质量体系'),el('button',{},'关闭')]),
 el('div',{class:'boss-dialog'},'',[el('div',{class:'dialog-title'},'提示'),el('div',{},'页面版本已更新'),el('button',{},'我知道了'),el('span',{class:'close-icon'},'')]),
 el('div',{class:'boss-dialog'},'',[el('div',{class:'dialog-title'},'备注'),el('textarea',{},'候选人张三丰'),el('button',{},'取消')]),
 el('div',{role:'main','aria-label':'沟通'},'',[el('input',{'aria-label':'搜索张三丰'},'')]),
 el('iframe',{src:'/web/frame/c-resume/?id=1'},'负责质量体系'),
]);
globalThis.window={innerWidth:1280};globalThis.location={pathname:'/web/chat/index'};
globalThis.document={body,title:'BOSS直聘',querySelectorAll:s=>body.querySelectorAll(s),elementFromPoint:()=>null};
console.log(JSON.stringify(EXPR));
'''


def test_snapshot_script_on_a_fake_page_keeps_only_structure():
    # 11-28 第四批 A：候选人区域、会话行、消息区、简历弹层、输入框和内嵌页整块排除，只留菜单名、弹窗标题与按钮名、区域标签。
    node = shutil.which('node')
    if not node:pytest.skip('node 不可用')
    run = subprocess.run([node, '-e', FAKE_DOM.replace('EXPR', pa.expression())], capture_output=True, text=True, timeout=20)
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout)
    text = json.dumps(out, ensure_ascii=False)
    assert all(c not in text for c in CANDIDATE), text
    assert out['path'] == '/web/chat/index' and out['title'] == 'BOSS直聘'
    assert out['nav'][:3] == ['消息', '推荐牛人', '职位管理']
    # 简历弹层、会话区里的弹窗、带输入框的弹窗整块不要；关闭图标记为 ×。
    assert [(d['title'], [b['name'] for b in d['buttons']], d['danger']) for d in out['dialogs']] == [('赵六', ['关闭'], False), ('提示', ['我知道了', '×'], False)]
    # 修正轮 1：送给模型的快照里每段文字都来自固定词表——新消息弹窗标题里的人名、顶部账号区与菜单里的人名、区域标签里的人名都不出现。
    snap = pa.clean(out)
    payload = json.dumps(snap, ensure_ascii=False)
    assert all(c not in payload for c in CANDIDATE + ('张三', '孙七', '赵六', '周八', '帮助', '主菜单')), payload
    assert snap['nav'] == ['消息', '推荐牛人', '职位管理'] and snap['other_nav'] == 3 and snap['path'] == '/web/chat/index' and snap['title'] == 'BOSS直聘'
    assert snap['dialogs'] == [{'index': 0, 'title': None, 'danger': False, 'buttons': ['关闭']}, {'index': 1, 'title': '提示', 'danger': False, 'buttons': ['我知道了', '×']}]
    assert {'role': 'navigation', 'label': None} in snap['regions'] and {'role': 'main', 'label': '沟通'} in snap['regions'] and {'role': 'region', 'label': None} in snap['regions']
    assert all(set(d) == {'index', 'title', 'danger', 'buttons'} for d in snap['dialogs'])  # 坐标只留本机


def test_header_account_area_and_notices_are_excluded_in_the_page_script():
    # 修正轮 1（纵深防护）：提示、通知、浮层、消息类节点和顶部账号区在页面脚本里就整块排除。
    for part in ('[class*="notice"]', '[class*="tip"]', '[class*="alert"]', '[class*="popover"]', '[class*="msg"]', '[class*="avatar"]', '[class*="account"]', '[class*="nickname"]'):
        assert part in pa.EXCLUDE


def test_clean_sends_only_fixed_vocabulary():
    # 修正轮 1（控制方裁定）：人名靠 redact 认不出（张三、与张三的沟通、李经理、新消息 张三），所以只送固定词表里的文字，其他送 null 或只计数。
    snap = pa.clean(raw(nav=['消息 12', '推荐牛人99+', '张三', '与张三的沟通', '李经理', '新消息 张三', '职位管理', '沟通'],
                        dialogs=[dialog(title='新消息 张三', buttons=('我知道了', '王女士', '立即回复', '确定')), dialog(title='温馨提示', buttons=('关闭',))],
                        regions=[{'role': 'main', 'label': '与张三的沟通'}, {'role': 'navigation', 'label': '消息'}, {'role': 'dialog张三', 'label': ''}],
                        path='/web/geek/12345/', title='张三的会话'))
    assert snap['nav'] == ['消息', '推荐牛人', '职位管理', '沟通'] and snap['other_nav'] == 4
    assert snap['dialogs'] == [{'index': 0, 'title': None, 'danger': False, 'buttons': ['我知道了', '确定']}, {'index': 1, 'title': '温馨提示', 'danger': False, 'buttons': ['关闭']}]
    assert snap['regions'] == [{'role': 'main', 'label': None}, {'role': 'navigation', 'label': '消息'}]
    assert snap['title'] is None and snap['path'] is None
    payload = json.dumps(snap, ensure_ascii=False)
    assert all(w not in payload for w in ('张三', '李经理', '王女士', '立即回复', '12345'))


def test_summary_lists_only_menu_names_and_dialog_titles():
    snap = pa.clean(raw(dialogs=[dialog(title='提示', buttons=('我知道了',))], regions=[{'role': 'main', 'label': '沟通'}]))
    assert pa.summary(snap) == '菜单：消息、推荐牛人、职位管理；弹窗：提示'
    assert pa.summary(pa.clean(raw(nav=[]))) == '菜单：无；弹窗：无'


# ---- 停止规则在顾问之前：登录、验证码、风险提示、草稿不快照、不调模型 ----

@pytest.mark.parametrize('state', [{'healthy': False, 'reason': 'login_required', 'needs_admin': True, 'has_draft': False},
                                   {'healthy': False, 'reason': 'verification_required', 'needs_admin': True, 'has_draft': False},
                                   {'healthy': False, 'reason': 'content_missing', 'needs_admin': False, 'has_draft': True}])
async def test_no_snapshot_or_model_call_when_admin_must_act(world, state):
    world.checks = [state];s = Session()
    result = await pa.run_advisor(s.manager, s, 'chat', cause='content_missing')
    assert world.reads == [] and world.llm.calls == [] and s.clicks == s.navs == []
    assert result['outcome'] == 'needs_admin' and result['state']['needs_admin'] and not result['healthy']
    assert s.manager.db.list('page_advisor') == []  # 没开始就不算一次顾问事故


async def test_risk_notice_stops_before_any_snapshot(world):
    world.checks = [PlatformRiskNotice('操作过于频繁')];s = Session()
    with pytest.raises(PlatformRiskNotice):await pa.run_advisor(s.manager, s, 'chat')
    assert world.reads == [] and world.llm.calls == []


async def test_without_database_or_model_the_advisor_is_skipped(world):
    s = Session();s.manager = NS(db=None)
    assert await pa.run_advisor(s.manager, s, 'chat') is None
    s.manager = NS(db=DB())
    assert await pa.run_advisor(s.manager, s, 'chat') is None and world.reads == []


# ---- 模型输出：不合格一律按放弃 ----

@pytest.mark.parametrize('llm', [FakeLLM({'action': 'click:发送', 'reason': '点发送'}), FakeLLM({'action': 'reload'}), FakeLLM({'action': 'nav:消息', 'reason': '联系 13800138000'}),
                                 FakeLLM(error=RuntimeError('boom')), FakeLLM({'action': 'reload', 'reason': '重载'}, host='api.example.com'), FakeLLM({'action': 'close_dialog:x', 'reason': '关'})])
async def test_invalid_model_output_is_treated_as_give_up(world, llm):
    s = Session()
    decision = await pa.advise(s.manager, s, pa.clean(raw()), [], kind='chat', cause='content_missing', llm=llm)
    assert decision['action'] == 'give_up' and decision['reason']


async def test_model_receives_only_the_structure_snapshot(world):
    s = Session();llm = FakeLLM({'action': 'nav:消息', 'reason': '从菜单进入沟通页'})
    snap = pa.clean(raw(dialogs=[dialog()]))
    decision = await pa.advise(s.manager, s, snap, [{'action': 'reload', 'result': 'content_missing'}], kind='chat', cause='content_missing', llm=llm)
    assert decision == {'action': 'nav:消息', 'reason': '从菜单进入沟通页'}
    sent = llm.calls[0]
    assert set(sent) == {'target', 'problem', 'page', 'history', 'menu'} and sent['page'] == snap and sent['menu'] == list(pa.NAV_ALLOWED)


# ---- 校验：元素必须在快照里且在允许名单内；危险弹窗不点 ----

@pytest.mark.parametrize('action,raws,why', [
    ('nav:推荐牛人', [raw(nav=['消息'])], 'not_in_snapshot'),
    ('nav:设置', [raw(nav=['消息', '设置'])], 'not_allowed'),
    ('close_dialog:1', [raw(dialogs=[dialog()])], 'not_in_snapshot'),
    ('close_dialog:0', [raw(dialogs=[dialog(buttons=('立即沟通',))])], 'no_close_button'),
    ('close_dialog:0', [raw(dialogs=[dialog(title='确认发送', buttons=('取消', '确定'), danger=True)])], 'dangerous_dialog'),
    ('close_dialog:0', [raw(dialogs=[dialog()]), raw(dialogs=[dialog(danger=True)])], 'changed_before_click'),
    ('close_dialog:0', [raw(dialogs=[dialog()]), raw(dialogs=[dialog(title='别的')])], 'changed_before_click'),
    ('close_dialog:0', [raw(dialogs=[dialog(hit=False)])], 'obscured'),
])
async def test_rejected_actions_never_click(world, action, raws, why):
    world.checks = [stuck()];world.raws = list(raws);world.llm = FakeLLM({'action': action, 'reason': '试一下'});s = Session()
    result = await pa.run_advisor(s.manager, s, 'chat', cause='content_missing')
    assert s.clicks == [] and s.navs == []
    assert result['outcome'] == 'rejected' and not result['healthy'] and result['steps'][-1]['why'] == why


async def test_menu_that_moved_before_the_click_is_not_clicked(world, monkeypatch):
    world.checks = [stuck()];world.llm = FakeLLM({'action': 'nav:消息', 'reason': '进沟通页'});s = Session()
    seen = iter([[{'x': 40, 'y': 300, 'hit': True}], [{'x': 40, 'y': 380, 'hit': True}]])
    async def targets(session, kind, labels=None):return [dict(t, label='消息') for t in next(seen)]
    monkeypatch.setattr(ph, '_menu_targets', targets)
    result = await pa.run_advisor(s.manager, s, 'chat')
    assert s.clicks == [] and result['outcome'] == 'rejected'


async def test_safe_dialog_is_closed_through_the_paced_action(world):
    world.checks = [stuck('loading_stuck'), healthy()];world.raws = [raw(dialogs=[dialog(buttons=('立即沟通', '我知道了'))])]
    world.llm = FakeLLM({'action': 'close_dialog:0', 'reason': '弹窗挡住页面'});s = Session()
    result = await pa.run_advisor(s.manager, s, 'chat', cause='loading_stuck')
    assert s.clicks == [(610, 400)] and s.acts == ['click'] and result['healthy'] and result['outcome'] == 'healed'


@pytest.mark.parametrize('action,navs,backs,acts', [('reload', [CHAT], 0, []), ('back', [], 1, ['navigate']), ('wait', [], 0, [])])
async def test_reload_back_and_wait_actions(world, action, navs, backs, acts):
    world.checks = [stuck(), healthy()];world.llm = FakeLLM({'action': action, 'reason': '试试'});s = Session()
    result = await pa.run_advisor(s.manager, s, 'chat')
    assert s.navs == navs and s.backs == backs and s.acts == acts and result['healthy'] and s.clicks == []


async def test_reload_off_boss_is_rejected(world):
    world.checks = [stuck()];world.llm = FakeLLM({'action': 'reload', 'reason': '重载'});s = Session(url='https://example.com/x')
    result = await pa.run_advisor(s.manager, s, 'chat')
    assert result['outcome'] == 'rejected' and s.navs == []


# ---- 上限：每次事故最多 3 步、每天最多 6 次（跨重启保留） ----

async def test_at_most_three_steps_per_incident(world):
    world.checks = [stuck()];world.llm = FakeLLM({'action': 'reload', 'reason': '再刷新一次'});s = Session()
    result = await pa.run_advisor(s.manager, s, 'chat')
    assert len(s.navs) == pa.MAX_STEPS == 3 and len(world.llm.calls) == 3 and result['outcome'] == 'exhausted' and not result['healthy']
    # 第 2、3 步把前面做过的动作与复查结果告诉模型
    assert world.llm.calls[2]['history'] == [{'action': 'reload', 'result': 'content_missing'}] * 2


async def test_at_most_six_incidents_per_day_persisted(world):
    world.checks = [stuck()];s = Session();db = s.manager.db
    for _ in range(pa.DAILY_INCIDENTS):
        assert (await pa.run_advisor(s.manager, s, 'chat'))['outcome'] == 'give_up'
    calls = len(world.llm.calls);reads = len(world.reads)
    # 新的执行器（例如服务重启后）读同一份记录
    s2 = Session();s2.manager.db = db
    result = await pa.run_advisor(s2.manager, s2, 'chat')
    assert result['outcome'] == 'daily_cap' and len(world.llm.calls) == calls and len(world.reads) == reads
    doc = db.get('page_advisor', 'boss');doc['day'] = '2000-01-01';db.put('page_advisor', 'boss', doc)
    assert (await pa.run_advisor(s2.manager, s2, 'chat'))['outcome'] == 'give_up'


# ---- 记录：每一步写日志，日志里没有候选人内容 ----

async def test_each_step_is_logged_without_candidate_text(world):
    world.checks = [stuck(), stuck(), healthy()]
    world.raws = [raw(nav=['消息', '王女士', '13800138000'], dialogs=[dialog(title='张先生')])]
    world.llm = FakeLLM({'action': 'reload', 'reason': '刷新'}, {'action': 'nav:消息', 'reason': '进沟通页'});s = Session()
    result = await pa.run_advisor(s.manager, s, 'chat')
    assert result['healthy']
    steps = [f for c, f in world.logged if c == 'state' and f.get('type') == 'page_advisor' and 'action' in f]
    assert [f['action'] for f in steps] == ['reload', 'nav:消息'] and all({'summary', 'valid', 'recheck'} <= set(f) for f in steps)
    text = json.dumps(world.logged, ensure_ascii=False) + json.dumps(world.llm.calls, ensure_ascii=False)
    assert all(c not in text for c in ('王女士', '13800138000', '张先生'))


# ---- 接在 page_health.heal 之后：恢复算自愈成功；用尽或放弃按原规则，待办附判断与快照摘要 ----

class Browser(Session):
    def __init__(self):
        super().__init__();self.reset = 0
        self.context = NS(pages=[self.page], new_page=self._new_page)
    async def _new_page(self):
        self.reset += 1;return NS(url='about:blank', is_closed=lambda: False, mouse=NS(click=self._click), go_back=self._back)


@pytest.fixture
def ladder(monkeypatch):
    """12-24 起页面空白只刷新 1 次；逐级自愈（刷新 2 次、重开标签页、菜单、顾问）只用于其他原因。这里关掉空白判断，沿用“加载中”的假页面测这套步骤。"""
    monkeypatch.setattr(ph, 'BLANK_REASONS', ())


async def test_heal_success_through_the_advisor(world, monkeypatch, ladder):
    b = Browser()
    async def items(session, kind, labels=None):return [] if labels is None else [{'label': labels[0], 'x': 40, 'y': 300, 'hit': True}]
    monkeypatch.setattr(ph, '_menu_targets', items)
    # 固定招数：初读、刷新 2 次、重置标签页、从菜单进入（另一页正常、菜单缺失）都不行；顾问先探查，点“消息”后正常。
    world.checks = [stuck(), stuck(), stuck(), stuck(), healthy(), stuck(), healthy()]
    world.llm = FakeLLM({'action': 'nav:消息', 'reason': '从左侧菜单进沟通页'})
    result = await ph.heal(b, 'chat')
    assert result['healthy'] and result['healed_by'] == 'advisor' and result['steps'][-1] == 'advisor'
    saved = b.manager.db.get('page_health', 'boss')
    assert saved['healthy'] and saved['step'] == 'healed'
    assert any('页面恢复顾问已让' in e for e in b.events)


async def test_heal_exhaustion_keeps_the_advisor_reason_for_the_todo(world, monkeypatch, tmp_path, ladder):
    from cloakup.attention import AttentionStore
    from cloakup.storage import Database
    b = Browser();b.manager.db = Database(tmp_path)
    async def items(session, kind, labels=None):return []
    monkeypatch.setattr(ph, '_menu_targets', items)
    world.checks = [stuck(), stuck(), stuck(), stuck(), healthy(), stuck()]
    world.raws = [raw(dialogs=[dialog(title='系统提示')])]
    world.llm = FakeLLM({'action': 'give_up', 'reason': '页面像是平台升级中'})
    result = await ph.heal(b, 'chat')
    assert result['exhausted'] and not result['healthy'] and result['advisor']['outcome'] == 'give_up'
    health = b.manager.db.get('page_health', 'boss')
    assert health['exhausted'] and health['advisor']['reason'] == '页面像是平台升级中' and health['advisor']['summary'] == '菜单：消息、推荐牛人、职位管理；弹窗：系统提示'
    todos = [t for t in AttentionStore(b.manager.db).reconcile([], []) if t['kind'] == 'browser_health' and t['status'] != 'resolved']
    assert len(todos) == 1 and '页面像是平台升级中' in todos[0]['detail'] and '弹窗：系统提示' in todos[0]['detail']
    assert any('页面恢复顾问未能恢复' in e for e in b.events)


async def test_heal_without_advisor_context_still_ends_exhausted(world, ladder):
    # 没有数据库或模型（旧调用方、环境检查前的测试会话）：顾问不介入，结果与原来一样。
    b = Browser();b.manager = NS(db=NS(put=lambda *a: None))
    world.checks = [stuck()]
    result = await ph.heal(b, 'chat')
    assert result['exhausted'] and 'advisor' not in result and world.reads == []


# ---- 发布与日报 ----

def test_advisor_prompt_file_is_in_the_wording_and_signature_lists():
    from cloakup.agent_workspace import WORDING_FILES, runtime_files
    assert 'page_advisor.py' in WORDING_FILES and 'page_advisor.py' in runtime_files()


def test_advisor_events_are_classified():
    from cloakup import daily_report as dr
    assert dr._classify({'message': '页面恢复顾问已让 BOSS 沟通页恢复正常（从左侧菜单进入「消息」）'}) == ('page_advisor', 'auto_recovered')
    assert dr._classify({'message': '页面恢复顾问未能恢复 BOSS 沟通页：页面像是平台升级中；按原规则处理'}) == ('page_advisor', 'stopped')
    assert 'page_advisor' in dr.CATEGORIES


def test_cap_constants():
    assert pa.MAX_STEPS == 3 and pa.DAILY_INCIDENTS == 6 and pa.TEXT_LIMIT == 20
    assert set(pa.NAV_ALLOWED) == {'消息', '沟通', '推荐牛人', '职位管理'}
    assert pa.CLOSE_BUTTONS == ('关闭', '取消', '我知道了', '×') and pa.DANGER == ('发送', '确认', '提交', '删除', '支付', '同意', '拒绝', '接受', '交换', '不合适')


# ---- 修正轮 1（11-28 审阅）----

@pytest.mark.parametrize('error', ['budget', 'takeover'])
async def test_budget_and_takeover_errors_are_not_swallowed(world, error, ladder):
    # 页面操作预算用完、任务被接管暂停是 SourcingError：照原样抛给调用方，不记成“执行出错”。
    from cloakup.account_execution import ActionBudgetExhausted
    from cloakup.sourcing import SourcingError
    world.checks = [stuck()];world.llm = FakeLLM({'action': 'reload', 'reason': '刷新'});s = Session()
    exc = ActionBudgetExhausted('hour', time.time() + 60) if error == 'budget' else SourcingError('任务已被管理员接管', error_level='page', error_code='page_changed')
    async def boom(url):raise exc
    s.navigate = boom
    with pytest.raises(SourcingError):await pa.run_advisor(s.manager, s, 'chat')
    # heal 也不把它吞成“顾问出错”
    async def advisor(*a, **kw):raise exc
    async def items(session, kind, labels=None):return []
    world.checks = [stuck()];b = Browser()
    from unittest import mock
    with mock.patch.object(pa, 'run_advisor', advisor), mock.patch.object(ph, '_menu_targets', items):
        with pytest.raises(SourcingError):await ph.heal(b, 'chat', force=True)


async def test_daily_cap_keeps_the_last_real_judgement(world):
    world.checks = [stuck()];world.raws = [raw(dialogs=[dialog(title='提示')])];s = Session();db = s.manager.db
    world.llm = FakeLLM({'action': 'give_up', 'reason': '页面像是平台升级中'})
    for _ in range(pa.DAILY_INCIDENTS):await pa.run_advisor(s.manager, s, 'chat')
    world.llm = FakeLLM({'action': 'give_up', 'reason': '不该被调用'})
    result = await pa.run_advisor(s.manager, s, 'chat')
    assert result['outcome'] == 'daily_cap' and not result['counted'] and world.llm.calls == []
    assert result['reason'] == '页面像是平台升级中' and result['summary'] == '菜单：消息、推荐牛人、职位管理；弹窗：提示'
    assert db.get('page_advisor', 'boss')['last']['reason'] == '页面像是平台升级中'
    note = pa.note({'advisor': {'outcome': 'daily_cap', 'reason': result['reason'], 'summary': result['summary']}})
    assert '次数已用完' in note and '页面像是平台升级中' in note


async def test_one_advisor_incident_per_pause(world):
    # 暂停期间约每 10 分钟自愈一次：同一次暂停只请一次顾问，不把每天 6 次用光，也不覆盖上一次判断。
    world.checks = [stuck()];s = Session()
    first = await pa.run_advisor(s.manager, s, 'chat', incident_key='pause:100')
    again = await pa.run_advisor(s.manager, s, 'chat', incident_key='pause:100')
    other = await pa.run_advisor(s.manager, s, 'chat', incident_key='pause:200')
    assert first['outcome'] == 'give_up' and again['outcome'] == 'incident_cap' and not again['counted'] and other['outcome'] == 'give_up'
    assert len(world.llm.calls) == 2 and s.manager.db.get('page_advisor', 'boss')['incidents'] == 2 and again['reason'] == first['reason']


async def test_paused_task_heal_passes_the_pause_as_advisor_key():
    import inspect
    from cloakup import autopilot
    assert "advisor_key='pause:'+str(paused_at)" in inspect.getsource(autopilot.heal_paused_tasks)


async def test_environment_check_never_calls_the_advisor(world, monkeypatch):
    seen = []
    async def heal(session, kind, *, force=False, advisor=True, advisor_key=None):
        seen.append(advisor);session.page.url = ph.PAGES[kind][0];return healthy()
    monkeypatch.setattr(ph, 'heal', heal)
    s = Session()
    await ph.check_pages(s)
    assert seen == [False, False]


async def test_environment_check_heal_with_advisor_off_ends_exhausted_without_snapshot(world):
    b = Browser();world.checks = [stuck()]
    result = await ph.heal(b, 'chat', force=True, advisor=False)
    assert result['exhausted'] and world.reads == [] and world.llm.calls == [] and 'advisor' not in result


async def test_already_healthy_at_the_first_probe_is_not_reported_as_advisor_recovery(world, monkeypatch, ladder):
    b = Browser()
    async def items(session, kind, labels=None):return []
    monkeypatch.setattr(ph, '_menu_targets', items)
    world.checks = [stuck(), stuck(), stuck(), stuck(), healthy(), healthy()]
    result = await ph.heal(b, 'chat')
    assert result['healthy'] and result['healed_by'] == 'recheck' and 'advisor' not in result['steps']
    assert not any('页面恢复顾问' in e for e in b.events) and world.llm.calls == [] and b.manager.db.list('page_advisor') == []


# ---- 第四批 Task 3：读取类定位替换提议（只送 DOM 骨架，不含任何文字与属性值）----

SKELETON_DOM = FAKE_DOM.replace("throw new Error('unsupported selector '+s);}", "if(s==='input[type=\"password\"]')return e.tagName==='INPUT'&&e.attrs.type==='password';throw new Error('unsupported selector '+s);}").replace("e.querySelector=sel=>e.querySelectorAll(sel)[0]||null;return e;}",
    "e.querySelector=sel=>e.querySelectorAll(sel)[0]||null;e.classList=(e.attrs.class||'').split(/\\s+/).filter(Boolean);"
    "e.attributes=Object.keys(e.attrs).map(name=>({name,value:e.attrs[name]}));return e;}").replace(
    "el('iframe',{src:'/web/frame/c-resume/?id=1'},'负责质量体系'),",
    "el('iframe',{src:'/web/frame/c-resume/?id=1'},'负责质量体系'),el('ul',{class:'job-list-v3','data-total':'13800138000'},'',[el('li',{class:'job-card x13800138000','data-jid':'张三丰','title':'李四的简历'},'负责质量体系',[el('span',{class:'job-title'},'我想了解薪资')])]),")


def _skeleton(name):
    node = shutil.which('node')
    if not node:pytest.skip('node 不可用')
    run = subprocess.run([node, '-e', SKELETON_DOM.replace('EXPR', pa.skeleton_expression(name))], capture_output=True, text=True, timeout=20)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def _walk(node):
    yield node
    for kid in node.get('k') or []:yield from _walk(kid)


def test_selector_skeleton_carries_structure_only():
    # 11-28 第四批 Task 3：骨架只有标签名、类名、角色、data-* 属性名和子元素个数；没有文字、没有属性值（含 data-* 的值、title、aria-label、src）。
    out = _skeleton('chat.filter')
    text = json.dumps(out, ensure_ascii=False)
    assert all(c not in text for c in CANDIDATE + ('张三', '孙七', '赵六', '周八', '帮助', '主菜单', '沟通', '提示', '备注', '关闭', '/web/frame')), text
    nodes = list(_walk(out))
    assert all(set(n) <= {'t', 'c', 'r', 'd', 'n', 'k', 'm', 'x'} for n in nodes)
    card = next(n for n in nodes if n.get('c') == ['job-card'])  # 含长数字串的类名丢弃
    assert card['d'] == ['data-jid'] and card['n'] == 1 and card['k'] == [{'t': 'span', 'c': ['job-title'], 'n': 0}]
    # 候选人区域、会话行、消息区、简历、输入框、内嵌页、顶部账号区只留外框（x=1），不展开
    for cls in ('geek-name', 'chat-conversation'):
        box = next(n for n in nodes if cls in (n.get('c') or []))
        assert box.get('x') == 1 and 'k' not in box
    row = next(n for n in nodes if n.get('d') == ['data-id'])  # 11-28 四批终审：会话行自己的类名也不送（只留登记写法里出现的）
    assert row.get('x') == 1 and 'k' not in row and 'c' not in row
    assert all(n.get('x') == 1 for n in nodes if n['t'] in ('iframe', 'textarea', 'input'))
    assert pa.clean_skeleton(out) == out


def test_row_locator_skeleton_may_show_list_item_structure_but_never_text():
    # 推荐卡片、职位行这类“行”定位：可以看到列表项的结构（仍然没有文字），消息区、简历与输入框仍整块排除。
    out = _skeleton('jobs.row')
    nodes = list(_walk(out))
    rows = next(n for n in nodes if 'user-list' in (n.get('c') or []))
    assert 'x' not in rows and 'c' not in rows['k'][0] and rows['k'][0]['d'] == ['data-id']  # 11-28 四批终审：行自身的类名不在 jobs.row 登记写法里，不送
    # 消息区整块排除
    assert next(n for n in nodes if 'chat-conversation' in (n.get('c') or []))['k'][0].get('x') == 1
    assert all(c not in json.dumps(out, ensure_ascii=False) for c in CANDIDATE + ('1-0',))
    assert 'recommend.card' in pa.ROW_LOCATORS and 'chat.filter' not in pa.ROW_LOCATORS


def test_clean_skeleton_drops_anything_but_structure():
    raw = {'t': 'body', 'n': 2, 'text': '张三丰', 'k': [
        {'t': 'div', 'c': ['ok-class', '张三丰', 'id-13800138000', 'a b'], 'r': 'list', 'd': ['data-id', 'title', 'data-张'], 'n': 1, 'value': '13800138000', 'k': ['张三丰']},
        {'t': 'DIV<script>', 'r': '我想了解薪资', 'n': -3, 'm': 4}, '李四']}
    out = pa.clean_skeleton(raw, keep=('ok-class',))  # 带 data-id 的是行：自身类名只留登记写法里有的（11-28 四批终审）
    assert out == {'t': 'body', 'n': 2, 'k': [{'t': 'div', 'c': ['ok-class'], 'r': 'list', 'd': ['data-id'], 'n': 1}, {'t': 'x', 'n': 0, 'm': 4}]}
    big = {'t': 'body', 'n': 1, 'k': [{'t': 'li', 'n': 0}] * 60}
    assert len(pa.clean_skeleton(big, budget=10)['k']) == 9


async def test_proposal_goes_only_through_the_approved_gateway_and_is_validated():
    from cloakup import boss_selectors as bs
    skeleton = {'t': 'body', 'n': 0}
    async def read(expr):
        assert 'selector_skeleton' in expr;return skeleton
    good = FakeLLM({'selector': 'ul.job-list-v3 > li.job-card'})
    assert await pa.propose_selector(NS(), read, 'jobs', 'jobs.row', llm=good) == 'ul.job-list-v3 > li.job-card'
    sent = good.calls[0]
    assert sent == {'page': 'jobs', 'locator': {'name': 'jobs.row', 'purpose': '职位管理列表行', 'old': bs.selector('jobs.row'), 'invariants': {'min': 1, 'children': ['.job-name']}}, 'skeleton': skeleton}
    elsewhere = FakeLLM({'selector': '.x'}, host='api.example.com')
    assert await pa.propose_selector(NS(), read, 'jobs', 'jobs.row', llm=elsewhere) is None and elsewhere.calls == []
    for answer in ({'selector': "li:has-text('张三')"}, {'selector': ''}, {'selector': bs.selector('jobs.row')}, {'selector': '.a', 'extra': 1}, {'css': '.a'}):
        assert await pa.propose_selector(NS(), read, 'jobs', 'jobs.row', llm=FakeLLM(answer)) is None, answer
    assert await pa.propose_selector(NS(), read, 'jobs', 'jobs.row', llm=FakeLLM({}, error=TimeoutError())) is None
    async def blocked(expr):return None  # 掉登录、平台验证：骨架不读，不调模型
    llm = FakeLLM({'selector': '.a'})
    assert await pa.propose_selector(NS(), blocked, 'jobs', 'jobs.row', llm=llm) is None and llm.calls == []
    async def guard(expr):raise AssertionError('发送类不读骨架')
    for name in ('chat.editor', 'chat.row', 'recommend.card_name'):
        assert await pa.propose_selector(NS(), guard, 'chat', name, llm=llm) is None and llm.calls == []


def test_skeleton_script_is_read_only():
    for word in ('click(', 'scrollTop=', 'scrollIntoView', 'dispatchEvent', 'focus(', '.value=', 'innerHTML', 'textContent', 'getAttribute(a', 'outerHTML', 'nodeValue'):
        assert word not in pa.SKELETON_JS, word
    # 只读 role 一个属性的值（且只收固定格式的角色词）；其他属性只取名字
    assert pa.SKELETON_JS.count('getAttribute(') == 1 and "getAttribute('role')" in pa.SKELETON_JS



def test_skeleton_hides_classes_that_may_encode_candidate_attributes():
    # 修正轮 1：类名里可能带候选人属性（性别、年龄、在线、活跃、会员等级图标）：行／卡片以下只留标签与子元素个数，所有层级再丢这类类名。
    dom = SKELETON_DOM.replace("el('ul',{class:'job-list-v3'",
        "el('div',{class:'candidate-card-wrap gender-tag vip-box'},'',[el('div',{class:'card-inner','data-geekid':'g1'},'张三丰',[el('span',{class:'icon-woman'},''),el('span',{class:'age-25 name'},'25岁'),el('i',{class:'online active-dot','data-x':'1'},'')])]),el('ul',{class:'job-list-v3'")
    node = shutil.which('node')
    if not node:pytest.skip('node 不可用')
    for name in ('recommend.card', 'chat.filter'):
        run = subprocess.run([node, '-e', dom.replace('EXPR', pa.skeleton_expression(name))], capture_output=True, text=True, timeout=20)
        assert run.returncode == 0, run.stderr
        out = pa.clean_skeleton(json.loads(run.stdout))
        text = json.dumps(out, ensure_ascii=False)
        for word in ('icon-woman', 'age-25', 'online', 'active-dot', 'gender-tag', 'vip-box', 'data-x', '张三丰', 'g1'):
            assert word not in text, (name, word, text)
    run = subprocess.run([node, '-e', dom.replace('EXPR', pa.skeleton_expression('recommend.card'))], capture_output=True, text=True, timeout=20)
    out = pa.clean_skeleton(json.loads(run.stdout), keep=pa.row_classes('recommend.card'))
    wrap = next(n for n in _walk(out) if 'candidate-card-wrap' in (n.get('c') or []))
    card = wrap['k'][0]
    assert card['c'] == ['card-inner'] and card['d'] == ['data-geekid'] and card['n'] == 3
    assert all(set(k) <= {'t', 'n', 'k', 'm'} for k in _walk({'k': card['k']}) if k is not None and 't' in k)  # 卡片以下只有标签与个数


def test_clean_skeleton_also_drops_attribute_like_classes_and_collapses_below_rows():
    raw = {'t': 'li', 'c': ['row', 'is-male', 'Level3'], 'd': ['data-geekid'], 'n': 1, 'k': [{'t': 'span', 'c': ['tag'], 'r': 'img', 'd': ['data-v'], 'n': 0}]}
    assert pa.clean_skeleton(raw, keep=('row', 'is-male', 'Level3')) == {'t': 'li', 'c': ['row'], 'd': ['data-geekid'], 'n': 1, 'k': [{'t': 'span', 'n': 0}]}
    assert pa.clean_skeleton(raw) == {'t': 'li', 'd': ['data-geekid'], 'n': 1, 'k': [{'t': 'span', 'n': 0}]}  # 11-28 四批终审：没给登记写法里的类名时行自身类名全丢


# ---- 11-28 四批终审 ----

def test_banned_class_matches_whole_tokens_only():
    # 11-28 四批终审：按整段词匹配，筛选栏、分页、图片、管理按钮这类普通类名不再被误丢；带性别、年龄、在线、等级的类名仍丢。
    for keep in ('chat-message-filter-left', 'pager', 'image', 'manage-btn', 'chat-message-list', 'stage', 'levels-wrap', 'mansion'):
        assert not pa.BANNED.search(keep), keep
    for drop in ('icon-woman', 'age-25', 'online', 'is-male', 'gender', 'vip3', 'Level3', 'active-dot', 'tag_female', 'boy', 'girl-icon', 'sex'):
        assert pa.BANNED.search(drop), drop
    node = shutil.which('node')
    if not node:pytest.skip('node 不可用')
    js = 'const B=new RegExp(%s,"i");console.log(JSON.stringify(%s.map(c=>B.test(c))))' % (json.dumps(pa.BANNED_CLASS), json.dumps(['manage-btn', 'pager', 'icon-woman', 'age-25']))
    assert json.loads(subprocess.run([node, '-e', js], capture_output=True, text=True, timeout=20).stdout) == [False, False, True, True]


def test_row_element_keeps_only_classes_from_the_registry_selector():
    # 11-28 四批终审：行／卡片元素自身的装饰类名（如“热门”“新”标签样式）也可能带候选人属性：只留被替换的登记写法里出现的类名。
    dom = SKELETON_DOM.replace("el('ul',{class:'job-list-v3'",
        "el('div',{class:'candidate-card-wrap'},'',[el('div',{class:'card-inner hot-geek fresh-graduate','data-geekid':'g1'},'张三丰',[])]),el('ul',{class:'job-list-v3'")
    node = shutil.which('node')
    if not node:pytest.skip('node 不可用')
    def run(name):
        out = subprocess.run([node, '-e', dom.replace('EXPR', pa.skeleton_expression(name))], capture_output=True, text=True, timeout=20)
        assert out.returncode == 0, out.stderr
        return json.loads(out.stdout)
    card = next(n for n in _walk(run('recommend.card')) if n.get('d') == ['data-geekid'])
    assert card['c'] == ['card-inner']
    card = next(n for n in _walk(run('jobs.row')) if n.get('d') == ['data-geekid'])
    assert 'c' not in card
    assert pa.row_classes('recommend.card') == ['candidate-card-wrap', 'card-inner'] and pa.row_classes('jobs.row') == ['job-list-content', 'job-item-container']


async def test_proposal_sends_row_classes_only_from_the_registry_selector():
    skeleton = {'t': 'div', 'c': ['candidate-card-wrap'], 'n': 1, 'k': [{'t': 'div', 'c': ['card-inner', 'hot-geek'], 'd': ['data-geekid'], 'n': 0}]}
    async def read(expr):return skeleton
    llm = FakeLLM({'selector': '.wrap .card[data-geekid]'})
    await pa.propose_selector(NS(), read, 'recommend', 'recommend.card', llm=llm)
    assert llm.calls[0]['skeleton']['k'][0]['c'] == ['card-inner']


@pytest.mark.parametrize('button', ['同意', '拒绝', '接受', '交换', '不合适'])
def test_dialog_with_a_reply_button_is_never_closed(button):
    # 11-28 四批终审：同意／拒绝／接受交换、标记不合适都会改候选人一方能看到的状态，这种弹窗不关。
    r = raw(dialogs=[dialog(buttons=(button, '取消'))])
    assert pa.validate('close_dialog:0', pa.clean(r), r, CHAT) == 'dangerous_dialog'


async def test_risk_notice_right_before_the_dialog_click_stops_without_clicking(world):
    # 11-28 四批终审：关弹窗点击前再查一次平台风险提示（风险提示即停），出现就不点。
    world.checks = [stuck('loading_stuck'), PlatformRiskNotice('账号存在异常')];world.raws = [raw(dialogs=[dialog()])]
    world.llm = FakeLLM({'action': 'close_dialog:0', 'reason': '弹窗挡住页面'});s = Session()
    with pytest.raises(PlatformRiskNotice):await pa.run_advisor(s.manager, s, 'chat', cause='loading_stuck')
    assert s.clicks == []
