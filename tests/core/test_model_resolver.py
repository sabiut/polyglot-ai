"""``latest:<family>``: which model "the newest Claude" means for this account.

Resolved from what the providers serve now, so a model released after
this build is picked up. Pinned here: a curating provider's own order is
trusted; otherwise the catalogue's order, with uncatalogued newer
versions placed above their elders (``sort_models`` alone would rank
them last); subscriptions before API keys; tools required; previews
only as a last resort; and the fast tier kept apart.
"""

from __future__ import annotations

import pytest

from polyglot_ai.core.ai import model_resolver
from polyglot_ai.core.ai.model_resolver import (
    family_of,
    families,
    label,
    newest_first,
    parse,
    resolve,
    spec_for,
)
from polyglot_ai.ui.widgets.model_picker import ModelOption


def _opt(provider: str, model: str, featured=None) -> ModelOption:
    return ModelOption(provider, provider, model, featured)


# ── Specs ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("spec", "parsed"),
    [
        ("latest:anthropic", ("anthropic", "")),
        ("latest:openai:fast", ("openai", "fast")),
        ("latest:GOOGLE", ("google", "")),
        ("latest:nobody", None),
        ("latest:openai:huge", None),
        ("latest:openai:fast:x", None),
        ("claude_oauth:claude-opus-4-8", None),
    ],
)
def test_specs_are_parsed(spec, parsed):
    assert parse(spec) == parsed


def test_specs_are_named_for_people():
    assert label("latest:anthropic") == "Latest Claude"
    assert label("latest:openai:fast") == "Latest GPT (fast)"
    assert label("latest:google") == "Latest Gemini"
    assert spec_for("deepseek", fast=True) == "latest:deepseek:fast"


def test_the_family_of_a_subscription_model_is_its_makers():
    assert family_of("claude_oauth:claude-opus-4-8") == "anthropic"
    assert family_of("openai_oauth:gpt-5.6-sol") == "openai"
    assert family_of("anthropic:claude-opus-4-8") == "anthropic"


def test_families_on_offer_in_catalogue_order():
    options = [
        _opt("gemini_oauth", "gemini-3.1-pro-preview"),
        _opt("claude_oauth", "claude-opus-4-8"),
    ]
    assert families(options) == ["anthropic", "google"]


# ── Newest ──────────────────────────────────────────────────────────


def test_an_uncatalogued_newer_version_ranks_above_its_elder():
    ids = ["claude-opus-4-8", "claude-sonnet-4-6", "claude-opus-5-6"]
    assert newest_first(ids)[0] == "claude-opus-5-6"


def test_an_uncatalogued_older_version_ranks_below():
    ids = ["claude-opus-4-8", "claude-opus-4-1"]
    order = newest_first(ids)
    assert order.index("claude-opus-4-8") < order.index("claude-opus-4-1")


def test_a_wholly_new_line_without_a_relative_goes_after_known_models():
    order = newest_first(["claude-opus-4-8", "claude-wombat-1"])
    assert order == ["claude-opus-4-8", "claude-wombat-1"]


def test_versions_compare_as_numbers_not_text():
    order = newest_first(["gpt-5.6-sol", "gpt-5.10-sol"])
    assert order[0] == "gpt-5.10-sol"


def test_without_curation_the_newest_catalogued_model_wins():
    options = [
        _opt("anthropic", "claude-sonnet-4-6"),
        _opt("anthropic", "claude-opus-4-8"),
        _opt("anthropic", "claude-opus-4-6"),
    ]
    assert resolve("latest:anthropic", options).full_id == "anthropic:claude-opus-4-8"


def test_a_model_released_after_this_build_is_picked_up():
    options = [_opt("anthropic", "claude-opus-4-8"), _opt("anthropic", "claude-opus-5-6")]
    assert resolve("latest:anthropic", options).full_id == "anthropic:claude-opus-5-6"


def test_a_curating_provider_is_trusted_in_its_own_order():
    """The Claude subscription lists its recommended model first, catalogued or not."""
    options = [
        _opt("claude_oauth", "claude-fable-5-2", featured=True),
        _opt("claude_oauth", "claude-opus-4-8", featured=True),
        _opt("claude_oauth", "claude-opus-4-6", featured=False),
    ]
    assert resolve("latest:anthropic", options).full_id == "claude_oauth:claude-fable-5-2"


def test_a_featured_model_beats_one_marked_older():
    options = [
        _opt("openai_oauth", "gpt-5.4", featured=False),
        _opt("openai_oauth", "gpt-5.5", featured=True),
    ]
    assert resolve("latest:openai", options).full_id == "openai_oauth:gpt-5.5"


# ── Which route, which tier ─────────────────────────────────────────


def test_a_subscription_is_preferred_to_an_api_key():
    options = [_opt("anthropic", "claude-opus-4-8"), _opt("claude_oauth", "claude-opus-4-8", True)]
    found = resolve("latest:anthropic", options)
    assert found.full_id == "claude_oauth:claude-opus-4-8"
    assert "subscription" in found.reason


def test_the_api_key_can_be_preferred():
    options = [_opt("anthropic", "claude-opus-4-8"), _opt("claude_oauth", "claude-opus-4-8", True)]
    found = resolve("latest:anthropic", options, prefer_subscription=False)
    assert found.full_id == "anthropic:claude-opus-4-8"
    assert "API key" in found.reason


def test_the_default_tier_leaves_out_quick_models():
    options = [_opt("openai", "gpt-5.7-mini"), _opt("openai", "gpt-5.6-sol")]
    assert resolve("latest:openai", options).full_id == "openai:gpt-5.6-sol"


def test_the_fast_tier_picks_a_quick_model():
    options = [_opt("google", "gemini-3.1-pro-preview"), _opt("google", "gemini-3-flash-preview")]
    assert resolve("latest:google:fast", options).full_id == "google:gemini-3-flash-preview"


def test_a_tier_with_nothing_in_it_falls_back_to_what_there_is():
    options = [_opt("openai", "gpt-5.6-sol")]
    assert resolve("latest:openai:fast", options).full_id == "openai:gpt-5.6-sol"


def test_previews_count_only_when_nothing_else_is_left():
    options = [_opt("google", "gemini-4-pro-preview"), _opt("google", "gemini-3.5-pro")]
    assert resolve("latest:google", options).full_id == "google:gemini-3.5-pro"
    only_previews = [_opt("google", "gemini-3.1-pro-preview")]
    assert resolve("latest:google", only_previews).full_id == "google:gemini-3.1-pro-preview"


def test_a_model_without_tools_is_skipped_when_tools_are_needed():
    options = [_opt("google", "gemini-3.1-flash-lite-preview")]
    assert resolve("latest:google:fast", options) is None
    assert resolve("latest:google:fast", options, needs_tools=False) is not None


def test_a_family_with_nothing_on_offer_resolves_to_nothing():
    assert resolve("latest:deepseek", [_opt("anthropic", "claude-opus-4-8")]) is None
    assert resolve("latest:martian", [_opt("anthropic", "claude-opus-4-8")]) is None


# ── Exact ids ───────────────────────────────────────────────────────


def test_an_exact_id_resolves_to_itself_when_offered():
    options = [_opt("openai_oauth", "gpt-5.5", True)]
    assert resolve("openai_oauth:gpt-5.5", options).full_id == "openai_oauth:gpt-5.5"
    assert resolve("openai:gpt-5.5", options) is None


def test_a_bare_id_prefers_the_subscription():
    options = [_opt("openai", "gpt-5.5"), _opt("openai_oauth", "gpt-5.5", True)]
    assert resolve("gpt-5.5", options).full_id == "openai_oauth:gpt-5.5"


def test_resolution_is_a_function_of_the_options_given():
    """No cache: next month's list gives next month's model."""
    before = [_opt("anthropic", "claude-opus-4-8")]
    after = before + [_opt("anthropic", "claude-opus-5-6")]
    assert resolve("latest:anthropic", before).full_id.endswith("4-8")
    assert resolve("latest:anthropic", after).full_id.endswith("5-6")
    assert model_resolver.is_latest("latest:anthropic")


def test_exact_and_bare_text_only_choices_rejected():
    option = _opt("google", "gemini-3.1-flash-lite-preview")
    for name in [option.model_id, option.full_id]:
        assert resolve(name, [option]) is None
        assert resolve(name, [option], needs_tools=False)


def test_selection_policies_and_pinned_model():
    options = [
        _opt("claude_oauth", "claude-opus-4-6", False),
        _opt("anthropic", "claude-opus-4-8", True),
        _opt("anthropic", "claude-opus-5-6", False),
    ]
    for index, policy in enumerate(("subscription", "recommended", "latest")):
        assert resolve("latest:anthropic", options, policy=policy).full_id == options[index].full_id
        assert resolve(options[0].full_id, options, policy=policy).full_id == options[0].full_id


def test_a_new_generation_with_a_new_name_ranks_first():
    assert newest_first(["gpt-5.6-sol", "gpt-6", "gpt-5.5"])[0] == "gpt-6"
    assert newest_first(["claude-opus-4-8", "claude-fable-5-2"])[0] == "claude-fable-5-2"


def test_a_new_name_with_a_lower_version_stays_below():
    assert newest_first(["claude-opus-4-8", "claude-fable-1"]) == [
        "claude-opus-4-8",
        "claude-fable-1",
    ]
