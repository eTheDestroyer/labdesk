"""DMVPN layer: 'show dmvpn' parser -> facts -> router chip -> merged tunnel edges -> painting."""
from __future__ import annotations

import os
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from labdesk_app.facts import IfFact, NodeFacts, Fact, ios_facts_update  # noqa: E402
from labdesk_app.parsers import ios as P  # noqa: E402
from labdesk_app.probe.session import IosDialect  # noqa: E402
from labdesk_app.telemetry import IOS_PARSERS, command_sets, dmvpn_chip, _proto_snapshot  # noqa: E402
from labdesk_app.ui.scene_model import dmvpn_edges, dmvpn_state  # noqa: E402

LEGEND = """Legend: Attrb --> S - Static, D - Dynamic, I - Incomplete
        N - NATed, L - Local, X - No Socket
        T1 - Route Installed, T2 - Nexthop-override
        C - CTS Capable, I2 - Temporary
        # Ent --> Number of NHRP entries with same NBMA peer
        NHS Status: E --> Expecting Replies, R --> Responding, W --> Waiting
        UpDn Time --> Up or Down Time for a Tunnel
==========================================================================
"""

HUB = LEGEND + """
Interface: Tunnel0, IPv4 NHRP Details
Type:Hub, NHRP Peers:2,

 # Ent  Peer NBMA Addr Peer Tunnel Add State  UpDn Tm Attrb
 ----- --------------- --------------- ----- -------- -----
     1 203.0.113.2            10.0.0.2    UP 00:12:41     D
     1 203.0.113.3            10.0.0.3  NHRP 00:00:07     D
"""

SPOKE = LEGEND + """
Interface: Tunnel0, IPv4 NHRP Details
Type:Spoke, NHRP Peers:2,

 # Ent  Peer NBMA Addr Peer Tunnel Add State  UpDn Tm Attrb
 ----- --------------- --------------- ----- -------- -----
     1 203.0.113.1            10.0.0.1    UP 00:12:41     S
     2 203.0.113.3            10.0.0.3    UP 00:00:31   DT1
                              10.0.0.33   UP 00:00:31   DT2
     1 UNKNOWN                10.0.0.9  NHRP    never    IX
"""


def test_parse_hub_and_spoke():
    hub = P.parse_show_dmvpn(HUB)
    assert hub.ok and len(hub.data) == 1
    t = hub.data[0]
    assert (t["iface"], t["short"], t["type"]) == ("Tunnel0", "Tu0", "hub")
    assert [(p["tunnel_ip"], p["nbma"], p["state"], p["up"], p["dynamic"]) for p in t["peers"]] == [
        ("10.0.0.2", "203.0.113.2", "UP", True, True), ("10.0.0.3", "203.0.113.3", "NHRP", False, True)]

    sp = P.parse_show_dmvpn(SPOKE).data[0]
    assert sp["type"] == "spoke"
    rows = [(p["tunnel_ip"], p["nbma"], p["state"], p["static"], p["dynamic"]) for p in sp["peers"]]
    assert rows == [("10.0.0.1", "203.0.113.1", "UP", True, False),
                    ("10.0.0.3", "203.0.113.3", "UP", False, True),
                    ("10.0.0.33", "203.0.113.3", "UP", False, True),     # 2nd entry behind the same NBMA peer
                    ("10.0.0.9", None, "NHRP", False, False)]            # unresolved NBMA


def test_parse_no_dmvpn_and_errors():
    assert P.parse_show_dmvpn("").ok and P.parse_show_dmvpn("").data == []
    assert P.parse_show_dmvpn(LEGEND).data == []
    assert not P.parse_show_dmvpn(None).ok
    bad = P.parse_show_dmvpn("show dmvpn\n         ^\n% Invalid input detected at '^' marker.\n")
    assert not bad.ok


def test_command_is_privileged_and_only_asked_with_a_tunnel():
    assert IosDialect().needs_enable(P.DMVPN_CMD)
    assert IOS_PARSERS[P.DMVPN_CMD] is P.parse_show_dmvpn
    n = SimpleNamespace(role=None, managed=False)
    nf = NodeFacts("k", "R1")
    assert P.DMVPN_CMD not in command_sets(n, nf)[0]
    nf.ifaces = Fact({"gigabitethernet0/0": IfFact("GigabitEthernet0/0", "Gi0/0", ip="1.1.1.1")},
                     time.time())
    assert P.DMVPN_CMD not in command_sets(n, nf)[0]
    nf.ifaces.value["tunnel0"] = IfFact("Tunnel0", "Tu0", ip="10.0.0.1")
    fast, slow = command_sets(n, nf)
    assert P.DMVPN_CMD in fast and P.DMVPN_CMD not in slow


def test_facts_chip_and_snapshot():
    nf = NodeFacts("k", "HUB")
    ios_facts_update(nf, {P.DMVPN_CMD: P.parse_show_dmvpn(HUB)}, 100.0)
    t = nf.dmvpn.value[0]
    assert t.role == "hub" and [p.state for p in t.peers] == ["UP", "NHRP"]
    assert _proto_snapshot(nf)["dmvpn"] == {("tunnel0", "10.0.0.2"): "UP", ("tunnel0", "10.0.0.3"): "NHRP"}
    view = [{"iface": "Tunnel0", "short": "Tu0", "role": "hub",
             "peers": [{"tunnel_ip": p.tunnel_ip, "name": n, "state": p.state, "up": p.up, "static": p.static,
                        "dynamic": p.dynamic} for p, n in zip(t.peers, ("R2", "R3"))]}]
    c = dmvpn_chip(view)
    assert (c.kind, c.text, c.glyph) == ("DMVPN", "DMVPN hub", "…")
    assert "R3 (NHRP)" in c.tooltip
    for p in view[0]["peers"]:
        p.update(up=True, state="UP")
    assert dmvpn_chip(view).glyph == "✓"
    assert dmvpn_chip([{"iface": "Tunnel0", "short": "Tu0", "role": "hub", "peers": []}]).glyph == "!"


def _tv(**nodes):
    return SimpleNamespace(nodes={k: SimpleNamespace(dmvpn=v) for k, v in nodes.items()})


def _peer(name, state="UP", static=False, dynamic=True):
    return {"tunnel_ip": "x", "name": name, "state": state, "up": state == "UP", "static": static, "dynamic": dynamic}


def test_edges_merge_both_ends_and_tell_hub_from_shortcut():
    labels = {"h": "HUB", "s1": "R1", "s2": "R2", "ext": "X"}
    tv = _tv(
        h=[{"short": "Tu0", "role": "hub", "peers": [_peer("R1"), _peer("R2", "NHRP")]}],
        s1=[{"short": "Tu0", "role": "spoke", "peers": [_peer("HUB", static=True, dynamic=False), _peer("R2"),
                                                        _peer(None)]}],          # unresolved peer: ignored
        s2=[{"short": "Tu0", "role": "spoke", "peers": [_peer("HUB", "UP", static=True, dynamic=False),
                                                        _peer("R1")]}],
    )
    edges = {frozenset((e.a, e.b)): e for e in dmvpn_edges(tv, labels)}
    assert set(edges) == {frozenset(("h", "s1")), frozenset(("h", "s2")), frozenset(("s1", "s2"))}
    e1 = edges[frozenset(("h", "s1"))]
    assert (e1.kind, e1.hub, e1.state, e1.iface) == ("hub", "h", "up", "Tu0")
    e2 = edges[frozenset(("h", "s2"))]
    assert (e2.state, e2.raw) == ("converging", "NHRP")          # worst end wins: the hub still sees NHRP
    sc = edges[frozenset(("s1", "s2"))]
    assert (sc.kind, sc.hub, sc.state) == ("shortcut", None, "up")


def test_hub_inferred_from_static_mapping_without_role_line():
    tv = _tv(a=[{"short": "Tu1", "role": None, "peers": [_peer("B", static=True, dynamic=False)]}])
    (e,) = dmvpn_edges(tv, {"a": "A", "b": "B"})
    assert (e.kind, e.hub) == ("hub", "b")


def test_state_words():
    assert [dmvpn_state(s) for s in ("UP", "NHRP", "IKE", "IPSEC", "DOWN", "")] == \
        ["up", "converging", "converging", "converging", "none", "none"]


@pytest.fixture(scope="module")
def app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_tunnels_paint_and_legend(app):
    from PySide6.QtCore import QPointF, QRectF
    from PySide6.QtGui import QImage, QPainter
    from labdesk_app.ui import theme as T
    from labdesk_app.ui.graphics import paint_dmvpn_tunnel
    from labdesk_app.ui.layers import DEFAULTS
    from labdesk_app.ui.legend import SECTIONS
    from labdesk_app.ui.scene_model import DmvpnTunnelEdge

    assert DEFAULTS["dmvpn"] is True and "DMVPN" in T.PROTO_HUES
    img = QImage(400, 300, QImage.Format_ARGB32)
    img.fill(0)
    p = QPainter(img)
    for e in (DmvpnTunnelEdge("a", "b", "hub", "up", "UP", "a", "Tu0"),
              DmvpnTunnelEdge("a", "c", "hub", "converging", "IKE", "a", "Tu0"),
              DmvpnTunnelEdge("b", "c", "shortcut", "none", "DOWN", None, "Tu0")):
        paint_dmvpn_tunnel(p, QPointF(40, 40), QPointF(360, 260), e, T.tokens())
    rows = [r for sec in SECTIONS.values() for r in sec if (r[0] or "").startswith(("dmvpn:", "chip:DMVPN"))]
    assert len(rows) == 4
    for _k, _t, fn, _layer, _tip in rows:
        fn(p, QRectF(0, 0, 60, 16), T.tokens())
    p.end()
    assert any(img.pixel(x, y) != 0 for x in range(0, 400, 4) for y in range(0, 300, 4))
