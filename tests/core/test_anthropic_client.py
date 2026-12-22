"""Tests for ``AnthropicClient.stream_chat`` — tool-call assembly.

Mocks the anthropic SDK's ``messages.stream()`` async context manager
to feed scripted events into the provider and assert the resulting
``StreamChunk`` sequence.

Focused on the concat bug class flagged in ``feedback_streaming_bugs.md``:
a single tool_use block split across multiple ``partial_json`` deltas
must surface as one complete call per tool index, and two sequential
tool_use blocks must get distinct tool indices even when Anthropic's
global content-block numbering leaves gaps for intermixed text.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from polyglot_ai.constants import EVT_AI_STREAM_CHUNK, EVT_AI_STREAM_DONE
from polyglot_ai.core.ai.anthropic_client import AnthropicClient
from polyglot_ai.core.ai.provider import AIProvider
from polyglot_ai.core.bridge import EventBus


# ── fake SDK ────────────────────────────────────────────────────────


class _FakeMessagesStream:
    """Async context manager mimicking ``anthropic.messages.stream()``."""

    def __init__(self, events):
        self._events = events

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def __aiter__(self):
        for e in self._events:
            yield e

    async def get_final_message(self):
        return None


class _FakeMessages:
    def __init__(self, stream_obj):
        self._stream = stream_obj
        self.last_kwargs = None

    def stream(self, **kwargs):
        self.last_kwargs = kwargs
        return self._stream


class _FakeAnthropicSDK:
    def __init__(self, events):
        self.messages = _FakeMessages(_FakeMessagesStream(events))


def _make_client(events):
    bus = EventBus()
    client = AnthropicClient.__new__(AnthropicClient)
    AIProvider.__init__(client, bus)
    client._client = _FakeAnthropicSDK(events)
    return client, bus


# ── event builders ──────────────────────────────────────────────────


def _text_start(index):
    return SimpleNamespace(
        type="content_block_start",
        index=index,
        content_block=SimpleNamespace(type="text"),
    )


def _text_delta(index, text):
    return SimpleNamespace(
        type="content_block_delta",
        index=index,
        delta=SimpleNamespace(text=text),
    )


def _tool_start(index, call_id, name):
    return SimpleNamespace(
        type="content_block_start",
        index=index,
        content_block=SimpleNamespace(type="tool_use", id=call_id, name=name),
    )


def _tool_delta(index, partial):
    # No ``text`` attribute — the provider branches on hasattr(delta, "text").
    return SimpleNamespace(
        type="content_block_delta",
        index=index,
        delta=SimpleNamespace(partial_json=partial),
    )


# ── tests ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_plain_text_stream_yields_deltas_and_emits_stream_done():
    events = [
        _text_start(0),
        _text_delta(0, "Hello"),
        _text_delta(0, " world"),
    ]
    client, bus = _make_client(events)

    seen_chunks: list[str] = []
    done_hits: list[bool] = []
    bus.subscribe(EVT_AI_STREAM_CHUNK, lambda content: seen_chunks.append(content))
    bus.subscribe(EVT_AI_STREAM_DONE, lambda: done_hits.append(True))

    out = []
    async for chunk in client.stream_chat(
        messages=[{"role": "user", "content": "hi"}],
        model="claude-opus-4-6",
    ):
        out.append(chunk)

    deltas = [c.delta_content for c in out if c.delta_content is not None]
    assert deltas == ["Hello", " world"]
    assert seen_chunks == ["Hello", " world"]
    assert done_hits == [True]
    assert all(c.tool_calls is None for c in out)


@pytest.mark.asyncio
async def test_single_tool_call_split_across_deltas_assembles_cleanly():
    """One tool_use block split across three partial_json deltas must
    yield four tool chunks (1 start + 3 args) that all share index=0,
    with id/name only on the start chunk, and whose argument fragments
    concatenate back to the exact original JSON.
    """
    events = [
        _tool_start(0, "toolu_01", "edit_file"),
        _tool_delta(0, '{"pa'),
        _tool_delta(0, 'th": "a.py"'),
        _tool_delta(0, ', "content": "x"}'),
        SimpleNamespace(type="message_delta", delta=SimpleNamespace(stop_reason="tool_use")),
    ]
    client, _ = _make_client(events)

    out = []
    async for chunk in client.stream_chat(messages=[], model="claude-opus-4-6"):
        out.append(chunk)

    tool_chunks = [c for c in out if c.tool_calls]
    assert len(tool_chunks) == 4
    assert all(tc.tool_calls[0]["index"] == 0 for tc in tool_chunks)

    assert tool_chunks[0].tool_calls[0]["id"] == "toolu_01"
    assert tool_chunks[0].tool_calls[0]["function"]["name"] == "edit_file"
    assert tool_chunks[0].tool_calls[0]["function"]["arguments"] == ""

    for tc in tool_chunks[1:]:
        assert tc.tool_calls[0]["id"] is None
        assert tc.tool_calls[0]["function"]["name"] is None

    reconstructed = "".join(tc.tool_calls[0]["function"]["arguments"] for tc in tool_chunks)
    assert reconstructed == '{"path": "a.py", "content": "x"}'


@pytest.mark.asyncio
async def test_two_sequential_tool_calls_get_distinct_indices():
    """Anthropic numbers ALL content blocks globally; the provider must
    remap so only tool_use blocks get sequential tool indices 0, 1.
    A leading text block at block index 0 must not shift the first
    tool off of tool-index 0.
    """
    events = [
        _text_start(0),
        _text_delta(0, "thinking..."),
        _tool_start(1, "toolu_A", "read_file"),
        _tool_delta(1, '{"path":"a"}'),
        _tool_start(2, "toolu_B", "read_file"),
        _tool_delta(2, '{"path":"b"}'),
        SimpleNamespace(type="message_delta", delta=SimpleNamespace(stop_reason="tool_use")),
    ]
    client, _ = _make_client(events)

    out = []
    async for chunk in client.stream_chat(messages=[], model="claude-opus-4-6"):
        out.append(chunk)

    tool_chunks = [c for c in out if c.tool_calls]
    assert len(tool_chunks) == 4

    assert tool_chunks[0].tool_calls[0]["index"] == 0
    assert tool_chunks[0].tool_calls[0]["id"] == "toolu_A"
    assert tool_chunks[1].tool_calls[0]["index"] == 0
    assert tool_chunks[1].tool_calls[0]["function"]["arguments"] == '{"path":"a"}'

    assert tool_chunks[2].tool_calls[0]["index"] == 1
    assert tool_chunks[2].tool_calls[0]["id"] == "toolu_B"
    assert tool_chunks[3].tool_calls[0]["index"] == 1
    assert tool_chunks[3].tool_calls[0]["function"]["arguments"] == '{"path":"b"}'

    deltas = [c.delta_content for c in out if c.delta_content]
    assert deltas == ["thinking..."]


# ── extended thinking ───────────────────────────────────────────────

from polyglot_ai.core.ai.anthropic_client import (  # noqa: E402
    _is_thinking_error,
    _supports_thinking,
)


def _thinking_start(index):
    return SimpleNamespace(
        type="content_block_start",
        index=index,
        content_block=SimpleNamespace(type="thinking"),
    )


def _thinking_delta(index, text):
    # thinking_delta: has ``thinking`` but not ``text``/``partial_json``.
    return SimpleNamespace(
        type="content_block_delta",
        index=index,
        delta=SimpleNamespace(thinking=text),
    )


def _sig_delta(index, sig):
    return SimpleNamespace(
        type="content_block_delta",
        index=index,
        delta=SimpleNamespace(signature=sig),
    )


class TestThinkingSupport:
    @pytest.mark.parametrize(
        "model",
        [
            "claude-opus-5-6",
            "claude-opus-5",
            "claude-fable-5-2",
            "claude-sonnet-5-6",
            "claude-haiku-5-5",
            "claude-opus-6",  # not released: recognised by its version
            "claude-opus-4-8-20260115",
            "claude-opus-4-8",
            "claude-opus-4-7",
            "claude-opus-4-6",
            "claude-sonnet-5",
            "claude-sonnet-4-6",
        ],
    )
    def test_supported_models(self, model):
        assert _supports_thinking(model) is True

    @pytest.mark.parametrize(
        "model",
        [
            "claude-opus-4-5",
            "claude-haiku-4-5-20251001",
            "claude-sonnet-4-20250514",
            "claude-3-5-sonnet-20241022",
            "claude-opus-4-1",
            "claude-opus-4-0",
            "claude-sonnet-4-5",
            "claude-sonnet-4-0",
            "o4-mini",
            "gpt-5.6-sol",
        ],
    )
    def test_unsupported_models(self, model):
        assert _supports_thinking(model) is False

    def test_is_thinking_error(self):
        assert _is_thinking_error("messages.1: expected `thinking` block") is True
        assert _is_thinking_error("redacted_thinking required") is True
        assert _is_thinking_error("temperature is not supported") is False


@pytest.mark.asyncio
async def test_thinking_enabled_in_kwargs_for_reasoning_model():
    client, _ = _make_client([_text_start(0), _text_delta(0, "hi")])
    _ = [
        c
        async for c in client.stream_chat(
            messages=[{"role": "user", "content": "x"}],
            model="claude-opus-4-8",
        )
    ]
    kwargs = client._client.messages.last_kwargs
    assert kwargs["thinking"] == {"type": "adaptive", "display": "summarized"}
    # Thinking models reject temperature — it must be omitted.
    assert "temperature" not in kwargs


@pytest.mark.asyncio
async def test_thinking_not_enabled_for_old_model():
    client, _ = _make_client([_text_start(0), _text_delta(0, "hi")])
    _ = [
        c
        async for c in client.stream_chat(
            messages=[{"role": "user", "content": "x"}],
            model="claude-opus-4-5",
            temperature=0.5,
        )
    ]
    kwargs = client._client.messages.last_kwargs
    assert "thinking" not in kwargs
    assert kwargs.get("temperature") == 0.5


@pytest.mark.asyncio
async def test_thinking_delta_becomes_reasoning():
    events = [
        _thinking_start(0),
        _thinking_delta(0, "Let me think"),
        _sig_delta(0, "abc123"),  # ignored, must not crash or become content
        _text_start(1),
        _text_delta(1, "Answer"),
    ]
    client, _ = _make_client(events)
    out = [
        c
        async for c in client.stream_chat(
            messages=[{"role": "user", "content": "x"}],
            model="claude-opus-4-8",
        )
    ]
    reasoning = [c.delta_reasoning for c in out if c.delta_reasoning]
    content = [c.delta_content for c in out if c.delta_content]
    assert reasoning == ["Let me think"]
    assert content == ["Answer"]


@pytest.mark.asyncio
async def test_thinking_strip_and_retry_on_thinking_400():
    """A thinking-related 400 (e.g. reloaded conv missing thinking blocks)
    must strip thinking and retry, not surface an error."""
    from anthropic import BadRequestError

    err = BadRequestError.__new__(BadRequestError)
    Exception.__init__(err, "messages.1: expected `thinking` block, got text")

    calls = {"n": 0}
    good_stream = _FakeMessagesStream([_text_start(0), _text_delta(0, "ok")])

    class _RetryStream:
        async def __aenter__(self):
            calls["n"] += 1
            if calls["n"] == 1:
                raise err
            return await good_stream.__aenter__()

        async def __aexit__(self, *a):
            return False

        async def __aiter__(self):
            async for e in good_stream.__aiter__():
                yield e

        async def get_final_message(self):
            return None

    class _RetryMessages:
        def __init__(self):
            self.last_kwargs = None
            self._s = _RetryStream()

        def stream(self, **kwargs):
            self.last_kwargs = kwargs
            return self._s

    bus = EventBus()
    client = AnthropicClient.__new__(AnthropicClient)
    AIProvider.__init__(client, bus)
    client._client = SimpleNamespace(messages=_RetryMessages())

    out = [
        c
        async for c in client.stream_chat(
            messages=[{"role": "user", "content": "x"}],
            model="claude-opus-4-8",
        )
    ]
    assert calls["n"] == 2, "should have retried once"
    assert "thinking" not in client._client.messages.last_kwargs
    assert [c.delta_content for c in out if c.delta_content] == ["ok"]


# ── How a reply's ending is reported ─────────────────────────────────


def _message_delta(stop_reason):
    return SimpleNamespace(type="message_delta", delta=SimpleNamespace(stop_reason=stop_reason))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop_reason", "finish"),
    [
        ("end_turn", "stop"),
        ("stop_sequence", "stop"),
        ("tool_use", "tool_calls"),
        ("max_tokens", "max_tokens"),
        ("model_context_window_exceeded", "length"),
        ("refusal", "content_filter"),
        ("pause_turn", "pause_turn"),
    ],
)
async def test_the_ending_is_given_in_the_words_every_provider_uses(stop_reason, finish):
    events = [_text_start(0), _text_delta(0, "Hello"), _message_delta(stop_reason)]
    client, _ = _make_client(events)

    out = [
        c
        async for c in client.stream_chat(
            messages=[{"role": "user", "content": "hi"}], model="claude-opus-4-6"
        )
    ]

    assert [c.finish_reason for c in out if c.finish_reason] == [finish]


@pytest.mark.asyncio
async def test_a_stream_that_never_said_how_it_ended_gets_no_finish():
    client, _ = _make_client([_text_start(0), _text_delta(0, "Hello")])

    out = [
        c
        async for c in client.stream_chat(
            messages=[{"role": "user", "content": "hi"}], model="claude-opus-4-6"
        )
    ]

    assert not any(c.finish_reason for c in out)
