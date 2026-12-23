"""The window that asks before an approved loop's changes are committed."""

from __future__ import annotations

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QDialog, QLabel

from polyglot_ai.core.review import loop_ship as ship
from polyglot_ai.ui.panels import chat_loop_ship
from polyglot_ai.ui.panels.chat_ship_dialog import ShipDialog

BRANCH = "loop/due-dates"
STEPS = [f"Create the branch {BRANCH} from main.", f"Push {BRANCH} to origin."]


def _texts(dialog) -> str:
    return "\n".join(label.text() for label in dialog.findChildren(QLabel))


def _pr_dialog(qtbot, files=("src/<b>.py",), notes=()):
    dialog = ShipDialog(
        None,
        "New branch and PR",
        STEPS,
        list(files),
        list(notes),
        message="Add due dates",
        branch=BRANCH,
        pr_title="Due dates",
        pr_body="What changed",
    )
    qtbot.addWidget(dialog)
    return dialog


def test_only_the_main_button_is_the_default(qtbot):
    dialog = _pr_dialog(qtbot)
    assert dialog.go.isDefault() and dialog.go.isEnabled()
    assert not dialog.cancel.isDefault() and not dialog.cancel.autoDefault()
    assert dialog.cancel.icon().isNull()


def test_the_steps_follow_the_branch_name(qtbot):
    dialog = _pr_dialog(qtbot)
    dialog.branch_edit.setText("feat/calendar")
    assert "Push feat/calendar to origin." in _texts(dialog)
    assert BRANCH not in _texts(dialog)
    dialog.branch_edit.setText("not valid")
    assert not dialog.go.isEnabled() and "cannot contain spaces" in dialog.branch_error.text()
    dialog.branch_edit.setText(BRANCH)
    assert dialog.go.isEnabled() and dialog.branch_error.isHidden()


@pytest.mark.parametrize("field", ["branch_edit", "message_edit", "title_edit"])
def test_a_required_field_left_empty_holds_the_button(qtbot, field):
    dialog = _pr_dialog(qtbot)
    getattr(dialog, field).clear()
    assert not dialog.go.isEnabled()
    accepted = []
    dialog.accepted.connect(lambda: accepted.append(True))
    dialog.show()
    qtbot.keyClick(dialog.body_edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    assert not accepted


def test_every_file_and_note_is_shown_as_it_is(qtbot):
    files = [f"src/file{i}.py" for i in range(60)] + ["src/<b>.py"]
    dialog = _pr_dialog(qtbot, files, ["Not committed: .env.example"])
    shown = _texts(dialog)
    assert "file59.py" in shown and "&lt;b&gt;.py" in shown
    assert "Files to commit (61)" in shown and "Not committed: .env.example" in shown


@pytest.mark.parametrize(("height", "scrolls"), [(1400, False), (600, True)])
def test_it_fits_the_screen_and_scrolls_only_when_it_must(qtbot, monkeypatch, height, scrolls):
    from types import SimpleNamespace

    from PyQt6.QtCore import QRect
    from PyQt6.QtWidgets import QScrollArea

    screen = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 1920, height))
    monkeypatch.setattr(ShipDialog, "screen", lambda self: screen)
    dialog = _pr_dialog(qtbot, [f"src/file{i}.py" for i in range(11)], ["Left out: .env"])
    dialog.show()
    qtbot.wait(20)
    bar = dialog.findChild(QScrollArea, "shipScroll").verticalScrollBar()
    assert dialog.height() <= height and (bar.maximum() > 0) is scrolls
    assert dialog.go.mapTo(dialog, dialog.go.rect().bottomLeft()).y() < dialog.height()


@pytest.mark.parametrize(
    ("route", "existing", "plan"),
    [
        (ship.COMMIT, False, chat_loop_ship.Plan("Edited")),
        (ship.BRANCH_PR, False, chat_loop_ship.Plan("Edited", BRANCH, "Subject", "Body")),
        (ship.BRANCH_PR, True, chat_loop_ship.Plan("", BRANCH, "Subject", "Body")),
    ],
)
def test_the_answer_has_only_what_the_action_needs(qtbot, monkeypatch, route, existing, plan):
    def answer(dialog):
        qtbot.addWidget(dialog)
        if dialog.message_edit:
            dialog.message_edit.setPlainText(" Edited ")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(ShipDialog, "exec", answer)
    ask = dict(branch=BRANCH, pr_body="Body", existing=existing)
    args = (None, route, STEPS, ["a.py"], [], ship.Draft("Subject"))
    assert chat_loop_ship.confirm(*args, **ask) == plan
    monkeypatch.setattr(ShipDialog, "exec", lambda dialog: QDialog.DialogCode.Rejected)
    assert chat_loop_ship.confirm(*args, **ask) is None
