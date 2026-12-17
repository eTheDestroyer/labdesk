"""Capture ▸ Show packet: one packet drawn as its headers, the way it travels a DMVPN tunnel.

Kept simple on purpose (navy, the colours of theme.HEADER_GRID):

* who sends to whom (on the cable, and inside the tunnel);
* the packet as boxes - Ethernet | outer IPv4 | GRE | inner IPv4 | TCP | data - each with its size in bytes;
* one answer: does it fit (ip mtu / adjust-mss / 1500 on the cable), and one line saying why;
* point at (or click) a box: that header as an RFC-style diagram, every field with its value and bits;
* point at a field: what it is for, where it sits in the header, and the standard (RFC) that defines it.

'This packet' is the captured frame (labdesk_app/packet_anatomy.py); 'Biggest packet' is the largest TCP segment
the tunnel carries with the router's ip mtu / ip tcp adjust-mss (1400 / 1360 unless its Tunnel says otherwise).
"""
from __future__ import annotations

import html

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPen
from PySide6.QtWidgets import (QButtonGroup, QDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea,
                               QSizePolicy, QToolTip, QVBoxLayout, QWidget)

from .. import packet_anatomy as P
from . import theme as T

NAVY = T.HEADER_GRID
GROUP_HUES = {g: T.PACKET_HUES[g] for g in (P.G_WIRE, P.G_UNDERLAY, P.G_TUNNEL, P.G_INNER, P.G_TRANSPORT, P.G_DATA)}
GROUP_WORDS = {P.G_WIRE: "cable", P.G_UNDERLAY: "on the cable", P.G_TUNNEL: "DMVPN tunnel",
               P.G_INNER: "inside the tunnel", P.G_TRANSPORT: "transport", P.G_DATA: "data"}
BOX_H = 58.0
MIN_HDR_W = 74.0
MIN_DATA_W = 150.0
ROW_H = 62.0


def _c(key: str) -> QColor:
    return QColor(NAVY[key])


def _bits(n: int) -> str:
    return f"{n} bit" if n == 1 else f"{n} bits"


class PacketBar(QWidget):
    """The packet as boxes in wire order (name + bytes).  Click a box: ``picked(index)``; the mouse over a box:
    ``hovered(index)``, -1 when it leaves."""

    picked = Signal(int)
    hovered = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.anatomy: P.Anatomy | None = None
        self.selected = -1
        self.hover = -1
        self._boxes: list[QRectF] = []
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFixedHeight(int(BOX_H + 8))
        self.setCursor(Qt.PointingHandCursor)
        self.setMouseTracking(True)

    def box_at(self, pos) -> int:
        return next((i for i, r in enumerate(self._boxes) if r.contains(pos)), -1)

    def _set_hover(self, i: int) -> None:
        if i != self.hover:
            self.hover = i
            self.hovered.emit(i)
            self.update()

    def mouseMoveEvent(self, ev):  # noqa: N802
        self._set_hover(self.box_at(ev.position()))

    def leaveEvent(self, ev):  # noqa: N802
        self._set_hover(-1)

    def mousePressEvent(self, ev):  # noqa: N802
        i = self.box_at(ev.position())
        if i >= 0:
            self.selected = i
            self.picked.emit(i)
            self.update()

    def set_packet(self, a: P.Anatomy) -> None:
        self.anatomy = a
        self.setMinimumWidth(int(sum(self._widths(1e9)) + 2))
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

    def paintEvent(self, ev):  # noqa: N802
        a = self.anatomy
        if a is None:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        ws = self._widths(self.width() - 2)
        f_cap, f_mono = T.type("caption"), T.mono(0.95, weight=600)
        self._boxes = []
        x = 1.0
        for i, (lay, w) in enumerate(zip(a.layers, ws)):
            hue = QColor(GROUP_HUES[lay.group])
            r = QRectF(x + 1.5, 4, w - 3, BOX_H)
            x += w
            self._boxes.append(r)
            sel, hov = i == self.selected, i == self.hover
            p.setPen(QPen(_c("line") if sel else (_c("value") if hov else hue), 3.0 if sel else (2.0 if hov else 1.4)))
            p.setBrush(T.alpha(hue, 0.32 if sel or hov else 0.14))
            p.drawRoundedRect(r, 6, 6)
            p.setPen(_c("value"))
            p.setFont(f_cap)
            p.drawText(r.adjusted(4, 8, -4, 0), Qt.AlignHCenter | Qt.AlignTop | Qt.TextSingleLine,
                       QFontMetricsF(f_cap).elidedText(lay.title, Qt.ElideRight, r.width() - 8))
            p.setFont(f_mono)
            p.setPen(hue)
            p.drawText(r.adjusted(4, 0, -4, -9), Qt.AlignHCenter | Qt.AlignBottom,
                       ("≈" if lay.approx else "") + f"{lay.size} B")
        p.end()


class HeaderGrid(QWidget):
    """One header drawn like the RFC diagrams: a navy card, 32-bit rows, every field with its value and bits."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.layer: P.Layer | None = None
        self.rows: list[list[P.Cell]] = []
        self.offsets: list[list[int]] = []
        self.hover: tuple[int, int] | None = None          # (row, cell) under the mouse
        self._cells: list[tuple[QRectF, int, int]] = []
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setMouseTracking(True)

    def cell_at(self, pos) -> tuple[int, int] | None:
        return next(((ri, ci) for r, ri, ci in self._cells if r.contains(pos)), None)

    def help_text(self, ri: int, ci: int) -> str:
        """The tooltip of one field: name and bits, what it is for, where it is, the standard."""
        lay, c = self.layer, self.rows[ri][ci]
        bits = P.cell_bits(c)
        what = P.field_help(lay, c[0])
        ref = P.header_ref(lay)
        where = P.where(self.offsets[ri][ci], bits) if ref else f"{lay.size} bytes"
        out = f"<b>{html.escape(c[0])}</b> &nbsp;·&nbsp; {_bits(bits)}"
        if what:
            out += f"<br>{html.escape(what)}"
        foot = where + (f"  ·  {ref}" if ref else "")
        return out + f"<br><span style='color:{NAVY['muted']}'>{html.escape(foot)}</span>"

    def mouseMoveEvent(self, ev):  # noqa: N802
        hit = self.cell_at(ev.position())
        if hit != self.hover:
            self.hover = hit
            self.update()
            if hit is None:
                QToolTip.hideText()
            else:
                QToolTip.showText(ev.globalPosition().toPoint(), self.help_text(*hit), self)

    def leaveEvent(self, ev):  # noqa: N802
        if self.hover is not None:
            self.hover = None
            self.update()

    def event(self, ev):
        if ev.type() == QEvent.ToolTip:
            hit = self.cell_at(QPointF(ev.pos()))
            if hit is None:
                QToolTip.hideText()
            else:
                QToolTip.showText(ev.globalPos(), self.help_text(*hit), self)
            return True
        return super().event(ev)

    def set_layer(self, lay: P.Layer | None) -> None:
        self.layer = lay
        self.rows = P.header_grid(lay) if lay is not None else []
        if lay is not None and not self.rows:          # data / encrypted / padding: one block
            note = dict(lay.fields).get("why", "")
            self.rows = [[(lay.title.upper(), f"{lay.size} bytes" + (f" - {note}" if note else ""), 32, lay.size * 8)]]
        self.offsets = P.cell_offsets(self.rows)
        self.hover = None
        self.setFixedHeight(int(58 + ROW_H * max(1, len(self.rows)) + 16))
        self.update()

    def paintEvent(self, ev):  # noqa: N802
        if self.layer is None:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        card = QRectF(1, 1, self.width() - 2, self.height() - 2)
        p.setPen(QPen(_c("line"), 1.6))
        p.setBrush(_c("bg"))
        p.drawRoundedRect(card, 12, 12)
        lay = self.layer
        hue = QColor(GROUP_HUES[lay.group])
        title = QRectF(18, 8, self.width() - 36, 22)
        p.setFont(T.type("label"))
        p.setPen(_c("value"))
        p.drawText(title, Qt.AlignLeft | Qt.AlignVCenter, f"{lay.title} header")
        ref = P.header_ref(lay)
        if ref:                                              # the standard that defines it, after the name
            f_t = T.type("label")
            p.setFont(T.mono(0.85))
            p.setPen(_c("ruler"))
            x_ref = title.left() + QFontMetricsF(f_t).horizontalAdvance(f"{lay.title} header") + 14
            p.drawText(QRectF(x_ref, title.top(), title.width() / 2, title.height()),
                       Qt.AlignLeft | Qt.AlignVCenter, ref)
        p.setFont(T.mono(0.85))
        p.setPen(hue)
        p.drawText(title, Qt.AlignRight | Qt.AlignVCenter,
                   f"{'≈' if lay.approx else ''}{lay.size} B = {_bits(lay.size * 8)}  ·  {GROUP_WORDS[lay.group]}")
        grid = QRectF(18, 50, self.width() - 36, ROW_H * len(self.rows))
        p.setFont(T.type("micro"))
        p.setPen(_c("ruler"))
        for bit in (0, 8, 16, 24, 31):                     # bit ruler, like the RFC diagrams
            x = grid.left() + grid.width() * (bit + (1 if bit == 31 else 0)) / 32
            p.drawText(QRectF(x - 20, 32, 40, 14), Qt.AlignCenter, str(bit))
        f_lab, f_val, f_bits = T.type("caption", upper=True), T.mono(1.0, weight=600), T.mono(0.8)
        fm_lab, fm_val, fm_bits = QFontMetricsF(f_lab), QFontMetricsF(f_val), QFontMetricsF(f_bits)
        p.setPen(QPen(_c("line"), 1.4))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(grid, 6, 6)
        self._cells = []
        for ri, row in enumerate(self.rows):
            y = grid.top() + ri * ROW_H
            if ri:
                p.setPen(QPen(_c("line"), 1.2))
                p.drawLine(int(grid.left()), int(y), int(grid.right()), int(y))
            x, total = grid.left(), sum(c[2] for c in row) or 32
            for ci, c in enumerate(row):
                label, value, bits = c[0], c[1], c[2]
                w = grid.width() * bits / total
                cell = QRectF(x, y, w, ROW_H)
                self._cells.append((cell, ri, ci))
                if ri % 2:
                    p.fillRect(cell.adjusted(1, 1, -1, -1), T.alpha(_c("bg2"), 0.9))
                if self.hover == (ri, ci):
                    p.fillRect(cell.adjusted(1, 1, -1, -1), T.alpha(_c("line"), 0.28))
                if ci:
                    p.setPen(QPen(_c("line"), 1.2))
                    p.drawLine(int(x), int(y), int(x), int(y + ROW_H))
                p.setFont(f_lab)
                p.setPen(_c("label"))
                p.drawText(cell.adjusted(4, 7, -4, 0), Qt.AlignHCenter | Qt.AlignTop,
                           fm_lab.elidedText(label, Qt.ElideRight, w - 8))
                p.setFont(f_val)
                p.setPen(_c("value"))
                p.drawText(cell.adjusted(4, 0, -4, 0), Qt.AlignCenter, fm_val.elidedText(value, Qt.ElideRight, w - 8))
                p.setFont(f_bits)
                p.setPen(_c("ruler"))
                p.drawText(cell.adjusted(4, 0, -4, -6), Qt.AlignHCenter | Qt.AlignBottom,
                           fm_bits.elidedText(_bits(P.cell_bits(c)), Qt.ElideRight, w - 8))
                x += w
        for cell, ri, ci in self._cells:
            if self.hover == (ri, ci):
                p.setPen(QPen(_c("value"), 2.0))
                p.setBrush(Qt.NoBrush)
                p.drawRect(cell.adjusted(1, 1, -1, -1))
        p.end()


STYLE = f"""
QDialog#packetview {{ background: {NAVY['window']}; }}
QDialog#packetview QLabel {{ color: {NAVY['value']}; background: transparent; }}
QDialog#packetview QLabel#muted {{ color: {NAVY['muted']}; }}
QDialog#packetview QFrame#navpanel {{ background: {NAVY['panel']}; border: 1px solid {NAVY['line']};
                                      border-radius: 12px; }}
QDialog#packetview QPushButton {{ color: {NAVY['value']}; background: {NAVY['bg2']}; border: 1px solid {NAVY['line']};
                                  border-radius: 6px; padding: 6px 14px; }}
QDialog#packetview QPushButton:hover {{ background: {NAVY['bg']}; }}
QDialog#packetview QPushButton:checked {{ background: {NAVY['line']}; color: {NAVY['accent_text']}; }}
QDialog#packetview QPushButton:disabled {{ color: {NAVY['ruler']}; border-color: {NAVY['ruler']}; }}
QDialog#packetview QScrollBar:vertical {{ background: {NAVY['window']}; width: 10px; margin: 0; border: none; }}
QDialog#packetview QScrollBar::handle:vertical {{ background: {NAVY['ruler']}; border-radius: 5px; min-height: 30px; }}
QDialog#packetview QScrollBar::add-line, QDialog#packetview QScrollBar::sub-line {{ height: 0; }}
QDialog#packetview QScrollBar::add-page, QDialog#packetview QScrollBar::sub-page {{ background: none; }}
QDialog#packetview QScrollArea, QDialog#packetview QScrollArea > QWidget > QWidget {{ background: transparent; }}
QToolTip {{ color: {NAVY['value']}; background: {NAVY['bg']}; border: 1px solid {NAVY['line']}; padding: 6px; }}
"""


class PacketDialog(QDialog):
    """``captured``: the decoded frame (None = only the biggest packet); ``settings``: from the routers' tunnels;
    ``ends``: the two routers of the cable (their addresses fill in the biggest packet)."""

    def __init__(self, parent, captured: P.Anatomy | None, settings: P.TunnelSettings, subtitle: str = "",
                 ends: list[P.Endpoint] | None = None):
        super().__init__(parent)
        self.setObjectName("packetview")
        self.setStyleSheet(STYLE)
        self.setWindowTitle("Packet in the DMVPN tunnel")
        self.resize(1000, 700)
        self.captured, self.settings, self.ends = captured, settings, list(ends or [])
        v = QVBoxLayout(self)
        v.setContentsMargins(18, 16, 18, 14)
        v.setSpacing(12)

        top = QHBoxLayout()
        self.title = QLabel()
        self.title.setFont(T.type("title"))
        top.addWidget(self.title, 1)
        self.mode = QButtonGroup(self)
        self.b_this = QPushButton("This packet")
        self.b_full = QPushButton("Biggest packet")
        self.b_full.setToolTip(f"The largest TCP packet the tunnel carries (ip mtu {settings.mtu}, "
                               f"adjust-mss {settings.mss}, from {settings.source})")
        for b in (self.b_this, self.b_full):
            b.setCheckable(True)
            self.mode.addButton(b)
            top.addWidget(b)
        self.b_this.setEnabled(captured is not None)
        self.b_this.setToolTip("" if captured is not None else "Pick a packet in the capture list first")
        v.addLayout(top)

        panel = QFrame()
        panel.setObjectName("navpanel")
        pv = QVBoxLayout(panel)
        pv.setContentsMargins(16, 12, 16, 14)
        pv.setSpacing(10)
        self.addr = QLabel()
        self.addr.setTextFormat(Qt.RichText)
        self.addr.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.addr.setWordWrap(True)
        pv.addWidget(self.addr)
        self.bar = PacketBar()
        self.bar.picked.connect(self._pick)
        self.bar.hovered.connect(self._hover)
        pv.addWidget(self.bar)
        self.answer = QLabel()
        self.answer.setFont(T.type("label", scale=1.15))
        self.why = QLabel()
        self.why.setObjectName("muted")
        self.why.setWordWrap(True)
        pv.addWidget(self.answer)
        pv.addWidget(self.why)
        v.addWidget(panel)

        hint = QLabel("Point at a box to see its header. Point at a field to see what it is.")
        hint.setObjectName("muted")
        v.addWidget(hint)
        self.grid = HeaderGrid()
        holder = QWidget()
        hv = QVBoxLayout(holder)
        hv.setContentsMargins(0, 0, 0, 0)
        hv.addWidget(self.grid)
        hv.addStretch(1)
        self.grid_scroll = QScrollArea()
        self.grid_scroll.setWidgetResizable(True)
        self.grid_scroll.setFrameShape(QScrollArea.NoFrame)
        self.grid_scroll.setWidget(holder)
        v.addWidget(self.grid_scroll, 1)
        foot = QHBoxLayout()
        foot.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        foot.addWidget(close)
        v.addLayout(foot)

        self.mode.buttonToggled.connect(lambda *_: self.refresh())
        (self.b_this if captured is not None else self.b_full).setChecked(True)
        self.refresh()

    def set_captured(self, captured: P.Anatomy) -> None:
        """Show another captured packet in this window (the capture list's selection changed)."""
        self.captured = captured
        self.b_this.setEnabled(True)
        self.b_this.setToolTip("")
        if self.b_this.isChecked():
            self.refresh()
        else:
            self.b_this.setChecked(True)             # buttonToggled -> refresh()

    def current(self) -> P.Anatomy:
        if self.b_this.isChecked() and self.captured is not None:
            return self.captured
        return P.model(self.settings, *self.ends) if len(self.ends) == 2 else P.model(self.settings)

    def _pick(self, i: int) -> None:
        a = self.bar.anatomy
        if a is not None and 0 <= i < len(a.layers) and self.grid.layer is not a.layers[i]:
            self.grid.set_layer(a.layers[i])

    def _hover(self, i: int) -> None:
        """The mouse over a box shows its header, and it stays when the mouse goes down to read its fields."""
        if i >= 0:
            self.bar.selected = i
            self._pick(i)

    def refresh(self) -> None:
        a = self.current()
        self.title.setText(html.escape("Biggest packet the tunnel carries" if a.model else a.title))
        self.bar.set_packet(a)
        addrs = {which: (src, dst) for which, _g, src, dst in P.addresses(a)}
        lines = []
        for which, key, word in (("Outer (underlay)", P.G_UNDERLAY, "On the cable"),
                                 ("Inner (in the tunnel)", P.G_INNER, "Inside the tunnel"),
                                 ("IP", P.G_INNER, "From")):
            if which in addrs:
                src, dst = addrs[which]
                lines.append(f"<span style='color:{GROUP_HUES[key]}'><b>{word}</b></span>&nbsp;&nbsp;"
                             f"<span style='font-family:monospace'>{html.escape(src)}&nbsp; → &nbsp;"
                             f"{html.escape(dst)}</span>")
        self.addr.setText("<br>".join(lines) or f"<span style='color:{NAVY['muted']}'>no IP addresses</span>")
        ok, head, why = P.verdict(a, self.settings)
        col = NAVY["ok"] if ok else (NAVY["bad"] if ok is False else NAVY["label"])
        mark = "✓" if ok else ("✕" if ok is False else "•")
        self.answer.setText(f"<span style='color:{col}'>{mark} {html.escape(head)}</span>")
        self.why.setText(html.escape(why))
        keep = self.grid.layer.title if self.grid.layer is not None else "Outer IPv4"
        idx = next((i for i, lay in enumerate(a.layers) if lay.title == keep),
                   next((i for i, lay in enumerate(a.layers) if lay.key == "ip"), 0))
        self.bar.selected = idx
        self._pick(idx)
