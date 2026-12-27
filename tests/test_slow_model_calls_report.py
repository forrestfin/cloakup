from datetime import date
import json

from cloakup import ops_report
from cloakup import platform_report


def _minimal_ops_data(model):
    return {
        'machine': 'pc-1',
        'platform': 'boss',
        'day': '2026-12-07',
        'level': 'low',
        'state': 'expected',
        'code': {'commit': 'abc1234'},
        'late': False,
        'problems': [],
        'compared': {},
        'jobs': ['职位A'],
        'metrics': {
            'page_actions': 40,
            'navigations': 2,
            'rests': 1,
            'outside_window_actions': 0,
        },
        'funnel': {
            'totals': {
                'first_contacts': 3,
                'messages_sent': 2,
                'delivery_unknown': 0,
                'resumes_archived': 1,
            },
        },
        'counts': {'errors': 0, 'todos': {}},
        'restarts': {'service': 0, 'auto': {}},
        'model': model,
        'pauses': [],
    }


def _minimal_platform_report(model):
    return {
        'platform': 'boss',
        'day': '2026-12-07',
        'generated_at': 1000,
        'errors': [],
        'signals': [],
        'risks': {},
        'submit': {},
        'restarts': {'service_restarts': 0, 'auto_restart': {}},
        'handovers': [],
        'pauses': [],
        'validations': [],
        'model': model,
        'funnel': {
            'jobs': ['职位A'],
            'totals': {
                'first_contacts': 3,
                'messages_sent': 2,
                'delivery_unknown': 0,
                'resumes_archived': 1,
            },
            'screening': {'reviewed': 5},
            'ask_resume': {},
            'rejected_by': {},
        },
        'behaviour': {
            'metrics': {
                'page_actions': 40,
                'navigations': 2,
                'rests': 1,
                'outside_window_actions': 0,
                'hours': {'10': 40},
                'first_action': '10:00',
                'last_action': '10:30',
            },
            'flags': [],
            'level': 'low',
        },
        'todo_kinds': {},
    }


def test_platform_report_model_section_counts_slow_calls():
    rows = [
        {'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': 30 * 1000},
        {
            'type': 'harness_call',
            'finish_reason': 'failed',
            'elapsed_ms': 45 * 1000,
            'error': 'TimeoutError: timeout',
        },
        {'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': 30 * 1000 - 1},
        {'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': None},
        {'type': 'harness_call', 'finish_reason': 'completed'},
        {'type': 'other_event', 'finish_reason': 'completed', 'elapsed_ms': 60 * 1000},
    ]

    stats = platform_report.model_section(rows)

    assert stats.get('slow_calls') == 2
    assert stats['calls'] == 5
    assert stats['failed'] == 1
    assert stats['timeouts'] == 1
    assert stats['max_seconds'] == 45
    assert stats['median_seconds'] == 30

    empty = platform_report.model_section([])
    assert empty.get('slow_calls') == 0
    assert empty['calls'] == 0
    assert empty['failed'] == 0
    assert empty['timeouts'] == 0
    assert empty['max_seconds'] == 0
    assert empty['median_seconds'] == 0


def test_ops_report_render_shows_slow_calls():
    data = _minimal_ops_data({
        'calls': 5,
        'failed': 1,
        'timeouts': 1,
        'max_seconds': 45,
        'median_seconds': 30,
        'slow_calls': 2,
    })

    rendered = ops_report.render(data)

    assert '模型调用 5，失败 1；慢调用（≥30秒） 2 次' in rendered


def test_ops_report_render_defaults_missing_slow_calls_to_zero():
    data = _minimal_ops_data({
        'calls': 4,
        'failed': 2,
        'timeouts': 0,
        'max_seconds': 12,
        'median_seconds': 5,
    })

    rendered = ops_report.render(data)

    assert '模型调用 4，失败 2；慢调用（≥30秒） 0 次' in rendered


def test_slow_calls_end_to_end_from_platform_model_to_ops_render(tmp_path):
    day = date(2026, 12, 7)
    logs_dir = tmp_path / 'logs'
    logs_dir.mkdir()
    rows = [
        {'at': 100, 'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': 30 * 1000},
        {
            'at': 200,
            'type': 'harness_call',
            'finish_reason': 'failed',
            'elapsed_ms': 45 * 1000,
            'error': 'TimeoutError: timeout',
        },
        {'at': 300, 'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': 30 * 1000 - 1},
        {'at': 400, 'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': None},
        {'at': 500, 'type': 'harness_call', 'finish_reason': 'completed'},
        {'at': 600, 'type': 'other_event', 'finish_reason': 'completed', 'elapsed_ms': 60 * 1000},
    ]
    log_file = logs_dir / f'model-{day.isoformat()}.jsonl'
    log_file.write_text(
        '\n'.join(json.dumps(row, ensure_ascii=False) for row in rows) + '\n',
        encoding='utf-8',
    )

    loaded = platform_report.read_logs(tmp_path, day, 'model')
    model_stats = platform_report.model_section(loaded)
    report = _minimal_platform_report({**model_stats, 'raw_log': 'ignored'})
    data = ops_report.payload(
        report,
        machine='pc-1',
        state='expected',
        version={'commit': 'abc1234', 'recent': ['abc1234']},
        history=[],
    )
    rendered = ops_report.render(data)

    assert model_stats.get('slow_calls') == 2
    assert data['model'].get('slow_calls') == model_stats.get('slow_calls')
    assert 'raw_log' not in data['model']
    assert data['model']['calls'] == 5
    assert data['model']['failed'] == 1
    assert data['model']['timeouts'] == 1
    assert data['model']['max_seconds'] == 45
    assert data['model']['median_seconds'] == 30
    assert '模型调用 5，失败 1；慢调用（≥30秒） 2 次' in rendered
