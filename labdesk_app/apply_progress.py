"""Progress of a template Apply / Remove: one row per router with its own timer.

The routers are configured one after another (each one's console / SSH session in turn), so a router further
down the list waits for the ones before it.  The apply loop (a worker thread) calls :meth:`ApplyProgress.update`;
the window reads :meth:`ApplyProgress.rows` on a timer.  Estimates start from typical times (IOS: configure +
write memory + re-read ~50 s; Junos: one commit ~25 s) and switch to the measured average once a router of the
same vendor has finished.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass

TYPICAL_S = {"cisco": 50.0, "juniper": 25.0}
WAITING, SENDING, DONE, FAILED = "waiting", "sending", "done", "failed"


def mmss(sec: float) -> str:
    sec = max(0, int(round(sec)))
    return f"{sec // 60}:{sec % 60:02d}"


@dataclass
class Row:
    key: str
    label: str
    vendor: str
    lines: int
    state: str = WAITING
    started: float | None = None
    finished: float | None = None
    text: str = ""


@dataclass
class RowView:
    label: str
    state: str
    timer: str            # the per-router clock: "starts in ~1:20" / "0:23 (~0:27 left)" / "0:46"
    detail: str
    eta_s: float          # seconds until this router is done (0 when finished)


class ApplyProgress:
    def __init__(self, plans: list, clock=time.monotonic):
        """``plans``: [(key, label, vendor, lines)] in the order they are sent (empty plans are skipped)."""
        self._clock = clock
        self._lock = threading.Lock()
        self.t0 = clock()
        self.rows = [Row(k, lbl, v, len(lines)) for k, lbl, v, lines in plans if lines]
        self._by = {r.key: r for r in self.rows}

    # ------------------------------------------------------------------ worker side
    def update(self, key: str, state: str, text: str = "") -> None:
        with self._lock:
            r = self._by.get(key)
            if r is None:
                return
            now = self._clock()
            if state == SENDING and r.started is None:
                r.started = now
            if state in (DONE, FAILED):
                r.started = r.started if r.started is not None else now
                r.finished = now
            r.state, r.text = state, text

    # ------------------------------------------------------------------ window side
    def estimate(self, vendor: str) -> float:
        took = [r.finished - r.started for r in self.rows
                if r.vendor == vendor and r.state == DONE and r.started is not None and r.finished is not None]
        return sum(took) / len(took) if took else TYPICAL_S.get(vendor, 45.0)

    def view(self) -> list[RowView]:
        with self._lock:
            now = self._clock()
            out: list[RowView] = []
            ahead = 0.0                       # seconds until the routers before this one are finished
            for r in self.rows:
                est = self.estimate(r.vendor)
                if r.state == SENDING:
                    el = now - (r.started if r.started is not None else now)
                    left = max(est - el, 3.0)
                    out.append(RowView(r.label, r.state, f"{mmss(el)} (~{mmss(left)} left)",
                                       f"sending {r.lines} line(s)", left))
                    ahead = left
                elif r.state == WAITING:
                    out.append(RowView(r.label, r.state, f"starts in ~{mmss(ahead)}",
                                       f"{r.lines} line(s) queued", ahead + est))
                    ahead += est
                else:
                    took = (r.finished if r.finished is not None else now) - \
                        (r.started if r.started is not None else now)
                    out.append(RowView(r.label, r.state, mmss(took), r.text, 0.0))
            return out

    def summary(self) -> str:
        v = self.view()
        done = sum(1 for x in v if x.state == DONE)
        failed = sum(1 for x in v if x.state == FAILED)
        left = max((x.eta_s for x in v), default=0.0)
        head = f"{done} of {len(v)} routers done" + (f", {failed} failed" if failed else "")
        return head + (f" · about {mmss(left)} left" if self.running else
                       f" · finished in {mmss(self._clock() - self.t0)}")

    @property
    def running(self) -> bool:
        with self._lock:
            return any(r.state in (WAITING, SENDING) for r in self.rows)
