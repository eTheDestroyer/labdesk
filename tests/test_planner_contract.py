"""The planner interfaces LabDesk relies on (site_link, site_lab, plan_lab, main_window/inspector hooks).

For cross-reviewing a planner branch (F): run this file against it - a failure here names an interface LabDesk
uses that changed.  It checks behaviour, not only names.  Agreed with the planner team:
* ``Site.aps`` stays flat per floor and ``Emitter.index`` points into it;
* ``AccessPoint.extra`` carries ``lab_node_id`` / ``lab_unlinked`` and they survive ``to_dict``/``from_dict``;
* copying an access point drops every ``lab_*`` key (a copy is never linked to the same lab node);
* the name-based ``Site.sync_lab_aps`` fallback stays;
* ``wifi_export.plan_token`` (MG-9) gives a string token - checked only once that module exists.
"""
import importlib
import inspect

import pytest

from labdesk_app import wifi_interference as wi
from labdesk_app import wifi_site as ws


def _site():
    s = ws.Site(width=12.0, depth=8.0)
    s.aps = [ws.AccessPoint("AP-A", 2.0, 2.0, 2.6, 20.0, "5", channel=36, width=80),
             ws.AccessPoint("AP-B", 3.0, 2.0, 2.6, 20.0, "5", channel=36, width=80),
             ws.AccessPoint("Neighbour", 11.0, 7.0, 1.0, 20.0, "5", channel=40, width=20, neighbour=True)]
    return s


def test_access_point_fields_labdesk_reads():
    ap = ws.AccessPoint("AP-A", 1.0, 1.0)
    for attr in ("name", "x", "y", "z", "tx_dbm", "band", "channel", "width", "enabled", "from_lab", "neighbour",
                 "extra", "mount"):
        assert hasattr(ap, attr), attr
    assert isinstance(ap.extra, dict) and ap.enabled is True and ap.from_lab is False and ap.neighbour is False
    r = ap.radios()[0]
    assert (r.band, r.channel, r.width) == ("5", 0, 0)


def test_lab_keys_survive_save_and_load():
    s = _site()
    s.aps[0].extra["lab_node_id"] = "n-1234"
    s.aps[1].extra["lab_unlinked"] = "n-5678"
    back = ws.Site.from_dict(s.to_dict())
    assert back.aps[0].extra["lab_node_id"] == "n-1234"
    assert back.aps[1].extra["lab_unlinked"] == "n-5678"
    assert [a.name for a in back.aps] == ["AP-A", "AP-B", "Neighbour"]


def test_aps_flat_and_emitter_index_points_into_them():
    s = _site()
    assert isinstance(s.aps, list) and all(isinstance(a, ws.AccessPoint) for a in s.aps)
    own = s.emitters(None, own=True, neighbours=False)
    assert {e.index for e in own} == {0, 1}
    for e in own:
        ap = s.aps[e.index]
        assert (e.band, e.channel, e.width, e.tx_dbm) == (ap.band, ap.channel, ap.width, ap.tx_dbm)
        assert e.neighbour is False


def test_legal_limits_per_band():
    for band in ("2.4", "5"):
        assert isinstance(ws.LEGAL_EIRP_DBM.get(band), (int, float)), band


def test_channel_conflicts_shape():
    out = wi.channel_conflicts(_site())
    assert out, "two own APs on 36/80 one metre apart must overlap"
    c = out[0]
    assert {c.a.index, c.b.index} == {0, 1}
    assert isinstance(c.b.neighbour, bool) and isinstance(c.text(), str) and c.text()


def test_add_ap_and_name_based_sync():
    s = ws.Site()
    ap = s.add_ap("AP-Hand")
    assert ap is s.aps[-1] and ap.name == "AP-Hand" and ap.from_lab is False
    assert isinstance(s.sync_lab_aps(["AP-Lab1", "AP-Lab2"]), bool)
    lab = [a.name for a in s.aps if a.from_lab]
    assert lab == ["AP-Lab1", "AP-Lab2"]
    assert any(a.name == "AP-Hand" for a in s.aps)                        # hand-drawn APs are kept


def test_copying_an_ap_drops_lab_keys():
    """Agreed: a duplicated AP (or a copied floor) is never linked to the same lab node."""
    s = _site()
    s.aps[0].extra.update(lab_node_id="n-1", lab_unlinked="n-0", note="kept")
    dup = None
    for name in ("duplicate_ap", "copy_ap", "clone_ap"):
        f = getattr(s, name, None)
        if callable(f):
            dup = f(s.aps[0])
            break
    if dup is None:
        pytest.skip("this planner has no AP copy function on Site (the copy is done in the 3D window)")
    assert not any(k.startswith("lab_") for k in dup.extra)


def test_site_window_hooks_labdesk_uses():
    pytest.importorskip("PySide6")
    from labdesk_app.ui import site3d
    params = inspect.signature(site3d.open_site_window).parameters
    for p in ("state", "lab_id", "title", "ap_labels"):
        assert p in params, p
    for meth in ("sync_lab_aps", "flush", "ui_state"):
        assert callable(getattr(site3d.SiteWindow, meth, None)), meth
    src = inspect.getsource(site3d)
    assert src.count("LabDesk hook: site_link") >= 2                       # sync_lab_aps and _del_ap
    assert 'getattr(self, "lab_ap_delete", None)' in src


def test_plan_token_when_present():
    try:
        we = importlib.import_module("labdesk_app.wifi_export")
    except ImportError:
        pytest.skip("wifi_export (MG-9) has not landed")
    tok = getattr(we, "plan_token", None)
    assert callable(tok)
    a, b = tok(_site()), tok(_site())
    assert isinstance(a, str) and a and a == b                             # same plan, same token
    changed = _site()
    changed.aps[0].channel = 44
    assert tok(changed) != a                                               # redone plan, new token
