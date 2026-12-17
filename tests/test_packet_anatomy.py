"""Capture ▸ Show packet: decoding a DMVPN frame, the ip mtu / adjust-mss model, the tunnel config, the dialog."""
from __future__ import annotations

import os
import struct
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from labdesk_app import packet_anatomy as P  # noqa: E402


def _ip(src, dst, proto, payload, df=True):
    total = 20 + len(payload)
    hdr = struct.pack("!BBHHHBBH4s4s", 0x45, 0, total, 7, 0x4000 if df else 0, 255, proto, 0,
                      bytes(map(int, src.split("."))), bytes(map(int, dst.split("."))))
    return hdr + payload


def _tcp(sport, dport, data=b"", mss=None, syn=False):
    opts = struct.pack("!BBH", 2, 4, mss) if mss else b""
    doff = (20 + len(opts)) // 4
    return struct.pack("!HHIIHHHH", sport, dport, 1, 0, (doff << 12) | (0x02 if syn else 0x18), 4128, 0, 0) + opts + data


def _gre_key(inner, key=100000):
    return struct.pack("!HHI", 0x2000, 0x0800, key) + inner


def _eth(payload):
    return b"\xaa" * 6 + b"\xbb" * 6 + b"\x08\x00" + payload


def _pcap(frames):
    out = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1)
    for f in frames:
        out += struct.pack("<IIII", 0, 0, len(f), len(f)) + f
    return out


def _dmvpn_tcp(data_len, mss=None, syn=False):
    inner = _ip("10.0.0.1", "10.0.0.2", 6, _tcp(51234, 179, b"x" * data_len, mss, syn))
    return _eth(_ip("192.0.2.1", "198.51.100.1", 47, _gre_key(inner)))


def test_full_size_dmvpn_segment_decodes_layer_by_layer():
    a = P.decode(_dmvpn_tcp(1360))
    assert [(lay.title, lay.size) for lay in a.layers] == [
        ("Ethernet", 14), ("Outer IPv4", 20), ("GRE + key", 8), ("Inner IPv4", 20), ("TCP", 20), ("BGP", 1360)]
    assert (a.inner_ip, a.outer_ip, a.tcp_data, a.frame_len) == (1400, 1428, 1360, 1442)
    gre = a.layers[2]
    assert ("tunnel key", "100000") in gre.fields and a.tunnelled and not a.protected
    texts = [(c.ok, c.text) for c in P.checks(a, P.TunnelSettings())]
    assert all(ok for ok, _ in texts if ok is not None)
    assert any("inner packet 1400 B ≤ ip mtu 1400" in t for _, t in texts)


def test_oversize_and_syn_mss_are_flagged():
    a = P.decode(_dmvpn_tcp(1420))
    bad = [c.text for c in P.checks(a, P.TunnelSettings()) if c.ok is False]
    assert any("> adjust-mss 1360" in t for t in bad) and any("> ip mtu 1400" in t for t in bad)
    syn = P.decode(_dmvpn_tcp(0, mss=1460, syn=True))
    assert syn.syn_mss == 1460 and ("MSS option", "1460 B") in syn.layers[4].fields
    assert any("rewrites it to 1360" in c.text for c in P.checks(syn, P.TunnelSettings()))


def test_esp_hides_the_inner_packet_and_short_frames_show_padding():
    esp = _eth(_ip("192.0.2.1", "198.51.100.1", 50, struct.pack("!II", 0xC0FFEE, 9) + b"\x00" * 120))
    a = P.decode(esp)
    assert [lay.key for lay in a.layers] == ["eth", "ip", "esp", "enc"] and a.protected
    assert ("SPI", "0x00c0ffee") in a.layers[2].fields
    hello = _eth(_ip("10.1.1.1", "224.0.0.10", 88, b"\x02" * 20)) + b"\x00" * 6     # padded to 60
    h = P.decode(hello)
    assert [lay.title for lay in h.layers] == ["Ethernet", "IPv4", "EIGRP", "Ethernet padding"]
    assert any("not tunnelled" in c.text for c in P.checks(h, P.TunnelSettings()))


def test_pcap_frames_classic_and_pcapng():
    frames = [_dmvpn_tcp(10), _dmvpn_tcp(20)]
    assert P.pcap_frames(_pcap(frames)) == frames
    shb = struct.pack("<IIIHHq", 0x0A0D0D0A, 28, 0x1A2B3C4D, 1, 0, -1) + struct.pack("<I", 28)
    idb = struct.pack("<IIHHI", 1, 20, 1, 0, 65535) + struct.pack("<I", 20)
    f = frames[0]
    pad = (-len(f)) % 4
    epb_len = 32 + len(f) + pad
    epb = struct.pack("<IIIIIII", 6, epb_len, 0, 0, 0, len(f), len(f)) + f + b"\x00" * pad + struct.pack("<I", epb_len)
    assert P.pcap_frames(shb + idb + epb) == [f]
    assert P.pcap_frames(b"junk") == []


def test_model_1400_1360_and_ipsec_still_fits():
    a = P.model(P.TunnelSettings())
    assert (a.inner_ip, a.outer_ip, a.tcp_data) == (1400, 1428, 1360)
    notes = [c.text for c in P.checks(a, P.TunnelSettings())]
    assert "1360 data + 20 TCP + 20 IP = 1400 = ip mtu; + 8 GRE + 20 outer IP = 1428" in notes
    sec = P.model(P.TunnelSettings(ipsec=True))
    assert sec.outer_ip <= P.PHYSICAL_MTU and any(lay.key == "esp" for lay in sec.layers)
    big = P.model(P.TunnelSettings(mtu=1500, mss=1460))
    assert any(c.ok is False for c in P.checks(big, P.TunnelSettings(mtu=1500, mss=1460)))     # 1528 > 1500


def test_tunnel_settings_from_running_config():
    cfg = ("hostname R1\n!\ninterface GigabitEthernet0/0\n ip mtu 1500\n!\ninterface Tunnel0\n"
           " ip address 172.16.0.1 255.255.255.0\n ip mtu 1380\n ip tcp adjust-mss 1340\n tunnel mode gre multipoint\n"
           " tunnel key 100000\n tunnel protection ipsec profile P\n!\n")
    s = P.tunnel_settings([("R3", None), ("R1", cfg)])
    assert (s.mtu, s.mss, s.key, s.ipsec, s.source) == (1380, 1340, True, True, "R1 Tunnel0")
    d = P.tunnel_settings([("R1", "hostname R1\n")])
    assert (d.mtu, d.mss) == (1400, 1360) and d.source == "the usual DMVPN values"


@pytest.fixture(scope="module")
def app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_dialog_is_simple_packet_answer_and_header(app):
    from labdesk_app.ui.packet_view import PacketDialog
    dlg = PacketDialog(None, P.decode(_dmvpn_tcp(1360), "Packet #3 · BGP"), P.TunnelSettings(), "R1 ↔ R3")
    assert dlg.b_this.isChecked() and dlg.title.text() == "Packet #3 · BGP"
    assert "✓ Fits - no fragmentation" in dlg.answer.text()
    assert dlg.why.text() == "1360 data + 40 headers = 1400 (limit 1400)  →  + 28 tunnel = 1428 on the cable (max 1500)"
    assert dlg.grid.layer.title == "Outer IPv4" and len(dlg.grid.rows) == 5          # RFC 791: five 32-bit rows
    assert [c[0] for c in dlg.grid.rows[3]] == ["SOURCE IP ADDRESS"] and dlg.grid.rows[3][0][1] == "192.0.2.1"
    assert all(sum(c[2] for c in row) == 32 for row in dlg.grid.rows)
    dlg.bar.picked.emit(2)                                                          # click the GRE box
    assert dlg.grid.layer.key == "gre" and ("KEY", "100000", 32) in dlg.grid.rows[1]
    dlg.bar.picked.emit(5)                                                          # data: one block
    assert dlg.grid.rows == [[("BGP", "1360 bytes", 32, 10880)]]
    dlg.b_full.setChecked(True)
    assert dlg.title.text() == "Biggest packet the tunnel carries"
    dlg.grab()                                                                      # paints without errors
    big = PacketDialog(None, P.decode(_dmvpn_tcp(1420)), P.TunnelSettings(), "")
    assert "✕ Too big for the tunnel: 1460 bytes (limit 1400)" in big.answer.text()
    only_model = PacketDialog(None, None, P.TunnelSettings(), "")
    assert only_model.b_full.isChecked() and not only_model.b_this.isEnabled()
    only_model.grab()


def test_capture_card_show_packet_reads_that_frame(app, tmp_path, monkeypatch):
    from PySide6.QtCore import QSettings
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(tmp_path))
    from test_capture import FakeClient, SyncRunner, _data, _row

    from labdesk_app.ui.capture_tab import CaptureTab
    from labdesk_app.ui.inspector import _muted, _rich, _table
    pk = {"L31": [dict(_row(1, 0.1, "10.0.0.1", "10.0.0.2", "BGP", "KEEPALIVE"), no="1"),
                  dict(_row(2, 0.2, "10.0.0.1", "10.0.0.2", "BGP", "UPDATE"), no="2")]}
    cl = FakeClient(pk)
    cl.capture_pcap = lambda key: _pcap([_dmvpn_tcp(19), _dmvpn_tcp(1360)])
    win = SimpleNamespace(ctl=SimpleNamespace(client=cl), runner=SyncRunner(), notify=lambda *a: None)
    tab = CaptureTab(win, (_table, _muted, _rich), compact=True)
    tab.show()
    lv = SimpleNamespace(key="cml:L31", a="cml:r3", b="cml:r1", label_a="Gi0/0", label_b="Gi0/1", state="STARTED")
    tab.show_link(lv, _data())
    tab.start("bgp")
    tab._poll()
    popped = []
    monkeypatch.setattr(tab, "_pop", lambda a, s, sub: popped.append((a, s, sub)))
    tab.show_packet()                                        # nothing selected: the model
    assert popped[-1][0] is None and "no packet selected" in popped[-1][2]
    tab.table.selectRow(1)
    tab.show_packet()
    a, s, sub = popped[-1]
    assert a.title == "Packet #2 · BGP" and a.tcp_data == 1360 and "UPDATE" in sub
    assert (s.mtu, s.mss) == (1400, 1360)


def test_packet_diagram_button_is_above_the_list_and_follows_the_selection(app, tmp_path):
    """The button used to sit under the packet list, off the bottom of the inspector; an open diagram
    switches to the packet clicked in the list."""
    from PySide6.QtCore import QSettings
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(tmp_path))
    from test_capture import FakeClient, SyncRunner, _data, _row

    from labdesk_app.ui.capture_tab import CaptureTab
    from labdesk_app.ui.inspector import _muted, _rich, _table
    pk = {"L31": [dict(_row(i, 0.1 * i, "10.0.0.1", "10.0.0.2", "BGP", "UPDATE"), no=str(i)) for i in (1, 2, 3)]}
    cl = FakeClient(pk)
    cl.capture_pcap = lambda key: _pcap([_dmvpn_tcp(10), _dmvpn_tcp(500), _dmvpn_tcp(1360)])
    win = SimpleNamespace(ctl=SimpleNamespace(client=cl), runner=SyncRunner(), notify=lambda *a: None)
    tab = CaptureTab(win, (_table, _muted, _rich), compact=True)
    tab.resize(380, 900)
    tab.show()
    lv = SimpleNamespace(key="cml:L31", a="cml:r3", b="cml:r1", label_a="Gi0/0", label_b="Gi0/1", state="STARTED")
    tab.show_link(lv, _data())
    tab.start("bgp")
    tab._poll()
    app.processEvents()
    lay = tab.layout()
    order = [lay.itemAt(i).widget() for i in range(lay.count())]
    assert order.index(tab.pkt_btn.parentWidget()) < order.index(tab.table)
    assert tab.pkt_btn.text() == "Show packet diagram" and tab.pkt_hint.isVisible()
    tab.table.selectRow(0)
    tab.show_packet()
    dlg = tab._dialog
    assert dlg.isVisible() and dlg.title.text() == "Packet #1 · BGP"
    tab.table.selectRow(2)                                    # the open diagram follows the click
    assert tab._dialog is dlg and dlg.title.text() == "Packet #3 · BGP" and dlg.current().tcp_data == 1360
    dlg.b_full.setChecked(True)                               # on 'Biggest packet', a click goes back to the packet
    tab.table.selectRow(1)
    assert dlg.b_this.isChecked() and dlg.title.text() == "Packet #2 · BGP"
    dlg.close()
    tab.timer.stop()


def test_endpoints_from_tunnel_config_and_show_dmvpn():
    from labdesk_app.facts import IfFact
    r3_cfg = ("interface GigabitEthernet0/1\n ip address 13.13.13.3 255.255.255.0\n!\ninterface Tunnel0\n"
              " ip address 172.16.0.3 255.255.255.0\n tunnel source GigabitEthernet0/1\n tunnel key 100000\n!\n")
    r3 = SimpleNamespace(ifaces=[IfFact("GigabitEthernet0/1", "Gi0/1", ip="13.13.13.3"),
                                 IfFact("Tunnel0", "Tu0", ip="172.16.0.3")], dmvpn=None, config_text=r3_cfg)
    r1 = SimpleNamespace(ifaces=[], config_text=None,                       # R1 not read yet: its hub says it
                         dmvpn=None)
    hub = SimpleNamespace(ifaces=[], config_text=None, dmvpn=[{"short": "Tu0", "peers": [
        {"name": "R1", "tunnel_ip": "172.16.0.1", "nbma": "31.31.31.1"}]}])
    eps = P.endpoints([("R3", r3), ("R1", r1), ("HUB", hub)])
    assert (eps[0].tunnel_ip, eps[0].nbma, eps[0].source_if, eps[0].iface) == ("172.16.0.3", "13.13.13.3", "Gi0/1", "Tu0")
    assert (eps[1].tunnel_ip, eps[1].nbma) == ("172.16.0.1", "31.31.31.1")
    a = P.model(P.TunnelSettings(), eps[0], eps[1])
    assert P.addresses(a) == [("Outer (underlay)", P.G_UNDERLAY, "13.13.13.3 (R3 Gi0/1)", "31.31.31.1 (R1)"),
                              ("Inner (in the tunnel)", P.G_INNER, "172.16.0.3 (R3 Tu0)", "172.16.0.1 (R1)")]
    assert P.addresses(P.decode(_dmvpn_tcp(10)))[0][2:] == ("192.0.2.1", "198.51.100.1")


def test_dialog_shows_source_and_destination(app):
    from labdesk_app.ui.packet_view import PacketDialog
    eps = [P.Endpoint("R3", "172.16.0.3", "13.13.13.3", "Tu0", "Gi0/1"), P.Endpoint("R1", "172.16.0.1", "31.31.31.1")]
    dlg = PacketDialog(None, None, P.TunnelSettings(), "", eps)
    text = dlg.addr.text()
    assert "On the cable" in text and "13.13.13.3 (R3 Gi0/1)" in text and "Inside the tunnel" in text
    assert "172.16.0.1 (R1)" in text
    real = PacketDialog(None, P.decode(_dmvpn_tcp(10)), P.TunnelSettings(), "", eps)
    assert "192.0.2.1" in real.addr.text() and "10.0.0.1" in real.addr.text()
    hello = PacketDialog(None, P.decode(_eth(_ip("10.1.1.1", "224.0.0.10", 88, b"\x02" * 40))), P.TunnelSettings())
    assert "From" in hello.addr.text() and "Not inside the tunnel" in hello.answer.text()

def test_header_grids_are_32_bits_wide():
    for a in (P.decode(_dmvpn_tcp(1360, mss=1360, syn=True)), P.model(P.TunnelSettings(ipsec=True))):
        for lay in a.layers:
            for row in P.header_grid(lay):
                assert sum(c[2] for c in row) == 32, (lay.title, row)
    tcp = P.header_grid(P.decode(_dmvpn_tcp(0, mss=1360, syn=True)).layers[4])
    assert tcp[3][1] == ("FLAGS", "SYN", 12) and tcp[-1] == [("OPTIONS", "1360 B", 32, 32)]
    eth = P.header_grid(P.decode(_dmvpn_tcp(0)).layers[0])
    assert [P.cell_bits(r[0]) for r in eth] == [48, 48, 16]          # a MAC is 48 bits, the EtherType 16
    inner = P.header_grid(P.model(P.TunnelSettings()).layers[3])
    assert inner[2][1] == ("PROTOCOL", "6 TCP", 8) and inner[0][3] == ("TOTAL LENGTH", "1400 B", 16)


def test_every_header_field_has_hover_help_and_a_place():
    udp = _ip("192.0.2.1", "198.51.100.1", 17, struct.pack("!HHHH", 4500, 4500, 16, 0) + b"\x00" * 8)
    vlan = b"\x00\x11\x22\x33\x44\x55" + b"\x66\x77\x88\x99\xaa\xbb" + struct.pack("!HHH", 0x8100, 30, 0x0800) + \
        _ip("10.1.1.1", "10.1.1.2", 6, _tcp(1000, 179, b"x" * 10))
    packets = [P.decode(_dmvpn_tcp(1360, mss=1360, syn=True)), P.decode(_eth(udp)), P.decode(vlan),
               P.model(P.TunnelSettings()), P.model(P.TunnelSettings(ipsec=True))]
    seen = set()
    for a in packets:
        for lay in a.layers:
            rows = P.header_grid(lay)
            if rows:
                assert P.header_ref(lay), lay.title
            for row in rows:
                for c in row:
                    assert P.field_help(lay, c[0]), (lay.key, c[0])
                    seen.add(lay.key)
    assert {"eth", "vlan", "ip", "gre", "tcp", "udp", "esp"} <= seen
    outer, inner = P.model(P.TunnelSettings()).layers[1], P.model(P.TunnelSettings()).layers[3]
    assert "tunnel source" in P.field_help(outer, "SOURCE IP ADDRESS")
    assert "really sent" in P.field_help(inner, "SOURCE IP ADDRESS")
    assert "1500" in P.field_help(outer, "TOTAL LENGTH") and "ip mtu" in P.field_help(inner, "TOTAL LENGTH")
    assert P.where(16, 16) == "Bits 16-31 (bytes 2-3) of the header" and P.where(48, 3) == "Bits 48-50 of the header"
    ip_rows = P.header_grid(outer)
    offs = P.cell_offsets(ip_rows)
    assert offs[0] == [0, 4, 8, 16] and offs[3] == [96] and offs[4] == [128]   # source IP at byte 12, dest at 16


def test_pointing_at_a_box_and_a_field(app):
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from labdesk_app.ui.packet_view import PacketDialog

    def move(w, pt):
        app.sendEvent(w, QMouseEvent(QMouseEvent.MouseMove, QPointF(pt), w.mapToGlobal(QPointF(pt)),
                                     Qt.NoButton, Qt.NoButton, Qt.NoModifier))

    dlg = PacketDialog(None, P.decode(_dmvpn_tcp(1360)), P.TunnelSettings())
    dlg.resize(1000, 700)
    dlg.show()
    app.processEvents()
    gre = next(i for i, lay in enumerate(dlg.bar.anatomy.layers) if lay.key == "gre")
    move(dlg.bar, dlg.bar._boxes[gre].center())
    assert dlg.grid.layer.key == "gre" and dlg.bar.selected == gre
    from PySide6.QtCore import QEvent
    app.sendEvent(dlg.bar, QEvent(QEvent.Leave))                    # going down to the diagram keeps GRE
    assert dlg.grid.layer.key == "gre"
    dlg.grid.repaint()
    cell = next(r for r, ri, ci in dlg.grid._cells if dlg.grid.rows[ri][ci][0] == "KEY")
    move(dlg.grid, cell.center())
    tip = dlg.grid.help_text(*dlg.grid.hover)
    assert "KEY" in tip and "tunnel key" in tip and "bytes 4-7" in tip and "RFC 2890" in tip
    dlg.close()
