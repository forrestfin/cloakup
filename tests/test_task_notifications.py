import copy
import json
import time
from types import SimpleNamespace as NS
import pytest
from cloakup import task_notifications as n
from cloakup.storage import Database
from cloakup.sourcing import CaseStore
from cloakup.resume_archive import save_file


class Definitions:
 def __init__(self,db):self.db=db
 def list(self):return self.db.list('task')
 def get(self,key):return self.db.get('task',key)

class Client:
 def __init__(self,fail=None):self.calls=[];self.fail=fail;self.uploads=0
 def configured(self):return True
 def authenticate(self):return 'memory-only-token'
 def upload(self,record,data):self.uploads+=1;assert data.startswith(b'%PDF-');return 'file_key_private'
 def send(self,receiver,receiver_type,msg_type,content,stable_uuid):
  self.calls.append((receiver,receiver_type,msg_type,content,stable_uuid))
  if self.fail and len(self.calls)==self.fail[0]:raise self.fail[1]
  return 'om_'+str(len(self.calls))

@pytest.fixture
def env(tmp_path):
 db=Database(tmp_path);cases=CaseStore(tmp_path,db)
 c=cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=test')
 cases.bind_job(c,{'title':'技术招聘','requirements':'招聘经验'})
 p=cases.add_candidate(c,'person','https://www.zhipin.com/web/chat/index',{'summary':'职业资料','platform_label':'测试候选人'})
 record=save_file(cases,c,p,'platform-message:file',b'%PDF-test-only','测试简历.pdf')
 task={'id':'task1','config':{'name':'高端岗位 · 寻访','case_ids':[c['id']],'notifications':{'enabled':True,'resume_chat_id':'oc_group','todo_user_id':'ou_admin'}}}
 db.put('task',task['id'],task)
 db.put('attention','todo1',{'id':'todo1','kind':'question','created_at':1,'history':[],'case_id':c['id'],'status':'pending','title':'候选人问题需确认','question':'具体社保安排是什么？'})
 manager=NS(db=db,cases=cases,definitions=Definitions(db),jobs={},_notification_client=Client())
 return manager,task,c,p,record


def test_notification_settings_validate_destinations_not_credentials():
 assert n.validate_config()==n.DEFAULTS
 for cfg in [{'enabled':True},{'enabled':True,'resume_chat_id':'https://evil.test'},{'enabled':True,'todo_user_id':'oc_group'},{'app_secret':'never'}]:
  with pytest.raises(ValueError):n.validate_config(cfg)


async def test_file_and_todo_delivery_are_bound_durable_and_idempotent(env):
 m,task,c,p,record=env
 unrelated=copy.deepcopy(task);unrelated.update(id='other');unrelated['config']['case_ids']=[];m.db.put('task','other',unrelated)
 await n.tick(m);await n.tick(m);await n.tick(m)
 rows=m.db.list(n.KIND);assert len(rows)==2 and all(r['status']=='sent' for r in rows)
 assert all(r['task_id']=='task1' for r in rows)
 assert [c[0] for c in m._notification_client.calls]==['oc_group','oc_group','ou_admin']
 assert m._notification_client.calls[0][2]=='file' and m._notification_client.calls[2][2]=='text'
 assert '技术招聘' in m._notification_client.calls[1][3]['text']
 assert len({c[4] for c in m._notification_client.calls})==3
 # Another reference to the same bytes does not send another copy.
 save_file(m.cases,c,p,'platform-message:file-duplicate',b'%PDF-test-only','重复简历.pdf')
 await n.tick(m)
 assert len(m._notification_client.calls)==3


async def test_unknown_response_is_never_replayed_even_after_restart(env):
 m,task,c,p,record=env
 m._notification_client=Client((1,n.DeliveryError('response lost',ambiguous=True)))
 await n.tick(m)
 r=next(r for r in m.db.list(n.KIND) if r['kind']=='resume');assert r['status']=='unknown'
 delattr(m,'_notification_lock');m._notification_client=Client()
 await n.tick(m);await n.tick(m)
 assert all(call[0]!='oc_group' for call in m._notification_client.calls)


async def test_explicit_rejection_retry_keeps_stable_uuid_and_file_receipt(env):
 m,task,c,p,record=env
 m._notification_client=Client((2,n.DeliveryError('rate limited',retryable=True)))
 await n.tick(m)
 row=next(r for r in m.db.list(n.KIND) if r['kind']=='resume')
 assert row['status']=='retry' and row['file_message_id']=='om_1'
 row['next_attempt_at']=0;n._save(m.db,row)
 n._process(m,m._notification_client,row)
 assert len(m._notification_client.calls)==3
 assert m._notification_client.calls[1][4]==m._notification_client.calls[2][4]
 assert m._notification_client.uploads==1
 assert m.db.get(n.KIND,row['id'])['status']=='sent'


async def test_disabled_or_resolved_events_never_send(env):
 m,task,c,p,record=env;n.enqueue(m)
 task['config']['notifications']['enabled']=False;m.db.put('task',task['id'],task)
 await n.tick(m);await n.tick(m)
 assert not m._notification_client.calls
 assert all(r['status']=='cancelled' for r in m.db.list(n.KIND))


async def test_restarting_during_send_records_unknown(env):
 m,task,c,p,record=env;n.enqueue(m)
 row=next(r for r in m.db.list(n.KIND) if r['kind']=='resume');row['status']='sending';n._save(m.db,row)
 await n.tick(m)
 assert m.db.get(n.KIND,row['id'])['status']=='unknown' and not m._notification_client.calls


def test_status_redacts_keys_content_and_credentials(env,monkeypatch):
 m,task,c,p,record=env;n.enqueue(m)
 row=m.db.list(n.KIND)[0];row['file_key']='private-upload-key';n._save(m.db,row)
 monkeypatch.setenv('LARK_APP_ID','cli_private');monkeypatch.setenv('LARK_APP_SECRET','secret-never-output')
 out=json.dumps(n.status(m),ensure_ascii=False)
 for value in ('private-upload-key','secret-never-output','cli_private','测试候选人'):assert value not in out
 assert n.status(m)['configured']


def test_account_owner_todo_routes_only_members(env):
 m,task,c,p,record=env;m.jobs={'run':{'account_runner':True}}
 todo={'id':'login','status':'pending','run_id':'run','title':'重新登录'}
 assert not n._owns_todo(m,task,todo)
 m.db.put('account_task','task1',{'id':'task1','status':'running','case_ids':[c['id']]})
 assert n._owns_todo(m,task,todo)
 assert not n._owns_todo(m,{'id':'other','config':{'case_ids':[]}},todo)


def test_feishu_auth_and_message_use_server_token_and_stable_uuid(monkeypatch):
 client=n.FeishuClient();calls=[]
 monkeypatch.setenv('LARK_APP_ID','cli_test');monkeypatch.setenv('LARK_APP_SECRET','secret')
 def post(url,data,headers,**kwargs):
  calls.append((url,json.loads(data),headers))
  if 'oauth/v3' in url:return {'code':0,'access_token':'memory-token','expires_in':7200}
  return {'code':0,'data':{'message_id':'om_test'}}
 client._post=post
 assert client.send('oc_group','chat_id','text',{'text':'task event'},'stable-uuid')=='om_test'
 client.send('oc_group','chat_id','text',{'text':'task event'},'stable-uuid')
 assert len(calls)==3 and calls[1][1]['uuid']==calls[2][1]['uuid']=='stable-uuid'
 assert calls[1][2]['Authorization']=='Bearer memory-token'
 assert 'client_secret' not in calls[1][1]


def test_http400_sending_in_progress_is_not_treated_as_rejected_retry():
 import io
 from urllib.error import HTTPError
 client=n.FeishuClient()
 class Opener:
  def open(self,req,timeout):
   raise HTTPError(req.full_url,400,'error',{},io.BytesIO(b'{"code":230049,"msg":"message is being sent; private data"}'))
 client.opener=Opener()
 with pytest.raises(n.DeliveryError) as result:
  client._post('https://open.feishu.cn/open-apis/im/v1/messages',b'{}',{},message=True)
 assert result.value.ambiguous and not result.value.retryable
 assert 'private data' not in str(result.value)


async def test_missing_credentials_waits_without_network_and_resumes_after_setup(env,monkeypatch):
 m,task,c,p,record=env
 monkeypatch.delenv('LARK_APP_ID',raising=False);monkeypatch.delenv('LARK_APP_SECRET',raising=False)
 m._notification_client=Client();m._notification_client.configured=lambda:False
 await n.tick(m);await n.tick(m)
 rows=m.db.list(n.KIND)
 assert len(rows)==2 and all(r['status']=='waiting_credentials' and r['attempts']==0 for r in rows)
 assert not m._notification_client.calls
 assert n.status(m)['counts']['waiting_credentials']==2 and not n.status(m)['configured']
 m._notification_client.configured=lambda:True
 await n.tick(m);await n.tick(m)
 assert all(r['status']=='sent' for r in m.db.list(n.KIND))
 assert len(m._notification_client.calls)==3


async def test_disabling_notification_cancels_credential_wait(env):
 m,task,c,p,record=env;m._notification_client.configured=lambda:False
 await n.tick(m)
 task['config']['notifications']['enabled']=False;m.db.put('task',task['id'],task)
 await n.tick(m)
 assert all(r['status']=='cancelled' for r in m.db.list(n.KIND))


def test_switching_app_reuploads_unsent_file_with_new_idempotency_key(env,monkeypatch):
 m,task,c,p,record=env
 monkeypatch.setenv('LARK_APP_ID','cli_old');n.enqueue(m)
 row=next(r for r in m.db.list(n.KIND) if r['kind']=='resume')
 row.update(status='retry',file_key='old-app-upload',attempts=1);n._save(m.db,row)
 monkeypatch.setenv('LARK_APP_ID','cli_new');n._process(m,m._notification_client,row)
 saved=m.db.get(n.KIND,row['id'])
 assert saved['status']=='sent' and saved['app_id']=='cli_new'
 assert m._notification_client.uploads==1
 assert m._notification_client.calls[0][3]['file_key']!='old-app-upload'
 assert m._notification_client.calls[0][4]==n._key(['cli_new',row['id'],'file'])[:32]
 assert m._notification_client.calls[0][4]!=n._key(['cli_old',row['id'],'file'])[:32]


@pytest.mark.parametrize('state,receipt,uncertain',[
 ('sending',None,False),('unknown',None,False),('retry','om_old',False),('cancelled',None,True),
])
def test_switching_app_never_replays_uncertain_or_partial_delivery(env,monkeypatch,state,receipt,uncertain):
 m,task,c,p,record=env
 monkeypatch.setenv('LARK_APP_ID','cli_old');n.enqueue(m)
 row=next(r for r in m.db.list(n.KIND) if r['kind']=='resume')
 row.update(status=state,file_key='old-app-upload',send_uncertain=uncertain)
 if receipt:row['file_message_id']=receipt
 n._save(m.db,row)
 monkeypatch.setenv('LARK_APP_ID','cli_new');n._process(m,m._notification_client,row)
 saved=m.db.get(n.KIND,row['id'])
 assert saved['status']=='failed' and saved['app_id']=='cli_old'
 assert saved['file_key']=='old-app-upload' and '应用已变化' in saved['error']
 # Reopening or inspecting the failed record must not make an uncertain send safe.
 n._process(m,m._notification_client,saved)
 assert not m._notification_client.calls and m._notification_client.uploads==0


async def test_switching_app_keeps_sent_events_deduplicated(env,monkeypatch):
 m,task,c,p,record=env
 monkeypatch.setenv('LARK_APP_ID','cli_old');await n.tick(m);await n.tick(m)
 monkeypatch.setenv('LARK_APP_ID','cli_new');await n.tick(m);await n.tick(m)
 assert len(m._notification_client.calls)==3
 assert all(r['status']=='sent' and r['app_id']=='cli_old' for r in m.db.list(n.KIND))


def test_legacy_waiting_queue_is_bound_only_when_preparing_to_send(env,monkeypatch):
 m,task,c,p,record=env;n.enqueue(m)
 row=next(r for r in m.db.list(n.KIND) if r['kind']=='resume')
 row.pop('app_id',None);row.update(status='waiting_credentials',file_key='legacy-file-key');n._save(m.db,row)
 monkeypatch.setenv('LARK_APP_ID','cli_new');n._process(m,m._notification_client,row)
 saved=m.db.get(n.KIND,row['id'])
 assert saved['status']=='sent' and saved['app_id']=='cli_new'
 assert m._notification_client.uploads==1


def test_app_changed_during_upload_stops_before_any_message(env,monkeypatch):
 m,task,c,p,record=env
 monkeypatch.setenv('LARK_APP_ID','cli_old');n.enqueue(m)
 row=next(r for r in m.db.list(n.KIND) if r['kind']=='resume')
 def upload(record,data):
  monkeypatch.setenv('LARK_APP_ID','cli_new');return 'old-app-upload'
 m._notification_client.upload=upload;n._process(m,m._notification_client,row)
 saved=m.db.get(n.KIND,row['id'])
 assert saved['status']=='failed' and saved['app_id']=='cli_old'
 assert not m._notification_client.calls


async def test_recovery_todo_push_is_task_scoped_once_per_incident(env):
 from cloakup.attention import AttentionStore
 m,task,c,p,record=env
 task['config']['notifications']['resume_chat_id']='';m.db.put('task',task['id'],task)
 existing=m.db.get('attention','todo1');existing['status']='resolved';m.db.put('attention','todo1',existing)
 other=copy.deepcopy(task);other['id']='other';other['config']['notifications']['todo_user_id']='ou_other';m.db.put('task','other',other)
 state={'task_id':'task1','incident_id':'first','status':'blocked','attempts':3,'max_attempts':3,'failures':['private-chat']}
 run={'id':'runner','status':'running','account_runner':True,'selection_recovery':{c['id']:state}}
 m.jobs[run['id']]=run;store=AttentionStore(m.db)
 store.reconcile([run],[c]);await n.tick(m);await n.tick(m)
 assert len(m._notification_client.calls)==1 and m._notification_client.calls[0][0]=='ou_admin'
 body=m._notification_client.calls[0][3]['text']
 assert '恢复尝试：3/3' in body and '打开任务执行浏览器' in body and 'private-chat' not in body
 state['status']='recovered';store.reconcile([run],[c]);await n.tick(m)
 state.update(status='blocked',incident_id='second');store.reconcile([run],[c]);await n.tick(m)
 assert len(m._notification_client.calls)==2
 assert m._notification_client.calls[0][4]!=m._notification_client.calls[1][4]


async def test_resolved_recovery_todo_cancels_notification_before_send(env):
 from cloakup.attention import AttentionStore
 m,task,c,p,record=env
 task['config']['notifications']['resume_chat_id']='';m.db.put('task',task['id'],task)
 existing=m.db.get('attention','todo1');existing['status']='resolved';m.db.put('attention','todo1',existing)
 state={'task_id':'task1','status':'blocked','attempts':3}
 run={'id':'runner','status':'running','selection_recovery':{c['id']:state}}
 store=AttentionStore(m.db);store.reconcile([run],[c]);n.enqueue(m)
 state['status']='recovered';store.reconcile([run],[c]);await n.tick(m)
 assert not m._notification_client.calls
 assert all(row['status']=='cancelled' for row in m.db.list(n.KIND))


# 11-27 10:43 系统暂停后，飞书待办与几十条问题、简历推送同一开头，没被注意到，停到 15:55。
def _paused(m,*,actor='system',at=None,kind='execution_recovery'):
 at=time.time()-60 if at is None else at
 m.db.put('account_task','task1',{'id':'task1','status':'paused','case_ids':[],'history':[{'at':at,'status':'paused','actor':actor,'reason':'selection_blocked:draft_present'}]})
 m.db.put('attention','todo1',{**m.db.get('attention','todo1'),'created_at':at,'kind':kind,'title':'会话选择恢复需要管理员处理','detail':'自动恢复未能安全完成，已暂停关联任务。','question':None,'task_id':'task1'})


def _todo_sends(m):return [c for c in m._notification_client.calls if c[0]=='ou_admin']


async def test_pause_todo_uses_paused_headline_and_workbench_url(env,monkeypatch):
 m,task,c,p,record=env;_paused(m)
 monkeypatch.setattr(n,'_in_window',lambda task,now:True)
 for _ in range(4):await n.tick(m)
 text=_todo_sends(m)[0][3]['text']
 assert text.splitlines()[0]=='【任务已暂停】高端岗位 · 寻访'
 assert '暂停期间不收件、不回复候选人' in text and 'http://127.0.0.1:8766' in text


async def test_question_todo_keeps_plain_headline(env):
 m,task,c,p,record=env
 for _ in range(3):await n.tick(m)
 assert _todo_sends(m)[0][3]['text'].startswith('待办提醒')


async def test_admin_pause_is_not_headlined_as_system_pause(env,monkeypatch):
 m,task,c,p,record=env;_paused(m,actor='admin')
 monkeypatch.setattr(n,'_in_window',lambda task,now:True)
 for _ in range(4):await n.tick(m)
 assert _todo_sends(m)[0][3]['text'].startswith('待办提醒')


def _age_first(m,seconds):
 for item in m.db.list(n.KIND):
  if item['kind']=='todo':item['sent_at']=time.time()-seconds;m.db.put(n.KIND,item['id'],item)


async def test_pause_reminder_after_30_minutes_inside_window(env,monkeypatch):
 m,task,c,p,record=env;_paused(m)
 monkeypatch.setattr(n,'_in_window',lambda task,now:True)
 for _ in range(4):await n.tick(m)
 _age_first(m,29*60);await n.tick(m)
 assert len(_todo_sends(m))==1
 _age_first(m,40*60);await n.tick(m);await n.tick(m)
 sends=_todo_sends(m);assert len(sends)==2 and sends[1][3]['text'].startswith('【任务已暂停】')
 assert any(i.get('reminder')==1 for i in m.db.list(n.KIND))


async def test_pause_reminder_skipped_outside_window(env,monkeypatch):
 m,task,c,p,record=env;_paused(m)
 monkeypatch.setattr(n,'_in_window',lambda task,now:True)
 for _ in range(4):await n.tick(m)
 monkeypatch.setattr(n,'_in_window',lambda task,now:False)
 _age_first(m,3*3600);await n.tick(m);await n.tick(m)
 assert len(_todo_sends(m))==1


async def test_pause_reminder_capped_at_three_per_day(env,monkeypatch):
 m,task,c,p,record=env;_paused(m)
 monkeypatch.setattr(n,'_in_window',lambda task,now:True)
 for _ in range(4):await n.tick(m)
 for _ in range(4):
  _age_first(m,3*3600);await n.tick(m);await n.tick(m)
 assert len(_todo_sends(m))==3


async def test_pause_reminder_cancelled_after_resume(env,monkeypatch):
 m,task,c,p,record=env;_paused(m)
 monkeypatch.setattr(n,'_in_window',lambda task,now:True)
 for _ in range(4):await n.tick(m)
 _age_first(m,40*60);n.enqueue(m)
 queued=[i for i in m.db.list(n.KIND) if i.get('reminder')==1];assert queued and queued[0]['status']=='queued'
 m.db.put('account_task','task1',{'id':'task1','status':'running','case_ids':[],'history':[{'at':time.time(),'status':'running','actor':'admin'}]})
 await n.tick(m);await n.tick(m)
 assert len(_todo_sends(m))==1 and m.db.get(n.KIND,queued[0]['id'])['status']=='cancelled'


async def test_cancelled_reminder_does_not_block_later_reminders(env,monkeypatch):
 # 评审：提醒排队后任务恢复被取消，之后同一待办再次系统暂停，提醒仍要继续。
 m,task,c,p,record=env;_paused(m)
 monkeypatch.setattr(n,'_in_window',lambda task,now:True)
 for _ in range(4):await n.tick(m)
 _age_first(m,40*60);n.enqueue(m)
 m.db.put('account_task','task1',{'id':'task1','status':'running','case_ids':[],'history':[{'at':time.time(),'status':'running','actor':'admin'}]})
 await n.tick(m);await n.tick(m)
 _paused(m);await n.tick(m);await n.tick(m)
 assert len(_todo_sends(m))==2


async def test_old_todo_not_headlined_by_unrelated_later_pause(env,monkeypatch):
 # 评审：服务重启等系统暂停不能把早就开着、与这次暂停无关的待办标成【任务已暂停】。
 m,task,c,p,record=env;_paused(m,at=time.time()-60)
 todo=m.db.get('attention','todo1');todo['created_at']=time.time()-6*3600;m.db.put('attention','todo1',todo)
 monkeypatch.setattr(n,'_in_window',lambda task,now:True)
 for _ in range(4):await n.tick(m)
 assert _todo_sends(m)[0][3]['text'].startswith('待办提醒')


async def test_changing_resume_group_does_not_replay_delivered_resumes_12_15(env):
 """12-15 现场：管理员换简历群，发布后会把两个任务已归档的 165 份历史简历全部补推到新群（去重键含接收群）。
 已推到原来的群（或结果未确认）的简历不再推给新群；换群之后新归档的照常推到新群。"""
 m,task,c,p,record=env
 task['config']['notifications']['todo_user_id']='';m.db.put('task',task['id'],task)
 await n.tick(m);await n.tick(m)
 assert [call[0] for call in m._notification_client.calls]==['oc_group','oc_group']
 task['config']['notifications']['resume_chat_id']='oc_newgroup';m.db.put('task',task['id'],task)
 await n.tick(m);await n.tick(m)
 assert [call[0] for call in m._notification_client.calls]==['oc_group','oc_group']
 assert not [r for r in m.db.list(n.KIND) if r['destination']=='oc_newgroup']
 save_file(m.cases,c,p,'platform-message:file-new',b'%PDF-new-after-change','新简历.pdf')
 await n.tick(m);await n.tick(m)
 assert [call[0] for call in m._notification_client.calls][2:]==['oc_newgroup','oc_newgroup']


async def test_changing_resume_group_still_delivers_resumes_never_sent_12_15(env):
 """换群时还在排队、没推出去的简历：原来那条取消，改推到新群，不丢。"""
 m,task,c,p,record=env
 task['config']['notifications']['todo_user_id']='';m.db.put('task',task['id'],task)
 n.enqueue(m)
 task['config']['notifications']['resume_chat_id']='oc_newgroup';m.db.put('task',task['id'],task)
 await n.tick(m);await n.tick(m)
 assert {call[0] for call in m._notification_client.calls}=={'oc_newgroup'}
 old=[r for r in m.db.list(n.KIND) if r['destination']=='oc_group']
 assert old and all(r['status']=='cancelled' for r in old)


async def test_resume_with_unconfirmed_delivery_is_not_replayed_to_a_new_group_12_15(env):
 m,task,c,p,record=env
 task['config']['notifications']['todo_user_id']='';m.db.put('task',task['id'],task)
 n.enqueue(m)
 for item in m.db.list(n.KIND):item.update(status='unknown',send_uncertain=True);m.db.put(n.KIND,item['id'],item)
 task['config']['notifications']['resume_chat_id']='oc_newgroup';m.db.put('task',task['id'],task)
 await n.tick(m);await n.tick(m)
 assert not m._notification_client.calls and not [r for r in m.db.list(n.KIND) if r['destination']=='oc_newgroup']


async def test_missing_credentials_are_visible_and_close_by_themselves_12_20(env,monkeypatch):
 # issue #40：没配飞书凭据，32 条通知一直等着，页面上只在任务设置里有一句话，没人发现。
 from cloakup.attention import AttentionStore
 m,task,c,p,record=env;s=AttentionStore(m.db)
 todo=lambda:[t for t in s.reconcile([],[c]) if t['kind']=='notifications_unconfigured']
 monkeypatch.setenv('LARK_APP_ID','cli_x');monkeypatch.delenv('LARK_APP_SECRET',raising=False)
 [t]=todo();assert t['status']=='pending' and not t['manual_close'] and 'LARK_APP_SECRET' in t['detail'] and '高端岗位' in t['detail'] and 'cli_x' not in t['detail']
 assert n.channel(m.db)=='unconfigured'
 monkeypatch.setenv('LARK_APP_SECRET','s3cret');[t]=todo();assert t['status']=='resolved' and n.channel(m.db)=='ready'
 monkeypatch.delenv('LARK_APP_SECRET')
 task['config']['notifications']['enabled']=False;m.db.put('task',task['id'],task)
 assert n.channel(m.db)=='off' and not [t for t in todo() if t['status']=='pending']  # 没有任务启用通知：不提醒


async def test_old_cancelled_notifications_are_removed_12_20(env,monkeypatch):
 # issue #40：已取消的记录从不清理。满 30 天、没有任何发送痕迹的删掉；发过一部分的留作防重依据。
 m,task,c,p,record=env;old=time.time()-31*86400
 for ident,extra in (('gone',{}),('recent',{'updated_at':time.time()}),('partly',{'file_message_id':'om_1'}),('unsure',{'send_uncertain':True}),('waiting',{'status':'waiting_credentials'})):
  m.db.put(n.KIND,ident,{'id':ident,'task_id':'task1','kind':'todo','destination':'ou_x','source':ident,'todo_id':ident,'status':'cancelled','attempts':0,'created_at':old,'updated_at':old,'version':1,**extra})
 await n.tick(m)
 left={i['id'] for i in m.db.list(n.KIND)}
 assert 'gone' not in left and {'recent','partly','unsure','waiting'}<=left


async def test_notifications_rejected_again_and_again_raise_a_todo_until_delivered_12_22(env,monkeypatch):
 # 12-22 日报 issue #65、#67：飞书一直拒收，96 条通知每小时重试一次（最多一条 186 次）、连续 5 天，没有待办，管理员只能从日报里发现。
 from cloakup.attention import AttentionStore
 monkeypatch.setenv('LARK_APP_ID','cli_x');monkeypatch.setenv('LARK_APP_SECRET','s3cret')
 m,task,c,p,record=env;s=AttentionStore(m.db);n.enqueue(m)
 row=next(r for r in m.db.list(n.KIND) if r['kind']=='resume');row['app_id']='cli_x'
 todo=lambda:[t for t in s.reconcile([],[c]) if t['kind']=='notifications_rejected' and t['status']!='resolved']
 reject=lambda:n.DeliveryError('飞书拒绝请求，请检查应用权限与接收目标（code 20048）',retryable=True,rejected=True)
 for _ in range(n.REJECTED_TODO_AFTER):
  assert not todo()                                       # 偶尔一次不打扰
  n._process(m,Client((1,reject())),row)
 [t]=todo();assert '20048' in t['detail'] and '1 份简历' in t['detail'] and '高端岗位' in t['detail'] and '需要：' in t['detail'] and not t['manual_close']
 assert 'oc_group' not in t['detail'] and 'cli_x' not in t['detail']
 n._process(m,Client((1,n.DeliveryError('网络',retryable=True))),row);assert todo()   # 中间一次网络错误不算好了
 row.update(status='preparing');n._save(m.db,row);assert todo()                        # 正在重试时待办不闪断
 n._process(m,Client(),row);assert row['status']=='sent' and not todo()


async def test_network_errors_and_cancelled_items_do_not_raise_the_rejected_todo_12_22(env):
 from cloakup.attention import AttentionStore
 m,task,c,p,record=env;s=AttentionStore(m.db);n.enqueue(m)
 row=next(r for r in m.db.list(n.KIND) if r['kind']=='resume')
 for _ in range(6):n._process(m,Client((1,n.DeliveryError('网络',retryable=True))),row)
 kinds=lambda:[t['kind'] for t in s.reconcile([],[c]) if t['status']!='resolved']
 assert 'notifications_rejected' not in kinds()
 row.update(rejections=9,status='cancelled');n._save(m.db,row);assert 'notifications_rejected' not in kinds()


@pytest.mark.parametrize('code,rejected',[(230002,True),(99991672,True),(99991400,False)])
def test_only_real_rejections_are_marked_12_22(code,rejected):
 # 99991400 是限流，稍后自己会好。
 class Response:
  def __enter__(self):return self
  def __exit__(self,*a):return False
  def read(self,size):return json.dumps({'code':code}).encode()
 client=n.FeishuClient();client.opener=NS(open=lambda *a,**k:Response())
 with pytest.raises(n.DeliveryError) as e:client._post('https://open.feishu.cn/x',b'{}',{},message=True)
 assert e.value.rejected is rejected
