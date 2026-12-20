#!/usr/bin/env python3
"""Let LLDP cross one private CML external-connector bridge (e.g. the R5 <-> R6 wire, bridge3).

CML filters its external bridges with nftables ``table bridge cml_protection``: everything that is not IPv4,
ARP or IPv6 is dropped, LLDP included.  This tool adds ONE exception - EtherType 0x88cc (LLDP), only on the
named bridge - tagged with the comment ``labdesk-lldp``.  CML rebuilds the table when its services restart,
so run ``--apply`` again after a CML restart (``--status`` tells whether it is there).

Refused: ``bridge0`` (CML's System Bridge to the host's shared virbr0) and any name that is not ``bridgeN``.
Logs into Cockpit as CML_SYSADMIN_USER (credentials from the env file, never printed), as tools/cockpit_exec.py.

Usage:  cml_lldp_allow.py --status [--bridge bridge3]
        cml_lldp_allow.py --apply  [--bridge bridge3]
        cml_lldp_allow.py --remove [--bridge bridge3]
"""
from __future__ import annotations

import argparse
import base64
import http.cookiejar
import json
import re
import ssl
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from labdesk_app import config  # noqa: E402

TAG = "labdesk-lldp"
TABLE = "bridge cml_protection"
CHAIN = "protected_iponly"


def bridge_name(name: str) -> str:
    if not re.fullmatch(r"bridge[1-9][0-9]*", name):
        raise SystemExit(f"refused: {name!r} (only bridge1, bridge2, ... - never bridge0, the shared System Bridge)")
    return name


def scripts(bridge: str) -> dict[str, str]:
    rule = f'meta obrname "{bridge}" ether type 0x88cc counter accept comment "{TAG}-{bridge}"'
    find = f"nft -a list chain {TABLE} {CHAIN} | grep -F 'comment \"{TAG}-{bridge}\"'"
    return {
        "status": f"{find} || echo 'no {TAG} rule for {bridge}'",
        "apply": f"{find} >/dev/null && echo 'already there' || nft insert rule {TABLE} {CHAIN} {rule}; {find}",
        "remove": (f"for h in $({find} | sed -n 's/.*# handle \\([0-9]*\\)$/\\1/p'); do "
                   f"nft delete rule {TABLE} {CHAIN} handle $h; done; echo removed"),
    }


def cockpit_sh(script: str, timeout: float = 60) -> tuple[int | None, str]:
    import websocket
    env = config.load_env_file()
    user, pw = env["CML_SYSADMIN_USER"], env["CML_SYSADMIN_PASS"]
    host = config.CML_HOST
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()),
                                     urllib.request.HTTPCookieProcessor(jar))
    auth = base64.b64encode(f"{user}:{pw}".encode()).decode()
    op.open(urllib.request.Request(f"https://{host}:9090/cockpit/login",
                                   headers={"Authorization": "Basic " + auth}), timeout=15)
    ws = websocket.create_connection(f"wss://{host}:9090/cockpit/socket",
                                     cookie="; ".join(f"{c.name}={c.value}" for c in jar),
                                     sslopt={"cert_reqs": ssl.CERT_NONE, "check_hostname": False},
                                     header=[f"Origin: https://{host}:9090"], subprotocols=["cockpit1"],
                                     timeout=timeout)
    ws.send("\n" + json.dumps({"command": "init", "version": 1, "host": "localhost"}))
    ws.send("\n" + json.dumps({"command": "open", "channel": "c1", "payload": "stream",
                               "spawn": ["/usr/bin/sudo", "-S", "-p", "", "/bin/sh", "-c", script], "err": "out"}))
    ws.send("c1\n" + pw + "\n")
    ws.send("\n" + json.dumps({"command": "done", "channel": "c1"}))
    out, status = [], None
    while True:
        msg = ws.recv()
        msg = msg.decode("utf-8", "replace") if isinstance(msg, bytes) else msg
        chan, _, body = msg.partition("\n")
        if chan == "c1":
            out.append(body)
        elif chan == "":
            c = json.loads(body)
            if c.get("command") == "close" and c.get("channel") == "c1":
                status = c.get("exit-status")
                break
            if c.get("command") == "ping":
                ws.send("\n" + json.dumps({"command": "pong"}))
    ws.close()
    return status, "".join(out).replace(pw, "***")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    g = ap.add_mutually_exclusive_group(required=True)
    for a in ("status", "apply", "remove"):
        g.add_argument(f"--{a}", action="store_true")
    ap.add_argument("--bridge", default="bridge3")
    args = ap.parse_args(argv)
    action = next(a for a in ("status", "apply", "remove") if getattr(args, a))
    status, out = cockpit_sh(scripts(bridge_name(args.bridge))[action])
    print(out.strip())
    return 0 if status == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
