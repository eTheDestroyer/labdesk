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
  FRR routers in Docker (no KVM needed; config "frr"):
    frr_create {name, hostname, links:[{port, lport, rport}]}   router ld-<x> + wire ld-<x>-wire: port N = tap geN,
                                          frames <-> UDP lport (published on the Tailscale address) <-> controller:rport
    frr_start / frr_stop / frr_delete / frr_state / frr_config {name}
    frr_console {name}                    vtysh (ssh -t)

Config: /etc/labdesk-agent/agent.json (root-owned): controller_ip, local_ip, pool, images {kind: base volume},
max_vms, max_memory_mb.  Stdlib only.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile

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
    for k in ("controller_ip", "local_ip"):
        if k not in c:
            raise AgentError(f"agent config is missing {k}")
    c.setdefault("pool", "default")
    c.setdefault("images", {})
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
        vms = our_vms() if conf.get("libvirt", True) else []
        frr = conf.get("frr")
        return {"cpus": os.cpu_count(), "mem_total_mb": m.get("MemTotal", 0), "mem_avail_mb": m.get("MemAvailable", 0),
                "kvm": os.path.exists("/dev/kvm"), "kinds": sorted(conf["images"]) + (["frr"] if frr else []),
                "vms": {v: domstate(v) for v in vms}, "max_vms": conf.get("max_vms", 2),
                "routers": ({c: ctr_state(c) for c in our_ctrs()} if frr else {}),
                "udp_ports": frr.get("udp_ports") if frr else None}
    if isinstance(a, str) and a.startswith("frr_"):
        return do_frr(a, req, conf)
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


# ---------------------------------------------------------------- FRR routers in containers (no KVM needed)
# ld-<x>        the router: official FRR image, its own network namespace, UDP ports published on the Tailscale
#               address only, /etc/frr/daemons from the agent
# ld-<x>-wire   companion sharing ld-<x>'s namespace: udp_bridge.py makes the taps ge0.. and moves frames <-> UDP

FRR_DAEMONS = """zebra=yes
bgpd=yes
ospfd=yes
ospf6d=no
ripd=no
ripngd=no
isisd=no
pimd=no
ldpd=no
nhrpd=no
eigrpd=no
babeld=no
sharpd=no
pbrd=no
bfdd=yes
fabricd=no
vrrpd=no
pathd=no
staticd=yes
vtysh_enable=yes
zebra_options="  -A 127.0.0.1 -s 90000000"
bgpd_options="   -A 127.0.0.1"
ospfd_options="  -A 127.0.0.1"
staticd_options="-A 127.0.0.1"
bfdd_options="   -A 127.0.0.1"
"""
BRIDGE_IN = "/opt/labdesk-agent/udp_bridge.py"


def docker(*args: str) -> list[str]:
    return ["docker", *args]


def wire_name(ctr: str) -> str:
    return f"{ctr}-wire"


def our_ctrs() -> list[str]:
    out = run(docker("ps", "-a", "--format", "{{.Names}}", "--filter", "label=labdesk=router"), 20)
    return [c for c in out.split() if VM_RX.match(c)]


def ctr_state(ctr: str, label: str = "router") -> str:
    """'missing', or the container's status - refused when the container is not one the agent made."""
    try:
        out = run(docker("inspect", "-f", '{{.State.Status}} {{index .Config.Labels "labdesk"}}', ctr), 15).split()
    except AgentError:
        return "missing"
    if len(out) < 2 or out[1] != label:
        raise AgentError(f"{ctr} exists but was not created by LabDesk - not touching it")
    return out[0]


def frr_links(req: dict, conf: dict) -> list[tuple[int, int, int]]:
    """[(port, local udp port, remote udp port)] - remote address is always the controller."""
    lo, hi = conf["frr"]["udp_ports"]
    links = req.get("links")
    if not isinstance(links, list) or not 1 <= len(links) <= MAX_NICS:
        raise AgentError(f"links: 1-{MAX_NICS} entries")
    out, seen = [], set()
    for l in links:
        if not isinstance(l, dict):
            raise AgentError("each link is an object")
        port = int_in(l.get("port"), 0, MAX_NICS - 1, "port")
        lport = int_in(l.get("lport"), lo, hi, "lport")
        rport = int_in(l.get("rport"), 1024, 65535, "rport")
        if port in seen or lport in {x[1] for x in out}:
            raise AgentError("duplicate port")
        seen.add(port)
        out.append((port, lport, rport))
    return out


def build_frr_create(conf: dict, ctr: str, hostname: str, links) -> list[str]:
    cmd = docker("create", "--name", ctr, "--hostname", hostname, "--label", "labdesk=router",
                 "--cap-add", "NET_ADMIN", "--cap-add", "NET_RAW", "--cap-add", "SYS_ADMIN",
                 "--restart", "no", "--memory", "512m")
    for _port, lport, _r in links:
        cmd += ["-p", f"{conf['local_ip']}:{lport}:{lport}/udp"]
    return cmd + [conf["frr"]["image"]]


def build_wire_create(conf: dict, ctr: str, links) -> list[str]:
    args = [f"ge{port}:{lport}:{conf['controller_ip']}:{rport}" for port, lport, rport in links]
    return docker("create", "--name", wire_name(ctr), "--label", "labdesk=wire", "--network", f"container:{ctr}",
                  "--cap-add", "NET_ADMIN", "--device", "/dev/net/tun", "--restart", "no", "--memory", "64m",
                  "-v", f"{BRIDGE_IN}:/udp_bridge.py:ro", conf["frr"]["wire_image"], "python3", "/udp_bridge.py",
                  *args)


def do_frr(a: str, req: dict, conf: dict) -> dict:
    if not conf.get("frr"):
        raise AgentError("FRR routers are not enabled on this PC")
    ctr = vm_name(req.get("name"))
    st = ctr_state(ctr)
    if a == "frr_create":
        hostname = req.get("hostname")
        if not isinstance(hostname, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,30}", hostname):
            raise AgentError("hostname: letters, digits, '-'")
        links = frr_links(req, conf)
        if st != "missing":
            raise AgentError(f"{ctr} already exists on this PC")
        if len(our_ctrs()) >= int(conf["frr"].get("max_routers", 4)):
            raise AgentError("this PC already runs its maximum number of LabDesk routers")
        run(build_frr_create(conf, ctr, hostname, links), 120)
        fd, tmp = tempfile.mkstemp(prefix="labdesk-daemons-")      # private, unpredictable name
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(FRR_DAEMONS)
            os.chmod(tmp, 0o644)
            run(docker("cp", tmp, f"{ctr}:/etc/frr/daemons"), 30)
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("service integrated-vtysh-config\n")
            run(docker("cp", tmp, f"{ctr}:/etc/frr/vtysh.conf"), 30)
        finally:
            os.unlink(tmp)
        run(build_wire_create(conf, ctr, links), 60)
        run(docker("start", ctr), 60)
        run(docker("start", wire_name(ctr)), 60)
        return {"name": ctr, "state": ctr_state(ctr), "ports": [f"ge{p}" for p, _l, _r in links]}
    if st == "missing":
        raise AgentError(f"{ctr} does not exist on this PC")
    ctr_state(wire_name(ctr), "wire")                 # refuses a same-named container LabDesk did not make
    if a == "frr_start":
        run(docker("start", ctr), 60)
        run(docker("restart", wire_name(ctr)), 60)   # the wire must re-join the router's (new) namespace
    elif a == "frr_stop":
        run(docker("stop", "-t", "5", wire_name(ctr)), 30)
        run(docker("stop", "-t", "10", ctr), 30)
    elif a == "frr_delete":
        run(docker("rm", "-f", wire_name(ctr)), 30)
        run(docker("rm", "-f", ctr), 30)
        return {"name": ctr, "state": "missing"}
    elif a == "frr_console":
        os.execvp("docker", docker("exec", "-it", ctr, "vtysh"))
    elif a == "frr_config":                         # read-only: the running config, for LabDesk's hover / probe
        return {"name": ctr, "text": run(docker("exec", ctr, "vtysh", "-c", "show running-config"), 30)}
    elif a != "frr_state":
        raise AgentError("unknown action")
    return {"name": ctr, "state": ctr_state(ctr), "wire": ctr_state(wire_name(ctr), "wire")}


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
