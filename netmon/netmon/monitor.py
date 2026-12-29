"""Collects everything the dashboard shows, each source on its own schedule, in background threads."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import __version__, nut, probes, topology
from .config import Config
from .history import History
from .sources import GatekeeperReader, OpnsenseReader, ProxmoxReader, SourceError

_LOGGER = logging.getLogger(__name__)
LOSS_WINDOW = 20


class Monitor:
    def __init__(
        self,
        cfg: Config,
        *,
        nut_factory: Callable[[str, int], Any] = nut.NutClient,
        gatekeeper: GatekeeperReader | None = None,
        opnsense: OpnsenseReader | None = None,
        prober: Callable[[str, tuple[int, ...], float], probes.PingResult] = probes.probe,
        net_dev: Callable[[], dict[str, probes.Counters]] = probes.read_proc_net_dev,
        history: History | None = None,
        proxmox: dict[str, Any] | None = None,
    ) -> None:
        self.cfg = cfg
        self._nut_factory = nut_factory
        self.gatekeeper = gatekeeper if gatekeeper is not None else (
            GatekeeperReader(cfg.gatekeeper.url, cfg.gatekeeper.timeout) if cfg.gatekeeper else None
        )  # fmt: skip
        o = cfg.opnsense
        self.opnsense = opnsense if opnsense is not None else (OpnsenseReader(o.url, o.key, o.secret, o.verify_tls) if o else None)
        self.proxmox = proxmox if proxmox is not None else {
            x.host: ProxmoxReader(x.url, x.node, x.token_id, x.secret, x.verify_tls) for x in cfg.proxmox
        }
        self._prober = prober
        self._net_dev = net_dev
        self._local_rates = probes.RateMeter()
        self.history = history or History(cfg.web.sample_seconds, cfg.web.history_hours, cfg.web.state_dir / "history.json")
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._ping_log: dict[str, deque[bool]] = {}
        self.state: dict[str, Any] = {
            "ups": {}, "ping": {}, "devices": {}, "gatekeeper_error": None, "opnsense": None, "local": [], "proxmox": {}, "started": time.time(),
        }  # fmt: skip

    # ------------------------------------------------------------------ one read of each source

    def poll_ups(self) -> None:
        for u in self.cfg.ups:
            try:
                values = self._nut_factory(u.host, u.port).list_vars(u.name)
                state = nut.summarize(u.name, values, u.rated_watts, u.plan_watts)
            except nut.NutError as err:
                state = nut.UpsState(name=u.name, reachable=False, error=str(err), rated_watts=u.rated_watts, plan_watts=u.plan_watts)
            data = state.as_dict() | {"title": u.title, "powers": list(u.powers), "read_at": time.time()}
            with self._lock:
                self.state["ups"][u.name] = data

    def poll_ping(self) -> None:
        targets = [h for h in self.cfg.hosts if h.address]
        if not targets:
            return
        timeout = self.cfg.ping.timeout_seconds
        with ThreadPoolExecutor(max_workers=min(16, len(targets))) as pool:
            results = list(pool.map(lambda h: (h, self._prober(h.address, h.tcp_ports, timeout)), targets))
        with self._lock:
            for host, r in results:
                log = self._ping_log.setdefault(host.id, deque(maxlen=LOSS_WINDOW))
                log.append(r.up)
                loss = round(100 * log.count(False) / len(log), 1)
                self.state["ping"][host.id] = {"up": r.up, "ms": r.ms, "method": r.method, "error": r.error, "loss": loss, "at": time.time()}

    def poll_gatekeeper(self) -> None:
        if self.gatekeeper is None:
            return
        wanted = {h.gatekeeper for h in self.cfg.hosts if h.gatekeeper}
        try:
            listed = self.gatekeeper.devices()
            error = None
        except SourceError as err:
            listed, error = [], str(err)
        readings = {}
        for device in listed:
            if wanted and device.get("id") not in wanted:
                continue
            readings[str(device.get("id"))] = self.gatekeeper.read(device).as_dict()
        with self._lock:
            self.state["gatekeeper_error"] = error
            if readings or error is None:
                self.state["devices"] = readings

    def poll_opnsense(self) -> None:
        if self.opnsense is None:
            return
        reading = self.opnsense.read()
        with self._lock:
            self.state["opnsense"] = reading

    def poll_proxmox(self) -> None:
        for host_id, reader in self.proxmox.items():
            reading = reader.read()
            with self._lock:
                self.state["proxmox"][host_id] = reading

    def poll_local(self) -> None:
        now = time.monotonic()
        rows = []
        for name, c in sorted(self._net_dev().items()):
            if self.cfg.local_interfaces and name not in self.cfg.local_interfaces:
                continue
            if not self.cfg.local_interfaces and name.startswith(("docker", "veth", "br-", "virbr", "tap", "fwbr", "fwpr", "fwln")):
                continue
            rx, tx = self._local_rates.update(name, c.rx_bytes, c.tx_bytes, now)
            rows.append({"name": name, "rx_bps": rx, "tx_bps": tx, "speed_mbps": probes.link_speed(name), "up": True})
        with self._lock:
            self.state["local"] = rows

    # ------------------------------------------------------------------ what the page gets

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            state = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v) for k, v in self.state.items()}
        graph = topology.build(self.cfg, state)
        hosts_up = sum(1 for n in graph["nodes"] if n.get("found_by") == "settings" and n.get("up"))
        hosts_known = sum(1 for n in graph["nodes"] if n.get("found_by") == "settings" and n.get("up") is not None)
        wan = [i for i in (state.get("opnsense") or {}).get("interfaces", []) if i.get("wan")]
        return {
            "version": __version__,
            "now": time.time(),
            "ups": [state["ups"].get(u.name) for u in self.cfg.ups if u.name in state["ups"]],
            "graph": graph,
            "summary": {
                "hosts_up": hosts_up, "hosts_known": hosts_known,
                "wan_rx_bps": sum(i.get("rx_bps") or 0 for i in wan) if wan else None,
                "wan_tx_bps": sum(i.get("tx_bps") or 0 for i in wan) if wan else None,
            },
            "devices": list(state["devices"].values()),
            "gatekeeper": {"configured": self.cfg.gatekeeper is not None, "error": state.get("gatekeeper_error")},
            "opnsense": state.get("opnsense"),
            "local": state.get("local"),
            "proxmox": state.get("proxmox"),
            "sample_seconds": self.cfg.web.sample_seconds,
            "history_hours": self.cfg.web.history_hours,
        }  # fmt: skip

    def sample(self) -> None:
        """One history point for every number that has a chart."""
        snap = self.snapshot()
        values: dict[str, float | None] = {}
        for u in snap["ups"]:
            values[f"ups:{u['name']}:watts"] = u.get("load_watts")
            values[f"ups:{u['name']}:charge"] = u.get("charge")
        for n in snap["graph"]["nodes"]:
            if n.get("found_by") in ("settings", "opnsense") and n.get("up") is not None:
                values[f"ping:{n['id']}"] = n.get("ms") if n.get("up") else None
        for link in snap["graph"]["links"]:
            if link.get("rx_bps") is not None or link.get("tx_bps") is not None:
                key = f"link:{link['a']}~{link['b']}"
                values[f"{key}:rx"], values[f"{key}:tx"] = link.get("rx_bps"), link.get("tx_bps")
        if snap["summary"]["wan_rx_bps"] is not None:
            values["wan:rx"], values["wan:tx"] = snap["summary"]["wan_rx_bps"], snap["summary"]["wan_tx_bps"]
        for host_id, p in (snap.get("proxmox") or {}).items():
            if p.get("ok"):
                values[f"pve:{host_id}:cpu"] = p.get("cpu_percent")
        for i in snap.get("local") or []:
            if i.get("rx_bps") is not None:
                values[f"local:{i['name']}:rx"], values[f"local:{i['name']}:tx"] = i["rx_bps"], i["tx_bps"]
        self.history.add(values)

    # ------------------------------------------------------------------ the schedule

    def _loop(self, name: str, every: float, job: Callable[[], None]) -> None:
        while not self._stop.is_set():
            try:
                job()
            except Exception:  # keep the page alive whatever one source does
                _LOGGER.exception("%s failed", name)
            self._stop.wait(every)

    def start(self) -> None:
        self.history.load()
        cfg = self.cfg
        jobs: list[tuple[str, float, Callable[[], None]]] = [
            ("ups", min((u.poll_seconds for u in cfg.ups), default=10), self.poll_ups),
            ("ping", cfg.ping.interval_seconds, self.poll_ping),
            ("local", 10, self.poll_local),
        ]
        if self.gatekeeper is not None and cfg.gatekeeper:
            jobs.append(("gatekeeper", cfg.gatekeeper.poll_seconds, self.poll_gatekeeper))
        if self.opnsense is not None and cfg.opnsense:
            jobs.append(("opnsense", cfg.opnsense.poll_seconds, self.poll_opnsense))
        if self.proxmox:
            jobs.append(("proxmox", min((x.poll_seconds for x in cfg.proxmox), default=30), self.poll_proxmox))
        jobs.append(("history", cfg.web.sample_seconds, self.sample))
        jobs.append(("save", 300, self._save))
        for name, every, job in jobs:
            t = threading.Thread(target=self._loop, args=(name, every, job), name=f"netmon-{name}", daemon=True)
            t.start()
            self._threads.append(t)

    def _save(self) -> None:
        try:
            self.history.save()
        except OSError as err:
            _LOGGER.warning("can't save the history: %s", err)

    def stop(self) -> None:
        self._stop.set()
        self._save()
