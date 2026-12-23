"""Every provider's reply: it can't hang, and is asked again once (``stream_guard``).

The same failures are put to each provider through its own stand-in
(SDK, backend or CLI), so what is tested is the whole way to the chat.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from polyglot_ai.constants import EVT_AI_ERROR
from polyglot_ai.core.ai import stream_guard
from polyglot_ai.core.ai.models import StreamChunk
from polyglot_ai.core.ai.provider import AIProvider
from polyglot_ai.core.ai.tool_streaming import ToolCallAccumulator
from polyglot_ai.core.bridge import EventBus
from tests.core import test_anthropic_client as anthropic_api
from tests.core import test_claude_oauth as claude
from tests.core import test_gemini_oauth as gemini
from tests.core import test_google_client as google_api
from tests.core import test_openai_client as openai_api
from tests.core import test_openai_oauth as chatgpt
from tests.core.test_claude_oauth import cli as claude_cli  # noqa: F401
from tests.core.test_gemini_oauth import cli as gemini_cli  # noqa: F401
from tests.core.test_gemini_oauth import one_cli_per_reply  # noqa: F401
from tests.core.test_openai_oauth import backend  # noqa: F401

_ARGS = '{"path": "a.py"}'
_TOOLS = [
    {
        "type": "function",
        "function": {"name": "file_read", "description": "Read.", "parameters": {}},
    }
]


class _Script:
    """What a provider's stand-in sends: one list of events per attempt."""

    def __init__(self, noise, attempts):
        self.noise = noise
        self.attempts = list(attempts)
        self.count = 0

    def next(self):
        events, ending = self.attempts[min(self.count, len(self.attempts) - 1)]
        self.count += 1
        return events, ending

    async def play(self):
        events, ending = self.next()
        for event in events:
            yield event
        while ending == "noise":  # busy for ever, with nothing from the model
            await asyncio.sleep(0.005)
            yield self.noise


def _sdk_client(module, script, install):
    client, _bus = module._make_client([])
    install(client._client, script)
    return client


def _openai(request, script):
    async def create(**kwargs):
        return script.play()

    client, _bus = openai_api._make_client([])
    client._client.chat.completions.create = create
    return client


def _anthropic(request, script):
    class Stream(anthropic_api._FakeMessagesStream):
        def __aiter__(self):
            return script.play()

    client, _bus = anthropic_api._make_client([])
    client._client.messages.stream = lambda **kwargs: Stream([])
    return client


def _google(request, script):
    client, _bus = google_api._make_client([])
    client._client.aio.models.generate_content_stream = lambda **kwargs: script.play()
    return client


def _chatgpt(request, script):
    server = request.getfixturevalue("backend")
    waits = asyncio.Event  # ``backend`` turns sleep off for everyone

    async def body():
        events, ending = script.next()
        for event in events:
            yield chatgpt._sse(event).encode()
        while ending == "noise":
            try:
                await asyncio.wait_for(waits().wait(), 0.005)
            except asyncio.TimeoutError:
                yield chatgpt._sse(script.noise).encode()

    server.handler = lambda _request: httpx.Response(200, content=body())
    return server.client


def _cli_client(request, script, module, fixture, target, client):
    request.getfixturevalue(fixture)

    async def spawn(*args, **kwargs):
        events, ending = script.next()
        process = module._Process(events, hang=ending == "noise")

        async def chatter():
            while process.returncode is None:
                process.stdout.feed_data(json.dumps(script.noise).encode() + b"\n")
                await asyncio.sleep(0.005)

        if ending == "noise":
            process.chatter = asyncio.create_task(chatter())
        return process

    request.getfixturevalue("monkeypatch").setattr(target.asyncio, "create_subprocess_exec", spawn)
    return client(EventBus())


def _claude(request, script):
    return _cli_client(
        request, script, claude, "claude_cli", claude.oauth, claude.ClaudeOAuthClient
    )


def _gemini(request, script):
    gemini._starts_the_cli()
    return _cli_client(request, script, gemini, "gemini_cli", gemini.agy, gemini.GeminiOAuthClient)


_openai_half = [
    openai_api._chunk(
        tool_calls=[openai_api._tc(0, tc_id="half", name="file_read", arguments='{"pa')]
    )
]
_anthropic_half = [
    anthropic_api._tool_start(0, "half", "file_read"),
    anthropic_api._tool_delta(0, '{"pa'),
]
_chatgpt_half = [chatgpt._CREATED, *chatgpt._ASKED_FOR_A_TOOL[:2]]
_claude_starts = [claude._INIT, claude._MESSAGE_STARTS]
_claude_half = [
    *_claude_starts,
    *claude._asks_for(0, "half", "mcp__app__file_read", '{"pa')[:2],
]

# provider: (client, half a tool request, the same whole, what isn't the model)
_PROVIDERS = {
    "openai, deepseek": (
        _openai,
        _openai_half,
        [
            openai_api._chunk(
                tool_calls=[openai_api._tc(0, tc_id="c", name="file_read", arguments=_ARGS)]
            ),
            openai_api._chunk(finish_reason="tool_calls"),
        ],
        openai_api._chunk(),
    ),
    "anthropic": (
        _anthropic,
        _anthropic_half,
        [
            anthropic_api._tool_start(0, "c", "file_read"),
            anthropic_api._tool_delta(0, _ARGS),
            SimpleNamespace(type="message_delta", delta=SimpleNamespace(stop_reason="tool_use")),
        ],
        SimpleNamespace(type="ping"),
    ),
    "google": (
        _google,
        # Gemini sends a request whole; it is not one until the reply ends.
        [google_api._tool_chunk(google_api._fcall("file_read", {"path": "half"}), ended=None)],
        [google_api._tool_chunk(google_api._fcall("file_read", {"path": "a.py"}))],
        SimpleNamespace(text=None, candidates=[], usage_metadata=None),
    ),
    "chatgpt sign-in": (
        _chatgpt,
        _chatgpt_half,
        [chatgpt._CREATED, *chatgpt._ASKED_FOR_A_TOOL, chatgpt._COMPLETED],
        {"type": "response.in_progress"},
    ),
    "claude sign-in": (
        _claude,
        _claude_half,
        [
            *_claude_starts,
            *claude._asks_for(0, "c", "mcp__app__file_read", _ARGS),
            claude._message_ends("tool_use"),
        ],
        {"type": "system", "subtype": "status", "status": "requesting"},
    ),
    "gemini sign-in": (
        _gemini,
        [gemini._init(), gemini._asks("file_read", {"path": "half"})],
        [gemini._init(), gemini._asks("file_read", {"path": "a.py"}), gemini._result()],
        gemini._step("progress"),
    ),
}


@pytest.fixture(params=_PROVIDERS)
def provider(request, monkeypatch):
    make, half, whole, noise = _PROVIDERS[request.param]
    # Its CLI is given the prompt only once it has said how it was started.
    opening = [gemini._init()] if request.param == "gemini sign-in" else []
    monkeypatch.setattr(stream_guard, "WORKING_LIMIT", 0.15)
    monkeypatch.setattr(stream_guard, "THINKING_LIMIT", 0.15)

    def build(*attempts):
        script = _Script(
            noise, [({"half": half, "whole": whole, "nothing": opening}[a], b) for a, b in attempts]
        )
        client = make(request, script)
        errors: list[str] = []
        client._event_bus.subscribe(EVT_AI_ERROR, lambda error: errors.append(error))
        return client, script, errors

    build.name = request.param
    return build


async def _reply(client):
    chunks = []

    async def read():
        async for chunk in client.stream_chat(
            [{"role": "user", "content": "hi"}], model="gemini-4-neon-xhigh", tools=_TOOLS
        ):
            chunks.append(chunk)

    await asyncio.wait_for(read(), 10)  # it hung, if this is what ends it
    taken = ToolCallAccumulator()
    for chunk in chunks:
        taken.take(chunk)
    return chunks, [(c.function_name, json.loads(c.arguments)) for c in taken.finished_calls()]


_ONCE = [("file_read", {"path": "a.py"})]


async def test_a_request_that_breaks_off_is_asked_again_once(provider):
    client, script, errors = provider(("half", "ends"), ("whole", "ends"))
    chunks, calls = await _reply(client)

    assert calls == _ONCE
    assert script.count == 2 and errors == []
    assert "half" not in str([c.tool_calls for c in chunks])
    assert any("Asking again" in (c.progress or "") for c in chunks)


async def test_a_busy_connection_without_the_model_is_not_waited_on(provider):
    if provider.name == "gemini sign-in":
        half = "nothing"  # its CLI ends a request itself, within seconds
    else:
        half = "half"
    client, script, errors = provider((half, "noise"), ("whole", "ends"))
    _chunks, calls = await _reply(client)

    assert calls == _ONCE
    assert script.count == 2 and errors == []


async def test_silence_before_the_first_word_is_asked_again(provider):
    client, script, errors = provider(("nothing", "noise"), ("whole", "ends"))
    _chunks, calls = await _reply(client)

    assert calls == _ONCE
    assert script.count == 2 and errors == []


async def test_a_second_failure_is_reported_once_and_runs_nothing(provider):
    client, script, errors = provider(("half", "ends"))
    chunks, calls = await _reply(client)

    assert calls == [] and script.count == 2
    assert not any(c.tool_calls for c in chunks)
    assert [c.finish_reason for c in chunks if c.finish_reason] == ["error"]
    assert "dropped before the reply was complete" in chunks[-1].delta_content
    assert len(errors) == 1


def test_every_provider_is_guarded():
    import polyglot_ai.core.ai as package
    import importlib
    import pkgutil

    for module in pkgutil.iter_modules(package.__path__):
        importlib.import_module(f"{package.__name__}.{module.name}")

    def below(cls):
        for sub in cls.__subclasses__():
            yield sub
            yield from below(sub)

    clients = {c for c in below(AIProvider) if c.__module__.startswith("polyglot_ai.")}
    assert len(clients) >= 6
    for client in clients:
        assert hasattr(client.stream_chat, "__wrapped__"), client.__name__


# ── The rules themselves ─────────────────────────────────────────────


class _Fake:
    display_name = "Fake"

    def __init__(self, *attempts):
        self._event_bus = EventBus()
        self.attempts = list(attempts)

    _emit_text_delta = staticmethod(lambda text: StreamChunk(delta_content=text))

    def _handle_stream_error(self, exc, *, model=""):
        kind = "timeout" if isinstance(exc, stream_guard.ReplyStalled) else "network"
        return StreamChunk(delta_content=str(exc), finish_reason="error", error_kind=kind)

    @stream_guard.guarded
    async def stream_chat(self, messages, model=""):
        for step in self.attempts.pop(0):
            if isinstance(step, float):
                await asyncio.sleep(step)
            elif callable(step):
                step()
            else:
                yield step


def _failed(kind):
    return StreamChunk(delta_content="failed", finish_reason="error", error_kind=kind)


_ASKS = StreamChunk(
    tool_calls=[
        {"index": 0, "id": "c", "function": {"name": "file_write", "arguments": '{"path": "a.py"'}}
    ]
)


async def _all(fake):
    return [c async for c in fake.stream_chat([])]


async def test_an_answer_on_screen_is_not_written_twice():
    fake = _Fake([StreamChunk(delta_content="Four."), _failed("network")], [])
    assert [c.delta_content for c in await _all(fake)] == ["Four.", "failed"]
    assert len(fake.attempts) == 1


@pytest.mark.parametrize("kind", ["usage_limit", "auth", "request", "unknown", "rate_limit"])
async def test_a_failure_asking_again_cannot_help_is_reported_at_once(kind):
    fake = _Fake([_ASKS, _failed(kind)], [])
    assert (await _all(fake))[-1].delta_content == "failed"
    assert len(fake.attempts) == 1


async def test_a_connection_that_never_opened_is_left_to_the_providers_own_retries():
    fake = _Fake([_failed("network")], [])
    assert len(await _all(fake)) == 1 and len(fake.attempts) == 1


async def test_a_reply_cut_short_by_its_length_is_not_asked_again():
    fake = _Fake([_ASKS, StreamChunk(finish_reason="length")], [])
    assert (await _all(fake))[-1].finish_reason == "length"
    assert len(fake.attempts) == 1


async def test_thinking_gets_longer_than_writing(monkeypatch):
    monkeypatch.setattr(stream_guard, "WORKING_LIMIT", 0.05)
    monkeypatch.setattr(stream_guard, "THINKING_LIMIT", 5)
    thinks = StreamChunk(delta_reasoning="hm")
    done = StreamChunk(finish_reason="stop")
    chunks = await _all(_Fake([0.12, thinks, 0.12, StreamChunk(delta_content="ok"), done]))
    assert chunks[-1].finish_reason == "stop"

    chunks = await _all(_Fake([StreamChunk(delta_content="so"), 0.3, done]))
    assert chunks[-1].finish_reason == "error" and "nothing came" in chunks[-1].delta_content


async def test_a_long_request_that_keeps_coming_is_never_cut_off(monkeypatch):
    monkeypatch.setattr(stream_guard, "WORKING_LIMIT", 0.2)
    piece = StreamChunk(tool_calls=[{"index": 0, "function": {"arguments": " "}}])
    steps = [_ASKS, *[0.02, piece] * 25, StreamChunk(finish_reason="tool_calls")]
    chunks = await _all(_Fake(steps))
    assert chunks[-1].finish_reason == "tool_calls"
    assert [c.progress for c in chunks if c.progress] == ["Writing a.py..."]
    assert sum(len(c.tool_calls or []) for c in chunks) == 26


async def test_stop_is_not_mistaken_for_silence():
    fake = _Fake([_ASKS, 60.0], [])
    task = asyncio.create_task(_all(fake))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(fake.attempts) == 1


@pytest.mark.parametrize(
    "noise",
    [
        StreamChunk(delta_content=""),
        StreamChunk(delta_reasoning=""),
        StreamChunk(usage={"total_tokens": 7}),
        StreamChunk(progress="Still waiting"),
    ],
    ids=["empty text", "empty reasoning", "usage only", "progress only"],
)
async def test_metadata_does_not_keep_an_idle_tool_request_alive(monkeypatch, noise):
    monkeypatch.setattr(stream_guard, "WORKING_LIMIT", 0.06)
    fake = _Fake(
        [_ASKS, *([0.01, noise] * 20), StreamChunk(finish_reason="tool_calls")],
        [StreamChunk(delta_content="Recovered"), StreamChunk(finish_reason="stop")],
    )
    chunks = await _all(fake)
    assert not fake.attempts
    assert not any(c.tool_calls for c in chunks)
    assert chunks[-1].finish_reason == "stop"
    assert chunks[-2].delta_content == "Recovered"
    if noise.usage:
        assert any(c.usage == noise.usage for c in chunks)


async def test_buffered_metadata_cannot_starve_the_timeout(monkeypatch):
    # Time passes, but the event loop never gets a turn between chunks. In
    # steps Windows' clock can see: it moves about every 16 ms.
    monkeypatch.setattr(stream_guard, "WORKING_LIMIT", 0.1)
    fake = _Fake(
        [
            _ASKS,
            *[lambda: time.sleep(0.04), StreamChunk(usage={"total_tokens": 7})] * 10,
            StreamChunk(finish_reason="tool_calls"),
        ],
        [StreamChunk(finish_reason="stop")],
    )
    chunks = await _all(fake)
    assert not fake.attempts and not any(c.tool_calls for c in chunks)
    assert chunks[-1].finish_reason == "stop"


# ── No provider gives up on the model before the guard does ──────────


async def test_the_openai_client_waits_as_long_as_the_guard():
    """The real SDK: its client is built with a 120 s limit, for everything else."""
    from polyglot_ai.core.ai.client import OpenAIClient

    seen = []

    def answer(request):
        seen.append(request.extensions["timeout"])
        body = 'data: {"id":"1","object":"chat.completion.chunk","created":1,"model":"m",'
        body += '"choices":[{"index":0,"delta":{"content":"Hi"},"finish_reason":"stop"}]}\n\n'
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, text=body + "data: [DONE]\n\n"
        )

    client = OpenAIClient("test", EventBus())
    client._client = client._client.with_options(
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(answer))
    )
    chunks = await _reply(client)
    assert chunks[0][-1].finish_reason == "stop"
    assert [(t["read"], t["connect"]) for t in seen] == [(None, 120)]


async def test_the_chatgpt_sign_in_waits_as_long_as_the_guard(backend):  # noqa: F811
    backend.handler = lambda request: httpx.Response(
        200, text=chatgpt._sse(chatgpt._CREATED, chatgpt._SAID_OK, chatgpt._COMPLETED)
    )
    await _reply(backend.client)
    (request,) = backend.requests
    assert request.extensions["timeout"]["read"] is None
    assert request.extensions["timeout"]["connect"] == 45
