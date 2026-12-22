"""Turning a provider failure into something a person can act on.

Every provider used to word its own failures: one showed the raw 429
JSON, another said "HTTP 403", a third had a friendly paragraph for
rate limits but not for an expired key. This module is the one place
that decides what went wrong and what to say about it, so "your key was
rejected", "the account is out of credit" and "you are being rate
limited" read the same whichever provider they came from.

``classify`` looks at the exception type, the HTTP status when there is
one, and the provider's own message. It imports no SDK: the checks are
by status code, class name and text, so it works for the OpenAI,
Anthropic and Google SDKs, raw ``httpx`` errors and the Claude Code
CLI's messages alike.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from enum import Enum

from polyglot_ai.core.security import sanitize_error


class ErrorKind(str, Enum):
    AUTH = "auth"  # key rejected, signed out, session expired
    PERMISSION = "permission"  # signed in, but not allowed to do this
    BILLING = "billing"  # no credit, quota used up, no payment method
    USAGE_LIMIT = "usage_limit"  # a subscription's allowance is used up
    RATE_LIMIT = "rate_limit"  # too many requests for now
    MODEL = "model"  # the model doesn't exist or isn't on this account
    CONTEXT = "context"  # the conversation is too long for the model
    OVERLOADED = "overloaded"  # the provider's side is failing
    NETWORK = "network"  # couldn't connect, or the connection dropped
    TIMEOUT = "timeout"
    REQUEST = "request"  # the provider refused the request as sent
    UNKNOWN = "unknown"


class HTTPStatusError(Exception):
    """A provider answered with an error status (for clients that speak raw HTTP)."""

    def __init__(self, status_code: int, body: str = "") -> None:
        self.status_code = status_code
        self.body = body
        super().__init__(f"HTTP {status_code}: {body[:500]}" if body else f"HTTP {status_code}")


#: Failures that say the sign-in itself is not usable.
SIGN_IN_KINDS = frozenset({ErrorKind.AUTH})

#: Failures worth a warning in the log, not a stack trace: they are the
#: provider or the network doing what it sometimes does.
EXPECTED_KINDS = frozenset(
    {
        ErrorKind.AUTH,
        ErrorKind.PERMISSION,
        ErrorKind.BILLING,
        ErrorKind.USAGE_LIMIT,
        ErrorKind.RATE_LIMIT,
        ErrorKind.MODEL,
        ErrorKind.CONTEXT,
        ErrorKind.OVERLOADED,
        ErrorKind.NETWORK,
        ErrorKind.TIMEOUT,
    }
)


@dataclass(frozen=True)
class ProviderError:
    """One failure, already worded."""

    kind: ErrorKind
    provider: str  # display name, e.g. "Anthropic"
    title: str  # what happened, one sentence
    advice: str  # what to do about it
    detail: str = ""  # the provider's own words, sanitised and trimmed
    summary: str = ""  # a few words, for toasts and status labels
    status: int | None = None

    @property
    def label(self) -> str:
        """Two or three words, for a narrow status column."""
        if self.kind is ErrorKind.AUTH:
            return "Key rejected" if "API key" in self.title else "Not signed in"
        return _LABELS[self.kind]

    def to_markdown(self) -> str:
        """The message as it appears in the chat, under any partial reply."""
        if self.kind is ErrorKind.UNKNOWN:
            return f"\n\n**Error:** {self.detail or self.title}"
        text = f"\n\n**{self.title}**\n\n{self.advice}"
        if self.detail and self.kind in _KINDS_THAT_QUOTE_THE_PROVIDER:
            text += f"\n\n> {self.detail}"
        return text


_LABELS = {
    ErrorKind.PERMISSION: "Access denied",
    ErrorKind.BILLING: "No credit",
    ErrorKind.USAGE_LIMIT: "Limit reached",
    ErrorKind.RATE_LIMIT: "Rate limited",
    ErrorKind.MODEL: "No model access",
    ErrorKind.CONTEXT: "Too long",
    ErrorKind.OVERLOADED: "Provider error",
    ErrorKind.NETWORK: "No connection",
    ErrorKind.TIMEOUT: "Timed out",
    ErrorKind.REQUEST: "Rejected",
    ErrorKind.UNKNOWN: "Failed",
}

# The provider's message says something the title can't: which limit,
# when it resets, which parameter was refused.
_KINDS_THAT_QUOTE_THE_PROVIDER = frozenset(
    {
        ErrorKind.AUTH,
        ErrorKind.PERMISSION,
        ErrorKind.BILLING,
        ErrorKind.USAGE_LIMIT,
        ErrorKind.MODEL,
        ErrorKind.REQUEST,
        ErrorKind.OVERLOADED,
    }
)

_CONTEXT = (
    "context length",
    "context_length",
    "context window",
    "prompt is too long",
    "input is too long",
    "too many tokens",
    "maximum context",
    "exceeds the maximum number of tokens",
)
_BILLING = (
    "credit balance",
    "insufficient_quota",
    "exceeded your current quota",
    "insufficient balance",
    "payment required",
    "purchase credits",
)
# A rate-limit message can mention billing too ("raise your limit by
# adding a payment method"), so this word only counts once the message
# has been found not to be about a rate limit.
_BILLING_IF_NOTHING_ELSE = ("billing",)
_USAGE_LIMIT = (
    "usage limit",
    "usage_limit",
    "hit your limit",
    "out of extra usage",
    "weekly limit",
    "5-hour limit",
)
_RATE_LIMIT = (
    "rate limit",
    "rate_limit",
    "ratelimit",
    "too many requests",
    "resource_exhausted",
    "resource has been exhausted",
)
_AUTH = (
    "invalid x-api-key",
    "invalid_api_key",
    "invalid api key",
    "incorrect api key",
    "api key not valid",
    "api_key_invalid",
    "authentication_error",
    "authentication failed",
    "authentication required",
    "unauthenticated",
    "unauthorized",
    "not logged in",
    "not signed in",
    "/login",
    "session expired",
    "token has expired",
    "token expired",
    "sign in with",
    "sign in to",
)
# Enough on their own to say "this model, on this account".
_MODEL = (
    "model_not_found",
    "model not found",
    "model not exist",
    "no such model",
    "unknown model",
    "invalid model",
    "issue with the selected model",
    "access to model",
    "access to the model",
)
# Only mean that when the message is about a model. Kept narrow on
# purpose: "temperature is not supported with this model" is a refused
# parameter, not a missing model, and a model wrongly judged missing is
# hidden from the picker.
_MODEL_WHEN_ABOUT_A_MODEL = (
    "does not exist",
    "not_found_error",
    "not supported when using",
    "not have access",
)
_OVERLOADED = (
    "overloaded",
    "service unavailable",
    "internal server error",
    "bad gateway",
    "server_error",
    "server had an error",
)

# For failures that arrive as text (a CLI's stderr, a stored message)
# rather than as an exception whose type says it.
_NETWORK = (
    "connection error",
    "connection refused",
    "connection reset",
    "connection dropped",
    "connection lost",
    "unable to connect",
    "network is unreachable",
    "name resolution",
    "getaddrinfo",
)

_NETWORK_CLASSES = frozenset(
    {
        "APIConnectionError",
        "ConnectError",
        "ReadError",
        "WriteError",
        "NetworkError",
        "TransportError",
        "RemoteProtocolError",
        "ProtocolError",
        "ClientConnectorError",
        "ServerDisconnectedError",
    }
)

_STATUS_IN_TEXT = re.compile(r"(?:Error code:|HTTP)\s*(\d{3})\b|^\s*(\d{3})\s+[A-Z_]{4,}")
# The human-readable part of an SDK error, which otherwise reads
# ``Error code: 400 - {'type': 'error', 'error': {'message': '...'}}``.
_MESSAGE_IN_BODY = re.compile(
    r"""["'](?:message|detail)["']\s*:\s*(["'])(?P<message>(?:\\.|(?!\1).)+)\1"""
)
_HTTP_PREFIX = re.compile(r"^HTTP \d{3}:?\s*")
_DETAIL_LIMIT = 300


def _class_names(error: BaseException) -> set[str]:
    return {cls.__name__ for cls in type(error).__mro__}


def _status_of(error: BaseException | str, text: str) -> int | None:
    if not isinstance(error, str):
        for attr in ("status_code", "code", "status"):
            value = getattr(error, attr, None)
            if isinstance(value, int) and 100 <= value <= 599:
                return value
    match = _STATUS_IN_TEXT.search(text)
    if match:
        return int(match.group(1) or match.group(2))
    return None


def _retry_after(error: BaseException | str) -> int | None:
    headers = getattr(getattr(error, "response", None), "headers", None)
    if headers is None:
        return None
    try:
        value = str(headers.get("retry-after", "") or "")
    except Exception:
        return None
    return int(value) if value.isdecimal() else None


def _detail(text: str) -> str:
    """The provider's own sentence, without the JSON around it."""
    match = _MESSAGE_IN_BODY.search(text)
    message = match.group("message") if match else _HTTP_PREFIX.sub("", text)
    if "<html" in message.lower() or "<!doctype" in message.lower():
        # A gateway's error page: nothing in it is meant to be read here.
        return ""
    message = sanitize_error(" ".join(message.split()))
    if len(message) > _DETAIL_LIMIT:
        message = message[: _DETAIL_LIMIT - 1].rstrip() + "…"
    return message


def _kind(error: BaseException | str, text: str, status: int | None, subscription: bool):
    lower = text.lower()

    def says(phrases: tuple[str, ...]) -> bool:
        return any(phrase in lower for phrase in phrases)

    if not isinstance(error, str):
        names = _class_names(error)
        if isinstance(error, (asyncio.TimeoutError, TimeoutError)) or any(
            "Timeout" in name for name in names
        ):
            return ErrorKind.TIMEOUT
        if isinstance(error, ConnectionError) or names & _NETWORK_CLASSES:
            return ErrorKind.NETWORK
        # The SDKs name these the same; the status is usually there too,
        # but not on an error built without a response.
        if status is None:
            if "RateLimitError" in names:
                status = 429
            elif "AuthenticationError" in names:
                status = 401
            elif "PermissionDeniedError" in names:
                status = 403

    if status == 413 or says(_CONTEXT):
        return ErrorKind.CONTEXT
    # On a subscription, "quota" is the plan's allowance, not a balance.
    if says(_USAGE_LIMIT) or (subscription and ("limit reached" in lower or "quota" in lower)):
        return ErrorKind.USAGE_LIMIT
    if status == 402 or says(_BILLING):
        return ErrorKind.BILLING
    if status == 429 or says(_RATE_LIMIT):
        return ErrorKind.RATE_LIMIT
    if says(_BILLING_IF_NOTHING_ELSE):
        return ErrorKind.BILLING
    if status == 401 or says(_AUTH):
        return ErrorKind.AUTH
    about_a_model = "model" in lower
    if says(_MODEL) or (about_a_model and (status == 404 or says(_MODEL_WHEN_ABOUT_A_MODEL))):
        return ErrorKind.MODEL
    if status == 403 or "permission" in lower or "access denied" in lower:
        return ErrorKind.PERMISSION
    if (status is not None and status >= 500) or says(_OVERLOADED):
        return ErrorKind.OVERLOADED
    if "timed out" in lower or "timeout" in lower:
        return ErrorKind.TIMEOUT
    if says(_NETWORK):
        return ErrorKind.NETWORK
    if status in (400, 404, 409, 422):
        return ErrorKind.REQUEST
    return ErrorKind.UNKNOWN


def classify(
    error: BaseException | str,
    *,
    provider: str,
    subscription: bool = False,
    status: int | None = None,
    model: str = "",
) -> ProviderError:
    """Work out what kind of failure this is and how to say it.

    ``provider`` is the display name. ``subscription`` is True for a
    provider the user signs in to: its failures are about a sign-in and
    a plan, not a key and a balance. ``status`` is the HTTP status when
    the caller has it and the error doesn't carry it. ``model`` names
    the model in the message when the failure is about one.
    """
    text = str(error or "").strip()
    if status is None:
        status = _status_of(error, text)
    kind = _kind(error, text, status, subscription)
    detail = _detail(text) if text else ""
    title, advice, summary = _wording(kind, provider, subscription, model, _retry_after(error))
    if kind is ErrorKind.UNKNOWN:
        summary = detail or summary
    return ProviderError(
        kind=kind,
        provider=provider,
        title=title,
        advice=advice,
        detail=detail,
        summary=summary,
        status=status,
    )


_SWITCH = "switch to a different provider in the model picker"


def _wording(
    kind: ErrorKind, provider: str, subscription: bool, model: str, retry_after: int | None
) -> tuple[str, str, str]:
    """``(title, advice, summary)`` for a kind of failure."""
    if kind is ErrorKind.AUTH:
        if subscription:
            return (
                f"{provider} isn't signed in.",
                "Open Settings → Accounts and sign in again. If you were signed in, "
                "the session has expired or was signed out elsewhere.",
                f"{provider} is not signed in",
            )
        return (
            f"{provider} rejected the API key.",
            f"Open Settings → Accounts, paste a current {provider} key and press Test. "
            "Keys stop working when they are revoked, rotated or copied incompletely.",
            f"{provider} rejected the API key",
        )
    if kind is ErrorKind.PERMISSION:
        return (
            f"{provider} denied access.",
            "The account is recognised but isn't allowed to make this request. "
            "Check the plan, organisation or project permissions with the provider."
            if not subscription
            else "The sign-in is recognised but the plan doesn't allow this request. "
            "Check the subscription with the provider.",
            f"{provider} denied access",
        )
    if kind is ErrorKind.BILLING:
        return (
            f"{provider} quota or credit is used up.",
            "The key is valid, but the account behind it has no credit or quota left. "
            f"Add credit on the provider's billing page, or {_SWITCH}.",
            f"{provider} is out of credit",
        )
    if kind is ErrorKind.USAGE_LIMIT:
        return (
            f"{provider} usage limit reached.",
            "Your plan's allowance is used up for now and resets on its own. "
            f"Until then, pick another model or {_SWITCH}.",
            f"{provider} usage limit reached",
        )
    if kind is ErrorKind.RATE_LIMIT:
        wait = f" The provider asks for {retry_after} seconds." if retry_after else ""
        return (
            f"{provider} rate limit reached.",
            f"Too many requests in a short time.{wait} Wait a minute and try again, "
            f"or {_SWITCH} for now. Limits are shared by every app using the same account.",
            f"{provider} rate limit reached",
        )
    if kind is ErrorKind.MODEL:
        name = f"`{model}`" if model else "This model"
        return (
            f"{name} isn't available on this {provider} account.",
            "Pick another model. A model your account can't use is hidden from the "
            "picker from now on; Check in Settings → Accounts tries it again.",
            f"{provider}: model not available",
        )
    if kind is ErrorKind.CONTEXT:
        return (
            "This conversation is too long for the model.",
            "Start a new chat, or pick a model with a larger context window. "
            "Large attachments and long tool results count toward the limit.",
            f"{provider}: conversation too long",
        )
    if kind is ErrorKind.OVERLOADED:
        return (
            f"{provider} is having trouble right now.",
            "The provider reported a server error or is overloaded. Nothing is wrong "
            f"on your side: try again in a moment, or {_SWITCH}.",
            f"{provider} server error",
        )
    if kind is ErrorKind.NETWORK:
        return (
            f"Couldn't finish reading the response from {provider}.",
            "The connection failed or dropped before the reply was complete. "
            "Any text above this line is what arrived; the rest didn't. "
            "Send the prompt again (your message is kept in the conversation), "
            f"and if it keeps failing check your network or {_SWITCH}.",
            f"{provider} connection dropped",
        )
    if kind is ErrorKind.TIMEOUT:
        return (
            f"{provider} took too long to answer.",
            "No reply arrived in time. Try again; if it keeps happening, a shorter "
            f"prompt or a faster model helps, or {_SWITCH}.",
            f"{provider} timed out",
        )
    if kind is ErrorKind.REQUEST:
        return (
            f"{provider} rejected the request.",
            "The provider refused the request as it was sent. Its reason is below; "
            "another model may accept it.",
            f"{provider} rejected the request",
        )
    return (f"{provider} error.", "", f"{provider} error")
