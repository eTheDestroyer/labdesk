"""MS-3 phase 2, offline part: walk reader, wmediumd config, roam log reader and the roam comparison."""
import copy
import json

import pytest

from labdesk_app import roam_sim as rs


def walk_doc(n=30, roam_at=15):
    """AP-A fades from 40 to 11 dB, AP-B rises from 8 to 37 dB; the planner predicts one roam."""
    samples = [{"i": k, "x": 1.0 + k * 0.3, "y": 2.0, "z": 1.1,
                "snr_db": {"AP-A": 40.0 - k, "AP-B": 8.0 + k}} for k in range(n)]
    return {"format": "labdesk-snr-walk", "version": 1, "token": "plan-1", "site": "Demo", "level": 0,
            "band": "5", "step_s": 1.0,
            "aps": [{"name": "AP-A", "channel": 36, "width": 80}, {"name": "AP-B", "channel": 149, "width": 80}],
            "samples": samples, "planner_roams": [{"i": roam_at, "from": "AP-A", "to": "AP-B"}],
            "future_key": {"kept": True}}


def log(*events, t0=1000.0):
    return [f"{t0 + t:.6f}: wlan1: CTRL-EVENT-CONNECTED - Connection to {b} completed [id=0 id_str=]"
            for t, b in events]


A, B = rs.hwsim_mac(0), rs.hwsim_mac(1)
BSS = {A: "AP-A", B: "AP-B"}


def test_load_walk_reads_and_keeps_unknown_keys(tmp_path):
    w = rs.load_walk(walk_doc())
    assert w.aps == ["AP-A", "AP-B"] and len(w.snr) == 30 and w.planner_roams == [(15, "AP-A", "AP-B")]
    assert w.raw["future_key"] == {"kept": True}
    p = tmp_path / "walk.json"
    p.write_text(json.dumps(walk_doc()))
    assert rs.load_walk(p).token == "plan-1"
    assert rs.load_walk(str(p)).site == "Demo"
    assert rs.load_walk(json.dumps(walk_doc())).band == "5"


def test_missing_or_null_snr_means_not_heard():
    d = walk_doc()
    d["samples"][3]["snr_db"]["AP-B"] = None
    del d["samples"][4]["snr_db"]["AP-A"]
    w = rs.load_walk(d)
    assert "AP-B" not in w.snr[3] and "AP-A" not in w.snr[4]


@pytest.mark.parametrize("mutate,needle", [
    (lambda d: d.update(version=2), "not supported"),
    (lambda d: d.update(format="x"), "not a labdesk-snr-walk"),
    (lambda d: d["aps"].append({"name": "AP-A"}), "unique"),
    (lambda d: d["samples"][2].update(i=7), "consecutive"),
    (lambda d: d["samples"][2]["snr_db"].update({"AP-Z": 3}), "unknown AP"),
    (lambda d: d["samples"][2]["snr_db"].update({"AP-A": float("nan")}), "number"),
    (lambda d: d["samples"][2]["snr_db"].update({"AP-A": 400}), "number"),
    (lambda d: d.update(step_s=0), "step_s"),
    (lambda d: d["planner_roams"].append({"i": 99, "from": "AP-A", "to": "AP-B"}), "planner_roams"),
    (lambda d: d["planner_roams"].append({"i": 3, "from": "AP-A", "to": "AP-A"}), "planner_roams"),
])
def test_bad_walks_refused(mutate, needle):
    d = walk_doc()
    mutate(d)
    with pytest.raises(rs.WalkError, match=needle):
        rs.load_walk(d)


def test_minor_version_read():
    d = walk_doc()
    d["version"] = "1.4"
    assert rs.load_walk(d).aps


def test_wmediumd_config_for_one_sample():
    w = rs.load_walk(walk_doc())
    text = rs.wmediumd_config(w, 0, sta_radio=2, ap_radio={"AP-A": 0, "AP-B": 1})
    assert 'ids = ["02:00:00:00:00:00", "02:00:00:00:01:00", "02:00:00:00:02:00"];' in text
    assert 'type = "snr";' in text and "default_snr = -10;" in text
    assert "links = ((2, 0, 40), (2, 1, 8));" in text
    d = walk_doc()
    d["samples"][0]["snr_db"]["AP-B"] = None
    assert "(2, 1, -10)" in rs.wmediumd_config(rs.load_walk(d), 0, 2, {"AP-A": 0, "AP-B": 1})
    with pytest.raises(ValueError):
        rs.wmediumd_config(w, 0, 0, {"AP-A": 0, "AP-B": 1})


def test_roams_from_log_maps_time_to_sample():
    lines = log((0.4, A), (16.2, B)) + ["1016.5: wlan1: CTRL-EVENT-DISCONNECTED bssid=x", "garbage",
                                        "1020.0: wlan1: CTRL-EVENT-CONNECTED - Connection to "
                                        "02:00:00:00:09:00 completed [id=0]"]
    assert rs.roams_from_log(lines, 1000.0, 1.0, BSS) == [(0, "AP-A"), (16, "AP-B")]
    assert rs.roams_from_log(log((0.4, A.upper())), 1000.0, 1.0, BSS) == [(0, "AP-A")]
    assert rs.roams_from_log(log((-5, A)), 1000.0, 1.0, BSS) == []           # before the walk started


@pytest.mark.parametrize("seen,verdict", [(25, "pass"), (27, "pass"), (23, "pass"), (28, "fail"), (22, "fail")])
def test_roam_within_two_samples(seen, verdict):
    w = rs.load_walk(walk_doc(roam_at=25))                     # AP-B 33 dB, AP-A 15 dB: gap 18 dB
    obs = rs.roams_from_log(log((0.1, A), (seen + 0.5, B)), 1000.0, 1.0, BSS)
    checks, extra = rs.compare(w, obs)
    assert [c.verdict for c in checks] == [verdict]
    assert checks[0].gap_db == pytest.approx(18.0)
    assert (extra == []) is (verdict == "pass")
    if verdict == "fail":
        assert checks[0].why == f"roamed to AP-B at sample {seen}"


def test_small_gap_not_assessed():
    # at sample 15 AP-B is 23 dB, AP-A 25 dB: the gap is -2 dB, below 6 dB - not assessed, never a fail
    w = rs.load_walk(walk_doc())
    checks, _ = rs.compare(w, [(0, "AP-A")])
    assert checks[0].verdict == "not assessed" and "< 6 dB" in checks[0].why


def test_clear_gap_assessed_and_never_roamed():
    d = walk_doc(roam_at=25)                                    # AP-B 33 dB, AP-A 15 dB: gap 18 dB
    w = rs.load_walk(d)
    checks, _ = rs.compare(w, [(0, "AP-A")])
    assert checks[0].verdict == "fail" and checks[0].why == "never roamed to AP-B"
    obs = [(0, "AP-A"), (24, "AP-B")]
    checks, extra = rs.compare(w, obs)
    assert checks[0].verdict == "pass" and checks[0].seen_at == 24 and extra == []


def test_ping_pong_listed_as_unpredicted():
    w = rs.load_walk(walk_doc(roam_at=25))
    obs = [(0, "AP-A"), (10, "AP-B"), (11, "AP-A"), (25, "AP-B")]
    checks, extra = rs.compare(w, obs)
    assert checks[0].verdict == "pass"
    assert extra == [(10, "AP-A", "AP-B"), (11, "AP-B", "AP-A")]
    s = rs.summary(checks, extra)
    assert s.startswith("1 passed, 0 failed, 0 not assessed; 2 roam(s) the plan did not predict")
    assert "never feeds the plan's green" in s


def test_old_ap_not_heard_counts_as_floor():
    d = walk_doc(roam_at=20)
    del d["samples"][20]["snr_db"]["AP-A"]
    w = rs.load_walk(d)
    assert rs.gap_at(w, 20, "AP-A", "AP-B") == pytest.approx(28 - (-20))


def test_walk_doc_not_mutated():
    d = walk_doc()
    before = copy.deepcopy(d)
    rs.load_walk(d)
    assert d == before
