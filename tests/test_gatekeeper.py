"""The gatekeeper: its command checks, its settings, its service and Home Assistant's side."""

from __future__ import annotations

import asyncio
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
    normalize_url,
)

from .gatekeeper_helpers import free_port, make_config, start_gatekeeper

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
        ("interface eth1 speed 100", "switch_ports"), ("interface eth1 duplex full", "switch_ports"), ("interface eth1/2 shutdown", "switch_ports"),
        ("no interface eth1/2 shutdown", "switch_ports"), ("interface eth1 pse shutdown", "poe"), ("no interface eth2 pse shutdown", "poe"),
        ("no interface mgt0.1 dhcp-server enable", "dhcp"), ("clear auth station mac 0011:2233:4455", "clients"),
    ],
    policy.DIALECT_EXOS: [
        ("disable ports 4", "switch_ports"), ("enable ports 1-3,5", "switch_ports"), ("configure ports 1 auto off speed 100 duplex full", "switch_ports"),
        ("configure ports 2 auto on", "switch_ports"), ("configure ports 4 display-string cam-1", "switch_ports"),
        ("unconfigure ports 4 display-string", "switch_ports"), ("reset inline-power ports 7", "poe"), ("disable inline-power ports 7", "poe"),
        ("create vlan iot", "vlans"), ("delete vlan iot", "vlans"), ("configure vlan iot tag 30", "vlans"),
        ("configure vlan iot add ports 5 tagged", "vlans"), ("configure vlan Default delete ports 5", "vlans"),
    ],
    policy.DIALECT_SWITCH: [
        ("shutdown", "switch_ports"), ("no shutdown", "switch_ports"), ("speed 100 full-duplex", "switch_ports"), ("auto-negotiate", "switch_ports"),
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

# Never passed on: firewall, NAT, port forwards and VPNs, whatever the settings.
NO_OPENINGS = {
    policy.DIALECT_HIVEOS: ["ip-policy allow-all", "mac-policy x", "ip nat-policy web", "user-profile x ip-policy-default-action permit",
                            "vpn server-ipsec-tunnel x", "forwarding-engine static-rule x"],
    policy.DIALECT_EXOS: ["configure access-list web ports 1", "enable nat", "create vlan x; configure upnp enable"],
    policy.DIALECT_SWITCH: ["ip access-group web in", "access-list 1 permit any", "ip nat inside", "port-forward 80"],
}


@pytest.mark.parametrize(("dialect", "command"), [(d, c) for d, items in NO_OPENINGS.items() for c in items])
def test_no_firewall_nat_or_port_forward_command_gets_through(dialect: str, command: str) -> None:
    assert not policy.check(dialect, command, ALL).allowed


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
    assert policy.check("exos", "save configuration", {"switch_ports"}).allowed
    assert policy.check("switch", "interface 1/0/3", set()).allowed
    assert policy.check("switch", "configure", set()).allowed
    assert not policy.check("hiveos", "configure", ALL).allowed
    assert not policy.check_reboot("hiveos", "reboot", {"wifi"}).allowed
    assert policy.check_reboot("hiveos", "reboot", {"restart"}).allowed
    assert policy.check_reboot("switch", "reload", {"restart"}).allowed
    assert not policy.check("openwrt", "uci set x=y", ALL).allowed
    assert not policy.check("hiveos", "x" * 600, ALL).allowed


def test_names_in_quotes_may_contain_refused_words() -> None:
    assert policy.check("hiveos", 'ssid "Guest nat"', ALL).allowed
    assert not policy.check("hiveos", "ssid nat", ALL).allowed


def test_switch_blocks_are_followed_mode_by_mode() -> None:
    ok = ["vlan database", "vlan 30", 'vlan name 30 "iot"', "exit",
          "configure", "interface 1/0/3", "vlan participation include 30", "vlan pvid 30", "no shutdown", "exit", "exit",
          "write memory"]  # fmt: skip
    verdicts = policy.check_sequence("switch", ok, ALL)
    assert all(v.allowed for v in verdicts), [(c, v.reason) for c, v in zip(ok, verdicts, strict=True) if not v.allowed]
    wrong_mode = policy.check_sequence("switch", ["configure", "vlan participation include 5"], ALL)
    assert not wrong_mode[1].allowed and "configuration mode" in wrong_mode[1].reason
    assert not policy.check_sequence("switch", ["vlan 30"], ALL)[0].allowed, "vlans are made in the vlan database"
    assert not policy.check_sequence("switch", ["configure", "interface 1/0/3", "shutdown"], {"vlans"})[2].allowed


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


def test_settings_are_checked(tmp_path) -> None:
    good = {"name": "BR100", "host": "192.168.85.1", "username": "admin", "allow": ["dhcp"], "dialect": "hiveos"}
    cfg = make_config(tmp_path, {"br100": good})
    dev = cfg.devices["br100"]
    assert dev.allow == {"dhcp"} and dev.max_changes_per_hour == 300 and dev.port == 22 and dev.dialect == "hiveos"
    assert dev.max_changes_per_minute == 60 and dev.approve == frozenset()
    assert "pw-br100-secret" not in json.dumps(dev.public()) and "username" not in dev.public()
    assert "pw-br100" not in repr(dev)
    assert cfg.alerts.url is None

    def bad(raw: dict[str, Any], secrets: dict[str, Any] | None = None) -> str:
        with pytest.raises(ConfigError) as err:
            parse(raw, secrets if secrets is not None else {"devices": {"br100": {"password": "x"}}}, tmp_path)
        return str(err.value)

    srv = {"allowed_clients": ["10.10.10.20"]}
    assert "allowed_clients" in bad({"server": {}, "devices": {"br100": good}})
    assert "allow may only" in bad({"server": srv, "devices": {"br100": {**good, "allow": ["everything"]}}})
    assert "allow may only" in bad({"server": srv, "devices": {"br100": {**good, "allow": ["ports"]}}})
    assert "unknown setting" in bad({"server": srv, "devices": {"br100": {**good, "password": "x"}}})
    assert "password or a key_file" in bad({"server": srv, "devices": {"br100": good}}, {})
    assert "config.toml doesn't" in bad({"server": srv, "devices": {}}, {"devices": {"br100": {"password": "x"}}})
    assert "device id" in bad({"server": srv, "devices": {"Bad Id": good}}, {})
    no_dialect = {k: v for k, v in good.items() if k != "dialect"}
    assert "dialect is required" in bad({"server": srv, "devices": {"br100": no_dialect}})
    assert "approve may only" in bad({"server": srv, "devices": {"br100": {**good, "approve": ["restart"]}}})
    assert "unknown setting" in bad({"server": {**srv, "token_file": "x"}, "devices": {"br100": good}})
    assert "web_listen" in bad({"server": {**srv, "web_listen": "0.0.0.0"}, "devices": {"br100": good}})
    assert "url" in bad({"server": srv, "devices": {"br100": good}, "alerts": {"url": "ftp://x"}})
    assert "events" in bad({"server": srv, "devices": {"br100": good}, "alerts": {"url": "udp://10.0.0.5:5000", "events": ["all"]}})
    cfg = parse({"server": srv, "devices": {"br100": good}, "alerts": {"url": "udp://10.0.0.5:5000", "format": "json"}},
                {"devices": {"br100": {"password": "x"}}}, tmp_path)  # fmt: skip
    assert cfg.alerts.url == "udp://10.0.0.5:5000" and "reads" not in cfg.alerts.events


# --------------------------------------------------------------------------
# The service, through Home Assistant's client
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
        if command == "show slow":
            await asyncio.sleep(0.5)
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


DEVICES = {
    "br100": {"name": "BR100", "host": "192.168.85.1", "username": "admin", "allow": ["dhcp", "restart"], "approve": ["restart"],
              "max_changes_per_hour": 3},
    "ap1": {"name": "AP", "host": "10.10.10.4", "username": "admin"},
    "sw": {"name": "SR switch", "host": "10.10.10.5", "username": "admin", "dialect": "switch", "allow": ["vlans", "switch_ports"],
           "max_changes_per_minute": 4},
}  # fmt: skip


@pytest.fixture
async def gatekeeper(tmp_path) -> AsyncIterator[tuple[str, Any, Any]]:
    cfg = make_config(tmp_path, DEVICES)
    runner, url, gk = await start_gatekeeper(tmp_path, cfg, FakeDevice)
    async with aiohttp.ClientSession() as session:
        yield url, gk, session
    await runner.cleanup()


def _client(gk_fixture: tuple[str, Any, Any], device: str = "br100") -> tuple[GatekeeperClient, Any]:
    url, gk, session = gk_fixture
    return GatekeeperClient(GatekeeperApi(session, url), device), gk.devices[device].client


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
    with pytest.raises(AerohiveCommandError, match="never passed on"):
        await client.run("ip-policy open")
    assert device.sent == ["no interface mgt0.1 dhcp-server enable", "save config"]
    ap, ap_device = _client(gatekeeper, "ap1")
    with pytest.raises(AerohiveCommandError, match="no changes"):
        await ap.run("save config")
    with pytest.raises(AerohiveCommandError, match="restarting this device isn't allowed"):
        await ap.reboot()
    assert ap_device.sent == []


async def test_the_dialect_is_fixed_on_the_gatekeeper(gatekeeper) -> None:
    client, _ = _client(gatekeeper)
    with pytest.raises(AerohiveCommandError, match="only its owner"):
        await client.async_set_dialect("switch")
    await client.async_set_dialect("hiveos")


async def test_a_sequence_is_all_or_nothing(gatekeeper) -> None:
    client, device = _client(gatekeeper)
    with pytest.raises(AerohiveCommandError):
        await client.run_sequence(["no interface mgt0.1 dhcp-server enable", "ssid evil", "save config"])
    assert device.sent == []


async def test_switch_changes_only_as_a_checked_block(gatekeeper) -> None:
    client, device = _client(gatekeeper, "sw")
    with pytest.raises(AerohiveCommandError, match="whole block"):
        await client.run("configure")
    with pytest.raises(AerohiveCommandError, match="configuration mode"):
        await client.run_sequence(["configure", "vlan participation include 5", "exit"])
    await client.run_sequence(["configure", "interface 1/0/3", "vlan pvid 30", "exit", "exit"])
    assert device.sent == ["configure", "interface 1/0/3", "vlan pvid 30", "exit", "exit"]
    # A block bigger than the per-minute limit is refused whole.
    big = ["configure", "interface 1/0/3", *["vlan pvid 30"] * 5, "exit", "exit"]
    with pytest.raises(AerohiveCommandError, match="changes at once"):
        await client.run_sequence(big)


async def test_change_limits(gatekeeper) -> None:
    client, device = _client(gatekeeper)
    for _ in range(3):
        await client.run("no interface mgt0.1 dhcp-server enable")
    with pytest.raises(AerohiveCommandError, match="most allowed is 3"):
        await client.run("no interface mgt0.1 dhcp-server enable")
    await client.run("show version")  # reads aren't counted
    assert len(device.sent) == 4
    sw, _ = _client(gatekeeper, "sw")
    await sw.run_sequence(["configure", "interface 1/0/3", "vlan pvid 30", "vlan tagging 30", "shutdown", "exit", "exit"])
    with pytest.raises(AerohiveCommandError, match="max_changes_per_minute"):
        await sw.run_sequence(["configure", "interface 1/0/4", "vlan pvid 30", "vlan tagging 30", "exit", "exit"])


async def test_request_limits(tmp_path) -> None:
    cfg = make_config(tmp_path, {"ap1": {"host": "10.10.10.4", "username": "admin"}, "ap2": {"host": "10.10.10.6", "username": "admin"}},
                      server={"max_requests_per_minute": 5, "max_in_flight": 1})  # fmt: skip
    runner, url, _gk = await start_gatekeeper(tmp_path, cfg, FakeDevice)
    try:
        async with aiohttp.ClientSession() as session:
            ap1 = GatekeeperClient(GatekeeperApi(session, url), "ap1")
            ap2 = GatekeeperClient(GatekeeperApi(session, url), "ap2")
            slow = asyncio.create_task(ap1.run("show slow"))
            await asyncio.sleep(0.1)
            with pytest.raises(AerohiveCommandError, match="max_in_flight"):
                await ap2.run("show version")
            await slow
            await ap2.run("show version")
            with pytest.raises(AerohiveCommandError, match="max_requests_per_minute"):
                for _ in range(5):
                    await ap2.run("show version")
    finally:
        await runner.cleanup()


async def _wait_for(predicate, seconds: float = 3.0) -> None:
    for _ in range(int(seconds / 0.02)):
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out")


async def test_approval_on_the_gatekeeper(gatekeeper, tmp_path) -> None:
    _url, gk, _session = gatekeeper
    client, device = _client(gatekeeper)
    task = asyncio.create_task(client.reboot())
    await _wait_for(lambda: list((tmp_path / "pending").glob("*.json")))
    pending = next((tmp_path / "pending").glob("*.json"))
    entry = json.loads(pending.read_text())
    assert entry["kinds"] == ["restart"] and entry["commands"] == ["reboot"] and device.sent == []
    assert gk.status()["waiting_for_approval"][0]["id"] == entry["id"]
    (tmp_path / "approvals" / f"{entry['id']}.approve").touch()
    await task
    assert device.sent == ["reboot"] and not pending.exists()

    task = asyncio.create_task(client.reboot())
    await _wait_for(lambda: list((tmp_path / "pending").glob("*.json")))
    aid = next((tmp_path / "pending").glob("*.json")).stem
    (tmp_path / "approvals" / f"{aid}.deny").touch()
    with pytest.raises(AerohiveCommandError, match="declined"):
        await task
    with pytest.raises(AerohiveCommandError, match="nobody approved"):
        await client.reboot()
    assert device.sent == ["reboot"]


async def test_alerts_reach_the_alert_device(tmp_path) -> None:
    from aiohttp import web

    received: list[tuple[str, str]] = []

    async def alert(request: web.Request) -> web.Response:
        received.append((request.headers.get("Content-Type", ""), await request.text()))
        return web.Response(text="ok")

    receiver = web.Application()
    receiver.router.add_post("/alert", alert)
    rx = web.AppRunner(receiver)
    await rx.setup()
    port = free_port()
    await web.TCPSite(rx, "127.0.0.1", port).start()
    cfg = make_config(tmp_path, {"br100": {"name": "BR100", "host": "192.168.85.1", "username": "admin", "allow": ["dhcp"]}},
                      alerts={"url": f"http://127.0.0.1:{port}/alert", "format": "json"})  # fmt: skip
    runner, url, gk = await start_gatekeeper(tmp_path, cfg, FakeDevice)
    try:
        async with aiohttp.ClientSession() as session:
            client = GatekeeperClient(GatekeeperApi(session, url), "br100")
            await client.run("show version")
            await client.run("no interface mgt0.1 dhcp-server enable")
            with pytest.raises(AerohiveCommandError):
                await client.run("ssid evil")
            await _wait_for(lambda: len(received) >= 2)
    finally:
        await runner.cleanup()
        await rx.cleanup()
    notices = [json.loads(body) for _ctype, body in received]
    assert [n["event"] for n in notices] == ["changes", "refused"], "reads aren't sent unless listed"
    assert notices[0]["commands"] == ["no interface mgt0.1 dhcp-server enable"] and notices[0]["device_name"] == "BR100"
    assert notices[1]["source"] == "aerohive-gatekeeper" and "ssid evil" in notices[1]["commands"][0]
    assert all(ctype.startswith("application/json") for ctype, _ in received)
    assert gk.alerts.sent == 2 and gk.alerts.failed == 0


def test_alert_text_format() -> None:
    from aerohive_gatekeeper.config import AlertConfig
    from aerohive_gatekeeper.alerts import Alerts

    text = Alerts(AlertConfig(url="http://x")).\
        _text({"event": "changes", "device_name": "BR100", "message": "2 changes", "commands": [f"c{i}" for i in range(7)]})
    assert text.splitlines() == ["Gatekeeper changes on BR100: 2 changes", "> c0", "> c1", "> c2", "> c3", "> c4", "(+2 more)"]


async def test_device_errors_and_listing(gatekeeper) -> None:
    client, _ = _client(gatekeeper)
    with pytest.raises(AerohiveCommandError, match="invalid input"):
        await client.run("show bad")
    url, _gk, session = gatekeeper
    devices = await GatekeeperApi(session, url).devices()
    assert {d["id"] for d in devices} == {"br100", "ap1", "sw"}
    text = json.dumps(devices)
    assert "pw-" not in text and "admin" not in text


async def test_only_allowed_addresses(tmp_path) -> None:
    cfg = make_config(tmp_path, {"br100": {"host": "192.168.85.1", "username": "admin"}}, allowed=["10.10.10.20"])
    runner, url, gk = await start_gatekeeper(tmp_path, cfg, FakeDevice)
    try:
        async with aiohttp.ClientSession() as session:
            with pytest.raises(AerohiveAuthError, match="may not use"):
                await GatekeeperClient(GatekeeperApi(session, url), "br100").run("show version")
    finally:
        await runner.cleanup()
    assert gk.devices["br100"].client.sent == []
    assert "address not allowed" in (tmp_path / "audit.jsonl").read_text()


async def test_no_way_to_change_settings_from_home_assistant(gatekeeper) -> None:
    url, _gk, session = gatekeeper
    for path in ("/v1/config", "/v1/approve", "/v1/devices/br100/approve", "/v1/devices/br100/allow", "/v1/web-user"):
        async with session.post(f"{url}{path}", json={}) as resp:
            assert resp.status in (404, 405), path


async def test_audit_log_and_diagnostics_hide_secrets(gatekeeper, tmp_path) -> None:
    from aerohive_gatekeeper.diagnostics import render

    _url, gk, _session = gatekeeper
    gk.devices["br100"].cfg = gk.devices["br100"].cfg.__class__(**{**gk.devices["br100"].cfg.__dict__, "allow": frozenset({"keys"})})
    client, _ = _client(gatekeeper)
    await client.run("user tv password Sup3rSecretKey", hide=["Sup3rSecretKey"])
    with pytest.raises(AerohiveCommandError):
        await client.run('ssid "<script>"')
    entries = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert entries[-2]["allowed"] is True and entries[-2]["category"] == "keys"
    assert "Sup3rSecretKey" not in json.dumps(entries)
    status = gk.status()
    assert status["recent"][-1]["allowed"] is False and "pw-" not in json.dumps(status)
    page = render(status)
    assert "BR100" in page and "<script>" not in page and "Sup3rSecretKey" not in page
    assert "<form" not in page and "<button" not in page


async def test_diagnostics_app(gatekeeper) -> None:
    from aerohive_gatekeeper.api import diagnostics_app
    from aiohttp import web

    _url, gk, session = gatekeeper
    runner = web.AppRunner(diagnostics_app(gk))
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    try:
        async with session.get(f"http://127.0.0.1:{port}/") as resp:
            assert resp.status == 200 and "no-store" in resp.headers.get("Cache-Control", "")
            assert "Gatekeeper" in await resp.text()
        async with session.get(f"http://127.0.0.1:{port}/status.json") as resp:
            data = await resp.json()
            assert {d["id"] for d in data["devices"]} == {"br100", "ap1", "sw"}
        async with session.post(f"http://127.0.0.1:{port}/", data="x") as resp:
            assert resp.status == 405
    finally:
        await runner.cleanup()


def test_address_forms() -> None:
    assert normalize_url("10.10.10.30") == "http://10.10.10.30:8443"
    assert normalize_url("http://gk.lan:9443/") == "http://gk.lan:9443"
    for bad in ("https://10.0.0.1", "ftp://x", "http://user@host", "http://host/path"):
        with pytest.raises(ValueError):
            normalize_url(bad)


async def test_bad_requests_reach_no_device(gatekeeper) -> None:
    url, gk, session = gatekeeper
    async with session.post(f"{url}/v1/devices/nope/run", json={"command": "show version"}) as resp:
        assert resp.status == 404 and (await resp.json())["error"] == "not_found"
    async with session.post(f"{url}/v1/devices/br100/run", data="not json") as resp:
        assert resp.status == 400
    async with session.post(f"{url}/v1/devices/br100/run", json={"command": ["show", "version"]}) as resp:
        assert resp.status == 400
    async with session.post(f"{url}/v1/devices/br100/sequence", json={"commands": []}) as resp:
        assert resp.status == 400
    async with session.post(f"{url}/v1/devices/br100/run", json={"command": "show version", "hide": "x"}) as resp:
        assert resp.status == 400
    assert gk.devices["br100"].client.sent == []


def test_wing_access_points_are_read_only(tmp_path) -> None:
    assert policy.check("wing", "show wireless client", set()).allowed
    for command in ("wlan home", "shutdown", "commit write memory", "reload", "ssid x"):
        assert not policy.check("wing", command, ALL).allowed, command
    assert not policy.check_reboot("wing", "reload", ALL).allowed
    ap = {"host": "10.10.10.6", "username": "admin", "dialect": "wing"}
    assert make_config(tmp_path, {"ap410": ap}).devices["ap410"].dialect == "wing"
    with pytest.raises(ConfigError, match="read only"):
        make_config(tmp_path, {"ap410": {**ap, "allow": ["wifi"]}})


# --------------------------------------------------------------------------
# Read-only addresses (the monitoring dashboard)
# --------------------------------------------------------------------------


async def test_a_reader_may_only_read(tmp_path) -> None:
    cfg = make_config(tmp_path, DEVICES, allowed=["10.10.10.20"], server={"readers": ["127.0.0.1"], "reader_requests_per_minute": 5})
    runner, url, gk = await start_gatekeeper(tmp_path, cfg, FakeDevice)
    try:
        async with aiohttp.ClientSession() as session:
            api = GatekeeperApi(session, url)
            assert {d["id"] for d in await api.devices()} == {"br100", "ap1", "sw"}
            out = await GatekeeperClient(api, "br100").run("show running-config")
            assert "topsecret1" not in out
            # A change the device allows to Home Assistant is still refused to a reader.
            async with session.post(f"{url}/v1/devices/br100/run", json={"command": "no interface mgt0.1 dhcp-server enable"}) as resp:
                assert resp.status == 403 and "only read" in (await resp.json())["message"]
            for path, body in (
                ("/v1/devices/br100/close", {}), ("/v1/devices/br100/reboot", {}), ("/v1/devices/br100/connect", {}),
                ("/v1/devices/sw/sequence", {"commands": ["show vlan"]}), ("/v1/devices/br100/dialect", {"dialect": "hiveos"}),
            ):  # fmt: skip
                async with session.post(f"{url}{path}", json=body) as resp:
                    assert resp.status == 403, path
            # Its own request limit (5 a minute here): 3 used above that reached the handler.
            statuses = []
            for _ in range(4):
                async with session.post(f"{url}/v1/devices/ap1/run", json={"command": "show version"}) as resp:
                    statuses.append(resp.status)
            assert statuses[-1] == 429 and statuses[0] == 200
    finally:
        await runner.cleanup()
    assert gk.devices["br100"].client.sent == ["show running-config"]
    audit = (tmp_path / "audit.jsonl").read_text()
    assert "read-only address" in audit and "only read (show commands)" in audit
    assert gk.status()["readers"] == ["127.0.0.1/32"]


def test_reader_settings_are_checked(tmp_path) -> None:
    with pytest.raises(ConfigError, match="one or the other"):
        make_config(tmp_path, DEVICES, allowed=["10.10.10.20"], server={"readers": ["10.10.10.0/24"]})
    with pytest.raises(ConfigError, match="readers must be a list"):
        make_config(tmp_path, DEVICES, server={"readers": "10.10.10.31"})
    assert make_config(tmp_path, DEVICES).server.readers == ()


def test_a_switch_on_its_serial_console(tmp_path) -> None:
    from aerohive_gatekeeper.engine import ssh_client_factory

    port = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_TEST01-if00-port0"
    summit = {"name": "Summit", "serial_port": port, "username": "admin", "dialect": "exos", "allow": ["switch_ports"]}
    cfg = make_config(tmp_path, {"summit": summit}, secrets={"devices": {"summit": {"password": ""}}})
    dev = cfg.devices["summit"]
    assert dev.serial_port == port and dev.baudrate == 9600 and dev.password is None and dev.where == f"serial console {port}"
    assert dev.public()["connection"] == "serial"
    client = ssh_client_factory(tmp_path / "known_hosts")(dev)
    assert client.is_serial and client._password is None  # no password: the console is logged in without one
    assert make_config(tmp_path, {"summit": summit}, secrets={}).devices["summit"].password is None  # no secrets entry

    def bad(table: dict[str, Any], secrets: dict[str, Any] | None = None) -> str:
        with pytest.raises(ConfigError) as err:
            make_config(tmp_path, {"summit": {**summit, **table}}, secrets=secrets or {})
        return str(err.value)

    assert "serial_port must be" in bad({"serial_port": "/etc/shadow"})
    assert "serial_port must be" in bad({"serial_port": "/dev/serial/by-id/../../sda"})
    assert "not both" in bad({"host": "10.10.10.3"})
    assert "baudrate" in bad({"baudrate": 1234})
    assert "a serial console works" in bad({"dialect": "wing", "allow": []})
    assert "not a key_file" in bad({}, {"devices": {"summit": {"key_file": "/root/k"}}})
    ssh = {"name": "BR100", "host": "192.168.85.1", "username": "admin", "baudrate": 9600}
    with pytest.raises(ConfigError, match="baudrate goes with serial_port"):
        make_config(tmp_path, {"br100": ssh})
