"""Share LabDesk by link (host/labdesk-web): offline until the user presses Share.

* ``serve`` - the gate the Cloudflare tunnel points at (127.0.0.1:6081).  Nothing gets through unless sharing
  is on: the share link ``https://<tunnel>/s/<token>`` sets a cookie and opens the web view; every later
  request must carry that cookie.  The gate adds the browser login itself and passes the VNC password in
  the redirect, so people with the link type no password.  A new link or Stop sharing closes every open
  session at once.  Stdlib only (asyncio), runs as the labdesk-web-share user service.
* ``start`` / ``stop`` / ``rotate`` / ``status`` - what the Share button (and ``labdesk-web share``) call:
  just the token file, so sharing is instant.  The tunnel stays connected in the background because a
  fresh Cloudflare quick-tunnel address can take from seconds to half an hour to be published; with no
  token the gate answers 'not shared' to everything, so LabDesk is offline all the same.
* ``check`` - the watchdog (labdesk-web-check.timer): restarts the tunnel for a new address when the
  current one has not answered from the internet for TUNNEL_PATIENCE_S.

    python -m labdesk_app.web_share serve | start | stop | rotate | status | check
"""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

CONF = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "labdesk-web"
TOKEN_FILE = CONF / "share-token"
LISTEN = ("127.0.0.1", 6081)
UPSTREAM = ("127.0.0.1", 6080)
COOKIE = "labdesk_share"
TUNNEL_UNIT = "labdesk-web-tunnel.service"
TUNNEL_PATIENCE_S = 600          # a quick-tunnel address that is still unpublished after this gets replaced
VIEW = "/vnc.html?autoconnect=1&resize=remote&reconnect=1&path=websockify"


# ------------------------------------------------------------------ token + secrets
def read_token(path: Path = TOKEN_FILE) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def write_token(path: Path = TOKEN_FILE) -> str:
    tok = secrets.token_urlsafe(24)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    os.replace(tmp, path)
    return tok


def clear_token(path: Path = TOKEN_FILE) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def web_auth(conf: Path = CONF) -> str:
    try:
        return (conf / "web-auth").read_text().strip()
    except OSError:
        return ""


def vnc_password(conf: Path = CONF) -> str:
    try:
        m = re.search(r"VNC password\s+(\S+)", (conf / "credentials").read_text())
    except OSError:
        return ""
    return m.group(1) if m else ""


# ------------------------------------------------------------------ the gate
def _cookies(headers: list[tuple[str, str]]) -> dict[str, str]:
    out = {}
    for k, v in headers:
        if k.lower() == "cookie":
            for part in v.split(";"):
                if "=" in part:
                    a, b = part.split("=", 1)
                    out[a.strip()] = b.strip()
    return out


def decide(method: str, target: str, headers: list[tuple[str, str]], token: str) -> tuple[str, str]:
    """('enter', '') for the share link, ('pass', '') for a request carrying the cookie, ('deny', why)."""
    if not token:
        return "deny", "not shared"
    if target.split("?", 1)[0] == f"/s/{token}":
        return "enter", ""
    if hmac.compare_digest(_cookies(headers).get(COOKIE, ""), token):
        return "pass", ""
    return "deny", "no valid link"


def _response(status: str, headers: dict[str, str], body: bytes = b"") -> bytes:
    h = {"Content-Length": str(len(body)), "Connection": "close", "Cache-Control": "no-store",
         "Referrer-Policy": "no-referrer", **headers}
    return (f"HTTP/1.1 {status}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h.items()) + "\r\n").encode() + body


_NOT_SHARED = (b"<!doctype html><title>LabDesk</title><body style='font-family:sans-serif;padding:3em'>"
               b"<h2>This LabDesk is not shared right now.</h2><p>Ask for a new link.</p>")


@dataclass(eq=False)                 # identity hash: kept in a set
class _Conn:
    token: str
    writers: tuple


class Gate:
    def __init__(self, token_file: Path = TOKEN_FILE, conf: Path = CONF, upstream=UPSTREAM):
        self.token_file, self.conf, self.upstream = token_file, conf, upstream
        self.live: set[_Conn] = set()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, ConnectionError):
            writer.close()
            return
        lines = head.decode("latin-1").split("\r\n")
        try:
            method, target, version = lines[0].split(" ", 2)
        except ValueError:
            writer.close()
            return
        headers = [tuple(x.split(":", 1)) for x in lines[1:] if ":" in x]
        headers = [(k.strip(), v.strip()) for k, v in headers]
        token = read_token(self.token_file)
        verdict, _why = decide(method, target, headers, token)
        if verdict == "deny":
            writer.write(_response("404 Not Found", {"Content-Type": "text/html"}, _NOT_SHARED))
            await writer.drain()
            writer.close()
            return
        if verdict == "enter":
            pw = vnc_password(self.conf)
            loc = VIEW + (f"&password={urllib.request.quote(pw)}" if pw else "")
            writer.write(_response("302 Found", {
                "Location": loc,
                "Set-Cookie": f"{COOKIE}={token}; Path=/; HttpOnly; Secure; SameSite=Lax"}))
            await writer.drain()
            writer.close()
            return
        upgrade = any(k.lower() == "upgrade" and v.lower() == "websocket" for k, v in headers)
        keep = [(k, v) for k, v in headers if k.lower() not in ("authorization", "cookie", "connection")
                and not (k.lower() == "keep-alive")]
        keep.append(("Authorization", "Basic " + base64.b64encode(web_auth(self.conf).encode()).decode()))
        keep.append(("Connection", "Upgrade" if upgrade else "close"))   # one checked request per connection
        out_head = (f"{method} {target} {version}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in keep)
                    + "\r\n").encode("latin-1")
        try:
            ur, uw = await asyncio.open_connection(*self.upstream)
        except OSError:
            writer.write(_response("502 Bad Gateway", {}, b"LabDesk web view is not running"))
            await writer.drain()
            writer.close()
            return
        uw.write(out_head)
        conn = _Conn(token, (writer, uw))
        self.live.add(conn)
        try:
            await asyncio.gather(self._pipe(reader, uw), self._pipe(ur, writer))
        finally:
            self.live.discard(conn)
            for w in conn.writers:
                w.close()

    @staticmethod
    async def _pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter):
        try:
            while True:
                data = await r.read(65536)
                if not data:
                    break
                w.write(data)
                await w.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            try:
                w.close()
            except Exception:  # noqa: BLE001
                pass

    async def reaper(self, every: float = 2.0):
        """A new link or Stop sharing: close every session opened with the old link."""
        while True:
            await asyncio.sleep(every)
            tok = read_token(self.token_file)
            for c in list(self.live):
                if c.token != tok:
                    for w in c.writers:
                        w.close()
                    self.live.discard(c)


async def _serve(host: str, port: int):
    gate = Gate()
    srv = await asyncio.start_server(gate.handle, host, port, limit=65536)
    asyncio.get_running_loop().create_task(gate.reaper())
    async with srv:
        await srv.serve_forever()


# ------------------------------------------------------------------ control (Share button / CLI)
def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=30)


def tunnel_active() -> bool:
    return _systemctl("is-active", "--quiet", TUNNEL_UNIT).returncode == 0


def tunnel_url() -> str:
    since = _systemctl("show", "-p", "ActiveEnterTimestamp", "--value", TUNNEL_UNIT).stdout.strip()
    try:
        log = subprocess.run(["journalctl", "--user", "-u", TUNNEL_UNIT, "-o", "cat"]
                             + (["--since", since] if since else []),
                             capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
    found = re.findall(r"https://[a-z0-9-]+\.trycloudflare\.com", log)
    return found[-1] if found else ""


def reachable(url: str, timeout: float = 8.0) -> bool:
    """The tunnel answers from the internet (our gate says 404 without a cookie)."""
    try:
        urllib.request.urlopen(url + "/", timeout=timeout)
        return True
    except urllib.error.HTTPError as e:
        return e.code in (404, 302)
    except (OSError, ValueError):
        return False


def _active_since() -> float:
    """Monotonic-free: seconds the tunnel has been up (0 when it is down)."""
    raw = _systemctl("show", "-p", "ActiveEnterTimestampMonotonic", "--value", TUNNEL_UNIT).stdout.strip()
    try:
        started = int(raw) / 1e6
    except ValueError:
        return 0.0
    if not started or not tunnel_active():
        return 0.0
    return max(0.0, time.monotonic() - started)


def status(check: bool = False) -> dict:
    tok = read_token()
    url = tunnel_url() if tunnel_active() else ""
    st = {"sharing": bool(tok), "url": url, "link": f"{url}/s/{tok}" if tok and url else ""}
    if check:
        st["ready"] = bool(url) and reachable(url)
    return st


def start() -> dict:
    if not read_token():
        write_token()
    if not tunnel_active():
        r = _systemctl("start", TUNNEL_UNIT)
        if r.returncode:
            raise RuntimeError(r.stderr.strip() or "could not start the tunnel")
    return status(check=True)


def rotate() -> dict:
    write_token()
    return status(check=True)


def stop() -> dict:
    clear_token()                     # the gate turns everyone away and cuts open sessions within 2 s
    return status()


def check() -> dict:
    """Watchdog: keep an internet address that actually answers."""
    if not tunnel_active():
        _systemctl("start", TUNNEL_UNIT)
        return {"action": "started"}
    url = tunnel_url()
    if url and reachable(url):
        return {"action": "none", "url": url}
    if _active_since() > TUNNEL_PATIENCE_S:
        _systemctl("restart", TUNNEL_UNIT)
        return {"action": "restarted", "stale": url}
    return {"action": "waiting", "url": url}


def wait_link(timeout: float = 1800.0, poll: float = 5.0) -> dict:
    """Block until the share link answers from the internet."""
    end = time.time() + timeout
    st = status()
    while time.time() < end:
        st = status(check=True)
        if not st["sharing"] or st.get("ready"):
            return st
        time.sleep(poll)
    return st


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "serve":
        asyncio.run(_serve(*LISTEN))
        return 0
    fn = {"start": start, "stop": stop, "rotate": rotate, "status": status, "wait": wait_link,
          "check": check}.get(cmd)
    if fn is None:
        print(__doc__.strip().splitlines()[-1].strip())
        return 2
    print(json.dumps(fn(), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
