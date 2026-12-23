import copy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import pytest
from test_agent_workspace import setup
from cloakup import greeting_policy as gp

pytestmark=pytest.mark.usefixtures('no_jitter')

@pytest.fixture
def env(setup):
 lab,m,t,c=setup;c['job']['url']='https://www.zhipin.com/web/chat/job/edit?encryptId=job1';c['desired_greeting']='您好，想和您交流招聘顾问这个机会。';c['platform_greeting_text']='旧话术';m.cases.save(c);t['config']['greeting']=c['desired_greeting'];m.db.put('task',t['id'],t)
 m.checkpoint=AsyncMock();m.event=lambda *a:None
 return m,{},NS(),m.cases.load(c['id'])

def snapshot(text):return {'enabled':True,'open_editor':False,'rows':[{'title':'招聘顾问','text':text,'edit_path':'#edit'},{'title':'其他岗位','text':'其他话术'}]}

async def test_live_platform_match_repairs_stale_local_cache_without_writing(env,monkeypatch):
 m,j,s,c=env;read=AsyncMock(return_value=snapshot(c['desired_greeting']));sync=AsyncMock();monkeypatch.setattr(gp,'read_settings',read);monkeypatch.setattr(gp,'synchronize',sync)
 assert await gp.ensure(m,j,s,c)
 sync.assert_not_awaited();assert m.cases.load(c['id'])['platform_greeting_text']==c['desired_greeting']
 assert m.db.list('greeting_readiness')[0]['status']=='verified'

async def test_real_difference_syncs_only_current_job_and_reads_back(env,monkeypatch):
 m,j,s,c=env;monkeypatch.setattr(gp,'read_settings',AsyncMock(side_effect=[snapshot('旧话术'),snapshot(c['desired_greeting'])]))
 async def sync(session,title,text,before,guard,before_save):assert title=='招聘顾问';await guard();before_save()
 spy=AsyncMock(side_effect=sync);monkeypatch.setattr(gp,'synchronize',spy)
 assert await gp.ensure(m,j,s,c);assert spy.await_count==1
 state=m.db.list('greeting_readiness')[0];assert not state['save_uncertain'] and state['actual_text']==c['desired_greeting']

async def test_unknown_save_is_read_only_across_repeated_attempts(env,monkeypatch):
 m,j,s,c=env;monkeypatch.setattr(gp,'read_settings',AsyncMock(return_value=snapshot('旧话术')))
 async def uncertain(*args):args[-1]();raise TimeoutError()
 spy=AsyncMock(side_effect=uncertain);monkeypatch.setattr(gp,'synchronize',spy)
 assert await gp.ensure(m,j,s,c)
 for _ in range(2):
  record=m.db.list('greeting_readiness')[0];record['next_check_at']=0;m.db.put('greeting_readiness',record['id'],record)
  assert await gp.ensure(m,j,s,c)
 assert spy.await_count==1 and m.db.list('greeting_readiness')[0]['save_uncertain']
 monkeypatch.setattr(gp,'read_settings',AsyncMock(return_value=snapshot(c['desired_greeting'])));record=m.db.list('greeting_readiness')[0];record['next_check_at']=0;m.db.put('greeting_readiness',record['id'],record)
 assert await gp.ensure(m,j,s,c);assert not m.db.list('greeting_readiness')[0]['save_uncertain']

async def test_duplicate_job_rows_and_disabled_settings_never_write(env,monkeypatch):
 m,j,s,c=env;spy=AsyncMock();monkeypatch.setattr(gp,'synchronize',spy)
 for state in [dict(snapshot('旧'),enabled=False),dict(snapshot('旧'),rows=[{'title':'招聘顾问','text':'旧'}]*2)]:
  monkeypatch.setattr(gp,'read_settings',AsyncMock(return_value=state))
  for r in m.db.list('greeting_readiness'):r['next_check_at']=0;m.db.put('greeting_readiness',r['id'],r)
  assert await gp.ensure(m,j,s,c)
 spy.assert_not_awaited()

async def test_other_job_changes_fail_verification(env,monkeypatch):
 m,j,s,c=env;after=snapshot(c['desired_greeting']);after['rows'][1]['text']='被意外修改'
 monkeypatch.setattr(gp,'read_settings',AsyncMock(side_effect=[snapshot('旧'),after]));monkeypatch.setattr(gp,'synchronize',AsyncMock())
 assert await gp.ensure(m,j,s,c);assert m.db.list('greeting_readiness')[0]['status']=='unverified'
 assert m.cases.load(c['id'])['platform_greeting_text']=='旧话术'

async def test_failed_write_lets_first_contact_go_ahead_and_retries_later(env,monkeypatch):
 # 11-26 管理员决定：首聊话术照写不拦。写入或读回失败只记提示，首聊照常（候选人收到 BOSS 上现有的招呼语）；约 10 分钟后再试写入。
 m,j,s,c=env;events=[];m.event=lambda job,kind,text:events.append(text)
 read=AsyncMock(side_effect=gp.GreetingUnavailable('岗位设置页面尚未加载；未修改'));monkeypatch.setattr(gp,'read_settings',read)
 assert await gp.ensure(m,j,s,c)
 state=m.db.list('greeting_readiness')[0];assert state['status']=='unverified' and state['next_check_at']>0
 assert any('首聊照常' in e for e in events)
 assert await gp.ensure(m,j,s,c);assert read.await_count==1
 state['next_check_at']=0;m.db.put('greeting_readiness',state['id'],state)
 assert await gp.ensure(m,j,s,c);assert read.await_count==2

async def test_login_problems_still_stop_the_greeting_step(env,monkeypatch):
 m,j,s,c=env;monkeypatch.setattr(gp,'read_settings',AsyncMock(side_effect=gp.GreetingUnavailable('BOSS 已显示登录表单')))
 with pytest.raises(gp.GreetingUnavailable):await gp.ensure(m,j,s,c)

def test_parameter_rendering_is_per_job_and_rejects_unresolved_parameters():
 assert gp.render('您好，{{岗位名称}}',{'job':{'label':'岗位甲'}})=='您好，岗位甲'
 assert gp.render('您好，{{岗位名称}}',{'job':{'label':'岗位乙'}})=='您好，岗位乙'
 with pytest.raises(ValueError):gp.render('您好，{{未知参数}}',{'job':{'label':'岗位甲'}})
 with pytest.raises(Exception):gp.render('x'*100+'{{岗位名称}}',{'job':{'label':'岗位甲'}})

def test_greeting_todos_are_task_job_scoped_and_deduplicated(env):
 from cloakup.attention import AttentionStore
 m,j,s,c=env;t=m.definitions.list()[0];c['job_sourcing']['greeting']='您好';m.cases.save(c)
 ident=gp.key(t['id'],c['id']);m.db.put('greeting_readiness',ident,{'id':ident,'task_id':t['id'],'case_id':c['id'],'expected_hash':gp.stamp('您好'),'status':'blocked','reason':'未找到编辑控件'})
 inbox=AttentionStore(m.db);inbox.reconcile([],m.cases.list());inbox.reconcile([],m.cases.list());todos=[v for v in m.db.list('attention') if v['kind']=='greeting'];assert len(todos)==1 and todos[0]['task_id']==t['id']
 r=m.db.get('greeting_readiness',ident);r['status']='verified';m.db.put('greeting_readiness',ident,r);inbox.reconcile([],m.cases.list());assert m.db.get('attention',todos[0]['id'])['status']=='resolved'

def test_unwritten_greeting_is_a_reminder_and_withdrawn_jobs_raise_none(env):
 # 11-26：写入失败不再拦首聊，待办改为提醒“候选人会收到 BOSS 上现有的招呼语”；撤出首聊的岗位（FDE）不再挂话术待办。
 from cloakup.attention import AttentionStore
 m,j,s,c=env;t=m.definitions.list()[0];c['job_sourcing']['greeting']='您好';m.cases.save(c)
 ident=gp.key(t['id'],c['id']);m.db.put('greeting_readiness',ident,{'id':ident,'task_id':t['id'],'case_id':c['id'],'expected_hash':gp.stamp('您好'),'status':'unverified','reason':'岗位设置页面尚未加载；未修改'})
 inbox=AttentionStore(m.db);inbox.reconcile([],m.cases.list())
 todos=[v for v in m.db.list('attention') if v['kind']=='greeting' and v['status']!='resolved'];assert len(todos)==1
 assert todos[0]['title']=='首聊话术未能写入 BOSS' and 'BOSS 上该岗位现有的招呼语' in todos[0]['detail'] and '限制' not in todos[0]['detail']
 task=m.db.get('task',t['id']);task['config']['members']=[{'case_id':c['id'],'weight':1,'outreach':'withdrawn'}];m.db.put('task',t['id'],task)
 inbox.reconcile([],m.cases.list());assert m.db.get('attention',todos[0]['id'])['status']=='resolved'

async def test_one_job_block_does_not_stop_inboxes_or_next_job(env,monkeypatch):
 import asyncio
 from cloakup import autopilot as ap
 m,_,_,c=env;t=m.definitions.list()[0];other=copy.deepcopy(c);other['id']='other';other['job']['label']='岗位乙'
 store={c['id']:c,'other':other};calls=[]
 # 任务含两个岗位；每轮每个任务只开一批首聊，被阻断的岗位暂缓后，下一轮轮到另一个岗位。
 task=copy.deepcopy(t);task['config'].pop('members',None);task['config']['case_ids']=list(store);task['config'].setdefault('execution',{})['daily_new_limit']=20
 m.definitions=NS(get=lambda tid:task)
 m.cases=NS(load=lambda cid:copy.deepcopy(store[cid]),list=lambda:list(store.values()));m.account_execution=NS(members=lambda:[{'id':t['id'],'status':'running','case_ids':list(store)}],case_ids=lambda env=None:list(store),can_send=lambda _:True,begin_work=lambda _:None,finish_cycle=lambda _:None)
 m.persist=lambda _:None
 async def sync(manager,job,session,case):calls.append('inbox:'+case['id']);return 1
 async def contact(manager,job,session,case):
  calls.append('new:'+case['id'])
  if case['id']==c['id']:raise gp.GreetingUnavailable('测试话术差异')
  return 'contacted'
 job={'id':'run','params':{'new_contacts':True}}
 async def end(*a):
  if job.get('autopilot_cycle',0)>=2:raise asyncio.CancelledError()
 monkeypatch.setattr(ap,'sync_and_follow',sync);monkeypatch.setattr(ap,'first_contact',contact);monkeypatch.setattr(ap.asyncio,'sleep',end)
 # 每批提交次数在生产中随机抽取；此处固定取区间上限，只验证岗位阻断互不影响。
 monkeypatch.setattr(ap.random,'randint',lambda lo,hi:hi)
 with pytest.raises(asyncio.CancelledError):await ap.run_account_executor(m,job,NS())
 assert calls[:2]==['inbox:'+c['id'],'inbox:other']
 assert sorted(x for x in calls if x.startswith('new:'))==sorted(['new:'+c['id'],*(['new:other']*2)])  # 11-28 警告后降强度：每小时首聊最多 2 次
 assert m.db.list('greeting_readiness')[0]['status']=='blocked'

async def test_native_sync_checks_dialog_job_and_saves_once(monkeypatch):
 from cloakup import frame_actions
 monkeypatch.setattr(frame_actions,'click',AsyncMock())
 loc=NS(count=AsyncMock(return_value=1),click=AsyncMock());frame=NS(url=gp.GREETING_FRAME,locator=lambda _:loc)
 session=NS(page=NS(frames=[frame]),type_text=AsyncMock())
 async def act(kind,fn):assert kind=='click';return await fn()
 session._act=act
 monkeypatch.setattr(gp,'_frame_value',AsyncMock(side_effect=[['招聘顾问'],False]));monkeypatch.setattr(gp,'_find',AsyncMock(return_value=(NS(index=1,raw={'value':'新话术'}),None)));click=AsyncMock();monkeypatch.setattr(gp,'_click',click)
 guard=AsyncMock();saved=[]
 await gp.synchronize(session,'招聘顾问','新话术',snapshot('旧'),guard,lambda:saved.append(True))
 assert len(saved)==1 and session.type_text.await_count==1 and click.await_count==1
 assert click.await_args.args[1]=='保存'

async def test_wrong_dialog_job_never_types_or_saves(monkeypatch):
 from cloakup import frame_actions
 monkeypatch.setattr(frame_actions,'click',AsyncMock())
 loc=NS(count=AsyncMock(return_value=1),click=AsyncMock());session=NS(page=NS(frames=[NS(url=gp.GREETING_FRAME,locator=lambda _:loc)]),type_text=AsyncMock())
 async def act(kind,fn):return await fn()
 session._act=act;monkeypatch.setattr(gp,'_frame_value',AsyncMock(return_value=['其他岗位']));click=AsyncMock();monkeypatch.setattr(gp,'_click',click)
 with pytest.raises(gp.GreetingUnavailable):await gp.synchronize(session,'招聘顾问','新话术',snapshot('旧'),AsyncMock(),lambda:None)
 session.type_text.assert_not_awaited();click.assert_not_awaited()


async def test_settings_wait_for_job_rows_before_treating_the_job_as_missing(monkeypatch):
 # 11-24 15:44／15:57：重启后话术设置页的岗位列表还没画出来就读，读到 0 行，误判本岗位没有话术，
 # 转去“新增话术”又发现岗位已存在，只好暂停本岗位开聊 10 分钟。读岗位列表前先等它出现。
 rows=[{'title':'招聘顾问','text':'话术','edit_path':'#edit'}];reads=iter([[],[],rows])
 async def value(session,frag,expr):
  if expr==gp.READ_ROWS:return next(reads)
  return 'textarea' not in expr
 async def no_sleep(*a):pass
 monkeypatch.setattr(gp,'_frame_value',value);monkeypatch.setattr(gp.asyncio,'sleep',no_sleep)
 session=NS(page=NS(url=gp.GREETING_URL,frames=[NS(url='https://www.zhipin.com'+gp.GREETING_FRAME)]))
 assert (await gp.read_settings(session))['rows']==rows


async def test_settings_wait_for_the_job_tab_before_giving_up(monkeypatch):
 # 11-24 16:23：导航后 7 秒内页签还没画出来，立即判“无法唯一核实按岗位设置页签”，开聊白停 10 分钟。
 import cloakup.frame_actions as fa
 tabs=iter([None,None,'#tab']);clicked=[]
 rows=[{'title':'招聘顾问','text':'话术','edit_path':'#edit'}]
 async def value(session,frag,expr):
  if expr==gp.READ_ROWS:return rows
  if 'job-name' in expr:return bool(clicked)
  return 'textarea' not in expr
 async def text_control(page,frame,label):return next(tabs)
 async def click(session,frame,css):clicked.append(css)
 async def no_sleep(*a):pass
 monkeypatch.setattr(gp,'_frame_value',value);monkeypatch.setattr(gp.asyncio,'sleep',no_sleep)
 monkeypatch.setattr(fa,'text_control',text_control);monkeypatch.setattr(fa,'click',click)
 session=NS(page=NS(url=gp.GREETING_URL,frames=[NS(url='https://www.zhipin.com'+gp.GREETING_FRAME)]))
 assert (await gp.read_settings(session))['rows']==rows and clicked==['#tab']


def _dialog_session(monkeypatch,selected):
 from cloakup import frame_actions
 monkeypatch.setattr(frame_actions,'click',AsyncMock())
 loc=NS(count=AsyncMock(return_value=1),click=AsyncMock());session=NS(page=NS(frames=[NS(url=gp.GREETING_FRAME,locator=lambda _:loc)]),type_text=AsyncMock())
 async def act(kind,fn):return await fn()
 session._act=act
 monkeypatch.setattr(gp,'_frame_value',AsyncMock(side_effect=[selected,False]));monkeypatch.setattr(gp,'_find',AsyncMock(return_value=(NS(index=1,raw={'value':'新话术'}),None)))
 click=AsyncMock();monkeypatch.setattr(gp,'_click',click)
 return session,click


async def test_dialog_label_with_city_after_the_title_still_counts_as_this_job(monkeypatch):
 # 11-25 18:24 FDE交付工程师：平台上还没有本岗位话术，新增窗口里选中的岗位文字带城市、薪资，与岗位名全等比较失败；未输入、未保存。
 session,click=_dialog_session(monkeypatch,['招聘顾问\n武汉 15-25K'])
 await gp.synchronize(session,'招聘顾问','新话术',snapshot('旧'),AsyncMock(),lambda:None)
 assert session.type_text.await_count==1 and click.await_args.args[1]=='保存'


@pytest.mark.parametrize('selected',[['招聘顾问助理'],['招聘顾问 武汉','运营专员 杭州'],[]])
async def test_dialog_job_check_still_rejects_other_or_ambiguous_jobs_and_says_what_it_saw(monkeypatch,selected):
 session,click=_dialog_session(monkeypatch,selected)
 with pytest.raises(gp.GreetingUnavailable) as err:await gp.synchronize(session,'招聘顾问','新话术',snapshot('旧'),AsyncMock(),lambda:None)
 session.type_text.assert_not_awaited();click.assert_not_awaited()
 assert '编辑窗口未唯一核实当前岗位' in str(err.value) and ('选中 %d 个' % len(selected)) in str(err.value)

async def test_boss_greeting_rotates_by_day_through_the_settings_write_12_09(env,monkeypatch):
 # 12-09 管理员：BOSS 招呼语也要轮换。BOSS 的招呼语是平台上每个职位预设的一句、由平台发出，所以按天换：岗位有备用招呼语时，
 # 每天在主句和备用句里随机取一句，首聊前照旧走“读设置 → 不一致就改写 → 读回核对”，一天最多改写一次；没有备用句的岗位与原来一字不差。
 import cloakup.job_sourcing as js
 m,j,s,c=env;main=c['desired_greeting'];base=1796800000.0
 assert js.todays_greeting(c,base)==main
 c.setdefault('job_sourcing',{})[js.ALTERNATES]=['备用一句','备用二句'];m.cases.save(c);c=m.cases.load(c['id'])
 month=[js.todays_greeting(c,base+86400*i) for i in range(30)]   # 每天随机取一句（不按固定顺序），同一天不变
 assert set(month)=={main,'备用一句','备用二句'} and js.todays_greeting(c,base)==js.todays_greeting(c,base+3600)
 assert js.todays_greeting({**c,'platform':'liepin'},base)==main   # 猎聘按候选人选（autopilot.pick_greeting），不按天
 today=js.todays_greeting(c);monkeypatch.setattr(gp,'read_settings',AsyncMock(side_effect=[snapshot(main if today!=main else '备用一句'),snapshot(today)]))
 wrote=[]
 async def sync(session,title,text,before,guard,before_save):wrote.append(text);await guard();before_save()
 monkeypatch.setattr(gp,'synchronize',sync)
 assert await gp.ensure(m,j,s,c) and wrote==[today]
 state=m.db.list('greeting_readiness')[0]
 assert state['status']=='verified' and state['expected_text']==today and m.cases.load(c['id'])['platform_greeting_text']==today


async def test_missing_edit_control_logs_the_row_control_shapes_12_20(monkeypatch):
 # 12-20 本机现场：BOSS 新版招呼语页（set_v2）行右侧的编辑入口是无文字的图标，认不出；不点任何控件，记下控件结构（不含文字）供对照。
 shapes=[{'tag':'i','classes':'icon-x','in_row':False,'w':16,'h':16,'text_len':0,'attrs':[],'children':0}]
 before={'enabled':True,'open_editor':False,'rows':[{'title':'招聘顾问','text':'旧','edit_path':None,'control_labels':[],'control_shapes':shapes}]}
 logged=[];monkeypatch.setattr('cloakup.logbook.log',lambda _category,**kw:logged.append(kw))
 click=AsyncMock();monkeypatch.setattr(gp,'_click',click)
 with pytest.raises(gp.GreetingUnavailable,match='唯一的编辑控件'):await gp.synchronize(NS(page=NS(frames=[])),'招聘顾问','新话术',before,AsyncMock(),lambda:None)
 click.assert_not_awaited()
 assert logged==[{'type':'greeting_controls','step':'edit_missing','actor':'executor','platform':'boss','labels':0,'shapes':shapes}]


def _greeting_page(*jobs,icons='<div class="popover"><i class="iboss-edit"></i></div><div class="popover"><i class="iboss-delete"></i></div>',extra=''):
 # 12-23 现场结构（greeting_controls 日志）：编辑、删除图标与 .job-content 并列在同一条里，不在行内；没有文字、没有 title。
 item=lambda title:'<div class="item"><div class="job-content"><div class="job-name"><span class="text-ellipsis">'+title+'</span></div><div class="job-greeting">你好</div></div><div class="ops">'+icons+'</div></div>'
 return '<html><body>'+extra+'<div class="list">'+''.join(item(j) for j in jobs)+'</div></body></html>'


def _rows(html):
 from tests.liepin_dom import run
 # 假 DOM 不支持 :nth-of-type，这里用临时 id 让脚本生成的路径可以直接对照点到的是哪个控件。
 return run('setup(V.html,V.url);globalThis.CSS={escape:s=>s};let n=0;for(const e of document.querySelectorAll("i")){const id=e.getAttribute("class")+"-"+(++n);e.attrs.id=id;e.id=id}'
            'return eval(V.js).map(r=>({title:r.title,edit_path:r.edit_path}));',html=html,js=gp.READ_ROWS,url='https://www.zhipin.com/web/frame/info/set/greeting')


def test_edit_icon_beside_the_row_is_found_and_never_the_delete_icon_12_23():
 # 12-21 起每天 5–7 次“未找到本岗位唯一的编辑控件”：新版图标是 i.iboss-edit，且在行外。每行各认自己的，删除图标永不选。
 assert _rows(_greeting_page('甲岗位','乙岗位'))==[{'title':'甲岗位','edit_path':'#iboss-edit-1'},{'title':'乙岗位','edit_path':'#iboss-edit-3'}]
 assert _rows(_greeting_page('甲岗位'))==[{'title':'甲岗位','edit_path':'#iboss-edit-1'}]


def test_edit_icon_is_refused_when_missing_ambiguous_or_outside_the_item_12_23():
 # 只有删除图标、一条里两个编辑图标：不选。只有一个岗位时也不能一路找到页面别处（如通用招呼语）的编辑图标。
 assert _rows(_greeting_page('甲岗位',icons='<i class="iboss-delete"></i>'))[0]['edit_path'] is None
 assert _rows(_greeting_page('甲岗位',icons='<i class="iboss-edit"></i><i class="iboss-edit"></i>'))[0]['edit_path'] is None
 assert _rows(_greeting_page('甲岗位',icons='',extra='<div class="greeting-header"><span class="ui-switch ui-switch-checked"></span></div><div class="common"><i class="iboss-edit"></i></div>'))[0]['edit_path'] is None
