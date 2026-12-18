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
    allow = ["dhcp"]                       # kinds of change Home Assistant may make (default none)
    max_changes_per_hour = 60

secrets.toml::

    [devices.br100]
    password = "..."                       # or key_file = "/etc/aerohive-gatekeeper/keys/br100"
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
DEVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
DIALECTS = (policy.DIALECT_HIVEOS, policy.DIALECT_EXOS, policy.DIALECT_SWITCH)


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
    dialect: str | None
    password: str | None = field(default=None, repr=False)
    key_file: str | None = None

    def public(self) -> dict[str, Any]:
        """What Home Assistant may see: no username, password or key."""
        return {
            "id": self.id,
            "name": self.name,
            "host": self.host,
            "allow": sorted(self.allow),
            "read_only": self.read_only,
            "max_changes_per_hour": self.max_changes_per_hour,
        }


@dataclass(frozen=True)
class ServerConfig:
    listen: str
    port: int
    allowed_clients: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
    cert_file: Path
    key_file: Path
    token_file: Path
    known_hosts: Path
    audit_log: Path | None


@dataclass(frozen=True)
class Config:
    server: ServerConfig
    devices: dict[str, DeviceConfig]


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
    _expect(raw, {"server", "devices"}, "config.toml")
    srv = raw.get("server", {})
    _expect(srv, {"listen", "port", "allowed_clients", "cert_file", "key_file", "token_file", "known_hosts", "audit_log"}, "[server]")
    clients_raw = srv.get("allowed_clients")
    if not isinstance(clients_raw, list) or not clients_raw:
        raise ConfigError("[server] allowed_clients must list Home Assistant's address, e.g. [\"10.10.10.20\"]")
    try:
        clients = tuple(ipaddress.ip_network(str(c), strict=False) for c in clients_raw)
    except ValueError as err:
        raise ConfigError(f"[server] allowed_clients: {err}") from err
    audit = srv.get("audit_log", "/var/log/aerohive-gatekeeper/audit.jsonl")
    server = ServerConfig(
        listen=_str(srv.get("listen", "0.0.0.0"), "[server] listen"),
        port=_int(srv.get("port", DEFAULT_PORT), "[server] port", 1, 65535),
        allowed_clients=clients,
        cert_file=Path(srv.get("cert_file", config_dir / "tls" / "cert.pem")),
        key_file=Path(srv.get("key_file", config_dir / "tls" / "key.pem")),
        token_file=Path(srv.get("token_file", config_dir / "token.sha256")),
        known_hosts=Path(srv.get("known_hosts", config_dir / "known_hosts")),
        audit_log=Path(audit) if audit else None,
    )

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
        _expect(table, {"name", "host", "port", "username", "allow", "max_changes_per_hour", "read_only", "dialect"}, where)
        allow = table.get("allow", [])
        if not isinstance(allow, list) or any(a not in policy.CATEGORIES for a in allow):
            raise ConfigError(f"{where} allow may only list: {', '.join(policy.CATEGORIES)}")
        dialect = table.get("dialect")
        if dialect is not None and dialect not in DIALECTS:
            raise ConfigError(f"{where} dialect must be one of {', '.join(DIALECTS)}")
        read_only = table.get("read_only", False)
        if not isinstance(read_only, bool):
            raise ConfigError(f"{where} read_only must be true or false")
        secret = dev_secrets.get(dev_id, {})
        if not isinstance(secret, dict):
            raise ConfigError(f"secrets.toml {where} must be a table")
        _expect(secret, {"password", "key_file"}, f"secrets.toml {where}")
        password = secret.get("password")
        key_file = secret.get("key_file")
        if not password and not key_file:
            raise ConfigError(f"secrets.toml {where} needs a password or a key_file")
        devices[dev_id] = DeviceConfig(
            id=dev_id,
            name=_str(table.get("name", dev_id), f"{where} name"),
            host=_str(table.get("host"), f"{where} host"),
            port=_int(table.get("port", 22), f"{where} port", 1, 65535),
            username=_str(table.get("username"), f"{where} username"),
            allow=frozenset(allow),
            max_changes_per_hour=_int(
                table.get("max_changes_per_hour", DEFAULT_MAX_CHANGES_PER_HOUR), f"{where} max_changes_per_hour", 0, MAX_CHANGES_PER_HOUR_LIMIT
            ),
            read_only=read_only,
            dialect=dialect,
            password=_str(password, f"secrets.toml {where} password") if password else None,
            key_file=_str(key_file, f"secrets.toml {where} key_file") if key_file else None,
        )
    for dev_id in dev_secrets:
        if dev_id not in devices:
            raise ConfigError(f"secrets.toml has [devices.{dev_id}] but config.toml doesn't")
    return Config(server, devices)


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
