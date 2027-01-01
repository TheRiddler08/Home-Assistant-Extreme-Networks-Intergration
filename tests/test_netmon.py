"""netmon, the UPS and network monitoring dashboard: its readers, settings, map and web server."""

from __future__ import annotations

import io
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"
if str(ROOT / "netmon") not in sys.path:
    sys.path.insert(0, str(ROOT / "netmon"))

from netmon import nut, probes, topology  # noqa: E402
from netmon.config import ConfigError, parse  # noqa: E402
from netmon.history import History  # noqa: E402
from netmon.monitor import Monitor  # noqa: E402
from netmon.sources import (  # noqa: E402
    GatekeeperReader,
    OpnsenseReader,
    ProxmoxReader,
    parse_opnsense_gateways,
    parse_opnsense_interfaces,
)


@pytest.fixture(autouse=True)
def _allow_localhost_sockets() -> None:
    try:
        import pytest_socket
    except ImportError:
        return
    pytest_socket.enable_socket()
    pytest_socket.socket_allow_hosts(["127.0.0.1"])


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- NUT

PSA6_VARS = {
    "device.mfr": "Vertiv", "device.model": "PSA6-1500LVT", "ups.status": "OL CHRG", "battery.charge": "97",
    "ups.load": "40", "input.voltage": "121.0", "output.voltage": "121.0", "battery.voltage": "27.3",
    "ups.vendorid": "10af", "ups.productid": "0004", "ups.mfr": 'Vertiv "Liebert"',
}  # fmt: skip


class FakeUpsd:
    """Answers NUT's LIST UPS and LIST VAR like upsd does, on 127.0.0.1."""

    def __init__(self, ups: dict[str, dict[str, str]]) -> None:
        self.ups = ups
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.queries: list[str] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                data = b""
                while b"LOGOUT\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                for line in data.decode().splitlines():
                    if line == "LOGOUT":
                        conn.sendall(b"OK Goodbye\n")
                        continue
                    self.queries.append(line)
                    words = line.split()
                    if words[:2] == ["LIST", "UPS"]:
                        body = "".join(f'UPS {n} "{n} desc"\n' for n in self.ups)
                        conn.sendall(f"BEGIN LIST UPS\n{body}END LIST UPS\n".encode())
                    elif words[:2] == ["LIST", "VAR"] and words[2] in self.ups:
                        body = "".join(
                            f'VAR {words[2]} {k} "{v.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}"\n'
                            for k, v in self.ups[words[2]].items()
                        )
                        conn.sendall(f"BEGIN LIST VAR {words[2]}\n{body}END LIST VAR {words[2]}\n".encode())
                    else:
                        conn.sendall(b"ERR UNKNOWN-UPS\n")

    def close(self) -> None:
        self.sock.close()


@pytest.fixture
def upsd():
    server = FakeUpsd({"vertiv": PSA6_VARS, "w150": {"ups.status": "ALARM OL", "battery.charge": "100", "ups.load": "20"}})
    yield server
    server.close()


def test_nut_reads_variables(upsd) -> None:
    client = nut.NutClient("127.0.0.1", upsd.port)
    assert client.list_ups() == {"vertiv": "vertiv desc", "w150": "w150 desc"}
    values = client.list_vars("vertiv")
    assert values["battery.charge"] == "97" and values["ups.mfr"] == 'Vertiv "Liebert"'
    with pytest.raises(nut.NutError, match="UNKNOWN-UPS"):
        client.list_vars("nope")
    with pytest.raises(nut.NutError, match="bad UPS name"):
        client.list_vars("vertiv\nINSTCMD vertiv shutdown.return")
    assert all(q.startswith("LIST ") for q in upsd.queries)  # reads only, never a command


def test_nut_unreachable() -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(nut.NutError, match="can't reach upsd"):
        nut.NutClient("127.0.0.1", port, timeout=1).list_vars("vertiv")


def test_ups_watts_come_from_load_and_rated_watts() -> None:
    state = nut.summarize("vertiv", PSA6_VARS, rated_watts=935, plan_watts=750)
    assert state.load_watts == 374.0 and state.watts_from == "load"
    assert state.state == "ok" and state.model == "Vertiv PSA6-1500LVT" and state.runtime is None
    # A UPS that reports its own watts wins over the estimate.
    assert nut.summarize("x", PSA6_VARS | {"ups.realpower": "300"}, rated_watts=935).load_watts == 300
    assert nut.summarize("x", PSA6_VARS | {"ups.realpower.nominal": "900"}).rated_watts == 900


@pytest.mark.parametrize(
    ("status", "expected"),
    [("OL", "ok"), ("OL CHRG", "ok"), ("OB DISCHRG", "battery"), ("OB LB", "low"), ("OL FSD", "low"), ("OL RB", "problem"),
     ("ALARM OL", "ok"), ("", "unknown")],
)  # fmt: skip
def test_ups_states(status: str, expected: str) -> None:
    # ALARM alone doesn't count: NUT 2.8.1 shows a false "no battery" alarm on WalleCube UPSes.
    assert nut.summarize("u", {"ups.status": status}).state == expected


def test_nut_quoted_values() -> None:
    assert nut._split('VAR u ups.mfr "A \\"B\\" C"') == ["VAR", "u", "ups.mfr", 'A "B" C']


# --------------------------------------------------------------------------- settings

BASE: dict[str, Any] = {
    "ups": [{"name": "vertiv", "title": "Rack", "rated_watts": 935, "plan_watts": 750, "powers": ["pve1"]}],
    "hosts": [
        {"id": "opnsense", "name": "OPNsense", "address": "10.10.10.1", "kind": "router", "opnsense": True},
        {"id": "summit", "name": "Summit", "address": "10.10.10.5", "kind": "switch", "gatekeeper": "summit"},
        {"id": "pve1", "name": "Proxmox 1", "address": "10.10.10.10", "kind": "proxmox", "tcp_ports": [8006]},
    ],
    "links": [{"from": "opnsense", "to": "summit", "port": "igc1"}],
}  # fmt: skip


def test_settings_are_checked() -> None:
    cfg = parse(BASE)
    assert cfg.ups[0].plan_watts == 750 and cfg.host("pve1").tcp_ports == (8006,)
    bad = [
        ({"hosts": [{"id": "Bad Id"}]}, "lower-case"),
        ({"ups": [{"name": "u", "powers": ["nowhere"]}]}, "powers must list ids"),
        ({"ups": [{"name": "u", "rated_watts": 935, "plan_watts": 1000}]}, "can't be more"),
        ({"links": [{"from": "opnsense", "to": "opnsense"}]}, "two different ids"),
        ({"gatekeeper": {"url": "http://10.10.10.30:8443/v1"}}, "nothing after the port"),
        ({"opnsense": {"url": "https://10.10.10.1"}}, "read-only API key"),
        ({"proxmox": [{"host": "pve1", "url": "https://10.10.10.10:8006", "node": "pve1"}]}, "token_id"),
        ({"web": {"colour": "red"}}, "unknown setting colour"),
    ]
    for change, message in bad:
        with pytest.raises(ConfigError, match=message):
            parse(BASE | change)
    cfg = parse(
        BASE | {"proxmox": [{"host": "pve1", "url": "https://10.10.10.10:8006", "node": "pve1"}]},
        {"proxmox": {"pve1": {"token_id": "netmon@pve!dash", "secret": "abc"}}},
    )
    assert cfg.proxmox[0].token_id == "netmon@pve!dash"


def test_example_settings_are_valid() -> None:
    import tomllib

    raw = tomllib.loads((ROOT / "netmon" / "config.example.toml").read_text())
    secrets = tomllib.loads((ROOT / "netmon" / "secrets.example.toml").read_text())
    cfg = parse(raw, secrets)
    assert [u.name for u in cfg.ups] == ["vertiv", "w150"]


# --------------------------------------------------------------------------- ping and own traffic


def test_rates_from_counters() -> None:
    meter = probes.RateMeter()
    assert meter.update("p", 1000, 0, now=10) == (None, None)
    assert meter.update("p", 126000, 1000, now=20) == (100000.0, 800.0)
    assert meter.update("p", 5, 5, now=30) == (None, None)  # counters reset


def test_proc_net_dev(tmp_path) -> None:
    f = tmp_path / "dev"
    f.write_text(
        "Inter-|   Receive |  Transmit\n face |bytes packets errs drop fifo frame compressed multicast|bytes packets\n"
        "    lo: 100 1 0 0 0 0 0 0 100 1 0 0 0 0 0 0\n  ens18: 5000 10 0 0 0 0 0 0 7000 9 0 0 0 0 0 0\n"
    )
    assert probes.read_proc_net_dev(f) == {"ens18": probes.Counters(5000, 7000)}


def test_tcp_ping_counts_a_refused_port_as_an_answer() -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert probes.tcp_ping("127.0.0.1", port, 1) is not None  # nothing listens: refused, but the host answered
    result = probes.probe("127.0.0.1", (port,), 1)
    assert result.up and result.method in ("icmp", "tcp")


# --------------------------------------------------------------------------- the gatekeeper, read only


class FakeOpener:
    """Stands in for urllib: answers by path, records what was asked."""

    def __init__(self, answer) -> None:
        self.answer = answer
        self.asked: list[tuple[str, str, Any]] = []

    def __call__(self, req: urllib.request.Request, timeout: float = 0):
        body = json.loads(req.data) if req.data else None
        self.asked.append((req.get_method(), req.full_url, body))
        status, payload = self.answer(req, body)
        if status != 200:
            raise urllib.error.HTTPError(req.full_url, status, "error", {}, io.BytesIO(json.dumps(payload).encode()))
        return io.BytesIO(json.dumps(payload).encode())


EXOS = {
    "show ports no-refresh": "synthetic_exos_show_ports.txt",
    "show ports statistics no-refresh": "synthetic_exos_show_ports_statistics.txt",
    "show lldp neighbors": "synthetic_exos_show_lldp_neighbors.txt",
}
SR = {"show port all": "sr2208p_show_port_all.txt", "show lldp remote-device all": "sr2208p_show_lldp_remote_device_all.txt",
      "show interface ethernet 1/0/1": "sr2208p_show_interface_ethernet_1_0_1.txt"}  # fmt: skip


def gatekeeper_answers(req, body):
    if req.full_url.endswith("/v1/devices"):
        return 200, {"devices": [{"id": "summit", "name": "Summit", "dialect": "exos", "state": {"hostname": "Summit-X450e"}},
                                 {"id": "sr", "name": "SR2208P", "dialect": "switch", "state": {}}]}  # fmt: skip
    command = body["command"]
    table = EXOS if "/summit/" in req.full_url else SR
    if command in table:
        return 200, {"output": fixture(table[command])}
    if command.startswith("show interface ethernet"):
        return 422, {"error": "command", "message": "unknown command"}
    return 403, {"error": "forbidden", "message": "this address may only read"}


def test_gatekeeper_reader_reads_ports_and_neighbours() -> None:
    opener = FakeOpener(gatekeeper_answers)
    reader = GatekeeperReader("http://10.10.10.30:8443", opener=opener)
    devices = reader.devices()
    summit = reader.read(devices[0])
    assert summit.ok and summit.hostname == "Summit-X450e"
    up = [p for p in summit.ports.values() if p.up]
    assert up and all(p.speed_mbps for p in up)
    assert any(p.neighbor == "AH-7c0680" and p.neighbor_kind == "ap" for p in summit.ports.values())
    sr = reader.read(devices[1])
    assert sr.ok and "1/0/1" in sr.ports
    assert sr.ports["1/0/2"].neighbor == "AH-112200"
    # Every request was a device list or a read.
    for method, url, body in opener.asked:
        assert (method == "GET" and url.endswith("/v1/devices")) or (url.endswith("/run") and body["command"].startswith("show "))


def test_gatekeeper_reader_turns_traffic_counters_into_rates(monkeypatch) -> None:
    reader = GatekeeperReader("http://gk:8443", opener=FakeOpener(gatekeeper_answers))
    dev = reader.devices()[0]
    clock = iter([100.0, 160.0])
    monkeypatch.setattr("netmon.sources.time.monotonic", lambda: next(clock))
    reader.read(dev)
    # Second read: same counters + 60 s -> 0 b/s, which is a number (not unknown).
    second = reader.read(dev)
    assert any(p.rx_bps == 0.0 for p in second.ports.values() if p.rx_bytes is not None)


def test_gatekeeper_reader_reports_errors() -> None:
    reader = GatekeeperReader("http://gk:8443", opener=FakeOpener(lambda req, body: (403, {"message": "this address may not use the gatekeeper"})))
    with pytest.raises(Exception, match="403"):
        reader.devices()
    reading = reader.read({"id": "summit", "dialect": "exos"})
    assert not reading.ok and "may not use" in reading.error


async def test_reader_against_a_real_gatekeeper(tmp_path) -> None:
    """The dashboard's reader, through a running gatekeeper that lists it under readers."""
    import asyncio

    from .gatekeeper_helpers import make_config, start_gatekeeper
    from .test_gatekeeper import FakeDevice

    cfg = make_config(tmp_path, {"sw": {"host": "10.10.10.5", "username": "admin", "dialect": "exos", "allow": ["switch_ports"]}},
                      allowed=["10.10.10.20"], server={"readers": ["127.0.0.1"]})  # fmt: skip
    runner, url, gk = await start_gatekeeper(tmp_path, cfg, FakeDevice)
    try:
        reader = GatekeeperReader(url)
        devices = await asyncio.to_thread(reader.devices)
        reading = await asyncio.to_thread(reader.read, devices[0])
        assert reading.ok, reading.error
        with pytest.raises(Exception, match="only read"):
            await asyncio.to_thread(reader.run, "sw", "disable ports 4")
    finally:
        await runner.cleanup()
    assert "disable ports 4" not in gk.devices["sw"].client.sent


# --------------------------------------------------------------------------- OPNsense and Proxmox


def test_opnsense_interfaces_and_gateways() -> None:
    interfaces = parse_opnsense_interfaces(json.loads(fixture("opnsense/interfaces_info.json")))
    assert interfaces and any(i["wan"] for i in interfaces.values())
    assert all(i["label"] for i in interfaces.values())
    gateways = parse_opnsense_gateways(json.loads(fixture("opnsense/gateways.json")))
    assert gateways and all("online" in g for g in gateways)


def test_opnsense_reader_uses_the_key_and_explains_a_refusal() -> None:
    def answer(req, body):
        assert req.get_header("Authorization").startswith("Basic ")
        if "interfaces" in req.full_url:
            return 200, json.loads(fixture("opnsense/interfaces_info.json"))
        return 403, {}

    reading = OpnsenseReader("https://10.10.10.1", "k", "s", opener=FakeOpener(answer)).read()
    assert reading["ok"] and reading["interfaces"] and "privilege" in reading["error"]


def test_proxmox_reader() -> None:
    def answer(req, body):
        assert req.get_header("Authorization") == "PVEAPIToken=netmon@pve!dash=secret"
        if req.full_url.endswith("/status"):
            return 200, {"data": {"cpu": 0.071, "memory": {"used": 4e9, "total": 16e9}, "uptime": 3600, "pveversion": "pve-manager/8.3"}}
        if req.full_url.endswith("/qemu"):
            return 200, {"data": [{"vmid": 100, "name": "opnsense", "status": "running", "cpu": 0.02, "mem": 1e9, "maxmem": 2e9},
                                  {"vmid": 110, "name": "old", "status": "stopped"}]}  # fmt: skip
        return 200, {"data": []}

    opener = FakeOpener(answer)
    r = ProxmoxReader("https://10.10.10.2:8006", "tiny", "netmon@pve!dash", "secret", opener=opener).read()
    assert r["ok"] and r["cpu_percent"] == 7.1 and [g["name"] for g in r["guests"]] == ["opnsense", "old"]
    assert all(method == "GET" for method, _, _ in opener.asked)
    denied = ProxmoxReader("https://x:8006", "tiny", "a@pve!b", "c", opener=FakeOpener(lambda req, body: (401, {}))).read()
    assert not denied["ok"] and "PVEAuditor" in denied["error"]


# --------------------------------------------------------------------------- the map


def test_map_from_settings_lldp_and_opnsense() -> None:
    cfg = parse(BASE)
    state = {
        "ping": {"summit": {"up": True, "ms": 1.0}, "pve1": {"up": False, "ms": None}},
        "devices": {"summit": {"id": "summit", "hostname": "Summit-X450e", "clients": None, "ports": [
            {"name": "1", "up": True, "speed_mbps": 1000, "rx_bps": 5e8, "tx_bps": 1e8, "neighbor": "Proxmox 1"},
            {"name": "5", "up": True, "speed_mbps": 1000, "rx_bps": 1e6, "tx_bps": 1e6, "neighbor": "ap410-1A2B3C", "neighbor_kind": "ap"},
        ]}},
        "opnsense": {"interfaces": [{"device": "igc0", "label": "WAN", "wan": True, "up": True, "speed_mbps": 1000, "rx_bps": 1e7, "tx_bps": 1e6},
                                    {"device": "igc1", "label": "LAN", "wan": False, "up": True, "speed_mbps": 1000, "rx_bps": 1e6, "tx_bps": 2e8}],
                     "gateways": [{"online": True, "delay_ms": 9.0}]},
    }  # fmt: skip
    graph = topology.build(cfg, state)
    nodes = {n["id"]: n for n in graph["nodes"]}
    assert nodes["pve1"]["up"] is False and nodes["pve1"]["ups"] == "vertiv"
    assert nodes["lldp-ap4101a2b3c"]["kind"] == "ap" and nodes["lldp-ap4101a2b3c"]["found_by"] == "lldp"
    assert nodes["internet"]["ms"] == 9.0
    links = {(link["a"], link["b"]): link for link in graph["links"]}
    assert links[("summit", "pve1")]["utilization"] == 50.0  # found by LLDP, matched by name
    assert links[("opnsense", "summit")]["speed_mbps"] == 1000  # the setting's port igc1 on OPNsense
    assert links[("opnsense", "internet")]["label"] == "WAN"
    assert graph["power"] == [{"ups": "vertiv", "title": "Rack", "powers": ["pve1"]}]


# --------------------------------------------------------------------------- history


def test_history_buckets_and_survives_a_restart(tmp_path) -> None:
    h = History(30, 1, tmp_path / "history.json")
    now = time.time()
    for i in range(120):
        h.add({"a": float(i), "gap": None if i % 2 else 1.0}, now=now - 3600 + i * 30)
    got = h.query(3600, points=60)
    assert 55 <= len(got["a"]) <= 61 and got["a"][-1][1] > got["a"][0][1]
    h.save()
    h2 = History(30, 1, tmp_path / "history.json")
    h2.load()
    assert h2.query(3600, points=60)["a"] == got["a"]
    (tmp_path / "history.json").write_text("{broken")
    History(30, 1, tmp_path / "history.json").load()  # a broken file is ignored


# --------------------------------------------------------------------------- the whole service


def _monitor(tmp_path, upsd) -> Monitor:
    raw = BASE | {"ups": [BASE["ups"][0] | {"port": upsd.port}], "web": {"state_dir": str(tmp_path)}, "gatekeeper": {"url": "http://gk:8443"}}
    cfg = parse(raw)
    return Monitor(
        cfg, gatekeeper=GatekeeperReader("http://gk:8443", opener=FakeOpener(gatekeeper_answers)),
        prober=lambda address, ports, timeout: probes.PingResult(address != "10.10.10.10", 0.5, "icmp"),
        net_dev=lambda: {"ens18": probes.Counters(1, 1)}, history=History(30, 24, tmp_path / "h.json"),
    )  # fmt: skip


def test_monitor_end_to_end(tmp_path, upsd) -> None:
    mon = _monitor(tmp_path, upsd)
    mon.poll_ups(), mon.poll_ping(), mon.poll_gatekeeper(), mon.poll_local()
    snap = mon.snapshot()
    assert snap["ups"][0]["load_watts"] == 374.0 and snap["ups"][0]["status_text"] == ["on mains", "charging"]
    assert snap["summary"]["hosts_up"] == 2 and snap["summary"]["hosts_known"] == 3
    assert snap["devices"][0]["id"] == "summit"  # only the gatekeeper devices that a host names
    json.dumps(snap, allow_nan=False)
    mon.sample()
    assert "ups:vertiv:watts" in mon.history.query(3600)


def test_web_server(tmp_path, upsd) -> None:
    from netmon.server import serve

    mon = _monitor(tmp_path, upsd)
    mon.poll_ups()
    mon.sample()
    httpd = serve(mon, "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(base + "/") as resp:
            assert b"Network and power" in resp.read()
            assert "frame-ancestors 'none'" in resp.headers["Content-Security-Policy"]
        with opener.open(base + "/api/state") as resp:
            assert json.loads(resp.read())["ups"][0]["name"] == "vertiv"
        with opener.open(base + "/api/history?range=1h") as resp:
            assert "ups:vertiv:charge" in json.loads(resp.read())["series"]
        for path, method, code in (("/api/history?range=1y", "GET", 400), ("/api/state", "POST", 405), ("/../etc/passwd", "GET", 404)):
            with pytest.raises(urllib.error.HTTPError) as err:
                opener.open(urllib.request.Request(base + path, method=method, data=b"" if method == "POST" else None))
            assert err.value.code == code
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_demo_builds() -> None:
    from netmon.demo import build_monitor

    mon = build_monitor()
    mon.poll_ups(), mon.poll_ping(), mon.poll_gatekeeper(), mon.poll_opnsense(), mon.poll_proxmox(), mon.poll_local()
    snap = mon.snapshot()
    assert {u["name"] for u in snap["ups"]} == {"vertiv", "w150"}
    assert snap["proxmox"]["tiny"]["guests"][0]["name"] == "opnsense"
    json.dumps(snap, allow_nan=False)


def test_dashboard_site_only_with_a_login(tmp_path) -> None:
    """Caddy refuses an empty login list, which would also take the gatekeeper's page down."""
    from netmon.__main__ import NO_SITE, write_caddy_site

    template, target = tmp_path / "caddy-site", tmp_path / "netmon.caddy"
    template.write_text("https://10.10.10.30:443 {\n}\n")
    write_caddy_site(True, template, target)
    assert target.read_text() == template.read_text()
    write_caddy_site(False, template, target)
    assert target.read_text() == NO_SITE and not (tmp_path / "netmon.new").exists()
