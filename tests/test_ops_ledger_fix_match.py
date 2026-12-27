import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from ops import ledger

DAY = date(2026, 12, 20)
SH = timezone(timedelta(hours=8))
REOPEN = 'behaviour:boss:reopen'
RISK = 'risk:boss:risk_notice'


def d(offset: int) -> date:
    return DAY - timedelta(days=offset)


def stamp(day: date, hh: int = 23, mm: int = 5) -> str:
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=SH).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def make_report(
    offset: int,
    *keys: str,
    machine: str = 'pc-1',
    platform: str = 'boss',
    actions: int = 100,
    recent=None,
    commit: str = '0000000',
) -> dict:
    day = d(offset)
    recent_list = ['0000000'] if recent is None else list(recent)
    return {
        'schema': 1,
        'machine': machine,
        'platform': platform,
        'day': day.isoformat(),
        'late': False,
        'state': 'expected',
        'generated_at': datetime(day.year, day.month, day.day, 20, 31, tzinfo=SH).timestamp(),
        'code': {'commit': commit, 'recent': recent_list},
        'metrics': {'page_actions': actions},
        'problems': [{'key': k, 'priority': 'normal', 'count': 2} for k in keys],
    }


def make_machine(name: str = 'pc-1', platforms: tuple = ('boss',)) -> dict:
    return {
        'machine': name,
        'install_id': 'inst-1',
        'platforms': {p: 'expected' for p in platforms},
        'updated_at': 0,
    }


def write_workspace(root: Path, reports: list, machines=None) -> tuple:
    machines_dir = root / 'machines'
    machines_dir.mkdir(parents=True, exist_ok=True)
    for m in machines or [make_machine()]:
        m_name = m['machine']
        (machines_dir / f'{m_name}.json').write_text(json.dumps(m), encoding='utf-8')
    for r in reports:
        rdir = root / 'reports' / r['machine']
        rdir.mkdir(parents=True, exist_ok=True)
        r_day = r['day']
        r_plat = r['platform']
        (rdir / f'{r_day}-{r_plat}.json').write_text(json.dumps(r), encoding='utf-8')
    loaded_reports, loaded_machines, skipped = ledger.load(root)
    assert skipped == []
    return loaded_reports, loaded_machines


def make_issue(key: str, reports: list, machines: dict, comments: list) -> dict:
    probs = ledger.problems(reports, machines, DAY, set())
    p = probs.get(key)
    return {
        'number': 1,
        'key': key,
        'state': 'open',
        'closed_at': None,
        'created_at': stamp(d(14)),
        'body': ledger.body(p, key) if p else f'<!-- cloakup-problem: {key} -->',
        'labels': ['cloakup', 'normal'],
        'comments': comments,
    }


def comment(text: str, who: str = 'OWNER', at=None) -> dict:
    return {'body': text, 'author_association': who, 'created_at': at or stamp(d(5))}


def test_invalid_short_hash_three_days_blocked_and_valid_short_hash_passes(tmp_path: Path):
    fix_commit = 'abcdef123456'

    bad_reports, bad_machines = write_workspace(
        tmp_path / 'invalid_short',
        [
            make_report(3, REOPEN),
            make_report(2, recent=['abcdef']),
            make_report(1, recent=['abcdef']),
            make_report(0, recent=['abcdef']),
        ],
    )
    bad_issue = make_issue(REOPEN, bad_reports, bad_machines, [comment(f'/fixed {fix_commit}')])
    state, _ = ledger.verdict(REOPEN, bad_reports, bad_machines, DAY, fix_commit)
    assert state == 'open'
    bad_actions = ledger.plan(ledger.problems(bad_reports, bad_machines, DAY, set()), [bad_issue], bad_reports, bad_machines, DAY)
    assert bad_actions == []

    good_reports, good_machines = write_workspace(
        tmp_path / 'valid_short',
        [
            make_report(3, REOPEN),
            make_report(2, recent=['abcdef1']),
            make_report(1, recent=['abcdef1']),
            make_report(0, recent=['abcdef1']),
        ],
    )
    good_issue = make_issue(REOPEN, good_reports, good_machines, [comment(f'/fixed {fix_commit}')])
    state, note = ledger.verdict(REOPEN, good_reports, good_machines, DAY, fix_commit)
    assert state == 'close' and fix_commit in note
    good_actions = ledger.plan(ledger.problems(good_reports, good_machines, DAY, set()), [good_issue], good_reports, good_machines, DAY)
    assert [(a['do'], a['key']) for a in good_actions] == [('close', REOPEN)]
    assert fix_commit in good_actions[0]['note']


def test_bidirectional_valid_prefix_matching_and_mixed_invalid_entries(tmp_path: Path):
    full_hash = 'a1b2c3d4' * 5
    short_hash = full_hash[:7]

    cases = [
        ('long_fixed_short_recent', full_hash, [short_hash], 'close'),
        ('short_fixed_long_recent', short_hash, [full_hash], 'close'),
        ('exact_40_match', full_hash, [full_hash], 'close'),
        ('non_matching_valid', short_hash, ['a1b2c3e'], 'open'),
        (
            'mixed_invalid_with_valid',
            full_hash,
            ['', 'a', full_hash[:6], short_hash.upper(), short_hash + 'g', full_hash + '0', short_hash],
            'close',
        ),
    ]
    for name, fixed, recent, expected in cases:
        reports, machines = write_workspace(
            tmp_path / name,
            [
                make_report(3, REOPEN),
                make_report(2, recent=recent),
                make_report(1, recent=recent),
                make_report(0, recent=recent),
            ],
        )
        state, note = ledger.verdict(REOPEN, reports, machines, DAY, fixed)
        assert state == expected, name
        if expected == 'close':
            assert fixed in note, name


def test_invalid_commit_formats_rejected_for_report_and_fixed(tmp_path: Path):
    full_hash = 'a1b2c3d4' * 5
    valid_7 = full_hash[:7]

    bad_recent_cases = [
        ('empty', full_hash, ['']),
        ('one_char', full_hash, ['a']),
        ('six_chars', full_hash, [full_hash[:6]]),
        ('forty_one_chars', valid_7, [full_hash + 'a']),
        ('non_hex_recent', valid_7, [valid_7 + 'g']),
        ('uppercase_suffix_recent', valid_7, [valid_7 + 'A']),
        ('uppercase_recent', full_hash, [valid_7.upper()]),
        ('trailing_space_recent', valid_7, [valid_7 + ' ']),
        ('trailing_newline_recent', valid_7, [valid_7 + '\n']),
    ]
    for name, fixed, recent in bad_recent_cases:
        reports, machines = write_workspace(
            tmp_path / name,
            [
                make_report(3, REOPEN),
                make_report(2, recent=recent),
                make_report(1, recent=recent),
                make_report(0, recent=recent),
            ],
        )
        state, _ = ledger.verdict(REOPEN, reports, machines, DAY, fixed)
        assert state == 'open', name

    bad_fixed_cases = [
        ('six_char_fixed', full_hash[:6], [full_hash]),
        ('forty_one_char_fixed', full_hash + 'a', [full_hash]),
        ('uppercase_fixed_same_case', valid_7.upper(), [full_hash.upper()]),
        ('uppercase_fixed_lower_recent', valid_7.upper(), [full_hash]),
        ('non_hex_fixed', valid_7 + 'g', [valid_7 + 'g123']),
        ('space_fixed', valid_7 + ' ', [valid_7]),
        ('newline_fixed', valid_7 + '\n', [valid_7]),
        ('non_str_fixed', 42, [full_hash]),
    ]
    for name, fixed, recent in bad_fixed_cases:
        reports, machines = write_workspace(
            tmp_path / name,
            [
                make_report(3, REOPEN),
                make_report(2, recent=recent),
                make_report(1, recent=recent),
                make_report(0, recent=recent),
            ],
        )
        state, _ = ledger.verdict(REOPEN, reports, machines, DAY, fixed)
        assert state == 'open', name


def test_missing_or_malformed_version_list_not_evidence():
    fix_commit = 'abcdef123456'
    machines = {'pc-1': make_machine()}

    def malformed_reports(mutator):
        items = [make_report(3, REOPEN)]
        for offset in (2, 1, 0):
            r = make_report(offset)
            mutator(r)
            items.append(r)
        return items

    mutators = [
        ('missing_code', lambda r: r.pop('code')),
        ('none_code', lambda r: r.__setitem__('code', None)),
        ('str_code', lambda r: r.__setitem__('code', fix_commit)),
        ('missing_recent', lambda r: r['code'].pop('recent')),
        ('none_recent', lambda r: r['code'].__setitem__('recent', None)),
        ('str_recent', lambda r: r['code'].__setitem__('recent', fix_commit)),
        ('dict_recent', lambda r: r['code'].__setitem__('recent', {fix_commit: True})),
        ('empty_recent', lambda r: r['code'].__setitem__('recent', [])),
        ('non_str_items_recent', lambda r: r['code'].__setitem__('recent', [None, 42, ['abcdef1'], 'abc'])),
    ]
    for name, mutator in mutators:
        state, _ = ledger.verdict(REOPEN, malformed_reports(mutator), machines, DAY, fix_commit)
        assert state == 'open', name

    mixed = malformed_reports(lambda r: r['code'].__setitem__('recent', [None, 42, 'abc', 'abcdef1']))
    state, note = ledger.verdict(REOPEN, mixed, machines, DAY, fix_commit)
    assert state == 'close' and fix_commit in note


def test_invalid_short_hash_on_earlier_hit_does_not_invalidate_real_fix(tmp_path: Path):
    fix_commit = 'abcdef123456'
    reports, machines = write_workspace(
        tmp_path / 'earlier_hit',
        [
            make_report(5, REOPEN, recent=['abc']),
            make_report(4, REOPEN, recent=['abc']),
            make_report(2, recent=['abcdef1']),
            make_report(1, recent=['abcdef1']),
            make_report(0, recent=['abcdef1']),
        ],
    )
    state, note = ledger.verdict(REOPEN, reports, machines, DAY, fix_commit)
    assert state == 'close' and fix_commit in note


def test_run_day_threshold_natural_recovery_and_risk_policy_unchanged(tmp_path: Path):
    fix_commit = 'abcdef123456'

    low_reports, low_machines = write_workspace(
        tmp_path / 'low_actions',
        [
            make_report(3, REOPEN),
            make_report(2, actions=30, recent=['abcdef1']),
            make_report(1, actions=30, recent=['abcdef1']),
            make_report(0, actions=29, recent=['abcdef1']),
        ],
    )
    assert ledger.verdict(REOPEN, low_reports, low_machines, DAY, fix_commit)[0] == 'open'

    ok_reports, ok_machines = write_workspace(
        tmp_path / 'ok_actions',
        [
            make_report(3, REOPEN),
            make_report(2, actions=30, recent=['abcdef1']),
            make_report(1, actions=30, recent=['abcdef1']),
            make_report(0, actions=30, recent=['abcdef1']),
        ],
    )
    state, note = ledger.verdict(REOPEN, ok_reports, ok_machines, DAY, fix_commit)
    assert state == 'close' and fix_commit in note

    quiet_six_reports, quiet_six_machines = write_workspace(
        tmp_path / 'quiet_six',
        [make_report(7, REOPEN), *[make_report(i, recent=['abc']) for i in range(5, -1, -1)]],
    )
    assert ledger.verdict(REOPEN, quiet_six_reports, quiet_six_machines, DAY, fix_commit)[0] == 'open'

    quiet_seven_reports, quiet_seven_machines = write_workspace(
        tmp_path / 'quiet_seven',
        [make_report(7, REOPEN), *[make_report(i, recent=['abc']) for i in range(6, -1, -1)]],
    )
    state, note = ledger.verdict(REOPEN, quiet_seven_reports, quiet_seven_machines, DAY, fix_commit)
    assert state == 'close' and '未修复' in note

    risk_reports, risk_machines = write_workspace(
        tmp_path / 'risk_policy',
        [
            make_report(3, RISK),
            make_report(2, recent=['abcdef1']),
            make_report(1, recent=['abcdef1']),
            make_report(0, recent=['abcdef1']),
        ],
    )
    risk_issue = make_issue(RISK, risk_reports, risk_machines, [comment(f'/fixed {fix_commit}')])
    assert ledger.verdict(RISK, risk_reports, risk_machines, DAY, fix_commit)[0] == 'open'
    assert ledger.plan(ledger.problems(risk_reports, risk_machines, DAY, set()), [risk_issue], risk_reports, risk_machines, DAY) == []
