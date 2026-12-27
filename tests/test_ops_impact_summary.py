import json
from datetime import date

from cloakup import ops_report
from ops import ledger


def _report(day, problems, machine='m1', platform='boss'):
    return {
        'schema': 1,
        'machine': machine,
        'platform': platform,
        'day': day,
        'generated_at': 1,
        'late': False,
        'state': 'expected',
        'code': {'commit': 'aaaaaaa', 'recent': ['aaaaaaa']},
        'metrics': {'page_actions': 50},
        'level': 'low',
        'jobs': ['测试岗'],
        'counts': {'errors': 0, 'todos': {}},
        'funnel': {'totals': {}},
        'model': {},
        'restarts': {'service': 0, 'auto': {}},
        'pauses': [],
        'problems': problems,
        'compared': {'page_actions': {'today': 50, 'median7': None}},
    }


def test_ops_report_render_problem_overview():
    items = [
        {'key': 'risk:boss:risk_notice', 'priority': 'top', 'count': 2},
        {'key': 'error:ValueError:a.py:run', 'priority': 'normal', 'count': 3},
        {'key': 'risk:boss:risk_notice', 'priority': 'top', 'count': 1},
    ]
    lines = ops_report.render(_report('2026-12-20', items)).splitlines()
    overview = '问题概览：2 类，共 6 次'
    first_detail = '- 【优先】`risk:boss:risk_notice`：2 次'
    assert overview in lines
    assert lines.index('## 问题') < lines.index(overview) < lines.index(first_detail)
    assert '- `error:ValueError:a.py:run`：3 次' in lines
    assert '- 【优先】`risk:boss:risk_notice`：1 次' in lines
    assert lines.index(first_detail) < lines.index('## 与前 7 个运行日的中位数比')

    empty_lines = ops_report.render(_report('2026-12-20', [])).splitlines()
    empty_overview = '问题概览：0 类，共 0 次'
    assert empty_overview in empty_lines
    assert empty_lines.index('## 问题') < empty_lines.index(empty_overview) < empty_lines.index('- 没有')


def test_ledger_body_last14_summary():
    key = 'behaviour:boss:reopen'
    problem = {
        'first_day': '2026-11-01',
        'last_day': '2026-12-14',
        'days': 12,
        'total': 40,
        'machines': ['m1'],
        'commits': ['aaaaaaa'],
        'last14': {
            '2026-12-11': 0,
            '2026-12-12': 2,
            '2026-12-13': 5,
            '2026-12-14': 0,
        },
    }
    lines = ledger.body(problem, key).splitlines()
    summary = '近 14 天：发生 2 天，共 7 次，单日峰值 5 次'
    assert summary in lines
    assert lines.index(summary) < lines.index('| 日期 | 次数 |')
    assert f'<!-- cloakup-problem: {key} -->' in lines
    assert '**首次** 2026-11-01　**最近** 2026-12-14　**出现** 12 天、共 40 次' in lines
    assert '| 2026-12-11 | · |' in lines
    assert '| 2026-12-12 | 2 |' in lines
    assert '| 2026-12-13 | 5 |' in lines

    for last14 in ({'2026-12-13': 0, '2026-12-14': 0}, {}):
        zero_problem = {**problem, 'days': 8, 'total': 25, 'last14': last14}
        zero_lines = ledger.body(zero_problem, key).splitlines()
        zero_summary = '近 14 天：发生 0 天，共 0 次，单日峰值 0 次'
        assert zero_summary in zero_lines
        assert zero_lines.index(zero_summary) < zero_lines.index('| 日期 | 次数 |')
        assert '**首次** 2026-11-01　**最近** 2026-12-14　**出现** 8 天、共 25 次' in zero_lines


def test_report_and_ledger_consistency(tmp_path):
    reopen = 'behaviour:boss:reopen'
    popup = 'signal:boss:unknown_popup'
    day = date(2026, 12, 20)

    r_old = _report('2026-12-01', [{'key': reopen, 'priority': 'normal', 'count': 6}])
    r_d1 = _report(
        '2026-12-18',
        [
            {'key': reopen, 'priority': 'normal', 'count': 2},
            {'key': popup, 'priority': 'normal', 'count': 3},
        ],
    )
    r_d2 = _report('2026-12-20', [{'key': reopen, 'priority': 'normal', 'count': 4}])

    rep_dir = tmp_path / 'reports' / 'm1'
    rep_dir.mkdir(parents=True)
    for r in (r_old, r_d1, r_d2):
        (rep_dir / f"{r['day']}-boss.json").write_text(json.dumps(r), encoding='utf-8')

    mach_dir = tmp_path / 'machines'
    mach_dir.mkdir()
    (mach_dir / 'm1.json').write_text(
        json.dumps({'machine': 'm1', 'platforms': {'boss': 'expected'}, 'updated_at': 0}),
        encoding='utf-8',
    )

    assert '问题概览：2 类，共 5 次' in ops_report.render(r_d1).splitlines()
    assert '问题概览：1 类，共 4 次' in ops_report.render(r_d2).splitlines()

    reports, machines, skipped = ledger.load(tmp_path)
    assert skipped == []
    probs = ledger.problems(reports, machines, day, set())
    assert set(probs) == {reopen, popup}

    reopen_lines = ledger.body(probs[reopen], reopen).splitlines()
    reopen_summary = '近 14 天：发生 2 天，共 6 次，单日峰值 4 次'
    assert reopen_summary in reopen_lines
    assert reopen_lines.index(reopen_summary) < reopen_lines.index('| 日期 | 次数 |')
    assert '**首次** 2026-12-01　**最近** 2026-12-20　**出现** 3 天、共 12 次' in reopen_lines

    popup_lines = ledger.body(probs[popup], popup).splitlines()
    popup_summary = '近 14 天：发生 1 天，共 3 次，单日峰值 3 次'
    assert popup_summary in popup_lines
    assert popup_lines.index(popup_summary) < popup_lines.index('| 日期 | 次数 |')

    recent_report_total = sum(p['count'] for r in (r_d1, r_d2) for p in r['problems'])
    recent_ledger_total = sum(sum(probs[k]['last14'].values()) for k in (reopen, popup))
    assert recent_report_total == recent_ledger_total == 9

    actions = ledger.plan(probs, [], reports, machines, day)
    by_key = {a['key']: a for a in actions}
    assert {k: a['do'] for k, a in by_key.items()} == {reopen: 'create', popup: 'create'}
    assert reopen_summary in by_key[reopen]['body'].splitlines()
    assert popup_summary in by_key[popup]['body'].splitlines()
