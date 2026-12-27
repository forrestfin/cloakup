import json
from datetime import date, datetime, timedelta, timezone

from ops import ledger

SH = timezone(timedelta(hours=8))


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')


def _make_report(day_str, machine_name, platform, problems, page_actions=0, commit='abc1234'):
    d = date.fromisoformat(day_str)
    return {
        'schema': 1,
        'machine': machine_name,
        'platform': platform,
        'day': day_str,
        'late': False,
        'state': 'expected',
        'generated_at': datetime(d.year, d.month, d.day, 20, 30, tzinfo=SH).timestamp(),
        'code': {'commit': commit, 'recent': [commit]},
        'metrics': {'page_actions': page_actions},
        'problems': problems,
    }


def _make_machine(machine_name, platforms, updated_day):
    return {
        'machine': machine_name,
        'install_id': f'inst-{machine_name}',
        'platforms': {p: 'expected' for p in platforms},
        'updated_at': datetime(updated_day.year, updated_day.month, updated_day.day, 10, 0, tzinfo=SH).timestamp(),
    }


def test_missing_and_idle_titles_add_prefixes_and_keep_original_text():
    assert ledger.title('missing:dev-1:boss') == '【漏报】没收到日报：dev-1 BOSS'
    assert ledger.title('missing:dev-2:liepin') == '【漏报】没收到日报：dev-2 猎聘'
    assert ledger.title('missing:dev-3:custom') == '【漏报】没收到日报：dev-3 custom'

    assert ledger.title('idle:dev-1:boss') == '【无活动】应该在运行却全天没有操作：dev-1 BOSS'
    assert ledger.title('idle:dev-2:liepin') == '【无活动】应该在运行却全天没有操作：dev-2 猎聘'
    assert ledger.title('idle:dev-3:custom') == '【无活动】应该在运行却全天没有操作：dev-3 custom'


def test_other_problem_titles_remain_verbatim():
    cases = [
        ('error:boss:KeyError', '程序错误 boss：KeyError'),
        ('error:liepin:ValueError:detail', '程序错误 liepin：ValueError:detail'),
        ('risk:boss:risk_notice', '[BOSS] 平台风险提示'),
        ('risk:liepin:account_incident', '[猎聘] 账号异常（登录失效或要求验证）'),
        ('behaviour:boss:reopen', '[BOSS] 同一会话反复打开'),
        ('behaviour:liepin:no_rest', '[猎聘] 长时间运行没有休息'),
        ('signal:boss:login', '[BOSS] 登录失效'),
        ('signal:liepin:unknown_code', '[猎聘] unknown_code'),
        ('signal:other:login', '[other] 登录失效'),
    ]
    for key, expected in cases:
        actual = ledger.title(key)
        assert actual == expected
        assert not actual.startswith('【漏报】')
        assert not actual.startswith('【无活动】')


def test_plan_uses_prefixed_titles_and_keeps_key_body_and_policy(tmp_path):
    day = date(2026, 11, 10)
    day_str = day.isoformat()

    _write_json(tmp_path / 'machines' / 'box-a.json', _make_machine('box-a', ('boss',), date(2026, 11, 9)))
    _write_json(tmp_path / 'machines' / 'box-b.json', _make_machine('box-b', ('liepin',), day))
    _write_json(
        tmp_path / 'reports' / 'box-a' / f'{day_str}-boss.json',
        _make_report(
            day_str,
            'box-a',
            'boss',
            [
                {'key': 'idle:box-a:boss', 'priority': 'normal', 'count': 1},
                {'key': 'behaviour:boss:reopen', 'priority': 'normal', 'count': 2},
                {'key': 'error:boss:KeyError', 'priority': 'normal', 'count': 1},
            ],
            page_actions=0,
        ),
    )

    reports, machines, skipped = ledger.load(tmp_path)
    assert skipped == []

    probs = ledger.problems(reports, machines, day, set())
    actions = ledger.plan(probs, [], reports, machines, day)
    by_key = {a['key']: a for a in actions}

    assert set(by_key) == {
        'missing:box-b:liepin',
        'idle:box-a:boss',
        'behaviour:boss:reopen',
        'error:boss:KeyError',
    }

    assert by_key['missing:box-b:liepin']['do'] == 'create'
    assert by_key['missing:box-b:liepin']['priority'] == 'top'
    assert by_key['missing:box-b:liepin']['title'] == '【漏报】没收到日报：box-b 猎聘'
    assert by_key['missing:box-b:liepin']['body'].startswith('<!-- cloakup-problem: missing:box-b:liepin -->\n')
    assert ledger.ADVICE['missing'] in by_key['missing:box-b:liepin']['body']
    assert '【漏报】' not in by_key['missing:box-b:liepin']['body']

    assert by_key['idle:box-a:boss']['do'] == 'create'
    assert by_key['idle:box-a:boss']['priority'] == 'normal'
    assert by_key['idle:box-a:boss']['title'] == '【无活动】应该在运行却全天没有操作：box-a BOSS'
    assert by_key['idle:box-a:boss']['body'].startswith('<!-- cloakup-problem: idle:box-a:boss -->\n')
    assert ledger.ADVICE['idle'] in by_key['idle:box-a:boss']['body']
    assert '【无活动】' not in by_key['idle:box-a:boss']['body']

    assert by_key['behaviour:boss:reopen']['title'] == '[BOSS] 同一会话反复打开'
    assert by_key['error:boss:KeyError']['title'] == '程序错误 boss：KeyError'

    existing = [
        {
            'number': idx,
            'key': key,
            'state': 'open',
            'created_at': '2026-11-09T12:00:00Z',
            'closed_at': None,
            'body': ledger.body(probs[key], key),
            'labels': ['cloakup', probs[key]['priority']],
            'comments': [],
        }
        for idx, key in enumerate(sorted(probs), start=1)
    ]
    assert ledger.plan(probs, existing, reports, machines, day) == []


def test_same_machine_distinguishes_missing_and_idle_in_plan(tmp_path):
    day = date(2026, 11, 10)
    day_str = day.isoformat()

    _write_json(tmp_path / 'machines' / 'node-9.json', _make_machine('node-9', ('boss', 'liepin'), day))
    _write_json(
        tmp_path / 'reports' / 'node-9' / f'{day_str}-boss.json',
        _make_report(
            day_str,
            'node-9',
            'boss',
            [{'key': 'idle:node-9:boss', 'priority': 'normal', 'count': 1}],
            page_actions=0,
            commit='def5678',
        ),
    )

    reports, machines, skipped = ledger.load(tmp_path)
    assert skipped == []

    probs = ledger.problems(reports, machines, day, set())
    actions = ledger.plan(probs, [], reports, machines, day)
    by_key = {a['key']: a for a in actions}

    missing_action = by_key['missing:node-9:liepin']
    idle_action = by_key['idle:node-9:boss']

    assert missing_action['title'] == '【漏报】没收到日报：node-9 猎聘'
    assert idle_action['title'] == '【无活动】应该在运行却全天没有操作：node-9 BOSS'
    assert missing_action['priority'] == 'top'
    assert idle_action['priority'] == 'normal'
