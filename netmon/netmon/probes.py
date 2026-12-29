"""Reachability and this machine's own traffic.

Ping uses the kernel's unprivileged ICMP socket (no root, no ping program), which Ubuntu allows for
every user. Where that isn't allowed, it times a TCP connection to one of the host's tcp_ports
instead and says so.
"""

from __future__ import annotations

import os
import socket
import struct
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class PingResult:
    up: bool
    ms: float | None
    method: str  # icmp | tcp | none
    error: str | None = None


def _checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    total = (total >> 16) + (total & 0xFFFF)
    total += total >> 16
    return ~total & 0xFFFF


def icmp_ping(address: str, timeout: float) -> float | None:
    """Round trip in ms, None when no answer. Raises PermissionError when ICMP sockets aren't allowed."""
    infos = socket.getaddrinfo(address, None, socket.AF_INET)  # IPv4 for now
    target = infos[0][4][0]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP) as sock:
        sock.settimeout(timeout)
        seq = int.from_bytes(os.urandom(2), "big")
        payload = b"netmon" + os.urandom(10)
        header = struct.pack("!BBHHH", 8, 0, 0, 0, seq)  # the kernel fills in the id
        packet = struct.pack("!BBHHH", 8, 0, _checksum(header + payload), 0, seq) + payload
        start = time.perf_counter()
        sock.sendto(packet, (target, 0))
        deadline = start + timeout
        while True:
            left = deadline - time.perf_counter()
            if left <= 0:
                return None
            sock.settimeout(left)
            try:
                data, _ = sock.recvfrom(2048)
            except TimeoutError:
                return None
            if len(data) >= 8 and data[0] == 0 and struct.unpack("!H", data[6:8])[0] == seq and data[8:] == payload:
                return round((time.perf_counter() - start) * 1000, 2)


def tcp_ping(address: str, port: int, timeout: float) -> float | None:
    start = time.perf_counter()
    try:
        with socket.create_connection((address, port), timeout=timeout):
            pass
    except ConnectionRefusedError:
        pass  # refused still means the machine answered
    except OSError:
        return None
    return round((time.perf_counter() - start) * 1000, 2)


def probe(address: str, tcp_ports: tuple[int, ...], timeout: float) -> PingResult:
    try:
        ms = icmp_ping(address, timeout)
        if ms is not None or not tcp_ports:
            return PingResult(ms is not None, ms, "icmp")
    except PermissionError:
        if not tcp_ports:
            return PingResult(False, None, "none", "ICMP isn't allowed here and the host has no tcp_ports")
    except OSError as err:
        if not tcp_ports:
            return PingResult(False, None, "icmp", str(err))
    for port in tcp_ports:
        ms = tcp_ping(address, port, timeout)
        if ms is not None:
            return PingResult(True, ms, "tcp")
    return PingResult(False, None, "tcp")


@dataclass
class Counters:
    rx_bytes: int
    tx_bytes: int


def read_proc_net_dev(path: Path = Path("/proc/net/dev")) -> dict[str, Counters]:
    """This machine's own interfaces: bytes received and sent since boot."""
    result: dict[str, Counters] = {}
    try:
        lines = path.read_text(encoding="ascii", errors="replace").splitlines()[2:]
    except OSError:
        return result
    for line in lines:
        name, _, rest = line.partition(":")
        fields = rest.split()
        if len(fields) >= 9 and name.strip() != "lo":
            result[name.strip()] = Counters(int(fields[0]), int(fields[8]))
    return result


def link_speed(name: str) -> int | None:
    """Mbit/s from sysfs; virtio NICs report none (-1)."""
    try:
        value = int(Path(f"/sys/class/net/{name}/speed").read_text().strip())
    except (OSError, ValueError):
        return None
    return value if value > 0 else None


class RateMeter:
    """Turns growing byte counters into bits per second, coping with resets and wraps."""

    def __init__(self) -> None:
        self._last: dict[str, tuple[float, int, int]] = {}

    def update(self, key: str, rx: int | None, tx: int | None, now: float | None = None) -> tuple[float | None, float | None]:
        if rx is None or tx is None:
            return None, None
        now = time.monotonic() if now is None else now
        last = self._last.get(key)
        self._last[key] = (now, rx, tx)
        if last is None or now <= last[0]:
            return None, None
        dt = now - last[0]
        drx, dtx = rx - last[1], tx - last[2]
        if drx < 0 or dtx < 0:  # counters reset (reboot) or wrapped
            return None, None
        return round(drx * 8 / dt, 1), round(dtx * 8 / dt, 1)
