"""The one list of models the app knows about.

The chat model picker, Settings → AI, the usage panel and the
providers' offline fallback lists all read this table. They used to
keep a list each, and the lists drifted: a model added to the picker
was missing from Settings, or had no price in the usage panel.

Adding a model is one ``ModelInfo`` entry below. Order matters: within
a provider the newest and strongest model comes first, and that is the
order the picker shows.

Prices are estimates in US dollars per million tokens. Real pricing is
set by each provider and changes; these drive the in-app estimate, not
billing truth.

This module imports nothing from the rest of the app, so anything can
import it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class ModelInfo:
    id: str
    provider: str  # provider family: a key of PROVIDERS
    name: str  # what people call it
    desc: str  # one line on when to pick it
    input_cost: float  # USD per 1M input tokens
    output_cost: float  # USD per 1M output tokens
    vision: bool = True
    tools: bool = True
    reasoning: bool = False
    fast: bool = False


# Provider families, in the order the picker lists them.
PROVIDERS: dict[str, str] = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "google": "Google",
    "deepseek": "DeepSeek",
}

# Sign-in (subscription) providers and the family whose models they serve.
_SUBSCRIPTION_PROVIDERS: dict[str, str] = {
    "openai_oauth": "openai",
    "claude_oauth": "anthropic",
    "gemini_oauth": "google",
}

_MODELS: tuple[ModelInfo, ...] = (
    # ── OpenAI ──
    ModelInfo("gpt-5.6-sol", "openai", "GPT-5.6 Sol", "Latest flagship — most capable", 5.0, 30.0),
    ModelInfo(
        "gpt-5.6-terra", "openai", "GPT-5.6 Terra", "Balanced — half the cost of Sol", 2.5, 15.0
    ),
    ModelInfo(
        "gpt-5.6-luna", "openai", "GPT-5.6 Luna", "Cost-efficient and fast", 1.0, 6.0, fast=True
    ),
    ModelInfo("gpt-5.5", "openai", "GPT-5.5", "Previous flagship — still strong", 12.0, 40.0),
    ModelInfo("gpt-5.4", "openai", "GPT-5.4", "Older flagship", 10.0, 30.0),
    ModelInfo(
        "o4-mini",
        "openai",
        "o4-mini",
        "Efficient reasoning model",
        1.0,
        4.0,
        vision=False,
        reasoning=True,
        fast=True,
    ),
    # ── Anthropic ──
    ModelInfo(
        "claude-opus-5-6",
        "anthropic",
        "Claude Opus 5.6",
        "Latest Claude flagship",
        4.0,
        20.0,
        reasoning=True,
    ),
    ModelInfo(
        "claude-fable-5-2",
        "anthropic",
        "Claude Fable 5.2",
        "For the toughest problems — costs more",
        8.0,
        40.0,
        reasoning=True,
    ),
    ModelInfo(
        "claude-sonnet-5-6",
        "anthropic",
        "Claude Sonnet 5.6",
        "Best balance of speed and intelligence",
        2.0,
        10.0,
        reasoning=True,
    ),
    # Priced for prompts up to 100,000 tokens; longer ones cost five times this.
    ModelInfo(
        "claude-haiku-5-5",
        "anthropic",
        "Claude Haiku 5.5",
        "Fastest and cheapest Claude",
        0.1,
        0.5,
        reasoning=True,
        fast=True,
    ),
    ModelInfo(
        "claude-opus-5-5",
        "anthropic",
        "Claude Opus 5.5",
        "Previous flagship — still strong",
        4.0,
        20.0,
        reasoning=True,
    ),
    ModelInfo(
        "claude-sonnet-5-5",
        "anthropic",
        "Claude Sonnet 5.5",
        "Previous Sonnet",
        2.0,
        10.0,
        reasoning=True,
    ),
    ModelInfo(
        "claude-fable-5-1",
        "anthropic",
        "Claude Fable 5.1",
        "Previous Fable",
        10.0,
        50.0,
        reasoning=True,
    ),
    ModelInfo(
        "claude-opus-5",
        "anthropic",
        "Claude Opus 5",
        "Older flagship",
        5.0,
        25.0,
        reasoning=True,
    ),
    ModelInfo(
        "claude-opus-4-8",
        "anthropic",
        "Claude Opus 4.8",
        "Older flagship",
        5.0,
        25.0,
        reasoning=True,
    ),
    ModelInfo(
        "claude-sonnet-5",
        "anthropic",
        "Claude Sonnet 5",
        "Older Sonnet",
        2.0,
        10.0,
        reasoning=True,
    ),
    ModelInfo(
        "claude-fable-5",
        "anthropic",
        "Claude Fable 5",
        "Older Fable",
        10.0,
        50.0,
        reasoning=True,
    ),
    ModelInfo(
        "claude-opus-4-7",
        "anthropic",
        "Claude Opus 4.7",
        "Older flagship",
        5.0,
        25.0,
        reasoning=True,
    ),
    ModelInfo(
        "claude-sonnet-4-6",
        "anthropic",
        "Claude Sonnet 4.6",
        "Older Sonnet",
        3.0,
        15.0,
        reasoning=True,
    ),
    ModelInfo(
        "claude-opus-4-6",
        "anthropic",
        "Claude Opus 4.6",
        "Older flagship",
        5.0,
        25.0,
        reasoning=True,
    ),
    # ── Google ──
    ModelInfo(
        "gemini-3.1-pro-preview",
        "google",
        "Gemini 3.1 Pro",
        "Most capable Gemini model",
        1.25,
        5.0,
    ),
    ModelInfo(
        "gemini-3-flash-preview",
        "google",
        "Gemini 3 Flash",
        "Fast and efficient",
        0.1,
        0.4,
        fast=True,
    ),
    ModelInfo(
        "gemini-3.1-flash-lite-preview",
        "google",
        "Gemini 3.1 Flash Lite",
        "Lightweight and fast",
        0.05,
        0.2,
        tools=False,
        fast=True,
    ),
    # ── DeepSeek ──
    ModelInfo(
        "deepseek-v4-pro",
        "deepseek",
        "DeepSeek V4 Pro",
        "Flagship V4 — most capable",
        0.5,
        2.0,
        vision=False,
    ),
    ModelInfo(
        "deepseek-v4-flash",
        "deepseek",
        "DeepSeek V4 Flash",
        "Fast V4 — lower cost, lower latency",
        0.1,
        0.4,
        vision=False,
        fast=True,
    ),
)

# What a provider can't do, whichever model it is serving. The Claude
# subscription goes through the Claude Code CLI, which is handed the
# conversation as text: the IDE's tools are offered to the model
# alongside it, but image attachments have no way in.
_PROVIDER_LIMITS: dict[str, frozenset[str]] = {
    "claude_oauth": frozenset({"vision"}),
    # The same goes for the Google account sign-in, which runs through
    # the Antigravity CLI.
    "gemini_oauth": frozenset({"vision"}),
}


@dataclass(frozen=True)
class _Learned:
    """What a provider said about a model the table doesn't list."""

    name: str = ""
    desc: str = ""
    vision: bool | None = None
    tools: bool | None = None


# Filled in while the app runs, from the model lists the subscription
# backends return for the signed-in account. The table above is edited
# by hand and falls behind; these keep a new model from showing up as a
# bare id with no description.
_LEARNED: dict[str, _Learned] = {}

_BY_ID: dict[str, ModelInfo] = {m.id: m for m in _MODELS}
_ORDER: dict[str, int] = {m.id: i for i, m in enumerate(_MODELS)}

# What the usage estimate charges for a model that is not in the table.
FALLBACK_COST: tuple[float, float] = (2.0, 6.0)

# A provider's dated copy of a model: ``claude-opus-4-8-20260115``,
# ``gpt-5.5-2026-03-01``, ``gemini-3-flash-preview-0915``.
_SNAPSHOT_SUFFIX = re.compile(r"^(?P<base>.+?)-(?:\d{4}-\d{2}-\d{2}|\d{8}|\d{4}|latest)$")


def all_models() -> tuple[ModelInfo, ...]:
    return _MODELS


def bare_id(model: str) -> str:
    """``"anthropic:claude-opus-4-8"`` → ``"claude-opus-4-8"``."""
    return model.split(":", 1)[1] if ":" in model else model


def get(model: str) -> ModelInfo | None:
    """The entry for exactly this model, or ``None``."""
    return _BY_ID.get(bare_id(model or ""))


def base_of(model: str) -> ModelInfo | None:
    """The entry this model is, or is a dated snapshot of."""
    model_id = bare_id(model or "")
    known = _BY_ID.get(model_id)
    if known is not None:
        return known
    match = _SNAPSHOT_SUFFIX.match(model_id)
    return _BY_ID.get(match.group("base")) if match else None


def is_snapshot(model: str) -> bool:
    """True for a dated copy of a model that is in the table."""
    return get(model) is None and base_of(model) is not None


def learn(
    model: str,
    *,
    name: str = "",
    desc: str = "",
    vision: bool | None = None,
    tools: bool | None = None,
) -> None:
    """Remember what a provider said about a model.

    The table always wins for a model it lists; this only fills in
    models it has never heard of.
    """
    model_id = bare_id(model or "")
    if model_id and model_id not in _BY_ID:
        _LEARNED[model_id] = _Learned(name.strip(), desc.strip(), vision, tools)


def forget_learned() -> None:
    """Drop everything ``learn`` recorded (for tests)."""
    _LEARNED.clear()


def display_name(model: str) -> str:
    """The friendly name, or the raw id for a model nobody has described."""
    known = get(model)
    if known:
        return known.name
    model_id = bare_id(model or "")
    learned = _LEARNED.get(model_id)
    return learned.name if learned and learned.name else model_id


def description(model: str) -> str:
    known = get(model)
    if known:
        return known.desc
    base = base_of(model)
    if base:
        return f"Dated snapshot of {base.name}"
    learned = _LEARNED.get(bare_id(model or ""))
    return learned.desc if learned else ""


def provider_of(model: str, provider: str | None = None) -> str:
    """The provider a model is being asked for through, or ``""``.

    ``provider`` when given, otherwise the prefix of a
    provider-qualified id (``"claude_oauth:claude-opus-4-8"``).
    """
    if provider:
        return provider
    return model.split(":", 1)[0] if model and ":" in model else ""


def provider_limits(provider: str) -> frozenset[str]:
    """Capabilities this provider can't offer on any model."""
    return _PROVIDER_LIMITS.get(provider, frozenset())


def is_text_only(provider: str) -> bool:
    """True for a provider that takes text in and gives text out, nothing else."""
    return {"tools", "vision"} <= provider_limits(provider)


# Sign-ins served by another program's command-line tool rather than an
# API: each request starts that program and counts against a plan.
_CLI_SIGN_INS = frozenset({"claude_oauth", "gemini_oauth"})


def runs_through_cli(provider: str) -> bool:
    """True for a sign-in that another program's CLI answers for."""
    return provider in _CLI_SIGN_INS


def capabilities(model: str, provider: str | None = None) -> dict[str, bool]:
    """``vision`` / ``tools`` / ``reasoning`` / ``fast`` for a model.

    A dated snapshot has its base model's capabilities. A model the
    table has never heard of gets all four ``False`` (unless its
    provider said otherwise): the chat panel then keeps images out of
    the request rather than send them to a model that may reject them.

    What the provider can't do is taken away on top: pass ``provider``,
    or a provider-qualified ``model``, to have that applied.
    """
    known = base_of(model)
    learned = _LEARNED.get(bare_id(model or "")) if known is None else None
    caps = {
        "vision": bool(known.vision if known else learned and learned.vision),
        "tools": bool(known.tools if known else learned and learned.tools),
        "reasoning": bool(known and known.reasoning),
        "fast": bool(known and known.fast),
    }
    for limit in provider_limits(provider_of(model, provider)):
        caps[limit] = False
    return caps


def supports_tools(model: str, provider: str | None = None) -> bool:
    """Whether tool definitions should be sent with a request to this model.

    Not the same as ``capabilities(...)["tools"]``, which is what the UI
    advertises and so says no for a model it knows nothing about. Here
    an unknown model is given the benefit of the doubt: nearly every
    model calls tools, and one that is merely new must not lose them.
    Tools are held back only when the provider can't pass them on, or
    the table says this model can't call them.
    """
    if "tools" in provider_limits(provider_of(model, provider)):
        return False
    known = base_of(model)
    if known:
        return known.tools
    learned = _LEARNED.get(bare_id(model or ""))
    return learned.tools is not False if learned else True


def cheapest(models: list[str]) -> str | None:
    """The lowest-priced of ``models`` that the table has a price for."""
    priced = [(cost_per_million(m), m) for m in models]
    priced = [(sum(cost), m) for cost, m in priced if cost is not None]
    return min(priced)[1] if priced else None


def cost_per_million(model: str) -> tuple[float, float] | None:
    """(input, output) in USD per 1M tokens, or ``None`` when unknown."""
    known = base_of(model)
    return (known.input_cost, known.output_cost) if known else None


HAIKU_LONG_CONTEXT_THRESHOLD = 100_000


def estimate_cost(model: str, tokens_in: int, tokens_out: int) -> float:
    """Estimated USD for one request, including any long-context rate."""
    long = tokens_in > HAIKU_LONG_CONTEXT_THRESHOLD
    return estimate_total_cost(
        model, tokens_in, tokens_out, tokens_in if long else 0, tokens_out if long else 0
    )


def estimate_total_cost(
    model: str, tokens_in: int, tokens_out: int, long_in: int, long_out: int
) -> float:
    """Price totals with the subset from requests above the Haiku threshold."""
    cost_in, cost_out = cost_per_million(model) or FALLBACK_COST
    known = base_of(model)
    if known and known.id == "claude-haiku-5-5":
        # Both directions of the entire long request are billed at 5x.
        tokens_in += 4 * long_in
        tokens_out += 4 * long_out
    return (tokens_in / 1_000_000) * cost_in + (tokens_out / 1_000_000) * cost_out


def _money(amount: float) -> str:
    if amount == int(amount):
        return f"${int(amount)}"
    return f"${amount:.2f}"


def price_label(model: str) -> str:
    """``"$5 / $25"`` (input / output per 1M tokens), or ``""``."""
    cost = cost_per_million(model)
    if cost is None:
        return ""
    return f"{_money(cost[0])} / {_money(cost[1])}"


def provider_family(provider_name: str) -> str:
    """The family a registered provider belongs to.

    ``claude_oauth`` serves the same models as ``anthropic``; a provider
    the table doesn't know is its own family.
    """
    return _SUBSCRIPTION_PROVIDERS.get(provider_name, provider_name)


def is_subscription(provider_name: str) -> bool:
    """True for a provider the user signs in to instead of pasting a key."""
    return provider_name in _SUBSCRIPTION_PROVIDERS


_SUBSCRIPTION_LABELS = {
    "openai_oauth": "ChatGPT subscription",
    "claude_oauth": "Claude subscription",
    "gemini_oauth": "Google sign-in",
}


def paid_alternative(provider_name: str) -> str:
    """What to pick instead of a sign-in, to get what it can't do here."""
    family = PROVIDERS.get(provider_family(provider_name), "")
    if provider_name == "gemini_oauth":
        # Antigravity names its models differently from the Gemini API.
        return f"a Gemini model under {family} (API key)"
    return f"the same model under {family} (API key)"


def subscription_label(provider_name: str) -> str:
    """How to name a subscription in a sentence, even when it isn't connected."""
    return _SUBSCRIPTION_LABELS.get(provider_name, "subscription")


def default_models(provider: str) -> list[str]:
    """Model ids for a provider family, best first."""
    family = provider_family(provider)
    return [m.id for m in _MODELS if m.provider == family]


def _natural_key(text: str) -> list:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text)]


def sort_models(model_ids: list[str]) -> list[str]:
    """Known models in table order, then the rest, newest-looking first.

    Providers return their model list alphabetically, which puts
    ``claude-opus-4-6`` above ``claude-opus-4-8``. Unknown ids are
    sorted so higher version numbers come first.
    """
    known = sorted((m for m in model_ids if m in _ORDER), key=_ORDER.__getitem__)
    unknown = sorted((m for m in model_ids if m not in _ORDER), key=_natural_key, reverse=True)
    return known + unknown
