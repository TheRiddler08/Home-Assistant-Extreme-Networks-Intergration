"""Made-up data, to try the page without a UPS or a network: ``netmon demo --port 8090``.

Nothing here talks to a real device. The names follow the example settings.
"""

from __future__ import annotations

import math
import random
import time
from typing import Any

from .config import parse
from .history import History
from .probes import Counters, PingResult
from .sources import DeviceReading, Port

DEMO_CONFIG: dict[str, Any] = {
    "web": {"sample_seconds": 60, "history_hours": 24, "state_dir": "/nonexistent"},
    "ups": [{"name": "vertiv", "title": "Vertiv PSA6-1500 (rack)", "rated_watts": 935, "plan_watts": 750,
             "powers": ["pve1", "summit"]},
            {"name": "w150", "title": "WalleCube W150 (router box)", "host": "10.10.10.2", "rated_watts": 150, "plan_watts": 120,
             "powers": ["tiny"]}],
    "hosts": [
        {"id": "tiny", "name": "Router box (Proxmox)", "address": "10.10.10.2", "kind": "proxmox"},
        {"id": "opnsense", "name": "OPNsense", "address": "10.10.10.1", "kind": "router", "opnsense": True},
        {"id": "summit", "name": "Summit X450e", "address": "10.10.10.5", "kind": "switch", "gatekeeper": "summit"},
        {"id": "br100", "name": "BR100", "address": "192.168.85.1", "kind": "router", "gatekeeper": "br100"},
        {"id": "ap410", "name": "AP410i", "address": "10.10.10.8", "kind": "ap", "gatekeeper": "ap410"},
        {"id": "pve1", "name": "Proxmox 1", "address": "10.10.10.10", "kind": "proxmox"},
        {"id": "ha", "name": "Home Assistant", "address": "10.10.10.20", "kind": "ha"},
        {"id": "gatekeeper", "name": "Gatekeeper", "address": "10.10.10.30", "kind": "gatekeeper"},
        {"id": "netmon", "name": "netmon", "address": "10.10.10.31", "kind": "server"},
        {"id": "unifi", "name": "UniFi AP", "address": "10.10.10.9", "kind": "ap"},
    ],
    "links": [
        {"from": "tiny", "to": "opnsense", "label": "VM"},
        {"from": "opnsense", "to": "summit", "label": "LAN", "port": "igc1"},
        {"from": "summit", "to": "pve1", "port": "1"},
        {"from": "pve1", "to": "ha", "label": "VM"},
        {"from": "pve1", "to": "gatekeeper", "label": "VM"},
        {"from": "pve1", "to": "netmon", "label": "VM"},
        {"from": "summit", "to": "unifi", "port": "7"},
    ],
    "gatekeeper": {"url": "http://10.10.10.30:8443"},
    "opnsense": {"url": "https://10.10.10.1"},
    "local": {"host": "netmon"},
    "proxmox": [{"host": "tiny", "url": "https://10.10.10.2:8006", "node": "tiny"},
                {"host": "pve1", "url": "https://10.10.10.10:8006", "node": "pve1"}],
}  # fmt: skip


def wave(period: float, phase: float = 0.0, now: float | None = None) -> float:
    now = time.time() if now is None else now
    return 0.5 + 0.5 * math.sin(2 * math.pi * now / period + phase)


class DemoNut:
    def __init__(self, host: str, port: int) -> None:
        pass

    def list_vars(self, ups: str) -> dict[str, str]:
        if ups == "w150":  # a DC UPS: no voltages or watts of its own, and NUT 2.8.1's false "no battery" alarm
            return {"device.mfr": "WalleCube", "device.model": "Smart UPS W150", "ups.status": "ALARM OL", "battery.charge": "100",
                    "battery.runtime": "5400", "ups.load": f"{18 + 6 * wave(1500):.0f}"}  # fmt: skip
        load = 38 + 14 * wave(1800)
        return {"device.mfr": "Vertiv", "device.model": "PSA6-1500LVT", "ups.status": "OL CHRG" if wave(7200) < 0.9 else "OL",
                "battery.charge": f"{min(100, 92 + 8 * wave(7200)):.0f}", "ups.load": f"{load:.0f}", "input.voltage": f"{120 + 2 * wave(600):.1f}",
                "output.voltage": "120.0", "battery.voltage": "27.2", "battery.runtime": f"{int(2400 - load * 25)}"}  # fmt: skip


class DemoGatekeeper:
    def __init__(self) -> None:
        self.start = time.time()

    def devices(self) -> list[dict[str, Any]]:
        return [{"id": "summit", "name": "Summit X450e", "dialect": "exos", "state": {"hostname": "Summit-X450e"}},
                {"id": "br100", "name": "BR100", "dialect": "hiveos", "state": {"hostname": "BR100"}},
                {"id": "ap410", "name": "AP410i", "dialect": "wing", "state": {"hostname": "ap410-1A2B3C"}}]  # fmt: skip

    def read(self, device: dict[str, Any]) -> DeviceReading:
        r = DeviceReading(id=device["id"], name=device["name"], dialect=device["dialect"], ok=True, hostname=device["state"]["hostname"])
        if device["id"] == "summit":
            for n in range(1, 13):
                up = n in (1, 2, 5, 7, 12)
                p = Port(name=str(n), up=up, speed_mbps=1000 if up else None)
                if up:
                    base = {1: 180e6, 2: 25e6, 5: 4e6, 7: 60e6, 12: 2e6}[n]
                    p.rx_bps, p.tx_bps = base * (0.4 + wave(900, n)), base * 0.6 * (0.4 + wave(1300, n))
                r.ports[p.name] = p
            r.ports["2"].neighbor, r.ports["2"].neighbor_kind = "BR100", "network"
            r.ports["5"].neighbor, r.ports["5"].neighbor_kind = "ap410-1A2B3C", "ap"
            r.ports["12"].neighbor, r.ports["12"].neighbor_kind = "office-switch", "network"
        elif device["id"] == "br100":
            r.ports["eth0"] = Port(name="eth0", up=True, speed_mbps=1000, rx_bps=20e6 * wave(700), tx_bps=8e6 * wave(500))
            r.clients = 6
        else:
            r.clients = 9 + int(4 * wave(3600))
        r.read_at = time.time()
        return r


class DemoOpnsense:
    def read(self) -> dict[str, Any]:
        return {"ok": True, "error": None, "read_at": time.time(), "interfaces": [
            {"device": "igc0", "label": "WAN", "identifier": "wan", "up": True, "speed_mbps": 1000, "wan": True,
             "rx_bps": 120e6 * (0.3 + wave(1200)), "tx_bps": 18e6 * (0.3 + wave(900))},
            {"device": "igc1", "label": "LAN", "identifier": "lan", "up": True, "speed_mbps": 1000, "wan": False,
             "rx_bps": 20e6 * (0.3 + wave(900)), "tx_bps": 110e6 * (0.3 + wave(1200))},
        ], "gateways": [{"name": "WAN_DHCP", "online": True, "status": "none", "delay_ms": 9.5 + 3 * wave(300), "loss_percent": 0.0}]}  # fmt: skip


class DemoProxmox:
    def __init__(self, guests: list[tuple[int, str, bool]]) -> None:
        self.guests = guests

    def read(self) -> dict[str, Any]:
        return {"ok": True, "error": None, "node": "demo", "read_at": time.time(), "cpu_percent": round(6 + 10 * wave(900), 1),
                "memory_used": 9.1e9, "memory_total": 16e9, "uptime": 86400 * 12, "version": "pve-manager/8.3.2",
                "guests": [{"id": i, "name": n, "kind": "VM", "running": r, "cpu_percent": round(2 + 3 * wave(600, i), 1) if r else None,
                            "memory_used": 1.5e9 if r else None, "memory_total": 2e9, "uptime": 86400 * 3 if r else None}
                           for i, n, r in self.guests]}  # fmt: skip


def demo_prober(address: str, ports: tuple[int, ...], timeout: float) -> PingResult:
    if address == "10.10.10.9":  # one host is down in the demo
        return PingResult(False, None, "icmp")
    return PingResult(True, round(0.3 + random.random() * (3 if address.startswith("192.") else 1), 2), "icmp")


def demo_net_dev() -> dict[str, Counters]:
    t = time.time()
    return {"ens18": Counters(int(t * 900_000), int(t * 300_000))}


def build_monitor():  # -> Monitor
    from .monitor import Monitor

    tok = {"token_id": "netmon@pve!demo", "secret": "demo"}
    cfg = parse(DEMO_CONFIG, {"opnsense": {"key": "demo", "secret": "demo"}, "proxmox": {"tiny": tok, "pve1": tok}})
    mon = Monitor(cfg, nut_factory=DemoNut, gatekeeper=DemoGatekeeper(), opnsense=DemoOpnsense(), prober=demo_prober,  # type: ignore[arg-type]
                  net_dev=demo_net_dev, history=History(60, 24, None),
                  proxmox={"tiny": DemoProxmox([(100, "opnsense", True)]),
                           "pve1": DemoProxmox([(101, "homeassistant", True), (102, "gatekeeper", True), (103, "netmon", True),
                                                (110, "test-vm", False)])})  # fmt: skip
    # A day of made-up history, so the charts have something to show at once.
    now = time.time()
    for i in range(24 * 60, 0, -1):
        t = now - i * 60
        load = 38 + 14 * wave(43200, now=t)
        outage = 6 * 3600 < i * 60 < 6 * 3600 + 900  # a 15-minute outage six hours ago
        values = {"ups:vertiv:watts": load / 100 * 935, "ups:vertiv:charge": (100 - (6 * 3600 + 900 - i * 60) / 900 * 22) if outage else 100,
                  "wan:rx": 120e6 * (0.3 + wave(86400, 1, now=t)), "wan:tx": 18e6 * (0.3 + wave(86400, 1.4, now=t))}  # fmt: skip
        values["ups:w150:watts"] = (18 + 6 * wave(21600, now=t)) / 100 * 150
        values["ups:w150:charge"] = 100.0
        for h, base in (("tiny", 0.3), ("opnsense", 0.4), ("summit", 0.6), ("pve1", 0.3), ("ha", 0.5), ("gatekeeper", 0.4), ("netmon", 0.2), ("br100", 1.8), ("ap410", 0.9),
                        ("internet", 10.0)):  # fmt: skip
            values[f"ping:{h}"] = round(base + random.random() * base, 2)
        values["ping:unifi"] = None if i < 40 else 0.9
        for key, base in (("opnsense~summit", 110e6), ("summit~pve1", 180e6), ("summit~unifi", 60e6), ("summit~br100", 25e6),
                          ("summit~ap410", 4e6), ("opnsense~internet", 120e6)):  # fmt: skip
            values[f"link:{key}:rx"] = base * (0.3 + wave(86400, 1, now=t)) * (0.85 + 0.3 * random.random())
            values[f"link:{key}:tx"] = base * 0.4 * (0.3 + wave(86400, 1.4, now=t)) * (0.85 + 0.3 * random.random())
        mon.history.add(values, now=t)
    return mon
