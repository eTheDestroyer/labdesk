"""Probe settings… : how often LabDesk reads the devices, what it reads, per-device overrides and the user's own
show commands (labdesk_app/probe_settings.py).  Tabs: Intervals | Protocols | Custom commands | Per device.

``result_settings()`` is the validated ``ProbeSettings`` to save; Save stays disabled while a command list has
an error.  Nothing here touches a device: the engine picks the new settings up on Save.
"""
from __future__ import annotations

from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialogButtonBox, QFormLayout, QGridLayout, QGroupBox,
                               QHBoxLayout, QLabel, QPlainTextEdit, QSpinBox, QTabWidget, QVBoxLayout, QWidget)

from .. import probe_settings as PS
from . import theme as T
from .dialogs import LabDeskDialog

VENDOR_TITLE = {"cisco": "Cisco IOS", "juniper": "Juniper (vJunos)"}


def _hint(text: str) -> QLabel:
    lab = QLabel(text)
    lab.setWordWrap(True)
    lab.setObjectName("muted")
    lab.setFont(T.type("small"))
    return lab


def _spin(lo: float, value: float) -> QSpinBox:
    sb = QSpinBox()
    sb.setRange(int(lo), int(PS.MAX_INTERVAL_S))
    sb.setSuffix(" s")
    sb.setValue(int(value))
    sb.setAccelerated(True)
    return sb


class _IntervalBox(QWidget):
    """FAST / SLOW / CONFIG spin boxes, clamped like probe_settings.clamp_intervals (SLOW >= FAST)."""

    def __init__(self, iv: PS.Intervals, parent=None):
        super().__init__(parent)
        f = QFormLayout(self)
        f.setContentsMargins(0, 0, 0, 0)
        self.fast = _spin(PS.MIN_FAST_S, iv.fast)
        self.fast.setToolTip(f"Interfaces, OSPF neighbours, HSRP / VRRP, BGP, default route (at least "
                             f"{int(PS.MIN_FAST_S)} s; default {int(PS.DEFAULT_FAST_S)} s)")
        self.slow = _spin(PS.MIN_FAST_S, iv.slow)
        self.slow.setToolTip("Descriptions, 'show ip protocols', connected routes, MAC table, your own commands "
                             f"(never more often than FAST; default {int(PS.DEFAULT_SLOW_S)} s)")
        self.config = _spin(PS.MIN_CONFIG_S, iv.config)
        self.config.setToolTip(f"show running-config (at least {int(PS.MIN_CONFIG_S)} s; default "
                               f"{int(PS.DEFAULT_CONFIG_S)} s)")
        f.addRow("Fast reads every", self.fast)
        f.addRow("Slow reads every", self.slow)
        f.addRow("Running-config every", self.config)
        self.fast.valueChanged.connect(lambda v: self.slow.setMinimum(v))
        self.slow.setMinimum(self.fast.value())

    def value(self) -> PS.Intervals:
        return PS.clamp_intervals(self.fast.value(), self.slow.value(), self.config.value())

    def set_value(self, iv: PS.Intervals) -> None:
        self.fast.setValue(int(iv.fast))
        self.slow.setMinimum(int(iv.fast))
        self.slow.setValue(int(iv.slow))
        self.config.setValue(int(iv.config))


class _GroupBoxes(QWidget):
    """One checkbox per protocol group; Interfaces is locked on."""

    def __init__(self, groups: dict, parent=None):
        super().__init__(parent)
        g = QGridLayout(self)
        g.setContentsMargins(0, 0, 0, 0)
        g.setHorizontalSpacing(16)
        self.boxes: dict[str, QCheckBox] = {}
        for i, gid in enumerate(PS.GROUP_IDS):
            title, tip, locked = PS.GROUPS[gid]
            cb = QCheckBox(title + (" (always read)" if locked else ""))
            cb.setToolTip(tip)
            cb.setChecked(True if locked else bool(groups.get(gid, True)))
            cb.setEnabled(not locked)
            self.boxes[gid] = cb
            g.addWidget(cb, i // 2, i % 2)

    def value(self) -> dict:
        return {gid: cb.isChecked() for gid, cb in self.boxes.items() if not PS.GROUPS[gid][2]}

    def set_value(self, groups: dict) -> None:
        for gid, cb in self.boxes.items():
            cb.setChecked(True if PS.GROUPS[gid][2] else bool(groups.get(gid, True)))


def _cmd_edit(lines, placeholder: str) -> QPlainTextEdit:
    e = QPlainTextEdit()
    e.setFont(T.mono())
    e.setLineWrapMode(QPlainTextEdit.NoWrap)
    e.setPlaceholderText(placeholder)
    e.setPlainText("\n".join(lines or ()))
    e.setMinimumHeight(90)
    return e


class ProbeSettingsDialog(LabDeskDialog):
    """``devices``: {label: vendor} of the devices LabDesk can read in the open lab (others that have saved
    overrides are listed too).  ``focus``: open the Per device tab on this label."""

    TAB_INTERVALS, TAB_PROTOCOLS, TAB_CUSTOM, TAB_DEVICE = range(4)

    def __init__(self, settings: PS.ProbeSettings | None, devices: dict | None = None, focus: str | None = None,
                 parent=None):
        super().__init__("Probe settings", parent,
                         header=("configure", "Probe settings",
                                 "How often LabDesk reads the routers and switches over their consoles, what it "
                                 "reads, and your own show commands. Read-only: only 'show' commands are sent."))
        self.ps = settings or PS.ProbeSettings()
        self.devices = dict(devices or {})
        for k in self.ps.devices:
            if not any(PS.device_key(lbl) == k for lbl in self.devices):
                self.devices[k] = None                     # saved override for a device not in this lab
        # per-device working copy (label -> DeviceSettings), edited in the Per device tab
        self.dev_work: dict[str, PS.DeviceSettings] = {lbl: self.ps.device(lbl) for lbl in self.devices}
        self._cur: str | None = None
        self.resize(600, 0)
        self.tabs = QTabWidget()
        self.body.addWidget(self.tabs, 1)
        self._build_intervals()
        self._build_protocols()
        self._build_custom()
        self._build_device()
        self.error = QLabel("")
        self.error.setWordWrap(True)
        self.error.setStyleSheet(f"color: {T.status_text('down').name()};")
        self.error.setFont(T.type("small"))
        self.error.setVisible(False)
        self.body.addWidget(self.error)
        self.reset_btn = self.add_button("Defaults", QDialogButtonBox.ResetRole)
        self.reset_btn.setToolTip("Put the global intervals, protocols and custom commands back to the defaults "
                                  "(per-device settings are kept)")
        self.reset_btn.clicked.connect(self._defaults)
        self.cancel_button()
        self.ok = self.add_button("Save", QDialogButtonBox.AcceptRole, "primary", default=True)
        if focus is not None and focus in self.devices:
            self.dev_pick.setCurrentIndex(self.dev_pick.findData(focus))
            self.tabs.setCurrentIndex(self.TAB_DEVICE)
        self._load_device(self.dev_pick.currentData())
        self._check()

    # ------------------------------------------------------------------ tabs
    def _build_intervals(self):
        w = QWidget()
        v = QVBoxLayout(w)
        self.iv = _IntervalBox(self.ps.intervals)
        v.addWidget(self.iv)
        v.addWidget(_hint("Fast reads carry what changes the picture (link state, neighbours, default route); slow "
                          "reads the rest and your own commands. A slow serial console (~400 bytes/s) needs about "
                          "5-10 s per read, so very short intervals keep the console busy. Minimums: fast "
                          f"{int(PS.MIN_FAST_S)} s, slow never faster than fast, running-config "
                          f"{int(PS.MIN_CONFIG_S)} s."))
        v.addStretch(1)
        self.tabs.addTab(w, "Intervals")

    def _build_protocols(self):
        w = QWidget()
        v = QVBoxLayout(w)
        self.groups = _GroupBoxes(self.ps.protocols)
        v.addWidget(self.groups)
        v.addWidget(_hint("Switch off what your lab does not use so each read is shorter. What was read before "
                          "stays shown (last known); a switched-off protocol is simply not read again. "
                          "The same switches apply to Juniper devices (read over SSH with their Junos commands)."))
        v.addStretch(1)
        self.tabs.addTab(w, "Protocols")

    def _build_custom(self):
        w = QWidget()
        v = QVBoxLayout(w)
        self.custom_edits: dict[str, QPlainTextEdit] = {}
        for vendor, example in (("cisco", "show clock\nshow ip nat translations | include tcp"),
                                ("juniper", "show system uptime\nshow chassis alarms")):
            v.addWidget(QLabel(f"{VENDOR_TITLE[vendor]} - every device"))
            e = _cmd_edit(self.ps.custom.get(vendor, ()), "one command per line, for example:\n" + example)
            e.textChanged.connect(self._check)
            self.custom_edits[vendor] = e
            v.addWidget(e, 1)
        v.addWidget(_hint("Read with the slow reads; the output (secrets redacted) is in the inspector's Custom "
                          "tab. Cisco: 'show …' with optional '| include / exclude / begin / section'. Juniper: "
                          f"a plain 'show …'. No ';', at most {PS.MAX_CUSTOM} commands per list. Lines starting "
                          "with ! are comments."))
        self.tabs.addTab(w, "Custom commands")

    def _build_device(self):
        w = QWidget()
        v = QVBoxLayout(w)
        row = QHBoxLayout()
        row.addWidget(QLabel("Device"))
        self.dev_pick = QComboBox()
        for lbl in sorted(self.devices, key=str.lower):
            vendor = self.devices[lbl]
            self.dev_pick.addItem(f"{lbl}  ({VENDOR_TITLE.get(vendor, 'not in this lab')})", lbl)
        self.dev_pick.currentIndexChanged.connect(lambda _i: self._load_device(self.dev_pick.currentData()))
        row.addWidget(self.dev_pick, 1)
        v.addLayout(row)
        self.dev_area = QWidget()
        dv = QVBoxLayout(self.dev_area)
        dv.setContentsMargins(0, 0, 0, 0)
        self.dev_probe = QCheckBox("Read this device (probing on)")
        self.dev_probe.setToolTip("Off: LabDesk never reads this device in the background; it shows 'probing off' "
                                  "and keeps what was read before")
        dv.addWidget(self.dev_probe)
        self.dev_own_iv = QGroupBox("Own intervals")
        self.dev_own_iv.setCheckable(True)
        ivl = QVBoxLayout(self.dev_own_iv)
        self.dev_iv = _IntervalBox(self.ps.intervals)
        ivl.addWidget(self.dev_iv)
        dv.addWidget(self.dev_own_iv)
        self.dev_own_groups = QGroupBox("Own protocol set")
        self.dev_own_groups.setCheckable(True)
        gl = QVBoxLayout(self.dev_own_groups)
        self.dev_groups = _GroupBoxes(self.ps.protocols)
        gl.addWidget(self.dev_groups)
        dv.addWidget(self.dev_own_groups)
        self.dev_custom_label = QLabel("Own show commands (added to the vendor's list)")
        dv.addWidget(self.dev_custom_label)
        self.dev_custom = _cmd_edit((), "one command per line")
        self.dev_custom.textChanged.connect(self._check)
        dv.addWidget(self.dev_custom, 1)
        self.dev_probe.toggled.connect(self._probe_toggled)
        v.addWidget(self.dev_area, 1)
        self.dev_none = _hint("Open a lab with routers or managed switches to set per-device options.")
        v.addWidget(self.dev_none)
        self.dev_area.setVisible(bool(self.devices))
        self.dev_none.setVisible(not self.devices)
        self.tabs.addTab(w, "Per device")

    def _probe_toggled(self, on: bool):
        for x in (self.dev_own_iv, self.dev_own_groups, self.dev_custom, self.dev_custom_label):
            x.setEnabled(on)

    # ------------------------------------------------------------------ per-device working copy
    def _store_device(self) -> None:
        lbl = self._cur
        if lbl is None:
            return
        try:
            cmds = PS.parse_commands(self.dev_custom.toPlainText(), self.devices.get(lbl))
        except PS.SettingsError:
            cmds = list(self.dev_work.get(lbl, PS.DeviceSettings()).custom)
        groups = {}
        if self.dev_own_groups.isChecked():
            glob = self.groups.value()
            groups = {g: on for g, on in self.dev_groups.value().items() if on != glob.get(g, True)} or \
                dict(self.dev_groups.value())
        self.dev_work[lbl] = PS.DeviceSettings(self.dev_probe.isChecked(),
                                               self.dev_iv.value() if self.dev_own_iv.isChecked() else None,
                                               groups, tuple(cmds))

    def _load_device(self, lbl) -> None:
        if self._cur is not None and self._cur != lbl:
            self._store_device()
        self._cur = lbl
        if lbl is None:
            return
        d = self.dev_work.get(lbl, PS.DeviceSettings())
        self.dev_probe.setChecked(d.probing)
        self._probe_toggled(d.probing)
        self.dev_own_iv.setChecked(d.intervals is not None)
        self.dev_iv.set_value(d.intervals or self.iv.value())
        self.dev_own_groups.setChecked(bool(d.protocols))
        self.dev_groups.set_value({**self.groups.value(), **d.protocols})
        self.dev_custom.blockSignals(True)
        self.dev_custom.setPlainText("\n".join(d.custom))
        self.dev_custom.blockSignals(False)
        self._check()

    # ------------------------------------------------------------------ validation / result
    def _errors(self) -> str:
        for vendor, e in self.custom_edits.items():
            try:
                PS.parse_commands(e.toPlainText(), vendor)
            except PS.SettingsError as x:
                return f"{VENDOR_TITLE[vendor]} commands: {x}"
        if self._cur is not None:
            try:
                PS.parse_commands(self.dev_custom.toPlainText(), self.devices.get(self._cur))
            except PS.SettingsError as x:
                return f"{self._cur} commands: {x}"
        return ""

    def _check(self, *_):
        err = self._errors()
        self.error.setText(err)
        self.error.setVisible(bool(err))
        if hasattr(self, "ok"):
            self.ok.setEnabled(not err)

    def _defaults(self):
        d = PS.ProbeSettings()
        self.iv.set_value(d.intervals)
        self.groups.set_value({})
        for e in self.custom_edits.values():
            e.setPlainText("")

    def result_settings(self) -> PS.ProbeSettings:
        """The settings to save (raises SettingsError when a command list is invalid)."""
        self._store_device()
        custom = {}
        for vendor, e in self.custom_edits.items():
            cmds = PS.parse_commands(e.toPlainText(), vendor)
            if cmds:
                custom[vendor] = tuple(cmds)
        glob_groups = {g: on for g, on in self.groups.value().items() if not on}
        devices = {PS.device_key(lbl): d for lbl, d in self.dev_work.items() if not d.is_default()}
        return PS.ProbeSettings(self.iv.value(), glob_groups, custom, devices)

    def accept(self):
        if self._errors():
            self._check()
            return
        super().accept()


__all__ = ["ProbeSettingsDialog"]
