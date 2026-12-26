"""猎聘简历详情页的开聊页面动作（12-02 猎聘第 3b 批 Task 4，设计 4.1 第 3–10 步）。接口与 boss_recommend.BossRecommendContact 在 autopilot.first_contact 里用到的一致：
prepare → configure → candidate → contact_once。运行到线上会给真人发出一条消息，所以每一步都先读后点、点之前当场再核对一次。

步骤（contact_once）：详情页开聊按钮恰好一个、文字全等于 START 才点 → 等标题为 DIALOG_TITLE 的开聊弹窗 → 打开“开聊职位”下拉，只选岗位绑定的那个职位
（选项带绑定的职位标识时按标识；不带时按职位名全等且唯一）→ 打招呼语单选里只选原文与岗位记录全等且唯一的一条（弹窗默认选中第一条，不可信）→
重读弹窗复核两样都对（职位的规则见下）→ 点底部文字全等于 SUBMIT 的按钮（点击前当场再复核一次）→ 有上限地等推荐窗（标题以 RECOMMEND_TITLE_HEAD 开头、后面隔着称呼带 RECOMMEND_TITLE_PART），出现就只点它右上角的 × →
读开聊按钮是否变成 CONTINUE（回执第一步；不点它，点了会打开右侧“我的沟通”面板）。
选完之后显示的职位只在两种情况下算对：(a) 显示的值带着绑定的职位标识；(b) 这一次是在这个弹窗的下拉里选的，并且下拉里职位名与绑定全等的恰好只有选中的那一项
（职位名在这个弹窗里唯一，显示的职位名全等就够了）。其他组合——没经过下拉只凭职位名、按标识从几个同名职位里选而显示的值不带标识——一律关弹窗、抛 verify，不发。
对不上就不发：职位找不到或不唯一、打招呼语找不到全等且唯一的一条、复核不一致，都是先点开聊弹窗的 × 再抛 ContactSetupMismatch（发生在点 SUBMIT 之前，没有发出）。
点开聊按钮后没出现弹窗却像是已发出（已发送提示、按钮变了、推荐窗出来了）：页面行为与设计不符，抛页面级 contact_dialog_missing，什么都不再点。

永不点击：推荐窗的“免费开聊”（群发）、全选与各勾选框、“七天内不再提示”，开聊弹窗的“修改打招呼语”，下拉末尾的“去发职位”，文字为 CONTINUE 的按钮，
以及详情页其余按钮（resume.actions）。把关有三道：登记表里 forbidden 的 contact.* 条目（CONTACT_FORBIDDEN）、CONTACT_NEVER_CLICK_WORDS、
开聊按钮与打招呼语单选的文字全等；关闭 × 之前先按标题认出是哪一种弹窗，认不得的弹窗本模块不关（照旧按页面级问题停下），风险提示照旧即停。
所有点击经 liepin_search._click（session._act 计入猎聘页面操作预算、遮挡检查）；本模块不直接点击、输入、按键，页面脚本只读。
预算在点开聊按钮或点 SUBMIT 时用完：ActionBudgetExhausted 原样抛出（一定没发出）；在关推荐窗时用完：返回 recommend_closed=False，留给下次的 dismiss_leftovers。
弹窗与推荐窗的定位合成自 11-28 视频，待核实（没有采到真实 DOM）；认不出时的结果都是不发。日志只记步骤和结论，不记页面文字（推荐窗标题里有候选人称呼）。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import liepin_chat, liepin_greetings, liepin_jobs, liepin_readonly, pacing
from .account_execution import ActionBudgetExhausted
from .account_handover import handed_over
from .liepin_search import RESUME_PATH, WAIT_READS, _click, _escape, _item, _on, _pause, _read, _res_id, _until, _wheel_over
from .liepin_selectors import (CONTACT_CONTINUE, CONTACT_DIALOG_TITLE, CONTACT_FORBIDDEN, CONTACT_NEVER_CLICK_WORDS, CONTACT_RECOMMEND_TITLE_HEAD, CONTACT_RECOMMEND_TITLE_PART, CONTACT_SENT_TOAST,
                               CONTACT_START, CONTACT_SUBMIT, REGISTRY, inject)
from .logbook import log
from .sourcing import SourcingError

DIALOG_TITLE = CONTACT_DIALOG_TITLE
RECOMMEND_TITLE_PART = CONTACT_RECOMMEND_TITLE_PART
RECOMMEND_TITLE_HEAD = CONTACT_RECOMMEND_TITLE_HEAD
START, CONTINUE, SUBMIT = CONTACT_START, CONTACT_CONTINUE, CONTACT_SUBMIT
# 本模块认得、可以只点 × 关掉的两种弹窗。
KNOWN = ('contact', 'recommend')
# 没有 antd 标题元素时，取弹窗里第一段不超过这么多字的文字当标题。
TITLE_MAX = 40
OPTION_READS = 4
# 12-20 issue #46：“开聊职位”下拉是虚拟列表，首屏只渲染约 7 项。往下滚最多这么多次把选项读全（每次约 3–5 项），读全了再选；滚到上限还没读完就不选、稍后再试。
JOB_SCROLLS = 12
JOB_WHEEL = (160, .25, 110, 240)  # 每次滚轮的像素：lognormal 的中位数、sigma、上下限
CLICKABLE = frozenset(name for name, entry in REGISTRY.items() if entry.get('click') and name.startswith('contact.'))
# (可点的登记名, 禁区, 不点的用词)：给 liepin_search._click 的 rules。
RULES = (CLICKABLE, CONTACT_FORBIDDEN, CONTACT_NEVER_CLICK_WORDS)
# 打招呼语是管理员写的原文，里面可以有任何词：按文字全等点（expect_text），不再按用词拦。
GREETING_RULES = (frozenset({'contact.greeting'}), CONTACT_FORBIDDEN, ())
# 开聊弹窗底部的按钮与“弹窗里 × 以外的按钮”（contact.free_chat）在同一位置：放行它要同时满足弹窗标题是 DIALOG_TITLE（点击前当场复核）、文字全等于 SUBMIT；其余禁区照旧。
SUBMIT_RULES = (frozenset({'contact.submit'}), ','.join(e['selector'] for n, e in REGISTRY.items() if e.get('forbidden') and n.startswith('contact.') and n != 'contact.free_chat'), CONTACT_NEVER_CLICK_WORDS)
DIALOG_MISSING = '点' + START + '后没有出现选择职位的窗口，消息可能已直接发出；已停止首聊，请人工查看'
MISMATCH_TEXT = {'job': '猎聘开聊弹窗里找不到岗位绑定的职位（或不唯一）', 'greeting': '猎聘上的打招呼语与岗位记录不一致（找不到全等且唯一的一条，弹窗里也没有恰好一条选中、可以直接用的打招呼语）', 'verify': '猎聘开聊弹窗里选好后复核不一致'}
# 12-02 第 3b 批 Task 5（设计 4.3）：首聊先人工一次。开关为 False（上线时的状态）时系统不点任何按钮：autopilot.first_contact 在 Harness 决定联系后只记一条
# admin_pending 的首聊记录（不占发送、不授权），attention.reconcile 生成待办请管理员亲手打一次招呼。维护方核对页面无误后把开关改为 True（代码改动，走重建与验收）。
# 12-03 管理员：转自动（开聊弹窗的打招呼语、开聊按钮已按 12-02 采到的真实页面改好；职位下拉选项和推荐窗仍是合成写法，对不上时停下不发）。
LIEPIN_FIRST_CONTACT_AUTO = True
# 12-02 Task 8 修正轮 1：人工阶段的第二道闸。适配放开首聊（outreach_enabled）后，开关关着时既建不出开聊对象（liepin_search._contact），
# contact_once 也在第一句拒绝；都在调用时读上面的开关。
MANUAL_PHASE = '猎聘首聊仍在人工阶段，系统没有点击任何按钮'
# 管理员这么多天没处理：待办关闭、记录作废（expired），这位不再联系。
ADMIN_PENDING_DAYS = 7
# 人工阶段每天最多交给管理员几条（只能调小）；一次只交一条，前一条管理员代点并被系统对上（或作废）后才交下一条。
# 12-03 管理员：猎聘不能只盯一个人，1 → 5（与第 1 级每天首聊数相同）。
MANUAL_DAILY = 5
# 自动阶段一次开聊最多的页面点击数（开聊按钮、打开下拉、选职位、选打招呼语、立即开聊、关推荐窗）：占位前本小时和今天都要剩这么多，免得点到一半被预算拦下。只能调大。
ACTION_NEED = 6


class AlreadyContacted(SourcingError):
    """这一位在猎聘上已经沟通过（详情页按钮已是 CONTINUE）：不点，放下这一位。单条问题。"""
    def __init__(self):
        super().__init__('这一位在猎聘上已沟通过，未点击任何按钮', error_level='item', error_code='already_contacted')


class ContactSetupMismatch(SourcingError):
    """开聊弹窗里的职位或打招呼语与岗位记录对不上（kind：job／greeting／verify）。都发生在点 SUBMIT 之前：没有发出，开聊弹窗已点 × 关掉（关不掉会记日志，下次 dismiss_leftovers 再关）。单条问题。"""
    def __init__(self, kind):
        super().__init__(MISMATCH_TEXT[kind] + '；没有发出消息，已关闭弹窗', error_level='item', error_code='contact_setup_mismatch')
        self.kind = kind


class NotSubmitted(SourcingError):
    """12-20 issue #42：点 SUBMIT 之前出了单条问题（弹窗里的目标不唯一或不在、读取超时等，不是设置对不上）：一定没发出，开聊弹窗已点 × 关掉。
    原来照原样抛普通单条错误，调用方分不清有没有点出去，记成回执不明。cause_code 是原错误的 error_code。单条问题。"""
    def __init__(self, cause):
        super().__init__('开聊弹窗里没能完成选择（' + str(cause)[:80] + '）；未点“立即开聊”，没有发出消息', error_level='item', error_code='contact_not_submitted')
        self.cause_code = getattr(cause, 'error_code', None) or type(cause).__name__


def _norm(value):
    """文字比较前的规整：去掉空白与不可见字符（与页面脚本里的 norm 相同）。"""
    return liepin_chat._HIDDEN.sub('', str(value or ''))


def _call(js, *args):
    return '(' + js + ')(' + ','.join(json.dumps(a, ensure_ascii=False) for a in args) + ')'


_BASE_JS = inject(r'''const norm=s=>String(s||'').replace(/[\s​-‏⁠-⁤﻿­]/g,'');const vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const DLG='@@areas.dialogs@@',T=__TITLE__,PART=__PART__,HEAD=__HEAD__;
 const top=()=>Array.from(document.querySelectorAll(DLG)).map((e,i)=>[e,i]).filter(([e])=>{if(!vis(e))return false;const up=e.parentElement&&e.parentElement.closest(DLG);return !(up&&vis(up))});
 const titleOf=e=>{const h=Array.from(e.querySelectorAll('@@contact.title@@')).filter(vis).map(x=>norm(x.innerText)).find(Boolean);if(h)return h;
  for(const x of Array.from(e.querySelectorAll('*'))){if(!vis(x)||x.closest('@@contact.close@@'))continue;const s=norm(x.innerText);if(s&&s.length<=__MAX__)return s}return ''};
 const kindOf=e=>{const t=titleOf(e);return t===T?'contact':(t.startsWith(HEAD)&&t.indexOf(PART,HEAD.length+1)>0?'recommend':'other')};''').replace('__TITLE__', json.dumps(DIALOG_TITLE, ensure_ascii=False)).replace(
    '__PART__', json.dumps(RECOMMEND_TITLE_PART, ensure_ascii=False)).replace('__HEAD__', json.dumps(RECOMMEND_TITLE_HEAD, ensure_ascii=False)).replace('__MAX__', str(TITLE_MAX))
# 职位是不是岗位绑定的那个：id——元素或其后代的某个属性值里带着绑定的职位标识（整段，不是更长一串的一部分）；title——第一段文字、title 属性或整段文字与绑定的职位名全等。
# 12-18 issue #17：真实下拉选项是“截断职位名...公司经验薪资城市”的拼接串，且不带职位标识（span.job-comp 的 title 属性也是截断名加省略号）。
# 职位名全等认不出时，再认“截断前缀”：某段文字（叶子文字、title 属性或整段文字，NFKC 规整后）在第一个省略号（...／…／⋯）前的部分是绑定职位名的真前缀，
# 且不短于 6 个字、并且不短于 8 个字或职位名的 60%（12-18 与线上机器验证通过的口径一致，原为 4 个字、40%）。前缀同样要在下拉里唯一（_pick_job），两个职位截断成同一前缀时不选、不发。
# 12-18 issue #13：反过来也认——绑定时从职位列表读到的职位名本身就带省略号（存的是截断名），下拉显示完整名：
# 绑定名省略号前的部分（不短于 6 个字）是某段文字的真前缀就算这一项。同样要求唯一。
_JOB_JS = r'''const ID=id?new RegExp('(^|[^0-9A-Za-z_-])'+id+'($|[^0-9A-Za-z_-])'):null;
 const attrs=n=>[n].concat(Array.from(n.querySelectorAll('*'))).flatMap(x=>x.getAttributeNames().map(a=>{const v=String(x.getAttribute(a)||'');try{return decodeURIComponent(v)}catch(_){return v}}));
 const isLeaf=x=>!Array.from(x.children).some(c=>c.nodeType===1);
 const leaf=n=>{const k=Array.from(n.querySelectorAll('*')).filter(x=>isLeaf(x)&&norm(x.innerText));return norm(k.length?k[0].innerText:n.innerText)};
 const wide=s=>norm(s).normalize('NFKC');const T2=wide(title);
 const cut=s=>{const m=s.match(/\.{2,}|…|⋯/);return m&&m.index>0?s.slice(0,m.index):''};
 const B=cut(T2),L=B||T2;
 const near=p=>!!p&&!!L&&p.length<L.length&&p.length>=6&&(p.length>=8||p.length>=L.length*0.6)&&L.startsWith(p);
 const back=s=>!!B&&B.length>=6&&s.length>B.length&&s.startsWith(B);
 const texts=n=>[n].concat(Array.from(n.querySelectorAll('*'))).flatMap(x=>[x.getAttribute('title'),x===n||isLeaf(x)?x.innerText:null]).filter(v=>v!=null).map(wide).filter(Boolean);
 const jobOf=n=>{const exact=leaf(n)===title||norm(n.getAttribute('title'))===title||norm(n.innerText)===title;const prefix=!exact&&texts(n).some(s=>near(cut(s))||back(s));
  return {id:!!ID&&attrs(n).some(v=>ID.test(v)),title:exact||prefix,prefix}};'''
# 详情页当前的样子：最外层可见弹窗各是哪一种（只回种类，不回标题文字）、里面有几个可见的 ×；开聊按钮的文字；有没有已发送提示。
_SHAPE = inject(r'''(()=>{''' + _BASE_JS + r'''
 const dialogs=top().map(([e,i])=>({index:i,kind:kindOf(e),closes:Array.from(e.querySelectorAll('@@contact.close@@')).filter(vis).length}));
 const buttons=Array.from(document.querySelectorAll('@@contact.start@@')).filter(vis).map(e=>norm(e.innerText).slice(0,12));
 return {dialogs,buttons,toast:norm(document.body&&document.body.innerText).includes(__TOAST__)__GUARD__}})()''').replace('__TOAST__', json.dumps(_norm(CONTACT_SENT_TOAST), ensure_ascii=False))
SHAPE_JS = _SHAPE.replace('__GUARD__', '')
# 同上，外加登录、验证、风险提示的只读检查。检查会取走一闪而过的风险提示记录，所以只有 _look 用它（读到的一定交给 _check_state）；点击前的当场重认只用 SHAPE_JS。
STATE_JS = _SHAPE.replace('__GUARD__', ',guard:' + liepin_chat.RECOVERY_GUARD_JS)
# 开聊弹窗里的内容（第 i 个弹窗还是开聊弹窗才读）：下拉个数与当前显示的职位、各打招呼语选项是否与绑定的打招呼语全等及是否选中、开聊按钮是不是可见且文字全等于 SUBMIT。
# 除打招呼语原文外只回是非；打招呼语是管理员在平台上预存的话术，12-11 issue #1 起要回原文，找不到全等的一条时才能采用选中的那一句并如实记下。
# 12-03 按真实弹窗：选中看 li-select-active（旧的 antd 单选写法一并认），文字取 p.lang-text（没有就取整项）。
DIALOG_JS = inject(r'''((i,id,title,greet)=>{''' + _BASE_JS + _JOB_JS + r'''
 const e=document.querySelectorAll(DLG)[i];if(!e||!vis(e)||kindOf(e)!=='contact')return {open:false};
 const on=x=>/(^|\s)(li-select-active|[\w-]*radio-wrapper-checked)(\s|$)/.test(x.getAttribute('class')||'')||Array.from(x.querySelectorAll('input[type="radio"]')).some(r=>r.checked===true)
  ||['aria-checked','aria-selected'].some(a=>x.getAttribute(a)==='true')||!!x.querySelector('.select-circle-wrap-active');
 const said=x=>norm((x.querySelector('.lang-text')||x).innerText);
 const sel=Array.from(e.querySelectorAll('@@contact.job_select@@')).filter(vis);const cur=sel.length===1?Array.from(sel[0].querySelectorAll('@@contact.job_value@@')).filter(vis):[];
 return {open:true,selects:sel.length,job:cur.length===1?jobOf(cur[0]):null,
  radios:Array.from(e.querySelectorAll('@@contact.greeting@@')).map(x=>({visible:vis(x),match:said(x)===greet,checked:on(x),text:said(x)})),
  submit:Array.from(e.querySelectorAll('@@contact.submit@@')).map(x=>vis(x)&&norm(x.innerText)===__SUBMIT__)}})''').replace('__SUBMIT__', json.dumps(SUBMIT, ensure_ascii=False))
# 展开的下拉里的职位选项（顺序与点击时的定位一致）：各自是否可见、是否带绑定的职位标识、职位名是否全等。
OPTIONS_JS = inject(r'''((id,title)=>{''' + _BASE_JS + _JOB_JS + r'''
 const out=[];for(const d of Array.from(document.querySelectorAll('@@contact.dropdown@@')))for(const o of Array.from(d.querySelectorAll('@@contact.job_option@@')))if(!out.includes(o))out.push(o);
 const key=s=>{let h=5381;for(const c of s)h=((h*33)^c.codePointAt(0))>>>0;return h.toString(36)+'.'+s.length};
 return out.map(o=>Object.assign({visible:vis(o),key:key(norm(o.innerText))},jobOf(o)))})''')
# 12-20 issue #46：可滚动的选项列表有几个、还能不能往下滚（读不出滚动位置时为 null）。
LIST_JS = inject(r'''(()=>{const l=Array.from(document.querySelectorAll('@@contact.job_list@@'));const e=l.length===1?l[0]:null;
 const n=v=>typeof v==='number'&&isFinite(v);return {lists:l.length,more:e&&n(e.scrollTop)&&n(e.clientHeight)&&n(e.scrollHeight)?e.scrollTop+e.clientHeight<e.scrollHeight-2:null}})()''')


def _changed(message):
    from .sourcing_platform import ProfileChanged
    return ProfileChanged(message)


def _detail(session, geek_id):
    """刚逐条对照过的那一位的详情标签页（沿用 liepin_search.open_profile 的身份核对：会话上记的标识、详情网址里的 res_id_encode 都是这一位）；不是就放下这一位。"""
    detail = getattr(session, '_boss_recommend_detail', None) or {}
    page = detail.get('page')
    if (page is None or not geek_id or not _on(page, RESUME_PATH) or detail.get('geek_id') != geek_id or detail.get('res_id_encode') != geek_id
            or _res_id(getattr(page, 'url', '')) != geek_id):
        log('state', type='liepin_profile', step='identity_mismatch', stage='contact')
        raise _changed('简历详情标签页已不是这一位，未点击任何按钮，先放下这一位')
    return page


def _dialogs(state, kind=None):
    items = [d for d in (state.get('dialogs') or []) if isinstance(d, dict)] if isinstance(state, dict) else []
    return items if kind is None else [d for d in items if d.get('kind') == kind]


async def _look(session, page):
    """一次只读：登录、验证、风险提示照旧即停；弹窗按标题认，全是认得的（开聊弹窗、推荐窗）才不算未识别的弹窗，否则照旧按页面级问题抛出。返回 STATE_JS 的结果。"""
    state = await _read(page, RESUME_PATH, STATE_JS)
    state = state if isinstance(state, dict) else {}
    guard = dict(state['guard']) if isinstance(state.get('guard'), dict) else {}
    kinds = [d.get('kind') for d in _dialogs(state)]
    if kinds and all(k in KNOWN for k in kinds):guard['unknown_dialog'] = None
    liepin_chat._check_state(session, guard)
    return state


def _button(state):
    buttons = state.get('buttons') if isinstance(state, dict) else None
    return str(buttons[0]) if isinstance(buttons, list) and len(buttons) == 1 else ''


def _startable(state):
    """开聊按钮恰好一个且文字全等于 START 才能点；已是 CONTINUE 说明沟通过；其他情况放下这一位。"""
    text = _button(state)
    if text == CONTINUE:
        log('state', type='liepin_contact', step='already_contacted')
        raise AlreadyContacted()
    if text != START:
        log('state', type='liepin_contact', step='start_button_unclear', buttons=len(state.get('buttons') or []) if isinstance(state, dict) else None)
        raise _changed('简历详情页上的开聊按钮不是预期的样子（不是恰好一个可点的开聊按钮），未点击，先放下这一位')


_popup_recorded = set()   # 已记过推荐窗骨架的日子（每天至多一次）


async def _remember_popup(session):
    """推荐窗的 × 认不出来时只读记下猎聘各标签页的骨架（liepin_probe：只有标签、类名、界面用词，不含页面文字和属性值），写到 analysis/，每天至多一次。出错只记日志。"""
    from .autonomy import day_key
    day = day_key()
    if day in _popup_recorded:return
    _popup_recorded.add(day)
    try:
        from . import liepin_probe
        root = getattr(getattr(session, 'manager', None), 'root', None)
        if root is None:return
        path = liepin_probe.save_capture(await liepin_probe.capture_tabs(session), root)
        log('state', type='liepin_contact', step='popup_skeleton_saved', file='analysis/' + path.name)
    except Exception as exc:
        log('error', type='liepin_contact', step='popup_skeleton_failed', reason=type(exc).__name__)


async def _close(session, page, kind):
    """只点按标题认出的这一种弹窗（kind）自己的 ×：这种弹窗恰好一个、里面恰好一个可见的 × 才点，点击前当场再认一次。返回这种弹窗是否已不在。"""
    hit = _dialogs(await _read(page, RESUME_PATH, SHAPE_JS), kind)
    if not hit:return True
    if len(hit) != 1 or hit[0].get('closes') != 1 or type(hit[0].get('index')) is not int:
        log('state', type='liepin_contact', step='close_unclear', kind=kind, dialogs=len(hit), closes=hit[0].get('closes'))
        if kind != 'recommend' or len(hit) != 1:return False
        # 12-03 14:06 第一次自动开聊现场：推荐窗认出来了，里面没有认得的 ×（closes=0）。只读记下页面骨架（补准 × 的定位用），再按一次 Esc 收起；
        # Esc 不点任何按钮（免费开聊、勾选框永远不碰），收不掉就留着，下次开聊前再试。
        await _remember_popup(session)
        await _escape(session, page);await _pause(.6, .3, 1.8)
        gone = not _dialogs(await _read(page, RESUME_PATH, SHAPE_JS), kind)
        log('action', type='liepin_contact', step='dialog_escaped', kind=kind, gone=gone)
        return gone
    index = hit[0]['index']
    async def still():
        if not any(d.get('index') == index for d in _dialogs(await _read(page, RESUME_PATH, SHAPE_JS), kind)):raise _item('要关的弹窗已经变了，未点击')
    await _click(session, page, RESUME_PATH, [('areas.dialogs', index), ('contact.close', None)], rules=RULES, confirm=still)
    log('action', type='liepin_contact', step='dialog_closed', kind=kind)
    await _pause(.8, .4, 2.0)
    return not _dialogs(await _read(page, RESUME_PATH, SHAPE_JS), kind)


async def close_known(session, page):
    """详情页上的弹窗全是认得的（开聊弹窗、推荐窗）时逐个只点 ×；有一个认不得就一个都不碰。关掉了并且都不在了返回 True。不查风险提示（调用方先查）。"""
    kinds = [d.get('kind') for d in _dialogs(await _read(page, RESUME_PATH, SHAPE_JS))]
    if not kinds or any(k not in KNOWN for k in kinds):return False
    done = True
    for kind in dict.fromkeys(kinds):done = await _close(session, page, kind) and done
    return done


async def dismiss_leftovers(session):
    """详情页上残留开聊弹窗或推荐窗（晚到的、上次预算不够没关的）时按标题认出并只点 ×。先照旧查登录、验证、风险提示；认不得的弹窗不关，按页面级问题抛出。关掉了返回 True。"""
    page = (getattr(session, '_boss_recommend_detail', None) or {}).get('page')
    if page is None or not _on(page, RESUME_PATH):return False
    if not _dialogs(await _look(session, page)):return False
    return await close_known(session, page)


class LiepinContact:
    def __init__(self, session, require_greeting_proof=False):
        # 猎聘的打招呼语由管理员在平台预存，系统只选用、不写入：没有 BOSS 的“话术核对凭证”一步，这个参数只为接口一致。
        self.s = session;self.require_greeting_proof = require_greeting_proof;self.case = None;self.configured = None;self.adoptable = False

    async def prepare(self, case, candidate, message):
        """只读本机记录并核对详情标签页还是这一位，不碰页面。返回 {'geek_id','job_id','job_title','greeting'}：绑定的猎聘职位（case['platform_job']）与要选的打招呼语原文。"""
        job_id = liepin_readonly._job_identity(case);title = str(((case or {}).get('platform_job') or {}).get('title') or '')
        if not (isinstance(job_id, str) and re.fullmatch(r'[0-9A-Za-z_-]{4,64}', job_id)) or not _norm(title):raise ContactSetupMismatch('job')
        text = (message or {}).get('text')
        if not isinstance(text, str) or not _norm(text):raise ContactSetupMismatch('greeting')
        geek_id = ((candidate or {}).get('profile') or {}).get('geek_id')
        _detail(self.s, geek_id)
        self.case = case
        # 12-11 issue #1：只有主招呼语对不上时才可以改用弹窗里选中的那一句；备用招呼语对不上仍按 12-09 规则停用这一句（autopilot.not_sent）。
        from .job_sourcing import is_alternate
        self.adoptable = not is_alternate(case, text)
        return {'geek_id': geek_id, 'job_id': job_id, 'job_title': title, 'greeting': text}

    async def configure(self, label, text):
        """只记下，不碰页面（打招呼语在开聊弹窗里当场核对，不提前写入平台）。"""
        self.configured = (label, text)

    async def candidate(self, geek_id, job_id):
        """点开聊按钮之前的核对：先关掉残留的开聊弹窗、推荐窗；详情标签页还是这一位；开聊按钮恰好一个且文字全等于 START。"""
        await dismiss_leftovers(self.s)
        page = _detail(self.s, geek_id)
        if self.case is not None and job_id != liepin_readonly._job_identity(self.case):raise _changed('要开聊的职位不是岗位绑定的猎聘职位，未点击，先放下这一位')
        _startable(await _look(self.s, page))

    async def _dialog(self, page, index, proof):
        value = await _read(page, RESUME_PATH, _call(DIALOG_JS, index, proof['job_id'], _norm(proof['job_title']), _norm(proof['greeting'])))
        return value if isinstance(value, dict) else {}

    async def _still_dialog(self, page, index):
        """点击前当场再认一次：第 index 个弹窗还是开聊弹窗。"""
        if not any(d.get('index') == index for d in _dialogs(await _read(page, RESUME_PATH, SHAPE_JS), 'contact')):raise _item('开聊弹窗已经变了，未点击')

    async def _await_dialog(self, page):
        """点了开聊按钮之后有上限地等开聊弹窗；返回它是第几个弹窗，没等到返回 None。没有开聊弹窗却像是已发出：页面级问题。"""
        for _ in range(WAIT_READS):
            await _pause(1.0, .5, 2.5)
            state = await _look(self.s, page)
            hit = _dialogs(state, 'contact')
            if len(hit) == 1 and type(hit[0].get('index')) is int:return hit[0]['index']
            if not hit and (state.get('toast') or _button(state) == CONTINUE or _dialogs(state, 'recommend')):
                log('error', type='liepin_contact', step='dialog_missing', toast=bool(state.get('toast')), button_changed=_button(state) == CONTINUE, recommend=bool(_dialogs(state, 'recommend')))
                raise SourcingError(DIALOG_MISSING, error_level='page', error_code='contact_dialog_missing')
        return None

    async def _select_job(self, page, index, proof):
        info = await self._dialog(page, index, proof)
        if not info.get('open') or info.get('selects') != 1:
            log('state', type='liepin_contact', step='job_mismatch', open=bool(info.get('open')), selects=info.get('selects'))
            raise ContactSetupMismatch('job')
        # fix round 1：弹窗打开时已经填着职位（视频里默认是空的，但那是别的账号）：只有当前显示的职位带着绑定的职位标识才不动它；
        # 只是职位名全等不算数（平台上可以有两个同名职位），照样打开下拉、按 _pick_job 的规则选一次。
        if (info.get('job') or {}).get('id') is True:return 'kept', False
        confirm = lambda: self._still_dialog(page, index)
        await _click(self.s, page, RESUME_PATH, [('areas.dialogs', index), ('contact.job_select', None)], rules=RULES, confirm=confirm)
        await _pause(.8, .4, 2.2)
        read = _call(OPTIONS_JS, proof['job_id'], _norm(proof['job_title']))
        options = await _until(page, RESUME_PATH, read, lambda v: isinstance(v, list) and any(isinstance(o, dict) and o.get('visible') for o in v), reads=OPTION_READS)
        pick, by, unique = _pick_job(options)
        scan = None
        if by != 'id' and ((await _read(page, RESUME_PATH, LIST_JS)) or {}).get('lists') == 1:
            # 12-20 issue #46：下拉能滚：往下滚读全所有选项，在全部选项里按同一规则选（首屏认出的也要在整个下拉里唯一），再把选中的那一项滚回来点。
            scan = await self._scan_jobs(page, read, options)
            pick, by, unique = _pick_job(scan['all'])
            if pick is None and not scan['complete']:
                log('state', type='liepin_contact', step='job_list_incomplete', scrolls=scan['scrolls'], **_job_counts(scan['all']))
                raise _item('开聊职位下拉滚到上限还没读全，没找到岗位绑定的职位，未点击')
            if pick is not None:
                options, pick = await self._bring_job(page, read, scan['all'][pick])
        if pick is None:
            log('state', type='liepin_contact', step='job_mismatch', **_job_counts(scan['all'] if scan else options), **({'scrolls': scan['scrolls'], 'complete': True} if scan else {}))
            raise ContactSetupMismatch('job')
        want = options[pick]
        async def same():
            await self._still_dialog(page, index)
            now = await _read(page, RESUME_PATH, read)
            if scan is not None:
                ok = isinstance(now, list) and pick < len(now) and isinstance(now[pick], dict) and now[pick].get('visible') and all(now[pick].get(f) == want.get(f) for f in ('key', 'id', 'title', 'prefix'))
                if not ok:raise _item('开聊职位的下拉选项已经变了，未点击')
            elif _pick_job(now) != (pick, by, unique):raise _item('开聊职位的下拉选项已经变了，未点击')
        try:await _click(self.s, page, RESUME_PATH, [('contact.dropdown', None), ('contact.job_option', pick)], rules=RULES, confirm=same)
        except SourcingError as exc:
            # 12-20 issue #42：读到了要选的那一项、却点不到（目标不唯一或不在）。只记个数和第几项（不记页面文字），分清是选项下标对不上还是弹窗结构变了。
            if not isinstance(exc, ActionBudgetExhausted) and not liepin_jobs._page_level(exc):
                log('state', type='liepin_contact', step='job_option_unresolved', pick=pick, by=by, total=len(options) if isinstance(options, list) else None, **_job_counts(options))
            raise
        await _pause(.8, .4, 2.2)
        return by, unique

    async def _wheel(self, page, down):
        """把鼠标移到展开的选项列表上滚一次（liepin_search._wheel_over，计入页面操作预算）。只悬停、滚动，不点。"""
        await _wheel_over(self.s, page, RESUME_PATH, 'contact.job_list', int(pacing.lognormal(*JOB_WHEEL)) * (1 if down else -1))
        await _pause(.6, .3, 1.6)

    async def _scan_jobs(self, page, read, first):
        """12-20 issue #46：从首屏往下滚，直到再滚也没有新选项（读得出滚动位置时还要已到底）或滚满 JOB_SCROLLS 次。
        虚拟列表每屏是全表里连续的一段：新一屏按与已读部分的最长重叠接上（同名职位因此仍各算一项）；接不上（一下滚过了一整屏）就算没读全。
        返回 all（全部选项，自上而下）、complete、scrolls。"""
        seen = lambda opts:[o for o in opts if isinstance(o, dict) and o.get('visible')] if isinstance(opts, list) else []
        sig = lambda o:(o.get('key'), o.get('id'), o.get('title'), o.get('prefix'))
        rows = seen(first)
        complete, scrolls = False, 0
        for _ in range(JOB_SCROLLS):
            await self._wheel(page, True);scrolls += 1
            now = seen(await _read(page, RESUME_PATH, read))
            k = next((k for k in range(min(len(rows), len(now)), 0, -1) if [sig(o) for o in rows[-k:]] == [sig(o) for o in now[:k]]), 0)
            if not now or (k == 0 and rows):break
            if k == len(now):
                complete = ((await _read(page, RESUME_PATH, LIST_JS)) or {}).get('more') is not True
                break
            rows += now[k:]
        return {'all': rows, 'complete': complete, 'scrolls': scrolls}

    async def _bring_job(self, page, read, want):
        """把选中的那一项（按 key、标识、职位名几样一起认）滚回可见（扫完停在列表底部），返回 (当前选项, 它是第几项)；当前画面里不是恰好一个就不点。"""
        sig = lambda o:(o.get('key'), o.get('id'), o.get('title'), o.get('prefix'))
        for step in range(JOB_SCROLLS + 1):
            options = await _read(page, RESUME_PATH, read)
            at = [i for i, o in enumerate(options if isinstance(options, list) else []) if isinstance(o, dict) and o.get('visible') and sig(o) == sig(want)]
            if len(at) == 1:return options, at[0]
            if len(at) > 1 or step == JOB_SCROLLS:break
            await self._wheel(page, False)
        log('state', type='liepin_contact', step='job_option_lost')
        raise _item('开聊职位下拉里选中的那一项滚回来后没有恰好出现一次，未点击')

    async def _select_greeting(self, page, index, proof):
        """选打招呼语：(1) 恰好一条与岗位记录全等：选它（已选中就不点），返回 'kept'／'clicked'；
        (2) 12-11 issue #1（管理员决定，按猎聘“按职位设置优先，否则用选中的通用打招呼语”）：找不到全等且唯一的一条、要发的是主招呼语、
        弹窗里恰好一条被选中、可见、非空：不点、照用这一句，原文记在 proof['adopted']，返回 'adopted'；(3) 其余抛 greeting。
        12-18 与线上口径一致：平台预存的打招呼语照原文使用，不再因含联系方式（如网址）而不用。"""
        radios = [r if isinstance(r, dict) else {} for r in (await self._dialog(page, index, proof)).get('radios') or []]
        hit = [i for i, r in enumerate(radios) if r.get('visible') and r.get('match')]
        if len(hit) != 1:
            checked = [r for r in radios if r.get('checked')];shown = [i for i, r in enumerate(radios) if r.get('visible')]
            clean = lambda t: isinstance(t, str) and bool(_norm(t))
            text = checked[0].get('text') if len(checked) == 1 and checked[0].get('visible') else None
            if self.adoptable and clean(text):
                proof['adopted'] = text
                log('action', type='liepin_contact', step='greeting_adopted', matched=len(hit))
                return 'adopted'
            # 12-18 issue #17：只记个数和是非（打招呼语原文可能带称呼等页面文字，不进日志），区分“没有全等的一条”“选中不止一条／没有选中”“是备用招呼语”“选中的是空白”。
            log('state', type='liepin_contact', step='greeting_mismatch', options=len(radios), visible=len(shown), matched=len(hit), checked=len(checked),
                adoptable=self.adoptable, checked_clean=clean(text) if text is not None else None)
            raise ContactSetupMismatch('greeting')
        if [i for i, r in enumerate(radios) if r.get('checked')] == hit:return 'kept'
        await _click(self.s, page, RESUME_PATH, [('areas.dialogs', index), ('contact.greeting', hit[0])], rules=GREETING_RULES, expect_text=_norm(proof['greeting']),
                     confirm=lambda: self._still_dialog(page, index))
        await _pause(.8, .4, 2.2)
        return 'clicked'

    async def _verify(self, page, index, proof, title_unique):
        """复核：开聊弹窗还在，下拉显示的是绑定的职位——(a) 显示的值带绑定的职位标识；或 (b) title_unique：这一次在这个弹窗的下拉里选过，且下拉里职位名全等的只有选中的那一项，
        这时显示的职位名全等才算数（fix round 2：按标识从几个同名职位里选、显示的值又不带标识时，分不出选中的是哪一个，不认），选中的恰好一条且原文与绑定的打招呼语全等，底部恰好一个文字全等于 SUBMIT 的按钮。返回那个按钮是第几个；不一致抛 verify。"""
        info = await self._dialog(page, index, proof)
        radios = [r if isinstance(r, dict) else {} for r in info.get('radios') or []]
        checked = [r for r in radios if r.get('checked')];submit = [i for i, ok in enumerate(info.get('submit') or []) if ok is True]
        job = info.get('job') if isinstance(info.get('job'), dict) else {}
        job_ok = job.get('id') is True or (job.get('title') is True and title_unique is True)
        # 12-11 issue #1：采用了选中的那一句时，复核选中的仍是同一句（原文全等），不再要求与岗位记录全等。
        adopted = proof.get('adopted')
        greeting_ok = (_norm(checked[0].get('text')) == _norm(adopted) if adopted else checked[0].get('match') and sum(1 for r in radios if r.get('match')) == 1) if len(checked) == 1 else False
        if not (info.get('open') and info.get('selects') == 1 and job_ok and len(checked) == 1 and checked[0].get('visible') and greeting_ok and len(submit) == 1):
            log('state', type='liepin_contact', step='verify_mismatch', open=bool(info.get('open')), job=job_ok, checked=len(checked), submit=len(submit))
            raise ContactSetupMismatch('verify')
        return submit[0]

    async def _abandon(self, page, kind):
        """没发出就放弃：只点开聊弹窗自己的 ×。关不掉（预算不够、× 不唯一）只记日志，留给下次的 dismiss_leftovers；页面级问题照旧抛出。"""
        log('state', type='liepin_contact', step='abandoned', kind=kind)
        try:closed = await _close(self.s, page, 'contact')
        except Exception as exc:
            if liepin_jobs._page_level(exc):raise
            closed = False;log('state', type='liepin_contact', step='dialog_left_open', error_type=type(exc).__name__)
        return closed

    async def _settle(self, page):
        """点了 SUBMIT 之后：有上限地等推荐窗，出现就只点它的 ×（推荐窗没出现不算错）；开聊弹窗还在就点它的 ×；读开聊按钮现在的文字。返回 (按钮文字, 推荐窗是否已不在)。"""
        state = {}
        for _ in range(WAIT_READS):
            await _pause(1.0, .5, 2.5)
            state = await _look(self.s, page)
            if _dialogs(state, 'recommend'):break
        closed = True
        for kind in ('recommend', 'contact'):
            if not _dialogs(state, kind):continue
            try:gone = await _close(self.s, page, kind)
            except Exception as exc:
                if liepin_jobs._page_level(exc):raise
                # 预算不够或 × 点不了：不硬点、不瞒报，记下，留给下次的 dismiss_leftovers（或关详情前的页面检查）。
                gone = False;log('state', type='liepin_contact', step='dialog_left_open', kind=kind, error_type=type(exc).__name__)
            if kind == 'recommend':closed = gone
        state = await _look(self.s, page)
        return _button(state), closed and not _dialogs(state, 'recommend')

    async def contact_once(self, proof):
        """设计 4.1 第 3–10 步。只在调用方占位（claim_send）之后调用。返回 {'click_completed','button_after','recommend_closed'}（没点成另带 'error'）。
        抛 AlreadyContacted、ProfileChanged、ContactSetupMismatch、NotSubmitted、ActionBudgetExhausted 时一定没有发出；抛页面级错误或风险提示时可能已发出，由调用方按回执不明处理。"""
        if not LIEPIN_FIRST_CONTACT_AUTO:raise liepin_readonly.PlatformWriteDisabled(MANUAL_PHASE)  # 人工阶段：不读页面、不点任何按钮
        session = self.s;page = _detail(session, proof.get('geek_id'))
        if self.configured is not None and _norm(self.configured[1]) != _norm(proof.get('greeting')):raise ContactSetupMismatch('greeting')
        state = await _look(session, page)
        _startable(state)
        if _dialogs(state):raise _changed('简历详情页上还有没关掉的弹窗，未点击开聊按钮，先放下这一位')
        await _click(session, page, RESUME_PATH, [('contact.start', None)], rules=RULES, expect_text=START)
        log('action', type='liepin_contact', step='start_clicked')
        index = await self._await_dialog(page)
        if index is None:
            log('state', type='liepin_contact', step='dialog_not_shown')
            return {'click_completed': False, 'button_after': _button(await _look(session, page)), 'recommend_closed': True, 'error': 'dialog_not_shown'}
        completed, error = True, None
        try:
            job_by, title_unique = await self._select_job(page, index, proof)
            greeting_by = await self._select_greeting(page, index, proof)
            submit = await self._verify(page, index, proof, title_unique)
            async def verified():
                if await self._verify(page, index, proof, title_unique) != submit:raise ContactSetupMismatch('verify')
            log('action', type='liepin_contact', step='verified', job=job_by, greeting=greeting_by)
            try:await _click(session, page, RESUME_PATH, [('areas.dialogs', index), ('contact.submit', submit)], rules=SUBMIT_RULES, expect_text=SUBMIT, confirm=verified)
            except SourcingError:raise  # 预算拒绝、点击前的当场核对没过：一定没点出去
            except Exception as exc:
                if liepin_jobs._page_level(exc):raise
                # 点击本身出错时可能已经点到：不重试，照旧收尾并如实报告。
                completed, error = False, type(exc).__name__  # 只记类型：报错文字里可能带页面内容
        except ActionBudgetExhausted:
            log('state', type='liepin_contact', step='budget_before_submit');raise  # 开聊弹窗留着，下次 dismiss_leftovers 关
        except SourcingError as exc:
            if liepin_jobs._page_level(exc):raise
            await self._abandon(page, getattr(exc, 'kind', None) or type(exc).__name__)
            from .sourcing_platform import ProfileChanged
            if isinstance(exc, (ContactSetupMismatch, AlreadyContacted, ProfileChanged)):raise
            raise NotSubmitted(exc) from exc  # issue #42：都在点 SUBMIT 之前（点击本身的错误在上面单独接住），一定没发出
        log('action', type='liepin_contact', step='submit_clicked', completed=completed)
        button, closed = await self._settle(page)
        log('action', type='liepin_contact', step='settled', receipt=button == CONTINUE, recommend_closed=closed)
        result = {'click_completed': completed, 'button_after': button, 'recommend_closed': closed}
        if proof.get('adopted'):result['greeting_adopted'] = proof['adopted']
        return result if error is None else {**result, 'error': error}


def _pick_job(options):
    """从下拉选项里挑岗位绑定的职位：恰好一项带绑定的职位标识（且没有别的项与职位名全等而它自己不全等）就选它；没有任何一项带标识时，职位名全等且唯一的那一项。
    返回 (第几项, 'id'|'title', 职位名全等的是否只有这一项)；找不到或不唯一返回 (None, None, False)。"""
    items = [o if isinstance(o, dict) else {} for o in options] if isinstance(options, list) else []
    ids = [i for i, o in enumerate(items) if o.get('visible') and o.get('id') is True]
    titles = [i for i, o in enumerate(items) if o.get('visible') and o.get('title') is True]
    if len(ids) == 1 and (not titles or ids[0] in titles):return ids[0], 'id', titles == ids
    if not ids and len(titles) == 1:return titles[0], 'prefix' if items[titles[0]].get('prefix') is True else 'title', True
    return None, None, False


def _job_counts(options):
    """只记个数（不记页面文字）：可见选项、带标识的、职位名全等的、只按截断前缀认出的。区分“职位对不上”的具体原因用。"""
    items = [o for o in options if isinstance(o, dict) and o.get('visible')] if isinstance(options, list) else []
    return {'options': len(items), 'id': sum(1 for o in items if o.get('id') is True), 'title': sum(1 for o in items if o.get('title') is True and o.get('prefix') is not True),
            'prefix': sum(1 for o in items if o.get('prefix') is True)}


def todo_key(case_id, candidate_id, message_id):return 'liepin_first_contact:' + case_id + ':' + candidate_id + ':' + message_id
def unmatched_todo_key(case_id, candidate_id, message_id):return 'liepin_first_contact_unmatched:' + case_id + ':' + candidate_id + ':' + message_id
# 12-02 终审：管理员关闭交出待办时备注里写这两个字＝已经发出（记录继续等核对），写别的＝决定不联系（记录作废）。
SENT_NOTE = '已发'
def setup_todo_key(case_id, at):return 'liepin_contact_setup:' + case_id + ':' + str(int(at or 0))


def _admin_closed(store, key):
    """管理员在待办里写说明关闭（不是系统自动关闭）：返回说明，否则 None。与 liepin_requests._admin_note 同一做法。"""
    db = getattr(store, 'db', None)
    if db is None:return None
    try:todo = db.get('attention', hashlib.sha256(key.encode()).hexdigest()[:32])
    except FileNotFoundError:return None
    return (todo.get('note') or '已处理') if todo.get('status') == 'resolved' and not todo.get('auto_resolved') else None


def hold_basis(case):
    """开聊弹窗“对不上”时在用的岗位记录：首聊话术原文和绑定的猎聘职位标识。记在 first_contact_hold 上，之后任一项变了就说明管理员改过，不必等下一次开聊。"""
    return {'greeting': case.get('desired_greeting'), 'job_id': liepin_readonly._job_identity(case)}


def setup_hold(case):
    """岗位上仍然有效的“开聊弹窗与岗位记录对不上”记录；没有，或岗位的首聊话术、绑定职位已与当时不同，返回 None。"""
    held = case.get('first_contact_hold') or {}
    if held.get('kind') != 'contact_setup' or {k: held.get(k) for k in ('greeting', 'job_id')} != hold_basis(case):return None
    return held


def settle_setup_holds(store, running_ids, *, cases=None):
    """fix round 1：把已经不成立的“对不上”记录从岗位上去掉（执行器安全点，幂等）：岗位的首聊话术或绑定职位改了、岗位不在运行中的任务里了、
    或管理员写说明关闭了待办（下一批在页面上重新核对）；12-26 起还有：岗位没有单独的首聊语、对不上之后通用首聊语改过。返回去掉的条数。"""
    count = 0
    for case in store.list() if cases is None else cases:
        held = case.get('first_contact_hold') or {}
        if (case.get('platform') or 'boss') != 'liepin' or held.get('kind') != 'contact_setup':continue
        note = _admin_closed(store, setup_todo_key(case['id'], held.get('at')))
        reason = 'record_changed' if setup_hold(case) is None else 'not_running' if case['id'] not in running_ids else 'admin_closed' if note else None
        if reason is None and held.get('mismatch') == 'greeting' and not case.get('desired_greeting') and (liepin_greetings.common(store.db)['updated_at'] or 0) > (held.get('at') or 0):reason = 'common_changed'
        if reason is None:continue
        case.pop('first_contact_hold');count += 1
        store.audit(case, 'first_contact_hold_cleared', reason={'record_changed': '岗位的首聊话术或绑定职位已改动', 'not_running': '岗位已不在运行中的任务里', 'common_changed': '通用首聊语已改动', 'admin_closed': '管理员关闭了待办：' + str(note)[:200]}[reason])
        log('state', type='liepin_first_contact', step='hold_cleared', actor='admin' if reason in ('admin_closed', 'common_changed') else 'system', reason=reason, platform='liepin', case_id=case['id'])
    return count


def admin_handoffs(case):
    """本岗位交给管理员代点过的首聊记录 [(候选人, 消息)]（带 admin_pending_at；现在可能还在等、已对上转 sent、或已作废 expired）。"""
    # 12-12 账号交接：旧账号交出的代点记录（handed_over）不再等、不再作废、不再挡开批，也不再生成代点待办。
    return [(p, m) for p in (case.get('candidates') or {}).values() if not p.get('alias_of') for m in p.get('outbox', []) if m.get('intent') == 'first_contact' and m.get('admin_pending_at') and not handed_over(m)]


def expire_admin_pending(store, now=None, *, cases=None):
    """管理员 ADMIN_PENDING_DAYS 天没处理的代点记录作废（expired，这位不再联系）；执行器在开批前的安全点调用，幂等。返回作废的条数。
    fix round 1：管理员写说明关闭了待办（决定不联系这一位）同样作废，不必等满天数；当天已交出过一条的规则不变，隔天才再交。
    12-02 终审：说明里写了“已发”（SENT_NOTE）的不作废，记录继续等在“我发起的”里核对。"""
    now = time.time() if now is None else now;count = 0
    for case in store.list() if cases is None else cases:
        if (case.get('platform') or 'boss') != 'liepin':continue
        for person, message in admin_handoffs(case):
            if message.get('status') != 'admin_pending':continue
            note = _admin_closed(store, todo_key(case['id'], person['id'], message['id']))
            # 12-02 终审：关闭备注里写“已发”＝管理员已经发出，记录保持等核对（在“我发起的”里对上）；照常满天数才作废。
            if note and SENT_NOTE in note:note = None
            if not note and now - message['admin_pending_at'] <= ADMIN_PENDING_DAYS * 86400:continue
            message.update(status='expired', expired_at=now);count += 1
            store.audit(case, 'first_contact_admin_expired', candidate_id=person['id'], message_id=message['id'],
                        reason='管理员关闭了待办（' + str(note)[:200] + '），记录作废，这位不再联系' if note else str(ADMIN_PENDING_DAYS) + ' 天没人处理，记录作废，这位不再联系')
            log('action', type='liepin_first_contact', step='admin_expired', actor='admin' if note else 'system', reason='admin_closed_todo' if note else 'admin_pending_expired', platform='liepin', case_id=case['id'], candidate_id=person['id'], status='expired')
    return count


def manual_hold(store, day=None, *, cases=None):
    """人工阶段（LIEPIN_FIRST_CONTACT_AUTO=False）是否不再开首聊批次，返回原因或 None；自动阶段总是 None。不碰页面。
    'pending'：有一条还在等管理员代点；'handed_today'：今天已交出 MANUAL_DAILY 条（不论现在什么状态）。
    12-03 管理员：管理员代点已被系统对上（sent）的不再挡后面的交出（原设计 4.3 对上后就不再开批）。"""
    if LIEPIN_FIRST_CONTACT_AUTO:return None
    from .autonomy import day_key
    day = day or day_key();today = 0;reason = None
    for case in store.list() if cases is None else cases:
        if (case.get('platform') or 'boss') != 'liepin':continue
        for _person, message in admin_handoffs(case):
            if message.get('status') == 'admin_pending':reason = 'pending'
            today += day_key(message['admin_pending_at']) == day
    return reason or ('handed_today' if today >= MANUAL_DAILY else None)


# ---- 12-02 第 3b 批 Task 6（设计 4.1 第 12 步、4.2、4.3；控制方 12-02 裁定）：首聊记录与“我发起的”里的会话在本机对上。 ----
# 找人页与简历详情用 res_id_encode，沟通页用 to_imid，两边没有共用的标识；找人卡片上的姓名是脱敏的、履历没有 BOSS 那种带日期的格式，
# autopilot.professional_identity_matches 在猎聘上永远对不上。这里用：脱敏姓名露出的第一个字、沟通职位、最早一条我方消息、时间、资料特征、唯一性（招呼语不全等时要有旁证，见 CONDITIONS）。
# 姓氏的字、消息正文只在本机比较：不进日志、待办、审计明细和任何模型载荷（这些函数只返回标识和条件名）。
# 待核实（没有采到真实页面）：“我发起的”下的行结构与行上时间写法、会话头部称呼写法、消息时间提示写法；摸底若发现会话头部“简历详情”带简历标识，应改用它做更强的对应。
MATCH_SLACK = 120          # 消息时间早于记录的参考时间超过这么多秒就不是这条记录发出的（两边时钟的误差）
SYSTEM_WINDOW = 900        # 系统发出的首聊：消息时间不晚于占位后这么多秒
# 12-22 issue #37：平台显示的首条消息可能与岗位原文不同（12-18 至 12-21 现场 38 条核对 29 条卡在招呼语全等）。文字全等的照旧；文字不同时其余条件都成立、
# 且消息时间精确到分钟、年龄／工作年限／学历至少一项两边都有，才算对上；旁证不够记 greeting，所以它排在最后；
# 只是会话头部资料还没读出来记 profile_unreadable，有上限地重试。等管理员代点的记录没有时间上限，仍要求文字全等。
CONDITIONS = ('surname', 'job', 'first_message', 'time_unreadable', 'time', 'profile', 'profile_unreadable', 'greeting')
REOPEN_CONDITIONS = ('greeting', 'job_unreadable')  # 旧规则判没对上、值得按新规则重新核对一次的条件
REOPEN_BATCH = 5  # 每个岗位每轮最多重开这么多条会话，不一次打开一大串
# 12-07 现场：同一岗位几分钟内先后给两位同姓的人打招呼，同一句招呼语在“我发起的”里分不清（判 ambiguous 后不再打开）。
# 防止：本岗位还有 SURNAME_WAIT_SECONDS 内发出、还没对上的同姓招呼时先不联系同姓的人（surname_pending）；补救：分不清时再比会话头部的年龄、工作年限、学历（traits，只在本机比，不进模型）。
SURNAME_WAIT_SECONDS = 6 * 3600
_EDU = ('博士', '硕士', '本科', '大专', '中专', '高中')
TZ = ZoneInfo('Asia/Shanghai')
_DAY_WORDS = {'今天': 0, '昨天': 1, '前天': 2}
_CLOCK = re.compile(r'^(今天|昨天|前天)?\s*(?:(\d{1,2})[:：](\d{2}))?$')
# 12-02 终审 C1：星期几（列表与消息时间提示常见写法）。今天在页面上写时分，星期几取今天之前最近的那一天（1 到 7 天前），取更早的一边、比对更严。
_WEEKDAY = re.compile(r'^(?:星期|周)([一二三四五六日天])\s*(?:(\d{1,2})[:：](\d{2}))?$')
_WEEKDAYS = '一二三四五六日'
_DATE = re.compile(r'^(?:(\d{4})[-/.年])?(\d{1,2})[-/.月](\d{1,2})日?\s*(?:(\d{1,2})[:：](\d{2}))?$')


def shown_time(text, now=None):
    """页面上的时间写法（今天／昨天／前天、HH:MM、星期几、月日、年月日，可带时分）→（起点时间戳，精度秒数：有时分 60，只有日期 86400）；
    读不懂、定不到哪一天的返回 None（调用方按读不出处理，不当作今天）。上海时间。"""
    text = str(text or '').strip();now = time.time() if now is None else now
    if not text:return None
    today = datetime.fromtimestamp(now, TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        found = _CLOCK.match(text) or _WEEKDAY.match(text)
        if found and found.re is _WEEKDAY:
            back = (today.weekday() - _WEEKDAYS.index(found.group(1).replace('天', '日'))) % 7 or 7
            day = today - timedelta(days=back)
        elif found:day = today - timedelta(days=_DAY_WORDS.get(found.group(1), 0))
        if found:
            if found.group(2) is None:return day.timestamp(), 86400
            return day.replace(hour=int(found.group(2)), minute=int(found.group(3))).timestamp(), 60
        found = _DATE.match(text)
        if not found:return None
        day = today.replace(year=int(found.group(1)) if found.group(1) else today.year, month=int(found.group(2)), day=int(found.group(3)))
        if not found.group(1) and day.timestamp() > now + 86400:day = day.replace(year=day.year - 1)  # 没写年份又落在将来：是去年的
        if found.group(4) is None:return day.timestamp(), 86400
        return day.replace(hour=int(found.group(4)), minute=int(found.group(5))).timestamp(), 60
    except ValueError:return None


def traits(source):
    """会话头部（['北京', '45岁', '本科', '工作21年']）或候选人资料摘要（'41岁 工作19年 本科 石家庄 …'）里的年龄、工作年限、学历；读不到的项不给。"""
    text = ' '.join(source) if isinstance(source, (list, tuple)) else str(source or '')
    out = {}
    age = re.search(r'(\d{2})岁', text);years = re.search(r'工作(\d{1,2})年', text);edu = next((e for e in _EDU if e in text), None)
    if age:out['age'] = int(age.group(1))
    if years:out['years'] = int(years.group(1))
    if edu:out['edu'] = edu
    return out


def _traits_differ(head, own):
    """两边都读到的项里有明显不同（年龄、工作年限差 2 以上，学历不同）；生日、跨年差 1 不算。只有一边有的项不比。"""
    return any(k in head and k in own and abs(head[k] - own[k]) > 1 for k in ('age', 'years')) or ('edu' in head and 'edu' in own and head['edu'] != own['edu'])


def surname_pending(case, label, now=None):
    """本岗位是否还有 SURNAME_WAIT_SECONDS 内发出、还没在会话里对上的同姓首聊记录（有就先不联系这位同姓的人，等前一条对上）。"""
    now = time.time() if now is None else now;name = surname(label)
    return bool(name) and any(surname((p.get('profile') or {}).get('platform_label')) == name and now - reference_at(m) <= SURNAME_WAIT_SECONDS for p, m in unreconciled(case, now))


def reopen_ambiguous(case, db=None):
    """12-07 起分不清时还比会话头部：把以前判 ambiguous 的记录从“核对过”里拿掉一次（只按岗位审计里程序写的 ambiguous 结论），下一轮重新打开核对。只做一次。
    返回是否改了岗位（调用方保存）。"""
    if case.get('ambiguous_reopened'):return False
    checked = case.get('first_contact_checked') or {}
    for entry in __import__('cloakup.case_audit',fromlist=['x']).entries(case, db, kinds='first_contact_checked'):
        details = entry.get('details') or {}
        if details.get('result') != 'ambiguous':continue
        chat_id, ids = details.get('chat_id'), set(details.get('message_ids') or [])
        if chat_id in checked:checked[chat_id] = [mid for mid in checked[chat_id] if mid not in ids]
    if checked:case['first_contact_checked'] = {k: v for k, v in checked.items() if v}
    case['ambiguous_reopened'] = 1
    return True


def reopen_unmatched(case, db=None, now=None):
    """12-22 issue #37：旧规则因招呼语不全等、或头部一次没读出沟通职位就判没对上的会话，按新规则重新核对一次。每轮最多 REOPEN_BATCH 条，每条只重开一次。
    只重开仍未对上、还在 ADMIN_PENDING_DAYS 天内的首聊记录；当时顺带建的“管理员手动发起”档案（没有任何往来）撤销会话绑定和来源，否则这条会话不会再被打开。
    返回 (岗位有没有变, 这次重开的会话)，调用方保存、记审计。"""
    now = time.time() if now is None else now;state = case.get('greeting_reopen');changed = state is None
    if changed:
        left = {}
        for entry in __import__('cloakup.case_audit', fromlist=['x']).entries(case, db, kinds='first_contact_checked'):
            details = entry.get('details') or {}
            if details.get('result') == 'mismatch' and details.get('condition') in REOPEN_CONDITIONS and details.get('chat_id'):
                left[details['chat_id']] = sorted({*left.get(details['chat_id'], []), *(details.get('message_ids') or [])})
        state = case['greeting_reopen'] = {'left': left, 'at': now}
    if not state['left']:return changed, []
    pending = {m['id'] for _p, m in unreconciled(case, now)};checked = case.get('first_contact_checked') or {};chats = []
    for chat_id in list(state['left']):
        if len(chats) >= REOPEN_BATCH:break
        ids = pending & set(state['left'].pop(chat_id)) & set(checked.get(chat_id) or [])
        holders = [p for p in (case.get('candidates') or {}).values() if not p.get('alias_of') and (p.get('conversation') or {}).get('chat_id') == chat_id]
        # 只撤销核对时建的空档案；已接手、有收发消息或简历的会话不动。
        if not ids or any(p.get('conversation_origin') != 'admin_manual' or p.get('outbox') or p.get('inbox') or p.get('resumes') for p in holders):continue
        for person in holders:person.pop('conversation');person.pop('conversation_origin')
        checked[chat_id] = [mid for mid in checked[chat_id] if mid not in ids]
        if not checked[chat_id]:checked.pop(chat_id)
        chats.append(chat_id)
    return True, chats


def surname(label):
    """称呼露出的第一个字（脱敏姓名“某**”取“某”）；第一个字不是文字或数字（星号、标点、空）返回空串。只在本机比较。"""
    text = _norm(label)
    return text[0] if text and text[0].isalnum() else ''


def reference_at(message):
    """这条首聊记录的参考时间：交给管理员代点的是交出时间，系统发出的是占位时间。"""
    return message.get('admin_pending_at') or message.get('claimed_at')


def _first_contacts(case):
    # 12-12 账号交接：旧账号的首聊记录（handed_over）不再与“我发起的”对会话，也不再出“没能对上”待办。
    return [(p, m) for p in (case.get('candidates') or {}).values() if not p.get('alias_of') for m in p.get('outbox', [])
            if m.get('intent') == 'first_contact' and not m.get('abort_reason') and not handed_over(m) and isinstance(reference_at(m), (int, float))]


def unreconciled(case, now=None):
    """本岗位还没在会话里对上的首聊记录 [(候选人, 消息)]：等管理员代点（admin_pending）、回执不明（delivery_unknown）、
    或系统已提交但回执里还没有会话（详情页按钮变了，回执只有第一步）；候选人还没绑定会话，参考时间在 ADMIN_PENDING_DAYS 天内（更早的不再找）。"""
    now = time.time() if now is None else now
    return [(p, m) for p, m in _first_contacts(case) if not p.get('conversation') and now - reference_at(m) <= ADMIN_PENDING_DAYS * 86400
            and (m.get('status') in ('admin_pending', 'delivery_unknown') or m.get('status') == 'sent' and not ((m.get('receipt') or {}).get('conversation') or {}).get('chat_id'))]


def _reconciled(case, chat_id):
    """已经在别的会话里对上的首聊记录（回执带会话）：新会话又对得上它，说明分不清是哪一条。"""
    return [(p, m) for p, m in _first_contacts(case) if m.get('status') == 'sent' and (((m.get('receipt') or {}).get('conversation') or {}).get('chat_id') or chat_id) != chat_id]


def checked_ids(case, chat_id):
    """这条会话已经打开核对过、没对上的首聊记录（消息标识）。"""
    return list((case.get('first_contact_checked') or {}).get(chat_id) or [])


def examined_ids(case, chat_id):
    """这条会话已经有核对结果的首聊记录：没对上的（first_contact_checked），加上对上了、等同一条记录的其他行都核对完再决定的（first_contact_matches）。有结果的不再打开。"""
    return [*checked_ids(case, chat_id), *(mid for mid, found in (case.get('first_contact_matches') or {}).items() if chat_id in found)]


# 欠结果的行在读了“我发起的”的轮次里连续这么多次不在标签里：记为 gone，不再等它（没法核对了）。
ABSENT_READS = 3


def tab_read(rows):
    """这一轮是不是真读了“我发起的”标签（行上 initiated 是 True／False；没读成是 None）。"""
    return any(row.get('initiated') is not None for row in rows)


def owed(case, mid):
    """这条首聊记录还欠核对结果的会话（预筛通过过、至今没有结果）；不为空就先不决定接不接手。"""
    return [chat_id for chat_id in (case.get('first_contact_owed') or {}).get(mid) or {} if mid not in examined_ids(case, chat_id)]


def prune_owed(case):
    """把已经有了核对结果的会话从欠结果的记录里去掉（一轮处理完后调用）；有变化返回 True，调用方保存。"""
    before = case.get('first_contact_owed') or {}
    after = {mid: left for mid, chats in before.items() if (left := {c: n for c, n in chats.items() if mid not in examined_ids(case, c)})}
    if after == before:return False
    if after:case['first_contact_owed'] = after
    else:case.pop('first_contact_owed', None)
    return True


def note_owed(case, rows, now=None):
    """读完列表后更新每条未对上记录“还欠结果的行”（记在岗位上 first_contact_owed：消息标识 → {会话: 连续缺席次数}，调用方保存）。返回 (有没有变, [(消息标识, 会话)…记为 gone 的])。
    只在真读了“我发起的”的轮次动：预筛通过、没有结果的行记为欠着；欠着的会话这次不在标签里记一次缺席，满 ABSENT_READS 次去掉，再出现重新计数；
    已有结果、已绑定候选人的去掉。记录不再是未对上的（作废、已对上）随时清掉。"""
    now = time.time() if now is None else now
    before = case.get('first_contact_owed') or {};pending = {m['id']: (p, m) for p, m in unreconciled(case, now)}
    after = {mid: dict(chats) for mid, chats in before.items() if mid in pending};gone = []
    if tab_read(rows):
        present = {row['chat_id'] for row in rows if row.get('initiated') is True}
        bound = {(p.get('conversation') or {}).get('chat_id') for p in (case.get('candidates') or {}).values() if not p.get('alias_of')}
        for mid, pair in pending.items():
            mine = after.setdefault(mid, {})
            for row in rows:
                if row.get('initiated') is True and row['chat_id'] not in bound and _row_passes(*pair, row, examined_ids(case, row['chat_id']), now):mine.setdefault(row['chat_id'], 0)
            for chat_id in list(mine):
                if chat_id in bound or mid in examined_ids(case, chat_id):mine.pop(chat_id)
                elif chat_id in present:mine[chat_id] = 0
                elif mine[chat_id] + 1 >= ABSENT_READS:
                    mine.pop(chat_id);gone.append((mid, chat_id))
                else:mine[chat_id] += 1
    after = {mid: chats for mid, chats in after.items() if chats}
    if after == before:return False, gone
    if after:case['first_contact_owed'] = after
    else:case.pop('first_contact_owed', None)
    return True, gone


def wants_initiated(cases, outreach=False):
    """这一轮要不要读“我发起的”标签：猎聘岗位里有未对上的首聊记录，或已放开自动首聊（outreach：适配可首聊）。"""
    return bool(outreach and LIEPIN_FIRST_CONTACT_AUTO) or any(unreconciled(case) for case in cases if (case.get('platform') or 'boss') == 'liepin')


def _row_passes(person, message, row, checked, now):
    name = surname((person.get('profile') or {}).get('platform_label'))
    if not name or name != surname(row.get('receiver')) or message['id'] in checked:return False
    seen = shown_time(row.get('time'), now)
    # 行上的时间明显早于这条记录：不是它。12-02 终审 C1：读不出的时间（空、看不懂）也不通过，不再放过。
    return bool(seen) and not seen[0] + seen[1] < reference_at(message) - MATCH_SLACK


def flag_rows(case, rows, now=None):
    """给“我发起的”里还没绑定候选人的行标 pending_first_contact：至少对一条未对上的首聊记录通过预筛（称呼第一个字相同、没核对过、行上时间不明显早于记录）。
    通过了才会被打开；其余行原样返回。"""
    pending = unreconciled(case, now)
    if not pending:return rows
    now = time.time() if now is None else now
    bound = {(p.get('conversation') or {}).get('chat_id') for p in (case.get('candidates') or {}).values() if not p.get('alias_of')}
    return [dict(row, pending_first_contact=True) if row.get('initiated') is True and row.get('chat_id') not in bound
            and any(_row_passes(p, m, row, examined_ids(case, row['chat_id']), now) for p, m in pending) else row for row in rows]


def _failed_greeting(message, first):
    """首条我方消息与这条首聊记录实际发出的招呼语不全等。12-11 issue #1 起实际发出的可能是弹窗里选中的那一句（sent_text），没有就是起草的原文。"""
    sent = message.get('sent_text') or message.get('text')
    return not _norm(sent) or _norm(first.get('text')) != _norm(sent)


def _failed(case, person, message, snapshot, now):
    """这条会话对这条记录第一个不成立的条件名；都成立返回 None。"""
    name = surname((person.get('profile') or {}).get('platform_label'))
    if not name or name != surname(snapshot.get('receiver')):return 'surname'
    # 12-02 终审 I4：岗位名、绑定的猎聘职位名（与导入闸 liepin_chat.import_titles 一致）、交出时记下的职位名都认。
    jobs = {liepin_chat._norm_job(t) for t in (case['job']['label'], (case.get('platform_job') or {}).get('title'), (message.get('admin_task') or {}).get('job_title')) if t}
    if liepin_chat._norm_job(snapshot.get('job_title')) not in jobs:return 'job'
    first = (snapshot.get('messages') or [None])[0]
    if snapshot.get('first_direction') != 'out' or not first or first.get('direction') != 'out' or first.get('card'):return 'first_message'
    seen = shown_time(snapshot.get('first_time'), now);at = reference_at(message)
    if not seen:return 'time_unreadable'  # 12-02 终审 C1：读不出的时间不放过（match_conversation 先按没法核对重试）
    if seen[0] + seen[1] < at - MATCH_SLACK or not message.get('admin_pending_at') and seen[0] > at + SYSTEM_WINDOW:return 'time'
    # 12-07：会话头部的年龄、工作年限、学历与本机资料摘要明显不同就不是这一位（头部读不出、资料里没有的项不比）。
    head, own = traits(snapshot.get('header_info')), traits((person.get('profile') or {}).get('summary'))
    if _traits_differ(head, own):return 'profile'
    # 12-22 issue #37：文字不同时要有旁证——消息时间精确到分钟，且至少一项资料两边都读得到（上面已核对没有明显不同）；首条没有文字的不算。
    if _failed_greeting(message, first):
        if message.get('admin_pending_at') or not _norm(first.get('text')) or seen[1] != 60 or not own:return 'greeting'
        if not head:return 'profile_unreadable'
        if not head.keys() & own.keys():return 'greeting'
    return None


def _sent_at(seen, reference, now):
    """对上的那条消息的发出时间：有时分用它；只有日期时留在那一天（不早于记录的参考时间）；是今天或读不出返回 None（调用方用当前时间）。"""
    if not seen or seen[1] != 60 and seen[0] <= now < seen[0] + 86400:return None
    return seen[0] if seen[1] == 60 else min(max(seen[0], reference), seen[0] + 86399)


def match_conversation(case, snapshot, now=None):
    """已打开并核实身份的会话对本岗位首聊记录的核对结果（纯计算）：
    {'result': 'none'}（没有未对上的记录）／'unreadable'（消息还没加载出来，或最早一条我方消息还在发送中，没法核对；12-02 终审 C1：或其余条件都成立、只是消息时间读不出，带 reason='time_unreadable'）／
    'match'（恰好一条未对上的记录全部条件成立，且没有已在别的会话对上的记录也成立；带 person、message、sent_at。这只是这一条会话的结果：
    同一条记录的其他预筛通过的行都核对完、只有这一条对上才接手，由调用方决定）／
    'ambiguous'（成立的不止一条，或对得上一条已在别的会话对上的记录）／'mismatch'（一条都不成立；reason 是走得最远的那条记录卡住的条件名）。
    后三种带 checked：这次核对过的未对上记录的消息标识。"""
    now = time.time() if now is None else now;chat_id = snapshot.get('chat_id')
    pending = [(p, m) for p, m in unreconciled(case, now) if m['id'] not in examined_ids(case, chat_id)]
    if not pending:return {'result': 'none'}
    first = (snapshot.get('messages') or [None])[0]
    if not first or first.get('direction') == 'out' and first.get('status') == 'sending':return {'result': 'unreadable'}
    failed = [_failed(case, p, m, snapshot, now) for p, m in pending]
    hits = [pair for pair, why in zip(pending, failed) if why is None]
    others = [pair for pair in _reconciled(case, chat_id) if _failed(case, *pair, snapshot, now) is None]
    checked = [m['id'] for _p, m in pending]
    # 12-22 issue #37：有文字全等的记录时只看全等的，靠旁证成立的不参与（全等的结果与原来一样）。
    exact = [pair for pair in hits if not _failed_greeting(pair[1], first)]
    if exact:hits, others = exact, [pair for pair in others if not _failed_greeting(pair[1], first)]
    # 这条会话已经对上别的记录、还在等那条记录的其他行核对完：现在又对得上一条，同样是分不清（先前的待定一并作废，由调用方记为核对过）。
    matches = case.get('first_contact_matches') or {};held = [mid for mid, found in matches.items() if chat_id in found]
    if hits and not exact and any('text' not in matches[mid][chat_id] for mid in held):return {'result': 'mismatch', 'checked': checked, 'reason': 'greeting'}  # 已为另一条记录文字全等待定，只靠旁证成立的不动它
    # 只靠旁证成立，而这条会话同样可能是另一条旁证不够的记录：分不清。
    if hits and not exact and 'greeting' in failed:return {'result': 'ambiguous', 'checked': [*checked, *held]}
    if hits and held:return {'result': 'ambiguous', 'checked': [*checked, *held]}
    if len(hits) == 1 and not others:
        return {'result': 'match', 'person': hits[0][0], 'message': hits[0][1], 'checked': checked, 'sent_at': _sent_at(shown_time(snapshot.get('first_time'), now), reference_at(hits[0][1]), now)}
    if hits:return {'result': 'ambiguous', 'checked': checked}
    # 12-02 终审 C1：其余条件都成立、只是消息时间读不出（时间提示可能还没出来）：与消息没加载出来一样，由调用方在有上限的重试里再看，用完才按 time_unreadable 记为没对上。
    if 'time_unreadable' in failed:return {'result': 'unreadable', 'reason': 'time_unreadable'}
    if 'profile_unreadable' in failed:return {'result': 'unreadable', 'reason': 'profile_unreadable'}  # 12-22 issue #37：只差头部资料没读出来，同样先重试
    return {'result': 'mismatch', 'checked': checked, 'reason': max(failed, key=CONDITIONS.index)}


def note_rivals(case, snapshot, now=None):
    """12-22 issue #37：这条会话对哪些未对上的首聊记录只差旁证（其余条件都成立）：记在 first_contact_rivals（消息标识 → 会话），调用方保存。
    它同样可能是那条记录的会话，所以别的会话只靠旁证成立时不能算唯一（settle_first_contacts）；文字全等的不受影响。返回有没有变。"""
    now = time.time() if now is None else now;chat_id = snapshot.get('chat_id');changed = False
    for person, message in unreconciled(case, now):
        if message['id'] in examined_ids(case, chat_id) or _failed(case, person, message, snapshot, now) not in ('greeting', 'profile_unreadable'):continue
        chats = case.setdefault('first_contact_rivals', {}).setdefault(message['id'], [])
        if chat_id not in chats:chats.append(chat_id);changed = True
    return changed


def reopening(case, mid):
    """这条首聊记录还有会话排在分批重新核对里（reopen_unmatched）：没核对完就不能说哪一条是唯一的。"""
    return any(mid in ids for ids in ((case.get('greeting_reopen') or {}).get('left') or {}).values())


def could_match(case, chat_id, receiver, now=None):
    """这条会话是否还有没核对过、称呼第一个字对得上的未对上首聊记录（有就先不判“管理员手动发起”）。"""
    name = surname(receiver);checked = checked_ids(case, chat_id)
    return bool(name) and any(m['id'] not in checked and surname((p.get('profile') or {}).get('platform_label')) == name for p, m in unreconciled(case, now))


def proof_of(snapshot, binding, sent_at=None, message=None):
    """对上时记下的凭据（这条会话的绑定、最早一条我方消息的标识与已读状态、发出时间）：接手可能在同一条记录的其他行核对完之后才做，那时不再读页面。
    与首聊记录 message 的招呼语不全等（靠旁证对上，issue #37）时另带 text：平台实际显示的文字，只存本机。"""
    first = snapshot['messages'][0]
    return {**({'text': first.get('text')} if message and _failed_greeting(message, first) else {}), 'binding': dict(binding), 'message_id': first['external_id'], 'status': first.get('status'), 'status_evidence': first.get('status_evidence'), 'sent_at': sent_at, 'at': time.time()}


def take_over(store, case, person, message, proof):
    """同一条记录预筛通过的行都核对完、恰好一条会话对上之后（那条会话打开时已核实收件人与沟通职位，proof 是当时记下的凭据）：把会话绑到这条首聊记录的候选人上，记回执，会话按系统发起接手。只写本机记录，不碰页面。
    回执不明的系统首聊 → confirm_delivery 记 sent；已提交的系统首聊 → 回执补上会话与消息；等管理员代点的 → sent、approval_actor='admin_on_behalf'
    （不是系统发出的，Task 7 的级别评估不算它；当天首聊次数按 sent_at 计，job_quota.attempted_on），待办随状态自动关闭。"""
    binding = proof['binding'];sent_at = proof.get('sent_at');now = time.time();was = message.get('status')
    basis = '最早一条我方消息与首聊招呼语原文不同，发出时间、称呼和资料特征与本机首聊记录相符' if proof.get('text') else '最早一条我方消息与首聊招呼语原文一致'
    if proof.get('text'):message['sent_text'] = proof['text']  # 12-22 issue #37：实际发出的以平台显示为准，起草原文不改
    receipt = {'evidence': '在已核实收件人及沟通职位的“我发起的”会话里只读核对：' + basis, 'conversation': dict(binding), 'message_id': proof['message_id'],
               'delivery_status': proof['status'] if proof.get('status') in ('delivered', 'read') else 'unverified', 'status_evidence': proof.get('status_evidence'), 'url': liepin_chat.CHAT_URL, 'at': now, 'reconciled': True}
    person['conversation'] = dict(binding);person['conversation_origin'] = 'system'
    if was == 'delivery_unknown':store.confirm_delivery(case, person['id'], message['id'], receipt)
    elif was == 'admin_pending':
        message.update(status='sent', approval_actor='admin_on_behalf', sent_at=sent_at or now, receipt=receipt);person['status'] = 'waiting_reply'
        store.audit(case, 'first_contact_admin_matched', candidate_id=person['id'], message_id=message['id'], chat_id=binding['chat_id'], reason='管理员代点的首聊已在“我发起的”会话里对上，记为已发出，会话按系统发起接手')
    else:
        message['receipt'] = {**(message.get('receipt') or {}), **receipt}
        store.audit(case, 'delivery_verified', candidate_id=person['id'], message_id=message['id'], receipt=receipt)
    (case.get('first_contact_unreadable') or {}).pop(binding['chat_id'], None)
    store.audit(case, 'conversation_bound', candidate_id=person['id'], binding=person['conversation'], basis='同一打开会话的沟通职位与本机首聊记录一致，' + basis + '，且只对得上这一条记录')
    store.audit(case, 'conversation_origin', candidate_id=person['id'], origin='system', chat_id=binding['chat_id'])
    log('action', type='liepin_first_contact', step='matched', actor='executor', reason='admin_on_behalf' if was == 'admin_pending' else 'receipt_confirmed', platform='liepin', case_id=case['id'], candidate_id=person['id'], chat_id=binding['chat_id'], status='sent')
