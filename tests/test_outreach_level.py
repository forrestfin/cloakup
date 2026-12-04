import copy

import pytest

from cloakup import outreach_level


class FakeDb:
    """内存假库：get 找不到抛 FileNotFoundError，与 storage.Database 一致。"""
    def __init__(self):self.docs={};self.puts=0
    def get(self,kind,key):
        if (kind,key) not in self.docs:raise FileNotFoundError(f'未找到 {kind} 记录')
        return copy.deepcopy(self.docs[(kind,key)])
    def put(self,kind,key,payload,*,expected=None,history=False):
        self.docs[(kind,key)]=copy.deepcopy(payload);self.puts+=1


@pytest.fixture
def db():return FakeDb()


@pytest.fixture
def logs(monkeypatch):
    seen=[]
    monkeypatch.setattr(outreach_level,'log',lambda category,**fields:seen.append((category,fields)))
    return seen


def _facts(**over):
    return {'risk':False,'paused':False,'unknown':0,'sent':2,'prev_unknown':0,**over}


def _at(db,level,**extra):
    db.put('outreach_level','liepin',{'level':level,'locked':False,'since_day':'2026-12-01','last_evaluated_day':'','history':[],**extra})


def test_liepin_starts_at_one(db):
    assert outreach_level.current(db,'liepin')==1
    lv=outreach_level.limits(db,'liepin');assert (lv.daily,lv.hourly,lv.views,lv.batch_reviews,lv.batch_gap,lv.actions_hour,lv.actions_day,lv.navigations_hour)==(5,2,24,3,900,40,250,6)
    assert db.puts==0   # 只读不落库


def test_level_five_matches_the_platform_quota(db):
    assert outreach_level.LEVELS['liepin'][4].daily==50 and [l.daily for l in outreach_level.LEVELS['liepin']]==[5,10,20,35,50]


@pytest.mark.real_limits   # 12-03 BOSS 第 1 级页面操作的真实值 60／350
def test_level_table_is_the_design_table_verbatim():
    # 12-02 设计 6.2：猎聘整张表原样；12-03 管理员：BOSS 首聊提到每天 20，分级快升 8 → 12 → 20。
    assert sorted(outreach_level.LEVELS)==['boss','liepin']
    assert [tuple(l) for l in outreach_level.LEVELS['liepin']]==[
        (5,2,24,3,900,40,250,6),(10,3,30,3,900,50,300,6),(20,5,60,4,720,80,450,8),(35,8,105,6,600,110,600,10),(50,11,150,6,480,140,750,12)]
    assert [tuple(l) for l in outreach_level.LEVELS['boss']]==[(8,2,24,3,900,60,350,6),(12,3,36,3,900,60,350,6),(20,5,60,4,720,80,450,8)]


@pytest.mark.real_limits   # 看真实的每批审阅份数区间（conftest 默认把它钉成上限）
def test_boss_level_one_is_exactly_the_old_fixed_limits(db):
    # 12-03：BOSS 第 1 级的首聊各项与分级之前的固定上限一字不差（每天 8、每小时 2、看资料 24、每批 1–3 份、间隔约 15 分钟、整页跳转 6）；页面操作当天另提到 60／350。
    from cloakup import autopilot, job_quota
    from cloakup.config import PacingConfig
    lv=outreach_level.limits(db,'boss');assert outreach_level.current(db,'boss')==1 and db.puts==0
    assert (lv.daily,lv.hourly,lv.views)==(job_quota.ACCOUNT_DAILY_CAP,job_quota.HOURLY_CAP_MAX,job_quota.PROFILE_VIEW_CAP)
    assert (1,lv.batch_reviews)==autopilot.FIRST_CONTACT_REVIEWS_PER_BATCH and lv.batch_gap==autopilot.OUTREACH_BATCH_GAP
    # 12-03 管理员（回复积压）：BOSS 页面操作每小时 40 → 60、每天 250 → 350（与 L2 相同）；整页跳转仍是每小时 6。
    cfg=PacingConfig();assert (lv.actions_hour,lv.actions_day,lv.navigations_hour)==(60,350,cfg.max_navigations_per_hour)


def test_boss_top_level_is_the_platform_quota_of_twenty(db):
    assert outreach_level.LEVELS['boss'][-1].daily==20 and outreach_level.LEVELS['boss'][-1]==outreach_level.LEVELS['liepin'][2]
    db.put('outreach_level','boss',{'level':3,'locked':False,'since_day':'2026-12-05','last_evaluated_day':'2026-12-05','history':[]})
    assert outreach_level.evaluate(db,'boss','2026-12-08',_facts())=={'from':3,'to':3,'reason':'clean_day'}   # 到顶不再升
    with pytest.raises(ValueError,match='级别只能在 1 到 3 之间，且不能调高'):outreach_level.set_level(db,'boss',4,None)


def test_boss_clean_days_promote_8_12_20(db):
    seen=[outreach_level.limits(db,'boss').daily]
    for day in ('2026-12-04','2026-12-05'):outreach_level.evaluate(db,'boss',day,_facts());seen.append(outreach_level.limits(db,'boss').daily)
    assert seen==[8,12,20]
    outreach_level.reset(db,'boss','platform_risk');assert outreach_level.limits(db,'boss').daily==8


def test_limits_follow_the_stored_level(db):
    _at(db,3)
    assert outreach_level.current(db,'liepin')==3 and outreach_level.limits(db,'liepin')==outreach_level.LEVELS['liepin'][2]


def test_clean_day_promotes_once(db,logs):
    f={'risk':False,'paused':False,'unknown':1,'sent':3,'prev_unknown':0}
    assert outreach_level.evaluate(db,'liepin','2026-12-03',f)=={'from':1,'to':2,'reason':'clean_day'}
    puts=db.puts
    assert outreach_level.evaluate(db,'liepin','2026-12-03',f)['to']==2   # 12-02 Review Focus 5：同一天重复评不再升
    assert db.puts==puts and len(logs)==1
    doc=db.get('outreach_level','liepin')
    assert (doc['level'],doc['locked'],doc['since_day'],doc['last_evaluated_day'])==(2,False,'2026-12-03','2026-12-03')
    assert doc['history']==[{'day':'2026-12-03','from':1,'to':2,'reason':'clean_day'}]
    cat,fields=logs[0]
    assert cat=='state' and fields['type']=='outreach_level' and fields['platform']=='liepin' and fields['actor']=='system' and fields['reason']=='clean_day'
    assert outreach_level.evaluate(db,'liepin','2026-12-04',f)['to']==3


def test_promotion_stops_at_level_five(db):
    _at(db,5)
    r=outreach_level.evaluate(db,'liepin','2026-12-03',_facts())
    assert (r['from'],r['to'])==(5,5) and outreach_level.current(db,'liepin')==5


def test_day_without_outreach_keeps_level(db):
    assert outreach_level.evaluate(db,'liepin','2026-12-03',{'risk':False,'paused':False,'unknown':0,'sent':0,'prev_unknown':0})=={'from':1,'to':1,'reason':'no_outreach'}
    assert db.get('outreach_level','liepin')['last_evaluated_day']=='2026-12-03'


def test_two_days_of_unknown_receipts_demote(db):
    outreach_level.evaluate(db,'liepin','2026-12-03',{'risk':False,'paused':False,'unknown':0,'sent':2,'prev_unknown':0})
    assert outreach_level.evaluate(db,'liepin','2026-12-04',{'risk':False,'paused':False,'unknown':2,'sent':2,'prev_unknown':2})=={'from':2,'to':1,'reason':'delivery_unknown_two_days'}
    # 下限 1：再来一天也不低于 1
    r=outreach_level.evaluate(db,'liepin','2026-12-05',_facts(unknown=3,prev_unknown=2))
    assert (r['from'],r['to'],r['reason'])==(1,1,'delivery_unknown_two_days')


def test_two_days_of_unknown_receipts_demote_even_when_locked(db):
    _at(db,4,locked=True)
    assert outreach_level.evaluate(db,'liepin','2026-12-03',_facts(unknown=2,prev_unknown=2))['to']==3
    assert db.get('outreach_level','liepin')['locked'] is True


def test_one_day_of_unknown_receipts_keeps_level(db):
    _at(db,3)
    assert outreach_level.evaluate(db,'liepin','2026-12-03',_facts(unknown=2,prev_unknown=1))=={'from':3,'to':3,'reason':'delivery_unknown'}


def test_risk_or_pause_or_lock_blocks_promotion_and_reset_returns_to_one(db,logs):
    _at(db,3)
    assert outreach_level.evaluate(db,'liepin','2026-12-03',_facts(risk=True))=={'from':3,'to':3,'reason':'risk_notice'}
    assert outreach_level.evaluate(db,'liepin','2026-12-04',_facts(paused=True))=={'from':3,'to':3,'reason':'paused'}
    outreach_level.set_level(db,'liepin',None,True)
    assert outreach_level.evaluate(db,'liepin','2026-12-05',_facts())=={'from':3,'to':3,'reason':'locked'}
    assert outreach_level.current(db,'liepin')==3
    logs.clear()
    assert outreach_level.reset(db,'liepin','platform_risk') is None
    doc=db.get('outreach_level','liepin')
    assert doc['level']==1 and doc['locked'] is True and doc['history'][-1]['from']==3 and doc['history'][-1]['to']==1 and doc['history'][-1]['reason']=='platform_risk'
    assert logs==[('state',{'type':'outreach_level','platform':'liepin','actor':'system','reason':'platform_risk','from_level':3,'to_level':1})]
    # 风险当天评估不会把刚退回的级别再升上去
    assert outreach_level.evaluate(db,'liepin','2026-12-06',_facts(risk=True))['to']==1


def test_risk_takes_priority_over_other_facts(db):
    _at(db,3)
    assert outreach_level.evaluate(db,'liepin','2026-12-03',_facts(risk=True,unknown=2,prev_unknown=2,sent=0))['reason']=='risk_notice'


def test_admin_can_only_lower_or_lock(db,logs):
    with pytest.raises(ValueError):outreach_level.set_level(db,'liepin',3,None)
    _at(db,4)
    for bad in (5,0,6,-1,True,'2'):
        with pytest.raises(ValueError,match='级别只能在 1 到 5 之间，且不能调高'):outreach_level.set_level(db,'liepin',bad,None)
    assert outreach_level.current(db,'liepin')==4 and not logs
    doc=outreach_level.set_level(db,'liepin',2,None)
    assert doc==db.get('outreach_level','liepin') and doc['level']==2 and doc['locked'] is False and doc['history'][-1]['from']==4 and doc['history'][-1]['to']==2
    assert logs[-1][1]['actor']=='admin' and logs[-1][1]['type']=='outreach_level'
    doc=outreach_level.set_level(db,'liepin',None,True)
    assert doc['level']==2 and doc['locked'] is True
    doc=outreach_level.set_level(db,'liepin',2,False)   # 同级允许，解锁
    assert doc['level']==2 and doc['locked'] is False
    assert outreach_level.set_level(db,'liepin',None,None)==doc


def test_platform_without_table_cannot_be_changed(db):
    assert outreach_level.current(db,'other') is None and outreach_level.limits(db,'other') is None
    for call in (lambda:outreach_level.evaluate(db,'other','2026-12-03',_facts()),lambda:outreach_level.reset(db,'other','x'),lambda:outreach_level.set_level(db,'other',1,None)):
        with pytest.raises(ValueError):call()
    assert db.puts==0


def test_history_keeps_the_newest_thirty(db):
    _at(db,5,history=[{'day':'d%d'%i,'from':1,'to':1,'reason':'x'} for i in range(30)])
    outreach_level.reset(db,'liepin','platform_risk')
    h=db.get('outreach_level','liepin')['history']
    assert len(h)==30 and h[0]['day']=='d1' and h[-1]['reason']=='platform_risk'


# ---- 12-02 第 3b 批 Task 7：Task 1 评审留下的几处收尾 ----
class RevDb(FakeDb):
    """带修订号的假库：put 的 expected 对不上就抛 ValueError（与 storage.Database 一致）；before_put 用来在“读出之后、写回之前”插进另一方的写入。"""
    def __init__(self):super().__init__();self.revs={};self.before_put=None
    def revision(self,kind,key):return self.revs.get((kind,key),0)
    def put(self,kind,key,payload,*,expected=None,history=False):
        hook,self.before_put=self.before_put,None
        if hook:hook()
        if expected is not None and self.revs.get((kind,key),0)!=expected:raise ValueError('配置已被其他操作修改，请刷新后再保存')
        super().put(kind,key,payload);self.revs[(kind,key)]=self.revs.get((kind,key),0)+1


def test_a_day_not_later_than_the_last_evaluated_day_is_already_evaluated(db,logs):
    # 12-02 Task 1 评审：每天一次的防重要单调，补评更早的日期（时钟回拨、重启后算错日子）不再动级别。
    assert outreach_level.evaluate(db,'liepin','2026-12-04',_facts())['to']==2
    puts=db.puts;logs.clear()
    for day in ('2026-12-03','2026-12-04','2026-11-30'):
        assert outreach_level.evaluate(db,'liepin',day,_facts())=={'from':2,'to':2,'reason':'already_evaluated'}
    assert db.puts==puts and not logs and db.get('outreach_level','liepin')['last_evaluated_day']=='2026-12-04'


def test_admin_lowering_or_lock_survives_a_concurrent_evaluation(logs):
    # 12-02 Task 1 评审：执行器读出级别 3 之后、写回之前，管理员在接口上调到 1 并锁定；评定按最新内容重算，不把管理员的调整盖掉。
    db=RevDb();_at(db,3)
    db.before_put=lambda:outreach_level.set_level(db,'liepin',1,True)
    assert outreach_level.evaluate(db,'liepin','2026-12-03',_facts())=={'from':1,'to':1,'reason':'locked'}
    doc=db.get('outreach_level','liepin')
    assert (doc['level'],doc['locked'],doc['last_evaluated_day'])==(1,True,'2026-12-03') and [h['reason'] for h in doc['history']]==['admin']


def test_admin_change_is_redone_on_top_of_a_concurrent_evaluation(logs):
    # 反过来：管理员读出级别 3 要调到 2，写回之前评定把级别降到了 1；重做时不调高，保持 1，锁定照做，评定结果也还在。
    db=RevDb();_at(db,2)
    db.before_put=lambda:outreach_level.evaluate(db,'liepin','2026-12-03',_facts(unknown=2,prev_unknown=2))
    doc=outreach_level.set_level(db,'liepin',2,True)
    assert (doc['level'],doc['locked'],doc['last_evaluated_day'])==(1,True,'2026-12-03') and doc==db.get('outreach_level','liepin')
    assert [h['reason'] for h in doc['history']]==['delivery_unknown_two_days']
    assert logs[-1][1]['reason']=='admin_lock' and logs[-1][1]['to_level']==1


def test_evaluation_that_keeps_losing_the_write_is_skipped_not_raised(logs):
    # 重算后还是写不进去：这次不评、不抛错（执行器不能因此停），下一轮再来。
    db=RevDb();_at(db,3)
    real=db.put
    def put(kind,key,payload,*,expected=None,history=False):
        db.revs[(kind,key)]=db.revs.get((kind,key),0)+1;return real(kind,key,payload,expected=expected)
    db.put=put
    assert outreach_level.evaluate(db,'liepin','2026-12-03',_facts())=={'from':3,'to':3,'reason':'conflict'}
    assert db.get('outreach_level','liepin')['last_evaluated_day']==''


def test_reset_at_level_one_logs_nothing_and_writes_only_the_day_mark(db,logs,monkeypatch):
    # 12-02 Task 1 评审：已在第 1 级时风险后回退不记日志、不加历史（管理员反复恢复任务不重复记）。
    # 12-02 Task 7 修正轮 1：但要把“已评到今天”记下（见下一条用例），所以当天第一次写一次库，之后不再写。
    monkeypatch.setattr(outreach_level,'day_key',lambda *a:'2026-12-08')
    outreach_level.reset(db,'liepin','platform_risk')
    assert db.puts==1 and not logs and db.get('outreach_level','liepin')['last_evaluated_day']=='2026-12-08'
    outreach_level.reset(db,'liepin','platform_risk')
    assert db.puts==1 and not logs and db.get('outreach_level','liepin')['history']==[]


def test_reset_closes_every_earlier_day_so_the_level_stays_down(db,logs,monkeypatch):
    # 12-02 Task 7 修正轮 1（评审复现）：级别 3，12-07 有执行且干净；12-08 早上第一轮之前出风险提示（当时没在运行，只记下），管理员恢复 → 退回 1。
    # 之前第一轮接着评 12-07 这个干净的日子，又升回 2。现在回退把“已评到今天”记下：更早的日子不再评，回退当天也不评，最早由回退后的第一个完整日升级。
    monkeypatch.setattr(outreach_level,'day_key',lambda *a:'2026-12-08')
    _at(db,3,last_active_day='2026-12-07',last_evaluated_day='2026-12-04')
    outreach_level.reset(db,'liepin','platform_risk')
    doc=db.get('outreach_level','liepin');assert (doc['level'],doc['last_evaluated_day'])==(1,'2026-12-08')
    assert outreach_level.pending_day(db,'liepin','2026-12-08') is None
    assert outreach_level.evaluate(db,'liepin','2026-12-07',_facts())=={'from':1,'to':1,'reason':'already_evaluated'}
    outreach_level.mark_active(db,'liepin','2026-12-08')
    assert outreach_level.pending_day(db,'liepin','2026-12-09') is None   # 回退当天不评
    outreach_level.mark_active(db,'liepin','2026-12-09')
    assert outreach_level.pending_day(db,'liepin','2026-12-10')=='2026-12-09'
    assert outreach_level.evaluate(db,'liepin','2026-12-09',_facts())=={'from':1,'to':2,'reason':'clean_day'}
    # 已在第 1 级时同样记下：否则 12-07 的干净日会把刚确认过风险的账号升到 2。
    _at(db,1,last_active_day='2026-12-07');outreach_level.reset(db,'liepin','platform_risk')
    assert outreach_level.pending_day(db,'liepin','2026-12-08') is None and outreach_level.current(db,'liepin')==1
    # 已评日不会被回退往回拨。
    _at(db,2,last_evaluated_day='2026-12-09');outreach_level.reset(db,'liepin','platform_risk')
    assert db.get('outreach_level','liepin')['last_evaluated_day']=='2026-12-09'


def test_days_where_every_first_contact_is_unknown_still_count(db):
    # 12-02 Task 7 修正轮 1：一条都没确认发出、全是回执不明的日子不是“没有首聊”。单独一天保持原级（reason=delivery_unknown），连续两天照样退一级。
    _at(db,3)
    assert outreach_level.evaluate(db,'liepin','2026-12-03',_facts(sent=0,unknown=1))=={'from':3,'to':3,'reason':'delivery_unknown'}
    assert outreach_level.evaluate(db,'liepin','2026-12-04',_facts(sent=0,unknown=3,prev_unknown=1))=={'from':3,'to':3,'reason':'delivery_unknown'}
    assert outreach_level.evaluate(db,'liepin','2026-12-05',_facts(sent=0,unknown=2,prev_unknown=3))=={'from':3,'to':2,'reason':'delivery_unknown_two_days'}
    assert outreach_level.evaluate(db,'liepin','2026-12-06',_facts(sent=0,unknown=0,prev_unknown=2))=={'from':2,'to':2,'reason':'no_outreach'}
    # 锁定、首聊阶段暂停仍排在单日回执不明之前；风险提示排在最前。
    outreach_level.set_level(db,'liepin',None,True)
    assert outreach_level.evaluate(db,'liepin','2026-12-07',_facts(sent=0,unknown=1))['reason']=='locked'
    assert outreach_level.evaluate(db,'liepin','2026-12-08',_facts(sent=0,unknown=2,prev_unknown=2,risk=True))=={'from':2,'to':2,'reason':'risk_notice'}


def test_demotion_is_remembered_until_the_level_next_changes(db):
    # 12-02 Task 7 修正轮 1（设计 6.3）：退一级要生成待办。降级记在级别文档的 demoted 上（attention 据此出待办），下一次升级时清掉。
    # 修正轮 2：之后级别被风险回退或管理员调低时也清掉（待办里的“从 X 调到 Y”已不是现状，回退、调低各有自己的记录）；只加解锁、级别没变时不清。
    _at(db,3)
    outreach_level.evaluate(db,'liepin','2026-12-03',_facts(unknown=2,prev_unknown=2))
    assert db.get('outreach_level','liepin')['demoted']=={'day':'2026-12-03','from':3,'to':2}
    outreach_level.evaluate(db,'liepin','2026-12-04',_facts(unknown=2));outreach_level.set_level(db,'liepin',None,True);outreach_level.set_level(db,'liepin',2,False)
    assert db.get('outreach_level','liepin')['demoted']=={'day':'2026-12-03','from':3,'to':2}
    assert outreach_level.evaluate(db,'liepin','2026-12-05',_facts())['reason']=='clean_day' and 'demoted' not in db.get('outreach_level','liepin')
    for change in (lambda:outreach_level.set_level(db,'liepin',1,None),lambda:outreach_level.reset(db,'liepin','platform_risk')):
        _at(db,3,demoted={'day':'2026-12-03','from':4,'to':3});change()
        doc=db.get('outreach_level','liepin');assert doc['level']==1 and 'demoted' not in doc


def test_two_day_unknown_streak_at_level_one_is_remembered_too(db):
    # 12-02 Task 7 修正轮 2（设计 6.3）：第 1 级降无可降，但连续两天回执不明同样要让管理员核对：照样记 demoted（from == to == 1）。
    # 已在第 1 级时的风险回退、同级的管理员调整都没有改级别，不清它；升级时清掉。
    assert outreach_level.evaluate(db,'liepin','2026-12-03',_facts(unknown=2,prev_unknown=2))=={'from':1,'to':1,'reason':'delivery_unknown_two_days'}
    assert db.get('outreach_level','liepin')['demoted']=={'day':'2026-12-03','from':1,'to':1} and db.get('outreach_level','liepin')['history']==[]
    outreach_level.reset(db,'liepin','platform_risk');outreach_level.set_level(db,'liepin',1,True);outreach_level.set_level(db,'liepin',None,False)
    assert db.get('outreach_level','liepin')['demoted']=={'day':'2026-12-03','from':1,'to':1}
    assert outreach_level.evaluate(db,'liepin','2099-01-01',_facts())['to']==2 and 'demoted' not in db.get('outreach_level','liepin')


def test_history_entries_share_one_shape(db,monkeypatch):
    # 12-02 Task 1 评审：评定、风险回退、管理员调整的历史条目都是 {day, from, to, reason}。
    monkeypatch.setattr(outreach_level,'day_key',lambda *a:'2026-12-05')
    _at(db,2);outreach_level.evaluate(db,'liepin','2026-12-04',_facts());outreach_level.set_level(db,'liepin',2,None);outreach_level.reset(db,'liepin','platform_risk')
    assert db.get('outreach_level','liepin')['history']==[{'day':'2026-12-04','from':2,'to':3,'reason':'clean_day'},{'day':'2026-12-05','from':3,'to':2,'reason':'admin'},
                                                         {'day':'2026-12-05','from':2,'to':1,'reason':'platform_risk'}]


@pytest.mark.parametrize('stored,level',[('3',1),(None,1),(0,1),(-2,1),(True,1),(2.0,1),(9,5),([3],1)])
def test_corrupt_stored_level_reads_as_the_stricter_value(db,stored,level):
    # 12-02 Task 1 评审：库里的级别不是 1–5 的整数时不放开：超出取最高一级，其余回第 1 级；管理员仍可在此基础上调低。
    _at(db,stored)
    assert outreach_level.current(db,'liepin')==level and outreach_level.limits(db,'liepin')==outreach_level.LEVELS['liepin'][level-1]
    assert outreach_level.set_level(db,'liepin',1,None)['level']==1


def test_pending_day_is_the_last_active_day_not_yet_evaluated(db):
    # 12-02 Task 7：评“上一个有执行的日子”。当天不评当天；评过的不再给；没有执行过没有可评的。
    assert outreach_level.pending_day(db,'liepin','2026-12-03') is None and db.puts==0
    outreach_level.mark_active(db,'liepin','2026-12-03');puts=db.puts
    outreach_level.mark_active(db,'liepin','2026-12-03');outreach_level.mark_active(db,'liepin','2026-12-02')
    assert db.puts==puts and db.get('outreach_level','liepin')['last_active_day']=='2026-12-03'
    assert outreach_level.pending_day(db,'liepin','2026-12-03') is None
    assert outreach_level.pending_day(db,'liepin','2026-12-07')=='2026-12-03'   # 隔了周末也评上一个有执行的那天
    outreach_level.evaluate(db,'liepin','2026-12-03',_facts())
    assert outreach_level.pending_day(db,'liepin','2026-12-07') is None
    with pytest.raises(ValueError):outreach_level.pending_day(db,'other','2026-12-07')


def test_admin_can_raise_only_with_the_explicit_flag_12_03(db, logs):
    # 12-03 管理员：“全部要提升，以平台的额度为上限，一步到位”。不带调高标记照旧只能调低；带上 raise_ 可以直接调到任意一级（不超过表），记 admin_raise。
    with pytest.raises(ValueError):outreach_level.set_level(db, 'boss', 3, None)
    doc = outreach_level.set_level(db, 'boss', 3, None, raise_=True)
    assert doc['level'] == 3 and outreach_level.limits(db, 'boss').daily == 20 and doc['history'][-1]['reason'] == 'admin_raise'
    assert outreach_level.set_level(db, 'liepin', 5, None, raise_=True)['level'] == 5 and outreach_level.limits(db, 'liepin').daily == 50
    with pytest.raises(ValueError, match='级别只能在 1 到 3 之间'):outreach_level.set_level(db, 'boss', 4, None, raise_=True)
    assert any(f.get('reason') == 'admin_raise' and f.get('to_level') == 3 for c, f in logs)
    # 风险提示照样退回第 1 级。
    outreach_level.reset(db, 'boss', 'platform_risk');assert outreach_level.current(db, 'boss') == 1
