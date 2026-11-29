"""Interference between the radios of a site (no Qt).

Every radio that transmits is an ``Emitter`` (``Site.emitters``): your access points' radios and the
neighbours' networks.  At a point, on one band:

* **Serving radio**: the strongest of your radios (a neighbour's network never serves you).
* **Interference**: the power of every other radio on the band, each times the share of its spectrum that lands
  in the serving channel (``wifi_channels.overlap_db``).  Same channel: all of it; channels 1 and 6 at
  2.4 GHz: about 1/1000.
* **SINR** = signal - (noise + interference), in dB.  Noise: -95 dBm in 20 MHz, +3 dB per doubling of the width.
* **Sharing the channel**: the radios a device here *waits for* before it may talk (802.11 clear channel
  assessment): a radio on the same channel heard at -82 dBm or more, or any radio whose energy in the channel
  reaches -62 dBm.  Every one of them takes airtime: two access points on one channel each get about half.

What is not counted: who is actually busy (the model assumes every radio transmits; real networks are idle much
of the time, so the SINR is the bad hour), clients' own transmissions, microwave ovens, Bluetooth and radar.

``Metrics`` gives the same numbers for a whole voxel volume (numpy), from the field engine's per-radio volumes;
``reading`` is the point-by-point reference the tests compare it with.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from . import wifi_channels as wc
from . import wifi_link as wl
from . import wifi_site as ws

CCA_PD_DBM = -82.0                # IEEE 802.11 primary 20 MHz preamble-detect CCA threshold
CCA_SEC_DBM = -72.0               # IEEE 802.11 secondary 20 MHz energy-detect CCA threshold
CCA_ED_DBM = -62.0                # non-Wi-Fi / adjacent-channel energy-detect CCA threshold
SAME_CHANNEL_DB = -3.0            # overlap above this: the other radio is on the same channel (its preamble decodes)
NO_DBM = ws.NO_SIGNAL
F32 = np.float32


def noise_dbm(width: int) -> float:
    return wl.NOISE_20MHZ_DBM + 10.0 * math.log10(max(20, int(width)) / 20.0)


def shares(level_dbm: float, overlap_db: float, block_overlap: int = 0) -> bool:
    """True when a radio whose power here is ``level_dbm`` and whose spectrum lands ``overlap_db`` in my
    channel makes my radio wait (it takes airtime from me).  ``block_overlap`` (0/1/2 from
    ``wifi_channels.blocks_overlap``) applies IEEE 802.11 primary (-82 dBm) and secondary (-72 dBm) CCA."""
    inside = level_dbm + overlap_db
    if inside >= CCA_ED_DBM:
        return True
    if (block_overlap >= 2 or overlap_db >= SAME_CHANNEL_DB) and inside >= CCA_PD_DBM:
        return True
    if block_overlap == 1 and inside >= CCA_SEC_DBM:
        return True
    return False


def _db(lin: float) -> float:
    return 10.0 * math.log10(lin) if lin > 0.0 else NO_DBM


def _lin(dbm: float) -> float:
    return 10.0 ** (dbm / 10.0) if dbm > NO_DBM else 0.0


# ---------------------------------------------------------------------------- one point
@dataclass
class Reading:
    band: str | None
    signal: float = NO_DBM                     # dBm of the serving radio
    serving: ws.Emitter | None = None
    interference: float = NO_DBM               # dBm that lands in the serving channel from everyone else
    noise: float = wl.NOISE_20MHZ_DBM
    sinr: float = NO_DBM                       # dB
    sharing: list = field(default_factory=list)   # [(Emitter, dBm in my channel)] the radios a device here waits for
    heard: list = field(default_factory=list)     # [(Emitter, dBm)] every radio on the band, strongest first

    def sharing_text(self) -> str:
        """'shares channel 36 with AP2 (−71 dBm), Neighbour (−80 dBm)' or 'channel 36 to itself'."""
        if self.serving is None:
            return ""
        ch = self.serving.channel
        if not self.sharing:
            return f"channel {ch} to itself"
        who = ", ".join(f"{e.name}{' (neighbour)' if e.neighbour else ''} {_fmt(v)}" for e, v in self.sharing[:3])
        more = f" and {len(self.sharing) - 3} more" if len(self.sharing) > 3 else ""
        return f"shares channel {ch} with {who}{more}"


def _fmt(v: float) -> str:
    return f"−{abs(v):.0f} dBm" if v < 0 else f"{v:.0f} dBm"


def reading(site: ws.Site, pt: tuple, band: str, walls=None, emitters=None) -> Reading:
    """Signal, interference, SINR and the radios sharing the channel at ``pt`` on one band."""
    walls = site.walls() if walls is None else walls
    ems = site.emitters(band, own=True, neighbours=True) if emitters is None else emitters
    heard = sorted(((e, site.rssi(e, pt, walls)) for e in ems), key=lambda t: -t[1])
    out = Reading(band, heard=heard)
    own = [(e, v) for e, v in heard if not e.neighbour]
    if not own:
        return out
    s, sv = own[0]
    out.signal, out.serving, out.noise = sv, s, noise_dbm(s.width)
    inter = 0.0
    for e, v in heard:
        if e is s:
            continue
        ov = wc.radio_overlap_db(e, s)
        inter += _lin(v + ov)
        if shares(v, ov, wc.blocks_overlap(e, s)):
            out.sharing.append((e, v + ov))
    out.interference = _db(inter)
    out.sinr = sv - _db(_lin(out.noise) + inter)
    return out


def best_reading(site: ws.Site, pt: tuple, band: str | None = None, walls=None) -> Reading:
    """``reading`` on ``band``, or with ``band`` None on the band with the best SINR (a phone picks it)."""
    if band is not None:
        return reading(site, pt, band, walls)
    walls = site.walls() if walls is None else walls
    best = Reading(None)
    for b in ws.BANDS:
        r = reading(site, pt, b, walls)
        if r.serving is not None and (best.serving is None or r.sinr > best.sinr):
            best = r
    return best


def spectrum(site: ws.Site, pt: tuple, band: str, walls=None) -> list[tuple]:
    """Every radio on ``band`` as heard at ``pt``: [(Emitter, dBm)], strongest first (a Wi-Fi analyser)."""
    return reading(site, pt, band, walls).heard


def channel_level(site: ws.Site, pt: tuple, band: str, ch: int, width: int = 20, walls=None) -> float:
    """Total power (dBm) every radio puts into channel ``ch`` (``width`` MHz) at ``pt``."""
    walls = site.walls() if walls is None else walls
    total = 0.0
    for e in site.emitters(band, own=True, neighbours=True):
        total += _lin(site.rssi(e, pt, walls) + wc.channel_overlap_db(e, band, ch, width))
    return _db(total)


_LN10_10 = F32(0.1 * math.log(10.0))
_TEN_INV_LN10 = F32(10.0 / math.log(10.0))


# ---------------------------------------------------------------------------- whole volumes (numpy)
def _lin_arr(v: np.ndarray) -> np.ndarray:
    out = np.exp(v * _LN10_10)
    out[v <= NO_DBM] = 0.0
    return out


def _db_arr(lin: np.ndarray) -> np.ndarray:
    with np.errstate(divide="ignore"):
        out = (_TEN_INV_LN10 * np.log(lin)).astype(F32)
    out[~(lin > 0.0)] = NO_DBM
    return out


class Metrics:
    """Serving signal, SINR and the number of radios sharing the channel over a volume, on one band, from
    ``items`` = [(Emitter, dBm volume)] (your radios and the neighbours' on that band)."""

    def __init__(self, items: list[tuple], shape: tuple):
        self.items = items
        own = [(k, e, v) for k, (e, v) in enumerate(items) if not e.neighbour]
        self.signal = np.full(shape, NO_DBM, F32)
        self.sinr = np.full(shape, NO_DBM, F32)
        self.sharing = np.zeros(shape, F32)
        self.interference = np.full(shape, NO_DBM, F32)
        self.serving = np.full(shape, -1, np.int16)            # index into items
        if not own:
            return
        stack = np.stack([v for _k, _e, v in own])
        pick = np.argmax(stack, axis=0)
        self.signal = np.take_along_axis(stack, pick[None], 0)[0].astype(F32)
        lins = [_lin_arr(v) for _e, v in items]
        for j, (k, s, _v) in enumerate(own):
            here = pick == j
            if not here.any():
                continue
            self.serving[here] = k
            inter = np.zeros(shape, F32)
            count = np.zeros(shape, F32)
            for m, (e, v) in enumerate(items):
                if m == k:
                    continue
                ov = wc.radio_overlap_db(e, s)
                if ov <= wc.NO_OVERLAP_DB:
                    continue
                inter += lins[m] * F32(10.0 ** (ov / 10.0))
                inside = v + F32(ov)
                bo = wc.blocks_overlap(e, s)
                share = inside >= F32(CCA_ED_DBM)
                if bo >= 2 or ov >= SAME_CHANNEL_DB:
                    share |= inside >= F32(CCA_PD_DBM)
                elif bo == 1:
                    share |= inside >= F32(CCA_SEC_DBM)
                count += share
            n = F32(10.0 ** (noise_dbm(s.width) / 10.0))
            sinr = self.signal - _db_arr(inter + n)
            self.sinr[here] = sinr[here]
            self.sharing[here] = count[here]
            self.interference[here] = _db_arr(inter)[here]


def combine(per_band: list[Metrics], shape: tuple) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(signal, SINR, sharing) over several bands: the band with the best SINR wins at every voxel (a phone
    picks it); the signal is the strongest of any band."""
    signal = np.full(shape, NO_DBM, F32)
    sinr = np.full(shape, NO_DBM, F32)
    count = np.zeros(shape, F32)
    for m in per_band:
        np.maximum(signal, m.signal, out=signal)
        better = m.sinr > sinr
        sinr[better] = m.sinr[better]
        count[better] = m.sharing[better]
    return signal, sinr, count


def channel_load(items: list[tuple], band: str, ch: int, width: int, shape: tuple) -> np.ndarray:
    """dBm that every radio of ``items`` puts into channel ``ch`` (``width`` MHz) of ``band``, per voxel."""
    total = np.zeros(shape, F32)
    for e, v in items:
        ov = wc.channel_overlap_db(e, band, ch, width)
        if ov > wc.NO_OVERLAP_DB:
            total += _lin_arr(v) * F32(10.0 ** (ov / 10.0))
    return _db_arr(total)


# ---------------------------------------------------------------------------- the channel plan
@dataclass(frozen=True)
class Conflict:
    a: ws.Emitter                 # your radio
    b: ws.Emitter                 # the radio it waits for (yours or a neighbour's)
    dbm: float                    # b's power in a's channel, at a

    def text(self) -> str:
        band = ws.BAND_TITLES[self.a.band]
        if self.b.neighbour:
            return (f"{self.a.name} hears the neighbours' {self.b.name} in its channel {self.a.channel} ({band}) at "
                    f"{_fmt(self.dbm)}: they share the airtime")
        return (f"{self.a.name} and {self.b.name} overlap on channel {self.a.channel} ({band}) and hear each other at "
                f"{_fmt(self.dbm)}: they take turns on the air. Auto channels may separate them")


def channel_conflicts(site: ws.Site, walls=None) -> list[Conflict]:
    """Pairs of radios where one makes the other wait (``shares``), access point to access point."""
    walls = site.walls() if walls is None else walls
    out = []
    for band in ws.BANDS:
        ems = site.emitters(band, own=True, neighbours=True)
        for a in ems:
            if a.neighbour:
                continue
            for b in ems:
                if b is a or (not b.neighbour and b.index < a.index):
                    continue                                   # one line per pair of your own radios
                ov = wc.radio_overlap_db(b, a)
                if ov <= wc.NO_OVERLAP_DB:
                    continue
                v = site.rssi(b, (a.x, a.y, a.z), walls)
                if shares(v, ov, wc.blocks_overlap(b, a)):
                    out.append(Conflict(a, b, v + ov))
    return out


DFS_PENALTY_DBM = -92.0           # planning: a DFS channel counts as if a faint radio sat on it (radar risk)


def _solve_channels(band: str, own_w: list[int], cands: list[list[int]], init_chan: list[int],
                    g_own: list[list[float]], other_ch_w: list[tuple[int, int]],
                    g_other: list[list[float]]) -> list[int]:
    """Fast greedy + 1-opt + O(N)-delta 2-opt channel solver using precomputed overlap tables."""
    n = len(own_w)
    if n == 0:
        return []
    own_keys = {(ch, own_w[i]) for i in range(n) for ch in cands[i]}
    all_keys = own_keys | set(other_ch_w)
    centres = {k: wc.centre_mhz(band, k[0], k[1]) for k in all_keys}
    ov: dict[tuple[int, int, int, int], float] = {}
    for k1 in all_keys:
        c1, w1 = centres[k1], k1[1]
        for k2 in own_keys:
            ov[(k1[0], w1, k2[0], k2[1])] = _lin(wc.overlap_db(c1, w1, centres[k2], k2[1]))
    dfs_pen = {k: (_lin(DFS_PENALTY_DBM) if wc.is_dfs(band, k[0], k[1]) else 0.0) for k in own_keys}

    fixed_cost: list[dict[int, float]] = []
    for i in range(n):
        wi_ = own_w[i]
        go = g_other[i]
        fc: dict[int, float] = {}
        for ch in cands[i]:
            tot = dfs_pen[(ch, wi_)]
            for k, (och, ow) in enumerate(other_ch_w):
                tot += go[k] * ov[(och, ow, ch, wi_)]
            fc[ch] = tot
        fixed_cost.append(fc)

    chan = list(init_chan)
    cand_sets = [set(c) for c in cands]

    def cost_of(i: int, ch: int) -> float:
        wi_ = own_w[i]
        tot = fixed_cost[i][ch]
        gi = g_own[i]
        for j in range(n):
            if j == i:
                continue
            cj, wj = chan[j], own_w[j]
            tot += gi[j] * ov[(cj, wj, ch, wi_)] + g_own[j][i] * ov[(ch, wi_, cj, wj)]
        return tot

    def pair_cost(i: int, ci: int, j: int, cj: int) -> float:
        wi_, wj = own_w[i], own_w[j]
        return g_own[i][j] * ov[(cj, wj, ci, wi_)] + g_own[j][i] * ov[(ci, wi_, cj, wj)]

    def total_cost(assign: list[int]) -> float:
        tot = 0.0
        for i in range(n):
            ci, wi_ = assign[i], own_w[i]
            tot += fixed_cost[i][ci]
            gi = g_own[i]
            for j in range(i + 1, n):
                cj, wj = assign[j], own_w[j]
                tot += gi[j] * ov[(cj, wj, ci, wi_)] + g_own[j][i] * ov[(ci, wi_, cj, wj)]
        return tot

    init_cost = total_cost(init_chan)
    order = sorted(range(n), key=lambda i: -(sum(g_own[i]) + sum(g_other[i])))
    placed: list[int] = []
    for i in order:                                       # greedy: the most crowded radio picks first
        wi_ = own_w[i]
        gi = g_own[i]
        best_c, best_ch = None, cands[i][0]
        for ch in cands[i]:
            c = fixed_cost[i][ch]
            for j in placed:
                cj, wj = chan[j], own_w[j]
                c += gi[j] * ov[(cj, wj, ch, wi_)] + g_own[j][i] * ov[(ch, wi_, cj, wj)]
            if best_c is None or c < best_c - 1e-18:
                best_c, best_ch = c, ch
        chan[i] = best_ch
        placed.append(i)

    for _sweep in range(16):                              # 1-opt coordinate descent + O(N)-delta 2-opt pair swaps
        moved = False
        for i in order:
            now = cost_of(i, chan[i])
            for ch in cands[i]:
                if ch == chan[i]:
                    continue
                c = cost_of(i, ch)
                if c < now * 0.999 - 1e-18:
                    now, chan[i], moved = c, ch, True
        if not moved and n <= 40:
            base_tot = total_cost(chan)
            for idx_a, i in enumerate(order):
                for j in order[idx_a + 1:]:
                    ci, cj = chan[i], chan[j]
                    if ci == cj or cj not in cand_sets[i] or ci not in cand_sets[j]:
                        continue
                    old_ij = cost_of(i, ci) + cost_of(j, cj) - pair_cost(i, ci, j, cj)
                    chan[i], chan[j] = cj, ci
                    new_ij = cost_of(i, cj) + cost_of(j, ci) - pair_cost(i, cj, j, ci)
                    t_new = base_tot - old_ij + new_ij
                    if t_new < base_tot * 0.999 - 1e-18:
                        base_tot, moved = t_new, True
                    else:
                        chan[i], chan[j] = ci, cj
        if not moved:
            break
    if total_cost(chan) >= init_cost * 0.999 - 1e-18:
        chan = list(init_chan)                            # keep existing plan if already optimal (idempotent)
    return chan


def auto_channels(site: ws.Site, bands=None, walls=None) -> list[tuple]:
    """Give your radios the channels that interfere least with each other and with the neighbours (who are
    kept as they are): a greedy start, then improving one radio at a time until nothing gets better.  Widths are
    kept.  Returns [(access point name, band, old channel, new channel)] for the radios that changed."""
    walls = site.walls() if walls is None else walls
    changes = []
    for band in bands or ws.BANDS:
        ems = site.emitters(band, own=True, neighbours=True)
        own = [e for e in ems if not e.neighbour]
        if not own:
            continue
        others = [e for e in ems if e.neighbour]
        # channel-neutral path power of radio j at radio i (mW): keeps optimisation independent of starting channel
        def _neutral(e: ws.Emitter) -> ws.Emitter:
            return ws.Emitter(e.name, e.x, e.y, e.z, e.tx_dbm, band, 0, e.width, e.neighbour, e.index, e.mount)

        neut_own = [_neutral(e) for e in own]
        neut_other = [_neutral(e) for e in others]
        n = len(own)
        g_own = [[0.0 if i == j else _lin(site.rssi(neut_own[j], (a.x, a.y, a.z), walls))
                  for j in range(n)] for i, a in enumerate(own)]
        g_other = [[_lin(site.rssi(neut_other[k], (a.x, a.y, a.z), walls))
                    for k in range(len(others))] for a in own]
        cands = [wc.plan_channels(band, e.width) or [e.channel] for e in own]
        init_chan = [e.channel if e.channel in c else c[0] for e, c in zip(own, cands)]
        chan = _solve_channels(band, [e.width for e in own], cands, init_chan, g_own,
                               [(e.channel, e.width) for e in others], g_other)
        for i, e in enumerate(own):
            if chan[i] != e.channel or not (site.aps[e.index].radio(band) or ws.Radio()).channel:
                ap = site.aps[e.index]
                ap.set_radio(band, True, channel=chan[i])
                if chan[i] != e.channel:
                    changes.append((e.name, band, e.channel, chan[i]))
    return changes
