"""netmon's command line: serve | check | web-user | demo."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import logging
import os
import re
import signal
import subprocess
import sys
import threading
from pathlib import Path

from . import __version__
from .config import CONFIG_DIR, ConfigError, load

WEB_USERS_FILE = Path("/etc/caddy/netmon-users")
CADDYFILE = Path("/etc/caddy/Caddyfile")
CADDY_SITE = Path("/etc/caddy/netmon.caddy")  # imported by the Caddyfile (which may also hold the gatekeeper's page)
SITE_TEMPLATE = CONFIG_DIR / "caddy-site"  # written by the installer: the dashboard's site block
NO_SITE = "# netmon: no login yet, so no page. sudo netmon web-user NAME\n"


def write_caddy_site(has_users: bool, template: Path | None = None, target: Path | None = None) -> None:
    """The dashboard's Caddy site exists only while it has a login: Caddy refuses a login list
    with nobody in it, and on the gatekeeper's machine that would take the gatekeeper's page down too."""
    template, target = template or SITE_TEMPLATE, target or CADDY_SITE
    text = template.read_text(encoding="utf-8") if has_users and template.exists() else NO_SITE
    tmp = target.with_suffix(".new")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, target)
WEB_USER_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
MIN_WEB_PASSWORD = 10


def _run_server(monitor, host: str, port: int) -> None:
    from .server import serve

    httpd = serve(monitor, host, port)
    stop = threading.Event()

    def on_signal(*_: object) -> None:
        stop.set()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    monitor.start()
    print(f"netmon {__version__}: http://{host}:{port}", flush=True)
    try:
        httpd.serve_forever()
    finally:
        monitor.stop()
        httpd.server_close()


def cmd_serve(args: argparse.Namespace) -> None:
    from .monitor import Monitor

    try:
        cfg = load(Path(args.config_dir))
    except ConfigError as err:
        sys.exit(f"Settings: {err}")
    with contextlib.suppress(OSError):
        cfg.web.state_dir.mkdir(parents=True, exist_ok=True)
    _run_server(Monitor(cfg), cfg.web.listen, cfg.web.port)


def cmd_demo(args: argparse.Namespace) -> None:
    from .demo import build_monitor

    _run_server(build_monitor(), args.listen, args.port)


def cmd_check(args: argparse.Namespace) -> None:
    """Check the settings, then try each source once and say what answered."""
    from .monitor import Monitor

    try:
        cfg = load(Path(args.config_dir))
    except ConfigError as err:
        sys.exit(f"Settings: {err}")
    print(f"Settings are fine: {len(cfg.ups)} UPS, {len(cfg.hosts)} hosts, {len(cfg.links)} links.")
    mon = Monitor(cfg)
    mon.poll_ups()
    for u in mon.state["ups"].values():
        if u["reachable"]:
            watts = f", {u['load_watts']:.0f} W" if u.get("load_watts") is not None else ""
            print(f"UPS {u['name']}: {' '.join(u['status_text']) or 'no status'}, battery {u.get('charge')}%{watts}")
        else:
            print(f"UPS {u['name']}: not readable: {u['error']}")
    mon.poll_ping()
    for host_id, p in mon.state["ping"].items():
        print(f"Host {host_id}: {'answers' if p['up'] else 'no answer'}" + (f" in {p['ms']} ms ({p['method']})" if p["ms"] is not None else ""))
    if cfg.gatekeeper:
        mon.poll_gatekeeper()
        if err := mon.state["gatekeeper_error"]:
            print(f"Gatekeeper: {err}")
        for d in mon.state["devices"].values():
            print(f"Gatekeeper device {d['id']}: " + ("read" if d["ok"] else f"not read: {d['error']}") + f", {len(d['ports'])} ports")
    if cfg.proxmox:
        mon.poll_proxmox()
        for host_id, p in mon.state["proxmox"].items():
            print(f"Proxmox {host_id}: " + (f"{len(p['guests'])} VMs and containers, CPU {p.get('cpu_percent')}%" if p["ok"] else f"not read: {p['error']}"))
    if cfg.opnsense:
        mon.poll_opnsense()
        o = mon.state["opnsense"] or {}
        print("OPNsense: " + (f"{len(o.get('interfaces', []))} interfaces" if o.get("ok") else "not read") + (f" ({o['error']})" if o.get("error") else ""))


def cmd_web_user(args: argparse.Namespace) -> None:
    """Set (or remove) a dashboard login; Caddy checks it."""
    if os.geteuid() != 0:
        sys.exit("Run it with sudo: sudo netmon web-user NAME")
    if not WEB_USER_RE.match(args.name):
        sys.exit("A user name is up to 32 letters, digits, dots, dashes and underscores")
    users = []
    if WEB_USERS_FILE.exists():
        users = [tuple(line.split()) for line in WEB_USERS_FILE.read_text(encoding="utf-8").splitlines() if len(line.split()) == 2]
    users = [u for u in users if u[0] != args.name]
    if args.remove:
        print(f"Removed {args.name}.")
    else:
        import bcrypt

        password = getpass.getpass(f"New password for {args.name} (at least {MIN_WEB_PASSWORD} characters): ")
        if len(password) < MIN_WEB_PASSWORD:
            sys.exit(f"Too short: use at least {MIN_WEB_PASSWORD} characters")
        if getpass.getpass("Same password again: ") != password:
            sys.exit("The two passwords differ; nothing changed")
        users.append((args.name, bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=12, prefix=b"2a")).decode()))
        print(f"Set the password for {args.name}.")
    tmp = WEB_USERS_FILE.with_suffix(".new")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("".join(f"{n} {h}\n" for n, h in users))
    with contextlib.suppress(KeyError, OSError):
        import grp

        os.chown(tmp, 0, grp.getgrnam("caddy").gr_gid)
    os.replace(tmp, WEB_USERS_FILE)
    write_caddy_site(bool(users))
    if not users:
        print("No users are left, so the dashboard page is off.")
    check = subprocess.run(["caddy", "validate", "--config", str(CADDYFILE), "--adapter", "caddyfile"], capture_output=True, text=True, check=False)
    if check.returncode != 0:
        hint = "\nIf this machine is also the gatekeeper, its page needs a login too: sudo aerohive-gatekeeper web-user NAME"
        sys.exit(f"Caddy doesn't accept its settings now:\n{check.stderr.strip()[-800:]}{hint if Path('/etc/aerohive-gatekeeper').exists() else ''}")
    subprocess.run(["systemctl", "reload-or-restart", "caddy"], check=False)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="netmon", description="UPS and network monitoring dashboard")
    parser.add_argument("--config-dir", default=str(CONFIG_DIR))
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the dashboard (the systemd service does this)").set_defaults(func=cmd_serve)
    sub.add_parser("check", help="check the settings and try each source once").set_defaults(func=cmd_check)
    p = sub.add_parser("web-user", help="add a dashboard login or change its password")
    p.add_argument("name")
    p.add_argument("--remove", action="store_true")
    p.set_defaults(func=cmd_web_user)
    p = sub.add_parser("demo", help="show the page with made-up data (talks to nothing)")
    p.add_argument("--listen", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8090)
    p.set_defaults(func=cmd_demo)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args.func(args)


if __name__ == "__main__":
    main()
