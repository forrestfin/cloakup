"""BOSS 页面定位登记表与失效检测（11-28 第四批 B 前半）。

11-28 诊断：网站改一个类名，系统看到的只是“列表为空”，接着判成“加载卡住”，自愈用尽就暂停，没人知道是哪个定位坏了。
这里把散落在 boss_chat／boss_recommend／boss_jobs／page_health／boss_contact／boss_resume／boss_requests 里的页面定位集中登记：
名字 → 定位写法、所在页面、用途分类（read 读取类；send 发送类：输入框、会话头部身份核验、确认弹窗按钮）、不变量。
页面脚本里写 @@名字@@，模块加载时由 inject 换成登记的写法（换完与原脚本逐字相同）。

失效检测（observe）：调用方已经确认在这一页、又发现不对（列表为空、读不到卡片、输入框不见了）时，做一次只读 DOM 读取：
页面类型由地址和稳定的页面标志（导航菜单名等文字）确认，掉登录、平台验证时不判断；某项命中 0 个或违背不变量就记 selector_drift。
同一项当天连续 3 次失效（发送类 1 次）由 attention 生成待办，再次看到它正常或到第二天自动关闭。发送类失效按页面级问题暂停任务。
只读：不点击、不跳转、不滚动，不经过 _act，不计入页面操作预算。

读取类定位的自动替换（第四批 Task 3，管理员 11-28 同意）：只限 candidates()（读取类、不守发送前核验或回执、有“至少命中 N 个”的不变量）。
同一项当天连续失效到门槛后，page_advisor.propose_selector 把该页面区域的结构骨架（标签、类名、ARIA 角色、data-* 属性名与子元素个数，不含任何文字和属性值）
和旧写法、不变量送给模型，请它提一个 CSS 写法；程序先查写法本身（长度、字符、不准文字匹配／XPath／脚本），再在页面上只读校验：
页面类型已确认、命中数与不变量相符、命中的每个元素都带着该带的标识（如 data-geekid、岗位 value）、依附它的子项仍能找到。
不同轮次（间隔至少 ROUND_GAP 秒）连续 ROUNDS 轮通过才正式启用：写 selector_override/<名字>（旧写法、新写法、时间），本进程立即换用（页面脚本按新写法重新生成），
进程启动时 load_overrides 读回；任何一轮不通过就作废（每项每天最多提议 DAILY_PROPOSALS 次）。撤销用 revert（工作台 POST /api/selector-overrides/<名字>/revert），本进程立即恢复原写法。
修正轮 1（控制方裁定）：替换不进发布签名与运行时依据（换用不让验收失效、不停账号）；追溯靠 logbook、换用待办、load_overrides 的原写法核对与 revert。
"""
from __future__ import annotations

import asyncio
import json
import re
import time

PAGES = ('chat', 'recommend', 'jobs', 'greeting', 'any')
USES = ('read', 'send')
# BOSS 页面要求人工验证的文字（页面脚本里的正则）；后两句 12-24 现场（issue #86）没认出来。
CHALLENGE_RE = '/请完成安全验证|请完成以下验证|请完成验证|点击按钮进行验证|拖动滑块/'
# never_replace：守着发送前核验或回执的读取类定位（会话行身份、消息方向与正文、候选人标识、简历归属；Task 3 加：推荐卡片称呼（首聊收件人核对与脱敏用）和打招呼按钮；修正轮 1 加：推荐页岗位下拉标签（是点击目标）），第四批 Task 3 的自动替换不得考虑；发送类一律不替换。
# 不变量：evidence=(定位, 属性, 正则) 页面上有这种“有内容”的迹象时才判断（例如有会话 data-id 却一行都匹配不上才算失效，空列表不算）；min／max 命中个数；attr=(属性, 正则) 只数属性符合的；within=另一项的名字，只数在它里面的，它一个都没有时不判断；
# with_label=页面上有这段文字的可见元素时才判断（例如有“发送”按钮时才要求有输入框）。空 dict 表示只集中登记、不单独判断。
# 11-28 Task 1 审阅遗留：列表里有任何非空 data-id 就算“有内容”的迹象（data-id 的写法变了也能判成失效，而不是当成空列表）；会话行本身仍严格要求 数字-数字。
# 已知盲区：这里假定会话列表容器的类名里带“list”（现在是 user-list）；容器和会话行的类名同时改掉时，失效仍会被当成空列表。
CHAT_ROW_EVIDENCE = '[class*="list"] [data-id],.geek-item[data-id]'
REGISTRY = {
    # ---- 沟通页（主页面）----
    'chat.row': {'selector': '.geek-item[data-id]:not(.group-item)', 'page': 'chat', 'use': 'read', 'label': '沟通列表的会话行', 'invariants': {'min': 1, 'attr': ('data-id', r'^[1-9]\d*-\d+$'), 'evidence': (CHAT_ROW_EVIDENCE, 'data-id', r'\S')}, 'never_replace': True},
    'chat.row_any': {'selector': '.geek-item', 'page': 'chat', 'use': 'read', 'label': '沟通列表行（含分组行）', 'invariants': {}, 'never_replace': True},
    'chat.row_name': {'selector': '.geek-name', 'page': 'chat', 'use': 'read', 'label': '会话行里的候选人称呼', 'invariants': {'min': 1, 'within': 'chat.row'}, 'never_replace': True},
    'chat.row_job': {'selector': '.source-job', 'page': 'chat', 'use': 'read', 'label': '会话行里的沟通职位', 'invariants': {'min': 1, 'within': 'chat.row'}, 'never_replace': True},
    'chat.row_unread': {'selector': '[class*=badge],[class*=unread],[class*=red-dot]', 'page': 'chat', 'use': 'read', 'label': '会话行的未读标记', 'invariants': {}},
    # 11-28 四批终审：筛选栏是 FILTER_PROBE_JS 找唯一“全部”叶子（reset_filter 点击）的根，属于点击目标，与岗位下拉标签同样不替换。
    'chat.filter': {'selector': '.chat-message-filter-left', 'page': 'chat', 'use': 'read', 'label': '沟通列表的筛选栏', 'invariants': {'min': 1, 'max': 1}, 'never_replace': True},
    'chat.container': {'selector': '#container', 'page': 'chat', 'use': 'send', 'label': '沟通页主区域（会话头部身份核验用）', 'invariants': {'min': 1, 'max': 1}},
    'chat.header_name': {'selector': '.geek-name,.geek-name-text,[class~="candidate-name"],b,strong', 'page': 'chat', 'use': 'send', 'label': '会话头部的候选人称呼', 'invariants': {}},
    'chat.editor': {'selector': '[contenteditable="true"],textarea', 'page': 'chat', 'use': 'send', 'label': '会话输入框', 'invariants': {'min': 1, 'with_label': '发送'}},
    'chat.editor_rich': {'selector': '[contenteditable="true"]', 'page': 'chat', 'use': 'send', 'label': '会话输入框（可编辑区）', 'invariants': {}},
    'chat.message': {'selector': '.message-item,.item-message', 'page': 'chat', 'use': 'read', 'label': '会话消息', 'invariants': {}, 'never_replace': True},
    'chat.message_system': {'selector': '.item-system,.message-dialog-center', 'page': 'chat', 'use': 'read', 'label': '会话里的系统提示', 'invariants': {}, 'never_replace': True},
    'chat.message_out': {'selector': '.item-myself', 'page': 'chat', 'use': 'read', 'label': '我方发出的消息', 'invariants': {}, 'never_replace': True},
    'chat.message_in': {'selector': '.item-friend', 'page': 'chat', 'use': 'read', 'label': '候选人发来的消息', 'invariants': {}, 'never_replace': True},
    'chat.body_text_content': {'selector': '.text-content', 'page': 'chat', 'use': 'read', 'label': '消息正文（text-content）', 'invariants': {}, 'never_replace': True},
    'chat.body_message_text': {'selector': '.message-text', 'page': 'chat', 'use': 'read', 'label': '消息正文（message-text）', 'invariants': {}, 'never_replace': True},
    'chat.body_message_content': {'selector': '.message-content', 'page': 'chat', 'use': 'read', 'label': '消息正文（message-content）', 'invariants': {}, 'never_replace': True},
    'chat.body_text': {'selector': '.text', 'page': 'chat', 'use': 'read', 'label': '消息正文（text）', 'invariants': {}, 'never_replace': True},
    'chat.attachment': {'selector': 'a[download],.resume-card,.file-card', 'page': 'chat', 'use': 'read', 'label': '消息里的附件', 'invariants': {}, 'never_replace': True},
    'chat.resume_card': {'selector': '.resume-card', 'page': 'chat', 'use': 'read', 'label': '消息里的简历卡片', 'invariants': {}, 'never_replace': True},
    'chat.file_card': {'selector': '.file-card,a[download]', 'page': 'chat', 'use': 'read', 'label': '消息里的文件卡片', 'invariants': {}, 'never_replace': True},
    # ---- 沟通页上的求简历／换电话／换微信（boss_requests）----
    'requests.button': {'selector': 'button,a,[role="button"],[class*="btn"]', 'page': 'chat', 'use': 'send', 'label': '求简历、换电话等按钮及确认按钮', 'invariants': {}},
    'requests.dialog_short': {'selector': '[role="dialog"],.dialog,.modal', 'page': 'chat', 'use': 'send', 'label': '弹窗（排除按钮用）', 'invariants': {}},
    'requests.dialog': {'selector': '[role="dialog"],.dialog,.modal,.dialog-wrap,.dialog-container,.exchange-tooltip', 'page': 'chat', 'use': 'send', 'label': '确认弹窗（exchange-tooltip 是求简历、换电话按钮旁的确认小框）', 'invariants': {}},
    'requests.card': {'selector': '.card,.exchange-card,.phone-card,.wechat-card,.resume-card', 'page': 'chat', 'use': 'read', 'label': '交换请求卡片', 'invariants': {}, 'never_replace': True},
    'requests.message_text': {'selector': '.text-content,.message-text', 'page': 'chat', 'use': 'read', 'label': '普通文字消息', 'invariants': {}, 'never_replace': True},
    # ---- 推荐牛人页（内嵌页 /web/frame/recommend/）----
    'recommend.job_switch': {'selector': '.job-selecter-wrap .ui-dropmenu-label', 'page': 'recommend', 'use': 'read', 'label': '推荐页岗位下拉', 'invariants': {'min': 1, 'max': 1}, 'never_replace': True},
    'recommend.job_option': {'selector': '.job-selecter-wrap li.job-item', 'page': 'recommend', 'use': 'read', 'label': '推荐页岗位下拉选项', 'invariants': {'min': 1, 'attr': ('value', r'^[A-Za-z0-9_~-]{6,80}$')}},
    'recommend.job_option_label': {'selector': 'span.label', 'page': 'recommend', 'use': 'read', 'label': '岗位下拉选项文字', 'invariants': {}},
    'recommend.card_wrap': {'selector': '.candidate-card-wrap', 'page': 'recommend', 'use': 'read', 'label': '推荐卡片外框', 'invariants': {}},
    'recommend.card': {'selector': '.candidate-card-wrap .card-inner[data-geekid]', 'page': 'recommend', 'use': 'read', 'label': '推荐卡片', 'invariants': {'min': 1, 'attr': ('data-geekid', r'.'), 'evidence': ('[data-geekid]', 'data-geekid', r'.')}},
    'recommend.card_base': {'selector': '.base-info > span', 'page': 'recommend', 'use': 'read', 'label': '推荐卡片基本信息', 'invariants': {}},
    'recommend.card_name': {'selector': '.name', 'page': 'recommend', 'use': 'read', 'label': '推荐卡片上的称呼', 'invariants': {'min': 1, 'within': 'recommend.card_wrap'}, 'never_replace': True},
    'recommend.card_desc': {'selector': '.geek-desc .content', 'page': 'recommend', 'use': 'read', 'label': '推荐卡片优势描述', 'invariants': {}},
    'recommend.card_expect': {'selector': '.expect-wrap .content', 'page': 'recommend', 'use': 'read', 'label': '推荐卡片期望', 'invariants': {}},
    'recommend.card_work': {'selector': '.work-exps', 'page': 'recommend', 'use': 'read', 'label': '推荐卡片工作经历', 'invariants': {}},
    'recommend.card_button': {'selector': '.button-list button', 'page': 'recommend', 'use': 'read', 'label': '推荐卡片上的打招呼按钮', 'invariants': {'min': 1, 'within': 'recommend.card_wrap'}, 'never_replace': True},
    'recommend.geek_owner': {'selector': '[data-geekid]', 'page': 'recommend', 'use': 'read', 'label': '带候选人标识的卡片', 'invariants': {}, 'never_replace': True},
    'recommend.filter_option': {'selector': '.option', 'page': 'recommend', 'use': 'read', 'label': '推荐筛选项', 'invariants': {}},
    'recommend.filter_option_active': {'selector': '.option.active', 'page': 'recommend', 'use': 'read', 'label': '已选中的推荐筛选项', 'invariants': {}},
    # ---- 职位管理页（内嵌页 /web/frame/job_v2/list）----
    'jobs.row': {'selector': 'ul.job-list-content > li.job-item-container', 'page': 'jobs', 'use': 'read', 'label': '职位管理列表行', 'invariants': {'min': 1}},
    'jobs.row_title': {'selector': '.job-name', 'page': 'jobs', 'use': 'read', 'label': '职位管理行里的岗位名', 'invariants': {'min': 1, 'within': 'jobs.row'}},
    'jobs.row_labels': {'selector': '.info-labels .divider-label-text', 'page': 'jobs', 'use': 'read', 'label': '职位管理行里的标签', 'invariants': {}},
    'jobs.row_status': {'selector': '.job-status-wrapper .status-box', 'page': 'jobs', 'use': 'read', 'label': '职位管理行里的状态', 'invariants': {}},
    'jobs.pager': {'selector': '[class*="pagination"],[class*="pager"]', 'page': 'jobs', 'use': 'read', 'label': '职位管理分页', 'invariants': {}},
    # ---- 招呼语设置页（内嵌页 /web/frame/info/set/greeting）----
    'greeting.enabled': {'selector': '.greeting-header .ui-switch.ui-switch-checked', 'page': 'greeting', 'use': 'read', 'label': '招呼语总开关（已开启）', 'invariants': {}},
    'greeting.job_row': {'selector': '.job-content', 'page': 'greeting', 'use': 'read', 'label': '按职位设置的招呼语行', 'invariants': {}},
    'greeting.job_name': {'selector': '.job-name span', 'page': 'greeting', 'use': 'read', 'label': '招呼语行里的岗位名', 'invariants': {}},
    'greeting.job_text': {'selector': '.job-greeting', 'page': 'greeting', 'use': 'read', 'label': '招呼语行里的正文', 'invariants': {}},
    'greeting.job_radio': {'selector': '.dialog-wrap .radio-group label', 'page': 'greeting', 'use': 'send', 'label': '保存招呼语弹窗里的岗位选项', 'invariants': {}},
        # ---- 简历预览与采集（沟通页上打开的简历弹层）----
    'resume.preview': {'selector': '.resume-dialog,.resume-preview,.file-preview,[role="dialog"]', 'page': 'chat', 'use': 'read', 'label': '附件简历预览弹层', 'invariants': {}, 'never_replace': True},
    'resume.preview_button': {'selector': 'button,a,[role="button"]', 'page': 'chat', 'use': 'read', 'label': '简历预览里的下载按钮', 'invariants': {}},
    'resume.dialog': {'selector': '.resume-dialog,.geek-resume,.resume-content,.online-resume,.resume-container,.resume-detail,.resume-box', 'page': 'chat', 'use': 'read', 'label': '在线简历弹层', 'invariants': {}, 'never_replace': True},
    'chat.row_raw': {'selector': '.geek-item[data-id]', 'page': 'chat', 'use': 'read', 'label': '沟通列表行（诊断用，含分组行）', 'invariants': {}},
    'consent.button': {'selector': 'button,a,[role="button"],[class*="btn"]', 'page': 'chat', 'use': 'send', 'label': '交换微信／电话申请的同意按钮', 'invariants': {}},
    'greeting.edit_icon': {'selector': '.icon-edit,.edit-icon,.edit-btn,.iboss-edit', 'page': 'greeting', 'use': 'send', 'label': '招呼语行里的编辑图标', 'invariants': {}},
    'greeting.row_control': {'selector': 'button,a,i,span,[role=button]', 'page': 'greeting', 'use': 'send', 'label': '招呼语行里的编辑入口', 'invariants': {}},
    # ---- 跨页面 ----
    'areas.candidate': {'selector': '.geek-item,.chat-conversation,.message-item,.chat-message-list,.candidate-card-wrap,[data-geekid]', 'page': 'any', 'use': 'read', 'label': '候选人区域（风险提示与菜单识别时排除）', 'invariants': {}},
    'nav.dialogs': {'selector': '[role="dialog"],[aria-modal="true"],[class*="dialog"],[class*="popup"],[class*="modal"],[class*="popover"],[class*="tooltip"]', 'page': 'any', 'use': 'read', 'label': '弹窗与浮层（菜单识别时排除）', 'invariants': {}},
}

# 页面类型的确认依据：地址路径（主页面或内嵌页自己的 location.pathname）+ 页面文字够长 + 稳定的页面标志文字（至少 need 个）。
LANDMARKS = {
    'chat': {'path': '/web/chat/index', 'texts': ['消息', '沟通', '推荐牛人', '职位管理'], 'need': 2, 'min_text': 200},
    'recommend': {'path': '/web/frame/recommend/', 'texts': ['推荐'], 'need': 1, 'min_text': 200},
    'jobs': {'path': '/web/frame/job_v2/list', 'texts': ['全部'], 'need': 1, 'min_text': 20},
}
PAGE_NAMES = {'chat': '沟通页', 'recommend': '推荐牛人页', 'jobs': '职位管理页', 'greeting': '招呼语设置页', 'any': 'BOSS 页面'}
# 同一项当天连续失效多少次生成待办：读取类 3 次；发送类一次就按页面级问题暂停并出待办。
THRESHOLD = {'read': 3, 'send': 1}
KIND = 'selector_drift'
# 发送类失效要暂停任务：先隔一小会儿再只读复查，最多再读 CONFIRM_READS 次，每次都还缺才算（刚打开会话时输入框可能还没画出来）。
CONFIRM_READS = 2
CONFIRM_WAIT = 1.2
TOKEN = re.compile(r'@@([a-z_]+\.[a-z_]+)@@')
# 由登记项推出的写法（不单独登记，免得两处写法各改各的）：读会话脚本里消息定位带空格的老写法。
DERIVED = {'chat.message_snapshot': lambda: selector('chat.message').replace(',', ', ')}


# 第四批 Task 3：已正式启用的替换写法（名字 → 写法），进程启动时由 load_overrides 读回；_MADE 记 inject 生成的脚本 → 模板，换用时按新写法重新生成。
OVERRIDES = {}
_MADE = {}


def selector(name):
    return DERIVED[name]() if name in DERIVED else OVERRIDES.get(name) or REGISTRY[name]['selector']


def replaceable(name):
    """第四批 Task 3 自动替换只能考虑的登记项：读取类且不守发送前核验或回执。"""
    entry = REGISTRY[name]
    return entry['use'] == 'read' and not entry.get('never_replace')


def inject(js):
    """把脚本里的 @@名字@@ 换成登记的定位写法；名字不在登记表里直接报错（加载时就失败，不会带着坏脚本运行）。"""
    out = TOKEN.sub(lambda m: selector(m.group(1)), js)
    if out != js:_MADE[out] = js
    return out


def chat_row_for(chat_id):
    """某一条会话行的定位（chat_id 由调用方先校验格式）。"""
    return selector('chat.row').replace('[data-id]', '[data-id=' + json.dumps(chat_id) + ']')


def job_option_for(job_id):
    """推荐页岗位下拉里某个岗位的选项（job_id 由调用方先校验格式）。"""
    return selector('recommend.job_option') + '[value="' + job_id + '"]'


# 只读：数命中个数，不点击、不滚动、不改任何值。
DRIFT_JS = r'''((spec)=>{/*selector_drift*/
 const vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const t=((document.body&&document.body.innerText)||'').trim();
 const blocked=!!Array.from(document.querySelectorAll('input[type="password"]')).find(vis)||__CHALLENGE__.test(t);
 const texts=new Set();
 for(const e of document.querySelectorAll('a,li,div,span,button')){if((e.textContent||'').length>12||!vis(e))continue;const s=(e.innerText||'').trim();if(s&&s.length<=12)texts.add(s);}
 const marks=spec.texts.filter(x=>texts.has(x)).length;
 const confirmed=location.pathname.includes(spec.path)&&t.length>=spec.min_text&&!blocked&&marks>=spec.need;
 const out={confirmed,marks,text_len:t.length,blocked,results:{}};
 if(!confirmed)return out;
 const all=s=>{try{return Array.from(document.querySelectorAll(s));}catch(e){return null;}};
 const fits=(nodes,attr)=>{if(!nodes||!attr)return nodes;const re=new RegExp(attr[1]);return nodes.filter(n=>re.test(n.getAttribute(attr[0])||''));};
 for(const item of spec.items){
  if(item.with_label&&!texts.has(item.with_label)){out.results[item.name]={skipped:'no_label'};continue;}
  if(item.evidence&&!(fits(all(item.evidence[0]),[item.evidence[1],item.evidence[2]])||[]).length){out.results[item.name]={skipped:'empty'};continue;}
  let nodes=all(item.selector);
  if(nodes===null){out.results[item.name]={count:-1};continue;}
  if(item.within){const parents=fits(all(item.within.selector),item.within.attr);if(!parents||!parents.length){out.results[item.name]={skipped:'no_parent'};continue;}nodes=nodes.filter(n=>parents.some(p=>p!==n&&p.contains(n)));}
  const total=nodes.length;nodes=fits(nodes,item.attr);
  const res={count:nodes.length};
  if(item.trial){res.total=total;res.root=nodes.some(n=>n===document.body||n===document.documentElement);res.kids={};
   const wraps=item.inside?(all(item.inside)||[]):null,home=n=>wraps?wraps.find(w=>w!==n&&w.contains(n)):n;res.outside=wraps?nodes.filter(n=>!home(n)).length:0;
   for(const k of item.kids){const ks=fits(all(k.selector),k.attr)||[];res.kids[k.name]=nodes.filter(p=>{const box=k.scope==='inside'?home(p):p;return !!box&&ks.some(c=>c!==box&&box.contains(c));}).length;}
   if(item.keys)res.keys=nodes.slice(0,100).map(n=>n.getAttribute(item.keys)||'');}
  out.results[item.name]=res;
 }
 return out;})'''.replace('__CHALLENGE__', CHALLENGE_RE)


def _parent(name):
    """within 的父项：只认符合父项自己不变量（属性）的元素，父项本身失效时子项跳过、不重复报。"""
    attr = REGISTRY[name]['invariants'].get('attr')
    return {'selector': selector(name), 'attr': list(attr) if attr else None}


def expression(page, names):
    """一次只读 evaluate 的表达式：页面标志 + 这些登记项的命中数。"""
    land = LANDMARKS[page]
    items = []
    for name in names:
        entry = REGISTRY[name]
        if entry['page'] != page:raise ValueError('登记项不属于该页面：' + name)
        inv = entry['invariants']
        items.append({'name': name, 'selector': selector(name), 'attr': list(inv['attr']) if inv.get('attr') else None,
                      'within': _parent(inv['within']) if inv.get('within') else None, 'with_label': inv.get('with_label'),
                      'evidence': list(inv['evidence']) if inv.get('evidence') else None})
    spec = {'path': land['path'], 'texts': land['texts'], 'need': land['need'], 'min_text': land['min_text'], 'items': items}
    return '(' + DRIFT_JS + ')(' + json.dumps(spec, ensure_ascii=False) + ')'


def judge(names, result):
    """页面类型未确认返回 None；否则返回 [(名字, 是否正常, 命中数)]，跳过的项（没有父项、没有标志文字）不算。"""
    if not isinstance(result, dict) or not result.get('confirmed'):return None
    verdicts = []
    for name in names:
        seen = (result.get('results') or {}).get(name)
        if not isinstance(seen, dict) or seen.get('skipped'):continue
        inv = REGISTRY[name]['invariants'];count = seen.get('count')
        ok = type(count) is int and count >= max(0, inv.get('min', 0)) and ('max' not in inv or count <= inv['max'])
        verdicts.append((name, ok, count))
    return verdicts


def record(db, name, ok, count=None, now=None):
    """按登记项记当天连续失效次数（数据库 selector_drift，跨重启保留）；正常一次就清零连续次数。返回记录。"""
    now = time.time() if now is None else now
    from .autonomy import day_key
    day = day_key(now)
    try:doc = db.get(KIND, name)
    except FileNotFoundError:doc = None
    if ok:
        if doc and doc.get('streak'):
            doc.update(streak=0, healthy_at=now);db.put(KIND, name, doc)
        return doc
    entry = REGISTRY[name]
    if not doc or doc.get('day') != day:doc = {'id': name, 'name': name, 'day': day, 'streak': 0, 'count': 0, 'first_at': now}
    doc.update(page=entry['page'], use=entry['use'], label=entry['label'], streak=doc.get('streak', 0) + 1, count=doc.get('count', 0) + 1, last_count=count, at=now)
    db.put(KIND, name, doc)
    return doc


def open_drifts(db, now=None):
    """今天连续失效达到门槛、还没恢复的登记项（attention 据此生成待办；第二天或恢复后自然不在里面）。"""
    from .autonomy import day_key
    day = day_key(now)
    try:docs = db.list(KIND)
    except FileNotFoundError:return []
    return [d for d in docs if d.get('day') == day and d.get('name') in REGISTRY and d.get('streak', 0) >= THRESHOLD[REGISTRY[d['name']]['use']]]


async def _verdicts(read, page, names):
    from .logbook import log
    try:result = await read(expression(page, names))
    except Exception as exc:
        log('state', type='selector_drift_check', page=page, result='unreadable', error_type=type(exc).__name__)
        return None
    return judge(names, result)


def _db(session):
    return getattr(getattr(session, 'manager', None), 'db', None)


def mark_healthy(session, names, now=None, keys=None):
    """调用方已用这些定位读到了东西（列表有行、卡片有内容、输入框在）：它们正常，清掉连续失效次数，待办随之关闭。不读页面。"""
    db = _db(session)
    if db is None:return
    for name in names:
        try:
            record(db, name, True, now=now)
            if name in candidates():drop_candidate(db, name, 'original_healthy', now)
        except Exception:pass
    # 修正轮 1：顺带记下这次正常读到的标识样本（候选写法校验时比对）。
    for name, values in (keys or {}).items():
        if name not in SAMPLED:continue
        try:db.put(SAMPLE_KIND, name, {'id': name, 'name': name, 'keys': sorted({str(v) for v in values if v})[:100], 'at': time.time() if now is None else now})
        except Exception:pass


async def observe(session, page, names, read, now=None, llm=None):
    """调用方已在 page 上发现不对时调用：一次只读读取，记 selector_drift；发送类失效抛页面级错误暂停任务。

    read 是调用方现成的只读读取（沟通页 evaluate、内嵌页 _frame_value 等），不经过 _act、不计入页面操作预算。
    读取失败或页面类型没确认（地址不对、还在加载、掉登录、平台验证）时什么都不记，返回 None。"""
    from .logbook import log
    from .pacing import jitter
    verdicts = await _verdicts(read, page, names)
    if verdicts is None:return None
    pending = [n for n, ok, _ in verdicts if not ok and REGISTRY[n]['use'] == 'send']
    for _ in range(CONFIRM_READS):
        if not pending:break
        await asyncio.sleep(jitter(CONFIRM_WAIT))
        again = {n: (ok, count) for n, ok, count in (await _verdicts(read, page, pending) or [])}
        # 复查读不到、页面没确认、或这一项已正常：都不算失效，不暂停。
        cleared = [n for n in pending if again.get(n, (True, None))[0]]
        # 复查看到正常记为正常；复查没能判断的不记（既不算失效也不算恢复）。
        verdicts = [(n, True, again[n][1]) if n in cleared and n in again else (n, ok, c) for n, ok, c in verdicts if n not in cleared or n in again]
        pending = [n for n in pending if n not in cleared]
    db = _db(session);drift = [];streaks = {}
    for name, ok, count in verdicts:
        doc = None
        if db is not None:
            try:doc = record(db, name, ok, count, now)
            except Exception as exc:log('error', type='selector_drift', step='record_failed', name=name, error_type=type(exc).__name__)
        if not ok:
            entry = REGISTRY[name];drift.append(name)
            log('state', type='selector_drift', name=name, page=entry['page'], use=entry['use'], count=count, streak=(doc or {}).get('streak'))
            streaks[name] = (doc or {}).get('streak') or 0
    send = [n for n in drift if REGISTRY[n]['use'] == 'send']
    # 第四批 Task 3：读取类定位失效时提议并校验替换写法（发送类失效时页面马上按页面级问题暂停，不做）；出错只记日志，不影响调用方。
    replaced = {}
    if db is not None and not send:
        for name in [n for n, ok, _ in verdicts if ok and n in candidates()]:
            try:drop_candidate(db, name, 'original_healthy', now)
            except Exception:pass
        for name in [n for n in drift if n in candidates()]:
            try:replaced[name] = 'original_restored' if name in OVERRIDES and await retry_original(db, page, name, read, now) else await candidate_round(session, db, page, name, read, streaks.get(name, 0), now=now, llm=llm)
            except asyncio.CancelledError:raise
            except Exception as exc:log('error', type='selector_candidate', step='failed', name=name, error_type=type(exc).__name__)
    if send:
        from .sourcing import SourcingError
        log('state', type='selector_drift_pause', actor='executor', reason='send_selector_drift', page=page, names=send)
        labels = '、'.join('「' + REGISTRY[n]['label'] + '」' for n in send)
        raise SourcingError('BOSS 页面结构可能变了：' + PAGE_NAMES[page] + '上找不到发送用的' + labels + '，为免发错人已按页面问题暂停任务；未输入、未发送',
                            error_level='page', error_code='page_changed')
    return {'confirmed': True, 'drift': drift, 'healthy': [n for n, ok, _ in verdicts if ok], **({'replacement': replaced} if replaced else {})}


# ---- 第四批 Task 3：读取类定位的候选替换 ----
OVERRIDE_KIND = 'selector_override'
CANDIDATE_KIND = 'selector_candidate'
ROUNDS = 3  # 连续通过几轮只读校验才正式启用（管理员 11-28）
ROUND_GAP = 180  # 两轮之间至少隔这么久（不同的执行轮次，不是同一时刻读两遍）
DAILY_PROPOSALS = 2  # 每项每天最多请模型提议几次
SELECTOR_MAX = 200
MAX_MATCH = 200  # 候选写法命中太多元素（像“所有 div”）不算
# 写法只许 CSS 的标签、类名、属性、组合符与伪类；不许单引号、反斜杠、花括号、分号、斜杠等（页面脚本把写法放在单引号字符串里），不许文字匹配、XPath、脚本。
CSS_CHARS = re.compile(r'^[A-Za-z0-9_\-.#\[\]="> +~:()*,^$|]+$')
CSS_BANNED = re.compile(r':has-text|text=|xpath|javascript|@@|:contains', re.I)
SAMPLE_KIND = 'selector_sample'
# 修正轮 2：管理员撤销过的写法（selector_rejected/<名字>）：登记写法没改之前不再请模型提议这一项，撤销过的写法也绝不再用。
REJECTED_KIND = 'selector_rejected'
# 修正轮 1：替换写法读出的标识要与上次正常读到的有交集（只存标识本身，只在本机）：推荐卡片 data-geekid、推荐页岗位下拉的岗位 value。
SAMPLED = {'recommend.card': 'data-geekid', 'recommend.job_option': 'value'}
# 修正轮 1：读取时依赖的关系（与 CARDS_JS 读卡片的方式一致）：卡片在卡片外框里，卡片里有称呼（self），外框里有打招呼按钮（inside）。
TRIAL = {'recommend.card': {'inside': 'recommend.card_wrap', 'contains': (('recommend.card_name', 'self'), ('recommend.card_button', 'inside'))}}


def candidates():
    """可以自动替换的登记项（只看 REGISTRY）：读取类、不守发送前核验或回执，且有“至少命中 N 个”的不变量（否则无从校验）。"""
    return [n for n, e in REGISTRY.items() if replaceable(n) and e['invariants'].get('min', 0) >= 1]


def safe_css(css, name=None):
    """模型给的写法本身是否可用：返回清理后的写法或 None。"""
    if not isinstance(css, str):return None
    css = css.strip()
    if not css or len(css) > SELECTOR_MAX or not CSS_CHARS.match(css) or CSS_BANNED.search(css):return None
    if not re.search(r'[.\[#]', css):return None  # 只写标签名（div、li）太宽
    if css.count('(') != css.count(')') or css.count('[') != css.count(']') or css.count('"') % 2:return None
    if name is not None and css in (REGISTRY[name]['selector'], selector(name)):return None
    return css


def rebind():
    """换上或撤下替换写法后，把各模块里由 inject 生成的页面脚本按当前写法重新生成（只换值，脚本其余部分逐字不变）。"""
    import sys
    package = __name__.rsplit('.', 1)[0]
    changed = 0
    for module_name, module in list(sys.modules.items()):
        if module is None or not (module_name == package or module_name.startswith(package + '.')):continue
        for attr, value in list(vars(module).items()):
            if isinstance(value, str) and value in _MADE:
                fresh = inject(_MADE[value])
                if fresh != value:setattr(module, attr, fresh);changed += 1
    return changed


def overrides():
    """当前生效的替换（名字 → 写法）；只用于本机查看与测试，不进发布签名（修正轮 1 裁定）。"""
    return dict(sorted(OVERRIDES.items()))


def load_overrides(db):
    """进程启动时读回已启用的替换。登记项已不可替换、原写法在代码里改过（维护者已更新）、写法不合格的记录不用。"""
    from .logbook import log
    loaded = {}
    try:docs = db.list(OVERRIDE_KIND)
    except FileNotFoundError:docs = []
    for doc in docs:
        name = doc.get('name')
        if name not in REGISTRY or name not in candidates():continue
        if doc.get('original') != REGISTRY[name]['selector'] or not safe_css(doc.get('new')) or doc.get('new') == REGISTRY[name]['selector']:
            log('state', type='selector_override', step='ignored', name=name, reason='stale_or_invalid');continue
        loaded[name] = doc['new']
    OVERRIDES.clear();OVERRIDES.update(loaded);rebind()
    if loaded:log('state', type='selector_override', step='loaded', names=sorted(loaded))
    return overrides()


def trial_expression(page, name, css):
    """一次只读 evaluate：用候选写法数命中个数、带标识的个数、是否命中整页，以及依附它的子项在候选元素里能找到几个。"""
    entry = REGISTRY[name];inv = entry['invariants'];land = LANDMARKS[page]
    if entry['page'] != page:raise ValueError('登记项不属于该页面：' + name)
    extra = TRIAL.get(name, {})
    kids = [{'name': k, 'selector': selector(k), 'attr': list(e['invariants']['attr']) if e['invariants'].get('attr') else None, 'scope': 'self'}
            for k, e in REGISTRY.items() if e['invariants'].get('within') == name]
    kids += [{'name': k, 'selector': selector(k), 'attr': None, 'scope': scope} for k, scope in extra.get('contains', ())]
    item = {'name': name, 'selector': css, 'attr': list(inv['attr']) if inv.get('attr') else None, 'within': _parent(inv['within']) if inv.get('within') else None,
            'with_label': inv.get('with_label'), 'evidence': list(inv['evidence']) if inv.get('evidence') else None, 'trial': True, 'kids': kids,
            'inside': selector(extra['inside']) if extra.get('inside') else None, 'keys': SAMPLED.get(name)}
    spec = {'path': land['path'], 'texts': land['texts'], 'need': land['need'], 'min_text': land['min_text'], 'items': [item]}
    return '(' + DRIFT_JS + ')(' + json.dumps(spec, ensure_ascii=False) + ')'


def trial_verdict(name, result, known=None):
    """None：这一轮不算（页面没确认、没有内容迹象、没有父项）；否则 (是否通过, 原因)。known 是上次正常读到的标识样本（有就要求有交集）。"""
    if not isinstance(result, dict) or not result.get('confirmed'):return None
    seen = (result.get('results') or {}).get(name)
    if not isinstance(seen, dict) or seen.get('skipped'):return None
    inv = REGISTRY[name]['invariants'];count = seen.get('count');total = seen.get('total')
    if type(count) is not int or count < 0:return False, 'invalid_selector'
    if count < inv.get('min', 0):return False, 'too_few'
    if 'max' in inv and count > inv['max']:return False, 'too_many'
    if type(total) is not int or total > MAX_MATCH:return False, 'too_broad'
    if total != count:return False, 'key_mismatch'  # 命中的元素有的不带该带的标识（如 data-geekid、岗位 value）
    keys = seen.get('keys')
    if isinstance(keys, list) and len(set(map(str, keys))) != len(keys):return False, 'keys_not_unique'  # 11-28 四批终审：同一张卡被命中两次（嵌套写法）
    if seen.get('root'):return False, 'too_broad'
    if seen.get('outside'):return False, 'outside_parent'  # 修正轮 1：推荐卡片必须在卡片外框里（CARDS_JS 从外框读打招呼按钮）
    for kid, found in (seen.get('kids') or {}).items():
        if kid in REGISTRY and (type(found) is not int or found < count):return False, 'children_missing'  # 每个命中都要找得到读取时依赖的子项
    if known and isinstance(keys, list) and not set(map(str, keys)) & set(known):return False, 'keys_unfamiliar'
    return True, 'ok'


def _rejected(db, name):
    """撤销记录；登记写法已改（维护者更新过）就不再适用，返回 {}。"""
    try:doc = db.get(REJECTED_KIND, name)
    except FileNotFoundError:return {}
    return doc if doc.get('original') == REGISTRY[name]['selector'] else {}


def suppressed(db, name):
    """管理员撤销过、登记写法还没改：不再自动提议这一项（失效待办照常保留，交给人处理）。"""
    return bool(_rejected(db, name).get('suppress', True)) if _rejected(db, name) else False


def refused(db, name, css):
    """这个写法管理员撤销过（登记写法没改之前一直拒收）。"""
    return css in (_rejected(db, name).get('rejected') or [])


def sample(db, name):
    """上次用这一项正常读到的标识样本（只有 data-geekid／岗位 value，只存本机）；没有返回 None。"""
    try:return (db.get(SAMPLE_KIND, name).get('keys') or None)
    except FileNotFoundError:return None


def revert(db, name):
    """撤销一项自动换用：删除替换记录，本进程立即恢复原写法（不用改数据库；工作台 POST /api/selector-overrides/<名字>/revert）。"""
    from .logbook import log
    if name not in REGISTRY:raise KeyError(name)
    try:css = db.get(OVERRIDE_KIND, name).get('new')
    except FileNotFoundError:css = OVERRIDES.get(name)
    # 修正轮 2：记下被撤销的写法，登记写法没改之前不再自动提议（否则原写法仍失效时，模型多半提同一个写法、3 轮后又换回去）。
    original = REGISTRY[name]['selector']
    try:doc = db.get(REJECTED_KIND, name)
    except FileNotFoundError:doc = {}
    if doc.get('original') != original:doc = {}
    rejected = list(dict.fromkeys((doc.get('rejected') or []) + ([css] if css else [])))[-20:]
    db.put(REJECTED_KIND, name, {'id': name, 'name': name, 'original': original, 'rejected': rejected, 'suppress': True, 'at': time.time()})
    deleted = bool(db.delete(OVERRIDE_KIND, name))
    OVERRIDES.pop(name, None);rebind()
    drop_candidate(db, name, 'reverted')
    log('state', type='selector_override', step='reverted', actor='admin', reason='admin_revert', name=name, deleted=deleted)
    return {'name': name, 'reverted': deleted, 'selector': selector(name)}


def _candidate_doc(db, name, day):
    try:doc = db.get(CANDIDATE_KIND, name)
    except FileNotFoundError:doc = {'id': name, 'name': name}
    if doc.get('day') != day:doc.update(day=day, proposals=0)
    return doc


def drop_candidate(db, name, why, now=None):
    """作废还在观察期的候选（原写法又正常了、校验没通过）。之后可以重新提议（每天上限不变）。"""
    from .logbook import log
    try:doc = db.get(CANDIDATE_KIND, name)
    except FileNotFoundError:return False
    if not doc.get('candidate'):return False
    css = doc['candidate']
    doc.update(candidate=None, passes=0, last_round_at=None, dropped_at=time.time() if now is None else now, dropped_why=why)
    db.put(CANDIDATE_KIND, name, doc)
    log('state', type='selector_candidate', step='discarded', name=name, page=REGISTRY[name]['page'], selector=css, why=why)
    return True


def _still(db, name, css):
    """11-28 四批终审：等模型或只读校验期间管理员可能撤销、原写法可能恢复：数据库里的候选仍是这个写法、没被撤销压住、没被拒收才继续。"""
    try:stored = db.get(CANDIDATE_KIND, name).get('candidate')
    except FileNotFoundError:stored = None
    return stored == css and not suppressed(db, name) and not refused(db, name, css)


async def retry_original(db, page, name, read, now=None):
    """11-28 四批终审：换用的写法又失效时，用登记的原写法只读校验一次；通过就自动撤下换用（执行器撤下，不算管理员撤销），返回 True。"""
    from .logbook import log
    original = REGISTRY[name]['selector']
    try:verdict = trial_verdict(name, await read(trial_expression(page, name, original)), sample(db, name))
    except Exception as exc:
        log('state', type='selector_override', step='retry_unreadable', name=name, error_type=type(exc).__name__);return False
    if not verdict or not verdict[0] or name not in OVERRIDES:return False
    old = OVERRIDES.pop(name);db.delete(OVERRIDE_KIND, name);rebind()
    drop_candidate(db, name, 'original_healthy', now)
    record(db, name, True, now=now)  # 原写法又能找到了：失效待办与“已自动更新”提示随之关闭
    log('state', type='selector_override', step='restored', actor='executor', reason='original_healthy_again', name=name, page=page, old=old, new=original)
    return True


async def candidate_round(session, db, page, name, read, streak, now=None, llm=None):
    """name 在这一次已确认的页面上仍失效时调用一次：没有候选就（够门槛、没超每天次数时）请模型提议，再做一轮只读校验。

    返回 proposed_failed／discarded／passed／adopted／skipped／stopped。校验读不到或这一轮不算时不计数，也不作废。
    stopped（11-28 四批终审）：等模型或校验期间管理员撤销了、候选被作废或换了：放下这一轮，不写回候选、不换用。"""
    from .autonomy import day_key
    from .logbook import log
    now = time.time() if now is None else now
    doc = _candidate_doc(db, name, day_key(now));entry = REGISTRY[name]
    css = doc.get('candidate')
    if css:
        if suppressed(db, name) or refused(db, name, css):
            drop_candidate(db, name, 'reverted', now);return 'stopped'
        if now - (doc.get('last_round_at') or 0) < ROUND_GAP:return 'skipped'
    else:
        manager = getattr(session, 'manager', None)
        if streak < THRESHOLD['read'] or doc.get('proposals', 0) >= DAILY_PROPOSALS or suppressed(db, name):return 'skipped'
        if llm is None and not callable(getattr(manager, 'model_client', None)):return 'skipped'
        doc.update(proposals=doc.get('proposals', 0) + 1, proposed_at=now);db.put(CANDIDATE_KIND, name, doc)
        from .page_advisor import propose_selector
        css = safe_css(await propose_selector(manager, read, page, name, llm=llm), name)
        if suppressed(db, name) or not _still(db, name, None):
            log('state', type='selector_candidate', step='stopped', name=name, page=page, why='reverted_meanwhile');return 'stopped'
        if css and refused(db, name, css):
            log('state', type='selector_candidate', step='refused', name=name, page=page, selector=css);css = None
        if not css:
            log('state', type='selector_candidate', step='no_proposal', name=name, page=page, proposals=doc['proposals']);return 'proposed_failed'
        doc.update(candidate=css, passes=0, last_round_at=None, old=selector(name));db.put(CANDIDATE_KIND, name, doc)
        log('state', type='selector_candidate', step='proposed', name=name, page=page, old=selector(name), selector=css, proposals=doc['proposals'])
    try:verdict = trial_verdict(name, await read(trial_expression(page, name, css)), sample(db, name))
    except Exception as exc:
        log('state', type='selector_candidate', step='unreadable', name=name, error_type=type(exc).__name__);verdict = None
    # 11-28 四批终审：校验读取期间候选可能已被撤销或作废：重新读一遍数据库里的候选，不对就放下，不写回。
    if not _still(db, name, css):
        log('state', type='selector_candidate', step='stopped', name=name, page=page, selector=css, why='changed_meanwhile');return 'stopped'
    if verdict is None:
        db.put(CANDIDATE_KIND, name, doc);return 'skipped'
    ok, why = verdict
    if not ok:
        db.put(CANDIDATE_KIND, name, doc);drop_candidate(db, name, why, now);return 'discarded'
    doc.update(passes=doc.get('passes', 0) + 1, last_round_at=now)
    log('state', type='selector_candidate', step='round_passed', name=name, page=page, selector=css, passes=doc['passes'])
    if doc['passes'] < ROUNDS:
        db.put(CANDIDATE_KIND, name, doc);return 'passed'
    if not _still(db, name, css):return 'stopped'
    old = selector(name)
    db.put(OVERRIDE_KIND, name, {'id': name, 'name': name, 'page': entry['page'], 'label': entry['label'], 'original': entry['selector'], 'old': old, 'new': css, 'at': now, 'rounds': doc['passes']})
    OVERRIDES[name] = css;rebind()
    doc.update(candidate=None, passes=0, last_round_at=None, adopted_at=now);db.put(CANDIDATE_KIND, name, doc)
    record(db, name, True, now=now)  # 这一项又能找到了：“页面结构可能变了”待办随之关闭
    log('state', type='selector_override', step='adopted', actor='executor', reason='validated_rounds', name=name, page=entry['page'], old=old, new=css, rounds=ROUNDS)
    return 'adopted'


def adopted(db):
    """已正式启用的替换记录（attention 据此生成提示待办；删除记录后提示自动关闭）。"""
    try:docs = db.list(OVERRIDE_KIND)
    except FileNotFoundError:return []
    # 11-28 四批终审：只列真正生效的（已读回、与生效写法相同），“已自动更新”待办不提未生效的记录。
    return [d for d in docs if d.get('name') in REGISTRY and d.get('new') and OVERRIDES.get(d['name']) == d['new']]
