"""``AIProvider.check_health``: signed in is not the same as chat working."""

from __future__ import annotations

import pytest

from typing import AsyncGenerator

from polyglot_ai.constants import EVT_AI_ERROR, EVT_AI_MODELS_CHANGED
from polyglot_ai.core.ai import model_availability
from polyglot_ai.core.ai.errors import ErrorKind
from polyglot_ai.core.ai.provider import AIProvider, ModelListCache
from polyglot_ai.core.bridge import EventBus


class _Refused(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class _Provider(AIProvider):
    """A provider whose sign-in and chat answers are scripted."""

    def __init__(self, *, access=None, chat=None, models=("small", "big"), name="anthropic"):
        super().__init__(EventBus())
        self._name = name
        self._access = access  # exception raised by the sign-in check
        self._chat = chat or {}  # model -> exception raised by the chat check
        self._models = list(models)
        self.probed: list[str] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def display_name(self) -> str:
        return "Acme"

    async def list_models(self) -> list[str]:
        return list(self._models)

    async def stream_chat(self, *args, **kwargs) -> AsyncGenerator:  # pragma: no cover
        if False:
            yield None

    def update_api_key(self, api_key: str) -> None:
        pass

    async def test_connection(self) -> tuple[bool, str]:
        async def _list():
            if self._access:
                raise self._access

        return await self._test_connection_via_list(_list)

    async def _probe_chat(self, model: str) -> None:
        self.probed.append(model)
        if model in self._chat:
            raise self._chat[model]


async def test_a_working_provider_reports_which_model_answered():
    provider = _Provider()

    health = await provider.check_health()

    assert (health.signed_in, health.chat_ok, health.model) == (True, True, "small")
    assert health.ok and health.state == "ok"
    assert health.headline == "Chat working"


async def test_a_valid_key_with_no_credit_is_signed_in_but_not_working():
    """The case the old "Test" button called OK: the model list works, chat doesn't."""
    out_of_credit = _Refused("Your credit balance is too low", 400)
    provider = _Provider(chat={"small": out_of_credit})

    health = await provider.check_health()

    assert (health.signed_in, health.chat_ok) == (True, False)
    assert health.error.kind is ErrorKind.BILLING
    assert health.state == "warning"
    assert health.headline == "Signed in, but chat fails: no credit"
    assert health.badge == "No credit"
    assert "Add credit" in health.explanation
    # Not a missing model: nothing else is tried, nothing is hidden.
    assert provider.probed == ["small"]
    assert model_availability.store().hidden("anthropic") == []


async def test_a_rejected_key_is_not_signed_in_and_chat_is_not_tried():
    provider = _Provider(access=_Refused("invalid x-api-key", 401))

    health = await provider.check_health()

    assert (health.signed_in, health.chat_ok) == (False, None)
    assert health.error.kind is ErrorKind.AUTH
    assert health.state == "error"
    assert provider.probed == []


async def test_being_offline_does_not_say_the_key_is_wrong():
    provider = _Provider(access=ConnectionResetError("no route"))

    health = await provider.check_health()

    assert health.signed_in is None  # couldn't tell
    assert health.error.kind is ErrorKind.NETWORK
    assert health.badge == "No connection"


async def test_a_model_the_account_lacks_is_hidden_and_the_next_one_tried():
    missing = _Refused("The model `small` does not exist or you do not have access to it.", 404)
    provider = _Provider(chat={"small": missing})
    changes: list[str] = []
    provider._event_bus.subscribe(EVT_AI_MODELS_CHANGED, lambda provider: changes.append(provider))

    health = await provider.check_health()

    assert health.ok and health.model == "big"
    assert provider.probed == ["small", "big"]
    assert model_availability.store().hidden("anthropic") == ["small"]
    assert changes == ["anthropic"]


async def test_a_model_that_answers_again_comes_back():
    model_availability.store().mark_unavailable("anthropic", "small")
    provider = _Provider()

    health = await provider.check_health(model="small")

    assert health.ok
    assert model_availability.store().hidden("anthropic") == []


async def test_checking_an_unsaved_key_leaves_the_record_alone():
    missing = _Refused("model_not_found", 404)
    provider = _Provider(chat={"small": missing, "big": missing})

    health = await provider.check_health(record=False)

    assert health.chat_ok is False and health.error.kind is ErrorKind.MODEL
    assert model_availability.store().hidden("anthropic") == []


async def test_the_cheapest_known_model_is_tried_first():
    provider = _Provider(models=("claude-opus-4-8", "claude-sonnet-4-6", "claude-opus-4-7"))

    await provider.check_health()

    assert provider.probed == ["claude-sonnet-4-6"]


async def test_a_check_does_not_raise_the_ai_error_notification():
    provider = _Provider(chat={"small": _Refused("Overloaded", 529)})
    errors: list[str] = []
    provider._event_bus.subscribe(EVT_AI_ERROR, lambda error: errors.append(error))

    await provider.check_health()

    assert errors == []


async def test_a_provider_without_a_chat_check_reports_the_sign_in_only():
    class _NoProbe(_Provider):
        async def _probe_chat(self, model: str) -> None:
            raise NotImplementedError

    health = await _NoProbe().check_health()

    assert (health.signed_in, health.chat_ok) == (True, None)
    assert health.headline == "Signed in"


# ── A failed chat request ───────────────────────────────────────────


def test_a_chat_failure_for_a_missing_model_hides_it_and_says_so():
    provider = _Provider()
    seen: dict[str, list] = {"errors": [], "changes": []}
    provider._event_bus.subscribe(EVT_AI_ERROR, lambda error: seen["errors"].append(error))
    provider._event_bus.subscribe(
        EVT_AI_MODELS_CHANGED, lambda provider: seen["changes"].append(provider)
    )

    chunk = provider._handle_stream_error(_Refused("model_not_found", 404), model="big")

    assert "`big` isn't available on this Acme account." in chunk.delta_content
    assert model_availability.store().hidden("anthropic") == ["big"]
    assert seen == {"errors": ["Acme: model not available"], "changes": ["anthropic"]}


def test_other_chat_failures_hide_nothing():
    provider = _Provider()

    chunk = provider._handle_stream_error(_Refused("Overloaded", 529), model="big")

    assert "Acme is having trouble right now." in chunk.delta_content
    assert model_availability.store().hidden("anthropic") == []


# ── The model list ──────────────────────────────────────────────────


async def test_the_list_says_whether_it_came_from_the_account():
    cache = ModelListCache(["built-in"], "Acme")

    async def fails():
        raise _Refused("invalid x-api-key", 401)

    async def works():
        return ["b", "a"]

    assert await cache.get(fails) == ["built-in"]
    assert cache.verified is False

    assert await cache.get(works) == ["a", "b"]
    assert cache.verified is True


async def test_a_providers_own_order_can_be_kept():
    cache = ModelListCache([], "Acme", keep_order=True)

    async def best_first():
        return ["newest", "older", "aaa-oldest"]

    assert await cache.get(best_first) == ["newest", "older", "aaa-oldest"]


@pytest.mark.parametrize(
    ("message", "status", "kind"),
    [
        ("model_not_found", 404, "model"),
        ("Overloaded", 529, "overloaded"),
        ("Too many requests", 429, "rate_limit"),
    ],
    ids=["model", "overloaded", "rate-limit"],
)
def test_a_failed_reply_says_what_kind_of_failure_it_was(message, status, kind):
    """The review loop stops on a used-up allowance without reading the message."""
    chunk = _Provider()._handle_stream_error(_Refused(message, status), model="big")

    assert chunk.finish_reason == "error"
    assert chunk.error_kind == kind
