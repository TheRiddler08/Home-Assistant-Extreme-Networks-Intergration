"""Shared pieces for the gatekeeper tests: a TLS certificate and a running gatekeeper."""

from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import socket
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "gatekeeper") not in sys.path:
    sys.path.insert(0, str(ROOT / "gatekeeper"))

from aerohive_gatekeeper.config import parse
from aerohive_gatekeeper.server import AuditLog, Gatekeeper, tls_context

TOKEN = "test-token-0123456789"
TOKEN_HASH = hashlib.sha256(TOKEN.encode()).hexdigest()


def make_cert(directory: Path) -> tuple[Path, Path, str]:
    """A self-signed certificate for 127.0.0.1; returns (cert, key, 'AB:CD:..' fingerprint)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "aerohive-gatekeeper")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / "cert.pem", directory / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    digest = hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest().upper()
    return cert_path, key_path, ":".join(digest[i : i + 2] for i in range(0, 64, 2))


def make_config(tmp: Path, devices: dict[str, dict[str, Any]], allowed: list[str] | None = None, secrets: dict[str, Any] | None = None):
    raw = {
        "server": {"listen": "127.0.0.1", "port": 1, "allowed_clients": allowed or ["127.0.0.1"], "audit_log": str(tmp / "audit.jsonl")},
        "devices": devices,
    }
    if secrets is None:
        secrets = {"devices": {dev_id: {"password": f"pw-{dev_id}-secret"} for dev_id in devices}}
    return parse(raw, secrets, tmp)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def start_gatekeeper(tmp: Path, config: Any, factory: Callable[[Any], Any]):
    """Run the gatekeeper on 127.0.0.1 over TLS; returns (runner, url, fingerprint, gatekeeper)."""
    from aiohttp import web

    cert, key, fingerprint = make_cert(tmp)
    gk = Gatekeeper(config, TOKEN_HASH, factory, AuditLog(config.server.audit_log))
    runner = web.AppRunner(gk.app())
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port, ssl_context=tls_context(cert, key)).start()
    return runner, f"https://127.0.0.1:{port}", fingerprint, gk
