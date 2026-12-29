"""The network diagram: nodes and links, built from the settings plus what LLDP reports.

Links you list under [[links]] are always drawn. A switch or access point read through the
gatekeeper adds a link for each LLDP neighbour on its ports: to one of your hosts when its name or
address matches, otherwise to a new node marked as found by LLDP.
"""

from __future__ import annotations

import re
from typing import Any

from .config import Config


def _norm(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _port_info(port: dict[str, Any] | None) -> dict[str, Any]:
    if not port:
        return {}
    speed, rx, tx = port.get("speed_mbps"), port.get("rx_bps"), port.get("tx_bps")
    util = None
    if speed and (rx is not None or tx is not None):
        util = round(max(rx or 0, tx or 0) / (speed * 1_000_000) * 100, 2)
    return {"up": port.get("up"), "speed_mbps": speed, "rx_bps": rx, "tx_bps": tx, "utilization": util}


def build(cfg: Config, state: dict[str, Any]) -> dict[str, Any]:
    pings: dict[str, Any] = state.get("ping", {})
    devices: dict[str, Any] = state.get("devices", {})
    opn: dict[str, Any] | None = state.get("opnsense")
    local: list[dict[str, Any]] = state.get("local", [])
    powered_by = {h: u.name for u in cfg.ups for h in u.powers}

    nodes: dict[str, dict[str, Any]] = {}
    for h in cfg.hosts:
        p = pings.get(h.id) or {}
        dev = devices.get(h.gatekeeper) if h.gatekeeper else None
        nodes[h.id] = {
            "id": h.id, "name": h.name, "kind": h.kind, "address": h.address, "up": p.get("up"), "ms": p.get("ms"),
            "loss": p.get("loss"), "method": p.get("method"), "ups": powered_by.get(h.id),
            "clients": dev.get("clients") if dev else None, "read_error": dev.get("error") if dev else None,
            "found_by": "settings",
        }  # fmt: skip
        pve = (state.get("proxmox") or {}).get(h.id)
        if pve:
            nodes[h.id]["proxmox"] = {"ok": pve.get("ok"), "error": pve.get("error"), "cpu_percent": pve.get("cpu_percent"),
                                      "guests_running": sum(1 for g in pve.get("guests", []) if g.get("running")),
                                      "guests": len(pve.get("guests", []))}  # fmt: skip

    links: list[dict[str, Any]] = []
    pairs: set[frozenset[str]] = set()

    def port_of(host_id: str, port_name: str | None) -> dict[str, Any] | None:
        host = cfg.host(host_id)
        if not host or not port_name:
            return None
        if host.gatekeeper and (dev := devices.get(host.gatekeeper)):
            return next((p for p in dev.get("ports", []) if p["name"] == port_name), None)
        if host.opnsense and opn:
            return next((i for i in opn.get("interfaces", []) if port_name in (i["device"], i["label"], i.get("identifier"))), None)
        if cfg.this_host == host_id:
            return next((i for i in local if i["name"] == port_name), None)
        return None

    for link in cfg.links:
        pairs.add(frozenset((link.a, link.b)))
        links.append({"a": link.a, "b": link.b, "label": link.label, "port": link.port, "found_by": "settings", **_port_info(port_of(link.a, link.port))})

    # LLDP neighbours seen by devices read through the gatekeeper.
    by_address = {h.address: h.id for h in cfg.hosts if h.address}
    by_name: dict[str, str] = {}
    for h in cfg.hosts:
        by_name[_norm(h.name)] = h.id
        by_name[_norm(h.id)] = h.id
        dev = devices.get(h.gatekeeper) if h.gatekeeper else None
        if dev and dev.get("hostname"):
            by_name[_norm(dev["hostname"])] = h.id
    for h in cfg.hosts:
        dev = devices.get(h.gatekeeper) if h.gatekeeper else None
        if not dev:
            continue
        for port in dev.get("ports", []):
            name = port.get("neighbor")
            if not name:
                continue
            other = by_address.get(port.get("neighbor_address")) or by_name.get(_norm(name))
            if other is None:
                other = "lldp-" + (_norm(name)[:24] or "unknown")
                if other not in nodes:
                    kind = "ap" if port.get("neighbor_kind") == "ap" else "switch" if port.get("neighbor_kind") == "network" else "other"
                    nodes[other] = {"id": other, "name": name, "kind": kind, "address": port.get("neighbor_address"), "up": port.get("up"),
                                    "found_by": "lldp"}  # fmt: skip
            if other == h.id:
                continue
            pair = frozenset((h.id, other))
            if pair in pairs:
                # Already drawn (from settings): fill in this port if the setting named none.
                for link in links:
                    if frozenset((link["a"], link["b"])) == pair and not link.get("port") and link["a"] == h.id:
                        link.update(port=port["name"], **_port_info(port))
                continue
            pairs.add(pair)
            links.append({"a": h.id, "b": other, "label": None, "port": port["name"], "remote_port": port.get("neighbor_port"),
                          "found_by": "lldp", **_port_info(port)})  # fmt: skip

    # The internet, behind OPNsense's WAN.
    router = next((h for h in cfg.hosts if h.opnsense), None)
    if router and opn and not any(h.kind == "internet" for h in cfg.hosts):
        wans = [i for i in opn.get("interfaces", []) if i.get("wan")]
        gws = opn.get("gateways", [])
        if wans or gws:
            gw = gws[0] if gws else {}
            nodes["internet"] = {"id": "internet", "name": "Internet", "kind": "internet", "up": gw.get("online"), "ms": gw.get("delay_ms"),
                                 "loss": gw.get("loss_percent"), "found_by": "opnsense"}  # fmt: skip
            wan = wans[0] if wans else None
            links.append({"a": router.id, "b": "internet", "label": "WAN", "port": wan["device"] if wan else None, "found_by": "opnsense",
                          **_port_info(wan)})  # fmt: skip

    power = [{"ups": u.name, "title": u.title, "powers": list(u.powers)} for u in cfg.ups]
    return {"nodes": list(nodes.values()), "links": links, "power": power}
