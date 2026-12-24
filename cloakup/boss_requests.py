"""Once-only native resume/contact requests. All page/contact data stays local."""
import asyncio,time,uuid,re
from . import boss_chat
from .account_handover import handed_over, lease_key, unsettled
from .boss_selectors import inject
from .sourcing import SourcingError,TERMINAL
from .account_execution import case_env_kw
from .action_gateway import ActionLedger,ActionBlocked

BUTTONS={'ask_resume':'求简历','exchange_phone':'换电话','exchange_wechat':'换微信'}
FIELDS={'ask_resume':'resume','exchange_phone':'phone','exchange_wechat':'wechat'}
INSPECT_JS=inject(r'''(()=>{
 const visible=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const path=e=>{const a=[];for(;e&&e.nodeType===1;e=e.parentElement){if(e.id){a.unshift('#'+CSS.escape(e.id));break;}const s=e.parentElement?Array.from(e.parentElement.children).filter(n=>n.tagName===e.tagName):[];a.unshift(e.tagName.toLowerCase()+(s.length>1?':nth-of-type('+(s.indexOf(e)+1)+')':''));}return a.join(' > ')};
 const buttons={};
 for(const [kind,label] of Object.entries({ask_resume:'求简历',exchange_phone:'换电话',exchange_wechat:'换微信'})){
  const matches=Array.from(document.querySelectorAll('@@requests.button@@')).filter(e=>visible(e)&&(e.innerText||'').trim()===label&&!e.closest('@@chat.message@@,@@chat.row_any@@,@@requests.dialog_short@@'));
  if(matches.length===1){const e=matches[0];buttons[kind]={selector:path(e),enabled:!e.disabled&&e.getAttribute('aria-disabled')!=='true'&&!/(^|[\s-])disabled([\s-]|$)/.test(e.className||'')};}
 }
 const cards=Array.from(document.querySelectorAll('@@chat.message@@')).filter(e=>!e.querySelector('@@chat.message@@')).filter(e=>!e.querySelector('@@requests.message_text@@')||e.querySelector('@@requests.card@@')).map(e=>({id:e.getAttribute('data-mid')||e.getAttribute('data-msgid')||e.id||'',text:(e.innerText||'').trim().slice(0,1000),out:!!e.querySelector('@@chat.message_out@@')||/(^|\s)(sent|self|mine|right|item-myself)(\s|$)/.test((e.className||'')+' '+(e.parentElement?.className||'')),incoming:!!e.querySelector('@@chat.message_in@@')||/(^|\s)(received|other|left|item-friend)(\s|$)/.test((e.className||'')+' '+(e.parentElement?.className||''))}));
 const dialogs=Array.from(document.querySelectorAll('@@requests.dialog@@')).filter(e=>visible(e)&&!e.querySelector('@@requests.dialog@@'));
 const confirmations={};
 for(const [kind,word] of Object.entries({ask_resume:'简历',exchange_phone:'电话',exchange_wechat:'微信'})){
  const matches=dialogs.filter(e=>(e.innerText||'').includes(word)&&!/购买|支付|充值|开通|消耗|扣除/.test(e.innerText||''));
  if(matches.length===1){const buttons=Array.from(matches[0].querySelectorAll('@@requests.button@@')).filter(e=>visible(e)&&!e.disabled&&/^(确定|确认|发送|发送请求|确认交换|立即交换|交换电话|交换微信|索要简历|求简历)$/.test((e.innerText||'').trim()));if(buttons.length===1)confirmations[kind]={selector:path(buttons[0])};}
 }
 return {buttons,cards,confirmations};
})()''')

async def inspect(session):return await boss_chat.evaluate(session,INSPECT_JS)

# 12-07：讨要简历点出去后的回执一次都没读到过（12-01 到 12-07 共 39 次），没有真实页面样本可对照。申请未核实时只读取一次样：
# 消息区最后几项（含不在消息定位里的相邻项）和可见弹窗各是什么样。纯文字消息不取正文，其余文字由调用方隐去身份后只写本机日志。
PROBE_JS=inject(r"""(()=>{
 const visible=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const cls=e=>(typeof e.className==='string'?e.className:'').slice(0,120);
 const items=Array.from(document.querySelectorAll('@@chat.message@@')).filter(e=>!e.querySelector('@@chat.message@@'));
 const last=items[items.length-1];
 const near=last&&last.parentElement?Array.from(last.parentElement.children).slice(-6):[];
 const row=e=>{const plain=!!e.querySelector('@@requests.message_text@@')&&!e.querySelector('@@requests.card@@');const text=(e.innerText||'').trim();
  return {tag:e.tagName.toLowerCase(),cls:cls(e),inner:Array.from(e.querySelectorAll('*')).map(cls).filter(Boolean).slice(0,8).map(c=>c.slice(0,60)),message:e.matches('@@chat.message@@'),
   out:e.matches('@@chat.message_out@@')||!!e.querySelector('@@chat.message_out@@'),plain,card:!!e.querySelector('@@requests.card@@'),length:text.length,text:plain?'':text.slice(0,160)}};
 const dialogs=Array.from(document.querySelectorAll('@@requests.dialog@@')).filter(e=>visible(e)&&!e.querySelector('@@requests.dialog@@')).slice(0,3).map(e=>({cls:cls(e),text:(e.innerText||'').trim().slice(0,160)}));
 return {tail:near.map(row),dialogs};
})()""")

async def probe(session):return await boss_chat.evaluate(session,PROBE_JS)

async def log_unverified(session,job,person,kind):
 """申请点出去却没读到回执：记一条 platform_request_unverified（只读取样，读不出来就不记，不影响结果）。"""
 try:
  seen=await asyncio.wait_for(probe(session),timeout=8)
  from .conversation_semantics import redact
  from .logbook import log
  clean=lambda t:redact(t,person,160) if t else ''
  log('state',type='platform_request_unverified',platform='boss',run_id=(job or {}).get('id'),request_kind=kind,actor='system',reason='receipt_not_seen',
      tail=[{**t,'text':clean(t.get('text'))} for t in (seen.get('tail') or [])[:6]],dialogs=[{**d,'text':clean(d.get('text'))} for d in (seen.get('dialogs') or [])[:3]])
 except Exception:pass

# 12-16 issue #9：BOSS 求简历 178 次，点击后的回执 0 次读到；点完约 3 秒的取样（PROBE_JS）也没有新卡片、没认出弹窗。一闪而过的提示和
# 不在 requests.dialog 里的确认小框只在点击后一刻可见：每次申请点前、点后立刻、稍后、核验结束各读一次（只读，不算页面操作），
# 记下类名像提示／弹层的可见最外层元素和消息条数、最后几条，按点前比对只记新出现的，文字隐去身份后只写本机日志。
MARK_JS=inject(r"""(()=>{
 const visible=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const cls=e=>String(e.getAttribute('class')||'').slice(0,120);
 const word=/toast|tip|pop|layer|dialog|modal|confirm|notice|alert|message-box|tooltip|mask/i;
 const floating=e=>{if(word.test(cls(e))||/dialog|alert|tooltip/.test(e.getAttribute('role')||''))return true;
  const s=typeof window.getComputedStyle==='function'?window.getComputedStyle(e):null;return !!s&&s.position==='fixed'&&(parseInt(s.zIndex)||0)>=10};
 const hits=Array.from(document.querySelectorAll('body *')).filter(e=>!e.closest('@@chat.message@@')&&floating(e)&&visible(e));
 const set=new Set(hits);const outer=e=>{for(let n=e.parentElement;n;n=n.parentElement)if(set.has(n))return false;return true};
 const overlays=hits.filter(outer).slice(0,12).map(e=>({tag:e.tagName.toLowerCase(),cls:cls(e),role:e.getAttribute('role')||'',text:(e.innerText||'').trim().slice(0,160),
  buttons:Array.from(e.querySelectorAll('@@requests.button@@')).filter(visible).map(b=>(b.innerText||'').trim().slice(0,12)).filter(Boolean).slice(0,6)}));
 const items=Array.from(document.querySelectorAll('@@chat.message@@')).filter(e=>!e.querySelector('@@chat.message@@'));
 const tail=items.slice(-3).map(e=>{const plain=!!e.querySelector('@@requests.message_text@@')&&!e.querySelector('@@requests.card@@');const text=(e.innerText||'').trim();
  return {cls:[cls(e)].concat(Array.from(e.querySelectorAll('*')).map(cls).filter(Boolean).slice(0,3)).join(' ').slice(0,160),out:e.matches('@@chat.message_out@@')||!!e.querySelector('@@chat.message_out@@'),plain,length:text.length,text:plain?'':text.slice(0,160)}});
 return {messages:items.length,tail,overlays};
})()""")

class ClickSample:
 """申请点击前后的页面样子（只读取样，读不出来就跳过，从不影响申请本身）。"""
 def __init__(self,session):self.session=session;self.marks=[]
 async def mark(self,stage):
  try:
   seen=await asyncio.wait_for(boss_chat.evaluate(self.session,MARK_JS),timeout=3)
   if isinstance(seen,dict):self.marks.append((stage,seen));return True
  except Exception:pass
  return False
 async def after_click(self,stage):
  # 点后立刻读一次；读得出来再隔一小会儿读一次（提示常在点击后零点几秒才出现）。
  if await self.mark(stage):
   from .pacing import lognormal
   await asyncio.sleep(lognormal(0.6,0.3,0.3,1.2));await self.mark(stage+'_late')
 def log(self,job,person,kind,outcome,platform='boss'):
  if len(self.marks)<2 or self.marks[0][0]!='before':return
  try:
   from .conversation_semantics import redact
   from .logbook import log
   clean=lambda t:redact(t,person,160) if t else ''
   base=self.marks[0][1];known={(o.get('tag'),o.get('cls'),(o.get('text') or '')[:40]) for o in base.get('overlays') or []}
   stages=[]
   for stage,seen in self.marks[1:]:
    added=max(0,(seen.get('messages') or 0)-(base.get('messages') or 0))
    stages.append({'stage':stage,'messages_added':added,
     'new_messages':[{**t,'text':clean(t.get('text'))} for t in (seen.get('tail') or [])[-min(added,3):]] if added else [],
     'appeared':[{**o,'text':clean(o.get('text')),'buttons':[clean(b) for b in o.get('buttons') or []]} for o in seen.get('overlays') or [] if (o.get('tag'),o.get('cls'),(o.get('text') or '')[:40]) not in known][:6]})
   log('state',type='platform_request_click_sample',platform=platform,run_id=(job or {}).get('id'),request_kind=kind,outcome=outcome,actor='system',reason='receipt_diagnosis',stages=stages)
  except Exception:pass

def receipt_kind(text):
 if re.search(r'(?:请求|申请|希望|想|邀请|交换|索要).{0,15}(?:电话|手机)|(?:电话|手机).{0,12}(?:请求|申请|交换)',text):return 'exchange_phone'
 if re.search(r'(?:请求|申请|希望|想|邀请|交换|索要).{0,15}微信|微信.{0,12}(?:请求|申请|交换)',text):return 'exchange_wechat'
 if re.search(r'(?:请求|申请|希望|想|邀请|索要).{0,15}(?:发送|提供|获取|查看)?.{0,5}简历',text):return 'ask_resume'
 return None

def reconcile(store,case,person,observed):
 changed=False
 for value in person.get('contacts',[]):
  field='phone' if re.fullmatch(r'1[3-9]\d{9}',value) else None
  if field and not any(c['value']==value for c in person.setdefault('contact_records',[])):
   person['contact_records'].append({'kind':field,'value':value,'source':'conversation_text','at':time.time()});changed=True
 for card in observed.get('cards',[]):
  text=card.get('text','');kind=receipt_kind(text)
  # Existing outbound request cards are imported to prevent repeat requests.
  if kind and card.get('out') and not any(a.get('kind')==kind for a in person.get('platform_actions',[])):
   person.setdefault('platform_actions',[]).append({'id':uuid.uuid4().hex,'kind':kind,'status':'pending','at':time.time(),'source':'platform_history','evidence':text,'receipt_id':card.get('id')});changed=True
  # Never treat our own phone number / WeChat in an outgoing card as theirs.
  if card.get('incoming'):
   values=[]
   values += [('phone',v) for v in re.findall(r'(?:手机号|手机|电话)\s*(?:[:：]\s*|\s+)(1[3-9]\d{9})(?!\d)',text)]
   values += [('wechat',v) for v in re.findall(r'(?:微信账号|微信号?)\s*(?:[:：]\s*|\s+)([A-Za-z][A-Za-z0-9_-]{4,19})(?![A-Za-z0-9_-])',text)]
   for field,value in values:
    if value not in person.setdefault('contacts',[]):person['contacts'].append(value);changed=True
    if not any(c['value']==value for c in person.setdefault('contact_records',[])):
     person['contact_records'].append({'kind':field,'value':value,'source':'platform_incoming_card','receipt_id':card.get('id'),'at':time.time()});changed=True
 for action in person.get('platform_actions',[]):
  if action.get('kind') not in BUTTONS:continue
  kind=action['kind'];field=FIELDS[kind]
  obtained=bool(person.get('resumes')) if field=='resume' else any(c['kind']==field for c in person.get('contact_records',[]))
  matching=[c for c in observed.get('cards',[]) if c.get('out') and receipt_kind(c.get('text',''))==kind]
  if obtained and action['status']!='obtained':action.update(status='obtained',verified_at=time.time(),evidence='实际附件简历已到达' if field=='resume' else '已读取候选人实际联系方式');changed=True
  elif matching and re.search(r'已拒绝|对方拒绝',matching[-1]['text']) and action['status']!='declined':
   action.update(status='declined',verified_at=time.time(),evidence=matching[-1]['text']);changed=True
  elif matching and action['status'] in ('claimed','awaiting_verification'):
   action.update(status='pending',verified_at=time.time(),evidence=matching[-1]['text'],receipt_id=matching[-1].get('id'));changed=True
  if action.get('operation_id') and action['status'] in ('pending','obtained','declined'):
   ledger=ActionLedger(store.db);op=ledger.get(action['operation_id'])
   if op['state'] in ('executing','unknown'):ledger.transition(op['id'],'verified',evidence=action['evidence'],verification='platform_request_card');changed=True
 if changed:store.audit(case,'platform_request_synced',candidate_id=person['id'],reason='申请回执与实际资料分别核验，申请不计作获取成功')


def available(case,person,observed):
 if not case.get('execution',{}).get('request_resume',True):return {}
 if not person.get('inbox') or person.get('status') in TERMINAL:return {}
 from .autonomy import intent_labels,day_key
 if set(intent_labels(person['inbox'][-1]['text']))&{'decline','later'}:return {}
 count=sum(1 for m in person.get('outbox',[]) if m.get('claimed_at') and not handed_over(m) and day_key(m['claimed_at'])==day_key())+sum(1 for a in person.get('platform_actions',[]) if a.get('at') and day_key(a['at'])==day_key())
 if count>=case.get('autonomy',{}).get('max_messages_per_candidate_day',6):return {}
 if any(a.get('kind') in BUTTONS for a in person.get('platform_actions',[])):
  # One outstanding channel at a time; never switch channels to bypass refusal.
  if any(a.get('kind') in BUTTONS and a['status']!='obtained' for a in person['platform_actions']):return {}
 result={}
 for kind in BUTTONS:
  if kind!='ask_resume' and (not case.get('execution',{}).get('request_contacts',False) or person.get('resumes')):continue
  if any(a.get('kind')==kind for a in person.get('platform_actions',[])):continue
  if kind=='ask_resume' and person.get('resumes'):continue
  if kind!='ask_resume' and person.get('contacts'):continue
  if observed.get('buttons',{}).get(kind,{}).get('enabled'):result[kind]='通过平台'+BUTTONS[kind]+'按钮发起一次申请；等待同意，实际资料到达才计入结果'
 return result

# 一次资料申请最多的页面点击数（申请、确认）。
REQUEST_ACTIONS=2
# 12-24 issue #90：点“求简历”后要等一会儿才弹出“确定向牛人索取简历吗”，点完马上只看一次会漏掉、申请就没发出去。
# 只读地多看几次，看到确认框或我方申请卡片就停；都没有就照旧按回执不明处理，不重点。
CONFIRM_READS=8
CONFIRM_WAIT_SECONDS=0.7


async def _await_confirmation(session,kind,known):
 """等确认框出现，返回它（没出现返回 None）。known：点之前会话里已有的我方同类申请卡片数，多出来就是平台直接发出、不需要确认。"""
 from .pacing import jitter
 for attempt in range(CONFIRM_READS):
  if attempt:await asyncio.sleep(jitter(CONFIRM_WAIT_SECONDS))
  seen=await inspect(session);found=seen.get('confirmations',{}).get(kind)
  if found:return found
  if _own_requests(seen,kind)>known:return None
 return None


def _own_requests(observed,kind):return sum(1 for c in observed.get('cards',[]) if c.get('out') and receipt_kind(c.get('text',''))==kind)


async def execute(manager,job,session,case,person,kind):
 if kind not in BUTTONS:raise SourcingError('未知资料申请动作')
 await manager.checkpoint(job)
 snapshot=await boss_chat.read_conversation(session,**person['conversation'])
 controls=await inspect(session)
 fresh=manager.cases.load(case['id']);person=manager.cases.candidate(fresh,person['id'])
 from .autonomy import intent_labels
 if not fresh.get('autonomy',{}).get('enabled') or fresh.get('config_revision')!=case.get('config_revision'):return 'blocked'
 if job.get('account_runner') and not manager.account_execution.can_send(case['id'],**case_env_kw(case)):return 'blocked'
 if person.get('inbox') and any(x in intent_labels(person['inbox'][-1]['text']) for x in ('decline','later')):return 'blocked'
 reconcile(manager.cases,fresh,person,controls)
 if kind not in available(fresh,person,controls):return 'not_available'
 from .receipt_policy import continuation
 has_unknown=unsettled(person)
 if has_unknown and kind not in continuation(person,snapshot):return 'blocked'
 # 11-28 二批终审：申请最多两次点击（申请、确认）。开始前本小时和今天都要够这两次，免得点了申请却因预算点不了确认。
 headroom=getattr(session,'page_budget_headroom',None)
 if headroom and not headroom(REQUEST_ACTIONS):return 'blocked'
 # The old send lease remains locked. A distinct, explicitly requested contact
 # exchange uses its own lease and can never authorize another text send.
 resource='candidate:'+lease_key(person)+':platform-request'  # 12-12 终审 I-3：交接过的人在新账号另起占位
 ledger=ActionLedger(manager.cases.db)
 try:op=ledger.claim(task_id='case:'+case['id'],resource=resource,capability=kind,identity=kind,run_id=job['id'],expectation={'case_id':case['id'],'candidate_id':person['id']})
 except ActionBlocked:return 'blocked'
 action={'id':uuid.uuid4().hex,'kind':kind,'status':'claimed','operation_id':op,'at':time.time()}
 person.setdefault('platform_actions',[]).append(action);manager.cases.audit(fresh,'platform_request_claimed',candidate_id=person['id'],action_id=action['id'],request_kind=kind)
 started=False;settled=False;sample=ClickSample(session);outcome='awaiting_verification'
 async def click():
  nonlocal started
  current_snapshot=await boss_chat.read_conversation(session,**person['conversation'])
  latest=manager.cases.load(case['id']);p=manager.cases.candidate(latest,person['id'])
  if not latest.get('autonomy',{}).get('enabled') or latest.get('config_revision')!=case.get('config_revision') or p['status'] in TERMINAL:raise SourcingError('申请授权或状态已变化')
  if job.get('account_runner') and not manager.account_execution.can_send(case['id'],**case_env_kw(case)):raise SourcingError('岗位已暂停')
  if unsettled(p) and kind not in continuation(p,current_snapshot):raise SourcingError('后续意向已变化，保留旧消息防重发保护')
  current=await inspect(session);button=current.get('buttons',{}).get(kind)
  if not button or not button['enabled']:raise SourcingError('申请按钮不可用')
  loc=session.page.locator(button['selector'])
  if await loc.count()!=1:raise SourcingError('申请按钮不唯一')
  await sample.mark('before')
  ledger.transition(op,'executing');started=True
  await asyncio.wait_for(loc.click(timeout=5000),timeout=12)
  await sample.after_click('click')
 try:
  await session._act('click',click)
  confirmation=await _await_confirmation(session,kind,_own_requests(controls,kind))
  if confirmation:
   await manager.checkpoint(job)
   async def confirm():
    await boss_chat.read_conversation(session,**person['conversation'])
    latest=manager.cases.load(case['id'])
    if latest.get('config_revision')!=case.get('config_revision') or not latest.get('autonomy',{}).get('enabled'):raise SourcingError('确认前授权发生变化')
    if job.get('account_runner') and not manager.account_execution.can_send(case['id'],budget=False,**case_env_kw(case)):raise SourcingError('确认前任务已暂停')
    now=(await inspect(session)).get('confirmations',{}).get(kind)
    if now!=confirmation:raise SourcingError('申请确认框已变化')
    loc=session.page.locator(now['selector'])
    if await loc.count()!=1:raise SourcingError('申请确认按钮不唯一')
    await asyncio.wait_for(loc.click(timeout=5000),timeout=12)
    # 点过“确定”就记下：以后能分清“发出去了、没读到回执”和“确认框没点到、没发出去”。
    latest=manager.cases.load(case['id']);p=manager.cases.candidate(latest,person['id'])
    next(a for a in p['platform_actions'] if a['id']==action['id'])['confirmed_at']=time.time()
    manager.cases.audit(latest,'platform_request_confirmed',candidate_id=p['id'],action_id=action['id'],request_kind=kind)
    await sample.after_click('confirm')
   # 确认是收尾已经点出去的申请：照常计数，不被页面预算拦下（与发送后的回执滚动相同）。
   await (getattr(session,'act_exempt',None) or session._act)('click',confirm)
  for _ in range(3):
   await boss_chat.read_conversation(session,**person['conversation']);current=await inspect(session)
   latest=manager.cases.load(case['id']);p=manager.cases.candidate(latest,person['id']);reconcile(manager.cases,latest,p,current)
   a=next(a for a in p['platform_actions'] if a['id']==action['id'])
   if a['status'] in ('pending','obtained'):
    outcome='verified_request' if a['status']=='pending' else 'obtained';return outcome
   await asyncio.sleep(1)
  settled=True  # 三次都没读到回执、正常走完（不是被暂停或出错打断）：下面才取样
 finally:
  latest=manager.cases.load(case['id']);p=manager.cases.candidate(latest,person['id']);a=next(a for a in p['platform_actions'] if a['id']==action['id'])
  if a['status']=='claimed':
   a['status']='awaiting_verification' if started else 'not_executed'
   ledger.transition(op,'unknown' if started else 'failed',reason='申请结果未核实，禁止重复' if started else '点击前校验未通过')
   manager.cases.audit(latest,'platform_request_unknown' if started else 'platform_request_blocked',candidate_id=p['id'],action_id=a['id'])
   if started and settled:await log_unverified(session,job,p,kind)
  if started:
   await sample.mark('settled');sample.log(job,p,kind,outcome if settled or outcome!='awaiting_verification' else 'interrupted')
 return 'awaiting_verification'
