"""LabDesk <-> 3D Wi-Fi planner link (site_link.py): lab access points matched by CML node id, the plan of one
access point for the hover card / Inspector.  Nothing here touches a lab."""
import os
import sys
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PySide6.QtWidgets import QApplication  # noqa: E402

from labdesk_app import config, site_link as SL  # noqa: E402
from labdesk_app import wifi_site as ws  # noqa: E402

A1, A2, A3 = SL.LabAp("cml:n1", "AP-Lobby"), SL.LabAp("cml:n2", "AP-Office"), SL.LabAp("cml:n3", "AP-Lab")


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def empty_site() -> ws.Site:
    s = ws.demo_site()
    s.aps = []
    return s


def test_lab_aps_picks_access_point_nodes_only():
    nodes = [SimpleNamespace(key="cml:n2", label="B", dtype=SimpleNamespace(key="ap")),
             SimpleNamespace(key="cml:r1", label="R1", dtype=SimpleNamespace(key="iosv")),
             SimpleNamespace(key="cml:n1", label="A", dtype=SimpleNamespace(key="ap"))]
    assert SL.lab_aps(nodes) == [SL.LabAp("cml:n1", "A"), SL.LabAp("cml:n2", "B")]


def test_sync_adds_by_node_id_and_a_rename_keeps_place_and_radios():
    s = empty_site()
    assert SL.sync(s, [A1, A2]) is True
    assert [(a.name, a.from_lab, a.extra[SL.NODE_ID]) for a in s.aps] == [
        ("AP-Lobby", True, "cml:n1"), ("AP-Office", True, "cml:n2")]
    lobby = s.aps[0]
    lobby.x, lobby.y, lobby.channel, lobby.tx_dbm = 3.5, 4.25, 44, 17.0
    assert SL.sync(s, [A1, A2]) is False                                   # nothing changed
    assert SL.sync(s, [SL.LabAp("cml:n1", "AP-Hall"), A2]) is True        # renamed in CML
    hall = s.aps[0]
    assert hall is lobby and hall.name == "AP-Hall" and (hall.x, hall.y, hall.channel, hall.tx_dbm) == (3.5, 4.25, 44, 17.0)


def test_a_gone_node_leaves_its_access_point_unlinked_and_a_return_links_it_again():
    s = empty_site()
    mine = s.add_ap("Kitchen")                                             # drawn in the site view
    SL.sync(s, [A1, A2])
    lobby = s.aps[1]
    lobby.x, lobby.channel = 8.5, 44
    assert SL.sync(s, [A2]) is True                                        # AP-Lobby left the lab
    assert s.aps[0] is mine and not mine.from_lab and SL.UNLINKED not in mine.extra
    assert lobby in s.aps and not lobby.from_lab and lobby.extra[SL.UNLINKED] == "cml:n1"
    assert SL.NODE_ID not in lobby.extra and (lobby.x, lobby.channel) == (8.5, 44)    # nothing planned is lost
    assert SL.sync(s, [A1, A2]) is True                                    # tagged again: same node id
    assert lobby.from_lab and lobby.extra[SL.NODE_ID] == "cml:n1" and len(s.aps) == 3
    SL.sync(s, [A2])
    assert SL.sync(s, [SL.LabAp("cml:n7", "AP-Lobby"), A2]) is True        # deleted and made again: same name
    assert lobby.from_lab and lobby.extra[SL.NODE_ID] == "cml:n7" and lobby.x == 8.5 and len(s.aps) == 3


def test_a_poll_without_access_points_loses_nothing():
    s = empty_site()
    SL.sync(s, [A1, A2])
    placed = [(a.name, a.x, a.y) for a in s.aps]
    SL.sync(s, [])
    assert [(a.name, a.x, a.y) for a in s.aps] == placed and not any(a.from_lab for a in s.aps)
    SL.sync(s, [A1, A2])
    assert [(a.name, a.x, a.y) for a in s.aps] == placed and all(a.from_lab for a in s.aps)


def test_hand_drawn_and_neighbour_access_points_are_not_taken_over_once_nodes_are_linked():
    s = empty_site()
    SL.sync(s, [A1])
    drawn = s.add_ap("AP-Lab")
    nb = s.add_ap("AP-Office", neighbour=True)
    SL.sync(s, [A1, A2, A3])
    assert not drawn.from_lab and not nb.from_lab
    assert drawn.name == "AP-Lab (drawn)" and nb.name == "AP-Office (drawn)"   # names tell apart
    assert sorted(a.name for a in s.aps if a.from_lab) == ["AP-Lab", "AP-Lobby", "AP-Office"]


def test_a_hand_drawn_access_point_with_a_node_name_is_adopted():
    s = empty_site()
    drawn = s.add_ap("AP-Lab", x=7.0, y=2.0)
    SL.sync(s, [A3])
    assert s.aps == [drawn] and drawn.from_lab and drawn.extra[SL.NODE_ID] == "cml:n3" and drawn.x == 7.0


def test_an_older_site_is_matched_by_name_once_then_by_id():
    s = empty_site()
    old = s.add_ap("AP-Lobby", from_lab=True, x=9.0, y=1.0)                # saved before node ids were kept
    SL.sync(s, [A1])
    assert s.aps == [old] and old.extra[SL.NODE_ID] == "cml:n1"
    SL.sync(s, [SL.LabAp("cml:n1", "AP-Front")])
    assert s.aps == [old] and old.name == "AP-Front" and old.x == 9.0


def test_name_fallback_never_steals_a_node_held_by_id():
    s = empty_site()
    SL.sync(s, [A1])
    held = s.aps[0]
    stale = s.add_ap("AP-Lobby", from_lab=True)                            # a second mirrored copy, same name, no id
    SL.sync(s, [A1])
    assert held.from_lab and held.extra[SL.NODE_ID] == "cml:n1"
    assert not stale.from_lab and stale.name == "AP-Lobby (unlinked)"


def test_node_id_survives_save_and_load():
    s = empty_site()
    SL.sync(s, [A1])
    back = ws.Site.from_dict(s.to_dict())
    assert back.aps[0].extra[SL.NODE_ID] == "cml:n1" and back.aps[0].from_lab


def test_plain_labels_still_use_the_planners_own_sync():
    s = empty_site()
    assert SL.sync(s, ["AP1"]) is True and s.aps[0].name == "AP1" and SL.NODE_ID not in s.aps[0].extra


def test_plan_reads_channels_power_and_overlap():
    s = empty_site()
    SL.sync(s, [A1, A2])
    a, b = s.aps
    for ap in (a, b):                                                       # side by side, same channel
        ap.x, ap.y, ap.band, ap.channel, ap.width, ap.tx_dbm = 5.0, 5.0, "5", 36, 80, 20.0
    b.x = 6.0
    p = SL.ap_plan(s, a)
    assert p.name == "AP-Lobby" and p.enabled and not p.over_limit
    assert [(r.band, r.channel, r.width) for r in p.radios] == [("5", 36, 80)]
    assert p.conflicts and "AP-Office" in p.conflicts[0] and not p.ok
    b.band, b.channel, b.width = "2.4", 1, 20                               # another band: nothing shared
    p = SL.ap_plan(s, a)
    assert p.conflicts == [] and p.ok
    a.tx_dbm = 36.0
    assert SL.ap_plan(s, a).over_limit


def test_plan_for_node_from_the_saved_site_is_cached_until_the_next_save(tmp_path):
    state = config.State(tmp_path / "state.json")
    assert SL.plan_for_node(state, None, "cml:n1", "AP-Lobby") is None     # no lab
    assert SL.plan_for_node(state, "lab-1", "cml:n1", "AP-Lobby") is False  # the lab has no site yet
    s = empty_site()
    SL.sync(s, [A1])
    state.lab("lab-1")["site"] = s.to_dict()
    p1 = SL.plan_for_node(state, "lab-1", "cml:n1", "AP-Lobby")
    assert p1 and p1.name == "AP-Lobby"
    assert SL.plan_for_node(state, "lab-1", "cml:n1", "AP-Lobby") is p1    # cached
    assert SL.plan_for_node(state, "lab-1", "cml:n9", "AP-None") is False   # not in the site
    s.aps[0].name = "AP-Renamed"
    state.lab("lab-1")["site"] = s.to_dict()                                # a save stores a new dict
    p2 = SL.plan_for_node(state, "lab-1", "cml:n1", "AP-Lobby")
    assert p2 is not p1 and p2.name == "AP-Renamed"                         # found by node id


def test_hover_section_and_inspector_text():
    assert SL.hover_section(None) is None and SL.inspector_html(None, "#999", "#f80") == ""
    assert "Place in the 3D site" in SL.hover_section(False).note
    plan = SL.ApPlan("AP-Lobby", True, [SL.RadioPlan("5", 36, 80, 20.0), SL.RadioPlan("2.4", 1, 20, 17.0)])
    sec = SL.hover_section(plan)
    assert sec.title == "Wi-Fi plan" and [r.text for r in sec.rows] == ["5 GHz", "2.4 GHz"]
    assert sec.rows[0].value == "ch 36 (auto) · 80 MHz (usual) · 20 dBm" and sec.note_tone is None
    assert sec.aside == SL.ASIDE
    plan.conflicts = ["x overlaps y", "x hears z"]
    sec = SL.hover_section(plan)
    assert sec.note_tone == "warn" and sec.note.startswith("x overlaps y") and "+1 more" in sec.note
    h = SL.inspector_html(plan, "#999", "#f80")
    assert "Wi-Fi plan" in h and "ch 36" in h and "x hears z" in h
    plan.enabled = False
    assert "off" in SL.hover_section(plan).aside


def test_site_window_follows_renames_by_node_id(app, tmp_path):
    from labdesk_app.ui.site3d import open_site_window
    state = config.State(tmp_path / "state.json")
    win = open_site_window(state, "lab-1", "Demo", [A1, A2], gl=False)
    assert [a.name for a in win.site.aps] == ["AP-Lobby", "AP-Office"]
    win.site.aps[0].x = 2.5
    win.sync_lab_aps([SL.LabAp("cml:n1", "AP-Hall"), A2])
    assert [a.name for a in win.site.aps] == ["AP-Hall", "AP-Office"] and win.site.aps[0].x == 2.5
    win.flush()                                                             # the window saves after 500 ms
    saved = state.lab("lab-1")["site"]["aps"]
    assert saved[0]["name"] == "AP-Hall" and saved[0][SL.NODE_ID] == "cml:n1"
    win.close()


def test_radio_texts_say_what_was_set_and_what_the_planner_picked():
    assert SL._radio_text(SL.RadioPlan("5", 36, 80, 20.0, 36, 80)) == "ch 36 · 80 MHz · 20 dBm"
    assert SL._radio_text(SL.RadioPlan("5", 161, 40, 20.0, 165, 40)) == "ch 165 → 161 · 40 MHz · 20 dBm"
    r = SL.RadioPlan("5", 36, 80, 30.0, 36, 80, limit_dbm=27.0)
    assert SL._limit_text(r) == "5 GHz EIRP 30 dBm > 27 dBm (Israel)"
    sec = SL.hover_section(SL.ApPlan("A", True, [r]))
    assert [x.text for x in sec.rows] == ["5 GHz", "Over the limit"] and sec.rows[1].tone == "warn"


def test_find_ap_never_returns_another_nodes_or_a_hand_drawn_access_point():
    s = empty_site()
    SL.sync(s, [A1])
    s.aps[0].name = "AP-Lobby"
    s.add_ap("AP-Front")                                                   # drawn
    assert SL.find_ap(s, "cml:n1", "whatever") is s.aps[0]
    assert SL.find_ap(s, "cml:k2", "AP-Lobby") is None                     # another node's access point
    assert SL.find_ap(s, "cml:k3", "AP-Front") is None                     # hand-drawn
    legacy = s.add_ap("AP-Old", from_lab=True)
    assert SL.find_ap(s, "cml:k4", "AP-Old") is legacy                     # not synced since ids came


def test_live_sync_only_for_the_open_window_of_this_lab_and_only_on_change():
    from labdesk_app.ui.main_window import MainWindow
    calls = []
    win = SimpleNamespace(isVisible=lambda: True, lab_id="lab-1", sync_lab_aps=calls.append)
    host = SimpleNamespace(_site_win=win, log=lambda *a, **k: None, _update_plan_marks=lambda d: None)
    host._site_lab_aps = lambda nodes: MainWindow._site_lab_aps(host, nodes)
    ap = lambda k, l: SimpleNamespace(key=k, label=l, dtype=SimpleNamespace(key="ap"))
    data = SimpleNamespace(lab_id="lab-1", nodes=[ap("cml:n1", "AP-Lobby")])
    MainWindow._sync_open_site(host, data)
    MainWindow._sync_open_site(host, data)                                 # unchanged: not again
    assert calls == [[A1]]
    MainWindow._sync_open_site(host, SimpleNamespace(lab_id="lab-1", nodes=[ap("cml:n1", "AP-Hall")]))
    assert calls[-1] == [SL.LabAp("cml:n1", "AP-Hall")] and len(calls) == 2
    MainWindow._sync_open_site(host, SimpleNamespace(lab_id="lab-2", nodes=[]))   # another lab's view
    win.isVisible = lambda: False
    MainWindow._sync_open_site(host, SimpleNamespace(lab_id="lab-1", nodes=[]))   # window closed
    assert len(calls) == 2


# ------------------------------------------------------------------ D: the site -> the lab (asked each time)
def test_node_labels_are_names_cml_allows_and_unique():
    assert SL.node_label("AP1", set()) == "AP1"
    assert SL.node_label("Living room AP", set()) == "Living-room-AP"
    assert SL.node_label("  --Hall/1  ", set()) == "Hall-1"
    assert SL.node_label("???", set()) == "AP"
    assert SL.node_label("AP1", {"AP1", "AP1-2"}) == "AP1-3"
    assert len(SL.node_label("x" * 90, set())) <= 63
    s = empty_site()
    a, b = s.add_ap("Hall"), s.add_ap("Hall")
    assert [l for _a, l in SL.plan_node_labels([a, b], {"R1"})] == ["Hall", "Hall-2"]


def test_planned_access_points_get_their_node_and_keep_place_and_radios():
    s = empty_site()
    SL.sync(s, [A1])                                                       # a site with node ids already
    drawn = s.add_ap("Living room AP", x=6.0, y=3.0)
    drawn.channel = 44
    nb = s.add_ap("Neighbour", neighbour=True)
    assert SL.planned_without_node(s) == [drawn]                           # never a neighbour's, never a linked one
    pairs = SL.plan_node_labels(SL.planned_without_node(s), {"AP-Lobby"})
    SL.mark_for_nodes(pairs)
    assert drawn.name == "Living-room-AP" and drawn.extra[SL.UNLINKED] == SL.PLANNED
    SL.sync(s, [A1, SL.LabAp("cml:n9", "Living-room-AP")])                 # the node arrived
    assert drawn.from_lab and drawn.extra[SL.NODE_ID] == "cml:n9" and SL.UNLINKED not in drawn.extra
    assert (drawn.x, drawn.y, drawn.channel) == (6.0, 3.0, 44) and len(s.aps) == 3 and not nb.from_lab


def test_warn_text_for_the_canvas_mark():
    ok = SL.ApPlan("A", True, [SL.RadioPlan("5", 36, 80, 20.0)])
    assert SL.warn_text(ok) is None and SL.warn_text(False) is None and SL.warn_text(None) is None
    assert SL.warn_text(SL.ApPlan("A", True, [SL.RadioPlan("5", 36, 80, 30.0, limit_dbm=27.0)])).startswith(
        "Wi-Fi plan: 5 GHz EIRP 30 dBm")
    assert SL.warn_text(SL.ApPlan("A", True, [], ["x overlaps y", "z"])) == "Wi-Fi plan: x overlaps y (+1 more)"
    assert SL.warn_text(SL.ApPlan("A", False, [], ["x"])) is None           # switched off: nothing to warn about


class _Runner:
    def __init__(self):
        self.calls = []

    def submit(self, fn, *args, on_done=None, on_error=None):
        self.calls.append((fn, args, on_done, on_error))


def _host(tmp_path, nodes, site=None):
    from PySide6.QtCore import QRectF
    state = config.State(tmp_path / "state.json")
    if site is not None:
        state.lab("lab-1")["site"] = site.to_dict()
    added, deleted = [], []
    ctl = SimpleNamespace(lab_id="lab-1", state=state, add_device=lambda *a: added.append(a),
                          delete=lambda k: deleted.append(k))
    logs = []
    host = SimpleNamespace(ctl=ctl, view_data=SimpleNamespace(nodes=nodes), _site_win=None, runner=_Runner(),
                           scene=SimpleNamespace(itemsBoundingRect=lambda: QRectF(0, 0, 400, 300)),
                           log=lambda *a, **k: logs.append(a), poll=lambda: None,
                           on_error=lambda *a: (lambda e: logs.append(("error", e))))
    return host, state


def test_add_site_aps_to_lab_asks_first_and_then_makes_placeholder_ap_nodes(app, tmp_path, monkeypatch):
    from labdesk_app.ui import main_window as MW
    s = empty_site()
    SL.sync(s, [A1])
    s.add_ap("Kitchen AP", x=4.0, y=2.0)
    host, state = _host(tmp_path, [SimpleNamespace(key="cml:n1", label="AP-Lobby", dtype=SimpleNamespace(key="ap"))], s)
    asked = []
    monkeypatch.setattr(MW, "confirm", lambda *a, **k: asked.append(a[2]) or False)
    MW.MainWindow.add_site_aps_to_lab(host)                                 # declined: nothing happens
    assert asked == ["Add 1 access point node to the lab: Kitchen-AP?"] and host.runner.calls == []
    assert state.lab("lab-1")["site"]["aps"][1]["name"] == "Kitchen AP"
    monkeypatch.setattr(MW, "confirm", lambda *a, **k: True)
    MW.MainWindow.add_site_aps_to_lab(host)
    (fn, args, _done, _err), = host.runner.calls
    assert args[0] == "ap" and args[3] == "Kitchen-AP" and args[2] > 300     # below the drawing
    saved = state.lab("lab-1")["site"]["aps"][1]
    assert saved["name"] == "Kitchen-AP" and saved[SL.UNLINKED] == SL.PLANNED and saved["x"] == 4.0


def test_add_site_aps_to_lab_without_a_site_or_with_nothing_to_add_only_says_so(app, tmp_path, monkeypatch):
    from labdesk_app.ui import main_window as MW
    said = []
    monkeypatch.setattr(MW, "info", lambda _p, _t, text: said.append(text))
    monkeypatch.setattr(MW, "confirm", lambda *a, **k: pytest.fail("must not ask"))
    host, _ = _host(tmp_path, [])
    MW.MainWindow.add_site_aps_to_lab(host)
    s = empty_site()
    SL.sync(s, [A1])
    host2, _ = _host(tmp_path / "b", [], s)
    MW.MainWindow.add_site_aps_to_lab(host2)
    assert "no 3D site yet" in said[0] and "already has a node" in said[1] and not host.runner.calls


def test_deleting_a_linked_ap_in_the_site_asks_and_deletes_its_node(app, tmp_path, monkeypatch):
    from labdesk_app.ui import main_window as MW
    host, _ = _host(tmp_path, [])
    s = empty_site()
    SL.sync(s, [A1])
    drawn = s.add_ap("Mine")
    assert MW.MainWindow._site_ap_delete(host, drawn) is True and not host.runner.calls   # not a node: no question
    monkeypatch.setattr(MW, "confirm", lambda *a, **k: False)
    assert MW.MainWindow._site_ap_delete(host, s.aps[0]) is False and not host.runner.calls
    monkeypatch.setattr(MW, "confirm", lambda *a, **k: True)
    assert MW.MainWindow._site_ap_delete(host, s.aps[0]) is True
    (fn, args, done, _err), = host.runner.calls
    assert args == ("cml:n1",) and host._site_deleting == {"cml:n1"}
    nodes = [SimpleNamespace(key="cml:n1", label="AP-Lobby", dtype=SimpleNamespace(key="ap"))]
    assert MW.MainWindow._site_lab_aps(host, nodes) == []                   # the site does not re-add it meanwhile
    done(None)
    assert host._site_deleting == set()


def test_site_window_delete_hook_can_keep_the_access_point(app, tmp_path):
    from labdesk_app.ui.site3d import open_site_window
    win = open_site_window(config.State(tmp_path / "state.json"), "lab-1", "Demo", [A1, A2], gl=False)
    win.lab_ap_delete = lambda ap: False
    win.ap_list.setCurrentRow(0)
    win._del_ap()
    assert len(win.site.aps) == 2
    seen = []
    win.lab_ap_delete = lambda ap: seen.append(ap.name) or True
    win._del_ap()
    assert seen == ["AP-Lobby"] and [a.name for a in win.site.aps] == ["AP-Office"]
    win.close()


def test_canvas_mark_on_an_access_point_with_a_plan_problem(app):
    from PySide6.QtGui import QImage, QPainter
    from labdesk_app.catalog import BY_KEY
    from labdesk_app.ui.canvas import LabScene
    from labdesk_app.ui.graphics import NodeItem
    scene = LabScene()
    item = NodeItem("cml:n1", "AP-Lobby", BY_KEY["ap"])
    scene.addItem(item)

    def tips():
        img = QImage(600, 400, QImage.Format_ARGB32)
        p = QPainter(img)
        scene.render(p, source=item.sceneBoundingRect())
        p.end()
        return " ".join(t for _r, t in item._hits)
    assert "Wi-Fi plan" not in tips()
    item.plan_warn = "Wi-Fi plan: AP-Lobby & AP-Office overlap on channel 36"
    assert "Wi-Fi plan: AP-Lobby &amp; AP-Office overlap" in tips()


def test_a_copy_without_lab_keys_in_a_linked_site_is_unlinked_not_matched_by_name():
    s = empty_site()
    SL.sync(s, [A1, A2])
    copy = s.add_ap("AP-Office", from_lab=True, x=1.0)                     # duplicated: the planner drops lab_* keys
    office = s.aps[1]
    SL.sync(s, [A1, SL.LabAp("cml:n2", "AP-Office")])
    assert office.extra[SL.NODE_ID] == "cml:n2" and office.from_lab
    assert not copy.from_lab and SL.NODE_ID not in copy.extra and copy.name == "AP-Office (unlinked)"
