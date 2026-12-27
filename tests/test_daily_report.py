"""执行日报：只读本地记录，归类异常与自动修复情况，给出操作分析；次日生成、缺失补生成。"""
from datetime import date, datetime
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest

from cloakup import daily_report as dr
from cloakup.sourcing import CaseStore
from cloakup.storage import Database

TZ = ZoneInfo('Asia/Shanghai')
DAY = date(2026, 11, 20)  # 周五，默认执行时段 09:00–12:00、13:30–18:00


def at(clock, day=DAY):
    h, m = map(int, clock.split(':'))
    return datetime(day.year, day.month, day.day, h, m, tzinfo=TZ).timestamp()


@pytest.fixture
def env(tmp_path):
    db = Database(tmp_path)
    cases = CaseStore(tmp_path, db)
    case = cases.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j')
    cases.bind_job(case, {'title': '交付顾问', 'requirements': '职业要求'})
    person = cases.add_candidate(case, 'p1', 'https://www.zhipin.com/web/chat/index', {'summary': '职业资料'})
    person['outbox'] = [
        {'id': 'm1', 'intent': 'first_contact', 'status': 'sent', 'claimed_at': at('09:20'), 'sent_at': at('09:20')},
        {'id': 'm2', 'intent': 'answer', 'status': 'sent', 'claimed_at': at('10:10'), 'sent_at': at('10:10')},
        {'id': 'm3', 'intent': 'request_resume', 'status': 'delivery_unknown', 'claimed_at': at('15:00')},
    ]
    person['inbox'] = [{'external_id': 'a', 'text': '你好', 'observed_at': at('10:00')},
                       {'external_id': 'b', 'text': '还在吗', 'observed_at': at('17:50')}]
    case['audit'] = [{'at': at('11:00'), 'kind': 'resume_file_archived'},
                     {'at': at('15:00'), 'kind': 'delivery_unknown'}]
    cases.save(case)
    run = {'id': 'r' * 32, 'mode': 'boss_autopilot', 'account_runner': True, 'created': at('08:55'), 'events': []}
    db.put('run', run['id'], run)

    def event(clock, message, kind='step'):
        db.append(run['id'], {'at': at(clock), 'kind': kind, 'message': message})
    event('09:05', '开始主动开聊批次，最多提交 2 次')
    event('09:21', '主动开聊批次结束，已提交 1 次，收件按轮询间隔继续')
    event('09:40', '候选人 暂不联系，继续查看下一张推荐卡片')
    event('10:05', '会话选择暂未完成，将按退避间隔安全重读；暂停该岗位新增开聊（恢复核验 1/3）')
    event('10:06', '会话核验仍未通过，已暂停任务，请检查执行浏览器与具体失败环节（恢复核验 3/3）')
    event('10:30', '单条会话暂时打不开，已先放下这一条并继续其他会话；稍后只读复核（恢复核验 3/3）')
    event('10:40', '岗位有未核实的隔离会话，暂缓新增开聊')
    event('11:55', '本轮已检查 3 条当前加载会话；没有新回复则等待，不连续追聊。')
    event('13:40', '张三 的资料在核对时发生变化，未打招呼；先放下这一位，返回收件检查')
    event('14:00', '发布版本已变化，任务暂停发送；请暂停并恢复任务以绑定新版本')
    event('15:30', '开始主动开聊批次，最多提交 1 次')
    db.put('account_task', 'task', {'id': 'task', 'case_ids': [case['id']], 'status': 'running', 'history': [
        {'at': at('08:50'), 'status': 'running'}, {'at': at('10:06'), 'status': 'paused'}, {'at': at('10:25'), 'status': 'running'}]})
    manager = NS(root=tmp_path, db=db, cases=cases)
    return manager, case


def test_report_classifies_anomalies_and_whether_they_self_heal(env):
    manager, case = env
    report = dr.build(manager.db, manager.cases.list(), DAY, tz=TZ, now=at('23:00') + 3600 * 2)
    rows = {r['category']: r for r in report['anomalies']}
    assert set(rows) >= {'selection', 'isolation', 'profile_changed', 'release_changed', 'delivery_unknown'}
    assert rows['selection']['outcomes'] == {'retry': 1, 'paused': 1, 'isolated': 1}
    assert rows['selection']['fixability'] == 'auto' and rows['delivery_unknown']['fixability'] == 'manual'
    # 10:06 暂停，10:25 手动恢复后 10:30 立刻只放下单条：标记为“恢复后立刻通过”。
    pause, = report['pauses']
    assert pause['cause'] == 'selection' and pause['minutes'] == 19 and pause['quick_pass_after_resume']
    assert rows['selection']['pauses'] == 1 and rows['selection']['quick_pass_after_resume'] == 1
    assert report['anomalies'][0]['category'] == 'selection'  # 造成暂停的排在最前


def test_report_measures_outcomes_latency_and_idle_time(env):
    manager, case = env
    report = dr.build(manager.db, manager.cases.list(), DAY, tz=TZ, now=at('23:00') + 3600 * 2)
    totals = report['outcomes']['totals']
    assert totals == {'first_contacts': 1, 'messages_sent': 1, 'replies': 2, 'resumes_archived': 1,
                      'delivery_unknown': 1, 'opt_out': 0, 'handoff': 0}
    assert report['outcomes']['reply_latency']['median_minutes'] == 10
    assert report['outcomes']['unanswered_replies'] == 1
    ops = report['operations']
    assert ops['batches'] == {'started': 2, 'submitted': 1, 'skipped_after_review': 1, 'screened_out_after_review': 0, 'screening_unavailable': 0}
    assert ops['outreach_held_minutes']['isolation'] == 290  # 10:40 → 15:30 下一次开聊批次
    gaps = {(g['from_clock'], g['to_clock']) for g in ops['idle_gaps']}
    assert ('14:00', '15:30') in gaps and ('15:30', '18:00') in gaps
    assert report['window_minutes'] == 450 and report['complete']


def test_suggestions_and_markdown_cover_the_three_questions(env):
    manager, case = env
    report = dr.build(manager.db, manager.cases.list(), DAY, tz=TZ, now=at('23:00') + 3600 * 2)
    text = '\n'.join(report['suggestions'])
    assert '恢复后立刻通过' in text and '隔离会话' in text and '送达未确认' in text
    assert '没有任何执行记录' in text and '仍未处理' in text and '发布版本不一致' in text
    markdown = dr.render_markdown(report)
    assert '## 异常与自动修复' in markdown and '## 操作分析' in markdown and '## 建议' in markdown
    assert '| 会话选择恢复 |' in markdown and '恢复后立刻通过' in markdown
    assert '审阅后暂不联系 1 位，不符合必须项 0 位，初筛暂不可用 0 次' in markdown


def test_generate_persists_json_and_markdown(env):
    manager, case = env
    report = dr.generate(manager, DAY, now=at('23:00') + 3600 * 2)
    stored = manager.db.get(dr.KIND, '2026-11-20')
    assert stored['markdown'] == report['markdown']
    assert (manager.root / 'reports' / '2026-11-20.md').read_text(encoding='utf-8') == report['markdown']
    assert dr.listing(manager.db)[0]['day'] == '2026-11-20'


def test_ensure_backfills_missed_days_after_midnight_only(env, monkeypatch):
    manager, case = env
    monkeypatch.setenv('CLOAKUP_REPORT_TZ', 'Asia/Shanghai')
    # 当天 23:00：前一天之前没有运行记录，当天尚未结束，不生成。
    assert dr.ensure(manager, now=at('23:00')) == []
    # 次日 00:05 仍在缓冲期内；00:20 生成前一天。
    assert dr.ensure(manager, now=at('00:05', date(2026, 11, 21))) == []
    assert dr.ensure(manager, now=at('00:20', date(2026, 11, 21))) == ['2026-11-20']
    assert dr.ensure(manager, now=at('09:00', date(2026, 11, 21))) == []
    # 停机两天后恢复：缺失的日期一起补上，已有的完整报告不重算。
    assert dr.ensure(manager, now=at('08:00', date(2026, 11, 24))) == ['2026-11-21', '2026-11-22', '2026-11-23']


def test_incomplete_report_is_regenerated_once_the_day_ends(env, monkeypatch):
    manager, case = env
    monkeypatch.setenv('CLOAKUP_REPORT_TZ', 'Asia/Shanghai')
    assert not dr.generate(manager, DAY, now=at('12:00'))['complete']
    assert dr.ensure(manager, now=at('00:20', date(2026, 11, 21))) == ['2026-11-20']
    assert manager.db.get(dr.KIND, '2026-11-20')['complete']


def test_report_does_not_touch_business_state(env):
    manager, case = env
    before = manager.cases.load(case['id'])
    runs = manager.db.list('run')
    members = manager.db.list('account_task')
    dr.generate(manager, DAY, now=at('23:00') + 3600 * 2)
    assert manager.cases.load(case['id']) == before
    assert manager.db.list('run') == runs and manager.db.list('account_task') == members


async def test_workbench_checks_reports_at_most_every_interval(env, monkeypatch):
    from cloakup.workbench import Workbench
    manager, case = env
    calls = []
    monkeypatch.setattr(dr, 'ensure', lambda m: calls.append(m) or ['2026-11-20'])
    assert await Workbench.ensure_daily_reports(manager) == ['2026-11-20']
    assert await Workbench.ensure_daily_reports(manager) == []
    assert len(calls) == 1


async def test_report_failure_never_breaks_the_monitor(env, monkeypatch):
    from cloakup.workbench import Workbench
    manager, case = env
    def broken(m): raise RuntimeError('boom')
    monkeypatch.setattr(dr, 'ensure', broken)
    assert await Workbench.ensure_daily_reports(manager) == []


def test_cli_prints_the_report(env, capsys):
    from cloakup.cli import main
    manager, case = env
    main(['report', '--root', str(manager.root), '--day', '2026-11-20'])
    out = capsys.readouterr().out
    assert out.startswith('# 执行日报 2026-11-20') and '## 建议' in out


def test_recorded_pause_actor_and_reason_replace_guessing(env):
    """“手动暂停或原因未记录”：状态历史记了 actor/reason 后，日报直接写明。"""
    manager, case = env
    manager.db.put('account_task', 'task', {'id': 'task', 'case_ids': [case['id']], 'status': 'running', 'history': [
        {'at': at('08:50'), 'status': 'running', 'actor': 'admin', 'reason': 'start_or_resume'},
        {'at': at('12:54'), 'status': 'paused', 'actor': 'admin', 'reason': 'manual'},
        {'at': at('12:55'), 'status': 'running', 'actor': 'admin', 'reason': 'start_or_resume'},
        {'at': at('16:02'), 'status': 'paused', 'actor': 'system', 'reason': 'executor_error:TimeoutError'},
        {'at': at('16:05'), 'status': 'running', 'actor': 'admin', 'reason': 'start_or_resume'}]})
    report = dr.build(manager.db, manager.cases.list(), DAY, tz=TZ, now=at('23:00') + 7200)
    assert [(p['cause'], p['cause_name'], p['resumed_by']) for p in report['pauses']] == [
        ('admin', '管理员暂停', 'admin'), ('task_error', '任务异常停止（TimeoutError）', 'admin')]


def test_existing_report_file_is_rewritten_when_the_folder_moves(env, monkeypatch):
    manager, case = env
    monkeypatch.setenv('CLOAKUP_REPORT_TZ', 'Asia/Shanghai')
    dr.ensure(manager, now=at('00:20', date(2026, 11, 21)))
    path = manager.root / 'reports' / '2026-11-20.md'
    path.unlink()
    assert dr.ensure(manager, now=at('00:30', date(2026, 11, 21))) == []
    assert path.read_text(encoding='utf-8') == manager.db.get(dr.KIND, '2026-11-20')['markdown']


def _hu(env):
    """11-23 反馈：对方从未回复，首聊后 11-18 23:08、11-22 15:31、11-23 18:27 连续三次追聊。"""
    manager, case = env
    person = manager.cases.add_candidate(case, 'cand-a', 'https://www.zhipin.com/web/chat/index', {'summary': '资料', 'display_name': '候选人甲'})
    d18, d22, d23 = date(2026, 11, 18), date(2026, 11, 22), date(2026, 11, 23)
    person['outbox'] = [
        {'id': 'g', 'intent': 'first_contact', 'status': 'sent', 'sent_at': at('10:00', date(2026, 11, 16)), 'text': '岗位问候', 'receipt': {'delivery_status': 'read'}},
        {'id': 'n1', 'status': 'sent', 'sent_at': at('23:08', d18), 'text': '您好，想再确认一下您是否愿意了解这个机会', 'receipt': {'delivery_status': 'read'}},
        {'id': 'n2', 'status': 'sent', 'sent_at': at('15:31', d22), 'text': '这边先看简历即可，联系方式可以之后按您的意愿再交流。', 'receipt': {'delivery_status': 'delivered'}},
        {'id': 'n3', 'status': 'sent', 'sent_at': at('18:27', d23), 'text': '最后跟进一次', 'receipt': {'delivery_status': 'delivered'}}]
    person['inbox'] = []
    manager.cases.save(case)
    return manager, d18, d22, d23


def test_conversation_quality_flags_the_pushy_follow_ups(env):
    manager, d18, d22, d23 = _hu(env)
    def flagged(day):
        report = dr.build(manager.db, manager.cases.list(), day, tz=TZ, now=at('23:00', day) + 7200)
        return next(i for i in report['conversation']['issues'] if i['name'] == '候选人甲')['issues'], report
    issues, _ = flagged(d18)
    assert issues == {'night_proactive': '23:08'}
    issues, _ = flagged(d22)
    assert issues['off_topic'] == '15:31' and issues['unanswered_streak'] == 3
    issues, report = flagged(d23)
    assert issues['unanswered_streak'] == 4 and issues['short_gap'] == '27 小时' and issues['unread_chase'] == '18:27'
    markdown = dr.render_markdown(report)
    assert '## 对话体验' in markdown and '| 候选人甲 |' in markdown and '对话体验：' in '\n'.join(report['suggestions'])


def test_reply_to_a_candidate_message_is_not_flagged(env):
    manager, case = env
    person = manager.cases.add_candidate(case, 'ok', 'https://www.zhipin.com/web/chat/index', {'summary': '资料', 'display_name': '李先生'})
    person['outbox'] = [{'id': 'g', 'status': 'sent', 'sent_at': at('10:00'), 'text': '岗位问候', 'receipt': {'delivery_status': 'read'}},
                        {'id': 'a', 'status': 'sent', 'sent_at': at('21:10'), 'text': '可以的，方便时发份简历', 'receipt': {'delivery_status': 'read'}}]
    person['inbox'] = [{'external_id': 'x', 'text': '请问需要联系方式吗', 'observed_at': at('21:00')}]
    manager.cases.save(case)
    report = dr.build(manager.db, manager.cases.list(), DAY, tz=TZ, now=at('23:00') + 7200)
    assert all(i['name'] != '李先生' for i in report['conversation']['issues'])


def test_new_outreach_and_isolation_event_texts_are_classified():
    from cloakup.daily_report import _classify
    assert _classify({'message':'主动开聊入口暂不可用（未找到唯一的实际页面控件：推荐），先继续处理收件，约 15 分钟后重试开聊'})==('outreach_entry','retry')
    assert _classify({'message':'岗位有未核实的隔离会话（隔离不足 2 小时），暂缓新增开聊'})==('isolation','outreach_held')
    # 11-26 “照写不拦”：话术写入失败不再暂停开聊，单列为自动重试。
    # 11-27 10:28 赵清山：点发送前中止单独分类；删不掉的会暂停，需人工。
    assert _classify({'message':'本次未点击发送：输入期间收到新消息；已删除未发送的文字'})==('send_aborted','auto_recovered')
    assert _classify({'message':'本次未点击发送：输入期间收到新消息；输入框里的文字未能删除，任务会在页面检查时暂停'})==('send_aborted','manual')
    assert _classify({'message':'本次消息回执未核实：SourcingError：发送后读取失败'})==('delivery_unknown','manual')
    assert _classify({'message':'首聊话术未能写入 BOSS：岗位设置页面尚未加载；未修改；首聊照常进行，候选人会收到 BOSS 上该岗位现有的招呼语，约 10 分钟后再试写入'})==('greeting_unwritten','retry')


def test_job_validation_lapse_is_classified_and_reported(env):
    # 部分岗位验收失效：只停这些岗位的发送，不是任务暂停；日报能归类并渲染，不因未知类别出错。
    manager, case = env
    message = '部分岗位验收已失效，这些岗位暂停发送，其他岗位继续'
    assert dr._classify({'message': message}) == ('release', 'job_not_validated')
    manager.db.append('r' * 32, {'at': at('16:00'), 'kind': 'step', 'message': message})
    report = dr.build(manager.db, manager.cases.list(), DAY, tz=TZ, now=at('23:00') + 7200)
    row = next(r for r in report['anomalies'] if r['category'] == 'release')
    assert row['outcomes'] == {'job_not_validated': 1} and row['fixability'] == 'manual' and row['pauses'] == 0
    assert '部分岗位验收失效' in dr.render_markdown(report)


def test_job_needing_rebind_is_classified_and_reported_12_12(env):
    # 12-12 账号交接：待重新绑定的岗位只停这些岗位，不是任务暂停；日报能归类并渲染。
    manager, case = env
    message = '账号已交接，部分岗位要在新账号里重新绑定职位，这些岗位暂停收件和首聊，其他岗位继续'
    assert dr._classify({'message': message}) == ('account_rebind', 'needs_rebind')
    manager.db.append('r' * 32, {'at': at('16:00'), 'kind': 'step', 'message': message})
    report = dr.build(manager.db, manager.cases.list(), DAY, tz=TZ, now=at('23:00') + 7200)
    row = next(r for r in report['anomalies'] if r['category'] == 'account_rebind')
    assert row['outcomes'] == {'needs_rebind': 1} and row['fixability'] == 'manual' and row['pauses'] == 0
    assert '岗位待重新绑定' in dr.render_markdown(report)


def test_job_change_event_is_classified_and_reported(env):
    # 岗位增量变更在安全点生效：归入“岗位变更生效”，不算暂停，日报能渲染。
    manager, case = env
    message = '岗位变更已在安全点生效：加入岗位「数据顾问」'
    assert dr._classify({'message': message}) == ('job_change', 'applied')
    manager.db.append('r' * 32, {'at': at('16:00'), 'kind': 'step', 'message': message})
    report = dr.build(manager.db, manager.cases.list(), DAY, tz=TZ, now=at('23:00') + 7200)
    row = next(r for r in report['anomalies'] if r['category'] == 'job_change')
    assert row['outcomes'] == {'applied': 1} and row['pauses'] == 0
    assert '岗位变更生效' in dr.render_markdown(report)


def test_job_exhausted_event_is_classified_and_reported(env):
    # 岗位推荐页当天没人可联系、额度让给其他岗位：归入首聊调度，不算暂停，日报能渲染。
    manager, case = env
    message = '该岗位今天推荐页暂无可联系的人，额度让给其他岗位'
    assert dr._classify({'message': message}) == ('outreach', 'job_exhausted')
    manager.db.append('r' * 32, {'at': at('16:00'), 'kind': 'step', 'message': message})
    report = dr.build(manager.db, manager.cases.list(), DAY, tz=TZ, now=at('23:00') + 7200)
    row = next(r for r in report['anomalies'] if r['category'] == 'outreach')
    assert row['outcomes'] == {'job_exhausted': 1} and row['fixability'] == 'auto' and row['pauses'] == 0
    assert '岗位推荐页暂无可联系的人' in dr.render_markdown(report)


def test_paused_page_recovery_events_are_classified_and_reported(env):
    # 11-24 20:40 沟通页卡在启动页：暂停期间自愈、系统自动恢复任务的事件归入“BOSS 页面打不开”
    manager, case = env
    from cloakup import autopilot  # noqa: F401  事件文字出自 autopilot.heal_paused_tasks
    messages = {'沟通页仍打不开，任务保持暂停；执行时段内按间隔自动再试（最多 6 次），页面恢复且确认没有草稿后自动恢复任务': 'retry',
                '沟通页暂停期间未自动检查：任务恢复会被拒绝（当前环境与执行器尚未通过核验），页面恢复后也无法自动恢复任务；请管理员处理后手动恢复': 'manual',
                '沟通页自动恢复已停止自动重试：本次暂停已自动尝试 6 次仍未恢复；任务保持暂停，请管理员检查执行浏览器后手动恢复': 'stopped',
                'BOSS 沟通页已恢复正常，系统已自动恢复任务；原会话先只读核验，未发送任何消息': 'auto_recovered',
                '暂停期间检查沟通页：平台要求验证；处理前系统不自动恢复任务，请管理员在执行浏览器处理；处理后下次检查页面正常会自动恢复，也可手动恢复': 'manual',
                '沟通页已恢复正常，但任务未能自动恢复（发布版本已失效）；系统会在下次检查时再试（已试 2/6 次），也可在任务页手动恢复': 'manual'}
    for message, outcome in messages.items():
        assert dr._classify({'message': message}) == ('page_health', outcome)
    manager.db.append('r' * 32, {'at': at('16:00'), 'kind': 'step', 'message': next(iter(messages))})
    manager.db.append('r' * 32, {'at': at('16:30'), 'kind': 'step', 'message': list(messages)[3]})
    report = dr.build(manager.db, manager.cases.list(), DAY, tz=TZ, now=at('23:00') + 7200)
    row = next(r for r in report['anomalies'] if r['category'] == 'page_health')
    assert row['outcomes'] == {'retry': 1, 'auto_recovered': 1}
    assert 'BOSS 页面打不开' in dr.render_markdown(report)


def test_browser_errand_events_are_classified_and_reported(env):
    # 11-25 Task 7：执行器安全点做的浏览器代办（读取、绑定 BOSS 岗位），完成与未完成都能归类，不算暂停。
    manager, case = env
    done = '浏览器代办已完成：读取 BOSS 岗位列表；读到 2 个岗位，其中 1 个可在推荐页寻访'
    failed = '浏览器代办未完成：绑定岗位「数据顾问」（岗位名称或完整 JD 未读到）；只标记这一条，任务其他工作照常'
    assert dr._classify({'message': done}) == ('browser_errand', 'done')
    assert dr._classify({'message': failed}) == ('browser_errand', 'failed')
    # 11-28 二批终审：做到一半页面操作预算用完，代办放回排队。
    deferred = '浏览器代办暂缓：读取 BOSS 岗位列表（本小时页面操作已达上限，等到下一个整点；未执行页面操作）；已放回排队，预算恢复后执行器在安全点重做，不需要处理'
    assert dr._classify({'message': deferred}) == ('browser_errand', 'waiting')
    # 11-30 猎聘外联演练 Task 4：读到 JD 后生成必须项草稿，等管理员核对保存并发起规划。
    drafted = '已读到职位 JD，并生成 2 条必须项草稿，请在岗位页核对后保存；保存后请在规划端为猎聘任务发起规划，没有计划时演练不会做决定。'
    assert dr._classify({'message': drafted}) == ('browser_errand', 'manual')
    manager.db.append('r' * 32, {'at': at('16:00'), 'kind': 'step', 'message': done})
    manager.db.append('r' * 32, {'at': at('16:05'), 'kind': 'step', 'message': failed})
    report = dr.build(manager.db, manager.cases.list(), DAY, tz=TZ, now=at('23:00') + 7200)
    row = next(r for r in report['anomalies'] if r['category'] == 'browser_errand')
    assert row['outcomes'] == {'done': 1, 'failed': 1} and row['pauses'] == 0
    assert '浏览器代办' in dr.render_markdown(report)


def test_precontact_screening_events_are_counted_apart_from_skips():
    # 初筛不符合必须项另计，不算“审阅后暂不联系”；初筛暂不可用计次数；岗位让位与打开资料到上限归入异常分类。
    events = [{'message': '候选人 2 不符合本岗位必须项（有团队管理经验），不开聊，继续查看下一张推荐卡片'},
              {'message': '候选人 3 不符合本岗位必须项（有团队管理经验），不开聊，继续查看下一张推荐卡片'},
              {'message': '候选人 4 暂不联系，继续查看下一张推荐卡片'},
              {'message': '初筛暂不可用（模型初筛暂不可用或输出不合格），先放下这一位'}]
    assert dr._batches(events) == {'started': 0, 'submitted': 0, 'skipped_after_review': 1, 'screened_out_after_review': 2, 'screening_unavailable': 1}
    assert dr._classify({'message': '初筛暂不可用（模型初筛暂不可用或输出不合格），先放下这一位'}) == ('screening', 'retry')
    assert dr._classify({'message': '该岗位本批审阅的人不符合必须项或初筛暂不可用，先让其他岗位开聊，约 30 分钟后再看'}) == ('outreach_screened', 'job_screened_out')
    yielded = dr._batches([{'message': '该岗位本批审阅的人不符合必须项或初筛暂不可用，先让其他岗位开聊，约 30 分钟后再看'}])
    assert yielded['screened_out_after_review'] == 0 and yielded['screening_unavailable'] == 0  # 岗位让位不是单人初筛失败
    # 12-23 终审：猎聘搜索结果太少不让出当天额度，约 12 分钟后放宽条件再找（与 autopilot 的事件文字一致）
    assert dr._classify({'message': '该岗位这次搜索结果太少，没有可联系的人，约 12 分钟后放宽条件再找'}) == ('outreach_few', 'job_screened_out')
    assert dr._classify({'message': '今天打开资料已到上限，本岗位今天不再审阅推荐'}) == ('profile_views', 'job_exhausted')
    assert dr._classify(events[0]) is None


def test_auto_restart_events_and_pause_reason_are_classified(env):
    # 11-28 第一批 A：执行器出错后的自动重启（排队、已重启、到上限）归入“任务异常停止”，不再只有“停止”一种结果
    manager, case = env
    messages = {'执行器出错（TimeoutError），任务已暂停；系统约 2 分钟后自动重启执行器并先只读核对原会话（连续第 1/4 次，今天已自动重启 0/6 次），不重发任何消息，暂不需要处理': 'retry',
                '执行器出错后系统已自动重启执行器（连续第 1/4 次，今天第 1/6 次）；本轮先只读核对原会话，回执不明的消息不重发，不需要处理': 'auto_recovered',
                # 12-04：浏览器在空闲时断开后的重启（不跑只读核对轮）同样归“任务异常停止”。
                '执行浏览器在空闲时已关闭（没有进行中的操作），任务已暂停；系统约 2 分钟后自动重启执行器并重新打开浏览器，照常收件和回复（连续第 1/4 次，今天已自动重启 0/6 次），不重发任何消息，暂不需要处理': 'retry',
                '执行浏览器在空闲时关闭后系统已自动重启执行器（连续第 1/4 次，今天第 1/6 次）；浏览器已重新打开，照常收件和回复，回执不明的消息不重发，不需要处理': 'auto_recovered',
                '执行器出错后已停止自动重启：连续 4 次自动重启后仍未恢复（TimeoutError）；任务保持暂停，没有重发任何消息，请管理员查看执行浏览器和错误日志后手动恢复': 'stopped',
                # 11-28 终审：启动被拒绝时把当初的执行器错误写成一句完整的话
                '执行器出错后已停止自动重启：执行器当初的错误是 TimeoutError，系统自动重启时被启动前置检查拒绝（release_changed），重试没有用；任务保持暂停，没有重发任何消息，请管理员查看执行浏览器和错误日志后手动恢复': 'stopped'}
    for message, outcome in messages.items():
        assert dr._classify({'kind': 'step', 'message': message}) == ('task_error', outcome)
    assert dr._classify({'kind': 'error', 'message': 'TimeoutError: x'}) == ('task_error', 'stopped')
    assert dr._cause_from_history({'actor': 'system', 'reason': 'auto_restart_exhausted'}) == 'task_error'
    assert dr.CATEGORIES['task_error'][1] == 'partial'
    # 系统自动重启后的“已自动重启”事件不能被算成“手动恢复后立刻通过”（那条建议是“可考虑纳入自动恢复”）。
    manager.db.put('account_task', 'task', {'id': 'task', 'case_ids': [case['id']], 'status': 'running', 'history': [
        {'at': at('16:00'), 'status': 'paused', 'actor': 'system', 'reason': 'executor_error:TimeoutError'},
        {'at': at('16:02'), 'status': 'running', 'actor': 'system', 'reason': 'auto_restart_after_error'}]})
    manager.db.append('r' * 32, {'at': at('16:02') + 1, 'kind': 'step', 'message': list(messages)[1]})
    report = dr.build(manager.db, manager.cases.list(), DAY, tz=TZ, now=at('23:00') + 7200)
    [pause] = report['pauses']
    assert pause['cause'] == 'task_error' and pause['resumed_by'] == 'system' and not pause['quick_pass_after_resume']


def test_auto_release_events_are_classified():
    # 11-28 第二批 A：代码更新后的自动验收发布（开始、通过、再试、未通过、内容不同没发起）归入“代码更新后自动验收发布”
    messages = {'代码更新后系统开始自动验收：任务「寻访任务」的内容与生效版本一致、只换了执行代码，系统正在建草案并跑完整隔离验收（第 1/2 次），通过后自动发布并恢复任务；期间任务保持暂停，不需要处理': 'waiting',
                '代码更新后自动验收通过并已发布：任务「寻访任务」的完整隔离验收全部通过，系统已发布并恢复任务，本轮先只读核对原会话，回执不明的消息不重发，不需要处理': 'auto_recovered',
                '代码更新后自动验收这次没有完成（在完整隔离验收出错：gateway down），约 5 分钟后系统再试一次；任务保持暂停，暂不需要处理': 'retry',
                '代码更新后自动验收这次有场景没通过：岗位「招聘顾问」的 salary_boundary 场景；模型判断偶有不一致，系统马上再跑一次完整隔离验收，通过才发布；任务保持暂停，暂不需要处理': 'retry',
                '代码更新后自动验收未通过：岗位「招聘顾问」的 salary_boundary 场景没有通过（这份代码已自动验收 2 次）；系统没有发布、不再重试，任务保持暂停，没有发送任何消息；请管理员在 Agent 工作空间查看验收结果，按原流程处理后恢复任务': 'manual',
                '代码更新后自动验收未通过：已自动尝试 2 次仍没有完成（最后一次在环境快速测试出错：x）；任务保持暂停，没有发送任何消息；请管理员在 Agent 工作空间按原流程验收发布后恢复任务': 'manual',
                '执行代码更新后任务需要重新验收，但任务设置与生效版本不一致，系统没有自动验收发布；任务保持暂停，没有操作网站，请管理员在 Agent 工作空间建立草案、完成隔离验收并发布后恢复任务': 'manual'}
    # 修正 1：页面自愈前置检查发起自动验收发布时的事件
    messages['沟通页暂停期间未自动检查：执行代码已更新，代码更新后系统开始自动验收并发布新版本；通过后下次检查页面正常会自动恢复任务，未通过会生成待办，暂不需要处理'] = 'waiting'
    for message, outcome in messages.items():
        assert dr._classify({'kind': 'step', 'message': message}) == ('auto_release', outcome)
    assert dr.CATEGORIES['auto_release'][1] == 'partial'


def test_account_handover_release_events_are_classified_12_12():
    # 12-12 账号交接 §5.8：全部岗位重新绑定后的自动验收发布（开始、再试、通过但不恢复、未通过）归入“账号交接后自动验收发布”
    messages = {'账号交接后系统开始自动验收：任务「寻访任务」的岗位都已在新账号里重新绑定，系统正在建草案并跑完整隔离验收（第 1/2 次），通过后自动发布；任务保持暂停、不会自动恢复，暂不需要处理': 'waiting',
                '账号交接后自动验收这次有场景没通过：岗位「招聘顾问」的 salary_boundary 场景；模型判断偶有不一致，系统马上再跑一次完整隔离验收，通过才发布；任务保持暂停，暂不需要处理': 'retry',
                '账号交接后自动验收这次没有完成（在完整隔离验收出错：gateway down），约 5 分钟后系统再试一次；任务保持暂停，暂不需要处理': 'retry',
                '账号交接后自动验收通过并已发布：任务「寻访任务」的完整隔离验收全部通过，系统已发布；任务保持暂停、没有自动恢复，请管理员确认新账号正常后在任务页点继续': 'manual',
                '账号交接后自动验收未通过：已自动尝试 2 次仍没有完成（最后一次在发布出错：x）；任务保持暂停，没有发送任何消息；请管理员在 Agent 工作空间验收发布后确认新账号正常再恢复任务': 'manual'}
    for message, outcome in messages.items():
        assert dr._classify({'kind': 'step', 'message': message}) == ('account_handover_release', outcome)
    assert dr.CATEGORIES['account_handover_release'][1] == 'partial'


def test_job_read_hold_event_is_classified_apart_from_page_stop(env):
    # 11-28 第一批 B（11-27 15:55 沟通页超时停整单）：单个岗位连续读取超时只放下该岗位，归入“沟通页读取超时”的“放下该岗位”，不算停止
    manager, case = env
    held = '该岗位沟通页读取已连续 3 次超时，只放下该岗位约 30 分钟后自动重读，其他岗位照常收件和开聊；系统自行恢复，暂不需要人处理'
    stopped = '沟通页面连续 3 次读取超时，已停止本轮执行。请查看执行浏览器并处理任务异常待办后重新启动；不会重复发送已有消息。'
    assert dr._classify({'kind': 'step', 'message': held}) == ('page_read', 'job_held')
    assert dr._classify({'kind': 'step', 'message': stopped}) == ('page_read', 'stopped')
    # 11-28 终审：页面级读取超时改为说明由系统自动重启
    restarted = '沟通页面连续 3 次读取超时，已停止本轮执行；系统会自动重启执行器并先只读核对原会话，不会重复发送已有消息，多次自动重启仍失败时才需要管理员处理。'
    assert dr._classify({'kind': 'step', 'message': restarted}) == ('page_read', 'stopped')
    manager.db.append('r' * 32, {'at': at('16:00'), 'kind': 'step', 'message': held})
    report = dr.build(manager.db, manager.cases.list(), DAY, tz=TZ, now=at('23:00') + 7200)
    row = next(r for r in report['anomalies'] if r['category'] == 'page_read')
    assert row['outcomes'] == {'job_held': 1} and row['pauses'] == 0
    assert '放下该岗位 1' in dr.render_markdown(report)


def test_platform_risk_notice_events_and_pause_reason_are_classified():
    # 11-28 第一批 D：平台风险提示即停、管理员恢复后当天不再首聊，归入“平台风险提示”，不算任务异常或平台要求验证
    stop = '平台出现风险提示（操作过于频繁），系统已立即暂停任务并停止本次执行，不等提示消失、不自动重启；请管理员在执行浏览器查看账号状态后手动恢复任务，恢复后今天不再首聊，只收件和回复'
    held = '管理员已在平台风险提示后恢复任务：今天不再首聊，只收件和回复，明天恢复正常首聊'
    assert dr._classify({'kind': 'step', 'message': stop}) == ('platform_risk', 'stopped')
    assert dr._classify({'kind': 'step', 'message': held}) == ('platform_risk', 'outreach_held')
    # 11-28 终审：风险提示出现时没有在运行的任务，只记下提示、等管理员处理，不算一次暂停。
    idle = '平台出现风险提示（操作过于频繁），当时没有在运行的任务：系统已记下这次提示并停止本次浏览器操作，任务保持原状态、不会自动恢复；请管理员在执行浏览器查看账号状态后再恢复任务，恢复后今天不再首聊，只收件和回复'
    assert dr._classify({'kind': 'step', 'message': idle}) == ('platform_risk', 'manual')
    assert dr._cause_from_history({'actor': 'system', 'reason': 'platform_risk_notice'}) == 'platform_risk'
    assert dr.CATEGORIES['platform_risk'][1] == 'manual'


def test_page_problem_check_events_are_classified_and_reported(env):
    # 11-28 第二批 B（11-27 草稿暂停 311 分钟）：登录、验证、草稿暂停期间的只读检查与系统自动继续，归入“登录、验证或草稿暂停后自动继续”
    manager, case = env
    from cloakup import autopilot  # noqa: F401  事件文字出自 autopilot.recheck_page_problem_pauses
    messages = {'执行浏览器的页面问题已处理好（没有登录表单和验证码、输入框是空的、沟通页正常），系统已自动继续任务；本轮先只读核对，未发送任何消息': 'auto_recovered',
                '暂停期间只读检查执行浏览器：平台要求验证，还没处理好；系统不会替你登录、填验证码或动输入框里的文字，处理好后系统约 10 分钟内检查到页面正常会自动继续任务（最多查 36 次），也可在任务页点继续': 'waiting',
                '页面问题暂停已停止自动检查：本次暂停已自动检查 36 次（约 6 小时）仍未处理好；任务保持暂停，请管理员在执行浏览器处理好后在任务页点继续': 'stopped',
                '页面问题暂停期间未自动检查：执行代码已更新，系统正在自动验收并发布新版本；通过后下次检查页面正常会自动继续任务，暂不需要处理': 'waiting',
                '页面问题暂停期间未自动检查：任务恢复会被拒绝（当前环境与执行器尚未通过核验），页面处理好后也无法自动继续；请管理员处理后在任务页点继续': 'manual',
                '页面问题已处理好，但任务未能自动继续（发布版本已失效）；系统下次检查时再试，也可在任务页点继续': 'manual'}
    for message, outcome in messages.items():
        assert dr._classify({'message': message}) == ('page_problem', outcome)
    manager.db.append('r' * 32, {'at': at('16:00'), 'kind': 'step', 'message': list(messages)[1]})
    manager.db.append('r' * 32, {'at': at('16:30'), 'kind': 'step', 'message': list(messages)[0]})
    report = dr.build(manager.db, manager.cases.list(), DAY, tz=TZ, now=at('23:00') + 7200)
    row = next(r for r in report['anomalies'] if r['category'] == 'page_problem')
    assert row['outcomes'] == {'waiting': 1, 'auto_recovered': 1}
    assert '登录、验证或草稿暂停后自动继续' in dr.render_markdown(report)


def test_hourly_first_contact_cap_event_is_classified():
    # 11-28 第二批 C（11-27 9–10 点 20 次首聊开了 17 次）：本小时首聊到上限的事件归入“首聊每小时上限”，系统自行处理。
    from cloakup import daily_report as dr
    message = '本小时首聊已达上限（4/4），等到下一个整点再继续首聊，收件和回复照常；每天额度是上限不是目标，系统自行控制节奏，不需要处理'
    assert dr._classify({'kind': 'step', 'message': message}) == ('outreach_pacing', 'waiting')
    assert dr.CATEGORIES['outreach_pacing'][1] == 'auto'


def test_action_budget_events_are_classified():
    # 11-28 第二批 D（11-27 9 点一小时 404 次操作）：页面操作每小时、每天到上限的事件归入“页面操作上限”，系统自行处理。
    from cloakup import daily_report as dr
    hour = '本小时页面操作已达上限（150/150），等到下一个整点再操作页面；期间不点击、不输入、不刷新、不打开会话，整点后收件和回复照常继续，系统自行恢复，不需要处理'
    day = '今天的页面操作已达上限（1500/1500），今天不再操作页面，任务保持运行，明天执行时段开始后自动继续，没处理完的来信顺延到明天；已生成待办，明天自动关闭，暂不需要处理'
    assert dr._classify({'kind': 'step', 'message': hour}) == ('action_budget', 'waiting')
    assert dr._classify({'kind': 'step', 'message': day}) == ('action_budget', 'waiting')
    # 11-28 二批终审：打招呼点击被预算拒绝（没点出去）时的事件。
    hello = '页面操作已达上限，本次未点击打招呼、没有发出任何消息；结束本批，预算恢复后再继续首聊'
    assert dr._classify({'kind': 'step', 'message': hello}) == ('action_budget', 'waiting')
    from cloakup import autopilot as ap   # 12-03 回复优先
    assert dr._classify({'kind': 'step', 'message': ap.INBOX_FIRST_MESSAGE}) == ('action_budget', 'waiting')
    assert dr._classify({'kind': 'step', 'message': ap.REPLY_FIRST_MESSAGE}) == ('action_budget', 'waiting')
    # 12-10：只读轮之后先收件、暂不首聊（autopilot.INBOX_AFTER_RESTART_MESSAGE）同样归入等待，不算异常。
    assert dr._classify({'kind': 'step', 'message': ap.INBOX_AFTER_RESTART_MESSAGE}) == ('action_budget', 'waiting')
    # 11-29 Fix round 2（M3）：开始多步操作前余量不够（还没到上限）的说法是“剩下的页面操作不够”，原来没有规则、不进日报。
    from cloakup.account_execution import ActionBudgetExhausted
    for scope in ('hour', 'day'):
        short = '首聊暂缓：' + str(ActionBudgetExhausted(scope, None, need=3)) + '。不算开聊入口失败，预算恢复后系统自行继续，不需要处理'
        assert '剩下的页面操作不够' in short and dr._classify({'kind': 'step', 'message': short}) == ('action_budget', 'waiting')
    assert dr.CATEGORIES['action_budget'][1] == 'auto'


def test_page_advisor_events_are_classified():
    # 11-28 第四批 A：固定自愈用尽后恢复顾问的结果，单独归入“页面恢复顾问”，不混进“沟通页仍打不开”。
    from cloakup import daily_report as dr
    healed = '页面恢复顾问已让 BOSS 沟通页恢复正常（从左侧菜单进入「消息」）；只做了只读导航，未输入、未发送任何消息'
    failed = '页面恢复顾问未能恢复 BOSS 沟通页：页面像是平台升级中；按原规则处理，待办里附有它的判断和页面结构摘要'
    assert dr._classify({'kind': 'step', 'message': healed}) == ('page_advisor', 'auto_recovered')
    assert dr._classify({'kind': 'step', 'message': failed}) == ('page_advisor', 'stopped')
    assert dr.CATEGORIES['page_advisor'][1] == 'partial'


def test_hard_risk_outreach_hold_event_is_classified():
    # 11-28 外挂警告加固 B：硬风控后管理员恢复，当天和次日都不首聊的事件也归入“平台风险提示”。
    from cloakup import autopilot as ap
    assert dr._classify({'kind': 'step', 'message': ap.RISK_HOLD_MESSAGES['hard']}) == ('platform_risk', 'outreach_held')
    assert dr._classify({'kind': 'step', 'message': ap.RISK_HOLD_MESSAGES['general']}) == ('platform_risk', 'outreach_held')
    assert dr._classify({'kind': 'step', 'message': ap.RISK_HOLD_WAIVED_MESSAGE}) == ('platform_risk', 'hold_waived')   # 12-03 管理员破例


def test_low_intensity_wait_events_are_classified():
    # 11-28 警告后降强度：执行器定时休息、本小时整页跳转用完都是系统自己等，不需要人处理。
    rest = '执行器已连续运行约 50 分钟，休息约 15 分钟；休息期间不读取、不点击、不跳转页面，来信等休息结束后处理，系统自行继续，不需要处理'
    navigate = '本小时整页跳转已达上限（6/6），等到下一个整点再操作页面；期间不点击、不输入、不刷新、不打开会话，整点后收件和回复照常继续，系统自行恢复，不需要处理'
    assert dr._classify({'kind': 'step', 'message': rest}) == ('executor_rest', 'waiting') and dr.CATEGORIES['executor_rest'][1] == 'auto'
    assert dr._classify({'kind': 'step', 'message': navigate}) == ('action_budget', 'waiting')


def test_liepin_unknown_dialog_page_check_event_is_classified():
    # 11-29 审阅修复 A1a：暂停期间的只读检查看到看不懂的弹窗后停止自动检查（只能管理员恢复），归入页面问题的“已停止自动检查”，不再是等待中。
    from cloakup import daily_report as dr
    from cloakup.autopilot import UNKNOWN_DIALOG_STOPPED
    assert UNKNOWN_DIALOG_STOPPED.startswith('页面问题暂停已停止自动检查') and '不会自行继续' in UNKNOWN_DIALOG_STOPPED
    assert dr._classify({'message': UNKNOWN_DIALOG_STOPPED}) == ('page_problem', 'stopped')
    assert '弹窗' in dr.CATEGORIES['page_problem'][2] and '只能管理员' in dr.CATEGORIES['page_problem'][2]


def test_liepin_run_refused_events_are_classified_like_boss(monkeypatch):
    # 11-29 猎聘第 2 批 Task 9：排队的猎聘运行轮到时被冷静期或休息拦下，事件按平台显示名写（没有在 猎聘 上执行），与 BOSS 同类归类。
    import time
    from cloakup import workbench as web
    end = time.time() + 86400
    for platform in ('boss', 'liepin'):
        label = web.platform_label(platform)
        cooling = '这次运行没有开始：没有在 ' + label + ' 上执行：' + web.platform_cooldown_text(end, platform) + '；未启动浏览器、未操作页面，需要时请在条件满足后重新发起'
        rest = '这次运行没有开始：没有在 ' + label + ' 上执行：执行器休息中（约 5 分钟后结束），休息期间不操作网站，请稍后再试；未启动浏览器、未操作页面，需要时请在条件满足后重新发起'
        assert dr._classify({'kind': 'step', 'message': cooling}) == ('platform_risk', 'waiting'), platform
        assert dr._classify({'kind': 'step', 'message': rest}) == ('executor_rest', 'waiting'), platform


def test_outreach_rehearsal_events_are_classified_apart_from_first_contact():
    # 11-30 猎聘外联演练 Task 6：演练开始一句、结束一句（结束句随浏览器代办完成一起写），单独归类，不算首聊批次。
    start = '开始首聊演练：岗位「测试职位A」，最多打开 3 份详情；只读页面，不开聊、不发送'
    end = '浏览器代办已完成：首聊演练「测试职位A」；演练完成：搜索 2 次，看了 3 位，建议联系 1 位；未开聊、未发送'
    assert dr._classify({'kind': 'step', 'message': start}) == ('outreach_rehearsal', 'started')
    assert dr._classify({'kind': 'step', 'message': end}) == ('outreach_rehearsal', 'done')
    assert dr._batches([{'message': start}, {'message': end}]) == {'started': 0, 'submitted': 0, 'skipped_after_review': 0, 'screened_out_after_review': 0, 'screening_unavailable': 0}
    assert '演练' in dr.CATEGORIES['outreach_rehearsal'][0]


def test_failed_or_deferred_rehearsal_is_not_filed_as_a_boss_job_errand():
    # 11-30 猎聘外联演练终审 Minor 12：演练没做完、被暂缓的事件也归到首聊演练，不算“浏览器代办（读取、绑定 BOSS 岗位）”。
    failed = '浏览器代办未完成：首聊演练「测试职位A」（任务暂停或停止，演练已取消）；只标记这一条，任务其他工作照常'
    deferred = '浏览器代办暂缓：首聊演练「测试职位A」（本小时剩下的页面操作不够这次连续操作（需要 30 次））；已放回排队，预算恢复后执行器在安全点重做，不需要处理'
    assert dr._classify({'kind': 'step', 'message': failed}) == ('outreach_rehearsal', 'failed')
    assert dr._classify({'kind': 'step', 'message': deferred}) == ('outreach_rehearsal', 'waiting')
    assert dr._classify({'kind': 'step', 'message': '浏览器代办未完成：绑定岗位「示例」（原因）；只标记这一条，任务其他工作照常'}) == ('browser_errand', 'failed')


def test_admin_manual_conversation_event_is_classified():
    # 12-01 3a 设计 5.3：管理员手动发起的会话不接手，单独归类计入日报。
    from cloakup.autopilot import ADMIN_MANUAL_SKIPPED
    assert dr._classify({'kind': 'step', 'message': ADMIN_MANUAL_SKIPPED}) == ('conversation_origin', 'admin_manual')
    assert '管理员手动发起' in dr.CATEGORIES['conversation_origin'][0]


def test_contact_blocked_event_is_classified():
    # 12-01 3a 设计 5.5：发出文字含联系方式被拦下，单独归类计入日报。
    from cloakup.autopilot import CONTACT_BLOCKED
    assert dr._classify({'kind': 'step', 'message': CONTACT_BLOCKED + '（电话号码）；已生成待办'}) == ('contact_blocked', 'manual')
    assert '联系方式' in dr.CATEGORIES['contact_blocked'][0]
    # 12-01 3a 终审 I2b：模型按对话生成的文字被拦下时事件后半句不同（稍后重新生成），归类不变。
    assert dr._classify({'kind': 'step', 'message': CONTACT_BLOCKED + '（网址）；已生成待办，这段文字由系统按对话生成，这位候选人稍后重新生成（间隔逐次拉长，最长 4 小时）'}) == ('contact_blocked', 'manual')


def test_manual_card_event_is_classified():
    # 12-01 3a 设计 5.7：候选人发来卡片类消息转人工，单独归类计入日报。
    from cloakup.autopilot import CARD_MANUAL_REVIEW
    assert dr._classify({'kind': 'step', 'message': CARD_MANUAL_REVIEW}) == ('manual_card', 'manual')
    assert '卡片' in dr.CATEGORIES['manual_card'][0]


def test_liepin_first_contact_events_are_classified():
    # 12-02 猎聘第 3b 批 Task 5：首聊交给管理员代点、招呼语含联系方式、开聊弹窗与岗位记录对不上，各自归类；猎聘回执没看到归到“送达结果未确认”。
    from cloakup.autopilot import CONTACT_SETUP_MISMATCH, FIRST_CONTACT_HANDED, GREETING_CONTACT
    assert dr._classify({'kind': 'step', 'message': FIRST_CONTACT_HANDED + '：候选人 3（岗位「测试职位A」）已逐条核对、Harness 决定联系；系统没有点击任何按钮'}) == ('first_contact_admin', 'manual')
    assert dr._classify({'kind': 'step', 'message': '岗位「测试职位A」的' + GREETING_CONTACT + '（网址）：猎聘首聊没有开聊、没有建发送记录'}) == ('contact_blocked', 'manual')
    assert dr._classify({'kind': 'step', 'message': CONTACT_SETUP_MISMATCH + '（猎聘上的打招呼语与岗位记录不一致）：没有发出消息，发送占位已释放'}) == ('contact_setup', 'manual')
    assert dr._classify({'kind': 'step', 'message': '猎聘首聊没有看到“已发出”的页面回执（点了“立即开聊”后按钮没有变为“继续沟通”），本次消息回执未核实；不重发，结束本批并返回收件检查'}) == ('delivery_unknown', 'manual')
    assert dr.CATEGORIES['first_contact_admin'][1] == 'manual' and '每天最多 1 条' in dr.CATEGORIES['first_contact_admin'][2]
    # 12-02 猎聘第 3b 批 Task 6：首聊记录在“我发起的”会话里对上。
    from cloakup.autopilot import FIRST_CONTACT_MATCHED
    assert dr._classify({'kind': 'step', 'message': FIRST_CONTACT_MATCHED + '：候选人 3（岗位「测试职位A」）的会话沟通职位、最早一条我方消息与首聊记录一致'}) == ('first_contact_admin', 'matched')
    assert dr.CATEGORIES['contact_setup'][1] == 'manual' and '释放发送占位' in dr.CATEGORIES['contact_setup'][2]


def test_outreach_level_change_events_are_classified():
    # 12-02 猎聘第 3b 批 Task 7：级别升降的事件（autopilot.evaluate_outreach_level）归到“首聊额度调整”，升、降分开计。
    from cloakup.autopilot import OUTREACH_LEVEL_REASONS
    up = '猎聘首聊额度从每天 5 个调到 10 个（' + OUTREACH_LEVEL_REASONS['clean_day'].format(day='2026-12-02') + '）；不需要处理'
    # 修正轮 1：降级要管理员核对（设计 6.3），结尾是“已生成待办，请核对”，归为待人工。
    from cloakup.autopilot import OUTREACH_LEVEL_ENDINGS
    down = '猎聘首聊额度从每天 20 个调到 10 个（' + OUTREACH_LEVEL_REASONS['delivery_unknown_two_days'] + '）；' + OUTREACH_LEVEL_ENDINGS['delivery_unknown_two_days']
    assert down.endswith('；已生成待办，请核对') and up.endswith('；不需要处理')
    assert dr._classify({'kind': 'step', 'message': up}) == ('outreach_level', 'raised')
    assert dr._classify({'kind': 'step', 'message': down}) == ('outreach_level', 'lowered')
    # 修正轮 2：第 1 级连续两天回执不明，额度没有再降（autopilot.OUTREACH_LEVEL_FLOOR），单独计一类结果。
    from cloakup.autopilot import OUTREACH_LEVEL_FLOOR
    floor = OUTREACH_LEVEL_FLOOR.format(label='猎聘', daily=5)
    assert floor == '猎聘首聊连续两天有多条回执不明，额度已是最低档（每天 5 个），未再下调；已生成待办，请核对'
    assert dr._classify({'kind': 'step', 'message': floor}) == ('outreach_level', 'kept_lowest') and '最低档' in dr.CATEGORIES['outreach_level'][2]
    assert dr.CATEGORIES['outreach_level'][1] == 'partial' and '管理员只能调低或锁定' in dr.CATEGORIES['outreach_level'][2] and '生成待办' in dr.CATEGORIES['outreach_level'][2]
    # 12-02 终审：平台风险提示让级别退回第 1 级（workbench.LEVEL_RESET_EVENT），单独计一类，不需要处理。
    from cloakup.workbench import LEVEL_RESET_EVENT
    reset = LEVEL_RESET_EVENT.format(label='猎聘', daily=5)
    assert reset == '猎聘首聊额度因平台风险提示退回每天 5 个（第 1 档）；不需要处理' and dr._classify({'kind': 'step', 'message': reset}) == ('outreach_level', 'reset')
    assert '没有在运行的任务时当场' in dr.CATEGORIES['outreach_level'][2]


@pytest.fixture
def report(env, liepin_adapter):
    """有一个猎聘岗位的日报场景：当天系统发出 2 条首聊、管理员代点 1 条、回执不明 1 条、前一天 1 条；级别 2。"""
    manager, _ = env
    case = manager.cases.create('https://h.liepin.com/job/showlistpage', '测试职位A');case = manager.cases.load(case['id'])
    case['platform_job'] = {'platform': 'liepin', 'encrypt_id': '1', 'title': '测试职位A'};manager.cases.save(case);case = manager.cases.load(case['id'])
    assert case.get('platform') == 'liepin'
    def first(n, clock, status='sent', actor='automation', day=DAY):
        t = at(clock, day);return {'id': 'p%d' % n, 'outbox': [{'id': 'm%d' % n, 'intent': 'first_contact', 'status': status, 'approval_actor': actor,
                                                                **({'claimed_at': t} if actor == 'automation' else {}), **({'sent_at': t} if status == 'sent' else {})}], 'inbox': []}
    case['candidates'] = {'p1': first(1, '09:40'), 'p2': first(2, '10:40'), 'p3': first(3, '11:00', actor='admin_on_behalf'), 'p4': first(4, '11:20', status='delivery_unknown'),
                          'p5': first(5, '10:00', day=date(2026, 11, 19))}
    manager.cases.save(case)
    manager.db.put('outreach_level', 'liepin', {'id': 'liepin', 'level': 2})
    return manager


def test_daily_report_shows_liepin_level(report):
    # 12-02 猎聘第 3b 批 Task 7：日报概览多一行级别、每天上限、当天已发（确认发出的首聊，含管理员代点的；回执不明和别的日子不算）。
    built = dr.build(report.db, report.cases.list(), DAY, now=at('23:59'))
    assert [r for r in built['outreach_levels'] if r['platform'] == 'liepin'] == [{'platform': 'liepin', 'label': '猎聘', 'level': 2, 'daily': 10, 'sent': 3}]
    text = dr.render_markdown(built)
    assert '- 猎聘首聊级别：L2（每天上限 10），今日已发 3' in text.split('## 异常与自动修复')[0]


def test_daily_report_has_no_level_line_without_liepin_jobs(env):
    # 只有 BOSS 岗位时只有 BOSS 一行（12-03 起 BOSS 也有级别，第 1 级每天 8），没有猎聘那一行；旧日报（没有这个字段）照常渲染。
    manager, _ = env
    built = dr.build(manager.db, manager.cases.list(), DAY, now=at('23:59'))
    assert [r['platform'] for r in built['outreach_levels']] == ['boss'] and built['outreach_levels'][0]['daily'] == 8
    assert '猎聘首聊级别' not in dr.render_markdown(built) and '- BOSS首聊级别：L1（每天上限 8）' in dr.render_markdown(built)
    built.pop('outreach_levels');assert '首聊级别' not in dr.render_markdown(built)


def test_unsubmitted_contact_does_not_break_the_report_issue57_12_21(env):
    # 12-21 现场（issue #57）：当天出现“开聊弹窗里没能完成选择”，这一类的可修复性误写成 retry，异常表排序抛 KeyError，日报每约 10 分钟失败一次。
    manager, case = env
    manager.db.append('r' * 32, {'at': at('15:40'), 'kind': 'step', 'message': '猎聘开聊弹窗里没能完成选择（contact.job_option）：未点“立即开聊”，没有发出消息，发送占位已释放；这一位稍后再试，结束本批'})
    report = dr.build(manager.db, manager.cases.list(), DAY, tz=TZ, now=at('23:00') + 7200)
    [row] = [r for r in report['anomalies'] if r['category'] == 'contact_not_submitted']
    assert row['fixability'] == 'partial' and row['outcomes'] == {'retry': 1}
    [line] = [text for text in dr.render_markdown(report).splitlines() if row['name'] in text and text.startswith('|')]
    assert dr.FIXABILITY['partial'] in line


def test_every_category_has_a_known_fixability_issue57_12_21():
    assert {name: entry[1] for name, entry in dr.CATEGORIES.items() if entry[1] not in dr.FIXABILITY} == {}
    assert {category for category, *_rest in dr.EVENT_RULES} <= set(dr.CATEGORIES)  # 规则指向没登记的类别同样会让日报失败


def test_missing_plan_event_is_classified_issue75_12_22():
    from cloakup import autopilot as ap, daily_report as dr
    assert dr._classify({'kind': 'step', 'message': ap.PLAN_MISSING_MESSAGE}) == ('plan_missing', 'manual')


def test_missing_job_facts_event_is_classified_12_27():
    from cloakup import autopilot as ap, daily_report as dr
    assert dr._classify({'kind': 'step', 'message': '岗位「甲」' + ap.FACTS_MISSING}) == ('job_facts_missing', 'manual')
