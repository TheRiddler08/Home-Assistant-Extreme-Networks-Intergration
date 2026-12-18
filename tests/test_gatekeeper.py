"""The gatekeeper: its command checks, its settings, its HTTPS service and Home Assistant's side."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import aiohttp
import pytest
from aerohive_gatekeeper import policy
from aerohive_gatekeeper.config import ConfigError, parse

from custom_components.aerohive_local.client import (
    AerohiveAuthError,
    AerohiveCommandError,
)
from custom_components.aerohive_local.gatekeeper_client import (
    GatekeeperApi,
    GatekeeperClient,
    GatekeeperError,
    normalize_url,
    parse_fingerprint,
)

from .gatekeeper_helpers import TOKEN, make_config, start_gatekeeper

ALL = set(policy.CATEGORIES)

# --------------------------------------------------------------------------
# Command checks
# --------------------------------------------------------------------------

# Commands the integration sends (recorded from the test suite), with their kind of change.
SENT = {
    policy.DIALECT_HIVEOS: [
        ("ssid home", "wifi"), ("no ssid guest", "wifi"), ("ssid home hide-ssid", "wifi"),
        ("ssid home max-client 50", "wifi"), ('ssid "Living Room" security-object "Living Room"', "wifi"),
        ("security-object home security protocol-suite wpa2-aes-psk ascii-key s3cretkey", "wifi"),
        ("security-object home default-user-profile-attr 50", "wifi"), ("security-object home security private-psk", "wifi"),
        ("interface wifi0 ssid home", "wifi"), ("no interface wifi1 ssid home", "wifi"),
        ("user-profile hn50 qos-policy def-user-qos vlan-id 50 attribute 50", "wifi"),
        ("ssid home user-group hn-home", "keys"), ("user tv group hn-home", "keys"), ("user tv password Abc123xyz", "keys"),
        ("no user tv", "keys"), ("user-group hn-home user-attribute 30", "keys"), ("no user-group hn-home", "keys"),
        ("interface eth1 speed 100", "ports"), ("interface eth1 duplex full", "ports"), ("interface eth1/2 shutdown", "ports"),
        ("no interface eth1/2 shutdown", "ports"), ("interface eth1 pse shutdown", "poe"), ("no interface eth2 pse shutdown", "poe"),
        ("no interface mgt0.1 dhcp-server enable", "dhcp"), ("clear auth station mac 0011:2233:4455", "clients"),
    ],
    policy.DIALECT_EXOS: [
        ("disable ports 4", "ports"), ("enable ports 1-3,5", "ports"), ("configure ports 1 auto off speed 100 duplex full", "ports"),
        ("configure ports 2 auto on", "ports"), ("configure ports 4 display-string cam-1", "ports"),
        ("unconfigure ports 4 display-string", "ports"), ("reset inline-power ports 7", "poe"), ("disable inline-power ports 7", "poe"),
        ("create vlan iot", "vlans"), ("delete vlan iot", "vlans"), ("configure vlan iot tag 30", "vlans"),
        ("configure vlan iot add ports 5 tagged", "vlans"), ("configure vlan Default delete ports 5", "vlans"),
    ],
    policy.DIALECT_SWITCH: [
        ("shutdown", "ports"), ("no shutdown", "ports"), ("speed 100 full-duplex", "ports"), ("auto-negotiate", "ports"),
        ("poe", "poe"), ("no poe", "poe"), ("poe reset", "poe"), ("vlan 30", "vlans"), ('vlan name 30 "iot"', "vlans"),
        ("vlan participation include 30", "vlans"), ("vlan pvid 30", "vlans"), ("vlan tagging 30", "vlans"),
    ],
}

NEVER = {
    policy.DIALECT_HIVEOS: [
        "admin root-admin admin password hunter2", "reset config", "boot-param boot-file x", "interface mgt0 ip 10.0.0.9/24",
        "ip route default gateway 10.0.0.1", "ssh-server enable", "snmp location x", "capwap client server name evil",
        "no interface mgt0.1 dhcp-server enable; reset config", "ssid x\nreset config", "save image tftp://1.2.3.4/x",
        "user-group hn vlan-id 1 && reboot",
    ],
    policy.DIALECT_EXOS: [
        "configure iproute add default 192.168.8.1 vr VR-Default", "configure vlan Default ipaddress 10.0.0.2 255.0.0.0",
        "configure snmp sysName x", "enable sntp-client", "create account admin evil pw", "unconfigure switch all",
        "configure account admin password x", "download image 1.2.3.4 x.xos", "disable ssh2", "enable telnet",
    ],
    policy.DIALECT_SWITCH: [
        "username admin password x level 15", "ip address 10.0.0.2 255.0.0.0", "clear config", "copy system:running-config nvram:x",
        "ip ssh server disable", "enable password x",
    ],
}


@pytest.mark.parametrize(("dialect", "command", "category"), [(d, c, k) for d, items in SENT.items() for c, k in items])
def test_commands_the_integration_sends_are_sorted(dialect: str, command: str, category: str) -> None:
    verdict = policy.check(dialect, command, ALL)
    assert verdict.allowed, (command, verdict.reason)
    assert verdict.category == category
    others = ALL - {category}
    assert not policy.check(dialect, command, others).allowed, "only its own kind lets it through"
    assert not policy.check(dialect, command, ALL, read_only=True).allowed


@pytest.mark.parametrize(("dialect", "command"), [(d, c) for d, items in NEVER.items() for c in items])
def test_dangerous_commands_are_refused_even_with_everything_allowed(dialect: str, command: str) -> None:
    assert not policy.check(dialect, command, ALL).allowed
    assert not policy.check_reboot(dialect, command, ALL).allowed


def test_reads_saves_navigation_and_restarts() -> None:
    assert policy.check("hiveos", "show running-config", set()).allowed
    assert not policy.check("hiveos", "show running-config | include x; reboot", set()).allowed
    assert not policy.check("hiveos", "save config", set()).allowed, "nothing to save on a read-only device"
    assert policy.check("hiveos", "save config", {"dhcp"}).allowed
    assert not policy.check("hiveos", "save config", {"restart"}).allowed
    assert policy.check("exos", "save configuration", {"ports"}).allowed
    assert policy.check("switch", "interface 1/0/3", set()).allowed
    assert policy.check("switch", "configure", set()).allowed
    assert not policy.check("hiveos", "configure", ALL).allowed
    assert not policy.check_reboot("hiveos", "reboot", {"wifi"}).allowed
    assert policy.check_reboot("hiveos", "reboot", {"restart"}).allowed
    assert policy.check_reboot("switch", "reload", {"restart"}).allowed
    assert not policy.check("openwrt", "uci set x=y", ALL).allowed
    assert not policy.check("hiveos", "x" * 600, ALL).allowed


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


def test_settings_are_checked(tmp_path) -> None:
    good = {"name": "BR100", "host": "192.168.85.1", "username": "admin", "allow": ["dhcp"]}
    cfg = make_config(tmp_path, {"br100": good})
    dev = cfg.devices["br100"]
    assert dev.allow == {"dhcp"} and dev.max_changes_per_hour == 300 and dev.port == 22
    assert "pw-br100-secret" not in json.dumps(dev.public()) and "username" not in dev.public()
    assert "pw-br100" not in repr(dev)

    def bad(raw: dict[str, Any], secrets: dict[str, Any] | None = None) -> str:
        with pytest.raises(ConfigError) as err:
            parse(raw, secrets if secrets is not None else {"devices": {"br100": {"password": "x"}}}, tmp_path)
        return str(err.value)

    srv = {"allowed_clients": ["10.10.10.20"]}
    assert "allowed_clients" in bad({"server": {}, "devices": {"br100": good}})
    assert "allow may only" in bad({"server": srv, "devices": {"br100": {**good, "allow": ["everything"]}}})
    assert "unknown setting" in bad({"server": srv, "devices": {"br100": {**good, "password": "x"}}})
    assert "password or a key_file" in bad({"server": srv, "devices": {"br100": good}}, {})
    assert "config.toml doesn't" in bad({"server": srv, "devices": {}}, {"devices": {"br100": {"password": "x"}}})
    assert "device id" in bad({"server": srv, "devices": {"Bad Id": good}}, {})


# --------------------------------------------------------------------------
# The HTTPS service, through Home Assistant's client
# --------------------------------------------------------------------------


class FakeDevice:
    """Stands in for the SSH session to a device."""

    def __init__(self, cfg: Any) -> None:
        self.cfg = cfg
        self.host = cfg.host
        self.hostname: str | None = None
        self.dialect = "hiveos"
        self.connected = False
        self.config_unsaved = None
        self.paging_disabled = True
        self.prompt_mode = "#"
        self.sent: list[str] = []

    async def connect(self) -> None:
        self.connected, self.hostname = True, "BR100"

    async def close(self) -> None:
        self.connected = False

    async def async_set_dialect(self, dialect: str) -> None:
        self.dialect = dialect

    async def run(self, command: str, **kwargs: Any) -> str:
        await self.connect()
        self.sent.append(command)
        if command == "show bad":
            from custom_components.aerohive_local.client import (
                AerohiveCommandError as Err,
            )

            raise Err(command, "invalid input")
        return f"output of {command}\nsecurity-object home security protocol-suite wpa2-aes-psk ascii-key topsecret1"

    async def run_sequence(self, commands: list[str], confirm: bool = True) -> list[str]:
        self.sent.extend(commands)
        return ["" for _ in commands]

    async def reboot(self, command: str = "reboot", save: bool = False) -> None:
        self.sent.append(command)
        self.connected = False


@pytest.fixture(autouse=True)
def _allow_localhost_sockets() -> None:
    try:
        import pytest_socket
    except ImportError:
        return
    pytest_socket.enable_socket()
    pytest_socket.socket_allow_hosts(["127.0.0.1"])


@pytest.fixture
async def gatekeeper(tmp_path) -> AsyncIterator[tuple[str, str, Any, Any]]:
    cfg = make_config(
        tmp_path,
        {
            "br100": {"name": "BR100", "host": "192.168.85.1", "username": "admin", "allow": ["dhcp"], "max_changes_per_hour": 3},
            "ap1": {"name": "AP", "host": "10.10.10.4", "username": "admin"},
        },
    )
    runner, url, fingerprint, gk = await start_gatekeeper(tmp_path, cfg, FakeDevice)
    async with aiohttp.ClientSession() as session:
        yield url, fingerprint, gk, session
    await runner.cleanup()


def _client(gk_fixture: tuple[str, str, Any, Any], device: str = "br100", token: str = TOKEN) -> tuple[GatekeeperClient, Any]:
    url, fingerprint, gk, session = gk_fixture
    return GatekeeperClient(GatekeeperApi(session, url, token, fingerprint), device), gk.devices[device].client


async def test_reads_go_through_with_secrets_hidden(gatekeeper) -> None:
    client, device = _client(gatekeeper)
    out = await client.run("show running-config")
    assert out.startswith("output of show running-config")
    assert "topsecret1" not in out and "ascii-key ***" in out
    assert client.connected and client.hostname == "BR100" and client.dialect == "hiveos"
    assert device.sent == ["show running-config"]


async def test_changes_need_their_kind_allowed(gatekeeper) -> None:
    client, device = _client(gatekeeper)
    await client.run("no interface mgt0.1 dhcp-server enable")
    await client.run("save config")
    with pytest.raises(AerohiveCommandError, match="'wifi' aren't allowed"):
        await client.run("ssid evil")
    with pytest.raises(AerohiveCommandError, match="never passed on"):
        await client.run("admin root-admin admin password x")
    with pytest.raises(AerohiveCommandError, match="restarting this device isn't allowed"):
        await client.reboot()
    assert device.sent == ["no interface mgt0.1 dhcp-server enable", "save config"]
    ap, ap_device = _client(gatekeeper, "ap1")
    with pytest.raises(AerohiveCommandError, match="no changes"):
        await ap.run("save config")
    assert ap_device.sent == []


async def test_a_sequence_is_all_or_nothing(gatekeeper) -> None:
    client, device = _client(gatekeeper)
    with pytest.raises(AerohiveCommandError):
        await client.run_sequence(["no interface mgt0.1 dhcp-server enable", "ssid evil", "save config"])
    assert device.sent == []


async def test_hourly_limit(gatekeeper) -> None:
    client, device = _client(gatekeeper)
    for _ in range(3):
        await client.run("no interface mgt0.1 dhcp-server enable")
    with pytest.raises(AerohiveCommandError, match="most allowed is 3"):
        await client.run("no interface mgt0.1 dhcp-server enable")
    await client.run("show version")  # reads aren't counted
    assert len(device.sent) == 4


async def test_device_errors_and_listing(gatekeeper) -> None:
    client, _ = _client(gatekeeper)
    with pytest.raises(AerohiveCommandError, match="invalid input"):
        await client.run("show bad")
    url, fingerprint, _gk, session = gatekeeper
    devices = await GatekeeperApi(session, url, TOKEN, fingerprint).devices()
    assert {d["id"] for d in devices} == {"br100", "ap1"}
    text = json.dumps(devices)
    assert "pw-" not in text and "admin" not in text


async def test_wrong_token_wrong_certificate_wrong_address(gatekeeper, tmp_path) -> None:
    client, device = _client(gatekeeper, token="wrong")
    with pytest.raises(AerohiveAuthError):
        await client.run("show version")
    url, _, _gk, session = gatekeeper
    other = GatekeeperClient(GatekeeperApi(session, url, TOKEN, "00" * 32), "br100")
    with pytest.raises(GatekeeperError):
        await other.run("show version")
    for _ in range(12):
        with pytest.raises(AerohiveAuthError):
            await client.run("show version")
    good, _ = _client(gatekeeper)
    with pytest.raises(AerohiveAuthError, match="too many wrong tokens"):
        await good.run("show version")
    assert device.sent == []
    log = (tmp_path / "audit.jsonl").read_text()
    assert "wrong or missing token" in log and TOKEN not in log


async def test_only_allowed_addresses(tmp_path) -> None:
    cfg = make_config(tmp_path, {"br100": {"host": "192.168.85.1", "username": "admin"}}, allowed=["10.10.10.20"])
    runner, url, fingerprint, _gk = await start_gatekeeper(tmp_path, cfg, FakeDevice)
    try:
        async with aiohttp.ClientSession() as session:
            with pytest.raises(AerohiveAuthError, match="may not use"):
                await GatekeeperClient(GatekeeperApi(session, url, TOKEN, fingerprint), "br100").run("show version")
    finally:
        await runner.cleanup()


async def test_audit_log_hides_secrets(gatekeeper, tmp_path) -> None:
    _url, _fingerprint, gk, _session = gatekeeper
    gk.devices["br100"].cfg = gk.devices["br100"].cfg.__class__(**{**gk.devices["br100"].cfg.__dict__, "allow": frozenset({"keys"})})
    client, _ = _client(gatekeeper)
    await client.run("user tv password Sup3rSecretKey", hide=["Sup3rSecretKey"])
    entries = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert entries[-1]["allowed"] is True and entries[-1]["category"] == "keys"
    assert "Sup3rSecretKey" not in json.dumps(entries)


def test_address_and_fingerprint_forms() -> None:
    assert normalize_url("10.10.10.30") == "https://10.10.10.30:8443"
    assert normalize_url("https://gk.lan:9443/") == "https://gk.lan:9443"
    for bad in ("http://10.0.0.1", "https://user@host", "https://host/path"):
        with pytest.raises(ValueError):
            normalize_url(bad)
    assert parse_fingerprint(":".join(["AB"] * 32)) == bytes([0xAB] * 32)
    with pytest.raises(ValueError):
        parse_fingerprint("AB:CD")
