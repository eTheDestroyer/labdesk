"""Per-router timers while a template is sent (labdesk_app.apply_progress + the window + the controller hook)."""
import os
from types import SimpleNamespace as NS

from labdesk_app import apply_progress as AP

PLANS = [("r1", "R1", "cisco", ["a"]), ("r2", "R2", "cisco", ["a", "b"]), ("r6", "R6", "juniper", ["set x"]),
         ("r9", "R9", "cisco", [])]                                     # empty plan: not sent, no row


class Clock:
    t = 0.0                                                            # a start at exactly 0 must still count

    def __call__(self):
        return self.t


def test_waiting_routers_count_down_and_learn_from_finished_ones():
    c = Clock()
    p = AP.ApplyProgress(PLANS, clock=c)
    assert [r.label for r in p.rows] == ["R1", "R2", "R6"]
    v = p.view()
    assert [x.timer for x in v] == ["starting…", "starts in ~0:50", "starts in ~1:40"]     # parallel=1: in turn
    p.update("r1", AP.SENDING)
    c.t += 20
    v = p.view()
    assert v[0].timer == "0:20 (~0:30 left)" and v[1].timer == "starts in ~0:30" and v[2].timer == "starts in ~1:20"
    c.t += 20
    p.update("r1", AP.DONE, "configured and saved")
    p.update("r2", AP.SENDING)
    v = p.view()
    assert v[0].timer == "0:40" and v[0].detail == "configured and saved"
    assert v[1].timer == "0:00 (~0:40 left)" and v[2].timer == "starts in ~0:40"    # learned: Cisco takes 40 s
    assert p.running and "1 of 3 routers done" in p.summary() and "about 1:05 left" in p.summary()
    c.t += 90                                                          # slower than estimated: never "0 left"
    assert p.view()[1].timer == "1:30 (~0:03 left)"
    p.update("r2", AP.FAILED, "console busy")
    p.update("r6", AP.SENDING)
    c.t += 10
    p.update("r6", AP.DONE, "committed")
    assert [x.timer for x in p.view()] == ["0:40", "1:30", "0:10"]
    assert not p.running and p.summary() == "2 of 3 routers done, 1 failed · finished in 2:20"
    p.update("nope", AP.DONE)                                          # unknown key: ignored


def test_controller_reports_each_router():
    from labdesk_app.controller import LabController
    seen = []
    fake = LabController.__new__(LabController)
    fake.telemetry = NS(configure=lambda key, lines, **k: NS(ok=key != "r2", text="ok" if key != "r2" else "busy"),
                        configure_junos=lambda *a, **k: NS(ok=True, text="committed"))
    out = LabController.apply_template_plans(fake, PLANS + [("r5", "R5", "cisco", ["set protocols ospf"])],
                                             progress=lambda k, s, t="": seen.append((k, s)), parallel=1)
    assert [ok for ok, _ in out] == [True, False, True, False]                       # in the order of the plans
    assert seen == [("r5", "failed"),                         # R5: Junos lines refused before anything is sent
                    ("r1", "sending"), ("r1", "done"), ("r2", "sending"), ("r2", "failed"),
                    ("r6", "sending"), ("r6", "done")]
    boom = LabController.apply_template_plans(fake, PLANS[:1], progress=lambda *a: 1 / 0)
    assert boom == [(True, "R1: ok")]                                  # a broken window never stops the apply


def test_parallel_rows_all_start_and_wait_only_for_a_free_slot():
    c = Clock()
    p = AP.ApplyProgress(PLANS, clock=c, parallel=6)
    assert [x.timer for x in p.view()] == ["starting…"] * 3
    for k in ("r1", "r2", "r6"):
        p.update(k, AP.SENDING)
    c.t += 10
    v = p.view()
    assert [x.timer for x in v] == ["0:10 (~0:40 left)", "0:10 (~0:40 left)", "0:10 (~0:15 left)"]
    assert "about 0:40 left" in p.summary()                            # the slowest one, not the sum
    two = AP.ApplyProgress(PLANS, clock=c, parallel=2)
    two.update("r1", AP.SENDING)
    two.update("r2", AP.SENDING)
    c.t += 20
    assert two.view()[2].timer == "starts in ~0:30"                     # R6 waits for the first free slot


def test_controller_sends_to_all_routers_at_once():
    import threading
    from labdesk_app.controller import LabController
    gate = threading.Barrier(3, timeout=5)                             # only passes when all 3 are in at once
    fake = LabController.__new__(LabController)

    def cisco(key, lines, **k):
        gate.wait()
        return NS(ok=True, text=f"{key} saved")

    def junos(key, lines, **k):
        gate.wait()
        return NS(ok=True, text="committed")
    fake.telemetry = NS(configure=cisco, configure_junos=junos)
    seen = []
    out = LabController.apply_template_plans(fake, PLANS, progress=lambda k, s, t="": seen.append((k, s)))
    assert out == [(True, "R1: r1 saved"), (True, "R2: r2 saved"), (True, "R6: committed")]
    assert sorted(seen) == sorted([(k, s) for k in ("r1", "r2", "r6") for s in ("sending", "done")])
    assert [s for _k, s in seen[:3]] == ["sending"] * 3                 # all three started before any finished


def test_window_shows_a_row_and_timer_per_router():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from labdesk_app.ui.apply_progress_dialog import ApplyProgressDialog
    app = QApplication.instance() or QApplication([])
    c = Clock()
    p = AP.ApplyProgress(PLANS, clock=c)
    p.update("r1", AP.SENDING)
    c.t += 12
    d = ApplyProgressDialog(p, "Template P2P")
    assert d.table.rowCount() == 3 and d._timer.isActive()
    assert [d.table.item(i, 1).text() for i in range(3)] == ["➜ sending", "⏳ waiting", "⏳ waiting"]
    assert d.table.item(0, 2).text() == "0:12 (~0:38 left)" and d.table.item(1, 2).text() == "starts in ~0:38"
    for k in ("r1", "r2", "r6"):
        p.update(k, AP.DONE, "ok")
    d.refresh()
    assert not d._timer.isActive() and d.close_btn.text() == "Close" and "3 of 3 routers done" in d.head.text()
    d.deleteLater()
    app.processEvents()
