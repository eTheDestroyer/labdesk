"""'Applying template' window: one row per router with its own timer (waiting -> sending -> done / failed).
Closing it does not stop the apply; the event log still gets every result."""
from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QLabel, QTableWidget, QTableWidgetItem

from ..apply_progress import DONE, FAILED, SENDING, WAITING, ApplyProgress
from .dialogs import LabDeskDialog

ICON = {WAITING: "⏳ waiting", SENDING: "➜ sending", DONE: "✔ done", FAILED: "✖ failed"}


class ApplyProgressDialog(LabDeskDialog):
    def __init__(self, progress: ApplyProgress, title: str, parent=None):
        super().__init__(f"{title}: sending to the routers", parent,
                         header=("document-send", f"{title}: sending to the routers",
                                 "One router at a time. The timer shows how long each one waits for its turn "
                                 "and how long it has been receiving the lines."))
        self.progress = progress
        self.head = QLabel()
        self.body.addWidget(self.head)
        self.table = QTableWidget(len(progress.rows), 4)
        self.table.setHorizontalHeaderLabels(["Router", "Status", "Timer", "Details"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        hh = self.table.horizontalHeader()
        for c in range(3):
            hh.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)
        self.body.addWidget(self.table, 1)
        self.close_btn = self.cancel_button("Close (keeps sending)")
        self.resize(720, 210 + 34 * min(12, max(3, len(progress.rows))))
        self._timer = QTimer(self, interval=500, timeout=self.refresh)
        self._timer.start()
        self.refresh()

    def refresh(self) -> None:
        for i, v in enumerate(self.progress.view()):
            for c, text in enumerate((v.label, ICON.get(v.state, v.state), v.timer, v.detail)):
                it = self.table.item(i, c)
                if it is None:
                    it = QTableWidgetItem()
                    self.table.setItem(i, c, it)
                if it.text() != text:
                    it.setText(text)
                    it.setToolTip(text)
                if c == 1:
                    it.setForeground(QColor({DONE: "#2e9d4f", FAILED: "#d9534f", SENDING: "#c88a00"}
                                            .get(v.state, "#8a8f98")))
        self.head.setText(self.progress.summary())
        if not self.progress.running:
            self._timer.stop()
            self.close_btn.setText("Close")
