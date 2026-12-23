"""Lists Polyglot AI's tools to a sandboxed CLI over a local port, and runs none.

Google's Antigravity CLI learns which outside tools exist from an MCP
server. For a chat it runs inside a sandbox with nothing to execute but
itself, so the server can't be a program it starts: it is this one,
inside Polyglot AI, reached over the loopback interface.

It answers what tools there are and nothing more. Asked to run one, it
says the tool was not run. (The CLI is started with every tool action
denied, so it never asks: it refuses the model's request itself, and
Polyglot AI reads that request from the CLI's output.)

Any program on this computer can connect to a loopback port, so each
listing has its own unguessable token and answers nobody without it.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import secrets

logger = logging.getLogger(__name__)

SERVER_NAME = "app"
PROTOCOL = "2025-06-18"
# A request here is a line or two of JSON. Anything bigger is not ours.
_MAX_BODY = 1_000_000
_MAX_HEADERS = 100
_IDLE = 60

_NOT_RUN = {"content": [{"type": "text", "text": "This tool was not run."}], "isError": True}
_REASONS = {
    200: "OK",
    202: "Accepted",
    400: "Bad Request",
    401: "Unauthorized",
    405: "Method Not Allowed",
    413: "Payload Too Large",
}


def reply(request: dict, tools: list[dict]) -> dict | None:
    """The answer to one JSON-RPC message, or ``None`` for a notification."""
    if "id" not in request:
        return None
    method = request.get("method")
    if method == "initialize":
        params = request.get("params")
        asked = params.get("protocolVersion") if isinstance(params, dict) else None
        result: dict = {
            "protocolVersion": asked if isinstance(asked, str) else PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": "1"},
        }
    elif method == "tools/list":
        result = {"tools": tools}
    elif method == "ping":
        result = {}
    elif method == "tools/call":
        result = _NOT_RUN
    else:
        return {
            "jsonrpc": "2.0",
            "id": request["id"],
            "error": {"code": -32601, "message": f"Unknown method: {method}"},
        }
    return {"jsonrpc": "2.0", "id": request["id"], "result": result}


class ToolListing:
    """``async with ToolListing(tools) as listing``: serve them while inside.

    ``listing.servers`` is what goes in the CLI's MCP configuration.
    """

    def __init__(self, tools: list[dict]) -> None:
        self._tools = tools
        self._token = secrets.token_urlsafe(32)
        self._server: asyncio.AbstractServer | None = None
        self._connections: set[asyncio.Task] = set()
        self.url = ""

    @property
    def servers(self) -> dict:
        return {
            "mcpServers": {
                SERVER_NAME: {
                    "serverUrl": self.url,
                    "headers": {"Authorization": f"Bearer {self._token}"},
                    "disabled": False,
                }
            }
        }

    async def __aenter__(self) -> ToolListing:
        # Loopback only, on a port the system picks.
        # Own the bound socket before start_serving yields. Cancelling a
        # warm-up during __aenter__ doesn't trigger __aexit__.
        self._server = await asyncio.start_server(
            self._connected, "127.0.0.1", 0, start_serving=False
        )
        try:
            await self._server.start_serving()
            port = self._server.sockets[0].getsockname()[1]
            self.url = f"http://127.0.0.1:{port}/mcp"
        except BaseException:
            await self._close()
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        await self._close()

    async def _close(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in list(self._connections):
            task.cancel()
        if self._connections:
            await asyncio.gather(*self._connections, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()
            self._server = None

    async def _connected(self, reader, writer) -> None:
        task = asyncio.current_task()
        self._connections.add(task)
        try:
            while await self._serve_one(reader, writer):
                pass
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, ValueError):
            pass  # a client that went away or sent something that isn't HTTP
        except asyncio.LimitOverrunError:
            pass  # a line far longer than any of ours
        finally:
            self._connections.discard(task)
            writer.close()

    async def _serve_one(self, reader, writer) -> bool:
        """Answer one request. False when the connection is finished."""
        line = await asyncio.wait_for(reader.readline(), _IDLE)
        if not line.strip():
            return False
        verb = line.split(b" ", 1)[0].decode("ascii", "replace").upper()
        headers: dict[str, str] = {}
        for _ in range(_MAX_HEADERS):
            line = await asyncio.wait_for(reader.readline(), _IDLE)
            if line in (b"\r\n", b"\n", b""):
                break
            name, _sep, value = line.decode("latin-1").partition(":")
            headers[name.strip().lower()] = value.strip()
        else:
            return False
        length = int(headers.get("content-length") or 0)
        if length < 0 or length > _MAX_BODY:
            await self._send(writer, 413)
            return False
        body = await asyncio.wait_for(reader.readexactly(length), _IDLE) if length else b""

        expected = f"Bearer {self._token}"
        if not hmac.compare_digest(headers.get("authorization", "").encode(), expected.encode()):
            await self._send(writer, 401)
            return False
        if verb != "POST":
            # No event stream to open and no session to end.
            await self._send(writer, 405, extra="Allow: POST\r\n")
            return True
        try:
            request = json.loads(body)
        except ValueError:
            request = None
        if not isinstance(request, dict):
            await self._send(writer, 400)
            return True
        answer = reply(request, self._tools)
        if answer is None:
            await self._send(writer, 202)
        else:
            await self._send(writer, 200, json.dumps(answer).encode())
        return True

    @staticmethod
    async def _send(writer, status: int, body: bytes = b"", extra: str = "") -> None:
        head = f"HTTP/1.1 {status} {_REASONS.get(status, 'Error')}\r\n"
        if body:
            head += "Content-Type: application/json\r\n"
        head += f"Content-Length: {len(body)}\r\n{extra}\r\n"
        writer.write(head.encode("ascii") + body)
        await writer.drain()
