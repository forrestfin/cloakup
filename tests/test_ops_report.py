# 12-26 管理员：每台机器的平台日报上传到私有仓库，按固定代号归并成问题单。
# 对外发送：只带白名单里的数字、时间、代号、岗位名和代码位置；候选人信息、原文、令牌一律不出本机。
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from cloakup import ops_report as ops
from cloakup import platform_report as pr
from cloakup.sourcing import CaseStore

DAY = date(2026, 12, 7)
VERSION = {'commit': 'aaaaaaa', 'recent': ['aaaaaaa', 'bbbbbbb']}
KEYS = {'schema', 'machine', 'platform', 'day', 'generated_at', 'late', 'state', 'code', 'metrics', 'level', 'jobs', 'counts', 'funnel', 'model', 'restarts', 'pauses', 'problems', 'compared'}


def at(hh, mm=0, day=DAY):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=pr._tz()).timestamp()


def report(platform='boss', day=DAY, **over):
    metrics = {'page_actions': 100, 'first_contacts': 4, 'max_opens_one_conversation': 2, 'peak_per_5min': 20, 'navigations': 3, 'peak_hour': (10, 30), 'open_reasons': {'追聊到期': 2}, 'hours': {'10': 100}, 'first_action': '09:40', 'gap_cv': None}
    base = {'id': f'{day}:{platform}', 'version': pr.VERSION, 'day': day.isoformat(), 'platform': platform, 'label': 'BOSS 直聘', 'generated_at': at(20, 31, day), 'complete': True,
            'errors': [], 'signals': [], 'risks': {}, 'submit': None, 'restarts': {'service_restarts': 1, 'auto_restart': {'started': 1}}, 'handovers': [], 'pauses': [], 'validations': [],
            'model': {'calls': 5, 'failed': 1, 'timeouts': 0, 'max_seconds': 9, 'median_seconds': 4},
            'funnel': {'jobs': ['测试职位A'], 'totals': {'first_contacts': 4}, 'unanswered_replies': 0, 'screening': {'reviewed': 6, 'rejected': 2}, 'rejected_by': {}, 'searches': 1, 'search_results_median': 80, 'ask_resume': {'pending': 1}},
            'behaviour': {'metrics': metrics, 'flags': [], 'level': 'low'}, 'todos': {}, 'todo_kinds': {}, 'markdown': '', 'html': ''}
    base['behaviour']['metrics'].update(over.pop('metrics', {}));base['funnel'].update(over.pop('funnel', {}))
    if 'flags' in over:base['behaviour']['flags'] = over.pop('flags')
    base.update(over)
    return base


def payload(r=None, **over):
    return ops.payload(r or report(), **{'machine': 'pc-1', 'state': 'expected', 'version': VERSION, 'history': [], **over})


def problems(r=None, **over):
    return {p['key']: p for p in payload(r, **over)['problems']}


def test_payload_has_only_allowed_keys():
    data = payload(report(secret='x-secret'))
    assert set(data) == KEYS and 'x-secret' not in json.dumps(data)
    assert 'open_reasons' not in data['metrics'] and data['metrics']['page_actions'] == 100


def test_payload_drops_free_text():
    r = report(todos={'张三丰 的简历没归档': 1}, todo_kinds={'resume_archive': 1}, handovers=[{'id': 'h', 'outcome': ('aborted', '张三丰')}], funnel={'rejected_by': {'张三丰必须项': 3, '别的': 1}},
               pauses=[{'paused': '10:00', 'resumed': '10:05', 'minutes': 5, 'reason': '张三丰', 'cause': 'platform_risk', 'resumed_by': '张三丰'}])
    data = payload(r)
    assert '张三丰' not in json.dumps(data, ensure_ascii=False) and '张三丰' not in ops.render(data)
    assert data['funnel']['rejected_by'] == [3, 1] and data['counts']['todos'] == {'resume_archive': 1}
    assert data['pauses'] == [{'minutes': 5, 'cause': 'platform_risk', 'resumed_by': None}]


def test_problems_use_stable_keys_and_priorities():
    r = report(risks={'risk_notice': 1, 'account_incident': 2},
               flags=[{'code': 'outside_window', 'level': 'high'}, {'code': 'reopen', 'level': 'medium'}, {'code': 'path_repeat', 'level': 'low'}],
               errors=[{'exception': 'SourcingError', 'where': 'a.py:run:7', 'file': 'a.py', 'function': 'run', 'count': 2}, {'exception': 'SourcingError', 'where': 'a.py:run:9', 'file': 'a.py', 'function': 'run', 'count': 3}],
               signals=[{'code': 'verify_failed', 'name': 'x', 'count': 2}, {'code': 'unknown_popup', 'name': 'x', 'count': 3}, {'code': 'risk_notice', 'name': 'x', 'count': 9}])
    assert problems(r) == {
        'risk:boss:risk_notice': {'key': 'risk:boss:risk_notice', 'priority': 'top', 'count': 1},
        'risk:boss:account_incident': {'key': 'risk:boss:account_incident', 'priority': 'top', 'count': 2},
        'behaviour:boss:outside_window': {'key': 'behaviour:boss:outside_window', 'priority': 'top', 'count': 1},
        'behaviour:boss:reopen': {'key': 'behaviour:boss:reopen', 'priority': 'normal', 'count': 1},
        'behaviour:boss:path_repeat': {'key': 'behaviour:boss:path_repeat', 'priority': 'normal', 'count': 1},
        'error:SourcingError:a.py:run': {'key': 'error:SourcingError:a.py:run', 'priority': 'normal', 'count': 5},
        'signal:boss:unknown_popup': {'key': 'signal:boss:unknown_popup', 'priority': 'normal', 'count': 3}}


def test_idle_only_when_expected():
    quiet = report(metrics={'page_actions': 0})
    assert [s for s in ('expected', 'admin_paused', 'cooldown', 'manual_stop', 'system_paused') if 'idle:pc-1:boss' in problems(quiet, state=s)] == ['expected']
    assert 'idle:pc-1:boss' not in problems(report())
    assert 'idle:pc-1:boss' not in problems(quiet, whole_day=False)  # 当天晚些时候才启动的任务、不在执行日的，不算空转


def test_compared_with_the_median_of_previous_run_days():
    days = [report(day=DAY - timedelta(days=i), metrics={'page_actions': n}) for i, n in ((1, 40), (2, 10), (3, 60), (4, 80))]
    assert payload(history=days)['compared']['page_actions'] == {'today': 100, 'median7': 60}  # 10 次的那天不是运行日
    assert payload(history=days[:2])['compared']['page_actions'] == {'today': 100, 'median7': None}


def test_violations_name_the_field_not_the_text():
    names = ['张三丰', '张先生', 'Al']
    for kind, job in {'phone': '测试 13800138000', 'email': '测试 a.b@example.com', 'conversation': '测试 123456789-0', 'feishu': '测试 oc_' + 'a1' * 10, 'candidate': '测试 张三丰'}.items():
        found = ops.violations(payload(report(funnel={'jobs': [job]})), names)
        assert found == [(kind, 'jobs[0]')], (kind, found)
    assert ops.violations(payload(report(funnel={'jobs': ['约见张先生']})), names) == [('candidate', 'jobs[0]')]
    assert ops.violations(payload(report(funnel={'jobs': ['Algorithm 工程师', '测试职位A']})), names) == []


def test_code_version_prefers_env_then_git_then_none(monkeypatch, tmp_path):
    monkeypatch.setenv('CLOAKUP_CODE_COMMITS', 'abc1234,def5678');assert ops.code_version(tmp_path) == {'commit': 'abc1234', 'recent': ['abc1234', 'def5678']}
    monkeypatch.delenv('CLOAKUP_CODE_COMMITS');monkeypatch.setattr(ops.subprocess, 'run', lambda *a, **k: NS(returncode=0, stdout='1111111\n2222222\n'))
    assert ops.code_version(tmp_path) == {'commit': '1111111', 'recent': ['1111111', '2222222']}
    def missing(*a, **k):raise FileNotFoundError('git')
    monkeypatch.setattr(ops.subprocess, 'run', missing);assert ops.code_version(tmp_path) == {'commit': None, 'recent': []}


@pytest.fixture
def manager(tmp_path):
    store = CaseStore(tmp_path)
    return NS(db=store.db, cases=store, root=tmp_path)


def task(manager, status='running', history=(), env='boss:default', ident='tb'):
    manager.db.put('account_task', ident, {'id': ident, 'environment_id': env, 'status': status, 'case_ids': [], 'history': list(history)})


def test_platform_state_follows_the_history_at_that_time(manager):
    state = lambda now=None:ops.platform_state(manager.db, 'boss', now or at(20, 30))
    assert state() is None
    task(manager);assert state() == 'expected' and ops.platform_state(manager.db, 'liepin', at(20, 30)) is None
    paused = lambda actor, reason:task(manager, 'paused', [{'at': at(9), 'status': 'running', 'actor': 'admin'}, {'at': at(11), 'status': 'paused', 'actor': actor, 'reason': reason}])
    paused('admin', None);assert state() == 'admin_paused' and state(at(10)) == 'expected' and state(at(8)) is None
    paused('system', 'manual_stop');assert state() == 'manual_stop'
    paused('system', 'executor_error:X');assert state() == 'system_paused'
    from cloakup import access
    manager.db.put(access.COOLDOWN_KIND, 'boss', {'id': 'boss', 'level': 'hard', 'at': at(11), 'text': 'x'});assert state() == 'cooldown'
    task(manager, 'stopped');assert state() is None


def test_exact_risk_logs_are_counted_not_wording_12_26(manager):
    # 事件文字里带“风险提示”的说明很多（恢复后不首聊等），问题单只认状态日志里真的出现过的那一次。
    task(manager);folder = manager.root / 'logs';folder.mkdir()
    rows = [{'at': at(10), 'type': 'platform_risk_notice', 'step': 'paused', 'task_ids': ['tb'], 'level': 'general'}, {'at': at(10), 'type': 'platform_risk_notice', 'step': 'paused', 'task_ids': ['tb'], 'level': 'access'},
            {'at': at(10), 'type': 'platform_risk_notice', 'step': 'upgraded', 'task_ids': ['tb'], 'level': 'hard'},
            {'at': at(10), 'type': 'account_incident', 'step': 'opened', 'platform': 'boss', 'reason': 'login_required'}, {'at': at(10), 'type': 'account_incident', 'step': 'opened', 'platform': 'boss', 'reason': 'platform_risk'},
            {'at': at(11), 'type': 'account_incident', 'step': 'resumed', 'platform': 'boss', 'reason': 'login_required'}]
    (folder / f'state-{DAY}.jsonl').write_text('\n'.join(json.dumps(r) for r in rows))
    (folder / f'event-{DAY}.jsonl').write_text(json.dumps({'at': at(12), 'mode': 'boss_autopilot', 'message': '风险提示后恢复当天不首聊'}, ensure_ascii=False))
    assert pr.build(manager.db, [], manager.root, DAY, 'boss', now=at(21))['risks'] == {'risk_notice': 1, 'account_incident': 1}
    assert pr.build(manager.db, [], manager.root, DAY, 'liepin', now=at(21))['risks'] == {}


# ---- 设置与上传 ----
NOW = at(20, 40)


class FakeHub:
    """内存里的仓库；fail 是接下来每次写入要抛的错误。"""
    def __init__(self):self.private = True;self.files = {};self.writes = [];self.fail = []
    def is_private(self):return self.private
    def read(self, path):return (self.files[path], 'sha') if path in self.files else (None, None)
    def write(self, path, data, message):
        if self.fail:raise self.fail.pop(0)
        self.files[path] = data;self.writes.append(path)


def enable(manager, monkeypatch, hub=None, **body):
    monkeypatch.setenv('CLOAKUP_OPS_TOKEN', 'tok-secret');monkeypatch.setattr(ops, 'code_version', lambda root: VERSION)
    hub = hub or FakeHub();ops.save_settings(manager.db, {'repo': 'someone/reports', 'machine': 'pc-1', 'enabled': True, **body}, client=hub)
    doc = manager.db.get(ops.SETTINGS, 'default');manager.db.put(ops.SETTINGS, 'default', {**doc, 'since': DAY.isoformat()})
    return hub


def stored(manager, r=None):
    r = r or report();manager.db.put(pr.KIND, r['id'], r);return r


def record(manager, ident=f'{DAY}:boss'):return manager.db.get(ops.UPLOADS, ident)


def test_disabled_by_default_and_nothing_is_sent(manager):
    task(manager);stored(manager);hub = FakeHub()
    assert ops.settings(manager.db)['enabled'] is False and ops.ensure(manager, now=NOW, client=hub) == [] and not hub.writes


def test_enabling_needs_private_repo_machine_name_and_token(manager, monkeypatch):
    monkeypatch.delenv('CLOAKUP_OPS_TOKEN', raising=False);good = {'repo': 'someone/reports', 'machine': 'pc-1', 'enabled': True}
    save = lambda hub=None, **body:ops.save_settings(manager.db, {**good, **body}, client=hub or FakeHub())
    with pytest.raises(ValueError, match='令牌'):save()
    monkeypatch.setenv('CLOAKUP_OPS_TOKEN', 'tok-secret')
    for body, why in (({'repo': 'https://github.com/a/b'}, '仓库'), ({'repo': ''}, '仓库'), ({'machine': '张三的电脑'}, '机器名'), ({'machine': ''}, '机器名')):
        with pytest.raises(ValueError, match=why):save(**body)
    public = FakeHub();public.private = False
    with pytest.raises(ValueError, match='私有'):save(public)
    assert ops.settings(manager.db)['enabled'] is False
    cfg = save();assert cfg['enabled'] and cfg['token_ready'] and cfg['since'] and cfg['install_id'] and 'tok-secret' not in json.dumps(cfg)
    assert save()['install_id'] == cfg['install_id']


def test_upload_registers_the_machine_then_writes_md_and_json_once(manager, monkeypatch):
    task(manager);stored(manager);stored(manager, report('liepin'));hub = enable(manager, monkeypatch)
    assert ops.ensure(manager, now=NOW, client=hub) == [f'{DAY}:boss']  # 猎聘没有任务：不上传、不登记
    assert hub.writes == ['machines/pc-1.json', f'reports/pc-1/{DAY}-boss.md', f'reports/pc-1/{DAY}-boss.json']
    machine = json.loads(hub.files['machines/pc-1.json']);assert machine['platforms'] == {'boss': 'expected'} and machine['install_id']
    data = json.loads(hub.files[f'reports/pc-1/{DAY}-boss.json']);assert set(data) == KEYS and data['late'] is False
    assert ops.ensure(manager, now=NOW + 600, client=hub) == [] and len(hub.writes) == 3
    stored(manager, report(generated_at=NOW + 700));ops.ensure(manager, now=NOW + 1200, client=hub);assert len(hub.writes) == 3  # 重新生成但内容没变
    stored(manager, report(generated_at=NOW + 1300, metrics={'page_actions': 120}));ops.ensure(manager, now=NOW + 1800, client=hub)
    assert json.loads(hub.files[f'reports/pc-1/{DAY}-boss.json'])['metrics']['page_actions'] == 120


def test_a_late_report_is_marked_and_uses_the_state_of_that_day(manager, monkeypatch):
    task(manager, 'paused', [{'at': at(9), 'status': 'running', 'actor': 'admin'}, {'at': at(23), 'status': 'paused', 'actor': 'admin'}])
    stored(manager, report(metrics={'page_actions': 0}));hub = enable(manager, monkeypatch);ops.ensure(manager, now=at(9, 0, DAY + timedelta(days=1)), client=hub)
    data = json.loads(hub.files[f'reports/pc-1/{DAY}-boss.json'])
    assert data['late'] is True and data['state'] == 'expected' and [p['key'] for p in data['problems']] == ['idle:pc-1:boss']


def test_a_stopped_task_leaves_the_registration(manager, monkeypatch):
    task(manager);stored(manager);hub = enable(manager, monkeypatch);ops.ensure(manager, now=NOW, client=hub)
    task(manager, 'stopped');ops.ensure(manager, now=NOW + 600, client=hub)
    assert json.loads(hub.files['machines/pc-1.json'])['platforms'] == {}
    count = len(hub.writes);ops.ensure(manager, now=NOW + 1200, client=hub);assert len(hub.writes) == count


def test_repo_turned_public_later_stops_the_upload(manager, monkeypatch):
    task(manager);stored(manager);hub = enable(manager, monkeypatch);hub.private = False
    assert ops.ensure(manager, now=NOW, client=hub) == [] and not hub.writes
    assert record(manager)['status'] == 'failed' and '私有' in record(manager)['error']


def test_machine_name_taken_by_another_install_is_refused(manager, monkeypatch):
    task(manager);stored(manager);hub = enable(manager, monkeypatch);hub.files['machines/pc-1.json'] = json.dumps({'install_id': 'other'}).encode()
    ops.ensure(manager, now=NOW, client=hub)
    assert not hub.writes and record(manager)['status'] == 'failed' and '另一台机器' in record(manager)['error']


def test_privacy_hit_blocks_until_the_report_is_clean(manager, monkeypatch):
    task(manager);stored(manager, report(funnel={'jobs': ['测试 13800138000']}));hub = enable(manager, monkeypatch);ops.ensure(manager, now=NOW, client=hub)
    rec = record(manager);assert rec['status'] == 'blocked' and rec['violations'] == [['phone', 'jobs[0]']] and '13800138000' not in json.dumps(rec) and hub.writes == ['machines/pc-1.json', f'status/pc-1/{DAY}-boss.json']
    assert hub.files[f'status/pc-1/{DAY}-boss.json'] == b'{"blocked":true}'
    ops.ensure(manager, now=NOW + 600, client=hub);assert record(manager)['status'] == 'blocked'
    stored(manager, report(generated_at=NOW + 700));ops.ensure(manager, now=NOW + 1200, client=hub);assert record(manager)['status'] == 'sent'
    assert hub.files[f'status/pc-1/{DAY}-boss.json'] == b'{"blocked":false}'


def test_retry_times_then_failed(manager, monkeypatch):
    task(manager);stored(manager);hub = enable(manager, monkeypatch);now = NOW
    for n, wait in enumerate((600, 1800, 3600), 1):
        hub.fail = [ops.UploadError('连不上 GitHub', True)];ops.ensure(manager, now=now, client=hub)
        assert (record(manager)['status'], record(manager)['attempts'], record(manager)['next_at']) == ('retrying', n, now + wait)
        hub.fail = [ops.UploadError('连不上 GitHub', True)];ops.ensure(manager, now=now + wait - 1, client=hub);assert record(manager)['attempts'] == n;now += wait
    hub.fail = [ops.UploadError('连不上 GitHub', True)];ops.ensure(manager, now=now, client=hub);assert record(manager)['status'] == 'failed'
    hub.fail = [];ops.ensure(manager, now=now + 9999, client=hub);assert record(manager)['status'] == 'failed'
    ops.test_upload(manager, now=now, client=hub);ops.ensure(manager, now=now, client=hub);assert record(manager)['status'] == 'sent'  # 测试上传通过后，之前失败的自动补传


def test_test_upload_rebuilds_a_blocked_report(manager, monkeypatch):
    task(manager);stored(manager, report(funnel={'jobs': ['测试 13800138000']}));hub = enable(manager, monkeypatch);ops.ensure(manager, now=NOW, client=hub)
    assert ops.test_upload(manager, now=NOW, client=hub)['ok'] and ops.ensure(manager, now=NOW, client=hub) == [f'{DAY}:boss']


class Reply:
    def __init__(self, body, status=200):self.body = json.dumps(body).encode();self.status = status
    def read(self, *a):return self.body
    def __enter__(self):return self
    def __exit__(self, *a):return False


def hub_with(monkeypatch, answers):
    from urllib import error
    calls = []
    def open_(req, timeout=None):
        calls.append(req);a = answers.pop(0)
        if isinstance(a, int):raise error.HTTPError(req.full_url, a, 'x', {}, None)
        if isinstance(a, Exception):raise a
        return Reply(a)
    monkeypatch.setattr(ops, '_OPENER', NS(open=open_));return ops.GitHub('someone/reports', 'tok-secret'), calls


def test_conflict_is_written_again_with_the_new_sha(monkeypatch):
    hub, calls = hub_with(monkeypatch, [{'sha': 'old', 'content': ''}, 409, {'sha': 'new', 'content': ''}, {}])
    hub.write('reports/a.json', b'{}', 'm');assert [json.loads(c.data)['sha'] for c in calls if c.data] == ['old', 'new']


def test_http_errors_are_classified_and_never_quote_the_request(monkeypatch):
    for answer, retry in ((401, False), (403, False), (404, False), (422, False), (500, True), (429, True), (TimeoutError('tok-secret'), True)):
        hub, _ = hub_with(monkeypatch, [answer])
        with pytest.raises(ops.UploadError) as got:hub.is_private()
        assert got.value.retryable is retry and 'tok-secret' not in str(got.value) and 'http' not in str(got.value)
    hub, _ = hub_with(monkeypatch, [404]);assert hub.read('x') == (None, None)
    hub, _ = hub_with(monkeypatch, [{'private': False}]);assert hub.is_private() is False
    hub, _ = hub_with(monkeypatch, [{}]);assert hub.is_private() is False


def test_token_never_appears(manager, monkeypatch):
    from cloakup import logbook
    rows = [];monkeypatch.setattr(logbook, 'log', lambda *a, **k: rows.append((a, k)))
    task(manager);stored(manager);enable(manager, monkeypatch);hub, _ = hub_with(monkeypatch, [401] * 9)
    ops.ensure(manager, now=NOW, client=hub)
    assert record(manager)['status'] == 'failed' and rows
    assert 'tok-secret' not in json.dumps([manager.db.list(k) for k in (ops.SETTINGS, ops.UPLOADS, ops.MACHINE, pr.KIND)], ensure_ascii=False) + repr(rows)


# ---- 待办、工作台、启动脚本 ----
def todos(manager):
    from cloakup.attention import AttentionStore
    return {t['kind']: t for t in AttentionStore(manager.db).reconcile([], manager.cases.list()) if t['kind'].startswith('ops_report') and t['status'] != 'resolved'}


def test_failed_and_blocked_uploads_become_todos_that_close_by_themselves(manager, monkeypatch):
    task(manager);stored(manager);enable(manager, monkeypatch);assert todos(manager) == {}
    manager.db.put(ops.UPLOADS, f'{DAY}:boss', {'id': f'{DAY}:boss', 'status': 'failed', 'attempts': 1, 'error': '令牌无效或已过期（401）'})
    manager.db.put(ops.UPLOADS, f'{DAY}:liepin', {'id': f'{DAY}:liepin', 'status': 'blocked', 'violations': [['phone', 'jobs[0]']]})
    found = todos(manager);assert set(found) == {'ops_report_failed', 'ops_report_blocked'}
    assert '令牌无效或已过期' in found['ops_report_failed']['detail'] and '测试上传' in found['ops_report_failed']['detail'] and '2026-12-07' in found['ops_report_failed']['detail']
    assert '手机号' in found['ops_report_blocked']['detail'] and '岗位名' in found['ops_report_blocked']['detail'] and 'jobs[' not in found['ops_report_blocked']['detail']
    manager.db.put(ops.UPLOADS, f'{DAY}:boss', {'id': f'{DAY}:boss', 'status': 'sent'});assert set(todos(manager)) == {'ops_report_blocked'}
    ops.save_settings(manager.db, {'enabled': False});assert todos(manager) == {}


def test_upload_trouble_never_stops_the_report_itself(manager, monkeypatch):
    import asyncio
    import threading
    from cloakup import workbench as wb
    seen = [];monkeypatch.setattr(pr, 'ensure', lambda m, **k:['r'])
    def boom(m, **k):seen.append(threading.current_thread() is threading.main_thread());raise RuntimeError('x')
    monkeypatch.setattr(ops, 'ensure', boom)
    assert asyncio.run(wb.Workbench.ensure_platform_reports(NS())) == ['r'] and seen == [False]
    monkeypatch.setattr(pr, 'ensure', boom);monkeypatch.setattr(ops, 'ensure', lambda m, **k:['u'])
    assert asyncio.run(wb.Workbench.ensure_platform_reports(NS())) == ['u']  # 日报这一轮出错，之前生成好的照样上传


def test_overview_hides_the_token_and_the_install_id(manager, monkeypatch):
    enable(manager, monkeypatch);manager.db.put(ops.UPLOADS, 'a', {'id': 'a', 'status': 'sent', 'at': 1, 'attempts': 1, 'digest': 'd'})
    data = ops.overview(manager.db);assert set(data) == {'settings', 'uploads'} and 'install_id' not in data['settings'] and data['settings']['token_ready'] is True
    assert data['uploads'] == [{'id': 'a', 'status': 'sent', 'at': 1, 'error': None}] and 'tok-secret' not in json.dumps(data)


def test_windows_launcher_passes_only_the_token_from_ops_env(tmp_path):
    import runpy
    from pathlib import Path
    mod = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts' / 'windows_run.py'));folder = tmp_path / 'data' / 'docker';folder.mkdir(parents=True);(folder / 'postgres-password').write_text('pw')
    assert 'CLOAKUP_OPS_TOKEN' not in mod['load_env'](tmp_path)
    (folder / 'ops.env').write_text('CLOAKUP_OPS_TOKEN=tok\nDATABASE_URL=x\nOTHER=1\n');env = mod['load_env'](tmp_path)
    assert env['CLOAKUP_OPS_TOKEN'] == 'tok' and 'OTHER' not in env and env['DATABASE_URL'].startswith('postgresql')


def test_page_for_people_uses_chinese_names():
    text = ops.render(payload(report(pauses=[{'paused': '1', 'resumed': '2', 'minutes': 5, 'reason': 'x', 'cause': 'service_restart', 'resumed_by': 'system'}])))
    assert '| 页面操作 | 100 |' in text and '服务重启 5 分钟' in text and '任务状态 应运行' in text and 'page_actions' not in text


# ---- 审阅后补：全天数据与当天的代码版本 ----
def test_events_after_the_evening_report_are_added_once_after_midnight(manager, monkeypatch):
    # 20:30 之后的风险提示、时段外操作：当天的日报已经定稿，第二天只读第二天的日志，原来两边都没有。
    folder = manager.root / 'logs';folder.mkdir();log = folder / f'state-{DAY}.jsonl';log.write_text('');task(manager);hub = enable(manager, monkeypatch)
    pr.ensure(manager, now=at(20, 31));ops.ensure(manager, now=at(20, 32), client=hub);path = f'reports/pc-1/{DAY}-boss.json'
    assert json.loads(hub.files[path])['problems'] == [{'key': 'idle:pc-1:boss', 'priority': 'top', 'count': 1}]
    log.write_text(json.dumps({'at': at(21), 'type': 'platform_risk_notice', 'step': 'paused', 'task_ids': ['tb'], 'level': 'general'}))
    assert pr.ensure(manager, now=at(23)) == []
    night = at(0, 10, DAY + timedelta(days=1));assert f'{DAY}:boss' in pr.ensure(manager, now=night);ops.ensure(manager, now=night, client=hub)
    data = json.loads(hub.files[path]);assert 'risk:boss:risk_notice' in [p['key'] for p in data['problems']] and data['late'] is False  # 当晚交过，不算补交
    assert pr.ensure(manager, now=night + 600) == []


def test_the_final_rebuild_does_not_send_feishu_again(manager):
    pr.ensure(manager, now=at(20, 31));r = manager.db.get(pr.KIND, f'{DAY}:boss');manager.db.put(pr.KIND, r['id'], {**r, 'delivery': {'status': 'sent'}})
    pr.ensure(manager, now=at(0, 10, DAY + timedelta(days=1)));assert manager.db.get(pr.KIND, r['id'])['delivery'] == {'status': 'sent'}


def test_a_day_keeps_the_code_it_ran(manager, monkeypatch):
    # 令牌过期几天后更新代码再补传、或日报版本升级后重算：旧日子不能变成“跑的是新代码”，否则 /fixed 会被没跑过修复的日子验证通过。
    old, new = {'commit': 'aaaaaaa', 'recent': ['aaaaaaa']}, {'commit': 'bbbbbbb', 'recent': ['bbbbbbb', 'aaaaaaa']}
    task(manager);hub = enable(manager, monkeypatch);monkeypatch.setattr(ops, 'code_version', lambda root: old);pr.ensure(manager, now=at(20, 31))
    monkeypatch.setattr(ops, 'code_version', lambda root: new);monkeypatch.setattr(pr, 'VERSION', pr.VERSION + 1);later = at(21, 0, DAY + timedelta(days=1))
    pr.ensure(manager, now=later);ops.ensure(manager, now=later, client=hub)
    code = lambda day:json.loads(hub.files[f'reports/pc-1/{day}-boss.json'])['code'];assert code(DAY) == old and code(DAY + timedelta(days=1)) == new


def test_a_day_first_built_later_has_unknown_code(manager, monkeypatch):
    monkeypatch.setattr(ops, 'code_version', lambda root: VERSION);pr.ensure(manager, now=at(9, 0, DAY + timedelta(days=1)))
    assert manager.db.get(pr.KIND, f'{DAY}:boss')['code'] == {'commit': None, 'recent': []}


def test_confirmed_bytes_not_written_twice_after_lost_ack_and_read_timeout(monkeypatch):
    import base64
    data = b'{"schema":1}'
    saved = {'sha': 'new', 'content': base64.b64encode(data).decode()}
    hub, calls = hub_with(monkeypatch, [404, 504, 504, saved, saved, {}])
    for _ in range(2):
        with pytest.raises(ops.UploadError):
            hub.write('reports/a.json', data, 'report')
    hub.write('reports/a.json', data, 'report')
    assert sum(c.data is not None for c in calls) == 1
    hub.write('reports/a.json', b'{"schema":2}', 'revision')
    assert sum(c.data is not None for c in calls) == 2


def test_block_marker_survives_crash_before_local_ack(manager, monkeypatch):
    class Crash(FakeHub):
        def write(self, path, data, message):
            super().write(path, data, message)
            if message == 'report blocked':
                raise InterruptedError()

    task(manager)
    stored(manager, report(funnel={'jobs': ['测试 13800138000']}))
    hub = enable(manager, monkeypatch, Crash())
    with pytest.raises(InterruptedError):
        ops.ensure(manager, now=NOW, client=hub)
    assert record(manager)['status'] == 'retrying'
    stored(manager, report(generated_at=NOW + 710))
    ops.ensure(manager, now=NOW + 1200, client=hub)
    assert record(manager)['status'] == 'sent'
    assert hub.files[f'status/pc-1/{DAY}-boss.json'] == b'{"blocked":false}'
