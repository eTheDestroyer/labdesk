"""Factory reset that keeps access: erase a router's configuration but keep what LabDesk needs to reach it.

The user's own action (the dialog makes them type the router's name).  Before anything changes, the router's
configuration is saved to ``config-backups/<lab>-<date>/`` (owner-only files: they hold password hashes).

Cisco IOS (a CML node)
    The new configuration is the hostname + the login lines of the current config (``enable``, ``username``,
    ``aaa``, ``ip domain``, ``ip ssh``, ``service password-encryption``, the ``line con/aux/vty`` blocks).
    The node is stopped, its disk wiped, that text becomes its CML day-0 config, and it boots again: every
    interface, address and routing protocol is gone.

Juniper vJunos (a host VM, SSH)
    ``load factory-default`` in one ``configure exclusive`` session, then the kept lines back:
    ``system host-name``, ``system root-authentication``, ``system login``, ``system services ssh/netconf``,
    the management interface (the one holding the address LabDesk uses), static routes whose next hop is on
    that interface, ``system management-instance`` + ``routing-instances mgmt_junos``, and ``chassis`` (platform
    settings the VM needs).  ``commit check`` before ``commit``; ``rollback 0`` on any error.

Pure helpers here are tested without a router; the sessions live in ``controller`` / ``junos_config``.
"""
from __future__ import annotations

import datetime as _dt
import ipaddress
import os
import re
from pathlib import Path

from . import plat

# --------------------------------------------------------------------- backups


def backups_root() -> Path:
    if plat.IS_WINDOWS:
        return plat.localappdata_dir() / "config-backups"
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return Path(base) / "labdesk" / "config-backups"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "lab").lower()).strip("-") or "lab"


def backup_dir(lab_title: str, root: Path | None = None, today: _dt.date | None = None) -> Path:
    d = (root or backups_root()) / f"{_slug(lab_title)}-{(today or _dt.date.today()).isoformat()}"
    d.mkdir(parents=True, exist_ok=True)
    if not plat.IS_WINDOWS:
        os.chmod(d, 0o700)
        os.chmod(d.parent, 0o700)
    return d


def save_backup(directory: Path, label: str, kind: str, text: str, now: _dt.datetime | None = None) -> Path:
    """``<label>-<kind>-before-reset-HHMMSS.cfg`` (owner-only).  Refuses an empty text: nothing to restore."""
    if not (text or "").strip():
        raise ValueError(f"{label}: the {kind} configuration came back empty - nothing was changed")
    stamp = (now or _dt.datetime.now()).strftime("%H%M%S")
    p = Path(directory) / f"{_slug(label)}-{kind}-before-reset-{stamp}.cfg"
    p.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    plat.harden_private_file(p)
    return p


# --------------------------------------------------------------------- Cisco IOS

_IOS_SKIP = re.compile(r"^(!|Building configuration|Current configuration|version |end\s*$|\s*$)")
_IOS_KEEP = re.compile(r"^(enable (secret|password)\b|username \S|aaa |ip domain[ -](name|lookup)\b|"
                       r"no ip domain[ -]lookup\b|ip ssh |service password-encryption\b|line (con|aux|vty) )")


def ios_keep_access(config_text: str, hostname: str) -> str:
    """The day-0 text for an IOS factory reset that keeps the login (see the module doc)."""
    out = [f"hostname {hostname}"]
    keeping = False
    for raw in (config_text or "").replace("\r", "").split("\n"):
        if raw.startswith(" "):                          # a child line follows its parent's decision
            if keeping:
                out.append(raw.rstrip())
            continue
        keeping = False
        if _IOS_SKIP.match(raw) or raw.startswith("hostname "):
            continue
        if _IOS_KEEP.match(raw):
            keeping = True
            out.append(raw.rstrip())
    out.append("end")
    return "\n".join(out) + "\n"


def ios_login_kept(text: str) -> bool:
    """True when the kept text still has some way in (a user, an enable secret or a line password)."""
    return bool(re.search(r"^(username |enable (secret|password) |\s+password )", text, re.M))


# --------------------------------------------------------------------- Juniper

_JUNOS_KEEP = ("set system host-name ", "set system root-authentication ", "set system login ",
               "set system services ssh", "set system services netconf", "set system management-instance",
               "set routing-instances mgmt_junos ", "set chassis ")
_JUNOS_ADDR = re.compile(r"^set interfaces (\S+) unit (\d+) family inet address (\d+\.\d+\.\d+\.\d+)/(\d+)")
_JUNOS_DHCP = re.compile(r"^set interfaces (\S+) unit \d+ family inet dhcp\b")
_JUNOS_STATIC = re.compile(r"^set routing-options static route \S+ next-hop (\d+\.\d+\.\d+\.\d+)")


def junos_keep_access(display_set: str, mgmt_ip: str, hostname: str, login_user: str
                      ) -> tuple[list[str], str, list[str]]:
    """(kept set lines, management interface, problems).  Any problem = do not reset (LabDesk would be locked out)."""
    lines = [x.strip() for x in (display_set or "").replace("\r", "").split("\n") if x.strip().startswith("set ")]
    problems: list[str] = []
    mgmt_if, mgmt_net = "", None
    for x in lines:
        m = _JUNOS_ADDR.match(x)
        if m and m.group(3) == mgmt_ip:
            mgmt_if = m.group(1)
            mgmt_net = ipaddress.ip_interface(f"{m.group(3)}/{m.group(4)}").network
            break
    if not mgmt_if:                                       # a DHCP management port (vJunos fxp0 by default)
        dhcp = [m.group(1) for m in (_JUNOS_DHCP.match(x) for x in lines) if m]
        mgmt_if = next((i for i in dhcp if i.startswith(("fxp", "em", "re"))), dhcp[0] if len(dhcp) == 1 else "")
    if not mgmt_if:
        problems.append(f"can't tell which interface carries the management address {mgmt_ip or '(unknown)'}: "
                        "resetting could cut LabDesk off")
    keep: list[str] = []
    for x in lines:
        if x.startswith(_JUNOS_KEEP) or (mgmt_if and x.startswith(f"set interfaces {mgmt_if} ")):
            keep.append(x)
            continue
        m = _JUNOS_STATIC.match(x)
        if m and mgmt_net is not None and ipaddress.ip_address(m.group(1)) in mgmt_net:
            keep.append(x)
    if not any(x.startswith("set system host-name ") for x in keep):
        keep.insert(0, f"set system host-name {hostname}")
    if not any(x.startswith("set system root-authentication ") for x in keep):
        problems.append("no root password in the configuration: Junos refuses to commit without one")
    if login_user and login_user != "root" and not any(x.startswith(f"set system login user {login_user} ")
                                                        for x in keep):
        problems.append(f"LabDesk's login user {login_user!r} is not in the configuration")
    if not any(x.startswith("set system services ssh") for x in keep):
        problems.append("SSH is not enabled in the configuration: LabDesk reaches this router over SSH")
    return keep, mgmt_if, problems


def keep_line_ok(line: str) -> bool:
    """Kept lines come from the router's own config; still one statement each (no ; | ` or newline)."""
    return line.startswith("set ") and not re.search(r"[;|`\n]|\$\(", line)


SUMMARY = {
    "cisco": ("Erases every interface, address, route and routing protocol. Kept: hostname, usernames, enable "
              "secret, aaa and the console/vty lines. The router is stopped, its disk is wiped and it boots "
              "again (about 2-3 minutes). Its lab start config in CML is replaced by this minimal one."),
    "juniper": ("Loads the Junos factory default in one commit. Kept: host name, root and user logins, SSH/NETCONF, "
                "the management interface LabDesk uses (with its routes and mgmt instance) and the chassis "
                "settings. Checked with 'commit check' first; anything wrong rolls back and nothing changes."),
}
