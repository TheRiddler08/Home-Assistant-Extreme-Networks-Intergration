"""The gatekeeper itself: every request from Home Assistant goes through one pipeline.

Built for the case that matters most: someone has taken over Home Assistant and makes it send
anything it can send. What stops them is here, on a machine they can't log in to or reconfigure.
Each request that reaches a device passes, in this order:

1. **the rules** (:mod:`.policy`): only commands of the exact shapes the integration builds, of the
   kinds the owner allowed for that device; firewall, NAT, port forwards, logins, management
   settings, firmware and resets never. Each device's kind of CLI is fixed in config.toml, and on
   SR switches a block is followed mode by mode;
2. **the owner's approval** for the kinds listed under ``approve``, given over SSH on this machine;
3. **the change limits** per minute and per hour for that device;
4. **the audit log and the alert device**, before anything is sent;
5. **the turn**: at most ``max_in_flight`` requests at once, one at a time per device.

A refusal at any step is logged and alerted, and nothing of the request reaches the device.
Requests per minute and the allowed addresses are checked before this, in :mod:`.api`.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import __version__, policy
from .alerts import Alerts, shown_url
from .approvals import Approvals
from .audit import AuditLog, hide
from .config import Config, DeviceConfig
from .core import client as client_mod
from .limits import MINUTE, ChangeCounter, RateWindow, Refused, Turns

MAX_SEQUENCE = 400
MIN_TIMEOUT, MAX_TIMEOUT = 1.0, 300.0
STARTED = time.time()

ClientFactory = Callable[[DeviceConfig], Any]

# What a request does on the device. "reboot" is checked as a restart, the others command by command.
ACTIONS = ("run", "sequence", "reboot")


@dataclass
class Request:
    """One thing Home Assistant asks for on one device."""

    device: str
    action: str
    commands: list[str]
    hide: list[str] = field(default_factory=list)
    client: str = ""
    timeout: float | None = None
    confirm: bool = False
    check: bool = False
    retry: bool = True
    save: bool = False
    reads_only: bool = False  # from a read-only address (``readers``): anything but a read is refused


class Device:
    """One device: its settings, its SSH session, its change count and its lock."""

    def __init__(self, cfg: DeviceConfig, factory: ClientFactory) -> None:
        self.cfg = cfg
        self.client = factory(cfg)
        self.client.dialect = cfg.dialect
        self.counter = ChangeCounter()
        self.lock = asyncio.Lock()

    def state(self) -> dict[str, Any]:
        now = time.monotonic()
        return {
            "connected": bool(self.client.connected),
            "hostname": getattr(self.client, "hostname", None),
            "dialect": self.cfg.dialect,
            "config_unsaved": getattr(self.client, "config_unsaved", None),
            "paging_disabled": bool(getattr(self.client, "paging_disabled", False)),
            "prompt_mode": getattr(self.client, "prompt_mode", None),
            "changes_in_last_hour": self.counter.hour.recent(now),
            "changes_in_last_minute": self.counter.minute.recent(now),
        }

    def check(self, req: Request) -> list[policy.Verdict]:
        """The rules for this request; raises Refused for the first command they don't pass."""
        cfg = self.cfg
        if req.action == "reboot":
            verdicts = [policy.check_reboot(cfg.dialect, req.commands[0], cfg.allow, read_only=cfg.read_only)]
        else:
            verdicts = policy.check_sequence(cfg.dialect, req.commands, cfg.allow, read_only=cfg.read_only)
        for cmd, verdict in zip(req.commands, verdicts, strict=True):
            if req.reads_only and verdict.kind != "read":
                raise Refused("refused", "this address may only read (show commands)", cmd)
            if not verdict.allowed:
                raise Refused("refused", verdict.reason, cmd)
            if req.action == "run" and cfg.dialect == policy.DIALECT_SWITCH and verdict.kind in ("navigation", "change"):
                # On its own, a switch change would land in whatever mode the session happens to be in.
                raise Refused("refused", "on this switch, changes are only passed on as a whole block", cmd)
        return verdicts

    def approval_kinds(self, verdicts: list[policy.Verdict]) -> list[str]:
        return sorted({v.category for v in verdicts if v.category in self.cfg.approve and v.kind in ("change", "restart")})


class Gatekeeper:
    def __init__(self, config: Config, factory: ClientFactory, audit: AuditLog | None = None) -> None:
        srv = config.server
        self.config = config
        self.devices = {dev_id: Device(cfg, factory) for dev_id, cfg in config.devices.items()}
        self.audit = audit or AuditLog(srv.audit_log)
        self.approvals = Approvals(srv.pending_dir, srv.approvals_dir, srv.approval_timeout, srv.max_waiting_approvals)
        self.alerts = Alerts(config.alerts)
        self.turns = Turns(srv.max_in_flight)
        self.requests = RateWindow(MINUTE)
        self.reader_requests = RateWindow(MINUTE)

    def device(self, dev_id: str) -> Device:
        dev = self.devices.get(dev_id)
        if dev is None:
            raise Refused("not_found", "no such device", status=404)
        return dev

    # ------------------------------------------------------------------ the pipeline

    async def execute(self, req: Request) -> dict[str, Any]:
        """Check, approve, count, log and alert, then run ``req`` on its device."""
        dev = self.device(req.device)
        if req.action not in ACTIONS:
            raise Refused("bad_request", "unknown action", status=400)
        if not req.commands or len(req.commands) > MAX_SEQUENCE or (req.action != "sequence" and len(req.commands) != 1):
            raise Refused("bad_request", f"give 1 command, or 1 to {MAX_SEQUENCE} in a sequence", status=400)
        shown = [hide(c, req.hide) for c in req.commands]
        try:
            verdicts = dev.check(req)
            approval = await self._approve(req, dev, verdicts, shown)
            changes = sum(1 for v in verdicts if v.kind in ("change", "restart"))
            dev.counter.take(changes, dev.cfg.max_changes_per_minute, dev.cfg.max_changes_per_hour, time.monotonic())
        except Refused as err:
            self._refused(req, dev, shown, err)
            raise
        self._passed(req, dev, verdicts, shown, approval)
        async with self.turns.take(dev.lock):
            return await self._run(req, dev, verdicts)

    async def _approve(self, req: Request, dev: Device, verdicts: list[policy.Verdict], shown: list[str]) -> str | None:
        kinds = dev.approval_kinds(verdicts)
        if not kinds:
            return None

        def waiting(approval_id: str) -> None:
            self._log(req, dev, shown, allowed=None, waiting_for_approval=approval_id, kinds=kinds)
            self.alerts.send(
                "approval",
                f"Home Assistant wants a change of the kind {', '.join(kinds)}. Approve: sudo aerohive-gatekeeper approve {approval_id}  "
                f"Refuse: sudo aerohive-gatekeeper deny {approval_id}",
                device=dev, commands=shown, approval=approval_id,
            )  # fmt: skip

        entry = {"device": dev.cfg.id, "device_name": dev.cfg.name, "action": req.action, "kinds": kinds, "commands": shown, "client": req.client}
        return await self.approvals.wait(entry, waiting)

    async def _run(self, req: Request, dev: Device, verdicts: list[policy.Verdict]) -> dict[str, Any]:
        client = dev.client
        if req.action == "reboot":
            await self._call(client.reboot(req.commands[0].strip(), save=req.save), req.commands[0])
            return {"state": dev.state()}
        if req.action == "sequence":
            if dev.cfg.dialect == policy.DIALECT_SWITCH and client.connected:
                await self._call(client.run_sequence([]), None)  # start from privileged mode, where the block was checked from
            outputs = await self._call(client.run_sequence([c.strip() for c in req.commands], confirm=req.confirm), None)
            return {"outputs": [hide(o, req.hide) for o in outputs], "state": dev.state()}
        timeout = None if req.timeout is None else min(max(req.timeout, MIN_TIMEOUT), MAX_TIMEOUT)
        output = await self._call(
            client.run(
                req.commands[0].strip(), timeout=timeout, confirm=req.confirm, check=req.check, hide=tuple(req.hide),
                retry=req.retry and verdicts[0].kind == "read", keep_mode=False,
            ),
            req.commands[0],
        )  # fmt: skip
        return {"output": hide(output, req.hide), "state": dev.state()}

    async def connect(self, dev_id: str) -> dict[str, Any]:
        dev = self.device(dev_id)
        async with self.turns.take(dev.lock):
            await self._call(dev.client.connect(), None)
            if dev.client.dialect != dev.cfg.dialect:
                await dev.client.async_set_dialect(dev.cfg.dialect)
        return {"state": dev.state()}

    async def close(self, dev_id: str) -> dict[str, Any]:
        dev = self.device(dev_id)
        async with self.turns.take(dev.lock):
            await self._call(dev.client.close(), None)
        return {"state": dev.state()}

    def confirm_dialect(self, dev_id: str, dialect: Any) -> dict[str, Any]:
        dev = self.device(dev_id)
        if dialect != dev.cfg.dialect:
            raise Refused("refused", f"this device is set to '{dev.cfg.dialect}' on the gatekeeper, and only its owner can change that")
        return {"state": dev.state()}

    async def close_all(self) -> None:
        await asyncio.gather(*(d.client.close() for d in self.devices.values()), return_exceptions=True)

    @staticmethod
    async def _call(coro: Any, command: str | None) -> Any:
        try:
            return await coro
        except client_mod.AerohiveAuthError as err:
            raise Refused("device_auth", f"the device refused the gatekeeper's login: {err}", command, 502) from err
        except client_mod.AerohiveCommandError as err:
            raise Refused("command", err.device_message, err.command, 422) from err
        except client_mod.AerohiveError as err:
            raise Refused("connection", str(err), command, 502) from err

    # ------------------------------------------------------------------ what the owner sees

    def _log(self, req: Request, dev: Device, shown: list[str], **extra: Any) -> None:
        self.audit.write(client=req.client, device=dev.cfg.id, action=req.action, commands=shown, **extra)

    def _refused(self, req: Request, dev: Device, shown: list[str], err: Refused) -> None:
        refused = hide(err.command, req.hide) if err.command else None
        self._log(req, dev, shown, allowed=False, reason=str(err), refused_command=refused)
        self.alerts.send(
            "refused", f"{err}. If you didn't do this in Home Assistant, someone else may be using it",
            device=dev, commands=[refused or shown[0]], repeat_key=f"refused:{dev.cfg.id}:{err.kind}:{refused}",
        )  # fmt: skip

    def _passed(self, req: Request, dev: Device, verdicts: list[policy.Verdict], shown: list[str], approval: str | None) -> None:
        extra = {"kind": verdicts[0].kind, "category": verdicts[0].category} if req.action == "run" else {}
        self._log(req, dev, shown, allowed=True, approval=approval, **extra)
        kinds = {v.kind for v in verdicts}
        sent = [c for c, v in zip(shown, verdicts, strict=True) if v.kind != "navigation"]
        if "restart" in kinds:
            self.alerts.send("restarts", "restarting the device", device=dev, commands=sent, approval=approval)
        elif kinds & {"change", "save"}:
            count = sum(1 for v in verdicts if v.kind == "change")
            self.alerts.send("changes", f"{count} change(s) passed on", device=dev, commands=sent, approval=approval)
        else:
            self.alerts.send("reads", "read", device=dev, commands=sent)

    def blocked(self, client: str, path: str, reader: bool = False) -> None:
        if reader:
            self.audit.write(client=client, path=path, allowed=False, reason="read-only address asked for more than a read")
            self.alerts.send("blocked", f"{client}, which may only read, asked for {path}; it was turned away", repeat_key=f"blocked:{client}")
            return
        self.audit.write(client=client, path=path, allowed=False, reason="address not allowed")
        self.alerts.send("blocked", f"a request from {client}, which isn't Home Assistant, was turned away", repeat_key=f"blocked:{client}")

    def status(self) -> dict[str, Any]:
        """Everything the diagnostics page shows. No passwords, user names or keys."""
        srv = self.config.server
        return {
            "version": __version__,
            "up_since": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(STARTED)),
            "home_assistant": [str(n) for n in srv.allowed_clients],
            "readers": [str(n) for n in srv.readers],
            "limits": {
                "requests_per_minute": srv.max_requests_per_minute, "requests_at_once": srv.max_in_flight,
                "approval_timeout_seconds": srv.approval_timeout, "approvals_waiting_at_once": srv.max_waiting_approvals,
            },
            "requests_in_last_minute": self.requests.recent(time.monotonic()),
            "running_now": self.turns.in_flight,
            "devices": [d.cfg.public() | {"state": d.state()} for d in self.devices.values()],
            "waiting_for_approval": list(self.approvals.waiting.values()),
            "alerts": {"to": shown_url(self.config.alerts.url), "events": sorted(self.config.alerts.events),
                       "sent": self.alerts.sent, "failed": self.alerts.failed, "last_error": self.alerts.last_error},
            "recent": self.audit.tail(100),
        }  # fmt: skip


def ssh_client_factory(known_hosts: os.PathLike[str]) -> ClientFactory:
    """Real device sessions: host keys must be in the gatekeeper's known_hosts file (serial consoles have none)."""
    import asyncssh

    def factory(cfg: DeviceConfig) -> Any:
        if cfg.serial_port:  # its console cable: no network, so no host key to check
            return client_mod.AerohiveClient(
                cfg.host, cfg.port, cfg.username, cfg.password or None, serial_port=cfg.serial_port, baudrate=cfg.baudrate
            )
        key = asyncssh.read_private_key(cfg.key_file) if cfg.key_file else None
        return client_mod.AerohiveClient(cfg.host, cfg.port, cfg.username, cfg.password, client_key=key, known_hosts=str(known_hosts))

    return factory
