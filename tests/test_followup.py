from datetime import datetime
from zoneinfo import ZoneInfo
from cloakup.followup import evaluate,render

NOW=datetime(2026,11,16,10,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
HOUR=3600
# 体验底线：未读不追；已读至少 72 小时（1.0～1.3 倍稳定取值，即 72～93.6 小时）；
# 从未回复最多追 1 次，回复过后沉默最多追 2 次；主动追聊只在 9–20 点。
def setup(status='read',age=100,pid='p',inbox=None):
 c={'execution':{'nudge_enabled':True},'autonomy':{'max_messages_per_candidate_day':6}}
 p={'id':pid,'status':'waiting_reply','inbox':inbox or [],'resumes':[],'outbox':[{'id':'initial','status':'sent','approval_actor':'automation','sent_at':NOW-age*HOUR,'claimed_at':NOW-age*HOUR,'text':'岗位问候','receipt':{'delivery_status':status,'message_id':'m'}}]}
 return c,p

def nudge(p,n,anchor='initial',age=50,status='read'):
 p['outbox'].append({'id':'n%d'%n,'status':'sent','approval_actor':'automation','sent_at':NOW-age*HOUR,'claimed_at':NOW-age*HOUR,'text':'追聊','decision':{'nudge':True,'nudge_anchor':anchor},'receipt':{'delivery_status':status}})

def test_unread_message_is_never_chased_and_expires_after_a_week():
 # 11-22 15:31 送达未读，11-23 18:27 又追了一条：对方还没看到上一条时不再追。
 c,p=setup(status='delivered',age=30);s=evaluate(c,p,NOW)
 assert s['state']=='waiting_read' and not s['due']
 c,p=setup(status='delivered',age=167);assert evaluate(c,p,NOW)['state']=='waiting_read'
 c,p=setup(status='delivered',age=169);s=evaluate(c,p,NOW);assert s['state']=='exhausted' and s['why']=='unread_expired'

def test_read_message_waits_at_least_three_days_even_if_config_says_less():
 c,p=setup(age=71);c['execution']['nudge_read_hours']=24
 assert not evaluate(c,p,NOW)['due']
 due=[evaluate(*setup(pid='p%d'%i,age=10),NOW)['due_at'] for i in range(20)]
 sent=NOW-10*HOUR
 assert all(sent+72*HOUR<=d<=sent+93.6*HOUR for d in due) and len(set(due))>10
 c,p=setup(age=94);assert evaluate(c,p,NOW)['due']
 p['outbox'][0]['receipt']['read_at']=NOW-HOUR;assert not evaluate(c,p,NOW)['due']

def test_no_reply_candidate_gets_at_most_one_follow_up():
 c,p=setup(age=300);c['execution']['nudge_max_attempts']=3
 assert evaluate(c,p,NOW)['max_attempts']==1
 nudge(p,0,age=200)
 s=evaluate(c,p,NOW);assert s['state']=='exhausted' and s['attempts']==1

def test_replied_candidate_gets_at_most_two_and_new_reply_resets_count():
 # 11-30 管理员：近一周没有沟通就放弃追聊，原来 300～400 小时前的时间线改到 7 天以内，次数上限的判断不变。
 inbox=[{'external_id':'r1','text':'在的','observed_at':NOW-160*HOUR}]
 c,p=setup(age=150,inbox=inbox);c['execution']['nudge_max_attempts']=3
 s=evaluate(c,p,NOW);assert s['due'] and s['max_attempts']==2
 nudge(p,0,anchor='r1',age=120);nudge(p,1,anchor='r1',age=90)
 s=evaluate(c,p,NOW);assert s['state']=='exhausted' and s['attempts']==2
 p['inbox'].append({'external_id':'new','text':'感兴趣','observed_at':NOW})
 s=evaluate(c,p,NOW);assert s['attempts']==0 and s['state']=='reply_waiting'

def test_no_unknown_receipt_spam_or_night_nudge_even_if_config_allows_it():
 c,p=setup();p['outbox'][0]['status']='delivery_unknown';assert not evaluate(c,p,NOW)['due']
 c,p=setup();p['inbox']=[{'external_id':'r','text':'不考虑，请别联系'}];assert not evaluate(c,p,NOW)['due']
 # 11-18 23:08 的追聊：执行时段放到深夜、追聊时段被改成 0–24 点时也只在 9–20 点发。
 for hour in (23,8,20):
  c,p=setup();c['execution'].update(nudge_start_hour=0,nudge_end_hour=24)
  at=datetime(2026,11,16,hour,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
  assert evaluate(c,p,at)['state']=='outside_hours'
 c,p=setup();p['resumes']=['file'];assert evaluate(c,p,NOW)['state']=='closed'

def test_follow_up_text_fits_the_conversation():
 from cloakup.followup import INITIAL_NUDGE_TEXTS
 c,p=setup();s=evaluate(c,p,NOW);text,_=render(c,p,'remind_resume',s)
 assert text in INITIAL_NUDGE_TEXTS and '联系方式' not in text
 inbox=[{'external_id':'r1','text':'在的','observed_at':NOW-400*HOUR}]
 c,p=setup(age=300,inbox=inbox);s=evaluate(c,p,NOW)
 text,_=render(c,p,'remind_resume',s);assert '最新版简历' in text
 s['attempts']=1;text,_=render(c,p,'remind_resume',s);assert '最后' in text and '不再主动打扰' in text

def test_saved_task_config_is_clamped_to_the_floor():
 from cloakup.followup import limits
 assert limits({'nudge_read_hours':24,'nudge_max_attempts':3,'nudge_start_hour':0,'nudge_end_hour':24}) == {
  'nudge_read_hours':72,'nudge_max_attempts':2,'nudge_start_hour':9,'nudge_end_hour':20}
 assert limits({'nudge_read_hours':120,'nudge_max_attempts':1,'nudge_start_hour':10,'nudge_end_hour':18})['nudge_read_hours']==120

def test_same_fact_correction_not_repeated_for_cosmetic_context_changes():
 from cloakup.followup import correction_key
 a={'source':'compensation_policy','sources':[{'text':'已确认薪酬结构'}],'text':'完整结构说明'}
 b={**a,'text':'已介绍过结构后的简短说明'}
 assert correction_key(a)==correction_key(b)
 assert correction_key(a)!=correction_key({**a,'sources':[{'text':'管理员更新后的结构'}]})


def test_old_wrong_compensation_reply_gets_one_prefixed_correction():
 # 11-15 候选人 22 问“底薪、提成是如何的？”，只回了“需顾问核实”；现在按已确认结构补充回答。
 faq={'question':'薪资福利是什么样的','answer':'薪酬采用固定底薪＋绩效工资＋提成的结构，整体方案合理、有竞争力，具体安排可以进一步详聊。','enabled':True,'variants':[]}
 c,p=setup(inbox=[{'external_id':'q','text':'底薪、提成是如何的？','observed_at':NOW-101*HOUR}])
 c['faq']=[faq]
 p['outbox'][0].update(text='谢谢回复。具体条件需要顾问进一步核实。',decision={'reply_id':'q'})
 s=evaluate(c,p,NOW);assert s['due'] and 'clarify_previous' in s['variants']
 text,key=render(c,p,'clarify_previous',s)
 assert text.startswith('补充回复您之前的问题：') and '固定底薪＋绩效工资＋提成' in text
 p['outbox'].append({'id':'fix','status':'sent','approval_actor':'automation','sent_at':NOW,'claimed_at':NOW,'text':text,
                     'decision':{'nudge':True,'nudge_anchor':'q','nudge_variant':'clarify_previous','nudge_correction_hash':key},'receipt':{'delivery_status':'read'}})
 assert 'clarify_previous' not in evaluate(c,p,NOW+100*HOUR)['variants']


import pytest


@pytest.mark.real_limits
def test_followup_is_also_limited_by_the_boss_window_ceiling():
 # 11-28 警告后降强度：追聊自己的 9–20 点规则照旧，另外还要落在执行时段上限内（工作日 9:30–12:00、13:30–18:00）：周一 19 点、周六 10 点都不追。
 wide={'enabled':True,'timezone':'Asia/Shanghai','weekdays':[0,1,2,3,4,5,6],'windows':[{'start':'09:00','end':'23:30'}]}
 def state(day,hour):
  at=datetime(2026,11,day,hour,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
  c={'execution':{'nudge_enabled':True},'autonomy':{'max_messages_per_candidate_day':6},'task_policy':{'schedule':wide}}
  p={'id':'p','status':'waiting_reply','inbox':[],'resumes':[],'outbox':[{'id':'initial','status':'sent','approval_actor':'automation','sent_at':at-100*HOUR,'claimed_at':at-100*HOUR,'text':'岗位问候','receipt':{'delivery_status':'read','message_id':'m'}}]}
  return evaluate(c,p,at)
 # 12-05 起上限每天 9:30–12:00、13:30–20:00：周一 19 点、周六 10 点可以追，12:30、20 点不追（追聊自己的 9–20 点同样挡 20 点）。
 assert state(16,15)['state']!='outside_hours' and state(16,19)['state']!='outside_hours' and state(21,10)['state']!='outside_hours'
 assert state(16,12)['state']=='outside_hours' and state(16,20)['state']=='outside_hours'


def test_follow_up_is_abandoned_after_a_week_without_contact():
 # 11-30 管理员：追聊到时已超过 7 天没有任何收发消息，就放弃这次追聊（不再为它滚动查找、打开会话）。已结束的照旧是已结束。
 from cloakup.followup import contact_stale,last_contact_at
 inbox=[{'external_id':'r1','text':'在的','observed_at':NOW-200*HOUR}]
 c,p=setup(age=210,inbox=inbox)
 s=evaluate(c,p,NOW);assert s['state']=='stale' and not s['due'] and s['why']=='no_contact_7d'
 assert contact_stale(p,NOW) and last_contact_at(p)==NOW-200*HOUR
 c,p=setup(age=160);assert not contact_stale(p,NOW) and evaluate(c,p,NOW)['due']
 c,p=setup(age=200);nudge(p,0,age=180);assert evaluate(c,p,NOW)['state']=='exhausted'
 assert not contact_stale({'inbox':[],'outbox':[]},NOW)
 assert not contact_stale({'outbox':[{'status':'draft','created_at':NOW-900*HOUR}]},NOW)

def test_admin_on_behalf_first_contact_is_a_nudge_anchor_like_an_automated_one():
 # 12-02 猎聘第 3b 批 Task 6：管理员按系统记录代点、系统已在会话里对上的首聊（admin_on_behalf），会话归系统：追聊规则与系统发出的首聊相同；
 # 别的发出方（管理员自己发的）仍不作为追聊起点。体验底线不变：未读不追、已读后 72 小时、无回复最多 1 次。
 c,p=setup(age=94);p['outbox'][0]['approval_actor']='admin_on_behalf';p['outbox'][0].pop('claimed_at')
 s=evaluate(c,p,NOW);assert s['due'] and s['anchor']=='initial' and s['max_attempts']==1
 c,p=setup(age=71);p['outbox'][0]['approval_actor']='admin_on_behalf';assert not evaluate(c,p,NOW)['due']
 c,p=setup(status='delivered',age=30);p['outbox'][0]['approval_actor']='admin_on_behalf';assert evaluate(c,p,NOW)['state']=='waiting_read'
 c,p=setup(age=94);p['outbox'][0]['approval_actor']='admin';assert evaluate(c,p,NOW)['state']=='no_verified_send'


def test_initial_nudge_text_rotates_stably_per_candidate_12_11():
 # 12-11 猎聘现场：38 条主动追聊一字不差。三句里按候选人稳定选一句；都要简历、都不含联系方式，也都给对方台阶。
 from cloakup.followup import INITIAL_NUDGE_TEXTS
 from cloakup.contact_filter import find
 assert len(INITIAL_NUDGE_TEXTS)==3 and all('简历' in t and not find(t) for t in INITIAL_NUDGE_TEXTS)
 seen=set()
 for i in range(30):
  c,p=setup(pid='p%d'%i);c['id']='case';s=evaluate(c,p,NOW)
  first,_=render(c,p,'remind_resume',s);again,_=render(c,p,'remind_resume',s)
  assert first==again;seen.add(first)
 assert seen==set(INITIAL_NUDGE_TEXTS)


@pytest.mark.real_limits
def test_chase_pace_caps_hour_day_and_spacing_per_platform_12_11(monkeypatch):
 # 12-11 猎聘现场：11:02–11:15 连发 13 条追聊。账号级：每小时、每天上限，两条之间至少 6–15 分钟。
 import cloakup.followup as F
 monkeypatch.setattr(F,'CHASE_DAY_SPREAD',None)
 assert F.chase_pace([],'liepin',NOW)['allowed']
 r=F.chase_pace([NOW-60],'liepin',NOW);assert not r['allowed'] and r['why']=='gap' and NOW-60+360<=r['next_at']<=NOW-60+900
 assert F.chase_pace([NOW-901],'liepin',NOW)['allowed']
 hour=[NOW-3500,NOW-2700,NOW-1800,NOW-950]
 r=F.chase_pace(hour,'liepin',NOW);assert r['why']=='hour_cap' and r['next_at']==NOW-3500+3600
 assert F.chase_pace(hour[:3],'liepin',NOW)['allowed']
 assert F.chase_pace(hour[:3],'boss',NOW)['why']=='hour_cap'  # BOSS 每小时 3 条
 day=[NOW-HOUR*k for k in range(2,22)]  # 当天 20 条（NOW 是 10 点，往前推到前一天的也不算今天）
 today=[t for t in day if datetime.fromtimestamp(t,ZoneInfo('Asia/Shanghai')).date()==datetime.fromtimestamp(NOW,ZoneInfo('Asia/Shanghai')).date()]
 assert F.chase_pace(today,'liepin',NOW)['allowed']==(len(today)<20)
 many=[NOW-1000-i for i in range(10)];monkeypatch.setattr(F,'CHASE_LIMITS',{'boss':(99,10)})
 assert F.chase_pace(many,'boss',NOW)['why']=='day_cap'
 assert F.chase_pace(many,'other',NOW)['allowed']  # 没有设置的平台不限


@pytest.mark.real_limits
def test_chase_daily_cap_takes_85_to_100_percent_stably_12_11():
 import cloakup.followup as F
 caps=set()
 for d in range(40):
  at=NOW+d*86400;n=0
  while F.chase_pace([at-HOUR*5-k for k in range(n)],'liepin',at)['why']!='day_cap' and n<30:n+=1
  caps.add(n)
 assert caps<=set(range(17,21)) and len(caps)>1


def test_chase_times_only_counts_nudges_on_the_platform_12_11():
 from cloakup.followup import chase_times
 import time
 now=time.time()
 m=lambda nudge,status='sent',at=now-60:{'status':status,'claimed_at':at,'decision':{'nudge':True} if nudge else {}}
 cases=[{'platform':'liepin','candidates':{'a':{'outbox':[m(True),m(False),m(True,'aborted'),m(True,at=now-3*86400)]}}},
        {'candidates':{'b':{'outbox':[m(True)]}}}]
 assert len(chase_times(cases,'liepin'))==1 and len(chase_times(cases,'boss'))==1
