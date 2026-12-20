"""Editor tabs keep the user's work and point at the right file.

Audit findings: closing a modified Markdown tab skipped the unsaved
prompt; the path→tab map held indices that went stale when a tab was
dragged; a failed Save As left an untitled tab bound to the failed
path with no message; and Save As onto a file open in another tab
made two tabs that overwrote each other.
"""

from __future__ import annotations

import shutil

import pytest
from PyQt6.QtWidgets import QMessageBox

from polyglot_ai.ui.panels import editor_panel as ep
from polyglot_ai.ui.panels.document_tab import DocumentTab
from polyglot_ai.ui.panels.editor_panel import EditorPanel
from polyglot_ai.ui.panels.editor_tab import EditorTab

Btn = QMessageBox.StandardButton


@pytest.fixture
def panel(qtbot):
    p = EditorPanel()
    qtbot.addWidget(p)
    return p


@pytest.fixture
def dialogs(monkeypatch):
    """Record message boxes; ``dialogs.answer`` is what question() returns."""

    class Dialogs:
        answer = Btn.Cancel
        questions: list = []
        warnings: list = []
        errors: list = []
        save_paths: list = []
        save_calls = 0

    d = Dialogs()
    d.questions, d.warnings, d.errors, d.save_paths = [], [], [], []

    def question(*args, **kwargs):
        d.questions.append(args)
        return d.answer

    def get_save(*args, **kwargs):
        d.save_calls += 1
        return (str(d.save_paths.pop(0)) if d.save_paths else "", "")

    monkeypatch.setattr(ep.QMessageBox, "question", question)
    monkeypatch.setattr(ep.QMessageBox, "warning", lambda *a, **k: d.warnings.append(a))
    monkeypatch.setattr(ep.QMessageBox, "critical", lambda *a, **k: d.errors.append(a))
    monkeypatch.setattr(ep.QFileDialog, "getSaveFileName", get_save)
    return d


# ── F1: Markdown tabs get the unsaved-changes prompt ────────────────


def _modified_markdown(panel, path):
    path.write_text("original\n")
    panel.open_file(path)
    tab = panel.currentWidget()
    assert isinstance(tab, DocumentTab)
    tab.source_editor.setPlainText("edited\n")
    assert tab.is_modified
    return tab


def test_cancel_keeps_a_modified_markdown_tab(panel, dialogs, tmp_path):
    tab = _modified_markdown(panel, tmp_path / "notes.md")
    dialogs.answer = Btn.Cancel
    panel.close_tab(panel.indexOf(tab))
    assert len(dialogs.questions) == 1
    assert panel.indexOf(tab) >= 0
    assert tab.source_editor.toPlainText() == "edited\n"


def test_discard_closes_a_markdown_tab_without_writing(panel, dialogs, tmp_path):
    path = tmp_path / "notes.md"
    tab = _modified_markdown(panel, path)
    dialogs.answer = Btn.Discard
    panel.close_tab(panel.indexOf(tab))
    assert panel.indexOf(tab) < 0
    assert path.read_text() == "original\n"


def test_save_writes_a_markdown_tab_then_closes_it(panel, dialogs, tmp_path):
    path = tmp_path / "notes.md"
    tab = _modified_markdown(panel, path)
    dialogs.answer = Btn.Save
    panel.close_tab(panel.indexOf(tab))
    assert path.read_text() == "edited\n"
    assert panel.indexOf(tab) < 0


def test_a_failed_save_keeps_the_markdown_tab_open(panel, dialogs, tmp_path):
    folder = tmp_path / "docs"
    folder.mkdir()
    tab = _modified_markdown(panel, folder / "notes.md")
    shutil.rmtree(folder)  # the write now fails
    dialogs.answer = Btn.Save
    panel.close_tab(panel.indexOf(tab))
    assert dialogs.errors, "the failure must be reported"
    assert panel.indexOf(tab) >= 0
    assert tab.is_modified and tab.source_editor.toPlainText() == "edited\n"


# ── F2: moving tabs doesn't send lookups to the wrong file ──────────


def _three_files(panel, tmp_path):
    paths = []
    for name in ("a.py", "b.py", "c.py"):
        p = tmp_path / name
        p.write_text(f"# {name}\nx = 1\ny = 2\n")
        panel.open_file(p)
        paths.append(p)
    return paths


def test_open_file_finds_the_right_tab_after_a_move(panel, tmp_path):
    a, b, c = _three_files(panel, tmp_path)
    panel.tabBar().moveTab(2, 0)  # c, a, b
    panel.tabBar().moveTab(2, 1)  # c, b, a
    for path in (a, b, c):
        panel.open_file(path)
        assert panel.currentWidget().file_path == path
    panel.open_file_at(a, 2)
    assert panel.currentWidget().file_path == a
    assert panel.currentWidget().editor.getCursorPosition()[0] == 1
    assert panel.count() == 3


def test_reload_from_disk_updates_the_right_tab_after_a_move(panel, tmp_path):
    a, b, c = _three_files(panel, tmp_path)
    panel.tabBar().moveTab(0, 2)  # b, c, a
    a.write_text("changed on disk\n")
    assert panel.reload_from_disk(a) is True
    texts = {panel.widget(i).file_path: panel.widget(i).editor.text() for i in range(3)}
    assert texts[a] == "changed on disk\n"
    assert texts[b].startswith("# b.py") and texts[c].startswith("# c.py")


# ── F3: a failed Save As is reported and leaves the tab untitled ────


def _untitled(panel, text="new text\n"):
    panel.new_file()
    tab = panel.currentWidget()
    assert isinstance(tab, EditorTab)
    tab.editor.setText(text)
    tab.editor.setModified(True)
    return tab


def test_failed_save_as_is_reported_and_asks_again_next_time(panel, dialogs, tmp_path):
    tab = _untitled(panel)
    bad = tmp_path / "missing" / "new.py"
    dialogs.save_paths = [bad]
    before = dict(panel._open_tabs)

    assert panel.save_current() is False
    assert len(dialogs.errors) == 1
    assert tab.file_path is None and tab.is_modified
    assert panel._open_tabs == before
    assert panel.tabText(panel.indexOf(tab)).startswith("Untitled")

    good = tmp_path / "new.py"
    dialogs.save_paths = [good]
    assert panel.save_current() is True
    assert dialogs.save_calls == 2, "the next Save must ask for a destination again"
    assert good.read_text() == "new text\n"
    assert tab.file_path == good and not tab.is_modified
    assert panel._tab_index(str(good.resolve())) == panel.indexOf(tab)


def test_failed_save_as_drops_the_attempted_files_highlighting(panel, dialogs, tmp_path):
    tab = _untitled(panel)
    assert tab.editor.lexer() is None
    dialogs.save_paths = [tmp_path / "missing" / "new.py"]
    assert panel.save_current() is False
    assert tab.file_path is None
    assert tab.editor.lexer() is None, "an untitled tab must not stay highlighted as Python"


def test_a_plain_text_path_clears_the_previous_lexer(qtbot, tmp_path):
    source = tmp_path / "a.py"
    source.write_text("x = 1\n")
    tab = EditorTab()
    qtbot.addWidget(tab)
    tab.load(source)
    assert tab.editor.lexer() is not None
    tab.file_path = tmp_path / "a.txt"
    assert tab.editor.lexer() is None
    tab.file_path = source
    assert tab.editor.lexer() is not None


def test_save_all_reports_a_failed_save_as(panel, dialogs, tmp_path):
    tab = _untitled(panel)
    dialogs.save_paths = [tmp_path / "missing" / "new.py"]
    panel.save_all()
    assert len(dialogs.errors) == 1
    assert tab.file_path is None
    assert panel.unsaved_tab_names(), "the work is still unsaved, so quitting must not proceed"


# ── F4: Save As can't target a file open in another tab ─────────────


def test_save_as_refuses_a_file_open_in_another_tab(panel, dialogs, tmp_path):
    path = tmp_path / "a.py"
    path.write_text("on disk\n")
    panel.open_file(path)
    original = panel.currentWidget()
    original.editor.setText("unsaved edit\n")

    untitled = _untitled(panel, "other buffer\n")
    dialogs.save_paths = [path]
    assert panel.save_current() is False

    assert len(dialogs.warnings) == 1
    # Saving the other tab wouldn't free the name; only closing it would.
    message = dialogs.warnings[0][2]
    assert "Close that tab first" in message and "Save or close" not in message
    assert path.read_text() == "on disk\n"
    assert original.editor.text() == "unsaved edit\n"
    assert untitled.editor.text() == "other buffer\n"
    assert untitled.file_path is None
    assert panel._open_tabs[str(path.resolve())] is original


def test_save_as_refuses_a_hard_link_to_a_file_open_in_another_tab(panel, dialogs, tmp_path):
    path = tmp_path / "a.py"
    path.write_text("on disk\n")
    alias = tmp_path / "alias.py"
    try:
        alias.hardlink_to(path)
    except (OSError, NotImplementedError):
        pytest.skip("filesystem has no hard links")
    panel.open_file(path)
    original = panel.currentWidget()
    original.editor.setText("unsaved edit\n")

    untitled = _untitled(panel, "other buffer\n")
    dialogs.save_paths = [alias]
    assert panel.save_current() is False

    assert len(dialogs.warnings) == 1
    assert path.read_text() == "on disk\n"
    assert original.editor.text() == "unsaved edit\n"
    assert untitled.editor.text() == "other buffer\n"
    assert untitled.file_path is None


def test_save_as_to_an_unrelated_existing_file_still_works(panel, dialogs, tmp_path):
    (tmp_path / "a.py").write_text("a\n")
    panel.open_file(tmp_path / "a.py")
    other = tmp_path / "b.py"
    other.write_text("old\n")
    untitled = _untitled(panel, "new\n")
    dialogs.save_paths = [other]
    assert panel.save_current() is True
    assert not dialogs.warnings
    assert other.read_text() == "new\n"
    assert untitled.file_path == other
