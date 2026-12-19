"""Item E: build a CML lab from a 3D Wi-Fi site (site_lab.py).  Stand-ins only: nothing reaches CML."""
import os
import sys
from types import SimpleNamespace

import pytest
import yaml

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PySide6.QtWidgets import QApplication  # noqa: E402

from labdesk_app import config, site_lab as SB, site_link as SL  # noqa: E402
from labdesk_app import wifi_site as ws  # noqa: E402
from labdesk_app.catalog import AP_TAG  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def site_with(names, **kw) -> ws.Site:
    s = ws.demo_site()
    s.aps = []
    for n in names:
        s.add_ap(n, **kw)
    return s


def check_topology(topo):
    """What CML's import needs: unique node ids/labels, every link end on an existing interface, each interface
    in at most one link, unmanaged switches within 8 ports.  Survives a YAML round trip."""
    topo = yaml.safe_load(yaml.safe_dump(topo))
    nodes = {n["id"]: n for n in topo["nodes"]}
    assert len(nodes) == len(topo["nodes"])
    labels = [n["label"] for n in topo["nodes"]]
    assert len(set(labels)) == len(labels)
    used = set()
    for l in topo["links"]:
        for n, i in ((l["n1"], l["i1"]), (l["n2"], l["i2"])):
            assert i in {x["id"] for x in nodes[n]["interfaces"]}, l
            assert (n, i) not in used, l
            used.add((n, i))
    for n in topo["nodes"]:
        if n["node_definition"] == "unmanaged_switch":
            assert len(n["interfaces"]) <= SB.SW_PORTS
    return topo


def test_a_small_site_makes_router_core_access_switch_and_one_ap_node_per_access_point():
    s = site_with(["AP1", "AP2", "Living room AP"])
    s.add_ap("Neighbour", neighbour=True)                                  # never in the lab
    plan = SB.build([("F1", s)], "Home Wi-Fi lab")
    topo = check_topology(plan.topology)
    defs = sorted(n["node_definition"] for n in topo["nodes"])
    assert defs.count("iosv") == 1 and len(topo["nodes"]) == 6 and len(topo["links"]) == 5
    aps = [n for n in topo["nodes"] if AP_TAG in (n.get("tags") or [])]
    assert sorted(n["label"] for n in aps) == ["AP1", "AP2", "Living-room-AP"]
    assert all(n["node_definition"] == "unmanaged_switch" for n in aps)
    assert plan.switches == ["SW-F1"] and [lbl for _f, _a, lbl in plan.ap_labels] == ["AP1", "AP2", "Living-room-AP"]
    assert topo["lab"]["title"] == "Home Wi-Fi lab" and topo["lab"]["version"] == "0.3.0"
    r = next(n for n in topo["nodes"] if n["node_definition"] == "iosv")
    cfg = r["configuration"]
    assert r["label"] == "R-CORE" and "hostname R-CORE" in cfg and "ip address 10.30.0.1 255.255.255.0" in cfg
    assert "ip dhcp pool WIFI" in cfg and cfg.rstrip().endswith("end") and cfg.count("\nend") == 1
    sw = next(n for n in topo["nodes"] if n["label"] == "SW-F1")
    ap_ys = [n["y"] for n in aps]
    assert r["y"] < sw["y"] < min(ap_ys)                                   # core on top, access points below
    assert all(len(n["interfaces"]) == 2 for n in aps)                     # uplink + a port for a test client
    assert sum(n["x"] for n in aps) / 3 == pytest.approx(sw["x"])          # centred under their switch
    assert all("floor-F1" in n["tags"] for n in aps) and "floor-F1" in sw["tags"]
    assert [a["tag"] for a in topo["smart_annotations"]] == ["floor-F1"]
    assert topo["smart_annotations"][0]["label"] == "Floor F1"


def test_a_single_access_point_sits_right_under_its_switch():
    topo = SB.build([("F1", site_with(["Solo"]))], "x").topology
    by = {n["label"]: n for n in topo["nodes"]}
    assert by["Solo"]["x"] == by["SW-F1"]["x"]


def test_many_access_points_split_access_switches_and_chain_core_switches():
    s = site_with([f"AP{k}" for k in range(1, 51)])
    plan = SB.build([("F1", s)], "Big")
    topo = check_topology(plan.topology)
    assert plan.switches == ["SW-F1", "SW-F1-2", "SW-F1-3"]                # 24-port switches: 23 access points each
    cores = [n for n in topo["nodes"] if n["label"].startswith("CORE-SW")]
    assert len(cores) == 1
    assert len(plan.ap_labels) == 50 and len([n for n in topo["nodes"] if AP_TAG in (n.get("tags") or [])]) == 50


def test_two_floors_and_apartments_get_their_own_access_switches():
    f1 = site_with(["A", "B"])
    f2 = site_with(["C", "D", "E"])
    f2.aps[0].unit = "Apt 3"                                              # the planner's attribute (slice)
    f2.aps[1].extra["unit"] = "Apt 4"                                     # or kept in extra; E: shared areas
    plan = SB.build([("F1", f1), ("F2", f2)], "House")
    topo = check_topology(plan.topology)
    assert plan.switches == ["SW-F1", "SW-F2-Apt-3", "SW-F2-Apt-4", "SW-F2-shared"]
    assert plan.summary[1] == "SW-F2-Apt-3 (F2, apartment Apt 3): C"
    assert plan.summary[3] == "SW-F2-shared (F2, shared areas): E"
    by = {n["label"]: n for n in topo["nodes"]}
    assert by["SW-F1"]["x"] < by["SW-F2-Apt-3"]["x"] < by["SW-F2-shared"]["x"]    # floors side by side
    assert max(by[l]["x"] for l in ("A", "B")) < min(by[l]["x"] for l in ("C", "D", "E"))
    assert [a["tag"] for a in topo["smart_annotations"]] == ["floor-F1", "floor-F2"]
    assert {(f, lbl) for f, _a, lbl in plan.ap_labels} == {(0, "A"), (0, "B"), (1, "C"), (1, "D"), (1, "E")}


def test_names_never_clash_with_each_other_or_the_infrastructure():
    plan = SB.build([("F1", site_with(["R-CORE", "SW-F1", "AP", "AP"]))], "x")
    check_topology(plan.topology)
    assert [lbl for _f, _a, lbl in plan.ap_labels] == ["R-CORE-AP", "SW-F1-AP", "AP", "AP-2"]


def test_no_access_points_of_yours_is_an_error_before_anything_is_made():
    s = site_with([])
    s.add_ap("N", neighbour=True)
    with pytest.raises(ValueError, match="no access points"):
        SB.build([("F1", s)], "x")


def test_the_new_labs_site_is_a_linked_copy():
    s = site_with(["AP1", "Hall AP"])
    s.aps[0].x, s.aps[0].channel = 3.25, 44
    s.aps[1].extra[SL.UNLINKED] = "old"
    plan = SB.build([("F1", s)], "x")
    new = SB.linked_site(s, plan, {"AP1": "id-1", "Hall-AP": "id-2"})
    assert [(a.name, a.from_lab, a.extra.get(SL.NODE_ID)) for a in new.aps] == [
        ("AP1", True, "cml:id-1"), ("Hall-AP", True, "cml:id-2")]
    assert (new.aps[0].x, new.aps[0].channel) == (3.25, 44) and SL.UNLINKED not in new.aps[1].extra
    assert s.aps[1].name == "Hall AP" and not s.aps[0].from_lab           # the source site is not touched
    partial = SB.linked_site(s, plan, {"AP1": "id-1"})                    # Hall-AP was made but not read back
    hall = partial.aps[1]
    assert not hall.from_lab and SL.NODE_ID not in hall.extra and hall.extra[SL.UNLINKED] == "Hall-AP"
    hall.x = 9.5
    SL.sync(partial, [SL.LabAp("cml:id-1", "AP1"), SL.LabAp("cml:id-2", "Hall-AP")])
    assert hall.from_lab and hall.extra[SL.NODE_ID] == "cml:id-2" and hall.x == 9.5 and len(partial.aps) == 2
    # and site_link sees exactly that: the plan of each node is found by id
    back = ws.Site.from_dict(new.to_dict())
    assert SL.find_ap(back, "cml:id-2", "whatever").name == "Hall-AP"


def test_lab_titles_cml_allows():
    assert SB.lab_title_for("Tel Aviv flat #3 (2nd floor)") == "Tel Aviv flat 3 (2nd floor) Wi-Fi lab"
    assert SB.lab_title_for("") == "Wi-Fi lab" and SB.lab_title_for(None) == "Wi-Fi lab"
    assert len(SB.lab_title_for("x" * 200)) <= 64
    from labdesk_app import validate
    validate.lab_title(SB.lab_title_for("שלום office"))                    # Hebrew dropped, still valid


def test_controller_imports_opens_and_returns_node_ids():
    from labdesk_app.controller import LabController as Controller
    calls = []
    client = SimpleNamespace(
        import_topology=lambda topo, title: calls.append(("import", title)) or "lab-9",
        nodes=lambda lab_id: [{"id": "a", "label": "AP1"}, {"id": "b", "label": "R-CORE"}, {"label": "x"}])
    ctl = SimpleNamespace(client=client, open_lab=lambda lab_id: calls.append(("open", lab_id)))
    assert Controller.build_lab_from_site(ctl, {"nodes": []}, "T") == ("lab-9", {"AP1": "a", "R-CORE": "b"})
    assert calls == [("import", "T"), ("open", "lab-9")]
    calls.clear()

    def broken(_lab_id):
        raise RuntimeError("timeout")
    client.nodes = broken                                                  # imported, but the read failed
    assert Controller.build_lab_from_site(ctl, {"nodes": []}, "T") == ("lab-9", {})
    assert calls == [("import", "T"), ("open", "lab-9")]


def test_build_lab_action_asks_first_then_links_the_new_labs_site(app, tmp_path, monkeypatch):
    from labdesk_app.ui import main_window as MW
    state = config.State(tmp_path / "state.json")
    s = site_with(["AP1", "AP2"])
    s.meta = {"title": "Office"}
    state.data["site"] = s.to_dict()                                       # the stand-alone site (no lab open)
    submitted, opened, logs = [], [], []
    host = SimpleNamespace(ctl=SimpleNamespace(lab_id=None, state=state, build_lab_from_site=object()),
                           view_data=None, _site_win=None, log=lambda *a, **k: logs.append(a),
                           runner=SimpleNamespace(submit=lambda fn, *a, **k: submitted.append((a, k))),
                           on_error=lambda *a: None, _lab_opened=lambda: opened.append(1))
    asked = []
    monkeypatch.setattr(MW, "confirm", lambda *a, **k: asked.append((a[2], k.get("detail"))) or False)
    MW.MainWindow.build_lab_from_site(host)
    assert asked[0][0] == "Create the new lab “Office Wi-Fi lab” with 2 access points and 1 access switch?"
    assert "SW-F1 (F1): AP1, AP2" in asked[0][1] and not submitted
    monkeypatch.setattr(MW, "confirm", lambda *a, **k: True)
    MW.MainWindow.build_lab_from_site(host)
    (args, kw), = submitted
    topo, title = args
    assert title == "Office Wi-Fi lab" and len(topo["nodes"]) == 5
    kw["on_done"](("lab-new", {"AP1": "n1", "AP2": "n2"}))
    saved = state.lab("lab-new")["site"]["aps"]
    assert [(a["name"], a[SL.NODE_ID]) for a in saved] == [("AP1", "cml:n1"), ("AP2", "cml:n2")]
    assert opened == [1] and "site" in state.data and not state.data["site"]["aps"][0].get(SL.NODE_ID)


def test_build_lab_action_without_a_site_only_says_so(app, tmp_path, monkeypatch):
    from labdesk_app.ui import main_window as MW
    said = []
    monkeypatch.setattr(MW, "info", lambda _p, _t, text: said.append(text))
    monkeypatch.setattr(MW, "confirm", lambda *a, **k: pytest.fail("must not ask"))
    host = SimpleNamespace(ctl=SimpleNamespace(lab_id=None, state=config.State(tmp_path / "s.json")),
                           view_data=None, _site_win=None)
    MW.MainWindow.build_lab_from_site(host)
    assert "no 3D site yet" in said[0]


def test_build_lab_from_the_open_planner_uses_what_was_confirmed_and_closes_that_window(app, tmp_path, monkeypatch):
    from labdesk_app.ui import main_window as MW
    state = config.State(tmp_path / "state.json")
    live = site_with(["AP1"])
    closed = []
    win = SimpleNamespace(isVisible=lambda: True, lab_id="lab-1", site=live, flush=lambda: None,
                          ui_state=lambda: {"cam": 1}, close=lambda: closed.append(1))
    submitted = []
    host = SimpleNamespace(ctl=SimpleNamespace(lab_id="lab-1", state=state, build_lab_from_site=object()),
                           view_data=SimpleNamespace(title="Lab one"), _site_win=win, log=lambda *a, **k: None,
                           runner=SimpleNamespace(submit=lambda fn, *a, **k: submitted.append((a, k))),
                           on_error=lambda *a: None, _lab_opened=lambda: None)
    monkeypatch.setattr(MW, "confirm", lambda *a, **k: True)
    MW.MainWindow.build_lab_from_site(host)
    live.add_ap("Added while importing")                                   # the planner is still open meanwhile
    (args, kw), = submitted
    assert args[1] == "Lab one Wi-Fi lab"
    kw["on_done"](("lab-2", {"AP1": "n1"}))
    st = state.lab("lab-2")
    assert [a["name"] for a in st["site"]["aps"]] == ["AP1"] and st["site_ui"] == {"cam": 1}
    assert closed == [1] and host._site_win is None
