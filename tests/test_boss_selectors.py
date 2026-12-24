"""11-28 第四批 B 前半：BOSS 页面定位登记与失效检测。

现场（11-28 诊断）：网站改一个类名，系统看到的只是“列表为空”，接着判成“加载卡住”，自愈用尽就暂停，看不出是哪个定位坏了。
"""
import hashlib
import json
import pathlib
import re
import shutil
import subprocess
from types import SimpleNamespace as NS

import pytest

from cloakup import boss_selectors as bs
from cloakup.sourcing import SourcingError

ROOT = pathlib.Path(__file__).parent.parent / 'cloakup'


class DB:
 def __init__(self):self.docs={}
 def get(self,kind,ident):
  try:return json.loads(json.dumps(self.docs[(kind,ident)]))
  except KeyError:raise FileNotFoundError(ident) from None
 def put(self,kind,ident,doc):self.docs[(kind,ident)]=json.loads(json.dumps(doc))
 def list(self,kind):return [json.loads(json.dumps(v)) for (k,_),v in self.docs.items() if k==kind]
 def delete(self,kind,ident):return self.docs.pop((kind,ident),None) is not None


# ---- 登记表 ----

def test_every_locator_has_page_use_label_and_invariants():
 for name,entry in bs.REGISTRY.items():
  assert re.fullmatch(r'[a-z_]+\.[a-z_]+',name)
  assert entry['page'] in bs.PAGES and entry['use'] in bs.USES and entry['label'] and isinstance(entry['invariants'],dict),name
  assert isinstance(entry['selector'],str) and entry['selector'] and "'" not in entry['selector'],name  # 注入单引号 JS 字符串不能断开
  inv=entry['invariants']
  assert set(inv)<={'min','max','attr','within','with_label','evidence'},name
  assert set(entry)<={'selector','page','use','label','invariants','never_replace'},name
  if inv.get('within'):assert bs.REGISTRY[inv['within']]['page']==entry['page'],name
  if inv.get('attr'):re.compile(inv['attr'][1])


def test_send_path_locators_are_classified_send():
 # 输入框、会话头部身份核验、确认弹窗按钮都是发送类（永不自动替换，失效即按页面级问题暂停）。
 for name in ('chat.editor','chat.editor_rich','chat.container','chat.header_name','requests.button','requests.dialog','greeting.job_radio'):
  assert bs.REGISTRY[name]['use']=='send',name
 for name in ('chat.row','recommend.card','recommend.job_option','jobs.row'):
  assert bs.REGISTRY[name]['use']=='read',name
 assert bs.REGISTRY['chat.row']['invariants']['attr']==('data-id',r'^[1-9]\d*-\d+$')


def test_inject_rejects_unknown_names():
 assert bs.inject("q('@@chat.row@@')")=="q('.geek-item[data-id]:not(.group-item)')"
 with pytest.raises(KeyError):bs.inject("q('@@chat.nope@@')")


# 11-28 诊断：选择器搬进登记表后，页面脚本逐字不变（搬之前的哈希）。以后有意改登记写法时，同时更新这里。
# 12-24 issue #90：requests.dialog 加上求简历确认小框（.exchange-tooltip），boss_requests.INSPECT_JS 的哈希随之更新。
# 11-28：RISK_NOTICE_JS、RECOVERY_GUARD_JS、HEALTH_JS 内嵌风险词名单，名单加入硬风控提示后这三项的哈希随之更新（选择器写法未变）。
# 11-28 外挂警告加固 A：RISK_NOTICE_JS 内嵌只读的一闪提示记录器并优先报硬风控词，这三项的哈希再次更新（选择器写法未变）。
# 11-28 外挂警告加固 Fix round 1：记录器移到单独的 risk_flash（RISK_FLASH_JS），RISK_NOTICE_JS 改为多个命中时报硬风控，三项哈希再次更新（选择器写法未变）。
# 11-28 外挂警告加固 Fix round 2：记录器先用 textContent 快速过滤，内嵌它的 RECOVERY_GUARD_JS、HEALTH_JS 哈希更新（选择器写法未变）。
# 12-20：greeting_policy.READ_ROWS 每行另带 control_shapes（行附近控件的标签、类名、尺寸，只读诊断），哈希更新（选择器写法未变）。
# 12-23：READ_ROWS 认新版编辑图标 .iboss-edit，并在行外、仍只属于本岗位的范围里找（beside），哈希更新。
# 12-24 issue #86：风险词加“异常访问行为”、验证文字加两句，RISK_NOTICE_JS、RECOVERY_GUARD_JS、HEALTH_JS 哈希更新（去掉新词后与原来逐字相同）。
ORIGINAL = {
 ('boss_chat','ROWS_JS'):'ff8f63bd277171e0',('boss_chat','IDENTITY_READER_JS'):'be4758d0b65a1fa1',('boss_chat','IDENTITY_JS'):'bb99d7217b7c20e7',
 ('boss_chat','MESSAGE_STATUS_JS'):'a43f3eb870170806',('boss_chat','SNAPSHOT_JS'):'ab839ae10977b241',('boss_chat','RECOVERY_GUARD_JS'):'b3144143619b08f8',
 ('boss_chat','LIST_SCROLL_JS'):'b9d0611dc22fda6e',('boss_chat','FILTER_PROBE_JS'):'d601116b5d5d45f1',
 ('page_health','HEALTH_JS'):'a1ba1a53c2a9a01e',('page_health','MENU_JS'):'58ece9b84844df81',('page_health','MENU_SKIP'):'b423b1e3183fe517',('page_health','MENU_DIALOGS'):'0090a96f614bd091',
 ('access','CANDIDATE_AREAS'):'d9af40ac2a3699ad',('access','RISK_AREAS'):'45d3cb085df211d6',('access','RISK_SKIP'):'f446565cf37d8df0',('access','RISK_NOTICE_JS'):'dd910f4ff15e2e68',
 ('boss_recommend','SWITCH_LABEL'):'d1b319ea3e017571',('boss_recommend','CARD_IDS'):'1d766d5e1edf3a75',('boss_recommend','CARDS_JS'):'2000a19e436fedf4',
 ('boss_recommend','FILTER_ACTIVE_JS'):'bb78e9b661adb8fc',('boss_recommend','GREETING_ENABLED_JS'):'25aed89d82622da3',('boss_recommend','GREETING_ROWS_JS'):'a35410ad9213f870',
 ('boss_contact','GREETING_ENABLED_JS'):'25aed89d82622da3',('boss_contact','GREETING_RADIO_JS'):'b56c6d9dbfea2889',
 ('greeting_policy','READ_ROWS'):'d8d4fc788ea19af4',('greeting_policy','GREETING_ENABLED_JS'):'25aed89d82622da3',('greeting_policy','SELECTED_JOB_JS'):'a3efeda85fa58e77',('greeting_policy','GREETING_READY_JS'):'20824e24540f0035',
 ('boss_contact_consent','INSPECT_JS'):'17e796a4b06cfa8d',('resume_archive','PREVIEW_DOWNLOAD_JS'):'77f390f8ce1ea49d',('resume_capture','RESUME_TEXT_JS'):'0b5d7c7349747891',('workbench','MENU_PROBE_JS'):'2782fb8f1fba8070',
 ('boss_jobs','OPTIONS_JS'):'70bea803968713e7',('boss_jobs','ROWS_JS'):'d6e5d6cc2fb6a900',('boss_resume','CONTROLS_JS'):'a6a5a14d515b9430',('boss_requests','INSPECT_JS'):'ff706f9a57bc416c',
}


@pytest.mark.parametrize('module,name',sorted(ORIGINAL))
def test_page_scripts_are_byte_identical_after_moving_selectors(module,name):
 import importlib
 value=getattr(importlib.import_module('cloakup.'+module),name)
 assert '@@' not in value
 assert hashlib.sha256(value.encode()).hexdigest()[:16]==ORIGINAL[(module,name)]


def test_built_locators_keep_their_original_text():
 from cloakup import boss_recommend as br
 assert bs.chat_row_for('12-0')=='.geek-item[data-id="12-0"]:not(.group-item)'
 assert bs.job_option_for('abcDEF12~')=='.job-selecter-wrap li.job-item[value="abcDEF12~"]'
 assert br.filter_option_js('本科')=='Array.from(document.querySelectorAll(".option")).filter(e=>e.innerText.trim()==='+json.dumps('本科')+').map(e=>e.classList.contains("active"))'
 assert br.geek_owner_js('#a > b')=='document.querySelector("#a > b")?.closest("[data-geekid]")?.getAttribute("data-geekid")'


GENERIC = {'*','img','time','button','li','textarea','body *','a,li,div,span','input[type="password"]','input[type=radio]',
           'iframe[src*="captcha"],iframe[src*="verify"],[class*="captcha"]'}


# browser_diagnostics.py 只给维护者做显式只读诊断（不参与读写判断），定位留在本地，不扫描。
@pytest.mark.parametrize('filename',['boss_chat.py','boss_recommend.py','boss_jobs.py','page_health.py','boss_contact.py','boss_resume.py','boss_requests.py','access.py',
                                     'greeting_policy.py','boss_contact_consent.py','resume_archive.py','resume_capture.py','workbench.py'])
def test_boss_locators_come_from_the_registry(filename):
 # 写死的 BOSS 类名、id 不能再散落在适配器里：只能是 @@名字@@ 或通用标签（登录框、验证码框、* 等）。
 source=(ROOT/filename).read_text()
 for m in re.finditer(r"(querySelectorAll|querySelector|closest|matches|locator)\(\s*(?:'([^']*)'|\"([^\"]*)\")",source):
  call,literal=m.group(1),m.group(2) if m.group(2) is not None else m.group(3)
  if literal.strip().startswith('+'):continue  # '...querySelector('+变量+')...'：拼接的是变量，变量本身来自登记表（见上面的逐字测试）
  if '@@' in literal:assert re.fullmatch(r'[\s,*]*',bs.TOKEN.sub('',literal)),(filename,call,literal)
  else:assert literal in GENERIC,(filename,call,literal)


# ---- 失效检测 ----

def _result(counts,confirmed=True,skipped=()):
 results={n:{'count':c} for n,c in counts.items()}
 results.update({n:{'skipped':'no_parent'} for n in skipped})
 return {'confirmed':confirmed,'results':results}


def test_drift_script_is_read_only_and_parses():
 expr=bs.expression('chat',['chat.row','chat.container','chat.row_name','chat.editor'])
 for word in ('click(','scrollTop=','scrollIntoView','dispatchEvent','focus(','.value=','innerHTML=','location.href=','reload('):
  assert word not in bs.DRIFT_JS,word
 node=shutil.which('node')
 if not node:pytest.skip('node 不可用，只做静态检查')
 code='new Function("return "+'+json.dumps(expr)+');'
 for module in ('boss_chat','page_health','boss_jobs','boss_resume','boss_requests'):
  import importlib
  mod=importlib.import_module('cloakup.'+module)
  for name in ('ROWS_JS','IDENTITY_JS','RECOVERY_GUARD_JS','HEALTH_JS','OPTIONS_JS','CONTROLS_JS','INSPECT_JS','FILTER_PROBE_JS'):
   if hasattr(mod,name):code+='new Function("return "+'+json.dumps(getattr(mod,name))+');'
 assert subprocess.run([node,'-e',code],capture_output=True,timeout=20).returncode==0


def test_unconfirmed_page_is_never_judged():
 # 还在加载、掉登录、地址不对：页面类型没确认，什么都不判。
 assert bs.judge(['chat.row'],_result({'chat.row':0},confirmed=False)) is None
 assert bs.judge(['chat.row'],None) is None


def test_invariants_min_max_and_skips():
 names=['chat.row','chat.container','chat.row_name','chat.message']
 verdicts=bs.judge(names,_result({'chat.row':0,'chat.container':2,'chat.message':0},skipped=['chat.row_name']))
 assert verdicts==[('chat.row',False,0),('chat.container',False,2),('chat.message',True,0)]
 assert bs.judge(['chat.row'],_result({'chat.row':-1}))==[('chat.row',False,-1)]  # 定位写法本身失效
 spec=json.loads(bs.expression('chat',['chat.row','chat.row_name','chat.editor']).rsplit(')(',1)[1][:-1])
 items={i['name']:i for i in spec['items']}
 assert items['chat.row']['attr']==['data-id',r'^[1-9]\d*-\d+$'] and items['chat.row_name']['within']=={'selector':bs.selector('chat.row'),'attr':['data-id',r'^[1-9]\d*-\d+$']} and items['chat.editor']['with_label']=='发送'
 with pytest.raises(ValueError):bs.expression('chat',['recommend.card'])


def _logs(monkeypatch):
 seen=[]
 from cloakup import logbook
 monkeypatch.setattr(logbook,'log',lambda category,**f:seen.append((category,f)))
 return seen


async def test_renamed_list_class_is_logged_and_three_in_a_row_make_a_todo(monkeypatch):
 # 11-28 诊断：改一个类名就判成加载卡住。现在同一天同一项连续 3 次失效生成待办，看到它正常后自动关闭。
 seen=_logs(monkeypatch);db=DB();session=NS(manager=NS(db=db))
 calls=[]
 async def read(expr):calls.append(expr);return _result({'chat.row':0})
 day=1764300000.0  # 同一天
 for i in range(2):
  assert (await bs.observe(session,'chat',['chat.row'],read,now=day+i))['drift']==['chat.row']
 assert bs.open_drifts(db,day+2)==[]
 await bs.observe(session,'chat',['chat.row'],read,now=day+3)
 drift=[f for c,f in seen if f.get('type')=='selector_drift']
 assert len(drift)==3 and drift[-1]=={'type':'selector_drift','name':'chat.row','page':'chat','use':'read','count':0,'streak':3}
 assert [d['name'] for d in bs.open_drifts(db,day+3)]==['chat.row'] and len(calls)==3
 async def healthy(expr):return _result({'chat.row':5})
 await bs.observe(session,'chat',['chat.row'],healthy,now=day+4)
 assert bs.open_drifts(db,day+4)==[] and db.get(bs.KIND,'chat.row')['streak']==0


async def test_streak_starts_over_the_next_day(monkeypatch):
 _logs(monkeypatch);db=DB();session=NS(manager=NS(db=db))
 async def read(expr):return _result({'chat.row':0})
 day=1764300000.0
 for i in range(3):await bs.observe(session,'chat',['chat.row'],read,now=day+i)
 assert bs.open_drifts(db,day+10) and not bs.open_drifts(db,day+86400)
 await bs.observe(session,'chat',['chat.row'],read,now=day+86400)
 assert db.get(bs.KIND,'chat.row')['streak']==1 and not bs.open_drifts(db,day+86400)


async def test_send_locator_drift_pauses_as_a_page_level_problem(monkeypatch):
 seen=_logs(monkeypatch);db=DB();session=NS(manager=NS(db=db))
 async def read(expr):return _result({'chat.row':3,'chat.container':0})
 with pytest.raises(SourcingError) as caught:await bs.observe(session,'chat',['chat.row','chat.container'],read,now=1764300000.0)
 assert (caught.value.error_level,caught.value.error_code)==('page','page_changed')
 assert '页面结构可能变了' in str(caught.value) and '未发送' in str(caught.value)
 assert [d['name'] for d in bs.open_drifts(db,1764300000.0)]==['chat.container']  # 发送类一次就出待办
 pause=[f for c,f in seen if f.get('type')=='selector_drift_pause']
 assert pause and pause[0]['actor']=='executor' and pause[0]['reason']=='send_selector_drift'


async def test_unreadable_check_records_nothing_and_never_spends_actions(monkeypatch):
 _logs(monkeypatch);db=DB()
 def forbidden(*a,**k):raise AssertionError('失效检测不能操作页面或占用预算')
 session=NS(manager=NS(db=db),_act=forbidden,spend_page_action=forbidden,click=forbidden,navigate=forbidden)
 async def broken(expr):raise TimeoutError()
 assert await bs.observe(session,'chat',['chat.row'],broken) is None and db.docs=={}
 async def fine(expr):return _result({'chat.row':0})
 await bs.observe(session,'chat',['chat.row'],fine)
 assert db.get(bs.KIND,'chat.row')['streak']==1


async def test_without_a_database_it_still_logs(monkeypatch):
 seen=_logs(monkeypatch)
 async def read(expr):return _result({'jobs.row':0})
 await bs.observe(NS(),'jobs',['jobs.row'],read)
 assert [f['name'] for c,f in seen if f.get('type')=='selector_drift']==['jobs.row']


# ---- 待办 ----

def test_attention_todo_opens_and_closes_with_drift_state(tmp_path):
 from cloakup.attention import AttentionStore,AUTO_CLOSE_ONLY
 from cloakup.storage import Database
 assert 'selector_drift' in AUTO_CLOSE_ONLY
 db=Database(tmp_path)
 import time
 now=time.time()
 for _ in range(3):bs.record(db,'chat.row',False,0,now)
 todos=[t for t in AttentionStore(db).reconcile([],[]) if t['kind']=='selector_drift' and t['status']!='resolved']
 assert len(todos)==1 and todos[0]['title']=='BOSS 页面结构可能变了：沟通列表的会话行'
 assert '已做' in todos[0]['detail'] and '需要' in todos[0]['detail'] and '.geek-item' not in todos[0]['detail'] and todos[0]['manual_close'] is False
 bs.record(db,'chat.row',True,4,now)
 assert [t['status'] for t in AttentionStore(db).reconcile([],[]) if t['kind']=='selector_drift']==['resolved']
 bs.record(db,'chat.editor',False,0,now)
 send=[t for t in AttentionStore(db).reconcile([],[]) if t['kind']=='selector_drift' and t['status']!='resolved']
 assert len(send)==1 and '会话输入框' in send[0]['title'] and '暂停' in send[0]['detail']


# ---- 调用处：只在已确认这一页、又发现不对时检查 ----

def _chat_world(monkeypatch,drift_result,rows=()):
 from cloakup import boss_chat as bc,page_health
 checks=[]
 async def observation(session):return NS(raw={'text':''})
 async def evaluate(session,expr):
  if 'selector_drift' in expr:checks.append(expr);return drift_result
  if expr==bc.ROWS_JS:return list(rows)
  return None
 async def heal(session,kind):return {'healthy':True}
 async def no_sleep(*a):pass
 monkeypatch.setattr(bc,'_observation',observation);monkeypatch.setattr(bc,'evaluate',evaluate)
 monkeypatch.setattr(page_health,'heal',heal);monkeypatch.setattr(bc.asyncio,'sleep',no_sleep)
 return bc,checks


async def test_empty_chat_list_checks_the_list_locators_once(monkeypatch):
 # 11-28 诊断：改一个类名就判成加载卡住——列表为空时一次只读检查，记下是哪个定位失效。
 seen=_logs(monkeypatch);db=DB()
 bc,checks=_chat_world(monkeypatch,_result({'chat.row':0,'chat.filter':1,'chat.container':1},skipped=['chat.row_name','chat.row_job']))
 assert await bc.open_menu(NS(page=NS(url=bc.CHAT_URL),manager=NS(db=db)))==[]
 assert len(checks)==1 and [f['name'] for c,f in seen if f.get('type')=='selector_drift']==['chat.row']
 assert db.get(bs.KIND,'chat.row')['streak']==1


async def test_rows_present_means_no_check(monkeypatch):
 bc,checks=_chat_world(monkeypatch,_result({'chat.row':0}),rows=[{'chat_id':'1-0'}])
 assert await bc.open_menu(NS(page=NS(url=bc.CHAT_URL)))==[{'chat_id':'1-0'}] and checks==[]


async def test_missing_conversation_area_on_the_chat_page_pauses(monkeypatch):
 _logs(monkeypatch)
 bc,_=_chat_world(monkeypatch,_result({'chat.row':0,'chat.filter':1,'chat.container':0}))
 with pytest.raises(SourcingError) as caught:await bc.open_menu(NS(page=NS(url=bc.CHAT_URL),manager=NS(db=DB())))
 assert caught.value.error_level=='page'


async def test_verified_conversation_without_an_editor_checks_the_send_locators(monkeypatch):
 # 会话身份核实了、页面上有“发送”按钮却找不到输入框：发送类定位失效，按页面级问题暂停，不认领、不输入。
 _logs(monkeypatch)
 from cloakup import boss_chat as bc
 checks=[]
 async def evaluate(session,expr):checks.append(expr);return _result({'chat.editor':0})
 monkeypatch.setattr(bc,'evaluate',evaluate)
 with pytest.raises(SourcingError) as caught:await bc.check_send_controls(NS(manager=NS(db=DB())),{'valid':True,'editor_count':0})
 assert caught.value.error_code=='page_changed' and len(checks)==1+bs.CONFIRM_READS  # 每次都缺才暂停
 checks.clear()
 await bc.check_send_controls(NS(),{'valid':True,'editor_count':1})
 await bc.check_send_controls(NS(),{'valid':False,'editor_count':0})
 await bc.check_send_controls(NS(),{'valid':True})
 assert checks==[]
 async def no_label(session,expr):return _result({},skipped=())|{'results':{'chat.editor':{'skipped':'no_label'}}}
 monkeypatch.setattr(bc,'evaluate',no_label)
 await bc.check_send_controls(NS(),{'valid':True,'editor_count':0})  # 没有“发送”按钮（例如这条会话不能发消息）：不判断


async def test_open_conversation_runs_the_send_check_on_the_verified_snapshot(monkeypatch):
 from cloakup import boss_chat as bc
 seen=[]
 async def inner(session,*a,**k):return {'valid':True,'editor_count':0,'chat_id':'1-0'}
 async def check(session,snapshot):seen.append(snapshot['chat_id'])
 monkeypatch.setattr(bc,'_open_conversation',inner);monkeypatch.setattr(bc,'check_send_controls',check)
 assert (await bc.open_conversation(NS(),'1-0','甲','岗位'))['chat_id']=='1-0' and seen==['1-0']


async def test_empty_recommend_cards_check_the_card_locators(monkeypatch):
 seen=_logs(monkeypatch)
 from cloakup import boss_recommend as br
 checks=[]
 async def frame_value(session,fragment,expr):
  if 'selector_drift' in expr:checks.append(fragment);return _result({'recommend.card':0,'recommend.card_name':3,'recommend.card_button':3})
  return []
 async def no_sleep(*a):pass
 monkeypatch.setattr(br,'_frame_value',frame_value);monkeypatch.setattr(br.asyncio,'sleep',no_sleep)
 with pytest.raises(SourcingError):await br.read_cards(NS())
 assert checks==[br.RECOMMEND_FRAME] and [f['name'] for c,f in seen if f.get('type')=='selector_drift']==['recommend.card']


async def test_empty_job_dropdown_checks_the_option_locator(monkeypatch):
 seen=_logs(monkeypatch)
 from cloakup import boss_jobs as bj,page_health
 async def heal(session,kind):return {'healthy':True}
 async def click(session,frame,css):pass
 async def frame_value(session,fragment,expr):
  if 'selector_drift' in expr:return _result({'recommend.job_option':0})
  return []
 async def no_sleep(*a):pass
 monkeypatch.setattr(page_health,'heal',heal);monkeypatch.setattr(bj,'_frame_click',click);monkeypatch.setattr(bj,'_frame_value',frame_value);monkeypatch.setattr(bj.asyncio,'sleep',no_sleep)
 async def navigate(url):pass
 session=NS(navigate=navigate,page=NS(frames=[NS(url='https://www.zhipin.com'+bj.RECOMMEND_FRAME+'?jobid=x')]))
 assert await bj.read_recommend_options(session)==[]
 assert [f['name'] for c,f in seen if f.get('type')=='selector_drift']==['recommend.job_option']


async def test_empty_job_list_checks_the_row_locator(monkeypatch):
 seen=_logs(monkeypatch)
 from cloakup import boss_jobs as bj
 async def read_frame(session,frame,expr):
  if 'selector_drift' in expr:return _result({'jobs.row':0})
  if expr==bj.TEXT_LEN:return 500
  return {'total':0,'paged':False,'rows':[]}
 async def guard(session):pass
 async def navigate(url):pass
 async def no_sleep(*a):pass
 monkeypatch.setattr(bj,'_read_frame',read_frame);monkeypatch.setattr(bj,'_guard',guard);monkeypatch.setattr(bj.asyncio,'sleep',no_sleep)
 session=NS(navigate=navigate,page=NS(frames=[NS(url='https://www.zhipin.com'+bj.JOB_FRAME)]))
 assert (await bj.read_job_rows(session))['rows']==[]
 assert [f['name'] for c,f in seen if f.get('type')=='selector_drift']==['jobs.row']


async def test_rows_read_normally_close_the_list_todo(monkeypatch):
 # 待办在“再次看到它正常”时自动关闭：列表读到行就说明会话行定位正常，不必再读一次页面。
 _logs(monkeypatch);db=DB()
 for _ in range(3):bs.record(db,'chat.row',False,0)
 assert bs.open_drifts(db)
 bc,checks=_chat_world(monkeypatch,_result({'chat.row':0}),rows=[{'chat_id':'1-0'}])
 await bc.open_menu(NS(page=NS(url=bc.CHAT_URL),manager=NS(db=db)))
 assert checks==[] and not bs.open_drifts(db)
 bs.record(db,'chat.editor',False,0)
 await bc.check_send_controls(NS(manager=NS(db=db)),{'valid':True,'editor_count':1})
 assert not bs.open_drifts(db)


def test_drift_script_counts_on_a_fake_page():
 # 在极简假页面上跑一次真实脚本：地址+标志文字确认页面；data-id 不符合的不算；父项没有时跳过；没有“发送”按钮时不判断输入框。
 node=shutil.which('node')
 if not node:pytest.skip('node 不可用')
 expr=bs.expression('chat',['chat.row','chat.row_name','chat.editor','chat.container'])
 fake='''
 const el=(text,attrs={},kids=[])=>({innerText:text,textContent:text,children:kids,getBoundingClientRect:()=>({width:10,height:10}),getAttribute:k=>attrs[k]??null,contains(n){return n===this||kids.includes(n)}});
 const nav=[el('消息'),el('推荐牛人')];const row=el('甲 岗位',{'data-id':'abc'});
 const map={'input[type="password"]':[],'a,li,div,span,button':nav,'.geek-item[data-id]:not(.group-item)':[row],'[data-id]':[row],'.geek-name':[],'[contenteditable="true"],textarea':[],'#container':[el('x')]};
 global.document={body:{innerText:'x'.repeat(300)},querySelectorAll:s=>{if(!(s in map))throw new Error('bad '+s);return map[s]}};
 global.location={pathname:'/web/chat/index'};
 const out=(EXPR);
 console.log(JSON.stringify(out));
 '''.replace('EXPR',expr).replace("'[data-id]':","'"+bs.CHAT_ROW_EVIDENCE.replace("'","\\'")+"':")
 run=subprocess.run([node,'-e',fake],capture_output=True,text=True,timeout=20)
 assert run.returncode==0,run.stderr
 out=json.loads(run.stdout)
 assert out['confirmed'] is True
 # Task 3 起：列表里有非空 data-id（这里是 abc，写法变了）就判断，会话行本身仍严格要求 数字-数字：判失效，不再当成空列表。
 assert out['results']=={'chat.row':{'count':0},'chat.row_name':{'skipped':'no_parent'},'chat.editor':{'skipped':'no_label'},'chat.container':{'count':1}}
 renamed=fake.replace("'.geek-item[data-id]:not(.group-item)':[row],'"+bs.CHAT_ROW_EVIDENCE.replace("'","\\'")+"':[row]","'.geek-item[data-id]:not(.group-item)':[],'"+bs.CHAT_ROW_EVIDENCE.replace("'","\\'")+"':[el('甲',{'data-id':'12-0'})]")
 out=json.loads(subprocess.run([node,'-e',renamed],capture_output=True,text=True,timeout=20).stdout)
 assert out['results']['chat.row']=={'count':0}  # 会话 data-id 还在、类名改了：判失效
 wrong=subprocess.run([node,'-e',fake.replace("pathname:'/web/chat/index'","pathname:'/web/user/'")],capture_output=True,text=True,timeout=20)
 assert json.loads(wrong.stdout)['confirmed'] is False
 ok=fake.replace("const row=el('甲 岗位',{'data-id':'abc'});","const name=el('甲');const row=el('甲 岗位',{'data-id':'12-0'},[name]);").replace("'.geek-name':[]","'.geek-name':[name]").replace("nav=[el('消息'),el('推荐牛人')]","nav=[el('消息'),el('推荐牛人'),el('发送')]")
 good=json.loads(subprocess.run([node,'-e',ok],capture_output=True,text=True,timeout=20).stdout)
 assert good['results']=={'chat.row':{'count':1},'chat.row_name':{'count':1},'chat.editor':{'count':0},'chat.container':{'count':1}}


# ---- 修正第 1 轮（11-28 审阅）----

def test_guards_of_sending_and_receipts_are_never_replaced():
 # 管理员裁定：守着发送前核验或回执的定位不进入第四批 Task 3 的自动替换；发送类一律不替换。
 for name in ('chat.row','chat.row_name','chat.row_job','chat.row_any','chat.message','chat.message_out','chat.message_in','chat.message_system',
              'chat.body_text_content','chat.body_message_text','chat.body_message_content','chat.body_text','recommend.geek_owner','resume.dialog'):
  assert bs.REGISTRY[name].get('never_replace') and not bs.replaceable(name),name
 for name,entry in bs.REGISTRY.items():
  if entry['use']=='send':assert not bs.replaceable(name),name
 assert bs.replaceable('recommend.card') and bs.replaceable('jobs.row')
 # 11-28 四批终审：筛选栏是 reset_filter 点击“全部”的根，属于点击目标，与岗位下拉标签同样不替换
 assert not bs.replaceable('chat.filter') and bs.REGISTRY['chat.filter'].get('never_replace')


def test_snapshot_message_locator_is_derived_from_the_message_entry():
 assert 'chat.message_snapshot' not in bs.REGISTRY
 assert bs.selector('chat.message_snapshot')=='.message-item, .item-message'
 assert bs.selector('chat.message_snapshot').replace(' ','')==bs.selector('chat.message')


async def test_editor_that_appears_on_the_second_read_does_not_pause(monkeypatch):
 # 11-28 审阅：刚核实身份时输入框可能还没画出来；一次读不到就暂停会让只读复核也停掉整单。
 _logs(monkeypatch);db=DB();sleeps=[]
 async def sleep(s):sleeps.append(s)
 monkeypatch.setattr(bs.asyncio,'sleep',sleep)
 reads=iter([_result({'chat.editor':0}),_result({'chat.editor':1})])
 async def read(expr):return next(reads)
 out=await bs.observe(NS(manager=NS(db=db)),'chat',['chat.editor'],read)
 assert out['drift']==[] and len(sleeps)==1 and 0<sleeps[0]<=bs.CONFIRM_WAIT*1.8
 assert not bs.open_drifts(db)


async def test_editor_missing_on_every_read_pauses(monkeypatch):
 _logs(monkeypatch);db=DB();calls=[]
 async def sleep(s):pass
 monkeypatch.setattr(bs.asyncio,'sleep',sleep)
 async def read(expr):calls.append(expr);return _result({'chat.editor':0})
 with pytest.raises(SourcingError):await bs.observe(NS(manager=NS(db=db)),'chat',['chat.editor'],read)
 assert len(calls)==1+bs.CONFIRM_READS and db.get(bs.KIND,'chat.editor')['streak']==1


async def test_unconfirmed_recheck_neither_pauses_nor_counts(monkeypatch):
 _logs(monkeypatch);db=DB()
 async def sleep(s):pass
 monkeypatch.setattr(bs.asyncio,'sleep',sleep)
 reads=iter([_result({'chat.row':0,'chat.container':0}),_result({},confirmed=False),_result({},confirmed=False)])
 async def read(expr):return next(reads)
 out=await bs.observe(NS(manager=NS(db=db)),'chat',['chat.row','chat.container'],read)
 assert out['drift']==['chat.row'] and (bs.KIND,'chat.container') not in db.docs


async def test_container_drift_in_the_empty_list_path_is_confirmed_before_pausing(monkeypatch):
 _logs(monkeypatch)
 bc,checks=_chat_world(monkeypatch,None)
 results=iter([_result({'chat.row':0,'chat.filter':1,'chat.container':0}),_result({'chat.container':1})])
 async def evaluate(session,expr):
  if 'selector_drift' in expr:checks.append(expr);return next(results)
  return [] if expr==bc.ROWS_JS else None
 monkeypatch.setattr(bc,'evaluate',evaluate)
 assert await bc.open_menu(NS(page=NS(url=bc.CHAT_URL),manager=NS(db=DB())))==[] and len(checks)==2


async def test_genuinely_empty_list_is_not_drift(monkeypatch):
 # 账号确实没有会话（或该岗位没有推荐）：页面上没有任何会话 data-id／候选人 geekid，不算定位失效。
 seen=_logs(monkeypatch)
 async def read(expr):return {'confirmed':True,'results':{'chat.row':{'skipped':'empty'},'recommend.card':{'skipped':'empty'}}}
 assert (await bs.observe(NS(),'chat',['chat.row'],read))['drift']==[]
 assert (await bs.observe(NS(),'recommend',['recommend.card'],read))['drift']==[]
 assert not [f for c,f in seen if f.get('type')=='selector_drift']
 assert bs.REGISTRY['chat.row']['invariants']['evidence']==(bs.CHAT_ROW_EVIDENCE,'data-id',r'\S')
 assert bs.REGISTRY['recommend.card']['invariants']['evidence'][0]=='[data-geekid]'


# ---- 第四批 Task 3：读取类定位的候选替换（11-28 管理员同意：连续 3 轮只读校验通过才自动换用）----

@pytest.fixture
def clean_overrides():
 saved=dict(bs.OVERRIDES)
 yield
 bs.OVERRIDES.clear();bs.OVERRIDES.update(saved);bs.rebind()


class Proposer:
 """假模型：只记下送了什么，按顺序回写法；不调用真实模型。"""
 def __init__(self,*answers):
  self.client=NS(raw=NS(base_url='https://ark.cn-beijing.volces.com/api/v3'));self.answers=list(answers);self.calls=[]
 async def json(self,*,system,content,schema,effort='low',structured=True):
  self.calls.append(json.loads(content));return {'selector':self.answers.pop(0) if len(self.answers)>1 else self.answers[0]}


SKELETON={'t':'body','n':1,'k':[{'t':'ul','c':['job-list-v3'],'n':2,'k':[{'t':'li','c':['job-card'],'d':['data-jid'],'n':1,'k':[{'t':'span','c':['job-title'],'n':0}]}]}]}


def _trial(count,total=None,kids=None,confirmed=True,root=False,skipped=None):
 seen={'skipped':skipped} if skipped else {'count':count,'total':count if total is None else total,'root':root,'kids':kids or {}}
 return {'confirmed':confirmed,'results':{'jobs.row':seen}}


def _jobs_page(trials,drift=0):
 """职位管理页：原写法 jobs.row 一直失效（drift 次数），骨架读取回 SKELETON，候选写法按 trials 顺序回校验结果。"""
 seen={'skeleton':0,'trial':[],'drift':0}
 trials=list(trials)
 async def read(expr):
  if 'selector_skeleton' in expr:seen['skeleton']+=1;return SKELETON
  spec=json.loads(expr.rsplit(')(',1)[1][:-1])
  if spec['items'][0].get('trial'):seen['trial'].append(spec['items'][0]['selector']);return trials.pop(0)
  seen['drift']+=1;return _result({'jobs.row':drift})
 return read,seen


async def _three_failures(db,read,day,llm=None):
 session=NS(manager=NS(db=db))
 for i in range(3):out=await bs.observe(session,'jobs',['jobs.row'],read,now=day+i,llm=llm)
 return out


async def test_read_locator_drift_asks_for_a_replacement_from_the_structure_skeleton(monkeypatch,clean_overrides):
 # 11-28 职位管理页：jobs.row 当天连续 3 次一行都找不到（BOSS 改了类名）→ 只把结构骨架、旧写法和不变量送给模型，请它提一个写法。
 seen=_logs(monkeypatch);db=DB();day=1764300000.0
 llm=Proposer('ul.job-list-v3 > li.job-card')
 read,page=_jobs_page([_trial(4,kids={'jobs.row_title':4})])
 out=await _three_failures(db,read,day,llm)
 assert len(llm.calls)==1 and page['skeleton']==1 and page['trial']==['ul.job-list-v3 > li.job-card']
 sent=llm.calls[0]
 assert set(sent)=={'page','locator','skeleton'} and sent['skeleton']==SKELETON and sent['page']=='jobs'
 assert sent['locator']=={'name':'jobs.row','purpose':'职位管理列表行','old':'ul.job-list-content > li.job-item-container','invariants':{'min':1,'children':['.job-name']}}
 assert out['replacement']=={'jobs.row':'passed'}
 doc=db.get(bs.CANDIDATE_KIND,'jobs.row')
 assert doc['candidate']=='ul.job-list-v3 > li.job-card' and doc['passes']==1 and doc['proposals']==1
 assert bs.selector('jobs.row')=='ul.job-list-content > li.job-item-container'  # 观察期内不换用
 assert [f['step'] for c,f in seen if f.get('type')=='selector_candidate']==['proposed','round_passed']


async def test_first_two_failures_do_not_call_the_model(monkeypatch,clean_overrides):
 _logs(monkeypatch);db=DB();llm=Proposer('.x')
 read,page=_jobs_page([])
 session=NS(manager=NS(db=db))
 for i in range(2):await bs.observe(session,'jobs',['jobs.row'],read,now=1764300000.0+i,llm=llm)
 assert llm.calls==[] and page['skeleton']==0


async def test_three_passing_rounds_adopt_with_record_and_notice(monkeypatch,clean_overrides):
 # 连续 3 轮（不同执行轮次）只读校验都通过：正式启用、留记录、日志；页面脚本按新写法重新生成；原“结构可能变了”待办关闭。
 seen=_logs(monkeypatch);db=DB();day=1764300000.0
 from cloakup import boss_jobs
 before=boss_jobs.ROWS_JS
 llm=Proposer('ul.job-list-v3 > li.job-card')
 read,page=_jobs_page([_trial(4,kids={'jobs.row_title':4})]*3)
 await _three_failures(db,read,day,llm)
 session=NS(manager=NS(db=db))
 # 同一时刻（间隔不足 ROUND_GAP）再看不算一轮
 assert (await bs.observe(session,'jobs',['jobs.row'],read,now=day+3,llm=llm))['replacement']=={'jobs.row':'skipped'}
 assert (await bs.observe(session,'jobs',['jobs.row'],read,now=day+2+bs.ROUND_GAP,llm=llm))['replacement']=={'jobs.row':'passed'}
 assert bs.selector('jobs.row')=='ul.job-list-content > li.job-item-container' and bs.open_drifts(db,day+2+bs.ROUND_GAP)
 assert (await bs.observe(session,'jobs',['jobs.row'],read,now=day+2+2*bs.ROUND_GAP,llm=llm))['replacement']=={'jobs.row':'adopted'}
 assert len(llm.calls)==1 and len(page['trial'])==3
 assert bs.selector('jobs.row')=='ul.job-list-v3 > li.job-card' and bs.overrides()=={'jobs.row':'ul.job-list-v3 > li.job-card'}
 record=db.get(bs.OVERRIDE_KIND,'jobs.row')
 assert record['old']=='ul.job-list-content > li.job-item-container' and record['new']=='ul.job-list-v3 > li.job-card' and record['original']==record['old'] and record['at']==day+2+2*bs.ROUND_GAP and record['rounds']==3
 assert "querySelectorAll('ul.job-list-v3 > li.job-card')" in boss_jobs.ROWS_JS and boss_jobs.ROWS_JS==before.replace('ul.job-list-content > li.job-item-container','ul.job-list-v3 > li.job-card')
 assert not bs.open_drifts(db,day+2+2*bs.ROUND_GAP) and db.get(bs.KIND,'jobs.row')['streak']==0
 adopted=[f for c,f in seen if f.get('type')=='selector_override' and f.get('step')=='adopted']
 assert adopted and adopted[0]['actor']=='executor' and adopted[0]['reason']=='validated_rounds' and adopted[0]['new']=='ul.job-list-v3 > li.job-card'
 # 换用后检测按新写法读
 spec=json.loads(bs.expression('jobs',['jobs.row']).rsplit(')(',1)[1][:-1])
 assert spec['items'][0]['selector']=='ul.job-list-v3 > li.job-card'


@pytest.mark.parametrize('bad,why',[(_trial(0),'too_few'),(_trial(-1),'invalid_selector'),(_trial(3,total=5),'key_mismatch'),(_trial(3,root=True),'too_broad'),
                                    (_trial(250),'too_broad'),(_trial(3,kids={'jobs.row_title':0}),'children_missing')])
async def test_any_failing_round_discards_the_candidate(monkeypatch,clean_overrides,bad,why):
 seen=_logs(monkeypatch);db=DB();day=1764300000.0
 llm=Proposer('ul.job-list-v3 > li.job-card')
 read,page=_jobs_page([_trial(4,kids={'jobs.row_title':4}),bad])
 await _three_failures(db,read,day,llm)
 out=await bs.observe(NS(manager=NS(db=db)),'jobs',['jobs.row'],read,now=day+2+bs.ROUND_GAP,llm=llm)
 assert out['replacement']=={'jobs.row':'discarded'}
 doc=db.get(bs.CANDIDATE_KIND,'jobs.row')
 assert doc['candidate'] is None and doc['passes']==0 and doc['dropped_why']==why
 assert bs.overrides()=={} and (bs.OVERRIDE_KIND,'jobs.row') not in db.docs
 assert [f['why'] for c,f in seen if f.get('step')=='discarded']==[why]


async def test_unconfirmed_or_empty_rounds_neither_count_nor_discard(monkeypatch,clean_overrides):
 _logs(monkeypatch);db=DB();day=1764300000.0
 llm=Proposer('ul.job-list-v3 > li.job-card')
 read,page=_jobs_page([_trial(4,kids={'jobs.row_title':4}),_trial(0,confirmed=False),_trial(0,skipped='empty')])
 await _three_failures(db,read,day,llm)
 for k in (1,2):await bs.observe(NS(manager=NS(db=db)),'jobs',['jobs.row'],read,now=day+2+k*bs.ROUND_GAP,llm=llm)
 doc=db.get(bs.CANDIDATE_KIND,'jobs.row')
 assert doc['candidate']=='ul.job-list-v3 > li.job-card' and doc['passes']==1


async def test_at_most_two_proposals_per_locator_per_day(monkeypatch,clean_overrides):
 _logs(monkeypatch);db=DB();day=1764300000.0
 llm=Proposer('ul.job-list-v3 > li.job-card')
 read,page=_jobs_page([_trial(0)]*10)
 session=NS(manager=NS(db=db))
 for i in range(8):await bs.observe(session,'jobs',['jobs.row'],read,now=day+i*bs.ROUND_GAP,llm=llm)
 assert len(llm.calls)==bs.DAILY_PROPOSALS==2 and db.get(bs.CANDIDATE_KIND,'jobs.row')['proposals']==2
 for i in range(3):await bs.observe(session,'jobs',['jobs.row'],read,now=day+86400+i,llm=llm)  # 第二天重新计数
 assert len(llm.calls)==3


async def test_original_healthy_again_drops_the_candidate(monkeypatch,clean_overrides):
 _logs(monkeypatch);db=DB();day=1764300000.0
 read,page=_jobs_page([_trial(4,kids={'jobs.row_title':4})])
 await _three_failures(db,read,day,Proposer('ul.job-list-v3 > li.job-card'))
 assert db.get(bs.CANDIDATE_KIND,'jobs.row')['candidate']
 bs.mark_healthy(NS(manager=NS(db=db)),('jobs.row',),now=day+5)
 assert db.get(bs.CANDIDATE_KIND,'jobs.row')['candidate'] is None and db.get(bs.CANDIDATE_KIND,'jobs.row')['dropped_why']=='original_healthy'


async def test_send_and_guard_locators_never_enter_replacement(monkeypatch,clean_overrides):
 # 发送类（输入框、会话区、确认弹窗按钮）和守发送前核验或回执的读取类（会话行身份、推荐卡片称呼、打招呼按钮）永不替换。
 _logs(monkeypatch);db=DB()
 names=set(bs.candidates())
 assert names=={'recommend.job_option','recommend.card','jobs.row','jobs.row_title'}  # 修正轮 1：岗位下拉标签是点击目标，不替换；11-28 四批终审：筛选栏（点“全部”的根）同样不替换
 for name in names:assert bs.REGISTRY[name]['use']=='read' and not bs.REGISTRY[name].get('never_replace')
 for name in ('chat.editor','chat.container','chat.row','chat.row_name','recommend.card_name','recommend.card_button','recommend.job_switch','areas.candidate','nav.dialogs'):assert name not in names
 llm=Proposer('.anything')
 async def sleep(s):pass
 monkeypatch.setattr(bs.asyncio,'sleep',sleep)
 async def read(expr):return _result({'chat.row':0,'chat.container':0})
 for i in range(3):
  with pytest.raises(SourcingError):await bs.observe(NS(manager=NS(db=db)),'chat',['chat.row','chat.container'],read,now=1764300000.0+i,llm=llm)
 async def read_row(expr):return _result({'chat.row':0})
 for i in range(3):await bs.observe(NS(manager=NS(db=db)),'chat',['chat.row'],read_row,now=1764300000.0+10+i,llm=llm)
 assert llm.calls==[] and not db.list(bs.CANDIDATE_KIND)
 from cloakup import page_advisor as pa
 assert await pa.propose_selector(NS(),read,'chat','chat.editor',llm=llm) is None and llm.calls==[]


def test_model_selector_is_checked_before_any_page_read():
 for bad in ("li:has-text('张三')",'text=消息','//div[@class]','xpath=//li','javascript:alert(1)',"a'),alert(1),('",'div','li','x'*201,'.a\n.b','.a{color:red}','.a;b','.a[b','@@chat.row@@','.a:contains(x)',
             'ul.job-list-content > li.job-item-container',None,7,''):
  assert bs.safe_css(bad,'jobs.row') is None,bad
 for good in ('ul.job-list-v3 > li.job-card','[data-jid]','.job-card:not(.disabled)','div.list li[data-x="1"]','#jobs .row'):
  assert bs.safe_css(good,'jobs.row')==good


async def test_overrides_survive_a_restart(clean_overrides):
 # 替换记录存在数据库里：进程启动时读回、页面脚本按新写法重新生成；删除记录再重启即恢复原写法。代码里原写法改过（维护者已更新）或写法不合格的记录不用。
 from cloakup import boss_jobs,boss_recommend
 original=boss_jobs.ROWS_JS
 db=DB()
 db.put(bs.OVERRIDE_KIND,'jobs.row',{'id':'jobs.row','name':'jobs.row','original':'ul.job-list-content > li.job-item-container','old':'ul.job-list-content > li.job-item-container','new':'ul.job-list-v3 > li.job-card','at':1})
 db.put(bs.OVERRIDE_KIND,'recommend.job_switch',{'id':'recommend.job_switch','name':'recommend.job_switch','original':'.job-selecter-wrap .ui-dropmenu-label','new':'.job-switch-v2 .label','at':1})
 db.put(bs.OVERRIDE_KIND,'chat.editor',{'id':'chat.editor','name':'chat.editor','original':bs.REGISTRY['chat.editor']['selector'],'new':'.evil','at':1})
 db.put(bs.OVERRIDE_KIND,'jobs.row_title',{'id':'jobs.row_title','name':'jobs.row_title','original':'.old-title','new':'.job-title','at':1})
 db.put(bs.OVERRIDE_KIND,'recommend.card',{'id':'recommend.card','name':'recommend.card','original':bs.REGISTRY['recommend.card']['selector'],'new':"x'),alert(1)//",'at':1})
 db.put(bs.OVERRIDE_KIND,'recommend.job_option',{'id':'recommend.job_option','name':'recommend.job_option','original':'.job-selecter-wrap li.job-item','new':'.job-menu li.job-option','at':1})
 assert bs.load_overrides(db)=={'jobs.row':'ul.job-list-v3 > li.job-card','recommend.job_option':'.job-menu li.job-option'}  # 岗位下拉标签（点击目标）的旧记录不用
 assert 'ul.job-list-v3 > li.job-card' in boss_jobs.ROWS_JS and "querySelectorAll('.job-menu li.job-option')" in boss_jobs.OPTIONS_JS
 assert boss_recommend.SWITCH_LABEL=='.job-selecter-wrap .ui-dropmenu-label' and bs.job_option_for('abcDEF12~')=='.job-menu li.job-option[value="abcDEF12~"]'
 assert bs.selector('chat.editor')==bs.REGISTRY['chat.editor']['selector']
 db.docs={k:v for k,v in db.docs.items() if k[0]!=bs.OVERRIDE_KIND}
 assert bs.load_overrides(db)=={} and boss_jobs.ROWS_JS==original


def test_workbench_loads_overrides_at_start():
 source=(ROOT/'workbench.py').read_text()
 i=source.index('self.db = Database(self.root)')
 assert source.index('load_overrides(self.db)',i)<source.index('self.cases = CaseStore',i)


def test_trial_script_counts_keys_and_children_on_a_fake_page():
 # 只读校验在真实脚本上跑一次：命中个数、带标识的个数、子项能不能在候选元素里找到；页面没确认时不判断。
 node=shutil.which('node')
 if not node:pytest.skip('node 不可用')
 expr=bs.trial_expression('recommend','recommend.card','.geek-card[data-geekid]')
 for word in ('click(','scrollTop=','scrollIntoView','dispatchEvent','focus(','.value=','innerHTML='):assert word not in expr
 fake='''
 const el=(text,attrs={},kids=[])=>({innerText:text,textContent:text,children:kids,getBoundingClientRect:()=>({width:10,height:10}),getAttribute:k=>attrs[k]??null,contains(n){return n===this||kids.includes(n)}});
 const name=el('甲'),btn=el('打招呼');const card=el('甲',{'data-geekid':'g1'},[name,btn]);const bare=el('乙',{});
 const map={'input[type="password"]':[],'a,li,div,span,button':[el('推荐')],'[data-geekid]':[card],'.geek-card[data-geekid]':CARDS,'.candidate-card-wrap':[],'.name':[name],'.button-list button':[btn]};
 global.document={body:{innerText:'x'.repeat(300)},documentElement:{},querySelectorAll:s=>{if(!(s in map))throw new Error('bad '+s);return map[s]}};
 global.location={pathname:'/web/frame/recommend/'};
 console.log(JSON.stringify((EXPR)));
 '''.replace('EXPR',expr)
 def run(cards):
  out=subprocess.run([node,'-e',fake.replace('CARDS',cards)],capture_output=True,text=True,timeout=20)
  assert out.returncode==0,out.stderr
  return json.loads(out.stdout)
 good=run('[card]')
 assert {k:good['results']['recommend.card'][k] for k in ('count','total','root','keys')}=={'count':1,'total':1,'root':False,'keys':['g1']}
 # recommend.card 的属性不变量 data-geekid：命中的元素里有不带标识的，算标识对不上（卡片外框、称呼与按钮的检查见修正轮 1 的测试）
 assert bs.trial_verdict('recommend.card',run('[card,bare]'))==(False,'key_mismatch')
 jobs=bs.trial_expression('jobs','jobs.row','li.job-card')
 spec=json.loads(jobs.rsplit(')(',1)[1][:-1])
 assert spec['items'][0]['kids']==[{'name':'jobs.row_title','selector':'.job-name','attr':None,'scope':'self'}] and spec['items'][0]['trial'] is True


def test_chat_row_evidence_detects_a_changed_data_id_format():
 # Task 1 审阅遗留：会话 data-id 的写法变了（不再是 数字-数字），旧证据判成“空列表”就把失效藏起来了；现在列表里有任何非空 data-id 就判断，行本身仍严格。
 node=shutil.which('node')
 inv=bs.REGISTRY['chat.row']['invariants']
 assert inv['attr']==('data-id',r'^[1-9]\d*-\d+$') and inv['evidence']==(bs.CHAT_ROW_EVIDENCE,'data-id',r'\S')
 if not node:pytest.skip('node 不可用')
 expr=bs.expression('chat',['chat.row'])
 fake='''
 const el=(text,attrs={},kids=[])=>({innerText:text,textContent:text,children:kids,getBoundingClientRect:()=>({width:10,height:10}),getAttribute:k=>attrs[k]??null,contains(n){return n===this||kids.includes(n)}});
 const row=el('甲',{'data-id':'u_ab12'});
 const map={'input[type="password"]':[],'a,li,div,span,button':[el('消息'),el('推荐牛人')],'.geek-item[data-id]:not(.group-item)':[row],'EVIDENCE':LISTED};
 global.document={body:{innerText:'x'.repeat(300)},querySelectorAll:s=>{if(!(s in map))throw new Error('bad '+s);return map[s]}};
 global.location={pathname:'/web/chat/index'};
 console.log(JSON.stringify((EXPR)));
 '''.replace('EXPR',expr).replace('EVIDENCE',bs.CHAT_ROW_EVIDENCE.replace("'","\\'"))
 changed=json.loads(subprocess.run([node,'-e',fake.replace('LISTED','[row]')],capture_output=True,text=True,timeout=20).stdout)
 assert changed['results']['chat.row']=={'count':0} and bs.judge(['chat.row'],changed)==[('chat.row',False,0)]
 empty=json.loads(subprocess.run([node,'-e',fake.replace('LISTED','[]')],capture_output=True,text=True,timeout=20).stdout)
 assert empty['results']['chat.row']=={'skipped':'empty'}  # 账号确实没有会话：不算失效


def test_adoption_notice_todo_is_manually_closable_and_closes_when_reverted(tmp_path,clean_overrides):
 from cloakup.attention import AttentionStore,AUTO_CLOSE_ONLY
 from cloakup.storage import Database
 assert 'selector_override' not in AUTO_CLOSE_ONLY
 db=Database(tmp_path)
 db.put(bs.OVERRIDE_KIND,'jobs.row',{'id':'jobs.row','name':'jobs.row','page':'jobs','label':'职位管理列表行','original':'ul.job-list-content > li.job-item-container',
                                    'old':'ul.job-list-content > li.job-item-container','new':'ul.job-list-v3 > li.job-card','at':1764300000.0,'rounds':3})
 bs.load_overrides(db)
 [todo]=[t for t in AttentionStore(db).reconcile([],[]) if t['kind']=='selector_override']
 assert todo['title']=='BOSS 页面定位已自动更新：职位管理列表行' and todo['manual_close'] is True and todo['status']=='pending'
 detail=todo['detail']
 assert 'ul.job-list-content > li.job-item-container → 新写法 ul.job-list-v3 > li.job-card' in detail
 assert '已做' in detail and '需要' in detail and '/api/selector-overrides/jobs.row/revert' in detail and '恢复原写法' in detail
 # 修正轮 1（控制方裁定）：替换不进发布签名，任务照常运行，不要求重新验收发布；撤销不用改数据库
 assert '验收' not in detail and '发布' not in detail and 'SQL' not in detail and '数据库' not in detail and '照常' in detail
 # 管理员看过后手动关闭，对账不会再打开
 AttentionStore(db).update(todo['id'],{'status':'resolved','note':'已对照页面确认'})
 assert [t['status'] for t in AttentionStore(db).reconcile([],[]) if t['kind']=='selector_override']==['resolved']
 # 撤销：revert 删除替换记录后提示随之关闭
 assert bs.revert(db,'jobs.row')['reverted'] is True and not bs.adopted(db)
 assert [t['status'] for t in AttentionStore(db).reconcile([],[]) if t['kind']=='selector_override']==['resolved']


def test_drift_todo_for_a_replaceable_locator_mentions_the_automatic_replacement(tmp_path):
 from cloakup.attention import AttentionStore
 from cloakup.storage import Database
 import time
 db=Database(tmp_path);now=time.time()
 for _ in range(3):bs.record(db,'jobs.row',False,0,now);bs.record(db,'chat.row',False,0,now)
 todos={t['title']:t['detail'] for t in AttentionStore(db).reconcile([],[]) if t['kind']=='selector_drift'}
 assert '连续 3 轮' in todos['BOSS 页面结构可能变了：职位管理列表行'] and '连续 3 轮' not in todos['BOSS 页面结构可能变了：沟通列表的会话行']


def test_every_page_script_using_a_replaceable_locator_follows_the_override(clean_overrides):
 # 换用后不能有页面脚本还拿着旧写法（例如在 inject 外面拼接的脚本）：所有已加载模块里的字符串都按新写法重新生成。
 import importlib,sys
 for module in ('boss_chat','boss_recommend','boss_jobs','boss_contact','page_health','page_advisor','access','greeting_policy','workbench','resume_archive','resume_capture','boss_resume','boss_requests','boss_contact_consent'):
  importlib.import_module('cloakup.'+module)
 names=[n for n in bs.candidates() if n!='jobs.row_title']  # .job-name 太短，别的登记项（招呼语岗位名）也含它
 bs.OVERRIDES.update({n:'.override-'+n.replace('.','-') for n in names});bs.rebind()
 for module_name,module in list(sys.modules.items()):
  if not module_name.startswith('cloakup') or module is None:continue
  for attr,value in vars(module).items():
   if not isinstance(value,str) or attr.startswith('__'):continue
   for n in names:assert bs.REGISTRY[n]['selector'] not in value,(module_name,attr,n)



# ---- 修正轮 1（11-28 审阅）----

def _card_page(cards_js,wraps='[wrap]',names='[name]',buttons='[button]'):
 node=shutil.which('node')
 if not node:pytest.skip('node 不可用')
 expr=bs.trial_expression('recommend','recommend.card','.geek-card[data-geekid]')
 fake='''
 const el=(text,attrs={},kids=[])=>{const e={innerText:text,textContent:text,children:kids,getBoundingClientRect:()=>({width:10,height:10}),getAttribute:k=>attrs[k]??null,contains(n){return n===e||kids.some(k=>k.contains(n))}};return e};
 const name=el('甲',{}),button=el('打招呼'),card=el('甲',{'data-geekid':'g1'},[name]),wrap=el('',{},[card,button]);
 const stray=el('乙',{'data-geekid':'g9'}),strayWrap=el('',{},[stray]);
 const map={'input[type="password"]':[],'a,li,div,span,button':[el('推荐')],'[data-geekid]':[card,stray],'.geek-card[data-geekid]':CARDS,'.candidate-card-wrap':WRAPS,'.name':NAMES,'.button-list button':BUTTONS};
 global.document={body:{innerText:'x'.repeat(300)},documentElement:{},querySelectorAll:s=>{if(!(s in map))throw new Error('bad '+s);return map[s]}};
 global.location={pathname:'/web/frame/recommend/'};
 console.log(JSON.stringify((EXPR)));
 '''.replace('EXPR',expr).replace('CARDS',cards_js).replace('WRAPS',wraps).replace('NAMES',names).replace('BUTTONS',buttons)
 out=subprocess.run([node,'-e',fake],capture_output=True,text=True,timeout=20)
 assert out.returncode==0,out.stderr
 return json.loads(out.stdout)


def test_card_candidate_must_sit_in_a_card_wrap_with_name_and_button():
 # 修正轮 1：推荐卡片候选写法要满足 CARDS_JS 读卡片的方式——卡片在卡片外框里、卡片里有称呼、外框里有打招呼按钮。
 good=_card_page('[card]')
 assert bs.trial_verdict('recommend.card',good)==(True,'ok') and good['results']['recommend.card']['keys']==['g1']
 # 一个稳定的“错列表”：都带 data-geekid，却不在卡片外框里、没有称呼和按钮
 assert bs.trial_verdict('recommend.card',_card_page('[stray]',wraps='[wrap,strayWrap]'))==(False,'children_missing')
 assert bs.trial_verdict('recommend.card',_card_page('[stray]',wraps='[wrap]'))==(False,'outside_parent')
 assert bs.trial_verdict('recommend.card',_card_page('[card]',buttons='[]'))==(False,'children_missing')
 assert bs.trial_verdict('recommend.card',_card_page('[card]',names='[]'))==(False,'children_missing')


def test_candidate_keys_must_overlap_the_last_good_sample():
 # 修正轮 1：拿到的 data-geekid／岗位 value 要与上次正常读到的有交集（只存标识、只在本机）；没有样本时不比。
 db=DB();session=NS(manager=NS(db=db))
 def result(keys):return {'confirmed':True,'results':{'recommend.card':{'count':len(keys),'total':len(keys),'root':False,'kids':{},'outside':0,'keys':keys}}}
 assert bs.trial_verdict('recommend.card',result(['x1','x2']),bs.sample(db,'recommend.card'))==(True,'ok')
 bs.mark_healthy(session,('recommend.card',),keys={'recommend.card':['g1','g2','g3']})
 assert bs.sample(db,'recommend.card')==['g1','g2','g3']
 assert bs.trial_verdict('recommend.card',result(['x1','x2']),bs.sample(db,'recommend.card'))==(False,'keys_unfamiliar')
 assert bs.trial_verdict('recommend.card',result(['x1','g2']),bs.sample(db,'recommend.card'))==(True,'ok')
 assert set(bs.SAMPLED)=={'recommend.card','recommend.job_option'}


async def test_read_cards_and_job_options_record_the_key_sample(monkeypatch):
 from cloakup import boss_recommend as br,boss_jobs as bj
 db=DB();session=NS(manager=NS(db=db))
 async def cards(session,frame,expr):return [{'geek_id':'g1'},{'geek_id':'g2'}]
 monkeypatch.setattr(br,'_frame_value',cards)
 await br.read_cards(session)
 assert bs.sample(db,'recommend.card')==['g1','g2']
 import inspect
 assert "keys={'recommend.job_option'" in inspect.getsource(bj)


async def test_unfamiliar_keys_discard_the_candidate_in_a_round(monkeypatch,clean_overrides):
 _logs(monkeypatch);db=DB();day=1764300000.0
 db.put(bs.SAMPLE_KIND,'recommend.card',{'id':'recommend.card','keys':['g1','g2'],'at':day-100})
 llm=Proposer('.geek-card[data-geekid]')
 async def read(expr):
  if 'selector_skeleton' in expr:return SKELETON
  spec=json.loads(expr.rsplit(')(',1)[1][:-1])
  if spec['items'][0].get('trial'):return {'confirmed':True,'results':{'recommend.card':{'count':2,'total':2,'root':False,'kids':{'recommend.card_name':2,'recommend.card_button':2},'outside':0,'keys':['z1','z2']}}}
  return _result({'recommend.card':0})
 session=NS(manager=NS(db=db))
 for i in range(3):out=await bs.observe(session,'recommend',['recommend.card'],read,now=day+i,llm=llm)
 assert out['replacement']=={'recommend.card':'discarded'} and db.get(bs.CANDIDATE_KIND,'recommend.card')['dropped_why']=='keys_unfamiliar'


def test_revert_removes_the_override_and_restores_scripts_in_process(clean_overrides):
 # 修正轮 1：不用 SQL 的撤销：删除替换记录并在本进程立即恢复原写法；工作台有对应的管理员请求。
 from cloakup import boss_jobs
 original=boss_jobs.ROWS_JS;db=DB()
 db.put(bs.OVERRIDE_KIND,'jobs.row',{'id':'jobs.row','name':'jobs.row','original':'ul.job-list-content > li.job-item-container','old':'ul.job-list-content > li.job-item-container','new':'ul.job-list-v3 > li.job-card','at':1})
 bs.load_overrides(db);assert 'li.job-card' in boss_jobs.ROWS_JS
 assert bs.revert(db,'jobs.row')=={'name':'jobs.row','reverted':True,'selector':'ul.job-list-content > li.job-item-container'}
 assert (bs.OVERRIDE_KIND,'jobs.row') not in db.docs and bs.overrides()=={} and boss_jobs.ROWS_JS==original
 assert bs.revert(db,'jobs.row')['reverted'] is False
 with pytest.raises(KeyError):bs.revert(db,'chat.nope')
 source=(ROOT/'workbench.py').read_text()
 assert '/api/selector-overrides/' in source and 'revert_selector_override' in source


def test_database_delete_removes_a_document(tmp_path):
 from cloakup.storage import Database
 db=Database(tmp_path);db.put('selector_override','jobs.row',{'id':'jobs.row'})
 assert db.delete('selector_override','jobs.row') is True and db.delete('selector_override','jobs.row') is False
 with pytest.raises(FileNotFoundError):db.get('selector_override','jobs.row')


def test_chat_row_evidence_notes_its_blind_spot():
 source=(ROOT/'boss_selectors.py').read_text()
 i=source.index("CHAT_ROW_EVIDENCE = ")
 assert '盲区' in source[i-400:i]


# ---- 修正轮 2（11-28 审阅）：管理员撤销后不再自动换回 ----

def _adopted(db,css='ul.job-list-v3 > li.job-card'):
 db.put(bs.OVERRIDE_KIND,'jobs.row',{'id':'jobs.row','name':'jobs.row','original':bs.REGISTRY['jobs.row']['selector'],'old':bs.REGISTRY['jobs.row']['selector'],'new':css,'at':1})
 bs.load_overrides(db)


async def test_reverted_selector_is_never_proposed_or_adopted_again(monkeypatch,clean_overrides):
 # 管理员撤销后原写法仍失效：连续失效照样记、待办照样出，但不再请模型提议（直到维护者改了登记写法），同一写法也绝不再用。
 _logs(monkeypatch);db=DB();day=1764300000.0
 _adopted(db);bs.revert(db,'jobs.row')
 rejected=db.get(bs.REJECTED_KIND,'jobs.row')
 assert rejected['rejected']==['ul.job-list-v3 > li.job-card'] and rejected['original']==bs.REGISTRY['jobs.row']['selector']
 llm=Proposer('ul.job-list-v3 > li.job-card')
 read,page=_jobs_page([_trial(4,kids={'jobs.row_title':4})]*10)
 session=NS(manager=NS(db=db))
 for k in range(6):await bs.observe(session,'jobs',['jobs.row'],read,now=day+k*bs.ROUND_GAP,llm=llm)
 for k in range(3):await bs.observe(session,'jobs',['jobs.row'],read,now=day+86400+k,llm=llm)  # 第二天也不提议
 assert llm.calls==[] and page['trial']==[] and bs.overrides()=={} and (bs.OVERRIDE_KIND,'jobs.row') not in db.docs
 assert [d['name'] for d in bs.open_drifts(db,day+86400+2)]==['jobs.row']  # 待办留给人处理
 assert bs.suppressed(db,'jobs.row') is True


async def test_rejected_value_is_refused_even_when_proposals_resume(monkeypatch,clean_overrides):
 # 维护者改了登记写法后才重新允许提议；被撤销过的写法始终拒收。
 _logs(monkeypatch);db=DB();day=1764300000.0
 _adopted(db);bs.revert(db,'jobs.row')
 doc=db.get(bs.REJECTED_KIND,'jobs.row');doc['original']='ul.old-text > li';db.put(bs.REJECTED_KIND,'jobs.row',doc)  # 等同于登记写法已改
 assert bs.suppressed(db,'jobs.row') is False
 assert bs.refused(db,'jobs.row','ul.job-list-v3 > li.job-card') is False  # 写法已改：旧的拒收记录不再适用
 db.put(bs.REJECTED_KIND,'jobs.row',{**doc,'original':bs.REGISTRY['jobs.row']['selector'],'suppress':False})
 assert bs.suppressed(db,'jobs.row') is False and bs.refused(db,'jobs.row','ul.job-list-v3 > li.job-card') is True
 llm=Proposer('ul.job-list-v3 > li.job-card')
 read,page=_jobs_page([_trial(4,kids={'jobs.row_title':4})]*10)
 out=await _three_failures(db,read,day,llm)
 assert len(llm.calls)==1 and out['replacement']=={'jobs.row':'proposed_failed'} and page['trial']==[]


def test_registry_text_change_clears_the_suppression(monkeypatch,clean_overrides):
 db=DB();_adopted(db);bs.revert(db,'jobs.row')
 assert bs.suppressed(db,'jobs.row')
 monkeypatch.setitem(bs.REGISTRY,'jobs.row',{**bs.REGISTRY['jobs.row'],'selector':'ul.job-list-v4 > li'})
 assert not bs.suppressed(db,'jobs.row') and not bs.refused(db,'jobs.row','ul.job-list-v3 > li.job-card')


async def test_revert_route_runs_on_the_event_loop():
 # 修正轮 2：撤销会改 OVERRIDES 并重新生成页面脚本，像其他写请求一样经 manager.call 在事件循环线程上执行。
 source=(ROOT/'workbench.py').read_text()
 assert 'manager.call(manager.revert_selector_override(' in source and 'result=revert(manager.db' not in source
 from cloakup.workbench import Workbench
 db=DB();_adopted(db)
 try:
  out=await Workbench.revert_selector_override(NS(db=db),'jobs.row')
  assert out['reverted'] is True and bs.overrides()=={}
 finally:
  bs.OVERRIDES.clear();bs.rebind()


def test_drift_todo_after_a_revert_says_no_more_automatic_proposals(tmp_path,clean_overrides):
 from cloakup.attention import AttentionStore
 from cloakup.storage import Database
 import time
 db=Database(tmp_path);now=time.time();_adopted(db);bs.revert(db,'jobs.row')
 for _ in range(3):bs.record(db,'jobs.row',False,0,now)
 [detail]=[t['detail'] for t in AttentionStore(db).reconcile([],[]) if t['kind']=='selector_drift']
 assert '撤销' in detail and '不再自动' in detail and '连续 3 轮' not in detail


# ---- 11-28 四批终审 ----

def test_chat_filter_is_a_click_root_and_never_replaced():
 # 11-28 四批终审：FILTER_PROBE_JS 以 chat.filter 为根找唯一的“全部”叶子供 reset_filter 点击；模型提的 #container 也能过 min1/max1 校验，
 # 会让候选人消息里的“全部”成了点击目标，换用后也再不会失效。与岗位下拉标签同样裁定：永不替换。
 assert bs.REGISTRY['chat.filter'].get('never_replace') and 'chat.filter' not in bs.candidates()
 from cloakup import boss_chat
 assert "querySelector('"+bs.REGISTRY['chat.filter']['selector']+"')" in boss_chat.FILTER_PROBE_JS


async def test_drifting_override_retries_the_original_and_drops_the_override(monkeypatch,clean_overrides):
 # 11-28 四批终审：换用的写法本身又失效时，先用登记的原写法只读校验一次；原写法通过就自动撤下换用（不记为管理员撤销，之后仍可再提议）。
 from cloakup import boss_jobs
 seen=_logs(monkeypatch);db=DB();day=1764300000.0
 original=bs.REGISTRY['jobs.row']['selector'];_adopted(db);assert bs.overrides() and bs.adopted(db)
 llm=Proposer('.should-not-be-asked')
 read,page=_jobs_page([_trial(4,kids={'jobs.row_title':4})])
 out=await bs.observe(NS(manager=NS(db=db)),'jobs',['jobs.row'],read,now=day,llm=llm)
 assert out['replacement']=={'jobs.row':'original_restored'} and page['trial']==[original] and llm.calls==[]
 assert bs.overrides()=={} and (bs.OVERRIDE_KIND,'jobs.row') not in db.docs and not bs.adopted(db) and original in boss_jobs.ROWS_JS
 assert not bs.open_drifts(db,day) and not bs.suppressed(db,'jobs.row') and (bs.REJECTED_KIND,'jobs.row') not in db.docs
 [entry]=[f for c,f in seen if f.get('type')=='selector_override' and f.get('step')=='restored']
 assert entry['actor']=='executor' and entry['reason']=='original_healthy_again' and entry['old']=='ul.job-list-v3 > li.job-card' and entry['new']==original


async def test_drifting_override_keeps_it_when_the_original_still_fails(monkeypatch,clean_overrides):
 _logs(monkeypatch);db=DB();day=1764300000.0
 _adopted(db)
 read,page=_jobs_page([_trial(0)])
 out=await bs.observe(NS(manager=NS(db=db)),'jobs',['jobs.row'],read,now=day,llm=Proposer('.x'))
 assert page['trial']==[bs.REGISTRY['jobs.row']['selector']] and out['replacement']=={'jobs.row':'skipped'}
 assert bs.overrides()=={'jobs.row':'ul.job-list-v3 > li.job-card'} and (bs.OVERRIDE_KIND,'jobs.row') in db.docs


def test_drift_todo_names_the_active_override_and_the_revert_endpoint(tmp_path,clean_overrides):
 from cloakup.attention import AttentionStore
 from cloakup.storage import Database
 import time
 db=Database(tmp_path);now=time.time();_adopted(db)
 for _ in range(3):bs.record(db,'jobs.row',False,0,now)
 [detail]=[t['detail'] for t in AttentionStore(db).reconcile([],[]) if t['kind']=='selector_drift']
 assert 'ul.job-list-v3 > li.job-card' in detail and '/api/selector-overrides/jobs.row/revert' in detail and bs.REGISTRY['jobs.row']['selector'] in detail


async def test_revert_during_the_model_call_leaves_no_candidate(monkeypatch,clean_overrides):
 # 11-28 四批终审：执行器正在等模型提议时管理员撤销了：提议回来后不得再存候选、不做校验、不换用。
 _logs(monkeypatch);db=DB();day=1764300000.0
 class Racing(Proposer):
  async def json(self,**kw):
   out=await super().json(**kw);bs.revert(db,'jobs.row');return out
 llm=Racing('ul.job-list-v5 > li.row')
 read,page=_jobs_page([_trial(4,kids={'jobs.row_title':4})]*5)
 out=await _three_failures(db,read,day,llm)
 assert len(llm.calls)==1 and page['trial']==[] and out['replacement']=={'jobs.row':'stopped'}
 assert not db.get(bs.CANDIDATE_KIND,'jobs.row').get('candidate') and bs.overrides()=={}


@pytest.mark.parametrize('round_no',[1,3])
async def test_revert_during_the_trial_read_stops_the_round(monkeypatch,clean_overrides,round_no):
 # 11-28 四批终审：只读校验进行中管理员撤销了（候选被作废）：这一轮回来后不得把候选写回、不计数、不换用。
 _logs(monkeypatch);db=DB();day=1764300000.0
 llm=Proposer('ul.job-list-v3 > li.job-card');reads=[0]
 inner,page=_jobs_page([_trial(4,kids={'jobs.row_title':4})]*5)
 async def read(expr):
  out=await inner(expr)
  if 'selector_skeleton' not in expr and json.loads(expr.rsplit(')(',1)[1][:-1])['items'][0].get('trial'):
   reads[0]+=1
   if reads[0]==round_no:bs.revert(db,'jobs.row')
  return out
 out=await _three_failures(db,read,day,llm)
 for k in range(1,round_no):out=await bs.observe(NS(manager=NS(db=db)),'jobs',['jobs.row'],read,now=day+2+k*bs.ROUND_GAP,llm=llm)
 assert reads[0]==round_no and out['replacement']=={'jobs.row':'stopped'}
 doc=db.get(bs.CANDIDATE_KIND,'jobs.row')
 assert not doc.get('candidate') and doc['dropped_why']=='reverted' and bs.overrides()=={} and (bs.OVERRIDE_KIND,'jobs.row') not in db.docs


async def test_existing_candidate_is_dropped_once_suppressed(monkeypatch,clean_overrides):
 # 撤销记录已在、候选却还留着（例如别处写回）：这一轮先查撤销，作废候选，不做校验。
 _logs(monkeypatch);db=DB();day=1764300000.0
 read,page=_jobs_page([_trial(4,kids={'jobs.row_title':4})]*5)
 await _three_failures(db,read,day,Proposer('ul.job-list-v3 > li.job-card'))
 db.put(bs.REJECTED_KIND,'jobs.row',{'id':'jobs.row','name':'jobs.row','original':bs.REGISTRY['jobs.row']['selector'],'rejected':[],'suppress':True})
 out=await bs.observe(NS(manager=NS(db=db)),'jobs',['jobs.row'],read,now=day+2+bs.ROUND_GAP,llm=Proposer('.x'))
 assert out['replacement']=={'jobs.row':'stopped'} and len(page['trial'])==1 and not db.get(bs.CANDIDATE_KIND,'jobs.row').get('candidate')


def test_adopted_lists_only_overrides_that_are_in_effect(clean_overrides):
 # 11-28 四批终审：“已自动更新”待办只针对真正生效的替换；未读回、已过时（原写法改过）、与生效写法不同的记录不列出。
 db=DB()
 db.put(bs.OVERRIDE_KIND,'jobs.row',{'id':'jobs.row','name':'jobs.row','original':bs.REGISTRY['jobs.row']['selector'],'new':'ul.job-list-v3 > li.job-card','at':1})
 db.put(bs.OVERRIDE_KIND,'jobs.row_title',{'id':'jobs.row_title','name':'jobs.row_title','original':'.old-title','new':'.job-title','at':1})
 assert bs.adopted(db)==[]
 bs.load_overrides(db)
 assert [d['name'] for d in bs.adopted(db)]==['jobs.row']
 bs.OVERRIDES['jobs.row']='ul.other > li'
 assert bs.adopted(db)==[]


def test_trial_rejects_duplicate_keys():
 # 11-28 四批终审：一张卡片被命中两次（嵌套写法）时标识重复，读取会把同一个人当成两张卡。
 def result(keys):return {'confirmed':True,'results':{'recommend.card':{'count':len(keys),'total':len(keys),'root':False,'kids':{},'outside':0,'keys':keys}}}
 assert bs.trial_verdict('recommend.card',result(['g1','g1']))==(False,'keys_not_unique')
 assert bs.trial_verdict('recommend.card',result(['g1','g2']))==(True,'ok')
