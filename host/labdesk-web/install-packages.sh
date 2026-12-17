#!/bin/bash
# LabDesk in a browser - system packages (run as root):  sudo host/labdesk-web/install-packages.sh [owner]
#   TigerVNC (Xvnc virtual screen), noVNC + websockify (the browser client), openbox (window manager for the
#   dialogs), cloudflared (Cloudflare's official .deb from GitHub, for the https tunnel), and lingering for
#   <owner> so the web session keeps running after logout / starts at boot.  Idempotent.
set -eu
[ "$(id -u)" = 0 ] || { echo "run as root (sudo $0)" >&2; exit 1; }
OWNER=${1:-${SUDO_USER:-}}
[ -n "$OWNER" ] && id "$OWNER" >/dev/null 2>&1 || { echo "usage: $0 <owner-user>" >&2; exit 1; }

export DEBIAN_FRONTEND=noninteractive
apt-get install -y --no-install-recommends tigervnc-standalone-server tigervnc-tools novnc websockify openbox

if ! command -v cloudflared >/dev/null; then
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    arch=$(dpkg --print-architecture)
    curl -fsSL -o "$tmp/cloudflared.deb" \
        "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$arch.deb"
    apt-get install -y "$tmp/cloudflared.deb"
fi
loginctl enable-linger "$OWNER"
echo "packages ok: $(Xvnc -version 2>&1 | head -n1 | cut -c1-60); $(cloudflared --version 2>&1 | head -n1)"
