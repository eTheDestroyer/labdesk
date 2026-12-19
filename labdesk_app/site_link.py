"""LabDesk <-> 3D Wi-Fi planner link (the LabDesk side; the planner core is not changed here).

One site per lab is kept in LabDesk's state file (``labs[<lab id>].site``).  This module:

* matches each access point node of the lab (a CML unmanaged switch tagged ``labdesk-ap``) to its access point
  in the site by **CML node id**, kept in ``AccessPoint.extra["lab_node_id"]`` (``extra`` is saved and loaded as
  is, so wifi_site's data model does not change).  A node renamed in the lab keeps its place, channels and
  power in the site; sites saved before node ids were kept are matched once by name.
* never throws planning away: when a node leaves the lab (deleted, untagged, or one poll that missed it) its
  access point stays in the site, unlinked (``extra["lab_unlinked"]`` = the old node key), and is linked again
  when a node with that name comes back.  Only the user deletes access points, in the site view.
* reads the plan of one access point (bands, channels, power, legal limit, channel overlap) for LabDesk's hover
  card and Inspector - read-only, from the saved site, never from the lab.

Nothing here changes the lab.
"""
from __future__ import annotations

import html
from dataclasses import dataclass, field

NODE_ID = "lab_node_id"
UNLINKED = "lab_unlinked"
AP_TYPE = "ap"                         # catalog key of a placeholder access point node


@dataclass(frozen=True)
class LabAp:
    key: str                           # LabDesk node key of the CML node ("cml:<node id>")
    label: str


def lab_aps(nodes) -> list[LabAp]:
    """The access point nodes among LabDesk's node views, sorted by label."""
    out = [LabAp(n.key, n.label) for n in nodes if getattr(getattr(n, "dtype", None), "key", None) == AP_TYPE]
    return sorted(out, key=lambda a: a.label)


def _snapshot(site) -> list:
    return [(a.name, a.from_lab, a.extra.get(NODE_ID), a.extra.get(UNLINKED)) for a in site.aps]


def _link(ap, la: LabAp) -> None:
    ap.from_lab = True
    ap.extra[NODE_ID] = la.key
    ap.extra.pop(UNLINKED, None)
    ap.name = la.label


def sync(site, aps) -> bool:
    """Make the site's lab access points follow ``aps`` (LabAp list).  Returns True when the site changed.

    * linked by node id: renamed with its node, place and radios kept;
    * one unlinked earlier (or waiting for a node made for it), or any in a site saved before node ids: by name;
    * a mirrored copy with no node id in a linked site (duplicated, floor copied): unlinked, never by name;
    * a hand-drawn access point with a node's name: adopted only in a site that has no node ids yet (the
      planner's old name-based behaviour), never a neighbour's network;
    * node gone: the access point stays, unlinked (nothing planned is lost);
    * new node: a new access point at the planner's default spot.

    Plain labels (older callers, the planner's own tests) fall back to the planner's name-based sync."""
    aps = list(aps)
    if aps and all(isinstance(a, str) for a in aps):
        return site.sync_lab_aps(aps)
    by_key = {a.key: a for a in aps}
    by_label: dict[str, LabAp] = {}
    for a in aps:
        by_label.setdefault(a.label, a)
    before = _snapshot(site)
    legacy = not any(a.extra.get(NODE_ID) for a in site.aps)
    claimed: set[str] = set()
    # 1. by node id (also an access point unlinked earlier whose node came back, e.g. tagged again)
    for ap in site.aps:
        nid = ap.extra.get(NODE_ID) if ap.from_lab else ap.extra.get(UNLINKED)
        la = by_key.get(nid or "")
        if la is not None and la.key not in claimed:
            claimed.add(la.key)
            _link(ap, la)
    # 2. by name: mirrored without an id yet, unlinked earlier, or (old sites only) drawn by hand
    for ap in site.aps:
        if ap.neighbour or ap.extra.get(NODE_ID) in claimed:
            continue
        # by name only: an access point unlinked earlier (or waiting for a node made for it), or - in a site saved
        # before node ids - any of its access points.  A copy without lab keys in a linked site (duplicated, copied
        # floor) is simply unlinked: it never takes a node by name.
        if not (ap.extra.get(UNLINKED) or legacy):
            continue
        la = by_label.get(ap.name)
        if la is not None and la.key not in claimed:
            claimed.add(la.key)
            _link(ap, la)
    # 3. node gone: keep the access point, unlinked
    for ap in site.aps:
        if ap.from_lab and ap.extra.get(NODE_ID) not in claimed:
            old = ap.extra.pop(NODE_ID, None)
            ap.from_lab = False
            ap.extra[UNLINKED] = old or ap.name
    # 4. new nodes
    for la in aps:
        if la.key not in claimed:
            ap = site.add_ap(la.label, from_lab=True)
            _link(ap, la)
            claimed.add(la.key)
    # a lab name taken by another access point of the site: that one gets a marked name (names must tell apart)
    lab_names = {a.name for a in site.aps if a.from_lab}
    for ap in site.aps:
        if not ap.from_lab and ap.name in lab_names:
            ap.name = f"{ap.name} (unlinked)" if ap.extra.get(UNLINKED) else f"{ap.name} (drawn)"
    return before != _snapshot(site)


# ---------------------------------------------------------------------------------------------------- the plan
@dataclass
class RadioPlan:
    band: str                          # "2.4" | "5" | "6"
    channel: int                       # in use (the planner's pick when ``set_channel`` is 0)
    width: int
    tx_dbm: float
    set_channel: int = 0               # as set in the site; 0 = automatic
    set_width: int = 0                 # as set; 0 = the band's usual width
    limit_dbm: float | None = None     # legal EIRP in this band, when ``tx_dbm`` is above it


@dataclass
class ApPlan:
    name: str
    enabled: bool
    radios: list[RadioPlan] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)   # channel overlap with another radio (planner's words)

    @property
    def over_limit(self) -> bool:
        return any(r.limit_dbm is not None for r in self.radios)

    @property
    def ok(self) -> bool:
        return self.enabled and not self.over_limit and not self.conflicts


def find_ap(site, key: str, label: str):
    """The site's access point for the lab node: by node id; else (a site the planner has not synced since the
    node got its id) a mirrored access point of that name that has no id yet - never another node's, a hand-drawn
    one or a neighbour's."""
    for a in site.aps:
        if a.from_lab and a.extra.get(NODE_ID) == key:
            return a
    for a in site.aps:
        if a.from_lab and not a.extra.get(NODE_ID) and not a.neighbour and a.name == label:
            return a
    return None


def _conflicts_by_index(site) -> dict[int, list[str]]:
    from . import wifi_interference as wi
    out: dict[int, list[str]] = {}
    for c in wi.channel_conflicts(site):
        out.setdefault(c.a.index, []).append(c.text())
        if not c.b.neighbour:
            out.setdefault(c.b.index, []).append(c.text())
    return out


def ap_plan(site, ap, conflicts: dict[int, list[str]] | None = None) -> ApPlan:
    from . import wifi_site as ws
    idx = next(i for i, a in enumerate(site.aps) if a is ap)
    set_by_band = {r.band: r for r in ap.radios()}
    radios = []
    for e in site.emitters(None, own=True, neighbours=False):
        if e.index != idx:
            continue
        r = set_by_band.get(e.band)
        lim = ws.LEGAL_EIRP_DBM.get(e.band)
        radios.append(RadioPlan(e.band, e.channel, e.width, e.tx_dbm, r.channel if r else 0, r.width if r else 0,
                                lim if lim is not None and e.tx_dbm > lim + 1e-9 else None))
    if conflicts is None:
        conflicts = _conflicts_by_index(site)
    return ApPlan(ap.name, bool(ap.enabled), radios, list(conflicts.get(idx, [])) if ap.enabled else [])


_cache: dict = {}                      # the open lab only: lab id -> (stored dict, Site, conflicts, plans)


def plan_for_node(state, lab_id: str | None, key: str, label: str) -> ApPlan | None | bool:
    """The plan of a lab access point node from the lab's saved site: an ApPlan; False when the lab has no
    site yet or the node is not in it; None when there is no lab.  Cached per saved site (a save replaces the
    stored dict, so a new dict means a new plan); the channel overlap is worked out once per saved site."""
    if not lab_id:
        return None
    labs = state.data.get("labs")
    lab = labs.get(lab_id) if isinstance(labs, dict) else None
    raw = lab.get("site") if isinstance(lab, dict) else None
    if not isinstance(raw, dict):
        return False
    hit = _cache.get(lab_id)
    if hit is None or hit[0] is not raw:
        from . import wifi_site as ws
        try:
            site = ws.Site.from_dict(raw)
        except Exception:  # noqa: BLE001 - a damaged site must not break a hover card
            return False
        _cache.clear()
        hit = _cache[lab_id] = (raw, site, [None], {})
    _raw, site, conf, plans = hit
    pk = (key, label)
    if pk not in plans:
        try:
            ap = find_ap(site, key, label)
            if ap is None:
                plans[pk] = False
            else:
                if conf[0] is None:
                    conf[0] = _conflicts_by_index(site)
                plans[pk] = ap_plan(site, ap, conf[0])
        except Exception:  # noqa: BLE001
            plans[pk] = False
    return plans[pk]


def _band(b: str) -> str:
    return {"2.4": "2.4 GHz", "5": "5 GHz", "6": "6 GHz"}.get(b, b)


def _radio_text(r: RadioPlan) -> str:
    if not r.set_channel:
        ch = f"ch {r.channel} (auto)"
    elif r.set_channel != r.channel:
        ch = f"ch {r.set_channel} → {r.channel}"         # the planner moved it to a channel allowed here
    else:
        ch = f"ch {r.channel}"
    w = f"{r.width} MHz" + ("" if r.set_width else " (usual)")
    return f"{ch} · {w} · {r.tx_dbm:g} dBm"


def _limit_text(r: RadioPlan) -> str:
    return f"{_band(r.band)} EIRP {r.tx_dbm:g} dBm > {r.limit_dbm:g} dBm (Israel)"


ASIDE = "saved plan, not on the node"


def hover_section(plan):
    """The 'Wi-Fi plan' section of an access point's hover card (None when there is no lab)."""
    from .ui.hovercard_model import Row, Section
    if plan is None:
        return None
    if plan is False:
        return Section("Wi-Fi plan", note="Not in the 3D site yet: right-click > Place in the 3D site…")
    if not plan.enabled:
        return Section("Wi-Fi plan", aside="switched off in the site", note="This access point is off in the plan.")
    rows = [Row(_band(r.band), _radio_text(r), mono=True) for r in plan.radios]
    rows += [Row("Over the limit", _limit_text(r), tone="warn") for r in plan.radios if r.limit_dbm is not None]
    sec = Section("Wi-Fi plan", rows, aside=ASIDE)
    if plan.conflicts:
        sec.note = plan.conflicts[0] + (f" (+{len(plan.conflicts) - 1} more)" if len(plan.conflicts) > 1 else "")
        sec.note_tone = "warn"
    else:
        sec.note = "No channel overlap with the other access points."
    return sec


def inspector_html(plan, muted: str, warn: str) -> str:
    """The same plan for the Inspector's overview (HTML)."""
    if plan is None:
        return ""
    head = f"<b>Wi-Fi plan</b> <span style='color:{muted}'>({ASIDE})</span>"
    if plan is False:
        return (f"<b>Wi-Fi plan</b><br><span style='color:{muted}'>Not in the 3D site yet: right-click the node "
                "&gt; Place in the 3D site…</span>")
    if not plan.enabled:
        return f"{head}<br><span style='color:{muted}'>Switched off in the 3D site.</span>"
    lines = [f"{html.escape(_band(r.band))}: {html.escape(_radio_text(r))}" for r in plan.radios]
    lines += [f"<span style='color:{warn}'>Over the limit: {html.escape(_limit_text(r))}</span>"
              for r in plan.radios if r.limit_dbm is not None]
    if plan.conflicts:
        lines += [f"<span style='color:{warn}'>{html.escape(c)}</span>" for c in plan.conflicts]
    else:
        lines.append(f"<span style='color:{muted}'>No channel overlap with the other access points.</span>")
    return head + "<br>" + "<br>".join(lines)


# ------------------------------------------------------------------------- the site -> the lab (asked each time)
PLANNED = "planned"                    # extra[UNLINKED] of an access point waiting for the node made for it


def planned_without_node(site) -> list:
    """Access points of the site with no node in the lab: drawn by hand, placed by the auto-planner, or unlinked
    after their node went away.  Never a neighbour's network."""
    return [a for a in site.aps if not a.from_lab and not a.neighbour]


def node_label(name: str, taken: set[str]) -> str:
    """A CML node name for an access point name (1-63 of letters, digits, '_', '.', '-', starting with a letter
    or digit), not one of ``taken``: 'Living room AP' -> 'Living-room-AP', a second 'AP1' -> 'AP1-2'."""
    import re
    base = re.sub(r"[^A-Za-z0-9_.-]+", "-", name.strip()).strip("-")
    base = re.sub(r"^[^A-Za-z0-9]+", "", base)[:60] or "AP"
    label, n = base, 2
    while label in taken:
        label, n = f"{base[:60 - len(str(n))]}-{n}", n + 1
    return label


def plan_node_labels(aps, taken) -> list[tuple]:
    """(access point, node name) for each access point, names unique against the lab and each other."""
    taken = set(taken)
    out = []
    for a in aps:
        lbl = node_label(a.name, taken)
        taken.add(lbl)
        out.append((a, lbl))
    return out


def mark_for_nodes(pairs) -> None:
    """Before the nodes are made: each access point takes its node's name and waits, unlinked, for it; the next
    sync links it by that name (keeping its place and radios)."""
    for ap, lbl in pairs:
        ap.name = lbl
        ap.extra.pop(NODE_ID, None)
        ap.extra[UNLINKED] = ap.extra.get(UNLINKED) or PLANNED


def warn_text(plan) -> str | None:
    """One line for the canvas mark of an access point node whose plan has a problem (None = nothing to show)."""
    if not isinstance(plan, ApPlan) or not plan.enabled:
        return None
    if plan.over_limit:
        r = next(r for r in plan.radios if r.limit_dbm is not None)
        return f"Wi-Fi plan: {_limit_text(r)}"
    if plan.conflicts:
        more = f" (+{len(plan.conflicts) - 1} more)" if len(plan.conflicts) > 1 else ""
        return f"Wi-Fi plan: {plan.conflicts[0]}{more}"
    return None
