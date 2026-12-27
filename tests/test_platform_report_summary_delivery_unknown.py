from datetime import date, datetime
import json

from cloakup import platform_report
from cloakup import sourcing


def _write_and_load(tmp_path, filename, payload):
    path = tmp_path / filename
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    return json.loads(path.read_text(encoding='utf-8'))


def _make_report(totals, *, label, day='2026-12-07', flags=None, errors=None, pauses=None):
    level = next(iter(platform_report.LEVEL_TEXT))
    return {
        'label': label,
        'day': day,
        'behaviour': {'level': level, 'flags': [] if flags is None else flags},
        'errors': [] if errors is None else errors,
        'pauses': [] if pauses is None else pauses,
        'funnel': {'totals': totals},
    }


def test_summary_text_appends_delivery_unknown_after_resumes(tmp_path):
    raw = _make_report(
        {
            'first_contacts': 12,
            'messages_sent': 8,
            'resumes_archived': 3,
            'delivery_unknown': 4,
        },
        label=platform_report.LABELS['boss'],
        flags=[{'name': '操作节奏均匀', 'value': '中位 5 秒'}],
        errors=[{'count': 2}, {'count': 3}],
        pauses=[{'minutes': 4}],
    )
    report = _write_and_load(tmp_path, 'boss_report.json', raw)
    level_text = platform_report.LEVEL_TEXT[report['behaviour']['level']]

    expected = (
        f'BOSS 平台日报 2026-12-07\n'
        f'机器人特征风险：{level_text}；提示：操作节奏均匀（中位 5 秒）\n'
        f'程序错误 5 次，暂停 1 次\n'
        f'首聊 12，回复 8，收到简历 3，回执不明 4\n'
        f'完整报告见附件。'
    )
    assert platform_report.summary_text(report) == expected


def test_summary_text_defaults_delivery_unknown_to_zero_for_legacy_data(tmp_path):
    legacy_raw = _make_report(
        {
            'first_contacts': 6,
            'messages_sent': 2,
            'resumes_archived': 1,
        },
        label=platform_report.LABELS['liepin'],
    )
    legacy_report = _write_and_load(tmp_path, 'legacy_liepin.json', legacy_raw)
    level_text = platform_report.LEVEL_TEXT[legacy_report['behaviour']['level']]

    expected = (
        f'猎聘 平台日报 2026-12-07\n'
        f'机器人特征风险：{level_text}；提示：无\n'
        f'程序错误 0 次，暂停 0 次\n'
        f'首聊 6，回复 2，收到简历 1，回执不明 0\n'
        f'完整报告见附件。'
    )
    assert platform_report.summary_text(legacy_report) == expected

    empty_totals_report = _write_and_load(
        tmp_path,
        'empty_totals.json',
        _make_report({}, label=platform_report.LABELS['boss']),
    )
    assert platform_report.summary_text(empty_totals_report).endswith(
        '首聊 0，回复 0，收到简历 0，回执不明 0\n完整报告见附件。'
    )


def test_summary_text_boundary_values_and_other_lines_unchanged(tmp_path):
    flags = [{'name': f'风险项{i}', 'value': f'{i}次'} for i in range(1, 6)]
    zero_report = _write_and_load(
        tmp_path,
        'zero_unknown.json',
        _make_report(
            {
                'first_contacts': 0,
                'messages_sent': 0,
                'resumes_archived': 0,
                'delivery_unknown': 0,
            },
            label=platform_report.LABELS['boss'],
            flags=flags,
        ),
    )
    zero_text = platform_report.summary_text(zero_report)
    assert '提示：风险项1（1次）；风险项2（2次）；风险项3（3次）；风险项4（4次）' in zero_text
    assert '风险项5' not in zero_text
    assert zero_text.endswith('首聊 0，回复 0，收到简历 0，回执不明 0\n完整报告见附件。')

    large_count = 10 ** 4
    large_report = _write_and_load(
        tmp_path,
        'large_unknown.json',
        _make_report(
            {
                'first_contacts': 9,
                'messages_sent': 7,
                'resumes_archived': 2,
                'delivery_unknown': large_count,
            },
            label=platform_report.LABELS['liepin'],
        ),
    )
    large_text = platform_report.summary_text(large_report)
    assert large_text.endswith(
        f'首聊 9，回复 7，收到简历 2，回执不明 {large_count}\n完整报告见附件。'
    )


def test_built_report_summary_and_markdown_attachment_unchanged(tmp_path):
    store = sourcing.CaseStore(tmp_path)
    day = date(2026, 12, 7)
    now = datetime(2026, 12, 7, 21, 0, 0, tzinfo=platform_report._tz()).timestamp()
    report = platform_report.build(store.db, store.list(), tmp_path, day, 'boss', now=now)

    initial_summary = platform_report.summary_text(report)
    assert initial_summary.endswith('首聊 0，回复 0，收到简历 0，回执不明 0\n完整报告见附件。')

    report['funnel']['totals']['resumes_archived'] = 2
    report['funnel']['totals']['delivery_unknown'] = 5

    updated_summary = platform_report.summary_text(report)
    assert updated_summary.endswith('首聊 0，回复 0，收到简历 2，回执不明 5\n完整报告见附件。')

    markdown = platform_report.render_markdown(report)
    overview_line = markdown.splitlines()[2]
    assert overview_line.endswith('收到简历 2')
    assert '收到简历 2，回执不明 5' not in markdown
    assert '回执不明 5' in markdown
