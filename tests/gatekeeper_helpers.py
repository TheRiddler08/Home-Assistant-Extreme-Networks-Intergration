"""Shared pieces for the gatekeeper tests: settings and a running gatekeeper."""

from __future__ import annotations

import socket
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "gatekeeper") not in sys.path:
    sys.path.insert(0, str(ROOT / "gatekeeper"))

from aerohive_gatekeeper.config import parse
from aerohive_gatekeeper.api import api_app
from aerohive_gatekeeper.approvals import Approvals
from aerohive_gatekeeper.audit import AuditLog
from aerohive_gatekeeper.engine import Gatekeeper


def make_config(
    tmp: Path,
    devices: dict[str, dict[str, Any]],
    allowed: list[str] | None = None,
    secrets: dict[str, Any] | None = None,
    alerts: dict[str, Any] | None = None,
    server: dict[str, Any] | None = None,
):
    devices = {dev_id: {"dialect": "hiveos", **table} for dev_id, table in devices.items()}
    raw: dict[str, Any] = {
        "server": {
            "listen": "127.0.0.1", "port": 1, "allowed_clients": allowed or ["127.0.0.1"], "audit_log": str(tmp / "audit.jsonl"),
            "pending_dir": str(tmp / "pending"), "approvals_dir": str(tmp / "approvals"), **(server or {}),
        },
        "devices": devices,
    }  # fmt: skip
    if alerts is not None:
        raw["alerts"] = alerts
    if secrets is None:
        secrets = {"devices": {dev_id: {"password": f"pw-{dev_id}-secret"} for dev_id in devices}}
    return parse(raw, secrets, tmp)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def start_gatekeeper(tmp: Path, config: Any, factory: Callable[[Any], Any], approval_timeout: float = 2.0):
    """Run the gatekeeper on 127.0.0.1 over plain HTTP; returns (runner, url, gatekeeper)."""
    from aiohttp import web

    gk = Gatekeeper(config, factory, AuditLog(config.server.audit_log))
    srv = config.server
    gk.approvals = Approvals(srv.pending_dir, srv.approvals_dir, approval_timeout, srv.max_waiting_approvals, poll=0.05)
    (tmp / "approvals").mkdir(exist_ok=True)
    runner = web.AppRunner(api_app(gk))
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner, f"http://127.0.0.1:{port}", gk
