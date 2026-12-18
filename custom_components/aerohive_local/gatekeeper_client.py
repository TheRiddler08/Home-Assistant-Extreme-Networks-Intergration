"""Talk to a device through the gatekeeper instead of logging in to it.

The gatekeeper is a separate, locked-down machine that holds the device passwords and checks every
command against what its owner allowed. Home Assistant keeps only the gatekeeper's address, its
token and the fingerprint of its TLS certificate. :class:`GatekeeperClient` offers the same methods
as :class:`~.client.AerohiveClient`, so the rest of the integration doesn't change.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

import aiohttp

from .client import (
    AerohiveAuthError,
    AerohiveCommandError,
    AerohiveConnectionError,
    AerohiveError,
)
from .commands import DIALECT_HIVEOS

DEFAULT_GATEKEEPER_PORT = 8443
REQUEST_TIMEOUT = 330  # a little longer than the gatekeeper's longest command timeout
_FINGERPRINT_RE = re.compile(r"^[0-9A-Fa-f]{64}$")


class GatekeeperError(AerohiveError):
    """The gatekeeper couldn't be used (address, token or certificate)."""


def parse_fingerprint(text: str) -> bytes:
    """'AB:CD:...' (as `aerohive-gatekeeper fingerprint` prints it) -> 32 bytes."""
    cleaned = re.sub(r"[\s:]", "", text or "")
    if not _FINGERPRINT_RE.match(cleaned):
        raise ValueError("the fingerprint is 64 hexadecimal digits (pairs may be separated by colons)")
    return bytes.fromhex(cleaned)


def normalize_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if not url.startswith("https://"):
        if "://" in url:
            raise ValueError("the gatekeeper is reached over https only")
        url = f"https://{url}"
    host = url[len("https://") :]
    if not host or "/" in host or "?" in host or "@" in host:
        raise ValueError("give the gatekeeper's address as https://host:port")
    if not re.search(r":\d+$", host.rsplit("]", 1)[-1]):
        url = f"{url}:{DEFAULT_GATEKEEPER_PORT}"
    return url


class GatekeeperApi:
    """The gatekeeper's HTTPS API, with its certificate pinned."""

    def __init__(self, session: aiohttp.ClientSession, url: str, token: str, fingerprint: str) -> None:
        self._session = session
        self._url = normalize_url(url)
        self._token = token
        self._ssl = aiohttp.Fingerprint(parse_fingerprint(fingerprint))

    async def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            async with self._session.request(
                method, f"{self._url}{path}", json=body, ssl=self._ssl,
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as resp:  # fmt: skip
                try:
                    data = await resp.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError):
                    data = {}
                if not isinstance(data, dict):
                    data = {}
                if resp.status == 200:
                    return data
                _raise(resp.status, data)
        except aiohttp.ServerFingerprintMismatch as err:
            raise GatekeeperError("the gatekeeper's certificate doesn't match the saved fingerprint") from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise AerohiveConnectionError(f"Cannot reach the gatekeeper: {err}") from err
        raise AerohiveError("unreachable")  # pragma: no cover

    async def devices(self) -> list[dict[str, Any]]:
        devices = (await self.request("GET", "/v1/devices")).get("devices", [])
        return [d for d in devices if isinstance(d, dict) and isinstance(d.get("id"), str)]


def _raise(status: int, data: dict[str, Any]) -> None:
    kind = data.get("error", "")
    message = str(data.get("message") or f"the gatekeeper answered {status}")
    command = str(data.get("command") or "")
    if status == 401 or kind in ("unauthorized", "forbidden", "locked"):
        raise AerohiveAuthError(f"The gatekeeper refused Home Assistant: {message}")
    if kind == "device_auth":
        raise AerohiveAuthError(message)
    if kind == "connection":
        raise AerohiveConnectionError(message)
    if kind in ("refused", "limit"):
        raise AerohiveCommandError(command or kind, f"the gatekeeper refused it: {message}")
    if kind == "command":
        raise AerohiveCommandError(command, message)
    raise AerohiveError(message)


class GatekeeperClient:
    """One device behind the gatekeeper, with AerohiveClient's methods."""

    def __init__(self, api: GatekeeperApi, device_id: str, host: str = "") -> None:
        self._api = api
        self._device = device_id
        self._host = host or device_id
        self._connected = False
        self.hostname: str | None = None
        self.prompt_mode: str | None = None
        self.prompt_submode: str | None = None
        self.dialect: str = DIALECT_HIVEOS
        self.config_unsaved: bool | None = None
        self.paging_disabled = False

    @property
    def host(self) -> str:
        return self._host

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def is_serial(self) -> bool:
        return False

    @property
    def via_gatekeeper(self) -> bool:
        return True

    def _update(self, data: dict[str, Any]) -> dict[str, Any]:
        state = data.get("state")
        if isinstance(state, dict):
            self._connected = bool(state.get("connected"))
            self.hostname = state.get("hostname") or self.hostname
            self.dialect = state.get("dialect") or self.dialect
            self.config_unsaved = state.get("config_unsaved")
            self.paging_disabled = bool(state.get("paging_disabled"))
            self.prompt_mode = state.get("prompt_mode")
        return data

    async def _post(self, action: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return self._update(await self._api.request("POST", f"/v1/devices/{self._device}/{action}", body or {}))
        except AerohiveConnectionError:
            self._connected = False
            raise

    async def connect(self) -> None:
        await self._post("connect")

    async def close(self) -> None:
        if self._connected:
            try:
                await self._post("close")
            except AerohiveError:
                pass
        self._connected = False

    async def async_set_dialect(self, dialect: str) -> None:
        if dialect != self.dialect:
            await self._post("dialect", {"dialect": dialect})

    async def run(
        self,
        command: str,
        *,
        timeout: float | None = None,
        confirm: bool = False,
        retry: bool = True,
        check: bool = False,
        keep_mode: bool = False,
        hide: tuple[str, ...] | list[str] = (),
    ) -> str:
        data = await self._post(
            "run",
            {"command": command, "timeout": timeout, "confirm": confirm, "retry": retry,
             "check": check, "keep_mode": keep_mode, "hide": [h for h in hide if h]},
        )  # fmt: skip
        return str(data.get("output", ""))

    async def run_many(self, commands: Sequence[str], *, check: bool = False) -> list[str]:
        return [await self.run(cmd, check=check) for cmd in commands]

    async def run_sequence(self, commands: Sequence[str], *, confirm: bool = True) -> list[str]:
        data = await self._post("sequence", {"commands": list(commands), "confirm": confirm})
        return [str(o) for o in data.get("outputs", [])]

    async def reboot(self, command: str = "reboot", *, save: bool = False) -> None:
        await self._post("reboot", {"command": command, "save": save})
        self._connected = False
