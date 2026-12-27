from datetime import date, datetime
from zoneinfo import ZoneInfo

from cloakup import daily_report, sourcing, storage

TZ = ZoneInfo('Asia/Shanghai')
DAY = date(2026, 11, 20)


def at(clock, day=DAY):
    hour, minute = map(int, clock.split(':'))
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ).timestamp()


def make_event(clock, message, kind='step', offset_seconds=0):
    return {'at': at(clock) + offset_seconds, 'kind': kind, 'message': message}


def test_idle_gaps_sorts_out_of_order_events_and_keeps_input_unchanged():
    events = [
        make_event('09:40', '常规巡检完成'),
        make_event('09:20', '心跳甲'),
        make_event('10:40', '发布版本已变化，任务暂停发送'),
        make_event('09:20', '心跳乙'),
        make_event('10:20', '本小时首聊已达上限'),
    ]
    spans = [(at('09:00'), at('11:00'))]
    pauses = []

    events_snapshot = [dict(item) for item in events]
    spans_snapshot = list(spans)
    pauses_snapshot = list(pauses)

    gaps = daily_report._idle_gaps(events, spans, pauses, now=at('11:00'))

    assert gaps == [
        {
            'from': at('09:40'),
            'to': at('10:20'),
            'minutes': 40,
            'after': '常规巡检完成',
        }
    ]
    assert events == events_snapshot
    assert spans == spans_snapshot
    assert pauses == pauses_snapshot


def test_idle_gaps_caps_at_now_ignores_future_events_and_unstarted_spans():
    spans = [
        (at('09:00'), at('12:00')),
        (at('10:00'), at('11:00')),
        (at('13:30'), at('18:00')),
    ]
    events = [
        make_event('09:10', '常规记录一'),
        make_event('09:20', '常规记录二'),
        make_event('11:30', '晚于统计时刻的记录'),
        make_event('14:00', '尚未开始时段的记录'),
    ]

    gaps = daily_report._idle_gaps(events, spans, [], now=at('10:00'))

    assert gaps == [
        {
            'from': at('09:20'),
            'to': at('10:00'),
            'minutes': 40,
            'after': '常规记录二',
        }
    ]

    finished_gaps = daily_report._idle_gaps(
        [
            make_event('11:20', '午休前记录'),
            make_event('12:40', '时段结束后的记录'),
        ],
        [(at('11:00'), at('12:00'))],
        [],
        now=at('13:00'),
    )
    assert finished_gaps == [
        {
            'from': at('11:20'),
            'to': at('12:00'),
            'minutes': 40,
            'after': '午休前记录',
        }
    ]


def test_idle_gaps_context_uses_latest_event_at_or_before_gap_start():
    before_span_gaps = daily_report._idle_gaps(
        [
            make_event('08:45', '发布版本已变化，任务暂停发送'),
            make_event('08:10', '更早补写记录'),
        ],
        [(at('09:00'), at('10:00'))],
        [],
        now=at('10:00'),
    )
    assert before_span_gaps == [
        {
            'from': at('09:00'),
            'to': at('10:00'),
            'minutes': 60,
            'after': '发布版本与任务绑定不一致',
        }
    ]

    at_start_gaps = daily_report._idle_gaps(
        [
            make_event('09:20', '本小时首聊已达上限'),
            make_event('09:05', '较早心跳'),
        ],
        [(at('09:00'), at('10:00'))],
        [],
        now=at('10:00'),
    )
    assert at_start_gaps == [
        {
            'from': at('09:20'),
            'to': at('10:00'),
            'minutes': 40,
            'after': '首聊每小时上限',
        }
    ]

    no_prior_gaps = daily_report._idle_gaps(
        [make_event('09:40', '稍后记录')],
        [(at('09:00'), at('10:00'))],
        [],
        now=at('10:00'),
    )
    assert no_prior_gaps == [
        {
            'from': at('09:00'),
            'to': at('09:40'),
            'minutes': 40,
            'after': '时段开始',
        }
    ]


def test_idle_gaps_preserves_threshold_dedup_and_pause_coverage():
    threshold_gaps = daily_report._idle_gaps(
        [
            make_event('09:30', '差一秒满半小时', offset_seconds=-1),
            make_event('09:30', '整点半记录'),
        ],
        [(at('09:00'), at('10:00'))],
        [],
        now=at('10:00'),
    )
    assert threshold_gaps == [
        {
            'from': at('09:30'),
            'to': at('10:00'),
            'minutes': 30,
            'after': '整点半记录',
        }
    ]

    dedup_gaps = daily_report._idle_gaps(
        [
            make_event('09:00', '起点心跳'),
            make_event('09:00', '起点心跳'),
            make_event('09:30', '半点心跳'),
            make_event('09:30', '半点心跳'),
            make_event('10:00', '终点心跳'),
        ],
        [(at('09:00'), at('10:00'))],
        [],
        now=at('10:00'),
    )
    assert dedup_gaps == [
        {
            'from': at('09:00'),
            'to': at('09:30'),
            'minutes': 30,
            'after': '起点心跳',
        },
        {
            'from': at('09:30'),
            'to': at('10:00'),
            'minutes': 30,
            'after': '半点心跳',
        },
    ]

    pause_gaps = daily_report._idle_gaps(
        [
            make_event('10:40', '事件一'),
            make_event('11:20', '事件二'),
        ],
        [(at('10:00'), at('12:00'))],
        [
            {'paused_at': at('10:00'), 'resumed_at': at('10:40')},
            {'paused_at': at('10:45'), 'resumed_at': at('11:20')},
            {'paused_at': at('11:20'), 'resumed_at': at('11:55')},
        ],
        now=at('12:00'),
    )
    assert pause_gaps == [
        {
            'from': at('10:40'),
            'to': at('11:20'),
            'minutes': 40,
            'after': '事件一',
        },
        {
            'from': at('11:20'),
            'to': at('12:00'),
            'minutes': 40,
            'after': '事件二',
        },
    ]

    unresumed_pause_gaps = daily_report._idle_gaps(
        [],
        [(at('10:00'), at('10:40'))],
        [{'paused_at': at('09:50'), 'resumed_at': None}],
        now=at('11:00'),
    )
    assert unresumed_pause_gaps == []


def test_build_daily_report_ignores_future_events_in_idle_gaps(tmp_path):
    db = storage.Database(tmp_path)
    cases = sourcing.CaseStore(tmp_path, db)
    run = {
        'id': 'r' * 32,
        'mode': 'boss_autopilot',
        'account_runner': True,
        'created': at('08:55'),
        'events': [],
    }
    db.put('run', run['id'], run)
    db.put(
        'account_task',
        'task',
        {'id': 'task', 'case_ids': [], 'status': 'running', 'history': []},
    )
    db.append(run['id'], make_event('09:20', '常规巡检二'))
    db.append(run['id'], make_event('09:10', '常规巡检一'))
    db.append(run['id'], make_event('11:30', '晚于统计时刻的记录'))
    db.append(run['id'], make_event('14:30', '下午尚未开始时段的记录'))

    report = daily_report.build(db, cases.list(), DAY, tz=TZ, now=at('09:50'))

    assert report['complete'] is False
    idle_gaps = report['operations']['idle_gaps']
    assert len(idle_gaps) == 1
    gap = idle_gaps[0]
    assert gap['from'] == at('09:20')
    assert gap['to'] == at('09:50')
    assert gap['from_clock'] == '09:20'
    assert gap['to_clock'] == '09:50'
    assert gap['minutes'] == 30
    assert gap['after'] == '常规巡检二'
