"""What the gatekeeper lets Home Assistant run on a device: deny by default.

Every command is put in one kind:

* a read: a single-line ``show ...`` command (always allowed),
* a change in one category (``wifi``, ``keys``, ``ports``, ``poe``, ``vlans``, ``dhcp``,
  ``clients``), allowed only when the device's ``allow`` list names that category,
* saving the configuration, allowed when the device allows any change,
* moving between CLI modes on an SR switch (``configure``, ``interface 1/0/3``, ``exit``),
* anything else: refused. That covers every command the integration doesn't send itself, such as
  accounts and passwords for logging in, management addresses, routes, SSH and SNMP settings,
  firmware, resets and restoring whole configurations.

The patterns match the exact shapes of the commands the integration builds (commands.py,
netplan.py), not just their first word. A few dangerous shapes are refused even if a pattern
would let them through (``ALWAYS_REFUSED``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .core import commands

DIALECT_HIVEOS = "hiveos"
DIALECT_EXOS = "exos"
DIALECT_SWITCH = "switch"

CATEGORIES = ("wifi", "keys", "ports", "poe", "vlans", "dhcp", "clients", "restart")
MAX_COMMAND_LENGTH = 512

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_NAME = r'(?:"(?:[^"\\]|\\.)*"|[^\s"]+)'  # an SSID or object name, quoted when it has spaces
_EXOS_PORTS = r"[\d:,\-]+"
_HIVE_ETH = r"eth\d+(?:/\d+)?"
_SR_PORT = r"\d+/\d+/\d+(?:-\d+/\d+/\d+)?"


def _rx(*patterns: str) -> list[re.Pattern[str]]:
    return [re.compile(p + r"\Z") for p in patterns]


CHANGES: dict[str, dict[str, list[re.Pattern[str]]]] = {
    DIALECT_HIVEOS: {
        "wifi": _rx(
            rf"(?:no )?ssid {_NAME}",
            rf"(?:no )?ssid {_NAME} (?:hide-ssid|max-client \d{{1,4}}|security-object {_NAME})",
            rf"(?:no )?security-object {_NAME}",
            rf"(?:no )?security-object {_NAME} (?:default-user-profile-attr \d{{1,4}}|security private-psk)",
            rf"security-object {_NAME} security protocol-suite [\w\-]+ ascii-key {_NAME}",
            rf"(?:no )?interface wifi\d(?:\.\d{{1,2}})? ssid {_NAME}",
            r"(?:no )?user-profile [\w\-]+ qos-policy [\w\-]+ vlan-id \d{1,4} attribute \d{1,4}",
        ),
        "keys": _rx(
            rf"(?:no )?ssid {_NAME} user-group [\w\-]+",
            r"no user [\w\-]+",
            r"user [\w\-]+ group [\w\-]+",
            rf"user [\w\-]+ password {_NAME}",
            r"(?:no )?user-group [\w\-]+",
            r"user-group [\w\-]+ (?:user-attribute|vlan-id) \d{1,4}",
        ),
        "ports": _rx(
            rf"(?:no )?interface {_HIVE_ETH} shutdown",
            rf"interface {_HIVE_ETH} (?:speed (?:auto|10|100|1000)|duplex (?:auto|full|half))",
        ),
        "poe": _rx(rf"(?:no )?interface {_HIVE_ETH} pse shutdown"),
        "dhcp": _rx(r"no interface mgt0(?:\.\d{1,2})? dhcp-server enable"),
        "clients": _rx(r"clear auth station(?: mac)? [0-9a-fA-F:.\-]{12,17}"),
    },
    DIALECT_EXOS: {
        "ports": _rx(
            rf"(?:enable|disable) ports {_EXOS_PORTS}",
            rf"configure ports {_EXOS_PORTS} auto on(?: speed \d+ duplex (?:full|half))?",
            rf"configure ports {_EXOS_PORTS} auto off speed \d+ duplex (?:full|half)",
            rf"configure ports {_EXOS_PORTS} display-string {_NAME}",
            rf"unconfigure ports {_EXOS_PORTS} display-string",
        ),
        "poe": _rx(rf"(?:enable|disable|reset) inline-power ports {_EXOS_PORTS}"),
        "vlans": _rx(
            rf"create vlan {_NAME}",
            rf"delete vlan {_NAME}",
            rf"configure vlan {_NAME} tag \d{{1,4}}",
            rf"configure vlan {_NAME} add ports {_EXOS_PORTS} (?:tagged|untagged)",
            rf"configure vlan {_NAME} delete ports {_EXOS_PORTS}",
        ),
    },
    DIALECT_SWITCH: {
        "ports": _rx(
            r"(?:no )?shutdown",
            r"(?:no )?auto-negotiate",
            r"speed (?:10|100|1000) (?:full|half)-duplex",
        ),
        "poe": _rx(r"(?:no )?poe", r"poe reset"),
        "vlans": _rx(
            r"(?:no )?vlan \d{1,4}",
            rf"vlan name \d{{1,4}} {_NAME}",
            r"(?:no )?vlan tagging \d{1,4}",
            r"vlan pvid \d{1,4}",
            r"vlan participation (?:include|exclude|auto) \d{1,4}",
        ),
    },
}

SAVE: dict[str, list[re.Pattern[str]]] = {
    DIALECT_HIVEOS: _rx(r"save config"),
    DIALECT_EXOS: _rx(r"save configuration"),
    DIALECT_SWITCH: _rx(r"write memory"),
}

REBOOT: dict[str, list[re.Pattern[str]]] = {
    DIALECT_HIVEOS: _rx(r"reboot"),
    DIALECT_EXOS: _rx(r"reboot"),
    DIALECT_SWITCH: _rx(r"reload"),
}

NAVIGATION = _rx(r"configure", r"exit", r"end", r"vlan database", rf"interface {_SR_PORT}")

# Refused whatever the device's allow list says (defence in depth: no pattern above should let
# these through, and this keeps it so if one is widened later).
ALWAYS_REFUSED = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"^(?:no )?admin\b",
        r"\baccount\b",
        r"^(?:no )?username\b",
        r"^(?:no )?enable password\b",
        r"^(?:un)?configure switch\b",
        r"\b(?:reset|erase|clear) config",
        r"^reset\b(?! inline-power ports)",
        r"^boot-param\b",
        r"\b(?:ssh|ssh2|telnet|snmp|sntp|radius|tacacs|capwap|web|http)\b",
        r"\bipaddress\b|\biproute\b|^(?:no )?ip route\b",
        r"^(?:no )?interface mgt0\b(?! ?(?:\.\d+)? dhcp-server enable$)",
        r"^(?:download|install|upgrade|run|rm|delete account|load|copy|tftp|scp)\b",
    )
]


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    kind: str  # read | change | save | navigation | restart | refused
    category: str | None = None
    reason: str = ""


def check(dialect: str, command: str, allow: frozenset[str] | set[str], *, read_only: bool = False) -> Verdict:
    """Decide whether Home Assistant may run this command on a device with this dialect."""
    if not isinstance(command, str) or not command.strip():
        return Verdict(False, "refused", reason="empty command")
    if _CONTROL_RE.search(command) or len(command) > MAX_COMMAND_LENGTH:
        return Verdict(False, "refused", reason="a command must be one line of at most 512 characters")
    command = command.strip()
    if command.startswith("show "):
        try:
            commands.validate_show_command(command)
        except commands.InvalidArgument as err:
            return Verdict(False, "refused", reason=str(err))
        return Verdict(True, "read")
    for pattern in ALWAYS_REFUSED:
        if pattern.search(command):
            return Verdict(False, "refused", reason="this kind of command is never passed on")
    if dialect == DIALECT_SWITCH and any(p.match(command) for p in NAVIGATION):
        return Verdict(True, "navigation")
    if any(p.match(command) for p in SAVE.get(dialect, [])):
        if read_only or not (set(allow) - {"restart"}):
            return Verdict(False, "save", reason="this device allows no changes")
        return Verdict(True, "save")
    for category, patterns in CHANGES.get(dialect, {}).items():
        if any(p.match(command) for p in patterns):
            if read_only:
                return Verdict(False, "change", category, "this device is read only")
            if category not in allow:
                return Verdict(False, "change", category, f"changes of the kind '{category}' aren't allowed on this device")
            return Verdict(True, "change", category)
    return Verdict(False, "refused", reason="not a command the integration sends, so it isn't passed on")


def check_reboot(dialect: str, command: str, allow: frozenset[str] | set[str], *, read_only: bool = False) -> Verdict:
    if not any(p.match((command or "").strip()) for p in REBOOT.get(dialect, [])):
        return Verdict(False, "refused", reason="not a restart command")
    if read_only or "restart" not in allow:
        return Verdict(False, "restart", "restart", "restarting this device isn't allowed")
    return Verdict(True, "restart", "restart")
