"""'Factory reset…' confirmation: says what is erased and kept, and the button stays off until the router's name
is typed exactly (a one-click mistake can't erase a router)."""
from __future__ import annotations

from PySide6.QtWidgets import QDialogButtonBox, QLabel, QLineEdit

from .. import factory_reset as FR
from .dialogs import LabDeskDialog


class FactoryResetDialog(LabDeskDialog):
    def __init__(self, label: str, vendor: str, backup_hint: str, parent=None, *, running: bool = True):
        super().__init__(f"Factory reset {label}", parent,
                         header=("dialog-warning", f"Factory reset {label}",
                                 "Erase the configuration, keep LabDesk's login"))
        self.label = label
        what = QLabel(FR.SUMMARY.get(vendor, ""))
        what.setWordWrap(True)
        self.body.addWidget(what)
        bk = QLabel(f"The current configuration is saved first to:\n{backup_hint}")
        bk.setWordWrap(True)
        bk.setObjectName("muted")
        self.body.addWidget(bk)
        if vendor == "juniper" and not running:
            warn = QLabel("The router is not running: start it first (the reset is done over SSH).")
            warn.setWordWrap(True)
            self.body.addWidget(warn)
        self.body.addWidget(QLabel(f"Type <b>{label}</b> to confirm:"))
        self.name = QLineEdit()
        self.name.setPlaceholderText(label)
        self.body.addWidget(self.name)
        self.cancel_button()
        self.ok = self.add_button("Factory Reset", QDialogButtonBox.AcceptRole, kind="destructive")
        self.ok.setEnabled(False)
        self.ok.setAutoDefault(False)
        self._can_run = vendor != "juniper" or running
        self.name.textChanged.connect(self._check)
        self.name.setFocus()

    def _check(self, text: str) -> None:
        self.ok.setEnabled(self._can_run and text.strip() == self.label)

    def confirmed(self) -> bool:
        return self.name.text().strip() == self.label and self._can_run
