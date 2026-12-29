"""The two web services: Home Assistant's API and the owner's read-only diagnostics page.

The API answers only the addresses in ``allowed_clients`` (Home Assistant's), over plain HTTP on the
local network, and at most ``max_requests_per_minute`` requests a minute. Addresses in ``readers``
(such as the monitoring dashboard's machine) may only list devices and run reads (``show ...``), at
most ``reader_requests_per_minute`` a minute; everything else from them is refused. There is no route that
changes settings, rules, limits, approvals or logins: those are changed only by root on this machine.

Routes, all JSON:

* ``GET  /v1/health``, ``GET /v1/devices``
* ``POST /v1/devices/{id}/connect`` and ``/close``
* ``POST /v1/devices/{id}/dialect`` ``{"dialect"}``: refused unless it's the one in config.toml
* ``POST /v1/devices/{id}/run`` ``{"command", "hide"?, "timeout"?, "confirm"?, "check"?, "retry"?}``
* ``POST /v1/devices/{id}/sequence`` ``{"commands", "hide"?, "confirm"?}``: all or nothing
* ``POST /v1/devices/{id}/reboot`` ``{"command"?, "save"?}``

A refusal answers ``{"error": kind, "message", "command"?}`` with kind forbidden, limit, busy,
refused, command, connection, device_auth, not_found or bad_request.
"""

from __future__ import annotations

import ipaddress
import json
import time
from collections.abc import Callable
from typing import Any

from aiohttp import web

from .engine import Gatekeeper, Request
from .limits import Refused

MAX_BODY = 64 * 1024
# Set on a request from a read-only address (``readers``).
READS_ONLY: Any = web.RequestKey("reads_only", bool) if hasattr(web, "RequestKey") else "reads_only"

_PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def _client_ip(request: web.Request) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address(request.remote or "")
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


async def _body(request: web.Request) -> dict[str, Any]:
    if not request.can_read_body:
        return {}
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as err:
        raise Refused("bad_request", "the body must be JSON", status=400) from err
    if not isinstance(body, dict):
        raise Refused("bad_request", "the body must be a JSON object", status=400)
    return body


def _texts(value: Any, what: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise Refused("bad_request", f"{what} must be a list of texts", status=400)
    return value


def _request(dev_id: str, action: str, body: dict[str, Any], client: str, reads_only: bool = False) -> Request:
    """Turn a JSON body into a Request, checking every field's type."""
    if action == "run":
        command = body.get("command")
        if not isinstance(command, str):
            raise Refused("bad_request", "command must be a text", status=400)
        commands = [command]
    elif action == "sequence":
        commands = _texts(body.get("commands"), "commands")
    else:
        command = body.get("command", "reboot")
        if not isinstance(command, str):
            raise Refused("bad_request", "command must be a text", status=400)
        commands = [command]
    timeout = body.get("timeout")
    if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))):
        raise Refused("bad_request", "timeout must be a number", status=400)
    return Request(
        device=dev_id, action=action, commands=commands, hide=_texts(body.get("hide", []), "hide"), client=client,
        timeout=None if timeout is None else float(timeout), confirm=bool(body.get("confirm", action == "sequence")),
        check=bool(body.get("check", False)), retry=bool(body.get("retry", True)), save=bool(body.get("save", False)),
        reads_only=reads_only,
    )  # fmt: skip


def api_app(gk: Gatekeeper) -> web.Application:
    """Home Assistant's API."""
    allowed = gk.config.server.allowed_clients
    readers = gk.config.server.readers
    limit = gk.config.server.max_requests_per_minute
    reader_limit = gk.config.server.reader_requests_per_minute

    @web.middleware
    async def guard(request: web.Request, handler: Callable[[web.Request], Any]) -> web.StreamResponse:
        ip = _client_ip(request)
        if ip is not None and not any(ip in net for net in allowed) and any(ip in net for net in readers):
            return await reader(request, handler, ip)
        if ip is None or not any(ip in net for net in allowed):
            gk.blocked(str(ip), request.path)
            return web.json_response({"error": "forbidden", "message": "this address may not use the gatekeeper"}, status=403)
        now = time.monotonic()
        if not gk.requests.room(1, limit, now):
            gk.alerts.send("refused", f"more than {limit} requests in a minute; the extra ones are refused", repeat_key="rate")
            return web.json_response({"error": "limit", "message": f"more than {limit} requests in a minute (max_requests_per_minute)"}, status=429)
        gk.requests.add(1, now)
        try:
            return await handler(request)
        except Refused as err:
            body = {"error": err.kind, "message": str(err)}
            if err.command is not None:
                body["command"] = err.command
            return web.json_response(body, status=err.status)

    async def reader(request: web.Request, handler: Callable[[web.Request], Any], ip: Any) -> web.StreamResponse:
        """A read-only address: device list and reads only, with its own (smaller) request limit."""
        path = request.path
        is_read = (request.method == "GET" and path in ("/v1/health", "/v1/devices")) or (
            request.method == "POST" and path.startswith("/v1/devices/") and path.endswith("/run")
        )
        if not is_read:
            gk.blocked(str(ip), path, reader=True)
            return web.json_response({"error": "forbidden", "message": "this address may only read"}, status=403)
        now = time.monotonic()
        if not gk.reader_requests.room(1, reader_limit, now):
            return web.json_response(
                {"error": "limit", "message": f"more than {reader_limit} reads in a minute (reader_requests_per_minute)"}, status=429
            )
        gk.reader_requests.add(1, now)
        request[READS_ONLY] = True
        try:
            return await handler(request)
        except Refused as err:
            body = {"error": err.kind, "message": str(err)}
            if err.command is not None:
                body["command"] = err.command
            return web.json_response(body, status=err.status)

    async def health(request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def devices(request: web.Request) -> web.Response:
        return web.json_response({"devices": [d.cfg.public() | {"state": d.state()} for d in gk.devices.values()]})

    async def device_action(request: web.Request) -> web.Response:
        dev_id, action = request.match_info["device"], request.match_info["action"]
        body = await _body(request)
        if action == "connect":
            return web.json_response(await gk.connect(dev_id))
        if action == "close":
            return web.json_response(await gk.close(dev_id))
        if action == "dialect":
            return web.json_response(gk.confirm_dialect(dev_id, body.get("dialect")))
        gk.device(dev_id)  # an unknown device is "not found" before its body is looked at
        reads_only = bool(request.get(READS_ONLY))
        return web.json_response(await gk.execute(_request(dev_id, action, body, str(_client_ip(request)), reads_only)))

    async def shutdown(app: web.Application) -> None:
        await gk.close_all()

    app = web.Application(middlewares=[guard], client_max_size=MAX_BODY)
    app.router.add_get("/v1/health", health)
    app.router.add_get("/v1/devices", devices)
    app.router.add_post("/v1/devices/{device}/{action:connect|close|dialect|run|sequence|reboot}", device_action)
    app.on_shutdown.append(shutdown)
    return app


def diagnostics_app(gk: Gatekeeper) -> web.Application:
    """The owner's diagnostics page: read only, served on 127.0.0.1 for Caddy, which asks for the login."""
    from .diagnostics import render

    async def page(request: web.Request) -> web.Response:
        return web.Response(text=render(gk.status()), content_type="text/html", headers=_PAGE_HEADERS)

    async def status(request: web.Request) -> web.Response:
        return web.json_response(gk.status(), headers={"Cache-Control": "no-store"})

    app = web.Application(client_max_size=1024)
    app.router.add_get("/", page)
    app.router.add_get("/status.json", status)
    return app
