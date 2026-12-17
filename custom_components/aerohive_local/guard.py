"""Limits on the changes Home Assistant may make to one device (no Home Assistant imports).

Each device has two settings (its Configure dialog, which only an administrator can open):

* **Allow changes from Home Assistant**: when off, the device is read only. Every change is
  refused, from the dashboard, an automation, a script, the Network panel or the integration's
  own timers. Reading it (sensors, backups) goes on as before.
* **Most changes per hour**: a change is one action (a switch, a button, an action call, one
  device's part of an Apply). Once that many were made within the last hour, further changes are
  refused until the oldest one is an hour old. 0 means no limit.

The count is kept in memory: it starts again when Home Assistant restarts.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any

CONF_ALLOW_CHANGES = "allow_changes"
CONF_MAX_CHANGES_PER_HOUR = "max_changes_per_hour"
DEFAULT_ALLOW_CHANGES = True
DEFAULT_MAX_CHANGES_PER_HOUR = 60
MAX_CHANGES_PER_HOUR_LIMIT = 1000
WINDOW_SECONDS = 3600.0


class ChangeRefused(Exception):
    """A change the device's settings don't allow; the message says why, for the person."""

    def __init__(self, message: str, *, locked: bool) -> None:
        super().__init__(message)
        self.locked = locked


@dataclass(frozen=True)
class ChangeLimits:
    allow: bool = DEFAULT_ALLOW_CHANGES
    per_hour: int = DEFAULT_MAX_CHANGES_PER_HOUR


def limits_from_options(options: Any) -> ChangeLimits:
    """Read the limits from a config entry's options; anything missing or odd keeps the default."""
    options = options if isinstance(options, dict) else dict(options or {})
    allow = options.get(CONF_ALLOW_CHANGES, DEFAULT_ALLOW_CHANGES)
    try:
        per_hour = int(
            options.get(CONF_MAX_CHANGES_PER_HOUR, DEFAULT_MAX_CHANGES_PER_HOUR)
        )
    except (TypeError, ValueError):
        per_hour = DEFAULT_MAX_CHANGES_PER_HOUR
    per_hour = min(max(per_hour, 0), MAX_CHANGES_PER_HOUR_LIMIT)
    return ChangeLimits(allow=allow is not False, per_hour=per_hour)


def _minutes(seconds: float) -> str:
    minutes = max(1, int(seconds // 60) + (1 if seconds % 60 else 0))
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


class ChangeGuard:
    """Counts one device's changes and refuses those its limits don't allow."""

    def __init__(self) -> None:
        self._times: deque[float] = deque()

    def _forget_old(self, now: float) -> None:
        while self._times and now - self._times[0] >= WINDOW_SECONDS:
            self._times.popleft()

    def recent(self, now: float) -> int:
        """Changes made within the last hour."""
        self._forget_old(now)
        return len(self._times)

    def check(self, limits: ChangeLimits, now: float) -> None:
        """Raise ChangeRefused if a change isn't allowed now; otherwise count it."""
        if not limits.allow:
            raise ChangeRefused(
                "changes from Home Assistant are turned off for this device (its Configure dialog: "
                "\u201cAllow changes from Home Assistant\u201d)",
                locked=True,
            )
        self._forget_old(now)
        if limits.per_hour and len(self._times) >= limits.per_hour:
            wait = WINDOW_SECONDS - (now - self._times[0])
            raise ChangeRefused(
                f"{len(self._times)} changes were made in the last hour, the most allowed for this device "
                f"(its Configure dialog: \u201cMost changes per hour\u201d). Try again in {_minutes(wait)}",
                locked=False,
            )
        self._times.append(now)
