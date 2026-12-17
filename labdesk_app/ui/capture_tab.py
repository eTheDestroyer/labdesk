"""Per-protocol packet capture: on the selected cable (Inspector ▸ cable ▸ 'Capture packets') or on every
CML link of a router.

Pick ARP / BGP / EIGRP / NHRP / DMVPN (each says whether the router(s) use it), press Start: LabDesk asks CML
to capture with that protocol's filter, polls the decoded packet list every 1.5 s and shows the protocol's
packets (labdesk_app/capture.py).  'Open in Wireshark' downloads the .pcap (merged when several links).
Every CML call runs on the window's TaskRunner; nothing here touches a router's console.
"""
from __future__ import annotations

import html
import time
from dataclasses import dataclass, field

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QButtonGroup, QComboBox, QFileDialog, QHBoxLayout, QLabel, QPushButton,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from .. import capture as C
from ..settings import app_settings
from . import icons
from . import theme as T
from .widgets import FlowLayout

POLL_MS = 1500
# NHRP is DMVPN's control plane: same hue; ARP / EIGRP have no protocol hue of their own
CAP_HUES = {"NHRP": "DMVPN", "DMVPN": "DMVPN", "BGP": "BGP"}


def proto_hue(p) -> str:
    k = CAP_HUES.get(p.title)
    return T.PROTO_HUES[k] if k else T.NEUTRAL


USE_WORDS = {"yes": ("in use", "up"), "no": ("not configured", "neutral"), "unknown": ("not known yet", "neutral")}


@dataclass
class Target:
    """What a capture runs on: one router (all its CML links) or one cable."""
    key: str                                    # node key or link key (sessions are kept per target)
    name: str                                   # 'R1' | 'R1 Gi0/1 ↔ R3 Gi0/0'
    cable: bool
    links: list = field(default_factory=list)   # [capture.CapLink]
    ends: list = field(default_factory=list)    # [(router label, NodeTelemetry | None)] whose use is shown
    live: bool = False                          # router booted / cable started
    own: set = field(default_factory=set)       # router addresses (router target: trims transit traffic)

    @property
    def where(self) -> str:
        return "this cable" if self.cable else "this router's links"


def router_target(nv, data) -> Target:
    return Target(nv.key, nv.label, False, C.router_links(data, nv.key), [(nv.label, nv.tele)],
                  str(nv.state) in ("BOOTED", "running"), C.router_addresses(nv.tele))


def cable_target(lv, data) -> Target:
    nodes = {n.key: n for n in getattr(data, "nodes", None) or []}
    ends = [(nodes[k].label, getattr(nodes[k], "tele", None)) for k in (lv.a, lv.b) if k in nodes]
    links = C.cable_links(data, lv.key)
    name = f"{links[0].local_if} ↔ {links[0].peer}" if links else " ↔ ".join(lbl for lbl, _ in ends)
    return Target(lv.key, name, True, links, ends, str(lv.state) in ("STARTED", "up"))


class CaptureTab(QWidget):
    """``helpers`` = (table factory, muted label factory, rich label factory) from the inspector.
    ``compact``: the cable page's card (no outer margins, a fixed-height table inside the scrolling page)."""

    def __init__(self, win, helpers, compact: bool = False):
        super().__init__()
        self.win = win
        make_table, muted, rich = helpers
        self.settings = app_settings()
        self.target: Target | None = None
        self.data = None
        self.sessions: dict[str, C.CaptureSession] = {}     # target key -> last capture on that router / cable
        self._fetching = False
        self._final_fetch: set[str] = set()                   # node keys still owed one fetch after the end
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0 if compact else 10, 0, 0 if compact else 4)
        v.setSpacing(8)

        row_w = QWidget()
        row = FlowLayout(row_w, 0, 4, 4)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.buttons: dict[str, QPushButton] = {}
        for p in C.PROTOCOLS:
            b = QPushButton(p.title)
            b.setCheckable(True)
            b.setObjectName("capproto")
            b.setFont(T.type("small", weight=600))
            self.group.addButton(b)
            self.buttons[p.key] = b
            row.addWidget(b)
            b.toggled.connect(lambda on, k=p.key: on and self._proto_changed(k))
        v.addWidget(row_w)
        self.use_line = rich()
        self.what = muted()
        self.bpf = QLabel()
        self.bpf.setFont(T.mono(0.85))
        self.bpf.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.bpf.setObjectName("muted")
        self.bpf.setWordWrap(True)
        v.addWidget(self.use_line)
        v.addWidget(self.what)
        v.addWidget(self.bpf)

        ctl = QHBoxLayout()
        self.dur = QComboBox()
        for secs, text in C.DURATIONS:
            self.dur.addItem(text, secs)
        self.dur.setCurrentIndex(max(0, self.dur.findData(int(self.settings.value("capture/seconds", 60)))))
        self.dur.currentIndexChanged.connect(lambda *_: self.settings.setValue("capture/seconds",
                                                                              self.dur.currentData()))
        self.dur.setToolTip("How long CML captures (it stops by itself; Stop ends it early)")
        self.start_btn = QPushButton(icons.icon("media-playback-start"), "Start capture")
        self.start_btn.clicked.connect(self._start_stop)
        ctl.addWidget(self.dur)
        ctl.addWidget(self.start_btn)
        ctl.addStretch(1)
        v.addLayout(ctl)
        self.status = muted()
        v.addWidget(self.status)

        bottom_w = QWidget()
        bottom = FlowLayout(bottom_w, 0, 6, 6)          # wraps in the narrow cable card; above the list, always seen
        self.pkt_btn = QPushButton(icons.icon("document-properties"), "Show packet diagram")
        self.pkt_btn.setToolTip("The selected packet drawn as its headers (Ethernet | outer IP | GRE | inner IP | "
                                "TCP | data) - does it fit the tunnel? Nothing selected: the biggest packet the "
                                "DMVPN tunnel lets through")
        self.pkt_btn.clicked.connect(self.show_packet)
        bottom.addWidget(self.pkt_btn)
        self.ws_btn = QPushButton(icons.icon("document-open"), "Open in Wireshark")
        self.ws_btn.setToolTip("Download the capture (merged when it ran on several links) and open Wireshark "
                               "on it, with the display filter set to this protocol")
        self.ws_btn.clicked.connect(lambda: self._export(open_it=True))
        self.save_btn = QPushButton(icons.icon("document-save-as"), "Save .pcap…")
        self.save_btn.clicked.connect(lambda: self._export(open_it=False))
        bottom.addWidget(self.ws_btn)
        bottom.addWidget(self.save_btn)
        v.addWidget(bottom_w)
        self.pkt_hint = muted()
        self.pkt_hint.setText("Double-click a packet to see its diagram.")
        self.pkt_hint.setVisible(False)
        v.addWidget(self.pkt_hint)

        self.empty = muted()
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setMinimumHeight(64)
        v.addWidget(self.empty)
        self.table = make_table(["Time", "Proto", "Source", "Destination", "Info", "Link"])   # addresses before the wide Info
        self.table.setVisible(False)
        self.table.setToolTip("Double-click a packet to see its headers inside the DMVPN tunnel")
        self.table.cellDoubleClicked.connect(lambda *_: self.show_packet())
        self.table.itemSelectionChanged.connect(self._follow_selection)
        if compact:
            self.table.setMinimumHeight(260)
        v.addWidget(self.table, 0 if compact else 1)

        self.timer = QTimer(self)
        self.timer.setInterval(POLL_MS)
        self.timer.timeout.connect(self._poll)
        self._style_buttons()
        want = str(self.settings.value("capture/proto", "bgp"))
        self.buttons.get(want, self.buttons["bgp"]).setChecked(True)

    def _style_buttons(self) -> None:
        tk = T.tokens()
        self.setStyleSheet(
            "QPushButton#capproto { padding: 3px 9px; }"
            f"QPushButton#capproto:checked {{ background: {tk.accent_subtle.name()}; color: {tk.accent_text.name()};"
            f" border: 1px solid {tk.accent_ring.name()}; }}")

    # ------------------------------------------------------------------ state
    @property
    def proto(self) -> C.CaptureProto:
        for k, b in self.buttons.items():
            if b.isChecked():
                return C.BY_KEY[k]
        return C.BY_KEY["bgp"]

    def _client(self):
        return getattr(getattr(self.win, "ctl", None), "client", None)

    def _session(self) -> C.CaptureSession | None:
        return self.sessions.get(self.target.key) if self.target is not None else None

    def _is(self, key: str) -> bool:
        return self.target is not None and self.target.key == key

    def show_node(self, nv, data) -> None:
        """Called on every inspector refresh of a router: cheap (labels only)."""
        self.show_target(router_target(nv, data), data)

    def show_link(self, lv, data) -> None:
        """Called on every inspector refresh of a cable."""
        self.show_target(cable_target(lv, data), data)

    def choose(self, proto_key: str) -> None:
        """Select a protocol (no effect while another capture of this target runs)."""
        b = self.buttons.get(proto_key)
        if b is not None and b.isEnabled():
            b.setChecked(True)

    def start(self, proto_key: str) -> bool:
        """The cable's right-click 'Capture packets ▸ BGP': select the protocol and start, unless a capture
        is already running here (then it keeps running and is just shown)."""
        s = self._session()
        if s is not None and s.running():
            return False
        self.choose(proto_key)
        if not self.start_btn.isEnabled():
            return False
        self._start_stop()
        return True

    def show_target(self, target: Target, data) -> None:
        changed = self.target is None or target.key != self.target.key
        self.target, self.data = target, data
        self._describe()
        if changed:
            s = self._session()
            if s is not None:
                self._fill(s)
                if s.running():
                    self.timer.start()
            else:
                self._fill(None)
        self._buttons()

    def _proto_changed(self, key: str) -> None:
        self.settings.setValue("capture/proto", key)
        self._describe()
        self._buttons()

    def _describe(self) -> None:
        p = self.proto
        t = self.target
        ends = t.ends if t is not None else []
        for k, b in self.buttons.items():
            st, why = C.in_use_any(C.BY_KEY[k], ends)
            b.setToolTip(f"{C.BY_KEY[k].title}: {USE_WORDS[st][0]} - {why}")
            b.setProperty("inuse", st)
            b.setText(C.BY_KEY[k].title + (" ●" if st == "yes" else ""))
        st, why = C.in_use_any(p, ends)
        word, tone = USE_WORDS[st]
        col = T.status_fill(tone, T.tokens()).name() if tone == "up" else T.tokens().N(11).name()
        name = html.escape(t.name) if t is not None else "this router"
        self.use_line.setText(f"<b style='color:{proto_hue(p)}'>{p.title}</b> on {name}: "
                              f"<span style='color:{col}'>{word}</span> <span style='color:{T.tokens().N(11).name()}'>"
                              f"({html.escape(why)})</span>")
        self.what.setText(p.what)
        self.bpf.setText(f"filter: {p.bpf}")
        s = self._session()
        if s is None and t is not None:
            if t.cable:
                self.empty.setText(f"Press Start: CML captures {p.title} on this cable." if t.links else
                                   "CML cannot capture on a host-KVM link.")
            else:
                self.empty.setText((f"Press Start: CML captures {p.title} on "
                                    + ", ".join(c.label for c in t.links) + ".") if t.links else
                                   "This router has no CML link to capture on.")

    def _buttons(self) -> None:
        s = self._session()
        running = s is not None and s.running()
        self.start_btn.setText("Stop capture" if running else "Start capture")
        self.start_btn.setIcon(icons.icon("media-playback-stop" if running else "media-playback-start"))
        t = self.target
        live = t is not None and t.live
        self.start_btn.setEnabled(running or (live and bool(t.links) and self._client() is not None))
        self.start_btn.setToolTip("" if live else
                                  ("Start the cable first: CML captures on running links only" if t is not None and t.cable
                                   else "Start the router first: CML captures on running links only"))
        self.dur.setEnabled(not running)
        for b in self.buttons.values():
            b.setEnabled(not running or b.isChecked())
            b.setAttribute(Qt.WA_TransparentForMouseEvents, running)
        has_data = s is not None and bool(s.started)
        self.ws_btn.setEnabled(has_data)
        self.save_btn.setEnabled(has_data)

    # ------------------------------------------------------------------ actions
    def _start_stop(self) -> None:
        s = self._session()
        client = self._client()
        t = self.target
        if client is None or t is None or self.data is None:
            return
        if s is not None and s.running():
            key = t.key
            self._final_fetch.add(key)
            self.status.setText("Stopping…")
            self.win.runner.submit(s.stop, client, on_done=lambda *_: self._after_stop(key),
                                   on_error=lambda e: self._after_stop(key))
            return
        links = list(t.links)
        sess = C.CaptureSession(self.data.lab_id, t.key, self.proto, links, int(self.dur.currentData()),
                                own=set(t.own))
        self.sessions[t.key] = sess
        self.status.setText(f"Starting {sess.proto.title} capture on "
                            + ("this cable…" if t.cable else f"{len(links)} link{'s' if len(links) != 1 else ''}…"))
        self._fill(sess)
        key = t.key
        self.win.runner.submit(sess.start, client, on_done=lambda *_: self._started(key),
                               on_error=lambda e: self._failed(key, e))
        self._buttons()

    def _started(self, key: str) -> None:
        s = self.sessions.get(key)
        if s is None:
            return
        self._final_fetch.add(key)
        self.timer.start()
        if self._is(key):
            self._fill(s)
            self._buttons()

    def _failed(self, key: str, e) -> None:
        if self._is(key):
            self.status.setText(f"Capture failed: {e}")
            self._buttons()

    def _after_stop(self, key: str) -> None:
        self._poll(force=True)
        if self._is(key):
            self._buttons()

    def _poll(self, force: bool = False) -> None:
        if self._fetching:
            return
        now = time.time()
        due = [k for k, s in self.sessions.items() if s.started and (s.running(now) or k in self._final_fetch)]
        if not due:
            self.timer.stop()
            return
        client = self._client()
        if client is None:
            return
        for k in due:
            if not self.sessions[k].running(now):
                self._final_fetch.discard(k)              # the last read after the end (or Stop)
        batch = [self.sessions[k] for k in due]
        self._fetching = True
        self.win.runner.submit(lambda: [s.fetch(client) for s in batch], on_done=lambda *_: self._fetched(),
                               on_error=lambda e: self._fetched(e))

    def _fetched(self, err=None) -> None:
        self._fetching = False
        s = self._session()
        if s is not None:
            self._fill(s, err)
            self._buttons()

    def _export(self, open_it: bool) -> None:
        s = self._session()
        client = self._client()
        if s is None or client is None:
            return
        dest = None
        if not open_it:
            stamp = time.strftime("%Y%m%d-%H%M", time.localtime(s.t0 or time.time()))
            dest, _ = QFileDialog.getSaveFileName(self, "Save capture",
                                                  f"{C._safe(self.target.name)}-{s.proto.key}-{stamp}.pcap",
                                                  "Packet capture (*.pcap)")
            if not dest:
                return
        self.status.setText("Downloading the capture from CML…")

        def done(path):
            if open_it:
                err = C.open_in_wireshark(path, C.WIRESHARK_FILTER.get(s.proto.key, ""))
                self._notify(err or f"Opened in Wireshark: {path}", "warn" if err else "info")
            else:
                self._notify(f"Saved {path}", "info")
            self._fill(s)

        self.win.runner.submit(s.save_pcap, client, dest, on_done=done,
                               on_error=lambda e: self._notify(f"Could not get the capture: {e}", "warn"))

    def _selected_row(self) -> C.CaptureRow | None:
        s = self._session()
        i = self.table.currentRow()
        if s is None or not self.table.isVisible() or not self.table.selectedItems() or not 0 <= i < len(s.rows):
            return None
        return s.rows[i]

    def tunnel_settings(self):
        from .. import packet_anatomy as P
        ends = self.target.ends if self.target is not None else []
        return P.tunnel_settings([(label, getattr(nt, "config_text", None)) for label, nt in ends])

    def show_packet(self) -> None:
        """Download the selected packet's frame (its link's .pcap) and pop it up; nothing selected: the model."""
        from .. import packet_anatomy as P
        settings = self.tunnel_settings()
        row = self._selected_row()
        s = self._session()
        client = self._client()
        where = self.target.name if self.target is not None else ""
        if row is None or s is None or client is None:
            self._pop(None, settings, f"{where} · no packet selected: the biggest TCP segment the tunnel carries "
                                      "(select a packet in the list for its real headers)")
            return
        self.status.setText("Reading the packet from CML…")

        def done(frame):
            self._fill(s)
            if not frame:
                self._notify("CML's capture file does not have that packet (any more)", "warn")
                self._pop(None, settings, where)
                return
            a = P.decode(frame, f"Packet #{row.no} · {row.protocol}")
            self._pop(a, settings, f"{where} · {row.source} → {row.destination} · {row.info}")

        self.win.runner.submit(s.frame, client, row, on_done=done,
                               on_error=lambda e: self._notify(f"Could not read the packet: {e}", "warn"))

    def _follow_selection(self) -> None:
        """While the diagram is open, clicking another packet in the list shows that one."""
        dlg = getattr(self, "_dialog", None)
        if dlg is not None and dlg.isVisible() and self._selected_row() is not None:
            self.show_packet()

    def _pop(self, captured, settings, subtitle: str) -> None:
        from .. import packet_anatomy as P
        from .packet_view import PacketDialog
        dlg = getattr(self, "_dialog", None)
        if dlg is not None and dlg.isVisible() and captured is not None:
            dlg.set_captured(captured)           # the open diagram switches to this packet
            dlg.raise_()
            return
        ends = P.endpoints(self.target.ends) if self.target is not None else []
        dlg = PacketDialog(self.window() if self.window() is not self else None, captured, settings, subtitle, ends)
        self._dialog = dlg                       # keep it alive while it is open (non-modal)
        dlg.show()

    def _notify(self, text: str, level: str) -> None:
        self.status.setText(html.escape(text))
        if hasattr(self.win, "notify"):
            self.win.notify(text, level, 4000)

    # ------------------------------------------------------------------ table
    def _fill(self, s: C.CaptureSession | None, err=None) -> None:
        if s is None:
            self.status.setText("")
            self.table.setVisible(False)
            self.pkt_hint.setVisible(False)
            self.empty.setVisible(True)
            return
        now = time.time()
        busy = [f"{next((c.label for c in s.links if c.link_id == lid), lid[:8])}: {why}"
                for lid, why in s.errors.items()]
        if s.running(now):
            left = max(0, int(s.deadline - now))
            on = ("this cable" if self.target is not None and self.target.cable else
                  f"{len(s.started)} link{'s' if len(s.started) != 1 else ''}")
            head = (f"Capturing {s.proto.title} on {on} · "
                    f"{len(s.rows)} packet{'s' if len(s.rows) != 1 else ''} · {left} s left")
        elif s.started:
            head = (f"{s.proto.title} capture ended · {len(s.rows)} packet{'s' if len(s.rows) != 1 else ''} shown"
                    + (f" (of {s.raw_count} captured)" if s.raw_count != len(s.rows) else ""))
        else:
            head = f"{s.proto.title} capture did not start"
        if busy:
            head += " · not captured: " + "; ".join(busy)
        if s.took_over and s.running(now):
            head += " · replaced an earlier capture on " + ", ".join(s.took_over)
        if err is not None:
            head += f" · read failed: {err}"
        self.status.setText(html.escape(head))
        show = bool(s.rows)
        self.table.setVisible(show)
        self.pkt_hint.setVisible(show)
        self.empty.setVisible(not show)
        if not show:
            self.empty.setText(f"No {s.proto.title} packets yet." if s.running(now) else
                               f"No {s.proto.title} packets were seen on {self.target.where} during the capture.")
            return
        hue = proto_hue(s.proto)
        self.table.setColumnHidden(5, self.target is not None and self.target.cable)   # one cable: no Link column
        self.table.begin(key=(s.node_key, s.proto.key, s.t0))
        for i, r in enumerate(s.rows):
            self.table.insertRow(i)
            cells = (f"{r.t:8.3f}", C.proto_label(s.proto, r.protocol), r.source, r.destination, r.info, r.link)
            for c, text in enumerate(cells):
                it = QTableWidgetItem(text)
                if c == 1 and hue != T.NEUTRAL:
                    it.setForeground(QColor(hue))
                if c == 0:
                    it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.table.setItem(i, c, it)
        self.table.commit()
        if s.running(now):
            self.table.scrollToBottom()
