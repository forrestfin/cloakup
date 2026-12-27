from types import SimpleNamespace as NS

import pytest

from cloakup import autopilot as ap, boss_chat
from cloakup.account_execution import AccountExecution
from cloakup.attention import AttentionStore
from cloakup.selection_recovery import public_records
from cloakup.storage import Database
from cloakup.workbench import Workbench

pytestmark = pytest.mark.usefixtures('no_jitter')


@pytest.mark.parametrize('mode', ['recovers', 'exhausted', 'draft', 'restart', 'unverified'])
async def test_bounded_recovery_then_resume_or_pause_only_affected_task(tmp_path, monkeypatch, mode):
    clock=[1000.0]; attempts=[]; repairs=[]; contacts=[]; events=[]
    monkeypatch.setattr(ap.time,'time',lambda:clock[0])
    db=Database(tmp_path); account=AccountExecution(db)
    account.set_task('task',['case'],'running')
    account.set_task('other-task',['other-case'],'running')
    cases={cid:{'id':cid,'job':{'label':cid},'anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'candidates':{}} for cid in ('case','other-case')}
    class Finished(Exception):pass
    async def checkpoint(job):pass
    async def sleep(seconds):
        clock[0]+=seconds
        if next(m for m in account.members() if m['id']=='other-task')['status']=='paused':raise AssertionError('unaffected task must continue')
        if next(m for m in account.members() if m['id']=='task')['status']=='paused':raise Finished()
    async def sync(manager,job,session,case):
        if case['id']=='other-case':return 0
        attempts.append(clock[0])
        if mode=='recovers' and len(attempts)==2:
            assert job['params']['read_only'] is True
            return 1
        if mode=='unverified' and len(attempts)>3:
            raise Finished()  # 这一条已放下，后续普通轮次照常进行
        if mode=='unverified' and len(attempts)>1:
            from cloakup.sourcing import SourcingError
            raise SourcingError('打开后的收件人与岗位未核实')
        error=boss_chat.ChatSelectionUnavailable('会话选择超时',stage='click',reason='timeout',exception_type='TimeoutError')
        error.chat_id='123-0'
        raise error
    async def repair(session):
        repairs.append(clock[0])
        if mode=='draft':return {'status':'blocked','reason':'draft_present'}
        return {'status':'recovered'}
    async def contact(manager,job,session,case):
        contacts.append(case['id'])
        if case['id']=='case':raise Finished()
    monkeypatch.setattr(ap.asyncio,'sleep',sleep)
    monkeypatch.setattr(ap,'sync_and_follow',sync)
    monkeypatch.setattr(ap,'first_contact',contact)
    monkeypatch.setattr(boss_chat,'recover_chat_selection',repair)
    job={'id':'run','created':1000,'status':'running','params':{'new_contacts':True},'account_runner':True}
    if mode=='restart':
        job['selection_recovery']={'case':{'incident_id':'preserved','task_id':'task','status':'retrying','attempts':2,'next_check_at':1000,'updated_at':900,'failures':['123-0'],'reason':'等待恢复'}}
    manager=NS(account_execution=account,cases=NS(load=lambda cid:cases[cid],save=lambda c:cases.__setitem__(c['id'],c),list=lambda:list(cases.values())),jobs={'run':job},
        definitions=NS(get=lambda tid:{'config':{'sourcing_mode':'continuous'}}),
        checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:events.append(args[-1]))
    with pytest.raises(Finished):await ap.run_account_executor(manager,job,object())
    state=job['selection_recovery']['case']
    todos=AttentionStore(db).reconcile([job],list(cases.values()))
    if mode=='recovers':
        assert attempts==[1000,2200] and repairs==[2200]
        assert state['status']=='recovered' and not todos
        assert 'case' in contacts
    elif mode=='unverified':
        # 恢复后原会话仍对不上：异常没带会话编号，也按原失败的那一条计次，只放下这一条，不停整单。
        assert state['status']=='deferred' and cases['case']['deferred_chat_ids']==['123-0']
        assert attempts[:3]==[1000,2200,4600]
        assert next(m for m in account.members() if m['id']=='task')['status']=='running'
    else:
        assert state['status']=='blocked'
        assert 'case' not in contacts
        assert next(m for m in account.members() if m['id']=='task')['status']=='paused'
        if mode=='draft':
            assert len(todos)==1 and todos[0]['task_id']=='task' and todos[0]['kind']=='execution_recovery'
        else:
            assert not any(t['status']!='resolved' for t in todos)
        if mode=='exhausted':assert attempts==[1000,2200,4600] and repairs==[2200,4600]
        if mode=='draft':assert attempts==[1000] and repairs==[2200]
        if mode=='restart':assert state['incident_id']=='preserved' and state['attempts']==3 and attempts==[1000]
    assert next(m for m in account.members() if m['id']=='other-task')['status']=='running'


async def test_paused_recovery_does_not_touch_browser(tmp_path,monkeypatch):
    account=AccountExecution(Database(tmp_path));account.set_task('task',['case'],'paused')
    class Finished(Exception):pass
    async def stop(*a):raise Finished()
    async def checkpoint(*a):pass
    async def repair(*a):raise AssertionError('paused task cannot manipulate page')
    monkeypatch.setattr(ap.asyncio,'sleep',stop);monkeypatch.setattr(boss_chat,'recover_chat_selection',repair)
    job={'id':'run','params':{},'selection_recovery':{'case':{'status':'blocked','reason':'blocked','updated_at':1}}}
    manager=NS(account_execution=account,checkpoint=checkpoint,persist=lambda j:None,event=lambda *a:None)
    with pytest.raises(Finished):await ap.run_account_executor(manager,job,object())
    assert job['autopilot_stage']=='selection_blocked'


def test_recovery_runtime_is_truthful_and_does_not_expose_internal_identifiers():
    job={'id':'run','status':'running','account_runner':True,'autopilot_stage':'selection_blocked','created':1,
         'selection_recovery':{'case':{'status':'blocked','task_id':'task','attempts':3,'max_attempts':3,'updated_at':3,'reason':'请管理员检查','failures':['private-chat-id']}}}
    manager=NS(busy=lambda:job,jobs={'run':job},active_session=None,boss_session=None,
        browser_alive=lambda s:False,service_instance_id='service',monitor_heartbeat=1,
        account_execution=NS(members=lambda:[{'status':'paused'}]))
    status=Workbench.runtime_status(manager)
    assert status['task_state']=='任务受阻 · 等待管理员' and status['needs_attention']
    assert 'private-chat-id' not in str(status)
    newer={'id':'new','selection_recovery':{'case':{**job['selection_recovery']['case'],'status':'recovered','updated_at':4}}}
    assert public_records([job,newer])[0]['status']=='recovered'


def test_recovery_inheritance_keeps_budget_and_latest_verified_state():
    previous={'id':'previous','selection_recovery':{'case':{'incident_id':'same','status':'blocked','attempts':3,'updated_at':1}}}
    retained={'id':'retained'}
    manager=NS(jobs={'previous':previous,'retained':retained})
    Workbench.inherit_selection_recovery(manager,retained,['case'])
    assert retained['selection_recovery']['case']['attempts']==3
    retained['selection_recovery']['case'].update(status='recovered',updated_at=2)
    assert previous['selection_recovery']['case']['status']=='blocked'  # deep copy
    joined={'id':'joined'};manager.jobs['joined']=joined
    Workbench.inherit_selection_recovery(manager,joined,['case'])
    assert joined['selection_recovery']['case']['status']=='recovered'


def test_another_chat_does_not_inherit_the_shared_attempt_budget(tmp_path):
    from cloakup.selection_recovery import failure
    db=Database(tmp_path);account=AccountExecution(db)
    account.set_task('task',['case'],'running')
    saved=[]
    class Cases:
        def load(self,cid):return {'id':cid,'deferred_chat_ids':['old-0']}
        def save(self,case):saved.append(case)
    job={'id':'run','selection_recovery':{'case':{'incident_id':'same','task_id':'task','status':'retrying','attempts':2,'failures':['317-0','519-0'],'updated_at':1}}}
    manager=NS(account_execution=account,cases=Cases(),persist=lambda job:None,event=lambda *args:None)
    for _ in range(3):
        exc=boss_chat.ChatSelectionUnavailable('详情头部未匹配目标岗位',stage='verify_identity',reason='header_job_unverified')
        exc.chat_id='519-0'
        record=failure(manager,job,{'id':'case'},exc)
    assert record['status']=='retrying' and '519-0' not in record['failures'] and record['failures']==['317-0']
    assert saved[-1]['deferred_chat_ids']==['old-0','519-0']
    assert next(m for m in account.members() if m['id']=='task')['status']=='running'


def test_single_missing_chat_is_set_aside_without_pausing_the_task(tmp_path):
    from cloakup.selection_recovery import failure
    db=Database(tmp_path);account=AccountExecution(db)
    account.set_task('task',['case'],'running')
    saved=[]
    class Cases:
        def load(self,cid):return {'id':cid}
        def save(self,case):saved.append(case)
    exc=boss_chat.ChatSelectionUnavailable('待恢复会话仍未从当前列表核验',stage='locate',reason='target_missing')
    exc.chat_id='103-0'
    job={'id':'run','selection_recovery':{'case':{'incident_id':'same','task_id':'task','status':'retrying','attempts':2,'failures':['103-0'],'updated_at':1}}}
    manager=NS(account_execution=account,cases=Cases(),persist=lambda job:None,event=lambda *args:None)
    record=failure(manager,job,{'id':'case'},exc)
    assert record['status']=='deferred' and saved[0]['deferred_chat_ids']==['103-0']
    assert next(m for m in account.members() if m['id']=='task')['status']=='running'


def test_list_identity_mismatch_is_set_aside_without_pausing_the_task(tmp_path):
    from cloakup.selection_recovery import failure
    db=Database(tmp_path);account=AccountExecution(db)
    account.set_task('task',['case'],'running')
    saved=[]
    class Cases:
        def load(self,cid):return {'id':cid}
        def save(self,case):saved.append(case)
    exc=boss_chat.ChatSelectionUnavailable('目标会话的候选人与岗位信息变化，未发送',stage='list_identity',reason='list_identity_mismatch')
    exc.chat_id='789-0'
    job={'id':'run','selection_recovery':{'case':{'incident_id':'same','task_id':'task','status':'retrying','attempts':2,'failures':['789-0'],'updated_at':1}}}
    manager=NS(account_execution=account,cases=Cases(),persist=lambda job:None,event=lambda *args:None)
    record=failure(manager,job,{'id':'case'},exc)
    assert record['status']=='deferred' and saved[0]['deferred_chat_ids']==['789-0']
    assert next(m for m in account.members() if m['id']=='task')['status']=='running'


def test_resumed_block_is_pending_verification_without_budget_reset(tmp_path):
    from cloakup.selection_recovery import resume_verification
    db=Database(tmp_path);account=AccountExecution(db)
    account.set_task('task',['case'],'paused')
    job={'id':'run','selection_recovery':{'case':{'task_id':'task','incident_id':'same','status':'blocked','attempts':3,'updated_at':1}}}
    writes=[];manager=NS(account_execution=account,persist=lambda j:writes.append(True))
    assert not resume_verification(manager,job)
    account.set_task('task',['case'],'running')
    assert resume_verification(manager,job)
    record=job['selection_recovery']['case']
    assert record['status']=='retrying' and record['attempts']==3 and record['incident_id']=='same'
    assert not resume_verification(manager,job)
    assert len(writes)==1


@pytest.mark.parametrize('initial', [{'read_only': False}, {'read_only': True, 'inbound_resume_accept': True}, {}])
def test_recovery_pass_forces_read_only_and_restores_on_error(initial):
    params = dict(initial)
    class Boom(Exception): pass
    with pytest.raises(Boom):
        with ap.recovery_pass(params, True):
            assert params['read_only'] is True and params['inbound_resume_accept'] is True
            raise Boom()
    assert params == initial


def test_recovery_pass_inactive_leaves_params_untouched():
    params = {'read_only': False}
    with ap.recovery_pass(params, False):
        assert params == {'read_only': False}
    assert params == {'read_only': False}


def _failure_env(tmp_path,prior):
    db=Database(tmp_path);account=AccountExecution(db)
    account.set_task('task',['case'],'running')
    store={'case':{'id':'case'}}
    cases=NS(load=lambda cid:dict(store[cid]),save=lambda c:store.__setitem__(c['id'],c))
    job={'id':'run','selection_recovery':{'case':{'incident_id':'same','task_id':'task','status':'retrying','updated_at':1,**prior}}}
    manager=NS(account_execution=account,cases=cases,persist=lambda job:None,event=lambda *args:None)
    return manager,job,account,store


def test_third_failure_without_chat_id_sets_aside_the_chat_under_recovery(tmp_path):
    """14:50/14:51、18:20、20:09：第三次失败没带会话编号，旧逻辑把整单暂停。"""
    from cloakup.selection_recovery import failure
    manager,job,account,store=_failure_env(tmp_path,{'attempts':2,'failures':['456-0'],'last_failed_chat_id':'456-0','receiver':'甲'})
    exc=boss_chat.ChatSelectionUnavailable('恢复后仍未核验目标会话',stage='recover_verify',reason='target_unverified')
    record=failure(manager,job,{'id':'case'},exc)
    assert record['status']=='deferred' and store['case']['deferred_chat_ids']==['456-0']
    assert record['receiver']=='甲'
    assert next(m for m in account.members() if m['id']=='task')['status']=='running'


def test_failure_without_chat_id_or_known_target_still_counts_for_the_task(tmp_path):
    from cloakup.selection_recovery import failure
    manager,job,account,store=_failure_env(tmp_path,{'attempts':2,'failures':[]})
    exc=boss_chat.ChatSelectionUnavailable('恢复后仍未核验目标会话',stage='recover_verify',reason='target_unverified')
    record=failure(manager,job,{'id':'case'},exc)
    assert record['status']=='blocked' and 'deferred_chat_ids' not in store['case']
    assert next(m for m in account.members() if m['id']=='task')['status']=='paused'


@pytest.mark.parametrize('reason',['timeout','page_changed'])
def test_page_level_failure_is_not_attributed_to_a_chat(tmp_path,reason):
    from cloakup.selection_recovery import failure
    manager,job,account,store=_failure_env(tmp_path,{'attempts':2,'failures':['456-0'],'last_failed_chat_id':'456-0'})
    exc=boss_chat.ChatSelectionUnavailable('页面问题',stage='click',reason=reason)
    record=failure(manager,job,{'id':'case'},exc)
    assert record['status']=='blocked'
    assert next(m for m in account.members() if m['id']=='task')['status']=='paused'


def test_block_reason_is_never_attributed_to_a_chat(tmp_path):
    from cloakup.selection_recovery import failure
    manager,job,account,store=_failure_env(tmp_path,{'attempts':1,'failures':['456-0'],'last_failed_chat_id':'456-0'})
    record=failure(manager,job,{'id':'case'},block_reason='draft_present')
    assert record['status']=='blocked' and 'deferred_chat_ids' not in store['case']


def test_isolated_chat_records_since_and_blocks_outreach_only_for_a_while():
    # 11-24：隔离会话无限期拦住整个岗位的新开聊（11-23 拦了 869 分钟，11-24 整天没有开聊）。
    from cloakup.selection_recovery import outreach_blockers,OUTREACH_HOLD_SECONDS
    now=1_000_000
    case={'deferred_chat_ids':['a-0','b-0','c-0'],'deferred_chat_since':{'a-0':now-60,'b-0':now-OUTREACH_HOLD_SECONDS-1},
          'outreach_isolation_exceptions':[]}
    # 刚隔离的会拦；超过时限的不拦；没有记录时间的旧隔离视为已超时。
    assert outreach_blockers(case,now)==['a-0']
    case['outreach_isolation_exceptions']=['a-0']
    assert outreach_blockers(case,now)==[]


def test_failure_records_when_a_chat_was_isolated(tmp_path):
    from cloakup.selection_recovery import failure
    db=Database(tmp_path);account=AccountExecution(db)
    account.set_task('task',['case'],'running')
    store={'case':{'id':'case'}}
    class Cases:
        def load(self,cid):return dict(store[cid])
        def save(self,case):store[case['id']]=case
    job={'id':'run'}
    manager=NS(account_execution=account,cases=Cases(),persist=lambda job:None,event=lambda *args:None)
    for _ in range(3):
        exc=boss_chat.ChatSelectionUnavailable('没有唯一目标会话',stage='locate',reason='target_row_missing')
        exc.chat_id='456-0'
        failure(manager,job,{'id':'case'},exc)
    assert store['case']['deferred_chat_ids']==['456-0'] and store['case']['deferred_chat_since']['456-0']>0


# 11-24 20:40 沟通页卡在启动页：系统因“无法核验编辑器”暂停任务后执行器只待机，12 小时没有任何重试。
# 现在：只针对这一种暂停（且暂停前页面检查确实卡住），执行时段内按间隔自愈；页面恢复、确认无草稿／登录／验证后由系统恢复任务，原会话照旧只读复核。
CHAT_URL='https://www.zhipin.com/web/chat/index'
STUCK={'id':'boss','kind':'chat','healthy':False,'reason':'content_missing','exhausted':True,'steps':['reload','reload','tab_reset','menu_entry']}


def _page_blocked_world(tmp_path,monkeypatch,*,heal=None,guard=None,actor='system',reason='selection_blocked:editor_unavailable',schedule=None,clock=10_000.0,health=STUCK,blocker=None):
    from cloakup import page_health
    db=Database(tmp_path);account=AccountExecution(db)
    account.set_task('task',['case'],'running',actor='admin',reason='start_or_resume')
    now=[clock]
    monkeypatch.setattr(ap.time,'time',lambda:now[0])
    if health:db.put('page_health','boss',{**health,'at':clock-100})
    account.set_task('task',['case'],'paused',actor=actor,reason=reason)
    if schedule:db.put('task','task',{'id':'task','config':{'schedule':schedule}})
    events=[];heals=[];starts=[];logged=[]
    async def fake_heal(session,kind,*,force=False,**kw):
        heals.append((kind,force));return heal or {'healthy':True,'reason':None,'needs_admin':False,'has_draft':False}
    async def fake_guard(session):return guard
    async def start(task_id,*,actor,reason):
        starts.append((task_id,actor,reason))
        member=next(m for m in account.members() if m['id']==task_id)
        account.set_task(task_id,member['case_ids'],'running',actor=actor,reason=reason)
    monkeypatch.setattr(page_health,'heal',fake_heal);monkeypatch.setattr(ap,'_chat_guard',fake_guard)
    monkeypatch.setattr(ap,'log',lambda category,**f:logged.append(f),raising=False)
    manager=NS(account_execution=account,start_account_task=start,resume_blocker=lambda tid:blocker,persist=lambda j:None,event=lambda *a:events.append(a[-1]))
    job={'id':'run','params':{},'selection_recovery':{'case':{'status':'blocked','task_id':'task','reason':'无法核验编辑器是否存在草稿','updated_at':1,
         'failures':['123-0'],'diagnostics':{'stage':'recover_guard','reason':'editor_unavailable'}}}}
    session=NS(page=NS(url=CHAT_URL,is_closed=lambda:False))
    return NS(db=db,account=account,events=events,heals=heals,starts=starts,logged=logged,manager=manager,job=job,session=session,now=now)


async def _due(w,**fields):
    """先让执行器建立本次暂停的记录，再把下次尝试时间提前到现在。"""
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    doc=w.db.get('page_recovery','boss');doc.update(next_at=0,**fields);w.db.put('page_recovery','boss',doc)


async def test_page_blocked_task_is_resumed_by_the_system_after_the_page_heals(tmp_path,monkeypatch):
    # 11-24 20:40 沟通页卡在启动页
    from cloakup.selection_recovery import resume_verification
    w=_page_blocked_world(tmp_path,monkeypatch);await _due(w)
    assert w.heals==[]  # 刚暂停时先隔一个间隔
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    assert w.heals==[('chat',True)] and w.starts==[('task','system','page_recovered')]
    member=w.account.members()[0]
    assert member['status']=='running' and member['history'][-1]['actor']=='system' and member['history'][-1]['reason']=='page_recovered'
    assert any('系统已自动恢复任务' in e for e in w.events)
    assert any(f.get('type')=='page_recovery' and f.get('step')=='resumed' for f in w.logged)
    # 原会话照旧走只读复核，不直接清除异常
    assert resume_verification(w.manager,w.job) and w.job['selection_recovery']['case']['status']=='retrying'
    assert w.job['selection_recovery']['case']['resume_verification']


@pytest.mark.parametrize('case',['draft','login','verification','guard_draft','guard_unreadable','still_stuck'])
async def test_page_blocked_task_stays_paused_unless_the_page_is_truly_safe(tmp_path,monkeypatch,case):
    # 11-24 20:40 沟通页卡在启动页：有草稿、掉登录、平台验证、编辑器读不到、页面仍卡住，一律不自动恢复
    heal={'draft':{'healthy':False,'reason':'draft_present','needs_admin':True,'has_draft':True},
          'login':{'healthy':False,'reason':'login_required','needs_admin':True,'has_draft':False},
          'verification':{'healthy':False,'reason':'verification_required','needs_admin':True,'has_draft':False},
          'still_stuck':{'healthy':False,'reason':'loading_stuck','needs_admin':False,'has_draft':False,'exhausted':True}}.get(case)
    guard={'guard_draft':'draft_present','guard_unreadable':'editor_unavailable'}.get(case)
    w=_page_blocked_world(tmp_path,monkeypatch,heal=heal,guard=guard);await _due(w)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    assert w.heals==[('chat',True)] and w.starts==[] and w.account.members()[0]['status']=='paused'
    doc=w.db.get('page_recovery','boss')
    assert doc['attempts']==1 and 10_000.0<doc['next_at']<=10_000.0+900


@pytest.mark.parametrize('actor,reason',[('admin','manual'),('system','selection_blocked:draft_present'),('system','selection_blocked:login_required'),('system','selection_blocked:verification_required'),('system','service_restart')])
async def test_other_pauses_are_never_healed_or_resumed(tmp_path,monkeypatch,actor,reason):
    # 11-24 20:40 沟通页卡在启动页：只处理“系统因页面打不开而暂停”这一种
    w=_page_blocked_world(tmp_path,monkeypatch,actor=actor,reason=reason)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    try:doc=w.db.get('page_recovery','boss')
    except FileNotFoundError:doc={}
    w.db.put('page_recovery','boss',{**doc,'id':'boss','next_at':0})
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    assert w.heals==[] and w.starts==[] and w.account.members()[0]['status']=='paused'


async def test_editor_pause_without_a_stuck_page_is_not_auto_healed(tmp_path,monkeypatch):
    # 复审：计划的第二个条件——暂停前最近一次页面检查确实是卡在加载、内容缺失或自愈用尽
    w=_page_blocked_world(tmp_path,monkeypatch,health={'id':'boss','kind':'chat','healthy':True,'reason':None})
    await _due(w)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    assert w.heals==[] and w.starts==[] and w.db.get('page_recovery','boss')['page_stuck'] is False


SCHEDULE={'enabled':True,'timezone':'Asia/Shanghai','weekdays':[0,1,2,3,4,5,6],'windows':[{'start':'20:00','end':'21:00'}]}
def _local(hour,minute):
    import datetime as dt
    return dt.datetime(2026,11,24,hour,minute,tzinfo=dt.timezone(dt.timedelta(hours=8))).timestamp()


async def test_page_blocked_task_is_not_touched_outside_the_execution_window(tmp_path,monkeypatch):
    # 11-24 20:40 沟通页卡在启动页：时段外不操作网站，进入时段再试
    w=_page_blocked_world(tmp_path,monkeypatch,schedule=SCHEDULE,clock=_local(23,50))
    await _due(w)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    assert w.heals==[] and w.starts==[]
    assert w.db.get('page_recovery','boss')['outside_window_until']>_local(23,50)


async def test_the_window_is_rechecked_right_before_resuming(tmp_path,monkeypatch):
    # 复审：自愈耗时期间走出了执行时段，就不再恢复任务
    from cloakup import page_health
    w=_page_blocked_world(tmp_path,monkeypatch,schedule=SCHEDULE,clock=_local(20,59))
    await _due(w)
    async def slow_heal(session,kind,*,force=False,**kw):
        w.heals.append(kind);w.now[0]=_local(21,2);return {'healthy':True,'reason':None,'needs_admin':False,'has_draft':False}
    monkeypatch.setattr(page_health,'heal',slow_heal)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    assert w.heals==['chat'] and w.starts==[] and w.account.members()[0]['status']=='paused'


async def test_page_retry_interval_uses_jitter_with_an_upper_bound_and_backs_off(tmp_path,monkeypatch):
    # 11-24 20:40 沟通页卡在启动页：前 3 次约每 10 分钟、之后约每 30 分钟，随机抖动但有上限；未到时间不碰页面
    seen=[]
    def huge(seconds,sigma=0.3):seen.append(seconds);return 10**6
    monkeypatch.setattr(ap,'jitter',huge)
    w=_page_blocked_world(tmp_path,monkeypatch,heal={'healthy':False,'reason':'loading_stuck','needs_admin':False,'has_draft':False})
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    doc=w.db.get('page_recovery','boss')
    assert w.heals==[] and seen==[600] and doc['next_at']==10_000.0+900
    gaps=[]
    for _ in range(4):
        doc=w.db.get('page_recovery','boss');doc['next_at']=0;w.db.put('page_recovery','boss',doc)
        await ap.heal_paused_tasks(w.manager,w.job,w.session)
        gaps.append(w.db.get('page_recovery','boss')['next_at']-10_000.0)
        await ap.heal_paused_tasks(w.manager,w.job,w.session)  # 未到时间：不碰页面
    assert len(w.heals)==4 and gaps==[900,900,2700,2700] and seen[1:]==[600,600,1800,1800]


async def test_attempts_are_capped_per_incident_and_admin_is_told(tmp_path,monkeypatch):
    # 复审：同一次暂停最多自动尝试 6 次，用完停下并告诉管理员
    w=_page_blocked_world(tmp_path,monkeypatch,heal={'healthy':False,'reason':'loading_stuck','needs_admin':False,'has_draft':False})
    await _due(w,attempts=6)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    await _due(w)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    doc=w.db.get('page_recovery','boss')
    assert w.heals==[] and doc['result']=='capped' and doc['cap']=='incident'
    assert sum('已停止自动重试' in e for e in w.events)==1


async def test_attempts_are_capped_per_day(tmp_path,monkeypatch):
    from cloakup.autonomy import day_key
    w=_page_blocked_world(tmp_path,monkeypatch)
    await _due(w,day=day_key(10_000.0),day_attempts=12)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    doc=w.db.get('page_recovery','boss')
    assert w.heals==[] and doc['result']=='capped' and doc['cap']=='daily_attempts'


async def test_automatic_resumes_are_capped_per_task_per_day(tmp_path,monkeypatch):
    # 复审：一天内因页面问题自动恢复 3 次又被暂停，就不再自动恢复，防止反复暂停、恢复
    db_world=_page_blocked_world(tmp_path,monkeypatch)
    member=db_world.account.members()[0]
    member['history']=member['history'][:-1]+[{'at':9_000.0+i,'status':s,'actor':'system','reason':r} for i,(s,r) in enumerate(
        [('running','page_recovered'),('paused','selection_blocked:editor_unavailable')]*3)]+[member['history'][-1]]
    db_world.db.put('account_task','task',member)
    await _due(db_world)
    await ap.heal_paused_tasks(db_world.manager,db_world.job,db_world.session)
    doc=db_world.db.get('page_recovery','boss')
    assert db_world.heals==[] and db_world.starts==[] and doc['result']=='capped' and doc['cap']=='daily_resumes'


async def test_unfixable_resume_preconditions_skip_the_heal(tmp_path,monkeypatch):
    # 复审：发布验收、环境核验这些刷新页面修不好的前置条件不满足，就不去碰页面
    w=_page_blocked_world(tmp_path,monkeypatch,blocker='当前环境与执行器尚未通过核验')
    await _due(w)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    await _due(w)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    doc=w.db.get('page_recovery','boss')
    assert w.heals==[] and doc['result']=='precondition' and '尚未通过核验' in doc['reason'] and doc['attempts']==0
    assert sum('页面恢复后也无法自动恢复任务' in e for e in w.events)==1


async def test_precondition_says_the_system_is_publishing_when_an_auto_release_runs(tmp_path,monkeypatch):
    # 11-28 第二批 A 修正 1：前置检查刚发起了代码更新后的自动验收发布，不再说“请管理员处理后手动恢复”
    w=_page_blocked_world(tmp_path,monkeypatch,blocker='模型、执行代码或策略依据已变化')
    w.manager.auto_release_flows={'task':NS(done=lambda:False)}
    await _due(w)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    doc=w.db.get('page_recovery','boss')
    assert w.heals==[] and doc['result']=='precondition' and doc['auto_release'] is True
    [message]=[e for e in w.events if '未自动检查' in e]
    assert '系统开始自动验收并发布新版本' in message and '手动恢复' not in message
    w.manager.auto_release_flows={'task':NS(done=lambda:True)}  # 自动验收没通过：照旧交给管理员
    await _due(w)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    assert w.db.get('page_recovery','boss')['auto_release'] is False and any('请管理员处理后手动恢复' in e for e in w.events)


async def test_admin_change_during_healing_is_not_overridden(tmp_path,monkeypatch):
    # 11-24 20:40 沟通页卡在启动页：自愈期间管理员手动暂停（或恢复）了任务，系统不再改它的状态
    from cloakup import page_health
    w=_page_blocked_world(tmp_path,monkeypatch);await _due(w)
    async def heal(session,kind,*,force=False,**kw):
        w.account.set_task('task',['case'],'paused',actor='admin',reason='manual')
        return {'healthy':True,'reason':None,'needs_admin':False,'has_draft':False}
    monkeypatch.setattr(page_health,'heal',heal)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    assert w.starts==[] and w.account.members()[0]['history'][-1]['actor']=='admin'


async def test_paused_page_recovery_waits_for_a_running_environment_check(tmp_path,monkeypatch):
    # 11-24 20:40 沟通页卡在启动页：环境检查（也会打开 BOSS 页面）进行中时不同时自愈
    w=_page_blocked_world(tmp_path,monkeypatch);await _due(w)
    w.manager.preflight_task=NS(done=lambda:False)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    assert w.heals==[] and w.starts==[]


async def test_the_browser_lock_is_held_for_the_whole_heal_and_resume(tmp_path,monkeypatch):
    # 复审：只在开头看锁不够，自愈要几分钟；整个自愈、复核和恢复期间都持有锁，诊断或环境检查不能同时驱动同一标签页
    import asyncio
    from cloakup import page_health
    w=_page_blocked_world(tmp_path,monkeypatch);await _due(w)
    held=[]
    async def heal(session,kind,*,force=False,**kw):
        held.append(w.manager._browser_diagnostic_lock.locked())
        await ap.heal_paused_tasks(w.manager,w.job,w.session)   # 期间再来一次（如另一路调用）：直接跳过
        return {'healthy':True,'reason':None,'needs_admin':False,'has_draft':False}
    async def start(task_id,*,actor,reason):
        held.append(w.manager._browser_diagnostic_lock.locked())
        w.account.set_task(task_id,['case'],'running',actor=actor,reason=reason)
    monkeypatch.setattr(page_health,'heal',heal);w.manager.start_account_task=start
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    assert held==[True,True] and not w.manager._browser_diagnostic_lock.locked()
    # 锁已被诊断占用时不碰页面
    w2=_page_blocked_world(tmp_path/'b',monkeypatch);await _due(w2)
    w2.manager._browser_diagnostic_lock=asyncio.Lock();await w2.manager._browser_diagnostic_lock.acquire()
    await ap.heal_paused_tasks(w2.manager,w2.job,w2.session)
    assert w2.heals==[] and w2.starts==[]


async def test_chat_guard_requires_an_explicit_draft_reading(monkeypatch):
    # 复审：读到的状态没有 has_draft 字段，与恢复核验一样视为无法核验编辑器
    async def state(page,session=None):return {'editor_count':1,'chat_rows':3}
    monkeypatch.setattr(boss_chat,'_settled_guard_state',state)
    assert await ap._chat_guard(NS(page=NS(url=CHAT_URL,is_closed=lambda:False)))=='editor_unavailable'
    async def good(page,session=None):return {'editor_count':1,'chat_rows':3,'has_draft':False}
    monkeypatch.setattr(boss_chat,'_settled_guard_state',good)
    assert await ap._chat_guard(NS(page=NS(url=CHAT_URL,is_closed=lambda:False))) is None


async def test_standby_executor_runs_the_paused_page_recovery(tmp_path,monkeypatch):
    # 11-24 20:40 沟通页卡在启动页：待机分支会调用定时自愈
    w=_page_blocked_world(tmp_path,monkeypatch)
    calls=[]
    async def recover(manager,job,session):calls.append(job['id'])
    class Finished(Exception):pass
    async def stop(*a):raise Finished()
    async def checkpoint(*a):pass
    monkeypatch.setattr(ap,'heal_paused_tasks',recover);monkeypatch.setattr(ap.asyncio,'sleep',stop)
    w.manager.checkpoint=checkpoint
    with pytest.raises(Finished):await ap.run_account_executor(w.manager,w.job,w.session)
    assert calls==['run'] and w.job['autopilot_stage']=='selection_blocked'


async def test_running_executor_also_retries_a_page_blocked_task(tmp_path,monkeypatch):
    # 复审：另一个任务还在运行时，系统因页面暂停的任务也要在安全点重试，而不是只在全部暂停时
    w=_page_blocked_world(tmp_path,monkeypatch)
    w.account.set_task('other',['other-case'],'running',actor='admin',reason='start_or_resume')
    calls=[];synced=[]
    async def recover(manager,job,session):calls.append(sorted(manager.account_execution.case_ids()))
    async def sync(manager,job,session,case):synced.append(case['id']);return 1
    class Finished(Exception):pass
    async def stop(*a):raise Finished()
    async def checkpoint(*a):pass
    monkeypatch.setattr(ap,'heal_paused_tasks',recover);monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap.asyncio,'sleep',stop)
    cases={'other-case':{'id':'other-case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'candidates':{}}}
    w.manager.checkpoint=checkpoint;w.manager.cases=NS(load=lambda cid:cases[cid])
    w.manager.definitions=NS(get=lambda tid:{'config':{'sourcing_mode':'continuous'}})
    w.job['selection_recovery']={}
    with pytest.raises(Finished):await ap.run_account_executor(w.manager,w.job,object())
    assert calls==[['other-case']] and synced==['other-case']


def test_stale_page_record_does_not_make_an_unrelated_pause_eligible():
    # 11-24 20:40 沟通页卡在启动页：只认暂停前后 15 分钟内的页面检查结论，旧的“用尽”记录不算。
    from cloakup.selection_recovery import page_stuck
    stuck={'healthy':False,'exhausted':True,'reason':'loading_stuck','at':1000.0}
    assert page_stuck(stuck,paused_at=1500.0)
    assert not page_stuck(stuck,paused_at=1000.0+901+900)
    assert page_stuck(stuck)


async def test_page_recovery_error_never_stops_the_executor(monkeypatch):
    # 11-24 20:40 沟通页卡在启动页：运行中的执行器每轮都会调自动恢复，任何异常只记日志，不让执行器停掉。
    from cloakup import autopilot
    async def boom(*a,**k):raise TypeError('bad config')
    logged=[]
    monkeypatch.setattr(autopilot,'heal_paused_tasks',boom)
    monkeypatch.setattr(autopilot,'log',lambda *a,**k:logged.append(k))
    await autopilot.heal_paused_tasks_safely(object(),{'id':'run'},object())
    assert logged and logged[0].get('error_type')=='TypeError'


async def test_risk_notice_seen_while_healing_a_paused_task_is_a_risk_pause_and_never_auto_resumed(tmp_path,monkeypatch):
    # 11-28 第一批 D 修正轮 1：因页面打不开而暂停的任务，自愈检查时看到“操作过于频繁”。原来记为“平台要求验证”保持 page_blocked，
    # 提示消失后的下一次检查就由系统恢复任务；现在立即改为平台风险提示暂停，提示消失也不再自愈恢复。
    from cloakup import page_health
    from cloakup.access import PlatformRiskNotice
    from cloakup.workbench import Workbench
    w=_page_blocked_world(tmp_path,monkeypatch);await _due(w)
    w.manager.platform_risk_stop=lambda job,notice,**kw:Workbench.platform_risk_stop(w.manager,job,notice,**kw)
    async def risky(session,kind,*,force=False,**kw):
        w.heals.append((kind,force));raise PlatformRiskNotice('操作过于频繁')
    monkeypatch.setattr(page_health,'heal',risky)
    with pytest.raises(PlatformRiskNotice):await ap.heal_paused_tasks(w.manager,w.job,w.session)
    member=w.account.members()[0]
    assert member['status']=='paused' and member['history'][-1]['reason']=='platform_risk_notice' and member['platform_risk']['text']=='操作过于频繁'
    assert w.job['platform_risk_notice']['text']=='操作过于频繁'
    # 提示消失、页面正常：不再自愈，也不由系统恢复。
    async def healthy(session,kind,*,force=False,**kw):
        w.heals.append((kind,force));return {'healthy':True,'reason':None,'needs_admin':False,'has_draft':False}
    monkeypatch.setattr(page_health,'heal',healthy)
    w.now[0]+=86400
    for _ in range(3):
        try:doc=w.db.get('page_recovery','boss')
        except FileNotFoundError:doc={'id':'boss'}
        w.db.put('page_recovery','boss',{**doc,'next_at':0})
        await ap.heal_paused_tasks(w.manager,w.job,w.session)
    assert w.starts==[] and len(w.heals)==1 and w.account.members()[0]['history'][-1]['reason']=='platform_risk_notice'


async def test_heal_safely_does_not_swallow_a_risk_notice(tmp_path,monkeypatch):
    from cloakup.access import PlatformRiskNotice
    async def heal(*a):raise PlatformRiskNotice('账号存在异常')
    monkeypatch.setattr(ap,'heal_paused_tasks',heal)
    with pytest.raises(PlatformRiskNotice):await ap.heal_paused_tasks_safely(NS(),{'id':'run'},NS())


def test_isolated_chat_gets_its_own_first_recheck_time(tmp_path):
    # 11-26/27 会话 62852874-0：放下后按每条会话的时间重查，不再写岗位级 deferred_chat_check_at 让整岗一起重查。
    from cloakup.selection_recovery import failure
    db=Database(tmp_path);account=AccountExecution(db)
    account.set_task('task',['case'],'running')
    saved=[]
    class Cases:
        def load(self,cid):return {'id':cid,'deferred_chat_ids':['old-0'],'deferred_chat_next_at':{'old-0':123.0}}
        def save(self,case):saved.append(case)
    exc=boss_chat.ChatSelectionUnavailable('目标会话的候选人与岗位信息变化，未发送',stage='list_identity',reason='list_identity_mismatch')
    exc.chat_id='789-0'
    job={'id':'run','selection_recovery':{'case':{'incident_id':'same','task_id':'task','status':'retrying','attempts':2,'failures':['789-0'],'updated_at':1}}}
    manager=NS(account_execution=account,cases=Cases(),persist=lambda job:None,event=lambda *args:None)
    failure(manager,job,{'id':'case'},exc)
    import time
    next_at=saved[0]['deferred_chat_next_at']
    assert next_at['old-0']==123.0 and 0.5*900<next_at['789-0']-time.time()<2*900 and 'deferred_chat_check_at' not in saved[0]


# 11-28 第二批 B（11-27 草稿暂停 311 分钟）：因登录失效、平台验证、输入框有未发送文字而暂停的任务，管理员在执行浏览器处理好后，
# 还得回工作台点继续。现在系统在执行时段内约每 10 分钟只读查看一次（只用 _chat_guard 的只读检查，不刷新、不点击、不输入），
# 页面完全正常就以 page_recovered 恢复；没处理好就继续等，不新增待办。每次暂停最多 36 次、每天 72 次。
PROBLEM_REASONS=['selection_blocked:login_required','selection_blocked:verification_required','selection_blocked:draft_present']


def _problem_world(tmp_path,monkeypatch,reason='selection_blocked:draft_present',**kw):
    w=_page_blocked_world(tmp_path,monkeypatch,reason=reason,health=None,**kw)
    w.guards=[]
    async def guard(session):
        w.guards.append(session);return w.guard_result
    w.guard_result=None
    monkeypatch.setattr(ap,'_chat_guard',guard)
    return w


async def _check_due(w,**fields):
    """先建立本次暂停的检查记录，再把下次检查时间提前到现在。"""
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    doc=w.db.get('page_recovery','page_problem');doc.update(next_at=0,**fields);w.db.put('page_recovery','page_problem',doc)


@pytest.mark.parametrize('reason',PROBLEM_REASONS)
async def test_11_27_page_problem_pause_resumes_by_itself_once_the_admin_fixed_the_page(tmp_path,monkeypatch,reason):
    # 11-27 草稿暂停 311 分钟：管理员在执行浏览器删掉草稿（或重新登录、完成验证）后，系统下次只读检查页面正常就自动继续
    w=_problem_world(tmp_path,monkeypatch,reason=reason)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    assert w.guards==[] and w.starts==[]  # 刚暂停时先隔约 10 分钟
    doc=w.db.get('page_recovery','page_problem')
    assert doc['task_ids']==['task'] and doc['checks']==0 and 10_000.0<doc['next_at']<=10_000.0+900
    w.db.put('page_recovery','page_problem',{**doc,'next_at':0})
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    assert len(w.guards)==1 and w.heals==[]  # 只读检查，不刷新页面
    assert w.starts==[('task','system','page_recovered')]
    member=w.account.members()[0]
    assert member['status']=='running' and member['history'][-1]['actor']=='system' and member['history'][-1]['reason']=='page_recovered'
    assert any('系统已自动继续任务' in e for e in w.events)
    assert any(f.get('type')=='page_problem_check' and f.get('step')=='resumed' and f.get('actor')=='system' and f.get('reason')=='page_recovered' for f in w.logged)


@pytest.mark.parametrize('problem',['login_required','verification_required','draft_present','editor_unavailable','page_changed'])
async def test_11_27_page_problem_pause_keeps_waiting_while_the_page_is_not_fixed(tmp_path,monkeypatch,problem):
    # 11-27 草稿暂停：还有登录表单、验证码、输入框里的文字或沟通页读不到，就继续等；只告诉一次，不刷新、不清除
    w=_problem_world(tmp_path,monkeypatch);w.guard_result=problem
    await _check_due(w)
    for _ in range(3):
        await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
        doc=w.db.get('page_recovery','page_problem');w.db.put('page_recovery','page_problem',{**doc,'next_at':0})
    doc=w.db.get('page_recovery','page_problem')
    assert len(w.guards)==3 and w.heals==[] and w.starts==[] and w.account.members()[0]['status']=='paused'
    assert doc['checks']==3 and doc['day_checks']==3 and doc['result']=='waiting' and doc['reason']==problem
    assert sum('暂停期间只读检查执行浏览器' in e for e in w.events)==1


async def test_page_problem_check_interval_is_jittered_about_ten_minutes_with_a_cap(tmp_path,monkeypatch):
    seen=[]
    def huge(seconds,sigma=0.3):seen.append(seconds);return 10**6
    monkeypatch.setattr(ap,'jitter',huge)
    w=_problem_world(tmp_path,monkeypatch);w.guard_result='draft_present'
    await _check_due(w)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    assert seen==[600,600] and w.db.get('page_recovery','page_problem')['next_at']==10_000.0+900


@pytest.mark.parametrize('cap,fields',[('incident',{'member_checks':{'task':{'at':10_000.0,'checks':36}}}),('daily',{'day_checks':72})])
async def test_page_problem_checks_stop_at_36_per_pause_and_72_per_day(tmp_path,monkeypatch,cap,fields):
    from cloakup.autonomy import day_key
    w=_problem_world(tmp_path,monkeypatch)
    await _check_due(w,day=day_key(10_000.0),**fields)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    await _check_due(w)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    doc=w.db.get('page_recovery','page_problem')
    assert w.guards==[] and w.starts==[] and doc['result']=='capped' and doc['cap']==cap
    assert sum('已停止自动检查' in e and '点继续' in e for e in w.events)==1
    assert any(f.get('type')=='page_problem_check' and f.get('step')=='capped' for f in w.logged)


async def test_daily_page_problem_checks_carry_over_to_the_next_pause_and_reset_next_day(tmp_path,monkeypatch):
    from cloakup.autonomy import day_key
    w=_problem_world(tmp_path,monkeypatch)
    await _check_due(w,day=day_key(10_000.0),day_checks=71)
    w.guard_result='draft_present'
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    # 管理员恢复后又因草稿暂停：新的一次暂停从 0 次查起，但当天总数照算
    w.account.set_task('task',['case'],'running',actor='admin',reason='start_or_resume')
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    w.account.set_task('task',['case'],'paused',actor='system',reason='selection_blocked:draft_present')
    await _check_due(w)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    doc=w.db.get('page_recovery','page_problem')
    assert doc['checks']==0 and doc['result']=='capped' and doc['cap']=='daily' and len(w.guards)==1
    # 修正轮 1：每天的上限到第二天解除，同一次暂停接着查（每次暂停的次数照算）
    w.now[0]+=86400
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    doc=w.db.get('page_recovery','page_problem')
    assert len(w.guards)==2 and doc['day_checks']==1 and doc['result']=='waiting' and doc['member_checks']['task']['checks']==1


async def test_fix1_per_pause_checks_are_kept_per_task_when_another_task_pauses(tmp_path,monkeypatch):
    # 修正轮 1：另一个任务后来也暂停，不能把这个任务这次暂停已查的次数清零
    w=_problem_world(tmp_path,monkeypatch);w.guard_result='draft_present'
    await _check_due(w)
    for _ in range(3):
        await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
        w.db.put('page_recovery','page_problem',{**w.db.get('page_recovery','page_problem'),'next_at':0})
    w.now[0]+=60
    w.account.set_task('other',['other-case'],'paused',actor='system',reason='selection_blocked:login_required')
    await _check_due(w)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    counts=w.db.get('page_recovery','page_problem')['member_checks']
    assert counts['task']['checks']==4 and counts['other']['checks']==1
    # 这个任务用完 36 次后只停它的检查，另一个任务继续查
    doc=w.db.get('page_recovery','page_problem');doc['member_checks']['task']['checks']=36;doc['next_at']=0;w.db.put('page_recovery','page_problem',doc)
    w.guard_result=None
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    assert w.starts==[('other','system','page_recovered')]


async def test_fix1_off_chat_page_hint_says_to_go_back_to_the_chat_page(tmp_path,monkeypatch):
    # 修正轮 1：登录后 BOSS 停在别的页面（page_changed）：提示把执行浏览器回到“消息”沟通页；原因变了再说一次
    w=_problem_world(tmp_path,monkeypatch);w.guard_result='login_required'
    await _check_due(w)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    w.db.put('page_recovery','page_problem',{**w.db.get('page_recovery','page_problem'),'next_at':0})
    w.guard_result='page_changed'
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    [message]=[e for e in w.events if '不在沟通页' in e]
    assert '暂停期间只读检查执行浏览器' in message and '“消息”' in message
    assert sum('暂停期间只读检查执行浏览器' in e for e in w.events)==2


@pytest.mark.parametrize('actor,reason',[('admin','manual'),('system','platform_risk_notice'),('system','service_restart'),('system','executor_error:TimeoutError'),
                                         ('system','auto_restart_exhausted'),('system','selection_blocked:editor_unavailable'),('system','selection_blocked:page_changed')])
async def test_risk_notice_admin_and_other_pauses_are_never_rechecked_or_resumed(tmp_path,monkeypatch,actor,reason):
    w=_problem_world(tmp_path,monkeypatch,actor=actor,reason=reason)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    w.db.put('page_recovery','page_problem',{'id':'page_problem','next_at':0})
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    assert w.guards==[] and w.starts==[] and w.account.members()[0]['history'][-1]['reason']==reason


async def test_executor_error_marked_as_a_login_problem_is_rechecked_and_resumed(tmp_path,monkeypatch):
    # 11-26 10:37 登录失效：执行器因“BOSS 已显示登录表单”出错暂停（executor_error:SourcingError），workbench 在成员记录上标了 page_pause
    w=_problem_world(tmp_path,monkeypatch,reason='executor_error:SourcingError')
    member=w.account.members()[0];member['page_pause']={'reason':'login_required','at':member['history'][-1]['at'],'run_id':'run'}
    w.db.put('account_task','task',member)
    await _check_due(w)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    assert w.starts==[('task','system','page_recovered')]


async def test_stale_page_pause_mark_does_not_make_a_later_executor_error_eligible(tmp_path,monkeypatch):
    w=_problem_world(tmp_path,monkeypatch,reason='executor_error:TimeoutError')
    member=w.account.members()[0];member['page_pause']={'reason':'login_required','at':member['history'][-1]['at']-3600,'run_id':'old'}
    w.db.put('account_task','task',member)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    w.db.put('page_recovery','page_problem',{'id':'page_problem','next_at':0})
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    assert w.guards==[] and w.starts==[]


async def test_page_problem_is_not_checked_outside_the_execution_window(tmp_path,monkeypatch):
    w=_problem_world(tmp_path,monkeypatch,schedule=SCHEDULE,clock=_local(23,50))
    await _check_due(w)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    assert w.guards==[] and w.starts==[] and w.db.get('page_recovery','page_problem')['outside_window_until']>_local(23,50)


async def test_page_problem_resume_respects_an_admin_change_during_the_check(tmp_path,monkeypatch):
    w=_problem_world(tmp_path,monkeypatch)
    await _check_due(w)
    async def guard(session):
        w.account.set_task('task',['case'],'paused',actor='admin',reason='manual');return None
    monkeypatch.setattr(ap,'_chat_guard',guard)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    assert w.starts==[] and w.account.members()[0]['history'][-1]['actor']=='admin'


async def test_page_problem_check_skips_unfixable_preconditions_without_counting(tmp_path,monkeypatch):
    w=_problem_world(tmp_path,monkeypatch,blocker='当前环境与执行器尚未通过核验')
    await _check_due(w)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    doc=w.db.get('page_recovery','page_problem')
    assert w.guards==[] and doc['result']=='precondition' and doc['checks']==0 and '尚未通过核验' in doc['reason']
    assert sum('页面问题暂停期间未自动检查' in e for e in w.events)==1


async def test_page_problem_check_waits_for_the_browser_lock_and_environment_check(tmp_path,monkeypatch):
    import asyncio
    w=_problem_world(tmp_path,monkeypatch);await _check_due(w)
    w.manager.preflight_task=NS(done=lambda:False)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    w.manager.preflight_task=None
    w.manager._browser_diagnostic_lock=asyncio.Lock();await w.manager._browser_diagnostic_lock.acquire()
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    assert w.guards==[] and w.starts==[] and w.db.get('page_recovery','page_problem')['checks']==0


async def test_risk_notice_seen_during_a_page_problem_check_becomes_a_risk_pause_never_resumed(tmp_path,monkeypatch):
    from cloakup.access import PlatformRiskNotice
    w=_problem_world(tmp_path,monkeypatch);await _check_due(w)
    w.manager.platform_risk_stop=lambda job,notice,**kw:Workbench.platform_risk_stop(w.manager,job,notice,**kw)
    async def risky(session):raise PlatformRiskNotice('操作过于频繁')
    monkeypatch.setattr(ap,'_chat_guard',risky)
    with pytest.raises(PlatformRiskNotice):await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    member=w.account.members()[0]
    assert member['history'][-1]['reason']=='platform_risk_notice' and member['platform_risk']['text']=='操作过于频繁'
    async def fine(session):return None
    monkeypatch.setattr(ap,'_chat_guard',fine)
    w.db.put('page_recovery','page_problem',{**w.db.get('page_recovery','page_problem'),'next_at':0})
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    assert w.starts==[] and w.account.members()[0]['history'][-1]['reason']=='platform_risk_notice'


async def test_risk_notice_pauses_leftover_page_problem_members_even_if_the_run_already_had_one(tmp_path,monkeypatch):
    # 待机检查用的是旧运行记录：它上面已有风险提示时 platform_risk_stop 直接返回，仍要把这次的页面问题暂停改成风险提示暂停
    from cloakup.access import PlatformRiskNotice
    w=_problem_world(tmp_path,monkeypatch);await _check_due(w)
    w.job['platform_risk_notice']={'text':'旧提示','at':1}
    w.manager.platform_risk_stop=lambda job,notice,**kw:Workbench.platform_risk_stop(w.manager,job,notice,**kw)
    async def risky(session):raise PlatformRiskNotice('账号存在异常')
    monkeypatch.setattr(ap,'_chat_guard',risky)
    with pytest.raises(PlatformRiskNotice):await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    member=w.account.members()[0]
    assert member['history'][-1]['reason']=='platform_risk_notice' and member['platform_risk']['text']=='账号存在异常'


async def test_heal_safely_runs_both_the_page_heal_and_the_page_problem_check(tmp_path,monkeypatch):
    calls=[]
    async def heal(*a):calls.append('heal')
    async def recheck(*a):calls.append('recheck')
    monkeypatch.setattr(ap,'heal_paused_tasks',heal);monkeypatch.setattr(ap,'recheck_page_problem_pauses',recheck)
    await ap.heal_paused_tasks_safely(NS(),{'id':'run'},NS())
    assert calls==['heal','recheck']
    async def boom(*a):raise TypeError('x')
    monkeypatch.setattr(ap,'heal_paused_tasks',boom);monkeypatch.setattr(ap,'log',lambda *a,**k:None)
    await ap.heal_paused_tasks_safely(NS(),{'id':'run'},NS())  # 一边出错不影响另一边
    assert calls==['heal','recheck','recheck']


async def test_heal_safely_skips_the_page_heal_but_keeps_the_read_only_check_when_the_budget_is_used_up(monkeypatch):
    # 11-28 第二批 D：页面自愈要刷新、重开标签页（页面操作），预算用完时这一轮不做，也不白耗自愈次数；
    # 登录、验证、草稿暂停的只读检查不碰页面、不受预算限制，照常进行。
    calls=[]
    async def heal(*a):calls.append('heal')
    async def recheck(*a):calls.append('recheck')
    monkeypatch.setattr(ap,'heal_paused_tasks',heal);monkeypatch.setattr(ap,'recheck_page_problem_pauses',recheck)
    manager=NS(account_execution=NS(action_budget=lambda now=None:{'exhausted':'hour'}))
    await ap.heal_paused_tasks_safely(manager,{'id':'run'},NS())
    assert calls==['recheck']


async def test_heal_safely_skips_the_page_heal_without_budget_headroom(monkeypatch):
    # 11-28 二批终审：页面自愈（刷新、重开标签页、从菜单进入）要连着做完；剩下的页面操作不到 ACTION_HEADROOM 次就这一轮不做，只读检查照常。
    from cloakup.account_execution import ACTION_HEADROOM
    calls=[];asked=[]
    async def heal(*a):calls.append('heal')
    async def recheck(*a):calls.append('recheck')
    monkeypatch.setattr(ap,'heal_paused_tasks',heal);monkeypatch.setattr(ap,'recheck_page_problem_pauses',recheck)
    manager=NS(account_execution=NS(action_budget=lambda now=None:{'exhausted':None},budget_headroom=lambda need:asked.append(need) or False))
    await ap.heal_paused_tasks_safely(manager,{'id':'run'},NS())
    assert calls==['recheck'] and set(asked)=={ACTION_HEADROOM}  # 12-24：页面空白暂停的复查也会刷新，同样先看预算


async def test_draft_pause_is_not_checked_while_an_executor_drives_the_page_for_another_task(tmp_path,monkeypatch):
    # 11-28 二批终审：输入框草稿暂停的检查读的是执行器当前所在页面。另一个任务在运行时，执行器正开着别的会话：
    # 看到空输入框会误恢复，看到别的页面会记 page_changed、白耗次数并让管理员去动执行器正在用的浏览器。现在有执行器在操作页面时不查草稿暂停。
    w=_problem_world(tmp_path,monkeypatch)
    w.account.set_task('other',['case-b'],'running',actor='admin',reason='start_or_resume')
    await _check_due(w)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    doc=w.db.get('page_recovery','page_problem')
    assert w.guards==[] and w.starts==[] and doc.get('checks',0)==0 and doc.get('day_checks',0)==0
    # 执行器待机（没有运行中的任务）时照常检查、恢复。
    w.account.set_task('other',['case-b'],'paused',actor='admin',reason='manual')
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    assert len(w.guards)==1 and w.starts==[('task','system','page_recovered')]


async def test_page_changed_is_not_counted_or_sent_to_the_admin_while_an_executor_drives_the_page(tmp_path,monkeypatch):
    # 11-28 二批终审：登录失效暂停期间另一个任务在运行，执行器不在沟通页是它自己在操作，不算一次检查、不让管理员把浏览器切回沟通页。
    w=_problem_world(tmp_path,monkeypatch,reason='selection_blocked:login_required');w.guard_result='page_changed'
    w.account.set_task('other',['case-b'],'running',actor='admin',reason='start_or_resume')
    await _check_due(w)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    doc=w.db.get('page_recovery','page_problem')
    assert len(w.guards)==1 and w.starts==[] and doc['checks']==0 and doc['day_checks']==0
    assert not any('不在沟通页' in e for e in w.events) and doc['next_at']>0


@pytest.mark.real_limits
async def test_page_heal_touches_nothing_outside_the_window_ceiling(tmp_path,monkeypatch):
    # 11-28 警告后降强度 Fix round 1（真实上限）：页面自愈会刷新、重开标签页；执行时段上限外（任务没有时段设置也一样）不做，上限内才做并恢复。
    from cloakup import task_policy as tp
    monkeypatch.setattr(tp,'BOSS_WINDOW_CEILING',{**tp.BOSS_WINDOW_CEILING_DEFAULT,'weekdays':[]})
    w=_page_blocked_world(tmp_path,monkeypatch);await _due(w)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    assert w.heals==[] and w.starts==[]
    monkeypatch.setattr(tp,'BOSS_WINDOW_CEILING',{**tp.BOSS_WINDOW_CEILING_DEFAULT,'weekdays':[0,1,2,3,4,5,6],'windows':[{'start':'00:00','end':'23:59'}]})
    doc=w.db.get('page_recovery','boss');doc.update(next_at=0);w.db.put('page_recovery','boss',doc)
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    assert w.heals==[('chat',True)] and w.starts==[('task','system','page_recovered')]


async def test_page_problem_checks_are_kept_per_platform(tmp_path,monkeypatch,liepin_adapter):
    # 11-29 猎聘第 2 批 Task 2：页面问题检查记录按平台分键；BOSS 仍是 page_recovery/page_problem，猎聘是 page_problem:liepin，各自只管本平台的任务。
    w=_problem_world(tmp_path,monkeypatch)
    w.account.set_task('lp',['case-l'],'running',actor='admin',reason='start_or_resume',env='liepin:default')
    w.account.set_task('lp',['case-l'],'paused',actor='system',reason='selection_blocked:draft_present',env='liepin:default')
    await ap.recheck_page_problem_pauses(w.manager,w.job,NS(platform='liepin',page=w.session.page))
    assert w.db.get('page_recovery','page_problem:liepin')['task_ids']==['lp']
    with pytest.raises(FileNotFoundError):w.db.get('page_recovery','page_problem')
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    assert w.db.get('page_recovery','page_problem')['task_ids']==['task'] and w.db.get('page_recovery','page_problem:liepin')['task_ids']==['lp']


async def test_boss_page_heal_never_touches_liepin_members(tmp_path,monkeypatch,liepin_adapter):
    # 11-29 猎聘第 2 批 Task 4：BOSS 会话的沟通页自愈只管 BOSS 环境的任务；同样因页面打不开暂停的猎聘任务不进记录、不被恢复。
    w=_page_blocked_world(tmp_path,monkeypatch)
    w.account.set_task('lp',['case-l'],'running',actor='admin',reason='start_or_resume',env='liepin:default')
    w.account.set_task('lp',['case-l'],'paused',actor='system',reason='selection_blocked:editor_unavailable',env='liepin:default')
    await _due(w)
    assert w.db.get('page_recovery','boss')['task_ids']==['task']
    await ap.heal_paused_tasks(w.manager,w.job,w.session)
    assert w.starts==[('task','system','page_recovered')]
    assert next(m for m in w.account.members() if m['id']=='lp')['status']=='paused'


async def test_readonly_platform_skips_page_heal_but_still_rechecks_page_problems(tmp_path,monkeypatch,liepin_adapter):
    # 没有页面自愈的平台（self_heal=False）：安全点不刷新、不重开标签页，只做页面问题暂停的只读检查。
    seen=[]
    async def heal(manager,job,session):seen.append('heal')
    async def recheck(manager,job,session):seen.append('recheck')
    monkeypatch.setattr(ap,'heal_paused_tasks',heal);monkeypatch.setattr(ap,'recheck_page_problem_pauses',recheck)
    account=AccountExecution(Database(tmp_path))
    manager=NS(account_execution=account)
    await ap.heal_paused_tasks_safely(manager,{'id':'run'},NS(platform='liepin'))
    assert seen==['recheck']
    await ap.heal_paused_tasks_safely(manager,{'id':'run'},NS())
    assert seen==['recheck','heal','recheck']


async def test_liepin_unknown_dialog_pause_is_never_resumed_by_the_system(tmp_path,monkeypatch):
    # 11-29 审阅修复 A1a（BOSS 11-28 被警告后；猎聘真实风控字样没见过）：看不懂的弹窗暂停（executor_error + page_pause=unknown_dialog）只能管理员恢复。
    # 暂停期间的只读检查不看这种暂停：弹窗自己消失、页面正常了系统也不继续（原来约 10 分钟后按 page_recovered 自动继续）。
    w=_problem_world(tmp_path,monkeypatch,reason='executor_error:SourcingError')
    member=w.account.members()[0];member['page_pause']={'reason':'unknown_dialog','at':member['history'][-1]['at'],'run_id':'run'}
    w.db.put('account_task','task',member)
    from cloakup.selection_recovery import page_problem,admin_only_pause,recheckable_problem
    assert page_problem(w.account.members()[0])=='unknown_dialog' and admin_only_pause(w.account.members()[0]) and recheckable_problem(w.account.members()[0]) is None
    w.guard_result=None  # 弹窗已经不在了、页面正常
    for _ in range(3):
        await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
        try:doc=w.db.get('page_recovery','page_problem');w.db.put('page_recovery','page_problem',{**doc,'next_at':0})
        except FileNotFoundError:pass
    assert w.starts==[] and w.guards==[] and w.account.members()[0]['status']=='paused'
    assert not [e for e in w.events if '自动继续' in e]


async def test_unknown_dialog_seen_during_a_page_problem_check_ends_the_automatic_checks(tmp_path,monkeypatch):
    # 11-29 审阅修复 A1a：因登录失效暂停的任务，暂停期间的只读检查看到了看不懂的弹窗：这次暂停从此只能管理员恢复，
    # 之后弹窗自己消失、登录也好了，系统也不再检查、不再继续；事件说清看到了什么、做了什么、要管理员做什么，只说一次。
    w=_problem_world(tmp_path,monkeypatch)
    from cloakup.selection_recovery import page_problem,admin_only_pause,recheckable_problem
    assert recheckable_problem(w.account.members()[0])==page_problem(w.account.members()[0])
    w.guard_result='unknown_dialog'
    await _check_due(w)
    await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
    member=w.account.members()[0]
    assert w.starts==[] and member['status']=='paused' and admin_only_pause(member) and recheckable_problem(member) is None
    stopped=[e for e in w.events if '未识别的弹窗' in e]
    assert len(stopped)==1 and '不会自行继续' in stopped[0] and '管理员' in stopped[0] and '任务页点继续' in stopped[0] and '自动继续任务' not in stopped[0]
    from cloakup import daily_report as dr
    assert dr._classify({'message':stopped[0]})==('page_problem','stopped')
    w.guard_result=None;guards=len(w.guards)
    for _ in range(3):
        await ap.recheck_page_problem_pauses(w.manager,w.job,w.session)
        try:doc=w.db.get('page_recovery','page_problem');w.db.put('page_recovery','page_problem',{**doc,'next_at':0})
        except FileNotFoundError:pass
    assert w.starts==[] and len(w.guards)==guards and len([e for e in w.events if '未识别的弹窗' in e])==1
    # 管理员恢复后再因登录失效暂停，是新的一次暂停：照常只读检查、页面正常自动继续。
    w.now[0]+=600;w.account.set_task('task',['case'],'running',actor='admin',reason='start_or_resume')
    w.now[0]+=600;w.account.set_task('task',['case'],'paused',actor='system',reason='selection_blocked:login_required')
    assert not admin_only_pause(w.account.members()[0]) and recheckable_problem(w.account.members()[0])=='login_required'


async def test_recovery_without_a_named_chat_passes_once_the_list_reads_12_06(tmp_path, monkeypatch):
    # 12-06 9:49 BOSS 现场：一条会话在列表里没找到（target_row_missing），异常没带会话编号，恢复记录里 failures 为空；12-04 起恢复轮只打开要核验的会话，
    # 没有具体会话就一个都不打开，却仍要求“至少打开过一个会话”才算核验通过 → 10:19、10:53 两轮都判 target_unverified，第 3 次暂停整个 BOSS 任务。
    # 现在：没有具体待核会话的恢复轮，沟通列表正常读完就算通过（页面级问题照旧由读取本身抛出），任务继续。
    clock=[1000.0];contacts=[]
    monkeypatch.setattr(ap.time,'time',lambda:clock[0])
    db=Database(tmp_path);account=AccountExecution(db);account.set_task('task',['case'],'running')
    cases={'case':{'id':'case','job':{'label':'case'},'anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'candidates':{}}}
    class Finished(Exception):pass
    async def checkpoint(job):pass
    async def sleep(seconds):
        clock[0]+=seconds
        if next(m for m in account.members() if m['id']=='task')['status']=='paused':raise AssertionError('无具体待核会话的恢复轮不该暂停整个任务')
    async def sync(manager,job,session,case):
        assert job['params']['read_only'] is True;return 0
    async def repair(session):return {'status':'recovered'}
    async def contact(manager,job,session,case):contacts.append(case['id']);raise Finished()
    monkeypatch.setattr(ap.asyncio,'sleep',sleep);monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap,'first_contact',contact)
    monkeypatch.setattr(boss_chat,'recover_chat_selection',repair)
    job={'id':'run','created':1000,'status':'running','params':{'new_contacts':True},'account_runner':True,
         'selection_recovery':{'case':{'incident_id':'i','task_id':'task','status':'retrying','attempts':2,'next_check_at':1000,'updated_at':900,'failures':[],'reason':'等待恢复'}}}
    manager=NS(account_execution=account,cases=NS(load=lambda cid:cases[cid],save=lambda c:cases.__setitem__(c['id'],c),list=lambda:list(cases.values())),jobs={'run':job},
        definitions=NS(get=lambda tid:{'config':{'sourcing_mode':'continuous'}}),checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:None)
    with pytest.raises(Finished):await ap.run_account_executor(manager,job,object())
    assert job['selection_recovery']['case']['status']=='recovered' and contacts==['case']
    assert next(m for m in account.members() if m['id']=='task')['status']=='running'


def test_a_moving_or_obscured_row_sets_aside_only_that_chat_12_06(tmp_path):
    # 12-06 16:59、17:17、17:48 BOSS 现场：同一条会话（525701993-0）三次判“会话列表仍在移动或被遮挡”（来新消息时列表在刷新），
    # 第 3 次按页面级问题暂停了整个 BOSS 任务；事后看页面完全正常。行在移动、被遮挡、不在可点区域都只属于这一条会话：只放下这一条，任务继续。
    from cloakup.selection_recovery import failure, ISOLATABLE_REASONS
    assert {'moving_or_obscured', 'outside_viewport'} <= set(ISOLATABLE_REASONS)
    manager,job,account,store=_failure_env(tmp_path,{'attempts':2,'failures':['525701993-0'],'chat_attempts':{'525701993-0':2},'last_failed_chat_id':'525701993-0'})
    exc=boss_chat.ChatSelectionUnavailable('会话列表仍在移动或被遮挡，下轮重新读取',stage='stability',reason='moving_or_obscured');exc.chat_id='525701993-0'
    record=failure(manager,job,{'id':'case'},exc)
    assert record['status']=='deferred' and store['case']['deferred_chat_ids']==['525701993-0']
    assert next(m for m in account.members() if m['id']=='task')['status']=='running'
