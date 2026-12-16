from types import SimpleNamespace as NS
from cloakup.boss_contact_consent import available,reconcile,needs_sync
from cloakup.boss_resume import is_permission_text
from cloakup.receipt_policy import continuation


def test_contact_permission_after_handoff_is_not_business_question():
 p={'id':'p','status':'resume_received','resumes':['file'],'handoff':{'done':True}}
 controls={'contact_requests':[{'kind':'accept_wechat'}]}
 assert 'accept_wechat' in available({},p,controls)
 assert not available({'execution':{'accept_contact_requests':False}},p,controls)
 assert is_permission_text('我想要和您交换微信，您是否同意\n拒绝\n同意')
 p['platform_actions']=[{'kind':'accept_wechat','status':'awaiting_verification'}]
 assert not available({},p,controls)


def test_consent_receipt_does_not_invent_contact_value():
 events=[];store=NS(audit=lambda *a,**kw:events.append(a[1]))
 p={'id':'p','platform_actions':[{'kind':'accept_wechat','status':'claimed','accepted_before':[]}]}
 reconcile(store,{},p,{'contact_accepted':[{'text':'已同意交换微信'}]})
 assert p['platform_actions'][0]['status']=='accepted'
 assert not p.get('contact_records')
 p['contact_records']=[{'kind':'wechat','value':'local_only'}]
 reconcile(store,{},p,{})
 assert p['platform_actions'][0]['status']=='obtained'


def test_distinct_thanks_requires_received_cv_and_later_incoming_anchor():
 p={'conversation':{'chat_id':'12-0'},'resumes':['platform-message:cv'],'outbox':[{'status':'delivery_unknown','text':'方便发简历吗','pre_send_history_ids':['cv']}]}
 s={'valid':True,'chat_id':'12-0','messages':[{'external_id':'cv','direction':'in','resume':True,'text':'resume.pdf'},{'external_id':'later','direction':'in','text':'嗯嗯，有需要可以直接电联高效沟通哈'}]}
 assert 'acknowledge_resume' in continuation(p,s)
 assert p['outbox'][0]['status']=='delivery_unknown'
 p['outbox'][0]['text']='简历已收到，谢谢您'
 assert 'acknowledge_resume' not in continuation(p,s)
 p['outbox'][0]['text']='方便发简历吗';s['messages'].pop()
 assert not continuation(p,s)


def test_unknown_lock_only_allows_context_proven_distinct_closure(tmp_path):
 import pytest
 from cloakup.sourcing import CaseStore,SourcingError
 s=CaseStore(tmp_path);c=s.create('https://www.zhipin.com/web/chat/job/edit?encryptId=x')
 s.bind_job(c,{'title':'招聘顾问','requirements':'招聘经历'})
 p=s.add_candidate(c,'p','https://www.zhipin.com/web/chat/index',{'summary':'招聘经历'})
 p['conversation']={'chat_id':'12-0','receiver':'顾问','job_title':'招聘顾问'}
 s.set_autonomy(c,True,source='test')
 old=s.draft(c,p['id'],'follow_up','方便发简历吗');s.authorize_automation(c,p['id'],old['id'],decision={'intent':'reply'})
 s.claim_send(c,p['id'],old['id']);old.update(status='delivery_unknown',pre_send_history_ids=['cv']);p['status']='resume_received';p['resumes']=['platform-message:cv']
 ack=s.draft(c,p['id'],'follow_up','简历已收到，谢谢您！');s.authorize_automation(c,p['id'],ack['id'],decision={'resume_receipt_ack':True,'resume_receipt_key':'cv'})
 with pytest.raises(SourcingError):s.claim_send(c,p['id'],ack['id'])
 snap={'valid':True,'chat_id':'12-0','messages':[{'external_id':'cv','direction':'in','text':'resume.pdf','resume':True},{'external_id':'later','direction':'in','text':'好的，有需要可以联系'}]}
 s.claim_send(c,p['id'],ack['id'],observed_snapshot=snap)
 assert ack['status']=='sending' and old['status']=='delivery_unknown'


def _consent_person(at,**action):
 return {'id':'p','status':'contacted','last_sync_at':0,'inbox':[{'external_id':'w','text':'我想要和您交换微信，您是否同意'}],'history':[],
         'platform_actions':[{'id':'a','kind':'accept_wechat','status':'awaiting_verification','at':at,'accepted_before':[],**action}]}


def test_consent_receipt_recheck_backs_off_by_count_not_every_five_minutes():
 # 12-13 日报：12-12 13:44 BOSS 候选人请求交换微信，系统点了同意，一直没看到回执；needs_sync 只要求距上次同步 5 分钟，两天打开 18 次。
 events=[];saved=[];store=NS(audit=lambda *a,**kw:events.append(a[1]),save=lambda case:saved.append(case))
 now=1_000_000_000.0;p=_consent_person(now-7200);case={'id':'c','candidates':{'p':p}}
 assert needs_sync(case,p,now=now)  # 还没复查过：照旧到期一次
 reconcile(store,case,p,{},now=now);p['last_sync_at']=now
 a=p['platform_actions'][0];assert a['status']=='awaiting_verification' and a['recheck']['checks']==1 and saved
 assert 3600*0.6<=a['recheck']['next_at']-now<=3600*1.8
 assert not needs_sync(case,p,now=now+600) and not needs_sync(case,p,now=now+3600*0.5)
 t=now+3600*1.81;assert needs_sync(case,p,now=t)
 reconcile(store,case,p,{},now=t);assert a['recheck']['checks']==2 and 14400*0.6<=a['recheck']['next_at']-t<=14400*1.8
 reconcile(store,case,p,{},now=t+60);assert a['recheck']['checks']==2  # 还没到下一次就不计
 t2=a['recheck']['next_at'];reconcile(store,case,p,{},now=t2);assert a['recheck']['checks']==3 and 86400*0.6<=a['recheck']['next_at']-t2<=86400*1.8
 t3=a['recheck']['next_at'];reconcile(store,case,p,{},now=t3);assert a['recheck']['checks']==4 and a['recheck']['next_at']-t3<=86400*1.8
 assert 'contact_permission_receipt_unknown' not in events


def test_consent_receipt_unknown_after_three_days_stops_opening_and_keeps_status():
 # 12-13 日报：点击后满 3 天仍没回执，记回执不明（状态值不改、不重点），不再为它打开会话。
 events=[];store=NS(audit=lambda *a,**kw:events.append(a[1]),save=lambda case:None)
 now=1_000_000_000.0;p=_consent_person(now-3*86400-60);case={'id':'c','candidates':{'p':p}}
 assert not needs_sync(case,p,now=now)
 reconcile(store,case,p,{},now=now)
 a=p['platform_actions'][0];assert a['status']=='awaiting_verification' and a['receipt_unknown_at']==now
 assert events.count('contact_permission_receipt_unknown')==1
 reconcile(store,case,p,{},now=now+60);assert events.count('contact_permission_receipt_unknown')==1 and a['receipt_unknown_at']==now
 assert not needs_sync(case,p,now=now+86400*5)
 # 之后看到回执仍按原逻辑记为已同意
 reconcile(store,case,p,{'contact_accepted':[{'text':'已同意交换微信','id':'x'}]},now=now+120)
 assert a['status']=='accepted' and not available(case,p,{'contact_requests':[{'kind':'accept_wechat'}]})


def test_consent_receipt_unknown_marked_at_safe_point_without_opening():
 # 12-13 日报：满 3 天后不再打开会话，回执不明由执行器安全点记下（expire，幂等）；12-12 13:45 那条按新规则 12-15 满 3 天。
 from cloakup.boss_contact_consent import expire
 events=[];saved=[];cases={}
 store=NS(audit=lambda *a,**kw:events.append(a[1]),save=lambda case:saved.append(case),load=lambda cid:cases[cid])
 clicked=1_000_000_000.0;p=_consent_person(clicked);case={'id':'c','platform':'boss','candidates':{'p':p}};cases['c']=case
 assert expire(store,case,now=clicked+2*86400)==0 and 'receipt_unknown_at' not in p['platform_actions'][0]
 assert needs_sync(case,p,now=clicked+2*86400)
 assert expire(store,case,now=clicked+3*86400+1)==1 and p['platform_actions'][0]['receipt_unknown_at']==clicked+3*86400+1
 assert expire(store,case,now=clicked+4*86400)==0 and events.count('contact_permission_receipt_unknown')==1
 p['platform_actions'][0].update(status='accepted');q=_consent_person(clicked);q['contact_records']=[{'kind':'wechat'}]
 cases['d']={'id':'d','candidates':{'q':q}};assert expire(store,cases['d'],now=clicked+5*86400)==0


def test_consent_expire_reloads_the_case_and_dates_actions_without_click_time():
 # 12-13 日报复核：expire 重新读一份岗位再写，不盖掉别处刚写的字段；没有点击时刻的旧记录按第一次看到的时刻起算，不会永远不到期。
 from cloakup.boss_contact_consent import expire
 events=[];saved=[];now=1_000_000_000.0
 stale=_consent_person(now-4*86400);fresh=_consent_person(now-4*86400);fresh['note']='newer'
 cases={'c':{'id':'c','candidates':{'p':fresh}}}
 store=NS(audit=lambda case,*a,**kw:(events.append(a[0]),saved.append(case)),save=lambda case:saved.append(case),load=lambda cid:cases[cid])
 assert expire(store,{'id':'c','candidates':{'p':stale}},now=now)==1
 assert fresh['platform_actions'][0]['receipt_unknown_at']==now and saved[-1]['candidates']['p']['note']=='newer' and 'receipt_unknown_at' not in stale['platform_actions'][0]
 old=_consent_person(None);del old['platform_actions'][0]['at'];cases['d']={'id':'d','candidates':{'p':old}}
 assert expire(store,cases['d'],now=now)==0 and old['platform_actions'][0]['first_seen_at']==now and saved[-1] is cases['d']
 assert needs_sync(cases['d'],old,now=now+86400)
 assert expire(store,cases['d'],now=now+3*86400)==1 and old['platform_actions'][0]['receipt_unknown_at']==now+3*86400
 assert not needs_sync(cases['d'],old,now=now+3*86400+60)


async def test_accept_click_logs_what_appeared_after_the_click_12_16(tmp_path,monkeypatch):
 # 12-16 issue #9：BOSS 同意交换微信 6 次都等不到回执。与求简历一样，点前、点后、核验结束各取一次样，只记新出现的浮层和消息（隐去身份，只写本机）。
 import cloakup.boss_contact_consent as cc
 import cloakup.boss_requests as br
 import cloakup.boss_resume as bres
 from cloakup import logbook
 from cloakup.sourcing import CaseStore
 store=CaseStore(tmp_path);c=store.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j')
 store.bind_job(c,{'title':'岗位','requirements':'要求'});store.set_autonomy(c,True,source='test')
 p=store.add_candidate(c,'person','https://www.zhipin.com/web/chat/index',{'summary':'招聘经历'})
 p['conversation']={'chat_id':'12-0','receiver':'李四','job_title':'岗位'};store.receive(c,p['id'],'hi','你好');store.save(c)
 request={'kind':'accept_wechat','text':'我想要和您交换微信，您是否同意','selector':'#agree','request_id':'r1','history':False}
 calls=[]
 async def permissions(session):return {'contact_requests':[] if calls else [request],'contact_accepted':[],'buttons':{},'cards':[]}
 async def read(*a,**kw):return {'valid':True,'messages':[]}
 async def evaluate(session,expression):
  assert expression==br.MARK_JS
  if not calls:return {'messages':3,'tail':[],'overlays':[]}
  return {'messages':3,'tail':[],'overlays':[{'tag':'div','cls':'toast-wrap','role':'','text':'李四已同意交换','buttons':[]}]}
 logs=[]
 monkeypatch.setattr(bres,'inspect_permissions',permissions);monkeypatch.setattr(cc.boss_chat,'read_conversation',read);monkeypatch.setattr(br.boss_chat,'evaluate',evaluate)
 monkeypatch.setattr(logbook,'log',lambda category,**kw:logs.append((category,kw)))
 async def no_sleep(_):return None
 monkeypatch.setattr(cc.asyncio,'sleep',no_sleep)
 class Locator:
  def __init__(self,sel):self.sel=sel
  async def count(self):return 1
  async def click(self,**kw):calls.append(self.sel)
 class Session:
  page=NS(locator=lambda sel:Locator(sel))
  async def _act(self,kind,fn):return await fn()
 async def checkpoint(*a):pass
 assert await cc.execute(NS(cases=store,checkpoint=checkpoint),{'id':'run'},Session(),c,p,'accept_wechat')=='awaiting_verification'
 assert calls==['#agree']
 seen=[kw for cat,kw in logs if cat=='state' and kw.get('type')=='platform_request_click_sample']
 assert len(seen)==1 and seen[0]['request_kind']=='accept_wechat' and seen[0]['outcome']=='awaiting_verification'
 assert seen[0]['stages'][0]['stage']=='click' and seen[0]['stages'][0]['appeared'][0]['text']=='[已隐去身份]已同意交换'
 assert '李四' not in str(seen)
