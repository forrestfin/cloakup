import json
from datetime import date, datetime, timedelta, timezone

from ops import ledger

SH = timezone(timedelta(hours=8))


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')


def _make_report(day_str, problems, *, machine='node-a', platform='boss', actions=40, recent=('aaaa111',)):
    day = date.fromisoformat(day_str)
    ts = datetime(day.year, day.month, day.day, 20, 30, tzinfo=SH).timestamp()
    return {
        'schema': 1, 'machine': machine, 'platform': platform, 'day': day_str, 'late': False, 'state': 'expected',
        'generated_at': ts, 'code': {'commit': recent[0], 'recent': list(recent)},
        'metrics': {'page_actions': actions},
        'problems': [{'key': k, 'priority': 'normal', 'count': 2} for k in problems],
    }


def test_error_title_uses_bracketed_prefix_and_keeps_colons():
    key = 'error:ValueError:pkg/worker.py:run_job'
    got = ledger.title(key)
    assert got == '[程序错误] ValueError：pkg/worker.py:run_job'
    assert not got.startswith('程序错误 ')

    multi = 'error:RuntimeError:core/worker.py:Runner:step:99'
    assert ledger.title(multi) == '[程序错误] RuntimeError：core/worker.py:Runner:step:99'


def test_error_title_edge_cases_preserve_original_split():
    assert ledger.title('error:TimeoutError') == '[程序错误] TimeoutError：'
    assert ledger.title('error::mod.py:fn') == '[程序错误] ：mod.py:fn'
    assert ledger.title('error:KeyError:mod.py:') == '[程序错误] KeyError：mod.py:'
    assert ledger.title('error:') == '[程序错误] ：'


def test_other_issue_titles_remain_unchanged():
    assert ledger.title('missing:node-a:boss') == '没收到日报：node-a BOSS'
    assert ledger.title('missing:node-a:liepin') == '没收到日报：node-a 猎聘'
    assert ledger.title('idle:node-a:boss') == '应该在运行却全天没有操作：node-a BOSS'
    assert ledger.title('risk:boss:risk_notice') == '[BOSS] 平台风险提示'
    assert ledger.title('behaviour:liepin:reopen') == '[猎聘] 同一会话反复打开'
    assert ledger.title('signal:boss:login') == '[BOSS] 登录失效'
    assert ledger.title('signal:other:custom_code') == '[other] custom_code'


def test_error_issue_lifecycle_and_body_unchanged(tmp_path):
    err_key = 'error:ValueError:jobs/sync.py:run_task'
    expected_title = '[程序错误] ValueError：jobs/sync.py:run_task'
    _write_json(tmp_path / 'machines' / 'node-a.json', {'machine': 'node-a', 'platforms': {'boss': 'expected'}, 'updated_at': 0})
    fixture_days = [
        ('2026-12-16', [err_key], ('aaaa111',)),
        ('2026-12-17', [], ('bbbb222', 'aaaa111')),
        ('2026-12-18', [], ('bbbb222', 'aaaa111')),
        ('2026-12-19', [], ('bbbb222', 'aaaa111')),
    ]
    for day_str, probs, recent in fixture_days:
        _write_json(tmp_path / 'reports' / 'node-a' / f'{day_str}-boss.json', _make_report(day_str, probs, recent=recent))

    reports, machines, skipped = ledger.load(tmp_path)
    assert skipped == []

    day0 = date(2026, 12, 16)
    probs0 = ledger.problems(reports, machines, day0, set())
    actions0 = ledger.plan(probs0, [], reports, machines, day0)
    assert len(actions0) == 1
    created = actions0[0]
    assert created['do'] == 'create' and created['key'] == err_key
    assert created['title'] == expected_title
    assert created['body'] == ledger.body(probs0[err_key], err_key)
    assert created['body'].splitlines()[0] == f'<!-- cloakup-problem: {err_key} -->'
    assert '**首次** 2026-12-16　**最近** 2026-12-16　**出现** 1 天、共 2 次' in created['body']
    assert '- 机器：node-a' in created['body'] and '- 出现时的代码：aaaa111' in created['body']
    assert f"- 建议：{ledger.ADVICE['error']}" in created['body']
    assert '[程序错误]' not in created['body']

    opened = {
        'number': 1, 'key': err_key, 'state': 'open', 'closed_at': None,
        'created_at': '2026-12-16T15:00:00Z', 'body': created['body'], 'labels': ['cloakup', 'normal'],
        'comments': [{'body': '/fixed bbbb222', 'author_association': 'OWNER', 'created_at': '2026-12-16T16:00:00Z'}],
    }

    day2 = date(2026, 12, 18)
    probs2 = ledger.problems(reports, machines, day2, ledger.retired([opened], reports))
    assert [a['do'] for a in ledger.plan(probs2, [opened], reports, machines, day2)] == ['update']

    day3 = date(2026, 12, 19)
    probs3 = ledger.problems(reports, machines, day3, ledger.retired([opened], reports))
    actions3 = ledger.plan(probs3, [opened], reports, machines, day3)
    assert len(actions3) == 1 and actions3[0]['do'] == 'close'
    assert actions3[0]['title'] == expected_title
    assert '修复 bbbb222' in actions3[0]['note'] and '3 个以上运行日' in actions3[0]['note']
