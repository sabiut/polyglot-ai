"""Review panel → "Reviewed by": the model that reviews, apart from the chat's.

A review used to run on whichever model the chat had selected, so a
second opinion from another model meant switching the chat first. The
panel now has its own choice, which is kept, and it never falls back
to a different model than the one chosen.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QLabel

from polyglot_ai.core.review import review_engine
from polyglot_ai.core.review.models import ReviewResult
from polyglot_ai.ui.panels.review_panel import ReviewPanel
from polyglot_ai.ui.widgets.model_picker import ModelOption

CLAUDE = "claude_oauth:claude-opus-4-8"
CLAUDE_KEY = "anthropic:claude-opus-4-8"
GPT = "openai_oauth:gpt-5.5"

_OPTIONS = [
    ModelOption("claude_oauth", "Claude (Subscription)", "claude-opus-4-8"),
    ModelOption("anthropic", "Anthropic", "claude-opus-4-8"),
    ModelOption("openai_oauth", "OpenAI (Subscription)", "gpt-5.5"),
]


class _Settings:
    def __init__(self, **values):
        self.values = values

    def get(self, key):
        return self.values.get(key)

    async def set(self, key, value):
        self.values[key] = value


class _Engine:
    """Records which model each review was asked of."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def review_diff(self, diff_text, model_id=""):
        self.asked.append(model_id)
        provider, _, model = model_id.partition(":")
        return ReviewResult(summary="Looks fine.", files_reviewed=1, model=model, provider=provider)

    async def review_content(self, files, mode, model_id=""):
        self.asked.append(model_id)
        return ReviewResult(summary="Looks fine.", files_reviewed=len(files))


class _Provider:
    def __init__(self, display_name):
        self.display_name = display_name


class _Manager:
    def get_provider(self, name):
        return {"openai_oauth": _Provider("OpenAI (Subscription)")}.get(name)

    def get_provider_for_model(self, full_id):
        return None


class _Review:
    """A Review panel beside a chat that is on ``chat`` and offers ``options``."""

    def __init__(self, qtbot, monkeypatch, *, chat=CLAUDE, options=_OPTIONS, saved=None):
        self.chat = chat
        self.options = list(options)
        self.engine = _Engine()
        self.settings = _Settings(**({"review.model": saved} if saved is not None else {}))
        panel = self.panel = ReviewPanel()
        qtbot.addWidget(panel)
        panel._settings = self.settings  # a top-level panel is its own window()
        monkeypatch.setattr(panel, "_model_options", lambda: list(self.options))
        monkeypatch.setattr(panel, "_chat_model", lambda: self.chat)
        panel.set_review_engine(self.engine)
        panel.set_provider_manager(_Manager())
        panel.set_project_root("/tmp/project")

        async def diff(root, mode="working"):
            return "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"

        monkeypatch.setattr(review_engine, "get_git_diff", diff)
        panel._fill_reviewers()

    @property
    def combo(self):
        return self.panel._reviewer_combo

    def entries(self) -> list[tuple[str, str]]:
        """``(text, full id)`` for the entries that can be chosen."""
        combo = self.combo
        return [
            (combo.itemText(i), combo.itemData(i))
            for i in range(combo.count())
            if combo.model().item(i).isEnabled()
        ]

    def choose(self, full_id: str) -> None:
        index = next(i for i in range(self.combo.count()) if self.combo.itemData(i) == full_id)
        self.combo.setCurrentIndex(index)
        self.combo.activated.emit(index)

    async def run(self) -> str:
        """Run a review; returns the text now shown in the panel."""
        self.panel._on_run_review()
        for _ in range(200):
            await asyncio.sleep(0.01)
            if self.panel._run_btn.isEnabled():
                break
        return " | ".join(label.text() for label in self.panel._content.findChildren(QLabel))


# ── The list ─────────────────────────────────────────────────────────


def test_it_starts_on_the_chats_model(qtbot, monkeypatch):
    review = _Review(qtbot, monkeypatch)

    assert review.combo.currentText() == "Chat's model"
    assert review.combo.currentData() == ""
    described = review.combo.itemData(0, Qt.ItemDataRole.UserRole + 1)
    assert "Claude Opus 4.8" in described  # which model that is right now


def test_every_model_the_chat_offers_can_be_chosen(qtbot, monkeypatch):
    review = _Review(qtbot, monkeypatch)

    assert [full_id for _text, full_id in review.entries()] == ["", CLAUDE, CLAUDE_KEY, GPT]


def test_a_model_offered_two_ways_says_which_is_which(qtbot, monkeypatch):
    """A subscription and an API key are billed differently."""
    review = _Review(qtbot, monkeypatch)
    combo = review.combo

    tags = {
        combo.itemData(i): combo.itemData(i, Qt.ItemDataRole.UserRole + 1)
        for i in range(combo.count())
    }
    assert tags[CLAUDE] == "Subscription" and tags[CLAUDE_KEY] == "API key"


def test_the_list_follows_the_chat_when_it_is_opened(qtbot, monkeypatch):
    review = _Review(qtbot, monkeypatch, options=_OPTIONS[:2])
    assert GPT not in dict((full_id, text) for text, full_id in review.entries())

    review.options = list(_OPTIONS)  # signed in to ChatGPT since
    review.combo.about_to_open.emit()

    assert GPT in [full_id for _text, full_id in review.entries()]


# ── Which model a review runs on ─────────────────────────────────────


async def test_with_nothing_chosen_the_chats_model_reviews(qtbot, monkeypatch):
    review = _Review(qtbot, monkeypatch, chat=CLAUDE)

    await review.run()
    review.chat = GPT  # the chat moves on, and the review follows it
    await review.run()

    assert review.engine.asked == [CLAUDE, GPT]


async def test_a_chosen_reviewer_reviews_whatever_the_chat_is_on(qtbot, monkeypatch):
    review = _Review(qtbot, monkeypatch, chat=CLAUDE)
    review.choose(GPT)

    shown = await review.run()
    review.chat = CLAUDE_KEY
    await review.run()

    assert review.engine.asked == [GPT, GPT]
    assert "GPT-5.5 · OpenAI (Subscription)" in shown  # the result says who reviewed


async def test_the_scans_use_the_chosen_reviewer_too(qtbot, monkeypatch):
    review = _Review(qtbot, monkeypatch)
    review.choose(GPT)
    monkeypatch.setattr(review_engine, "collect_iac_files", lambda root, mode: {"main.tf": "x"})
    review.panel._mode_combo.setCurrentIndex(3)  # Terraform Security

    await review.run()

    assert review.engine.asked == [GPT]


async def test_going_back_to_the_chats_model(qtbot, monkeypatch):
    review = _Review(qtbot, monkeypatch, chat=CLAUDE, saved=GPT)
    review.choose("")

    await review.run()

    assert review.engine.asked == [CLAUDE]
    assert review.settings.values["review.model"] == ""


# ── The choice is kept ───────────────────────────────────────────────


async def test_the_choice_is_saved(qtbot, monkeypatch):
    review = _Review(qtbot, monkeypatch)

    review.choose(GPT)
    await asyncio.sleep(0.01)

    assert review.settings.values["review.model"] == GPT


def test_a_saved_choice_is_selected_when_the_panel_opens(qtbot, monkeypatch):
    review = _Review(qtbot, monkeypatch, saved=GPT)

    assert review.combo.currentData() == GPT
    assert review.combo.currentText() == "GPT-5.5"
    assert "OpenAI (Subscription)" in review.combo.toolTip()


async def test_review_started_from_the_chat_uses_the_saved_reviewer(qtbot, monkeypatch):
    """``/review`` can run before the Review tab was ever opened."""
    review = _Review(qtbot, monkeypatch, saved=GPT)
    review.panel._reviewer, review.panel._reviewer_loaded = "", False  # as when just built

    await review.run()

    assert review.engine.asked == [GPT]


# ── A reviewer that can't be reached ─────────────────────────────────


async def test_a_reviewer_that_is_gone_does_not_become_another_model(qtbot, monkeypatch):
    """Signed out of ChatGPT: the review must not quietly run on Claude."""
    review = _Review(qtbot, monkeypatch, options=_OPTIONS[:2], saved=GPT)

    shown = await review.run()

    assert review.engine.asked == []
    assert "GPT-5.5, the model chosen to review, isn't available" in shown
    assert review.panel._run_btn.isEnabled() and review.panel._run_btn.text() == "▶ Run Review"


def test_a_reviewer_that_is_gone_still_shows_as_the_choice(qtbot, monkeypatch):
    review = _Review(qtbot, monkeypatch, options=_OPTIONS[:2], saved=GPT)

    assert review.combo.currentData() == GPT
    assert review.combo.currentText() == "GPT-5.5 (not available)"
    assert review.settings.values["review.model"] == GPT  # not thrown away


async def test_it_reviews_again_once_the_reviewer_is_back(qtbot, monkeypatch):
    review = _Review(qtbot, monkeypatch, options=_OPTIONS[:2], saved=GPT)
    await review.run()

    review.options = list(_OPTIONS)
    await review.run()

    assert review.engine.asked == [GPT]
    assert review.combo.currentText() == "GPT-5.5"


# ── A panel with no chat beside it ───────────────────────────────────


async def test_a_panel_on_its_own_still_reviews(qtbot, monkeypatch):
    """No window, no chat: the engine picks, as it always did."""
    panel = ReviewPanel()
    qtbot.addWidget(panel)
    engine = _Engine()
    panel.set_review_engine(engine)
    panel.set_project_root("/tmp/project")

    async def diff(root, mode="working"):
        return "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"

    monkeypatch.setattr(review_engine, "get_git_diff", diff)

    panel._on_run_review()
    for _ in range(100):
        await asyncio.sleep(0.01)
        if panel._run_btn.isEnabled():
            break

    assert engine.asked == [""]
    assert panel._reviewer_combo.count() == 1


def test_reviewer_includes_models_folded_in_chat(qtbot, monkeypatch):
    options = [ModelOption("openai", "OpenAI", "gpt-5.5", True)] + [
        ModelOption("openai", "OpenAI", f"snapshot-{i}", False) for i in range(5)
    ]
    review = _Review(qtbot, monkeypatch, options=options)
    assert {o.full_id for o in options} <= {value for _, value in review.entries()}


@pytest.mark.parametrize("guess", [True, False])
async def test_reviewer_disconnected_during_diff_never_falls_back(qtbot, monkeypatch, guess):
    review = _Review(qtbot, monkeypatch, saved=GPT)
    manager = SimpleNamespace(
        get_all_providers=lambda: pytest.fail("unexpected fallback"),
        get_provider_for_model=lambda _: (SimpleNamespace(name="openai_oauth"), "gpt-5.5"),
    )
    review.panel.set_review_engine(review_engine.ReviewEngine(manager))
    get_diff = review_engine.get_git_diff

    async def disconnect(*args, **kwargs):
        diff = await get_diff(*args, **kwargs)
        alternate = (SimpleNamespace(name="openai"), "gpt-5.5")
        manager.get_provider_for_model = lambda _: alternate if guess else None
        return diff

    monkeypatch.setattr(review_engine, "get_git_diff", disconnect)
    await review.run()
    result = review.panel._current_result
    assert result.status == "failed" and GPT in result.error
