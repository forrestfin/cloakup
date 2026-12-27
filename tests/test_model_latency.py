from datetime import date

import pytest

from cloakup import ops_report, platform_report
from cloakup.sourcing import CaseStore


def calls(*values):
    return [{'type': 'harness_call', 'elapsed_ms': value} for value in values]


def test_shared_samples():
    rows = calls(29999, 30000, 30001, True, False, -1, None, '30000', float('nan'), float('inf'), -float('inf'))
    rows[1].update(finish_reason='failed', error='TimeoutError')
    rows.extend([{'type': 'harness_call'}, {'type': 'other', 'elapsed_ms': 60000}])
    model = platform_report.model_section(rows)
    assert model['calls'] == 12
    assert model['failed'] == model['timeouts'] == 1
    assert model['latency_samples'] == 3
    assert model['slow_calls'] == 2
    assert model['total_seconds'] == 90
    assert model['median_seconds'] == model['max_seconds'] == 30


@pytest.mark.parametrize('ms,expected', [(2500, 2), (3500, 4), (1200.5, 1)])
def test_round_after_sum(ms, expected):
    assert platform_report.model_section(calls(ms / 2, ms / 2))['total_seconds'] == expected


@pytest.mark.parametrize('rows,total,slow', [
    (None, '未采集', '未采集'),
    ([], '未采集', '未采集'),
    (calls(False, -1), '未采集', '未采集'),
    (calls(0), '0 秒', '0 次'),
    (calls(30000), '30 秒', '1 次'),
])
def test_reports(tmp_path, rows, total, slow):
    report = platform_report.build(CaseStore(tmp_path).db, [], tmp_path, date(2026, 12, 7), 'boss')
    model = report['model']
    if rows is None:
        for key in ('slow_calls', 'total_seconds', 'latency_samples'):
            del model[key]
    else:
        model.update(platform_report.model_section(rows))
        if not model['latency_samples']:
            assert model['slow_calls'] == model['total_seconds'] == 0
    data = ops_report.payload(report, machine='pc-1', state='expected',
                              version={'commit': 'abc1234', 'recent': []}, history=[])
    for text in (platform_report.render_markdown(report), ops_report.render(data)):
        assert f'累计耗时 {total}' in text
        assert f'慢调用（≥30秒） {slow}' in text
