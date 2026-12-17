"""Change limits: a read-only switch and a most-changes-per-hour limit per device."""

from __future__ import annotations

import pytest

from custom_components.aerohive_local.guard import (
    ChangeGuard,
    ChangeLimits,
    ChangeRefused,
    limits_from_options,
)


def test_defaults_allow_changes_with_an_hourly_limit() -> None:
    assert limits_from_options({}) == ChangeLimits(allow=True, per_hour=60)
    assert limits_from_options(None) == ChangeLimits(allow=True, per_hour=60)


def test_options_are_read_and_odd_values_kept_safe() -> None:
    assert limits_from_options(
        {"allow_changes": False, "max_changes_per_hour": 5}
    ) == ChangeLimits(False, 5)
    assert limits_from_options({"max_changes_per_hour": "x"}).per_hour == 60
    assert limits_from_options({"max_changes_per_hour": -3}).per_hour == 0
    assert limits_from_options({"max_changes_per_hour": 10**6}).per_hour == 1000


def test_read_only_refuses_everything_and_counts_nothing() -> None:
    guard = ChangeGuard()
    with pytest.raises(ChangeRefused) as err:
        guard.check(ChangeLimits(allow=False), 0.0)
    assert err.value.locked
    assert "turned off" in str(err.value)
    assert guard.recent(0.0) == 0


def test_hourly_limit_refuses_until_the_oldest_change_is_an_hour_old() -> None:
    guard = ChangeGuard()
    limits = ChangeLimits(per_hour=3)
    for t in (0.0, 10.0, 20.0):
        guard.check(limits, t)
    with pytest.raises(ChangeRefused) as err:
        guard.check(limits, 30.0)
    assert not err.value.locked
    assert "60 minutes" in str(err.value)  # 3600 - 30 seconds, rounded up
    assert guard.recent(30.0) == 3  # a refused change isn't counted
    guard.check(limits, 3600.0)  # the first one is an hour old now
    assert guard.recent(3600.0) == 3


def test_zero_means_no_limit() -> None:
    guard = ChangeGuard()
    for t in range(2000):
        guard.check(ChangeLimits(per_hour=0), float(t))
