from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from cloakup.browser_diagnostics import inspect


async def test_diagnostics_are_read_only_and_strip_frame_identifiers():
 cdp=NS(send=AsyncMock(side_effect=[{'frameTree':{'frame':{'id':'PRIVATE','url':'PRIVATE'}}},{'result':{'value':{'ready':'complete','rows':7,'editors':0}}}]),detach=AsyncMock())
 world=NS(evaluate=AsyncMock(return_value={'ready':'complete','rows':7}),invalidate=lambda:None)
 page=NS(url='https://www.zhipin.com/web/chat/index',_stealth_world=world)
 session=NS(context=NS(pages=[page],new_cdp_session=AsyncMock(return_value=cdp)))
 manager=NS(definitions=NS(get=lambda _: {'config':{'engine':'boss_sourcing'}}),boss_session=session,browser_alive=lambda _:True)
 result=await inspect(manager,'task')
 assert all(p['ok'] for p in result['probes'])
 assert 'PRIVATE' not in str(result)
 assert [c.args[0] for c in cdp.send.call_args_list]==['Page.getFrameTree','Runtime.evaluate']
 cdp.detach.assert_awaited_once()


async def test_diagnostics_recreate_only_failed_cloak_world():
 calls=[]
 world=NS(evaluate=AsyncMock(side_effect=[1,{'ready':'complete'},{'header_found':False},TimeoutError(),{'ready':'complete'}]),invalidate=lambda:calls.append('invalidate'))
 page=NS(url='https://www.zhipin.com/web/chat/index',_stealth_world=world)
 session=NS(context=NS(pages=[page],new_cdp_session=AsyncMock(side_effect=TimeoutError())))
 manager=NS(definitions=NS(get=lambda _: {'config':{'engine':'boss_sourcing'}}),boss_session=session,browser_alive=lambda _:True)
 result=await inspect(manager,'task')
 assert result['probes'][-1]['name']=='cloak_world_recreated_dom' and result['probes'][-1]['ok']
 assert calls==['invalidate']


async def test_ambiguous_browser_stays_untouched():
 page=NS(url='https://www.zhipin.com/web/chat/index')
 context=NS(pages=[page,page],new_cdp_session=AsyncMock())
 manager=NS(definitions=NS(get=lambda _: {'config':{'engine':'boss_sourcing'}}),boss_session=NS(context=context),browser_alive=lambda _:True)
 result=await inspect(manager,'task')
 assert result['reason']=='chat_page_ambiguous'
 context.new_cdp_session.assert_not_awaited()


async def test_selection_probe_uses_local_target_and_has_no_send_capability(monkeypatch):
 from cloakup.browser_diagnostics import verify_target
 from cloakup import boss_chat
 binding={'chat_id':'12-0','receiver':'候选人','job_title':'岗位'}
 page=NS(url=boss_chat.CHAT_URL)
 pacer=NS(before_action=AsyncMock(),mark_action=lambda:None)
 session=NS(context=NS(pages=[page]),pacer=pacer)
 manager=NS(definitions=NS(get=lambda _:{'config':{'engine':'boss_sourcing','case_ids':['case']}}),
  account_execution=NS(members=lambda:[{'status':'paused'}]),busy=lambda:{'account_runner':True},
  boss_session=session,browser_alive=lambda _:True,cases=NS(load=lambda _:{'candidates':{'person':{'conversation':binding}}}),
  jobs={'run':{'selection_recovery':{'case':{'failures':['12-0'],'updated_at':1}}}})
 async def read(page,expression):
  if expression==boss_chat.ROWS_JS:return [{'chat_id':'12-0','text':'候选人 岗位'}]
  return {'has_draft':False,'login':False,'challenge':False}
 async def select(adapter,chat_id):
  assert chat_id=='12-0' and not hasattr(adapter,'send_once') and not hasattr(adapter,'type_text')
  await adapter._act('click',AsyncMock())
 monkeypatch.setattr(boss_chat,'_bound_read',read)
 monkeypatch.setattr(boss_chat,'select_chat_row',select)
 monkeypatch.setattr(boss_chat,'read_conversation',AsyncMock(side_effect=[{'valid':False},{'valid':True,'messages':[{'text':'PRIVATE'}],'editor_count':1}]))
 result=await verify_target(manager,'task')
 assert result['verified'] and result['sent_messages']==0
 assert 'PRIVATE' not in str(result) and '候选人' not in str(result)
 pacer.before_action.assert_awaited_once_with('click')


async def test_selection_probe_rejects_running_tasks():
 import pytest
 from cloakup.browser_diagnostics import verify_target
 manager=NS(account_execution=NS(members=lambda:[{'status':'running'}]))
 with pytest.raises(ValueError,match='暂停'):await verify_target(manager,'task')


async def test_selection_probe_preserves_draft_and_does_not_clear_incident(monkeypatch):
 from cloakup.browser_diagnostics import verify_target
 from cloakup import boss_chat
 binding={'chat_id':'12-0','receiver':'候选人','job_title':'岗位'}
 owner={'account_runner':True,'selection_recovery':{'case':{'status':'blocked','failures':['12-0'],'updated_at':1}}}
 manager=NS(definitions=NS(get=lambda _:{'config':{'engine':'boss_sourcing','case_ids':['case']}}),
  account_execution=NS(members=lambda:[{'status':'paused'}]),busy=lambda:owner,
  boss_session=NS(context=NS(pages=[NS(url=boss_chat.CHAT_URL)])),browser_alive=lambda _:True,
  cases=NS(load=lambda _:{'candidates':{'person':{'conversation':binding}}}),jobs={'run':owner})
 async def read(page,expression):
  if expression==boss_chat.ROWS_JS:return [{'chat_id':'12-0','text':'候选人 岗位'}]
  return {'has_draft':True}
 select=AsyncMock();snapshot=AsyncMock()
 monkeypatch.setattr(boss_chat,'_bound_read',read);monkeypatch.setattr(boss_chat,'select_chat_row',select);monkeypatch.setattr(boss_chat,'read_conversation',snapshot)
 result=await verify_target(manager,'task')
 assert result['reason']=='draft_present' and not result['verified']
 select.assert_not_awaited();snapshot.assert_not_awaited()
 assert owner['selection_recovery']['case']['status']=='blocked'


async def test_environment_check_and_page_diagnostic_are_exclusive():
    import pytest
    manager=NS(preflight_task=NS(done=lambda:False))
    with pytest.raises(ValueError,match='环境与执行器核验'):await inspect(manager,'task')


async def test_diagnostic_reads_that_drain_a_flash_hit_hand_it_to_the_risk_stop(monkeypatch):
 # 11-28 外挂警告加固 Fix round 1：诊断读 RECOVERY_GUARD_JS 会取走记录器缓冲；原来只中止诊断，这次提示就丢了。现在交给 platform_risk_stop。
 from cloakup.browser_diagnostics import verify_target
 from cloakup import boss_chat
 stops=[]
 binding={'chat_id':'12-0','receiver':'候选人','job_title':'岗位'}
 manager=NS(definitions=NS(get=lambda _:{'config':{'engine':'boss_sourcing','case_ids':['case']}}),
  account_execution=NS(members=lambda:[{'status':'paused'}]),busy=lambda:None,
  boss_session=NS(context=NS(pages=[NS(url=boss_chat.CHAT_URL)])),browser_alive=lambda _:True,
  cases=NS(load=lambda _:{'candidates':{'person':{'conversation':binding}}}),jobs={'run':{'selection_recovery':{'case':{'failures':['12-0'],'updated_at':1}}}},
  platform_risk_stop=lambda job,notice,source=None:stops.append((job,notice,source)))
 async def read(page,expression):
  if expression==boss_chat.ROWS_JS:return [{'chat_id':'12-0','text':'候选人 岗位'}]
  return {'has_draft':False,'risk_flash':'外挂'}
 monkeypatch.setattr(boss_chat,'_bound_read',read)
 result=await verify_target(manager,'task')
 assert result['reason']=='platform_risk_notice' and not result['verified'] and stops==[(None,'外挂','flash')]


async def test_inspect_hands_a_flash_hit_to_the_risk_stop(monkeypatch):
 from cloakup import boss_chat
 stops=[]
 async def read(page,expression):return {'has_draft':False,'risk_flash':'封禁'} if expression==boss_chat.RECOVERY_GUARD_JS else {}
 monkeypatch.setattr(boss_chat,'_bound_read',read)
 page=NS(url='https://www.zhipin.com/web/chat/index',_stealth_world=None)
 session=NS(context=NS(pages=[page],new_cdp_session=AsyncMock(side_effect=TimeoutError())))
 manager=NS(definitions=NS(get=lambda _: {'config':{'engine':'boss_sourcing'}}),boss_session=session,browser_alive=lambda _:True,
  platform_risk_stop=lambda job,notice,source=None:stops.append((job,notice,source)))
 result=await inspect(manager,'task')
 assert stops==[(None,'封禁','flash')]
 # Fix round 2：交出风险提示后不再继续后面的诊断读取。
 assert result['reason']=='platform_risk_notice' and result['probes'][-1]['name']=='guarded_recovery_dom'


def _probe_manager(boss_chat,**extra):
 binding={'chat_id':'12-0','receiver':'候选人','job_title':'岗位'}
 page=NS(url=boss_chat.CHAT_URL)
 session=NS(context=NS(pages=[page]),pacer=NS(before_action=AsyncMock(),mark_action=lambda:None))
 return NS(**{**dict(definitions=NS(get=lambda _:{'config':{'engine':'boss_sourcing','case_ids':['case']}}),
  account_execution=NS(members=lambda:[{'status':'paused'}]),busy=lambda:{'account_runner':True},
  boss_session=session,browser_alive=lambda _:True,cases=NS(load=lambda _:{'candidates':{'person':{'conversation':binding}}}),
  jobs={'run':{'selection_recovery':{'case':{'failures':['12-0'],'updated_at':1}}}}),**extra})


async def test_page_opening_diagnostics_are_refused_during_cooldown_and_rest(monkeypatch):
 # 11-29 Fix round 2（I1c）：管理员诊断（选中原失败会话、读招呼语设置、读职位页面）会点击或跳转 BOSS 页面，却不看硬风控冷静期和执行器休息。
 # 与单次运行同一道账号级闸（Workbench.boss_run_blocker）：被拒时不读、不点页面，给出同样的说明。
 import pytest
 from cloakup.browser_diagnostics import verify_target,greeting_settings,job_pages
 from cloakup import boss_chat,greeting_policy,job_page_probe
 reads=[];logs=[]
 async def read(page,expression):reads.append(expression);return []
 async def settings(session):reads.append('settings');return {'enabled':True,'open_editor':False,'rows':[]}
 monkeypatch.setattr(boss_chat,'_bound_read',read);monkeypatch.setattr(greeting_policy,'read_settings',settings)
 monkeypatch.setattr('cloakup.logbook.log',lambda category,**fields:logs.append(fields))
 for code,text,word in (('platform_risk_cooldown','没有在 BOSS 上执行：平台反自动化类警告后的冷静期（3 个自然日）到 12月1日 24 点结束','冷静期'),
                        ('resting','没有在 BOSS 上执行：执行器休息中（约 9 分钟后结束），休息期间不操作网站，请稍后再试','休息')):
  manager=_probe_manager(boss_chat,boss_run_blocker=lambda mode,c=code,t=text:(c,t))
  for fn in (verify_target,greeting_settings,job_pages):
   with pytest.raises(ValueError,match=word):await fn(manager,'task')
 assert not reads and job_page_probe is not None
 assert [f.get('reason') for f in logs]==['platform_risk_cooldown']*3+['resting']*3 and all(f.get('actor')=='admin' for f in logs)


async def test_diagnostic_selection_click_counts_against_the_page_action_budget(monkeypatch):
 # 11-29 Fix round 2（I1c）：诊断里选中会话的点击走自己的 _act，不计账号页面操作预算；现在与其他页面操作一样先计数，预算用完就不点。
 from cloakup.browser_diagnostics import verify_target
 from cloakup.account_execution import ActionBudgetExhausted
 from cloakup import boss_chat
 spent=[];clicked=[]
 def spend(kind):
  if len(spent)>=1:raise ActionBudgetExhausted('hour',None)
  spent.append(kind)
 manager=_probe_manager(boss_chat);manager.account_execution.spend_action=spend
 async def read(page,expression):
  if expression==boss_chat.ROWS_JS:return [{'chat_id':'12-0','text':'候选人 岗位'}]
  return {'has_draft':False,'login':False,'challenge':False}
 async def click():clicked.append(1)
 async def select(adapter,chat_id):await adapter._act('click',click)
 monkeypatch.setattr(boss_chat,'_bound_read',read);monkeypatch.setattr(boss_chat,'select_chat_row',select)
 monkeypatch.setattr(boss_chat,'read_conversation',AsyncMock(side_effect=[{'valid':False},{'valid':True,'messages':[{'text':'x'}],'editor_count':1}]))
 monkeypatch.setattr('cloakup.browser_diagnostics.asyncio.sleep',AsyncMock())
 result=await verify_target(manager,'task')
 assert result['verified'] and spent==['click'] and clicked==[1]
 monkeypatch.setattr(boss_chat,'read_conversation',AsyncMock(side_effect=[{'valid':False}]))
 result=await verify_target(manager,'task')
 assert not result['verified'] and result['reason']=='action_budget' and clicked==[1]
