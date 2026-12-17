"""Assistant dock: chat with Claude Code about the open lab; every change waits for Apply / Cancel.

See labdesk_app/assistant.py for the moving parts.  This file is the Qt side: the chat panel, the
Unix-socket server the 'labdesk' MCP bridge talks to, the approval cards, and the lab tool jobs (run on the
TaskRunner like every other device action, so the UI never blocks)."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, Qt, QTimer, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QTextBrowser,
                               QVBoxLayout, QWidget)

from .. import assistant as A
from .. import config
from . import theme as T

MAX_OUT = 24000                 # characters of device output handed back to Claude per call
CANCELLED = "The user pressed Cancel in LabDesk, so nothing was changed. Ask them what they want instead."


class AssistantServer(QObject):
    """LabDesk end of the bridge: one JSON line in ({tool, args}), one JSON line out ({ok, text})."""
    request = Signal(object, str, dict)          # (QLocalSocket, tool, args)

    def __init__(self, path: Path, parent=None):
        super().__init__(parent)
        self.path = str(path)
        self.srv = QLocalServer(self)
        self.srv.setSocketOptions(QLocalServer.UserAccessOption)   # 0600: only this user's processes
        QLocalServer.removeServer(self.path)                       # a stale socket from a crash
        self.ok = self.srv.listen(self.path)
        self.srv.newConnection.connect(self._accept)

    def _accept(self):
        while self.srv.hasPendingConnections():
            c = self.srv.nextPendingConnection()
            c.setProperty("buf", b"")
            c.readyRead.connect(lambda c=c: self._read(c))

    def _read(self, c: QLocalSocket):
        buf = bytes(c.property("buf") or b"") + bytes(c.readAll())
        c.setProperty("buf", buf)
        if b"\n" not in buf:
            return
        try:
            m = json.loads(buf.split(b"\n", 1)[0].decode())
            self.request.emit(c, str(m.get("tool", "")), dict(m.get("args") or {}))
        except (ValueError, AttributeError):
            self.reply(c, False, "bad request")

    @staticmethod
    def reply(c: QLocalSocket, ok: bool, text: str) -> None:
        if c.state() != QLocalSocket.ConnectedState:
            return
        c.write((json.dumps({"ok": ok, "text": text}) + "\n").encode())
        c.flush()
        c.disconnectFromServer()

    def close(self):
        self.srv.close()
        QLocalServer.removeServer(self.path)


class ApprovalCard(QFrame):
    decided = Signal(bool)

    def __init__(self, title: str, detail: str, parent=None):
        super().__init__(parent)
        self.setObjectName("approvalCard")
        self.setFrameShape(QFrame.StyledPanel)
        v = QVBoxLayout(self)
        v.setContentsMargins(10, 8, 10, 8)
        v.setSpacing(6)
        t = QLabel(title)
        t.setFont(T.type("label"))
        t.setWordWrap(True)
        v.addWidget(t)
        if detail.strip():
            d = QPlainTextEdit(detail.strip())
            d.setReadOnly(True)
            d.setFont(T.mono(0.9))
            d.setLineWrapMode(QPlainTextEdit.NoWrap)
            n = min(detail.strip().count("\n") + 1, 10)
            d.setFixedHeight(int(T.fm(T.mono(0.9)).lineSpacing() * n + 14))
            v.addWidget(d)
        row = QHBoxLayout()
        row.addStretch(1)
        self.b_cancel = QPushButton("Cancel")
        self.b_apply = QPushButton("Apply")
        self.b_apply.setDefault(True)
        row.addWidget(self.b_cancel)
        row.addWidget(self.b_apply)
        v.addLayout(row)
        self.b_apply.clicked.connect(lambda: self._decide(True))
        self.b_cancel.clicked.connect(lambda: self._decide(False))
        self._done = False

    def _decide(self, ok: bool):
        if self._done:
            return
        self._done = True
        self.decided.emit(ok)
        self.deleteLater()


class _Input(QPlainTextEdit):
    submit = Signal()

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Return, Qt.Key_Enter) and not (e.modifiers() & Qt.ShiftModifier):
            self.submit.emit()
            return
        super().keyPressEvent(e)


class AssistantPanel(QWidget):
    def __init__(self, win, parent=None):
        super().__init__(parent)
        self.win = win
        self.entries: list[tuple[str, str]] = []     # (you | claude | tool | error | note, text)
        self.session_id: str | None = None
        self.proc: QProcess | None = None
        self._buf = b""
        self._got_done = False
        self._stderr = b""
        self._cards: list[ApprovalCard] = []

        v = QVBoxLayout(self)
        v.setContentsMargins(8, 6, 8, 8)
        v.setSpacing(6)
        head = QHBoxLayout()
        self.status = QLabel("Ask about the lab, or ask for a change.")
        self.status.setFont(T.type("small"))
        self.status.setWordWrap(True)
        head.addWidget(self.status, 1)
        self.b_new = QPushButton("New chat")
        self.b_new.setToolTip("Forget this conversation and start a fresh one")
        self.b_new.clicked.connect(self.new_chat)
        head.addWidget(self.b_new)
        v.addLayout(head)

        self.view = QTextBrowser()
        self.view.setOpenExternalLinks(True)
        v.addWidget(self.view, 1)

        self.cards_box = QVBoxLayout()
        self.cards_box.setSpacing(6)
        v.addLayout(self.cards_box)

        self.input = _Input()
        self.input.setPlaceholderText("e.g. why is the R4 - R5 link down?   (Enter sends, Shift+Enter new line)")
        self.input.setFixedHeight(int(T.fm(T.type("body")).lineSpacing() * 3 + 14))
        self.input.submit.connect(self.send)
        v.addWidget(self.input)
        row = QHBoxLayout()
        self.hint = QLabel("Changes wait for your Apply.")
        self.hint.setFont(T.type("small"))
        row.addWidget(self.hint, 1)
        self.b_stop = QPushButton("Stop")
        self.b_stop.clicked.connect(self.stop)
        self.b_stop.setEnabled(False)
        self.b_send = QPushButton("Send")
        self.b_send.clicked.connect(self.send)
        row.addWidget(self.b_stop)
        row.addWidget(self.b_send)
        v.addLayout(row)

        self.server = AssistantServer(A.socket_path(), self)
        self.server.request.connect(self._on_request)
        self.mcp_json = config.CONFIG_DIR / "assistant-mcp.json"
        self._render()

    # ------------------------------------------------------------------ chat
    def busy(self) -> bool:
        return self.proc is not None and self.proc.state() != QProcess.NotRunning

    def send(self):
        text = self.input.toPlainText().strip()
        if not text or self.busy():
            return
        exe = A.claude_exe()
        if not exe:
            self._add("error", "Claude Code is not installed on this PC (the 'claude' command was not found).")
            return
        if not self.server.ok:
            self._add("error", f"LabDesk could not open its assistant socket ({self.server.srv.errorString()}).")
            return
        self.input.clear()
        self._add("you", text)
        self._start(exe, text)

    def _start(self, exe: str, text: str):
        self.mcp_json.parent.mkdir(parents=True, exist_ok=True)
        self.mcp_json.write_text(json.dumps(A.mcp_config(A.socket_path()), indent=1))
        os.chmod(self.mcp_json, 0o600)
        argv = A.build_argv(exe, self.mcp_json, self.session_id)
        p = QProcess(self)
        p.setProgram(argv[0])
        p.setArguments(argv[1:])
        p.setWorkingDirectory(str(A.app_root()))
        env = QProcessEnvironment.systemEnvironment()
        env.insert("MCP_TOOL_TIMEOUT", "3600000")         # an approval card may wait a long time
        p.setProcessEnvironment(env)
        p.readyReadStandardOutput.connect(self._read_out)
        p.readyReadStandardError.connect(lambda: setattr(self, "_stderr", (self._stderr + bytes(
            p.readAllStandardError()))[-4000:]))
        p.finished.connect(self._finished)
        self._buf, self._stderr, self._got_done = b"", b"", False
        self.proc = p
        p.start()
        p.write((self._context() + "\n\n" + text).encode())
        p.closeWriteChannel()
        self._set_busy(True)

    def _context(self) -> str:
        sel = None
        try:
            k = self.win.selected_key()
            sel = next((n.label for n in self.win.view_data.nodes if n.key == k), None) if k else None
        except AttributeError:
            pass
        vd = getattr(self.win, "view_data", None)
        return A.context_line(vd.title if vd else None, sel)

    def _read_out(self):
        self._buf += bytes(self.proc.readAllStandardOutput())
        *lines, self._buf = self._buf.split(b"\n")
        for ln in lines:
            for ev in A.parse_line(ln.decode("utf-8", "replace")):
                if ev.kind == "session":
                    self.session_id = ev.text or self.session_id
                elif ev.kind in ("text", "tool", "error"):
                    self._add({"text": "claude"}.get(ev.kind, ev.kind), ev.text)
                elif ev.kind == "done":
                    self._got_done = True
                    self.session_id = ev.data.get("session") or self.session_id

    def _finished(self, code, _status):
        if not self._got_done:
            err = self._stderr.decode("utf-8", "replace").strip().splitlines()
            why = err[-1] if err else f"exit code {code}"
            if self.proc is not None and self.proc.property("stopped"):
                self._add("note", "Stopped.")
            else:
                self._add("error", f"Claude stopped: {why}")
        self._cancel_cards()
        self._set_busy(False)

    def stop(self):
        if self.busy():
            self.proc.setProperty("stopped", True)
            self.proc.kill()

    def new_chat(self):
        self.stop()
        self.session_id = None
        self.entries.clear()
        self._render()

    def shutdown(self):
        self.stop()
        self.server.close()

    def _set_busy(self, on: bool):
        self.b_send.setEnabled(not on)
        self.b_stop.setEnabled(on)
        self.status.setText("Claude is working…" if on else "Ask about the lab, or ask for a change.")

    def _add(self, kind: str, text: str):
        self.entries.append((kind, text))
        self._render()

    def _render(self):
        tk = T.current()
        muted = tk.muted.name()
        parts = []
        for kind, text in self.entries:
            if kind == "you":
                parts.append(f"**You:** {text}")
            elif kind == "claude":
                parts.append(text)
            elif kind == "tool":
                parts.append(f"<span style='color:{muted}'>→ {_esc(text)}</span>")
            elif kind == "error":
                parts.append(f"**⚠ {_esc(text)}**")
            else:
                parts.append(f"<span style='color:{muted}'>{_esc(text)}</span>")
        if not parts:
            parts.append(f"<span style='color:{muted}'>Claude can read your devices, explain what it sees and "
                         "make changes. Every change shows an Apply / Cancel card here first.</span>")
        self.view.setMarkdown("\n\n".join(parts))
        sb = self.view.verticalScrollBar()
        sb.setValue(sb.maximum())

    # ------------------------------------------------------------------ cards
    def _card(self, title: str, detail: str, on_decide):
        c = ApprovalCard(title, detail, self)
        c.decided.connect(lambda _ok, c=c: self._cards.remove(c) if c in self._cards else None)
        c.decided.connect(on_decide)
        self._cards.append(c)
        self.cards_box.addWidget(c)
        if hasattr(self.win, "assistant_dock"):
            self.win.assistant_dock.show()
            self.win.assistant_dock.raise_()
        c.b_apply.setFocus()

    def _cancel_cards(self):
        for c in list(self._cards):
            c._decide(False)

    # ------------------------------------------------------------------ tool requests from Claude
    def _on_request(self, conn, tool: str, args: dict):
        reply = self.server.reply
        if tool == A.APPROVE:
            inp = args.get("input") or {}
            title, detail = A.permission_card(str(args.get("tool_name", "")), inp)
            self._add("note", f"waiting for you: {title}")
            self._card(title, detail, lambda ok: reply(conn, True, A.permission_answer(ok, inp)))
            return
        if tool not in A.BY_NAME:
            reply(conn, False, f"unknown tool {tool}")
            return
        try:
            job = self._job(tool, args)
        except ValueError as e:
            reply(conn, False, str(e))
            return
        if tool in A.CHANGE_TOOLS:
            title, detail = A.change_card(tool, args)
            self._add("note", f"waiting for you: {title}")

            def decided(ok, conn=conn, job=job, title=title):
                if not ok:
                    self._add("note", f"cancelled: {title}")
                    reply(conn, False, CANCELLED)
                    return
                self._run(conn, job, changed=True)
            self._card(title, detail, decided)
        else:
            self._run(conn, job)

    def _run(self, conn, job, changed: bool = False):
        if callable(job):
            def done(res, conn=conn):
                ok, text = res
                self.server.reply(conn, ok, text[:MAX_OUT])
                if changed:
                    QTimer.singleShot(0, self.win.poll)
            self.win.runner.submit(job, on_done=done,
                                   on_error=lambda e, conn=conn: self.server.reply(conn, False, f"failed: {e}"))
        else:
            self.server.reply(conn, *job)

    def _key(self, label) -> str:
        vd = getattr(self.win, "view_data", None)
        if vd is None:
            raise ValueError("no lab is open in LabDesk")
        want = str(label or "").strip().lower()
        for n in vd.nodes:
            if n.label.lower() == want:
                return n.key
        raise ValueError(f"no device called '{label}' in this lab (devices: "
                         f"{', '.join(n.label for n in vd.nodes) or 'none'})")

    def _tele(self):
        t = getattr(self.win.ctl, "telemetry", None)
        if t is None:
            raise ValueError("live device access is off in this LabDesk (telemetry disabled)")
        return t

    def _job(self, tool: str, a: dict):
        """A callable for the TaskRunner returning (ok, text), or (ok, text) at once for quick answers.
        Raises ValueError for a request that cannot run (unknown device...)."""
        ctl = self.win.ctl
        if tool == "lab_topology":
            return True, self._topology()
        if tool == "device_show":
            key, tele = self._key(a.get("device")), self._tele()
            cmds = [str(c) for c in a.get("commands") or []]
            dev = a.get("device")

            def run():
                r = tele.run_show_script(key, cmds, True)
                outs = r.data.get("outputs") or {}
                body = "\n\n".join(f"{dev}# {c}\n{(outs.get(c) or '').rstrip()}" for c in cmds if c in outs)
                return r.ok, f"{r.text}\n\n{body}".strip()
            return run
        if tool == "device_running_config":
            key, tele = self._key(a.get("device")), self._tele()

            def cfg():
                r = tele.refresh_config(key)
                return r.ok, (r.data.get("text") or r.text) if r.ok else r.text
            return cfg
        if tool == "device_configure":
            key, tele = self._key(a.get("device")), self._tele()
            lines = [str(x) for x in a.get("lines") or [] if str(x).strip()]
            lines = [x for x in lines if x.strip().lower() not in ("configure terminal", "conf t", "end")]
            if not lines:
                raise ValueError("no configuration lines")

            def conf():
                r = tele.configure(key, lines, bool(a.get("save", True)))
                return r.ok, r.text
            return conf
        if tool == "node_power":
            key, act = self._key(a.get("device")), a.get("action")
            fn = {"start": ctl.start, "stop": ctl.stop, "wipe": ctl.wipe}.get(act)
            if fn is None:
                raise ValueError("action must be start, stop or wipe")

            def power():
                msg = fn(key)
                return True, f"{a.get('device')}: {act} requested" + (f" ({msg})" if msg else "")
            return power
        if tool == "link_add":
            ka, kb = self._key(a.get("device_a")), self._key(a.get("device_b"))

            def link():
                r = ctl.add_link(ka, kb)
                text = r.text
                if r.needs_restart:
                    text += ("; CML could not plug the new port in live on " +
                             ", ".join(lbl for _k, lbl in r.needs_restart) + " - it needs a wipe and restart")
                return True, text
            return link
        if tool == "link_remove":
            ka, kb = self._key(a.get("device_a")), self._key(a.get("device_b"))
            lk = next((l for l in self.win.view_data.links if {l.a, l.b} == {ka, kb}), None)
            if lk is None:
                raise ValueError(f"there is no cable between {a.get('device_a')} and {a.get('device_b')}")

            def unlink():
                ctl.delete_link(lk.key)
                return True, f"cable {a.get('device_a')} {lk.label_a} - {a.get('device_b')} {lk.label_b} removed"
            return unlink
        raise ValueError(f"unknown tool {tool}")

    def _topology(self) -> str:
        vd = getattr(self.win, "view_data", None)
        if vd is None:
            return "No lab is open in LabDesk."
        label = {n.key: n.label for n in vd.nodes}
        sel = None
        try:
            sel = label.get(self.win.selected_key())
        except AttributeError:
            pass
        out = [f"Lab '{vd.title}' ({vd.lab_state}). Selected device: {sel or 'none'}.", "", "Devices:"]
        for n in vd.nodes:
            nd = (n.raw or {}).get("node_definition") or n.dtype.key
            out.append(f"- {n.label}  {nd}  {n.state}")
        out += ["", "Cables:"]
        for l in vd.links:
            st = getattr(l, "status", None)
            kind = getattr(getattr(st, "kind", None), "value", None) or getattr(st, "kind", None)
            why = (getattr(st, "plain_text", "") or getattr(st, "text", "")) if st else ""
            seen = f"; LabDesk shows {kind}" + (f" ({why})" if why else "") if kind else ""
            out.append(f"- {label.get(l.a, l.a)} {l.label_a} <-> {label.get(l.b, l.b)} {l.label_b}: "
                       f"CML {l.state or '?'}{seen}")
        if not vd.links:
            out.append("- none")
        return "\n".join(out)


def _esc(s: str) -> str:
    return re.sub(r"[<>&*_`\\]", lambda m: {"<": "&lt;", ">": "&gt;", "&": "&amp;"}.get(m.group(), "\\" + m.group()),
                  str(s))
