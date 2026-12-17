"""'Share' (toolbar): put LabDesk online behind a private link, or take it offline again (web_share.py)."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QApplication, QDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QVBoxLayout)

from .. import web_share as WS
from . import theme as T

OFFLINE = ("LabDesk is offline: nobody outside this PC can reach it.\n\n"
           "Share makes a private link. Anyone you send it to can see and use this LabDesk - "
           "including the Assistant's Apply buttons - until you press Stop sharing.")


def available() -> bool:
    """The web session (host/labdesk-web) with the share gate is installed for this user."""
    return (Path.home() / ".config/systemd/user/labdesk-web-share.service").exists()


class ShareDialog(QDialog):
    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self.setWindowTitle("Share LabDesk")
        self.setMinimumWidth(520)
        v = QVBoxLayout(self)
        v.setSpacing(10)
        self.head = QLabel()
        self.head.setFont(T.type("title"))
        v.addWidget(self.head)
        self.text = QLabel()
        self.text.setWordWrap(True)
        v.addWidget(self.text)
        row = QHBoxLayout()
        self.link = QLineEdit()
        self.link.setReadOnly(True)
        self.link.setFont(T.mono(0.9))
        self.b_copy = QPushButton("Copy")
        self.b_copy.clicked.connect(self._copy)
        row.addWidget(self.link, 1)
        row.addWidget(self.b_copy)
        v.addLayout(row)
        btns = QHBoxLayout()
        self.b_stop = QPushButton("Stop sharing")
        self.b_new = QPushButton("New link")
        self.b_new.setToolTip("Make a new link; the old one stops working at once and its users are cut off")
        self.b_share = QPushButton("Share")
        self.b_close = QPushButton("Close")
        for b in (self.b_stop, self.b_new):
            btns.addWidget(b)
        btns.addStretch(1)
        btns.addWidget(self.b_share)
        btns.addWidget(self.b_close)
        v.addLayout(btns)
        self.b_share.clicked.connect(self._share)
        self.b_stop.clicked.connect(lambda: self._do(WS.stop, "Going offline…"))
        self.b_new.clicked.connect(lambda: (self._waiting is False) and self.win.runner.submit(
            WS.rotate, on_done=self._ready, on_error=self._failed))
        self.b_close.clicked.connect(self.accept)
        self._waiting = False
        self._show({"sharing": False, "link": ""}, busy="Checking…")
        self.win.runner.submit(lambda: WS.status(check=True), on_done=self._ready, on_error=self._failed)

    # ----------------------------------------------------------------- actions
    def _do(self, fn, busy: str):
        self._show(None, busy=busy)
        self.win.runner.submit(fn, on_done=self._show, on_error=self._failed)

    def _share(self):
        self._waiting = True
        self._show(None, busy="Going online…")

        self.win.runner.submit(WS.start, on_done=self._ready, on_error=self._failed)

    def _ready(self, st):
        self._waiting = False
        self._show(st)
        if st.get("sharing") and not st.get("ready"):
            QTimer.singleShot(15000, self._recheck)         # keep checking until the address answers

    def _recheck(self):
        if self.isVisible():
            self.win.runner.submit(lambda: WS.status(check=True), on_done=self._ready, on_error=lambda e: None)
        if hasattr(self.win, "_sync_share"):
            self.win._sync_share(st)

    def _failed(self, e):
        self._waiting = False
        self._show({"sharing": False, "link": ""})
        self.text.setText(f"Could not change sharing: {e}")

    def _copy(self):
        QApplication.clipboard().setText(self.link.text())
        self.b_copy.setText("Copied")
        QTimer.singleShot(1500, lambda: self.b_copy.setText("Copy"))

    # ----------------------------------------------------------------- state
    def _show(self, st, busy: str = ""):
        if busy:
            self.head.setText(busy)
            if self._waiting:
                self.text.setText("Making the link…")
            for b in (self.b_share, self.b_stop, self.b_new, self.b_copy):
                b.setEnabled(False)
            return
        on = bool(st.get("sharing"))
        self.head.setText("Shared" if on else "Offline")
        if on and not st.get("ready", True):
            note = ("\n\nCloudflare is still publishing this internet address - the link may not open for a "
                    "few minutes yet. LabDesk checks by itself and gets a new address if this one never works.")
        else:
            note = ""
        self.text.setText(("Send this link to the people who should get in. It works until you press Stop "
                           "sharing or make a new link." + note) if on else OFFLINE)
        if on:
            self.head.setText("Shared" if st.get("ready", True) else "Shared - address not working yet")
        self.link.setText(st.get("link", "") if on else "")
        self.link.setVisible(on)
        self.b_copy.setVisible(on)
        self.b_copy.setEnabled(on and bool(st.get("link")))
        self.b_share.setVisible(not on)
        self.b_share.setEnabled(True)
        self.b_stop.setVisible(on)
        self.b_new.setVisible(on)
        self.b_stop.setEnabled(True)
        self.b_new.setEnabled(True)
        if hasattr(self.win, "_sync_share"):
            self.win._sync_share(st)
