import json
from datetime import date, datetime, timedelta, timezone

from ops import ledger

DAY = date(2026, 8, 15)
SH = timezone(timedelta(hours=8))
RETIRED_NOTE = '这台机器已标记停用，不再检查漏报；它再交日报时自动恢复检查'


def _rep(day_str, *, machine='box-a', platform='boss', late=False):
    d = date.fromisoformat(day_str)
    ts = datetime(d.year, d.month, d.day, 20, 30, tzinfo=SH).timestamp()
    return {
        'schema': 1, 'machine': machine, 'platform': platform, 'day': day_str, 'late': late,
        'generated_at': ts, 'code': {'commit': 'abc1234', 'recent': ['abc1234']},
        'metrics': {'page_actions': 60}, 'problems': [],
    }


def _issue(key, *, created_at, number=1, comments=(), body=None):
    return {
        'number': number, 'key': key, 'state': 'open', 'closed_at': None, 'created_at': created_at,
        'body': body or f'<!-- cloakup-problem: {key} -->', 'labels': ['cloakup', 'top'],
        'comments': list(comments),
    }


def _comment(text, *, who='OWNER', at='2026-08-14T10:00:00Z'):
    return {'body': text, 'author_association': who, 'created_at': at}


def test_resumed_mixed_timezone_range_and_single_side():
    key = 'missing:box-a:boss'
    issue = _issue(key, created_at='2026-08-10T16:30:00Z')
    reports = [
        _rep('2026-08-10', late=True),
        _rep('2026-08-11'),
        _rep('2026-08-14', late=True),
        _rep('2026-08-15'),
        _rep('2026-08-16', late=True),
    ]
    assert ledger._resumed(issue, key, reports, DAY) == (
        '日报已恢复，或这个平台已没有任务；缺 2026-08-12、2026-08-13；补交 2026-08-14；合计缺报 2 天，补交 1 天'
    )
    only_lost = _issue(key, created_at='2026-08-13T01:00:00Z')
    assert ledger._resumed(only_lost, key, [_rep('2026-08-13'), _rep('2026-08-15')], DAY) == (
        '日报已恢复，或这个平台已没有任务；缺 2026-08-14；合计缺报 1 天，补交 0 天'
    )
    only_late = _issue(key, created_at='2026-08-14T01:00:00Z')
    assert ledger._resumed(only_late, key, [_rep('2026-08-14', late=True), _rep('2026-08-15')], DAY) == (
        '日报已恢复，或这个平台已没有任务；补交 2026-08-14；合计缺报 0 天，补交 1 天'
    )


def test_resumed_zero_missing_and_zero_late():
    key = 'missing:box-a:boss'
    issue = _issue(key, created_at='2026-08-13T15:00:00Z')
    reports = [_rep('2026-08-13'), _rep('2026-08-14'), _rep('2026-08-15')]
    assert ledger._resumed(issue, key, reports, DAY) == (
        '日报已恢复，或这个平台已没有任务；合计缺报 0 天，补交 0 天'
    )


def test_resumed_filters_other_machines_and_platforms():
    key = 'missing:box-a:boss'
    issue = _issue(key, created_at='2026-08-12T02:00:00Z')
    reports = [
        _rep('2026-08-12'), _rep('2026-08-14', late=True), _rep('2026-08-15'),
        _rep('2026-08-12', machine='box-b', late=True), _rep('2026-08-13', machine='box-b'),
        _rep('2026-08-13', platform='liepin', late=True), _rep('2026-08-15', platform='liepin', late=True),
    ]
    assert ledger._resumed(issue, key, reports, DAY) == (
        '日报已恢复，或这个平台已没有任务；缺 2026-08-13；补交 2026-08-14；合计缺报 1 天，补交 1 天'
    )


def test_resumed_retired_branch_unchanged():
    key = 'missing:box-a:boss'
    issue = _issue(key, created_at='2026-08-12T02:00:00Z', comments=[_comment('/retire')])
    assert ledger._resumed(issue, key, [_rep('2026-08-15', machine='box-b')], DAY) == RETIRED_NOTE
    resumed = ledger._resumed(issue, key, [_rep('2026-08-12'), _rep('2026-08-15')], DAY)
    assert resumed == '日报已恢复，或这个平台已没有任务；缺 2026-08-13、2026-08-14；合计缺报 2 天，补交 0 天'


def test_plan_integration_from_tmp_path(tmp_path):
    def write_json(rel, data):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data), encoding='utf-8')

    for name, plats in [
        ('box-a', {'boss': 'expected', 'liepin': 'expected'}),
        ('box-b', {'boss': 'expected'}),
        ('box-c', {'boss': 'expected'}),
    ]:
        write_json(f'machines/{name}.json', {'machine': name, 'platforms': plats, 'updated_at': 0})

    for r in [
        _rep('2026-08-12'), _rep('2026-08-14', late=True), _rep('2026-08-15'),
        _rep('2026-08-13', platform='liepin', late=True), _rep('2026-08-15', platform='liepin'),
        _rep('2026-08-13', machine='box-b'), _rep('2026-08-13', machine='box-c'),
    ]:
        write_json(f"reports/{r['machine']}/{r['day']}-{r['platform']}.json", r)

    reports, machines, skipped = ledger.load(tmp_path)
    assert skipped == []
    issues = [
        _issue('missing:box-a:boss', created_at='2026-08-11T16:10:00Z', number=1),
        _issue('missing:box-b:boss', created_at='2026-08-12T02:00:00Z', number=2, comments=[_comment('/retire')]),
    ]
    probs = ledger.problems(reports, machines, DAY, ledger.retired(issues, reports))
    actions = {a['key']: a for a in ledger.plan(probs, issues, reports, machines, DAY)}

    assert set(actions) == {'missing:box-a:boss', 'missing:box-b:boss', 'missing:box-c:boss'}
    a_act, b_act, c_act = actions['missing:box-a:boss'], actions['missing:box-b:boss'], actions['missing:box-c:boss']
    assert a_act['do'] == 'close' and a_act['title'] == '没收到日报：box-a BOSS' and a_act['body'] is None
    assert a_act['note'] == '日报已恢复，或这个平台已没有任务；缺 2026-08-13；补交 2026-08-14；合计缺报 1 天，补交 1 天'
    assert b_act['do'] == 'close' and b_act['title'] == '没收到日报：box-b BOSS' and b_act['note'] == RETIRED_NOTE
    assert c_act['do'] == 'create' and c_act['title'] == '没收到日报：box-c BOSS' and '合计缺报' not in c_act['body']
    open_c = _issue('missing:box-c:boss', created_at='2026-08-14T02:00:00Z', number=3, body=c_act['body'])
    assert 'missing:box-c:boss' not in {a['key'] for a in ledger.plan(probs, [*issues, open_c], reports, machines, DAY)}
