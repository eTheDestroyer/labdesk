"""MS-3 phase 2 (offline part): check simulated roaming against the planner's predicted roams.

A client walks a path through the plan; at every sample the planner gives the SNR from each access point.  The
hwsim run (root, ``host/hwsim``) plays that walk through ``wmediumd`` (one SNR table per sample) while a real
``wpa_supplicant`` decides when to roam; this module does everything around it that needs no root:

* reads the walk (``load_walk``) - format ``labdesk-snr-walk`` v1, a PROPOSAL until the planner's MG-9 fixes
  it::

      {"format": "labdesk-snr-walk", "version": 1, "token": ..., "site": ..., "level": 0, "band": "5",
       "step_s": 1.0,
       "aps": [{"name": "AP-Living", "channel": 36, "width": 80, "tx_dbm": 20}, ...],
       "samples": [{"i": 0, "x": 1.0, "y": 2.0, "z": 1.1, "snr_db": {"AP-Living": 38.5, "AP-Office": 12.0}}, ...],
       "planner_roams": [{"i": 17, "from": "AP-Living", "to": "AP-Office"}]}

  ``snr_db`` may leave an AP out (or give null): not heard at that spot.  Unknown keys are kept, an unknown
  MAJOR version is refused;
* writes the ``wmediumd`` configuration for one sample (``wmediumd_config``; radio n of mac80211_hwsim has
  the MAC ``02:00:00:00:nn:00``);
* reads the roams that really happened from ``wpa_supplicant -t`` output (``roams_from_log``);
* compares (``compare``): a planner roam is assessed only where the SNR gap between the new and the old AP is
  at least ``MIN_GAP_DB`` (6 dB) at that sample; it passes when the client roamed to the same AP within
  ``TOLERANCE`` (2) samples.  Roams the planner did not predict are listed (ping-pong shows up there).

Behaviour checks only: the result is a separate lab verdict and never feeds the planner's green.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

FORMAT = "labdesk-snr-walk"
MAJOR = 1
MIN_GAP_DB = 6.0
TOLERANCE = 2
NOTE = "Lab behaviour check (simulated radios); never feeds the plan's green."
_RANGE = (-20.0, 90.0)                 # plausible SNR in dB; outside is a broken export, not a weak signal


class WalkError(ValueError):
    """A walk file LabDesk cannot use."""


@dataclass
class Walk:
    token: str
    site: str
    level: int
    band: str
    step_s: float
    aps: list[str]
    snr: list[dict[str, float]]                    # per sample: AP name -> SNR (heard APs only)
    planner_roams: list[tuple[int, str, str]]      # (sample, from, to)
    raw: dict = field(default_factory=dict, repr=False)


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def load_walk(src) -> Walk:
    """A walk from a dict, JSON text or a path; raises WalkError naming the first problem."""
    if isinstance(src, dict):
        doc = src
    else:
        text = Path(src).read_text() if isinstance(src, Path) or (isinstance(src, str) and
                                                                  not src.lstrip().startswith("{")) else src
        try:
            doc = json.loads(text)
        except json.JSONDecodeError as e:
            raise WalkError(f"not JSON: {e}") from None
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise WalkError(f"not a {FORMAT} file")
    v = doc.get("version")
    try:
        major = int(str(v).split(".")[0])
    except ValueError:
        raise WalkError(f"bad version {v!r}") from None
    if major != MAJOR:
        raise WalkError(f"walk version {v} is not supported (this LabDesk reads version {MAJOR})")
    aps = doc.get("aps")
    if not isinstance(aps, list) or not aps:
        raise WalkError("aps: a non-empty list is needed")
    names = [a.get("name") if isinstance(a, dict) else None for a in aps]
    if not all(isinstance(n, str) and n for n in names) or len(set(names)) != len(names):
        raise WalkError("aps: every AP needs a unique non-empty name")
    step = doc.get("step_s", 1.0)
    if not _num(step) or step <= 0:
        raise WalkError("step_s must be a number > 0")
    samples = doc.get("samples")
    if not isinstance(samples, list) or len(samples) < 2:
        raise WalkError("samples: at least two are needed")
    snr: list[dict[str, float]] = []
    for k, s in enumerate(samples):
        if not isinstance(s, dict) or s.get("i") != k:
            raise WalkError(f"samples[{k}]: must be an object with i = {k} (consecutive from 0)")
        table = s.get("snr_db")
        if not isinstance(table, dict):
            raise WalkError(f"samples[{k}].snr_db: must be an object")
        row = {}
        for ap, val in table.items():
            if ap not in names:
                raise WalkError(f"samples[{k}].snr_db: unknown AP {ap!r}")
            if val is None:
                continue
            if not _num(val) or not _RANGE[0] <= val <= _RANGE[1]:
                raise WalkError(f"samples[{k}].snr_db[{ap!r}]: must be a number in {_RANGE[0]:g}..{_RANGE[1]:g}")
            row[ap] = float(val)
        snr.append(row)
    roams = []
    for k, r in enumerate(doc.get("planner_roams") or []):
        if not isinstance(r, dict) or not isinstance(r.get("i"), int) or not 0 <= r["i"] < len(snr) \
                or r.get("from") not in names or r.get("to") not in names or r["from"] == r["to"]:
            raise WalkError(f"planner_roams[{k}]: needs i (a sample), from and to (two different APs)")
        roams.append((r["i"], r["from"], r["to"]))
    lv = doc.get("level", 0)
    return Walk(str(doc.get("token") or ""), str(doc.get("site") or ""), lv if isinstance(lv, int) else 0,
                str(doc.get("band") or ""), float(step), names, snr, sorted(roams), doc)


# ------------------------------------------------------------------------------------------------ wmediumd

def hwsim_mac(n: int) -> str:
    """The MAC address mac80211_hwsim gives radio ``n`` (0-based)."""
    return f"02:00:00:00:{n:02x}:00"


def wmediumd_config(walk: Walk, i: int, sta_radio: int, ap_radio: dict[str, int], floor_snr: int = -10) -> str:
    """The ``wmediumd`` configuration (snr model) for sample ``i``: the client radio hears each AP radio at the
    planner's SNR; an AP not heard there - and every AP-to-AP pair - gets ``floor_snr`` (nothing decodes)."""
    ids = sorted({sta_radio, *ap_radio.values()})
    if len(ids) != 1 + len(ap_radio):
        raise ValueError("every radio must be different")
    pos = {r: k for k, r in enumerate(ids)}
    links = []
    for ap in walk.aps:
        if ap not in ap_radio:
            continue
        val = walk.snr[i].get(ap)
        links.append((pos[sta_radio], pos[ap_radio[ap]], int(round(val)) if val is not None else floor_snr))
    lines = ["ifaces :", "{", "    ids = [" + ", ".join(f'"{hwsim_mac(r)}"' for r in ids) + "];", "};",
             "model :", "{", '    type = "snr";', f"    default_snr = {floor_snr};",
             "    links = (" + ", ".join(f"({a}, {b}, {s})" for a, b, s in links) + ");", "};"]
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------------------------------ the run

_CONNECTED = re.compile(r"^(?P<t>\d+\.\d+):\s+\S+:\s+CTRL-EVENT-CONNECTED - Connection to "
                        r"(?P<bssid>[0-9a-fA-F:]{17}) completed")


def roams_from_log(lines, start_t: float, step_s: float, ap_of_bssid: dict[str, str]) -> list[tuple[int, str]]:
    """``(sample, AP)`` of every association in ``wpa_supplicant -t`` output, the first one included.  The sample
    is the one the walk was at (``int((t - start_t) / step_s)``); BSSIDs not in ``ap_of_bssid`` are ignored."""
    by = {b.lower(): a for b, a in ap_of_bssid.items()}
    out = []
    for line in lines:
        m = _CONNECTED.match(line.strip())
        if not m:
            continue
        ap = by.get(m["bssid"].lower())
        t = float(m["t"])
        if ap is None or t < start_t:
            continue
        out.append((int((t - start_t) // step_s), ap))
    return out


@dataclass
class RoamCheck:
    i: int
    old: str
    new: str
    gap_db: float | None
    verdict: str                       # "pass" | "fail" | "not assessed"
    seen_at: int | None = None
    why: str = ""


def gap_at(walk: Walk, i: int, old: str, new: str) -> float | None:
    a, b = walk.snr[i].get(old), walk.snr[i].get(new)
    if b is None:
        return None
    return b - (a if a is not None else _RANGE[0])


def compare(walk: Walk, observed: list[tuple[int, str]], tolerance: int = TOLERANCE,
            min_gap_db: float = MIN_GAP_DB) -> tuple[list[RoamCheck], list[tuple[int, str, str]]]:
    """Each planner roam with its verdict, and the observed roams the planner did not predict.  ``observed`` is
    ``roams_from_log`` output (the first association is where the client started, not a roam)."""
    moves = [(i, a, b) for (_, a), (i, b) in zip(observed, observed[1:]) if a != b]
    used: set[int] = set()
    checks = []
    for i, old, new in walk.planner_roams:
        gap = gap_at(walk, i, old, new)
        if gap is None or gap < min_gap_db:
            checks.append(RoamCheck(i, old, new, gap, "not assessed",
                                    why=f"SNR gap {'unknown' if gap is None else f'{gap:.1f} dB'} < {min_gap_db:g} dB"))
            continue
        hit = next((k for k, (j, a, b) in enumerate(moves)
                    if k not in used and b == new and abs(j - i) <= tolerance), None)
        if hit is None:
            near = [j for j, _a, b in moves if b == new]
            checks.append(RoamCheck(i, old, new, gap, "fail",
                                    why=(f"roamed to {new} at sample {min(near, key=lambda j: abs(j - i))}"
                                         if near else f"never roamed to {new}")))
        else:
            used.add(hit)
            checks.append(RoamCheck(i, old, new, gap, "pass", seen_at=moves[hit][0]))
    extra = [m for k, m in enumerate(moves) if k not in used]
    return checks, extra


def summary(checks: list[RoamCheck], extra) -> str:
    n = {v: sum(c.verdict == v for c in checks) for v in ("pass", "fail", "not assessed")}
    line = f"{n['pass']} passed, {n['fail']} failed, {n['not assessed']} not assessed"
    if extra:
        line += f"; {len(extra)} roam(s) the plan did not predict"
    return f"{line}. {NOTE}"
