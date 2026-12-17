"""Focus mode and the on-demand terminal.

- Focus mode gives the editor the whole window and, when left,
  restores exactly the panels that were open before.
- The terminal starts hidden; the activity-bar button, the menu
  action and the session all agree on its state.
"""

from __future__ import annotations

import os

import pytest

pytest.importorskip("PyQt6")
os.environ.setdefault("POLYGLOT_AI_DISABLE_UPDATE_CHECK", "1")

from PyQt6.QtWidgets import QApplication  # noqa: E402

from polyglot_ai.ui.main_window import MainWindow  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def window(qapp):
    w = MainWindow()
    w.show()
    qapp.processEvents()
    yield w
    w.close()


class TestFocusMode:
    def test_toggle_hides_panels_and_restores_them(self, window, qapp):
        window._action_toggle_terminal.setChecked(True)
        assert window._sidebar_visible
        assert window._action_toggle_chat.isChecked()

        window._action_focus_mode.toggle()
        qapp.processEvents()
        assert window._focus_mode
        assert not window._sidebar_visible
        assert not window._action_toggle_chat.isChecked()
        assert not window._action_toggle_terminal.isChecked()
        assert window._action_focus_mode.isChecked()

        window._action_focus_mode.toggle()
        qapp.processEvents()
        assert not window._focus_mode
        assert window._sidebar_visible
        assert window._action_toggle_chat.isChecked()
        assert window._action_toggle_terminal.isChecked()

    def test_restores_only_what_was_open(self, window, qapp):
        # Terminal was closed (the default) — leaving focus mode must
        # not conjure it up.
        assert not window._action_toggle_terminal.isChecked()
        window._action_focus_mode.toggle()
        window._action_focus_mode.toggle()
        qapp.processEvents()
        assert not window._action_toggle_terminal.isChecked()
        assert window._action_toggle_chat.isChecked()

    def test_corner_button_and_palette_entry_exist(self, window):
        assert window._editor_panel.cornerWidget() is window._focus_btn
        ids = {a.action_id for a in window.action_registry.get_all()}
        assert "view.focus_mode" in ids
        window._focus_btn.click()
        assert window._focus_mode
        window._focus_btn.click()
        assert not window._focus_mode


class TestOnDemandTerminal:
    def test_hidden_by_default(self, window):
        assert not window._action_toggle_terminal.isChecked()
        assert window._terminal_panel.isHidden()
        assert not window._activity_bar._buttons["terminal"].active

    def test_activity_bar_button_toggles_and_highlights(self, window, qapp):
        window._activity_bar._buttons["terminal"].clicked.emit()
        qapp.processEvents()
        assert window._action_toggle_terminal.isChecked()
        assert not window._terminal_panel.isHidden()
        assert window._activity_bar._buttons["terminal"].active
        # Switching sidebar views must not clear the terminal highlight.
        window._activity_bar.set_active("git")
        assert window._activity_bar._buttons["terminal"].active

        window._activity_bar._buttons["terminal"].clicked.emit()
        qapp.processEvents()
        assert not window._action_toggle_terminal.isChecked()
        assert not window._activity_bar._buttons["terminal"].active

    def test_shown_terminal_always_gets_a_usable_height(self, window, qapp):
        # A session saved while the terminal was hidden recorded a 0
        # height; toggling the terminal on then lit the button but
        # showed nothing.
        window.restore_session({"session.splitter_sizes": {"center": [750, 0]}})
        window._action_toggle_terminal.setChecked(True)
        qapp.processEvents()
        assert window._center_splitter.sizes()[1] >= window._MIN_TERMINAL_HEIGHT
        assert window._terminal_panel.height() >= window._MIN_TERMINAL_HEIGHT

    def test_saved_split_never_records_a_hidden_terminal_as_zero(self, window, qapp):
        window._action_toggle_terminal.setChecked(True)
        window._center_splitter.setSizes([500, 200])
        qapp.processEvents()
        window._action_toggle_terminal.setChecked(False)
        qapp.processEvents()
        center = window.save_session()["session.splitter_sizes"]["center"]
        assert center[1] >= window._MIN_TERMINAL_HEIGHT

    def test_visibility_is_not_persisted(self, window):
        # Closing the app with the terminal open must not bring it
        # back on the next launch — it's hidden by default, always.
        window._action_toggle_terminal.setChecked(True)
        assert "session.terminal_visible" not in window.save_session()

        window._action_toggle_terminal.setChecked(False)
        window.restore_session({"session.terminal_visible": True})  # stale key from old builds
        assert not window._action_toggle_terminal.isChecked()


# ── The AI can read the window's panels ──────────────────────────────


def test_every_side_panel_and_right_hand_tab_is_readable_by_the_ai(window, qapp):
    from polyglot_ai.core import panel_state

    readable = panel_state.panels()

    assert list(readable)[:11] == [
        "files",
        "search",
        "git",
        "mcp",
        "database",
        "docker",
        "kubernetes",
        "tests",
        "tasks",
        "today",
        "aws",
    ]
    assert {"plan", "changes", "review", "usage", "cicd"} <= set(readable)
    for key in readable:
        assert isinstance(panel_state.read_panel(key), str)


def test_the_panel_in_front_follows_the_sidebar(window, qapp):
    from polyglot_ai.core import panel_state

    assert panel_state.front_panel() == "files"

    window._on_activity_changed("docker")
    assert panel_state.front_panel() == "docker"

    window._on_activity_changed("docker")  # the same again hides the sidebar
    assert panel_state.front_panel() is None
