"""Limits Home Assistant can't change: how much may happen, and how much at once."""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from collections.abc import AsyncIterator

MINUTE = 60.0
HOUR = 3600.0
DEVICE_WAIT = 60.0  # how long a request waits for another one on the same device


class Refused(Exception):
    """A request that isn't passed on. ``kind`` is what Home Assistant gets as the error."""

    def __init__(self, kind: str, message: str, command: str | None = None, status: int = 403) -> None:
        super().__init__(message)
        self.kind = kind
        self.command = command
        self.status = status


class RateWindow:
    """How many things happened in a sliding window."""

    def __init__(self, window: float) -> None:
        self.window = window
        self._times: deque[float] = deque()

    def recent(self, now: float) -> int:
        while self._times and now - self._times[0] >= self.window:
            self._times.popleft()
        return len(self._times)

    def wait(self, now: float) -> float:
        return self.window - (now - self._times[0]) if self._times else self.window

    def room(self, count: int, limit: int, now: float) -> bool:
        return not limit or self.recent(now) + count <= limit

    def add(self, count: int, now: float) -> None:
        self._times.extend([now] * count)


class ChangeCounter:
    """Changes passed on to one device: at most so many a minute and so many an hour."""

    def __init__(self) -> None:
        self.minute = RateWindow(MINUTE)
        self.hour = RateWindow(HOUR)

    def take(self, count: int, per_minute: int, per_hour: int, now: float) -> None:
        if count <= 0:
            return
        if per_minute and count > per_minute:
            raise Refused(
                "limit", f"this asks for {count} changes at once; the most allowed in a minute is {per_minute} (max_changes_per_minute)", status=429
            )
        if not self.minute.room(count, per_minute, now):
            raise Refused(
                "limit",
                f"{self.minute.recent(now)} changes in the last minute; the most allowed is {per_minute} "
                f"(max_changes_per_minute). Try again in {int(self.minute.wait(now)) + 1} seconds",
                status=429,
            )
        if not self.hour.room(count, per_hour, now):
            recent = self.hour.recent(now)
            raise Refused(
                "limit",
                f"{recent} changes in the last hour and this would make {recent + count}; the most allowed is "
                f"{per_hour} (max_changes_per_hour). Try again in about {int(self.hour.wait(now) // 60) + 1} minutes",
                status=429,
            )
        self.minute.add(count, now)
        self.hour.add(count, now)


class Turns:
    """At most ``max_in_flight`` requests at once, and one at a time on each device."""

    def __init__(self, max_in_flight: int) -> None:
        self.max_in_flight = max_in_flight
        self.in_flight = 0

    @contextlib.asynccontextmanager
    async def take(self, lock: asyncio.Lock) -> AsyncIterator[None]:
        if self.in_flight >= self.max_in_flight:
            raise Refused("busy", f"{self.in_flight} requests are already running (max_in_flight); try again shortly", status=429)
        self.in_flight += 1
        try:
            try:
                await asyncio.wait_for(lock.acquire(), DEVICE_WAIT)
            except TimeoutError as err:
                raise Refused("busy", "another request on this device is still running", status=429) from err
            try:
                yield
            finally:
                lock.release()
        finally:
            self.in_flight -= 1
