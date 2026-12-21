"""Remote routers: LabDesk talks to the agent on another PC (host/labdesk-agent) - "Runs on: <PC>".

Transport: ``ssh -T labdesk-agent@<Tailscale IP> '<one JSON object>'`` with LabDesk's own key
(~/.ssh/labdesk_ed25519), known hosts only (~/.ssh/labdesk_known_hosts, StrictHostKeyChecking=yes), no agent,
no forwarding.  The agent's key on the other PC is a forced command, so this key can do nothing but the agent's
fixed actions.  A cable between PCs = libvirt network ``labdesk-x<vni>`` on both PCs + VXLAN ``ldvx<vni>``
(``sudo -n /opt/labdesk-agent/ld-net up <vni>``) over Tailscale; the routers on it need MTU <= 1230.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

KEY = Path(os.path.expanduser("~/.ssh/labdesk_ed25519"))
KNOWN = Path(os.path.expanduser("~/.ssh/labdesk_known_hosts"))
AGENT_USER = "labdesk-agent"
LD_NET = "/opt/labdesk-agent/ld-net"
VNI_MIN, VNI_MAX = 10000, 19999
LINK_MTU = 1230
_TS = re.compile(r"^100\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")
_VM = re.compile(r"^ld-[a-z0-9][a-z0-9-]{0,23}$")


class PeerError(RuntimeError):
    pass


@dataclass(frozen=True)
class Peer:
    name: str               # what the "Runs on" menu shows: MrGuinness
    ip: str                 # Tailscale address

    def __post_init__(self):
        if not _TS.match(self.ip) or not all(0 <= int(x) <= 255 for x in _TS.match(self.ip).groups()):
            raise PeerError("a peer is reached on its Tailscale 100.x address only")
        if not re.fullmatch(r"[A-Za-z0-9 _.\-]{1,32}", self.name):
            raise PeerError("bad peer name")


def vm_name(label: str) -> str:
    """LabDesk label -> the VM's name on the peer (ld-<label>)."""
    v = "ld-" + re.sub(r"[^a-z0-9-]+", "-", label.lower()).strip("-")[:24]
    if not _VM.match(v):
        raise PeerError(f"can't make a VM name from {label!r}")
    return v


def ssh_argv(peer: Peer, request: dict, tty: bool = False) -> list[str]:
    body = json.dumps(request, separators=(",", ":"), sort_keys=True)
    if len(body) > 4096:
        raise PeerError("request too long")
    return ["ssh", "-tt" if tty else "-T", "-i", str(KEY), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={KNOWN}", "-o", "ForwardAgent=no",
            "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=8", f"{AGENT_USER}@{peer.ip}",
            body]       # sshd hands this string, unparsed, to the forced command as SSH_ORIGINAL_COMMAND


def parse_reply(stdout: str, stderr: str = "", code: int = 0) -> dict:
    line = next((x for x in reversed((stdout or "").strip().splitlines()) if x.startswith("{")), "")
    try:
        res = json.loads(line) if line else None
    except ValueError:
        res = None
    if not isinstance(res, dict):
        err = (stderr or "").strip().splitlines()
        hint = err[-1] if err else f"exit {code}"
        if "Host key verification failed" in (stderr or "") or "No ED25519 host key" in (stderr or ""):
            hint = "the other PC's SSH host key is not in labdesk_known_hosts (add it once, see the README)"
        elif "Permission denied" in (stderr or ""):
            hint = "the other PC refused LabDesk's key (is the agent installed with this key?)"
        raise PeerError(f"no answer from the agent: {hint}")
    if not res.get("ok"):
        raise PeerError(res.get("error") or "the agent refused")
    return res


def call(peer: Peer, action: str, timeout: float = 240, runner=subprocess.run, **args) -> dict:
    req = {"action": action, **args}
    r = runner(ssh_argv(peer, req), capture_output=True, text=True, timeout=timeout)
    return parse_reply(r.stdout, r.stderr, r.returncode)


def console_argv(peer: Peer, vm: str) -> list[str]:
    """For a terminal tab: the VM's serial console on the peer."""
    if not _VM.match(vm):
        raise PeerError("bad VM name")
    return ssh_argv(peer, {"action": "console", "vm": vm}, tty=True)


def check_vni(vni: int) -> int:
    if not isinstance(vni, int) or not VNI_MIN <= vni <= VNI_MAX:
        raise PeerError(f"vni must be {VNI_MIN}-{VNI_MAX}")
    return vni


def next_vni(used: set[int]) -> int:
    for v in range(VNI_MIN, VNI_MAX + 1):
        if v not in used:
            return v
    raise PeerError("no free cable number")


def local_net_argv(op: str, vni: int) -> list[str]:
    if op not in ("up", "down"):
        raise PeerError("op must be up or down")
    return ["sudo", "-n", LD_NET, op, str(check_vni(vni))]


def local_net(op: str, vni: int, runner=subprocess.run) -> None:
    r = runner(local_net_argv(op, vni), capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "").strip().splitlines()
        if "a password is required" in (r.stderr or ""):
            raise PeerError("this PC's side is not installed (host/labdesk-agent/install.sh controller)")
        raise PeerError(msg[-1] if msg else "ld-net failed")


# ------------------------------------------------------------------ FRR routers on the peer (Docker, no KVM)

def frr_links(cables: list[tuple[int, int, int]]) -> list[dict]:
    """[(router port N -> geN, peer UDP port, this PC's UDP port)] -> the agent's links."""
    out = []
    for port, lport, rport in cables:
        if not (0 <= port <= 7 and 1024 <= lport <= 65535 and 1024 <= rport <= 65535):
            raise PeerError("bad cable ports")
        out.append({"port": port, "lport": lport, "rport": rport})
    return out


def create_frr(peer: Peer, label: str, cables: list[tuple[int, int, int]], runner=subprocess.run) -> dict:
    return call(peer, "frr_create", name=vm_name(label), hostname=re.sub(r"[^A-Za-z0-9-]", "-", label)[:31],
                links=frr_links(cables), runner=runner)


def frr_console_argv(peer: Peer, label: str) -> list[str]:
    return ssh_argv(peer, {"action": "frr_console", "name": vm_name(label)}, tty=True)


def installed_locally() -> bool:
    return Path(LD_NET).exists()
