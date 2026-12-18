"""aerohive-gatekeeper: serve | token | fingerprint | trust | check | explain."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import os
import secrets
import ssl
import sys
from pathlib import Path

from . import __version__, policy
from .config import CONFIG_DIR, ConfigError, load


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


def cmd_serve(args: argparse.Namespace) -> None:
    from aiohttp import web

    from .server import Gatekeeper, ssh_client_factory, tls_context

    cfg = _load(args)
    try:
        token_hash = cfg.server.token_file.read_text(encoding="utf-8").strip()
    except OSError as err:
        sys.exit(f"No token yet ({err}). Run: aerohive-gatekeeper token")
    if not cfg.server.known_hosts.exists():
        sys.exit(f"{cfg.server.known_hosts} is missing. Run: aerohive-gatekeeper trust --all")
    gk = Gatekeeper(cfg, token_hash, ssh_client_factory(cfg.server.known_hosts))
    logging.getLogger(__name__).warning(
        "Gatekeeper %s listening on %s:%s for %s, %d device(s)",
        __version__, cfg.server.listen, cfg.server.port,
        ", ".join(str(n) for n in cfg.server.allowed_clients), len(cfg.devices),
    )  # fmt: skip
    web.run_app(gk.app(), host=cfg.server.listen, port=cfg.server.port, ssl_context=tls_context(cfg.server.cert_file, cfg.server.key_file), print=None, access_log=None)


def cmd_token(args: argparse.Namespace) -> None:
    cfg = _load(args)
    token = secrets.token_urlsafe(32)
    path = cfg.server.token_file
    tmp = path.with_suffix(".new")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(hashlib.sha256(token.encode()).hexdigest() + "\n")
    os.replace(tmp, path)
    print("New token for Home Assistant (shown once; the gatekeeper keeps only its hash).")
    print("Restart the gatekeeper for it to take effect: systemctl restart aerohive-gatekeeper")
    print()
    print(token)


def cmd_fingerprint(args: argparse.Namespace) -> None:
    cfg = _load(args)
    pem = cfg.server.cert_file.read_text(encoding="ascii")
    der = ssl.PEM_cert_to_DER_cert(pem)
    digest = hashlib.sha256(der).hexdigest().upper()
    print(":".join(digest[i : i + 2] for i in range(0, len(digest), 2)))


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
    print(f"Listening on {cfg.server.listen}:{cfg.server.port}; Home Assistant may connect from: "
          + ", ".join(str(n) for n in cfg.server.allowed_clients))  # fmt: skip
    for dev in cfg.devices.values():
        allow = ", ".join(sorted(dev.allow)) or "nothing (read only)"
        if dev.read_only:
            allow = "nothing (read_only = true)"
        print(f"- {dev.id}: {dev.name} at {dev.host}:{dev.port}; changes allowed: {allow}; "
              f"at most {dev.max_changes_per_hour or 'unlimited'} per hour")  # fmt: skip
    print("Settings are fine.")


def cmd_explain(args: argparse.Namespace) -> None:
    cfg = _load(args)
    dev = cfg.devices.get(args.device)
    if dev is None:
        sys.exit(f"No device '{args.device}' in the settings")
    dialect = args.dialect or dev.dialect or policy.DIALECT_HIVEOS
    verdict = policy.check(dialect, args.command, dev.allow, read_only=dev.read_only)
    if not verdict.allowed and args.command.strip() in ("reboot", "reload"):
        verdict = policy.check_reboot(dialect, args.command, dev.allow, read_only=dev.read_only)
    word = "ALLOWED" if verdict.allowed else "REFUSED"
    print(f"{word} ({verdict.kind}{', ' + verdict.category if verdict.category else ''}) {verdict.reason}".rstrip())


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="aerohive-gatekeeper", description=__doc__)
    parser.add_argument("--config", default=str(CONFIG_DIR / "config.toml"))
    parser.add_argument("--secrets", default=None)
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the service").set_defaults(func=cmd_serve)
    sub.add_parser("token", help="make a new token for Home Assistant").set_defaults(func=cmd_token)
    sub.add_parser("fingerprint", help="show the TLS certificate's SHA-256 fingerprint").set_defaults(func=cmd_fingerprint)
    p = sub.add_parser("trust", help="record a device's SSH host key")
    p.add_argument("device", nargs="?")
    p.add_argument("--all", action="store_true")
    p.add_argument("--yes", action="store_true", help="don't ask before trusting each key")
    p.set_defaults(func=cmd_trust)
    sub.add_parser("check", help="check the settings").set_defaults(func=cmd_check)
    p = sub.add_parser("explain", help="show whether a command would be passed on")
    p.add_argument("device")
    p.add_argument("command")
    p.add_argument("--dialect", choices=["hiveos", "exos", "switch"])
    p.set_defaults(func=cmd_explain)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
