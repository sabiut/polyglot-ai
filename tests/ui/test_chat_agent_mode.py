"""Agent mode in the chat panel: the toggle, its wiring and the run summary.

The approval rule itself is pinned in ``tests/core/test_agent_policy.py``.
Here: the button, the registry and the saved setting stay in step, a
registry created later (project opened) inherits the mode, an edit the
registry reports is listed for review, and a run that edited files ends
with a summary.
"""

from __future__ import annotations

import asyncio
import json
import sys

import pytest
from PyQt6.QtWidgets import QLabel, QPushButton, QWidget

from polyglot_ai.core.ai.models import ToolCall
from polyglot_ai.core.ai.tools import ToolRegistry
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.file_ops import FileOperations
from polyglot_ai.core.sandbox import Sandbox
from polyglot_ai.ui.panels.changeset_panel import ChangesetPanel
from polyglot_ai.ui.panels.chat_commands import handle_slash_command
from polyglot_ai.ui.panels.chat_panel import ChatPanel


class _Settings:
    """Stands in for the main window's SettingsManager."""

    def __init__(self, **values):
        self.values = values

    def get(self, key):
        return self.values.get(key)

    async def set(self, key, value):
        self.values[key] = value


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    return root


def _registry(project) -> ToolRegistry:
    file_ops = FileOperations(EventBus())
    file_ops.set_project_root(project)
    return ToolRegistry(Sandbox(project), file_ops)


@pytest.fixture
def panel(qtbot):
    p = ChatPanel()
    qtbot.addWidget(p)
    p.show()
    return p


def _summaries(panel) -> list[str]:
    return [label.text() for label in panel.findChildren(QLabel, "agentSummaryLabel")]


# ── The toggle ──────────────────────────────────────────────────────


def test_agent_mode_starts_off(panel):
    assert panel.agent_mode() is False
    assert panel._agent_btn.isChecked() is False


def test_clicking_the_button_switches_the_registry(panel, project):
    registry = _registry(project)
    panel.set_tools([], registry)

    panel._agent_btn.click()

    assert panel.agent_mode() is True
    assert registry.is_agent_mode() is True
    assert registry.needs_approval("file_write", {"path": "a.py"}) is False

    panel._agent_btn.click()

    assert registry.is_agent_mode() is False
    assert registry.needs_approval("file_write", {"path": "a.py"}) is True


def test_toggle_without_a_registry_is_harmless(panel):
    panel.set_agent_mode(True)

    assert panel.agent_mode() is True
    assert panel._agent_btn.isChecked() is True


def test_a_registry_created_later_inherits_the_mode(panel, project):
    """Opening a project builds a new registry; the mode must follow."""
    panel.set_agent_mode(True)

    registry = _registry(project)
    panel.set_tools([], registry)

    assert registry.is_agent_mode() is True


async def test_the_choice_is_saved(panel):
    settings = _Settings()
    panel._settings = settings  # a top-level panel is its own window()

    panel._agent_btn.click()
    await asyncio.sleep(0.01)  # the save is a background task

    assert settings.values.get("ai.agent_mode") is True


def test_the_saved_choice_is_applied_on_wiring(panel, project):
    panel._settings = _Settings(**{"ai.agent_mode": True})
    registry = _registry(project)

    panel.set_tools([], registry)

    assert panel.agent_mode() is True
    assert panel._agent_btn.isChecked() is True
    assert registry.is_agent_mode() is True


def test_a_later_rewire_does_not_undo_this_sessions_choice(panel, project):
    panel._settings = _Settings(**{"ai.agent_mode": True})
    panel.set_tools([], _registry(project))
    panel.set_agent_mode(False, save=False)

    reopened = _registry(project)
    panel.set_tools([], reopened)

    assert panel.agent_mode() is False
    assert reopened.is_agent_mode() is False


# ── /agent ──────────────────────────────────────────────────────────


def test_slash_agent_switches_and_reports(panel, project):
    registry = _registry(project)
    panel.set_tools([], registry)

    assert handle_slash_command(panel, "/agent on") is True
    assert registry.is_agent_mode() is True
    assert panel._agent_btn.isChecked() is True

    assert handle_slash_command(panel, "/agent off") is True
    assert registry.is_agent_mode() is False


def test_slash_agent_alone_only_reports(panel):
    assert handle_slash_command(panel, "/agent") is True
    assert panel.agent_mode() is False

    assert handle_slash_command(panel, "/agent maybe") is True
    assert panel.agent_mode() is False


# ── Edits and the run summary ───────────────────────────────────────


@pytest.mark.skipif(sys.platform == "win32", reason="asserts exact text on disk")
async def test_an_agent_edit_runs_without_a_card_and_is_listed_for_review(
    panel, project, qtbot, monkeypatch
):
    from polyglot_ai.core.ai.models import Conversation

    # Stand in for the main window: the panel reaches the Changes tab
    # through its window(), and a top-level panel is its own window.
    changes = ChangesetPanel()
    qtbot.addWidget(changes)
    changes.set_project_root(project)
    panel._changeset_panel = changes

    (project / "a.py").write_text("x = 1\n")
    panel.set_tools([], _registry(project))
    panel.set_agent_mode(True)
    panel._current_conversation = Conversation()

    async def no_card(*_args):
        raise AssertionError("Agent mode must not ask for a project file edit")

    monkeypatch.setattr(panel, "_request_tool_approval", no_card)
    call = ToolCall(
        id="t1",
        function_name="file_patch",
        arguments=json.dumps({"path": "a.py", "old_text": "1", "new_text": "2"}),
    )

    await panel._execute_tool_calls([call], None, "m", "M", "")

    assert (project / "a.py").read_text() == "x = 2\n"
    change = changes._changes["a.py"]
    assert (change.status, change.original, change.proposed) == ("applied", "x = 1\n", "x = 2\n")
    assert panel._agent_run_paths == ["a.py"]


async def test_a_delete_still_asks_in_agent_mode(panel, project, monkeypatch):
    from polyglot_ai.core.ai.models import Conversation

    (project / "a.py").write_text("x = 1\n")
    panel.set_tools([], _registry(project))
    panel.set_agent_mode(True)
    panel._current_conversation = Conversation()
    asked: list[str] = []

    async def reject(tool_name, _arguments):
        asked.append(tool_name)
        return False

    monkeypatch.setattr(panel, "_request_tool_approval", reject)
    call = ToolCall(id="t1", function_name="file_delete", arguments=json.dumps({"path": "a.py"}))

    await panel._execute_tool_calls([call], None, "m", "M", "")

    assert asked == ["file_delete"]
    assert (project / "a.py").exists()


def test_a_run_that_edited_files_ends_with_a_summary(panel):
    panel._on_agent_edit("src/a.py", "old", "new")
    panel._on_agent_edit("src/b.py", None, "new")
    panel._on_agent_edit("src/a.py", "new", "newer")

    panel._finish_agent_run()

    assert _summaries(panel) == [
        "Agent mode edited 2 files: <code>src/a.py</code>, <code>src/b.py</code>"
    ]
    assert panel._agent_run_paths == []
    assert panel.findChild(QPushButton, "agentReviewBtn") is not None


def test_a_run_without_edits_adds_nothing(panel):
    panel._finish_agent_run()

    assert panel.findChildren(QWidget, "agentSummaryNotice") == []


def test_a_long_summary_is_shortened(panel):
    for i in range(9):
        panel._on_agent_edit(f"f{i}.py", "a", "b")

    panel._finish_agent_run()

    (text,) = _summaries(panel)
    assert text.startswith("Agent mode edited 9 files: <code>f0.py</code>")
    assert text.endswith("and 3 more")


def test_review_button_opens_the_changes_tab_on_the_first_file(panel):
    opened: list[str] = []
    panel.show_changes = opened.append  # the main window's method
    panel._on_agent_edit("src/a.py", "old", "new")
    panel._on_agent_edit("src/b.py", "old", "new")
    panel._finish_agent_run()

    panel.findChild(QPushButton, "agentReviewBtn").click()

    assert opened == ["src/a.py"]


def test_files_too_large_to_track_are_named_in_the_summary(panel):
    panel._on_agent_edit("src/a.py", b"old", b"new")
    panel._on_agent_edit("data/big.sql", None, None)

    panel._finish_agent_run()

    assert _summaries(panel) == [
        "Agent mode edited 1 file: <code>src/a.py</code><br>"
        "A command also changed 1 file too large to list in Changes: <code>data/big.sql</code>"
    ]
    assert panel._agent_run_untracked == []


def test_an_edit_is_recorded_in_the_project_it_was_made_in(panel, qtbot, tmp_path):
    changes = ChangesetPanel()
    qtbot.addWidget(changes)
    other = tmp_path / "other"
    other.mkdir()
    changes.set_project_root(other)
    panel._changeset_panel = changes
    project = tmp_path / "project"
    project.mkdir()

    panel._on_agent_edit("a.py", b"old", b"new", project)

    # Filed under the project it came from, not the one that is open.
    assert changes._changes == {}
    changes.set_project_root(project)
    assert changes._changes["a.py"].root == project
