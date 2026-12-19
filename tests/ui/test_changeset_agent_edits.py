"""Agent-mode edits in the Changes tab.

In Agent mode the AI writes files directly; each edit is recorded here
afterwards as an applied change with a diff and a Rollback button.
Pins how several edits to one file fold together, that a rollback
never silently discards an edit the AI didn't make, and the Clear
button.
"""

from __future__ import annotations

import pytest
from PyQt6.QtCore import Qt

from polyglot_ai.ui.panels.changeset_panel import ChangesetPanel


@pytest.fixture
def panel(qtbot, tmp_path, monkeypatch):
    p = ChangesetPanel()
    qtbot.addWidget(p)
    p.show()
    p.set_project_root(tmp_path)
    # A real confirmation dialog would block the test run forever. A
    # test that expects one replaces these; anywhere else it is a bug.
    monkeypatch.setattr(
        p, "_confirm_discard_later_edits", lambda path: pytest.fail(f"asked about {path}")
    )
    monkeypatch.setattr(
        p, "_confirm_command_rollback", lambda change: pytest.fail(f"asked about {change.path}")
    )
    return p


def _paths(panel) -> list[str]:
    return [
        panel._file_list.item(i).data(Qt.ItemDataRole.UserRole)
        for i in range(panel._file_list.count())
    ]


def test_recorded_edit_is_listed_as_applied(panel, tmp_path):
    (tmp_path / "a.py").write_bytes(b"new\n")

    panel.record_applied("a.py", "old\n", "new\n")

    change = panel._changes["a.py"]
    assert (change.status, change.in_place, change.created) == ("applied", True, False)
    assert (change.original, change.proposed) == ("old\n", "new\n")
    assert _paths(panel) == ["a.py"]
    # Nothing is waiting for a decision, so the bulk buttons stay off.
    assert panel._apply_all_btn.isEnabled() is False
    assert panel._clear_btn.isEnabled() is True


def test_selecting_it_offers_rollback_not_apply(panel, tmp_path):
    (tmp_path / "a.py").write_bytes(b"new\n")
    panel.record_applied("a.py", "old\n", "new\n")

    assert panel.show_change("a.py") is True

    assert panel._rollback_btn.isVisible() is True
    assert panel._apply_btn.isVisible() is False
    assert panel._file_status_label.text() == "Edited by the agent ✓"
    assert panel.show_change("missing.py") is False


def test_later_edits_fold_into_one_entry(panel, tmp_path):
    panel.record_applied("a.py", "v0\n", "v1\n")
    panel.record_applied("a.py", "v1\n", "v2\n")

    change = panel._changes["a.py"]
    assert (change.original, change.proposed) == ("v0\n", "v2\n")
    assert _paths(panel) == ["a.py"]


def test_rollback_restores_the_content_from_before_the_first_edit(panel, tmp_path):
    target = tmp_path / "a.py"
    target.write_bytes(b"v2\n")
    panel.record_applied("a.py", "v0\n", "v1\n")
    panel.record_applied("a.py", "v1\n", "v2\n")
    panel.show_change("a.py")

    panel._rollback_selected()

    assert target.read_text() == "v0\n"
    assert panel._changes["a.py"].status == "rolled_back"


def test_rollback_removes_a_file_the_agent_created(panel, tmp_path):
    target = tmp_path / "pkg" / "new.py"
    target.parent.mkdir()
    target.write_bytes(b"print()\n")
    panel.record_applied("pkg/new.py", None, "print()\n")
    panel.show_change("pkg/new.py")
    assert panel._file_status_label.text() == "Created by the agent ✓"

    panel._rollback_selected()

    assert not target.exists()
    assert panel._changes["pkg/new.py"].status == "rolled_back"


def test_a_hand_edit_in_between_starts_a_new_entry(panel, tmp_path):
    """The user edited the file after the agent's first edit.

    A second agent edit must not fold into the first entry: rolling
    that back would return to v0 and throw the user's edit away.
    """
    panel.record_applied("a.py", "v0\n", "v1\n")
    # ... the user changes the file to "mine\n" in the editor ...
    panel.record_applied("a.py", "mine\n", "mine+agent\n")

    change = panel._changes["a.py"]
    assert (change.original, change.proposed) == ("mine\n", "mine+agent\n")


def test_rollback_asks_before_discarding_a_later_hand_edit(panel, tmp_path, monkeypatch):
    target = tmp_path / "a.py"
    panel.record_applied("a.py", "v0\n", "v1\n")
    target.write_bytes(b"v1 plus my own edit\n")
    panel.show_change("a.py")
    asked: list[str] = []

    monkeypatch.setattr(
        panel, "_confirm_discard_later_edits", lambda path: asked.append(path) or False
    )
    panel._rollback_selected()

    assert asked == ["a.py"]
    assert target.read_text() == "v1 plus my own edit\n"
    assert panel._changes["a.py"].status == "applied"

    monkeypatch.setattr(panel, "_confirm_discard_later_edits", lambda path: True)
    panel._rollback_selected()

    assert target.read_text() == "v0\n"
    assert panel._changes["a.py"].status == "rolled_back"


def test_an_edit_replaces_a_stale_pending_proposal_for_the_same_file(panel, tmp_path):
    """The proposal was written against a file that has since changed."""
    panel.add_change("a.py", "v0\n", "proposal\n")

    panel.record_applied("a.py", "v0\n", "agent\n")

    change = panel._changes["a.py"]
    assert (change.status, change.in_place, change.proposed) == ("applied", True, "agent\n")
    assert change.original == "v0\n"


def test_an_edit_on_top_of_an_applied_proposal_keeps_its_rollback_point(panel, tmp_path):
    """Apply a proposal, then the agent edits the same file.

    Rollback must still return to the content from before the proposal,
    not just to the proposal.
    """
    target = tmp_path / "a.py"
    target.write_bytes(b"v0\n")
    panel.add_change("a.py", "v0\n", "v1\n")
    panel.show_change("a.py")
    panel._apply_selected()

    target.write_bytes(b"v2\n")
    panel.record_applied("a.py", "v1\n", "v2\n")

    change = panel._changes["a.py"]
    assert (change.original, change.proposed, change.created) == ("v0\n", "v2\n", False)
    panel.show_change("a.py")
    panel._rollback_selected()
    assert target.read_text() == "v0\n"


def test_rollback_restores_line_endings_and_encoding_exactly(panel, tmp_path):
    original = b"caf\xe9\r\nline two\r\n"  # Latin-1 bytes, CRLF endings
    written = b"caf\xef\xbf\xbd\nline 2\n"
    target = tmp_path / "legacy.txt"
    target.write_bytes(written)
    panel.record_applied("legacy.txt", original, written)
    panel.show_change("legacy.txt")

    panel._rollback_selected()

    assert target.read_bytes() == original


def test_a_line_ending_only_change_by_the_user_counts_as_a_later_edit(panel, tmp_path, monkeypatch):
    target = tmp_path / "a.txt"
    panel.record_applied("a.txt", b"one\n", b"two\n")
    target.write_bytes(b"two\r\n")
    panel.show_change("a.txt")
    asked: list[str] = []
    monkeypatch.setattr(
        panel, "_confirm_discard_later_edits", lambda path: asked.append(path) or False
    )

    panel._rollback_selected()

    assert asked == ["a.txt"]
    assert target.read_bytes() == b"two\r\n"


def test_proposed_changes_still_roll_back_from_their_backup(panel, tmp_path):
    """The existing review flow is untouched by the in-place path."""
    target = tmp_path / "a.py"
    target.write_bytes(b"v0\n")
    panel.add_change("a.py", "v0\n", "v1\n")
    panel.show_change("a.py")

    panel._apply_selected()
    assert target.read_text() == "v1\n"
    panel._rollback_selected()

    assert target.read_text() == "v0\n"


def test_clear_removes_finished_entries_and_keeps_pending_ones(panel, tmp_path):
    target = tmp_path / "done.py"
    target.write_bytes(b"new\n")
    panel.record_applied("done.py", "old\n", "new\n")
    panel.add_change("waiting.py", "", "x\n")

    removed = panel.clear_reviewed()

    assert removed == 1
    assert _paths(panel) == ["waiting.py"]
    assert panel._clear_btn.isEnabled() is False
    # Clearing the list is not a rollback.
    assert target.read_text() == "new\n"


def test_diff_shows_each_changed_line_on_its_own_line(panel, tmp_path):
    """Added and removed lines used to run together on one line."""
    panel.record_applied("a.py", "one\ntwo\n", "one\n2\n3\n")
    panel.show_change("a.py")

    lines = panel._diff_view.toPlainText().splitlines()

    assert "-two" in lines
    assert "+2" in lines
    assert "+3" in lines


# ── Projects ────────────────────────────────────────────────────────


@pytest.fixture
def two_projects(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for root in (a, b):
        root.mkdir()
        (root / "README.md").write_bytes(f"{root.name} edited\n".encode())
    return a, b


def test_a_rollback_never_writes_into_another_project(panel, two_projects):
    """Record an edit in project A, open project B, look for a way to undo it.

    The entry used to stay listed and its rollback used the open
    project's folder, overwriting B's file of the same name.
    """
    a, b = two_projects
    panel.set_project_root(a)
    panel.record_applied("README.md", "a original\n", "a edited\n")

    panel.set_project_root(b)

    assert _paths(panel) == []
    assert panel._rollback_btn.isVisible() is False
    panel._rollback_selected()  # nothing selected: must be a no-op
    assert (b / "README.md").read_text() == "b edited\n"
    assert (a / "README.md").read_text() == "a edited\n"


def test_each_project_gets_its_own_list_back(panel, two_projects):
    a, b = two_projects
    panel.set_project_root(a)
    panel.record_applied("README.md", "a original\n", "a edited\n")
    panel.set_project_root(b)
    panel.record_applied("README.md", "b original\n", "b edited\n")

    panel.set_project_root(a)

    assert _paths(panel) == ["README.md"]
    assert panel._changes["README.md"].original == "a original\n"
    panel.show_change("README.md")
    panel._rollback_selected()
    assert (a / "README.md").read_text() == "a original\n"
    assert (b / "README.md").read_text() == "b edited\n"


def test_an_edit_reported_for_a_project_that_is_no_longer_open_is_filed_there(panel, two_projects):
    """A run can still be finishing in project A after B was opened."""
    a, b = two_projects
    panel.set_project_root(b)

    panel.record_applied("README.md", "a original\n", "a edited\n", root=a)

    assert _paths(panel) == []
    panel.set_project_root(a)
    assert _paths(panel) == ["README.md"]
    assert panel._changes["README.md"].root == a


def test_a_pending_proposal_is_applied_to_its_own_project(panel, two_projects):
    a, b = two_projects
    panel.set_project_root(a)
    panel.add_change("README.md", "a edited\n", "a proposed\n")
    panel.set_project_root(b)
    panel.set_project_root(a)
    panel.show_change("README.md")

    panel._apply_selected()

    assert (a / "README.md").read_text() == "a proposed\n"
    assert (b / "README.md").read_text() == "b edited\n"


def test_reopening_the_same_project_keeps_its_list(panel, two_projects):
    a, _b = two_projects
    panel.set_project_root(a)
    panel.record_applied("README.md", "a original\n", "a edited\n")

    panel.set_project_root(str(a) + "/")  # same folder, spelled differently

    assert _paths(panel) == ["README.md"]


# ── Changes found by comparing before and after a command ───────────


def test_rolling_back_a_command_change_always_asks(panel, tmp_path, monkeypatch):
    """Who wrote the file can't be proven, so the rollback isn't silent."""
    target = tmp_path / "a.py"
    target.write_bytes(b"x = 1\n")
    panel.record_applied("a.py", "x=1\n", "x = 1\n", command="ruff format .")
    panel.show_change("a.py")
    assert panel._file_status_label.text() == "Changed while a command ran ✓"
    asked: list[str] = []

    monkeypatch.setattr(
        panel, "_confirm_command_rollback", lambda change: asked.append(change.path) or False
    )
    panel._rollback_selected()

    assert asked == ["a.py"]
    assert target.read_text() == "x = 1\n"
    assert panel._changes["a.py"].status == "applied"

    monkeypatch.setattr(panel, "_confirm_command_rollback", lambda change: True)
    panel._rollback_selected()

    assert target.read_text() == "x=1\n"


def test_a_file_tool_edit_rolls_back_without_that_question(panel, tmp_path, monkeypatch):
    target = tmp_path / "a.py"
    target.write_bytes(b"new\n")
    panel.record_applied("a.py", "old\n", "new\n")
    panel.show_change("a.py")
    monkeypatch.setattr(
        panel, "_confirm_command_rollback", lambda change: pytest.fail("must not ask")
    )

    panel._rollback_selected()

    assert target.read_text() == "old\n"


def test_a_formatter_pass_over_an_agent_edit_marks_the_whole_entry(panel, tmp_path):
    panel.record_applied("a.py", "v0\n", "v1\n")
    panel.record_applied("a.py", "v1\n", "v1 formatted\n", command="black .")

    change = panel._changes["a.py"]
    assert (change.original, change.proposed) == ("v0\n", "v1 formatted\n")
    assert change.during_command == "black ."


# ── A list with files in it always shows one ────────────────────────


def test_the_first_recorded_edit_is_shown_without_a_click(panel, tmp_path):
    """The pane said "No pending changes" beside a full list of the agent's edits."""
    assert "No pending changes" in panel._diff_view.toPlainText()
    (tmp_path / "a.py").write_bytes(b"new\n")
    (tmp_path / "b.py").write_bytes(b"other\n")

    panel.record_applied("a.py", "old\n", "new\n")
    panel.record_applied("b.py", "", "other\n")

    assert panel._file_list.currentRow() == 0
    assert panel._file_path_label.text() == "a.py"
    shown = panel._diff_view.toPlainText()
    assert "No pending changes" not in shown and "new" in shown
    assert panel._rollback_btn.isVisibleTo(panel)


def test_later_edits_dont_move_what_you_are_looking_at(panel, tmp_path):
    for name in ("a.py", "b.py", "c.py"):
        (tmp_path / name).write_bytes(b"x\n")
    panel.record_applied("a.py", "", "x\n")
    panel.record_applied("b.py", "", "x\n")
    assert panel.show_change("b.py")

    panel.record_applied("c.py", "", "x\n")

    assert panel._file_path_label.text() == "b.py"
    assert panel._file_list.currentRow() == 1


def test_an_emptied_list_says_there_is_nothing_pending(panel, tmp_path):
    (tmp_path / "a.py").write_bytes(b"new\n")
    panel.record_applied("a.py", "old\n", "new\n")

    panel.clear_reviewed()

    assert panel._file_list.count() == 0
    assert "No pending changes" in panel._diff_view.toPlainText()
