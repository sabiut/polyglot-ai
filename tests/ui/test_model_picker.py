"""The chat model picker: what the list shows and how it is driven."""

from __future__ import annotations

import pytest
from PyQt6.QtCore import QEvent, QPoint, Qt
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from polyglot_ai.ui.widgets.model_picker import (
    ModelOption,
    ModelPicker,
    build_rows,
    default_options,
    find,
    resolve,
    star_rect,
)


def _api(*models):
    return [ModelOption("anthropic", "Anthropic", m) for m in models]


def _sub(*models):
    return [ModelOption("claude_oauth", "Claude (Subscription)", m) for m in models]


def _titles(rows, kind="model"):
    return [row.title for row in rows if row.kind == kind]


class TestRows:
    def test_models_are_listed_best_first_under_their_provider(self):
        rows = build_rows(_api("claude-opus-4-6", "claude-opus-4-8", "claude-sonnet-5"))
        assert [(r.kind, r.title) for r in rows] == [
            ("header", "Anthropic"),
            ("model", "Claude Opus 4.8"),
            ("model", "Claude Sonnet 5"),
            ("model", "Claude Opus 4.6"),
        ]

    def test_row_carries_description_price_and_capabilities(self):
        (row,) = [r for r in build_rows(_api("claude-opus-4-8")) if r.kind == "model"]
        assert row.detail == "Older flagship"
        assert row.price == "$5 / $25"
        assert row.chips == ("Vision", "Reasoning")
        assert row.warning == ""

    def test_model_without_tool_support_is_flagged(self):
        options = [ModelOption("google", "Google", "gemini-3.1-flash-lite-preview")]
        (row,) = [r for r in build_rows(options) if r.kind == "model"]
        assert row.warning == "No tools"

    def test_unknown_model_shows_its_id_and_nothing_made_up(self):
        options = [ModelOption("ollama", "Ollama", "llama-next")]
        (row,) = [r for r in build_rows(options) if r.kind == "model"]
        assert (row.title, row.detail, row.price, row.chips) == ("llama-next", "", "", ())

    def test_current_and_default_are_marked(self):
        rows = build_rows(
            _api("claude-opus-4-8", "claude-sonnet-5"),
            current="anthropic:claude-sonnet-5",
            default="anthropic:claude-opus-4-8",
        )
        marks = {r.title: (r.current, r.default) for r in rows if r.kind == "model"}
        assert marks == {"Claude Opus 4.8": (False, True), "Claude Sonnet 5": (True, False)}

    def test_model_offered_twice_says_which_is_which(self):
        rows = build_rows(_sub("claude-opus-4-8") + _api("claude-opus-4-8", "claude-opus-4-6"))
        tags = [(r.title, r.tag, r.price) for r in rows if r.kind == "model"]
        assert tags == [
            ("Claude Opus 4.8", "Subscription", "Included"),
            ("Claude Opus 4.8", "API key", "$5 / $25"),
            ("Claude Opus 4.6", "", "$5 / $25"),  # only offered once: no tag
        ]


class TestFolding:
    OPTIONS = _api(
        "claude-opus-4-8",
        "claude-opus-4-8-20260115",
        "claude-haiku-4-5-20251001",
        "claude-opus-4-1-20250805",
    )

    def test_uncatalogued_models_fold_behind_show_more(self):
        rows = build_rows(self.OPTIONS)
        assert _titles(rows) == ["Claude Opus 4.8"]
        assert _titles(rows, "more") == ["Show 3 more models"]

    def test_expanding_a_provider_shows_them(self):
        rows = build_rows(self.OPTIONS, expanded={"anthropic"})
        assert len(_titles(rows)) == 4
        assert _titles(rows, "more") == []

    def test_the_selected_model_is_never_folded_away(self):
        rows = build_rows(self.OPTIONS, current="anthropic:claude-haiku-4-5-20251001")
        assert "claude-haiku-4-5-20251001" in _titles(rows)
        assert _titles(rows, "more") == ["Show 2 more models"]

    def test_a_couple_of_extras_are_just_shown(self):
        rows = build_rows(_api("claude-opus-4-8", "claude-opus-4-8-20260115"))
        assert _titles(rows, "more") == []
        assert len(_titles(rows)) == 2

    def test_provider_unknown_to_the_catalogue_is_shown_in_full(self):
        options = [ModelOption("ollama", "Ollama", f"local-{i}") for i in range(6)]
        rows = build_rows(options)
        assert len(_titles(rows)) == 6


class TestSearch:
    OPTIONS = _api("claude-opus-4-8", "claude-sonnet-5", "claude-haiku-4-5-20251001") + [
        ModelOption("google", "Google", "gemini-3-flash-preview")
    ]

    def test_matches_friendly_name(self):
        assert _titles(build_rows(self.OPTIONS, query="sonnet")) == ["Claude Sonnet 5"]

    def test_matches_raw_id_and_searches_folded_models(self):
        assert _titles(build_rows(self.OPTIONS, query="haiku")) == ["claude-haiku-4-5-20251001"]

    def test_matches_provider_and_drops_empty_sections(self):
        rows = build_rows(self.OPTIONS, query="google")
        assert _titles(rows, "header") == ["Google"]
        assert _titles(rows) == ["Gemini 3 Flash"]

    def test_matches_provider_qualified_id(self):
        rows = build_rows(self.OPTIONS, query="anthropic:claude-sonnet-5")
        assert _titles(rows) == ["Claude Sonnet 5"]

    def test_matches_capability(self):
        assert _titles(build_rows(self.OPTIONS, query="fast")) == ["Gemini 3 Flash"]

    def test_all_words_must_match(self):
        assert _titles(build_rows(self.OPTIONS, query="claude 4.8")) == ["Claude Opus 4.8"]
        assert _titles(build_rows(self.OPTIONS, query="claude flash"), "empty")

    def test_no_match_says_so(self):
        rows = build_rows(self.OPTIONS, query="zzz")
        assert [(r.kind, r.title) for r in rows] == [("empty", "No models match “zzz”")]

    def test_recent_section_is_hidden_while_searching(self):
        options = default_options()
        recent = ["openai:gpt-5.5"]
        assert "Recent" in _titles(build_rows(options, recent=recent), "header")
        assert "Recent" not in _titles(build_rows(options, recent=recent, query="gpt"), "header")


class TestRecentAndSetup:
    def test_recent_models_sit_on_top(self):
        rows = build_rows(
            default_options(), recent=["google:gemini-3-flash-preview", "openai:gpt-5.5"]
        )
        assert [(r.kind, r.title) for r in rows[:3]] == [
            ("header", "Recent"),
            ("model", "Gemini 3 Flash"),
            ("model", "GPT-5.5"),
        ]

    def test_recent_ignores_models_no_longer_offered(self):
        rows = build_rows(default_options(), recent=["openai:retired-model"])
        assert "Recent" not in _titles(rows, "header")

    def test_short_list_has_no_recent_section(self):
        options = _api("claude-opus-4-8", "claude-sonnet-5")
        rows = build_rows(options, recent=["anthropic:claude-sonnet-5"])
        assert "Recent" not in _titles(rows, "header")

    def test_providers_without_a_key_are_offered_at_the_bottom(self):
        rows = build_rows(_api("claude-opus-4-8"), unconfigured=["openai", "deepseek"])
        assert [(r.kind, r.title) for r in rows[-3:]] == [
            ("header", "Not set up"),
            ("setup", "OpenAI"),
            ("setup", "DeepSeek"),
        ]
        assert rows[-2].detail == "GPT-5.6 Sol, GPT-5.6 Terra, GPT-5.6 Luna and more"
        assert rows[-2].provider == "openai"

    def test_searching_a_model_you_have_no_key_for_finds_its_provider(self):
        rows = build_rows(_api("claude-opus-4-8"), unconfigured=["openai", "google"], query="gpt")
        assert [(r.kind, r.title) for r in rows] == [
            ("header", "Not set up"),
            ("setup", "OpenAI"),
        ]


class TestResolveAndFind:
    BOTH = _sub("claude-opus-4-8") + _api("claude-opus-4-8", "claude-sonnet-5")

    def test_resolve_full_id(self):
        assert resolve(self.BOTH, "claude_oauth:claude-opus-4-8") == "claude_oauth:claude-opus-4-8"

    def test_resolve_bare_name_prefers_the_subscription(self):
        assert resolve(self.BOTH, "claude-opus-4-8") == "claude_oauth:claude-opus-4-8"

    def test_resolve_unknown(self):
        assert resolve(self.BOTH, "gpt-5.5") is None
        assert resolve(self.BOTH, "") is None
        assert resolve(self.BOTH, None) is None

    def test_find_by_part_of_a_name(self):
        assert find(self.BOTH, "sonnet") == "anthropic:claude-sonnet-5"

    def test_find_prefers_exact_then_subscription(self):
        options = _api("claude-opus-4-8", "claude-opus-4-8-20260115")
        assert find(options, "claude-opus-4-8") == "anthropic:claude-opus-4-8"
        assert find(self.BOTH, "opus") == "claude_oauth:claude-opus-4-8"

    def test_find_by_provider_qualified_id(self):
        assert find(self.BOTH, "anthropic:claude-opus-4-8") == "anthropic:claude-opus-4-8"
        assert find(self.BOTH, "claude_oauth:claude-opus-4-8") == "claude_oauth:claude-opus-4-8"

    def test_find_nothing(self):
        assert find(self.BOTH, "nope") is None
        assert find(self.BOTH, "  ") is None


@pytest.fixture
def picker(qtbot):
    p = ModelPicker()
    qtbot.addWidget(p)
    p.set_options(default_options(), ["ollama"])
    p.select("openai:gpt-5.5")
    return p


def _press(widget, key):
    QApplication.sendEvent(
        widget, QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier)
    )


class TestPickerState:
    def test_button_shows_the_friendly_name(self, picker):
        assert picker.text().startswith("GPT-5.5")
        assert "gpt-5.5" in picker.toolTip()
        assert picker.current_name() == "GPT-5.5"

    def test_no_selection(self, qtbot):
        p = ModelPicker()
        qtbot.addWidget(p)
        assert p.current_id() is None
        assert p.text().startswith("Select model")

    def test_select_emits_once_per_change(self, picker, qtbot):
        with qtbot.waitSignal(picker.model_changed) as changed:
            assert picker.select("anthropic:claude-opus-4-8")
        assert changed.args == ["anthropic:claude-opus-4-8"]
        with qtbot.assertNotEmitted(picker.model_changed):
            picker.select("anthropic:claude-opus-4-8")

    def test_selecting_something_not_offered_changes_nothing(self, picker):
        assert not picker.select("openai:not-a-model")
        assert picker.current_id() == "openai:gpt-5.5"

    def test_only_user_choices_become_recent(self, picker):
        picker.select("anthropic:claude-opus-4-8")
        assert picker.recent() == []
        picker.select("anthropic:claude-sonnet-5", by_user=True)
        picker.select("openai:gpt-5.5", by_user=True)
        picker.select("anthropic:claude-sonnet-5", by_user=True)
        assert picker.recent() == ["anthropic:claude-sonnet-5", "openai:gpt-5.5"]

    def test_recent_list_is_capped(self, picker):
        for full_id in picker.ids()[:6]:
            picker.select(full_id, by_user=True)
        assert len(picker.recent()) == 3

    def test_new_list_keeps_the_selection_only_if_still_offered(self, picker):
        picker.set_options(_api("claude-opus-4-8") + [ModelOption("openai", "OpenAI", "gpt-5.5")])
        assert picker.current_id() == "openai:gpt-5.5"
        picker.set_options(_api("claude-opus-4-8"))
        assert picker.current_id() is None

    def test_default_given_as_a_bare_name_marks_the_right_row(self, picker):
        picker.set_default("claude-sonnet-5")
        assert picker.default_id() == "anthropic:claude-sonnet-5"
        starred = [r.full_id for r in picker.rows() if r.kind == "model" and r.default]
        assert starred == ["anthropic:claude-sonnet-5"]


class TestPopup:
    def test_opens_on_the_current_model_with_search_focused(self, picker, qtbot):
        picker.show()
        picker.open_popup()
        popup = picker.popup
        assert popup.isVisible()
        assert popup.list.highlighted().full_id == "openai:gpt-5.5"
        assert popup.search.text() == ""

    def test_typing_filters_and_enter_selects(self, picker, qtbot):
        picker.open_popup()
        popup = picker.popup
        popup.search.setText("sonnet 5.6")
        assert _titles(popup.list.rows()) == ["Claude Sonnet 5.6"]
        with qtbot.waitSignal(picker.model_picked) as picked:
            _press(popup.search, Qt.Key.Key_Return)
        assert picked.args == ["anthropic:claude-sonnet-5-6"]
        assert picker.current_id() == "anthropic:claude-sonnet-5-6"
        assert not popup.isVisible()
        assert picker.recent() == ["anthropic:claude-sonnet-5-6"]

    def test_arrow_keys_skip_headers(self, picker):
        picker.open_popup()
        popup = picker.popup
        popup.search.setText("claude")
        first = popup.list.highlighted().title
        _press(popup.search, Qt.Key.Key_Down)
        second = popup.list.highlighted()
        assert second.kind == "model" and second.title != first
        _press(popup.search, Qt.Key.Key_Up)
        assert popup.list.highlighted().title == first
        _press(popup.search, Qt.Key.Key_Up)  # already at the top: stays put
        assert popup.list.highlighted().title == first

    def test_escape_closes_without_changing_the_model(self, picker):
        picker.open_popup()
        _press(picker.popup.search, Qt.Key.Key_Escape)
        assert not picker.popup.isVisible()
        assert picker.current_id() == "openai:gpt-5.5"

    def test_reopening_clears_the_last_search(self, picker):
        picker.open_popup()
        picker.popup.search.setText("gemini")
        picker.popup.hide()
        picker.open_popup()
        assert picker.popup.search.text() == ""
        assert len(_titles(picker.popup.list.rows())) > 3

    def _row_rect(self, popup, full_id):
        for i, row in enumerate(popup.list.rows()):
            if row.kind == "model" and row.full_id == full_id:
                return popup.list.visualItemRect(popup.list.item(i))
        raise AssertionError(f"{full_id} not listed")

    def test_clicking_a_row_selects_it(self, picker, qtbot):
        picker.open_popup()
        popup = picker.popup
        popup.search.setText("gemini")
        rect = self._row_rect(popup, "google:gemini-3-flash-preview")
        QTest.mouseClick(
            popup.list.viewport(), Qt.MouseButton.LeftButton, pos=rect.center() - QPoint(60, 0)
        )
        assert picker.current_id() == "google:gemini-3-flash-preview"
        assert not popup.isVisible()

    def test_clicking_the_star_sets_the_default_and_keeps_the_list_open(self, picker, qtbot):
        picker.open_popup()
        popup = picker.popup
        popup.search.setText("gemini")
        rect = self._row_rect(popup, "google:gemini-3-flash-preview")
        with qtbot.waitSignal(picker.default_chosen) as chosen:
            QTest.mouseClick(
                popup.list.viewport(), Qt.MouseButton.LeftButton, pos=star_rect(rect).center()
            )
        assert chosen.args == ["google:gemini-3-flash-preview"]
        assert picker.default_id() == "google:gemini-3-flash-preview"
        assert picker.current_id() == "openai:gpt-5.5"  # starring does not switch model
        assert popup.isVisible()
        starred = [r.full_id for r in popup.list.rows() if r.kind == "model" and r.default]
        assert starred == ["google:gemini-3-flash-preview"]

    def test_show_more_unfolds_in_place(self, picker):
        # The list stays open when this test ends. The fixture keeps the
        # picker alive while pytest-qt paints it; a local one can be
        # collected in the middle of that paint, which crashes Qt.
        p = picker
        p.set_options(TestFolding.OPTIONS)
        p.select("anthropic:claude-opus-4-8")
        p.open_popup()
        popup = p.popup
        _press(popup.search, Qt.Key.Key_Down)
        assert popup.list.highlighted().kind == "more"
        _press(popup.search, Qt.Key.Key_Return)
        assert popup.isVisible()
        assert len(_titles(popup.list.rows())) == 4

    def test_add_key_asks_for_settings(self, qtbot):
        p = ModelPicker()
        qtbot.addWidget(p)
        p.set_options(_api("claude-opus-4-8"), ["openai"])
        p.open_popup()
        p.popup.search.setText("openai")
        with qtbot.waitSignal(p.setup_requested) as asked:
            _press(p.popup.search, Qt.Key.Key_Return)
        assert asked.args == ["openai"]
        assert not p.popup.isVisible()

    def test_popup_is_no_taller_than_its_limit(self, picker):
        picker.open_popup()
        assert picker.popup.list.height() <= 440


class TestProviderCuratedLists:
    """A provider that lists the account's models, best first, is believed."""

    def _claude(self):
        # As Claude Code reports them: current models, then older ones.
        # None of the current ones is in the hand-edited catalogue.
        return [
            ModelOption("claude_oauth", "Claude (Subscription)", "claude-opus-9", True),
            ModelOption("claude_oauth", "Claude (Subscription)", "claude-haiku-9", True),
            ModelOption("claude_oauth", "Claude (Subscription)", "claude-opus-4-8", False),
            ModelOption("claude_oauth", "Claude (Subscription)", "claude-opus-4-7", False),
            ModelOption("claude_oauth", "Claude (Subscription)", "claude-sonnet-4-6", False),
        ]

    def test_current_models_lead_even_when_the_catalogue_has_not_caught_up(self):
        rows = build_rows(self._claude())

        assert [(r.kind, r.full_id or r.title) for r in rows] == [
            ("header", "Claude (Subscription)"),
            ("model", "claude_oauth:claude-opus-9"),
            ("model", "claude_oauth:claude-haiku-9"),
            ("more", "Show 3 more models"),
        ]

    def test_unfolding_shows_the_older_ones_in_the_providers_order(self):
        rows = build_rows(self._claude(), expanded={"claude_oauth"})

        assert [r.full_id for r in rows if r.kind == "model"][2:] == [
            "claude_oauth:claude-opus-4-8",
            "claude_oauth:claude-opus-4-7",
            "claude_oauth:claude-sonnet-4-6",
        ]

    def test_names_come_from_what_the_provider_reported(self):
        from polyglot_ai.core.ai import model_catalog

        model_catalog.learn("claude-opus-9", name="Claude Opus 9", desc="For complex work")

        row = next(r for r in build_rows(self._claude()) if r.kind == "model")

        assert (row.title, row.detail) == ("Claude Opus 9", "For complex work")

    def test_a_provider_without_an_opinion_is_sorted_by_the_catalogue(self):
        options = [
            ModelOption("anthropic", "Anthropic", "claude-opus-4-6"),
            ModelOption("anthropic", "Anthropic", "claude-opus-4-8"),
        ]

        rows = build_rows(options)

        assert [r.full_id for r in rows if r.kind == "model"] == [
            "anthropic:claude-opus-4-8",
            "anthropic:claude-opus-4-6",
        ]


class TestWhatAModelCanDoHere:
    def test_the_claude_subscription_shows_what_it_can_do_minus_images(self):
        rows = build_rows(
            [
                ModelOption("anthropic", "Anthropic", "claude-opus-4-8"),
                ModelOption("claude_oauth", "Claude (Subscription)", "claude-opus-4-8"),
            ]
        )
        by_key, by_plan = (r for r in rows if r.kind == "model")

        assert "Vision" in by_key.chips and by_key.warning == ""
        # Tools work there, so no warning; images are the difference.
        assert "Vision" not in by_plan.chips and "Reasoning" in by_plan.chips
        assert by_plan.warning == ""

    def test_the_google_sign_in_carries_no_warning(self):
        rows = build_rows(
            [ModelOption("gemini_oauth", "Gemini (Google account)", "gemini-4-hydrogen-high")]
        )
        (by_sign_in,) = (r for r in rows if r.kind == "model")

        assert by_sign_in.warning == "" and "Vision" not in by_sign_in.chips

    def test_a_route_with_neither_tools_nor_images_is_marked_text_only(self, monkeypatch):
        from polyglot_ai.core.ai import model_catalog

        monkeypatch.setitem(
            model_catalog._PROVIDER_LIMITS, "gemini_oauth", frozenset({"tools", "vision"})
        )
        rows = build_rows(
            [ModelOption("gemini_oauth", "Gemini (Google account)", "gemini-4-hydrogen-high")]
        )
        (by_sign_in,) = (r for r in rows if r.kind == "model")

        assert by_sign_in.chips == () and by_sign_in.warning == "Text chat only"

    def test_a_new_model_is_not_labelled_as_unable_to_use_tools(self):
        """Unknown to the catalogue is not the same as known to lack tools."""
        rows = build_rows([ModelOption("anthropic", "Anthropic", "claude-opus-9")])

        assert next(r for r in rows if r.kind == "model").warning == ""

    def test_what_a_subscription_backend_reported_is_shown(self):
        from polyglot_ai.core.ai import model_catalog

        model_catalog.learn("gpt-7-nova", name="GPT-7 Nova", vision=True, tools=True)

        rows = build_rows(
            [ModelOption("openai_oauth", "OpenAI (Subscription)", "gpt-7-nova", True)]
        )
        row = next(r for r in rows if r.kind == "model")

        assert (row.title, row.chips, row.warning) == ("GPT-7 Nova", ("Vision",), "")


class TestGoogleSignIn:
    def _options(self):
        return [
            ModelOption("gemini_oauth", "Gemini (Google account)", "gemini-4-neon-xhigh", True),
            ModelOption("google", "Google", "gemini-3.1-pro-preview"),
        ]

    def test_it_is_included_next_to_the_paid_key(self):
        from polyglot_ai.core.ai import model_catalog

        model_catalog.learn("gemini-4-neon-xhigh", name="Gemini 4 Neon (XHigh)")

        rows = [r for r in build_rows(self._options()) if r.kind == "model"]
        signed_in, paid = rows

        assert (signed_in.title, signed_in.warning) == ("Gemini 4 Neon (XHigh)", "")
        assert signed_in.price == "Included"
        assert "Vision" in paid.chips and paid.price != "Included"

    def test_google_no_longer_shows_as_not_set_up(self):
        rows = build_rows(self._options()[:1], unconfigured=["openai", "anthropic", "deepseek"])

        assert "Google" not in [r.title for r in rows if r.kind == "setup"]


def test_slash_model_uses_picker_order_for_family_names():
    options = _api("claude-sonnet-4-6", "claude-sonnet-5", "claude-sonnet-5-6")
    assert find(options, "sonnet") == "anthropic:claude-sonnet-5-6"
    assert find(options, "claude-sonnet-5") == "anthropic:claude-sonnet-5"
    assert find(options, "anthropic:claude-sonnet-4-6") == "anthropic:claude-sonnet-4-6"


def test_slash_model_respects_subscription_featured_order():
    options = _api("claude-sonnet-5-6") + [
        ModelOption("claude_oauth", "Claude", "claude-sonnet-4-6", featured=False),
        ModelOption("claude_oauth", "Claude", "claude-sonnet-5", featured=True),
        ModelOption("claude_oauth", "Claude", "claude-sonnet-5-6", featured=True),
    ]
    assert find(options, "sonnet") == "claude_oauth:claude-sonnet-5"
    assert find(options, "claude-sonnet-4-6") == "claude_oauth:claude-sonnet-4-6"
