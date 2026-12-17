"""Losing a subscription must never quietly move the chat to a paid model.

The same model is often offered twice: included in a signed-in
subscription, and billed per use under an API key. The provider manager
already refuses to send a subscription model's request to the key. The
picker used to undo that: when the subscription went away it selected
the next thing on the list, which is the same model name under the key.
"""

from __future__ import annotations

from polyglot_ai.ui.panels.chat_panel import ChatPanel


class _Entry:
    def __init__(self, provider_name, provider_display, model_id):
        self.provider_name = provider_name
        self.provider_display = provider_display
        self.model_id = model_id
        self.featured = None


class _ProviderManager:
    def __init__(self, entries):
        self.entries = list(entries)

    @property
    def has_providers(self):
        return bool(self.entries)

    async def get_all_models(self):
        return list(self.entries)

    def get_provider_for_model(self, full_id):  # pragma: no cover - never reached
        raise AssertionError(f"a request was about to be sent to {full_id}")


class _Settings:
    def __init__(self, **values):
        self.values = values

    def get(self, key):
        return self.values.get(key)

    async def set(self, key, value):
        self.values[key] = value


_CLAUDE = [_Entry("claude_oauth", "Claude (Subscription)", "claude-sonnet-4-6")]
_CHATGPT = [_Entry("openai_oauth", "OpenAI (Subscription)", "gpt-5.5")]
_ANTHROPIC = [
    _Entry("anthropic", "Anthropic", "claude-sonnet-4-6"),
    _Entry("anthropic", "Anthropic", "claude-opus-4-8"),
]
_OPENAI = [_Entry("openai", "OpenAI", "gpt-5.5")]


async def _panel(qtbot, entries, **settings):
    panel = ChatPanel()
    qtbot.addWidget(panel)
    panel._settings = _Settings(**settings)
    panel.set_provider_manager(_ProviderManager(entries))
    panel.said = []
    panel._add_system_message = panel.said.append
    await panel.populate_models()
    return panel


async def _providers_now(panel, entries):
    panel._provider_manager.entries = list(entries)
    await panel.populate_models()


async def test_a_disconnected_subscription_does_not_become_the_paid_model(qtbot):
    panel = await _panel(qtbot, _CLAUDE + _ANTHROPIC)
    panel._model_picker.select("claude_oauth:claude-sonnet-4-6", by_user=True)

    await _providers_now(panel, _ANTHROPIC)

    # Not "anthropic:claude-sonnet-4-6", which reads the same on the button.
    assert panel._model_picker.current_id() is None
    assert panel._get_selected_model() == (None, "")
    assert "Select model" in panel._model_picker.text()


async def test_the_same_holds_when_the_subscription_was_never_clicked(qtbot):
    """Selected by the default setting rather than by hand: still not a paid fallback."""
    panel = await _panel(qtbot, _CLAUDE + _ANTHROPIC, **{"ai.default_model": "claude-sonnet-4-6"})
    assert panel._model_picker.current_id() == "claude_oauth:claude-sonnet-4-6"

    await _providers_now(panel, _ANTHROPIC)

    assert panel._model_picker.current_id() is None


async def test_no_other_paid_provider_is_selected_either(qtbot):
    panel = await _panel(qtbot, _CLAUDE + _OPENAI)
    panel._model_picker.select("claude_oauth:claude-sonnet-4-6", by_user=True)

    await _providers_now(panel, _OPENAI)

    assert panel._model_picker.current_id() is None


async def test_a_starred_subscription_default_is_not_replaced_at_startup(qtbot):
    """Claude is the default but signed out: start with nothing, not with the key."""
    panel = await _panel(
        qtbot, _ANTHROPIC + _OPENAI, **{"ai.default_model": "claude_oauth:claude-sonnet-4-6"}
    )

    assert panel._model_picker.current_id() is None
    assert "Claude subscription not connected" in panel._cap_label.text()


async def test_the_user_is_told_why_and_nothing_is_sent(qtbot):
    panel = await _panel(qtbot, _CLAUDE + _ANTHROPIC)
    panel._model_picker.select("claude_oauth:claude-sonnet-4-6", by_user=True)
    await _providers_now(panel, _ANTHROPIC)

    assert panel._cap_label.text() == "Claude subscription not connected · choose a model"
    panel._input.setPlainText("hello")
    panel._on_send()

    assert len(panel.said) == 1
    assert (
        "Claude Sonnet 4.6 runs on your Claude subscription, which isn't connected" in panel.said[0]
    )
    assert "billed per use" in panel.said[0]


async def test_choosing_the_paid_model_by_hand_is_respected(qtbot):
    panel = await _panel(qtbot, _CLAUDE + _ANTHROPIC)
    panel._model_picker.select("claude_oauth:claude-sonnet-4-6", by_user=True)
    await _providers_now(panel, _ANTHROPIC)

    panel._model_picker.select("anthropic:claude-sonnet-4-6", by_user=True)
    await _providers_now(panel, _ANTHROPIC)  # a later refresh must not undo it

    assert panel._model_picker.current_id() == "anthropic:claude-sonnet-4-6"
    assert "not connected" not in panel._cap_label.text()
    assert panel._model_notice == ""


async def test_signing_back_in_returns_to_the_subscription_model(qtbot):
    panel = await _panel(qtbot, _CLAUDE + _ANTHROPIC)
    panel._model_picker.select("claude_oauth:claude-sonnet-4-6", by_user=True)
    await _providers_now(panel, _ANTHROPIC)

    await _providers_now(panel, _CLAUDE + _ANTHROPIC)

    assert panel._model_picker.current_id() == "claude_oauth:claude-sonnet-4-6"
    assert "Tools" in panel._cap_label.text()


async def test_a_chatgpt_subscription_is_treated_the_same(qtbot):
    panel = await _panel(qtbot, _CHATGPT + _OPENAI)
    panel._model_picker.select("openai_oauth:gpt-5.5", by_user=True)

    await _providers_now(panel, _OPENAI)

    assert panel._model_picker.current_id() is None
    assert "ChatGPT subscription not connected" in panel._cap_label.text()


async def test_losing_a_paid_provider_still_falls_back_as_before(qtbot):
    """Nothing is at stake when the model that went away was itself paid."""
    panel = await _panel(qtbot, _ANTHROPIC + _OPENAI)
    panel._model_picker.select("anthropic:claude-opus-4-8", by_user=True)

    await _providers_now(panel, _OPENAI)

    assert panel._model_picker.current_id() == "openai:gpt-5.5"


async def test_removing_every_provider_clears_the_picker(qtbot):
    panel = await _panel(qtbot, _ANTHROPIC)
    panel._model_picker.select("anthropic:claude-opus-4-8", by_user=True)

    await _providers_now(panel, [])

    picker = panel._model_picker
    assert picker.current_id() is None
    assert picker.ids() == []
    assert "Select model" in picker.text()
    # What is left to show: every provider, each offering to be set up.
    assert [r.kind for r in picker.rows()].count("setup") == 4
    assert panel._cap_label.text() == ""


async def test_adding_a_provider_back_fills_the_picker_again(qtbot):
    panel = await _panel(qtbot, _ANTHROPIC)
    panel._model_picker.select("anthropic:claude-opus-4-8", by_user=True)
    await _providers_now(panel, [])

    await _providers_now(panel, _ANTHROPIC)

    assert panel._model_picker.current_id() == "anthropic:claude-opus-4-8"


async def test_automatic_subscription_choice_survives_repeated_refreshes(qtbot):
    panel = await _panel(qtbot, _CLAUDE + _ANTHROPIC, **{"ai.default_model": "claude-sonnet-4-6"})
    for entries in (_ANTHROPIC, _ANTHROPIC, [], _ANTHROPIC):
        await _providers_now(panel, entries)
        assert panel._model_picker.current_id() is None
    await _providers_now(panel, _ANTHROPIC + _CLAUDE)
    assert panel._model_picker.current_id() == "claude_oauth:claude-sonnet-4-6"


async def test_old_refresh_cannot_restore_disconnected_provider(qtbot):
    import asyncio

    panel = await _panel(qtbot, _CLAUDE)
    pending = asyncio.get_running_loop().create_future()
    manager = panel._provider_manager
    manager.get_all_models = lambda: pending
    old = asyncio.create_task(panel.populate_models())
    await asyncio.sleep(0)
    del manager.get_all_models
    await _providers_now(panel, [])
    pending.set_result(_CLAUDE)
    await old
    assert panel._model_picker.ids() == []
    assert panel._model_picker.current_id() is None


async def test_a_google_sign_in_is_treated_the_same(qtbot):
    signed_in = [_Entry("gemini_oauth", "Gemini (Google account)", "gemini-4-neon-xhigh")]
    paid = [_Entry("google", "Google", "gemini-3.1-pro-preview")]
    panel = await _panel(qtbot, signed_in + paid)
    panel._model_picker.select("gemini_oauth:gemini-4-neon-xhigh", by_user=True)

    await _providers_now(panel, paid)

    assert panel._model_picker.current_id() is None
    assert panel._cap_label.text() == "Google sign-in not connected · choose a model"
