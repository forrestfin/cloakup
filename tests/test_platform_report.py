# 12-07 管理员：每个平台每天一份平台日报（程序错误与中断、业务漏斗、机器人特征分析），执行时段结束后生成，用飞书按邮箱发给管理员（消息＋HTML 附件）。
# 对外发送：报告里不得出现候选人姓名、称呼、联系方式；只读本地记录。
import json
import time
from datetime import date, datetime
from types import SimpleNamespace as NS

import pytest

from cloakup import platform_report as pr
from cloakup.attention import AttentionStore
from cloakup.sourcing import CaseStore
from cloakup.task_notifications import DeliveryError

DAY = date(2026, 12, 7)


def at(hh, mm, ss=0):
    return datetime(2026, 12, 7, hh, mm, ss, tzinfo=pr._tz()).timestamp()


def write_logs(root, category, rows):
    folder = root / 'logs';folder.mkdir(exist_ok=True)
    with open(folder / f'{category}-{DAY.isoformat()}.jsonl', 'a', encoding='utf-8') as f:
        for row in rows:f.write(json.dumps(row, ensure_ascii=False) + '\n')


@pytest.fixture
def env(tmp_path):
    store = CaseStore(tmp_path);db = store.db
    boss = store.create('https://www.zhipin.com/web/chat/job/edit?encryptId=j1', '测试职位A');store.bind_job(boss, {'title': '测试职位A', 'requirements': '要求'})
    lp = store.create('https://h.liepin.com/job/showlistpage', '测试职位B');store.bind_job(lp, {'title': '测试职位B', 'requirements': '要求'});lp['platform'] = 'liepin'
    p = store.add_candidate(lp, 'liepin-res:p1', 'https://h.liepin.com/im/showmsgnewpage', {'display_name': '张三丰', 'summary': '41岁 工作19年 本科'})
    p['outbox'].append({'id': 'm1', 'intent': 'first_contact', 'status': 'sent', 'text': '你好', 'claimed_at': at(10, 0), 'sent_at': at(10, 0)})
    store.save(lp)
    db.put('account_task', 'tb', {'id': 'tb', 'environment_id': 'boss:default', 'status': 'running', 'case_ids': [boss['id']], 'history': []})
    db.put('account_task', 'tl', {'id': 'tl', 'environment_id': 'liepin:default', 'status': 'running', 'case_ids': [lp['id']], 'history': [
        {'at': at(10, 30), 'status': 'paused', 'actor': 'system', 'reason': 'executor_error:SourcingError'}, {'at': at(10, 33), 'status': 'running', 'actor': 'system', 'reason': 'auto_restart_browser_closed'}]})
    acts = [{'at': at(10, 0) + i * 5, 'mode': 'liepin_autopilot', 'run_id': 'rl', 'message': '浏览器操作：click'} for i in range(60)]  # 每 5 秒一次，非常均匀
    write_logs(tmp_path, 'event', acts + [
        {'at': at(10, 30), 'mode': 'liepin_autopilot', 'run_id': 'rl', 'message': 'SourcingError: 执行浏览器在空闲时已关闭（没有进行中的操作）'},
        {'at': at(11, 0), 'mode': 'liepin_autopilot', 'run_id': 'rl', 'message': '张三丰 不符合本岗位必须项'},
        {'at': at(10, 0), 'mode': 'boss_autopilot', 'run_id': 'rb', 'message': '浏览器操作：navigate'}])
    write_logs(tmp_path, 'error', [
        {'at': at(10, 30), 'category': 'error', 'exception': 'SourcingError', 'detail': '张三丰 会话核验', 'mode': 'liepin_autopilot', 'stage': 'sync_history', 'frames': [{'file': 'liepin_chat.py', 'function': 'read_conversation', 'line': 757}]},
        {'at': at(10, 40), 'category': 'error', 'exception': 'SourcingError', 'mode': 'liepin_autopilot', 'frames': [{'file': 'liepin_chat.py', 'function': 'read_conversation', 'line': 757}]},
        {'at': at(9, 30), 'category': 'error', 'exception': 'TargetClosedError', 'mode': 'boss_autopilot', 'frames': [{'file': 'autopilot.py', 'function': 'run', 'line': 1}]}])
    write_logs(tmp_path, 'state', [{'at': at(10, 33), 'type': 'auto_restart', 'step': 'started', 'task_id': 'tl'}])
    write_logs(tmp_path, 'model', [{'at': at(10, 1), 'type': 'harness_call', 'finish_reason': 'failed', 'elapsed_ms': 130000, 'error': 'TimeoutError: '},
                                   {'at': at(10, 5), 'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': 20000}])
    return NS(db=db, cases=store, root=tmp_path), boss, lp


def test_report_is_per_platform_with_errors_pauses_and_model_calls(env):
    manager, boss, lp = env
    r = pr.build(manager.db, manager.cases.list(), manager.root, DAY, 'liepin', now=at(21, 0))
    assert r['id'] == '2026-12-07:liepin' and r['complete']
    assert r['errors'] == [{'exception': 'SourcingError', 'where': 'liepin_chat.py:read_conversation:757', 'file': 'liepin_chat.py', 'function': 'read_conversation', 'count': 2, 'first': at(10, 30), 'last': at(10, 40), 'stage': 'sync_history'}]
    assert [p['minutes'] for p in r['pauses']] == [3] and r['restarts']['auto_restart'] == {'started': 1}
    assert {'code': 'browser_idle_closed', 'name': '浏览器在空闲时断开', 'count': 1} in r['signals'] and r['model']['timeouts'] == 1 and r['model']['max_seconds'] == 130
    assert r['funnel']['totals']['first_contacts'] == 1 and r['funnel']['jobs'] == ['测试职位B']
    assert r['behaviour']['metrics']['path_repeat_share'] == 1.0  # 60 次同样的点击：所有 6 步窗口都一样，占比 100%，不会超过
    b = pr.build(manager.db, manager.cases.list(), manager.root, DAY, 'boss', now=at(21, 0))
    assert [e['exception'] for e in b['errors']] == ['TargetClosedError'] and b['behaviour']['metrics']['page_actions'] == 1


def test_mechanical_rhythm_and_actions_outside_the_window_are_flagged(env, monkeypatch):
    from cloakup import task_policy as tp
    monkeypatch.setattr(tp, 'LIEPIN_WINDOW_CEILING', tp.LIEPIN_WINDOW_CEILING_DEFAULT)
    manager, _b, _l = env
    write_logs(manager.root, 'event', [{'at': at(21, 30), 'mode': 'liepin_autopilot', 'run_id': 'rl', 'message': '浏览器操作：click'}])
    r = pr.build(manager.db, manager.cases.list(), manager.root, DAY, 'liepin', now=at(22, 0))
    names = {f['name']: f['level'] for f in r['behaviour']['flags']}
    assert names['执行时段外有页面操作'] == 'high' and names['操作间隔过于均匀'] == 'medium' and r['behaviour']['level'] == 'high'
    assert r['behaviour']['metrics']['median_gap_seconds'] == 5.0 and r['behaviour']['metrics']['outside_window_actions'] == 1
    # 岗位维护代办（执行器在时段外等待时做，阶段 outside_window；或单独的代办运行）时段外允许，单独计数、不算异常。
    write_logs(manager.root, 'event', [{'at': at(21, 40), 'mode': 'liepin_autopilot', 'run_id': 'rl', 'stage': 'outside_window', 'message': '浏览器操作：navigate'},
                                       {'at': at(21, 41), 'mode': 'liepin_errand', 'run_id': 're', 'message': '浏览器操作：navigate'}])
    m = pr.build(manager.db, manager.cases.list(), manager.root, DAY, 'liepin', now=at(22, 0))['behaviour']['metrics']
    assert m['outside_window_actions'] == 1 and m['maintenance_outside_window'] == 2


def test_report_never_contains_candidate_names(env):
    manager, _b, _l = env
    r = pr.build(manager.db, manager.cases.list(), manager.root, DAY, 'liepin', now=at(21, 0))
    for text in (r['markdown'], r['html'], pr.summary_text(r)):assert '张三丰' not in text and '张三' not in text
    assert r['html'].startswith('<!doctype html>') and '<table>' in r['html'] and '<h1>' in r['html']


def test_generated_after_the_window_and_sent_by_feishu_email_once(env):
    manager, _b, _l = env
    assert pr.ensure(manager, now=at(20, 0)) and not any(r['id'].startswith('2026-12-07') for r in manager.db.list(pr.KIND))  # 20:30 前不生成当天的
    with pytest.raises(ValueError):pr.save_settings(manager.db, {'enabled': True})
    with pytest.raises(ValueError):pr.save_settings(manager.db, {'recipient': 'not-an-email'})
    pr.save_settings(manager.db, {'recipient': 'admin@example.com', 'enabled': True})
    assert pr.settings(manager.db)['since'] == datetime.now(pr._tz()).date().isoformat()
    manager.db.put(pr.SETTINGS, 'default', {**manager.db.get(pr.SETTINGS, 'default'), 'since': '2026-12-07'})  # 打开发送的那天＝报告当天
    calls = []
    class Client:
        def upload(self, record, data):calls.append(('upload', record['filename'], b'<!doctype html>' in data));return 'fk'
        def send(self, receiver, kind, msg_type, content, uuid):calls.append(('send', receiver, kind, msg_type));return 'om_' + msg_type
    done = pr.ensure(manager, now=at(20, 31), client=Client())
    assert '2026-12-07:liepin:sent' in done and '2026-12-07:boss:sent' in done and not any(d.startswith('2026-12-06') and d.endswith(':sent') for d in done)  # 打开前的旧报告不自动发
    assert ('send', 'admin@example.com', 'email', 'text') in calls and ('send', 'admin@example.com', 'email', 'file') in calls
    assert ('upload', '猎聘平台日报-2026-12-07.html', True) in calls
    assert manager.db.get(pr.KIND, '2026-12-07:liepin')['delivery']['status'] == 'sent'
    assert (manager.root / 'reports' / '2026-12-07-liepin.html').exists() and (manager.root / 'reports' / '2026-12-07-boss.md').exists()
    calls.clear();pr.ensure(manager, now=at(20, 50), client=Client())
    assert not [c for c in calls if c[0] == 'send' and c[2] == 'email' and '2026-12-07' in str(c)]  # 已发出的不重复发


def test_failed_delivery_retries_then_raises_a_todo(env):
    manager, _b, _l = env
    pr.save_settings(manager.db, {'recipient': 'admin@example.com', 'enabled': True})
    manager.db.put(pr.SETTINGS, 'default', {**manager.db.get(pr.SETTINGS, 'default'), 'since': '2026-12-05'})
    class Broken:
        def upload(self, record, data):raise DeliveryError('飞书拒绝请求，请检查应用权限与接收目标（HTTP 403）', retryable=True)
    now = at(20, 31)
    for _ in range(len(pr.SEND_RETRY_SECONDS) + 1):
        pr.ensure(manager, now=now, client=Broken());now += 4000
    delivery = manager.db.get(pr.KIND, '2026-12-07:liepin')['delivery']
    assert delivery['status'] == 'failed' and delivery['attempts'] == len(pr.SEND_RETRY_SECONDS) + 1
    todos = [t for t in AttentionStore(manager.db).reconcile([], manager.cases.list()) if t['kind'] == 'platform_report_failed' and t['status'] != 'resolved']
    assert len(todos) == pr.BACKFILL_DAYS * len(pr.PLATFORMS) and '没能发出' in todos[0]['title']  # 回补的 3 天 × 2 个平台
    pr.save_settings(manager.db, {'enabled': False})
    assert not [t for t in AttentionStore(manager.db).reconcile([], manager.cases.list()) if t['kind'] == 'platform_report_failed' and t['status'] != 'resolved']


def test_repeated_opens_of_one_conversation_are_reported_12_09(env):
    # 12-08 BOSS 现场：日报只给出“已读不回 26/42”，看不出是两个会话因“追聊到期”各打开 13 次、一个因“资料或回执待核验”打开 15 次。
    manager, _b, lp = env
    case = manager.cases.load(lp['id']);pid = next(iter(case['candidates']))
    for i in range(7):manager.cases.audit(case, 'conversation_visit', candidate_id=pid, chat_id='c1', triggers=['追聊到期'], result='verified', at=at(10, i))
    manager.cases.audit(case, 'conversation_visit', candidate_id='other', chat_id='c2', triggers=['新未读', '列表摘要变化'], result='verified', at=at(10, 9))
    # 夹具里这位当天有发出的消息，不算没有结果；另一位当天什么都没发，只因待核验被打开 3 次。
    for i in range(3):manager.cases.audit(case, 'conversation_visit', candidate_id='quiet', chat_id='c3', triggers=['资料或回执待核验'], result='verified', at=at(10, i))
    # 12-12：审计记录在自己的表里、只追加；测试要把时间挪到报告那天，直接重写这几行。
    from cloakup.storage import case_audit as audit_table
    rows = manager.cases.audit_entries(lp['id'])
    with manager.db.engine.begin() as c:c.execute(audit_table.delete().where(audit_table.c.case_id == lp['id']))
    for a in rows:
        if a.get('kind') == 'conversation_visit':a['at'] = at(10, 5)
    manager.db.audit_import(lp['id'], rows)
    r = pr.build(manager.db, manager.cases.list(), manager.root, DAY, 'liepin', now=at(22, 0))
    m = r['behaviour']['metrics']
    assert m['conversation_opens'] == 11 and m['max_opens_one_conversation'] == 7 and m['open_reasons'] == {'追聊到期': 7, '资料或回执待核验': 3, '新未读': 1, '列表摘要变化': 1}
    assert m['first_action'] == '10:00' and m['last_action'] == '10:04'
    assert m['idle_opens'] == 3   # 只因追聊到期／待核验打开、当天没发出任何消息的次数（设计日报配套“无结果打开次数”）
    assert any(f['name'] == '同一会话反复打开' and f['level'] == 'medium' for f in r['behaviour']['flags'])
    text = pr.render_markdown(r)
    assert '共打开 11 次，同一会话最多 7 次，没有结果的打开 3 次' in text and '追聊到期 7' in text and '第一次操作 10:00' in text and '张三丰' not in text


def test_chase_burst_and_repeated_chase_text_are_reported_12_11(env):
    # 12-11 猎聘现场：38 条主动追聊同一句，11:02–11:15 连发 13 条，日报看不出来。
    manager, _b, lp = env
    case = manager.cases.load(lp['id']);p = next(iter(case['candidates'].values()))
    for i in range(16):
        p['outbox'].append({'id': f'n{i}', 'intent': 'follow_up', 'status': 'sent', 'text': '同一句追聊', 'claimed_at': at(11, 2 + i), 'sent_at': at(11, 2 + i), 'decision': {'nudge': True}})
    p['outbox'].append({'id': 'r1', 'intent': 'follow_up', 'status': 'sent', 'text': '回复来信', 'claimed_at': at(14, 0), 'sent_at': at(14, 0), 'decision': {}})
    manager.cases.save(case)
    r = pr.build(manager.db, manager.cases.list(), manager.root, DAY, 'liepin', now=at(22, 0))
    m = r['behaviour']['metrics']
    assert (m['chases'], m['chase_peak_hour'], m['same_chase_max']) == (16, 16, 16)
    names = {f['name']: f['level'] for f in r['behaviour']['flags']}
    assert names['主动追聊集中发送'] == 'medium' and names['同一句追聊重复'] == 'low'
    assert '主动追聊 16 条，1 小时内最多 16 条，同一句最多重复 16 次' in pr.render_markdown(r)


def test_report_mentions_account_handover_12_12(env):
    """12-12 账号交接：当天本平台每次交接一行；回滚、未完成按同一交接编号标注；另一个平台不出现。"""
    manager, boss, lp = env
    base = {'type': 'account_handover', 'platform': 'liepin', 'actor': 'system'}
    write_logs(manager.root, 'state', [
        {**base, 'at': at(14, 5), 'step': 'marked', 'handover_id': 'h1', 'candidates': 7, 'counters': ['action_budget', 'outreach_level'], 'docs': 2},
        {**base, 'at': at(15, 0), 'step': 'rolled_back', 'handover_id': 'h1'},
        {**base, 'at': at(16, 0), 'step': 'aborted', 'handover_id': 'h2', 'failed_step': 'rename'},
        {**base, 'at': at(18, 0), 'step': 'rolled_back', 'handover_id': 'h4'},
        {**base, 'at': at(17, 0), 'step': 'marked', 'handover_id': 'h3', 'candidates': 3, 'counters': ['platform_quota']}])
    manager.db.put('account_handover', 'h2', {'id': 'h2', 'error': '目录被占用' * 10})  # 错误原文只在交接记录里，日志不放
    md = pr.build(manager.db, manager.cases.list(), manager.root, DAY, 'liepin', now=at(21, 0))['markdown']
    assert '账号交接：14:05，标记候选人 7 位，清零 action_budget、outreach_level（已回滚）' in md
    assert '账号交接（16:00）未完成：' + ('目录被占用' * 10)[:30] in md and '账号交接（18:00）已回滚' in md and '0 位' not in md
    assert '账号交接：17:00，标记候选人 3 位，清零 platform_quota' in md
    assert '账号交接' not in pr.build(manager.db, manager.cases.list(), manager.root, DAY, 'boss', now=at(21, 0))['markdown']


def test_first_contact_submit_rate_is_reported_12_20(env):
    # issue #42：12-15 起开聊弹窗里选不到职位，一直没提交，日报上看不出来。
    manager, boss, lp = env
    build = lambda: pr.build(manager.db, manager.cases.list(), manager.root, DAY, 'liepin', now=at(21, 0))
    r = build();assert r['submit'] == {'submitted': 1, 'refused': 0, 'causes': {}} and '多数开聊没有提交' not in r['markdown']
    row = lambda m, **kw: {'at': at(11, m), 'type': 'first_contact_refused', 'case_id': lp['id'], 'platform': 'liepin', **kw}
    write_logs(manager.root, 'state', [row(1, reason='contact_not_submitted', cause='contact.job_option'), row(2, reason='contact_not_submitted', cause='contact.job_option'), row(3, reason='contact_setup_mismatch', mismatch='job'),
                                       row(4, reason='greeting_alternate_unavailable', mismatch='greeting')])
    r = build()
    assert r['submit'] == {'submitted': 1, 'refused': 4, 'causes': {'没能完成选择（contact.job_option）': 2, '职位对不上': 1, '备用招呼语对不上': 1}}
    assert '开聊提交：成功 1，没有提交 4（没能完成选择（contact.job_option） 2' in r['markdown'] and '⚠️ 多数开聊没有提交' in r['markdown']
    assert pr.build(manager.db, manager.cases.list(), manager.root, DAY, 'boss', now=at(21, 0))['submit']['refused'] == 0


def test_flags_signals_and_errors_carry_stable_codes_12_26(env):
    # 日报入库：跨天、跨机器认同一个问题靠固定代号，不靠文字。
    manager, _, _ = env;r = pr.build(manager.db, manager.cases.list(), manager.root, DAY, 'liepin', now=at(21, 0))
    assert 'uniform_gap' in {f['code'] for f in r['behaviour']['flags']}
    assert {'browser_idle_closed'} <= {s['code'] for s in r['signals']}
    assert (r['errors'][0]['file'], r['errors'][0]['function']) == ('liepin_chat.py', 'read_conversation')
    assert [c for c, _, _ in pr.SIGNALS] == ['browser_idle_closed', 'browser_license', 'unknown_popup', 'login', 'risk_notice', 'account_incident', 'verify_failed', 'action_budget', 'navigate_budget', 'executor_error', 'auto_restart']


def test_retry_file_after_text_success_reloads_checkpoint(env):
    manager, _, _ = env
    pr.save_settings(manager.db, {'recipient': 'admin@example.com', 'enabled': True})
    r = pr.generate(manager, DAY, 'boss', now=at(20, 31))
    sent = []

    class Client:
        def upload(self, record, data):
            return 'fk'

        def send(self, receiver, kind, part, content, uuid):
            sent.append(part)
            if len(sent) == 2:
                assert manager.db.get(pr.KIND, r['id'])['delivery']['text_id'] == 'id-text'
                raise DeliveryError('timeout', retryable=True)
            return 'id-' + part

    retry = pr.deliver(manager, r, client=Client(), now=at(20, 31))
    fresh = manager.db.get(pr.KIND, r['id'])
    class UploadFails(Client):
        def upload(self, record, data):
            raise DeliveryError('upload unavailable', retryable=True)

    retry = pr.deliver(manager, fresh, client=UploadFails(), now=retry['next_at'])
    assert retry['text_id'] == 'id-text'
    done = pr.deliver(manager, manager.db.get(pr.KIND, r['id']), client=Client(), now=retry['next_at'])
    assert sent == ['text', 'file', 'file']
    assert done['message_ids'] == ['id-text', 'id-file']


@pytest.mark.parametrize('crash', [True, False])
def test_uncertain_send_is_not_replayed_on_restart(env, crash):
    manager, _, _ = env
    pr.save_settings(manager.db, {'recipient': 'admin@example.com', 'enabled': True})
    manager.db.put(pr.SETTINGS, 'default', {**manager.db.get(pr.SETTINGS, 'default'), 'since': str(DAY)})
    r = pr.generate(manager, DAY, 'boss', now=at(20, 31))
    calls = []

    class Client:
        def upload(self, record, data):
            return 'fk'

        def send(self, receiver, kind, part, content, uuid):
            calls.append(part)
            if crash:
                raise InterruptedError()
            raise DeliveryError('sensitive-test-message', ambiguous=True)

    if crash:
        with pytest.raises(InterruptedError):
            pr.deliver(manager, r, client=Client(), now=at(20, 31))
    else:
        pr.deliver(manager, r, client=Client(), now=at(20, 31))
    delivery = manager.db.get(pr.KIND, r['id'])['delivery']
    assert delivery['status'] == 'failed' and delivery['uncertain_part'] == 'text'
    assert 'sensitive-test-message' not in str(delivery)
    from unittest.mock import patch
    with patch.object(pr, 'PLATFORMS', ('boss',)):
        pr.ensure(manager, now=at(21, 45), client=Client())
    assert calls == ['text']


def test_stale_snapshot_respects_file_retry_and_cooldown(env):
    manager, _, _ = env
    pr.save_settings(manager.db, {'recipient': 'admin@example.com', 'enabled': True})
    original = pr.generate(manager, DAY, 'boss', now=at(20, 31))
    calls = []

    class Client:
        def upload(self, record, data):
            return 'fk'

        def send(self, receiver, kind, part, content, uuid):
            calls.append((part, uuid))
            if len(calls) == 2:
                raise DeliveryError('rate limited', retryable=True)
            return 'id-' + part

    retry = pr.deliver(manager, original, client=Client(), now=at(20, 31))
    assert pr.deliver(manager, original, client=Client(), now=retry['next_at'] - 1) == retry
    sent = pr.deliver(manager, original, client=Client(), now=retry['next_at'])
    assert sent['message_ids'] == ['id-text', 'id-file']
    assert pr.deliver(manager, original, client=Client(), now=at(23, 50)) == sent
    assert [part for part, _ in calls] == ['text', 'file', 'file']
    assert calls[0][1] != calls[1][1] == calls[2][1]


@pytest.mark.parametrize('crash', [True, False])
def test_uncertain_attachment_stays_stopped_after_midnight_recalculation(env, crash):
    manager, _, _ = env
    pr.save_settings(manager.db, {'recipient': 'admin@example.com', 'enabled': True})
    original = pr.generate(manager, DAY, 'boss', now=at(20, 31))
    calls = []

    class Client:
        def upload(self, record, data):
            return 'fk'

        def send(self, receiver, kind, part, content, uuid):
            calls.append(part)
            if part == 'text':
                return 'id-text'
            if crash:
                raise InterruptedError()
            raise DeliveryError('private-error', ambiguous=True)

    if crash:
        with pytest.raises(InterruptedError):
            pr.deliver(manager, original, client=Client(), now=at(20, 31))
    else:
        pr.deliver(manager, original, client=Client(), now=at(20, 31))
    rebuilt = pr.generate(manager, DAY, 'boss', now=at(20, 31) + 86400)
    failed = rebuilt['delivery']
    assert failed['status'] == 'failed' and failed['uncertain_part'] == 'file'
    assert failed['text_id'] == 'id-text' and 'private-error' not in str(failed)
    assert pr.deliver(manager, original, client=Client(), now=at(20, 31) + 86400) == failed
    assert calls == ['text', 'file']


def test_recipient_change_stops_outstanding_retry_until_manual_reset(env):
    manager, _, _ = env
    pr.save_settings(manager.db, {'recipient': 'old@example.com', 'enabled': True})
    original = pr.generate(manager, DAY, 'boss', now=at(20, 31))
    calls = []

    class Client:
        def upload(self, record, data):
            return 'fk'

        def send(self, receiver, kind, part, content, uuid):
            calls.append((receiver, part, uuid))
            if len(calls) == 2:
                raise DeliveryError('rate limited', retryable=True)
            return 'id-' + part

    retry = pr.deliver(manager, original, client=Client(), now=at(20, 31))
    pr.save_settings(manager.db, {'recipient': 'new@example.com'})
    stopped = pr.deliver(manager, original, client=Client(), now=retry['next_at'])
    assert stopped['status'] == 'failed' and stopped['recipient'] == 'old@example.com'
    assert len(calls) == 2
    fresh = manager.db.get(pr.KIND, original['id'])
    with pytest.raises(ValueError, match='verified'):
        pr.deliver(manager, fresh, client=Client(), manual=True)
    assert pr.deliver(manager, fresh, client=Client(), manual=True, verified=True)['status'] == 'sent'
    assert [(receiver, part) for receiver, part, _ in calls[2:]] == [
        ('new@example.com', 'text'), ('new@example.com', 'file')]
    assert len({uuid for _, _, uuid in calls}) == 4


def test_legacy_retry_never_auto_replays_new_uuid(env, monkeypatch):
    manager, _, _ = env
    pr.save_settings(manager.db, {'recipient': 'admin@example.com', 'enabled': True})
    manager.db.put(pr.SETTINGS, 'default', {**manager.db.get(pr.SETTINGS, 'default'), 'since': str(DAY)})
    original = pr.generate(manager, DAY, 'boss', now=at(20, 31))
    prior = dict(status='retrying', recipient='admin@example.com', attempts=1, next_at=0)
    manager.db.put(pr.KIND, original['id'], {**original, 'delivery': prior})
    monkeypatch.setattr(pr, 'PLATFORMS', ('boss',))
    pr.ensure(manager, now=at(21, 0), client=object())
    stored = manager.db.get(pr.KIND, original['id'])
    assert stored['delivery']['status'] == 'failed' and stored['delivery']['next_at'] is None
    with pytest.raises(ValueError, match='verified'):
        pr.deliver(manager, stored, client=object(), manual=True)
    with pytest.raises(ValueError, match='状态已变化'):
        pr.deliver(manager, original, client=object(), manual=True, verified=True)


def test_verified_manual_file_retry_keeps_text_receipt(env):
    manager, _, _ = env
    pr.save_settings(manager.db, {'recipient': 'admin@example.com', 'enabled': False})
    original = pr.generate(manager, DAY, 'boss', now=at(20, 31))
    calls = []

    class Client:
        def upload(self, record, data):
            return 'fk'

        def send(self, receiver, kind, part, content, uuid):
            calls.append(part)
            if len(calls) == 2:
                raise DeliveryError('unconfirmed', ambiguous=True)
            return 'id-' + part

    failed = pr.deliver(manager, original, client=Client(), manual=True)
    assert failed['delivery_version'] == 2 and failed['uncertain_part'] == 'file'
    fresh = manager.db.get(pr.KIND, original['id'])
    with pytest.raises(ValueError, match='verified'):
        pr.deliver(manager, fresh, client=Client(), manual=True)
    sent = pr.deliver(manager, fresh, client=Client(), manual=True, verified=True)
    assert calls == ['text', 'file', 'file']
    assert sent['message_ids'] == ['id-text', 'id-file']
