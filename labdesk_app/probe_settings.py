"""User-adjustable probe settings: how often LabDesk reads the devices, what it reads, per-device overrides and
the user's own extra ``show`` commands.  Pure (no Qt); the TelemetryEngine reads the settings object, the
"Probe settings…" dialog edits it.

File: ``~/.config/labdesk/probe-settings.json`` (override: $LABDESK_PROBE_SETTINGS), mode 0600, written
atomically.  Devices are keyed by their node label the way device-creds keys them (``creds.node_key``:
upper-case, non-alnum -> '_'), so an override survives a lab being rebuilt::

    {"version": 1,
     "intervals": {"fast": 15, "slow": 60, "config": 600},
     "protocols": {"ospf": true, "bgp": false, ...},              # missing group = on
     "custom": {"cisco": ["show clock"], "juniper": ["show system uptime"]},
     "devices": {"R1": {"probing": true,
                        "intervals": {"fast": 30, "slow": 120, "config": 900},     # optional
                        "protocols": {"bgp": true},                                # optional, merged on top
                        "custom": ["show ip nat translations"]}}}                   # optional, added to the vendor's

Rules
* intervals are clamped: FAST >= 5 s, SLOW >= FAST, CONFIG >= 60 s (and at most a day);
* the Interfaces group is always read (link state depends on it);
* custom Cisco IOS commands must start with ``show`` and may only pipe to include / exclude / begin / section;
  custom Junos commands must pass ``junos_ssh.check_read_only``; no ``;``, no line breaks, no control
  characters.  A hand-edited file is re-validated on load (bad commands are dropped).
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import config, plat

VERSION = 1
DEFAULT_FAST_S = 15.0           # = telemetry.FAST_S / SLOW_S / CONFIG_S (kept there as the defaults)
DEFAULT_SLOW_S = 60.0
DEFAULT_CONFIG_S = 600.0
MIN_FAST_S = 5.0
MIN_CONFIG_S = 60.0
MAX_INTERVAL_S = 86400.0
MAX_CUSTOM = 10                 # per vendor and per device
MAX_LEN = 200
VENDORS = ("cisco", "juniper")

# --------------------------------------------------------------------------------------------- protocol groups
# id -> (title, help, locked).  Commands are mapped to a group in telemetry.COMMAND_GROUPS.
GROUPS: dict[str, tuple[str, str, bool]] = {
    "interfaces": ("Interfaces", "Interface state, addresses and descriptions - always read: link state on the "
                                 "canvas depends on it", True),
    "ospf": ("OSPF", "OSPF interfaces, neighbours and 'show ip protocols' (router ID, passive interfaces)", False),
    "bgp": ("BGP", "BGP summary (peers, AS)", False),
    "fhrp": ("HSRP / VRRP", "First-hop redundancy groups (show standby / show vrrp brief)", False),
    "dmvpn": ("DMVPN", "'show dmvpn' on routers that have a Tunnel interface", False),
    "default_route": ("Default route", "Default route and its CEF entry (the default-route chip and path)", False),
    "config": ("Running-config", "Periodic 'show running-config' (Config tab, on-device accounts); needs "
                                 "privilege 15", False),
    "etherchannel": ("EtherChannel", "Port-channel summary, LACP / PAgP tables", False),
    "l2": ("Switching (L2)", "Managed switches: ports, VLANs, trunks, spanning tree", False),
    "mac": ("MAC table and CDP", "Managed switches: MAC address table and CDP neighbours", False),
}
GROUP_IDS = tuple(GROUPS)


class SettingsError(ValueError):
    pass


@dataclass(frozen=True)
class Intervals:
    fast: float = DEFAULT_FAST_S
    slow: float = DEFAULT_SLOW_S
    config: float = DEFAULT_CONFIG_S

    def clamped(self) -> "Intervals":
        return clamp_intervals(self.fast, self.slow, self.config)

    def as_tuple(self) -> tuple[float, float, float]:
        return self.fast, self.slow, self.config


def _num(v, default: float) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f if f == f else default            # NaN -> default


def clamp_intervals(fast, slow, config_s) -> Intervals:
    f = min(MAX_INTERVAL_S, max(MIN_FAST_S, _num(fast, DEFAULT_FAST_S)))
    s = min(MAX_INTERVAL_S, max(f, _num(slow, DEFAULT_SLOW_S)))
    c = min(MAX_INTERVAL_S, max(MIN_CONFIG_S, _num(config_s, DEFAULT_CONFIG_S)))
    return Intervals(f, s, c)


@dataclass(frozen=True)
class DeviceSettings:
    probing: bool = True
    intervals: Intervals | None = None          # None: the global intervals
    protocols: dict = field(default_factory=dict)   # group -> bool, on top of the global set
    custom: tuple[str, ...] = ()                # added to the vendor's custom commands

    def is_default(self) -> bool:
        return self.probing and self.intervals is None and not self.protocols and not self.custom


@dataclass(frozen=True)
class ProbeSettings:
    intervals: Intervals = Intervals()
    protocols: dict = field(default_factory=dict)          # group -> bool (missing = on)
    custom: dict = field(default_factory=dict)             # vendor -> tuple[str, ...]
    devices: dict = field(default_factory=dict)            # device_key(label) -> DeviceSettings

    def device(self, label: str | None) -> DeviceSettings:
        return self.devices.get(device_key(label), DeviceSettings()) if label else DeviceSettings()


@dataclass(frozen=True)
class Effective:
    """What applies to one device (see :func:`effective`)."""
    probing: bool
    intervals: Intervals
    groups: frozenset                                       # enabled group ids
    custom: tuple[str, ...]

    def on(self, group: str) -> bool:
        return group in self.groups


def device_key(label: str | None) -> str:
    """Same key as device-creds (``creds.node_key``): 'core-sw.1' -> 'CORE_SW_1'."""
    return re.sub(r"[^A-Za-z0-9]", "_", label or "").upper()


# --------------------------------------------------------------------------------------------- validation
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_IOS_HEAD = re.compile(r"^show\s+\S", re.I)
_IOS_PIPES = ("include", "exclude", "begin", "section")


def normalise(cmd: str) -> str:
    return " ".join((cmd or "").strip().split())


def check_ios(cmd: str) -> str:
    """'' when ``cmd`` is an allowed custom Cisco IOS command, else what is wrong with it."""
    raw = cmd or ""
    if "\n" in raw or "\r" in raw:
        return "one command per line"
    c = normalise(raw)
    if not c:
        return "empty command"
    if len(c) > MAX_LEN:
        return f"longer than {MAX_LEN} characters"
    if _CTRL.search(c):
        return "contains a control character"
    if ";" in c:
        return "';' is not allowed"
    parts = c.split("|")
    if not _IOS_HEAD.match(parts[0].strip()) or parts[0].split()[0].lower() != "show":
        return "must start with 'show '"
    for p in parts[1:]:
        words = p.split(None, 1)
        if len(words) < 2:
            return "a '|' must be followed by include / exclude / begin / section and a pattern"
        verb = words[0].lower()
        if not any(w.startswith(verb) for w in _IOS_PIPES):
            return f"'| {words[0]}' is not allowed (only include, exclude, begin, section)"
    return ""


def check_junos(cmd: str) -> str:
    """'' when ``cmd`` is an allowed custom Junos command (``junos_ssh.check_read_only``), else why not."""
    from .probe import junos_ssh as JS
    raw = cmd or ""
    if "\n" in raw or "\r" in raw:
        return "one command per line"
    c = normalise(raw)
    if not c:
        return "empty command"
    if len(c) > MAX_LEN:
        return f"longer than {MAX_LEN} characters"
    try:
        JS.check_read_only(c)
    except JS.JunosError:
        return "not a plain read-only 'show' command (no ';', no request / save / load)"
    return ""


def check_command(vendor: str | None, cmd: str) -> str:
    """Validate for ``vendor`` ('cisco' | 'juniper'); ``None`` = must pass at least one of them."""
    if vendor == "juniper":
        return check_junos(cmd)
    if vendor == "cisco":
        return check_ios(cmd)
    e1, e2 = check_ios(cmd), check_junos(cmd)
    return "" if not e1 or not e2 else e1


def parse_commands(text: str, vendor: str | None) -> list[str]:
    """Editor text (one command per line, '!' / '#' comments) -> commands.  Raises SettingsError."""
    out: list[str] = []
    for no, line in enumerate((text or "").splitlines(), 1):
        s = line.strip()
        if not s or s.startswith(("!", "#")):
            continue
        err = check_command(vendor, s)
        if err:
            raise SettingsError(f"line {no} ({s[:40]}): {err}")
        c = normalise(s)
        if c not in out:
            out.append(c)
    if len(out) > MAX_CUSTOM:
        raise SettingsError(f"at most {MAX_CUSTOM} commands (this list has {len(out)})")
    return out


def _clean_cmds(items, vendor: str | None) -> tuple[str, ...]:
    out: list[str] = []
    for c in items or []:
        if isinstance(c, str) and not check_command(vendor, c):
            c = normalise(c)
            if c not in out:
                out.append(c)
    return tuple(out[:MAX_CUSTOM])


def _clean_groups(d) -> dict:
    if not isinstance(d, dict):
        return {}
    return {str(k): bool(v) for k, v in d.items() if k in GROUPS and not GROUPS[k][2]}


def _intervals_from(d) -> Intervals | None:
    if not isinstance(d, dict):
        return None
    return clamp_intervals(d.get("fast"), d.get("slow"), d.get("config"))


# --------------------------------------------------------------------------------------------- resolution
def effective(settings: ProbeSettings | None, label: str | None) -> Effective:
    """Global settings + the device's overrides (vendor custom commands are added by :func:`custom_commands`)."""
    ps = settings or ProbeSettings()
    dev = ps.device(label)
    groups = {g for g in GROUP_IDS if GROUPS[g][2] or ps.protocols.get(g, True)}
    for g, on in dev.protocols.items():
        if g in GROUPS and not GROUPS[g][2]:
            (groups.add if on else groups.discard)(g)
    iv = (dev.intervals or ps.intervals).clamped()
    return Effective(bool(dev.probing), iv, frozenset(groups), tuple(dev.custom))


def intervals(settings: ProbeSettings | None, label: str | None) -> tuple[float, float, float]:
    """(fast, slow, config) seconds for the device ``label``."""
    return effective(settings, label).intervals.as_tuple()


def probing_enabled(settings: ProbeSettings | None, label: str | None) -> bool:
    return effective(settings, label).probing


def group_enabled(settings: ProbeSettings | None, label: str | None, group: str) -> bool:
    return effective(settings, label).on(group)


def custom_commands(settings: ProbeSettings | None, vendor: str, label: str | None) -> list[str]:
    """The user's own show commands for one device: the vendor's list, then the device's own (deduplicated,
    each re-validated for ``vendor``).  vendor: 'cisco' | 'juniper' (anything else: none)."""
    if vendor not in VENDORS:
        return []
    ps = settings or ProbeSettings()
    out: list[str] = []
    for c in list(ps.custom.get(vendor, ())) + list(ps.device(label).custom):
        if c not in out and not check_command(vendor, c):
            out.append(c)
    return out


# --------------------------------------------------------------------------------------------- storage
def settings_path() -> Path:
    return Path(os.environ.get("LABDESK_PROBE_SETTINGS", str(config.CONFIG_DIR / "probe-settings.json")))


def from_dict(data) -> ProbeSettings:
    if not isinstance(data, dict):
        return ProbeSettings()
    iv = _intervals_from(data.get("intervals")) or Intervals()
    custom_in = data.get("custom") if isinstance(data.get("custom"), dict) else {}
    custom = {v: _clean_cmds(custom_in.get(v), v) for v in VENDORS if custom_in.get(v)}
    custom = {v: c for v, c in custom.items() if c}
    devices = {}
    devs = data.get("devices") if isinstance(data.get("devices"), dict) else {}
    for label, d in devs.items():
        if not isinstance(d, dict) or not device_key(str(label)):
            continue
        ds = DeviceSettings(bool(d.get("probing", True)), _intervals_from(d.get("intervals")),
                            _clean_groups(d.get("protocols")), _clean_cmds(d.get("custom"), None))
        if not ds.is_default():
            devices[device_key(str(label))] = ds
    off = {g: False for g, on in _clean_groups(data.get("protocols")).items() if not on}   # missing = on
    return ProbeSettings(iv, off, custom, devices)


def to_dict(ps: ProbeSettings) -> dict:
    iv = ps.intervals.clamped()
    out = {"version": VERSION,
           "intervals": {"fast": iv.fast, "slow": iv.slow, "config": iv.config},
           "protocols": {g: bool(ps.protocols.get(g, True)) for g in GROUP_IDS if not GROUPS[g][2]},
           "custom": {v: list(ps.custom.get(v, ())) for v in VENDORS},
           "devices": {}}
    for k, d in sorted(ps.devices.items()):
        if d.is_default():
            continue
        e: dict = {"probing": bool(d.probing)}
        if d.intervals is not None:
            di = d.intervals.clamped()
            e["intervals"] = {"fast": di.fast, "slow": di.slow, "config": di.config}
        if d.protocols:
            e["protocols"] = dict(_clean_groups(d.protocols))
        if d.custom:
            e["custom"] = list(d.custom)
        out["devices"][device_key(k)] = e
    return out


def load(path: Path | None = None) -> ProbeSettings:
    """The saved settings (defaults when the file is missing or unreadable; a hand-edited file is re-validated)."""
    p = Path(path) if path else settings_path()
    try:
        return from_dict(json.loads(p.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return ProbeSettings()


def mtime(path: Path | None = None) -> float | None:
    try:
        return (Path(path) if path else settings_path()).stat().st_mtime_ns / 1e9
    except OSError:
        return None


def save(ps: ProbeSettings, path: Path | None = None) -> Path:
    """Atomic replace (0600 temp file in the same folder, fsync, ``os.replace``)."""
    p = Path(path) if path else settings_path()
    data = to_dict(ps)
    # validate before writing: a bad command must never reach the file
    for v in VENDORS:
        bad = next((c for c in data["custom"][v] if check_command(v, c)), None)
        if bad:
            raise SettingsError(f"{bad[:40]}: {check_command(v, bad)}")
    for k, d in data["devices"].items():
        bad = next((c for c in d.get("custom", []) if check_command(None, c)), None)
        if bad:
            raise SettingsError(f"{k}: {bad[:40]}: {check_command(None, bad)}")
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".probe-settings.")
    try:
        if not plat.IS_WINDOWS:
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        plat.harden_private_file(p)
    except Exception:  # noqa: BLE001
        pass
    return p


def with_device(ps: ProbeSettings, label: str, dev: DeviceSettings | None) -> ProbeSettings:
    """A copy of ``ps`` with ``label``'s overrides replaced (``None`` / all-default removes them)."""
    devices = dict(ps.devices)
    k = device_key(label)
    if dev is None or dev.is_default():
        devices.pop(k, None)
    else:
        devices[k] = dev
    return replace(ps, devices=devices)


__all__ = ["ProbeSettings", "DeviceSettings", "Intervals", "Effective", "GROUPS", "GROUP_IDS", "SettingsError",
           "check_ios", "check_junos", "check_command", "parse_commands", "clamp_intervals", "effective",
           "intervals", "probing_enabled", "group_enabled", "custom_commands", "device_key", "settings_path",
           "load", "save", "mtime", "from_dict", "to_dict", "with_device"]
