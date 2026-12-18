"""Changes that wait for the owner's yes, given over SSH on the gatekeeper."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .limits import Refused


class Approvals:
    """Changes that wait for the owner's approval on this machine.

    The service writes the waiting request to ``pending_dir`` (its own) and then only looks for a
    file named ``<id>.approve`` or ``<id>.deny`` in ``approvals_dir``, which belongs to root: the
    service can read it but not write to it, so nothing that reaches the service, Home Assistant
    included, can approve anything.
    """

    def __init__(self, pending_dir: Path, approvals_dir: Path, timeout: float, max_waiting: int, poll: float = 1.0) -> None:
        self.pending_dir = pending_dir
        self.approvals_dir = approvals_dir
        self.timeout = timeout
        self.max_waiting = max_waiting
        self.poll = poll
        self.waiting: dict[str, dict[str, Any]] = {}

    async def wait(self, entry: dict[str, Any], on_wait: Callable[[str], None]) -> str:
        if len(self.waiting) >= self.max_waiting:
            raise Refused("limit", f"{len(self.waiting)} changes are already waiting for approval; no more until those are answered", status=429)
        approval_id = secrets.token_hex(3)
        entry = {"id": approval_id, "expires": int(time.time() + self.timeout), **entry}
        pending = self.pending_dir / f"{approval_id}.json"
        try:
            self.pending_dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(entry, fh, ensure_ascii=False, indent=1)
        except OSError as err:
            raise Refused("refused", f"can't record the approval request ({err}), so it isn't passed on") from err
        self.waiting[approval_id] = entry
        on_wait(approval_id)
        deadline = time.monotonic() + self.timeout
        try:
            while time.monotonic() < deadline:
                if (self.approvals_dir / f"{approval_id}.deny").exists():
                    raise Refused("refused", f"you declined it on the gatekeeper (approval {approval_id})")
                if (self.approvals_dir / f"{approval_id}.approve").exists():
                    return approval_id
                await asyncio.sleep(self.poll)
            raise Refused("refused", f"nobody approved it on the gatekeeper within {int(self.timeout)} seconds (approval {approval_id})")
        finally:
            self.waiting.pop(approval_id, None)
            with contextlib.suppress(OSError):
                pending.unlink()
