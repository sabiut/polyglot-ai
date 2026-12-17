"""Shows Polyglot AI's tools to the Claude Code CLI, and runs none of them.

Claude Code learns which tools exist from an MCP server. This is that
server: it lists the tool definitions it was handed in a file, so the
model can ask for one. The request appears in the CLI's output, where
Polyglot AI reads it, stops the CLI and runs the tool itself, with its
own approvals and sandbox.

So a call that does reach this server was not picked up. It is answered
with a failure after a wait, which keeps a CLI that has lost its parent
from waiting for ever. The server itself leaves as soon as the CLI
closes its input.

Started by the CLI as a stand-alone script: standard library only.
"""

from __future__ import annotations

import json
import sys
import threading

SERVER_NAME = "app"
# What Claude Code puts in front of an MCP tool's name.
PREFIX = f"mcp__{SERVER_NAME}__"
PROTOCOL = "2025-06-18"
# Long enough for Polyglot AI to have stopped the CLI many times over.
_UNCLAIMED_AFTER = 60


_NOT_RUN = {"content": [{"type": "text", "text": "This tool was not run."}], "isError": True}
_output = threading.Lock()


def _send(message: dict) -> None:
    with _output:
        try:
            sys.stdout.write(json.dumps(message) + "\n")
            sys.stdout.flush()
        except (OSError, ValueError):
            pass  # the CLI has gone


def _answer(request: dict, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request["id"], "result": result}


def _reply(request: dict, tools: list[dict]) -> dict | None:
    """The answer to one JSON-RPC message, or ``None`` when none is due now."""
    method = request.get("method")
    if "id" not in request:
        return None  # a notification
    if method == "initialize":
        params = request.get("params")
        asked = params.get("protocolVersion") if isinstance(params, dict) else None
        return _answer(
            request,
            {
                "protocolVersion": asked if isinstance(asked, str) else PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": "1"},
            },
        )
    if method == "tools/list":
        return _answer(request, {"tools": tools})
    if method == "ping":
        return _answer(request, {})
    if method == "tools/call":
        # Answered later, off the read loop, so that the CLI closing its
        # input still ends this process at once.
        later = threading.Timer(_UNCLAIMED_AFTER, _send, [_answer(request, _NOT_RUN)])
        later.daemon = True
        later.start()
        return None
    return {
        "jsonrpc": "2.0",
        "id": request["id"],
        "error": {"code": -32601, "message": f"Unknown method: {method}"},
    }


def main(argv: list[str]) -> int:
    with open(argv[1], encoding="utf-8") as handle:
        tools = json.load(handle)
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if not isinstance(request, dict):
            continue
        reply = _reply(request, tools)
        if reply is not None:
            _send(reply)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
