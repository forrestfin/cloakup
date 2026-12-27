import json
from datetime import date

from ops import ledger

FIX_NOTE = (
    '修好后评论 `/fixed 提交号`（单独一行），代码上线并连续 3 个运行日没再出现就自动关单。'
    '以上内容由脚本每晚重写，请把说明写在评论里。'
)


def _problem(
    last14,
    *,
    first_day='2026-12-01',
    last_day='2026-12-20',
    days=2,
    total=7,
    machines=None,
    commits=None,
):
    return {
        'priority': 'normal',
        'first_day': first_day,
        'last_day': last_day,
        'days': days,
        'total': total,
        'machines': ['box-a', 'box-b'] if machines is None else machines,
        'commits': ['a1b2c3d', 'd4e5f6a'] if commits is None else commits,
        'last14': last14,
    }


def _assert_body(text, problem, key, expected_summary):
    lines = text.splitlines()
    assert expected_summary in lines
    assert lines.index(expected_summary) < lines.index('| 日期 | 次数 |')
    expected_non_empty = [
        f'<!-- cloakup-problem: {key} -->',
        f"**首次** {problem['first_day']}　**最近** {problem['last_day']}　"
        f"**出现** {problem['days']} 天、共 {problem['total']} 次",
        f"- 机器：{'、'.join(problem['machines'])}",
        f"- 出现时的代码：{'、'.join(problem['commits']) or '—'}",
        f"- 建议：{ledger.ADVICE.get(key.split(':')[0], '')}",
        expected_summary,
        '| 日期 | 次数 |',
        '| --- | --- |',
        *[f'| {day} | {count or "·"} |' for day, count in problem['last14'].items()],
        FIX_NOTE,
    ]
    assert [line for line in lines if line] == expected_non_empty


def test_body_mixed_last14_adds_summary_before_table():
    key = 'behaviour:boss:reopen'
    problem = _problem(
        {'2026-12-17': 0, '2026-12-18': 2, '2026-12-19': 0, '2026-12-20': 5},
        days=2,
        total=7,
    )
    _assert_body(ledger.body(problem, key), problem, key, '近14天：出现 2 天，共 7 次')


def test_body_all_zero_and_empty_last14():
    zero_key = 'signal:liepin:login'
    zero_problem = _problem(
        {'2026-12-18': 0, '2026-12-19': 0, '2026-12-20': 0},
        days=3,
        total=6,
        machines=['box-c'],
        commits=[],
    )
    _assert_body(ledger.body(zero_problem, zero_key), zero_problem, zero_key, '近14天：出现 0 天，共 0 次')

    empty_key = 'error:worker:timeout'
    empty_problem = _problem({}, days=1, total=4, machines=['box-d'], commits=['abcdef0'])
    _assert_body(ledger.body(empty_problem, empty_key), empty_problem, empty_key, '近14天：出现 0 天，共 0 次')


def test_body_historical_totals_independent_from_last14():
    key = 'risk:boss:risk_notice'
    problem = _problem(
        {'2026-12-16': 0, '2026-12-17': 1, '2026-12-18': 0, '2026-12-19': 3, '2026-12-20': 4},
        first_day='2026-10-01',
        last_day='2026-12-20',
        days=15,
        total=42,
    )
    _assert_body(ledger.body(problem, key), problem, key, '近14天：出现 3 天，共 8 次')


def test_ledger_pipeline_renders_last14_summary_and_keeps_plan_rules(tmp_path):
    key = 'behaviour:boss:reopen'
    (tmp_path / 'machines').mkdir()
    (tmp_path / 'reports' / 'node-a').mkdir(parents=True)
    (tmp_path / 'machines' / 'node-a.json').write_text(
        json.dumps({'machine': 'node-a', 'platforms': {'boss': 'expected'}, 'updated_at': 0}),
        encoding='utf-8',
    )
    for day_str, count in [('2026-11-20', 4), ('2026-12-18', 2), ('2026-12-20', 3)]:
        payload = {
            'schema': 1,
            'machine': 'node-a',
            'platform': 'boss',
            'day': day_str,
            'generated_at': 100,
            'code': {'commit': 'abc1234', 'recent': ['abc1234']},
            'metrics': {'page_actions': 50},
            'problems': [{'key': key, 'priority': 'normal', 'count': count}],
        }
        (tmp_path / 'reports' / 'node-a' / f'{day_str}-boss.json').write_text(
            json.dumps(payload),
            encoding='utf-8',
        )

    day = date(2026, 12, 20)
    reports, machines, skipped = ledger.load(tmp_path)
    assert skipped == []
    probs = ledger.problems(reports, machines, day, set())
    actions = ledger.plan(probs, [], reports, machines, day)
    assert len(actions) == 1 and actions[0]['do'] == 'create' and actions[0]['key'] == key
    _assert_body(actions[0]['body'], probs[key], key, '近14天：出现 2 天，共 5 次')

    existing = {
        'number': 1,
        'key': key,
        'state': 'open',
        'closed_at': None,
        'created_at': '2026-12-01T00:00:00Z',
        'body': actions[0]['body'],
        'labels': ['cloakup', 'normal'],
        'comments': [],
    }
    assert ledger.plan(probs, [existing], reports, machines, day) == []
