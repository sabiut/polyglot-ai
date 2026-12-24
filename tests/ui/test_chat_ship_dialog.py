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


def _pr_dialog(qtbot, files=("src/<b>.py",), notes=(), unknown_request=False):
    dialog = ShipDialog(
        None,
        "New branch and PR",
        STEPS,
        list(files),
        list(notes),
        unknown_request=unknown_request,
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "existing", "plan"),
    [
        (ship.COMMIT, False, chat_loop_ship.Plan("Edited")),
        (ship.BRANCH_PR, False, chat_loop_ship.Plan("Edited", BRANCH, "Subject", "Body")),
        (ship.BRANCH_PR, True, chat_loop_ship.Plan("", BRANCH, "Subject", "Body")),
    ],
)
async def test_the_answer_has_only_what_the_action_needs(qtbot, monkeypatch, route, existing, plan):
    def answer(dialog):
        qtbot.addWidget(dialog)
        if dialog.message_edit:
            dialog.message_edit.setPlainText(" Edited ")
        dialog.accept()

    monkeypatch.setattr(ShipDialog, "open", answer)
    ask = dict(branch=BRANCH, pr_body="Body", existing=existing)
    args = (None, route, STEPS, ["a.py"], [], ship.Draft("Subject"))
    assert await chat_loop_ship.confirm(*args, **ask) == plan
    monkeypatch.setattr(ShipDialog, "open", lambda dialog: dialog.reject())
    assert await chat_loop_ship.confirm(*args, **ask) is None


@pytest.mark.parametrize("cancel", [True, False])
def test_template_viewer_is_plain_local_and_opt_in(qtbot, monkeypatch, tmp_path, cancel):
    from PyQt6.QtWidgets import QCheckBox, QPlainTextEdit
    from polyglot_ai.ui.panels.chat_ship_dialog import inspect_templates

    monkeypatch.setattr(ship, "inspect_template", lambda *_: "<b>local placeholder</b>")

    def answer(dialog):
        viewer = dialog.findChild(QPlainTextEdit)
        assert viewer.isReadOnly() and viewer.toPlainText() == "<b>local placeholder</b>"
        check = dialog.findChild(QCheckBox)
        assert not check.isChecked()
        check.click()
        return QDialog.DialogCode.Rejected if cancel else QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", answer)
    name = ".env.example"
    assert inspect_templates(None, tmp_path, {name: []}, [name], ()) == (
        None if cancel else (name,)
    )


def test_unknown_request_requires_explicit_acknowledgement(qtbot):
    dialog = _pr_dialog(qtbot, notes=["Check destination."], unknown_request=True)
    assert not dialog.go.isEnabled()
    dialog.acknowledge.setChecked(True)
    assert dialog.go.isEnabled()
    dialog.acknowledge.setChecked(False)
    assert not dialog.go.isEnabled()


@pytest.mark.asyncio
async def test_draft_choice_is_explicit_and_preserved_in_plan(qtbot, monkeypatch):
    def accept(dialog):
        assert not dialog.draft.isChecked()
        dialog.draft.setChecked(True)
        dialog.accept()

    monkeypatch.setattr(ShipDialog, "open", accept)
    draft = ship.Draft("subject", "body", "title", "text")
    plan = await chat_loop_ship.confirm(None, ship.COMMIT_PR, STEPS, [], [], draft)
    assert plan.draft


def test_other_tasks_keep_running_while_the_window_is_open(qapp):
    """exec() inside a coroutine nests Qt's loop: a task waking up meanwhile never ran again."""
    qasync = pytest.importorskip("qasync")
    import asyncio
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication, QWidget

    app_window = QWidget()  # Qt stops its loop when the last window closes
    app_window.show()
    loop = qasync.QEventLoop(qapp)
    broken = []
    loop.set_exception_handler(lambda _loop, context: broken.append(context))
    beats = [0]

    async def heartbeat():
        while True:
            await asyncio.sleep(0.01)
            beats[0] += 1

    async def main():
        other = asyncio.ensure_future(heartbeat())
        asked = asyncio.ensure_future(
            chat_loop_ship.confirm(
                app_window, ship.COMMIT, STEPS, ["a.py"], [], ship.Draft("Subject")
            )
        )
        await asyncio.sleep(0.3)
        assert beats[0] > 3 and not asked.done()
        window = next(w for w in QApplication.topLevelWidgets() if isinstance(w, ShipDialog))
        window.accept()
        plan = await asyncio.wait_for(asked, 5)
        before = beats[0]
        await asyncio.sleep(0.1)
        other.cancel()
        await asyncio.gather(other, return_exceptions=True)
        return plan, beats[0] - before

    def give_up():  # fail instead of hanging if tasks do get lost
        for window in QApplication.topLevelWidgets():
            if isinstance(window, ShipDialog):
                window.reject()
        QTimer.singleShot(200, loop.stop)

    limit = QTimer(app_window)
    limit.setSingleShot(True)
    limit.timeout.connect(give_up)
    limit.start(8000)
    try:
        plan, later = loop.run_until_complete(asyncio.wait_for(main(), 10))
    finally:
        loop.close()
        asyncio.set_event_loop(None)
        app_window.close()
    assert plan.message == "Subject" and later and not broken


def test_no_coroutine_in_the_publishing_flow_runs_a_nested_event_loop():
    import ast
    from pathlib import Path

    for name in ("chat_loop_ship", "chat_merge", "pr_workspace", "chat_pr_review"):
        tree = ast.parse((Path(chat_loop_ship.__file__).parent / f"{name}.py").read_text("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef):
                calls = [c.func for c in ast.walk(node) if isinstance(c, ast.Call)]
                assert not [c for c in calls if isinstance(c, ast.Attribute) and c.attr == "exec"]
