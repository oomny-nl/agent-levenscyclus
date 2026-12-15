"""Grenzen van duren en tijdstippen: buiten het bereik een ValueError (dus `400`), nooit een 500."""

from __future__ import annotations

from datetime import timedelta

import pytest

from lifecycle.clock import Clock, parse_timestamp
from lifecycle.duration import MAX_DURATION, parse_duration


@pytest.mark.parametrize("text", ["P" + "9" * 400 + "D", "PT" + "9" * 30 + "S", "P36526D"])
def test_too_long_duration(text: str) -> None:
    with pytest.raises(ValueError, match="maximum"):
        parse_duration(text)


def test_maximum_duration_is_hundred_year() -> None:
    assert parse_duration("P36525D") == MAX_DURATION == timedelta(days=36525)


def test_instant_outside_the_date_range() -> None:
    with pytest.raises(ValueError, match="datumbereik"):
        parse_timestamp("0001-01-01T00:00:00+01:00")


def test_demo_clock_state_maximum_hundred_year_forward() -> None:
    clock = Clock(demo_mode=True)
    clock.zet_forward(MAX_DURATION)
    with pytest.raises(ValueError, match="maximaal"):
        clock.zet_forward(timedelta(seconds=1))
    assert clock.offset == MAX_DURATION
