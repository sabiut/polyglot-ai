"""The server that lists Polyglot AI's tools to the Claude Code CLI.

Run here the way the CLI runs it: as its own process, spoken to in
JSON-RPC lines.
"""

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from polyglot_ai.core.ai import claude_tool_bridge as bridge

_TOOLS = [
    {
        "name": "file_read",
        "description": "Read a file.",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
    }
]


@pytest.fixture
def server(tmp_path):
    tools = tmp_path / "tools.json"
    tools.write_text(json.dumps(_TOOLS))
    with subprocess.Popen(
        [sys.executable, "-I", "-S", str(Path(bridge.__file__)), str(tools)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            yield process
        finally:
            process.kill()


def _ask(process, request_id, method, **params) -> dict:
    process.stdin.write(
        json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}) + "\n"
    )
    process.stdin.flush()
    return json.loads(process.stdout.readline())


def test_it_introduces_itself_and_lists_the_tools_it_was_given(server):
    hello = _ask(server, 1, "initialize", protocolVersion="2025-03-26")
    server.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
    listed = _ask(server, 2, "tools/list")

    assert hello["result"]["protocolVersion"] == "2025-03-26"
    assert hello["result"]["capabilities"] == {"tools": {}}
    assert listed == {"jsonrpc": "2.0", "id": 2, "result": {"tools": _TOOLS}}


def test_what_it_does_not_know_is_refused_not_ignored(server):
    assert _ask(server, 1, "ping")["result"] == {}
    assert _ask(server, 2, "resources/list")["error"]["code"] == -32601


def test_a_call_is_not_run_and_the_server_leaves_when_the_cli_does(server):
    """The app stops the CLI on a tool request; nothing must be left waiting."""
    request = {"jsonrpc": "2.0", "id": 7, "method": "tools/call"}
    request["params"] = {"name": "file_read", "arguments": {"path": "/etc/hostname"}}
    server.stdin.write(json.dumps(request) + "\n")
    server.stdin.flush()

    # Still listening while that call waits for an answer...
    assert _ask(server, 8, "ping")["id"] == 8
    # ...and gone as soon as its input closes.
    started = time.monotonic()
    server.stdin.close()
    assert server.wait(timeout=5) == 0
    assert time.monotonic() - started < 5


def test_a_call_nobody_picked_up_is_answered_as_not_run(monkeypatch):
    monkeypatch.setattr(bridge, "_UNCLAIMED_AFTER", 0.01)
    answered = threading.Event()
    sent = []
    monkeypatch.setattr(bridge, "_send", lambda message: (sent.append(message), answered.set()))

    request = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "file_read"}}
    assert bridge._reply(request, _TOOLS) is None

    assert answered.wait(timeout=5)
    assert sent == [
        {
            "jsonrpc": "2.0",
            "id": 3,
            "result": {
                "content": [{"type": "text", "text": "This tool was not run."}],
                "isError": True,
            },
        }
    ]


def test_it_needs_nothing_but_the_standard_library():
    """It is started with ``-I -S``: no site-packages, no app on the path."""
    import ast

    tree = ast.parse(Path(bridge.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"__future__", "json", "sys", "threading"}
