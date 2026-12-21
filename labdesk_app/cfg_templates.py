"""Configuration templates: pick routers, fill a few fields, get the config for each router (Cisco IOS lines or
Junos ``set``/``delete`` lines) plus the lines that take it out again.

Pure: no UI, no device access.  The lab is described by ``Router`` (from the live probe facts: interfaces with
their addresses, loopback, BGP AS, OSPF, the redacted running-config) and ``Wire`` (a cable between two
routers).  ``collect(view, facts)`` builds both from LabDesk's view and facts.

Templates (``TEMPLATES``): BGP (iBGP over loopbacks / eBGP over the cables), VRRP (one cable between two
routers, optionally widening a /30 to /29 to make room for the virtual address), DMVPN (Cisco only: hub +
spokes, phase 2/3, optional EIGRP over the tunnel) and SLA (IOS IP SLA + track; Junos RPM probe).

``render(template_id, params, routers, wires)`` -> ``Result``: one ``RouterPlan`` per selected router, the
problems that block applying (``errors``) and the things to know (``warnings``).  Nothing here guesses
silently: a value it chose for you (a free tunnel number, a virtual address) is named in the notes.
"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field

CISCO, JUNIPER = "cisco", "juniper"
VENDORS = (CISCO, JUNIPER)


# ------------------------------------------------------------------------------------------------ lab model

@dataclass
class Iface:
    name: str                 # device name: GigabitEthernet0/3, ge-0/0/0.0, Loopback0, lo0.0
    short: str                # Gi0/3, ge-0/0/0.0
    ip: str | None = None
    plen: int | None = None
    up: bool = True

    @property
    def net(self) -> ipaddress.IPv4Network | None:
        if not self.ip or self.plen is None:
            return None
        return ipaddress.ip_interface(f"{self.ip}/{self.plen}").network

    @property
    def loopback(self) -> bool:
        return self.name.lower().startswith(("loopback", "lo0"))


@dataclass
class Router:
    key: str
    label: str
    vendor: str
    ifaces: list[Iface] = field(default_factory=list)
    loopback: str | None = None
    bgp_as: int | None = None
    igp: bool = False                       # OSPF/EIGRP seen (loopbacks reachable for iBGP)
    config: str = ""                        # redacted running-config (IOS) / display set (Junos)

    def iface(self, name: str) -> Iface | None:
        n = _norm(name)
        return next((i for i in self.ifaces if _norm(i.name) == n or _norm(i.short) == n), None)

    def used_numbers(self, kind: str) -> set[int]:
        pat = {"tunnel": r"^interface Tunnel(\d+)", "sla": r"^ip sla (\d+)\s*$", "track": r"^track (\d+) ",
               "rpm": r"services rpm probe LD-SLA-(\d+) "}[kind]
        return {int(m) for m in re.findall(pat, self.config, re.M)}

    @property
    def nets(self) -> list[ipaddress.IPv4Network]:
        return [i.net for i in self.ifaces if i.net is not None]


@dataclass
class Wire:
    a: str                    # router key
    a_if: str                 # interface name on a
    b: str
    b_if: str


def _norm(name: str) -> str:
    return name.strip().lower().replace("gigabitethernet", "gi").replace("loopback", "lo")


def _short(name: str) -> str:
    return re.sub(r"^GigabitEthernet", "Gi", re.sub(r"^Loopback", "Lo", name))


# --------------------------------------------------------------------------------------------- fields

@dataclass
class Field:
    id: str
    label: str
    kind: str                 # int | ip | prefix | choice | bool | router | wire | text
    default: object = None
    choices: tuple = ()
    help: str = ""
    lo: int | None = None
    hi: int | None = None
    optional: bool = False    # router / wire field: may be left at "(none)"


@dataclass
class RouterPlan:
    key: str
    label: str
    vendor: str
    lines: list[str]
    undo: list[str]
    notes: list[str] = field(default_factory=list)


@dataclass
class Result:
    plans: list[RouterPlan] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)          # plain lines shown above the per-router notes
    info_title: str = "Cables"                               # the heading of that list

    @property
    def ok(self) -> bool:
        return not self.errors and bool(self.plans)


@dataclass
class Template:
    id: str
    title: str
    fields: list[Field]
    vendors: tuple = VENDORS
    blurb: str = ""
    alt: str = ""             # Cisco-only template: what a Juniper router uses instead


# Cisco-proprietary protocols: Junos has none of them.  keyword -> (name, what Junos uses instead)
PROPRIETARY: dict[str, tuple[str, str]] = {
    "eigrp": ("EIGRP", "OSPF or BGP"),
    "hsrp": ("HSRP", "VRRP"),
    "glbp": ("GLBP", "VRRP"),
    "nhrp": ("DMVPN (NHRP)", "GRE / IPsec tunnels with OSPF or BGP"),
    "dmvpn": ("DMVPN", "GRE / IPsec tunnels with OSPF or BGP"),
    "cdp": ("CDP", "LLDP"),
    "vtp": ("VTP", "the VLANs set on each switch"),
    "pagp": ("PAgP", "LACP"),
}
_IOS_HSRP = re.compile(r"^\s*(no\s+)?standby\s+(\d+|version)\b", re.I)


def proprietary_in(lines) -> list[tuple[str, str]]:
    """The Cisco-proprietary protocols named in ``lines`` (Junos set lines or IOS lines typed by hand), as
    [(name, what Junos uses instead)].  Quoted text and descriptions are not looked at."""
    found: list[tuple[str, str]] = []
    for line in lines:
        bare = re.sub(r'"[^"]*"', "", line)
        bare = re.split(r"\b(?:description|annotate)\b", bare, maxsplit=1, flags=re.I)[0]
        hits = [PROPRIETARY[t] for t in re.findall(r"[a-z0-9]+", bare.lower()) if t in PROPRIETARY]
        if _IOS_HSRP.match(bare):
            hits.append(PROPRIETARY["hsrp"])
        for h in hits:
            if h not in found:
                found.append(h)
    return found


# Junos-only features / Junos syntax typed for a Cisco router.  keyword -> (name, the IOS equivalent)
JUNOS_ONLY: dict[str, tuple[str, str]] = {
    "virtual-chassis": ("Virtual Chassis (VCCP, Juniper proprietary)",
                        "nothing on an IOS router (StackWise on Catalyst switches)"),
    "rpm": ("RPM probes", "IP SLA (the SLA tab)"),
    "routing-instances": ("routing instances", "VRFs (vrf definition)"),
    "firewall": ("firewall filters", "ACLs (the ACL tab)"),
    "policy-options": ("policy statements", "route-maps and prefix-lists"),
}
_JUNOS_SYNTAX = re.compile(r"^(set|delete|insert|edit|activate|deactivate|annotate|commit|rollback)\b|"
                           r"^\s*[a-z][\w-]*(\s+[\w./-]+)*\s*\{\s*$")


def junos_in(lines) -> list[tuple[str, str]]:
    """Junos configuration in ``lines`` meant for a Cisco router: [(what, the IOS equivalent)].  Only
    unindented set/delete/... lines and 'name {' blocks count: an indented ' set ...' is IOS route-map syntax."""
    found: list[tuple[str, str]] = []
    for line in lines:
        bare = re.sub(r'"[^"]*"', "", line.rstrip())
        if not _JUNOS_SYNTAX.match(bare):
            continue
        toks = set(re.findall(r"[a-z0-9-]+", bare.lower()))
        hits = [JUNOS_ONLY[k] for k in JUNOS_ONLY if k in toks] or \
            [("Junos configuration (set / delete / { } lines)", "the IOS commands")]
        for h in hits:
            if h not in found:
                found.append(h)
    return found


def junos_text(found: list[tuple[str, str]], who: str = "Cisco") -> str:
    return "; ".join(f"{n}: Junos only, {who} uses {alt}" for n, alt in found)


def proprietary_text(found: list[tuple[str, str]], who: str = "Juniper") -> str:
    return "; ".join(f"{n} is Cisco proprietary: {who} can't run it (use {alt})" for n, alt in found)


TEMPLATES: dict[str, Template] = {
    "p2p": Template("p2p", "P2P", [
        Field("pattern", "Addresses", "choice", "xy.xy",
              choices=(("xy.xy", "10.XY.XY.0 - both router numbers in octets 2 and 3 (R1-R2 = 10.12.12.0)"),
                       ("0.xy", "10.0.XY.0 - both router numbers in octet 3 (R1-R2 = 10.0.12.0)"))),
        Field("order", "Number order", "choice", "drawn",
              choices=(("drawn", "As each cable is drawn (R1 to R2 = 12, R6 to R5 = 65)"),
                       ("low", "Lower number first (R5-R6 = 56)"),
                       ("high", "Higher number first (R5-R6 = 65)"))),
        Field("first", "First octet", "int", 10, lo=1, hi=223),
        Field("plen", "Prefix", "choice", "30", choices=(("30", "/30 (.1 and .2)"), ("31", "/31 (.0 and .1)"))),
        Field("first_gets_1", "The router whose number comes first gets .1", "bool", True,
              help="R6 to R5 (65): R6 .1, R5 .2. Off: the other way round."),
        Field("desc", "Describe the ports ('to R2')", "bool", True),
        Field("up", "Bring the ports up (no shutdown)", "bool", True),
    ], blurb="One subnet per cable, from the numbers of the two routers it joins (R1-R2 = 10.12.12.0/30, "
             "R6-R5 = 10.65.65.0/30); each end gets one address. Only cables between the ticked routers. A second "
             "cable between the same two routers takes the next /30."),
    "loopback": Template("loopback", "Loopback", [
        Field("pattern", "Address", "choice", "n.n.n.n",
              choices=(("n.n.n.n", "N.N.N.N - the router number 4 times (R1 = 1.1.1.1, R6 = 6.6.6.6)"),
                       ("10.255.255.n", "10.255.255.N (R1 = 10.255.255.1)"),
                       ("10.0.0.n", "10.0.0.N (R1 = 10.0.0.1)"),
                       ("base", "Base network below + the router number"))),
        Field("base", "Base network", "prefix", "192.168.255.0/24",
              help="Only with 'Base network + the router number': R5 gets the 5th address of it."),
        Field("number", "Loopback number (Cisco)", "int", 0, lo=0, hi=2147483647,
              help="Cisco Loopback0, Loopback1, ... Junos keeps its loopback addresses on lo0 unit 0."),
        Field("desc", "Describe it ('R1 loopback')", "bool", True),
        Field("replace", "Replace an address already on that loopback", "bool", True,
              help="Off: a router whose loopback already has another address is left as it is."),
        Field("rid", "Juniper: make it the router-id (when none is set)", "bool", True),
    ], blurb="A /32 loopback on each ticked router, from the number at the end of its name (R1 = 1.1.1.1). "
             "Cables are not needed."),
    "bgp": Template("bgp", "BGP", [
        Field("asn", "AS number", "int", 65000, lo=1, hi=4294967295,
              help="iBGP: every router uses it. eBGP: the first router uses it, the next ones +1, +2, ..."),
        Field("mode", "Peering", "choice", "ibgp", choices=(("ibgp", "iBGP: one AS, full mesh over loopbacks"),
                                                            ("ebgp", "eBGP: an AS per router, over the cables"))),
        Field("adv_lo", "Advertise the loopbacks", "bool", True),
        Field("adv_links", "Advertise the cables between them", "bool", False),
    ], blurb="Peers every selected router with every other one."),
    "vrrp": Template("vrrp", "VRRP", [
        Field("wire", "Cable", "wire", None, help="VRRP runs on one cable between two of the selected routers."),
        Field("group", "Group", "int", 1, lo=1, hi=255),
        Field("vip", "Virtual address", "ip", "", help="Empty: the first free address of the cable's subnet."),
        Field("prio", "Priority of the first router (master)", "int", 110, lo=1, hi=254),
        Field("preempt", "Preempt", "bool", True),
        Field("widen", "Widen a full /30 to /29 (both ends keep their address)", "bool", False),
    ], blurb="A shared gateway address on one cable; the first router (in the order ticked) is the master."),
    "dmvpn": Template("dmvpn", "DMVPN", [
        Field("hub", "Hub", "router", None),
        Field("tunnel", "Tunnel number", "int", None, lo=0, hi=2147483647, help="Empty: the first free from 100."),
        Field("net", "Tunnel network", "prefix", "172.16.100.0/24"),
        Field("nhrp", "NHRP network-id", "int", None, lo=1, hi=4294967295, help="Empty: the tunnel number."),
        Field("key", "Tunnel key", "int", None, lo=0, hi=4294967295, help="Empty: the tunnel number."),
        Field("phase", "Phase", "choice", "3", choices=(("2", "Phase 2 (spoke-to-spoke, no redirect)"),
                                                        ("3", "Phase 3 (redirect + shortcut)"))),
        Field("routing", "Routing over the tunnel", "choice", "eigrp",
              choices=(("none", "None"), ("eigrp", "EIGRP (tunnel + loopbacks)"))),
        Field("eigrp_as", "EIGRP AS", "int", 100, lo=1, hi=65535),
    ], vendors=(CISCO,), alt="GRE / IPsec tunnels with OSPF or BGP",
        blurb="mGRE + NHRP. Cisco IOS only (Junos has no DMVPN)."),
    "eigrp": Template("eigrp", "EIGRP", [
        Field("asn", "AS number", "int", 100, lo=1, hi=65535),
        Field("links", "Run on the cables between the ticked routers", "bool", True),
        Field("lo", "Advertise the loopbacks", "bool", True),
    ], vendors=(CISCO,), alt="OSPF or BGP",
        blurb="EIGRP on the cables between the ticked routers, exact interface addresses only. Cisco only."),
    "ospf": Template("ospf", "OSPF", [
        Field("pid", "Process id (Cisco)", "int", 1, lo=1, hi=65535),
        Field("area", "Area", "int", 0, lo=0, hi=4294967295),
        Field("links", "Run on the cables between the ticked routers", "bool", True),
        Field("lo", "Advertise the loopbacks (passive)", "bool", True),
        Field("p2p", "Cables as point-to-point (no DR election)", "bool", True),
    ], blurb="OSPF on the cables between the ticked routers, exact interface addresses only."),
    "hsrp": Template("hsrp", "HSRP", [
        Field("wire", "Cable", "wire", None, help="HSRP runs on one cable between two of the selected routers."),
        Field("version", "Version", "choice", "2", choices=(("1", "Version 1 (groups 0-255)"),
                                                            ("2", "Version 2 (groups 0-4095)"))),
        Field("group", "Group", "int", 1, lo=0, hi=4095),
        Field("vip", "Virtual address", "ip", "", help="Empty: the first free address of the cable's subnet."),
        Field("prio", "Priority of the first router (active)", "int", 110, lo=1, hi=255),
        Field("preempt", "Preempt", "bool", True),
        Field("widen", "Widen a full /30 to /29 (both ends keep their address)", "bool", False),
    ], vendors=(CISCO,), alt="VRRP",
        blurb="Cisco's shared gateway on one cable; the first router ticked is the active one."),
    "static": Template("static", "Static", [
        Field("dest", "Destination", "prefix", "", help="A network, e.g. 192.0.2.0/24 or 0.0.0.0/0 (default)."),
        Field("via", "Toward router", "router", None, optional=True,
              help="The next hop is that router's address on the cable to it (it gets no route itself)."),
        Field("nh", "Next hop address", "ip", "", help="Instead of 'Toward': one address for every ticked router. "
                                                      "Both empty: the far end of the router's one cable to "
                                                      "another ticked router."),
        Field("ad", "Distance (IOS) / preference (Junos)", "int", None, lo=1, hi=255,
              help="Empty: the default (1 / 5). Higher = a floating backup route."),
        Field("track", "Track object (IOS)", "int", None, lo=1, hi=1000,
              help="Empty: none. The number of an SLA tab track: the route goes away when the probe fails."),
    ], blurb="One static route on each ticked router."),
    "acl": Template("acl", "ACL", [
        Field("name", "Name", "text", "LD-ACL", help="Letters, digits, - and _ (Cisco named ACL / Junos filter)."),
        Field("action", "Action", "choice", "deny", choices=(("deny", "Deny"), ("permit", "Permit"))),
        Field("proto", "Protocol", "choice", "icmp", choices=(("ip", "Any IP"), ("icmp", "ICMP"), ("tcp", "TCP"),
                                                               ("udp", "UDP"))),
        Field("src", "Source", "prefix", "any", help="A network or 'any'."),
        Field("dst", "Destination", "prefix", "any", help="A network or 'any'."),
        Field("port", "Destination port (TCP/UDP)", "int", None, lo=1, hi=65535),
        Field("seq", "Rule number", "int", 10, lo=1, hi=9999),
        Field("rest", "Permit everything else", "bool", True,
              help="Off: an ACL ends with an implicit deny, so all other traffic on that interface stops."),
        Field("where", "Apply on", "choice", "none", choices=(("none", "Nowhere (just define it)"),
                                                               ("in", "The cable's ends, inbound"),
                                                               ("out", "The cable's ends, outbound"))),
        Field("wire", "Cable", "wire", None, optional=True),
    ], blurb="One rule (+ permit the rest) as a Cisco named ACL / Junos firewall filter."),
    "sla": Template("sla", "SLA", [
        Field("target", "Target address", "ip", "", help="Empty: each router pings the far end of its first cable "
                                                         "to another selected router."),
        Field("sla_id", "SLA / probe number", "int", None, lo=1, hi=2147483647, help="Empty: the first free from 10."),
        Field("freq", "Every (seconds)", "int", 10, lo=1, hi=255),
        Field("track", "Add a track object (IOS)", "bool", True),
    ], blurb="A ping probe: IOS IP SLA (+ track), Junos RPM."),
}


TEMPLATES = {k: TEMPLATES[k] for k in ("p2p", "loopback", "bgp", "ospf", "eigrp", "vrrp", "hsrp", "dmvpn", "sla",
                                        "static", "acl")}


# ----------------------------------------------------------------------------------------------- helpers

def _int(params: dict, f: Field, errors: list[str]) -> int | None:
    v = params.get(f.id, f.default)
    if v in (None, ""):
        return None
    try:
        n = int(str(v).strip())
    except ValueError:
        errors.append(f"{f.label}: {v!r} is not a whole number")
        return None
    if (f.lo is not None and n < f.lo) or (f.hi is not None and n > f.hi):
        errors.append(f"{f.label}: must be {f.lo}..{f.hi}")
        return None
    return n


def _choice(params: dict, f: Field) -> str:
    """The chosen value when it is one of the field's choices, else the field's default."""
    v = params.get(f.id, f.default)
    return v if v in {c[0] for c in f.choices} else f.default


def _ip(params: dict, fid: str, label: str, errors: list[str]) -> ipaddress.IPv4Address | None:
    v = str(params.get(fid) or "").strip()
    if not v:
        return None
    try:
        return ipaddress.IPv4Address(v)
    except ValueError:
        errors.append(f"{label}: {v!r} is not an IPv4 address")
        return None


def _mask(plen: int) -> str:
    return str(ipaddress.IPv4Network(f"0.0.0.0/{plen}").netmask)


def _junos_unit(name: str) -> tuple[str, str]:
    """ge-0/0/0.0 -> (ge-0/0/0, 0); ge-0/0/0 -> (ge-0/0/0, 0)."""
    phys, _, unit = name.partition(".")
    return phys, unit or "0"


def _wires_between(keys: list[str], wires: list[Wire]) -> list[Wire]:
    ks = set(keys)
    return [w for w in wires if w.a in ks and w.b in ks and w.a != w.b]


def wire_id(w: Wire, routers: dict[str, Router]) -> str:
    ra, rb = routers.get(w.a), routers.get(w.b)
    return f"{ra.label if ra else w.a} {_short(w.a_if)} - {rb.label if rb else w.b} {_short(w.b_if)}"


def _had(r: Router, line: str, section: str | None = None) -> bool:
    """``line`` is already in the router's config (inside ``section`` when given): Remove must leave it."""
    if not r.config:
        return False
    text = r.config
    if section is not None:
        m = re.search(rf"^{re.escape(section)}\s*\n((?:[ !].*\n?)*)", text, re.M)
        if m is None:
            return False
        text = m.group(1)
    return re.search(rf"^\s*{re.escape(line.strip())}\s*$", text, re.M) is not None


def _first_free(used: set[int], start: int) -> int:
    n = start
    while n in used:
        n += 1
    return n


# -------------------------------------------------------------------------------------------------- BGP

def _bgp(params, sel: list[Router], wires: list[Wire], res: Result) -> None:
    t = TEMPLATES["bgp"]
    f = {x.id: x for x in t.fields}
    asn = _int(params, f["asn"], res.errors)
    mode = params.get("mode", "ibgp")
    adv_lo, adv_links = bool(params.get("adv_lo", True)), bool(params.get("adv_links", False))
    if asn is None or len(sel) < 2:
        if len(sel) < 2:
            res.errors.append("BGP needs at least two routers")
        return
    keys = [r.key for r in sel]
    by = {r.key: r for r in sel}
    links = _wires_between(keys, wires)
    my_as = {r.key: (asn if mode == "ibgp" else asn + i) for i, r in enumerate(sel)}
    for r in sel:
        if r.bgp_as is not None and r.bgp_as != my_as[r.key]:
            res.errors.append(f"{r.label} already runs BGP AS {r.bgp_as} (a router runs one BGP AS); "
                              f"use AS {r.bgp_as} or remove that BGP first")
    link_nets: dict[str, list[ipaddress.IPv4Network]] = {r.key: [] for r in sel}
    for w in links:
        ia, ib = by[w.a].iface(w.a_if), by[w.b].iface(w.b_if)
        for k, i in ((w.a, ia), (w.b, ib)):
            if i is not None and i.net is not None and i.net not in link_nets[k]:
                link_nets[k].append(i.net)
    peers: dict[str, list[tuple[str, int, bool]]] = {r.key: [] for r in sel}      # (peer ip, peer as, ibgp)
    if mode == "ibgp":
        missing = [r.label for r in sel if not r.loopback]
        if missing:
            res.errors.append(f"iBGP peers over loopbacks: no loopback address read on {', '.join(missing)}")
            return
        for r in sel:
            peers[r.key] = [(o.loopback, asn, True) for o in sel if o.key != r.key]
        if not all(r.igp for r in sel):
            res.warnings.append("iBGP over loopbacks needs a route to every loopback (OSPF/EIGRP or static); "
                                f"no IGP seen on {', '.join(r.label for r in sel if not r.igp)}")
    else:
        for w in links:
            ia, ib = by[w.a].iface(w.a_if), by[w.b].iface(w.b_if)
            if ia is None or ib is None or not ia.ip or not ib.ip:
                res.warnings.append(f"cable {wire_id(w, by)}: an end has no address, no session on it")
                continue
            peers[w.a].append((ib.ip, my_as[w.b], False))
            peers[w.b].append((ia.ip, my_as[w.a], False))
        lonely = [r.label for r in sel if not peers[r.key]]
        if lonely:
            res.warnings.append(f"eBGP runs over the cables: {', '.join(lonely)} has no cable to another selected "
                                "router, so no session")
    for r in sel:
        a = my_as[r.key]
        if r.vendor == CISCO:
            lines = [f"router bgp {a}"]
            undo = [f"router bgp {a}"]
            if r.loopback and r.bgp_as is None:          # a new router-id on a running BGP resets every session
                lines.append(f" bgp router-id {r.loopback}")
                lines.append(" bgp log-neighbor-changes")
            sec = f"router bgp {a}"
            for ip, pas, ib in peers[r.key]:
                lines.append(f" neighbor {ip} remote-as {pas}")
                if ib:
                    lines.append(f" neighbor {ip} update-source Loopback0")
                if not _had(r, f"neighbor {ip} remote-as {pas}", sec):
                    undo.append(f" no neighbor {ip}")
            nets = ([f"network {r.loopback} mask 255.255.255.255"] if adv_lo and r.loopback else []) + \
                ([f"network {n.network_address} mask {n.netmask}" for n in link_nets[r.key]] if adv_links else [])
            for n in nets:
                lines.append(" " + n)
                if not _had(r, n, sec):
                    undo.append(" no " + n)
            if r.bgp_as is None:
                undo = [f"no router bgp {a}"]              # LabDesk made the whole process: take it all out
        else:
            grp = "LD-IBGP" if mode == "ibgp" else "LD-EBGP"
            lines = [f"set routing-options autonomous-system {a}"]
            if r.loopback:
                lines.append(f"set routing-options router-id {r.loopback}")
            lines.append(f"set protocols bgp group {grp} type {'internal' if mode == 'ibgp' else 'external'}")
            if mode == "ibgp" and r.loopback:
                lines.append(f"set protocols bgp group {grp} local-address {r.loopback}")
            for ip, pas, ib in peers[r.key]:
                lines.append(f"set protocols bgp group {grp} neighbor {ip}" + ("" if ib else f" peer-as {pas}"))
            pol = "LD-BGP-OUT"
            terms = []
            if adv_lo and r.loopback:
                terms.append(("lo", [f"{r.loopback}/32"]))
            if adv_links and link_nets[r.key]:
                terms.append(("links", [str(n) for n in link_nets[r.key]]))
            for name, nets in terms:
                lines.append(f"set policy-options policy-statement {pol} term {name} from protocol direct")
                for n in nets:
                    lines.append(f"set policy-options policy-statement {pol} term {name} from route-filter {n} exact")
                lines.append(f"set policy-options policy-statement {pol} term {name} then accept")
            if terms:
                lines.append(f"set protocols bgp group {grp} export {pol}")
            undo = [f"delete protocols bgp group {grp}"] + ([f"delete policy-options policy-statement {pol}"]
                                                            if terms else [])
        notes = [f"AS {a}"] + ([f"peers: {', '.join(p[0] for p in peers[r.key])}"] if peers[r.key] else [])
        res.plans.append(RouterPlan(r.key, r.label, r.vendor, lines, undo, notes))


# ------------------------------------------------------------------------------------------------- VRRP

def _vrrp(params, sel: list[Router], wires: list[Wire], res: Result) -> None:
    _fhrp(params, sel, wires, res, "vrrp")


def _hsrp(params, sel: list[Router], wires: list[Wire], res: Result) -> None:
    _fhrp(params, sel, wires, res, "hsrp")


def _fhrp(params, sel: list[Router], wires: list[Wire], res: Result, proto: str) -> None:
    t = TEMPLATES[proto]
    name = t.title
    f = {x.id: x for x in t.fields}
    by = {r.key: r for r in sel}
    cands = _wires_between([r.key for r in sel], wires)
    wid = params.get("wire")
    w = next((x for x in cands if wire_id(x, by) == wid), cands[0] if len(cands) == 1 and not wid else None)
    if w is None:
        res.errors.append(f"pick the cable to run {name} on" if cands else
                          f"{name} needs two selected routers with a cable between them")
        return
    group = _int(params, f["group"], res.errors)
    prio = _int(params, f["prio"], res.errors)
    vip = _ip(params, "vip", f["vip"].label, res.errors)
    if group is None or prio is None:
        return
    v2 = proto == "hsrp" and str(params.get("version", "2")) == "2"
    if proto == "hsrp" and not v2 and group > 255:
        res.errors.append("HSRP version 1 groups are 0-255: pick version 2 or a smaller group")
        return
    order = [r.key for r in sel if r.key in (w.a, w.b)]          # ticked order: the first is the master
    ends = {w.a: by[w.a].iface(w.a_if), w.b: by[w.b].iface(w.b_if)}
    if any(i is None or not i.ip or i.plen is None for i in ends.values()):
        res.errors.append(f"cable {wire_id(w, by)}: both ends need an address read by the probe")
        return
    ia, ib = ends[w.a], ends[w.b]
    if ia.net != ib.net:
        res.errors.append(f"cable {wire_id(w, by)}: the ends are in different subnets ({ia.net}, {ib.net})")
        return
    net, plen, widened = ia.net, ia.plen, False
    used = {ipaddress.IPv4Address(ia.ip), ipaddress.IPv4Address(ib.ip)}
    free = [h for h in net.hosts() if h not in used]
    if not free and vip is None:
        if plen == 30 and params.get("widen"):
            net = ipaddress.ip_network(f"{net.network_address}/29", strict=False)
            others = [n for r in by.values() for i in r.ifaces if i.net is not None and i not in ends.values()
                      for n in [i.net] if n.overlaps(net)]
            if others:
                res.errors.append(f"widening to {net} overlaps {others[0]} on a router")
                return
            plen, widened = 29, True
            free = [h for h in net.hosts() if h not in used]
        else:
            res.errors.append(f"{net} has no free address for the virtual gateway"
                              + (": tick 'Widen a full /30 to /29'" if plen == 30 else ""))
            return
    if vip is None:
        vip = free[0]
        res.warnings.append(f"virtual address {vip} (the first free one in {net})")
    elif vip not in net or vip in used or vip in (net.network_address, net.broadcast_address):
        res.errors.append(f"virtual address {vip} must be a free host address in {net}")
        return
    pre = bool(params.get("preempt", True))
    for k in order:
        r, i = by[k], ends[k]
        p = prio if k == order[0] else 100
        if r.vendor == CISCO:
            lines = [f"interface {i.name}"]
            if widened:
                lines.append(f" ip address {i.ip} {_mask(plen)}")
            if proto == "hsrp":
                lines += ([" standby version 2"] if v2 else []) + [
                    f" standby {group} ip {vip}", f" standby {group} priority {p}",
                    f" {'' if pre else 'no '}standby {group} preempt"]
                undo = [f"interface {i.name}", f" no standby {group}"]
            else:
                lines += [f" vrrp {group} description LabDesk VRRP {group}", f" vrrp {group} ip {vip}",
                          f" vrrp {group} priority {p}", f" {'' if pre else 'no '}vrrp {group} preempt"]
                undo = [f"interface {i.name}", f" no vrrp {group}"]
        else:
            phys, unit = _junos_unit(i.name)
            base = f"set interfaces {phys} unit {unit} family inet address {i.ip}/{plen}"
            lines = []
            if widened:
                lines.append(f"delete interfaces {phys} unit {unit} family inet address {i.ip}/{i.plen}")
            lines += [f"{base} vrrp-group {group} virtual-address {vip}", f"{base} vrrp-group {group} priority {p}",
                      f"{base} vrrp-group {group} accept-data"]
            lines.append(f"{base} vrrp-group {group} preempt" if pre else f"{base} vrrp-group {group} no-preempt")
            undo = [f"delete interfaces {phys} unit {unit} family inet address {i.ip}/{plen} vrrp-group {group}"]
        roles = ("active", "standby") if proto == "hsrp" else ("master", "backup")
        notes = [f"{roles[0] if k == order[0] else roles[1]} (priority {p}) on {_short(i.name)}"]
        if widened:
            notes.append(f"{_short(i.name)} widened to /{plen}; the remove lines keep /{plen}")
        res.plans.append(RouterPlan(r.key, r.label, r.vendor, lines, undo, notes))


# ------------------------------------------------------------------------------------------------ DMVPN

def _src_iface(r: Router, peers: list[Router], wires: list[Wire]) -> Iface | None:
    """The underlay interface: the one on a cable to one of ``peers`` (spoke: the hub; hub: the spokes), else
    the first up non-loopback, non-tunnel interface with an address."""
    keys = {p.key for p in peers if p.key != r.key}
    for w in wires:
        if r.key in (w.a, w.b) and (w.b if w.a == r.key else w.a) in keys:
            i = r.iface(w.a_if if w.a == r.key else w.b_if)
            if i is not None and i.ip:
                return i
    cand = [i for i in r.ifaces if i.ip and not i.loopback and i.up and not i.name.lower().startswith("tunnel")]
    return cand[0] if cand else None


def _dmvpn(params, sel: list[Router], wires: list[Wire], res: Result) -> None:
    t = TEMPLATES["dmvpn"]
    f = {x.id: x for x in t.fields}
    juni = [r.label for r in sel if r.vendor != CISCO]
    if juni:
        res.errors.append(f"DMVPN is Cisco proprietary: {', '.join(juni)} (Juniper) can't run it - untick it")
        return
    if len(sel) < 2:
        res.errors.append("DMVPN needs a hub and at least one spoke")
        return
    hub = next((r for r in sel if r.key == params.get("hub")), sel[0])
    try:
        net = ipaddress.IPv4Network(str(params.get("net") or f["net"].default), strict=True)
    except ValueError as e:
        res.errors.append(f"Tunnel network: {e}")
        return
    if net.num_addresses - 2 < len(sel):
        res.errors.append(f"{net} is too small for {len(sel)} routers")
        return
    for r in sel:
        clash = next((n for n in r.nets if n.overlaps(net)), None)
        if clash is not None:
            res.errors.append(f"{net} overlaps {clash} on {r.label}")
            return
    tun = _int(params, f["tunnel"], res.errors)
    if tun is None:
        tun = _first_free(set().union(*(r.used_numbers("tunnel") for r in sel)), 100)
        res.warnings.append(f"tunnel number {tun} (the first free one from 100)")
    else:
        busy = [r.label for r in sel if tun in r.used_numbers("tunnel")]
        if busy:
            res.errors.append(f"Tunnel{tun} already exists on {', '.join(busy)}")
            return
    nhrp = _int(params, f["nhrp"], res.errors) or tun
    key = _int(params, f["key"], res.errors)
    key = tun if key is None else key
    phase = str(params.get("phase", "3"))
    routing = params.get("routing", "eigrp")
    eas = _int(params, f["eigrp_as"], res.errors) or 100
    hosts = list(net.hosts())
    hub_src = _src_iface(hub, sel, wires)
    if hub_src is None:
        res.errors.append(f"{hub.label}: no interface with an address for the tunnel source")
        return
    order = [hub] + [r for r in sel if r.key != hub.key]
    for n, r in enumerate(order):
        tip = hosts[n]
        if r is hub:
            src = hub_src
        else:
            src = _src_iface(r, [hub], wires)
            if src is None:
                res.errors.append(f"{r.label}: no interface with an address for the tunnel source")
                continue
            if src.net is None or ipaddress.IPv4Address(hub_src.ip) not in src.net:
                res.warnings.append(f"{r.label}: the hub's address {hub_src.ip} is not on {_short(src.name)}; "
                                    f"{r.label} needs a route to it")
        lines = [f"interface Tunnel{tun}", f" description LabDesk DMVPN {'hub' if r is hub else 'spoke'}",
                 f" ip address {tip} {net.netmask}", " no ip redirects", " ip mtu 1400", " ip tcp adjust-mss 1360",
                 f" ip nhrp network-id {nhrp}"]
        if r is hub:
            lines.append(" ip nhrp map multicast dynamic")
            if phase == "3":
                lines.append(" ip nhrp redirect")
            if routing == "eigrp":
                lines.append(f" no ip split-horizon eigrp {eas}")
                if phase == "2":
                    lines.append(f" no ip next-hop-self eigrp {eas}")
        else:
            lines.append(f" ip nhrp nhs {hosts[0]} nbma {hub_src.ip} multicast")
            if phase == "3":
                lines.append(" ip nhrp shortcut")
        lines += [f" tunnel source {src.name}", " tunnel mode gre multipoint", f" tunnel key {key}"]
        undo = [f"no interface Tunnel{tun}"]
        if routing == "eigrp":
            nets = [f" network {net.network_address} {net.hostmask}"]
            if r.loopback:
                nets.append(f" network {r.loopback} 0.0.0.0")
            lines += [f"router eigrp {eas}"] + nets
            sec = f"router eigrp {eas}"
            if not re.search(rf"^{sec}\s*$", r.config, re.M):
                undo.append(f"no {sec}")                      # LabDesk made the process
            else:
                gone = [" no" + x for x in nets if not _had(r, x, sec)]
                undo += [sec] + gone if gone else []
        res.plans.append(RouterPlan(r.key, r.label, r.vendor, lines, undo,
                                    [f"{'hub' if r is hub else 'spoke'} {tip}, source {_short(src.name)}"]))


# -------------------------------------------------------------------------------------------------- SLA

def _sla(params, sel: list[Router], wires: list[Wire], res: Result) -> None:
    t = TEMPLATES["sla"]
    f = {x.id: x for x in t.fields}
    target = _ip(params, "target", f["target"].label, res.errors)
    sid = _int(params, f["sla_id"], res.errors)
    freq = _int(params, f["freq"], res.errors)
    if freq is None or not sel:
        if not sel:
            res.errors.append("tick at least one router")
        return
    by = {r.key: r for r in sel}
    if sid is None:
        sid = _first_free(set().union(*(r.used_numbers("sla") | r.used_numbers("track") | r.used_numbers("rpm")
                                        for r in sel)), 10)
        res.warnings.append(f"SLA number {sid} (the first free one from 10)")
    links = _wires_between(list(by), wires)
    for r in sel:
        tgt, src = target, None
        if tgt is None:
            for w in links:
                if r.key in (w.a, w.b):
                    mine = r.iface(w.a_if if w.a == r.key else w.b_if)
                    far = by[w.b if w.a == r.key else w.a].iface(w.b_if if w.a == r.key else w.a_if)
                    if far is not None and far.ip:
                        tgt, src = ipaddress.IPv4Address(far.ip), mine
                        break
            if tgt is None:
                res.errors.append(f"{r.label}: give a target address (no cable to another selected router)")
                continue
        else:
            src = next((i for i in r.ifaces if i.net is not None and tgt in i.net and not i.loopback), None)
        if r.vendor == CISCO:
            if sid in r.used_numbers("sla"):
                res.errors.append(f"{r.label}: ip sla {sid} exists already")
                continue
            echo = f" icmp-echo {tgt}" + (f" source-interface {src.name}" if src is not None else "")
            lines = [f"ip sla {sid}", echo, f" frequency {freq}",
                     f"ip sla schedule {sid} life forever start-time now"]
            undo = [f"no ip sla {sid}"]
            if params.get("track", True):
                lines.append(f"track {sid} ip sla {sid} reachability")
                undo.insert(0, f"no track {sid}")
        else:
            p = f"set services rpm probe LD-SLA-{sid} test icmp"
            lines = [f"{p} probe-type icmp-ping", f"{p} target address {tgt}", f"{p} probe-count 1",
                     f"{p} probe-interval {freq}", f"{p} test-interval {freq}"]
            if src is not None and src.ip:
                lines.append(f"{p} source-address {src.ip}")
            undo = [f"delete services rpm probe LD-SLA-{sid}"]
        res.plans.append(RouterPlan(r.key, r.label, r.vendor, lines, undo,
                                    [f"pings {tgt} every {freq} s" + (f" from {_short(src.name)}" if src else "")]))


# ------------------------------------------------------------------------------------------------- OSPF

def _junos_has(r: Router, prefix: str) -> bool:
    return re.search(rf"^{re.escape(prefix)}(\s|$)", r.config, re.M) is not None


def _cable_ifaces(r: Router, cables: list[Wire]) -> list[Iface]:
    out: list[Iface] = []
    for w in cables:
        if r.key in (w.a, w.b):
            i = r.iface(w.a_if if w.a == r.key else w.b_if)
            if i is not None and i.ip and i not in out:
                out.append(i)
    return out


def _lo_iface(r: Router) -> Iface | None:
    return next((i for i in r.ifaces if i.loopback and i.ip == r.loopback), None) if r.loopback else None


def _ospf(params, sel: list[Router], wires: list[Wire], res: Result) -> None:
    f = {x.id: x for x in TEMPLATES["ospf"].fields}
    pid, area = _int(params, f["pid"], res.errors), _int(params, f["area"], res.errors)
    if pid is None or area is None:
        return
    links, lo, p2p = bool(params.get("links", True)), bool(params.get("lo", True)), bool(params.get("p2p", True))
    if not links and not lo:
        res.errors.append("tick the cables, the loopbacks or both")
        return
    cables = _wires_between([r.key for r in sel], wires) if links else []
    if links and len(sel) > 1 and not cables:
        res.warnings.append("no cables between the ticked routers: only the loopbacks are advertised")
    ar = str(ipaddress.IPv4Address(area))
    for r in sel:
        ifs = _cable_ifaces(r, cables)
        loi = _lo_iface(r) if lo else None
        if not ifs and loi is None:
            res.warnings.append(f"{r.label}: nothing to run OSPF on (no cable to a ticked router, no loopback)")
            continue
        notes = [f"area {area}: " + ", ".join(_short(i.name) for i in ifs + ([loi] if loi else []))]
        if r.vendor == CISCO:
            procs = re.findall(r"^router ospf (\d+)", r.config, re.M)
            other = [x for x in procs if int(x) != pid]
            if other:
                res.warnings.append(f"{r.label} already runs OSPF process {other[0]}: this adds process {pid} "
                                    f"(use {other[0]} to extend the running one)")
            sec, new = f"router ospf {pid}", str(pid) not in procs
            lines = [sec]
            if new and r.loopback:
                lines.append(f" router-id {r.loopback}")
            nets = [f"network {i.ip} 0.0.0.0 area {area}" for i in ifs + ([loi] if loi else [])]
            lines += [" " + n for n in nets]
            undo = [f"no {sec}"] if new else ([sec] + [" no " + n for n in nets if not _had(r, n, sec)])
            if undo == [sec]:
                undo = []
            for i in ifs if p2p else []:
                lines += [f"interface {i.name}", " ip ospf network point-to-point"]
                if not _had(r, "ip ospf network point-to-point", f"interface {i.name}"):
                    undo += [f"interface {i.name}", " no ip ospf network point-to-point"]
        else:
            base = f"set protocols ospf area {ar} interface"
            lines, undo = [], []
            if r.loopback and not _junos_has(r, "set routing-options router-id"):
                lines.append(f"set routing-options router-id {r.loopback}")
            for i in ifs:
                n = ".".join(_junos_unit(i.name))
                lines.append(f"{base} {n}" + (" interface-type p2p" if p2p else ""))
                if not _junos_has(r, f"{base} {n}"):
                    undo.append(f"delete protocols ospf area {ar} interface {n}")
            if loi is not None:
                n = ".".join(_junos_unit(loi.name))
                lines.append(f"{base} {n} passive")
                if not _junos_has(r, f"{base} {n}"):
                    undo.append(f"delete protocols ospf area {ar} interface {n}")
        res.plans.append(RouterPlan(r.key, r.label, r.vendor, lines, undo, notes))


# ----------------------------------------------------------------------------------------------- Static

def _prefix(params: dict, fid: str, label: str, errors: list[str], any_ok: bool = False):
    v = str(params.get(fid) or "").strip()
    if not v:
        return None
    if any_ok and v.lower() == "any":
        return "any"
    try:
        return ipaddress.IPv4Network(v if "/" in v else f"{v}/32", strict=True)
    except ValueError as e:
        errors.append(f"{label}: {e}")
        return None


def _far_end(r: Router, other: Router, cables: list[Wire]) -> str | None:
    for w in cables:
        if {w.a, w.b} == {r.key, other.key}:
            i = other.iface(w.b_if if w.a == r.key else w.a_if)
            if i is not None and i.ip:
                return i.ip
    return None


def _static(params, sel: list[Router], wires: list[Wire], res: Result) -> None:
    f = {x.id: x for x in TEMPLATES["static"].fields}
    dest = _prefix(params, "dest", f["dest"].label, res.errors)
    nh = _ip(params, "nh", f["nh"].label, res.errors)
    ad, track = _int(params, f["ad"], res.errors), _int(params, f["track"], res.errors)
    if res.errors:
        return
    if dest is None:
        res.errors.append("give the destination network (0.0.0.0/0 for a default route)")
        return
    by = {r.key: r for r in sel}
    via = by.get(params.get("via") or "")
    if via is not None and nh is not None:
        res.errors.append("give either 'Toward router' or a next hop address, not both")
        return
    cables = _wires_between(list(by), wires)
    for r in sel:
        if via is not None and r.key == via.key:
            res.warnings.append(f"{r.label} is the next hop router: no route on it")
            continue
        if dest.prefixlen and any(i.net is not None and dest.subnet_of(i.net) for i in r.ifaces):
            res.warnings.append(f"{r.label} is on {dest} itself: no route on it")
            continue
        if nh is not None:
            hop = str(nh)
            if not any(i.net is not None and nh in i.net for i in r.ifaces):
                res.warnings.append(f"{r.label}: {hop} is not on a connected network (a recursive route)")
        elif via is not None:
            hop = _far_end(r, via, cables)
            if hop is None:
                res.errors.append(f"{r.label} has no cable to {via.label}")
                continue
        else:
            hops = [h for o in sel if o.key != r.key for h in [_far_end(r, o, cables)] if h]
            if len(hops) != 1:
                res.errors.append(f"{r.label}: " + ("no cable to another ticked router" if not hops else
                                                    "several cables to the ticked routers")
                                  + ": pick 'Toward router' or give the next hop")
                continue
            hop = hops[0]
        if r.vendor == CISCO:
            route = f"ip route {dest.network_address} {dest.netmask} {hop}"
            line = route + (f" {ad}" if ad else "") + (f" track {track}" if track else "")
            if track and not re.search(rf"^track {track} ", r.config, re.M):
                res.warnings.append(f"{r.label}: track {track} is not configured (add it with the SLA tab): "
                                    "the route stays out until it exists and is up")
            lines, undo = [line], ([] if _had(r, line) else [f"no {route}"])
        else:
            if track:
                res.warnings.append(f"{r.label}: Junos has no track objects; the route is added without it")
            base = f"set routing-options static route {dest}"
            lines = [f"{base} next-hop {hop}"] + ([f"{base} preference {ad}"] if ad else [])
            if _junos_has(r, f"{base} next-hop {hop}"):
                undo = []
            elif _junos_has(r, base):                        # the route was there with another next hop
                undo = [f"delete routing-options static route {dest} next-hop {hop}"]
            else:
                undo = [f"delete routing-options static route {dest}"]
        res.plans.append(RouterPlan(r.key, r.label, r.vendor, lines, undo, [f"{dest} via {hop}"]))


# -------------------------------------------------------------------------------------------------- ACL

_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,30}$")


def _acl_addr(x) -> str:
    if x == "any":
        return "any"
    if x.prefixlen == 32:
        return f"host {x.network_address}"
    return f"{x.network_address} {x.hostmask}"


def _acl(params, sel: list[Router], wires: list[Wire], res: Result) -> None:
    f = {x.id: x for x in TEMPLATES["acl"].fields}
    name = str(params.get("name", f["name"].default) or "").strip()
    if not _NAME.match(name):
        res.errors.append("Name: a letter, then letters, digits, - or _ (up to 31)")
    action, proto = _choice(params, f["action"]), _choice(params, f["proto"])
    src = _prefix(params, "src", f["src"].label, res.errors, any_ok=True) or "any"
    dst = _prefix(params, "dst", f["dst"].label, res.errors, any_ok=True) or "any"
    port, seq = _int(params, f["port"], res.errors), _int(params, f["seq"], res.errors)
    if port is not None and proto not in ("tcp", "udp"):
        res.errors.append("a port needs TCP or UDP")
    if res.errors or seq is None:
        return
    rest = bool(params.get("rest", True))
    where = _choice(params, f["where"])
    by = {r.key: r for r in sel}
    applied: dict[str, Iface] = {}
    if where != "none":
        cands = _wires_between(list(by), wires)
        wid = params.get("wire")
        w = next((x for x in cands if wire_id(x, by) == wid), cands[0] if len(cands) == 1 and not wid else None)
        if w is None:
            res.errors.append("pick the cable to apply the ACL on" if cands else
                              "applying needs two ticked routers with a cable between them (or 'Nowhere')")
            return
        for k, ifn in ((w.a, w.a_if), (w.b, w.b_if)):
            i = by[k].iface(ifn)
            if i is None:
                res.errors.append(f"{by[k].label}: interface {ifn} not read yet")
                return
            applied[k] = i
        if not rest:
            res.warnings.append(f"'Permit everything else' is off: all other {where}bound traffic on "
                                f"{wire_id(w, by)} stops (OSPF/BGP over that cable too)")
    rule = f"{action} {proto} {_acl_addr(src)} {_acl_addr(dst)}" + (f" eq {port}" if port else "")
    for r in sel:
        i = applied.get(r.key)
        notes = [rule + (f", {where}bound on {_short(i.name)}" if i else ", defined only")]
        if r.vendor == CISCO:
            sec = f"ip access-list extended {name}"
            existed = re.search(rf"^{re.escape(sec)}\s*$", r.config, re.M) is not None
            lines, undo = [sec], []
            if _had(r, rule, sec):
                notes.append("the rule is there already")
            else:
                lines.append(f" {seq} {rule}")
                if existed:
                    undo += [sec, f" no {rule}"]
            if rest and not _had(r, "permit ip any any", sec):
                lines.append(" 10000 permit ip any any")
            if i is not None:
                ag = f"ip access-group {name} {where}"
                lines += [f"interface {i.name}", f" {ag}"]
                if not _had(r, ag, f"interface {i.name}"):
                    undo = [f"interface {i.name}", f" no {ag}"] + undo
            if not existed:
                undo.append(f"no {sec}")
        else:
            fb = f"set firewall family inet filter {name}"
            existed = _junos_has(r, fb)
            term = f"t{seq}"
            tb = f"{fb} term {term}"
            lines, undo = [], []
            if _junos_has(r, tb):
                notes.append(f"term {term} is there already: it is extended")
            frm = ([f"{tb} from protocol {proto}"] if proto != "ip" else []) + \
                ([f"{tb} from source-address {src}"] if src != "any" else []) + \
                ([f"{tb} from destination-address {dst}"] if dst != "any" else []) + \
                ([f"{tb} from destination-port {port}"] if port else [])
            lines += frm + [f"{tb} then {'discard' if action == 'deny' else 'accept'}"]
            if _junos_has(r, f"{fb} term rest") and not _junos_has(r, tb):
                lines.append(f"insert firewall family inet filter {name} term {term} before term rest")
            elif rest and not _junos_has(r, f"{fb} term rest"):
                lines.append(f"{fb} term rest then accept")
            if existed and not _junos_has(r, tb):
                undo.append(f"delete firewall family inet filter {name} term {term}")
            if i is not None:
                phys, unit = _junos_unit(i.name)
                ag = f"set interfaces {phys} unit {unit} family inet filter {'input' if where == 'in' else 'output'}"
                lines.append(f"{ag} {name}")
                if not _junos_has(r, f"{ag} {name}"):
                    undo.insert(0, f"delete interfaces {phys} unit {unit} family inet filter "
                                   f"{'input' if where == 'in' else 'output'}")
            if not existed:
                undo.append(f"delete firewall family inet filter {name}")
        res.plans.append(RouterPlan(r.key, r.label, r.vendor, lines, undo, notes))


# ------------------------------------------------------------------------------------------------ EIGRP

def _eigrp(params, sel: list[Router], wires: list[Wire], res: Result) -> None:
    f = {x.id: x for x in TEMPLATES["eigrp"].fields}
    asn = _int(params, f["asn"], res.errors)
    if asn is None:
        return
    links, lo = bool(params.get("links", True)), bool(params.get("lo", True))
    if not links and not lo:
        res.errors.append("tick the cables, the loopbacks or both")
        return
    cables = _wires_between([r.key for r in sel], wires) if links else []
    if links and len(sel) > 1 and not cables:
        res.warnings.append("no cables between the ticked routers: only the loopbacks are advertised")
    for r in sel:
        ifs = _cable_ifaces(r, cables)
        loi = _lo_iface(r) if lo else None
        if not ifs and loi is None:
            res.warnings.append(f"{r.label}: nothing to run EIGRP on (no cable to a ticked router, no loopback)")
            continue
        procs = re.findall(r"^router eigrp (\d+)", r.config, re.M)
        other = [x for x in procs if int(x) != asn]
        if other:
            res.warnings.append(f"{r.label} already runs EIGRP AS {other[0]}: routers only become neighbours "
                                f"within the same AS (use {other[0]} to extend it)")
        sec, new = f"router eigrp {asn}", str(asn) not in procs
        lines = [sec]
        if new and r.loopback:
            lines.append(f" eigrp router-id {r.loopback}")
        nets = [f"network {i.ip} 0.0.0.0" for i in ifs + ([loi] if loi else [])]
        lines += [" " + n for n in nets]
        if new:
            lines.append(" no auto-summary")
        undo = [f"no {sec}"] if new else ([sec] + [" no " + n for n in nets if not _had(r, n, sec)])
        if undo == [sec]:
            undo = []
        res.plans.append(RouterPlan(r.key, r.label, r.vendor, lines, undo,
                                    [f"AS {asn}: " + ", ".join(_short(i.name) for i in ifs + ([loi] if loi else []))]))


# -------------------------------------------------------------------------------------------------- P2P

def router_number(label: str) -> int | None:
    """R1 -> 1, R12 -> 12, PE-R7 -> 7; no trailing number -> None."""
    m = re.search(r"(\d+)\s*$", label or "")
    return int(m.group(1)) if m else None


def p2p_digits(na: int, nb: int, order: str = "drawn") -> tuple[int, int]:
    """The two router numbers in the order they are written into the address ('drawn': as given)."""
    if order == "low":
        return min(na, nb), max(na, nb)
    if order == "high":
        return max(na, nb), min(na, nb)
    return na, nb


def p2p_subnet(na: int, nb: int, first: int = 10, pattern: str = "xy.xy", plen: int = 30,
               index: int = 0) -> ipaddress.IPv4Network:
    """Numbers written in the order given: (1, 2) -> 10.12.12.0/30 ('xy.xy') or 10.0.12.0/30 ('0.xy'), (6, 5) ->
    10.65.65.0/30; ``index`` = the n-th cable with the same numbers (the next block in the same /24).
    ValueError when the numbers don't fit an octet."""
    if na == nb:
        raise ValueError(f"both routers are number {na}")
    xy = int(f"{na}{nb}")
    if xy > 255:
        raise ValueError(f"R{na}-R{nb} gives {xy}, more than 255 fits in an octet")
    size = 2 ** (32 - plen)
    if index * size >= 256:
        raise ValueError("too many cables between the same two routers")
    o2, o3 = (xy, xy) if pattern == "xy.xy" else (0, xy)
    return ipaddress.IPv4Network(f"{first}.{o2}.{o3}.{index * size}/{plen}")


def _p2p(params, sel: list[Router], wires: list[Wire], res: Result) -> None:
    f = {x.id: x for x in TEMPLATES["p2p"].fields}
    first = _int(params, f["first"], res.errors)
    if first is None:
        return
    pattern, plen, order = _choice(params, f["pattern"]), int(_choice(params, f["plen"])), _choice(params, f["order"])
    first_gets_1, desc, up = (bool(params.get(k, f[k].default)) for k in ("first_gets_1", "desc", "up"))
    nums = {r.key: router_number(r.label) for r in sel}
    nonum = [r.label for r in sel if nums[r.key] is None]
    if nonum:
        res.errors.append(f"{', '.join(nonum)}: no number at the end of the name (P2P uses R1, R2, ...)")
        return
    cables = _wires_between([r.key for r in sel], wires)
    if not cables:
        res.errors.append("no cables between the ticked routers")
        return
    by = {r.key: r for r in sel}
    lines: dict[str, list[str]] = {r.key: [] for r in sel}
    undo: dict[str, list[str]] = {r.key: [] for r in sel}
    notes: dict[str, list[str]] = {r.key: [] for r in sel}
    seen: dict[tuple, int] = {}
    for w in sorted(cables, key=lambda w: p2p_digits(nums[w.a], nums[w.b], order)):
        da, db = p2p_digits(nums[w.a], nums[w.b], order)
        if (da, db) != (nums[w.a], nums[w.b]):           # write the cable from the router whose number comes first
            w = Wire(w.b, w.b_if, w.a, w.a_if)
        ra, rb = by[w.a], by[w.b]
        idx = seen.get((da, db), 0)
        seen[(da, db)] = idx + 1
        try:
            net = p2p_subnet(da, db, first, pattern, plen, idx)
        except ValueError as e:
            res.errors.append(f"{wire_id(w, by)}: {e}")
            continue
        hosts = [net.network_address, net.network_address + 1] if plen == 31 else list(net.hosts())[:2]
        a_ip, b_ip = (hosts[0], hosts[1]) if first_gets_1 else (hosts[1], hosts[0])
        res.info.append(f"{ra.label} {_short(w.a_if)} {a_ip} - {rb.label} {_short(w.b_if)} {b_ip}  ({net})")
        if idx:
            res.warnings.append(f"{ra.label}-{rb.label}: cable {idx + 1} between them gets {net}")
        for r, ifname, ip, peer in ((ra, w.a_if, a_ip, rb), (rb, w.b_if, b_ip, ra)):
            i = r.iface(ifname)
            name = i.name if i is not None else ifname
            clash = [n for n in r.nets if n.overlaps(net) and not (i is not None and i.net == n)]
            if clash:
                res.errors.append(f"{r.label} {_short(name)}: {net} overlaps {clash[0]} already on {r.label}")
                continue
            same = i is not None and i.ip == str(ip) and i.plen == plen
            old = f"{i.ip}/{i.plen}" if i is not None and i.ip and not same else None
            if old:
                res.warnings.append(f"{r.label} {_short(name)} had {old}: it becomes {ip}/{plen}")
            notes[r.key].append(f"{_short(name)} {ip}/{plen} to {peer.label}" + (" (already set)" if same else ""))
            if r.vendor == CISCO:
                sec = f"interface {name}"
                body = []
                if desc and not _had(r, f"description to {peer.label}", sec):
                    body.append(f" description to {peer.label}")
                if not same:
                    body.append(f" ip address {ip} {_mask(plen)}")
                if up:
                    body.append(" no shutdown")             # a new IOSv port starts shut down
                if body:
                    lines[r.key] += [sec] + body
                    u = []
                    if desc and not _had(r, f"description to {peer.label}", sec):
                        old_d = re.search(rf"^{re.escape(sec)}\s*\n(?:[ !].*\n)*?\s*description (.+)$", r.config, re.M)
                        u.append(f" description {old_d.group(1)}" if old_d else " no description")
                    if not same:
                        u.append(f" ip address {i.ip} {_mask(i.plen)}" if old else " no ip address")
                    if up and _had(r, "shutdown", sec):
                        u.append(" shutdown")
                    undo[r.key] += [sec] + u
            else:
                phys, unit = _junos_unit(name)
                base = f"set interfaces {phys} unit {unit} family inet address"
                if old:
                    lines[r.key].append(f"delete interfaces {phys} unit {unit} family inet address {old}")
                if not same:
                    lines[r.key].append(f"{base} {ip}/{plen}")
                    undo[r.key].append(f"delete interfaces {phys} unit {unit} family inet address {ip}/{plen}")
                    if old:
                        undo[r.key].append(f"{base} {old}")
                if desc and not _junos_has(r, f'set interfaces {phys} description "to {peer.label}"'):
                    lines[r.key].append(f'set interfaces {phys} description "to {peer.label}"')
                    m = re.search(rf"^set interfaces {re.escape(phys)} description (.+)$", r.config, re.M)
                    undo[r.key].append(f"set interfaces {phys} description {m.group(1)}" if m
                                       else f"delete interfaces {phys} description")
                if up and _junos_has(r, f"set interfaces {phys} disable"):
                    lines[r.key].append(f"delete interfaces {phys} disable")
                    undo[r.key].append(f"set interfaces {phys} disable")
    for r in sel:
        if lines[r.key] or notes[r.key]:
            res.plans.append(RouterPlan(r.key, r.label, r.vendor, lines[r.key], undo[r.key], notes[r.key]))
        else:
            res.warnings.append(f"{r.label}: no cable to another ticked router")


# --------------------------------------------------------------------------------------------- Loopback

def loopback_address(n: int, pattern: str = "n.n.n.n", base: str = "") -> ipaddress.IPv4Address:
    """Router number -> its loopback address.  ValueError when the number doesn't fit the pattern."""
    if n < 1:
        raise ValueError(f"number {n}: loopbacks start at router 1")
    if pattern == "n.n.n.n":
        if n > 223:
            raise ValueError(f"{n}.{n}.{n}.{n} is not a usable host address")
        return ipaddress.IPv4Address(f"{n}.{n}.{n}.{n}")
    if pattern in ("10.255.255.n", "10.0.0.n"):
        if n > 254:
            raise ValueError(f"number {n} does not fit the last octet")
        return ipaddress.IPv4Address(pattern[:-1] + str(n))
    net = ipaddress.IPv4Network(base, strict=False)
    if n >= net.num_addresses - (2 if net.prefixlen < 31 else 0):
        raise ValueError(f"number {n} does not fit {net}")
    return net.network_address + n


def _loopback(params, sel: list[Router], wires: list[Wire], res: Result) -> None:
    f = {x.id: x for x in TEMPLATES["loopback"].fields}
    number = _int(params, f["number"], res.errors)
    if number is None:
        return
    pattern = _choice(params, f["pattern"])
    base = None
    if pattern == "base":
        base = _prefix(params, "base", "Base network", res.errors)
        if base is None:
            if not res.errors:
                res.errors.append("Base network: give a network, e.g. 192.168.255.0/24")
            return
    desc, replace, rid = (bool(params.get(k, f[k].default)) for k in ("desc", "replace", "rid"))
    nums = {r.key: router_number(r.label) for r in sel}
    nonum = [r.label for r in sel if nums[r.key] is None]
    if nonum:
        res.errors.append(f"{', '.join(nonum)}: no number at the end of the name (Loopback uses R1, R2, ...)")
        return
    addr: dict[str, ipaddress.IPv4Address] = {}
    for r in sel:
        try:
            addr[r.key] = loopback_address(nums[r.key], pattern, str(base) if base else "")
        except ValueError as e:
            res.errors.append(f"{r.label}: {e}")
    owners: dict[ipaddress.IPv4Address, str] = {}
    for r in sel:
        a = addr.get(r.key)
        if a is None:
            continue
        if a in owners:
            res.errors.append(f"{r.label} and {owners[a]} would both get {a}")
        owners[a] = r.label
    if res.errors:
        return
    if number and any(r.vendor == JUNIPER for r in sel):
        res.warnings.append(f"Loopback{number} is for Cisco; Juniper routers use lo0 unit 0")
    res.info_title = "Loopbacks"
    for r in sel:
        ip = addr[r.key]
        name = f"Loopback{number}" if r.vendor == CISCO else "lo0.0"
        i = r.iface(name)
        same = i is not None and i.ip == str(ip) and i.plen == 32
        old = f"{i.ip}/{i.plen}" if i is not None and i.ip and not same else None
        clash = [n for n in r.nets if ip in n and not (i is not None and i.net == n)]
        if clash:
            res.errors.append(f"{r.label}: {ip} is inside {clash[0]} already on {r.label}")
            continue
        if old and not replace:
            res.warnings.append(f"{r.label} {_short(name)} already has {old}: left as it is")
            continue
        if old:
            res.warnings.append(f"{r.label} {_short(name)} had {old}: it becomes {ip}/32")
        res.info.append(f"{r.label} {_short(name)} {ip}/32" + ("  (already set)" if same else ""))
        notes = [f"{_short(name)} {ip}/32" + (" (already set)" if same else "")]
        lines: list[str] = []
        undo: list[str] = []
        label = f"{r.label} loopback"
        if r.vendor == CISCO:
            sec = f"interface {name}"
            body = []
            if desc and not _had(r, f"description {label}", sec):
                body.append(f" description {label}")
            if not same:
                body.append(f" ip address {ip} 255.255.255.255")
            if body:
                lines = [sec] + body
                if i is None:
                    undo = [f"no {sec}"]
                else:
                    u = []
                    if desc and not _had(r, f"description {label}", sec):
                        old_d = re.search(rf"^{re.escape(sec)}\s*\n(?:[ !].*\n)*?\s*description (.+)$", r.config,
                                          re.M)
                        u.append(f" description {old_d.group(1)}" if old_d else " no description")
                    if not same:
                        u.append(f" ip address {i.ip} {_mask(i.plen)}" if old else " no ip address")
                    undo = [sec] + u
        else:
            base_l = "set interfaces lo0 unit 0 family inet address"
            if old:
                lines.append(f"delete interfaces lo0 unit 0 family inet address {old}")
            if not same:
                lines.append(f"{base_l} {ip}/32")
                undo.append(f"delete interfaces lo0 unit 0 family inet address {ip}/32")
                if old:
                    undo.append(f"{base_l} {old}")
            if desc and not _junos_has(r, f'set interfaces lo0 unit 0 description "{label}"'):
                lines.append(f'set interfaces lo0 unit 0 description "{label}"')
                m = re.search(r"^set interfaces lo0 unit 0 description (.+)$", r.config, re.M)
                undo.append(f"set interfaces lo0 unit 0 description {m.group(1)}" if m
                            else "delete interfaces lo0 unit 0 description")
            if rid and not _junos_has(r, "set routing-options router-id"):
                lines.append(f"set routing-options router-id {ip}")
                undo.append("delete routing-options router-id")
                notes.append(f"router-id {ip}")
        res.plans.append(RouterPlan(r.key, r.label, r.vendor, lines, undo, notes))


_RENDER = {"p2p": _p2p, "loopback": _loopback, "bgp": _bgp, "vrrp": _vrrp, "dmvpn": _dmvpn, "sla": _sla,
           "ospf": _ospf, "hsrp": _hsrp, "static": _static, "acl": _acl, "eigrp": _eigrp}


def render(template_id: str, params: dict, routers: list[Router], wires: list[Wire]) -> Result:
    """The config of each ticked router (``params['routers']``: keys in the ticked order) for the template."""
    res = Result()
    by = {r.key: r for r in routers}
    sel = [by[k] for k in params.get("routers") or [] if k in by]
    if not sel:
        res.errors.append("tick the routers to configure")
        return res
    t = TEMPLATES[template_id]
    bad = [r.label for r in sel if r.vendor not in t.vendors]
    if bad:
        res.errors.append(f"{t.title} is Cisco proprietary: {', '.join(bad)} (Juniper) can't run it - untick "
                          f"{'it' if len(bad) == 1 else 'them'}" + (f" and use {t.alt} there" if t.alt else "")
                          if t.vendors == (CISCO,) else f"{t.title} is not available for {', '.join(bad)}")
        return res
    _RENDER[template_id](params, sel, wires, res)
    return res


def wire_choices(routers: list[Router], wires: list[Wire], keys: list[str]) -> list[str]:
    by = {r.key: r for r in routers}
    return [wire_id(w, by) for w in _wires_between(keys, wires)]


# ------------------------------------------------------------------------------------- from LabDesk state

def collect(view, facts: dict) -> tuple[list[Router], list[Wire]]:
    """Routers and router-to-router cables from a LabView (controller.poll) and the telemetry facts.  A
    router not read yet still appears (no interfaces) so the dialog can say why it cannot be configured."""
    routers: list[Router] = []
    keys = set()
    for nv in getattr(view, "nodes", []) or []:
        dt = nv.dtype
        if getattr(dt, "vendor", "") not in VENDORS or getattr(dt, "shape", "") != "router":
            continue
        vendor = dt.vendor
        nf = facts.get(nv.key)
        r = Router(nv.key, nv.label, vendor)
        if nf is not None:
            if nf.ifaces is not None:
                for i in nf.ifaces.value.values():
                    r.ifaces.append(Iface(i.name, i.short, i.ip, i.prefixlen,
                                          up=(i.oper or "up") == "up" and (i.admin or "up") == "up"))
            r.loopback = nf.loopback
            if nf.bgp is not None and nf.bgp.value is not None and nf.bgp.value.active:
                try:
                    r.bgp_as = int(nf.bgp.value.local_as)
                except (TypeError, ValueError):
                    r.bgp_as = None
            r.igp = bool(nf.ospf_running is not None and nf.ospf_running.value) or \
                bool(nf.ospf_nbrs is not None and nf.ospf_nbrs.value)
            if nf.config is not None and nf.config.value is not None:
                r.config = nf.config.value.text or ""
                r.igp = r.igp or "router eigrp" in r.config or "router ospf" in r.config
        routers.append(r)
        keys.add(nv.key)
    wires = []
    for lv in getattr(view, "links", []) or []:
        if lv.a in keys and lv.b in keys:
            tele = getattr(lv, "tele", None)
            ia = getattr(tele, "iface_a", None)
            ib = getattr(tele, "iface_b", None)
            wires.append(Wire(lv.a, ia.name if ia is not None else lv.label_a,
                              lv.b, ib.name if ib is not None else lv.label_b))
    return routers, wires
