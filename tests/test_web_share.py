"""Share by link: offline unless shared; only the current link gets in; a new link cuts the old sessions."""
from __future__ import annotations

import asyncio
import base64

from labdesk_app import web_share as WS


def test_only_the_current_link_or_its_cookie_gets_in():
    assert WS.decide("GET", "/vnc.html", [], "") == ("deny", "not shared")
    assert WS.decide("GET", "/s/abc", [], "")[0] == "deny"
    assert WS.decide("GET", "/s/abc", [], "abc") == ("enter", "")
    assert WS.decide("GET", "/s/abc?x=1", [], "abc") == ("enter", "")
    assert WS.decide("GET", "/s/abcd", [], "abc")[0] == "deny"
    assert WS.decide("GET", "/vnc.html", [("Cookie", "a=1; labdesk_share=abc")], "abc") == ("pass", "")
    assert WS.decide("GET", "/vnc.html", [("Cookie", "labdesk_share=old")], "abc")[0] == "deny"
    assert WS.decide("GET", "/vnc.html", [("Authorization", "Basic eA==")], "abc")[0] == "deny"


def test_token_file_is_private_and_new_each_time(tmp_path):
    f = tmp_path / "share-token"
    a = WS.write_token(f)
    b = WS.write_token(f)
    assert a != b and len(b) >= 30 and WS.read_token(f) == b and (f.stat().st_mode & 0o777) == 0o600
    WS.clear_token(f)
    assert WS.read_token(f) == "" and not f.exists()
    WS.clear_token(f)                                        # already gone: fine


def _conf(tmp_path):
    (tmp_path / "web-auth").write_text("labdesk:s3cret\n")
    (tmp_path / "credentials").write_text("LabDesk in a browser\n  2. VNC password      Ab12Cd34   (noVNC)\n")
    return tmp_path


async def _request(port, raw: bytes, read_all=True):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(raw)
    await w.drain()
    data = await asyncio.wait_for(r.read(65536) if not read_all else r.read(), 5)
    w.close()
    return data.decode("latin-1")


def test_gate_end_to_end(tmp_path):
    conf = _conf(tmp_path)
    tok_file = tmp_path / "share-token"
    seen = []

    async def upstream(reader, writer):                     # stands in for websockify: echoes what it got
        head = await reader.readuntil(b"\r\n\r\n")
        seen.append(head.decode())
        if b"Upgrade: websocket" in head:
            writer.write(b"HTTP/1.1 101 Switching Protocols\r\n\r\nRFB 003.008\n")
            await writer.drain()
            await asyncio.sleep(10)                          # a live VNC session
        else:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        writer.close()

    async def run():
        up = await asyncio.start_server(upstream, "127.0.0.1", 0)
        gate = WS.Gate(tok_file, conf, ("127.0.0.1", up.sockets[0].getsockname()[1]))
        srv = await asyncio.start_server(gate.handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        reaper = asyncio.get_running_loop().create_task(gate.reaper(0.1))

        r = await _request(port, b"GET /vnc.html HTTP/1.1\r\nHost: x\r\n\r\n")
        assert r.startswith("HTTP/1.1 404") and "not shared" in r and not seen          # offline

        tok = WS.write_token(tok_file)
        r = await _request(port, f"GET /s/{tok} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        assert r.startswith("HTTP/1.1 302")
        assert f"Set-Cookie: labdesk_share={tok}; Path=/; HttpOnly; Secure" in r
        assert "Location: /vnc.html?autoconnect=1" in r and "password=Ab12Cd34" in r and not seen

        r = await _request(port, b"GET /vnc.html HTTP/1.1\r\nHost: x\r\nAuthorization: Basic Zm9vOmJhcg==\r\n\r\n")
        assert r.startswith("HTTP/1.1 404") and not seen                                   # no cookie: no entry

        r = await _request(port, f"GET /vnc.html HTTP/1.1\r\nHost: x\r\nCookie: labdesk_share={tok}\r\n"
                                 "Connection: keep-alive\r\n\r\n".encode())
        assert r.endswith("ok") and len(seen) == 1
        auth = base64.b64encode(b"labdesk:s3cret").decode()
        assert f"Authorization: Basic {auth}" in seen[0] and "Connection: close" in seen[0]
        assert "labdesk_share" not in seen[0]                                              # cookie not forwarded

        # a live session is cut off as soon as a new link is made
        rd, wr = await asyncio.open_connection("127.0.0.1", port)
        wr.write(f"GET /websockify HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                 f"Cookie: labdesk_share={tok}\r\n\r\n".encode())
        await wr.drain()
        first = await asyncio.wait_for(rd.read(200), 5)
        assert b"101 Switching" in first and "Connection: Upgrade" in seen[-1]
        WS.write_token(tok_file)
        rest = await asyncio.wait_for(rd.read(), 3)          # EOF: the gate closed it
        assert rest in (b"", b"RFB 003.008\n")
        wr.close()

        WS.clear_token(tok_file)
        r = await _request(port, f"GET /vnc.html HTTP/1.1\r\nHost: x\r\nCookie: labdesk_share={tok}\r\n\r\n".encode())
        assert r.startswith("HTTP/1.1 404")                                                # stopped: offline
        reaper.cancel()
        srv.close()
        up.close()

    asyncio.run(run())
