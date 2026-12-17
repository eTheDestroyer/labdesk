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
    raw: bytes = b""             # the header bytes as captured (header_grid reads every field from them)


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
                                                           ("type", f"0x{etype:04x}")], raw=frame[0:14]))
    off = 14
    if etype == 0x8100 and len(frame) >= 18:
        vid = struct.unpack("!H", frame[14:16])[0] & 0x0FFF
        etype = struct.unpack("!H", frame[16:18])[0]
        a.layers.append(Layer("vlan", "802.1Q", 4, G_WIRE, [("VLAN", str(vid))], raw=frame[12:16]))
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
        ("total length", f"{total} B"), ("TTL", str(ttl)), ("ID", str(ident)), ("flags", flags.strip() or "-")],
        raw=b[off:off + ihl]))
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
    a.layers.append(Layer("gre", "GRE + key" if flags & 0x2000 else "GRE", size, G_TUNNEL, fields, raw=b[p:p + size]))
    p += size
    if ptype == 0x0800:
        _ipv4(b, p, a, outer=False)
    elif end > p:
        a.layers.append(Layer("data", GRE_TYPES.get(ptype, "Data"), end - p, G_DATA if ptype != 0x2001 else G_TRANSPORT))


def _esp(b: bytes, p: int, end: int, a: Anatomy) -> None:
    a.protected, a.tunnelled = True, True
    spi, seq = struct.unpack("!II", b[p:p + 8]) if p + 8 <= end else (0, 0)
    a.layers.append(Layer("esp", "ESP header", 8, G_TUNNEL, [("SPI", f"0x{spi:08x}"), ("sequence", str(seq))],
                          raw=b[p:p + 8]))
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
    a.layers.append(Layer("tcp", "TCP", doff, G_TRANSPORT, fields, raw=b[p:p + doff]))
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
                          G_TUNNEL if nat_t else G_TRANSPORT, [("ports", f"{sport} → {dport}")], raw=b[p:p + 8]))
    p += 8
    if nat_t and end - p >= 4 and b[p:p + 4] != b"\x00\x00\x00\x00":
        _esp(b, p, end, a)
    elif end > p:
        app = "ISAKMP / IKE" if 500 in (sport, dport) or nat_t else ("RIP" if 520 in (sport, dport) else "Data")
        a.layers.append(Layer("data", app, end - p, G_TUNNEL if app.startswith("ISAKMP") else G_DATA))


# ------------------------------------------------------------------------------------------ endpoints
@dataclass
class Endpoint:
    """One router's ends of the tunnel: its tunnel (overlay) address and its NBMA (underlay / public) address."""
    label: str
    tunnel_ip: str | None = None
    nbma: str | None = None
    iface: str = ""              # Tu0
    source_if: str = ""          # Gi0/0 (tunnel source)

    def text(self, which: str) -> str:
        ip = self.nbma if which == "outer" else self.tunnel_ip
        where = self.source_if if which == "outer" else self.iface
        return f"{ip or '?'} ({self.label}{' ' + where if where else ''})"


def _tunnel_block(cfg: str | None) -> tuple[str, list[str]]:
    name, lines = "", []
    for line in (cfg or "").splitlines():
        if not line.startswith(" "):
            if name:
                break
            m = _IF_RE.match(line.strip())
            name = m.group(1) if m else ""
        elif name:
            lines.append(line.strip())
    return name, lines


def _iface_ip(nt, name: str) -> tuple[str | None, str]:
    """(IPv4, short name) of an interface named in the config ('GigabitEthernet0/0' or 'Gi0/0')."""
    want = name.lower().replace(" ", "")
    for f in getattr(nt, "ifaces", None) or []:
        if want in ((getattr(f, "name", "") or "").lower(), (getattr(f, "short", "") or "").lower()):
            return getattr(f, "ip", None), getattr(f, "short", "") or name
    return None, name


def endpoints(ends: list[tuple[str, object]]) -> list[Endpoint]:
    """The two routers of a cable as tunnel endpoints, from their Tunnel interface, 'tunnel source' and what
    'show dmvpn' on the other end reports (tunnel address + NBMA address of each peer)."""
    out = []
    for label, nt in ends:
        ep = Endpoint(label)
        for f in getattr(nt, "ifaces", None) or []:
            if (getattr(f, "name", "") or "").lower().startswith("tunnel") and getattr(f, "ip", None):
                ep.tunnel_ip, ep.iface = f.ip, f.short
                break
        for t in getattr(nt, "dmvpn", None) or []:
            ep.iface = ep.iface or t.get("short", "")
        name, lines = _tunnel_block(getattr(nt, "config_text", None))
        if name and not ep.iface:
            ep.iface = name
        for ln in lines:
            if not ep.tunnel_ip and (m := re.match(r"ip address (\d+\.\d+\.\d+\.\d+)", ln)):
                ep.tunnel_ip = m.group(1)
            if (m := re.match(r"tunnel source (\S+)", ln)):
                src = m.group(1)
                if re.match(r"\d+\.\d+\.\d+\.\d+$", src):
                    ep.nbma = src
                else:
                    ep.nbma, ep.source_if = _iface_ip(nt, src)
        out.append(ep)
    for ep in out:                                # what the other routers' 'show dmvpn' says about this one
        for label, nt in ends:
            if label == ep.label:
                continue
            for t in getattr(nt, "dmvpn", None) or []:
                for peer in t.get("peers") or []:
                    if peer.get("name") == ep.label or (ep.tunnel_ip and peer.get("tunnel_ip") == ep.tunnel_ip):
                        ep.tunnel_ip = ep.tunnel_ip or peer.get("tunnel_ip")
                        ep.nbma = ep.nbma or peer.get("nbma")
    return out


# ------------------------------------------------------------------------------------------- model
def model(s: TunnelSettings, src: Endpoint | None = None, dst: Endpoint | None = None) -> Anatomy:
    """The biggest TCP segment through the tunnel: MSS bytes of data, full inner packet, GRE, outer IP.
    ``src`` / ``dst``: the routers it goes between (their real addresses when LabDesk has read them)."""
    data = max(0, s.mss)
    inner = data + 40
    gre = 8 if s.key else 4
    o_src = src.text("outer") if src else "hub / spoke NBMA (public) address"
    o_dst = dst.text("outer") if dst else "the other end's NBMA (public) address"
    i_src = src.text("inner") if src else "tunnel address of this router"
    i_dst = dst.text("inner") if dst else "tunnel address of the peer"
    layers = [Layer("eth", "Ethernet", 14, G_WIRE), Layer("ip", "Outer IPv4", 20, G_UNDERLAY,
                                                          [("source", o_src), ("destination", o_dst),
                                                           ("protocol", "50 (ESP)" if s.ipsec else "47 (GRE)")])]
    if s.ipsec:
        # transport mode, AES-CBC (16 B IV, 16 B blocks) + HMAC-SHA (12 B ICV): pad GRE+inner+2 to 16 B
        enc = gre + inner + 2
        pad = (-enc) % 16
        layers.append(Layer("esp", "ESP header + IV", 8 + 16, G_TUNNEL, [("cipher", "AES-CBC (example)")], approx=True))
    layers.append(Layer("gre", "GRE + key" if s.key else "GRE", gre, G_TUNNEL,
                        [("carries", "0x0800 (IPv4)")] + ([("tunnel key", "present: +4 B ('tunnel key N')")] if s.key else [])))
    layers += [Layer("ip", "Inner IPv4", 20, G_INNER, [("source", i_src), ("destination", i_dst),
                                                       ("protocol", "6 (TCP)"), ("total length", f"{inner} B")]),
               Layer("tcp", "TCP", 20, G_TRANSPORT, [("MSS", f"{s.mss} (ip tcp adjust-mss)")]),
               Layer("data", "Data", data, G_DATA)]
    outer = 20 + gre + inner
    if s.ipsec:
        layers.append(Layer("esptr", "ESP trailer + ICV", pad + 2 + 12, G_TUNNEL,
                            [("padding", f"{pad} B"), ("ICV", "12 B (HMAC-SHA)")], approx=True))
        outer = 20 + 24 + gre + inner + pad + 2 + 12
    layers[1].fields.append(("total length", f"{outer} B"))
    return Anatomy(layers, 14 + outer, f"Full-size TCP segment · ip mtu {s.mtu} · adjust-mss {s.mss}", model=True,
                   inner_ip=inner, outer_ip=outer, tcp_data=data, tunnelled=True, protected=s.ipsec)


# ------------------------------------------------------------------------------------------ grid
Cell = tuple  # (LABEL, value, bits[, real bits]) - drawn 'bits' wide in a 32-bit row; 'real bits' when the field
#               is longer than the space it is drawn in (a 48-bit MAC on one row, a 128-bit IV)


def cell_bits(c: Cell) -> int:
    """The field's real size in bits."""
    return c[3] if len(c) > 3 else c[2]


def _flags_word(fl: int) -> str:
    return " ".join(n for m, n in ((0x02, "SYN"), (0x10, "ACK"), (0x08, "PSH"), (0x01, "FIN"), (0x04, "RST"),
                                   (0x20, "URG")) if fl & m) or "-"


def header_grid(lay: Layer) -> list[list[Cell]]:
    """The header as rows of 32 bits (field name, value, width in bits) - captured bytes when there are,
    otherwise the model's values.  [] for data / encrypted / padding (drawn as one block)."""
    f, r = dict(lay.fields), lay.raw
    if lay.key == "ip":
        if len(r) >= 20:
            vihl, tos, total, ident, frag, ttl, proto, csum = struct.unpack("!BBHHHBBH", r[:12])
            src, dst = _ip(r[12:16]), _ip(r[16:20])
        else:
            vihl, tos, ident, frag, csum = 0x45, 0, None, 0x4000, None
            total = int(re.sub(r"\D", "", f.get("total length", "")) or (20 + lay.size))
            proto = int((f.get("protocol") or "47").split()[0])
            ttl, src, dst = 255, f.get("source", "?"), f.get("destination", "?")
        flags = " ".join(n for m, n in ((0x4000, "DF"), (0x2000, "MF")) if frag & m) or "0"
        rows = [[("VERSION", str(vihl >> 4), 4), ("HEADER LENGTH", f"{vihl & 15} × 4 = {(vihl & 15) * 4} B", 4),
                 ("TYPE OF SERVICE", f"0x{tos:02x}", 8), ("TOTAL LENGTH", f"{total} B", 16)],
                [("IDENTIFICATION", str(ident) if ident is not None else "set per packet", 16), ("FLAGS", flags, 3),
                 ("FRAGMENT OFFSET", str((frag & 0x1FFF) * 8), 13)],
                [("TIME TO LIVE", str(ttl), 8), ("PROTOCOL", f"{proto} {IP_PROTOS.get(proto, '')}".strip(), 8),
                 ("HEADER CHECKSUM", f"0x{csum:04x}" if csum is not None else "computed", 16)],
                [("SOURCE IP ADDRESS", src, 32)], [("DESTINATION IP ADDRESS", dst, 32)]]
        if len(r) > 20:
            rows.append([("OPTIONS", f"{len(r) - 20} B", 32, (len(r) - 20) * 8)])
        return rows
    if lay.key == "gre":
        if len(r) >= 4:
            fl, ptype = struct.unpack("!HH", r[:4])
        else:
            fl, ptype = (0x2000 if "tunnel key" in f else 0), 0x0800
        bits = "".join(n for m, n in ((0x8000, "C"), (0x2000, "K"), (0x1000, "S")) if fl & m) or "none"
        rows = [[("FLAGS (C K S)", bits, 13), ("VERSION", str(fl & 7), 3),
                 ("PROTOCOL TYPE", f"0x{ptype:04x} {GRE_TYPES.get(ptype, '')}".strip(), 16)]]
        q = 4
        for m, name in ((0x8000, "CHECKSUM"), (0x2000, "KEY"), (0x1000, "SEQUENCE NUMBER")):
            if fl & m:
                val = str(struct.unpack("!I", r[q:q + 4])[0]) if len(r) >= q + 4 else \
                    ("tunnel key N (same on every router of the cloud)" if name == "KEY" else "-")
                rows.append([(name, val, 32)])
                q += 4
        return rows
    if lay.key == "tcp":
        if len(r) >= 20:
            sport, dport, seq, ack, offf, win, csum, urg = struct.unpack("!HHIIHHHH", r[:20])
            fl = offf & 0x01FF
            rows = [[("SOURCE PORT", str(sport), 16), ("DESTINATION PORT", str(dport), 16)],
                    [("SEQUENCE NUMBER", str(seq), 32)], [("ACKNOWLEDGMENT NUMBER", str(ack), 32)],
                    [("DATA OFFSET", f"{offf >> 12} × 4 = {(offf >> 12) * 4} B", 4), ("FLAGS", _flags_word(fl), 12),
                     ("WINDOW", str(win), 16)],
                    [("CHECKSUM", f"0x{csum:04x}", 16), ("URGENT POINTER", str(urg), 16)]]
            if len(r) > 20:
                rows.append([("OPTIONS", f.get("MSS option", f"{len(r) - 20} B"), 32, (len(r) - 20) * 8)])
            return rows
        return [[("SOURCE PORT", "client port", 16), ("DESTINATION PORT", "server port", 16)],
                [("SEQUENCE NUMBER", "-", 32)], [("ACKNOWLEDGMENT NUMBER", "-", 32)],
                [("DATA OFFSET", "5 × 4 = 20 B", 4), ("FLAGS", "ACK PSH", 12), ("WINDOW", "-", 16)],
                [("CHECKSUM", "computed", 16), ("URGENT POINTER", "0", 16)],
                [("MSS (in the SYN)", f.get("MSS", "-"), 32)]]
    if lay.key == "udp" and len(r) >= 8:
        sport, dport, ln, csum = struct.unpack("!HHHH", r[:8])
        return [[("SOURCE PORT", str(sport), 16), ("DESTINATION PORT", str(dport), 16)],
                [("LENGTH", f"{ln} B", 16), ("CHECKSUM", f"0x{csum:04x}", 16)]]
    if lay.key == "esp":
        if len(r) >= 8:
            spi, seq = struct.unpack("!II", r[:8])
            return [[("SECURITY PARAMETERS INDEX (SPI)", f"0x{spi:08x}", 32)], [("SEQUENCE NUMBER", str(seq), 32)]]
        return [[("SECURITY PARAMETERS INDEX (SPI)", "per IPsec SA", 32)], [("SEQUENCE NUMBER", "counts up", 32)],
                [("INITIALIZATION VECTOR", "16 B (AES-CBC)", 32, 128)]]
    if lay.key == "eth":
        if len(r) >= 14:
            et = struct.unpack("!H", r[12:14])[0]
            dmac, smac = _mac(r[0:6]), _mac(r[6:12])
        else:
            et, dmac, smac = 0x0800, "next hop's MAC", "this router's MAC"
        names = {0x0800: "IPv4", 0x0806: "ARP", 0x86DD: "IPv6", 0x8100: "802.1Q"}
        return [[("DESTINATION MAC", dmac, 32, 48)], [("SOURCE MAC", smac, 32, 48)],
                [("ETHERTYPE", f"0x{et:04x} {names.get(et, '')}".strip(), 32, 16)]]
    if lay.key == "vlan" and len(r) >= 4:
        tci = struct.unpack("!H", r[2:4])[0]
        return [[("TPID", "0x8100", 16), ("PRIORITY", str(tci >> 13), 3), ("DEI", str((tci >> 12) & 1), 1),
                 ("VLAN ID", str(tci & 0x0FFF), 12)]]
    return []



# ------------------------------------------------------------------------------------------ hover help
HEADER_REFS = {"eth": "IEEE 802.3", "vlan": "IEEE 802.1Q", "ip": "RFC 791", "gre": "RFC 2784 + RFC 2890 (key)",
               "esp": "RFC 4303", "tcp": "RFC 9293", "udp": "RFC 768 (NAT-T: RFC 3948)"}

FIELD_HELP = {
    ("eth", "DESTINATION MAC"): "The MAC of the next box on this cable (the next router), not the final one.",
    ("eth", "SOURCE MAC"): "The MAC of the router sending on this cable.",
    ("eth", "ETHERTYPE"): "What comes next: 0x0800 means an IPv4 packet follows.",
    ("vlan", "TPID"): "0x8100 marks this as a VLAN tag.",
    ("vlan", "PRIORITY"): "Quality-of-service class of the frame (0-7).",
    ("vlan", "DEI"): "1 = may be dropped first when the link is congested.",
    ("vlan", "VLAN ID"): "Which VLAN the frame belongs to.",
    ("ip", "VERSION"): "4 = IPv4.",
    ("ip", "HEADER LENGTH"): "Size of this IP header, counted in 4-byte words (5 = 20 bytes, no options).",
    ("ip", "TYPE OF SERVICE"): "Priority marking (DSCP) for QoS. 0 = normal.",
    ("ip", "TOTAL LENGTH"): "Size of the whole IP packet: this header plus everything inside it.",
    ("ip", "IDENTIFICATION"): "A number per packet, so the pieces can be put back together if it gets fragmented.",
    ("ip", "FLAGS"): "DF = Don't Fragment: too big means dropped, not cut. MF = more fragments follow.",
    ("ip", "FRAGMENT OFFSET"): "Where this piece goes in the original packet. 0 = first (or only) piece.",
    ("ip", "TIME TO LIVE"): "Hop counter: every router takes 1 off; at 0 the packet is dropped (stops loops).",
    ("ip", "PROTOCOL"): "What is inside this IP packet: 6 = TCP, 17 = UDP, 47 = GRE, 50 = ESP.",
    ("ip", "HEADER CHECKSUM"): "Error check of this header only. Every router recomputes it (TTL changes).",
    ("ip", "OPTIONS"): "Rare extra settings; they make the header longer than 20 bytes.",
    ("gre", "FLAGS (C K S)"): "Which optional fields follow: C = checksum, K = key, S = sequence number.",
    ("gre", "VERSION"): "Always 0 for GRE.",
    ("gre", "PROTOCOL TYPE"): "What GRE carries: 0x0800 = an IPv4 packet (the inner packet).",
    ("gre", "CHECKSUM"): "Optional error check of the GRE header and its payload.",
    ("gre", "KEY"): "The 'tunnel key' number. It must match on every router of the DMVPN cloud, "
                    "or the packet is ignored.",
    ("gre", "SEQUENCE NUMBER"): "Optional counter to keep packets in order.",
    ("esp", "SECURITY PARAMETERS INDEX (SPI)"): "Which IPsec tunnel (security association) decrypts this packet.",
    ("esp", "SEQUENCE NUMBER"): "Counts up with every packet - stops replayed packets.",
    ("esp", "INITIALIZATION VECTOR"): "Random start value for the encryption, sent in the clear.",
    ("tcp", "SOURCE PORT"): "The sender's port - which program or session sent it.",
    ("tcp", "DESTINATION PORT"): "The receiver's port - which service gets it (179 = BGP, 22 = SSH, 23 = Telnet).",
    ("tcp", "SEQUENCE NUMBER"): "Position of this data in the byte stream, so it arrives in order.",
    ("tcp", "ACKNOWLEDGMENT NUMBER"): "The next byte the sender expects back - confirms what arrived.",
    ("tcp", "DATA OFFSET"): "Size of this TCP header in 4-byte words (5 = 20 bytes, no options).",
    ("tcp", "FLAGS"): "SYN opens, ACK confirms, PSH delivers now, FIN closes, RST aborts.",
    ("tcp", "WINDOW"): "How many more bytes the receiver can accept right now.",
    ("tcp", "CHECKSUM"): "Error check of the TCP header and its data.",
    ("tcp", "URGENT POINTER"): "Almost never used - 0.",
    ("tcp", "OPTIONS"): "Extra settings, sent mostly in the SYN. MSS = the biggest data per segment.",
    ("tcp", "MSS (in the SYN)"): "Biggest TCP data per packet. The tunnel rewrites it to adjust-mss in the SYN, "
                                 "so the packet fits the tunnel without fragmenting.",
    ("udp", "SOURCE PORT"): "The sender's port (4500 = IPsec through NAT).",
    ("udp", "DESTINATION PORT"): "The receiver's port (500 = IKE, 4500 = IPsec through NAT).",
    ("udp", "LENGTH"): "Size of the UDP header plus its data.",
    ("udp", "CHECKSUM"): "Error check of the UDP header and data (0 = not used).",
}

_IP_WHO = {
    G_UNDERLAY: ("The sending router's real address on the cable - its tunnel source (NBMA address).",
                 "The other router's real address on the cable - the tunnel's far end (NBMA address)."),
    G_INNER: ("Who really sent the packet - kept the same all the way through the tunnel.",
              "Who the packet is really for - kept the same all the way through the tunnel."),
}

_BLOCK_HELP = {"data": "What the packet carries: the payload the headers deliver.",
               "enc": "Encrypted by IPsec - nobody on the cable can read what is inside.",
               "esptr": "ESP padding + pad length + next header + the integrity check (ICV).",
               "pad": "Zeros added so the Ethernet frame reaches the 60-byte minimum."}


_IP_TOTAL = {G_UNDERLAY: " On the cable it must stay at most 1500 (the interface MTU).",
             G_INNER: " This is the number the tunnel's ip mtu is checked against."}


def header_ref(lay: Layer) -> str:
    """The standard that defines this header ('' for data)."""
    return HEADER_REFS.get(lay.key, "")


def field_help(lay: Layer, label: str) -> str:
    """One plain sentence: what this field of this header is for."""
    if lay.key == "ip" and label in ("SOURCE IP ADDRESS", "DESTINATION IP ADDRESS") and lay.group in _IP_WHO:
        return _IP_WHO[lay.group][label.startswith("DEST")]
    if (lay.key, label) in FIELD_HELP:
        extra = _IP_TOTAL.get(lay.group, "") if (lay.key, label) == ("ip", "TOTAL LENGTH") else ""
        return FIELD_HELP[(lay.key, label)] + extra
    return _BLOCK_HELP.get(lay.key, "")


def where(offset: int, bits: int) -> str:
    """'Bits 16-31 (bytes 2-3) of the header' for a field starting at bit ``offset``."""
    last = offset + bits - 1
    out = f"Bit {offset}" if bits == 1 else f"Bits {offset}-{last}"
    if offset % 8 == 0 and bits % 8 == 0:
        a, b = offset // 8, last // 8
        out += f" (byte {a})" if a == b else f" (bytes {a}-{b})"
    return out + " of the header"


def cell_offsets(rows: list[list[Cell]]) -> list[list[int]]:
    """The bit where each cell starts, counted from the start of the header."""
    out, o = [], 0
    for row in rows:
        out.append([])
        for c in row:
            out[-1].append(o)
            o += cell_bits(c)
    return out

def addresses(a: Anatomy) -> list[tuple[str, str, str, str]]:
    """[(which, group, source, destination)] of the IP headers in ``a``, outer first."""
    out = []
    for lay in a.layers:
        if lay.key != "ip":
            continue
        f = dict(lay.fields)
        which = {"Outer IPv4": "Outer (underlay)", "Inner IPv4": "Inner (in the tunnel)"}.get(lay.title, "IP")
        out.append((which, lay.group, f.get("source", "?"), f.get("destination", "?")))
    return out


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


def verdict(a: Anatomy, s: TunnelSettings) -> tuple[bool | None, str, str]:
    """The one answer the window shows: (ok, headline, why) - fits the tunnel or not, in plain words."""
    if a.protected:
        return None, "Encrypted with IPsec", "The inside of this packet is hidden - only its size can be seen."
    if not a.tunnelled:
        return None, "Not inside the tunnel", "This packet travels the cable as it is (no GRE around it)."
    inner, outer = a.inner_ip or 0, a.outer_ip or 0
    tunnel_hdrs = outer - inner
    if inner > s.mtu:
        return False, f"Too big for the tunnel: {inner} bytes (limit {s.mtu})", \
            f"ip mtu is {s.mtu}, so the router has to cut this packet in pieces (fragment) or drop it."
    if outer > PHYSICAL_MTU:
        return False, f"Too big for the cable: {outer} bytes (limit {PHYSICAL_MTU})", \
            f"The tunnel adds {tunnel_hdrs} bytes - lower ip mtu so that {s.mtu} + {tunnel_hdrs} ≤ {PHYSICAL_MTU}."
    if a.tcp_data is not None and a.tcp_data > s.mss:
        return False, f"More TCP data than adjust-mss allows: {a.tcp_data} bytes (limit {s.mss})", \
            "The sender did not get the clamped MSS - check 'ip tcp adjust-mss' on the tunnel."
    if a.tcp_data is not None and a.tcp_data:
        why = (f"{a.tcp_data} data + 40 headers = {inner} (limit {s.mtu})  →  + {tunnel_hdrs} tunnel = "
               f"{outer} on the cable (max {PHYSICAL_MTU})")
    else:
        why = f"{inner} inside + {tunnel_hdrs} tunnel = {outer} on the cable (max {PHYSICAL_MTU})"
    return True, f"Fits - no fragmentation", why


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
