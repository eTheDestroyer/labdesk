"""'Probe even while my console is open' is remembered per lab, so links stay live after a restart."""
from __future__ import annotations

import json

from labdesk_app import config
from labdesk_app.controller import LabController
from labdesk_app.probe.creds import DeviceCreds
from labdesk_app.telemetry import TelemetryEngine


def _ctl(tmp_path, monkeypatch):
    from test_telemetry_engine import LAB, FakeClient
    monkeypatch.setattr(config, "STATE_FILE", tmp_path / "state.json")
    c = LabController(FakeClient(), config.State(tmp_path / "state.json"), telemetry=False)
    c.telemetry = TelemetryEngine(c.client, transport_factory=lambda uuid, user: None,
                                  probe_log_dir=tmp_path / "probe", console_scan=lambda ex: set(),
                                  creds_loader=lambda label: DeviceCreds())
    c.telemetry.set_probing(False)
    c.lab_id = LAB
    return c


def test_probe_while_open_survives_restart(tmp_path, monkeypatch):
    from test_telemetry_engine import LAB
    c = _ctl(tmp_path, monkeypatch)
    c.set_probe_while_open("cml:n1", True)
    c.set_probe_while_open("cml:n2", True)
    c.set_probe_while_open("cml:n2", False)
    assert c.telemetry.probe_while_open == {"cml:n1"}
    saved = json.loads((tmp_path / "state.json").read_text())
    assert saved["labs"][LAB]["probe_while_open"] == ["cml:n1"]
    c.shutdown()

    c2 = _ctl(tmp_path, monkeypatch)                 # a fresh LabDesk: the engine starts empty
    assert c2.telemetry.probe_while_open == set()
    c2.poll()                                        # the first poll loads the lab's saved choice
    assert c2.telemetry.probe_while_open == {"cml:n1"}
    c2.shutdown()


def test_turning_the_last_one_off_removes_the_key(tmp_path, monkeypatch):
    from test_telemetry_engine import LAB
    c = _ctl(tmp_path, monkeypatch)
    c.set_probe_while_open("cml:n1", True)
    c.set_probe_while_open("cml:n1", False)
    saved = json.loads((tmp_path / "state.json").read_text())
    assert "probe_while_open" not in saved["labs"][LAB]
    c.shutdown()
