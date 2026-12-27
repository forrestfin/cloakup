from datetime import date, datetime, timedelta, timezone
import json

from ops import ledger

SH = timezone(timedelta(hours=8))
DAY = date(2026, 12, 20)


def _ts(year: int, month: int, day: int, hour: int = 20) -> float:
    return datetime(year, month, day, hour, 30, tzinfo=SH).timestamp()


def _write_json(path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')


def _report(machine: str, platform: str, day_str: str, problems: list, actions: int = 50) -> dict:
    y, m, d = (int(part) for part in day_str.split('-'))
    return {
        'schema': 1, 'machine': machine, 'platform': platform, 'day': day_str,
        'late': False, 'state': 'expected', 'generated_at': _ts(y, m, d),
        'code': {'commit': 'aaaaaaa', 'recent': ['aaaaaaa']},
        'metrics': {'page_actions': actions}, 'problems': problems,
    }


def test_missing_title_uses_platform_prefix():
    assert ledger.PLATFORMS['boss'] == 'BOSS' and ledger.PLATFORMS['liepin'] == '猎聘'
    assert ledger.title('missing:sim-a:boss') == '[BOSS] 没收到日报：sim-a'
    assert ledger.title('missing:sim-b:liepin') == '[猎聘] 没收到日报：sim-b'
    assert ledger.title('missing:sim-c:mockplat') == '[mockplat] 没收到日报：sim-c'


def test_idle_title_uses_platform_prefix():
    assert ledger.title('idle:sim-a:boss') == '[BOSS] 应该在运行却全天没有操作：sim-a'
    assert ledger.title('idle:sim-b:liepin') == '[猎聘] 应该在运行却全天没有操作：sim-b'
    assert ledger.title('idle:sim-c:mockplat') == '[mockplat] 应该在运行却全天没有操作：sim-c'


def test_other_category_titles_remain_unchanged():
    assert ledger.title('error:worker.py:TimeoutError') == '程序错误 worker.py：TimeoutError'
    assert ledger.title('error:worker.py:42:TimeoutError') == '程序错误 worker.py：42:TimeoutError'
    assert ledger.title('risk:boss:risk_notice') == '[BOSS] 平台风险提示'
    assert ledger.title('risk:liepin:account_incident') == '[猎聘] 账号异常（登录失效或要求验证）'
    assert ledger.title('behaviour:boss:reopen') == '[BOSS] 同一会话反复打开'
    assert ledger.title('signal:liepin:login') == '[猎聘] 登录失效'
    assert ledger.title('signal:mockplat:custom_sig') == '[mockplat] custom_sig'


def test_plan_integration_keeps_body_labels_merge_and_close_rules(tmp_path):
    _write_json(tmp_path / 'machines' / 'sim-a.json', {
        'machine': 'sim-a', 'platforms': {'boss': 'expected', 'mockplat': 'expected'},
        'updated_at': _ts(2026, 12, 19, 10),
    })
    _write_json(tmp_path / 'machines' / 'sim-b.json', {
        'machine': 'sim-b', 'platforms': {'boss': 'expected', 'liepin': 'expected'},
        'updated_at': _ts(2026, 12, 19, 10),
    })
    reopen = [{'key': 'behaviour:boss:reopen', 'priority': 'normal', 'count': 2}]
    _write_json(tmp_path / 'reports' / 'sim-a' / '2026-12-19-boss.json', _report('sim-a', 'boss', '2026-12-19', reopen))
    _write_json(tmp_path / 'reports' / 'sim-b' / '2026-12-20-boss.json', _report('sim-b', 'boss', '2026-12-20', reopen))
    _write_json(tmp_path / 'reports' / 'sim-b' / '2026-12-20-liepin.json', _report('sim-b', 'liepin', '2026-12-20', [
        {'key': 'idle:sim-b:liepin', 'priority': 'normal', 'count': 1},
        {'key': 'error:worker.py:ValueError', 'priority': 'normal', 'count': 1},
    ], actions=0))

    reports, machines, skipped = ledger.load(tmp_path)
    assert skipped == []
    probs = ledger.problems(reports, machines, DAY, set())
    assert probs['behaviour:boss:reopen']['machines'] == ['sim-a', 'sim-b']
    assert probs['behaviour:boss:reopen']['total'] == 4

    by_key = {a['key']: a for a in ledger.plan(probs, [], reports, machines, DAY)}
    miss_boss = by_key['missing:sim-a:boss']
    assert miss_boss['do'] == 'create' and miss_boss['priority'] == 'top' and miss_boss['labels'] is None
    assert miss_boss['title'] == '[BOSS] 没收到日报：sim-a'
    assert miss_boss['body'].splitlines()[0] == '<!-- cloakup-problem: missing:sim-a:boss -->'
    assert f"- 建议：{ledger.ADVICE['missing']}" in miss_boss['body']
    assert by_key['missing:sim-a:mockplat']['title'] == '[mockplat] 没收到日报：sim-a'
    assert by_key['idle:sim-b:liepin']['title'] == '[猎聘] 应该在运行却全天没有操作：sim-b'
    assert f"- 建议：{ledger.ADVICE['idle']}" in by_key['idle:sim-b:liepin']['body']
    assert by_key['error:worker.py:ValueError']['title'] == '程序错误 worker.py：ValueError'
    assert by_key['behaviour:boss:reopen']['title'] == '[BOSS] 同一会话反复打开'

    existing = {
        'number': 7, 'key': 'missing:sim-a:boss', 'state': 'open', 'closed_at': None,
        'created_at': '2026-12-20T14:30:00Z', 'body': miss_boss['body'],
        'labels': ['cloakup', 'top'], 'comments': [],
    }
    _write_json(tmp_path / 'reports' / 'sim-a' / '2026-12-20-boss.json', _report('sim-a', 'boss', '2026-12-20', []))
    reports2, machines2, skipped2 = ledger.load(tmp_path)
    assert skipped2 == []
    probs2 = ledger.problems(reports2, machines2, DAY, set())
    closed = {a['key']: a for a in ledger.plan(probs2, [existing], reports2, machines2, DAY)}['missing:sim-a:boss']
    assert closed['do'] == 'close' and closed['title'] == '[BOSS] 没收到日报：sim-a'
    assert closed['labels'] == ['cloakup', 'top'] and '日报已恢复' in closed['note']
