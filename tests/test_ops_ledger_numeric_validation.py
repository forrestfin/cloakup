import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from ops import ledger

DAY = date(2026, 12, 20)
SH = timezone(timedelta(hours=8))
TS = datetime(2026, 12, 20, 20, 31, tzinfo=SH).timestamp()
HUGE_POS = 10 ** 400
HUGE_NEG = -(10 ** 400)


def _write_report(
    root: Path,
    machine: str,
    *,
    day: str = '2026-12-20',
    platform: str = 'boss',
    generated_at=TS,
    metrics=None,
    problems=(),
) -> Path:
    path = root / 'reports' / machine / f'{day}-{platform}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        'schema': ledger.SCHEMA,
        'machine': machine,
        'platform': platform,
        'day': day,
        'late': False,
        'state': 'expected',
        'generated_at': generated_at,
        'code': {'commit': 'aaaaaaa', 'recent': ['aaaaaaa']},
        'metrics': {'page_actions': 100} if metrics is None else metrics,
        'problems': list(problems),
    }
    path.write_text(json.dumps(data), encoding='utf-8')
    return path


def _write_machine(
    root: Path,
    name: str,
    *,
    updated_at=TS,
    platforms=None,
) -> Path:
    path = root / 'machines' / f'{name}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        'machine': name,
        'install_id': 'inst-1',
        'platforms': {'boss': 'expected'} if platforms is None else platforms,
        'updated_at': updated_at,
    }
    path.write_text(json.dumps(data), encoding='utf-8')
    return path


def _assert_skipped_safe(skipped: list[str], expected_paths: list[Path], root: Path) -> None:
    expected = {str(p.relative_to(root)) for p in expected_paths}
    assert len(skipped) == len(expected)
    seen = set()
    for entry in skipped:
        rel, sep, exc_name = entry.partition('：')
        assert sep == '：'
        assert rel in expected
        assert exc_name in {'OverflowError', 'ValueError'}
        lowered = entry.lower()
        for token in ('nan', 'inf', 'infinity', '1e400', '10000'):
            assert token not in lowered
        seen.add(rel)
    assert seen == expected


def test_huge_integers_only_skip_bad_records_and_keep_good_stats(tmp_path: Path) -> None:
    _write_report(
        tmp_path,
        'pc-good',
        problems=[{'key': 'behaviour:boss:reopen', 'priority': 'normal', 'count': 2}],
    )
    _write_machine(tmp_path, 'pc-good', updated_at=TS)
    _write_machine(tmp_path, 'pc-miss', updated_at=TS)

    bad_paths = [
        _write_report(
            tmp_path,
            'pc-bad-gen',
            generated_at=HUGE_POS,
            problems=[{'key': 'behaviour:boss:burst', 'priority': 'top', 'count': 9}],
        ),
        _write_report(
            tmp_path,
            'pc-bad-act',
            metrics={'page_actions': HUGE_NEG},
            problems=[{'key': 'behaviour:boss:no_rest', 'priority': 'normal', 'count': 3}],
        ),
        _write_machine(tmp_path, 'pc-bad-mach', updated_at=HUGE_POS),
    ]

    reports, machines, skipped = ledger.load(tmp_path)

    assert [r['machine'] for r in reports] == ['pc-good']
    assert sorted(machines) == ['pc-good', 'pc-miss']
    _assert_skipped_safe(skipped, bad_paths, tmp_path)

    found = ledger.problems(reports, machines, DAY, set())
    assert set(found) == {'behaviour:boss:reopen', 'missing:pc-miss:boss'}
    assert found['behaviour:boss:reopen']['machines'] == ['pc-good']
    assert found['behaviour:boss:reopen']['total'] == 2
    assert found['missing:pc-miss:boss']['priority'] == 'top'

    actions = ledger.plan(found, [], reports, machines, DAY)
    assert [(a['do'], a['key'], a['priority']) for a in actions] == [
        ('create', 'behaviour:boss:reopen', 'normal'),
        ('create', 'missing:pc-miss:boss', 'top'),
    ]


def test_report_non_finite_values_and_strings_are_skipped_without_leaking_raw(tmp_path: Path) -> None:
    _write_report(tmp_path, 'pc-good')

    bad_values = [
        float('nan'),
        float('inf'),
        float('-inf'),
        'NaN',
        'nan',
        'inf',
        '-inf',
        '+inf',
        'Infinity',
        '-Infinity',
        '1e400',
        '-1e400',
        str(HUGE_POS),
    ]
    bad_paths = []
    for idx, value in enumerate(bad_values):
        bad_paths.append(_write_report(tmp_path, f'pc-bad-gen-{idx}', generated_at=value))
        bad_paths.append(_write_report(tmp_path, f'pc-bad-act-{idx}', metrics={'page_actions': value}))

    reports, machines, skipped = ledger.load(tmp_path)

    assert [r['machine'] for r in reports] == ['pc-good']
    assert machines == {}
    _assert_skipped_safe(skipped, bad_paths, tmp_path)


def test_machine_non_finite_values_and_strings_are_skipped_without_leaking_raw(tmp_path: Path) -> None:
    _write_machine(tmp_path, 'pc-good', updated_at=TS)

    bad_values = [
        HUGE_NEG,
        float('nan'),
        float('inf'),
        float('-inf'),
        'NaN',
        'nan',
        'inf',
        '-inf',
        '+inf',
        'Infinity',
        '-Infinity',
        '1e400',
        '-1e400',
        str(HUGE_POS),
    ]
    bad_paths = [
        _write_machine(tmp_path, f'pc-bad-mach-{idx}', updated_at=value)
        for idx, value in enumerate(bad_values)
    ]

    reports, machines, skipped = ledger.load(tmp_path)

    assert reports == []
    assert list(machines) == ['pc-good']
    _assert_skipped_safe(skipped, bad_paths, tmp_path)

    found = ledger.problems(reports, machines, DAY, set())
    assert set(found) == {'missing:pc-good:boss'}


def test_valid_zeros_numeric_strings_and_missing_page_actions_remain_compatible(tmp_path: Path) -> None:
    report_paths = [
        _write_report(tmp_path, 'pc-zero-int', generated_at=0, metrics={'page_actions': 0}),
        _write_report(tmp_path, 'pc-zero-float', generated_at=0.0, metrics={'page_actions': 0.0}),
        _write_report(tmp_path, 'pc-zero-str', generated_at='0', metrics={'page_actions': '0'}),
        _write_report(tmp_path, 'pc-num-str', generated_at='3600.5', metrics={'page_actions': '42.5'}),
        _write_report(tmp_path, 'pc-missing-pa', generated_at=TS, metrics={}),
        _write_report(tmp_path, 'pc-none-pa', generated_at=TS, metrics={'page_actions': None}),
    ]
    for path in report_paths:
        ledger._valid(json.loads(path.read_text(encoding='utf-8')), path)

    _write_machine(tmp_path, 'pc-zero-int', updated_at=0)
    _write_machine(tmp_path, 'pc-zero-float', updated_at=0.0)
    _write_machine(tmp_path, 'pc-zero-str', updated_at='0')
    _write_machine(tmp_path, 'pc-num-str', updated_at='3600.5')

    reports, machines, skipped = ledger.load(tmp_path)

    assert skipped == []
    assert {r['machine'] for r in reports} == {
        'pc-zero-int',
        'pc-zero-float',
        'pc-zero-str',
        'pc-num-str',
        'pc-missing-pa',
        'pc-none-pa',
    }
    assert set(machines) == {'pc-zero-int', 'pc-zero-float', 'pc-zero-str', 'pc-num-str'}


def test_valid_direct_rejects_non_finite_and_huge_integers(tmp_path: Path) -> None:
    bad_values = [
        HUGE_POS,
        HUGE_NEG,
        float('nan'),
        float('inf'),
        float('-inf'),
        'NaN',
        'inf',
        '-inf',
        '+inf',
        '-Infinity',
        '1e400',
    ]
    for idx, value in enumerate(bad_values):
        path_gen = _write_report(tmp_path, f'pc-dir-gen-{idx}', generated_at=value)
        with pytest.raises((ValueError, OverflowError)):
            ledger._valid(json.loads(path_gen.read_text(encoding='utf-8')), path_gen)

        path_act = _write_report(tmp_path, f'pc-dir-act-{idx}', metrics={'page_actions': value})
        with pytest.raises((ValueError, OverflowError)):
            ledger._valid(json.loads(path_act.read_text(encoding='utf-8')), path_act)


def test_numeric_strings_survive_missing_retirement_and_fixed_verdict(tmp_path: Path) -> None:
    # Registration without a report must reach datetime.fromtimestamp with a number.
    path = _write_machine(tmp_path, 'pc-new', updated_at='3600.5')
    key = 'behaviour:boss:reopen'
    for offset in range(4):
        when = DAY - timedelta(days=3-offset)
        _write_report(tmp_path, 'pc-test', day=when.isoformat(),
                      generated_at=str(TS - (3-offset)*86400),
                      metrics={'page_actions': '30'},
                      problems=[] if offset else [{'key': key, 'count': 1, 'priority': 'normal'}])
    reports, machines, skipped = ledger.load(tmp_path)
    assert not skipped
    assert machines['pc-new']['updated_at'] == 3600.5
    assert json.loads(path.read_text())['updated_at'] == '3600.5'
    comment = {'body': '/retire', 'created_at': '2026-12-18T11:00:00Z', 'author_association': 'OWNER'}
    retired = ledger.retired([{'key': 'missing:pc-test:boss', 'comments': [comment]}], reports)
    assert retired == set()
    found = ledger.problems(reports, machines, DAY, retired)
    assert found['missing:pc-new:boss']['days'] == ledger.LOOKBACK_DAYS
    issue = {'key': key, 'number': 1, 'state': 'open', 'labels': [],
             'comments': [dict(comment, body='/fixed aaaaaaa')]}
    actions = ledger.plan(found, [issue], reports, machines, DAY)
    assert [(a['do'], a['key']) for a in actions] == [('close', key), ('create', 'missing:pc-new:boss')]


def test_reject_boolean_counts_and_out_of_range_times_before_planning(tmp_path: Path) -> None:
    _write_machine(tmp_path, 'ok')
    invalid = []
    for i, value in enumerate([True, False, 1e30, '1e30', -1, '253402300799']):
        invalid.append(_write_machine(tmp_path, f'm{i}', updated_at=value))
        invalid.append(_write_report(tmp_path, f'r{i}', generated_at=value))
    for i, value in enumerate([True, False, -1, '', [], {}]):
        invalid.append(_write_report(tmp_path, f'p{i}', metrics={'page_actions': value}))
    invalid.append(_write_report(tmp_path, 'bad-count', problems=[
        {'key': 'signal:boss:login', 'priority': 'normal', 'count': True}]))
    reports, machines, skipped = ledger.load(tmp_path)
    assert reports == [] and set(machines) == {'ok'}
    _assert_skipped_safe(skipped, invalid, tmp_path)
    assert set(ledger.problems(reports, machines, DAY, set())) == {'missing:ok:boss'}


def test_nested_json_does_not_interrupt_other_reports_and_machines(tmp_path):
    deeply_nested = '[' * 3000 + '0' + ']' * 3000
    _write_machine(tmp_path, 'bad').write_text(deeply_nested)
    _write_machine(tmp_path, 'good')
    _write_report(tmp_path, 'bad').write_text(deeply_nested)
    _write_report(tmp_path, 'good')
    reports, machines, skipped = ledger.load(tmp_path)
    assert len(skipped) == 2
    assert [r['machine'] for r in reports] == ['good']
    assert list(machines) == ['good']
