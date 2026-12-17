#!/bin/bash
# LabDesk in a browser - per-user part (run as YOU, after: sudo host/labdesk-web/install-packages.sh):
#     host/labdesk-web/install.sh            install / update, enable at boot, start
#     host/labdesk-web/install.sh --remove   stop, disable, remove the units and the labdesk-web command
# One LabDesk runs on a virtual screen (:5); the browser reaches it through noVNC (127.0.0.1:6080, browser
# login + VNC password).  Offline from the internet until Share is pressed (LabDesk toolbar or
# 'labdesk-web share'): then a Cloudflare quick tunnel serves it, and only the share link gets in.
# Passwords: ~/.config/labdesk-web/credentials (created once, mode 0600).  Idempotent.
set -eu
[ "$(id -u)" != 0 ] || { echo "run as your own user, not root" >&2; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd)
APP=$(cd "$HERE/../.." && pwd)
CONF=${XDG_CONFIG_HOME:-$HOME/.config}/labdesk-web
UNITDIR=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
BIN=$HOME/.local/bin
UNITS=$(cd "$HERE/systemd" && ls)

if [ "${1:-}" = "--remove" ]; then
    systemctl --user disable --now labdesk-web.target 2>/dev/null || true
    for u in $UNITS; do systemctl --user stop "$u" 2>/dev/null || true; rm -f "$UNITDIR/$u"; done
    rm -f "$BIN/labdesk-web"
    systemctl --user daemon-reload
    echo "labdesk-web removed (passwords kept in $CONF)"
    exit 0
fi

for c in Xvnc websockify openbox cloudflared; do
    command -v "$c" >/dev/null || { echo "$c missing: run  sudo $HERE/install-packages.sh  first" >&2; exit 1; }
done
[ -e /usr/share/novnc/vnc.html ] || { echo "noVNC missing: run  sudo $HERE/install-packages.sh" >&2; exit 1; }

install -d -m 0700 "$CONF"
if [ ! -e "$CONF/credentials" ]; then
    umask 077
    web=$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)
    vnc=$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 8)     # VNC uses 8 chars at most
    printf 'labdesk:%s\n' "$web" > "$CONF/web-auth"
    printf '%s\n' "$vnc" | tigervncpasswd -f > "$CONF/vncpasswd"
    cat > "$CONF/credentials" <<EOF
LabDesk in a browser
  1. browser login     user: labdesk    password: $web
  2. VNC password      $vnc            (noVNC asks for it after the page opens)
EOF
fi
chmod 0600 "$CONF"/credentials "$CONF"/web-auth "$CONF"/vncpasswd
# openbox: plain config, no desktop menu, one workspace
sed -e 's|<number>4</number>|<number>1</number>|' /etc/xdg/openbox/rc.xml > "$CONF/openbox-rc.xml"

install -d "$UNITDIR" "$BIN"
for u in $UNITS; do
    sed "s|@LABDESK@|$APP|g" "$HERE/systemd/$u" > "$UNITDIR/$u"
done
sed "s|@LABDESK@|$APP|g" "$HERE/bin/labdesk-web" > "$BIN/labdesk-web"
chmod 0755 "$BIN/labdesk-web"
systemctl --user daemon-reload
systemctl --user enable labdesk-web.target >/dev/null
systemctl --user restart labdesk-web.target
echo "labdesk-web installed.  'labdesk-web status' shows the addresses, 'labdesk-web password' the passwords."
