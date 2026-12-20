"""Configuration templates (labdesk_app.cfg_templates): pure rendering, no devices."""
from types import SimpleNamespace as NS

import pytest

from labdesk_app import cfg_templates as T
from labdesk_app.cfg_templates import CISCO, JUNIPER, Iface, Router, Wire, render


def lab():
    r1 = Router("r1", "R1", CISCO, [Iface("GigabitEthernet0/0", "Gi0/0", "10.0.12.1", 30),
                                    Iface("GigabitEthernet0/1", "Gi0/1", "10.0.13.1", 30),
                                    Iface("Loopback0", "Lo0", "1.1.1.1", 32)], "1.1.1.1", igp=True)
    r2 = Router("r2", "R2", CISCO, [Iface("GigabitEthernet0/0", "Gi0/0", "10.0.12.2", 30),
                                    Iface("Loopback0", "Lo0", "2.2.2.2", 32)], "2.2.2.2", igp=True)
    r3 = Router("r3", "R3", CISCO, [Iface("GigabitEthernet0/1", "Gi0/1", "10.0.13.2", 30),
                                    Iface("Loopback0", "Lo0", "3.3.3.3", 32)], "3.3.3.3", igp=True,
                config="interface Tunnel100\n ip address 172.16.0.3 255.255.255.0\nip sla 10\n icmp-echo 1.1.1.1\n")
    r5 = Router("r5", "R5", CISCO, [Iface("GigabitEthernet0/3", "Gi0/3", "10.0.56.1", 30),
                                    Iface("Loopback0", "Lo0", "5.5.5.5", 32)], "5.5.5.5")
    r6 = Router("r6", "R6", JUNIPER, [Iface("ge-0/0/0.0", "ge-0/0/0.0", "10.0.56.2", 30),
                                      Iface("lo0.0", "lo0.0", "6.6.6.6", 32)], "6.6.6.6")
    wires = [Wire("r1", "GigabitEthernet0/0", "r2", "GigabitEthernet0/0"),
             Wire("r1", "Gi0/1", "r3", "Gi0/1"),
             Wire("r5", "Gi0/3", "r6", "ge-0/0/0.0")]
    return [r1, r2, r3, r5, r6], wires


def plan(res, key):
    return next(p for p in res.plans if p.key == key)


# ---------------------------------------------------------------------------------------------- BGP

def test_ibgp_full_mesh_over_loopbacks():
    routers, wires = lab()
    res = render("bgp", {"routers": ["r1", "r2", "r3"], "asn": "65010", "mode": "ibgp"}, routers, wires)
    assert res.ok, res.errors
    p1 = plan(res, "r1")
    assert p1.lines[0] == "router bgp 65010"
    assert " neighbor 2.2.2.2 remote-as 65010" in p1.lines
    assert " neighbor 3.3.3.3 update-source Loopback0" in p1.lines
    assert " network 1.1.1.1 mask 255.255.255.255" in p1.lines
    assert " bgp router-id 1.1.1.1" in p1.lines
    assert p1.undo == ["no router bgp 65010"]           # LabDesk created the process: remove all of it
    assert len(res.plans) == 3


def test_ebgp_per_router_as_over_cables():
    routers, wires = lab()
    res = render("bgp", {"routers": ["r1", "r2", "r3"], "asn": 65100, "mode": "ebgp"}, routers, wires)
    assert res.ok, res.errors
    p1, p2, p3 = (plan(res, k) for k in ("r1", "r2", "r3"))
    assert p1.lines[0] == "router bgp 65100" and p2.lines[0] == "router bgp 65101"
    assert " neighbor 10.0.12.2 remote-as 65101" in p1.lines
    assert " neighbor 10.0.13.2 remote-as 65102" in p1.lines
    assert " neighbor 10.0.12.1 remote-as 65100" in p2.lines
    assert not any("update-source" in x for x in p1.lines)
    assert not any("10.0.12" in x for x in p3.lines)      # R3 has no cable to R2


def test_bgp_existing_other_as_is_an_error_and_same_as_keeps_process():
    routers, wires = lab()
    routers[0].bgp_as = 1
    res = render("bgp", {"routers": ["r1", "r2"], "asn": 65000}, routers, wires)
    assert not res.ok and "already runs BGP AS 1" in res.errors[0]
    res = render("bgp", {"routers": ["r1", "r2"], "asn": 1}, routers, wires)
    p1 = plan(res, "r1")
    assert not any("router-id" in x for x in p1.lines)    # would reset the running sessions
    assert p1.undo == ["router bgp 1", " no neighbor 2.2.2.2", " no network 1.1.1.1 mask 255.255.255.255"]


def test_bgp_junos_and_igp_warning():
    routers, wires = lab()
    res = render("bgp", {"routers": ["r5", "r6"], "asn": 65056, "mode": "ebgp", "adv_links": True}, routers, wires)
    assert res.ok, res.errors
    p6 = plan(res, "r6")
    assert "set routing-options autonomous-system 65057" in p6.lines
    assert "set protocols bgp group LD-EBGP neighbor 10.0.56.1 peer-as 65056" in p6.lines
    assert "set policy-options policy-statement LD-BGP-OUT term links from route-filter 10.0.56.0/30 exact" in p6.lines
    assert "set protocols bgp group LD-EBGP export LD-BGP-OUT" in p6.lines
    assert p6.undo == ["delete protocols bgp group LD-EBGP", "delete policy-options policy-statement LD-BGP-OUT"]
    assert all(x.startswith(("set ", "delete ")) for x in p6.lines)
    res = render("bgp", {"routers": ["r5", "r6"], "asn": 65056}, routers, wires)
    assert any("no IGP seen on R5, R6" in w for w in res.warnings)


def test_bgp_validation():
    routers, wires = lab()
    assert render("bgp", {"routers": ["r1"], "asn": 1}, routers, wires).errors
    assert "not a whole number" in render("bgp", {"routers": ["r1", "r2"], "asn": "x"}, routers, wires).errors[0]
    assert render("bgp", {"routers": ["r1", "r2"], "asn": 0}, routers, wires).errors
    assert render("bgp", {"routers": []}, routers, wires).errors == ["tick the routers to configure"]
    routers[1].loopback = None
    assert "no loopback" in render("bgp", {"routers": ["r1", "r2"], "asn": 5}, routers, wires).errors[0]


# --------------------------------------------------------------------------------------------- VRRP

def test_vrrp_full_30_needs_widen():
    routers, wires = lab()
    res = render("vrrp", {"routers": ["r5", "r6"], "group": 56}, routers, wires)
    assert not res.ok and "Widen" in res.errors[0]


def test_vrrp_widen_cisco_junos():
    routers, wires = lab()
    res = render("vrrp", {"routers": ["r5", "r6"], "group": 56, "widen": True, "prio": 110}, routers, wires)
    assert res.ok, res.errors
    p5, p6 = plan(res, "r5"), plan(res, "r6")
    assert p5.lines[:2] == ["interface GigabitEthernet0/3", " ip address 10.0.56.1 255.255.255.248"]
    assert " vrrp 56 ip 10.0.56.3" in p5.lines and " vrrp 56 priority 110" in p5.lines
    assert p5.undo == ["interface GigabitEthernet0/3", " no vrrp 56"]
    assert p6.lines[0] == "delete interfaces ge-0/0/0 unit 0 family inet address 10.0.56.2/30"
    assert ("set interfaces ge-0/0/0 unit 0 family inet address 10.0.56.2/29 vrrp-group 56 virtual-address "
            "10.0.56.3") in p6.lines
    assert any("priority 100" in x for x in p6.lines)
    assert "master" in p5.notes[0] and "backup" in p6.notes[0]
    assert any("10.0.56.3" in w for w in res.warnings)


def test_vrrp_master_is_first_ticked_and_vip_checks():
    routers, wires = lab()
    routers[3].ifaces[0].plen = routers[4].ifaces[0].plen = 29
    res = render("vrrp", {"routers": ["r6", "r5"], "group": 1}, routers, wires)
    assert "master" in plan(res, "r6").notes[0]
    assert not any("ip address" in x for x in plan(res, "r5").lines)          # not widened
    bad = render("vrrp", {"routers": ["r5", "r6"], "group": 1, "vip": "10.0.56.2"}, routers, wires)
    assert "must be a free host" in bad.errors[0]
    ok = render("vrrp", {"routers": ["r5", "r6"], "group": 1, "vip": "10.0.56.6"}, routers, wires)
    assert ok.ok and " vrrp 1 ip 10.0.56.6" in plan(ok, "r5").lines


def test_vrrp_needs_a_cable_and_picks_by_id():
    routers, wires = lab()
    assert "cable" in render("vrrp", {"routers": ["r2", "r3"]}, routers, wires).errors[0]
    choices = T.wire_choices(routers, wires, ["r1", "r2", "r3"])
    assert choices == ["R1 Gi0/0 - R2 Gi0/0", "R1 Gi0/1 - R3 Gi0/1"]
    assert "pick the cable" in render("vrrp", {"routers": ["r1", "r2", "r3"]}, routers, wires).errors[0]
    for r in routers[:3]:
        for i in r.ifaces:
            if not i.loopback:
                i.plen = 29
    res = render("vrrp", {"routers": ["r1", "r2", "r3"], "wire": choices[1]}, routers, wires)
    assert res.ok and {p.key for p in res.plans} == {"r1", "r3"}


def test_vrrp_widen_overlap_refused():
    routers, wires = lab()
    routers[3].ifaces.append(Iface("GigabitEthernet0/2", "Gi0/2", "10.0.56.5", 30))
    res = render("vrrp", {"routers": ["r5", "r6"], "widen": True}, routers, wires)
    assert "overlaps" in res.errors[0]


# -------------------------------------------------------------------------------------------- DMVPN

def test_dmvpn_hub_spokes_phase3_eigrp():
    routers, wires = lab()
    res = render("dmvpn", {"routers": ["r1", "r2", "r3"], "hub": "r1", "net": "172.16.200.0/24"}, routers, wires)
    assert res.ok, res.errors
    hub, sp = plan(res, "r1"), plan(res, "r2")
    assert hub.lines[0] == "interface Tunnel101"                           # R3 already has Tunnel100
    assert " ip address 172.16.200.1 255.255.255.0" in hub.lines
    assert " ip nhrp redirect" in hub.lines and " ip nhrp map multicast dynamic" in hub.lines
    assert " no ip split-horizon eigrp 100" in hub.lines
    assert " ip nhrp nhs 172.16.200.1 nbma 10.0.12.1 multicast" in sp.lines
    assert " ip nhrp shortcut" in sp.lines and " tunnel source GigabitEthernet0/0" in sp.lines
    assert " network 2.2.2.2 0.0.0.0" in sp.lines
    assert sp.undo[0] == "no interface Tunnel101"
    assert any("Tunnel" in w or "tunnel number 101" in w for w in res.warnings)
    # R3 is cabled to R1 on another subnet than the hub's source: told it needs a route
    assert any(w.startswith("R3: the hub's address 10.0.12.1") for w in res.warnings)


def test_dmvpn_refusals():
    routers, wires = lab()
    assert "Cisco only" in render("dmvpn", {"routers": ["r5", "r6"]}, routers, wires).errors[0]
    assert "overlaps" in render("dmvpn", {"routers": ["r1", "r2"], "net": "10.0.0.0/8"}, routers, wires).errors[0]
    assert "already exists" in render("dmvpn", {"routers": ["r1", "r3"], "tunnel": 100}, routers, wires).errors[0]
    assert render("dmvpn", {"routers": ["r1", "r2"], "net": "172.16.0.1/24"}, routers, wires).errors


def test_dmvpn_phase2_no_routing():
    routers, wires = lab()
    res = render("dmvpn", {"routers": ["r1", "r2"], "phase": "2", "routing": "none", "tunnel": 7}, routers, wires)
    assert res.ok
    assert not any("nhrp redirect" in x or "shortcut" in x or "eigrp" in x for p in res.plans for x in p.lines)
    assert " tunnel key 7" in plan(res, "r2").lines


# ---------------------------------------------------------------------------------------------- SLA

def test_sla_auto_target_and_free_number():
    routers, wires = lab()
    res = render("sla", {"routers": ["r1", "r3", "r5", "r6"], "freq": 5}, routers, wires)
    assert res.ok, res.errors
    p1, p6 = plan(res, "r1"), plan(res, "r6")
    assert p1.lines[0] == "ip sla 11"                                      # 10 is used on R3
    assert " icmp-echo 10.0.13.2 source-interface GigabitEthernet0/1" in p1.lines
    assert "track 11 ip sla 11 reachability" in p1.lines
    assert p1.undo == ["no track 11", "no ip sla 11"]
    assert "set services rpm probe LD-SLA-11 test icmp target address 10.0.56.1" in p6.lines
    assert "set services rpm probe LD-SLA-11 test icmp source-address 10.0.56.2" in p6.lines


def test_sla_given_target_and_errors():
    routers, wires = lab()
    res = render("sla", {"routers": ["r2"], "target": "8.8.8.8", "track": False}, routers, wires)
    assert res.ok and plan(res, "r2").lines[1] == " icmp-echo 8.8.8.8"
    assert "give a target" in render("sla", {"routers": ["r2"]}, routers, wires).errors[0]
    assert "exists already" in render("sla", {"routers": ["r3"], "target": "1.1.1.1", "sla_id": 10},
                                      routers, wires).errors[0]
    assert render("sla", {"routers": ["r2"], "target": "nope"}, routers, wires).errors


# ------------------------------------------------------------------------------------------ collect

def test_collect_from_view_and_facts():
    from labdesk_app.catalog import DEVICE_TYPES
    from labdesk_app.facts import BgpInfo, Fact, IfFact, NodeFacts
    dt = {d.key: d for d in DEVICE_TYPES}
    nodes = [NS(key="n1", label="R1", dtype=dt["iosv"]), NS(key="kvm:0", label="R6", dtype=dt["vjunos"]),
             NS(key="h1", label="H1", dtype=dt["alpine"])]
    links = [NS(a="n1", b="kvm:0", label_a="Gi0/3", label_b="ge-0/0/0",
                tele=NS(iface_a=IfFact("GigabitEthernet0/3", "Gi0/3"), iface_b=None)),
             NS(a="n1", b="h1", label_a="Gi0/1", label_b="eth0", tele=None)]
    nf = NodeFacts("n1", "R1")
    nf.ifaces = Fact({"gi0/3": IfFact("GigabitEthernet0/3", "Gi0/3", "10.0.56.1", 30, "up", "up")}, 0.0)
    nf.loopback = "5.5.5.5"
    nf.bgp = Fact(BgpInfo(True, "65000"), 0.0)
    routers, wires = T.collect(NS(nodes=nodes, links=links), {"n1": nf})
    assert [r.label for r in routers] == ["R1", "R6"]
    r1 = routers[0]
    assert r1.bgp_as == 65000 and r1.loopback == "5.5.5.5" and r1.iface("Gi0/3").ip == "10.0.56.1"
    assert routers[1].vendor == JUNIPER and routers[1].ifaces == []
    assert wires == [Wire("n1", "GigabitEthernet0/3", "kvm:0", "ge-0/0/0")]


@pytest.mark.parametrize("tid", list(T.TEMPLATES))
def test_every_template_has_fields_and_renders_something(tid):
    routers, wires = lab()
    t = T.TEMPLATES[tid]
    assert t.fields and t.title
    keys = ["r5", "r6"] if tid in ("vrrp",) else ["r1", "r2"]
    params = {"routers": keys, "widen": True}
    params.update({f.id: f.default for f in t.fields if f.default is not None and f.id not in params})
    res = render(tid, params, routers, wires)
    assert res.ok, res.errors


# ------------------------------------------------------------------------------------------ dialog (offscreen)

def test_dialog_ticks_renders_edits_and_returns_plans():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from labdesk_app.ui.template_dialog import TemplateDialog, summary_text
    app = QApplication.instance() or QApplication([])
    routers, wires = lab()

    class S(dict):
        def value(self, k, d=None):
            return self.get(k, d)

        def setValue(self, k, v):
            self[k] = v
    st = S()
    dlg = TemplateDialog(routers, wires, settings=st, lab_id="L1", opened={"r2"})
    assert not dlg.b_apply.isEnabled()
    for i in range(dlg.rlist.count()):
        if dlg.rlist.item(i).data(Qt.UserRole) in ("r1", "r2"):
            dlg.rlist.item(i).setCheckState(Qt.Checked)
    dlg.widgets["asn"].setText("65010")
    dlg._render()
    assert dlg.b_apply.isEnabled() and dlg.preview.count() == 2
    assert "console open" in dlg.preview.tabText(1)
    ed = dlg.preview.widget(0)
    ed.setPlainText(ed.toPlainText() + "\n neighbor 9.9.9.9 remote-as 65010")
    plans = dlg.final_plans("apply")
    assert " neighbor 9.9.9.9 remote-as 65010" in plans[0][3]
    assert dlg.final_plans("remove")[0][3] == ["no router bgp 65010"]
    dlg._done("apply")
    assert dlg.choice == "apply" and "65010" in st[TD_KEY]
    assert "IOS, then write memory" in summary_text(plans)
    # DMVPN tab: Juniper routers cannot be ticked; VRRP tab: the cable list follows the ticks
    dlg2 = TemplateDialog(routers, wires, settings=st, lab_id="L1", start="vrrp")
    assert dlg2.order == []
    for i in range(dlg2.rlist.count()):
        if dlg2.rlist.item(i).data(Qt.UserRole) in ("r5", "r6"):
            dlg2.rlist.item(i).setCheckState(Qt.Checked)
    dlg2.widgets["widen"].setChecked(True)
    dlg2._render()
    assert dlg2.widgets["wire"].count() == 1 and dlg2.result_.ok
    dlg2.tabs.setCurrentIndex(dlg2.tab_ids.index("dmvpn"))
    r6 = next(dlg2.rlist.item(i) for i in range(dlg2.rlist.count()) if dlg2.rlist.item(i).data(Qt.UserRole) == "r6")
    assert not (r6.flags() & Qt.ItemIsEnabled)
    dlg.deleteLater(), dlg2.deleteLater()
    app.processEvents()


TD_KEY = "templates/last"


def test_remove_keeps_what_was_there_before():
    routers, wires = lab()
    r1 = routers[0]
    r1.bgp_as = 65010
    r1.config = ("router bgp 65010\n neighbor 2.2.2.2 remote-as 65010\n network 1.1.1.1 mask 255.255.255.255\n!\n"
                 "router eigrp 100\n network 1.1.1.1 0.0.0.0\n!\n")
    res = render("bgp", {"routers": ["r1", "r2", "r3"], "asn": 65010}, routers, wires)
    assert plan(res, "r1").undo == ["router bgp 65010", " no neighbor 3.3.3.3"]
    res = render("dmvpn", {"routers": ["r1", "r2"], "net": "172.16.200.0/24"}, routers, wires)
    assert plan(res, "r1").undo == ["no interface Tunnel100", "router eigrp 100", " no network 172.16.200.0 0.0.0.255"]
    assert plan(res, "r2").undo == ["no interface Tunnel100", "no router eigrp 100"]
