#!/usr/bin/env python3
"""LabDesk wire: a router port (tap) <-> raw Ethernet frames in UDP, the format QEMU's UDP network card speaks.

Runs in the companion container that shares the FRR router's network namespace (``--network container:ld-x``):

    udp_bridge.py ge0:20001:100.64.0.1:4789 [ge1:20002:100.64.0.1:4790 ...]

For each argument: tap ``ge0`` (MTU 1230, up) appears inside the router; every frame on it goes as one UDP datagram
from local port 20001 to 100.64.0.1:4789, and datagrams arriving on port 20001 FROM 100.64.0.1 ONLY become frames
on ``ge0``.  Tailscale (WireGuard) carries and encrypts them; 1230 + 14 Ethernet + 28 UDP/IP fits its MTU of 1280.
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


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    wires = [parse(a) for a in argv]
    taps, socks = {}, {}
    for name, lport, rip, rport in wires:
        fd = open_tap(name)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("0.0.0.0", lport))
        taps[fd] = (s, (rip, rport))
        socks[s.fileno()] = (s, fd, rip)
        print(f"{name}: udp {lport} <-> {rip}:{rport}", flush=True)
    while True:
        ready, _, _ = select.select(list(taps) + list(socks), [], [])
        for r in ready:
            if r in taps:
                frame = os.read(r, 65535)
                s, dst = taps[r]
                try:
                    s.sendto(frame, dst)
                except OSError:
                    pass                                 # peer not reachable yet: drop, like a cable
            else:
                s, fd, rip = socks[r]
                data, src = s.recvfrom(65535)
                if src[0] == rip and len(data) >= 14:
                    os.write(fd, data)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (ValueError, OSError) as e:
        print(f"udp_bridge: {e}", file=sys.stderr)
        sys.exit(1)
