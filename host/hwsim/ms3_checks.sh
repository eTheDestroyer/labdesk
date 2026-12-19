#!/bin/bash
# MS-3 phase 1: regulatory behaviour checks on simulated radios (mac80211_hwsim).  Run as root:
#
#     sudo host/hwsim/ms3_checks.sh <results.json> [<owner-user>]
#
# What it does, and undoes on every exit (trap):
#   * loads mac80211_hwsim with a fixed radios=4 (refuses to run when it is already loaded) and
#     unloads it at the end (modprobe -r) - nothing in /etc/modules-load.d, nothing survives a reboot;
#   * tells NetworkManager to leave the simulated interfaces alone (runtime only) and moves the
#     simulated radios into their own network namespace "labdesk-hwsim"; the real Wi-Fi radio is
#     never touched (radios are picked by driver = mac80211_hwsim only);
#   * sets the regulatory domain to IL for the test and puts back the one it found;
#   * runs hostapd / wpa_supplicant only inside that namespace, open test network, no secrets.
#
# Checks (behaviour only - nothing here feeds the planner's green):
#   A  hostapd starts an AP on channel 36 under IL (under the world domain 00 it may not: proves IL is on)
#   B  hostapd refuses channel 144 under IL (5710-5730 MHz crosses the 5725 MHz rule edge)
#   C  asking for 24 dBm on channel 36 does not give more than 23 dBm (IL: 5150-5250 MHz, 23 dBm EIRP)
#   D  a simulated client associates with the AP of A (the harness the roam checks build on)
set -u
OUT=${1:?usage: ms3_checks.sh <results.json> [owner-user]}
OWNER=${2:-}
NS=labdesk-hwsim
RADIOS=4
IW=/usr/sbin/iw
HOSTAPD=/usr/sbin/hostapd
WPAS=/usr/sbin/wpa_supplicant
WORK=$(mktemp -d /tmp/labdesk-hwsim.XXXXXX)
chmod 700 "$WORK"
PIDS=()
LOADED=0
PREV_REG=""
declare -A R

die() { R[error]="$1"; finish; exit 1; }

reg_country() { "$IW" reg get | awk '/^global/{g=1} g && /^country/{sub(":","",$2); print $2; exit}'; }

json() {  # the results as JSON (values are plain words/numbers/short text; quotes escaped)
    local first=1 k v
    printf '{'
    for k in $(printf '%s\n' "${!R[@]}" | sort); do
        v=${R[$k]//\\/\\\\}; v=${v//\"/\\\"}; v=${v//$'\n'/ }
        [ $first = 1 ] || printf ', '
        printf '"%s": "%s"' "$k" "$v"
        first=0
    done
    printf '}\n'
}

finish() {
    trap - EXIT INT TERM
    for p in "${PIDS[@]:-}"; do [ -n "$p" ] && kill "$p" 2>/dev/null; done
    sleep 0.5
    ip netns pids "$NS" 2>/dev/null | xargs -r kill 2>/dev/null
    ip netns del "$NS" 2>/dev/null
    if [ "$LOADED" = 1 ]; then
        for i in 1 2 3 4 5; do modprobe -r mac80211_hwsim 2>/dev/null && break; sleep 1; done
    fi
    # a country element heard by a client makes cfg80211 intersect (country "98"): retry until it is back
    for i in 1 2 3 4 5; do
        [ -z "$PREV_REG" ] || [ "$(reg_country)" = "$PREV_REG" ] && break
        # after an intersection cfg80211 ignores user hints; "reg reload" restores the settings first
        [ $i -ge 2 ] && "$IW" reg reload
        "$IW" reg set "$PREV_REG"; sleep 1
    done
    R[after_module_loaded]=$(lsmod | grep -q '^mac80211_hwsim ' && echo yes || echo no)
    R[after_netns]=$(ip netns list | grep -qw "$NS" && echo present || echo gone)
    R[after_regdomain]=$(reg_country)
    R[after_modules_load_d]=$(grep -rls hwsim /etc/modules-load.d /etc/modprobe.d 2>/dev/null | tr '\n' ' ' || true)
    R[after_real_wifi]=$("$IW" dev 2>/dev/null | awk '/Interface/{print $2}' | tr '\n' ' ')
    rm -rf "$WORK"
    json > "$OUT"
    [ -n "$OWNER" ] && chown "$OWNER" "$OUT"
    chmod 600 "$OUT"
}
trap 'finish' EXIT INT TERM

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; trap - EXIT; exit 2; }
for b in "$IW" "$HOSTAPD" "$WPAS"; do [ -x "$b" ] || die "missing $b"; done
lsmod | grep -q '^mac80211_hwsim ' && { trap - EXIT; echo "mac80211_hwsim is already loaded: not touching it" >&2; exit 3; }
ip netns list | grep -qw "$NS" && { trap - EXIT; echo "namespace $NS exists already" >&2; exit 3; }

PREV_REG=$(reg_country)
[ "$PREV_REG" = 98 ] && die "the regulatory domain is an intersection (98): run 'iw reg reload' first"
R[before_regdomain]=$PREV_REG
R[real_phys]=$(for p in /sys/class/ieee80211/*; do echo -n "$(basename "$p"):$(basename "$(readlink -f "$p/device/driver")") "; done)

modprobe mac80211_hwsim radios=$RADIOS || die "modprobe mac80211_hwsim failed"
LOADED=1
sleep 1
PHYS=(); DEVS=()
for p in /sys/class/ieee80211/*; do
    [ "$(basename "$(readlink -f "$p/device/driver")")" = mac80211_hwsim ] || continue
    PHYS+=("$(basename "$p")")
    for d in "$p"/device/net/*; do [ -e "$d" ] && DEVS+=("$(basename "$d")"); done
done
[ ${#PHYS[@]} = $RADIOS ] || die "expected $RADIOS simulated radios, found ${#PHYS[@]}"
R[hwsim_phys]="${PHYS[*]}"
for d in "${DEVS[@]}"; do nmcli device set "$d" managed no 2>/dev/null; done
ip netns add "$NS" || die "ip netns add failed"
for p in "${PHYS[@]}"; do "$IW" phy "$p" set netns name "$NS" || die "moving $p into $NS failed"; done
nx() { ip netns exec "$NS" "$@"; }
nx ip link set lo up
mapfile -t NSDEVS < <(nx "$IW" dev | awk '/Interface/{print $2}' | sort)
[ ${#NSDEVS[@]} = $RADIOS ] || die "expected $RADIOS interfaces in $NS, found ${#NSDEVS[@]}"
R[ns_devs]="${NSDEVS[*]}"
AP=${NSDEVS[0]}; STA=${NSDEVS[1]}

"$IW" reg set IL
for i in $(seq 1 20); do [ "$(reg_country)" = IL ] && break; sleep 0.25; done
R[test_regdomain]=$(reg_country)
[ "${R[test_regdomain]}" = IL ] || die "regulatory domain did not become IL"

apconf() {  # $1 channel, $2 file
    cat > "$2" <<EOF
interface=$AP
driver=nl80211
ssid=labdesk-hwsim-test
hw_mode=a
channel=$1
country_code=IL
# no country element in the beacons: a client hearing one would make cfg80211 intersect domains
ieee80211d=0
ieee80211n=1
EOF
}

# waits up to $2 s for $3 in log $1; prints yes/no
seen() { for i in $(seq 1 $(( $2 * 4 ))); do grep -q "$3" "$1" && { echo yes; return; }; sleep 0.25; done; echo no; }

# B first (no AP running yet): channel 144
apconf 144 "$WORK/ap144.conf"
timeout 15 ip netns exec "$NS" "$HOSTAPD" "$WORK/ap144.conf" > "$WORK/ap144.log" 2>&1
R[B_ch144_exit]=$?
R[B_ch144_enabled]=$(grep -q AP-ENABLED "$WORK/ap144.log" && echo yes || echo no)
R[B_ch144_reason]=$(grep -iE 'not allowed|disabled|could not|failed|invalid|no.*channel' "$WORK/ap144.log" | head -3 | tr '\n' '|')

# A: channel 36
apconf 36 "$WORK/ap36.conf"
ip netns exec "$NS" "$HOSTAPD" "$WORK/ap36.conf" > "$WORK/ap36.log" 2>&1 &
PIDS+=($!)
R[A_ch36_enabled]=$(seen "$WORK/ap36.log" 15 AP-ENABLED)
R[A_ch36_reason]=$(grep -iE 'not allowed|disabled|could not|failed|invalid' "$WORK/ap36.log" | head -3 | tr '\n' '|')

if [ "${R[A_ch36_enabled]}" = yes ]; then
    # C: transmit power - per interface and per radio; 10 dBm is the control that must change the reading
    APPHY=phy$(nx "$IW" dev "$AP" info | awk '/wiphy/{print $2}')
    txp() { nx "$IW" dev "$AP" info | awk '/txpower/{print $2}'; }
    R[C_txpower_default]=$(txp)
    for lvl in 1000 2400 2000; do
        for how in dev phy; do
            if [ $how = dev ]; then nx "$IW" dev "$AP" set txpower fixed $lvl > "$WORK/tx.log" 2>&1
            else nx "$IW" phy "$APPHY" set txpower fixed $lvl > "$WORK/tx.log" 2>&1; fi
            R[C_${how}_${lvl}_exit]=$?
            R[C_${how}_${lvl}_msg]=$(head -2 "$WORK/tx.log" | tr '\n' '|')
            sleep 1
            R[C_${how}_${lvl}_reads]=$(txp)
        done
    done
    nx "$IW" phy "$APPHY" set txpower auto > /dev/null 2>&1

    # D: a simulated client joins
    printf 'ctrl_interface=%s/wpas\nnetwork={\n ssid="labdesk-hwsim-test"\n key_mgmt=NONE\n scan_freq=5180\n}\n' \
        "$WORK" > "$WORK/sta.conf"
    ip netns exec "$NS" "$WPAS" -i "$STA" -c "$WORK/sta.conf" -D nl80211 > "$WORK/sta.log" 2>&1 &
    PIDS+=($!)
    R[D_client_connected]=$(seen "$WORK/sta.log" 20 CTRL-EVENT-CONNECTED)
    R[D_client_signal]=$(nx "$IW" dev "$STA" link 2>/dev/null | awk '/signal/{print $2}')
fi
R[result]=done
exit 0
