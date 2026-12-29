"""The dashboard's web server: one page and two JSON routes, read only.

It listens on 127.0.0.1 only. Caddy, on the same machine, puts it on the network over HTTPS behind
a user name and password (``netmon web-user NAME``), exactly like the gatekeeper's diagnostics page.
"""

from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .monitor import Monitor

_LOGGER = logging.getLogger(__name__)
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/app.css": ("app.css", "text/css; charset=utf-8")}  # fmt: skip
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
RANGES = {"1h": 3600, "6h": 6 * 3600, "24h": 24 * 3600, "7d": 7 * 24 * 3600}


def make_handler(monitor: Monitor) -> type[BaseHTTPRequestHandler]:
    files = resources.files("netmon") / "static"

    class Handler(BaseHTTPRequestHandler):
        server_version = "netmon"
        sys_version = ""

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            _LOGGER.debug("%s " + format, self.client_address[0], *args)

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for k, v in HEADERS.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, data: Any, status: int = 200) -> None:
            self._send(status, json.dumps(data, separators=(",", ":"), allow_nan=False).encode(), "application/json")

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_GET(self) -> None:  # noqa: N802
            url = urlsplit(self.path)
            if url.path in STATIC:
                name, ctype = STATIC[url.path]
                self._send(200, (files / name).read_bytes(), ctype)
            elif url.path == "/api/state":
                self._json(monitor.snapshot())
            elif url.path == "/api/history":
                span = RANGES.get((parse_qs(url.query).get("range") or ["24h"])[0])
                if span is None:
                    self._json({"error": "range must be one of " + ", ".join(RANGES)}, 400)
                    return
                span = min(span, monitor.cfg.web.history_hours * 3600)
                self._json({"range_seconds": span, "series": monitor.history.query(span)})
            elif url.path == "/healthz":
                self._json({"ok": True})
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self) -> None:  # noqa: N802
            self._json({"error": "this page only reads"}, 405)

        do_PUT = do_DELETE = do_PATCH = do_POST

    return Handler


def serve(monitor: Monitor, host: str, port: int) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), make_handler(monitor))
    httpd.daemon_threads = True
    return httpd
