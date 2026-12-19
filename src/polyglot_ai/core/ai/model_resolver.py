"""Resolve a pinned model ID or a family spec against the current account.

Family choices support subscription-first (default), featured-first and
catalogue/version ordering. The last is a heuristic for recency. Exact
choices preserve the connection. Both roles require tool support.
The UI supplies options and retains the chosen IDs through resume.

Nothing here imports from the UI: an option is anything with
``provider``, ``model_id``, ``featured`` and ``full_id``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from polyglot_ai.core.ai import model_catalog

PREFIX = "latest:"
FAST = "fast"

#: Words in a model id that mark a quick, cheap tier.
_FAST_WORDS = frozenset({"mini", "nano", "flash", "lite", "haiku", "fast", "turbo"})
#: Words that mark a model not yet released for general use.
_PREVIEW_WORDS = ("preview", "experimental", "exp-", "-exp", "beta", "alpha")

#: How each family is named to people.
_FAMILY_NAMES = {
    "anthropic": "Claude",
    "openai": "GPT",
    "google": "Gemini",
    "deepseek": "DeepSeek",
}


class Option(Protocol):
    provider: str
    model_id: str
    featured: bool | None

    @property
    def full_id(self) -> str: ...


@dataclass(frozen=True)
class Resolved:
    spec: str
    full_id: str
    #: One line on why this model, for the setup panel and the report.
    reason: str


def is_latest(spec: str) -> bool:
    return (spec or "").startswith(PREFIX)


def parse(spec: str) -> tuple[str, str] | None:
    """``"latest:openai:fast"`` → ``("openai", "fast")``; None if not a family spec."""
    if not is_latest(spec):
        return None
    parts = spec[len(PREFIX) :].split(":")
    family = parts[0].strip().lower()
    tier = parts[1].strip().lower() if len(parts) > 1 else ""
    if family not in model_catalog.PROVIDERS or tier not in ("", FAST) or len(parts) > 2:
        return None
    return family, tier


def spec_for(family: str, *, fast: bool = False) -> str:
    return f"{PREFIX}{family}" + (f":{FAST}" if fast else "")


def label(spec: str) -> str:
    """``"latest:anthropic"`` → ``"Latest Claude"``; an exact id is named as the model."""
    parsed = parse(spec)
    if parsed is None:
        return model_catalog.display_name(spec) if spec else ""
    family, tier = parsed
    name = _FAMILY_NAMES.get(family, model_catalog.PROVIDERS.get(family, family))
    return f"Latest {name}" + (" (fast)" if tier == FAST else "")


def family_of(full_id: str) -> str:
    """The family of a provider-qualified id: ``claude_oauth:…`` → ``anthropic``."""
    return model_catalog.provider_family(model_catalog.provider_of(full_id))


def families(options: list[Option]) -> list[str]:
    """Families with at least one model on offer, in the catalogue's order."""
    present = {model_catalog.provider_family(o.provider) for o in options}
    return [f for f in model_catalog.PROVIDERS if f in present]


def _words(model_id: str) -> set[str]:
    return set(re.split(r"[-._:/]", model_id.lower()))


def _is_fast(model_id: str, provider: str) -> bool:
    if model_catalog.capabilities(model_id, provider).get("fast"):
        return True
    return bool(_words(model_id) & _FAST_WORDS)


def _is_preview(model_id: str) -> bool:
    lowered = model_id.lower()
    return any(word in lowered for word in _PREVIEW_WORDS)


def _line_and_version(model_id: str) -> tuple[str, tuple[int, ...]]:
    """``"claude-opus-4-8"`` → ``("claude-opus", (4, 8))``; ``"gpt-5.6-sol"`` → ``("gpt-sol", (5, 6))``.

    A dated snapshot is measured as the model it is a copy of.
    """
    base = model_catalog.base_of(model_id)
    model_id = base.id if base is not None else model_id
    parts = re.split(r"[-._]", model_id.lower())
    version = tuple(int(p) for p in parts if p.isdigit())
    line = "-".join(p for p in parts if p and not p.isdigit())
    return line, version


def newest_first(model_ids: list[str]) -> list[str]:
    """Catalogue order, with uncatalogued newer versions placed above their elders.

    An uncatalogued id goes above a catalogued one of its own line with a
    lower version, or of any line with a lower major version. With no
    version to go by, it goes after the catalogued models.
    """
    known = model_catalog.sort_models([m for m in model_ids if model_catalog.base_of(m)])
    order = list(known)
    for model_id in sorted(
        (m for m in model_ids if model_catalog.base_of(m) is None),
        key=model_catalog._natural_key,
        reverse=True,
    ):
        line, version = _line_and_version(model_id)
        place = len(order)
        for index, other in enumerate(order):
            other_line, other_version = _line_and_version(other)
            if other_line == line and version > other_version:
                place = index
                break
            # A new line with a higher major version (``gpt-6`` against
            # ``gpt-5.6-sol``) is a newer generation, not an odd name to
            # put last.
            if version[:1] and other_version[:1] and version[0] > other_version[0]:
                place = index
                break
        order.insert(place, model_id)
    return order


def _rank(candidates: list[Option], prefer_subscription: bool) -> list[Option]:
    by_provider: dict[str, list[Option]] = {}
    for option in candidates:
        by_provider.setdefault(option.provider, []).append(option)

    keyed = []
    for provider, options in by_provider.items():
        curated = any(o.featured is not None for o in options)
        if curated:
            # The provider's own order: its recommended model first.
            order = {o.model_id: i for i, o in enumerate(options)}
        else:
            order = {m: i for i, m in enumerate(newest_first([o.model_id for o in options]))}
        subscription = model_catalog.is_subscription(provider)
        for option in options:
            featured = {True: 0, None: 1, False: 2}[option.featured]
            keyed.append(
                (
                    (0 if subscription == prefer_subscription else 1),
                    featured,
                    order[option.model_id],
                    option.full_id,
                    option,
                )
            )
    keyed.sort(key=lambda item: item[:4])
    return [item[-1] for item in keyed]


def resolve(
    spec: str,
    options: list[Option],
    *,
    needs_tools: bool = True,
    prefer_subscription: bool = True,
    policy: str = "subscription",
) -> Resolved | None:
    """The model ``spec`` means among ``options``, or None if there is none.

    An exact, provider-qualified id resolves to itself when it is on
    offer. A bare model id resolves the way the model picker would.
    """
    spec = (spec or "").strip()
    if needs_tools:
        options = [o for o in options if model_catalog.supports_tools(o.model_id, o.provider)]
    parsed = parse(spec)
    if parsed is None:
        if is_latest(spec):
            return None
        for option in options:
            if option.full_id == spec:
                return Resolved(spec, spec, "chosen")
        bare = [o for o in options if o.model_id == spec]
        if bare:
            best = _rank(bare, prefer_subscription)[0]
            return Resolved(spec, best.full_id, "chosen")
        return None

    family, tier = parsed
    candidates = [o for o in options if model_catalog.provider_family(o.provider) == family]
    if not candidates:
        return None
    released = [o for o in candidates if not _is_preview(o.model_id)]
    candidates = released or candidates
    in_tier = [o for o in candidates if _is_fast(o.model_id, o.provider) == (tier == FAST)]
    candidates = in_tier or candidates
    ranked = _rank(candidates, prefer_subscription)
    if policy == "latest":
        order = newest_first(list(dict.fromkeys(o.model_id for o in ranked)))
        ranked.sort(key=lambda o: order.index(o.model_id))
    elif policy == "recommended":
        ranked.sort(key=lambda o: o.featured is not True)
    best = ranked[0]

    how = "subscription" if model_catalog.is_subscription(best.provider) else "API key"
    kind = "quick model" if tier == FAST else "model"
    name = _FAMILY_NAMES.get(family, family)
    return Resolved(spec, best.full_id, f"{policy} {name} {kind} on this account, by {how}")
