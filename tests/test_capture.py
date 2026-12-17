"""Inspector ▸ Capture: per-protocol filters, relevance trimming, multi-link sessions, .pcap merge, the tab."""
from __future__ import annotations

import os
import shutil
import struct
import subprocess
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from labdesk_app import capture as C  # noqa: E402
from labdesk_app.facts import IfFact  # noqa: E402

PCAP_HDR = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1)


class FakeClient:
    """Records capture calls; serves canned packet lists per link."""

    def __init__(self, packets: dict[str, list[dict]], busy: set[str] = frozenset(), stale: set[str] = frozenset()):
        self.packets, self.busy, self.stale = packets, set(busy), set(stale)
        self.calls: list[tuple] = []

    def capture_start(self, lab, link, bpf, maxtime, maxpackets):
        self.calls.append(("start", link, bpf, maxtime, maxpackets))
        if link in self.busy:
            raise RuntimeError("PUT /labs/x/links/y/capture/start -> HTTP 409: link is not started")
        if link in self.stale:
            raise RuntimeError("PUT /labs/x/links/y/capture/start -> HTTP 400: Packet capture already running on link.")
        return {}

    def capture_stop(self, lab, link):
        self.calls.append(("stop", link))
        self.stale.discard(link)

    def capture_packets(self, key):
        return self.packets.get(key, [])

    def capture_pcap(self, key):
        return PCAP_HDR


def _row(no, t, src, dst, proto, info=""):
    return {"no": str(no), "time": f"{t:.6f}", "source": src, "destination": dst, "protocol": proto,
            "length": "60", "info": info or proto}


def _nt(**kw):
    base = dict(ifaces=[IfFact("GigabitEthernet0/0", "Gi0/0", ip="20.0.0.1"),
                        IfFact("GigabitEthernet0/1", "Gi0/1", ip="10.1.1.1")],
                loopback="1.1.1.1", addrs={}, bgp=None, dmvpn=None, config_text=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _data():
    nodes = [SimpleNamespace(key="cml:r1", label="R1"), SimpleNamespace(key="cml:r2", label="R2"),
             SimpleNamespace(key="cml:r3", label="R3")]
    links = [SimpleNamespace(key="cml:L12", a="cml:r1", b="cml:r2", label_a="Gi0/0", label_b="Gi0/0"),
             SimpleNamespace(key="cml:L31", a="cml:r3", b="cml:r1", label_a="Gi0/0", label_b="Gi0/1"),
             SimpleNamespace(key="cml:L23", a="cml:r2", b="cml:r3", label_a="Gi0/1", label_b="Gi0/1"),
             SimpleNamespace(key="kvm:0", a="kvm:PE", b="cml:r1", label_a="ge-0/0/0", label_b="Gi0/2")]
    return SimpleNamespace(lab_id="lab1", nodes=nodes, links=links)


def test_filters_compile_and_fit_cml_limit():
    assert [p.key for p in C.PROTOCOLS] == ["arp", "bgp", "eigrp", "nhrp", "dmvpn"]
    tcpdump = shutil.which("tcpdump")
    for p in C.PROTOCOLS:
        assert len(p.bpf) <= 128, p.key                    # CML PCAPStart.bpfilter maxLength
        if tcpdump:
            r = subprocess.run([tcpdump, "-y", "EN10MB", "-d", p.bpf], capture_output=True, timeout=10)
            assert r.returncode == 0, (p.key, r.stderr)


def test_in_use_from_facts_then_config():
    P = C.BY_KEY
    assert C.in_use(P["arp"], _nt())[0] == "yes"
    assert C.in_use(P["bgp"], _nt())[0] == "unknown"            # config not read, no BGP facts
    assert C.in_use(P["bgp"], _nt(bgp={"local_as": 65000}))[0] == "yes"
    assert C.in_use(P["eigrp"], _nt(config_text="hostname R1\nrouter eigrp 100\n network 20.0.0.0\n"))[0] == "yes"
    assert C.in_use(P["eigrp"], _nt(config_text="hostname R1\nrouter ospf 1\n"))[0] == "no"
    tun = _nt(ifaces=[IfFact("Tunnel0", "Tu0", ip="10.0.0.1")])
    assert C.in_use(P["nhrp"], tun) == ("unknown", "Tu0 exists; running-config not read yet")
    assert C.in_use(P["dmvpn"], _nt(dmvpn=[{"role": "hub", "peers": []}]))[0] == "yes"
    assert C.in_use(P["nhrp"], _nt(config_text="interface Tunnel0\n ip nhrp network-id 1\n"))[0] == "yes"
    assert C.in_use(P["bgp"], None)[0] == "unknown"


def test_relevance_keeps_only_this_protocol_on_this_router():
    own = C.router_addresses(_nt())
    assert own == {"20.0.0.1", "10.1.1.1", "1.1.1.1"}
    bgp = C.BY_KEY["bgp"]
    assert C.relevant(bgp, _row(1, 0, "3.3.3.3", "1.1.1.1", "BGP", "KEEPALIVE"), own)
    assert C.relevant(bgp, _row(2, 0, "1.1.1.1", "3.3.3.3", "TCP", "65212 → 179 [ACK] Seq=1 Ack=20"), own)
    assert not C.relevant(bgp, _row(3, 0, "3.3.3.3", "4.4.4.4", "BGP"), own)       # transit session
    # BGP's server filter also takes IPv4-in-GRE: other tunnelled TCP / EIGRP rows are dropped here
    assert not C.relevant(bgp, _row(9, 0, "1.1.1.1", "3.3.3.3", "TCP", "51012 → 23 [ACK] Seq=1"), own)
    assert C.relevant(bgp, _row(10, 0, "1.1.1.1", "3.3.3.3", "TCP", "179 → 51012 [SYN, ACK] Seq=0"), own)
    assert not C.relevant(bgp, _row(11, 0, "10.0.0.2", "224.0.0.10", "EIGRP", "Hello"), own)
    eigrp = C.BY_KEY["eigrp"]
    assert C.relevant(eigrp, _row(4, 0, "20.0.0.2", "224.0.0.10", "EIGRP", "Hello"), own)
    assert not C.relevant(eigrp, _row(12, 0, "10.0.0.2", "10.0.0.9", "ICMP", "Echo (ping) request"), own)
    assert not C.relevant(eigrp, _row(5, 0, "52:54:00:82:1a:72", "52:54:00:82:1a:72", "LOOP"), own)
    assert C.relevant(C.BY_KEY["arp"], _row(6, 0, "52:54:00:aa:bb:cc", "ff:ff:ff:ff:ff:ff", "ARP"), own)
    assert C.relevant(C.BY_KEY["dmvpn"], _row(7, 0, "192.168.5.5", "192.168.6.6", "ICMP"), own)   # inner GRE
    assert C.relevant(C.BY_KEY["nhrp"], _row(8, 0, "20.0.0.1", "20.0.0.9", "NHRP", "Registration Request"), own)


def test_dmvpn_rows_say_they_came_through_the_tunnel():
    d = C.BY_KEY["dmvpn"]
    assert C.proto_label(d, "EIGRP") == "GRE › EIGRP" and C.proto_label(d, "NHRP") == "NHRP"
    assert C.proto_label(d, "ESP") == "ESP" and C.proto_label(C.BY_KEY["eigrp"], "EIGRP") == "EIGRP"


def test_router_links_skip_kvm_and_name_both_ends():
    links = C.router_links(_data(), "cml:r1")
    assert [(c.link_id, c.label) for c in links] == [("L12", "Gi0/0 → R2 Gi0/0"), ("L31", "Gi0/1 → R3 Gi0/0")]


def test_session_merges_links_trims_and_survives_a_busy_link(tmp_path):
    pk = {"L12": [_row(1, 0.5, "20.0.0.2", "224.0.0.10", "EIGRP", "Hello"),
                  _row(2, 2.1, "52:54:00:82:1a:72", "52:54:00:82:1a:72", "LOOP")],
          "L31": [_row(1, 0.2, "10.1.1.3", "224.0.0.10", "EIGRP", "Hello"),
                  _row(2, 1.7, "10.1.1.1", "10.1.1.3", "EIGRP", "Update")]}
    cl = FakeClient(pk)
    s = C.CaptureSession("lab1", "cml:r1", C.BY_KEY["eigrp"], C.router_links(_data(), "cml:r1"), 30,
                         own=C.router_addresses(_nt()))
    s.start(cl)
    bpf = C.BY_KEY["eigrp"].bpf
    assert bpf.startswith("ip proto 88 or ") and C.IN_GRE in bpf
    assert [c[:4] for c in cl.calls] == [("start", "L12", bpf, 30), ("start", "L31", bpf, 30)]
    assert s.running()
    rows = s.fetch(cl)
    assert [(r.t, r.link, r.info) for r in rows] == [(0.2, "Gi0/1 → R3 Gi0/0", "Hello"),
                                                     (0.5, "Gi0/0 → R2 Gi0/0", "Hello"),
                                                     (1.7, "Gi0/1 → R3 Gi0/0", "Update")]
    assert s.raw_count == 4
    s.stop(cl)
    assert not s.running() and ("stop", "L12") in cl.calls
    one = s.save_pcap(cl, tmp_path / "out.pcap")
    assert one.exists() and one.read_bytes()[:4] == PCAP_HDR[:4]

    busy = FakeClient(pk, busy={"L12"})
    s2 = C.CaptureSession("lab1", "cml:r1", C.BY_KEY["bgp"], C.router_links(_data(), "cml:r1"), 15)
    s2.start(busy)
    assert list(s2.started) == ["L31"] and "not started" in s2.errors["L12"]
    stale = FakeClient(pk, stale={"L31"})
    s4 = C.CaptureSession("lab1", "cml:r1", C.BY_KEY["bgp"], C.router_links(_data(), "cml:r1"), 15)
    s4.start(stale)
    assert set(s4.started) == {"L12", "L31"} and s4.took_over == ["Gi0/1 → R3 Gi0/0"] and not s4.errors
    assert [c[:2] for c in stale.calls] == [("start", "L12"), ("start", "L31"), ("stop", "L31"), ("start", "L31")]
    allbusy = FakeClient(pk, busy={"L12", "L31"})
    s3 = C.CaptureSession("lab1", "cml:r1", C.BY_KEY["arp"], C.router_links(_data(), "cml:r1"), 15)
    s3.start(allbusy)
    assert not s3.running() and s3.stopped


# ------------------------------------------------------------------------------------------------- the tab
@pytest.fixture(scope="module")
def app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


class SyncRunner:
    def submit(self, fn, *a, on_done=None, on_error=None):
        try:
            r = fn(*a)
        except Exception as e:  # noqa: BLE001
            if on_error:
                on_error(e)
            return
        if on_done:
            on_done(r)


def test_capture_tab_start_poll_stop(app, tmp_path, monkeypatch):
    from PySide6.QtCore import QSettings
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(tmp_path))
    from labdesk_app.ui.capture_tab import CaptureTab
    from labdesk_app.ui.inspector import _muted, _rich, _table

    pk = {"L12": [_row(1, 0.4, "3.3.3.3", "1.1.1.1", "BGP", "KEEPALIVE Message")],
          "L31": [_row(1, 0.1, "1.1.1.1", "3.3.3.3", "BGP", "KEEPALIVE Message"),
                  _row(2, 0.3, "2.2.2.2", "3.3.3.3", "BGP", "KEEPALIVE Message")]}   # transit: trimmed
    cl = FakeClient(pk)
    notes = []
    win = SimpleNamespace(ctl=SimpleNamespace(client=cl), runner=SyncRunner(),
                          notify=lambda t, lvl, ms: notes.append((t, lvl)))
    tab = CaptureTab(win, (_table, _muted, _rich))
    tab.buttons["bgp"].setChecked(True)
    nv = SimpleNamespace(key="cml:r1", label="R1", state="BOOTED", tele=_nt(bgp={"local_as": 65000}))
    tab.show_node(nv, _data())
    assert "in use" in tab.use_line.text() and tab.start_btn.isEnabled()
    assert "Gi0/0 → R2 Gi0/0" in tab.empty.text()
    tab._start_stop()
    assert [c[0] for c in cl.calls] == ["start", "start"] and cl.calls[0][2].startswith("tcp port 179 or ")
    assert tab.start_btn.text() == "Stop capture"
    tab._poll()
    assert tab.table.isVisible() or tab.table.rowCount() == 2
    assert [tab.table.item(r, 4).text() for r in range(tab.table.rowCount())] == ["KEEPALIVE Message"] * 2
    assert tab.table.horizontalHeaderItem(4).text() == "INFO"
    assert [tab.table.item(0, c).text() for c in (2, 3)] == ["1.1.1.1", "3.3.3.3"]     # source / destination
    assert tab.buttons["bgp"].isEnabled() and not tab.buttons["arp"].isEnabled()    # the running one stays lit
    assert "2 packets" in tab.status.text()
    tab._start_stop()                                       # Stop
    assert ("stop", "L12") in cl.calls and tab.start_btn.text() == "Start capture"
    assert "ended" in tab.status.text() and "of 3 captured" in tab.status.text()
    opened = []
    monkeypatch.setattr(C, "open_in_wireshark", lambda path, flt="": opened.append((str(path), flt)))
    tab._export(open_it=True)
    assert opened and opened[0][1] == "bgp || tcp.port == 179" and opened[0][0].endswith(".pcap")
    # another router: its own (empty) state; back to R1: the finished capture is still there
    nv3 = SimpleNamespace(key="cml:r3", label="R3", state="BOOTED", tele=_nt())
    tab.show_node(nv3, _data())
    assert tab.table.isHidden() and not tab.ws_btn.isEnabled()
    tab.show_node(nv, _data())
    assert tab.table.rowCount() == 2 and tab.ws_btn.isEnabled()
    stopped = SimpleNamespace(key="cml:r2", label="R2", state="STOPPED", tele=None)
    tab.show_node(stopped, _data())
    assert not tab.start_btn.isEnabled()


def test_cable_links_one_cml_cable_only():
    assert [(c.link_id, c.label) for c in C.cable_links(_data(), "cml:L31")] == [("L31", "R3 Gi0/0 → R1 Gi0/1")]
    assert C.cable_links(_data(), "kvm:0") == [] and C.cable_links(_data(), "cml:gone") == []


def test_in_use_any_is_yes_when_either_end_runs_it():
    r1, r3 = _nt(bgp={"local_as": 65000}), _nt(config_text="hostname R3\n")
    st, why = C.in_use_any(C.BY_KEY["bgp"], [("R1", r1), ("R3", r3)])
    assert st == "yes" and why.startswith("R1:")
    assert C.in_use_any(C.BY_KEY["eigrp"], [("R1", r1), ("R3", r3)])[0] == "unknown"   # R1's config not read
    assert C.in_use_any(C.BY_KEY["eigrp"], [("R3", r3)])[0] == "no"


def test_cable_card_captures_on_that_cable_only(app, tmp_path):
    from PySide6.QtCore import QSettings
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(tmp_path))
    from labdesk_app.ui.capture_tab import CaptureTab
    from labdesk_app.ui.inspector import _muted, _rich, _table

    pk = {"L31": [_row(1, 0.1, "1.1.1.1", "3.3.3.3", "BGP", "KEEPALIVE Message"),
                  _row(2, 0.3, "2.2.2.2", "3.3.3.3", "BGP", "KEEPALIVE Message")]}      # transit is kept on a cable
    cl = FakeClient(pk)
    win = SimpleNamespace(ctl=SimpleNamespace(client=cl), runner=SyncRunner(), notify=lambda *a: None)
    tab = CaptureTab(win, (_table, _muted, _rich), compact=True)
    data = _data()
    data.nodes[0].tele = _nt(bgp={"local_as": 65000})
    data.nodes[2].tele = _nt(config_text="router eigrp 10\n")
    lv = SimpleNamespace(key="cml:L31", a="cml:r3", b="cml:r1", label_a="Gi0/0", label_b="Gi0/1", state="STARTED")
    tab.show_link(lv, data)
    assert "R3 Gi0/0 ↔ R1 Gi0/1" in tab.use_line.text()
    assert tab.buttons["bgp"].text() == "BGP ●" and tab.buttons["eigrp"].text() == "EIGRP ●"
    assert tab.buttons["nhrp"].text() == "NHRP" and "this cable" in tab.empty.text()
    assert tab.start("bgp")
    assert [c[:2] for c in cl.calls] == [("start", "L31")]
    tab._poll()
    assert tab.table.rowCount() == 2 and tab.table.isColumnHidden(5)
    assert not tab.start("arp")                                  # one capture at a time on a cable
    stopped = SimpleNamespace(key="cml:L12", a="cml:r1", b="cml:r2", label_a="Gi0/0", label_b="Gi0/0",
                              state="STOPPED")
    tab.show_link(stopped, data)
    assert not tab.start_btn.isEnabled() and "cable first" in tab.start_btn.toolTip()
