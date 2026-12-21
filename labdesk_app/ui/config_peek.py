"""Running-config peek: the router's latest running-config, shown next to the hover card.

Like the hover card it is a child of the canvas viewport that never takes focus and lets every click through
(``WA_TransparentForMouseEvents``).  The canvas shows it with the card of a router, scrolls it with the mouse
wheel while the pointer rests on that router (or on the peek itself), and hides it with the card.

Content is the redacted running-config LabDesk last read (``NodeTelemetry.config_text``).  Hovering asks the
telemetry engine for a fresh read when that copy is older than 30 s; the peek says "reading latest…" until the
new copy arrives and then shows it in place (same scroll position).

On top: the last block of commands LabDesk sent to that router (``sent_log.Sent``: template Apply / Undo, factory
reset) with when and whether it went in.  The config below leaves out the lone ``!`` / blank separator lines, so
the commands sit together.  When the canvas has no room for card + peek side by side, the peek gets narrower or
slides the card over - it never covers the card.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

from . import theme as T


@dataclass
class ConfigPeekModel:
    key: str
    title: str                       # 'R1 running-config'
    text: str | None                 # None: never read
    age_s: float | None = None
    status: str = ""                 # 'fresh' | 'reading' | 'unavailable' (telemetry.want_config)
    last: object = None              # sent_log.Sent: the last block LabDesk sent (None: nothing yet)


def _age_words(age: float | None) -> str:
    if age is None:
        return ""
    if age < 5:
        return "read just now"
    if age < 90:
        return f"read {int(age)} s ago"
    if age < 5400:
        return f"read {int(age // 60)} min ago"
    return f"read {int(age // 3600)} h ago"


def status_line(m: ConfigPeekModel) -> str:
    """The right side of the header: how old the copy is and whether a newer one is on its way."""
    age = _age_words(m.age_s)
    if m.status == "reading":
        return f"{age} · reading latest…" if age else "reading…"
    if m.text is None:
        return "not read yet" if m.status != "unavailable" else "router not read yet"
    return age


def compact(lines: list[str]) -> list[str]:
    """The config without the lone '!' and blank separator lines ('! Last configuration change ...' stays)."""
    return [ln for ln in lines if ln.strip() not in ("", "!")]


SENT_MAX = 14                        # lines of the sent block shown before '... N more'
_STATE_WORDS = {"sending": "sending now…", "done": "went in", "failed": "failed"}


def sent_rows(last, now: float | None = None) -> list[tuple[str, str]]:
    """The 'last sent' block as (kind, text) rows: one 'sent_head', the lines, a 'gap'."""
    if last is None:
        return []
    when = time.strftime("%H:%M", time.localtime(last.when)) if last.when else ""
    age = (now if now is not None else time.time()) - last.when if last.when else None
    day = "" if age is None or age < 20 * 3600 else time.strftime(" %d/%m", time.localtime(last.when))
    head = f"LAST SENT · {last.what} · {when}{day} · {_STATE_WORDS.get(last.state, last.state)}"
    rows = [("sent_head", head)]
    if last.state == "failed" and last.text:
        rows.append(("sent_err", last.text))
    body = list(last.lines)
    rows += [("sent", ln) for ln in body[:SENT_MAX]]
    if len(body) > SENT_MAX:
        rows.append(("sent_more", f"… {len(body) - SENT_MAX} more lines"))
    if not body and last.text and last.state != "failed":
        rows.append(("sent_more", last.text))
    rows.append(("gap", ""))
    return rows


class ConfigPeek(QWidget):
    W = 500
    PAD = 12
    SH = 10                          # shadow margin
    GAP = 8                          # gap to the hover card
    MIN_H = 160
    MIN_W = 320                      # narrower than this: slide the card over instead

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("configpeek")
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)
        self.setFocusPolicy(Qt.NoFocus)
        self.model: ConfigPeekModel | None = None
        self.lines: list[str] = []
        self.kinds: list[str] = []   # per line: cfg | sent_head | sent | sent_err | sent_more | gap
        self.n_cfg = 0               # config lines (the rest is the sent block)
        self.top = 0                 # first line shown
        self.hide()

    # ------------------------------------------------------------------ fonts / metrics
    @staticmethod
    def _fonts() -> dict:
        return {"cap": T.type("caption", upper=True), "small": T.type("small"), "mono": T.mono(1.0, "small"),
                "mono_b": T.mono(1.0, "small", weight=600)}

    def _line_h(self) -> float:
        return QFontMetricsF(self._fonts()["mono"]).height() + 1

    def _head_h(self) -> float:
        return QFontMetricsF(self._fonts()["cap"]).height() + 20

    def _foot_h(self) -> float:
        return QFontMetricsF(self._fonts()["small"]).height() + 8

    def visible_lines(self) -> int:
        body = self.height() - 2 * self.SH - self._head_h() - self._foot_h() - self.PAD
        return max(1, int(body // self._line_h()))

    # ------------------------------------------------------------------ public
    def set_model(self, m: ConfigPeekModel) -> None:
        same = self.model is not None and self.model.key == m.key
        self.model = m
        cfg = compact((m.text or "").replace("\r", "").split("\n")) if m.text else []
        rows = sent_rows(m.last) + [("cfg", ln) for ln in cfg]
        if not same:
            self.top = 0
        self.lines = [t for _k, t in rows]
        self.kinds = [k for k, _t in rows]
        self.n_cfg = len(cfg)
        self._clamp()
        self.update()

    def show_beside(self, card: QWidget) -> None:
        """Place next to the visible hover card (right of it when there is room, else left), as tall as the
        config needs and the canvas allows."""
        par = self.parentWidget()
        if par is None or self.model is None:
            return
        pw, ph = par.width(), par.height()
        want = self._head_h() + self._foot_h() + self.PAD + self._line_h() * max(6, len(self.lines))
        h = int(max(min(self.MIN_H, ph - 8), min(want, ph - 8)) + 2 * self.SH)   # the card fits; shadow may not
        cg = card.geometry()
        c_left, c_right = cg.left() + card.SH, cg.right() + 1 - card.SH        # the card without its shadow
        cw = c_right - c_left
        room_r = pw - 4 - c_right - self.GAP
        room_l = c_left - self.GAP - 4
        both = pw - 8 - cw - self.GAP                   # room when the card slides over
        if room_r >= self.W:
            vis, vx = self.W, c_right + self.GAP
        elif room_l >= self.W:
            vis, vx = self.W, c_left - self.GAP - self.W
        elif both >= self.W or max(room_l, room_r) < self.MIN_W <= both:
            vis = min(self.W, both)                     # slide the card so the two sit side by side
            if (c_left + c_right) / 2 >= pw / 2:       # card on the right half: peek on its left
                nl = max(c_left, 4 + vis + self.GAP)
                vx = nl - self.GAP - vis
            else:
                nl = min(c_left, pw - 4 - vis - self.GAP - cw)
                vx = nl + cw + self.GAP
            if nl != c_left:
                card.move(int(nl - card.SH), cg.top())
                cg = card.geometry()
        elif max(room_l, room_r) >= self.MIN_W:        # narrower, on the roomier side
            vis = min(self.W, max(room_l, room_r))
            vx = c_right + self.GAP if room_r >= room_l else c_left - self.GAP - vis
        else:                                           # a tiny canvas: over the far side of it
            vis = min(self.W, pw - 8)
            vx = max(4, pw - 4 - vis) if cg.center().x() < pw / 2 else 4
        w = int(vis + 2 * self.SH)
        x = vx - self.SH
        y = max(4 - self.SH, min(cg.top(), ph - h + self.SH - 4))
        self.setGeometry(QRect(int(x), int(y), w, h))
        self._clamp()
        self.show()
        self.raise_()

    def dismiss(self) -> None:
        if self.isVisible():
            self.hide()
        self.model = None

    def reposition(self) -> None:
        self.dismiss()

    def scroll_lines(self, n: int) -> None:
        self.top += n
        self._clamp()
        self.update()

    def _clamp(self) -> None:
        self.top = max(0, min(self.top, len(self.lines) - self.visible_lines()))

    # ------------------------------------------------------------------ painting
    def _paint_sent(self, p: QPainter, tk, f: dict, fm: dict, kind: str, s: str, r: QRectF, first: bool) -> None:
        """One row of the 'last sent' block: a tinted band (accent bar on the left) behind the commands."""
        if kind == "gap":
            return
        tone = "down" if (kind == "sent_err" or (kind == "sent_head" and s.endswith("failed"))) else \
            ("warn" if kind == "sent_head" and s.endswith("now…") else "ok")
        col = QColor(T.status_text(tone, tk) if tone != "ok" else tk.accent_text)
        band = QColor(col)
        band.setAlphaF(0.10 if tk.dark else 0.07)
        br = r.adjusted(-6, 0, 6, 0)
        p.fillRect(br, band)
        p.fillRect(QRectF(br.left(), br.top(), 2.5, br.height()), col)
        if kind == "sent_head":
            p.setFont(f["cap"])
            p.setPen(col)
            p.drawText(r.adjusted(4, 0, 0, 0), Qt.AlignLeft | Qt.AlignVCenter,
                       QFontMetricsF(f["cap"]).elidedText(s, Qt.ElideRight, r.width() - 4))
            return
        font = f["mono_b"] if kind == "sent" and s and not s[0].isspace() else f["mono"]
        p.setFont(font if kind == "sent" else f["small"])
        p.setPen(col if kind == "sent_err" else (tk.N(12) if kind == "sent" else tk.N(11)))
        p.drawText(r.adjusted(4, 0, 0, 0), Qt.AlignLeft | Qt.AlignVCenter,
                   QFontMetricsF(p.font()).elidedText(s, Qt.ElideRight, r.width() - 4))

    # ------------------------------------------------------------------ painting
    def paintEvent(self, _ev):  # noqa: N802
        m = self.model
        if m is None:
            return
        tk = T.tokens()
        f = self._fonts()
        fm = {k: QFontMetricsF(v) for k, v in f.items()}
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        sh = self.SH
        card = QRectF(sh, sh, self.width() - 2 * sh, self.height() - 2 * sh)
        base = QColor(tk.shadow)
        for i in range(sh, 0, -2):
            c = QColor(base)
            c.setAlphaF(min(1.0, base.alphaF() * (0.20 + 0.80 * (1 - i / sh)) * 0.55))
            p.setPen(Qt.NoPen)
            p.setBrush(c)
            p.drawRoundedRect(card.adjusted(-i / 2, -i / 2 + 2, i / 2, i / 2 + 2), T.RADIUS_LG + i / 2,
                              T.RADIUS_LG + i / 2)
        p.setBrush(tk.N(2) if tk.dark else tk.N(1))
        p.setPen(QPen(tk.card_border, 1.0))
        p.drawRoundedRect(card.adjusted(0.5, 0.5, -0.5, -0.5), T.RADIUS_LG, T.RADIUS_LG)
        clip = QPainterPath()
        clip.addRoundedRect(card, T.RADIUS_LG, T.RADIUS_LG)
        p.setClipPath(clip)
        x0, x1 = card.left() + self.PAD, card.right() - self.PAD
        # header: title left, age / 'reading latest…' right
        y = card.top() + 9
        hh = fm["cap"].height()
        p.setFont(f["cap"])
        p.setPen(tk.N(11))
        p.drawText(QRectF(x0, y, x1 - x0, hh), Qt.AlignLeft | Qt.AlignVCenter, m.title)
        st = status_line(m)
        p.setFont(f["small"])
        p.setPen(T.status_text("warn", tk) if m.status == "reading" else tk.N(11))
        p.drawText(QRectF(x0, y, x1 - x0, hh), Qt.AlignRight | Qt.AlignVCenter, st)
        y = card.top() + self._head_h()
        p.setPen(QPen(tk.N(6) if not tk.dark else tk.N(5), 1.0))
        p.drawLine(QPointF(card.left(), y - 6.5), QPointF(card.right(), y - 6.5))
        # body
        lh = self._line_h()
        n_vis = self.visible_lines()
        if not self.lines:
            p.setFont(f["small"])
            p.setPen(tk.N(11))
            msg = ("Reading the running-config from the router…" if m.status == "reading" else
                   "No running-config read yet. LabDesk reads it once the router answers at the '#' prompt "
                   "(or with a saved enable secret).")
            p.drawText(QRectF(x0, y + 4, x1 - x0, 80), Qt.AlignLeft | Qt.TextWordWrap, msg)
        kinds = self.kinds[self.top:self.top + n_vis]
        for i, (line, kind) in enumerate(zip(self.lines[self.top:self.top + n_vis], kinds)):
            s = line.rstrip()
            strip = s.strip()
            if kind != "cfg":
                self._paint_sent(p, tk, f, fm, kind, s, QRectF(x0, y + i * lh, x1 - x0, lh),
                                 first=(i == 0 or kinds[i - 1] in ("cfg", "gap")))
                continue
            if strip.startswith("!"):
                p.setFont(f["mono"])
                p.setPen(tk.N(9))
            elif s and not s[0].isspace():
                p.setFont(f["mono_b"])                  # section heads: interface / router / line ...
                p.setPen(tk.N(12))
            else:
                p.setFont(f["mono"])
                p.setPen(tk.N(11) if tk.dark else tk.N(12))
            p.drawText(QRectF(x0, y + i * lh, x1 - x0, lh), Qt.AlignLeft | Qt.AlignVCenter,
                       fm["mono"].elidedText(s, Qt.ElideRight, x1 - x0))
        # footer: where we are + how to scroll
        fy = card.bottom() - self._foot_h()
        p.setPen(QPen(tk.N(6) if not tk.dark else tk.N(5), 1.0))
        p.drawLine(QPointF(card.left(), fy + 0.5), QPointF(card.right(), fy + 0.5))
        p.setFont(f["small"])
        p.setPen(tk.N(11))
        if self.lines:
            last = min(len(self.lines), self.top + n_vis)
            where = f"lines {self.top + 1}–{last} of {len(self.lines)}"
            if len(self.lines) > self.n_cfg and self.n_cfg:
                where += f" · {self.n_cfg} config"
            hint = "mouse wheel scrolls" if len(self.lines) > n_vis else "whole config shown"
            p.drawText(QRectF(x0, fy, x1 - x0, self._foot_h()), Qt.AlignLeft | Qt.AlignVCenter, where)
            p.drawText(QRectF(x0, fy, x1 - x0, self._foot_h()), Qt.AlignRight | Qt.AlignVCenter, hint)
        p.end()

