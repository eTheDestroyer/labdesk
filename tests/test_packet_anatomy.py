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


def test_dialog_switches_between_packet_and_model(app):
    from labdesk_app.ui.packet_view import PacketDialog
    dlg = PacketDialog(None, P.decode(_dmvpn_tcp(1360), "Packet #3 · BGP"), P.TunnelSettings(), "R1 ↔ R3")
    assert dlg.b_this.isChecked() and "Packet #3" in dlg.title.text() and "✓" in dlg.notes.text()
    assert len(dlg.bar._brackets()) == 3 and dlg.table.rowCount() > 6
    dlg.b_full.setChecked(True)
    dlg.mss.setValue(1400)                                   # 1400 + 40 > ip mtu 1400
    assert "Full-size" in dlg.title.text() and "✕" in dlg.notes.text()
    dlg.grab()                                               # paints without errors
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
