"""The network plan in Home Assistant: storage, encrypted secrets, apply, expiring keys.

- The plan (networks, Wi-Fi, access rules, keys, device roles) is stored in
  ``.storage/aerohive_local.network_plan``.
- Wi-Fi passwords and per-device keys are stored encrypted (Fernet) in the
  same file, with the encryption key in a separate file
  (``.storage/aerohive_local.vault_key``, readable only by Home Assistant).
  They never appear in snapshots, entity states, events or logs.
- Applying sends each device its part: switches first (so VLANs exist on the
  trunks), then the router, then access points. OpenWrt devices roll back on
  their own if Home Assistant loses contact after the change.
- Keys that expire are removed and the affected devices updated, also after
  a restart (checked every minute).
"""

from __future__ import annotations

import asyncio
import copy
import ipaddress
import logging
import os
import re
import secrets as pysecrets
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from cryptography.fernet import Fernet, InvalidToken
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.components import persistent_notification
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import commands
from .client import AerohiveError
from . import netplan
from . import opnsense_setup
from . import power
from . import router_extras
from . import unifi_setup
from . import portal
from . import portal_server
from . import qr
from .const import CONF_DEVICE_TYPE, DEVICE_TYPE_OPNSENSE, DOMAIN
from .parsers import radio_band

if TYPE_CHECKING:
    from .coordinator import AerohiveCoordinator

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = f"{DOMAIN}.network_plan"
STORAGE_VERSION = 1
KEY_FILE = f"{DOMAIN}.vault_key"
DATA_PLAN = f"{DOMAIN}_network_plan"
SIGNAL_PLAN = f"{DOMAIN}_plan_changed"
EXPIRY_INTERVAL = timedelta(minutes=1)
PORTAL_INTERVAL = timedelta(seconds=15)
REQUEST_TTL = timedelta(hours=1)  # unanswered requests, and approved pages, are removed after this
EVENT_ONBOARDING = f"{DOMAIN}_onboarding_request"
EVENT_ROTATION = f"{DOMAIN}_key_rotation"
EVENT_UPS = f"{DOMAIN}_ups"  # power protection: on_battery / shutdown / power_back
AUDIT_LIMIT = 200
KEY_ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"

ROLE_ROUTER = "router"
ROLE_AP = "ap"
ROLE_SWITCH = "switch"
ROLE_NONE = "none"
_ORDER = {ROLE_SWITCH: 0, ROLE_ROUTER: 1, ROLE_AP: 2}


def generate_key(length: int = 12) -> str:
    return "".join(pysecrets.choice(KEY_ALPHABET) for _ in range(length))


def _inside(host: str, networks: Any) -> bool:
    """Is ``host`` in one of these 'address/prefix' networks?"""
    for value in networks:
        try:
            if value and ipaddress.ip_address(host) in ipaddress.ip_interface(value).network:
                return True
        except ValueError:
            continue
    return False


def _coordinators(hass: HomeAssistant) -> list[AerohiveCoordinator]:
    from .coordinator import AerohiveCoordinator  # noqa: PLC0415 - avoid an import cycle

    return [
        entry.runtime_data
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED and isinstance(getattr(entry, "runtime_data", None), AerohiveCoordinator)
    ]


def radio_bands(coordinator: AerohiveCoordinator) -> dict[str, str | None]:
    data = coordinator.data
    result: dict[str, str | None] = {}
    for radio in data.radio_names():
        iface = data.interfaces.get(radio)
        result[radio] = radio_band(iface.radio_profile if iface else None, iface.channel if iface else None)
    return result


class PlanManager:
    """Holds the plan and applies it."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY, private=True)
        self.plan: dict[str, Any] = netplan.empty_plan()
        self.applied: dict[str, Any] | None = None  # the plan as last applied
        self.applied_at: str | None = None
        self._secrets: dict[str, str] = {}  # ref -> Fernet token
        self.managed: dict[str, dict[str, list[str]]] = {}  # entry_id -> {"ssids"/"vlans": [...]}
        self.audit: list[dict[str, Any]] = []
        self.last_results: list[dict[str, Any]] = []
        self.needs_apply: set[str] = set()  # devices whose key update failed (retried every minute)
        self._fernet: Fernet | None = None
        self._lock = asyncio.Lock()
        self._unsub = None
        self._unsub_portal = None
        self.requests: dict[str, dict[str, Any]] = {}  # onboarding requests seen on the router
        self.portal_error: str | None = None
        self.portal_pages: dict[str, str] = {}  # request id -> approved page (HA-served portal; memory only)
        self._portal_server: portal_server.PortalServer | None = None
        self.power_state: dict[str, Any] = {"state": "ok", "why": "", "since": None, "steps": []}
        self._power_unsub: Any = None
        self._power_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ storage

    def _load_key(self) -> bytes:
        path = self.hass.config.path(".storage", KEY_FILE)
        if os.path.exists(path):
            with open(path, "rb") as file:
                return file.read().strip()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        key = Fernet.generate_key()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as file:
            file.write(key)
        return key

    async def async_load(self) -> None:
        self._fernet = Fernet(await self.hass.async_add_executor_job(self._load_key))
        stored = await self._store.async_load() or {}
        self.plan = netplan.normalize(stored.get("plan"))
        self.applied = netplan.normalize(stored["applied"]) if stored.get("applied") else None
        self.applied_at = stored.get("applied_at")
        self._secrets = dict(stored.get("secrets") or {})
        self.managed = dict(stored.get("managed") or {})
        self.audit = list(stored.get("audit") or [])[-AUDIT_LIMIT:]
        self.needs_apply = set(stored.get("needs_apply") or [])
        self.requests = dict(stored.get("requests") or {})
        self._unsub = async_track_time_interval(self.hass, self._async_tick, EXPIRY_INTERVAL)
        self._unsub_portal = async_track_time_interval(self.hass, self._async_portal_tick, PORTAL_INTERVAL)
        self.power_state = dict(stored.get("power_state") or self.power_state)
        self._power_watch()

    @callback
    def async_unload(self) -> None:
        if self._power_unsub:
            self._power_unsub()
            self._power_unsub = None
        if self._unsub:
            self._unsub()
            self._unsub = None
        if self._unsub_portal:
            self._unsub_portal()
            self._unsub_portal = None
        if self._portal_server is not None:
            self.hass.async_create_task(self._portal_server.async_stop())
            self._portal_server = None

    async def _async_save(self) -> None:
        await self._store.async_save(
            {
                "plan": self.plan,
                "applied": self.applied,
                "applied_at": self.applied_at,
                "secrets": self._secrets,
                "managed": self.managed,
                "audit": self.audit[-AUDIT_LIMIT:],
                "needs_apply": sorted(self.needs_apply),
                "requests": self.requests,
                "power_state": self.power_state,
            }
        )
        async_dispatcher_send(self.hass, SIGNAL_PLAN)

    def _log(self, action: str, detail: str, user: str | None = None) -> None:
        self.audit.append({"time": dt_util.utcnow().isoformat(), "action": action, "detail": detail, "user": user})
        self.audit = self.audit[-AUDIT_LIMIT:]

    # ------------------------------------------------------------------ secrets

    def secret(self, ref: str) -> str | None:
        token = self._secrets.get(ref)
        if not token or self._fernet is None:
            return None
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except InvalidToken:
            _LOGGER.warning("A stored network secret (%s) can't be decrypted; set it again", ref)
            return None

    def _set_secret(self, ref: str, value: str | None) -> None:
        if not value:
            self._secrets.pop(ref, None)
            return
        assert self._fernet is not None
        self._secrets[ref] = self._fernet.encrypt(value.encode()).decode()

    def reveal(self, ref: str) -> dict[str, Any] | None:
        """A stored password or key, with a QR code to join its Wi-Fi network."""
        value = self.secret(ref)
        if value is None:
            return None
        kind, _, item_id = ref.partition(":")
        item_id = item_id.split(":")[0]  # "key:<id>:next" is the upcoming key of a rotation
        wifi = None
        if kind == "key":
            key = next((k for k in self.plan["keys"] if k["id"] == item_id), None)
            wifi = next((w for w in self.plan["wifi"] if key and w["id"] == key["wifi"]), None)
        elif kind == "wifi":
            wifi = next((w for w in self.plan["wifi"] if w["id"] == item_id), None)
            if wifi is not None and wifi["security"] == "ppsk":
                return {"value": value, "ssid": wifi["ssid"], "qr": None}  # the base key isn't for joining
        if wifi is None:
            return {"value": value, "ssid": None, "qr": None}
        payload = qr.wifi_payload(wifi["ssid"], value, wifi["security"], bool(wifi.get("hidden")))
        return {"value": value, "ssid": wifi["ssid"], "qr": qr.svg(payload)}

    def secrets_set(self) -> list[str]:
        return sorted(ref for ref in self._secrets if self.secret(ref))

    # ------------------------------------------------------------------ editing

    async def async_save_plan(self, plan: dict[str, Any], secrets: dict[str, str | None], user: str | None = None) -> list[str]:
        """Store a new plan (not applied yet). Returns its problems (it's stored anyway).

        Keys aren't taken from ``plan``: they're added and revoked on their own
        (async_add_key / async_revoke_key), so a stale page can't drop them.
        """
        plan = netplan.normalize({**plan, "keys": self.plan["keys"], "power": self.plan["power"], **{k: self.plan[k] for k in netplan.EXTRAS}})
        for ref, value in secrets.items():
            if value:
                try:
                    commands.validate_psk(value)
                except commands.InvalidArgument as err:
                    raise HomeAssistantError(f"{ref.split(':', 1)[-1]}: {err}") from err
        async with self._lock:
            for ref, value in secrets.items():
                self._set_secret(ref, value)
            # A per-device key Wi-Fi needs a base key on OpenWrt; nobody is given it.
            for wifi in plan["wifi"]:
                if wifi["security"] == "ppsk" and not self.secret(f"wifi:{wifi['id']}"):
                    self._set_secret(f"wifi:{wifi['id']}", generate_key(24))
            keep = netplan.secret_refs(plan) | (netplan.secret_refs(self.applied) if self.applied else set())
            self._secrets = {ref: token for ref, token in self._secrets.items() if ref in keep}
            self.plan = plan
            self.sync_uplinks()
            self._log("plan_saved", f"{len(plan['networks'])} networks, {len(plan['wifi'])} Wi-Fi, {len(plan['keys'])} keys", user)
            await self._async_save()
        return netplan.validate(plan, self.secret)

    # ------------------------------------------------------------------ devices

    def role(self, coordinator: AerohiveCoordinator, plan: dict[str, Any] | None = None) -> str:
        plan = plan or self.plan
        data = coordinator.data
        if data is None:
            return ROLE_NONE
        entry_id = coordinator.config_entry.entry_id
        aps = plan["devices"].get("aps")
        ap_ok = aps is None or entry_id in aps
        if coordinator.is_openwrt:
            if entry_id == plan["devices"].get("router"):
                return ROLE_ROUTER
            return ROLE_AP if data.is_wireless and ap_ok else ROLE_NONE
        if coordinator.is_opnsense:
            return ROLE_ROUTER if entry_id == plan["devices"].get("router") else ROLE_NONE
        if coordinator.is_unifi:
            kind = data.version.raw.get("unifi_type")
            if kind == "usw":
                return ROLE_SWITCH
            return ROLE_AP if kind == "uap" and ap_ok else ROLE_NONE
        if data.cli in (commands.DIALECT_EXOS, commands.DIALECT_SWITCH):
            return ROLE_SWITCH
        if data.cli == commands.DIALECT_HIVEOS and data.is_wireless and ap_ok:
            return ROLE_AP
        return ROLE_NONE

    def devices(self) -> list[dict[str, Any]]:
        result = []
        for c in _coordinators(self.hass):
            data = c.data
            kind = "openwrt" if c.is_openwrt else "opnsense" if c.is_opnsense else "unifi" if c.is_unifi else (data.cli if data else None)
            note = None
            if data is not None and data.cli == commands.DIALECT_SWITCH:
                note = "VLAN commands for SR switches are assumed until confirmed on a real SR2208P (shown in the review)"
            elif data is not None and data.cli == commands.DIALECT_HIVEOS and not data.is_wireless:
                note = "No Wi-Fi radios"
            elif c.is_unifi:
                note = "UniFi: applied through its UniFi controller (assumed API, check the review)"
            result.append(
                {
                    "entry_id": c.config_entry.entry_id,
                    "name": (data.hostname if data else None) or c.config_entry.title,
                    "host": c.client.host,
                    "kind": kind,
                    "online": bool(c.last_update_success and data is not None),
                    "role": self.role(c),
                    "wireless": bool(data and data.is_wireless),
                    "router_capable": c.is_openwrt or c.is_opnsense,
                    "note": note,
                    "port_networks": self.port_networks(c) if self.role(c) == ROLE_SWITCH else {},
                    "dhcp_servers": dict(data.config.dhcp_servers) if data is not None and data.config and data.cli == commands.DIALECT_HIVEOS else {},
                    "dhcp_host_inside": _inside(c.client.host, data.config.dhcp_servers.values()) if data is not None and data.config else False,
                }
            )
        # Added but not running (wrong key, unreachable, still retrying): listed with why, so it
        # doesn't just seem to be missing.
        reasons = {
            ConfigEntryState.SETUP_RETRY: "can't be reached yet (Home Assistant keeps retrying)",
            ConfigEntryState.SETUP_ERROR: "failed to set up",
            ConfigEntryState.NOT_LOADED: "is disabled or not loaded",
            ConfigEntryState.SETUP_IN_PROGRESS: "is still starting",
        }
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.state is ConfigEntryState.LOADED:
                continue
            opnsense = entry.data.get(CONF_DEVICE_TYPE) == DEVICE_TYPE_OPNSENSE
            reason = reasons.get(entry.state, entry.state.value)
            if getattr(entry, "reason", None):
                reason += f": {entry.reason}"
            result.append(
                {
                    "entry_id": entry.entry_id,
                    "name": entry.title,
                    "host": entry.data.get("host"),
                    "kind": "opnsense" if opnsense else None,
                    "online": False,
                    "role": ROLE_NONE,
                    "wireless": False,
                    "router_capable": False,
                    "unavailable": True,
                    "note": f"{reason}. It can be used here once it works: see Settings → Devices & services",
                }
            )
        return result

    def _build(
        self, coordinator: AerohiveCoordinator, plan: dict[str, Any], *, wireless_only: bool = False
    ) -> tuple[str, netplan.DevicePlan]:
        role = self.role(coordinator, plan)
        entry_id = coordinator.config_entry.entry_id
        managed = self.managed.get(entry_id, {})
        data = coordinator.data
        if role == ROLE_NONE:
            return role, netplan.DevicePlan()
        try:
            if coordinator.is_unifi:
                return role, self._unifi_preview(coordinator, plan)
            if coordinator.is_opnsense:
                return role, self._opnsense_preview(plan)
            if coordinator.is_openwrt:
                return role, netplan.openwrt_lines(
                    plan,
                    self.secret,
                    is_router=role == ROLE_ROUTER,
                    radios=radio_bands(coordinator),
                    now=dt_util.utcnow(),
                    wireless_only=wireless_only,
                    ap_mode=(plan["devices"].get("ap_mode") or {}).get(entry_id) if role == ROLE_AP else None,
                )
            if role == ROLE_SWITCH and data.cli == commands.DIALECT_SWITCH:
                existing = {v.name: v.vid for v in data.vlans.values()}
                ports = [p for p in data.ports() if not p.startswith("0/")]
                return role, netplan.sr_commands(
                    plan, entry_id=entry_id, existing=existing, ports=ports, managed=managed.get("vlans", []), uplinks=sorted(data.uplink_ports())
                )
            if role == ROLE_SWITCH:
                existing = {v.name: v.vid for v in data.vlans.values()}
                return role, netplan.exos_commands(plan, entry_id=entry_id, existing=existing, managed=managed.get("vlans", []))
            radios = radio_bands(coordinator)
            bound = {ssid: {r for r in radios if data.ssid_on_radio(ssid, r)} for ssid in data.ssids}
            objects = dict(data.config.ssid_security_objects) if data.config else {}
            built = netplan.hiveos_commands(
                plan, self.secret, radios=radios, bound=bound, security_objects=objects, managed=managed.get("ssids", []),
                managed_users=managed.get("users", []), managed_groups=managed.get("user_groups", []), now=dt_util.utcnow(),
                dhcp_off=dict(data.config.dhcp_servers) if data.config and entry_id in plan["devices"]["dhcp_off"] else None,
            )  # fmt: skip
            servers = dict(data.config.dhcp_servers) if data.config else {}
            if servers and entry_id not in plan["devices"]["dhcp_off"]:
                where = ", ".join(f"{n} ({a})" if a else n for n, a in sorted(servers.items()))
                built.warnings.append(
                    f"It also hands out addresses itself (DHCP server on {where}): devices plugged into the switches can get "
                    "those instead of the router's networks. Turn it off under Devices (\u201cturn off its DHCP server\u201d)"
                    if plan["devices"].get("router")
                    else f"It hands out addresses itself (DHCP server on {where})"
                )
            return role, built
        except (commands.InvalidArgument, ValueError) as err:
            result = netplan.DevicePlan()
            result.errors.append(str(err))
            return role, result

    def _unifi_group(self, coordinator: AerohiveCoordinator, plan: dict[str, Any]) -> tuple[str, AerohiveCoordinator, dict[str, tuple[str, str]]]:
        """(controller key, the device that applies for the controller, its switches: entry id -> (name, MAC))."""
        controller = coordinator.client.controller  # type: ignore[attr-defined]
        key = unifi_setup.controller_key(controller.host, controller.site)
        members = sorted(
            (c for c in _coordinators(self.hass) if c.is_unifi and c.data is not None and self.role(c, plan) != ROLE_NONE
             and unifi_setup.controller_key(c.client.controller.host, c.client.controller.site) == key),  # type: ignore[attr-defined]
            key=lambda c: c.config_entry.entry_id,
        )  # fmt: skip
        switches = {
            c.config_entry.entry_id: ((c.data.hostname or c.config_entry.title), c.client.mac)  # type: ignore[attr-defined]
            for c in members if self.role(c, plan) == ROLE_SWITCH
        }
        return key, (members[0] if members else coordinator), switches

    def _unifi_preview(self, coordinator: AerohiveCoordinator, plan: dict[str, Any]) -> netplan.DevicePlan:
        out = netplan.DevicePlan()
        key, leader, switches = self._unifi_group(coordinator, plan)
        if leader is not coordinator:
            out.commands.append(f"applied for the whole UniFi controller with {leader.data.hostname or leader.config_entry.title}")
            return out
        out.commands = unifi_setup.describe(plan, switches, self.secret)
        out.warnings.append(
            "UniFi: applied once for the whole controller site, and pushed by the controller to every UniFi device. "
            "The controller's API is used as its web page uses it; not yet confirmed on a real controller"
        )
        for wifi in plan["wifi"]:
            if wifi.get("max_clients"):
                out.warnings.append(f"{wifi['ssid']}: the client limit isn't set on UniFi")
        return out

    @staticmethod
    def _opnsense_preview(plan: dict[str, Any]) -> netplan.DevicePlan:
        out = netplan.DevicePlan()
        out.commands = opnsense_setup.describe(plan, plan["devices"].get("router_trunks"))
        out.warnings.append(
            "OPNsense has no undo through its API: only the VLANs, interfaces (hn_…), DHCP ranges and rules "
            "marked [HA] are changed, LAN and WAN never; if a step fails, what was added is removed again"
        )
        if plan["wifi"]:
            out.warnings.append("Wi-Fi networks go to the access points; OPNsense only routes their VLANs")
        if netplan.onboarding_network(plan) is not None:
            net = netplan.onboarding_network(plan)
            out.commands.append(
                f"onboarding portal: forward http://{netplan.portal_address(plan)}:{portal.PORT}/ on hn_{net['id']} to Home Assistant "
                f"(port {portal.PORT}), which serves the page"
            )
        return out

    @staticmethod
    def _scrub(text: str, secrets: list[str]) -> str:
        text = commands.redact(text)
        for value in secrets:
            if value:
                text = text.replace(value, "***")
        return text

    def preview(self) -> dict[str, Any]:
        errors = netplan.validate(self.plan, self.secret)
        devices = []
        for c in sorted(_coordinators(self.hass), key=lambda c: _ORDER.get(self.role(c), 9)):
            role, built = self._build(c, self.plan)
            if role == ROLE_NONE:
                continue
            devices.append(
                {
                    "entry_id": c.config_entry.entry_id,
                    "name": (c.data.hostname if c.data else None) or c.config_entry.title,
                    "role": role,
                    "online": bool(c.last_update_success and c.data is not None),
                    "commands": [self._scrub(cmd.removeprefix(netplan.OPTIONAL), built.secrets) for cmd in built.commands]
                    + [f"(once confirmed) {cmd}" for cmd in built.after],
                    "warnings": built.warnings + (self._plugged_in_aps(c) if role == ROLE_SWITCH else []),
                    "errors": built.errors,
                }
            )
        notes = []
        if not self.plan["devices"].get("router") and self.plan["networks"]:
            notes.append(
                "No router chosen: the VLANs are set up on switches and access points, but addresses, "
                "DHCP and firewall rules must come from your own router"
            )
        return {"errors": errors, "notes": notes, "devices": devices}

    # ------------------------------------------------------------------ applying

    async def _apply_device(
        self, coordinator: AerohiveCoordinator, plan: dict[str, Any], *, wireless_only: bool = False
    ) -> dict[str, Any]:
        """Apply the setup to one device: one change within the device's change limits (guard.py)."""
        if coordinator.last_update_success and coordinator.data is not None:
            try:
                token = coordinator.begin_change("Wi-Fi keys" if wireless_only else "the network setup")
            except HomeAssistantError as err:
                name = (coordinator.data.hostname if coordinator.data else None) or coordinator.config_entry.title
                return {
                    "entry_id": coordinator.config_entry.entry_id, "name": name, "role": self.role(coordinator, plan),
                    "ok": False, "error": str(err), "warnings": [],
                }  # fmt: skip
            try:
                return await self._apply_device_now(coordinator, plan, wireless_only=wireless_only)
            finally:
                coordinator.end_change(token)
        return await self._apply_device_now(coordinator, plan, wireless_only=wireless_only)  # reports "offline"

    async def _apply_device_now(
        self, coordinator: AerohiveCoordinator, plan: dict[str, Any], *, wireless_only: bool = False
    ) -> dict[str, Any]:
        entry_id = coordinator.config_entry.entry_id
        name = (coordinator.data.hostname if coordinator.data else None) or coordinator.config_entry.title
        role, built = self._build(coordinator, plan, wireless_only=wireless_only)
        result = {"entry_id": entry_id, "name": name, "role": role, "ok": False, "error": None, "warnings": built.warnings}
        if built.errors:
            result["error"] = "; ".join(built.errors)
            return result
        if not (coordinator.last_update_success and coordinator.data is not None):
            result["error"] = "offline"
            return result
        if built.groups and not coordinator.is_openwrt:
            # One part per Wi-Fi network: a rejected one doesn't stop the others.
            done, failed = [], []
            for label, cmds in built.groups:
                if not cmds:
                    done.append(label)
                    continue
                try:
                    await coordinator.async_apply_cli_plan(cmds, built.secrets, refresh=False)
                except HomeAssistantError as err:
                    failed.append(f"{label}: {self._scrub(str(err), built.secrets)}")
                else:
                    done.append(label)
            failed += await self._close_open_networks(coordinator, plan, done)
            await coordinator.async_request_refresh()
            ok_ssids = [s for s in built.managed.get("ssids", []) if s in done]
            previous = self.managed.get(entry_id, {}).get("ssids", [])
            removed = {label.removeprefix("remove ") for label in done if label.startswith("remove ")}
            # Created now, or earlier and not removed now (a network that failed this time stays ours).
            old = self.managed.get(entry_id, {})
            cleaned = "remove old keys" in done  # revoked keys and unused groups were removed
            keys = {
                kind: sorted(set(built.managed.get(kind, [])) | (set() if cleaned else set(old.get(kind, []))))
                for kind in ("users", "user_groups")
            }
            self.managed[entry_id] = {**old, "ssids": sorted((set(previous) - removed) | set(ok_ssids)), **keys}
            result["done"] = done
            if failed:
                result["error"] = "; ".join(failed) + (f" (done: {', '.join(done)})" if done else "")
                return result
            result["ok"] = True
            return result
        if coordinator.is_unifi:
            key, leader, switches = self._unifi_group(coordinator, plan)
            if leader is not coordinator:
                result.update(ok=True, done=[f"applied with {leader.data.hostname or leader.config_entry.title}"])
                return result
            try:
                done, notes, managed = await unifi_setup.async_apply(
                    coordinator.client.controller,  # type: ignore[attr-defined]
                    plan, self.secret, {e: mac for e, (_, mac) in switches.items()}, self.managed.get(key, {}), dt_util.utcnow(),
                    wireless_only=wireless_only,
                )  # fmt: skip
            except unifi_setup.SetupError as err:
                result["error"] = self._scrub(f"UniFi controller: {err}. What this apply added was removed again.", built.secrets)
                return result
            self.managed[key] = managed
            await coordinator.async_request_refresh()
            result.update(ok=True, done=done + [f"note: {n}" for n in notes])
            return result
        if coordinator.is_opnsense:
            try:
                target = None
                if netplan.onboarding_network(plan) is not None:
                    target = (netplan.onboarding_network(plan)["id"], await self.portal_target_ip(coordinator))
                result["done"] = await coordinator.async_apply_opnsense_plan(plan, portal_target=target)
                await self._async_portal_server(target is not None)
            except HomeAssistantError as err:
                result["error"] = str(err)
                return result
            result["ok"] = True
            return result
        try:
            if coordinator.is_openwrt:
                configs = ("wireless",) if wireless_only else netplan.OPENWRT_CONFIGS
                await coordinator.async_apply_openwrt_plan(built.commands, built.secrets, configs, after=built.after)
            else:
                await coordinator.async_apply_cli_plan(built.commands, built.secrets)
        except HomeAssistantError as err:
            result["error"] = self._scrub(str(err), built.secrets)
            return result
        if built.managed:
            self.managed[entry_id] = {**self.managed.get(entry_id, {}), **built.managed}
        if role == ROLE_ROUTER and not wireless_only:
            try:
                await self._async_install_portal(coordinator, plan)
            except HomeAssistantError as err:
                result["error"] = f"Network applied, but the onboarding portal failed: {err}"
                return result
        result["ok"] = True
        return result

    # ------------------------------------------------------------------ onboarding portal

    async def _close_open_networks(self, coordinator: AerohiveCoordinator, plan: dict[str, Any], done: list[str]) -> list[str]:
        """After an Aerohive apply: any network meant to have a password that came out open is switched off.

        Reads the AP's running configuration back; returns what was found (for the result).
        """
        from .parsers import parse_running_config_summary  # noqa: PLC0415

        wifis = {w["ssid"]: w for w in plan["wifi"] if w["security"] != "open" and w["ssid"] in done}
        if not wifis:
            return []

        async def read() -> Any:
            return parse_running_config_summary(await coordinator.client.run("show running-config", timeout=180))

        def not_kept(summary: Any) -> list[str]:
            """Networks the AP has no security object for (it dropped the settings), broadcast or not."""
            return [ssid for ssid in wifis if ssid in summary.ssids and ssid not in summary.ssid_security_objects]

        def open_ones(summary: Any) -> dict[str, list[str]]:
            found = {}
            for ssid in wifis:
                radios = sorted(r for r, ssids in summary.ssid_bindings.items() if ssid in ssids)
                if not radios:
                    continue  # not broadcast: nothing to close
                obj = summary.ssid_security_objects.get(ssid, ssid)
                suite = (summary.security_suites.get(obj) or "").lower()
                if "psk" not in suite and "wpa" not in suite:
                    found[ssid] = radios
            return found

        try:
            summary = await read()
        except AerohiveError as err:
            return [f"couldn't check the networks' security afterwards ({err}); check the Wi-Fi tab"]
        if not summary.security_suites and not summary.ssid_security_objects:
            # Nothing about security objects in what came back: a read we can't trust.
            return ["couldn't read the access point's Wi-Fi security back to check it; check the locks in the Wi-Fi tab"]
        suspects = open_ones(summary)
        if suspects:
            # Send the password setting once more, then look again before switching anything off.
            again = []
            for ssid in suspects:
                key = self.secret(f"wifi:{wifis[ssid]['id']}")
                obj = summary.ssid_security_objects.get(ssid, ssid)
                if key:
                    again.append((f"security-object {commands.quote(obj, 'security object')} security protocol-suite "
                                  f"wpa2-aes-psk ascii-key {commands.quote(key, 'key')}", key))  # fmt: skip
            if again:
                try:
                    await coordinator.async_apply_cli_plan([c for c, _ in again], [k for _, k in again], refresh=False)
                    summary = await read()
                except (HomeAssistantError, AerohiveError):
                    pass
            suspects = open_ones(summary)
        problems = [
            f"{ssid}: the access point didn't keep its password settings (no security object); it stays off until it does"
            for ssid in not_kept(summary) if ssid not in suspects
        ]  # fmt: skip
        for ssid, radios in suspects.items():
            try:
                await coordinator.async_apply_cli_plan([f"no interface {r} ssid {commands.quote(ssid, 'SSID')}" for r in radios], [], refresh=False)
            except HomeAssistantError as err:
                problems.append(f"{ssid}: came out WITHOUT a password and couldn't be switched off ({err}): turn it off in the Wi-Fi tab")
                continue
            problems.append(f"{ssid}: came out without a password on this access point, so it was switched off")
            _LOGGER.warning("%s: %s came out open after the apply; switched off", coordinator.client.host, ssid)
        return problems

    def _router(self, plan: dict[str, Any] | None = None) -> AerohiveCoordinator | None:
        plan = plan or self.applied or self.plan
        router_id = plan["devices"].get("router") if plan else None
        for c in _coordinators(self.hass):
            if c.config_entry.entry_id == router_id and (c.is_openwrt or c.is_opnsense) and c.data is not None and c.last_update_success:
                return c
        return None

    # The portal served by Home Assistant (OPNsense can't serve it itself).

    def portal_hosted(self) -> bool:
        router = self._router()
        return bool(self._portal_on() and router is not None and router.is_opnsense)

    def portal_offer(self) -> list[tuple[str, str]]:
        return self._portal_offer(self.applied or self.plan)

    def portal_mac(self, ip: str) -> str | None:
        """The MAC address of the device with this IP, from the router's ARP table and leases."""
        router = self._router()
        if router is None or not ip:
            return None
        for mac, info in (router.data.neighbors or {}).items():
            if info.get("ip") == ip:
                return mac
        return None

    async def _async_portal_server(self, run: bool) -> None:
        if run and self._portal_server is None:
            server = portal_server.PortalServer(self)
            try:
                await server.async_start()
            except OSError as err:
                self.portal_error = f"The onboarding portal couldn't start: {err}"
                raise HomeAssistantError(self.portal_error) from err
            self._portal_server = server
        elif not run and self._portal_server is not None:
            await self._portal_server.async_stop()
            self._portal_server = None

    async def portal_target_ip(self, router: AerohiveCoordinator) -> str:
        """Home Assistant's own address as the router sees it (where the portal is forwarded to)."""
        from homeassistant.components.network import async_get_source_ip  # noqa: PLC0415

        return await async_get_source_ip(self.hass, target_ip=router.client.host)

    async def async_portal_request(self, item: dict[str, Any]) -> None:
        """A device asked on the HA-served portal."""
        now = dt_util.utcnow()
        item = {**item, "status": "pending", "seen": now.isoformat()}
        if rule := self._rule_for(item["kind"]):
            item["suggested"] = {"wifi": rule.get("wifi"), "network": rule.get("network"), "minutes": rule.get("minutes"), "auto": bool(rule.get("auto"))}
        self.requests[item["id"]] = item
        await self._async_save()
        await self._async_new_requests([item["id"]])

    def _portal_offer(self, plan: dict[str, Any]) -> list[tuple[str, str]]:
        offer = plan["onboarding"].get("offer") or []
        return [(w["id"], w["ssid"]) for w in plan["wifi"] if w["id"] in offer and w["security"] == "ppsk"]

    async def _async_install_portal(self, coordinator: AerohiveCoordinator, plan: dict[str, Any]) -> None:
        address = netplan.portal_address(plan)
        if address is None:
            await coordinator.async_run_router_lines([*portal.remove_lines(), portal.UHTTPD_RELOAD])
            return
        check = await coordinator.async_run_router_lines([portal.UHTTPD_CHECK], read=True)
        if "HN_UHTTPD_OK" not in check:
            raise HomeAssistantError("the router's web server (uhttpd) isn't installed: opkg install uhttpd")
        onboarding = plan["onboarding"]
        lines = portal.install_lines(address=address, look=portal.look_from(onboarding), offer=self._portal_offer(plan))
        await coordinator.async_run_router_lines([*lines, portal.UHTTPD_RELOAD])

    def _portal_on(self) -> bool:
        return bool(self.applied and netplan.onboarding_network(self.applied) is not None)

    async def _async_portal_tick(self, _now: Any = None) -> None:
        """Read new requests from the router; tidy up old ones."""
        router = self._router()
        hosted = self.portal_hosted()
        # Not stopped just because the router can't be reached for a moment.
        if (self._portal_server is not None) != hosted and (hosted or router is not None or not self._portal_on()):
            try:
                await self._async_portal_server(hosted)
            except HomeAssistantError:
                return
        if not self._portal_on() or router is None:
            return
        if router.is_opnsense:
            await self._async_hosted_tidy()
            return
        try:
            out = await router.async_run_router_lines([portal.LIST_REQUESTS], read=True)
        except HomeAssistantError as err:
            self.portal_error = str(err)
            return
        self.portal_error = None
        now = dt_util.utcnow()
        seen = {r.id: r for r in portal.parse_requests(out)}
        changed = False
        new: list[str] = []
        for rid, req in seen.items():
            known = self.requests.get(rid)
            if known and known.get("token") == req.token:
                continue
            item = {**portal.as_dict(req), "token": req.token, "status": "pending", "seen": now.isoformat()}
            if rule := self._rule_for(item["kind"]):
                item["suggested"] = {"wifi": rule.get("wifi"), "network": rule.get("network"), "minutes": rule.get("minutes"), "auto": bool(rule.get("auto"))}
            self.requests[rid] = item
            new.append(rid)
            changed = True
        stale = []
        for rid, item in self.requests.items():
            age = now - dt_util.parse_datetime(item.get("decided") or item["seen"])
            if item["status"] == "pending" and rid not in seen:
                stale.append(rid)  # gone from the router (it restarted, or it was removed there)
            elif age > REQUEST_TTL:
                stale.append(rid)
        for rid in stale:
            item = self.requests.pop(rid)
            persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_onboard_{rid}")
            changed = True
            try:
                await router.async_run_router_lines(portal.forget_lines(rid))
            except HomeAssistantError:
                pass
            if item["status"] == "pending":
                self._log("onboarding_expired", item.get("name") or rid)
        if changed:
            await self._async_save()
        await self._async_new_requests(new)

    async def _async_hosted_tidy(self) -> None:
        """HA-served portal: forget requests (and approved pages) after REQUEST_TTL."""
        now = dt_util.utcnow()
        stale = [rid for rid, item in self.requests.items() if now - dt_util.parse_datetime(item.get("decided") or item["seen"]) > REQUEST_TTL]
        for rid in stale:
            item = self.requests.pop(rid)
            self.portal_pages.pop(rid, None)
            persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_onboard_{rid}")
            if item["status"] == "pending":
                self._log("onboarding_expired", item.get("name") or rid)
        if stale:
            await self._async_save()

    async def _async_new_requests(self, new: list[str]) -> None:
        for rid in new:
            item = self.requests[rid]
            suggested = item.get("suggested") or {}
            if suggested.get("auto"):
                try:
                    await self.async_approve(
                        rid, wifi=suggested["wifi"], network=suggested.get("network"), minutes=suggested.get("minutes"),
                        user=f"rule for {self.kind_label(item['kind'])}",
                    )
                except HomeAssistantError as err:
                    _LOGGER.warning("Approving %s by rule failed: %s", item["name"], err)
                else:
                    self._fire_request(item, auto=True)
                    continue
            self._announce(item)

    def _rule_for(self, kind: str) -> dict[str, Any] | None:
        plan = self.applied or self.plan
        return next((r for r in plan["onboarding"].get("rules") or [] if r.get("kind") == kind), None)

    def default_wifi(self, item: dict[str, Any]) -> str | None:
        """The Wi-Fi a request gets unless told otherwise: its rule, what it asked for, else the first offered."""
        offered = [w["id"] for w in self.plan["wifi"] if w["security"] == "ppsk" and w["id"] in (self.plan["onboarding"].get("offer") or [])]
        for choice in ((item.get("suggested") or {}).get("wifi"), item.get("wants")):
            if choice and any(w["id"] == choice and w["security"] == "ppsk" for w in self.plan["wifi"]):
                return choice
        return offered[0] if offered else None

    def _fire_request(self, item: dict[str, Any], *, auto: bool = False) -> None:
        suggested = item.get("suggested") or {}
        self.hass.bus.async_fire(
            EVENT_ONBOARDING,
            {
                **{k: item.get(k) for k in ("id", "name", "kind", "mac", "ip", "wants")},
                "kind_label": self.kind_label(item["kind"]),
                "suggested_wifi": suggested.get("wifi") or self.default_wifi(item),
                "auto_approved": auto,
            },
        )

    def _announce(self, item: dict[str, Any]) -> None:
        kind = self.kind_label(item["kind"])
        wants = next((w["ssid"] for w in self.plan["wifi"] if w["id"] == item.get("wants")), None)
        persistent_notification.async_create(
            self.hass,
            f"**{item['name']}** ({kind}, {item['mac']}) asks to join"
            + (f" **{wants}**" if wants else " the network")
            + ". [Approve or decline it](/aerohive-network/setup).",
            title="New device waiting for approval",
            notification_id=f"{DOMAIN}_onboard_{item['id']}",
        )
        self._fire_request(item)
        self._log("onboarding_request", f"{item['name']} ({kind})")

    def kind_label(self, kind_id: str) -> str:
        return dict(portal.kind_choices(self.plan["onboarding"].get("kinds"))).get(kind_id, kind_id)

    def portal_preview(self, settings: dict[str, Any], page: str) -> str:
        """The portal page as a device would see it, from (unsaved) onboarding settings."""
        merged = netplan.normalize({**self.plan, "onboarding": {**self.plan["onboarding"], **settings}})
        look = portal.look_from(merged["onboarding"])
        offer = self._portal_offer(merged) or [("example", "Example Wi-Fi")]
        svg = qr.svg(qr.wifi_payload(offer[0][1], "Kx7mPq2vR9tw", "wpa2")) if page == "approved" else None
        return portal.preview(look, offer, page, qr_svg=svg)

    def _pending_request(self, request_id: str) -> dict[str, Any]:
        item = self.requests.get(request_id)
        if item is None or item.get("status") != "pending":
            raise HomeAssistantError("That request is no longer waiting")
        return item

    async def async_approve(
        self,
        request_id: str,
        *,
        wifi: str,
        network: str | None = None,
        minutes: int | None = None,
        bind_mac: bool = False,
        user: str | None = None,
    ) -> dict[str, Any]:
        item = self._pending_request(request_id)
        router = self._router()
        if router is None:
            raise HomeAssistantError("The router isn't reachable")
        added = await self.async_add_key(
            name=item["name"], wifi=wifi, network=network, minutes=minutes, mac=item["mac"] if bind_mac else None, user=user
        )
        key_id = added["id"]
        value = self.secret(f"key:{key_id}") or ""
        target = next(w for w in self.plan["wifi"] if w["id"] == wifi)
        svg = qr.svg(qr.wifi_payload(target["ssid"], value, target["security"], bool(target.get("hidden"))))
        page = portal.approved_page(
            look=portal.look_from(self.plan["onboarding"]),
            name=item["name"],
            ssid=target["ssid"],
            key=value,
            qr_svg=svg,
            expires_text=f"This password works for {minutes} minutes." if minutes else None,
        )
        if router.is_opnsense:
            self.portal_pages[request_id] = page  # served by Home Assistant to that device only
        else:
            try:
                await router.async_run_router_lines(portal.approve_lines(request_id, item["token"], page), [value])
            except HomeAssistantError as err:
                raise HomeAssistantError(f"The key was created, but the portal couldn't show it: {err}") from err
        item.update(status="approved", decided=dt_util.utcnow().isoformat(), key_id=key_id)
        persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_onboard_{request_id}")
        self._log("onboarding_approved", f"{item['name']} → {target['ssid']}", user)
        await self._async_save()
        return {"key_id": key_id, "results": added["results"]}

    async def async_decline(self, request_id: str, user: str | None = None) -> None:
        item = self._pending_request(request_id)
        router = self._router()
        if router is None:
            raise HomeAssistantError("The router isn't reachable")
        if not router.is_opnsense:
            await router.async_run_router_lines(portal.decline_lines(request_id))
        item.update(status="declined", decided=dt_util.utcnow().isoformat())
        persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_onboard_{request_id}")
        self._log("onboarding_declined", item["name"], user)
        await self._async_save()

    async def async_apply(self, entry_ids: list[str] | None = None, user: str | None = None) -> list[dict[str, Any]]:
        errors = netplan.validate(self.plan, self.secret)
        if errors:
            raise HomeAssistantError("Fix these first: " + "; ".join(errors[:5]))
        async with self._lock:
            plan = copy.deepcopy(self.plan)
            targets = [c for c in _coordinators(self.hass) if self.role(c, plan) != ROLE_NONE]
            if entry_ids:
                targets = [c for c in targets if c.config_entry.entry_id in entry_ids]
            if not targets:
                raise HomeAssistantError("No device to apply the setup to")
            results: list[dict[str, Any]] = []
            for order in sorted({_ORDER[self.role(c, plan)] for c in targets}):
                group = [c for c in targets if _ORDER[self.role(c, plan)] == order]
                results += await asyncio.gather(*(self._apply_device(c, plan) for c in group))
            if all(r["ok"] for r in results):
                self.applied = plan
                self.applied_at = dt_util.utcnow().isoformat()
                self.needs_apply -= {r["entry_id"] for r in results}
            ok = [r["name"] for r in results if r["ok"]]
            failed = [f"{r['name']}: {r['error']}" for r in results if not r["ok"]]
            self._log("applied", f"ok: {', '.join(ok) or '-'}" + (f"; failed: {'; '.join(failed)}" if failed else ""), user)
            self.last_results = results
            await self._async_save()
        return results

    def pending(self) -> bool:
        if self.applied is None:
            return bool(self.plan["networks"] or self.plan["wifi"])
        strip = lambda p: {k: v for k, v in p.items() if k not in ("keys", "power") and k not in netplan.EXTRAS}  # noqa: E731 - applied on their own
        return strip(self.plan) != strip(self.applied)

    # ------------------------------------------------------------------ keys

    def _key_targets(self, wifi_ids: set[str]) -> list[AerohiveCoordinator]:
        """Devices that broadcast these Wi-Fi networks with per-device keys (OpenWrt)."""
        if self.applied is None:
            return []
        if not any(w["id"] in wifi_ids and w["security"] == "ppsk" for w in self.applied["wifi"]):
            return []
        aerohive_keys = any(w["id"] in wifi_ids and w["security"] == "ppsk" and w.get("aerohive_ppsk") for w in self.applied["wifi"])
        targets = [
            c for c in _coordinators(self.hass)
            if c.data is not None and c.data.is_wireless and self.role(c, self.applied) == ROLE_AP
            and (c.is_openwrt or (aerohive_keys and c.data.cli == commands.DIALECT_HIVEOS))
        ]  # fmt: skip
        targets += [
            c for c in _coordinators(self.hass)
            if c.is_openwrt and c.data is not None and c.data.is_wireless and self.role(c, self.applied) == ROLE_ROUTER
        ]  # fmt: skip
        leaders: dict[str, AerohiveCoordinator] = {}
        for c in _coordinators(self.hass):  # UniFi keeps keys on the controller: one update per controller
            if c.is_unifi and c.data is not None and self.role(c, self.applied) != ROLE_NONE:
                key, leader, _ = self._unifi_group(c, self.applied)
                leaders[key] = leader
        return targets + list(leaders.values())

    async def _async_push_keys(self, coordinators: list[AerohiveCoordinator]) -> list[dict[str, Any]]:
        """Send the current keys to devices using the layout as last applied."""
        if self.applied is None or not coordinators:
            return []
        plan = {**copy.deepcopy(self.applied), "keys": copy.deepcopy(self.plan["keys"])}
        results = await asyncio.gather(*(self._apply_device(c, plan, wireless_only=True) for c in coordinators))
        for result in results:
            if result["ok"]:
                self.needs_apply.discard(result["entry_id"])
            else:
                self.needs_apply.add(result["entry_id"])
        return list(results)

    async def async_add_key(
        self,
        *,
        name: str,
        wifi: str,
        network: str | None = None,
        mac: str | None = None,
        minutes: int | None = None,
        key: str | None = None,
        rotate_days: int | None = None,
        cutoff_days: int | None = None,
        user: str | None = None,
    ) -> dict[str, Any]:
        name = (name or "").strip()
        if not name:
            raise HomeAssistantError("Give the device a name")
        target = next((w for w in self.plan["wifi"] if w["id"] == wifi), None)
        if target is None or target["security"] != "ppsk":
            raise HomeAssistantError("Choose a Wi-Fi network that uses per-device keys")
        value = key or generate_key()
        try:
            commands.validate_psk(value)
        except commands.InvalidArgument as err:
            raise HomeAssistantError(str(err)) from err
        if any(self.secret(f"key:{k['id']}") == value for k in self.plan["keys"] if k["wifi"] == wifi):
            raise HomeAssistantError("Another device already uses this key on that network")
        async with self._lock:
            base = "".join(ch if ch.isalnum() else "_" for ch in name.lower()).strip("_")[:10] or "key"
            if not base[0].isalpha():
                base = f"k{base}"[:10]
            kid, n = base, 2
            existing = {k["id"] for k in self.plan["keys"]}
            while kid in existing:
                kid, n = f"{base}{n}", n + 1
            now = dt_util.utcnow()
            item = {
                "id": kid,
                "name": name,
                "wifi": wifi,
                "network": network or None,
                "mac": (mac or "").lower() or None,
                "expires": (now + timedelta(minutes=minutes)).isoformat() if minutes else None,
                "created": now.isoformat(),
                "rotate_days": rotate_days or None,
                "cutoff_days": cutoff_days or None,
            }
            plan = netplan.normalize({**self.plan, "keys": [*self.plan["keys"], item]})
            self._set_secret(f"key:{kid}", value)
            problems = [e for e in netplan.validate(plan, self.secret) if name in e or kid in e]
            if problems:
                self._set_secret(f"key:{kid}", None)
                raise HomeAssistantError("; ".join(problems))
            self.plan = plan
            self._log("key_added", f"{name} on {target['ssid']}" + (f" for {minutes} min" if minutes else ""), user)
            results = await self._async_push_keys(self._key_targets({wifi}))
            await self._async_save()
        return {"id": kid, "results": results, "applied": self.applied is not None}

    async def async_revoke_key(self, key_id: str, user: str | None = None, reason: str = "revoked") -> list[dict[str, Any]]:
        async with self._lock:
            item = next((k for k in self.plan["keys"] if k["id"] == key_id), None)
            if item is None:
                raise HomeAssistantError("That key doesn't exist")
            self.plan = {**self.plan, "keys": [k for k in self.plan["keys"] if k["id"] != key_id]}
            self._set_secret(f"key:{key_id}", None)
            self._set_secret(f"key:{key_id}:next", None)
            persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_rotation_{key_id}")
            self._log(f"key_{reason}", item.get("name") or key_id, user)
            results = await self._async_push_keys(self._key_targets({item["wifi"]}))
            await self._async_save()
        return results

    # ------------------------------------------------------------------ key rotation

    def _rotation_note(self, item: dict[str, Any]) -> None:
        ssid = next((w["ssid"] for w in self.plan["wifi"] if w["id"] == item["wifi"]), item["wifi"])
        cutoff = (item.get("rotation") or {}).get("cutoff")
        until = f"until {dt_util.as_local(dt_util.parse_datetime(cutoff)).strftime('%d %b %Y')}" if cutoff else "until you confirm"
        persistent_notification.async_create(
            self.hass,
            f"**{item['name']}** has a new key for **{ssid}**. Put it on the device, then press *Device updated* "
            f"in [Setup → Devices & keys](/aerohive-network/setup). The old key keeps working {until}.",
            title="Wi-Fi key to update",
            notification_id=f"{DOMAIN}_rotation_{item['id']}",
        )
        self.hass.bus.async_fire(EVENT_ROTATION, {"key_id": item["id"], "name": item["name"], "wifi": item["wifi"], "ssid": ssid, "cutoff": cutoff})

    async def async_rotate_keys(
        self, key_ids: list[str], *, cutoff_days: int | None = None, user: str | None = None, reason: str = "manual"
    ) -> list[dict[str, Any]]:
        """Start rotating keys: each gets a new key that works alongside the old one.

        The old key stops when the rotation is finished (``async_finish_rotation``,
        e.g. after the device was updated) or at the cutoff, if there is one.
        """
        async with self._lock:
            now = dt_util.utcnow()
            started = []
            for item in self.plan["keys"]:
                if item["id"] not in key_ids or item.get("rotation"):
                    continue
                days = cutoff_days if cutoff_days is not None else item.get("cutoff_days")
                self._set_secret(f"key:{item['id']}:next", generate_key())
                item["rotation"] = {"started": now.isoformat(), "cutoff": (now + timedelta(days=days)).isoformat() if days else None}
                started.append(item)
            if not started and key_ids:
                raise HomeAssistantError("Those keys are already being rotated" if any(k["id"] in key_ids for k in self.plan["keys"]) else "No such key")
            for item in started:
                self._rotation_note(item)
                self._log("key_rotation_started", f"{item['name']}" + (" (scheduled)" if reason == "scheduled" else ""), user)
            results = await self._async_push_keys(self._key_targets({k["wifi"] for k in started}))
            await self._async_save()
        return results

    async def async_finish_rotation(self, key_id: str, *, user: str | None = None, reason: str = "confirmed") -> list[dict[str, Any]]:
        """The new key becomes the key; the old one stops working."""
        async with self._lock:
            item = next((k for k in self.plan["keys"] if k["id"] == key_id), None)
            if item is None or not item.get("rotation"):
                raise HomeAssistantError("That key isn't being rotated")
            upcoming = self.secret(f"key:{key_id}:next")
            if upcoming:
                self._set_secret(f"key:{key_id}", upcoming)
            self._set_secret(f"key:{key_id}:next", None)
            item["rotation"] = None
            item["rotated"] = dt_util.utcnow().isoformat()
            persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_rotation_{key_id}")
            self._log("key_rotated", f"{item['name']}" + (" (cutoff reached)" if reason == "cutoff" else ""), user)
            results = await self._async_push_keys(self._key_targets({item["wifi"]}))
            await self._async_save()
        return results

    async def async_cancel_rotation(self, key_id: str, *, user: str | None = None) -> list[dict[str, Any]]:
        """Keep the old key; the new one stops working."""
        async with self._lock:
            item = next((k for k in self.plan["keys"] if k["id"] == key_id), None)
            if item is None or not item.get("rotation"):
                raise HomeAssistantError("That key isn't being rotated")
            self._set_secret(f"key:{key_id}:next", None)
            item["rotation"] = None
            item["rotated"] = dt_util.utcnow().isoformat()  # don't start again straight away
            persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_rotation_{key_id}")
            self._log("key_rotation_cancelled", item["name"], user)
            results = await self._async_push_keys(self._key_targets({item["wifi"]}))
            await self._async_save()
        return results

    async def _async_rotation_tick(self, now: Any) -> None:
        """Start scheduled rotations; finish rotations whose cutoff passed."""
        due = []
        for item in self.plan["keys"]:
            rotation = item.get("rotation")
            if rotation:
                if rotation.get("cutoff") and dt_util.parse_datetime(rotation["cutoff"]) <= now:
                    try:
                        await self.async_finish_rotation(item["id"], reason="cutoff")
                    except HomeAssistantError as err:
                        _LOGGER.warning("Finishing the key rotation of %s failed: %s", item.get("name"), err)
                continue
            if item.get("rotate_days") and not item.get("expires"):
                since = dt_util.parse_datetime(item.get("rotated") or item.get("created") or now.isoformat())
                if since and since + timedelta(days=item["rotate_days"]) <= now:
                    due.append(item["id"])
        if due:
            try:
                await self.async_rotate_keys(due, reason="scheduled")
            except HomeAssistantError as err:
                _LOGGER.warning("Starting scheduled key rotations failed: %s", err)

    async def _async_tick(self, _now: Any = None) -> None:
        now = dt_util.utcnow()
        self.sync_uplinks()  # also for switches that came online after the setup was saved
        if self.plan["power"].get("enabled"):
            await self._async_power_check()  # also without state changes (a missed event, a restart)
        await self._async_rotation_tick(now)
        ended = [b for b in self.plan["blocked"] if b not in router_extras.active_blocks(self.plan, now)]
        if ended and not self._lock.locked():
            plan = copy.deepcopy(self.plan)
            plan["blocked"] = router_extras.active_blocks(plan, now)
            try:
                async with self._lock:
                    await self._async_extras(plan, "pause_ended", ", ".join(b.get("name") or b["mac"] for b in ended), None)
            except HomeAssistantError as err:
                _LOGGER.warning("Ending a pause failed (retried in a minute): %s", err)
        expired = netplan.expired_keys(self.plan, now)
        for item in expired:
            try:
                await self.async_revoke_key(item["id"], reason="expired")
            except HomeAssistantError as err:
                _LOGGER.warning("Removing expired key %s failed: %s", item.get("name"), err)
        if self.needs_apply and not self._lock.locked():
            retry = [c for c in _coordinators(self.hass) if c.config_entry.entry_id in self.needs_apply]
            if retry:
                async with self._lock:
                    await self._async_push_keys(retry)
                    await self._async_save()

    # ------------------------------------------------------------------ router extras

    def _extras_router(self, plan: dict[str, Any]) -> AerohiveCoordinator:
        router_id = plan["devices"].get("router")
        for c in _coordinators(self.hass):
            if c.config_entry.entry_id == router_id and (c.is_openwrt or c.is_opnsense):
                if not (c.last_update_success and c.data is not None):
                    raise HomeAssistantError(f"{c.config_entry.title} isn't reachable right now")
                return c
        raise HomeAssistantError("Choose your router first (Setup → Devices → Router)")

    async def _async_extras(self, plan: dict[str, Any], action: str, detail: str, user: str | None) -> list[str]:
        """Apply fixed IPs, blocks and port forwards to the router, then keep the plan (call with the lock held)."""
        router = self._extras_router(plan)
        with router.change("fixed addresses, blocks and port forwards"):
            return await self._async_extras_now(router, plan, action, detail, user)

    async def _async_extras_now(
        self, router: AerohiveCoordinator, plan: dict[str, Any], action: str, detail: str, user: str | None
    ) -> list[str]:
        now = dt_util.utcnow()
        if router.is_opnsense:
            try:
                done = await router_extras.sync_opnsense(router.client, plan, now)
            except router_extras.ExtrasError as err:
                raise HomeAssistantError(f"{router.client.host}: {err}") from err
            await router.async_request_refresh()
        else:
            staged = await router.async_run_router_lines([netplan.openwrt_staged(("dhcp", "firewall"))], read=True)
            if staged.strip():
                raise HomeAssistantError(
                    f"{router.client.host} has DHCP or firewall changes that aren't saved yet (LuCI). Save & Apply or revert them first."
                )
            await router.async_run_router_lines(router_extras.openwrt_sync_lines(plan, now))
            done = ["done"]
        self.plan = plan
        if self.applied is not None:
            for key in netplan.EXTRAS:
                self.applied[key] = copy.deepcopy(plan[key])
        self._log(action, detail, user)
        await self._async_save()
        return done

    async def async_set_reservation(self, mac: str, ip: str, name: str = "", user: str | None = None) -> list[str]:
        async with self._lock:
            plan = copy.deepcopy(self.plan)
            try:
                item = router_extras.check_reservation(plan, mac, ip, name)
            except router_extras.ExtrasError as err:
                raise HomeAssistantError(str(err)) from err
            plan["reservations"] = [r for r in plan["reservations"] if r["mac"] != item["mac"]] + [item]
            return await self._async_extras(plan, "fixed_ip", f"{item['name'] or item['mac']}: {item['ip']}", user)

    async def async_remove_reservation(self, mac: str, user: str | None = None) -> list[str]:
        async with self._lock:
            plan = copy.deepcopy(self.plan)
            mac = router_extras.normalize_mac(mac)
            plan["reservations"] = [r for r in plan["reservations"] if r["mac"] != mac]
            return await self._async_extras(plan, "fixed_ip_removed", mac, user)

    async def async_block(self, mac: str, minutes: int | None = None, name: str = "", user: str | None = None) -> list[str]:
        """Block a device (``minutes``: a pause that ends on its own)."""
        try:
            mac = router_extras.normalize_mac(mac)
        except router_extras.ExtrasError as err:
            raise HomeAssistantError(str(err)) from err
        if minutes is not None and not 1 <= int(minutes) <= 60 * 24 * 30:
            raise HomeAssistantError("A pause lasts from 1 minute to 30 days")
        until = (dt_util.utcnow() + timedelta(minutes=int(minutes))).isoformat() if minutes else None
        async with self._lock:
            plan = copy.deepcopy(self.plan)
            item = {"mac": mac, "name": str(name or "").strip()[:64], "until": until}
            plan["blocked"] = [b for b in plan["blocked"] if b["mac"] != mac] + [item]
            return await self._async_extras(plan, "paused" if until else "blocked", f"{item['name'] or mac}" + (f" until {until}" if until else ""), user)

    async def async_unblock(self, mac: str, user: str | None = None) -> list[str]:
        try:
            mac = router_extras.normalize_mac(mac)
        except router_extras.ExtrasError as err:
            raise HomeAssistantError(str(err)) from err
        async with self._lock:
            plan = copy.deepcopy(self.plan)
            plan["blocked"] = [b for b in plan["blocked"] if b["mac"] != mac]
            return await self._async_extras(plan, "unblocked", mac, user)

    async def async_save_forwards(self, forwards: list[dict[str, Any]], user: str | None = None) -> list[str]:
        checked: list[dict[str, Any]] = []
        try:
            for item in forwards:
                checked.append(router_extras.check_forward(item, checked))
        except router_extras.ExtrasError as err:
            raise HomeAssistantError(str(err)) from err
        async with self._lock:
            plan = copy.deepcopy(self.plan)
            plan["forwards"] = checked
            return await self._async_extras(plan, "port_forwards", f"{len(checked)} port forward(s)", user)

    # ------------------------------------------------------------------ uplinks from the setup

    @staticmethod
    def _trunk_names(spec: str, available: list[str]) -> set[str]:
        """'47-48' / '9-10' / '1/0/9' -> the switch's port names (unknown ports are skipped)."""
        names: set[str] = set()
        has_units = any("/" in p for p in available)
        for token in str(spec or "").replace(" ", "").split(","):
            if not token:
                continue
            if has_units:
                try:
                    names |= set(netplan.expand_ports(token, available))
                except ValueError:
                    continue
                continue
            first, _, last = token.partition("-")
            if first.isdigit() and (not last or last.isdigit()):
                names |= {str(n) for n in range(int(first), int(last or first) + 1)}
            elif token in available:
                names.add(token)
        return {n for n in names if n in available}

    @callback
    def sync_uplinks(self) -> None:
        """Tell each switch which of its ports are trunk ports in the setup (shown as uplinks)."""
        trunks = self.plan["devices"].get("switch_trunks") or {}
        for c in _coordinators(self.hass):
            available = c.data.ports() if c.data is not None else []
            wanted = self._trunk_names(trunks.get(c.config_entry.entry_id, ""), available)
            if wanted != c.configured_uplinks:
                c.configured_uplinks = wanted
                if c.data is not None:
                    c.data.configured_uplinks = set(wanted)
                    c.async_update_listeners()

    def _plugged_in_aps(self, coordinator: AerohiveCoordinator) -> list[str]:
        """Switch ports where an access point is plugged in but that don't carry every network.

        Only a suggestion: the trunk ports stay as the owner typed them until they change them.
        """
        from .snapshot import known_devices, port_device  # noqa: PLC0415 - snapshot imports Home Assistant helpers

        data = coordinator.data
        if data is None:
            return []
        known = known_devices(self.hass)
        carried = self.port_networks(coordinator)
        uplinks = data.uplink_ports()
        ips = {mac.lower(): info.get("ip") for mac, info in (data.neighbors or {}).items() if info.get("ip")}
        macs: dict[str, list[str]] = {}
        for entry in data.fdb:
            if entry.port:
                macs.setdefault(entry.port, []).append(entry.mac)
        found = []
        for port in data.ports():
            device = port_device(port, data.lldp.get(port), macs.get(port, []), ips, port in uplinks, known, coordinator.config_entry.entry_id)
            if device and device["kind"] == "ap" and carried.get(port) != "trunk":
                found.append((port, device["name"]))
        if not found:
            return []
        listed = ", ".join(f"{port} ({name})" for port, name in found)
        return [f"Access points are plugged into port(s) {listed}: add {', '.join(p for p, _ in found)} to this switch's trunk ports so they get every network"]

    # ------------------------------------------------------------------ one port's network, after the setup

    def port_networks(self, coordinator: AerohiveCoordinator, plan: dict[str, Any] | None = None) -> dict[str, str]:
        """Switch port -> the network id it carries in the setup, or "trunk" (every network)."""
        plan = plan or self.plan
        entry_id = coordinator.config_entry.entry_id
        available = coordinator.data.ports() if coordinator.data is not None else []
        result = {p: "trunk" for p in self._trunk_names((plan["devices"].get("switch_trunks") or {}).get(entry_id, ""), available)}
        for net in plan["networks"]:
            for port in self._trunk_names((net.get("switch_ports") or {}).get(entry_id, ""), available):
                result.setdefault(port, net["id"])
        return result

    @staticmethod
    def _port_key(name: str) -> list[int]:
        return [int(x) for x in re.findall(r"\d+", name)]

    def _with_port(self, plan: dict[str, Any], coordinator: AerohiveCoordinator, port: str, network: str | None) -> dict[str, Any]:
        """A copy of the plan with ``port`` of this switch moved to ``network``."""
        plan = copy.deepcopy(plan)
        entry_id = coordinator.config_entry.entry_id
        available = coordinator.data.ports()

        def edit(spec: str, add: bool) -> str:
            # Ports this switch didn't report (yet) stay in the setup as they were written.
            names: set[str] = set()
            unknown: list[str] = []
            for token in str(spec or "").replace(" ", "").split(","):
                if not token:
                    continue
                first, _, last = token.partition("-")
                if "/" not in token and first.isdigit() and (not last or last.isdigit()):
                    names |= {str(n) for n in range(int(first), int(last or first) + 1)}
                elif found := self._trunk_names(token, available):
                    names |= found
                else:
                    unknown.append(token)
            names.discard(port)
            if add:
                names.add(port)
            return ",".join(filter(None, [netplan.compress_ports(sorted(names, key=self._port_key)), *unknown]))

        trunks = plan["devices"].setdefault("switch_trunks", {})
        trunks[entry_id] = edit(trunks.get(entry_id, ""), network == "trunk")
        for net in plan["networks"]:
            ports = net.setdefault("switch_ports", {})
            ports[entry_id] = edit(ports.get(entry_id, ""), net["id"] == network)
        for key in ("switch_trunks",):
            plan["devices"][key] = {k: v for k, v in plan["devices"][key].items() if v}
        for net in plan["networks"]:
            net["switch_ports"] = {k: v for k, v in net["switch_ports"].items() if v}
        return plan

    async def async_set_port_network(
        self, entry_id: str, port: str, network: str | None, force: bool = False, user: str | None = None
    ) -> list[str]:
        """Put one switch port on a network (None: the switch's default; "trunk": every network, tagged) right away."""
        coordinator = next((c for c in _coordinators(self.hass) if c.config_entry.entry_id == entry_id), None)
        if coordinator is None or coordinator.data is None or not coordinator.last_update_success:
            raise HomeAssistantError("That switch isn't reachable right now")
        if self.role(coordinator) != ROLE_SWITCH:
            raise HomeAssistantError(f"{coordinator.config_entry.title} isn't a switch in the network setup")
        data = coordinator.data
        if port not in data.ports():
            raise HomeAssistantError(f"Port {port} isn't on {coordinator.config_entry.title}")
        if network not in (None, "trunk") and not any(n["id"] == network for n in self.plan["networks"]):
            raise HomeAssistantError("That network isn't in the setup (save the setup first)")
        name = data.hostname or coordinator.config_entry.title
        if network != "trunk" and not force and port in data.uplink_ports() and not getattr(coordinator.client, "is_serial", False):
            raise HomeAssistantError(
                f"Port {port} leads to the router or another switch (uplink). Changing it can cut {name} "
                "and everything behind it off the network. Confirm to change it anyway."
            )
        label = "every network (trunk)" if network == "trunk" else next(
            (n["name"] for n in self.plan["networks"] if n["id"] == network), "the switch's default network (VLAN 1)"
        )
        with coordinator.change(f"changing port {port}'s network"):
            return await self._async_set_port_network_now(coordinator, data, name, port, network, label, user)

    async def _async_set_port_network_now(
        self, coordinator: AerohiveCoordinator, data: Any, name: str, port: str, network: str | None, label: str, user: str | None
    ) -> list[str]:
        async with self._lock:
            if coordinator.is_unifi:
                if self.applied is None:
                    raise HomeAssistantError("Apply the network setup once first: the networks don't exist on the UniFi controller yet")
                key, leader, switches = self._unifi_group(coordinator, self.applied)
                applied = self._with_port(self.applied, coordinator, port, network)
                try:
                    _, notes, managed = await unifi_setup.async_apply(
                        leader.client.controller,  # type: ignore[attr-defined]
                        applied, self.secret, {e: mac for e, (_, mac) in switches.items()}, self.managed.get(key, {}), dt_util.utcnow(),
                    )  # fmt: skip
                except unifi_setup.SetupError as err:
                    raise HomeAssistantError(f"UniFi controller: {err}") from err
                self.managed[key] = managed
                done = [f"{name} port {port}: {label}", *[f"note: {n}" for n in notes]]
                await coordinator.async_request_refresh()
            else:
                kind = "switch" if data.cli == commands.DIALECT_SWITCH else "exos"
                vlans = {v.name: v.vid for v in data.vlans.values()}
                try:
                    cmds = netplan.port_vlan_commands(kind, port, network, self.plan, vlans)
                except ValueError as err:
                    raise HomeAssistantError(str(err)) from err
                await coordinator.async_apply_cli_plan(cmds, [])
                done = [f"{name} port {port}: {label}"]
                applied = self._with_port(self.applied, coordinator, port, network) if self.applied is not None else None
            self.plan = self._with_port(self.plan, coordinator, port, network)
            if self.applied is not None and applied is not None:
                self.applied = applied
            self.sync_uplinks()
            self._log("port_network", f"{name} port {port}: {label}", user)
            await self._async_save()
        return done

    # ------------------------------------------------------------------ UPS power protection

    def power_reading(self) -> power.Reading:
        settings = self.plan["power"]

        def get(entity: str | None) -> Any:
            return self.hass.states.get(entity) if entity else None

        status, charge, runtime = get(settings.get("status_entity")), get(settings.get("charge_entity")), get(settings.get("runtime_entity"))
        return power.reading(
            status.state if status else None,
            charge.state if charge else None,
            runtime.state if runtime else None,
            runtime.attributes.get("unit_of_measurement") if runtime else None,
        )

    @callback
    def _power_watch(self) -> None:
        if self._power_unsub:
            self._power_unsub()
            self._power_unsub = None
        settings = self.plan["power"]
        entities = [e for e in (settings.get("charge_entity"), settings.get("status_entity"), settings.get("runtime_entity")) if e]
        if settings.get("enabled") and entities:
            self._power_unsub = async_track_state_change_event(self.hass, entities, self._power_event)

    @callback
    def _power_event(self, _event: Any) -> None:
        self.hass.async_create_task(self._async_power_check())

    async def _async_power_check(self) -> None:
        settings = self.plan["power"]
        state, why = power.decide(settings, self.power_reading())
        previous = self.power_state["state"]
        if previous in ("shutting_down", "shut_down"):
            if state == "ok":  # mains power is back
                self.power_state.update(state="ok", why=why, since=dt_util.utcnow().isoformat())
                persistent_notification.async_create(
                    self.hass,
                    "Mains power is back. Devices that were shut down stay off until they're powered on again "
                    "(or the UPS cuts and restores their power).",
                    title="Power is back", notification_id=f"{DOMAIN}_ups",
                )  # fmt: skip
                self.hass.bus.async_fire(EVENT_UPS, {"action": "power_back"})
                self._log("ups_power_back", why, "power protection")
                await self._async_save()
            return
        if state == "shutdown":
            if self._power_task is None or self._power_task.done():
                self._power_task = self.hass.async_create_task(self._async_power_shutdown(why))
            return
        if state == "on_battery" and previous != "on_battery":
            persistent_notification.async_create(
                self.hass, f"The UPS is running on battery ({why}). Devices are shut down at {settings['min_charge']}%.",
                title="On battery power", notification_id=f"{DOMAIN}_ups",
            )  # fmt: skip
            self.hass.bus.async_fire(EVENT_UPS, {"action": "on_battery", "why": why})
            self._log("ups_on_battery", why, "power protection")
        elif state == "ok" and previous == "on_battery":
            persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_ups")
            self._log("ups_power_back", why, "power protection")
        if state != previous:
            self.power_state.update(state=state, why=why, since=dt_util.utcnow().isoformat(), steps=[])
            await self._async_save()

    def power_steps(self) -> list[tuple[str, AerohiveCoordinator | None]]:
        """What a shutdown does, in order: (description, device or None)."""
        settings = self.plan["power"]
        by_id = {c.config_entry.entry_id: c for c in _coordinators(self.hass)}
        steps: list[tuple[str, AerohiveCoordinator | None]] = []
        for entry_id in settings["devices"]:
            c = by_id.get(entry_id)
            name = ((c.data.hostname if c and c.data else None) or (c.config_entry.title if c else entry_id))
            steps.append((f"shut down {name}" if c else f"{entry_id}: not available", c))
        if settings.get("ha_host"):
            steps.append(("shut down Home Assistant's own machine", None))
        return steps

    async def _async_power_shutdown(self, why: str) -> None:
        settings = self.plan["power"]
        self.power_state.update(state="shutting_down", why=why, since=dt_util.utcnow().isoformat(), steps=[])
        done: list[str] = self.power_state["steps"]
        persistent_notification.async_create(
            self.hass, f"Shutting devices down before the UPS runs flat: {why}.", title="UPS: shutting down",
            notification_id=f"{DOMAIN}_ups",
        )  # fmt: skip
        self.hass.bus.async_fire(EVENT_UPS, {"action": "shutdown", "why": why})
        self._log("ups_shutdown", why, "power protection")
        await self._async_save()
        steps = self.power_steps()
        for index, (label, coordinator) in enumerate(steps):
            last = index == len(steps) - 1
            if coordinator is not None:
                try:
                    await coordinator.async_power_off()
                    done.append(f"{label}: done")
                except HomeAssistantError as err:
                    done.append(f"{label}: {err}")
            elif label.startswith("shut down Home Assistant"):
                if self.hass.services.has_service("hassio", "host_shutdown"):
                    done.append(f"{label}: started")
                    self.power_state["state"] = "shut_down"
                    await self._async_save()
                    await self.hass.services.async_call("hassio", "host_shutdown", blocking=False)
                    return
                done.append(f"{label}: not possible (needs Home Assistant OS or Supervised)")
            else:
                done.append(label)
            if not last and settings["delay"]:
                await asyncio.sleep(settings["delay"])
        self.power_state["state"] = "shut_down"
        self._log("ups_shutdown_done", "; ".join(done), "power protection")
        await self._async_save()

    async def async_save_power(self, settings: dict[str, Any], user: str | None = None) -> list[str]:
        normalized = power.normalize(settings)
        errors = power.validate(normalized)
        known = {c.config_entry.entry_id: c for c in _coordinators(self.hass)}
        for entry_id in normalized["devices"]:
            c = known.get(entry_id)
            if c is not None and not c.can_shut_down:
                errors.append(f"{c.config_entry.title} can't be shut down from here (OpenWrt and OPNsense only)")
        if errors:
            raise HomeAssistantError("; ".join(errors))
        async with self._lock:
            self.plan["power"] = normalized
            if self.applied is not None:
                self.applied["power"] = dict(normalized)
            self._log("power_protection", "on" if normalized["enabled"] else "off", user)
            await self._async_save()
        self._power_watch()
        await self._async_power_check()
        return []

    # ------------------------------------------------------------------ for the panel

    def state(self) -> dict[str, Any]:
        reading = self.power_reading()
        return {
            "plan": self.plan,
            "power": {**self.power_state, "reading": vars(reading), "steps_planned": [label for label, _ in self.power_steps()]},
            "secrets": self.secrets_set(),
            "devices": [{**d, "can_shut_down": d.get("kind") in ("openwrt", "opnsense")} for d in self.devices()],
            "errors": netplan.validate(self.plan, self.secret),
            "pending": self.pending(),
            "applied_at": self.applied_at,
            "last_results": self.last_results,
            "needs_apply": sorted(self.needs_apply),
            "audit": self.audit[-50:][::-1],
            "now": dt_util.utcnow().isoformat(),
            "portal": {
                "on": self._portal_on(),
                "url": f"http://{netplan.portal_address(self.applied)}:{portal.PORT}/" if self._portal_on() else None,
                "error": self.portal_error,
            },
            "requests": sorted(
                ({**{k: v for k, v in r.items() if k != "token"}, "kind_label": self.kind_label(r["kind"])} for r in self.requests.values()),
                key=lambda r: r["seen"],
                reverse=True,
            ),
        }


async def async_setup_plan(hass: HomeAssistant) -> PlanManager:
    manager = hass.data.get(DATA_PLAN)
    if manager is None:
        manager = PlanManager(hass)
        await manager.async_load()
        hass.data[DATA_PLAN] = manager
    return manager


def get_plan(hass: HomeAssistant) -> PlanManager:
    manager = hass.data.get(DATA_PLAN)
    if manager is None:
        raise HomeAssistantError("The network setup isn't loaded yet")
    return manager
