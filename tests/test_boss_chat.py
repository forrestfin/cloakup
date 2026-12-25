from types import SimpleNamespace as NS
import pytest

from cloakup import boss_chat as bc
from cloakup.sourcing import SourcingError


async def test_chat_requires_actual_chat_menu_before_dom_access():
 class World:
  async def evaluate(self,*a):raise AssertionError('must not read wrong page')
 for url in ['https://www.zhipin.com/web/user/','https://attacker.test/web/chat/index','https://www.zhipin.com/web/chat/recommend']:
  with pytest.raises(SourcingError):await bc.evaluate(NS(page=NS(url=url,_stealth_world=World())),'x')


async def test_unknown_or_empty_history_fails_closed(monkeypatch):
 async def evaluate(*a):return {'valid':True,'messages':[]}
 monkeypatch.setattr(bc,'evaluate',evaluate)
 with pytest.raises(SourcingError):await bc.read_conversation(object(),'12-0','甲','岗位')


async def test_message_dedup_preserves_identical_messages_with_distinct_ids(monkeypatch):
 async def evaluate(*a):return {'valid':True,'messages':[
  {'platform_id':'m1','direction':'in','text':'好的','timestamp':'','attachment':False},
  {'platform_id':'m2','direction':'in','text':'好的','timestamp':'','attachment':False}]}
 monkeypatch.setattr(bc,'evaluate',evaluate)
 snap=await bc.read_conversation(object(),'12-0','甲','岗位')
 assert [m['external_id'] for m in snap['messages']]==['m1','m2']


async def test_intervening_reply_prevents_typing_and_send(monkeypatch):
 actions=[]
 async def read(*a,**kw):return {'fingerprint':'new','editor_count':1}
 monkeypatch.setattr(bc,'read_conversation',read)
 class Session:
  async def click(self,*a):actions.append('click')
  async def type_text(self,*a,**kw):actions.append('type')
 with pytest.raises(bc.SendAborted) as caught:
  await bc.send_once(Session(),{'chat_id':'12-0','receiver':'甲','job_title':'岗位'},'正文',{'fingerprint':'old'})
 assert not actions and caught.value.reason=='changed_before_typing' and caught.value.typed is False


@pytest.mark.asyncio
async def test_read_uses_existing_verified_chat_tab_after_focus_changes():
    from types import SimpleNamespace as NS
    from cloakup import boss_chat
    calls=[]
    async def evaluate(expression):calls.append(expression);return ['actual rows']
    chat=NS(url='https://www.zhipin.com/web/chat/index',is_closed=lambda:False,_stealth_world=NS(evaluate=evaluate))
    blank=NS(url='about:blank',is_closed=lambda:False)
    async def observe(*a,**kw):return NS(url=chat.url,elements=[],raw={})
    session=NS(page=blank,context=NS(pages=[blank,chat]),observe=observe)
    assert await boss_chat.evaluate(session,'read only')==['actual rows']
    assert session.page is chat and calls==['1','read only']


@pytest.mark.parametrize('after',['target_row_missing','header_name_unverified'])
async def test_post_send_receipt_scrolls_list_back_when_row_left_virtual_list(monkeypatch,after):
 # 发送后会话跳到顶部被移出 DOM：滚回顶部再核对回执；其他身份问题仍按原方式抛出。
 before={'fingerprint':'f','messages':[],'editor_count':1}
 reads=iter([{**before,'valid':True,'messages':[]},{**before,'valid':True,'editor_value':'正文'},
             {'valid':False,'reason_code':after},
             {'valid':True,'fingerprint':'g','messages':[{'external_id':'m9','direction':'out','text':'正文','status':'delivered'}]}])
 async def read(session,chat_id,receiver,job_title,**kw):
  data=next(reads)
  if kw.get('required',True) and not data.get('valid'):raise bc.ChatSelectionUnavailable('未核实',stage='verify_identity',reason=data['reason_code'])
  return data
 scrolls=[];clicks=[]
 async def evaluate(session,expr):scrolls.append(expr)
 async def observe(*a,**kw):return NS(elements=[NS(label='发送',raw={},index=3,tag='button')])
 async def sleep(_):pass
 class Editor:
  async def count(self):return 1
  async def inner_text(self):return ''
  async def fill(self,*a,**kw):pass
 async def act(kind,fn):await fn()
 async def click(index):clicks.append(index)
 monkeypatch.setattr(bc,'read_conversation',read);monkeypatch.setattr(bc,'evaluate',evaluate)
 monkeypatch.setattr(bc,'_observation',observe);monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 session=NS(page=NS(locator=lambda s:Editor()),_act=act,click=click)
 binding={'chat_id':'12-0','receiver':'甲','job_title':'岗位'}
 if after=='target_row_missing':
  receipt=await bc.send_once(session,binding,'正文',before)
  assert receipt['message_id']=='m9' and clicks==[3] and len(scrolls)==1 and '"top"' in scrolls[0]
 else:
  reads=iter([{**before,'valid':True,'messages':[]},{**before,'valid':True,'editor_value':'正文'},{'valid':False,'reason_code':after},{'valid':False,'reason_code':after}])
  with pytest.raises(bc.ChatSelectionUnavailable):await bc.send_once(session,binding,'正文',before)
  assert clicks==[3] and not scrolls


@pytest.mark.parametrize('visible',[True,False])
async def test_select_row_centers_and_never_forces_obscured_click(monkeypatch,visible):
 calls=[]
 class Locator:
  async def count(self):return 1
  async def click(self,**kw):calls.append(kw)
 async def evaluate(page,expr):
  if 'elementFromPoint' in expr:return {'x':120,'y':40} if visible else None
  assert 'block:"center"' in expr
 async def act(kind,fn):return await fn()
 monkeypatch.setattr(bc,'_bound_read',evaluate)
 session=NS(page=NS(url=bc.CHAT_URL,locator=lambda selector:Locator()),_act=act)
 if visible:
  await bc.select_chat_row(session,'12-0')
  assert calls==[{'position':{'x':120,'y':40},'timeout':5000}]
 else:
  with pytest.raises(SourcingError,match='被遮挡'):await bc.select_chat_row(session,'12-0')
  assert not calls


@pytest.mark.parametrize('counts,found',[([0,0,1],True),([0]+[0]*bc.LIST_REVEAL_STEPS,False),([2],False)])
async def test_virtualized_row_is_revealed_by_scrolling_list_only(monkeypatch,counts,found):
 # 虚拟列表把目标行移出 DOM 时只滚动列表查找；重复行仍直接拒绝。
 seen=list(counts);counts=iter(counts);clicked=[];scrolls=[]
 class Locator:
  async def count(self):return next(counts)
  async def click(self,**kw):clicked.append(kw)
 async def evaluate(page,expr):
  if expr.startswith('((mode)'):
   scrolls.append('top' if '"top"' in expr else 'next');return {'moved':True,'end':False}
  if 'elementFromPoint' in expr:return {'x':10,'y':10}
 async def act(kind,fn):return await fn()
 async def sleep(_):pass
 monkeypatch.setattr(bc,'_bound_read',evaluate);monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 session=NS(page=NS(url=bc.CHAT_URL,locator=lambda s:Locator()),_act=act)
 if found:
  await bc.select_chat_row(session,'12-0')
  assert scrolls==['top','next'] and clicked==[{'position':{'x':10,'y':10},'timeout':5000}]
 else:
  with pytest.raises(bc.ChatSelectionUnavailable) as caught:await bc.select_chat_row(session,'12-0')
  assert caught.value.diagnostics['reason']=='row_not_unique' and not clicked
  assert len(scrolls)==(0 if 2 in seen else bc.LIST_REVEAL_STEPS)


async def test_point_is_read_after_pacing_and_waits_for_stable_geometry(monkeypatch):
 phase=[];points=iter([{'x':10,'y':10,'top':100},{'x':10,'y':10,'top':60},{'x':10,'y':10,'top':60}]);clicked=[]
 class Locator:
  async def count(self):return 1
  async def click(self,**kw):clicked.append(kw)
 async def evaluate(session,expr):
  assert phase==['paced']
  if 'elementFromPoint' in expr:return next(points)
 async def act(kind,fn):phase.append('paced');return await fn()
 monkeypatch.setattr(bc,'_bound_read',evaluate)
 await bc.select_chat_row(NS(page=NS(url=bc.CHAT_URL,locator=lambda s:Locator()),_act=act),'12-0')
 assert clicked[0]['position']=={'x':10,'y':10}


async def test_selection_timeout_becomes_recoverable_read_error(monkeypatch):
 class Locator:
  async def count(self):return 1
  async def click(self,**kw):raise TimeoutError('outside viewport; private candidate DOM')
 async def evaluate(session,expr):return {'x':10,'y':10} if 'elementFromPoint' in expr else None
 async def act(kind,fn):return await fn()
 monkeypatch.setattr(bc,'_bound_read',evaluate)
 with pytest.raises(bc.ChatSelectionUnavailable,match='未执行发送') as caught:
  await bc.select_chat_row(NS(page=NS(url=bc.CHAT_URL,locator=lambda s:Locator()),_act=act),'12-0')
 assert caught.value.diagnostics=={'stage':'click','reason':'outside_viewport','exception_type':'TimeoutError'}
 assert 'private candidate' not in str(caught.value) and 'private candidate' not in str(caught.value.diagnostics)


async def test_locator_and_geometry_bind_to_chat_page_after_pacing(monkeypatch):
 phase=[];calls=[]
 class Locator:
  async def count(self):return 1
  async def click(self,**kwargs):calls.append('click')
 def locator(selector):
  assert phase==['paced'];calls.append('locator');return Locator()
 chat=NS(url=bc.CHAT_URL,locator=locator)
 other=NS(url='about:blank',locator=lambda selector:pytest.fail('old page locator'))
 async def read(page,expr):
  assert page is chat and phase==['paced']
  return {'x':10,'y':10} if 'elementFromPoint' in expr else None
 async def act(kind,fn):phase.append('paced');await fn()
 monkeypatch.setattr(bc,'_bound_read',read)
 session=NS(page=other,_boss_chat_page=chat,_act=act)
 await bc.select_chat_row(session,'12-0')
 assert calls==['locator','click'] and session.page is chat


async def test_page_change_during_geometry_does_not_click_stale_locator(monkeypatch):
 class Locator:
  async def count(self):return 1
  async def click(self,**kwargs):pytest.fail('must not click after context change')
 page=NS(url=bc.CHAT_URL,locator=lambda selector:Locator())
 async def act(kind,fn):await fn()
 session=NS(page=page,_act=act)
 async def read(bound,expr):
  if 'elementFromPoint' in expr:
   session.page=NS(url='about:blank')
   return {'x':10,'y':10}
 monkeypatch.setattr(bc,'_bound_read',read)
 with pytest.raises(bc.ChatSelectionUnavailable) as caught:await bc.select_chat_row(session,'12-0')
 assert caught.value.diagnostics['reason']=='page_changed'


@pytest.mark.parametrize('matched',[True,False])
async def test_click_timeout_verifies_actual_selection_without_second_click(monkeypatch,matched):
 calls=[];page=NS(url=bc.CHAT_URL)
 async def menu(session):return [{'chat_id':'12-0','text':'甲 岗位'}]
 async def select(session,chat_id):
  calls.append('click')
  raise bc.ChatSelectionUnavailable('选择超时',stage='click',reason='timeout',exception_type='TimeoutError')
 async def read(session,chat_id,receiver,job_title,**kwargs):
  assert kwargs=={'required':False,'page':page};calls.append('read');return {'valid':matched and calls.count('read')>2}
 monkeypatch.setattr(bc,'open_menu',menu);monkeypatch.setattr(bc,'select_chat_row',select)
 monkeypatch.setattr(bc,'read_conversation',read)
 if matched:assert (await bc.open_conversation(NS(page=page),'12-0','甲','岗位'))['valid']
 else:
  with pytest.raises(bc.ChatSelectionUnavailable):await bc.open_conversation(NS(page=page),'12-0','甲','岗位')
 assert calls==['read','click']+['read']*(2 if matched else 3)


@pytest.mark.parametrize('pages,expected',[([[{'chat_id':'9-0','text':'乙 岗位'}],[{'chat_id':'12-0','text':'甲 岗位'}]],None),
                                           ([[{'chat_id':'9-0','text':'乙 岗位'}]]*(bc.LIST_REVEAL_STEPS+1),'target_row_missing')])
async def test_bound_chat_scrolled_out_of_virtual_list_is_found_by_scrolling(monkeypatch,pages,expected):
 # 已绑定会话被虚拟列表移出 DOM：滚动列表重新读取，找不到时仍按原因码拒绝且不点击。
 pages=iter(pages);calls=[];page=NS(url=bc.CHAT_URL)
 async def menu(session):return next(pages)
 async def evaluate(session,expr):
  if expr.startswith('((mode)'):calls.append('scroll');return {'moved':True,'end':False}
  assert expr==bc.ROWS_JS;return next(pages)
 async def read(session,chat_id,receiver,job_title,**kwargs):return {'valid':True}
 async def sleep(_):pass
 monkeypatch.setattr(bc,'open_menu',menu);monkeypatch.setattr(bc,'evaluate',evaluate);monkeypatch.setattr(bc,'read_conversation',read)
 monkeypatch.setattr(bc,'select_chat_row',lambda *a:pytest.fail('must not click'));monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 if expected is None:
  assert (await bc.open_conversation(NS(page=page),'12-0','甲','岗位'))['valid'] and calls==['scroll']
 else:
  with pytest.raises(bc.ChatSelectionUnavailable) as caught:await bc.open_conversation(NS(page=page),'12-0','甲','岗位')
  assert caught.value.diagnostics['reason']==expected and calls==['scroll']*bc.LIST_REVEAL_STEPS


async def test_inspect_unknown_chat_can_verify_click_timeout(monkeypatch):
 calls=[];page=NS(url=bc.CHAT_URL)
 async def select(*args):raise bc.ChatSelectionUnavailable('超时',stage='click',reason='timeout',exception_type='TimeoutError')
 async def identity(session,title,**kwargs):
  assert kwargs['page'] is page;calls.append('read');return {'chat_id':'12-0','receiver':'甲','job_title':title}
 monkeypatch.setattr(bc,'select_chat_row',select);monkeypatch.setattr(bc,'current_identity',identity)
 assert (await bc.inspect_row(NS(page=page),{'chat_id':'12-0'},'岗位'))['chat_id']=='12-0'
 assert calls==['read']


def recovery_session(states,*,url=bc.CHAT_URL):
 states=iter(states);calls=[]
 async def evaluate(expr):
  if expr=='1':return 1
  calls.append('guard');return next(states)
 async def goto(url,**kwargs):calls.append('reload')
 async def act(kind,fn):calls.append('paced');await fn()
 page=NS(url=url,_stealth_world=NS(evaluate=evaluate),goto=goto)
 async def observe(*args,**kwargs):
  calls.append('observe');return NS(url=page.url,elements=[],raw={})
 return NS(page=page,_act=act,observe=observe),calls


EMPTY_EDITOR={'editor_count':1,'has_draft':False,'chat_rows':2,'login':False,'challenge':False}


@pytest.mark.parametrize('override,reason',[
 ({'has_draft':True},'draft_present'),({'login':True},'login_required'),
 ({'challenge':True},'verification_required'),({'editor_count':0,'chat_rows':0},'editor_unavailable')])
async def test_recovery_does_not_reload_draft_login_or_risk(override,reason,monkeypatch):
 async def no_sleep(_):pass
 monkeypatch.setattr(bc.asyncio,'sleep',no_sleep)
 # 编辑器和列表都是 0 时先等页面画好；一直画不出来才判定无法核验。
 reads=1+bc.RENDER_WAIT_READS if reason=='editor_unavailable' else 1
 session,calls=recovery_session([{**EMPTY_EDITOR,**override}]*reads)
 result=await bc.recover_chat_selection(session)
 assert result['status']=='blocked' and result['reason']==reason and result['requires_admin']
 assert calls==['guard']*reads


VERIFY_URL='https://www.zhipin.com/web/user/safe/verify'


@pytest.mark.parametrize('url',[VERIFY_URL,'https://www.zhipin.com/web/passport/zp/verify.html','https://www.zhipin.com/web/common/security-check.html'])
async def test_recovery_on_the_access_verification_page_stops_for_risk_12_24(url):
 # 12-24 BOSS 现场（issue #86）：沟通页被换成“账号可能存在异常访问行为，请完成以下验证”，只看地址判成登录失效／页面变化，之后又自动恢复。
 from cloakup.access import PlatformRiskNotice
 from cloakup import autopilot as ap
 state={**EMPTY_EDITOR,'editor_count':0,'chat_rows':0,'challenge':True,'risk_notice':'异常访问行为'}
 for check in (bc.recover_chat_selection,ap._chat_guard):
  session,calls=recovery_session([state],url=url)
  stops=[]
  def stop(job,notice,_stops=stops,**kw):_stops.append(notice)
  session.job={'id':'run'};session.manager=NS(platform_risk_stop=stop)
  with pytest.raises(PlatformRiskNotice):await check(session)
  assert stops==['异常访问行为'] and calls==['guard']


@pytest.mark.parametrize('override,reason',[({'challenge':True},'verification_required'),({'login':True,'challenge':True},'login_required'),({},'login_required')])
async def test_recovery_tells_a_plain_verification_from_a_login_page_12_24(override,reason):
 from cloakup import autopilot as ap
 state={**EMPTY_EDITOR,'editor_count':0,'chat_rows':0,**override}
 session,calls=recovery_session([state],url=VERIFY_URL)
 assert (await bc.recover_chat_selection(session))['reason']==reason and calls==['guard']
 session,calls=recovery_session([state],url=VERIFY_URL)
 assert await ap._chat_guard(session)==reason


async def test_unreadable_page_outside_chat_keeps_the_old_reason_12_24():
 from cloakup import autopilot as ap
 async def broken(expr):raise RuntimeError('context destroyed')
 for url,recover,guard in ((VERIFY_URL,'login_required','login_required'),('https://www.zhipin.com/web/chat/recommend','page_missing','page_changed')):
  session=NS(page=NS(url=url,_stealth_world=NS(evaluate=broken)))
  assert (await bc.recover_chat_selection(session))['reason']==recover and await ap._chat_guard(session)==guard


def test_boss_checks_know_the_12_24_verification_wording():
 from cloakup import boss_selectors,page_health
 for js in (bc.RECOVERY_GUARD_JS,page_health.HEALTH_JS,boss_selectors.DRIFT_JS):
  assert '请完成以下验证' in js and '点击按钮进行验证' in js and '__CHALLENGE__' not in js


async def test_recovery_waits_for_a_freshly_started_page_to_render(monkeypatch):
 # 15:09、15:27、15:44：重建后第一次恢复时编辑器和列表都还是 0，被直接判成无法核验而暂停。
 pauses=[]
 async def sleep(seconds):pauses.append(seconds)
 monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 blank={**EMPTY_EDITOR,'editor_count':0,'chat_rows':0}
 session,calls=recovery_session([blank,blank,EMPTY_EDITOR,EMPTY_EDITOR])
 assert await bc.recover_chat_selection(session)=={'status':'recovered','page_reloaded':False}
 assert calls==['guard','guard','guard','paced','guard','observe']
 assert len(pauses)==2 and all(0.8<=p<=5 for p in pauses)


async def test_recovery_opens_chat_when_the_browser_has_no_chat_tab(monkeypatch):
    calls=[]
    page=NS(url='about:blank')
    async def navigate(url):
        calls.append(url);page.url=bc.CHAT_URL
    session=NS(page=page,navigate=navigate,context=NS(pages=[]))
    def selection(sess):
        if bc.is_chat_page(sess.page):
            sess.page=sess._boss_chat_page=sess.page
            return sess.page
        raise bc.ChatSelectionUnavailable('无法唯一核验沟通标签页，等待恢复；未执行发送',stage='resolve_page',reason='page_missing')
    async def read(bound,expr):
        return {'editor_count':0,'has_draft':False,'chat_rows':0,'login':False,'challenge':False}
    monkeypatch.setattr(bc,'_selection_page',selection)
    monkeypatch.setattr(bc,'_bound_read',read)
    async def no_sleep(_):pass
    monkeypatch.setattr(bc.asyncio,'sleep',no_sleep)
    result=await bc.recover_chat_selection(session)
    assert calls==[bc.CHAT_URL] and result['reason']=='editor_unavailable'


async def test_recovery_checks_for_new_draft_after_pacing():
 session,calls=recovery_session([EMPTY_EDITOR,{**EMPTY_EDITOR,'has_draft':True}])
 assert (await bc.recover_chat_selection(session))['reason']=='draft_present'
 assert calls==['guard','paced','guard']


async def test_safe_recovery_keeps_the_open_chat_page():
 session,calls=recovery_session([EMPTY_EDITOR,EMPTY_EDITOR])
 assert await bc.recover_chat_selection(session)=={'status':'recovered','page_reloaded':False}
 assert calls==['guard','paced','guard','observe']


async def test_blank_detail_is_clicked_again_until_it_opens(monkeypatch):
    calls=[];page=NS(url=bc.CHAT_URL)
    async def menu(session):return [{'chat_id':'12-0','text':'甲 岗位'}]
    async def select(session,chat_id):calls.append('click')
    async def read(session,chat_id,receiver,job_title,**kwargs):
        calls.append('read')
        if calls.count('click')<2:return {'valid':False,'reason_code':'detail_not_open'}
        return {'valid':True}
    async def sleep(_):pass
    monkeypatch.setattr(bc,'open_menu',menu)
    monkeypatch.setattr(bc,'select_chat_row',select)
    monkeypatch.setattr(bc,'read_conversation',read)
    monkeypatch.setattr(bc.asyncio,'sleep',sleep)
    monkeypatch.setattr('cloakup.pacing.lognormal',lambda *args:0)
    assert (await bc.open_conversation(NS(page=page),'12-0','甲','岗位'))['valid']
    assert calls.count('click')==2


async def test_recovery_does_not_navigate_away_from_login():
 session,calls=recovery_session([],url='https://www.zhipin.com/web/user/')
 assert (await bc.recover_chat_selection(session))['reason']=='login_required'
 assert calls==['guard']  # 12-24：只读看一次是登录页还是验证页，不跳转


async def test_already_verified_conversation_does_not_click(monkeypatch):
 page=NS(url=bc.CHAT_URL)
 async def menu(session):return [{'chat_id':'12-0','text':'甲 岗位'}]
 async def read(*args,**kwargs):return {'valid':True}
 async def select(*args):raise AssertionError('already verified target must not be clicked again')
 monkeypatch.setattr(bc,'open_menu',menu)
 monkeypatch.setattr(bc,'read_conversation',read)
 monkeypatch.setattr(bc,'select_chat_row',select)
 assert (await bc.open_conversation(NS(page=page),'12-0','甲','岗位'))['valid']


async def test_list_identity_mismatch_refreshes_the_chat_page_then_rechecks(monkeypatch):
 calls=[];page=NS(url=bc.CHAT_URL)
 async def menu(session):
  calls.append('menu');return [{'chat_id':'12-0','text':'旧列表'}]
 async def refresh(session):
  calls.append('refresh');return [{'chat_id':'12-0','text':'甲 岗位'}]
 async def read(*args,**kwargs):
  calls.append('read');return {'valid':True}
 monkeypatch.setattr(bc,'open_menu',menu)
 monkeypatch.setattr(bc,'refresh_chat_list',refresh)
 monkeypatch.setattr(bc,'read_conversation',read)
 monkeypatch.setattr(bc,'select_chat_row',lambda *a:pytest.fail('刷新后已核对的会话不必再点'))
 assert (await bc.open_conversation(NS(page=page),'12-0','甲','岗位'))['valid']
 assert calls==['menu','refresh','read']


async def test_platform_row_identity_replaces_the_local_name_and_job(monkeypatch):
 calls=[]
 async def menu(session):return [{'chat_id':'12-0','text':'平台姓名 平台岗位','receiver':'平台姓名','job_title':'平台岗位'}]
 async def refresh(session):return [{'chat_id':'12-0','text':'平台姓名 平台岗位','receiver':'平台姓名','job_title':'平台岗位'}]
 async def read(session,chat_id,receiver,job_title,**kwargs):
  calls.append((chat_id,receiver,job_title));return {'valid':True,'chat_id':chat_id,'receiver':receiver,'job_title':job_title}
 monkeypatch.setattr(bc,'open_menu',menu)
 monkeypatch.setattr(bc,'refresh_chat_list',refresh)
 monkeypatch.setattr(bc,'read_conversation',read)
 monkeypatch.setattr(bc,'select_chat_row',lambda *a:pytest.fail('平台身份已核对，不必再点'))
 snap=await bc.open_conversation(NS(page=NS(url=bc.CHAT_URL)),'12-0','旧姓名','旧岗位')
 assert calls==[('12-0','平台姓名','平台岗位')]
 assert snap['receiver']=='平台姓名' and snap['job_title']=='平台岗位'


async def test_missing_row_does_not_adopt_another_open_person(monkeypatch):
 async def menu(session):return [{'chat_id':'99-0','text':'另一个人 岗位','receiver':'另一个人','job_title':'岗位'}]
 async def evaluate(session,expr):
  if expr==bc.ROWS_JS:return [{'chat_id':'99-0','text':'另一个人 岗位','receiver':'另一个人','job_title':'岗位'}]
  return {'moved':False,'end':True}
 async def sleep(_):pass
 monkeypatch.setattr(bc,'open_menu',menu)
 monkeypatch.setattr(bc,'evaluate',evaluate)
 monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 monkeypatch.setattr(bc,'refresh_chat_list',lambda *a:pytest.fail('找不到目标行时不能整页刷新去套用别人'))
 monkeypatch.setattr(bc,'read_conversation',lambda *a,**k:pytest.fail('找不到目标行时不能读取当前打开的人'))
 with pytest.raises(bc.ChatSelectionUnavailable) as caught:
  await bc.open_conversation(NS(page=NS(url=bc.CHAT_URL)),'12-0','旧姓名','旧岗位')
 assert caught.value.diagnostics['reason']=='target_row_missing'


async def test_list_identity_still_mismatch_after_refresh_does_not_open(monkeypatch):
 page=NS(url=bc.CHAT_URL)
 async def menu(session):return [{'chat_id':'12-0','text':'旧列表'}]
 async def refresh(session):return [{'chat_id':'12-0','text':'仍然不对'}]
 monkeypatch.setattr(bc,'open_menu',menu)
 monkeypatch.setattr(bc,'refresh_chat_list',refresh)
 monkeypatch.setattr(bc,'select_chat_row',lambda *a:pytest.fail('对不上时不能点击'))
 with pytest.raises(bc.ChatSelectionUnavailable) as caught:
  await bc.open_conversation(NS(page=page),'12-0','甲','岗位')
 assert caught.value.diagnostics['reason']=='list_identity_mismatch'


@pytest.mark.parametrize('override,reason',[({'has_draft':True},'draft_present'),({'login':True},'login_required')])
async def test_refresh_chat_list_does_not_reload_draft_or_login(monkeypatch,override,reason):
 calls=[]
 async def bound(page,expr):return {**EMPTY_EDITOR,**override}
 async def act(kind,fn):
  calls.append('reload');await fn()
 monkeypatch.setattr(bc,'_bound_read',bound)
 page=NS(url=bc.CHAT_URL,goto=lambda *a,**k:pytest.fail('must not reload'))
 with pytest.raises(bc.ChatSelectionUnavailable) as caught:
  await bc.refresh_chat_list(NS(page=page,_act=act))
 assert caught.value.diagnostics['reason']==reason and calls==[]


async def test_refresh_chat_list_reloads_the_chat_page_once(monkeypatch):
 calls=[]
 async def goto(url,**kwargs):
  calls.append(url);page.url=url
 page=NS(url=bc.CHAT_URL,goto=goto)
 async def bound(page,expr):return dict(EMPTY_EDITOR)
 async def act(kind,fn):
  calls.append(kind);await fn()
 async def rows(session,expr):
  calls.append('rows');return [{'chat_id':'12-0','text':'甲 岗位'}]
 async def sleep(_):return None
 monkeypatch.setattr(bc,'_bound_read',bound)
 monkeypatch.setattr(bc,'evaluate',rows)
 monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 monkeypatch.setattr('cloakup.pacing.lognormal',lambda *args:0)
 fresh=await bc.refresh_chat_list(NS(page=page,_act=act))
 assert fresh==[{'chat_id':'12-0','text':'甲 岗位'}]
 assert calls==['navigate',bc.CHAT_URL,'rows']


async def test_bound_read_recreates_timed_out_world_without_navigation():
 from unittest.mock import AsyncMock
 invalidations=[]
 world=NS(evaluate=AsyncMock(side_effect=[TimeoutError(),1,{'valid':True}]),invalidate=lambda:invalidations.append(True))
 page=NS(url=bc.CHAT_URL,_stealth_world=world)
 assert await bc._bound_read(page,'probe')=={'valid':True}
 assert [c.args[0] for c in world.evaluate.call_args_list]==['1','1','probe']
 assert invalidations==[True] and page._cloakup_read_channel_recovered_at>0


async def test_bound_read_has_one_rebuild_budget():
 from unittest.mock import AsyncMock
 invalidations=[]
 world=NS(evaluate=AsyncMock(side_effect=[TimeoutError(),TimeoutError()]),invalidate=lambda:invalidations.append(True))
 with pytest.raises(TimeoutError):await bc._bound_read(NS(url=bc.CHAT_URL,_stealth_world=world),'probe')
 assert invalidations==[True] and world.evaluate.await_count==2


async def test_bound_read_stops_if_page_changes_after_rebuild():
 from unittest.mock import AsyncMock
 page=NS(url=bc.CHAT_URL)
 async def warm(expression):page.url='https://www.zhipin.com/web/user/';return 1
 page._stealth_world=NS(evaluate=AsyncMock(side_effect=[TimeoutError(),None]),invalidate=lambda:None)
 async def evaluate(expression):
  if expression!='1':raise TimeoutError()
  return await warm(expression)
 page._stealth_world.evaluate=evaluate
 with pytest.raises(bc.ChatSelectionUnavailable,match='页已变化'):await bc._bound_read(page,'probe')


async def test_read_world_warms_once_and_invalidates_on_document_navigation():
 from unittest.mock import AsyncMock
 callbacks={}
 world=NS(evaluate=AsyncMock(side_effect=lambda e:1 if e=='1' else {'valid':True}),invalidate=lambda:None)
 page=NS(url=bc.CHAT_URL,_stealth_world=world,on=lambda event,cb:callbacks.update({event:cb}))
 await bc._bound_read(page,'probe');await bc._bound_read(page,'probe')
 assert [c.args[0] for c in world.evaluate.call_args_list]==['1','probe','probe']
 callbacks['framenavigated'](NS(parent_frame=None))
 await bc._bound_read(page,'probe')
 assert [c.args[0] for c in world.evaluate.call_args_list][-2:]==['1','probe']

async def test_unbound_history_identity_failure_enters_bounded_recovery(monkeypatch):
 async def select(*a):pass
 async def identity(*a,**kw):return None
 async def sleep(*a):pass
 monkeypatch.setattr(bc,'select_chat_row',select);monkeypatch.setattr(bc,'current_identity',identity);monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 with pytest.raises(bc.ChatSelectionUnavailable) as err:await bc.inspect_row(NS(),{'chat_id':'12-0'},'岗位')
 assert err.value.diagnostics['stage']=='verify_identity'
 assert err.value.diagnostics['reason']=='header_identity_unverified'

async def test_history_read_remains_bound_to_clicked_page_and_preserves_ambiguity(monkeypatch):
 page=NS(url=bc.CHAT_URL)
 async def select(session,chat_id):
  session._boss_selection_page=page
  session.page=NS(url=bc.CHAT_URL)
 async def identity(session,title,**kwargs):
  assert kwargs=={'page':page,'chat_id':'12-0'}
  session._boss_identity_probe={'reason_code':'identity_ambiguous','evidence':{'name_matched':2}}
 async def sleep(*a):pass
 monkeypatch.setattr(bc,'select_chat_row',select)
 monkeypatch.setattr(bc,'current_identity',identity)
 monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 with pytest.raises(bc.ChatSelectionUnavailable) as err:
  await bc.inspect_row(NS(page=page),{'chat_id':'12-0'},'岗位')
 assert err.value.diagnostics['reason']=='identity_ambiguous'


def _menu_world(monkeypatch, heal_result, rows_after=None):
 """沟通页列表为空：交给 page_health 自愈，自愈成功后重读列表。"""
 calls=[]
 async def observation(session):return NS(raw={'text':''})
 async def evaluate(session,expr):
  if expr==bc.ROWS_JS:return (rows_after or []) if calls else []
  return None
 async def heal(session,kind):calls.append(kind);return heal_result
 async def no_sleep(*a):pass
 from cloakup import page_health
 monkeypatch.setattr(bc,'_observation',observation);monkeypatch.setattr(bc,'evaluate',evaluate)
 monkeypatch.setattr(page_health,'heal',heal);monkeypatch.setattr(bc.asyncio,'sleep',no_sleep)
 return NS(page=NS(url=bc.CHAT_URL)),calls


async def test_empty_menu_is_healed_and_read_again(monkeypatch):
 # 11-24 重建后沟通页一直停在“加载中”，执行器连续 3 轮只报“未就绪”。
 session,calls=_menu_world(monkeypatch,{'healthy':True,'healed_by':'reload'},[{'chat_id':'1-0'}])
 assert await bc.open_menu(session)==[{'chat_id':'1-0'}] and calls==['chat']


async def test_unhealed_menu_returns_empty_for_the_next_cycle(monkeypatch):
 session,calls=_menu_world(monkeypatch,{'healthy':False,'reason':'loading_stuck','exhausted':True})
 assert await bc.open_menu(session)==[] and calls==['chat']


@pytest.mark.parametrize('reason,text',[('login_required','登录'),('verification_required','校验')])
async def test_login_or_verification_found_by_the_health_check_stops(monkeypatch,reason,text):
 session,_=_menu_world(monkeypatch,{'healthy':False,'reason':reason,'needs_admin':True})
 with pytest.raises(SourcingError,match=text):await bc.open_menu(session)


async def test_reveal_waits_for_more_rows_at_the_bottom_before_giving_up(monkeypatch):
 # 11-24：老会话在 12 屏以外；到底后列表还会加载更早的会话。
 async def sleep(_):pass
 monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 states=iter([{'end':False}]*3+[{'end':True},{'end':False},{'end':False}])
 seen=iter([False]*5+[True])
 async def scroll(mode):return next(states)
 async def found():return next(seen)
 assert await bc._reveal(scroll,found)==(True,False)
 async def at_end(mode):return {'end':True}
 async def never():return False
 calls=[]
 async def counting(mode):calls.append(mode);return {'end':True}
 assert await bc._reveal(counting,never)==(False,True) and len(calls)==bc.LIST_END_WAITS+1


async def test_missing_chat_after_reaching_the_bottom_is_marked(monkeypatch):
 async def menu(session):return [{'chat_id':'9-0','text':'乙 岗位'}]
 async def evaluate(session,expr):
  if expr.startswith('((mode)'):return {'moved':False,'end':True}
  return [{'chat_id':'9-0','text':'乙 岗位'}]
 async def sleep(_):pass
 monkeypatch.setattr(bc,'open_menu',menu);monkeypatch.setattr(bc,'evaluate',evaluate);monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 with pytest.raises(bc.ChatSelectionUnavailable) as caught:await bc.open_conversation(NS(page=NS(url=bc.CHAT_URL)),'12-0','甲','岗位')
 assert caught.value.diagnostics['reason']=='target_row_missing' and caught.value.diagnostics['list_end'] is True


async def test_identity_refresh_keeps_scrolling_for_an_old_chat(monkeypatch):
 # 11-24 候选人 34：列表身份不一致时整页刷新，刷新后只看第一屏，老会话永远找不到。
 async def refresh(session):return [{'chat_id':'9-0','text':'乙 岗位'}]
 pages=iter([[{'chat_id':'9-0','text':'乙 岗位'}],[{'chat_id':'12-0','text':'新名字 新岗位'}]])
 async def evaluate(session,expr):
  if expr.startswith('((mode)'):return {'moved':True,'end':False,'via':'container'}
  return next(pages)
 async def sleep(_):pass
 monkeypatch.setattr(bc,'refresh_chat_list',refresh);monkeypatch.setattr(bc,'evaluate',evaluate);monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 monkeypatch.setattr(bc,'_listed_identity',lambda row:(None,None))
 row={'chat_id':'12-0','text':'别的 名字'}
 with pytest.raises(bc.ChatSelectionUnavailable) as caught:
  await bc._identity_from_platform_row(NS(),row,'12-0','甲','岗位')
 assert caught.value.diagnostics['reason']=='list_identity_mismatch'


async def test_menu_is_scrolled_to_the_top_before_rows_are_read(monkeypatch):
 # 11-25 17:39–18:00 FDE交付工程师加入后，多名候选人主动打招呼一直没被处理：上一岗位刚打开 11-22 的老会话，
 # 虚拟列表停在下方，只渲染老会话行；顶部的新来信行不在 DOM 里，新岗位每轮读到的都是别的岗位的行。
 state={'top':False};order=[]
 async def observation(session):return NS(raw={'text':''})
 async def evaluate(session,expr):
  if expr==bc.ROWS_JS:
   order.append('rows')
   return [{'chat_id':'1-0','text':'新候选人 新岗位','unread':True}] if state['top'] else [{'chat_id':'9-0','text':'老候选人 老岗位','unread':False}]
  if expr==bc.LIST_SCROLL_JS.replace('MODE','"top"'):
   order.append('top');state['top']=True;return {'moved':True,'end':False,'via':'container'}
  return None
 async def no_sleep(*a):pass
 monkeypatch.setattr(bc,'_observation',observation);monkeypatch.setattr(bc,'evaluate',evaluate);monkeypatch.setattr(bc.asyncio,'sleep',no_sleep)
 rows=await bc.open_menu(NS(page=NS(url=bc.CHAT_URL)))
 assert order[0]=='top' and [r['chat_id'] for r in rows]==['1-0']


def _abort_world(monkeypatch,editor_after,*,fresh_fp='g',clear_raises=False,pre_send=None):
 # 11-27 10:28 赵清山：打完字发现候选人刚回消息，按设计中止；自己打的字不能留在输入框里。
 before={'fingerprint':'f','messages':[],'editor_count':1}
 box={'value':''}
 reads=iter([{**before,'valid':True},{**before,'fingerprint':fresh_fp,'valid':True,'editor_value':editor_after}])
 async def read(session,chat_id,receiver,job_title,**kw):
  try:data=next(reads)
  except StopIteration:data={**before,'valid':True,'editor_value':box['value']}
  if 'editor_value' in data and data is not None and data.get('fingerprint')==fresh_fp:box['value']=data['editor_value']
  return data
 async def observe(*a,**kw):return NS(elements=[NS(label='发送',raw={},index=3,tag='button')])
 class Editor:
  async def count(self):return 1
  async def inner_text(self):return ''
  async def fill(self,value,**kw):
   if clear_raises and value=='':raise RuntimeError('fill failed')
   box['value']=value
 async def act(kind,fn):await fn()
 clicks=[]
 async def click(index):clicks.append(index)
 monkeypatch.setattr(bc,'read_conversation',read);monkeypatch.setattr(bc,'_observation',observe)
 session=NS(page=NS(locator=lambda s:Editor()),_act=act,click=click)
 return session,before,box,clicks


async def test_reply_during_typing_clears_own_text_and_raises_aborted(monkeypatch):
 session,before,box,clicks=_abort_world(monkeypatch,'正文')
 with pytest.raises(bc.SendAborted) as caught:
  await bc.send_once(session,{'chat_id':'12-0','receiver':'甲','job_title':'岗位'},'正文',before)
 e=caught.value
 assert e.reason=='reply_during_typing' and e.typed and e.cleared and box['value']=='' and clicks==[]


async def test_abort_keeps_editor_when_text_differs(monkeypatch):
 session,before,box,clicks=_abort_world(monkeypatch,'正文\n')
 with pytest.raises(bc.SendAborted) as caught:
  await bc.send_once(session,{'chat_id':'12-0','receiver':'甲','job_title':'岗位'},'正文',before)
 assert caught.value.typed and caught.value.cleared is False and box['value']=='正文\n' and clicks==[]


async def test_abort_reports_not_cleared_when_clear_fails(monkeypatch):
 session,before,box,clicks=_abort_world(monkeypatch,'正文',clear_raises=True)
 with pytest.raises(bc.SendAborted) as caught:
  await bc.send_once(session,{'chat_id':'12-0','receiver':'甲','job_title':'岗位'},'正文',before)
 assert caught.value.cleared is False and box['value']=='正文' and clicks==[]


async def test_pre_send_refusal_clears_and_raises_aborted(monkeypatch):
 session,before,box,clicks=_abort_world(monkeypatch,'正文',fresh_fp='f')
 def refuse():raise SourcingError('岗位任务已暂停，未点击发送')
 with pytest.raises(bc.SendAborted) as caught:
  await bc.send_once(session,{'chat_id':'12-0','receiver':'甲','job_title':'岗位'},'正文',before,pre_send=refuse)
 assert caught.value.reason=='not_authorized' and caught.value.cleared and box['value']=='' and clicks==[]


async def test_reread_failure_after_typing_aborts_and_clears(monkeypatch):
 # 评审：打字后、点击前读取失败也一定没发出，同样删掉自己的字。
 session,before,box,clicks=_abort_world(monkeypatch,'正文',fresh_fp='f')
 calls=[]
 async def observe(*a,**kw):
  calls.append(1)
  if len(calls)>1:raise RuntimeError('observe failed')
  return NS(elements=[])
 monkeypatch.setattr(bc,'_observation',observe)
 class Editor:
  async def count(self):return 1
  async def inner_text(self):return ''
  async def fill(self,value,**kw):box['value']=value
 session.page=NS(locator=lambda s:Editor())
 with pytest.raises(bc.SendAborted) as caught:
  await bc.send_once(session,{'chat_id':'12-0','receiver':'甲','job_title':'岗位'},'正文',before)
 assert caught.value.reason=='reread_failed' and caught.value.cleared and clicks==[]


async def test_clear_uses_tidy_when_session_has_it(monkeypatch):
 # 评审：任务刚暂停时 _act 会拒绝操作；删自己的字走 _tidy（只在管理员接管时拒绝）。
 session,before,box,clicks=_abort_world(monkeypatch,'正文',fresh_fp='f')
 async def refuse_act(kind,fn):
  if box['value']:raise SourcingError('岗位任务已暂停，取消后续页面操作')
  await fn()
 tidy=[]
 async def tidy_act(kind,fn):tidy.append(kind);await fn()
 session._act=refuse_act;session._tidy=tidy_act
 def refuse():raise SourcingError('岗位任务已暂停，未点击发送')
 with pytest.raises(bc.SendAborted) as caught:
  await bc.send_once(session,{'chat_id':'12-0','receiver':'甲','job_title':'岗位'},'正文',before,pre_send=refuse)
 assert caught.value.cleared and tidy==['type'] and box['value']==''


def test_identity_reader_reports_header_job_field():
 # 11-27 旧 QE 岗位撤下后约 7 条旧会话都报“详情头部未匹配目标岗位”：诊断里要看得到头部实际写的沟通职位。
 assert 'header_jobs' in bc.IDENTITY_READER_JS


async def test_header_job_mismatch_reports_observed_job_field(monkeypatch):
 async def evaluate(*a):return {'valid':False,'reason':'会话收件人或岗位未核实','reason_code':'header_job_unverified',
                               'evidence':{'header_jobs':['QE工程师（已关闭）'],'header_candidates':1}}
 monkeypatch.setattr(bc,'evaluate',evaluate)
 with pytest.raises(bc.ChatSelectionUnavailable) as caught:await bc.read_conversation(object(),'12-0','甲','QE工程师')
 assert caught.value.diagnostics['header_jobs']==['QE工程师（已关闭）']


async def test_chat_menu_check_stops_on_platform_risk_notice_and_keeps_captcha_as_verification():
 # 11-28 第一批 D。诊断：频繁提示消失后照常继续。沟通页检查命中风险提示时抛 PlatformRiskNotice（任务即停），不再混成“平台出现校验”。
 from cloakup.access import PlatformRiskNotice
 def session(**raw):
  async def observe(*a,**kw):return NS(url='https://www.zhipin.com/web/chat/index',elements=[],raw=raw)
  return NS(page=NS(url='https://www.zhipin.com/web/chat/index'),observe=observe)
 with pytest.raises(PlatformRiskNotice) as caught:await bc._checked_menu(session(risk_notice='账号存在异常'))
 assert caught.value.notice=='账号存在异常' and not isinstance(caught.value,SourcingError)
 with pytest.raises(SourcingError,match='平台出现校验'):await bc._checked_menu(session(challenge=['captcha'],text=''))


def test_recovery_guard_reports_risk_notice_apart_from_captcha():
 # 11-28 第一批 D 修正轮 1：沟通页恢复核验不再把风险提示当成“平台要求验证”
 from cloakup.access import RISK_NOTICES
 challenge=bc.RECOVERY_GUARD_JS.split('challenge:')[1]
 assert all(t not in challenge for t in RISK_NOTICES) and 'risk_notice:' in bc.RECOVERY_GUARD_JS
 assert not bc._unrendered({'risk_notice':'操作过于频繁','editor_count':0,'chat_rows':0})


async def test_each_programmatic_list_scroll_step_spends_the_page_budget(monkeypatch):
 # 11-28 第二批 D（11-27 9 点一小时 404 次操作）：程序滚动列表绕过了 _act 的节奏和计数。现在每滚一段计 1 次，预算用完就不再滚。
 async def sleep(_):pass
 monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 spent=[]
 session=NS(spend_page_action=lambda kind,**kw:spent.append(kind))
 seen=iter([False,False,True])
 scrolled=[]
 async def scroll(mode):scrolled.append(mode);return {'end':False}
 async def found():return next(seen)
 assert await bc._reveal(scroll,found,session)==(True,False)
 assert spent==['scroll','scroll_down','scroll_down'] and len(scrolled)==3  # 12-24：往下滚单独记类型，低速期按它限制
 class Exhausted(SourcingError):pass
 def refuse(kind,**kw):raise Exhausted('本小时页面操作已达上限')
 scrolled.clear()
 with pytest.raises(Exhausted):await bc._reveal(scroll,found,NS(spend_page_action=refuse))
 assert not scrolled


async def test_page_budget_refusal_before_typing_or_clicking_send_is_a_clean_abort(monkeypatch):
 # 11-28 第二批 D：页面预算在打字或点发送前用完，_act 根本没执行这一步，消息一定没发出。原来会落到“回执未知”；改为点发送前中止（删掉自己打的字）。
 from cloakup.account_execution import ActionBudgetExhausted
 session,before,box,clicks=_abort_world(monkeypatch,'正文',fresh_fp='f')
 async def refuse_type(kind,fn):raise ActionBudgetExhausted('hour',9e9)
 typing=NS(**{**vars(session),'_act':refuse_type})
 with pytest.raises(bc.SendAborted) as caught:
  await bc.send_once(typing,{'chat_id':'12-0','receiver':'甲','job_title':'岗位'},'正文',before)
 assert caught.value.reason=='action_budget' and not caught.value.typed and box['value']=='' and clicks==[]
 session,before,box,clicks=_abort_world(monkeypatch,'正文',fresh_fp='f')
 async def refuse_click(index):raise ActionBudgetExhausted('hour',9e9)
 session.click=refuse_click
 with pytest.raises(bc.SendAborted) as caught:
  await bc.send_once(session,{'chat_id':'12-0','receiver':'甲','job_title':'岗位'},'正文',before)
 assert caught.value.reason=='action_budget' and caught.value.typed and caught.value.cleared and box['value']==''


async def test_send_needs_room_for_typing_and_clicking_before_it_types(monkeypatch):
 # 11-28 二批终审：页面预算只剩 1 次时原来会照常输入，再在授权核对处中止并记成 not_authorized。现在不够输入加点发送两次就不输入，记 action_budget。
 session,before,box,clicks=_abort_world(monkeypatch,'正文',fresh_fp='f')
 asked=[];session.page_budget_headroom=lambda need:asked.append(need) or False
 with pytest.raises(bc.SendAborted) as caught:
  await bc.send_once(session,{'chat_id':'12-0','receiver':'甲','job_title':'岗位'},'正文',before)
 assert caught.value.reason=='action_budget' and not caught.value.typed and box['value']=='' and clicks==[] and asked==[2]


async def test_pre_send_refusal_after_typing_used_the_last_action_is_labelled_action_budget(monkeypatch):
 # 11-28 二批终审：输入用掉最后一次预算，授权核对（can_send 含预算）拒绝时按预算中止，不记成 not_authorized。
 session,before,box,clicks=_abort_world(monkeypatch,'正文',fresh_fp='f')
 left={'n':2}
 async def act(kind,fn):left['n']-=1;await fn()
 session._act=act;session.page_budget_headroom=lambda need:left['n']>=need
 def refuse():raise SourcingError('岗位任务已暂停，未点击发送')
 with pytest.raises(bc.SendAborted) as caught:
  await bc.send_once(session,{'chat_id':'12-0','receiver':'甲','job_title':'岗位'},'正文',before,pre_send=lambda:(left.update(n=0),refuse()))
 assert caught.value.reason=='action_budget' and caught.value.typed and clicks==[]


# ---- 11-28 第三批 A/B：一轮只读一次列表、滚动只做一遍 ----

def _list_world(monkeypatch,pages,*,end_at=None):
 """虚拟列表：pages[i] 是滚到第 i 屏时 DOM 里的行；记录每次读行和每次滚动。"""
 state={'pos':0};log=[]
 end_at=len(pages)-1 if end_at is None else end_at
 async def observation(session):return NS(raw={'text':''})
 async def evaluate(session,expr):
  if expr==bc.ROWS_JS:log.append('rows');return [dict(r) for r in pages[min(state['pos'],len(pages)-1)]]
  if expr.startswith('((mode)'):
   mode=expr.rsplit('(',1)[1].rstrip(')')
   if mode=='"top"':state['pos']=0
   elif mode=='"next"':state['pos']+=1
   else:state['pos']=int(mode)//100
   log.append(('scroll',mode));return {'moved':True,'end':state['pos']>=end_at,'via':'container','pos':state['pos']*100}
  return None
 async def sleep(_):pass
 monkeypatch.setattr(bc,'_observation',observation);monkeypatch.setattr(bc,'evaluate',evaluate);monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 return state,log


async def test_four_jobs_in_one_round_read_and_scroll_the_shared_list_once(monkeypatch):
 # 11-28 诊断：4 个岗位各扫一遍同一份列表（约每 120 秒一轮），各自从顶部滚出自己要的会话。
 # 现在一轮只读一次列表，各岗位要滚出来的会话合并成一张清单滚一遍。
 pages=[[{'chat_id':'1-0','text':'甲 岗位一'},{'chat_id':'2-0','text':'乙 岗位二'}],[{'chat_id':'31-0','text':'丙 岗位一'}],[{'chat_id':'32-0','text':'丁 岗位二'}],[]]
 state,log=_list_world(monkeypatch,pages)
 session=NS(page=NS(url=bc.CHAT_URL))
 bc.begin_list_round(session,1,['31-0','32-0'])
 results=[]
 for wanted in (['31-0'],['32-0'],[],[]):
  rows=await bc.open_menu(session)
  results.append([r['chat_id'] for r in await bc.include_chat_rows(session,rows,wanted)])
 assert log.count('rows')==1+2  # 顶部一次 + 两屏各一次
 assert [e for e in log if e!='rows']==[('scroll','"top"'),('scroll','"next"'),('scroll','"next"')]
 assert '31-0' in results[0] and '32-0' in results[1] and results[2]==results[3]==['1-0','2-0']


async def test_target_outside_the_round_list_is_scanned_once_for_what_is_still_missing(monkeypatch):
 # 本轮中途新出现的目标（不在开轮清单里）只为它再滚一次；已扫过的不再重扫。
 pages=[[{'chat_id':'1-0','text':'甲'}],[{'chat_id':'31-0','text':'丙'}],[{'chat_id':'33-0','text':'戊'}]]
 state,log=_list_world(monkeypatch,pages)
 session=NS(page=NS(url=bc.CHAT_URL))
 bc.begin_list_round(session,1,['31-0'])
 rows=await bc.open_menu(session)
 await bc.include_chat_rows(session,rows,['31-0'])
 scrolls=len([e for e in log if e!='rows'])
 rows=await bc.open_menu(session)
 assert '33-0' in [r['chat_id'] for r in await bc.include_chat_rows(session,rows,['31-0','33-0'])]
 assert len([e for e in log if e!='rows'])>scrolls
 scrolls=len([e for e in log if e!='rows'])
 await bc.include_chat_rows(session,await bc.open_menu(session),['31-0','33-0'])
 assert len([e for e in log if e!='rows'])==scrolls


async def test_open_conversation_reuses_the_found_row_and_still_verifies_on_the_page(monkeypatch):
 # 11-28 诊断：一次重查里 include_chat_rows、open_conversation、select_chat_row 各自从顶部重滚。
 # 同一轮已找到的行直接复用，不再从顶部滚；打开后的身份核验仍逐条在页面上读。
 pages=[[{'chat_id':'1-0','text':'甲 岗位'}],[{'chat_id':'12-0','text':'乙 岗位','receiver':'乙','job_title':'岗位'}],[]]
 state,log=_list_world(monkeypatch,pages)
 session=NS(page=NS(url=bc.CHAT_URL))
 bc.begin_list_round(session,1,['12-0'])
 await bc.include_chat_rows(session,await bc.open_menu(session),['12-0'])
 log.clear();reads=[];selected=[]
 async def read(session,chat_id,receiver,job_title,**kw):reads.append(chat_id);return {'valid':len(reads)>1}
 async def select(session,chat_id):selected.append(chat_id)
 monkeypatch.setattr(bc,'read_conversation',read);monkeypatch.setattr(bc,'select_chat_row',select)
 assert (await bc.open_conversation(session,'12-0','乙','岗位'))['valid']
 assert log==[] and selected==['12-0'] and len(reads)>=2


async def test_select_row_jumps_to_the_known_position_instead_of_scanning_from_top(monkeypatch):
 counts=iter([0,1]);scrolls=[];clicked=[]
 class Locator:
  async def count(self):return next(counts)
  async def click(self,**kw):clicked.append(kw)
 async def evaluate(page,expr):
  if expr.startswith('((mode)'):scrolls.append(expr.rsplit('(',1)[1].rstrip(')'));return {'moved':True,'end':False,'pos':300}
  if 'elementFromPoint' in expr:return {'x':10,'y':10}
 async def act(kind,fn):return await fn()
 async def sleep(_):pass
 monkeypatch.setattr(bc,'_bound_read',evaluate);monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 page=NS(url=bc.CHAT_URL,locator=lambda s:Locator())
 session=NS(page=page,_act=act)
 bc.begin_list_round(session,1,[])
 bc._chat_round(session).update(rows=[],page=page,url=page.url,epoch=0,positions={'12-0':300})
 await bc.select_chat_row(session,'12-0')
 assert scrolls==['300'] and clicked


async def test_round_list_is_dropped_after_send_navigation_or_reload(monkeypatch):
 pages=[[{'chat_id':'1-0','text':'甲'}]]
 state,log=_list_world(monkeypatch,pages)
 page=NS(url=bc.CHAT_URL);session=NS(page=page)
 bc.begin_list_round(session,1,[])
 await bc.open_menu(session);await bc.open_menu(session)
 assert log.count('rows')==1
 bc.list_changed(session,'send')  # 发送后列表顺序会变
 await bc.open_menu(session)
 assert log.count('rows')==2
 page.url=bc.CHAT_URL+'?x=1'  # 页面跳转过
 await bc.open_menu(session)
 assert log.count('rows')==3
 session.page=NS(url=bc.CHAT_URL)  # 换了标签页
 await bc.open_menu(session)
 assert log.count('rows')==4
 bc.end_list_round(session)  # 轮次结束：其他调用照旧每次读
 await bc.open_menu(session);await bc.open_menu(session)
 assert log.count('rows')==6


async def test_send_and_reload_mark_the_round_list_stale(monkeypatch):
 before={'fingerprint':'f','messages':[],'editor_count':1}
 reads=iter([{**before,'valid':True},{**before,'valid':True,'editor_value':'正文'},
             {'valid':True,'fingerprint':'g','messages':[{'external_id':'m9','direction':'out','text':'正文','status':'delivered'}]}])
 async def read(session,chat_id,receiver,job_title,**kw):return next(reads)
 async def observe(*a,**kw):return NS(elements=[NS(label='发送',raw={},index=3,tag='button')])
 async def sleep(_):pass
 class Editor:
  async def count(self):return 1
  async def inner_text(self):return ''
  async def fill(self,*a,**kw):pass
 async def act(kind,fn):await fn()
 stale=[]
 async def click(index):stale.append(bc._chat_round(session)['rows'] is None)
 monkeypatch.setattr(bc,'read_conversation',read);monkeypatch.setattr(bc,'_observation',observe);monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 session=NS(page=NS(url=bc.CHAT_URL,locator=lambda s:Editor()),_act=act,click=click)
 bc.begin_list_round(session,1,[]);bc._chat_round(session).update(rows=[{'chat_id':'1-0'}],page=session.page,url=bc.CHAT_URL,epoch=0)
 await bc.send_once(session,{'chat_id':'12-0','receiver':'甲','job_title':'岗位'},'正文',before)
 assert stale==[True]
 async def goto(url,**kw):page.url=url
 page=NS(url=bc.CHAT_URL,goto=goto)
 async def bound(page,expr):return dict(EMPTY_EDITOR)
 async def rows(session,expr):return []
 monkeypatch.setattr(bc,'_bound_read',bound);monkeypatch.setattr(bc,'evaluate',rows);monkeypatch.setattr('cloakup.pacing.lognormal',lambda *a:0)
 session=NS(page=page,_act=act)
 bc.begin_list_round(session,1,[]);bc._chat_round(session).update(rows=[{'chat_id':'1-0'}],page=page,url=bc.CHAT_URL,epoch=0)
 await bc.refresh_chat_list(session)
 assert bc._chat_round(session)['rows'] is None


async def test_each_reveal_step_goes_through_pacing_and_stops_at_20(monkeypatch):
 # 11-28 诊断：一次扫描最多 40 步、固定 0.3 秒一跳，不走节奏控制。现在最多 20 步，每步先走会话的节奏器并计入页面操作预算。
 assert bc.LIST_REVEAL_STEPS==20
 sleeps=[]
 async def sleep(s):sleeps.append(s)
 monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 paced=[];spent=[]
 class Pacer:
  async def before_action(self,kind):paced.append(kind)
  def mark_action(self):paced.append('mark')
 session=NS(pacer=Pacer(),spend_page_action=lambda kind,**kw:spent.append(kind))
 async def scroll(mode):return {'end':False}
 async def never():return False
 assert await bc._reveal(scroll,never,session)==(False,False)
 assert spent==['scroll']+['scroll_down']*19 and paced==['scroll','mark']*20
 assert .3 not in sleeps and all(s<=1.0 for s in sleeps)


async def test_second_list_mismatch_same_day_is_set_aside_without_reload(monkeypatch):
 # 11-28 第三批 C：同一条会话列表行和本地对不上，每次进来都整页重载沟通页；当天第二次对不上按单条问题放下，不再重载。
 page=NS(url=bc.CHAT_URL)
 async def menu(session):return [{'chat_id':'12-0','text':'旧列表'}]
 monkeypatch.setattr(bc,'open_menu',menu)
 monkeypatch.setattr(bc,'refresh_chat_list',lambda *a:pytest.fail('当天已重载过的会话不能再整页重载'))
 monkeypatch.setattr(bc,'select_chat_row',lambda *a:pytest.fail('对不上时不能点击'))
 asked=[]
 with pytest.raises(bc.ChatSelectionUnavailable) as caught:
  await bc.open_conversation(NS(page=page),'12-0','甲','岗位',reload_gate=lambda chat_id:asked.append(chat_id) or False)
 assert asked==['12-0']
 assert caught.value.diagnostics['reason']=='list_identity_mismatch' and caught.value.diagnostics['reload_skipped'] is True
 from cloakup.sourcing import classify
 assert classify(caught.value)==('item','identity_mismatch')
 # 放下走的是第一批的单条隔离（放下与退避），不暂停整单。
 from cloakup.selection_recovery import ISOLATABLE_REASONS
 assert 'list_identity_mismatch' in ISOLATABLE_REASONS


async def test_first_list_mismatch_of_the_day_still_reloads_once(monkeypatch):
 # 11-28 第三批 C：当天第一次对不上照旧整页重载一次再核对。
 calls=[]
 async def menu(session):return [{'chat_id':'12-0','text':'旧列表'}]
 async def refresh(session):calls.append('refresh');return [{'chat_id':'12-0','text':'甲 岗位'}]
 async def read(*a,**k):return {'valid':True}
 monkeypatch.setattr(bc,'open_menu',menu);monkeypatch.setattr(bc,'refresh_chat_list',refresh);monkeypatch.setattr(bc,'read_conversation',read)
 assert (await bc.open_conversation(NS(page=NS(url=bc.CHAT_URL)),'12-0','甲','岗位',reload_gate=lambda chat_id:True))['valid']
 assert calls==['refresh']


def test_daily_reload_gate_allows_one_reload_per_chat_per_day_and_survives_restart(tmp_path):
 # 11-28 第三批 C：每条会话每个本地日最多整页重载一次；记录在数据库里，重启后仍有效；次日再允许一次。
 from cloakup.storage import Database
 day={'v':'2026-11-28'}
 gate=bc.daily_reload_gate(Database(tmp_path),today=lambda:day['v'])
 assert gate('12-0') is True and gate('12-0') is True  # 只查不记（11-28 三批终审）
 gate.consume('12-0');assert gate('12-0') is False
 assert gate('13-0') is True  # 另一条会话互不影响
 restarted=bc.daily_reload_gate(Database(tmp_path),today=lambda:day['v'])
 assert restarted('12-0') is False
 day['v']='2026-11-29'
 assert restarted('12-0') is True
 restarted.consume('12-0');assert restarted('12-0') is False


def _reload_world(monkeypatch,editor,act_error=None):
 # 11-28 三批终审：真实 refresh_chat_list 的守卫与导航，配一个持久闸门，用来核对“只有真正整页重载才消耗当天的一次”。
 calls=[]
 async def menu(session):return [{'chat_id':'12-0','text':'旧列表'}]
 async def goto(url,**kw):calls.append('goto');page.url=url
 page=NS(url=bc.CHAT_URL,goto=goto)
 async def bound(page,expr):return dict(editor)
 async def rows(session,expr):return [{'chat_id':'12-0','text':'甲 岗位'}]
 async def read(*a,**k):return {'valid':True}
 async def act(kind,fn):
  if act_error:raise act_error
  await fn()
 monkeypatch.setattr(bc,'open_menu',menu);monkeypatch.setattr(bc,'_bound_read',bound);monkeypatch.setattr(bc,'evaluate',rows)
 monkeypatch.setattr(bc,'read_conversation',read);monkeypatch.setattr('cloakup.pacing.lognormal',lambda *a:0)
 async def sleep(_):return None
 monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 return NS(page=page,_act=act),calls


async def test_guard_refusal_does_not_consume_the_daily_reload(monkeypatch,tmp_path):
 # 11-28 三批终审：闸门在守卫之前就记下“今天已重载”，守卫因草稿拒绝、根本没重载，这条会话当天就被放下。只有真正整页重载才消耗。
 from cloakup.storage import Database
 db=Database(tmp_path);gate=bc.daily_reload_gate(db,today=lambda:'2026-11-28')
 session,calls=_reload_world(monkeypatch,{**EMPTY_EDITOR,'has_draft':True})
 with pytest.raises(bc.ChatSelectionUnavailable) as caught:await bc.open_conversation(session,'12-0','甲','岗位',reload_gate=gate)
 assert caught.value.diagnostics['reason']=='draft_present' and calls==[]
 with pytest.raises(FileNotFoundError):db.get(bc.RELOAD_KIND,'12-0')
 session,calls=_reload_world(monkeypatch,EMPTY_EDITOR)
 assert (await bc.open_conversation(session,'12-0','甲','岗位',reload_gate=gate))['valid'] and calls==['goto']
 assert db.get(bc.RELOAD_KIND,'12-0')['day']=='2026-11-28'


async def test_budget_refusal_does_not_consume_the_daily_reload(monkeypatch,tmp_path):
 # 11-28 三批终审：页面操作预算拒绝时没有导航，不能记下“今天已重载”。
 from cloakup.storage import Database
 from cloakup.account_execution import ActionBudgetExhausted
 db=Database(tmp_path);gate=bc.daily_reload_gate(db,today=lambda:'2026-11-28')
 session,calls=_reload_world(monkeypatch,EMPTY_EDITOR,act_error=ActionBudgetExhausted('hour',0))
 with pytest.raises(ActionBudgetExhausted):await bc.open_conversation(session,'12-0','甲','岗位',reload_gate=gate)
 assert calls==[]
 with pytest.raises(FileNotFoundError):db.get(bc.RELOAD_KIND,'12-0')


async def test_successful_reload_consumes_the_daily_reload(monkeypatch,tmp_path):
 # 11-28 三批终审：真正整页重载后记下当天一次；同日再对不上不再重载。
 from cloakup.storage import Database
 db=Database(tmp_path);gate=bc.daily_reload_gate(db,today=lambda:'2026-11-28')
 session,calls=_reload_world(monkeypatch,EMPTY_EDITOR)
 assert (await bc.open_conversation(session,'12-0','甲','岗位',reload_gate=gate))['valid'] and calls==['goto']
 session,calls=_reload_world(monkeypatch,EMPTY_EDITOR)
 with pytest.raises(bc.ChatSelectionUnavailable) as caught:await bc.open_conversation(session,'12-0','甲','岗位',reload_gate=gate)
 assert caught.value.diagnostics['reload_skipped'] is True and calls==[]


async def test_scanned_shortcut_never_declares_the_chat_gone(monkeypatch):
 # 11-28 三批终审：本轮已为它滚过一遍的短路只用缓存，不能带上整轮的 list_end 断定会话已不在列表里。
 async def menu(session):return [{'chat_id':'1-0','text':'别人'}]
 monkeypatch.setattr(bc,'open_menu',menu)
 session=NS(page=NS(url=bc.CHAT_URL))
 monkeypatch.setattr(bc,'_known_row',lambda *a:None)
 monkeypatch.setattr(bc,'_fresh_round',lambda s:{'scanned':{'12-0'},'list_end':True})
 with pytest.raises(bc.ChatSelectionUnavailable) as caught:await bc.open_conversation(session,'12-0','甲','岗位')
 assert caught.value.diagnostics['reason']=='target_row_missing' and caught.value.diagnostics['list_end'] is False


async def test_recovery_spends_no_navigation_when_it_does_not_reload(monkeypatch):
 # 11-28 警告后降强度 Fix round 1：已经在沟通页时恢复不整页刷新，却照样按 navigate 计一次整页跳转（每小时只有 6 次）。
 # 不刷新就不占整页跳转：按一次普通页面操作（recheck）计；不在沟通页、真要打开沟通页时才是 navigate。
 async def no_sleep(_):pass
 monkeypatch.setattr(bc.asyncio,'sleep',no_sleep)
 session,calls=recovery_session([EMPTY_EDITOR,EMPTY_EDITOR]);kinds=[]
 async def act(kind,fn):kinds.append(kind);await fn()
 session._act=act
 assert await bc.recover_chat_selection(session)=={'status':'recovered','page_reloaded':False}
 assert kinds==['recheck'] and 'reload' not in calls


async def test_recovery_never_navigates_uncounted_when_the_page_left_chat_during_the_pause(monkeypatch):
 # 11-29 Fix round 2（M2，复核结论）：按 recheck 还是 navigate 计数是在节奏停顿之前定的，担心停顿期间页面离开沟通页后，动作里的 goto 只按普通操作计。
 # 实际走不到：停顿后的 guard 先看页面，不在沟通页就按 page_changed 交回（不跳转），goto 那一支到不了。这里把这一点固定下来：不跳转、只计一次普通操作。
 async def no_sleep(_):pass
 monkeypatch.setattr(bc.asyncio,'sleep',no_sleep)
 session,calls=recovery_session([EMPTY_EDITOR,EMPTY_EDITOR]);kinds=[]
 async def act(kind,fn):
  kinds.append(kind);session.page.url='https://www.zhipin.com/web/chat/recommend'  # 停顿期间页面被带离沟通页
  await fn()
 session._act=act
 result=await bc.recover_chat_selection(session)
 assert (result['status'],result['reason'],result['page_reloaded'])==('blocked','page_changed',False)
 assert kinds==['recheck'] and 'reload' not in calls


def test_import_mismatch_only_for_one_readable_other_job_12_10():
    # 12-10 现场的头部证据：header_jobs 里第一项是标签“沟通职位”本身，第二项才是职位。
    from cloakup import boss_chat as bc
    def error(jobs, reason='header_job_unverified', selected=1):
        e = bc.ChatSelectionUnavailable('x', stage='verify_identity', reason=reason)
        e.diagnostics['identity_evidence'] = {'evidence': {'selected_rows': selected, 'target_row_present': True, 'header_jobs': jobs}}
        return e
    assert bc.import_mismatch(error(['沟通职位', '岗位b']), '岗位B') == '岗位b'
    assert bc.import_mismatch(error(['沟通职位', '岗位 B']), '岗位B') is None
    assert bc.import_mismatch(error(['沟通职位']), '岗位B') is None and bc.import_mismatch(error(['岗位A', '岗位C']), '岗位B') is None
    assert bc.import_mismatch(error(['岗位A'], reason='detail_not_open'), '岗位B') is None and bc.import_mismatch(error(['岗位A'], selected=0), '岗位B') is None


def test_import_gate_days_tries_and_streak_12_10(tmp_path):
    from cloakup import boss_chat as bc
    from cloakup.storage import Database
    day = ['d1']; db = Database(tmp_path); gate = bc.import_gate(db, today=lambda: day[0], previous_day=lambda: {'d2': 'd1', 'd3': 'd2', 'd5': 'd4'}.get(day[0]))
    assert gate('1-0', '岗位A')
    gate.note('1-0', ''); assert gate('1-0', '岗位A')            # 认不出：当天还能再试一次
    gate.note('1-0', ''); assert not gate('1-0', '岗位A')        # 两次后今天不再点开
    gate.note('2-0', '岗位B'); assert not gate('2-0', '岗位A') and gate('2-0', '岗位B')
    day[0] = 'd2'; assert gate('1-0', '岗位A') and gate('2-0', '岗位A')
    gate.note('1-0', ''); assert db.get(bc.IMPORT_SKIP_KIND, '1-0')['streak'] == 2 and bc.unreadable_streaks(db, today=lambda: 'd2') == 1
    gate.note('2-0', ''); assert db.get(bc.IMPORT_SKIP_KIND, '2-0')['streak'] == 1   # 昨天是“别的职位”，不算连续认不出
    day[0] = 'd5'; gate.note('1-0', ''); assert db.get(bc.IMPORT_SKIP_KIND, '1-0')['streak'] == 1   # 中间隔了天，重新数
    gate.clear('1-0'); assert gate('1-0', '岗位A') and bc.unreadable_streaks(db, today=lambda: 'd5') == 0


@pytest.mark.parametrize('second,ok',[({'valid':True,'fingerprint':'f','messages':[{'direction':'in','text':'在','timestamp':'10:00','attachment':None,'status':None,'platform_id':'m1'}]},True),({'valid':False,'reason_code':'target_row_missing','reason':'会话收件人或岗位未核实'},False)])
async def test_required_read_scrolls_list_to_top_once_when_the_row_left_the_list_12_10(monkeypatch,second,ok):
 # 12-10 15:03 现场：刚发完消息这条会话跳到列表顶部、被虚拟滚动移出页面，紧接着的身份核对报“列表里找不到原目标会话”，整个岗位进恢复。
 # 现在：把列表滚回顶部重读一次（只滚一次、计页面操作）；仍找不到才抛出，并带上会话编号。别的原因不滚。
 reads=iter([{'valid':False,'reason_code':'target_row_missing','reason':'会话收件人或岗位未核实'},second]);calls=[];spent=[]
 async def evaluate(session,expr):
  if '"top"' in expr:calls.append('top');return None
  calls.append('read');return next(reads)
 async def sleep(_):pass
 monkeypatch.setattr(bc,'evaluate',evaluate);monkeypatch.setattr(bc.asyncio,'sleep',sleep)
 session=NS(spend_page_action=lambda kind,**kw:spent.append((kind,kw)))
 if ok:
  data=await bc.read_conversation(session,'12-0','甲','岗位')
  assert data['valid'] and calls==['read','top','read'] and spent==[('scroll',{})]
 else:
  with pytest.raises(bc.ChatSelectionUnavailable) as caught:await bc.read_conversation(session,'12-0','甲','岗位')
  assert caught.value.chat_id=='12-0' and caught.value.diagnostics['reason']=='target_row_missing' and calls==['read','top','read']


async def test_required_read_does_not_scroll_for_other_identity_problems_12_10(monkeypatch):
 calls=[]
 async def evaluate(session,expr):calls.append(expr);return {'valid':False,'reason_code':'header_name_unverified','reason':'会话收件人或岗位未核实'}
 monkeypatch.setattr(bc,'evaluate',evaluate)
 with pytest.raises(bc.ChatSelectionUnavailable):await bc.read_conversation(NS(),'12-0','甲','岗位')
 assert len(calls)==1


def test_importable_goes_by_the_job_shown_on_the_row_12_10():
 # 12-10 现场：两个岗位名只差大小写，行上的职位是另一个岗位，但行文字别处（招呼语预览）含本岗位名，本岗位每天把对方的会话各点开一次再放下（当天 3 次）。
 # 行上读得出职位时按职位名全等认领（与打开后的身份核验同一口径，只去空白）；读不出才按行文字里有没有岗位名。
 case={'job':{'label':'岗位甲'}}
 assert bc.importable(case,{'text':'某人 岗位甲 你好','job_title':'岗位甲'})
 assert bc.importable(case,{'text':'某人 岗位甲 你好','job_title':' 岗位 甲 '})
 assert not bc.importable(case,{'text':'某人 岗位乙 我们在招岗位甲','job_title':'岗位乙'})
 assert not bc.importable({'job':{'label':'Ab岗位'}},{'text':'某人 ab岗位 Ab岗位','job_title':'ab岗位'})
 assert bc.importable(case,{'text':'某人 岗位甲 你好'}) and bc.importable(case,{'text':'某人 岗位甲 你好','job_title':''})
 assert not bc.importable(case,{'text':'某人 岗位乙 你好','job_title':None})


def _typing_world(monkeypatch,left,error,*,read_fails=False):
 # 12-23 17:40 候选人 53（236 字的回复）、12-21 17:42 候选人 19：打字阶段超时，没有点“发送”，却记成了回执不明，再也不重发、不回复。
 session,before,box,clicks=_abort_world(monkeypatch,'正文',fresh_fp='f')
 reads=[]
 async def read(*a,**kw):
  reads.append(1)
  if len(reads)>1 and read_fails:raise RuntimeError('page gone')
  return {**before,'valid':True,'editor_value':box['value']}
 monkeypatch.setattr(bc,'read_conversation',read)
 async def act(kind,fn):
  if box['value']:return await fn()
  box['value']=left;raise error
 session._act=act
 return session,before,box,clicks


async def _typed(session,before,text='第一段正文，第二段正文'):
 with pytest.raises(bc.SendAborted) as caught:
  await bc.send_once(session,{'chat_id':'12-0','receiver':'甲','job_title':'岗位'},text,before)
 return caught.value


@pytest.mark.parametrize('left',['第一段正','第一段x','第一段正文，第二段正文'])
async def test_typing_timeout_is_not_sent_and_own_partial_text_is_removed_12_23(monkeypatch,left):
 session,before,box,clicks=_typing_world(monkeypatch,left,TimeoutError())
 e=await _typed(session,before)
 assert (e.reason,e.typed,e.cleared)==('typing_failed',True,True) and box['value']=='' and clicks==[]
 assert isinstance(e.__cause__,TimeoutError)


async def test_typing_timeout_before_the_first_key_leaves_nothing_12_21(monkeypatch):
 session,before,box,clicks=_typing_world(monkeypatch,'',RuntimeError('Locator.fill: Timeout 20000ms exceeded.'))
 e=await _typed(session,before)
 assert (e.reason,e.typed,e.cleared)==('typing_failed',False,False) and clicks==[]


async def test_typing_timeout_keeps_text_that_is_not_ours_12_23(monkeypatch):
 session,before,box,clicks=_typing_world(monkeypatch,'顾问自己写的话',TimeoutError())
 e=await _typed(session,before)
 assert (e.typed,e.cleared)==(True,False) and box['value']=='顾问自己写的话' and clicks==[]
 session,before,box,clicks=_typing_world(monkeypatch,'第一段正',TimeoutError(),read_fails=True)
 e=await _typed(session,before)
 assert (e.reason,e.typed,e.cleared)==('typing_failed',True,False) and box['value']=='第一段正' and clicks==[]


async def test_refused_typing_does_not_touch_the_page_12_23(monkeypatch):
 # 任务暂停、登录、验证、风险提示时 _act 拒绝输入：同样没发出，但不再去动页面，也不算输入失败。
 session,before,box,clicks=_typing_world(monkeypatch,'第一段正',SourcingError('岗位任务已暂停'))
 e=await _typed(session,before)
 assert (e.reason,e.typed,e.cleared)==('not_authorized',True,False) and box['value']=='第一段正' and clicks==[]


async def test_error_after_clicking_send_is_still_unknown_12_23(monkeypatch):
 session,before,box,clicks=_abort_world(monkeypatch,'正文',fresh_fp='f')
 async def click(index):clicks.append(index);raise TimeoutError()
 session.click=click
 with pytest.raises(TimeoutError):await bc.send_once(session,{'chat_id':'12-0','receiver':'甲','job_title':'岗位'},'正文',before)
 assert clicks==[3]
