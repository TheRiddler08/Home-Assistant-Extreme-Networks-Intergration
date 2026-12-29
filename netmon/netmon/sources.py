"""Where the network data comes from, besides ping and the UPS.

* **The gatekeeper**, as a read-only address (``readers`` in the gatekeeper's config.toml): the
  dashboard asks it for ``show ...`` output and parses it with the integration's own parsers. It
  never holds a device password and can't change anything; the gatekeeper refuses every non-read.
* **Proxmox**, with an API token that has only the PVEAuditor role: the host's load and its VMs.
* **OPNsense**, with a read-only API key (the same kind as step 6b of docs/opnsense-lockdown.md):
  its interfaces with link speed and byte counters, and gateway delay and loss.
"""

from __future__ import annotations

import base64
import json
import re
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from .core import parsers
from .probes import RateMeter

MAX_DETAIL_READS = 16  # per device and poll, so a 48-port switch doesn't use up the read limit
LLDP_EVERY = 5  # polls


class SourceError(Exception):
    pass


@dataclass
class Port:
    name: str
    up: bool | None = None
    speed_mbps: int | None = None
    rx_bps: float | None = None
    tx_bps: float | None = None
    rx_bytes: int | None = None
    tx_bytes: int | None = None
    label: str | None = None
    neighbor: str | None = None  # LLDP system name
    neighbor_address: str | None = None
    neighbor_port: str | None = None
    neighbor_kind: str | None = None  # ap | network | None

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if k not in ("rx_bytes", "tx_bytes")}


@dataclass
class DeviceReading:
    id: str
    name: str
    dialect: str
    ok: bool = False
    error: str | None = None
    hostname: str | None = None
    ports: dict[str, Port] = field(default_factory=dict)
    clients: int | None = None
    read_at: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "dialect": self.dialect, "ok": self.ok, "error": self.error,
            "hostname": self.hostname, "clients": self.clients, "read_at": self.read_at,
            "ports": [p.as_dict() for p in self.ports.values()],
        }  # fmt: skip


def _speed(text: str | None) -> int | None:
    if not text:
        return None
    match = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([GgMm])?", str(text))
    if not match:
        return None
    number = float(match.group(1))
    return int(number * 1000) if (match.group(2) or "").lower() == "g" else int(number)


def _neighbor_kind(n: Any) -> str | None:
    if n.is_access_point:
        return "ap"
    if n.is_network_device:
        return "network"
    return None


class GatekeeperReader:
    """Reads ports, traffic, neighbours and client counts through the gatekeeper, read only."""

    def __init__(self, url: str, timeout: float = 30.0, opener: Any = None) -> None:
        self.url = url.rstrip("/")
        self.timeout = timeout
        self._open = opener or urllib.request.build_opener(urllib.request.ProxyHandler({})).open
        self.rates = RateMeter()
        self._polls: dict[str, int] = {}
        self._lldp: dict[str, dict[str, Any]] = {}

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{self.url}{path}", data=data, method=method, headers={"Content-Type": "application/json"})
        try:
            with self._open(req, timeout=self.timeout) as resp:
                return json.loads(resp.read(4_000_000) or b"{}")
        except urllib.error.HTTPError as err:
            try:
                message = json.loads(err.read(65536)).get("message", "")
            except (ValueError, OSError):
                message = ""
            raise SourceError(f"gatekeeper answered {err.code}: {message or err.reason}") from err
        except (urllib.error.URLError, OSError, ValueError) as err:
            raise SourceError(f"can't reach the gatekeeper: {getattr(err, 'reason', err)}") from err

    def devices(self) -> list[dict[str, Any]]:
        return list(self._request("GET", "/v1/devices").get("devices", []))

    def run(self, device: str, command: str) -> str:
        return str(self._request("POST", f"/v1/devices/{device}/run", {"command": command, "timeout": 30}).get("output", ""))

    def _optional(self, device: str, command: str) -> str | None:
        try:
            out = self.run(device, command)
        except SourceError as err:
            if "422" in str(err):  # the device didn't know the command
                return None
            raise
        return None if parsers.is_unsupported_command(out) else out

    def read(self, device: dict[str, Any]) -> DeviceReading:
        dev_id, dialect = str(device.get("id")), str(device.get("dialect"))
        reading = DeviceReading(id=dev_id, name=str(device.get("name") or dev_id), dialect=dialect)
        poll = self._polls.get(dev_id, 0)
        self._polls[dev_id] = poll + 1
        try:
            if dialect == "exos":
                self._exos(reading, poll)
            elif dialect == "switch":
                self._switch(reading, poll)
            elif dialect == "hiveos":
                self._hiveos(reading, poll)
            elif dialect == "wing":
                out = self._optional(dev_id, "show wireless client")
                reading.clients = len(parsers.parse_wing_clients(out)) if out else None
            reading.ok = True
        except SourceError as err:
            reading.error = str(err)
        state = device.get("state") or {}
        reading.hostname = state.get("hostname")
        reading.read_at = time.time()
        now = time.monotonic()
        for port in reading.ports.values():
            port.rx_bps, port.tx_bps = self.rates.update(f"{dev_id}/{port.name}", port.rx_bytes, port.tx_bytes, now)
        for name, info in self._lldp.get(dev_id, {}).items():
            if name in reading.ports:
                p = reading.ports[name]
                p.neighbor, p.neighbor_address, p.neighbor_port, p.neighbor_kind = info["name"], info["address"], info["port"], info["kind"]
        return reading

    def _keep_lldp(self, dev_id: str, neighbors: dict[str, Any]) -> None:
        self._lldp[dev_id] = {
            str(port).strip().lower(): {
                "name": n.system_name or n.chassis_id, "address": n.management_address, "port": n.port_description or n.port_id,
                "kind": _neighbor_kind(n),
            }
            for port, n in neighbors.items()
        }  # fmt: skip

    def _exos(self, r: DeviceReading, poll: int) -> None:
        ports = parsers.parse_exos_ports(self.run(r.id, "show ports no-refresh"))
        for name, iface in ports.items():
            r.ports[name] = Port(name=name, up=iface.is_up, speed_mbps=_speed(iface.speed), label=iface.extra.get("display_string"))
        if out := self._optional(r.id, "show ports statistics no-refresh"):
            for name, det in parsers.parse_exos_port_statistics(out).items():
                if name in r.ports:
                    r.ports[name].rx_bytes, r.ports[name].tx_bytes = det.rx_bytes, det.tx_bytes
        if poll % LLDP_EVERY == 0 and (out := self._optional(r.id, "show lldp neighbors")):
            self._keep_lldp(r.id, parsers.parse_exos_lldp_neighbors(out))

    def _switch(self, r: DeviceReading, poll: int) -> None:
        ports = parsers.parse_show_port_all(self.run(r.id, "show port all"))
        for name, iface in ports.items():
            r.ports[name] = Port(name=name, up=iface.is_up, speed_mbps=_speed(iface.speed))
        for name in [n for n, p in r.ports.items() if p.up][:MAX_DETAIL_READS]:
            if out := self._optional(r.id, f"show interface ethernet {name}"):
                det = parsers.parse_show_interface_detail(out, name)
                r.ports[name].rx_bytes, r.ports[name].tx_bytes = det.rx_bytes, det.tx_bytes
        if poll % LLDP_EVERY == 0 and (out := self._optional(r.id, "show lldp remote-device all")):
            self._keep_lldp(r.id, parsers.parse_lldp_neighbors(out))

    def _hiveos(self, r: DeviceReading, poll: int) -> None:
        interfaces = parsers.parse_show_interface(self.run(r.id, "show interface"))
        for name, iface in interfaces.items():
            if iface.is_port:
                r.ports[name] = Port(name=name, up=iface.is_up, speed_mbps=_speed(iface.speed))
        for name in list(r.ports)[:MAX_DETAIL_READS]:
            if out := self._optional(r.id, f"show interface {name}"):
                det = parsers.parse_show_interface_detail(out, name)
                port = r.ports[name]
                port.rx_bytes, port.tx_bytes = det.rx_bytes, det.tx_bytes
                port.speed_mbps = port.speed_mbps or det.speed_mbps
        if any(i.is_radio for i in interfaces.values()) and (out := self._optional(r.id, "show station")):
            r.clients = len(parsers.parse_show_station(out))
        if poll % LLDP_EVERY == 0 and (out := self._optional(r.id, "show lldp neighbor")):
            self._keep_lldp(r.id, parsers.parse_lldp_neighbors(out))


# ---------------------------------------------------------------------- OPNsense

_SPEED_RE = re.compile(r"(\d+)(G?)base", re.IGNORECASE)


def _rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        rows = payload.get("rows", payload.get("items", payload))
        if isinstance(rows, dict):
            rows = [dict(v, _key=k) if isinstance(v, dict) else {} for k, v in rows.items()]
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    return [r for r in payload if isinstance(r, dict)] if isinstance(payload, list) else []


def _int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def parse_opnsense_interfaces(payload: Any) -> dict[str, dict[str, Any]]:
    """interfaces/overview/interfaces_info -> {device: {...}} for assigned interfaces (VLANs included)."""
    out: dict[str, dict[str, Any]] = {}
    for row in _rows(payload):
        device = str(row.get("device") or row.get("_key") or "").strip()
        if not device or device.startswith(("lo", "pflog", "pfsync", "enc", "ovpn", "wg", "tun", "gif")):
            continue
        if not row.get("identifier") and not row.get("is_physical"):
            continue
        stats = row.get("statistics") if isinstance(row.get("statistics"), dict) else {}
        media = str(row.get("media") or "")
        speed = None
        if m := _SPEED_RE.search(media):
            speed = int(m.group(1)) * (1000 if m.group(2) else 1)
        status = str(row.get("status") or "").lower()

        def stat(*names: str) -> int | None:
            return next((_int(stats[n]) for n in names if n in stats), None)

        out[device] = {
            "device": device, "label": str(row.get("description") or row.get("identifier") or device),
            "identifier": str(row.get("identifier") or "") or None, "up": status in ("up", "active") if status else None,
            "speed_mbps": speed, "address": str(row.get("addr4") or "") or None,
            "wan": row.get("identifier") == "wan" or bool(row.get("gateways")),
            "rx_bytes": stat("bytes received", "bytes_received", "ibytes"),
            "tx_bytes": stat("bytes transmitted", "bytes_transmitted", "obytes"),
        }  # fmt: skip
    return out


def parse_opnsense_gateways(payload: Any) -> list[dict[str, Any]]:
    result = []
    for row in _rows(payload):
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        status = str(row.get("status") or "").lower() or None

        def ms(value: Any) -> float | None:
            m = re.match(r"^\s*([\d.]+)", str(value or ""))
            return float(m.group(1)) if m else None

        result.append({
            "name": name, "online": None if status is None else status in ("none", "online", "up"),
            "status": status, "delay_ms": ms(row.get("delay")), "loss_percent": ms(row.get("loss")),
        })  # fmt: skip
    return result


class OpnsenseReader:
    INTERFACES = "interfaces/overview/interfaces_info/1"
    GATEWAYS = "routes/gateway/status"

    def __init__(self, url: str, key: str, secret: str, verify_tls: bool = False, opener: Any = None) -> None:
        self.url = url.rstrip("/")
        self._auth = "Basic " + base64.b64encode(f"{key}:{secret}".encode()).decode()
        self._open = opener or _tls_opener(verify_tls)
        self.rates = RateMeter()

    def _get(self, path: str) -> Any:
        req = urllib.request.Request(f"{self.url}/api/{path}", headers={"Authorization": self._auth, "Accept": "application/json"})
        try:
            with self._open(req, timeout=20) as resp:
                return json.loads(resp.read(8_000_000) or b"null")
        except urllib.error.HTTPError as err:
            hint = " (the API key needs the privilege for this page)" if err.code in (401, 403) else ""
            raise SourceError(f"OPNsense answered {err.code} for {path}{hint}") from err
        except (urllib.error.URLError, OSError, ValueError) as err:
            raise SourceError(f"can't reach OPNsense: {getattr(err, 'reason', err)}") from err

    def read(self) -> dict[str, Any]:
        result: dict[str, Any] = {"ok": False, "error": None, "interfaces": [], "gateways": [], "read_at": time.time()}
        errors = []
        try:
            now = time.monotonic()
            for dev, info in parse_opnsense_interfaces(self._get(self.INTERFACES)).items():
                info["rx_bps"], info["tx_bps"] = self.rates.update(dev, info.pop("rx_bytes"), info.pop("tx_bytes"), now)
                result["interfaces"].append(info)
            result["ok"] = True
        except SourceError as err:
            errors.append(str(err))
        try:
            result["gateways"] = parse_opnsense_gateways(self._get(self.GATEWAYS))
        except SourceError as err:
            errors.append(str(err))
        result["error"] = "; ".join(errors) or None
        return result


# ---------------------------------------------------------------------- Proxmox


def _tls_opener(verify_tls: bool) -> Any:
    ctx = ssl.create_default_context()
    if not verify_tls:  # Proxmox's and OPNsense's own certificates are self-signed on most home networks
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx)).open


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


class ProxmoxReader:
    """A Proxmox host's own load and its VMs and containers, with an API token that can only look
    (role PVEAuditor). It starts, stops and changes nothing."""

    def __init__(self, url: str, node: str, token_id: str, secret: str, verify_tls: bool = False, opener: Any = None) -> None:
        self.url, self.node = url.rstrip("/"), node
        self._auth = f"PVEAPIToken={token_id}={secret}"
        self._open = opener or _tls_opener(verify_tls)

    def _get(self, path: str) -> Any:
        req = urllib.request.Request(f"{self.url}/api2/json/{path}", headers={"Authorization": self._auth, "Accept": "application/json"})
        try:
            with self._open(req, timeout=15) as resp:
                return (json.loads(resp.read(4_000_000) or b"{}") or {}).get("data")
        except urllib.error.HTTPError as err:
            hint = " (check the token and that it has the PVEAuditor role)" if err.code in (401, 403) else ""
            raise SourceError(f"Proxmox answered {err.code}{hint}") from err
        except (urllib.error.URLError, OSError, ValueError, AttributeError) as err:
            raise SourceError(f"can't reach Proxmox: {getattr(err, 'reason', err)}") from err

    def read(self) -> dict[str, Any]:
        result: dict[str, Any] = {"ok": False, "error": None, "node": self.node, "guests": [], "read_at": time.time()}
        try:
            st = self._get(f"nodes/{self.node}/status") or {}
            mem = st.get("memory") if isinstance(st.get("memory"), dict) else {}
            cpu = _num(st.get("cpu"))
            result.update(
                cpu_percent=None if cpu is None else round(cpu * 100, 1), memory_used=_num(mem.get("used")),
                memory_total=_num(mem.get("total")), uptime=_num(st.get("uptime")), version=st.get("pveversion"),
            )  # fmt: skip
            for kind in ("qemu", "lxc"):
                for g in self._get(f"nodes/{self.node}/{kind}") or []:
                    if not isinstance(g, dict):
                        continue
                    gcpu = _num(g.get("cpu"))
                    result["guests"].append({
                        "id": g.get("vmid"), "name": str(g.get("name") or g.get("vmid")), "kind": "VM" if kind == "qemu" else "container",
                        "running": g.get("status") == "running", "cpu_percent": None if gcpu is None else round(gcpu * 100, 1),
                        "memory_used": _num(g.get("mem")), "memory_total": _num(g.get("maxmem")), "uptime": _num(g.get("uptime")),
                    })  # fmt: skip
            result["guests"].sort(key=lambda g: (not g["running"], str(g["name"]).lower()))
            result["ok"] = True
        except SourceError as err:
            result["error"] = str(err)
        return result
