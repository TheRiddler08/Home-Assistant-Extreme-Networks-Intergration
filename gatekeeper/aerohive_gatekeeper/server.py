"""The gatekeeper's service: Home Assistant asks, the gatekeeper checks, then runs.

Built for the case that matters most: someone has taken over Home Assistant. Such a person can make
Home Assistant send anything it can send, so what stops them is here, on a machine they can't log
in to or reconfigure:

* only commands of the exact shapes the integration builds, of the kinds the owner allowed for each
  device in config.toml (deny by default; firewall, NAT, port forwarding, logins, management
  settings, firmware and resets never);
* each device's kind of CLI is fixed in config.toml, and on SR switches a block is followed mode by
  mode, so no command can mean something other than what was checked;
* the kinds the owner listed under ``approve`` wait until the owner approves them on this machine
  over SSH (``aerohive-gatekeeper approve ID``); nothing Home Assistant sends can approve;
* limits Home Assistant can't change: requests per minute, requests at once, one request at a time
  per device, changes per minute and per hour per device, approvals waiting at once;
* every decision goes in the audit log and, when ``[alerts]`` is set, to the owner's alert device;
* device passwords never leave this machine, and secrets in device output are hidden.

The link from Home Assistant is plain HTTP on the local network, accepted only from the addresses
in ``allowed_clients`` (and the machine's firewall); the sessions to the devices are SSH.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import os
import secrets
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aiohttp import ClientSession, ClientTimeout, web

from . import __version__, policy
from .config import AlertConfig, Config, DeviceConfig
from .core import client as client_mod
from .core import commands

_LOGGER = logging.getLogger(__name__)

HOUR = 3600.0
MINUTE = 60.0
MAX_BODY = 64 * 1024
MAX_SEQUENCE = 400
MIN_TIMEOUT, MAX_TIMEOUT = 1.0, 300.0
DEVICE_WAIT = 60.0  # how long a request waits for another one on the same device
REFUSED_ALERT_REPEAT = 60.0  # the same refusal alert at most once a minute
STARTED = time.time()

ClientFactory = Callable[[DeviceConfig], Any]


class Refused(Exception):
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

    def recent(self, now: float) -> int:
        return self.hour.recent(now)

    def take(self, count: int, per_hour: int, now: float, per_minute: int = 0) -> None:
        if count <= 0:
            return
        if per_minute and count > per_minute:
            raise Refused(
                "limit",
                f"this asks for {count} changes at once; the most allowed in a minute is {per_minute} (max_changes_per_minute)",
                status=429,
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


class Device:
    """One device's session, settings, change count and lock (one request at a time)."""

    def __init__(self, cfg: DeviceConfig, factory: ClientFactory) -> None:
        self.cfg = cfg
        self.client = factory(cfg)
        self.counter = ChangeCounter()
        self.lock = asyncio.Lock()
        self.client.dialect = cfg.dialect

    @property
    def dialect(self) -> str:
        return self.cfg.dialect

    def state(self) -> dict[str, Any]:
        now = time.monotonic()
        return {
            "connected": bool(self.client.connected),
            "hostname": getattr(self.client, "hostname", None),
            "dialect": self.dialect,
            "config_unsaved": getattr(self.client, "config_unsaved", None),
            "paging_disabled": bool(getattr(self.client, "paging_disabled", False)),
            "prompt_mode": getattr(self.client, "prompt_mode", None),
            "changes_in_last_hour": self.counter.recent(now),
            "changes_in_last_minute": self.counter.minute.recent(now),
        }

    def verdicts(self, cmds: list[str], *, single: bool = False) -> list[policy.Verdict]:
        """Check commands; ``single`` is a command sent on its own, outside a block."""
        out = policy.check_sequence(self.dialect, cmds, self.cfg.allow, read_only=self.cfg.read_only)
        for cmd, verdict in zip(cmds, out, strict=True):
            if not verdict.allowed:
                raise Refused("refused", verdict.reason, cmd)
            if single and self.dialect == policy.DIALECT_SWITCH and verdict.kind in ("navigation", "change"):
                # On an SR switch a change on its own would land in whatever mode the session is in.
                raise Refused("refused", "on this switch, changes are only passed on as a whole block", cmd)
        return out

    def needs_approval(self, verdicts: list[policy.Verdict]) -> list[str]:
        return sorted({v.category for v in verdicts if v.category and v.category in self.cfg.approve and v.kind in ("change", "restart")})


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

    def send(self, event: str, message: str, *, device: Device | None = None, commands: list[str] | None = None,
             approval: str | None = None, repeat_key: str | None = None) -> None:  # fmt: skip
        if not self.cfg.url or event not in self.cfg.events:
            return
        if repeat_key is not None:
            now = time.monotonic()
            if now - self._last.get(repeat_key, -REFUSED_ALERT_REPEAT) < REFUSED_ALERT_REPEAT:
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
    def __init__(self, config: Config, factory: ClientFactory, audit: AuditLog | None = None) -> None:
        self.config = config
        self.devices = {dev_id: Device(cfg, factory) for dev_id, cfg in config.devices.items()}
        self.audit = audit or AuditLog(config.server.audit_log)
        srv = config.server
        self.approvals = Approvals(srv.pending_dir, srv.approvals_dir, srv.approval_timeout, srv.max_waiting_approvals)
        self.alerts = Alerts(config.alerts)
        self.requests = RateWindow(MINUTE)
        self.in_flight = 0

    # ------------------------------------------------------------------ access

    def _allowed_ip(self, ip: Any) -> bool:
        return ip is not None and any(ip in net for net in self.config.server.allowed_clients)

    @web.middleware
    async def _guard(self, request: web.Request, handler: Callable[[web.Request], Any]) -> web.StreamResponse:
        ip = _client_ip(request)
        if not self._allowed_ip(ip):
            self.audit.write(client=str(ip), path=request.path, allowed=False, reason="address not allowed")
            self.alerts.send("blocked", f"a request from {ip}, which isn't Home Assistant, was turned away", repeat_key=f"blocked:{ip}")
            return web.json_response({"error": "forbidden", "message": "this address may not use the gatekeeper"}, status=403)
        now = time.monotonic()
        limit = self.config.server.max_requests_per_minute
        if not self.requests.room(1, limit, now):
            self.alerts.send("refused", f"more than {limit} requests in a minute; the extra ones are refused", repeat_key="rate")
            return web.json_response({"error": "limit", "message": f"more than {limit} requests in a minute (max_requests_per_minute)"}, status=429)
        self.requests.add(1, now)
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

    @contextlib.asynccontextmanager
    async def _turn(self, dev: Device):
        """One request at a time per device, and at most max_in_flight across all of them."""
        if self.in_flight >= self.config.server.max_in_flight:
            raise Refused("busy", f"{self.in_flight} requests are already running (max_in_flight); try again shortly", status=429)
        self.in_flight += 1
        try:
            try:
                await asyncio.wait_for(dev.lock.acquire(), DEVICE_WAIT)
            except TimeoutError as err:
                raise Refused("busy", "another request on this device is still running", status=429) from err
            try:
                yield
            finally:
                dev.lock.release()
        finally:
            self.in_flight -= 1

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
        self.audit.write(client=str(_client_ip(request)), device=dev.cfg.id, action=action, commands=[_hide(c, hide) for c in cmds], **extra)

    def _refused(self, request: web.Request, dev: Device, action: str, cmds: list[str], hide: list[str], err: Refused) -> None:
        refused = err.command and _hide(err.command, hide)
        self._log(request, dev, action, cmds, hide, allowed=False, reason=str(err), refused_command=refused)
        self.alerts.send(
            "refused", f"{err}. If you didn't do this in Home Assistant, someone else may be using it",
            device=dev, commands=[refused or _hide(cmds[0] if cmds else "", hide)], repeat_key=f"refused:{dev.cfg.id}:{err.kind}:{refused}",
        )  # fmt: skip

    async def _gate(self, request: web.Request, dev: Device, action: str, cmds: list[str], hide: list[str], verdicts: list[policy.Verdict]) -> str | None:
        """The owner's approval where the device asks for it, then the change limits."""
        approval_id = None
        kinds = dev.needs_approval(verdicts)
        shown = [_hide(c, hide) for c in cmds]
        if kinds:
            def tell(aid: str) -> None:
                self._log(request, dev, action, cmds, hide, allowed=None, waiting_for_approval=aid, kinds=kinds)
                self.alerts.send(
                    "approval",
                    f"Home Assistant wants a change of the kind {', '.join(kinds)}. Approve: sudo aerohive-gatekeeper approve {aid}  "
                    f"Refuse: sudo aerohive-gatekeeper deny {aid}",
                    device=dev, commands=shown, approval=aid,
                )  # fmt: skip

            approval_id = await self.approvals.wait(
                {"device": dev.cfg.id, "device_name": dev.cfg.name, "action": action, "kinds": kinds,
                 "commands": shown, "client": str(_client_ip(request))},
                tell,
            )  # fmt: skip
        count = sum(1 for v in verdicts if v.kind in ("change", "restart"))
        dev.counter.take(count, dev.cfg.max_changes_per_hour, time.monotonic(), dev.cfg.max_changes_per_minute)
        return approval_id

    def _announce(self, dev: Device, verdicts: list[policy.Verdict], cmds: list[str], hide: list[str], approval: str | None) -> None:
        kinds = {v.kind for v in verdicts}
        shown = [_hide(c, hide) for c, v in zip(cmds, verdicts, strict=True) if v.kind != "navigation"]
        if "restart" in kinds:
            self.alerts.send("restarts", "restarting the device", device=dev, commands=shown, approval=approval)
        elif kinds & {"change", "save"}:
            self.alerts.send("changes", f"{sum(1 for v in verdicts if v.kind == 'change')} change(s) passed on", device=dev, commands=shown, approval=approval)
        else:
            self.alerts.send("reads", "read", device=dev, commands=shown)

    # ------------------------------------------------------------------ endpoints

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def list_devices(self, request: web.Request) -> web.Response:
        return web.json_response({"devices": [d.cfg.public() | {"state": d.state()} for d in self.devices.values()]})

    async def connect(self, request: web.Request) -> web.Response:
        dev = self._device(request)
        async with self._turn(dev):
            await self._call(dev, dev.client.connect(), None)
            if dev.client.dialect != dev.cfg.dialect:
                await dev.client.async_set_dialect(dev.cfg.dialect)
        return web.json_response({"state": dev.state()})

    async def close(self, request: web.Request) -> web.Response:
        dev = self._device(request)
        async with self._turn(dev):
            await self._call(dev, dev.client.close(), None)
        return web.json_response({"state": dev.state()})

    async def set_dialect(self, request: web.Request) -> web.Response:
        dev = self._device(request)
        body = await self._body(request)
        if body.get("dialect") != dev.cfg.dialect:
            raise Refused("refused", f"this device is set to '{dev.cfg.dialect}' on the gatekeeper, and only its owner can change that")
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
            verdicts = dev.verdicts([command], single=True)
            approval = await self._gate(request, dev, "run", [command], hide, verdicts)
        except Refused as err:
            self._refused(request, dev, "run", [command], hide, err)
            raise
        verdict = verdicts[0]
        self._log(request, dev, "run", [command], hide, allowed=True, kind=verdict.kind, category=verdict.category, approval=approval)
        self._announce(dev, verdicts, [command], hide, approval)
        async with self._turn(dev):
            output = await self._call(
                dev,
                dev.client.run(
                    command.strip(), timeout=timeout, confirm=bool(body.get("confirm", False)),
                    retry=bool(body.get("retry", True)) and verdict.kind == "read", check=bool(body.get("check", False)),
                    keep_mode=False, hide=tuple(hide),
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
            approval = await self._gate(request, dev, "sequence", cmds, hide, verdicts)
        except Refused as err:
            self._refused(request, dev, "sequence", cmds, hide, err)
            raise
        self._log(request, dev, "sequence", cmds, hide, allowed=True, approval=approval)
        self._announce(dev, verdicts, cmds, hide, approval)
        async with self._turn(dev):
            if dev.dialect == policy.DIALECT_SWITCH and dev.client.connected:
                # Start from privileged mode, where the block was checked from.
                await self._call(dev, dev.client.run_sequence([]), None)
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
            approval = await self._gate(request, dev, "reboot", [command], [], [verdict])
        except Refused as err:
            self._refused(request, dev, "reboot", [command], [], err)
            raise
        self._log(request, dev, "reboot", [command], [], allowed=True, approval=approval)
        self._announce(dev, [verdict], [command], [], approval)
        async with self._turn(dev):
            await self._call(dev, dev.client.reboot(command.strip(), save=bool(body.get("save", False))), command)
        return web.json_response({"state": dev.state()})

    # ------------------------------------------------------------------ diagnostics (read only)

    def status(self) -> dict[str, Any]:
        srv = self.config.server
        return {
            "version": __version__,
            "up_since": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(STARTED)),
            "home_assistant": [str(n) for n in srv.allowed_clients],
            "limits": {
                "requests_per_minute": srv.max_requests_per_minute, "requests_at_once": srv.max_in_flight,
                "approval_timeout_seconds": srv.approval_timeout, "approvals_waiting_at_once": srv.max_waiting_approvals,
            },
            "requests_in_last_minute": self.requests.recent(time.monotonic()),
            "running_now": self.in_flight,
            "devices": [d.cfg.public() | {"state": d.state()} for d in self.devices.values()],
            "waiting_for_approval": list(self.approvals.waiting.values()),
            "alerts": {"to": _shown_url(self.config.alerts.url), "events": sorted(self.config.alerts.events),
                       "sent": self.alerts.sent, "failed": self.alerts.failed, "last_error": self.alerts.last_error},
            "recent": self.audit.tail(100),
        }  # fmt: skip

    async def diag_json(self, request: web.Request) -> web.Response:
        return web.json_response(self.status())

    async def diag_page(self, request: web.Request) -> web.Response:
        from .diagnostics import render

        return web.Response(text=render(self.status()), content_type="text/html", headers=_PAGE_HEADERS)

    def diagnostics_app(self) -> web.Application:
        """The diagnostics page: read only, served on 127.0.0.1 for Caddy, which asks for the password."""
        app = web.Application(client_max_size=1024)
        app.router.add_get("/", self.diag_page)
        app.router.add_get("/status.json", self.diag_json)
        return app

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


_PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def _shown_url(url: str | None) -> str | None:
    if not url:
        return None
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname}{':' + str(parts.port) if parts.port else ''}"


def ssh_client_factory(known_hosts: os.PathLike[str]) -> ClientFactory:
    """Real device sessions: host keys must be in the gatekeeper's known_hosts file."""
    import asyncssh

    def factory(cfg: DeviceConfig) -> Any:
        key = asyncssh.read_private_key(cfg.key_file) if cfg.key_file else None
        return client_mod.AerohiveClient(cfg.host, cfg.port, cfg.username, cfg.password, client_key=key, known_hosts=str(known_hosts))

    return factory

