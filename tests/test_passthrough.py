"""A host VM cabled to one CML node through a private connector is drawn as one direct cable."""
import copy

import pytest

from labdesk_app import config, kvm, passthrough as PT
from labdesk_app.cml_api import Snapshot
from labdesk_app.controller import LabController

LAB = "lab-1"


def cml(lab_state="STARTED", link_state="STARTED", conn_state="BOOTED", extra_link=False):
    nodes = [{"id": "r5", "label": "R5", "node_definition": "iosv", "state": "BOOTED", "x": 0, "y": 0},
             {"id": "pe", "label": "PE-R2-R6", "node_definition": "external_connector", "state": conn_state,
              "configuration": [{"name": "default", "content": "PE-R2"}], "x": 50, "y": 0},
             {"id": "r1", "label": "R1", "node_definition": "iosv", "state": "BOOTED", "x": -50, "y": 0}]
    interfaces = [{"id": "i53", "node": "r5", "label": "GigabitEthernet0/3"},
                  {"id": "ip0", "node": "pe", "label": "port"},
                  {"id": "i50", "node": "r5", "label": "GigabitEthernet0/0"},
                  {"id": "i11", "node": "r1", "label": "GigabitEthernet0/1"}]
    links = [{"id": "l1", "node_a": "r5", "node_b": "pe", "interface_a": "i53", "interface_b": "ip0",
              "state": link_state},
             {"id": "l2", "node_a": "r1", "node_b": "r5", "interface_a": "i11", "interface_b": "i50",
              "state": "STARTED"}]
    if extra_link:
        interfaces.append({"id": "i12", "node": "r1", "label": "GigabitEthernet0/2"})
        links.append({"id": "l3", "node_a": "r1", "node_b": "pe", "interface_a": "i12", "interface_b": "ip0",
                      "state": "STARTED"})
    return {"lab": {"id": LAB, "state": lab_state, "lab_title": "Juniper Lab"}, "nodes": nodes, "links": links,
            "interfaces": interfaces}


KVM_LINKS = [{"a": "kvm:R6", "b": "cml:pe", "connector": "pe", "label_a": "ge-0/0/0", "label_b": "",
              "net": "labdesk-pe-r2", "mac_a": "52:54:00:a2:15:81"}]


def find(d, kls=KVM_LINKS, shared=frozenset()):
    return PT.find(d["nodes"], d["links"], d["interfaces"], kls, d["lab"]["state"], shared)


def test_private_connector_found():
    assert find(cml()) == [PT.Passthrough(0, "pe", "l1", "r5", "GigabitEthernet0/3")]


@pytest.mark.parametrize("change", [
    lambda d, k: k[0].update(net="default"),                         # virbr0: shared by every bridged device
    lambda d, k: k.append(dict(k[0], a="kvm:R7")),                   # two VMs on the connector
    lambda d, k: d["nodes"][1].update(node_definition="unmanaged_switch"),
    lambda d, k: k[0].update(a="cml:r1"),
])
def test_not_a_private_wire(change):
    d, k = cml(), copy.deepcopy(KVM_LINKS)
    change(d, k)
    assert find(d, k) == []


def test_two_cml_links_on_connector_not_collapsed():
    assert find(cml(extra_link=True)) == []


def test_shared_network_not_collapsed():
    assert find(cml(), shared={"labdesk-pe-r2"}) == []


@pytest.mark.parametrize("kw", [{"link_state": "STOPPED"}, {"conn_state": "STOPPED"}])
def test_break_in_the_cml_half_stays_visible_while_running(kw):
    assert find(cml(**kw)) == []


def test_lab_off_still_one_cable():
    assert find(cml(lab_state="STOPPED", link_state="STOPPED", conn_state="STOPPED"))


def test_apply_rewrites_without_mutating():
    d = cml()
    k = copy.deepcopy(KVM_LINKS)
    before = copy.deepcopy((d, k))
    nodes, links, kls = PT.apply(find(d, k), d["nodes"], d["links"], k)
    assert [n["id"] for n in nodes] == ["r5", "r1"]
    assert [l["id"] for l in links] == ["l2"]
    assert kls[0]["b"] == "cml:r5" and kls[0]["label_b"] == "GigabitEthernet0/3" and kls[0]["passthrough"] == "pe"
    assert kls[0]["label_a"] == "ge-0/0/0" and kls[0]["mac_a"] == "52:54:00:a2:15:81"
    assert (d, k) == before


# ------------------------------------------------------------------------------------- controller poll

class Client:
    def __init__(self, d):
        self.d = d

    def snapshot(self, lab_id, with_total=True):
        d = copy.deepcopy(self.d)
        return Snapshot(d["lab"], d["nodes"], d["links"], d["interfaces"], 2)

    def lab(self, lab_id):
        return copy.deepcopy(self.d["lab"])


@pytest.fixture()
def ctl(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(kvm, "domstate", lambda vm: "running")
    users = {"labdesk-pe-r2": {"R6", "cml"}}
    monkeypatch.setattr(kvm, "network_users", lambda net: set(users.get(net, set())))

    def make(d, other_lab_vm_running=False):
        st = config.State(tmp_path / "state.json")
        st.data.setdefault("labs", {})[LAB] = {"kvm": {"R6": {"kind": "vjunos", "x": 100, "y": 0, "nics": 2}},
                                               "kvm_links": copy.deepcopy(KVM_LINKS)}
        if other_lab_vm_running:
            st.data["labs"]["lab-2"] = {"kvm": {"PE": {"kind": "vjunos"}}, "kvm_links": []}
            users["labdesk-pe-r2"].add("PE")
        c = LabController(Client(d), st, telemetry=False)
        c.first_login_backfill = False
        c.lab_id = LAB
        return c
    return make


def test_poll_draws_one_direct_cable(ctl):
    v = ctl(cml()).poll()
    assert "cml:pe" not in {n.key for n in v.nodes}
    assert "cml:l1" not in {l.key for l in v.links}
    direct = next(l for l in v.links if l.key == "kvm:0")
    assert (direct.a, direct.b, direct.label_a, direct.label_b, direct.dashed) == \
        ("kvm:R6", "cml:r5", "ge-0/0/0", "Gi0/3", False)


def test_poll_keeps_connector_when_another_running_vm_shares_the_network(ctl):
    v = ctl(cml(), other_lab_vm_running=True).poll()
    assert "cml:pe" in {n.key for n in v.nodes}
    kl = next(l for l in v.links if l.key == "kvm:0")
    assert kl.b == "cml:pe" and kl.dashed is True


def test_poll_saved_state_untouched(ctl):
    c = ctl(cml())
    c.poll()
    assert c.state.lab(LAB)["kvm_links"] == KVM_LINKS


# ------------------------------------------------------------------------- status from both real ends

def _status(r6_oper="up", r5_oper="up", r5_admin="up"):
    from labdesk_app.facts import (Fact, IfFact, NodeFacts, NodeRole, TopoLink, TopoNode, Topology, iface_key,
                                   link_status)
    now = 1000.0
    topo = Topology("STARTED",
                    {"kvm:R6": TopoNode("kvm:R6", "R6", NodeRole.ROUTER, "juniper", "running", "vjunos", probed=True),
                     "cml:r5": TopoNode("cml:r5", "R5", NodeRole.ROUTER, "cisco", "BOOTED", "iosv")},
                    {"kvm:0": TopoLink("kvm:0", "kvm:R6", "cml:r5", "ge-0/0/0", "GigabitEthernet0/3", "up",
                                       kvm=True)})
    f6 = NodeFacts("kvm:R6", "R6", "juniper")
    f6.ifaces = Fact({iface_key("ge-0/0/0"): IfFact("ge-0/0/0", "ge-0/0/0", "10.0.56.2", 29, "up", r6_oper,
                                                    r6_oper)}, now)
    f5 = NodeFacts("cml:r5", "R5")
    phys = "admin-down" if r5_admin == "down" else r5_oper
    f5.ifaces = Fact({iface_key("GigabitEthernet0/3"): IfFact("GigabitEthernet0/3", "Gi0/3", "10.0.56.1", 29,
                                                              r5_admin, r5_oper, phys)}, now)
    st, sa, sb, fa, fb = link_status(topo.links["kvm:0"], topo, {"kvm:R6": f6, "cml:r5": f5}, {}, now, 30)
    return st, sa, sb, fa, fb


def test_direct_cable_status_from_both_real_ends():
    from labdesk_app.facts import LinkKind, LinkSide
    st, sa, sb, fa, fb = _status()
    assert (sa, sb) == (LinkSide.UP, LinkSide.UP) and st.kind == LinkKind.UP
    assert (fa.name, fb.name) == ("ge-0/0/0", "GigabitEthernet0/3")


@pytest.mark.parametrize("kw,side_node", [({"r6_oper": "down"}, "kvm:R6"), ({"r5_admin": "down", "r5_oper": "down"},
                                                                            "cml:r5")])
def test_direct_cable_shows_the_end_that_is_down(kw, side_node):
    from labdesk_app.facts import LinkKind
    st = _status(**kw)[0]
    assert st.kind != LinkKind.UP and st.side_node == side_node
