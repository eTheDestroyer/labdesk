#!/bin/bash
# LabDesk cross-PC routers: install (or --uninstall) one side.  Run with sudo from this directory.
#
#   PC that RUNS the remote VMs (MrGuinness desktop):
#     sudo ./install.sh peer --controller-ip 100.64.0.1 --local-ip 100.64.0.2 \
#                            --pubkey labdesk_ed25519.pub [--image ~/Downloads/vJunos-router-26.2R1.7.qcow2] \
#                            [--pool default] [--max-vms 2] [--frr]
#     --frr: FRR routers in Docker (no KVM / BIOS virtualisation needed), UDP 20000-20099 for their cables
#   PC whose LabDesk CONTROLS the lab (MissGuinness laptop):
#     sudo ./install.sh controller --peer-ip 100.64.0.2 --local-ip 100.64.0.1
#   Either side:  sudo ./install.sh --uninstall
#
# What it does (nothing else):
#   both:  /opt/labdesk-agent/ld-net (root-owned), /etc/labdesk-agent/net.json, a sudoers rule for ld-net only,
#          ufw: UDP 4789 (VXLAN) on tailscale0 from the other PC's Tailscale address only
#   peer:  system user labdesk-agent (libvirt group, no password), its SSH key = the controller's public key with
#          a forced command (peer_agent.py), from= the controller's address, no forwarding; sshd drop-in;
#          ufw: TCP 22 on tailscale0 from the controller only; the vJunos image uploaded into the libvirt pool
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
OPT=/opt/labdesk-agent ETC=/etc/labdesk-agent USER_A=labdesk-agent
SUDOERS=/etc/sudoers.d/labdesk-agent SSHD=/etc/ssh/sshd_config.d/labdesk-agent.conf
die() { echo "install.sh: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run with sudo"
ip4() { [[ "$1" =~ ^100\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$ ]] || die "$2 must be a Tailscale 100.x address"; }
ufw_on() { command -v ufw >/dev/null && ufw status | grep -q '^Status: active'; }

if [ "${1:-}" = "--uninstall" ]; then
  for d in $(ip -br link show type vxlan 2>/dev/null | awk '/^ldvx/{print $1}'); do ip link del "${d%@*}" || true; done
  if ufw_on; then
    ufw status numbered | grep 'labdesk-agent' | sed -E 's/^\[ *([0-9]+)\].*/\1/' | sort -rn | \
      while read -r n; do yes | ufw delete "$n" >/dev/null; done
  fi
  rm -f "$SUDOERS" "$SSHD"; rm -rf "$OPT" "$ETC"
  if id "$USER_A" >/dev/null 2>&1; then userdel -r "$USER_A" 2>/dev/null || userdel "$USER_A"; fi
  systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
  echo "LabDesk agent removed (VMs named ld-* and networks labdesk-x* are left for you to delete in virsh)."
  exit 0
fi

ROLE="${1:-}"; shift || true
CTRL="" PEER="" LOCAL="" PUBKEY="" IMAGE="" POOL=default MAXVMS=2 FRR=0
FRR_IMAGE=quay.io/frrouting/frr:10.2.1 WIRE_IMAGE=python:3.13-alpine UDP_LO=20000 UDP_HI=20099
while [ $# -gt 0 ]; do
  case "$1" in
    --controller-ip) CTRL="$2"; shift 2;; --peer-ip) PEER="$2"; shift 2;; --local-ip) LOCAL="$2"; shift 2;;
    --pubkey) PUBKEY="$2"; shift 2;; --image) IMAGE="$2"; shift 2;; --pool) POOL="$2"; shift 2;;
    --max-vms) MAXVMS="$2"; shift 2;; --frr) FRR=1; shift;; *) die "unknown option $1";;
  esac
done
[[ "$ROLE" =~ ^(peer|controller)$ ]] || die "first argument: peer | controller | --uninstall"
ip4 "$LOCAL" --local-ip
REMOTE="$CTRL"; [ "$ROLE" = controller ] && REMOTE="$PEER"
ip4 "$REMOTE" "$([ "$ROLE" = peer ] && echo --controller-ip || echo --peer-ip)"
[[ "$MAXVMS" =~ ^[1-4]$ ]] || die "--max-vms 1-4"
[[ "$POOL" =~ ^[A-Za-z0-9_.-]+$ ]] || die "bad --pool"
modinfo vxlan >/dev/null 2>&1 || die "the kernel has no vxlan module"
ip link show tailscale0 >/dev/null 2>&1 || die "no tailscale0 interface"

install -d -m 0755 -o root -g root "$OPT" "$ETC"
install -m 0755 -o root -g root "$HERE/ld-net" "$OPT/ld-net"
printf '{"local_ip": "%s", "remote_ip": "%s", "underlay_dev": "tailscale0", "mtu": 1230}\n' "$LOCAL" "$REMOTE" \
  > "$ETC/net.json"; chmod 0644 "$ETC/net.json"

if [ "$ROLE" = controller ]; then
  RUNNER="${SUDO_USER:-}"; [ -n "$RUNNER" ] && [ "$RUNNER" != root ] || die "run with sudo from your own account"
  echo "$RUNNER ALL=(root) NOPASSWD: $OPT/ld-net" > "$SUDOERS.tmp"
else
  [ -f "$PUBKEY" ] || die "--pubkey: the controller's public key file"
  grep -qE '^ssh-ed25519 [A-Za-z0-9+/=]+( .*)?$' "$PUBKEY" || die "--pubkey must be one ssh-ed25519 public key"
  LIBVIRT=false
  if command -v virsh >/dev/null && command -v virt-install >/dev/null; then LIBVIRT=true
  elif [ "$FRR" = 0 ]; then die "install libvirt + virtinst first (or use --frr for Docker routers)"; fi
  if [ "$FRR" = 1 ]; then command -v docker >/dev/null || die "--frr needs Docker"; fi
  [ -x /usr/sbin/sshd ] || die "no SSH server: sudo apt install openssh-server, then run this again"
  [ -e /dev/kvm ] || echo "NOTE: /dev/kvm is missing (virtualisation off in the BIOS?): VMs can't start$([ "$FRR" = 1 ] && echo '; FRR routers still work')."
  install -m 0755 -o root -g root "$HERE/peer_agent.py" "$OPT/peer_agent.py"
  install -m 0644 -o root -g root "$HERE/udp_bridge.py" "$OPT/udp_bridge.py"
  if ! id "$USER_A" >/dev/null 2>&1; then
    useradd --system --create-home --home-dir /var/lib/labdesk-agent --shell /bin/sh "$USER_A"
  fi
  passwd -l "$USER_A" >/dev/null
  [ "$LIBVIRT" = true ] && usermod -aG libvirt "$USER_A"
  if [ "$FRR" = 1 ]; then
    usermod -aG docker "$USER_A"          # the forced command only runs the agent's fixed docker argv
    docker pull -q "$FRR_IMAGE" >/dev/null && docker pull -q "$WIRE_IMAGE" >/dev/null
  fi
  H=/var/lib/labdesk-agent
  install -d -m 0750 -o root -g "$USER_A" "$H/.ssh"          # the account can not change its own key
  printf 'restrict,pty,from="%s",command="%s/peer_agent.py" %s\n' "$CTRL" "$OPT" \
    "$(awk '{print $1" "$2" labdesk-controller"}' "$PUBKEY")" > "$H/.ssh/authorized_keys"
  chown root:"$USER_A" "$H/.ssh/authorized_keys"; chmod 0640 "$H/.ssh/authorized_keys"
  BASE=""
  if [ -n "$IMAGE" ]; then
    [ -f "$IMAGE" ] || die "--image not found"
    BASE="labdesk-base-$(basename "$IMAGE" | tr -c 'A-Za-z0-9._\n-' '_')"
    [[ "$BASE" == *.qcow2 ]] || die "--image must be a .qcow2"
    if ! virsh -c qemu:///system vol-info --pool "$POOL" "$BASE" >/dev/null 2>&1; then
      virsh -c qemu:///system vol-create-as "$POOL" "$BASE" "$(stat -c %s "$IMAGE")" --format qcow2 >/dev/null
      virsh -c qemu:///system vol-upload --pool "$POOL" "$BASE" "$IMAGE"
    fi
  fi
  FRRJ=null
  [ "$FRR" = 1 ] && FRRJ="{\"image\": \"$FRR_IMAGE\", \"wire_image\": \"$WIRE_IMAGE\", \"udp_ports\": [$UDP_LO, $UDP_HI], \"max_routers\": 4}"
  printf '{"controller_ip": "%s", "local_ip": "%s", "pool": "%s", "images": {%s}, "max_vms": %s, "reserve_mb": 2048, "libvirt": %s, "frr": %s}\n' \
    "$CTRL" "$LOCAL" "$POOL" "$([ -n "$BASE" ] && printf '"vjunos": "%s"' "$BASE")" "$MAXVMS" "$LIBVIRT" "$FRRJ" > "$ETC/agent.json"
  python3 -c "import json,sys; json.load(open(sys.argv[1]))" "$ETC/agent.json" || die "agent.json is not valid JSON"
  chmod 0644 "$ETC/agent.json"
  echo "$USER_A ALL=(root) NOPASSWD: $OPT/ld-net" > "$SUDOERS.tmp"
  cat > "$SSHD" <<EOF
Match User $USER_A
    AuthenticationMethods publickey
    PasswordAuthentication no
    AllowTcpForwarding no
    AllowStreamLocalForwarding no
    X11Forwarding no
    PermitTunnel no
    PermitUserRC no
EOF
  sshd -t || { rm -f "$SSHD"; die "sshd rejected the drop-in (removed)"; }
  if grep -qiE '^\s*AllowUsers' /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf 2>/dev/null; then
    echo "NOTE: an AllowUsers line exists in sshd config: add $USER_A to it, or the controller can't log in."
  fi
  systemctl enable --now ssh 2>/dev/null || systemctl enable --now sshd
  systemctl reload ssh 2>/dev/null || systemctl reload sshd
fi
chmod 0440 "$SUDOERS.tmp"
visudo -cf "$SUDOERS.tmp" >/dev/null || { rm -f "$SUDOERS.tmp"; die "sudoers rule rejected"; }
mv "$SUDOERS.tmp" "$SUDOERS"

if ufw_on; then
  ufw allow in on tailscale0 from "$REMOTE" to any port 4789 proto udp comment 'labdesk-agent vxlan' >/dev/null
  [ "$ROLE" = peer ] && ufw allow in on tailscale0 from "$REMOTE" to any port 22 proto tcp \
    comment 'labdesk-agent ssh' >/dev/null
  [ "$ROLE" = peer ] && [ "$FRR" = 1 ] && ufw allow in on tailscale0 from "$REMOTE" to any port "$UDP_LO:$UDP_HI" \
    proto udp comment 'labdesk-agent wires' >/dev/null
  echo "ufw: opened UDP 4789$([ "$ROLE" = peer ] && echo ' and TCP 22') on tailscale0 for $REMOTE only"
else
  echo "NOTE: ufw is not active here: if another firewall runs, allow UDP 4789$([ "$ROLE" = peer ] && \
    echo ' and TCP 22') from $REMOTE on tailscale0."
fi
echo "LabDesk agent installed ($ROLE). Local $LOCAL, other PC $REMOTE."
