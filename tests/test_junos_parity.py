"""vJunos parity with the IOS probe: configuration (display set, redacted), hostname, router ID, interface
addresses + prefix lengths, descriptions, VRRP, OSPF interface details, on-demand routing table.

Fixtures ``fixtures/junos/r6_*`` are real read-only outputs of the host-KVM vJunos R6 (26.2R1.7); the two password
hashes in ``r6_config_set.txt`` were replaced by fake ones before saving.  ``*.SYNTHETIC.txt`` stand in for
protocols R6 does not run (OSPF, VRRP)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from labdesk_app.catalog import BY_KEY
from labdesk_app.facts import JUNOS_CONFIG_CMD as FACTS_CFG_CMD, NodeFacts, Proto, junos_facts_update
from labdesk_app.parsers import junos as J
from labdesk_app.parsers.common import ParseResult
from labdesk_app.probe import junos_ssh as JS
from labdesk_app.probe.redact import MASK, redact
from labdesk_app.telemetry import (JUNOS_CONFIG_CMD, JUNOS_DESC_CMD, JUNOS_IFACE_CMD, JUNOS_LIVE, JUNOS_OSPF_IF_CMD,
                                   JUNOS_PARSERS, JUNOS_RID_CMD, JUNOS_ROUTE_CMD, JUNOS_VERSION_CMD, JUNOS_VRRP_CMD,
                                   TelemetryEngine, junos_command_sets, topology_from_snapshot)

FX = Path(__file__).parent / "fixtures" / "junos"


def fx(name: str) -> str:
    return (FX / name).read_text()


R6_FILES = {
    JUNOS_IFACE_CMD: "r6_interfaces_terse_json.txt",
    "show bgp summary | display json": "r6_bgp_not_running_json.txt",
    "show route 0.0.0.0/0 exact | display json": "r6_route_default_json.txt",
    "show ospf neighbor | display json": "r6_ospf_not_running_json.txt",
    JUNOS_OSPF_IF_CMD: "r6_ospf_not_running_json.txt",
    JUNOS_VRRP_CMD: "r6_vrrp_summary_json.txt",
    JUNOS_VERSION_CMD: "r6_version_json.txt",
    JUNOS_RID_CMD: "r6_route_instance_master_json.txt",
    JUNOS_DESC_CMD: "r6_interfaces_descriptions_json.txt",
    JUNOS_CONFIG_CMD: "r6_config_set.txt",
    JUNOS_ROUTE_CMD: "r6_show_route.txt",
}


def _parse_all(files=R6_FILES) -> dict:
    return {c: JUNOS_PARSERS[c](fx(f)) for c, f in files.items() if c in JUNOS_PARSERS}


# ------------------------------------------------------------------ parsers (real R6 output)
def test_hostname_and_router_id():
    assert J.parse_version_json(fx("r6_version_json.txt")).data["hostname"] == "R6"
    r = J.parse_route_instance_json(fx("r6_route_instance_master_json.txt"))
    assert r.ok and r.data == {"router_id": "6.6.6.6", "instance": "master"}
    # an unset router ID (0.0.0.0) is not a router ID
    zero = fx("r6_route_instance_master_json.txt").replace('"6.6.6.6"', '"0.0.0.0"')
    assert J.parse_route_instance_json(zero).data["router_id"] is None


def test_interface_addresses_with_prefix_length():
    rows = {r["iface"]: r for r in J.parse_interfaces_terse_json(fx("r6_interfaces_terse_json.txt")).data}
    assert (rows["ge-0/0/0"]["ip"], rows["ge-0/0/0"]["prefixlen"], rows["ge-0/0/0"]["status"]) == ("10.0.56.2", 30, "up")
    assert rows["ge-0/0/0"]["addrs"] == [("10.0.56.2", 30)]
    assert rows["lo0"]["addrs"] == [("6.6.6.6", 32)] and rows["fxp0"]["addrs"] == [("192.168.122.30", 24)]
    assert rows["ge-0/0/1"]["addrs"] == [] and rows["ge-0/0/1"]["status"] == "down"
    # several inet addresses on a unit: all kept, the first is the primary
    data = json.loads(fx("r6_interfaces_terse_json.txt"))
    pi = next(p for p in data["interface-information"][0]["physical-interface"] if p["name"][0]["data"] == "ge-0/0/0")
    af = next(a for a in pi["logical-interface"][0]["address-family"] if a["address-family-name"][0]["data"] == "inet")
    af["interface-address"].append({"ifa-local": [{"data": "10.9.9.1/24"}]})
    row = next(r for r in J.parse_interfaces_terse_json(json.dumps(data)).data if r["iface"] == "ge-0/0/0")
    assert row["addrs"] == [("10.0.56.2", 30), ("10.9.9.1", 24)] and row["ip"] == "10.0.56.2"


def test_descriptions():
    r = J.parse_interface_descriptions_json(fx("r6_interfaces_descriptions_json.txt"))
    assert r.ok and r.data == [{"iface": "ge-0/0/0", "short": "ge-0/0/0", "desc": "to R5 Gi0/3"}]


def test_vrrp_and_not_running_protocols():
    assert J.parse_vrrp_summary_json(fx("r6_vrrp_summary_json.txt")) == ParseResult(True, [])   # R6: no VRRP
    v = J.parse_vrrp_summary_json(fx("junos_vrrp_summary_json.SYNTHETIC.txt")).data
    assert v[0]["iface"] == "ge-0/0/1" and v[0]["group"] == 20 and v[0]["state"] == "Master" and v[0]["vip"] == "192.168.50.1"
    assert J.parse_ospf_interface_json(fx("r6_ospf_not_running_json.txt")) == ParseResult(True, [])
    assert J.parse_bgp_summary_json(fx("r6_bgp_not_running_json.txt")).data["active"] is False


def test_config_set_parse():
    d = J.parse_config_set(fx("r6_config_set.txt")).data
    assert d["hostname"] == "R6" and d["lines"] == 24
    assert d["interfaces"]["ge-0/0/0"]["ip"] == "10.0.56.2" and d["interfaces"]["ge-0/0/0"]["prefixlen"] == 30
    assert d["interfaces"]["ge-0/0/0"]["description"] == "to R5 Gi0/3"
    assert d["interfaces"]["fxp0"]["dhcp"] and d["interfaces"]["lo0"]["ip"] == "6.6.6.6"
    assert d["ospf"] == [] and d["bgp"] is None
    more = ("set routing-options router-id 1.1.1.1\nset routing-options autonomous-system 65001\n"
            "set interfaces ge-0/0/1 disable\n"
            "set interfaces ge-0/0/2 unit 0 family inet address 10.2.0.1/24\n"
            "set interfaces ge-0/0/2 unit 0 family inet address 10.2.1.1/24\n"
            "set interfaces ge-0/0/2 unit 0 family inet address 10.2.1.1/24 primary\n"
            "set interfaces ge-0/0/3 unit 100 family inet address 10.3.0.1/24\n"
            "set protocols ospf area 0.0.0.0 interface ge-0/0/0.0 interface-type p2p\n"
            "set protocols ospf area 0.0.0.0 interface lo0.0 passive\n"
            "set protocols bgp group EBGP neighbor 10.0.56.1 peer-as 65005\n"
            "set routing-options static route 0.0.0.0/0 next-hop 10.0.56.1\n"
            "set interfaces ge-0/0/4 unit 0 family inet address 10.4.0.1/24\n"
            "deactivate interfaces ge-0/0/4\n")
    d = J.parse_config_set(more).data
    assert d["router_id"] == "1.1.1.1" and d["bgp"] == {"asn": 65001, "groups": ["EBGP"], "neighbors": ["10.0.56.1"]}
    assert d["interfaces"]["ge-0/0/1"]["shutdown"]
    g2 = d["interfaces"]["ge-0/0/2"]
    assert (g2["ip"], g2["prefixlen"], g2["secondaries"]) == ("10.2.1.1", 24, [("10.2.0.1", 24)])
    assert d["interfaces"]["ge-0/0/3.100"]["ip"] == "10.3.0.1"
    assert d["interfaces"]["ge-0/0/0"]["ospf_network"] == "POINT_TO_POINT" and d["interfaces"]["lo0"]["ospf_passive"]
    assert d["ospf"] == ["0.0.0.0"] and d["static_routes"] == [{"prefix": "0.0.0.0/0", "next_hop": "10.0.56.1"}]
    assert "ge-0/0/4" not in d["interfaces"]                    # deactivated
    assert not J.parse_config_set("error: syntax error\n").ok


# ------------------------------------------------------------------ redaction
def test_config_redaction_real_r6():
    raw = fx("r6_config_set.txt")
    assert raw.count("FAKE") == 4
    out = redact(raw, "juniper")
    assert "FAKE" not in out and "$6$" not in out
    assert out.count(f'encrypted-password "{MASK}"') == 2
    assert "set system host-name R6" in out and "10.0.56.2/30" in out and 'description "to R5 Gi0/3"' in out


@pytest.mark.parametrize("line,keep", [
    ('set system radius-server 10.0.0.9 secret "$9$abcDEF"', "set system radius-server 10.0.0.9 secret"),
    ("set system tacplus-server 10.0.0.8 secret plainword", "set system tacplus-server 10.0.0.8 secret"),
    ('set protocols bgp group IBGP authentication-key "$9$bgpKEY"', "set protocols bgp group IBGP authentication-key"),
    ('set protocols ospf area 0.0.0.0 interface ge-0/0/0.0 authentication md5 1 key "$9$md5KEY"', "md5 1 key"),
    ('set protocols ospf area 0 interface ge-0/0/1.0 authentication simple-password "$9$simpKEY"', "simple-password"),
    ('set security ike policy P pre-shared-key ascii-text "$9$pskKEY"', "pre-shared-key ascii-text"),
    ('set security ike policy Q pre-shared-key hexadecimal "$9$hexKEY"', "pre-shared-key hexadecimal"),
    ('set system ntp authentication-key 1 type md5 value "$9$ntpKEY"', "type md5 value"),
    ('set security authentication-key-chains key-chain KC key 0 secret "$9$kcKEY"', "key-chain KC key 0 secret"),
    ("set interfaces ge-0/0/1 unit 0 family inet address 10.1.1.2/24 vrrp-group 1 authentication-key myKEY",
     "vrrp-group 1 authentication-key"),
    ('set system login user admin authentication encrypted-password "$6$salt$hashKEY"', "encrypted-password"),
    ('    encrypted-password "$1$salt$hashKEY"; ## SECRET-DATA', "encrypted-password"),
])
def test_junos_secret_lines_redacted(line, keep):
    out = redact(line, "juniper")
    assert "KEY" not in out and "plainword" not in out and MASK in out and keep in out


def test_snmp_community_redacted_public_key_kept():
    out = redact("set snmp community s3cretComm authorization read-only\n"
                 'set system login user admin authentication ssh-ed25519 "ssh-ed25519 AAAAC3Nz key@host"\n', "juniper")
    assert "s3cretComm" not in out and "authorization read-only" in out
    assert "ssh-ed25519 AAAAC3Nz key@host" in out                 # a public key is not a secret


# ------------------------------------------------------------------ facts
def test_junos_facts_update_fills_node_facts():
    nf = NodeFacts("kvm:R6", "R6", "juniper")
    parsed = _parse_all()
    junos_facts_update(nf, parsed, 100.0, config_text=redact(fx("r6_config_set.txt"), "juniper"))
    assert nf.hostname == "R6" and nf.rid.value == "6.6.6.6" and nf.loopback == "6.6.6.6"
    ge0 = nf.iface("ge-0/0/0")
    assert (ge0.ip, ge0.prefixlen, ge0.desc, ge0.phys) == ("10.0.56.2", 30, "to R5 Gi0/3", "up")
    assert nf.addrs.value["ge-0/0/0"].primary == ("10.0.56.2", 30) and nf.addrs.value["ge-0/0/0"].source == "cli"
    assert nf.addrs.value["fxp0"].method == "dhcp" and nf.iface("fxp0").method == "DHCP"       # from the config
    assert nf.addrs.value["ge-0/0/1"].configured is False
    assert nf.ospf_running.value is False and nf.fhrp.value == [] and nf.bgp.value.active is False
    cf = nf.config.value
    assert cf.text.startswith("set version") and "FAKE" not in cf.text and cf.parsed["hostname"] == "R6"
    assert cf.addrs["ge-0/0/0"].primary == ("10.0.56.2", 30) and cf.addrs["ge-0/0/0"].source == "config"
    assert cf.ospf_enabled is False and cf.bgp_asn is None
    # a FAST-only read keeps the slow-tier description
    junos_facts_update(nf, {JUNOS_IFACE_CMD: parsed[JUNOS_IFACE_CMD]}, 115.0)
    assert nf.iface("ge-0/0/0").desc == "to R5 Gi0/3" and nf.ifaces.ts == 115.0


def test_junos_facts_ospf_interfaces_and_vrrp():
    nf = NodeFacts("kvm:R5", "R5", "juniper")
    terse = J.parse_interfaces_terse_json(fx("junos_interfaces_terse_json.txt"))
    junos_facts_update(nf, {JUNOS_IFACE_CMD: terse,
                            JUNOS_OSPF_IF_CMD: J.parse_ospf_interface_json(fx("junos_ospf_interface_detail_json.SYNTHETIC.txt")),
                            JUNOS_VRRP_CMD: J.parse_vrrp_summary_json(fx("junos_vrrp_summary_json.SYNTHETIC.txt"))}, 5.0)
    assert nf.ospf_running.value is True
    g1 = nf.iface("ge-0/0/1")
    assert g1 is not None and g1.ospf_passive is True and g1.ospf_state == "DR" and g1.ospf_net == "BROADCAST"
    assert nf.iface("ge-0/0/0").ospf_net == "POINT_TO_POINT" and nf.iface("ge-0/0/0").ospf_passive is False
    g = nf.fhrp.value[0]
    assert g.proto == Proto.VRRP and g.group == 20 and g.vip == "192.168.50.1" and g.is_primary
    assert g.active == "192.168.50.2"


# ------------------------------------------------------------------ engine (fake SSH runner)
def _topo():
    return topology_from_snapshot({"state": "STARTED"}, [], [], [], {"R6": {"kind": "vjunos"}}, [],
                                  {"R6": "running"}, {"kvm:R6": "192.168.122.30"})[0]


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _engine(calls, clock=None, files=R6_FILES):
    eng = TelemetryEngine(None, console_scan=lambda ex: set(), now=clock or _Clock())

    def run(host, user, pw, cmds, timeout):
        calls.append(list(cmds))
        for c in cmds:
            JS.check_read_only(c)
        return JS.JunosBurst(True, {c: JS.JunosOutput(fx(files[c]) if c in files else "") for c in cmds})
    eng.junos_runner = run
    eng.junos_creds = lambda label: ("admin", "pw-not-real", "test")
    eng.kvm_mgmt = {"kvm:R6": "192.168.122.30"}
    eng.probing_enabled = False                 # no background scheduling: the test drives the bursts
    eng.update(_topo(), "lab")
    return eng


def test_command_sets_one_place_and_read_only():
    fast, slow, config = junos_command_sets()
    assert fast == JUNOS_LIVE["fast"] and slow == JUNOS_LIVE["slow"] and config == [JUNOS_CONFIG_CMD]
    assert JUNOS_CONFIG_CMD == FACTS_CFG_CMD
    assert {JUNOS_VRRP_CMD, JUNOS_OSPF_IF_CMD} <= set(fast) and {JUNOS_VERSION_CMD, JUNOS_RID_CMD, JUNOS_DESC_CMD} <= set(slow)
    for c in fast + slow + config + [JUNOS_ROUTE_CMD]:
        assert JS.check_read_only(c) == c
    fast.append("x")
    assert "x" not in junos_command_sets()[0]                   # copies


def test_junos_burst_reads_config_after_first_read():
    calls, clock = [], _Clock()
    eng = _engine(calls, clock)
    try:
        eng._junos_burst("kvm:R6", True)
        assert set(calls[0]) == set(JUNOS_LIVE["fast"] + JUNOS_LIVE["slow"])      # first read: no config yet
        nf = eng.facts["kvm:R6"]
        assert nf.hostname == "R6" and nf.rid.value == "6.6.6.6" and nf.config is None
        assert nf.iface("ge-0/0/0").desc == "to R5 Gi0/3"
        s = eng.sched["kvm:R6"]
        assert s.learned and s.config_wanted and s.next_fast == clock.t + 15.0
        clock.t += 15.0
        eng._junos_burst("kvm:R6", False)                         # CONFIG once after learning, rides FAST
        assert JUNOS_CONFIG_CMD in calls[1] and not set(JUNOS_LIVE["slow"]) & set(calls[1])
        cf = nf.config.value
        assert "FAKE" not in cf.text and f'encrypted-password "{MASK}"' in cf.text and len(cf.text.splitlines()) == 24
        assert not s.config_wanted and s.next_config == clock.t + 600.0
        assert nf.accounts is not None
        clock.t += 15.0
        eng._junos_burst("kvm:R6", False)
        assert JUNOS_CONFIG_CMD not in calls[2]                    # next one only after CONFIG_S (or on demand)
        tv = eng.update(_topo(), "lab")
        nt = tv.nodes["kvm:R6"]
        assert nt.hostname == "R6" and nt.rid == "6.6.6.6" and nt.config_text == cf.text
        assert nt.addrs["ge-0/0/0"].cidrs == ["10.0.56.2/30"]
        assert next(f for f in nt.ifaces if f.name == "ge-0/0/0").desc == "to R5 Gi0/3"
    finally:
        eng.shutdown()


def test_want_config_and_refresh_config_and_route_table():
    calls, clock = [], _Clock()
    eng = _engine(calls, clock)
    try:
        assert eng.want_config("kvm:R6") == "unavailable"           # not read yet
        eng._junos_burst("kvm:R6", True)
        clock.t += 15.0
        eng._junos_burst("kvm:R6", False)                          # config read
        assert eng.want_config("kvm:R6") == "fresh"
        clock.t += 60.0
        s = eng.sched["kvm:R6"]
        assert eng.want_config("kvm:R6") == "reading"
        assert s.config_wanted and s.next_config == clock.t and s.next_fast <= clock.t   # SSH burst due now
        eng._junos_burst("kvm:R6", False)
        assert JUNOS_CONFIG_CMD in calls[-1] and eng.want_config("kvm:R6") == "fresh"
        # Inspector Config tab 'Refresh': config only, over SSH
        clock.t += 100.0
        r = eng.refresh_config("kvm:R6")
        assert r.ok and calls[-1] == [JUNOS_CONFIG_CMD] and "set system host-name R6" in r.data["text"]
        assert "FAKE" not in r.data["text"] and eng.facts["kvm:R6"].config.ts == clock.t
        assert s.next_config == clock.t + 600.0
        # Inspector Routing tab
        rt = eng.route_table("kvm:R6")
        assert rt.ok and calls[-1] == [JUNOS_ROUTE_CMD] and "10.0.56.0/30" in rt.data["text"]
    finally:
        eng.shutdown()


def test_refresh_config_errors():
    calls = []
    eng = _engine(calls, files={**R6_FILES, JUNOS_CONFIG_CMD: "r6_ospf_not_running_json.txt"})
    try:
        eng.junos_creds = lambda label: (None, None, "")
        assert eng.refresh_config("kvm:R6").text.startswith("no Junos login saved") and not calls
        eng.junos_creds = lambda label: ("admin", "pw-not-real", "test")
        eng.junos_runner = lambda h, u, p, c, t: JS.JunosBurst(False, {}, "login refused")
        assert eng.route_table("kvm:R6").text == "login refused"
        eng.kvm_mgmt = {}
        assert "management IP" in eng.refresh_config("kvm:R6").text
    finally:
        eng.shutdown()


# ------------------------------------------------------------------ hover config peek
def test_hover_config_peek_for_a_juniper_router():
    from labdesk_app.ui.main_window import MainWindow
    calls, clock = [], _Clock()
    eng = _engine(calls, clock)
    try:
        win = SimpleNamespace(ctl=SimpleNamespace(telemetry=eng))
        nv = SimpleNamespace(key="kvm:R6", label="R6", dtype=BY_KEY["vjunos"], state="running", tele=None)
        m = MainWindow._hover_config_for(win, SimpleNamespace(nv=nv))
        assert m is not None and m.title == "R6 configuration" and m.text is None and m.status == "unavailable"
        eng._junos_burst("kvm:R6", True)
        clock.t += 15.0
        eng._junos_burst("kvm:R6", False)
        nv.tele = eng.update(_topo(), "lab").nodes["kvm:R6"]
        m = MainWindow._hover_config_for(win, SimpleNamespace(nv=nv))
        assert m.status == "fresh" and m.text.startswith("set version") and "FAKE" not in m.text
        nv.state = "shutoff"
        assert MainWindow._hover_config_for(win, SimpleNamespace(nv=nv)) is None
    finally:
        eng.shutdown()


def test_probe_settings_reach_the_junos_collector():
    """Protocol toggles drop Junos commands, the user's Junos show commands ride in SLOW."""
    from labdesk_app import probe_settings as PS
    from labdesk_app.telemetry import JUNOS_COMMAND_GROUPS, junos_command_sets
    from types import SimpleNamespace
    n = SimpleNamespace(label="R6")
    ps = PS.from_dict({"protocols": {"bgp": False}, "custom": {"juniper": ["show system uptime"]}})
    fast, slow, config = junos_command_sets(n, None, ps)
    assert not any(JUNOS_COMMAND_GROUPS.get(c) == "bgp" for c in fast + slow + config)
    assert "show system uptime" in slow and "show system uptime" not in fast
    assert any(JUNOS_COMMAND_GROUPS.get(c) == "interfaces" for c in fast)          # always read
    full = junos_command_sets(n, None, PS.from_dict({}))
    assert full[0] == junos_command_sets()[0]
