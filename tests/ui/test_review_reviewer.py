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


@pytest.mark.parametrize(
    "prior,argument,mode",
    [(8, "", "working"), (3, "", "working"), (1, "", "working"), (8, "main", "branch")],
)
async def test_project_welcome_review_uses_requested_git_mode(
    qtbot, monkeypatch, tmp_path, prior, argument, mode
):
    from polyglot_ai.ui.panels.chat_panel import ChatPanel
    from PyQt6.QtWidgets import QTabWidget

    review = _Review(qtbot, monkeypatch)
    tabs = QTabWidget()
    qtbot.addWidget(tabs)
    chat = ChatPanel()
    tabs.addTab(chat, "Chat")
    tabs.addTab(review.panel, "Review")
    tabs._right_tabs = tabs
    tabs._review_panel = review.panel
    tabs.file_explorer = SimpleNamespace(project_root=tmp_path)
    chat._refresh_welcome()
    tabs.show()
    modes = []

    async def diff(root, mode):
        modes.append(mode)
        return ""

    monkeypatch.setattr(review_engine, "get_git_diff", diff)
    review.panel._mode_combo.setCurrentIndex(prior)
    chat._welcome.commands["review"].click()
    assert chat._input.toPlainText() == "/review " and not modes
    chat._input.insertPlainText(argument)
    chat._on_send()
    assert tabs.currentWidget() is review.panel
    assert review.panel._mode_combo.currentIndex() == (2 if argument else 0)
    review.panel._mode_combo.setCurrentIndex(1)
    for _ in range(100):
        if modes:
            break
        await asyncio.sleep(0.01)
    assert modes == [mode]


@pytest.mark.parametrize("stage", ["queued", "diff", "review", "iac"])
async def test_project_welcome_late_review_cannot_replace_current_project(
    qtbot, monkeypatch, stage
):
    from polyglot_ai.core import panel_state

    review = _Review(qtbot, monkeypatch)
    panel = review.panel
    panel._task_manager = SimpleNamespace(active=object())
    recorded = []
    monkeypatch.setattr(panel, "_record_review_on_task", recorded.append)
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    requested = []

    async def delayed(*args, **kwargs):
        requested.append(args[0])
        started.set()
        await release.wait()
        finished.set()
        if stage == "diff":
            return "old diff"
        return ReviewResult(summary="old project", files_reviewed=1)

    if stage == "diff":
        monkeypatch.setattr(review_engine, "get_git_diff", delayed)
    elif stage == "iac":
        panel._mode_combo.setCurrentIndex(3)
        monkeypatch.setattr(review_engine, "collect_iac_files", lambda *_: {"old.tf": "old"})
        monkeypatch.setattr(review.engine, "review_content", delayed)
    else:
        monkeypatch.setattr(review.engine, "review_diff", delayed)

    panel._on_run_review()
    if stage != "queued":
        await asyncio.wait_for(started.wait(), 2)
    panel.set_project_root("/tmp/other")
    assert panel._run_btn.isEnabled() and not panel._copy_btn.isEnabled()
    assert panel._current_result is None and panel_state.get_last_review() is None
    panel.set_project_root("/tmp/project")
    panel._mode_combo.setCurrentIndex(0)

    async def fresh(*args, **kwargs):
        return "new diff"

    monkeypatch.setattr(review_engine, "get_git_diff", fresh)
    panel.set_review_engine(_Engine())
    await review.run()
    result = panel._current_result
    snapshot = panel_state.get_last_review()
    assert result.summary == "Looks fine." and snapshot
    release.set()
    if stage != "queued":
        await asyncio.wait_for(finished.wait(), 2)
    else:
        assert not requested
    assert recorded == [result]
    assert panel._current_result is result and panel_state.get_last_review() == snapshot
    panel.set_project_root("/tmp/other")
    assert panel._current_result is None and panel_state.get_last_review() is None
    assert not panel._copy_btn.isEnabled()


@pytest.mark.parametrize(
    "case,expected",
    [
        ("staged", "Select Staged Changes"),
        ("unstaged", "Select Working Changes"),
        ("untracked", "Untracked files"),
        ("nonrepo", "Git could not read"),
        ("clean", "working tree is clean"),
        ("branch", "selected Git comparison"),
    ],
)
async def test_project_welcome_real_git_scope_and_snapshot(
    qtbot, monkeypatch, tmp_path, case, expected
):
    import json
    import subprocess
    from polyglot_ai.core.ai.tools.panel_tools import get_review_findings
    from tests.core.test_guided_verification import commit

    real_diff = review_engine.get_git_diff
    review = _Review(qtbot, monkeypatch)
    panel = review.panel
    panel.set_project_root(str(tmp_path))
    await review.run()
    assert json.loads(await get_review_findings({}))["available"]
    monkeypatch.setattr(review_engine, "get_git_diff", real_diff)
    if case != "nonrepo":
        commit(tmp_path, {"file.txt": "initial\n"})
    if case in ("staged", "unstaged"):
        (tmp_path / "file.txt").write_text("edit\n")
        if case == "staged":
            subprocess.run(["git", "add", "file.txt"], cwd=tmp_path, check=True)
        else:
            panel._mode_combo.setCurrentIndex(1)
    if case == "untracked":
        (tmp_path / "untracked.txt").touch()
    if case == "branch":
        subprocess.run(["git", "branch", "-M", "main"], cwd=tmp_path, check=True)
        panel._mode_combo.setCurrentIndex(2)
        (tmp_path / "file.txt").write_text("local edit\n")
    await review.run()
    message = panel._content_layout.itemAt(0).widget().text()
    assert expected in message
    assert ("working tree is clean" in message) == (case == "clean")
    assert panel._current_result is None and not panel._copy_btn.isEnabled()
    assert not json.loads(await get_review_findings({}))["available"]
    assert review.engine.asked == [CLAUDE]


@pytest.mark.parametrize("mode", ["working", "staged", "branch", "head", "revision"])
async def test_project_welcome_nested_git_scope(tmp_path, monkeypatch, mode):
    import subprocess
    from tests.core.test_guided_verification import commit

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)

    sha = commit(tmp_path, {"app/main.py": "start\n", "other/file.py": "start\n"})
    git("branch", "-M", "main")
    git("checkout", "-qb", "test-feature")
    project = tmp_path / "app"

    async def change(path):
        (tmp_path / path).write_text("changed\n")
        if mode in ("staged", "branch"):
            git("add", path)
        if mode == "branch":
            git("-c", "user.name=Test", "-c", "user.email=t@example.org", "commit", "-qm", "change")
        return await review_engine.get_git_diff(project, mode, revision=sha)

    assert not await change("other/file.py")
    (tmp_path / "other/new-file").touch()
    if mode in ("working", "staged", "head"):
        message = await review_engine.empty_diff_message(project, mode)
        assert "selected project folder" in message and "Untracked" not in message
    diff = await change("app/main.py")
    assert diff.startswith("diff --git a/main.py b/main.py") and "other/" not in diff
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "missing"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "other"))
    assert await review_engine.get_git_diff(project, mode, revision=sha) == diff


@pytest.mark.parametrize("file", ["café.py", "file with spaces.py", "source.py"])
async def test_project_welcome_normalizes_git_for_reviewer(qtbot, tmp_path, monkeypatch, file):
    import subprocess
    from tests.core.test_guided_verification import commit

    commit(tmp_path, {file: "before = 1\n"})
    for key in ("diff.noprefix", "core.quotePath", "color.diff"):
        subprocess.run(["git", "config", key, "true"], cwd=tmp_path, check=True)
    (tmp_path / file).write_text("after = 2\n")
    real_diff = review_engine.get_git_diff
    review = _Review(qtbot, monkeypatch)
    monkeypatch.setattr(review_engine, "get_git_diff", real_diff)
    review.panel.set_project_root(str(tmp_path))
    engine = review_engine.ReviewEngine(None)
    prompts = []

    async def stream(**kwargs):
        prompts.append(kwargs["messages"][-1]["content"])
        yield SimpleNamespace(delta_content='{"summary":"Inspected","findings":[]}')

    async def resolve(model_id):
        return SimpleNamespace(name="test", stream_chat=stream), "test"

    monkeypatch.setattr(engine, "_resolve_provider", resolve)
    review.panel.set_review_engine(engine)
    await review.run()
    assert review.panel._current_result.files_reviewed == 1
    assert len(prompts) == 1 and file in prompts[0] and "+after = 2" in prompts[0]


@pytest.mark.parametrize("prefix", ["", "diff --git a/ok b/ok\n@@ -1 +1 @@\n-old\n+new\n"])
@pytest.mark.parametrize("bad", ["diff --cc conflict.py", "* Unmerged path conflict.py"])
async def test_project_welcome_unreadable_diff_never_records_clean(qtbot, monkeypatch, prefix, bad):
    review = _Review(qtbot, monkeypatch)
    notes = []

    async def diff(*args):
        return prefix + bad + "\n@@@ -1,1 -1,1 +1,1 @@@\n++conflict\n"

    monkeypatch.setattr(review_engine, "get_git_diff", diff)
    review.panel.set_review_engine(review_engine.ReviewEngine(None))
    review.panel._task_manager = SimpleNamespace(
        active=object(), add_note=lambda kind, *a, **kw: notes.append(kind)
    )
    await review.run()
    assert notes == ["review_failed"]
    assert review.panel._current_result.status == "failed"
    assert not review.panel._copy_btn.isEnabled()
