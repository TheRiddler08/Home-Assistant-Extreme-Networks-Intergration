"""The gatekeeper's settings: config.toml (no secrets) and secrets.toml (root only).

config.toml::

    [server]
    listen = "0.0.0.0"
    port = 8443
    allowed_clients = ["10.10.10.20"]      # Home Assistant's address (required)

    [devices.br100]
    name = "BR100"
    host = "192.168.85.1"
    username = "admin"
    dialect = "hiveos"                     # hiveos, exos or switch (required)
    allow = ["dhcp", "clients"]            # kinds of change Home Assistant may make (default none)
    approve = ["dhcp"]                     # ... of which these wait for your approval here
    max_changes_per_hour = 60
    max_changes_per_minute = 20

    [devices.summit]                       # a switch on its serial console (USB-serial adapter)
    name = "Summit X450e"
    serial_port = "/dev/serial/by-id/usb-FTDI_..."   # instead of host
    baudrate = 9600
    username = "admin"
    dialect = "exos"

secrets.toml::

    [devices.br100]
    password = "..."                       # or key_file = "/etc/aerohive-gatekeeper/keys/br100"

    [devices.summit]
    password = ""                          # a console login may have no password
"""

from __future__ import annotations

import ipaddress
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import policy

CONFIG_DIR = Path("/etc/aerohive-gatekeeper")
DEFAULT_PORT = 8443
DEFAULT_MAX_CHANGES_PER_HOUR = 300
MAX_CHANGES_PER_HOUR_LIMIT = 1000
DEFAULT_MAX_CHANGES_PER_MINUTE = 60
DEFAULT_MAX_REQUESTS_PER_MINUTE = 600
DEFAULT_MAX_IN_FLIGHT = 4
DEFAULT_MAX_WAITING_APPROVALS = 3
DEFAULT_APPROVAL_TIMEOUT = 300
DEFAULT_READER_REQUESTS_PER_MINUTE = 120
STATE_DIR = Path("/var/lib/aerohive-gatekeeper")
APPROVALS_DIR = Path("/var/lib/aerohive-gatekeeper-approvals")
DEVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
SERIAL_PORT_RE = re.compile(r"^/dev/(?:tty(?:USB|ACM|S)\d{1,3}|serial/by-(?:id|path)/[A-Za-z0-9._:+-]{1,200})$")
BAUDRATES = (9600, 19200, 38400, 57600, 115200)
DIALECTS = (policy.DIALECT_HIVEOS, policy.DIALECT_EXOS, policy.DIALECT_SWITCH, policy.DIALECT_WING)


class ConfigError(ValueError):
    """The settings are wrong; the message says which line."""


@dataclass(frozen=True)
class DeviceConfig:
    id: str
    name: str
    host: str
    port: int
    username: str
    allow: frozenset[str]
    max_changes_per_hour: int
    read_only: bool
    dialect: str
    password: str | None = field(default=None, repr=False)
    key_file: str | None = None
    approve: frozenset[str] = frozenset()
    max_changes_per_minute: int = DEFAULT_MAX_CHANGES_PER_MINUTE
    serial_port: str | None = None  # a serial console instead of SSH (host is then just a label)
    baudrate: int = 9600

    @property
    def where(self) -> str:
        """Where the device is reached, for messages."""
        return f"serial console {self.serial_port}" if self.serial_port else f"{self.host}:{self.port}"

    def public(self) -> dict[str, Any]:
        """What Home Assistant may see: no username, password or key."""
        return {
            "id": self.id,
            "name": self.name,
            "host": self.host,
            "dialect": self.dialect,
            "connection": "serial" if self.serial_port else "ssh",
            "allow": sorted(self.allow),
            "approve": sorted(self.approve),
            "read_only": self.read_only,
            "max_changes_per_hour": self.max_changes_per_hour,
            "max_changes_per_minute": self.max_changes_per_minute,
        }


@dataclass(frozen=True)
class ServerConfig:
    listen: str
    port: int
    allowed_clients: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
    known_hosts: Path
    audit_log: Path | None
    max_requests_per_minute: int = DEFAULT_MAX_REQUESTS_PER_MINUTE
    max_in_flight: int = DEFAULT_MAX_IN_FLIGHT
    pending_dir: Path = STATE_DIR / "pending"
    approvals_dir: Path = APPROVALS_DIR
    approval_timeout: int = DEFAULT_APPROVAL_TIMEOUT
    max_waiting_approvals: int = DEFAULT_MAX_WAITING_APPROVALS
    web_listen: str = "127.0.0.1"  # the diagnostics page, reached only through Caddy
    web_port: int = 8081
    # Addresses that may only read (show commands), such as the monitoring dashboard's machine.
    readers: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    reader_requests_per_minute: int = DEFAULT_READER_REQUESTS_PER_MINUTE


ALERT_EVENTS = ("refused", "approval", "changes", "restarts", "reads", "blocked")
DEFAULT_ALERT_EVENTS = ("refused", "approval", "changes", "restarts", "blocked")


@dataclass(frozen=True)
class AlertConfig:
    url: str | None = None  # where to send each notice (the alert device), http:// or https://
    format: str = "text"  # text: a short message as the body; json: the details as JSON
    events: frozenset[str] = frozenset(DEFAULT_ALERT_EVENTS)


@dataclass(frozen=True)
class Config:
    server: ServerConfig
    devices: dict[str, DeviceConfig]
    alerts: AlertConfig = AlertConfig()


def _expect(table: dict[str, Any], known: set[str], where: str) -> None:
    unknown = set(table) - known
    if unknown:
        raise ConfigError(f"{where}: unknown setting(s) {', '.join(sorted(unknown))}")


def _int(value: Any, where: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{where} must be a whole number from {low} to {high}")
    return value


def _str(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        raise ConfigError(f"{where} must be a non-empty single-line text")
    return value.strip()


def parse(raw: dict[str, Any], secrets: dict[str, Any], config_dir: Path = CONFIG_DIR) -> Config:
    _expect(raw, {"server", "devices", "alerts"}, "config.toml")
    srv = raw.get("server", {})
    _expect(
        srv,
        {"listen", "port", "allowed_clients", "known_hosts", "audit_log", "max_requests_per_minute", "max_in_flight",
         "pending_dir", "approvals_dir", "approval_timeout", "max_waiting_approvals", "web_listen", "web_port",
         "readers", "reader_requests_per_minute"},
        "[server]",
    )  # fmt: skip
    clients_raw = srv.get("allowed_clients")
    if not isinstance(clients_raw, list) or not clients_raw:
        raise ConfigError("[server] allowed_clients must list Home Assistant's address, e.g. [\"10.10.10.20\"]")
    try:
        clients = tuple(ipaddress.ip_network(str(c), strict=False) for c in clients_raw)
    except ValueError as err:
        raise ConfigError(f"[server] allowed_clients: {err}") from err
    readers_raw = srv.get("readers", [])
    if not isinstance(readers_raw, list):
        raise ConfigError('[server] readers must be a list of addresses, e.g. ["10.10.10.31"]')
    try:
        readers = tuple(ipaddress.ip_network(str(c), strict=False) for c in readers_raw)
    except ValueError as err:
        raise ConfigError(f"[server] readers: {err}") from err
    for net in readers:
        if any(net.overlaps(c) for c in clients):
            raise ConfigError(f"[server] readers: {net} is also in allowed_clients; an address is one or the other")
    audit = srv.get("audit_log", "/var/log/aerohive-gatekeeper/audit.jsonl")
    server = ServerConfig(
        listen=_str(srv.get("listen", "0.0.0.0"), "[server] listen"),
        port=_int(srv.get("port", DEFAULT_PORT), "[server] port", 1, 65535),
        allowed_clients=clients,
        known_hosts=Path(srv.get("known_hosts", config_dir / "known_hosts")),
        audit_log=Path(audit) if audit else None,
        max_requests_per_minute=_int(srv.get("max_requests_per_minute", DEFAULT_MAX_REQUESTS_PER_MINUTE), "[server] max_requests_per_minute", 1, 6000),
        max_in_flight=_int(srv.get("max_in_flight", DEFAULT_MAX_IN_FLIGHT), "[server] max_in_flight", 1, 32),
        pending_dir=Path(srv.get("pending_dir", STATE_DIR / "pending")),
        approvals_dir=Path(srv.get("approvals_dir", APPROVALS_DIR)),
        approval_timeout=_int(srv.get("approval_timeout", DEFAULT_APPROVAL_TIMEOUT), "[server] approval_timeout", 30, 300),
        max_waiting_approvals=_int(srv.get("max_waiting_approvals", DEFAULT_MAX_WAITING_APPROVALS), "[server] max_waiting_approvals", 1, 10),
        web_listen=_loopback(srv.get("web_listen", "127.0.0.1")),
        web_port=_int(srv.get("web_port", 8081), "[server] web_port", 1, 65535),
        readers=readers,
        reader_requests_per_minute=_int(
            srv.get("reader_requests_per_minute", DEFAULT_READER_REQUESTS_PER_MINUTE), "[server] reader_requests_per_minute", 1, 600
        ),
    )
    alerts = _alerts(raw.get("alerts") or {})

    devices: dict[str, DeviceConfig] = {}
    dev_secrets = secrets.get("devices", {})
    if not isinstance(dev_secrets, dict):
        raise ConfigError("secrets.toml: expected [devices.<id>] tables")
    for dev_id, table in (raw.get("devices") or {}).items():
        where = f"[devices.{dev_id}]"
        if not DEVICE_ID_RE.match(dev_id):
            raise ConfigError(f"{where}: a device id is lower-case letters, digits, - and _ (at most 32)")
        if not isinstance(table, dict):
            raise ConfigError(f"{where} must be a table")
        _expect(
            table,
            {"name", "host", "port", "username", "allow", "approve", "max_changes_per_hour", "max_changes_per_minute", "read_only", "dialect",
             "serial_port", "baudrate"},
            where,
        )  # fmt: skip
        serial_port = table.get("serial_port")
        if serial_port is not None:
            if not isinstance(serial_port, str) or not SERIAL_PORT_RE.match(serial_port):
                raise ConfigError(f"{where} serial_port must be like /dev/ttyUSB0 or /dev/serial/by-id/usb-FTDI_...")
            if "host" in table or "port" in table:
                raise ConfigError(f"{where}: give either serial_port or host (and port), not both")
            if dialect_value := table.get("dialect"):
                if dialect_value not in (policy.DIALECT_EXOS, policy.DIALECT_SWITCH, policy.DIALECT_HIVEOS):
                    raise ConfigError(f"{where}: a serial console works for hiveos, exos and switch devices")
        baudrate = table.get("baudrate", 9600)
        if baudrate not in BAUDRATES or serial_port is None and "baudrate" in table:
            raise ConfigError(f"{where} baudrate goes with serial_port and is one of {', '.join(map(str, BAUDRATES))}")
        allow = table.get("allow", [])
        if not isinstance(allow, list) or any(a not in policy.CATEGORIES for a in allow):
            raise ConfigError(f"{where} allow may only list: {', '.join(policy.CATEGORIES)}")
        approve = table.get("approve", [])
        if not isinstance(approve, list) or any(a not in allow for a in approve):
            raise ConfigError(f"{where} approve may only list kinds that allow lists too")
        # The device's kind of CLI is fixed here, so Home Assistant can't claim another one whose
        # rules happen to let a command through.
        dialect = table.get("dialect")
        if dialect not in DIALECTS:
            raise ConfigError(f"{where} dialect is required: one of {', '.join(DIALECTS)}")
        if dialect == policy.DIALECT_WING and allow:
            raise ConfigError(f"{where}: WiNG access points are read only for now, so allow must be empty")
        read_only = table.get("read_only", False)
        if not isinstance(read_only, bool):
            raise ConfigError(f"{where} read_only must be true or false")
        secret = dev_secrets.get(dev_id, {})
        if not isinstance(secret, dict):
            raise ConfigError(f"secrets.toml {where} must be a table")
        _expect(secret, {"password", "key_file"}, f"secrets.toml {where}")
        password = secret.get("password")
        key_file = secret.get("key_file")
        if serial_port is not None:
            if key_file:
                raise ConfigError(f"secrets.toml {where}: a serial console takes a password (or none), not a key_file")
            if password is not None and not isinstance(password, str):
                raise ConfigError(f"secrets.toml {where} password must be text")
        elif not password and not key_file:
            raise ConfigError(f"secrets.toml {where} needs a password or a key_file")
        devices[dev_id] = DeviceConfig(
            id=dev_id,
            name=_str(table.get("name", dev_id), f"{where} name"),
            host=f"serial:{serial_port}" if serial_port else _str(table.get("host"), f"{where} host"),
            port=_int(table.get("port", 22), f"{where} port", 1, 65535),
            username=_str(table.get("username"), f"{where} username"),
            allow=frozenset(allow),
            max_changes_per_hour=_int(
                table.get("max_changes_per_hour", DEFAULT_MAX_CHANGES_PER_HOUR), f"{where} max_changes_per_hour", 0, MAX_CHANGES_PER_HOUR_LIMIT
            ),
            read_only=read_only,
            dialect=dialect,
            approve=frozenset(approve),
            max_changes_per_minute=_int(
                table.get("max_changes_per_minute", DEFAULT_MAX_CHANGES_PER_MINUTE), f"{where} max_changes_per_minute", 0, MAX_CHANGES_PER_HOUR_LIMIT
            ),
            password=_str(password, f"secrets.toml {where} password") if password else None,
            key_file=_str(key_file, f"secrets.toml {where} key_file") if key_file else None,
            serial_port=serial_port,
            baudrate=baudrate,
        )
    for dev_id in dev_secrets:
        if dev_id not in devices:
            raise ConfigError(f"secrets.toml has [devices.{dev_id}] but config.toml doesn't")
    return Config(server, devices, alerts)


def _loopback(value: Any) -> str:
    """The diagnostics page is served only on this machine; Caddy asks for the login in front of it."""
    text = _str(value, "[server] web_listen")
    try:
        if ipaddress.ip_address(text).is_loopback:
            return text
    except ValueError:
        pass
    raise ConfigError("[server] web_listen must be 127.0.0.1: the diagnostics page is only reached through Caddy, which asks for the login")


def _alerts(table: Any) -> AlertConfig:
    if not isinstance(table, dict):
        raise ConfigError("[alerts] must be a table")
    _expect(table, {"url", "format", "events"}, "[alerts]")
    url = table.get("url")
    if url is not None and (not isinstance(url, str) or not re.match(r"^(?:https?|udp)://[^\s/@]+(/\S*)?$", url)):
        raise ConfigError("[alerts] url must be an http://, https:// or udp:// address, e.g. http://10.10.10.50:8080/alert")
    fmt = table.get("format", "text")
    if fmt not in ("text", "json"):
        raise ConfigError("[alerts] format must be text or json")
    events = table.get("events", list(DEFAULT_ALERT_EVENTS))
    if not isinstance(events, list) or any(e not in ALERT_EVENTS for e in events):
        raise ConfigError(f"[alerts] events may only list: {', '.join(ALERT_EVENTS)}")
    return AlertConfig(url=url, format=fmt, events=frozenset(events))


def load(config_path: Path, secrets_path: Path) -> Config:
    try:
        raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as err:
        raise ConfigError(f"{config_path}: {err}") from err
    try:
        secrets = tomllib.loads(secrets_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        secrets = {}
    except (OSError, tomllib.TOMLDecodeError) as err:
        raise ConfigError(f"{secrets_path}: {err}") from err
    return parse(raw, secrets, config_path.parent)
