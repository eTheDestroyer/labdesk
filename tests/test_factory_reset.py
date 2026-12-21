"""Factory reset that keeps access: what is kept (IOS / Junos), the Junos session, the controller flow, the dialog.
No router is touched: fake CML client, fake SSH shell.  Hashes below are fake."""
import os
import re
import stat
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from labdesk_app import factory_reset as FR
from labdesk_app import junos_config as J

IOS_RUNNING = """Building configuration...

Current configuration : 3984 bytes
!
version 15.9
service timestamps debug datetime msec
service password-encryption
!
hostname R1
!
enable secret 9 $9$FAKEFAKEFAKE$FAKEHASH
!
aaa new-model
aaa authentication login default local
!
no ip domain lookup
ip domain name lab.local
ip cef
username admin privilege 15 secret 9 $9$FAKE$FAKEHASH2
!
interface Loopback0
 ip address 1.1.1.1 255.255.255.255
!
interface GigabitEthernet0/0
 description to R2
 ip address 10.0.12.1 255.255.255.252
 ip ospf network point-to-point
!
router eigrp 100
 network 10.0.0.0
!
router bgp 65001
 neighbor 2.2.2.2 remote-as 65001
!
ip route 0.0.0.0 0.0.0.0 10.0.12.2
ip ssh version 2
!
line con 0
 exec-timeout 0 0
 logging synchronous
line aux 0
line vty 0 4
 login local
 transport input ssh telnet
!
end
"""

R6_SET = (Path(__file__).parent / "fixtures" / "junos" / "r6_config_set.txt").read_text()


# ------------------------------------------------------------------ IOS keep


def test_ios_keeps_login_and_drops_everything_else():
    keep = FR.ios_keep_access(IOS_RUNNING, "R1")
    lines = keep.splitlines()
    assert lines[0] == "hostname R1" and lines[-1] == "end"
    for want in ("enable secret 9 $9$FAKEFAKEFAKE$FAKEHASH", "username admin privilege 15 secret 9 $9$FAKE$FAKEHASH2",
                 "aaa new-model", "aaa authentication login default local", "no ip domain lookup",
                 "ip domain name lab.local", "service password-encryption", "ip ssh version 2",
                 "line con 0", " exec-timeout 0 0", "line vty 0 4", " login local", " transport input ssh telnet"):
        assert want in lines, want
    for gone in ("interface", "ip address", "router eigrp", "router bgp", "neighbor", "ip route", "description",
                 "version 15", "Building", "ip cef", "service timestamps"):
        assert not any(gone in x for x in lines), gone
    assert FR.ios_login_kept(keep)


def test_ios_hostname_forced_and_no_login_detected():
    keep = FR.ios_keep_access("hostname Old\ninterface Gi0/0\n ip address 1.1.1.1 255.0.0.0\n", "R9")
    assert keep == "hostname R9\nend\n"
    assert not FR.ios_login_kept(keep)
    assert FR.ios_login_kept("hostname R\nline con 0\n password 7 FAKE\nend\n")


# ------------------------------------------------------------------ Junos keep


def test_junos_keeps_access_on_r6_dhcp_mgmt():
    keep, mif, problems = FR.junos_keep_access(R6_SET, "192.168.123.50", "R6", "admin")
    assert problems == [] and mif == "fxp0"
    assert any(x.startswith("set system root-authentication ") for x in keep)
    assert any(x.startswith("set system login user admin ") for x in keep)
    assert "set system services ssh root-login deny" in keep and "set system management-instance" in keep
    assert any(x.startswith("set interfaces fxp0 unit 0 family inet dhcp") for x in keep)
    assert not any(x.startswith(("set protocols", "set interfaces ge-", "set policy-options")) for x in keep)
    assert all(FR.keep_line_ok(x) for x in keep)


def test_junos_static_mgmt_and_routes():
    cfg = "\n".join([
        "set system host-name R7",
        'set system root-authentication encrypted-password "$6$FAKE$x"',
        "set system services ssh",
        "set interfaces ge-0/0/9 unit 0 family inet address 192.168.50.7/24",
        "set interfaces ge-0/0/0 unit 0 family inet address 10.0.0.1/30",
        "set routing-options static route 192.168.0.0/16 next-hop 192.168.50.1",
        "set routing-options static route 0.0.0.0/0 next-hop 10.0.0.2",
        "set protocols ospf area 0 interface ge-0/0/0.0",
        "set chassis fpc 0 lite-mode",
    ])
    keep, mif, problems = FR.junos_keep_access(cfg, "192.168.50.7", "R7", "root")
    assert problems == [] and mif == "ge-0/0/9"
    assert "set routing-options static route 192.168.0.0/16 next-hop 192.168.50.1" in keep
    assert "set routing-options static route 0.0.0.0/0 next-hop 10.0.0.2" not in keep
    assert "set chassis fpc 0 lite-mode" in keep
    assert not any("ge-0/0/0" in x or "ospf" in x for x in keep)


@pytest.mark.parametrize("drop,expect", [
    ("set system root-authentication", "root password"),
    ("set system login user admin", "login user 'admin'"),
    ("set system services ssh", "SSH is not enabled"),
    ("set interfaces fxp0", "management address"),
])
def test_junos_refuses_when_access_would_be_lost(drop, expect):
    cfg = "\n".join(x for x in R6_SET.splitlines() if not x.startswith(drop))
    _keep, _mif, problems = FR.junos_keep_access(cfg, "192.168.123.50", "R6", "admin")
    assert any(expect in p for p in problems), problems


def test_keep_line_ok():
    assert FR.keep_line_ok('set system root-authentication encrypted-password "$6$a.b/c$d"')
    for bad in ("set a; request system reboot", "set a | x", "set a `id`", "set a $(id)", "delete system"):
        assert not FR.keep_line_ok(bad)


# ------------------------------------------------------------------ backups


def test_backup_files_are_private_and_never_empty(tmp_path):
    d = FR.backup_dir("Juniper Lab", root=tmp_path)
    p = FR.save_backup(d, "R1", "running", "hostname R1")
    assert p.parent.name.startswith("juniper-lab-") and p.read_text() == "hostname R1\n"
    if os.name == "posix":
        assert stat.S_IMODE(p.stat().st_mode) == 0o600 and stat.S_IMODE(d.stat().st_mode) == 0o700
    with pytest.raises(ValueError):
        FR.save_backup(d, "R1", "running", "  \n")


# ------------------------------------------------------------------ Junos session (fake shell)


class Chan:
    def __init__(self, answers):
        self.answers, self.sent, self.buf, self.mode = answers, [], "\r\nadmin@R6> ", ">"

    def recv_ready(self):
        return bool(self.buf)

    def recv(self, n):
        b, self.buf = self.buf, ""
        return b.encode()

    def send(self, data):
        line = data.strip()
        self.sent.append(line)
        if line.startswith("configure"):
            self.mode = "#"
        out = next((a for p, a in self.answers.items() if re.search(p, line)), "")
        if ("and-quit" in line and "commit complete" in out) or line == "exit configuration-mode":
            self.mode = ">"
        self.buf = f"{line}\r\n{out}\r\nadmin@R6{self.mode} "


def reset(answers, **kw):
    chan = Chan(answers)
    client = NS(invoke_shell=lambda **k: chan, close=lambda: None)
    saved = []
    res = J.factory_reset("h", "admin", "pw", mgmt_ip="192.168.123.50", hostname="R6",
                          save_backup=lambda t: saved.append(t) or "/backup/R6.cfg",
                          client_factory=lambda: client, timeout=2, **kw)
    return res, chan, saved


OK = {r"^show configuration": R6_SET, r"^commit check": "configuration check succeeds",
      r"and-quit": "commit complete\nExiting configuration mode"}


def test_junos_reset_commits_with_access_kept_and_no_secrets_in_transcript():
    res, chan, saved = reset(OK)
    assert res.ok, res.reason
    assert [t.strip() for t in saved] == [R6_SET.strip()]           # backed up before anything else
    i = chan.sent.index("configure exclusive")
    assert chan.sent[i + 1] == "load factory-default" and chan.sent[i + 2] == "delete interfaces fxp0"
    assert any(s.startswith("set system root-authentication") for s in chan.sent)
    assert chan.sent[-1].startswith('commit comment "LabDesk factory reset') and "rollback 0" not in chan.sent
    assert "encrypted-password" not in "\n".join(res.transcript)


def test_junos_reset_stops_before_changes_on_problems():
    no_ssh = "\n".join(x for x in R6_SET.splitlines() if not x.startswith("set system services ssh"))
    res, chan, saved = reset({**OK, r"^show configuration": no_ssh})
    assert not res.ok and "SSH" in res.reason and saved
    assert "configure exclusive" not in chan.sent


def test_junos_reset_backup_failure_changes_nothing():
    chan = Chan(OK)
    client = NS(invoke_shell=lambda **k: chan, close=lambda: None)

    def boom(_t):
        raise OSError("disk full")
    res = J.factory_reset("h", "admin", "pw", mgmt_ip="x", hostname="R6", save_backup=boom,
                          client_factory=lambda: client, timeout=2)
    assert not res.ok and "backup failed" in res.reason and "configure exclusive" not in chan.sent


def test_junos_reset_rolls_back_on_commit_check_and_dry_run():
    res, chan, _ = reset({**OK, r"^commit check": "error: configuration check-out failed"})
    assert not res.ok and chan.sent[-2:] == ["rollback 0", "exit configuration-mode"]
    res, chan, _ = reset(OK, dry_run=True)
    assert res.ok and "dry run" in res.reason and "rollback 0" in chan.sent
    assert not any(s.startswith("commit comment") for s in chan.sent)


# ------------------------------------------------------------------ controller (fake CML)


class FakeCML:
    def __init__(self, state="BOOTED", day0="hostname R1\nusername admin privilege 15 secret cisco\nend\n",
                 running=IOS_RUNNING, extract_fails=False):
        self.state, self.cfg, self.running, self.extract_fails, self.calls = state, day0, running, extract_fails, []

    def node_configuration(self, lab, nid):
        return self.cfg

    def node_state(self, lab, nid):
        return self.state

    def extract_configuration(self, lab, nid):
        self.calls.append("extract")
        if self.extract_fails:
            from labdesk_app.cml_api import CMLError
            raise CMLError("console busy")
        self.cfg = self.running

    def update_node(self, lab, nid, **f):
        self.calls.append(("update", f["configuration"]))
        self.cfg = f["configuration"]


def controller(cml, tmp_path, monkeypatch):
    from labdesk_app.controller import LabController
    monkeypatch.setattr(FR, "backups_root", lambda: tmp_path)
    c = LabController.__new__(LabController)
    c.client, c.lab_title, c.telemetry = cml, "Juniper Lab", None
    c._lab = lambda: "lab1"
    c.wipe = lambda key: (cml.calls.append("wipe"), setattr(cml, "state", "DEFINED_ON_CORE"))
    c._wait_state = lambda *a: "DEFINED_ON_CORE"
    c.start = lambda key: cml.calls.append("start")
    return c


def test_controller_cisco_reset_backs_up_then_wipes_with_login_kept(tmp_path, monkeypatch):
    cml = FakeCML()
    c = controller(cml, tmp_path, monkeypatch)
    msg = c.factory_reset("cml:n1", "R1", "cisco")
    assert [x if isinstance(x, str) else x[0] for x in cml.calls] == ["extract", "wipe", "update", "start"]
    new = cml.calls[2][1]
    assert new.startswith("hostname R1\n") and "username admin" in new and "router bgp" not in new
    files = sorted(p.name for p in tmp_path.rglob("*.cfg"))
    assert len(files) == 2 and any("-day0-" in f for f in files) and any("-running-" in f for f in files)
    assert "Backup in" in msg


def test_controller_cisco_stops_before_wipe_on_failures(tmp_path, monkeypatch):
    from labdesk_app.cml_api import CMLError
    cml = FakeCML(extract_fails=True)
    with pytest.raises(CMLError):
        controller(cml, tmp_path, monkeypatch).factory_reset("cml:n1", "R1", "cisco")
    assert "wipe" not in cml.calls
    cml = FakeCML(state="STOPPED", day0="hostname R1\ninterface Gi0/0\n shutdown\nend\n")   # no login to keep
    with pytest.raises(CMLError, match="no login"):
        controller(cml, tmp_path, monkeypatch).factory_reset("cml:n1", "R1", "cisco")
    assert "wipe" not in cml.calls


def test_controller_refuses_other_kinds(tmp_path, monkeypatch):
    from labdesk_app.cml_api import CMLError
    c = controller(FakeCML(), tmp_path, monkeypatch)
    with pytest.raises(CMLError):
        c.factory_reset("cml:n9", "SW1", "fortinet")
    with pytest.raises(CMLError, match="SSH collector"):
        c.factory_reset("kvm:0", "R6", "juniper")                 # telemetry off
    sent = []
    c.telemetry = NS(factory_reset_junos=lambda key, cb: sent.append(cb("set system host-name R6")) or
                     NS(ok=True, text="factory default committed"))
    assert "committed" in c.factory_reset("kvm:0", "R6", "juniper") and sent


# ------------------------------------------------------------------ dialog


def test_dialog_needs_the_exact_name():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from labdesk_app.ui.factory_reset_dialog import FactoryResetDialog
    app = QApplication.instance() or QApplication([])
    dlg = FactoryResetDialog("R1", "cisco", "/backups/x")
    assert not dlg.ok.isEnabled()
    dlg.name.setText("r1")
    assert not dlg.ok.isEnabled() and not dlg.confirmed()
    dlg.name.setText("R1")
    assert dlg.ok.isEnabled() and dlg.confirmed()
    off = FactoryResetDialog("R6", "juniper", "/backups/x", running=False)
    off.name.setText("R6")
    assert not off.ok.isEnabled() and not off.confirmed()
    for d in (dlg, off):
        d.deleteLater()
    app.processEvents()
