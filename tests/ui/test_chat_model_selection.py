"""Which model the chat panel is on: defaults, refreshes, reopened chats."""

from __future__ import annotations

import asyncio

import pytest

from polyglot_ai.core.ai.models import Conversation
from polyglot_ai.core.database import Database
from polyglot_ai.ui.panels.chat_commands import handle_slash_command
from polyglot_ai.ui.panels.chat_panel import ChatPanel


class _Entry:
    def __init__(self, provider_name, provider_display, model_id):
        self.provider_name = provider_name
        self.provider_display = provider_display
        self.model_id = model_id


class _ProviderManager:
    def __init__(self, entries):
        self.entries = entries

    async def get_all_models(self):
        return self.entries


class _Settings:
    """Stands in for the main window's SettingsManager."""

    def __init__(self, **values):
        self.values = values

    def get(self, key):
        return self.values.get(key)

    async def set(self, key, value):
        self.values[key] = value


_LIVE = [
    _Entry("anthropic", "Anthropic", "claude-opus-4-6"),
    _Entry("anthropic", "Anthropic", "claude-opus-4-8"),
    _Entry("anthropic", "Anthropic", "claude-sonnet-5"),
    _Entry("openai", "OpenAI", "gpt-5.5"),
    _Entry("openai", "OpenAI", "gpt-5.6-sol"),
    _Entry("openai", "OpenAI", "o4-mini"),
]


def _panel(qtbot, settings=None, entries=_LIVE):
    panel = ChatPanel()
    qtbot.addWidget(panel)
    if settings is not None:
        # A top-level panel is its own window(); that is where the
        # panel looks for the settings manager.
        panel._settings = settings
    panel.set_provider_manager(_ProviderManager(list(entries)))
    return panel


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "t.db")
    await database.init()
    yield database
    await database.close()


class TestDefaultModel:
    async def test_settings_default_is_applied_when_models_load(self, qtbot):
        # The panel is built before it has a window, so the default can
        # only be honoured once the live list arrives.
        panel = _panel(qtbot, _Settings(**{"ai.default_model": "anthropic:claude-sonnet-5"}))
        assert panel._model_picker.current_id() == "openai:gpt-5.5"
        await panel.populate_models()
        assert panel._model_picker.current_id() == "anthropic:claude-sonnet-5"

    async def test_default_given_as_a_bare_name(self, qtbot):
        panel = _panel(qtbot, _Settings(**{"ai.default_model": "claude-opus-4-8"}))
        await panel.populate_models()
        assert panel._model_picker.current_id() == "anthropic:claude-opus-4-8"

    async def test_falls_back_to_the_default_not_a_fixed_model(self, qtbot):
        # The selected model disappears from the list (key removed):
        # land on the user's default, which used to be ignored in
        # favour of a hardcoded gpt-5.5.
        settings = _Settings(**{"ai.default_model": "anthropic:claude-sonnet-5"})
        panel = _panel(qtbot, settings)
        await panel.populate_models()
        panel._model_picker.select("openai:o4-mini", by_user=True)

        panel.set_provider_manager(_ProviderManager([e for e in _LIVE if e.model_id != "o4-mini"]))
        await panel.populate_models()
        assert panel._model_picker.current_id() == "anthropic:claude-sonnet-5"

    async def test_default_that_is_not_offered_keeps_the_current_model(self, qtbot):
        panel = _panel(qtbot, _Settings(**{"ai.default_model": "google:gemini-3.1-pro-preview"}))
        await panel.populate_models()
        assert panel._model_picker.current_id() == "openai:gpt-5.5"

    async def test_nothing_usable_selects_the_first_model(self, qtbot):
        panel = _panel(
            qtbot,
            _Settings(**{"ai.default_model": "openai:gpt-5.5"}),
            entries=[_Entry("anthropic", "Anthropic", "claude-sonnet-5")],
        )
        await panel.populate_models()
        assert panel._model_picker.current_id() == "anthropic:claude-sonnet-5"

    async def test_a_model_picked_this_session_survives_a_refresh(self, qtbot):
        panel = _panel(qtbot, _Settings(**{"ai.default_model": "anthropic:claude-sonnet-5"}))
        await panel.populate_models()
        panel._model_picker.select("openai:gpt-5.6-sol", by_user=True)
        await panel.populate_models()  # e.g. Settings was saved
        assert panel._model_picker.current_id() == "openai:gpt-5.6-sol"

    async def test_capability_label_is_filled_after_models_load(self, qtbot):
        panel = _panel(qtbot)
        await panel.populate_models()
        assert "Vision" in panel._cap_label.text()


class TestPickerContents:
    async def test_providers_without_a_key_are_offered_for_setup(self, qtbot):
        panel = _panel(qtbot)
        await panel.populate_models()
        assert panel._model_picker.unconfigured() == ["google", "deepseek"]

    async def test_subscription_login_counts_as_set_up(self, qtbot):
        panel = _panel(
            qtbot,
            entries=[_Entry("claude_oauth", "Claude (Subscription)", "claude-opus-4-8")],
        )
        await panel.populate_models()
        assert "anthropic" not in panel._model_picker.unconfigured()

    async def test_selected_model_reports_id_and_friendly_name(self, qtbot):
        panel = _panel(qtbot)
        await panel.populate_models()
        panel._model_picker.select("anthropic:claude-opus-4-8")
        assert panel._get_selected_model() == ("anthropic:claude-opus-4-8", "Claude Opus 4.8")

    async def test_add_key_opens_settings(self, qtbot, monkeypatch):
        panel = _panel(qtbot)
        opened = []
        monkeypatch.setattr(panel, "_open_settings_from_menu", lambda: opened.append(True))
        panel._model_picker.setup_requested.emit("google")
        assert opened == [True]


class TestRememberedChoices:
    async def test_picking_a_model_saves_it_as_recent(self, qtbot):
        settings = _Settings()
        panel = _panel(qtbot, settings)
        await panel.populate_models()
        panel._model_picker.select("anthropic:claude-opus-4-8", by_user=True)
        panel._model_picker.select("openai:o4-mini", by_user=True)
        await asyncio.sleep(0.01)
        assert settings.values["ai.recent_models"] == [
            "openai:o4-mini",
            "anthropic:claude-opus-4-8",
        ]

    async def test_recent_models_come_back_next_session(self, qtbot):
        settings = _Settings(**{"ai.recent_models": ["openai:o4-mini"]})
        panel = _panel(qtbot, settings)
        await panel.populate_models()
        assert panel._model_picker.recent() == ["openai:o4-mini"]
        rows = panel._model_picker.rows()
        assert [(r.kind, r.title) for r in rows[:2]] == [("header", "Recent"), ("model", "o4-mini")]

    async def test_starring_a_model_saves_the_default(self, qtbot):
        settings = _Settings(**{"ai.default_model": "openai:gpt-5.5"})
        panel = _panel(qtbot, settings)
        await panel.populate_models()
        panel._model_picker.choose_default("anthropic:claude-opus-4-8")
        await asyncio.sleep(0.01)
        assert settings.values["ai.default_model"] == "anthropic:claude-opus-4-8"
        # Starring is not switching.
        assert panel._model_picker.current_id() == "openai:gpt-5.5"

    async def test_default_changed_in_settings_shows_when_the_list_opens(self, qtbot):
        settings = _Settings(**{"ai.default_model": "openai:gpt-5.5"})
        panel = _panel(qtbot, settings)
        await panel.populate_models()
        settings.values["ai.default_model"] = "claude-sonnet-5"
        panel._model_picker.about_to_open.emit()
        assert panel._model_picker.default_id() == "anthropic:claude-sonnet-5"


class TestConversationModel:
    async def test_reopening_a_conversation_returns_to_its_model(self, qtbot, db):
        panel = _panel(qtbot)
        panel.set_database(db)
        await panel.populate_models()
        conv_id = await db.create_conversation("old chat", "anthropic:claude-sonnet-5")
        assert panel._model_picker.current_id() == "openai:gpt-5.5"

        await panel._load_conversation(conv_id)
        assert panel._model_picker.current_id() == "anthropic:claude-sonnet-5"
        # ...and stays there when the model list is refreshed.
        await panel.populate_models()
        assert panel._model_picker.current_id() == "anthropic:claude-sonnet-5"

    async def test_conversation_on_a_retired_model_keeps_the_current_one(self, qtbot, db):
        panel = _panel(qtbot)
        panel.set_database(db)
        await panel.populate_models()
        conv_id = await db.create_conversation("old chat", "openai:gpt-3-retired")
        await panel._load_conversation(conv_id)
        assert panel._model_picker.current_id() == "openai:gpt-5.5"

    async def test_model_missing_at_startup_is_restored_when_providers_load(self, qtbot, db):
        # The chat is reopened before the providers have reported in, so
        # its subscription model is not in the list yet.
        panel = ChatPanel()
        qtbot.addWidget(panel)
        panel.set_database(db)
        conv_id = await db.create_conversation("claude chat", "claude_oauth:claude-opus-4-8")
        await panel._load_conversation(conv_id)
        assert panel._model_picker.current_id() is None

        panel.set_provider_manager(
            _ProviderManager(
                _LIVE + [_Entry("claude_oauth", "Claude (Subscription)", "claude-opus-4-8")]
            )
        )
        await panel.populate_models()
        assert panel._model_picker.current_id() == "claude_oauth:claude-opus-4-8"
        # It is now the session's model, not something still pending.
        await panel.populate_models()
        assert panel._model_picker.current_id() == "claude_oauth:claude-opus-4-8"
        assert panel._pending_model is None

    async def test_picking_a_model_stops_waiting_for_the_saved_one(self, qtbot, db):
        panel = ChatPanel()
        qtbot.addWidget(panel)
        panel.set_database(db)
        conv_id = await db.create_conversation("claude chat", "claude_oauth:claude-opus-4-8")
        await panel._load_conversation(conv_id)
        panel._model_picker.select("openai:o4-mini", by_user=True)

        panel.set_provider_manager(
            _ProviderManager(
                _LIVE + [_Entry("claude_oauth", "Claude (Subscription)", "claude-opus-4-8")]
            )
        )
        await panel.populate_models()
        assert panel._model_picker.current_id() == "openai:o4-mini"

    async def test_new_or_other_conversation_stops_waiting(self, qtbot, db):
        panel = ChatPanel()
        qtbot.addWidget(panel)
        panel.set_database(db)
        waiting = await db.create_conversation("claude chat", "claude_oauth:claude-opus-4-8")
        other = await db.create_conversation("gpt chat", "openai:gpt-5.6-sol")
        live = _ProviderManager(
            _LIVE + [_Entry("claude_oauth", "Claude (Subscription)", "claude-opus-4-8")]
        )

        await panel._load_conversation(waiting)
        await panel._load_conversation(other)
        panel.set_provider_manager(live)
        await panel.populate_models()
        assert panel._model_picker.current_id() == "openai:gpt-5.6-sol"

        await panel._load_conversation(waiting)  # now offered: selected at once
        assert panel._model_picker.current_id() == "claude_oauth:claude-opus-4-8"
        panel._pending_model = "openai:gpt-3-retired"
        panel._new_conversation()
        assert panel._pending_model is None

    async def test_sending_on_another_model_stops_waiting(self, qtbot, db):
        panel = ChatPanel()
        qtbot.addWidget(panel)
        panel.set_database(db)
        conv_id = await db.create_conversation("claude chat", "claude_oauth:claude-opus-4-8")
        await panel._load_conversation(conv_id)
        panel._remember_conversation_model("openai:gpt-5.5")
        assert panel._pending_model is None

    async def test_switching_model_mid_conversation_is_stored(self, qtbot, db):
        panel = _panel(qtbot)
        panel.set_database(db)
        conv_id = await db.create_conversation("chat", "openai:gpt-5.5")
        panel._current_conversation = Conversation(id=conv_id, model="openai:gpt-5.5")

        panel._remember_conversation_model("anthropic:claude-opus-4-8")
        await asyncio.sleep(0.05)
        row = await db.fetchone("SELECT model FROM conversations WHERE id = ?", (conv_id,))
        assert row["model"] == "anthropic:claude-opus-4-8"
        assert panel._current_conversation.model == "anthropic:claude-opus-4-8"

    async def test_unsaved_conversation_just_updates_in_memory(self, qtbot, db):
        panel = _panel(qtbot)
        panel.set_database(db)
        panel._current_conversation = Conversation(model="openai:gpt-5.5")
        panel._remember_conversation_model("anthropic:claude-opus-4-8")
        assert panel._current_conversation.model == "anthropic:claude-opus-4-8"


class TestModelCommand:
    @pytest.fixture
    async def panel(self, qtbot):
        panel = _panel(qtbot, _Settings())
        await panel.populate_models()
        panel.said = []
        panel._add_system_message = panel.said.append
        return panel

    async def test_switches_by_part_of_the_friendly_name(self, panel):
        assert handle_slash_command(panel, "/model opus 4.8")
        assert panel._model_picker.current_id() == "anthropic:claude-opus-4-8"
        assert panel.said == ["Switched to model: Claude Opus 4.8 (Anthropic)"]

    async def test_switches_by_raw_id(self, panel):
        handle_slash_command(panel, "/model o4-mini")
        assert panel._model_picker.current_id() == "openai:o4-mini"

    async def test_counts_as_a_user_choice(self, panel):
        handle_slash_command(panel, "/model sonnet")
        assert panel._model_picker.recent() == ["anthropic:claude-sonnet-5"]
        assert panel._session_model == "anthropic:claude-sonnet-5"

    async def test_switches_by_provider_qualified_id(self, panel):
        handle_slash_command(panel, "/model anthropic:claude-opus-4-8")
        assert panel._model_picker.current_id() == "anthropic:claude-opus-4-8"
        assert panel.said == ["Switched to model: Claude Opus 4.8 (Anthropic)"]

    async def test_unknown_model(self, panel):
        handle_slash_command(panel, "/model nope")
        assert panel._model_picker.current_id() == "openai:gpt-5.5"
        assert "not found" in panel.said[0]

    async def test_no_argument_reports_the_current_model(self, panel):
        handle_slash_command(panel, "/model")
        assert panel.said[0].startswith("Current model: GPT-5.5")


async def test_reopening_disconnected_subscription_blocks_previous_paid_model(qtbot, db):
    panel = _panel(qtbot)
    panel.set_database(db)
    await panel.populate_models()
    panel._model_picker.select("anthropic:claude-opus-4-8", by_user=True)
    chat = await db.create_conversation("subscription", "claude_oauth:claude-opus-4-8")
    await panel._load_conversation(chat)
    assert panel._model_picker.current_id() is None
    await panel.populate_models()
    assert panel._model_picker.current_id() is None
