"""The model catalogue: the one list the picker, Settings and usage read."""

from __future__ import annotations

import pytest

from polyglot_ai.core.ai import model_catalog as catalog


class TestTable:
    def test_ids_are_unique(self):
        ids = [m.id for m in catalog.all_models()]
        assert len(ids) == len(set(ids))

    def test_every_model_belongs_to_a_listed_provider(self):
        for model in catalog.all_models():
            assert model.provider in catalog.PROVIDERS

    def test_every_provider_has_models(self):
        for family in catalog.PROVIDERS:
            assert catalog.default_models(family)

    def test_every_model_has_a_name_description_and_price(self):
        for model in catalog.all_models():
            assert model.name and model.desc
            assert model.input_cost > 0 and model.output_cost >= model.input_cost

    @pytest.mark.parametrize(
        ("model", "price"),
        [
            ("claude-opus-5-6", "$4 / $20"),
            ("claude-fable-5-2", "$8 / $40"),
            ("claude-sonnet-5-6", "$2 / $10"),
            ("claude-haiku-5-5", "$0.10 / $0.50"),
        ],
    )
    def test_the_current_claude_models_are_listed(self, model, price):
        assert catalog.price_label(model) == price
        caps = catalog.capabilities(f"anthropic:{model}")
        assert caps["vision"] and caps["tools"] and caps["reasoning"]


class TestLookup:
    def test_accepts_bare_and_provider_qualified_ids(self):
        assert catalog.get("claude-opus-4-8") is catalog.get("anthropic:claude-opus-4-8")
        assert catalog.display_name("anthropic:claude-opus-4-8") == "Claude Opus 4.8"

    def test_unknown_model_shows_its_raw_id(self):
        assert catalog.get("mystery-9") is None
        assert catalog.display_name("acme:mystery-9") == "mystery-9"
        assert catalog.description("mystery-9") == ""
        assert catalog.price_label("mystery-9") == ""

    @pytest.mark.parametrize(
        "snapshot",
        ["claude-opus-4-8-20260115", "gpt-5.5-2026-03-01", "gemini-3-flash-preview-0915"],
    )
    def test_dated_snapshot_inherits_from_its_base_model(self, snapshot):
        base = catalog.base_of(snapshot)
        assert base is not None
        assert catalog.is_snapshot(snapshot)
        assert catalog.get(snapshot) is None  # not listed in its own right
        assert catalog.display_name(snapshot) == snapshot
        assert catalog.description(snapshot) == f"Dated snapshot of {base.name}"
        assert catalog.capabilities(snapshot)["vision"] == base.vision
        assert catalog.cost_per_million(snapshot) == (base.input_cost, base.output_cost)

    def test_a_listed_model_is_not_a_snapshot(self):
        # "claude-opus-4-8" must not be read as a snapshot of "claude-opus-4".
        assert not catalog.is_snapshot("claude-opus-4-8")

    def test_capabilities_of_an_unknown_model_are_all_off(self):
        assert catalog.capabilities("mystery-9") == {
            "vision": False,
            "tools": False,
            "reasoning": False,
            "fast": False,
        }

    def test_capabilities_of_a_known_model(self):
        caps = catalog.capabilities("openai:o4-mini")
        assert caps == {"vision": False, "tools": True, "reasoning": True, "fast": True}


class TestPrices:
    def test_price_label_is_per_million_input_then_output(self):
        assert catalog.price_label("claude-opus-4-8") == "$5 / $25"
        assert catalog.price_label("gemini-3.1-pro-preview") == "$1.25 / $5"
        assert catalog.price_label("gemini-3-flash-preview") == "$0.10 / $0.40"

    def test_estimate_cost(self):
        # 1M in at $5 + 1M out at $25
        assert catalog.estimate_cost("claude-opus-4-8", 1_000_000, 1_000_000) == pytest.approx(30)
        assert catalog.estimate_cost("claude-opus-4-8", 2_000, 1_000) == pytest.approx(0.035)

    def test_unknown_model_uses_the_fallback_rate(self):
        fallback_in, fallback_out = catalog.FALLBACK_COST
        assert catalog.estimate_cost("mystery-9", 1_000_000, 1_000_000) == pytest.approx(
            fallback_in + fallback_out
        )


class TestProviders:
    def test_subscription_providers_map_to_their_family(self):
        assert catalog.provider_family("claude_oauth") == "anthropic"
        assert catalog.provider_family("openai_oauth") == "openai"
        assert catalog.provider_family("anthropic") == "anthropic"
        assert catalog.provider_family("ollama") == "ollama"
        assert catalog.is_subscription("claude_oauth")
        assert not catalog.is_subscription("anthropic")

    def test_default_models_for_a_subscription_provider(self):
        assert catalog.default_models("claude_oauth") == catalog.default_models("anthropic")

    def test_provider_fallback_lists_come_from_the_catalogue(self):
        from polyglot_ai.core.ai import anthropic_client, claude_oauth, google_client

        assert anthropic_client.DEFAULT_MODELS == catalog.default_models("anthropic")
        assert claude_oauth.DEFAULT_MODELS == catalog.default_models("anthropic")
        assert google_client.DEFAULT_MODELS == catalog.default_models("google")


class TestSorting:
    def test_alphabetical_provider_order_becomes_best_first(self):
        fetched = sorted(["claude-opus-4-6", "claude-opus-4-8", "claude-sonnet-5"])
        assert fetched[0] == "claude-opus-4-6"
        assert catalog.sort_models(fetched) == [
            "claude-opus-4-8",
            "claude-sonnet-5",
            "claude-opus-4-6",
        ]

    def test_unknown_models_follow_known_ones_newest_first(self):
        assert catalog.sort_models(["gpt-9", "gpt-10", "gpt-5.5", "gpt-5.6-sol"]) == [
            "gpt-5.6-sol",
            "gpt-5.5",
            "gpt-10",
            "gpt-9",
        ]


class TestProviderLimits:
    """What a provider can't do applies whatever the model can."""

    def test_no_sign_in_is_text_only(self):
        for provider in ("gemini_oauth", "claude_oauth", "anthropic", "openai_oauth"):
            assert not catalog.is_text_only(provider)

    def test_one_that_passes_on_neither_tools_nor_images_would_be(self, monkeypatch):
        monkeypatch.setitem(catalog._PROVIDER_LIMITS, "some_cli", frozenset({"tools", "vision"}))

        assert catalog.is_text_only("some_cli")
        assert catalog.supports_tools("some_cli:any-model") is False
        assert catalog.supports_tools("any-model", "some_cli") is False

    def test_the_cli_sign_ins_have_tools_but_not_images(self):
        assert catalog.provider_limits("claude_oauth") == {"vision"}
        assert catalog.provider_limits("gemini_oauth") == {"vision"}

    def test_the_same_model_differs_by_how_it_is_reached(self):
        by_key = catalog.capabilities("anthropic:claude-opus-4-8")
        by_plan = catalog.capabilities("claude_oauth:claude-opus-4-8")

        assert (by_key["vision"], by_key["tools"]) == (True, True)
        assert (by_plan["vision"], by_plan["tools"]) == (False, True)
        # What isn't about the route is unchanged.
        assert by_plan["reasoning"] is True

    def test_which_sign_ins_another_programs_cli_answers_for(self):
        assert catalog.runs_through_cli("claude_oauth")
        assert catalog.runs_through_cli("gemini_oauth")
        assert not catalog.runs_through_cli("openai_oauth")
        assert not catalog.runs_through_cli("anthropic")

    def test_the_provider_can_be_given_separately(self):
        assert catalog.capabilities("claude-opus-4-8", "claude_oauth")["vision"] is False
        assert catalog.capabilities("claude-opus-4-8")["vision"] is True


class TestSendingTools:
    """``supports_tools`` decides what is sent; it must not starve a new model."""

    def test_a_model_the_table_has_never_heard_of_still_gets_tools(self):
        assert catalog.capabilities("anthropic:claude-opus-9")["tools"] is False  # not advertised
        assert catalog.supports_tools("anthropic:claude-opus-9") is True  # but sent

    def test_a_model_known_not_to_call_tools_gets_none(self):
        assert catalog.supports_tools("google:gemini-3.1-flash-lite-preview") is False

    def test_the_cli_sign_ins_get_them_like_the_api_does(self):
        assert catalog.supports_tools("claude_oauth:claude-opus-4-8") is True
        assert catalog.supports_tools("claude-opus-9", "claude_oauth") is True
        assert catalog.supports_tools("gemini_oauth:gemini-4-hydrogen-high") is True
        assert catalog.supports_tools("gemini-9", "gemini_oauth") is True


class TestLearnedModels:
    """Names and abilities a provider reported for models missing from the table."""

    def test_a_learned_model_has_a_name_and_description(self):
        catalog.learn("gpt-7-nova", name="GPT-7 Nova", desc="The newest one", vision=True)

        assert catalog.display_name("openai_oauth:gpt-7-nova") == "GPT-7 Nova"
        assert catalog.description("gpt-7-nova") == "The newest one"
        assert catalog.capabilities("gpt-7-nova")["vision"] is True

    def test_the_table_wins_for_a_model_it_lists(self):
        catalog.learn("claude-opus-4-8", name="Something Else", desc="x", vision=False)

        assert catalog.display_name("claude-opus-4-8") == "Claude Opus 4.8"
        assert catalog.capabilities("claude-opus-4-8")["vision"] is True

    def test_an_unknown_model_without_details_is_still_its_raw_id(self):
        assert catalog.display_name("mystery-1") == "mystery-1"
        assert catalog.description("mystery-1") == ""

    def test_the_cheapest_priced_model_is_found(self):
        assert catalog.cheapest(["claude-opus-4-8", "mystery-1", "claude-sonnet-4-6"]) == (
            "claude-sonnet-4-6"
        )
        assert catalog.cheapest(["mystery-1"]) is None


@pytest.mark.parametrize("model", ["claude-haiku-5-5", "anthropic:claude-haiku-5-5-20261201"])
def test_haiku_prices_the_whole_request_by_input_length(model):
    assert catalog.estimate_cost(model, 100_000, 10_000) == pytest.approx(0.015)
    assert catalog.estimate_cost(model, 100_001, 10_000) == pytest.approx(0.0750005)
    assert catalog.estimate_cost(model, 200_000, 10_000) == pytest.approx(0.125)
    assert catalog.estimate_cost("claude-sonnet-5-6", 200_000, 10_000) == pytest.approx(0.5)
