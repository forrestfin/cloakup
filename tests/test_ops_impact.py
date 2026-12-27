from copy import deepcopy
from datetime import date, timedelta

from cloakup import ops_report
from ops import ledger


def _problem(window):
    return dict(first_day='2026-12-01', last_day='2027-01-04', days=19, total=42,
                machines=['box', None, '', 'BOX', 'box'], commits=['aaaaaaa'], last14=window)


def test_impact_sparse_dates_and_history():
    p = _problem({'2027-01-04': 3, '2026-12-31': 2, '2027-01-01': 1, '2026-12-30': None})
    before = deepcopy(p)
    body = ledger.body(p, 'risk:boss:risk_notice')
    assert p == before
    assert '19 天、共 42 次' in body
    assert '- 涉及机器：2 台\n- 机器：box、、BOX、box' in body
    assert '近14天：出现 3 天，共 6 次，单日峰值 3 次，截至末日连续 1 天，最长连续 2 天' in body
    assert body.index('近14天') < body.index('| 日期 | 次数 |') < body.index('| 2026-12-30 | · |')
    assert '/fixed' in body and 'aaaaaaa' in body


def test_impact_empty_and_full_window():
    p = _problem({})
    p['machines'] = []
    body = ledger.body(p, 'blocked:node:boss')
    assert '涉及机器：0 台' in body and '人工关单' in body and '/fixed' not in body
    assert '出现 0 天，共 0 次，单日峰值 0 次，截至末日连续 0 天，最长连续 0 天' in body
    p['last14'] = {(date(2027, 1, 4) - timedelta(days=i)).isoformat(): 2 for i in range(14)}
    assert '出现 14 天，共 28 次，单日峰值 2 次，截至末日连续 14 天，最长连续 14 天' in ledger.body(p, 'error:x')
    p['last14']['2027-01-04'] = 0
    assert '截至末日连续 0 天，最长连续 13 天' in ledger.body(p, 'error:x')


def test_report_overview_distinct_keys_preserves_detail():
    report = dict(machine='box', platform='boss', day='2026-12-20', level='low', state='expected',
                  code={'commit': None}, late=False, metrics={}, funnel={'totals': {}}, jobs=[],
                  counts={'errors': 0, 'todos': {}}, restarts={'service': 0, 'auto': {}},
                  model={}, pauses=[], compared={}, problems=[])
    assert '问题概览：0 类，共 0 次\n\n- 没有' in ops_report.render(report)
    report['problems'] = [dict(key='a', priority='top', count=2), dict(key='b', priority='normal', count=3),
                          dict(key='a', priority='top', count=1)]
    before = deepcopy(report)
    text = ops_report.render(report)
    assert report == before
    assert text.index('## 问题') < text.index('问题概览：2 类，共 6 次') < text.index('【优先】')
    assert text.count('【优先】`a`') == 2 and '`b`：3 次' in text


def test_machine_count_distinguishes_window_from_history():
    today = date(2027, 1, 4)
    key = 'risk:boss:risk_notice'
    reports = [dict(machine=name, day=(today - timedelta(days=age)).isoformat(), code={},
                    problems=[dict(key=key, priority='top', count=1)])
               for name, age in [('old', 14), ('edge', 13), ('edge', 1), ('new', 0), ('   ', 0), (' new ', 0)]]
    problem = ledger.problems(reports, {}, today, set())[key]
    body = ledger.body(problem, key)
    assert '涉及机器：3 台' in body and '涉及 2 台机器' in body
    assert '涉及 0 台机器' in ledger.body(ledger.problems(reports[:1], {}, today, set())[key], key)
    del problem['machine_count14']
    assert '台机器' not in ledger.body(problem, key)
