from datetime import datetime
from datetime import timedelta, timezone

import pytest

from cloakup.platform_report import _due_days


@pytest.mark.parametrize("when, expected", [
    ("2027-01-01T00:05:00+08:00", ['2026-12-29', '2026-12-30', '2026-12-31']),
    ("2027-01-01T20:29:59+08:00", ['2026-12-29', '2026-12-30', '2026-12-31']),
    ("2027-01-01T20:30:00+08:00", ['2026-12-30', '2026-12-31', '2027-01-01']),
])
def test_due_days_cutoff(when, expected):
    local = datetime.fromisoformat(when)
    zone = timezone(timedelta(hours=8))
    actual = _due_days(local.timestamp(), zone)
    assert [day.isoformat() for day in actual] == expected
