"""MS-1: a lab from a plan export with live client nodes.  A hand-written export fixture and a mocked CML
client only - nothing reaches CML."""
import copy
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PySide6.QtWidgets import QApplication  # noqa: E402

from labdesk_app import config, plan_lab as PL, site_lab as SB, site_link as SL  # noqa: E402
from labdesk_app import wifi_site as ws  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "plan_export" / "v1_home.json"


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def doc():
    return json.loads(FIX.read_text())


def home_site() -> ws.Site:
    s = ws.demo_site()
    s.aps = []
    s.add_ap("AP-Living")
    s.add_ap("AP-Office")
    return s


def test_load_keeps_everything_and_reads_the_clients():
    e = PL.load_export(FIX)
    assert e.token == "plan-7f3a9c" and e.scenario == "evening, doors closed" and e.site == "Demo flat"
    assert [c.spot_id for c in e.clients] == ["s1", "s2", "s3", "s4"]
    assert e.raw["future_key"] == {"kept": True} and e.clients[1].raw["extra_client_key"] == 1
    assert e.clients[1].latency_ms == 4 and e.clients[0].latency_ms is None and e.clients[2].connect is False
    assert sorted(e.clients_by_ap()) == ["AP-Gone", "AP-Living", "AP-Office"]
    assert PL.load_export(json.dumps(doc())).token == "plan-7f3a9c"           # JSON text works too


@pytest.mark.parametrize("change, words", [
    ({"format": "something-else"}, "not a LabDesk plan export"),
    ({"version": 2}, "not supported .*update LabDesk"),
    ({"version": "2.0"}, "not supported"),
    ({"version": 0}, "not supported"),
    ({"token": ""}, "no token"),
])
def test_unknown_files_and_major_versions_are_refused(change, words):
    d = doc()
    d.update(change)
    with pytest.raises(PL.ExportError, match=words):
        PL.load_export(d)


def test_minor_versions_are_read():
    d = doc()
    d["version"] = "1.3"
    assert PL.load_export(d).token == "plan-7f3a9c"


@pytest.mark.parametrize("field_, value, words", [
    ("verdict", "great", "verdict"), ("connect", "yes", "connect"), ("down_kbps_lo", "fast", "number"),
    ("loss_pct", 150, "out of range"), ("spot_id", "", "spot_id"),
])
def test_bad_clients_are_refused_with_a_reason(field_, value, words):
    d = doc()
    d["clients"][0][field_] = value
    with pytest.raises(PL.ExportError, match=words):
        PL.load_export(d)


def test_conditions_never_come_out_better_than_the_model():
    e = PL.load_export(FIX)
    s1, s2, s3, _s4 = e.clients
    assert PL.condition_for(s1) == {"bandwidth": 80000, "loss": 0.5}      # the lower of down / up
    assert PL.condition_for(s2) == {"bandwidth": 250000, "loss": 0.0, "latency": 4, "jitter": 2}
    assert PL.condition_for(s3) is None                                    # connect: false - stays disconnected
    assert PL.condition_label(s1, e) == "emulated from model ±4 dB, scenario evening, doors closed"
    s1.label = "±4 dB"
    assert PL.condition_label(s1, e) == "emulated from model (±4 dB), scenario evening, doors closed"


def test_a_stale_export_is_refused():
    e = PL.load_export(FIX)
    assert PL.check_fresh(e, "plan-7f3a9c") is True
    assert PL.check_fresh(e, None) is False                                # cannot check: says so, does not pass
    with pytest.raises(PL.ExportError, match="stale"):
        PL.check_fresh(e, "plan-redone")


def test_the_topology_has_a_client_node_per_spot_cabled_only_when_connected():
    e = PL.load_export(FIX)
    s = home_site()
    by_ap = {ap: cl for ap, cl in e.clients_by_ap().items() if ap in {a.name for a in s.aps}}
    plan = SB.build([("F1", s)], "Home", clients=by_ap)
    topo = plan.topology
    nodes = {n["id"]: n for n in topo["nodes"]}
    by_label = {n["label"]: n for n in topo["nodes"]}
    alp = [n for n in topo["nodes"] if n["node_definition"] == "alpine"]
    assert sorted(n["label"] for n in alp) == ["C-s1-phone", "C-s2-laptop", "C-s3-tv"]
    assert all(SB.CLIENT_TAG in n["tags"] for n in alp) and "udhcpc -i eth0" in alp[0]["configuration"]
    cabled = {nodes[l["n2"]]["label"] for l in topo["links"] if nodes[l["n2"]]["node_definition"] == "alpine"}
    assert cabled == {"C-s1-phone", "C-s2-laptop"}                         # the tv is not connected in the plan
    assert len(by_label["AP-Living"]["interfaces"]) == 2                   # uplink + the cabled phone
    used = set()
    for l in topo["links"]:
        for n, i in ((l["n1"], l["i1"]), (l["n2"], l["i2"])):
            assert i in {x["id"] for x in nodes[n]["interfaces"]} and (n, i) not in used
            used.add((n, i))
    assert [(c.spot_id, lbl, ap, cab) for c, lbl, ap, cab in plan.clients] == [
        ("s1", "C-s1-phone", "AP-Living", True), ("s3", "C-s3-tv", "AP-Living", False),
        ("s2", "C-s2-laptop", "AP-Office", True)]
    assert by_label["C-s1-phone"]["y"] > by_label["AP-Living"]["y"]


class FakeCML:
    def __init__(self, fail=()):
        self.sent, self.fail = [], set(fail)

    def import_topology(self, topo, title):
        self.topo = topo
        return "lab-x"

    def nodes(self, lab_id):
        return [{"id": f"id-{n['id']}", "label": n["label"]} for n in self.topo["nodes"]]

    def links(self, lab_id):
        return [{"id": f"L{l['id']}", "node_a": f"id-{l['n1']}", "node_b": f"id-{l['n2']}"} for l in self.topo["links"]]

    def set_link_condition(self, lab_id, link_id, body):
        if link_id in self.fail:
            raise RuntimeError("CML said no")
        self.sent.append((lab_id, link_id, dict(body)))


def test_controller_sends_exactly_the_exports_values_to_each_client_link():
    from labdesk_app.controller import LabController
    e = PL.load_export(FIX)
    s = home_site()
    plan = SB.build([("F1", s)], "Home", clients={k: v for k, v in e.clients_by_ap().items() if k != "AP-Gone"})
    conds = [(ap, cl, PL.condition_for(spec)) for spec, cl, ap, cab in plan.clients if cab]
    cml = FakeCML()
    opened = []
    ctl = SimpleNamespace(client=cml, open_lab=opened.append)
    lab_id, ids, applied = LabController.build_plan_lab(ctl, plan.topology, "Home", conds)
    assert lab_id == "lab-x" and opened == ["lab-x"]
    sent = [body for _lab, _lid, body in cml.sent]
    assert sent == [{"bandwidth": 80000, "loss": 0.5}, {"bandwidth": 250000, "loss": 0.0, "latency": 4, "jitter": 2}]
    assert all(r["ok"] and r["link"].startswith("cml:L") for r in applied.values())
    # the link conditioned is the one between the AP node and its client node
    topo = plan.topology
    by_id = {n["id"]: n["label"] for n in topo["nodes"]}
    lmap = {f"L{l['id']}": {by_id[l["n1"]], by_id[l["n2"]]} for l in topo["links"]}
    assert [lmap[lid] for _lab, lid, _b in cml.sent] == [{"AP-Living", "C-s1-phone"}, {"AP-Office", "C-s2-laptop"}]


def test_controller_reports_a_condition_cml_refused_and_keeps_going():
    from labdesk_app.controller import LabController
    e = PL.load_export(FIX)
    plan = SB.build([("F1", home_site())], "Home", clients={k: v for k, v in e.clients_by_ap().items()
                                                            if k != "AP-Gone"})
    conds = [(ap, cl, PL.condition_for(spec)) for spec, cl, ap, cab in plan.clients if cab]
    cml = FakeCML()
    first = None

    def import_and_pick(topo, title):
        nonlocal first
        cml.topo = topo
        by = {n["label"]: n["id"] for n in topo["nodes"]}
        first = next(f"L{l['id']}" for l in topo["links"] if {l["n1"], l["n2"]} == {by["AP-Living"], by["C-s1-phone"]})
        cml.fail = {first}
        return "lab-x"
    cml.import_topology = import_and_pick
    _lab, _ids, applied = LabController.build_plan_lab(SimpleNamespace(client=cml, open_lab=lambda _i: None),
                                                      plan.topology, "Home", conds)
    assert applied["C-s1-phone"]["ok"] is False and "CML said no" in applied["C-s1-phone"]["error"]
    assert applied["C-s2-laptop"]["ok"] is True and len(cml.sent) == 1


def _host(tmp_path, site):
    state = config.State(tmp_path / "state.json")
    state.data["site"] = site.to_dict()
    submitted = []
    host = SimpleNamespace(ctl=SimpleNamespace(lab_id=None, state=state, build_plan_lab=object()), view_data=None,
                           _site_win=None, log=lambda *a, **k: None, on_error=lambda *a: None,
                           runner=SimpleNamespace(submit=lambda fn, *a, **k: submitted.append((a, k))),
                           _lab_opened=lambda: None)
    from labdesk_app.ui.main_window import MainWindow
    host._site_for_build = lambda: MainWindow._site_for_build(host)
    return host, state, submitted


def test_ui_asks_first_says_what_it_is_and_records_the_labels(app, tmp_path, monkeypatch):
    from labdesk_app.ui import main_window as MW
    host, state, submitted = _host(tmp_path, home_site())
    monkeypatch.setattr(PL, "current_token", lambda site: "plan-7f3a9c")
    asked = []
    monkeypatch.setattr(MW, "confirm", lambda *a, **k: asked.append((a[2], k["detail"])) or False)
    MW.MainWindow.build_lab_from_plan_export(host, str(FIX))
    text, detail = asked[0]
    assert text == "Create the new lab “Demo flat Wi-Fi lab” with 2 access points and 3 clients?" and not submitted
    assert detail.startswith(PL.RF_NOTE) and "C-s1-phone: 80 Mbit/s, loss 0.5 %" in detail
    assert "Not connected in the plan (no cable): C-s3-tv" in detail and "AP is not" not in detail
    assert "their access point is not in this 3D site: s4" in detail and "Check:" not in detail
    assert "CML limits both directions alike" in detail
    monkeypatch.setattr(MW, "confirm", lambda *a, **k: True)
    MW.MainWindow.build_lab_from_plan_export(host, str(FIX))
    (args, kw), = submitted
    topo, title, conds = args
    assert [c[2] for c in conds] == [{"bandwidth": 80000, "loss": 0.5},
                                     {"bandwidth": 250000, "loss": 0.0, "latency": 4, "jitter": 2}]
    kw["on_done"](("lab-n", {"AP-Living": "a", "AP-Office": "b"},
                   {"C-s1-phone": {"link": "cml:L1", "ok": True}, "C-s2-laptop": {"link": "cml:L2", "ok": False,
                                                                                  "error": "x"}}))
    rec = state.lab("lab-n")["plan_export"]
    assert rec["token"] == "plan-7f3a9c" and rec["note"] == PL.RF_NOTE and list(rec["links"]) == ["cml:L1"]
    assert rec["links"]["cml:L1"]["label"] == "emulated from model ±4 dB, scenario evening, doors closed"
    assert [a[SL.NODE_ID] for a in state.lab("lab-n")["site"]["aps"]] == ["cml:a", "cml:b"]
    host.ctl.lab_id = "lab-n"
    assert MW.MainWindow.plan_link_note(host, "cml:L1") == (
        "emulated from model ±4 dB, scenario evening, doors closed · " + PL.RF_NOTE)
    assert MW.MainWindow.plan_link_note(host, "cml:L9") is None


def test_ui_refuses_a_stale_export_and_says_when_freshness_cannot_be_checked(app, tmp_path, monkeypatch):
    from labdesk_app.ui import main_window as MW
    host, _state, submitted = _host(tmp_path, home_site())
    said, asked = [], []
    monkeypatch.setattr(MW, "info", lambda _p, _t, text: said.append(text))
    monkeypatch.setattr(MW, "confirm", lambda *a, **k: asked.append(k["detail"]) or False)
    monkeypatch.setattr(PL, "current_token", lambda site: "plan-redone")
    MW.MainWindow.build_lab_from_plan_export(host, str(FIX))
    assert "stale" in said[0] and not asked and not submitted
    monkeypatch.setattr(PL, "current_token", lambda site: None)            # no planner token: asked explicitly
    texts = []
    monkeypatch.setattr(MW, "confirm", lambda *a, **k: texts.append((a[2], a[3])) or False)
    MW.MainWindow.build_lab_from_plan_export(host, str(FIX))
    assert texts == [("LabDesk cannot check that this export matches the plan as it is now.", "Use anyway")]
    assert not submitted
    bad = tmp_path / "bad.json"
    d = doc()
    d["version"] = 3
    bad.write_text(json.dumps(d))
    MW.MainWindow.build_lab_from_plan_export(host, str(bad))
    assert "not supported" in said[-1]


def test_bad_wifi_preset_is_still_there():
    from labdesk_app.telemetry import LINK_CONDITION_PRESETS
    assert LINK_CONDITION_PRESETS["Bad Wi-Fi"] == {"latency": 30, "jitter": 40, "loss": 3, "reorder_prob": 1}


def test_condition_bodies_pass_cml_validation():
    from labdesk_app.cml_api import link_condition_body
    e = PL.load_export(FIX)
    for c in e.clients:
        b = PL.condition_for(c)
        if b is not None:
            assert link_condition_body(copy.deepcopy(b)) == {**b, "enabled": True}


def test_values_beyond_what_cml_takes_are_capped_down_or_refused():
    d = doc()
    d["clients"][0].update(down_kbps_lo=40_000_000, up_kbps_lo=30_000_000)
    e = PL.load_export(d)
    assert PL.condition_for(e.clients[0])["bandwidth"] == PL.MAX_KBPS                # never better than modelled
    assert any("10 Gbit/s" in w for w in PL.warnings(e))
    d = doc()
    d["clients"][1]["latency_ms"] = 20_000
    with pytest.raises(PL.ExportError, match="out of range"):
        PL.load_export(d)
    d = doc()
    d["clients"][0]["loss_pct"] = 0.12345
    assert PL.condition_for(PL.load_export(d).clients[0])["loss"] == 0.12345         # sent as exported


def test_connected_spots_modelled_without_service_are_pointed_out():
    d = doc()
    d["clients"][0].update(verdict="none")
    assert any(w.startswith("s1: connected in the plan but modelled with no service") for w in
               PL.warnings(PL.load_export(d)))
    assert PL.warnings(PL.load_export(doc())) == []


def test_ports_count_cabled_clients_only_and_too_many_are_refused():
    e = PL.load_export(FIX)
    s = home_site()
    plan = SB.build([("F1", s)], "x", clients={"AP-Living": e.clients_by_ap()["AP-Living"]})
    by = {n["label"]: n for n in plan.topology["nodes"]}
    assert len(by["AP-Living"]["interfaces"]) == 2                                # uplink + the phone (tv uncabled)
    many = [PL.PlanClient(f"s{k}", "phone", "AP-Living", "5", 1000, 1000, 0, None, None, "pass", True, "m")
            for k in range(32)]
    with pytest.raises(ValueError, match="at most 31"):
        SB.build([("F1", s)], "x", clients={"AP-Living": many})


def test_an_ap_name_used_twice_in_the_site_gets_its_clients_once():
    s = home_site()
    s.add_ap("AP-Living")
    e = PL.load_export(FIX)
    plan = SB.build([("F1", s)], "x", clients={"AP-Living": e.clients_by_ap()["AP-Living"]})
    assert [lbl for _c, lbl, _a, _cab in plan.clients] == ["C-s1-phone", "C-s3-tv"]


def test_an_export_for_another_site_is_pointed_out(app, tmp_path, monkeypatch):
    from labdesk_app.ui import main_window as MW
    s = home_site()
    s.meta = {"title": "Other flat"}
    host, _state, _sub = _host(tmp_path, s)
    monkeypatch.setattr(PL, "current_token", lambda site: "plan-7f3a9c")
    asked = []
    monkeypatch.setattr(MW, "confirm", lambda *a, **k: asked.append(k["detail"]) or False)
    MW.MainWindow.build_lab_from_plan_export(host, str(FIX))
    assert "the export is for the site “Demo flat”, the 3D site open is “Other flat”" in asked[0]
