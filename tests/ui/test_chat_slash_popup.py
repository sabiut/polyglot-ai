"""The list of commands shown when ``/`` is typed in the chat input.

What is pinned: the list opens only for a command that is being typed,
narrows as letters are added, is moved through and chosen with the
keyboard or a click without taking the keyboard from the input, never
gets in the way of sending a message, and stays inside the window.
"""

from __future__ import annotations

import inspect
import re

import pytest
from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtGui import QFocusEvent
from PyQt6.QtWidgets import QApplication, QVBoxLayout, QWidget

from polyglot_ai.ui.panels import chat_commands
from polyglot_ai.ui.panels.chat_commands import HELP_TEXT, SLASH_COMMANDS
from polyglot_ai.ui.panels.chat_input import ChatInput

NAMES = [command.name for command in SLASH_COMMANDS]


@pytest.fixture
def typing(qtbot):
    """An input at the bottom of a window, with the app's commands."""
    host = QWidget()
    layout = QVBoxLayout(host)
    layout.addStretch()
    box = ChatInput()
    box.setMaximumHeight(100)
    box.set_commands(SLASH_COMMANDS)
    layout.addWidget(box)
    host.resize(520, 700)
    qtbot.addWidget(host)
    host.show()
    qtbot.waitExposed(host)
    box.sent = []
    box.submit_requested.connect(lambda: box.sent.append(box.toPlainText()))
    return host, box


def _listed(box) -> list[str]:
    return [command.name for command in box._command_popup.commands()]


def _selected(box) -> str:
    return box._command_popup.current().name


# ── The catalogue ───────────────────────────────────────────────────


def test_every_command_listed_is_one_the_chat_runs_and_the_other_way_round():
    handled = re.findall(r'cmd == "/(\w+)"', inspect.getsource(chat_commands.handle_slash_command))
    assert sorted(handled) == sorted(NAMES)
    assert len(set(NAMES)) == len(NAMES)
    assert all(name == name.lower() and name.isalpha() for name in NAMES)


def test_help_says_what_the_list_says():
    for command in SLASH_COMMANDS:
        assert f"`{command.usage}` — {command.summary}" in HELP_TEXT
    assert HELP_TEXT.count("\n") == len(SLASH_COMMANDS)


def test_a_command_with_nothing_after_it_has_no_trailing_space_in_its_usage():
    by_name = {command.name: command for command in SLASH_COMMANDS}
    assert by_name["help"].usage == "/help"
    assert by_name["review"].usage == "/review [branch]"


@pytest.mark.parametrize("typed", ["/", "/c", "/cl"], ids=["slash", "c", "cl"])
def test_what_enter_picks_first_never_clears_the_conversation_by_surprise(typed):
    """``/clear`` is first only once it is the only thing that can be meant."""
    first = next(c.name for c in SLASH_COMMANDS if c.name.startswith(typed[1:]))
    assert (first == "clear") is (typed == "/cl")


# ── Opening and narrowing ───────────────────────────────────────────


def test_typing_a_slash_lists_every_command_above_the_input(typing, qtbot):
    host, box = typing
    assert not box.commands_showing()

    qtbot.keyClicks(box, "/")

    assert box.commands_showing()
    assert _listed(box) == NAMES and _selected(box) == NAMES[0]
    popup = box._command_popup
    assert popup.parent() is host  # a part of the window, not a window of its own
    assert host.rect().contains(popup.geometry())
    assert popup.geometry().bottom() < box.geometry().top()
    assert popup.width() == box.width()
    assert not popup.grab().isNull()  # every row draws


def test_the_list_narrows_as_the_command_is_typed_and_widens_again(typing, qtbot):
    _host, box = typing
    qtbot.keyClicks(box, "/e")
    assert _listed(box) == ["explain"]  # the names that start with it, not all that hold an "e"
    qtbot.keyClick(box, Qt.Key.Key_Backspace)
    qtbot.keyClicks(box, "c")
    assert _listed(box) == ["commit", "clear"]
    qtbot.keyClicks(box, "O")  # capitals match too
    assert _listed(box) == ["commit"]
    qtbot.keyClick(box, Qt.Key.Key_Backspace)
    assert _listed(box) == ["commit", "clear"]
    qtbot.keyClicks(box, "z")
    assert not box.commands_showing()  # nothing starts with /cz
    qtbot.keyClick(box, Qt.Key.Key_Backspace)
    assert box.commands_showing()
    qtbot.keyClick(box, Qt.Key.Key_Backspace)
    qtbot.keyClick(box, Qt.Key.Key_Backspace)
    assert box.toPlainText() == "" and not box.commands_showing()


def test_the_selection_stays_on_a_command_that_is_still_listed(typing, qtbot):
    _host, box = typing
    qtbot.keyClicks(box, "/")
    for _ in range(NAMES.index("clear")):
        qtbot.keyClick(box, Qt.Key.Key_Down)
    assert _selected(box) == "clear"
    qtbot.keyClicks(box, "c")
    assert _listed(box) == ["commit", "clear"] and _selected(box) == "clear"


@pytest.mark.parametrize(
    "text",
    ["hello", "a/b", "src/", "see /help", "/home/me/notes.txt", "//", " /help", "help"],
    ids=[
        "words",
        "path-part",
        "folder",
        "mid-sentence",
        "a-path",
        "two-slashes",
        "indented",
        "bare",
    ],
)
def test_text_that_is_not_a_command_being_typed_opens_nothing(typing, qtbot, text):
    _host, box = typing
    qtbot.keyClicks(box, text)
    assert not box.commands_showing()
    assert box.toPlainText() == text


def test_the_list_closes_once_the_command_is_followed_by_a_space(typing, qtbot):
    _host, box = typing
    qtbot.keyClicks(box, "/fix")
    assert box.commands_showing()
    qtbot.keyClicks(box, " the login test")
    assert not box.commands_showing()
    assert box.toPlainText() == "/fix the login test"


def test_text_the_app_puts_in_the_input_opens_nothing(typing):
    _host, box = typing
    box.setPlainText("/re")
    assert not box.commands_showing()


def test_an_input_without_commands_is_an_ordinary_input(qtbot):
    box = ChatInput()
    qtbot.addWidget(box)
    box.show()
    qtbot.keyClicks(box, "/re")
    assert not box.commands_showing() and box.toPlainText() == "/re"


# ── Moving and choosing ─────────────────────────────────────────────


def test_up_and_down_move_through_the_list_and_go_round(typing, qtbot):
    _host, box = typing
    qtbot.keyClicks(box, "/")
    qtbot.keyClick(box, Qt.Key.Key_Down)
    assert _selected(box) == NAMES[1]
    qtbot.keyClick(box, Qt.Key.Key_Up)
    qtbot.keyClick(box, Qt.Key.Key_Up)
    assert _selected(box) == NAMES[-1]
    qtbot.keyClick(box, Qt.Key.Key_Down)
    assert _selected(box) == NAMES[0]
    assert box.toPlainText() == "/" and box.sent == []


def test_enter_fills_in_a_command_that_takes_details_and_waits_for_them(typing, qtbot):
    _host, box = typing
    qtbot.keyClicks(box, "/co")
    qtbot.keyClick(box, Qt.Key.Key_Return)

    assert box.toPlainText() == "/commit " and box.sent == []
    assert not box.commands_showing()
    assert box.textCursor().position() == len("/commit ")

    qtbot.keyClicks(box, "fix: retries")
    qtbot.keyClick(box, Qt.Key.Key_Return)
    assert box.sent == ["/commit fix: retries"]


@pytest.mark.parametrize("key", [Qt.Key.Key_Return, Qt.Key.Key_Enter], ids=["return", "enter"])
def test_enter_runs_a_command_that_takes_nothing(typing, qtbot, key):
    _host, box = typing
    qtbot.keyClicks(box, "/he")
    qtbot.keyClick(box, key)
    assert box.sent == ["/help"] and not box.commands_showing()


def test_enter_chooses_the_selected_command_not_the_first(typing, qtbot):
    _host, box = typing
    qtbot.keyClicks(box, "/")
    for _ in range(NAMES.index("status")):
        qtbot.keyClick(box, Qt.Key.Key_Down)
    qtbot.keyClick(box, Qt.Key.Key_Return)
    assert box.sent == ["/status"]


@pytest.mark.parametrize(
    "typed", ["/review", "/REVIEW", "/help"], ids=["details", "capitals", "none"]
)
def test_a_command_typed_in_full_is_sent_by_enter_as_it_always_was(typing, qtbot, typed):
    _host, box = typing
    qtbot.keyClicks(box, typed)
    assert box.commands_showing()
    qtbot.keyClick(box, Qt.Key.Key_Return)
    assert box.sent == [typed] and not box.commands_showing()


def test_tab_fills_in_and_never_sends(typing, qtbot):
    _host, box = typing
    qtbot.keyClicks(box, "/he")
    qtbot.keyClick(box, Qt.Key.Key_Tab)
    assert box.toPlainText() == "/help " and box.sent == []
    assert not box.commands_showing()


def test_shift_enter_is_still_a_new_line(typing, qtbot):
    _host, box = typing
    qtbot.keyClicks(box, "/he")
    qtbot.keyClick(box, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    assert (
        box.sent == [] and box.toPlainText().startswith("/he") and "/help" not in box.toPlainText()
    )
    assert len(box.toPlainText()) == len("/he") + 1  # the new line
    assert not box.commands_showing()


def test_escape_closes_the_list_until_the_next_command(typing, qtbot):
    _host, box = typing
    qtbot.keyClicks(box, "/c")
    qtbot.keyClick(box, Qt.Key.Key_Escape)
    assert not box.commands_showing() and box.toPlainText() == "/c"

    qtbot.keyClicks(box, "o")  # still the command that was dismissed
    assert not box.commands_showing()
    qtbot.keyClick(box, Qt.Key.Key_Return)  # and Enter sends what is typed
    assert box.sent == ["/co"]

    box.clear()
    qtbot.keyClicks(box, "/")
    assert box.commands_showing()


def test_a_click_chooses_and_leaves_the_keyboard_in_the_input(typing, qtbot):
    _host, box = typing
    qtbot.keyClicks(box, "/")
    rows = box._command_popup._list
    assert rows.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert box._command_popup.focusPolicy() == Qt.FocusPolicy.NoFocus

    row = rows.visualItemRect(rows.item(NAMES.index("fix")))
    qtbot.mouseClick(rows.viewport(), Qt.MouseButton.LeftButton, pos=row.center())

    assert box.toPlainText() == "/fix " and box.sent == []
    assert not box.commands_showing()


def test_a_click_on_a_command_that_takes_nothing_runs_it(typing, qtbot):
    _host, box = typing
    qtbot.keyClicks(box, "/")
    rows = box._command_popup._list
    row = rows.visualItemRect(rows.item(NAMES.index("help")))
    qtbot.mouseClick(rows.viewport(), Qt.MouseButton.LeftButton, pos=row.center())
    assert box.sent == ["/help"]


def test_leaving_the_input_closes_the_list(typing, qtbot):
    _host, box = typing
    qtbot.keyClicks(box, "/")
    QApplication.sendEvent(box, QFocusEvent(QEvent.Type.FocusOut))
    assert not box.commands_showing()


def test_a_message_is_still_sent_with_enter(typing, qtbot):
    _host, box = typing
    qtbot.keyClicks(box, "hello")
    qtbot.keyClick(box, Qt.Key.Key_Return)
    assert box.sent == ["hello"]


# ── Staying in the window ───────────────────────────────────────────


def test_with_little_room_above_the_list_scrolls_instead_of_leaving_the_window(typing, qtbot):
    host, box = typing
    host.resize(520, 260)
    qtbot.waitUntil(lambda: host.height() == 260, timeout=3000)
    QApplication.processEvents()

    qtbot.keyClicks(box, "/")

    popup = box._command_popup
    assert host.rect().contains(popup.geometry())
    assert popup.geometry().bottom() < box.geometry().top()
    rows = popup._list
    assert rows.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    assert rows.height() < rows.sizeHintForRow(0) * len(NAMES)
    # The selection is kept in view while moving through it.
    for _ in range(len(NAMES) - 1):
        qtbot.keyClick(box, Qt.Key.Key_Down)
    assert _selected(box) == NAMES[-1]
    assert rows.viewport().rect().contains(rows.visualItemRect(rows.currentItem()))


def test_with_room_every_command_is_in_view_without_a_scrollbar(typing, qtbot):
    _host, box = typing
    qtbot.keyClicks(box, "/")
    rows = box._command_popup._list
    assert rows.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert rows.viewport().rect().contains(rows.visualItemRect(rows.item(len(NAMES) - 1)))


def test_a_narrow_input_gets_a_narrow_list(typing, qtbot):
    host, box = typing
    host.resize(170, 700)
    qtbot.waitUntil(lambda: host.width() == 170, timeout=3000)
    QApplication.processEvents()

    qtbot.keyClicks(box, "/")

    popup = box._command_popup
    assert popup.width() == box.width() <= 170
    assert host.rect().contains(popup.geometry())
    assert popup._list.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert not popup.grab().isNull()


# ── In the chat ─────────────────────────────────────────────────────


@pytest.fixture
def panel(qtbot):
    from polyglot_ai.ui.panels.chat_panel import ChatPanel

    panel = ChatPanel()
    qtbot.addWidget(panel)
    panel.resize(620, 640)
    panel.show()
    qtbot.waitExposed(panel)
    panel.said = []
    panel._add_system_message = panel.said.append
    return panel


def test_the_chat_offers_its_commands_and_says_so(panel, qtbot):
    assert "/ for commands" in panel._input.placeholderText()
    qtbot.keyClicks(panel._input, "/")
    assert _listed(panel._input) == NAMES
    assert panel.rect().contains(panel._input._command_popup.geometry())


def test_choosing_help_from_the_list_shows_the_help(panel, qtbot):
    qtbot.keyClicks(panel._input, "/he")
    qtbot.keyClick(panel._input, Qt.Key.Key_Return)

    assert panel.said == [HELP_TEXT]
    assert panel._input.toPlainText() == "" and not panel._input.commands_showing()


def test_a_command_filled_in_from_the_list_runs_with_the_details_typed_after(panel, qtbot):
    asked = []
    panel._inject_ai_prompt = asked.append

    qtbot.keyClicks(panel._input, "/ex")
    qtbot.keyClick(panel._input, Qt.Key.Key_Return)
    assert panel._input.toPlainText() == "/explain " and asked == []

    qtbot.keyClicks(panel._input, "the indexer")
    qtbot.keyClick(panel._input, Qt.Key.Key_Return)
    assert len(asked) == 1 and "Explain the indexer" in asked[0]
    assert panel._input.toPlainText() == ""


@pytest.mark.parametrize("backspaces,default", [(1, "commit"), (2, "review")])
def test_backspacing_out_of_clear_resets_the_automatic_selection(
    typing, qtbot, backspaces, default
):
    _, box = typing
    qtbot.keyClicks(box, "/cl")
    for _ in range(backspaces):
        qtbot.keyClick(box, Qt.Key.Key_Backspace)
    assert _selected(box) == default
    qtbot.keyClick(box, Qt.Key.Key_Return)
    assert not box.sent and box.toPlainText() == f"/{default} "


def test_clear_by_prefix_needs_a_second_enter(typing, qtbot):
    _, box = typing
    qtbot.keyClicks(box, "/cl")
    qtbot.keyClick(box, Qt.Key.Key_Return)
    assert not box.sent and box.toPlainText().strip() == "/clear"
    qtbot.keyClick(box, Qt.Key.Key_Return)
    assert [msg.strip() for msg in box.sent] == ["/clear"]


@pytest.mark.parametrize("choice", ["click", "arrow", "full"])
def test_deliberately_choosing_clear_runs_once(typing, qtbot, choice):
    _, box = typing
    qtbot.keyClicks(box, "/clear" if choice == "full" else "/c")
    if choice == "click":
        rows = box._command_popup._list
        qtbot.mouseClick(
            rows.viewport(),
            Qt.MouseButton.LeftButton,
            pos=rows.visualItemRect(rows.item(1)).center(),
        )
    else:
        if choice == "arrow":
            qtbot.keyClick(box, Qt.Key.Key_Down)
        qtbot.keyClick(box, Qt.Key.Key_Return)
    assert box.sent == ["/clear"]
