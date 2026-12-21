"""Cross-PC routers: the peer agent (forced command), the ld-net root helper and LabDesk's client.
Nothing runs virsh, ip or ssh: command builders and fakes only."""
import importlib.machinery
import importlib.util
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from labdesk_app import peer as P

HOST = Path(__file__).resolve().parents[1] / "host" / "labdesk-agent"


def load(name, file):
    loader = importlib.machinery.SourceFileLoader(name, str(HOST / file))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


A = load("peer_agent", "peer_agent.py")
N = load("ld_net", "ld-net")
CONF = {"controller_ip": "100.64.0.1", "local_ip": "100.64.0.2", "pool": "default",
        "images": {"vjunos": "labdesk-base-vJunos-router-26.2R1.7.qcow2"}, "max_vms": 2, "reserve_mb": 2048}


# ------------------------------------------------------------------ agent: input checks


@pytest.mark.parametrize("vm", ["ld-r7", "ld-r6-remote", "ld-a"])
def test_agent_vm_names_ok(vm):
    assert A.vm_name(vm) == vm


@pytest.mark.parametrize("vm", ["r7", "ld-", "ld-R7", "ld-r7;reboot", "ld-../x", "cml-controller", "ld-" + "a" * 30,
                                None, 7])
def test_agent_vm_names_refused(vm):
    with pytest.raises(A.AgentError):
        A.vm_name(vm)


@pytest.mark.parametrize("v", [9999, 20000, "10001", True, 10000.5, None])
def test_agent_vni_refused(v):
    with pytest.raises(A.AgentError):
        A.vni_of(v)


def test_agent_builders():
    cmd = A.build_install(CONF, "ld-r7", "vjunos", 3)
    assert cmd[:3] == ["virt-install", "--connect", "qemu:///system"] and "--name" in cmd
    nets = [cmd[i + 1] for i, x in enumerate(cmd) if x == "--network"]
    assert nets == ["network=default,model=virtio"] + ["network=labdesk-unused,model=virtio"] * 3
    ov = A.build_overlay(CONF, "ld-r7", "vjunos", 123)
    assert ov[3:7] == ["vol-create-as", "default", "ld-r7.qcow2", "123"]
    assert ov[ov.index("--backing-vol") + 1] == CONF["images"]["vjunos"]
    with pytest.raises(A.AgentError):
        A.build_overlay({**CONF, "images": {"vjunos": "../../etc/shadow"}}, "ld-r7", "vjunos", 1)
    assert "<forward" not in A.isolated_xml("labdesk-x10001") and "<ip" not in A.isolated_xml("labdesk-x10001")
    with pytest.raises(A.AgentError):
        A.isolated_xml("default")


# ------------------------------------------------------------------ agent: actions (fake virsh)


class FakeHost:
    def __init__(self, vms=None, avail=20000):
        self.vms, self.avail, self.cmds = dict(vms or {}), avail, []

    def run(self, cmd, timeout=120, input_text=None):
        self.cmds.append((cmd, input_text))
        if cmd[:3] == ["virsh", "-c", "qemu:///system"]:
            sub = cmd[3]
            if sub == "list":
                return "\n".join(self.vms) + "\n"
            if sub == "net-info":
                return "Name: x\nActive: yes\nBridge: virbr9\n"
            if sub == "vol-info":
                return "Name: base\nCapacity: 4294967296 bytes\n"
            if sub == "domiflist":
                return ("Interface Type Source Model MAC\n-----\n"
                        " -  network  default  virtio  52:54:00:00:00:01\n"
                        " -  network  labdesk-unused  virtio  52:54:00:00:00:02\n"
                        " -  network  labdesk-unused  virtio  52:54:00:00:00:03\n")
        return ""


@pytest.fixture
def host(monkeypatch):
    h = FakeHost({"ld-r7": "running", "other-vm": "running"})
    monkeypatch.setattr(A, "run", h.run)
    monkeypatch.setattr(A, "domstate", lambda vm: h.vms.get(vm, "missing"))
    monkeypatch.setattr(A, "meminfo", lambda: {"MemTotal": 32000, "MemAvailable": h.avail})
    return h


def test_info_lists_only_ld_vms(host):
    r = A.do({"action": "info"}, CONF)
    assert r["vms"] == {"ld-r7": "running"} and r["kinds"] == ["vjunos"]


def test_vm_create_checks_memory_limit_and_existing(host):
    with pytest.raises(A.AgentError, match="already exists"):
        A.do({"action": "vm_create", "vm": "ld-r7", "kind": "vjunos"}, CONF)
    host.avail = 6000
    with pytest.raises(A.AgentError, match="memory"):
        A.do({"action": "vm_create", "vm": "ld-r8", "kind": "vjunos"}, CONF)
    host.avail = 20000
    A.do({"action": "vm_create", "vm": "ld-r8", "kind": "vjunos", "nics": 2}, CONF)
    assert any(c[0][0] == "virt-install" for c in host.cmds)
    host.vms["ld-r8"] = "stopped"
    with pytest.raises(A.AgentError, match="maximum"):
        A.do({"action": "vm_create", "vm": "ld-r9", "kind": "vjunos"}, CONF)
    with pytest.raises(A.AgentError, match="kind"):
        A.do({"action": "vm_create", "vm": "ld-r9", "kind": "csr1000v"}, {**CONF, "max_vms": 9})


def test_vm_actions_only_on_ld_vms(host):
    with pytest.raises(A.AgentError):
        A.do({"action": "vm_stop", "vm": "other-vm"}, CONF)
    A.do({"action": "vm_stop", "vm": "ld-r7"}, CONF)
    assert host.cmds[-1][0][3:] == ["destroy", "ld-r7"]
    with pytest.raises(A.AgentError, match="does not exist"):
        A.do({"action": "vm_start", "vm": "ld-r99"}, CONF)


def test_link_up_moves_the_nic_and_calls_ld_net(host):
    r = A.do({"action": "link_up", "vni": 10001, "vm": "ld-r7", "nic": 1}, CONF)
    assert r["network"] == "labdesk-x10001"
    upd = next(c for c in host.cmds if c[0][3] == "update-device")
    assert "52:54:00:00:00:02" in upd[1] and "labdesk-x10001" in upd[1] and "--live" in upd[0]
    assert host.cmds[-1][0] == ["sudo", "-n", "/opt/labdesk-agent/ld-net", "up", "10001"]
    with pytest.raises(A.AgentError, match="no data NIC"):
        A.do({"action": "link_up", "vni": 10002, "vm": "ld-r7", "nic": 5}, CONF)
    with pytest.raises(A.AgentError):
        A.do({"action": "link_up", "vni": "10001; reboot", "vm": "ld-r7", "nic": 1}, CONF)


def test_unknown_action_and_main_json(host, monkeypatch, capsys):
    with pytest.raises(A.AgentError):
        A.do({"action": "shell", "cmd": "id"}, CONF)
    monkeypatch.setattr(A, "load_conf", lambda: CONF)
    for raw, ok in (('{"action":"info"}', True), ("id; cat /etc/shadow", False), ('["info"]', False),
                    ('{"action":"x"}', False), ("{" * 5000, False)):
        monkeypatch.setenv("SSH_ORIGINAL_COMMAND", raw)
        assert (A.main() == 0) is ok
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is ok


# ------------------------------------------------------------------ ld-net


def test_ld_net_vni_bridge_and_commands(tmp_path):
    for bad in ("9999", "20000", "1e4", "10001;x", "", "010001"):
        with pytest.raises(N.NetError):
            N.parse_vni(bad)
    assert N.parse_vni("10001") == 10001
    assert N.parse_bridge("Name: labdesk-x10001\nBridge:         virbr7\n") == "virbr7"
    with pytest.raises(N.NetError):
        N.parse_bridge("Bridge: br0; ip link del eth0\n")
    p = tmp_path / "net.json"
    p.write_text(json.dumps({"local_ip": "100.64.0.2", "remote_ip": "100.64.0.1"}))
    conf = N.load(str(p))
    cmds = N.up_cmds(10001, conf, "virbr7", exists=False)
    assert cmds[0] == ["ip", "link", "add", "ldvx10001", "type", "vxlan", "id", "10001", "local", "100.64.0.2",
                       "remote", "100.64.0.1", "dstport", "4789", "dev", "tailscale0"]
    assert ["ip", "link", "set", "ldvx10001", "mtu", "1230"] in cmds and cmds[-1][-1] == "up"
    assert N.up_cmds(10001, conf, "virbr7", exists=True)[0][3] == "ldvx10001"
    p.write_text(json.dumps({"local_ip": "100.64.0.2", "remote_ip": "evil;host"}))
    with pytest.raises(ValueError):
        N.load(str(p))


def test_ld_net_usage():
    assert N.main([]) == 1 and N.main(["up"]) == 1 and N.main(["exec", "10001"]) == 1


# ------------------------------------------------------------------ LabDesk client


def test_peer_and_vm_names():
    with pytest.raises(P.PeerError):
        P.Peer("MrGuinness", "192.168.1.34")                       # Tailscale addresses only
    with pytest.raises(P.PeerError):
        P.Peer("x; y", "100.64.0.2")
    assert P.vm_name("R7") == "ld-r7" and P.vm_name("Edge R 2") == "ld-edge-r-2"


def test_ssh_argv_is_locked_down():
    argv = P.ssh_argv(P.Peer("MrGuinness", "100.64.0.2"), {"action": "info"})
    joined = " ".join(argv)
    for opt in ("StrictHostKeyChecking=yes", "BatchMode=yes", "IdentitiesOnly=yes", "ForwardAgent=no",
                "ClearAllForwardings=yes", "labdesk_known_hosts"):
        assert opt in joined
    assert argv[-2] == "labdesk-agent@100.64.0.2" and json.loads(argv[-1]) == {"action": "info"}
    assert "-tt" in P.console_argv(P.Peer("M", "100.64.0.2"), "ld-r7")
    with pytest.raises(P.PeerError):
        P.console_argv(P.Peer("M", "100.64.0.2"), "ld-r7; id")


def test_parse_reply_errors():
    assert P.parse_reply('{"ok": true, "x": 1}\n')["x"] == 1
    with pytest.raises(P.PeerError, match="refused"):
        P.parse_reply("", "labdesk-agent@100.64.0.2: Permission denied (publickey).", 255)
    with pytest.raises(P.PeerError, match="known_hosts"):
        P.parse_reply("", "Host key verification failed.", 255)
    with pytest.raises(P.PeerError, match="memory"):
        P.parse_reply('{"ok": false, "error": "not enough free memory"}')


def test_client_to_agent_end_to_end(host, monkeypatch, capsys):
    """The client's argv -> what sshd would hand the forced command -> the agent's JSON -> the client."""
    monkeypatch.setattr(A, "load_conf", lambda: CONF)

    def fake_ssh(argv, **kw):
        monkeypatch.setenv("SSH_ORIGINAL_COMMAND", argv[-1])
        code = A.main()
        return NS(stdout=capsys.readouterr().out, stderr="", returncode=code)
    peer = P.Peer("MrGuinness", "100.64.0.2")
    assert P.call(peer, "info", runner=fake_ssh)["vms"] == {"ld-r7": "running"}
    with pytest.raises(P.PeerError, match="does not exist"):
        P.call(peer, "vm_start", vm="ld-r42", runner=fake_ssh)


def test_local_net_and_vni():
    assert P.local_net_argv("up", 10001) == ["sudo", "-n", "/opt/labdesk-agent/ld-net", "up", "10001"]
    with pytest.raises(P.PeerError):
        P.local_net_argv("del", 10001)
    with pytest.raises(P.PeerError):
        P.local_net_argv("up", 42)
    assert P.next_vni({10000, 10001}) == 10002
    with pytest.raises(P.PeerError, match="not installed"):
        P.local_net("up", 10001, runner=lambda *a, **k: NS(returncode=1, stdout="",
                                                             stderr="sudo: a password is required"))


# ------------------------------------------------------------------ FRR routers in Docker (no KVM)

B = load("udp_bridge", "udp_bridge.py")
FCONF = {**CONF, "libvirt": False, "frr": {"image": "quay.io/frrouting/frr:10.2.1", "wire_image": "python:3.13-alpine",
                                          "udp_ports": [20000, 20099], "max_routers": 2}}


class FakeDocker:
    def __init__(self, ctrs=None):
        self.ctrs, self.cmds, self.labels = dict(ctrs or {}), [], {}

    def run(self, cmd, timeout=120, input_text=None):
        self.cmds.append(cmd)
        if cmd[0] != "docker":
            return ""
        if cmd[1] == "ps":
            return "\n".join(c for c in self.ctrs if not c.endswith("-wire")) + "\n"
        if cmd[1] == "inspect":
            if cmd[-1] not in self.ctrs:
                raise A.AgentError("No such object")
            label = self.labels.get(cmd[-1], "wire" if cmd[-1].endswith("-wire") else "router")
            return f"{self.ctrs[cmd[-1]]} {label}\n"
        if cmd[1] == "create":
            self.ctrs[cmd[cmd.index("--name") + 1]] = "created"
        if cmd[1] == "start":
            self.ctrs[cmd[2]] = "running"
        if cmd[1] == "rm":
            self.ctrs.pop(cmd[-1], None)
        return ""


@pytest.fixture
def dock(monkeypatch):
    d = FakeDocker()
    monkeypatch.setattr(A, "run", d.run)
    monkeypatch.setattr(A, "meminfo", lambda: {"MemTotal": 15000, "MemAvailable": 8000})
    return d


def test_frr_create_publishes_on_tailscale_only_and_wires_to_controller(dock):
    r = A.do({"action": "frr_create", "name": "ld-r7", "hostname": "R7",
              "links": [{"port": 0, "lport": 20001, "rport": 4789}]}, FCONF)
    assert r["state"] == "running" and r["ports"] == ["ge0"]
    create = next(c for c in dock.cmds if c[:2] == ["docker", "create"] and "ld-r7" in c and "--hostname" in c)
    assert "100.64.0.2:20001:20001/udp" in create and "--privileged" not in create
    assert create[-1] == "quay.io/frrouting/frr:10.2.1"
    wire = next(c for c in dock.cmds if c[:2] == ["docker", "create"] and "ld-r7-wire" in c)
    assert "container:ld-r7" in wire and wire[-1] == "ge0:20001:100.64.0.1:4789"
    assert ["docker", "cp"] == next(c for c in dock.cmds if c[1] == "cp")[:2]
    assert A.do({"action": "info"}, FCONF)["routers"] == {"ld-r7": "running"}


@pytest.mark.parametrize("links,msg", [
    ([{"port": 0, "lport": 30000, "rport": 4789}], "lport"),       # outside the agent's UDP range
    ([{"port": 9, "lport": 20001, "rport": 4789}], "port"),
    ([{"port": 0, "lport": 20001, "rport": 4789}, {"port": 0, "lport": 20002, "rport": 4790}], "duplicate"),
    ([], "links"),
    ("ge0:1:2:3", "links"),
])
def test_frr_create_refuses_bad_links(dock, links, msg):
    with pytest.raises(A.AgentError, match=msg):
        A.do({"action": "frr_create", "name": "ld-r7", "hostname": "R7", "links": links}, FCONF)


def test_frr_names_limits_and_disabled(dock):
    good = [{"port": 0, "lport": 20001, "rport": 4789}]
    with pytest.raises(A.AgentError):
        A.do({"action": "frr_create", "name": "r7", "hostname": "R7", "links": good}, FCONF)
    with pytest.raises(A.AgentError, match="hostname"):
        A.do({"action": "frr_create", "name": "ld-r7", "hostname": "R7; id", "links": good}, FCONF)
    with pytest.raises(A.AgentError, match="not enabled"):
        A.do({"action": "frr_state", "name": "ld-r7"}, {**FCONF, "frr": None})
    dock.ctrs = {"ld-a": "running", "ld-b": "running"}
    with pytest.raises(A.AgentError, match="maximum"):
        A.do({"action": "frr_create", "name": "ld-r7", "hostname": "R7", "links": good}, FCONF)
    with pytest.raises(A.AgentError, match="does not exist"):
        A.do({"action": "frr_stop", "name": "ld-zz"}, FCONF)
    A.do({"action": "frr_delete", "name": "ld-a"}, FCONF)
    assert ["docker", "rm", "-f", "ld-a-wire"] in dock.cmds and "ld-a" not in dock.ctrs


@pytest.mark.parametrize("arg", ["ge0:20001:100.64.0.1:4789", "ge7:65535:10.0.0.1:1024"])
def test_bridge_args_ok(arg):
    assert B.parse(arg)[0].startswith("ge")


@pytest.mark.parametrize("arg", ["eth0:20001:100.64.0.1:4789", "ge0:80:100.64.0.1:4789", "ge0:20001:999.1.1.1:4789",
                                 "ge0:20001:100.64.0.1", "ge0;id:1:2:3"])
def test_bridge_args_refused(arg):
    with pytest.raises(ValueError):
        B.parse(arg)


def test_udp_nic_xml():
    from labdesk_app import kvm
    x = kvm.udp_nic_xml("100.64.0.1", 4789, "100.64.0.2", 20001)
    assert "type='udp'" in x and "address='100.64.0.2' port='20001'" in x and "address='100.64.0.1' port='4789'" in x
    for bad in (("1.2.3", 4789, "100.64.0.2", 20001), ("100.64.0.1", 80, "100.64.0.2", 20001),
                ("100.64.0.1", 4789, "x'/><evil", 20001)):
        with pytest.raises(Exception):
            kvm.udp_nic_xml(*bad)


def test_client_creates_frr_through_the_agent(dock, monkeypatch, capsys):
    monkeypatch.setattr(A, "load_conf", lambda: FCONF)

    def fake_ssh(argv, **kw):
        monkeypatch.setenv("SSH_ORIGINAL_COMMAND", argv[-1])
        code = A.main()
        return NS(stdout=capsys.readouterr().out, stderr="", returncode=code)
    r = P.create_frr(P.Peer("MrGuinness", "100.64.0.2"), "R7", [(0, 20001, 4789)], runner=fake_ssh)
    assert r["name"] == "ld-r7" and r["ports"] == ["ge0"]
    assert P.frr_console_argv(P.Peer("M", "100.64.0.2"), "R7")[-1] == '{"action":"frr_console","name":"ld-r7"}'


def test_frr_refuses_containers_labdesk_did_not_make(dock):
    dock.ctrs = {"ld-db": "running", "ld-r7": "running", "ld-r7-wire": "running"}
    dock.labels = {"ld-db": "<no value>", "ld-r7-wire": "<no value>"}
    for action in ("frr_stop", "frr_delete", "frr_console", "frr_state"):
        with pytest.raises(A.AgentError, match="not created by LabDesk"):
            A.do({"action": action, "name": "ld-db"}, FCONF)
    with pytest.raises(A.AgentError, match="not created by LabDesk"):
        A.do({"action": "frr_delete", "name": "ld-r7"}, FCONF)            # its wire is someone else's
    assert not any(c[1] == "rm" for c in dock.cmds)


def test_bridge_accepts_controller_or_gateway_only():
    route = ("Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\n"
             "eth0\t00000000\t010011AC\t0003\t0\t0\t0\t00000000\n"
             "eth0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\n")
    gw = B.default_gateway(route)
    assert gw == "172.17.0.1"
    assert B.accept(("100.64.0.1", 4789), "100.64.0.1", gw)
    assert B.accept(("172.17.0.1", 4789), "100.64.0.1", gw)          # Tailscale SNAT on the way in
    assert not B.accept(("172.17.0.5", 4789), "100.64.0.1", gw)       # another container
    assert not B.accept(("100.64.0.9", 4789), "100.64.0.1", gw)
    assert B.default_gateway("Iface\tDestination\tGateway\n") is None
