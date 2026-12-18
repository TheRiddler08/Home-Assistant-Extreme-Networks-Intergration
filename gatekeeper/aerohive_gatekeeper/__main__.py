"""aerohive-gatekeeper: serve | check | explain | trust | pending | approve | deny | web-user | opnsense-apply."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import ipaddress
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, policy
from .config import CONFIG_DIR, ConfigError, load

APPROVAL_ID_RE = re.compile(r"^[0-9a-f]{6}$")
WEB_USERS_FILE = Path("/etc/caddy/aerohive-gatekeeper-users")
CADDYFILE = Path("/etc/caddy/Caddyfile")
WEB_USER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
MIN_WEB_PASSWORD = 12


def _secrets_path(arg: str | None) -> Path:
    if arg:
        return Path(arg)
    creds = os.environ.get("CREDENTIALS_DIRECTORY")  # systemd LoadCredential=
    if creds and (Path(creds) / "secrets.toml").exists():
        return Path(creds) / "secrets.toml"
    return CONFIG_DIR / "secrets.toml"


def _load(args: argparse.Namespace):
    try:
        return load(Path(args.config), _secrets_path(args.secrets))
    except ConfigError as err:
        sys.exit(f"Settings problem: {err}")


def _need_root(what: str) -> None:
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        sys.exit(f"{what} needs root: run it with sudo")


def _ask_yes(prompt: str, assume_yes: bool) -> bool:
    return assume_yes or input(f"{prompt} Type yes to go ahead: ").strip().lower() == "yes"


# ---------------------------------------------------------------------- service


def cmd_serve(args: argparse.Namespace) -> None:
    from aiohttp import web

    from .server import Gatekeeper, ssh_client_factory

    cfg = _load(args)
    if not cfg.server.known_hosts.exists():
        sys.exit(f"{cfg.server.known_hosts} is missing. Run: aerohive-gatekeeper trust --all")
    with contextlib.suppress(ValueError):
        if not ipaddress.ip_address(cfg.server.web_listen).is_loopback:
            sys.exit("[server] web_listen must be 127.0.0.1: the diagnostics page is only reached through Caddy, which asks for the password")
    gk = Gatekeeper(cfg, ssh_client_factory(cfg.server.known_hosts))

    async def run() -> None:
        api = web.AppRunner(gk.app(), access_log=None)
        diag = web.AppRunner(gk.diagnostics_app(), access_log=None)
        await api.setup()
        await diag.setup()
        await web.TCPSite(api, cfg.server.listen, cfg.server.port).start()
        await web.TCPSite(diag, cfg.server.web_listen, cfg.server.web_port).start()
        logging.getLogger(__name__).warning(
            "Gatekeeper %s listening on %s:%s for %s, %d device(s); diagnostics on %s:%s",
            __version__, cfg.server.listen, cfg.server.port, ", ".join(str(n) for n in cfg.server.allowed_clients),
            len(cfg.devices), cfg.server.web_listen, cfg.server.web_port,
        )  # fmt: skip
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        await stop.wait()
        await api.cleanup()
        await diag.cleanup()

    asyncio.run(run())


async def _fetch_host_key(host: str, port: int):
    import asyncssh

    from .core import client

    # The same algorithms the device sessions offer, so the key recorded is the key they'll check.
    options = asyncssh.SSHClientConnectionOptions(
        kex_algs=client.KEX_ALGS, server_host_key_algs=client.HOST_KEY_ALGS,
        encryption_algs=client.ENCRYPTION_ALGS, mac_algs=client.MAC_ALGS, known_hosts=None, config=None,
    )  # fmt: skip
    return await asyncssh.get_server_host_key(host, port, options=options)


def cmd_trust(args: argparse.Namespace) -> None:
    cfg = _load(args)
    ids = list(cfg.devices) if args.all else [args.device]
    if not ids or ids == [None]:
        sys.exit("Name a device, or use --all")
    path = cfg.server.known_hosts
    existing = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    lines = list(existing)
    for dev_id in ids:
        dev = cfg.devices.get(dev_id)
        if dev is None:
            sys.exit(f"No device '{dev_id}' in the settings")
        entry = dev.host if dev.port == 22 else f"[{dev.host}]:{dev.port}"
        lines = [line for line in lines if line.split(" ", 1)[0] != entry]
        key = asyncio.run(_fetch_host_key(dev.host, dev.port))
        if key is None:
            sys.exit(f"{dev.name}: no host key received")
        print(f"{dev.name} ({entry}): {key.get_fingerprint('sha256')}")
        if not args.yes and input("  Is this the device's own key? Type yes to trust it: ").strip().lower() != "yes":
            print("  Not trusted.")
            continue
        lines.append(f"{entry} {key.export_public_key('openssh').decode().strip()}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + ("\n" if lines else ""))


def cmd_check(args: argparse.Namespace) -> None:
    cfg = _load(args)
    srv = cfg.server
    print(f"Listening on {srv.listen}:{srv.port}; Home Assistant may connect from: {', '.join(str(n) for n in srv.allowed_clients)}")
    print(f"At most {srv.max_requests_per_minute} requests a minute and {srv.max_in_flight} at once; "
          f"approvals wait {srv.approval_timeout} seconds, at most {srv.max_waiting_approvals} at a time")  # fmt: skip
    for dev in cfg.devices.values():
        allow = "nothing (read_only = true)" if dev.read_only else (", ".join(sorted(dev.allow)) or "nothing (read only)")
        approve = ", ".join(sorted(dev.approve)) or "nothing"
        print(f"- {dev.id}: {dev.name} at {dev.host}:{dev.port} ({dev.dialect}); changes allowed: {allow}; "
              f"waiting for your approval: {approve}; at most {dev.max_changes_per_minute or 'unlimited'} a minute "
              f"and {dev.max_changes_per_hour or 'unlimited'} an hour")  # fmt: skip
    alerts = cfg.alerts
    print(f"Alerts: {alerts.url} ({alerts.format}) for {', '.join(sorted(alerts.events))}" if alerts.url else "Alerts: none set ([alerts] url)")
    print("Settings are fine.")


def cmd_explain(args: argparse.Namespace) -> None:
    cfg = _load(args)
    dev = cfg.devices.get(args.device)
    if dev is None:
        sys.exit(f"No device '{args.device}' in the settings")
    verdict = policy.check(dev.dialect, args.command, dev.allow, read_only=dev.read_only)
    if not verdict.allowed and args.command.strip() in ("reboot", "reload"):
        verdict = policy.check_reboot(dev.dialect, args.command, dev.allow, read_only=dev.read_only)
    word = "ALLOWED" if verdict.allowed else "REFUSED"
    if verdict.allowed and verdict.category in dev.approve:
        word = "ALLOWED AFTER YOUR APPROVAL"
    print(f"{word} ({verdict.kind}{', ' + verdict.category if verdict.category else ''}) {verdict.reason}".rstrip())


# ---------------------------------------------------------------------- approvals


def _pending(cfg) -> list[dict]:
    out = []
    for path in sorted(cfg.server.pending_dir.glob("*.json")):
        with contextlib.suppress(OSError, ValueError):
            entry = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(entry, dict) and entry.get("expires", 0) > time.time():
                out.append(entry)
    return out


def _show(entry: dict) -> None:
    left = int(entry.get("expires", 0) - time.time())
    print(f"[{entry.get('id')}] {entry.get('device_name')}: {', '.join(entry.get('kinds', []))} ({left} seconds left), from {entry.get('client')}")
    for cmd in entry.get("commands", []):
        print(f"    {cmd}")


def cmd_pending(args: argparse.Namespace) -> None:
    cfg = _load(args)
    entries = _pending(cfg)
    if not entries:
        print("Nothing is waiting for approval.")
    for entry in entries:
        _show(entry)


def _decide(args: argparse.Namespace, decision: str) -> None:
    _need_root(f"aerohive-gatekeeper {decision}")
    cfg = _load(args)
    if not APPROVAL_ID_RE.match(args.id or ""):
        sys.exit("An approval id is 6 letters and digits, as shown by: aerohive-gatekeeper pending")
    entry = next((e for e in _pending(cfg) if e.get("id") == args.id), None)
    if entry is None:
        sys.exit(f"Nothing with id {args.id} is waiting (it may have timed out)")
    _show(entry)
    if decision == "approve" and not _ask_yes("Pass these commands on to the device?", args.yes):
        print("Not approved.")
        return
    directory = cfg.server.approvals_dir
    for old in directory.glob("*.*"):  # tidy up answers older than a day
        with contextlib.suppress(OSError):
            if time.time() - old.stat().st_mtime > 86400:
                old.unlink()
    fd = os.open(directory / f"{args.id}.{decision}", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    os.close(fd)
    print("Approved: the gatekeeper passes it on now." if decision == "approve" else "Declined: Home Assistant is told no.")


def cmd_approve(args: argparse.Namespace) -> None:
    _decide(args, "approve")


def cmd_deny(args: argparse.Namespace) -> None:
    _decide(args, "deny")


# ---------------------------------------------------------------------- diagnostics page login


def _read_users() -> list[tuple[str, str]]:
    if not WEB_USERS_FILE.exists():
        return []
    out = []
    for line in WEB_USERS_FILE.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 2:
            out.append((parts[0], parts[1]))
    return out


def cmd_web_user(args: argparse.Namespace) -> None:
    """Set (or remove) a user name and password for the diagnostics page; Caddy checks them."""
    _need_root("aerohive-gatekeeper web-user")
    if not WEB_USER_RE.match(args.name):
        sys.exit("A user name is up to 32 letters, digits, dots, dashes and underscores")
    users = [u for u in _read_users() if u[0] != args.name]
    if args.remove:
        print(f"Removed {args.name}.")
    else:
        import bcrypt

        password = getpass.getpass(f"New password for {args.name} (at least {MIN_WEB_PASSWORD} characters): ")
        if len(password) < MIN_WEB_PASSWORD:
            sys.exit(f"Too short: use at least {MIN_WEB_PASSWORD} characters")
        if getpass.getpass("Same password again: ") != password:
            sys.exit("The two passwords differ; nothing changed")
        hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=12, prefix=b"2a")).decode()
        users.append((args.name, hashed))
        print(f"Set the password for {args.name}.")
    tmp = WEB_USERS_FILE.with_suffix(".new")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("".join(f"{name} {hashed}\n" for name, hashed in users))
    with contextlib.suppress(KeyError, OSError):
        import grp

        os.chown(tmp, 0, grp.getgrnam("caddy").gr_gid)
    os.replace(tmp, WEB_USERS_FILE)
    if not users:
        print("No users are left, so nobody can open the diagnostics page.")
    check = subprocess.run(["caddy", "validate", "--config", str(CADDYFILE), "--adapter", "caddyfile"], capture_output=True, text=True, check=False)
    if check.returncode != 0:
        sys.exit(f"Caddy doesn't accept its settings now:\n{check.stderr.strip()[-800:]}")
    subprocess.run(["systemctl", "reload", "caddy"], check=False)


# ---------------------------------------------------------------------- OPNsense, run by hand


def cmd_opnsense_apply(args: argparse.Namespace) -> None:
    """Apply Home Assistant's network setup to OPNsense yourself, with an API key you type now.

    Nothing here runs on its own: the gatekeeper service has no OPNsense access at all. You run
    this over SSH, read every step, type yes, and give a key that you delete afterwards.
    """
    from .core import opnsense, opnsense_setup

    try:
        plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        sys.exit(f"Can't read {args.plan}: {err}")
    if not isinstance(plan, dict) or plan.get("format") != "aerohive-router-steps/1" or not isinstance(plan.get("networks"), list):
        sys.exit("That isn't a file saved from Home Assistant's 'Router steps' action")
    if not isinstance(plan.get("devices"), dict):
        plan["devices"] = {}
    portal = plan.get("portal")
    try:
        portal_target = (str(portal[0]), str(ipaddress.ip_address(portal[1]))) if isinstance(portal, list) and len(portal) == 2 else None
    except ValueError:
        sys.exit("The file's onboarding address isn't an IP address")
    host, _, port = args.router.removeprefix("https://").rstrip("/").partition(":")
    if not re.match(r"^[A-Za-z0-9.-]+$", host) or (port and not port.isdigit()):
        sys.exit("Give the router as https://ADDRESS or https://ADDRESS:PORT")
    try:
        steps = opnsense_setup.describe(plan)
    except (KeyError, TypeError, ValueError) as err:
        sys.exit(f"The file's networks are incomplete ({err})")
    print(f"These are the changes for the router at {host}:\n")
    for line in steps:
        print(f"  {line}")
    if portal_target:
        print(f"  NAT: web requests from the {portal_target[0]} network are sent to Home Assistant at {portal_target[1]} (the onboarding page)")
    print("\nNothing else is changed: no port forwards from the internet, no admin, user or SSH settings.")
    if not _ask_yes("\nApply these changes to OPNsense now?", False):
        sys.exit("Nothing changed.")
    key = getpass.getpass("OPNsense API key (not shown, not saved): ").strip()
    secret = getpass.getpass("OPNsense API secret (not shown, not saved): ").strip()
    if not key or not secret:
        sys.exit("No key given; nothing changed.")

    async def apply() -> None:
        import aiohttp

        async with aiohttp.ClientSession() as session:
            client = opnsense.OPNsenseClient(session, host, int(port or 443), key, secret, verify_ssl=not args.no_verify_tls)
            result = await opnsense_setup.async_apply(client, plan, plan["devices"].get("router_trunks"), portal_target=portal_target)
            for line in result.done:
                print(f"done: {line}")
            for line in result.warnings:
                print(f"warning: {line}")

    try:
        asyncio.run(apply())
    except opnsense_setup.SetupError as err:
        sys.exit(f"Stopped: {err}. What this run added was removed again.")
    print("\nFinished. Delete the API key now: System > Access > Users > your user > API keys.")


# ---------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="aerohive-gatekeeper", description=__doc__)
    parser.add_argument("--config", default=str(CONFIG_DIR / "config.toml"))
    parser.add_argument("--secrets", default=None)
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the service").set_defaults(func=cmd_serve)
    p = sub.add_parser("trust", help="record a device's SSH host key")
    p.add_argument("device", nargs="?")
    p.add_argument("--all", action="store_true")
    p.add_argument("--yes", action="store_true", help="don't ask before trusting each key")
    p.set_defaults(func=cmd_trust)
    sub.add_parser("check", help="check the settings").set_defaults(func=cmd_check)
    p = sub.add_parser("explain", help="show whether a command would be passed on")
    p.add_argument("device")
    p.add_argument("command")
    p.set_defaults(func=cmd_explain)
    sub.add_parser("pending", help="list changes waiting for your approval").set_defaults(func=cmd_pending)
    for name, func, text in (("approve", cmd_approve, "let a waiting change through"), ("deny", cmd_deny, "refuse a waiting change")):
        p = sub.add_parser(name, help=text)
        p.add_argument("id")
        p.add_argument("--yes", action="store_true", help="don't ask again")
        p.set_defaults(func=func)
    p = sub.add_parser("web-user", help="set or remove a login for the diagnostics page")
    p.add_argument("name")
    p.add_argument("--remove", action="store_true")
    p.set_defaults(func=cmd_web_user)
    p = sub.add_parser("opnsense-apply", help="apply Home Assistant's network setup to OPNsense yourself")
    p.add_argument("plan", help="the file saved from Home Assistant's Router steps action")
    p.add_argument("--router", required=True, help="https://ADDRESS[:PORT] of OPNsense")
    p.add_argument("--no-verify-tls", action="store_true", help="OPNsense uses its own self-signed certificate")
    p.set_defaults(func=cmd_opnsense_apply)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (EOFError, KeyboardInterrupt):
        sys.exit("\nStopped; nothing was changed.")


if __name__ == "__main__":
    main()
