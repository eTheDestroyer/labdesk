"""Routers on another PC inside a lab ("Runs on"): peers.json, port allocation, the state cache, adoption, and the
controller paths (create, cable to a host VM, console, start/stop, delete).  No SSH, no virsh: all faked."""
from __future__ import annotations

import json
import time

import pytest

from labdesk_app import config, kvm, peer, remote
from labdesk_app.cml_api import CMLError
from labdesk_app.controller import LabController

CONF = {"this_pc": "MissGuinness", "local_ip": "100.64.0.1", "udp_ports": [4789, 4791],
        "peers": [{"name": "MrGuinness", "ip": "100.64.0.2", "udp_ports": [20000, 20003]}]}


def _conf(**over):
    return remote.parse_conf({**CONF, **over})


# ------------------------------------------------------------------ peers.json

def test_parse_conf_ok():
    c = _conf()
    assert c.this_pc == "MissGuinness" and c.local_ip == "100.64.0.1" and c.my_ports == (4789, 4791)
    assert c.peer("MrGuinness").ip == "100.64.0.2" and c.peer_ports["MrGuinness"] == (20000, 20003)


@pytest.mark.parametrize("over", [{"local_ip": "192.168.1.5"}, {"local_ip": "nope"}, {"udp_ports": [80, 90]},
                                  {"udp_ports": [5000, 4000]}, {"udp_ports": "4789"},
                                  {"peers": [{"name": "X", "ip": "10.0.0.1"}]},
                                  {"peers": [{"name": "bad;name", "ip": "100.64.0.2"}]}])
def test_parse_conf_refuses(over):
    with pytest.raises(remote.RemoteError):
        _conf(**over)


def test_load_conf_missing_or_empty(tmp_path):
    assert remote.load_conf(tmp_path / "none.json") is None
    f = tmp_path / "p.json"
    f.write_text(json.dumps({**CONF, "peers": []}))
    assert remote.load_conf(f) is None
    f.write_text("{broken")
    with pytest.raises(remote.RemoteError):
        remote.load_conf(f)


def test_unknown_peer():
    with pytest.raises(remote.RemoteError):
        _conf().peer("Nobody")


# ------------------------------------------------------------------ ports

def test_allocate_skips_ports_used_in_any_lab():
    labs = {"a": {"remote": {"ld-r7": {"peer": "MrGuinness", "ports": [{"port": 0, "peer_port": 20000,
                                                                          "my_port": 4789}]}}},
            "b": {"kvm": {}}}
    got = remote.allocate(_conf(), "MrGuinness", 2, labs)
    assert got == [{"port": 0, "peer_port": 20001, "my_port": 4790}, {"port": 1, "peer_port": 20002, "my_port": 4791}]
    assert remote.free_my_ports(_conf(), labs) == 2


def test_allocate_runs_out_here_with_a_hint():
    with pytest.raises(remote.RemoteError, match="widen udp_ports"):
        remote.allocate(_conf(), "MrGuinness", 4, {})


def test_allocate_runs_out_there():
    c = _conf(udp_ports=[4000, 4010])
    c.peer_ports["MrGuinness"] = (20000, 20000)
    with pytest.raises(remote.RemoteError, match="no free cable ports"):
        remote.allocate(c, "MrGuinness", 2, {})


@pytest.mark.parametrize("n", [0, remote.MAX_PORTS + 1])
def test_allocate_port_count(n):
    with pytest.raises(remote.RemoteError):
        remote.allocate(_conf(udp_ports=[4000, 4010]), "MrGuinness", n, {})


def test_free_port():
    meta = {"ports": [{"port": 0}, {"port": 1}]}
    links = [{"b": "peer:ld-r8", "port": 0}, {"b": "peer:other", "port": 1}]
    assert remote.free_port(meta, links, "peer:ld-r8") == {"port": 1}
    assert remote.free_port(meta, links + [{"b": "peer:ld-r8", "port": 1}], "peer:ld-r8") is None


# ------------------------------------------------------------------ state cache

def _wait(pred, t=2.0):
    end = time.time() + t
    while time.time() < end and not pred():
        time.sleep(0.01)
    return pred()


def test_states_background_then_cached():
    calls = []

    def caller(p, action, timeout=0, **kw):
        calls.append(action)
        return {"ok": True, "routers": {"ld-r7": "running", "ld-r8": "exited"}}
    st = remote.RemoteStates(ttl=60, caller=caller)
    p = _conf().peer("MrGuinness")
    assert st.state(p, "ld-r7") == "unknown"              # never blocks: the first answer comes next poll
    assert _wait(lambda: st.state(p, "ld-r7") == "running")
    assert st.state(p, "ld-r8") == "stopped" and st.state(p, "ld-r9") == "missing"
    assert calls == ["info"]
    st.invalidate("MrGuinness")
    st.state(p, "ld-r7")
    assert _wait(lambda: len(calls) == 2)


def test_states_unreachable_pc():
    def caller(p, action, timeout=0, **kw):
        raise peer.PeerError("no answer from the agent: timed out")
    st = remote.RemoteStates(ttl=60, caller=caller)
    p = _conf().peer("MrGuinness")
    st.state(p, "ld-r7")
    assert _wait(lambda: st.state(p, "ld-r7") == "DISCONNECTED")
    assert "timed out" in st.error("MrGuinness")


# ------------------------------------------------------------------ adoption

def test_take_adoption_once(tmp_path):
    f = tmp_path / "adopt.json"
    f.write_text(json.dumps({"lab": "L1", "remote": {"ld-r7": {"peer": "MrGuinness", "label": "R7", "ports": []}},
                             "remote_links": [{"a": "kvm:R6", "b": "peer:ld-r7", "port": 0}],
                             "kvm_nics": {"R6": 3, "GONE": 5}}))
    lab = {"kvm": {"R6": {"kind": "vjunos", "nics": 2}}, "remote": {}, "remote_links": []}
    assert remote.take_adoption("OTHER", lab, f) == [] and f.exists()
    assert remote.take_adoption("L1", lab, f) == ["R7"]
    assert not f.exists()
    assert lab["remote"]["ld-r7"]["label"] == "R7" and len(lab["remote_links"]) == 1
    assert lab["kvm"]["R6"]["nics"] == 3 and "GONE" not in lab["kvm"]


# ------------------------------------------------------------------ controller

@pytest.fixture
def ctl(tmp_path, monkeypatch):
    from test_telemetry_engine import LAB, FakeClient

    class Client(FakeClient):
        def nodes(self, lab_id):
            return self.snapshot(lab_id).nodes

    pf = tmp_path / "peers.json"
    pf.write_text(json.dumps(CONF))
    monkeypatch.setattr(remote, "PEERS_FILE", pf)
    monkeypatch.setattr(remote, "ADOPT_FILE", tmp_path / "remote-adopt.json")
    monkeypatch.setattr(config, "STATE_FILE", tmp_path / "state.json")
    calls = []

    def fake_call(p, action, timeout=240, runner=None, **args):
        calls.append((p.name, action, args))
        if action == "info":
            return {"ok": True, "routers": {"ld-r8": "running"}}
        return {"ok": True}
    monkeypatch.setattr(peer, "call", fake_call)
    vm = {"state": "running", "macs": ["52:54:00:00:00:01"], "attached": []}

    def attach_udp(name, local_ip, lport, remote_ip, rport):
        vm["attached"].append((name, local_ip, lport, remote_ip, rport))
        vm["macs"].append("52:54:00:00:00:99")
        return vm["state"] == "running"
    monkeypatch.setattr(kvm, "attach_udp_nic", attach_udp)
    monkeypatch.setattr(kvm, "domstate", lambda name: vm["state"])
    monkeypatch.setattr(kvm, "network_users", lambda net: set())
    ran = []

    def fake_run(cmd, timeout=0, input_text=None):
        ran.append(cmd)
        if "domiflist" in cmd:
            return "\n".join(f" -  udp  -  virtio  {m}" for m in vm["macs"])
        return ""
    monkeypatch.setattr(kvm, "run", fake_run)
    c = LabController(Client(), config.State(tmp_path / "state.json"), telemetry=False)
    c.lab_id = LAB
    c.state.lab(LAB)["kvm"]["R6"] = {"kind": "vjunos", "x": 0, "y": 0, "nics": 2}
    c._fake = {"calls": calls, "vm": vm, "ran": ran}
    return c


def test_add_remote_router_creates_it_there(ctl):
    key = ctl.add_remote_router("MrGuinness", 10, 20, ports=2)
    assert key.startswith("peer:ld-r")
    name = key.split(":", 1)[1]
    who, action, args = ctl._fake["calls"][-1]
    assert (who, action) == ("MrGuinness", "frr_create") and args["name"] == name
    assert args["links"] == [{"port": 0, "lport": 20000, "rport": 4789}, {"port": 1, "lport": 20001, "rport": 4790}]
    meta = ctl.state.lab(ctl.lab_id)["remote"][name]
    assert meta["peer"] == "MrGuinness" and meta["x"] == 10 and len(meta["ports"]) == 2
    assert ctl.label_of(key) == meta["label"]
    ctl.move(key, 5, 6)
    assert meta["x"] == 5 and meta["y"] == 6


def test_add_remote_router_refuses_names(ctl):
    ctl.add_remote_router("MrGuinness", 0, 0, label="R8", ports=1)
    with pytest.raises(CMLError):
        ctl.add_remote_router("MrGuinness", 0, 0, label="R8", ports=1)
    with pytest.raises(CMLError):
        ctl.add_remote_router("MrGuinness", 0, 0, label="8bad", ports=1)
    with pytest.raises(remote.RemoteError):
        ctl.add_remote_router("Nobody", 0, 0, label="R9", ports=1)
    with pytest.raises(CMLError):
        ctl.add_device("frr", 0, 0)                       # needs a PC: add_remote_router


def test_cable_vm_to_remote_router(ctl):
    key = ctl.add_remote_router("MrGuinness", 0, 0, label="R8", ports=1)
    res = ctl.add_link("kvm:R6", key)
    assert ctl._fake["vm"]["attached"] == [("R6", "100.64.0.1", 4789, "100.64.0.2", 20000)]
    lab = ctl.state.lab(ctl.lab_id)
    rl = lab["remote_links"][0]
    assert rl == {"a": "kvm:R6", "label_a": "ge-0/0/1", "mac_a": "52:54:00:00:00:99", "b": key,
                  "label_b": "ge0", "port": 0}
    assert lab["kvm"]["R6"]["nics"] == 3
    assert res.link_key == "rl:0" and res.needs_restart == [("kvm:R6", "R6")]
    assert "MTU 1230" in res.text
    with pytest.raises(CMLError, match="no free port"):
        ctl.add_link(key, "kvm:R6")                        # either order; its only port is taken
    with pytest.raises(CMLError, match="CML nodes"):
        ctl.add_link(key, "cml:n1")
    ctl.delete_link("rl:0")
    assert lab["remote_links"] == []
    assert any("detach-interface" in c and "udp" in c and "52:54:00:00:00:99" in c for c in ctl._fake["ran"])


def test_poll_draws_remote_routers_and_cables(ctl):
    key = ctl.add_remote_router("MrGuinness", 1, 2, label="R8", ports=1)
    ctl.add_link("kvm:R6", key)
    ctl.remote_states = remote.RemoteStates(ttl=60, caller=lambda p, a, timeout=0, **k: {"routers": {"ld-r8": "running"}})
    ctl.poll()
    assert _wait(lambda: ctl.remote_states.state(remote.load_conf().peer("MrGuinness"), "ld-r8") == "running")
    view = ctl.poll()
    nv = next(n for n in view.nodes if n.key == key)
    assert nv.label == "R8" and nv.state == "running" and nv.dtype.key == "frr" and nv.raw["runs_on"] == "MrGuinness"
    lv = next(l for l in view.links if l.key == "rl:0")
    assert (lv.a, lv.b, lv.label_a, lv.label_b, lv.dashed) == ("kvm:R6", key, "ge-0/0/1", "ge0", False)


def test_poll_adopts_a_router_made_before(ctl):
    remote.ADOPT_FILE.write_text(json.dumps({
        "lab": ctl.lab_id, "kvm_nics": {"R6": 3},
        "remote": {"ld-r7": {"peer": "MrGuinness", "label": "R7", "kind": "frr", "x": 0, "y": 0,
                             "ports": [{"port": 0, "peer_port": 20001, "my_port": 4789}]}},
        "remote_links": [{"a": "kvm:R6", "label_a": "ge-0/0/1", "mac_a": "52:54:00:1b:00:77", "b": "peer:ld-r7",
                          "label_b": "ge0", "port": 0}]}))
    view = ctl.poll()
    assert any(n.key == "peer:ld-r7" and n.label == "R7" for n in view.nodes)
    assert not remote.ADOPT_FILE.exists()
    saved = json.loads(config.STATE_FILE.read_text())
    assert "ld-r7" in saved["labs"][ctl.lab_id]["remote"]
    # its ports count as used: the next router gets others
    key = ctl.add_remote_router("MrGuinness", 0, 0, label="R8", ports=1)
    assert ctl.state.lab(ctl.lab_id)["remote"][key[5:]]["ports"] == [{"port": 0, "peer_port": 20000,
                                                                       "my_port": 4790}]


def test_console_start_stop_delete(ctl):
    key = ctl.add_remote_router("MrGuinness", 0, 0, label="R8", ports=1)
    ctl.add_link("kvm:R6", key)
    cmd = ctl.console_command(key)
    assert cmd.argv[0] == "ssh" and "-tt" in cmd.argv and "labdesk-agent@100.64.0.2" in cmd.argv
    assert json.loads(cmd.argv[-1]) == {"action": "frr_console", "name": "ld-r8"}
    assert cmd.meta["kind"] == "peer" and "MrGuinness" in cmd.title
    ctl.start(key)
    ctl.stop(key)
    ctl.delete(key)
    actions = [a for _, a, _ in ctl._fake["calls"]]
    assert actions[-3:] == ["frr_start", "frr_stop", "frr_delete"]
    lab = ctl.state.lab(ctl.lab_id)
    assert lab["remote"] == {} and lab["remote_links"] == []
    with pytest.raises(CMLError):
        ctl.rename(key, "R9")


def test_deleting_the_vm_drops_its_remote_cables(ctl, monkeypatch):
    monkeypatch.setattr(kvm, "delete_vm", lambda name: None)
    key = ctl.add_remote_router("MrGuinness", 0, 0, label="R8", ports=1)
    ctl.add_link("kvm:R6", key)
    ctl.delete("kvm:R6")
    lab = ctl.state.lab(ctl.lab_id)
    assert lab["remote_links"] == [] and "ld-r8" in lab["remote"]


def test_restart_vm_clean_then_start(ctl, monkeypatch):
    seq = []
    state = {"s": "running"}

    def stop(name, force=True):
        seq.append(("stop", force))
        state["s"] = "stopped"
    monkeypatch.setattr(kvm, "domstate", lambda name: state["s"])
    monkeypatch.setattr(kvm, "stop_vm", stop)
    monkeypatch.setattr(kvm, "start_vm", lambda name: seq.append(("start",)))
    ctl.restart_vm("kvm:R6")
    assert seq == [("stop", False), ("start",)]
    with pytest.raises(CMLError):
        ctl.restart_vm("cml:n1")
