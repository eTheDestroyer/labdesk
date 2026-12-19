"""labdesk-survey v1 files: schema checks, versions, round trip, atomic 0600 writes, TR-181 import."""
import copy
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from labdesk_app import survey as sv

FIX = Path(__file__).parent / "fixtures" / "tr181"
DEVICE = {"model": "Pixel 8", "os": "Android 15", "app": "LabDesk Survey 0.1"}
CPE = {"model": "FRITZ!Box 7590", "os": "FRITZ!OS 7.57", "app": "tr181-dump"}
SPOT = dict(x=3.5, y=2.0, z=1.0, pos_sd_m=0.5)


def good_doc() -> dict:
    d = sv.new_survey("site-42", level="EG", unit="m", device=DEVICE, captured_at="2026-12-19T10:00:00Z",
                      states={"door-kitchen": "closed"}, own_ssids=["Home"])
    sv.add_point(d, x=1.0, y=2.0, z=1.2, pos_sd_m=0.3, bssid="AC-84-C6-12-34-56", ssid="Home", band="2.4GHz",
                 channel=6, width=20, rssi_dbm=-48, snr_db=44, connected=True, source="phone")
    sv.add_point(d, x=4.0, y=2.0, z=1.2, pos_sd_m=0.3, t="2026-12-19T10:01:00Z", bssid="ac:84:c6:12:34:57",
                 ssid="Home", band="5", channel=36, rssi_dbm=-61.5, connected=False, source="controller")
    sv.add_ap_side(d, ap_name="AP-Living", client_id="phone-1", rssi_at_ap_dbm=-55, spot_id="S1")
    sv.add_ap_side(d, bssid="ac:84:c6:12:34:57", client_id="phone-1", rssi_at_ap_dbm=-63)
    sv.mark_spot(d, "S1", 1.0, 2.0, 1.2, 0.3, note="by the sofa", t="2026-12-19T10:00:30Z")
    return d


def _tr181_row(ssid_line: str, bssid: str = "00:11:22:33:44:55") -> str:
    prefix = "Device.WiFi.NeighboringWiFiDiagnostic.Result.1."
    text = ssid_line.replace('"SSID"', f'"{prefix}SSID"') if ssid_line.startswith('"') else prefix + ssid_line
    return text + f"\n{prefix}BSSID={bssid}\n{prefix}Channel=6\n{prefix}SignalStrength=-50\n"


# ------------------------------------------------------------------------------------------------- building

def test_good_file_is_valid_and_normalized():
    d = good_doc()
    assert sv.validate(d) == []
    assert d["format"] == "labdesk-survey" and d["version"] == 1
    p = d["points"][0]
    assert p["bssid"] == "ac:84:c6:12:34:56" and p["band"] == "2.4"
    assert d["points"][1]["t"] == "2026-12-19T10:01:00Z"
    assert p["t"] == d["captured_at"]                      # defaults to the capture time
    assert "width" not in d["points"][1] and "snr_db" not in d["points"][1]


def test_empty_scan_is_valid():
    d = sv.new_survey("site-1", device={"model": "X"})
    assert d["points"] == [] and sv.validate(d) == []


def test_mark_spot_replaces_same_id():
    d = good_doc()
    sv.mark_spot(d, "S1", 9, 9, 0, 1.0)
    sv.mark_spot(d, "S2", 1, 1, 0, 0.2)
    assert [s["spot_id"] for s in d["spots"]] == ["S1", "S2"]
    assert d["spots"][0]["x"] == 9 and "note" not in d["spots"][0]
    assert sv.validate(d) == []


# ------------------------------------------------------------------------------------------------- validation

BAD_POINT = [
    ("band", "3", "band"),
    ("band", None, "band"),
    ("channel", 0, "channel"),
    ("channel", "36", "channel"),
    ("channel", 6.0, "channel"),
    ("rssi_dbm", 5, "rssi_dbm"),
    ("rssi_dbm", -130, "rssi_dbm"),
    ("rssi_dbm", "-50", "rssi_dbm"),
    ("source", "laptop", "source"),
    ("pos_sd_m", -0.1, "pos_sd_m"),
    ("connected", "yes", "connected"),
    ("connected", 1, "connected"),
    ("x", "1", ".x"),
    ("bssid", "not-a-mac", "bssid"),
    ("ssid", 5, "ssid"),
    ("ssid", "Neighbour", "neighbour's SSID"),
    ("hidden", "no", "hidden"),
    ("level", 1.5, "level"),
    ("level", "OG1", "level"),
    ("width", "80MHz", "width"),
    ("snr_db", "high", "snr_db"),
    ("t", None, ".t"),
    ("device", {"model": ""}, "device.model"),
]


@pytest.mark.parametrize("key,value,needle", BAD_POINT)
def test_bad_point_field_caught(key, value, needle):
    d = good_doc()
    d["points"][0][key] = value
    problems = sv.validate(d)
    assert problems and all(pr.startswith("points[0]") for pr in problems), problems
    assert any(needle in pr for pr in problems), problems


@pytest.mark.parametrize("key", ["rssi_dbm", "source", "channel", "band", "connected", "pos_sd_m", "bssid"])
def test_missing_point_field_caught(key):
    d = good_doc()
    del d["points"][1][key]
    assert any(pr.startswith(f"points[1].{key}") for pr in sv.validate(d))


@pytest.mark.parametrize("mutate,needle", [
    (lambda d: d.pop("site_ref"), "site_ref"),
    (lambda d: d.update(site_ref=""), "site_ref"),
    (lambda d: d.pop("captured_at"), "captured_at"),
    (lambda d: d.pop("device"), "device"),
    (lambda d: d["device"].update(model=""), "device.model"),
    (lambda d: d["device"].update(os=3), "device.os"),
    (lambda d: d.update(points=None), "points"),
    (lambda d: d.update(states=[]), "states"),
    (lambda d: d.update(level=[1]), "level"),
    (lambda d: d["ap_side"][0].pop("ap_name"), "ap_name or bssid"),
    (lambda d: d["ap_side"][1].update(client_id=""), "client_id"),
    (lambda d: d["ap_side"][0].update(rssi_at_ap_dbm=10), "rssi_at_ap_dbm"),
    (lambda d: d["ap_side"][0].update(spot_id=""), "spot_id"),
    (lambda d: d["ap_side"][0].pop("t"), "ap_side[0].t"),
    (lambda d: d["spots"][0].update(pos_sd_m=-1), "spots[0].pos_sd_m"),
    (lambda d: d.update(format="other"), "format"),
    (lambda d: d.update(version=2), "version"),
])
def test_bad_file_field_caught(mutate, needle):
    d = good_doc()
    mutate(d)
    problems = sv.validate(d)
    assert any(needle in pr for pr in problems), problems


def test_validate_non_object():
    assert sv.validate([]) and sv.validate(None)


# ---------------------------------------------------------------------------------------- device identity rule

def test_every_point_has_device_identity():
    d = good_doc()
    d["points"][1]["device"] = {"model": "iPhone 16", "os": "iOS 18", "app": "LabDesk"}
    assert sv.validate(d) == []
    assert sv.point_device(d, d["points"][0])["model"] == "Pixel 8"         # the file's device
    assert sv.point_device(d, d["points"][1])["model"] == "iPhone 16"       # its own
    d["device"] = {"os": "Android"}                                         # no model: refused
    assert any("device.model" in pr for pr in sv.validate(d))


# ------------------------------------------------------------------------------------------------- versions

@pytest.mark.parametrize("v", [1, "1", "1.3", "1.3.7", 1.2])
def test_minor_versions_accepted(v):
    d = good_doc()
    d["version"] = v
    back = sv.load(json.dumps(d))
    assert back["version"] == v and sv.validate(back) == []


@pytest.mark.parametrize("v", [2, "2.0", "0.9", "abc", None, True])
def test_unknown_major_version_refused(v):
    d = good_doc()
    d["version"] = v
    with pytest.raises(sv.SurveyError, match="version"):
        sv.load(json.dumps(d))


def test_unknown_major_version_refused_from_file(tmp_path):
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"format": "labdesk-survey", "version": "2.1", "points": []}))
    with pytest.raises(sv.SurveyError, match="not supported"):
        sv.load(f)
    with pytest.raises(sv.SurveyError):
        sv.dump({"format": "labdesk-survey", "version": 3}, tmp_path / "x.json", check=False)


def test_wrong_format_and_bad_json_refused(tmp_path):
    with pytest.raises(sv.SurveyError, match="format"):
        sv.load('{"format": "wifi-plan", "version": 1}')
    with pytest.raises(sv.SurveyError, match="JSON"):
        sv.load("{not json")
    with pytest.raises(sv.SurveyError, match="cannot read"):
        sv.load(tmp_path / "missing.json")


# ---------------------------------------------------------------------------------------- round trip / writing

def test_unknown_keys_survive_round_trip(tmp_path):
    d = good_doc()
    d["version"] = "1.4"
    d["planner_hint"] = {"walls": [1, 2, 3]}
    d["device"]["serial"] = "XYZ"
    d["points"][0]["accel"] = [0.1, 0.0, 9.8]
    d["ap_side"][0]["vendor_extra"] = None
    d["states"]["window-3"] = {"open": 0.5}
    want = copy.deepcopy(d)
    f = tmp_path / "survey.json"
    sv.dump(d, f)
    back = sv.load(f)
    assert back == want
    assert list(back) == list(want)                                         # key order kept too
    f2 = tmp_path / "again.json"
    sv.dump(back, f2)
    assert f2.read_text() == f.read_text()


def test_dump_refuses_invalid_unless_unchecked(tmp_path):
    d = good_doc()
    d["points"][0]["band"] = "7"
    with pytest.raises(sv.SurveyError, match="band"):
        sv.dump(d, tmp_path / "s.json")
    assert not (tmp_path / "s.json").exists()
    sv.dump(d, tmp_path / "s.json", check=False)
    assert sv.load(tmp_path / "s.json")["points"][0]["band"] == "7"


@pytest.mark.linux_only
def test_dump_is_0600_and_atomic(tmp_path, monkeypatch):
    f = tmp_path / "survey.json"
    f.write_text("old")
    os.chmod(f, 0o644)
    sv.dump(good_doc(), f)
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
    assert sv.load(f)["site_ref"] == "site-42"
    assert [p.name for p in tmp_path.iterdir()] == ["survey.json"]          # no temp file left

    calls = []
    real = os.replace
    monkeypatch.setattr(sv.os, "replace", lambda a, b: calls.append((a, b)) or real(a, b))
    sv.dump(good_doc(), f)
    assert len(calls) == 1 and Path(calls[0][0]).parent == tmp_path and Path(calls[0][1]) == f

    before = f.read_text()

    def boom(a, b):
        raise OSError("disk full")
    monkeypatch.setattr(sv.os, "replace", boom)
    with pytest.raises(OSError):
        sv.dump(good_doc(), f)
    assert f.read_text() == before                                          # old file untouched
    assert [p.name for p in tmp_path.iterdir()] == ["survey.json"]          # temp cleaned up


def test_no_network_code():
    src = Path(sv.__file__).read_text()
    for mod in ("socket", "urllib", "http", "requests", "ssl"):
        assert f"import {mod}" not in src and f"from {mod}" not in src
    assert "PySide6" not in src and "survey" in sys.modules["labdesk_app.survey"].__name__


# ------------------------------------------------------------------------------------------------- TR-181

def _import(name: str) -> dict:
    return sv.from_tr181((FIX / name).read_text(), **SPOT, t="2026-12-19T09:00:00Z", site_ref="site-42",
                         level="OG1", unit="m", device=CPE)


def _by_bssid(doc):
    return {p["bssid"]: p for p in doc["points"]}


def test_tr181_flat_text():
    d = _import("neighbors_flat.txt")
    assert sv.validate(d) == []
    pts = _by_bssid(d)
    assert set(pts) == {"ac:84:c6:12:34:56", "ac:84:c6:12:34:57", "3c:a6:2f:01:02:03"}
    a = pts["ac:84:c6:12:34:56"]
    assert (a["band"], a["channel"], a["width"], a["rssi_dbm"], a["snr_db"]) == ("2.4", 6, 20, -48, 44)
    b = pts["ac:84:c6:12:34:57"]                                            # "path" "value" variant
    assert (b["band"], b["channel"], b["width"], b["rssi_dbm"], b["snr_db"]) == ("5", 36, 80, -57, 38)
    c = pts["3c:a6:2f:01:02:03"]                                            # path value; band from channel
    assert c["band"] == "5" and "width" not in c and "snr_db" not in c
    assert all(p["ssid"] is None for p in d["points"])                     # no own_ssids: every SSID dropped
    assert "FRITZ!Box 7590" not in sv.dumps(d).replace(CPE["model"], "")
    for p in d["points"]:
        assert p["connected"] is False and p["source"] == "tr181"
        assert (p["x"], p["y"], p["z"], p["pos_sd_m"], p["t"]) == (3.5, 2.0, 1.0, 0.5, "2026-12-19T09:00:00Z")
        assert p["level"] == 0                                             # file level "OG1" is no integer
    imp = d["import"]
    assert (imp["results"], imp["imported"], imp["skipped"]) == (4, 3, 1)
    assert imp["diagnostics_state"] == "Complete"
    assert any("Result.3" in n and "SignalStrength" in n for n in imp["notes"])
    assert not any("DiagnosticsState" in n for n in imp["notes"])
    assert "Result.4: band 5 guessed from channel 100 (no OperatingFrequencyBand)" in imp["notes"]


def test_tr181_json_tree():
    d = _import("neighbors_tree.json")
    assert sv.validate(d) == []
    pts = _by_bssid(d)
    assert set(pts) == {"00:3a:7d:11:22:33", "00:3a:7d:11:22:34", "00:3a:7d:11:22:35"}
    b = pts["00:3a:7d:11:22:34"]
    assert (b["band"], b["channel"], b["width"], b["snr_db"]) == ("5", 44, 80, 41)
    six = pts["00:3a:7d:11:22:35"]
    assert six["band"] == "6" and six["channel"] == 37 and six["width"] == 160
    assert six["ssid"] is None and six["hidden"] is True                   # empty SSID: a hidden network
    assert d["import"]["skipped"] == 1 and d["import"]["diagnostics_state"] == "Completed"
    assert d["import"]["notes"] == ["Result.4: skipped, no SignalStrength"]


def test_tr181_flat_json_and_incomplete_state():
    d = _import("neighbors_flat.json")
    assert sv.validate(d) == []
    pts = _by_bssid(d)
    assert pts["ac:84:c6:12:34:57"]["band"] == "5" and pts["ac:84:c6:12:34:57"]["width"] == 80
    assert d["import"]["skipped"] == 1
    assert any("DiagnosticsState is 'Requested'" in n for n in d["import"]["notes"])


@pytest.mark.parametrize("name", ["neighbors_flat.txt", "neighbors_tree.json", "neighbors_flat.json",
                                  "quirky_rows.txt", "genieacs.json", "param_list.json"])
def test_tr181_round_trip_unchanged(name, tmp_path):
    d = _import(name)
    want = copy.deepcopy(d)
    f = tmp_path / "s.json"
    sv.dump(d, f)
    assert sv.load(f) == want
    assert all(sv.point_device(want, p) == CPE for p in want["points"])


@pytest.mark.parametrize("text", [
    "Device.WiFi.NeighboringWiFiDiagnostic.DiagnosticsState=Complete\n"
    "Device.WiFi.NeighboringWiFiDiagnostic.ResultNumberOfEntries=0\n",
    "Device.WiFi.NeighboringWiFiDiagnostic.ResultNumberOfEntries=0\n",
    '{"Device.WiFi.NeighboringWiFiDiagnostic.DiagnosticsState": "Complete"}',
    '{"Device": {"WiFi": {"NeighboringWiFiDiagnostic": {"DiagnosticsState": {"_value": "Complete"},'
    ' "ResultNumberOfEntries": {"_value": 0}, "Result": {"_object": true}}}}}',
    '[{"name": "Device.WiFi.NeighboringWiFiDiagnostic.ResultNumberOfEntries", "value": 0}]',
])
def test_tr181_empty_scan_is_valid(text):
    d = sv.from_tr181(text, **SPOT, site_ref="s", device=CPE)
    assert d["points"] == [] and sv.validate(d) == []
    assert d["import"]["skipped"] == 0


def test_tr181_bad_json_refused():
    with pytest.raises(sv.SurveyError):
        sv.from_tr181("{broken", **SPOT, site_ref="s", device=CPE)


def test_band_helpers():
    assert [sv.normalize_band(v) for v in ("2.4GHz", "5 GHz", 6, "6GHz", "60GHz")] == ["2.4", "5", "6", "6", None]
    assert [sv.band_from_channel(c) for c in (1, 14, 36, 165, 181, 20, 0)] == ["2.4", "2.4", "5", "5", "6",
                                                                               None, None]
    assert [sv.major_version(v) for v in (1, "1.3", "2", "x", True)] == [1, 1, 2, None, None]


@pytest.mark.parametrize("text", [
    "", "{}", "[]", "hello world\n", "Device.WiFi.Radio.1.Channel=6\n",
    '{"Device": {"WiFi": {"AccessPoint": {"1": {"SSID": "x"}}}}}',
    '[{"name": "Device.DeviceInfo.ModelName", "value": "X"}]',
    "Device.WiFi.NeighboringWiFiDiagnostic.Enable=1\n",
])
def test_tr181_unknown_shape_is_an_error_not_an_empty_scan(text):
    with pytest.raises(sv.SurveyError, match="no TR-181 NeighboringWiFiDiagnostic data found"):
        sv.from_tr181(text, **SPOT, site_ref="s", device=CPE)


def test_tr181_quirky_rows_skipped_with_notes(tmp_path):
    d = _import("quirky_rows.txt")
    assert sv.validate(d) == []
    sv.dump(d, tmp_path / "s.json")                              # one bad row never makes it unsaveable
    pts = _by_bssid(d)
    assert set(pts) == {"ac:84:c6:00:00:01", "ac:84:c6:00:00:02", "ac:84:c6:00:00:08"}
    assert pts["ac:84:c6:00:00:01"]["ssid"] is None                        # a neighbour's SSID is dropped
    assert pts["ac:84:c6:00:00:01"]["band"] == "2.4"                       # via Result.1.Radio
    six = pts["ac:84:c6:00:00:02"]
    assert (six["band"], six["channel"], six["width"]) == ("6", 37, 160)   # 6 GHz via Radio ref
    assert pts["ac:84:c6:00:00:08"]["band"] == "5"
    imp = d["import"]
    assert (imp["results"], imp["imported"], imp["skipped"]) == (8, 3, 5)
    notes = "\n".join(imp["notes"])
    assert "Result.3: skipped, rssi_dbm" in notes                          # +45: skipped, not "fixed"
    assert "Result.4: skipped, SignalStrength 'NaN' is not a number" in notes
    assert "Result.5: skipped, bssid" in notes
    assert "Result.6: skipped, rssi_dbm" in notes
    assert "Result.7: skipped, Channel '0'" in notes
    assert "Result.8: band 5 guessed from channel 149" in notes
    assert "Result.2: band" not in notes and "Result.1: band" not in notes  # band came from the radio
    assert all(p["rssi_dbm"] < 0 for p in d["points"])


def test_tr181_json_nan_and_positive_rows_skipped():
    base = "Device.WiFi.NeighboringWiFiDiagnostic.Result.{}.{}"
    rows = {base.format(1, "BSSID"): "aa:bb:cc:dd:ee:01", base.format(1, "Channel"): 6,
            base.format(1, "SignalStrength"): float("nan"),
            base.format(2, "BSSID"): "aa:bb:cc:dd:ee:02", base.format(2, "Channel"): 6,
            base.format(2, "SignalStrength"): float("inf"),
            base.format(3, "BSSID"): "aa:bb:cc:dd:ee:03", base.format(3, "Channel"): 6,
            base.format(3, "SignalStrength"): 30, base.format(3, "OperatingFrequencyBand"): "2.4GHz",
            base.format(4, "BSSID"): "aa:bb:cc:dd:ee:04", base.format(4, "Channel"): 6,
            base.format(4, "SignalStrength"): -40, base.format(4, "Noise"): float("nan"),
            base.format(4, "OperatingFrequencyBand"): "2.4GHz"}
    d = sv.from_tr181(json.dumps(rows), **SPOT, site_ref="s", device=CPE)    # json writes NaN / Infinity
    assert [p["bssid"] for p in d["points"]] == ["aa:bb:cc:dd:ee:04"]
    assert "snr_db" not in d["points"][0]                                  # NaN noise: no SNR
    assert d["import"]["skipped"] == 3 and sv.validate(d) == []


def test_tr181_genieacs_tree():
    d = _import("genieacs.json")
    assert sv.validate(d) == []
    pts = _by_bssid(d)
    assert set(pts) == {"ac:84:c6:12:34:56", "ac:84:c6:12:34:57"}
    assert pts["ac:84:c6:12:34:56"]["snr_db"] == 41 and pts["ac:84:c6:12:34:56"]["band"] == "2.4"
    assert pts["ac:84:c6:12:34:57"]["band"] == "5" and pts["ac:84:c6:12:34:57"]["width"] == 80
    assert d["import"]["diagnostics_state"] == "Complete"
    assert d["import"]["notes"] == ["Result.3: skipped, no BSSID"]


def test_tr181_parameter_list():
    d = _import("param_list.json")
    assert sv.validate(d) == []
    assert [(p["band"], p["channel"]) for p in d["points"]] == [("2.4", 1), ("5", 52)]
    assert d["points"][1]["width"] == 80
    assert d["import"]["notes"] == ["Result.3: skipped, no SignalStrength"]
    tr069 = '[{"Name": "Device.WiFi.NeighboringWiFiDiagnostic.ResultNumberOfEntries", "Value": {"_value": 0}}]'
    assert sv.from_tr181(tr069, **SPOT, site_ref="s", device=CPE)["points"] == []


def test_tr181_vendor_object():
    text = ("Device.WiFi.X_ACME_NeighboringWiFiDiagnostic.DiagnosticsState=Complete\n"
            "Device.WiFi.X_ACME_NeighboringWiFiDiagnostic.Result.1.BSSID=00:11:22:33:44:55\n"
            "Device.WiFi.X_ACME_NeighboringWiFiDiagnostic.Result.1.Channel=36\n"
            "Device.WiFi.X_ACME_NeighboringWiFiDiagnostic.Result.1.SignalStrength=-50\n"
            "Device.WiFi.X_ACME_NeighboringWiFiDiagnostic.Result.1.OperatingFrequencyBand=5GHz\n")
    d = sv.from_tr181(text, **SPOT, site_ref="s", device=CPE)
    assert len(d["points"]) == 1 and sv.validate(d) == []


@pytest.mark.parametrize("line,ssid", [
    ("SSID=Cafe;", "Cafe;"), ("SSID=a,b,", "a,b,"), ('SSID="Quoted;"', "Quoted;"), ("SSID = 'x y'", "x y"),
    ('"SSID" "two words;"', "two words;"),
])
def test_unquote_keeps_unquoted_punctuation(line, ssid):
    d = sv.from_tr181(_tr181_row(line), **SPOT, site_ref="s", device=CPE, own_ssids=[ssid])
    assert d["points"][0]["ssid"] == ssid and d["points"][0]["hidden"] is False
    assert sv.validate(d) == []


# ------------------------------------------------------------------------------- privacy, frame, level, time

def test_neighbour_ssid_dropped_bssid_kept():
    d = sv.new_survey("s", device=DEVICE, own_ssids=["Home"])
    own = sv.add_point(d, **SPOT, bssid="aa:bb:cc:dd:ee:01", ssid="Home", band="5", channel=36, rssi_dbm=-50,
                       connected=True, source="phone")
    other = sv.add_point(d, **SPOT, bssid="aa:bb:cc:dd:ee:02", ssid="Neighbour 5G", band="5", channel=36,
                         rssi_dbm=-70, connected=False, source="phone")
    hidden = sv.add_point(d, **SPOT, bssid="aa:bb:cc:dd:ee:03", ssid="", band="5", channel=40, rssi_dbm=-80,
                          connected=False, source="phone")
    unknown = sv.add_point(d, **SPOT, bssid="aa:bb:cc:dd:ee:04", ssid=None, band="5", channel=44, rssi_dbm=-80,
                           connected=False, source="phone")
    assert (own["ssid"], own["hidden"]) == ("Home", False)
    assert (other["ssid"], other["hidden"], other["bssid"]) == (None, False, "aa:bb:cc:dd:ee:02")
    assert (hidden["ssid"], hidden["hidden"]) == (None, True)
    assert unknown["ssid"] is None and "hidden" not in unknown
    assert sv.validate(d) == [] and "Neighbour" not in sv.dumps(d)


def test_neighbour_ssid_in_a_file_is_refused_on_save(tmp_path):
    d = good_doc()
    d["points"][1]["ssid"] = "Neighbour"
    with pytest.raises(sv.SurveyError):
        sv.dump(d, tmp_path / "s.json")
    assert not (tmp_path / "s.json").exists()


def test_tr181_keeps_own_ssid_only():
    text = _tr181_row("SSID=Home") + _tr181_row("SSID=Cafe", "00:11:22:33:44:66").replace("Result.1.", "Result.2.")
    d = sv.from_tr181(text, **SPOT, site_ref="s", device=CPE, own_ssids=["Home"])
    assert {p["bssid"]: p["ssid"] for p in d["points"]} == {"00:11:22:33:44:55": "Home", "00:11:22:33:44:66": None}
    assert d["own_ssids"] == ["Home"] and sv.validate(d) == []


def test_level_per_point_and_spot():
    d = sv.new_survey("bldg", level=2, device=DEVICE)
    p = sv.add_point(d, **SPOT, bssid="aa:bb:cc:dd:ee:01", ssid=None, band="5", channel=36, rssi_dbm=-50,
                     connected=False, source="phone")
    q = sv.add_point(d, **SPOT, level=3, bssid="aa:bb:cc:dd:ee:02", ssid=None, band="5", channel=36,
                     rssi_dbm=-50, connected=False, source="phone")
    s = sv.mark_spot(d, "S1", 1.0, 1.0, 1.1, 0.2)
    assert (p["level"], q["level"], s["level"]) == (2, 3, 2)
    assert sv.point_level({"x": 1}) == 0                                   # a point without one: level 0
    assert sv.new_survey("room", device=DEVICE)["level"] is None
    room = sv.new_survey("room", device=DEVICE)
    assert sv.mark_spot(room, "S", 0, 0, 1, 0.1)["level"] == 0             # single room: level 0
    d["spots"][0]["level"] = True
    assert any("spots[0].level" in pr for pr in sv.validate(d))


def test_tr181_point_level():
    d = sv.from_tr181(_tr181_row("SSID=x"), **SPOT, site_ref="s", device=CPE, point_level=3)
    assert d["points"][0]["level"] == 3
    with pytest.raises(sv.SurveyError):
        sv.from_tr181(_tr181_row("SSID=x"), **SPOT, site_ref="s", device=CPE, point_level="3")


@pytest.mark.parametrize("t,ok", [
    ("2026-12-19T10:00:00.123Z", True), ("2026-12-19T10:00:00Z", True),
    ("2026-12-19T10:00:00+00:00", False), ("2026-12-19T10:00:00", False), ("2026-12-19T12:00:00+02:00", False),
])
def test_times_utc_z_only(t, ok):
    assert sv.is_utc_time(t) is ok


def test_own_ssids_must_be_names():
    d = good_doc()
    d["own_ssids"] = ["Home", ""]
    assert any(pr.startswith("own_ssids") for pr in sv.validate(d))


@pytest.mark.parametrize("kw", [dict(x=float("nan")), dict(pos_sd_m=-1), dict(t="yesterday"),
                                dict(device={"os": "x"})])
def test_tr181_bad_position_time_device_refused(kw):
    args = dict(SPOT, site_ref="s", device=CPE)
    args.update(kw)
    with pytest.raises(sv.SurveyError, match="refused"):
        sv.from_tr181((FIX / "neighbors_flat.txt").read_text(), **args)


# ------------------------------------------------------------------------------------------------- NaN / Infinity

@pytest.mark.parametrize("key", ["rssi_dbm", "snr_db", "x", "pos_sd_m"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_nan_and_infinity_rejected_by_validate(key, value):
    d = good_doc()
    d["points"][0][key] = value
    assert any(f"points[0].{key}" in pr for pr in sv.validate(d))


def test_nan_rejected_on_dump_and_load(tmp_path):
    d = good_doc()
    d["planner_hint"] = float("nan")                            # unknown key: validate can't see it
    with pytest.raises(sv.SurveyError, match="NaN"):
        sv.dump(d, tmp_path / "s.json")
    assert not list(tmp_path.iterdir())
    text = sv.dumps(good_doc()).replace('"rssi_dbm": -48', '"rssi_dbm": NaN')
    with pytest.raises(sv.SurveyError, match="NaN"):
        sv.load(text)


@pytest.mark.parametrize("v", [float("inf"), float("nan"), float("-inf")])
def test_infinite_version_is_survey_error(v):
    d = good_doc()
    d["version"] = v
    assert sv.major_version(v) is None
    assert any("version" in pr for pr in sv.validate(d))
    with pytest.raises(sv.SurveyError):
        sv.dump(d, "/nonexistent/never-written.json", check=False)
    with pytest.raises(sv.SurveyError):
        sv.load('{"format": "labdesk-survey", "version": Infinity}')


# ------------------------------------------------------------------------------------------------- times

@pytest.mark.parametrize("t", ["2026-12-19T12:00:00Z", "2026-12-19T12:00:00.250Z"])
def test_utc_times_accepted(t):
    d = good_doc()
    d["captured_at"] = d["points"][0]["t"] = t
    assert sv.validate(d) == []


@pytest.mark.parametrize("t", ["2026-12-19 12:00:00", "2026-12-19T12:00:00+01:00", "2026-12-19T12:00:00+00:00",
                               "2026-12-19", "2026-13-40T25:00:00Z", 1734600000, "", None])
def test_non_utc_times_rejected(t):
    for where, set_t in (("captured_at", lambda d: d.update(captured_at=t)),
                         ("points[0].t", lambda d: d["points"][0].update(t=t)),
                         ("ap_side[0].t", lambda d: d["ap_side"][0].update(t=t)),
                         ("spots[0].t", lambda d: d["spots"][0].update(t=t))):
        d = good_doc()
        set_t(d)
        assert any(pr.startswith(where) and "UTC" in pr for pr in sv.validate(d)), (where, sv.validate(d))


def test_default_times_are_utc_now():
    from datetime import datetime, timedelta, timezone
    d = sv.new_survey("s", device={"model": "X"})
    assert sv.is_utc_time(d["captured_at"])
    got = datetime.strptime(d["captured_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert abs(datetime.now(timezone.utc) - got) < timedelta(seconds=5)
    assert sv.is_utc_time(sv.mark_spot(d, "S", 0, 0, 0, 0)["t"])
    local = datetime(2026, 12, 19, 13, 0, tzinfo=timezone(timedelta(hours=1)))
    assert sv.new_survey("s", captured_at=local)["captured_at"] == "2026-12-19T12:00:00Z"
    with pytest.raises(sv.SurveyError):
        sv.new_survey("s", captured_at=datetime(2026, 12, 19))           # naive: refused


# ------------------------------------------------------------------------------------------------- durability

def test_dump_fsyncs_the_folder(tmp_path, monkeypatch):
    synced = []
    real = os.fsync

    def spy(fd):
        synced.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        return real(fd)
    monkeypatch.setattr(sv.os, "fsync", spy)
    sv.dump(good_doc(), tmp_path / "s.json")
    assert synced == [False, True] or (sys.platform == "win32" and synced[:1] == [False])

    real_open = os.open

    def no_dir_open(path, flags, *a, **k):
        if os.path.isdir(path):
            raise OSError("cannot open a folder here")
        return real_open(path, flags, *a, **k)
    monkeypatch.setattr(sv.os, "open", no_dir_open)              # platforms without it: still written
    sv.dump(good_doc(), tmp_path / "t.json")
    assert sv.load(tmp_path / "t.json")["site_ref"] == "site-42"


def test_probe_scanner_file_round_trips(tmp_path):
    """A fixed neighbour scanner (Raspberry Pi) writes source "probe", extra per-point keys and a top-level
    ``scans`` list (failed and empty scans too); all of it survives load -> dump -> load unchanged."""
    d = sv.new_survey("bldg", level=1, device={"model": "Raspberry Pi 5", "os": "Debian 13", "app": "pi_survey"},
                      captured_at="2026-12-19T15:00:00Z", own_ssids=["Home"])
    sv.add_point(d, **SPOT, bssid="aa:bb:cc:dd:ee:01", ssid="Neighbour", band="5", channel=36, rssi_dbm=-71,
                 connected=False, source="probe", t="2026-12-19T15:00:01.250Z", spot_id="P1", scan_id="s-0001",
                 scanner={"iface": "wlan0", "driver": "brcmfmac"}, rssi_confidence=0.6, freq_mhz=5180,
                 center_channel=42, bss_load={"station_count": 3, "channel_utilization": 41})
    d["scans"] = [{"scan_id": "s-0001", "t": "2026-12-19T15:00:01Z", "ok": True, "results": 1},
                  {"scan_id": "s-0002", "t": "2026-12-19T15:00:31Z", "ok": False, "error": "busy", "results": 0},
                  {"scan_id": "s-0003", "t": "2026-12-19T15:01:01Z", "ok": True, "results": 0}]
    assert sv.validate(d) == []
    p = d["points"][0]
    assert p["source"] == "probe" and p["ssid"] is None and p["hidden"] is False
    path = tmp_path / "pi.json"
    sv.dump(d, path)
    back = sv.load(path)
    assert back == d and sv.validate(back) == []
    sv.dump(back, tmp_path / "again.json")
    assert (tmp_path / "again.json").read_text() == path.read_text()
