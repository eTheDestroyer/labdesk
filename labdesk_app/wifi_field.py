"""The Wi-Fi field of a site as a 3D grid (numpy, no Qt).

``FieldEngine`` evaluates the radio model of ``labdesk_app.wifi_site`` (free-space loss at 1 m, a clutter
exponent, a loss per wall and per obstacle on the straight line) at every voxel of the room instead of at one
point at a time.  ``Site.rssi`` stays the reference: the engine gives the same numbers (the tests compare
them voxel by voxel), about a thousand times faster.

Three things make it fast enough to follow the mouse:

* **Separable geometry.**  Voxel centres are a product x * y * z and every wall is a vertical plane, so where
  a ray crosses a wall only needs 2D arrays.  The only 3D work per access point is one squared distance, one
  logarithm and one term per door and per obstacle.
* **One cached volume per access point.**  Moving an access point recomputes one volume; the rest is a
  running maximum.
* **A voxel budget.**  The grid is sized from a fixed number of voxels, not a fixed voxel edge, so a large
  hall costs the same as a small room (it is only coarser).

Array layout everywhere: ``[z, y, x]`` (C order, x fastest), float32, dBm.
"""
from __future__ import annotations

import math

import numpy as np

from . import wifi_site as ws

F32 = np.float32
_LN10 = F32(math.log(10.0))
_INV_LN10 = F32(1.0 / math.log(10.0))
_NEG_LN10_10 = F32(-0.1 * math.log(10.0))
_TEN_INV_LN10 = F32(10.0 / math.log(10.0))
_TWENTY_INV_LN10 = F32(20.0 / math.log(10.0))
VOXEL_BUDGET = 180_000            # voxels in the live grid (about 2 ms per access point on a desktop CPU)
MIN_CELL_M = 0.10                 # never finer than this


class Grid:
    """Voxel centres of an nx * ny * nz grid over a width * depth * height box."""

    def __init__(self, width: float, depth: float, height: float, nx: int, ny: int, nz: int):
        self.width, self.depth, self.height = float(width), float(depth), float(height)
        self.nx, self.ny, self.nz = nx, ny, nz
        # float64 copies drive the cheap 1D / 2D geometry (so the numbers agree with the pure-Python model);
        # the float32 copies drive the 3D arithmetic
        self.xd = (np.arange(nx) + 0.5) * (width / nx)
        self.yd = (np.arange(ny) + 0.5) * (depth / ny)
        self.zd = (np.arange(nz) + 0.5) * (height / nz)
        self.x, self.y, self.z = self.xd.astype(F32), self.yd.astype(F32), self.zd.astype(F32)
        self.shape = (nz, ny, nx)
        self.size = nz * ny * nx

    @classmethod
    def for_budget(cls, width: float, depth: float, height: float, budget: int = VOXEL_BUDGET) -> Grid:
        """Cubic voxels sized so that the whole box takes about ``budget`` of them (at least 4 layers)."""
        cell = max(MIN_CELL_M, (width * depth * height / max(1, budget)) ** (1.0 / 3.0))
        nz = max(4, round(height / cell))
        cell = max(cell, math.sqrt(width * depth * nz / max(1, budget)))
        return cls(width, depth, height, max(2, round(width / cell)), max(2, round(depth / cell)), nz)


def _slab(a: float, p: np.ndarray, lo: float, hi: float) -> tuple[np.ndarray, np.ndarray]:
    """Ray parameters (0 at the source ``a``, 1 at the receivers ``p``) between which the ray is inside
    lo..hi on this axis.  1D in, 1D out."""
    dp = p - a
    par = dp == 0
    with np.errstate(divide="ignore", invalid="ignore"):
        t1, t2 = (lo - a) / dp, (hi - a) / dp
    tin, tout = np.minimum(t1, t2), np.maximum(t1, t2)
    if par.any():
        inside = lo <= a <= hi
        tin[par] = -np.inf if inside else np.inf
        tout[par] = np.inf if inside else -np.inf
    return tin, tout


def indoor_mask(site: ws.Site, grid: Grid) -> np.ndarray | None:
    """``[y, x]`` True where the floor belongs to the customer: everything but the rooms labelled 'outside'
    (yard, street strip).  None when nothing is outside."""
    rects = site.outside_rects()
    if not rects:
        return None
    m = np.ones((grid.ny, grid.nx), bool)
    for x0, y0, x1, y1 in rects:
        m[np.ix_((grid.yd >= y0) & (grid.yd <= y1), (grid.xd >= x0) & (grid.xd <= x1))] = False
    return m


def _antenna_gain_np(mount: str, dz: np.ndarray, dist: np.ndarray) -> np.ndarray | float:
    """Vectorized 3D antenna elevation gain (dB), matching ``wifi_site.antenna_gain_db``."""
    if mount == "isotropic":
        return 0.0
    s = np.clip(dz / np.maximum(dist, F32(1e-6)), F32(-1.0), F32(1.0))
    if mount == "omni":
        c = np.sqrt(np.maximum(F32(0.0), F32(1.0) - s * s))
        with np.errstate(divide="ignore", invalid="ignore"):
            e = np.abs(np.cos(F32(0.5 * math.pi) * s)) / np.maximum(c, F32(1e-4))
        g = np.maximum(F32(-12.0), _TWENTY_INV_LN10 * np.log(np.maximum(e, F32(1e-4))))
        return np.where(c < F32(1e-4), F32(-12.0), np.where(dist <= F32(1e-6), F32(0.0), g))
    u = F32(1.0) + s
    g = np.where(s <= F32(0.0), F32(-1.5) * u * u, F32(-1.5) - F32(6.5) * s)
    return np.where(dist <= F32(1e-6), F32(0.0), g)


def _oblique_loss_np(loss0: float, eps_r: float, cos_th: np.ndarray) -> np.ndarray:
    """Vectorized ITU-R P.2040-3 oblique wall loss (dB), matching ``wifi_site.oblique_loss_db``."""
    if loss0 <= 0.0 or eps_r <= 1.001:
        return np.full(cos_th.shape, F32(loss0), F32)
    sq = math.sqrt(eps_r)
    r0 = (1.0 - sq) / (1.0 + sq)
    R0 = r0 * r0
    T0 = (1.0 - R0) / (1.0 + R0)
    l_refl0 = -10.0 * math.log10(max(T0, 1e-6))
    l_abs0 = max(0.0, loss0 - l_refl0)
    cap = F32(min(12.0, 0.75 * loss0))
    er = F32(eps_r)
    c = np.maximum(cos_th, F32(0.20))
    sin2 = F32(1.0) - c * c
    cos_t = np.sqrt(np.maximum(F32(1e-6), F32(1.0) - sin2 / er))
    g = np.sqrt(np.maximum(F32(1e-6), er - sin2))
    r_te = (c - g) / (c + g)
    r_tm = (er * c - g) / (er * c + g)
    R_te = r_te * r_te
    R_tm = r_tm * r_tm
    T_th = F32(0.5) * ((F32(1.0) - R_te) / (F32(1.0) + R_te) + (F32(1.0) - R_tm) / (F32(1.0) + R_tm))
    dl_fresnel = np.maximum(F32(0.0), -_TEN_INV_LN10 * np.log(np.maximum(T_th * F32(1.0 / max(T0, 1e-6)), F32(1e-6))))
    excess = F32(l_abs0) * (F32(1.0) / cos_t - F32(1.0)) + dl_fresnel
    res = F32(loss0) + np.minimum(excess, cap)
    return np.where(cos_th >= F32(0.999999), F32(loss0), res)


def _knife_edge_np(delta_d: np.ndarray, lam: float) -> np.ndarray:
    """Vectorized ITU-R P.526-15 single knife-edge loss (dB), matching ``wifi_site.knife_edge_db``."""
    nu = np.sqrt(np.maximum(F32(0.0), F32(4.0 / max(lam, 1e-6)) * delta_d))
    v = nu - F32(0.1)
    return F32(6.9) + _TWENTY_INV_LN10 * np.log(np.sqrt(v * v + F32(1.0)) + v)


def _excess_path_np(ax, ay, az, qx, qy, qz, px, py, pz, dist):
    """Cancellation-free (d_diff, delta_d) in float32, matching ``wifi_site._excess_path``."""
    u1x, u1y, u1z = qx - ax, qy - ay, qz - az
    u2x, u2y, u2z = px - qx, py - qy, pz - qz
    d1 = np.sqrt(u1x * u1x + u1y * u1y + u1z * u1z)
    d2 = np.sqrt(u2x * u2x + u2y * u2y + u2z * u2z)
    d_diff = d1 + d2
    dot = u1x * u2x + u1y * u2y + u1z * u2z
    denom = np.maximum(d_diff + dist, F32(1e-12))
    cx = u1y * u2z - u1z * u2y
    cy = u1z * u2x - u1x * u2z
    cz = u1x * u2y - u1y * u2x
    dd_pos = F32(2.0) * (cx * cx + cy * cy + cz * cz) / (denom * np.maximum(d1 * d2 + dot, F32(1e-12)))
    dd_neg = F32(2.0) * (d1 * d2 - dot) / denom
    dd = np.maximum(F32(0.0), np.where(dot >= F32(0.0), dd_pos, dd_neg))
    return d_diff, dd


def _pl_term_np(dist: np.ndarray, n: float) -> np.ndarray:
    d = np.maximum(dist, F32(0.1))
    lg = np.log(d)
    return np.where(d > F32(1.0), F32(10.0 * n / math.log(10.0)) * lg, _TWENTY_INV_LN10 * lg)


class FieldEngine:
    """The strongest-signal volume of a site, kept up to date cheaply.

    Call :meth:`volume` after any change to the site: it rebuilds what the change touched (everything when
    the room, a wall, a door, an obstacle or the clutter changed; one volume when an access point moved)."""

    def __init__(self, site: ws.Site, budget: int = VOXEL_BUDGET):
        self.site = site
        self.budget = budget
        self.grid = Grid.for_budget(site.width, site.depth, site.height, budget)
        self._geometry = None                        # signature of everything but the access points
        self._walls: list[ws.Wall] = []
        self._cache: dict[tuple, tuple] = {}         # (index of the access point, band) -> (key, dBm volume)
        self._slice_cache: dict[tuple, tuple] = {}   # (index, band) -> (key, 2D slice at _slice_z)
        self._slice_z: float | None = None
        self._slice_grid: Grid | None = None
        self._slice_best: np.ndarray | None = None
        self._slice_best_key = None
        self.band: str | None = None                 # the band volume() shows (None = the strongest of any)
        self._best: np.ndarray | None = None
        self._best_key = None
        self.computed = 0                            # volumes actually recomputed (for the cache test)

    # ------------------------------------------------------------------ one access point
    def _wall_terms(self, ax: float, ay: float, band: str, grid: Grid | None = None) -> tuple[np.ndarray, list]:
        """Legacy 2D wall loss for ``physics == "simple"``."""
        g = self.grid if grid is None else grid
        k = ws.bi(band)
        wall2d = np.zeros((g.ny, g.nx), F32)
        holes = []
        for w in self._walls:
            loss = w.loss[k]
            if w.axis == "x":                         # plane x = a, runs along y
                da, db = ax - w.a, g.xd - w.a
                cross = (da * db) < 0
                t = da / np.where(cross, da - db, 1.0)                         # (nx,)
                run = ay + (g.yd[:, None] - ay) * t[None, :]                   # (ny, nx)
                hit = cross[None, :] & (run >= w.b0) & (run <= w.b1)
            else:                                     # plane y = a, runs along x
                da, db = ay - w.a, g.yd - w.a
                cross = (da * db) < 0
                t = da / np.where(cross, da - db, 1.0)                         # (ny,)
                run = ax + (g.xd[None, :] - ax) * t[:, None]
                hit = cross[:, None] & (run >= w.b0) & (run <= w.b1)
            wall2d += hit * F32(loss)
            for h in w.holes:
                saving = loss - h.loss[k]
                ind = hit & (run >= h.d0) & (run <= h.d1)
                if saving and ind.any():
                    holes.append((w.axis, t, ind * F32(saving), h.z0, h.z1))
        return wall2d, holes

    def _wall_terms_full(self, out: np.ndarray, ap, d: np.ndarray, pl_dir: np.ndarray, lam: float, n: float,
                         grid: Grid | None = None) -> None:
        """Subtract full-RF wall losses (ITU-R P.2040-3 oblique Fresnel + P.526-15 opening/edge diffraction)."""
        g = self.grid if grid is None else grid
        k = ws.bi(ap.band)
        ax, ay, az = float(ap.x), float(ap.y), float(ap.z)
        axf, ayf, azf = F32(ax), F32(ay), F32(az)
        h_site = float(self.site.height)
        for w in self._walls:
            if w.axis == "x":
                da = ax - w.a
                db = g.xd - w.a
                ci = np.flatnonzero((da * db) < 0)
                if ci.size == 0:
                    continue
                t_c = da / (da - db[ci])                                       # (nx_c,)
                run_c = ay + (g.yd[:, None] - ay) * t_c[None, :]               # (ny, nx_c)
                hit_c = (run_c >= w.b0) & (run_c <= w.b1)
                jj, loc_i = np.nonzero(hit_c)
                if jj.size == 0:
                    continue
                ii = ci[loc_i]
                t_sel = t_c[loc_i]
                run_sel = run_c[jj, loc_i]
            else:
                da = ay - w.a
                db = g.yd - w.a
                cj = np.flatnonzero((da * db) < 0)
                if cj.size == 0:
                    continue
                t_c = da / (da - db[cj])                                       # (ny_c,)
                run_c = ax + (g.xd[None, :] - ax) * t_c[:, None]               # (ny_c, nx)
                hit_c = (run_c >= w.b0) & (run_c <= w.b1)
                loc_j, ii = np.nonzero(hit_c)
                if ii.size == 0:
                    continue
                jj = cj[loc_j]
                t_sel = t_c[loc_j]
                run_sel = run_c[loc_j, ii]
            d_sel = d[:, jj, ii]                                               # (nz, M)
            pl_sel = pl_dir[:, jj, ii]
            zc = az + (g.zd[:, None] - az) * t_sel[None, :]                    # (nz, M) float64
            if w.axis == "x":
                cos_th = np.abs(g.x[ii] - axf)[None, :] / np.maximum(d_sel, F32(1e-9))
            else:
                cos_th = np.abs(g.y[jj] - ayf)[None, :] / np.maximum(d_sel, F32(1e-9))
            l_solid = _oblique_loss_np(w.loss[k], w.eps_r, cos_th)
            has_diff = bool(w.holes or w.free_b0 or w.free_b1)
            if has_diff:
                px, py, pz = g.x[ii][None, :], g.y[jj][None, :], g.z[:, None]
                zc_f = zc.astype(F32)
                trans = np.exp(l_solid * _NEG_LN10_10)
                for h in w.holes:
                    need = F32(h.loss[k]) < l_solid - F32(0.5)
                    if not need.any():
                        continue
                    rq = np.clip(run_sel, h.d0, h.d1).astype(F32)[None, :]
                    zq = np.clip(zc_f, F32(h.z0), F32(h.z1))
                    qx, qy = (F32(w.a), rq) if w.axis == "x" else (rq, F32(w.a))
                    d_diff, dd = _excess_path_np(axf, ayf, azf, qx, qy, zq, px, py, pz, d_sel)
                    l_diff = F32(h.loss[k]) + _knife_edge_np(dd, lam) + (_pl_term_np(d_diff, n) - pl_sel)
                    trans += np.where(need, np.exp(l_diff * _NEG_LN10_10), F32(0.0))
                for is_free, be in ((w.free_b0, w.b0), (w.free_b1, w.b1)):
                    if not is_free:
                        continue
                    zq = np.clip(zc_f, F32(0.0), F32(h_site))
                    qx, qy = (F32(w.a), F32(be)) if w.axis == "x" else (F32(be), F32(w.a))
                    d_diff, dd = _excess_path_np(axf, ayf, azf, qx, qy, zq, px, py, pz, d_sel)
                    l_diff = _knife_edge_np(dd, lam) + (_pl_term_np(d_diff, n) - pl_sel)
                    trans += np.exp(l_diff * _NEG_LN10_10)
                wloss = np.clip(-_TEN_INV_LN10 * np.log(np.maximum(trans, F32(1e-12))), F32(0.0), l_solid)
            else:
                wloss = l_solid
            for h in w.holes:
                in_h = (run_sel[None, :] >= h.d0) & (run_sel[None, :] <= h.d1) & (zc >= h.z0) & (zc <= h.z1)
                if in_h.any():
                    wloss[in_h] = _oblique_loss_np(h.loss[k], h.eps_r, cos_th[in_h])
            out[:, jj, ii] -= wloss

    def _obstacle_loss(self, out: np.ndarray, src: tuple, d: np.ndarray, band: str, grid: Grid | None = None) -> None:
        """Subtract the obstacles' loss from ``out`` (a dBm volume); ``d`` is the path-length volume.  Only the
        block of columns whose plan-view ray touches the box is visited."""
        g = self.grid if grid is None else grid
        k = ws.bi(band)
        for o in self.site.obstacles:
            per_ms, caps = o.losses()
            per_m, cap = per_ms[k], caps[k]
            if per_m <= 0 or cap <= 0:
                continue
            tix, tox = _slab(src[0], g.xd, o.x, o.x + o.w)
            tiy, toy = _slab(src[1], g.yd, o.y, o.y + o.d)
            ent = np.maximum(np.maximum(tix[None, :], tiy[:, None]), 0.0).astype(F32)
            ext = np.minimum(np.minimum(tox[None, :], toy[:, None]), 1.0).astype(F32)
            m = ext > ent
            if not m.any():
                continue
            rows, cols = np.flatnonzero(m.any(axis=1)), np.flatnonzero(m.any(axis=0))
            ys, xs = slice(rows[0], rows[-1] + 1), slice(cols[0], cols[-1] + 1)
            tiz, toz = (v.astype(F32) for v in _slab(src[2], g.zd, o.z0, o.z0 + o.h))
            seg = np.minimum(ext[None, ys, xs], toz[:, None, None])
            seg -= np.maximum(ent[None, ys, xs], tiz[:, None, None])
            np.maximum(seg, 0.0, out=seg)
            seg *= d[:, ys, xs]
            seg *= F32(per_m)
            np.minimum(seg, F32(cap), out=seg)
            out[:, ys, xs] -= seg

    def ap_field(self, ap, grid: Grid | None = None) -> np.ndarray:
        """The dBm volume of one access point or radio (anything with x, y, z, tx_dbm, band)."""
        g = self.grid if grid is None else grid
        full = self.site.physics == "full"
        n = ws.CLUTTER[self.site.clutter][1]
        dx, dy, dz = g.x - F32(ap.x), g.y - F32(ap.y), g.z - F32(ap.z)
        d2_raw = ((dy * dy)[:, None] + (dx * dx)[None, :])[None, :, :] + (dz * dz)[:, None, None]
        d_raw = np.sqrt(d2_raw) if (full or self.site.obstacles) else None
        d2 = np.maximum(d2_raw, F32(0.01))                 # the model clamps the distance at 0.1 m
        pl_dir = np.log(d2)                                # natural log: numpy has a SIMD float32 loop
        k = 5.0 / math.log(10.0)                           # 10 n log10(d) = n * k * ln(d^2)
        if n >= 2.0:                                       # exponent n beyond 1 m, 2 inside 1 m
            far = pl_dir * F32(k * n)
            pl_dir *= F32(k * 2.0)
            np.maximum(pl_dir, far, out=pl_dir)
        else:
            pl_dir *= np.where(pl_dir > 0, F32(k * n), F32(k * 2.0))
        freq = ws.emitter_freq_mhz(ap) if full else ws.BAND_MHZ.get(ap.band, ws.BAND_MHZ["5"])
        const = ws.FSPL_CONST if full else -27.55
        ref = 20.0 * math.log10(freq) + const
        out = F32(ap.tx_dbm - ref) - pl_dir
        if full:
            gain = _antenna_gain_np(getattr(ap, "mount", "ceiling"), dz[:, None, None], d_raw)
            if isinstance(gain, np.ndarray):
                out += gain
            if self._walls:
                self._wall_terms_full(out, ap, d_raw, pl_dir, ws.wavelength_m(freq), n, g)
        else:
            wall2d, holes = self._wall_terms(ap.x, ap.y, ap.band, g)
            out -= wall2d[None, :, :]
            for axis, t, saving2d, z0, z1 in holes:        # give the opening's saving back between sill and head
                zc = ap.z + (g.zd[:, None] - ap.z) * t[None, :]              # (nz, nx) or (nz, ny)
                inside = ((zc >= z0) & (zc <= z1)).astype(F32)
                if axis == "x":
                    out += saving2d[None, :, :] * inside[:, None, :]
                else:
                    out += saving2d[None, :, :] * inside[:, :, None]
        if self.site.obstacles and d_raw is not None:
            self._obstacle_loss(out, (ap.x, ap.y, ap.z), d_raw, ap.band, g)
        return out

    # ------------------------------------------------------------------ cache + combine
    def _sync_geometry(self) -> None:
        s = self.site
        geometry = (s.width, s.depth, s.height, s.clutter, s.physics, self.budget,
                    tuple(repr(p.to_dict()) for p in s.partitions),
                    tuple(repr(o.to_dict()) for o in s.obstacles))
        if geometry != self._geometry:
            self._geometry = geometry
            self.grid = Grid.for_budget(s.width, s.depth, s.height, self.budget)
            self._walls = s.walls()
            self._cache.clear()
            self._slice_cache.clear()
            self._slice_grid = None
            self._slice_best = None
            self._slice_best_key = None
            self._best_key = None

    def _sync(self) -> None:
        self._sync_geometry()
        s = self.site
        ems = s.emitters(self.band)
        live = {(e.index, e.band): e for e in ems}
        for k in [k for k in self._cache if k[0] >= len(s.aps)]:
            del self._cache[k]
        vols = [self._vol(e) for e in ems]
        best_key = (self.band, tuple(sorted((k, self._cache[k][0]) for k in live)))
        if best_key != self._best_key or self._best is None:
            self._best_key = best_key
            if not vols:
                self._best = np.full(self.grid.shape, ws.NO_SIGNAL, F32)
            else:
                best = vols[0].copy()
                for v in vols[1:]:
                    np.maximum(best, v, out=best)
                self._best = best

    def _vol(self, e) -> np.ndarray:
        """The volume of one radio, from the cache when it has not moved."""
        k = (e.index, e.band)
        key = (e.x, e.y, e.z, e.tx_dbm, e.band, ws.emitter_freq_mhz(e), getattr(e, "mount", "ceiling"))
        hit = self._cache.get(k)
        if hit is None or hit[0] != key:
            hit = self._cache[k] = (key, self.ap_field(e))
            self.computed += 1
        return hit[1]

    def slice_plane(self, z: float | None = None) -> np.ndarray:
        """Fast 2D-only horizontal plane at height ``z`` (default ``site.slice_z``) on the same ``(ny, nx)``
        grid, without allocating or computing a full 3D CPU volume (8x-20x lighter on memory and CPU)."""
        self._sync_geometry()
        s = self.site
        zf = float(s.slice_z if z is None else z)
        if self._slice_grid is None or self._slice_z != zf:
            g = self.grid
            sg = Grid(g.width, g.depth, g.height, g.nx, g.ny, 1)
            sg.zd = np.array([zf], dtype=np.float64)
            sg.z = sg.zd.astype(F32)
            self._slice_grid = sg
            self._slice_z = zf
            self._slice_cache.clear()
            self._slice_best_key = None
        ems = s.emitters(self.band)
        live = {(e.index, e.band): e for e in ems}
        for k in [k for k in self._slice_cache if k[0] >= len(s.aps)]:
            del self._slice_cache[k]
        planes = []
        for e in ems:
            k = (e.index, e.band)
            key = (e.x, e.y, e.z, e.tx_dbm, e.band, ws.emitter_freq_mhz(e), getattr(e, "mount", "ceiling"))
            hit = self._slice_cache.get(k)
            if hit is None or hit[0] != key:
                hit = self._slice_cache[k] = (key, self.ap_field(e, self._slice_grid)[0])
            planes.append(hit[1])
        best_key = (self.band, zf, tuple(sorted((k, self._slice_cache[k][0]) for k in live)))
        if best_key != self._slice_best_key or self._slice_best is None:
            self._slice_best_key = best_key
            if not planes:
                self._slice_best = np.full((self.grid.ny, self.grid.nx), ws.NO_SIGNAL, F32)
            else:
                best = planes[0].copy()
                for p in planes[1:]:
                    np.maximum(best, p, out=best)
                self._slice_best = best
        return self._slice_best

    def band_volumes(self, band: str) -> list[tuple]:
        """[(Emitter, dBm volume)] of every radio on ``band``: yours and the neighbours' (for interference).
        The arrays are the engine's own: do not modify them."""
        self._sync()
        return [(e, self._vol(e)) for e in self.site.emitters(band, own=True, neighbours=True)]

    def at_slice(self, vol: np.ndarray, z: float | None = None) -> np.ndarray:
        """Any ``[z, y, x]`` volume on this grid cut at height ``z``, as ``slice`` does."""
        g = self.grid
        z = self.site.slice_z if z is None else z
        pos = ws.clamp(z / g.height * g.nz - 0.5, 0.0, g.nz - 1.0)
        i0 = min(int(pos), g.nz - 2) if g.nz > 1 else 0
        f = pos - i0
        if g.nz == 1 or f <= 0.0:
            return vol[i0]
        return vol[i0] * F32(1.0 - f) + vol[i0 + 1] * F32(f)

    def volume(self) -> np.ndarray:
        """Strongest signal at every voxel, ``[z, y, x]`` float32 dBm (``NO_SIGNAL`` when nothing transmits).
        The array is the engine's own: do not modify it."""
        self._sync()
        return self._best

    def slice(self, z: float | None = None) -> np.ndarray:
        """The horizontal plane at height ``z`` (default: the site's measuring height), ``[y, x]``,
        interpolated between the two voxel layers around it: the same values a 3D texture lookup gives."""
        return self.at_slice(self.volume(), z)


def band_shares(plane: np.ndarray, mask: np.ndarray | None = None) -> list[float]:
    """Share of a plane (0..100 %) in each signal band; the last entry is 'no service'.  The numpy twin of
    ``wifi_site.coverage_shares``.  ``mask`` (same shape, True = count it) leaves cells out, e.g. the yard."""
    floors = np.array([b[0] for b in ws.SIGNAL_BANDS], F32)
    # floors are descending: count how many floors each value reaches
    reached = (plane[..., None] >= floors).sum(axis=-1)            # 0 = no service ... len = top band
    idx = len(floors) - reached                                    # 0 = top band ... len = no service
    if mask is not None and mask.shape == idx.shape and mask.any():
        idx = idx[mask]
    counts = np.bincount(idx.ravel(), minlength=len(floors) + 1)
    total = max(1, int(counts.sum()))
    return [100.0 * int(c) / total for c in counts]


def contour_segments(plane: np.ndarray, level: float) -> list[tuple]:
    """Marching squares on a ``[y, x]`` plane: line segments ``((x0, y0), (x1, y1))`` in cell-centre grid
    coordinates (cell (j, i) has its centre at x = i, y = j) where the plane crosses ``level``."""
    a = plane >= level
    ny, nx = plane.shape
    if ny < 2 or nx < 2:
        return []
    case = (a[:-1, :-1] * 1 + a[:-1, 1:] * 2 + a[1:, 1:] * 4 + a[1:, :-1] * 8).astype(np.uint8)
    out = []
    for j, i in zip(*np.nonzero((case != 0) & (case != 15))):
        j, i = int(j), int(i)
        v0, v1, v2, v3 = (float(plane[j, i]), float(plane[j, i + 1]), float(plane[j + 1, i + 1]),
                          float(plane[j + 1, i]))

        def cut(va: float, vb: float) -> float:
            return 0.5 if vb == va else ws.clamp((level - va) / (vb - va), 0.0, 1.0)
        edges = {"b": (i + cut(v0, v1), j), "r": (i + 1, j + cut(v1, v2)),
                 "t": (i + cut(v3, v2), j + 1), "l": (i, j + cut(v0, v3))}
        pairs = {1: ["lb"], 2: ["br"], 3: ["lr"], 4: ["rt"], 5: ["lt", "br"], 6: ["bt"], 7: ["lt"], 8: ["lt"],
                 9: ["bt"], 10: ["lb", "rt"], 11: ["rt"], 12: ["lr"], 13: ["br"], 14: ["lb"]}[int(case[j, i])]
        for pair in pairs:
            out.append((edges[pair[0]], edges[pair[1]]))
    return out
