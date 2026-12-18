"""The gatekeeper's HTTPS service: Home Assistant asks, the gatekeeper checks, then runs.

Every request needs Home Assistant's token and must come from an allowed address. Every command is
checked by :mod:`policy` against the device's settings before anything reaches the device, and every
decision goes in the audit log. Device passwords never leave this machine, and secrets in device
output are hidden before it is sent back.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import ssl
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from aiohttp import web

from . import policy
from .config import Config, DeviceConfig
from .core import client as client_mod
from .core import commands

_LOGGER = logging.getLogger(__name__)

WINDOW = 3600.0
MAX_BODY = 64 * 1024
MAX_SEQUENCE = 400
MIN_TIMEOUT, MAX_TIMEOUT = 1.0, 300.0
FAILED_AUTH_LIMIT = 10  # wrong tokens from one address ...
FAILED_AUTH_WINDOW = 600.0  # ... within ten minutes ...
FAILED_AUTH_LOCKOUT = 900.0  # ... lock that address out for fifteen

ClientFactory = Callable[[DeviceConfig], Any]


class Refused(Exception):
    def __init__(self, kind: str, message: str, command: str | None = None, status: int = 403) -> None:
        super().__init__(message)
        self.kind = kind
        self.command = command
        self.status = status


class ChangeCounter:
    """Changes passed on to one device in the last hour."""

    def __init__(self) -> None:
        self._times: deque[float] = deque()

    def recent(self, now: float) -> int:
        while self._times and now - self._times[0] >= WINDOW:
            self._times.popleft()
        return len(self._times)

    def take(self, count: int, per_hour: int, now: float) -> None:
        if count <= 0:
            return
        recent = self.recent(now)
        if per_hour and recent + count > per_hour:
            wait = int((WINDOW - (now - self._times[0])) // 60) + 1 if self._times else 60
            raise Refused(
                "limit",
                f"{recent} changes in the last hour and this would make {recent + count}; the most allowed is "
                f"{per_hour} (max_changes_per_hour). Try again in about {wait} minutes",
                status=429,
            )
        self._times.extend([now] * count)


class Device:
    """One device's session, settings and change count."""

    def __init__(self, cfg: DeviceConfig, factory: ClientFactory) -> None:
        self.cfg = cfg
        self.client = factory(cfg)
        self.counter = ChangeCounter()
        if cfg.dialect:
            self.client.dialect = cfg.dialect

    @property
    def dialect(self) -> str:
        return self.cfg.dialect or self.client.dialect

    def state(self) -> dict[str, Any]:
        return {
            "connected": bool(self.client.connected),
            "hostname": getattr(self.client, "hostname", None),
            "dialect": self.dialect,
            "config_unsaved": getattr(self.client, "config_unsaved", None),
            "paging_disabled": bool(getattr(self.client, "paging_disabled", False)),
            "prompt_mode": getattr(self.client, "prompt_mode", None),
            "changes_in_last_hour": self.counter.recent(time.monotonic()),
        }

    def verdicts(self, cmds: list[str]) -> list[policy.Verdict]:
        if self.dialect not in policy.CHANGES:
            raise Refused("refused", f"this device answers as '{self.dialect}', which the gatekeeper doesn't manage yet")
        out = []
        for cmd in cmds:
            verdict = policy.check(self.dialect, cmd, self.cfg.allow, read_only=self.cfg.read_only)
            if not verdict.allowed:
                raise Refused("refused", verdict.reason, cmd)
            out.append(verdict)
        return out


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


def _hide(text: str, hide: list[str]) -> str:
    text = commands.redact(text or "")
    for value in hide:
        if value:
            text = text.replace(value, "***")
    return text


def _client_ip(request: web.Request) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address(request.remote or "")
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


class Gatekeeper:
    def __init__(self, config: Config, token_hash: str, factory: ClientFactory, audit: AuditLog | None = None) -> None:
        if len(token_hash) != 64:
            raise ValueError("the token file must hold a SHA-256 hash (run: aerohive-gatekeeper token)")
        self.config = config
        self._token_hash = bytes.fromhex(token_hash)
        self.devices = {dev_id: Device(cfg, factory) for dev_id, cfg in config.devices.items()}
        self.audit = audit or AuditLog(config.server.audit_log)
        self._failed: dict[str, deque[float]] = {}
        self._locked_until: dict[str, float] = {}

    # ------------------------------------------------------------------ access

    def _allowed_ip(self, ip: Any) -> bool:
        return ip is not None and any(ip in net for net in self.config.server.allowed_clients)

    def _check_token(self, request: web.Request) -> bool:
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        given = hashlib.sha256(header[7:].strip().encode()).digest()
        return hmac.compare_digest(given, self._token_hash)

    @web.middleware
    async def _guard(self, request: web.Request, handler: Callable[[web.Request], Any]) -> web.StreamResponse:
        ip = _client_ip(request)
        key = str(ip)
        now = time.monotonic()
        if not self._allowed_ip(ip):
            self.audit.write(client=key, path=request.path, allowed=False, reason="address not allowed")
            return web.json_response({"error": "forbidden", "message": "this address may not use the gatekeeper"}, status=403)
        if self._locked_until.get(key, 0) > now:
            return web.json_response({"error": "locked", "message": "too many wrong tokens; try again later"}, status=403)
        if not self._check_token(request):
            fails = self._failed.setdefault(key, deque())
            fails.append(now)
            while fails and now - fails[0] > FAILED_AUTH_WINDOW:
                fails.popleft()
            if len(fails) >= FAILED_AUTH_LIMIT:
                self._locked_until[key] = now + FAILED_AUTH_LOCKOUT
                fails.clear()
            self.audit.write(client=key, path=request.path, allowed=False, reason="wrong or missing token")
            return web.json_response({"error": "unauthorized", "message": "wrong or missing token"}, status=401)
        self._failed.pop(key, None)
        try:
            return await handler(request)
        except Refused as err:
            body = {"error": err.kind, "message": str(err)}
            if err.command is not None:
                body["command"] = err.command
            return web.json_response(body, status=err.status)

    # ------------------------------------------------------------------ helpers

    def _device(self, request: web.Request) -> Device:
        dev = self.devices.get(request.match_info["device"])
        if dev is None:
            raise Refused("not_found", "no such device", status=404)
        return dev

    @staticmethod
    async def _body(request: web.Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as err:
            raise Refused("bad_request", "the body must be JSON", status=400) from err
        if not isinstance(body, dict):
            raise Refused("bad_request", "the body must be a JSON object", status=400)
        return body

    @staticmethod
    def _hide_list(body: dict[str, Any]) -> list[str]:
        hide = body.get("hide", [])
        if not isinstance(hide, list) or not all(isinstance(h, str) for h in hide):
            raise Refused("bad_request", "hide must be a list of texts", status=400)
        return hide

    async def _call(self, dev: Device, coro: Any, command: str | None) -> Any:
        try:
            return await coro
        except client_mod.AerohiveAuthError as err:
            raise Refused("device_auth", f"the device refused the gatekeeper's login: {err}", command, 502) from err
        except client_mod.AerohiveCommandError as err:
            raise Refused("command", err.device_message, err.command, 422) from err
        except client_mod.AerohiveConnectionError as err:
            raise Refused("connection", str(err), command, 502) from err
        except client_mod.AerohiveError as err:
            raise Refused("connection", str(err), command, 502) from err

    def _log(self, request: web.Request, dev: Device, action: str, cmds: list[str], hide: list[str], **extra: Any) -> None:
        self.audit.write(
            client=str(_client_ip(request)), device=dev.cfg.id, action=action,
            commands=[_hide(c, hide) for c in cmds], **extra,
        )  # fmt: skip

    def _take_changes(self, dev: Device, verdicts: list[policy.Verdict]) -> None:
        count = sum(1 for v in verdicts if v.kind in ("change", "restart"))
        dev.counter.take(count, dev.cfg.max_changes_per_hour, time.monotonic())

    # ------------------------------------------------------------------ endpoints

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def list_devices(self, request: web.Request) -> web.Response:
        return web.json_response({"devices": [d.cfg.public() | {"state": d.state()} for d in self.devices.values()]})

    async def connect(self, request: web.Request) -> web.Response:
        dev = self._device(request)
        await self._call(dev, dev.client.connect(), None)
        if dev.cfg.dialect and dev.client.dialect != dev.cfg.dialect:
            await dev.client.async_set_dialect(dev.cfg.dialect)
        return web.json_response({"state": dev.state()})

    async def close(self, request: web.Request) -> web.Response:
        dev = self._device(request)
        await self._call(dev, dev.client.close(), None)
        return web.json_response({"state": dev.state()})

    async def set_dialect(self, request: web.Request) -> web.Response:
        dev = self._device(request)
        body = await self._body(request)
        wanted = body.get("dialect")
        if wanted not in policy.CHANGES:
            raise Refused("refused", "the gatekeeper only manages hiveos, exos and switch devices")
        if dev.cfg.dialect and wanted != dev.cfg.dialect:
            raise Refused("refused", f"this device is set to '{dev.cfg.dialect}' on the gatekeeper")
        await self._call(dev, dev.client.async_set_dialect(wanted), None)
        return web.json_response({"state": dev.state()})

    async def run(self, request: web.Request) -> web.Response:
        dev = self._device(request)
        body = await self._body(request)
        command = body.get("command")
        hide = self._hide_list(body)
        if not isinstance(command, str):
            raise Refused("bad_request", "command must be a text", status=400)
        timeout = body.get("timeout")
        if timeout is not None:
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                raise Refused("bad_request", "timeout must be a number", status=400)
            timeout = min(max(float(timeout), MIN_TIMEOUT), MAX_TIMEOUT)
        try:
            verdicts = dev.verdicts([command])
            self._take_changes(dev, verdicts)
        except Refused as err:
            self._log(request, dev, "run", [command], hide, allowed=False, reason=str(err))
            raise
        verdict = verdicts[0]
        self._log(request, dev, "run", [command], hide, allowed=True, kind=verdict.kind, category=verdict.category)
        output = await self._call(
            dev,
            dev.client.run(
                command.strip(), timeout=timeout, confirm=bool(body.get("confirm", False)),
                retry=bool(body.get("retry", True)) and verdict.kind == "read", check=bool(body.get("check", False)),
                keep_mode=bool(body.get("keep_mode", False)), hide=tuple(hide),
            ),
            command,
        )  # fmt: skip
        return web.json_response({"output": _hide(output, hide), "state": dev.state()})

    async def sequence(self, request: web.Request) -> web.Response:
        dev = self._device(request)
        body = await self._body(request)
        cmds = body.get("commands")
        hide = self._hide_list(body)
        if not isinstance(cmds, list) or not cmds or len(cmds) > MAX_SEQUENCE or not all(isinstance(c, str) for c in cmds):
            raise Refused("bad_request", f"commands must be a list of 1 to {MAX_SEQUENCE} texts", status=400)
        try:  # all or nothing: one refused command stops the whole block before any of it is sent
            verdicts = dev.verdicts(cmds)
            self._take_changes(dev, verdicts)
        except Refused as err:
            self._log(request, dev, "sequence", cmds, hide, allowed=False, reason=str(err), refused_command=err.command and _hide(err.command, hide))
            raise
        self._log(request, dev, "sequence", cmds, hide, allowed=True)
        outputs = await self._call(dev, dev.client.run_sequence([c.strip() for c in cmds], confirm=bool(body.get("confirm", True))), None)
        return web.json_response({"outputs": [_hide(o, hide) for o in outputs], "state": dev.state()})

    async def reboot(self, request: web.Request) -> web.Response:
        dev = self._device(request)
        body = await self._body(request)
        command = body.get("command", "reboot")
        if not isinstance(command, str):
            raise Refused("bad_request", "command must be a text", status=400)
        verdict = policy.check_reboot(dev.dialect, command, dev.cfg.allow, read_only=dev.cfg.read_only)
        try:
            if not verdict.allowed:
                raise Refused("refused", verdict.reason, command)
            self._take_changes(dev, [verdict])
        except Refused as err:
            self._log(request, dev, "reboot", [command], [], allowed=False, reason=str(err))
            raise
        self._log(request, dev, "reboot", [command], [], allowed=True)
        await self._call(dev, dev.client.reboot(command.strip(), save=bool(body.get("save", False))), command)
        return web.json_response({"state": dev.state()})

    # ------------------------------------------------------------------ app

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._guard], client_max_size=MAX_BODY)
        app.router.add_get("/v1/health", self.health)
        app.router.add_get("/v1/devices", self.list_devices)
        for name, handler in (
            ("connect", self.connect), ("close", self.close), ("dialect", self.set_dialect),
            ("run", self.run), ("sequence", self.sequence), ("reboot", self.reboot),
        ):  # fmt: skip
            app.router.add_post(f"/v1/devices/{{device}}/{name}", handler)
        app.on_shutdown.append(self._shutdown)
        return app

    async def _shutdown(self, app: web.Application) -> None:
        await asyncio.gather(*(d.client.close() for d in self.devices.values()), return_exceptions=True)


def tls_context(cert_file: os.PathLike[str], key_file: os.PathLike[str]) -> ssl.SSLContext:
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert_file, key_file)
    return ctx


def ssh_client_factory(known_hosts: os.PathLike[str]) -> ClientFactory:
    """Real device sessions: host keys must be in the gatekeeper's known_hosts file."""
    import asyncssh

    def factory(cfg: DeviceConfig) -> Any:
        key = asyncssh.read_private_key(cfg.key_file) if cfg.key_file else None
        return client_mod.AerohiveClient(cfg.host, cfg.port, cfg.username, cfg.password, client_key=key, known_hosts=str(known_hosts))

    return factory
