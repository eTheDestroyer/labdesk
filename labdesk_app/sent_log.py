"""The last block of commands LabDesk sent to each router (template Apply / Undo, factory reset).

The running-config peek shows it on top of the config, so you see what went in and whether it was saved.
One small JSON file per lab (``~/.local/share/labdesk/sent/<lab id>.json``, mode 0600), so the block is still
there after LabDesk restarts.  Template lines hold no passwords; a factory reset is recorded without its lines
(the kept login lines are hashes and stay out of it).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

MAX_LINES = 400                      # a block bigger than this keeps its first lines


@dataclass
class Sent:
    what: str                        # 'Template P2P apply', 'Factory reset'
    lines: list[str] = field(default_factory=list)
    when: float = 0.0                # epoch seconds, when sending started
    state: str = "sending"           # sending | done | failed
    text: str = ""                   # the router's answer in a few words


def sent_root() -> Path:
    from . import plat
    if plat.IS_WINDOWS:
        return plat.localappdata_dir() / "sent"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "labdesk" / "sent"


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name or "lab")[:80] or "lab"


class SentLog:
    """Thread-safe: the apply runs on the worker thread, the peek reads on the UI thread."""

    def __init__(self, lab: str, root: Path | None = None, clock=time.time):
        self.path = (root or sent_root()) / f"{_safe(lab)}.json"
        self.clock = clock
        self._lock = threading.Lock()
        self._last: dict[str, Sent] = {}
        try:
            raw = json.loads(self.path.read_text())
            for k, v in (raw or {}).items():
                self._last[k] = Sent(str(v.get("what", "")), [str(x) for x in v.get("lines", [])][:MAX_LINES],
                                     float(v.get("when", 0.0)), str(v.get("state", "")), str(v.get("text", "")))
        except (OSError, ValueError, AttributeError, TypeError):
            pass

    def start(self, key: str, what: str, lines: list[str]) -> None:
        with self._lock:
            self._last[key] = Sent(what, list(lines)[:MAX_LINES], self.clock(), "sending", "")
            self._save()

    def finish(self, key: str, ok: bool, text: str = "") -> None:
        with self._lock:
            s = self._last.get(key)
            if s is None:
                return
            s.state, s.text = ("done" if ok else "failed"), (text or "").strip().split("\n")[0][:200]
            self._save()

    def last(self, key: str) -> Sent | None:
        with self._lock:
            s = self._last.get(key)
            return Sent(s.what, list(s.lines), s.when, s.state, s.text) if s else None

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                os.chmod(self.path.parent, 0o700)
            tmp = self.path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({k: asdict(v) for k, v in self._last.items()}, f)
            os.replace(tmp, self.path)
        except OSError:
            pass                                    # the record is a convenience: never break an apply
