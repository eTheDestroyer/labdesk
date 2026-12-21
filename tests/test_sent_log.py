"""The last block LabDesk sent to each router: kept per lab, survives a restart, private file."""
from __future__ import annotations

import os
import stat
import sys
from types import SimpleNamespace as NS

import pytest

from labdesk_app.sent_log import MAX_LINES, SentLog


def test_start_finish_last_and_reload(tmp_path):
    t = [100.0]
    log = SentLog("3e8790b5-lab", root=tmp_path, clock=lambda: t[0])
    assert log.last("cml:r1") is None
    log.start("cml:r1", "Template P2P apply", ["interface Gi0/0", " ip address 10.12.12.1 255.255.255.252"])
    s = log.last("cml:r1")
    assert s.state == "sending" and s.when == 100.0 and s.lines[0] == "interface Gi0/0"
    s.lines.append("changed")                                   # a copy: the record itself is untouched
    assert len(log.last("cml:r1").lines) == 2
    log.finish("cml:r1", True, "configured, saved\nmore")
    log.finish("cml:nope", False, "ignored")
    again = SentLog("3e8790b5-lab", root=tmp_path)              # LabDesk restarted
    s = again.last("cml:r1")
    assert (s.what, s.state, s.text) == ("Template P2P apply", "done", "configured, saved")
    assert again.last("cml:nope") is None
    assert SentLog("another-lab", root=tmp_path).last("cml:r1") is None
    big = SentLog("x", root=tmp_path)
    big.start("k", "big", [f"l{i}" for i in range(MAX_LINES + 50)])
    assert len(big.last("k").lines) == MAX_LINES


@pytest.mark.linux_only
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_file_is_private(tmp_path):
    log = SentLog("lab/../../evil", root=tmp_path / "sent")
    log.start("k", "x", ["a"])
    assert log.path.parent == tmp_path / "sent"                  # the lab id can't walk out of the folder
    assert stat.S_IMODE(os.stat(log.path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(log.path.parent).st_mode) == 0o700


def test_broken_file_is_ignored(tmp_path):
    (tmp_path / "lab.json").write_text("{not json")
    assert SentLog("lab", root=tmp_path).last("k") is None


def test_controller_records_what_it_sent(tmp_path, monkeypatch):
    from labdesk_app import sent_log
    from labdesk_app.controller import LabController
    monkeypatch.setattr(sent_log, "sent_root", lambda: tmp_path)
    fake = LabController.__new__(LabController)
    fake.lab_id = "lab-1"
    fake.telemetry = NS(configure=lambda key, lines, **k: NS(ok=key != "r2", text="saved" if key != "r2" else "busy"),
                        configure_junos=lambda *a, **k: NS(ok=True, text="committed"))
    plans = [("r1", "R1", "cisco", ["interface Loopback0", " ip address 1.1.1.1 255.255.255.255"]),
             ("r2", "R2", "cisco", ["interface Loopback0"]),
             ("r6", "R6", "juniper", ["set interfaces lo0 unit 0 family inet address 6.6.6.6/32"]),
             ("r5", "R5", "cisco", ["set protocols ospf"]), ("r3", "R3", "cisco", [])]
    LabController.apply_template_plans(fake, plans, "LabDesk template Loopback apply")
    log = fake.sent_log()
    r1, r2, r6 = log.last("r1"), log.last("r2"), log.last("r6")
    assert (r1.what, r1.state) == ("Template Loopback apply", "done")
    assert r1.lines[1] == " ip address 1.1.1.1 255.255.255.255"
    assert (r2.state, r2.text) == ("failed", "busy") and r6.state == "done"
    assert log.last("r5") is None and log.last("r3") is None    # refused / empty: nothing was sent
    fake._factory_reset = lambda key, label, vendor: f"{label}: factory reset"
    assert LabController.factory_reset(fake, "r1", "R1", "cisco") == "R1: factory reset"
    assert (log.last("r1").what, log.last("r1").lines, log.last("r1").state) == ("Factory reset", [], "done")

    def boom(key, label, vendor):
        raise RuntimeError(f"{label}: no login found")
    fake._factory_reset = boom
    with pytest.raises(RuntimeError):
        LabController.factory_reset(fake, "r2", "R2", "cisco")
    assert (log.last("r2").state, log.last("r2").text) == ("failed", "no login found")
    fake.lab_id = "lab-2"
    assert fake.sent_log().last("r1") is None                   # another lab, another record
