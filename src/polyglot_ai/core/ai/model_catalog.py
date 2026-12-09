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
        "claude-opus-4-8",
        "anthropic",
        "Claude Opus 4.8",
        "Latest Claude flagship",
        5.0,
        25.0,
        reasoning=True,
    ),
    ModelInfo(
        "claude-sonnet-5",
        "anthropic",
        "Claude Sonnet 5",
        "Near-Opus quality at Sonnet cost",
        3.0,
        15.0,
        reasoning=True,
    ),
    ModelInfo(
        "claude-opus-4-7",
        "anthropic",
        "Claude Opus 4.7",
        "Previous flagship — still strong",
        18.0,
        90.0,
        reasoning=True,
    ),
    ModelInfo(
        "claude-sonnet-4-6",
        "anthropic",
        "Claude Sonnet 4.6",
        "Most efficient for everyday tasks",
        3.0,
        15.0,
    ),
    ModelInfo(
        "claude-opus-4-6",
        "anthropic",
        "Claude Opus 4.6",
        "Older flagship",
        15.0,
        75.0,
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


def display_name(model: str) -> str:
    """The friendly name, or the raw id for a model not in the table."""
    known = get(model)
    return known.name if known else bare_id(model or "")


def description(model: str) -> str:
    known = get(model)
    if known:
        return known.desc
    base = base_of(model)
    return f"Dated snapshot of {base.name}" if base else ""


def capabilities(model: str) -> dict[str, bool]:
    """``vision`` / ``tools`` / ``reasoning`` / ``fast`` for a model.

    A dated snapshot has its base model's capabilities. A model the
    table has never heard of gets all four ``False``: the chat panel
    then keeps images out of the request rather than send them to a
    model that may reject them.
    """
    known = base_of(model)
    return {
        "vision": bool(known and known.vision),
        "tools": bool(known and known.tools),
        "reasoning": bool(known and known.reasoning),
        "fast": bool(known and known.fast),
    }


def cost_per_million(model: str) -> tuple[float, float] | None:
    """(input, output) in USD per 1M tokens, or ``None`` when unknown."""
    known = base_of(model)
    return (known.input_cost, known.output_cost) if known else None


def estimate_cost(model: str, tokens_in: int, tokens_out: int) -> float:
    """Estimated spend in USD; unknown models use ``FALLBACK_COST``."""
    cost_in, cost_out = cost_per_million(model) or FALLBACK_COST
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
