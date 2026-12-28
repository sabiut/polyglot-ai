"""The chat only switches on what the selected model can do through its provider.

A model, or the way it is reached, may not be able to call tools or
read images. Before: the tool definitions were sent anyway and ignored,
Plan and Agent mode stayed lit while doing nothing, and attached images
were dropped without a word.

The Claude subscription and the Google sign-in both run through
another program's CLI. Both pass Polyglot AI's tools on to the model;
neither takes images.
"""

from __future__ import annotations

import pytest

from polyglot_ai.constants import EVT_AI_MODELS_CHANGED
from polyglot_ai.core.ai import model_catalog
from polyglot_ai.core.ai.models import Conversation, Message, StreamChunk
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.ui.panels.chat_panel import ChatPanel

_TOOLS = [{"type": "function", "function": {"name": "file_read", "parameters": {}}}]


@pytest.fixture
def text_only_sign_in(monkeypatch):
    """A sign-in that passes on neither tools nor images, as the Google one once did."""
    monkeypatch.setitem(
        model_catalog._PROVIDER_LIMITS, "gemini_oauth", frozenset({"tools", "vision"})
    )


class _Provider:
    """Answers in one chunk and remembers what it was sent."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.display_name = name
        self.requests: list[dict] = []

    async def stream_chat(self, *, messages, model, tools=None, system_prompt=None, **kw):
        self.requests.append({"model": model, "tools": tools, "system": system_prompt or ""})
        yield StreamChunk(delta_content="Hello.")


class _ProviderManager:
    has_providers = True

    def __init__(self, provider, model_id):
        self._provider = provider
        self._model_id = model_id

    def get_provider_for_model(self, full_id):
        return self._provider, self._model_id


def _panel(qtbot, full_id: str):
    provider_name, model_id = full_id.split(":", 1)
    provider = _Provider(provider_name)
    panel = ChatPanel()
    qtbot.addWidget(panel)
    panel._db = None
    panel._provider_manager = _ProviderManager(provider, model_id)
    panel._tool_registry = None
    panel._tools = list(_TOOLS)
    panel._mcp_client = None
    panel._context_builder = None
    panel._plan_mode = False
    panel._search_mode = False
    panel._active_task = None
    panel._task_manager = None
    panel._get_selected_model = lambda: (full_id, model_id)
    conv = Conversation(title="t", model=full_id)
    conv.messages.append(Message(role="user", content="hello"))
    panel._current_conversation = conv
    panel.said = []
    panel._add_system_message = panel.said.append
    return panel, provider


# ── What is sent ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_model_that_can_call_tools_is_sent_them(qtbot):
    panel, provider = _panel(qtbot, "anthropic:claude-opus-4-8")

    await panel._stream_response()

    assert provider.requests[0]["tools"] == _TOOLS
    assert "[NO TOOLS IN THIS CHAT]" not in provider.requests[0]["system"]


@pytest.mark.asyncio
async def test_the_claude_subscription_is_sent_tools_like_any_other_model(qtbot):
    panel, provider = _panel(qtbot, "claude_oauth:claude-opus-4-8")
    panel._plan_mode = True
    panel._search_mode = True

    await panel._stream_response()

    request = provider.requests[0]
    assert request["tools"] == _TOOLS
    assert "[NO TOOLS IN THIS CHAT]" not in request["system"]
    assert "[PLAN MODE ACTIVE]" in request["system"]
    assert "[WEB SEARCH ENABLED]" in request["system"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("text_only_sign_in")
async def test_a_text_only_sign_in_is_sent_no_tools_and_told_so(qtbot):
    panel, provider = _panel(qtbot, "gemini_oauth:gemini-4-hydrogen-high")

    await panel._stream_response()

    request = provider.requests[0]
    assert request["tools"] is None
    # Told plainly, so it doesn't claim to have read or changed a file.
    assert "[NO TOOLS IN THIS CHAT]" in request["system"]
    assert "[PLAN MODE ACTIVE]" not in request["system"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("text_only_sign_in")
async def test_plan_mode_left_on_does_not_ask_a_text_only_model_for_a_plan(qtbot):
    panel, provider = _panel(qtbot, "gemini_oauth:gemini-4-hydrogen-high")
    panel._plan_mode = True
    panel._search_mode = True

    await panel._stream_response()

    system = provider.requests[0]["system"]
    assert "[PLAN MODE ACTIVE]" not in system
    assert "[WEB SEARCH ENABLED]" not in system
    assert "[NO TOOLS IN THIS CHAT]" in system


@pytest.mark.asyncio
async def test_a_model_known_not_to_call_tools_is_sent_none(qtbot):
    panel, provider = _panel(qtbot, "google:gemini-3.1-flash-lite-preview")

    await panel._stream_response()

    assert provider.requests[0]["tools"] is None


@pytest.mark.asyncio
async def test_a_model_newer_than_the_catalogue_still_gets_tools(qtbot):
    panel, provider = _panel(qtbot, "anthropic:claude-opus-9")

    await panel._stream_response()

    assert provider.requests[0]["tools"] == _TOOLS


# ── What the toolbar offers ──────────────────────────────────────────


@pytest.mark.usefixtures("text_only_sign_in")
def test_plan_agent_and_search_are_switched_off_for_a_text_only_model(qtbot):
    panel, _ = _panel(qtbot, "gemini_oauth:gemini-4-hydrogen-high")

    panel._on_model_changed("gemini_oauth:gemini-4-hydrogen-high")

    for button in (panel._plan_btn, panel._agent_btn, panel._search_btn):
        assert not button.isEnabled()
        assert "Google sign-in" in button.toolTip()
        assert "Google (API key)" in button.toolTip()
    assert panel._cap_label.text() == "Text chat only"


def test_plan_agent_and_search_work_on_the_claude_subscription(qtbot):
    panel, _ = _panel(qtbot, "claude_oauth:claude-opus-4-8")
    before = [b.toolTip() for b in (panel._plan_btn, panel._agent_btn, panel._search_btn)]

    panel._on_model_changed("claude_oauth:claude-opus-4-8")

    buttons = (panel._plan_btn, panel._agent_btn, panel._search_btn)
    assert all(b.isEnabled() for b in buttons)
    assert [b.toolTip() for b in buttons] == before
    # It can call tools; images are the one thing this route can't take.
    assert "Tools" in panel._cap_label.text()
    assert "Vision" not in panel._cap_label.text()


@pytest.mark.usefixtures("text_only_sign_in")
def test_they_come_back_with_their_own_tooltips_for_a_capable_model(qtbot):
    panel, _ = _panel(qtbot, "gemini_oauth:gemini-4-hydrogen-high")
    before = [b.toolTip() for b in (panel._plan_btn, panel._agent_btn, panel._search_btn)]

    panel._on_model_changed("gemini_oauth:gemini-4-hydrogen-high")
    panel._on_model_changed("anthropic:claude-opus-4-8")

    buttons = (panel._plan_btn, panel._agent_btn, panel._search_btn)
    assert all(b.isEnabled() for b in buttons)
    assert [b.toolTip() for b in buttons] == before
    assert "Tools" in panel._cap_label.text()


def test_a_model_without_tools_says_which_model_is_the_problem(qtbot):
    panel, _ = _panel(qtbot, "google:gemini-3.1-flash-lite-preview")

    panel._on_model_changed("google:gemini-3.1-flash-lite-preview")

    assert not panel._agent_btn.isEnabled()
    assert "can't call tools" in panel._agent_btn.toolTip()
    assert "subscription" not in panel._agent_btn.toolTip()


@pytest.mark.asyncio
@pytest.mark.usefixtures("text_only_sign_in")
async def test_a_plan_is_not_run_with_a_model_that_cannot_carry_it_out(qtbot):
    panel, provider = _panel(qtbot, "gemini_oauth:gemini-4-hydrogen-high")

    await panel._run_plan_execution(object())

    assert provider.requests == []
    assert len(panel.said) == 1
    assert panel.said[0].startswith("This plan can't be run with the selected model.")


# ── Images ───────────────────────────────────────────────────────────


def _send_with_image(panel, tmp_path, count=1):
    panel._start_stream_task = lambda: None
    from PyQt6.QtGui import QPixmap
    from polyglot_ai.ui.panels import chat_attachments

    image = QPixmap(4, 4)
    image.fill()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(chat_attachments, "ATTACH_DIR", tmp_path)
        for _ in range(count):
            panel._attachments.add_from_pixmap(image)
        panel._input.setPlainText("what is this?")
        panel._on_send()


def test_an_image_the_subscription_cannot_take_is_called_out(qtbot, tmp_path):
    panel, _ = _panel(qtbot, "claude_oauth:claude-opus-4-8")

    _send_with_image(panel, tmp_path)

    assert panel.said == [
        "The image wasn't sent: your Claude subscription can't take images here. "
        "Pick the same model under Anthropic (API key) to send images."
    ]


def test_several_images_to_a_model_without_vision(qtbot, tmp_path):
    panel, _ = _panel(qtbot, "deepseek:deepseek-v4-flash")

    _send_with_image(panel, tmp_path, count=2)

    assert len(panel.said) == 1
    assert panel.said[0].startswith(
        "The 2 images weren't sent: deepseek-v4-flash can't read images"
    )


def test_an_image_to_a_model_with_vision_needs_no_notice(qtbot, tmp_path):
    panel, _ = _panel(qtbot, "anthropic:claude-opus-4-8")

    _send_with_image(panel, tmp_path)

    assert panel.said == []


# ── Keeping the list current ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_picker_is_rebuilt_when_a_models_availability_changes(qtbot):
    import asyncio

    panel, _ = _panel(qtbot, "anthropic:claude-opus-4-8")
    rebuilt = []

    async def populate():
        rebuilt.append(True)

    panel.populate_models = populate
    bus = EventBus()
    panel.set_event_bus(bus)

    bus.emit(EVT_AI_MODELS_CHANGED, provider="anthropic", model="claude-opus-4-8")
    await asyncio.sleep(0.05)

    assert rebuilt == [True]


# ── The Google sign-in is text chat only too ─────────────────────────


@pytest.mark.asyncio
async def test_the_google_sign_in_is_sent_tools_like_any_other_model(qtbot):
    panel, provider = _panel(qtbot, "gemini_oauth:gemini-4-neon-xhigh")
    panel._plan_mode = True
    panel._search_mode = True

    await panel._stream_response()

    request = provider.requests[0]
    assert request["tools"] == _TOOLS
    assert "[NO TOOLS IN THIS CHAT]" not in request["system"]
    assert "[PLAN MODE ACTIVE]" in request["system"]
    assert "[WEB SEARCH ENABLED]" in request["system"]


def test_plan_agent_and_search_work_on_the_google_sign_in(qtbot):
    panel, _ = _panel(qtbot, "gemini_oauth:gemini-4-neon-xhigh")
    before = [b.toolTip() for b in (panel._plan_btn, panel._agent_btn, panel._search_btn)]

    panel._on_model_changed("gemini_oauth:gemini-4-neon-xhigh")

    buttons = (panel._plan_btn, panel._agent_btn, panel._search_btn)
    assert all(b.isEnabled() for b in buttons)
    assert [b.toolTip() for b in buttons] == before
    assert panel._cap_label.text() != "Text chat only"


@pytest.mark.usefixtures("text_only_sign_in")
def test_a_text_only_sign_in_names_itself_and_what_to_pick_instead(qtbot):
    panel, _ = _panel(qtbot, "gemini_oauth:gemini-4-neon-xhigh")

    panel._on_model_changed("gemini_oauth:gemini-4-neon-xhigh")

    for button in (panel._plan_btn, panel._agent_btn, panel._search_btn):
        assert not button.isEnabled()
        assert "Google sign-in, which is text chat only" in button.toolTip()
        assert "a Gemini model under Google (API key)" in button.toolTip()
    assert panel._cap_label.text() == "Text chat only"


def test_an_image_the_google_sign_in_cannot_take_is_called_out(qtbot, tmp_path):
    panel, _ = _panel(qtbot, "gemini_oauth:gemini-4-neon-xhigh")

    _send_with_image(panel, tmp_path)

    assert panel.said == [
        "The image wasn't sent: your Google sign-in can't take images here. "
        "Pick a Gemini model under Google (API key) to send images."
    ]


# ── Files named with @path ───────────────────────────────────────────


def _send(panel, project, text):
    panel._start_stream_task = lambda: None
    panel._get_project_root = lambda: str(project)
    panel._current_conversation = None
    panel._input.setPlainText(text)
    panel._on_send()
    return panel._current_conversation.messages[-1].content


def test_a_file_named_in_the_message_is_sent_with_it(qtbot, tmp_path):
    (tmp_path / "app.py").write_text("ANSWER = 42\n")
    panel, _ = _panel(qtbot, "openai:gpt-5.5")

    sent = _send(panel, tmp_path, "explain @app.py")

    assert "ANSWER = 42" in sent and panel.said == []


def test_a_file_outside_the_project_is_not_sent_and_the_user_is_told(qtbot, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "private.txt").write_text("NOT FOR THE PROVIDER\n")
    panel, _ = _panel(qtbot, "openai:gpt-5.5")

    sent = _send(panel, project, "read @../private.txt")

    assert "NOT FOR THE PROVIDER" not in sent
    assert "(not attached: it is outside the project)" in sent
    assert panel.said == ["@../private.txt was not attached: it is outside the project."]


def test_a_secrets_file_named_in_the_message_is_not_sent(qtbot, tmp_path):
    (tmp_path / ".env").write_text("DB=hunter2hunter2\n")
    panel, _ = _panel(qtbot, "openai:gpt-5.5")

    sent = _send(panel, tmp_path, "what is in @.env")

    assert "hunter2" not in sent
    assert panel.said == ["@.env was not attached: its name says it holds secrets."]


async def test_context_switch_and_inspector_do_not_send_preview(qtbot, tmp_path):
    import asyncio
    from PyQt6.QtWidgets import QMessageBox
    from polyglot_ai.core.ai.context import ContextBuilder
    from polyglot_ai.core.indexer import ProjectIndexer

    panel, provider = _panel(qtbot, "gemini_oauth:gemini-default")
    (tmp_path / "hello.py").write_text("def hello(): return 51234")
    index = ProjectIndexer()
    index._build_sync(tmp_path)
    panel._context_builder = ContextBuilder(tmp_path)
    panel._context_builder.set_indexer(index)
    panel._settings = {"ai.auto_context": False}
    await panel._stream_response()
    assert "51234" not in provider.requests[0]["system"]
    panel._settings = {"ai.context_mode": "smart"}
    panel._input.setPlainText("hello")
    panel._show_context()
    box = panel.findChild(QMessageBox)
    for _ in range(100):
        if box.detailedText():
            break
        await asyncio.sleep(0.01)
    assert "51234" in box.detailedText()
    assert len(provider.requests) == 1
    box.close()


# ── Pressing a switched-off button ───────────────────────────────────


@pytest.mark.parametrize("which", ["_plan_btn", "_agent_btn", "_search_btn"])
@pytest.mark.usefixtures("text_only_sign_in")
def test_pressing_a_switched_off_button_says_why(qtbot, which):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QToolTip

    model = "gemini_oauth:gemini-4-hydrogen-high"
    panel, _ = _panel(qtbot, model)
    panel._on_model_changed(model)
    panel.show()
    qtbot.waitExposed(panel)
    qtbot.waitActive(panel)
    button = getattr(panel, which)
    assert not button.isEnabled()

    # Deliver a complete click through the window so Qt also processes the
    # release that used to dismiss the tooltip immediately.
    pos = button.mapTo(panel, button.rect().center())
    QTest.mouseClick(panel.windowHandle(), Qt.MouseButton.LeftButton, pos=pos)
    assert not QToolTip.isVisible()  # not during the click, which would dismiss it
    qtbot.waitUntil(QToolTip.isVisible, timeout=2000)
    qtbot.wait(700)  # and it is still there well after the button came up
    assert QToolTip.isVisible()
    assert QToolTip.text() == button.toolTip()
    assert "Google sign-in" in QToolTip.text()
    assert "text chat only" in QToolTip.text()
    assert "Google (API key)" in QToolTip.text()
    assert not button.isChecked()

    panel._on_model_changed("openai:gpt-5.5")
    qtbot.waitUntil(lambda: not QToolTip.isVisible(), timeout=1000)
    assert button.isEnabled()


@pytest.mark.parametrize(
    "case", ["enabled", "parent_disabled", "button_disabled", "right", "middle"]
)
@pytest.mark.usefixtures("text_only_sign_in")
def test_only_model_restricted_left_clicks_explain(qtbot, monkeypatch, case):
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QToolTip

    mouse = {"right": Qt.MouseButton.RightButton, "middle": Qt.MouseButton.MiddleButton}
    model = "gemini_oauth:gemini-4-hydrogen-high" if case in mouse else "openai:gpt-5.5"
    panel, _ = _panel(qtbot, model)
    panel._on_model_changed(model)
    panel.show()
    if case == "parent_disabled":
        panel.setEnabled(False)
    elif case == "button_disabled":
        panel._plan_btn.setEnabled(False)

    shown = []
    monkeypatch.setattr(QToolTip, "showText", lambda *args: shown.append(args))
    qtbot.mouseClick(panel._plan_btn, mouse.get(case, Qt.MouseButton.LeftButton))
    qtbot.wait(400)  # an explanation, had there been one, would be up by now
    assert not shown
    assert panel._plan_btn.isChecked() == (case == "enabled")


@pytest.mark.usefixtures("text_only_sign_in")
def test_a_click_that_also_wakes_the_window_still_gets_its_explanation(qtbot):
    """Qt hides tooltips when a window becomes active, as a click on a background app does."""
    from PyQt6.QtCore import QEvent, Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication, QToolTip

    model = "gemini_oauth:gemini-4-hydrogen-high"
    panel, _ = _panel(qtbot, model)
    panel._on_model_changed(model)
    panel.show()
    qtbot.waitExposed(panel)

    pos = panel._agent_btn.mapTo(panel, panel._agent_btn.rect().center())
    QTest.mouseClick(panel.windowHandle(), Qt.MouseButton.LeftButton, pos=pos)
    QApplication.sendEvent(panel, QEvent(QEvent.Type.WindowActivate))

    qtbot.waitUntil(QToolTip.isVisible, timeout=2000)
    assert "Google sign-in" in QToolTip.text()


@pytest.mark.parametrize("next_model", ["openai:gpt-5.5", "google:gemini-3.1-flash-lite-preview"])
@pytest.mark.usefixtures("text_only_sign_in")
def test_an_explanation_on_its_way_is_dropped_if_the_model_changed(qtbot, monkeypatch, next_model):
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QToolTip

    model = "gemini_oauth:gemini-4-hydrogen-high"
    panel, _ = _panel(qtbot, model)
    panel._on_model_changed(model)
    panel.show()
    shown = []
    monkeypatch.setattr(QToolTip, "showText", lambda *args: shown.append(args))

    qtbot.mouseClick(panel._plan_btn, Qt.MouseButton.LeftButton)
    panel._on_model_changed(next_model)  # before the explanation appears
    qtbot.wait(400)

    assert not shown


def test_switching_back_to_a_capable_model_brings_the_buttons_back(qtbot):
    panel, _ = _panel(qtbot, "openai:gpt-5.5")

    for model, usable in (
        ("gemini_oauth:gemini-4-hydrogen-high", True),
        ("openai_oauth:gpt-5.5", True),
        ("claude_oauth:claude-opus-4-8", True),
        ("google:gemini-3.1-flash-lite-preview", False),
        ("anthropic:claude-opus-4-8", True),
    ):
        panel._on_model_changed(model)
        buttons = (panel._plan_btn, panel._agent_btn, panel._search_btn)
        assert [b.isEnabled() for b in buttons] == [usable] * 3, model


def test_a_panel_closed_before_its_scroll_timer_fires_raises_nothing(qtbot):
    """The timer outlived the panel and failed whichever test ran next."""
    from PyQt6 import sip

    panel, _ = _panel(qtbot, "openai:gpt-5.5")
    panel._scroll_to_bottom()

    sip.delete(panel._scroll)
    qtbot.wait(120)  # pytest-qt fails the test on an exception in the event loop


# ── A reply that fails after asking for a tool ───────────────────────


class _Scripted(_Provider):
    """Yields the chunks it was given, whatever it is asked."""

    def __init__(self, name: str, chunks) -> None:
        super().__init__(name)
        self._chunks = chunks

    async def stream_chat(self, *, messages, model, tools=None, system_prompt=None, **kw):
        self.requests.append({"model": model, "tools": tools, "system": system_prompt or ""})
        for chunk in self._chunks:
            yield chunk


def _asked_then_failed():
    from polyglot_ai.core.ai.models import FINISH_ERROR

    call = {"index": 0, "id": "call_1"}
    call["function"] = {"name": "shell_exec", "arguments": '{"command": "rm -rf build"}'}
    return [
        StreamChunk(delta_content="Cleaning up."),
        StreamChunk(tool_calls=[call]),
        StreamChunk(delta_content="\n\n**Usage limit reached**", finish_reason=FINISH_ERROR),
    ]


def _scripted_panel(qtbot, full_id, chunks):
    panel, _ = _panel(qtbot, full_id)
    provider = _Scripted(full_id.split(":", 1)[0], chunks)
    panel._provider_manager = _ProviderManager(provider, full_id.split(":", 1)[1])
    ran = []

    async def run(tool_calls, *args):
        ran.append([call.function_name for call in tool_calls])

    panel._run_agent_loop = run
    panel._handle_plan_creation = run
    return panel, provider, ran


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    ["claude_oauth:claude-opus-4-8", "gemini_oauth:gemini-4-hydrogen-high", "openai:gpt-5.5"],
)
async def test_a_tool_asked_for_by_a_reply_that_then_failed_is_not_run(qtbot, model):
    panel, _provider, ran = _scripted_panel(qtbot, model, _asked_then_failed())

    await panel._stream_response()

    assert ran == []
    saved = panel._current_conversation.messages[-1]
    assert saved.role == "assistant" and not saved.tool_calls
    # What it said, and why it stopped, are still there to read.
    assert "Cleaning up." in saved.content and "Usage limit reached" in saved.content


@pytest.mark.asyncio
async def test_the_same_goes_for_the_turn_after_a_tool_result(qtbot):
    model = "claude_oauth:claude-opus-4-8"
    panel, provider, _ran = _scripted_panel(qtbot, model, _asked_then_failed())

    asked = await panel._stream_followup(provider, "claude-opus-4-8", "Claude", "")

    assert asked is None
    assert not panel._current_conversation.messages[-1].tool_calls


@pytest.mark.asyncio
async def test_a_tool_asked_for_by_a_reply_that_completed_is_run(qtbot):
    chunks = _asked_then_failed()[:2] + [StreamChunk(finish_reason="tool_calls")]
    panel, _provider, ran = _scripted_panel(qtbot, "claude_oauth:claude-opus-4-8", chunks)

    await panel._stream_response()

    assert ran == [["shell_exec"]]


# ── The Google sign-in's stand-in model ──────────────────────────────


@pytest.mark.asyncio
async def test_the_google_account_default_model_gets_tools_too(qtbot):
    """Offered when the CLI can't list models. It was still marked as having none."""
    from polyglot_ai.core.ai.gemini_oauth import ACCOUNT_DEFAULT, GeminiOAuthClient

    GeminiOAuthClient(EventBus(), check=False)  # registers the stand-in model
    model = f"gemini_oauth:{ACCOUNT_DEFAULT}"
    panel, provider = _panel(qtbot, model)

    panel._on_model_changed(model)
    await panel._stream_response()

    assert all(b.isEnabled() for b in (panel._plan_btn, panel._agent_btn, panel._search_btn))
    assert provider.requests[0]["tools"] == _TOOLS
    assert model_catalog.capabilities(model)["tools"] is True
    assert model_catalog.capabilities(model)["vision"] is False


# ── A reply that asks for a tool and never finishes ──────────────────

_NOT_WHOLE = [
    pytest.param([StreamChunk(finish_reason="length")], "ran out of output tokens", id="length"),
    pytest.param(
        [StreamChunk(finish_reason="content_filter")], "content filter", id="content-filter"
    ),
    pytest.param([], "without saying it was complete", id="no-finish"),
]


def _asked_then(ending):
    return _asked_then_failed()[:2] + list(ending)


@pytest.mark.asyncio
@pytest.mark.parametrize(("ending", "why"), _NOT_WHOLE)
async def test_a_tool_asked_for_by_a_reply_that_did_not_finish_is_not_run(qtbot, ending, why):
    panel, _provider, ran = _scripted_panel(qtbot, "openai:gpt-5.5", _asked_then(ending))
    told = []
    panel._add_system_message = told.append

    await panel._stream_response()

    assert ran == []
    saved = panel._current_conversation.messages[-1]
    assert saved.role == "assistant" and not saved.tool_calls
    # Something was asked for and then nothing happened: that is said.
    assert len(told) == 1 and why in told[0] and "nothing was run" in told[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("ending", "why"), _NOT_WHOLE)
async def test_nor_is_one_from_the_turn_after_a_tool_result(qtbot, ending, why):
    panel, provider, _ran = _scripted_panel(qtbot, "openai:gpt-5.5", _asked_then(ending))
    told = []
    panel._add_system_message = told.append

    asked = await panel._stream_followup(provider, "gpt-5.5", "GPT", "")

    assert asked is None
    assert not panel._current_conversation.messages[-1].tool_calls
    assert len(told) == 1 and why in told[0]


# ── No changes or commands are proposed from a reply that is not whole ──

_PROPOSES = "Here you go.\n\n```python app.py\nprint('hi')\n```\n\n$ rm -rf build\n"


def _proposing(ending):
    return [StreamChunk(delta_content=_PROPOSES), *ending]


def _watch_proposals(panel):
    offered = []

    async def auto_apply(content):
        offered.append(content)

    panel._auto_apply = auto_apply
    return offered


def _failed_chunk():
    from polyglot_ai.core.ai.models import FINISH_ERROR

    return StreamChunk(delta_content="\n\n**Usage limit reached**", finish_reason=FINISH_ERROR)


_HALF_A_JOB = [
    pytest.param("failed", id="failed"),
    pytest.param("length", id="length"),
    pytest.param("content_filter", id="content-filter"),
    # The stream just stopped coming: no error, and no word that it was done.
    pytest.param("interrupted", id="interrupted"),
]


def _ending(kind):
    if kind == "failed":
        return [_failed_chunk()]
    return [] if kind == "interrupted" else [StreamChunk(finish_reason=kind)]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", _HALF_A_JOB)
async def test_a_reply_that_is_not_whole_proposes_no_changes_or_commands(qtbot, kind):
    panel, _provider, _ran = _scripted_panel(qtbot, "openai:gpt-5.5", _proposing(_ending(kind)))
    offered = _watch_proposals(panel)

    await panel._stream_response()

    assert offered == []
    # What it wrote is still there to read.
    assert "rm -rf build" in panel._current_conversation.messages[-1].content


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", _HALF_A_JOB)
async def test_nor_does_one_that_follows_a_tool_result(qtbot, kind):
    panel, provider, _ran = _scripted_panel(qtbot, "openai:gpt-5.5", _proposing(_ending(kind)))
    offered = _watch_proposals(panel)

    await panel._stream_followup(provider, "gpt-5.5", "GPT", "")

    assert offered == []


@pytest.mark.asyncio
async def test_a_whole_reply_still_proposes_them(qtbot):
    whole = _proposing([StreamChunk(finish_reason="stop")])
    panel, provider, _ran = _scripted_panel(qtbot, "openai:gpt-5.5", whole)
    offered = _watch_proposals(panel)

    await panel._stream_response()
    await panel._stream_followup(provider, "gpt-5.5", "GPT", "")

    assert offered == [_PROPOSES, _PROPOSES]


def _approval_buttons(panel) -> list[str]:
    from PyQt6.QtWidgets import QPushButton

    return [
        button.text()
        for button in panel.findChildren(QPushButton)
        if button.text() in ("Yes, apply", "Run")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", _HALF_A_JOB)
async def test_with_a_project_open_such_a_reply_makes_no_approval_buttons(qtbot, tmp_path, kind):
    """The same, with nothing stubbed: no "Yes, apply", no "Run"."""
    panel, _provider, _ran = _scripted_panel(qtbot, "openai:gpt-5.5", _proposing(_ending(kind)))
    panel._get_project_root = lambda: tmp_path

    await panel._stream_response()

    assert _approval_buttons(panel) == []


@pytest.mark.asyncio
async def test_with_a_project_open_a_whole_reply_makes_them(qtbot, tmp_path):
    whole = _proposing([StreamChunk(finish_reason="stop")])
    panel, _provider, _ran = _scripted_panel(qtbot, "openai:gpt-5.5", whole)
    panel._get_project_root = lambda: tmp_path

    await panel._stream_response()

    assert _approval_buttons(panel) == ["Yes, apply", "Run"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "why"),
    [
        ("interrupted", "The reply ended without saying it was complete"),
        ("length", "The reply ran out of output tokens"),
        ("content_filter", "The reply was stopped by a content filter"),
    ],
)
async def test_the_user_is_told_why_nothing_is_offered(qtbot, kind, why):
    panel, provider, _ran = _scripted_panel(qtbot, "openai:gpt-5.5", _proposing(_ending(kind)))
    told = []
    panel._add_system_message = told.append

    await panel._stream_response()
    await panel._stream_followup(provider, "gpt-5.5", "GPT", "")

    assert len(told) == 2
    assert all(note.startswith(why) and "no changes or commands" in note for note in told)


@pytest.mark.asyncio
async def test_a_failed_or_whole_reply_gets_no_such_note(qtbot):
    for ending in ([_failed_chunk()], [StreamChunk(finish_reason="stop")]):
        panel, _provider, _ran = _scripted_panel(qtbot, "openai:gpt-5.5", _proposing(ending))
        told = []
        panel._add_system_message = told.append
        _watch_proposals(panel)

        await panel._stream_response()

        assert told == []


# ── Getting a slow-starting provider ready ───────────────────────────


class _SlowStarter(_Provider):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.told: list[tuple] = []

    def warm_up(self, model, tools=None):
        self.told.append((model, tools))


def test_picking_a_model_tells_its_provider_what_is_coming(qtbot):
    model = "gemini_oauth:gemini-4-hydrogen-high"
    panel, _ = _panel(qtbot, model)
    provider = _SlowStarter("gemini_oauth")
    panel._provider_manager = _ProviderManager(provider, "gemini-4-hydrogen-high")

    panel._on_model_changed(model)

    assert provider.told == [("gemini-4-hydrogen-high", _TOOLS)]


def test_a_provider_with_nothing_to_prepare_is_left_alone(qtbot):
    panel, provider = _panel(qtbot, "openai:gpt-5.5")

    panel._on_model_changed("openai:gpt-5.5")  # has no warm_up: nothing happens

    assert provider.requests == []


def test_a_provider_that_fails_to_prepare_does_not_break_picking_a_model(qtbot):
    model = "gemini_oauth:gemini-4-hydrogen-high"
    panel, _ = _panel(qtbot, model)

    class _Broken(_SlowStarter):
        def warm_up(self, model, tools=None):
            raise RuntimeError("no CLI")

    panel._provider_manager = _ProviderManager(_Broken("gemini_oauth"), "gemini-4-hydrogen-high")

    panel._on_model_changed(model)

    assert panel._plan_btn.isEnabled()


def test_moving_to_another_providers_model_stops_the_one_left_waiting(qtbot):
    panel, _ = _panel(qtbot, "openai:gpt-5.5")
    chosen = panel._provider_manager._provider

    class _Left(_SlowStarter):
        released = 0

        def release(self):
            self.released += 1

    left = _Left("gemini_oauth")
    panel._provider_manager.get_all_providers = lambda: [chosen, left]

    panel._on_model_changed("openai:gpt-5.5")

    assert left.released == 1 and left.told == []
