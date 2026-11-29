"""Plan and mathematically align the access points of a site: how many, exact sub-decimetre coordinates,
channels, widths and powers (numpy, no Qt).

Two workflows:

* **Custom plan** (``plan``): cover ``goal_pct`` of the customer's indoor floor at ``target_dbm`` or better
  (and optionally ``min_sinr_db`` bidirectional SNR/SINR) with as few access points as possible and no two of
  your radios sharing a channel.
* **Perfect Green Floor** (``plan_perfect_green``): align access points to sub-decimetre accuracy so 100 % of
  the reachable indoor floor is green — every point receives **≥ −55 dBm** downlink RSSI and **≥ 25 dB**
  downlink SINR and uplink SNR on the simulated phone, with zero co-channel contention.

Pipeline:
1. **Floor & geometry-aware candidates.** Indoor measuring plane (excluding 'outside' rooms and solid furniture
   at measuring height), plus ceiling spots from every room's rectangles, doorway-aligned spots and a dense
   interior grid, off walls and tall obstacles.
2. **Weighted set cover & redundancy pruning.** Greedy marginal coverage + swap/drop pruning to minimise AP count.
3. **Continuous minimax alignment.** Multi-scale pattern search (60 cm → 25 cm → 10 cm → 4 cm) centres each AP
   in its RF cell to maximise coverage, worst-case floor signal (Chebyshev minimax) and symmetric headroom.
4. **Channel colouring, width adaptation & SINR closure.** Graph colouring with 2-opt swaps, automatic width
   adaptation (80 → 40 → 20 MHz), transmit-power balancing and iterative SINR/uplink repair until every reachable
   indoor spot meets both the RSSI and bidirectional SNR/SINR targets.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from types import SimpleNamespace

import numpy as np

from . import wifi_channels as wc
from . import wifi_field as wf
from . import wifi_interference as wi
from . import wifi_link as wl
from . import wifi_site as ws

F32 = np.float32
CELLS = 10_000                    # floor points the plan is checked on
CANDIDATES = 420                  # ceiling spots tried in the discrete stage
HEADROOM_DB = 6.0                 # tie-break: margin above the target counts up to this much
WALL_CLEAR_M = 0.25               # an access point keeps this far from a wall
MIN_TX_24 = 8.0                   # dBm: 2.4 GHz radios are turned down this far before they are switched off
PERFECT_TARGET_DBM = -55.0        # Perfect Green Floor RSSI threshold (dBm)
PERFECT_MIN_SINR_DB = 25.0        # Perfect Green Floor bidirectional SNR/SINR threshold (dB)
TARGETS = [
    (-50.0, "Excellent · dark green"),
    (-55.0, "Perfect green · phone ≥ −55 dBm"),
    (-60.0, "Very good · green"),
    (-67.0, "Good · yellow-green"),
]


@dataclass
class PlanOptions:
    target_dbm: float = -60.0     # the signal every spot should get
    goal_pct: float = 98.0        # ... on this share of the indoor floor
    band: str = "5"               # the band that has to reach it (what phones use)
    dual_band: bool = True        # every access point also gets a 2.4 GHz radio (for old devices)
    tx_dbm: float = 20.0          # EIRP of the plan's band
    height: float | None = None   # mounting height (None: 30 cm under the ceiling)
    keep: bool = False            # keep your access points and add to them (else they are replaced)
    max_aps: int = 40
    min_sinr_db: float = 0.0      # > 0: also enforce downlink SINR & uplink SNR >= this (dB) everywhere
    perfect_align: bool = True    # continuous sub-decimetre minimax coordinate polishing
    model: str = "generic"        # hardware model preset (wifi_site.AP_MODELS) for newly placed APs


@dataclass
class Plan:
    aps: list                     # the site's new list of access points (yours, then the neighbours as they were)
    added: list                   # names of the access points the plan placed
    count: int                    # how many access points serve the floor (placed + kept)
    covered_pct: float            # share of the indoor floor at the target or better
    reachable_pct: float          # the most any number of access points could cover (walls can make 100 % impossible)
    target_dbm: float
    band: str
    width: int                    # channel width of the plan's band
    conflicts: list = field(default_factory=list)      # your access points that still share a channel
    neighbour_conflicts: list = field(default_factory=list)
    sinr_ok_pct: float = 0.0      # share of the floor with SINR >= sinr_target_db on the plan's band
    notes: list = field(default_factory=list)
    seconds: float = 0.0
    uplink_ok_pct: float = 0.0    # share of the floor with bidirectional (uplink+downlink) SNR >= sinr_target_db
    min_rssi_dbm: float = ws.NO_SIGNAL
    min_sinr_db: float = ws.NO_SIGNAL
    min_uplink_snr_db: float = ws.NO_SIGNAL
    sinr_target_db: float = 25.0

    def summary(self) -> str:
        band = ws.BAND_TITLES[self.band]
        n = self.count
        lines = [f"{n} access point{'s' if n != 1 else ''}: {self.covered_pct:.1f} % of the floor at "
                 f"−{abs(self.target_dbm):.0f} dBm or better on {band}"]
        if self.min_rssi_dbm > ws.NO_SIGNAL + 1.0:
            lines.append(f"Worst indoor spot: −{abs(self.min_rssi_dbm):.1f} dBm · "
                         f"SINR {self.min_sinr_db:.1f} dB · uplink SNR {self.min_uplink_snr_db:.1f} dB")
        if self.reachable_pct < 99.95:
            lines.append(f"Walls and furniture keep {100.0 - self.reachable_pct:.1f} % of the floor below it however "
                         "many access points there are; the goal counts the rest.")
        if not self.conflicts:
            lines.append(f"Channels: {self.width} MHz, no two of your access points share a channel.")
        else:
            pairs = "; ".join(f"{c.a.name} and {c.b.name} on {c.a.channel} ({c.dbm:.0f} dBm)"
                              for c in self.conflicts[:3])
            lines.append(f"Channels: {self.width} MHz. {len(self.conflicts)} pair(s) are too close to have a channel "
                         f"each and take turns: {pairs}" + (" …" if len(self.conflicts) > 3 else ""))
        if self.neighbour_conflicts:
            lines.append(f"{len(self.neighbour_conflicts)} radio(s) still hear a neighbour's network on their "
                         "channel (out of your hands).")
        lines.append(f"SINR {self.sinr_target_db:g} dB or better on {self.sinr_ok_pct:.1f} % of the floor "
                     f"(bidirectional phone link: {self.uplink_ok_pct:.1f} %).")
        lines += self.notes
        return "\n".join(lines)


# ---------------------------------------------------------------------------- the floor and the spots
def mount_height(site: ws.Site, opts: PlanOptions) -> float:
    z = opts.height if opts.height is not None else site.height - 0.3
    return ws.clamp(z, 0.5, max(0.5, site.height - 0.05))


def _plane_engine(site: ws.Site, max_cells: int = CELLS) -> tuple[wf.FieldEngine, np.ndarray]:
    """A field engine on a one-layer grid at the measuring height, and the floor mask ``[y, x]`` to cover."""
    eng = wf.FieldEngine(site)
    indoor = max(1.0, site.width * site.depth - sum((x1 - x0) * (y1 - y0) for x0, y0, x1, y1 in site.outside_rects()))
    cell = max(0.12, math.sqrt(indoor / max(400, max_cells)))
    g = wf.Grid(site.width, site.depth, site.height, max(2, round(site.width / cell)), max(2, round(site.depth / cell)), 1)
    g.zd = np.array([site.slice_z], dtype=np.float64)
    g.z = g.zd.astype(F32)
    eng.grid = g
    eng._walls = site.walls()
    mask = wf.indoor_mask(site, g)
    mask = np.ones((g.ny, g.nx), bool) if mask is None else mask.copy()
    z = site.slice_z
    for o in site.obstacles:                                  # the floor inside furniture needs no Wi-Fi
        if o.z0 <= z <= o.z0 + o.h:
            mask[np.ix_((g.yd > o.y) & (g.yd < o.y + o.d), (g.xd > o.x) & (g.xd < o.x + o.w))] = False
    return eng, mask


def _off_walls(x: float, y: float, walls, clear: float = WALL_CLEAR_M) -> bool:
    for w in walls:
        a, b = (x, y) if w.axis == "x" else (y, x)
        if abs(a - w.a) < clear and w.b0 - clear <= b <= w.b1 + clear:
            return False
    return True


def _spot_ok(site: ws.Site, x: float, y: float, z: float, outside, walls, clear: float = WALL_CLEAR_M) -> bool:
    if not (0.1 < x < site.width - 0.1 and 0.1 < y < site.depth - 0.1):
        return False
    if any(x0 <= x <= x1 and y0 <= y <= y1 for x0, y0, x1, y1 in outside):
        return False
    if any(o.x - 0.1 <= x <= o.x + o.w + 0.1 and o.y - 0.1 <= y <= o.y + o.d + 0.1 and o.z0 - 0.2 <= z <= o.z0 + o.h
           for o in site.obstacles):
        return False
    return _off_walls(x, y, walls, clear)


def candidates(site: ws.Site, z: float) -> list[tuple[float, float]]:
    """Ceiling spots an access point may take: every room's label point, doorway-aligned spots,
    room rectangle centres, and a well-spaced indoor grid (deduplicated so huge sites stay fast)."""
    outside = site.outside_rects()
    walls = site.walls()
    indoor = max(1.0, site.width * site.depth - sum((x1 - x0) * (y1 - y0) for x0, y0, x1, y1 in outside))
    step = max(0.45, math.sqrt(indoor / CANDIDATES))
    min_sep = max(0.35, step * 0.45)
    min_sep2 = min_sep * min_sep

    def ok(x: float, y: float) -> bool:
        return _spot_ok(site, x, y, z, outside, walls, WALL_CLEAR_M)

    out: list[tuple[float, float]] = []
    buckets: dict[tuple[int, int], list[tuple[float, float]]] = {}

    def add(x: float, y: float, force: bool = False) -> None:
        pt = (round(x, 2), round(y, 2))
        bx, by = int(math.floor(pt[0] / min_sep)), int(math.floor(pt[1] / min_sep))
        if not force:
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for ox, oy in buckets.get((bx + dx, by + dy), ()):
                        if (pt[0] - ox) ** 2 + (pt[1] - oy) ** 2 < min_sep2:
                            return
        else:
            if pt in buckets.get((bx, by), ()):
                return
        buckets.setdefault((bx, by), []).append(pt)
        out.append(pt)

    # 1. Every derived room's label point (always kept so no small room is missed)
    rooms = site.named_rooms()
    for room, _lb in rooms:
        x, y = room.label_point
        if ok(x, y):
            add(x, y, force=True)
    # 2. Doorway-aligned ceiling spots (0.55 m either side of open doors/passages to maximise diffraction + LoS)
    for w in walls:
        for h in w.holes:
            if h.opening.kind == "door" and (h.opening.open or h.opening.fill == "none"):
                mid = (h.d0 + h.d1) / 2.0
                for off in (-0.55, 0.55):
                    pt = (w.a + off, mid) if w.axis == "x" else (mid, w.a + off)
                    if ok(*pt):
                        add(pt[0], pt[1])
    # 3. Room rectangle centres (covers L-shaped rooms and corridors)
    for room, _lb in rooms:
        for x0, y0, x1, y1 in room.rects:
            if (x1 - x0) * (y1 - y0) >= 0.6:
                cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
                if ok(cx, cy):
                    add(cx, cy)
    # 4. Regular indoor grid
    nx, ny = max(1, int(site.width / step)), max(1, int(site.depth / step))
    for j in range(ny):
        for i in range(nx):
            x, y = (i + 0.5) * site.width / nx, (j + 0.5) * site.depth / ny
            if ok(x, y):
                add(x, y)
    return out


# ---------------------------------------------------------------------------- choosing & aligning spots
class _Cover:
    """Coverage arithmetic over the candidate signal matrix ``S[c, cell]`` (dBm) and the fixed floor ``base``."""

    def __init__(self, S: np.ndarray, base: np.ndarray, target: float):
        self.S, self.base, self.T = S, base, F32(target)
        self.ok = S >= self.T                                 # [c, cell]

    def best(self, chosen: list[int], skip: int | None = None) -> np.ndarray:
        b = self.base.copy()
        for k, c in enumerate(chosen):
            if k != skip:
                np.maximum(b, self.S[c], out=b)
        return b

    def score(self, signal: np.ndarray) -> tuple[int, float, float]:
        """(cells covered, worst-case minimax floor level, smooth headroom tie-break)."""
        cov = int((signal >= self.T).sum())
        worst = float(signal.min()) if signal.size else float(ws.NO_SIGNAL)
        head = float(np.clip(signal - self.T, -20.0, HEADROOM_DB).sum())
        return cov, worst, head

    def greedy(self, chosen: list[int], need: int, max_n: int) -> list[int]:
        cur = self.best(chosen)
        while len(chosen) < max_n:
            miss = cur < self.T
            if int((~miss).sum()) >= need:
                break
            gains = (self.ok & miss[None, :]).sum(axis=1)
            top = int(gains.max())
            if top <= 0:
                break
            tied = np.flatnonzero(gains == top)
            if len(tied) == 1:
                c = int(tied[0])
            else:
                # tie-break by lifting the worst uncovered cells & adding headroom
                best_c, best_v = int(tied[0]), -1e30
                for cand in tied:
                    trial = np.maximum(cur, self.S[cand])
                    v = float(trial.min()) * 100.0 + float(np.clip(trial - self.T, -20.0, HEADROOM_DB).mean())
                    if v > best_v:
                        best_c, best_v = int(cand), v
                c = best_c
            chosen.append(c)
            np.maximum(cur, self.S[c], out=cur)
        return chosen

    def refine(self, chosen: list[int], fixed: int, sweeps: int = 4) -> tuple[list[int], tuple]:
        """Move each (not fixed) access point to the spot that serves the floor best with the others in place."""
        chosen = list(chosen)
        for _ in range(sweeps):
            moved = False
            for k in range(fixed, len(chosen)):
                others = self.best(chosen, skip=k)
                with_each = np.maximum(self.S, others[None, :])
                cov = (with_each >= self.T).sum(axis=1)
                top = cov.max()
                tied = np.flatnonzero(cov == top)
                mins = with_each[tied].min(axis=1)
                short = np.clip(with_each[tied] - self.T, -20.0, HEADROOM_DB).mean(axis=1)
                rank = mins * F32(4.0) + short
                bi = int(np.argmax(rank))
                c = int(tied[bi])
                cur_sc = self.score(np.maximum(others, self.S[chosen[k]]))
                new_sc = (int(top), float(mins[bi]), float(np.clip(with_each[c] - self.T, -20.0, HEADROOM_DB).sum()))
                if c != chosen[k] and (new_sc[0] > cur_sc[0] or (
                        new_sc[0] == cur_sc[0] and (new_sc[1] * 4.0 + new_sc[2] / max(1, others.size))
                        > (cur_sc[1] * 4.0 + cur_sc[2] / max(1, others.size)) + 1e-4)):
                    chosen[k] = c
                    moved = True
            if not moved:
                break
        return chosen, self.score(self.best(chosen))


def _polish_positions(site: ws.Site, coords: list[tuple[float, float]], z: float, tx_dbm: float,
                      base: np.ndarray, target: float, field_of, outside, walls,
                      passes: int = 2, fields: list[np.ndarray] | None = None,
                      only_indices: list[int] | None = None,
                      progress_cb=None) -> tuple[list[tuple[float, float]], list[np.ndarray]]:
    """Continuous sub-decimetre minimax coordinate alignment.
    Maximises: (1) cells >= target, (2) worst-case + 1st-percentile floor signal, (3) symmetric headroom."""
    n = len(coords)
    if n == 0:
        return [], []
    fields = list(fields) if fields is not None else [field_of(x, y, z, tx_dbm) for x, y in coords]
    T = F32(target)
    cardinals = ((1.0, 0.0), (-1.0, 0.0), (0.0, 1.0), (0.0, -1.0))
    diagonals = ((0.7071, 0.7071), (-0.7071, 0.7071), (0.7071, -0.7071), (-0.7071, -0.7071))
    adj_diag = {
        (1.0, 0.0): ((0.7071, 0.7071), (0.7071, -0.7071)),
        (-1.0, 0.0): ((-0.7071, 0.7071), (-0.7071, -0.7071)),
        (0.0, 1.0): ((0.7071, 0.7071), (-0.7071, 0.7071)),
        (0.0, -1.0): ((0.7071, -0.7071), (-0.7071, -0.7071)),
    }

    def obj(sig: np.ndarray) -> tuple[int, float]:
        cov = int((sig >= T).sum())
        w_min = float(sig.min())
        p01 = float(np.percentile(sig, 1.0)) if sig.size >= 100 else w_min
        head = float(np.clip(sig - T, -20.0, HEADROOM_DB + 2.0).mean())
        return cov, 2.5 * w_min + 1.5 * p01 + head

    pts = list(coords)
    indices = list(range(n)) if only_indices is None else list(only_indices)
    if only_indices is not None:
        steps = (0.55, 0.20, 0.06)
    elif n <= 10:
        steps = (0.55, 0.22, 0.08, 0.04)
    elif n <= 20:
        steps = (0.55, 0.20, 0.06)
    else:
        steps = (0.50, 0.15)
    total_work = max(1, passes * len(indices))
    done_work = 0

    for _p in range(passes):
        any_moved = False
        for k in indices:
            others = base.copy()
            for j in range(n):
                if j != k:
                    np.maximum(others, fields[j], out=others)
            cur_x, cur_y = pts[k]
            cur_f = fields[k]
            cur_sc = obj(np.maximum(others, cur_f))
            for st in steps:
                for _it in range(2):
                    best_step = None
                    best_card = None
                    for dx, dy in cardinals:
                        nx_, ny_ = cur_x + dx * st, cur_y + dy * st
                        if not _spot_ok(site, nx_, ny_, z, outside, walls, WALL_CLEAR_M):
                            continue
                        tf = field_of(nx_, ny_, z, tx_dbm)
                        sc = obj(np.maximum(others, tf))
                        if sc[0] > cur_sc[0] or (sc[0] == cur_sc[0] and sc[1] > cur_sc[1] + 1e-4):
                            if best_step is None or sc[0] > best_step[0][0] or (
                                    sc[0] == best_step[0][0] and sc[1] > best_step[0][1]):
                                best_step = (sc, nx_, ny_, tf)
                                best_card = (dx, dy)
                    for dx, dy in (adj_diag[best_card] if best_card is not None else diagonals):
                        nx_, ny_ = cur_x + dx * st, cur_y + dy * st
                        if not _spot_ok(site, nx_, ny_, z, outside, walls, WALL_CLEAR_M):
                            continue
                        tf = field_of(nx_, ny_, z, tx_dbm)
                        sc = obj(np.maximum(others, tf))
                        if sc[0] > cur_sc[0] or (sc[0] == cur_sc[0] and sc[1] > cur_sc[1] + 1e-4):
                            if best_step is None or sc[0] > best_step[0][0] or (
                                    sc[0] == best_step[0][0] and sc[1] > best_step[0][1]):
                                best_step = (sc, nx_, ny_, tf)
                    if best_step is None:
                        break
                    cur_sc, cur_x, cur_y, cur_f = best_step
                    any_moved = True
            pts[k] = (round(cur_x, 2), round(cur_y, 2))
            fields[k] = cur_f
            done_work += 1
            if progress_cb is not None:
                progress_cb(done_work, total_work, k + 1, n)
        if not any_moved:
            break
    return pts, fields


def _room_name(site: ws.Site, x: float, y: float) -> str:
    for room, lb in site.named_rooms():
        if lb is not None and room.contains(x, y):
            return lb.name
    return ""


def _names(site: ws.Site, spots: list, taken: set) -> list[str]:
    out = []
    for n, (x, y) in enumerate(spots, 1):
        room = _room_name(site, x, y)
        name = f"AP {room}" if room else f"AP{n}"
        k = 2
        base = name
        while name in taken:
            name = f"{base} {k}"
            k += 1
        taken.add(name)
        out.append(name)
    return out


# ---------------------------------------------------------------------------- channels & floor evaluation
def _own_conflicts(site: ws.Site, band: str, walls) -> tuple[list, list]:
    own, theirs = [], []
    for c in wi.channel_conflicts(site, walls):
        if c.a.band != band:
            continue
        (theirs if c.b.neighbour else own).append(c)
    return own, theirs


def _channels(site: ws.Site, opts: PlanOptions, placed: set, notes: list,
              force_width: int | None = None, run_24: bool = True,
              walls=None) -> tuple[int, list, list]:
    """Channels for every radio; the widest width of the plan's band with no two of your radios sharing one."""
    walls = site.walls() if walls is None else walls
    band = opts.band
    widths = [w for w in (80, 40, 20) if w in wc.WIDTHS[band]] if band != "2.4" else [20]
    if force_width is not None and force_width in widths:
        widths = [w for w in widths if w <= force_width]
    chosen = widths[-1]
    own: list = []
    theirs: list = []
    for w in widths:
        for i in placed:
            site.aps[i].set_radio(band, True, width=w, channel=0)
        wi.auto_channels(site, bands=[band], walls=walls)
        own, theirs = _own_conflicts(site, band, walls)
        chosen = w
        if not own:
            break
    if chosen != (80 if band != "2.4" else 20) and not any(f"{chosen} MHz" in n for n in notes):
        notes.append(f"{ws.BAND_TITLES[band]} at {chosen} MHz: wider channels would make access points share.")
    for i in placed:                                          # stay under what the channel allows
        ap = site.aps[i]
        r = ap.radio(band)
        if r is not None:
            ap.set_radio(band, True, tx_dbm=min(r.tx_dbm, wc.legal_eirp(band, r.channel, r.width)))
    if run_24 and opts.dual_band and band != "2.4":
        _quiet_24(site, placed, walls, notes)
    return chosen, own, theirs


def _quiet_24(site: ws.Site, placed: set, walls, notes: list) -> None:
    """2.4 GHz has three channels that do not overlap: turn down, then switch off, the radios that would share.
    Caches the 2.4 GHz unit-power path-loss matrix once so up to 60 rounds finish in milliseconds."""
    ems = site.emitters("2.4", own=True, neighbours=True)
    own = [e for e in ems if not e.neighbour]
    if not own:
        return
    others = [e for e in ems if e.neighbour]
    n = len(own)

    def _unit(e: ws.Emitter, tx: float) -> ws.Emitter:
        return ws.Emitter(e.name, e.x, e.y, e.z, tx, "2.4", 0, e.width, e.neighbour, e.index, e.mount)

    unit_own = [_unit(e, 0.0) for e in own]
    unit_other = [_unit(e, e.tx_dbm) for e in others]
    unit_db = [[0.0 if i == j else site.rssi(unit_own[j], (a.x, a.y, a.z), walls)
                for j in range(n)] for i, a in enumerate(own)]
    other_lin = [[wi._lin(site.rssi(unit_other[k], (a.x, a.y, a.z), walls))
                  for k in range(len(others))] for a in own]
    other_ch_w = [(e.channel, e.width) for e in others]
    cands = [wc.plan_channels("2.4", e.width) or [e.channel] for e in own]
    chan = [e.channel if e.channel in c else c[0] for e, c in zip(own, cands)]
    tx = [float(e.tx_dbm) for e in own]
    active = [True] * n

    ov_cache: dict[tuple[int, int, int, int], tuple[float, int]] = {}

    def _ov_bo(ch_b: int, w_b: int, ch_a: int, w_a: int) -> tuple[float, int]:
        key = (ch_b, w_b, ch_a, w_a)
        val = ov_cache.get(key)
        if val is None:
            fb, fa = wc.centre_mhz("2.4", ch_b, w_b), wc.centre_mhz("2.4", ch_a, w_a)
            ov = wc.overlap_db(fb, w_b, fa, w_a)
            half = (w_a + w_b) / 2.0
            bo = 2 if abs(fa - fb) < 1.0 else (1 if abs(fa - fb) < half - 2.0 else 0)
            val = (ov, bo)
            ov_cache[key] = val
        return val

    off: list[str] = []
    lowered: set[str] = set()
    for _round in range(60):
        act_idx = [i for i in range(n) if active[i]]
        if len(act_idx) <= 1:
            break
        m = len(act_idx)
        g_own = [[0.0 if a == b else wi._lin(unit_db[act_idx[a]][act_idx[b]] + tx[act_idx[b]])
                  for b in range(m)] for a in range(m)]
        g_other = [other_lin[i] for i in act_idx]
        sub_ch = wi._solve_channels("2.4", [own[i].width for i in act_idx], [cands[i] for i in act_idx],
                                    [chan[i] for i in act_idx], g_own, other_ch_w, g_other)
        for pos, i in enumerate(act_idx):
            chan[i] = sub_ch[pos]

        tally: dict[int, int] = {}
        for pos_a, ia in enumerate(act_idx):
            ea = own[ia]
            for pos_b in range(pos_a + 1, m):
                ib = act_idx[pos_b]
                eb = own[ib]
                if ea.index not in placed and eb.index not in placed:
                    continue
                if eb.index < ea.index:
                    ia_, ib_, ea_, eb_ = ib, ia, eb, ea
                else:
                    ia_, ib_, ea_, eb_ = ia, ib, ea, eb
                ov, bo = _ov_bo(chan[ib_], eb_.width, chan[ia_], ea_.width)
                if ov <= wc.NO_OVERLAP_DB:
                    continue
                if wi.shares(unit_db[ia_][ib_] + tx[ib_], ov, bo):
                    if ea_.index in placed:
                        tally[ia_] = tally.get(ia_, 0) + 1
                    if eb_.index in placed:
                        tally[ib_] = tally.get(ib_, 0) + 1
        if not tally:
            break
        pick = max(tally, key=lambda idx: (tally[idx], tx[idx]))
        if tx[pick] - 3.0 >= MIN_TX_24:
            tx[pick] -= 3.0
            lowered.add(own[pick].name)
        else:
            active[pick] = False
            off.append(own[pick].name)

    for i, e in enumerate(own):
        ap = site.aps[e.index]
        if active[i]:
            ap.set_radio("2.4", True, channel=chan[i], tx_dbm=tx[i])
        else:
            ap.set_radio("2.4", False)
    if any(active):
        wi.auto_channels(site, bands=["2.4"], walls=walls)
    if off:
        notes.append("2.4 GHz switched off on " + (", ".join(off) if len(off) <= 4 else f"{len(off)} access points")
                     + " (it would share one of its three channels).")
    turned = sorted(lowered - set(off))
    if turned:
        notes.append("2.4 GHz turned down on " + (", ".join(turned) if len(turned) <= 4
                     else f"{len(turned)} access points") + " so neighbouring cells do not share.")


def _evaluate_floor(work: ws.Site, eng: wf.FieldEngine, mask: np.ndarray, band: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return ``(signal, down_sinr, bidir_snr)`` on the masked indoor floor cells for ``band``."""
    cells = int(mask.sum())
    items = []
    for e in work.emitters(band, own=True, neighbours=True):
        v = eng.ap_field(e)[0]
        items.append((e, v[None]))
    m = wi.Metrics(items, (1, eng.grid.ny, eng.grid.nx))
    sig = m.signal[0][mask]
    sinr = m.sinr[0][mask]
    serv = m.serving[0][mask]
    # bidirectional (weaker of downlink & uplink) SINR per cell
    client_eirp = wl.CLIENT_EIRP_DBM.get(band, 15.0)
    up_gap = np.zeros(cells, F32)
    for idx, (e, _v) in enumerate(items):
        gap = max(0.0, float(e.tx_dbm) - client_eirp)
        if gap > 0.0:
            up_gap[serv == idx] = F32(gap)
    bidir = sinr - up_gap
    return sig, sinr, bidir


# ---------------------------------------------------------------------------- the planner
def plan(site: ws.Site, opts: PlanOptions | None = None, progress=None) -> Plan:
    """Work out and align the access points for ``site`` (which is not changed).
    ``progress`` (optional) is called with (fraction 0..1, what is being done); returning False stops early."""
    opts = opts or PlanOptions()
    t0 = time.monotonic()
    band = opts.band if opts.band in ws.BANDS else "5"
    z = mount_height(site, opts)
    sinr_goal = float(opts.min_sinr_db) if opts.min_sinr_db > 0.0 else 0.0
    sinr_report = sinr_goal if sinr_goal > 0.0 else 25.0

    def tell(f: float, what: str) -> None:
        if progress is not None and progress(f, what) is False:
            raise InterruptedError("stopped")

    work = ws.Site.from_dict(site.to_dict())
    kept = [a for a in work.aps if a.neighbour or a.from_lab or opts.keep]
    work.aps = kept
    max_cells = 6_000 if len(work.partitions) > 50 else CELLS
    eng, mask = _plane_engine(work, max_cells=max_cells)
    cells = int(mask.sum())
    if cells == 0:
        raise ValueError("there is no indoor floor to cover")
    outside = work.outside_rects()
    walls = work.walls()

    ap_model = opts.model if opts.model in ws.AP_MODELS else "generic"
    ap_mount = ws.AP_MODELS[ap_model].mount

    def field_of(x: float, y: float, zz: float, tx: float) -> np.ndarray:
        e = SimpleNamespace(x=x, y=y, z=zz, tx_dbm=tx, band=band, channel=0, width=0, mount=ap_mount)
        return eng.ap_field(e)[0][mask]

    # Effective RSSI target accounts for uplink SNR when min_sinr_db is enforced
    eff_target = float(opts.target_dbm)
    if sinr_goal > 0.0:
        init_w = 80 if band != "2.4" else 20
        uplink_gap = max(0.0, float(opts.tx_dbm) - wl.CLIENT_EIRP_DBM.get(band, 15.0))
        eff_target = max(eff_target, wi.noise_dbm(init_w) + sinr_goal + uplink_gap)

    base = np.full(cells, ws.NO_SIGNAL, F32)
    for e in work.emitters(band):
        np.maximum(base, eng.ap_field(e)[0][mask], out=base)

    tell(0.02, "finding where access points can go")
    spots = candidates(work, z)
    if not spots:
        raise ValueError("no place on the ceiling is clear of walls and furniture")
    S = np.empty((len(spots), cells), F32)
    for k, (x, y) in enumerate(spots):
        S[k] = field_of(x, y, z, opts.tx_dbm)
        if k % 12 == 0:
            tell(0.05 + 0.45 * k / len(spots), f"working out the signal from spot {k + 1} of {len(spots)}")
    cov = _Cover(S, base, eff_target)
    reach = np.maximum(S.max(axis=0), base)
    reachable = int((reach >= cov.T).sum())
    need = int(math.ceil(cells * opts.goal_pct / 100.0))
    if reachable < need:
        need = int(math.ceil(reachable * opts.goal_pct / 100.0))

    tell(0.55, "choosing the fewest access points")
    chosen = cov.greedy([], need, opts.max_aps)
    chosen, sc = cov.refine(chosen, 0)

    # Prune redundant APs as long as coverage goal still holds
    while len(chosen) > 1:
        tell(0.65, f"trying {len(chosen) - 1} access points")
        signal = cov.best(chosen)
        unique = []
        for k in range(len(chosen)):
            alone = cov.best(chosen, skip=k)
            unique.append(int(((signal >= cov.T) & (alone < cov.T)).sum()))
        done = False
        for k in sorted(range(len(chosen)), key=lambda k: unique[k])[:6 if len(chosen) <= 10 else 3]:
            trial, tsc = cov.refine(chosen[:k] + chosen[k + 1:], 0, sweeps=3)
            if tsc[0] >= need:
                chosen, sc, done = trial, tsc, True
                break
        if not done:
            break

    placed_spots = [spots[c] for c in chosen]
    aligned_fields = [S[c] for c in chosen]
    # Continuous sub-decimetre minimax coordinate alignment
    if opts.perfect_align and placed_spots:
        tell(0.72, "aligning access points to sub-decimetre accuracy")

        def _polish_cb(done: int, total: int, ap_i: int, ap_n: int) -> None:
            tell(0.72 + 0.12 * done / total, f"aligning access point {ap_i} of {ap_n}")

        placed_spots, aligned_fields = _polish_positions(
            work, placed_spots, z, opts.tx_dbm, base, eff_target, field_of, outside, walls,
            passes=2 if len(placed_spots) <= 10 else 1, fields=aligned_fields, progress_cb=_polish_cb)
        # Try one more prune pass now that continuous alignment lifted cell edges
        if len(placed_spots) > 1:
            combined = base.copy()
            for f in aligned_fields:
                np.maximum(combined, f, out=combined)
            unique = []
            for k in range(len(placed_spots)):
                alone = base.copy()
                for j, f in enumerate(aligned_fields):
                    if j != k:
                        np.maximum(alone, f, out=alone)
                unique.append(int(((combined >= cov.T) & (alone < cov.T)).sum()))
            for k in sorted(range(len(placed_spots)), key=lambda k: unique[k])[:3]:
                if unique[k] == 0:
                    del placed_spots[k]
                    del aligned_fields[k]
                    break

    def _build_work(spot_list: list[tuple[float, float]]) -> tuple[ws.Site, list[str], set[int]]:
        w_site = ws.Site.from_dict(site.to_dict())
        w_site.aps = [a for a in w_site.aps if a.neighbour or a.from_lab or opts.keep]
        nm = _names(w_site, spot_list, {a.name for a in w_site.aps})
        for (x, y), name in zip(spot_list, nm):
            ap = ws.AccessPoint(name, x, y, z, opts.tx_dbm, band, mount=ap_mount, model=ap_model)
            if opts.dual_band and band != "2.4":
                ap.set_radio("2.4", True, tx_dbm=min(opts.tx_dbm, ws.LEGAL_EIRP_DBM["2.4"]))
            w_site.aps.append(ap)
        own_first = [a for a in w_site.aps if not a.neighbour]
        w_site.aps = own_first + [a for a in w_site.aps if a.neighbour]
        pl = {i for i, a in enumerate(w_site.aps) if a.name in set(nm)}
        return w_site, nm, pl

    tell(0.85, "picking channels and verifying SINR")
    work, names, placed = _build_work(placed_spots)
    notes: list[str] = []
    width, own, theirs = _channels(work, opts, placed, notes, run_24=False, walls=walls)
    final, sinr, bidir = _evaluate_floor(work, eng, mask, band)

    # SINR & bidirectional SNR closure loop (when min_sinr_db is requested)
    if sinr_goal > 0.0:
        for repair_i in range(12):
            bad = (final < F32(opts.target_dbm)) | (sinr < F32(sinr_goal)) | (bidir < F32(sinr_goal))
            bad_reach = bad & (reach >= F32(opts.target_dbm))
            if int((~bad).sum()) >= need or not bad_reach.any():
                break
            frac = 0.87 + 0.09 * repair_i / 12.0
            # First try narrowing channel width to reduce thermal noise & eliminate co-channel/adjacent interference
            if band != "2.4" and width > 20:
                next_w = 40 if width == 80 else 20
                tell(frac, f"trying {next_w} MHz channels for cleaner SNR")
                trial_notes: list[str] = []
                tw, town, ttheirs = _channels(work, opts, placed, trial_notes, force_width=next_w,
                                              run_24=False, walls=walls)
                t_fin, t_sinr, t_bidir = _evaluate_floor(work, eng, mask, band)
                t_ok = int(((t_fin >= F32(opts.target_dbm)) & (t_sinr >= F32(sinr_goal))
                            & (t_bidir >= F32(sinr_goal))).sum())
                cur_ok = int((~bad).sum())
                if t_ok > cur_ok or float(t_bidir.min()) > float(bidir.min()) + 0.5:
                    width, own, theirs = tw, town, ttheirs
                    final, sinr, bidir = t_fin, t_sinr, t_bidir
                    notes = trial_notes
                    continue
                else:
                    # restore previous width
                    width, own, theirs = _channels(work, opts, placed, notes, force_width=width,
                                                   run_24=False, walls=walls)
            if len(placed_spots) >= opts.max_aps:
                break
            # Add an AP targeting the worst failing reachable cells (e.g. near a neighbour or tricky corner)
            tell(frac, f"closing coverage / SNR gap ({len(placed_spots) + 1} APs)")
            # Score every candidate spot by how strongly it lifts failing cells
            fail_idx = np.flatnonzero(bad_reach)
            fail_S = S[:, fail_idx]
            # Pick candidate that fixes the most failing cells (tie-break: highest signal at worst failing cell)
            worst_i = int(fail_idx[int(np.argmin(np.minimum(final[fail_idx] - opts.target_dbm,
                                                            bidir[fail_idx] - sinr_goal)))])
            fixes = (fail_S >= F32(eff_target)).sum(axis=1)
            if int(fixes.max()) > 0:
                top_f = fixes.max()
                tied = np.flatnonzero(fixes == top_f)
                best_c = int(tied[int(np.argmax(S[tied, worst_i]))])
            else:
                best_c = int(np.argmax(S[:, worst_i]))
            if spots[best_c] in placed_spots:
                break
            placed_spots.append(spots[best_c])
            aligned_fields.append(S[best_c])
            # Polish ONLY the newly added AP locally so it aligns cleanly with the rest
            if opts.perfect_align:
                placed_spots, aligned_fields = _polish_positions(
                    work, placed_spots, z, opts.tx_dbm, base, eff_target, field_of, outside, walls,
                    passes=1, fields=aligned_fields, only_indices=[len(placed_spots) - 1])
            work, names, placed = _build_work(placed_spots)
            notes = []
            width, own, theirs = _channels(work, opts, placed, notes, force_width=width,
                                           run_24=False, walls=walls)
            final, sinr, bidir = _evaluate_floor(work, eng, mask, band)

    # Tune 2.4 GHz radios once, after the primary band layout is final
    if opts.dual_band and band != "2.4":
        tell(0.97, "tuning 2.4 GHz channels")
        _quiet_24(work, placed, walls, notes)

    # Final verification on the full-resolution indoor floor plane
    tell(0.98, "verifying full floor coverage")
    ver_eng, ver_mask = (eng, mask) if max_cells == CELLS else _plane_engine(work, max_cells=CELLS)
    v_final, v_sinr, v_bidir = _evaluate_floor(work, ver_eng, ver_mask, band)
    v_cells = int(ver_mask.sum())
    tell(1.0, "done")

    if int((v_final >= F32(opts.target_dbm)).sum()) < int(math.ceil(v_cells * opts.goal_pct / 100.0)) \
            and len(placed_spots) >= opts.max_aps:
        notes.append(f"Stopped at {opts.max_aps} access points: the goal needs more.")

    return Plan(
        aps=work.aps,
        added=names,
        count=len([a for a in work.aps if not a.neighbour and a.enabled]),
        covered_pct=100.0 * float((v_final >= F32(opts.target_dbm)).sum()) / max(1, v_cells),
        reachable_pct=100.0 * reachable / cells,
        target_dbm=opts.target_dbm,
        band=band,
        width=width,
        conflicts=own,
        neighbour_conflicts=theirs,
        sinr_ok_pct=100.0 * float((v_sinr >= F32(sinr_report)).sum()) / max(1, v_cells),
        notes=notes,
        seconds=time.monotonic() - t0,
        uplink_ok_pct=100.0 * float((v_bidir >= F32(sinr_report)).sum()) / max(1, v_cells),
        min_rssi_dbm=float(v_final.min()) if v_final.size else ws.NO_SIGNAL,
        min_sinr_db=float(v_sinr.min()) if v_sinr.size else ws.NO_SIGNAL,
        min_uplink_snr_db=float(v_bidir.min()) if v_bidir.size else ws.NO_SIGNAL,
        sinr_target_db=sinr_report,
    )


def plan_perfect_green(site: ws.Site, band: str = "5", dual_band: bool = True, height: float | None = None,
                       keep: bool = False, progress=None, model: str = "generic") -> Plan:
    """One-click Perfect Green Floor optimizer: aligns access points so 100 % of the reachable indoor floor
    receives >= -55 dBm downlink RSSI and >= 25 dB bidirectional SNR/SINR on the simulated phone, with balanced
    20 dBm EIRP (so the phone's 15 dBm uplink never starves) and zero co-channel contention."""
    opts = PlanOptions(
        target_dbm=PERFECT_TARGET_DBM,
        goal_pct=100.0,
        band=band,
        dual_band=dual_band,
        tx_dbm=20.0,
        height=height,
        keep=keep,
        max_aps=60,
        min_sinr_db=PERFECT_MIN_SINR_DB,
        perfect_align=True,
        model=model,
    )
    return plan(site, opts, progress=progress)
