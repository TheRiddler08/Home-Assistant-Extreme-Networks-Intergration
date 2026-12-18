"""The audit log: every request, allowed or refused, one JSON line each, with secrets hidden."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from typing import Any

from .core import commands

_LOGGER = logging.getLogger(__name__)


def hide(text: str, hide: list[str]) -> str:
    text = commands.redact(text or "")
    for value in hide:
        if value:
            text = text.replace(value, "***")
    return text



class AuditLog:
    def __init__(self, path: os.PathLike[str] | None) -> None:
        self._path = path

    def write(self, **entry: Any) -> None:
        entry = {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **entry}
        line = json.dumps(entry, ensure_ascii=False)
        _LOGGER.info("%s", line)
        if self._path is None:
            return
        try:
            fd = os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as err:  # never let a full disk stop the answer, but say so
            _LOGGER.error("Cannot write the audit log %s: %s", self._path, err)

    def tail(self, count: int = 100) -> list[dict[str, Any]]:
        if self._path is None:
            return []
        try:
            with open(self._path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                fh.seek(max(0, fh.tell() - 256 * 1024))
                lines = fh.read().decode("utf-8", "replace").splitlines()[-count:]
        except OSError:
            return []
        out = []
        for line in lines:
            with contextlib.suppress(ValueError):
                entry = json.loads(line)
                if isinstance(entry, dict):
                    out.append(entry)
        return out
