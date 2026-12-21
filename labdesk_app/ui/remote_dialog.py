"""'Runs on' - where a new router runs: this PC, or another PC with the LabDesk agent (remote.py)."""
from __future__ import annotations

from PySide6.QtWidgets import QComboBox, QDialogButtonBox, QFormLayout, QLabel, QLineEdit, QSpinBox

from .. import remote
from .dialogs import LabDeskDialog


class RunsOnDialog(LabDeskDialog):
    """Pick the PC, the name and how many cable ports.  ``this_pc`` is listed but disabled: on this PC a
    router is a CML node or a host VM - the palette's other entries."""

    def __init__(self, conf: remote.PeersConf, label: str, free_here: int, parent=None):
        super().__init__("Add a router on another PC", parent,
                         header=("network-server", "Add a router", "FRRouting on another PC, cabled over Tailscale"))
        form = QFormLayout()
        self.pc = QComboBox()
        self.pc.addItem(f"{conf.this_pc} (this PC) - use the Cisco / Juniper entries", "")
        self.pc.model().item(0).setEnabled(False)
        for name in conf.peers:
            self.pc.addItem(name, name)
        self.pc.setCurrentIndex(1)
        form.addRow("Runs on", self.pc)
        self.name = QLineEdit(label)
        self.name.setMaxLength(23)
        form.addRow("Name", self.name)
        self.ports = QSpinBox()
        self.ports.setRange(1, max(1, min(remote.MAX_PORTS, free_here)))
        self.ports.setValue(min(2, self.ports.maximum()))
        form.addRow("Cable ports", self.ports)
        self.body.addLayout(form)
        hint = QLabel(f"Each port needs a UDP port on this PC; {free_here} free "
                      f"({conf.my_ports[0]}-{conf.my_ports[1]} in {remote.PEERS_FILE.name}). Ports are fixed when the "
                      f"router is created. Cable it to a vJunos / FortiOS VM here; MTU {remote.LINK_MTU}.")
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        self.body.addWidget(hint)
        self.cancel_button()
        self.ok = self.add_button("Create Router", QDialogButtonBox.AcceptRole, kind="primary")
        self.ok.setEnabled(free_here > 0)
        if free_here <= 0:
            hint.setText(hint.text() + "\n\nNo free UDP port on this PC: widen udp_ports (and the firewall rule).")

    def choice(self) -> tuple[str, str, int]:
        return self.pc.currentData() or "", self.name.text().strip(), self.ports.value()
