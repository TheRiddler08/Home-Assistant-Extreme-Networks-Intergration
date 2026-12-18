"""What the gatekeeper lets Home Assistant run on a device: deny by default.

Every command is put in one kind:

* a read: a single-line ``show ...`` command (always allowed),
* a change in one category (``wifi``, ``keys``, ``switch_ports``, ``poe``, ``vlans``, ``dhcp``,
  ``clients``), allowed only when the device's ``allow`` list names that category.
  ``switch_ports`` means the physical sockets on a switch or access point (turn one off or on, set
  its speed): it has nothing to do with firewall ports, which are never touched,
* saving the configuration, allowed when the device allows any change,
* moving between CLI modes on an SR switch (``configure``, ``interface 1/0/3``, ``exit``), only in
  the order the switch expects, and each change only in the mode it belongs to (:func:`check_sequence`),
* anything else: refused. That covers every command the integration doesn't send itself, such as
  accounts and passwords for logging in, management addresses, routes, SSH and SNMP settings,
  firmware, resets, restoring whole configurations, and anything to do with firewalls, NAT, port
  forwarding, access lists or VPNs.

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
DIALECT_WING = "wing"  # WiNG 7 access points (AP410i/e): reads only, until their changes are checked on a real AP

CATEGORIES = ("wifi", "keys", "switch_ports", "poe", "vlans", "dhcp", "clients", "restart")
MAX_COMMAND_LENGTH = 512

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"')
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
            rf"security-object {_NAME} security protocol-suite wpa2-aes-psk ascii-key {_NAME}",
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
        "switch_ports": _rx(
            rf"(?:no )?interface {_HIVE_ETH} shutdown",
            rf"interface {_HIVE_ETH} (?:speed (?:auto|10|100|1000)|duplex (?:auto|full|half))",
        ),
        "poe": _rx(rf"(?:no )?interface {_HIVE_ETH} pse shutdown"),
        "dhcp": _rx(r"no interface mgt0(?:\.\d{1,2})? dhcp-server enable"),
        "clients": _rx(r"clear auth station(?: mac)? [0-9a-fA-F:.\-]{12,17}"),
    },
    DIALECT_EXOS: {
        "switch_ports": _rx(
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
    DIALECT_SWITCH: {},  # filled in below from SWITCH_MODE_CHANGES
    DIALECT_WING: {},
}

# SR switches: each change is only valid in one CLI mode, so it is only passed on in that mode.
SWITCH_MODE_CHANGES: dict[str, dict[str, list[re.Pattern[str]]]] = {
    "vlan database": {
        "vlans": _rx(r"(?:no )?vlan \d{1,4}", rf"vlan name \d{{1,4}} {_NAME}"),
    },
    "interface": {
        "switch_ports": _rx(r"(?:no )?shutdown", r"(?:no )?auto-negotiate", r"speed (?:10|100|1000) (?:full|half)-duplex"),
        "poe": _rx(r"(?:no )?poe", r"poe reset"),
        "vlans": _rx(
            r"(?:no )?vlan tagging \d{1,4}",
            r"vlan pvid \d{1,4}",
            r"vlan participation (?:include|exclude|auto) \d{1,4}",
        ),
    },
}
for _mode in SWITCH_MODE_CHANGES.values():
    for _category, _patterns in _mode.items():
        CHANGES[DIALECT_SWITCH].setdefault(_category, []).extend(_patterns)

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
_SWITCH_INTERFACE = re.compile(rf"interface {_SR_PORT}\Z")
# Where each mode command leads on an SR switch ("interface ..." is handled separately).
_SWITCH_MOVES = {
    "privileged": {"configure": "configuration", "vlan database": "vlan database"},
    "configuration": {"exit": "privileged", "end": "privileged"},
    "interface": {"exit": "configuration", "end": "privileged"},
    "vlan database": {"exit": "privileged"},
}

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
        # Firewalls, NAT, port forwarding, access lists and VPNs: never, on any device.
        r"\b(?:ip-policy|mac-policy|firewall|nat|nat-policy|access-list|access-group|acl|port-forward\w*|forward\w*|vpn|ipsec|tunnel|l2tp|gre|route-map|dmz|upnp)\b",
        r"\bip (?:nat|policy|forward|access)",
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
    # Quoted names (an SSID called "Guest Web") are data, never keywords, so they aren't searched.
    unquoted = _QUOTED.sub('""', command)
    for pattern in ALWAYS_REFUSED:
        if pattern.search(unquoted):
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


def check_sequence(dialect: str, cmds: list[str], allow: frozenset[str] | set[str], *, read_only: bool = False) -> list[Verdict]:
    """Check a block of commands sent one after another in one session.

    On an SR switch the block is followed mode by mode from privileged mode: each mode command must
    be one the current mode accepts, each change must be one that belongs in the current mode, and
    saving only happens in privileged mode. That way no command can mean something other than what
    was checked.
    """
    verdicts = [check(dialect, c, allow, read_only=read_only) for c in cmds]
    if dialect != DIALECT_SWITCH:
        return verdicts
    mode = "privileged"
    out: list[Verdict] = []
    for cmd, verdict in zip(cmds, verdicts, strict=True):
        if verdict.allowed:
            text = cmd.strip()
            if verdict.kind == "navigation":
                nxt = _SWITCH_MOVES[mode].get(text)
                if nxt is None and mode == "configuration" and _SWITCH_INTERFACE.match(text):
                    nxt = "interface"
                if nxt is None:
                    verdict = Verdict(False, "refused", reason=f"'{text}' isn't expected in {mode} mode")
                else:
                    mode = nxt
            elif verdict.kind == "save" and mode != "privileged":
                verdict = Verdict(False, "refused", reason="saving only happens in privileged mode")
            elif verdict.kind == "change" and not any(
                p.match(text) for p in SWITCH_MODE_CHANGES.get(mode, {}).get(verdict.category or "", [])
            ):
                verdict = Verdict(False, "refused", verdict.category, f"'{text}' isn't passed on in {mode} mode")
        out.append(verdict)
    return out
