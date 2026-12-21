"""Configuration templates dialog: | BGP | VRRP | DMVPN | SLA |, tick routers, fill the fields, read (and edit)
the config of each router, then Apply or Remove.  Nothing is sent from here: the dialog returns the choice and
the final lines; the main window confirms and applies in the background."""
from __future__ import annotations

import json
from datetime import datetime

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialogButtonBox, QFormLayout, QFrame, QGroupBox, QHBoxLayout,
                               QLabel, QLineEdit, QListWidget, QListWidgetItem, QPlainTextEdit, QPushButton,
                               QScrollArea, QSplitter,
                               QTabBar, QTabWidget, QVBoxLayout, QWidget)

from .. import cfg_templates as CT
from .dialogs import LabDeskDialog, error

SETTINGS_KEY = "templates/last"
REFRESH_KEY = "templates/refresh_s"
REFRESH_CHOICES = (0, 1, 3, 5, 10)               # seconds; 0 = off


class TemplateDialog(LabDeskDialog):
    def __init__(self, routers: list, wires: list, parent=None, *, settings=None, lab_id: str = "",
                 opened: set | None = None, start: str = "bgp", refresh=None, refresh_ms: int = 3000):
        super().__init__("Configuration templates", parent,
                         header=("document-edit", "Configuration templates",
                                 "Pick a protocol, tick the routers, fill the fields. Read the config of each "
                                 "router below (you can edit it), then Apply."))
        self.routers, self.wires, self.opened = routers, wires, opened or set()
        self.by = {r.key: r for r in routers}
        self.settings, self.lab_id = settings, lab_id
        self.result_ = CT.Result()
        self.choice: str | None = None
        self._edited: dict[str, str] = {}
        self._building = False
        self._saved = self._load()
        self._note = ""
        self._error = lambda title, text, detail="": error(self, title, text, detail)
        self.resize(980, 680)

        self.tabs = QTabBar()
        self.tab_ids = list(CT.TEMPLATES)
        for tid in self.tab_ids:
            self.tabs.addTab(CT.TEMPLATES[tid].title)
        self.body.addWidget(self.tabs)

        split = QSplitter(Qt.Horizontal)
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        g = QGroupBox("Routers (tick order = master / hub first)")
        gl = QVBoxLayout(g)
        self.rlist = QListWidget()
        for r in routers:
            self.rlist.addItem(self._router_item(r))
        self.rlist.itemChanged.connect(self._ticked)
        gl.addWidget(self.rlist)
        row = QHBoxLayout()
        row.addWidget(QLabel("Auto-refresh"))
        self.refresh_box = QComboBox()
        for sec in REFRESH_CHOICES:
            self.refresh_box.addItem("Off" if sec == 0 else f"every {sec} s", sec)
        self.refresh_box.setToolTip("How often the window re-reads what LabDesk's probe knows about the routers")
        row.addWidget(self.refresh_box)
        self.refresh_now = QPushButton("Refresh now")
        self.refresh_now.setToolTip("Re-read the routers now")
        row.addWidget(self.refresh_now)
        row.addStretch(1)
        gl.addLayout(row)
        self.live = QLabel()
        self.live.setObjectName("muted")
        gl.addWidget(self.live)
        lv.addWidget(g, 1)
        self.blurb = QLabel()
        self.blurb.setWordWrap(True)
        self.blurb.setObjectName("muted")
        lv.addWidget(self.blurb)
        self.form_box = QGroupBox("Parameters")
        self.form = QFormLayout(self.form_box)
        lv.addWidget(self.form_box)
        split.addWidget(left)

        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        self.preview = QTabWidget()
        rv.addWidget(self.preview, 1)
        self.show_undo = QCheckBox("Show the remove lines (what 'Remove' types)")
        self.show_undo.toggled.connect(self._render)
        rv.addWidget(self.show_undo)
        self.msgs = QLabel()
        self.msgs.setWordWrap(True)
        self.msgs.setTextFormat(Qt.RichText)
        self.msgs.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        msg_scroll = QScrollArea()                      # a long list scrolls instead of squeezing the preview
        msg_scroll.setWidget(self.msgs)
        msg_scroll.setWidgetResizable(True)
        msg_scroll.setFrameShape(QFrame.NoFrame)
        msg_scroll.setMinimumHeight(150)
        msg_scroll.setMaximumHeight(220)
        rv.addWidget(msg_scroll)
        split.addWidget(right)
        split.setSizes([440, 540])
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        self.body.addWidget(split, 1)

        self.cancel_button("Close")
        self.b_remove = self.add_button("Remove…", QDialogButtonBox.ActionRole, "destructive")
        self.b_apply = self.add_button("Apply…", QDialogButtonBox.ActionRole, "primary", default=True)
        self.b_apply.clicked.connect(lambda: self._done("apply"))
        self.b_remove.clicked.connect(lambda: self._done("remove"))

        self.order: list[str] = []
        self.widgets: dict[str, QWidget] = {}
        self._timer = QTimer(self, singleShot=True, interval=150, timeout=self._render)
        self.tabs.currentChanged.connect(self._tab)
        self.tabs.setCurrentIndex(self.tab_ids.index(start) if start in self.tab_ids else 0)
        self._tab(self.tabs.currentIndex())

        # live: re-read the probe's facts while the window is open (a router read after opening fills in)
        self._refresh = refresh
        self._sig = self._signature(routers, wires, self.opened)
        self._changed_at = datetime.now()
        self._poll = QTimer(self, timeout=self._tick)
        self._clock = QTimer(self, interval=1000, timeout=self._live_text)    # the countdown
        sec = refresh_ms // 1000
        if self.settings is not None:
            try:
                sec = int(self.settings.value(REFRESH_KEY, sec))
            except (TypeError, ValueError):
                pass
        self.refresh_box.setCurrentIndex(max(0, self.refresh_box.findData(sec if sec in REFRESH_CHOICES else 3)))
        self.refresh_box.currentIndexChanged.connect(self._set_interval)
        self.refresh_now.clicked.connect(lambda: self._tick(force=True))
        for w in (self.refresh_box, self.refresh_now):
            w.setVisible(refresh is not None)
        self._set_interval()

    # ------------------------------------------------------------------ live refresh
    @staticmethod
    def _router_text(r) -> str:
        return (f"{r.label}  ·  {'Cisco' if r.vendor == CT.CISCO else 'Juniper'}"
                + ("" if r.ifaces else "  (not read yet)"))

    def _router_item(self, r) -> QListWidgetItem:
        it = QListWidgetItem(self._router_text(r))
        it.setData(Qt.UserRole, r.key)
        it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
        it.setCheckState(Qt.Unchecked)
        return it

    @staticmethod
    def _signature(routers, wires, opened) -> tuple:
        return (tuple((r.key, r.label, r.vendor, r.loopback, r.bgp_as, r.igp, hash(r.config),
                       tuple((i.name, i.ip, i.plen, i.up) for i in r.ifaces)) for r in routers),
                tuple((w.a, w.a_if, w.b, w.b_if) for w in wires), tuple(sorted(opened)))

    def _set_interval(self, *_a) -> None:
        sec = self.refresh_box.currentData() or 0
        if self.settings is not None and self._refresh is not None:
            self.settings.setValue(REFRESH_KEY, sec)
        if self._refresh is not None and sec:
            self._poll.start(sec * 1000)
            self._clock.start()
        else:
            self._poll.stop()
            self._clock.stop()
        self._live_text()

    def _live_text(self) -> None:
        read = sum(1 for r in self.routers if r.ifaces)
        parts = [f"{read} of {len(self.routers)} routers read"]
        if self._refresh is not None:
            if self._poll.isActive():
                parts.append(f"next read in {max(0, self._poll.remainingTime()) // 1000 + 1} s")
            else:
                parts.append("auto-refresh off")
            parts.append(f"last change {self._changed_at:%H:%M:%S}")
        self.live.setText(" · ".join(parts))

    def _tick(self, force: bool = False) -> None:
        w = self.focusWidget()
        if not force and isinstance(w, QPlainTextEdit) and not w.isReadOnly():
            return                                  # the user is typing in a preview: try again next tick
        try:
            routers, wires, opened = self._refresh()
        except Exception:  # noqa: BLE001  (a failed read keeps what the window shows)
            return
        if not routers:
            return
        sig = self._signature(routers, wires, opened)
        if sig == self._sig:
            return
        self._sig = sig
        self._changed_at = datetime.now()
        self.reload(routers, wires, opened)

    def reload(self, routers: list, wires: list, opened: set | None = None) -> None:
        """New readings: update the router list (ticks kept), the choices and the preview (hand edits kept)."""
        self._stash_edits()
        self.routers, self.wires, self.opened = routers, wires, set(opened or ())
        self.by = {r.key: r for r in routers}
        self._building = True
        items = {self.rlist.item(i).data(Qt.UserRole): self.rlist.item(i) for i in range(self.rlist.count())}
        for k, it in items.items():
            if k not in self.by:
                self.rlist.takeItem(self.rlist.row(it))
        for r in routers:
            if r.key in items:
                items[r.key].setText(self._router_text(r))
            else:
                self.rlist.addItem(self._router_item(r))
        self.order = [k for k in self.order if k in self.by]
        self._building = False
        self._refresh_choices()
        self._skip_stash = True                     # already stashed above
        self._render()
        self._live_text()

    # ------------------------------------------------------------------ state
    @property
    def tid(self) -> str:
        return self.tab_ids[self.tabs.currentIndex()]

    def _load(self) -> dict:
        if self.settings is None:
            return {}
        try:
            d = json.loads(self.settings.value(SETTINGS_KEY, "{}") or "{}")
            return d.get(self.lab_id, {}) if isinstance(d, dict) else {}
        except (TypeError, ValueError):
            return {}

    def _save(self) -> None:
        if self.settings is None:
            return
        try:
            d = json.loads(self.settings.value(SETTINGS_KEY, "{}") or "{}")
            d = d if isinstance(d, dict) else {}
        except (TypeError, ValueError):
            d = {}
        d.setdefault(self.lab_id, {})[self.tid] = self.params()
        self.settings.setValue(SETTINGS_KEY, json.dumps(d))

    def params(self) -> dict:
        p: dict = {"routers": list(self.order)}
        for fid, w in self.widgets.items():
            if isinstance(w, QCheckBox):
                p[fid] = w.isChecked()
            elif isinstance(w, QComboBox):
                p[fid] = w.currentData()
            else:
                p[fid] = w.text().strip()
        return p

    # ------------------------------------------------------------------ building
    def _tab(self, _i: int) -> None:
        t = CT.TEMPLATES[self.tid]
        saved = self._saved.get(self.tid, {})
        self._building = True
        self.blurb.setText(t.blurb)
        while self.form.rowCount():
            self.form.removeRow(0)
        self.widgets = {}
        for f in t.fields:
            val = saved.get(f.id, f.default)
            if f.kind == "bool":
                w = QCheckBox()
                w.setChecked(bool(val))
                w.toggled.connect(self._changed)
            elif f.kind in ("choice", "router", "wire"):
                w = QComboBox()
                w.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)   # long texts: no wide window
                w.setMinimumContentsLength(22)
                w.view().setMinimumWidth(w.view().sizeHintForColumn(0))
                for v, txt in f.choices:
                    w.addItem(txt, v)
                if f.kind == "choice":
                    i = w.findData(val)
                    w.setCurrentIndex(max(0, i))
                w.currentIndexChanged.connect(self._changed)
            else:
                w = QLineEdit("" if val is None else str(val))
                w.setPlaceholderText("auto" if f.default is None or f.default == "" else "")
                w.textChanged.connect(self._changed)
            if f.help:
                w.setToolTip(f.help)
            self.widgets[f.id] = w
            self.form.addRow(f.label, w)
        want = [k for k in saved.get("routers", self.order) if k in self.by]
        for i in range(self.rlist.count()):
            it = self.rlist.item(i)
            k = it.data(Qt.UserRole)
            ok = self.by[k].vendor in t.vendors
            it.setToolTip("" if ok else f"{t.title} is Cisco proprietary: a Juniper router can't run it"
                          + (f" (use {t.alt})" if t.alt else ""))
            it.setCheckState(Qt.Checked if ok and k in want else Qt.Unchecked)
        self.order = [k for k in want if self.by[k].vendor in t.vendors]
        dropped = [self.by[k].label for k in want if self.by[k].vendor not in t.vendors]
        self._note = (f"{', '.join(dropped)} unticked: {t.title} is Cisco proprietary, Juniper can't run it"
                      + (f" (use {t.alt})" if t.alt else "")) if dropped else ""
        self._building = False
        self._refresh_choices(saved)
        self._edited.clear()
        self._render()

    def _refresh_choices(self, saved: dict | None = None) -> None:
        saved = saved or {}
        self._building = True
        fields = {f.id: f for f in CT.TEMPLATES[self.tid].fields}
        for fid, f in fields.items():
            box = self.widgets.get(fid)
            if f.kind != "router" or not isinstance(box, QComboBox):
                continue
            cur = box.currentData() or saved.get(fid)
            box.clear()
            if f.optional:
                box.addItem("(none)", "")
            for k in self.order:
                box.addItem(self.by[k].label, k)
            box.setCurrentIndex(max(0, box.findData(cur)))
        wire = self.widgets.get("wire")
        if isinstance(wire, QComboBox):
            cur = wire.currentData() or saved.get("wire")
            wire.clear()
            if fields["wire"].optional:
                wire.addItem("(none)", "")
            for wid in CT.wire_choices(self.routers, self.wires, self.order):
                wire.addItem(wid, wid)
            wire.setCurrentIndex(max(0, wire.findData(cur)))
        self._building = False

    def _ticked(self, it: QListWidgetItem) -> None:
        if self._building:
            return
        k = it.data(Qt.UserRole)
        t = CT.TEMPLATES[self.tid]
        if it.checkState() == Qt.Checked and self.by[k].vendor not in t.vendors:
            self._building = True
            it.setCheckState(Qt.Unchecked)
            self._building = False
            self._error(f"{t.title} on a Juniper router",
                        f"{t.title} is a Cisco proprietary protocol: {self.by[k].label} is a Juniper router and "
                        f"can't run it.",
                        f"On Juniper use {t.alt} instead." if t.alt else "")
            return
        if it.checkState() == Qt.Checked and k not in self.order:
            self.order.append(k)
        elif it.checkState() != Qt.Checked and k in self.order:
            self.order.remove(k)
        self._refresh_choices()
        self._changed()

    def _changed(self, *_a) -> None:
        if not self._building:
            self._edited.clear()                # new parameters: the generated text wins again
            self._skip_stash = True
            self._timer.start()

    def _render(self, *_a) -> None:
        self._stash_edits()
        self.result_ = CT.render(self.tid, self.params(), self.routers, self.wires)
        undo = self.show_undo.isChecked()
        cur = self.preview.currentIndex()
        self.preview.clear()
        mono = QFont("monospace")
        mono.setStyleHint(QFont.Monospace)
        for p in self.result_.plans:
            ed = QPlainTextEdit()
            ed.setFont(mono)
            ed.setLineWrapMode(QPlainTextEdit.NoWrap)       # one line on screen = one line sent
            ed.setProperty("plan_key", p.key)
            ed.setPlainText(self._edited.get(p.key) if (not undo and p.key in self._edited)
                            else "\n".join(p.undo if undo else p.lines))
            ed.setReadOnly(undo)
            title = p.label + (" (console open)" if p.key in self.opened else "")
            self.preview.addTab(ed, title)
            if p.notes:
                ed.setToolTip("\n".join(p.notes))
        if 0 <= cur < self.preview.count():
            self.preview.setCurrentIndex(cur)
        html = [f"<div style='color:#c88a00'>⚠ {_esc(self._note)}</div>"] if self._note else []
        for e in self.result_.errors:
            html.append(f"<div style='color:#d9534f'>✖ {_esc(e)}</div>")
        for w in self.result_.warnings:
            html.append(f"<div style='color:#c88a00'>⚠ {_esc(w)}</div>")
        if self.result_.info:
            html.append("<div><b>Cables</b></div>" + "".join(f"<div>• {_esc(x)}</div>" for x in self.result_.info))
        for p in [] if self.result_.info else self.result_.plans:     # P2P: the cable list says it already
            if p.notes:
                html.append(f"<div>• <b>{_esc(p.label)}</b>: {_esc('; '.join(p.notes))}</div>")
        self.msgs.setText("".join(html))
        self.b_apply.setEnabled(self.result_.ok)
        self.b_remove.setEnabled(self.result_.ok)

    def _stash_edits(self) -> None:
        if getattr(self, "_skip_stash", False):
            self._skip_stash = False
            return
        gen = {p.key: "\n".join(p.lines) for p in self.result_.plans}
        for i in range(self.preview.count()):
            ed = self.preview.widget(i)
            k = ed.property("plan_key")
            if ed.isReadOnly():
                continue
            if k in gen and ed.toPlainText() != gen[k]:
                self._edited[k] = ed.toPlainText()

    # ------------------------------------------------------------------ result
    def final_plans(self, which: str) -> list[tuple[str, str, str, list[str]]]:
        """[(key, label, vendor, lines)] - for 'apply' the (possibly edited) preview, for 'remove' the undo."""
        if which == "apply":
            self._stash_edits()
        out = []
        for p in self.result_.plans:
            if which == "remove":
                lines = list(p.undo)
            else:
                text = self._edited.get(p.key)
                lines = [x.rstrip() for x in text.splitlines() if x.strip()] if text is not None else list(p.lines)
            out.append((p.key, p.label, p.vendor, lines))
        return out

    def _done(self, which: str) -> None:
        plans = self.final_plans(which)
        for _k, label, vendor, lines in plans:
            if vendor == CT.CISCO and CT.junos_in(lines):
                found = CT.junos_in(lines)
                self._error("Junos configuration on a Cisco router",
                            f"{label} is a Cisco router: its lines contain "
                            f"{', '.join(n for n, _a in found)}, which only Junos understands.",
                            CT.junos_text(found, label) + ". Edit the lines of " + label + " and try again.")
                return
            found = CT.proprietary_in(lines) if vendor == CT.JUNIPER else []
            if found:
                self._error("Cisco protocol on a Juniper router",
                            f"{label} is a Juniper router: its config names "
                            f"{', '.join(n for n, _a in found)}, which only Cisco routers run.",
                            CT.proprietary_text(found, label) + ". Edit the lines of " + label + " and try again.")
                return
        self.choice = which
        self.plans_out = plans
        self._save()
        self.accept()


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def summary_text(plans: list[tuple[str, str, str, list[str]]]) -> str:
    return "\n\n".join(f"! {label} ({'Junos commit' if vendor == 'juniper' else 'IOS, then write memory'})\n"
                       + "\n".join(lines) for _k, label, vendor, lines in plans)
