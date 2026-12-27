"""Read only the problem categories already recorded in Cloakup daily reports."""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

if __package__:
    from . import ledger
else:
    import ledger

CATEGORIES = frozenset({"risk", "idle", "behaviour", "error", "signal"})


def events_from_reports(reports, day):
    events = []
    for report in reports:
        age = (day - date.fromisoformat(report["day"])).days
        for issue in report["problems"]:
            category = issue["key"].partition(":")[0]
            count = issue["count"]
            if category in CATEGORIES and type(count) is int and count > 0:
                events.append({"kind": category, "age": age, "count": count})
    return events


def summarize(events):
    days_by_kind = {}
    counts_by_kind = {}
    for event in events:
        age = event.get("age")
        if age is None or age < 0 or age > 6:
            continue
        kind = event.get("kind")
        count = event.get("count")
        if kind is None or count is None or count <= 0:
            continue
        days_by_kind.setdefault(kind, set()).add(age)
        counts_by_kind[kind] = counts_by_kind.get(kind, 0) + count
    ranked = []
    for kind, day_set in days_by_kind.items():
        day_count = len(day_set)
        if day_count >= 2:
            ranked.append((-day_count, -counts_by_kind[kind], kind))
    result = []
    for neg_days, neg_count, kind in sorted(ranked):
        result.append({"kind": kind, "days": -neg_days, "count": -neg_count})
    return result


def main():
    parser = argparse.ArgumentParser(description="反复出现的问题类别（只读）")
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    if not (args.root / "reports").is_dir():
        parser.error("找不到日报目录")
    reports, _, skipped = ledger.load(args.root)
    if skipped:
        print(f"已跳过 {len(skipped)} 个无效文件，结果可能不完整", file=sys.stderr)
    print(json.dumps(summarize(events_from_reports(reports, args.day)), ensure_ascii=False))


if __name__ == "__main__":
    main()
