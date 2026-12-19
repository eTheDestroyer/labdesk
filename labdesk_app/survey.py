"""Wi-Fi survey files (``labdesk-survey`` v1): what LabDesk measured on site, for the planner team's residuals.

One file holds one capture at one site and level::

    {"format": "labdesk-survey", "version": 1, "site_ref": ..., "level": ..., "unit": ..., "captured_at": ...,
     "device": {"model": ..., "os": ..., "app": ...}, "states": {<opening overrides>},
     "own_ssids": [<the customer's own network names>],
     "points":  [{x, y, z, level, pos_sd_m, t, bssid, ssid, hidden?, band, channel, width?, rssi_dbm, snr_db?,
                  connected, source: "phone" | "ap" | "controller" | "tr181" | "probe"}],
     "ap_side": [{ap_name | bssid, client_id, rssi_at_ap_dbm, spot_id?, t}]}

This module:

* builds a file (``new_survey``, ``add_point``, ``add_ap_side``, ``mark_spot`` for technician-marked spots, kept
  in the extra key ``spots``);
* checks one (``validate`` - a list of problems, empty when the file is good);
* reads and writes one (``load``, ``dump``): a file of an unknown MAJOR version is refused (``"1.3"`` is read,
  ``2`` is not), and keys this version does not know - at any level - are kept and written back unchanged;
* imports a CPE's TR-181 neighbour scan (``from_tr181``), flat ``path=value`` text or JSON.

**Where a point is.**  ``x``, ``y`` are metres in the floor's own frame - the Site's coordinates: origin at the
floor box corner (0, 0), ``x`` along the width, ``y`` along the depth, as ``Site.walls``/``Site.aps`` use.
``z`` is metres above that floor's finished floor (not above the site).  Every point (and spot) carries an
integer ``level`` (the building floor; 0 for a single-room survey); a point without one is read as level 0
(``point_level``).

**Third-party networks.**  Only the customer's own SSIDs (``own_ssids``) are kept.  A neighbour network's BSSID
is kept (needed to match it and map channels), its SSID is not: it is stored as ``ssid: null``, with
``hidden: true|false`` when that is known.  ``add_point`` and ``from_tr181`` drop such SSIDs themselves, and
``validate`` (so ``dump``) refuses a file that still holds one.  Nothing of a survey is ever written into a plan
export or anything else that leaves this machine.

**Device identity of every point.**  Every point records the device that measured it: a point may carry its
own ``device`` object (e.g. points merged from two phones), otherwise the file's ``device`` applies
(``point_device``).  ``validate`` requires the file's ``device.model`` (and a point's own ``device.model``, when
it has one) to be a non-empty string, so no point is without a device.

Times (``captured_at``, every ``t``) are ISO 8601 UTC strings such as ``2026-12-19T12:00:00Z`` (fractional
seconds allowed; offsets and naive times are refused); numbers must
be finite (NaN and Infinity are refused when checking, reading and writing).

Ingest only: nothing here fits or calibrates, and nothing here talks to the network - survey files are
customer data and stay on this machine (written with mode 0600).
"""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

FORMAT = "labdesk-survey"
VERSION = 1                            # the MAJOR version this module reads and writes
BANDS = ("2.4", "5", "6")
SOURCES = ("phone", "ap", "controller", "tr181", "probe")   # probe: a fixed listening scanner, no uplink
RSSI_MIN, RSSI_MAX = -120.0, 0.0
IMPORT_KEY = "import"                  # extra key: how a file was imported (results, skipped, notes)
SPOTS_KEY = "spots"                    # extra key: technician-marked spots
OWN_KEY = "own_ssids"                  # the customer's own SSIDs: the only SSIDs a survey keeps

_MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")


class SurveyError(ValueError):
    """A survey file that cannot be read or written (bad JSON, wrong format, unknown major version, ...)."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_utc_time(v) -> bool:
    """True for an ISO 8601 UTC time string as survey files use it: ``2026-12-19T12:00:00Z`` (optional
    fraction of a second; ``Z`` only - no offsets, no dates without time, no numbers)."""
    if not isinstance(v, str) or not _UTC.match(v):
        return False
    try:
        datetime.strptime(v[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    return True


def utc_time(v=None) -> str:
    """``v`` as a survey time string: None -> now (UTC); an aware datetime -> converted to UTC; a string is
    returned as is (``validate`` checks it)."""
    if v is None:
        return _now()
    if isinstance(v, datetime):
        if v.tzinfo is None:
            raise SurveyError("survey times must be UTC: got a datetime without a time zone")
        v = v.astimezone(timezone.utc)
        return v.strftime("%Y-%m-%dT%H:%M:%S") + (f".{v.microsecond:06d}Z" if v.microsecond else "Z")
    return v


def _is_num(v) -> bool:
    """A finite int/float (no bool, NaN or Infinity)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _nonempty(v) -> bool:
    return isinstance(v, str) and v.strip() != ""


def major_version(v) -> int | None:
    """The MAJOR part of a ``version`` field (``1``, ``"1"``, ``"1.2"``, ``1.2``), or None when it is not one."""
    if _is_int(v):
        return v
    if isinstance(v, float) and math.isfinite(v) and v >= 0:
        return int(v)
    if isinstance(v, str):
        m = re.fullmatch(r"\s*(\d+)(\.\d+)*\s*", v)
        if m:
            return int(m.group(1))
    return None


def normalize_band(v) -> str | None:
    """``"2.4GHz"`` / ``"2.4 GHz"`` / ``2.4`` / ``"5"`` / ``6`` -> ``"2.4"`` / ``"5"`` / ``"6"``; None if not a band."""
    if v is None or isinstance(v, bool):
        return None
    s = str(v).strip().lower().replace("ghz", "").replace(" ", "")
    if s in ("2.4", "2.4g", "2", "2.40"):
        return "2.4"
    if s in ("5", "5.0", "5g"):
        return "5"
    if s in ("6", "6.0", "6g", "6e"):
        return "6"
    return None


def band_from_channel(channel: int) -> str | None:
    """The usual band of a channel number: 1-14 -> 2.4, 32-177 -> 5, above -> 6 (6 GHz numbers 1-177 overlap the
    other bands, so a scan should say its band; this is only the fallback)."""
    if not _is_int(channel) or channel <= 0:
        return None
    if channel <= 14:
        return "2.4"
    if 32 <= channel <= 177:
        return "5"
    if channel > 177:
        return "6"
    return None


def _bssid(v) -> str:
    """``AA-BB-CC-DD-EE-FF`` / ``aabb.ccdd.eeff`` / ``AABBCCDDEEFF`` -> ``aa:bb:cc:dd:ee:ff``; other text as is."""
    s = str(v).strip()
    hexes = re.sub(r"[^0-9a-fA-F]", "", s)
    if len(hexes) == 12 and re.fullmatch(r"[0-9a-fA-F:\-. ]+", s):
        return ":".join(hexes[i:i + 2] for i in range(0, 12, 2)).lower()
    return s


# ---------------------------------------------------------------------------------------------------- building

def new_survey(site_ref: str, level=None, unit=None, device: dict | None = None, captured_at: str | None = None,
               states: dict | None = None, own_ssids=()) -> dict:
    """An empty survey (``points: []``, ``ap_side: []``).  ``device`` is ``{model, os, app}`` of the measuring
    device; ``captured_at`` defaults to now (UTC, ISO 8601); ``states`` are the opening overrides (doors, ...);
    ``own_ssids`` the customer's own network names (every other SSID is dropped)."""
    return {
        "format": FORMAT,
        "version": VERSION,
        "site_ref": site_ref,
        "level": level,
        "unit": unit,
        "captured_at": utc_time(captured_at),
        "device": dict(device or {}),
        "states": dict(states or {}),
        OWN_KEY: _own_list(own_ssids),
        "points": [],
        "ap_side": [],
    }


def _own_list(own) -> list[str]:
    if isinstance(own, str):
        own = [own]
    return sorted({str(s) for s in (own or ()) if s is not None and str(s) != ""})


def own_ssids(doc: dict) -> frozenset[str]:
    """The customer's own SSIDs of a survey (the only SSIDs it may hold)."""
    own = doc.get(OWN_KEY)
    return frozenset(s for s in own if isinstance(s, str)) if isinstance(own, list) else frozenset()


def ssid_fields(ssid, own, hidden: bool | None = None) -> dict:
    """``{"ssid": ..., "hidden"?: ...}`` for a scanned network: the SSID is kept only when it is one of ``own``;
    a neighbour's is ``None``.  ``""``/``None`` is a hidden network (``hidden: true``), unless ``hidden`` says
    otherwise; ``hidden`` is left out when it is not known."""
    name = None if ssid is None else str(ssid)
    if hidden is None and name is not None:
        hidden = name == ""
    out: dict = {"ssid": name if name and name in own else None}
    if hidden is not None:
        out["hidden"] = bool(hidden)
    return out


def _level(doc: dict, level) -> int:
    if level is not None:
        return level
    lv = doc.get("level")
    return lv if _is_int(lv) else 0


def point_level(point: dict) -> int:
    """The building floor of a point or spot (0 when it has none)."""
    lv = point.get("level", 0)
    return lv if _is_int(lv) else 0


def add_point(doc: dict, *, x, y, z, pos_sd_m, bssid: str, ssid: str | None, band, channel: int, rssi_dbm,
              connected: bool, source: str, t=None, width: int | None = None, snr_db=None,
              device: dict | None = None, level: int | None = None, hidden: bool | None = None,
              **extra) -> dict:
    """Append one measurement and return it.  ``band`` is normalized (``"5GHz"`` -> ``"5"``), ``bssid`` to
    lower-case ``aa:bb:..``; ``t`` defaults to the file's ``captured_at``; ``level`` to the file's ``level``
    when that is an integer, else 0.  ``ssid`` is kept only when it is one of the file's ``own_ssids``
    (``ssid_fields``).  ``device`` only when this point was measured by another device than the file's;
    ``extra`` keys are stored as given."""
    p = {"x": x, "y": y, "z": z, "level": _level(doc, level), "pos_sd_m": pos_sd_m,
         "t": utc_time(t) if t is not None else doc.get("captured_at"), "bssid": _bssid(bssid)}
    p.update(ssid_fields(ssid, own_ssids(doc), hidden))
    p.update({"band": normalize_band(band) or band, "channel": channel})
    if width is not None:
        p["width"] = width
    p["rssi_dbm"] = rssi_dbm
    if snr_db is not None:
        p["snr_db"] = snr_db
    p["connected"] = connected
    p["source"] = source
    if device is not None:
        p["device"] = dict(device)
    p.update(extra)
    doc.setdefault("points", []).append(p)
    return p


def add_ap_side(doc: dict, *, client_id: str, rssi_at_ap_dbm, ap_name: str | None = None,
                bssid: str | None = None, spot_id: str | None = None, t=None, **extra) -> dict:
    """Append what an access point heard of a client (``ap_name`` or ``bssid``, at least one) and return it."""
    e: dict = {}
    if ap_name is not None:
        e["ap_name"] = ap_name
    if bssid is not None:
        e["bssid"] = _bssid(bssid)
    e.update({"client_id": client_id, "rssi_at_ap_dbm": rssi_at_ap_dbm})
    if spot_id is not None:
        e["spot_id"] = spot_id
    e["t"] = utc_time(t) if t is not None else doc.get("captured_at")
    e.update(extra)
    doc.setdefault("ap_side", []).append(e)
    return e


def mark_spot(doc: dict, spot_id: str, x, y, z, pos_sd_m, note: str | None = None, t=None,
              level: int | None = None) -> dict:
    """Record a technician-marked spot in ``doc["spots"]`` (an extra key, kept on round trip) and return it.
    Marking a spot id again replaces the earlier mark."""
    s = {"spot_id": spot_id, "x": x, "y": y, "z": z, "level": _level(doc, level), "pos_sd_m": pos_sd_m,
         "t": utc_time(t)}
    if note is not None:
        s["note"] = note
    spots = doc.setdefault(SPOTS_KEY, [])
    for i, old in enumerate(spots):
        if isinstance(old, dict) and old.get("spot_id") == spot_id:
            spots[i] = s
            return s
    spots.append(s)
    return s


def point_device(doc: dict, point: dict) -> dict:
    """The device that measured ``point``: its own ``device`` when it has one, else the file's."""
    d = point.get("device")
    return d if isinstance(d, dict) else (doc.get("device") or {})


# ---------------------------------------------------------------------------------------------------- checking

def _check_device(d, where: str, out: list[str]) -> None:
    if not isinstance(d, dict):
        out.append(f"{where}: must be an object {{model, os, app}}")
        return
    if not _nonempty(d.get("model")):
        out.append(f"{where}.model: missing or empty (every point must record the device that measured it)")
    for k in ("os", "app"):
        if k in d and d[k] is not None and not isinstance(d[k], str):
            out.append(f"{where}.{k}: must be a string")


def _check_pos(e: dict, where: str, out: list[str]) -> None:
    for k in ("x", "y", "z"):
        if not _is_num(e.get(k)):
            out.append(f"{where}.{k}: must be a number")
    if "level" in e and not _is_int(e["level"]):
        out.append(f"{where}.level: must be an integer (the building floor; 0 for a single room)")
    sd = e.get("pos_sd_m")
    if not _is_num(sd) or sd < 0:
        out.append(f"{where}.pos_sd_m: must be a number >= 0")


def _check_t(e: dict, where: str, out: list[str], key: str = "t") -> None:
    if not is_utc_time(e.get(key)):
        out.append(f"{where}{key}: must be an ISO 8601 UTC time like 2026-12-19T12:00:00Z (got {e.get(key)!r})")


def _check_rssi(v, where: str, out: list[str]) -> None:
    if not _is_num(v) or not (RSSI_MIN <= v <= RSSI_MAX):
        out.append(f"{where}: must be a number in {RSSI_MIN:g}..{RSSI_MAX:g} dBm")


def _check_point(p, i: int, out: list[str], own: frozenset[str] = frozenset()) -> None:
    w = f"points[{i}]"
    if not isinstance(p, dict):
        out.append(f"{w}: must be an object")
        return
    _check_pos(p, w, out)
    _check_t(p, w + ".", out)
    b = p.get("bssid")
    if not isinstance(b, str) or not _MAC.match(b.lower()):
        out.append(f"{w}.bssid: must be a MAC address aa:bb:cc:dd:ee:ff")
    ssid = p.get("ssid")
    if "ssid" not in p or not (ssid is None or isinstance(ssid, str)):
        out.append(f"{w}.ssid: must be one of own_ssids or null")
    elif isinstance(ssid, str) and ssid not in own:
        out.append(f"{w}.ssid: not one of own_ssids - a neighbour's SSID is not kept (store null)")
    if "hidden" in p and not isinstance(p["hidden"], bool):
        out.append(f"{w}.hidden: must be true or false when present")
    if p.get("band") not in BANDS:
        out.append(f"{w}.band: must be one of {', '.join(BANDS)} (got {p.get('band')!r})")
    ch = p.get("channel")
    if not _is_int(ch) or ch <= 0:
        out.append(f"{w}.channel: must be an integer > 0")
    if "width" in p and (not _is_int(p["width"]) or p["width"] <= 0):
        out.append(f"{w}.width: must be an integer > 0 (MHz) when present")
    _check_rssi(p.get("rssi_dbm"), f"{w}.rssi_dbm", out)
    if "snr_db" in p and not _is_num(p["snr_db"]):
        out.append(f"{w}.snr_db: must be a number when present")
    if not isinstance(p.get("connected"), bool):
        out.append(f"{w}.connected: must be true or false")
    if p.get("source") not in SOURCES:
        out.append(f"{w}.source: must be one of {', '.join(SOURCES)} (got {p.get('source')!r})")
    if "device" in p:
        _check_device(p["device"], f"{w}.device", out)


def _check_ap_side(e, i: int, out: list[str]) -> None:
    w = f"ap_side[{i}]"
    if not isinstance(e, dict):
        out.append(f"{w}: must be an object")
        return
    if not (_nonempty(e.get("ap_name")) or _nonempty(e.get("bssid"))):
        out.append(f"{w}: needs ap_name or bssid")
    if not _nonempty(e.get("client_id")):
        out.append(f"{w}.client_id: missing or empty")
    _check_rssi(e.get("rssi_at_ap_dbm"), f"{w}.rssi_at_ap_dbm", out)
    if "spot_id" in e and e["spot_id"] is not None and not _nonempty(e["spot_id"]):
        out.append(f"{w}.spot_id: must be a non-empty string when present")
    _check_t(e, w + ".", out)


def _check_header(doc) -> None:
    """Raise SurveyError unless ``doc`` is a labdesk-survey object of a major version this module reads."""
    if not isinstance(doc, dict):
        raise SurveyError("not a survey file: the top level must be a JSON object")
    if doc.get("format") != FORMAT:
        raise SurveyError(f"not a survey file: format is {doc.get('format')!r}, expected {FORMAT!r}")
    major = major_version(doc.get("version"))
    if major is None:
        raise SurveyError(f"survey file has no usable version ({doc.get('version')!r})")
    if major != VERSION:
        raise SurveyError(f"survey file version {doc.get('version')!r} is not supported: this LabDesk reads "
                          f"version {VERSION}.x only - update LabDesk to read it")


def validate(doc) -> list[str]:
    """The problems of a survey document, one line each; an empty list means it is valid.  Unknown keys are
    allowed (a newer minor version may add some)."""
    try:
        _check_header(doc)
    except SurveyError as e:
        return [str(e)]
    out: list[str] = []
    if not _nonempty(doc.get("site_ref")):
        out.append("site_ref: missing or empty")
    for k in ("level", "unit"):
        if doc.get(k) is not None and not isinstance(doc[k], (str, int)):
            out.append(f"{k}: must be a string (or null)")
    _check_t(doc, "", out, "captured_at")
    _check_device(doc.get("device"), "device", out)
    own = doc.get(OWN_KEY, [])
    if not isinstance(own, list) or not all(_nonempty(s) for s in own):
        out.append(f"{OWN_KEY}: must be a list of non-empty network names")
    own = own_ssids(doc)
    if not isinstance(doc.get("states", {}), dict):
        out.append("states: must be an object")
    points = doc.get("points")
    if not isinstance(points, list):
        out.append("points: must be a list (empty for an empty scan)")
    else:
        for i, p in enumerate(points):
            _check_point(p, i, out, own)
    ap_side = doc.get("ap_side", [])
    if not isinstance(ap_side, list):
        out.append("ap_side: must be a list")
    else:
        for i, e in enumerate(ap_side):
            _check_ap_side(e, i, out)
    spots = doc.get(SPOTS_KEY)
    if spots is not None:
        if not isinstance(spots, list):
            out.append("spots: must be a list")
        else:
            for i, s in enumerate(spots):
                if not isinstance(s, dict) or not _nonempty(s.get("spot_id")):
                    out.append(f"spots[{i}].spot_id: missing or empty")
                    continue
                _check_pos(s, f"spots[{i}]", out)
                _check_t(s, f"spots[{i}].", out)
    return out


# ---------------------------------------------------------------------------------------------- reading/writing

def load(path_or_text) -> dict:
    """Read a survey from a path, or from JSON text (a string starting with ``{``).  Raises SurveyError for bad
    JSON, another format or an unknown major version.  Does not run ``validate`` - call it to see problems.
    Every key is kept, known or not."""
    if isinstance(path_or_text, bytes):
        text = path_or_text.decode("utf-8")
    elif isinstance(path_or_text, str) and path_or_text.lstrip().startswith("{"):
        text = path_or_text
    else:
        try:
            text = Path(path_or_text).read_text(encoding="utf-8")
        except OSError as e:
            raise SurveyError(f"cannot read survey file {path_or_text}: {e}") from e
    try:
        doc = json.loads(text, parse_constant=_no_constant)
    except json.JSONDecodeError as e:
        raise SurveyError(f"survey file is not valid JSON: {e}") from e
    _check_header(doc)
    return doc


def _no_constant(name: str):
    raise SurveyError(f"survey file contains {name}: NaN and Infinity are not allowed")


def dumps(doc: dict) -> str:
    """The survey as JSON text (UTF-8, indented, key order kept).  NaN/Infinity anywhere -> SurveyError."""
    try:
        return json.dumps(doc, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    except ValueError as e:
        raise SurveyError(f"survey not written: {e} (NaN and Infinity are not allowed)") from e


def dump(doc: dict, path, *, check: bool = True) -> None:
    """Write the survey to ``path`` atomically (temp file in the same folder, then os.replace) with mode 0600 -
    survey files are customer data.  With ``check`` (default) an invalid document is refused (SurveyError
    listing the problems); the header (format, known major version) is always checked."""
    _check_header(doc)
    if check:
        problems = validate(doc)
        if problems:
            raise SurveyError("survey not written, it has problems:\n  " + "\n  ".join(problems))
    path = Path(path)
    data = dumps(doc).encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent or "."))
    try:
        if hasattr(os, "fchmod"):     # mkstemp already makes it 0600; be explicit (customer data)
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _fsync_dir(path.parent)


def _fsync_dir(folder: Path) -> None:
    """Make the rename durable (best effort: not every platform can open a folder)."""
    try:
        fd = os.open(str(folder), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except (OSError, AttributeError):
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------------------------- TR-181 import

# Device.WiFi.NeighboringWiFiDiagnostic. (also a vendor copy such as Device.WiFi.X_ACME_NeighboringWiFiDiagnostic.)
_DIAG = re.compile(r"(?:^|\.)(?:X_[A-Za-z0-9-]+_)?NeighboringWiFiDiagnostic\.(.+)$")
_RESULT = re.compile(r"^Result\.(\d+)\.([A-Za-z0-9_]+)$")
_LINE = re.compile(r"""^\s*(?:"(?P<qp>[^"]+)"|(?P<p>[^\s=:"]+))\s*(?:=|:|\s)\s*(?P<v>.*?)\s*$""")
_COMPLETE = ("complete", "completed")


def _unquote(v: str) -> str:
    """Strip the quotes of a quoted value; an unquoted value is kept as it is (an SSID may end in ``;``)."""
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    return v


def _param_list(obj) -> bool:
    """A parameter list ``[{"name": path, "value": v}, ...]`` (also ``Name``/``Value``, TR-069 style)."""
    return isinstance(obj, list) and bool(obj) and all(
        isinstance(e, dict) and {k.lower() for k in e} >= {"name", "value"} for e in obj)


def _leaf(v):
    """GenieACS wraps a parameter as ``{"_value": v, "_type": ..., "_timestamp": ...}``: unwrap it."""
    return v["_value"] if isinstance(v, dict) and "_value" in v else v


def _flatten(obj, prefix: str, out: dict) -> None:
    """A JSON dump -> dotted TR-181 paths: nested trees (lists are numbered from 1, as TR-181 instances are),
    GenieACS trees (``_value`` leaves unwrapped, other ``_`` meta keys dropped) and parameter lists."""
    if _param_list(obj):
        for e in obj:
            low = {k.lower(): v for k, v in e.items()}
            name = str(low["name"]).strip(".")
            _flatten(_leaf(low["value"]), f"{prefix}.{name}" if prefix else name, out)
    elif isinstance(obj, dict) and "_value" in obj:
        _flatten(obj["_value"], prefix, out)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            k = str(k).strip(".")
            if k.startswith("_"):                  # GenieACS meta (_object, _writable, _timestamp, ...)
                continue
            _flatten(v, f"{prefix}.{k}" if prefix else k, out)
    elif isinstance(obj, list):
        for i, v in enumerate(obj, 1):
            _flatten(v, f"{prefix}.{i}" if prefix else str(i), out)
    elif prefix:
        out[re.sub(r"\.{2,}", ".", prefix)] = obj


def parse_tr181(text: str) -> dict[str, object]:
    """TR-181 parameters of a dump as ``{path: value}``.  Shapes: JSON - flat ``{"Device.X.Y": v}``, a nested
    tree, a GenieACS tree (``{"_value": v}`` leaves) or a parameter list ``[{"name": .., "value": ..}]`` - or
    text lines ``path=value``, ``path = "value"``, ``"path" "value"``, ``path value`` (``#`` lines skipped)."""
    s = text.strip()
    if s.startswith("{") or s.startswith("["):
        try:
            obj = json.loads(s)
        except json.JSONDecodeError as e:
            raise SurveyError(f"TR-181 dump looks like JSON but is not valid: {e}") from e
        out: dict[str, object] = {}
        _flatten(obj, "", out)
        return out
    out = {}
    for line in s.splitlines():
        if not line.strip() or line.lstrip().startswith(("#", "//")):
            continue
        m = _LINE.match(line)
        if not m:
            continue
        out[(m.group("qp") or m.group("p")).strip()] = _unquote(m.group("v"))
    return out


def _num(v):
    """A finite number from a TR-181 value (``-48``, ``"-48"``, ``"-48 dBm"``), or None."""
    if isinstance(v, bool):
        return None
    if _is_num(v):
        return v
    try:
        f = float(str(v).strip().lower().replace("dbm", "").replace("db", "").strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return int(f) if f.is_integer() else f


def _width(v) -> int | None:
    m = re.fullmatch(r"\s*(\d+)\s*(mhz)?\s*", str(v or ""), re.I)
    return int(m.group(1)) if m else None


def _blank(v) -> bool:
    return v is None or str(v).strip() == ""


def _radio_band(params: dict, ref) -> str | None:
    """The band of the radio a result names (``Result.{i}.Radio`` = ``Device.WiFi.Radio.2``), when the dump
    holds that radio's OperatingFrequencyBand."""
    if _blank(ref):
        return None
    return normalize_band(params.get(str(ref).strip().rstrip(".") + ".OperatingFrequencyBand"))


def from_tr181(text: str, *, x, y, z, pos_sd_m, t=None, site_ref: str, level=None, unit=None,
               device: dict, own_ssids=(), point_level: int | None = None) -> dict:
    """A survey from a CPE's ``Device.WiFi.NeighboringWiFiDiagnostic`` dump (see ``parse_tr181`` for the shapes;
    a vendor ``X_<VENDOR>_NeighboringWiFiDiagnostic`` object is read the same way).

    Each ``Result.{i}`` becomes one point at the CPE's spot (x, y, z, pos_sd_m), ``connected: false``,
    ``source: "tr181"``: BSSID, SSID, Channel, SignalStrength -> rssi_dbm, SignalStrength - Noise -> snr_db
    (when both; Noise 0 means not measured), OperatingChannelBandwidth -> width (omitted for "Auto").  The band
    is the result's OperatingFrequencyBand, else that of the radio its ``Radio`` reference names (when the dump
    has it), else guessed from the channel (with a note: 6 GHz channel numbers overlap the other bands).
    ``device`` is the CPE's identity ``{model, os, app}``; ``t`` an ISO 8601 UTC time (default: now).
    Only SSIDs in ``own_ssids`` are kept; a neighbour's is ``null`` with ``hidden`` (``ssid_fields``).
    ``point_level`` is the building floor of the CPE (default: ``level`` when it is an integer, else 0).

    Every row is checked like any point (``validate``); a row that fails - no BSSID or SignalStrength, a garbage
    BSSID, NaN, a positive or out-of-range SignalStrength (never converted: no guessing), no usable channel -
    is skipped, so one bad row never makes the file unsaveable.  What happened is recorded in the extra key
    ``doc["import"]`` = ``{source, results, imported, skipped, diagnostics_state, notes}`` (kept on round trip).
    A DiagnosticsState other than Complete/Completed is imported all the same, with a note.

    A real empty scan (``ResultNumberOfEntries`` 0, or a DiagnosticsState and no results) gives a valid survey
    with ``points: []``; a dump with no NeighboringWiFiDiagnostic data at all raises SurveyError, as do a bad
    position, time or device (they would spoil every row)."""
    params = parse_tr181(text)
    doc = new_survey(site_ref, level=level, unit=unit, device=device, captured_at=t, own_ssids=own_ssids)
    t = doc["captured_at"]
    if point_level is not None and not _is_int(point_level):
        raise SurveyError("TR-181 import refused: point_level must be an integer")
    own = doc[OWN_KEY]
    plevel = _level(doc, point_level)
    bad: list[str] = []
    _check_pos({"x": x, "y": y, "z": z, "pos_sd_m": pos_sd_m}, "position", bad)
    _check_t(doc, "", bad, "captured_at")
    _check_device(doc["device"], "device", bad)
    if bad:
        raise SurveyError("TR-181 import refused: " + "; ".join(bad))
    state = None
    entries = None
    results: dict[int, dict[str, object]] = {}
    for path, v in params.items():
        m = _DIAG.search(path)
        if not m:
            continue
        rest = m.group(1)
        if rest == "DiagnosticsState":
            state = None if v is None else str(v)
        elif rest == "ResultNumberOfEntries":
            entries = v
        else:
            r = _RESULT.match(rest)
            if r:
                results.setdefault(int(r.group(1)), {})[r.group(2)] = v
    if not results and state is None and entries is None:
        raise SurveyError("no TR-181 NeighboringWiFiDiagnostic data found")
    notes: list[str] = []
    if state is not None and state.strip().lower() not in _COMPLETE:
        notes.append(f"DiagnosticsState is {state!r}, not Complete: the scan may be partial")
    skipped = 0

    def skip(i: int, why: str) -> None:
        nonlocal skipped
        skipped += 1
        notes.append(f"Result.{i}: skipped, {why}")

    for i in sorted(results):
        r = results[i]
        raw_sig = r.get("SignalStrength")
        if _blank(r.get("BSSID")):
            skip(i, "no BSSID")
            continue
        if _blank(raw_sig):
            skip(i, "no SignalStrength")
            continue
        sig = _num(raw_sig)
        if sig is None:
            skip(i, f"SignalStrength {raw_sig!r} is not a number")
            continue
        ch = _num(r.get("Channel"))
        ch = int(ch) if ch is not None and float(ch).is_integer() and ch > 0 else None
        if ch is None:
            skip(i, f"Channel {r.get('Channel')!r} is not a channel number")
            continue
        band = normalize_band(r.get("OperatingFrequencyBand")) or _radio_band(params, r.get("Radio"))
        guessed = band is None
        if guessed:
            band = band_from_channel(ch)
            if band is None:
                skip(i, f"no band, and channel {ch} does not tell one")
                continue
        noise = _num(r.get("Noise"))
        snr = sig - noise if noise is not None and noise != 0 else None
        row = {"captured_at": t, OWN_KEY: own}
        p = add_point(row, x=x, y=y, z=z, level=plevel, pos_sd_m=pos_sd_m, t=t, bssid=str(r["BSSID"]),
                      ssid=None if r.get("SSID") is None else str(r["SSID"]), band=band, channel=ch,
                      width=_width(r.get("OperatingChannelBandwidth")), rssi_dbm=sig, snr_db=snr,
                      connected=False, source="tr181")
        problems: list[str] = []
        _check_point(p, i, problems, frozenset(own))
        if problems:
            skip(i, "; ".join(pr.replace(f"points[{i}].", "", 1) for pr in problems))
            continue
        if guessed:
            notes.append(f"Result.{i}: band {band} guessed from channel {ch} (no OperatingFrequencyBand)")
        doc["points"].append(p)
    doc[IMPORT_KEY] = {"source": "tr181", "results": len(results), "imported": len(doc["points"]),
                       "skipped": skipped, "diagnostics_state": state, "notes": notes}
    return doc
