"""The 'labdesk' MCP server Claude Code starts over stdio (see assistant.py).

It only relays: tools/list is answered here, every tools/call goes to the running LabDesk over its private
Unix socket (one JSON line each way) and waits - an approval card can take minutes.  Calls are handled in
threads because Claude may call several tools at once.

    python -m labdesk_app.assistant_mcp <socket path>
"""
from __future__ import annotations

import json
import socket
import sys
import threading

from .assistant import APPROVE, TOOLS, permission_answer

PROTOCOL = "2025-06-18"
_out_lock = threading.Lock()


def _send(obj: dict) -> None:
    with _out_lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


def ask_labdesk(sock_path: str, tool: str, args: dict, timeout: float = 3600.0) -> tuple[bool, str]:
    """One request to LabDesk -> (ok, text)."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(sock_path)
            s.sendall((json.dumps({"tool": tool, "args": args}) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
    except OSError as e:
        return False, f"LabDesk is not reachable ({e.strerror or e}). Is LabDesk running?"
    try:
        r = json.loads(buf.decode() or "{}")
    except ValueError:
        return False, "LabDesk sent an unreadable answer"
    return bool(r.get("ok")), str(r.get("text", ""))


def _call(sock_path: str, mid, name: str, args: dict) -> None:
    ok, text = ask_labdesk(sock_path, name, args)
    if name == APPROVE and not ok:                 # LabDesk gone: never let a prompt through by accident
        ok, text = True, permission_answer(False, args.get("input") or {})
    _send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}],
                                                    "isError": not ok}})


def serve(sock_path: str, stdin=None) -> None:
    tools = [{k: t[k] for k in ("name", "description", "inputSchema")} for t in TOOLS]
    for line in stdin or sys.stdin:
        try:
            m = json.loads(line)
        except ValueError:
            continue
        mid, meth = m.get("id"), m.get("method")
        if meth == "initialize":
            ver = (m.get("params") or {}).get("protocolVersion") or PROTOCOL
            _send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": ver, "capabilities": {"tools": {}},
                "serverInfo": {"name": "labdesk", "version": "1"}}})
        elif meth == "tools/list":
            _send({"jsonrpc": "2.0", "id": mid, "result": {"tools": tools}})
        elif meth == "tools/call":
            p = m.get("params") or {}
            threading.Thread(target=_call, args=(sock_path, mid, p.get("name", ""), p.get("arguments") or {}),
                             daemon=True).start()
        elif mid is not None:                       # ping and anything else that wants an answer
            _send({"jsonrpc": "2.0", "id": mid, "result": {}})


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python -m labdesk_app.assistant_mcp <socket>")
    serve(sys.argv[1])
