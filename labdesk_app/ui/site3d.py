"""3D site view: the room, its walls, doors and obstacles, the access points and a Wi-Fi heat map.

* ``SiteView``   - the 3D canvas: orbit / zoom / pan, drag an access point, hover the floor for a reading.
* ``SiteWindow`` - the view plus the side panel (space, walls, machines and racking, access points, view).

Two ways to draw the scene, chosen at run time:

* **Graphics card** (``site3d_gl.SceneRenderer``, OpenGL 3.3 into an off-screen image): lit walls, a smooth
  heat map on the floor and the signal as a glow filling the air.
* **Software** (QPainter): the same room and the same smooth heat map with contour lines, no glow.  Used when
  there is no usable graphics card, and by the tests, so the view never depends on a driver.

Either way the labels, access points, legend and the reading under the pointer are painted here with QPainter
on top.  The model lives in ``labdesk_app.wifi_site``, the fast field in ``labdesk_app.wifi_field`` (no Qt).
"""
from __future__ import annotations

import copy
import math
import os
from pathlib import Path

import numpy as np
from PySide6.QtCore import QElapsedTimer, QPointF, QRectF, QSize, Qt, QTime, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPen, QPixmap, QPolygonF, QTransform
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout, QFrame,
                               QGridLayout, QGroupBox, QHBoxLayout, QLabel, QListWidget, QProgressBar,
                               QProgressDialog, QPushButton, QScrollArea, QSlider, QTabWidget, QVBoxLayout, QWidget)

from .. import wifi_field as wf
from .. import wifi_anim as wa
from .. import wifi_channels as wc
from .. import wifi_interference as wi
from .. import wifi_link as wl
from .. import wifi_maps as wm
from .. import wifi_planner as wp
from .. import wifi_site as ws
from . import theme as T

NEAR = 0.05                       # near clipping plane (m)
EYE_HEIGHT = 1.6                  # the walker's eyes above the floor, in the phone's-eye view (m)
POV_FOV = 68.0                    # its field of view (degrees, top to bottom)
STROKE_STEP = 0.10                # a freehand route takes a point every this many metres of pointer travel
FOG_FRAME_MS = 50                 # how often drifting fog is redrawn
WAVE_FRAME_MS = 33                # how often moving waves are redrawn (smoother: the fronts are sharp)
AIR_MODES = {"waves": "Waves from the access points", "fog": "Fog"}

# ---------------------------------------------------------------------------- heat-map colours
RAMP_LO, RAMP_HI = wm.RAMP_LO, wm.RAMP_HI     # below RAMP_LO there is no service: the floor shows through
BAND_CHOICES = [(None, "Every band (strongest)")] + [(b, ws.BAND_TITLES[b]) for b in ws.BANDS]
CONTOURS = tuple(b[0] for b in ws.SIGNAL_BANDS if b[0] > RAMP_LO)        # lines at the band limits
# name -> (title, stops (dBm, colour) from weak to strong).  'classic' is what Wi-Fi planning tools show;
# 'safe' keeps its order for viewers who cannot tell red from green (lightness rises with the signal).
RAMPS: dict[str, tuple[str, tuple]] = {
    "classic": ("Classic: green to red", ((-85, "#b5121b"), (-75, "#f25c19"), (-67, "#ffc20a"), (-60, "#a3d12b"),
                                          (-50, "#23a046"), (-40, "#00612d"))),
    "safe": ("Colour-blind safe", ((-85, "#440154"), (-75, "#3b528b"), (-67, "#21918c"), (-60, "#5ec962"),
                                   (-50, "#b5de2b"), (-40, "#fde725"))),
}
INK = "#14181d"                   # contour and grid lines on the heat map (the same in both themes)
OBSTACLE_COLOR = "#46607f"        # machines and racking: steel blue, apart from the grey walls
_LUT: dict[str, np.ndarray] = {}
_AP_MODELS_DIR = Path(__file__).resolve().parent / "ap_models"
_AP_PIXMAPS: dict[str, QPixmap | None] = {}


def ap_image_path(ap: ws.AccessPoint | None) -> Path | None:
    """Resolved path to an AP's hardware sprite (custom photo override or built-in model PNG), or None."""
    if ap is None:
        return None
    custom = str(getattr(ap, "image", "") or "").strip()
    if custom:
        p = Path(custom)
        if p.is_file():
            return p
    m = ws.AP_MODELS.get(getattr(ap, "model", "generic"))
    if m is not None and m.image:
        p = _AP_MODELS_DIR / m.image
        if p.is_file():
            return p
    return None


def ap_pixmap(ap: ws.AccessPoint | None) -> QPixmap | None:
    """Cached hardware QPixmap for ``ap`` (None for the default vector glyph)."""
    p = ap_image_path(ap)
    if p is None:
        return None
    key = str(p)
    if key not in _AP_PIXMAPS:
        pm = QPixmap(key)
        _AP_PIXMAPS[key] = pm if not pm.isNull() else None
    return _AP_PIXMAPS[key]


def ramp_lut(name: str) -> np.ndarray:
    """256 x 4 uint8 RGBA table of a ramp: entry 0 is RAMP_LO, entry 255 is RAMP_HI."""
    lut = _LUT.get(name)
    if lut is None:
        stops = RAMPS.get(name, RAMPS["classic"])[1]
        xs = [(d - RAMP_LO) / (RAMP_HI - RAMP_LO) * 255.0 for d, _c in stops]
        cols = np.array([[QColor(c).red(), QColor(c).green(), QColor(c).blue()] for _d, c in stops], float)
        pos = np.arange(256.0)
        lut = np.empty((256, 4), np.uint8)
        for ch in range(3):
            lut[:, ch] = np.clip(np.interp(pos, xs, cols[:, ch]) + 0.5, 0, 255)
        lut[:, 3] = 255
        _LUT[name] = lut
    return lut


def ramp_color(name: str, dbm: float) -> QColor:
    lut = ramp_lut(name)
    r, g, b, _a = lut[int(ws.clamp((dbm - RAMP_LO) / (RAMP_HI - RAMP_LO) * 255.0, 0, 255))]
    return QColor(int(r), int(g), int(b))


def ramp_image(name: str) -> QImage:
    """The ramp as a 256 x 1 image (what the graphics-card renderer samples)."""
    lut = np.ascontiguousarray(ramp_lut(name))
    return QImage(lut.data, 256, 1, 256 * 4, QImage.Format_RGBA8888).copy()


def heat_image(plane: np.ndarray, ramp: str) -> QImage:
    """A ``[y, x]`` plane of dBm as an image, one pixel per cell; transparent where there is no service."""
    idx = np.clip((plane - RAMP_LO) * (255.0 / (RAMP_HI - RAMP_LO)), 0, 255).astype(np.uint8)
    rgba = ramp_lut(ramp)[idx]
    rgba[plane < RAMP_LO] = 0
    rgba = np.ascontiguousarray(rgba)
    ny, nx = plane.shape
    return QImage(rgba.data, nx, ny, nx * 4, QImage.Format_RGBA8888_Premultiplied).copy()


def band_colors(ramp: str) -> list[QColor]:
    """One swatch per signal band, strongest first: the ramp colour in the middle of the band."""
    floors = [b[0] for b in ws.SIGNAL_BANDS]
    tops = [RAMP_HI] + floors[:-1]
    return [ramp_color(ramp, (lo + min(hi, RAMP_HI)) / 2) for lo, hi in zip(floors, tops)]


def fmt_dbm(v: float) -> str:
    return f"−{abs(v):.0f} dBm" if v < 0 else f"{v:.0f} dBm"


def _rgb(c) -> tuple:
    c = QColor(c)
    return (c.redF(), c.greenF(), c.blueF())


# ============================================================================ camera
class Camera:
    """Orbit camera: looks at ``target`` from ``dist`` metres away (yaw around z, pitch above the floor)."""

    def __init__(self):
        self.yaw = math.radians(-62.0)
        self.pitch = math.radians(34.0)
        self.dist = 20.0
        self.target = (0.0, 0.0, 0.0)
        self.fov = math.radians(40.0)

    def key(self) -> tuple:
        return (round(self.yaw, 5), round(self.pitch, 5), round(self.dist, 4),
                tuple(round(v, 4) for v in self.target))


class Frame:
    """The camera resolved for one widget size: eye, basis, focal length."""

    def __init__(self, cam: Camera, w: float, h: float):
        cp, sp = math.cos(cam.pitch), math.sin(cam.pitch)
        cy_, sy_ = math.cos(cam.yaw), math.sin(cam.yaw)
        t = cam.target
        self.eye = (t[0] + cam.dist * cp * cy_, t[1] + cam.dist * cp * sy_, t[2] + cam.dist * sp)
        f = (-cp * cy_, -cp * sy_, -sp)
        n = math.hypot(f[0], f[1]) or 1e-9
        r = (f[1] / n, -f[0] / n, 0.0)
        self.f, self.r = f, r
        self.u = (r[1] * f[2], -r[0] * f[2], r[0] * f[1] - r[1] * f[0])
        self.focal = (h / 2.0) / math.tan(cam.fov / 2.0)
        self.cx, self.cy = w / 2.0, h / 2.0

    def cam(self, p) -> tuple:
        e, r, u, f = self.eye, self.r, self.u, self.f
        d0, d1, d2 = p[0] - e[0], p[1] - e[1], p[2] - e[2]
        return (d0 * r[0] + d1 * r[1], d0 * u[0] + d1 * u[1] + d2 * u[2], d0 * f[0] + d1 * f[1] + d2 * f[2])

    def screen(self, c) -> QPointF:
        return QPointF(self.cx + self.focal * c[0] / c[2], self.cy - self.focal * c[1] / c[2])

    def proj(self, p) -> QPointF | None:
        c = self.cam(p)
        return self.screen(c) if c[2] >= NEAR else None

    def depth(self, p) -> float:
        return math.dist(self.eye, p)

    def poly(self, pts) -> QPolygonF | None:
        """Project a 3D polygon, clipped against the near plane."""
        cs = [self.cam(p) for p in pts]
        if all(c[2] >= NEAR for c in cs):
            return QPolygonF([self.screen(c) for c in cs])
        out = []
        for i, a in enumerate(cs):
            b = cs[(i + 1) % len(cs)]
            ain, bin_ = a[2] >= NEAR, b[2] >= NEAR
            if ain:
                out.append(a)
            if ain != bin_:
                t = (NEAR - a[2]) / (b[2] - a[2])
                out.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, NEAR))
        return QPolygonF([self.screen(c) for c in out]) if len(out) >= 3 else None

    def ray(self, sx: float, sy: float) -> tuple:
        a, b = sx - self.cx, self.cy - sy
        d = tuple(self.f[i] * self.focal + self.r[i] * a + self.u[i] * b for i in range(3))
        n = math.sqrt(d[0] * d[0] + d[1] * d[1] + d[2] * d[2])
        return tuple(v / n for v in d)

    def on_plane(self, sx: float, sy: float, z: float) -> tuple | None:
        """Where the view ray through a screen point meets the horizontal plane at height ``z``."""
        d = self.ray(sx, sy)
        if abs(d[2]) < 1e-9:
            return None
        t = (z - self.eye[2]) / d[2]
        if t <= 0:
            return None
        return (self.eye[0] + d[0] * t, self.eye[1] + d[1] * t, z)


# ============================================================================ the 3D canvas
class SiteView(QWidget):
    edited = Signal()             # the site was changed in the view (an access point was dragged)
    ap_picked = Signal(int)       # index of the access point that was clicked
    walk_changed = Signal()       # the phone walk's path, state or reading changed
    probe_changed = Signal()      # the spot the spectrum listens at moved (pointer or phone)
    map_changed = Signal()        # the band, the map or the channel shown changed

    def __init__(self, site: ws.Site, parent=None, gl: bool | None = None):
        """``gl``: True / False forces the graphics-card or the software renderer; None picks the graphics
        card when one is usable (LABDESK_NO_GL=1 in the environment switches it off)."""
        super().__init__(parent)
        self.site = site
        self.cam = Camera()
        cpu_q = (os.environ.get("LABDESK_QUALITY", "") or "").strip().lower()
        cpu_budget = 90_000 if (cpu_q == "low" or (cpu_q == "" and (os.cpu_count() or 4) <= 2)) else wf.VOXEL_BUDGET
        self.engine = wf.FieldEngine(site, budget=cpu_budget)
        self.selected = -1
        self.selected_wall = -1
        self.show_heat = True
        self.glow = 0.6               # 0 = no fog in the air ... 1 = thickest
        self.drift = True             # the waves move out / the fog's billows drift (looks only)
        self.air = "waves"            # what fills the air: AIR_MODES
        self.packets = True           # data packets stream between the serving access point and the phone
        self.band: str | None = None  # the band the maps show (None = every band)
        self.map_kind = "signal"        # what the floor shows: wifi_maps.METRICS
        self.map_channel: tuple | None = None    # (band, channel) for the channel map
        self._heat_vol = None         # ramp-dBm volume of a map other than the signal (None = the signal)
        self._heat_plane = np.zeros((2, 2), np.float32)
        self.walk_path: list[tuple[float, float]] = []      # floor points the phone walks through
        self.walk_drawing = False     # clicks on the floor add points to the path
        self.walking = False
        self.walk_dist = 0.0          # metres along the path
        self.walk_speed = wa.WALK_SPEED
        self._walk_hold = 0.0         # seconds left to wait at the end of the path before walking it again
        self._walk_key = None
        self._walk_cache: list = []
        self._stroke: int | None = None   # while a route is drawn freehand: how many points it had at the press
        self.pov = False              # the phone's-eye view: the camera walks the route with the phone
        self._orbit_cam: tuple | None = None     # the orbit camera to go back to after it
        self._pov_yaw: float | None = None       # where the walker faces (smoothed), radians
        self._pov_look = [0.0, math.radians(12.0)]   # looking around: yaw offset, pitch down
        self._phone_key = None
        self._phone_rd = None
        self._flow_key = None
        self._flow = None
        self._last_tick = 0.0
        self._fog_t = 0.0
        self._clock = QElapsedTimer()
        self._clock.start()
        self._fog_timer = QTimer(self)
        self._fog_timer.setInterval(WAVE_FRAME_MS if self.air == "waves" else FOG_FRAME_MS)
        self._fog_timer.timeout.connect(self._fog_tick)
        self.ramp = "classic"
        self.shares: list[float] = [0.0] * (len(ws.SIGNAL_BANDS) + 1)
        self._want_gl = gl if gl is not None else os.environ.get("LABDESK_NO_GL") != "1"
        self._gl = None               # site3d_gl.SceneRenderer once created
        self._gl_tried = False
        self.gl_reason = ""           # why the graphics-card renderer is not used ('' = it is)
        self._gl_site_rev = self._gl_field_rev = self._gl_ramp = None
        self._gl_key = None
        self._gl_img: QImage | None = None
        self._rev = 0                 # bumped on every change of the field
        self._geom_rev = 0            # bumped when the room, a wall, a door or an obstacle changed
        self._geom_sig = None
        self._walls: list[ws.Wall] = []
        self._rooms: list[ws.Room] = []
        self._plane = np.zeros((2, 2), np.float32)
        self._contours: dict[float, list] = {}
        self._contours_rev = -1
        self._static_key = None
        self._static_pm: QPixmap | None = None
        self._wall_cuts_rev = -1
        self._wall_cuts: list[list[float]] = []
        self._solids_key = None
        self._solids_cache: list[tuple] = []
        self._hover_key = None
        self._hover_cache = None
        self._frame_ms = 0.0
        self._hover = None            # (x, y) on the floor under the pointer
        self._hover_z = 0.0           # height of what the pointer is on (a table top, a shelf: > 0)
        self._hover_pos = QPointF()
        self._drag = None             # ('orbit' | 'pan' | 'ap', last QPointF)
        self.setMouseTracking(True)
        self.setMinimumSize(420, 320)
        self.setFocusPolicy(Qt.StrongFocus)
        self.site_changed()
        self.fit()

    def sizeHint(self) -> QSize:
        return QSize(820, 600)

    # ---------------------------------------------------------------- model -> view
    def site_changed(self) -> None:
        """Call after the site was edited: recomputes walls, rooms, the field and the floor's shares."""
        s = self.site
        sig = (s.width, s.depth, s.height, repr([p.to_dict() for p in s.partitions]),
               repr([o.to_dict() for o in s.obstacles]))
        if sig != self._geom_sig:
            self._geom_sig = sig
            self._geom_rev += 1
            self._walls = s.walls()
            self._rooms = s.rooms()
        self.engine.band = self.band
        if self.map_kind == "signal":
            self._plane = self.engine.slice_plane()
            vals, ramp = None, None
        else:
            self.engine.volume()
            self._plane = self.engine.slice()
            if self.map_kind == "channel" and self.map_channel is None:
                ch = wm.channel_choices(s, self.band)
                self.map_channel = ch[0][0] if ch else ("5", 36)
            vals, ramp = wm.map_volumes(self.engine, self.map_kind, self.band, self.map_channel)
        mask = wf.indoor_mask(s, self.engine.grid)
        if vals is None:
            self._heat_vol, self._heat_plane = None, self._plane
            self.shares = wf.band_shares(self._plane, mask)
        else:
            self._heat_vol = ramp
            self._heat_plane = self.engine.at_slice(ramp)
            self.shares = self.scale.shares(self.engine.at_slice(vals), mask)
        self._rev += 1
        self._sync_fog_timer()                         # an access point may have come on or gone off
        self.update()

    @property
    def plane(self) -> np.ndarray:
        """The field on the measuring plane, ``[y, x]`` dBm: what the floor heat map shows."""
        return self._plane

    @property
    def heat_plane(self) -> np.ndarray:
        """What the floor is painted with, ``[y, x]`` in the ramp's dBm (the signal itself on the signal map)."""
        return self._heat_plane

    @property
    def scale(self) -> wm.Scale:
        return wm.SCALES.get(self.map_kind, wm.SIGNAL)

    @property
    def rooms(self) -> list[ws.Room]:
        return self._rooms

    def set_map(self, band=..., kind: str | None = None, channel: tuple | None = None) -> None:
        """Choose the band (None = every band), the map (``wifi_maps.METRICS``) and the channel of the channel
        map; anything not given stays."""
        if band is not ... and (band is None or band in ws.BANDS):
            self.band = band
        if kind in wm.METRICS:
            self.map_kind = kind
        if channel is not None and channel[0] in ws.BANDS and channel[1] in wc.CHANNELS[channel[0]]:
            self.map_channel = (channel[0], int(channel[1]))
            if self.band is not None and self.band != channel[0]:
                self.band = channel[0]
        elif self.map_kind == "channel" and self.map_channel and self.band and self.map_channel[0] != self.band:
            self.map_channel = None
        self._walk_key = None
        self.site_changed()
        self.map_changed.emit()

    def wave_sources(self) -> tuple:
        """Where your radios on the band shown are (one per access point)."""
        seen, out = set(), []
        for e in self.site.emitters(self.band):
            if e.index not in seen:
                seen.add(e.index)
                out.append((e.x, e.y, e.z))
        return tuple(out)

    def probe(self) -> tuple | None:
        """The spot the spectrum listens at: the phone (walking, or under the pointer)."""
        return self.phone()

    @property
    def uses_gl(self) -> bool:
        return self._renderer() is not None

    @property
    def field_on_gpu(self) -> bool:
        """True when the signal shown was worked out on the graphics card (not only drawn there)."""
        return self._gl is not None and bool(getattr(self._gl, "field_on_gpu", False))

    def gpu_note(self) -> str:
        """'GeForce GTX 1080 · signal every 9 cm': which card draws the view and how fine its field is."""
        gl = self._gl
        if gl is None:
            return ""
        name = (gl.renderer_name or "graphics card").split("/")[0].replace("NVIDIA ", "").strip()
        if not self.field_on_gpu:
            return name
        nx, ny, nz = gl.field_shape
        cell = min(self.site.width / nx, self.site.depth / ny, self.site.height / nz) * 100
        return f"{name} · signal every {cell:.0f} cm"

    def fit(self) -> None:
        s = self.site
        self.cam.target = (s.width / 2, s.depth / 2, s.height * 0.35)
        diag = math.sqrt(s.width ** 2 + s.depth ** 2 + s.height ** 2)
        self.cam.dist = (diag / 2) / math.tan(self.cam.fov / 2) * 1.12
        self.update()

    def set_look(self, heat: bool | None = None, glow: float | None = None, ramp: str | None = None,
                 drift: bool | None = None, air: str | None = None) -> None:
        if air is not None and air in AIR_MODES:
            self.air = air
        if heat is not None:
            self.show_heat = heat
        if glow is not None:
            self.glow = ws.clamp(glow, 0.0, 1.0)
        if ramp is not None and ramp in RAMPS:
            self.ramp = ramp
        if drift is not None:
            self.drift = bool(drift)
        self._sync_fog_timer()
        self.update()

    # ---------------------------------------------------------------- animation
    def fog_moving(self) -> bool:
        return self.drift and self.glow > 0.0 and self._gl is not None and self.isVisible()

    def animating(self) -> bool:
        """Something on screen moves: waves or fog, beacon flashes, data packets, or the walking phone."""
        if not self.isVisible():
            return False
        return self.walking or self.fog_moving() or (self.drift and any(a.enabled for a in self.site.aps))

    def _sync_fog_timer(self) -> None:
        self._fog_timer.setInterval(WAVE_FRAME_MS if self.air == "waves" or self.walking else FOG_FRAME_MS)
        if self.animating():
            if not self._fog_timer.isActive():
                self._last_tick = self._clock.elapsed() / 1000.0
                self._fog_timer.start()
        elif self._fog_timer.isActive():
            self._fog_timer.stop()

    def _fog_tick(self) -> None:
        if not self.animating():
            self._fog_timer.stop()
            return
        now = self._clock.elapsed() / 1000.0
        dt, self._last_tick = min(max(now - self._last_tick, 0.0), 0.25), now
        if self.walking:
            self.advance_walk(dt)
        # Adapt animation cadence on slower CPUs / integrated GPUs so repaints never starve input events
        base_ms = WAVE_FRAME_MS if self.air == "waves" or self.walking else FOG_FRAME_MS
        if self._frame_ms > base_ms * 0.75:
            want_ms = min(250, max(base_ms, int(self._frame_ms * 1.6)))
        else:
            want_ms = base_ms
        if abs(self._fog_timer.interval() - want_ms) >= 5:
            self._fog_timer.setInterval(want_ms)
        self.update()

    # ---------------------------------------------------------------- the walking phone
    def set_walk_path(self, points) -> None:
        self.walk_path = [(ws.clamp(float(x), 0.0, self.site.width), ws.clamp(float(y), 0.0, self.site.depth))
                          for x, y in points]
        self.walk_dist = 0.0
        if len(self.walk_path) < 2:
            self.walking = False
            self.set_pov(False)
        self._pov_yaw = None
        self._apply_pov(0.0)
        self._sync_fog_timer()
        self.walk_changed.emit()
        self.update()

    def start_drawing_walk(self) -> None:
        self.set_pov(False)                         # draw from above
        self.walking = False
        self.walk_drawing = True
        self.walk_path = []
        self.walk_dist = 0.0
        self.setCursor(Qt.CrossCursor)
        self._sync_fog_timer()
        self.walk_changed.emit()
        self.update()

    def finish_drawing_walk(self) -> None:
        """End the path: with two points or more the phone starts walking it."""
        if not self.walk_drawing:
            return
        self.walk_drawing = False
        self._stroke = None
        self.setCursor(Qt.ArrowCursor)
        self.walk_path = wa.simplify(self.walk_path)          # a hand-drawn line keeps only the points that matter
        self.walk_dist = 0.0
        self._pov_yaw = None
        self.set_walking(len(self.walk_path) >= 2)

    def set_walking(self, on: bool) -> None:
        self.walking = bool(on) and len(self.walk_path) >= 2
        if self.walking and self.walk_dist >= wa.path_length(self.walk_path):
            self.walk_dist = 0.0
        self._last_tick = self._clock.elapsed() / 1000.0
        self._apply_pov(0.0)
        self._sync_fog_timer()
        self.walk_changed.emit()
        self.update()

    def add_route_point(self, x: float, y: float, min_step: float = 0.0) -> bool:
        """Add a floor point to the route being drawn (not closer than ``min_step`` to the last one)."""
        s = self.site
        pt = (ws.clamp(x, 0.0, s.width), ws.clamp(y, 0.0, s.depth))
        if self.walk_path and math.dist(pt, self.walk_path[-1]) < max(min_step, 1e-3):
            return False
        self.walk_path.append(pt)
        self.walk_changed.emit()
        return True

    # ---------------------------------------------------------------- the phone's-eye view
    def set_pov(self, on: bool) -> None:
        """Look through the walker's eyes: the camera follows the route; off goes back to the orbit camera."""
        on = bool(on) and len(self.walk_path) >= 2
        if on == self.pov:
            return
        c = self.cam
        if on:
            self._orbit_cam = (c.yaw, c.pitch, c.dist, c.target, c.fov)
            self.pov = True
            self._pov_yaw = None
            self._pov_look = [0.0, math.radians(12.0)]
            c.fov = math.radians(POV_FOV)
            self._apply_pov(0.0)
        else:
            self.pov = False
            if self._orbit_cam is not None:
                c.yaw, c.pitch, c.dist, c.target, c.fov = self._orbit_cam
            self._orbit_cam = None
        self.walk_changed.emit()
        self.update()

    def _apply_pov(self, dt: float) -> None:
        """Put the camera at the walker's eyes, above the phone, facing along the route (turning
        smoothly; ``dt`` 0 snaps)."""
        if not self.pov or len(self.walk_path) < 2:
            return
        s = self.site
        x, y = wa.walk_position(self.walk_path, self.walk_dist)
        h = wa.heading(self.walk_path, self.walk_dist)
        if h is not None:
            want = math.atan2(h[1], h[0])
            if self._pov_yaw is None or dt <= 0.0:
                self._pov_yaw = want
            else:
                diff = (want - self._pov_yaw + math.pi) % (2 * math.pi) - math.pi
                self._pov_yaw += diff * (1.0 - math.exp(-dt * 4.0))
        yaw = (self._pov_yaw or 0.0) + self._pov_look[0]
        pitch = self._pov_look[1]
        fx, fy = math.cos(yaw), math.sin(yaw)
        eye = (ws.clamp(x, 0.05, s.width - 0.05), ws.clamp(y, 0.05, s.depth - 0.05),
               min(EYE_HEIGHT, s.height - 0.1))          # right above the phone: in the room the phone is in
        c = self.cam
        c.dist = 1.0
        c.yaw = yaw + math.pi                       # the orbit camera sits on the far side of its target
        c.pitch = pitch
        cp = math.cos(pitch)
        c.target = (eye[0] + fx * cp, eye[1] + fy * cp, eye[2] - math.sin(pitch))

    def advance_walk(self, dt: float) -> None:
        total = wa.path_length(self.walk_path)
        if total <= 0.0:
            self.walking = False
            return
        before = self.walk_dist
        if self._walk_hold > 0.0:
            self._walk_hold -= dt
            if self._walk_hold <= 0.0:
                self.walk_dist = 0.0
        else:
            self.walk_dist = min(total, self.walk_dist + dt * self.walk_speed)
            if self.walk_dist >= total:
                self._walk_hold = 1.5                       # a breath at the end, then round again
        self._apply_pov(0.0 if self.walk_dist < before else dt)      # back at the start: no spin
        self.walk_changed.emit()
        self.probe_changed.emit()

    def walk_samples(self) -> list:
        key = (tuple(self.walk_path), self._rev, self.site.slice_z, self.band)
        if key != self._walk_key:
            self._walk_key = key
            self._walk_cache = wa.walk_samples(self.site, self.walk_path, self.site.slice_z, band=self.band)
        return self._walk_cache

    def phone(self) -> tuple | None:
        """Where the phone is: on the walk when there is one in progress, else under the pointer."""
        on = self.on_walk()
        if on is not None:
            return on
        if self._hover is not None and self._drag is None and not self.walk_drawing:
            return (self._hover[0], self._hover[1], self.site.slice_z)
        return None

    def phone_reading(self, pt: tuple):
        """What the phone at ``pt`` connects to (``wifi_interference.Reading``), cached while it stands still."""
        key = (round(pt[0], 2), round(pt[1], 2), round(pt[2], 3), self._rev, self.band)
        if key != self._phone_key:
            self._phone_key = key
            self._phone_rd = (wa.phone_reading(self.site, pt, self.band, self._walls),
                              wa.heard(self.site, pt, self._walls))
        return self._phone_rd[0]

    def phone_heard(self, pt: tuple) -> list:
        """Every radio the phone at ``pt`` hears, on every band (its network list)."""
        self.phone_reading(pt)
        return self._phone_rd[1]

    def on_walk(self) -> tuple | None:
        """Where the walking phone is (x, y, z), or None when no walk is under way."""
        if len(self.walk_path) < 2 or not (self.walking or self.walk_dist > 0.0 or self.pov):
            return None
        x, y = wa.walk_position(self.walk_path, self.walk_dist)
        return (x, y, self.site.slice_z)

    def walk_status(self) -> str:
        """'−63 dBm · Good · AP1 · 288-649 Mbit/s · 12.5 of 30.0 m' for the panel."""
        if self.walk_drawing:
            n = len(self.walk_path)
            return (f"Click on the floor to add points, or hold the button and draw the route ({n} so far); "
                    "let go, double-click, Enter or right-click to finish.")
        if len(self.walk_path) < 2:
            return "Draw a path through the rooms; a phone walks it and reads the signal as it goes."
        x, y = wa.walk_position(self.walk_path, self.walk_dist)
        pt = (x, y, self.site.slice_z)
        rd = self.phone_reading(pt)
        v, ap = rd.signal, rd.serving
        total = wa.path_length(self.walk_path)
        where = f"{self.walk_dist:.1f} of {total:.1f} m"
        if ap is None:
            return f"No access point · {where}"
        lk = wl.link(self.site, v, ap, rd.interference)
        return (f"{fmt_dbm(v)} · {ws.band_title(v)} · {ap.name} · {ws.BAND_TITLES[ap.band]} ch {ap.channel} · "
                f"{lk.speed_text()} · {where}")

    def showEvent(self, ev):
        super().showEvent(ev)
        self._sync_fog_timer()

    def hideEvent(self, ev):
        super().hideEvent(ev)
        self._sync_fog_timer()

    # ---------------------------------------------------------------- graphics-card renderer
    def _renderer(self):
        if not self._gl_tried:
            self._gl_tried = True
            if not self._want_gl:
                self.gl_reason = "switched off"
            else:
                try:
                    from .site3d_gl import SceneRenderer
                    self._gl, self.gl_reason = SceneRenderer.create()
                except Exception as e:  # noqa: BLE001  (a broken driver must never take the view down)
                    self._gl, self.gl_reason = None, f"{type(e).__name__}: {e}"
        return self._gl

    def _drop_gl(self, why: str) -> None:
        gl, self._gl = self._gl, None
        self.gl_reason = why
        try:
            if gl is not None:
                gl.close()
        except Exception:  # noqa: BLE001
            pass

    def _gl_frame(self, tk) -> QImage | None:
        gl = self._renderer()
        if gl is None:
            return None
        scale = 1.0 if self._drag is not None else self.devicePixelRatioF()
        if self.drift and self.glow > 0.0:
            self._fog_t = self._clock.elapsed() / 1000.0
        key = (self.cam.key(), self._rev, self._geom_rev, T.generation(), self.width(), self.height(), scale,
               self._drag is not None, self.show_heat, round(self.glow, 3), self.ramp, self.selected_wall,
               self.site.slice_z, round(self._fog_t, 3), self.air, self.wave_sources())
        if key == self._gl_key and self._gl_img is not None:
            return self._gl_img
        try:
            from .site3d_gl import RenderOpts
            hidden = self.hidden_obstacles()
            if self._gl_site_rev != (self._geom_rev, hidden):
                shown = self.site
                if hidden:                                  # the walker is inside a cupboard: leave it out
                    shown = copy.copy(self.site)
                    shown.obstacles = [o for i, o in enumerate(self.site.obstacles) if i not in hidden]
                gl.set_site(shown)
                self._gl_site_rev = (self._geom_rev, hidden)
            if self._gl_field_rev != self._rev:
                # the graphics card works the field out itself, on a grid about twenty times finer than the
                # CPU's; the CPU volume is the fallback (and stays the source of the numbers on the panel)
                if self._heat_vol is not None:              # a map worked out on the CPU (interference)
                    gl.set_field(self._heat_vol)
                elif not gl.compute_field(self.site, band=self.band):
                    gl.set_field(self.engine.volume())
                self._gl_field_rev = self._rev
            if self._gl_ramp != self.ramp:
                gl.set_ramp(ramp_image(self.ramp))
                self._gl_ramp = self.ramp
            fr = self._frame()
            contours = tuple(self.scale.to_ramp(c) for c in self.scale.contours)
            opts = RenderOpts(slice_z=self.site.slice_z, heat=self.show_heat, glow=self.glow, contours=contours,
                              lo_dbm=RAMP_LO, hi_dbm=RAMP_HI, background=_rgb(tk.base), floor=_rgb(tk.N(3)),
                              wall=_rgb(tk.N(10) if tk.dark else tk.N(8)), obstacle=_rgb(OBSTACLE_COLOR),
                              door=_rgb("#a9794a"),
                              line=_rgb(INK), selected_wall=self.selected_wall, accent=_rgb(tk.accent_ring),
                              fog_time=self._fog_t, air=self.air,
                              sources=self.wave_sources())
            img = gl.render(self.width(), self.height(), fr.eye, self.cam.target, self.cam.fov, opts, scale,
                            interactive=(self._drag is not None))
        except Exception as e:  # noqa: BLE001
            self._drop_gl(f"{type(e).__name__}: {e}")
            return None
        if img is None or img.isNull():
            self._drop_gl("the renderer returned no image")
            return None
        self._gl_img, self._gl_key = img, key
        if not self._fog_timer.isActive():
            self._sync_fog_timer()                     # the renderer has just come up
        return img

    def closeEvent(self, ev):
        self._fog_timer.stop()
        self._drop_gl(self.gl_reason or "closed")
        self._gl_tried = False
        super().closeEvent(ev)

    # ---------------------------------------------------------------- painting
    def _frame(self) -> Frame:
        return Frame(self.cam, max(1, self.width()), max(1, self.height()))

    def paintEvent(self, _ev):
        t0_ms = self._clock.elapsed()
        tk = T.tokens()
        fr = self._frame()
        p = QPainter(self)
        img = self._gl_frame(tk)
        if img is not None:
            p.drawImage(QRectF(0, 0, self.width(), self.height()), img)
            p.setRenderHint(QPainter.Antialiasing)
        else:
            dpr = self.devicePixelRatioF()
            key = (self.cam.key(), self._rev, T.generation(), self.show_heat, self.ramp, self.width(),
                   self.height(), dpr)
            if key != self._static_key or self._static_pm is None:
                pm = QPixmap(int(self.width() * dpr), int(self.height() * dpr))
                pm.setDevicePixelRatio(dpr)
                pm.fill(tk.base)
                pp = QPainter(pm)
                self._paint_static(pp, fr, tk)
                pp.end()
                self._static_pm, self._static_key = pm, key
            p.drawPixmap(0, 0, self._static_pm)
            p.setRenderHint(QPainter.Antialiasing)
            self._paint_sorted(p, fr, tk, solids=True)
            self._paint_front_edges(p, fr, tk)
        if not self.pov:
            self._paint_dimensions(p, fr, tk)
        self._paint_room_labels(p, fr, tk)
        if self.show_heat and self._drag is None:
            self._paint_contour_labels(p, fr, tk)
        now = self._clock.elapsed() / 1000.0
        self._paint_walk(p, fr, tk)
        if self.packets and self.drift:
            self._paint_packets(p, fr, now)
        if img is not None:
            self._paint_sorted(p, fr, tk, solids=False)
        if not self.pov:
            self._paint_phone(p, fr, tk)
        self._paint_hover(p, fr, tk)
        self._paint_legend(p, tk)
        self._paint_phone_screen(p, tk)
        self._paint_hud(p, tk)
        p.end()
        dt_ms = float(max(0, self._clock.elapsed() - t0_ms))
        self._frame_ms = dt_ms if self._frame_ms <= 0.0 else 0.7 * self._frame_ms + 0.3 * dt_ms

    def _outer_walls(self) -> list[tuple]:
        """(inward normal, a point on the wall, floor corner a, floor corner b)"""
        w, d = self.site.width, self.site.depth
        return [((0, 1, 0), (0, 0, 0), (0, 0), (w, 0)), ((0, -1, 0), (0, d, 0), (w, d), (0, d)),
                ((1, 0, 0), (0, 0, 0), (0, d), (0, 0)), ((-1, 0, 0), (w, 0, 0), (w, 0), (w, d))]

    def _is_back_wall(self, fr: Frame, wall) -> bool:
        n, pt = wall[0], wall[1]
        return sum((fr.eye[i] - pt[i]) * n[i] for i in range(3)) > 0     # the eye is on the room's side

    def contours(self) -> dict[float, list]:
        """Contour lines of the map on the measuring plane in metres: level (in the map's own unit) ->
        [((x0, y0), (x1, y1)), ...]."""
        if self._contours_rev != self._rev:
            s = self.site
            ny, nx = self._heat_plane.shape
            cw, cd = s.width / nx, s.depth / ny
            sc = self.scale
            self._contours = {
                lv: [(((a[0] + 0.5) * cw, (a[1] + 0.5) * cd), ((b[0] + 0.5) * cw, (b[1] + 0.5) * cd))
                     for a, b in wf.contour_segments(self._heat_plane, sc.to_ramp(lv))] for lv in sc.contours}
            self._contours_rev = self._rev
        return self._contours

    def _paint_static(self, p: QPainter, fr: Frame, tk) -> None:
        """Software renderer, background layer (cached while the camera and the site stand still):
        back walls, floor, heat map, contour lines, metre grid."""
        s = self.site
        w, d, h = s.width, s.depth, s.height
        p.setRenderHint(QPainter.Antialiasing)
        edge = QPen(tk.N(8), 1.0)
        for wall in self._outer_walls():
            if self._is_back_wall(fr, wall):
                (ax, ay), (bx, by) = wall[2], wall[3]
                poly = fr.poly([(ax, ay, 0), (bx, by, 0), (bx, by, h), (ax, ay, h)])
                if poly is not None:
                    p.setPen(edge)
                    p.setBrush(T.alpha(tk.N(5), 0.55))
                    p.drawPolygon(poly)
        corners = [fr.proj(c) for c in ((0, 0, 0), (w, 0, 0), (w, d, 0), (0, d, 0))]
        floor = fr.poly([(0, 0, 0), (w, 0, 0), (w, d, 0), (0, d, 0)])
        if floor is not None:
            p.setPen(Qt.NoPen)
            p.setBrush(tk.N(3))
            p.drawPolygon(floor)
        if self.show_heat and None not in corners:
            img = heat_image(self._heat_plane, self.ramp)
            src = QPolygonF([QPointF(0, 0), QPointF(img.width(), 0), QPointF(img.width(), img.height()),
                             QPointF(0, img.height())])
            warp = QTransform()
            if QTransform.quadToQuad(src, QPolygonF(corners), warp):
                p.save()
                p.setRenderHint(QPainter.SmoothPixmapTransform)
                p.setTransform(warp, True)
                p.drawImage(0, 0, img)
                p.restore()
            lines = [(a, b) for segs in self.contours().values() for (x0, y0), (x1, y1) in segs
                     for a, b in [(fr.proj((x0, y0, 0.0)), fr.proj((x1, y1, 0.0)))] if a is not None and b is not None]
            casing = QColor(255, 255, 255, 140)
            for pen in (QPen(casing, 3.6, Qt.SolidLine, Qt.RoundCap), QPen(QColor(INK), 1.4, Qt.SolidLine, Qt.RoundCap)):
                p.setPen(pen)
                for a, b in lines:
                    p.drawLine(a, b)
        step = 1.0 if max(w, d) <= 60 else 5.0 if max(w, d) <= 250 else 10.0
        grid = QColor(INK)
        grid.setAlphaF(0.10)
        p.setPen(QPen(grid, 1.0))
        x = step
        while x < w - 1e-6:
            a, b = fr.proj((x, 0, 0)), fr.proj((x, d, 0))
            if a is not None and b is not None:
                p.drawLine(a, b)
            x += step
        y = step
        while y < d - 1e-6:
            a, b = fr.proj((0, y, 0)), fr.proj((w, y, 0))
            if a is not None and b is not None:
                p.drawLine(a, b)
            y += step
        if floor is not None:
            p.setPen(QPen(tk.N(9), 1.2))
            p.setBrush(Qt.NoBrush)
            p.drawPolygon(floor)

    def _paint_dimensions(self, p: QPainter, fr: Frame, tk) -> None:
        s = self.site
        w, d, h = s.width, s.depth, s.height
        off = max(w, d) * 0.045
        y_edge = -off if fr.eye[1] < d / 2 else d + off
        x_edge = -off if fr.eye[0] < w / 2 else w + off
        marks = [((w / 2, y_edge, 0), f"{w:g} m"), ((x_edge, d / 2, 0), f"{d:g} m")]
        corners = [(0, 0), (w, 0), (w, d), (0, d)]
        left = min(corners, key=lambda c: (fr.proj((c[0], c[1], h / 2)) or QPointF(1e9, 0)).x())
        hp = fr.proj((left[0], left[1], h / 2))
        f = T.type("caption")
        p.setFont(f)
        p.setPen(tk.muted)
        fm_ = T.fm(f)
        for pt, text in marks:
            sp = fr.proj(pt)
            if sp is not None:
                tw = fm_.horizontalAdvance(text)
                p.drawText(QRectF(sp.x() - tw / 2 - 4, sp.y() - 9, tw + 8, 18), Qt.AlignCenter, text)
        if hp is not None:
            text = f"{h:g} m"
            tw = fm_.horizontalAdvance(text)
            p.drawText(QRectF(hp.x() - tw - 14, hp.y() - 9, tw + 8, 18), Qt.AlignCenter, text)

    def _paint_room_labels(self, p: QPainter, fr: Frame, tk) -> None:
        if len(self._rooms) < 2:
            return
        by_rect = {r.rects: lb for r, lb in self.site.named_rooms()} if self.site.labels else {}
        taken: list[QRectF] = []                       # largest rooms first; a label that would cover one is left out
        for n, room in enumerate(self._rooms, 1):
            lb = by_rect.get(room.rects)
            x, y = (lb.x, lb.y) if lb is not None else room.label_point
            sp = fr.proj((x, y, 0.0))
            if sp is None:
                continue
            if lb is not None:
                text = lb.name + (f" · {lb.name_he}" if lb.name_he else "")
                if lb.role != "outside":
                    text += f" · {room.area_m2:.0f} m²"
            else:
                text = f"Room {n} · {room.pct:.0f} %"
            w = T.pill_width(text)
            box = QRectF(sp.x() - w / 2 - 3, sp.y() - 11, w + 6, 22)
            if any(box.intersects(t) for t in taken):
                continue
            taken.append(box)
            T.draw_pill(p, sp, text, tk, text_color=tk.ink)

    def _paint_contour_labels(self, p: QPainter, fr: Frame, tk) -> None:
        """One dBm label per contour line, at the point of the line nearest the viewer."""
        used: list[QPointF] = []
        ex, ey = fr.eye[0], fr.eye[1]
        for level, segs in self.contours().items():
            if len(segs) < 6:                         # a speck, not a line worth naming
                continue
            (x0, y0), (x1, y1) = min(segs, key=lambda sg: (sg[0][0] - ex) ** 2 + (sg[0][1] - ey) ** 2)
            sp = fr.proj(((x0 + x1) / 2, (y0 + y1) / 2, 0.0))
            if sp is None or any(abs(sp.x() - u.x()) < 70 and abs(sp.y() - u.y()) < 18 for u in used):
                continue
            used.append(sp)
            T.draw_pill(p, sp, self.scale.fmt(level), tk, text_color=tk.ink, bold=True)

    # ................................................................ walls, doors, obstacles, access points
    def _wall_pt(self, wall: ws.Wall, run: float, z: float) -> tuple:
        return (wall.a, run, z) if wall.axis == "x" else (run, wall.a, z)

    def _wall_cuts_list(self) -> list[list[float]]:
        """Precomputed perpendicular wall intersections, cached per geometry revision."""
        if self._wall_cuts_rev != self._geom_rev:
            xs = [w.a for w in self._walls if w.axis == "x"]
            ys = [w.a for w in self._walls if w.axis == "y"]
            cuts_all = []
            for wall in self._walls:
                perp = ys if wall.axis == "x" else xs
                cuts = sorted({wall.b0, wall.b1} | {a for a in perp if wall.b0 < a < wall.b1})
                cuts_all.append(cuts)
            self._wall_cuts = cuts_all
            self._wall_cuts_rev = self._geom_rev
        return self._wall_cuts

    def _wall_items(self, fr: Frame, tk) -> list[tuple]:
        """Software renderer: (depth, poly, fill, pen) for every partition panel and door leaf."""
        s = self.site
        h = s.height
        items = []
        all_cuts = self._wall_cuts_list()
        for wi, wall in enumerate(self._walls):
            cuts = all_cuts[wi]
            fill = T.alpha(tk.N(9), 0.30 + 0.40 * min(1.0, wall.loss[1] / 26.0))
            sel = wi == self.selected_wall
            pen = QPen(tk.accent_ring if sel else T.alpha(tk.N(12), 0.55), 2.0 if sel else 1.0)
            for s0, s1 in zip(cuts, cuts[1:]):
                pts = [(s0, 0.0)]
                if wall.door is not None:
                    h0, h1 = max(wall.d0, s0), min(wall.d1, s1)
                    if h1 - h0 > 1e-6:                 # the door is a notch cut up from the floor
                        pts += [(h0, 0.0), (h0, wall.door_h), (h1, wall.door_h), (h1, 0.0)]
                pts += [(s1, 0.0), (s1, h), (s0, h)]
                world = [self._wall_pt(wall, r, z) for r, z in pts]
                poly = fr.poly(world)
                if poly is None:
                    continue
                mid = self._wall_pt(wall, (s0 + s1) / 2, h / 2)
                items.append((fr.depth(mid), poly, fill, pen))
            if wall.door is not None:
                dw = wall.d1 - wall.d0
                if wall.door.open:                    # the leaf stands open at 90 degrees, hinged at d0
                    side = s.width if wall.axis == "x" else s.depth
                    sw = dw if wall.a + dw <= side else -dw
                    a0, a1 = wall.a, wall.a + sw
                    if wall.axis == "x":
                        world = [(a0, wall.d0, 0), (a1, wall.d0, 0), (a1, wall.d0, wall.door_h),
                                 (a0, wall.d0, wall.door_h)]
                    else:
                        world = [(wall.d0, a0, 0), (wall.d0, a1, 0), (wall.d0, a1, wall.door_h),
                                 (wall.d0, a0, wall.door_h)]
                    fill_d, pen_d = T.alpha(QColor("#a9794a"), 0.45), QPen(T.alpha(tk.N(12), 0.6), 1.0, Qt.DashLine)
                else:
                    world = [self._wall_pt(wall, wall.d0, 0), self._wall_pt(wall, wall.d1, 0),
                             self._wall_pt(wall, wall.d1, wall.door_h), self._wall_pt(wall, wall.d0, wall.door_h)]
                    fill_d, pen_d = QColor("#a9794a"), QPen(tk.N(12), 1.0)
                poly = fr.poly(world)
                if poly is not None:
                    cen = tuple(sum(pt[i] for pt in world) / 4 for i in range(3))
                    items.append((fr.depth(cen) - 0.01, poly, fill_d, pen_d))
        return items

    def hidden_obstacles(self) -> frozenset:
        """Furniture the phone's-eye camera is in or right next to (indices): not drawn, so a route drawn over a
        wardrobe does not fill the view with its inside."""
        if not self.pov:
            return frozenset()
        e = self._frame().eye
        m = 0.3
        return frozenset(i for i, o in enumerate(self.site.obstacles)
                         if o.x - m <= e[0] <= o.x + o.w + m and o.y - m <= e[1] <= o.y + o.d + m
                         and o.z0 - m <= e[2] <= o.z0 + o.h + m)

    def _obstacle_items(self, fr: Frame, tk) -> list[tuple]:
        """Software renderer: the visible faces of every obstacle box, shaded by which way they face."""
        items = []
        base = QColor(OBSTACLE_COLOR).lighter(125)
        shades = {100: base.darker(100), 118: base.darker(118), 135: base.darker(135)}
        pen = QPen(QColor(INK), 1.0)
        hidden = self.hidden_obstacles()
        for i_, o in enumerate(self.site.obstacles):
            if i_ in hidden:
                continue
            x0, y0, x1, y1, h = o.x, o.y, o.x + o.w, o.y + o.d, o.h
            faces = [([(x0, y0, h), (x1, y0, h), (x1, y1, h), (x0, y1, h)], 100, (0, 0, 1)),
                     ([(x0, y0, 0), (x1, y0, 0), (x1, y0, h), (x0, y0, h)], 118, (0, -1, 0)),
                     ([(x0, y1, 0), (x1, y1, 0), (x1, y1, h), (x0, y1, h)], 118, (0, 1, 0)),
                     ([(x0, y0, 0), (x0, y1, 0), (x0, y1, h), (x0, y0, h)], 135, (-1, 0, 0)),
                     ([(x1, y0, 0), (x1, y1, 0), (x1, y1, h), (x1, y0, h)], 135, (1, 0, 0))]
            for world, dark, n in faces:
                cen = tuple(sum(pt[i] for pt in world) / 4 for i in range(3))
                if sum((fr.eye[i] - cen[i]) * n[i] for i in range(3)) <= 0:      # facing away
                    continue
                poly = fr.poly(world)
                if poly is not None:
                    items.append((fr.depth(cen), poly, shades[dark], pen))
        return items

    def _cached_solids(self, fr: Frame, tk) -> list[tuple]:
        """Projected wall/door/obstacle polygons cached while the camera and room stand still."""
        key = (self.cam.key(), self._geom_rev, self.selected_wall, T.generation(), self.width(), self.height(),
               self.hidden_obstacles())
        if key != self._solids_key:
            self._solids_key = key
            self._solids_cache = self._wall_items(fr, tk) + self._obstacle_items(fr, tk)
        return self._solids_cache

    @staticmethod
    def _draw_poly(p: QPainter, poly: QPolygonF, fill: QColor, pen: QPen) -> None:
        p.setPen(pen)
        p.setBrush(fill)
        p.drawPolygon(poly)

    def ap_radius(self, fr: Frame, ap: ws.AccessPoint) -> float:
        c = fr.cam((ap.x, ap.y, ap.z))
        return ws.clamp(fr.focal * 0.24 / max(c[2], NEAR), 8.0, 17.0)

    def _draw_ap(self, p: QPainter, fr: Frame, tk, idx: int) -> None:
        from .graphics import draw_glyph
        ap = self.site.aps[idx]
        top, foot = fr.proj((ap.x, ap.y, ap.z)), fr.proj((ap.x, ap.y, 0.0))
        if top is None:
            return
        sel = idx == self.selected
        if foot is not None:
            stem = QColor(INK)
            stem.setAlphaF(0.7)
            p.setPen(QPen(stem, 1.0, Qt.DashLine))
            p.drawLine(foot, top)
            ring = fr.poly([(ap.x + 0.22 * math.cos(t), ap.y + 0.22 * math.sin(t), 0.0)
                            for t in (i * math.pi / 8 for i in range(16))])
            if ring is not None:
                stem.setAlphaF(0.35)
                p.setPen(Qt.NoPen)
                p.setBrush(stem)
                p.drawPolygon(ring)
        r = self.ap_radius(fr, ap)
        ems = self.ap_emitters(idx)
        if ap.neighbour:                                     # someone else's network: grey, dashed, no beacon
            p.setPen(QPen(tk.N(9), 1.6, Qt.DashLine))
            p.setBrush(T.alpha(tk.card, 0.85))
            p.drawEllipse(top, r, r)
            g = r * 1.15
            draw_glyph(p, QRectF(top.x() - g / 2, top.y() - g / 2, g, g), "ap", QColor(tk.muted))
            chans = " · ".join(f"ch {e.channel}" for e in ems)
            text = f"{ap.name} · neighbours'" + (f" · {chans}" if chans and sel else "") + ("" if ap.enabled else " · off")
            T.draw_pill(p, QPointF(top.x(), top.y() - r - 12), text, tk, text_color=tk.muted, bold=sel,
                        border=tk.accent_ring if sel else None)
            return
        if ap.enabled and self.drift:                        # the beacon: a flash as each wave leaves
            from .site3d_gl import WAVE_SPACING, WAVE_SPEED
            b = wa.beacon(self._clock.elapsed() / 1000.0, WAVE_SPACING / WAVE_SPEED)
            if b > 0.02:
                p.setPen(QPen(T.alpha(tk.accent_ring, 0.65 * b), 2.0))
                p.setBrush(T.alpha(tk.accent_ring, 0.22 * b))
                grow = r * (1.0 + 1.6 * (1.0 - b))
                p.drawEllipse(top, grow + 3, grow + 3)
        pm = ap_pixmap(ap)
        if pm is not None:
            size = ws.clamp(r * 3.0, 28.0, 56.0)
            if sel:
                p.setPen(QPen(tk.accent_ring, 2.0))
                p.setBrush(T.alpha(tk.accent_ring, 0.22))
                p.drawEllipse(top, size * 0.56, size * 0.56)
            p.save()
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            if not ap.enabled:
                p.setOpacity(0.42)
            p.drawPixmap(QRectF(top.x() - size / 2.0, top.y() - size / 2.0, size, size), pm, QRectF(pm.rect()))
            p.restore()
            label_y = top.y() - size / 2.0 - 12.0
        else:
            if sel:
                p.setPen(Qt.NoPen)
                p.setBrush(T.alpha(tk.accent_ring, 0.30))
                p.drawEllipse(top, r + 5, r + 5)
            p.setPen(QPen(tk.accent_ring if ap.enabled else tk.N(8), 2.0))
            p.setBrush(tk.card)
            p.drawEllipse(top, r, r)
            g = r * 1.25
            draw_glyph(p, QRectF(top.x() - g / 2, top.y() - g / 2 - r * 0.08, g, g), "ap",
                       QColor(tk.ink if ap.enabled else tk.muted))
            label_y = top.y() - r - 12.0
        text = ap.name if ap.enabled else f"{ap.name} · off"
        if sel:
            text += "".join(f" · {ws.BAND_TITLES[e.band]} ch {e.channel}/{e.width} {e.tx_dbm:g} dBm" for e in ems)
        elif self.band is not None or self.map_kind != "signal":
            text += "".join(f" · {e.channel}" for e in ems if self.band is None or e.band == self.band)
        T.draw_pill(p, QPointF(top.x(), label_y), text, tk, text_color=tk.ink, bold=sel,
                    border=tk.accent_ring if sel else None)

    def ap_emitters(self, idx: int) -> list:
        """The radios of access point ``idx`` with their channels worked out (switched-off ones included)."""
        if getattr(self, "_em_rev", None) != self._rev:
            self._em_rev = self._rev
            self._ems = self.site.emitters(own=True, neighbours=True, every=True)
        return [e for e in self._ems if e.index == idx]

    def _paint_sorted(self, p: QPainter, fr: Frame, tk, solids: bool) -> None:
        """Access points, and for the software renderer (``solids``) also walls, doors and obstacles, far to
        near."""
        items: list[tuple] = []
        if solids:
            for d, poly, fill, pen in self._cached_solids(fr, tk):
                items.append((d, 0, poly, fill, pen))
        for i, ap in enumerate(self.site.aps):
            items.append((fr.depth((ap.x, ap.y, ap.z)), 1, i, None, None))
        items.sort(key=lambda it: -it[0])
        for _d, kind, a, b, c in items:
            if kind == 0:
                p.setPen(c)
                p.setBrush(b)
                p.drawPolygon(a)
            else:
                self._draw_ap(p, fr, tk, a)

    def _paint_front_edges(self, p: QPainter, fr: Frame, tk) -> None:
        """Software renderer: the walls between the eye and the room are see-through outlines."""
        h = self.site.height
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(T.alpha(tk.N(10), 0.75), 1.0))
        for wall in self._outer_walls():
            if not self._is_back_wall(fr, wall):
                (ax, ay), (bx, by) = wall[2], wall[3]
                poly = fr.poly([(ax, ay, 0), (bx, by, 0), (bx, by, h), (ax, ay, h)])
                if poly is not None:
                    p.drawPolygon(poly)

    def _paint_packets(self, p: QPainter, fr: Frame, now: float) -> None:
        """Data packets between the serving access point and the phone (looks only; see wifi_anim)."""
        ph = self.phone()
        if ph is None:
            return
        rd = self.phone_reading(ph)
        ap = rd.serving
        if ap is None:
            return
        key = (ap, round(ph[0], 2), round(ph[1], 2), ph[2], self._rev)
        if key != self._flow_key:
            self._flow_key, self._flow = key, wa.Flow(self.site, ap, ph, self._walls, rd.interference)
        p.setPen(Qt.NoPen)
        for pk in self._flow.packets(now):
            sp = fr.proj((pk.x, pk.y, pk.z))
            if sp is None:
                continue
            c = ramp_color(self.ramp, pk.dbm)
            if pk.up:                                        # from the phone: small, with a light rim
                p.setBrush(T.alpha(QColor("#ffffff"), 0.55 * pk.alpha))
                p.drawEllipse(sp, 4.4, 4.4)
                c.setAlphaF(pk.alpha)
                p.setBrush(c)
                p.drawEllipse(sp, 2.8, 2.8)
            else:
                glow = QColor(c)
                glow.setAlphaF(0.30 * pk.alpha)
                p.setBrush(glow)
                p.drawEllipse(sp, 8.0, 8.0)
                c.setAlphaF(pk.alpha)
                p.setBrush(c)
                p.drawEllipse(sp, 4.0, 4.0)
                p.setBrush(T.alpha(QColor("#ffffff"), 0.75 * pk.alpha))
                p.drawEllipse(sp, 1.6, 1.6)

    def _paint_walk(self, p: QPainter, fr: Frame, tk) -> None:
        """The walk's path, and behind the phone a trail coloured by the signal it read (a survey line)."""
        pts = self.walk_path
        if not pts and not self.walk_drawing:
            return
        ink = QColor(INK) if not tk.dark or self.show_heat else QColor(tk.ink)
        floor = [fr.proj((x, y, 0.03)) for x, y in pts]
        if self.walk_drawing and self._hover is not None and pts:
            floor.append(fr.proj((self._hover[0], self._hover[1], 0.03)))
        if self.walk_drawing and self._hover is not None and self._hover_z > 0.05:
            # the pointer is on a table or a shelf: the route goes on the floor right under it
            top, foot = fr.proj((self._hover[0], self._hover[1], self._hover_z)), fr.proj((*self._hover, 0.03))
            if top is not None and foot is not None:
                p.setPen(QPen(T.alpha(ink, 0.8), 1.2, Qt.DotLine))
                p.drawLine(top, foot)
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(foot, 5.0, 5.0)
        pen = QPen(T.alpha(ink, 0.75), 1.6, Qt.DashLine)
        p.setPen(pen)
        for a, b in zip(floor, floor[1:]):
            if a is not None and b is not None:
                p.drawLine(a, b)
        if len(pts) >= 2:
            samples = self.walk_samples()
            done = [sm for sm in samples if sm.dist <= self.walk_dist + 1e-6]
            prev = None
            for sm in done:
                sp = fr.proj((sm.x, sm.y, 0.03))
                if sp is not None and prev is not None:
                    p.setPen(QPen(QColor(INK), 6.5, Qt.SolidLine, Qt.RoundCap))
                    p.drawLine(prev, sp)
                    p.setPen(QPen(ramp_color(self.ramp, sm.dbm), 4.5, Qt.SolidLine, Qt.RoundCap))
                    p.drawLine(prev, sp)
                prev = sp
            for sm in wa.roams(done):
                sp = fr.proj((sm.x, sm.y, 0.03))
                if sp is not None:
                    T.draw_pill(p, QPointF(sp.x(), sp.y() - 16), wa.roam_text(done, sm), tk, text_color=tk.ink,
                                border=tk.accent_ring)
        p.setPen(QPen(tk.card, 1.5))
        p.setBrush(ink)
        ends = floor[:len(pts)]
        if len(ends) > 12:                             # a hand-drawn route: only where it starts and ends
            ends = [ends[0], ends[-1]]
        for sp in ends:
            if sp is not None:
                p.drawEllipse(sp, 3.5, 3.5)

    def _paint_phone(self, p: QPainter, fr: Frame, tk) -> None:
        """The walking phone: a handset at the measuring height, its screen in the colour of its signal."""
        if len(self.walk_path) < 2 or not (self.walking or self.walk_dist > 0.0):
            return
        x, y = wa.walk_position(self.walk_path, self.walk_dist)
        z = self.site.slice_z
        top, foot = fr.proj((x, y, z)), fr.proj((x, y, 0.03))
        if top is None:
            return
        rd = self.phone_reading((x, y, z))
        v, ap = rd.signal, rd.serving
        if foot is not None:
            p.setPen(QPen(T.alpha(QColor(INK), 0.7), 1.0, Qt.DashLine))
            p.drawLine(foot, top)
        body = QRectF(top.x() - 6.5, top.y() - 11.5, 13, 23)
        p.setPen(QPen(tk.card, 1.5))
        p.setBrush(QColor("#1b1d22"))
        p.drawRoundedRect(body, 3.0, 3.0)
        p.setPen(Qt.NoPen)
        p.setBrush(ramp_color(self.ramp, v) if ap is not None else tk.N(6))
        p.drawRoundedRect(body.adjusted(2.0, 3.0, -2.0, -4.0), 1.5, 1.5)
        text = f"{fmt_dbm(v)} · {ap.name} · ch {ap.channel}" if ap is not None else "No signal"
        T.draw_pill(p, QPointF(top.x(), top.y() - 24), text, tk, text_color=tk.ink, bold=True)

    # ---------------------------------------------------------------- the phone's screen
    @staticmethod
    def wifi_bars(dbm: float) -> int:
        """0..4 bars, the way phones show Wi-Fi."""
        return sum(dbm >= t for t in (-82.0, -75.0, -67.0, -55.0))

    def phone_screen_rect(self) -> QRectF | None:
        """Where the phone is drawn on the view (bottom right; held up from the bottom edge in the phone's-eye
        view), or None when no walk is under way or the view is too small."""
        if self.on_walk() is None or self.walk_drawing:
            return None
        h = min(380.0 if self.pov else 330.0, self.height() * (0.66 if self.pov else 0.5))
        w = h * 0.5
        if h < 200 or self.width() < w + 340:
            return None
        if self.pov:
            return QRectF(self.width() - w - 40, self.height() - h * 0.94, w, h)
        return QRectF(self.width() - w - 16, self.height() - h - 34, w, h)

    def _paint_phone_screen(self, p: QPainter, tk) -> None:
        """A phone in the hand: the Wi-Fi screen of the walking phone with the access point it is on, the band,
        the channel, the signal, SINR and speed, a graph of the signal along the route and the other radios it
        hears."""
        r = self.phone_screen_rect()
        if r is None:
            return
        x, y, z = self.on_walk()
        rd = self.phone_reading((x, y, z))
        ap, v = rd.serving, rd.signal
        k = r.height() / 380.0                         # everything scales with the phone
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        if self.pov:                                    # a slight tilt, as it sits in a hand
            p.translate(r.center())
            p.rotate(-4.0)
            p.translate(-r.center())
        # body, screen, camera hole
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 70))
        p.drawRoundedRect(r.translated(4 * k, 6 * k), 26 * k, 26 * k)
        p.setPen(QPen(QColor("#3a3d44"), 2.0 * k))
        p.setBrush(QColor("#16181c"))
        p.drawRoundedRect(r, 26 * k, 26 * k)
        scr = r.adjusted(7 * k, 7 * k, -7 * k, -7 * k)
        dark = tk.dark
        bg, ink, muted = ((QColor("#0e1014"), QColor("#f2f4f7"), QColor("#9aa1ac")) if dark else
                          (QColor("#f4f5f8"), QColor("#14171c"), QColor("#6b7280")))
        card = QColor("#1b1f26") if dark else QColor("#ffffff")
        p.setPen(Qt.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(scr, 20 * k, 20 * k)
        p.setBrush(QColor("#000000"))
        p.drawEllipse(QPointF(scr.center().x(), scr.top() + 11 * k), 4.5 * k, 4.5 * k)
        p.setClipRect(scr)

        def font(px: float, weight: int = 500, tab: bool = False) -> QFont:
            f = QFont(T.tabular("body") if tab else T.type("body"))
            f.setPixelSize(max(6, int(round(px * k))))
            f.setWeight(QFont.Weight(weight))
            return f

        pad = 12 * k
        cx0, cw = scr.left() + pad, scr.width() - 2 * pad
        col = ramp_color(self.ramp, v) if ap is not None else muted
        # status bar: clock, Wi-Fi fan, battery
        top = scr.top() + 4 * k
        p.setFont(font(10.5, 600, True))
        p.setPen(ink)
        p.drawText(QRectF(cx0 + 4 * k, top, 50 * k, 16 * k), Qt.AlignLeft | Qt.AlignVCenter,
                   QTime.currentTime().toString("HH:mm"))
        bars = self.wifi_bars(v) if ap is not None else 0
        self._wifi_fan(p, QPointF(scr.right() - 46 * k, top + 13 * k), 10 * k, bars, ink, muted)
        bat = QRectF(scr.right() - 32 * k, top + 4 * k, 18 * k, 9 * k)
        p.setPen(QPen(ink, 1.0 * k))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(bat, 2 * k, 2 * k)
        p.setPen(Qt.NoPen)
        p.setBrush(ink)
        p.drawRoundedRect(bat.adjusted(1.6 * k, 1.6 * k, -6 * k, -1.6 * k), 1 * k, 1 * k)
        yy = top + 26 * k
        p.setFont(font(17, 700))
        p.setPen(ink)
        p.drawText(QRectF(cx0, yy, cw * 0.55, 22 * k), Qt.AlignLeft | Qt.AlignVCenter, "Wi-Fi")
        # clear PASS / WEAK technician badge right in the phone header
        lk_hdr = wl.link(self.site, v, ap, rd.interference, len(rd.sharing)) if ap is not None else None
        if ap is None:
            b_txt, b_bg = "NO SIGNAL", QColor("#c62828")
        elif v >= -55.0 and rd.sinr >= 25.0 and (lk_hdr is None or lk_hdr.snr_db >= 25.0):
            b_txt, b_bg = "✓ PASS", QColor("#1f8f45")
        else:
            b_txt, b_bg = "WEAK", QColor("#d97706")
        pill = QRectF(cx0 + cw - 58 * k, yy + 2 * k, 58 * k, 18 * k)
        p.setPen(Qt.NoPen)
        p.setBrush(b_bg)
        p.drawRoundedRect(pill, 9 * k, 9 * k)
        p.setFont(font(9.0, 700))
        p.setPen(QColor("#ffffff"))
        p.drawText(pill, Qt.AlignCenter, b_txt)
        yy += 28 * k
        # the network it is on
        c = QRectF(cx0, yy, cw, 96 * k)
        p.setPen(Qt.NoPen)
        p.setBrush(card)
        p.drawRoundedRect(c, 12 * k, 12 * k)
        ci = c.adjusted(10 * k, 8 * k, -10 * k, -8 * k)
        if ap is None:
            p.setFont(font(13, 600))
            p.setPen(muted)
            p.drawText(ci, Qt.AlignCenter, "No Wi-Fi here\nSearching…")
        else:
            self._wifi_fan(p, QPointF(ci.right() - 10 * k, ci.top() + 17 * k), 10 * k, bars, col, muted)
            p.setFont(font(14.5, 700))
            p.setPen(ink)
            p.drawText(QRectF(ci.left(), ci.top(), ci.width() - 26 * k, 20 * k), Qt.AlignLeft | Qt.AlignVCenter,
                       T.fm(p.font()).elidedText(ap.name, Qt.ElideRight, ci.width() - 26 * k))
            p.setFont(font(10.5, 500))
            p.setPen(QColor("#2fb36b"))
            p.drawText(QRectF(ci.left(), ci.top() + 20 * k, ci.width(), 15 * k), Qt.AlignLeft | Qt.AlignVCenter,
                       "Connected" + (f" · {ws.BAND_TITLES[ap.band]}" if ap.band else ""))
            p.setPen(muted)
            p.drawText(QRectF(ci.left(), ci.top() + 36 * k, ci.width(), 15 * k), Qt.AlignLeft | Qt.AlignVCenter,
                       T.fm(p.font()).elidedText(f"Channel {wc.channel_title(ap.band, ap.channel, ap.width)}",
                                                 Qt.ElideRight, ci.width()))
            big = font(22, 700, True)
            text = fmt_dbm(v)
            while T.fm(big).horizontalAdvance(text) > ci.width() * 0.62 and big.pixelSize() > 8:
                big.setPixelSize(big.pixelSize() - 1)
            p.setFont(big)
            p.setPen(col)
            tw = T.fm(big).horizontalAdvance(text)
            p.drawText(QRectF(ci.left(), ci.top() + 52 * k, tw + 2, 28 * k), Qt.AlignLeft | Qt.AlignVCenter, text)
            p.setFont(font(10.5, 600))
            p.setPen(ink)
            room = ci.width() - tw - 8 * k
            if room > 24 * k:
                p.drawText(QRectF(ci.right() - room, ci.top() + 52 * k, room, 28 * k), Qt.AlignRight | Qt.AlignVCenter,
                           T.fm(p.font()).elidedText(ws.band_title(v), Qt.ElideRight, room))
        yy = c.bottom() + 8 * k
        # SINR, uplink SNR and speed
        rows = []
        if ap is not None:
            lk = wl.link(self.site, v, ap, rd.interference, len(rd.sharing))
            rows.append(("SINR", f"{rd.sinr:.0f} dB · {wm.SINR.class_name(rd.sinr)}"))
            if lk is not None:
                up_tag = f"{lk.up_snr_db:.0f} dB" + (f" · MCS {lk.mcs}" if lk.mcs >= 0 else "")
                rows.append(("Uplink", up_tag))
                rows.append(("Speed", lk.speed_text()))
            others = len(rd.sharing)
            rows.append(("Channel", "to itself" if not others else f"shared with {others}"))
        p.setFont(font(10.0, 500))
        for name, val in rows:
            p.setPen(muted)
            p.drawText(QRectF(cx0 + 2 * k, yy, cw * 0.32, 15 * k), Qt.AlignLeft | Qt.AlignVCenter, name)
            p.setPen(ink)
            p.drawText(QRectF(cx0 + cw * 0.3, yy, cw * 0.7 - 2 * k, 15 * k), Qt.AlignRight | Qt.AlignVCenter,
                       T.fm(p.font()).elidedText(val, Qt.ElideRight, cw * 0.7 - 2 * k))
            yy += 15.5 * k
        yy += 3 * k
        # the signal along the route so far
        g = QRectF(cx0, yy, cw, 58 * k)
        p.setPen(Qt.NoPen)
        p.setBrush(card)
        p.drawRoundedRect(g, 10 * k, 10 * k)
        p.setFont(font(9, 600))
        p.setPen(muted)
        p.drawText(QRectF(g.left() + 8 * k, g.top() + 3 * k, g.width() - 16 * k, 13 * k),
                   Qt.AlignLeft | Qt.AlignVCenter, "Route signal (−55 dBm)")
        gp = g.adjusted(8 * k, 18 * k, -8 * k, -6 * k)
        samples = [sm for sm in self.walk_samples() if sm.dist <= self.walk_dist + 1e-6]
        span = 15.0                                     # metres shown
        lo_d = max(0.0, self.walk_dist - span)
        samples = [sm for sm in samples if sm.dist >= lo_d]

        def gpt(sm) -> QPointF:
            fx = (sm.dist - lo_d) / span
            fy = (ws.clamp(sm.dbm, -95.0, -30.0) + 95.0) / 65.0
            return QPointF(gp.left() + fx * gp.width(), gp.bottom() - fy * gp.height())
        p.setPen(QPen(T.alpha(QColor("#23a046"), 0.55), 1.0 * k, Qt.DashLine))
        yl55 = gp.bottom() - (-55.0 + 95.0) / 65.0 * gp.height()
        p.drawLine(QPointF(gp.left(), yl55), QPointF(gp.right(), yl55))
        p.setPen(QPen(T.alpha(muted, 0.35), 1.0 * k, Qt.DashLine))
        for lvl in (-67.0, -82.0):
            yl = gp.bottom() - (lvl + 95.0) / 65.0 * gp.height()
            p.drawLine(QPointF(gp.left(), yl), QPointF(gp.right(), yl))
        for a, b in zip(samples, samples[1:]):
            p.setPen(QPen(ramp_color(self.ramp, b.dbm) if b.ap else muted, 2.2 * k, Qt.SolidLine, Qt.RoundCap))
            p.drawLine(gpt(a), gpt(b))
        p.setPen(QPen(T.alpha(ink, 0.6), 1.0 * k, Qt.DotLine))
        for sm in wa.roams(samples):
            q = gpt(sm)
            p.drawLine(QPointF(q.x(), gp.top()), QPointF(q.x(), gp.bottom()))
        yy = g.bottom() + 8 * k
        # the other radios it hears
        p.setFont(font(9, 600))
        p.setPen(muted)
        p.drawText(QRectF(cx0 + 2 * k, yy, cw, 13 * k), Qt.AlignLeft | Qt.AlignVCenter, "OTHER NETWORKS")
        yy += 15 * k
        p.setFont(font(10, 500))
        heard = [(e, d) for e, d in self.phone_heard((x, y, z)) if e != ap and d > -95.0][:4]
        if not heard:
            p.setPen(muted)
            p.drawText(QRectF(cx0 + 2 * k, yy, cw, 15 * k), Qt.AlignLeft | Qt.AlignVCenter, "None in range")
        for e, d in heard:
            if yy + 15 * k > scr.bottom() - 14 * k:
                break
            self._wifi_fan(p, QPointF(cx0 + 8 * k, yy + 12 * k), 6.5 * k, self.wifi_bars(d),
                           muted if e.neighbour else ink, T.alpha(muted, 0.4))
            p.setPen(muted if e.neighbour else ink)
            name = e.name + (" (neighbour)" if e.neighbour else "")
            right = f"ch {e.channel} · {d:.0f}"
            rw = T.fm(p.font()).horizontalAdvance(right) + 4 * k
            badge = QRectF(cx0 + 18 * k, yy + 2.5 * k, 19 * k, 10 * k)     # the band, as a small tag
            p.save()
            p.setPen(QPen(muted, 0.8 * k))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(badge, 3 * k, 3 * k)
            p.setFont(font(7.5, 700))
            p.drawText(badge, Qt.AlignCenter, e.band)
            p.restore()
            nx = badge.right() + 4 * k
            p.setPen(muted if e.neighbour else ink)
            p.drawText(QRectF(nx, yy, cx0 + cw - rw - nx, 15 * k), Qt.AlignLeft | Qt.AlignVCenter,
                       T.fm(p.font()).elidedText(name, Qt.ElideRight, cx0 + cw - rw - nx - 2 * k))
            p.setPen(muted)
            p.drawText(QRectF(cx0 + cw - rw, yy, rw - 2 * k, 15 * k), Qt.AlignRight | Qt.AlignVCenter, right)
            yy += 16 * k
        # a roam just happened: a banner on top
        recent = [sm for sm in wa.roams(samples) if self.walk_dist - sm.dist < 2.5]
        if recent:
            sm = recent[-1]
            b = QRectF(scr.left() + 8 * k, scr.top() + 24 * k, scr.width() - 16 * k, 30 * k)
            p.setPen(Qt.NoPen)
            p.setBrush(T.alpha(tk.accent_ring, 0.95))
            p.drawRoundedRect(b, 10 * k, 10 * k)
            p.setFont(font(10.5, 700))
            p.setPen(QColor("#ffffff"))
            msg = wa.roam_text(samples, sm)
            p.drawText(b, Qt.AlignCenter, T.fm(p.font()).elidedText(msg, Qt.ElideRight, b.width() - 12 * k))
        # home bar
        p.setClipping(False)
        p.setPen(Qt.NoPen)
        p.setBrush(T.alpha(ink, 0.5))
        p.drawRoundedRect(QRectF(scr.center().x() - 30 * k, scr.bottom() - 8 * k, 60 * k, 3.5 * k), 2 * k, 2 * k)
        p.restore()

    @staticmethod
    def _wifi_fan(p: QPainter, at: QPointF, size: float, bars: int, on: QColor, off: QColor) -> None:
        """The Wi-Fi symbol: a dot and three arcs, lit up to ``bars`` (0..4)."""
        p.save()
        p.setBrush(Qt.NoBrush)
        for i in range(3, 0, -1):
            rr = size * i / 3.0
            p.setPen(QPen(on if bars > i else off, max(1.2, size * 0.2), Qt.SolidLine, Qt.RoundCap))
            p.drawArc(QRectF(at.x() - rr, at.y() - rr, 2 * rr, 2 * rr), 45 * 16, 90 * 16)
        p.setPen(Qt.NoPen)
        p.setBrush(on if bars > 0 else off)
        p.drawEllipse(at, size * 0.14, size * 0.14)
        p.restore()

    def _paint_hover(self, p: QPainter, fr: Frame, tk) -> None:
        """The reading under the pointer: the straight path from the serving access point, everything it
        crosses, and the signal that arrives."""
        if self._hover is None or self._drag is not None:
            return
        s = self.site
        x, y = self._hover
        pt = (x, y, s.slice_z)
        hkey = (round(x, 2), round(y, 2), s.slice_z, self._rev, self.band, self.map_kind, self.map_channel)
        if hkey != self._hover_key or self._hover_cache is None:
            if self.map_kind in ("sinr", "sharing"):
                rd = wi.best_reading(s, pt, self.band, self._walls)       # the band a phone would pick here
                v, ap = rd.signal, rd.serving
            else:
                v, ap = s.best(pt, self._walls, self.band)
                rd = wi.reading(s, pt, ap.band, self._walls) if ap is not None else None
            crossings = ()
            if ap is not None:
                freq = ws.emitter_freq_mhz(ap) if s.physics == "full" else ws.BAND_MHZ.get(ap.band, ws.BAND_MHZ["5"])
                crossings = tuple(s.crossings((ap.x, ap.y, ap.z), pt, ap.band, self._walls, freq))
            if ap is None:
                text = "No access point is transmitting" + (f" on {ws.BAND_TITLES[self.band]}" if self.band else "")
            else:
                dist = math.dist((ap.x, ap.y, ap.z), pt)
                text = (f"{fmt_dbm(v)} · {ws.band_title(v)} · from {ap.name}, {dist:.1f} m · "
                        f"{ws.BAND_TITLES[ap.band]} ch {ap.channel}")
            lines = [text]
            lk = wl.link(s, v, ap, rd.interference if rd is not None else None, len(rd.sharing) if rd is not None else 0)
            if lk is not None:
                lines.append(self.link_text(lk))
            if rd is not None and rd.serving is not None and len(rd.heard) > 1:
                lines.append(f"SINR {rd.sinr:.0f} dB ({wm.SINR.class_name(rd.sinr)}) · {rd.sharing_text()}")
            if self.map_kind == "channel" and self.map_channel:
                b, ch = self.map_channel
                lvl = wi.channel_level(s, pt, b, ch, 20, self._walls)
                lines.append(f"{ws.BAND_TITLES[b]} channel {ch} here: "
                             + ("silent" if lvl <= ws.NO_SIGNAL else f"{fmt_dbm(lvl)} · {wm.CHANNEL.class_name(lvl)}"))
            self._hover_key = hkey
            self._hover_cache = (ap, crossings, lines)
        ap, crossings, lines = self._hover_cache
        floor_pt, at = fr.proj((x, y, 0.0)), fr.proj(pt)
        if at is None or floor_pt is None:
            return
        ink = QColor(INK) if not tk.dark or self.show_heat else QColor(tk.ink)
        p.setPen(QPen(ink, 1.0))
        p.drawLine(floor_pt, at)
        if ap is not None:
            src = fr.proj((ap.x, ap.y, ap.z))
            if src is not None:
                p.setPen(QPen(ink, 1.3, Qt.DashLine))
                p.drawLine(src, at)
            for cpt, loss, what in crossings:
                sp = fr.proj(cpt)
                if sp is None:
                    continue
                p.setPen(QPen(tk.card, 1.5))
                p.setBrush(tk.ink)
                p.drawEllipse(sp, 4.0, 4.0)
                T.draw_pill(p, QPointF(sp.x(), sp.y() - 14),
                            f"{what} −{round(loss, 1):g} dB" if loss else what, tk, text_color=tk.ink)
        p.setPen(QPen(tk.card, 1.5))
        p.setBrush(tk.ink)
        p.drawEllipse(at, 3.5, 3.5)
        cy = ws.clamp(self._hover_pos.y() + 22, 16, self.height() - 20 - 21 * len(lines))
        for k, line in enumerate(lines):
            first = k == 0
            pt_, hh = (8.5, 20.0) if first else (8.0, 18.0)
            w = T.pill_width(line, pt=pt_, bold=first, height=hh, pad=8.0)
            cx = ws.clamp(self._hover_pos.x() + 14 + w / 2, w / 2 + 6, self.width() - w / 2 - 6)
            T.draw_pill(p, QPointF(cx, cy + 21 * k), line, tk, text_color=tk.ink, pt=pt_, bold=first, height=hh,
                        pad=8.0)

    @staticmethod
    def link_text(lk) -> str:
        """'SNR 31 dB · MCS 11 · 288-649 Mbit/s · phone heard at −72 dBm (the phone limits) · ±5 dB'."""
        if lk.rate_hi <= 0.0:
            return f"No usable link · phone heard at {fmt_dbm(lk.up_dbm)} · ±{lk.spread_db:g} dB"
        up = f"phone heard at {fmt_dbm(lk.up_dbm)}" + (" (the phone limits)" if lk.uplink_limits else "")
        mcs = f"MCS {lk.mcs} · " if getattr(lk, "mcs", -1) >= 0 else ""
        return f"SNR {lk.snr_db:.0f} dB · {mcs}{lk.speed_text()} · {up} · ±{lk.spread_db:g} dB"

    def legend_rect(self) -> QRectF:
        h = 62 + 20 * len(self.scale.rows()) + 30
        return QRectF(12, self.height() - h - 34, 286, h)      # bottom left: the corner the room leaves free

    def legend_subtitle(self) -> str:
        band = f"{ws.BAND_TITLES[self.band]}, " if self.band else ""
        at = f"{self.site.slice_z:g} m above the floor"
        if self.map_kind == "channel" and self.map_channel:
            b, ch = self.map_channel
            return f"{ws.BAND_TITLES[b]} channel {ch}: every radio's power, {at}"
        return f"{wm.SUBTITLES.get(self.map_kind, '')}, {band}{at}"

    def _paint_legend(self, p: QPainter, tk) -> None:
        """The key, on the picture itself: a colour bar, the classes with their share of the floor, and what
        kind of number this is."""
        r = self.legend_rect()
        if self.width() < r.width() + 160 or self.height() < r.height() + 60:
            return
        sc = self.scale
        p.save()
        p.setPen(QPen(tk.card_border, 1.0))
        p.setBrush(T.alpha(tk.card, 0.94))
        p.drawRoundedRect(r, 10, 10)
        x, y, w = r.left() + 12, r.top() + 10, r.width() - 24
        p.setPen(tk.ink)
        p.setFont(T.type("label"))
        p.drawText(QRectF(x, y, w, 18), Qt.AlignLeft | Qt.AlignVCenter, sc.title)
        p.setFont(T.type("caption", weight=500))
        p.setPen(tk.muted)
        sub = self.legend_subtitle()
        p.drawText(QRectF(x, y + 18, w, 16), Qt.AlignLeft | Qt.AlignVCenter,
                   T.fm(T.type("caption", weight=500)).elidedText(sub, Qt.ElideRight, w))
        bar = QRectF(x, y + 40, w, 9)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        p.drawImage(bar, ramp_image(self.ramp))
        p.setPen(QPen(tk.card_border, 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRect(bar)
        rows = sc.rows()
        cols = [ramp_color(self.ramp, sc.swatch(i)) for i in range(len(sc.classes))]
        if sc.none_row:
            cols.append(tk.N(3))
        f_name, f_num = T.type("caption"), T.tabular("caption")
        ry = bar.bottom() + 8
        for i, (name, limit) in enumerate(rows):
            p.setPen(QPen(tk.card_border, 1.0))
            p.setBrush(cols[i])
            p.drawRoundedRect(QRectF(x, ry + 4, 12, 12), 3, 3)
            p.setFont(f_name)
            p.setPen(tk.ink)
            p.drawText(QRectF(x + 20, ry, 76, 20), Qt.AlignLeft | Qt.AlignVCenter, name)
            p.setFont(f_num)
            p.setPen(tk.muted)
            p.drawText(QRectF(x + 96, ry, 128, 20), Qt.AlignLeft | Qt.AlignVCenter,
                       T.fm(f_num).elidedText(limit, Qt.ElideRight, 128))
            p.setPen(tk.ink)
            share = self.shares[i] if i < len(self.shares) else 0.0
            p.drawText(QRectF(x + w - 46, ry, 46, 20), Qt.AlignRight | Qt.AlignVCenter,
                       "< 1 %" if 0 < share < 0.5 else f"{share:.0f} %")
            ry += 20
        p.setFont(T.type("caption", weight=500))
        p.setPen(tk.muted)
        floor = f"% = share of the {'indoor ' if self.site.outside_rects() else ''}floor"
        if self.map_kind == "signal":
            if self.site.physics == "full":
                foot = (f"{floor}. Full RF (Fresnel + diffraction + 3D antenna), "
                        f"±{ws.UNCERTAINTY_DB.get(self.site.clutter, 5.0):g} dB estimate.")
            else:
                foot = (f"{floor}. Predicted ±{ws.UNCERTAINTY_DB.get(self.site.clutter, 5.0):g} dB from distance, walls "
                        "and obstacles: an estimate, not a site survey.")
        else:
            foot = (f"{floor}{' with service' if self.map_kind == 'sharing' else ''}. Every radio counted as sending "
                    "at once: the busy hour.")
        p.drawText(QRectF(x, ry + 2, w, 30), Qt.AlignLeft | Qt.TextWordWrap, foot)
        p.restore()

    def _paint_hud(self, p: QPainter, tk) -> None:
        f = T.type("caption", weight=500)
        p.setFont(f)
        p.setPen(tk.muted)
        if self.pov:
            hint = "Phone view · Drag: look around · Scroll: zoom · Double-click: look ahead"
        elif self.walk_drawing:
            hint = "Hold and draw a walk path on the floor (or click points) · Release or Enter to finish · Esc to cancel"
        else:
            hint = "Drag: rotate · Scroll: zoom · Right-drag: move · Drag an AP to reposition · Double-click: fit view"
        if self._gl is None and self._gl_tried and self._want_gl:
            hint = f"No waves or fog in the air: no usable graphics card ({self.gl_reason}). " + hint
        p.drawText(QRectF(10, self.height() - 24, self.width() - 20, 18), Qt.AlignLeft | Qt.AlignVCenter,
                   T.fm(f).elidedText(hint, Qt.ElideRight, self.width() - 20))
        note = self.gpu_note()
        if note:
            p.drawText(QRectF(10, 8, self.width() - 20, 18), Qt.AlignRight | Qt.AlignVCenter,
                       T.fm(f).elidedText(note, Qt.ElideLeft, self.width() - 20))
        if not any(a.enabled and not a.neighbour for a in self.site.aps):
            p.setFont(T.type("label"))
            p.drawText(QRectF(0, 10, self.width(), 24), Qt.AlignCenter,
                       "No access point is transmitting – add one in the panel")

    # ---------------------------------------------------------------- interaction
    def ap_at(self, pos: QPointF) -> int:
        fr = self._frame()
        best, hit = 1e9, -1
        for i, ap in enumerate(self.site.aps):
            sp = fr.proj((ap.x, ap.y, ap.z))
            if sp is None:
                continue
            dist = math.hypot(sp.x() - pos.x(), sp.y() - pos.y())
            rad = max(self.ap_radius(fr, ap) + 4, 22.0 if ap_pixmap(ap) is not None else 0.0)
            if dist <= rad and dist < best:
                best, hit = dist, i
        return hit

    def select_ap(self, idx: int) -> None:
        self.selected = idx if 0 <= idx < len(self.site.aps) else -1
        self.update()

    def select_wall(self, idx: int) -> None:
        self.selected_wall = idx
        self.update()

    def pick(self, pos: QPointF) -> tuple | None:
        """What the pointer is on: (x, y, z) of the first furniture top or side, or of the floor, the view ray
        meets inside the room; None off the floor."""
        fr = self._frame()
        e, d = fr.eye, fr.ray(pos.x(), pos.y())
        s = self.site
        best = math.inf
        for o in s.obstacles:
            lo, hi = (o.x, o.y, o.z0), (o.x + o.w, o.y + o.d, o.z0 + o.h)
            t0, t1 = 0.0, math.inf
            for i in range(3):
                if abs(d[i]) < 1e-12:
                    if not lo[i] <= e[i] <= hi[i]:
                        t0 = math.inf
                        break
                    continue
                a, b = (lo[i] - e[i]) / d[i], (hi[i] - e[i]) / d[i]
                t0, t1 = max(t0, min(a, b)), min(t1, max(a, b))
            if t0 <= t1 and 0.0 < t0 < best:
                best = t0
        hit = fr.on_plane(pos.x(), pos.y(), 0.0)
        if hit is not None and math.dist(e, hit) < best:
            best = math.dist(e, hit)
        if not math.isfinite(best):
            return None
        x, y, z = (e[i] + d[i] * best for i in range(3))
        if not (0 <= x <= s.width and 0 <= y <= s.depth):
            return None
        return (x, y, max(0.0, z))

    def mousePressEvent(self, ev):
        pos = ev.position()
        if self.walk_drawing:
            if ev.button() == Qt.LeftButton:
                hit = self.pick(pos)
                self._stroke = len(self.walk_path)
                if hit is not None:
                    self.add_route_point(hit[0], hit[1])
            elif ev.button() == Qt.RightButton:
                self.finish_drawing_walk()
            self.update()
            return
        if self.pov and ev.button() in (Qt.LeftButton, Qt.RightButton, Qt.MiddleButton):
            self._drag = ("look", pos)
            self.update()
            return
        if ev.button() == Qt.LeftButton:
            hit = self.ap_at(pos)
            if hit >= 0:
                self.selected = hit
                self.ap_picked.emit(hit)
                self._drag = ("ap", pos)
            else:
                self._drag = ("orbit", pos)
        elif ev.button() in (Qt.RightButton, Qt.MiddleButton):
            self._drag = ("pan", pos)
        self.update()

    def mouseMoveEvent(self, ev):
        pos = ev.position()
        if self._drag is None:
            self._set_hover(pos)
            if self.walk_drawing and self._stroke is not None and ev.buttons() & Qt.LeftButton \
                    and self._hover is not None:
                if self.add_route_point(*self._hover, min_step=STROKE_STEP):   # drawing the route freehand
                    self.update()
            if not self.walk_drawing:
                self.setCursor(Qt.PointingHandCursor if self.ap_at(pos) >= 0 else Qt.ArrowCursor)
            return
        mode, last = self._drag
        dx, dy = pos.x() - last.x(), pos.y() - last.y()
        cam = self.cam
        if mode == "look":
            lk = self._pov_look
            lk[0] = (lk[0] + dx * 0.006 + math.pi) % (2 * math.pi) - math.pi
            lk[1] = ws.clamp(lk[1] + dy * 0.006, math.radians(-40), math.radians(70))
            self._apply_pov(0.0)
        elif mode == "orbit":
            cam.yaw -= dx * 0.008
            cam.pitch = ws.clamp(cam.pitch + dy * 0.008, math.radians(6), math.radians(88))
        elif mode == "pan":
            fr = self._frame()
            k = cam.dist / fr.focal
            fh = math.hypot(fr.f[0], fr.f[1]) or 1e-9
            fwd = (fr.f[0] / fh, fr.f[1] / fh)
            cam.target = (cam.target[0] - fr.r[0] * dx * k + fwd[0] * dy * k,
                          cam.target[1] - fr.r[1] * dx * k + fwd[1] * dy * k, cam.target[2])
        elif mode == "ap" and 0 <= self.selected < len(self.site.aps):
            ap = self.site.aps[self.selected]
            hit = self._frame().on_plane(pos.x(), pos.y(), ap.z)
            if hit is not None:
                ap.x = ws.clamp(hit[0], 0.0, self.site.width)
                ap.y = ws.clamp(hit[1], 0.0, self.site.depth)
                self.site_changed()
                self.edited.emit()
        self._drag = (mode, pos)
        self.update()

    def mouseReleaseEvent(self, ev):
        if self.walk_drawing and self._stroke is not None and ev.button() == Qt.LeftButton:
            drawn = len(self.walk_path) - self._stroke
            self._stroke = None
            if drawn >= 4 and len(self.walk_path) >= 2:      # a line was drawn (not a click): that is the route
                self.finish_drawing_walk()
        self._drag = None
        self.update()

    def mouseDoubleClickEvent(self, ev):
        if self.walk_drawing:
            self.finish_drawing_walk()
            return
        if self.pov:
            self._pov_look = [0.0, math.radians(12.0)]
            self._apply_pov(0.0)
            self.update()
            return
        if self.ap_at(ev.position()) < 0:
            self.fit()

    def keyPressEvent(self, ev):
        if self.walk_drawing and ev.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.finish_drawing_walk()
        elif self.walk_drawing and ev.key() == Qt.Key_Escape:
            self.walk_drawing = False
            self.setCursor(Qt.ArrowCursor)
            self.set_walk_path([])
        else:
            super().keyPressEvent(ev)

    def wheelEvent(self, ev):
        if self.pov:
            self.cam.fov = ws.clamp(self.cam.fov * 0.93 ** (ev.angleDelta().y() / 120.0), math.radians(30),
                                    math.radians(100))
            self.update()
            return
        s = self.site
        diag = math.sqrt(s.width ** 2 + s.depth ** 2 + s.height ** 2)
        self.cam.dist = ws.clamp(self.cam.dist * 0.9 ** (ev.angleDelta().y() / 120.0), 0.8, diag * 12)
        self.update()

    def leaveEvent(self, _ev):
        if self._hover is not None:
            self._hover = None
            self.update()
            self.probe_changed.emit()

    def _set_hover(self, pos: QPointF) -> None:
        hit = self.pick(pos)                        # on a table or a shelf: the floor under the spot clicked
        hover = (hit[0], hit[1]) if hit is not None else None
        self._hover_z = hit[2] if hit is not None else 0.0
        if hover != self._hover or hover is not None:
            moved = hover != self._hover
            self._hover, self._hover_pos = hover, pos
            self.update()
            if moved:
                self.probe_changed.emit()


# ============================================================================ window: view + panel
def _spin(lo: float, hi: float, step: float, suffix: str, decimals: int = 1) -> QDoubleSpinBox:
    s = QDoubleSpinBox()
    s.setRange(lo, hi)
    s.setSingleStep(step)
    s.setDecimals(decimals)
    s.setSuffix(suffix)
    s.setKeyboardTracking(False)
    return s


def _combo(items) -> QComboBox:
    c = QComboBox()
    for key, title in items:
        c.addItem(title, key)
        c.setItemData(c.count() - 1, title, Qt.ToolTipRole)
    c.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)     # long names must not widen the panel
    c.setMinimumContentsLength(16)
    c.view().setMinimumWidth(c.view().sizeHintForColumn(0) + 24)              # the open list shows them whole
    return c


def _set_combo(c: QComboBox, key) -> None:
    i = c.findData(key)
    c.setCurrentIndex(i if i >= 0 else 0)


def _collapsible(title: str, body: QWidget, expanded: bool = False) -> QWidget:
    """Clean disclosure toggle that hides engineer-level controls until a technician asks for them."""
    wrap = QWidget()
    lay = QVBoxLayout(wrap)
    lay.setContentsMargins(0, 2, 0, 0)
    lay.setSpacing(6)
    btn = QPushButton(f"{'▾' if expanded else '▸'}  {title}")
    btn.setCheckable(True)
    btn.setChecked(expanded)
    btn.setFlat(True)
    btn.setCursor(Qt.PointingHandCursor)
    btn.setStyleSheet("QPushButton { text-align: left; font-weight: 600; padding: 4px 2px; border: none; }")
    body.setVisible(expanded)

    def _toggle(on: bool) -> None:
        btn.setText(f"{'▾' if on else '▸'}  {title}")
        body.setVisible(on)

    btn.toggled.connect(_toggle)
    lay.addWidget(btn)
    lay.addWidget(body)
    return wrap


def _tab_page(*widgets) -> QScrollArea:
    """One scrollable tab page with calm spacing and zero horizontal scrollbar."""
    page = QWidget()
    v = QVBoxLayout(page)
    v.setContentsMargins(10, 10, 10, 12)
    v.setSpacing(10)
    for w in widgets:
        v.addWidget(w)
    v.addStretch(1)
    sc = QScrollArea()
    sc.setWidgetResizable(True)
    sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    sc.setFrameShape(QScrollArea.NoFrame)
    sc.setWidget(page)
    return sc


class SiteWindow(QWidget):
    """The 3D site view with a technician-first side panel.  ``save`` receives ``site.to_dict()`` and the view
    settings after every change."""

    def __init__(self, site: ws.Site, save=None, title: str = "", parent=None, gl: bool | None = None,
                 ui: dict | None = None):
        super().__init__(parent, Qt.Window)
        self.site = site
        self._save = save
        self._loading = False
        self.setWindowTitle("3D Wi-Fi Planner" + (f" – {title}" if title else ""))
        self.view = SiteView(site, gl=gl)
        ui = ui if isinstance(ui, dict) else {}
        self.view.set_look(heat=bool(ui.get("heat", True)), ramp=ui.get("ramp"), drift=bool(ui.get("drift", True)),
                           air=ui.get("air") if isinstance(ui.get("air"), str) else None,
                           glow=ui.get("glow") if isinstance(ui.get("glow"), (int, float)) else None)
        self.view.packets = bool(ui.get("packets", True))
        mc = ui.get("map_channel")
        self.view.band = ui.get("band") if ui.get("band") in ws.BANDS else None
        self.view.map_kind = ui.get("map") if ui.get("map") in wm.METRICS else "signal"
        if isinstance(mc, list) and len(mc) == 2 and mc[0] in ws.BANDS and mc[1] in wc.CHANNELS[mc[0]]:
            self.view.map_channel = (mc[0], int(mc[1]))
        self.view.site_changed()
        walk = ui.get("walk")
        if isinstance(walk, list):
            try:
                self.view.set_walk_path([(float(a), float(b)) for a, b in walk][:2000])
            except (TypeError, ValueError):
                pass
        if isinstance(ui.get("walk_speed"), (int, float)) and 0.1 <= ui["walk_speed"] <= 50:
            self.view.walk_speed = float(ui["walk_speed"])
        self.view.edited.connect(self._view_edited)
        self.view.ap_picked.connect(self._ap_picked)
        self._spec_timer = QTimer(self)
        self._spec_timer.setSingleShot(True)
        self._spec_timer.setInterval(40)
        self._spec_timer.timeout.connect(self.update_spectrum)
        self.view.probe_changed.connect(self._spec_timer.start)
        self.view.map_changed.connect(self._map_changed)
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(500)
        self._save_timer.timeout.connect(self.flush)

        # Build the sections first so cross-references (like Undo & quick toggles) connect cleanly
        header = self._room_box()
        view_box = self._view_box()
        quick_bar = self._quick_view_box()
        aps_box = self._aps_box()
        plan_box = self._plan_box()
        walk_box = self._walk_box()
        space_box = self._space_box()
        walls_box = self._walls_box()
        obs_box = self._obstacles_box()
        chans_box = self._channels_box()

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(_tab_page(quick_bar, aps_box, plan_box), "Install")
        self.tabs.addTab(_tab_page(walk_box), "Phone Test")
        self.tabs.addTab(_tab_page(space_box, walls_box, obs_box), "Walls")
        self.tabs.addTab(_tab_page(chans_box, view_box), "Channels")

        sidebar = QWidget()
        sidebar.setFixedWidth(404)
        sv = QVBoxLayout(sidebar)
        sv.setContentsMargins(0, 0, 0, 0)
        sv.setSpacing(0)
        sv.addWidget(header)
        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setFrameShadow(QFrame.Plain)
        sep.setStyleSheet(f"color: {T.tokens().card_border.name()};")
        sv.addWidget(sep)
        sv.addWidget(self.tabs, 1)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self.view, 1)
        lay.addWidget(sidebar)
        self.resize(1280, 800)
        self.reload()

    def ui_state(self) -> dict:
        return {"heat": self.view.show_heat, "glow": self.view.glow, "ramp": self.view.ramp, "drift": self.view.drift,
                "air": self.view.air, "packets": self.view.packets,
                "walk": [[round(x, 3), round(y, 3)] for x, y in self.view.walk_path], "walk_speed": self.view.walk_speed,
                "band": self.view.band, "map": self.view.map_kind,
                "map_channel": list(self.view.map_channel) if self.view.map_channel else None}

    # ---------------------------------------------------------------- panel sections
    def _packets_toggled(self, on: bool) -> None:
        self.view.packets = bool(on)
        self.view.update()
        self._save_timer.start()

    def _walk_box(self) -> QGroupBox:
        box = QGroupBox("Test Wi-Fi with a virtual phone")
        v = QVBoxLayout(box)
        v.setSpacing(8)
        tip = QLabel("Draw a line through the rooms on the 3D map. The phone walks the path and shows the exact "
                     "signal and speed a customer would get.")
        tip.setWordWrap(True)
        tip.setProperty("role", "caption")
        v.addWidget(tip)
        row = QHBoxLayout()
        self.k_draw = QPushButton("Draw route")
        self.k_draw.setCheckable(True)
        self.k_draw.setProperty("role", "primary")
        self.k_draw.setToolTip("Hold the mouse button and draw the route on the floor (over furniture too), or click\n"
                               "points one by one; let go, double-click, Enter or right-click to finish (Esc cancels)")
        self.k_walk = QPushButton("Walk")
        self.k_walk.setCheckable(True)
        self.k_clear = QPushButton("Clear")
        for b_ in (self.k_draw, self.k_walk, self.k_clear):
            row.addWidget(b_)
        row.addStretch(1)
        speed_row = QHBoxLayout()
        speed_row.addWidget(QLabel("Walk speed"))
        self.k_speed = _combo([(1.4, "Normal walk"), (4.2, "Fast (3×)"), (14.0, "Quick scan (10×)")])
        speed_row.addWidget(self.k_speed, 1)
        self.k_pov = QCheckBox("First-person view (phone in hand)")
        self.k_pov.setToolTip("Walk the route yourself at eye height, with the phone in your hand showing signal,\n"
                              "PASS/WEAK status and channel. Drag to look around; double-click to look ahead.")
        self.k_pass_lbl = QLabel()
        self.k_pass_lbl.setWordWrap(True)
        self.k_pass_lbl.setVisible(False)
        self.k_status = QLabel()
        self.k_status.setWordWrap(True)
        v.addLayout(row)
        v.addLayout(speed_row)
        v.addWidget(self.k_pov)
        v.addWidget(self.k_pass_lbl)
        v.addWidget(self.k_status)
        self.k_draw.toggled.connect(self._walk_draw_toggled)
        self.k_walk.toggled.connect(self._walk_play_toggled)
        self.k_clear.clicked.connect(lambda: (self.view.set_walk_path([]), self._save_timer.start()))
        self.k_speed.currentIndexChanged.connect(self._walk_speed_changed)
        self.k_pov.toggled.connect(self._pov_toggled)
        self.view.walk_changed.connect(self._walk_changed)
        i = min(range(self.k_speed.count()), key=lambda k: abs(self.k_speed.itemData(k) - self.view.walk_speed))
        self.k_speed.setCurrentIndex(i)
        self._walk_changed()
        return box

    def _walk_draw_toggled(self, on: bool) -> None:
        if on and not self.view.walk_drawing:
            self.view.start_drawing_walk()
            self.view.setFocus()
        elif not on and self.view.walk_drawing:
            self.view.finish_drawing_walk()

    def _walk_play_toggled(self, on: bool) -> None:
        if on != self.view.walking:
            self.view.set_walking(on)

    def _pov_toggled(self, on: bool) -> None:
        v = self.view
        if on and not v.walking and len(v.walk_path) >= 2:
            v.set_walking(True)                     # going into the walker's eyes starts the walk
        v.set_pov(on)
        v.setFocus()

    def _walk_speed_changed(self) -> None:
        self.view.walk_speed = float(self.k_speed.currentData())
        self._save_timer.start()

    def _walk_changed(self) -> None:
        v = self.view
        for btn, state in ((self.k_draw, v.walk_drawing), (self.k_walk, v.walking), (self.k_pov, v.pov)):
            if btn.isChecked() != state:
                btn.blockSignals(True)
                btn.setChecked(state)
                btn.blockSignals(False)
        self.k_walk.setEnabled(len(v.walk_path) >= 2 and not v.walk_drawing)
        self.k_clear.setEnabled(bool(v.walk_path))
        self.k_pov.setEnabled(len(v.walk_path) >= 2 and not v.walk_drawing)
        self.k_status.setText(v.walk_status())
        if hasattr(self, "k_pass_lbl"):
            if len(v.walk_path) >= 2 and not v.walk_drawing:
                x, y = wa.walk_position(v.walk_path, v.walk_dist)
                rd = v.phone_reading((x, y, self.site.slice_z))
                lk = wl.link(self.site, rd.signal, rd.serving, rd.interference, len(rd.sharing)) if rd.serving else None
                if rd.serving is None:
                    self.k_pass_lbl.setText("✗ No Wi-Fi signal at this spot")
                    self.k_pass_lbl.setStyleSheet("color: #e5484d; font-weight: 700;")
                elif rd.signal >= -55.0 and rd.sinr >= 25.0 and (lk is None or lk.snr_db >= 25.0):
                    self.k_pass_lbl.setText(f"✓ PASS here · {fmt_dbm(rd.signal)} · {rd.sinr:.0f} dB SNR")
                    self.k_pass_lbl.setStyleSheet("color: #23a046; font-weight: 700;")
                else:
                    self.k_pass_lbl.setText(f"⚠ Weak spot · {fmt_dbm(rd.signal)} · {rd.sinr:.0f} dB SNR")
                    self.k_pass_lbl.setStyleSheet("color: #d97706; font-weight: 700;")
                self.k_pass_lbl.setVisible(True)
            else:
                self.k_pass_lbl.setVisible(False)
        if not v.walking:
            self._save_timer.start()

    def _room_box(self) -> QWidget:
        """Always-visible top header: room switcher, live green coverage meter, and one-click auto-align."""
        box = QWidget()
        v = QVBoxLayout(box)
        v.setContentsMargins(12, 10, 12, 10)
        v.setSpacing(8)
        top_row = QHBoxLayout()
        top_row.setSpacing(6)
        self.r_title = QLabel()
        self.r_title.setWordWrap(True)
        f_title = T.type("label")
        f_title.setPointSizeF(f_title.pointSizeF() + 1.5)
        f_title.setWeight(QFont.Weight.Bold)
        self.r_title.setFont(f_title)
        self.r_library = QPushButton("Change room…")
        self.r_library.setToolTip("Open a ready floor plan (Israeli homes & workplaces) or a saved room file")
        self.r_save = QPushButton("Save…")
        self.r_save.setToolTip("Save this floor plan and AP layout to a file")
        top_row.addWidget(self.r_title, 1)
        top_row.addWidget(self.r_library)
        top_row.addWidget(self.r_save)
        self.r_title_he = QLabel()
        self.r_title_he.setWordWrap(True)
        self.r_title_he.setAlignment(Qt.AlignRight)
        self.r_title_he.setLayoutDirection(Qt.RightToLeft)
        self.r_source = QLabel()
        self.r_source.setWordWrap(True)
        self.r_source.setOpenExternalLinks(True)
        self.r_source.setTextInteractionFlags(Qt.TextBrowserInteraction)
        self.r_source.setObjectName("muted")

        # Live floor health summary card
        tk = T.tokens()
        card = QFrame()
        card.setStyleSheet(
            f"QFrame {{ background: {tk.N(2).name()}; border: 1px solid {tk.card_border.name()}; "
            "border-radius: 8px; }")
        cv = QVBoxLayout(card)
        cv.setContentsMargins(10, 8, 10, 8)
        cv.setSpacing(4)
        self.live_badge = QLabel("Floor coverage")
        self.live_badge.setStyleSheet("border: none; font-weight: 700;")
        self.live_bar = QProgressBar()
        self.live_bar.setRange(0, 100)
        self.live_bar.setTextVisible(False)
        self.live_bar.setFixedHeight(7)
        self.live_detail = QLabel()
        self.live_detail.setWordWrap(True)
        self.live_detail.setProperty("role", "caption")
        self.live_detail.setStyleSheet("border: none;")
        cv.addWidget(self.live_badge)
        cv.addWidget(self.live_bar)
        cv.addWidget(self.live_detail)

        # Hero one-click button + Undo right beside it
        hero_row = QHBoxLayout()
        hero_row.setSpacing(6)
        self.r_perfect = QPushButton("Make Whole Floor Green (−55 dBm)")
        self.r_perfect.setProperty("role", "primary")
        self.r_perfect.setStyleSheet(
            "QPushButton { background-color: #1f8f45; color: #ffffff; font-weight: 700; "
            "padding: 8px 12px; border-radius: 7px; border: none; }"
            "QPushButton:hover { background-color: #23a046; }"
            "QPushButton:pressed { background-color: #167335; }")
        self.r_perfect.setToolTip(
            "Automatically place and align APs so 100 % of the indoor floor is green:\n"
            "≥ −55 dBm signal and ≥ 25 dB SNR on the simulated phone, with zero channel clashes.")
        self.r_perfect.clicked.connect(lambda: self.perfect_green_floor())
        self.r_undo = QPushButton("Undo")
        self.r_undo.setEnabled(False)
        self.r_undo.setToolTip("Restore the previous access points")
        self.r_undo.clicked.connect(self.undo_plan)
        hero_row.addWidget(self.r_perfect, 1)
        hero_row.addWidget(self.r_undo)

        self.r_perfect_status = QLabel()
        self.r_perfect_status.setWordWrap(True)
        self.r_perfect_status.setProperty("role", "caption")
        self.r_perfect_status.setVisible(False)
        self.problems_lbl = QLabel()
        self.problems_lbl.setWordWrap(True)
        self.problems_lbl.setStyleSheet(f"color: {tk.text('warn').name()}")
        self.problems_lbl.setVisible(False)

        v.addLayout(top_row)
        v.addWidget(self.r_title_he)
        v.addWidget(self.r_source)
        v.addWidget(card)
        v.addLayout(hero_row)
        v.addWidget(self.r_perfect_status)
        v.addWidget(self.problems_lbl)
        self.r_library.clicked.connect(self.open_library)
        self.r_save.clicked.connect(self.save_as)
        return box

    def _quick_view_box(self) -> QGroupBox:
        """One-click map switcher and 3D toggles right on the Install tab."""
        box = QGroupBox("3D Map View")
        v = QVBoxLayout(box)
        v.setSpacing(6)
        row = QHBoxLayout()
        row.setSpacing(4)
        self._quick_map_btns: dict[str, QPushButton] = {}
        tk = T.tokens()
        btn_qss = (f"QPushButton:checked {{ background: {tk.accent_fill.name()}; color: #ffffff; "
                   f"border: 1px solid {tk.accent_fill.name()}; font-weight: 600; }}")
        for key, label, tip in (("signal", "Signal", "Show Wi-Fi signal strength (dBm)"),
                                ("sinr", "Quality", "Show signal quality against interference (SNR)"),
                                ("sharing", "Clashes", "Show where APs share the same channel")):
            b = QPushButton(label)
            b.setCheckable(True)
            b.setStyleSheet(btn_qss)
            b.setToolTip(tip)
            b.clicked.connect(lambda _c, k=key: (self.view.set_map(kind=k), self._save_timer.start()))
            row.addWidget(b, 1)
            self._quick_map_btns[key] = b
        self.q_fit = QPushButton("Reset view")
        self.q_fit.setToolTip("Centre and fit the 3D room in the window")
        self.q_fit.clicked.connect(self.view.fit)
        row.addWidget(self.q_fit)
        v.addLayout(row)
        toggles = QHBoxLayout()
        toggles.setSpacing(10)
        toggles.addWidget(self.v_heat)
        toggles.addWidget(self.v_drift)
        toggles.addWidget(self.v_packets)
        toggles.addStretch(1)
        v.addLayout(toggles)
        return box

    def _update_live_health(self) -> None:
        """Update the always-visible floor coverage card in plain technician language."""
        if not hasattr(self, "live_badge"):
            return
        s = self.site
        own_aps = [a for a in s.aps if a.enabled and not a.neighbour]
        if not own_aps:
            self.live_badge.setText("No Wi-Fi access points active")
            self.live_badge.setStyleSheet("border: none; font-weight: 700; color: #e5484d;")
            self.live_bar.setValue(0)
            self.live_detail.setText("Click 'Make Whole Floor Green' below or add an AP.")
            return
        plane = self.view.plane
        g = self.view.engine.grid
        mask = wf.indoor_mask(s, g)
        mask = np.ones(plane.shape, bool) if (mask is None or mask.shape != plane.shape) else mask.copy()
        for o in s.obstacles:
            if o.z0 <= s.slice_z <= o.z0 + o.h:
                mask[np.ix_((g.yd > o.y) & (g.yd < o.y + o.d), (g.xd > o.x) & (g.xd < o.x + o.w))] = False
        vals = plane[mask] if mask.any() else plane.ravel()
        pct_55 = 100.0 * float((vals >= -55.0).mean()) if vals.size else 0.0
        worst = float(vals.min()) if vals.size else ws.NO_SIGNAL
        conflicts = [c for c in wi.channel_conflicts(s, self.view._walls) if not c.b.neighbour]
        pct_i = int(round(pct_55))
        self.live_bar.setValue(pct_i)
        if pct_55 >= 99.0 and not conflicts:
            col, label = "#23a046", f"✓ {pct_55:.0f} % Green (≥ −55 dBm) · Ready"
        elif pct_55 >= 80.0:
            col, label = "#d97706", f"{pct_55:.0f} % Green (≥ −55 dBm)"
        else:
            col, label = "#e5484d", f"{pct_55:.0f} % Green · Needs better coverage"
        self.live_badge.setText(label)
        self.live_badge.setStyleSheet(f"border: none; font-weight: 700; color: {col};")
        self.live_bar.setStyleSheet(
            f"QProgressBar {{ background: {T.tokens().N(4).name()}; border: none; border-radius: 3px; }}"
            f"QProgressBar::chunk {{ background: {col}; border-radius: 3px; }}")
        clash_txt = "No channel clash" if not conflicts else f"{len(conflicts)} channel clash{'es' if len(conflicts) != 1 else ''}"
        self.live_detail.setText(f"{len(own_aps)} AP{'s' if len(own_aps) != 1 else ''} · "
                                 f"Worst spot {fmt_dbm(worst)} · {clash_txt}")

    def _show_room_meta(self) -> None:
        m = self.site.meta
        title = str(m.get("title") or "") or "Your own room"
        self.r_title.setText(title)
        he = str(m.get("title_he") or "")
        self.r_title_he.setText(he)
        self.r_title_he.setVisible(bool(he))
        src = m.get("source") if isinstance(m.get("source"), dict) else {}
        url = str(src.get("url") or "")
        city = str(m.get("city") or "")
        text = ""
        if url.startswith(("http://", "https://")):
            from .room_library import _esc
            text = f'Drawn from <a href="{_esc(url)}">the published plan</a>' + (f" · {_esc(city)}" if city else "")
        elif city:
            text = city
        self.r_source.setText(text)
        self.r_source.setToolTip("\n".join(str(v) for v in (src.get("title"), m.get("era"), src.get("license"))
                                           if v))
        self.r_source.setVisible(bool(text))

    def load_site(self, new: ws.Site) -> None:
        """Replace the room by ``new`` (a library room or a file) and save it as this window's site."""
        from .room_library import load_into
        load_into(self.site, new)
        self.site.normalize()
        self.view.selected = self.view.selected_wall = -1
        self._plan_undo = None                      # an Undo would bring another room's access points
        self.p_undo.setEnabled(False)
        self.r_undo.setEnabled(False)
        self.p_result.setText("")
        self.r_perfect_status.setText("")
        self.r_perfect_status.setVisible(False)
        self.p_z.setValue(max(0.5, self.site.height - 0.3))
        self.reload()
        self.view.fit()
        self._save_timer.start()

    def open_library(self) -> None:
        from .room_library import RoomLibraryDialog
        dlg = RoomLibraryDialog(parent=self)
        if dlg.exec() and dlg.chosen() is not None:
            self.load_site(dlg.chosen().site)

    def save_as(self) -> None:
        from .room_library import edited_copy_meta, slug, user_folder, write_room
        folder = user_folder()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            folder = Path.home()
        name = slug(self.site.title or "room") + ".json"
        fn, _ = QFileDialog.getSaveFileName(self, "Save the room", str(folder / name),
                                            "LabDesk room (*.json)")
        if not fn:
            return
        site = ws.Site.from_dict(self.site.to_dict())
        if site.meta.get("source") and not str(site.meta.get("title", "")).endswith("(edited)"):
            site.meta = edited_copy_meta(site.meta)
        try:
            write_room(fn, site)
        except OSError as e:
            self.problems_lbl.setText(f"Could not save: {e}")
            self.problems_lbl.setVisible(True)

    def _view_box(self) -> QGroupBox:
        box = QGroupBox("Display & RF settings")
        f = QFormLayout(box)
        self.v_heat = QCheckBox("Floor colours")
        self.v_heat.setChecked(self.view.show_heat)
        self.v_heat.setToolTip("Show or hide the Wi-Fi colour map on the floor")
        self.v_ramp = _combo([(k, t) for k, (t, _s) in RAMPS.items()])
        _set_combo(self.v_ramp, self.view.ramp)
        self.v_glow = QSlider(Qt.Horizontal)
        self.v_glow.setRange(0, 100)
        self.v_glow.setValue(int(round(self.view.glow * 100)))
        self.v_glow.setToolTip("How strongly the signal shows in the air (0 = floor only).")
        self.v_air = _combo(list(AIR_MODES.items()))
        _set_combo(self.v_air, self.view.air)
        self.v_air.setToolTip("Waves: expanding rings from each AP. Fog: glowing haze showing signal strength.")
        self.v_drift = QCheckBox("Waves")
        self.v_drift.setChecked(self.view.drift)
        self.v_drift.setToolTip("Animate expanding Wi-Fi waves in the 3D room")
        self.v_packets = QCheckBox("Packets")
        self.v_packets.setChecked(self.view.packets)
        self.v_packets.setToolTip("Show animated data packets flowing between the AP and the phone")
        self.v_slice = _spin(0, ws.MAX_HEIGHT, 0.1, " m", 2)
        self.v_slice.setToolTip("Height of the phone / device being measured (1.0 m = hand or desk height)")
        self.v_clutter = _combo([(k, t) for k, (t, _n) in ws.CLUTTER.items()])
        self.v_physics = _combo(list(ws.PHYSICS_MODES.items()))
        self.v_physics.setToolTip(
            "Full RF: realistic oblique wall attenuation, diffraction around doors & corners, 3D antenna pattern.\n"
            "Simple: legacy straight-line model.")
        f.addRow("Colour theme", self.v_ramp)
        f.addRow("Air effect", self.v_air)
        f.addRow("Air glow", self.v_glow)
        f.addRow("Phone height", self.v_slice)
        f.addRow("Room clutter", self.v_clutter)
        f.addRow("RF engine", self.v_physics)
        self.v_heat.toggled.connect(lambda on: self._look_edited(heat=on))
        self.v_ramp.currentIndexChanged.connect(lambda _i: self._look_edited(ramp=self.v_ramp.currentData()))
        self.v_glow.valueChanged.connect(lambda val: self._look_edited(glow=val / 100.0))
        self.v_drift.toggled.connect(lambda on: self._look_edited(drift=on))
        self.v_packets.toggled.connect(self._packets_toggled)
        self.v_air.currentIndexChanged.connect(lambda _i: self._look_edited(air=self.v_air.currentData()))
        self.v_slice.valueChanged.connect(self._view_edited_panel)
        self.v_clutter.currentIndexChanged.connect(self._view_edited_panel)
        self.v_physics.currentIndexChanged.connect(self._view_edited_panel)
        return box

    def _channels_box(self) -> QGroupBox:
        box = QGroupBox("Channels & interference")
        v = QVBoxLayout(box)
        v.setSpacing(8)
        row = QHBoxLayout()
        self.c_auto = QPushButton("Fix channels automatically")
        self.c_auto.setProperty("role", "primary")
        self.c_auto.setToolTip("Automatically pick non-overlapping channels for all your APs")
        self.c_auto.clicked.connect(self.auto_channels)
        self.c_neigh = QPushButton("+ Neighbour Wi-Fi")
        self.c_neigh.setToolTip("Add a neighbouring apartment or shop router to see how it interferes with yours")
        self.c_neigh.clicked.connect(self._add_neighbour)
        row.addWidget(self.c_auto)
        row.addWidget(self.c_neigh)
        row.addStretch(1)
        v.addLayout(row)
        self.c_plan = QLabel()
        self.c_plan.setWordWrap(True)
        self.c_plan.setTextInteractionFlags(Qt.TextSelectableByMouse)
        v.addWidget(self.c_plan)
        f = QFormLayout()
        f.setContentsMargins(0, 0, 0, 0)
        self.c_band = _combo(BAND_CHOICES)
        self.c_band.setToolTip("Filter the map and phone walk to one Wi-Fi band, or show the best of all bands.")
        self.c_metric = _combo(list(wm.METRICS.items()))
        self.c_metric.setToolTip("Choose what the floor colours show: Signal strength, Quality (SINR), Channel sharing, "
                                 "or noise on one channel.")
        self.c_chan = _combo([])
        self.c_chan.setToolTip("Channel shown when Map is set to Interference on one channel")
        f.addRow("Wi-Fi band", self.c_band)
        f.addRow("Floor map", self.c_metric)
        f.addRow("Channel", self.c_chan)
        v.addLayout(f)
        from .spectrum import SpectrumView
        self.spectrum = SpectrumView()
        self.spectrum.channel_clicked.connect(self._spectrum_clicked)
        v.addWidget(self.spectrum)
        self.c_probe = QLabel()
        self.c_probe.setWordWrap(True)
        self.c_probe.setProperty("role", "caption")
        v.addWidget(self.c_probe)
        self.c_band.currentIndexChanged.connect(self._map_edited)
        self.c_metric.currentIndexChanged.connect(self._map_edited)
        self.c_chan.currentIndexChanged.connect(self._map_edited)
        return box

    def _sync_map_controls(self) -> None:
        vw = self.view
        self._loading = True
        try:
            _set_combo(self.c_band, vw.band)
            _set_combo(self.c_metric, vw.map_kind)
            self.c_chan.clear()
            for key, title in wm.channel_choices(self.site, vw.band):
                self.c_chan.addItem(title, key)
            if vw.map_channel:
                i = next((k for k in range(self.c_chan.count()) if self.c_chan.itemData(k) == vw.map_channel), 0)
                self.c_chan.setCurrentIndex(i)
            self.c_chan.setEnabled(vw.map_kind == "channel")
            for k, btn in getattr(self, "_quick_map_btns", {}).items():
                btn.setChecked(vw.map_kind == k)
        finally:
            self._loading = False

    def _map_edited(self) -> None:
        if self._loading:
            return
        ch = self.c_chan.currentData() if self.sender() is self.c_chan else None
        self.view.set_map(band=self.c_band.currentData(), kind=self.c_metric.currentData(),
                          channel=tuple(ch) if ch else None)
        self._save_timer.start()

    def _map_changed(self) -> None:
        self._sync_map_controls()
        self.update_spectrum()

    def _spectrum_clicked(self, band: str, ch: int) -> None:
        self.view.set_map(kind="channel", channel=(band, ch))
        self._save_timer.start()

    def update_spectrum(self) -> None:
        """The analyser: every radio as heard at the phone, the pointer, or the selected access point."""
        vw, s = self.view, self.site
        pt = vw.probe()
        skip = None
        if pt is not None:
            where = "On the phone's walk" if vw.walking or vw.walk_dist > 0.0 else "At the pointer"
            where += f" ({pt[0]:.1f}, {pt[1]:.1f} m)"
        elif 0 <= self.ap_list.currentRow() < len(s.aps):
            ap = s.aps[self.ap_list.currentRow()]
            pt, skip = (ap.x, ap.y, ap.z), self.ap_list.currentRow()
            where = f"At {ap.name}: what it hears from the others (point at the floor to listen there)"
        else:
            pt = (s.width / 2, s.depth / 2, s.slice_z)
            where = "In the middle of the floor (point at the floor to listen there)"
        bands = [vw.band] if vw.band else [b for b in ws.BANDS if s.emitters(b, own=True, neighbours=True)] or ["5"]
        walls = s.walls()
        lines = {}
        for b in bands:
            ems = [e for e in s.emitters(b, own=True, neighbours=True) if e.index != skip]
            rd = wi.reading(s, pt, b, walls, ems)
            lines[b] = [(e, v, e is rd.serving) for e, v in rd.heard]
        sel = vw.map_channel if vw.map_kind == "channel" else None
        self.spectrum.set_data(bands, lines, where, sel)
        self.c_probe.setText(where)

    def channel_plan_text(self) -> str:
        s = self.site
        out = []
        for b in ws.BANDS:
            ems = s.emitters(b)
            if ems:
                out.append(f"{ws.BAND_TITLES[b]}: " + ", ".join(f"{e.name} {e.channel}" + (f"/{e.width}" if e.width > 20
                                                                                        else "") for e in ems))
        conflicts = wi.channel_conflicts(s)
        out += [c.text() + "." for c in conflicts]
        if not conflicts and out:
            out.append("No access point waits for another one.")
        return "\n".join(out)

    def auto_channels(self) -> list:
        changes = wi.auto_channels(self.site)
        self._fill_lists()
        self._refresh(save=True)
        done = ", ".join(f"{n} {ws.BAND_TITLES[b]} {a} → {c}" for n, b, a, c in changes)
        self.c_plan.setText(("Auto channels: " + done if changes else "Auto channels: the plan was already the best "
                             "one found.") + "\n" + self.channel_plan_text())
        return changes

    def _add_neighbour(self) -> None:
        used = {a.name for a in self.site.aps}
        n = 1
        while f"Neighbour {n}" in used:
            n += 1
        ap = self.site.add_ap(f"Neighbour {n}", neighbour=True, tx_dbm=20.0)
        ap.set_radio("2.4", True, tx_dbm=20.0)
        self._fill_lists()
        self.ap_list.setCurrentRow(len(self.site.aps) - 1)
        self._refresh(save=True)

    def _space_box(self) -> QGroupBox:
        box = QGroupBox("Room size")
        f = QFormLayout(box)
        self.sp_w = _spin(ws.MIN_SIDE, ws.MAX_SIDE, 0.5, " m")
        self.sp_d = _spin(ws.MIN_SIDE, ws.MAX_SIDE, 0.5, " m")
        self.sp_h = _spin(ws.MIN_HEIGHT, ws.MAX_HEIGHT, 0.1, " m")
        f.addRow("Width (left–right)", self.sp_w)
        f.addRow("Depth (front–back)", self.sp_d)
        f.addRow("Ceiling height", self.sp_h)
        self.rooms_lbl = QLabel()
        self.rooms_lbl.setWordWrap(True)
        f.addRow("Rooms", self.rooms_lbl)
        for s in (self.sp_w, self.sp_d, self.sp_h):
            s.valueChanged.connect(self._space_edited)
        return box

    def _list_box(self, title: str, add_text: str, on_select, on_add, on_del) -> tuple:
        box = QGroupBox(title)
        v = QVBoxLayout(box)
        lst = QListWidget()
        lst.setMinimumHeight(76)
        lst.setMaximumHeight(190)
        lst.currentRowChanged.connect(on_select)
        v.addWidget(lst)
        row = QHBoxLayout()
        add = QPushButton(add_text)
        add.clicked.connect(on_add)
        rem = QPushButton("Remove")
        rem.clicked.connect(on_del)
        row.addWidget(add)
        row.addWidget(rem)
        row.addStretch(1)
        v.addLayout(row)
        form = QWidget()
        f = QFormLayout(form)
        f.setContentsMargins(0, 0, 0, 0)
        v.addWidget(form)
        return box, lst, rem, form, f

    def _walls_box(self) -> QGroupBox:
        box, self.wall_list, self.wall_del, self.wall_form, f = self._list_box(
            "Dividing walls", "Add wall", self._wall_selected, self._add_wall, self._del_wall)
        self.w_axis = _combo([("x", "Splits the width (left / right)"), ("y", "Splits the depth (front / back)")])
        self.w_at = _spin(1, 99, 1, " %", 0)
        self.w_slider = QSlider(Qt.Horizontal)
        self.w_slider.setRange(1, 99)
        self.w_at_m = QLabel()
        at_row = QHBoxLayout()
        at_row.addWidget(self.w_slider, 1)
        at_row.addWidget(self.w_at)
        self.w_from = _spin(0, 100, 5, " %", 0)
        self.w_to = _spin(0, 100, 5, " %", 0)
        run_row = QHBoxLayout()
        run_row.addWidget(self.w_from)
        run_row.addWidget(QLabel("to"))
        run_row.addWidget(self.w_to)
        run_row.addStretch(1)
        self.w_mat = _combo([(k, f"{m.title} · {m.title_he}") for k, m in ws.MATERIALS.items()])
        self.w_loss = _spin(0, ws.MAX_WALL_DB, 1, " dB", 1)
        self.w_loss.setToolTip("What this wall takes away at 5 GHz. It starts at a typical value for the\n"
                               "material; set it to what you measured or know for this wall.")
        self.w_loss_hint = QLabel()
        self.w_loss_hint.setWordWrap(True)
        self.w_door = _combo([("none", "No door"), ("open", "Door, open"), ("closed", "Door, closed")])
        self.w_door_at = _spin(0, 100, 5, " %", 0)
        self.w_door_w = _spin(0.5, 6.0, 0.1, " m")
        self.w_outer = QCheckBox("Outer wall (the building's shell)")
        self.w_outer.setToolTip("An outer wall may stand on the edge of the box and carries the facade's windows.\n"
                                "On the edge it is drawn but changes nothing inside (the field is computed\n"
                                "inside the box only).")
        # every door and window of the wall
        self.op_list = QListWidget()
        self.op_list.setMinimumHeight(60)
        self.op_list.setMaximumHeight(130)
        self.op_add_door = QPushButton("Add door")
        self.op_add_win = QPushButton("Add window")
        self.op_del = QPushButton("Remove")
        op_row = QHBoxLayout()
        for b_ in (self.op_add_door, self.op_add_win, self.op_del):
            op_row.addWidget(b_)
        op_row.addStretch(1)
        self.op_form = QWidget()
        of = QFormLayout(self.op_form)
        of.setContentsMargins(0, 0, 0, 0)
        self.op_fill = _combo([(k, f"{m.title} · {m.title_he}") for k, m in ws.FILLS.items()])
        self.op_open = QCheckBox("Open")
        self.op_open.setToolTip("The door leaf or window sash stands open: no loss from the fill (a trisim still counts)")
        self.op_shutter = _combo([(k, m.title) for k, m in ws.SHUTTERS.items()])
        self.op_at = _spin(0, 100, 1, " %", 0)
        self.op_w = _spin(0.2, 50.0, 0.1, " m")
        self.op_sill = _spin(0.0, ws.MAX_HEIGHT, 0.1, " m")
        self.op_h = _spin(0.2, ws.MAX_HEIGHT, 0.1, " m")
        self.op_loss = QLabel()
        self.op_loss.setObjectName("muted")
        of.addRow("Fill", self.op_fill)
        of.addRow("", self.op_open)
        of.addRow("Trisim", self.op_shutter)
        of.addRow("Position", self.op_at)
        of.addRow("Width", self.op_w)
        of.addRow("Sill", self.op_sill)
        of.addRow("Height", self.op_h)
        of.addRow("", self.op_loss)
        f.addRow("Direction", self.w_axis)
        f.addRow("Position", at_row)
        f.addRow("", self.w_at_m)
        f.addRow("Material", self.w_mat)
        f.addRow("Door", self.w_door)
        adv_w = QWidget()
        af = QFormLayout(adv_w)
        af.setContentsMargins(0, 0, 0, 0)
        af.addRow("Span along wall", run_row)
        af.addRow("Custom loss (5 GHz)", self.w_loss)
        af.addRow("", self.w_loss_hint)
        af.addRow("", self.w_outer)
        af.addRow("Door position", self.w_door_at)
        af.addRow("Door width", self.w_door_w)
        af.addRow(QLabel("All doors & windows in this wall"))
        af.addRow(self.op_list)
        af.addRow(op_row)
        af.addRow(self.op_form)
        f.addRow(_collapsible("More wall, door and window options", adv_w, expanded=False))
        self.op_list.currentRowChanged.connect(self._op_selected)
        self.op_add_door.clicked.connect(lambda: self._add_op("door"))
        self.op_add_win.clicked.connect(lambda: self._add_op("window"))
        self.op_del.clicked.connect(self._del_op)
        for w in (self.op_at, self.op_w, self.op_sill, self.op_h):
            w.valueChanged.connect(self._op_edited)
        for c in (self.op_fill, self.op_shutter):
            c.currentIndexChanged.connect(self._op_edited)
        self.op_open.toggled.connect(self._op_edited)
        self.w_outer.toggled.connect(self._wall_edited)
        self.w_slider.valueChanged.connect(lambda val: self.w_at.setValue(val))
        self.w_at.valueChanged.connect(lambda val: self.w_slider.setValue(int(val)))
        for w in (self.w_at, self.w_from, self.w_to, self.w_door_at, self.w_door_w, self.w_loss):
            w.valueChanged.connect(self._wall_edited)
        for c in (self.w_axis, self.w_door):
            c.currentIndexChanged.connect(self._wall_edited)
        self.w_mat.currentIndexChanged.connect(self._wall_material_changed)
        return box

    def _obstacles_box(self) -> QGroupBox:
        box, self.obs_list, self.obs_del, self.obs_form, f = self._list_box(
            "Furniture, machines and racking", "Add item", self._obs_selected, self._add_obs, self._del_obs)
        self.o_kind = _combo([(k, f"{m.title} · {m.title_he}") for k, m in ws.OBSTACLE_KINDS.items()])
        self.o_x = _spin(0, ws.MAX_SIDE, 0.25, " m", 2)
        self.o_y = _spin(0, ws.MAX_SIDE, 0.25, " m", 2)
        self.o_w = _spin(0.2, ws.MAX_SIDE, 0.25, " m", 2)
        self.o_d = _spin(0.2, ws.MAX_SIDE, 0.25, " m", 2)
        self.o_h = _spin(0.2, ws.MAX_HEIGHT, 0.1, " m", 2)
        self.o_loss = _spin(0, 400, 0.5, " dB/m", 1)
        self.o_loss.setToolTip("What each metre of path through it takes away at 5 GHz (one obstacle never\n"
                               f"takes more than {ws.OBSTACLE_MAX_LOSS:g} dB: the signal also bends round it).")
        f.addRow("Item", self.o_kind)
        f.addRow("Left", self.o_x)
        f.addRow("Front", self.o_y)
        f.addRow("Width", self.o_w)
        f.addRow("Depth", self.o_d)
        f.addRow("Height", self.o_h)
        self.o_z0 = _spin(0.0, ws.MAX_HEIGHT, 0.1, " m", 2)
        self.o_z0.setToolTip("How high its bottom is above the floor (upper cabinets, a TV on the wall)")
        self.o_hint = QLabel()
        self.o_hint.setObjectName("muted")
        self.o_hint.setWordWrap(True)
        adv_o = QWidget()
        ao = QFormLayout(adv_o)
        ao.setContentsMargins(0, 0, 0, 0)
        ao.addRow("Raised off floor", self.o_z0)
        ao.addRow("Signal loss (5 GHz)", self.o_loss)
        ao.addRow("", self.o_hint)
        f.addRow(_collapsible("Height off floor and signal loss", adv_o, expanded=False))
        for w in (self.o_x, self.o_y, self.o_w, self.o_d, self.o_h, self.o_loss, self.o_z0):
            w.valueChanged.connect(self._obs_edited)
        self.o_kind.currentIndexChanged.connect(self._obs_kind_changed)
        return box

    def _aps_box(self) -> QGroupBox:
        box, self.ap_list, self.ap_del, self.ap_form, f = self._list_box(
            "Access points (drag in 3D to move)", "+ Add AP", self._ap_selected, self._add_ap, self._del_ap)
        # Hardware model picker + live product image preview
        hw_row = QHBoxLayout()
        hw_row.setSpacing(8)
        self.a_preview = QLabel()
        self.a_preview.setFixedSize(56, 56)
        self.a_preview.setAlignment(Qt.AlignCenter)
        tk = T.tokens()
        self.a_preview.setStyleSheet(
            f"QLabel {{ background: {tk.N(2).name()}; border: 1px solid {tk.card_border.name()}; border-radius: 8px; }}")
        hw_right = QVBoxLayout()
        hw_right.setContentsMargins(0, 0, 0, 0)
        hw_right.setSpacing(4)
        self.a_model = _combo([(k, m.title) for k, m in ws.AP_MODELS.items()])
        self.a_model.setToolTip("Pick an enterprise AP model (e.g. Ruckus H350, Cisco Meraki MR46) to show its real "
                                "image in 3D and apply its antenna mount type.")
        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(4)
        self.a_photo = QPushButton("Photo…")
        self.a_photo.setToolTip("Load your own PNG/JPG product photo for this AP")
        self.a_photo_clear = QPushButton("Reset")
        self.a_photo_clear.setToolTip("Clear custom photo and use the model's built-in image")
        self.a_apply_all = QPushButton("All APs")
        self.a_apply_all.setToolTip("Apply this AP model (and custom photo) to every one of your APs on this floor")
        btn_row.addWidget(self.a_photo)
        btn_row.addWidget(self.a_photo_clear)
        btn_row.addWidget(self.a_apply_all)
        btn_row.addStretch(1)
        hw_right.addWidget(self.a_model)
        hw_right.addLayout(btn_row)
        hw_row.addWidget(self.a_preview)
        hw_row.addLayout(hw_right, 1)
        self.a_model_note = QLabel()
        self.a_model_note.setWordWrap(True)
        self.a_model_note.setProperty("role", "caption")
        f.addRow(hw_row)
        f.addRow(self.a_model_note)

        self.a_x = _spin(0, ws.MAX_SIDE, 0.25, " m", 2)
        self.a_y = _spin(0, ws.MAX_SIDE, 0.25, " m", 2)
        self.a_z = _spin(0, ws.MAX_HEIGHT, 0.1, " m", 2)
        self.a_mount = _combo(list(ws.ANTENNA_MOUNTS.items()))
        self.a_mount.setToolTip("How the AP is mounted: Ceiling AP aims downward, Desk / Dipole radiates sideways.")
        self.a_on = QCheckBox("Wi-Fi enabled")
        self.a_neigh = QCheckBox("Neighbour's Wi-Fi (interferes only)")
        self.a_neigh.setToolTip("Mark as a neighbouring router so your phone will not connect to it.")
        f.addRow("Left (m)", self.a_x)
        f.addRow("Front (m)", self.a_y)
        f.addRow("Mount height", self.a_z)
        f.addRow("Mount type", self.a_mount)
        f.addRow("", self.a_on)
        adv_ap = QWidget()
        av = QVBoxLayout(adv_ap)
        av.setContentsMargins(0, 0, 0, 0)
        av.setSpacing(6)
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(6)
        for col, head in enumerate(("Band", "Channel", "Width", "Power")):
            lb = QLabel(head)
            lb.setProperty("role", "caption")
            grid.addWidget(lb, 0, col)
        self.radio_rows: dict[str, tuple] = {}
        for row, b in enumerate(ws.BANDS, 1):
            chk = QCheckBox(ws.BAND_TITLES[b])
            ch, wd = QComboBox(), QComboBox()
            for c in (ch, wd):
                c.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
                c.setMinimumContentsLength(4)
            pw = _spin(0, 36, 1, " dBm", 0)
            pw.setToolTip(ws.LEGAL_NOTE[b])
            ch.setToolTip("Auto picks non-overlapping channels automatically.")
            wd.setToolTip("Wider channels are faster but fewer non-overlapping channels fit.")
            for c_, w_ in enumerate((chk, ch, wd, pw)):
                grid.addWidget(w_, row, c_)
            chk.toggled.connect(lambda _on, b=b: self._radio_edited(b))
            ch.currentIndexChanged.connect(lambda _i, b=b: self._radio_edited(b, channel_changed=True))
            wd.currentIndexChanged.connect(lambda _i, b=b: self._radio_edited(b))
            pw.valueChanged.connect(lambda _v, b=b: self._radio_edited(b))
            self.radio_rows[b] = (chk, ch, wd, pw)
        av.addLayout(grid)
        av.addWidget(self.a_neigh)
        f.addRow(_collapsible("Channel, power and bands (Advanced)", adv_ap, expanded=False))
        self.a_model.currentIndexChanged.connect(self._ap_model_changed)
        self.a_photo.clicked.connect(self._pick_ap_photo)
        self.a_photo_clear.clicked.connect(self._clear_ap_photo)
        self.a_apply_all.clicked.connect(self._apply_model_to_all)
        for w in (self.a_x, self.a_y, self.a_z):
            w.valueChanged.connect(self._ap_edited)
        self.a_mount.currentIndexChanged.connect(self._ap_edited)
        self.a_on.toggled.connect(self._ap_edited)
        self.a_neigh.toggled.connect(self._ap_edited)
        return box

    def _fill_radio_row(self, a: ws.AccessPoint, idx: int, b: str) -> None:
        """One row of the radio table from the access point (call with _loading set)."""
        chk, ch, wd, pw = self.radio_rows[b]
        r = next((r for r in a.radios(every=True) if r.band == b), None)
        on = r is not None and (r.enabled or r.band == a.band)
        em = next((e for e in self.view.ap_emitters(idx) if e.band == b), None)
        chk.setChecked(on)
        auto_ch = em.channel if em is not None else wc.default_channel(b, wc.DEFAULT_WIDTH[b], 0)
        ch.clear()
        ch.addItem(f"Auto ({auto_ch})", 0)
        for c in wc.CHANNELS[b]:
            ch.addItem(f"{c} DFS" if wc.is_dfs(b, c) else str(c), c)
        _set_combo(ch, r.channel if r is not None and wc.is_channel(b, r.channel) else 0)
        real = em.channel if em is not None else auto_ch
        wd.clear()
        auto_w = em.width if em is not None else wc.fit_width(b, real, wc.DEFAULT_WIDTH[b])
        wd.addItem(f"Auto ({auto_w})", 0)
        for w in wc.widths(b, real):
            wd.addItem(f"{w} MHz", w)
        _set_combo(wd, r.width if r is not None and r.width in wc.widths(b, real) else 0)
        pw.setValue(r.tx_dbm if r is not None else min(a.tx_dbm, ws.LEGAL_EIRP_DBM[b]))
        for w_ in (ch, wd, pw):
            w_.setEnabled(on)

    def _radio_edited(self, b: str, channel_changed: bool = False) -> None:
        row = self.ap_list.currentRow()
        if self._loading or not 0 <= row < len(self.site.aps):
            return
        a = self.site.aps[row]
        chk, ch, wd, pw = self.radio_rows[b]
        width = wd.currentData() or 0
        if channel_changed and ch.currentData():
            width = wc.fit_width(b, ch.currentData(), width) if width else 0
        if not a.set_radio(b, chk.isChecked(), tx_dbm=pw.value(), channel=ch.currentData() or 0, width=width):
            self._loading = True
            chk.setChecked(True)                       # the last radio stays on: switch the access point off instead
            self._loading = False
            return
        self._refresh(save=True)
        self._loading = True
        try:
            for band in ws.BANDS:
                self._fill_radio_row(a, row, band)
        finally:
            self._loading = False

    # ---------------------------------------------------------------- site -> panel
    def reload(self) -> None:
        """Fill the whole panel from the site (after loading, or after the lab's access points changed)."""
        s = self.site
        self._loading = True
        try:
            self.sp_w.setValue(s.width)
            self.sp_d.setValue(s.depth)
            self.sp_h.setValue(s.height)
            self.v_slice.setMaximum(s.height)
            self.v_slice.setValue(s.slice_z)
            _set_combo(self.v_clutter, s.clutter)
            _set_combo(self.v_physics, s.physics)
        finally:
            self._loading = False
        self._fill_lists()
        self._show_room_meta()
        self._refresh()

    @staticmethod
    def wall_text(n: int, p: ws.Partition) -> str:
        what = "width" if p.axis == "x" else "depth"
        doors = [o for o in p.openings if o.kind == "door"]
        wins = len(p.openings) - len(doors)
        if len(doors) == 1 and not wins:
            extra = " · door open" if doors[0].open else " · door closed"
        else:
            bits = ([f"{len(doors)} door" + ("s" if len(doors) > 1 else "")] if doors else []) + \
                   ([f"{wins} window" + ("s" if wins > 1 else "")] if wins else [])
            extra = (" · " + ", ".join(bits)) if bits else ""
        name = f"{p.name} · " if p.name else ""
        outer = "outer, " if p.role == "outer" else ""
        return (f"Wall {n} · {name}{outer}{what} at {p.at_pct:.0f} % · {ws.MATERIALS[p.material].title} "
                f"{p.losses()[1]:g} dB{extra}")

    @staticmethod
    def obs_text(o: ws.Obstacle) -> str:
        return f"{o.name} · {ws.OBSTACLE_KINDS[o.kind].title} · {o.w:g} x {o.d:g} x {o.h:g} m"

    @staticmethod
    def ap_text(a: ws.AccessPoint) -> str:
        radios = " + ".join(f"{ws.BAND_TITLES[r.band]}" + (f" ch {r.channel}" if r.channel else "")
                            for r in a.radios())
        return (f"{a.name} · {'neighbours · ' if a.neighbour else ''}{radios} · {a.tx_dbm:g} dBm"
                + ("" if a.enabled else " · off") + (" · from the lab" if a.from_lab else ""))

    def _fill_lists(self) -> None:
        self._loading = True
        try:
            for lst, texts in ((self.wall_list, [self.wall_text(n, p) for n, p in
                                                 enumerate(self.site.partitions, 1)]),
                               (self.obs_list, [self.obs_text(o) for o in self.site.obstacles]),
                               (self.ap_list, [self.ap_text(a) for a in self.site.aps])):
                row = lst.currentRow()
                lst.clear()
                lst.addItems(texts)
                lst.setCurrentRow(min(max(row, 0), lst.count() - 1))
        finally:
            self._loading = False
        self._wall_selected(self.wall_list.currentRow())
        self._obs_selected(self.obs_list.currentRow())
        self._ap_selected(self.ap_list.currentRow())

    def _refresh(self, save: bool = False) -> None:
        """After any change: recompute the view, the list texts and the rooms."""
        self.site.normalize()
        self.view.site_changed()
        for lst, texts in ((self.wall_list, [self.wall_text(n, p) for n, p in enumerate(self.site.partitions, 1)]),
                           (self.obs_list, [self.obs_text(o) for o in self.site.obstacles]),
                           (self.ap_list, [self.ap_text(a) for a in self.site.aps])):
            for i, text in enumerate(texts):
                it = lst.item(i)
                if it is not None:
                    it.setText(text)
        rooms = self.view.rooms
        if len(rooms) == 1:
            self.rooms_lbl.setText(f"One open space · {rooms[0].area_m2:.1f} m²")
        else:
            names = {r.rects: lb for r, lb in self.site.named_rooms()} if self.site.labels else {}
            self.rooms_lbl.setText("\n".join(
                (f"{names[r.rects].name} · {r.area_m2:.1f} m²" if names.get(r.rects) is not None
                 else f"Room {n} · {r.pct:.0f} % · {r.area_m2:.1f} m²") for n, r in enumerate(rooms, 1)))
        problems = self.site.problems()
        self.problems_lbl.setText("\n".join(problems))
        self.problems_lbl.setVisible(bool(problems))
        self.c_plan.setText(self.channel_plan_text())
        self._sync_map_controls()
        self._update_live_health()
        self.update_spectrum()
        if save:
            self._save_timer.start()

    def flush(self) -> None:
        self._save_timer.stop()
        if self._save is not None:
            self._save(self.site.to_dict(), self.ui_state())

    def closeEvent(self, ev):
        self.flush()
        self.view.close()
        super().closeEvent(ev)

    # ---------------------------------------------------------------- panel -> site
    def _look_edited(self, **kw) -> None:
        self.view.set_look(**kw)
        self._save_timer.start()

    def _space_edited(self) -> None:
        if self._loading:
            return
        s = self.site
        s.width, s.depth, s.height = self.sp_w.value(), self.sp_d.value(), self.sp_h.value()
        s.normalize()
        self._loading = True
        self.v_slice.setMaximum(s.height)
        self.v_slice.setValue(s.slice_z)
        self._loading = False
        self._ap_selected(self.ap_list.currentRow())
        self._obs_selected(self.obs_list.currentRow())
        self._wall_selected(self.wall_list.currentRow())
        self._refresh(save=True)
        self.view.fit()

    def _view_edited_panel(self) -> None:
        if self._loading:
            return
        self.site.slice_z = self.v_slice.value()
        self.site.clutter = self.v_clutter.currentData()
        self.site.physics = self.v_physics.currentData()
        self._refresh(save=True)

    # .......................................................... walls
    def _wall_selected(self, row: int) -> None:
        ok = 0 <= row < len(self.site.partitions)
        self.wall_form.setEnabled(ok)
        self.wall_del.setEnabled(ok)
        self.view.select_wall(row if ok else -1)
        if not ok:
            self.w_at_m.setText("")
            self.w_loss_hint.setText("")
            return
        p = self.site.partitions[row]
        self._loading = True
        try:
            _set_combo(self.w_axis, p.axis)
            self.w_at.setValue(p.at_pct)
            self.w_slider.setValue(int(round(p.at_pct)))
            self.w_from.setValue(p.start_pct)
            self.w_to.setValue(p.end_pct)
            _set_combo(self.w_mat, p.material)
            self.w_loss.setValue(p.losses()[1])
            _set_combo(self.w_door, "none" if p.door is None else "open" if p.door.open else "closed")
            self.w_door_at.setValue(p.door.at_pct if p.door else 50)
            self.w_door_w.setValue(p.door.width_m if p.door else 0.9)
            self.w_door_at.setEnabled(p.door is not None)
            self.w_door_w.setEnabled(p.door is not None)
            self.w_outer.setChecked(p.role == "outer")
            edge = p.role == "outer"
            self.w_at.setRange(0 if edge else 1, 100 if edge else 99)
            self.w_slider.setRange(0 if edge else 1, 100 if edge else 99)
            self.w_at.setValue(p.at_pct)
        finally:
            self._loading = False
        self._wall_hint(p)
        self._fill_ops()

    # .......................................................... doors and windows of the selected wall
    @staticmethod
    def op_text(o: ws.Opening) -> str:
        size = f"{o.width_m:g} x {o.height_m:g} m" + (f", sill {o.sill_m:g} m" if o.sill_m else "")
        return f"{o.title()} · at {o.at_pct:.0f} % · {size} · {o.losses()[1]:g} dB"

    def _cur_wall(self) -> ws.Partition | None:
        row = self.wall_list.currentRow()
        return self.site.partitions[row] if 0 <= row < len(self.site.partitions) else None

    def _fill_ops(self) -> None:
        p = self._cur_wall()
        self._loading = True
        try:
            row = self.op_list.currentRow()
            self.op_list.clear()
            if p is not None:
                self.op_list.addItems([self.op_text(o) for o in p.openings])
                self.op_list.setCurrentRow(min(max(row, 0), self.op_list.count() - 1))
        finally:
            self._loading = False
        self._op_selected(self.op_list.currentRow())

    def _op_selected(self, row: int) -> None:
        p = self._cur_wall()
        ok = p is not None and 0 <= row < len(p.openings)
        self.op_form.setEnabled(ok)
        self.op_del.setEnabled(ok)
        if not ok or self._loading:
            return
        o = p.openings[row]
        self._loading = True
        try:
            _set_combo(self.op_fill, o.fill)
            self.op_open.setChecked(o.open)
            _set_combo(self.op_shutter, o.shutter)
            self.op_at.setValue(o.at_pct)
            self.op_w.setValue(o.width_m)
            self.op_sill.setValue(o.sill_m)
            self.op_h.setValue(o.height_m)
        finally:
            self._loading = False
        self._op_hint(o)

    def _op_hint(self, o: ws.Opening) -> None:
        l24, l5, l6 = o.losses()
        self.op_loss.setText(f"Takes away {l24:g} / {l5:g} / {l6:g} dB at 2.4 / 5 / 6 GHz")

    def _op_edited(self) -> None:
        p = self._cur_wall()
        row = self.op_list.currentRow()
        if self._loading or p is None or not 0 <= row < len(p.openings):
            return
        o = p.openings[row]
        o.fill, o.open, o.shutter = self.op_fill.currentData(), self.op_open.isChecked(), self.op_shutter.currentData()
        o.at_pct, o.width_m = self.op_at.value(), self.op_w.value()
        o.sill_m, o.height_m = self.op_sill.value(), self.op_h.value()
        o.loss_db = None
        it = self.op_list.item(row)
        if it is not None:
            it.setText(self.op_text(o))
        self._op_hint(o)
        self._wall_selected_quiet(p)
        self._refresh(save=True)

    def _wall_selected_quiet(self, p: ws.Partition) -> None:
        """The quick door controls follow an edit made in the openings list."""
        self._loading = True
        try:
            _set_combo(self.w_door, "none" if p.door is None else "open" if p.door.open else "closed")
            self.w_door_at.setValue(p.door.at_pct if p.door else 50)
            self.w_door_w.setValue(p.door.width_m if p.door else 0.9)
            self.w_door_at.setEnabled(p.door is not None)
            self.w_door_w.setEnabled(p.door is not None)
        finally:
            self._loading = False

    def _add_op(self, kind: str) -> None:
        p = self._cur_wall()
        if p is None:
            return
        used = [o.at_pct for o in p.openings]
        at = next((a for a in (50.0, 25.0, 75.0, 12.0, 88.0, 37.0, 63.0) if all(abs(a - u) > 8 for u in used)), 50.0)
        p.openings.append(ws.window(at) if kind == "window" else ws.door(at))
        self._fill_ops()
        self.op_list.setCurrentRow(len(p.openings) - 1)
        self._wall_selected_quiet(p)
        self._refresh(save=True)

    def _del_op(self) -> None:
        p = self._cur_wall()
        row = self.op_list.currentRow()
        if p is not None and 0 <= row < len(p.openings):
            del p.openings[row]
            self._fill_ops()
            self._wall_selected_quiet(p)
            self._refresh(save=True)

    def _wall_hint(self, p: ws.Partition) -> None:
        side, where = (self.site.width, "from the left") if p.axis == "x" else (self.site.depth, "from the front")
        self.w_at_m.setText(f"{side * p.at_pct / 100:.2f} m {where}")
        l24 = p.losses()[0]
        own = "your value" if p.loss_db is not None else "typical for the material"
        self.w_loss_hint.setText(f"{l24:.3g} dB at 2.4 GHz · {own}")

    def _wall_material_changed(self) -> None:
        """A new material brings its own typical loss (an own value belonged to the old material)."""
        row = self.wall_list.currentRow()
        if self._loading or not 0 <= row < len(self.site.partitions):
            return
        p = self.site.partitions[row]
        p.material, p.loss_db = self.w_mat.currentData(), None
        self._loading = True
        self.w_loss.setValue(p.losses()[1])
        self._loading = False
        self._wall_edited()

    def _wall_edited(self) -> None:
        row = self.wall_list.currentRow()
        if self._loading or not 0 <= row < len(self.site.partitions):
            return
        p = self.site.partitions[row]
        p.axis = self.w_axis.currentData()
        p.at_pct = self.w_at.value()
        a, b = self.w_from.value(), self.w_to.value()
        p.start_pct, p.end_pct = min(a, b), max(a, b)
        typical = ws.MATERIALS[p.material].loss[1]
        p.loss_db = None if abs(self.w_loss.value() - typical) < 0.05 else self.w_loss.value()
        mode = self.w_door.currentData()
        if mode == "none":
            p.door = None
        else:
            height = p.door.height_m if p.door else 2.1
            p.door = ws.Door(self.w_door_at.value(), self.w_door_w.value(), height, mode == "open")
        self.w_door_at.setEnabled(p.door is not None)
        self.w_door_w.setEnabled(p.door is not None)
        p.role = "outer" if self.w_outer.isChecked() else "inner"
        self._wall_hint(p)
        self._fill_ops()
        self._refresh(save=True)

    def _add_wall(self) -> None:
        n = len(self.site.partitions)
        axis = "x" if n % 2 == 0 else "y"
        self.site.partitions.append(ws.Partition(axis, 50.0 if n < 2 else 25.0 + 50.0 * (n % 2), door=ws.Door()))
        self._fill_lists()
        self.wall_list.setCurrentRow(len(self.site.partitions) - 1)
        self._refresh(save=True)

    def _del_wall(self) -> None:
        row = self.wall_list.currentRow()
        if 0 <= row < len(self.site.partitions):
            del self.site.partitions[row]
            self._fill_lists()
            self._refresh(save=True)

    # .......................................................... machines and racking
    def _obs_selected(self, row: int) -> None:
        ok = 0 <= row < len(self.site.obstacles)
        self.obs_form.setEnabled(ok)
        self.obs_del.setEnabled(ok)
        if not ok:
            return
        o = self.site.obstacles[row]
        s = self.site
        self._loading = True
        try:
            _set_combo(self.o_kind, o.kind)
            self.o_w.setMaximum(s.width)
            self.o_d.setMaximum(s.depth)
            self.o_h.setMaximum(s.height)
            self.o_x.setMaximum(s.width)
            self.o_y.setMaximum(s.depth)
            for spin, val in ((self.o_x, o.x), (self.o_y, o.y), (self.o_w, o.w), (self.o_d, o.d), (self.o_h, o.h),
                              (self.o_loss, o.losses()[0][1]), (self.o_z0, o.z0)):
                spin.setValue(val)
        finally:
            self._loading = False
        self._obs_hint(o)

    def _obs_hint(self, o: ws.Obstacle) -> None:
        k = ws.OBSTACLE_KINDS[o.kind]
        if not k.radio:
            self.o_hint.setText("Drawn only: too soft to change the signal.")
        else:
            self.o_hint.setText(f"Takes away at most {k.cap[0]:g} / {k.cap[1]:g} / {k.cap[2]:g} dB at "
                                f"2.4 / 5 / 6 GHz ({k.confidence}); the signal also bends round it.")

    def _obs_kind_changed(self) -> None:
        row = self.obs_list.currentRow()
        if self._loading or not 0 <= row < len(self.site.obstacles):
            return
        o = self.site.obstacles[row]
        o.kind, o.loss_db_m = self.o_kind.currentData(), None
        w, d, h, z0 = ws.OBSTACLE_KINDS[o.kind].size                 # a new kind comes at its typical size
        o.w, o.d, o.h, o.z0 = min(w, self.site.width), min(d, self.site.depth), min(h, self.site.height), z0
        self._loading = True
        for spin, val in ((self.o_loss, o.losses()[0][1]), (self.o_w, o.w), (self.o_d, o.d), (self.o_h, o.h),
                          (self.o_z0, o.z0)):
            spin.setValue(val)
        self._loading = False
        self._obs_edited()

    def _obs_edited(self) -> None:
        row = self.obs_list.currentRow()
        if self._loading or not 0 <= row < len(self.site.obstacles):
            return
        o = self.site.obstacles[row]
        o.x, o.y, o.w, o.d, o.h = (self.o_x.value(), self.o_y.value(), self.o_w.value(), self.o_d.value(),
                                   self.o_h.value())
        o.z0 = self.o_z0.value()
        self._obs_hint(o)
        typical = ws.OBSTACLE_KINDS[o.kind].per_m[1]
        o.loss_db_m = None if abs(self.o_loss.value() - typical) < 0.05 else self.o_loss.value()
        self._refresh(save=True)
        self._loading = True                           # the room keeps the box inside: show where it ended up
        self.o_x.setValue(o.x)
        self.o_y.setValue(o.y)
        self._loading = False

    def _add_obs(self) -> None:
        s = self.site
        used = {o.name for o in s.obstacles}
        n = 1
        while f"Obstacle {n}" in used:
            n += 1
        s.obstacles.append(ws.Obstacle(f"Obstacle {n}", "racking_full", s.width * 0.4, s.depth * 0.3,
                                       min(1.2, s.width), min(4.0, s.depth), min(2.5, s.height)))
        self._fill_lists()
        self.obs_list.setCurrentRow(len(s.obstacles) - 1)
        self._refresh(save=True)

    def _del_obs(self) -> None:
        row = self.obs_list.currentRow()
        if 0 <= row < len(self.site.obstacles):
            del self.site.obstacles[row]
            self._fill_lists()
            self._refresh(save=True)

    # .......................................................... access points
    def _update_ap_preview(self, a: ws.AccessPoint | None) -> None:
        if a is None:
            self.a_preview.clear()
            self.a_preview.setText("AP")
            self.a_model_note.setText("")
            self.a_photo_clear.setEnabled(False)
            return
        pm = ap_pixmap(a)
        if pm is not None:
            self.a_preview.setPixmap(pm.scaled(48, 48, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        else:
            self.a_preview.clear()
            self.a_preview.setText("AP")
        m = ws.AP_MODELS.get(a.model, ws.AP_MODELS["generic"])
        note = m.note
        if a.image:
            note = f"Custom photo: {Path(a.image).name}"
        self.a_model_note.setText(note)
        self.a_photo_clear.setEnabled(bool(a.image))

    def _ap_model_changed(self) -> None:
        row = self.ap_list.currentRow()
        if self._loading or not 0 <= row < len(self.site.aps):
            return
        a = self.site.aps[row]
        key = str(self.a_model.currentData() or "generic")
        a.model = key
        m = ws.AP_MODELS.get(key, ws.AP_MODELS["generic"])
        a.mount = m.mount
        if m.default_z is not None:
            a.z = ws.clamp(m.default_z, 0.3, self.site.height - 0.1)
        self._loading = True
        try:
            _set_combo(self.a_mount, a.mount)
            self.a_z.setValue(a.z)
            if hasattr(self, "p_model"):
                _set_combo(self.p_model, key)
        finally:
            self._loading = False
        self._update_ap_preview(a)
        self._refresh(save=True)

    def _pick_ap_photo(self) -> None:
        row = self.ap_list.currentRow()
        if not 0 <= row < len(self.site.aps):
            return
        fn, _ = QFileDialog.getOpenFileName(
            self, "Choose AP photo", str(Path.home()),
            "Images (*.png *.jpg *.jpeg *.webp *.svg);;All files (*)")
        if not fn:
            return
        a = self.site.aps[row]
        a.image = fn
        _AP_PIXMAPS.pop(fn, None)
        self._update_ap_preview(a)
        self._refresh(save=True)

    def _clear_ap_photo(self) -> None:
        row = self.ap_list.currentRow()
        if not 0 <= row < len(self.site.aps):
            return
        a = self.site.aps[row]
        a.image = ""
        self._update_ap_preview(a)
        self._refresh(save=True)

    def _apply_model_to_all(self) -> None:
        row = self.ap_list.currentRow()
        if not 0 <= row < len(self.site.aps):
            return
        src = self.site.aps[row]
        m = ws.AP_MODELS.get(src.model, ws.AP_MODELS["generic"])
        for a in self.site.aps:
            if a.neighbour:
                continue
            a.model = src.model
            a.image = src.image
            a.mount = m.mount
        if hasattr(self, "p_model"):
            _set_combo(self.p_model, src.model)
        self._refresh(save=True)

    def _ap_selected(self, row: int) -> None:
        ok = 0 <= row < len(self.site.aps)
        self.ap_form.setEnabled(ok)
        self.ap_del.setEnabled(ok)
        self.view.select_ap(row if ok else -1)
        if hasattr(self, "spectrum"):
            self._spec_timer.start()
        if not ok:
            self._update_ap_preview(None)
            return
        a = self.site.aps[row]
        self._loading = True
        try:
            _set_combo(self.a_model, a.model)
            self.a_x.setMaximum(self.site.width)
            self.a_y.setMaximum(self.site.depth)
            self.a_z.setMaximum(self.site.height)
            self.a_x.setValue(a.x)
            self.a_y.setValue(a.y)
            self.a_z.setValue(a.z)
            _set_combo(self.a_mount, a.mount)
            self.a_on.setChecked(a.enabled)
            self.a_neigh.setChecked(a.neighbour)
            for band in ws.BANDS:
                self._fill_radio_row(a, row, band)
        finally:
            self._loading = False
        self._update_ap_preview(a)

    def _ap_picked(self, idx: int) -> None:
        self.ap_list.setCurrentRow(idx)

    def _ap_edited(self) -> None:
        row = self.ap_list.currentRow()
        if self._loading or not 0 <= row < len(self.site.aps):
            return
        a = self.site.aps[row]
        a.x, a.y, a.z = self.a_x.value(), self.a_y.value(), self.a_z.value()
        a.mount = self.a_mount.currentData()
        a.enabled, a.neighbour = self.a_on.isChecked(), self.a_neigh.isChecked()
        self._refresh(save=True)

    def _view_edited(self) -> None:
        """An access point was dragged in the 3D view."""
        row = self.ap_list.currentRow()
        if 0 <= row < len(self.site.aps):
            a = self.site.aps[row]
            self._loading = True
            self.a_x.setValue(a.x)
            self.a_y.setValue(a.y)
            self._loading = False
        self._update_live_health()
        self._save_timer.start()

    # ---------------------------------------------------------------- the access point planner
    def _plan_box(self) -> QGroupBox:
        box = QGroupBox("Auto-plan options")
        v = QVBoxLayout(box)
        v.setSpacing(6)
        self.p_result = QLabel()
        self.p_result.setWordWrap(True)
        self.p_result.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.p_result.setVisible(False)
        v.addWidget(self.p_result)
        adv = QWidget()
        av = QVBoxLayout(adv)
        av.setContentsMargins(0, 0, 0, 0)
        av.setSpacing(6)
        self.p_perfect = QPushButton("Make Whole Floor Green (−55 dBm · ≥25 dB SNR)")
        self.p_perfect.setStyleSheet(
            "QPushButton { background-color: #1f8f45; color: #ffffff; font-weight: 600; "
            "padding: 6px 10px; border-radius: 6px; border: none; }"
            "QPushButton:hover { background-color: #23a046; }"
            "QPushButton:pressed { background-color: #167335; }")
        self.p_perfect.clicked.connect(lambda: self.perfect_green_floor())
        av.addWidget(self.p_perfect)
        f = QFormLayout()
        f.setContentsMargins(0, 0, 0, 0)
        self.p_model = _combo([(k, m.title) for k, m in ws.AP_MODELS.items()])
        self.p_model.setToolTip("Hardware model used for newly planned access points")
        self.p_target = _combo([(t, f"{name} (−{abs(t):.0f} dBm)") for t, name in wp.TARGETS])
        _set_combo(self.p_target, -60.0)
        self.p_goal = _spin(80, 100, 1, " %", 0)
        self.p_goal.setValue(98)
        self.p_goal.setToolTip("Share of the indoor floor that must reach the target signal.")
        self.p_snr = _spin(0, 40, 1, " dB", 0)
        self.p_snr.setValue(0)
        self.p_snr.setSpecialValueText("Off (signal only)")
        self.p_snr.setToolTip("Minimum phone SNR/SINR across the floor (25 dB = strong high-speed Wi-Fi).")
        self.p_band = _combo([(b, ws.BAND_TITLES[b]) for b in ("5", "6", "2.4")])
        self.p_dual = QCheckBox("Also enable 2.4 GHz (for older devices)")
        self.p_dual.setChecked(True)
        self.p_tx = _spin(5, 27, 1, " dBm", 0)
        self.p_tx.setValue(20)
        self.p_tx.setToolTip("AP transmit power (20 dBm keeps phones' upload balanced).")
        self.p_z = _spin(0.5, ws.MAX_HEIGHT, 0.1, " m", 2)
        self.p_z.setValue(max(0.5, self.site.height - 0.3))
        self.p_keep = QCheckBox("Keep existing APs and add more")
        f.addRow("AP model", self.p_model)
        f.addRow("Target signal", self.p_target)
        f.addRow("Floor coverage", self.p_goal)
        f.addRow("Min SNR", self.p_snr)
        f.addRow("Band", self.p_band)
        f.addRow("Power", self.p_tx)
        f.addRow("Mount height", self.p_z)
        f.addRow("", self.p_dual)
        f.addRow("", self.p_keep)
        av.addLayout(f)
        row = QHBoxLayout()
        self.p_run = QPushButton("Run custom plan")
        self.p_run.clicked.connect(lambda: self.plan_aps())
        self.p_undo = QPushButton("Undo plan")
        self.p_undo.setEnabled(False)
        self.p_undo.clicked.connect(self.undo_plan)
        row.addWidget(self.p_run)
        row.addWidget(self.p_undo)
        row.addStretch(1)
        av.addLayout(row)
        v.addWidget(_collapsible("Custom plan settings", adv, expanded=False))
        self._plan_undo: list | None = None
        return box

    def plan_options(self) -> wp.PlanOptions:
        return wp.PlanOptions(target_dbm=float(self.p_target.currentData()), goal_pct=float(self.p_goal.value()),
                              band=str(self.p_band.currentData()), dual_band=self.p_dual.isChecked(),
                              tx_dbm=float(self.p_tx.value()), height=float(self.p_z.value()),
                              keep=self.p_keep.isChecked(), min_sinr_db=float(self.p_snr.value()),
                              model=str(self.p_model.currentData() or "generic"))

    def _apply_plan(self, runner, title: str, show_progress: bool = True) -> wp.Plan | None:
        dlg = None
        if show_progress:
            dlg = QProgressDialog(f"{title}…", "Stop", 0, 100, self)
            dlg.setWindowTitle(title)
            dlg.setWindowModality(Qt.WindowModal)
            dlg.setMinimumDuration(300)

        def progress(f: float, what: str) -> bool:
            if dlg is None:
                return True
            dlg.setLabelText(what[:1].upper() + what[1:] + "…")
            dlg.setValue(min(99, int(f * 100)))
            QApplication.processEvents()
            return not dlg.wasCanceled()

        before = [ws.AccessPoint.from_dict(a.to_dict()) for a in self.site.aps]
        try:
            result = runner(progress)
        except InterruptedError:
            self.p_result.setText("Stopped: nothing was changed.")
            return None
        except ValueError as e:
            self.p_result.setText(f"Cannot plan: {e}.")
            return None
        finally:
            if dlg is not None:
                dlg.close()
        self._plan_undo = before
        self.site.aps = result.aps
        self.p_undo.setEnabled(True)
        self.r_undo.setEnabled(True)
        self.p_result.setText(result.summary())
        self.p_result.setVisible(True)
        ok_mark = "✓" if result.covered_pct >= 99.5 and result.uplink_ok_pct >= 99.5 else "•"
        self.r_perfect_status.setText(
            f"{ok_mark} {result.count} AP{'s' if result.count != 1 else ''} ({result.width} MHz) · "
            f"{result.covered_pct:.1f} % ≥ −{abs(result.target_dbm):.0f} dBm · "
            f"worst −{abs(result.min_rssi_dbm):.1f} dBm / {result.min_uplink_snr_db:.1f} dB SNR")
        self.r_perfect_status.setVisible(True)
        self._fill_lists()
        self._refresh(save=True)
        return result

    def plan_aps(self, show_progress: bool = True) -> wp.Plan | None:
        """Run the planner and put its access points on the site (the old ones can come back with Undo)."""
        opts = self.plan_options()
        return self._apply_plan(lambda cb: wp.plan(self.site, opts, cb), "Plan access points", show_progress)

    def perfect_green_floor(self, show_progress: bool = True) -> wp.Plan | None:
        """One-click Perfect Green Floor: align APs for >= -55 dBm RSSI and >= 25 dB bidirectional SNR everywhere."""
        _set_combo(self.p_target, wp.PERFECT_TARGET_DBM)
        self.p_goal.setValue(100)
        self.p_snr.setValue(wp.PERFECT_MIN_SINR_DB)
        self.p_tx.setValue(20)
        band = str(self.p_band.currentData())
        dual = self.p_dual.isChecked()
        height = float(self.p_z.value())
        keep = self.p_keep.isChecked()
        model = str(self.p_model.currentData() or "generic")
        return self._apply_plan(
            lambda cb: wp.plan_perfect_green(self.site, band=band, dual_band=dual, height=height, keep=keep,
                                             progress=cb, model=model),
            "Perfect green floor (−55 dBm · ≥25 dB SNR)", show_progress)

    def undo_plan(self) -> None:
        if self._plan_undo is None:
            return
        self.site.aps = self._plan_undo
        self._plan_undo = None
        self.p_undo.setEnabled(False)
        self.r_undo.setEnabled(False)
        self.p_result.setText("Your access points are back as they were.")
        self.p_result.setVisible(True)
        self.r_perfect_status.setText("")
        self.r_perfect_status.setVisible(False)
        self._fill_lists()
        self._refresh(save=True)

    def _add_ap(self) -> None:
        ap = self.site.add_ap()
        ap.set_radio("2.4", True, tx_dbm=20.0)         # a dual-band access point, as sold today
        self._fill_lists()
        self.ap_list.setCurrentRow(len(self.site.aps) - 1)
        self._refresh(save=True)

    def _del_ap(self) -> None:
        row = self.ap_list.currentRow()
        if 0 <= row < len(self.site.aps):
            hook = getattr(self, "lab_ap_delete", None)   # LabDesk hook: site_link - may ask to delete the lab node
            if hook is not None and not hook(self.site.aps[row]):
                return
            del self.site.aps[row]
            self._fill_lists()
            self._refresh(save=True)

    def sync_lab_aps(self, labels) -> None:
        # LabDesk hook: site_link - ``labels`` are site_link.LabAp (CML node id + label) or plain labels
        from ..site_link import sync as _lab_sync
        if _lab_sync(self.site, labels):
            self._fill_lists()
            self._refresh(save=True)


def open_site_window(state, lab_id: str | None = None, title: str = "", ap_labels=(), parent=None,
                     gl: bool | None = None) -> SiteWindow:
    """Open the site of a lab (kept in LabDesk's state file next to the lab's other local data), or the
    stand-alone site when no lab is open.  A site that was never saved starts from the demo room."""
    store = state.lab(lab_id) if lab_id else state.data
    raw = store.get("site")
    site = ws.Site.from_dict(raw) if isinstance(raw, dict) else ws.demo_site()
    if lab_id and not isinstance(raw, dict):
        site.aps = []                          # a lab's site shows the lab's own access points

    def save(d: dict, ui: dict) -> None:
        st = state.lab(lab_id) if lab_id else state.data
        st["site"], st["site_ui"] = d, ui
        state.save()

    win = SiteWindow(site, save, title, parent, gl=gl, ui=store.get("site_ui"))
    if lab_id:
        win.sync_lab_aps(ap_labels)
    return win
