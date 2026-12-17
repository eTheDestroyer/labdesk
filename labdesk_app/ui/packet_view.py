"""Capture ▸ Show packet: one packet drawn as its headers, the way it travels a DMVPN tunnel.

A bar of boxes (Ethernet | outer IPv4 | GRE + key | inner IPv4 | TCP | data), each with its size in bytes,
and brackets under it for the three limits that matter: TCP data vs ``ip tcp adjust-mss``, the inner packet
vs ``ip mtu``, and the outer IP packet vs the physical 1500.  'This packet' decodes the captured frame
(labdesk_app/packet_anatomy.py); 'Full-size packet' builds the biggest segment the tunnel lets through, and
the ip mtu / adjust-mss / key / IPsec controls re-draw it.
"""
from __future__ import annotations

import html

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPen
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QDialog, QDialogButtonBox, QHBoxLayout, QHeaderView, QLabel,
                               QPushButton, QSizePolicy, QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout,
                               QWidget)

from .. import packet_anatomy as P
from . import theme as T

GROUP_HUES = {P.G_WIRE: T.NEUTRAL, P.G_UNDERLAY: T.PROTO_HUES["DEFAULT"], P.G_TUNNEL: T.PROTO_HUES["DMVPN"],
              P.G_INNER: T.PROTO_HUES["L2"], P.G_TRANSPORT: T.PROTO_HUES["OSPF"], P.G_DATA: T.NEUTRAL_LIGHT}
GROUP_WORDS = {P.G_WIRE: "cable", P.G_UNDERLAY: "underlay (NBMA)", P.G_TUNNEL: "DMVPN tunnel",
               P.G_INNER: "inner packet", P.G_TRANSPORT: "transport", P.G_DATA: "data"}
BOX_H = 58.0
MIN_HDR_W = 66.0
MIN_DATA_W = 150.0


class PacketBar(QWidget):
    """The packet as boxes in wire order, with the size brackets underneath."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.anatomy: P.Anatomy | None = None
        self.settings = P.TunnelSettings()
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_packet(self, a: P.Anatomy, s: P.TunnelSettings) -> None:
        self.anatomy, self.settings = a, s
        self.setMinimumWidth(int(sum(self._widths(1e9)) + 2))
        self.setFixedHeight(int(BOX_H + 26 + 22 * len(self._brackets())))
        self.update()

    def _widths(self, total: float) -> list[float]:
        a = self.anatomy
        if a is None:
            return []
        fm = QFontMetricsF(T.type("caption"))
        big = [lay.group == P.G_DATA or lay.key == "enc" for lay in a.layers]
        hdr = [max(MIN_HDR_W, fm.horizontalAdvance(lay.title) + 18) for lay in a.layers]
        fixed = sum(w for w, b in zip(hdr, big) if not b)
        n_big = sum(big)
        if not n_big:
            return hdr
        rest = max(MIN_DATA_W * n_big, total - fixed) if total < 1e8 else MIN_DATA_W * n_big
        big_bytes = sum(lay.size for lay, b in zip(a.layers, big) if b) or 1
        return [rest * lay.size / big_bytes if b else w for lay, b, w in zip(a.layers, big, hdr)]

    def _span(self, first: int, last: int, xs: list[float], ws: list[float]) -> tuple[float, float]:
        return xs[first], xs[last] + ws[last]

    def _brackets(self) -> list[tuple[int, int, str, bool | None]]:
        """(first layer, last layer, text, ok) - drawn top to bottom."""
        a, s = self.anatomy, self.settings
        if a is None:
            return []
        out = []
        data = [i for i, lay in enumerate(a.layers) if lay.group == P.G_DATA and lay.key == "data"]
        tcp = [i for i, lay in enumerate(a.layers) if lay.key == "tcp"]
        if tcp and data and a.tcp_data:
            out.append((data[0], data[-1], f"TCP data {a.tcp_data} B  ·  adjust-mss {s.mss}", a.tcp_data <= s.mss))
        inner = [i for i, lay in enumerate(a.layers) if lay.title == "Inner IPv4"]
        if inner and a.inner_ip and not a.protected:
            end = max(i for i, lay in enumerate(a.layers) if lay.group in (P.G_INNER, P.G_TRANSPORT, P.G_DATA))
            out.append((inner[0], end, f"inner packet {a.inner_ip} B  ·  ip mtu {s.mtu}", a.inner_ip <= s.mtu))
        outer = [i for i, lay in enumerate(a.layers) if lay.title == "Outer IPv4"]
        if outer and a.outer_ip:
            end = max(i for i, lay in enumerate(a.layers) if lay.key != "pad")
            out.append((outer[0], end, f"IP on the wire {a.outer_ip} B  ·  physical MTU {P.PHYSICAL_MTU}",
                        a.outer_ip <= P.PHYSICAL_MTU))
        return out

    def paintEvent(self, ev):  # noqa: N802
        a = self.anatomy
        if a is None:
            return
        tk = T.tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        ws = self._widths(self.width() - 2)
        xs, x = [], 1.0
        for w in ws:
            xs.append(x)
            x += w
        fm_cap = T.type("caption")
        fm_mono = T.mono(0.85)
        for lay, x0, w in zip(a.layers, xs, ws):
            hue = QColor(GROUP_HUES[lay.group])
            r = QRectF(x0 + 1.5, 4, w - 3, BOX_H)
            p.setPen(QPen(hue, 1.4))
            p.setBrush(T.alpha(hue, 0.20 if lay.group != P.G_DATA else 0.30))
            p.drawRoundedRect(r, 5, 5)
            p.setPen(tk.ink)
            p.setFont(fm_cap)
            p.drawText(r.adjusted(4, 6, -4, -BOX_H / 2), Qt.AlignHCenter | Qt.AlignTop | Qt.TextSingleLine,
                       QFontMetricsF(fm_cap).elidedText(lay.title, Qt.ElideRight, r.width() - 8))
            p.setFont(fm_mono)
            p.setPen(tk.muted)
            p.drawText(r.adjusted(4, BOX_H / 2, -4, -6), Qt.AlignHCenter | Qt.AlignBottom,
                       ("≈" if lay.approx else "") + f"{lay.size} B")
        y = BOX_H + 16
        for first, last, text, ok in self._brackets():
            x0, x1 = self._span(first, last, xs, ws)
            col = T.status_text("up" if ok else "down", tk) if ok is not None else tk.muted
            p.setPen(QPen(col, 1.4))
            p.drawLine(int(x0 + 3), int(y - 5), int(x0 + 3), int(y))
            p.drawLine(int(x1 - 3), int(y - 5), int(x1 - 3), int(y))
            p.drawLine(int(x0 + 3), int(y), int(x1 - 3), int(y))
            p.setFont(fm_cap)
            label = ("✓ " if ok else "✕ ") + text
            tw = QFontMetricsF(fm_cap).horizontalAdvance(label) + 12
            cx = (x0 + x1) / 2
            tx = min(max(cx - tw / 2, 1.0), self.width() - tw - 1)
            box = QRectF(tx, y - 8, tw, 16)
            p.setPen(Qt.NoPen)
            p.setBrush(tk.window)
            p.drawRect(box)
            p.setPen(col)
            p.drawText(box, Qt.AlignCenter, label)
            y += 22
        p.end()


class PacketDialog(QDialog):
    """``captured``: the decoded frame (None = only the full-size model); ``settings``: from the routers' tunnels."""

    def __init__(self, parent, captured: P.Anatomy | None, settings: P.TunnelSettings, subtitle: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Packet in the DMVPN tunnel")
        self.resize(980, 620)
        self.captured = captured
        self.base = settings
        v = QVBoxLayout(self)
        v.setSpacing(10)
        self.title = QLabel()
        self.title.setFont(T.type("title"))
        self.sub = QLabel(html.escape(subtitle))
        self.sub.setObjectName("muted")
        self.sub.setWordWrap(True)
        v.addWidget(self.title)
        v.addWidget(self.sub)

        row = QHBoxLayout()
        self.mode = QButtonGroup(self)
        self.b_this = QPushButton("This packet")
        self.b_full = QPushButton(f"Full-size packet (MSS {settings.mss})")
        for b in (self.b_this, self.b_full):
            b.setCheckable(True)
            self.mode.addButton(b)
            row.addWidget(b)
        self.b_this.setEnabled(captured is not None)
        self.b_this.setToolTip("" if captured is not None else "Select a packet in the capture list first")
        row.addSpacing(16)
        self.mtu = QSpinBox()
        self.mtu.setRange(576, P.PHYSICAL_MTU)
        self.mtu.setValue(settings.mtu)
        self.mtu.setPrefix("ip mtu ")
        self.mss = QSpinBox()
        self.mss.setRange(500, 1460)
        self.mss.setValue(settings.mss)
        self.mss.setPrefix("adjust-mss ")
        self.key = QCheckBox("tunnel key")
        self.key.setChecked(settings.key)
        self.ipsec = QCheckBox("IPsec (tunnel protection)")
        self.ipsec.setChecked(settings.ipsec)
        for w in (self.mtu, self.mss, self.key, self.ipsec):
            row.addWidget(w)
        row.addStretch(1)
        v.addLayout(row)
        self.src = QLabel(f"Values from {html.escape(settings.source)} - change them to see what moves.")
        self.src.setObjectName("muted")
        v.addWidget(self.src)

        self.bar = PacketBar()
        v.addWidget(self.bar)
        legend = QLabel("  ".join(f"<span style='color:{T.text_hex(GROUP_HUES[g]) if g != P.G_DATA else T.tokens().muted.name()}'>"
                                  f"■</span> {GROUP_WORDS[g]}" for g in GROUP_HUES))
        legend.setObjectName("muted")
        v.addWidget(legend)
        self.notes = QLabel()
        self.notes.setWordWrap(True)
        self.notes.setTextFormat(Qt.RichText)
        v.addWidget(self.notes)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Header", "Field", "Value"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.setFont(T.type("small"))
        v.addWidget(self.table, 1)
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.reject)
        bb.accepted.connect(self.accept)
        v.addWidget(bb)

        for sig in (self.mtu.valueChanged, self.mss.valueChanged, self.key.toggled, self.ipsec.toggled):
            sig.connect(lambda *_: self.refresh())
        self.mode.buttonToggled.connect(lambda *_: self.refresh())
        (self.b_this if captured is not None else self.b_full).setChecked(True)
        self.refresh()

    def current_settings(self) -> P.TunnelSettings:
        return P.TunnelSettings(self.mtu.value(), self.mss.value(), self.key.isChecked(), self.ipsec.isChecked(),
                                self.base.source)

    def current(self) -> P.Anatomy:
        s = self.current_settings()
        return self.captured if (self.b_this.isChecked() and self.captured is not None) else P.model(s)

    def refresh(self) -> None:
        s = self.current_settings()
        a = self.current()
        model = a.model
        for w in (self.key, self.ipsec):
            w.setEnabled(model)
        self.b_full.setText(f"Full-size packet (MSS {s.mss})")
        self.title.setText(html.escape(a.title + ("" if model else f" · {a.frame_len} B on the wire")))
        self.bar.set_packet(a, s)
        tk = T.tokens()
        lines = []
        for c in P.checks(a, s):
            if c.ok is None:
                lines.append(f"<span style='color:{tk.muted.name()}'>• {html.escape(c.text)}</span>")
            else:
                col = T.status_text("up" if c.ok else "down", tk).name()
                lines.append(f"<span style='color:{col}'><b>{'✓' if c.ok else '✕'}</b></span> {html.escape(c.text)}")
        self.notes.setText("<br>".join(lines))
        self.table.setRowCount(0)
        for lay in a.layers:
            for i, (k, val) in enumerate(lay.fields or [("size", f"{lay.size} B")]):
                r = self.table.rowCount()
                self.table.insertRow(r)
                head = QTableWidgetItem(f"{lay.title} ({'≈' if lay.approx else ''}{lay.size} B)" if i == 0 else "")
                if i == 0:
                    head.setForeground(QColor(T.text_hex(GROUP_HUES[lay.group]) if lay.group != P.G_DATA
                                              else tk.muted.name()))
                self.table.setItem(r, 0, head)
                self.table.setItem(r, 1, QTableWidgetItem(k))
                vi = QTableWidgetItem(val)
                vi.setFont(T.mono(0.9))
                self.table.setItem(r, 2, vi)
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
