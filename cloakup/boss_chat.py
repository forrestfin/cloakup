"""Visible BOSS 沟通-menu adapter. DOM reads stay local, sends use humanized UI.

Fail closed when a row/header/editor/message direction cannot be established.
No undocumented HTTP messaging endpoints, JS click, JS input or retry of sends.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from urllib.parse import urlparse

from .boss_contact import _observation
from .access import RISK_FLASH_JS,RISK_NOTICE_JS,is_boss_url,boss_risk_notice,boss_risk_source,state_risk,stop_for_risk_notice
from .boss_selectors import CHALLENGE_RE,inject,selector as registered,chat_row_for,observe as observe_locators,mark_healthy
from .account_execution import ScrollLimited
from .sourcing import SourcingError

CHAT_URL = 'https://www.zhipin.com/web/chat/index'

# data-id is the platform's actual conversation key, distinct from geek_id.
ROWS_JS = inject(r'''(()=>{const rows=Array.from(document.querySelectorAll('@@chat.row@@')).filter(e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0}).filter(e=>/^[1-9]\d*-\d+$/.test(e.getAttribute('data-id')||''));return rows.map(e=>({chat_id:e.getAttribute('data-id'),text:(e.innerText||'').trim(),receiver:e.querySelector('@@chat.row_name@@')?.innerText.trim(),job_title:e.querySelector('@@chat.row_job@@')?.innerText.trim(),class_name:e.className,unread:!!Array.from(e.querySelectorAll('@@chat.row_unread@@')).find(n=>{const r=n.getBoundingClientRect();return r.width>0&&r.height>0})}));})()''')

# 12-09 诊断：列表里被判为未读的行数，以及命中未读标记的是哪种元素（类名｜标签｜文字长度）。只有计数，不读行文字、称呼、会话标识。
# 单独一段脚本，不改 ROWS_JS（tests/test_boss_selectors.py 逐字校验）。
UNREAD_PROBE_JS = inject(r'''(()=>{const vis=n=>{const r=n.getBoundingClientRect();return r.width>0&&r.height>0};const rows=Array.from(document.querySelectorAll('@@chat.row@@')).filter(vis);const out={};const counted=[];let unread=0;for(const e of rows){const hit=Array.from(e.querySelectorAll('@@chat.row_unread@@')).filter(vis);if(hit.length)unread++;if(hit.some(n=>/^\d+\+?$/.test((n.innerText||'').trim()))&&e.getAttribute('data-id'))counted.push(e.getAttribute('data-id'));for(const n of hit){const k=String(n.className||'').slice(0,60)+'|'+(n.tagName||'').toLowerCase()+'|'+((n.innerText||'').trim().length);out[k]=(out[k]||0)+1;}}return {rows:rows.length,unread,classes:out,counted};})()''')


async def unread_probe(session):
    """读一次未读标记的诊断数据（见 UNREAD_PROBE_JS）；只读，不算页面操作。"""
    return await evaluate(session, UNREAD_PROBE_JS)

# 列表为空时找“全部”筛选入口（只读，给出唯一的 CSS 路径），清掉残留的“未读”筛选。
FILTER_PROBE_JS = inject(r'''(()=>{const root=document.querySelector('@@chat.filter@@');if(!root)return null;const leaves=Array.from(root.querySelectorAll('*')).filter(e=>!e.children.length&&(e.innerText||'').trim()==='全部');if(leaves.length!==1)return null;let e=leaves[0],parts=[];for(;e&&e.nodeType===1;e=e.parentElement){if(e.id){parts.unshift('#'+CSS.escape(e.id));break;}const same=e.parentElement?Array.from(e.parentElement.children).filter(n=>n.tagName===e.tagName):[];parts.unshift(e.tagName.toLowerCase()+(same.length>1?':nth-of-type('+(same.indexOf(e)+1)+')':''));}return parts.join(' > ')})()''')

# One identity contract for imports, reads and pre-send verification.
IDENTITY_READER_JS = inject(r'''(title,chatId=null,expectedName=null)=>{
 // 零宽/软连字符不可见，不能让它们破坏整字段相等比较。
 const norm=v=>(v||'').replace(/\s+/g,'').replace(/[\u200b-\u200f\u2060-\u2064\ufeff\u00ad]/g,'').replace(/^[：:]+|[：:]+$/g,'');
 const visible=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0&&getComputedStyle(e).visibility!=='hidden'};
 // 元素实际渲染出的完整文字：只拼接有布局盒的文本节点，隐藏文字不计入。
 const renderedText=root=>{const w=document.createTreeWalker(root,NodeFilter.SHOW_TEXT);let s='';for(let n=w.nextNode();n;n=w.nextNode()){const p=n.parentElement;if(!p||getComputedStyle(p).visibility==='hidden')continue;const r=document.createRange();r.selectNodeContents(n);if(r.getClientRects().length)s+=n.textContent;}return norm(s)};
 const rows=Array.from(document.querySelectorAll('@@chat.row@@')).filter(visible).filter(e=>/^[1-9]\d*-\d+$/.test(e.getAttribute('data-id')||''));
 const selected=rows.filter(r=>r.classList.contains('selected'));
 const evidence={selected_rows:selected.length,visible_rows:rows.length,header_candidates:0,job_matched:0,name_matched:0,header_jobs:[],target_row_present:!chatId||rows.some(r=>r.getAttribute('data-id')===chatId)};
 if(selected.length>1)return {valid:false,reason_code:'selected_row_ambiguous',evidence};
 if(chatId&&selected.length===1&&selected[0].getAttribute('data-id')!==chatId)return {valid:false,reason_code:'selected_target_mismatch',evidence};
 const candidates=selected.length===1?selected:rows;
 const fields=root=>Array.from(root.querySelectorAll('*')).filter(visible).flatMap(e=>[...(!e.children.length?[e.innerText]:[]),...Array.from(e.childNodes).filter(n=>n.nodeType===3).map(n=>n.textContent)]).map(norm).filter(Boolean);
 const leaves=Array.from(document.querySelectorAll('@@chat.container@@ *')).filter(visible).filter(e=>!e.children.length&&/沟通职位/.test(e.innerText||''));
 const headers=new Set(),matches=new Map();
 for(const leaf of leaves){for(let e=leaf,i=0;e&&i<9;e=e.parentElement,i++){
  if(e.matches('@@chat.row_any@@')||e.querySelector('@@chat.row_any@@,@@chat.message@@,@@chat.editor@@'))break;
  if(!visible(e)||!(e.innerText||'').includes('在线简历'))continue;
  if(headers.has(e))continue;headers.add(e);evidence.header_candidates++;
  const values=fields(e),job=values.some(v=>v.replace(/^沟通职位[：:]?/,'')===norm(title));
  // 诊断用：头部“沟通职位”实际写的是什么（同一字段或紧随其后的字段），最多 3 条、每条 40 字。
  values.forEach((v,i)=>{if(!/^沟通职位/.test(v))return;const shown=(v.replace(/^沟通职位[：:]?/,'')||values[i+1]||'').slice(0,40);if(shown&&evidence.header_jobs.length<3&&!evidence.header_jobs.includes(shown))evidence.header_jobs.push(shown)});
  if(!job)continue;evidence.job_matched++;
  // A display name may be composed of multiple inline text spans.
  // Accept the entire name element only, never a substring of the header.
  const nameFields=Array.from(e.querySelectorAll('@@chat.header_name@@')).filter(visible)
   .map(n=>norm(n.innerText));
  // 姓名可能拆成多段并带认证徽标，外层也不一定是固定类名：
  // 仍只接受“某个头部元素渲染出的完整文字＝姓名”，不做子串匹配。
  const wholeTexts=Array.from(e.querySelectorAll('*')).map(renderedText).filter(Boolean);
  for(const row of candidates){
   const id=row.getAttribute('data-id'),rowJob=norm(row.querySelector('@@chat.row_job@@')?.innerText);
   if(rowJob&&rowJob!==norm(title))continue;
   const name=(row.querySelector('@@chat.row_name@@')?.innerText||((id===chatId)?expectedName:'')||'').trim();
   if(!name||(!values.includes(norm(name))&&!nameFields.includes(norm(name))&&!wholeTexts.includes(norm(name))))continue;
   if(expectedName&&norm(name)!==norm(expectedName))continue;
   evidence.name_matched++;
   matches.set(id,{chat_id:id,receiver:name,job_title:title,header:e.innerText,headerElement:e});
  }
 }}
 // 没有「沟通职位」头部时，右侧详情还没挂上，不能当成岗位名称不匹配。
 if(matches.size!==1)return {valid:false,reason_code:matches.size?'identity_ambiguous':!evidence.target_row_present?'target_row_missing':!evidence.header_candidates?'detail_not_open':!evidence.job_matched?'header_job_unverified':'header_name_unverified',evidence};
 const identity=Array.from(matches.values())[0];
 if(chatId&&identity.chat_id!==chatId)return {valid:false,reason_code:'selected_target_mismatch',evidence};
 return {valid:true,...identity,evidence};
}''')
IDENTITY_JS = r'''(()=>{const result=(IDENTITY_READER)(EXPECTED_TITLE);if(!result.valid)return null;delete result.headerElement;return result;})()'''.replace('IDENTITY_READER',IDENTITY_READER_JS)

# Status labels can be siblings of the bubble; never borrow a different message's label.
MESSAGE_STATUS_JS = inject(r'''(e,body)=>{
 const visible=n=>{const r=n.getBoundingClientRect();return r.width>0&&r.height>0};
 const leafMessages=root=>Array.from(root.querySelectorAll('@@chat.message@@')).filter(n=>!n.querySelector('@@chat.message@@'));
 let root=e;
 for(let depth=0;root&&depth<3;depth++,root=root.parentElement){
  if(root===document.body||root.id==='container'||root.querySelector('@@chat.row_any@@,@@chat.editor@@'))break;
  const messages=leafMessages(root);if(messages.some(n=>n!==e))break;
  const labels=Array.from(root.querySelectorAll('*')).filter(n=>!n.children.length&&visible(n)&&!(body&&(n===body||body.contains(n)))).map(n=>(n.innerText||'').trim());
  const error=labels.find(t=>/^(发送失败|重新发送|正在发送|网络异常)$/.test(t));
  if(error)return {status:'unknown',status_evidence:{label:error,scope:depth===0?'message':'single_message_wrapper'}};
  const label=labels.find(t=>t==='已读')||labels.find(t=>/^(已送达|送达)$/.test(t));
  if(label)return {status:label==='已读'?'read':'delivered',status_evidence:{label,scope:depth===0?'message':'single_message_wrapper'}};
 }
 return {status:'unverified'};
}''')

# Candidate and recruiter sides must be explicit CSS states, never inferred
# from matching text against a locally generated draft.
SNAPSHOT_JS = inject(r'''(()=>{
 const identity=(IDENTITY_READER)(EXPECTED_TITLE,CHAT_ID,EXPECTED_NAME);
 if(!identity.valid)return {valid:false,reason:'会话收件人或岗位未核实',reason_code:identity.reason_code,evidence:identity.evidence};
 const header=identity.headerElement,name=identity.receiver,title=identity.job_title;
 const cssPath=e=>{const a=[];for(;e&&e.nodeType===1;e=e.parentElement){if(e.id){a.unshift('#'+CSS.escape(e.id));break;}const siblings=e.parentElement?Array.from(e.parentElement.children).filter(n=>n.tagName===e.tagName):[];a.unshift(e.tagName.toLowerCase()+(siblings.length>1?':nth-of-type('+(siblings.indexOf(e)+1)+')':''));}return a.join(' > ')};
 const messageStatus=STATUS_FUNCTION;
 const selector='@@chat.message_snapshot@@';
 const nodes=Array.from(document.querySelectorAll(selector)).filter(e=>!e.querySelector('@@chat.message_system@@'));
 const messages=nodes.filter(e=>!nodes.some(n=>n!==e&&e.contains(n))).map(e=>{
   const cls=(e.className||'')+' '+(e.parentElement?.className||'');
   const out=!!e.querySelector('@@chat.message_out@@')||/(^|\s)(sent|self|mine|right|item-myself)(\s|$)/.test(cls);
   const inc=!!e.querySelector('@@chat.message_in@@')||/(^|\s)(received|other|left|item-friend)(\s|$)/.test(cls);
   const body=e.querySelector('@@chat.body_text_content@@')||e.querySelector('@@chat.body_message_text@@')||e.querySelector('@@chat.body_message_content@@')||e.querySelector('@@chat.body_text@@');
   const t=(body?.innerText||'').trim();
   const platformControl=/我想要?和您交换(?:微信|电话)|对方想发送(?:加密)?附件简历给您|已同意.{0,12}(?:发送|接收).{0,6}简历/.test(e.innerText||'');
   return {platform_id:e.getAttribute('data-mid')||e.getAttribute('data-msgid')||e.getAttribute('data-id')||e.id||'',
      platform_control:platformControl,direction:out&&!inc?'out':inc&&!out?'in':'unknown',text:t,
      ...messageStatus(e,body),
      timestamp:e.querySelector('time')?.getAttribute('datetime')||e.getAttribute('data-time')||'',
      resume_selector:cssPath(Array.from(e.querySelectorAll('*')).find(n=>!n.children.length&&(n.innerText||'').trim()==='点击预览附件简历')||e.querySelector('@@chat.attachment@@')),
      attachment:!!e.querySelector('@@chat.attachment@@'),
      resume:!platformControl&&(!!e.querySelector('@@chat.resume_card@@')||(/点击预览附件简历/.test(e.innerText||'')&&/\.(?:pdf|docx?|jpe?g|png)(?:\s|$)/i.test(e.innerText||''))||(/简历|resume|\bcv\b/i.test(e.innerText||'')&&!!e.querySelector('@@chat.file_card@@')))};});
 const editors=Array.from(document.querySelectorAll('@@chat.editor@@')).filter(e=>{const r=e.getBoundingClientRect();return r.width&&r.height});
 const sensitive=header.querySelectorAll('img').length;
 return {valid:true,chat_id:CHAT_ID,receiver:name,job_title:title,header:header.innerText,
         messages,editor_count:editors.length,editor_value:editors.length===1?(editors[0].value||editors[0].innerText||''):'',coverage:'当前沟通页已加载的消息；不代表平台全部历史'};
})()''')


def is_chat_page(page):
    try:
        parsed=urlparse(page.url)
        return not getattr(page,'is_closed',lambda:False)() and parsed.hostname=='www.zhipin.com' and parsed.path.rstrip('/')=='/web/chat/index'
    except (AttributeError,RuntimeError):return False


async def evaluate(session, expression):
    # Resolve at the read boundary: user navigation and site redirects can
    # invalidate a previously pinned Page without closing that Page object.
    pinned=getattr(session,'_boss_chat_page',None)
    if pinned is not None and is_chat_page(pinned):session.page=pinned
    elif not is_chat_page(session.page):
        alternatives=[p for p in getattr(getattr(session,'context',None),'pages',[]) if is_chat_page(p)]
        if len(alternatives)==1:session.page=alternatives[0]
        else:
            host=urlparse(session.page.url).hostname
            if host not in (None,'www.zhipin.com') or not hasattr(session,'navigate'):
                raise SourcingError('当前页面不在可恢复的沟通上下文，未执行读写')
            list_changed(session,'navigate')
            await session.navigate(CHAT_URL)
        await _observation(session)  # genuine login / challenge handoff, never a bypass
    if not is_chat_page(session.page):
        raise SourcingError('沟通页尚未就绪，未执行读写；请查看浏览器和登录待办')
    session._boss_chat_page=session.page
    return await _bound_read(session.page,expression)


async def _checked_menu(session):
    obs = await _observation(session)
    notice=boss_risk_notice(obs)
    if notice:stop_for_risk_notice(session,notice,boss_risk_source(obs))  # 平台风险提示即停，交给管理员
    if obs.raw.get('challenge'):
        raise SourcingError('平台出现校验，自动沟通已停止',error_level='page',error_code='verification_required')
    session._boss_chat_page=session.page


def importable(case, row):
    """列表上一条还没接手的会话能不能导入这个岗位（12-01 3a 设计 5.3 的平台入口）。
    12-10：行上读得出职位时按职位名全等（只去空白，与打开后的身份核验 IDENTITY_READER_JS 同一口径）；读不出才照旧看行文字里有没有岗位名。
    现场：两个岗位名只差大小写，行上是另一个岗位、行文字别处含本岗位名，本岗位每天把对方的会话各点开一次再放下。"""
    shown=_norm_job(row.get('job_title'))
    return shown==_norm_job(case['job']['label']) if shown else case['job']['label'] in row['text']


# 12-10 BOSS 现场（管理员确认，设计 docs/superpowers/specs/2026-12-10-boss-reply-first-design.md）：还没建档的新会话点开后核不上
# （14:16 一条定位超时当场中断这一轮，一条头部是别的职位让岗位进选中恢复、停首聊），列表里 8 条带未读数字的来信没人看。
# 本机没有这个人、也没有要发给它的消息：只放下这一条，与猎聘 12-04 同一口径。已建档会话的核验不变。
IMPORT_SKIP_KIND='chat_import_job_boss'
IMPORT_UNREADABLE_TRIES=2   # 单条原因认不出的新会话，当天最多点开这么多次
IMPORT_TIMEOUT_REASON='timeout'


def _norm_job(value):
    return re.sub(r'\s+','',str(value or ''))


def import_mismatch(exc, job_title):
    """还没建档的会话点开后，选中的正是这一行、头部只显示一个沟通职位且不是本岗位 → 返回头部职位；其余（读不出、多个职位）返回 None。"""
    diagnostics=getattr(exc,'diagnostics',None) or {}
    evidence=(diagnostics.get('identity_evidence') or {}).get('evidence') or {}
    jobs={_norm_job(v) for v in evidence.get('header_jobs') or [] if _norm_job(v) and not _norm_job(v).startswith('沟通职位')}
    if diagnostics.get('reason')!='header_job_unverified' or evidence.get('selected_rows')!=1 or not evidence.get('target_row_present') or len(jobs)!=1:return None
    shown=next(iter(jobs))
    return shown if shown!=_norm_job(job_title) else None


def import_gate(db, today=None, previous_day=None):
    """还没建档的会话每个本地日记下看到的结果（数据库 IMPORT_SKIP_KIND，跨重启保留）：
    gate(chat_id, job_title)：今天看过、是别的职位 → False；今天认不出已满 IMPORT_UNREADABLE_TRIES 次 → False；其余 True。
    gate.note(chat_id, shown)：记下看到的职位，shown 为空表示认不出（当天次数加一；连续几个自然日都认不出记在 streak，供待办用）。
    gate.clear(chat_id)：接手成功后清掉。"""
    if today is None:
        from .autonomy import day_key as today
    def yesterday():
        if previous_day is not None:return previous_day()
        from .autonomy import day_key
        return day_key(time.time()-86400)
    def prior_of(chat_id):
        try:return db.get(IMPORT_SKIP_KIND,chat_id)
        except FileNotFoundError:return {}
    def gate(chat_id, job_title):
        prior=prior_of(chat_id)
        if prior.get('day')!=today():return True
        if prior.get('job'):return prior['job']==_norm_job(job_title)
        return int(prior.get('tries') or 0)<IMPORT_UNREADABLE_TRIES
    def note(chat_id, shown):
        prior=prior_of(chat_id);day=today();same=prior.get('day')==day;blank=not _norm_job(shown)
        streak=0 if not blank else int(prior.get('streak') or 1) if same and not prior.get('job') else int(prior.get('streak') or 0)+1 if prior.get('day')==yesterday() and not prior.get('job') else 1
        db.put(IMPORT_SKIP_KIND,chat_id,{'chat_id':chat_id,'day':day,'job':_norm_job(shown),'tries':(int(prior.get('tries') or 0) if same else 0)+1,'streak':streak,'at':time.time()})
    def clear(chat_id):
        if prior_of(chat_id):db.delete(IMPORT_SKIP_KIND,chat_id)
    gate.note=note;gate.clear=clear
    return gate


def import_noted(db, chat_id):
    """这条会话有没有被导入闸记过（别的职位或认不出，不论哪天）：有就是本机没接手的会话，留在选中恢复里的旧待核验记录可以释放。"""
    try:return bool(db.get(IMPORT_SKIP_KIND,chat_id))
    except FileNotFoundError:return False


def unreadable_streaks(db, today=None, least=2):
    """今天仍认不出、且已连续 least 个自然日都认不出的新会话有几条（attention 用；只给条数，不给会话标识）。"""
    if today is None:
        from .autonomy import day_key as today
    day=today()
    return sum(1 for r in db.list(IMPORT_SKIP_KIND) if r.get('day')==day and not r.get('job') and int(r.get('streak') or 0)>=least)


async def open_menu(session):
    if urlparse(session.page.url).path != '/web/chat/index':
        list_changed(session,'navigate')
        await session.navigate(CHAT_URL)
    await _checked_menu(session)  # 登录、验证、风险提示每次都查，复用列表时也一样
    # 11-28 第三批 A：本轮已读过列表就直接复用，不再回顶部重读。
    snap=_fresh_round(session)
    if snap:return [dict(r) for r in snap['rows']]
    # 11-25 FDE交付工程师：上一轮打开老会话后虚拟列表停在下方，顶部的新来信行不在 DOM 里，新岗位的主动招呼一直没被读到。
    # 每次读列表前先把列表容器滚回顶部（只滚动，不点击）；在下方的已知会话仍由 include_chat_rows 滚出来。滚一次计 1 次页面操作并走节奏器。
    top=await _paced_scroll(session,lambda mode:evaluate(session,LIST_SCROLL_JS.replace('MODE',json.dumps(mode))),'top')
    rows = await evaluate(session, ROWS_JS)
    if not rows:
        for _ in range(4):
            await asyncio.sleep(.4)
            rows=await evaluate(session,ROWS_JS)
            if rows:break
    if not rows:
        # 列表为空时先做页面健康检查：卡在“加载中”、内容出不来只刷新 1 次，仍不行按页面级问题暂停任务（12-24 issue #86），
        # 有草稿、掉登录、平台验证时不刷新，交给原有流程处理。
        from . import page_health
        state=await page_health.heal(session,'chat')
        if state.get('reason')=='login_required':raise SourcingError('BOSS 已显示登录表单，请在专用窗口重新登录后继续；未执行联系',error_level='page',error_code='login_required')
        if state.get('reason')=='verification_required':raise SourcingError('平台出现校验，自动沟通已停止',error_level='page',error_code='verification_required')
        page_health.raise_if_blank(state,'chat')
        if state.get('healed_by'):
            await _checked_menu(session)
            for _ in range(10):
                rows=await evaluate(session,ROWS_JS)
                if rows:break
                await asyncio.sleep(.5)
    if not rows:
        # A retained 'unread' filter can hide a reply as soon as it is opened.
        # Reset only the message-list All filter, never a conversation editor.
        selector=await evaluate(session,FILTER_PROBE_JS)
        if selector:
            async def reset_filter():
                loc=session.page.locator(selector)
                if await loc.count()!=1:raise SourcingError('沟通列表全部过滤入口不唯一')
                await loc.click(timeout=5000)
            await session._act('click',reset_filter)
            for _ in range(6):
                await asyncio.sleep(.5);rows=await evaluate(session,ROWS_JS)
                if rows:break
    if not rows:
        # 11-28 第四批 B：自愈、清筛选后仍一行都没有：一次只读检查列表与会话区的定位，看是不是页面结构变了（会话区是发送类，失效即暂停）。
        await observe_locators(session,'chat',CHAT_LIST_CHECK,lambda expr:evaluate(session,expr))
    else:mark_healthy(session,('chat.row',))
    ids = [r['chat_id'] for r in rows]
    if len(ids) != len(set(ids)):
        raise SourcingError('沟通列表会话标识不唯一')
    _fill_round(session,rows,top.get('pos',0) if top else None)
    return rows


class ChatSelectionUnavailable(SourcingError):
    """Transient list layout problem; never a send failure."""

    def __init__(self,message,*,stage='selection',reason='unavailable',exception_type=None,error_level=None,error_code=None):
        super().__init__(message,error_level=error_level,error_code=error_code)
        self.diagnostics={'stage':stage,'reason':reason,'exception_type':exception_type}


def _note_header_jobs(error, evidence):
    """头部“沟通职位”实际显示的文字写进诊断，只取这个字段，便于查岗位名为什么对不上。"""
    jobs=[str(v)[:40] for v in ((evidence or {}).get('header_jobs') or [])][:3] if isinstance(evidence,dict) else []
    if jobs:error.diagnostics['header_jobs']=jobs


def _selection_page(session):
    """Resolve a page without navigation, before creating any bound locator."""
    pinned=getattr(session,'_boss_chat_page',None)
    if is_chat_page(pinned):page=pinned
    elif is_chat_page(session.page):page=session.page
    else:
        pages=[p for p in getattr(getattr(session,'context',None),'pages',[]) if is_chat_page(p)]
        if len(pages)!=1:
            raise ChatSelectionUnavailable('无法唯一核验沟通标签页，等待恢复；未执行发送',
                stage='resolve_page',reason='page_ambiguous' if pages else 'page_missing')
        page=pages[0]
    session.page=session._boss_chat_page=page
    return page


async def _bound_read(page,expression):
    from .dom_reader import read_dom
    def check():
        if not is_chat_page(page):
            raise ChatSelectionUnavailable('沟通标签页已变化，停止旧操作；未执行发送',stage='resolve_page',reason='page_changed')
    return await read_dom(page,expression,validate=check)


def _selection_timeout(stage,exc):
    # Classify known diagnostics without copying selectors, DOM or candidate text.
    text=str(exc).lower()
    reason=next((value for marker,value in (
        ('intercepts pointer events','obscured'),('not stable','moving'),
        ('outside of the viewport','outside_viewport'),('outside viewport','outside_viewport'),
        ('waiting for the page to respond','page_unresponsive')) if marker in text),'timeout')
    return ChatSelectionUnavailable('会话选择超时，下轮重新读取；未执行发送',
        stage=stage,reason=reason,exception_type=type(exc).__name__)


RECOVERY_GUARD_JS=inject(r'''(()=>{
 const editors=Array.from(document.querySelectorAll('@@chat.editor@@'));
 const visible=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const text=document.body?.innerText||'';
 return {editor_count:editors.length,
   has_draft:editors.some(e=>(e.value||e.innerText||'').trim().length>0),
   chat_rows:document.querySelectorAll('@@chat.row@@').length,
   login:!!Array.from(document.querySelectorAll('input[type="password"]')).find(visible)||
     !!Array.from(document.querySelectorAll('button')).find(e=>visible(e)&&/^(登录\/注册|扫码登录|密码登录|短信登录)$/.test((e.innerText||'').trim())),
   risk_notice:__RISK_NOTICE__,
   risk_flash:__RISK_FLASH__,
   challenge:__CHALLENGE__.test(text)||
     !!Array.from(document.querySelectorAll('iframe[src*="captcha"],iframe[src*="verify"],[class*="captcha"]')).find(visible)};
})()''').replace('__RISK_NOTICE__',RISK_NOTICE_JS).replace('__RISK_FLASH__',RISK_FLASH_JS).replace('__CHALLENGE__',CHALLENGE_RE)


# 浏览器刚启动或刚打开沟通页时，编辑器和会话列表都还没画出来（两者都是 0）。
# 这时不能当成“无法核验编辑器”直接暂停，先等页面画好再判断；有登录、验证或草稿则立刻返回。
RENDER_WAIT_READS = 8


def _unrendered(state):
    if not isinstance(state,dict):return True
    if state.get('login') or state.get('challenge') or state.get('has_draft') or state_risk(state)[0]:return False
    return not state.get('editor_count') and not state.get('chat_rows')


async def _settled_guard_state(page,session=None):
    """读恢复核验状态；页面出现平台风险提示时经 stop_for_risk_notice 立即暂停任务并抛出 PlatformRiskNotice（不当成平台验证）。"""
    from .pacing import lognormal
    state=await _bound_read(page,RECOVERY_GUARD_JS)
    for _ in range(RENDER_WAIT_READS):
        if not _unrendered(state):break
        await asyncio.sleep(lognormal(2.0,0.4,0.8,5))
        state=await _bound_read(page,RECOVERY_GUARD_JS)
    notice,source=state_risk(state)
    if notice:stop_for_risk_notice(session,notice,source)
    return state


LOGIN_PATHS=('/web/user','/login','/passport','/signin')


async def off_chat_problem(session):
    """当前标签页不是沟通页时只读看一次它是什么页：平台风险提示立即暂停并抛出 PlatformRiskNotice；登录表单、平台验证、登录地址返回原因，都不是返回 None。
    12-24 现场（issue #86）：沟通页被换成“账号可能存在异常访问行为，请完成以下验证”，原来只看地址，判成登录失效或页面变化。"""
    from .dom_reader import read_dom
    page=session.page;url=getattr(page,'url','') or '';state=None
    if is_boss_url(url):
        try:state=await read_dom(page,RECOVERY_GUARD_JS)
        except asyncio.CancelledError:raise
        except Exception:pass  # 读不出来时按地址判断，与原来相同
    state=state if isinstance(state,dict) else {}
    notice,source=state_risk(state)
    if notice:stop_for_risk_notice(session,notice,source)
    if state.get('login'):return 'login_required'
    if state.get('challenge'):return 'verification_required'
    return 'login_required' if any(p in urlparse(url).path.lower() for p in LOGIN_PATHS) else None


async def recover_chat_selection(session):
    """One guarded menu reload. Never discard drafts, bypass login or send."""
    def blocked(reason):return {'status':'blocked','reason':reason,'requires_admin':True,'page_reloaded':False}
    path=urlparse(getattr(session.page,'url','')).path.lower()
    if any(p in path for p in LOGIN_PATHS):return blocked(await off_chat_problem(session) or 'login_required')
    try:page=_selection_page(session)
    except ChatSelectionUnavailable as exc:
        problem=await off_chat_problem(session)
        if problem:return blocked(problem)
        # 浏览器刚启动时往往还没有沟通页。先打开沟通页再核验，不把整个任务停掉。
        if exc.diagnostics.get('reason')!='page_missing' or not hasattr(session,'navigate'):
            return blocked(exc.diagnostics['reason'])
        list_changed(session,'navigate')
        await session.navigate(CHAT_URL)
        try:page=_selection_page(session)
        except ChatSelectionUnavailable as again:return blocked(again.diagnostics['reason'])
    stage='recover_guard'
    async def guard():
        if session.page is not page or not is_chat_page(page):return blocked(await off_chat_problem(session) or 'page_changed')
        state=await _settled_guard_state(page,session)
        if session.page is not page or not is_chat_page(page):return blocked(await off_chat_problem(session) or 'page_changed')
        if not isinstance(state,dict):return blocked('editor_unavailable')
        if state.get('login'):return blocked('login_required')
        if state.get('challenge'):return blocked('verification_required')
        if state.get('has_draft'):return blocked('draft_present')
        if 'has_draft' not in state or (not state.get('editor_count') and not state.get('chat_rows')):
            return blocked('editor_unavailable')
        return None
    try:
        result=await guard()
        if result:return result
        reloaded=False
        async def reload_menu():
            nonlocal result,stage,reloaded
            # Recheck after pacing so a newly typed manual draft is retained.
            result=await guard()
            if result:return
            # 已经在沟通页就不要整页刷新。刷新会把右侧详情清成未选中的空白。
            if is_chat_page(page):return
            stage='recover_reload'
            reloaded=True
            list_changed(session,'reload')
            await asyncio.wait_for(page.goto(CHAT_URL,wait_until='domcontentloaded',timeout=15000),timeout=20)
        # Fix round 1：已经在沟通页时不刷新，也就不占整页跳转子预算（每小时 6 次）：按一次普通页面操作计；要打开沟通页时才是 navigate。
        await session._act('navigate' if not is_chat_page(page) else 'recheck',reload_menu)
        if result:return result
        stage='recover_verify'
        obs=await _observation(session)
        from .access import boss_login_required,boss_verification_required
        notice=boss_risk_notice(obs)
        if notice:stop_for_risk_notice(session,notice,boss_risk_source(obs))
        if boss_login_required(obs):return {**blocked('login_required'),'page_reloaded':reloaded}
        if boss_verification_required(obs):return {**blocked('verification_required'),'page_reloaded':reloaded}
        if session.page is not page or not is_chat_page(page):return {**blocked('page_changed'),'page_reloaded':reloaded}
        session._boss_chat_page=page
        return {'status':'recovered','page_reloaded':reloaded}
    except Exception as exc:
        if type(exc).__name__=='TimeoutError':raise _selection_timeout(stage,exc) from exc
        raise


# 滚动会话列表的可滚动容器：top 回到顶部，next 下移约一屏；返回是否到底。
# 找真正在滚的列表容器：不只看 overflow 样式（BOSS 的虚拟列表不一定声明 auto/scroll），
# 以设置 scrollTop 后是否真的移动为准；都不行时让最后（或第一）一行滚进视野，带动列表加载。
# 11-28 第三批 B：mode 也可以是本轮记下的 scrollTop 数值（回到找到某行时的位置）；返回 pos 供同一轮复用。
LIST_SCROLL_JS = inject(r'''((mode)=>{const items=document.querySelectorAll('@@chat.row@@');if(!items.length)return null;const at=typeof mode==='number';for(let e=items[0].parentElement;e&&e!==document.body&&e!==document.documentElement;e=e.parentElement){if(e.scrollHeight<=e.clientHeight+1)continue;const before=e.scrollTop;e.scrollTop=at?mode:mode==='top'?0:before+Math.max(1,Math.floor(e.clientHeight*0.8));if(e.scrollTop!==before||before>0||mode==='top'||at)return {moved:e.scrollTop!==before,end:e.scrollTop+e.clientHeight>=e.scrollHeight-1,via:'container',pos:e.scrollTop};}if(at)return null;const target=items[mode==='top'?0:items.length-1];target.scrollIntoView({block:mode==='top'?'start':'end',behavior:'instant'});return {moved:true,end:false,via:'into_view',pos:null};})(MODE)''')
# 11-28 第三批 B：一次扫描最多 20 步（原 40 步）；只能调小。
LIST_REVEAL_STEPS = 20
# 滚到底后列表可能还在加载更早的会话：等一下再滚，最多这么多次，才算确认到底。
LIST_END_WAITS = 3


def _spend_scroll(session, kind='scroll', **kw):
    """11-28 第二批 D：程序滚动列表一段计 1 次页面操作（不经过 _act，原来连每分钟上限都绕过）；预算用完时抛异常、不再滚。"""
    spend=getattr(session,'spend_page_action',None)
    if spend is not None:spend(kind,**kw)


async def _paced_scroll(session, scroll, mode):
    """11-28 第三批 B：程序滚动列表一段：先计入页面操作预算（用完就抛、不滚），再走会话现有节奏器（思考间隔、每分钟上限），
    滚完等列表画好（有上限的随机等待，不再固定 0.3 秒一跳）。"""
    from .account_execution import SCROLL_KIND
    from .pacing import lognormal
    _spend_scroll(session,'scroll' if mode=='top' else SCROLL_KIND)  # 低速期另外限制往下滚的次数（ScrollLimited）
    snap=_chat_round(session)
    if snap:snap['at_top']=False
    pacer=getattr(session,'pacer',None)
    if pacer is not None:await pacer.before_action('scroll')
    try:return await scroll(mode)
    finally:
        if pacer is not None:pacer.mark_action()
        await asyncio.sleep(lognormal(.4,.3,.2,1.0))


# ---- 11-28 第三批 A/B：一轮只读一次沟通列表，各岗位共用 ----
# 执行器每轮开始 begin_list_round：本轮第一次 open_menu 读到的行、滚出来的行和它们所在的位置存在会话上，
# 同一轮后面的岗位、open_conversation、select_chat_row 复用，不再各自从顶部重读重滚。
# 只在本轮有效：发送、跳转、刷新、换标签页后作废，下次用到时重读。打开会话后、发送前的身份核验照旧逐条在页面上读，不用这里的缓存。

def begin_list_round(session, round_id, targets=()):
    """开始新一轮：targets 是本轮各岗位需要滚出来的会话（简历申请、待核验原会话、到期的放下会话），合并后滚一遍。"""
    _note_capped(session,None)
    try:session._chat_list_round={'round':round_id,'targets':list(dict.fromkeys(t for t in targets if t)),'rows':None}
    except AttributeError:pass


def scroll_capped(session):
    """12-24 issue #86：本轮往下滚动列表到了低速期上限，后面的会话没看到（不等于不在列表里）。"""
    return bool(getattr(session,'_chat_scroll_capped',None))


def _note_capped(session,exc):
    try:session._chat_scroll_capped=exc
    except AttributeError:pass


def end_list_round(session):
    """本轮结束（或执行器退出）：之后的调用照旧每次读页面。"""
    try:session._chat_list_round=None
    except AttributeError:pass


def list_changed(session, reason=''):
    """发送、跳转、刷新之后列表顺序或内容会变：本轮缓存作废，下次用到时重读。"""
    snap=getattr(session,'_chat_list_round',None)
    if isinstance(snap,dict):snap.update(rows=None,revealed={},positions={},scanned=set(),list_end=False,at_top=False)


def _nav_epoch(page):
    """页面主框架每跳转一次加 1（含站点自己的重定向），作为本轮缓存是否还有效的依据之一。"""
    if page is not None and hasattr(page,'on') and not getattr(page,'_cloakup_list_listener',False):
        def navigated(frame):
            if getattr(frame,'parent_frame',None) is None:page._cloakup_list_epoch=getattr(page,'_cloakup_list_epoch',0)+1
        try:page.on('framenavigated',navigated);page._cloakup_list_listener=True
        except (AttributeError,TypeError):pass
    return getattr(page,'_cloakup_list_epoch',0)


def _chat_round(session):
    snap=getattr(session,'_chat_list_round',None)
    return snap if isinstance(snap,dict) else None


def _fresh_round(session):
    """本轮缓存仍有效时返回它；同一标签页、地址没变、没跳转过、没被作废。"""
    snap=_chat_round(session)
    if not snap or snap.get('rows') is None:return None
    page=getattr(session,'page',None)
    if page is not snap.get('page') or getattr(page,'url',None)!=snap.get('url') or _nav_epoch(page)!=snap.get('epoch'):
        list_changed(session,'page_changed');return None
    return snap


def _fill_round(session, rows, top_pos):
    snap=_chat_round(session)
    if snap is None or not rows:return
    page=getattr(session,'page',None)
    snap.update(rows=[dict(r) for r in rows],page=page,url=getattr(page,'url',None),epoch=_nav_epoch(page),revealed={},scanned=set(),list_end=False,at_top=top_pos==0,
                positions={r['chat_id']:top_pos for r in rows} if top_pos is not None else {})


def _known_row(session, chat_id):
    snap=_fresh_round(session)
    if not snap:return None
    return next((r for r in snap['rows'] if r['chat_id']==chat_id),None) or snap['revealed'].get(chat_id)


def _known_position(session, chat_id):
    snap=_fresh_round(session)
    return (snap or {}).get('positions',{}).get(chat_id)


def _note_position(session, chat_id, pos):
    snap=_fresh_round(session)
    if snap and pos is not None:snap['positions'][chat_id]=pos


async def _reveal(scroll, found, session=None, *, start='top'):
    """逐屏滚动虚拟列表直到 found() 为真；只滚动列表容器，不点击。

    返回 (是否找到, 是否确认已到底)。11-24：老会话在 12 屏以外，原来最多滚 12 步就放弃，
    5 条会话因此被隔离且一直复核不过。每滚一段计入页面操作预算并走节奏器，最多 LIST_REVEAL_STEPS 步。
    """
    from .logbook import log
    end_waits=0;via=None
    def done(hit,end,steps):
        log('state',type='list_reveal',found=hit,reached_end=end,steps=steps,via=via)
        return hit,end
    for step in range(LIST_REVEAL_STEPS):
        state=await _paced_scroll(session,scroll,start if step==0 else 'next')
        if not state:return done(False,False,step)
        via=state.get('via',via)
        if await found():return done(True,False,step+1)
        if state.get('end'):
            if end_waits>=LIST_END_WAITS:return done(False,True,step+1)
            end_waits+=1
            await asyncio.sleep(1.2)
    return done(False,False,LIST_REVEAL_STEPS)


async def include_chat_rows(session, rows, chat_ids):
    """把已知、但被虚拟列表滚出可视区的会话行并入本轮。只滚动查找，不点击。

    11-28 第三批 A/B：本轮缓存有效时，先用本轮已滚出来的行；还缺的连同本轮清单里其他岗位的目标合并滚一遍，
    滚过的目标本轮不再重滚（找不到交给各自已有的退避）。"""
    wanted=[chat_id for chat_id in chat_ids if chat_id and chat_id not in {row['chat_id'] for row in rows}]
    if not wanted:return rows
    found=list(rows);seen={row['chat_id'] for row in found}
    snap=_fresh_round(session)
    targets=wanted
    if snap:
        for chat_id,row in snap['revealed'].items():
            if chat_id not in seen:found.append(row);seen.add(chat_id)
        if all(chat_id in seen or chat_id in snap['scanned'] for chat_id in wanted):return found
        known={r['chat_id'] for r in snap['rows']}|set(snap['revealed'])
        targets=[chat_id for chat_id in dict.fromkeys([*wanted,*snap['targets']]) if chat_id not in known and chat_id not in snap['scanned']]
        if not targets:return found
    at={'pos':None}
    async def scroll(mode):
        state=await evaluate(session,LIST_SCROLL_JS.replace('MODE',json.dumps(mode)))
        at['pos']=(state or {}).get('pos');return state
    async def collect():
        for row in await evaluate(session,ROWS_JS):
            if row['chat_id'] not in seen:
                found.append(row);seen.add(row['chat_id'])
                if snap:snap['revealed'][row['chat_id']]=dict(row);_note_position(session,row['chat_id'],at['pos'])
        return all(chat_id in seen for chat_id in targets)
    # 刚读完列表、列表还停在顶部：顶部这一屏已经读过，直接往下滚。
    try:_,end=await _reveal(scroll,collect,session,start='next' if snap and snap.get('at_top') else 'top')
    except ScrollLimited as exc:end=False;_note_capped(session,exc)  # 低速期滚到上限：已读到的照常用，没看到的不算找不到
    if snap and _fresh_round(session) is snap:snap['scanned'].update(targets);snap['list_end']=snap['list_end'] or end
    return found


async def read_further(session, rows, pages):
    """12-22 issue #39：中断后多往下读几屏（inbox_catchup），返回（新读到的行，是否做完，用了几屏）；只滚动，不点击。
    行上标 counted：未读角标里有数字。BOSS 每一行都有空角标，还没接手的老会话只有带数字的才当作漏掉的新来信。"""
    async def mark(new):
        counted=((await evaluate(session,UNREAD_PROBE_JS)) or {}).get('counted') or []
        return [dict(r,counted=r['chat_id'] in counted) for r in new]
    return await _read_further(session,rows,pages,lambda expr:evaluate(session,expr),ROWS_JS,LIST_SCROLL_JS,mark)


async def _read_further(session, rows, pages, read, rows_js, scroll_js, mark):
    """从第一屏往下逐屏读，最多 pages 屏，到底就停；页面操作预算用完时停下并返回“没做完”，已读到的照常用。"""
    from .account_execution import ActionBudgetExhausted
    snap=_fresh_round(session);seen={r['chat_id'] for r in rows};extra=[];used=0;top=bool(snap) and not snap.get('at_top')
    scroll=lambda mode:read(scroll_js.replace('MODE',json.dumps(mode)))
    try:
        if top and pages>0:await _paced_scroll(session,scroll,'top')
        while used<pages:
            state=await _paced_scroll(session,scroll,'next')
            if not state:break
            used+=1
            new=[r for r in await read(rows_js) or [] if r['chat_id'] not in seen]
            new=await mark(new) if new else []
            for r in new:
                seen.add(r['chat_id'])
                if snap:snap['revealed'][r['chat_id']]=dict(r);_note_position(session,r['chat_id'],state.get('pos'))
            extra+=new
            if state.get('end') or state.get('moved') is False:break
    except ActionBudgetExhausted:return extra,False,used
    return extra,True,used


async def select_chat_row(session, chat_id):
    """Reposition after pacing, wait for stable geometry, then normal click."""
    if not re.fullmatch(r'\d+-\d+', chat_id or ''):
        raise SourcingError('会话标识不合法')
    selector=chat_row_for(chat_id)
    scroll='(()=>{const e=Array.from(document.querySelectorAll('+json.dumps(selector)+')).find(e=>{const r=e.getBoundingClientRect();return r.width&&r.height});if(e)e.scrollIntoView({block:"center",inline:"nearest",behavior:"instant"});})()'
    point_js='(()=>{const e=Array.from(document.querySelectorAll('+json.dumps(selector)+')).find(e=>{const r=e.getBoundingClientRect();return r.width&&r.height});if(!e)return null;const r=e.getBoundingClientRect();for(const fy of [0.5,0.7,0.3]){const x=r.left+r.width*0.5,y=r.top+r.height*fy;const hit=document.elementFromPoint(x,y);if(hit&&(hit===e||e.contains(hit)))return {x:r.width*0.5,y:r.height*fy,left:r.left,top:r.top,width:r.width,height:r.height};}return null;})()'
    stage='pacing'
    async def select():
        nonlocal stage
        stage='resolve_page'
        page=_selection_page(session)
        session._boss_selection_page=page
        # A locator belongs to its creation Page, even if session.page changes.
        # All geometry reads below use this exact Page and never retarget it.
        loc=page.locator(selector+':visible')
        stage='locate'
        count=await asyncio.wait_for(loc.count(),timeout=5)
        if count==0:
            # 会话列表是虚拟滚动：处理其他会话后列表被滚走，目标行会被移出 DOM。
            # 只滚动列表容器逐屏查找，不点击；多条同标识的行仍按不唯一处理。
            stage='reveal'
            async def scroll_list(mode):return await _bound_read(page,LIST_SCROLL_JS.replace('MODE',json.dumps(mode)))
            async def row_visible():
                nonlocal count
                count=await asyncio.wait_for(loc.count(),timeout=5)
                return bool(count)
            # 11-28 第三批 B：本轮已经滚到过这一行就直接回到那个位置（1 步），找不到才从顶部逐屏找。
            known=_known_position(session,chat_id)
            try:at_row=known is not None and await _paced_scroll(session,scroll_list,known) and await row_visible()
            except ScrollLimited:at_row=False  # 滚回顶部不占低速期次数：先看是不是就在第一屏
            if not at_row:
                await _reveal(scroll_list,row_visible,session)
            stage='locate'
        if count!=1:
            raise ChatSelectionUnavailable('会话行暂不唯一，下轮重新读取',stage=stage,reason='row_not_unique')
        # DOM reads can succeed in a background tab while pointer events stall.
        stage='focus'
        if _chat_round(session):_chat_round(session)['at_top']=False  # 下面会把这一行滚到中间
        if hasattr(page,"bring_to_front"):
            await asyncio.wait_for(page.bring_to_front(),timeout=5)
        # This runs AFTER the human pacing delay. A point calculated before
        # that delay can be stale when new messages reorder the list.
        stage='scroll'
        await _bound_read(page,scroll)
        stage='stability'
        previous=None;point=None
        for _ in range(8):
            current=await _bound_read(page,point_js)
            if current and previous and all(abs(current[k]-previous[k])<1 for k in current):
                point=current;break
            previous=current
            await asyncio.sleep(.15)
        if not point:raise ChatSelectionUnavailable('会话列表仍在移动或被遮挡，下轮重新读取',stage=stage,reason='moving_or_obscured')
        if session.page is not page or not is_chat_page(page):
            raise ChatSelectionUnavailable('沟通标签页已变化，停止旧操作；未执行发送',stage=stage,reason='page_changed')
        stage='click'
        await asyncio.wait_for(loc.click(position={k:point[k] for k in ('x','y')},timeout=5000),timeout=12)
        stage='settle'
    try:
        await session._act('click',select)
    except Exception as exc:
        if type(exc).__name__=='TimeoutError':
            raise _selection_timeout(stage,exc) from exc
        raise


async def verify_after_click_timeout(read, matches, error):
    """Allow the clicked pane to settle without repeating the click."""
    try:
        async with asyncio.timeout(5):
            for attempt in range(3):
                if attempt:
                    await asyncio.sleep(.6)
                result = await read()
                if matches(result):
                    return result
    except (TimeoutError, SourcingError):
        pass
    raise error


async def refresh_chat_list(session, before_reload=None):
    """沟通列表和本地绑定对不上时，整页重新打开沟通页再读列表。不覆盖草稿，不绕过登录或验证。
    before_reload：守卫通过、预算放行、即将 page.goto 时才调用（11-28 三批终审：当天一次的重载闸门在这里才消耗）。"""
    page=_selection_page(session)
    state=await _settled_guard_state(page,session)
    if not isinstance(state,dict):
        raise ChatSelectionUnavailable('无法核验编辑器是否存在草稿，未刷新页面',stage='recover_guard',reason='editor_unavailable')
    if state.get('login'):
        raise ChatSelectionUnavailable('登录已失效，未刷新页面',stage='recover_guard',reason='login_required')
    if state.get('challenge'):
        raise ChatSelectionUnavailable('平台要求验证，未刷新页面',stage='recover_guard',reason='verification_required')
    if state.get('has_draft'):
        raise ChatSelectionUnavailable('发现未发送的草稿，已保留原内容，未刷新页面',stage='recover_guard',reason='draft_present')
    from .pacing import lognormal
    async def reload():
        if before_reload is not None:before_reload()
        list_changed(session,'reload')
        await asyncio.wait_for(page.goto(CHAT_URL,wait_until='domcontentloaded',timeout=15000),timeout=20)
        await asyncio.sleep(lognormal(1.6,0.45,0.7,5))
    await session._act('navigate',reload)
    session.page=session._boss_chat_page=page
    return await evaluate(session,ROWS_JS)


def _listed_identity(row):
    return ((row.get('receiver') or '').strip(), (row.get('job_title') or '').strip())


def _listed_identity_disagrees(row, receiver, job_title):
    """同一条会话的平台姓名或岗位，和本地绑定不是同一份。"""
    name, title = _listed_identity(row)
    if (name and name != receiver) or (title and title != job_title):
        return True
    text = row.get('text') or ''
    return receiver not in text or job_title not in text


RELOAD_KIND='chat_reload_day'


def daily_reload_gate(db, today=None, kind=None):
    """11-28 第三批 C：每条会话每个本地日最多整页重载一次。返回 gate(chat_id)：今天还没重载过返回 True，已重载过返回 False，只查不记；
    gate.consume(chat_id) 记下今天已重载（数据库 chat_reload_day，跨重启保留），只在真正 page.goto 前调用（11-28 三批终审：守卫或预算拒绝不消耗）。
    单独成一条记录而不是写在案件上：调用方手里常拿着旧的案件对象，回头保存会把记录冲掉。
    kind：记录类型，默认 RELOAD_KIND（BOSS）；其他平台传自己的（如 liepin_chat.RELOAD_KIND），各记各的（11-29 猎聘第 2 批 Task 7）。"""
    kind=kind or RELOAD_KIND
    if today is None:
        from .autonomy import day_key as today
    def gate(chat_id):
        day=today()
        try:prior=db.get(kind,chat_id)
        except FileNotFoundError:prior={}
        return prior.get('day')!=day
    def consume(chat_id):db.put(kind,chat_id,{'chat_id':chat_id,'day':today(),'at':time.time()})
    gate.consume=consume
    return gate


async def _identity_from_platform_row(session, row, chat_id, receiver, job_title, reload_gate=None):
    """列表行和本地不一致时，先整页重读这一条。平台给出的姓名和岗位覆盖本地；读不到这一行则不改。
    reload_gate（daily_reload_gate）说这条会话今天已重载过：不再重载，按单条问题放下（第一批的放下与退避），次日再试。"""
    if not _listed_identity_disagrees(row, receiver, job_title):
        name, title = _listed_identity(row)
        return (name, title) if name and title else (receiver, job_title)
    if reload_gate is not None and not reload_gate(chat_id):
        from .logbook import log
        log('state',type='chat_reload_skipped',chat_id=chat_id,actor='executor',reason='reloaded_today')
        exc=ChatSelectionUnavailable('目标会话今天已整页重载核对过一次仍对不上，只放下这一条，明天再重载核对；未发送',stage='list_identity',reason='list_identity_mismatch',error_level='item',error_code='identity_mismatch')
        exc.diagnostics['reload_skipped']=True
        raise exc
    consume=getattr(reload_gate,'consume',None)
    fresh = await (refresh_chat_list(session,before_reload=lambda:consume(chat_id)) if consume else refresh_chat_list(session))
    matches = [item for item in fresh if item['chat_id'] == chat_id]
    list_end = False
    if fresh and not matches:
        # 整页刷新后列表回到第一屏，老会话要往下滚才找得到（11-24 候选人 34）。
        async def scroll(mode):return await evaluate(session,LIST_SCROLL_JS.replace('MODE',json.dumps(mode)))
        async def present():
            nonlocal matches
            matches=[item for item in await evaluate(session,ROWS_JS) if item['chat_id']==chat_id]
            return bool(matches)
        _,list_end=await _reveal(scroll,present,session)
    if len(matches) != 1:
        exc = ChatSelectionUnavailable('当前列表没有唯一目标会话，未发送', stage='locate', reason='target_row_missing' if not matches else 'row_not_unique')
        exc.diagnostics['list_end'] = bool(list_end and not matches)
        raise exc
    row = matches[0]
    name, title = _listed_identity(row)
    if name and title:
        return name, title
    text = row.get('text') or ''
    if receiver not in text or job_title not in text:
        raise ChatSelectionUnavailable('目标会话的候选人与岗位信息变化，未发送', stage='list_identity', reason='list_identity_mismatch')
    return receiver, job_title


# 11-28 第四批 B：列表为空时检查的登记项；打开的会话核实了却没有输入框时检查发送类输入框。
CHAT_LIST_CHECK = ('chat.row','chat.row_name','chat.row_job','chat.filter','chat.container')
SEND_CHECK = ('chat.editor',)


async def check_send_controls(session, snapshot):
    """会话身份已核实、页面却读不到输入框（editor_count==0）：只读检查发送类输入框的定位。
    页面上有“发送”按钮却找不到输入框就是定位失效，按页面级问题暂停（在认领、输入之前）；没有“发送”按钮（这条会话不能发消息）不判断。"""
    if not isinstance(snapshot,dict) or not snapshot.get('valid'):return
    if snapshot.get('editor_count'):mark_healthy(session,SEND_CHECK);return
    if snapshot.get('editor_count')!=0:return
    await observe_locators(session,'chat',SEND_CHECK,lambda expr:evaluate(session,expr))


async def open_conversation(session, chat_id, receiver, job_title, reload_gate=None):
    snapshot=await _open_conversation(session,chat_id,receiver,job_title,reload_gate)
    await check_send_controls(session,snapshot)
    return snapshot


async def _open_conversation(session, chat_id, receiver, job_title, reload_gate=None):
    if not re.fullmatch(r'\d+-\d+', chat_id or ''):
        raise SourcingError('会话标识不合法')
    rows = await open_menu(session)
    matches = [r for r in rows if r['chat_id'] == chat_id]
    list_end=False
    # 11-28 第三批 A/B：本轮已滚出来的行直接复用；本轮已为它滚过一遍仍没找到，不再从顶部重滚。
    known=None if matches else _known_row(session,chat_id)
    snap=_fresh_round(session)
    if known:matches=[known]
    elif rows and not matches and snap and chat_id in snap['scanned'] and scroll_capped(session):raise ScrollLimited(session._chat_scroll_capped.next_at)
    elif rows and not matches and snap and chat_id in snap['scanned']:list_end=False  # 11-28 三批终审：缓存不能断定会话已不在列表里
    elif rows and not matches:
        # 虚拟滚动列表只渲染可视范围附近的行：只滚动列表查找，重新读取后再判断唯一性。
        async def scroll(mode):return await evaluate(session,LIST_SCROLL_JS.replace('MODE',json.dumps(mode)))
        async def present():
            nonlocal matches
            matches=[r for r in await evaluate(session,ROWS_JS) if r['chat_id']==chat_id]
            return bool(matches)
        _,list_end=await _reveal(scroll,present,session)
    if len(matches)!=1:
        exc=ChatSelectionUnavailable('当前列表没有唯一目标会话，未发送',stage='locate',reason='target_row_missing' if not matches else 'row_not_unique')
        # 已翻到列表最底部仍找不到：这条会话多半已不在 BOSS 沟通列表里（超过 30 天、被删除等）。
        exc.diagnostics['list_end']=bool(list_end and not matches)
        raise exc
    receiver,job_title=await _identity_from_platform_row(session,matches[0],chat_id,receiver,job_title,reload_gate)
    # Do not click an already selected, fully verified conversation again.
    current=await read_conversation(session,chat_id,receiver,job_title,required=False,
        page=_selection_page(session))
    if current.get('valid'):return current
    try:
        await select_chat_row(session,chat_id)
    except ChatSelectionUnavailable as exc:
        if exc.diagnostics['stage']!='click' or exc.diagnostics['exception_type']!='TimeoutError':raise
        page=getattr(session,'_boss_selection_page',session.page)
        return await verify_after_click_timeout(
            lambda:read_conversation(session,chat_id,receiver,job_title,required=False,page=page),
            lambda snapshot:snapshot.get('valid'),exc)
    from .pacing import lognormal
    snapshot={}
    # 第一次点击经常落在列表上，但右侧详情仍是未选中的空白。同一条再点，直到详情挂上。
    for click_index in range(3):
        if click_index:
            await asyncio.sleep(lognormal(2.2, 0.45, 1.0, 6))
            try:
                await select_chat_row(session, chat_id)
            except ChatSelectionUnavailable as exc:
                if exc.diagnostics.get('stage')!='click' or exc.diagnostics.get('exception_type')!='TimeoutError':raise
        for _ in range(4 if click_index else 6):
            snapshot = await read_conversation(session, chat_id, receiver, job_title, required=False)
            if snapshot.get('valid'):
                return snapshot
            await asyncio.sleep(lognormal(0.8, 0.4, 0.35, 2.5) if click_index else .6)
        if snapshot.get('reason_code') not in ('detail_not_open','header_job_unverified'):
            break
    error=ChatSelectionUnavailable('打开后的会话头部身份未核实，未发送',stage='verify_identity',reason=snapshot.get('reason_code','header_identity_unverified'))
    _note_header_jobs(error,snapshot.get('evidence'))
    raise error


async def current_identity(session, job_title, *, page=None, chat_id=None):
    expression='(()=>{const r=('+IDENTITY_READER_JS+')('+json.dumps(job_title)+','+json.dumps(chat_id)+');delete r.headerElement;return r;})()'
    result=await _bound_read(page,expression) if page is not None else await evaluate(session,expression)
    session._boss_identity_probe={k:result.get(k) for k in ('reason_code','evidence')} if result else {}
    return result if result and result.get('valid') else None


async def inspect_row(session, row, job_title):
    """Read an unbound existing chat, then bind using its actual opened header."""
    if not re.fullmatch(r'\d+-\d+',row.get('chat_id','')):
        raise SourcingError('历史会话标识不合法')
    try:
        await select_chat_row(session,row['chat_id'])
    except ChatSelectionUnavailable as exc:
        if exc.diagnostics['stage']!='click' or exc.diagnostics['exception_type']!='TimeoutError':raise
        page=getattr(session,'_boss_selection_page',session.page)
        return await verify_after_click_timeout(
            lambda:current_identity(session,job_title,page=page,chat_id=row['chat_id']),
            lambda identity:identity and identity['chat_id']==row['chat_id'],exc)
    page=getattr(session,'_boss_selection_page',getattr(session,'page',None))
    for _ in range(6):
        identity=await current_identity(session,job_title,page=page,chat_id=row['chat_id'])
        if identity and identity['chat_id']==row['chat_id']:return identity
        await asyncio.sleep(.6)
    probe=getattr(session,'_boss_identity_probe',{})
    reason=probe.get('reason_code') or 'header_identity_unverified'
    error=ChatSelectionUnavailable('历史会话的收件人或岗位尚未核实，未发送',stage='verify_identity',reason=reason)
    error.diagnostics['identity_evidence']=probe
    _note_header_jobs(error,probe.get('evidence'))
    raise error


async def read_conversation(session, chat_id, receiver, job_title, *, required=True, page=None):
    expr = SNAPSHOT_JS.replace('IDENTITY_READER',IDENTITY_READER_JS).replace('STATUS_FUNCTION',MESSAGE_STATUS_JS).replace('CHAT_ID',json.dumps(chat_id)).replace('EXPECTED_NAME',json.dumps(receiver)).replace('EXPECTED_TITLE',json.dumps(job_title))
    data = await _bound_read(page,expr) if page is not None else await evaluate(session, expr)
    if required and page is None and not data.get('valid') and data.get('reason_code')=='target_row_missing':
        # 12-10 15:03 现场：刚发完消息这条会话跳到列表顶部、被虚拟滚动移出页面，紧接着的身份核对报“列表里找不到原目标会话”，
        # 整个岗位进恢复。与发送后读回执同一做法：把列表滚回顶部重读一次（只一次、计页面操作、不点击）。
        _spend_scroll(session)
        await evaluate(session,LIST_SCROLL_JS.replace('MODE',json.dumps('top')))
        await asyncio.sleep(1)
        data=await evaluate(session,expr)
    if required and not data.get('valid'):
        error=ChatSelectionUnavailable(data.get('reason','会话未核实'),stage='verify_identity',reason=data.get('reason_code','header_identity_unverified'))
        _note_header_jobs(error,data.get('evidence'))
        error.chat_id=chat_id  # 12-10：带上会话编号，调用方才能只放下这一条
        raise error
    if data.get('valid'):
        if not data.get('messages') and required:
            raise ChatSelectionUnavailable('尚未识别真实消息列表，停止自动沟通，需适配当前页面',stage='read_messages',reason='message_list_unavailable')
        occurrence = {}
        for msg in data['messages']:
            basis = json.dumps([chat_id,msg['direction'],msg['text'],msg['timestamp'],msg['attachment']],ensure_ascii=False)
            occurrence[basis] = occurrence.get(basis,0) + 1
            msg['external_id'] = msg['platform_id'] or 'observed:'+hashlib.sha256((basis+str(occurrence[basis])).encode()).hexdigest()
        data['fingerprint'] = hashlib.sha256(json.dumps(data['messages'],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    return data


class SendAborted(SourcingError):
    """点击“发送”之前中止：消息一定没发出去。typed=已打字，cleared=自己打的字已删掉。"""

    def __init__(self, message, *, reason, typed, cleared):
        super().__init__(message)
        self.reason, self.typed, self.cleared = reason, typed, cleared


async def _clear_own_text(session, binding, text, editor):
    """只删自己刚打、与正文逐字一致的文字；删不掉或内容不一致都返回 False，不抛异常。"""
    try:
        now = await read_conversation(session, binding['chat_id'], binding['receiver'], binding['job_title'], required=False)
        if now.get('editor_value') != text:return False
        # 任务刚暂停时 _act 会拒绝页面操作；删自己刚打的字走 _tidy（只在管理员接管时拒绝），否则留下的字恢复后又会暂停任务。
        act = getattr(session, '_tidy', None) or session._act
        await act('type', lambda: editor.fill('', timeout=20000))
        after = await read_conversation(session, binding['chat_id'], binding['receiver'], binding['job_title'], required=False)
        return after.get('editor_value', None) == ''
    except Exception:
        return False


async def typing_aborted(session, text, editor, read, exc):
    """打字阶段出错：还没点“发送”，一定没发出，返回 SendAborted 而不是让它落到回执未知（12-23 候选人 53、12-21 候选人 19）。
    输入前已核对输入框是空的；框里剩的是本条正文的前一段（最后一个字可能打错）才删掉。任务暂停、登录、验证、风险提示等拒绝输入时不再动页面。两个平台共用。"""
    refused = isinstance(exc, SourcingError)
    async def value():
        now = await read()
        return now.get('editor_value')
    typed, cleared = True, False
    try:
        left = await value()
        if left == '':typed = False
        elif not refused and left and (text.startswith(left) or len(left) > 2 and text.startswith(left[:-1])):
            act = getattr(session, '_tidy', None) or session._act
            await act('type', lambda: editor.fill('', timeout=20000))
            cleared = await value() == ''
    except Exception:pass  # 读不出、删不掉：按“可能留有文字”处理
    note = '；已删除未发送的文字' if cleared else '；未能删除输入框里的文字' if typed else ''
    return SendAborted((str(exc) if refused else '输入文字失败（'+type(exc).__name__+'），未点击发送')+note, reason='not_authorized' if refused else 'typing_failed', typed=typed, cleared=cleared)


async def send_once(session, binding, text, before, *, pre_send=None):
    now = await read_conversation(session, binding['chat_id'], binding['receiver'], binding['job_title'])
    if now['fingerprint'] != before['fingerprint'] or now['editor_count'] != 1:
        raise SendAborted('阅读后会话变化或输入框不唯一，未发送', reason='changed_before_typing', typed=False, cleared=False)
    if now.get('editor_value','').strip():
        raise SendAborted('输入框已有人工草稿，自动沟通未覆盖', reason='existing_draft', typed=False, cleared=False)
    obs = await _observation(session)
    editors = [e for e in obs.elements if e.raw.get('editable') or e.raw.get('contenteditable') or e.tag=='textarea' or e.raw.get('role')=='textbox']
    from .account_execution import ActionBudgetExhausted
    from .browser import typing as typing_limit
    # 11-28 二批终审：输入和点发送各占 1 次页面操作。不够两次就不输入：免得字打进去后点不了发送，或被授权核对误记成 not_authorized。
    headroom=getattr(session,'page_budget_headroom',None)
    if headroom and not headroom(2):raise SendAborted('页面操作预算不够输入并点击发送，未输入、未发送', reason='action_budget', typed=False, cleared=False)
    # Observation CSS must resolve to the single actual contenteditable input.
    if len(editors) != 1:
        # Some BOSS versions expose contenteditable with no ARIA role. Resolve
        # the DOM control directly but still use the humanized locator API.
        editor = session.page.locator(registered('chat.editor_rich'))
        if await editor.count() != 1:
            raise SendAborted('无法核实唯一会话输入框', reason='editor_unavailable', typed=False, cleared=False)
        value = await editor.inner_text()
        if value.strip():raise SendAborted('输入框已有人工草稿，自动沟通未覆盖', reason='existing_draft', typed=False, cleared=False)
        typing = session._act('type',typing_limit(text,lambda:editor.fill(text,timeout=20000)))
    else:
        if editors[0].raw.get('value','').strip():raise SendAborted('输入框已有人工草稿，未覆盖', reason='existing_draft', typed=False, cleared=False)
        editor = session.element(editors[0].index)[0]
        typing = session.type_text(editors[0].index,text,clear=True,submit=False)
    # 11-28 第二批 D：页面预算在打字前用完时 _act 不执行这一步：一定没发出，按点发送前中止，不落到回执未知。
    try:await typing
    except ActionBudgetExhausted as exc:raise SendAborted(str(exc), reason='action_budget', typed=False, cleared=False) from exc
    except Exception as exc:
        raise await typing_aborted(session,text,editor,lambda:read_conversation(session,binding['chat_id'],binding['receiver'],binding['job_title'],required=False),exc) from exc

    async def abort(message, reason):
        # 11-27 10:28：中止时把自己打的字留在框里，15 分钟后被当成人工草稿，整单停了 5 小时。
        cleared = await _clear_own_text(session, binding, text, editor)
        raise SendAborted(message + ('；已删除未发送的文字' if cleared else '；未能删除输入框里的文字'), reason=reason, typed=True, cleared=cleared)
    # Recheck messages after typing; an intervening reply revokes this send.
    try:
        fresh = await read_conversation(session,binding['chat_id'],binding['receiver'],binding['job_title'])
    except Exception as exc:
        await abort('输入后读取会话失败（'+type(exc).__name__+'），未点击发送', 'reread_failed')
    if fresh['fingerprint'] != before['fingerprint']:
        await abort('输入期间收到新消息，停止本次发送', 'reply_during_typing')
    if fresh.get('editor_value') != text:
        await abort('输入后的正文与本次消息不一致，未点击发送', 'text_mismatch')
    try:
        obs = await _observation(session)
    except Exception as exc:
        await abort('输入后读取页面失败（'+type(exc).__name__+'），未点击发送', 'reread_failed')
    buttons = [e for e in obs.elements if e.label=='发送' and not e.raw.get('disabled') and not e.raw.get('frame_url')]
    if len(buttons) != 1:await abort('发送按钮不唯一', 'send_button_not_unique')
    # The caller durably claims before calling this method. No retry after click.
    if pre_send:
        try:pre_send()
        except SourcingError as exc:await abort(str(exc), 'action_budget' if headroom and not headroom(1) else 'not_authorized')
    list_changed(session,'send')  # 11-28 第三批 A：点了发送列表顺序就会变，本轮列表缓存作废
    try:await session.click(buttons[0].index)
    except ActionBudgetExhausted as exc:await abort(str(exc), 'action_budget')  # 预算拒绝发生在点击之前，没有点出去
    prior = {m['external_id'] for m in before['messages']}
    for _ in range(8):
        current=await read_conversation(session,binding['chat_id'],binding['receiver'],binding['job_title'],required=False)
        if not current.get('valid') and current.get('reason_code')=='target_row_missing':
            # 发送后该会话跳到列表顶部，列表停在下方时会被虚拟滚动移出 DOM；
            # 只把列表滚回顶部再读，不点击、不重发。已点过发送：照常计数但不被预算拦下，回执必须读完。
            _spend_scroll(session,exempt=True)
            await evaluate(session,LIST_SCROLL_JS.replace('MODE',json.dumps('top')))
            await asyncio.sleep(1)
            continue
        if not current.get('valid') or not current.get('messages'):
            current=await read_conversation(session,binding['chat_id'],binding['receiver'],binding['job_title'])
        found=[m for m in current['messages'] if m['external_id'] not in prior and m['direction']=='out' and m['text']==text and m['status'] in ('delivered','read')]
        if len(found)==1:
            return {'evidence':'同一会话出现新增出站消息，正文逐字一致且显示送达或已读',
                    'chat_id':binding['chat_id'],'message_id':found[0]['external_id'],'url':CHAT_URL,'at':time.time(),
                    'delivery_status':found[0]['status'],'status_evidence':found[0].get('status_evidence'),
                    'text_sha256':hashlib.sha256(text.encode()).hexdigest()}
        await asyncio.sleep(1)
    return None
