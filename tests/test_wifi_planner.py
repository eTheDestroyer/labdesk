"""The access point planner: as few access points as reach the target, on channels that do not clash."""
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from labdesk_app import wifi_interference as wi  # noqa: E402
from labdesk_app import wifi_planner as wp  # noqa: E402
from labdesk_app import wifi_site as ws  # noqa: E402
from tests.test_wifi_site_v2 import flat  # noqa: E402


def _covered(site: ws.Site, target: float) -> float:
    """Share of a fine grid of the floor (outside furniture) at the target, with the model's own numbers."""
    walls = site.walls()
    pts = [(x + 0.25, y + 0.25) for x in np.arange(0, site.width, 0.5) for y in np.arange(0, site.depth, 0.5)]
    pts = [(x, y) for x, y in pts if not any(o.x < x < o.x + o.w and o.y < y < o.y + o.d and o.z0 <= site.slice_z
                                             <= o.z0 + o.h for o in site.obstacles)]
    ok = sum(site.best((x, y, site.slice_z), walls, "5")[0] >= target for x, y in pts)
    return 100.0 * ok / len(pts)


def test_plan_reaches_the_target_with_few_access_points_and_no_shared_channel():
    s = flat()
    before = s.to_dict()
    p = wp.plan(s)
    assert s.to_dict() == before                                        # the site itself is not touched
    assert p.covered_pct >= 97.5 and p.count == len(p.added) >= 1
    assert not p.conflicts and p.width == 80
    new = ws.Site.from_dict(before)
    new.aps = p.aps
    assert _covered(new, -60.0) >= 95.0                                 # the model agrees, point by point
    assert not [c for c in wi.channel_conflicts(new) if not c.b.neighbour]
    for a in p.aps:
        assert 0 < a.x < s.width and 0 < a.y < s.depth and a.z == pytest.approx(s.height - 0.3)
        assert a.radio("5") is not None and a.radio("2.4") is not None   # dual band by default
        assert a.tx_dbm <= ws.LEGAL_EIRP_DBM["5"]
    assert all(n.startswith("AP") for n in p.added)
    assert "access point" in p.summary() and "share a channel" in p.summary()


def test_a_weaker_target_needs_no_more_access_points_and_one_spot_cannot_cover_everything():
    s = flat()
    good = wp.plan(s, wp.PlanOptions(target_dbm=-67.0))
    best = wp.plan(s, wp.PlanOptions(target_dbm=-50.0))
    assert good.count <= best.count and best.count >= 2


def test_plan_keeps_neighbours_and_lab_access_points_and_optionally_yours():
    s = flat()
    s.aps.append(ws.AccessPoint("Neighbour", 9.5, 0.5, 2.0, neighbour=True))
    s.aps.append(ws.AccessPoint("Lab AP", 2.0, 2.0, 2.5, from_lab=True))
    p = wp.plan(s)
    names = [a.name for a in p.aps]
    assert "Router" not in names and "Neighbour" in names and "Lab AP" in names
    assert p.aps[-1].neighbour                                          # yours first, the neighbours after
    kept = wp.plan(s, wp.PlanOptions(keep=True))
    assert "Router" in [a.name for a in kept.aps] and kept.count >= 2


def test_spots_stay_off_walls_and_out_of_the_yard():
    s = flat()
    z = wp.mount_height(s, wp.PlanOptions())
    spots = wp.candidates(s, z)
    walls = s.walls()
    assert len(spots) > 20
    for x, y in spots:
        for w in walls:
            a, b = (x, y) if w.axis == "x" else (y, x)
            assert not (abs(a - w.a) < wp.WALL_CLEAR_M and w.b0 <= b <= w.b1)


def test_a_dense_plan_quiets_2_4_and_narrows_5_ghz_instead_of_sharing():
    hall = ws.Site(40.0, 40.0, 4.0, clutter="open")                       # a hall: everyone hears everyone
    hall.normalize()
    p = wp.plan(hall, wp.PlanOptions(target_dbm=-50.0))
    assert p.count >= 4 and not p.conflicts
    radios = [a.radio("2.4") for a in p.aps]
    assert any(r is None or r.tx_dbm < 20.0 for r in radios)               # 1, 6, 11 are not enough for all
    assert any("2.4 GHz" in n for n in p.notes)
    big = ws.Site(70.0, 70.0, 4.0, clutter="open")
    big.normalize()
    q = wp.plan(big, wp.PlanOptions(target_dbm=-50.0, dual_band=False))
    assert q.count > 4 and q.width < 80 and not q.conflicts                # more than four 80 MHz blocks needed
    assert all(a.radio("2.4") is None for a in q.aps)


def test_window_plans_and_undoes():
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from labdesk_app.ui.site3d import SiteWindow
    saved = []
    win = SiteWindow(flat(), lambda d, ui: saved.append(d), "Test", gl=False)
    p = win.plan_aps(show_progress=False)
    assert p is not None and [a.name for a in win.site.aps] == [a.name for a in p.aps]
    assert win.ap_list.count() == len(p.aps) and "access point" in win.p_result.text()
    assert win.p_undo.isEnabled()
    win.undo_plan()
    assert [a.name for a in win.site.aps] == ["Router"] and not win.p_undo.isEnabled()
    win.flush()
    assert [a["name"] for a in saved[-1]["aps"]] == ["Router"]
    # one-click Perfect Green Floor button guarantees >= -55 dBm & >= 25 dB SNR on the simulated phone everywhere
    pg = win.perfect_green_floor(show_progress=False)
    assert pg is not None and pg.covered_pct == pytest.approx(100.0)
    assert pg.sinr_ok_pct == pytest.approx(100.0) and pg.uplink_ok_pct == pytest.approx(100.0)
    assert pg.min_rssi_dbm >= -55.0 and pg.min_sinr_db >= 25.0 and pg.min_uplink_snr_db >= 25.0
    assert not pg.conflicts and not win.r_perfect_status.isHidden() and "✓" in win.r_perfect_status.text()
    win.undo_plan()
    assert [a.name for a in win.site.aps] == ["Router"] and win.r_perfect_status.isHidden()
    win.close()


def test_perfect_green_floor_guarantees_phone_rssi_and_snr_everywhere():
    """Verify against the point-by-point simulated phone (wifi_anim.phone_reading + wifi_link.link) that
    every indoor point receives >= -55 dBm and >= 25 dB bidirectional SNR after Perfect Green alignment."""
    from labdesk_app import wifi_anim as wa
    from labdesk_app import wifi_link as wl
    for site in (flat(), ws.demo_site()):
        res = wp.plan_perfect_green(site)
        assert res.covered_pct == pytest.approx(100.0)
        assert res.sinr_ok_pct == pytest.approx(100.0)
        assert res.uplink_ok_pct == pytest.approx(100.0)
        assert res.min_rssi_dbm >= -55.0 and res.min_sinr_db >= 25.0 and res.min_uplink_snr_db >= 25.0
        assert not res.conflicts
        aligned = ws.Site.from_dict(site.to_dict())
        aligned.aps = res.aps
        walls = aligned.walls()
        xs = np.arange(0.3, aligned.width - 0.2, 0.7)
        ys = np.arange(0.3, aligned.depth - 0.2, 0.7)
        checked = 0
        for x in xs:
            for y in ys:
                if any(o.x < x < o.x + o.w and o.y < y < o.y + o.d and o.z0 <= aligned.slice_z <= o.z0 + o.h
                       for o in aligned.obstacles):
                    continue
                rd = wa.phone_reading(aligned, (float(x), float(y), aligned.slice_z), walls=walls)
                lk = wl.link(aligned, rd.signal, rd.serving, rd.interference, len(rd.sharing))
                assert rd.serving is not None
                assert rd.signal >= -55.0, (x, y, rd.signal)
                assert rd.sinr >= 25.0, (x, y, rd.sinr)
                assert lk is not None and lk.snr_db >= 25.0, (x, y, lk.snr_db)
                checked += 1
        assert checked > 40


def test_scientific_physics_fresnel_diffraction_antenna_and_160mhz():
    """Direct tests of the upgraded RF physics: Fresnel oblique attenuation, frequency-dependent ITU-R P.526
    knife-edge diffraction, 3D antenna radiation patterns, 160 MHz link budget and secondary CCA."""
    from labdesk_app import wifi_link as wl
    # 1. Oblique incidence monotonically increases concrete wall loss and stays exact at normal incidence
    assert ws.oblique_loss_db(18.0, 5.31, 1.0) == pytest.approx(18.0)
    assert ws.oblique_loss_db(18.0, 5.31, 0.7) > ws.oblique_loss_db(18.0, 5.31, 0.9) > 18.0
    assert ws.oblique_loss_db(18.0, 5.31, 0.25) > 20.5
    # 2. Knife-edge diffraction is stronger at 2.4 GHz (longer wavelength) than at 6 GHz
    s = ws.Site(10.0, 8.0, 3.0, clutter="home")
    s.partitions = [ws.Partition("x", 50.0, material="mamad_20", openings=[ws.door(50.0, 0.9, open=True)])]
    # Point 0.6 m into the concrete shadow beside the open door: 2.4 GHz diffracts better than 6 GHz
    l24 = s.wall_loss((2.0, 4.0, 1.0), (8.0, 5.2, 1.0), "2.4")
    l6 = s.wall_loss((2.0, 4.0, 1.0), (8.0, 5.2, 1.0), "6")
    assert l24 < ws.MATERIALS["mamad_20"].loss[0] - 5.0
    assert l6 < ws.MATERIALS["mamad_20"].loss[2] - 10.0
    assert l24 < l6
    # 3. 3D antenna patterns: ceiling radiates downward (-8 dB straight up); omni peaks horizontally
    assert ws.antenna_gain_db("ceiling", -2.0, 2.0) == pytest.approx(0.0)
    assert ws.antenna_gain_db("ceiling", 2.0, 2.0) == pytest.approx(-8.0)
    assert ws.antenna_gain_db("omni", 0.0, 5.0) == pytest.approx(0.0)
    assert ws.antenna_gain_db("omni", 5.0, 5.0) == pytest.approx(-12.0)
    assert ws.antenna_gain_db("isotropic", 5.0, 5.0) == pytest.approx(0.0)
    # 4. 160 MHz 802.11ax link budget no longer crashes and delivers 2402 Mbit/s at MCS 11 (uplink = -43 dBm)
    ap160 = ws.Emitter("AP1", 2.0, 4.0, 2.7, 20.0, "5", 36, 160)
    lk = wl.link(s, -38.0, ap160)
    assert lk is not None and lk.mcs == 11 and lk.rate_hi == pytest.approx(2402.0) and lk.shannon_mbps > 2402.0
    # 5. Secondary 20 MHz overlap triggers IEEE 802.11 secondary CCA at -72 dBm inside the channel
    e80 = ws.Emitter("A", 1, 1, 2.6, 20, "5", 36, 80)
    e20 = ws.Emitter("B", 5, 1, 2.6, 20, "5", 40, 20)
    assert wi.shares(-64.0, -6.0, wi.wc.blocks_overlap(e80, e20)) is True   # -70 dBm inside >= -72 dBm secondary CCA
    assert wi.shares(-68.0, -6.0, wi.wc.blocks_overlap(e80, e20)) is False  # -74 dBm inside < -72 dBm


def test_ap_hardware_models_sprites_and_round_trip():
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from labdesk_app.ui import site3d as s3
    # Every non-generic built-in model ships with a real loadable PNG sprite
    for key, m in ws.AP_MODELS.items():
        ap = ws.AccessPoint("AP1", 2.0, 2.0, 2.4, model=key)
        if key == "generic":
            assert s3.ap_pixmap(ap) is None
        else:
            pm = s3.ap_pixmap(ap)
            assert pm is not None and not pm.isNull() and pm.width() == 256, key
    # Persistence round-trip preserves model & custom image, while generic stays v1-clean
    s = ws.demo_site()
    assert not s.uses_v2()
    s.aps[0].model = "ruckus_h350"
    assert s.uses_v2()
    back = ws.Site.from_dict(s.to_dict())
    assert back.aps[0].model == "ruckus_h350"
    # UI selector updates AP model, mount and thumbnail, and Apply-to-All propagates cleanly
    win = s3.SiteWindow(flat(), gl=False)
    win.perfect_green_floor(show_progress=False)
    win.ap_list.setCurrentRow(0)
    win.a_model.setCurrentIndex(win.a_model.findData("meraki_mr46"))
    assert win.site.aps[0].model == "meraki_mr46" and win.a_preview.pixmap() is not None
    win._apply_model_to_all()
    assert all(a.model == "meraki_mr46" for a in win.site.aps if not a.neighbour)
    win.resize(1200, 760)
    assert not win.grab().isNull()
    win.close()


def test_channel_solver_and_progress_never_stalls_at_85():
    """Regression: auto_channels + _quiet_24 must stay fast on 30+ APs and progress must move smoothly past 85 %."""
    import time
    s = ws.Site(40.0, 30.0, 3.0, clutter="home")
    for x in (25.0, 50.0, 75.0):
        s.partitions.append(ws.Partition("x", x, material="drywall", openings=[ws.door(50.0, 1.0)]))
    for i in range(30):
        ap = ws.AccessPoint(f"AP{i + 1}", 3.0 + (i % 6) * 6.5, 3.0 + (i // 6) * 5.5, 2.7, 20.0, "5")
        ap.set_radio("2.4", True, tx_dbm=20.0)
        s.aps.append(ap)
    placed = set(range(len(s.aps)))
    walls = s.walls()

    t0 = time.monotonic()
    wi.auto_channels(s, bands=["5"], walls=walls)
    dt5 = time.monotonic() - t0
    assert dt5 < 1.5, f"auto_channels(5GHz, 30 APs) too slow: {dt5:.2f}s"

    t1 = time.monotonic()
    notes: list[str] = []
    wp._quiet_24(s, placed, walls, notes)
    dt24 = time.monotonic() - t1
    assert dt24 < 1.5, f"_quiet_24(30 APs) too slow: {dt24:.2f}s"

    # Progress callback on a multi-room floor plan ticks smoothly past 85 % all the way to >= 98 %
    ticks: list[float] = []
    res = wp.plan_perfect_green(flat(), progress=lambda f, _w: ticks.append(f) or True)
    assert res.covered_pct >= 99.9 and res.uplink_ok_pct >= 99.9
    assert any(0.72 < f < 0.85 for f in ticks), ticks
    assert max(ticks) >= 0.98, ticks
