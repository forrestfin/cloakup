import json

from cloakup import ops_report

VERSION = {'commit': '1234abc', 'recent': ['1234abc']}
EXPECTED_KEYS = {
    'schema', 'machine', 'platform', 'day', 'generated_at', 'late', 'state',
    'code', 'metrics', 'level', 'jobs', 'counts', 'funnel', 'model',
    'restarts', 'pauses', 'problems', 'compared',
}


def _report(day, metrics):
    return {
        'id': f'{day}:boss', 'day': day, 'platform': 'boss', 'generated_at': 100.0,
        'errors': [], 'signals': [], 'risks': {}, 'submit': None,
        'restarts': {'service_restarts': 0, 'auto_restart': {}},
        'handovers': [], 'pauses': [], 'validations': [],
        'model': {'calls': 2, 'failed': 0},
        'funnel': {'jobs': ['测试岗位'], 'totals': {'first_contacts': metrics.get('first_contacts') or 0}},
        'behaviour': {'metrics': dict(metrics), 'flags': [], 'level': 'low'},
        'todo_kinds': {},
    }


def _build(today_metrics, history_metrics):
    today = _report('2026-12-26', today_metrics)
    history = [_report(f'2026-12-{25 - i:02d}', m) for i, m in enumerate(history_metrics)]
    return ops_report.payload(today, machine='node-sim', state='expected', version=VERSION, history=history)


def test_excludes_missing_and_none_independently_while_keeping_zero():
    history = [
        {'page_actions': 40, 'first_contacts': 0, 'max_opens_one_conversation': 2, 'peak_per_5min': 10},
        {'page_actions': 50, 'first_contacts': 0, 'max_opens_one_conversation': None, 'peak_per_5min': 20},
        {'page_actions': 60, 'first_contacts': 10},
        {'page_actions': 70, 'first_contacts': 20, 'max_opens_one_conversation': 6, 'peak_per_5min': None},
        {'page_actions': 80, 'first_contacts': None, 'max_opens_one_conversation': 10},
    ]
    today = {'page_actions': 55, 'first_contacts': 0, 'max_opens_one_conversation': 4, 'peak_per_5min': 15}
    compared = _build(today, history)['compared']

    assert set(compared) == set(ops_report.COMPARED)
    assert compared['page_actions'] == {'today': 55, 'median7': 60}
    assert compared['first_contacts'] == {'today': 0, 'median7': 5.0}
    assert compared['max_opens_one_conversation'] == {'today': 4, 'median7': 6}
    assert compared['peak_per_5min'] == {'today': 15, 'median7': None}


def test_picks_recent_seven_run_days_and_never_borrows_from_eighth():
    threshold = ops_report.RUN_DAY_ACTIONS
    history = [
        {'page_actions': threshold - 1, 'first_contacts': 99, 'max_opens_one_conversation': 99, 'peak_per_5min': 99},
        {'page_actions': threshold, 'first_contacts': 0, 'max_opens_one_conversation': 10, 'peak_per_5min': 100},
        {'page_actions': None, 'first_contacts': 99, 'max_opens_one_conversation': 99, 'peak_per_5min': 99},
        {'page_actions': threshold + 10, 'first_contacts': 0, 'max_opens_one_conversation': 20, 'peak_per_5min': 200},
        {'page_actions': threshold + 20, 'first_contacts': 0, 'max_opens_one_conversation': 30},
        {'first_contacts': 99, 'max_opens_one_conversation': 99, 'peak_per_5min': 99},
        {'page_actions': threshold + 30, 'first_contacts': None, 'max_opens_one_conversation': None, 'peak_per_5min': None},
        {'page_actions': threshold + 40, 'first_contacts': None},
        {'page_actions': 0, 'first_contacts': 99, 'max_opens_one_conversation': 99, 'peak_per_5min': 99},
        {'page_actions': threshold + 50, 'max_opens_one_conversation': None, 'peak_per_5min': None},
        {'page_actions': threshold + 60},
        {'page_actions': threshold + 500, 'first_contacts': 50, 'max_opens_one_conversation': 500, 'peak_per_5min': 300},
        {'page_actions': threshold + 600, 'first_contacts': 60, 'max_opens_one_conversation': 600, 'peak_per_5min': 400},
    ]
    today = {'page_actions': 65, 'first_contacts': 3, 'max_opens_one_conversation': 5, 'peak_per_5min': 18}
    compared = _build(today, history)['compared']

    assert compared['page_actions'] == {'today': 65, 'median7': threshold + 30}
    assert compared['first_contacts'] == {'today': 3, 'median7': 0}
    assert compared['max_opens_one_conversation'] == {'today': 5, 'median7': 20}
    assert compared['peak_per_5min'] == {'today': 18, 'median7': None}


def test_under_three_run_days_returns_none_and_preserves_today_values():
    history = [
        {'page_actions': 35, 'first_contacts': 2, 'max_opens_one_conversation': 3, 'peak_per_5min': 12},
        {'page_actions': 15, 'first_contacts': 9, 'max_opens_one_conversation': 9, 'peak_per_5min': 9},
        {'page_actions': 45, 'first_contacts': 4, 'max_opens_one_conversation': 5, 'peak_per_5min': 16},
    ]
    today = {'page_actions': 0, 'first_contacts': None, 'peak_per_5min': 12}
    compared = _build(today, history)['compared']

    assert compared == {
        'page_actions': {'today': 0, 'median7': None},
        'first_contacts': {'today': None, 'median7': None},
        'max_opens_one_conversation': {'today': None, 'median7': None},
        'peak_per_5min': {'today': 12, 'median7': None},
    }


def test_payload_and_render_integration_from_synthetic_file(tmp_path):
    fixture = {
        'today': _report('2026-12-20', {'page_actions': 75, 'first_contacts': 0, 'max_opens_one_conversation': 3, 'peak_per_5min': 14}),
        'history': [
            _report('2026-12-19', {'page_actions': 50, 'first_contacts': 0, 'max_opens_one_conversation': 4, 'peak_per_5min': 10}),
            _report('2026-12-18', {'page_actions': 60, 'first_contacts': 0, 'max_opens_one_conversation': 8, 'peak_per_5min': 20}),
            _report('2026-12-17', {'page_actions': 70, 'first_contacts': 0, 'max_opens_one_conversation': 12}),
            _report('2026-12-16', {'page_actions': 80, 'first_contacts': None, 'max_opens_one_conversation': None, 'peak_per_5min': None}),
            _report('2026-12-15', {'page_actions': 90}),
        ],
    }
    path = tmp_path / 'ops_history.json'
    path.write_text(json.dumps(fixture), encoding='utf-8')
    loaded = json.loads(path.read_text(encoding='utf-8'))

    data = ops_report.payload(loaded['today'], machine='node-sim', state='expected', version=VERSION, history=loaded['history'])
    assert set(data) == EXPECTED_KEYS
    assert ops_report.violations(data, set()) == []
    assert data['compared'] == {
        'page_actions': {'today': 75, 'median7': 70},
        'first_contacts': {'today': 0, 'median7': 0},
        'max_opens_one_conversation': {'today': 3, 'median7': 8},
        'peak_per_5min': {'today': 14, 'median7': None},
    }
    rendered = ops_report.render(data)
    assert '| 页面操作 | 75 | 70 |' in rendered
    assert '| 首聊 | 0 | 0 |' in rendered
    assert '| 同一会话最多打开 | 3 | 8 |' in rendered
    assert '| 5 分钟内最多操作 | 14 | — |' in rendered
