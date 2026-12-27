import copy
import pytest
from cloakup.storage import Database
from cloakup.attention import AttentionStore,sourcing_overview


def test_access_dedup_clear_and_reopen(tmp_path):
    s=AttentionStore(Database(tmp_path));r={'id':'a'*32,'status':'waiting','interaction':{'kind':'browser_capacity','prompt':'等待名额'}}
    first=s.reconcile([r],[]);assert len(first)==1 and first[0]['status']=='pending'
    assert len(s.reconcile([r],[])[0]['history'])==1
    with pytest.raises(ValueError):s.update(first[0]['id'],{'status':'resolved','note':'已登录'})
    r['interaction']=None;r['status']='running'
    assert s.reconcile([r],[])[0]['status']=='resolved'
    r['interaction']={'kind':'browser_capacity'}
    reopened=s.reconcile([r],[])[0]
    assert reopened['status']=='pending' and reopened['history'][-1]['action']=='reopened'
    assert AttentionStore(Database(tmp_path)).db.list('attention')[0]['id']==first[0]['id']


def test_questions_and_manual_notes_never_send_or_clear_delivery(tmp_path):
    db=Database(tmp_path);s=AttentionStore(db)
    case={'id':'c'*32,'job':{'label':'Test'},'candidates':{'one':{'id':'one','inbox':[{'external_id':'in1','text':'社保怎么缴纳？'}],'outbox':[{'id':'m1','status':'delivery_unknown'}]}}}
    unchanged=copy.deepcopy(case)
    todos=s.reconcile([], [case]);assert len(todos)==1
    q=next(t for t in todos if t['kind']=='question')
    with pytest.raises(ValueError):s.update(q['id'],{'status':'resolved','note':''})
    s.update(q['id'],{'status':'resolved','note':'顾问已在平台接续'})
    assert next(t for t in s.reconcile([],[case]) if t['id']==q['id'])['status']=='resolved'
    assert not any(t['kind']=='delivery' for t in todos)
    assert case==unchanged
    assert db.list('run')==[]
    case['candidates']['one']['inbox']=[{'external_id':'in2','text':'好的谢谢'}]
    assert not any(t['kind']=='question' and t['status']=='pending' for t in s.reconcile([],[case]))


def test_old_receipt_reminders_retire_without_changing_evidence_or_replay_lock(tmp_path):
    from cloakup.action_gateway import ActionLedger,ActionBlocked
    import hashlib
    db=Database(tmp_path);store=AttentionStore(db);ledger=ActionLedger(db)
    ident=hashlib.sha256(b'delivery:old').hexdigest()[:32]
    db.put('attention',ident,{'id':ident,'kind':'delivery','title':'消息回执核验超时，请管理员处理',
                             'status':'pending','created_at':1,'updated_at':1,'history':[{'at':1,'action':'created'}]})
    op=ledger.claim(task_id='case:case',resource='candidate:p',capability='send_message',identity='old',run_id='r')
    ledger.transition(op,'executing');ledger.transition(op,'unknown',reason='missing receipt')
    case={'id':'case','job':{'label':'岗位'},'candidates':{'p':{'id':'p','inbox':[],
        'outbox':[{'id':'old','status':'delivery_unknown','verification':{'requires_admin':True}}]}}}
    original=copy.deepcopy(case)
    todos=store.reconcile([], [case]);retired=next(t for t in todos if t['id']==ident)
    assert retired['status']=='resolved' and retired['auto_resolved']
    assert retired['retired_reason']=='routine_delivery_observation'
    assert '未改变发送状态' in retired['history'][-1]['note']
    assert case==original and ledger.get(op)['state']=='unknown'
    with pytest.raises(ActionBlocked):ledger.claim(task_id='case:case',resource='candidate:p',capability='send_message',identity='old')
    assert not any(t['kind'] in ('delivery','action') and t['status']=='pending' for t in todos)
    assert len(store.reconcile([], [case])[0]['history'])==2


@pytest.mark.parametrize('status',['delivered','read'])
def test_delivered_or_read_messages_never_create_receipt_todos(tmp_path,status):
    store=AttentionStore(Database(tmp_path))
    case={'id':'case','job':{'label':'岗位'},'candidates':{'p':{'id':'p','inbox':[],
        'outbox':[{'id':'m','status':'sent','receipt':{'delivery_status':status},'sent_at':1}]}}}
    assert store.reconcile([], [case])==[]


def test_old_superseded_failures_do_not_flood_todos(tmp_path):
    s=AttentionStore(Database(tmp_path))
    runs=[{'id':'a'*32,'task_id':'task','created':1,'status':'failed','error':'old'}, {'id':'b'*32,'task_id':'task','created':2,'status':'running'}]
    assert s.reconcile(runs,[])==[]


def test_generic_operator_and_planning_failures_create_recoverable_todos(tmp_path):
 db=Database(tmp_path);s=AttentionStore(db)
 db.put('planning_request','p',{'id':'p','task_id':'task','status':'failed','error':'model unavailable'})
 run={'id':'run','status':'waiting','interaction':{'id':'q','kind':'reply','prompt':'Please clarify goal'}}
 todos=s.reconcile([run],[])
 assert {t['kind'] for t in todos}=={'operator','planning'}
 db.put('planning_request','p',{'id':'p','task_id':'task','status':'succeeded'})
 run['interaction']=None;run['status']='running'
 assert all(t['status']=='resolved' for t in s.reconcile([run],[]))


def test_platform_cards_and_routine_interest_do_not_create_fact_questions(tmp_path):
 from cloakup.storage import Database
 from cloakup.attention import AttentionStore
 store=AttentionStore(Database(tmp_path))
 texts=['对方想发送附件简历给您，您是否同意\n拒绝\n同意','我想要和您交换微信，您是否同意\n拒绝\n同意','BOSS好😆，我对这份工作很感兴趣，你看我有机会深入沟通下吗？','底薪、提成是如何的？']
 c={'id':'c','job':{'label':'岗位'},'candidates':{'p':{'id':'p','status':'waiting_reply','inbox':[{'external_id':str(i),'text':t} for i,t in enumerate(texts)],'outbox':[]}}}
 todos=store.reconcile([], [c]);assert len(todos)==1 and todos[0]['question']==texts[-1]


def test_browser_failures_stay_with_the_executor_and_login_still_alerts(tmp_path):
 store=AttentionStore(Database(tmp_path))
 old={'id':'old','mode':'boss_contact','created':1,'status':'failed','params':{'case_id':'c'},'error':'核对期间资料或草稿已变化；未进行联系'}
 assert store.reconcile([old],[])==[]
 old['error']='发送超时，回执未知'
 assert store.reconcile([old],[])==[]
 old['error']='登录已失效，请重新登录'
 assert store.reconcile([old],[])[0]['kind']=='execution'


def test_missing_knowledge_is_sent_without_waiting_for_the_browser(tmp_path):
 store=AttentionStore(Database(tmp_path))
 store.db.put('disclosure_consent','recruiting-conversation',{'mode':'anonymous_conversation','host':'example.invalid','enabled':True})
 case={'id':'case','job':{'label':'岗位'},'faq':[],'candidates':{'p':{'id':'p','status':'waiting_reply','inbox':[{'external_id':'q1','text':'结算周期是多久？'}],'outbox':[],'decision_hold':{'reason':'对话仍有无法可靠脱敏的片段','retry_at':9e9},'platform_actions':[{'id':'a1','kind':'ask_resume','status':'awaiting_verification'}]}}}
 todos=store.reconcile([], [case])
 assert len(todos)==1 and todos[0]['kind']=='question' and todos[0]['question']=='结算周期是多久？'
 case['faq']=[{'question':'结算周期是多久？','answer':'按已确认的结算周期回复。','variants':[],'enabled':True}]
 assert all(t['status']=='resolved' for t in store.reconcile([], [case]))


def test_blank_detail_recovery_is_not_sent_to_the_operator(tmp_path):
    store=AttentionStore(Database(tmp_path))
    run={'id':'run','status':'running','created':1,'selection_recovery':{'case':{
        'status':'blocked','task_id':'task','incident_id':'pane','attempts':3,'updated_at':1,
        'diagnostics':{'reason':'detail_not_open'},'reason':'右侧详情尚未打开'}}}
    assert store.reconcile([run],[{'id':'case','job':{'label':'岗位'},'candidates':{}}])==[]
    run['selection_recovery']['case'].update(status='deferred',diagnostics={'reason':'header_job_unverified'})
    assert store.reconcile([run],[{'id':'case','job':{'label':'岗位'},'candidates':{}}])==[]


def test_selection_recovery_escalates_once_and_closes_only_after_verified_recovery(tmp_path):
 db=Database(tmp_path);store=AttentionStore(db)
 case={'id':'case','job':{'label':'岗位'},'candidates':{}}
 state={'status':'retrying','task_id':'task','incident_id':'episode-one','attempts':1,'max_attempts':3,
        'reason':'会话列表尚未稳定','failures':['private-chat-id'],'diagnostics':['not_clickable'],'updated_at':1}
 run={'id':'run','status':'running','account_runner':True,'created':1,'selection_recovery':{'case':state}}
 assert store.reconcile([run],[case])==[]
 state.update(status='blocked',attempts=3,updated_at=2)
 todo=store.reconcile([run],[case])[0]
 assert todo['kind']=='execution_recovery' and todo['task_id']=='task' and todo['case_id']=='case'
 assert todo['recovery_attempts']==3 and todo['job_label']=='岗位'
 assert 'private-chat-id' not in str(todo) and 'diagnostics' not in todo
 assert len(store.reconcile([run],[case]))==1
 assert len(store.reconcile([run],[case])[0]['history'])==1
 with pytest.raises(ValueError):store.update(todo['id'],{'status':'resolved','note':'开始运行了'})
 store.update(todo['id'],{'status':'in_progress','note':'已接管检查页面'})
 state.update(status='retrying',updated_at=3)
 assert store.reconcile([run],[case])[0]['status']=='in_progress'
 assert store.reconcile([], [case])[0]['status']=='in_progress'
 state.update(status='recovered',updated_at=4)
 cleared=store.reconcile([run],[case])[0]
 assert cleared['status']=='resolved' and cleared['auto_resolved']
 state.update(status='blocked',incident_id='episode-two',updated_at=5)
 again=store.reconcile([run],[case])
 assert len(again)==2 and len([t for t in again if t['status']=='pending'])==1
 assert next(t for t in again if t['status']=='pending')['id']!=todo['id']


def test_selection_recovery_maps_paused_owner_and_ignores_unrelated_members(tmp_path):
 db=Database(tmp_path);store=AttentionStore(db)
 db.put('account_task','affected',{'id':'affected','case_ids':['case'],'status':'paused'})
 db.put('account_task','other',{'id':'other','case_ids':['another-case'],'status':'running'})
 run={'id':'run','status':'running','account_runner':True,'selection_recovery':{'case':{'status':'blocked','attempts':3}}}
 todos=store.reconcile([run],[])
 assert len(todos)==1 and todos[0]['task_id']=='affected'
 run['status']='succeeded'
 assert store.reconcile([run],[])[0]['status']=='pending'
 run['selection_recovery']['case'].update(status='recovered',updated_at=2)
 assert store.reconcile([run],[])[0]['status']=='resolved'


def test_selection_recovery_new_success_supersedes_old_run_block(tmp_path):
 store=AttentionStore(Database(tmp_path))
 old={'id':'old','status':'running','created':1,'selection_recovery':{'c':{'task_id':'task','status':'blocked','updated_at':1}}}
 assert store.reconcile([old],[])[0]['status']=='pending'
 new={'id':'new','status':'running','created':2,'selection_recovery':{'c':{'task_id':'task','status':'recovered','updated_at':3}}}
 assert store.reconcile([old,new],[])[0]['status']=='resolved'


def test_recovery_incident_survives_owner_restart_without_duplicate(tmp_path):
 store=AttentionStore(Database(tmp_path))
 old={'id':'old','status':'running','created':1,'selection_recovery':{'c':{'task_id':'task','incident_id':'one','status':'blocked','updated_at':1}}}
 first=store.reconcile([old],[])[0]
 new=copy.deepcopy(old);new.update(id='new',created=2)
 new['selection_recovery']['c'].update(status='retrying',updated_at=2)
 copied=store.reconcile([old,new],[])
 assert len(copied)==1 and copied[0]['id']==first['id'] and copied[0]['run_id']=='new'
 new['selection_recovery']['c'].update(status='recovered',updated_at=3)
 assert store.reconcile([old,new],[])[0]['status']=='resolved'
 new['selection_recovery']['c'].update(status='blocked',incident_id='two',updated_at=4)
 renewed=store.reconcile([old,new],[])
 assert len(renewed)==2 and len([t for t in renewed if t['status']=='pending'])==1
 assert next(t for t in renewed if t['status']=='pending')['incident_id']=='two'


@pytest.mark.parametrize('status',['interrupted','failed'])
def test_persisted_block_is_reported_after_restart_before_first_monitor(tmp_path,status):
 store=AttentionStore(Database(tmp_path))
 old={'id':'old','status':status,'created':1,'selection_recovery':{'c':{
      'task_id':'task','incident_id':'draft-held','status':'blocked','attempts':2,'max_attempts':3,'updated_at':1}}}
 todo=store.reconcile([old],[])[0]
 assert todo['kind']=='execution_recovery' and todo['status']=='pending'
 assert todo['recovery_attempts']==2 and '自动恢复未能安全完成' in todo['detail']
 assert '连续恢复' not in todo['detail']
 recovered={'id':'new','status':'running','created':2,'selection_recovery':{'c':{
            'task_id':'task','incident_id':'draft-held','status':'recovered','updated_at':2}}}
 assert store.reconcile([old,recovered],[])[0]['status']=='resolved'


def _question_case(outbox):
    return {'id':'c'*32,'job':{'label':'岗位'},'faq':[],'candidates':{'one':{'id':'one','status':'waiting_reply',
            'inbox':[{'external_id':'q1','text':'社保怎么缴纳？'}],'outbox':outbox}}}


def test_question_todo_closes_once_a_real_answer_is_delivered(tmp_path):
    # 11-24 核对：10 条“候选人问题需顾问确认”里 6 条早已回答，待办却一直挂着。
    s=AttentionStore(Database(tmp_path))
    ack={'id':'a','status':'sent','text':'这部分我确认清楚后再回复您。','decision':{'reply_id':'q1','pending_ack':True,'answer_route':{'action':'defer'}}}
    case=_question_case([ack])
    assert [t['status'] for t in s.reconcile([],[case]) if t['kind']=='question']==['pending']
    # 确认收到、追聊、发送中或回执未知都不算回答。
    for msg in ({'id':'n','status':'sent','decision':{'reply_id':'q1','nudge':True,'answer_route':{'action':'answer'}}},
                {'id':'u','status':'delivery_unknown','decision':{'reply_id':'q1','answer_route':{'action':'answer'}}}):
        case['candidates']['one']['outbox'].append(msg)
        assert [t['status'] for t in s.reconcile([],[case]) if t['kind']=='question']==['pending']
    case['candidates']['one']['outbox'].append({'id':'b','status':'sent','text':'按已确认安排缴纳。','decision':{'reply_id':'q1','answer_route':{'action':'answer','source':'harness_context'}}})
    todo=next(t for t in s.reconcile([],[case]) if t['kind']=='question')
    assert todo['status']=='resolved' and todo['auto_resolved']


def test_privacy_hold_raises_a_todo_until_the_hold_clears(tmp_path):
    s=AttentionStore(Database(tmp_path))
    case=_question_case([])
    case['candidates']['one']['inbox']=[{'external_id':'q1','text':'好的'}]
    case['candidates']['one']['decision_hold']={'reason':'对话含无法可靠脱敏的片段，请管理员在本机复核或接续；没有将该对话发送模型','at':1,'retry_at':2}
    [todo]=[t for t in s.reconcile([],[case]) if t['kind']=='decision']
    assert todo['status']=='pending' and todo['candidate_id']=='one' and '人工接续' in todo['title']
    with pytest.raises(ValueError):s.update(todo['id'],{'status':'resolved','note':'x'})
    # 重新暂缓（时间戳变化）不重复生成。
    case['candidates']['one']['decision_hold'].update(at=5,retry_at=9,kind='privacy')
    assert len([t for t in s.reconcile([],[case]) if t['kind']=='decision'])==1
    case['candidates']['one'].pop('decision_hold')
    assert [t['status'] for t in s.reconcile([],[case]) if t['kind']=='decision']==['resolved']


def test_other_decision_holds_stay_with_the_executor(tmp_path):
    s=AttentionStore(Database(tmp_path))
    case=_question_case([])
    case['candidates']['one']['inbox']=[{'external_id':'q1','text':'好的'}]
    case['candidates']['one']['decision_hold']={'reason':'Harness决策未完成：RuntimeError','at':1,'retry_at':2}
    assert not any(t['kind']=='decision' for t in s.reconcile([],[case]))


def test_clarifying_followup_counts_as_the_answer(tmp_path):
    s=AttentionStore(Database(tmp_path))
    case=_question_case([{'id':'c','status':'sent','text':'补充回复您之前的问题：……','decision':{'reply_id':'q1','nudge':True,'nudge_variant':'clarify_previous'}}])
    assert [t['status'] for t in s.reconcile([],[case]) if t['kind']=='question']==[]


def test_long_isolated_chat_raises_a_todo_until_it_is_verified(tmp_path):
    # 11-24：管理员只该收到能处理的提醒。还在自动重试的会话一天后才提醒，并写成大白话。
    import time
    s=AttentionStore(Database(tmp_path))
    case=_question_case([])
    case['candidates']['one'].update(inbox=[{'external_id':'q1','text':'好的'}],conversation={'chat_id':'12-0'},profile={'display_name':'候选人 22'})
    case['deferred_chat_ids']=['12-0'];case['deferred_chat_since']={'12-0':time.time()-3*3600}
    assert not any(t['kind']=='isolated_chat' for t in s.reconcile([],[case]))
    case['deferred_chat_since']['12-0']=time.time()-25*3600
    [todo]=[t for t in s.reconcile([],[case]) if t['kind']=='isolated_chat']
    assert todo['status']=='pending' and todo['candidate_id']=='one' and todo['title'].startswith('候选人 22')
    assert '你可以' in todo['detail'] and 'target_row' not in todo['detail']
    case['deferred_chat_ids']=[]
    assert [t['status'] for t in s.reconcile([],[case]) if t['kind']=='isolated_chat']==['resolved']


def test_missing_chat_todo_explains_what_to_do_and_clears_when_back(tmp_path):
    s=AttentionStore(Database(tmp_path))
    case=_question_case([])
    case['candidates']['one'].update(conversation={'chat_id':'12-0'},profile={'display_name':'候选人 7'})
    case['missing_chat_ids']=['12-0']
    [todo]=[t for t in s.reconcile([],[case]) if t['kind']=='missing_chat']
    assert '找不到' in todo['title'] and '30 天' in todo['detail'] and '你可以' in todo['detail']
    s.update(todo['id'],{'status':'resolved','note':'顾问已在 BOSS 手动联系'})   # 管理员可以自己关闭
    case['missing_chat_ids']=[]
    assert all(t['status']=='resolved' for t in s.reconcile([],[case]) if t['kind']=='missing_chat')


@pytest.mark.parametrize('record,title',[({'healthy':False,'reason':'draft_present','needs_admin':True},'没发出去的文字'),
                                         ({'healthy':False,'reason':'loading_stuck','exhausted':True,'kind':'chat'},'页面打不开')])
def test_browser_health_todo_only_for_things_the_admin_can_fix(tmp_path,record,title):
    import time
    db=Database(tmp_path);s=AttentionStore(db)
    db.put('page_health','boss',{'id':'boss','at':time.time(),**record})
    [todo]=[t for t in s.reconcile([],[]) if t['kind']=='browser_health']
    assert title in todo['title'] and '127.0.0.1:8766/browser/boss/vnc.html' in todo['detail']
    with pytest.raises(ValueError):s.update(todo['id'],{'status':'resolved','note':'x'})
    db.put('page_health','boss',{'id':'boss','at':time.time(),'healthy':True})
    assert [t['status'] for t in s.reconcile([],[]) if t['kind']=='browser_health']==['resolved']


def test_login_found_by_the_health_check_uses_the_existing_login_flow(tmp_path):
    import time
    db=Database(tmp_path);s=AttentionStore(db)
    db.put('page_health','boss',{'id':'boss','at':time.time(),'healthy':False,'reason':'login_required','needs_admin':True})
    assert not any(t['kind']=='browser_health' for t in s.reconcile([],[]))

# 11-24 多岗位任务 Task 9：岗位变更与逐岗位验收的待办，状态解除后自动关闭。
def _job_case(cid,label,people=None):return {'id':cid,'job':{'label':label},'candidates':people or {}}


def _change(db,ident,status,at,action='add',case_id='b',error=None):
    db.put('job_change',ident,{'id':ident,'task_id':'t','action':action,'case_id':case_id,'status':status,'at':at,**({'error':error} if error else {})})


def test_job_change_failed_todo_appears_and_closes_on_retry_or_dismiss(tmp_path):
    import time
    db=Database(tmp_path);s=AttentionStore(db);cases=[_job_case('b','数据顾问')]
    _change(db,'c1','failed',time.time()-10,error='新岗位隔离验收未通过（8/9 项通过）')
    [todo]=[t for t in s.reconcile([],cases) if t['kind']=='job_change']
    assert todo['status']=='pending' and todo['detail']=='岗位「数据顾问」加入未完成：新岗位隔离验收未通过（8/9 项通过）。已做：未改动正在运行的任务。需要：查看失败场景后重试或放弃。'
    _change(db,'c2','testing',time.time())
    assert [t['status'] for t in s.reconcile([],cases) if t['kind']=='job_change']==['resolved']
    # 管理员标记放弃：待办保持关闭，不会被下一轮重新打开
    _change(db,'c3','failed',time.time()+5,case_id='x',action='withdraw',error='岗位已不属于该任务的生效版本')
    todo=next(t for t in s.reconcile([],cases) if t.get('job_change_id')=='c3')
    s.update(todo['id'],{'status':'resolved','note':'放弃这次变更'})
    assert next(t for t in s.reconcile([],cases) if t['id']==todo['id'])['status']=='resolved'


def test_job_change_stuck_todo_appears_after_30_minutes_and_closes_once_applied(tmp_path):
    import time
    db=Database(tmp_path);s=AttentionStore(db);cases=[_job_case('a','数据顾问')]
    db.put('account_task','t',{'id':'t','case_ids':['a'],'status':'running'})
    _change(db,'w1','pending',time.time()-29*60,action='withdraw',case_id='a')
    assert not [t for t in s.reconcile([],cases) if t['kind']=='job_change_stuck']
    _change(db,'w1','pending',time.time()-31*60,action='withdraw',case_id='a')
    [todo]=[t for t in s.reconcile([],cases) if t['kind']=='job_change_stuck']
    assert todo['status']=='pending' and todo['detail'].startswith('岗位变更等待执行器安全点超过 30 分钟') and '撤下岗位「数据顾问」' in todo['detail']
    with pytest.raises(ValueError):s.update(todo['id'],{'status':'resolved','note':'x'})
    _change(db,'w1','applied',time.time()-31*60,action='withdraw',case_id='a')
    assert [t['status'] for t in s.reconcile([],cases) if t['kind']=='job_change_stuck']==['resolved']


def test_job_change_stuck_needs_a_running_task(tmp_path):
    import time
    db=Database(tmp_path);s=AttentionStore(db)
    db.put('account_task','t',{'id':'t','case_ids':['a'],'status':'paused'})
    _change(db,'w1','pending',time.time()-31*60,action='withdraw',case_id='a')
    assert not [t for t in s.reconcile([],[]) if t['kind']=='job_change_stuck']


def _bound_task(db,status='running',release='v1',bound='v1'):
    db.put('account_task','t',{'id':'t','case_ids':['a','b'],'status':status,'release_id':bound})
    db.put('agent_release','t',{'id':'t','version_id':release,'validation':'passed'})


def test_job_not_validated_todo_appears_for_bound_running_task_and_closes_when_revalidated(tmp_path,monkeypatch):
    from cloakup import agent_workspace
    db=Database(tmp_path);s=AttentionStore(db);cases=[_job_case('a','数据顾问'),_job_case('b','运营专员')]
    _bound_task(db);state={'validated':{'a'},'shared':True}
    monkeypatch.setattr(agent_workspace,'validation_state',lambda db,tid:({},set(state['validated']),state['shared']))
    [todo]=[t for t in s.reconcile([],cases) if t['kind']=='job_not_validated']
    assert todo['case_id']=='b' and todo['task_id']=='t' and todo['detail']=='岗位「运营专员」验收已失效，已只停这个岗位的发送；需要重新验收该岗位。'
    with pytest.raises(ValueError):s.update(todo['id'],{'status':'resolved','note':'x'})
    state['validated']={'a','b'}
    assert [t['status'] for t in s.reconcile([],cases) if t['kind']=='job_not_validated']==['resolved']


@pytest.mark.parametrize('variant',['paused','version_mismatch','release_changed'])
def test_job_not_validated_leaves_release_changed_and_paused_tasks_alone(tmp_path,monkeypatch,variant):
    from cloakup import agent_workspace
    db=Database(tmp_path);s=AttentionStore(db)
    _bound_task(db,status='paused' if variant=='paused' else 'running',bound='v0' if variant=='version_mismatch' else 'v1')
    monkeypatch.setattr(agent_workspace,'validation_state',lambda db,tid:({},set(),variant!='release_changed'))
    assert not [t for t in s.reconcile([],[]) if t['kind']=='job_not_validated']


def test_job_outreach_blocked_todo_appears_at_three_deferrals_today_and_closes_next_day(tmp_path):
    from cloakup.autonomy import day_key
    db=Database(tmp_path);s=AttentionStore(db);cases=[_job_case('a','数据顾问')]
    today=day_key()
    old={'id':'r0','status':'failed','account_runner':True,'created':1,'outreach_deferrals':{today:{'a':1}}}
    run={'id':'r1','status':'running','account_runner':True,'created':2,'outreach_deferrals':{today:{'a':1}}}
    assert not [t for t in s.reconcile([old,run],cases) if t['kind']=='job_outreach_blocked']
    run['outreach_deferrals'][today]['a']=2  # 重启前后的执行器记录合计当天次数
    [todo]=[t for t in s.reconcile([old,run],cases) if t['kind']=='job_outreach_blocked']
    assert todo['case_id']=='a' and '只停这个岗位的首聊' in todo['detail'] and '3 次' in todo['detail'] and '次日自动解除' in todo['detail']
    with pytest.raises(ValueError):s.update(todo['id'],{'status':'resolved','note':'x'})
    old['outreach_deferrals']={'2000-01-01':{'a':9}};run['outreach_deferrals']={'2000-01-01':{'a':9}}
    assert [t['status'] for t in s.reconcile([old,run],cases) if t['kind']=='job_outreach_blocked']==['resolved']


def test_job_removable_hint_appears_for_withdrawn_job_without_open_chats(tmp_path):
    db=Database(tmp_path);s=AttentionStore(db)
    talking={'p':{'id':'p','status':'contacted','conversation':{'id':'x'}}}
    cases=[_job_case('a','数据顾问'),_job_case('b','运营专员',talking)]
    db.put('account_task','t',{'id':'t','case_ids':['a','b'],'status':'running'})
    db.put('task','t',{'id':'t','config':{'members':[{'case_id':'a','weight':1,'outreach':'active'},{'case_id':'b','weight':1,'outreach':'withdrawn'}]}})
    assert not [t for t in s.reconcile([],cases) if t['kind']=='job_removable']
    talking['p']['status']='closed'
    [todo]=[t for t in s.reconcile([],cases) if t['kind']=='job_removable']
    assert todo['case_id']=='b' and '运营专员' in todo['detail'] and todo['status']=='pending'
    db.put('task','t',{'id':'t','config':{'members':[{'case_id':'a','weight':1,'outreach':'active'}]}})
    db.put('account_task','t',{'id':'t','case_ids':['a'],'status':'running'})
    assert [t['status'] for t in s.reconcile([],cases) if t['kind']=='job_removable']==['resolved']


# 复审 Important 1：运行中任务验收整体不再一致（shared=False）时执行器停发全部岗位，必须有任务级待办。
def test_task_not_validated_todo_appears_when_whole_validation_lapses_and_closes_when_revalidated(tmp_path,monkeypatch):
    from cloakup import agent_workspace
    db=Database(tmp_path);s=AttentionStore(db);cases=[_job_case('a','数据顾问'),_job_case('b','运营专员')]
    _bound_task(db);state={'validated':set(),'shared':False}
    monkeypatch.setattr(agent_workspace,'validation_state',lambda db,tid:({},set(state['validated']),state['shared']))
    todos=s.reconcile([],cases)
    [todo]=[t for t in todos if t['kind']=='task_not_validated']
    assert not [t for t in todos if t['kind']=='job_not_validated']
    assert todo['task_id']=='t' and '全部岗位已停止发送' in todo['detail'] and '收件读取照常' in todo['detail'] and '重新验收' in todo['detail'] and '无需发布' in todo['detail'] and '发布；' not in todo['detail']
    with pytest.raises(ValueError):s.update(todo['id'],{'status':'resolved','note':'x'})
    state.update(validated={'a','b'},shared=True)
    assert [t['status'] for t in s.reconcile([],cases) if t['kind']=='task_not_validated']==['resolved']


def test_task_not_validated_skips_version_mismatch(tmp_path,monkeypatch):
    from cloakup import agent_workspace
    db=Database(tmp_path);s=AttentionStore(db);_bound_task(db,bound='v0')
    monkeypatch.setattr(agent_workspace,'validation_state',lambda db,tid:({},set(),False))
    assert not [t for t in s.reconcile([],[]) if t['kind'] in ('task_not_validated','job_not_validated')]



# 11-27 首聊前初筛：同一岗位当天初筛失败 ≥3 次且之后没有成功过 → 待办；之后一次成功或跨天自动解除。
def test_screening_unavailable_todo_opens_and_closes(tmp_path):
    from cloakup.autonomy import day_key
    db=Database(tmp_path);s=AttentionStore(db);cases=[_job_case('a','数据顾问')]
    today=day_key();kind=lambda todos:[t for t in todos if t['kind']=='screening_unavailable']
    old={'id':'r0','status':'failed','account_runner':True,'created':1,'screening_failures':{today:{'a':{'n':1,'last_failed_at':100.0}}}}
    run={'id':'r1','status':'running','account_runner':True,'created':2,'screening_failures':{today:{'a':{'n':1,'last_failed_at':200.0}}}}
    assert not kind(s.reconcile([old,run],cases))  # n=2 不提醒
    run['screening_failures'][today]['a']['n']=2  # 重启前后的执行器记录合计当天次数
    [todo]=kind(s.reconcile([old,run],cases))
    assert todo['id'] and todo['case_id']=='a' and todo['title']=='岗位初筛暂不可用'
    assert todo['detail']=='岗位「数据顾问」今天首聊前初筛已连续失败 3 次。已做：失败的候选人先放下、稍后再看，其他工作照常，没有向候选人发消息。需要：查看模型网关是否可用、执行浏览器里推荐牛人详情能否打开；恢复后此待办自动解除。'
    run['screening_failures'][today]['a']['reason']='没有取到推荐页详情，只凭卡片不初筛'  # 11-27：待办写明最近一次原因，便于区分网关和页面问题
    [todo]=kind(s.reconcile([old,run],cases))
    assert '（最近一次：没有取到推荐页详情，只凭卡片不初筛）。已做' in todo['detail']
    with pytest.raises(ValueError):s.update(todo['id'],{'status':'resolved','note':'x'})  # 只随状态自动解除，不能手动关闭
    old['screening_failures'][today]['a']['last_ok_at']=300.0  # 另一条运行记录里的成功也算
    assert [t['status'] for t in kind(s.reconcile([old,run],cases))]==['resolved']
    run['screening_failures'][today]['a']['last_failed_at']=400.0  # 成功后只又失败一次：不算连续 3 次
    assert [t['status'] for t in kind(s.reconcile([old,run],cases))]==['resolved']
    run['screening_failures'][today]['a'].update(n=3,last_failed_at=500.0)  # 成功后又连续失败 3 次：再次提醒
    assert [t['status'] for t in kind(s.reconcile([old,run],cases))]==['pending']
    old['screening_failures']={'2000-01-01':{'a':{'n':9,'last_failed_at':500.0}}};run['screening_failures']={'2000-01-01':{'a':{'n':9,'last_failed_at':500.0}}}
    assert [t['status'] for t in kind(s.reconcile([old,run],cases))]==['resolved']  # 跨天自动解除


def test_screening_unavailable_todo_not_reopened_by_single_failure_after_recovery(tmp_path):
    # 11-27 终审：计数是“连续失败”。失败 3 次 → 成功（计数清零）→ 再失败 1 次，不再提醒。
    from cloakup.autonomy import day_key
    s=AttentionStore(Database(tmp_path));cases=[_job_case('a','数据顾问')];today=day_key()
    kind=lambda todos:[t for t in todos if t['kind']=='screening_unavailable']
    run={'id':'r','status':'running','account_runner':True,'created':1,'screening_failures':{today:{'a':{'n':3,'last_failed_at':100.0}}}}
    assert [t['status'] for t in kind(s.reconcile([run],cases))]==['pending']
    run['screening_failures'][today]['a']={'n':1,'last_failed_at':300.0,'last_ok_at':200.0}  # 执行器在成功时把 n 清零，之后只失败 1 次
    assert [t['status'] for t in kind(s.reconcile([run],cases))]==['resolved']
    # 另一条（重启前）记录里的失败早于最新成功，不计入连续次数。
    old={'id':'r0','status':'failed','account_runner':True,'created':0,'screening_failures':{today:{'a':{'n':5,'last_failed_at':150.0}}}}
    assert [t['status'] for t in kind(s.reconcile([old,run],cases))]==['resolved']


@pytest.mark.parametrize('value',['oops',['a'],{'TODAY':'bad'},{'TODAY':{'a':'3'}},{'TODAY':{'a':{'n':'3','last_failed_at':1}}},{'TODAY':{'a':{'n':3,'last_failed_at':None}}}])
def test_malformed_screening_failures_do_not_break_reconcile(tmp_path,value):
    from cloakup.autonomy import day_key
    s=AttentionStore(Database(tmp_path))
    if isinstance(value,dict):value={day_key() if k=='TODAY' else k:v for k,v in value.items()}
    run={'id':'r','status':'running','account_runner':True,'created':1,'screening_failures':value}
    assert not [t for t in s.reconcile([run],[]) if t['kind']=='screening_unavailable']

@pytest.mark.parametrize('value',['oops',['a'],{'TODAY':'bad'},{'TODAY':{'a':'3'}},{'TODAY':None}])
def test_malformed_outreach_deferrals_do_not_break_reconcile(tmp_path,value):
    from cloakup.autonomy import day_key
    s=AttentionStore(Database(tmp_path))
    if isinstance(value,dict):value={day_key() if k=='TODAY' else k:v for k,v in value.items()}
    run={'id':'r','status':'running','account_runner':True,'created':1,'outreach_deferrals':value}
    assert not [t for t in s.reconcile([run],[]) if t['kind']=='job_outreach_blocked']


# 11-24 20:40 沟通页卡在启动页：任务被系统暂停后执行器不再重试，待办却写“每 10 分钟会再自动试一次”。待办文字按真实状态写。
RUNNER=[{'id':'r'*32,'account_runner':True,'status':'running','created':1}]


def _stuck_page(db,at):
    db.put('page_health','boss',{'id':'boss','at':at,'healthy':False,'reason':'content_missing','exhausted':True,'kind':'chat'})


def test_page_blocked_pause_todo_tells_the_truth_and_closes_on_auto_resume(tmp_path):
    import time
    from cloakup.account_execution import AccountExecution
    db=Database(tmp_path);s=AttentionStore(db);a=AccountExecution(db);now=time.time()
    a.set_task('task',['case'],'paused',actor='system',reason='selection_blocked:editor_unavailable');_stuck_page(db,now)
    db.put('page_recovery','boss',{'id':'boss','task_ids':['task'],'paused_at':a.members()[0]['history'][-1]['at'],'page_stuck':True,'attempts':2,'next_at':now+400,'result':'unhealthy','reason':'content_missing'})
    todos=[t for t in s.reconcile(RUNNER,[]) if t['kind']=='browser_health' and t['status']!='resolved']
    assert len(todos)==1 and '已暂停' in todos[0]['title']
    detail=todos[0]['detail']
    assert '每 10 分钟' in detail and '下次约' in detail and '自动恢复任务' in detail and '127.0.0.1:8766/browser/boss/vnc.html' in detail and '已试 2 次' in detail
    with pytest.raises(ValueError):s.update(todos[0]['id'],{'status':'resolved','note':'x'})
    a.set_task('task',['case'],'running',actor='system',reason='page_recovered')
    db.put('page_health','boss',{'id':'boss','at':time.time(),'healthy':True})
    assert all(t['status']=='resolved' for t in s.reconcile(RUNNER,[]) if t['kind']=='browser_health')


def test_page_blocked_pause_without_a_running_executor_asks_for_a_manual_resume(tmp_path):
    # 11-24 20:40 沟通页卡在启动页：执行器没在运行（如服务重启后）就没有人重试，不能写“每 10 分钟”
    import time
    from cloakup.account_execution import AccountExecution
    db=Database(tmp_path);s=AttentionStore(db);a=AccountExecution(db)
    a.set_task('task',['case'],'paused',actor='system',reason='selection_blocked:editor_unavailable');_stuck_page(db,time.time())
    [todo]=[t for t in s.reconcile([],[]) if t['kind']=='browser_health']
    assert '不会自动重试' in todo['detail'] and '每 10 分钟' not in todo['detail'] and '手动恢复' in todo['detail']


def test_page_blocked_pause_outside_the_window_says_when_it_will_retry(tmp_path):
    import time
    from cloakup.account_execution import AccountExecution
    db=Database(tmp_path);s=AttentionStore(db);a=AccountExecution(db);now=time.time()
    a.set_task('task',['case'],'paused',actor='system',reason='selection_blocked:editor_unavailable');_stuck_page(db,now)
    db.put('page_recovery','boss',{'id':'boss','task_ids':['task'],'paused_at':a.members()[0]['history'][-1]['at'],'page_stuck':True,'attempts':0,'next_at':now+60,'outside_window_until':now+3600})
    [todo]=[t for t in s.reconcile(RUNNER,[]) if t['kind']=='browser_health']
    assert '执行时段' in todo['detail'] and '不操作网站' in todo['detail']


def test_page_blocked_pause_needing_the_admin_says_it_will_not_resume(tmp_path):
    import time
    from cloakup.account_execution import AccountExecution
    db=Database(tmp_path);s=AttentionStore(db);a=AccountExecution(db);now=time.time()
    a.set_task('task',['case'],'paused',actor='system',reason='selection_blocked:editor_unavailable');_stuck_page(db,now)
    db.put('page_recovery','boss',{'id':'boss','task_ids':['task'],'paused_at':a.members()[0]['history'][-1]['at'],'page_stuck':True,'attempts':1,'next_at':now+600,'result':'needs_admin','reason':'login_required'})
    [todo]=[t for t in s.reconcile(RUNNER,[]) if t['kind']=='browser_health']
    assert '不会自动恢复' in todo['detail'] and '登录已失效' in todo['detail']


@pytest.mark.parametrize('status,claim',[('running',True),('paused',False)])
def test_stuck_page_todo_only_promises_retries_while_a_task_runs(tmp_path,status,claim):
    # 11-24 20:40 沟通页卡在启动页：管理员暂停的任务不会自动重试，不能写“每 10 分钟会再自动试一次”
    import time
    from cloakup.account_execution import AccountExecution
    db=Database(tmp_path);s=AttentionStore(db);a=AccountExecution(db)
    a.set_task('task',['case'],status,actor='admin',reason='manual');_stuck_page(db,time.time())
    [todo]=[t for t in s.reconcile([],[]) if t['kind']=='browser_health']
    assert ('会自动再试' in todo['detail'])==claim and ('不会自动重试' in todo['detail'])==(not claim)
    assert '从左侧菜单' in todo['detail']


# 复审：待办“已做”只写实际做过的步骤；何时停止重试、为什么停、要不要人处理都照实写；让管理员点击时说明怎样拿到控制权。
CONTROL='view_only=0'


def _paused(tmp_path,doc=None,health=None,runs=RUNNER):
    import time
    from cloakup.account_execution import AccountExecution
    db=Database(tmp_path);s=AttentionStore(db);a=AccountExecution(db);now=time.time()
    a.set_task('task',['case'],'paused',actor='system',reason='selection_blocked:editor_unavailable')
    db.put('page_health','boss',{'id':'boss','at':now,'healthy':False,'reason':'content_missing','exhausted':True,'kind':'chat','steps':['reload','reload','tab_reset'],**(health or {})})
    if doc is not None:db.put('page_recovery','boss',{'id':'boss','task_ids':['task'],'paused_at':a.members()[0]['history'][-1]['at'],'attempts':0,'next_at':now+600,'page_stuck':True,'steps':['reload','reload','tab_reset'],**doc})
    [todo]=[t for t in s.reconcile(runs,[]) if t['kind']=='browser_health' and t['status']!='resolved']
    return todo['detail']


def test_page_todo_lists_only_the_steps_actually_taken(tmp_path):
    detail=_paused(tmp_path,{'attempts':2})
    assert '已做：自动刷新 2 次、重新打开标签页 1 次；暂停后又自动检查 2 次' in detail and '从左侧菜单重新进入' not in detail


@pytest.mark.parametrize('doc,expected',[({'result':'capped','cap':'incident','attempts':6},'已停止自动重试'),
                                         ({'result':'precondition','reason':'当前环境与执行器尚未通过核验'},'页面恢复后也无法自动恢复'),
                                         ({'page_stuck':False},'不会自动重试')])
def test_page_todo_says_when_the_system_has_stopped_and_how_to_take_control(tmp_path,doc,expected):
    detail=_paused(tmp_path,doc)
    assert expected in detail and '手动恢复' in detail
    if doc.get('reason'):assert doc['reason'] in detail   # 前置条件问题不用点浏览器
    else:assert CONTROL in detail and 'View Only' in detail


def test_page_todo_says_an_auto_release_is_running(tmp_path):
    # 11-28 第二批 A 修正 1：前置检查是“版本变了”且系统正在自动验收发布时，说清系统在做什么、通过后自动恢复
    detail=_paused(tmp_path,{'result':'precondition','reason':'模型、执行代码或策略依据已变化','auto_release':True})
    assert '系统正在自动验收并发布新版本' in detail and '自动恢复任务' in detail and '代码更新后自动验收未通过' in detail


@pytest.mark.parametrize('attempts,expected',[(2,'系统会在下次检查时再试'),(6,'已停止自动重试')])
def test_resume_failed_todo_says_whether_retries_continue(tmp_path,attempts,expected):
    detail=_paused(tmp_path,{'result':'resume_failed','reason':'发布版本已变化','attempts':attempts})
    assert expected in detail and '发布版本已变化' in detail


def test_stuck_page_and_draft_todos_explain_how_to_take_control(tmp_path):
    import time
    db=Database(tmp_path);s=AttentionStore(db)
    db.put('page_health','boss',{'id':'boss','at':time.time(),'healthy':False,'reason':'loading_stuck','exhausted':True,'kind':'chat','steps':['reload','reload','tab_reset','menu_entry']})
    [todo]=[t for t in s.reconcile([],[]) if t['kind']=='browser_health']
    assert CONTROL in todo['detail'] and '刷新 2 次' in todo['detail'] and '从左侧菜单重新进入 1 次' in todo['detail']
    db.put('page_health','boss',{'id':'boss','at':time.time(),'healthy':False,'reason':'draft_present','needs_admin':True})
    [todo]=[t for t in s.reconcile([],[]) if t['kind']=='browser_health' and t['status']!='resolved']
    assert CONTROL in todo['detail']


def test_question_todo_names_the_question_before_a_resume_card(tmp_path,monkeypatch):
 # 11-26 17:36 qe工程师 伍礼鹏：问“还有其他职位吗”后发了附件简历；语义层针对问题转人工，
 # 待办却取了最后一条（简历卡片“伍礼鹏-个人简历.pdf / 点击预览附件简历”）。
 from cloakup import conversation_semantics as cs
 monkeypatch.setattr(cs,'current',lambda case,person:{'answer':{'action':'defer'}})
 store=AttentionStore(Database(tmp_path))
 inbox=[{'external_id':'q','text':'还有其他职位吗'},{'external_id':'perm','text':'对方想发送附件简历给您，您是否同意\n\n拒绝\n同意','platform_control':True},
        {'external_id':'card','text':'某某-个人简历.pdf\n点击预览附件简历','resume':True}]
 c={'id':'c','job':{'label':'岗位'},'candidates':{'p':{'id':'p','status':'resume_received','inbox':inbox,'outbox':[],'resumes':[{'id':'r'}]}}}
 todos=[t for t in store.reconcile([], [c]) if t['kind']=='question']
 assert [(t['question'],t['reply_id']) for t in todos]==[('还有其他职位吗','q')]


def test_failed_resume_archive_raises_todo_until_archived(tmp_path):
 # 11-26 周全起：简历归档失败只留在候选人记录里，管理员不知道这份简历没推到飞书群。
 store=AttentionStore(Database(tmp_path))
 person={'id':'p','status':'resume_received','inbox':[],'outbox':[],'resumes':['platform-message:m1'],
         'resume_archives':{'platform-message:m1':{'status':'failed','error':'未取得唯一PDF原文件','at':1}}}
 c={'id':'c','job':{'label':'岗位'},'candidates':{'p':person}}
 todos=[t for t in store.reconcile([], [c]) if t['kind']=='resume_archive']
 assert len(todos)==1 and todos[0]['title']=='简历未能归档' and todos[0]['status']=='pending' and '未取得唯一PDF原文件' in todos[0]['detail']
 person['resume_archives']['platform-message:m1']={'status':'interrupted','at':2}
 assert [t for t in store.reconcile([], [c]) if t['kind']=='resume_archive'][0]['status']=='resolved'


def test_draft_todo_names_system_own_unsent_text(tmp_path):
 # 11-27 10:43：暂停原因是系统自己没删掉的文字，待办要说清是谁的会话、可以直接删。
 import time
 db=Database(tmp_path);store=AttentionStore(db)
 run={'id':'r','status':'running','created':1,'selection_recovery':{'c':{'task_id':'task','incident_id':'i','status':'blocked','attempts':3,'max_attempts':3,
      'updated_at':1,'diagnostics':{'stage':'recover_guard','reason':'draft_present','exception_type':None}}}}
 db.put('system_draft','boss',{'id':'boss','chat_id':'733-0','receiver':'赵清山','job_label':'qe工程师','case_id':'c','text':'好的，谢谢您！','at':time.time()-60})
 todo=store.reconcile([run],[])[0]
 for word in ('系统自己没发出的文字','赵清山','qe工程师','「好的，谢谢您！」','确认后删除即可继续','不是这段文字'):assert word in todo['detail']
 db.put('system_draft','boss',{'id':'boss','chat_id':'733-0','receiver':'赵清山','job_label':'qe工程师','case_id':'c','at':time.time()-25*3600})
 todo=store.reconcile([run],[])[0]
 assert '系统自己' not in todo['detail']


def test_withdrawn_unreadable_chat_raises_todo_until_verified(tmp_path):
 # 11-27 旧 QE 岗位：撤下后旧会话认不出，候选人来了新消息也没人回，交给人工。
 store=AttentionStore(Database(tmp_path))
 case={'id':'c'*32,'job':{'label':'QE工程师'},'candidates':{},'deferred_chat_ids':['626363397-0'],'withdrawn_unreadable':{'626363397-0':{'at':1,'receiver':'朱奇'}}}
 todo=next(t for t in store.reconcile([],[case]) if t['kind']=='withdrawn_chat')
 assert todo['title']=='旧岗位会话需人工回复' and todo['status']=='pending' and todo['job_label']=='QE工程师'
 for word in ('朱奇','QE工程师','不会自动回复','在 BOSS 手动回复'):assert word in todo['detail']
 case['withdrawn_unreadable']={}
 assert next(t for t in store.reconcile([],[case]) if t['id']==todo['id'])['status']=='resolved'


def test_withdrawn_todo_only_for_chats_still_parked(tmp_path):
 store=AttentionStore(Database(tmp_path))
 case={'id':'c'*32,'job':{'label':'QE工程师'},'candidates':{},'deferred_chat_ids':['1-0'],
       'withdrawn_unreadable':{'1-0':{'at':1,'receiver':'甲'},'2-0':{'at':1,'receiver':'乙'}}}
 todos=[t for t in store.reconcile([],[case]) if t['kind']=='withdrawn_chat']
 assert len(todos)==1 and '甲' in todos[0]['detail']


def test_isolated_chat_todo_names_the_row_when_no_candidate_matches(tmp_path):
    # 11-28 旧 QE 岗：会话对不上任何已知候选人时，待办写列表行上的名字、沟通职位和起始时间，管理员才找得到。
    import time
    s=AttentionStore(Database(tmp_path))
    case=_question_case([]);since=time.time()-30*3600
    case['deferred_chat_ids']=['77-0','78-0'];case['deferred_chat_since']={'77-0':since,'78-0':since}
    case['deferred_chat_seen']={'77-0':{'receiver':'王某某','job_title':'旧岗位名'}}
    todos={t['id']:t for t in s.reconcile([],[case]) if t['kind']=='isolated_chat'}
    named=next(t for t in todos.values() if t['title'].startswith('王某某'))
    label=case['job']['label'];from datetime import datetime;from cloakup.daily_report import report_timezone
    start=datetime.fromtimestamp(since,report_timezone()).strftime('%m-%d %H:%M')
    assert f'在 BOSS 沟通列表里名字是「王某某」、沟通职位显示「旧岗位名」，本系统岗位「{label}」，从 {start} 起打不开' in named['detail']
    other=next(t for t in todos.values() if t is not named)
    assert other['title'].startswith('一位候选人') and f'从 {start} 起打不开' in other['detail'] and '名字是' not in other['detail']


def test_manual_close_flag_matches_what_update_allows(tmp_path):
    # 11-28 管理员：后台允许手动关闭的待办，页面上却只有 4 类有关闭按钮；状态里给出 manual_close，页面统一按它显示。
    import time
    s=AttentionStore(Database(tmp_path))
    case=_question_case([]);case['deferred_chat_ids']=['77-0'];case['deferred_chat_since']={'77-0':time.time()-30*3600}
    todos=s.reconcile([],[case])
    [iso]=[t for t in todos if t['kind']=='isolated_chat']
    assert iso['manual_close'] is True and 'manual_close' not in s.db.get('attention',iso['id'])
    assert s.update(iso['id'],{'status':'resolved','note':'旧岗位遗留会话，已人工查看'})['status']=='resolved'
    from cloakup.attention import AUTO_CLOSE_ONLY
    s.db.put('attention','x',{'id':'x','kind':'login','title':'t','detail':'d','status':'pending','created_at':1,'updated_at':1,'history':[]})
    assert next(t for t in s.reconcile([],[case]) if t['id']=='x')['manual_close'] is False and 'login' in AUTO_CLOSE_ONLY
    with pytest.raises(ValueError):s.update('x',{'status':'resolved','note':'x'})
    from pathlib import Path
    js=(Path(__file__).parents[1]/'cloakup'/'web'/'platform.js').read_text()
    assert "${t.manual_close?'<button class=\"btn primary\" name=\"status\" value=\"resolved\">记录处理完成</button>'" in js


# 11-28 第一批 A：执行器出错后由系统自动重启。之前这里假设“执行器下轮自己重做”，实际任务一直暂停、也没有待办
#（11-27 17:08 TargetClosedError 停了 7.8 个工作小时）。
def test_auto_restart_in_progress_raises_no_todo_and_exhaustion_raises_one_until_the_task_runs(tmp_path):
    from cloakup.account_execution import AccountExecution
    db=Database(tmp_path);s=AttentionStore(db);a=AccountExecution(db)
    failed=[{'id':'r'*32,'mode':'boss_autopilot','account_runner':True,'status':'failed','created':1,'params':{'case_id':'case'},'error':'TimeoutError: Timeout 30000ms exceeded'}]
    cases=[{'id':'case','job':{'label':'岗位A'},'candidates':{}}]
    member=a.set_task('task',['case'],'paused',reason='executor_error:TimeoutError')
    member['auto_restart']={'day':'2026-11-28','day_count':1,'streak':1,'next_at':member['updated_at']+120,'error':'TimeoutError'};db.put('account_task','task',member)
    assert not [t for t in s.reconcile(failed,cases) if t['kind'] in ('execution','auto_restart_exhausted')]
    member['auto_restart'].update(next_at=None,streak=4,day_count=4,exhausted='streak');db.put('account_task','task',member)
    a.set_task('task',['case'],'paused',reason='auto_restart_exhausted')
    [todo]=[t for t in s.reconcile(failed,cases) if t['kind']=='auto_restart_exhausted']
    assert todo['status']=='pending' and todo['title']=='任务多次自动重启仍失败' and todo['task_id']=='task' and todo['job_label']=='岗位A'
    assert '连续' in todo['detail'] and 'TimeoutError' in todo['detail'] and '手动恢复' in todo['detail'] and '没有重发' in todo['detail']
    assert not [t for t in s.reconcile(failed,cases) if t['title']=='任务异常待处理']
    with pytest.raises(ValueError):s.update(todo['id'],{'status':'resolved','note':'x'})
    a.set_task('task',['case'],'running',actor='admin',reason='start_or_resume')
    [todo]=[t for t in s.reconcile(failed,cases) if t['kind']=='auto_restart_exhausted']
    assert todo['status']=='resolved' and todo['auto_resolved']


def test_run_marked_not_restartable_raises_the_generic_todo_even_without_a_known_phrase(tmp_path):
    # 11-28：“平台出现校验”不含原有关键词，任务却停着等人；由执行器异常分支按类型标记 restart_blocked，待办据此生成。
    s=AttentionStore(Database(tmp_path))
    run={'id':'r'*32,'mode':'boss_autopilot','account_runner':True,'status':'failed','created':1,'params':{'case_id':'case'},'error':'SourcingError: 平台出现校验，自动沟通已停止'}
    assert not [t for t in s.reconcile([run],[]) if t['title']=='任务异常待处理']
    run['restart_blocked']=True
    assert [t for t in s.reconcile([run],[]) if t['title']=='任务异常待处理' and t['status']=='pending']


def test_isolated_chat_todo_says_rechecks_stopped_after_the_limit(tmp_path):
    # 11-26/27 会话 62852874-0 连续失败 14 次：满 8 次后停止自动重查，待办写明并保留可手动关闭。
    import time
    from cloakup.autopilot import DEFERRED_RECHECK_LIMIT
    s=AttentionStore(Database(tmp_path))
    case=_question_case([]);case['deferred_chat_ids']=['77-0'];case['deferred_chat_since']={'77-0':time.time()-30*3600}
    [iso]=[t for t in s.reconcile([],[case]) if t['kind']=='isolated_chat']
    assert '已停止自动重查' not in iso['detail']
    case['deferred_chat_failures']={'77-0':DEFERRED_RECHECK_LIMIT}
    [iso]=[t for t in s.reconcile([],[case]) if t['kind']=='isolated_chat']
    assert '已停止自动重查' in iso['detail'] and '新消息' in iso['detail'] and iso['manual_close'] is True


def test_unknown_receipt_older_than_a_day_raises_a_closable_todo_until_the_receipt_settles(tmp_path):
    # 11-28 终审：回执不明的消息满 24 小时后系统不再重开会话核对，却没有任何待办，这位候选人的回复一直卡着、没人知道。
    import time
    from cloakup.attention import AUTO_CLOSE_ONLY
    s=AttentionStore(Database(tmp_path));now=time.time()
    person={'id':'p','status':'contacted','profile':{'display_name':'李某'},'inbox':[],'outbox':[
        {'id':'m-old','status':'delivery_unknown','intent':'reply','claimed_at':now-25*3600},
        {'id':'m-new','status':'delivery_unknown','intent':'reply','claimed_at':now-3600},
        {'id':'m-sent','status':'sent','intent':'reply','claimed_at':now-30*3600}]}
    case={'id':'c'*32,'job':{'label':'岗位A'},'candidates':{'p':person}}
    [todo]=[t for t in s.reconcile([],[case]) if t['kind']=='delivery_unconfirmed']
    assert todo['status']=='pending' and todo['manual_close'] is True and 'delivery_unconfirmed' not in AUTO_CLOSE_ONLY
    assert todo['case_id']==case['id'] and todo['candidate_id']=='p' and todo['message_id']=='m-old' and '李某' in todo['title']
    for word in ('24 小时','停止','不会重发','BOSS'):assert word in todo['detail']
    # 12-20 issue #42：猎聘候选人的待办写去猎聘看，不写 BOSS。
    lp={**case,'id':'d'*32,'platform':'liepin'};[other]=[t for t in AttentionStore(Database(tmp_path/'lp')).reconcile([],[lp]) if t['kind']=='delivery_unconfirmed']
    assert '请在猎聘打开' in other['detail'] and 'BOSS' not in other['detail']
    # 管理员在 BOSS 看过后可以关闭；回执仍不明也不会重开。
    assert s.update(todo['id'],{'status':'resolved','note':'已在 BOSS 确认消息已发出'})['status']=='resolved'
    assert next(t for t in s.reconcile([],[case]) if t['id']==todo['id'])['status']=='resolved'
    # 没关闭的：消息离开“回执不明”后自动关闭。
    person['outbox'][1]['claimed_at']=now-26*3600
    [other]=[t for t in s.reconcile([],[case]) if t['kind']=='delivery_unconfirmed' and t['status']=='pending']
    person['outbox'][1]['status']='sent'
    closed=next(t for t in s.reconcile([],[case]) if t['id']==other['id'])
    assert closed['status']=='resolved' and closed['auto_resolved'] and 'retired_reason' not in closed


def test_job_read_held_todo_only_for_jobs_active_in_a_live_task(tmp_path):
    # 11-28 终审复核：read_hold 只在读取成功后清掉；岗位撤下首聊、任务停止或完成后不会再读，只能自动关闭的待办会一直挂着。只给仍在运行中任务里、未撤下的岗位出待办。
    from cloakup.account_execution import AccountExecution
    db=Database(tmp_path);s=AttentionStore(db);a=AccountExecution(db)
    case={'id':'a','job':{'label':'岗位a'},'candidates':{},'read_hold':{'holds':3,'held_until':1,'attempts':3}}
    def todo():return next((t for t in s.reconcile([],[case]) if t['kind']=='job_read_held'),None)
    assert todo() is None  # 不属于任何任务
    a.set_task('task',['a'],'paused',actor='admin',reason='manual')
    assert todo()['status']=='pending'
    db.put('task','task',{'id':'task','config':{'case_ids':['a'],'members':[{'case_id':'a','weight':1,'outreach':'withdrawn'}]}})
    assert todo()['status']=='resolved'
    db.put('task','task',{'id':'task','config':{'case_ids':['a'],'members':[{'case_id':'a','weight':1,'outreach':'active'}]}})
    assert todo()['status']=='pending'
    for status in ('stopped','completed'):
        a.set_task('task',['a'],status,actor='admin',reason='manual')
        assert todo()['status']=='resolved'


def test_idle_risk_todo_skips_completed_and_already_risk_paused_members_and_says_it_was_recorded(tmp_path):
    # 11-28 终审复核：已完成的任务不会再有 running 记录，待办会一直挂着；已因风险提示暂停的任务另有 platform_risk 待办，不重复；标题不能说“任务已停止”（状态没改）。
    from cloakup.account_execution import AccountExecution
    db=Database(tmp_path);s=AttentionStore(db);a=AccountExecution(db)
    risk={'text':'操作过于频繁','at':9e9,'idle':True}
    for tid,status,reason in (('p','paused','manual'),('c','completed','resume_target_reached'),('r','paused','platform_risk_notice')):
        m=a.set_task(tid,['case-'+tid],status,actor='system' if tid=='r' else 'admin',reason=reason);m['platform_risk']=risk;db.put('account_task',tid,m)
    todos=[t for t in s.reconcile([],[]) if t['kind']=='platform_risk_notice']
    idle=[t for t in todos if t['title']=='平台出现风险提示，已记录']
    assert [t['task_id'] for t in idle]==['p'] and '任务保持原状态' in idle[0]['detail']
    assert [t['task_id'] for t in todos if t not in idle]==['r']


def test_risk_phrase_outside_a_notice_raises_one_closable_suspect_todo_per_day(tmp_path):
    # 11-28 终审复核：收窄识别后的兜底。整页文字有风险词、提示位置上没有：不暂停，只出一条可手动关闭的“疑似风险提示”待办，每个账号每天最多一条。
    import time
    from cloakup.autonomy import day_key
    db=Database(tmp_path);s=AttentionStore(db)
    db.put('platform_risk_suspect','boss',{'id':'boss','day':day_key(),'phrase':'环境存在异常','at':time.time()})
    [todo]=[t for t in s.reconcile([],[]) if t['kind']=='platform_risk_suspect']
    assert todo['status']=='pending' and todo['manual_close'] is True
    for word in ('环境存在异常','任务照常运行','执行浏览器','候选人自己','关闭'):assert word in todo['detail']
    assert s.update(todo['id'],{'status':'resolved','note':'候选人消息里的话'})['status']=='resolved'
    assert [t for t in s.reconcile([],[]) if t['kind']=='platform_risk_suspect'][0]['status']=='resolved'


# 11-28 第二批 B（11-27 草稿暂停 311 分钟）：登录、验证、草稿类暂停的原待办保留到任务恢复，补一句系统会自动只读检查；
# 到上限写明“已停止自动检查，处理后请点继续”；页面仍有问题时不新增待办。
def _draft_pause(tmp_path):
    from cloakup.account_execution import AccountExecution
    db=Database(tmp_path);s=AttentionStore(db);a=AccountExecution(db)
    a.set_task('task',['case'],'paused',actor='system',reason='selection_blocked:draft_present')
    run={'id':'r'*32,'account_runner':True,'status':'running','created':1,'selection_recovery':{'case':{'status':'blocked','task_id':'task','incident_id':'i1','updated_at':1,
         'attempts':1,'max_attempts':3,'diagnostics':{'stage':'recover_guard','reason':'draft_present'}}}}
    return db,s,a,run


def test_11_27_draft_pause_todo_says_the_system_checks_and_closes_after_the_automatic_resume(tmp_path):
    db,s,a,run=_draft_pause(tmp_path)
    [todo]=[t for t in s.reconcile([run],[]) if t['kind']=='execution_recovery']
    assert todo['status']=='pending' and '约每 10 分钟只读查看一次' in todo['detail'] and '不会替你登录' in todo['detail']
    # 页面仍有问题、系统查了几次：还是同一条待办，不新增
    db.put('page_recovery','page_problem',{'id':'page_problem','task_ids':['task'],'checks':3,'result':'waiting','reason':'draft_present'})
    assert [t['id'] for t in s.reconcile([run],[]) if t['status']!='resolved']==[todo['id']]
    # 系统恢复后（第一轮只读核验）旧异常转为重新核验，核验通过后自动关闭
    a.set_task('task',['case'],'running',actor='system',reason='page_recovered')
    run['selection_recovery']['case'].update(status='recovered')
    assert all(t['status']=='resolved' for t in s.reconcile([run],[]) if t['kind']=='execution_recovery')


def test_11_27_draft_pause_todo_says_automatic_checks_stopped_at_the_cap(tmp_path):
    db,s,a,run=_draft_pause(tmp_path)
    db.put('page_recovery','page_problem',{'id':'page_problem','task_ids':['task'],'checks':36,'result':'capped','cap':'incident','reason':'本次暂停已自动检查 36 次（约 6 小时）仍未处理好'})
    [todo]=[t for t in s.reconcile([run],[]) if t['kind']=='execution_recovery']
    assert '已停止自动检查' in todo['detail'] and '点继续' in todo['detail'] and '36 次' in todo['detail'] and '约每 10 分钟' not in todo['detail']


def test_page_problem_todo_does_not_promise_checks_without_an_executor_or_browser(tmp_path):
    db,s,a,run=_draft_pause(tmp_path)
    run.update(status='failed',browser_kept_open=False)
    [todo]=[t for t in s.reconcile([run],[]) if t['kind']=='execution_recovery']
    assert '系统不会自动检查' in todo['detail'] and '约每 10 分钟' not in todo['detail']


def test_11_26_login_executor_error_todo_says_the_system_checks_then_stops_at_the_cap(tmp_path):
    # 11-26 10:37 “BOSS 已显示登录表单”：执行器出错停下，浏览器保留；任务异常待办补一句自动检查，到上限写明停止
    from cloakup.account_execution import AccountExecution
    db=Database(tmp_path);s=AttentionStore(db);a=AccountExecution(db)
    run={'id':'r'*32,'mode':'boss_autopilot','account_runner':True,'status':'failed','created':1,'params':{},'restart_blocked':True,'browser_kept_open':True,
         'error':'SourcingError: BOSS 已显示登录表单，请在专用窗口重新登录后继续；未读取岗位'}
    member=a.set_task('task',['case'],'paused',reason='executor_error:SourcingError')
    member['page_pause']={'reason':'login_required','at':member['history'][-1]['at'],'run_id':run['id']};db.put('account_task','task',member)
    [todo]=[t for t in s.reconcile([run],[]) if t['title']=='任务异常待处理']
    assert '约每 10 分钟只读查看一次' in todo['detail'] and '登录表单' in todo['detail']
    db.put('page_recovery','page_problem',{'id':'page_problem','task_ids':['task'],'result':'capped','cap':'daily','reason':'今天已自动检查 72 次'})
    [todo]=[t for t in s.reconcile([run],[]) if t['title']=='任务异常待处理']
    assert '已停止自动检查（今天已自动检查 72 次）' in todo['detail'] and '点继续' in todo['detail']
    # 系统恢复后（新的执行器运行）待办自动关闭
    a.set_task('task',['case'],'running',actor='system',reason='page_recovered')
    newer={'id':'n'*32,'mode':'boss_autopilot','account_runner':True,'status':'running','created':2,'params':{}}
    assert all(t['status']=='resolved' for t in s.reconcile([run,newer],[]) if t['title']=='任务异常待处理')


def test_fix1_after_a_service_restart_the_todo_does_not_promise_checks(tmp_path,monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY','test-only')
    # 修正轮 1：服务重启后执行浏览器已关，失败运行上留着 browser_kept_open=True；启动时清掉，待办照实说不会自动检查、处理后点继续
    from cloakup.workbench import Workbench
    from cloakup.account_execution import AccountExecution
    m=Workbench(tmp_path);m.close()
    db=m.db;a=AccountExecution(db)
    run={'id':'r'*32,'mode':'boss_autopilot','account_runner':True,'status':'failed','created':1,'params':{},'restart_blocked':True,'browser_kept_open':True,
         'error':'SourcingError: BOSS 已显示登录表单，请在专用窗口重新登录后继续；未读取岗位'}
    db.put('run',run['id'],run)
    member=a.set_task('task',['case'],'paused',reason='executor_error:SourcingError')
    member['page_pause']={'reason':'login_required','at':member['history'][-1]['at'],'run_id':run['id']};db.put('account_task','task',member)
    m=Workbench(tmp_path)
    try:
        assert m.jobs[run['id']]['browser_kept_open'] is False
        [todo]=[t for t in m.attention.reconcile(list(m.jobs.values()),[]) if t['title']=='任务异常待处理']
        assert '系统不会自动检查' in todo['detail'] and '点继续' in todo['detail'] and '约每 10 分钟' not in todo['detail']
    finally:m.close()


def test_fix1_todo_says_stopped_when_this_task_used_its_own_checks_and_hints_the_chat_page(tmp_path):
    db,s,a,run=_draft_pause(tmp_path)
    db.put('page_recovery','page_problem',{'id':'page_problem','task_ids':['task'],'result':'waiting','reason':'page_changed','member_checks':{'task':{'at':0,'checks':36}}})
    [todo]=[t for t in s.reconcile([run],[]) if t['kind']=='execution_recovery']
    assert '已停止自动检查' in todo['detail'] and '点继续' in todo['detail']
    db.put('page_recovery','page_problem',{'id':'page_problem','task_ids':['task'],'result':'waiting','reason':'page_changed','member_checks':{'task':{'at':0,'checks':2}}})
    [todo]=[t for t in s.reconcile([run],[]) if t['kind']=='execution_recovery']
    assert '不在沟通页' in todo['detail'] and '“消息”' in todo['detail'] and '约每 10 分钟' in todo['detail']


def test_todo_says_draft_checks_wait_while_another_task_drives_the_page(tmp_path):
    # 11-28 二批终审：另一个任务在运行时系统不查输入框草稿暂停；执行器自己在别的页面时也不让管理员去切回沟通页。
    db,s,a,run=_draft_pause(tmp_path)
    db.put('page_recovery','page_problem',{'id':'page_problem','task_ids':['task'],'result':'executor_active','reason':'page_changed','member_checks':{'task':{'at':0,'checks':2}}})
    [todo]=[t for t in s.reconcile([run],[]) if t['kind']=='execution_recovery']
    assert '不在沟通页' not in todo['detail'] and '其他任务在运行' in todo['detail']


def test_daily_action_budget_todo_only_for_the_day_and_closes_itself(tmp_path,monkeypatch):
    # 11-28 第二批 D：账号当天页面操作用满上限（11-28 外挂警告加固：1500→1000）次，生成“今天的页面操作已达上限”（只能自动关闭）；本小时用满不生成待办；次日自动关闭。
    import cloakup.account_execution as ae
    from types import SimpleNamespace as NS
    from cloakup.attention import AUTO_CLOSE_ONLY
    db=Database(tmp_path);s=AttentionStore(db);a=ae.AccountExecution(db)
    clock=[1_800_000_000.0]
    monkeypatch.setattr(ae,'time',NS(time=lambda:clock[0]))
    def todo():return next((t for t in s.reconcile([],[]) if t['kind']=='action_budget'),None)
    start=clock[0]-clock[0]%3600
    for i in range(40):a.spend_action('click',now=start+i)
    clock[0]=start+600
    assert a.action_budget()['exhausted']=='hour' and todo() is None
    db.put('action_budget',ae.BOSS_ENV,{**db.get('action_budget',ae.BOSS_ENV),'day_used':250})
    item=todo()
    assert item['status']=='pending' and item['title']=='今天的页面操作已达上限' and item['manual_close'] is False and 'action_budget' in AUTO_CLOSE_ONLY
    assert '250' in item['detail'] and '下一个执行时段' in item['detail'] and '明天' not in item['detail'] and '自动关闭' in item['detail']
    clock[0]+=86400
    assert todo()['status']=='resolved'


@pytest.mark.real_limits
def test_schedule_that_never_meets_the_window_ceiling_raises_a_todo(tmp_path):
    # 11-28 警告后降强度 Fix round 1：任务自己的时段和系统上限（工作日 9:30–12:00、13:30–18:00）没有交集（例如只在晚上或只在周末）时，
    # 任务一直“等待执行时段”、永远不运行，却没有任何提示。生成待办（只能随真实状态关闭），时段改到有交集或任务停止后自动关闭。
    import cloakup.account_execution as ae
    from cloakup.attention import AUTO_CLOSE_ONLY
    db=Database(tmp_path);s=AttentionStore(db);a=ae.AccountExecution(db)
    base={'enabled':True,'timezone':'Asia/Shanghai','weekdays':[0,1,2,3,4,5,6],'work_minutes':50,'rest_min_minutes':5,'rest_max_minutes':10}
    def put(windows,weekdays=None):db.put('task','task',{'id':'task','config':{'name':'寻访任务','schedule':{**base,'windows':windows,**({'weekdays':weekdays} if weekdays else {})}}})
    def todo():return next((t for t in s.reconcile([],[]) if t['kind']=='schedule_never_runs' and t['status']!='resolved'),None)
    put([{'start':'09:00','end':'12:00'},{'start':'13:30','end':'23:30'}]);a.set_task('task',['case'],'running')
    assert todo() is None
    put([{'start':'20:30','end':'23:00'}])  # 12-05 起上限到 20:00
    item=todo()
    assert item and item['task_id']=='task' and item['manual_close'] is False and 'schedule_never_runs' in AUTO_CLOSE_ONLY
    assert '9:30' in item['detail'] and '20:30–23:00' in item['detail'] and '需要' in item['detail']
    put([{'start':'09:00','end':'18:00'}],weekdays=[5,6]);assert todo() is None  # 12-05 起周末也在上限内
    put([{'start':'09:00','end':'18:00'}]);assert todo() is None
    put([{'start':'19:00','end':'23:00'}]);a.set_task('task',['case'],'stopped');assert todo() is None


def test_risk_todos_show_the_account_level_cooldown_end_after_a_second_hard_notice(tmp_path):
    # 11-29 Fix round 2（I3）：待办里的冷静期结束日只按这个任务自己的风险记录算。任务已因风险提示暂停（或只记了 idle）后又来一次硬风控，
    # 账号级冷静期顺延了，成员记录没变，待办仍写旧日期，管理员按旧日期去恢复会被拒绝。改按账号级记录和各成员记录里最晚的一个写。
    import time
    from cloakup.account_execution import AccountExecution
    from cloakup.access import note_hard_risk,cooldown_text,risk_cooldown_until
    db=Database(tmp_path);s=AttentionStore(db);a=AccountExecution(db)
    now=time.time();old=now-2*86400
    for tid,reason in (('r','platform_risk_notice'),('p','manual')):
        m=a.set_task(tid,['case-'+tid],'paused',actor='system' if tid=='r' else 'admin',reason=reason)
        m['platform_risk']={'text':'外挂','at':old,'level':'hard',**({'idle':True} if tid=='p' else {})};db.put('account_task',tid,m)
    def details():
        todos=[t for t in s.reconcile([],[]) if t['kind']=='platform_risk_notice' and t['status']!='resolved']
        assert sorted(t['task_id'] for t in todos)==['p','r'];return [t['detail'] for t in todos]
    stale=cooldown_text(risk_cooldown_until({'at':old,'level':'hard'}))
    assert all(stale in d for d in details())
    end=note_hard_risk(db,'封禁',now=now);fresh=cooldown_text(end)
    assert fresh!=stale and all(fresh in d and stale not in d for d in details())


def test_hard_notice_with_no_restartable_task_raises_an_account_level_cooldown_todo(tmp_path):
    # 11-29 Fix round 2（I3）：硬风控出现时任务都已停止／完成（或还没有任务）：冷静期照记、启动照拒，但没有任何待办，管理员不知道账号在冷静期。
    # 账号在冷静期内而没有任务级风险待办时，出一条账号级待办（写明结束日）；冷静期结束后自动关闭；有任务级风险待办时不重复。
    import time
    from cloakup.account_execution import AccountExecution
    from cloakup.access import note_hard_risk,cooldown_text
    db=Database(tmp_path);s=AttentionStore(db);a=AccountExecution(db)
    a.set_task('s',['case-s'],'stopped',actor='admin',reason='manual')
    def risk():return [t for t in s.reconcile([],[]) if t['kind']=='platform_risk_notice' and t['status']!='resolved']
    assert not risk()
    now=time.time();end=note_hard_risk(db,'外挂',now=now)
    todo,=risk()
    assert todo['title']=='平台出现反自动化类警告，账号在冷静期' and '外挂' in todo['detail'] and cooldown_text(end) in todo['detail'] and '自动关闭' in todo['detail']
    with pytest.raises(ValueError,match='自动解除'):s.update(todo['id'],{'status':'resolved','note':'手动关闭'})
    m=a.set_task('p',['case-p'],'paused',actor='admin',reason='manual');m['platform_risk']={'text':'外挂','at':now,'level':'hard','idle':True};db.put('account_task','p',m)
    assert [t.get('task_id') for t in risk()]==['p']
    a.set_task('p',['case-p'],'stopped',actor='admin',reason='manual');assert [t['id'] for t in risk()]==[todo['id']]
    db.put('platform_risk_cooldown','boss',{'id':'boss','text':'外挂','at':now-5*86400,'level':'hard'})
    m=next(x for x in a.members() if x['id']=='p');m['platform_risk']={**m['platform_risk'],'at':now-5*86400};db.put('account_task','p',m)
    assert not risk()


def test_selector_drift_todo_text_unchanged_for_boss(tmp_path):
    # 11-29 批 1 Task 5：待办里的文件名改由适配的定位模块推导，BOSS 的发送类定位失效待办与改造前逐字相同（改造前快照）。
    import time
    from cloakup import boss_selectors as bs
    db=Database(tmp_path);bs.record(db,'chat.editor',False,0,time.time())
    todo=[t for t in AttentionStore(db).reconcile([],[]) if t['kind']=='selector_drift']
    assert len(todo)==1 and todo[0]['title']=='BOSS 页面结构可能变了：会话输入框'
    assert todo[0]['detail']==('在沟通页上（地址和页面标志都确认无误、没有掉登录或验证），系统用来找「会话输入框」的页面定位（登记名 chat.editor）今天已连续 1 次一个都没找到或不符合预期，很可能是 BOSS 改了页面结构。'
        '已做：这是发送用的定位，为免发错人，任务已按页面问题暂停，没有输入或发送任何消息；系统不会自动替换发送用的定位。'
        '需要：请维护者打开执行浏览器（http://127.0.0.1:8766/browser/boss/vnc.html?autoconnect=1&resize=scale&path=browser/boss/websockify）对照页面，在 cloakup/boss_selectors.py 更新这一项的定位并按发布流程上线，然后在任务页恢复任务；系统再次看到它正常、或第二天不再出现时，此待办自动关闭。')


def test_selector_override_todo_text_unchanged_for_boss(tmp_path):
    # 11-29 批 1 终审：“页面定位已自动更新”待办与 selector_drift 共用推导出的文件名，BOSS 的待办与改造前（7ccab50）逐字相同（改造前快照）。
    from cloakup import boss_selectors as bs
    saved=dict(bs.OVERRIDES)
    try:
        db=Database(tmp_path);old=bs.REGISTRY['jobs.row']['selector']
        db.put(bs.OVERRIDE_KIND,'jobs.row',{'id':'jobs.row','name':'jobs.row','page':'jobs','label':'职位管理列表行','original':old,'old':old,'new':'ul.job-list-v3 > li.job-card','at':1764300000.5,'rounds':3})
        bs.load_overrides(db)
        todo=[t for t in AttentionStore(db).reconcile([],[]) if t['kind']=='selector_override']
        assert len(todo)==1
        assert todo[0]['title']=='BOSS 页面定位已自动更新：职位管理列表行'
        assert todo[0]['detail']==('在职位管理页上，系统用来找「职位管理列表行」的页面定位（登记名 jobs.row）原写法连续失效，模型只看页面结构（不含候选人内容）提议了新写法，'
            '系统在页面上只读核对连续 3 轮都符合预期，已自动换用：原写法 ul.job-list-content > li.job-item-container → 新写法 ul.job-list-v3 > li.job-card。'
            '已做：只换了这一项读取用的定位，发送用的定位和发送前核验都没变，任务照常运行，没有因此向候选人发送任何消息。'
            '需要：请维护者在执行浏览器（http://127.0.0.1:8766/browser/boss/vnc.html?autoconnect=1&resize=scale&path=browser/boss/websockify）对照页面确认新写法，再改进 cloakup/boss_selectors.py；'
            '如果新写法不对，在工作台以管理员身份请求 POST /api/selector-overrides/jobs.row/revert（带 X-Cloakup-Token，请求体 {}）即恢复原写法，立即生效（此待办随之关闭）。确认后可手动关闭此待办。')
    finally:
        bs.OVERRIDES.clear();bs.OVERRIDES.update(saved);bs.rebind()


def test_liepin_page_problem_note_reads_the_liepin_check_record(tmp_path,liepin_adapter):
    # 11-29 猎聘第 2 批 Task 2：页面问题检查记录按平台分键，待办说明读本平台的记录（BOSS 仍读 page_recovery/page_problem）。
    from cloakup.account_execution import AccountExecution
    from cloakup.attention import _page_check_note
    db=Database(tmp_path);a=AccountExecution(db)
    a.set_task('lp',['case-l'],'paused',actor='system',reason='selection_blocked:draft_present',env='liepin:default')
    member=a.members()[0]
    db.put('page_recovery','page_problem',{'id':'page_problem','task_ids':['lp'],'result':'capped','reason':'今天已自动检查 72 次'})
    assert '已停止自动检查' not in _page_check_note(db,member,RUNNER)
    db.put('page_recovery','page_problem:liepin',{'id':'page_problem:liepin','task_ids':['lp'],'result':'capped','reason':'今天已自动检查 72 次'})
    assert '已停止自动检查' in _page_check_note(db,member,RUNNER)


# ---- 11-29 猎聘第 2 批 Task 9：猎聘的待办标【猎聘】、正文写猎聘；BOSS 待办一字不动。 ----
def _risk_world(tmp_path,env=None):
    import time
    from cloakup.account_execution import AccountExecution
    db=Database(tmp_path);s=AttentionStore(db);a=AccountExecution(db)
    a.set_task('t'*32,['c'*32],'paused',actor='system',reason='platform_risk_notice',**({'env':env} if env else {}))
    m=db.get('account_task','t'*32);m['platform_risk']={'text':'外挂','at':time.time(),'level':'hard'};db.put('account_task',m['id'],m)
    return db,s


BOSS_RISK_DETAIL_HEAD='BOSS 页面出现“外挂”提示（这是反自动化类警告，平台可能认为账号在用外挂或第三方工具）。系统已立即暂停任务并停止本次执行，没有等提示消失后继续，也不会自动重启。需要：平台反自动化类警告后的冷静期（3 个自然日）到 '


def test_boss_todo_text_snapshot_unchanged(tmp_path):
    # BOSS 成员的风险待办：标题、正文开头与结尾逐字不变，没有平台前缀、没有新增引用字段。
    db,s=_risk_world(tmp_path)
    [todo]=[t for t in s.reconcile([],[]) if t['kind']=='platform_risk_notice']
    assert todo['title']=='平台出现风险提示，任务已停止' and todo['detail'].startswith(BOSS_RISK_DETAIL_HEAD)
    assert '冷静期内系统不做任何自动操作，请人工登录 BOSS 处理消息。冷静期满后恢复前，建议先人工登录 BOSS，查看账号状态和平台通知（是否有违规、限制或封禁记录），确认可以继续后手动恢复任务；' in todo['detail']
    assert 'platform' not in todo and '猎聘' not in todo['title']+todo['detail']


def test_liepin_todo_labelled(tmp_path):
    db,s=_risk_world(tmp_path,env='liepin:default')
    todos=[t for t in s.reconcile([],[]) if t['kind']=='platform_risk_notice']
    assert len(todos)==1 and todos[0]['title']=='【猎聘】平台出现风险提示，任务已停止'
    detail=todos[0]['detail']
    assert detail.startswith('猎聘 页面出现“外挂”提示') and 'BOSS' not in detail and '请人工登录 猎聘 处理消息' in detail and '建议先人工登录 猎聘' in detail
    # 再对一次账：不叠加前缀、待办编号不变。
    again=[t for t in s.reconcile([],[]) if t['kind']=='platform_risk_notice']
    assert [(t['id'],t['title']) for t in again]==[(todos[0]['id'],todos[0]['title'])]


def test_account_level_cooldown_and_suspect_todos_per_platform(tmp_path):
    # A5：账号级冷静期和疑似风险字样待办按每个已登记平台各读各的键；猎聘的标【猎聘】，BOSS 的 key 与文字不变。
    import time
    from cloakup.autonomy import day_key
    db=Database(tmp_path);s=AttentionStore(db);now=time.time()
    db.put('platform_risk_cooldown','liepin',{'id':'liepin','text':'外挂','at':now,'level':'hard'})
    db.put('platform_risk_suspect','liepin',{'id':'liepin','day':day_key(),'phrase':'违规','at':now})
    todos=s.reconcile([],[])
    cool=[t for t in todos if t['kind']=='platform_risk_notice'];sus=[t for t in todos if t['kind']=='platform_risk_suspect']
    assert [t['title'] for t in cool]==['【猎聘】平台出现反自动化类警告，账号在冷静期'] and cool[0]['platform']=='liepin'
    assert cool[0]['detail'].startswith('猎聘 页面出现“外挂”提示') and '请人工登录 猎聘 处理消息' in cool[0]['detail'] and 'BOSS' not in cool[0]['detail']
    assert [t['title'] for t in sus]==['【猎聘】页面出现疑似风险提示的字样'] and 'BOSS' not in sus[0]['detail'] and '“违规”' in sus[0]['detail']
    # BOSS 同时也有：两条各自存在，BOSS 的不带前缀、编号与原来相同。
    import hashlib
    db.put('platform_risk_cooldown','boss',{'id':'boss','text':'外挂','at':now,'level':'hard'})
    db.put('platform_risk_suspect','boss',{'id':'boss','day':day_key(),'phrase':'违规','at':now})
    todos=[t for t in s.reconcile([],[]) if t['status']=='pending']
    boss=[t for t in todos if t['kind'] in ('platform_risk_notice','platform_risk_suspect') and not t['title'].startswith('【')]
    assert {t['title'] for t in boss}=={'平台出现反自动化类警告，账号在冷静期','页面出现疑似风险提示的字样'} and all('platform' not in t for t in boss)
    assert any(t['id']==hashlib.sha256(('platform_risk_suspect:'+day_key()).encode()).hexdigest()[:32] for t in boss)
    assert len([t for t in todos if t['title'].startswith('【猎聘】')])==2
    # 猎聘任务的成员级风险待办在时，猎聘的账号级冷静期待办不出；BOSS 的照旧出。
    from cloakup.account_execution import AccountExecution
    AccountExecution(db).set_task('t'*32,['c'*32],'paused',actor='system',reason='platform_risk_notice',env='liepin:default')
    m=db.get('account_task','t'*32);m['platform_risk']={'text':'外挂','at':now,'level':'hard'};db.put('account_task',m['id'],m)
    titles=[t['title'] for t in s.reconcile([],[]) if t['status']=='pending' and t['kind']=='platform_risk_notice']
    assert sorted(titles)==sorted(['【猎聘】平台出现风险提示，任务已停止','平台出现反自动化类警告，账号在冷静期'])


def test_liepin_errand_stuck_todo_says_a_refresh_starts_a_readonly_run(tmp_path,monkeypatch):
    # A4：猎聘排队超时的待办不用 BOSS 原文；R3 起没有猎聘执行器时再点刷新会直接起只读操作。BOSS 的原文不变。
    import time
    from cloakup import browser_errands
    monkeypatch.setattr(browser_errands,'window_open_db',lambda db,now=None,platform='boss':True)
    db=Database(tmp_path);s=AttentionStore(db)
    db.put(browser_errands.KIND,'e'*32,{'id':'e'*32,'kind':'job_list','status':'pending','at':time.time()-3600,'actor':'admin','platform':'liepin'})
    db.put(browser_errands.KIND,'f'*32,{'id':'f'*32,'kind':'job_list','status':'pending','at':time.time()-3600,'actor':'admin'})
    todos={t['errand_id']:t for t in s.reconcile([],[]) if t['kind']=='browser_errand_stuck'}
    lp,boss=todos['e'*32],todos['f'*32]
    assert lp['title']=='【猎聘】岗位读取或绑定等待超时' and '点“继续处理”会带起执行' not in lp['detail'] and '猎聘账号任务' in lp['detail'] and 'BOSS' not in lp['detail']
    # 11-29 Task 9b 裁定 R3：没有猎聘执行器时再点刷新会直接起一次只读操作；最近一次没能开始的原因写进待办
    assert '直接起一次只读操作' in lp['detail']
    db.put(browser_errands.KIND,'e'*32,{**db.get(browser_errands.KIND,'e'*32),'waiting':{'reason':'没有在 猎聘 上执行：当前不在系统允许的执行时段','at':time.time()}})
    lp={t['errand_id']:t for t in s.reconcile([],[]) if t['kind']=='browser_errand_stuck'}['e'*32]
    assert '最近一次没能开始：没有在 猎聘 上执行' in lp['detail']
    assert boss['title']=='BOSS 岗位读取或绑定等待超时' and '没有执行器时，点“继续处理”会带起执行。' in boss['detail']


def test_rehearsal_errand_todos_name_the_rehearsal(tmp_path,monkeypatch):
    # 11-30 猎聘外联演练 Task 6：演练代办的待办不说“岗位读取或绑定”，也不说再点刷新会起只读运行（演练只由执行器做）。
    import time
    from cloakup import browser_errands
    monkeypatch.setattr(browser_errands,'window_open_db',lambda db,now=None,platform='boss':True)
    db=Database(tmp_path);s=AttentionStore(db)
    base={'kind':'outreach_rehearsal','actor':'admin','platform':'liepin','case_id':'c'*32,'title':'测试职位A','at':time.time()-3600}
    db.put(browser_errands.KIND,'e'*32,{**base,'id':'e'*32,'status':'pending','waiting':{'reason':'猎聘执行器没有在运行，演练请求保持排队','at':time.time()}})
    stuck={t['errand_id']:t for t in s.reconcile([],[]) if t['kind']=='browser_errand_stuck'}['e'*32]
    assert '首聊演练等待超时' in stuck['title'] and '刷新' not in stuck['detail'] and '最近一次没能开始：猎聘执行器没有在运行' in stuck['detail']
    db.put(browser_errands.KIND,'e'*32,{**base,'id':'e'*32,'status':'failed','error':'岗位还没有生效的必须项，演练不开批'})
    failed={t['errand_id']:t for t in s.reconcile([],[]) if t['kind']=='browser_errand' and t['status']=='pending'}['e'*32]
    assert '首聊演练未完成' in failed['title'] and '必须项' in failed['detail'] and '没有开聊' in failed['detail']


def test_unknown_receipt_older_than_a_week_is_let_go(tmp_path):
    # 11-30 管理员：回执不明超过 7 天不再核对、直接放下：待办自动关闭（消息仍记回执不明，系统不会重发）。7 天内的照旧提醒。
    import time
    s=AttentionStore(Database(tmp_path));now=time.time()
    person={'id':'p','status':'delivery_unknown','profile':{'display_name':'李某'},'inbox':[],'outbox':[{'id':'m','status':'delivery_unknown','intent':'reply','claimed_at':now-6*86400}]}
    case={'id':'c'*32,'job':{'label':'岗位A'},'candidates':{'p':person}}
    [todo]=[t for t in s.reconcile([],[case]) if t['kind']=='delivery_unconfirmed']
    assert todo['status']=='pending'
    person['outbox'][0]['claimed_at']=now-8*86400
    closed=next(t for t in s.reconcile([],[case]) if t['id']==todo['id'])
    assert closed['status']=='resolved' and closed['auto_resolved'] and person['outbox'][0]['status']=='delivery_unknown'


def test_must_have_drafts_raise_a_todo_until_cleared(tmp_path,liepin_adapter):
    # 11-30 Task 4 fix round 1：读到 JD 生成必须项草稿后要管理员核对保存、再发起规划：生成待办，草稿清空（保存生效）后自动关闭。
    s=AttentionStore(Database(tmp_path))
    case={'id':'c'*32,'platform':'liepin','job':{'label':'测试职位A'},'candidates':{},
          'job_sourcing':{'greeting':'','outreach_terms':[],'recommend_filters':[],'must_haves':[],'must_have_drafts':[{'id':'mh_d1','text':'本科及以上学历','source':'jd','note':''},{'id':'mh_d2','text':'五年以上经验','source':'jd','note':''}]}}
    [todo]=[t for t in s.reconcile([],[case]) if t['kind']=='must_have_drafts']
    assert todo['status']=='pending' and todo['title']=='【猎聘】岗位必须项草稿待确认' and todo['case_id']==case['id']
    assert '2 条' in todo['detail'] and '核对' in todo['detail'] and '规划' in todo['detail'] and 'BOSS' not in todo['detail']
    case['job_sourcing'].pop('must_have_drafts')
    assert next(t for t in s.reconcile([],[case]) if t['id']==todo['id'])['status']=='resolved'


def test_same_fact_only_raises_one_todo(tmp_path):
    # 12-01 3a 设计 5.5：同一条事实带联系方式，两位候选人都被拦下 → 只出一条待办（按来源去重），列出两位编号与类别，不含号码原文；都发出过新消息后自动关闭。
    s=AttentionStore(Database(tmp_path))
    blocked=lambda cid:{'id':cid,'inbox':[],'outbox':[{'id':'d'+cid,'status':'stale','text':'电话 13800138000','created_at':100}],'contact_blocked':{'at':100,'categories':['phone'],'source_id':'fact:2'}}
    case={'id':'c'*32,'job':{'label':'测试岗位'},'candidates':{'a':blocked('a'),'b':blocked('b'),'z':{'id':'z','inbox':[],'outbox':[]}},'faq':[]}
    todos=[t for t in s.reconcile([],[case]) if t['kind']=='contact_blocked']
    assert len(todos)==1 and todos[0]['candidate_ids']==['a','b'] and '编号 1、2' in todos[0]['detail'] and '电话号码' in todos[0]['detail']
    assert '13800138000' not in str(todos) and todos[0]['manual_close']
    case['candidates']['a']['outbox'].append({'id':'s1','status':'sent','created_at':200})
    assert next(t for t in s.reconcile([],[case]) if t['kind']=='contact_blocked')['status']=='pending'
    case['candidates']['b']['outbox'].append({'id':'s2','status':'sent','created_at':200})
    assert all(t['status']=='resolved' for t in s.reconcile([],[case]) if t['kind']=='contact_blocked')


def test_origin_unknown_deferral_says_why_in_the_isolated_chat_todo(tmp_path):
    # 12-01 3a Task 3 复核遗留：因读不出会话由谁发起而放下的会话，待办不能说成“页面上的人或岗位对不上”。
    import time
    s=AttentionStore(Database(tmp_path))
    case=_question_case([])
    case['candidates']['one'].update(conversation={'chat_id':'u1'},profile={'display_name':'候选人 9'})
    case['deferred_chat_ids']=['u1'];case['deferred_chat_since']={'u1':time.time()-25*3600}
    case['audit']=[{'kind':'conversation_origin_unknown','at':time.time()-25*3600+1,'details':{'chat_id':'u1'}}]
    [todo]=[t for t in s.reconcile([],[case]) if t['kind']=='isolated_chat']
    assert '读不出这条会话由谁发起' in todo['detail'] and '对不上' not in todo['detail'] and 'BOSS' not in todo['detail']


def test_question_todo_uses_the_case_platform_reply_target(tmp_path,monkeypatch):
    # 12-01 3a 终审 M1：问题待办里的 reply_target(c) 没传平台，猎聘候选人按 BOSS 的平台文字挑“要回应的那条”。现在按岗位所属平台；BOSS 不变。
    from cloakup import decision_runtime
    seen=[];real=decision_runtime.reply_target
    monkeypatch.setattr(decision_runtime,'reply_target',lambda person,platform='boss':seen.append(platform) or real(person,platform))
    person=lambda:{'id':'p','status':'waiting_reply','inbox':[{'external_id':'q1','text':'请问底薪多少？'}],'outbox':[],'history':[],'platform_actions':[]}
    cases=[{'id':'l'*32,'platform':'liepin','job':{'label':'测试岗位'},'faq':[],'candidates':{'p':person()}},{'id':'b'*32,'job':{'label':'测试岗位'},'faq':[],'candidates':{'p':person()}}]
    AttentionStore(Database(tmp_path)).reconcile([],cases)
    assert seen==['liepin','boss']


def test_sourcing_overview_counts_first_contacts_per_platform():
    # 12-02 猎聘第 3b 批 Task 2：每日上限按岗位所在平台（BOSS 8；猎聘跟级别，没有库按第 1 级 5），当天首聊数按平台分开给出。
    import time
    def case(cid,n,**extra):
        return {'id':cid,'job':{'label':cid},'autonomy':{'enabled':True,'daily_new_limit':20},'candidates':{'p%d'%i:{'outbox':[{'intent':'first_contact','status':'sent','claimed_at':time.time()}]} for i in range(n)},**extra}
    class Db:
        def get(self,kind,key):
            if (kind,key)==('outreach_level','liepin'):return {'id':'liepin','level':3}
            raise FileNotFoundError(kind)
    view=sourcing_overview([case('b',3),case('l',2,platform='liepin')],[])
    assert [(r['platform'],r['daily_limit'],r['today_claimed']) for r in view['jobs']]==[('boss',8,3),('liepin',5,2)]
    assert view['account_claimed']==5 and view['claimed_by_platform']=={'boss':3,'liepin':2}
    assert [r['daily_limit'] for r in sourcing_overview([case('b',0),case('l',0,platform='liepin')],[],Db())['jobs']]==[8,20]


def test_todo_for_admin_first_contact_and_auto_close(tmp_path):
    # 12-02 猎聘第 3b 批 Task 5（设计 4.3）：猎聘首聊人工阶段的代点记录 → 待办写清候选人编号、岗位、开聊职位、招呼语原文、简历标识、详情页地址、操作顺序和“一键免费开聊请点 × 关闭”；
    # 记录转 sent → 关闭；超过 7 天 → 关闭，执行器安全点把记录作废（expired）。
    import time
    from cloakup import liepin_contact
    from cloakup.sourcing import CaseStore
    db=Database(tmp_path);store=CaseStore(tmp_path,db);s=AttentionStore(db)
    case=store.create('https://h.liepin.com/job/showlistpage','测试职位A');store.bind_job(case,{'title':'测试职位A','requirements':'职业要求'});case=store.load(case['id'])
    assert case['platform']=='liepin'
    person=store.add_candidate(case,'liepin-res:res0001','https://h.liepin.com/search/getConditionItem',{'geek_id':'res0001','display_name':'候选人 3','summary':'张某某 职业经历'})
    msg=store.draft(case,person['id'],'first_contact','您好，看到您的经历想聊聊')
    task={'job_title':'测试职位A（平台）','greeting':'您好，看到您的经历想聊聊','resume_no':'res0001','detail_url':'https://h.liepin.com/resume/showresumedetail?res_id_encode=res0001'}
    record=lambda c:store._message(store.candidate(c,person['id']),msg['id'])
    record(case).update(status='admin_pending',admin_pending_at=time.time(),admin_task=task);store.save(case)
    [todo]=[t for t in s.reconcile([],[store.load(case['id'])]) if t['kind']=='liepin_first_contact']
    assert todo['status']=='pending' and todo['title']=='【猎聘】请在猎聘上亲手打一次招呼' and todo['candidate_id']==person['id'] and todo['message_id']==msg['id'] and todo['manual_close']
    for word in ('候选人 3','测试职位A','测试职位A（平台）','您好，看到您的经历想聊聊','res0001',task['detail_url'],'告知维护方','暂停猎聘任务','可操作模式','弹窗出现后停一下','发出后停一下','再告诉维护方恢复任务',
                 '发出后弹出的“一键免费开聊”请点 × 关闭','没有点击任何按钮','7 天',
                 # 12-02 3b 上线前摸底：按实际走过的路径写具体（noVNC 可操作地址、经 noVNC 剪贴板粘贴详情页地址、新标签页、不要动沟通页标签）。
                 'view_only=0','剪贴板','Ctrl+V','新开一个标签页','不要在沟通页标签里操作'):assert word in todo['detail'],word
    # 12-02 画面和工作台一个端口：猎聘待办指向猎聘自己的执行浏览器链接（/browser/liepin/），不是 BOSS 的。
    assert 'http://127.0.0.1:8766/browser/liepin/vnc.html?autoconnect=1&resize=scale&path=browser/liepin/websockify&view_only=0' in todo['detail'] and '/browser/boss/' not in todo['detail']
    assert '张某某' not in str(todo) and todo['id']==__import__('hashlib').sha256(liepin_contact.todo_key(case['id'],person['id'],msg['id']).encode()).hexdigest()[:32]
    # 系统对上后记录转 sent：待办关闭。
    case=store.load(case['id']);record(case).update(status='sent',approval_actor='admin_on_behalf');store.save(case)
    assert [t['status'] for t in s.reconcile([],[store.load(case['id'])]) if t['kind']=='liepin_first_contact']==['resolved']
    # 重新等管理员、已超过 7 天：待办关闭；执行器安全点作废这条记录，这位不再联系。
    case=store.load(case['id']);record(case).update(status='admin_pending',admin_pending_at=time.time()-7*86400-60);record(case).pop('approval_actor');store.save(case)
    assert [t['status'] for t in s.reconcile([],[store.load(case['id'])]) if t['kind']=='liepin_first_contact']==['resolved']
    assert liepin_contact.expire_admin_pending(store)==1 and record(store.load(case['id']))['status']=='expired'
    assert [t['status'] for t in s.reconcile([],[store.load(case['id'])]) if t['kind']=='liepin_first_contact']==['resolved']
    # 还在 7 天内的照常提醒。
    case=store.load(case['id']);record(case).update(status='admin_pending',admin_pending_at=time.time()-6*86400);store.save(case)
    assert liepin_contact.expire_admin_pending(store)==0 and [t['status'] for t in s.reconcile([],[store.load(case['id'])]) if t['kind']=='liepin_first_contact']==['pending']
    # fix round 1：管理员决定不联系这一位，写说明关闭待办 → 安全点把记录作废（这位不再联系），不必等满 7 天；待办保持关闭。
    with pytest.raises(ValueError):s.update(todo['id'],{'status':'resolved','note':''})
    s.update(todo['id'],{'status':'resolved','note':'这位不合适，不联系'})
    assert record(store.load(case['id']))['status']=='admin_pending' and liepin_contact.manual_hold(store)=='pending'
    assert liepin_contact.expire_admin_pending(store)==1 and liepin_contact.expire_admin_pending(store)==0
    done=record(store.load(case['id']));audit=[a for a in store.audit_entries(case['id']) if a['kind']=='first_contact_admin_expired'][-1]
    assert done['status']=='expired' and '这位不合适，不联系' in audit['details']['reason'] and liepin_contact.manual_hold(store) is None  # 交出是 6 天前：今天可以再交下一位
    assert [t['status'] for t in s.reconcile([],[store.load(case['id'])]) if t['kind']=='liepin_first_contact']==['resolved']


def test_handoff_todo_cautions_and_a_sent_close_note_keeps_the_record_12_02_终审(tmp_path):
    # 12-02 终审 I1 与附带项：交出待办另写①交出后到亲手打招呼前别用同一条招呼语在同一职位上联系其他同姓的人；②发出后关闭简历详情页再告诉维护方恢复任务；
    # ③关闭时备注写“已发”＝已经发出（记录保持等核对，之后在“我发起的”里对上），备注写别的＝决定不联系（记录作废）。
    import time
    from cloakup import liepin_contact
    from cloakup.sourcing import CaseStore
    db=Database(tmp_path);store=CaseStore(tmp_path,db);s=AttentionStore(db)
    case=store.create('https://h.liepin.com/job/showlistpage','测试职位A');store.bind_job(case,{'title':'测试职位A','requirements':'职业要求'});case=store.load(case['id'])
    person=store.add_candidate(case,'liepin-res:res0001','https://h.liepin.com/search/getConditionItem',{'geek_id':'res0001','display_name':'候选人 3','summary':'资料'})
    msg=store.draft(case,person['id'],'first_contact','您好，看到您的经历想聊聊')
    record=lambda c:store._message(store.candidate(c,person['id']),msg['id'])
    record(case).update(status='admin_pending',admin_pending_at=time.time(),admin_task={'job_title':'测试职位A','greeting':'您好，看到您的经历想聊聊'});store.save(case)
    [todo]=[t for t in s.reconcile([],[store.load(case['id'])]) if t['kind']=='liepin_first_contact']
    for part in ('交出后到您亲手打招呼前，请不要用同一条招呼语在同一职位上联系其他同姓的人，否则系统可能认不清是哪一位。',
                 '发出后请关闭您打开的简历详情页，再告诉维护方恢复任务。','如已发出，关闭时备注写“已发”；如决定不联系，备注写别的内容'):assert part in todo['detail'],part
    s.update(todo['id'],{'status':'resolved','note':'已发，下午两点点的'})
    assert liepin_contact.expire_admin_pending(store)==0 and record(store.load(case['id']))['status']=='admin_pending' and liepin_contact.manual_hold(store)=='pending'
    assert [t['status'] for t in s.reconcile([],[store.load(case['id'])]) if t['kind']=='liepin_first_contact']==['resolved']
    # 说“已发”的记录照常 7 天没对上才作废。
    case=store.load(case['id']);record(case)['admin_pending_at']=time.time()-7*86400-60;store.save(case)
    assert liepin_contact.expire_admin_pending(store)==1 and record(store.load(case['id']))['status']=='expired'


def test_unmatched_system_first_contact_gets_a_todo_after_a_day_12_02_终审(tmp_path):
    # 12-02 终审 I2：系统发出的首聊（sent，回执只有第一步、没有会话）在“我发起的”里一直没对上：候选人在那条会话里回复也不会被处理，以前没有待办。
    # 现在超过 24 小时还没对上就出待办（编号、岗位、详情页地址，不写姓名）；记录拿到会话回执时自动关闭，也可以写说明关闭。还欠核对结果的行一直没有结果时同样提醒。
    import time
    from cloakup.sourcing import CaseStore
    db=Database(tmp_path);store=CaseStore(tmp_path,db);s=AttentionStore(db)
    case=store.create('https://h.liepin.com/job/showlistpage','测试职位A');store.bind_job(case,{'title':'测试职位A','requirements':'职业要求'});case=store.load(case['id'])
    person=store.add_candidate(case,'liepin-res:res0002','https://h.liepin.com/search/getConditionItem',{'geek_id':'res0002','display_name':'王某某','summary':'资料'})
    msg=store.draft(case,person['id'],'first_contact','您好，看到您的经历想聊聊')
    record=lambda c:store._message(store.candidate(c,person['id']),msg['id'])
    url='https://h.liepin.com/resume/showresumedetail?res_id_encode=res0002'
    def put(**change):
        c=store.load(case['id']);record(c).update(change);store.save(c)
    def todos():return [t for t in s.reconcile([],[store.load(case['id'])]) if t['kind']=='liepin_first_contact_unmatched']
    put(status='sent',approval_actor='automation',claimed_at=time.time()-3600,sent_at=time.time()-3600,receipt={'evidence':'按钮变了','delivery_status':'submitted','url':url})
    assert todos()==[]
    put(claimed_at=time.time()-25*3600)
    [todo]=todos()
    assert todo['status']=='pending' and todo['title']=='【猎聘】已发出的招呼没能在沟通页对上' and todo['manual_close'] and todo['candidate_id']==person['id'] and todo['message_id']==msg['id']
    for part in ('发生了什么','已做','需要','编号 1','测试职位A',url,'简历标识 res0002','在猎聘“我发起的”里找到这位，如对方已回复请人工接续'):assert part in todo['detail'],part
    assert '王某某' not in str(todo)
    put(receipt={'evidence':'x','conversation':{'chat_id':'c1'}})
    assert [t['status'] for t in todos()]==['resolved']
    # 管理员代点的、BOSS 的、管理员发的都不算；回执不明另有待办。
    put(receipt={'evidence':'x','delivery_status':'submitted'},approval_actor='admin_on_behalf')
    assert [t['status'] for t in todos()]==['resolved']
    # 欠核对结果的行一直没结果（delivery_unknown 也在内）：同一条待办。
    put(approval_actor='automation',status='delivery_unknown')
    c=store.load(case['id']);c['first_contact_owed']={msg['id']:{'c9':0}};store.save(c)
    assert [t['status'] for t in todos()]==['pending']
    s.update(todos()[0]['id'],{'status':'resolved','note':'看过了，没回复'})
    assert [t['status'] for t in todos()]==['resolved']


def test_unmatched_first_contact_todo_is_liepin_only_12_02_终审复审(tmp_path):
    # 12-02 终审复审：“已发出的招呼没能在沟通页对上”只属于猎聘（“我发起的”核对）。BOSS 的首聊同样是 automation 发出、对方回复前没有会话，
    # 24 小时后不能因此出这条待办（BOSS 行为不变）。
    import time
    from cloakup.sourcing import CaseStore
    db=Database(tmp_path);store=CaseStore(tmp_path,db);s=AttentionStore(db)
    case=store.create('https://www.zhipin.com/','测试职位B');store.bind_job(case,{'title':'测试职位B','requirements':'职业要求'});case=store.load(case['id'])
    assert case['platform']=='boss'
    person=store.add_candidate(case,'geek-b1','https://www.zhipin.com/web/chat/recommend',{'geek_id':'b1','display_name':'候选人 1','summary':'资料'})
    msg=store.draft(case,person['id'],'first_contact','您好，想聊聊这个机会')
    c=store.load(case['id']);store._message(store.candidate(c,person['id']),msg['id']).update(status='sent',approval_actor='automation',claimed_at=time.time()-25*3600,sent_at=time.time()-25*3600,receipt={'evidence':'打招呼点击正常返回','delivery_status':'submitted'});store.save(c)
    assert [t for t in s.reconcile([],[store.load(case['id'])]) if t['kind']=='liepin_first_contact_unmatched']==[]


def test_greeting_contact_todo_checks_the_rendered_greeting_12_02_终审(tmp_path):
    # 12-02 终审附带项：开聊前查的是代入岗位名之后的招呼语（greeting_policy.render），待办也按同一段文字看：岗位名里带联系方式时待办同样在。
    from cloakup.sourcing import CaseStore
    db=Database(tmp_path);store=CaseStore(tmp_path,db);s=AttentionStore(db)
    case={'id':'d'*32,'platform':'liepin','job':{'label':'岗位 13800138000'},'desired_greeting':'您好，{{岗位名称}} 想聊聊','candidates':{},
          'first_contact_hold':{'kind':'greeting_contact','categories':['phone'],'at':1}}
    [todo]=[t for t in s.reconcile([],[case]) if t['kind']=='liepin_greeting_contact']
    assert todo['status']=='pending' and '电话号码' in todo['detail']  # 岗位名本身照常写在待办里
    case['job']['label']='测试岗位'
    assert [t['status'] for t in s.reconcile([],[case]) if t['kind']=='liepin_greeting_contact']==['resolved']


def test_liepin_first_contact_hold_todos_follow_the_case_record(tmp_path):
    # 12-02 猎聘第 3b 批 Task 5：开聊弹窗与岗位记录对不上（按 kind 写职位／打招呼语／复核）、招呼语含联系方式（只写类别）；记录清掉或话术改好后自动关闭，都不能手动关闭。
    from cloakup import liepin_contact
    from cloakup.account_execution import AccountExecution
    db=Database(tmp_path);s=AttentionStore(db);account=AccountExecution(db);account.set_task('lp-task',['c'*32],'running',env='liepin:default')
    case={'id':'c'*32,'platform':'liepin','job':{'label':'测试岗位'},'platform_job':{'platform':'liepin','encrypt_id':'12345678','title':'平台职位名'},'desired_greeting':'您好，方便聊聊吗','candidates':{}}
    setup=lambda:[t['status'] for t in s.reconcile([],[case]) if t['kind']=='liepin_contact_setup']
    for kind,words in (('job',('平台职位名','重新绑定')),('greeting',('打招呼语','完全一致','不自动跟随')),('verify',('复核','维护方'))):
        case['first_contact_hold']={'kind':'contact_setup','mismatch':kind,'at':1,**liepin_contact.hold_basis(case)}
        [todo]=[t for t in s.reconcile([],[case]) if t['kind']=='liepin_contact_setup' and t['status']=='pending']
        for word in words+('测试岗位','没有发出消息','释放发送占位','自动关闭'):assert word in todo['detail'],word
        assert todo['manual_close'] and todo['mismatch']==kind
    # fix round 1：岗位的首聊话术改了、绑定的职位换了、岗位不在运行中的任务里了 → 不等下一次开聊，待办就关闭；改回原样（问题还在）又出现。
    case['desired_greeting']='您好，想和您聊聊';assert setup()==['resolved']
    case['desired_greeting']='您好，方便聊聊吗';assert setup()==['pending']
    case['platform_job']['encrypt_id']='87654321';assert setup()==['resolved']
    case['platform_job']['encrypt_id']='12345678';assert setup()==['pending']
    account.set_task('lp-task',['c'*32],'paused',actor='admin',reason='manual');assert setup()==['resolved']
    account.set_task('lp-task',['c'*32],'running');assert setup()==['pending']
    account.set_task('lp-task',[],'running');assert setup()==['resolved']
    account.set_task('lp-task',['c'*32],'running');assert setup()==['pending']
    case.pop('first_contact_hold')
    assert setup()==['resolved']
    case['first_contact_hold']={'kind':'greeting_contact','categories':['phone'],'at':1};case['desired_greeting']='您好，电话 13800138000'
    [todo]=[t for t in s.reconcile([],[case]) if t['kind']=='liepin_greeting_contact']
    assert todo['status']=='pending' and '电话号码' in todo['detail'] and '13800138000' not in str(todo) and not todo['manual_close']
    case['desired_greeting']='您好，方便聊聊吗'
    assert [t['status'] for t in s.reconcile([],[case]) if t['kind']=='liepin_greeting_contact']==['resolved']


def test_setup_hold_is_dropped_when_resolved_or_dismissed(tmp_path):
    # 12-02 Task 5 fix round 1（复核 Important 1）：“开聊弹窗对不上”的记录不能只等下一次开聊成功才清。执行器安全点在这些情况下把它去掉：
    # 岗位话术改了、绑定职位换了、岗位不在运行中的任务里了、管理员写说明关闭了待办（下一批在页面上重新核对）。问题还在、没人处理时保留。
    import time
    from cloakup import liepin_contact
    from cloakup.sourcing import CaseStore
    db=Database(tmp_path);store=CaseStore(tmp_path,db);s=AttentionStore(db)
    case=store.create('https://h.liepin.com/job/showlistpage','测试职位A');store.bind_job(case,{'title':'测试职位A','requirements':'职业要求'});cid=case['id']
    def held(**change):
        case=store.load(cid);case['platform_job']={'platform':'liepin','encrypt_id':'12345678','title':'测试职位A'};case['desired_greeting']='您好，方便聊聊吗'
        case['first_contact_hold']={'kind':'contact_setup','mismatch':'greeting','at':time.time(),**liepin_contact.hold_basis(case)}
        for key,value in change.items():
            if key=='job_id':case['platform_job']['encrypt_id']=value
            else:case[key]=value
        store.save(case)
    has=lambda:'first_contact_hold' in store.load(cid)
    held();assert liepin_contact.settle_setup_holds(store,{cid})==0 and has()
    held(desired_greeting='您好，想和您聊聊');assert liepin_contact.settle_setup_holds(store,{cid})==1 and not has()
    held(job_id='87654321');assert liepin_contact.settle_setup_holds(store,{cid})==1 and not has()
    held();assert liepin_contact.settle_setup_holds(store,set())==1 and not has()
    assert [a['details']['reason'] for a in store.audit_entries(cid) if a['kind']=='first_contact_hold_cleared']==['岗位的首聊话术或绑定职位已改动']*2+['岗位已不在运行中的任务里']
    # 管理员写说明关闭待办：记录去掉；同一岗位之后再次对不上是新的一条待办，不会被上次的关闭盖住。
    from cloakup.account_execution import AccountExecution
    AccountExecution(db).set_task('lp-task',[cid],'running',env='liepin:default')
    held();[todo]=[t for t in s.reconcile([],[store.load(cid)]) if t['kind']=='liepin_contact_setup'];assert todo['status']=='pending'
    s.update(todo['id'],{'status':'resolved','note':'已在猎聘改回原来的打招呼语'})
    assert has() and liepin_contact.settle_setup_holds(store,{cid})==1 and not has() and liepin_contact.settle_setup_holds(store,{cid})==0
    assert '已在猎聘改回原来的打招呼语' in store.audit_entries(cid)[-1]['details']['reason']
    assert [t['status'] for t in s.reconcile([],[store.load(cid)]) if t['kind']=='liepin_contact_setup']==['resolved']
    time.sleep(1.1);held()
    assert sorted(t['status'] for t in s.reconcile([],[store.load(cid)]) if t['kind']=='liepin_contact_setup')==['pending','resolved']


def test_daily_action_budget_todo_is_per_platform(tmp_path,monkeypatch,liepin_adapter):
    # 12-02 第 3b 批 Task 3 评审：执行器在猎聘当天页面操作用满时说“已生成待办”，但待办只看 BOSS 的预算、猎聘的出不来。
    # 改为每个登记的平台各看各的预算：猎聘的标【猎聘】、正文写猎聘、上限按它的级别；BOSS 的 key、标题、正文与原来一字不差。
    import hashlib
    import cloakup.account_execution as ae
    from types import SimpleNamespace as NS
    def ident(key):return hashlib.sha256(key.encode()).hexdigest()[:32]
    db=Database(tmp_path);s=AttentionStore(db);a=ae.AccountExecution(db)
    clock=[1_800_000_000.0]
    monkeypatch.setattr(ae,'time',NS(time=lambda:clock[0]))
    def todos():return [t for t in s.reconcile([],[]) if t['kind']=='action_budget' and t['status']=='pending']
    env=liepin_adapter.environment_id
    a.spend_action('click',now=clock[0],env=env)
    db.put('action_budget',env,{**db.get('action_budget',env),'day_used':250})   # 第 1 级：每天 250
    items=todos();day=a.action_budget(env=env)['day']
    assert [(t['title'],t['id'],t.get('platform')) for t in items]==[('【猎聘】今天的页面操作已达上限',ident('action_budget:day:liepin:'+day),'liepin')]
    assert '这个 猎聘 账号今天的页面操作' in items[0]['detail'] and 'BOSS' not in items[0]['detail'] and '每天 250 次' in items[0]['detail'] and items[0]['manual_close'] is False
    # 级别升到 2（每天 300）：250 次还没用满，待办自动关闭；BOSS 的预算不受猎聘级别影响。
    db.put('outreach_level','liepin',{'id':'liepin','level':2})
    assert todos()==[]
    a.spend_action('click',now=clock[0])
    db.put('action_budget',ae.BOSS_ENV,{**db.get('action_budget',ae.BOSS_ENV),'day_used':250});db.put('action_budget',env,{**db.get('action_budget',env),'day_used':300})
    items=sorted(todos(),key=lambda t:bool(t.get('platform')))
    assert [(t['title'],t['id'],t.get('platform')) for t in items]==[('今天的页面操作已达上限',ident('action_budget:day:'+day),None),('【猎聘】今天的页面操作已达上限',ident('action_budget:day:liepin:'+day),'liepin')]
    assert items[0]['detail'].startswith('这个 BOSS 账号今天的页面操作（点击、输入、打开或刷新页面、打开会话、滚动列表一段各算 1 次）已用满每天 250 次的上限。') and '每天 300 次' in items[1]['detail']
    clock[0]+=86400
    assert todos()==[]


def test_level_demotion_generates_a_todo_until_closed_or_promoted(tmp_path,liepin_adapter):
    # 12-02 第 3b 批 Task 7 修正轮 1（设计 6.3）：连续两天回执不明退一级要生成待办：说清发生了什么、系统做了什么、要人做什么；
    # 管理员写说明可关闭（关了不再弹出），级别下一次升级时自动关闭。BOSS 没有级别，不会有这类待办。
    from cloakup import outreach_level
    from cloakup.attention import AUTO_CLOSE_ONLY
    db=Database(tmp_path);s=AttentionStore(db)
    def todos():return [t for t in s.reconcile([],[]) if t['kind']=='outreach_level_demoted']
    assert todos()==[]
    db.put('outreach_level','liepin',{'id':'liepin','level':3});assert todos()==[]
    assert outreach_level.evaluate(db,'liepin','2026-12-03',{'sent':2,'unknown':2,'prev_unknown':3})['to']==2
    items=todos();assert len(items)==1
    t=items[0]
    assert t['status']=='pending' and t['title']=='【猎聘】首聊额度已下调' and t['platform']=='liepin' and t['manual_close'] is True and 'outreach_level_demoted' not in AUTO_CLOSE_ONLY
    for part in ('连续两天有多条招呼拿不到回执','每天首聊上限从 20 个调到 10 个','不重发这些招呼','在猎聘“我发起的”里核对这些会话是否真的发出','确认无碍后','关闭本待办','自动关闭'):assert part in t['detail'],part
    assert 'BOSS' not in t['detail']
    # 保持原级的日子：待办还在；管理员关闭后不再弹出。
    outreach_level.evaluate(db,'liepin','2026-12-04',{'sent':2,'unknown':2,'prev_unknown':0})
    assert [x['status'] for x in todos()]==['pending']
    s.update(t['id'],{'status':'resolved','note':'已在“我发起的”里核对，都发出了'})
    assert [x['status'] for x in todos()]==['resolved']
    # 再降一次是新的一条；升级后自动关闭。
    outreach_level.evaluate(db,'liepin','2026-12-05',{'sent':2,'unknown':2,'prev_unknown':2})
    items=[x for x in todos() if x['status']=='pending'];assert len(items)==1 and items[0]['id']!=t['id'] and '从 10 个调到 5 个' in items[0]['detail']
    assert outreach_level.evaluate(db,'liepin','2026-12-08',{'sent':2,'unknown':0,'prev_unknown':2})['reason']=='clean_day'
    assert [x['status'] for x in todos()]==['resolved','resolved']
    # 文档里的记录不合法时不出待办、不报错。
    for bad in ('x',{'day':'2026-12-09','from':9,'to':1},{'day':'','from':2,'to':1},{'day':'2026-12-09','from':'2','to':1},{'day':'2026-12-09','from':1,'to':2}):
        db.put('outreach_level','liepin',{'id':'liepin','level':1,'demoted':bad});assert [x for x in todos() if x['status']=='pending']==[],bad


def test_lowest_level_streak_keeps_one_todo_across_days_12_02_终审(tmp_path,liepin_adapter):
    # 12-02 终审 L1：第 1 级连续几天回执不明，每天的评定都记一次 demoted；以前待办按当天的日期开新的一条（旧的自动关、管理员的说明丢了）。
    # 现在同一段连续不明只保留一条待办（按平台和这一段的起始日），升级后才结束这一段；正文说清只有额度调高时自动关闭、锁定时只能写说明关闭。
    from cloakup import outreach_level
    db=Database(tmp_path);s=AttentionStore(db)
    def todos():return [t for t in s.reconcile([],[]) if t['kind']=='outreach_level_demoted']
    bad={'sent':2,'unknown':2,'prev_unknown':2}
    outreach_level.evaluate(db,'liepin','2026-12-03',bad);[first]=todos()
    outreach_level.evaluate(db,'liepin','2026-12-04',bad);outreach_level.evaluate(db,'liepin','2026-12-07',bad)
    assert [(t['id'],t['status']) for t in todos()]==[(first['id'],'pending')]
    assert db.get('outreach_level','liepin')['demoted']=={'day':'2026-12-07','from':1,'to':1,'since':'2026-12-03'}
    assert '锁定期间不会调高' in first['detail'] and '额度调高时，本待办也会自动关闭' not in first['detail']
    outreach_level.set_level(db,'liepin',None,True)
    [locked]=todos();assert '已锁定' in locked['detail'] and '写一句说明关闭' in locked['detail']
    # 中间隔了一个不是“连续两天不明”的评定：新的一段，新的一条。
    outreach_level.evaluate(db,'liepin','2026-12-08',{'sent':2,'unknown':0,'prev_unknown':2})  # 锁定：不升，demoted 留着
    outreach_level.evaluate(db,'liepin','2026-12-09',bad)
    assert db.get('outreach_level','liepin')['demoted']=={'day':'2026-12-09','from':1,'to':1} and sorted((t['since'],t['status']) for t in todos())==[('2026-12-03','resolved'),('2026-12-09','pending')]


def test_two_day_unknown_streak_at_the_lowest_level_generates_its_own_todo(tmp_path,liepin_adapter):
    # 12-02 第 3b 批 Task 7 修正轮 2（设计 6.3）：第 1 级连续两天回执不明，额度没法再降，但同样要人核对：待办标题和正文按“已是最低档”写。
    # 之后升级自动关闭；级别被别的途径改掉（这里文档里记录作废）也关闭。
    from cloakup import outreach_level
    db=Database(tmp_path);s=AttentionStore(db)
    def todos():return [t for t in s.reconcile([],[]) if t['kind']=='outreach_level_demoted']
    assert outreach_level.evaluate(db,'liepin','2026-12-03',{'sent':2,'unknown':2,'prev_unknown':2})=={'from':1,'to':1,'reason':'delivery_unknown_two_days'}
    items=todos();assert len(items)==1
    t=items[0]
    assert t['status']=='pending' and t['title']=='【猎聘】首聊回执连续两天不明' and t['platform']=='liepin' and t['manual_close'] is True
    for part in ('连续两天有多条招呼拿不到回执','额度已是最低档','每天上限保持 5 个','未再下调','不重发这些招呼','在猎聘“我发起的”里核对这些会话是否真的发出','确认无碍后','关闭本待办'):assert part in t['detail'],part
    assert '调到' not in t['detail'] and 'BOSS' not in t['detail']
    assert outreach_level.evaluate(db,'liepin','2026-12-04',{'sent':2,'unknown':0,'prev_unknown':2})['to']==2
    assert [x['status'] for x in todos()]==['resolved']
    # from == to 只在第 1 级成立；别的同级记录不合法，不出待办。
    db.put('outreach_level','liepin',{'id':'liepin','level':2,'demoted':{'day':'2026-12-09','from':2,'to':2}});assert [x for x in todos() if x['status']=='pending']==[]


def test_launcher_halted_todo_opens_and_closes(tmp_path):
    # 12-03 Windows 本机迁移 Task 3：启动器 1 小时内满 5 次停止自动重启，写 <--root>/launcher/halted.json；工作台重新运行后连续运行满 10 分钟启动器才删掉它。
    import json
    from datetime import datetime
    from cloakup.daily_report import report_timezone
    marker=tmp_path/'launcher'/'halted.json';marker.parent.mkdir();at=1764748800.0
    marker.write_text(json.dumps({'at':at,'restarts':5,'last_exit':1}))
    store=AttentionStore(Database(tmp_path),root=tmp_path)
    [todo]=[t for t in store.reconcile([],[]) if t['kind']=='launcher_halted']
    day=datetime.fromtimestamp(at,report_timezone()).date().isoformat()
    assert todo['status']=='pending' and not todo['manual_close']
    assert '1 小时内意外退出 5 次' in todo['detail'] and 'data/logs/error-'+day+'.jsonl' in todo['detail'] and 'cloakup-workbench' in todo['detail']
    marker.unlink()
    [closed]=[t for t in store.reconcile([],[]) if t['kind']=='launcher_halted']
    assert closed['status']=='resolved' and closed['auto_resolved']


def test_launcher_marker_ignored_without_root(tmp_path):
    marker=tmp_path/'launcher'/'halted.json';marker.parent.mkdir();marker.write_text('{"at":1,"restarts":5,"last_exit":1}')
    assert not [t for t in AttentionStore(Database(tmp_path)).reconcile([],[]) if t['kind']=='launcher_halted']


def test_workbench_gives_attention_its_root(tmp_path):
    # 启动器写在 --root 下的 launcher/halted.json，工作台的待办要从同一个目录读。
    from cloakup.workbench import Workbench
    m=Workbench(tmp_path)
    try:assert m.attention.root==tmp_path.resolve()
    finally:m.close()


def test_windows_todos_point_to_desk_windows_not_novnc(tmp_path,monkeypatch):
    # 12-09 Windows 专用机不提供 VNC 画面：待办改为指向专用机桌面上的浏览器窗口（BOSS 左侧、猎聘右侧），不出 noVNC 链接、不提 noVNC 剪贴板。
    import time
    from cloakup import attention,browser_view
    from cloakup.sourcing import CaseStore
    monkeypatch.setattr(browser_view,'viewer_available',lambda platform_name=None:False)
    db=Database(tmp_path);store=CaseStore(tmp_path,db);s=AttentionStore(db)
    case=store.create('https://h.liepin.com/job/showlistpage','测试职位A');store.bind_job(case,{'title':'测试职位A','requirements':'职业要求'});case=store.load(case['id'])
    person=store.add_candidate(case,'liepin-res:res0001','https://h.liepin.com/search/getConditionItem',{'geek_id':'res0001','display_name':'候选人 3','summary':'资料'})
    msg=store.draft(case,person['id'],'first_contact','您好，看到您的经历想聊聊')
    store._message(store.candidate(case,person['id']),msg['id']).update(status='admin_pending',admin_pending_at=time.time(),admin_task={'job_title':'测试职位A','greeting':'您好，看到您的经历想聊聊','detail_url':'https://h.liepin.com/resume/showresumedetail?res_id_encode=res0001'});store.save(case)
    [todo]=[t for t in s.reconcile([],[store.load(case['id'])]) if t['kind']=='liepin_first_contact']
    assert '专用机桌面上右侧的猎聘浏览器窗口' in todo['detail'] and 'vnc' not in todo['detail'].lower() and '剪贴板' not in todo['detail']
    assert '左侧的BOSS浏览器窗口' in attention.browser_control('boss') and attention.browser_view_url('boss')=='专用机桌面上左侧的BOSS浏览器窗口'


def test_browser_isolation_todo_opens_and_closes(tmp_path):
    # 12-09 Windows 去掉 VNC Task 2：猎聘的浏览器资料和 BOSS 的指纹种子相同（复制了资料目录），启动前拒绝并出待办；下一次校验通过后自动关闭。
    # Fix round 1（I1）：种子相同按平台对出一条，写出两个目录，只让删复制出来的那一个，不能两个都删；要人在任务页点继续。
    db=Database(tmp_path);store=AttentionStore(db)
    db.put('browser_isolation','liepin',{'id':'liepin','status':'conflict','conflicts':[{'other':'boss','why':'same_seed'}],'at':1.0})
    db.put('browser_isolation','boss',{'id':'boss','status':'conflict','conflicts':[{'other':'liepin','why':'same_seed'}],'at':1.5})
    [todo]=[t for t in store.reconcile([],[]) if t['kind']=='browser_isolation']
    assert todo['status']=='pending' and not todo['manual_close']
    d=todo['detail']
    assert '猎聘' in d and 'BOSS' in d and '资料目录' in d and '指纹种子相同' in d
    assert 'data\\profiles\\liepin' in d and 'data\\profiles\\boss' in d
    assert '只删掉其中复制出来的那一个' in d and '不要两个都删' in d and '删掉猎聘的资料目录' not in d and '删掉BOSS的资料目录' not in d
    assert '在任务页点“继续”' in d and '如有运行中的' in d
    db.put('browser_isolation','liepin',{'id':'liepin','status':'ok','at':2.0})
    assert [t['status'] for t in store.reconcile([],[]) if t['kind']=='browser_isolation']==['pending']
    db.put('browser_isolation','boss',{'id':'boss','status':'ok','at':2.0})
    [closed]=[t for t in store.reconcile([],[]) if t['kind']=='browser_isolation']
    assert closed['status']=='resolved' and closed['auto_resolved']


def test_browser_isolation_dir_and_unreadable_wording(tmp_path):
    db=Database(tmp_path);store=AttentionStore(db)
    db.put('browser_isolation','liepin',{'id':'liepin','status':'conflict','conflicts':[{'other':'boss','why':'nested_dir'}],'at':1.0})
    db.put('browser_isolation','boss',{'id':'boss','status':'conflict','conflicts':[{'other':None,'why':'unreadable','error':'PermissionError'}],'at':1.0})
    todos={t['detail'][:6]:t['detail'] for t in store.reconcile([],[]) if t['kind']=='browser_isolation'}
    nested=next(d for d in todos.values() if '互相包含' in d);unreadable=next(d for d in todos.values() if '读不了' in d)
    assert '不要删除其他平台正在用的 `data\\profiles\\boss`' in nested and '在任务页点“继续”' in nested and 'BOSS' in nested
    assert '先检查这个目录的权限' in unreadable and '最后才删掉这个目录' in unreadable and '在任务页点“继续”' in unreadable


def test_browser_isolation_run_gets_no_generic_failure_todo(tmp_path):
    # Fix round 1（I2）：执行器撞上隔离冲突只出浏览器资料待办，不再出“任务异常待处理”（猎聘还会被换字变成“猎聘…和猎聘”）。
    db=Database(tmp_path);store=AttentionStore(db)
    run={'id':'r'*32,'mode':'liepin_autopilot','account_runner':True,'status':'failed','restart_blocked':True,'created':1.0,'params':{},
         'error':'BrowserIsolationError: 启动猎聘浏览器前发现……','error_class':{'level':'page','code':'browser_isolation'}}
    login={'id':'l'*32,'mode':'login','status':'failed','created':2.0,'params':{'platform':'liepin'},'error':'BrowserIsolationError: 启动猎聘浏览器前发现……重新登录'}
    assert not [t for t in store.reconcile([run,login],[]) if t['kind']=='execution']


def test_liepin_browser_todo_carries_platform_for_the_browser_hint(tmp_path):
    # 12-09 终审 #3：浏览器待办要带上所属平台，页面据此给猎聘自己的浏览器窗口或链接；BOSS 的照旧不加字段。
    s=AttentionStore(Database(tmp_path))
    runs=[{'id':'l'*32,'mode':'login','params':{'platform':'liepin'},'status':'waiting','interaction':{'kind':'browser_capacity','prompt':'等待名额'}},
          {'id':'b'*32,'mode':'login','params':{},'status':'waiting','interaction':{'kind':'browser_capacity','prompt':'等待名额'}}]
    todos={t['run_id']:t for t in s.reconcile(runs,[]) if t['kind']=='capacity'}
    assert todos['l'*32]['platform']=='liepin' and todos['l'*32]['title'].startswith('【猎聘】')
    assert 'platform' not in todos['b'*32]


def test_new_chat_unreadable_two_days_todo_opens_and_closes_12_10(tmp_path):
    # 12-10 BOSS 现场改动 2：还没建档的新来信当天认不出只放下这一条；连续两个自然日都认不出才请管理员看一眼，接手成功后自动关闭。
    # 待办只写条数，不写会话标识和称呼。
    from cloakup import boss_chat
    from cloakup.autonomy import day_key
    import time
    db=Database(tmp_path);store=AttentionStore(db,root=tmp_path);today=day_key();yesterday=day_key(time.time()-86400)
    db.put(boss_chat.IMPORT_SKIP_KIND,'123-0',{'chat_id':'123-0','day':today,'job':'','tries':1,'streak':1})
    assert not [t for t in store.reconcile([],[]) if t['kind']=='new_chat_unreadable']
    db.put(boss_chat.IMPORT_SKIP_KIND,'123-0',{'chat_id':'123-0','day':today,'job':'','tries':1,'streak':2})
    db.put(boss_chat.IMPORT_SKIP_KIND,'456-0',{'chat_id':'456-0','day':yesterday,'job':'','tries':2,'streak':3})   # 今天没再看到的不算
    [todo]=[t for t in store.reconcile([],[]) if t['kind']=='new_chat_unreadable']
    assert todo['status']=='pending' and '1 条' in todo['detail'] and '123-0' not in todo['detail']+todo['title'] and '自动关闭' in todo['detail']
    db.delete(boss_chat.IMPORT_SKIP_KIND,'123-0')
    [closed]=[t for t in store.reconcile([],[]) if t['kind']=='new_chat_unreadable']
    assert closed['status']=='resolved' and closed['auto_resolved']


def test_reconcile_does_not_rewrite_unchanged_todos_12_11(tmp_path):
    # 12-11：对账每 10 秒一次，原先每次把全部在册待办（线上约 65 条）原样重写一遍，库里一直“有变化”。
    db=Database(tmp_path);s=AttentionStore(db)
    r={'id':'a'*32,'status':'waiting','interaction':{'kind':'browser_capacity','prompt':'等待名额'}}
    assert s.reconcile([r],[]);before=db.change_mark()
    assert s.reconcile([r],[]) and db.change_mark()==before


def test_handover_todos_open_and_close_with_state_12_12(tmp_path,liepin_adapter):
    # 12-12 账号交接：重新绑定（每岗位）、登录新账号、放弃的简历、交接没完成四种待办随交接记录与岗位状态出现和关闭。
    db=Database(tmp_path);s=AttentionStore(db)
    db.put('account_task','t1',{'id':'t1','environment_id':'liepin:default','status':'paused','case_ids':['c'*32]});db.put('account_task','t2',{'id':'t2','environment_id':'boss:default','status':'paused','case_ids':['b'*32]})
    lp={'id':'c'*32,'platform':'liepin','job':{'label':'测试职位A'},'needs_rebind':True,'candidates':{'x':{'id':'x','inbox':[],'outbox':[]},'p':{'id':'p','inbox':[],'outbox':[],'profile':{'display_name':'王某某'}}}}
    boss={'id':'b'*32,'platform':'boss','job':{'label':'测试职位B'},'needs_rebind':True,'candidates':{}}
    def put(rid,**kw):
        db.put('account_handover',rid,{'id':rid,'platform':'liepin','state':'waiting_login','abandoned_resumes':[],'error':None,**kw});db.put('account_handover_current','liepin',{'id':rid})
    def live(*cases):return [t for t in s.reconcile([],list(cases or (lp,boss))) if t['kind'].startswith('account_') and t['status']!='resolved']
    put('h1',abandoned_resumes=[['c'*32,'p']])
    todos=live()
    rebind={t['case_id']:t for t in todos if t['kind']=='account_rebind'}
    assert set(rebind)=={lp['id'],boss['id']} and not any(t['manual_close'] for t in rebind.values())
    assert '在岗位页重新选择猎聘职位' in rebind[lp['id']]['detail'] and '测试职位A' in rebind[lp['id']]['title'] and rebind[lp['id']]['title'].startswith('【猎聘】')
    assert '在岗位页点重新绑定' in rebind[boss['id']]['detail']
    [login]=[t for t in todos if t['kind']=='account_handover_login']
    assert login['platform']=='liepin' and not login['manual_close'] and login['title'].startswith('【猎聘】')
    for part in ('登录','读一次职位列表','重新绑定','验收','发布','恢复任务','不会自动恢复'):assert part in login['detail'],part
    [resumes]=[t for t in todos if t['kind']=='account_handover_resumes']
    assert resumes['manual_close'] and '测试职位A' in resumes['detail'] and '编号 2' in resumes['detail'] and '王某某' not in str(resumes)
    assert not [t for t in todos if t['kind']=='account_handover_failed']
    # 登录通过：登录待办关；重新绑定待办留到各岗位绑定为止。
    put('h1',state='done',abandoned_resumes=[['c'*32,'p']])
    assert sorted(t['kind'] for t in live())==['account_handover_resumes','account_rebind','account_rebind']
    lp.pop('needs_rebind')
    assert [t['case_id'] for t in live() if t['kind']=='account_rebind']==[boss['id']]
    # 写库中途出错（archived 带 error）：交接卡住待办，只随状态解除自动关闭（终审 M-6：手动关了就没人知道平台一直被挡着）。
    put('h2',state='archived',error='清理与标记中途出错（OSError: x），快照已保存，服务重启后会按快照接着完成。')
    [stuck]=[t for t in live() if t['kind']=='account_handover_stuck']
    assert not stuck['manual_close'] and '清理与标记中途出错' in stuck['detail'] and '需要' in stuck['detail']
    with pytest.raises(ValueError,match='自动解除'):s.update(stuck['id'],{'status':'resolved','note':'已看过'})
    assert not [t for t in live() if t['kind']=='account_handover_failed']
    assert not [t for t in live() if t['kind']=='account_handover_resumes']   # 指针换到新记录：上一次的简历待办关闭
    put('h3',state='aborted',error='等了 10 分钟，猎聘浏览器仍被运行占用，没有改动登录资料和数据；任务保持暂停。')
    [failed]=[t for t in live() if t['kind']=='account_handover_failed']
    assert failed['manual_close'] and '浏览器仍被运行占用' in failed['detail'] and '重新发起交接' in failed['detail']   # 中止的可写说明关闭
    assert not [t for t in live() if t['kind']=='account_handover_stuck']
    # 回滚改回了登录资料目录、恢复记录没完成（终审 I-4）：同样是卡住待办，回滚完成后自动关闭。
    put('h5',state='waiting_login',step='rollback_dirs',error='回滚恢复记录中途出错（RuntimeError: x）')
    [stuck]=[t for t in live() if t['kind']=='account_handover_stuck']
    assert not stuck['manual_close'] and '回滚' in stuck['title']+stuck['detail'] and not [t for t in live() if t['kind']=='account_handover_login']
    put('h5',state='rolled_back',step='rolled_back')
    assert not [t for t in live() if t['kind']=='account_handover_stuck']
    put('h4',state='preparing')
    assert not [t for t in live() if t['kind'] in ('account_handover_failed','account_handover_stuck')]


def test_candidate_todos_disappear_for_handed_over_people_12_12(tmp_path):
    # 12-12 账号交接：旧账号的发件（handed_over）和还没在新账号出现的旧候选人，不再生成回执不明、待回复、简历未能归档、会话打不开等待办；
    # 同一个人在新账号来信后，新发件照常有待办。
    import time
    def case(handed):
        now=time.time();mark={'account_handover':{'at':now-60,'id':'h1'}} if handed else {}
        old={'id':'old','status':'delivery_unknown','claimed_at':now-25*3600,**({'handed_over':True} if handed else {})}
        conv={'chat_id':'12-0'}
        one={'id':'one','status':'waiting_reply','inbox':[{'external_id':'q1','text':'社保怎么缴纳？'}],'outbox':[dict(old)],'profile':{'display_name':'候选人 1'},
             'resume_archives':{'platform-message:m1':{'status':'failed','error':'未取得唯一PDF原文件','at':1}},
             **({'handed_over_conversation':conv} if handed else {'conversation':conv}),**mark}
        return {'id':'c'*32,'job':{'label':'岗位'},'faq':[],'candidates':{'one':one},'deferred_chat_ids':['12-0'],'deferred_chat_since':{'12-0':now-25*3600},'missing_chat_ids':['12-0'],
                **({'account_handover':{'at':now-60,'id':'h1'}} if handed else {})}
    kinds=lambda c,root:sorted(t['kind'] for t in AttentionStore(Database(tmp_path/root)).reconcile([],[c]))
    assert kinds(case(False),'a')==['delivery_unconfirmed','isolated_chat','missing_chat','question','resume_archive']
    assert kinds(case(True),'b')==[]
    back=case(True);person=back['candidates']['one']
    person['conversation']={'chat_id':'new-1'};person['outbox'].append({'id':'new','status':'delivery_unknown','claimed_at':time.time()-25*3600})
    todos=[t for t in AttentionStore(Database(tmp_path/'c')).reconcile([],[back]) if t['kind']=='delivery_unconfirmed']
    assert [t['message_id'] for t in todos]==['new']


def test_old_questions_and_archive_failures_stay_closed_when_the_person_writes_in_again_12_12(tmp_path):
    # 12-12 账号交接：旧候选人在新账号来信（有了新会话）后，交接前的来信问题和简历归档失败不再出待办；交接后的新来信、新失败照常出。
    import time
    now=time.time();at=now-3600
    person={'id':'one','status':'replied','profile':{'display_name':'候选人 1'},'account_handover':{'at':at,'id':'h1'},'conversation':{'chat_id':'new-1'},
            'inbox':[{'external_id':'q-old','text':'社保怎么缴纳？','observed_at':at-60}],'outbox':[],
            'resume_archives':{'platform-message:old':{'status':'failed','error':'未取得唯一PDF原文件','at':at-60}}}
    case={'id':'c'*32,'job':{'label':'岗位'},'faq':[],'candidates':{'one':person},'account_handover':{'at':at,'id':'h1'}}
    s=AttentionStore(Database(tmp_path))
    def live():return sorted((t['kind'],t.get('reply_id') or t['id']) for t in s.reconcile([],[case]) if t['status']!='resolved' and t['kind'] in ('question','resume_archive'))
    assert live()==[]
    person['inbox'].append({'external_id':'q-new','text':'公积金怎么缴纳？','observed_at':now})
    person['resume_archives']['platform-message:new']={'status':'failed','error':'未取得唯一PDF原文件','at':now}
    kinds=live()
    assert ('question','q-new') in kinds and [k for k,_ in kinds].count('resume_archive')==1 and ('question','q-old') not in kinds


def test_consent_receipt_unknown_raises_todo_that_closes_when_receipt_or_contact_seen(tmp_path):
    # 12-13 日报：BOSS 同意交换微信后满 3 天没看到回执，系统不再打开会话；生成待办请管理员在 BOSS 窗口里看会话实际显示什么。
    import time
    from cloakup.attention import AUTO_CLOSE_ONLY
    s=AttentionStore(Database(tmp_path));now=time.time()
    person={'id':'p','status':'contacted','profile':{'display_name':'王某'},'inbox':[],'outbox':[],
            'platform_actions':[{'id':'a1','kind':'accept_wechat','status':'awaiting_verification','at':now-2*86400}]}
    case={'id':'c'*32,'platform':'boss','job':{'label':'岗位A'},'candidates':{'p':person}}
    assert not [t for t in s.reconcile([],[case]) if t['kind']=='contact_consent_unconfirmed']
    person['platform_actions'][0]['at']=now-3*86400-60
    [todo]=[t for t in s.reconcile([],[case]) if t['kind']=='contact_consent_unconfirmed']
    assert todo['status']=='pending' and todo['manual_close'] is True and 'contact_consent_unconfirmed' not in AUTO_CLOSE_ONLY
    assert todo['case_id']==case['id'] and todo['candidate_id']=='p' and todo['action_id']=='a1' and '王某' in todo['title']
    for word in ('发生了什么','已做','需要','微信','3 天','不会再点','BOSS'):assert word in todo['detail']
    person['platform_actions'][0]['status']='accepted'
    closed=next(t for t in s.reconcile([],[case]) if t['id']==todo['id'])
    assert closed['status']=='resolved' and closed['auto_resolved']
    # 读到实际联系方式（对应字段）同样自动关闭
    person['platform_actions'].append({'id':'a2','kind':'accept_phone','status':'claimed','at':now-4*86400,'receipt_unknown_at':now-86400})
    [phone]=[t for t in s.reconcile([],[case]) if t['kind']=='contact_consent_unconfirmed' and t['status']=='pending']
    assert '电话' in phone['detail']
    person['contact_records']=[{'kind':'phone'}]
    assert next(t for t in s.reconcile([],[case]) if t['id']==phone['id'])['status']=='resolved'


def test_running_task_without_a_valid_plan_raises_a_todo_until_it_has_one_issue75_12_22(tmp_path):
    from cloakup.task_planning import planning_signature
    db=Database(tmp_path);s=AttentionStore(db);case=_job_case('a','数据顾问')
    task={'id':'t','revision':1,'config':{'engine':'liepin_sourcing','name':'任务','case_ids':['a']}};db.put('task','t',task)
    member={'id':'t','case_ids':['a'],'status':'running'};db.put('account_task','t',member)
    todos=lambda:[t for t in s.reconcile([],[case]) if t['kind']=='plan_missing' and t['status']!='resolved']
    assert not todos()                                              # 执行器没碰到缺计划：不提醒
    db.put('plan_missing','t',{'id':'t','case_id':'a','at':1})
    [todo]=todos();assert todo['task_id']=='t' and '首聊' in todo['detail'] and '需要：' in todo['detail']
    with pytest.raises(ValueError):s.update(todo['id'],{'status':'resolved','note':'x'})
    db.put('account_task','t',{**member,'status':'paused'});assert not todos()
    db.put('account_task','t',member);assert todos()
    db.put('plan','p',{'id':'p','task_id':'t','origin':'validated_release','signature':planning_signature({**task,'planning_context':{'revision':0}},[case])})
    assert not todos()
    # 来信答复被同一原因挡下时也提醒（首聊额度已用完、不再开批的时候）。
    db.delete('plan','p');db.delete('plan_missing','t') if any(x['id']=='t' for x in db.list('plan_missing')) else None
    case['candidates']={'x':{'id':'x','decision_hold':{'reason':'缺少当前有效的 Harness 任务计划，请更新规划后继续','at':1}}}
    assert todos()


def test_blocked_outreach_todo_says_why_issue75_12_22(tmp_path):
    from cloakup.autonomy import day_key
    db=Database(tmp_path);s=AttentionStore(db);today=day_key()
    run={'id':'r1','status':'running','account_runner':True,'created':2,'outreach_deferrals':{today:{'a':3}},'outreach_deferral_reasons':{today:{'a':'城市没有选上，没有搜索'}}}
    [todo]=[t for t in s.reconcile([run],[_job_case('a','数据顾问')]) if t['kind']=='job_outreach_blocked']
    assert '城市没有选上，没有搜索' in todo['detail'] and '推荐牛人' not in todo['detail']
    run['outreach_deferral_reasons'][today]['a']='模型定搜索条件暂不可用'  # 12-24 issue #84：不是页面问题，让人去看模型网关
    [todo]=[t for t in s.reconcile([run],[_job_case('a','数据顾问')]) if t['kind']=='job_outreach_blocked']
    assert '最近一次：模型定搜索条件暂不可用' in todo['detail'] and '请查看模型网关是否可用' in todo['detail']
    run['outreach_deferral_reasons'][today]['a']='猎聘找人页上次留下的条件清不掉，未搜索'  # 12-25 issue #96：与城市选项无关，让人去点“清空”
    [todo]=[t for t in s.reconcile([run],[_job_case('a','数据顾问')]) if t['kind']=='job_outreach_blocked']
    assert '提示上次的条件清不掉的，请在找人页点“清空”' in todo['detail']


def test_question_todo_says_the_note_is_not_an_answer_12_23():
    # 12-23 现场：管理员把答案写进了“处理说明”，待办关了，答案没进岗位常见问题，候选人一直没收到回答。
    # 问题类待办：回答表单默认展开，处理说明写明只作内部记录、不会回复候选人，占位文字不再叫人“填写已确认的信息”。
    from pathlib import Path
    js=(Path(__file__).parents[1]/'cloakup'/'web'/'platform.js').read_text()
    assert '<details class="advanced" open><summary>回答并加入岗位常见问题</summary>' in js
    assert "t.kind==='question'?'处理说明（只作内部记录，不会回复候选人）':'处理说明'" in js
    assert "t.kind==='question'?'例如：已由顾问在平台上回复。要让系统回复，请填上面的“回答并加入岗位常见问题”'" in js


def test_search_options_errand_todos_say_what_to_do_and_close_after_a_later_read_12_23(tmp_path,monkeypatch):
    # 12-23 复审：读取猎聘选项失败、排队超时的待办原来写成“岗位读取或绑定”，让管理员去岗位导入页重试（解除不了）。
    import time
    from cloakup import browser_errands
    from cloakup.attention import AttentionStore
    from cloakup.storage import Database
    monkeypatch.setattr(browser_errands,'window_open_db',lambda db,now=None,platform='boss':True)
    db=Database(tmp_path);s=AttentionStore(db);base={'kind':'search_options','platform':'liepin','actor':'admin','at':time.time()-3600}
    db.put(browser_errands.KIND,'e'*32,{**base,'id':'e'*32,'status':'pending'})
    [stuck]=[t for t in s.reconcile([],[]) if t['kind']=='browser_errand_stuck']
    assert '猎聘搜索条件选项读取等待超时' in stuck['title'] and '岗位读取或绑定' not in stuck['title'] and '继续处理' in stuck['detail'] and '岗位导入页' not in stuck['detail']
    db.put(browser_errands.KIND,'e'*32,{**base,'id':'e'*32,'status':'failed','error':'示例原因'})
    [todo]=[t for t in s.reconcile([],[]) if t['kind']=='browser_errand']
    assert '猎聘搜索条件选项读取未完成' in todo['title'] and '示例原因' in todo['detail'] and '读取猎聘选项' in todo['detail'] and '现有的条件' in todo['detail'] and '岗位导入页' not in todo['detail']
    db.put(browser_errands.KIND,'f'*32,{**base,'id':'f'*32,'status':'done','at':time.time()})
    assert [t['status'] for t in s.reconcile([],[]) if t['kind'] in ('browser_errand','browser_errand_stuck')]==['resolved','resolved']


def test_running_job_without_saved_facts_raises_a_todo_until_saved_12_27(tmp_path):
    # 12-27 猎聘现场：两个岗位三天没有脱敏岗位事实，首聊一直发不出去，管理员没有任何提醒。
    from cloakup.attention import AUTO_CLOSE_ONLY
    db=Database(tmp_path);s=AttentionStore(db);a,b=_job_case('a','岗位甲'),_job_case('b','岗位乙')
    a.update(anonymous_job=None,config_revision=7);b.update(anonymous_job={'role':'顾问','requirements':['沟通能力好']})
    db.put('task','t',{'id':'t','revision':1,'config':{'engine':'liepin_sourcing','name':'任务','case_ids':['a','b']}})
    member={'id':'t','case_ids':['a','b'],'status':'running'};db.put('account_task','t',member)
    todos=lambda:[t for t in s.reconcile([],[a,b]) if t['kind']=='job_facts_missing' and t['status']!='resolved']
    [todo]=todos();assert todo['case_id']=='a' and todo['task_id']=='t' and '岗位甲' in todo['detail'] and 'job_facts_missing' in AUTO_CLOSE_ONLY
    for word in ('发生了什么','已做','需要','首聊','回复'):assert word in todo['detail']
    db.put('account_task','t',{**member,'status':'paused'});assert not todos()
    db.put('account_task','t',member);assert todos()
    a.update(anonymous_job={'role':'顾问','requirements':['本科及以上学历']},confirmed_facts=[])  # 存过，但没有一条已确认
    [todo]=todos();assert '已确认' in todo['detail'] and '从未保存，' not in todo['detail']
    a['anonymous_job']={'role':'顾问','requirements':['沟通能力好']};a.pop('confirmed_facts');assert not todos()
    a['anonymous_job']['requirements']=['  ']
    [missing]=todos()
    assert missing['case_id']=='a'
    a['anonymous_job']['requirements']=['沟通能力好']
    assert not todos()
