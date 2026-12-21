"""Routers that run on another PC ("Runs on: <PC>") inside a LabDesk lab.

The other PC runs host/labdesk-agent in FRR mode: each router is an FRR container there, and each of its ports
is a UDP "wire" to this PC.  A cable from such a router to a host-KVM VM here is a libvirt ``<interface
type='udp'>`` on the VM (kvm.attach_udp_nic), so the frames travel VM <-> Tailscale <-> container.

Both ends of a cable need a UDP port: the other PC's (``peer_port``, published by Docker when the router is
created) and this PC's (``my_port``, which QEMU binds; the firewall here must let the other PC reach it).  The
ports are fixed when the router is created, so every router gets its cables' ports up front.

The PCs live in ~/.config/labdesk/peers.json (never in the repo - it holds Tailscale addresses)::

    {"this_pc": "MissGuinness", "local_ip": "100.64.0.1", "udp_ports": [4789, 4796],
     "peers": [{"name": "MrGuinness", "ip": "100.64.0.2", "udp_ports": [20000, 20099]}]}

Lab state (state.json, per lab)::

    remote:       {"ld-r7": {"peer": "MrGuinness", "label": "R7", "kind": "frr", "x": .., "y": ..,
                             "ports": [{"port": 0, "peer_port": 20001, "my_port": 4789}]}}
    remote_links: [{"a": "kvm:R6", "label_a": "ge-0/0/1", "mac_a": "52:54:..", "b": "peer:ld-r7",
                    "label_b": "ge0", "port": 0}]
"""
from __future__ import annotations

import ipaddress
import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import config, peer

PEERS_FILE = config.CONFIG_DIR / "peers.json"
ADOPT_FILE = config.CONFIG_DIR / "remote-adopt.json"
MAX_PORTS = 4
LINK_MTU = peer.LINK_MTU


class RemoteError(RuntimeError):
    pass


def _ports(v, what: str) -> tuple[int, int]:
    if not (isinstance(v, list) and len(v) == 2 and all(isinstance(x, int) for x in v)
            and 1024 <= v[0] <= v[1] <= 65535):
        raise RemoteError(f"{what}: udp_ports must be [first, last] between 1024 and 65535")
    return v[0], v[1]


@dataclass
class PeersConf:
    this_pc: str
    local_ip: str
    my_ports: tuple[int, int]
    peers: dict[str, peer.Peer] = field(default_factory=dict)
    peer_ports: dict[str, tuple[int, int]] = field(default_factory=dict)

    def peer(self, name: str) -> peer.Peer:
        p = self.peers.get(name)
        if p is None:
            raise RemoteError(f"{name} is not in {PEERS_FILE.name}")
        return p


def parse_conf(data: dict) -> PeersConf:
    if not isinstance(data, dict):
        raise RemoteError("peers.json must be a JSON object")
    local_ip = str(data.get("local_ip", ""))
    try:
        if ipaddress.IPv4Address(local_ip) not in ipaddress.IPv4Network("100.64.0.0/10"):
            raise ValueError
    except ValueError:
        raise RemoteError("peers.json: local_ip must be this PC's Tailscale 100.x address") from None
    conf = PeersConf(str(data.get("this_pc") or "this PC")[:32], local_ip, _ports(data.get("udp_ports"), "this PC"))
    for p in data.get("peers") or []:
        if not isinstance(p, dict):
            raise RemoteError("peers.json: each peer is an object")
        try:
            pr = peer.Peer(str(p.get("name", "")), str(p.get("ip", "")))
        except peer.PeerError as e:
            raise RemoteError(f"peers.json: {e}") from None
        conf.peers[pr.name] = pr
        conf.peer_ports[pr.name] = _ports(p.get("udp_ports", [20000, 20099]), pr.name)
    return conf


def load_conf(path: Path | None = None) -> PeersConf | None:
    """None when no other PC is set up (no file, or no peers in it)."""
    path = path or PEERS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise RemoteError(f"can't read {path.name}: {e}") from None
    conf = parse_conf(data)
    return conf if conf.peers else None


# ------------------------------------------------------------------ ports

def used_ports(labs: dict) -> tuple[set[int], dict[str, set[int]]]:
    """UDP ports already given to routers, in every lab: (this PC's, {peer: the peer's})."""
    mine: set[int] = set()
    theirs: dict[str, set[int]] = {}
    for lab in (labs or {}).values():
        if not isinstance(lab, dict):
            continue
        for meta in (lab.get("remote") or {}).values():
            for p in meta.get("ports") or []:
                mine.add(int(p.get("my_port", 0)))
                theirs.setdefault(meta.get("peer", ""), set()).add(int(p.get("peer_port", 0)))
    return mine, theirs


def free_my_ports(conf: PeersConf, labs: dict) -> int:
    mine, _ = used_ports(labs)
    lo, hi = conf.my_ports
    return sum(1 for x in range(lo, hi + 1) if x not in mine)


def allocate(conf: PeersConf, peer_name: str, n: int, labs: dict) -> list[dict]:
    """``n`` ports for a new router on ``peer_name``: [{port, peer_port, my_port}]."""
    if not 1 <= n <= MAX_PORTS:
        raise RemoteError(f"a router has 1-{MAX_PORTS} ports")
    conf.peer(peer_name)
    mine, theirs = used_ports(labs)
    lo, hi = conf.my_ports
    my_free = [x for x in range(lo, hi + 1) if x not in mine]
    plo, phi = conf.peer_ports[peer_name]
    their_free = [x for x in range(plo, phi + 1) if x not in theirs.get(peer_name, set())]
    if len(my_free) < n:
        raise RemoteError(
            f"this PC has {len(my_free)} free cable port(s) ({lo}-{hi} in {PEERS_FILE.name}); give LabDesk more: "
            f"let {peer_name} reach more UDP ports here (ufw, on tailscale0, from {peer_name} only) and widen "
            "udp_ports to match")
    if len(their_free) < n:
        raise RemoteError(f"{peer_name} has no free cable ports left ({plo}-{phi})")
    return [{"port": i, "peer_port": their_free[i], "my_port": my_free[i]} for i in range(n)]


def free_port(meta: dict, links: list[dict], key: str) -> dict | None:
    taken = {l.get("port") for l in links if l.get("b") == key}
    return next((p for p in meta.get("ports") or [] if p["port"] not in taken), None)


# ------------------------------------------------------------------ live state of the routers

DOCKER_STATES = {"running": "running", "restarting": "booting", "created": "stopped", "exited": "stopped",
                 "paused": "stopped", "dead": "stopped", "missing": "missing"}


class RemoteStates:
    """The routers' states, one agent call per PC at most every ``ttl`` seconds, in a background thread -
    the canvas never waits for the other PC.  A PC that does not answer shows its routers DISCONNECTED."""

    def __init__(self, ttl: float = 20.0, caller=None):
        self.ttl = ttl
        self._call = caller or peer.call
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, dict | None, str]] = {}     # peer -> (when, {ctr: state}, error)
        self._busy: set[str] = set()

    def state(self, p: peer.Peer, name: str) -> str:
        with self._lock:
            entry = self._cache.get(p.name)
            if (entry is None or time.monotonic() - entry[0] > self.ttl) and p.name not in self._busy:
                self._busy.add(p.name)
                threading.Thread(target=self._refresh, args=(p,), daemon=True, name=f"remote-{p.name}").start()
        if entry is None:
            return "unknown"
        if entry[1] is None:
            return "DISCONNECTED"
        return DOCKER_STATES.get(entry[1].get(name, "missing"), "unknown")

    def error(self, peer_name: str) -> str:
        with self._lock:
            return self._cache.get(peer_name, (0.0, None, ""))[2]

    def refresh_now(self, p: peer.Peer) -> None:
        self._refresh(p, background=False)

    def invalidate(self, peer_name: str) -> None:
        """Ask again on the next poll (after a start / stop / create)."""
        with self._lock:
            if peer_name in self._cache:
                _when, routers, err = self._cache[peer_name]
                self._cache[peer_name] = (float("-inf"), routers, err)

    def _refresh(self, p: peer.Peer, background: bool = True) -> None:
        try:
            res = self._call(p, "info", timeout=20)
            routers, err = dict(res.get("routers") or {}), ""
        except Exception as e:  # noqa: BLE001 - an unreachable PC is a state, not a crash
            routers, err = None, str(e)
        with self._lock:
            self._cache[p.name] = (time.monotonic(), routers, err)
            if background:
                self._busy.discard(p.name)


# ------------------------------------------------------------------ adopting a router made outside the app

def take_adoption(lab_id: str, lab: dict, path: Path | None = None) -> list[str]:
    """Merge ``remote-adopt.json`` (routers and cables set up before LabDesk knew about them) into ``lab`` once,
    then remove the file.  Returns the adopted labels."""
    path = path or ADOPT_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict) or data.get("lab") != lab_id:
        return []
    done = []
    for name, meta in (data.get("remote") or {}).items():
        if name not in lab["remote"] and isinstance(meta, dict):
            peer.vm_name(meta.get("label", ""))                  # validates the label
            lab["remote"][name] = meta
            done.append(meta.get("label", name))
    have = {(l.get("a"), l.get("b"), l.get("port")) for l in lab["remote_links"]}
    for l in data.get("remote_links") or []:
        if isinstance(l, dict) and (l.get("a"), l.get("b"), l.get("port")) not in have:
            lab["remote_links"].append(l)
    for vm, nics in (data.get("kvm_nics") or {}).items():
        if vm in lab["kvm"] and isinstance(nics, int):
            lab["kvm"][vm]["nics"] = max(int(lab["kvm"][vm].get("nics", 1)), nics)
    try:
        path.unlink()
    except OSError:
        pass
    return done
