import json
from datetime import date, datetime, timedelta, timezone

from ops import ledger

SHANGHAI = timezone(timedelta(hours=8))


def _report_payload(day_val: date, *, machine: str = 'pc-1', platform: str = 'boss', late: bool = False, actions: int = 100):
    return {
        'schema': 1,
        'machine': machine,
        'platform': platform,
        'day': day_val.isoformat(),
        'late': late,
        'state': 'expected',
        'generated_at': datetime(day_val.year, day_val.month, day_val.day, 20, 30, tzinfo=SHANGHAI).timestamp(),
        'code': {'commit': 'aaaaaaa', 'recent': ['aaaaaaa']},
        'metrics': {'page_actions': actions},
        'problems': [],
    }


def _write_report(root, day_val: date, *, machine: str = 'pc-1', platform: str = 'boss', late: bool = False, actions: int = 100):
    path = root / 'reports' / machine / f'{day_val.isoformat()}-{platform}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(_report_payload(day_val, machine=machine, platform=platform, late=late, actions=actions)),
        encoding='utf-8',
    )


def _write_machine(root, name: str = 'pc-1', platforms=('boss',)):
    path = root / 'machines' / f'{name}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        'machine': name,
        'install_id': 'inst-1',
        'platforms': {p: 'expected' for p in platforms},
        'updated_at': 0,
    }
    path.write_text(json.dumps(data), encoding='utf-8')


def _open_issue(key: str, created_at: str, *, number: int = 1, comments=(), labels=('cloakup', 'top')):
    return {
        'number': number,
        'key': key,
        'state': 'open',
        'closed_at': None,
        'created_at': created_at,
        'body': f'<!-- cloakup-problem: {key} -->',
        'labels': list(labels),
        'comments': list(comments),
    }


def _plan_for(reports, machines, issues, day_val: date):
    out_of_use = ledger.retired(issues, reports)
    probs = ledger.problems(reports, machines, day_val, out_of_use)
    return ledger.plan(probs, issues, reports, machines, day_val)


def test_resume_note_appends_stats_and_filters_scope(tmp_path):
    _write_machine(tmp_path, 'pc-1', ('boss',))
    _write_report(tmp_path, date(2026, 12, 11), late=True)
    _write_report(tmp_path, date(2026, 12, 14), late=False)
    _write_report(tmp_path, date(2026, 12, 15), machine='pc-2', platform='boss', late=True)
    _write_report(tmp_path, date(2026, 12, 16), machine='pc-1', platform='liepin', late=True)
    _write_report(tmp_path, date(2026, 12, 18), late=True)
    _write_report(tmp_path, date(2026, 12, 20), late=False)
    _write_report(tmp_path, date(2026, 12, 21), late=True)

    reports, machines, skipped = ledger.load(tmp_path)
    assert skipped == []

    key = 'missing:pc-1:boss'
    iss = _open_issue(key, '2026-12-11T16:30:00Z')
    actions = _plan_for(reports, machines, [iss], date(2026, 12, 20))

    assert [(a['do'], a['key']) for a in actions] == [('close', key)]
    assert actions[0]['note'] == (
        '日报已恢复，或这个平台已没有任务'
        '；缺 2026-12-12、2026-12-13、2026-12-15、2026-12-16、2026-12-17、2026-12-19'
        '；补交 2026-12-18'
        '；缺报 6 天，补交 1 天，最长连续缺报 3 天'
    )


def test_resume_note_deduplicates_same_day_and_counts_any_late(tmp_path):
    _write_machine(tmp_path, 'pc-1', ('boss',))
    _write_report(tmp_path, date(2026, 12, 16), late=True)
    _write_report(tmp_path, date(2026, 12, 17), late=False)
    _write_report(tmp_path, date(2026, 12, 18), late=True)
    _write_report(tmp_path, date(2026, 12, 20), late=False)

    reports, machines, skipped = ledger.load(tmp_path)
    assert skipped == []
    reports.extend([
        _report_payload(date(2026, 12, 16), late=False),
        _report_payload(date(2026, 12, 17), late=True),
        _report_payload(date(2026, 12, 18), late=True),
        _report_payload(date(2026, 12, 20), late=False),
    ])

    key = 'missing:pc-1:boss'
    iss = _open_issue(key, '2026-12-15T01:00:00+08:00')
    actions = _plan_for(reports, machines, [iss], date(2026, 12, 20))

    assert [(a['do'], a['key']) for a in actions] == [('close', key)]
    note = actions[0]['note']
    assert note.startswith('日报已恢复，或这个平台已没有任务；缺 2026-12-15、2026-12-19')
    assert note.endswith('；缺报 2 天，补交 3 天，最长连续缺报 1 天')
    assert '2026-12-17' in note and '2026-12-18' in note
    assert '2026-12-18、2026-12-18' not in note


def test_resume_note_handles_cross_month_cross_year_and_empty_interval(tmp_path):
    year_root = tmp_path / 'cross_year'
    _write_machine(year_root, 'pc-1', ('boss',))
    _write_report(year_root, date(2026, 12, 28), late=False)
    _write_report(year_root, date(2027, 1, 2), late=True)
    _write_report(year_root, date(2027, 1, 3), late=False)
    reports, machines, skipped = ledger.load(year_root)
    assert skipped == []
    iss_year = _open_issue('missing:pc-1:boss', '2026-12-28T23:00:00+08:00')
    actions_year = _plan_for(reports, machines, [iss_year], date(2027, 1, 3))
    assert [(a['do'], a['key']) for a in actions_year] == [('close', 'missing:pc-1:boss')]
    assert actions_year[0]['note'] == (
        '日报已恢复，或这个平台已没有任务'
        '；缺 2026-12-29、2026-12-30、2026-12-31、2027-01-01'
        '；补交 2027-01-02'
        '；缺报 4 天，补交 1 天，最长连续缺报 4 天'
    )

    month_root = tmp_path / 'cross_month'
    _write_machine(month_root, 'pc-1', ('boss',))
    _write_report(month_root, date(2026, 2, 27), late=False)
    _write_report(month_root, date(2026, 3, 2), late=False)
    reports, machines, skipped = ledger.load(month_root)
    assert skipped == []
    iss_month = _open_issue('missing:pc-1:boss', '2026-02-27T10:00:00+08:00')
    actions_month = _plan_for(reports, machines, [iss_month], date(2026, 3, 2))
    assert [(a['do'], a['key']) for a in actions_month] == [('close', 'missing:pc-1:boss')]
    assert actions_month[0]['note'] == (
        '日报已恢复，或这个平台已没有任务'
        '；缺 2026-02-28、2026-03-01'
        '；缺报 2 天，补交 0 天，最长连续缺报 2 天'
    )

    empty_root = tmp_path / 'empty_interval'
    _write_machine(empty_root, 'pc-1', ('boss',))
    _write_report(empty_root, date(2026, 12, 19), late=True)
    _write_report(empty_root, date(2026, 12, 20), late=True)
    _write_report(empty_root, date(2026, 12, 21), late=True)
    reports, machines, skipped = ledger.load(empty_root)
    assert skipped == []

    iss_empty_tz = _open_issue('missing:pc-1:boss', '2026-12-20T16:30:00Z')
    actions_empty_tz = _plan_for(reports, machines, [iss_empty_tz], date(2026, 12, 20))
    assert [(a['do'], a['key']) for a in actions_empty_tz] == [('close', 'missing:pc-1:boss')]
    assert actions_empty_tz[0]['note'] == '日报已恢复，或这个平台已没有任务；缺报 0 天，补交 0 天，最长连续缺报 0 天'

    iss_empty_far = _open_issue('missing:pc-1:boss', '2026-12-25T10:00:00+08:00')
    actions_empty_far = _plan_for(reports, machines, [iss_empty_far], date(2026, 12, 20))
    assert [(a['do'], a['key']) for a in actions_empty_far] == [('close', 'missing:pc-1:boss')]
    assert actions_empty_far[0]['note'] == '日报已恢复，或这个平台已没有任务；缺报 0 天，补交 0 天，最长连续缺报 0 天'

    iss_no_missing = _open_issue('missing:pc-1:boss', '2026-12-19T10:00:00+08:00')
    actions_no_missing = _plan_for(reports, machines, [iss_no_missing], date(2026, 12, 20))
    assert [(a['do'], a['key']) for a in actions_no_missing] == [('close', 'missing:pc-1:boss')]
    assert actions_no_missing[0]['note'] == (
        '日报已恢复，或这个平台已没有任务'
        '；补交 2026-12-19、2026-12-20'
        '；缺报 0 天，补交 2 天，最长连续缺报 0 天'
    )


def test_retired_machine_note_has_no_stats(tmp_path):
    _write_machine(tmp_path, 'pc-1', ('boss',))
    _write_report(tmp_path, date(2026, 12, 11), late=False)

    reports, machines, skipped = ledger.load(tmp_path)
    assert skipped == []

    key = 'missing:pc-1:boss'
    retire_comment = {
        'body': '/retire',
        'author_association': 'OWNER',
        'created_at': '2026-12-15T23:05:00+08:00',
    }
    iss = _open_issue(key, '2026-12-12T23:05:00+08:00', comments=[retire_comment])
    actions = _plan_for(reports, machines, [iss], date(2026, 12, 20))

    assert [(a['do'], a['key']) for a in actions] == [('close', key)]
    assert actions[0]['note'] == '这台机器已标记停用，不再检查漏报；它再交日报时自动恢复检查'


def test_policy_unchanged_and_platform_removed_counts_all_missing(tmp_path):
    removed_root = tmp_path / 'removed'
    _write_machine(removed_root, 'pc-1', ())
    reports, machines, skipped = ledger.load(removed_root)
    assert skipped == []
    iss_removed = _open_issue('missing:pc-1:boss', '2026-12-18T10:00:00+08:00')
    actions_removed = _plan_for(reports, machines, [iss_removed], date(2026, 12, 20))
    assert [(a['do'], a['key']) for a in actions_removed] == [('close', 'missing:pc-1:boss')]
    assert actions_removed[0]['note'] == (
        '日报已恢复，或这个平台已没有任务'
        '；缺 2026-12-18、2026-12-19、2026-12-20'
        '；缺报 3 天，补交 0 天，最长连续缺报 3 天'
    )

    open_root = tmp_path / 'still_open'
    _write_machine(open_root, 'pc-1', ('boss',))
    _write_report(open_root, date(2026, 12, 18), late=False)
    reports, machines, skipped = ledger.load(open_root)
    assert skipped == []
    probs = ledger.problems(reports, machines, date(2026, 12, 20), set())
    iss_open = _open_issue('missing:pc-1:boss', '2026-12-19T23:05:00+08:00')
    iss_open['body'] = ledger.body(probs['missing:pc-1:boss'], 'missing:pc-1:boss')
    assert ledger.plan(probs, [iss_open], reports, machines, date(2026, 12, 20)) == []

    other_root = tmp_path / 'non_missing'
    _write_machine(other_root, 'pc-1', ('boss',))
    _write_report(other_root, date(2026, 12, 20), late=False)
    reports, machines, skipped = ledger.load(other_root)
    assert skipped == []
    iss_other = _open_issue('behaviour:boss:reopen', '2026-12-15T23:05:00+08:00', labels=('cloakup', 'normal'))
    actions_other = _plan_for(reports, machines, [iss_other], date(2026, 12, 20))
    assert [(a['do'], a['key']) for a in actions_other] == [('close', 'behaviour:boss:reopen')]
    assert actions_other[0]['note'] == '最近 90 天没有再出现'
