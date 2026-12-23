"""The local server that tells a sandboxed CLI which tools Polyglot AI has.

Spoken to here the way the CLI speaks to it: HTTP on the loopback
interface, one JSON-RPC message a request.
"""

import asyncio
import http.client
import json

import pytest

from polyglot_ai.core.ai.tool_listing import ToolListing

_TOOLS = [
    {
        "name": "file_read",
        "description": "Read a file.",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
    }
]


def _where(listing) -> tuple[str, int, str]:
    server = listing.servers["mcpServers"]["app"]
    host, port = listing.url.removeprefix("http://").split("/")[0].split(":")
    return host, int(port), server["headers"]["Authorization"]


async def _send(listing, body, *, token=None, verb="POST", raw=None):
    """One request. Returns (status, parsed body or None)."""
    host, port, right_token = _where(listing)

    def send():
        connection = http.client.HTTPConnection(host, port, timeout=5)
        try:
            data = raw if raw is not None else json.dumps(body).encode()
            headers = {"Authorization": right_token if token is None else token}
            connection.request(verb, "/mcp", body=data, headers=headers)
            answer = connection.getresponse()
            text = answer.read()
            return answer.status, json.loads(text) if text else None
        finally:
            connection.close()

    return await asyncio.to_thread(send)


def _ask(method, request_id=1, **params) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


async def test_it_introduces_itself_and_lists_the_tools_it_was_given():
    async with ToolListing(_TOOLS) as listing:
        hello = await _send(listing, _ask("initialize", protocolVersion="2025-11-25"))
        noted = await _send(listing, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        listed = await _send(listing, _ask("tools/list", 2))

    assert hello[0] == 200 and hello[1]["result"]["protocolVersion"] == "2025-11-25"
    assert hello[1]["result"]["capabilities"] == {"tools": {}}
    assert noted == (202, None)
    assert listed == (200, {"jsonrpc": "2.0", "id": 2, "result": {"tools": _TOOLS}})


async def test_it_runs_nothing():
    async with ToolListing(_TOOLS) as listing:
        status, answer = await _send(
            listing, _ask("tools/call", name="file_read", arguments={"path": "/etc/hostname"})
        )

    assert status == 200
    assert answer["result"] == {
        "content": [{"type": "text", "text": "This tool was not run."}],
        "isError": True,
    }


async def test_it_listens_on_this_computer_only_and_answers_only_its_token():
    async with ToolListing(_TOOLS) as listing:
        host, _port, token = _where(listing)
        assert host == "127.0.0.1"
        assert len(token.removeprefix("Bearer ")) >= 32

        for wrong in ("", "Bearer guess", token.removeprefix("Bearer "), token + "x"):
            assert (await _send(listing, _ask("tools/list"), token=wrong))[0] == 401

    async with ToolListing(_TOOLS) as another:
        # A token of its own each time.
        assert _where(another)[2] != token


async def test_what_it_does_not_do_is_refused_not_ignored():
    async with ToolListing(_TOOLS) as listing:
        unknown = await _send(listing, _ask("server/discover"))
        stream = await _send(listing, None, verb="GET", raw=b"")
        not_json = await _send(listing, None, raw=b"not json")
        not_a_message = await _send(listing, None, raw=b"[1, 2]")
        still_there = await _send(listing, _ask("ping"))

    assert unknown[0] == 200 and unknown[1]["error"]["code"] == -32601
    assert stream[0] == 405
    assert not_json[0] == 400 and not_a_message[0] == 400
    assert still_there == (200, {"jsonrpc": "2.0", "id": 1, "result": {}})


async def test_one_connection_can_ask_more_than_once():
    """The CLI keeps its connection open between requests."""
    async with ToolListing(_TOOLS) as listing:
        host, port, token = _where(listing)

        def ask_twice():
            connection = http.client.HTTPConnection(host, port, timeout=5)
            try:
                answers = []
                for number in (1, 2):
                    connection.request(
                        "POST",
                        "/mcp",
                        body=json.dumps(_ask("ping", number)),
                        headers={"Authorization": token},
                    )
                    answers.append(json.loads(connection.getresponse().read())["id"])
                return answers
            finally:
                connection.close()

        assert await asyncio.to_thread(ask_twice) == [1, 2]


async def test_a_request_far_too_large_is_turned_away_unread():
    async with ToolListing(_TOOLS) as listing:
        host, port, token = _where(listing)
        reader, writer = await asyncio.open_connection(host, port)
        writer.write(
            b"POST /mcp HTTP/1.1\r\nAuthorization: "
            + token.encode()
            + b"\r\nContent-Length: 999999999\r\n\r\n"
        )
        await writer.drain()
        status = await asyncio.wait_for(reader.readline(), 5)
        writer.close()

    assert b" 413 " in status


async def test_it_stops_listening_when_left_even_with_a_connection_open():
    async with ToolListing(_TOOLS) as listing:
        host, port, _token = _where(listing)
        _reader, idle = await asyncio.open_connection(host, port)

    with pytest.raises(OSError):
        await asyncio.open_connection(host, port)
    idle.close()


@pytest.mark.parametrize("cancel", [True, False])
async def test_interrupted_start_releases_bound_listener(monkeypatch, cancel):
    """Warm-up can stop after bind but before the context manager has entered."""
    ready = asyncio.Event()
    start = asyncio.Server.start_serving
    listeners = []

    async def interrupt(server):
        await start(server)
        listeners.extend(server.sockets)
        ready.set()
        if cancel:
            await asyncio.Event().wait()
        raise OSError("startup failed")

    monkeypatch.setattr(asyncio.Server, "start_serving", interrupt)
    listing = ToolListing(_TOOLS)

    async def serve():
        async with listing:
            pytest.fail("the listing should never become available")

    task = asyncio.create_task(serve())
    await asyncio.wait_for(ready.wait(), timeout=5)
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else OSError):
        await task
    assert listeners and all(sock.fileno() == -1 for sock in listeners)
    assert listing._server is None
