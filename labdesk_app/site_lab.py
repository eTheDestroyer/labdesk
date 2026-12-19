"""Build a CML lab from a 3D Wi-Fi site (item E, LabDesk side).

The lab, as a CML topology (imported in one step, after the user said yes):

    R-CORE (IOSv)  Gi0/0 10.30.0.1/24, DHCP for the Wi-Fi clients
       |
    CORE-SW1 - CORE-SW2 - ...         unmanaged switches, chained when the access switches need more ports
       |
    SW-F1, SW-F2 (per floor) or SW-F1-<apartment> (per apartment when a floor's APs are in more than one)
       |
    one placeholder AP node per access point of the site (unmanaged switch tagged labdesk-ap)

Only R-CORE counts against the CML-Free node limit.  Access switches are 24-port (port0 uplink), a group with
more access points gets SW-F1-2 ...  The canvas: the core on top, then one row per floor (tagged ``floor-F1``
..., boxed and named by CML's smart annotations) side by side, F1 on the left, each access switch with its
access points in centred rows of four under it.

Pure: builds the topology dict and says which access point gets which node name; ``linked_site`` then writes
the CML node ids into a copy of the site for the new lab (the planner link of every access point).
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field

from . import site_link as SL
from .catalog import AP_TAG, BY_KEY, default_config

SW_PORTS = 24                          # access / core switch ports (CML's unmanaged switch takes up to 32)
APS_PER_SWITCH = SW_PORTS - 1          # port0 is the uplink
AP_PORTS = 2                           # an access point node: port0 uplink, port1 for a test client
SW_MAX_PORTS = 32                      # CML's unmanaged switch
GATEWAY = "10.30.0.1"
ROUTER = "R-CORE"


SHARED = "shared"                      # access points of a split floor that are in no apartment


@dataclass
class Group:
    """One access switch's worth of access points (a floor, or an apartment of a floor)."""
    floor: str                         # "F1"
    unit: str | None                   # apartment, when the floor is split per apartment
    aps: list = field(default_factory=list)          # (floor index, AccessPoint)

    @property
    def switch_base(self) -> str:
        return f"SW-{self.floor}" + (f"-{_safe(self.unit)}" if self.unit else "")


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", str(s)).strip("-")[:20] or "U"


def _unit(ap) -> str | None:
    u = getattr(ap, "unit", None) or ap.extra.get("unit")
    return str(u) if u else None


def groups(floors) -> list[Group]:
    """``floors``: [(floor name, Site)] bottom up.  Your own access points only (never a neighbour's network)."""
    out = []
    for fi, (fname, site) in enumerate(floors):
        own = [a for a in site.aps if not a.neighbour]
        units = sorted({u for u in (_unit(a) for a in own) if u})
        if len(units) > 1:
            for u in units:
                out.append(Group(fname, u, [(fi, a) for a in own if _unit(a) == u]))
            rest = [(fi, a) for a in own if _unit(a) is None]
            if rest:
                out.append(Group(fname, SHARED, rest))
        elif own:
            out.append(Group(fname, None, [(fi, a) for a in own]))
    return out


@dataclass
class LabPlan:
    topology: dict
    ap_labels: list                    # [(floor index, AccessPoint, node label)]
    switches: list[str]
    summary: list[str]                 # one line per access switch, for the confirmation
    clients: list = field(default_factory=list)   # [(client spec, client node label, AP node label, cabled)]


def _ifaces(labels: list[str]) -> list[dict]:
    return [{"id": f"i{k}", "label": lbl, "slot": k, "type": "physical"} for k, lbl in enumerate(labels)]


def _ports(n: int) -> list[str]:
    return [f"port{k}" for k in range(n)]


def _router_config() -> str:
    base = default_config(BY_KEY["iosv"], ROUTER)
    lan = (f"ip dhcp excluded-address {GATEWAY} 10.30.0.9\n"
           "ip dhcp pool WIFI\n network 10.30.0.0 255.255.255.0\n"
           f" default-router {GATEWAY}\n dns-server {GATEWAY}\n lease 0 8\n"
           "interface GigabitEthernet0/0\n description Wi-Fi LAN (access points)\n"
           f" ip address {GATEWAY} 255.255.255.0\n no shutdown\n")
    return base[:-len("end\n")] + lan + "end\n" if base.endswith("end\n") else base + lan


CLIENT_TAG = "plan-client"


def _client_config(label: str) -> str:
    return f"hostname {label}\nip link set dev eth0 up\nudhcpc -i eth0 -b -q\n"


def build(floors, title: str, taken: set[str] = frozenset(), clients: dict | None = None) -> LabPlan:
    """The CML topology of a lab for ``floors`` ([(floor name, Site)]), named ``title``.

    ``clients`` (MS-1): {planner AP name: [client spec]} - each spec (``spot_id``, ``device_id``, ``connect``)
    becomes an Alpine node under its AP, cabled to the AP's next port when ``connect`` is true (it then asks
    R-CORE for a DHCP lease), left uncabled otherwise."""
    clients = clients or {}
    gs = groups(floors)
    if not gs:
        raise ValueError("the 3D site has no access points of yours to put in a lab")
    used = set(taken) | {ROUTER}
    nodes, links = [], []

    def node(label, nd, x, y, ifaces, **kw):
        nid = f"n{len(nodes)}"
        nodes.append({"id": nid, "label": label, "node_definition": nd, "x": int(x), "y": int(y),
                      "interfaces": _ifaces(ifaces), **kw})
        used.add(label)
        return nid

    def link(a, ia, b, ib):
        links.append({"id": f"l{len(links)}", "n1": a, "i1": f"i{ia}", "n2": b, "i2": f"i{ib}"})

    # access switches: one per group, split every APS_PER_SWITCH access points
    access = []                        # (group, switch label, [(fi, ap)])
    infra = {ROUTER} | {g.switch_base for g in gs} | {f"CORE-SW{k}" for k in range(1, 9)}
    for g in gs:
        chunks = [g.aps[k:k + APS_PER_SWITCH] for k in range(0, len(g.aps), APS_PER_SWITCH)]
        for c, chunk in enumerate(chunks):
            access.append((g, SL.node_label(g.switch_base + (f"-{c + 1}" if c else ""), used), chunk))
            used.add(access[-1][1])
    # core: R-CORE Gi0/0 -> CORE-SW1 port0; CORE-SWk ports 1..22 -> access switches; the last port chains on
    per_core = SW_PORTS - 2
    n_core = max(1, -(-len(access) // per_core))
    rid = node(ROUTER, "iosv", 0, -560, ["GigabitEthernet0/0", "GigabitEthernet0/1", "GigabitEthernet0/2",
                                         "GigabitEthernet0/3"], configuration=_router_config())
    cores = []
    for k in range(n_core):
        cores.append(node(SL.node_label(f"CORE-SW{k + 1}", used), "unmanaged_switch", (k - (n_core - 1) / 2) * 320,
                          -380, _ports(SW_PORTS)))
    link(rid, 0, cores[0], 0)
    for k in range(1, n_core):
        link(cores[k - 1], SW_PORTS - 1, cores[k], 0)
    # floors side by side (F1 on the left), each a block of its access switches with their access points under
    # them - no uplink crosses another floor's block
    ap_labels, summary, switches, plan_clients = [], [], [], []
    served: set[str] = set()
    col_gap, floor_gap, y = 80, 200, -180
    order = list(dict.fromkeys(g.floor for g, _l, _c in access))
    blocks = []
    for fname in order:
        row = [(j, a) for j, a in enumerate(access) if a[0].floor == fname]
        widths = [max(1, min(4, len(c))) * 125 for _j, (_g, _l, c) in row]
        blocks.append((fname, row, widths, sum(widths) + col_gap * (len(row) - 1)))
    x = -(sum(b[3] for b in blocks) + floor_gap * (len(blocks) - 1)) / 2
    floors_seen = []
    for fname, row, widths, total in blocks:
        tag = f"floor-{_safe(fname)}"
        floors_seen.append((fname, tag))
        for (j, (g, sw_label, chunk)), w in zip(row, widths):
            cx = x + w / 2
            row_step = 150 + 120 * max((len(clients.get(a.name, [])) for _fi, a in chunk), default=0)
            sid = node(sw_label, "unmanaged_switch", cx, y, _ports(1 + len(chunk)), tags=[tag])
            switches.append(sw_label)
            link(cores[j // per_core], 1 + j % per_core, sid, 0)
            names = []
            for i, (fi, ap) in enumerate(chunk):
                lbl = SL.node_label(ap.name + ("-AP" if ap.name in infra else ""), used)
                used.add(lbl)
                in_row = min(4, len(chunk) - 4 * (i // 4))
                mine = clients.get(ap.name, []) if ap.name not in served else []   # a name twice: the first
                served.add(ap.name)
                if sum(1 for c in mine if c.connect) > SW_MAX_PORTS - 1:
                    raise ValueError(f"{ap.name} has {sum(1 for c in mine if c.connect)} connected clients; a lab "
                                     f"access point node takes at most {SW_MAX_PORTS - 1}")
                ax, ay = cx + (i % 4 - (in_row - 1) / 2) * 125, y + 170 + (i // 4) * row_step
                n_cab = sum(1 for c in mine if c.connect)
                aid = node(lbl, "unmanaged_switch", ax, ay, _ports(max(AP_PORTS, 1 + n_cab)), tags=[AP_TAG, tag])
                link(sid, 1 + i, aid, 0)
                ap_labels.append((fi, ap, lbl))
                names.append(lbl)
                port = 1
                for k, cl in enumerate(mine):
                    clbl = SL.node_label(f"C-{cl.spot_id}-{cl.device_id}"[:40], used)
                    used.add(clbl)
                    cid = node(clbl, "alpine", ax, ay + 120 * (k + 1), ["eth0"], tags=[CLIENT_TAG, tag],
                               configuration=_client_config(clbl))
                    if cl.connect:                 # ports only for cabled clients
                        link(aid, port, cid, 0)
                        port += 1
                    plan_clients.append((cl, clbl, lbl, bool(cl.connect)))
            where = g.floor + (", shared areas" if g.unit == SHARED else f", apartment {g.unit}" if g.unit else "")
            summary.append(f"{sw_label} ({where}): {', '.join(names)}")
            x += w + col_gap
        x += floor_gap - col_gap
    topo = {"lab": {"title": title, "version": "0.3.0",
                    "description": "Built by LabDesk from a 3D Wi-Fi site: one placeholder access point node per "
                                   "planned access point",
                    "notes": f"Wi-Fi LAN 10.30.0.0/24, gateway and DHCP on {ROUTER} Gi0/0.\n"
                             + "\n".join(summary)},
            "nodes": nodes, "links": links,
            "smart_annotations": [{"tag": tag, "is_on": True, "padding": 35, "label": f"Floor {fname}",
                                   "tag_offset_x": 0, "tag_offset_y": 0, "tag_size": 14, "group_distance": 400,
                                   "thickness": 1, "border_style": "", "fill_color": "#A4C8E140",
                                   "border_color": "#00000080", "z_index": 1} for fname, tag in floors_seen]}
    return LabPlan(topo, ap_labels, switches, summary, plan_clients)


def linked_site(site, plan: LabPlan, node_ids: dict[str, str], floor: int = 0):
    """A copy of ``site`` for the new lab: every access point that got a node is named like it and linked to it
    (``lab_node_id`` = "cml:<node id>"), so LabDesk and the planner follow each other from the start."""
    out = copy.deepcopy(site)
    by_obj = {id(ap): lbl for fi, ap, lbl in plan.ap_labels if fi == floor}
    for src, dst in zip(site.aps, out.aps):
        lbl = by_obj.get(id(src))
        if lbl is None or lbl not in node_ids:
            dst.from_lab = False
            dst.extra.pop(SL.NODE_ID, None)
            if lbl is not None:                # its node was made but not read back: linked by name at the next sync
                dst.name = lbl
                dst.extra[SL.UNLINKED] = lbl
            continue
        dst.name = lbl
        dst.from_lab = True
        dst.extra[SL.NODE_ID] = f"cml:{node_ids[lbl]}"
        dst.extra.pop(SL.UNLINKED, None)
    return out


def lab_title_for(name: str | None) -> str:
    """'<site name> Wi-Fi lab' in the characters CML allows for a lab title (1-64 of letters, digits, space,
    _ . - ( ))."""
    base = re.sub(r"[^A-Za-z0-9 _.()-]+", " ", name or "").strip()
    base = re.sub(r"\s+", " ", base)[:50].strip()
    return f"{base} Wi-Fi lab" if base else "Wi-Fi lab"
