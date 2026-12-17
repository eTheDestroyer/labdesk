"""What a packet looks like inside a DMVPN tunnel (Capture ▸ Show packet).

Two sources:

* a captured frame - the cable's .pcap from CML, decoded header by header (Ethernet, outer IPv4, GRE with
  key, ESP / NAT-T, inner IPv4, TCP with its MSS option, UDP, EIGRP / OSPF / NHRP payload);
* a full-size model packet - the biggest TCP segment the tunnel lets through with ``ip mtu`` and
  ``ip tcp adjust-mss`` (default 1400 / 1360, or the values on the router's Tunnel interface).

The arithmetic behind the classic DMVPN settings:

    1360 data + 20 TCP + 20 inner IP              = 1400  = ip mtu 1400        (adjust-mss 1360 = 1400 - 40)
    1400 + 8 GRE (with tunnel key) + 20 outer IP  = 1428  <= 1500 physical
    + IPsec ESP (transport mode, AES-CBC + SHA)   ~ 1480  <= 1500 - still no fragmentation

No Qt here: the dialog (ui/packet_view.py) only draws these layers.
"""
from __future__ import annotations

import ipaddress
import re
import struct
from dataclasses import dataclass, field

DEFAULT_MTU = 1400
DEFAULT_MSS = 1360
PHYSICAL_MTU = 1500

# layer groups (the dialog colours by group)
G_WIRE, G_UNDERLAY, G_TUNNEL, G_INNER, G_TRANSPORT, G_DATA = "wire", "underlay", "tunnel", "inner", "transport", "data"


@dataclass
class Layer:
    key: str                     # eth | vlan | ip | gre | esp | udp | tcp | data | ...
    title: str                   # 'Outer IPv4' / 'GRE + key' / 'TCP' / 'Data'
    size: int                    # bytes
    group: str                   # G_*
    fields: list[tuple[str, str]] = field(default_factory=list)
    approx: bool = False         # a model size that depends on the cipher (ESP)


@dataclass
class Anatomy:
    layers: list[Layer]
    frame_len: int               # bytes on the wire (Ethernet frame without FCS)
    title: str
    model: bool = False
    inner_ip: int | None = None  # total length of the inner (tunnelled) IPv4 packet
    outer_ip: int | None = None  # total length of the outer IPv4 packet
    tcp_data: int | None = None  # TCP payload bytes
    syn_mss: int | None = None   # MSS option of a SYN
    tunnelled: bool = False      # GRE / ESP seen
    protected: bool = False      # ESP (IPsec) seen - the inner packet is encrypted


@dataclass
class TunnelSettings:
    mtu: int = DEFAULT_MTU
    mss: int = DEFAULT_MSS
    key: bool = True
    ipsec: bool = False
    source: str = "the usual DMVPN values"


# ------------------------------------------------------------------------------------------- pcap
def pcap_frames(data: bytes) -> list[bytes]:
    """Frames of a classic .pcap (any byte order / µs or ns) or a .pcapng (EPB / SPB), in file order."""
    if len(data) < 24:
        return []
    magic = data[:4]
    if magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1"):
        e = "<"
    elif magic in (b"\xa1\xb2\xc3\xd4", b"\xa1\xb2\x3c\x4d"):
        e = ">"
    elif magic == b"\x0a\x0d\x0d\x0a":
        return _pcapng_frames(data)
    else:
        return []
    out, off = [], 24
    while off + 16 <= len(data):
        incl = struct.unpack(e + "I", data[off + 8:off + 12])[0]
        out.append(data[off + 16:off + 16 + incl])
        off += 16 + incl
    return out


def _pcapng_frames(data: bytes) -> list[bytes]:
    out, off, e = [], 0, "<"
    while off + 12 <= len(data):
        if data[off:off + 4] == b"\x0a\x0d\x0d\x0a":                 # section header: its byte order
            e = "<" if data[off + 8:off + 12] == b"\x4d\x3c\x2b\x1a" else ">"
        btype, blen = struct.unpack(e + "II", data[off:off + 8])
        if blen < 12:
            break
        if btype == 6 and off + 28 <= len(data):                        # enhanced packet block
            cap = struct.unpack(e + "I", data[off + 20:off + 24])[0]
            out.append(data[off + 28:off + 28 + cap])
        elif btype == 3:                                                  # simple packet block
            out.append(data[off + 12:off + blen - 4])
        off += blen
    return out


# ------------------------------------------------------------------------------------------ decode
IP_PROTOS = {1: "ICMP", 6: "TCP", 17: "UDP", 47: "GRE", 50: "ESP", 51: "AH", 88: "EIGRP", 89: "OSPF", 103: "PIM"}
GRE_TYPES = {0x0800: "IPv4", 0x86DD: "IPv6", 0x2001: "NHRP", 0x6558: "Ethernet"}


def _mac(b: bytes) -> str:
    return ":".join(f"{x:02x}" for x in b)


def _ip(b: bytes) -> str:
    return str(ipaddress.IPv4Address(b))


def decode(frame: bytes, title: str = "") -> Anatomy:
    """Decode one Ethernet frame into layers (best effort: an unknown or cut part becomes 'Data')."""
    a = Anatomy([], len(frame), title or f"Captured frame · {len(frame)} B")
    if len(frame) < 14:
        a.layers.append(Layer("data", "Data", len(frame), G_DATA))
        return a
    etype = struct.unpack("!H", frame[12:14])[0]
    a.layers.append(Layer("eth", "Ethernet", 14, G_WIRE, [("dst MAC", _mac(frame[0:6])), ("src MAC", _mac(frame[6:12])),
                                                           ("type", f"0x{etype:04x}")]))
    off = 14
    if etype == 0x8100 and len(frame) >= 18:
        vid = struct.unpack("!H", frame[14:16])[0] & 0x0FFF
        etype = struct.unpack("!H", frame[16:18])[0]
        a.layers.append(Layer("vlan", "802.1Q", 4, G_WIRE, [("VLAN", str(vid))]))
        off = 18
    end = len(frame)
    if etype == 0x0800:
        end = _ipv4(frame, off, a, outer=True)
    elif off < len(frame):
        a.layers.append(Layer("data", {0x0806: "ARP", 0x86DD: "IPv6"}.get(etype, "Data"), len(frame) - off, G_DATA))
        end = len(frame)
    if end < len(frame):
        a.layers.append(Layer("pad", "Ethernet padding", len(frame) - end, G_WIRE,
                              [("why", "frames shorter than 60 B are padded")]))
    return a


def _ipv4(b: bytes, off: int, a: Anatomy, outer: bool) -> int:
    """One IPv4 header and what it carries; returns where the packet ends (IP total length)."""
    if off + 20 > len(b):
        a.layers.append(Layer("data", "Data", len(b) - off, G_DATA))
        return len(b)
    vihl, _tos, total, ident, frag, ttl, proto = struct.unpack("!BBHHHBB", b[off:off + 10])
    ihl = (vihl & 0x0F) * 4
    src, dst = _ip(b[off + 12:off + 16]), _ip(b[off + 16:off + 20])
    end = min(off + total, len(b)) if total else len(b)
    nxt = b[off + ihl:end]
    tunnel = proto in (47, 50) or (proto == 17 and len(nxt) >= 4 and struct.unpack("!H", nxt[2:4])[0] == 4500)
    is_outer = outer and tunnel
    inner = not outer
    title = "Outer IPv4" if is_outer else ("Inner IPv4" if inner else "IPv4")
    group = G_UNDERLAY if is_outer else G_INNER
    flags = ("DF " if frag & 0x4000 else "") + ("MF" if frag & 0x2000 else "")
    a.layers.append(Layer("ip", title, ihl, group, [
        ("source", src), ("destination", dst), ("protocol", f"{proto} ({IP_PROTOS.get(proto, '?')})"),
        ("total length", f"{total} B"), ("TTL", str(ttl)), ("ID", str(ident)), ("flags", flags.strip() or "-")]))
    if is_outer:
        a.outer_ip, a.tunnelled = total, True
    elif inner:
        a.inner_ip = total
    elif a.inner_ip is None:
        a.inner_ip = total                       # not tunnelled: this packet is the 'inner' one
    if frag & 0x1FFF:                            # a later fragment: no upper header in it
        a.layers.append(Layer("data", "Fragment data", len(nxt), G_DATA, [("offset", f"{(frag & 0x1FFF) * 8} B")]))
        return end
    p = off + ihl
    if proto == 47:
        _gre(b, p, end, a)
    elif proto == 50:
        _esp(b, p, end, a)
    elif proto == 6:
        _tcp(b, p, end, a)
    elif proto == 17:
        _udp(b, p, end, a)
    elif end > p:
        a.layers.append(Layer("data", IP_PROTOS.get(proto, f"IP proto {proto}"), end - p, G_DATA))
    return end


def _gre(b: bytes, p: int, end: int, a: Anatomy) -> None:
    if p + 4 > end:
        a.layers.append(Layer("data", "Data", end - p, G_DATA))
        return
    flags, ptype = struct.unpack("!HH", b[p:p + 4])
    size = 4 + 4 * sum(bool(flags & m) for m in (0x8000, 0x2000, 0x1000))
    fields = [("carries", f"0x{ptype:04x} ({GRE_TYPES.get(ptype, '?')})")]
    q = p + 4
    if flags & 0x8000:
        q += 4
    if flags & 0x2000 and q + 4 <= end:
        fields.append(("tunnel key", str(struct.unpack("!I", b[q:q + 4])[0])))
        q += 4
    if flags & 0x1000 and q + 4 <= end:
        fields.append(("sequence", str(struct.unpack("!I", b[q:q + 4])[0])))
    a.layers.append(Layer("gre", "GRE + key" if flags & 0x2000 else "GRE", size, G_TUNNEL, fields))
    p += size
    if ptype == 0x0800:
        _ipv4(b, p, a, outer=False)
    elif end > p:
        a.layers.append(Layer("data", GRE_TYPES.get(ptype, "Data"), end - p, G_DATA if ptype != 0x2001 else G_TRANSPORT))


def _esp(b: bytes, p: int, end: int, a: Anatomy) -> None:
    a.protected, a.tunnelled = True, True
    spi, seq = struct.unpack("!II", b[p:p + 8]) if p + 8 <= end else (0, 0)
    a.layers.append(Layer("esp", "ESP header", 8, G_TUNNEL, [("SPI", f"0x{spi:08x}"), ("sequence", str(seq))]))
    if end > p + 8:
        a.layers.append(Layer("enc", "Encrypted (IV + GRE + inner packet + ESP trailer + ICV)", end - p - 8, G_TUNNEL,
                              [("why", "IPsec hides the GRE header and the inner packet")]))


def _tcp(b: bytes, p: int, end: int, a: Anatomy) -> None:
    if p + 20 > end:
        a.layers.append(Layer("data", "Data", end - p, G_DATA))
        return
    sport, dport, seq, ack, offf = struct.unpack("!HHIIH", b[p:p + 14])
    doff = (offf >> 12) * 4
    fl = offf & 0x01FF
    names = [n for m, n in ((0x02, "SYN"), (0x10, "ACK"), (0x08, "PSH"), (0x01, "FIN"), (0x04, "RST")) if fl & m]
    fields = [("ports", f"{sport} → {dport}"), ("flags", " ".join(names) or "-"), ("seq", str(seq))]
    o = p + 20
    while o < p + doff and o < end:                 # options: find MSS (kind 2, len 4)
        kind = b[o]
        if kind == 0:
            break
        if kind == 1:
            o += 1
            continue
        if o + 1 >= end:
            break
        ln = b[o + 1]
        if kind == 2 and ln == 4 and o + 4 <= end:
            a.syn_mss = struct.unpack("!H", b[o + 2:o + 4])[0]
            fields.append(("MSS option", f"{a.syn_mss} B"))
        o += max(ln, 2)
    a.layers.append(Layer("tcp", "TCP", doff, G_TRANSPORT, fields))
    data = max(0, end - p - doff)
    a.tcp_data = data
    if data:
        app = "BGP" if 179 in (sport, dport) else ("SSH" if 22 in (sport, dport) else
                                                   "Telnet" if 23 in (sport, dport) else "Data")
        a.layers.append(Layer("data", app, data, G_DATA))


def _udp(b: bytes, p: int, end: int, a: Anatomy) -> None:
    if p + 8 > end:
        a.layers.append(Layer("data", "Data", end - p, G_DATA))
        return
    sport, dport = struct.unpack("!HH", b[p:p + 4])
    nat_t = 4500 in (sport, dport)
    a.layers.append(Layer("udp", "UDP (NAT-T)" if nat_t else "UDP", 8,
                          G_TUNNEL if nat_t else G_TRANSPORT, [("ports", f"{sport} → {dport}")]))
    p += 8
    if nat_t and end - p >= 4 and b[p:p + 4] != b"\x00\x00\x00\x00":
        _esp(b, p, end, a)
    elif end > p:
        app = "ISAKMP / IKE" if 500 in (sport, dport) or nat_t else ("RIP" if 520 in (sport, dport) else "Data")
        a.layers.append(Layer("data", app, end - p, G_TUNNEL if app.startswith("ISAKMP") else G_DATA))


# ------------------------------------------------------------------------------------------- model
def model(s: TunnelSettings) -> Anatomy:
    """The biggest TCP segment through the tunnel: MSS bytes of data, full inner packet, GRE, outer IP."""
    data = max(0, s.mss)
    inner = data + 40
    gre = 8 if s.key else 4
    layers = [Layer("eth", "Ethernet", 14, G_WIRE), Layer("ip", "Outer IPv4", 20, G_UNDERLAY,
                                                          [("source", "hub / spoke NBMA (public) address"),
                                                           ("protocol", "50 (ESP)" if s.ipsec else "47 (GRE)")])]
    if s.ipsec:
        # transport mode, AES-CBC (16 B IV, 16 B blocks) + HMAC-SHA (12 B ICV): pad GRE+inner+2 to 16 B
        enc = gre + inner + 2
        pad = (-enc) % 16
        layers.append(Layer("esp", "ESP header + IV", 8 + 16, G_TUNNEL, [("cipher", "AES-CBC (example)")], approx=True))
    layers.append(Layer("gre", "GRE + key" if s.key else "GRE", gre, G_TUNNEL,
                        [("carries", "0x0800 (IPv4)")] + ([("tunnel key", "present: +4 B ('tunnel key N')")] if s.key else [])))
    layers += [Layer("ip", "Inner IPv4", 20, G_INNER, [("source", "host / loopback behind the router"),
                                                       ("total length", f"{inner} B")]),
               Layer("tcp", "TCP", 20, G_TRANSPORT, [("MSS", f"{s.mss} (ip tcp adjust-mss)")]),
               Layer("data", "Data", data, G_DATA)]
    outer = 20 + gre + inner
    if s.ipsec:
        layers.append(Layer("esptr", "ESP trailer + ICV", pad + 2 + 12, G_TUNNEL,
                            [("padding", f"{pad} B"), ("ICV", "12 B (HMAC-SHA)")], approx=True))
        outer = 20 + 24 + gre + inner + pad + 2 + 12
    return Anatomy(layers, 14 + outer, f"Full-size TCP segment · ip mtu {s.mtu} · adjust-mss {s.mss}", model=True,
                   inner_ip=inner, outer_ip=outer, tcp_data=data, tunnelled=True, protected=s.ipsec)


# ------------------------------------------------------------------------------------------- check
@dataclass
class Check:
    ok: bool | None              # None = information only
    text: str


def checks(a: Anatomy, s: TunnelSettings) -> list[Check]:
    """What the sizes mean for ip mtu / adjust-mss / the physical 1500."""
    out = []
    if a.tcp_data is not None and (a.tcp_data or a.model):
        out.append(Check(a.tcp_data <= s.mss, f"TCP data {a.tcp_data} B "
                         + (f"≤ adjust-mss {s.mss}" if a.tcp_data <= s.mss else f"> adjust-mss {s.mss}: "
                            "this segment was sent before the MSS was clamped, or by a host the router does not clamp")))
    if a.syn_mss is not None:
        out.append(Check(a.syn_mss <= s.mss, f"the SYN offers MSS {a.syn_mss} B"
                         + (" - already clamped" if a.syn_mss <= s.mss else
                            f"; the router rewrites it to {s.mss} as it enters the tunnel")))
    if a.inner_ip is not None and a.tunnelled and not a.protected:
        fits = a.inner_ip <= s.mtu
        out.append(Check(fits, f"inner packet {a.inner_ip} B " + (f"≤ ip mtu {s.mtu}: no fragmentation" if fits else
                                                                   f"> ip mtu {s.mtu}: fragmented before GRE "
                                                                   "(or dropped with DF)")))
    if a.outer_ip is not None:
        fits = a.outer_ip <= PHYSICAL_MTU
        out.append(Check(fits, f"on the wire {a.outer_ip} B of IP " + (f"≤ {PHYSICAL_MTU} physical MTU" if fits else
                                                                       f"> {PHYSICAL_MTU}: the outer packet fragments")))
    if a.model:
        gre = 8 if s.key else 4
        out.append(Check(None, f"{s.mss} data + 20 TCP + 20 IP = {s.mss + 40} "
                         + ("= ip mtu" if s.mss + 40 == s.mtu else f"(ip mtu {s.mtu})")
                         + f"; + {gre} GRE + 20 outer IP = {s.mss + 60 + gre}"
                         + (f"; + ESP ≈{(a.outer_ip or 0) - (s.mss + 60 + gre)} = {a.outer_ip}" if s.ipsec else "")))
        out.append(Check(None, f"spare room under {PHYSICAL_MTU}: {PHYSICAL_MTU - (a.outer_ip or 0)} B"
                         + (" - that is what IPsec / NAT-T needs" if not s.ipsec else "")))
    elif a.protected:
        out.append(Check(None, "IPsec encrypts GRE and the inner packet: only the sizes are visible"))
    elif not a.tunnelled:
        out.append(Check(None, "not tunnelled: this packet crosses the cable as it is (no GRE / IPsec around it)"))
    return out


# ------------------------------------------------------------------------------------------ config
_IF_RE = re.compile(r"^interface\s+(Tunnel\S+)", re.I)


def tunnel_settings(configs: list[tuple[str, str | None]]) -> TunnelSettings:
    """``ip mtu`` / ``ip tcp adjust-mss`` / ``tunnel key`` / ``tunnel protection`` from the first Tunnel interface
    in the routers' running-configs ([(label, config text)]); the usual 1400 / 1360 when none is read."""
    for label, cfg in configs:
        if not cfg:
            continue
        cur, got = None, {}
        for line in cfg.splitlines():
            m = _IF_RE.match(line.strip()) if not line.startswith(" ") else None
            if m:
                if cur and got:
                    break
                cur, got = m.group(1), {}
                continue
            if not line.startswith(" "):
                if cur and got:
                    break
                cur = None
                continue
            if cur is None:
                continue
            s = line.strip()
            if (m := re.match(r"ip mtu (\d+)", s)):
                got["mtu"] = int(m.group(1))
            elif (m := re.match(r"ip tcp adjust-mss (\d+)", s)):
                got["mss"] = int(m.group(1))
            elif s.startswith("tunnel key"):
                got["key"] = True
            elif s.startswith("tunnel protection"):
                got["ipsec"] = True
            elif s.startswith("tunnel mode"):
                got.setdefault("key", False)
        if cur and got:
            return TunnelSettings(got.get("mtu", DEFAULT_MTU), got.get("mss", DEFAULT_MSS), bool(got.get("key")),
                                  bool(got.get("ipsec")), f"{label} {cur}")
    return TunnelSettings()
