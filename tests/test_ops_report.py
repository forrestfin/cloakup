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
    state = lambda now=at(20, 30):ops.platform_state(manager.db, 'boss', now)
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
