"""A loop whose model's sign-in isn't connected asks once more before refusing."""

import asyncio

import pytest
from PyQt6.QtWidgets import QPushButton

from polyglot_ai.core.ai import gemini_oauth
from polyglot_ai.core.ai.provider_manager import ProviderManager
from polyglot_ai.core.review.loop import LoopState, Stop
from polyglot_ai.ui.panels import chat_review_loop
from tests.ui import test_chat_review_loop as loop_tests

project = loop_tests.project
GEMINI = "gemini_oauth:gemini-4-hydrogen-medium"


@pytest.fixture
def google(monkeypatch):
    """What Antigravity answers, one per check: True, False or None (nothing)."""
    answers: list = []

    async def refresh(self):
        said = answers.pop(0)
        self.sign_in_unknown = said is None
        self.is_authenticated = said is True
        return self.is_authenticated

    async def models(self):
        return ["gemini-4-hydrogen-medium"]

    monkeypatch.setattr(gemini_oauth.GeminiOAuthClient, "refresh", refresh)
    monkeypatch.setattr(gemini_oauth.GeminiOAuthClient, "list_models", models)
    return answers


@pytest.fixture
def panel(qtbot, project, monkeypatch):
    model = loop_tests._Model
    panel = loop_tests._panel(
        qtbot, project, model("claude_oauth", []), model("openai_oauth", []), reviewer=GEMINI
    )
    manager = panel._provider_manager = ProviderManager()

    class Claude:
        name, display_name = "claude_oauth", "Claude (Subscription)"

        async def list_models(self):
            return ["claude-opus-4-8"]

        def __getattr__(self, name):
            raise AttributeError(name)

    manager._providers["claude_oauth"] = Claude()
    manager.unanswered.add("gemini_oauth")
    panel.launched = []
    monkeypatch.setattr(
        chat_review_loop, "_launch", lambda _panel, state, **k: panel.launched.append(state)
    )
    monkeypatch.setattr(chat_review_loop, "confirm_providers", lambda *a, **k: True)
    return panel


async def _settle(panel):
    for _ in range(200):
        await asyncio.sleep(0.01)
        if not panel._checking_sign_in:
            await asyncio.sleep(0.02)
            return
    raise AssertionError("the sign-in check never ended")


def _said(panel) -> str:
    return "\n".join(loop_tests._texts(panel))


def _try_again(panel) -> list[QPushButton]:
    return [b for b in panel.findChildren(QPushButton) if b.text() == "Try again"]


async def test_audit_starts_by_itself_once_the_sign_in_answers(panel, google):
    google.append(True)
    panel._input.setPlainText("/audit look at the loop")
    panel._on_send()
    assert panel._input.toPlainText() == "/audit look at the loop" and not panel.launched
    await _settle(panel)

    (state,) = panel.launched
    assert state.audit and state.reviewer_id == GEMINI and state.task == "look at the loop"
    assert panel._input.toPlainText() == ""
    assert "Checking your Google sign-in" in _said(panel)
    assert "isn't a model you can use" not in _said(panel)


async def test_no_answer_says_so_and_offers_to_try_again(panel, google):
    google += [None, True]
    panel._input.setPlainText("/audit look at the loop")
    panel._on_send()
    await _settle(panel)

    assert not panel.launched and panel._input.toPlainText() == "/audit look at the loop"
    assert "Couldn't check your Google sign-in" in _said(panel)
    assert "Choose another" not in _said(panel) and "not signed in" not in _said(panel)
    (button,) = _try_again(panel)
    button.click()
    await _settle(panel)
    assert len(panel.launched) == 1 and panel._input.toPlainText() == ""


async def test_signed_out_is_said_plainly(panel, google):
    google.append(False)
    assert not chat_review_loop.start_loop(panel, "task")
    await _settle(panel)
    assert "You're not signed in to Google" in _said(panel) and not _try_again(panel)
    assert not panel.launched


async def test_what_you_changed_meanwhile_is_not_sent(panel, google):
    google.append(True)
    panel._input.setPlainText("/audit look at the loop")
    panel._on_send()
    panel._input.setPlainText("something else")
    await _settle(panel)
    assert not panel.launched and panel._input.toPlainText() == "something else"
    assert "Your message changed meanwhile" in _said(panel)


async def test_a_loop_does_not_start_in_another_conversation(panel, google):
    google.append(True)
    assert not chat_review_loop.start_loop(panel, "task")
    panel._current_conversation = None
    await _settle(panel)
    assert not panel.launched and "because you moved on" in _said(panel)


async def test_sending_twice_checks_once(panel, google):
    google.append(True)
    assert not chat_review_loop.start_loop(panel, "task")
    assert not chat_review_loop.start_loop(panel, "task")
    await _settle(panel)
    assert len(panel.launched) == 1 and "Still checking" in _said(panel)


@pytest.mark.parametrize("spec", ["latest:google", "gemini-4-hydrogen-medium"])
async def test_other_ways_to_name_the_model(panel, google, spec):
    google.append(True)
    assert not chat_review_loop.start_loop(panel, "task", {"reviewer": spec})
    await _settle(panel)
    assert panel.launched[0].reviewer_id == GEMINI


@pytest.mark.parametrize("stop", [Stop.STOPPED, Stop.AUDIT])
async def test_a_paused_loop_goes_on_once_the_sign_in_answers(panel, google, monkeypatch, stop):
    google.append(True)
    monkeypatch.setattr(chat_review_loop, "matches_project", lambda *a: True)
    state = LoopState(chat_review_loop.load_config(panel), "t", round=1)
    state.builder_id, state.reviewer_id = "claude_oauth:claude-opus-4-8", GEMINI
    if stop == Stop.AUDIT:
        state.audit = True
    state.finish(stop)
    panel._saved_loop = state
    if stop == Stop.AUDIT:
        calls = []
        monkeypatch.setattr(
            chat_review_loop, "_ready_to_resume", lambda *a: calls.append(a) and False
        )
        assert not chat_review_loop.fix_chosen(panel, state, ["F1"])
        assert not calls
        await _settle(panel)
        assert calls  # it went past the check, to the next step
    else:
        assert not chat_review_loop.resume_loop(panel, state)
        await _settle(panel)
        assert panel.launched == [state]
