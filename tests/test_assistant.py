"""Assistant panel: Claude Code in LabDesk; every change waits for Apply / Cancel."""
from __future__ import annotations

import io
import json
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from labdesk_app import assistant as A
from labdesk_app import assistant_mcp as M


def test_command_line_keeps_lab_tools_allowed_and_routes_prompts_to_labdesk(tmp_path):
    argv = A.build_argv("claude", tmp_path / "m.json", "sess-1")
    assert argv[:2] == ["claude", "-p"] and "--resume" in argv and argv[argv.index("--resume") + 1] == "sess-1"
    assert argv[argv.index("--permission-prompt-tool") + 1] == "mcp__labdesk__approve"
    allowed = argv[argv.index("--allowedTools") + 1: argv.index("--permission-prompt-tool")]
    assert set(allowed) == {A.PREFIX + n for n in A.LAB_TOOLS} and A.PREFIX + A.APPROVE not in allowed
    assert "--strict-mcp-config" in argv
    cfg = A.mcp_config(tmp_path / "s.sock")["mcpServers"]["labdesk"]
    assert cfg["args"][-1] == str(tmp_path / "s.sock") and "labdesk_app.assistant_mcp" in cfg["args"]


def test_stream_json_becomes_chat_lines():
    lines = [
        {"type": "system", "subtype": "init", "session_id": "S1", "model": "m"},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t0", "name": "ToolSearch", "input": {"query": "x"}},
            {"type": "tool_use", "id": "t1", "name": "mcp__labdesk__device_show",
             "input": {"device": "R4", "commands": ["show ip int br"]}}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Gi0/0 is down."}]}},
        {"type": "result", "subtype": "success", "is_error": False, "session_id": "S1", "result": "Gi0/0 is down."},
    ]
    evs = [e for ln in lines for e in A.parse_line(json.dumps(ln))]
    assert [(e.kind, e.text) for e in evs] == [("session", "S1"), ("tool", "R4: show ip int br"),
                                               ("text", "Gi0/0 is down."), ("done", "")]
    bad = A.parse_line(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True,
                                   "session_id": "S1"}))
    assert [e.kind for e in bad] == ["error", "done"]
    assert A.parse_line("not json") == [] and A.parse_line("") == []


def test_cards_show_exactly_what_will_change():
    t, d = A.change_card("device_configure", {"device": "R4", "lines": ["interface Gi0/0", " no shutdown"],
                                              "why": "bring the uplink up"})
    assert t == "Configure R4" and d.endswith("interface Gi0/0\n no shutdown") and "uplink" in d
    assert "Erases the disk" in A.change_card("node_power", {"device": "R6", "action": "wipe"})[1]
    t, d = A.permission_card("Bash", {"command": "rm -rf build", "description": "clean"})
    assert t == "Run a command on this PC" and "$ rm -rf build" in d
    assert json.loads(A.permission_answer(True, {"command": "x"})) == {"behavior": "allow",
                                                                       "updatedInput": {"command": "x"}}
    assert json.loads(A.permission_answer(False, {}))["behavior"] == "deny"


def _fake_labdesk(path, answer):
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.listen(4)
    seen = []

    def loop():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            req = json.loads(c.makefile().readline())
            seen.append(req)
            c.sendall((json.dumps(answer(req)) + "\n").encode())
            c.close()
    threading.Thread(target=loop, daemon=True).start()
    return srv, seen


def _serve(sock, requests):
    out = io.StringIO()
    old = M.sys.stdout
    M.sys.stdout = out
    try:
        M.serve(str(sock), [json.dumps(r) + "\n" for r in requests])
        time.sleep(0.3)                                    # tools/call answers come from threads
    finally:
        M.sys.stdout = old
    return [json.loads(x) for x in out.getvalue().splitlines()]


def test_bridge_lists_the_tools_and_relays_calls(tmp_path):
    sock = tmp_path / "a.sock"
    srv, seen = _fake_labdesk(sock, lambda r: {"ok": True, "text": f"ran {r['tool']}"})
    try:
        res = _serve(sock, [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "device_show", "arguments": {"device": "R1", "commands": ["show clock"]}}}])
    finally:
        srv.close()
    by_id = {r["id"]: r["result"] for r in res}
    assert by_id[1]["serverInfo"]["name"] == "labdesk"
    assert {t["name"] for t in by_id[2]["tools"]} == {t["name"] for t in A.TOOLS}
    assert by_id[3] == {"content": [{"type": "text", "text": "ran device_show"}], "isError": False}
    assert seen == [{"tool": "device_show", "args": {"device": "R1", "commands": ["show clock"]}}]


def test_bridge_never_lets_a_prompt_through_when_labdesk_is_gone(tmp_path):
    res = _serve(tmp_path / "nobody.sock", [
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
         "params": {"name": "approve", "arguments": {"tool_name": "Bash", "input": {"command": "reboot"}}}},
        {"jsonrpc": "2.0", "id": 8, "method": "tools/call",
         "params": {"name": "lab_topology", "arguments": {}}}])
    by_id = {r["id"]: r["result"] for r in res}
    assert json.loads(by_id[7]["content"][0]["text"])["behavior"] == "deny"
    assert by_id[8]["isError"] and "not reachable" in by_id[8]["content"][0]["text"]


# ------------------------------------------------------------------ the panel (fake window, no Claude)
@pytest.fixture
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.fixture
def panel(qapp, tmp_path, monkeypatch):
    from labdesk_app import config
    from labdesk_app.ui.assistant_panel import AssistantPanel
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(A, "socket_path", lambda: tmp_path / "p.sock")

    class Tele:
        def __init__(self):
            self.calls = []

        def configure(self, key, lines, save=True):
            self.calls.append(("configure", key, lines, save))
            return SimpleNamespace(ok=True, text=f"{len(lines)} line(s) applied, saved (write memory)", data={})

        def run_show_script(self, key, cmds, stay):
            self.calls.append(("show", key, cmds))
            return SimpleNamespace(ok=True, text="1 of 1", data={"outputs": {c: "Gi0/0 up up" for c in cmds}})

    class Runner:
        def submit(self, fn, on_done=None, on_error=None):
            try:
                r = fn()
            except Exception as e:  # noqa: BLE001
                on_error and on_error(e)
            else:
                on_done and on_done(r)

    nodes = [SimpleNamespace(key="cml:r4", label="R4", state="BOOTED", raw={"node_definition": "iosv"},
                             dtype=SimpleNamespace(key="iosv")),
             SimpleNamespace(key="cml:r5", label="R5", state="BOOTED", raw={}, dtype=SimpleNamespace(key="iosv"))]
    links = [SimpleNamespace(key="cml:k", a="cml:r4", b="cml:r5", label_a="Gi0/0", label_b="Gi0/2",
                             state="STARTED", status=SimpleNamespace(kind=SimpleNamespace(value="down"),
                                                                     plain_text="R4 Gi0/0 is shut down"))]
    win = SimpleNamespace(view_data=SimpleNamespace(title="Juniper Lab", lab_state="STARTED", nodes=nodes,
                                                    links=links),
                          ctl=SimpleNamespace(telemetry=Tele()), runner=Runner(), poll=lambda: None,
                          selected_key=lambda: "cml:r4")
    p = AssistantPanel(win)
    p.replies = []
    p.server.reply = lambda conn, ok, text: p.replies.append((conn, ok, text))
    yield p
    p.shutdown()


def test_reading_runs_at_once_and_a_change_waits_for_apply(panel):
    panel._on_request("c1", "lab_topology", {})
    assert panel.replies[-1][1] and "R4 Gi0/0 <-> R5 Gi0/2: CML STARTED; LabDesk shows down (R4 Gi0/0 is shut " \
        "down)" in panel.replies[-1][2] and "Selected device: R4" in panel.replies[-1][2]
    panel._on_request("c2", "device_show", {"device": "r4", "commands": ["show ip int br"]})
    assert panel.replies[-1] == ("c2", True, "1 of 1\n\nr4# show ip int br\nGi0/0 up up")

    tele = panel.win.ctl.telemetry
    panel._on_request("c3", "device_configure", {"device": "R4", "lines": ["conf t", "interface Gi0/0",
                                                                           "no shutdown", "end"]})
    assert len(panel._cards) == 1 and ("configure", "cml:r4", ["interface Gi0/0", "no shutdown"], True) \
        not in tele.calls and panel.replies[-1][0] == "c2"            # nothing sent before Apply
    panel._cards[0].b_apply.click()
    assert tele.calls[-1] == ("configure", "cml:r4", ["interface Gi0/0", "no shutdown"], True)
    assert panel.replies[-1] == ("c3", True, "2 line(s) applied, saved (write memory)")

    panel._on_request("c4", "device_configure", {"device": "R4", "lines": ["shutdown"]})
    panel._cards[0].b_cancel.click()
    assert panel.replies[-1][:2] == ("c4", False) and "Cancel" in panel.replies[-1][2]
    assert tele.calls[-1][2] == ["interface Gi0/0", "no shutdown"]   # the cancelled one never ran


def test_claude_codes_own_prompts_get_the_same_card(panel):
    panel._on_request("c5", "approve", {"tool_name": "Bash", "input": {"command": "git push"}})
    assert panel.replies == [] and len(panel._cards) == 1
    panel._cards[0].b_apply.click()
    assert json.loads(panel.replies[-1][2]) == {"behavior": "allow", "updatedInput": {"command": "git push"}}
    panel._on_request("c6", "device_show", {"device": "R9", "commands": ["show clock"]})
    assert panel.replies[-1][1] is False and "no device called 'R9'" in panel.replies[-1][2]
