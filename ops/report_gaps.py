"""Read-only offline query for historical daily report gaps."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

try:
    from ops import ledger
except ImportError:
    import ledger

_USAGE_ERROR = "error: invalid arguments; expected --root <directory>"
_ROOT_ERROR = "error: --root must point to an existing directory"
_READ_ERROR = "error: failed to read report repository"


class _ArgError(Exception):
    """Raised when command-line arguments are missing or invalid."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _ArgError()


def _validate_root(root: Path | str) -> Path:
    if isinstance(root, str) and not root:
        raise ValueError("empty root path")
    root_path = Path(root)
    if not root_path.exists():
        raise FileNotFoundError("root directory does not exist")
    if not root_path.is_dir():
        raise NotADirectoryError("root path is not a directory")
    return root_path


def find_gaps(root: Path) -> list[dict[str, str]]:
    """Return missing dates between the earliest and latest valid report per (machine, platform)."""
    root_path = _validate_root(root)
    reports, _, _ = ledger.load(root_path)

    days_by_group: dict[tuple[str, str], set[date]] = {}
    for report in reports:
        group = (report["machine"], report["platform"])
        days_by_group.setdefault(group, set()).add(date.fromisoformat(report["day"]))

    gaps: list[dict[str, str]] = []
    for machine, platform in sorted(days_by_group):
        days = days_by_group[(machine, platform)]
        if len(days) < 2:
            continue
        first_day, last_day = min(days), max(days)
        for offset in range(1, (last_day - first_day).days):
            day = first_day + timedelta(days=offset)
            if day not in days:
                gaps.append({"machine": machine, "platform": platform, "day": day.isoformat()})
    return gaps


def _build_parser() -> _Parser:
    parser = _Parser(
        prog="report_gaps.py",
        description="List historical missing daily report dates within each machine/platform span.",
    )
    parser.add_argument("--root", required=True, help="Path to the daily reports repository root.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: print sorted gap records as a JSON array to stdout."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except _ArgError:
        print(_USAGE_ERROR, file=sys.stderr)
        return 2
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    try:
        root_path = _validate_root(args.root)
    except (ValueError, OSError):
        print(_ROOT_ERROR, file=sys.stderr)
        return 2

    try:
        gaps = find_gaps(root_path)
    except OSError:
        print(_READ_ERROR, file=sys.stderr)
        return 1

    print(json.dumps(gaps, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
