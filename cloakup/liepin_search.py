"""猎聘找人页、简历详情与打招呼语的只读页面动作（11-30 猎聘外联演练 Task 5b）：适配的 recommend 命名空间，成员名与 liepin_readonly.recommend 一致。

找人（open_list）：条件由 liepin_search_plan.plan_search 定（独立模型调用，只送岗位资料）；本模块把条件填进找人页（12-13 日报起在单独的找人标签页里整页跳转 1 次，沟通页留在原标签页；
找不到唯一的沟通页时照旧在会话所在标签页跳转），
勾“隐藏已查看”“隐藏已沟通”，点“搜索”，只读第 1 页。结果数为 0 时带着本批以往的条件和结果数再定一次条件（放宽）、再搜一次；
超过 GOOD_MAX 时读卡片前先收紧重搜一次（12-23；页面操作、整页跳转不够、定不出条件、条件没变或高一档刚搜到太少就用第一次的结果），每批最多 MAX_SEARCHES 次。history 来自本岗位以往几批与本批 plan_search 的输出、读到的结果数和通过初筛的人数（整数，12-01 起跨批），不取页面上的任何文字（条件标签、卡片等）。
页面表达不了的条件（行业、当前职位、页面上没有的选项）跳过并记在 session._liepin_search 里，不编造；目前城市、期望城市没选上就不搜索。年龄、性别永不碰。
详情（open_profile）：点卡片上的姓名，简历详情在新标签页打开（按 1 次整页跳转计预算，打开前要求整页跳转至少还剩 DETAIL_NAV_NEED 次，不够抛
ActionBudgetExhausted 让调用方收尾）；读完由 close_profile 只关这个新开的简历标签页，回到找人页。沟通页标签永不关闭；会话所在标签页一批里停在找人页，
批次结束先 read_greetings（读完回沟通页），读不了再 back_to_chat 回沟通页（收尾，不被预算拦下），执行器下一轮照常找到唯一的沟通页。
打招呼语（read_greetings）：只读打开打招呼语设置页，读选中的通用打招呼语和“按职位设置”里各职位的打招呼语（点“按职位设置”标签是只读点击），读完回沟通页。
所有点击和输入经 session._act（计入账号页面操作预算），之间用 pacing.lognormal 停顿；点击目标只能是登记表里 click=True 的条目，
点之前当场核对目标不在写入按钮、年龄、性别区域里、文字不含写入按钮用词（_resolve）。写入按钮（NEVER_CLICK_WORDS 与登记表里的发送类条目：开聊、付费聊天、查看联系方式、讨要附件、
保存条件、打招呼语单选、设置、新增……）只出现在这道检查里。简历详情打开时的促销弹窗（优惠券）：先照旧查风险提示（有风险词即停），
确认弹窗里没有风险词、有促销固定用词、只有一个关闭按钮时只点它自己的关闭 ×；其他看不懂的弹窗照旧按页面级问题停下。
写入成员 switch_job、checked_filters 仍是拒绝占位（PlatformWriteDisabled）；BossRecommendContact 在猎聘适配放开首聊（outreach_enabled）后指向 liepin_contact.LiepinContact，没放开时照旧一建就拒绝（12-02 第 3b 批 Task 4：
详情页开聊弹窗的页面动作，用本模块的 _click／_resolve，带它自己的可点、禁区与文字名单；登记表里的 contact.* 不进本模块的名单）。
弹窗的关闭 × 先按标题认弹窗：带开聊弹窗、推荐窗标题的不算促销弹窗（交给 liepin_contact 只点它自己的 ×），看不懂的照旧按页面级问题停下。代码里不写任何岗位或行业的词（约束 8）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from . import liepin_access, liepin_chat, liepin_jobs, liepin_readonly
from .liepin_search_plan import GOOD_MAX, HISTORY_LIMIT, LEVEL_MAX, LEVEL_MIN, MIN_RESULTS, OPTION_TEXT_LIMIT, fixed_fields, narrower_was_too_few, next_level, plan_search, reusable, run_history
from .liepin_selectors import CONTACT_DIALOG_TITLE, CONTACT_RECOMMEND_TITLE_PART, REGISTRY, inject, selector
from .logbook import log
from .pacing import lognormal
from .screening import ScreeningUnavailable
from .sourcing import SourcingError

HOST = 'h.liepin.com'
SEARCH_PATH = '/search/getConditionItem'
SEARCH_URL = 'https://' + HOST + SEARCH_PATH
RECOMMEND_URL = SEARCH_URL
RESUME_PATH = '/resume/showresumedetail'
GREETING_PATH = '/im/mycommonlanguage'
GREETING_URL = 'https://' + HOST + GREETING_PATH + '?sayhi=true'
MAX_SEARCHES = 2
# 打开一份详情前整页跳转至少还剩：打开详情 1 次 + 批次结束回沟通页 1 次。
DETAIL_NAV_NEED = 2
# 找人页、打招呼语页：去 1 次、回 1 次。
SEARCH_NAV_NEED = GREETING_NAV_NEED = 2
# 12-23：收紧重搜前本小时和今天的页面操作都要剩这么多：一次搜索约 20 次 + autopilot.ACTION_HEADROOM + OUTREACH_INBOX_RESERVE。
RESEARCH_ACTION_NEED = 50
WAIT_READS = 8
TAB_WAIT_READS = 10
MAX_CARDS = 60
OVERVIEW_LIMIT = 6000
CARD_TEXT_LIMIT = 600
# 卡片按钮文字是它才算可联系（只读文字，按钮本身永不点击）。
CONTACTABLE = '立即沟通'
KEYWORD_MODE = {'all': '全部', 'any': '任意'}
SCOPE = {'all': '全部', 'current': '目前', 'past': '过往'}
CUSTOM_YEARS = '自定义'
BY_JOB_TAB = '按职位设置'
ACTIVE_TITLE = '活跃度'
HOP_TITLE = '跳槽频率'
# 12-23：岗位页固定条件的选项从页面读回（read_options）；“不限”不是一个选项。年龄、性别不读。
OPTION_FIELDS = ('city', 'expected_city', 'enrollment', 'school', 'active', 'job_hop')
UNLIMITED = '不限'
# 没选上就不搜的条件，与报错里的叫法。
CITY_NAMES = {'city': '城市', 'expected_city': '期望城市'}
# 促销弹窗的固定界面用词：要有“立即抢”，且有“折”或“券”。
PROMO_ACTION, PROMO_MARKS = '立即抢', ('折', '券')
# 点击目标的文字里出现这些写入／付费按钮用词就不点（与登记表的写入类条目一起把关）。
NEVER_CLICK_WORDS = ('立即沟通', '继续沟通', '立即开聊', '超级聊聊', PROMO_ACTION, '联系方式', '索要', '收藏', '转发', '推荐职位', '保存', '新增', '发送', '批量查看')
# 12-02 第 3b 批 Task 4：开聊弹窗的定位（contact.*）归 liepin_contact 把关，不进本模块的可点与禁区名单（找人、读详情的规则不变）。
CLICKABLE = frozenset(name for name, entry in REGISTRY.items() if entry.get('click') and not name.startswith('contact.'))
# 永不点击、永不输入的区域：登记表里的写入类条目，加上年龄、性别条件。
FORBIDDEN = ','.join([selector(n) for n, e in REGISTRY.items() if e['use'] == 'send' and e['page'] in ('search', 'resume', 'greeting') and not n.startswith('contact.')] + [selector('search.age'), selector('search.gender')])

# 两行城市：第一行目前城市，第二行期望城市。picked：某一行里选中的标签；enrollment：统招下拉的当前值，页面上没有这个下拉（或不唯一）为 null。FORM_JS、MEMORY_JS 共用。
_ROWS = r'''const on=e=>/(^|\s)selected(\s|$)/.test(e.getAttribute('class')||'');const cities=Array.from(document.querySelectorAll('@@search.city@@'));
 const tags=row=>row?Array.from(row.querySelectorAll('@@search.tag@@')):[];const LIMIT=''' + str(OPTION_TEXT_LIMIT) + r''';const picked=row=>tags(row).filter(on).map(e=>t(e).slice(0,LIMIT));
 const enrollment=()=>{const e=document.querySelectorAll('@@search.enrollment@@');return e.length===1?t(document.querySelector('@@search.enrollment_value@@')).slice(0,LIMIT):null};'''
_T = r"const c=s=>String(s||'').replace(/\s+/g,' ').trim();const t=e=>c(e&&e.innerText);const vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};"

# 卡片行标识：优先取 data-tlg-ext 里的 res_id_encode（键名大小写、下划线都认），没有时取行类名 r-<标识>。读卡片和点击前核对共用。
_IDENT = r'''const ID=/^[A-Za-z0-9_-]{6,80}$/;
 const ext=e=>{try{const x=JSON.parse(decodeURIComponent(e.getAttribute('data-tlg-ext')||''));return x&&typeof x==='object'?x:{}}catch(_){return {}}};
 const ident=e=>{const x=ext(e);for(const k of Object.keys(x))if(/^res_?id_?encode$/i.test(k)&&typeof x[k]==='string'&&ID.test(x[k]))return [x[k],'ext'];
  for(const k of String(e.getAttribute('class')||'').split(/\s+/)){const m=k.match(/^r-(.+)$/);if(m&&ID.test(m[1]))return [m[1],'class']}return ['',''];};'''
DROPDOWN_JS = 'Array.from(document.querySelectorAll(' + json.dumps(selector('search.dropdown_option')) + ')).map(e=>String(e.getAttribute("title")||e.innerText||"").replace(/\\s+/g,""))'

# 点击／输入目标：chain 是 [[css, nth|null], ...]，逐级在上一级里找；只有恰好一个目标、且不在禁区、文字不含写入用词才 safe。
# row：目标所在结果卡片行的标识（不在卡片里为 null），点卡片时据此当场核对点的是哪一位（fix round 1）。
# exact：给了 want 时，目标文字去掉空白与不可见字符后是否与 want 全等（12-02 第 3b 批 Task 4：开聊按钮、打招呼语单选按文字全等点）。
RESOLVE_JS = r'''((chain,forbid,words,card,want)=>{''' + _IDENT + r'''let set=[document];for(const [css,n] of chain){const next=[];for(const p of set)for(const e of Array.from(p.querySelectorAll(css)))if(!next.includes(e))next.push(e);
 set=n==null?next:(next[n]?[next[n]]:[])}if(set.length!==1)return {count:set.length};const e=set[0];const s=String(e.innerText||e.value||'').replace(/\s+/g,'');
 const r=e.getBoundingClientRect();const vis=r.width>0&&r.height>0;
 const hit=vis&&typeof document.elementFromPoint==='function'?document.elementFromPoint(r.left+r.width/2,r.top+r.height/2):null;
 const cov=!!hit&&hit!==e&&!e.contains(hit)&&!hit.contains(e);
 return {count:1,visible:vis,covered:cov,cover:cov?String(hit.getAttribute('class')||hit.tagName).slice(0,80):null,safe:!e.closest(forbid)&&!e.querySelector(forbid)&&!words.some(w=>s.includes(w)),text:s.slice(0,40),exact:want==null?null:s.replace(/[\u200b-\u200f\u2060-\u2064\ufeff\u00ad]/g,'')===want,
  row:e.closest(card)?ident(e.closest(card))[0]||null:null}})'''

FORM_JS = inject(r'''(()=>{''' + _T + _ROWS + r'''const vals=s=>Array.from(document.querySelectorAll(s)).map(t);
 const opts=s=>{const row=document.querySelector(s);return row?Array.from(row.querySelectorAll('@@search.tag@@')).map(e=>({text:t(e),selected:/(^|\s)selected(\s|$)/.test(e.getAttribute('class')||'')})):[]};
 const other=Array.from(document.querySelectorAll('@@search.other_item@@')).map(e=>({title:t(e.querySelector('@@search.item_title@@')),select:!!e.querySelector('@@search.item_select@@'),
  visible:vis(e),value:t(e.querySelector('@@search.item_select_value@@'))}));
 return {ready:!!document.querySelector('@@search.form@@')&&!!document.querySelector('@@search.keyword@@'),loading:!!document.querySelector('@@search.loading@@'),mode:t(document.querySelector('@@search.keyword_mode_value@@')),
  chips:vals('@@search.chips@@').length,city:tags(cities[0]).map(t),city_selected:picked(cities[0]),expected_city:tags(cities[1]).map(t),expected_city_selected:picked(cities[1]),
  school:opts('@@search.school@@'),enrollment:enrollment(),
  years:opts('@@search.years@@'),education:opts('@@search.education@@'),other}})()''')
# 12-11 采集（沿用结果列表方案第 0 步）：页面上现在留着的条件（标签文字、关键词框、已选的目前城市／期望城市／年限／学历／院校、统招、活跃度、跳槽频率）和结果区状态。只读。
# 这些都是我们自己填进去的搜索条件，不含候选人信息；标签最多 12 个、每个最多 30 字，选中的选项最多 OPTION_TEXT_LIMIT 字。
MEMORY_JS = inject(r'''(()=>{''' + _T + _ROWS + r'''const row=s=>picked(document.querySelector(s));
 const select=title=>{const r=Array.from(document.querySelectorAll('@@search.other_item@@')).filter(e=>t(e.querySelector('@@search.item_title@@'))===title);return r.length===1?t(r[0].querySelector('@@search.item_select_value@@')).slice(0,LIMIT):''};
 const k=document.querySelector('@@search.keyword@@');const n=document.querySelector('@@search.total@@');const m=n?t(n).replace(/[\s,]/g,'').match(/(\d+)(\+)?/):null;
 return {chips:Array.from(document.querySelectorAll('@@search.chips@@')).slice(0,12).map(e=>t(e).slice(0,30)),keyword:c(k&&k.value).slice(0,60),mode:t(document.querySelector('@@search.keyword_mode_value@@')),
  city:picked(cities[0]),expected_city:picked(cities[1]),years:row('@@search.years@@'),education:row('@@search.education@@'),school:row('@@search.school@@'),
  enrollment:enrollment(),active:select(''' + json.dumps(ACTIVE_TITLE) + r'''),job_hop:select(''' + json.dumps(HOP_TITLE) + r'''),
  total:m?Number(m[1])+(m[2]?1:0):null,cards:document.querySelectorAll('@@search.card@@').length,loading:!!document.querySelector('@@search.loading@@')}})()''')
KEYWORD_LIMIT = 100  # 猎聘关键词框最多 100 字，多的被页面截掉
KEYWORD_JS = inject("(()=>{const k=document.querySelector('@@search.keyword@@');return k?String(k.value||''):null})()")
# 结果数：“共 N 位人选”里的数字（3000+ 记为 3001，按超过上限处理）；隐藏两个勾选框的状态。
RESULT_JS = inject(r'''(()=>{''' + _T + r'''const n=document.querySelector('@@search.total@@');const m=n?t(n).replace(/[\s,]/g,'').match(/(\d+)(\+)?/):null;
 const on=s=>{const e=document.querySelector(s);return e?(e.matches('@@search.checked@@')||!!e.querySelector('.ant-checkbox-checked')):null};
 return {total:m?Number(m[1])+(m[2]?1:0):null,loading:!!document.querySelector('@@search.loading@@'),cards:document.querySelectorAll('@@search.card@@').length,hide_viewed:on('@@search.hide_viewed@@'),hide_chat:on('@@search.hide_chat@@')}})()''')
# 卡片：标识优先取 data-tlg-ext 里的 res_id_encode（键名大小写、下划线都认），没有时取行类名 r-<标识>；近期经历是个人信息块之后、底部按钮区之前的兄弟块。
CARDS_JS = inject(r'''((max)=>{''' + _T + _IDENT + r'''
 return Array.from(document.querySelectorAll('@@search.card@@')).slice(0,max).map(e=>{const [id,src]=ident(e);const p=e.querySelector('@@search.card_personal@@');
  const work=[];if(p&&p.parentElement){let after=false;for(const s of Array.from(p.parentElement.children).filter(x=>x.nodeType===1)){if(s===p){after=true;continue}
   if(!after)continue;if(s.matches('@@search.card_bottom@@')||s.querySelector('@@search.card_bottom@@'))break;work.push(t(s))}}
  const b=Array.from(e.querySelectorAll('@@search.card_button@@')).map(t).filter(Boolean);
  return {geek_id:id,id_source:src,platform_label:t(e.querySelector('@@search.card_name_text@@')),detail:t(e.querySelector('@@search.card_detail@@')),
   expect:t(e.querySelector('@@search.card_expect@@')),status:t(e.querySelector('@@search.card_status@@')),work:work.filter(Boolean),buttons:b}})})(''' + str(MAX_CARDS) + ')')
# 简历详情：头部的年限、学历、城市（不读姓名和联系方式块），求职意向与各段（附件简历区跳过）。
OVERVIEW_JS = inject(r'''(()=>{''' + _T + r'''const keep=e=>!e.matches('@@resume.skip@@')&&!e.querySelector('@@resume.skip@@');
 const parts=Array.from(document.querySelectorAll('@@resume.basic@@')).map(t);
 for(const s of Array.from(document.querySelectorAll('@@resume.section@@'))){const kids=Array.from(s.children).filter(x=>x.nodeType===1).filter(keep).map(t).filter(Boolean);if(kids.length)parts.push(kids.join('\n'))}
 return {ready:!!document.querySelector('@@resume.root@@')&&parts.length>0,text:parts.filter(Boolean).join('\n')}})()''')
# 促销弹窗：最外层可见弹窗恰好一个，文字里没有风险词、有“立即抢”和“折／券”，里面恰好一个可见的关闭 ×。
# 12-02 第 3b 批 Task 4：先按标题认弹窗——标题是开聊弹窗或推荐窗的不算促销弹窗（reason='contact'，交给 liepin_contact 按它自己的规则只点 ×）。
PROMO_JS = (r'''(()=>{const vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};const DLG=__DLG__,CLOSE=__CLOSE__,RISK=/__RISK__/,MARK=/__MARK__/,TITLE=__TITLE__,OWN=__OWN__;
 const all=Array.from(document.querySelectorAll(DLG));const top=all.map((e,i)=>[e,i]).filter(([e])=>{if(!vis(e))return false;const up=e.parentElement&&e.parentElement.closest(DLG);return !(up&&vis(up))});
 if(top.length!==1)return {promo:false,reason:'dialogs'};const [e,i]=top[0];const s=String(e.innerText||'').replace(/\s+/g,'');
 if(RISK.test(s))return {promo:false,reason:'risk'};
 const h=Array.from(e.querySelectorAll(TITLE)).filter(vis).map(x=>String(x.innerText||'').replace(/\s+/g,'')).join('');if(OWN.some(w=>h.includes(w)))return {promo:false,reason:'contact'};
 if(!s.includes(__ACTION__)||!MARK.test(s))return {promo:false,reason:'signature'};
 if(Array.from(e.querySelectorAll(CLOSE)).filter(vis).length!==1)return {promo:false,reason:'close'};return {promo:true,index:i}})()'''
            .replace('__DLG__', json.dumps(selector('areas.dialogs'))).replace('__CLOSE__', json.dumps(selector('promo.close')))
            .replace('__TITLE__', json.dumps(selector('contact.title'))).replace('__OWN__', json.dumps([CONTACT_DIALOG_TITLE, CONTACT_RECOMMEND_TITLE_PART], ensure_ascii=False))
            .replace('__RISK__', '|'.join(map(re.escape, liepin_access.ALL_RISK_WORDS))).replace('__MARK__', '|'.join(PROMO_MARKS)).replace('__ACTION__', json.dumps(PROMO_ACTION)))
# 打招呼语：分类标签文字和选中项，通用列表里选中的一条，“按职位设置”内容区（职位名、打招呼语；条目结构合成，待核实）。
GREETING_JS = inject(r'''(()=>{''' + _T + r'''const tabs=Array.from(document.querySelectorAll('@@greeting.tab@@'));
 const sel=Array.from(document.querySelectorAll('@@greeting.section@@')).filter(s=>s.querySelector('@@greeting.selected@@')).map(s=>t(s.querySelector('@@greeting.text@@')));
 const box=document.querySelector('@@greeting.by_job@@');
 const items=box?Array.from(box.querySelectorAll('@@greeting.by_job_item@@')).map(e=>({title:t(e.querySelector('@@greeting.by_job_title@@')),text:t(e.querySelector('@@greeting.by_job_text@@'))})):[];
 return {tabs:tabs.map(t),active:tabs.findIndex(e=>/(^|\s)tab-active(\s|$)/.test(e.getAttribute('class')||'')),sections:document.querySelectorAll('@@greeting.section@@').length,
  selected:sel,by_job:box?items:null}})()''')


def _item(message):
    return SourcingError(message, error_level='item', error_code='read_timeout')


STICKY_SCROLL = 600


def _cover_is(info, name):
    """盖住目标的元素是不是登记的这一项（按登记选择器里的类名比，只比界面类名）。"""
    classes = str(info.get('cover') or '').split()
    return all(c in classes for c in selector(name).replace('.', ' ').split())


# 12-18 issue #19：盖住目标的是 antd 的加载转圈遮罩（ant-spin、ant-spin-spinning、ant-spin-blur、ant-spin-dot…，类名前缀可换）：Esc 收不掉，要等加载完。
_LOADING_CLASS = re.compile(r'(^|-)spin(-[\w-]+)?$')
# 等加载遮罩消失最多读几次（每次之间随机停 1–2.5 秒，只读不点，不计页面操作）；还盖着就照旧按 Esc、跳过或报出。
LOADING_COVER_READS = 8


def _cover_is_loading(info):
    """盖住目标的元素是不是结果区的加载转圈遮罩（只比界面类名）。"""
    return any(_LOADING_CLASS.search(c) for c in str(info.get('cover') or '').split())


class _Covered(SourcingError):
    """12-01 现场：要点的条件被页面上别的浮层（联想下拉、历史搜索条件、帮助面板）盖住。按一次 Esc 仍盖住就跳过这一项条件，不在遮挡下硬点。"""
    error_level = 'item';error_code = 'covered'


def _on(page, path):
    return page is not None and liepin_jobs._on(page, path)


async def _read(page, path, expression):
    from .dom_reader import read_dom
    def check():
        if not _on(page, path):raise SourcingError('猎聘页面已变化，未读取', error_level='page', error_code='page_changed')
    return await read_dom(page, expression, validate=check)


async def _pause(median=1.0, lo=0.4, hi=3.0):
    await asyncio.sleep(lognormal(median, 0.4, lo, hi))


def _room(session, need):
    """本小时整页跳转至少还剩 need 次；不够抛 ActionBudgetExhausted（有类型的等待），调用方据此结束这一批。不计预算的会话（测试替身、无账号）总是够。"""
    account = getattr(getattr(session, 'manager', None), 'account_execution', None)
    room = getattr(account, 'navigation_room', None)
    if not callable(room):return
    kw = session._env_kw() if callable(getattr(session, '_env_kw', None)) else {}
    if not room(need, **kw):
        from .account_execution import ActionBudgetExhausted, _budget_clock
        raise ActionBudgetExhausted('navigate', _budget_clock(time.time())[2])


def _action_room(session, need):
    """本小时和今天的页面操作都至少还剩 need 次。不计预算的会话（测试替身、无账号）总是够。"""
    account = getattr(getattr(session, 'manager', None), 'account_execution', None)
    room = getattr(account, 'budget_headroom', None)
    if not callable(room):return True
    kw = session._env_kw() if callable(getattr(session, '_env_kw', None)) else {}
    return bool(room(need, **kw))


def _locator(page, chain):
    loc = None
    for css, nth in chain:
        loc = page.locator(css) if loc is None else loc.locator(css)
        if nth is not None:loc = loc.nth(nth)
    return loc


async def _resolve(page, path, chain, expect_row=None, *, rules=None, expect_text=None):
    """chain：[(登记名, nth|None), ...]；最后一级必须是 click=True 的条目。返回 (定位, 当场读到的目标信息)；目标不唯一、不在、不安全一律不动手。
    rules：(可点的登记名, 禁区, 不点的用词)，不给用本模块的名单；expect_text：目标文字必须与它全等（去空白与不可见字符后），否则不动手。"""
    clickable, forbid, words = rules or (CLICKABLE, FORBIDDEN, NEVER_CLICK_WORDS)
    last = chain[-1][0]
    if last not in clickable:raise SourcingError('不是允许点击或输入的页面目标：' + last)
    css = [(selector(name), nth) for name, nth in chain]
    info = await _read(page, path, '(' + RESOLVE_JS + ')(' + json.dumps(css) + ',' + json.dumps(forbid) + ',' + json.dumps(list(words), ensure_ascii=False) + ',' + json.dumps(selector('search.card')) + ',' + json.dumps(expect_text, ensure_ascii=False) + ')')
    if not isinstance(info, dict) or info.get('count') != 1:raise _item('猎聘页面目标不唯一或不在（' + last + '），未点击')
    if expect_row is not None and info.get('row') != expect_row:
        from .sourcing_platform import ProfileChanged
        log('state', type='liepin_profile', step='identity_mismatch', stage='click_target')
        raise ProfileChanged('要点的卡片已不是这一位（列表变了），未点击，先放下')
    if not info.get('safe'):
        log('error', type='liepin_search', step='unsafe_target', target=last)
        raise _item('猎聘页面目标落在写入按钮或不使用的条件上（' + last + '），未点击')
    if expect_text is not None and info.get('exact') is not True:raise _item('猎聘页面目标的文字与预期不一致（' + last + '），未点击')
    return _locator(page, css), info


async def _click(session, page, path, chain, *, kind='click', expect_row=None, rules=None, expect_text=None, confirm=None):
    """expect_row：目标必须在这一位的卡片行里；节奏等待之后、点击之前当场再核对一次（列表可能在等待期间重画）。
    expect_text 同样在点击前再核对一次；confirm：点击前最后做的只读核对（抛错即不点），开聊弹窗用它当场重认弹窗标题与所选内容。"""
    kw = {'rules': rules, 'expect_text': expect_text}
    loc, info = await _resolve(page, path, chain, expect_row, **kw)
    if info.get('covered') and _cover_is(info, 'search.sticky_top'):
        # 12-01 第九批现场：页面往下滚过后，吸顶的搜索栏压在结果工具栏上；往上滚一点再看（滚动照常计数）。
        await session._act('scroll', lambda: page.mouse.wheel(0, -STICKY_SCROLL));await _pause(.6, .3, 1.8)
        loc, info = await _resolve(page, path, chain, expect_row, **kw)
    if info.get('covered') and _cover_is_loading(info):
        # 12-18 issue #19：点“搜索”时结果区还在转圈，加载遮罩盖住按钮；按 Esc 收不掉，原来每批都在这里放弃。只读等它消失，有上限。
        log('state', type='liepin_search', step='loading_cover_wait', target=chain[-1][0])
        for _ in range(LOADING_COVER_READS):
            await _pause(1.0, .5, 2.5)
            loc, info = await _resolve(page, path, chain, expect_row, **kw)
            if not (info.get('covered') and _cover_is_loading(info)):break
        log('state', type='liepin_search', step='loading_cover_done', target=chain[-1][0], cleared=not info.get('covered'))
    if info.get('covered'):
        # 12-20 issue #42：开聊弹窗里的目标（下拉里的职位选项、打招呼语、立即开聊）不按 Esc——Esc 会收起下拉或关掉开聊弹窗，
        # 再找就“目标不唯一或不在”。只把它滚进可见区域（照常计数）再看一次。先记一笔盖住它的元素类名（界面结构，不含页面文字）。
        escape = not chain[-1][0].startswith('contact.')
        log('state', type='liepin_search', step='target_covered_seen', target=chain[-1][0], cover=info.get('cover'), escape=escape)
        if escape:
            # 12-01 第七批现场：关键词下方的帮助面板盖住了职位名称的范围下拉，点击 15 秒超时、整批失败。先按 Esc 收一次再看。
            await session._act('key', lambda: page.keyboard.press('Escape'))
        else:
            await session._act('scroll', lambda: loc.scroll_into_view_if_needed(timeout=5000))
        await _pause(.5, .2, 1.5)
        loc, info = await _resolve(page, path, chain, expect_row, **kw)
        if info.get('covered'):
            log('state', type='liepin_search', step='target_covered', target=chain[-1][0], cover=info.get('cover'))  # 盖住它的元素类名（界面结构，不含页面文字）
            raise _Covered('猎聘页面目标被浮层盖住（' + chain[-1][0] + '），未点击')
    async def go():
        if confirm is not None:await confirm()
        if expect_row is not None or expect_text is not None:await _resolve(page, path, chain, expect_row, **kw)
        await loc.click(timeout=15000)
    await session._act(kind, go)


async def _wheel_over(session, page, path, name, dy):
    """12-20 issue #46：把鼠标移到登记名 name 的元素上（必须恰好一个）用滚轮滚 dy 像素，计入页面操作预算的 scroll。只悬停、滚动，不点。"""
    if not _on(page, path):raise SourcingError('猎聘页面已变化，未滚动', error_level='page', error_code='page_changed')
    loc = page.locator(REGISTRY[name]['selector'])
    async def go():
        await loc.hover(timeout=5000)
        await page.mouse.wheel(0, dy)
    await session._act('scroll', go)


async def _escape(session, page):
    """按一次 Esc（计入页面操作预算）：只收起浮层或弹窗，不点任何按钮。12-03 起开聊后的推荐窗认不出 × 时也用它。"""
    await session._act('key', lambda: page.keyboard.press('Escape'))


async def _fill(session, page, path, chain, text):
    loc, _ = await _resolve(page, path, chain)
    await session._act('type', lambda: loc.fill(text, timeout=20000))  # 浏览器的 fill 已拟人化：先清空，再逐键输入
    await _pause(.8, .3, 2.5)


async def _guard(session, page, path):
    """只读查登录、验证、风险提示和弹窗。看不懂的弹窗里，确认是促销弹窗（没有风险词）才只点它自己的关闭 ×；其余照旧报出（_check_state）。
    12-02 第 3b 批 Task 4：简历详情页上按标题认出是开聊弹窗或推荐窗（开聊后晚到、上次没关掉的）时，由 liepin_contact 只点它的 ×。"""
    state = await _read(page, path, liepin_chat.RECOVERY_GUARD_JS)
    if isinstance(state, dict) and state.get('unknown_dialog') and not liepin_access.state_risk(state)[0] and not state.get('login_notice') and not state.get('login') and not state.get('challenge'):
        promo = await _read(page, path, PROMO_JS)
        if isinstance(promo, dict) and promo.get('promo') is True and type(promo.get('index')) is int:
            await _click(session, page, path, [('areas.dialogs', promo['index']), ('promo.close', None)])
            log('action', type='liepin_promo_dismissed', page=path)
            await _pause(1.0, .5, 3.0)
            state = await _read(page, path, liepin_chat.RECOVERY_GUARD_JS)
        elif path == RESUME_PATH and await _close_contact_leftovers(session, page):state = await _read(page, path, liepin_chat.RECOVERY_GUARD_JS)
        else:log('state', type='liepin_unknown_dialog', page=path, reason=(promo or {}).get('reason') if isinstance(promo, dict) else None)
    liepin_chat._check_state(session, state)
    return state


async def _close_contact_leftovers(session, page):
    from . import liepin_contact  # 它用本模块的点击与核对，故在调用时才导入
    return await liepin_contact.close_known(session, page)


async def _until(page, path, expression, ready, reads=WAIT_READS):
    value = await _read(page, path, expression)
    for _ in range(reads):
        if ready(value):break
        await _pause(1.0, .5, 2.5)
        value = await _read(page, path, expression)
    return value


async def _leave(session):
    """离开当前页面前：沟通页输入框有未发送的文字就不走（页面级），状态读不出来不跳转；再查一次登录、验证、风险提示和弹窗（liepin_jobs._leave_check）。"""
    blocker = await liepin_jobs.chat_blocker(session)
    if blocker == 'draft':raise SourcingError('猎聘沟通页输入框里有未发送的文字，未离开沟通页；请处理后再继续', error_level='page', error_code='draft_present')
    if blocker == 'unreadable' or not await liepin_jobs._leave_check(session):raise _item('离开当前页面前读不出页面状态，未跳转')


async def _front(page, path=None):
    """把标签页切到前台（后台标签页不跑动画帧，点击会超时）。与原来跳转后切前台相同：不是页面操作，不计预算；切不了只记日志。"""
    front = getattr(page, 'bring_to_front', None)
    if front is None:return
    try:await asyncio.wait_for(front(), timeout=5)
    except Exception as exc:log('state', type='liepin_search', step='bring_to_front_timeout' if isinstance(exc, asyncio.TimeoutError) else 'bring_to_front_failed', path=path)


async def _goto(session, url, path, *, tab=False):
    """tab=True（12-13 日报）：在找人标签页里打开（沟通页留在原标签页、不跳走）；找不到唯一的沟通页时照旧在当前标签页跳转。"""
    await _leave(session)
    if not (tab and await _enter_tab(session)):liepin_chat.list_changed(session, 'navigate')
    await session.navigate(url)
    if liepin_chat._login_url(getattr(session.page, 'url', '')):raise liepin_chat._login_error()
    if not _on(session.page, path):raise SourcingError('猎聘页面没有打开到预期位置，未读取', error_level='page', error_code='page_changed')
    # 12-02 16:18／16:27：浏览器恢复的标签页里前台可能是别的页；后台标签页不跑动画帧，填条件的点击会超时。跳过来后切到前台。
    await _front(session.page, path)
    await _guard(session, session.page, path)
    return session.page


# ---- 找人标签页（12-13 日报） ----
# 12-13 现场：16 批首聊全部重新搜索（约 300 次页面操作，占猎聘全天约 40%）。两批之间执行器在同一标签页读沟通列表，找人结果页就不在了。
# 现在找人页在执行浏览器里单独一个标签页（session._liepin_search_tab），沟通页留在原标签页：一批里 session.page 是找人标签页（与原来一批里停在找人页相同），
# 批次结束 park 切回沟通页标签页（不跳转）。列表不能再接着看（过期、批数满、看完、换岗位）、暂停、休息、时段结束、执行器退出、演练收尾时 close_list 关掉它。
# 收件、核验、发送一律在沟通页标签页上做（liepin_chat 只认沟通页网址）；找人标签页永远不是沟通页。

def _tab(session):
    """还开着的找人标签页；没有或已关返回 None（已关的顺手清掉）。"""
    tab = getattr(session, '_liepin_search_tab', None)
    if tab is None:return None
    try:closed = tab.is_closed()
    except Exception:closed = True
    if closed:session._liepin_search_tab = None;return None
    return tab


def _chat_tab(session):
    """沟通页所在的标签页（不改 session.page）：钉住的沟通页、当前页、或全部标签页里唯一的沟通页；找不到唯一的返回 None。"""
    for page in (getattr(session, '_liepin_chat_page', None), getattr(session, 'page', None)):
        if liepin_chat.is_chat_page(page):return page
    pages = [p for p in list(getattr(getattr(session, 'context', None), 'pages', None) or []) if liepin_chat.is_chat_page(p)]
    return pages[0] if len(pages) == 1 else None


async def _enter_tab(session):
    """切到找人标签页（没有就新开一个：开标签页计 1 次页面操作，之后在里面打开找人页计 1 次整页跳转）。已开着的跳转前在它上面再查一次页面。
    找不到唯一的沟通页返回 None（调用方照旧在当前标签页跳转）。"""
    chat = _chat_tab(session)
    if chat is None or getattr(session, 'context', None) is None or not callable(getattr(session.context, 'new_page', None)):return None
    tab = _tab(session)
    if tab is chat:session._liepin_search_tab = tab = None
    if tab is None:
        session.page = chat;opened = []
        async def create():opened.append(await session.context.new_page())
        await session._act('open_tab', create)
        tab = session._liepin_search_tab = opened[0]
        log('state', type='liepin_search', step='tab_opened')
    session.page = tab
    if not await liepin_jobs._leave_check(session):
        session.page = chat
        raise _item('找人标签页跳转前读不出页面状态，未跳转')
    return tab


async def _to_chat(session):
    """回到沟通页标签页并切到前台（不跳转、不计页面操作）；找不到唯一的沟通页返回 False，session.page 不动。"""
    chat = _chat_tab(session)
    if chat is None:return False
    session.page = chat
    await _front(chat, 'chat')
    return True


async def _guard_state(page):
    """只读读一次这个标签页的 RECOVERY_GUARD_JS（内嵌一闪提示记录器）；读不出来返回 None。不点、不计预算。"""
    from .dom_reader import read_dom
    try:return await read_dom(page, liepin_chat.RECOVERY_GUARD_JS)
    except Exception as exc:
        log('state', type='liepin_search', step='tab_unreadable', exception_type=type(exc).__name__);return None


async def _risk_check(session, page):
    """只读查一次这个标签页上的风险提示（当场看到的和一闪提示记录器取出的）；命中即停（stop_for_risk_notice 抛出 PlatformRiskNotice）。
    返回读到的页面状态；读不出来返回 None（调用方据此不再留着这个标签页）。不在猎聘页面上的返回 {}。"""
    if not liepin_access.is_url(getattr(page, 'url', '') or ''):return {}
    state = await _guard_state(page)
    notice, source = liepin_access.state_risk(state)
    if notice:liepin_chat.stop_for_risk_notice(session, notice, source)
    return state if isinstance(state, dict) else None


def _note(session, step, level='state', **kw):
    """12-13 Fix round 1（Minor 4）：关不掉、留着这类结果在待机、时段外每秒都会再来一遍，只在结果变化时记一条日志。"""
    key = (step, kw.get('reason'), kw.get('why'), kw.get('error_type'))
    if getattr(session, '_liepin_tab_note', None) == key:return
    try:session._liepin_tab_note = key
    except AttributeError:pass
    log(level, type='liepin_search', step=step, **kw)


async def _close_page(session, page):
    """关掉一个本模块认得的猎聘标签页（收尾：照常计数、不被页面预算拦下；走 session._tidy，任务暂停、休息、时段外也能关）。
    管理员接管时 _tidy 拒绝（SourcingError），本次运行已有风险提示时 _tidy 抛 PlatformRiskNotice：都原样抛给调用方。"""
    close = getattr(session, '_tidy', None) or session._act
    await _wind_down(session, lambda: close('close_tab', lambda: page.close()))


async def close_list(session, reason='closed', *, keep=False, keep_problem=False):
    """关掉找人标签页：先回沟通页标签页、在找人标签页上查一次风险提示（命中即停，抛 PlatformRiskNotice），再关（_close_page）。关掉或本来就没有返回 True。
    管理员接管时关不掉，返回 False、只记一条日志；本次运行已有风险提示时 _tidy 抛出的 PlatformRiskNotice 照样抛出。
    keep=True（12-13 Fix round 1，页面级问题退出）：不关，原样留给人看，只把沟通页切到前台；keep_problem=True：找人标签页上是登录、验证或看不懂的弹窗时同样留着。
    留着的由下次执行器开工时的 sweep 查过风险再关。"""
    tab = _tab(session)
    if tab is None:return True
    if liepin_chat.is_chat_page(tab):session._liepin_search_tab = None;return True
    if not await _to_chat(session) or session.page is tab:
        _note(session, 'tab_kept', reason=reason, why='no_chat_tab');return False  # 没有别的标签页可回：不把浏览器关成没有页面
    if keep:
        _note(session, 'tab_left_for_admin', reason=reason, why='page_level');return False
    if _taken_over(session):
        _note(session, 'tab_close_failed', 'error', reason=reason, error_type='manual_takeover');return False  # Fix round 2：_tidy 反正会拒绝，不再先读页面
    state = await _risk_check(session, tab)
    if keep_problem and isinstance(state, dict) and (state.get('login') or state.get('login_notice') or state.get('challenge') or liepin_access.unknown_dialog(state)):
        _note(session, 'tab_left_for_admin', reason=reason, why='page_problem');return False
    try:await _close_page(session, tab)
    except Exception as exc:
        from .access import PlatformRiskNotice
        if isinstance(exc, PlatformRiskNotice):raise
        _note(session, 'tab_close_failed', 'error', reason=reason, error_type=type(exc).__name__);return False
    closed = _tab(session) is None
    if closed:session._liepin_tab_note = None;log('state', type='liepin_search', step='tab_closed', reason=reason)
    else:_note(session, 'tab_close_failed', 'error', reason=reason, error_type='still_open')
    return closed


def _taken_over(session):
    job = getattr(session, 'job', None)
    return isinstance(job, dict) and bool(job.get('manual_takeover'))


def _problem(state):
    """一次只读检查里的页面级问题（不含风险提示，风险提示另外即停）：登录、验证、看不懂的弹窗；没有返回 None。原因与 autopilot._chat_guard 相同。"""
    if not isinstance(state, dict):return None
    if state.get('login') or state.get('login_notice'):return 'login_required'
    if state.get('challenge'):return 'verification_required'
    return 'unknown_dialog' if liepin_access.unknown_dialog(state) else None


def _side_tabs(session):
    return [p for p in list(getattr(getattr(session, 'context', None), 'pages', None) or []) if not liepin_chat.is_chat_page(p) and _on(p, (SEARCH_PATH, RESUME_PATH))]


def _unreadable(page, state):
    """12-13 Fix round 3：读不出来不等于没问题（与沟通页读不出来按 editor_unavailable 继续等相同）：还开着却读不出来返回 tab_unreadable；已经关了、不在了的不算。"""
    if state is not None:return None
    try:gone = page.is_closed() or not _on(page, (SEARCH_PATH, RESUME_PATH))
    except Exception:gone = True
    return None if gone else 'tab_unreadable'


async def tab_problem(session):
    """12-13 Fix round 2：页面问题暂停后的自动检查（autopilot._chat_guard）除沟通页外，也只读看找人页、简历详情标签页（同一份检查脚本）：
    有一个是登录、验证或看不懂的弹窗就返回原因（不自动恢复，与沟通页上看到时相同）；风险提示即停。还开着却读不出来返回 tab_unreadable（继续等，受每次暂停的检查上限约束）。"""
    for page in _side_tabs(session):
        state = await _risk_check(session, page)
        problem = _unreadable(page, state) or _problem(state)
        if problem:
            log('state', type='liepin_search', step='side_tab_problem', problem=problem, path='search' if _on(page, SEARCH_PATH) else 'resume');return problem
    return None


async def sweep(session):
    """12-13 Fix round 1（Important 2）：执行器开工时清掉浏览器恢复出来（--restore-last-session）或上次留给人看的找人页、简历详情标签页：
    没人引用、没人查过风险，下一批又会再开一个。先在每一个上查风险提示（命中即停），再关（收尾，不被预算拦）；不接手，恢复出来的列表已过时。
    沟通页标签页永不关；找不到唯一的沟通页时不关当前标签页（不把浏览器关成没有页面）。返回关掉几个。"""
    try:session._liepin_tab_note = None  # Fix round 2：新的一次运行，之前记过的失败再出现时照样记一条
    except AttributeError:pass
    pages = _side_tabs(session)
    if not pages or _taken_over(session):return 0
    await _to_chat(session)
    closed = 0
    for page in pages:
        if page is session.page:continue
        state = await _risk_check(session, page)
        # Fix round 2：停在登录、验证或看不懂的弹窗上的标签页不关（关了下一批又撞上同一道验证），按同样的页面级问题报出，任务照现有规则暂停、留给人看。
        if _problem(state):
            log('state', type='liepin_search', step='restored_tab_kept', problem=_problem(state));liepin_chat._check_state(session, state)
        if _unreadable(page, state):
            # 12-13 Fix round 3：读不出来的不关（没查过风险就关等于放过），按页面级问题报出 tab_unreadable，暂停期间的只读检查读得出来、页面正常后自动恢复。
            log('state', type='liepin_search', step='restored_tab_kept', problem='tab_unreadable')
            raise SourcingError('猎聘的找人页或简历详情标签页读不出来，没有关它，任务先暂停；系统会定时只读再查，读得出来且页面正常后自动继续', error_level='page', error_code='tab_unreadable')
        if state is None:continue  # 读的时候刚好关掉了：不算
        try:await _close_page(session, page)
        except Exception as exc:
            from .access import PlatformRiskNotice
            if isinstance(exc, PlatformRiskNotice):raise
            _note(session, 'restored_tab_close_failed', 'error', error_type=type(exc).__name__);continue
        closed += bool(page.is_closed())
    # 关掉的才清引用（_tab 会把已关的清掉）；没关掉的仍由 close_list 负责。
    detail = (getattr(session, '_boss_recommend_detail', None) or {}).get('page')
    if detail is not None and detail.is_closed():session._boss_recommend_detail = None
    session._liepin_search = None
    log('state', type='liepin_search', step='restored_tabs_closed', found=len(pages), closed=closed)
    return closed


async def park(session):
    """一批首聊结束（执行器在批次之后调用）：列表还能接着看就切回沟通页标签页、找人标签页留着；不能就关掉它（原因记日志）。"""
    if _tab(session) is None:return
    why = _why_not(session)
    if why:await close_list(session, why)
    else:await _to_chat(session)


async def tend(session):
    """执行器每轮开工前（安全点，不持有会话）：找人标签页还开着时，列表不能再接着看就关掉；还能接着看就只读查一次它上面的风险提示
    （顺带取出一闪提示记录器，记录器不会因为没人取而断开），读不出来也关掉，不留没人看着的标签页。"""
    tab = _tab(session)
    if tab is None:return
    why = _why_not(session)
    if why is None and await _risk_check(session, tab) is None:why = 'unreadable'
    if why:await close_list(session, why)


# ---- 填条件 ----

async def _choose(session, page, select_chain, want, *, contains=False):
    """antd 下拉：点开，点文字为 want（contains 时包含 want）的那一项；没有这一项按 Esc 收起，返回 False。"""
    await _click(session, page, SEARCH_PATH, select_chain)
    await _pause(.7, .3, 2.0)
    texts = await _read(page, SEARCH_PATH, DROPDOWN_JS)
    hit = [i for i, x in enumerate(texts or []) if (want in x if contains else x == want)]
    if len(hit) != 1:
        await session._act('key', lambda: page.keyboard.press('Escape'))
        return False
    await _click(session, page, SEARCH_PATH, [('search.dropdown_option', hit[0])])
    await _pause(.6, .3, 1.8)
    return True


async def _scoped(session, page, box, field, cond, skipped):
    words = [w for w in cond.get('words') or [] if w]
    if not words:return
    # 12-01 首次演练现场：选了“全部／目前／过往”后条件框随即收起、“确定”不可见；先选范围，再输入（输入会重新展开条件框），最后点“确定”。
    scope = SCOPE[cond.get('scope') or 'all']
    current = await _read(page, SEARCH_PATH, '((document.querySelector(' + json.dumps(selector(box) + ' ' + selector('search.box_scope_value')) + ')||{}).innerText||"").trim()')
    if current != scope and not await _choose(session, page, [(box, None), ('search.box_scope', None)], scope):skipped.append(field + '_scope')
    await _fill(session, page, SEARCH_PATH, [(box, None), ('search.box_input', None)], ' '.join(words))
    try:await _click(session, page, SEARCH_PATH, [(box, None), ('search.box_submit', None)])
    except Exception as exc:
        # 12-03 13:33 现场：输完后条件框没展开，“确定”不可见，点击 15 秒超时、执行器出错暂停。只跳过这一项（按一次 Esc 收起、记下），其余条件照常搜索。
        if type(exc).__name__ != 'TimeoutError':raise
        log('state', type='liepin_search', step='box_submit_hidden', field=field)
        await session._act('key', lambda: page.keyboard.press('Escape'));await _pause(.5, .2, 1.5)
        skipped.append(field)
        return
    await _pause()


def _tag_index(options, want):
    hit = [i for i, o in enumerate(options) if o.get('text') == want]
    return hit[0] if len(hit) == 1 else None


def _years_option(years):
    """[最少, 最多] 正好是页面选项时换成选项；否则返回 None（走自定义）。"""
    if isinstance(years, str):return years
    exact = {(0, 0): '应届生', (1, 3): '1-3年', (3, 5): '3-5年', (5, 10): '5-10年'}
    if tuple(years) in exact:return exact[tuple(years)]
    if years[0] == 10 and years[1] >= 50:return '10年以上'
    return None


def _settled(form):
    return isinstance(form, dict) and bool(form.get('ready')) and not form.get('loading') and bool(form.get('city'))


async def _settle_form(page):
    """12-22 issue #75：条件区画出来不等于能填——结果区还在转圈、城市选项没画出来时就填，城市选不上，随后页面重画还会把填好的关键词抹掉。
    只读等到加载完、城市选项出来（有上限）；等不到就用最后读到的，城市由 _fill_checked 把关。"""
    return await _until(page, SEARCH_PATH, FORM_JS, _settled)


def _city_error(field, city, why=''):
    log('state', type='liepin_search', step='city_not_applied', field=field, listed=not why)
    return _item('猎聘找人页的' + CITY_NAMES[field] + '「' + city + '」没有选上' + why + '，这次没有搜索')


async def _fill_checked(session, page, conditions):
    """填条件；计划了目前城市或期望城市就在点“搜索”之前读回核对，没选上再完整填一次，仍没选上就不搜（不退回全国搜索）。"""
    wanted = [f for f in CITY_NAMES if conditions.get(f)]
    for _ in range(2):
        skipped = await _fill_form(session, page, conditions)
        if not wanted:return skipped
        form = await _read(page, SEARCH_PATH, FORM_JS)
        lost = [f for f in wanted if not isinstance(form, dict) or conditions[f] not in (form.get(f + '_selected') or [])]
        if not lost:return [x for x in skipped if x not in wanted]
    raise _city_error(lost[0], conditions[lost[0]])


async def _fill_keywords(session, page, conditions):
    """12-27 猎聘现场（两次搜索都没带关键词）：关键词框是 type="search"，按 Esc 收联想下拉时浏览器会把它清空。所以关键词放在其他条件之后填，
    填完不按 Esc、直接点“搜索”（按钮在框右边，联想下拉挡不到）。读回核对，没留住再填一次；还是没留住就照常搜索，记为没生效。计划没有关键词时把框里旧的清掉。"""
    want = ' '.join(conditions['keywords']['words'])[:KEYWORD_LIMIT]
    async def kept():
        seen = await _read(page, SEARCH_PATH, KEYWORD_JS)
        return isinstance(seen, str) and ' '.join(seen.split()) == ' '.join(want.split())
    for _ in range(2):
        if await kept():return []
        await _fill(session, page, SEARCH_PATH, [('search.keyword', None)], want)
    if await kept():return []
    log('state', type='liepin_search', step='keywords_not_kept', words=len(conditions['keywords']['words']))
    return ['keywords']


async def _fill_form(session, page, conditions):
    """把关键词以外的条件填进找人页（关键词最后由 _fill_keywords 填）；返回页面表达不了、跳过的条件名。"""
    skipped = []
    form = await _until(page, SEARCH_PATH, FORM_JS, lambda v: isinstance(v, dict) and v.get('ready'))
    if not isinstance(form, dict) or not form.get('ready'):raise _item('猎聘找人页条件区没有画出来，未搜索')
    if not _settled(form):form = await _settle_form(page)
    if form.get('chips'):
        # 打开时带着上次留下的条件：先清空一次，清不掉就不搜（免得和上次的条件叠在一起）。
        await _click(session, page, SEARCH_PATH, [('search.clear', None)])
        await _pause()
        # 清空后结果区会重新加载。12-25 猎聘现场（issue #96）：原来只等加载完，页面还没反应过来就读到旧标签、误判清不掉；要等到旧标签也没了（同一上限，只读，不重点）。
        form = await _until(page, SEARCH_PATH, FORM_JS, lambda v: _settled(v) and not v.get('chips'))
        if not isinstance(form, dict) or form.get('chips'):
            seen = form if isinstance(form, dict) else {}
            log('state', type='liepin_search', step='conditions_not_cleared', chips=seen.get('chips'), loading=seen.get('loading'))  # 只记个数，不记标签文字
            raise _item('猎聘找人页上次留下的条件清不掉，未搜索')
    for field in CITY_NAMES:  # 选不了就先停，不白填其他条件
        if conditions.get(field) and _settled(form) and (form.get(field) or []).count(conditions[field]) != 1:raise _city_error(field, conditions[field], '（页面选项里没有）')
    keywords = conditions['keywords']
    mode = KEYWORD_MODE[keywords['mode']]
    try:
        if mode not in (form.get('mode') or '') and not await _choose(session, page, [('search.keyword_mode', None)], mode, contains=True):skipped.append('keywords_mode')
    except _Covered:skipped.append('keywords_mode')
    # 12-01 第七批现场：某一项条件被浮层盖住（按过一次 Esc 仍盖住）只跳过这一项、记下，不让整批失败。
    async def guarded(field, fill, *args):
        try:await fill(*args)
        except _Covered:skipped.append(field)
    await guarded('titles', lambda: _scoped(session, page, 'search.title_box', 'titles', conditions['titles'], skipped))
    await guarded('companies', lambda: _scoped(session, page, 'search.company_box', 'companies', conditions['companies'], skipped))
    async def fill_city(field, row):
        city = conditions.get(field);known = form.get(field) or []
        if not city or city in (form.get(field + '_selected') or []):return  # 已选上的不再点（再点会取消）
        if known.count(city) != 1:skipped.append(field);return
        await _click(session, page, SEARCH_PATH, [('search.city', row), ('search.tag', known.index(city))]);await _pause()
    for row, field in enumerate(CITY_NAMES):await guarded(field, fill_city, field, row)
    async def fill_years():
        years = conditions.get('years')
        if years is not None:
            option = _years_option(years);i = _tag_index(form.get('years') or [], option) if option else None
            if i is not None:
                if not form['years'][i].get('selected'):await _click(session, page, SEARCH_PATH, [('search.years', None), ('search.tag', i)]);await _pause()
            elif not option and _tag_index(form.get('years') or [], CUSTOM_YEARS) is not None:
                await _click(session, page, SEARCH_PATH, [('search.years', None), ('search.tag', _tag_index(form['years'], CUSTOM_YEARS))]);await _pause(.7, .3, 2.0)
                for k, v in enumerate(years):await _fill(session, page, SEARCH_PATH, [('search.years', None), ('search.years_custom_input', k)], str(v))
                await _click(session, page, SEARCH_PATH, [('search.years_custom_submit', None)]);await _pause()
            else:skipped.append('years')
    await guarded('years', fill_years)
    async def fill_education():
        education = conditions.get('education')
        if education:
            i = _tag_index(form.get('education') or [], education)
            if i is None:skipped.append('education')
            elif not form['education'][i].get('selected'):await _click(session, page, SEARCH_PATH, [('search.education', None), ('search.tag', i)]);await _pause()
    await guarded('education', fill_education)
    # 12-23 管理员固定的院校、统招、跳槽频率：没有这一项、控件不在、被盖住或点击超时只记下，照常搜索。
    async def fill_school():
        school = conditions.get('school')
        if not school:return
        i = _tag_index(form.get('school') or [], school)
        if i is None:skipped.append('school')
        elif not form['school'][i].get('selected'):await _click(session, page, SEARCH_PATH, [('search.school', None), ('search.tag', i)]);await _pause()
    async def optional(field, fill, *args):
        """院校、统招、活跃度、跳槽频率：点击超时也只跳过这一项。先查页面（弹窗、登录等照页面级问题报出），再按 Esc 收起可能展开的下拉；其他错误照常抛出。"""
        try:await guarded(field, fill, *args)
        except Exception as exc:
            if type(exc).__name__ != 'TimeoutError':raise
            log('state', type='liepin_search', step='condition_click_timeout', field=field)
            await _guard(session, page, SEARCH_PATH)
            await session._act('key', lambda: page.keyboard.press('Escape'));await _pause(.5, .2, 1.5)
            skipped.append(field)
    await optional('school', fill_school)
    async def fill_select(field, chain, value):
        if value != conditions[field] and not await _choose(session, page, chain, conditions[field]):skipped.append(field)
    if conditions.get('enrollment'):
        if form.get('enrollment') is None:skipped.append('enrollment')
        else:await optional('enrollment', fill_select, 'enrollment', [('search.enrollment', None)], form['enrollment'])
    # 模型给的统招（是／否）、当前行业、当前职位：页面上是联想选择和多级弹层，选项文字没核实过，本批不填，记为跳过。
    for field in ('unified', 'industry', 'current_title'):
        if conditions.get(field) not in (None, False, ''):skipped.append(field)
    for field, title in (('active', ACTIVE_TITLE), ('job_hop', HOP_TITLE)):  # 两个同类下拉，按行标题认
        if not conditions.get(field):continue
        rows = [i for i, o in enumerate(form.get('other') or []) if o.get('title') == title and o.get('select') and o.get('visible')]
        if len(rows) != 1:skipped.append(field)
        else:await optional(field, fill_select, field, [('search.other_item', rows[0]), ('search.item_select', None)], form['other'][rows[0]].get('value'))
    return skipped


def _plain(texts):
    return [x for x in dict.fromkeys(texts or []) if x and x != UNLIMITED and len(x) <= OPTION_TEXT_LIMIT]  # 太长的存不进去，不列出来


async def _options(session, page):
    """读找人页上六个条件的选项文字：两行城市、院校直接读标签（“不限”“其他城市”不是标签或单独去掉）；三个下拉逐个展开读、按 Esc 收起。
    读不到的键不出现；某个下拉被浮层盖住、控件不在或点击超时只跳过这一项。读完再查一次页面（登录、验证、风险提示、弹窗照页面级问题报出）。"""
    form = await _settle_form(page)
    if not isinstance(form, dict) or not form.get('ready'):raise _item('猎聘找人页条件区没有画出来，未读取选项')
    found = {**{k: _plain(form.get(k)) for k in ('city', 'expected_city')}, 'school': _plain([o.get('text') for o in form.get('school') or []])}
    rows = {o.get('title'): i for i, o in enumerate(form.get('other') or []) if o.get('select') and o.get('visible')}
    chains = {'enrollment': [('search.enrollment', None)]}
    for field, title in (('active', ACTIVE_TITLE), ('job_hop', HOP_TITLE)):
        if title in rows:chains[field] = [('search.other_item', rows[title]), ('search.item_select', None)]
    for field, chain in chains.items():
        try:
            await _click(session, page, SEARCH_PATH, chain)
            await _pause(.7, .3, 2.0)
            found[field] = _plain(await _read(page, SEARCH_PATH, DROPDOWN_JS))
            await session._act('key', lambda: page.keyboard.press('Escape'));await _pause(.5, .2, 1.5)
        except Exception as exc:
            # 单项问题只缺这一项：盖住、控件不在（单条级 SourcingError），或点击超时（浏览器的 TimeoutError，下拉可能已展开，按 Esc 收起）。
            # 页面级问题、风险提示、页面预算用完、没标类型的停止（管理员接管、任务暂停、冷静期拒绝）和其他错误照常抛出。
            timeout = type(exc).__name__ == 'TimeoutError'
            item = isinstance(exc, SourcingError) and exc.error_level == 'item' and exc.error_code != 'action_budget'
            if not (timeout or item):raise
            log('state', type='liepin_search', step='option_unread', field=field, exception_type=type(exc).__name__)
            if timeout:
                await _guard(session, page, SEARCH_PATH)  # 超时可能是弹窗盖住的：先查页面，按 Esc 会把它关掉
                await session._act('key', lambda: page.keyboard.press('Escape'));await _pause(.5, .2, 1.5)
    await _guard(session, page, SEARCH_PATH)
    return {k: found[k] for k in OPTION_FIELDS if found.get(k)}


async def read_options(session) -> dict:
    """12-23 维护代办：打开找人页读条件选项（OPTION_FIELDS），不选任何一项、不点搜索。结束（含出错）关掉找人标签页；
    页面级问题原样留给人看。没有沟通页标签页、只能在当前标签页打开时，读完回沟通页。"""
    _room(session, SEARCH_NAV_NEED)
    session._liepin_search = None  # 上一批留着接着看的列表会被这次打开覆盖
    page_level = False
    try:
        page = await _goto(session, SEARCH_URL, SEARCH_PATH, tab=True)
        try:return await _options(session, page)
        except SourcingError as exc:
            # 单条失败可能是刚弹出的登录、验证或弹窗造成的：抛出前再查一次，查到就换成页面级问题。
            if exc.error_level == 'item' and exc.error_code != 'action_budget':await _guard(session, page, SEARCH_PATH)
            raise
    except BaseException as exc:
        page_level = liepin_jobs._page_level(exc);raise
    finally:
        await close_list(session, 'options_read', keep=page_level, keep_problem=True)
        if not page_level and _tab(session) is None and _chat_tab(session) is None and _on(session.page, SEARCH_PATH):
            await _wind_down(session, lambda: liepin_jobs._back(session))


def _loaded(value):
    return isinstance(value, dict) and not value.get('loading')


async def _tick_hidden(session, page):
    """勾上“隐藏已查看”“隐藏已沟通”（已勾的不动）；勾不上记下，卡片上的按钮文字仍会挡住已沟通的人。"""
    missed = []
    for name in ('search.hide_viewed', 'search.hide_chat'):
        key = name.split('.', 1)[1]
        state = await _until(page, SEARCH_PATH, RESULT_JS, _loaded)  # 12-01 第五批现场：结果区加载遮罩挡住点击，等加载完再点
        if isinstance(state, dict) and state.get('loading'):missed.append(key);continue
        if isinstance(state, dict) and state.get(key) is True:continue
        if not isinstance(state, dict) or state.get(key) is None:missed.append(key);continue  # 工具栏上没有这个勾选框：不点，记下
        try:await _click(session, page, SEARCH_PATH, [(name, None)])
        except _Covered:missed.append(key);continue  # 12-01 第八批现场：勾选框被盖住只记“没勾上”，卡片上的按钮文字仍会挡住已沟通的人
        await _pause(1.2, .5, 3.5)
        state = await _until(page, SEARCH_PATH, RESULT_JS, lambda v, key=key: _loaded(v) and v.get(key) is True)
        if not (isinstance(state, dict) and state.get(key) is True):missed.append(key)
    return missed


async def _memory(page):
    """读一眼找人页上现在留着的条件（MEMORY_JS，只读）。"""
    value = await _read(page, SEARCH_PATH, MEMORY_JS)
    return value if isinstance(value, dict) else None


async def _note_memory(session, page, conditions, left):
    """12-11 采集：清空之前页面留着的条件（left）、这次填完搜完后的条件、上一批填的，三者比对后记一条日志；记下这一批供下一批比对。
    只读、不点任何东西；读不出来只是少一条日志，不影响这一批。"""
    try:
        filled = session._liepin_applied = await _memory(page);last = getattr(session, '_liepin_last_fill', None)
        same = lambda a, b: all((a or {}).get(k) == (b or {}).get(k) for k in ('chips', 'keyword', 'mode', 'city', 'expected_city', 'years', 'education', 'school', 'enrollment', 'active', 'job_hop'))
        state = getattr(session, '_liepin_search', None) or {}
        log('state', type='liepin_search', step='condition_memory', case_id=state.get('case_id'), had_last=bool(last),
            same_case=(last.get('case_id') == state.get('case_id')) if last else None, same_conditions=(last.get('conditions') == conditions) if last else None,
            left_same_as_last=same(left, last.get('filled')) if last and left else None, left_same_as_filled=same(left, filled) if left and filled else None,
            left=left, filled=filled)
        if filled:session._liepin_last_fill = {'case_id': state.get('case_id'), 'conditions': conditions, 'filled': filled}
    except Exception as exc:
        log('state', type='liepin_search', step='condition_memory_unread', exception_type=type(exc).__name__)


def _not_applied(conditions, applied):
    """计划了、页面上却没有的条件名（两个城市、统招、院校、活跃度、跳槽频率、关键词）；页面没读出来返回 None。"""
    if not isinstance(applied, dict):return None
    plain = lambda x: re.sub(r'\s+', '', str(x or ''))  # 下拉选项的文字读的时候去掉了空白（DROPDOWN_JS）
    out = [f for f in ('city', 'expected_city', 'school') if conditions.get(f) and conditions[f] not in (applied.get(f) or [])]
    out += [f for f in ('enrollment', 'active', 'job_hop') if conditions.get(f) and plain(applied.get(f)) != plain(conditions[f])]
    return out + (['keywords'] if (conditions.get('keywords') or {}).get('words') and not applied.get('keyword') else [])


async def _search(session, conditions):
    """打开找人页（整页跳转 1 次），填条件、点搜索、勾隐藏；返回 (结果数, 跳过的条件)。"""
    _room(session, SEARCH_NAV_NEED)
    page = await _goto(session, SEARCH_URL, SEARCH_PATH, tab=True)  # 12-13 日报：找人页单独一个标签页
    # 12-11 采集：条件区画出来后、清空之前，先读一眼页面留着的条件（_fill_form 里本来就等同一个就绪状态，这里只多读不多点）。
    left = None
    try:
        await _until(page, SEARCH_PATH, FORM_JS, lambda v: isinstance(v, dict) and v.get('ready'))
        left = await _memory(page)
    except Exception as exc:
        log('state', type='liepin_search', step='condition_memory_unread', exception_type=type(exc).__name__)
    session._liepin_applied = None
    skipped = await _fill_checked(session, page, conditions)
    skipped += await _fill_keywords(session, page, conditions)
    await _click(session, page, SEARCH_PATH, [('search.submit', None)])
    await _pause(2.0, .4, 5.0)
    skipped += ['unticked_' + k for k in await _tick_hidden(session, page)]
    await _guard(session, page, SEARCH_PATH)
    result = await _until(page, SEARCH_PATH, RESULT_JS, lambda v: _loaded(v) and type(v.get('total')) is int)
    total = result.get('total') if isinstance(result, dict) else None
    if type(total) is not int:raise _item('猎聘找人结果数读不出来，未读取卡片')
    await _note_memory(session, page, conditions, left)
    return total, skipped


# 12-12 猎聘现场（当天 750 次页面操作 16:08 用完；有记录的 5 批每批搜出 29–30 张卡片，只看 1–5 张，下一批又重新搜索，一次约 19 次页面操作）：
# 上一批的找人列表还开着、还有没看的卡片时，同一岗位的下一批接着看，不再搜索。列表最多用这么久、最多连着做这么多批；只能调小。
LIST_CONTINUE_SECONDS = 1800
LIST_CONTINUE_BATCHES = 3


def finish(session, left):
    """一批首聊结束（执行器调用）：记下这一批的列表上还有几张卡片没看。只记在本批记录里，不碰页面。"""
    state = getattr(session, '_liepin_search', None)
    if isinstance(state, dict):state.update(ended=True, left=left)


def _why_not(session, case_id=None):
    """上一批的找人列表为什么不能接着看（只读、不碰页面）；能接着看返回 None。原因：no_list（没有结束的一批或没搜到人）、other_case（换了岗位）、
    list_done（卡片看完了或没有计数）、too_wide（超过 GOOD_MAX 且还能再收紧，下一批重新搜；高一档刚搜到太少的除外，见 open_list 的 keep_wide）、batches_full（连着做满 LIST_CONTINUE_BATCHES 批）、expired（超过 LIST_CONTINUE_SECONDS）、
    tab_missing（找人标签页不在了或已不在找人页；12-13 前同一标签页读过沟通列表就是这样）。"""
    state = getattr(session, '_liepin_search', None)
    if not isinstance(state, dict) or not state.get('ended') or not state.get('total'):return 'no_list'
    if case_id is not None and state.get('case_id') != case_id:return 'other_case'
    if not state.get('left'):return 'list_done'
    if state['total'] > GOOD_MAX and state.get('level', LEVEL_MAX) < LEVEL_MAX and not state.get('keep_wide'):return 'too_wide'
    if state.get('batches', 1) >= LIST_CONTINUE_BATCHES:return 'batches_full'
    if time.time() - (state.get('started_at') or 0) > LIST_CONTINUE_SECONDS:return 'expired'
    return None if _on(_tab(session) or getattr(session, 'page', None), SEARCH_PATH) else 'tab_missing'


def continuable(session):
    """上一批留下的找人列表还能接着看时返回那个岗位的编号，否则 None（原因见 _why_not）。只读、不碰页面。"""
    return getattr(session, '_liepin_search', None)['case_id'] if _why_not(session) is None else None


def continued(session):
    """这一批是接着上一批的列表看的（没有重新搜索）。"""
    state = getattr(session, '_liepin_search', None)
    return isinstance(state, dict) and state.get('batches', 1) > 1 and not state.get('ended')


def too_few(session):
    """这一批最后一次搜索不到 MIN_RESULTS 人、档位还能再放宽（执行器在批次结束、finish 之前问）：没有可联系的人时不算岗位今天没人，稍后放宽再找。"""
    state = getattr(session, '_liepin_search', None)
    if not isinstance(state, dict) or type(state.get('total')) is not int:return False
    return state['total'] < MIN_RESULTS and state.get('level', LEVEL_MIN) > LEVEL_MIN


def reset(session, case_id=None):
    """新的一批开始前清掉上一批的找人记录（Task 6 在开批时调用）。12-12：这一批还是同一个岗位、上一批的列表还能接着看时留着，由 open_list 接着看。
    12-13 日报：没接着看的原因记在 session._liepin_search_why，open_list 重新搜索时写进 liepin_search 日志。"""
    state = getattr(session, '_liepin_search', None)
    why = _why_not(session, case_id) if case_id is not None else ('no_list' if state is None else 'no_case')
    if why is None:state['resume'] = True;return
    session._liepin_search_why = why
    session._liepin_search = None


def _tab_used(session):
    return _tab(session) is not None and getattr(session, 'page', None) is _tab(session)


async def _continue_list(session, state):
    """接着看上一批留下的列表：切回找人标签页（不跳转），只重读结果数和卡片；结果数变了或读不出来返回空列表（调用方照旧重新搜索，原因记在 _liepin_search_why）。页面级问题照常抛出。"""
    try:
        tab = _tab(session)
        if tab is not None and tab is not session.page:session.page = tab;await _front(tab, SEARCH_PATH)
        page = session.page
        await _guard(session, page, SEARCH_PATH)
        result = await _read(page, SEARCH_PATH, RESULT_JS)
        if not (_loaded(result) and result.get('total') == state.get('total')):
            session._liepin_search_why = 'result_changed' if _loaded(result) and type(result.get('total')) is int else 'unreadable'
            raise _item('猎聘找人结果已经变了')
        cards = await read_cards(session)
        if not cards:session._liepin_search_why = 'unreadable'
        return cards
    except Exception as exc:
        if liepin_jobs._page_level(exc) or isinstance(exc, asyncio.CancelledError):raise
        from .account_execution import ActionBudgetExhausted
        if isinstance(exc, ActionBudgetExhausted):raise
        if getattr(session, '_liepin_search_why', None) not in ('result_changed', 'unreadable'):session._liepin_search_why = 'unreadable'
        log('state', type='liepin_search', step='continue_failed', case_id=state.get('case_id'), why=session._liepin_search_why, exception_type=type(exc).__name__);return []


def _prior_history(case, db=None):
    """本岗位以往几批的搜索：有正式批次的搜索记录（search_run，12-04）就用它（带审阅、通过与各条必须项筛掉的人数，liepin_search_plan.run_history）；
    没有就用以往几批演练的搜索（条件、结果数、没用上的条件），每批最后一次搜索记上这批通过初筛的人数。只取审计里程序自己写的统计，不取候选人资料。"""
    runs = run_history(case, db)
    if runs:return runs
    out = []
    from .case_audit import entries
    for entry in entries(case, db, last=200):
        if entry.get('kind') != 'outreach_rehearsal':continue
        details = entry.get('details') or {};searches = [x for x in details.get('searches') or [] if isinstance(x, dict)]
        passed = sum(1 for p in details.get('people') or [] if ((p or {}).get('screening') or {}).get('outcome') == 'pass')
        for i, x in enumerate(searches):
            out.append({'conditions': x.get('conditions'), 'total': x.get('total'), 'passed': passed if i == len(searches) - 1 else 0, 'skipped': list(x.get('skipped') or [])})
    return out[-HISTORY_LIMIT:]


async def open_list(session, case):
    """定条件、搜索、读第 1 页卡片。条件与结果数存在 session._liepin_search（Task 6 取来写演练记录）。
    同一批里再次进入（关不掉详情后重新进入列表）不再定条件、不再搜索：还在找人页就重读卡片，否则返回空列表结束这一批。"""
    job_id = liepin_readonly._job_identity(case)
    state = getattr(session, '_liepin_search', None)
    if isinstance(state, dict) and state.get('case_id') == case.get('id') and state.pop('resume', None):
        # 12-12：同一岗位的下一批接着看上一批的列表（reset 留下的）。读得出来就不搜索；读不出来照旧重新搜索。
        session._liepin_search_why = None
        cards = await _continue_list(session, state)
        if cards:
            state.update(ended=False, left=None, searches=[], batches=state.get('batches', 1) + 1)
            log('action', type='liepin_search', case_id=case.get('id'), attempt=0, total=state.get('total'), skipped=[], reused=False, continued=True, batches=state['batches'], tab=_tab_used(session))
            return cards
        state = session._liepin_search = None
    if isinstance(state, dict) and state.get('case_id') == case.get('id') and not state.get('ended'):
        if state.get('total') and _on(session.page, SEARCH_PATH):return await read_cards(session)
        log('state', type='liepin_search', step='reentry_without_list', case_id=case.get('id'));return []
    why = getattr(session, '_liepin_search_why', None);session._liepin_search_why = None
    state = session._liepin_search = {'case_id': case.get('id'), 'job_id': job_id, 'searches': [], 'total': None, 'started_at': time.time()}
    history = _prior_history(case, getattr(getattr(session, 'manager', None), 'db', None))  # 12-01：带上本岗位以往几批的搜索，不再每批从零定条件
    for attempt in range(MAX_SEARCHES):
        narrowed = bool(attempt) and state['total'] > 0  # 12-23：上一次超过 GOOD_MAX，这次是收紧重搜；上一次 0 人则是放宽
        skip = lambda reason: log('state', type='liepin_search', step='narrow_skipped', case_id=case.get('id'), reason=reason)
        if attempt:
            try:_room(session, SEARCH_NAV_NEED + DETAIL_NAV_NEED)
            except SourcingError:
                if narrowed:skip('navigation')
                else:log('state', type='liepin_search', step='retry_skipped_budget', case_id=case.get('id'))
                break
            if narrowed and not _action_room(session, RESEARCH_ACTION_NEED):skip('actions');break
        # 12-04 统一找人收窄方案：上一批效果好就沿用那组条件（不问模型）。12-23：结果超过 GOOD_MAX 当批收紧重搜一次，做不成就照读第一次的结果。
        level = next_level(history);few_above = narrower_was_too_few(history, level)
        reused = reusable(case, history, getattr(session.manager, 'db', None)) if not attempt else None
        try:conditions = reused or await plan_search(session.manager, case, history)
        except ScreeningUnavailable:
            if not narrowed:raise
            skip('plan_unavailable');break
        if narrowed and conditions == state['searches'][-1]['conditions']:
            state['level'] = level;skip('same');break  # 已经没有更窄的条件：档位照记，列表可以接着看
        total, skipped = await _search(session, conditions)
        applied = getattr(session, '_liepin_applied', None);missed = _not_applied(conditions, applied)  # 12-22 issue #75：审计另记页面读回的实际条件，与计划值不同就标出来
        base = getattr(conditions, 'years_base', None);raised = {'years_base': base} if base is not None else {}  # 12-23 终审：加工龄之前的值，下次按它定，不会越加越多
        state['searches'].append({'conditions': conditions, 'total': total, 'skipped': skipped})
        state.update(total=total, level=level)
        # 12-13 日报：continued=False 照常写；另记这次是否在找人标签页里搜、上一批的列表为什么没接着看（why，见 _why_not；result_changed／unreadable 来自接着看时的重读）。
        log('action', type='liepin_search', case_id=case.get('id'), attempt=attempt + 1, total=total, skipped=skipped, not_applied=missed, reused=bool(reused), level=level, narrowed=narrowed, continued=False, tab=_tab_used(session), why=why)
        cases = getattr(session.manager, 'cases', None)
        if cases is not None:cases.audit(case, 'search_run', conditions=conditions, total=total, skipped=skipped, applied=applied, not_applied=missed, reused=bool(reused), level=level, narrowed=narrowed, fixed=fixed_fields(case), **raised)
        if 0 < total <= GOOD_MAX:break
        if total and few_above:
            # 12-23 终审：高一档刚搜到太少，不再收紧，就用这份列表，下一批也接着看（_why_not 不算 too_wide）。
            state['keep_wide'] = True
            if not attempt:skip('too_few')
            break
        # 只用本批 plan_search 的输出和读到的结果数（还没初筛，passed 为 0），不取页面上的文字；形状与 run_history 相同。
        history = history + [{'conditions': conditions, 'total': total, 'passed': 0, 'reviewed': 0, 'rejected_by': {}, 'skipped': skipped, 'level': level, **raised}]  # 12-04：本批这次搜索接在批前历史后面（search_run 审计已写，不重读免得重复）
    if not state['total']:return []
    return await read_cards(session)


def parse_cards(raw):
    """页面读到的卡片 → first_contact 用的卡片：contact_label 只有按钮文字是 CONTACTABLE 时才是“打招呼”。没有标识的卡片丢掉，标识重复报错。"""
    cards = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or not item.get('geek_id'):continue
        clip = lambda v: str(v or '').strip()[:CARD_TEXT_LIMIT]
        buttons = [str(b) for b in item.get('buttons') or []]
        contact = '打招呼' if buttons == [CONTACTABLE] else ('、'.join(buttons) or '未展示')
        cards.append({'geek_id': str(item['geek_id']), 'id_source': item.get('id_source') or '', 'platform_label': clip(item.get('platform_label')),
                      'summary': clip(' '.join(x for x in (item.get('detail'), item.get('expect')) if x)), 'work_history': clip(' '.join(item.get('work') or [])),
                      'availability': clip(' '.join(x for x in (item.get('status'), item.get('expect')) if x)) or '当前未展示', 'contact_label': contact})
    ids = [c['geek_id'] for c in cards]
    if len(ids) != len(set(ids)):raise _item('猎聘找人卡片标识重复，不能用于审阅')
    return cards


async def read_cards(session):
    page = session.page
    if not _on(page, SEARCH_PATH):raise _item('当前不在猎聘找人页，未读取卡片')
    raw = await _until(page, SEARCH_PATH, CARDS_JS, lambda v: isinstance(v, list) and len(v) > 0, reads=4)
    cards = parse_cards(raw)
    if isinstance(raw, list) and len(cards) < len(raw):log('state', type='liepin_search', step='cards_without_id', dropped=len(raw) - len(cards))
    return cards


async def verify_list(session, job_id, title):
    """核对还在本岗位这一批的找人结果页上（找人页上没有岗位，按本批记录核对）。"""
    state = getattr(session, '_liepin_search', None)
    if not isinstance(state, dict) or state.get('job_id') != job_id or not _on(getattr(session, 'page', None), SEARCH_PATH):
        raise _item('当前不是本岗位这一批的猎聘找人结果页')
    await _guard(session, session.page, SEARCH_PATH)
    return True


async def _new_tab(session, before):
    """点卡片后等新开的简历标签页；恰好一个才认。返回 (详情页或 None, 新开的全部标签页)。"""
    pages = []
    for _ in range(TAB_WAIT_READS):
        pages = [p for p in list(getattr(session.context, 'pages', []) or []) if id(p) not in before and not p.is_closed()]
        resume = [p for p in pages if _on(p, RESUME_PATH)]
        if len(resume) == 1:return resume[0], pages
        await _pause(.8, .3, 2.0)
    return None, pages


def _res_id(url):
    values = parse_qs(urlparse(url or '').query).get('res_id_encode') or []
    return values[0] if len(values) == 1 and re.fullmatch(r'[A-Za-z0-9_-]{6,80}', values[0]) else None


async def _close_tab(session, page):
    """只关本模块点开的简历详情标签页（不是会话所在标签页、路径是简历详情）；关掉返回 True。"""
    if page is None or page is getattr(session, 'page', None) or liepin_chat.is_chat_page(page):return False
    if page.is_closed():return True
    if not _on(page, RESUME_PATH):return False
    await session._act('close_tab', lambda: page.close())
    return page.is_closed()


async def _close_opened(session, pages):
    """点卡片没得到唯一的简历标签页时，关掉这次点击新开的标签页（不是会话标签页、不是沟通页），不留没人看着的标签页。返回关掉几个。"""
    closed = 0
    for p in pages:
        if p is getattr(session, 'page', None) or liepin_chat.is_chat_page(p) or p.is_closed():continue
        await session._act('close_tab', lambda p=p: p.close())
        closed += p.is_closed()
    return closed


async def open_profile(session, geek_id, job_id, title):
    """点卡片姓名，在新标签页打开简历详情（按 1 次整页跳转计预算），读经历概览存到 session._boss_recommend_detail['overview']。"""
    from .sourcing_platform import ProfileChanged
    await verify_list(session, job_id, title)
    _room(session, DETAIL_NAV_NEED)
    page = session.page
    cards = await read_cards(session)
    index = [i for i, c in enumerate(cards) if c['geek_id'] == geek_id]
    if len(index) != 1:raise ProfileChanged('当前找人结果中未找到这一位，先放下')
    card = cards[index[0]]
    if card['contact_label'] != '打招呼':raise ProfileChanged('这一位已沟通或不可联系，先放下')
    before = {id(p) for p in list(getattr(session.context, 'pages', []) or [])}
    session._boss_recommend_detail = None
    await _click(session, page, SEARCH_PATH, [('search.card', index[0]), ('search.card_name', None)], kind='navigate', expect_row=geek_id)
    detail, opened = await _new_tab(session, before)
    if detail is None:
        closed = await _close_opened(session, opened)
        log('state', type='liepin_profile', step='no_detail_tab', new_tabs=len(opened), closed=closed, same_tab=_on(session.page, RESUME_PATH))
        raise _item('点开后没有出现唯一的简历详情标签页，已关掉这次新开的标签页，先放下这一位')
    session._boss_recommend_detail = {'page': detail, 'geek_id': geek_id, 'overview': None}
    await _guard(session, detail, RESUME_PATH)
    res_id = _res_id(detail.url)
    # fix round 1：不论卡片标识取自 data-tlg-ext 还是行类名，打开的详情网址里的 res_id_encode 都必须与它相同，对不上就关掉、放下（失败即关）。
    if res_id is None or res_id != geek_id:
        log('state', type='liepin_profile', step='identity_mismatch', id_source=card['id_source'], has_res_id=res_id is not None)
        if await _close_tab(session, detail):session._boss_recommend_detail = None
        raise ProfileChanged('打开的简历与卡片对不上，已关闭详情，先放下这一位')
    value = await _until(detail, RESUME_PATH, OVERVIEW_JS, lambda v: isinstance(v, dict) and v.get('ready'))
    await _guard(session, detail, RESUME_PATH)  # 促销弹窗可能在页面画完后才出来
    overview = str((value or {}).get('text') or '')[:OVERVIEW_LIMIT] if isinstance(value, dict) else ''
    session._boss_recommend_detail = {'page': detail, 'geek_id': geek_id, 'res_id_encode': res_id, 'overview': overview}
    log('action', type='liepin_profile_read', found=bool(overview), id_source=card['id_source'], length=len(overview))
    return {**card, 'job_id': job_id, 'receiver_label': card['platform_label'], 'source_channel': 'search'}


async def close_profile(session):
    """关掉本模块点开的简历详情标签页，回到找人页；确认关掉且会话标签页仍在找人页才返回 True。关之前再查一次风险提示和弹窗。"""
    detail = (getattr(session, '_boss_recommend_detail', None) or {}).get('page') if session is not None else None
    if detail is None:return session is not None and _on(getattr(session, 'page', None), SEARCH_PATH)
    if not detail.is_closed() and _on(detail, RESUME_PATH):await _guard(session, detail, RESUME_PATH)
    if not await _close_tab(session, detail):return False
    session._boss_recommend_detail = None
    return _on(session.page, SEARCH_PATH)


async def _wind_down(session, fn):
    """收尾（关掉本模块开的简历标签页、批次结束回沟通页一次）：照常计入页面操作预算，但不被预算拦下（WebSession._budget_exempt，与登录后回原页面相同）。
    暂停、休息、时段的核对照旧（_act 里 can_send 只是不看预算）。终审 Important 2：页面操作用完时不把详情标签页留着、会话停在找人页。"""
    before = getattr(session, '_budget_exempt', False);session._budget_exempt = True
    try:return await fn()
    finally:session._budget_exempt = before


async def close_detail(session):
    """收尾关掉还开着的简历详情标签页（不被页面预算拦下）；关不掉只记日志。演练结束、停止或取消时调用。"""
    detail = (getattr(session, '_boss_recommend_detail', None) or {}).get('page')
    if detail is None:return True
    try:closed = await _wind_down(session, lambda: _close_tab(session, detail))
    except Exception as exc:
        if liepin_jobs._page_level(exc):raise
        log('error', type='liepin_profile', step='close_failed', error_type=type(exc).__name__);return False
    if closed:session._boss_recommend_detail = None
    return closed


async def back_to_chat(session):
    """批次结束回沟通页（收尾：照常计数、不被页面预算拦下）：先关掉还开着的简历标签页，会话标签页不在沟通页时跳回去（最多整页跳转 1 次，跳前再查一次页面）。回到了返回 True。"""
    detail = (getattr(session, '_boss_recommend_detail', None) or {}).get('page')
    if detail is not None and await _wind_down(session, lambda: _close_tab(session, detail)):session._boss_recommend_detail = None
    # fix round 1：回沟通页即本批结束：找人记录留给调用方写演练结果，但不再挡下一批的 open_list（调用方忘了 reset 也不会一直拿到空列表）。
    state = getattr(session, '_liepin_search', None)
    if isinstance(state, dict):state['ended'] = True
    # 12-13 日报：找人页开在单独的标签页里：演练收尾关掉它、切回沟通页标签页，不跳转。
    if _tab(session) is not None:await close_list(session, 'rehearsal_end')
    if liepin_chat.is_chat_page(session.page):return True
    if len([p for p in getattr(session.context, 'pages', []) or [] if liepin_chat.is_chat_page(p)]) == 1:return True
    stuck = await _wind_down(session, lambda: liepin_jobs._back(session))
    from .account_execution import ActionBudgetExhausted
    if isinstance(stuck, ActionBudgetExhausted):raise stuck
    return stuck is None


async def read_greetings(session):
    """只读打招呼语设置页：{'selected': 选中的通用打招呼语或 None, 'by_job': {职位名: 打招呼语}，“按职位设置”读不出来为 None}；读完回沟通页（共 2 次整页跳转）。
    只点“按职位设置”分类标签（只读）；单选、设置、新增、保存一律不点。
    终审 Important 1：演练批次结束时还在找人页就直接从这里去（找人页 → 打招呼语页 → 沟通页，共 2 次），不先回沟通页再来回（多 1 次，一整批就超过每小时 6 次）。"""
    _room(session, GREETING_NAV_NEED)
    await close_detail(session)
    page_level = False;result = {'selected': None, 'by_job': None}
    # 12-13 日报：找人页开在单独的标签页里时，打招呼语页也在那个标签页里打开，读完关掉它、回沟通页标签页（1 次整页跳转，不再跳回沟通页）。
    in_tab = _tab(session) is not None and _chat_tab(session) is not None
    try:
        page = await _goto(session, GREETING_URL, GREETING_PATH, tab=in_tab)
        value = await _until(page, GREETING_PATH, GREETING_JS, lambda v: isinstance(v, dict) and (v.get('sections') or v.get('by_job') is not None))
        value = value if isinstance(value, dict) else {}
        selected = [s for s in value.get('selected') or [] if s]
        result['selected'] = selected[0] if len(selected) == 1 else None
        tabs = value.get('tabs') or []
        if tabs.count(BY_JOB_TAB) == 1:
            i = tabs.index(BY_JOB_TAB)
            if value.get('active') != i:
                await _click(session, page, GREETING_PATH, [('greeting.tab', i)])
                await _pause(1.0, .4, 3.0)
            await _guard(session, page, GREETING_PATH)
            value = await _until(page, GREETING_PATH, GREETING_JS, lambda v: isinstance(v, dict) and v.get('by_job') is not None, reads=4)
            items = value.get('by_job') if isinstance(value, dict) else None
            # fix round 1：读到了“按职位设置”且每条都有职位名和文字才算读到（{} 是读到了、没有设置）；标签或条目读不出来记 None。
            if isinstance(items, list) and all(isinstance(x, dict) and x.get('title') and x.get('text') for x in items):
                result['by_job'] = {str(x['title'])[:80]: str(x['text'])[:500] for x in items}
        log('action', type='liepin_greetings_read', selected=result['selected'] is not None, by_job=None if result['by_job'] is None else len(result['by_job']), by_job_tab=tabs.count(BY_JOB_TAB) == 1)
    except Exception as exc:
        page_level = liepin_jobs._page_level(exc);raise
    finally:
        if page_level:pass
        elif in_tab:await close_list(session, 'rehearsal_end')
        elif not liepin_chat.is_chat_page(session.page):await liepin_jobs._back(session)
    return result


def card_fingerprint(card):
    return hashlib.sha256(json.dumps({k: (card or {}).get(k) for k in ('geek_id', 'platform_label', 'summary', 'availability', 'work_history', 'contact_label')},
                                     sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def greeting_reusable(*_args, **_kwargs):
    """猎聘的打招呼语是平台自己的设置，本批不核对、不写入：总是可复用。"""
    return True


def _outreach_enabled():
    """猎聘适配是否已放开首聊（可写且 outreach_enabled；用例换登记的适配）。"""
    from .sourcing_platform import adapter_for
    try:adapter = adapter_for('liepin')
    except KeyError:return False
    return bool(adapter.writes_enabled and adapter.outreach_enabled)


def _contact(session, require_greeting_proof=False):
    """首聊页面动作（BossRecommendContact 的位置）：liepin_contact.LiepinContact；它用本模块的点击与核对，故在调用时才导入。
    fix round 1：第二道闸——猎聘适配没放开首聊（outreach_enabled=False）时一建就拒绝，与原来的占位一致；主循环本来就不走到这里。"""
    if not _outreach_enabled():raise liepin_readonly.PlatformWriteDisabled(liepin_readonly.NOT_OPENED)
    # 12-02 Task 8 修正轮 1：适配放开首聊后这是人工阶段的第二道闸——首聊开关关着（上线时的状态）同样建不出能点击的开聊对象；开关在调用时读。
    from . import liepin_contact
    if not liepin_contact.LIEPIN_FIRST_CONTACT_AUTO:raise liepin_readonly.PlatformWriteDisabled(liepin_contact.MANUAL_PHASE)
    return liepin_contact.LiepinContact(session, require_greeting_proof)


recommend = SimpleNamespace(
    RECOMMEND_URL=RECOMMEND_URL, BossRecommendContact=_contact,
    open_list=open_list, open_profile=open_profile, verify_list=verify_list, switch_job=liepin_readonly._refuse_async,
    read_cards=read_cards, close_profile=close_profile, greeting_reusable=greeting_reusable,
    job_identity=liepin_readonly._job_identity, card_fingerprint=card_fingerprint, checked_filters=liepin_readonly._refuse,
    read_options=read_options, back_to_chat=back_to_chat, read_greetings=read_greetings, reset=reset, close_detail=close_detail,
    # 12-13：接着看上一批列表的三个入口要登记在这里，执行器只认这份清单（12-12 漏登记，上线后一批都没接上）。
    continuable=continuable, finish=finish, continued=continued, too_few=too_few,
    # 12-13 日报：找人页单独一个标签页；批次结束切回沟通页（park），每轮开工前看一眼或关掉（tend），暂停、休息、时段结束、退出时关掉（close_list）。
    park=park, tend=tend, close_list=close_list, sweep=sweep, tab_problem=tab_problem)
