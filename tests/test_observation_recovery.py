import json
from types import SimpleNamespace as NS

import pytest

from cloakup import autopilot as ap, boss_contact as bc
from cloakup.account_execution import AccountExecution
from cloakup.attention import AttentionStore
from cloakup.sourcing import SourcingError
from cloakup.storage import Database
from cloakup.workbench import Workbench, _exception_frames

pytestmark = pytest.mark.usefixtures('no_jitter')


async def test_only_snapshot_timeouts_become_recoverable():
    error=TimeoutError()
    async def observe(*args,**kwargs):raise error
    with pytest.raises(bc.ObservationUnavailable) as caught:
        await bc._observation(NS(observe=observe))
    assert caught.value.__cause__ is error
    assert '页面读取超时' in str(caught.value)
    async def other_error(*args,**kwargs):raise ValueError('invalid snapshot')
    with pytest.raises(ValueError):await bc._observation(NS(observe=other_error))


async def test_click_timeout_is_not_reclassified_or_retried(monkeypatch):
    calls=[]
    async def find(*args,**kwargs):return NS(index=4),None
    async def click(index):
        calls.append(index)
        raise TimeoutError()
    monkeypatch.setattr(bc,'_find',find)
    with pytest.raises(TimeoutError):await bc._click(NS(click=click),'发送')
    assert calls==[4]


@pytest.mark.parametrize('failure_count',[1,3])
async def test_account_read_backoff_recovers_or_stops_after_three(tmp_path,monkeypatch,failure_count):
    clock=[1000.0];attempts=[];contacts=[];events=[]
    monkeypatch.setattr(ap.time,'time',lambda:clock[0])
    db=Database(tmp_path);account=AccountExecution(db)
    account.set_task('task',['case'],'running')
    case={'id':'case','anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'candidates':{}}
    class Finished(Exception):pass
    async def checkpoint(job):pass
    async def sleep(seconds):clock[0]+=seconds
    async def sync(*args):
        attempts.append(clock[0])
        if len(attempts)<=failure_count:raise bc.ObservationUnavailable('沟通页面读取超时')
        return 1
    async def contact(*args):
        contacts.append(clock[0])
        raise Finished()
    monkeypatch.setattr(ap.asyncio,'sleep',sleep)
    monkeypatch.setattr(ap,'sync_and_follow',sync)
    monkeypatch.setattr(ap,'first_contact',contact)
    manager=NS(account_execution=account,cases=NS(load=lambda cid:case,list=lambda:[case]),
        definitions=NS(get=lambda tid:{'config':{'sourcing_mode':'continuous'}}),
        checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:events.append(args[-1]))
    job={'id':'run','mode':'boss_autopilot','params':{'new_contacts':True}}
    if failure_count==1:
        with pytest.raises(Finished):await ap.run_account_executor(manager,job,object())
        assert contacts==[2200]  # 11-28 警告后降强度：重读不快于收件轮询下限 1200 秒（配置 120 按 1200 算）
        assert job['read_recovery']=={}
        assert job['case_results']['case']['status']=='running'
    else:
        with pytest.raises(SourcingError,match='连续 3 次读取超时') as caught:
            await ap.run_account_executor(manager,job,object())
        assert not contacts
        assert job['read_recovery']['case']['next_check_at'] is None
        assert job['read_recovery']['case']['attempts']==3
        # Existing failure reconciliation makes exhausted recovery actionable.
        job.update(status='failed',error=str(caught.value))
        todos=AttentionStore(db).reconcile([job],[])
        assert not any(t['status']!='resolved' for t in todos)
    assert attempts==[1000+1200*i for i in range(len(attempts))]


def test_error_trace_contains_locations_without_locals_or_source():
    secret='private-runtime-value-do-not-export'
    try:
        try:raise TimeoutError()
        except TimeoutError as exc:raise bc.ObservationUnavailable('snapshot unavailable') from exc
    except bc.ObservationUnavailable as exc:
        frames=_exception_frames(exc)
    assert frames and all(set(frame)=={'file','function','line'} for frame in frames)
    assert all(frame['file']=='test_observation_recovery.py' and frame['line']>0 for frame in frames)
    assert secret not in json.dumps(frames)


def test_read_retry_is_visible_without_slow_progress_warning():
    job={'id':'run','status':'running','autopilot_stage':'read_retry','events':[{'at':1}],
         'created':1,'next_check_at':500}
    manager=NS(busy=lambda:job,jobs={'run':job},active_session=None,boss_session=None,
        browser_alive=lambda session:False,service_instance_id='service',monitor_heartbeat=1)
    status=Workbench.runtime_status(manager)
    assert status['task_state']=='页面读取待重试'
    assert status['next_check_at']==500 and not status['slow_progress']


def _two_case_executor(tmp_path,monkeypatch,failing):
    """两个岗位同一任务；failing 里的岗位每次读取都超时，其余正常。返回 (manager, job, attempts, events, logs, clock)。"""
    clock=[1000.0];attempts=[];events=[];logs=[]
    monkeypatch.setattr(ap.time,'time',lambda:clock[0])
    # 这些用例只看放下与恢复的次序，沿用 120 秒的收件间隔；收件轮询下限（1200 秒）另有用例。
    monkeypatch.setattr('cloakup.account_execution.POLL_FLOOR_SECONDS',120)
    db=Database(tmp_path);account=AccountExecution(db)
    account.set_task('task',['a','b'],'running')
    cases={cid:{'id':cid,'anonymous_job':{'role':'岗位','requirements':['沟通能力好']},'autonomy':{'enabled':True,'poll_seconds':120},'candidates':{}} for cid in ('a','b')}
    async def checkpoint(job):pass
    async def sleep(seconds):clock[0]+=seconds
    async def sync(manager,job,session,case):
        attempts.append((case['id'],clock[0]))
        if case['id'] in failing:raise bc.ObservationUnavailable('沟通页面读取超时')
        return 1
    monkeypatch.setattr(ap.asyncio,'sleep',sleep)
    monkeypatch.setattr(ap,'sync_and_follow',sync)
    from cloakup import logbook
    monkeypatch.setattr(logbook,'log',lambda stream,**fields:logs.append((stream,fields)))
    manager=NS(account_execution=account,cases=NS(load=lambda cid:cases[cid],save=lambda case:cases.__setitem__(case['id'],case),store=cases,list=lambda:list(cases.values())),
        definitions=NS(get=lambda tid:{'config':{'sourcing_mode':'continuous'}}),
        checkpoint=checkpoint,persist=lambda job:None,event=lambda *args:events.append(args[-1]))
    job={'id':'run','mode':'boss_autopilot','params':{}}
    return manager,job,attempts,events,logs,clock


async def test_one_job_read_timeouts_hold_only_that_job(tmp_path,monkeypatch):
    # 11-27 15:55 沟通页超时停整单：一个岗位连续 3 次读取超时，整个账号任务（所有岗位）被暂停。
    # 改为只放下该岗位约 30 分钟（jitter(1800)），其他岗位本轮及之后照常同步，不抛出页面级错误。
    manager,job,attempts,events,logs,clock=_two_case_executor(tmp_path,monkeypatch,{'a'})
    class Done(Exception):pass
    stop_at=1000+1800+600
    original=manager.checkpoint
    async def checkpoint(job):
        if clock[0]>stop_at:raise Done()
        await original(job)
    manager.checkpoint=checkpoint
    with pytest.raises(Done):await ap.run_account_executor(manager,job,object())
    a=[t for cid,t in attempts if cid=='a'];b=[t for cid,t in attempts if cid=='b']
    third=a[2]
    # 第 3 次超时后放下约 1800 秒：期间不再读取 a，到期后再读一次。
    assert all(t>=third+1800 for t in a[3:]) and len(a)>=4
    # 其他岗位不受影响：a 被放下之后 b 仍按收件间隔继续同步。
    assert [t for t in b if t>third]
    hold=job['read_recovery']['a']
    assert hold['attempts']>=3 and hold['held_until']>=third+1800
    assert any('只放下该岗位约 30 分钟' in e and '不需要' in e for e in events)
    assert not any('连续 3 次读取超时' in e for e in events)
    state=[f for s,f in logs if s=='state' and f.get('type')=='job_read_held']
    assert state and state[0]['case_id']=='a' and state[0]['actor']=='executor' and state[0]['reason']=='consecutive_read_timeouts'


async def test_all_jobs_read_timeouts_still_stop_as_page_level(tmp_path,monkeypatch):
    # 11-28 第一批 B：同一轮所有岗位都连续超时才是页面级问题，仍按原样抛出，交给页面自愈和执行器看护。
    manager,job,attempts,events,logs,clock=_two_case_executor(tmp_path,monkeypatch,{'a','b'})
    with pytest.raises(SourcingError,match='连续 3 次读取超时'):
        await ap.run_account_executor(manager,job,object())
    assert {cid for cid,_ in attempts}=={'a','b'}
    assert all(job['read_recovery'][cid]['attempts']>=3 for cid in ('a','b'))


async def test_page_level_read_timeout_message_matches_the_automatic_restart(tmp_path,monkeypatch):
    # 11-28 终审：页面级读取超时的报错还写着“请处理任务异常待办后重新启动”，实际由执行器看护自动重启。
    from cloakup import workbench as web
    manager,job,attempts,events,logs,clock=_two_case_executor(tmp_path,monkeypatch,{'a','b'})
    with pytest.raises(SourcingError) as caught:await ap.run_account_executor(manager,job,object())
    text=str(caught.value)
    assert '连续 3 次读取超时' in text and '自动重启' in text and '不会重复发送' in text and '处理任务异常待办后重新启动' not in text
    assert not web.error_needs_admin(caught.value)


def _run_until(manager,job,clock,stop_at):
    class Done(Exception):pass
    original=manager.checkpoint
    async def checkpoint(job):
        if clock[0]>stop_at:raise Done()
        await original(job)
    manager.checkpoint=checkpoint
    async def go():
        with pytest.raises(Done):await ap.run_account_executor(manager,job,object())
        manager.checkpoint=original
    return go()


async def test_job_held_three_times_raises_a_todo_until_it_reads_again(tmp_path,monkeypatch):
    # 11-28 终审：一个岗位一直读不出来，每 30 分钟放下一次、无限循环，没有任何待办。连续放下 3 次就出待办（只能随真实状态关闭），读取成功后自动关闭。
    from cloakup.attention import AUTO_CLOSE_ONLY
    failing={'a'}
    manager,job,attempts,events,logs,clock=_two_case_executor(tmp_path,monkeypatch,failing)
    cases=manager.cases.store
    for cid in cases:cases[cid]['job']={'label':'岗位'+cid}
    store=AttentionStore(Database(tmp_path/'attention'))
    AccountExecution(store.db).set_task('task',['a','b'],'running')  # 待办只给仍在运行中任务里的岗位（11-28 终审复核）
    def todos():return [t for t in store.reconcile([],list(cases.values())) if t['kind']=='job_read_held']
    await _run_until(manager,job,clock,1000+1800+600)
    assert cases['a']['read_hold']['holds']==2 and not todos()
    await _run_until(manager,job,clock,1000+3*1800+1800)
    assert cases['a']['read_hold']['holds']>=3 and 'read_hold' not in cases['b']
    [todo]=todos()
    assert todo['status']=='pending' and todo['case_id']=='a' and 'job_read_held' in AUTO_CLOSE_ONLY and todo['manual_close'] is False
    for word in ('岗位a','连续','其他岗位照常','执行浏览器','自动关闭'):assert word in todo['detail']
    assert any('只放下该岗位约 30 分钟' in e and '待办' in e for e in events)
    held=[f for s,f in logs if s=='state' and f.get('type')=='job_read_held']
    assert held[-1]['holds']>=3
    # 读取恢复正常：放下计数清掉，待办自动关闭。
    failing.clear()
    await _run_until(manager,job,clock,clock[0]+1800+600)
    assert 'read_hold' not in cases['a']
    assert todos()[0]['status']=='resolved'


async def test_job_read_hold_survives_an_executor_restart(tmp_path,monkeypatch):
    # 11-28 终审：放下记录只在运行记录上，执行器被看护重启后新运行立即重读被放下的岗位。改为放下记录存在岗位上，新运行接着放下到期。
    manager,job,attempts,events,logs,clock=_two_case_executor(tmp_path,monkeypatch,{'a'})
    manager.cases.store['a']['read_hold']={'holds':1,'held_until':clock[0]+1200,'attempts':3,'at':clock[0]-600}
    await _run_until(manager,job,clock,clock[0]+1000)
    assert not [t for cid,t in attempts if cid=='a'] and [t for cid,t in attempts if cid=='b']
    assert job['case_results']['a']['held_until']==1000+1200
