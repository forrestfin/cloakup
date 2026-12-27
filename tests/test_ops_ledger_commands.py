import json
from datetime import date, datetime, timedelta, timezone

from ops import ledger

DAY = date(2026, 12, 20)
SH = timezone(timedelta(hours=8))
FIXED_RE = r'^/fixed\s+([0-9a-f]{7,40})\s*$'
RETIRE_RE = r'^/retire\s*$'
REOPEN = 'behaviour:boss:reopen'
SIGNAL = 'signal:boss:unknown_popup'


def _day(n: int) -> date:
    return DAY - timedelta(days=n)


def _stamp(day: date, hh: int = 23, mm: int = 5) -> str:
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=SH).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _report(n: int, *keys: str, machine: str = 'pc-1', recent: tuple[str, ...] = ('aaaaaaa',)) -> dict:
    day = _day(n)
    ts = datetime(day.year, day.month, day.day, 20, 31, tzinfo=SH).timestamp()
    return {
        'schema': 1, 'machine': machine, 'platform': 'boss', 'day': day.isoformat(), 'late': False, 'state': 'expected',
        'generated_at': ts, 'code': {'commit': recent[0], 'recent': list(recent)}, 'metrics': {'page_actions': 100},
        'problems': [{'key': k, 'priority': 'normal', 'count': 2} for k in keys],
    }


def _issue(key: str, number: int, comments, body=None, labels=('cloakup', 'normal')) -> dict:
    return {
        'number': number, 'key': key, 'state': 'open', 'closed_at': None, 'created_at': _stamp(_day(10)),
        'body': body if body is not None else f'<!-- cloakup-problem: {key} -->', 'labels': list(labels), 'comments': comments,
    }


def _bad_comments(cmd: str) -> list:
    return [
        None, cmd, 42, [cmd],
        {'author_association': 'OWNER', 'body': None, 'created_at': '2026-12-15T10:00:00Z'},
        {'author_association': 'OWNER', 'body': 999, 'created_at': '2026-12-15T10:00:00Z'},
        {'author_association': 'OWNER', 'body': [cmd], 'created_at': '2026-12-15T10:00:00Z'},
        {'author_association': 'OWNER', 'body': cmd},
        {'author_association': 'OWNER', 'body': cmd, 'created_at': None},
        {'author_association': 'OWNER', 'body': cmd, 'created_at': ''},
        {'author_association': 'OWNER', 'body': cmd, 'created_at': 'not-a-time'},
        {'author_association': 'OWNER', 'body': cmd, 'created_at': 123},
        {'author_association': 'OWNER', 'body': cmd, 'created_at': '2026-12-19T12:00:00'},
        {'author_association': 'OWNER', 'body': cmd, 'created_at': '2026-12-19'},
        {'author_association': 'CONTRIBUTOR', 'body': cmd, 'created_at': '2026-12-19T12:00:00Z'},
        {'author_association': 'NONE', 'body': cmd, 'created_at': '2026-12-19T12:00:00Z'},
        {'body': cmd, 'created_at': '2026-12-19T12:00:00Z'},
        {'author_association': 'OWNER', 'body': f'note {cmd}\n{cmd} extra', 'created_at': '2026-12-19T12:00:00Z'},
    ]


def test_commands_ignores_corrupt_comments_and_preserves_rules_and_order():
    t_sh = datetime(2026, 12, 16, 9, 0, tzinfo=SH)
    t_utc = datetime(2026, 12, 15, 8, 30, tzinfo=timezone.utc)
    t_ny = datetime(2026, 12, 17, 1, 0, tzinfo=timezone(timedelta(hours=-5)))
    comments = [
        *_bad_comments('/fixed 1a2b3c4'),
        {'author_association': 'COLLABORATOR', 'body': '说明\n/fixed a1b2c3d\n/fixed c0ffee1234abcd  ', 'created_at': '2026-12-16T09:00:00+08:00'},
        {'author_association': 'OWNER', 'body': '/fixed abcdef', 'created_at': '2026-12-16T10:00:00Z'},
        {'author_association': 'MEMBER', 'body': '/fixed ffedcba\n/retire', 'created_at': '2026-12-15T08:30:00Z'},
        *_bad_comments('/retire'),
        {'author_association': 'OWNER', 'body': '停用\n/retire  ', 'created_at': '2026-12-17T01:00:00-05:00'},
    ]
    iss = _issue(REOPEN, 1, comments)
    fixed = ledger._commands(iss, FIXED_RE)
    assert fixed == [('a1b2c3d', t_sh), ('c0ffee1234abcd', t_sh), ('ffedcba', t_utc)]
    assert all(at.tzinfo is not None and at.utcoffset() is not None for _, at in fixed)
    retired = ledger._commands(iss, RETIRE_RE)
    assert [(m.strip(), at) for m, at in retired] == [('/retire', t_utc), ('/retire', t_ny)]
    assert all(at.tzinfo is not None and at.utcoffset() is not None for _, at in retired)


def test_commands_missing_or_non_list_comments_treated_as_empty():
    valid = {'author_association': 'OWNER', 'body': '/fixed a1b2c3d\n/retire', 'created_at': '2026-12-15T10:00:00Z'}
    for iss in ({}, {'comments': None}, {'comments': '/retire'}, {'comments': valid}, {'comments': 42}):
        assert ledger._commands(iss, FIXED_RE) == []
        assert ledger._commands(iss, RETIRE_RE) == []


def test_retired_ignores_corrupt_comments_and_prevents_false_retirement():
    reports = [_report(8, machine='pc-bad'), _report(8, machine='pc-ok'), _report(8, machine='pc-back'), _report(1, machine='pc-back')]
    issues = [
        _issue('missing:pc-bad:boss', 1, _bad_comments('/retire')),
        _issue('missing:pc-nonlist:boss', 2, 'not-a-list'),
        _issue('missing:pc-ok:boss', 3, [*_bad_comments('/retire'), {'author_association': 'MEMBER', 'body': '/retire', 'created_at': _stamp(_day(5))}]),
        _issue('missing:pc-back:boss', 4, [*_bad_comments('/retire'), {'author_association': 'OWNER', 'body': '/retire', 'created_at': _stamp(_day(5))}]),
    ]
    assert ledger.retired(issues, reports) == {'pc-ok'}


def test_nightly_merge_with_mixed_comments(tmp_path):
    for name in ('pc-1', 'pc-2', 'pc-3', 'pc-4'):
        path = tmp_path / 'machines' / f'{name}.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'machine': name, 'platforms': {'boss': 'expected'}, 'updated_at': 0}), encoding='utf-8')
    raw_reports = [
        _report(3, REOPEN, machine='pc-1', recent=('aaaaaaa',)),
        *(_report(n, machine='pc-1', recent=('bbbbbbb', 'aaaaaaa')) for n in (2, 1, 0)),
        _report(3, SIGNAL, machine='pc-2', recent=('aaaaaaa',)),
        *(_report(n, machine='pc-2', recent=('bbbbbbb', 'aaaaaaa')) for n in (2, 1, 0)),
        _report(8, machine='pc-3'),
        _report(8, machine='pc-4'),
    ]
    for rep in raw_reports:
        path = tmp_path / 'reports' / rep['machine'] / f"{rep['day']}-{rep['platform']}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rep), encoding='utf-8')

    reports, machines, skipped = ledger.load(tmp_path)
    assert skipped == []
    base_probs = ledger.problems(reports, machines, DAY, set())
    issues = [
        _issue(REOPEN, 1, [*_bad_comments('/fixed bbbbbbb'), {'author_association': 'OWNER', 'body': '/fixed ccccccc', 'created_at': '2026-12-18T10:00:00+08:00'}, {'author_association': 'COLLABORATOR', 'body': '/fixed bbbbbbb', 'created_at': '2026-12-18T03:00:00Z'}]),
        _issue(SIGNAL, 2, _bad_comments('/fixed bbbbbbb'), body=ledger.body(base_probs[SIGNAL], SIGNAL)),
        _issue('missing:pc-3:boss', 3, [*_bad_comments('/retire'), {'author_association': 'COLLABORATOR', 'body': '/retire', 'created_at': _stamp(_day(5))}], labels=('cloakup', 'top')),
        _issue('missing:pc-4:boss', 4, _bad_comments('/retire'), body=ledger.body(base_probs['missing:pc-4:boss'], 'missing:pc-4:boss'), labels=('cloakup', 'top')),
    ]
    out_of_use = ledger.retired(issues, reports)
    assert out_of_use == {'pc-3'}
    probs = ledger.problems(reports, machines, DAY, out_of_use)
    assert 'missing:pc-3:boss' not in probs and 'missing:pc-4:boss' in probs
    actions = ledger.plan(probs, issues, reports, machines, DAY)
    assert [(a['do'], a['key']) for a in actions] == [('close', REOPEN), ('close', 'missing:pc-3:boss')]
    assert 'bbbbbbb' in actions[0]['note'] and '停用' in actions[1]['note']
