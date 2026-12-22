"""Base AI provider interface — all providers implement this."""

from __future__ import annotations

import asyncio

import logging
import time
from abc import ABC, abstractmethod
from typing import AsyncGenerator, Awaitable, Callable

from polyglot_ai.constants import (
    EVT_AI_MODELS_CHANGED,
    EVT_AI_STREAM_CHUNK,
    EVT_AI_STREAM_DONE,
)
from polyglot_ai.core.ai import model_availability, model_catalog
from polyglot_ai.core.ai.errors import EXPECTED_KINDS, SIGN_IN_KINDS, ErrorKind, ProviderError
from polyglot_ai.core.ai.errors import classify as classify_error
from polyglot_ai.core.ai.health import ProviderHealth
from polyglot_ai.core.ai.models import FINISH_ERROR, StreamChunk
from polyglot_ai.core.ai.stream_guard import WORKING_LIMIT
from polyglot_ai.core.bridge import EventBus

logger = logging.getLogger(__name__)

_MODEL_CACHE_TTL = 300  # seconds — cache model list for 5 minutes

#: What the chat check sends. Short on purpose: it is a real request
#: and is billed like one.
PROBE_PROMPT = "Reply with the single word OK."
#: How many models the chat check tries when the first turn out not to
#: be on the account.
_PROBE_ATTEMPTS = 3


class ModelListCache:
    """TTL cache for ``list_models`` results with fallback to defaults.

    All three providers had copy-pasted the same cache-and-fallback
    logic around their SDK's list-models call. That pattern lives here
    now so a behaviour change (e.g. cache TTL, logging format) only has
    to happen in one place. The per-provider differences — filtering,
    sorting, id normalisation — stay in the caller's ``fetcher``.
    """

    def __init__(self, defaults: list[str], display_name: str, *, keep_order: bool = False) -> None:
        self._defaults = list(defaults)
        self._display_name = display_name
        # A provider that returns its models best-first keeps that
        # order; the rest are sorted so the list is stable.
        self._keep_order = keep_order
        self._cached: list[str] | None = None
        self._cached_at: float = 0.0
        self._generation = 0
        #: True once a list has come from the account itself. False
        #: means the last answer was the built-in fallback, which may
        #: name models this account can't use.
        self.verified = False

    @property
    def generation(self) -> int:
        """Fetchers must check this before publishing metadata outside the cache."""
        return self._generation

    async def get(self, fetcher: Callable[[], Awaitable[list[str]]]) -> list[str]:
        """Return cached models, or fetch fresh ones via ``fetcher``.

        On any exception the defaults are returned — same behaviour as
        the original per-provider code. The fetcher is responsible for
        filtering to provider-relevant IDs; this helper only adds
        sorting and fallback.
        """
        now = time.time()
        if self._cached and (now - self._cached_at) < _MODEL_CACHE_TTL:
            return list(self._cached)
        generation = self._generation
        try:
            fetched = await fetcher()
            if generation != self._generation:
                # Credentials changed while this request was in flight.
                return list(self._cached or [])
            if not fetched:
                result = list(self._defaults)
            else:
                result = list(fetched) if self._keep_order else sorted(fetched)
            self._cached = result
            self._cached_at = now
            self.verified = bool(fetched)
            return list(result)
        except Exception as exc:
            if generation != self._generation:
                return list(self._cached or [])
            error = classify_error(exc, provider=self._display_name)
            if error.kind in EXPECTED_KINDS:
                # A bad key or no network: said once, without a stack trace.
                logger.warning(
                    "Could not list %s models (%s); showing the built-in list",
                    self._display_name,
                    error.summary,
                )
            else:
                logger.exception("Failed to list %s models", self._display_name)
            self.verified = False
            return list(self._defaults)

    def clear(self) -> None:
        """Forget the cached list, so the next ``get`` asks again."""
        self._generation += 1
        self._cached = None
        self._cached_at = 0.0
        self.verified = False


class AIProvider(ABC):
    """Abstract base for AI providers (OpenAI, Anthropic, Google, etc.)."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus
        #: Why the last ``test_connection`` failed, when it did.
        self._access_error: ProviderError | None = None
        #: Which account the key or sign-in belongs to: a fingerprint,
        #: never the secret itself. See :attr:`account_key`.
        self._account_key = ""

    @property
    @abstractmethod
    def name(self) -> str:
        """Provider identifier, e.g. 'openai', 'anthropic', 'google'."""

    @property
    @abstractmethod
    def display_name(self) -> str:
        """Human-readable name, e.g. 'OpenAI', 'Anthropic', 'Google'."""

    @abstractmethod
    async def list_models(self) -> list[str]:
        """Return available model IDs for this provider."""

    @abstractmethod
    async def stream_chat(
        self,
        messages: list[dict],
        model: str,
        tools: list[dict] | None = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        system_prompt: str | None = None,
    ) -> AsyncGenerator[StreamChunk, None]:
        """Stream a chat completion, yielding StreamChunk objects.

        Decorate it with ``stream_guard.guarded``, which keeps it from
        hanging. Whatever the model does that is not passed on (hidden
        reasoning, say) is reported as a chunk with ``activity``.
        """

    @abstractmethod
    async def test_connection(self) -> tuple[bool, str]:
        """Test the API connection. Returns (success, message)."""

    @abstractmethod
    def update_api_key(self, api_key: str) -> None:
        """Update the API key for this provider."""

    # ── What the provider knows about its models ────────────────────

    def is_featured(self, model_id: str) -> bool | None:
        """Whether the provider puts this model forward.

        ``None`` (the default) means the provider has no opinion and the
        model catalogue decides what the picker shows first. A provider
        that gets a curated list for the account returns True for the
        current models and False for older ones kept for compatibility.
        """
        return None

    @property
    def account_label(self) -> str:
        """The plan or account in use, when the provider reports one."""
        return ""

    @property
    def models_verified(self) -> bool:
        """True when the model list came from the account, not a fallback."""
        cache = getattr(self, "_model_cache", None)
        return bool(cache is not None and cache.verified)

    # ── Which account this is ───────────────────────────────────────

    @property
    def account_key(self) -> str:
        """A non-secret fingerprint of the account in use (``""`` if unknown).

        What an account was refused is recorded under it, so another
        key or another sign-in doesn't inherit the first one's gaps.
        """
        return self._account_key

    def _credentials_changed(self, *identity: object) -> bool:
        """Note which account the key or sign-in now belongs to.

        Called with whatever identifies it (the key itself, an account
        id and plan); only a fingerprint is kept. When that differs from
        before, everything remembered about the previous account's
        models is dropped. Returns True in that case.
        """
        key = model_availability.fingerprint(*identity)
        if key == self._account_key:
            return False
        self._account_key = key
        self._access_error = None
        self._forget_models()
        return True

    def _forget_models(self) -> None:
        """Drop the cached model list, so the next ``list_models`` asks again."""
        cache = getattr(self, "_model_cache", None)
        if cache is not None:
            cache.clear()

    def visible_models(self, models: list[str]) -> list[str]:
        """``models`` without the ones this account was refused."""
        return model_availability.store().visible(self.name, models, account=self.account_key)

    def hidden_models(self) -> list[str]:
        """Models left out of the picker because this account was refused them."""
        return model_availability.store().hidden(self.name, account=self.account_key)

    async def refresh_models(self) -> list[str]:
        """Ask the account again what it offers, with nothing held against it.

        Clears the cached list and the record of refused models for this
        account, then lists afresh. For after a plan change, or when a
        model was hidden by a refusal that no longer applies.
        """
        self._forget_models()
        model_availability.store().clear(self.name, account=self.account_key)
        models = await self.list_models()
        self._event_bus.emit(EVT_AI_MODELS_CHANGED, provider=self.name)
        return models

    # ── Health ──────────────────────────────────────────────────────

    async def _probe_chat(self, model: str) -> None:
        """Send ``PROBE_PROMPT`` to ``model``; raise if no reply comes back.

        A real, billed request, kept as small as the API allows. It goes
        around ``stream_chat`` on purpose: a check must not put text in
        the chat or raise the "AI error" notification.
        """
        raise NotImplementedError

    async def _probe_models(self) -> list[str]:
        """Models to try the chat check on: cheapest known first."""
        models = self.visible_models(await self.list_models())
        first = model_catalog.cheapest(models)
        if first:
            models.remove(first)
            models.insert(0, first)
        return models

    async def check_health(
        self, model: str | None = None, *, record: bool = True
    ) -> ProviderHealth:
        """Check the sign-in, then that a model really answers.

        The sign-in check is ``test_connection``. The chat check sends
        one short message to ``model`` (or the cheapest model on offer).
        A model that turns out not to be on the account is recorded as
        unavailable and the next one is tried, so the result answers
        "can I chat with this provider" rather than "does this one
        model work".

        ``record=False`` leaves the app's record of unavailable models
        alone: for checking a key that isn't the one in use.
        """

        def report(signed_in, chat_ok, used="", error=None) -> ProviderHealth:
            return ProviderHealth(
                provider=self.name,
                display_name=self.display_name,
                signed_in=signed_in,
                chat_ok=chat_ok,
                model=used,
                account=self.account_label,
                error=error,
            )

        self._access_error = None
        try:
            ok, message = await self.test_connection()
        except Exception as exc:
            ok, message = False, str(exc)
            self._access_error = self._classify(exc)
        if not ok:
            error = self._access_error or self._classify(message)
            if error.kind is ErrorKind.UNKNOWN:
                # ``test_connection`` only fails when access was refused or
                # couldn't be checked; say which provider.
                error = ProviderError(
                    kind=ErrorKind.UNKNOWN,
                    provider=self.display_name,
                    title=f"Couldn't check {self.display_name}.",
                    advice="",
                    detail=error.detail,
                    summary=error.detail or "Connection check failed",
                )
            return report(False if error.kind in SIGN_IN_KINDS else None, None, error=error)

        candidates = [model] if model else (await self._probe_models())[:_PROBE_ATTEMPTS]
        if not candidates:
            return report(True, None)
        store = model_availability.store()
        account = self.account_key
        changed = False
        result = report(True, None)
        for candidate in candidates:
            try:
                async with asyncio.timeout(WORKING_LIMIT):
                    await self._probe_chat(candidate)
            except NotImplementedError:
                break
            except Exception as exc:
                error = self._classify(exc, model=candidate)
                result = report(error.kind not in SIGN_IN_KINDS, False, candidate, error)
                if error.kind is not ErrorKind.MODEL:
                    break
                if record:
                    changed |= store.mark_unavailable(self.name, candidate, account=account)
            else:
                if record:
                    changed |= store.mark_available(self.name, candidate, account=account)
                result = report(True, True, candidate)
                break
        if changed:
            self._event_bus.emit(EVT_AI_MODELS_CHANGED, provider=self.name)
        return result

    # ── Shared helpers for subclasses ───────────────────────────────

    def _classify(self, error: BaseException | str, *, model: str = "", **kwargs) -> ProviderError:
        """This provider's failure, worded the way every provider's is."""
        return classify_error(
            error,
            provider=self.display_name,
            subscription=model_catalog.is_subscription(self.name),
            model=model,
            **kwargs,
        )

    def _report_error(self, error: ProviderError, *, model: str = "") -> StreamChunk:
        """The chunk that shows a failure in the chat.

        ``stream_guard`` announces it (``EVT_AI_ERROR``) if it stands: a
        reply that is asked again and then arrives has not failed.

        A model the account turned out not to have is taken off the
        picker here, so it isn't offered again.
        """
        if error.kind is ErrorKind.MODEL and model:
            refused = model_availability.store().mark_unavailable(
                self.name, model, account=self.account_key
            )
            if refused:
                self._event_bus.emit(EVT_AI_MODELS_CHANGED, provider=self.name)
        return StreamChunk(
            delta_content=error.to_markdown(),
            finish_reason=FINISH_ERROR,
            error_kind=error.kind.value,
            error_summary=error.summary,
        )

    def _handle_stream_error(self, exc: BaseException | str, *, model: str = "") -> StreamChunk:
        """Log an error and return an error StreamChunk."""
        error = self._classify(exc, model=model)
        if error.kind in EXPECTED_KINDS or isinstance(exc, str):
            # Bad key, no credit, rate limit, network blip: expected
            # often enough that a stack trace only buries the cause.
            logger.warning("%s — %s", error.summary, error.detail[:200])
        else:
            logger.error("%s API error", self.display_name, exc_info=exc)
        return self._report_error(error, model=model)

    def _emit_stream_done(self) -> None:
        """Emit EVT_AI_STREAM_DONE."""
        self._event_bus.emit(EVT_AI_STREAM_DONE)

    async def _test_connection_via_list(
        self, list_fn: Callable[[], Awaitable[object]]
    ) -> tuple[bool, str]:
        """Standard connection test: call ``list_fn`` and report result.

        Used by every provider — list models (or anything cheap) and
        translate success/failure into the ``(ok, message)`` tuple the
        UI expects. Error messages are routed through ``sanitize_error``
        so API keys or endpoints can't leak into user-visible strings.
        """
        try:
            await list_fn()
            return True, "Connection successful"
        except Exception as e:
            # Kept for ``check_health``, which needs the kind of failure
            # (a refused key is not a network outage), not just its text.
            self._access_error = error = self._classify(e)
            return False, error.detail if error.kind is ErrorKind.UNKNOWN else error.summary

    def _emit_text_delta(self, text: str) -> StreamChunk:
        """Build a text-delta chunk and emit ``EVT_AI_STREAM_CHUNK``.

        Every provider needs to do both together — the UI subscribes to
        the event for incremental rendering, and the loop consumes the
        yielded chunk for accumulation. Doing this in one place
        prevents the "provider forgot to emit" bug class.
        """
        self._event_bus.emit(EVT_AI_STREAM_CHUNK, content=text)
        return StreamChunk(delta_content=text)

    @staticmethod
    def _tool_call_start_chunk(index: int, call_id: str, name: str) -> StreamChunk:
        """Canonical shape for the opening chunk of a tool call.

        ``id`` and ``name`` are set here; subsequent argument fragments
        use :meth:`_tool_call_args_chunk` with ``id=None``/``name=None``.
        Centralising the shape prevents the concat-bug class where a
        provider accidentally re-emits the id on later chunks and
        downstream reassembly double-counts it.
        """
        return StreamChunk(
            tool_calls=[
                {
                    "index": index,
                    "id": call_id,
                    "function": {"name": name, "arguments": ""},
                }
            ]
        )

    @staticmethod
    def _tool_call_args_chunk(index: int, args_fragment: str) -> StreamChunk:
        """Canonical shape for a tool-call argument continuation chunk."""
        return StreamChunk(
            tool_calls=[
                {
                    "index": index,
                    "id": None,
                    "function": {"name": None, "arguments": args_fragment},
                }
            ]
        )
