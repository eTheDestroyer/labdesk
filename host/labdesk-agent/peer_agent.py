#!/usr/bin/python3
"""LabDesk peer agent: runs lab VMs on this PC for a LabDesk on another PC ("Runs on: <this PC>").

Installed root-owned in /opt/labdesk-agent/ and reached ONLY as the SSH forced command of the ``labdesk-agent``
account (install.sh).  The controller's request is one JSON object in SSH_ORIGINAL_COMMAND; the answer is one
JSON object on stdout.  Nothing here takes a path, a shell string, XML or an IP from the request:

    info                                  RAM / CPUs / KVM / images / this agent's VMs
    vm_create  {vm, kind, nics}           vJunos from the configured image (overlay disk, NIC 0 = management)
    vm_start / vm_stop / vm_delete {vm}   only VMs named ld-*
    vm_state   {vm}
    mgmt_ip    {vm}                       DHCP lease of NIC 0
    link_up    {vni, vm, nic}             libvirt network labdesk-x<vni> + the VM's data NIC on it + VXLAN to the
                                          controller (ld-net, the one root helper; remote IP from the config file)
    link_down  {vni}
    console    {vm}                       interactive serial console (ssh -t), exec of 'virsh console'

Config: /etc/labdesk-agent/agent.json (root-owned): controller_ip, local_ip, pool, images {kind: base volume},
max_vms, max_memory_mb.  Stdlib only.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

CONF_PATH = os.environ.get("LABDESK_AGENT_CONF", "/etc/labdesk-agent/agent.json")
URI = "qemu:///system"
LD_NET = "/opt/labdesk-agent/ld-net"
VM_RX = re.compile(r"^ld-[a-z0-9][a-z0-9-]{0,23}$")
PROFILES = {"vjunos": {"vcpus": 4, "memory_mb": 5120, "sysinfo": "type=smbios,system.manufacturer=Juniper,"
                                                                  "system.product=VM-VMX,system.family=lab"}}
VNI_MIN, VNI_MAX = 10000, 19999
MAX_NICS = 8


class AgentError(Exception):
    pass


def load_conf(path: str = CONF_PATH) -> dict:
    with open(path, encoding="utf-8") as f:
        c = json.load(f)
    for k in ("controller_ip", "local_ip", "pool", "images"):
        if k not in c:
            raise AgentError(f"agent config is missing {k}")
    return c


def virsh(*args: str) -> list[str]:
    return ["virsh", "-c", URI, *args]


def vm_name(v) -> str:
    if not isinstance(v, str) or not VM_RX.match(v):
        raise AgentError("vm must look like ld-<name> (lower case, digits, '-')")
    return v


def vni_of(v) -> int:
    if not isinstance(v, int) or isinstance(v, bool) or not VNI_MIN <= v <= VNI_MAX:
        raise AgentError(f"vni must be an integer {VNI_MIN}-{VNI_MAX}")
    return v


def net_name(vni: int) -> str:
    return f"labdesk-x{vni_of(vni)}"


def int_in(v, lo: int, hi: int, what: str) -> int:
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise AgentError(f"{what} must be an integer {lo}-{hi}")
    return v


# ---------------------------------------------------------------- command builders (pure, tested)


def base_volume(conf: dict, kind: str) -> str:
    base = conf["images"].get(kind)
    if not base or not re.fullmatch(r"[\w.\-]+\.qcow2", base):
        raise AgentError(f"no {kind} image configured on this PC")
    return base


def build_overlay(conf: dict, vm: str, kind: str, capacity: int) -> list[str]:
    base = base_volume(conf, kind)
    return virsh("vol-create-as", conf["pool"], f"{vm}.qcow2", str(int(capacity)), "--format", "qcow2",
                 "--backing-vol", base, "--backing-vol-format", "qcow2")


def build_install(conf: dict, vm: str, kind: str, nics: int) -> list[str]:
    p = PROFILES[kind]
    cmd = ["virt-install", "--connect", URI, "--name", vm, "--memory", str(p["memory_mb"]),
           "--vcpus", str(p["vcpus"]), "--osinfo", "detect=on,require=off", "--import", "--noautoconsole",
           "--noreboot", "--graphics", "none", "--console", "pty,target_type=serial",
           "--disk", f"vol={conf['pool']}/{vm}.qcow2,bus=virtio,cache=writeback",
           "--network", "network=default,model=virtio", "--cpu", "host-passthrough", "--sysinfo", p["sysinfo"]]
    for _ in range(nics):          # data NICs wait on an empty isolated network until link_up moves them
        cmd += ["--network", f"network={UNUSED_NET},model=virtio"]
    return cmd


UNUSED_NET = "labdesk-unused"       # isolated, nothing else on it: a data NIC with no cable


def isolated_xml(name: str) -> str:
    if not re.fullmatch(r"labdesk-(x\d{5}|unused)", name):
        raise AgentError("bad network name")
    return f"<network>\n  <name>{name}</name>\n  <bridge stp='off' delay='0'/>\n</network>\n"


# ---------------------------------------------------------------- running things


def run(cmd: list[str], timeout: float = 120, input_text: str | None = None) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=input_text)
    except subprocess.TimeoutExpired:
        raise AgentError(f"{cmd[0]} timed out") from None
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip().splitlines()
        raise AgentError(f"{os.path.basename(cmd[0])} failed: {msg[-1] if msg else r.returncode}")
    return r.stdout


def domstate(vm: str) -> str:
    try:
        t = run(virsh("domstate", vm), 10).strip().lower()
    except AgentError as e:
        return "missing" if "failed to get domain" in str(e).lower() or "not found" in str(e).lower() else "unknown"
    return "running" if t.startswith("running") else "stopped" if "shut" in t else t.split("\n")[0]


def our_vms() -> list[str]:
    return [v for v in run(virsh("list", "--all", "--name"), 15).split() if VM_RX.match(v)]


def ensure_net(name: str) -> None:
    try:
        info = run(virsh("net-info", name), 10)
    except AgentError:
        run(virsh("net-define", "/dev/stdin"), 20, isolated_xml(name))
        info = run(virsh("net-info", name), 10)
    if re.search(r"Active:\s+no", info):
        run(virsh("net-start", name), 20)


def meminfo() -> dict:
    out = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            out[k] = int(v.split()[0]) // 1024
    return out


def data_nic_macs(vm: str) -> list[str]:
    """MACs of the VM's NICs in order (NIC 0 = management)."""
    rows = re.findall(r"^\s*\S+\s+network\s+(\S+)\s+\S+\s+(\S+)\s*$", run(virsh("domiflist", vm, "--inactive"), 15),
                      re.M)
    return [mac for _net, mac in rows]


def do(req: dict, conf: dict) -> dict:
    a = req.get("action")
    if a == "info":
        m = meminfo()
        vms = our_vms()
        return {"cpus": os.cpu_count(), "mem_total_mb": m.get("MemTotal", 0), "mem_avail_mb": m.get("MemAvailable", 0),
                "kvm": os.path.exists("/dev/kvm"), "kinds": sorted(conf["images"]),
                "vms": {v: domstate(v) for v in vms}, "max_vms": conf.get("max_vms", 2)}
    if a == "vm_create":
        vm, kind = vm_name(req.get("vm")), req.get("kind")
        if kind not in PROFILES:
            raise AgentError(f"kind must be one of {sorted(PROFILES)}")
        nics = int_in(req.get("nics", 4), 1, MAX_NICS, "nics")
        if domstate(vm) != "missing":
            raise AgentError(f"{vm} already exists on this PC")
        if len(our_vms()) >= int(conf.get("max_vms", 2)):
            raise AgentError("this PC already runs its maximum number of LabDesk VMs")
        need = PROFILES[kind]["memory_mb"]
        if meminfo().get("MemAvailable", 0) < need + int(conf.get("reserve_mb", 2048)):
            raise AgentError(f"not enough free memory on this PC for {kind} ({need} MB + reserve)")
        ensure_net(UNUSED_NET)
        info = run(virsh("vol-info", "--pool", conf["pool"], base_volume(conf, kind), "--bytes"), 15)
        cap = re.search(r"Capacity:\s+(\d+)", info)
        if not cap:
            raise AgentError("can't read the image size")
        run(build_overlay(conf, vm, kind, int(cap.group(1))), 60)
        run(build_install(conf, vm, kind, nics), 180)
        return {"vm": vm, "state": domstate(vm)}
    if a in ("vm_start", "vm_stop", "vm_delete", "vm_state", "mgmt_ip", "console"):
        vm = vm_name(req.get("vm"))
        st = domstate(vm)
        if st == "missing":
            raise AgentError(f"{vm} does not exist on this PC")
        if a == "vm_start":
            if st != "running":
                run(virsh("start", vm), 60)
        elif a == "vm_stop":
            if st == "running":
                run(virsh("destroy", vm), 60)
        elif a == "vm_delete":
            if st == "running":
                run(virsh("destroy", vm), 60)
            run(virsh("undefine", vm, "--remove-all-storage", "--nvram"), 60)
            return {"vm": vm, "state": "missing"}
        elif a == "mgmt_ip":
            for src in ("lease", "arp"):
                try:
                    m = re.search(r"ipv4\s+(\d+\.\d+\.\d+\.\d+)/", run(virsh("domifaddr", vm, "--source", src), 10))
                except AgentError:
                    m = None
                if m:
                    return {"vm": vm, "ip": m.group(1)}
            return {"vm": vm, "ip": None}
        elif a == "console":
            os.execvp("virsh", virsh("console", vm, "--force"))
        return {"vm": vm, "state": domstate(vm)}
    if a == "link_up":
        vni = vni_of(req.get("vni"))
        vm = vm_name(req.get("vm"))
        nic = int_in(req.get("nic"), 1, MAX_NICS, "nic")
        macs = data_nic_macs(vm)
        if nic >= len(macs):
            raise AgentError(f"{vm} has no data NIC {nic}")
        net = net_name(vni)
        ensure_net(net)
        live = ["--live"] if domstate(vm) == "running" else []
        xml = (f"<interface type='network'><mac address='{macs[nic]}'/><source network='{net}'/>"
               f"<model type='virtio'/></interface>")
        run(virsh("update-device", vm, "/dev/stdin", "--config", *live), 30, xml)
        run(["sudo", "-n", LD_NET, "up", str(vni)], 30)
        return {"vni": vni, "network": net, "vm": vm, "nic": nic}
    if a == "link_down":
        vni = vni_of(req.get("vni"))
        run(["sudo", "-n", LD_NET, "down", str(vni)], 30)
        return {"vni": vni}
    raise AgentError("unknown action")


def main() -> int:
    raw = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    try:
        if len(raw) > 4096:
            raise AgentError("request too long")
        req = json.loads(raw)
        if not isinstance(req, dict):
            raise AgentError("request must be a JSON object")
        res = {"ok": True, **do(req, load_conf())}
    except (AgentError, ValueError, OSError) as e:
        res = {"ok": False, "error": str(e)}
    sys.stdout.write(json.dumps(res) + "\n")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
