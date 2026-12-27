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
    for closed in (stamp(DAY, 23, 30), stamp(DAY + timedelta(days=1), 0, 40), stamp(DAY + timedelta(days=1), 9)):assert run(reports, [issue(reports=reports, state='closed', closed=closed)]) == []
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


# ---- 写 issue 与定时流程 ----
class FakeGitHub:
    """按 GitHub 接口的形状回答：分页、issue 列表里混着 PR。"""
    def __init__(self, items=(), comments=None):self.items = list(items);self.comments = comments or {};self.calls = [];self.broken = set()
    def __call__(self, method, path, data=None):
        from urllib.parse import parse_qs, urlsplit
        url = urlsplit(path);q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if method == 'GET':
            rows = self.comments.get(int(url.path.split('/')[-2]), []) if url.path.endswith('/comments') else self.items
            n, size = int(q['page']), int(q['per_page']);return rows[(n - 1) * size:n * size]
        self.calls.append((method, url.path, data))
        if any(b in json.dumps(data, ensure_ascii=False) + url.path for b in self.broken):raise lg.ApiError('GitHub 返回 500')
        return {'number': 900}


def raw(number, key, text=None, state='open', labels=('cloakup', 'normal'), comments=0, **over):
    return {'number': number, 'body': text or f'<!-- cloakup-problem: {key} -->\nx', 'state': state, 'closed_at': None, 'created_at': stamp(d(5)), 'labels': [{'name': n} for n in labels], 'comments': comments, **over}


def test_apply_reads_every_page():
    text = lg.body(lg.problems([rep(0, REOPEN)], machine(), DAY, set())[REOPEN], REOPEN)
    hub = FakeGitHub([*[raw(n, None, '普通 issue') for n in range(1, 140)], raw(140, REOPEN, text, pull_request={}), raw(141, REOPEN, text, comments=1)], {141: [{'body': 'x', 'author_association': 'NONE', 'created_at': stamp(d(1))}] * 101})
    issues = lg.read_issues(hub);assert [(i['number'], i['key'], len(i['comments'])) for i in issues] == [(141, REOPEN, 101)]
    assert run([rep(0, REOPEN)], issues) == []


def test_marker_counts_only_on_the_first_line():
    assert lg.read_issues(FakeGitHub([raw(1, None, f'引用\n<!-- cloakup-problem: {REOPEN} -->')])) == []


def test_unchanged_body_is_not_written():
    reports = [rep(0, REOPEN)];hub = FakeGitHub();assert lg.apply(run(reports, [issue(reports=reports)]), hub, 'owner') == [] and hub.calls == []
    lg.apply(run([rep(1, REOPEN), rep(0, REOPEN)], [issue(reports=reports)]), hub, 'owner');assert [(m, p) for m, p, _ in hub.calls] == [('PATCH', '/issues/1')]  # 只改正文，不评论


def test_top_is_assigned_to_the_owner():
    hub = FakeGitHub();lg.apply(run([rep(0, REOPEN, 'risk:boss:risk_notice', priority='top')]), hub, 'owner')
    assert all(data['assignees'] == ['owner'] and data['labels'] == ['cloakup', 'top'] for _, _, data in hub.calls) and len(hub.calls) == 2
    hub = FakeGitHub();lg.apply(run([rep(0, REOPEN)]), hub, 'owner');assert 'assignees' not in hub.calls[0][2] and hub.calls[0][2]['labels'] == ['cloakup', 'normal']


def test_close_reopen_and_raise_change_the_state_then_comment():
    reports = [rep(9, REOPEN), rep(0, REOPEN)];hub = FakeGitHub();lg.apply(run(reports, [issue(reports=reports[:1], state='closed', closed=stamp(d(2)))]), hub, 'owner')
    assert hub.calls[0][2]['state'] == 'open' and hub.calls[1][1] == '/issues/1/comments'
    quiet = [rep(8, REOPEN), *[rep(n) for n in range(7, 0, -1)]];hub = FakeGitHub();lg.apply(run(quiet, [issue(reports=quiet)]), hub, 'owner')
    assert (hub.calls[0][2]['state'], hub.calls[0][2]['state_reason']) == ('closed', 'completed') and '未修复，未再出现' in hub.calls[1][2]['body']
    top = [rep(0, REOPEN, priority='top')];hub = FakeGitHub();lg.apply(run(top, [issue(reports=top, labels=('cloakup', 'normal', '我加的'))]), hub, 'owner')
    assert sorted(hub.calls[0][2]['labels']) == ['cloakup', 'top', '我加的'] and hub.calls[0][2]['assignees'] == ['owner']


def test_one_failed_action_does_not_stop_the_rest(tmp_path, monkeypatch, capsys):
    folder = tmp_path / 'reports' / 'pc-1';folder.mkdir(parents=True);(tmp_path / 'machines').mkdir();(tmp_path / 'machines' / 'pc-1.json').write_text(json.dumps(machine()['pc-1']))
    (folder / f'{DAY}-boss.json').write_text(json.dumps(rep(0, REOPEN, 'signal:boss:login')));(folder / f'{d(1)}-boss.json').write_text('{')
    for k, v in {'GITHUB_TOKEN': 'tok-secret', 'GITHUB_REPOSITORY': 'o/r', 'GITHUB_REPOSITORY_OWNER': 'o'}.items():monkeypatch.setenv(k, v)
    now = datetime(2026, 12, 20, 23, tzinfo=SH);hub = FakeGitHub();hub.broken = {REOPEN}
    assert lg.main(['--dry-run'], root=tmp_path, api=hub, now=now) == 0 and hub.calls == []
    assert lg.main([], root=tmp_path, api=hub, now=now) == 1 and len(hub.calls) == 2
    out = capsys.readouterr().out;assert f'{d(1)}-boss.json' in out and 'tok-secret' not in out
    assert lg.main([], root=tmp_path, api=FakeGitHub(), now=now) == 0


def test_workflow_has_minimal_permissions():
    text = (ROOT / 'ops' / 'workflow.yml').read_text()
    assert "cron: '0 15 * * *'" in text and 'workflow_dispatch:' in text and 'group: cloakup-ledger' in text and 'cancel-in-progress: false' in text
    block = text.split('permissions:\n')[1].split('\n\n')[0];assert sorted(x.strip() for x in block.splitlines()) == ['contents: read', 'issues: write']
    assert text.count('permissions:') == 1 and 'secrets.' not in text and 'persist-credentials: false' in text


def test_recurrence_after_a_daytime_close_is_not_lost():
    # 审阅发现：周二 11 点关掉风险单，周二 14 点又来一次；按日期比会一直不重开。
    key = 'risk:boss:risk_notice';reports = [rep(1, key), rep(0, key)]
    assert brief(run(reports, [issue(key, reports[:1], state='closed', closed=stamp(DAY, 11))])) == [('reopen', key)]


def test_an_owner_that_cannot_be_assigned_does_not_block_the_issue():
    # 仓库属于组织时，指派给组织会被 GitHub 拒绝（422）；单子照样要开出来。
    sent = []
    def hub(method, path, data=None):
        sent.append(data)
        if 'assignees' in data:raise lg.ApiError('GitHub 返回 422', 422)
        return {}
    assert lg.apply(run([rep(0, 'risk:boss:risk_notice', priority='top')]), hub, 'some-org') == [] and len(sent) == 2 and sent[1]['labels'] == ['cloakup', 'top']


def test_days_with_unknown_code_do_not_verify_a_fix():
    unknown = [{**rep(n), 'code': {'commit': None, 'recent': []}} for n in (3, 2, 1, 0)]
    assert lg.verdict(REOPEN, [rep(4, REOPEN), *unknown], machine(), DAY, 'aaaaaaa')[0] == 'open'


def test_scoped_controls_do_not_hide_other_platform(tmp_path, monkeypatch):
    for folder in ['machines', 'exemptions/pc', 'status/pc']:
        (tmp_path / folder).mkdir(parents=True)
    stamp = datetime.combine(DAY, datetime.min.time(), SH).timestamp()
    (tmp_path / 'machines/pc.json').write_text(json.dumps(dict(machine='pc', platforms={'boss':'expected','liepin':'expected'}, updated_at=stamp)))

    def keys():
        reports, machines, skipped = lg.load(tmp_path)
        assert not skipped
        return set(lg.problems(reports, machines, DAY, set()))

    assert keys() == {'missing:pc:boss', 'missing:pc:liepin'}
    monkeypatch.setenv('REPORT_EXEMPTIONS', json.dumps([f'pc:boss:{DAY}']))
    assert keys() == {'missing:pc:liepin'}
    (tmp_path / f'status/pc/{DAY}-boss.json').write_text('{"blocked":true}')
    assert keys() == {'blocked:pc:boss', 'missing:pc:liepin'}


def test_blocked_control_is_manual_and_reopens():
    key = 'blocked:pc-1:boss'
    m = machine()
    m['pc-1']['_blocked'] = {(DAY.isoformat(), 'boss')}
    # Older missing days remain actionable, even though today is blocked.
    assert set(brief(run([], machines=m))) == {('create', key), ('create', 'missing:pc-1:boss')}
    m['pc-1']['updated_at'] = datetime.combine(DAY, datetime.min.time(), SH).timestamp()
    assert brief(run([], machines=m)) == [('create', key)]
    closed = issue(key, state='closed', closed=DAY)
    assert brief(run([], [closed], m)) == [('reopen', key)]
    assert run([rep(0)], [issue(key)], machine()) == []


def test_controls_do_not_trust_machine_metadata(tmp_path, monkeypatch):
    (tmp_path/'machines').mkdir()
    (tmp_path/'machines/pc.json').write_text(json.dumps(dict(machine='pc', platforms={'boss':'expected'},
        updated_at=datetime.combine(DAY, datetime.min.time(), SH).timestamp(),
        _approved=['bad'], _blocked=['bad'], _control_invalid=False)))
    monkeypatch.delenv('REPORT_EXEMPTIONS', raising=False)
    assert brief(run([], machines=lg.load(tmp_path)[1])) == [('create','missing:pc:boss')]
    (tmp_path/'status/pc').mkdir(parents=True)
    (tmp_path/f'status/pc/{DAY}-boss.json').write_text('{"blocked":1}')
    monkeypatch.setenv('REPORT_EXEMPTIONS', json.dumps([f'pc:boss:{DAY}']))
    _, m, skipped = lg.load(tmp_path)
    assert skipped == ['invalid status marker']
    assert brief(run([], machines=m)) == [('create','missing:pc:boss')]
    monkeypatch.setenv('REPORT_EXEMPTIONS', json.dumps(['pc:boss:2026-02-30']))
    with pytest.raises(ValueError):
        lg.load(tmp_path)


@pytest.mark.parametrize('blocked', [False, True])
def test_closed_missing_issue_accounts_for_controls(blocked):
    key = 'missing:pc-1:boss'
    m = machine()
    m['pc-1']['updated_at'] = datetime.combine(DAY, datetime.min.time(), SH).timestamp()
    m['pc-1']['_approved'] = {(DAY.isoformat(), 'boss')}
    if blocked:
        m['pc-1']['_blocked'] = {(DAY.isoformat(), 'boss')}
    actions = run([], [issue(key, created=stamp(DAY))], m)
    close = next(a for a in actions if a['do'] == 'close')
    assert ('隐私拦截' if blocked else '已批准免报') in close['note']
    assert '已恢复' not in close['note']
    assert '缺报 0 天，补交 0 天，最长连续缺报 0 天' in close['note']


def test_exemption_breaks_missing_streak():
    key = 'missing:pc-1:boss'
    note = lg._resumed(issue(key, created=stamp(d(3))), key, [rep(0)], DAY,
                       {'_approved': {(d(2).isoformat(), 'boss')}})
    assert '缺报 2 天，补交 0 天，最长连续缺报 1 天' in note
