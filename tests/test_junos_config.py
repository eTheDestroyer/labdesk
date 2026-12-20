"""labdesk_app.junos_config: line guard + the configure/commit session against a fake shell."""
import re

import pytest

from labdesk_app import junos_config as J


@pytest.mark.parametrize("line", [
    "set protocols bgp group LD-IBGP neighbor 1.1.1.1",
    "delete services rpm probe LD-SLA-10",
    "set interfaces ge-0/0/0 unit 0 family inet address 10.0.56.2/29 vrrp-group 56 virtual-address 10.0.56.3",
])
def test_good_lines(line):
    assert J.check_line(line) == line


@pytest.mark.parametrize("line", [
    "load override /tmp/x", "run start shell", "set system x; run request system reboot",
    "set a | display set", "request system reboot", "set system login user x class super-user `id`",
    "show configuration", "set protocols bgp group X file foo", "",
])
def test_bad_lines(line):
    with pytest.raises(ValueError):
        J.check_line(line)


class FakeChan:
    def __init__(self, answers):
        self.answers, self.sent, self.buf = answers, [], "\r\nadmin@R6> "
        self.mode = ">"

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
        out = ""
        for pat, ans in self.answers.items():
            if re.search(pat, line):
                out = ans
                break
        if line.startswith("commit") and "and-quit" in line and "commit complete" in out:
            self.mode = ">"
        if line == "exit configuration-mode":
            self.mode = ">"
        self.buf = f"{line}\r\n{out}\r\nadmin@R6{self.mode} "


class FakeClient:
    def __init__(self, chan):
        self.chan, self.closed = chan, False

    def invoke_shell(self, **kw):
        return self.chan

    def close(self):
        self.closed = True


def run(answers, lines, **kw):
    chan = FakeChan(answers)
    cl = FakeClient(chan)
    res = J.apply_set_lines("h", "u", "p", lines, client_factory=lambda: cl, timeout=2, **kw)
    return res, chan, cl


def test_commit_ok():
    res, chan, cl = run({r"^commit check": "configuration check succeeds",
                         r"and-quit": "commit complete\nExiting configuration mode",
                         r"show \| compare": "[edit protocols]\n+  lldp"},
                        ["set protocols lldp interface ge-0/0/0"], comment="LabDesk: LLDP; rm -rf")
    assert res.ok, res.reason
    assert "+  lldp" in res.compare
    assert chan.sent[1:3] == ["configure exclusive", "set protocols lldp interface ge-0/0/0"]
    assert chan.sent[-1] == 'commit comment "LabDesk: LLDP rm -rf" and-quit'
    assert "rollback 0" not in chan.sent and cl.closed


def test_error_rolls_back():
    res, chan, _ = run({r"^set bad": "syntax error.\n           ^"}, ["set bad thing", "set ok thing"])
    assert not res.ok and "refused" in res.reason
    assert "set ok thing" not in chan.sent
    assert chan.sent[-2:] == ["rollback 0", "exit configuration-mode"]


def test_commit_check_fail_and_dry_run():
    res, chan, _ = run({r"^commit check": "error: configuration check-out failed"}, ["set a b"])
    assert not res.ok and "commit check failed" in res.reason and "rollback 0" in chan.sent
    res, chan, _ = run({r"^commit check": "configuration check succeeds"}, ["set a b"], dry_run=True)
    assert res.ok and "dry run" in res.reason
    assert not any(s.startswith("commit comment") for s in chan.sent) and "rollback 0" in chan.sent


def test_locked_and_bad_input():
    res, chan, _ = run({r"^configure exclusive": "error: configuration database locked by:\n  bob"}, ["set a b"])
    assert not res.ok and "locked" in res.reason
    assert J.apply_set_lines("h", "u", "p", ["run x"]).ok is False
    assert J.apply_set_lines("h", "u", "p", []).reason == "nothing to apply"
