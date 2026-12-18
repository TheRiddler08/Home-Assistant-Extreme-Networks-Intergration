"""Notices to the owner's alert device (for example one that texts them)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any
from urllib.parse import urlsplit

from aiohttp import ClientSession, ClientTimeout

from .config import AlertConfig

_LOGGER = logging.getLogger(__name__)

REPEAT = 60.0  # the same refused or blocked notice at most once a minute


def shown_url(url: str | None) -> str | None:
    """The alert address without its path, for the diagnostics page."""
    if not url:
        return None
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname}{':' + str(parts.port) if parts.port else ''}"


class Alerts:
    """Notices to the owner's alert device, which can text them.

    Each notice is one HTTP POST to ``[alerts] url`` (or one UDP datagram for ``udp://host:port``).
    With ``format = "text"`` the body is a short message; with ``"json"`` it is::

        {"source": "aerohive-gatekeeper", "event": "changes", "time": "...", "device": "br100",
         "device_name": "BR100", "message": "...", "commands": ["..."], "approval": null}

    ``event`` is one of refused, approval, changes, restarts, reads, blocked. Secrets are hidden.
    """

    def __init__(self, cfg: AlertConfig) -> None:
        self.cfg = cfg
        self._last: dict[str, float] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self.sent = 0
        self.failed = 0
        self.last_error: str | None = None

    def send(self, event: str, message: str, *, device: Any = None, commands: list[str] | None = None,
             approval: str | None = None, repeat_key: str | None = None) -> None:  # fmt: skip
        if not self.cfg.url or event not in self.cfg.events:
            return
        if repeat_key is not None:
            now = time.monotonic()
            if now - self._last.get(repeat_key, -REPEAT) < REPEAT:
                return
            self._last[repeat_key] = now
        notice = {
            "source": "aerohive-gatekeeper", "event": event, "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "device": device.cfg.id if device else None, "device_name": device.cfg.name if device else None,
            "message": message, "commands": (commands or [])[:20], "approval": approval,
        }  # fmt: skip
        try:
            task = asyncio.get_running_loop().create_task(self._deliver(notice))
        except RuntimeError:
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _text(self, notice: dict[str, Any]) -> str:
        where = f" on {notice['device_name']}" if notice["device_name"] else ""
        lines = [f"Gatekeeper {notice['event']}{where}: {notice['message']}"]
        lines += [f"> {c}" for c in notice["commands"][:5]]
        if len(notice["commands"]) > 5:
            lines.append(f"(+{len(notice['commands']) - 5} more)")
        return "\n".join(lines)

    async def _deliver(self, notice: dict[str, Any]) -> None:
        url = self.cfg.url or ""
        body = (json.dumps(notice, ensure_ascii=False) if self.cfg.format == "json" else self._text(notice)).encode()
        try:
            if url.startswith("udp://"):
                parts = urlsplit(url)
                loop = asyncio.get_running_loop()
                transport, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol, remote_addr=(parts.hostname, parts.port))
                try:
                    transport.sendto(body[:1400])
                finally:
                    transport.close()
            else:
                ctype = "application/json" if self.cfg.format == "json" else "text/plain; charset=utf-8"
                async with ClientSession(timeout=ClientTimeout(total=10)) as session:
                    async with session.post(url, data=body, headers={"Content-Type": ctype, "Title": "Gatekeeper"}) as resp:
                        if resp.status >= 400:
                            raise OSError(f"the alert device answered {resp.status}")
            self.sent += 1
        except Exception as err:  # noqa: BLE001 - an alert that can't be sent must never stop the gatekeeper
            self.failed += 1
            self.last_error = str(err) or type(err).__name__
            _LOGGER.warning("Couldn't send the alert: %s", self.last_error)
