import copy
import json
from datetime import date, datetime, timedelta, timezone

from ops import ledger

DAY = date(2026, 6, 15)
SH = timezone(timedelta(hours=8))
KEY = 'behaviour:boss:reopen'
FIX_HINT = (
    '修好后评论 `/fixed 提交号`（单独一行），代码上线并连续 3 个运行日没再出现就自动关单。'
    '以上内容由脚本每晚重写，请把说明写在评论里。'
)


def _problem(machines):
    return {
        'priority': 'normal', 'first_day': '2026-06-14', 'last_day': '2026-06-15',
        'days': 2, 'total': 7, 'machines': machines, 'commits': ['abc1234'],
        'last14': {'2026-06-14': 3, '2026-06-15': 4},
    }


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')


def _write_machine(root, name):
    _write_json(
        root / 'machines' / f'{name}.json',
        {'machine': name, 'install_id': 'id-1', 'platforms': {'boss': 'expected'}, 'updated_at': 0},
    )


def _write_report(root, name, day_obj, problems=(), recent=('aaaaaaa',), actions=60):
    ts = datetime(day_obj.year, day_obj.month, day_obj.day, 20, 30, tzinfo=SH).timestamp()
    _write_json(
        root / 'reports' / name / f'{day_obj.isoformat()}-boss.json',
        {
            'schema': 1, 'machine': name, 'platform': 'boss', 'day': day_obj.isoformat(),
            'late': False, 'state': 'expected', 'generated_at': ts,
            'code': {'commit': recent[0], 'recent': list(recent)},
            'metrics': {'page_actions': actions}, 'problems': list(problems),
        },
    )


def test_body_mixed_machines_keeps_order_sections_and_input():
    problem = _problem(['node-a', '', 'Node-A', None, 'node-a', 'node-b'])
    snapshot = copy.deepcopy(problem)

    lines = ledger.body(problem, KEY).splitlines()

    assert problem == snapshot
    count_line, list_line = '- 涉及机器：3 台', '- 机器：node-a、、Node-A、node-a、node-b'
    assert count_line in lines and list_line in lines
    assert lines.index(count_line) + 1 == lines.index(list_line)
    assert lines[0] == f'<!-- cloakup-problem: {KEY} -->'
    assert '**首次** 2026-06-14　**最近** 2026-06-15　**出现** 2 天、共 7 次' in lines
    assert '- 出现时的代码：abc1234' in lines
    assert '| 日期 | 次数 |' in lines and '| 2026-06-14 | 3 |' in lines and '| 2026-06-15 | 4 |' in lines
    assert FIX_HINT in lines and ledger.title(KEY) == '[BOSS] 同一会话反复打开'


def test_body_duplicates_and_case_sensitivity():
    dup = _problem(['box-1', 'box-1'])
    dup_lines = ledger.body(dup, KEY).splitlines()
    assert dup['machines'] == ['box-1', 'box-1']
    assert '- 涉及机器：1 台' in dup_lines and '- 机器：box-1、box-1' in dup_lines
    assert dup_lines.index('- 涉及机器：1 台') + 1 == dup_lines.index('- 机器：box-1、box-1')

    cased = _problem(['box-1', 'BOX-1', 'box-1'])
    cased_lines = ledger.body(cased, KEY).splitlines()
    assert cased['machines'] == ['box-1', 'BOX-1', 'box-1']
    assert '- 涉及机器：2 台' in cased_lines and '- 机器：box-1、BOX-1、box-1' in cased_lines
    assert cased_lines.index('- 涉及机器：2 台') + 1 == cased_lines.index('- 机器：box-1、BOX-1、box-1')


def test_body_empty_and_blank_only_machines():
    for raw, expected_list in (([], '- 机器：'), (['', None, ''], '- 机器：、'), ([None], '- 机器：')):
        problem = _problem(list(raw))
        lines = ledger.body(problem, KEY).splitlines()
        assert problem['machines'] == raw
        assert '- 涉及机器：0 台' in lines and expected_list in lines
        assert lines.index('- 涉及机器：0 台') + 1 == lines.index(expected_list)


def test_ledger_integration_body_and_close_logic(tmp_path):
    for name in ('node-a', 'node-b'):
        _write_machine(tmp_path, name)
    _write_report(tmp_path, 'node-a', DAY, [{'key': KEY, 'priority': 'normal', 'count': 2}])
    _write_report(tmp_path, 'node-b', DAY, [{'key': KEY, 'priority': 'normal', 'count': 3}])

    reports, machines, skipped = ledger.load(tmp_path)
    assert skipped == []
    actions = ledger.plan(ledger.problems(reports, machines, DAY, set()), [], reports, machines, DAY)
    assert [(a['do'], a['key'], a['title']) for a in actions] == [('create', KEY, '[BOSS] 同一会话反复打开')]
    assert '- 涉及机器：2 台\n- 机器：node-a、node-b' in actions[0]['body']
    assert '共 5 次' in actions[0]['body'] and '| 2026-06-15 | 5 |' in actions[0]['body']

    existing = {
        'number': 1, 'key': KEY, 'state': 'open', 'closed_at': None, 'created_at': '2026-06-15T15:00:00Z',
        'body': actions[0]['body'], 'labels': ['cloakup', 'normal'],
        'comments': [{'body': '/fixed bbbbbbb', 'author_association': 'OWNER', 'created_at': '2026-06-16T01:00:00Z'}],
    }
    for offset in (1, 2):
        for name in ('node-a', 'node-b'):
            _write_report(tmp_path, name, DAY + timedelta(days=offset), recent=('bbbbbbb', 'aaaaaaa'))
    reports2, machines2, _ = ledger.load(tmp_path)
    day2 = DAY + timedelta(days=2)
    assert [(a['do'], a['key']) for a in ledger.plan(ledger.problems(reports2, machines2, day2, set()), [existing], reports2, machines2, day2)] == [('update', KEY)]

    day3 = DAY + timedelta(days=3)
    for name in ('node-a', 'node-b'):
        _write_report(tmp_path, name, day3, recent=('bbbbbbb', 'aaaaaaa'))
    reports3, machines3, _ = ledger.load(tmp_path)
    assert [(a['do'], a['key']) for a in ledger.plan(ledger.problems(reports3, machines3, day3, set()), [existing], reports3, machines3, day3)] == [('close', KEY)]
