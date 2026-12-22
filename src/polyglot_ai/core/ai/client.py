"""OpenAI-compatible provider — implements AIProvider for OpenAI and DeepSeek APIs."""

from __future__ import annotations

import logging
from typing import AsyncGenerator

import httpx
from openai import AsyncOpenAI

from polyglot_ai.core.ai.stream_guard import guarded
from polyglot_ai.constants import EVT_AI_ERROR, EVT_AI_STREAM_CHUNK
from polyglot_ai.core.ai import model_catalog
from polyglot_ai.core.ai.models import FINISH_ERROR, StreamChunk, plain_finish
from polyglot_ai.core.ai.provider import AIProvider, ModelListCache
from polyglot_ai.core.bridge import EventBus

logger = logging.getLogger(__name__)


class OpenAIClient(AIProvider):
    """OpenAI-compatible provider with async streaming.

    Also used for DeepSeek by passing a different base_url.
    """

    def __init__(
        self,
        api_key: str,
        event_bus: EventBus,
        *,
        base_url: str | None = None,
        provider_name: str = "openai",
        provider_display_name: str = "OpenAI",
        default_models: list[str] | None = None,
        model_filter: tuple[str, ...] | None = None,
        enable_stream_options: bool = True,
        reasoning_prefixes: tuple[str, ...] = ("o1", "o4"),
    ) -> None:
        super().__init__(event_bus)
        self._base_url = base_url
        self._provider_name = provider_name
        self._provider_display_name = provider_display_name
        self._default_models = default_models or model_catalog.default_models("openai")
        # ``model_filter`` controls which IDs returned by the API end up
        # in the dropdown. Kept broad enough that o-series reasoning
        # models still show even though we only ship o4-mini in the
        # defaults — users with access to ``o5`` etc. will still see them.
        self._model_filter = model_filter or ("gpt-3.5", "gpt-4", "gpt-5", "o1", "o4")
        self._enable_stream_options = enable_stream_options
        self._reasoning_prefixes = reasoning_prefixes
        self._client = self._make_client(api_key)
        self._model_cache = ModelListCache(self._default_models, provider_display_name)
        self._credentials_changed(api_key)

    def _make_client(self, api_key: str) -> AsyncOpenAI:
        kwargs = {"api_key": api_key, "timeout": 120}
        if self._base_url:
            kwargs["base_url"] = self._base_url
        return AsyncOpenAI(**kwargs)

    @property
    def name(self) -> str:
        return self._provider_name

    @property
    def display_name(self) -> str:
        return self._provider_display_name

    def update_api_key(self, api_key: str) -> None:
        self._client = self._make_client(api_key)
        # Another key may be another account: its models are asked for
        # again rather than read from the previous key's cached list.
        self._credentials_changed(api_key)

    async def list_models(self) -> list[str]:
        async def _fetch() -> list[str]:
            response = await self._client.models.list()
            return [
                m.id for m in response.data if any(m.id.startswith(p) for p in self._model_filter)
            ]

        return await self._model_cache.get(_fetch)

    @guarded
    async def stream_chat(
        self,
        messages: list[dict],
        model: str = "gpt-5.5",
        tools: list[dict] | None = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        system_prompt: str | None = None,
    ) -> AsyncGenerator[StreamChunk, None]:
        try:
            all_messages = []
            for msg in messages:
                if msg.get("tool_calls"):
                    calls = [
                        {k: v for k, v in tc.items() if k not in ("gemini_signature", "gemini_id")}
                        for tc in msg["tool_calls"]
                    ]
                    msg = {**msg, "tool_calls": calls}
                all_messages.append(msg)
            if system_prompt:
                all_messages.insert(0, {"role": "system", "content": system_prompt})

            kwargs = {
                "model": model,
                "messages": all_messages,
                "stream": True,
                # How long to wait for the model is ``stream_guard``'s to
                # say: a read limit here cut off one that thinks in silence.
                "timeout": httpx.Timeout(120, read=None),
            }

            if self._enable_stream_options:
                kwargs["stream_options"] = {"include_usage": True}

            # Reasoning models don't support temperature/max_tokens
            if not any(model.startswith(p) for p in self._reasoning_prefixes):
                kwargs["temperature"] = temperature
                kwargs["max_tokens"] = max_tokens

            if tools:
                kwargs["tools"] = tools

            # We close the stream explicitly in a finally block (rather
            # than relying on garbage collection) so the underlying
            # httpx response is released inside *this* event loop
            # iteration. Without that, an early break or upstream
            # cancellation leaves the ``AsyncStream`` and its httpx
            # connection dangling. The GC eventually finalises them
            # outside any async context, and httpcore's sniffio probe
            # fails with:
            #   "AsyncLibraryNotFoundError: unknown async library, or
            #    not in async context"
            # That traceback is shown as "Exception ignored in:" — not
            # a crash, but it hides real diagnostics.
            stream = await self._client.chat.completions.create(**kwargs)

            # Diagnostic: total chars of reasoning_content captured in
            # this stream. Logged at INFO when non-zero so we can tell
            # from the log whether thinking-mode capture is working
            # without sprinkling per-chunk DEBUG lines.
            reasoning_total = 0
            asked_for_tools = False
            try:
                async for chunk in stream:
                    if not chunk.choices and chunk.usage:
                        cached = getattr(
                            getattr(chunk.usage, "prompt_tokens_details", None),
                            "cached_tokens",
                            None,
                        )
                        yield StreamChunk(
                            usage={
                                **({"cached_tokens": cached} if type(cached) is int else {}),
                                "prompt_tokens": chunk.usage.prompt_tokens,
                                "completion_tokens": chunk.usage.completion_tokens,
                                "total_tokens": chunk.usage.total_tokens,
                            }
                        )
                        continue

                    if not chunk.choices:
                        continue

                    delta = chunk.choices[0].delta
                    # "stop" whatever this server calls a normal ending.
                    finish = plain_finish(chunk.choices[0].finish_reason)

                    # Some OpenAI-compatible providers (DeepSeek's
                    # thinking-mode models, primarily) extend the chunk
                    # delta with a ``reasoning_content`` field carrying
                    # the model's chain-of-thought. The OpenAI SDK lets
                    # extras through via Pydantic's ``model_extra``, but
                    # also surfaces them as plain attributes on newer SDK
                    # versions, so ``getattr`` covers both cases.
                    # Falsy/missing → None (the default), no field emitted.
                    reasoning_delta = getattr(delta, "reasoning_content", None)
                    if not reasoning_delta and getattr(delta, "model_extra", None):
                        reasoning_delta = delta.model_extra.get("reasoning_content")
                    if reasoning_delta:
                        reasoning_total += len(reasoning_delta)

                    if delta.tool_calls:
                        asked_for_tools = True
                    if asked_for_tools and finish in ("stop", "function_call"):
                        # Some OpenAI-compatible servers end a reply that
                        # asked for tools with a plain "stop". The server
                        # said the reply is whole, which is what matters:
                        # tools are not run on anything less.
                        finish = "tool_calls"

                    sc = StreamChunk(
                        delta_content=delta.content if delta.content else None,
                        delta_reasoning=reasoning_delta if reasoning_delta else None,
                        finish_reason=finish,
                    )

                    if delta.tool_calls:
                        sc.tool_calls = [
                            {
                                "index": tc.index,
                                "id": tc.id,
                                "function": {
                                    "name": tc.function.name
                                    if tc.function and tc.function.name
                                    else None,
                                    "arguments": tc.function.arguments if tc.function else "",
                                },
                            }
                            for tc in delta.tool_calls
                        ]

                    if sc.delta_content:
                        self._event_bus.emit(EVT_AI_STREAM_CHUNK, content=sc.delta_content)

                    yield sc
            finally:
                # Explicit close — see the comment above the
                # ``stream = await ...`` call. ``close()`` is idempotent
                # on the OpenAI SDK's AsyncStream, so it's safe to run
                # both on natural-end-of-iteration and on early break /
                # exception.
                close = getattr(stream, "close", None)
                if close is not None:
                    try:
                        await close()
                    except Exception:
                        logger.debug("OpenAI stream close failed", exc_info=True)
                if reasoning_total:
                    logger.info(
                        "%s: captured %d chars of reasoning_content (model=%s)",
                        self._provider_display_name,
                        reasoning_total,
                        model,
                    )

            self._emit_stream_done()

        except Exception as e:
            # Detect DeepSeek's thinking-mode round-trip rejection
            # specifically and replace the raw 400 JSON with a clear,
            # actionable message. This fires when the conversation
            # history contains an assistant turn from a thinking-mode
            # model where ``reasoning_content`` wasn't captured (most
            # commonly: pre-fix conversations from before schema v5).
            err_text = str(e)
            if "reasoning_content" in err_text and "thinking mode" in err_text:
                logger.warning(
                    "%s: conversation history is missing reasoning_content "
                    "from a prior thinking-mode turn — likely a pre-fix "
                    "conversation. The user must start a new conversation "
                    "to continue with this model.",
                    self._provider_display_name,
                )
                friendly = (
                    "\n\n**This conversation can't continue on DeepSeek.**\n\n"
                    "It contains an earlier reply from a thinking-mode model "
                    "(DeepSeek's reasoner / V4-pro) that didn't store its "
                    "internal reasoning. DeepSeek now requires that data on "
                    "every follow-up turn — and the requirement applies to "
                    "the whole history, so switching to `deepseek-v4-flash` "
                    "in the dropdown won't help either (the old turn is "
                    "still in the transcript).\n\n"
                    "**To continue, pick one:**\n\n"
                    "- Click **+ New** in the sidebar to start a fresh "
                    "conversation on DeepSeek (new turns will round-trip "
                    "correctly), **or**\n"
                    "- Switch the model dropdown to a non-DeepSeek provider "
                    "(e.g. `gpt-5.5` or `claude-opus-4-7`) and retry — those "
                    "providers ignore the missing field."
                )
                self._event_bus.emit(
                    EVT_AI_ERROR,
                    error="conversation incompatible with thinking-mode model",
                )
                yield StreamChunk(
                    delta_content=friendly, finish_reason=FINISH_ERROR, error_kind="request"
                )
                return

            # Everything else (a dropped connection, a rate limit, a
            # rejected key, no credit, a model the account doesn't
            # have) is worded in one place: core/ai/errors.py.
            yield self._handle_stream_error(e, model=model)

    async def _probe_chat(self, model: str) -> None:
        from polyglot_ai.core.ai.provider import PROBE_PROMPT

        # No token cap: the parameter's name differs between model
        # families, and the reply to this prompt is one word anyway.
        await self._client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": PROBE_PROMPT}],
        )

    async def test_connection(self) -> tuple[bool, str]:
        return await self._test_connection_via_list(self._client.models.list)
