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
    assert "DMVPN is Cisco proprietary: R6 (Juniper)" in render("dmvpn", {"routers": ["r5", "r6"]},
                                                                routers, wires).errors[0]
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
    params = {"routers": keys, "widen": True, "dest": "192.0.2.0/24"}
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
    assert r6.checkState() == Qt.Unchecked and "r6" not in dlg2.order        # unticked on the Cisco-only tab
    assert "R6 unticked: DMVPN is Cisco proprietary" in dlg2.msgs.text()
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


# --------------------------------------------------------------------------------------------- OSPF

def test_ospf_new_process_cisco_and_junos():
    routers, wires = lab()
    res = render("ospf", {"routers": ["r1", "r2", "r3"], "pid": 1, "area": 0}, routers, wires)
    assert res.ok, res.errors
    p1 = plan(res, "r1")
    assert p1.lines[:2] == ["router ospf 1", " router-id 1.1.1.1"]
    assert " network 10.0.12.1 0.0.0.0 area 0" in p1.lines and " network 10.0.13.1 0.0.0.0 area 0" in p1.lines
    assert " network 1.1.1.1 0.0.0.0 area 0" in p1.lines
    assert p1.lines.count(" ip ospf network point-to-point") == 2
    assert p1.undo[0] == "no router ospf 1"
    assert "interface GigabitEthernet0/0" in p1.undo and " no ip ospf network point-to-point" in p1.undo
    res = render("ospf", {"routers": ["r5", "r6"], "area": 1, "p2p": False}, routers, wires)
    p6 = plan(res, "r6")
    assert "set protocols ospf area 0.0.0.1 interface ge-0/0/0.0" in p6.lines
    assert "set protocols ospf area 0.0.0.1 interface lo0.0 passive" in p6.lines
    assert "set routing-options router-id 6.6.6.6" in p6.lines
    assert p6.undo == ["delete protocols ospf area 0.0.0.1 interface ge-0/0/0.0",
                       "delete protocols ospf area 0.0.0.1 interface lo0.0"]


def test_ospf_existing_process_and_other_process():
    routers, wires = lab()
    r1 = routers[0]
    r1.config = ("interface GigabitEthernet0/0\n ip ospf network point-to-point\n!\n"
                 "router ospf 1\n network 1.1.1.1 0.0.0.0 area 0\n!\n")
    res = render("ospf", {"routers": ["r1", "r2"], "pid": 1, "area": 0}, routers, wires)
    p1 = plan(res, "r1")
    assert " router-id 1.1.1.1" not in p1.lines
    assert p1.undo == ["router ospf 1", " no network 10.0.12.1 0.0.0.0 area 0"]
    res = render("ospf", {"routers": ["r1", "r2"], "pid": 7, "area": 0}, routers, wires)
    assert any("already runs OSPF process 1" in w for w in res.warnings)
    assert render("ospf", {"routers": ["r1"], "links": False, "lo": False}, routers, wires).errors


# --------------------------------------------------------------------------------------------- HSRP

def test_hsrp_cisco_only_and_versions():
    routers, wires = lab()
    assert "use VRRP there" in render("hsrp", {"routers": ["r5", "r6"]}, routers, wires).errors[0]
    for r in routers[:2]:
        for i in r.ifaces:
            if not i.loopback:
                i.plen = 29
    res = render("hsrp", {"routers": ["r2", "r1"], "group": 300, "version": "2",
                          "wire": "R1 Gi0/0 - R2 Gi0/0"}, routers, wires)
    assert res.ok, res.errors
    p2, p1 = plan(res, "r2"), plan(res, "r1")
    assert p2.lines == ["interface GigabitEthernet0/0", " standby version 2", " standby 300 ip 10.0.12.3",
                        " standby 300 priority 110", " standby 300 preempt"]
    assert " standby 300 priority 100" in p1.lines and "standby" in p1.notes[0]
    assert p1.undo == ["interface GigabitEthernet0/0", " no standby 300"]
    bad = render("hsrp", {"routers": ["r2", "r1"], "group": 300, "version": "1"}, routers, wires)
    assert "version 1" in bad.errors[0]


# ------------------------------------------------------------------------------------------- Static

def test_static_toward_router_and_auto():
    routers, wires = lab()
    res = render("static", {"routers": ["r1", "r2", "r3"], "dest": "0.0.0.0/0", "via": "r1"}, routers, wires)
    assert res.ok, res.errors
    assert {p.key for p in res.plans} == {"r2", "r3"}
    assert plan(res, "r2").lines == ["ip route 0.0.0.0 0.0.0.0 10.0.12.1"]
    assert plan(res, "r3").undo == ["no ip route 0.0.0.0 0.0.0.0 10.0.13.1"]
    assert any("R1 is the next hop router" in w for w in res.warnings)
    res = render("static", {"routers": ["r5", "r6"], "dest": "192.0.2.0/24", "ad": 200}, routers, wires)
    assert plan(res, "r5").lines == ["ip route 192.0.2.0 255.255.255.0 10.0.56.2 200"]
    assert plan(res, "r6").lines == ["set routing-options static route 192.0.2.0/24 next-hop 10.0.56.1",
                                     "set routing-options static route 192.0.2.0/24 preference 200"]
    assert plan(res, "r6").undo == ["delete routing-options static route 192.0.2.0/24"]


def test_static_checks():
    routers, wires = lab()
    r = render("static", {"routers": ["r1", "r2", "r3"], "dest": "192.0.2.0/24"}, routers, wires)
    assert any("R1: several cables" in e for e in r.errors)
    r = render("static", {"routers": ["r2"], "dest": "10.0.12.0/30", "nh": "10.0.12.1"}, routers, wires)
    assert not r.plans and "is on 10.0.12.0/30 itself" in r.warnings[0]
    r = render("static", {"routers": ["r2"], "dest": "192.0.2.0/24", "nh": "9.9.9.9", "track": 11}, routers, wires)
    assert r.ok and any("recursive" in w for w in r.warnings) and any("track 11" in w for w in r.warnings)
    assert plan(r, "r2").lines == ["ip route 192.0.2.0 255.255.255.0 9.9.9.9 track 11"]
    assert render("static", {"routers": ["r2"], "dest": "192.0.2.1/24"}, routers, wires).errors
    assert "not both" in render("static", {"routers": ["r1", "r2"], "dest": "192.0.2.0/24", "nh": "10.0.12.1",
                                           "via": "r1"}, routers, wires).errors[0]
    routers[1].config = "ip route 192.0.2.0 255.255.255.0 10.0.12.1\n"
    r = render("static", {"routers": ["r2"], "dest": "192.0.2.0/24", "nh": "10.0.12.1"}, routers, wires)
    assert plan(r, "r2").undo == []                                 # it was there: Remove leaves it


# ---------------------------------------------------------------------------------------------- ACL

def test_acl_define_and_apply_cisco():
    routers, wires = lab()
    res = render("acl", {"routers": ["r1", "r2"], "name": "NO-PING", "proto": "icmp", "dst": "2.2.2.2",
                         "where": "in"}, routers, wires)
    assert res.ok, res.errors
    p2 = plan(res, "r2")
    assert p2.lines == ["ip access-list extended NO-PING", " 10 deny icmp any host 2.2.2.2",
                        " 10000 permit ip any any", "interface GigabitEthernet0/0", " ip access-group NO-PING in"]
    assert p2.undo == ["interface GigabitEthernet0/0", " no ip access-group NO-PING in",
                       "no ip access-list extended NO-PING"]


def test_acl_existing_list_and_checks():
    routers, wires = lab()
    routers[1].config = "ip access-list extended WEB\n permit ip any any\n!\n"
    res = render("acl", {"routers": ["r2"], "name": "WEB", "action": "deny", "proto": "tcp",
                         "src": "10.0.0.0/8", "port": 80, "seq": 5}, routers, wires)
    p2 = plan(res, "r2")
    assert p2.lines == ["ip access-list extended WEB", " 5 deny tcp 10.0.0.0 0.255.255.255 any eq 80"]
    assert p2.undo == ["ip access-list extended WEB", " no deny tcp 10.0.0.0 0.255.255.255 any eq 80"]
    assert "Name" in render("acl", {"routers": ["r2"], "name": "1bad name"}, routers, wires).errors[0]
    assert "needs TCP or UDP" in render("acl", {"routers": ["r2"], "proto": "icmp", "port": 22},
                                        routers, wires).errors[0]
    r = render("acl", {"routers": ["r1", "r2"], "where": "out", "rest": False}, routers, wires)
    assert any("stops" in w for w in r.warnings)


def test_acl_junos_filter():
    routers, wires = lab()
    res = render("acl", {"routers": ["r5", "r6"], "name": "LD-ACL", "proto": "udp", "port": 53, "action": "permit",
                         "where": "in"}, routers, wires)
    p6 = plan(res, "r6")
    assert p6.lines == ["set firewall family inet filter LD-ACL term t10 from protocol udp",
                        "set firewall family inet filter LD-ACL term t10 from destination-port 53",
                        "set firewall family inet filter LD-ACL term t10 then accept",
                        "set firewall family inet filter LD-ACL term rest then accept",
                        "set interfaces ge-0/0/0 unit 0 family inet filter input LD-ACL"]
    assert p6.undo == ["delete interfaces ge-0/0/0 unit 0 family inet filter input",
                       "delete firewall family inet filter LD-ACL"]
    routers[4].config = "set firewall family inet filter LD-ACL term rest then accept\n"
    p6 = plan(render("acl", {"routers": ["r6"], "name": "LD-ACL"}, routers, wires), "r6")
    assert p6.lines[-1] == "insert firewall family inet filter LD-ACL term t10 before term rest"
    assert p6.undo == ["delete firewall family inet filter LD-ACL term t10"]
    from labdesk_app.junos_config import check_line
    assert all(check_line(x) == x for x in p6.lines)


def test_dialog_new_tabs_router_picker_and_none():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from labdesk_app.ui.template_dialog import TemplateDialog
    app = QApplication.instance() or QApplication([])
    routers, wires = lab()
    dlg = TemplateDialog(routers, wires, start="static")
    assert [dlg.tabs.tabText(i) for i in range(dlg.tabs.count())] == \
        ["P2P", "Loopback", "BGP", "OSPF", "EIGRP", "VRRP", "HSRP", "DMVPN", "SLA", "Static", "ACL"]
    for i in range(dlg.rlist.count()):
        if dlg.rlist.item(i).data(Qt.UserRole) in ("r1", "r2", "r3"):
            dlg.rlist.item(i).setCheckState(Qt.Checked)
    via = dlg.widgets["via"]
    assert [via.itemText(i) for i in range(via.count())] == ["(none)", "R1", "R2", "R3"]
    via.setCurrentIndex(1)
    dlg.widgets["dest"].setText("0.0.0.0/0")
    dlg._render()
    assert dlg.result_.ok and dlg.preview.count() == 2
    dlg.tabs.setCurrentIndex(dlg.tab_ids.index("acl"))
    w = dlg.widgets["wire"]
    assert w.itemText(0) == "(none)" and w.count() == 3
    dlg.deleteLater()
    app.processEvents()


def test_acl_defaults_when_not_given():
    routers, wires = lab()
    p2 = plan(render("acl", {"routers": ["r2"], "proto": "bogus"}, routers, wires), "r2")
    assert p2.lines[1] == " 10 deny icmp any any"



# ------------------------------------------------------------------------- Cisco-proprietary on Juniper

@pytest.mark.parametrize("line,name", [
    ("set protocols eigrp 100", "EIGRP"), ("router eigrp 100", "EIGRP"), (" standby 1 ip 10.0.0.3", "HSRP"),
    ("standby version 2", "HSRP"), ("set protocols glbp", "GLBP"), (" ip nhrp nhs 1.1.1.1", "DMVPN (NHRP)"),
    ("set protocols cdp", "CDP"), ("vtp mode transparent", "VTP"), (" channel-group 1 mode desirable pagp", "PAgP"),
])
def test_proprietary_found(line, name):
    assert name in [n for n, _a in T.proprietary_in([line])]


@pytest.mark.parametrize("line", [
    'set interfaces ge-0/0/0 description "to the DMVPN hub, EIGRP side"', "set protocols lldp interface all",
    "set protocols vrrp", "set chassis redundancy graceful-switchover", "set protocols ospf area 0.0.0.0",
    "set routing-options static route 0.0.0.0/0 next-hop 10.0.56.1",
])
def test_proprietary_not_found(line):
    assert T.proprietary_in([line]) == []


def test_eigrp_tab_cisco_and_juniper_error():
    routers, wires = lab()
    res = render("eigrp", {"routers": ["r1", "r2", "r3"], "asn": 100}, routers, wires)
    assert res.ok, res.errors
    p1 = plan(res, "r1")
    assert p1.lines == ["router eigrp 100", " eigrp router-id 1.1.1.1", " network 10.0.12.1 0.0.0.0",
                        " network 10.0.13.1 0.0.0.0", " network 1.1.1.1 0.0.0.0", " no auto-summary"]
    assert p1.undo == ["no router eigrp 100"]
    bad = render("eigrp", {"routers": ["r5", "r6"]}, routers, wires)
    assert not bad.ok and not bad.plans
    assert bad.errors == ["EIGRP is Cisco proprietary: R6 (Juniper) can't run it - untick it and use OSPF or BGP "
                          "there"]
    routers[0].config = "router eigrp 100\n network 1.1.1.1 0.0.0.0\n!\nrouter eigrp 7\n!\n"
    res = render("eigrp", {"routers": ["r1", "r2"], "asn": 100}, routers, wires)
    assert plan(res, "r1").undo == ["router eigrp 100", " no network 10.0.12.1 0.0.0.0"]
    assert any("already runs EIGRP AS 7" in w for w in res.warnings)


def test_junos_writer_refuses_proprietary():
    from labdesk_app import junos_config as J
    with pytest.raises(ValueError, match="EIGRP is Cisco proprietary: Junos can't run it"):
        J.check_line("set protocols eigrp 100 interface ge-0/0/0")
    r = J.apply_set_lines("h", "u", "p", ["set protocols ospf area 0 interface ge-0/0/0.0",
                                          "set protocols eigrp 100"])
    assert not r.ok and "EIGRP" in r.reason                         # refused before any SSH connection


def test_dialog_pops_error_for_juniper_on_cisco_tab_and_on_edited_lines():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from labdesk_app.ui.template_dialog import TemplateDialog
    app = QApplication.instance() or QApplication([])
    routers, wires = lab()
    dlg = TemplateDialog(routers, wires, start="eigrp")
    popups = []
    dlg._error = lambda title, text, detail="": popups.append((title, text, detail))
    items = {dlg.rlist.item(i).data(Qt.UserRole): dlg.rlist.item(i) for i in range(dlg.rlist.count())}
    assert items["r6"].flags() & Qt.ItemIsEnabled                    # tickable, so the user gets told why not
    items["r6"].setCheckState(Qt.Checked)
    assert popups and popups[0][0] == "EIGRP on a Juniper router"
    assert "R6 is a Juniper router" in popups[0][1] and "OSPF or BGP" in popups[0][2]
    assert items["r6"].checkState() == Qt.Unchecked and dlg.order == []
    # OSPF tab: R6 is fine; typing EIGRP into its preview is refused on Apply
    dlg.tabs.setCurrentIndex(dlg.tab_ids.index("ospf"))
    items["r5"].setCheckState(Qt.Checked)
    items["r6"].setCheckState(Qt.Checked)
    dlg._render()
    assert dlg.result_.ok
    ed = next(dlg.preview.widget(i) for i in range(dlg.preview.count()) if dlg.preview.widget(i).property("plan_key")
              == "r6")
    ed.setPlainText(ed.toPlainText() + "\nset protocols eigrp 100 interface ge-0/0/0.0")
    dlg._done("apply")
    assert dlg.choice is None and popups[-1][0] == "Cisco protocol on a Juniper router"
    assert "EIGRP" in popups[-1][1]
    dlg.deleteLater()
    app.processEvents()


def test_error_popup_builds():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from labdesk_app.ui import dialogs
    app = QApplication.instance() or QApplication([])
    QTimer.singleShot(50, lambda: [w.accept() for w in app.topLevelWidgets() if isinstance(w, dialogs.QDialog)])
    dialogs.error(None, "EIGRP on a Juniper router", "R6 can't run it", "use OSPF or BGP")


# ---------------------------------------------------------------------------- Junos-only on a Cisco router

@pytest.mark.parametrize("line,name", [
    ("set services rpm probe X test icmp target address 1.1.1.1", "RPM probes"),
    ("set routing-instances CUST instance-type vrf", "routing instances"),
    ("set firewall family inet filter F term t then accept", "firewall filters"),
    ("set policy-options policy-statement EXP term 1 then accept", "policy statements"),
    ("set virtual-chassis member 0 priority 255", "Virtual Chassis (VCCP, Juniper proprietary)"),
    ("set protocols ospf area 0.0.0.0 interface ge-0/0/0.0", "Junos configuration (set / delete / { } lines)"),
    ("protocols {", "Junos configuration (set / delete / { } lines)"),
    ("commit", "Junos configuration (set / delete / { } lines)"),
])
def test_junos_found(line, name):
    assert name in [n for n, _a in T.junos_in([line])]


@pytest.mark.parametrize("line", [
    " set local-preference 200", "route-map RM permit 10", " set ip next-hop 10.0.0.1",
    'interface GigabitEthernet0/0', " description set this { up }", "ip access-list extended FIREWALL",
])
def test_junos_not_found_in_ios(line):
    assert T.junos_in([line]) == []


@pytest.mark.parametrize("tid", list(T.TEMPLATES))
def test_no_template_trips_its_own_guards(tid):
    routers, wires = lab()
    for keys in (["r1", "r2", "r3"], ["r5", "r6"]):
        params = {"routers": keys, "widen": True, "dest": "192.0.2.0/24", "where": "in", "nh": "",
                  "target": "10.0.56.2" if "r5" in keys else ""}
        res = render(tid, params, routers, wires)
        for p in res.plans:
            for lines in (p.lines, p.undo):
                assert (T.proprietary_in(lines) if p.vendor == JUNIPER else T.junos_in(lines)) == [], (tid, p.label)


def test_dialog_refuses_junos_lines_for_cisco_and_controller_refuses_too():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from labdesk_app.ui.template_dialog import TemplateDialog
    app = QApplication.instance() or QApplication([])
    routers, wires = lab()
    dlg = TemplateDialog(routers, wires, start="sla")
    popups = []
    dlg._error = lambda title, text, detail="": popups.append((title, text, detail))
    items = {dlg.rlist.item(i).data(Qt.UserRole): dlg.rlist.item(i) for i in range(dlg.rlist.count())}
    items["r1"].setCheckState(Qt.Checked)
    dlg.widgets["target"].setText("8.8.8.8")
    dlg._render()
    ed = dlg.preview.widget(0)
    ed.setPlainText("set services rpm probe LD-SLA-10 test icmp target address 8.8.8.8")
    dlg._done("apply")
    assert dlg.choice is None and popups[-1][0] == "Junos configuration on a Cisco router"
    assert "IP SLA" in popups[-1][2]
    dlg.deleteLater()
    app.processEvents()

    from labdesk_app.controller import LabController
    sent = []
    fake = LabController.__new__(LabController)
    fake.telemetry = NS(configure=lambda *a, **k: sent.append(a) or NS(ok=True, text="ok"),
                        configure_junos=lambda *a, **k: sent.append(a) or NS(ok=True, text="ok"))
    out = LabController.apply_template_plans(fake, [
        ("r1", "R1", CISCO, ["set protocols ospf area 0 interface ge-0/0/0.0"]),
        ("r6", "R6", JUNIPER, ["set protocols eigrp 100"]),
        ("r2", "R2", CISCO, ["router ospf 1", " network 2.2.2.2 0.0.0.0 area 0"])])
    assert [ok for ok, _t in out] == [False, False, True]
    assert "not sent" in out[0][1] and "EIGRP" in out[1][1]
    assert [a[0] for a in sent] == ["r2"]                           # only the good plan reached a router


# ---------------------------------------------------------------------------------------------- P2P

def test_p2p_subnet_from_router_numbers():
    assert str(T.p2p_subnet(1, 2)) == "10.12.12.0/30" and str(T.p2p_subnet(6, 5)) == "10.65.65.0/30"
    assert T.p2p_digits(6, 5) == (6, 5) and T.p2p_digits(6, 5, "low") == (5, 6) and T.p2p_digits(1, 2, "high") == (2, 1)
    assert str(T.p2p_subnet(5, 6, first=172, pattern="0.xy")) == "172.0.56.0/30"
    assert str(T.p2p_subnet(1, 2, plen=31, index=1)) == "10.12.12.2/31"
    assert str(T.p2p_subnet(1, 2, index=2)) == "10.12.12.8/30"
    assert str(T.p2p_subnet(2, 25)) == "10.225.225.0/30"
    for a, b in ((1, 1), (10, 11), (3, 99)):
        with pytest.raises(ValueError):
            T.p2p_subnet(a, b)
    assert [T.router_number(x) for x in ("R1", "R12", "PE-R7", "edge")] == [1, 12, 7, None]


def test_p2p_renumbers_cables_cisco_and_juniper():
    routers, wires = lab()
    res = render("p2p", {"routers": ["r1", "r2", "r3", "r5", "r6"]}, routers, wires)
    assert res.ok, res.errors
    p1, p2, p6 = plan(res, "r1"), plan(res, "r2"), plan(res, "r6")
    assert p1.lines[:4] == ["interface GigabitEthernet0/0", " description to R2",
                            " ip address 10.12.12.1 255.255.255.252", " no shutdown"]
    assert "interface GigabitEthernet0/1" in p1.lines and " ip address 10.13.13.1 255.255.255.252" in p1.lines
    assert " ip address 10.12.12.2 255.255.255.252" in p2.lines
    assert p1.undo[:3] == ["interface GigabitEthernet0/0", " no description", " ip address 10.0.12.1 255.255.255.252"]
    assert p6.lines[:2] == ["delete interfaces ge-0/0/0 unit 0 family inet address 10.0.56.2/30",
                            "set interfaces ge-0/0/0 unit 0 family inet address 10.56.56.2/30"]
    assert "set interfaces ge-0/0/0 unit 0 family inet address 10.0.56.2/30" in p6.undo
    assert any("10.0.12.1/30: it becomes 10.12.12.1/30" in w for w in res.warnings)
    from labdesk_app.junos_config import check_line
    assert all(check_line(x) == x for x in p6.lines + p6.undo)
    assert T.junos_in(p1.lines) == [] and T.proprietary_in(p6.lines) == []


def test_p2p_options_and_errors():
    routers, wires = lab()
    res = render("p2p", {"routers": ["r1", "r2"], "first_gets_1": False, "plen": "31", "desc": False, "up": False},
                 routers, wires)
    p1 = plan(res, "r1")
    assert p1.lines == ["interface GigabitEthernet0/0", " ip address 10.12.12.1 255.255.255.254"]
    assert " ip address 10.12.12.0 255.255.255.254" in plan(res, "r2").lines
    routers[0].label = "Core"
    assert "no number" in render("p2p", {"routers": ["r1", "r2"]}, routers, wires).errors[0]
    routers, wires = lab()
    assert render("p2p", {"routers": ["r2", "r3"]}, routers, wires).errors == ["no cables between the ticked routers"]
    wires.append(Wire("r1", "GigabitEthernet0/2", "r2", "GigabitEthernet0/2"))
    res = render("p2p", {"routers": ["r1", "r2"]}, routers, wires)
    assert " ip address 10.12.12.5 255.255.255.252" in plan(res, "r1").lines      # second cable: next /30
    routers[0].ifaces.append(Iface("Loopback9", "Lo9", "10.12.12.6", 32))
    res = render("p2p", {"routers": ["r1", "r2"]}, routers, wires)
    assert any("overlaps" in e for e in res.errors)


def test_p2p_already_numbered_is_left_alone():
    routers, wires = lab()
    r1, r2 = routers[0], routers[1]
    r1.ifaces[0].ip, r2.ifaces[0].ip = "10.12.12.1", "10.12.12.2"
    res = render("p2p", {"routers": ["r1", "r2"], "desc": False, "up": False}, routers, wires)
    assert plan(res, "r1").lines == [] and "(already set)" in plan(res, "r1").notes[0]


def test_dialog_live_refresh_fills_in_routers_read_later():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from labdesk_app.ui.template_dialog import TemplateDialog
    app = QApplication.instance() or QApplication([])
    full, wires = lab()
    blank = [Router(r.key, r.label, r.vendor) for r in full]          # opened before the probe's first read
    state = {"data": (blank, wires, set())}
    calls = []
    dlg = TemplateDialog(blank, wires, start="p2p", refresh=lambda: calls.append(1) or state["data"])
    assert dlg._poll.isActive() and dlg._poll.interval() == 3000 and "0 of 5 routers read" in dlg.live.text()
    assert "next read in" in dlg.live.text() and dlg.refresh_box.currentData() == 3
    assert all("(not read yet)" in dlg.rlist.item(i).text() for i in range(dlg.rlist.count()))
    items = {dlg.rlist.item(i).data(Qt.UserRole): dlg.rlist.item(i) for i in range(dlg.rlist.count())}
    items["r1"].setCheckState(Qt.Checked)
    items["r2"].setCheckState(Qt.Checked)
    dlg._render()
    dlg._tick()                                                       # nothing new: nothing rebuilt
    assert calls and dlg.rlist.count() == 5
    state["data"] = (full, wires, {"r2"})
    dlg._tick()
    assert "5 of 5 routers read" in dlg.live.text()
    assert not any("(not read yet)" in dlg.rlist.item(i).text() for i in range(dlg.rlist.count()))
    assert dlg.order == ["r1", "r2"] and dlg.result_.ok
    assert dlg.preview.tabText(1) == "R2 (console open)"
    ed = dlg.preview.widget(0)
    ed.setPlainText(ed.toPlainText() + "\n! my note")                 # a hand edit survives the next reading
    full2, _ = lab()
    full2[0].ifaces[0].ip = "10.0.12.5"
    state["data"] = (full2, wires, set())
    dlg._tick()
    assert dlg.preview.widget(0).toPlainText().endswith("! my note")
    dlg.refresh_box.setCurrentIndex(dlg.refresh_box.findData(0))      # Off
    assert not dlg._poll.isActive() and "auto-refresh off" in dlg.live.text()
    state["data"] = (blank, wires, set())
    dlg._tick(force=True)                                             # Refresh now still works
    assert "0 of 5 routers read" in dlg.live.text()
    dlg.refresh_box.setCurrentIndex(dlg.refresh_box.findData(10))
    assert dlg._poll.isActive() and dlg._poll.interval() == 10000
    static = TemplateDialog(full, wires, start="p2p")                 # no refresh given: no timer, no controls
    assert not static._poll.isActive() and "next read" not in static.live.text()
    assert static.refresh_box.isHidden() and static.refresh_now.isHidden()
    for d in (dlg, static):
        d.deleteLater()
    app.processEvents()


def test_dialog_refresh_interval_is_remembered():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from labdesk_app.ui.template_dialog import REFRESH_KEY, TemplateDialog
    app = QApplication.instance() or QApplication([])
    store = {}
    settings = NS(value=lambda k, d=None: store.get(k, d), setValue=lambda k, v: store.__setitem__(k, v))
    routers, wires = lab()
    d1 = TemplateDialog(routers, wires, settings=settings, refresh=lambda: (routers, wires, set()))
    d1.refresh_box.setCurrentIndex(d1.refresh_box.findData(5))
    assert store[REFRESH_KEY] == 5
    d2 = TemplateDialog(routers, wires, settings=settings, refresh=lambda: (routers, wires, set()))
    assert d2.refresh_box.currentData() == 5 and d2._poll.interval() == 5000
    for d in (d1, d2):
        d.deleteLater()
    app.processEvents()


def test_p2p_number_order_follows_the_cable():
    routers, wires = lab()
    wires[2] = Wire("r6", "ge-0/0/0.0", "r5", "Gi0/3")                 # drawn from R6 to R5
    res = render("p2p", {"routers": ["r5", "r6"]}, routers, wires)
    assert res.info == ["R6 ge-0/0/0.0 10.65.65.1 - R5 Gi0/3 10.65.65.2  (10.65.65.0/30)"]
    assert "set interfaces ge-0/0/0 unit 0 family inet address 10.65.65.1/30" in plan(res, "r6").lines
    assert " ip address 10.65.65.2 255.255.255.252" in plan(res, "r5").lines
    res = render("p2p", {"routers": ["r5", "r6"], "order": "low"}, routers, wires)
    assert res.info == ["R5 Gi0/3 10.56.56.1 - R6 ge-0/0/0.0 10.56.56.2  (10.56.56.0/30)"]
    res = render("p2p", {"routers": ["r1", "r2", "r3"], "order": "high"}, routers, wires)
    assert [x.split("  ")[1] for x in res.info] == ["(10.21.21.0/30)", "(10.31.31.0/30)"]


# ------------------------------------------------------------------------------------------ Loopback

def test_loopback_address_patterns():
    assert str(T.loopback_address(1)) == "1.1.1.1" and str(T.loopback_address(6)) == "6.6.6.6"
    assert str(T.loopback_address(12, "10.255.255.n")) == "10.255.255.12"
    assert str(T.loopback_address(5, "10.0.0.n")) == "10.0.0.5"
    assert str(T.loopback_address(5, "base", "192.168.255.0/24")) == "192.168.255.5"
    for n, pat, base in ((0, "n.n.n.n", ""), (224, "n.n.n.n", ""), (255, "10.0.0.n", ""), (6, "base", "10.9.9.0/29")):
        with pytest.raises(ValueError):
            T.loopback_address(n, pat, base)


def test_loopback_cisco_and_juniper():
    routers, wires = lab()
    r4 = Router("r4", "R4", CISCO, [Iface("GigabitEthernet0/0", "Gi0/0", "10.45.45.1", 30)])
    routers.append(r4)
    routers[2].label = "R3"
    routers[0].ifaces[2].ip = "11.11.11.11"                                # R1 Loopback0 has another address
    routers[0].config = "interface Loopback0\n description old one\n ip address 11.11.11.11 255.255.255.255\n!\n"
    res = render("loopback", {"routers": ["r1", "r2", "r4", "r6"]}, routers, [])   # no cables needed
    assert res.ok, res.errors
    assert res.info_title == "Loopbacks" and "R4 Lo0 4.4.4.4/32" in res.info
    assert "R2 Lo0 2.2.2.2/32  (already set)" in res.info
    p4 = plan(res, "r4")
    assert p4.lines == ["interface Loopback0", " description R4 loopback", " ip address 4.4.4.4 255.255.255.255"]
    assert p4.undo == ["no interface Loopback0"]                         # it did not exist: undo removes it
    p1 = plan(res, "r1")
    assert " ip address 1.1.1.1 255.255.255.255" in p1.lines
    assert p1.undo == ["interface Loopback0", " description old one", " ip address 11.11.11.11 255.255.255.255"]
    assert any("R1 Lo0 had 11.11.11.11/32" in w for w in res.warnings)
    p2 = plan(res, "r2")
    assert p2.lines == ["interface Loopback0", " description R2 loopback"]   # address already right
    p6 = plan(res, "r6")
    assert p6.lines == ['set interfaces lo0 unit 0 description "R6 loopback"', "set routing-options router-id 6.6.6.6"]
    from labdesk_app.junos_config import check_line
    assert all(check_line(x) == x for x in p6.lines + p6.undo)
    assert T.junos_in(p1.lines + p4.lines) == [] and T.proprietary_in(p6.lines) == []


def test_loopback_options_and_errors():
    routers, wires = lab()
    res = render("loopback", {"routers": ["r1", "r6"], "pattern": "10.255.255.n", "number": 1, "desc": False,
                              "rid": False}, routers, wires)
    assert plan(res, "r1").lines == ["interface Loopback1", " ip address 10.255.255.1 255.255.255.255"]
    assert plan(res, "r6").lines == ["delete interfaces lo0 unit 0 family inet address 6.6.6.6/32",
                                     "set interfaces lo0 unit 0 family inet address 10.255.255.6/32"]
    assert any("Juniper routers use lo0 unit 0" in w for w in res.warnings)
    keep = render("loopback", {"routers": ["r6"], "pattern": "10.0.0.n", "replace": False}, routers, wires)
    assert keep.plans == [] and "left as it is" in keep.warnings[0]
    routers[1].label = "PE-R1"                                            # two routers numbered 1
    assert "would both get 1.1.1.1" in render("loopback", {"routers": ["r1", "r2"]}, routers, wires).errors[0]
    routers[1].label = "Core"
    assert "no number" in render("loopback", {"routers": ["r2"]}, routers, wires).errors[0]
    bad = render("loopback", {"routers": ["r1"], "pattern": "base", "base": ""}, routers, wires)
    assert "Base network" in bad.errors[0]
    inside = render("loopback", {"routers": ["r1"], "pattern": "base", "base": "10.0.12.0/24"}, routers, wires)
    assert "inside 10.0.12.0/30" in inside.errors[0]
