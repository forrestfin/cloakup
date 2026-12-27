from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ops import report_gaps


def _write_report(
    root: Path,
    machine: str,
    platform: str,
    day: str,
    *,
    overrides: dict | None = None,
    filename: str | None = None,
) -> Path:
    path = root / "reports" / machine / (filename or f"{day}-{platform}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "schema": 1,
        "machine": machine,
        "platform": platform,
        "day": day,
        "generated_at": 1797769860.0,
        "code": {"commit": "aaaaaaa", "recent": ["aaaaaaa"]},
        "metrics": {"page_actions": 42},
        "problems": [],
    }
    if overrides:
        record.update(overrides)
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def test_recovered_gaps_isolated_and_sorted(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_report(tmp_path, "pc-2", "boss", "2026-12-01", overrides={"job": "role-x"})
    _write_report(tmp_path, "pc-2", "boss", "2026-12-03")
    _write_report(tmp_path, "pc-2", "liepin", "2026-12-02")
    _write_report(tmp_path, "pc-1", "boss", "2026-12-02")
    _write_report(tmp_path, "pc-1", "liepin", "2026-12-01")
    _write_report(tmp_path, "pc-1", "liepin", "2026-12-04")

    expected = [
        {"machine": "pc-1", "platform": "liepin", "day": "2026-12-02"},
        {"machine": "pc-1", "platform": "liepin", "day": "2026-12-03"},
        {"machine": "pc-2", "platform": "boss", "day": "2026-12-02"},
    ]
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))

    assert report_gaps.find_gaps(tmp_path) == expected
    assert report_gaps.main(["--root", str(tmp_path)]) == 0

    out, err = capsys.readouterr()
    parsed = json.loads(out)
    assert err == "" and parsed == expected
    assert all(set(item) == {"machine", "platform", "day"} for item in parsed)
    assert "role-x" not in out
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == before


def test_span_boundaries_and_empty_repository(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert report_gaps.find_gaps(tmp_path) == []
    assert report_gaps.main(["--root", str(tmp_path)]) == 0
    out, err = capsys.readouterr()
    assert err == "" and json.loads(out) == []

    _write_report(tmp_path, "pc-1", "boss", "2026-12-10")
    _write_report(tmp_path, "pc-2", "liepin", "2026-12-05")
    _write_report(tmp_path, "pc-2", "liepin", "2026-12-06")
    assert report_gaps.find_gaps(tmp_path) == []


def test_corrupt_and_mismatched_files_ignored(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_report(tmp_path, "pc-1", "boss", "2026-12-01")
    _write_report(tmp_path, "pc-1", "boss", "2026-12-05")
    broken = tmp_path / "reports" / "pc-1" / "2026-12-02-boss.json"
    broken.write_text("{broken RAW_ERR_TEXT", encoding="utf-8")
    _write_report(tmp_path, "pc-1", "boss", "2026-12-03", overrides={"schema": 99})
    _write_report(tmp_path, "pc-1", "boss", "2026-12-04", filename="2026-12-04-wrong.json")

    expected = [
        {"machine": "pc-1", "platform": "boss", "day": "2026-12-02"},
        {"machine": "pc-1", "platform": "boss", "day": "2026-12-03"},
        {"machine": "pc-1", "platform": "boss", "day": "2026-12-04"},
    ]
    assert report_gaps.main(["--root", str(tmp_path)]) == 0
    out, err = capsys.readouterr()
    assert err == "" and json.loads(out) == expected
    assert "RAW_ERR_TEXT" not in out and "RAW_ERR_TEXT" not in err


def test_invalid_args_and_root_exit_nonzero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "missing-dir"
    regular_file = tmp_path / "not-a-dir.txt"
    regular_file.write_text("x", encoding="utf-8")

    with pytest.raises(FileNotFoundError):
        report_gaps.find_gaps(missing)
    with pytest.raises(NotADirectoryError):
        report_gaps.find_gaps(regular_file)

    for argv in ([], ["--root", str(missing)], ["--root", str(regular_file)]):
        assert report_gaps.main(argv) != 0
        out, err = capsys.readouterr()
        assert out == "" and err.strip()
        assert "missing-dir" not in err and "not-a-dir.txt" not in err
