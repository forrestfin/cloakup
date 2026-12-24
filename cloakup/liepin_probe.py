"""猎聘页面骨架采集（11-30 猎聘外联演练 Task 1）：管理员经 noVNC 手动打开猎聘页面，这里只读记下每个 h.liepin.com 标签页的结构，供后续写定位。

只读：每个标签页只用 read_dom 读一次 SKELETON_JS；不跳转、不刷新、不点击、不输入、不滚动。
留下的只有标签名、类名、data-* 属性名（不含值）、子元素数和层级；文字只留 UI_VOCAB 里的固定界面用词，链接只留路径（不留查询串和锚点，路径里的平台标识换成 :id），
不留页面标题和属性值；除下面的选项文字外不留其他页面文字。
12-23 例外（猎聘搜索先收紧 Task 6）：只在找人页，条件区和弹层（OPTION_AREAS）里的节点另记 option＝自身的短文字（最多 OPTION_MAX 字，用来登记行业、当前职位、其他城市的选项）。不记的：
结果列表、登记的简历与卡片定位、年龄和性别区域（与允许区域重叠时以不记为准）；input／textarea／contenteditable 和 antd 的输入镜像节点；
没有画出来的弹层（收起、关掉、隐藏）；里面有登记的简历或卡片定位、或标题是开聊弹窗、推荐窗的弹层；
浮层（popover）按整页判断、不逐个认归属：要条件区有打开着的触发节点、且结果列表上没有，否则都不记；
.ant-modal 和条件区外的城市弹层里，有某段文字整个等于结果卡片上的称呼或单位时（只是包含不算），整个弹层。
残余风险：画出来的、认不出类名和标题、也没有整段等于称呼或单位的文字的弹窗，里面的短文字仍会被记下。
只有管理员点的采集（probe）带选项文字，系统自己记骨架不带。
深度上限 MAX_DEPTH，节点上限 MAX_NODES，碰到上限的页记 truncated。
入口 POST /api/platform-probe 只给管理员（带 token），且只在猎聘任务暂停或停止、执行器不在运行或只在待机、猎聘浏览器开着时可用（blocker）。
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from .dom_reader import read_dom
from .liepin_adapter import LIEPIN
from .liepin_selectors import CONTACT_DIALOG_TITLE, CONTACT_RECOMMEND_TITLE_HEAD, CONTACT_RECOMMEND_TITLE_PART, LANDMARKS, inject

HOST = 'h.liepin.com'
# 11-30 上线现场：深度 14 截断了真实页面，控制方裁定深度 40、节点 8000；碰到任一上限，该页记 truncated。
MAX_DEPTH, MAX_NODES, MAX_LINKS = 40, 8000, 300
# 固定界面用词（按钮、表单标签、筛选项）；页面文字去掉空白后与其中一个完全相同才记下。只能放界面用词，不放岗位或行业的词。
UI_VOCAB = ('立即沟通', '继续沟通', '立即开聊', '搜索', '关键词', '职位名称', '公司名称', '城市', '工作年限', '学历', '隐藏已沟通', '下一页',
            '职位描述', '任职要求', '打招呼语', '查看简历', '关闭', '全部', '任意',
            # 12-06 采集“索要简历”点击前后的会话页（管理员第一次亲手点）：会话页工具栏与卡片类消息的固定界面用词。
            '索要简历', '索要附件', '附件简历', '索要手机', '索要微信', '交换电话', '交换微信', '发送', '已发送', '已读', '未读', '简历', '同意', '拒绝', '取消', '确定')
# 页面粗分类：只看网址路径，按顺序第一个命中的为准。
KINDS = (('home', re.compile(r'^/(mainpage/show/?)?$')), ('chat', re.compile(r'^/im/')), ('search', re.compile(r'search', re.I)),
         ('resume', re.compile(r'resume', re.I)), ('job', re.compile(r'job', re.I)))

# 12-23 找人页的选项文字：只在 SEARCH_PATH、只在 OPTION_AREAS 之内记，OPTION_BANNED 之内（含年龄、性别区域）不记。
SEARCH_PATH, OPTION_MAX = LANDMARKS['search']['path'], 20
OPTION_POPUPS = '.ant-modal,.ant-popover,.ant-select-dropdown,.antd-lp-city'
OPTION_AREAS = '.search-filter,' + OPTION_POPUPS
# 简历、候选人卡片、开聊弹窗的登记定位：节点命中就不记；弹层里面有任何一个，整个弹层不记（旁边的称呼、标题也算）。
PEOPLE_MARKS = inject('@@resume.root@@,@@resume.section@@,@@resume.skip@@,@@search.card@@,@@search.card_personal@@,@@search.card_name@@,@@search.card_detail@@,@@search.card_expect@@,@@search.card_status@@,@@contact.greeting@@')
OPTION_BANNED = inject('.result-list,.age-box,.sexSelectStyle,@@search.age@@,@@search.gender@@,.ant-select-dropdown-hidden,.ant-popover-hidden,.ant-select-selection-search-mirror,') + PEOPLE_MARKS
# 年龄、性别的下拉挂在 body 上、认不出属于谁：这两处有下拉开着时，任何下拉都不记。
OPTION_PRIVATE_OPEN = '.sexSelectStyle.ant-select-open,.age-box .ant-select-open'
# 浮层挂在 body 上，认不出是哪个节点打开的，只能按整页判断（antd 在触发节点上加 .ant-popover-open）：条件区有打开着的、结果列表上没有，才记页面上的浮层；否则一个都不记。
POPOVER_FORM, POPOVER_LIST = '.search-filter .ant-popover-open', '.result-list .ant-popover-open'
# 结果卡片上的称呼和单位（单位是个人信息块之后各段经历里 p 的第一段文字）：只在页面里拿来比对，不输出。
CARD_PARTS = {name: inject('@@search.' + name + '@@') for name in ('card', 'card_name_text', 'card_personal', 'card_bottom')}

# 节点：d 层级（body 为 0）、tag、cls 类名、data 的 data-* 属性名、n 子元素数、text 自身文字或 placeholder／aria-label／title 恰为界面用词时才有；
# option 只按上面的范围记（opt 为 null 表示这一页不记）。
SKELETON_JS = r'''((vocab,maxDepth,maxNodes,maxLinks,opt)=>{const V=new Set(vocab),seen=new Set(),links=new Set(),nodes=[];let cut=false;
 const word=s=>{const t=String(s||'').replace(/\s+/g,'');if(t&&V.has(t)){seen.add(t);return t}return null};
 const otherDialog=e=>Array.from(e.querySelectorAll('.ant-modal-title')).some(h=>{const t=String(h.textContent||'').replace(/\s+/g,'');
  return t===opt.contact||(t.startsWith(opt.head)&&t.includes(opt.part))});
 // 画出来的弹层：有布局框，自己和祖先都没有 display:none、visibility:hidden（antd 关掉的弹窗还留在页面里）。
 const shown=e=>{if(!e.getClientRects().length)return false;for(let n=e;n&&n.nodeType===1;n=n.parentElement){const s=getComputedStyle(n);if(s.display==='none'||s.visibility==='hidden')return false}return true};
 const bare=s=>String(s||'').replace(/\s+/g,'');const own_=e=>bare(Array.from(e.childNodes||[]).filter(c=>c.nodeType===3).map(c=>c.nodeValue||'').join(''));
 const all=e=>[e].concat(Array.from(e.querySelectorAll('*')));
 let who=null;const cardWords=()=>{if(who)return who;who=new Set();const C=opt.card;
  for(const card of Array.from(document.querySelectorAll(C.card))){for(const n of Array.from(card.querySelectorAll(C.card_name_text)))who.add(bare(n.textContent));
   const p=card.querySelector(C.card_personal);if(!p||!p.parentElement)continue;let after=false;
   for(const s of Array.from(p.parentElement.children).filter(x=>x.nodeType===1)){if(s===p){after=true;continue}
    if(!after)continue;if(s.matches(C.card_bottom)||s.querySelector(C.card_bottom))break;
    for(const line of Array.from(s.querySelectorAll('p'))){const first=all(line).map(own_).find(Boolean);if(first)who.add(first)}}}
  who.delete('');return who};
 const dropPopup=e=>!shown(e)||!!e.querySelector(opt.people)||otherDialog(e)
  ||(e.matches('.ant-popover')&&!(document.querySelector(opt.popoverForm)&&!document.querySelector(opt.popoverList)))
  ||(e.matches('.ant-select-dropdown')&&!!document.querySelector(opt.privateOpen))
  ||((e.matches('.ant-modal')||(e.matches('.antd-lp-city')&&!e.closest('.search-filter')))&&all(e).some(x=>cardWords().has(own_(x))));
 const walk=(e,d,area,banned)=>{if(nodes.length>=maxNodes){cut=true;return}const kids=Array.from(e.childNodes||[]);const els=kids.filter(c=>c.nodeType===1);
  if(opt){banned=banned||e.matches(opt.banned)||(e.matches('.search-item')&&!!e.querySelector('.sexSelectStyle'));  // 性别那一行连行标题一起算性别区域
   if(!banned&&e.matches(opt.popups))banned=dropPopup(e);
   area=area||e.matches(opt.areas)}
  const node={d,tag:String(e.tagName||'').toLowerCase(),cls:Array.from(e.classList||[]).slice(0,12).map(c=>String(c).slice(0,80)),
   data:(e.getAttributeNames?e.getAttributeNames():[]).filter(n=>/^data-/.test(n)).slice(0,12),n:els.length};
  const own=word(kids.filter(c=>c.nodeType===3).map(c=>c.nodeValue||'').join(''))||['placeholder','aria-label','title'].map(a=>word(e.getAttribute&&e.getAttribute(a))).find(Boolean);
  if(own)node.text=own;nodes.push(node);
  if(area&&!banned&&!/^(input|textarea)$/.test(node.tag)&&e.getAttribute('contenteditable')==null){
   const t=kids.filter(c=>c.nodeType===3).map(c=>c.nodeValue||'').join('').replace(/\s+/g,' ').trim();if(t&&t.length<=opt.max)node.option=t}
  if(node.tag==='a'&&links.size<maxLinks){try{const u=new URL(e.getAttribute('href')||'',location.href);if(/^https?:$/.test(u.protocol)&&e.getAttribute('href'))links.add(u.pathname)}catch(_){}}
  if(d<maxDepth)for(const c of els)walk(c,d+1,area,banned);else if(els.length)cut=true};
 if(document.body)walk(document.body,0,false,false);
 return {skeleton:nodes,vocab:Array.from(seen),link_paths:Array.from(links),truncated:cut}})'''


# 执行器在这两个阶段只待机、不读不点页面（autopilot.run_account_executor：所有任务暂停或结束时）。
IDLE_STAGES = ('standby', 'selection_blocked')


class ProbeUnavailable(Exception):
    """当前不能采集（任务或执行器在运行、浏览器没开）：入口返回 409。"""


def title_kind(path):
    return next((kind for kind, rule in KINDS if rule.search(path)), 'other')


# 路径里的不透明标识（职位、简历、会话编号等平台标识，约束 7 算身份）换成 :id：整段（去掉扩展名后）是 4 位以上数字、12 位以上十六进制，
# 或 12 位以上、字母数字混排的 base64 样字符串。其余路径照留。
_ID_SEGMENT = re.compile(r'\d{4,}|[0-9a-fA-F]{12,}|(?=[A-Za-z0-9_\-+=]*\d)(?=[A-Za-z0-9_\-+=]*[A-Za-z])[A-Za-z0-9_\-+=]{12,}')


def mask_path(path):
    def seg(part):
        stem, dot, ext = part.rpartition('.') if re.search(r'\.[A-Za-z0-9]{1,6}$', part) else (part, '', '')
        return ':id' + dot + ext if stem and _ID_SEGMENT.fullmatch(stem) else part
    return '/'.join(seg(p) for p in str(path).split('/'))


def _clean(raw, path=''):
    """页面脚本之外再挡一次：文字只留界面用词（找人页另留不超过 OPTION_MAX 字的选项文字），链接只留路径。"""
    vocab = set(UI_VOCAB)
    nodes = []
    for n in (raw or {}).get('skeleton') or []:
        node = {'d': int(n.get('d', 0)), 'tag': str(n.get('tag', '')), 'cls': [str(c) for c in n.get('cls') or []],
                'data': [str(a) for a in n.get('data') or [] if str(a).startswith('data-')], 'n': int(n.get('n', 0))}
        if n.get('text') in vocab:node['text'] = n['text']
        option = n.get('option')
        if path == SEARCH_PATH and isinstance(option, str) and 0 < len(option) <= OPTION_MAX:node['option'] = option
        nodes.append(node)
    links = sorted({mask_path(p.split('?', 1)[0].split('#', 1)[0]) for p in (raw or {}).get('link_paths') or [] if isinstance(p, str)})
    truncated = bool((raw or {}).get('truncated')) or len(nodes) > MAX_NODES
    return nodes[:MAX_NODES], [w for w in UI_VOCAB if w in set((raw or {}).get('vocab') or [])], links[:MAX_LINKS], truncated


async def capture_tabs(session, options=False) -> dict:
    """读会话里所有 h.liepin.com 标签页的骨架；每页只读一次。读不到或结果不对的页放进 skipped（reason：no_isolated_world、timeout 或异常类名），不影响其他页。options＝True 时找人页另记选项文字。"""
    tabs, skipped = [], []
    rules = {'areas': OPTION_AREAS, 'popups': OPTION_POPUPS, 'banned': OPTION_BANNED, 'people': PEOPLE_MARKS, 'privateOpen': OPTION_PRIVATE_OPEN, 'max': OPTION_MAX,
               'popoverForm': POPOVER_FORM, 'popoverList': POPOVER_LIST, 'card': CARD_PARTS,
               'contact': CONTACT_DIALOG_TITLE, 'head': CONTACT_RECOMMEND_TITLE_HEAD, 'part': CONTACT_RECOMMEND_TITLE_PART}
    for page in list(getattr(session.context, 'pages', None) or []):
        url = str(getattr(page, 'url', '') or '')
        if urlparse(url).hostname != HOST:continue
        path = mask_path(urlparse(url).path or '/')
        try:
            if page.is_closed():continue
            if getattr(page, '_stealth_world', None) is None:
                skipped.append({'path': path, 'reason': 'no_isolated_world'});continue
            args = (list(UI_VOCAB), MAX_DEPTH, MAX_NODES, MAX_LINKS, rules if options and path == SEARCH_PATH else None)
            expression = '(' + SKELETON_JS + ')(' + ','.join(json.dumps(v, ensure_ascii=False) for v in args) + ')'
            skeleton, vocab, links, truncated = _clean(await read_dom(page, expression, timeout=15), path)
        except asyncio.TimeoutError:
            skipped.append({'path': path, 'reason': 'timeout'});continue
        except Exception as exc:
            skipped.append({'path': path, 'reason': type(exc).__name__});continue
        tabs.append({'path': path, 'title_kind': title_kind(path), 'skeleton': skeleton, 'vocab': vocab, 'link_paths': links, 'truncated': truncated})
    return {'at': time.time(), 'tabs': tabs, 'skipped': skipped}


def save_capture(capture: dict, root: Path) -> Path:
    folder = Path(root) / 'analysis';folder.mkdir(parents=True, exist_ok=True)
    path = folder / ('liepin-pages-' + time.strftime('%Y%m%d-%H%M%S', time.localtime(capture.get('at') or time.time())) + '.json')
    path.write_text(json.dumps(capture, ensure_ascii=False, indent=1), encoding='utf-8')
    return path


def blocker(manager):
    """不能采集时返回中文原因：猎聘任务在运行、执行器在运行，或猎聘浏览器没开。"""
    if any(m.get('status') == 'running' for m in manager.account_execution.members(LIEPIN.environment_id)):
        return '猎聘任务正在运行，请先暂停或停止猎聘任务再采集页面结构'
    # 12-02 3b 摸底：任务全部暂停后执行器待机、不操作网站（取消它会关浏览器），这时允许只读采集；执行器在做别的事仍然挡住。
    runner = manager.runner_of('liepin')
    if runner and runner.get('autopilot_stage') not in IDLE_STAGES:return '猎聘执行器仍在运行，请等它停下后再采集页面结构'
    if not manager.browser_alive(manager.session_for('liepin')):return '猎聘浏览器没有打开，请先打开猎聘浏览器，在 noVNC 里手动打开要采集的页面'
    return None


async def probe(manager):
    """工作台入口：再查一次能否采集，读所有猎聘标签页并写到 analysis/，返回摘要。"""
    reason = blocker(manager)
    if reason:raise ProbeUnavailable(reason)
    capture = await capture_tabs(manager.session_for('liepin'), options=True)
    if not capture['tabs'] and capture['skipped']:
        raise ValueError(f"打开着 {len(capture['skipped'])} 个猎聘页面，但暂时都读不出来（页面可能还在加载），请稍等片刻再试，不用重新打开页面")
    if not capture['tabs']:raise ValueError('没有读到已打开的猎聘页面（h.liepin.com），请先在 noVNC 里手动打开要采集的页面')
    path = save_capture(capture, manager.root)
    return {'file': 'analysis/' + path.name, 'skipped': capture['skipped'], 'tabs': [{'path': t['path'], 'title_kind': t['title_kind'], 'nodes': len(t['skeleton']), 'truncated': t['truncated'], 'vocab': t['vocab']} for t in capture['tabs']]}

