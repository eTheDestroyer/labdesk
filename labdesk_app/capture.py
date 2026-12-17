"""Per-protocol packet captures on a cable (Inspector ▸ cable ▸ Capture packets) or a whole router.

CML captures traffic on a *link*, server side, with a Berkeley packet filter (max 128 chars) and serves a
decoded packet list (/pcap/{key}/packets) plus the raw .pcap - both still readable after the capture ends.
A cable capture runs the protocol filter on that one CML link and shows everything of that protocol on it.
A router capture = the same filter started on every CML link of that router; the rows are merged and
trimmed to what concerns the protocol on that router:

    ARP    arp                                   every ARP on the router's segments
    BGP    tcp port 179  + IPv4-in-GRE           only sessions this router is an end of (transit is dropped)
    EIGRP  ip proto 88   + IPv4-in-GRE           hellos / updates / queries on the router's links

EIGRP and BGP often run *over* a GRE / DMVPN tunnel (verified live: EIGRP between tunnel addresses inside
GRE key 100000 - the outer IP protocol is 47, not 88).  Their capture therefore also takes IPv4-in-GRE on
the server and keeps only the decoded EIGRP / BGP rows here; the .pcap opens in Wireshark with a display
filter for the protocol.
    NHRP   GRE carrying NHRP (0x2001)            registrations / resolutions (clear text only: NHRP
                                                 protected by IPsec is inside ESP)
    DMVPN  GRE, ESP, IKE (udp 500 / 4500)        the tunnel underlay: data in GRE, IPsec and IKE

No Qt here: the Inspector tab runs these calls on the TaskRunner.
"""
from __future__ import annotations

import ipaddress
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import plat


@dataclass(frozen=True)
class CaptureProto:
    key: str
    title: str
    bpf: str
    what: str                           # one line for the tab: what this capture shows
    shark: frozenset = frozenset()      # decoded 'protocol' column values kept (empty = keep every row)
    own_only: bool = False              # keep only rows to / from this router's own addresses (or multicast)
    multicast: frozenset = frozenset()
    tcp_port: int | None = None         # a decoded 'TCP' row is kept only when it shows this port (BGP: 179)


# GRE (ip proto 47) whose protocol type (GRE bytes 2-3, with or without a key) is IPv4: an IP packet carried
# in a GRE / DMVPN tunnel.  NHRP is the same GRE header with protocol type 0x2001.
IN_GRE = "(ip proto 47 and ip[22:2] = 0x0800)"

PROTOCOLS: list[CaptureProto] = [
    CaptureProto("arp", "ARP", "arp",
                 "Who-has / is-at: who resolves which IP to which MAC on the segment.",
                 frozenset({"ARP"})),
    CaptureProto("bgp", "BGP", f"tcp port 179 or {IN_GRE}",
                 "BGP sessions: TCP set-up, OPEN, KEEPALIVE, UPDATE, NOTIFICATION "
                 "(also when the session runs over a GRE / DMVPN tunnel).",
                 frozenset({"BGP", "TCP"}), own_only=True, tcp_port=179),
    CaptureProto("eigrp", "EIGRP", f"ip proto 88 or {IN_GRE}",
                 "EIGRP Hello / Update / Query / Reply / Ack (224.0.0.10), "
                 "also inside GRE / DMVPN tunnels.",
                 frozenset({"EIGRP"}), multicast=frozenset({"224.0.0.10"})),
    CaptureProto("nhrp", "NHRP", "ip proto 47 and ip[22:2] = 0x2001",
                 "NHRP in GRE: spoke registrations to the hub, resolution requests and replies, "
                 "purges (not visible when IPsec protects the tunnel).",
                 frozenset({"NHRP"}), own_only=True),
    CaptureProto("dmvpn", "DMVPN", "ip proto 47 or ip proto 50 or udp port 500 or udp port 4500",
                 "The tunnel underlay: GRE (inner traffic is decoded), ESP (IPsec) and IKE / ISAKMP.",
                 frozenset()),
]
BY_KEY = {p.key: p for p in PROTOCOLS}
DURATIONS = [(15, "15 s"), (30, "30 s"), (60, "1 min"), (120, "2 min"), (300, "5 min")]
MAX_PACKETS = 2000


# ------------------------------------------------------------------------------------------ in use
def in_use(proto: CaptureProto, nt) -> tuple[str, str]:
    """('yes' | 'no' | 'unknown', why) - does this router run ``proto``?  From live facts first, then the
    running-config LabDesk read (``nt.config_text``)."""
    if nt is None:
        return "unknown", "the router has not been read yet"
    cfg = (getattr(nt, "config_text", None) or "").lower()
    ifaces = list(getattr(nt, "ifaces", None) or [])
    tunnels = [f for f in ifaces if (getattr(f, "name", "") or "").lower().startswith("tunnel")]
    if proto.key == "arp":
        if any(getattr(f, "ip", None) for f in ifaces):
            return "yes", "every IPv4 Ethernet interface uses ARP"
        return ("unknown", "no interface address read yet") if not ifaces else ("no", "no IPv4 interface address")
    if proto.key == "bgp":
        if getattr(nt, "bgp", None):
            return "yes", f"BGP AS {nt.bgp.get('local_as')} is running"
        if "router bgp" in cfg:
            return "yes", "'router bgp' in the running-config"
    elif proto.key == "eigrp":
        if "router eigrp" in cfg:
            return "yes", "'router eigrp' in the running-config"
    elif proto.key in ("nhrp", "dmvpn"):
        if getattr(nt, "dmvpn", None):
            roles = sorted({t.get("role") or "tunnel" for t in nt.dmvpn})
            return "yes", f"DMVPN {'/'.join(roles)} ('show dmvpn')"
        if "ip nhrp" in cfg:
            return "yes", "'ip nhrp' on a tunnel in the running-config"
        if tunnels and not cfg:
            return "unknown", f"{tunnels[0].short} exists; running-config not read yet"
    if not cfg:
        return "unknown", "running-config not read yet"
    return "no", f"no {proto.title} in the running-config"


# ------------------------------------------------------------------------------------------ relevance
def router_addresses(nt) -> set[str]:
    """Every IPv4 address of the router (interfaces, loopback, effective addressing)."""
    out: set[str] = set()
    for f in getattr(nt, "ifaces", None) or []:
        if getattr(f, "ip", None) and f.ip not in ("unassigned", ""):
            out.add(f.ip)
    if getattr(nt, "loopback", None):
        out.add(nt.loopback)
    for a in (getattr(nt, "addrs", None) or {}).values():
        ip = getattr(a, "ip", None)
        if ip:
            out.add(ip)
    return out


def relevant(proto: CaptureProto, row: dict, own: set[str]) -> bool:
    """Keep only what concerns ``proto`` on this router."""
    name = str(row.get("protocol", "")).upper()
    if proto.shark and name not in proto.shark:
        return False
    if name == "TCP" and proto.tcp_port and not re.search(rf"\b{proto.tcp_port}\b", str(row.get("info", ""))):
        return False
    if not proto.own_only or not own:
        return True
    src, dst = str(row.get("source", "")), str(row.get("destination", ""))
    if src in own or dst in own or dst in proto.multicast:
        return True
    try:
        return ipaddress.ip_address(dst).is_multicast and bool(proto.multicast)
    except ValueError:
        return False


# ------------------------------------------------------------------------------------------ links
@dataclass
class CapLink:
    link_id: str             # CML link id (= its capture key on CML 2.7+)
    local_if: str            # Gi0/1 on this router
    peer: str                # 'R3 Gi0/0'

    @property
    def label(self) -> str:
        return f"{self.local_if} → {self.peer}" if self.local_if else self.peer


def router_links(data, node_key: str) -> list[CapLink]:
    """The CML links of one router (host-KVM links cannot be captured by CML)."""
    labels = {n.key: n.label for n in getattr(data, "nodes", None) or []}
    out = []
    for lv in getattr(data, "links", None) or []:
        if not str(lv.key).startswith("cml:") or node_key not in (lv.a, lv.b):
            continue
        mine_a = lv.a == node_key
        local = lv.label_a if mine_a else lv.label_b
        other, other_if = (lv.b, lv.label_b) if mine_a else (lv.a, lv.label_a)
        out.append(CapLink(lv.key.split(":", 1)[1], local or "", f"{labels.get(other, other)} {other_if}".strip()))
    out.sort(key=lambda c: c.local_if)
    return out


def cable_links(data, link_key: str) -> list[CapLink]:
    """One CML cable as a capture target ('R1 Gi0/1 → R3 Gi0/0'); [] for a host-KVM link (CML cannot
    capture it) or a cable that is no longer in the lab."""
    if not str(link_key).startswith("cml:"):
        return []
    labels = {n.key: n.label for n in getattr(data, "nodes", None) or []}
    for lv in getattr(data, "links", None) or []:
        if lv.key == link_key:
            a = f"{labels.get(lv.a, lv.a)} {lv.label_a or ''}".strip()
            b = f"{labels.get(lv.b, lv.b)} {lv.label_b or ''}".strip()
            return [CapLink(link_key.split(":", 1)[1], a, b)]
    return []


def in_use_any(proto: CaptureProto, ends: list[tuple[str, object]]) -> tuple[str, str]:
    """``in_use`` over the routers at the ends of a cable: 'yes' when either end runs ``proto``."""
    res = [(label, *in_use(proto, nt)) for label, nt in ends]
    for want in ("yes", "unknown", "no"):
        hit = [(label, why) for label, st, why in res if st == want]
        if hit:
            return want, "; ".join(f"{label}: {why}" for label, why in hit)
    return "unknown", "no router at either end"


# ------------------------------------------------------------------------------------------ session
@dataclass
class CaptureRow:
    t: float
    link: str
    source: str
    destination: str
    protocol: str
    length: str
    info: str
    no: int = 0              # the packet's number in its link's .pcap (1-based, from CML's packet list)
    link_id: str = ""


@dataclass
class CaptureSession:
    """One protocol capture on all CML links of one router."""
    lab_id: str
    node_key: str
    proto: CaptureProto
    links: list[CapLink]
    seconds: int
    own: set[str] = field(default_factory=set)
    started: dict[str, bool] = field(default_factory=dict)        # link id -> capture started
    errors: dict[str, str] = field(default_factory=dict)          # link id -> why it could not start
    took_over: list[str] = field(default_factory=list)            # links whose earlier capture was replaced
    t0: float = 0.0
    stopped: bool = False
    rows: list[CaptureRow] = field(default_factory=list)
    raw_count: int = 0                                            # packets CML captured (before trimming)
    pcaps: dict[str, bytes] = field(default_factory=dict)         # link id -> downloaded .pcap (Show packet)

    @property
    def deadline(self) -> float:
        return self.t0 + self.seconds

    def running(self, now: float | None = None) -> bool:
        return bool(self.started) and not self.stopped and (now or time.time()) < self.deadline + 1.0

    def start(self, client) -> None:
        self.t0 = time.time()
        for cl in self.links:
            try:
                try:
                    client.capture_start(self.lab_id, cl.link_id, self.proto.bpf, self.seconds, MAX_PACKETS)
                except Exception as e:  # noqa: BLE001
                    # CML keeps one capture per link; an earlier one can outlive its maxtime by a moment.
                    # The user pressed Start on this router: replace it (said so in the status line).
                    if "already running" not in str(e).lower():
                        raise
                    client.capture_stop(self.lab_id, cl.link_id)
                    client.capture_start(self.lab_id, cl.link_id, self.proto.bpf, self.seconds, MAX_PACKETS)
                    self.took_over.append(cl.label)
                self.started[cl.link_id] = True
            except Exception as e:  # noqa: BLE001 - per link: a busy / stopped link must not stop the others
                self.errors[cl.link_id] = _short_error(e)
        if not self.started:
            self.stopped = True

    def stop(self, client) -> None:
        for lid in list(self.started):
            try:
                client.capture_stop(self.lab_id, lid)
            except Exception:  # noqa: BLE001 - already ended at maxtime
                pass
        self.stopped = True

    def fetch(self, client) -> list[CaptureRow]:
        """Merged, trimmed rows of every started link (time-ordered)."""
        rows, raw = [], 0
        by_id = {c.link_id: c for c in self.links}
        for lid in self.started:
            try:
                pk = client.capture_packets(lid) or []
            except Exception as e:  # noqa: BLE001
                self.errors[lid] = _short_error(e)
                continue
            raw += len(pk)
            for r in pk:
                if not relevant(self.proto, r, self.own):
                    continue
                try:
                    t = float(r.get("time") or 0.0)
                except ValueError:
                    t = 0.0
                try:
                    no = int(r.get("no") or 0)
                except ValueError:
                    no = 0
                rows.append(CaptureRow(t, by_id[lid].label, str(r.get("source", "")),
                                       str(r.get("destination", "")), str(r.get("protocol", "")),
                                       str(r.get("length", "")), str(r.get("info", "")), no, lid))
        rows.sort(key=lambda r: r.t)
        self.rows, self.raw_count = rows, raw
        return rows

    def frame(self, client, row: CaptureRow) -> bytes | None:
        """The raw bytes of one captured packet (its link's .pcap is downloaded once, again while running)."""
        if not row.link_id or row.no < 1:
            return None
        from .packet_anatomy import pcap_frames
        data = self.pcaps.get(row.link_id)
        if data is None or self.running():
            data = client.capture_pcap(row.link_id) or b""
            self.pcaps[row.link_id] = data
        frames = pcap_frames(data)
        return frames[row.no - 1] if row.no <= len(frames) else None

    def save_pcap(self, client, dest: Path | str | None = None) -> Path:
        """Download the .pcap of every started link and merge them (mergecap) into one file.
        Without mergecap, the first link's file is returned and the others are saved next to it."""
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.t0 or time.time()))
        folder = Path(tempfile.mkdtemp(prefix="labdesk-pcap-"))
        parts = []
        by_id = {c.link_id: c for c in self.links}
        for lid in self.started:
            data = client.capture_pcap(lid)
            if not data:
                continue
            name = f"{self.proto.key}-{_safe(by_id[lid].local_if or lid[:8])}.pcap"
            path = folder / name
            path.write_bytes(data)
            parts.append(path)
        if not parts:
            raise RuntimeError("CML returned no capture file (start a capture first)")
        dest = Path(dest) if dest else folder / f"labdesk-{self.proto.key}-{stamp}.pcap"
        merge = shutil.which("mergecap")
        if len(parts) == 1:
            shutil.copyfile(parts[0], dest)
        elif merge:
            subprocess.run([merge, "-F", "pcap", "-w", str(dest), *map(str, parts)], check=True, capture_output=True, timeout=60,
                           **plat.no_window_kwargs())
        else:
            for p in parts[1:]:
                shutil.copyfile(p, dest.with_name(dest.stem + "-" + p.stem + ".pcap"))
            shutil.copyfile(parts[0], dest)
        return dest


TUNNEL_ITSELF = {"GRE", "ESP", "ISAKMP", "NHRP", "IKE", "IKEV2", "UDPENCAP"}


def proto_label(proto: CaptureProto, decoded: str) -> str:
    """The protocol column: in the DMVPN capture every row came through the tunnel underlay, so a decoded
    inner protocol is shown as 'GRE › EIGRP' (GRE / ESP / IKE / NHRP rows are the tunnel itself)."""
    if proto.key == "dmvpn" and decoded and decoded.upper() not in TUNNEL_ITSELF:
        return f"GRE › {decoded}"
    return decoded


def open_in_wireshark(path: Path | str, display_filter: str = "") -> str | None:
    """Launch Wireshark on ``path`` (detached).  Returns an error text when it is not installed."""
    exe = shutil.which("wireshark") or shutil.which("Wireshark")
    if exe is None and plat.IS_WINDOWS:
        cand = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Wireshark" / "Wireshark.exe"
        exe = str(cand) if cand.exists() else None
    if exe is None:
        return "Wireshark is not installed (the .pcap was saved; open it with any packet viewer)"
    argv = [exe, "-r", str(path)]
    if display_filter:
        argv += ["-Y", display_filter]
    subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=not plat.IS_WINDOWS)
    return None


# Wireshark display filters matching each capture (applied when the file opens)
WIRESHARK_FILTER = {"arp": "arp", "bgp": "bgp || tcp.port == 179", "eigrp": "eigrp", "nhrp": "nhrp",
                    "dmvpn": "gre || esp || isakmp"}


def _short_error(e: Exception) -> str:
    s = str(e)
    if "->" in s:
        s = s.split("->", 1)[1].strip()
    return s[:120]


def _safe(s: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in s) or "link"
