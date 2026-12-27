import json
from datetime import date

from cloakup import ops_report, platform_report

DAY = date(2026, 12, 7)


def _write_model_logs(tmp_path, rows):
    folder = tmp_path / 'logs'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f'model-{DAY.isoformat()}.jsonl'
    path.write_text(
        '\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n',
        encoding='utf-8',
    )


def _minimal_report(model):
    return {
        'id': f'{DAY.isoformat()}:boss',
        'version': platform_report.VERSION,
        'day': DAY.isoformat(),
        'platform': 'boss',
        'label': 'BOSS',
        'generated_at': 100,
        'complete': True,
        'errors': [],
        'signals': [],
        'risks': {},
        'submit': None,
        'restarts': {'service_restarts': 0, 'auto_restart': {}},
        'handovers': [],
        'pauses': [],
        'validations': [],
        'model': model,
        'funnel': {
            'jobs': ['岗位A'],
            'totals': {
                'first_contacts': 1,
                'messages_sent': 0,
                'delivery_unknown': 0,
                'resumes_archived': 0,
            },
            'screening': {},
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
                'first_action': '09:00',
                'last_action': '10:00',
            },
            'flags': [],
            'level': 'low',
        },
        'todos': {},
        'todo_kinds': {},
    }


def _minimal_payload(model):
    return {
        'schema': ops_report.SCHEMA,
        'machine': 'm1',
        'platform': 'boss',
        'day': DAY.isoformat(),
        'generated_at': 100,
        'late': False,
        'state': 'expected',
        'code': {'commit': 'abc1234', 'recent': ['abc1234']},
        'metrics': {
            'page_actions': 40,
            'navigations': 2,
            'rests': 1,
            'outside_window_actions': 0,
        },
        'level': 'low',
        'jobs': ['岗位A'],
        'counts': {
            'errors': 0,
            'pauses': 0,
            'validations': 0,
            'validations_failed': 0,
            'handovers': 0,
            'todos': {},
        },
        'funnel': {
            'totals': {
                'first_contacts': 1,
                'messages_sent': 0,
                'delivery_unknown': 0,
                'resumes_archived': 0,
            },
        },
        'model': model,
        'restarts': {'service': 0, 'auto': {}},
        'pauses': [],
        'problems': [],
        'compared': {},
    }


def _run_section_lines(text: str) -> list[str]:
    assert '## 运行' in text
    section = text.split('## 运行', 1)[1].split('\n## ', 1)[0]
    return section.splitlines()


def test_platform_report_model_section_total_seconds(tmp_path):
    _write_model_logs(
        tmp_path,
        [
            {'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': 1400},
            {'type': 'harness_call', 'finish_reason': 'failed', 'elapsed_ms': 1400, 'error': 'TimeoutError: timeout'},
            {'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': None},
            {'type': 'harness_call', 'finish_reason': 'failed', 'error': 'ValueError'},
            {'type': 'other_event', 'finish_reason': 'completed', 'elapsed_ms': 9000},
        ],
    )
    rows = platform_report.read_logs(tmp_path, DAY, 'model')
    stats = platform_report.model_section(rows)

    assert stats['calls'] == 4
    assert stats['failed'] == 2
    assert stats['timeouts'] == 1
    assert stats['max_seconds'] == 1
    assert stats['median_seconds'] == 1
    assert 'total_seconds' in stats
    assert isinstance(stats['total_seconds'], (int, float)) and not isinstance(stats['total_seconds'], bool)
    assert stats['total_seconds'] == 3


def test_platform_report_model_section_negative_empty_and_rounding():
    empty = platform_report.model_section([])
    assert empty.get('total_seconds') == 0
    assert empty['calls'] == 0

    half_even = platform_report.model_section([
        {'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': -5000},
        {'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': 1200},
        {'type': 'harness_call', 'finish_reason': 'failed', 'elapsed_ms': 1300},
    ])
    assert half_even.get('total_seconds') == 2

    half_odd = platform_report.model_section([
        {'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': -800},
        {'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': 3500},
    ])
    assert half_odd.get('total_seconds') == 4

    only_negative = platform_report.model_section([
        {'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': -300},
        {'type': 'other_event', 'elapsed_ms': 4000},
    ])
    assert only_negative.get('total_seconds') == 0


def test_ops_report_render_model_total_seconds_and_legacy_fallback():
    rendered = ops_report.render(_minimal_payload({
        'calls': 3,
        'failed': 1,
        'timeouts': 0,
        'max_seconds': 8,
        'median_seconds': 4,
        'total_seconds': 15,
    }))
    assert '- 模型累计耗时 15 秒' in _run_section_lines(rendered)

    legacy_rendered = ops_report.render(_minimal_payload({
        'calls': 2,
        'failed': 0,
        'timeouts': 0,
        'max_seconds': 5,
        'median_seconds': 3,
    }))
    assert '- 模型累计耗时 0 秒' in _run_section_lines(legacy_rendered)


def test_platform_and_ops_report_total_seconds_pipeline(tmp_path):
    _write_model_logs(
        tmp_path,
        [
            {'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': 2600, 'raw_prompt': 'secret_log_text'},
            {'type': 'harness_call', 'finish_reason': 'failed', 'elapsed_ms': 1900, 'error': 'TimeoutError: secret_err'},
            {'type': 'harness_call', 'finish_reason': 'completed', 'elapsed_ms': -900},
            {'type': 'harness_call', 'finish_reason': 'completed'},
            {'type': 'trace', 'elapsed_ms': 8000},
        ],
    )
    rows = platform_report.read_logs(tmp_path, DAY, 'model')
    model_stats = platform_report.model_section(rows)
    assert model_stats.get('total_seconds') == 4

    report = _minimal_report({**model_stats, 'raw_log': 'secret_log_text', 'flag': True})
    data = ops_report.payload(
        report,
        machine='m1',
        state='expected',
        version={'commit': 'abc1234', 'recent': ['abc1234']},
        history=[],
    )
    assert data['model'].get('total_seconds') == model_stats['total_seconds'] == 4
    assert 'raw_log' not in data['model']
    assert 'flag' not in data['model']
    dumped = json.dumps(data, ensure_ascii=False)
    assert 'secret_log_text' not in dumped
    assert 'secret_err' not in dumped

    rendered = ops_report.render(data)
    assert f"- 模型累计耗时 {data['model']['total_seconds']} 秒" in _run_section_lines(rendered)
    assert 'secret_log_text' not in rendered
