import unittest
from datetime import date

from ops.weekly_recurrence import events_from_reports, summarize


class TestRecurrence(unittest.TestCase):
    def test_agent_acceptance(self):
        cases = [
            {
                "name": "窗口边界含0与6排负1与7",
                "events": [{"kind": "risk", "age": 0, "count": 2}, {"kind": "risk", "age": 6, "count": 3}, {"kind": "idle", "age": -1, "count": 4}, {"kind": "idle", "age": 0, "count": 1}, {"kind": "error", "age": 6, "count": 2}, {"kind": "error", "age": 7, "count": 5}, {"kind": "signal", "age": -1, "count": 1}, {"kind": "signal", "age": 7, "count": 1}],
                "expected": [{"kind": "risk", "days": 2, "count": 5}],
            },
            {
                "name": "同日多源去重计天数累次数",
                "events": [{"kind": "error", "age": 1, "count": 2}, {"kind": "error", "age": 1, "count": 3}, {"kind": "error", "age": 1, "count": 4}, {"kind": "error", "age": 4, "count": 1}, {"kind": "behaviour", "age": 0, "count": 1}, {"kind": "behaviour", "age": 2, "count": 1}, {"kind": "behaviour", "age": 5, "count": 1}],
                "expected": [{"kind": "behaviour", "days": 3, "count": 3}, {"kind": "error", "days": 2, "count": 10}],
            },
            {"name": "单日多条高次数不上榜", "events": [{"kind": "risk", "age": 2, "count": 5}, {"kind": "risk", "age": 2, "count": 8}, {"kind": "risk", "age": 2, "count": 3}, {"kind": "idle", "age": 0, "count": 10}, {"kind": "signal", "age": 3, "count": 1}, {"kind": "signal", "age": 5, "count": 1}], "expected": [{"kind": "signal", "days": 2, "count": 2}]},
            {"name": "全部超窗返回空列表", "events": [{"kind": "risk", "age": -2, "count": 3}, {"kind": "risk", "age": -1, "count": 4}, {"kind": "error", "age": 7, "count": 2}, {"kind": "error", "age": 8, "count": 5}, {"kind": "idle", "age": -1, "count": 1}, {"kind": "idle", "age": 7, "count": 1}], "expected": []},
            {
                "name": "窗内同日合并与同分排序",
                "events": [
                    {"kind": "signal", "age": 0, "count": 2},
                    {"kind": "signal", "age": 0, "count": 1},
                    {"kind": "signal", "age": 6, "count": 3},
                    {"kind": "signal", "age": 7, "count": 9},
                    {"kind": "behaviour", "age": 1, "count": 4},
                    {"kind": "behaviour", "age": 3, "count": 2},
                    {"kind": "behaviour", "age": -1, "count": 7},
                    {"kind": "error", "age": 2, "count": 1},
                    {"kind": "error", "age": 2, "count": 2},
                    {"kind": "error", "age": 4, "count": 5},
                    {"kind": "risk", "age": 6, "count": 1},
                    {"kind": "risk", "age": 6, "count": 1},
                ],
                "expected": [{"kind": "error", "days": 2, "count": 8}, {"kind": "behaviour", "days": 2, "count": 6}, {"kind": "signal", "days": 2, "count": 6}],
            },
            {
                "name": "五类全量三级排序",
                "events": [
                    {"kind": "idle", "age": 1, "count": 6},
                    {"kind": "idle", "age": 6, "count": 4},
                    {"kind": "behaviour", "age": 0, "count": 2},
                    {"kind": "behaviour", "age": 2, "count": 3},
                    {"kind": "behaviour", "age": 4, "count": 2},
                    {"kind": "error", "age": 2, "count": 5},
                    {"kind": "error", "age": 5, "count": 5},
                    {"kind": "signal", "age": 1, "count": 8},
                    {"kind": "signal", "age": 3, "count": 4},
                    {"kind": "signal", "age": 5, "count": 3},
                    {"kind": "risk", "age": 0, "count": 1},
                    {"kind": "risk", "age": 2, "count": 1},
                    {"kind": "risk", "age": 4, "count": 1},
                    {"kind": "risk", "age": 6, "count": 1},
                ],
                "expected": [{"kind": "risk", "days": 4, "count": 4}, {"kind": "signal", "days": 3, "count": 15}, {"kind": "behaviour", "days": 3, "count": 7}, {"kind": "error", "days": 2, "count": 10}, {"kind": "idle", "days": 2, "count": 10}],
            },
            {
                "name": "五类全同分按编码升序",
                "events": [
                    {"kind": "signal", "age": 0, "count": 4},
                    {"kind": "signal", "age": 6, "count": 2},
                    {"kind": "risk", "age": 1, "count": 1},
                    {"kind": "risk", "age": 1, "count": 2},
                    {"kind": "risk", "age": 2, "count": 3},
                    {"kind": "idle", "age": 3, "count": 3},
                    {"kind": "idle", "age": 5, "count": 3},
                    {"kind": "error", "age": 0, "count": 1},
                    {"kind": "error", "age": 0, "count": 1},
                    {"kind": "error", "age": 4, "count": 4},
                    {"kind": "behaviour", "age": 2, "count": 5},
                    {"kind": "behaviour", "age": 6, "count": 1},
                ],
                "expected": [{"kind": "behaviour", "days": 2, "count": 6}, {"kind": "error", "days": 2, "count": 6}, {"kind": "idle", "days": 2, "count": 6}, {"kind": "risk", "days": 2, "count": 6}, {"kind": "signal", "days": 2, "count": 6}],
            },
            {
                "name": "同日多报去重改写排序",
                "events": [
                    {"kind": "error", "age": 0, "count": 10},
                    {"kind": "error", "age": 0, "count": 10},
                    {"kind": "error", "age": 0, "count": 10},
                    {"kind": "behaviour", "age": 0, "count": 5},
                    {"kind": "behaviour", "age": 5, "count": 3},
                    {"kind": "signal", "age": 1, "count": 4},
                    {"kind": "signal", "age": 1, "count": 3},
                    {"kind": "signal", "age": 2, "count": 2},
                    {"kind": "idle", "age": 0, "count": 1},
                    {"kind": "idle", "age": 3, "count": 1},
                    {"kind": "idle", "age": 6, "count": 1},
                ],
                "expected": [{"kind": "idle", "days": 3, "count": 3}, {"kind": "signal", "days": 2, "count": 9}, {"kind": "behaviour", "days": 2, "count": 8}],
            },
            {
                "name": "七日边界过滤与三键契约",
                "events": [
                    {"kind": "risk", "age": -1, "count": 9},
                    {"kind": "risk", "age": 0, "count": 2},
                    {"kind": "risk", "age": 6, "count": 3},
                    {"kind": "risk", "age": 7, "count": 8},
                    {"kind": "behaviour", "age": -1, "count": 5},
                    {"kind": "behaviour", "age": 0, "count": 4},
                    {"kind": "idle", "age": 6, "count": 4},
                    {"kind": "idle", "age": 7, "count": 5},
                    {"kind": "error", "age": 0, "count": 1},
                    {"kind": "error", "age": 6, "count": 4},
                ],
                "expected": [{"kind": "error", "days": 2, "count": 5}, {"kind": "risk", "days": 2, "count": 5}],
            },
            {"name": "无上榜与空结果隔离", "events": [{"kind": "risk", "age": -2, "count": 3}, {"kind": "risk", "age": 7, "count": 4}, {"kind": "error", "age": 3, "count": 2}, {"kind": "error", "age": 3, "count": 5}, {"kind": "signal", "age": -1, "count": 1}, {"kind": "signal", "age": 8, "count": 2}], "expected": []},
        ]
        for case in cases:
            with self.subTest(name=case["name"]):
                self.assertEqual(summarize(case["events"]), case["expected"])

    def test_private_details_do_not_cross_boundary(self):
        reports = [{"day": "2026-12-31", "machine": "private-alias", "problems": [{"key": "risk:boss:private-text", "count": 2}, {"key": "unknown:secret", "count": 9}]}]
        self.assertEqual(events_from_reports(reports, date(2027, 1, 1)), [{"kind": "risk", "age": 1, "count": 2}])
