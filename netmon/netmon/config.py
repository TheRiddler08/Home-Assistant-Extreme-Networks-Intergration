"""Settings: /etc/netmon/config.toml (root-owned, readable by the service) and secrets.toml.

Everything is checked when the service starts (``netmon check``), so a typo stops it with a clear
message instead of a half-working page.
"""

from __future__ import annotations

import ipaddress
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIG_DIR = Path(os.environ.get("NETMON_CONFIG_DIR", "/etc/netmon"))
KINDS = ("internet", "router", "switch", "ap", "server", "proxmox", "ha", "gatekeeper", "ups", "other")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
DIALECTS = ("hiveos", "exos", "switch", "wing")


class ConfigError(ValueError):
    """A setting is wrong; the message says which and how."""


@dataclass(frozen=True)
class WebConfig:
    listen: str = "127.0.0.1"
    port: int = 8090
    history_hours: int = 24
    sample_seconds: int = 30
    state_dir: Path = Path("/var/lib/netmon")


@dataclass(frozen=True)
class UpsConfig:
    name: str
    title: str
    host: str = "127.0.0.1"
    port: int = 3493
    rated_watts: float | None = None
    plan_watts: float | None = None
    powers: tuple[str, ...] = ()
    poll_seconds: int = 10


@dataclass(frozen=True)
class HostConfig:
    id: str
    name: str
    address: str | None = None
    kind: str = "other"
    tcp_ports: tuple[int, ...] = ()
    gatekeeper: str | None = None  # the gatekeeper's id for this device, to read its ports
    opnsense: bool = False  # this is the OPNsense router read with the API key


@dataclass(frozen=True)
class LinkConfig:
    a: str
    b: str
    label: str | None = None
    port: str | None = None  # the port on a's side, to show its speed and traffic


@dataclass(frozen=True)
class GatekeeperConfig:
    url: str
    poll_seconds: int = 60
    timeout: float = 30.0


@dataclass(frozen=True)
class OpnsenseConfig:
    url: str
    key: str
    secret: str
    verify_tls: bool = False
    poll_seconds: int = 30


@dataclass(frozen=True)
class ProxmoxConfig:
    host: str  # the id in [[hosts]]
    url: str
    node: str
    token_id: str
    secret: str
    verify_tls: bool = False
    poll_seconds: int = 30


@dataclass(frozen=True)
class PingConfig:
    interval_seconds: int = 15
    timeout_seconds: float = 2.0


@dataclass(frozen=True)
class Config:
    web: WebConfig
    ups: tuple[UpsConfig, ...]
    hosts: tuple[HostConfig, ...]
    links: tuple[LinkConfig, ...]
    gatekeeper: GatekeeperConfig | None
    opnsense: OpnsenseConfig | None
    ping: PingConfig
    local_interfaces: tuple[str, ...] = ()
    this_host: str | None = None
    proxmox: tuple[ProxmoxConfig, ...] = ()  # the host id of this VM, so its own traffic shows on its node

    def host(self, host_id: str) -> HostConfig | None:
        return next((h for h in self.hosts if h.id == host_id), None)


def _expect(table: Any, keys: set[str], where: str) -> dict[str, Any]:
    if not isinstance(table, dict):
        raise ConfigError(f"{where} must be a table")
    extra = set(table) - keys
    if extra:
        raise ConfigError(f"{where}: unknown setting {', '.join(sorted(extra))} (known: {', '.join(sorted(keys))})")
    return table


def _int(value: Any, where: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ConfigError(f"{where} must be a whole number from {lo} to {hi}")
    return value


def _num(value: Any, where: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not lo <= value <= hi:
        raise ConfigError(f"{where} must be a number from {lo:g} to {hi:g}")
    return float(value)


def _str(value: Any, where: str, pattern: re.Pattern[str] | None = None) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ConfigError(f"{where} must be a text")
    if pattern and not pattern.match(value):
        raise ConfigError(f"{where} '{value}' must be lower-case letters, digits, - and _ (up to 32)")
    return value.strip()


def _address(value: Any, where: str) -> str:
    text = _str(value, where)
    try:
        ipaddress.ip_address(text)
    except ValueError:
        if not re.match(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$", text):
            raise ConfigError(f"{where} '{text}' must be an IP address or a host name") from None
    return text


def _http_url(value: Any, where: str, schemes: tuple[str, ...]) -> str:
    text = _str(value, where).rstrip("/")
    match = re.match(r"^(https?)://([A-Za-z0-9.\-\[\]:]+)$", text)
    if not match or match.group(1) not in schemes:
        raise ConfigError(f"{where} must look like {schemes[0]}://ADDRESS:PORT, with nothing after the port")
    return text


def parse(raw: dict[str, Any], secrets: dict[str, Any] | None = None) -> Config:
    secrets = secrets or {}
    _expect(raw, {"web", "ups", "hosts", "links", "gatekeeper", "opnsense", "ping", "local", "proxmox"}, "config.toml")

    w = _expect(raw.get("web", {}), {"listen", "port", "history_hours", "sample_seconds", "state_dir"}, "[web]")
    web = WebConfig(
        listen=_address(w.get("listen", "127.0.0.1"), "[web] listen"),
        port=_int(w.get("port", 8090), "[web] port", 1, 65535),
        history_hours=_int(w.get("history_hours", 24), "[web] history_hours", 1, 168),
        sample_seconds=_int(w.get("sample_seconds", 30), "[web] sample_seconds", 5, 600),
        state_dir=Path(w.get("state_dir", "/var/lib/netmon")),
    )

    hosts: list[HostConfig] = []
    for i, h in enumerate(raw.get("hosts", [])):
        where = f"[[hosts]] number {i + 1}"
        _expect(h, {"id", "name", "address", "kind", "tcp_ports", "gatekeeper", "opnsense"}, where)
        host_id = _str(h.get("id"), f"{where} id", ID_RE)
        kind = h.get("kind", "other")
        if kind not in KINDS:
            raise ConfigError(f"{where} kind must be one of {', '.join(KINDS)}")
        ports = h.get("tcp_ports", [])
        if not isinstance(ports, list):
            raise ConfigError(f"{where} tcp_ports must be a list, e.g. [22, 443]")
        gk = h.get("gatekeeper")
        hosts.append(
            HostConfig(
                id=host_id, name=_str(h.get("name", host_id), f"{where} name"),
                address=_address(h["address"], f"{where} address") if "address" in h else None, kind=kind,
                tcp_ports=tuple(_int(p, f"{where} tcp_ports", 1, 65535) for p in ports),
                gatekeeper=_str(gk, f"{where} gatekeeper", ID_RE) if gk is not None else None,
                opnsense=bool(h.get("opnsense", False)),
            )  # fmt: skip
        )
    ids = [h.id for h in hosts]
    if len(ids) != len(set(ids)):
        raise ConfigError("[[hosts]]: two hosts have the same id")
    if sum(h.opnsense for h in hosts) > 1:
        raise ConfigError("[[hosts]]: only one host can be the OPNsense router (opnsense = true)")

    ups: list[UpsConfig] = []
    for i, u in enumerate(raw.get("ups", [])):
        where = f"[[ups]] number {i + 1}"
        _expect(u, {"name", "title", "host", "port", "rated_watts", "plan_watts", "powers", "poll_seconds"}, where)
        name = _str(u.get("name"), f"{where} name")
        if not re.match(r"^[A-Za-z0-9_.-]{1,64}$", name):
            raise ConfigError(f"{where} name must be the UPS name in NUT's ups.conf (letters, digits, . _ -)")
        powers = u.get("powers", [])
        if not isinstance(powers, list) or any(p not in ids for p in powers):
            raise ConfigError(f"{where} powers must list ids from [[hosts]]")
        rated = _num(u["rated_watts"], f"{where} rated_watts", 1, 100000) if "rated_watts" in u else None
        plan = _num(u["plan_watts"], f"{where} plan_watts", 1, 100000) if "plan_watts" in u else None
        if rated and plan and plan > rated:
            raise ConfigError(f"{where} plan_watts can't be more than rated_watts")
        ups.append(
            UpsConfig(
                name=name, title=_str(u.get("title", name), f"{where} title"), host=_address(u.get("host", "127.0.0.1"), f"{where} host"),
                port=_int(u.get("port", 3493), f"{where} port", 1, 65535), rated_watts=rated, plan_watts=plan,
                powers=tuple(powers), poll_seconds=_int(u.get("poll_seconds", 10), f"{where} poll_seconds", 2, 600),
            )  # fmt: skip
        )
    if len({u.name + u.host for u in ups}) != len(ups):
        raise ConfigError("[[ups]]: the same UPS is listed twice")

    links: list[LinkConfig] = []
    for i, link in enumerate(raw.get("links", [])):
        where = f"[[links]] number {i + 1}"
        _expect(link, {"from", "to", "label", "port"}, where)
        a, b = link.get("from"), link.get("to")
        if a not in ids or b not in ids or a == b:
            raise ConfigError(f"{where} from and to must be two different ids from [[hosts]]")
        links.append(
            LinkConfig(
                a=a, b=b, label=_str(link["label"], f"{where} label") if "label" in link else None,
                port=_str(link["port"], f"{where} port") if "port" in link else None,
            )  # fmt: skip
        )

    gatekeeper = None
    if "gatekeeper" in raw:
        g = _expect(raw["gatekeeper"], {"url", "poll_seconds", "timeout"}, "[gatekeeper]")
        gatekeeper = GatekeeperConfig(
            url=_http_url(g.get("url"), "[gatekeeper] url", ("http", "https")),
            poll_seconds=_int(g.get("poll_seconds", 60), "[gatekeeper] poll_seconds", 15, 3600),
            timeout=_num(g.get("timeout", 30), "[gatekeeper] timeout", 2, 120),
        )

    opnsense = None
    if "opnsense" in raw:
        o = _expect(raw["opnsense"], {"url", "verify_tls", "poll_seconds"}, "[opnsense]")
        s = secrets.get("opnsense") if isinstance(secrets.get("opnsense"), dict) else {}
        key, secret = s.get("key"), s.get("secret")
        if not key or not secret or not isinstance(key, str) or not isinstance(secret, str):
            raise ConfigError("[opnsense] needs its read-only API key and secret in secrets.toml under [opnsense]")
        opnsense = OpnsenseConfig(
            url=_http_url(o.get("url"), "[opnsense] url", ("https",)), key=key, secret=secret,
            verify_tls=bool(o.get("verify_tls", False)),
            poll_seconds=_int(o.get("poll_seconds", 30), "[opnsense] poll_seconds", 10, 3600),
        )  # fmt: skip

    proxmox: list[ProxmoxConfig] = []
    pve_secrets = secrets.get("proxmox") if isinstance(secrets.get("proxmox"), dict) else {}
    for i, x in enumerate(raw.get("proxmox", [])):
        where = f"[[proxmox]] number {i + 1}"
        _expect(x, {"host", "url", "node", "verify_tls", "poll_seconds"}, where)
        host_id = x.get("host")
        if host_id not in ids:
            raise ConfigError(f"{where} host must be an id from [[hosts]] (the Proxmox machine)")
        node = _str(x.get("node"), f"{where} node")
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$", node):
            raise ConfigError(f"{where} node must be the node's name as Proxmox shows it, e.g. pve")
        tok = pve_secrets.get(host_id) if isinstance(pve_secrets.get(host_id), dict) else {}
        token_id, secret = tok.get("token_id"), tok.get("secret")
        if not isinstance(token_id, str) or not re.match(r"^[^\s!@]+@[^\s!]+![A-Za-z0-9_-]+$", token_id) or not isinstance(secret, str) or not secret:
            raise ConfigError(f"{where} needs [proxmox.{host_id}] token_id (like netmon@pve!dashboard) and secret in secrets.toml")
        proxmox.append(
            ProxmoxConfig(
                host=host_id, url=_http_url(x.get("url"), f"{where} url", ("https",)), node=node, token_id=token_id, secret=secret,
                verify_tls=bool(x.get("verify_tls", False)), poll_seconds=_int(x.get("poll_seconds", 30), f"{where} poll_seconds", 10, 3600),
            )  # fmt: skip
        )
    if len({x.host for x in proxmox}) != len(proxmox):
        raise ConfigError("[[proxmox]]: the same host is listed twice")

    p = _expect(raw.get("ping", {}), {"interval_seconds", "timeout_seconds"}, "[ping]")
    ping = PingConfig(
        interval_seconds=_int(p.get("interval_seconds", 15), "[ping] interval_seconds", 5, 3600),
        timeout_seconds=_num(p.get("timeout_seconds", 2), "[ping] timeout_seconds", 0.2, 10),
    )

    loc = _expect(raw.get("local", {}), {"interfaces", "host"}, "[local]")
    ifaces = loc.get("interfaces", [])
    if not isinstance(ifaces, list) or not all(isinstance(x, str) and re.match(r"^[A-Za-z0-9_.@-]{1,15}$", x) for x in ifaces):
        raise ConfigError("[local] interfaces must list interface names, e.g. [\"ens18\"]")
    this_host = loc.get("host")
    if this_host is not None and this_host not in ids:
        raise ConfigError("[local] host must be an id from [[hosts]] (this machine)")

    return Config(
        web=web, ups=tuple(ups), hosts=tuple(hosts), links=tuple(links), gatekeeper=gatekeeper, opnsense=opnsense,
        ping=ping, local_interfaces=tuple(ifaces), this_host=this_host, proxmox=tuple(proxmox),
    )  # fmt: skip


def load(config_dir: Path = CONFIG_DIR) -> Config:
    """Read config.toml and secrets.toml (secrets: systemd's credential copy when it's there)."""
    try:
        raw = tomllib.loads((config_dir / "config.toml").read_text(encoding="utf-8"))
    except FileNotFoundError as err:
        raise ConfigError(f"no settings file at {config_dir / 'config.toml'}") from err
    except tomllib.TOMLDecodeError as err:
        raise ConfigError(f"config.toml: {err}") from err
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    secrets_path = Path(cred_dir) / "secrets.toml" if cred_dir else config_dir / "secrets.toml"
    secrets: dict[str, Any] = {}
    if secrets_path.exists():
        try:
            secrets = tomllib.loads(secrets_path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as err:
            raise ConfigError(f"secrets.toml: {err}") from err
    return parse(raw, secrets)
