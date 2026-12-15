"""Exercise the real inbox pass; recovery must verify its actual failed target."""
import hashlib
import json
import time
from types import SimpleNamespace as NS

import pytest

from cloakup import autopilot as ap, boss_chat, decision_runtime, resume_archive
from cloakup.sourcing import CaseStore


@pytest.fixture
def inbox(tmp_path,monkeypatch):
    store=CaseStore(tmp_path)
    case=store.create('https://www.zhipin.com/web/chat/job/edit?encryptId=test-job')
    store.bind_job(case,{'title':'测试岗位','requirements':'招聘经历'})
    rows=[];selected=[];decisions=[]
    def add(chat_id):
        candidate=store.add_candidate(case,'candidate:'+chat_id,'https://www.zhipin.com/web/chat/recommend',{'summary':'招聘经历'})
        candidate['conversation']={'chat_id':chat_id,'receiver':'测试候选人'+chat_id,'job_title':'测试岗位'}
        rows.append({'chat_id':chat_id,'text':'测试岗位','unread':False})
        store.save(case)
        return candidate
    async def menu(session):return rows.copy()
    async def open_chat(session,**binding):
        selected.append(binding['chat_id'])
        return {'valid':True,'chat_id':binding['chat_id'],'fingerprint':'verified:'+binding['chat_id'],
                'coverage':'当前加载','messages':[]}
    async def checkpoint(job):pass
    async def capture(*args):pass
    async def decide(manager,job,session,cid,pid,snapshot):decisions.append(pid)
    monkeypatch.setattr(boss_chat,'open_menu',menu)
    monkeypatch.setattr(boss_chat,'open_conversation',open_chat)
    monkeypatch.setattr(resume_archive,'capture',capture)
    monkeypatch.setattr(decision_runtime,'run_conversation',decide)
    manager=NS(cases=store,checkpoint=checkpoint,event=lambda *args:None)
    job={'id':'run','params':{'read_only':True}}
    return NS(store=store,case=case,add=add,rows=rows,selected=selected,decisions=decisions,manager=manager,job=job)


def incident(data,chat_id):
    data.job['selection_recovery']={data.case['id']:{'status':'retrying','attempts':1,'failures':[chat_id]}}


async def test_one_missing_row_does_not_block_replies_to_later_chats(inbox,monkeypatch):
    inbox.add('12-0');inbox.add('13-0')
    async def open_chat(session,**binding):
        inbox.selected.append(binding['chat_id'])
        if binding['chat_id']=='12-0':
            raise boss_chat.ChatSelectionUnavailable('当前列表没有唯一目标会话，未发送',stage='locate',reason='target_row_missing')
        return {'valid':True,'chat_id':binding['chat_id'],'fingerprint':'verified:'+binding['chat_id'],
                'coverage':'当前加载','messages':[]}
    monkeypatch.setattr(boss_chat,'open_conversation',open_chat)
    with pytest.raises(boss_chat.ChatSelectionUnavailable) as caught:
        await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert set(inbox.selected)=={'12-0','13-0'}
    assert caught.value.chat_id=='12-0' and caught.value.diagnostics['reason']=='target_row_missing'


async def test_first_selection_failure_ends_pass_without_scanning_remaining_25(inbox,monkeypatch):
    for i in range(1,27):inbox.add(f'{i}-0')
    async def fail(session,**binding):
        inbox.selected.append(binding['chat_id'])
        raise boss_chat.ChatSelectionUnavailable('会话选择超时',stage='click',reason='timeout',exception_type='TimeoutError')
    monkeypatch.setattr(boss_chat,'open_conversation',fail)
    with pytest.raises(boss_chat.ChatSelectionUnavailable) as caught:
        await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert inbox.selected==['1-0'] and caught.value.chat_id=='1-0'
    assert not inbox.decisions


async def test_failed_target_precedes_other_rows_and_bypasses_both_idle_caches(inbox):
    ordinary=inbox.add('12-0');failed=inbox.add('13-0')
    now=time.time()
    for person in (ordinary,failed):
        person.update(last_sync_at=now,decision_wait_until=now+9999,
            decision_wait_revision=inbox.case.get('config_revision',0),
            list_preview_hash=hashlib.sha256(json.dumps(['测试岗位',False],ensure_ascii=False).encode()).hexdigest())
    inbox.store.save(inbox.case)
    incident(inbox,'13-0');inbox.job['params']['read_only']=False
    count=await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert inbox.selected==['13-0'] and count==1
    assert inbox.decisions==[failed['id']]


async def test_original_failure_absent_from_list_cannot_pass_recovery(inbox,monkeypatch):
    inbox.add('12-0');inbox.add('13-0')
    inbox.rows[:]=[row for row in inbox.rows if row['chat_id']=='12-0']
    incident(inbox,'13-0')
    async def include(session,rows,chat_ids):
        assert '13-0' in chat_ids
        return rows
    monkeypatch.setattr(boss_chat,'include_chat_rows',include)
    with pytest.raises(boss_chat.ChatSelectionUnavailable) as caught:
        await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert inbox.selected==['12-0']
    assert caught.value.chat_id=='13-0' and caught.value.diagnostics['reason']=='target_missing'
    assert inbox.job['selection_recovery'][inbox.case['id']]['status']=='retrying'


async def test_read_only_success_returns_verified_count_and_syncs_history(inbox):
    first=inbox.add('12-0');second=inbox.add('13-0')
    inbox.rows.append({'chat_id':'99-0','text':'另一个岗位','unread':False})
    incident(inbox,'13-0')
    count=await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert inbox.selected==['13-0','12-0'] and count==2
    people=inbox.store.load(inbox.case['id'])['candidates']
    assert people[first['id']]['conversation_fingerprint']=='verified:12-0'
    assert people[second['id']]['conversation_fingerprint']=='verified:13-0'
    assert not inbox.decisions


async def test_unchanged_read_only_baseline_is_not_reopened(inbox):
    inbox.add('12-0')
    inbox.add('13-0')
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert inbox.selected==['12-0','13-0']
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert inbox.selected==['12-0','13-0']
    inbox.rows[1]['unread']=True
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert inbox.selected==['12-0','13-0','13-0']

    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert inbox.selected==['12-0','13-0','13-0']
    inbox.rows[1]['text']='测试岗位 新回复'
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert inbox.selected==['12-0','13-0','13-0','13-0']


async def test_include_chat_rows_scrolls_until_the_offer_is_visible(monkeypatch):
    seen=[]
    async def evaluate(session,script):
        seen.append('scroll' if 'scrollTop' in script else 'rows')
        if 'scrollTop' in script:return {'moved':True,'end':False}
        return [{'chat_id':'12-0','text':'对方想发送附件简历给您','unread':True}] if seen.count('rows')==1 else []
    monkeypatch.setattr(boss_chat,'evaluate',evaluate)
    rows=await boss_chat.include_chat_rows(NS(),[{'chat_id':'9-0','text':'其他','unread':False}],['12-0'])
    assert [row['chat_id'] for row in rows]==['9-0','12-0']
    assert seen[0]=='scroll'


async def test_platform_control_resume_card_in_history_is_still_first(inbox,monkeypatch):
    waiting=inbox.add('12-0')
    offer=inbox.add('13-0')
    now=time.time()
    for person,row in ((waiting,inbox.rows[0]),(offer,inbox.rows[1])):
        digest=hashlib.sha256(json.dumps([row['text'],False],ensure_ascii=False).encode()).hexdigest()
        person.update(list_preview_hash=digest,last_sync_at=now)
    offer['history']=[{'direction':'in','platform_control':True,'external_id':'card',
                       'text':'对方想发送附件简历给您，您是否同意\n\n拒绝\n同意'}]
    inbox.rows[0]['unread']=True
    inbox.store.save(inbox.case)
    seen=[]
    async def include(session,rows,chat_ids):
        seen.append(chat_ids);return rows
    monkeypatch.setattr(boss_chat,'include_chat_rows',include)
    inbox.job['params']['read_only']=False
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert seen==[['13-0']]
    assert inbox.selected[0]=='13-0'
    assert inbox.decisions[0]==offer['id']


async def test_resume_offer_opens_before_other_unread(inbox):
    inbox.add('12-0')
    offer=inbox.add('13-0')
    inbox.rows[0]['unread']=True
    offer['inbox']=[{'external_id':'card','direction':'in','text':'对方想发送附件简历给您，您是否同意\n拒绝\n同意'}]
    inbox.store.save(inbox.case)
    inbox.job['params']['read_only']=False
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert inbox.selected[0]=='13-0'
    assert inbox.decisions[0]==offer['id']


async def test_offscreen_recovery_target_is_scrolled_in_before_other_rows(inbox,monkeypatch):
    inbox.add('12-0')
    inbox.add('13-0')
    inbox.rows[:]=[row for row in inbox.rows if row['chat_id']=='13-0']
    incident(inbox,'12-0')
    seen=[]
    async def include(session,rows,chat_ids):
        seen.append(chat_ids)
        return [{'chat_id':'12-0','text':'测试岗位','unread':False}]+rows
    monkeypatch.setattr(boss_chat,'include_chat_rows',include)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert seen==[['12-0']]
    assert inbox.selected[0]=='12-0'


async def test_offscreen_resume_offer_is_included_before_other_rows(inbox,monkeypatch):
    offer=inbox.add('12-0')
    inbox.add('13-0')
    offer['inbox']=[{'external_id':'card','direction':'in','text':'对方想发送加密附件简历给您，您是否同意'}]
    inbox.rows[:]=[row for row in inbox.rows if row['chat_id']=='13-0']
    inbox.store.save(inbox.case)
    async def include(session,rows,chat_ids):
        assert chat_ids==['12-0']
        return [{'chat_id':'12-0','text':'对方想发送加密附件简历给您','unread':True}]+rows
    monkeypatch.setattr(boss_chat,'include_chat_rows',include)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert inbox.selected[0]=='12-0'
    assert 'inbound_resume_cases' not in inbox.job or inbox.case['id'] not in inbox.job.get('inbound_resume_cases',[])


async def test_resume_offer_missing_from_list_defers_case(inbox,monkeypatch):
    offer=inbox.add('12-0')
    inbox.add('13-0')
    offer['inbox']=[{'external_id':'card','direction':'in','text':'对方想发送附件简历给您，您是否同意'}]
    inbox.rows[:]=[row for row in inbox.rows if row['chat_id']=='13-0']
    inbox.store.save(inbox.case)
    async def include(session,rows,chat_ids):return rows
    monkeypatch.setattr(boss_chat,'include_chat_rows',include)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert '12-0' not in inbox.selected
    assert inbox.job['inbound_resume_cases']==[inbox.case['id']]


async def test_recovery_read_only_accepts_resume_offer_without_other_replies(inbox,monkeypatch):
    person=inbox.add('12-0')
    person['inbox']=[{'external_id':'card','direction':'in','text':'对方想发送附件简历给您，您是否同意 拒绝 同意'}]
    inbox.store.save(inbox.case)
    accepted=[]
    async def accept(manager,job,session,case,candidate,snapshot):accepted.append(candidate['id'])
    async def reread(session,**binding):
        return {'valid':True,'chat_id':binding['chat_id'],'fingerprint':'reread','coverage':'当前加载','messages':[]}
    monkeypatch.setattr('cloakup.boss_resume.accept_resume_request',accept)
    monkeypatch.setattr(boss_chat,'read_conversation',reread)
    inbox.job['params'].update(read_only=True,inbound_resume_accept=True)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert accepted==[person['id']] and not inbox.decisions


async def test_plain_read_only_does_not_click_resume_accept(inbox,monkeypatch):
    person=inbox.add('12-0')
    person['inbox']=[{'external_id':'card','direction':'in','text':'对方想发送附件简历给您，您是否同意'}]
    inbox.store.save(inbox.case)
    async def accept(*args):raise AssertionError('只读通过不应点击同意')
    monkeypatch.setattr('cloakup.boss_resume.accept_resume_request',accept)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert inbox.selected==['12-0'] and not inbox.decisions


async def test_encrypted_resume_offer_revisits_synced_chat_even_after_outbound_request(inbox):
    from cloakup.boss_resume import is_permission_text
    person=inbox.add('12-0')
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    case=inbox.store.load(inbox.case['id'])
    person=inbox.store.candidate(case,person['id'])
    text='对方想发送加密附件简历给您，您是否同意'
    assert is_permission_text(text)
    person['inbox'].append({'external_id':'permission','text':text})
    person['platform_actions']=[{'kind':'ask_resume','status':'awaiting_verification'}]
    inbox.store.save(case)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),case)
    assert inbox.selected==['12-0','12-0']


async def test_platform_identity_is_written_back_to_the_same_chat(inbox,monkeypatch):
    person=inbox.add('12-0')
    async def open_chat(session,**binding):
        inbox.selected.append(binding['chat_id'])
        return {'valid':True,'chat_id':binding['chat_id'],'receiver':'平台姓名','job_title':'平台岗位',
                'fingerprint':'verified:'+binding['chat_id'],'coverage':'当前加载','messages':[]}
    monkeypatch.setattr(boss_chat,'open_conversation',open_chat)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    saved=inbox.store.candidate(inbox.store.load(inbox.case['id']),person['id'])
    assert saved['conversation']['receiver']=='平台姓名'
    assert saved['conversation']['job_title']=='平台岗位'
    assert saved['profile']['platform_label']=='平台姓名'


def test_platform_identity_from_another_chat_is_not_written(inbox):
    person=inbox.add('12-0')
    case=inbox.store.load(inbox.case['id'])
    current=inbox.store.candidate(case,person['id'])
    updated=ap.adopt_platform_identity(inbox.store,case,current,{'valid':True,'chat_id':'99-0','receiver':'另一个人','job_title':'岗位'})
    assert updated['conversation']['receiver']=='测试候选人12-0'
    assert updated['conversation']['chat_id']=='12-0'


@pytest.mark.parametrize('due',[True,False])
async def test_due_deferred_chat_is_scrolled_in_for_recheck(inbox,monkeypatch,due):
    """隔离会话被虚拟列表滚出可视区时，到复核时间也要滚出来，否则永远等不到复核、岗位一直暂缓开聊。"""
    inbox.add('12-0')
    inbox.add('13-0')
    inbox.rows[:]=[row for row in inbox.rows if row['chat_id']=='13-0']
    case=inbox.store.load(inbox.case['id'])
    case['deferred_chat_ids']=['12-0'];case['deferred_chat_check_at']=time.time()+(-1 if due else 600)
    inbox.store.save(case)
    seen=[]
    async def include(session,rows,chat_ids):
        seen.append(list(chat_ids));return rows
    monkeypatch.setattr(boss_chat,'include_chat_rows',include)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert seen==[['12-0'] if due else []]


async def test_due_deferred_chat_not_found_after_scrolling_backs_off_12_14(inbox,monkeypatch):
    """12-14 猎聘现场：一条放下的会话到了复查时间，沉到列表 20 屏以外，上午 6 轮收件每轮滚 20 屏都没找到；
    找不到时不记失败、不排下次时间，于是每轮重来（120 次页面操作，每小时上限用完两次）。找不到也算一次重查失败并退避。"""
    inbox.add('12-0')
    inbox.add('13-0')
    inbox.rows[:]=[row for row in inbox.rows if row['chat_id']=='13-0']
    case=inbox.store.load(inbox.case['id'])
    case['deferred_chat_ids']=['12-0'];case['deferred_chat_next_at']={'12-0':time.time()-1}
    inbox.store.save(case)
    seen=[];logged=[]
    async def include(session,rows,chat_ids):
        seen.append(list(chat_ids));return rows
    monkeypatch.setattr(boss_chat,'include_chat_rows',include)
    import cloakup.logbook as lb
    monkeypatch.setattr(lb,'log',lambda category,**fields:logged.append(fields))
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert case['deferred_chat_ids']==['12-0'] and case['deferred_chat_failures']['12-0']==1
    assert case['deferred_chat_next_at']['12-0']>time.time()+60
    assert any(f.get('type')=='deferred_chat_check' and f.get('result')=='failed' and f.get('reason')=='not_in_list' and f.get('failures')==1 for f in logged)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert seen==[['12-0'],[]] and inbox.store.load(inbox.case['id'])['deferred_chat_failures']['12-0']==1


async def test_due_deferred_chat_found_in_list_is_not_counted_as_missing_12_14(inbox,monkeypatch):
    logged=_deferred(inbox,monkeypatch)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert not any(f.get('reason')=='not_in_list' for f in logged)


def _deferred(inbox,monkeypatch,guard=None):
    inbox.add('12-0')
    case=inbox.store.load(inbox.case['id'])
    case['deferred_chat_ids']=['12-0'];case['deferred_chat_check_at']=time.time()-1
    inbox.store.save(case)
    async def read_guard(page,js):return guard or {'editor_count':0,'has_draft':False,'login':False,'challenge':False,'chat_rows':1}
    monkeypatch.setattr(boss_chat,'_selection_page',lambda session:object())
    monkeypatch.setattr(boss_chat,'_bound_read',read_guard)
    logged=[]
    import cloakup.logbook as lb
    monkeypatch.setattr(lb,'log',lambda category,**fields:logged.append(fields))
    return logged


async def test_deferred_chat_is_rechecked_when_no_conversation_is_open(inbox,monkeypatch):
    """11-24：5 条隔离会话自 11-21 起没复核成功过。沟通页没打开会话时没有编辑框，复核被直接跳过。"""
    logged=_deferred(inbox,monkeypatch)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert inbox.selected==['12-0'] and case['deferred_chat_ids']==[]
    assert any(f.get('type')=='deferred_chat_check' and f.get('result')=='verified' for f in logged)


@pytest.mark.parametrize('flag',['has_draft','login','challenge'])
async def test_deferred_recheck_still_stops_on_page_level_problems(inbox,monkeypatch,flag):
    logged=_deferred(inbox,monkeypatch,{'editor_count':1,'has_draft':False,'login':False,'challenge':False,flag:True})
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert inbox.selected==[] and inbox.store.load(inbox.case['id'])['deferred_chat_ids']==['12-0']
    assert any(f.get('type')=='deferred_chat_check' and f.get('result')=='skipped' and f.get('reason')==flag for f in logged)


async def test_failed_deferred_recheck_is_counted_and_logged(inbox,monkeypatch):
    logged=_deferred(inbox,monkeypatch)
    async def open_chat(session,**binding):
        inbox.selected.append(binding['chat_id'])
        raise boss_chat.ChatSelectionUnavailable('没有唯一目标会话',stage='locate',reason='target_row_missing')
    monkeypatch.setattr(boss_chat,'open_conversation',open_chat)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert case['deferred_chat_ids']==['12-0'] and case['deferred_chat_failures']['12-0']==1
    assert any(f.get('type')=='deferred_chat_check' and f.get('result')=='failed' and f.get('reason')=='target_row_missing' for f in logged)


async def test_chat_missing_at_the_bottom_three_times_stops_being_searched(inbox,monkeypatch):
    logged=_deferred(inbox,monkeypatch)
    async def open_chat(session,**binding):
        exc=boss_chat.ChatSelectionUnavailable('没有唯一目标会话',stage='locate',reason='target_row_missing')
        exc.diagnostics['list_end']=True
        raise exc
    monkeypatch.setattr(boss_chat,'open_conversation',open_chat)
    for _ in range(ap.MISSING_AFTER):
        case=inbox.store.load(inbox.case['id']);case['deferred_chat_check_at']=0;case['deferred_chat_next_at']={};inbox.store.save(case)
        await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert case['deferred_chat_ids']==[] and case['missing_chat_ids']==['12-0']
    assert any(f.get('result')=='missing' for f in logged)
    # 会话重新出现在列表里：恢复正常处理。
    async def opened(session,**binding):
        return {'valid':True,'chat_id':binding['chat_id'],'fingerprint':'v','coverage':'当前加载','messages':[]}
    monkeypatch.setattr(boss_chat,'open_conversation',opened)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert inbox.store.load(inbox.case['id'])['missing_chat_ids']==[]


async def test_not_reaching_the_bottom_keeps_retrying(inbox,monkeypatch):
    _deferred(inbox,monkeypatch)
    async def open_chat(session,**binding):
        raise boss_chat.ChatSelectionUnavailable('没有唯一目标会话',stage='locate',reason='target_row_missing')
    monkeypatch.setattr(boss_chat,'open_conversation',open_chat)
    for _ in range(ap.MISSING_AFTER+1):
        case=inbox.store.load(inbox.case['id']);case['deferred_chat_check_at']=0;case['deferred_chat_next_at']={};inbox.store.save(case)
        await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert case['deferred_chat_ids']==['12-0'] and not case.get('missing_chat_ids')


def _withdrawn(inbox,monkeypatch,withdrawn=True):
    # 11-27 旧 QE 岗位撤下后，约 7 条旧会话认不出，放下后每约 15 分钟复核一次、次次失败。
    logged=_deferred(inbox,monkeypatch)
    monkeypatch.setattr(ap,'withdrawn_case',lambda manager,case_id:withdrawn)
    checks=[]
    async def open_chat(session,**binding):
        checks.append(binding['chat_id'])
        raise boss_chat.ChatSelectionUnavailable('详情头部未匹配目标岗位',stage='verify_identity',reason='header_job_unverified')
    monkeypatch.setattr(boss_chat,'open_conversation',open_chat)
    return logged,checks


async def test_withdrawn_deferred_chat_not_rechecked_on_timer(inbox,monkeypatch):
    logged,checks=_withdrawn(inbox,monkeypatch)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert checks==[] and case['deferred_chat_preview']['12-0']
    case['deferred_chat_check_at']=0;inbox.store.save(case)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert checks==[]


async def test_withdrawn_deferred_chat_rechecked_once_on_new_message(inbox,monkeypatch):
    logged,checks=_withdrawn(inbox,monkeypatch)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    inbox.rows[0]['text']='测试岗位 您好，还在招吗';inbox.rows[0]['unread']=True
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert checks==['12-0'] and case['withdrawn_unreadable']['12-0']['receiver']
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert checks==['12-0']


async def test_withdrawn_unreadable_cleared_when_recheck_passes(inbox,monkeypatch):
    logged,checks=_withdrawn(inbox,monkeypatch)
    case=inbox.store.load(inbox.case['id']);case['withdrawn_unreadable']={'12-0':{'at':1,'receiver':'甲'}};case['deferred_chat_preview']={'12-0':'old'};inbox.store.save(case)
    async def opened(session,**binding):
        return {'valid':True,'chat_id':binding['chat_id'],'fingerprint':'v','coverage':'当前加载','messages':[]}
    monkeypatch.setattr(boss_chat,'open_conversation',opened)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert case['deferred_chat_ids']==[] and not case.get('withdrawn_unreadable')


async def test_active_job_deferred_chat_still_rechecked_on_timer(inbox,monkeypatch):
    logged,checks=_withdrawn(inbox,monkeypatch,withdrawn=False)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert checks==['12-0']


async def test_withdrawn_recheck_skipped_by_page_problem_is_retried(inbox,monkeypatch):
    logged,checks=_withdrawn(inbox,monkeypatch)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    inbox.rows[0]['text']='测试岗位 您好';inbox.rows[0]['unread']=True
    async def blocked(page,js):return {'editor_count':1,'has_draft':True,'login':False,'challenge':False,'chat_rows':1}
    monkeypatch.setattr(boss_chat,'_bound_read',blocked)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert checks==[] and not case.get('withdrawn_unreadable')
    async def clear(page,js):return {'editor_count':0,'has_draft':False,'login':False,'challenge':False,'chat_rows':1}
    monkeypatch.setattr(boss_chat,'_bound_read',clear)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert checks==['12-0']


async def test_withdrawn_recheck_ignores_unread_toggle_and_own_replies(inbox,monkeypatch):
    # 评审：打开会话会清掉未读、管理员手动回复也会改摘要，都不能再生成一条待办。
    logged,checks=_withdrawn(inbox,monkeypatch)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    inbox.rows[0]['text']='测试岗位 您好，还在招吗';inbox.rows[0]['unread']=True
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    first=inbox.store.load(inbox.case['id'])['withdrawn_unreadable']['12-0']['at']
    inbox.rows[0]['unread']=False
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    inbox.rows[0]['text']='测试岗位 [送达] 您好，岗位还在招'
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert checks==['12-0'] and case['withdrawn_unreadable']['12-0']['at']==first


async def test_withdrawn_chat_unread_before_deploy_is_rechecked_on_first_sight(inbox,monkeypatch):
    # 评审：上线前就在等回复的旧会话，第一次看到且有未读时直接复核一次。
    logged,checks=_withdrawn(inbox,monkeypatch)
    inbox.rows[0]['unread']=True
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert checks==['12-0'] and inbox.store.load(inbox.case['id'])['withdrawn_unreadable']['12-0']


async def test_deferred_row_name_and_job_are_kept_for_the_todo(inbox):
    # 11-28 旧 QE 岗：8 条“会话一天多都没能打开”待办只写“一位候选人”，管理员在 BOSS 上找不到是谁。
    # 放下的会话照旧不打开，但记下列表行上看到的名字和沟通职位，供待办写明。
    inbox.add('12-0')
    case=inbox.store.load(inbox.case['id'])
    case['deferred_chat_ids']=['77-0'];case['deferred_chat_check_at']=time.time()+3600;inbox.store.save(case)
    inbox.rows.append({'chat_id':'77-0','text':'你好','unread':True,'receiver':'王某某','job_title':'旧岗位名'})
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert '77-0' not in inbox.selected
    assert case['deferred_chat_seen']['77-0']=={'receiver':'王某某','job_title':'旧岗位名'}


async def test_deferred_chat_claimed_by_another_job_is_released(inbox):
    # 11-28 旧 QE 岗：11 条放下的会话 BOSS 显示「qe工程师」，新岗位早已核实接手，旧岗位却一直挂着并生成 10 条重复待办。
    # 同一账号任务里另一岗位已按自己的岗位名核实绑定这条会话时，只在本机移除，不打开、不发消息。
    other=inbox.store.create('https://www.zhipin.com/web/chat/job/edit?encryptId=other-job')
    inbox.store.bind_job(other,{'title':'新岗位','requirements':'招聘经历'})
    taken=inbox.store.add_candidate(other,'candidate:77-0','https://www.zhipin.com/web/chat/recommend',{'summary':'x'})
    taken['conversation']={'chat_id':'77-0','receiver':'王某某','job_title':other['job']['label']};inbox.store.save(other)
    case=inbox.store.load(inbox.case['id'])
    for chat in ('77-0','88-0'):
        case.setdefault('deferred_chat_ids',[]).append(chat);case.setdefault('deferred_chat_since',{})[chat]=1.0
    case['withdrawn_unreadable']={'77-0':{'at':1.0}};case['outreach_isolation_exceptions']=['77-0'];case['deferred_chat_check_at']=time.time()+3600
    inbox.store.save(case)
    inbox.rows+= [{'chat_id':'77-0','text':'你好','unread':True,'receiver':'王某某','job_title':other['job']['label']},
                  {'chat_id':'88-0','text':'你好','unread':True,'receiver':'李某某','job_title':'别的岗位'}]
    inbox.manager.account_execution=NS(members=lambda:[{'status':'running','case_ids':[inbox.case['id'],other['id']]}])
    def no_task(kind,ident):raise FileNotFoundError(ident)
    inbox.manager.db=NS(get=no_task)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert case['deferred_chat_ids']==['88-0'] and '77-0' not in inbox.selected
    assert '77-0' not in case['deferred_chat_since'] and '77-0' not in case['withdrawn_unreadable'] and '77-0' not in case['outreach_isolation_exceptions']
    assert any(a['kind']=='deferred_chat_released' and a['details'].get('chat_id')=='77-0' for a in inbox.store.audit_entries(case))
    # 另一岗位只是有同名候选人、但绑定的岗位名不是它自己的：不算接手
    taken['conversation']['job_title']='旧岗位名';other=inbox.store.load(other['id']);other['candidates'][taken['id']]['conversation']['job_title']='旧岗位名';inbox.store.save(other)
    case['deferred_chat_ids'].append('77-0');inbox.store.save(case)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert '77-0' in inbox.store.load(inbox.case['id'])['deferred_chat_ids']


def _failing_recheck(inbox,monkeypatch,chats=('12-0',)):
    # 11-26/27 会话 62852874-0 连续失败 14 次（中位间隔 15.3 分钟）；29 条会话 95 次重查只核实 2 次。
    logged=_deferred(inbox,monkeypatch)
    for chat in chats[1:]:inbox.add(chat)
    case=inbox.store.load(inbox.case['id']);case['deferred_chat_ids']=list(chats);inbox.store.save(case)
    monkeypatch.setattr(ap,'jitter',lambda seconds:seconds)
    checks=[]
    async def open_chat(session,**binding):
        checks.append(binding['chat_id'])
        raise boss_chat.ChatSelectionUnavailable('详情头部未匹配目标岗位',stage='verify_identity',reason='header_job_unverified')
    monkeypatch.setattr(boss_chat,'open_conversation',open_chat)
    return logged,checks


async def test_deferred_recheck_backs_off_per_chat_15m_1h_4h_daily(inbox,monkeypatch):
    # 11-26/27 会话 62852874-0：每约 15 分钟重查一次、连续失败 14 次。改为按该会话失败次数退避。
    logged,checks=_failing_recheck(inbox,monkeypatch)
    gaps=[]
    for _ in range(5):
        case=inbox.store.load(inbox.case['id']);case.setdefault('deferred_chat_next_at',{})['12-0']=0;inbox.store.save(case)
        before=time.time()
        await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
        gaps.append(round((inbox.store.load(inbox.case['id'])['deferred_chat_next_at']['12-0']-before)/60))
    assert checks==['12-0']*5 and gaps==[60,240,1440,1440,1440]
    # 没到时间不重查，也不为它滚动列表
    seen=[]
    async def include(session,rows,chat_ids):
        seen.append(list(chat_ids));return rows
    monkeypatch.setattr(boss_chat,'include_chat_rows',include)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert checks==['12-0']*5 and seen==[[]]


async def test_deferred_recheck_times_are_kept_per_chat(inbox,monkeypatch):
    logged,checks=_failing_recheck(inbox,monkeypatch,('12-0','13-0'))
    case=inbox.store.load(inbox.case['id']);case['deferred_chat_next_at']={'12-0':time.time()+3600,'13-0':0};inbox.store.save(case)
    seen=[]
    async def include(session,rows,chat_ids):
        seen.append(list(chat_ids));return rows
    monkeypatch.setattr(boss_chat,'include_chat_rows',include)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert checks==['13-0'] and seen==[['13-0']]


@pytest.mark.parametrize('due',[True,False])
async def test_deferred_recheck_falls_back_to_the_old_case_level_time(inbox,monkeypatch,due):
    # 上线时线上只有岗位级 deferred_chat_check_at：按它判断，避免上线后一下子全部重查。
    logged,checks=_failing_recheck(inbox,monkeypatch)
    case=inbox.store.load(inbox.case['id']);case['deferred_chat_check_at']=time.time()+(-1 if due else 600);inbox.store.save(case)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert checks==(['12-0'] if due else [])


async def test_deferred_recheck_stops_after_limit_but_keeps_the_chat_parked(inbox,monkeypatch):
    logged,checks=_failing_recheck(inbox,monkeypatch)
    case=inbox.store.load(inbox.case['id']);case['deferred_chat_failures']={'12-0':ap.DEFERRED_RECHECK_LIMIT-1};case['deferred_chat_next_at']={'12-0':0};inbox.store.save(case)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert checks==['12-0'] and case['deferred_chat_failures']['12-0']==ap.DEFERRED_RECHECK_LIMIT
    assert any(f.get('type')=='deferred_chat_check' and f.get('result')=='stopped' for f in logged)
    case['deferred_chat_next_at']={'12-0':0};inbox.store.save(case)
    seen=[]
    async def include(session,rows,chat_ids):
        seen.append(list(chat_ids));return rows
    monkeypatch.setattr(boss_chat,'include_chat_rows',include)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert checks==['12-0'] and seen==[[]] and case['deferred_chat_ids']==['12-0']


async def test_stopped_deferred_chat_is_rechecked_once_on_a_new_candidate_message(inbox,monkeypatch):
    logged,checks=_failing_recheck(inbox,monkeypatch)
    case=inbox.store.load(inbox.case['id']);case['deferred_chat_failures']={'12-0':ap.DEFERRED_RECHECK_LIMIT+6};inbox.store.save(case)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert checks==[]
    inbox.rows[0]['text']='测试岗位 您好，还在招吗';inbox.rows[0]['unread']=True
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert checks==['12-0']
    inbox.rows[0]['unread']=False
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    inbox.rows[0]['text']='测试岗位 [送达] 您好，岗位还在招'
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert checks==['12-0']
    # 新消息后复核通过：计数、下次时间、摘要一起清掉
    async def opened(session,**binding):
        checks.append(binding['chat_id']);return {'valid':True,'chat_id':binding['chat_id'],'fingerprint':'v','coverage':'当前加载','messages':[]}
    monkeypatch.setattr(boss_chat,'open_conversation',opened)
    inbox.rows[0]['text']='测试岗位 方便发个地址吗'
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert checks==['12-0','12-0'] and case['deferred_chat_ids']==[]
    assert not any((case.get(key) or {}).get('12-0') for key in ('deferred_chat_failures','deferred_chat_next_at','deferred_chat_preview'))


def test_release_deferred_chat_clears_the_backoff(inbox):
    case=inbox.store.load(inbox.case['id'])
    case.update(deferred_chat_ids=['12-0'],deferred_chat_failures={'12-0':5},deferred_chat_next_at={'12-0':9e9},deferred_chat_preview={'12-0':'h'});inbox.store.save(case)
    case=ap.release_deferred_chat(inbox.manager,case,'12-0','新岗位')
    assert not any((case.get(key) or {}).get('12-0') for key in ('deferred_chat_failures','deferred_chat_next_at','deferred_chat_preview'))


def _unknown_receipt(inbox,chat_id,claimed_at):
    person=inbox.add(chat_id)
    digest=hashlib.sha256(json.dumps([inbox.rows[-1]['text'],False],ensure_ascii=False).encode()).hexdigest()
    person.update(list_preview_hash=digest,last_sync_at=claimed_at,status='delivery_unknown',
                  outbox=[{'id':'m1','status':'delivery_unknown','intent':'follow_up','text':'方便发一份简历吗？','claimed_at':claimed_at}])
    inbox.store.save(inbox.case)
    return person


async def test_unknown_receipt_recheck_backs_off_and_stops_after_24h(inbox,monkeypatch):
    # 11-24..27 索要简历回执不明：会话每 4–8 分钟被重开一次、没有期限；改为 4–8 分钟 → 约 30 分钟 → 约 2 小时 → 每天一次，满 24 小时不再因回执重开。
    t0=1_000_000.0;clock=[t0]
    monkeypatch.setattr(time,'time',lambda:clock[0]);monkeypatch.setattr(ap,'jitter',lambda s:s)
    person=_unknown_receipt(inbox,'12-0',t0)
    opened=[]
    for minute in range(0,26*60,2):
        clock[0]=t0+minute*60
        before=len(inbox.selected)
        await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
        if len(inbox.selected)>before:opened.append(minute)
    gaps=[b-a for a,b in zip(opened,opened[1:])]
    assert 4<=opened[0]<=8 and gaps==[30,120] and opened[-1]<24*60
    saved=inbox.store.load(inbox.case['id'])['candidates'][person['id']]
    # 不明仍是不明，不重发。
    assert saved['status']=='delivery_unknown' and [m['status'] for m in saved['outbox']]==['delivery_unknown']


async def test_unknown_receipt_older_than_24h_still_opens_for_new_message(inbox,monkeypatch):
    t0=1_000_000.0;clock=[t0+25*3600]
    monkeypatch.setattr(time,'time',lambda:clock[0])
    _unknown_receipt(inbox,'12-0',t0)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert inbox.selected==[]
    inbox.rows[0].update(unread=True,text='测试岗位 新回复')
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert inbox.selected==['12-0']


async def test_resolved_receipt_resets_recheck_backoff(inbox,monkeypatch):
    t0=1_000_000.0;clock=[t0+10*60]
    monkeypatch.setattr(time,'time',lambda:clock[0]);monkeypatch.setattr(ap,'jitter',lambda s:s)
    person=_unknown_receipt(inbox,'12-0',t0)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    saved=inbox.store.load(inbox.case['id'])['candidates'][person['id']]
    assert inbox.selected==['12-0'] and saved['receipt_recheck']['checks']==1
    case=inbox.store.load(inbox.case['id']);case['candidates'][person['id']]['outbox'][0]['status']='sent';inbox.store.save(case)
    clock[0]+=60
    inbox.rows[0].update(unread=True,text='测试岗位 新回复')
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert 'receipt_recheck' not in inbox.store.load(inbox.case['id'])['candidates'][person['id']]


async def test_receipt_recheck_counts_whenever_the_receipt_is_one_reason_to_open(inbox,monkeypatch):
    # 11-28 终审：回执到期和别的原因（例如新未读）同时打开会话时不记次数，退避一直停在第一档 4–8 分钟。只要回执是打开原因之一就记一次。
    t0=1_000_000.0;clock=[t0+10*60]
    monkeypatch.setattr(time,'time',lambda:clock[0]);monkeypatch.setattr(ap,'jitter',lambda s:s)
    person=_unknown_receipt(inbox,'12-0',t0)
    inbox.rows[0].update(unread=True,text='测试岗位 新回复')
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    saved=inbox.store.load(inbox.case['id'])['candidates'][person['id']]
    assert inbox.selected==['12-0'] and saved['receipt_recheck']['checks']==1 and saved['receipt_recheck']['next_at']==clock[0]+1800


async def test_row_claimed_by_another_job_is_not_reimported(inbox, monkeypatch):
    # 11-28 14:46 上线后：旧 QE 岗把 626363397-0 移交给新岗位，14:57 又因行文字含旧岗位名把它重新导入、核对失败，
    # 会形成“导入 → 失败放下 → 移交 → 再导入”的循环。已被同一账号任务里另一岗位核实接手的行，不再导入、不打开。
    other=inbox.store.create('https://www.zhipin.com/web/chat/job/edit?encryptId=other-job')
    inbox.store.bind_job(other,{'title':'新岗位','requirements':'招聘经历'})
    taken=inbox.store.add_candidate(other,'candidate:77-0','https://www.zhipin.com/web/chat/recommend',{'summary':'x'})
    taken['conversation']={'chat_id':'77-0','receiver':'王某某','job_title':other['job']['label']};inbox.store.save(other)
    inbox.rows.append({'chat_id':'77-0','text':'王某某 '+inbox.case['job']['label']+' 你好','unread':True,'receiver':'王某某','job_title':other['job']['label']})
    inbox.manager.account_execution=NS(members=lambda:[{'status':'running','case_ids':[inbox.case['id'],other['id']]}])
    def no_task(kind,ident):raise FileNotFoundError(ident)
    inbox.manager.db=NS(get=no_task)
    inspected=[]
    async def inspect(session,row,label):inspected.append(row['chat_id']);raise AssertionError('should not inspect')
    monkeypatch.setattr(boss_chat,'inspect_row',inspect)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert inspected==[] and '77-0' not in inbox.selected and '77-0' not in case.get('deferred_chat_ids',[])
    assert not any((p.get('conversation') or {}).get('chat_id')=='77-0' for p in case['candidates'].values())


async def test_inbox_visit_passes_a_persistent_daily_reload_gate(inbox,monkeypatch):
    # 11-28 第三批 C：收件同步打开会话时带上每天一次的整页重载闸门，记录存在数据库里（不随旧案件对象保存而丢失）。
    inbox.add('12-0');gates=[]
    async def open_chat(session,**binding):
        gates.append(binding.get('reload_gate'))
        return {'valid':True,'chat_id':binding['chat_id'],'fingerprint':'verified:'+binding['chat_id'],'coverage':'当前加载','messages':[]}
    monkeypatch.setattr(boss_chat,'open_conversation',open_chat)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.case)
    assert gates and callable(gates[0])
    assert gates[0]('12-0') is True;gates[0].consume('12-0');assert gates[0]('12-0') is False
    assert inbox.store.db.get(boss_chat.RELOAD_KIND,'12-0')['chat_id']=='12-0'


async def test_deferred_recheck_passes_the_persistent_daily_reload_gate(inbox,monkeypatch):
    # 11-28 三批终审：放下会话的定时重查打开会话时也带上每天一次的整页重载闸门（数据库记录）。
    logged,checks=_failing_recheck(inbox,monkeypatch);gates=[]
    async def open_chat(session,**binding):
        gates.append(binding.get('reload_gate'));checks.append(binding['chat_id'])
        raise boss_chat.ChatSelectionUnavailable('详情头部未匹配目标岗位',stage='verify_identity',reason='header_job_unverified')
    monkeypatch.setattr(boss_chat,'open_conversation',open_chat)
    case=inbox.store.load(inbox.case['id']);case['deferred_chat_next_at']={'12-0':0};inbox.store.save(case)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert checks==['12-0'] and gates and callable(gates[0]) and gates[0]('12-0') is True
    gates[0].consume('12-0');assert inbox.store.db.get(boss_chat.RELOAD_KIND,'12-0')['chat_id']=='12-0' and gates[0]('12-0') is False


async def test_skipped_daily_reload_does_not_eat_the_recheck_budget(inbox,monkeypatch):
    # 11-28 三批终审：当天已重载过、这次没有重载就放下（reload_skipped），不算一次重查失败，下次重查排到下一个本地日。
    from datetime import datetime,timedelta
    from zoneinfo import ZoneInfo
    logged,checks=_failing_recheck(inbox,monkeypatch)
    async def open_chat(session,**binding):
        checks.append(binding['chat_id'])
        exc=boss_chat.ChatSelectionUnavailable('今天已重载',stage='list_identity',reason='list_identity_mismatch',error_level='item',error_code='identity_mismatch')
        exc.diagnostics['reload_skipped']=True;raise exc
    monkeypatch.setattr(boss_chat,'open_conversation',open_chat)
    case=inbox.store.load(inbox.case['id']);case['deferred_chat_failures']={'12-0':3};case['deferred_chat_next_at']={'12-0':0};inbox.store.save(case)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    case=inbox.store.load(inbox.case['id'])
    assert checks==['12-0'] and case['deferred_chat_failures']['12-0']==3 and case['deferred_chat_ids']==['12-0']
    tz=ZoneInfo('Asia/Shanghai');midnight=datetime.combine(datetime.now(tz).date()+timedelta(days=1),datetime.min.time(),tz).timestamp()
    assert case['deferred_chat_next_at']['12-0']>=midnight


async def test_unresolved_failure_claimed_by_another_job_is_dropped(inbox):
    # 11-28 19:20 第三批上线后日志：旧 QE 岗的未完成核验记录里还留着 626363397-0（14:46 已移交新岗位），
    # 执行器继续按待核验会话去打开它、报 target_missing，又放下、又移交。另一岗位已核实接手的会话从待核验清单里去掉，不再打开。
    other=inbox.store.create('https://www.zhipin.com/web/chat/job/edit?encryptId=other-job')
    inbox.store.bind_job(other,{'title':'新岗位','requirements':'招聘经历'})
    taken=inbox.store.add_candidate(other,'candidate:77-0','https://www.zhipin.com/web/chat/recommend',{'summary':'x'})
    taken['conversation']={'chat_id':'77-0','receiver':'王某某','job_title':other['job']['label']};inbox.store.save(other)
    inbox.add('12-0')
    inbox.job['selection_recovery']={inbox.case['id']:{'status':'retrying','attempts':1,'failures':['77-0','12-0'],'chat_attempts':{'77-0':2,'12-0':1}}}
    inbox.rows.append({'chat_id':'77-0','text':'王某某 你好','unread':True,'receiver':'王某某','job_title':other['job']['label']})
    inbox.manager.account_execution=NS(members=lambda:[{'status':'running','case_ids':[inbox.case['id'],other['id']]}])
    def no_task(kind,ident):raise FileNotFoundError(ident)
    inbox.manager.db=NS(get=no_task)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    record=inbox.job['selection_recovery'][inbox.case['id']]
    assert '77-0' not in inbox.selected and '77-0' not in record['failures'] and '77-0' not in record.get('chat_attempts',{})
    assert '12-0' in inbox.selected


# ---- 11-29 猎聘第 2 批 Task 4：只读平台的收件（真实收件流程，页面模块沿用 BOSS 替身，平台取 writes_enabled=False）。 ----
def _readonly_platform(monkeypatch,liepin_adapter):
    import dataclasses
    from cloakup import sourcing_platform as sp
    adapter=dataclasses.replace(sp.adapter_for('boss'),platform='liepin',environment_id='liepin:default',state_key='liepin',hosts=('liepin.com',),
                                label='猎聘',writes_enabled=False,self_heal=False)
    monkeypatch.setitem(sp._ADAPTERS,'liepin',adapter)
    return NS(platform='liepin')


async def test_readonly_platform_skips_unread_rows(inbox,monkeypatch,liepin_adapter):
    # 只读接入：有未读来信的会话不打开（候选人会看到“已读”却等不到回复），每条会话每天只记一条审计。
    # 11-29 终审 Important 5（控制方裁定）：只读平台的执行器一条会话都不打开，已读会话也只看列表。
    session=_readonly_platform(monkeypatch,liepin_adapter)
    inbox.add('12-0');inbox.add('13-0');inbox.rows[0]['unread']=True
    for _ in range(2):await ap.sync_and_follow(inbox.manager,inbox.job,session,inbox.case)
    assert inbox.selected==[] and not inbox.decisions
    skipped=[e for e in inbox.store.audit_entries(inbox.case['id']) if e['kind']=='readonly_unread_skipped']
    assert len(skipped)==1 and skipped[0]['details']=={'chat_id':'12-0','reason':'只读接入期间不打开有未读来信的会话'}


async def test_readonly_platform_sync_never_replies_accepts_or_archives(inbox,monkeypatch,liepin_adapter):
    # 只读接入：即使运行参数没有只读、还允许同意接收，来信待处理也不调 run_conversation、不点同意、不归档附件。
    session=_readonly_platform(monkeypatch,liepin_adapter)
    person=inbox.add('12-0')
    person['inbox']=[{'external_id':'card','direction':'in','text':'对方想发送附件简历给您，您是否同意 拒绝 同意'}]
    inbox.store.save(inbox.case)
    accepted=[];captured=[]
    async def accept(*args):accepted.append(1)
    async def capture(*args):captured.append(1)
    monkeypatch.setattr('cloakup.boss_resume.accept_resume_request',accept);monkeypatch.setattr(resume_archive,'capture',capture)
    inbox.job['params'].update(read_only=False,inbound_resume_accept=True)
    count=await ap.sync_and_follow(inbox.manager,inbox.job,session,inbox.case)
    assert count==0 and inbox.selected==[] and not inbox.decisions and not accepted and not captured  # 终审 Important 5：只读平台不打开会话
    assert not inbox.job.get('inbound_resume_cases')


async def test_readonly_platform_never_opens_or_imports_from_the_list(inbox,monkeypatch,liepin_adapter):
    # 11-29 猎聘第 2 批终审 Important 5／Minor 11（控制方裁定）：只读平台的执行器只读列表：行文字含岗位名的陌生会话不读身份、不点开，
    # 已绑定候选人的会话（已读、未读）都不打开、不复核放下的会话；与本岗位无关的会话不写任何审计，相关的未读会话每天最多一条。
    session=_readonly_platform(monkeypatch,liepin_adapter)
    touched=[]
    async def never(*args,**kwargs):touched.append(args[1:] or kwargs);raise AssertionError('只读平台不应打开会话')
    for name in ('inspect_row','open_conversation','select_chat_row','read_conversation'):monkeypatch.setattr(boss_chat,name,never)
    inbox.add('12-0');inbox.add('13-0');inbox.rows[1]['unread']=True
    inbox.rows.append({'chat_id':'77-0','text':'测试岗位 新候选人','unread':False})
    inbox.rows.append({'chat_id':'78-0','text':'别的猎头','unread':True})
    fresh=inbox.store.load(inbox.case['id']);fresh['deferred_chat_ids']=['12-0'];inbox.store.save(fresh)
    for _ in range(3):assert await ap.sync_and_follow(inbox.manager,inbox.job,session,inbox.store.load(inbox.case['id']))==0
    case=inbox.store.load(inbox.case['id'])
    assert touched==[] and inbox.selected==[] and not inbox.decisions and len(case['candidates'])==2
    audits=[(e['kind'],e['details'].get('chat_id')) for e in inbox.store.audit_entries(case) if e['details'].get('chat_id')]
    assert audits==[('readonly_unread_skipped','13-0')]
    assert not case.get('deferred_chat_preview') and not case.get('deferred_chat_next_at')


def _exchange(person,at,**action):
    # 12-13 日报现场：BOSS 候选人请求交换微信，系统点了同意（accept_wechat），一直没看到回执；这位没有简历。
    person['inbox']=[{'external_id':'w','direction':'in','text':'我想要和您交换微信，您是否同意\n拒绝\n同意'}]
    # 之前已要过简历（ask_resume 没要到），“要简历到期”不是打开原因，只看交换回执这一条路。
    person['platform_actions']=[{'id':'r','kind':'ask_resume','status':'awaiting_verification','at':at-86400},
                                {'id':'a','kind':'accept_wechat','status':'awaiting_verification','at':at,'accepted_before':[],**action}]
    person['last_sync_at']=0


async def test_consent_receipt_unknown_exchange_is_not_reopened_12_13(inbox):
    # 12-13 日报：满 3 天记回执不明后不再为它打开会话；原来 _permission_pending 把交换申请的文字也当待同意，“资料或回执待核验”照样每天打开。
    now=time.time();p=inbox.add('12-0');_exchange(p,now-4*86400,receipt_unknown_at=now-86400)
    p['list_preview_hash']=ap._row_hash(inbox.rows[0]);inbox.store.save(inbox.case);inbox.job['params']['read_only']=False
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert inbox.selected==[]


async def test_consent_receipt_pending_exchange_opens_only_when_recheck_due_12_13(inbox):
    # 12-13 日报：满 3 天前按 recheck 退避复查（约 1 小时 → 4 小时 → 每天），没到点不打开，到点打开。
    now=time.time();p=inbox.add('12-0');_exchange(p,now-7200,recheck={'checks':1,'next_at':now+1800})
    p['list_preview_hash']=ap._row_hash(inbox.rows[0]);inbox.store.save(inbox.case);inbox.job['params']['read_only']=False
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert inbox.selected==[]
    case=inbox.store.load(inbox.case['id']);case['candidates'][p['id']]['platform_actions'][1]['recheck']['next_at']=now-60;inbox.store.save(case)
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert inbox.selected==['12-0']


async def test_brand_new_exchange_request_still_opens_12_13(inbox):
    # 对照：还没点过同意的新交换申请照常打开。
    p=inbox.add('12-0');_exchange(p,time.time());p['platform_actions']=p['platform_actions'][:1]
    p['list_preview_hash']=ap._row_hash(inbox.rows[0]);inbox.store.save(inbox.case);inbox.job['params']['read_only']=False
    await ap.sync_and_follow(inbox.manager,inbox.job,NS(),inbox.store.load(inbox.case['id']))
    assert inbox.selected==['12-0']


def test_permission_pending_ignores_exchange_already_agreed_12_13():
    from cloakup.boss_resume import is_permission_text
    p={'inbox':[{'text':'我想要和您交换微信，您是否同意'}],'platform_actions':[]}
    assert ap._permission_pending(p,is_permission_text)
    p['platform_actions']=[{'kind':'accept_wechat','status':'not_executed'}];assert ap._permission_pending(p,is_permission_text)
    p['platform_actions']=[{'kind':'accept_wechat','status':'awaiting_verification'}];assert not ap._permission_pending(p,is_permission_text)
    p['inbox'].append({'text':'我想要和您交换电话，您是否同意'});assert ap._permission_pending(p,is_permission_text)  # 另一种交换还没点
    q={'inbox':[{'text':'对方想发送附件简历给您，您是否同意'}],'platform_actions':[{'kind':'accept_wechat','status':'awaiting_verification'}]}
    assert ap._permission_pending(q,is_permission_text)  # 简历申请照常
