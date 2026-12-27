from datetime import datetime

import pytest

from ops.ledger import report_day


@pytest.mark.parametrize("when, expected", [
    ("2027-01-01T13:59:59+00:00", '2026-12-31'),
    ("2027-01-01T14:00:00+00:00", '2027-01-01'),
    ("2027-01-01T16:05:00+00:00", '2027-01-01'),
])
def test_report_day_cutoff(when, expected):
    local = datetime.fromisoformat(when)
    assert report_day(local).isoformat() == expected
