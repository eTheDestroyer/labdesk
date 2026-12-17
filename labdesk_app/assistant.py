"""LabDesk assistant: Claude Code in a side panel that can read and configure the open lab.

How it fits together (Linux):

* The panel (ui/assistant_panel.py) runs ``claude -p <message> --output-format stream-json`` in the LabDesk
  folder, one process per message; ``--resume <session>`` keeps the conversation.  It uses the user's own
  Claude Code login - no API key in LabDesk.
* Claude reaches the lab through LabDesk's own MCP server ("labdesk", assistant_mcp.py), which Claude Code
  starts over stdio.  That bridge forwards every tool call to the running LabDesk over a private Unix
  socket, so commands go through LabDesk's console engine (no second ssh session fighting the probes).
* Every change waits for the user: a lab change (config push, start/stop/wipe, cabling) shows an
  Apply / Cancel card in the panel before it runs, and so does anything Claude Code itself wants to do that
  is not read-only (a shell command, a file edit): Claude Code routes those permission prompts to the
  bridge's ``approve`` tool (``--permission-prompt-tool``), which shows the same card.

This module is pure (no Qt): tool definitions, the command line, the stream parser, the card texts.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

SERVER = "labdesk"
PREFIX = f"mcp__{SERVER}__"
APPROVE = "approve"

_DEV = {"type": "string", "description": "Device label as shown on the LabDesk map, e.g. R4 or SW1"}

TOOLS: list[dict] = [
    {"name": "lab_topology", "change": False,
     "description": "The open lab: every device (label, type, state) and every cable (ends, interfaces, CML "
                    "state and the link colour LabDesk shows with its reason). Also says which device the "
                    "user has selected. Call this first.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "device_show", "change": False,
     "description": "Run read-only commands on a device's console through LabDesk and return their output. "
                    "Only show / ping / traceroute commands are accepted (IOS syntax, e.g. 'show ip int br').",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["device", "commands"],
                     "properties": {"device": _DEV,
                                    "commands": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                                                 "maxItems": 20}}}},
    {"name": "device_running_config", "change": False,
     "description": "The device's current 'show running-config'.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["device"],
                     "properties": {"device": _DEV}}},
    {"name": "device_configure", "change": True,
     "description": "Type configuration lines in 'configure terminal' on the device (do not include "
                    "'configure terminal' or 'end'), then 'write memory' unless save is false. The user "
                    "approves the exact lines in LabDesk first. Returns what IOS accepted or rejected.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["device", "lines"],
                     "properties": {"device": _DEV,
                                    "lines": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                                              "maxItems": 200},
                                    "save": {"type": "boolean", "default": True},
                                    "why": {"type": "string",
                                            "description": "One short sentence for the approval card"}}}},
    {"name": "node_power", "change": True,
     "description": "Start, stop or wipe (erase the disk; the startup config re-applies on next start) a "
                    "device. The user approves it in LabDesk first.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["device", "action"],
                     "properties": {"device": _DEV,
                                    "action": {"type": "string", "enum": ["start", "stop", "wipe"]},
                                    "why": {"type": "string"}}}},
    {"name": "link_add", "change": True,
     "description": "Cable two devices together (LabDesk picks the next free interface on each and plugs it "
                    "in live). The user approves it in LabDesk first.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["device_a", "device_b"],
                     "properties": {"device_a": _DEV, "device_b": _DEV, "why": {"type": "string"}}}},
    {"name": "link_remove", "change": True,
     "description": "Remove the cable between two devices (the first one if there are several). The user "
                    "approves it in LabDesk first.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["device_a", "device_b"],
                     "properties": {"device_a": _DEV, "device_b": _DEV, "why": {"type": "string"}}}},
    {"name": APPROVE, "change": False,
     "description": "Internal: LabDesk's Apply / Cancel card for Claude Code's own permission prompts.",
     "inputSchema": {"type": "object", "required": ["tool_name", "input"],
                     "properties": {"tool_name": {"type": "string"}, "input": {"type": "object"},
                                    "tool_use_id": {"type": "string"}}}},
]
BY_NAME = {t["name"]: t for t in TOOLS}
CHANGE_TOOLS = {t["name"] for t in TOOLS if t["change"]}
LAB_TOOLS = [t["name"] for t in TOOLS if t["name"] != APPROVE]

SYSTEM_PROMPT = """\
You are the assistant inside LabDesk, a desktop app for a Cisco CML network lab. The user talks to you in a \
small side panel: keep replies short, plain and practical (a few lines; IOS commands in code blocks).

Work on the lab only through the mcp__labdesk__ tools. They go through LabDesk's own console engine, so do \
not open ssh / console sessions to the devices yourself and do not call the CML API directly. Start with \
lab_topology when you need the picture. Use device_show to check before and after you change something.

Every change (device_configure, node_power, link_add, link_remove, and any shell command or file edit) shows \
an Apply / Cancel card to the user and waits. Give each change a short 'why'. Batch the lines of one \
change into one device_configure call. If the user cancels, do not try another way - ask what they want.

Your working directory is LabDesk's source code. Change LabDesk itself only when the user asks for that."""


def claude_exe() -> str | None:
    """The Claude Code CLI: on PATH, else the default user install (systemd user services have a short PATH)."""
    found = shutil.which("claude")
    if found:
        return found
    for p in (Path.home() / ".local/bin/claude", Path.home() / ".claude/local/claude"):
        if p.exists():
            return str(p)
    return None


def socket_path() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return Path(base) / f"labdesk-assistant-{os.getuid()}-{os.getpid()}.sock"   # one per LabDesk process


def app_root() -> Path:
    return Path(__file__).resolve().parent.parent


def mcp_config(sock: Path) -> dict:
    return {"mcpServers": {SERVER: {
        "command": sys.executable,
        "args": ["-m", "labdesk_app.assistant_mcp", str(sock)],
        "env": {"PYTHONPATH": str(app_root())},
    }}}


def build_argv(exe: str, mcp_json: Path, session_id: str | None = None, model: str | None = None) -> list[str]:
    """The message itself goes in on stdin (a message starting with '-' is never taken for an option)."""
    argv = [exe, "-p",
            "--output-format", "stream-json", "--verbose",
            "--mcp-config", str(mcp_json), "--strict-mcp-config",
            "--allowedTools", *[PREFIX + n for n in LAB_TOOLS],
            "--permission-prompt-tool", PREFIX + APPROVE,
            "--append-system-prompt", SYSTEM_PROMPT]
    if session_id:
        argv += ["--resume", session_id]
    if model:
        argv += ["--model", model]
    return argv


def context_line(lab_title: str | None, selected: str | None) -> str:
    bits = [f"lab '{lab_title}'" if lab_title else "no lab open"]
    if selected:
        bits.append(f"selected device {selected}")
    return f"[LabDesk: {', '.join(bits)}]"


# ------------------------------------------------------------------ stream-json events
@dataclass
class Event:
    kind: str                       # session | text | tool | tool_result | done | error
    text: str = ""
    data: dict = field(default_factory=dict)


def parse_line(line: str) -> list[Event]:
    """One stream-json line of ``claude -p --output-format stream-json --verbose`` -> panel events."""
    line = line.strip()
    if not line:
        return []
    try:
        o = json.loads(line)
    except ValueError:
        return []
    t = o.get("type")
    out: list[Event] = []
    if t == "system" and o.get("subtype") == "init":
        out.append(Event("session", o.get("session_id", ""), {"model": o.get("model", "")}))
    elif t == "assistant":
        for b in (o.get("message") or {}).get("content") or []:
            if b.get("type") == "text" and b.get("text", "").strip():
                out.append(Event("text", b["text"]))
            elif b.get("type") == "tool_use":
                d = tool_line(b.get("name", ""), b.get("input") or {})
                if d:
                    out.append(Event("tool", d, {"name": b.get("name"), "id": b.get("id")}))
    elif t == "result":
        sid = o.get("session_id", "")
        if o.get("is_error") or o.get("subtype") not in ("success", None):
            out.append(Event("error", o.get("result") or o.get("subtype") or "Claude stopped with an error",
                             {"session": sid}))
        out.append(Event("done", "", {"session": sid, "cost": o.get("total_cost_usd")}))
    return out


def _short(s: str, n: int = 90) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def tool_line(name: str, inp: dict) -> str:
    """The muted 'what Claude is doing' line under its messages ('' = not worth showing)."""
    if name.startswith(PREFIX):
        n = name[len(PREFIX):]
        dev = inp.get("device", "")
        if n == "lab_topology":
            return "looks at the lab"
        if n == "device_show":
            return f"{dev}: " + _short("; ".join(inp.get("commands") or []))
        if n == "device_running_config":
            return f"{dev}: show running-config"
        if n == "device_configure":
            return f"{dev}: configure ({len(inp.get('lines') or [])} lines)"
        if n == "node_power":
            return f"{inp.get('action', '?')} {dev}"
        if n in ("link_add", "link_remove"):
            return f"{'cable' if n == 'link_add' else 'remove cable'} {inp.get('device_a')} - {inp.get('device_b')}"
        return ""
    if name in ("ToolSearch", "TodoWrite"):
        return ""
    if name == "Bash":
        return "$ " + _short(inp.get("command", ""))
    if name in ("Read", "Write", "Edit"):
        p = inp.get("file_path", "")
        return f"{name.lower()}s {Path(p).name or p}"
    if name in ("Grep", "Glob"):
        return f"searches {_short(inp.get('pattern', ''), 50)}"
    return name


# ------------------------------------------------------------------ approval cards
def change_card(tool: str, args: dict) -> tuple[str, str]:
    """(title, detail) of the Apply / Cancel card for a lab change."""
    why = (args.get("why") or "").strip()
    if tool == "device_configure":
        lines = args.get("lines") or []
        save = args.get("save", True)
        return (f"Configure {args.get('device')}" + ("" if save else " (not saved)"),
                (why + "\n\n" if why else "") + "\n".join(lines))
    if tool == "node_power":
        act = args.get("action", "?")
        extra = {"wipe": "Erases the disk: unsaved config is lost, the startup config re-applies.",
                 "stop": "The device powers off; its links go down."}.get(act, "")
        return f"{act.capitalize()} {args.get('device')}", "\n".join(x for x in (why, extra) if x)
    if tool == "link_add":
        return f"Cable {args.get('device_a')} to {args.get('device_b')}", why
    if tool == "link_remove":
        return f"Remove the cable {args.get('device_a')} - {args.get('device_b')}", why
    return tool, json.dumps(args, indent=1)


def permission_card(tool_name: str, inp: dict) -> tuple[str, str]:
    """(title, detail) for one of Claude Code's own permission prompts (shell command, file edit...)."""
    if tool_name == "Bash":
        return "Run a command on this PC", (inp.get("description", "") + "\n\n$ " + inp.get("command", "")).strip()
    if tool_name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        p = inp.get("file_path") or inp.get("notebook_path") or ""
        body = inp.get("content") or inp.get("new_string") or ""
        return f"{'Write' if tool_name == 'Write' else 'Edit'} {p}", _short(body, 600)
    if tool_name in ("WebFetch", "WebSearch"):
        return f"{tool_name}", inp.get("url") or inp.get("query") or ""
    return f"Claude wants to use {tool_name}", json.dumps(inp, indent=1)[:600]


def permission_answer(allow: bool, inp: dict) -> str:
    if allow:
        return json.dumps({"behavior": "allow", "updatedInput": inp})
    return json.dumps({"behavior": "deny", "message": "The user pressed Cancel in LabDesk. Do not try another way; "
                                                       "ask them what they want instead."})
