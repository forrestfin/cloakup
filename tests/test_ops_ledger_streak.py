from datetime import date, datetime, timedelta, timezone
import json

from ops import ledger

SHANGHAI = timezone(timedelta(hours=8))


def _write_machine(root, name='sim-1', platforms=('boss',), updated_at=0):
    path = root / 'machines' / f'{name}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        'machine': name,
        'platforms': {p: 'expected' for p in platforms},
        'updated_at': updated_at,
    }
    path.write_text(json.dumps(payload), encoding='utf-8')


def _write_report(
    root,
    day,
    problems=(),
    *,
    machine='sim-1',
    platform='boss',
    actions=80,
    commit='abc1234',
    recent=None,
    late=False,
):
    path = root / 'reports' / machine / f'{day.isoformat()}-{platform}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    generated_at = datetime(day.year, day.month, day.day, 20, 30, tzinfo=SHANGHAI).timestamp()
    payload = {
        'schema': 1,
        'machine': machine,
        'platform': platform,
        'day': day.isoformat(),
        'late': late,
        'generated_at': generated_at,
        'code': {'commit': commit, 'recent': list(recent or (commit,))},
        'metrics': {'page_actions': actions},
        'problems': [
            {'key': key, 'priority': priority, 'count': count}
            for key, count, priority in problems
        ],
    }
    path.write_text(json.dumps(payload), encoding='utf-8')


def _make_problem(
    last14,
    *,
    first_day='2025-01-01',
    last_day='2025-12-31',
    days=30,
    total=99,
    machines=('sim-1',),
    commits=('abc1234',),
    priority='normal',
):
    return {
        'priority': priority,
        'first_day': first_day,
        'last_day': last_day,
        'days': days,
        'total': total,
        'machines': list(machines),
        'commits': list(commits),
        'last14': last14,
    }


def _assert_continuity_line(text, expected_current, expected_longest):
    lines = text.splitlines()
    expected = f'近 14 天连续性：截至末日连续 {expected_current} 天，最长连续 {expected_longest} 天'
    assert lines.count(expected) == 1
    stats_idx = [i for i, line in enumerate(lines) if line.startswith('**首次** ')]
    machines_idx = [i for i, line in enumerate(lines) if line.startswith('- 机器：')]
    assert len(stats_idx) == 1
    assert len(machines_idx) == 1
    streak_idx = lines.index(expected)
    assert stats_idx[0] < streak_idx < machines_idx[0]


def test_body_continuity_layout_and_preserved_sections_from_reports(tmp_path):
    key = 'behaviour:boss:reopen'
    day = date(2026, 5, 10)
    _write_machine(tmp_path, 'sim-1', ('boss',))
    _write_report(tmp_path, date(2026, 4, 1), [(key, 7, 'normal')])
    daily_counts = {
        date(2026, 5, 1): 3,
        date(2026, 5, 2): 1,
        date(2026, 5, 3): 2,
        date(2026, 5, 4): 5,
        date(2026, 5, 5): 0,
        date(2026, 5, 6): 0,
        date(2026, 5, 7): 0,
        date(2026, 5, 8): 0,
        date(2026, 5, 9): 2,
        date(2026, 5, 10): 4,
    }
    for d, count in daily_counts.items():
        items = [(key, count, 'normal')] if count else []
        _write_report(tmp_path, d, items)

    reports, machines, skipped = ledger.load(tmp_path)
    assert skipped == []
    probs = ledger.problems(reports, machines, day, set())
    text = ledger.body(probs[key], key)
    lines = text.splitlines()

    _assert_continuity_line(text, 2, 4)
    assert lines[0] == f'<!-- cloakup-problem: {key} -->'
    assert '**首次** 2026-04-01\u3000**最近** 2026-05-10\u3000**出现** 7 天、共 24 次' in lines
    assert '- 机器：sim-1' in lines
    assert '- 出现时的代码：abc1234' in lines
    assert f"- 建议：{ledger.ADVICE['behaviour']}" in lines
    assert '| 日期 | 次数 |' in lines
    assert '| --- | --- |' in lines
    assert '| 2026-05-01 | 3 |' in lines
    assert '| 2026-05-05 | · |' in lines
    assert '| 2026-05-10 | 4 |' in lines
    assert (
        '修好后评论 `/fixed 提交号`（单独一行），代码上线并连续 3 个运行日没再出现就自动关单。'
        '以上内容由脚本每晚重写，请把说明写在评论里。'
    ) in lines


def test_sporadic_zero_end_day_single_day_empty_and_all_zero():
    key = 'signal:boss:login'

    zero_end = _make_problem(
        {
            '2026-06-01': 1,
            '2026-06-02': 2,
            '2026-06-03': 1,
            '2026-06-04': 0,
        }
    )
    _assert_continuity_line(ledger.body(zero_end, key), 0, 3)

    single_end = _make_problem(
        {
            '2026-06-01': 0,
            '2026-06-02': 0,
            '2026-06-03': 5,
        }
    )
    _assert_continuity_line(ledger.body(single_end, key), 1, 1)

    empty_table = _make_problem({}, days=12, total=40)
    _assert_continuity_line(ledger.body(empty_table, key), 0, 0)

    all_zero = _make_problem(
        {
            '2026-06-01': 0,
            '2026-06-02': 0,
            '2026-06-03': 0,
        }
    )
    _assert_continuity_line(ledger.body(all_zero, key), 0, 0)


def test_unordered_keys_calendar_gaps_and_ignores_history_or_system_today():
    key = 'behaviour:boss:burst'

    shuffled = _make_problem(
        {
            '2022-07-10': 2,
            '2022-07-09': 1,
            '2022-07-05': 1,
            '2022-07-06': 2,
            '2022-07-07': 3,
            '2022-07-08': 0,
        },
        first_day='2020-01-01',
        last_day='2026-12-27',
        days=50,
        total=200,
    )
    _assert_continuity_line(ledger.body(shuffled, key), 2, 3)

    with_gaps = _make_problem(
        {
            '2029-08-05': 2,
            '2029-08-01': 1,
            '2029-08-02': 3,
            '2029-08-04': 1,
            '2029-08-07': 4,
        },
        first_day='2029-01-01',
        last_day='2029-08-07',
        days=15,
        total=60,
    )
    gap_body = ledger.body(with_gaps, key)
    _assert_continuity_line(gap_body, 1, 2)
    for iso_day, count in with_gaps['last14'].items():
        assert f'| {iso_day} | {count} |' in gap_body.splitlines()


def test_cross_month_leap_year_and_cross_year_boundaries():
    key = 'signal:liepin:unknown_popup'

    non_leap_feb_mar = _make_problem(
        {
            '2026-02-27': 1,
            '2026-02-28': 2,
            '2026-03-01': 1,
            '2026-03-02': 3,
        }
    )
    _assert_continuity_line(ledger.body(non_leap_feb_mar, key), 4, 4)

    leap_feb_mar = _make_problem(
        {
            '2024-02-28': 1,
            '2024-02-29': 1,
            '2024-03-01': 2,
        }
    )
    _assert_continuity_line(ledger.body(leap_feb_mar, key), 3, 3)

    leap_missing_29 = _make_problem(
        {
            '2024-02-27': 1,
            '2024-02-28': 1,
            '2024-03-01': 2,
        }
    )
    _assert_continuity_line(ledger.body(leap_missing_29, key), 1, 2)

    cross_year = _make_problem(
        {
            '2026-01-02': 1,
            '2025-12-30': 2,
            '2026-01-01': 3,
            '2025-12-31': 1,
        }
    )
    _assert_continuity_line(ledger.body(cross_year, key), 4, 4)

    cross_year_gap = _make_problem(
        {
            '2025-12-29': 1,
            '2025-12-30': 1,
            '2026-01-01': 1,
        }
    )
    _assert_continuity_line(ledger.body(cross_year_gap, key), 1, 2)

    thirty_day_month = _make_problem(
        {
            '2026-04-29': 0,
            '2026-04-30': 1,
            '2026-05-01': 2,
        }
    )
    _assert_continuity_line(ledger.body(thirty_day_month, key), 2, 2)


def test_cross_year_pipeline_and_plan_policy_preserved(tmp_path):
    key = 'signal:boss:login'
    day = date(2026, 1, 2)
    _write_machine(tmp_path, 'sim-1', ('boss',))
    for d in (date(2025, 12, 28), date(2025, 12, 29)):
        _write_report(tmp_path, d, [])
    for d in (date(2025, 12, 30), date(2025, 12, 31), date(2026, 1, 1), date(2026, 1, 2)):
        _write_report(tmp_path, d, [(key, 1, 'normal')])

    reports, machines, skipped = ledger.load(tmp_path)
    assert skipped == []
    probs = ledger.problems(reports, machines, day, set())
    created = ledger.plan(probs, [], reports, machines, day)
    assert [(a['do'], a['key']) for a in created] == [('create', key)]
    _assert_continuity_line(created[0]['body'], 4, 4)

    open_issue = {
        'number': 1,
        'key': key,
        'state': 'open',
        'closed_at': None,
        'created_at': '2025-12-30T15:00:00Z',
        'body': created[0]['body'],
        'labels': ['cloakup', 'normal'],
        'comments': [],
    }
    assert ledger.plan(probs, [open_issue], reports, machines, day) == []

    legacy_body = '\n'.join(
        line
        for line in created[0]['body'].splitlines()
        if not line.startswith('近 14 天连续性：')
    ) + '\n'
    legacy_issue = {**open_issue, 'body': legacy_body}
    updated = ledger.plan(probs, [legacy_issue], reports, machines, day)
    assert [(a['do'], a['key']) for a in updated] == [('update', key)]
    _assert_continuity_line(updated[0]['body'], 4, 4)

    for offset in range(1, 8):
        _write_report(tmp_path, day + timedelta(days=offset), [], actions=80)
    later_day = date(2026, 1, 9)
    later_reports, later_machines, later_skipped = ledger.load(tmp_path)
    assert later_skipped == []
    later_probs = ledger.problems(later_reports, later_machines, later_day, set())
    closed = ledger.plan(later_probs, [open_issue], later_reports, later_machines, later_day)
    assert [(a['do'], a['key']) for a in closed] == [('close', key)]


def test_full_14_day_continuous_streak_across_machines(tmp_path):
    key = 'error:worker:timeout'
    day = date(2026, 3, 5)
    _write_machine(tmp_path, 'sim-1', ('liepin',))
    _write_machine(tmp_path, 'sim-2', ('liepin',))
    for offset in range(14):
        d = day - timedelta(days=offset)
        _write_report(tmp_path, d, [(key, 1, 'normal')], machine='sim-1', platform='liepin')
        _write_report(tmp_path, d, [(key, 1, 'normal')], machine='sim-2', platform='liepin')

    reports, machines, skipped = ledger.load(tmp_path)
    assert skipped == []
    probs = ledger.problems(reports, machines, day, set())
    text = ledger.body(probs[key], key)
    lines = text.splitlines()

    _assert_continuity_line(text, 14, 14)
    assert '**首次** 2026-02-20\u3000**最近** 2026-03-05\u3000**出现** 14 天、共 28 次' in lines
    assert '- 机器：sim-1、sim-2' in lines
