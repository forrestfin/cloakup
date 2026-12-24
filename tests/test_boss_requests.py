from types import SimpleNamespace as NS
import pytest
from cloakup.boss_requests import available,reconcile,receipt_kind
from cloakup.storage import Database
from cloakup.action_gateway import ActionLedger

def person():return {'id':'p','status':'waiting_reply','inbox':[{'text':'你好'}],'resumes':[],'contacts':[],'platform_actions':[]}
def controls():return {'buttons':{k:{'enabled':True} for k in ('ask_resume','exchange_phone','exchange_wechat')},'cards':[]}
def test_available_uses_actual_buttons_and_blocks_duplicate_channels():
 p=person();c={'execution':{'request_contacts':True}};o=controls()
 assert len(available(c,p,o))==3
 p['platform_actions']=[{'kind':'exchange_phone','status':'pending'}]
 assert not available(c,p,o)
 p['platform_actions'][0]['status']='awaiting_verification'
 assert not available(c,p,o)
 p['platform_actions'][0]['status']='declined'
 assert not available(c,p,o)
 p['platform_actions'][0]['status']='obtained';p['contacts']=['13812345678']
 assert set(available(c,p,o))=={'ask_resume'}
 p['resumes']=['file'];assert not available(c,p,o)

def test_outbound_card_is_request_not_obtained_contact():
 p=person();events=[];s=NS(audit=lambda *a,**kw:events.append(a[1]))
 card={'id':'receipt','text':'请求交换电话 手机：13812345678','out':True,'incoming':False}
 reconcile(s,{},p,{'cards':[card]});reconcile(s,{},p,{'cards':[card]})
 assert len(p['platform_actions'])==1 and p['platform_actions'][0]['status']=='pending'
 assert not p['contacts'] and not available({'execution':{}},p,controls())

def test_incoming_contact_card_records_actual_values_and_resolves_unknown(tmp_path):
 db=Database(tmp_path);ledger=ActionLedger(db);p=person()
 ident=ledger.claim(task_id='c',resource='p',capability='exchange_phone',identity='once');ledger.transition(ident,'executing');ledger.transition(ident,'unknown')
 p['platform_actions']=[{'id':'a','kind':'exchange_phone','status':'awaiting_verification','operation_id':ident}]
 store=NS(db=db,audit=lambda *a,**kw:None)
 reconcile(store,{},p,{'cards':[{'id':'candidate-card','text':'手机号：13812345678','incoming':True,'out':False}]})
 assert p['contacts']==['13812345678'] and p['platform_actions'][0]['status']=='obtained'
 assert ledger.get(ident)['state']=='verified' and p['contact_records'][0]['receipt_id']=='candidate-card'
 reconcile(store,{},p,{'cards':[]});assert len(p['contacts'])==1

def test_actual_resume_and_request_are_separate():
 p=person();s=NS(audit=lambda *a,**kw:None)
 reconcile(s,{},p,{'cards':[{'id':'r','text':'希望您发送附件简历','out':True}]})
 assert p['platform_actions'][0]['kind']=='ask_resume' and not p['resumes']
 p['resumes']=['platform-message:file'];reconcile(s,{},p,{'cards':[]})
 assert p['platform_actions'][0]['status']=='obtained'

@pytest.mark.parametrize('kind,text', [('ask_resume','希望您发送附件简历'),('exchange_phone','请求交换电话'),('exchange_wechat','请求交换微信')])
async def test_click_once_receipt_and_duplicate_prevented(tmp_path,monkeypatch,kind,text):
 from cloakup.sourcing import CaseStore
 import cloakup.boss_requests as br
 store=CaseStore(tmp_path);c=store.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j')
 store.bind_job(c,{'title':'岗位','requirements':'要求'});store.set_autonomy(c,True,source='test');c['execution']={'request_contacts':True}
 p=store.add_candidate(c,'person','https://www.zhipin.com/web/chat/index',{'summary':'招聘经历'})
 p['conversation']={'chat_id':'12-0','receiver':'甲','job_title':'岗位'};store.receive(c,p['id'],'hi','你好');store.save(c)
 calls=[]
 class Locator:
  async def count(self):return 1
  async def click(self,**kw):calls.append('click')
 class Session:
  page=NS(locator=lambda *a:Locator())
  async def _act(self,kind,fn):return await fn()
 async def checkpoint(*a):pass
 async def read(*a,**kw):return {'valid':True,'messages':[]}
 async def inspect(*a):
  o=controls();o['buttons'][kind]['selector']='#request'
  if calls:o['cards']=[{'id':'receipt','text':text,'out':True}]
  return o
 monkeypatch.setattr(br,'inspect',inspect);monkeypatch.setattr(br.boss_chat,'read_conversation',read)
 manager=NS(cases=store,checkpoint=checkpoint);job={'id':'run'}
 assert await br.execute(manager,job,Session(),c,p,kind)=='verified_request'
 saved=store.load(c['id']);p=store.candidate(saved,p['id'])
 assert p['platform_actions'][0]['status']=='pending' and not p.get('contacts')
 assert await br.execute(manager,job,Session(),saved,p,kind)=='not_available'
 assert calls==['click']
 assert await br.execute(manager,job,Session(),saved,p,'exchange_wechat')=='not_available'

async def test_harness_admits_native_buttons_after_answer_without_repeating_text(tmp_path):
 from cloakup import decision_runtime as dr
 p=person();p.update(outbox=[],conversation={'chat_id':'12-0'},handled_reply_id='reply',inbox=[{'external_id':'reply','text':'你好'}],online_resume_checked_at=1)
 c={'execution':{'request_contacts':True},'autonomy':{'max_messages_per_candidate_day':6}}
 actions,_,_=dr.capabilities(c,p,{},controls())
 assert {'ask_resume','exchange_phone','exchange_wechat'}<=set(actions)
 assert 'request_both' not in actions
 p['platform_actions']=[{'id':'a','kind':'exchange_phone','status':'pending','at':1}]
 actions,_,_=dr.capabilities(c,p,{},controls())
 assert set(actions)=={'wait'}

def test_resume_only_default_disables_optional_contact_requests():
 p=person();c={'execution':{}}
 assert set(available(c,p,controls()))=={'ask_resume'}
 p['resumes']=['actual-file']
 assert not available(c,p,controls())


def _request_world(tmp_path,monkeypatch,*,confirm=True):
 from cloakup.sourcing import CaseStore
 import cloakup.boss_requests as br
 store=CaseStore(tmp_path);c=store.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j')
 store.bind_job(c,{'title':'岗位','requirements':'要求'});store.set_autonomy(c,True,source='test');c['execution']={'request_contacts':True}
 p=store.add_candidate(c,'person','https://www.zhipin.com/web/chat/index',{'summary':'招聘经历'})
 p['conversation']={'chat_id':'12-0','receiver':'甲','job_title':'岗位'};store.receive(c,p['id'],'hi','你好');store.save(c)
 calls=[]
 class Locator:
  def __init__(self,sel):self.sel=sel
  async def count(self):return 1
  async def click(self,**kw):calls.append(self.sel)
 async def checkpoint(*a):pass
 async def read(*a,**kw):return {'valid':True,'messages':[]}
 async def inspect(*a):
  o=controls();o['buttons']['exchange_phone']['selector']='#request'
  if calls==['#request'] and confirm:o['confirmations']={'exchange_phone':{'selector':'#confirm'}}
  if '#confirm' in calls or (calls and not confirm):o['cards']=[{'id':'receipt','text':'请求交换电话','out':True}]
  return o
 monkeypatch.setattr(br,'inspect',inspect);monkeypatch.setattr(br.boss_chat,'read_conversation',read)
 return br,store,c,p,calls,NS(cases=store,checkpoint=checkpoint)


async def test_two_click_request_needs_room_for_both_clicks_before_starting(tmp_path,monkeypatch):
 # 11-28 二批终审：申请是“申请 + 确认”两次点击。预算只够一次时原来会点出申请、确认被拦，留下一个结果不明的申请。现在开始前不够两次就不占位、不点击。
 br,store,c,p,calls,manager=_request_world(tmp_path,monkeypatch)
 asked=[]
 class Session:
  page=NS(locator=lambda sel:None)
  def page_budget_headroom(self,need):asked.append(need);return False
  async def _act(self,kind,fn):return await fn()
 assert await br.execute(manager,{'id':'run'},Session(),c,p,'exchange_phone')=='blocked'
 assert asked==[2] and calls==[] and not store.candidate(store.load(c['id']),p['id']).get('platform_actions')


async def test_confirm_click_that_completes_a_started_request_is_not_refused_by_the_budget(tmp_path,monkeypatch):
 # 11-28 二批终审：申请已点出去，确认点击是收尾，和发送后的回执滚动一样照常计数但不被预算拦下。
 from cloakup.account_execution import ActionBudgetExhausted
 br,store,c,p,calls,manager=_request_world(tmp_path,monkeypatch)
 class Locator:
  def __init__(self,sel):self.sel=sel
  async def count(self):return 1
  async def click(self,**kw):calls.append(self.sel)
 exempt=[]
 class Session:
  page=NS(locator=lambda sel:Locator(sel))
  def page_budget_headroom(self,need):return True
  async def _act(self,kind,fn):
   if calls:raise ActionBudgetExhausted('hour',9e9)  # 申请点出去后预算刚好用完
   return await fn()
  async def act_exempt(self,kind,fn):exempt.append(kind);return await fn()
 assert await br.execute(manager,{'id':'run'},Session(),c,p,'exchange_phone')=='verified_request'
 assert calls==['#request','#confirm'] and exempt==['click']


async def test_unverified_request_logs_what_the_page_showed(tmp_path,monkeypatch):
 # 12-07 BOSS 讨要简历：12-01 到 12-07 点了 39 次，点击后的回执 0 次读到，仓库里没有真实页面样本。
 # 申请点出去却没读到回执时，把消息区最后几项和可见弹窗的样子记一条日志（只读）：纯文字消息只记长度，其余文字先隐去身份。
 from cloakup import logbook
 br,store,c,p,calls,manager=_request_world(tmp_path,monkeypatch,confirm=False)
 p['conversation']['receiver']='张三丰';store.save(c)
 async def inspect(*a):
  o=controls();o['buttons']['ask_resume']['selector']='#request';return o  # 点完以后一直没有出现系统认得的卡片
 async def probe(session):
  return {'tail':[{'tag':'div','cls':'message-item','inner':['item-friend','text-content'],'message':True,'out':False,'plain':True,'card':False,'length':11,'text':''},
                  {'tag':'div','cls':'message-item','inner':['item-system'],'message':True,'out':False,'plain':False,'card':False,'length':12,'text':'已向张三丰发送简历请求'}],
          'dialogs':[{'cls':'dialog-wrap','text':'确定向张三丰索取简历吗'}]}
 logs=[]
 monkeypatch.setattr(br,'inspect',inspect);monkeypatch.setattr(br,'probe',probe);monkeypatch.setattr(logbook,'log',lambda category,**kw:logs.append((category,kw)))
 async def no_sleep(_):return None
 monkeypatch.setattr(br.asyncio,'sleep',no_sleep)
 class Locator:
  def __init__(self,sel):self.sel=sel
  async def count(self):return 1
  async def click(self,**kw):calls.append(self.sel)
 class Session:
  page=NS(locator=lambda sel:Locator(sel))
  def page_budget_headroom(self,need):return True
  async def _act(self,kind,fn):return await fn()
 assert await br.execute(manager,{'id':'run'},Session(),c,p,'ask_resume')=='awaiting_verification'
 assert calls==['#request']
 seen=[kw for cat,kw in logs if cat=='state' and kw.get('type')=='platform_request_unverified']
 assert len(seen)==1 and seen[0]['request_kind']=='ask_resume' and seen[0]['run_id']=='run' and seen[0]['platform']=='boss'
 assert [t['text'] for t in seen[0]['tail']]==['','已向[已隐去身份]发送简历请求'] and seen[0]['tail'][0]['length']==11
 assert seen[0]['dialogs']==[{'cls':'dialog-wrap','text':'确定向[已隐去身份]索取简历吗'}]
 assert '张三丰' not in str(seen)


async def test_probe_failure_does_not_change_the_unverified_outcome(tmp_path,monkeypatch):
 # 取样读不出来（页面变了、超时）不影响结果：照旧记“未核实”，不重点。
 br,store,c,p,calls,manager=_request_world(tmp_path,monkeypatch,confirm=False)
 async def inspect(*a):
  o=controls();o['buttons']['ask_resume']['selector']='#request';return o
 async def probe(session):raise RuntimeError('page gone')
 monkeypatch.setattr(br,'inspect',inspect);monkeypatch.setattr(br,'probe',probe)
 async def no_sleep(_):return None
 monkeypatch.setattr(br.asyncio,'sleep',no_sleep)
 class Locator:
  def __init__(self,sel):self.sel=sel
  async def count(self):return 1
  async def click(self,**kw):calls.append(self.sel)
 class Session:
  page=NS(locator=lambda sel:Locator(sel))
  def page_budget_headroom(self,need):return True
  async def _act(self,kind,fn):return await fn()
 assert await br.execute(manager,{'id':'run'},Session(),c,p,'ask_resume')=='awaiting_verification'
 a=store.candidate(store.load(c['id']),p['id'])['platform_actions'][-1]
 assert a['status']=='awaiting_verification' and calls==['#request']


def test_probe_script_reads_the_tail_of_the_message_list_without_plain_text():
 # 取样脚本在页面上能跑：最后几项里普通文字消息不带正文，系统提示和卡片带文字；不在消息定位里的相邻项也取到。
 from tests.liepin_dom import evaluate
 import cloakup.boss_requests as br
 html=('<html><body><div class="chat-message-list">'
       '<div class="message-item"><div class="item-friend"><div class="text-content">候选人说的话</div></div></div>'
       '<div class="message-item"><div class="item-myself"><div class="text-content">我方说的话</div></div></div>'
       '<div class="message-tip">简历请求已发送</div>'
       '</div></body></html>')
 seen=evaluate(html,br.PROBE_JS,'https://www.zhipin.com/web/chat/index')
 assert [(t['message'],t['out'],t['plain'],t['text']) for t in seen['tail']]==[(True,False,True,''),(True,True,True,''),(False,False,False,'简历请求已发送')]
 assert seen['tail'][0]['length']==6 and seen['dialogs']==[]


def test_daily_message_cap_ignores_handed_over_messages_12_12():
 import time
 c={'execution':{'request_contacts':True},'autonomy':{'max_messages_per_candidate_day':1}}
 for flagged in (True,False):
  p=person();p['outbox']=[{'claimed_at':time.time(),'status':'sent',**({'handed_over':True} if flagged else {})}]
  assert bool(available(c,p,controls()))==flagged


async def test_request_click_logs_what_appeared_right_after_each_click_12_16(tmp_path,monkeypatch):
 # 12-16 issue #9：BOSS 求简历 178 次，点击后的回执 0 次读到，点完 3 秒取样也没有新卡片和弹窗。一闪而过的提示和确认小框只在点击后一刻可见：
 # 点前、点后立刻、稍后、核验结束各记一次页面上浮层的样子和消息条数，按点击前比对，只记新出现的；文字隐去身份，只写本机日志，不多点。
 from cloakup import logbook
 br,store,c,p,calls,manager=_request_world(tmp_path,monkeypatch,confirm=False)
 p['conversation']['receiver']='张三丰';store.save(c)
 async def inspect(*a):
  o=controls();o['buttons']['ask_resume']['selector']='#request';return o
 marks=[]
 async def evaluate(session,expression):
  assert expression==br.MARK_JS
  marks.append(len(calls))
  if not calls:return {'messages':5,'tail':[],'overlays':[{'tag':'div','cls':'top-bar','role':'','text':'消息','buttons':[]}]}
  return {'messages':6,'tail':[{'cls':'message-item item-system','out':False,'plain':False,'length':12,'text':'已向张三丰发送简历请求'}],
          'overlays':[{'tag':'div','cls':'top-bar','role':'','text':'消息','buttons':[]},{'tag':'div','cls':'boss-popover','role':'','text':'确定向张三丰索取简历吗','buttons':['取消','确定']}]}
 logs=[]
 monkeypatch.setattr(br,'inspect',inspect);monkeypatch.setattr(br.boss_chat,'evaluate',evaluate)
 monkeypatch.setattr(br,'probe',lambda s:(_ for _ in ()).throw(RuntimeError('skip')))
 monkeypatch.setattr(logbook,'log',lambda category,**kw:logs.append((category,kw)))
 async def no_sleep(_):return None
 monkeypatch.setattr(br.asyncio,'sleep',no_sleep)
 class Locator:
  def __init__(self,sel):self.sel=sel
  async def count(self):return 1
  async def click(self,**kw):calls.append(self.sel)
 class Session:
  page=NS(locator=lambda sel:Locator(sel))
  def page_budget_headroom(self,need):return True
  async def _act(self,kind,fn):return await fn()
 assert await br.execute(manager,{'id':'run'},Session(),c,p,'ask_resume')=='awaiting_verification'
 assert calls==['#request'] and marks[0]==0 and len(marks)>=3
 seen=[kw for cat,kw in logs if cat=='state' and kw.get('type')=='platform_request_click_sample']
 assert len(seen)==1 and seen[0]['platform']=='boss' and seen[0]['request_kind']=='ask_resume' and seen[0]['run_id']=='run' and seen[0]['outcome']=='awaiting_verification'
 stages={s['stage']:s for s in seen[0]['stages']}
 assert {'click','click_late','settled'}<=set(stages)
 click=stages['click']
 assert click['messages_added']==1 and click['new_messages']==[{'cls':'message-item item-system','out':False,'plain':False,'length':12,'text':'已向[已隐去身份]发送简历请求'}]
 assert click['appeared']==[{'tag':'div','cls':'boss-popover','role':'','text':'确定向[已隐去身份]索取简历吗','buttons':['取消','确定']}]
 assert '张三丰' not in str(seen)


async def test_click_sample_failure_never_changes_the_request(tmp_path,monkeypatch):
 # 取样读不出来就不记，申请照旧：不多点、不改结果。
 from cloakup import logbook
 br,store,c,p,calls,manager=_request_world(tmp_path,monkeypatch)
 async def evaluate(session,expression):raise RuntimeError('page gone')
 logs=[]
 monkeypatch.setattr(br.boss_chat,'evaluate',evaluate);monkeypatch.setattr(logbook,'log',lambda category,**kw:logs.append((category,kw)))
 class Locator:
  def __init__(self,sel):self.sel=sel
  async def count(self):return 1
  async def click(self,**kw):calls.append(self.sel)
 class Session:
  page=NS(locator=lambda sel:Locator(sel))
  def page_budget_headroom(self,need):return True
  async def _act(self,kind,fn):return await fn()
 assert await br.execute(manager,{'id':'run'},Session(),c,p,'exchange_phone')=='verified_request'
 assert calls==['#request','#confirm']
 assert not [kw for cat,kw in logs if kw.get('type')=='platform_request_click_sample']


def test_mark_script_lists_floating_layers_outside_messages_and_the_message_tail():
 # 取样脚本在页面上能跑：类名像提示／弹层的可见元素只取最外层，消息里的不算；消息只数条数和最后几条的样子，普通文字不带正文。
 from tests.liepin_dom import evaluate
 import cloakup.boss_requests as br
 html=('<html><body><div class="chat-message-list">'
       '<div class="message-item"><div class="item-myself"><div class="text-content">我方说的话</div></div></div>'
       '<div class="message-item"><div class="item-system"><div class="tip-text">简历请求已发送</div></div></div>'
       '</div><div class="boss-popover"><div class="popover-content">确定索取简历吗</div><button>取消</button><button>确定</button></div>'
       '<div class="toast-wrap">已发送</div></body></html>')
 seen=evaluate(html,br.MARK_JS,'https://www.zhipin.com/web/chat/index')
 assert seen['messages']==2
 assert [(t['plain'],t['text']) for t in seen['tail']]==[(True,''),(False,'简历请求已发送')]
 assert [(o['cls'],o['buttons']) for o in seen['overlays']]==[('boss-popover',['取消','确定']),('toast-wrap',[])]
 assert '确定索取简历吗' in seen['overlays'][0]['text'] and seen['overlays'][1]['text']=='已发送'


# 12-24 issue #90：BOSS 求简历点了 20 次、20 次没有回执；本机日志 12-20 到 12-24 的 25 次取样每次都弹出
# “确定向牛人索取简历吗？取消／确定”（class=exchange-tooltip），多数在点击 1 秒以后才出现，“确定”从没点过。
def _exchange_tooltip(text='确定向牛人索取简历吗？',shown=True):
 return ('<html><body><div class="chat-message-list"><div class="message-item"><div class="item-friend"><div class="text-content">你好</div></div></div></div>'
         '<div class="operate-box"><span class="operate-btn">求简历</span>'
         +(f'<div class="exchange-tooltip"><span class="text">{text}</span><div class="btn-box"><span class="btn-outline">取消</span><span class="btn-sure">确定</span></div></div>' if shown else '')
         +'<span class="chat-tooltip-custom">求简历</span></div></body></html>')


def test_resume_confirm_tooltip_is_recognised_12_24():
 from tests.liepin_dom import evaluate
 import cloakup.boss_requests as br
 url='https://www.zhipin.com/web/chat/index'
 seen=evaluate(_exchange_tooltip(),br.INSPECT_JS,url)
 assert set(seen['confirmations'])=={'ask_resume'} and seen['confirmations']['ask_resume']['selector']
 assert evaluate(_exchange_tooltip(shown=False),br.INSPECT_JS,url)['confirmations']=={}
 assert evaluate(_exchange_tooltip('索取简历需消耗 1 个道具，确定吗？'),br.INSPECT_JS,url)['confirmations']=={}


def _slow_confirm_world(tmp_path,monkeypatch,appears_on):
 """点申请后，确认框在第 appears_on 次读取时才出现（None 为一直不出现）。"""
 br,store,c,p,calls,manager=_request_world(tmp_path,monkeypatch)
 reads=[]
 async def inspect(*a):
  o=controls();o['buttons']['exchange_phone']['selector']='#request'
  if calls==['#request']:
   reads.append(1)
   if appears_on and len(reads)>=appears_on:o['confirmations']={'exchange_phone':{'selector':'#confirm'}}
  return o
 async def no_sleep(_):return None
 monkeypatch.setattr(br,'inspect',inspect);monkeypatch.setattr(br.asyncio,'sleep',no_sleep)
 class Locator:
  def __init__(self,sel):self.sel=sel
  async def count(self):return 1
  async def click(self,**kw):calls.append(self.sel)
 class Session:
  page=NS(locator=lambda sel:Locator(sel))
  async def _act(self,kind,fn):return await fn()
 return br,store,c,p,calls,manager,Session(),reads


async def test_confirm_popup_that_appears_late_is_still_clicked_once_12_24(tmp_path,monkeypatch):
 br,store,c,p,calls,manager,session,_=_slow_confirm_world(tmp_path,monkeypatch,appears_on=4)
 assert await br.execute(manager,{'id':'run'},session,c,p,'exchange_phone')=='awaiting_verification'
 assert calls==['#request','#confirm']
 # 点过“确定”要留下记录：以后能分清“发出去了、没读到回执”和“根本没发出去”。
 action=store.candidate(store.load(c['id']),p['id'])['platform_actions'][0]
 assert action['status']=='awaiting_verification' and action['confirmed_at']


async def test_missing_confirm_popup_stops_waiting_and_is_not_clicked_again_12_24(tmp_path,monkeypatch):
 br,store,c,p,calls,manager,session,reads=_slow_confirm_world(tmp_path,monkeypatch,appears_on=None)
 assert await br.execute(manager,{'id':'run'},session,c,p,'exchange_phone')=='awaiting_verification'
 assert calls==['#request'] and len(reads)<=20
 assert not store.candidate(store.load(c['id']),p['id'])['platform_actions'][0].get('confirmed_at')
