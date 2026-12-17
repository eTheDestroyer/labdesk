import json
import re

import pytest

from labdesk_app.cml_api import CMLClient, CMLError, NodeLockedError, NoFreeInterface, short_ifname

SECRET = "s3cr3t-Pa55"


class FakeCML:
    """Minimal fake of the CML REST API, used as the client's transport."""

    def __init__(self):
        self.calls = []
        self.token_n = 0
        self.expire_next = False
        self.ifaces = {}       # node -> list of iface dicts
        self.locked = set()
        self.links = []
        self.nodes = {}

    def __call__(self, method, url, body, headers, timeout):
        path = url.split("/api/v0", 1)[1]
        data = json.loads(body) if body else None
        self.calls.append((method, path, data, headers.get("Authorization")))
        if path == "/authenticate":
            if data != {"username": "admin", "password": SECRET}:
                return 403, b'{"description": "bad creds"}'
            self.token_n += 1
            return 200, json.dumps(f"tok{self.token_n}").encode()
        if headers.get("Authorization") != f"Bearer tok{self.token_n}" or self.expire_next:
            self.expire_next = False
            return 401, b'{"description": "expired"}'
        m = re.fullmatch(r"/labs/L1/nodes/(\w+)/interfaces\?data=true", path)
        if m:
            return 200, json.dumps(self.ifaces.get(m.group(1), [])).encode()
        if path == "/labs/L1/interfaces" and method == "POST":
            node = data["node"]
            if node in self.locked:
                return 400, b'{"description": "Node is locked: wipe node disks first"}'
            existing = self.ifaces.setdefault(node, [])
            created = []
            for s in range(len(existing), data["slot"] + 1):
                it = {"id": f"{node}-i{s}", "slot": s, "label": f"GigabitEthernet0/{s}", "type": "physical",
                      "is_connected": False, "node": node}
                existing.append(it)
                created.append(it)
            return 200, json.dumps(created).encode()
        if path == "/labs/L1/links" and method == "POST":
            self.links.append(data)
            for lst in self.ifaces.values():
                for it in lst:
                    if it["id"] in (data["src_int"], data["dst_int"]):
                        it["is_connected"] = True
            return 200, json.dumps({"id": f"link{len(self.links)}"}).encode()
        if path == "/node_definitions":
            return 200, json.dumps([{"id": "iosv", "device": {"interfaces": {"physical": [
                f"GigabitEthernet0/{i}" for i in range(4)]}}}]).encode()
        if path.startswith("/labs/L1/nodes?populate_interfaces=true") and method == "POST":
            self.nodes["n9"] = dict(data, id="n9")
            return 200, b'{"id": "n9"}'
        if path == "/labs/L1/nodes/n9":
            return 200, json.dumps(self.nodes["n9"]).encode()
        if re.fullmatch(r"/labs/L1/nodes/\w+/keys/console\?line=0", path):
            return 200, b'"0f1e2d3c-4b5a-4968-8776-655443322110"'
        return 404, b'{"description": "not found"}'


@pytest.fixture
def env(tmp_path):
    p = tmp_path / "creds.env"
    p.write_text(f"# comment\nCML_ADMIN_USER=admin\nCML_ADMIN_PASS='{SECRET}'\n")
    return p


@pytest.fixture
def fake():
    return FakeCML()


@pytest.fixture
def client(env, fake):
    return CMLClient(host="cml.test", cred_file=env, transport=fake)


def node(nid, nd="iosv", label=None):
    return {"id": nid, "node_definition": nd, "label": label or nid.upper()}


def test_auth_and_reauth_on_401(client, fake):
    fake.ifaces["r1"] = []
    assert client.node_interfaces("L1", "r1") == []
    assert fake.token_n == 1
    fake.expire_next = True
    client.node_interfaces("L1", "r1")
    assert fake.token_n == 2                      # re-authenticated exactly once


def test_bad_credentials_message_has_no_secret(tmp_path, fake):
    p = tmp_path / "c.env"
    p.write_text("CML_ADMIN_USER=admin\nCML_ADMIN_PASS=wrong-one\n")
    c = CMLClient(host="x", cred_file=p, transport=fake)
    with pytest.raises(CMLError) as ei:
        c.node_interfaces("L1", "r1")
    assert "wrong-one" not in str(ei.value)
    assert "authentication failed" in str(ei.value)


def test_secret_never_in_errors(client, fake):
    with pytest.raises(CMLError) as ei:
        client.get("/does-not-exist")
    assert SECRET not in str(ei.value)
    assert ei.value.status == 404


def test_next_free_interface_prefers_lowest_unconnected(client, fake):
    fake.ifaces["r1"] = [
        {"id": "a", "slot": 0, "type": "physical", "is_connected": True, "label": "Gi0/0"},
        {"id": "lo", "slot": None, "type": "loopback", "is_connected": False, "label": "Loopback0"},
        {"id": "c", "slot": 2, "type": "physical", "is_connected": False, "label": "Gi0/2"},
        {"id": "b", "slot": 1, "type": "physical", "is_connected": False, "label": "Gi0/1"},
    ]
    assert client.next_free_interface("L1", node("r1"))["id"] == "b"


def test_next_free_interface_creates_and_picks_requested_slot(client, fake):
    fake.ifaces["r1"] = [{"id": "x0", "slot": 0, "type": "physical", "is_connected": True, "label": "Gi0/0"}]
    it = client.next_free_interface("L1", node("r1"))
    assert it["slot"] == 1
    post = [c for c in fake.calls if c[0] == "POST" and c[1] == "/labs/L1/interfaces"]
    assert post[-1][2] == {"node": "r1", "slot": 1}


def test_interface_create_returns_list_pick_matching_slot(client, fake):
    fake.ifaces["r1"] = []
    it = client.create_interface("L1", "r1", 3)      # fake returns slots 0..3
    assert it["slot"] == 3


def test_locked_node_raises_node_locked(client, fake):
    fake.ifaces["r1"] = [{"id": "x0", "slot": 0, "type": "physical", "is_connected": True, "label": "Gi0/0"}]
    fake.locked.add("r1")
    with pytest.raises(NodeLockedError) as ei:
        client.next_free_interface("L1", node("r1", label="R1"))
    assert ei.value.node_label == "R1"


def test_no_free_interface_when_all_slots_used(client, fake):
    fake.ifaces["r1"] = [{"id": f"x{i}", "slot": i, "type": "physical", "is_connected": True,
                          "label": f"Gi0/{i}"} for i in range(4)]
    with pytest.raises(NoFreeInterface):
        client.next_free_interface("L1", node("r1"))


def test_link_nodes_uses_free_interfaces(client, fake):
    fake.ifaces["r1"] = [{"id": "r1-i0", "slot": 0, "type": "physical", "is_connected": False, "label": "Gi0/0"}]
    fake.ifaces["r2"] = [{"id": "r2-i0", "slot": 0, "type": "physical", "is_connected": True, "label": "Gi0/0"}]
    link, ia, ib = client.link_nodes("L1", node("r1"), node("r2"))
    assert fake.links[-1] == {"src_int": "r1-i0", "dst_int": "r2-i1"}
    assert ib["slot"] == 1 and link["id"] == "link1"


def test_create_node_validates_label_and_sends_payload(client, fake):
    with pytest.raises(ValueError):
        client.create_node("L1", "bad label;rm", "iosv", 0, 0)
    n = client.create_node("L1", "R1", "iosv", 10.7, -5, "hostname R1")
    assert n["label"] == "R1"
    post = [c for c in fake.calls if c[0] == "POST" and "populate_interfaces" in c[1]][-1]
    assert post[2] == {"label": "R1", "node_definition": "iosv", "x": 10, "y": -5, "configuration": "hostname R1"}


def test_console_key_is_validated_uuid(client, fake):
    assert client.console_key("L1", "n1") == "0f1e2d3c-4b5a-4968-8776-655443322110"


def test_path_components_are_quoted(client, fake):
    with pytest.raises(CMLError):
        client.node_state("L1", "../../system")
    assert any("..%2F..%2Fsystem" in c[1] for c in fake.calls)


@pytest.mark.parametrize("long,short", [("GigabitEthernet0/1", "Gi0/1"), ("Ethernet0/0", "E0/0"),
                                        ("port3", "p3"), ("eth0", "eth0"), ("", "")])
def test_short_ifname(long, short):
    assert short_ifname(long) == short


def test_new_link_on_a_running_router_starts_its_port_live_instead_of_a_wipe():
    """CML leaves a port that was not cabled at boot STOPPED: the cable is up, the router sees nothing.
    Starting the port is enough (verified on CML 2.10.1); only a port that will not start needs a wipe."""
    from labdesk_app.cml_api import CMLError, plug_in_live

    class Stub:
        def __init__(self, refuse=()):
            self.calls, self.refuse = [], set(refuse)

        def start_interface(self, lab, iid):
            self.calls.append(("iface", iid))
            if iid in self.refuse:
                raise CMLError("nope", 400)

        def start_link(self, lab, lid):
            self.calls.append(("link", lid))

    r3 = {"id": "r3", "label": "R3", "state": "BOOTED"}
    r4 = {"id": "r4", "label": "R4", "state": "DEFINED_ON_CORE"}
    r1 = {"id": "r1", "label": "R1", "state": "BOOTED"}
    stopped = {"id": "i-r3", "state": "STOPPED"}
    st = Stub()
    assert plug_in_live(st, "L", {"id": "k1", "state": "DEFINED_ON_CORE"}, [(r4, {"id": "i-r4"}), (r3, stopped)]) == []
    assert st.calls == [("iface", "i-r3")]                     # R4 is off: its port starts with it; no link start
    st = Stub()
    plug_in_live(st, "L", {"id": "k2", "state": "STARTED"}, [(r1, {"id": "i-r1", "state": "STARTED"}), (r3, stopped)])
    assert st.calls == [("iface", "i-r3")]                     # already started port and link are left alone
    st = Stub()
    plug_in_live(st, "L", {"id": "k3", "state": "DEFINED_ON_CORE"}, [(r1, {"id": "i-r1", "state": "STOPPED"}),
                                                                      (r3, stopped)])
    assert st.calls == [("iface", "i-r1"), ("iface", "i-r3"), ("link", "k3")]
    st = Stub(refuse={"i-r3"})
    assert plug_in_live(st, "L", {"id": "k4", "state": "STARTED"}, [(r1, {"id": "i-r1"}), (r3, stopped)]) == [r3]


def test_add_link_asks_for_a_wipe_only_when_the_port_will_not_start(tmp_path, monkeypatch):
    from labdesk_app import config
    from labdesk_app.cml_api import CMLError
    from labdesk_app.controller import LabController
    nodes = {"r3": {"id": "r3", "label": "R3", "state": "BOOTED", "node_definition": "iosv"},
             "r4": {"id": "r4", "label": "R4", "state": "BOOTED", "node_definition": "iosv"}}

    class Stub:
        refuse = False

        def node(self, lab, nid):
            return dict(nodes[nid])

        def link_nodes(self, lab, a, b):
            return ({"id": "k1", "state": "STARTED"}, {"id": "i-" + a["id"], "label": "GigabitEthernet0/1",
                                                       "state": "STOPPED"},
                    {"id": "i-" + b["id"], "label": "GigabitEthernet0/0", "state": "STARTED"})

        def start_interface(self, lab, iid):
            if self.refuse:
                raise CMLError("locked", 409)

        def start_link(self, lab, lid):
            pass

    monkeypatch.setattr(config, "STATE_FILE", tmp_path / "state.json")
    st = Stub()
    c = LabController(st, config.State(tmp_path / "state.json"), telemetry=False)
    c.lab_id = "L"
    res = c.add_link("cml:r3", "cml:r4")
    assert res.needs_restart == [] and "R3 Gi0/1 <-> R4 Gi0/0" in res.text
    st.refuse = True
    assert c.add_link("cml:r3", "cml:r4").needs_restart == [("cml:r3", "R3")]


def test_poll_plugs_in_a_port_cml_left_off_under_a_live_cable(tmp_path, monkeypatch):
    """Juniper Lab, 17 Dec: SW1/R4 cabled after boot -> links STARTED but R4 Gi0/0, SW1 Gi0/0-2 and R1 Gi0/2
    STOPPED; R4 'no shutdown' answered 'changed state to down'.  The poll now starts such ports itself, once a
    minute at most, and leaves a pulled cable (link STOPPED) and a node that is still booting alone."""
    from labdesk_app import config
    from labdesk_app.cml_api import Snapshot, unplugged_ports
    from labdesk_app.controller import LabController

    def lab(link_state="STARTED", sw_state="BOOTED"):
        nodes = [{"id": "r4", "label": "R4", "state": "BOOTED", "node_definition": "iosv", "x": 0, "y": 0},
                 {"id": "sw", "label": "SW1", "state": sw_state, "node_definition": "iosvl2", "x": 0, "y": 0}]
        ifaces = [{"id": "i-r4", "node": "r4", "label": "GigabitEthernet0/0", "state": "STOPPED"},
                  {"id": "i-sw", "node": "sw", "label": "GigabitEthernet0/1", "state": "STOPPED"}]
        links = [{"id": "k1", "state": link_state, "interface_a": "i-r4", "interface_b": "i-sw",
                  "node_a": "r4", "node_b": "sw"}]
        return nodes, links, ifaces

    assert [(n["label"], i["id"]) for n, i in unplugged_ports(*lab())] == [("R4", "i-r4"), ("SW1", "i-sw")]
    assert unplugged_ports(*lab(link_state="STOPPED")) == []
    assert unplugged_ports(*lab(sw_state="DEFINED_ON_CORE")) == []
    assert [i["id"] for _, i in unplugged_ports(*lab(sw_state="STARTED"))] == ["i-r4"]   # SW1 still booting

    class Stub:
        def __init__(self):
            self.started = []

        def snapshot(self, lab_id, with_total=True):
            n, l, i = lab()
            for x in i:
                if x["id"] in self.started:
                    x["state"] = "STARTED"
            return Snapshot({"lab_title": "J", "state": "STARTED"}, n, l, i, 2)

        def start_interface(self, lab_id, iid):
            self.started.append(iid)

    monkeypatch.setattr(config, "STATE_FILE", tmp_path / "state.json")
    st = Stub()
    c = LabController(st, config.State(tmp_path / "state.json"), telemetry=False)
    c.lab_id, c.first_login_backfill = "L", False
    c.poll()
    assert st.started == ["i-r4", "i-sw"]
    assert c.pop_ports_plugged() == ["R4 Gi0/0", "SW1 Gi0/1"] and c.pop_ports_plugged() == []
    c._force_full = True
    c.poll()
    assert st.started == ["i-r4", "i-sw"]                     # now STARTED: nothing more to do
