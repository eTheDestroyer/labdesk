#!/usr/bin/env python3
"""LabDesk wire: a router port (tap) <-> raw Ethernet frames in UDP, the format QEMU's UDP network card speaks.

Runs in the companion container that shares the FRR router's network namespace (``--network container:ld-x``):

    udp_bridge.py ge0:20001:100.64.0.1:4789 [ge1:20002:100.64.0.1:4790 ...]

For each argument: tap ``ge0`` (MTU 1230, up) appears inside the router; every frame on it goes as one UDP datagram
from local port 20001 to 100.64.0.1:4789, and datagrams arriving on port 20001 become frames on ``ge0`` when they
come from 100.64.0.1 or from the container's own gateway: Tailscale masquerades traffic it forwards (SNAT on by
default), so the controller's datagrams reach the container from the docker0 gateway.  The published port listens on
the host's Tailscale address only, so the gateway source still means "from the tailnet".  Frames go back to where the
last accepted datagram came from, i.e. along the same connection, so the NAT returns them to the controller from
the published port.  Tailscale (WireGuard) carries and encrypts them; 1230 + 14 Ethernet + 28 UDP/IP fits MTU 1280.
Stdlib only.
"""
from __future__ import annotations

import fcntl
import ipaddress
import os
import re
import select
import socket
import struct
import sys

TUNSETIFF = 0x400454CA
IFF_TAP, IFF_NO_PI = 0x0002, 0x1000
SIOCGIFFLAGS, SIOCSIFFLAGS, SIOCSIFMTU = 0x8913, 0x8914, 0x8922
IFF_UP = 0x1
MTU = 1230
_ARG = re.compile(r"^(ge[0-7]):(\d{4,5}):(\d+\.\d+\.\d+\.\d+):(\d{4,5})$")


def parse(arg: str) -> tuple[str, int, str, int]:
    m = _ARG.match(arg)
    if not m:
        raise ValueError(f"expected geN:localport:remoteip:remoteport, got {arg!r}")
    name, lport, rip, rport = m.group(1), int(m.group(2)), m.group(3), int(m.group(4))
    ipaddress.IPv4Address(rip)
    if not (1024 <= lport <= 65535 and 1024 <= rport <= 65535):
        raise ValueError("ports must be 1024-65535")
    return name, lport, rip, rport


def open_tap(name: str) -> int:
    fd = os.open("/dev/net/tun", os.O_RDWR)
    fcntl.ioctl(fd, TUNSETIFF, struct.pack("16sH", name.encode(), IFF_TAP | IFF_NO_PI))
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        fcntl.ioctl(s, SIOCSIFMTU, struct.pack("16si", name.encode(), MTU))
        flags = struct.unpack("16sh", fcntl.ioctl(s, SIOCGIFFLAGS, struct.pack("16sh", name.encode(), 0)))[1]
        fcntl.ioctl(s, SIOCSIFFLAGS, struct.pack("16sh", name.encode(), flags | IFF_UP))
    finally:
        s.close()
    return fd


def default_gateway(route_text: str | None = None) -> str | None:
    """The IPv4 default gateway from /proc/net/route (hex, little-endian)."""
    try:
        text = route_text if route_text is not None else open("/proc/net/route").read()
    except OSError:
        return None
    for line in text.splitlines()[1:]:
        f = line.split()
        if len(f) > 2 and f[1] == "00000000" and f[2] != "00000000":
            return socket.inet_ntoa(struct.pack("<I", int(f[2], 16)))
    return None


def accept(src: tuple[str, int], rip: str, gw: str | None) -> bool:
    return src[0] == rip or (gw is not None and src[0] == gw)


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    wires = [parse(a) for a in argv]
    gw = default_gateway()
    taps, socks = {}, {}
    for name, lport, rip, rport in wires:
        fd = open_tap(name)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("0.0.0.0", lport))
        w = {"sock": s, "fd": fd, "rip": rip, "dst": (rip, rport), "name": name, "seen": False}
        taps[fd] = w
        socks[s.fileno()] = w
        print(f"{name}: udp {lport} <-> {rip}:{rport} (gateway {gw})", flush=True)
    while True:
        ready, _, _ = select.select(list(taps) + list(socks), [], [])
        for r in ready:
            if r in taps:
                w = taps[r]
                frame = os.read(r, 65535)
                try:
                    w["sock"].sendto(frame, w["dst"])
                except OSError:
                    pass                                 # peer not reachable yet: drop, like a cable
            else:
                w = socks[r]
                data, src = w["sock"].recvfrom(65535)
                if accept(src, w["rip"], gw) and len(data) >= 14:
                    w["dst"] = src                       # answer along the same (NATed) connection
                    if not w["seen"]:
                        w["seen"] = True
                        print(f"{w['name']}: first frame from {src[0]}:{src[1]}", flush=True)
                    os.write(w["fd"], data)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (ValueError, OSError) as e:
        print(f"udp_bridge: {e}", file=sys.stderr)
        sys.exit(1)
