"""One wording for every provider's failures (``core/ai/errors.py``).

The classifier decides the kind of failure from the HTTP status, the
exception's class and the provider's own text. These pin the messages
people actually hit, quoted from each provider, to the kind they should
be read as: a wrong kind means wrong advice ("add credit" for a key
that was merely rate limited).
"""

from __future__ import annotations

import asyncio

import pytest

from polyglot_ai.core.ai.errors import ErrorKind, HTTPStatusError, classify


class _SdkError(Exception):
    """Stands in for an SDK error: a message and an HTTP status."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


def _kind(error, **kw) -> ErrorKind:
    return classify(error, provider="Acme", **kw).kind


@pytest.mark.parametrize(
    "status, text, kind",
    [
        # ── a key that isn't accepted ──
        (401, "Error code: 401 - {'error': {'message': 'invalid x-api-key'}}", ErrorKind.AUTH),
        (401, "Incorrect API key provided: sk-abc. You can find your key at …", ErrorKind.AUTH),
        (400, "API key not valid. Please pass a valid API key.", ErrorKind.AUTH),
        (None, "Invalid API key · Please run /login", ErrorKind.AUTH),
        # ── a valid key with nothing behind it ──
        (
            400,
            "Your credit balance is too low to access the Anthropic API. "
            "Please go to Plans & Billing to upgrade or purchase credits.",
            ErrorKind.BILLING,
        ),
        (
            429,
            "You exceeded your current quota, please check your plan and billing details.",
            ErrorKind.BILLING,
        ),
        (402, "Insufficient Balance", ErrorKind.BILLING),
        # ── too many requests for now ──
        (429, "Rate limit reached for requests", ErrorKind.RATE_LIMIT),
        (None, "429 RESOURCE_EXHAUSTED. Resource has been exhausted", ErrorKind.RATE_LIMIT),
        (
            # Mentions billing, but is a rate limit: waiting fixes it.
            429,
            "Rate limit reached for gpt-5 in organization org-1 on tokens per min. "
            "You can increase your rate limit by adding a payment method to your "
            "account at https://platform.openai.com/account/billing.",
            ErrorKind.RATE_LIMIT,
        ),
        # ── a subscription's allowance ──
        (429, '{"error": {"type": "usage_limit_reached"}}', ErrorKind.USAGE_LIMIT),
        (None, "Claude usage limit reached. Your limit will reset at 3pm.", ErrorKind.USAGE_LIMIT),
        (None, "You've hit your limit · resets 3pm", ErrorKind.USAGE_LIMIT),
        # ── a model the account doesn't have ──
        (
            404,
            "The model `gpt-9` does not exist or you do not have access to it.",
            ErrorKind.MODEL,
        ),
        (404, "not_found_error: model: claude-opus-9", ErrorKind.MODEL),
        (
            400,
            "The 'gpt-5.5' model is not supported when using Codex with a ChatGPT account.",
            ErrorKind.MODEL,
        ),
        (
            None,
            "There's an issue with the selected model (claude-x). It may not exist "
            "or you may not have access to it.",
            ErrorKind.MODEL,
        ),
        (400, "Model Not Exist", ErrorKind.MODEL),
        # ── the rest ──
        (403, "Your organisation has disabled this feature", ErrorKind.PERMISSION),
        (529, "Overloaded", ErrorKind.OVERLOADED),
        (503, "upstream connect error", ErrorKind.OVERLOADED),
        (400, "prompt is too long: 250000 tokens > 200000 maximum", ErrorKind.CONTEXT),
        (400, "messages.0.content: Input should be a valid list", ErrorKind.REQUEST),
        (None, "something else broke", ErrorKind.UNKNOWN),
    ],
)
def test_provider_messages_are_read_as_the_right_kind(status, text, kind):
    assert _kind(_SdkError(text, status)) is kind
    # The same answer when only the text survives (a CLI's output, a log line).
    assert _kind(f"HTTP {status}: {text}" if status else text) is kind


def test_a_refused_parameter_is_not_a_missing_model():
    """A model wrongly judged missing gets hidden from the picker."""
    error = _SdkError("Unsupported parameter: 'temperature' is not supported with this model.", 400)

    assert _kind(error) is ErrorKind.REQUEST


def test_network_and_timeout_are_told_apart_by_type():
    class ReadError(Exception):  # what httpx calls a dropped stream
        pass

    class APITimeoutError(Exception):  # what the SDKs call a timeout
        pass

    assert _kind(ReadError("peer closed connection")) is ErrorKind.NETWORK
    assert _kind(ConnectionResetError("reset")) is ErrorKind.NETWORK
    assert _kind(APITimeoutError("Request timed out.")) is ErrorKind.TIMEOUT
    assert _kind(asyncio.TimeoutError()) is ErrorKind.TIMEOUT


def test_an_sdk_error_without_a_response_is_still_recognised_by_name():
    class RateLimitError(Exception):
        pass

    class AuthenticationError(Exception):
        pass

    assert _kind(RateLimitError("slow down")) is ErrorKind.RATE_LIMIT
    assert _kind(AuthenticationError("nope")) is ErrorKind.AUTH


def test_a_subscription_is_told_to_sign_in_not_to_paste_a_key():
    key = classify(_SdkError("invalid x-api-key", 401), provider="Anthropic")
    plan = classify(
        HTTPStatusError(401, "Session expired"), provider="OpenAI (Subscription)", subscription=True
    )

    assert "rejected the API key" in key.title and key.label == "Key rejected"
    assert "isn't signed in" in plan.title and plan.label == "Not signed in"
    assert "sign in again" in plan.advice


def test_the_message_shows_the_providers_reason_not_its_json():
    error = classify(
        _SdkError(
            "Error code: 400 - {'type': 'error', 'error': {'type': 'invalid_request_error', "
            "'message': 'Your credit balance is too low to access the Anthropic API.'}}",
            400,
        ),
        provider="Anthropic",
    )

    assert error.detail == "Your credit balance is too low to access the Anthropic API."
    text = error.to_markdown()
    assert "**Anthropic quota or credit is used up.**" in text
    assert "> Your credit balance is too low" in text
    assert "invalid_request_error" not in text
    assert error.summary == "Anthropic is out of credit"


def test_a_gateway_error_page_is_not_quoted():
    error = classify(
        HTTPStatusError(502, "<!DOCTYPE html><html><body>Bad gateway</body></html>"),
        provider="OpenAI (Subscription)",
        subscription=True,
    )

    assert error.kind is ErrorKind.OVERLOADED
    assert error.detail == ""
    assert "<html" not in error.to_markdown()


def test_a_rate_limit_passes_on_how_long_to_wait():
    class _Response:
        headers = {"retry-after": "20"}

    error = _SdkError("rate limited", 429)
    error.response = _Response()

    assert "20 seconds" in classify(error, provider="Anthropic").advice


def test_the_model_is_named_when_it_is_the_problem():
    error = classify(_SdkError("model_not_found", 404), provider="OpenAI", model="gpt-9")

    assert error.title == "`gpt-9` isn't available on this OpenAI account."


def test_an_unknown_failure_keeps_the_plain_error_line():
    error = classify(ValueError("something else broke"), provider="Acme")

    assert error.to_markdown() == "\n\n**Error:** something else broke"
    assert error.summary == "something else broke"


def test_secrets_in_a_provider_message_do_not_reach_the_chat():
    error = classify(
        _SdkError("Incorrect API key provided: sk-proj-abcdefghijklmnopqrstuvwxyz123456", 401),
        provider="OpenAI",
    )

    assert "abcdefghijklmnopqrstuvwxyz" not in error.to_markdown()
