"""A day of numbers in memory (one sample every ``sample_seconds``), saved to disk now and then so a
restart keeps the charts."""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

MAX_SERIES = 400


class History:
    def __init__(self, sample_seconds: int = 30, hours: int = 24, path: Path | None = None) -> None:
        self.sample_seconds = sample_seconds
        self.size = max(10, hours * 3600 // sample_seconds)
        self.path = path
        self._series: dict[str, deque[tuple[float, float | None]]] = {}
        self._lock = threading.Lock()

    def add(self, values: dict[str, float | None], now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            for name, value in values.items():
                series = self._series.get(name)
                if series is None:
                    if len(self._series) >= MAX_SERIES:
                        continue
                    series = self._series[name] = deque(maxlen=self.size)
                series.append((round(now, 1), None if value is None else round(float(value), 3)))

    def query(self, seconds: float, points: int = 360, prefix: tuple[str, ...] = ()) -> dict[str, list[list[float | None]]]:
        """The last ``seconds`` of each series, averaged into at most ``points`` buckets."""
        since = time.time() - seconds
        width = max(seconds / points, 1e-9)
        out: dict[str, list[list[float | None]]] = {}
        with self._lock:
            items = [(k, list(v)) for k, v in self._series.items() if not prefix or k.startswith(prefix)]
        for name, samples in items:
            buckets: dict[int, list[float]] = {}
            gaps: set[int] = set()
            for t, v in samples:
                if t < since:
                    continue
                b = int((t - since) // width)
                if v is None:
                    gaps.add(b)
                else:
                    buckets.setdefault(b, []).append(v)
            rows = [[round(since + (b + 0.5) * width, 1), round(sum(vs) / len(vs), 3)] for b, vs in sorted(buckets.items())]
            rows += [[round(since + (b + 0.5) * width, 1), None] for b in gaps - set(buckets)]
            out[name] = sorted(rows)
        return out

    def save(self) -> None:
        if self.path is None:
            return
        with self._lock:
            data = {"v": 1, "series": {k: list(v) for k, v in self._series.items()}}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, self.path)

    def load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        series = data.get("series") if isinstance(data, dict) else None
        if not isinstance(series, dict):
            return
        cutoff = time.time() - self.size * self.sample_seconds
        with self._lock:
            for name, samples in list(series.items())[:MAX_SERIES]:
                if not isinstance(samples, list):
                    continue
                good = [
                    (float(s[0]), None if s[1] is None else float(s[1]))
                    for s in samples
                    if isinstance(s, list) and len(s) == 2 and isinstance(s[0], (int, float)) and s[0] >= cutoff
                    and (s[1] is None or isinstance(s[1], (int, float)))
                ]  # fmt: skip
                self._series[str(name)] = deque(good[-self.size :], maxlen=self.size)
