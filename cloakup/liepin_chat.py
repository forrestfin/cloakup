"""猎聘沟通页适配（11-29 猎聘第 2 批 Task 7 只读；12-01 第 3a 批 Task 2 加写入）。函数名、参数和返回形状与 boss_chat 同名函数一致，主循环不分平台。

写入只在猎聘适配 writes_enabled 为 True 时开（_writes_enabled；任务 7 之前真适配仍只读，用例用替身）。只读时保持第 2 批行为：
读会话列表、点开会话、读消息和单条已读状态；不输入、不点发送，send_once 只抛 PlatformWriteDisabled；
不打开有未读来信的会话（候选人会看到“已读”却等不到回复）：主循环先挡一次（Task 4），这里打开前（列表行和点击前当场再读的这一行）再挡一次，
抛 ChatSelectionUnavailable(stage='readonly_guard', reason='readonly_unread')，按单条问题放下（selection_recovery.ISOLATABLE_REASONS）。
可写时（3a 设计 5.4）：未读保护解除（与 BOSS 一致）；send_once 合同同 boss_chat.send_once（发送前重读核对指纹、唯一且为空的输入框、输入后核对正文、
唯一发送按钮、pre_send 通过才点一次；之后有限次轮询，恰好一条文字相同、发送中图标已隐藏的新我方消息才算回执，拿不到返回 None，不重发）；
open_menu 读“新招呼”标签给行标 new_greeting（3a 只从这里导入新会话，importable；3b Task 6 起调用方要求时同一趟再读“我发起的”标 initiated）；点击、输入只经 _target 当场核对（登记为 click 的目标，
不在 liepin_selectors.CHAT_FORBIDDEN 里、文字不含永不点击的词）。
会话标识是行上 data-tlg-ext（URL 编码 JSON）里的 to_imid；行上没有沟通职位（job_title 为空），候选人和其他猎头在列表上分不出来，
点开后会话头部没有沟通职位（或与目标岗位、系统提示对不上）就按身份未核实放下（header_identity_unverified）。右侧面板 .im-ui-pro-slide 一律不读。
登录、验证、风险提示和看不懂的弹窗用猎聘自己的检查脚本（liepin_access：排除首页常驻公告），不用 BOSS 的 RECOVERY_GUARD_JS；
猎聘没有页面自愈（适配 self_heal=False），这里不调 page_health、page_advisor 和定位替换。
列表一轮只读一次的缓存、逐屏滚动查找、每天一次的整页重载闸门沿用 boss_chat 的通用实现（会话上的 _chat_list_round 每个平台各一个会话）。
11-29 第 2 批终审 Important 5（控制方裁定）：只读平台（writes_enabled=False）上执行器只读列表，不调用这里的 inspect_row、open_conversation、
select_chat_row、read_conversation（点开的会话会一直选中，之后到达的来信可能被网站标成已读）。
12-01 第 3a 批：“读完不留选中”改为 release_selection（任务 0 找到的便宜办法：点“新招呼”再点回“全部”，两次普通点击、不耗整页跳转，
会话区回到“未选中会话”）；管理员 12-01 也接受找不到办法时“先已读、后回复”（设计第 6 节第 1 条），此时 release_selection 什么都不做、返回 False。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from urllib.parse import urlparse

from . import liepin_access
from .access import stop_for_risk_notice
from .liepin_access import state_risk  # 同 access.state_risk，另把弹窗标题里的可疑词算作风险提示（11-29 审阅修复 A1b）
from .boss_chat import (ChatSelectionUnavailable, SendAborted, _chat_round, _fill_round, _fresh_round, _known_position, _known_row, _note_header_jobs, _note_position,
                        _paced_scroll, _read_further, _reveal, _selection_timeout, _spend_scroll, begin_list_round, end_list_round, list_changed, verify_after_click_timeout)
from .boss_chat import daily_reload_gate as _daily_reload_gate
from .liepin_selectors import CHAT_FORBIDDEN, CHAT_ID_PATTERN, CHAT_NEVER_CLICK_WORDS, REGISTRY, inject, selector
from .sourcing import SourcingError
from .sourcing_platform import PlatformWriteDisabled

__all__ = ['CHAT_URL', 'CHAT_ID_PATTERN', 'ChatSelectionUnavailable', 'SendAborted', 'begin_list_round', 'end_list_round', 'list_changed']

CHAT_URL = 'https://h.liepin.com/im/showmsgnewpage'
CHAT_HOST, CHAT_PATH = 'h.liepin.com', '/im/showmsgnewpage'
RELOAD_KIND = 'chat_reload_day_liepin'

# 行标识与来信未读：data-tlg-ext 的 to_imid（32 位小写十六进制）和 unread（JSON 为 true，或行上有未读徽标，任一即算未读）。
_ROW_EXT = r'''const ext=e=>{try{const x=JSON.parse(decodeURIComponent(e.getAttribute('data-tlg-ext')||''));return x&&typeof x==='object'?x:{}}catch(_){return {}}};
 const rowId=e=>{const v=ext(e).to_imid;return typeof v==='string'&&/^__ID__$/.test(v)?v:''};const vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const unreadRow=e=>{const u=ext(e).unread;return u===true||u==='true'||!!Array.from(e.querySelectorAll('@@chat.row_unread@@')).find(vis)};'''.replace('__ID__', CHAT_ID_PATTERN)

ROWS_JS = inject(r'''(()=>{''' + _ROW_EXT + r'''
 const seen=new Set();const rows=[];for(const l of document.querySelectorAll('@@chat.list@@'))for(const e of l.querySelectorAll('@@chat.row@@'))if(vis(e)&&!seen.has(e)){seen.add(e);rows.push(e)}
 return rows.map(e=>({chat_id:rowId(e),text:(e.innerText||'').trim(),
  receiver:((e.querySelector('@@chat.row_name@@')||{}).innerText||'').trim(),job_title:'',class_name:String(e.getAttribute('class')||''),unread:unreadRow(e),
  time:((e.querySelector('@@chat.row_time@@')||{}).innerText||'').trim()})).filter(r=>r.chat_id);})()''')

# 会话身份：选中的行（active）恰好一条且就是目标会话；会话头部姓名＝期望收件人；头部沟通职位＝期望岗位；消息列表第一条“沟通职位”系统提示有的话也要一致。
# 只在会话头部和消息列表里找，右侧面板不读。evidence 只带计数与头部沟通职位（不带姓名）。
IDENTITY_READER_JS = inject(r'''(title,chatId,expectedName,guardUnread)=>{''' + _ROW_EXT + r'''
 const norm=v=>(v||'').replace(/\s+/g,'').replace(/[​-‏⁠-⁤﻿­]/g,'').replace(/^[：:]+|[：:]+$/g,'');
 const rows=Array.from(document.querySelectorAll('@@chat.row@@')).filter(vis).filter(e=>rowId(e));
 const active=Array.from(document.querySelectorAll('@@chat.row_active@@')).filter(vis);
 const evidence={active_rows:active.length,visible_rows:rows.length,header_candidates:0,header_jobs:[],system_jobs:0,job_matched:false,name_matched:false,target_row_present:!chatId||rows.some(r=>rowId(r)===chatId)};
 if(active.length>1)return {valid:false,reason_code:'selected_row_ambiguous',evidence};
 if(!active.length)return {valid:false,reason_code:evidence.target_row_present?'detail_not_open':'target_row_missing',evidence};
 const id=rowId(active[0]);
 if(chatId&&id!==chatId)return {valid:false,reason_code:'selected_target_mismatch',evidence};
 if(guardUnread!==false&&unreadRow(active[0]))return {valid:false,reason_code:'readonly_unread',evidence};
 const headers=Array.from(document.querySelectorAll('@@chat.header@@')).filter(vis);evidence.header_candidates=headers.length;
 if(!headers.length)return {valid:false,reason_code:'detail_not_open',evidence};
 if(headers.length>1)return {valid:false,reason_code:'identity_ambiguous',evidence};
 const header=headers[0];
 const names=Array.from(document.querySelectorAll('@@chat.header_name@@')).filter(vis).map(e=>norm(e.innerText)).filter(Boolean);
 const jobs=Array.from(document.querySelectorAll('@@chat.header_job@@')).filter(vis).map(e=>norm(e.innerText)).filter(Boolean);
 const tips=Array.from(document.querySelectorAll('@@chat.system_job@@')).map(e=>norm(e.innerText)).filter(Boolean);
 evidence.header_jobs=Array.from(new Set(jobs)).slice(0,3).map(v=>v.slice(0,40));evidence.system_jobs=tips.length;
 const want=norm(expectedName||((active[0].querySelector('@@chat.row_name@@')||{}).innerText||''));
 evidence.job_matched=jobs.length===1&&jobs[0]===norm(title)&&(!tips.length||tips[0]===jobs[0]);
 evidence.name_matched=names.length===1&&!!want&&names[0]===want;
 if(!evidence.job_matched||!evidence.name_matched)return {valid:false,reason_code:'header_identity_unverified',evidence};
 return {valid:true,chat_id:id,receiver:(expectedName||((active[0].querySelector('@@chat.row_name@@')||{}).innerText||'')).trim(),job_title:title,header:(header.innerText||'').trim(),headerElement:header,evidence};
}''')

# 弹窗、风险提示、被挤下线：每次读会话、读列表都在同一次读取里一并看（猎聘脚本，排除常驻公告）。
# 登录与平台验证的判断：列表检查（RECOVERY_GUARD_JS）和读会话（SNAPSHOT_JS 的 guard，11-29 终审 Minor 9）用同一份写法。
_LOGIN_JS = r'''(()=>{const vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};return /^passport\./.test(location.hostname)||/\/account\/login|\/login|\/passport|\/signin/i.test(location.pathname)||
     !!Array.from(document.querySelectorAll('input[type="password"]')).find(vis)})()'''
_CHALLENGE_JS = r'''(()=>{const vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};const text=(document.body&&document.body.innerText)||'';
     return /请完成安全验证|请完成验证|拖动滑块/.test(text)||!!Array.from(document.querySelectorAll('iframe[src*="captcha"],iframe[src*="verify"],[class*="captcha"]')).find(vis)})()'''
_GUARD_FIELDS = ('{risk_notice:__RISK_NOTICE__,risk_flash:__RISK_FLASH__,login:__LOGIN__,challenge:__CHALLENGE__,...(__STATE__)}'.replace('__RISK_NOTICE__', liepin_access.RISK_NOTICE_JS)
                 .replace('__RISK_FLASH__', liepin_access.RISK_FLASH_JS).replace('__LOGIN__', _LOGIN_JS).replace('__CHALLENGE__', _CHALLENGE_JS).replace('__STATE__', liepin_access.STATE_JS))

# 消息：一条 .im-ui-message-item 一条消息；只有系统提示（时间、沟通职位）的不算。方向看气泡 .im-ui-message-item-body：带 im-ui-message-item-send 是我方（out），
# 不带 -send 且带 -receive 或头像（.userAvatar，有人发的）是对方（in；12-01 任务 0：候选人来信未见，按我方气泡去掉 -send 推测，待核实）；
# 其余（没有气泡，或气泡既不是我方也看不出是对方：如没有头像的平台卡片、系统气泡）为 unknown，走看不出方向的暂缓。卡片（没有文字正文，card=true）也按气泡定方向。
# 已读只认这条消息自身的 .im-ui-message-read-status：带 im-ui-message-item-opposite-readed 为已读（read），文字“未读”为送达未读（delivered），没有为未核实；
# 我方消息的发送中图标没带 hide 时为 sending（还没发完，不算回执）。first_direction：已加载的最早一条消息的方向（unknown 记 null），3a 设计 5.3 会话来源判定用。
# 时间是“昨天 10:00”这类相对说法，第二天会变，不进 timestamp（timestamp 参与 external_id 的内容哈希）；平台没有单条消息编号，platform_id 为空。
# first_time（12-02 第 3b 批 Task 6）：最早一条消息之前（含它自己这一项里）最近的时间提示原文，放在快照顶层、不进消息和指纹；首聊回执第二步在本机比对用。
SNAPSHOT_JS = inject(r'''(()=>{
 const guard=__GUARD__;
 const identity=(IDENTITY_READER)(EXPECTED_TITLE,CHAT_ID,EXPECTED_NAME,GUARD_UNREAD);
 if(!identity.valid)return {valid:false,reason:'会话收件人或岗位未核实',reason_code:identity.reason_code,evidence:identity.evidence,guard};
 const header=identity.headerElement;
 const lists=Array.from(document.querySelectorAll('@@chat.message_list@@'));
 const items=lists.length===1?Array.from(lists[0].querySelectorAll('@@chat.message@@')).filter(e=>!e.querySelector('@@chat.message@@')):[];
 const messages=[];const probes=[];let shown='';let first_time='';
 const attachItems=Array.from(document.querySelectorAll('@@chat.attachment_item@@'));const itemText=i=>String(((i.querySelector('@@chat.attachment_item_text@@')||i).innerText)||'').replace(/\s+/g,'');
 for(const e of items){
  const stamp=e.querySelector('@@chat.message_time@@');if(stamp)shown=(stamp.innerText||'').trim();
  const rest=Array.from(e.children).filter(c=>c.nodeType===1&&!c.matches('.im-ui-system-tip'));
  if(!rest.length)continue;
  const body=e.querySelector('@@chat.message_body@@');const direction=!body?'unknown':body.matches('@@chat.message_out@@')?'out':body.matches('@@chat.message_in@@')||body.querySelector('@@chat.message_avatar@@')?'in':'unknown';
  const textNode=e.querySelector('@@chat.message_text@@');
  const text=((textNode?textNode.innerText:rest.map(c=>c.innerText||'').join('\n'))||'').trim();
  const mark=e.querySelector('@@chat.message_read@@');
  let status={status:'unverified'};
  if(mark){const label=(mark.innerText||'').trim();
   if(mark.matches('.im-ui-message-item-opposite-readed'))status={status:'read',status_evidence:{label:label||'已读',scope:'message'}};
   else if(label==='未读')status={status:'delivered',status_evidence:{label,scope:'message'}};}
  if(direction==='out'&&e.querySelector('@@chat.message_sending@@'))status={status:'sending'};
  if(!messages.length)first_time=shown;
  // 12-07 陈姓候选人：对方消息里的附件卡片有恰好一项“附件简历”＝收到简历文件；resume_selector 是它在页面上所有附件项里的序号（liepin_resume 点之前当场复核）。
  // 简历标记不进 external_id（正文不变，已存的历史不会变成新消息）；带附件卡片却不是简历文件的（只有在线简历）按卡片转人工。
  const card=e.querySelector('@@chat.attachment_card@@');const hits=card&&direction==='in'?Array.from(card.querySelectorAll('@@chat.attachment_item@@')).filter(i=>itemText(i)==='附件简历'):[];
  const resume=hits.length===1;
  // 12-08 张先生：我方要简历、对方点头后发来的卡片只有“在线简历”一项＝收到在线简历（resume_kind='online'，入口是这一项，由 liepin_resume.read_online 点开新标签页读取）。
  const its=card&&direction==='in'?Array.from(card.querySelectorAll('@@chat.attachment_item@@')):[];const online=!resume&&its.length===1&&itemText(its[0])==='在线简历';
  const entry=resume?hits[0]:online?its[0]:null;
  // 12-08 候选人 34、107：来信卡片没认成简历时留一份诊断（card_probes，read_conversation 取走记日志）：只有平台固定用词原样，其余记“文件”或“其他”，另记项数、文字长度与样式名，不带候选人写的文字。
  if(direction==='in'&&(!textNode||(!!card&&!resume&&!online))){
   probes.push({index:messages.length,has_text_node:!!textNode,has_card:!!card,item_count:its.length,labels:its.map(i=>{const t=itemText(i);return ['附件简历','在线简历'].includes(t)?t:/\.(pdf|docx?|jpe?g|png|txt|rtf|wps)$/i.test(t)?'文件':'其他'}),
    lengths:its.map(i=>itemText(i).length),classes:Array.from(new Set(Array.from(e.querySelectorAll('*')).flatMap(x=>Array.from(x.classList)))).slice(0,30).map(c=>c.slice(0,60))});}
  messages.push({platform_id:'',platform_control:false,direction,text,...status,timestamp:'',resume_selector:entry?'liepin-attachment:'+attachItems.indexOf(entry):'',attachment:false,resume:resume||online,resume_kind:resume?'attachment':online?'online':'',card:!textNode||(!!card&&!resume&&!online)});
 }
 const first_direction=messages.length&&messages[0].direction!=='unknown'?messages[0].direction:null;
 const editors=Array.from(document.querySelectorAll('@@chat.editor@@')).filter(e=>{const r=e.getBoundingClientRect();return r.width&&r.height});
 return {valid:true,chat_id:identity.chat_id,receiver:identity.receiver,job_title:identity.job_title,header:identity.header,
   header_info:header?Array.from(header.querySelectorAll('@@chat.header_user_info@@')).map(e=>(e.innerText||'').trim()).filter(Boolean):[],
   messages,card_probes:probes,first_direction,first_time,editor_count:editors.length,editor_value:editors.length===1?(editors[0].value||''):'',coverage:'当前沟通页已加载的消息；不代表平台全部历史',guard};
})()''').replace('__GUARD__', _GUARD_FIELDS).replace('IDENTITY_READER', IDENTITY_READER_JS)

# 页面状态检查（恢复核验、暂停期间只读复查用，键与 boss_chat.RECOVERY_GUARD_JS 一致，另带 unknown_dialog、login_notice、risk_suspect）。
RECOVERY_GUARD_JS = inject(r'''(()=>{
 const vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const editors=Array.from(document.querySelectorAll('@@chat.editor@@'));
 const text=(document.body&&document.body.innerText)||'';const state=__STATE__;
 return {editor_count:editors.length,has_draft:editors.some(e=>(e.value||'').trim().length>0),
   chat_rows:document.querySelectorAll('@@chat.row@@').length,
   login:!!state.login_notice||/^passport\./.test(location.hostname)||/\/account\/login|\/login|\/passport|\/signin/i.test(location.pathname)||
     !!Array.from(document.querySelectorAll('input[type="password"]')).find(vis),
   risk_notice:__RISK_NOTICE__,
   risk_flash:__RISK_FLASH__,
   challenge:/请完成安全验证|请完成验证|拖动滑块/.test(text)||!!Array.from(document.querySelectorAll('iframe[src*="captcha"],iframe[src*="verify"],[class*="captcha"]')).find(vis),
   unknown_dialog:state.unknown_dialog,login_notice:state.login_notice,risk_suspect:state.risk_suspect};
})()''').replace('__STATE__', liepin_access.STATE_JS).replace('__RISK_NOTICE__', liepin_access.RISK_NOTICE_JS).replace('__RISK_FLASH__', liepin_access.RISK_FLASH_JS)

# 滚动会话列表（与 boss_chat.LIST_SCROLL_JS 同一写法，行定位换成猎聘的）：top 回顶部，next 下移约一屏，数值回到记下的位置。
LIST_SCROLL_JS = inject(r'''((mode)=>{const items=document.querySelectorAll('@@chat.row@@');if(!items.length)return null;const at=typeof mode==='number';for(let e=items[0].parentElement;e&&e!==document.body&&e!==document.documentElement;e=e.parentElement){if(e.scrollHeight<=e.clientHeight+1)continue;const before=e.scrollTop;e.scrollTop=at?mode:mode==='top'?0:before+Math.max(1,Math.floor(e.clientHeight*0.8));if(e.scrollTop!==before||before>0||mode==='top'||at)return {moved:e.scrollTop!==before,end:e.scrollTop+e.clientHeight>=e.scrollHeight-1,via:'container',pos:e.scrollTop};}if(at)return null;const target=items[mode==='top'?0:items.length-1];target.scrollIntoView({block:mode==='top'?'start':'end',behavior:'instant'});return {moved:true,end:false,via:'into_view',pos:null};})(MODE)''')

# 12-22 issue #39：在“新招呼”标签里往下滚：“全部”的行仍在 DOM 里但不可见，只按可见的行找滚动容器。
TAB_SCROLL_JS = LIST_SCROLL_JS.replace("const items=document.querySelectorAll('" + inject('@@chat.row@@') + "');", "const items=Array.from(document.querySelectorAll('" + inject('@@chat.row@@') + "')).filter(e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0});")
assert TAB_SCROLL_JS != LIST_SCROLL_JS

# 列表标签（12-01 任务 0）：各标签的文字与是否选中、可见的会话行标识、可见的空状态、会话区是否打开（头部、选中的行）。只读。
TAB_ALL, TAB_GREETING, TAB_INITIATED = '全部', '新招呼', '我发起的'
TABS_JS = inject(r'''(()=>{''' + _ROW_EXT + r'''
 const tabs=Array.from(document.querySelectorAll('@@chat.tab@@')).map(e=>{const l=e.querySelector('@@chat.filter@@')||e;
  return {text:((l.innerText||'').trim()||String(l.getAttribute('title')||'').trim()),selected:e.matches('@@chat.filter_selected@@'),visible:vis(e)}});
 const seen=new Set();const rows=[];for(const l of document.querySelectorAll('@@chat.list@@'))for(const e of l.querySelectorAll('@@chat.row@@')){const id=rowId(e);if(id&&vis(e)&&!seen.has(id)){seen.add(id);rows.push(id)}}
 return {tabs,rows,empty:Array.from(document.querySelectorAll('@@chat.list_empty@@')).some(vis),
   header:Array.from(document.querySelectorAll('@@chat.header@@')).filter(vis).length,active:Array.from(document.querySelectorAll('@@chat.row_active@@')).filter(vis).length};
})()''')

# 点击、输入前当场核对目标（css 的第 nth 个；nth 为 null 时要求可见的恰好一个）：可见、是否 disabled、不在永不点击的区域里、文字不含永不点击的词。只读。
TARGET_JS = r'''((css,nth,forbid,words)=>{const vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};const all=Array.from(document.querySelectorAll(css));
 const pick=nth==null?all.filter(vis):all;const e=nth==null?(pick.length===1?pick[0]:null):pick[nth];if(!e)return {count:nth==null?pick.length:0};
 const s=String(e.innerText||'').replace(/\s+/g,'');
 return {count:1,visible:vis(e),disabled:e.hasAttribute('disabled'),safe:!e.closest(forbid)&&!e.querySelector(forbid)&&!words.some(w=>s.includes(w))}})'''
# 允许点击或输入的目标：登记为 click 的沟通页条目（会话行另走 select_chat_row 的点击前核对）。
CLICKABLE = frozenset(name for name, entry in REGISTRY.items() if entry.get('click') and entry['page'] == 'chat')


def _writes_enabled():
    """猎聘适配是否允许写平台（12-01 第 3a 批：任务 7 之前真适配为 False；用例换这个函数，不重新登记适配）。"""
    from .sourcing_platform import adapter_for
    try:return bool(adapter_for('liepin').writes_enabled)
    except KeyError:return False


def importable(case, row):
    """列表上一条还没接手的会话能不能导入（12-01 3a 设计 5.3）：猎聘只认“新招呼”标签里的会话（行上没有沟通职位，不看行文字）；
    12-02 第 3b 批 Task 6：或“我发起的”标签里、调用方按本机未对上的首聊记录预筛通过的行（pending_first_contact，本模块不看岗位记录）。"""
    # 复核修复：同时在两个标签里的行（不应发生）按“我发起的”处理，没通过预筛就不导入——“我发起的”里的会话不能当成候选人发起的接手。
    if row.get('initiated') is True:return row.get('pending_first_contact') is True
    return row.get('new_greeting') is True


IMPORT_SKIP_KIND = 'chat_import_job_liepin'
_HIDDEN = re.compile('[\\s\u200b-\u200f\u2060-\u2064\ufeff\u00ad]')


def _norm_job(value):
    """与页面脚本 norm 相同：去空白和零宽字符、去首尾冒号。"""
    return re.sub(r'^[：:]+|[：:]+$', '', _HIDDEN.sub('', value or ''))


def import_titles(case):
    """12-02 终审 I4：导入时可接受的沟通职位名：岗位名；绑定的猎聘职位名与它（规整后）不同时两个都认，返回 (岗位名, 职位名)，否则只返回岗位名（字符串）。
    导入闸（import_gate）、别的职位判断（import_mismatch）、头部核实（inspect_row）都按这一组名字看，与首聊核对（liepin_contact._failed）一致。"""
    label = case['job']['label'];title = str((case.get('platform_job') or {}).get('title') or '').strip()
    return (label, title) if title and _norm_job(title) != _norm_job(label) else label


def _titles(job_title):
    return (job_title,) if isinstance(job_title, str) else tuple(job_title)


def import_mismatch(exc, job_title):
    """12-01 3a 终审 I1：导入时点开的会话头部姓名对得上、只显示一个沟通职位且不是本岗位 → 返回头部职位（这条会话属于别的岗位或没绑定的职位）；
    其余放下原因（头部读不出、姓名对不上、多个职位）返回 None，照旧按身份未核实处理。"""
    diagnostics = getattr(exc, 'diagnostics', None) or {}
    evidence = (diagnostics.get('identity_evidence') or {}).get('evidence') or {}
    jobs = evidence.get('header_jobs') or []
    if diagnostics.get('reason') != 'header_identity_unverified' or not evidence.get('name_matched') or len(jobs) != 1:return None
    shown = _norm_job(str(jobs[0]))
    return shown if shown and shown not in {_norm_job(t) for t in _titles(job_title)} else None


def import_gate(db, today=None):
    """12-01 3a 终审 I1：“新招呼”行上没有沟通职位，看了才知道是哪个职位的。每条会话每个本地日记下看到的职位（数据库 IMPORT_SKIP_KIND，跨重启保留）：
    gate(chat_id, job_title) 今天已看过、职位不是本岗位返回 False（不再为本岗位点开）；gate.note(chat_id, shown) 记下看到的职位；
    gate.unreadable(chat_id) 今天看过、但头部没读出职位（12-22 issue #37：首聊核对据此有上限地重试，不当成别的职位）。"""
    if today is None:
        from .autonomy import day_key as today
    def gate(chat_id, job_title):
        try:prior = db.get(IMPORT_SKIP_KIND, chat_id)
        except FileNotFoundError:return True
        return prior.get('day') != today() or prior.get('job') in {_norm_job(t) for t in _titles(job_title)}
    def note(chat_id, shown):db.put(IMPORT_SKIP_KIND, chat_id, {'chat_id': chat_id, 'day': today(), 'job': _norm_job(shown), 'at': time.time()})
    def unreadable(chat_id):
        try:prior = db.get(IMPORT_SKIP_KIND, chat_id)
        except FileNotFoundError:return False
        return prior.get('day') == today() and not prior.get('job')
    gate.note = note;gate.unreadable = unreadable
    return gate


def chat_row_for(chat_id):
    """一条会话行的定位：data-tlg-ext 里编码后的 "to_imid":"<chat_id>"。"""
    if not re.fullmatch(CHAT_ID_PATTERN, chat_id or ''):raise SourcingError('会话标识不合法')
    return inject('@@chat.row@@').split(',')[0] + '[data-tlg-ext*="to_imid%22%3A%22' + chat_id + '%22"]'


def _valid_id(chat_id, message='会话标识不合法'):
    if not re.fullmatch(CHAT_ID_PATTERN, chat_id or ''):raise SourcingError(message)


def is_chat_page(page):
    try:
        parsed = urlparse(page.url)
        return not getattr(page, 'is_closed', lambda: False)() and parsed.hostname == CHAT_HOST and parsed.path.rstrip('/') == CHAT_PATH
    except (AttributeError, RuntimeError, TypeError):return False


def _login_url(url):
    parsed = urlparse(url or '')
    return liepin_access.is_url(url) and ((parsed.hostname or '').startswith('passport.') or any(p in parsed.path.lower() for p in liepin_access.LOGIN_PATHS))


def _login_error():
    return SourcingError('猎聘登录已失效，请在专用窗口重新登录后继续；未执行任何操作', error_level='page', error_code='login_required')


def _check_state(session, state):
    """一次只读检查的结果：风险提示即停（交给管理员）；登录失效、平台验证、看不懂的弹窗按页面级问题抛出。"""
    state = state if isinstance(state, dict) else {}
    notice, source = state_risk(state)
    if notice:stop_for_risk_notice(session, notice, source)
    if state.get('login') or state.get('login_notice'):raise _login_error()
    if state.get('challenge'):raise SourcingError('平台出现校验，自动沟通已停止', error_level='page', error_code='verification_required')
    title = liepin_access.unknown_dialog(state)
    if title:raise SourcingError('猎聘页面出现未识别的弹窗（' + title + '），系统已停下、不会自行继续（弹窗自己消失后也不会）；未点击、未发送', error_level='page', error_code='unknown_dialog')


async def _bound_read(page, expression):
    from .dom_reader import read_dom
    def check():
        if not is_chat_page(page):raise ChatSelectionUnavailable('沟通标签页已变化，停止旧操作；未执行发送', stage='resolve_page', reason='page_changed')
    return await read_dom(page, expression, validate=check)


def _selection_page(session):
    """不跳转地找到唯一的沟通页。"""
    pinned = getattr(session, '_liepin_chat_page', None)
    if is_chat_page(pinned):page = pinned
    elif is_chat_page(session.page):page = session.page
    else:
        pages = [p for p in getattr(getattr(session, 'context', None), 'pages', []) if is_chat_page(p)]
        if len(pages) != 1:
            raise ChatSelectionUnavailable('无法唯一核验沟通标签页，等待恢复；未执行发送', stage='resolve_page', reason='page_ambiguous' if pages else 'page_missing')
        page = pages[0]
    session.page = session._liepin_chat_page = page
    return page


async def _goto_chat(session):
    """不在沟通页时打开沟通页（session.navigate 计整页跳转预算）；被带到登录页按登录失效处理。"""
    if is_chat_page(session.page):return
    pages = [p for p in getattr(getattr(session, 'context', None), 'pages', []) if is_chat_page(p)]
    if len(pages) == 1:session.page = pages[0];return
    if _login_url(getattr(session.page, 'url', '')):raise _login_error()
    host = urlparse(getattr(session.page, 'url', '') or '').hostname
    if (host and not liepin_access.is_url(session.page.url)) or not hasattr(session, 'navigate'):
        raise SourcingError('当前页面不在可恢复的猎聘沟通上下文，未执行读写')
    list_changed(session, 'navigate')
    await session.navigate(CHAT_URL)
    if _login_url(getattr(session.page, 'url', '')):raise _login_error()
    if not is_chat_page(session.page):raise SourcingError('猎聘沟通页尚未就绪，未执行读写', error_level='page', error_code='page_changed')


async def evaluate(session, expression):
    await _goto_chat(session)
    page = _selection_page(session)
    return await _bound_read(page, expression)


async def _guard(session):
    page = _selection_page(session)
    state = await _bound_read(page, RECOVERY_GUARD_JS)
    _check_state(session, state)
    return state


RENDER_WAIT_READS = 8


def _unrendered(state):
    if not isinstance(state, dict):return True
    if state.get('login') or state.get('challenge') or state.get('has_draft') or state.get('unknown_dialog') or state_risk(state)[0]:return False
    return not state.get('editor_count') and not state.get('chat_rows')


async def _settled_guard_state(page, session=None):
    """读页面状态（猎聘脚本）；刚打开时列表还没画出来就有上限地等；看到风险提示经 stop_for_risk_notice 立即暂停并抛出。"""
    from .pacing import lognormal
    state = await _bound_read(page, RECOVERY_GUARD_JS)
    for _ in range(RENDER_WAIT_READS):
        if not _unrendered(state):break
        await asyncio.sleep(lognormal(2.0, 0.4, 0.8, 5))
        state = await _bound_read(page, RECOVERY_GUARD_JS)
    notice, source = state_risk(state)
    if notice:stop_for_risk_notice(session, notice, source)
    return state


# 刚跳转后列表要几秒才出现：有上限地等几次（不刷新、不点筛选）。
ROW_WAIT_READS = 8


async def open_menu(session, initiated=False, further=0):
    """读沟通列表：每次先查登录、验证、风险提示和看不懂的弹窗（复用本轮列表时也查）；列表滚回顶部（计 1 次页面操作）后读行。
    列表上分不出候选人和其他猎头，全部返回；点开后的头部核验决定是不是候选人会话。
    可写时（12-01 3a 设计 5.3）每轮先读一次“新招呼”标签（点进去、读可见的行、点回“全部”，两次点击计页面操作），行上标 new_greeting；
    标签不在、点不开或余量不够时这一轮一个都不标，不报页面级问题。只读时不点标签，一律 False。
    further（12-22 issue #39，中断后第一轮正常收件）：“新招呼”标签里最多再往下读几屏；余量不够就只读第一屏。
    initiated=True（12-02 第 3b 批 Task 6，由调用方决定：本机有未对上的首聊记录，或已放开自动首聊）时同一趟再读“我发起的”标签
    （新招呼 → 我发起的 → 全部，三次点击；余量不够三次就两个都不读），行上标 initiated；本轮已读过“新招呼”但没读过“我发起的”时不为它再点一趟。"""
    await _goto_chat(session)
    await _guard(session)
    snap = _fresh_round(session)
    if snap and 'new_greetings' in snap and (snap.get('further') or 0) >= further:return _flagged(snap['rows'], snap['new_greetings'], snap.get('initiated'))
    greetings, started = await _new_greetings(session, _selection_page(session), initiated, further) if _writes_enabled() else (set(), None)
    rows = [dict(r) for r in snap['rows']] if snap else await _read_rows(session)
    snap = _fresh_round(session)
    if snap:snap.update(new_greetings=greetings, initiated=started, further=further)
    return _flagged(rows, greetings, started)


def _flagged(rows, greetings, started=None):
    # initiated：读成了“我发起的”才是 True／False；这一轮没读成（没要求、余量不够、标签不在、没画出来、出错）是 None，调用方不能当成“不在里面”。
    return [dict(r, new_greeting=r['chat_id'] in greetings, initiated=None if started is None else r['chat_id'] in started) for r in rows]


def _greeting_read(session):
    read = getattr(session, '_liepin_greetings', None)
    return read if isinstance(read, dict) else {'rows': {}, 'started': None, 'further': 0}


def greetings_offscreen(session, rows):
    """12-20 现场（issue #39）：最近一次“新招呼”标签里读到、但不在 rows（“全部”已读到的行）里的会话，连同行上的时间。
    以前这些会话直接被丢掉：标记只打在“全部”第一屏的行上。“我发起的”里也有的不算候选人发起。"""
    from .inbox_catchup import row_time
    read = _greeting_read(session);seen = {r['chat_id'] for r in rows} | set(read['started'] or ())
    return [{'chat_id': chat_id, 'at': row_time(row)} for chat_id, row in read['rows'].items() if chat_id not in seen]


async def read_further(session, rows, pages):
    """12-22 issue #39：中断后在“全部”里多往下读几屏（已接手会话的新消息也在这里）；“新招呼”里已多读的屏数从 pages 里扣。"""
    read = _greeting_read(session);used = read['further'];ids = set(read['rows']) - set(read['started'] or ())
    async def mark(new):return [dict(r, new_greeting=r['chat_id'] in ids) for r in new]  # 第一屏的行读列表时已标；“我发起的”里也有的不标
    extra, complete, more = await _read_further(session, rows, max(0, pages - used), lambda expr: evaluate(session, expr), ROWS_JS, LIST_SCROLL_JS, mark)
    return extra, complete, used + more


async def _listed_rows(session):
    """打开会话用的列表（不读“新招呼”标签、不点击）：本轮读过就复用。"""
    await _goto_chat(session)
    await _guard(session)
    snap = _fresh_round(session)
    return [dict(r) for r in snap['rows']] if snap else await _read_rows(session)


async def _read_rows(session):
    top = await _paced_scroll(session, lambda mode: evaluate(session, LIST_SCROLL_JS.replace('MODE', json.dumps(mode))), 'top')
    rows = await evaluate(session, ROWS_JS)
    if not rows:
        from .pacing import lognormal
        for _ in range(ROW_WAIT_READS):
            await asyncio.sleep(lognormal(.8, .4, .3, 2.5))
            rows = await evaluate(session, ROWS_JS)
            if rows:break
    ids = [r['chat_id'] for r in rows]
    if len(ids) != len(set(ids)):raise SourcingError('沟通列表会话标识不唯一')
    _fill_round(session, rows, top.get('pos', 0) if top else None)
    return rows


TAB_WAIT_READS = 6


def _log(step, level='state', **kw):
    from .logbook import log
    log(level, type='liepin_chat_tab', step=step, actor='executor', platform='liepin', **kw)


def _must_stop(exc):
    """标签切换出错时哪些照常抛出：风险提示即停、页面级问题（登录失效、平台验证、看不懂的弹窗等）。其余（点击超时、目标不安全、读不出）只放下这次切换。"""
    from .access import PlatformRiskNotice
    return isinstance(exc, PlatformRiskNotice) or (isinstance(exc, SourcingError) and getattr(exc, 'error_level', None) == 'page')


def _tab_error(step, exc):
    if _must_stop(exc):raise exc
    _log(step, level='error', error=type(exc).__name__)


async def _target(page, name, nth=None):
    """点击、输入前当场核对目标：只认登记为 click 的条目；目标要恰好一个且可见（否则返回 (None, 读到的情况)）；
    落在永不点击的区域里或文字含永不点击的词直接抛出，不点。"""
    if name not in CLICKABLE:raise SourcingError('不是允许点击或输入的沟通页目标：' + name + '，未点击')
    css = selector(name)
    info = await _bound_read(page, '(' + TARGET_JS + ')(' + json.dumps(css) + ',' + json.dumps(nth) + ',' + json.dumps(CHAT_FORBIDDEN) + ',' + json.dumps(CHAT_NEVER_CLICK_WORDS, ensure_ascii=False) + ')')
    if not isinstance(info, dict) or info.get('count') != 1 or not info.get('visible'):return None, info if isinstance(info, dict) else {}
    if not info.get('safe'):
        from .logbook import log
        log('error', type='liepin_chat', step='unsafe_target', target=name, platform='liepin')
        raise SourcingError('沟通页目标落在永不点击的按钮上（' + name + '），未点击')
    return (page.locator(css).nth(nth) if nth is not None else page.locator(css + ':visible')), info


async def _switch_tab(session, page, label):
    """切到列表标签 label（普通点击，计 1 次页面操作，不跳转）；有上限地等它选中并画出行或空状态。返回 (是否切好, 最后读到的情况)。"""
    from .pacing import lognormal
    state = await _bound_read(page, TABS_JS) or {}
    texts = [t.get('text') for t in state.get('tabs') or []]
    if texts.count(label) != 1:return False, state
    index = texts.index(label)
    def ready(st):return bool(st.get('tabs')) and len(st['tabs']) > index and st['tabs'][index].get('selected') and (st.get('rows') or st.get('empty'))
    if ready(state):return True, state
    loc, _ = await _target(page, 'chat.tab', index)
    if loc is None:return False, state
    await session._act('click', lambda: loc.click(timeout=5000))
    if _chat_round(session):_chat_round(session)['at_top'] = False
    for _ in range(TAB_WAIT_READS):
        await asyncio.sleep(lognormal(.8, .4, .3, 2.5))
        state = await _bound_read(page, TABS_JS) or {}
        if ready(state):return True, state
    return False, state


async def _new_greetings(session, page, initiated=False, further=0):
    """读“新招呼”标签下可见的会话（12-01 任务 0：“全部”的行仍在 DOM 里但不可见，只取可见行），再点回“全部”。读不到返回空集合，不抛页面级问题。
    12-01 审阅修复 1：点击超时、目标不安全等出错同样只放下本轮导入（3a Review Focus 4），风险提示和页面级问题照常抛出；出错后尽量点回“全部”。
    12-02 第 3b 批 Task 6：initiated 时中间再点一次“我发起的”读可见行（行结构按与其他标签相同处理，待核实）；返回（新招呼的会话，我发起的会话；后者这一轮没读成时为 None）。
    “我发起的”标签不在：只读“新招呼”（两次点击）；余量不够这一趟要的点击数：两个都不读。"""
    from .account_execution import ActionBudgetExhausted
    session._liepin_greetings = None  # 只认这一次读到的（greetings_offscreen）
    state = await _bound_read(page, TABS_JS) or {}
    texts = [t.get('text') for t in state.get('tabs') or []]
    selected = [t.get('text') for t in state.get('tabs') or [] if t.get('selected')]
    headroom = getattr(session, 'page_budget_headroom', None)
    try:
        if TAB_GREETING not in texts or TAB_ALL not in texts:
            _log('missing', tabs=len(texts))
            if selected and selected != [TAB_ALL] and TAB_ALL in texts and (not headroom or headroom(1)):await _switch_tab(session, page, TAB_ALL)
            return set(), None
        if initiated and TAB_INITIATED not in texts:
            _log('initiated_missing', tabs=len(texts));initiated = False
        if headroom and not headroom(3 if initiated else 2):
            _log('budget')
            return set(), None
        ok, state = await _switch_tab(session, page, TAB_GREETING)
        ids = set(state.get('rows') or []) if ok else set()
        if not ok:_log('unrendered')
        # 12-22 issue #39：行上的时间一并读下（只读，不计页面操作）；中断后再往下读几屏，读完回到顶部，下次仍从第一屏读起。
        shown = {r['chat_id']: r for r in await _bound_read(page, ROWS_JS) or [] if r.get('chat_id') in ids} if ids else {}
        deeper = 0
        if ids and further and (not headroom or headroom((2 if initiated else 1) + further + 1)):
            scroll = lambda mode: _bound_read(page, TAB_SCROLL_JS.replace('MODE', json.dumps(mode)))
            while deeper < further:
                moved = await _paced_scroll(session, scroll, 'next')
                if not moved:break
                deeper += 1
                new = [r for r in await _bound_read(page, ROWS_JS) or [] if r.get('chat_id') and r['chat_id'] not in shown]
                for r in new:shown[r['chat_id']] = r;ids.add(r['chat_id'])
                if not new or moved.get('end') or moved.get('moved') is False:break
            await _paced_scroll(session, scroll, 'top')
        started = None
        if initiated:
            ok, state = await _switch_tab(session, page, TAB_INITIATED)
            started = set(state.get('rows') or []) if ok else None
            if not ok:_log('initiated_unrendered')
        back, _ = await _switch_tab(session, page, TAB_ALL)
        if not back:_log('return_failed', level='error')  # 停在“新招呼”上：下一轮读列表前先点回“全部”
        session._liepin_greetings = {'rows': {i: shown.get(i, {}) for i in ids}, 'started': started, 'further': deeper}
        _log('read', count=len(ids), **({'initiated': len(started)} if started is not None else {}))
        return ids, started
    except ActionBudgetExhausted:
        _log('budget')
        return set(), None
    except Exception as exc:
        _tab_error('greeting_failed', exc)
        try:await _switch_tab(session, page, TAB_ALL)
        except Exception as again:_tab_error('return_failed', again)
        return set(), None


async def release_selection(session):
    """处理完一个会话后让会话区回到“未选中会话”（12-01 任务 0：点“新招呼”再点回“全部”，两次普通点击，不耗整页跳转）。
    本来就没选中返回 True、不点；没有标签可切或余量不够时什么都不做、返回 False（管理员 12-01 接受先已读、后回复）。"""
    from .account_execution import ActionBudgetExhausted
    try:  # 12-01 3a 终审 M2：开头找沟通页、读标签出错同样只放下这次取消选中（风险提示和页面级问题照常抛出）
        page = _selection_page(session)
        state = await _bound_read(page, TABS_JS) or {}
        if not isinstance(state, dict):raise TypeError('标签状态读不出')
    except Exception as exc:
        _tab_error('release_failed', exc)
        return False
    if not state.get('header') and not state.get('active'):return True
    texts = [t.get('text') for t in state.get('tabs') or []]
    headroom = getattr(session, 'page_budget_headroom', None)
    if TAB_GREETING not in texts or TAB_ALL not in texts or (headroom and not headroom(2)):
        _log('release_skipped', tabs=len(texts))
        return False
    try:
        if not (await _switch_tab(session, page, TAB_GREETING))[0]:
            await _switch_tab(session, page, TAB_ALL)
            _log('release_failed')
            return False
        back, state = await _switch_tab(session, page, TAB_ALL)
    except ActionBudgetExhausted:
        _log('release_budget')
        return False
    except Exception as exc:  # 12-01 审阅修复 1：回复已经发出，切标签出错只记下、不抛（风险提示和页面级问题照常抛出）
        _tab_error('release_failed', exc)
        # 12-01 3a 终审 M2：停在“新招呼”上之后的行在列表里找不到（误报 target_row_missing），再试一次点回“全部”。
        try:await _switch_tab(session, page, TAB_ALL)
        except Exception as again:_tab_error('return_failed', again)
        return False
    released = back and not state.get('header') and not state.get('active')
    _log('released' if released else 'release_failed')
    return released


async def include_chat_rows(session, rows, chat_ids):
    """把已知、但被虚拟列表滚出可视区的会话行并入本轮。只滚动查找（每段计入页面操作预算），不点击。"""
    wanted = [chat_id for chat_id in chat_ids if chat_id and chat_id not in {row['chat_id'] for row in rows}]
    if not wanted:return rows
    found = list(rows);seen = {row['chat_id'] for row in found}
    snap = _fresh_round(session)
    targets = wanted
    if snap:
        for chat_id, row in snap['revealed'].items():
            if chat_id not in seen:found.append(row);seen.add(chat_id)
        if all(chat_id in seen or chat_id in snap['scanned'] for chat_id in wanted):return found
        known = {r['chat_id'] for r in snap['rows']} | set(snap['revealed'])
        targets = [chat_id for chat_id in dict.fromkeys([*wanted, *snap['targets']]) if chat_id not in known and chat_id not in snap['scanned']]
        if not targets:return found
    at = {'pos': None}
    async def scroll(mode):
        state = await evaluate(session, LIST_SCROLL_JS.replace('MODE', json.dumps(mode)))
        at['pos'] = (state or {}).get('pos');return state
    async def collect():
        for row in await evaluate(session, ROWS_JS):
            if row['chat_id'] not in seen:
                found.append(row);seen.add(row['chat_id'])
                if snap:snap['revealed'][row['chat_id']] = dict(row);_note_position(session, row['chat_id'], at['pos'])
        return all(chat_id in seen for chat_id in targets)
    _, end = await _reveal(scroll, collect, session, start='next' if snap and snap.get('at_top') else 'top')
    if snap and _fresh_round(session) is snap:snap['scanned'].update(targets);snap['list_end'] = snap['list_end'] or end
    return found


def _unread_refused():
    return ChatSelectionUnavailable('只读接入期间不打开有未读来信的会话，只放下这一条；未打开、未发送', stage='readonly_guard', reason='readonly_unread')


async def select_chat_row(session, chat_id):
    """点开一条会话（本批唯一的点击）：节奏器放行后先当场再读这一行，有未读来信就不点；位置稳定后普通点击。"""
    _valid_id(chat_id)
    selector = chat_row_for(chat_id)
    row_js = '(()=>{' + inject(_ROW_EXT) + 'const e=Array.from(document.querySelectorAll(' + json.dumps(selector) + ')).filter(vis);return e.length===1?{unread:unreadRow(e[0])}:{count:e.length};})()'
    point_js = '(()=>{const e=Array.from(document.querySelectorAll(' + json.dumps(selector) + ')).find(e=>{const r=e.getBoundingClientRect();return r.width&&r.height});if(!e)return null;const r=e.getBoundingClientRect();for(const fy of [0.5,0.7,0.3]){const x=r.left+r.width*0.5,y=r.top+r.height*fy;const hit=document.elementFromPoint(x,y);if(hit&&(hit===e||e.contains(hit)))return {x:r.width*0.5,y:r.height*fy,left:r.left,top:r.top,width:r.width,height:r.height};}return null;})()'
    scroll = '(()=>{const e=Array.from(document.querySelectorAll(' + json.dumps(selector) + ')).find(e=>{const r=e.getBoundingClientRect();return r.width&&r.height});if(e)e.scrollIntoView({block:"center",inline:"nearest",behavior:"instant"});})()'
    page = _selection_page(session)
    guard = not _writes_enabled()  # 12-01 3a：可写时解除未读保护
    if guard and (await _bound_read(page, row_js) or {}).get('unread'):raise _unread_refused()  # 点击前不占页面操作：看到未读直接放下
    stage = 'pacing'
    async def select():
        nonlocal stage
        stage = 'resolve_page'
        page = _selection_page(session)
        session._liepin_selection_page = page
        loc = page.locator(selector + ':visible')
        stage = 'locate'
        count = await asyncio.wait_for(loc.count(), timeout=5)
        if count == 0:
            stage = 'reveal'
            async def scroll_list(mode):return await _bound_read(page, LIST_SCROLL_JS.replace('MODE', json.dumps(mode)))
            async def row_visible():
                nonlocal count
                count = await asyncio.wait_for(loc.count(), timeout=5)
                return bool(count)
            known = _known_position(session, chat_id)
            if known is None or not await _paced_scroll(session, scroll_list, known) or not await row_visible():
                await _reveal(scroll_list, row_visible, session)
            stage = 'locate'
        if count != 1:raise ChatSelectionUnavailable('会话行暂不唯一，下轮重新读取', stage=stage, reason='row_not_unique')
        stage = 'readonly_guard'
        if guard and (await _bound_read(page, row_js) or {}).get('unread'):raise _unread_refused()  # 节奏等待期间来了新消息：同样不点
        stage = 'focus'
        if _chat_round(session):_chat_round(session)['at_top'] = False
        if hasattr(page, 'bring_to_front'):await asyncio.wait_for(page.bring_to_front(), timeout=5)
        stage = 'scroll'
        await _bound_read(page, scroll)
        stage = 'stability'
        previous = None;point = None
        for _ in range(8):
            current = await _bound_read(page, point_js)
            if current and previous and all(abs(current[k] - previous[k]) < 1 for k in current):point = current;break
            previous = current
            await asyncio.sleep(.15)
        if not point:raise ChatSelectionUnavailable('会话列表仍在移动或被遮挡，下轮重新读取', stage=stage, reason='moving_or_obscured')
        if session.page is not page or not is_chat_page(page):raise ChatSelectionUnavailable('沟通标签页已变化，停止旧操作；未执行发送', stage=stage, reason='page_changed')
        stage = 'click'
        await asyncio.wait_for(loc.click(position={k: point[k] for k in ('x', 'y')}, timeout=5000), timeout=12)
        stage = 'settle'
    try:await session._act('click', select)
    except Exception as exc:
        if type(exc).__name__ == 'TimeoutError':raise _selection_timeout(stage, exc) from exc
        raise


def daily_reload_gate(db, today=None):
    """每条会话每个本地日最多整页重载一次（boss_chat.daily_reload_gate，记录类型按平台分开：RELOAD_KIND）。"""
    return _daily_reload_gate(db, today, kind=RELOAD_KIND)


async def refresh_chat_list(session, before_reload=None):
    """列表行和本地对不上时整页重新打开沟通页再读列表。有草稿、登录、验证、弹窗时不刷新。before_reload 在真正跳转前才调用。"""
    page = _selection_page(session)
    state = await _settled_guard_state(page, session)
    if not isinstance(state, dict):raise ChatSelectionUnavailable('无法核验输入框是否有草稿，未刷新页面', stage='recover_guard', reason='editor_unavailable')
    for key, reason, text in (('login', 'login_required', '登录已失效'), ('challenge', 'verification_required', '平台要求验证'), ('has_draft', 'draft_present', '发现未发送的草稿，已保留原内容'),
                              ('unknown_dialog', 'unknown_dialog', '页面有未识别的弹窗')):
        if state.get(key):raise ChatSelectionUnavailable(text + '，未刷新页面', stage='recover_guard', reason=reason)
    from .pacing import lognormal
    async def reload():
        if before_reload is not None:before_reload()
        list_changed(session, 'reload')
        await asyncio.wait_for(page.goto(CHAT_URL, wait_until='domcontentloaded', timeout=15000), timeout=20)
        await asyncio.sleep(lognormal(1.6, 0.45, 0.7, 5))
    await session._act('navigate', reload)
    session.page = session._liepin_chat_page = page
    return await evaluate(session, ROWS_JS)


async def _find_row(session, chat_id, rows):
    """本轮列表里找目标行：先看已读到的行和本轮滚出来的行，还没有就逐屏滚动查找。返回 (行列表, 是否已到底)。"""
    matches = [r for r in rows if r['chat_id'] == chat_id]
    known = None if matches else _known_row(session, chat_id)
    snap = _fresh_round(session)
    if known:return [known], False
    if not rows or matches or (snap and chat_id in snap['scanned']):return matches, False
    async def scroll(mode):return await evaluate(session, LIST_SCROLL_JS.replace('MODE', json.dumps(mode)))
    async def present():
        nonlocal matches
        matches = [r for r in await evaluate(session, ROWS_JS) if r['chat_id'] == chat_id]
        return bool(matches)
    _, end = await _reveal(scroll, present, session)
    return matches, end


def _missing(matches, list_end):
    exc = ChatSelectionUnavailable('当前列表没有唯一目标会话，未打开', stage='locate', reason='target_row_missing' if not matches else 'row_not_unique')
    exc.diagnostics['list_end'] = bool(list_end and not matches)
    return exc


async def _listed_identity(session, row, chat_id, receiver, reload_gate=None):
    """列表行上的称呼和本地不一致：每天最多整页重载一次再看；仍不一致（或今天已重载过）只放下这一条。行上没有沟通职位，岗位只在点开后核验。"""
    name = (row.get('receiver') or '').strip()
    if not name or name == receiver:return row
    if reload_gate is not None and not reload_gate(chat_id):
        from .logbook import log
        log('state', type='chat_reload_skipped', chat_id=chat_id, actor='executor', reason='reloaded_today', platform='liepin')
        exc = ChatSelectionUnavailable('目标会话今天已整页重载核对过一次仍对不上，只放下这一条，明天再重载核对；未打开', stage='list_identity', reason='list_identity_mismatch', error_level='item', error_code='identity_mismatch')
        exc.diagnostics['reload_skipped'] = True
        raise exc
    consume = getattr(reload_gate, 'consume', None)
    fresh = await (refresh_chat_list(session, before_reload=lambda: consume(chat_id)) if consume else refresh_chat_list(session))
    matches, end = await _find_row(session, chat_id, fresh)
    if len(matches) != 1:raise _missing(matches, end)
    if (matches[0].get('receiver') or '').strip() != receiver:
        raise ChatSelectionUnavailable('目标会话的收件人信息变化，未打开', stage='list_identity', reason='list_identity_mismatch')
    return matches[0]


async def open_conversation(session, chat_id, receiver, job_title, reload_gate=None):
    """打开并核实一条会话：有未读来信不打开；已经点开并核实的不再点；点开后头部身份核实不了就放下这一条。"""
    _valid_id(chat_id)
    rows = await _listed_rows(session)
    matches, list_end = await _find_row(session, chat_id, rows)
    if len(matches) != 1:raise _missing(matches, list_end)
    guard = not _writes_enabled()
    if guard and matches[0].get('unread'):raise _unread_refused()
    row = await _listed_identity(session, matches[0], chat_id, receiver, reload_gate)
    if guard and row.get('unread'):raise _unread_refused()
    current = await read_conversation(session, chat_id, receiver, job_title, required=False, page=_selection_page(session))
    if current.get('valid'):return current
    if current.get('reason_code') == 'readonly_unread':raise _unread_refused()
    try:await select_chat_row(session, chat_id)
    except ChatSelectionUnavailable as exc:
        if exc.diagnostics['stage'] != 'click' or exc.diagnostics['exception_type'] != 'TimeoutError':raise
        page = getattr(session, '_liepin_selection_page', session.page)
        return await verify_after_click_timeout(lambda: read_conversation(session, chat_id, receiver, job_title, required=False, page=page), lambda snapshot: snapshot.get('valid'), exc)
    from .pacing import lognormal
    snapshot = {}
    # 点了之后右侧会话区可能还没画出来：有上限地再读几次；详情一直没打开才再点一次（最多 2 次点击）。
    for click_index in range(2):
        if click_index:
            await asyncio.sleep(lognormal(2.2, 0.45, 1.0, 6))
            try:await select_chat_row(session, chat_id)
            except ChatSelectionUnavailable as exc:
                if exc.diagnostics.get('stage') != 'click' or exc.diagnostics.get('exception_type') != 'TimeoutError':raise
        for _ in range(5):
            snapshot = await read_conversation(session, chat_id, receiver, job_title, required=False)
            if snapshot.get('valid'):return snapshot
            if snapshot.get('reason_code') == 'readonly_unread':raise _unread_refused()
            # 12-03 现场（候选人 12）：头部姓名先画出来、“沟通职位”还空着时是还在加载，不是对不上；有上限地再读。职位已显示仍对不上才立刻放下。
            if snapshot.get('reason_code') == 'header_identity_unverified' and (snapshot.get('evidence') or {}).get('header_jobs'):break
            await asyncio.sleep(lognormal(0.8, 0.4, 0.35, 2.5))
        if snapshot.get('reason_code') != 'detail_not_open':break
    error = ChatSelectionUnavailable('打开后的会话头部身份未核实，未发送', stage='verify_identity', reason=snapshot.get('reason_code') or 'header_identity_unverified')
    _note_header_jobs(error, snapshot.get('evidence'))
    raise error


async def current_identity(session, job_title, *, page=None, chat_id=None, receiver=None):
    expression = '(()=>{const r=(' + IDENTITY_READER_JS + ')(' + json.dumps(job_title) + ',' + json.dumps(chat_id) + ',' + json.dumps(receiver) + ',' + json.dumps(not _writes_enabled()) + ');delete r.headerElement;return r;})()'
    result = await _bound_read(page, expression) if page is not None else await evaluate(session, expression)
    session._liepin_identity_probe = {k: result.get(k) for k in ('reason_code', 'evidence')} if result else {}
    return result if result and result.get('valid') else None


async def _identity_any(session, titles, **kw):
    """按一组可接受的职位名逐个只读核实头部（只读，不点击）；第一个对上的返回，都对不上返回 None（核实记录留最后一次的）。"""
    for title in titles:
        identity = await current_identity(session, title, **kw)
        if identity:return identity
    return None


async def inspect_row(session, row, job_title):
    """读一条还没绑定的会话：有未读来信不打开；点开后按实际头部核实身份。job_title 可以是一组可接受的职位名（import_titles），返回的 job_title 是对上的那个。"""
    _valid_id(row.get('chat_id', ''), '历史会话标识不合法')
    if row.get('unread') and not _writes_enabled():raise _unread_refused()
    receiver = (row.get('receiver') or '').strip() or None;titles = _titles(job_title)
    try:await select_chat_row(session, row['chat_id'])
    except ChatSelectionUnavailable as exc:
        if exc.diagnostics['stage'] != 'click' or exc.diagnostics['exception_type'] != 'TimeoutError':raise
        page = getattr(session, '_liepin_selection_page', session.page)
        return await verify_after_click_timeout(lambda: _identity_any(session, titles, page=page, chat_id=row['chat_id'], receiver=receiver),
                                                lambda identity: identity and identity['chat_id'] == row['chat_id'], exc)
    page = getattr(session, '_liepin_selection_page', getattr(session, 'page', None))
    for _ in range(5):
        identity = await _identity_any(session, titles, page=page, chat_id=row['chat_id'], receiver=receiver)
        if identity and identity['chat_id'] == row['chat_id']:return identity
        if getattr(session, '_liepin_identity_probe', {}).get('reason_code') in ('header_identity_unverified', 'readonly_unread'):break
        await asyncio.sleep(.6)
    probe = getattr(session, '_liepin_identity_probe', {})
    reason = probe.get('reason_code') or 'header_identity_unverified'
    if reason == 'readonly_unread':raise _unread_refused()
    error = ChatSelectionUnavailable('历史会话的收件人或岗位尚未核实，未发送', stage='verify_identity', reason=reason)
    error.diagnostics['identity_evidence'] = probe
    _note_header_jobs(error, probe.get('evidence'))
    raise error


async def read_conversation(session, chat_id, receiver, job_title, *, required=True, page=None):
    """读当前打开的会话（同一次读取里先看弹窗、风险提示和登录）；收件人、沟通职位核不实时 required 抛 ChatSelectionUnavailable。"""
    expr = SNAPSHOT_JS.replace('GUARD_UNREAD', json.dumps(not _writes_enabled())).replace('CHAT_ID', json.dumps(chat_id)).replace('EXPECTED_NAME', json.dumps(receiver)).replace('EXPECTED_TITLE', json.dumps(job_title))
    data = await _bound_read(page, expr) if page is not None else await evaluate(session, expr)
    data = data if isinstance(data, dict) else {'valid': False, 'reason_code': 'detail_not_open'}
    _check_state(session, data.pop('guard', None))
    if required and not data.get('valid'):
        if data.get('reason_code') == 'readonly_unread':raise _unread_refused()
        error = ChatSelectionUnavailable(data.get('reason', '会话未核实'), stage='verify_identity', reason=data.get('reason_code', 'header_identity_unverified'))
        _note_header_jobs(error, data.get('evidence'))
        raise error
    if data.get('valid'):
        if not data.get('messages') and required:
            raise ChatSelectionUnavailable('尚未识别真实消息列表，停止自动沟通，需适配当前页面', stage='read_messages', reason='message_list_unavailable')
        occurrence = {}
        for msg in data['messages']:
            basis = json.dumps([chat_id, msg['direction'], msg['text'], msg['timestamp'], msg['attachment']], ensure_ascii=False)
            occurrence[basis] = occurrence.get(basis, 0) + 1
            msg['external_id'] = msg['platform_id'] or 'observed:' + hashlib.sha256((basis + str(occurrence[basis])).encode()).hexdigest()
        data['fingerprint'] = hashlib.sha256(json.dumps(data['messages'], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    _log_card_probes(data, chat_id)
    return data


_PROBED = set()


def _log_card_probes(data, chat_id):
    """12-08 候选人 34、107：认不出的来信卡片每条记一次诊断（不含候选人写的文字，同一进程里同一条消息不重复记）。"""
    probes = data.pop('card_probes', None) or []
    messages = data.get('messages') or []
    for probe in probes:
        index = probe.pop('index', None)
        if not isinstance(index, int) or not 0 <= index < len(messages):continue
        external_id = messages[index]['external_id']
        if external_id in _PROBED:continue
        if len(_PROBED) > 2000:_PROBED.clear()
        _PROBED.add(external_id)
        from .logbook import log
        log('state', type='liepin_card_probe', actor='executor', platform='liepin', chat_ref=hashlib.sha256(str(chat_id).encode()).hexdigest()[:12], external_id=external_id, probe=probe)


async def recover_chat_selection(session):
    """只做“回到沟通页并确认列表可读”：不刷新、不点击、不清草稿、不替人登录。返回 {'status':'recovered'|'blocked','reason':...}。"""
    def blocked(reason):return {'status': 'blocked', 'reason': reason, 'requires_admin': True, 'page_reloaded': False}
    if _login_url(getattr(session.page, 'url', '')):return blocked('login_required')
    try:page = _selection_page(session)
    except ChatSelectionUnavailable as exc:
        if exc.diagnostics.get('reason') != 'page_missing' or not hasattr(session, 'navigate'):return blocked(exc.diagnostics['reason'])
        try:await _goto_chat(session)
        except SourcingError as error:return blocked(error.error_code or 'page_missing')
        try:page = _selection_page(session)
        except ChatSelectionUnavailable as again:return blocked(again.diagnostics['reason'])
    try:state = await _settled_guard_state(page, session)
    except Exception as exc:
        if type(exc).__name__ == 'TimeoutError':raise _selection_timeout('recover_guard', exc) from exc
        raise
    if not isinstance(state, dict):return blocked('editor_unavailable')
    if session.page is not page or not is_chat_page(page):return blocked('page_changed')
    for key, reason in (('login', 'login_required'), ('login_notice', 'login_required'), ('challenge', 'verification_required'), ('has_draft', 'draft_present'), ('unknown_dialog', 'unknown_dialog')):
        if state.get(key):return blocked(reason)
    if not state.get('chat_rows') and not state.get('editor_count'):return blocked('editor_unavailable')
    session._liepin_chat_page = page
    return {'status': 'recovered', 'page_reloaded': False}


RECEIPT_READS = 8


async def _clear_own_text(session, binding, text, editor):
    """只删自己刚打、与正文逐字一致的文字（同 boss_chat._clear_own_text）；删不掉或内容不一致都返回 False，不抛异常。"""
    try:
        now = await read_conversation(session, binding['chat_id'], binding['receiver'], binding['job_title'], required=False)
        if now.get('editor_value') != text:return False
        act = getattr(session, '_tidy', None) or session._act
        await act('type', lambda: editor.fill('', timeout=20000))
        after = await read_conversation(session, binding['chat_id'], binding['receiver'], binding['job_title'], required=False)
        return after.get('editor_value', None) == ''
    except Exception:
        return False


async def send_once(session, binding, text, before, *, pre_send=None):
    """发一条文字（12-01 3a 设计 5.4，合同同 boss_chat.send_once）。只读平台直接抛 PlatformWriteDisabled（页面级，暂停该平台任务并生成待办），什么都不做。
    点发送前任何一步对不上抛 SendAborted（一定没发出；自己打的字尽量删掉）。点一次之后有限次轮询（pacing.jitter，最多 RECEIPT_READS 次），
    恰好一条新的我方消息、文字逐字相同、发送中图标已隐藏且显示送达或已读才返回回执；拿不到返回 None（主循环记 delivery_unknown，不重发）。
    pre_send 抛 SourcingError 或返回 False 都不点（返回 None 照常，与 BOSS 调用方一致）。"""
    if not _writes_enabled():raise PlatformWriteDisabled()
    from .account_execution import ActionBudgetExhausted
    from .boss_chat import typing_aborted
    from .browser import typing
    from .logbook import log
    from .pacing import jitter
    chat_id, receiver, title = binding['chat_id'], binding['receiver'], binding['job_title']
    now = await read_conversation(session, chat_id, receiver, title)
    if now['fingerprint'] != before['fingerprint'] or now['editor_count'] != 1:
        raise SendAborted('阅读后会话变化或输入框不唯一，未发送', reason='changed_before_typing', typed=False, cleared=False)
    if now.get('editor_value', '').strip():raise SendAborted('输入框已有人工草稿，自动沟通未覆盖', reason='existing_draft', typed=False, cleared=False)
    headroom = getattr(session, 'page_budget_headroom', None)
    if headroom and not headroom(2):raise SendAborted('页面操作预算不够输入并点击发送，未输入、未发送', reason='action_budget', typed=False, cleared=False)
    page = _selection_page(session)
    editor, _ = await _target(page, 'chat.editor')
    if editor is None:raise SendAborted('无法核实唯一会话输入框', reason='editor_unavailable', typed=False, cleared=False)
    try:await session._act('type', typing(text, lambda: editor.fill(text, timeout=20000)))  # 浏览器的 fill 已拟人化：先清空，再逐键输入
    except ActionBudgetExhausted as exc:raise SendAborted(str(exc), reason='action_budget', typed=False, cleared=False) from exc
    except Exception as exc:raise await typing_aborted(session, text, editor, lambda: read_conversation(session, chat_id, receiver, title, required=False), exc) from exc

    async def abort(message, reason):
        cleared = await _clear_own_text(session, binding, text, editor)
        raise SendAborted(message + ('；已删除未发送的文字' if cleared else '；未能删除输入框里的文字'), reason=reason, typed=True, cleared=cleared)
    try:fresh = await read_conversation(session, chat_id, receiver, title)
    except Exception as exc:await abort('输入后读取会话失败（' + type(exc).__name__ + '），未点击发送', 'reread_failed')
    if fresh['fingerprint'] != before['fingerprint']:await abort('输入期间收到新消息，停止本次发送', 'reply_during_typing')
    if fresh.get('editor_value') != text:await abort('输入后的正文与本次消息不一致，未点击发送', 'text_mismatch')
    try:button, info = await _target(page, 'chat.send')
    except Exception as exc:await abort('输入后核对发送按钮失败（' + type(exc).__name__ + '），未点击发送', 'reread_failed')
    if button is None or info.get('disabled'):await abort('发送按钮不唯一或不可点', 'send_button_not_unique')
    if pre_send:
        try:allowed = pre_send()
        except SourcingError as exc:await abort(str(exc), 'action_budget' if headroom and not headroom(1) else 'not_authorized')
        if allowed is False:await abort('发送前授权核对未通过，未点击发送', 'not_authorized')
    list_changed(session, 'send')  # 点了发送列表顺序就会变，本轮列表缓存作废
    try:await session._act('click', lambda: button.click(timeout=5000))
    except ActionBudgetExhausted as exc:await abort(str(exc), 'action_budget')  # 预算拒绝发生在点击之前，没有点出去
    log('action', type='liepin_send_clicked', chat_id=chat_id, actor='executor', reason='authorized_send', platform='liepin')
    prior = {m['external_id'] for m in before['messages']}
    for _ in range(RECEIPT_READS):
        await asyncio.sleep(jitter(1.0))
        current = await read_conversation(session, chat_id, receiver, title, required=False)
        if not current.get('valid') and current.get('reason_code') == 'target_row_missing':
            # 发送后会话跳到列表顶部：只把列表滚回顶部再读，不点击、不重发（照常计数，不被预算拦下，回执必须读完）。
            _spend_scroll(session, exempt=True)
            await evaluate(session, LIST_SCROLL_JS.replace('MODE', json.dumps('top')))
            continue
        if not current.get('valid'):continue
        new = [m for m in current['messages'] if m['external_id'] not in prior and m['direction'] == 'out']
        if len(new) == 1 and new[0]['text'] == text and new[0]['status'] in ('delivered', 'read'):
            return {'evidence': '同一会话出现新增出站消息，正文逐字一致、发送中图标已隐藏且显示送达或已读', 'chat_id': chat_id, 'message_id': new[0]['external_id'], 'url': CHAT_URL,
                    'at': time.time(), 'delivery_status': new[0]['status'], 'status_evidence': new[0].get('status_evidence'), 'text_sha256': hashlib.sha256(text.encode()).hexdigest()}
    log('action', type='liepin_send_receipt_missing', chat_id=chat_id, actor='executor', reason='no_matching_bubble', platform='liepin')
    return None
