"""Probe settings (probe_settings.py): storage + clamping, custom command validation, command_sets() honouring
protocol groups / per-device overrides, the scheduler honouring intervals and disabled devices, custom output
stored redacted, and the Probe settings dialog (offscreen)."""
import os
import stat

import pytest
from fake_console import FakeConsole

from labdesk_app import config
from labdesk_app import probe_settings as PS
from labdesk_app.facts import CollectorState, NodeFacts, NodeRole, TopoNode, Topology
from labdesk_app.parsers import ios as P_IOS
from labdesk_app.probe import creds as C
from labdesk_app.telemetry import (CONFIG_S, FAST_S, IOS_FAST, IOS_SLOW, SLOW_S, SW_FAST, SW_SLOW, TelemetryEngine,
                                   command_sets)


@pytest.fixture(autouse=True)
def _settings_file(tmp_path, monkeypatch):
    monkeypatch.setenv("LABDESK_PROBE_SETTINGS", str(tmp_path / "probe-settings.json"))
    monkeypatch.setenv("LABDESK_DEVICE_CREDS", str(tmp_path / "device-creds"))
    monkeypatch.setattr(config, "CRED_FILE", tmp_path / "none.env")


# ============================================================================ storage
def test_defaults_match_engine_constants():
    ps = PS.load()                                       # no file yet
    assert ps == PS.ProbeSettings()
    assert PS.intervals(ps, "R1") == (FAST_S, SLOW_S, CONFIG_S)
    eff = PS.effective(ps, "R1")
    assert eff.probing and eff.groups == frozenset(PS.GROUP_IDS) and eff.custom == ()


def test_clamping():
    assert PS.clamp_intervals(1, 2, 3) == PS.Intervals(PS.MIN_FAST_S, PS.MIN_FAST_S, PS.MIN_CONFIG_S)
    assert PS.clamp_intervals(30, 10, 120) == PS.Intervals(30, 30, 120)          # SLOW never faster than FAST
    assert PS.clamp_intervals("x", None, float("nan")) == PS.Intervals()
    assert PS.clamp_intervals(10 ** 9, 10 ** 9, 10 ** 9).fast == PS.MAX_INTERVAL_S


@pytest.mark.linux_only
def test_round_trip_is_private_and_atomic(tmp_path):
    ps = PS.ProbeSettings(PS.Intervals(20, 90, 900), {"bgp": False, "interfaces": False},
                          {"cisco": ("show clock",), "juniper": ("show system uptime",)},
                          {"R1": PS.DeviceSettings(False), "CORE_SW_1": PS.DeviceSettings(
                              True, PS.Intervals(30, 30, 600), {"l2": False}, ("show vtp status",))})
    p = PS.save(ps)
    assert p == tmp_path / "probe-settings.json"
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert not [x for x in os.listdir(tmp_path) if x.startswith(".probe-settings.")]
    back = PS.load()
    assert back.intervals == PS.Intervals(20, 90, 900)
    assert back.protocols == {"bgp": False}                              # interfaces: locked, never stored
    assert back.custom == {"cisco": ("show clock",), "juniper": ("show system uptime",)}
    assert not back.device("R1").probing and not PS.probing_enabled(back, "r1")
    assert PS.intervals(back, "core-sw.1") == (30, 30, 600)              # keyed like device-creds
    assert not PS.group_enabled(back, "core-sw.1", "l2") and PS.group_enabled(back, "core-sw.1", "ospf")
    assert not PS.group_enabled(back, "core-sw.1", "bgp")                 # global off, no device override
    assert not PS.group_enabled(back, "R2", "bgp") and PS.group_enabled(back, "R2", "interfaces")
    assert PS.custom_commands(back, "cisco", "CORE-SW-1") == ["show clock", "show vtp status"]
    assert PS.custom_commands(back, "juniper", "R2") == ["show system uptime"]
    assert PS.custom_commands(back, "fortinet", "R2") == []


def test_hand_edited_file_is_revalidated(tmp_path):
    (tmp_path / "probe-settings.json").write_text(
        '{"intervals": {"fast": 1, "slow": 2, "config": 5}, "protocols": {"ospf": false, "nope": false},'
        ' "custom": {"cisco": ["show clock", "conf t", "show run ; reload"], "juniper": ["request system reboot"]},'
        ' "devices": {"r1": {"probing": false}, "R2": {}}}')
    ps = PS.load()
    assert ps.intervals == PS.Intervals(5, 5, 60)
    assert ps.protocols == {"ospf": False}
    assert ps.custom == {"cisco": ("show clock",)}
    assert set(ps.devices) == {"R1"}                                     # an all-default entry is dropped
    (tmp_path / "probe-settings.json").write_text("{not json")
    assert PS.load() == PS.ProbeSettings()


# ============================================================================ validation
@pytest.mark.parametrize("cmd", ["show clock", "show ip route | include 10.0", "SHOW version | i uptime",
                                 "show run | section router bgp", "show logging | begin Log Buffer",
                                 "show interfaces | exclude 0 packets"])
def test_ios_commands_allowed(cmd):
    assert PS.check_ios(cmd) == ""


@pytest.mark.parametrize("cmd", ["", "configure terminal", "sh clock", "reload", "show clock; reload",
                                 "show clock\nreload", "show run | redirect flash:x", "show run | tee flash:x",
                                 "show run | append flash:x", "show run | count", "show run |", "show\x07 clock",
                                 "show " + "x" * 300, "showclock"])
def test_ios_commands_refused(cmd):
    assert PS.check_ios(cmd) != ""


def test_junos_commands_use_check_read_only():
    assert PS.check_junos("show system uptime") == ""
    assert PS.check_junos("show route | match 0.0.0.0") == ""
    for bad in ("request system reboot", "show version; request system halt", "set system host-name x",
                "show config | save /tmp/x", "show a\nshow b"):
        assert PS.check_junos(bad) != "", bad


def test_parse_commands_reports_the_line():
    assert PS.parse_commands("! comment\nshow clock\n\nshow  clock\nshow version", "cisco") == \
        ["show clock", "show version"]
    with pytest.raises(PS.SettingsError, match="line 2"):
        PS.parse_commands("show clock\nreload", "cisco")
    with pytest.raises(PS.SettingsError, match="at most"):
        PS.parse_commands("\n".join(f"show int gi0/{i}" for i in range(PS.MAX_CUSTOM + 1)), "cisco")


# ============================================================================ command_sets
def _router(label="R1", key="cml:r1"):
    return TopoNode(key, label, NodeRole.ROUTER, "cisco", "BOOTED", "iosv")


def _switch(label="SW1", key="cml:sw1"):
    return TopoNode(key, label, NodeRole.SWITCH, "cisco", "BOOTED", "iosvl2", managed=True)


def test_command_sets_defaults_unchanged():
    n = _router()
    assert command_sets(n) == command_sets(n, None, PS.ProbeSettings()) == (IOS_FAST, IOS_SLOW)
    assert command_sets(_switch(), None, PS.ProbeSettings()) == (SW_FAST, SW_SLOW)


def test_command_sets_honour_groups_and_overrides():
    ps = PS.ProbeSettings(protocols={"ospf": False, "bgp": False, "fhrp": False},
                          custom={"cisco": ("show clock",)},
                          devices={"R2": PS.DeviceSettings(protocols={"bgp": True, "default_route": False},
                                                           custom=("show ip nat translations",))})
    fast, slow = command_sets(_router("R1"), None, ps)
    assert "show ip interface brief" in fast and P_IOS.IP_ADDR_CMD in fast          # interfaces: always read
    for c in ("show ip ospf interface brief", "show ip ospf neighbor", "show ip bgp summary", "show standby brief",
              "show vrrp brief", "show ip protocols"):
        assert c not in fast + slow
    assert "show ip route 0.0.0.0" in fast and slow[-1] == "show clock"           # custom rides at the end of SLOW
    fast2, slow2 = command_sets(_router("R2", "cml:r2"), None, ps)
    assert "show ip bgp summary" in fast2 and "show ip route 0.0.0.0" not in fast2
    assert slow2[-2:] == ["show clock", "show ip nat translations"]
    # DMVPN / EtherChannel switch off too
    nf = NodeFacts("cml:r1", "R1")
    from labdesk_app.facts import Fact, IfFact
    nf.ifaces = Fact({"tunnel0": IfFact("Tunnel0", "Tu0"), "port-channel1": IfFact("Port-channel1", "Po1")}, 0.0)
    assert P_IOS.DMVPN_CMD in command_sets(_router(), nf, PS.ProbeSettings())[0]
    off = PS.ProbeSettings(protocols={"dmvpn": False, "etherchannel": False})
    fast, slow = command_sets(_router(), nf, off)
    assert P_IOS.DMVPN_CMD not in fast and "show etherchannel summary" not in fast + slow
    sw_fast, sw_slow = command_sets(_switch(), None, PS.ProbeSettings(protocols={"l2": False, "mac": False}))
    assert sw_fast == ["show ip interface brief", "show interfaces status", P_IOS.IP_ADDR_CMD]
    assert "show mac address-table dynamic" not in sw_slow and "show interfaces description" in sw_slow


def test_custom_equal_to_builtin_is_not_doubled():
    ps = PS.ProbeSettings(custom={"cisco": ("show ip bgp summary",)})
    fast, slow = command_sets(_router(), None, ps)
    assert (fast + slow).count("show ip bgp summary") == 1


# ============================================================================ engine
class _Pool:
    def __init__(self):
        self.jobs = []

    def submit(self, fn):
        self.jobs.append(fn)

    def stop(self):
        pass


def _engine(tmp_path, outputs=None, nodes=None):
    t = [1000.0]
    nodes = nodes or {"cml:r1": _router("R1"), "cml:r2": _router("R2", "cml:r2")}
    consoles = {}

    def factory(uuid, user):
        label = uuid.split("-", 1)[1]
        consoles[label] = FakeConsole(label, "priv", dict(outputs or {}))
        return consoles[label]

    eng = TelemetryEngine(None, transport_factory=factory, creds_loader=lambda label: C.DeviceCreds(),
                          now=lambda: t[0], probe_log_dir=tmp_path / "probe", console_scan=lambda ex: set(),
                          autostart=False)
    eng._pool = _Pool()
    topo = Topology("STARTED", nodes, {})
    eng.topo = topo
    eng.lab_id = "lab"
    for k, n in nodes.items():
        eng.console_uuid[k] = f"u-{n.label}"
    return eng, topo, t, consoles


def test_scheduler_skips_disabled_devices(tmp_path):
    eng, topo, t, _ = _engine(tmp_path)
    eng.probe_settings = PS.ProbeSettings(devices={"R2": PS.DeviceSettings(False)})
    eng._schedule(topo, t[0])
    assert len(eng._pool.jobs) == 1 and eng.sched["cml:r1"].running and "cml:r2" not in eng.sched
    v = eng._build_view(topo, t[0])
    assert v.nodes["cml:r2"].collector_state == CollectorState.DISABLED
    assert "probing off for this device" in v.nodes["cml:r2"].collector_detail
    assert v.nodes["cml:r1"].collector_state != CollectorState.DISABLED
    from labdesk_app.ui.hovercard_model import COLLECTOR_WORDS
    assert COLLECTOR_WORDS[v.nodes["cml:r2"].collector_state.value][0] == "probing off"


def test_scheduler_skips_disabled_vjunos(tmp_path):
    vj = TopoNode("kvm:vj1", "vJ1", NodeRole.ROUTER, "juniper", "running", "vjunos")
    eng, topo, t, _ = _engine(tmp_path, nodes={"kvm:vj1": vj})
    eng.kvm_mgmt["kvm:vj1"] = "192.0.2.10"
    eng.probe_settings = PS.ProbeSettings(devices={"VJ1": PS.DeviceSettings(False)})
    eng._schedule(topo, t[0])
    assert eng._pool.jobs == []
    eng.probe_settings = PS.ProbeSettings()
    eng._schedule(topo, t[0])
    assert len(eng._pool.jobs) == 1
    assert eng._intervals("kvm:vj1") == (FAST_S, SLOW_S, CONFIG_S)
    eng.probe_settings = PS.ProbeSettings(devices={"VJ1": PS.DeviceSettings(intervals=PS.Intervals(40, 80, 600))})
    assert eng._intervals("kvm:vj1") == (40, 80, 600)


def test_burst_uses_device_intervals_and_stores_custom_redacted(tmp_path):
    C.save("R1", {"PASSWORD": "Sup3rSecretPw"})
    out = {c: "" for c in IOS_FAST + IOS_SLOW}
    out["show clock"] = "*12:00:00.000 UTC Mon Dec 1 2026"
    out["show running-config | include username"] = ("username bob secret 9 $9$abcdefghijkl$mnopqrstuvwxyz0123\n"
                                                      "username amy password 0 Sup3rSecretPw")
    eng, topo, t, consoles = _engine(tmp_path, out)
    ps = PS.ProbeSettings(PS.Intervals(20, 100, 900), {"bgp": False},
                          {"cisco": ("show clock", "show running-config | include username")},
                          {"R1": PS.DeviceSettings(intervals=PS.Intervals(30, 45, 120))})
    eng.probe_settings = ps
    fast, slow = command_sets(topo.nodes["cml:r1"], None, ps)
    res = eng._burst("cml:r1", fast + slow, timeout=30, tiers=["fast", "slow"])
    assert res is not None and res.status == "ok", res.reason
    sent = consoles["R1"].sent_text
    assert "show clock\r" in sent and "show ip bgp summary" not in sent
    s = eng.sched["cml:r1"]
    assert s.next_fast == t[0] + 30 and s.next_slow == t[0] + 45                       # R1's own intervals
    nf = eng.facts["cml:r1"]
    assert nf.custom["show clock"].value.startswith("*12:00:00")
    text = nf.custom["show running-config | include username"].value
    assert "Sup3rSecretPw" not in text and "$9$abcdefghijkl" not in text and "username bob" in text
    nt = eng._build_view(topo, t[0] + 5).nodes["cml:r1"]
    assert list(nt.custom) == ["show clock", "show running-config | include username"]
    assert nt.custom["show clock"][1] == 5 and "Sup3rSecretPw" not in nt.custom[
        "show running-config | include username"][0]
    # R2 gets the global intervals; a failed burst backs off from the device's FAST interval
    res = eng._burst("cml:r2", fast + slow, timeout=30, tiers=["fast", "slow"])
    assert eng.sched["cml:r2"].next_fast == t[0] + 20 and eng.sched["cml:r2"].next_slow == t[0] + 100
    eng._burst_failed("cml:r1", s, "x", t[0])
    assert s.next_fast == t[0] + 60                                                     # 30 s x 2


def test_scheduler_honours_intervals_and_config_toggle(tmp_path):
    eng, topo, t, _ = _engine(tmp_path, nodes={"cml:r1": _router("R1")})
    eng.probe_settings = PS.ProbeSettings(PS.Intervals(30, 60, 600), {"config": False})
    s = eng.sched.setdefault("cml:r1", __import__("labdesk_app.telemetry", fromlist=["x"])._Sched())
    s.learned, s.config_wanted, s.next_config = True, True, 0.0          # config due, but the group is off
    s.next_fast, s.next_slow = t[0] + 10, t[0] + 50
    eng._schedule(topo, t[0])
    assert eng._pool.jobs == []                                          # nothing due (FAST in 10 s)
    eng._schedule(topo, t[0] + 10)
    assert len(eng._pool.jobs) == 1
    job = eng._pool.jobs[0]
    assert job.__defaults__[2] == ["fast"]                               # no config tier
    assert eng.want_config("cml:r1") == "unavailable"


def test_set_probe_settings_kicks_changed_nodes_and_file_reload(tmp_path):
    eng, topo, t, _ = _engine(tmp_path)
    for k in topo.nodes:
        s = eng.sched.setdefault(k, __import__("labdesk_app.telemetry", fromlist=["x"])._Sched())
        s.next_fast = s.next_slow = t[0] + 999
    changed = eng.set_probe_settings(PS.ProbeSettings(devices={"R2": PS.DeviceSettings(custom=("show clock",))}))
    assert changed == ["cml:r2"]
    assert eng.sched["cml:r2"].next_fast == 0.0 and eng.sched["cml:r2"].next_slow == 0.0
    assert eng.sched["cml:r1"].next_fast == t[0] + 999
    assert any("probe settings changed: R2" in e.text for e in eng.events)
    # a file saved by another window is picked up by the next update()
    PS.save(PS.ProbeSettings(PS.Intervals(50, 100, 600)))
    eng._reload_probe_settings()
    assert eng._intervals("cml:r1") == (50, 100, 600)
    assert set(eng.set_probe_settings(eng.probe_settings)) == set()


def test_ospf_view_kept_when_ospf_is_not_read():
    from labdesk_app.facts import ios_facts_update
    from labdesk_app.parsers.common import ParseResult
    nf = NodeFacts("cml:r1", "R1")
    ib = ParseResult(True, [{"iface": "GigabitEthernet0/0", "short": "Gi0/0", "ip": "10.0.0.1",
                             "status": "up", "protocol": "up", "method": "manual"}])
    ob = ParseResult(True, [{"iface": "GigabitEthernet0/0", "net_type": "P2P", "state": "P2P", "nbrs_full": 1,
                             "nbrs_cfg": 1, "prefixlen": 30}])
    ios_facts_update(nf, {"show ip interface brief": ib, "show ip ospf interface brief": ob}, 1.0)
    assert nf.ifaces.value["gigabitethernet0/0"].ospf_state == "P2P"
    ios_facts_update(nf, {"show ip interface brief": ib}, 2.0)          # OSPF group switched off
    f = nf.ifaces.value["gigabitethernet0/0"]
    assert f.ospf_state == "P2P" and f.ospf_nbrs == (1, 1)


# ============================================================================ dialog
@pytest.fixture()
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_dialog_builds_validates_and_saves(app):
    from labdesk_app.ui.probe_settings_dialog import ProbeSettingsDialog
    cur = PS.ProbeSettings(devices={"OLD9": PS.DeviceSettings(False)})
    dlg = ProbeSettingsDialog(cur, {"R1": "cisco", "vJ1": "juniper"}, focus="R1")
    assert dlg.tabs.count() == 4 and dlg.tabs.currentIndex() == dlg.TAB_DEVICE
    assert dlg.dev_pick.count() == 3                                    # + a saved device not in this lab
    assert not dlg.groups.boxes["interfaces"].isEnabled() and dlg.groups.boxes["interfaces"].isChecked()
    dlg.iv.fast.setValue(30)
    assert dlg.iv.slow.value() >= 30
    dlg.groups.boxes["bgp"].setChecked(False)
    dlg.custom_edits["cisco"].setPlainText("show clock\nreload")
    assert not dlg.ok.isEnabled() and "reload" in dlg.error.text()
    dlg.custom_edits["cisco"].setPlainText("! mine\nshow clock")
    dlg.custom_edits["juniper"].setPlainText("request system reboot")
    assert not dlg.ok.isEnabled()
    dlg.custom_edits["juniper"].setPlainText("show system uptime")
    assert dlg.ok.isEnabled()
    # R1: probing off; vJ1: own intervals + own command
    dlg.dev_probe.setChecked(False)
    dlg.dev_pick.setCurrentIndex(dlg.dev_pick.findData("vJ1"))
    assert dlg.dev_probe.isChecked()
    dlg.dev_own_iv.setChecked(True)
    dlg.dev_iv.fast.setValue(40)
    dlg.dev_iv.slow.setValue(80)
    dlg.dev_custom.setPlainText("show chassis alarms")
    ps = dlg.result_settings()
    assert ps.intervals.fast == 30 and ps.protocols == {"bgp": False}
    assert ps.custom == {"cisco": ("show clock",), "juniper": ("show system uptime",)}
    assert not PS.probing_enabled(ps, "R1") and not PS.probing_enabled(ps, "OLD9")
    assert PS.intervals(ps, "vJ1")[:2] == (40, 80)
    assert PS.custom_commands(ps, "juniper", "vJ1") == ["show system uptime", "show chassis alarms"]
    PS.save(ps)
    assert PS.load() == ps
    dlg.deleteLater()


def test_inspector_custom_tab(app):
    from types import SimpleNamespace

    from labdesk_app.ui.inspector import TAB_CONFIG, TAB_CUSTOM, Inspector
    insp = Inspector(SimpleNamespace())
    assert insp.tabs.count() == TAB_CUSTOM + 1 == 11
    assert insp.tabs.tabText(TAB_CUSTOM) == "Custom" and insp.tabs.tabText(TAB_CONFIG) == "Config"
    nt = SimpleNamespace(custom={"show clock": ("*12:00", 4.0), "show version": (None, None)})
    insp._fill_custom(SimpleNamespace(tele=nt))
    assert "=== show clock\n*12:00" in insp.cust_text.toPlainText()
    assert "(not read yet)" in insp.cust_text.toPlainText() and "2 commands" in insp.cust_head.text()
