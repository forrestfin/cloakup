# 12-26：私有仓库里的归并脚本 ops/ledger.py。每次从最近 90 天的日报重新算，重跑、补交、覆盖上传结果都一样。
import importlib.util
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('ops_ledger', ROOT / 'ops' / 'ledger.py')
lg = importlib.util.module_from_spec(spec);spec.loader.exec_module(lg)

DAY = date(2026, 12, 20)
SH = timezone(timedelta(hours=8))
REOPEN = 'behaviour:boss:reopen'


def d(n):return DAY - timedelta(days=n)
def stamp(day, hh=23, mm=5):return datetime(day.year, day.month, day.day, hh, mm, tzinfo=SH).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def rep(n, *keys, machine='pc-1', platform='boss', actions=100, recent=('aaaaaaa',), late=False, priority='normal', state='expected'):
    return {'schema': 1, 'machine': machine, 'platform': platform, 'day': d(n).isoformat(), 'late': late, 'state': state, 'generated_at': datetime(d(n).year, d(n).month, d(n).day, 20, 31, tzinfo=SH).timestamp(),
            'code': {'commit': recent[0], 'recent': list(recent)}, 'metrics': {'page_actions': actions}, 'problems': [{'key': k, 'priority': priority, 'count': 2} for k in keys]}


def machine(name='pc-1', *platforms):
    return {name: {'machine': name, 'install_id': 'x', 'platforms': {p: 'expected' for p in platforms or ('boss',)}, 'updated_at': 0}}


def run(reports, issues=(), machines=None, day=DAY):
    machines = machine() if machines is None else machines;issues = list(issues)
    return lg.plan(lg.problems(reports, machines, day, lg.retired(issues, reports)), issues, reports, machines, day)


def issue(key=REOPEN, reports=None, number=1, state='open', closed=None, comments=(), labels=('cloakup', 'normal'), created=None, machines=None, day=DAY):
    p = lg.problems(reports or [], machines or machine(), day, set()).get(key)
    return {'number': number, 'key': key, 'state': state, 'closed_at': closed, 'created_at': created or stamp(d(14)), 'body': lg.body(p, key) if p else f'<!-- cloakup-problem: {key} -->', 'labels': list(labels), 'comments': list(comments)}


def said(text, who='OWNER', at=None):return {'body': text, 'author_association': who, 'created_at': at or stamp(d(5))}
def brief(actions):return [(a['do'], a['key']) for a in actions]


def test_same_problem_on_two_machines_is_one_entry():
    reports = [rep(1, REOPEN), rep(0, REOPEN), rep(0, REOPEN, machine='pc-2')];machines = {**machine(), **machine('pc-2')}
    p = lg.problems(reports, machines, DAY, set())[REOPEN]
    assert (p['first_day'], p['last_day'], p['days'], p['total'], p['machines']) == (d(1).isoformat(), d(0).isoformat(), 2, 6, ['pc-1', 'pc-2'])
    assert p['last14'][d(0).isoformat()] == 4 and len(p['last14']) == 14 and brief(run(reports, machines=machines)) == [('create', REOPEN)]


def test_rerun_gives_the_same_plan():
    reports = [rep(0, REOPEN)];assert brief(run(reports)) == [('create', REOPEN)] and run(reports, [issue(reports=reports)]) == []
    assert brief(run([rep(1, REOPEN), rep(0, REOPEN)], [issue(reports=reports)])) == [('update', REOPEN)]


def test_late_schedule_still_checks_the_previous_day():
    at = lambda day, hh, mm=0:datetime(day.year, day.month, day.day, hh, mm, tzinfo=SH)
    assert lg.report_day(at(DAY, 23)) == DAY and lg.report_day(at(DAY + timedelta(days=1), 0, 40)) == DAY
    assert lg.report_day(at(DAY, 13)) == d(1)  # 白天手动运行：今天的日报还没到时间
    assert lg.report_day(datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)) == DAY


def test_missing_opens_once_and_closes_with_dates():
    key = 'missing:pc-1:boss';reports = [rep(3), rep(2)]
    first = run(reports);assert brief(first) == [('create', key)] and first[0]['priority'] == 'top'
    p = lg.problems(reports, machine(), DAY, set())[key];assert (p['first_day'], p['days']) == (d(1).isoformat(), 2)
    opened = issue(key, reports, labels=('cloakup', 'top'), created=stamp(d(3)));assert run(reports, [opened]) == []
    done = run([*reports[:1], rep(1, late=True), rep(0)], [opened]);assert brief(done) == [('close', key)]
    assert f'缺 {d(2).isoformat()}' in done[0]['note'] and f'补交 {d(1).isoformat()}' in done[0]['note']


def test_a_new_machine_that_never_reported_is_missing_only_from_its_first_day():
    late = {'pc-9': {**machine('pc-9')['pc-9'], 'updated_at': datetime(2026, 12, 21, 9, tzinfo=SH).timestamp()}}
    assert run([], machines=late) == []
    late['pc-9']['updated_at'] = datetime(2026, 12, 20, 21, tzinfo=SH).timestamp();assert brief(run([], machines=late)) == [('create', 'missing:pc-9:boss')]


def test_retired_machine_is_not_checked_until_it_reports_again():
    key = 'missing:pc-1:boss';reports = [rep(9)];old = issue(key, reports, comments=[said('/retire', at=stamp(d(5)))], labels=('cloakup', 'top'))
    done = run(reports, [old]);assert brief(done) == [('close', key)] and '停用' in done[0]['note']
    old = {**old, 'state': 'closed', 'closed_at': stamp(d(5))};assert run(reports, [old]) == []
    assert brief(run([*reports, rep(2)], [old])) == [('reopen', key)]  # 停用后又交过日报，再断了照样提醒


def test_paused_machine_still_reports_and_is_not_missing_or_idle():
    assert run([rep(0, actions=0, state='admin_paused')]) == []


def test_fixed_needs_the_commit_running_and_three_run_days():
    new = ('bbbbbbb', 'aaaaaaa');fixed = [said('/fixed bbbbbbb1234')]
    base = [rep(5, REOPEN), rep(4), rep(3)]  # 第 4、3 天还在跑旧代码，不算
    early = [*base, rep(2, recent=new), rep(1, recent=new)]
    assert 'close' not in dict(brief(run([*early, rep(0, recent=new, actions=5)], [issue(reports=base, comments=fixed)])))
    done = [a for a in run([*early, rep(0, recent=new)], [issue(reports=base, comments=fixed)]) if a['do'] == 'close'];assert '修复' in done[0]['note'] and '未修复' not in done[0]['note']


def test_a_fix_that_did_not_hold_is_ignored():
    new = ('bbbbbbb', 'aaaaaaa');reports = [rep(6, recent=new), rep(5, recent=new), rep(4, REOPEN, recent=new), *[rep(n, recent=new) for n in (3, 2, 1, 0)]]
    assert lg.verdict(REOPEN, reports, machine(), DAY, 'bbbbbbb')[0] == 'open'
    assert lg.verdict(REOPEN, [rep(4, REOPEN, recent=new), *reports[3:]], machine(), DAY, 'bbbbbbb')[0] == 'close'  # 上线当天还出现过，不算没修好


def test_quiet_seven_run_days_closes_without_a_fix():
    reports = [rep(8, REOPEN), *[rep(n) for n in range(7, 0, -1)]]
    assert lg.verdict(REOPEN, reports[:-1], machine(), DAY, None)[0] == 'open'
    result = lg.verdict(REOPEN, reports, machine(), DAY, None);assert result[0] == 'close' and '未修复，未再出现' in result[1]


def test_every_active_machine_must_pass():
    good = [rep(8, REOPEN), *[rep(n) for n in range(7, 0, -1)]];machines = {**machine(), **machine('pc-2')}
    assert lg.verdict(REOPEN, [*good, rep(3, REOPEN, machine='pc-2'), rep(0, machine='pc-2')], machines, DAY, None)[0] == 'open'
    assert lg.verdict(REOPEN, [*good, rep(9, REOPEN, machine='pc-2')], machines, DAY, None)[0] == 'close'  # pc-2 已经 9 天没交日报，不等它
    assert lg.verdict(REOPEN, [rep(9, REOPEN)], machine(), DAY, None)[0] == 'open'  # 没有一台还在交日报：不能算好了


def test_risk_is_never_closed_automatically():
    key = 'risk:boss:risk_notice';assert lg.verdict(key, [rep(80, key), *[rep(n) for n in range(60)]], machine(), DAY, 'aaaaaaa')[0] == 'open'


def test_recurrence_reopens_the_same_issue():
    reports = [rep(9, REOPEN), rep(0, REOPEN)];closed = issue(reports=reports[:1], state='closed', closed=stamp(d(2)), number=7)
    done = run(reports, [closed]);assert brief(done) == [('reopen', REOPEN)] and done[0]['number'] == 7


def test_issue_closed_by_hand_stays_closed_until_it_happens_again():
    reports = [rep(0, REOPEN)]
    for closed in (stamp(DAY, 15), stamp(DAY + timedelta(days=1), 0, 40)):assert run(reports, [issue(reports=reports, state='closed', closed=closed)]) == []
    assert brief(run(reports, [issue(reports=reports, state='closed', closed=stamp(d(1)))])) == [('reopen', REOPEN)]


def test_long_quiet_problem_is_not_opened():
    assert run([rep(20, REOPEN), *[rep(n) for n in range(19, -1, -1)]]) == []


def test_priority_rise_is_announced_once():
    reports = [rep(0, REOPEN, priority='top')];done = run(reports, [issue(reports=reports)]);assert brief(done) == [('raise', REOPEN)]
    assert run(reports, [issue(reports=reports, labels=('cloakup', 'top'))]) == []


def test_commands_from_strangers_are_ignored():
    reports = [rep(5, REOPEN), *[rep(n) for n in range(4, -1, -1)]]
    assert brief(run(reports, [issue(reports=reports, comments=[said('/fixed aaaaaaa', 'OWNER')])])) == [('close', REOPEN)]
    for c in (said('/fixed aaaaaaa', 'NONE'), said('不要写 /fixed aaaaaaa'), said('/fixed abc')):assert run(reports, [issue(reports=reports, comments=[c])]) == []


def test_broken_or_unknown_schema_file_is_skipped_and_reported(tmp_path):
    folder = tmp_path / 'reports' / 'pc-1';folder.mkdir(parents=True);(tmp_path / 'machines').mkdir()
    save = lambda n, text:(folder / f'{d(n).isoformat()}-boss.json').write_text(text)
    save(0, json.dumps(rep(0)));save(1, '{broken');save(2, json.dumps({**rep(2), 'schema': 9}));save(3, '[]');save(4, json.dumps({**rep(4), 'problems': [{'key': 1}]}));save(5, json.dumps({**rep(5), 'machine': 'pc-2'}))
    (tmp_path / 'machines' / 'pc-1.json').write_text(json.dumps(machine()['pc-1']));(tmp_path / 'machines' / 'pc-2.json').write_text('x')
    reports, machines, skipped = lg.load(tmp_path);assert [r['day'] for r in reports] == [d(0).isoformat()] and list(machines) == ['pc-1'] and len(skipped) == 6
    assert lg.load(tmp_path / 'none') == ([], {}, [])


def test_codes_match_the_report_codes():
    import re
    from cloakup import platform_report as pr
    source = (ROOT / 'cloakup' / 'platform_report.py').read_text()
    assert set(lg.BEHAVIOURS) == set(re.findall(r"flag\('([a-z_]+)', '", source)) and set(lg.SIGNALS) | set(lg.RISKS) == {c for c, _, _ in pr.SIGNALS}
