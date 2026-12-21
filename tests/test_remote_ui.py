"""'Runs on' in the UI: the dialog, the palette entry and the remote marker on the tile."""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtGui import QImage, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication, QStyleOptionGraphicsItem  # noqa: E402

from labdesk_app import remote  # noqa: E402
from labdesk_app.catalog import BY_KEY  # noqa: E402
from labdesk_app.controller import NodeView  # noqa: E402

CONF = {"this_pc": "MissGuinness", "local_ip": "100.64.0.1", "udp_ports": [4789, 4791],
        "peers": [{"name": "MrGuinness", "ip": "100.64.0.2"}]}


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_runs_on_dialog(app):
    from labdesk_app.ui.remote_dialog import RunsOnDialog
    d = RunsOnDialog(remote.parse_conf(CONF), "R8", 3)
    assert d.pc.count() == 2 and not d.pc.model().item(0).isEnabled()      # this PC: listed, not pickable
    assert d.choice() == ("MrGuinness", "R8", 2)
    assert d.ports.maximum() == 3
    d.ports.setValue(9)
    assert d.choice()[2] == 3
    d2 = RunsOnDialog(remote.parse_conf(CONF), "R8", 0)
    assert not d2.ok.isEnabled()


def test_unavailable_without_a_peer(app, tmp_path, monkeypatch):
    from labdesk_app.ui import main_window as MW
    monkeypatch.setattr(remote, "PEERS_FILE", tmp_path / "peers.json")
    assert "No other PC is set up" in MW.unavailable_reason(BY_KEY["frr"])
    (tmp_path / "peers.json").write_text(json.dumps(CONF))
    monkeypatch.setattr(MW.plat, "HAS_KVM", True)
    assert MW.unavailable_reason(BY_KEY["frr"]) == ""


def test_remote_marker_on_the_tile(app):
    from labdesk_app.ui.graphics import NodeItem
    n = NodeItem("peer:ld-r8", "R8", BY_KEY["frr"])
    assert n.runs_on == "another PC"
    n.nv = NodeView("peer:ld-r8", "R8", BY_KEY["frr"], "running", 0, 0, {"runs_on": "MrGuinness"})
    n.state = "running"
    n.refresh_tooltip()
    assert n.runs_on == "MrGuinness" and "runs on MrGuinness" in n.toolTip()
    n.nv.raw["error"] = "no answer from the agent"
    n.state = "DISCONNECTED"
    n.refresh_tooltip()
    assert "no answer" in n.toolTip()
    img = QImage(300, 200, QImage.Format_ARGB32)
    p = QPainter(img)
    n.paint(p, QStyleOptionGraphicsItem(), None)          # paints the "on MrGuinness" line without errors
    p.end()
    assert NodeItem("cml:x", "R1", BY_KEY["iosv"]).runs_on == ""


def test_hover_card_says_where_it_runs():
    from labdesk_app.ui.hovercard_model import build_card
    nv = NodeView("peer:ld-r8", "R8", BY_KEY["frr"], "running", 0, 0, {"runs_on": "MrGuinness"})
    m = build_card(nv)
    assert "on MrGuinness" in m.subtitle and m.state_word.startswith("Docker:")
