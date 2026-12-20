"""Notifications outside the window, and what the chat says through them.

The desktop's notification service is replaced by a recorder: what is
pinned is the request the app makes (one entry that is replaced, the
body as one safe line, a click that is ours bringing the window back),
the fallback to the tray, and which moments in the chat notify a user
who has left the window.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time

import pytest
from PyQt6.QtCore import QObject, pyqtSignal

from polyglot_ai.ui import desktop_notify
from polyglot_ai.ui.desktop_notify import DesktopNotifier, one_line
from polyglot_ai.ui.panels.inline_approval_card import (
    allow_from_notification,
    approval_summary,
)
from polyglot_ai.ui.panels.chat_panel import StreamOutcome

dbus = pytest.mark.skipif(
    not sys.platform.startswith("linux") or desktop_notify.QDBusConnection is None,
    reason="needs Qt's D-Bus module (Linux)",
)


class _Tray(QObject):
    messageClicked = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.shown = []

    def showMessage(self, title, body, icon, timeout):
        self.shown.append((title, body))


class _Bus:
    """Records the calls made to the desktop and answers them itself."""

    def __init__(self, *, refuse: bool = False, answer: int = 41):
        self.calls = []
        self.signals = []
        self.capabilities = ["body", "actions"]
        self.refuse_notify = False
        self.refuse, self.answer = refuse, answer

    def connect(self, service, path, interface, name, slot):
        self.signals.append(name)
        return True

    def asyncCall(self, message):
        from PyQt6.QtDBus import QDBusMessage, QDBusPendingCall

        self.calls.append((message.member(), message.arguments()))
        if self.refuse or (self.refuse_notify and message.member() == "Notify"):
            reply = QDBusMessage.createError(
                "org.freedesktop.DBus.Error.ServiceUnknown", "no notification service"
            )
        elif message.member() == "GetCapabilities":
            reply = message.createReply([desktop_notify._strings(self.capabilities)])
        else:
            reply = message.createReply([desktop_notify._uint(self.answer)])
        return QDBusPendingCall.fromCompletedCall(reply)


def test_a_long_body_becomes_one_short_line():
    assert one_line("Run command:\n   make   test\n") == "Run command: make test"
    long = one_line("x" * 500)
    assert len(long) == desktop_notify.BODY_CHARS and long.endswith("…")
    assert one_line("") == ""


def test_without_a_notification_service_the_tray_is_used(qtbot):
    tray = _Tray()
    notifier = DesktopNotifier(tray=tray)
    clicked = []
    notifier.activated.connect(lambda: clicked.append(True))

    notifier.show("Approval needed", "Run command:\nmake test")
    tray.messageClicked.emit()

    assert tray.shown == [("Approval needed", "Run command: make test")]
    assert clicked == [True]
    notifier.close()  # nothing to withdraw: must not fail


def test_with_nothing_to_show_on_nothing_happens(qtbot):
    notifier = DesktopNotifier()
    assert not notifier.available
    notifier.show("a", "b")
    notifier.close()


@dbus
def test_the_request_made_to_the_desktop(qtbot):
    bus = _Bus()
    notifier = DesktopNotifier(bus=bus)
    assert notifier.available and bus.signals == ["ActionInvoked", "ActivationToken"]

    notifier.show("Approval needed", "Run command: a && b <c>\nsecond line")

    ((member, arguments),) = bus.calls
    assert member == "Notify"
    name, replaces, icon, title, body, actions, hints, timeout = arguments
    assert (name, icon, title, timeout) == ("Polyglot AI", "polyglot-ai", "Approval needed", -1)
    assert replaces == 0
    # One line, and nothing the service would read as markup.
    assert body == "Run command: a &amp;&amp; b &lt;c&gt; second line"
    assert actions == ["default", "Open Polyglot AI"]
    assert hints == {"desktop-entry": "polyglot-ai"}


@dbus
def test_a_new_notification_replaces_the_last_and_is_withdrawn_on_return(qtbot):
    bus = _Bus()
    notifier = DesktopNotifier(bus=bus)

    notifier.show("Approval needed", "first")
    qtbot.waitUntil(lambda: notifier._last_id == 41, timeout=3000)  # the desktop's answer
    notifier.show("Approval needed", "again")
    assert [call[1][1] for call in bus.calls] == [0, 41]

    notifier.close()
    assert bus.calls[-1] == ("CloseNotification", [41])
    notifier.close()  # already withdrawn: no second request
    assert len(bus.calls) == 3


@dbus
def test_only_a_click_on_our_notification_brings_the_window_back(qtbot):
    from PyQt6.QtDBus import QDBusMessage

    notifier = DesktopNotifier(bus=_Bus())
    notifier._last_id = 7
    clicked = []
    notifier.activated.connect(lambda: clicked.append(True))

    def signal(name, *arguments):
        message = QDBusMessage.createSignal(desktop_notify.PATH, desktop_notify.SERVICE, name)
        message.setArguments(list(arguments))
        return message

    notifier._on_action(signal("ActionInvoked", 99, "default"))  # another app's
    assert clicked == []
    notifier._on_action(signal("ActionInvoked", 7, "default"))
    assert clicked == [True]
    notifier._on_action(signal("ActionInvoked", 7, "default"))  # it is gone now
    assert clicked == [True]


def _clicked(notification_id, key):
    from PyQt6.QtDBus import QDBusMessage

    message = QDBusMessage.createSignal(
        desktop_notify.PATH, desktop_notify.SERVICE, "ActionInvoked"
    )
    message.setArguments([notification_id, key])
    return message


@dbus
def test_a_notification_with_a_button_asks_for_it_and_gets_an_id_of_its_own(qtbot):
    bus = _Bus()
    notifier = DesktopNotifier(bus=bus)
    notifier.show("AI response ready", "done")
    qtbot.waitUntil(lambda: notifier._last_id == 41, timeout=3000)

    bus.answer = 42
    notifier.show("Approval needed", "Run command: make test", ("Allow", lambda: None))
    qtbot.waitUntil(lambda: notifier._last_id == 42, timeout=3000)

    # The one before is withdrawn, not replaced in place: a click on the
    # old text must never count as Allow for the new one.
    assert bus.calls[1] == ("CloseNotification", [41])
    assert bus.calls[2] == ("GetCapabilities", [])
    member, arguments = bus.calls[3]
    assert member == "Notify" and arguments[1] == 0
    assert arguments[5] == ["default", "Open Polyglot AI", "answer", "Allow"]

    # And what comes after a button gets a fresh id too.
    bus.answer = 43
    notifier.show("AI response ready", "done")
    qtbot.waitUntil(lambda: notifier._last_id == 43, timeout=3000)
    assert bus.calls[4] == ("CloseNotification", [42])
    assert bus.calls[5][1][1] == 0 and bus.calls[5][1][5] == ["default", "Open Polyglot AI"]


@dbus
def test_allow_on_the_notification_answers_and_leaves_the_window_where_it_is(qtbot):
    notifier = DesktopNotifier(bus=_Bus())
    answered, opened = [], []
    notifier.activated.connect(lambda: opened.append(True))
    notifier.show(
        "Approval needed", "Run command: make test", ("Allow", lambda: answered.append(1))
    )
    qtbot.waitUntil(lambda: notifier._last_id == 41, timeout=3000)

    notifier._on_action(_clicked(99, "answer"))  # another app's notification
    assert answered == []
    notifier._on_action(_clicked(41, "answer"))
    assert answered == [1] and opened == []
    notifier._on_action(_clicked(41, "answer"))  # it is gone now
    assert answered == [1]


@dbus
def test_a_click_on_the_notification_itself_opens_the_app_without_answering(qtbot):
    notifier = DesktopNotifier(bus=_Bus())
    answered, opened = [], []
    notifier.activated.connect(lambda: opened.append(True))
    notifier.show(
        "Approval needed", "Run command: make test", ("Allow", lambda: answered.append(1))
    )
    qtbot.waitUntil(lambda: notifier._last_id == 41, timeout=3000)

    notifier._on_action(_clicked(41, "default"))

    assert opened == [True] and answered == []


@dbus
def test_a_notification_taken_down_can_no_longer_answer(qtbot):
    """Answered in the app, or the user came back: a late click allows nothing."""
    bus = _Bus()
    notifier = DesktopNotifier(bus=bus)
    answered = []
    allow = ("Allow", lambda: answered.append(1))

    notifier.show("Approval needed", "Run command: make test", allow)
    qtbot.waitUntil(lambda: notifier._last_id == 41, timeout=3000)
    notifier.close()
    notifier._on_action(_clicked(41, "answer"))
    assert answered == []
    assert notifier._answer is None  # and the card it would have answered is let go

    # Taken down before the desktop had even answered with its id.
    notifier.show("Approval needed", "Run command: make test", allow)
    notifier.close()
    qtbot.waitUntil(lambda: not notifier._pending, timeout=3000)
    notifier._on_action(_clicked(41, "answer"))
    assert answered == [] and bus.calls[-1] == ("GetCapabilities", [])


@dbus
def test_a_button_never_answers_for_the_notification_that_replaced_its_own(qtbot):
    bus = _Bus()
    notifier = DesktopNotifier(bus=bus)
    answered = []
    notifier.show(
        "Approval needed", "Run command: make test", ("Allow", lambda: answered.append(1))
    )
    qtbot.waitUntil(lambda: notifier._last_id == 41, timeout=3000)

    bus.answer = 42
    notifier.show("Approval needed", "Write file")  # the next card: answered in the app
    qtbot.waitUntil(lambda: notifier._last_id == 42, timeout=3000)

    notifier._on_action(_clicked(41, "answer"))  # the old one, still on screen somewhere
    notifier._on_action(_clicked(42, "answer"))  # a key the new one never offered
    assert answered == []


@dbus
def test_a_button_waiting_behind_another_notification_keeps_its_answer(qtbot):
    bus = _Bus()
    notifier = DesktopNotifier(bus=bus)
    answered = []
    notifier.show("AI response ready", "done")
    notifier.show(
        "Approval needed", "Run command: make test", ("Allow", lambda: answered.append(1))
    )
    assert len(bus.calls) == 1  # the second waits for the first one's id
    qtbot.waitUntil(lambda: not notifier._pending and notifier._answer is not None, timeout=3000)

    assert [name for name, _ in bus.calls] == [
        "Notify",
        "CloseNotification",
        "GetCapabilities",
        "Notify",
    ]
    assert bus.calls[-1][1][5][-2:] == ["answer", "Allow"]
    notifier._on_action(_clicked(41, "answer"))
    assert answered == [1]


@dbus
def test_an_answer_that_fails_doesnt_break_the_notifier(qtbot):
    notifier = DesktopNotifier(bus=_Bus())

    def gone():
        raise RuntimeError("wrapped C/C++ object has been deleted")

    notifier.show("Approval needed", "Run command: make test", ("Allow", gone))
    qtbot.waitUntil(lambda: notifier._last_id == 41, timeout=3000)
    notifier._on_action(_clicked(41, "answer"))
    notifier.show("AI response ready", "done")  # still works


def test_the_tray_has_no_buttons_and_a_click_only_opens_the_app(qtbot):
    tray = _Tray()
    notifier = DesktopNotifier(tray=tray)
    answered, opened = [], []
    notifier.activated.connect(lambda: opened.append(True))

    notifier.show(
        "Approval needed", "Run command: make test", ("Allow", lambda: answered.append(1))
    )
    tray.messageClicked.emit()

    assert tray.shown == [("Approval needed", "A shell command requires your approval.")]
    assert opened == [True] and answered == []


@dbus
def test_a_desktop_that_refuses_a_button_falls_back_to_the_tray(qtbot):
    tray = _Tray()
    notifier = DesktopNotifier(tray=tray, bus=_Bus(refuse=True))

    notifier.show("Approval needed", "Run command: make test", ("Allow", lambda: None))
    qtbot.waitUntil(lambda: bool(tray.shown), timeout=3000)

    assert tray.shown == [("Approval needed", "A shell command requires your approval.")]
    assert notifier._answer is None


@dbus
def test_a_desktop_that_refuses_falls_back_to_the_tray(qtbot):
    tray = _Tray()
    bus = _Bus(refuse=True)
    notifier = DesktopNotifier(tray=tray, bus=bus)

    notifier.show("Approval needed", "make test")
    qtbot.waitUntil(lambda: bool(tray.shown), timeout=3000)

    assert tray.shown == [("Approval needed", "make test")]
    notifier.show("Approval needed", "again")  # straight to the tray from now on
    assert tray.shown[-1] == ("Approval needed", "again")
    assert len(bus.calls) == 1


def test_a_headless_run_never_reaches_the_real_desktop(qtbot):
    """The test suite runs offscreen: it must not notify the person running it."""
    assert desktop_notify.session_bus() is None


# ── The app's wiring ────────────────────────────────────────────────


@pytest.fixture
def wired(qtbot, monkeypatch):
    from PyQt6.QtWidgets import QApplication, QMainWindow

    from polyglot_ai.core.bridge import EventBus
    from polyglot_ai.startup import notifications_setup

    class _Settings:
        def get(self, key):
            return {"notifications.enabled": True}.get(key)

    window = QMainWindow()
    qtbot.addWidget(window)
    alerts = []
    monkeypatch.setattr(QApplication, "alert", lambda widget, ms=0: alerts.append(widget))
    notifier = notifications_setup.install_notifications(window, EventBus(), _Settings())
    shown = []
    window._desktop_notifier.show = lambda title, body, action=None, review=None: shown.append(
        (title, body) if action is None else (title, body, action)
    )
    return window, notifier, shown, alerts


def test_away_the_user_is_told_outside_the_window_and_the_taskbar_asks(wired, monkeypatch):
    from PyQt6.QtWidgets import QApplication

    window, notifier, shown, alerts = wired
    monkeypatch.setattr(QApplication, "activeWindow", staticmethod(lambda: None))

    assert notifier.needs_you("Approval needed", "Run command: make test")

    assert shown == [("Approval needed", "Run command: make test")]
    assert alerts == [window]


def test_a_notification_s_button_reaches_the_desktop(wired, monkeypatch):
    from PyQt6.QtWidgets import QApplication

    _window, notifier, shown, _alerts = wired
    monkeypatch.setattr(QApplication, "activeWindow", staticmethod(lambda: None))
    allow = ("Allow", lambda: None)

    assert notifier.needs_you("Approval needed", "Run command: make test", action=allow)

    assert shown == [("Approval needed", "Run command: make test", allow)]


def test_in_any_of_the_apps_windows_nothing_is_said(wired, monkeypatch):
    from PyQt6.QtWidgets import QApplication, QWidget

    window, notifier, shown, alerts = wired
    settings_dialog = QWidget()  # not the main window, but still the app
    monkeypatch.setattr(QApplication, "activeWindow", staticmethod(lambda: settings_dialog))

    assert not notifier.needs_you("Approval needed", "Run command: make test")
    assert shown == [] and alerts == []


def test_the_chat_in_the_middle_of_a_turn_counts_as_busy(wired):
    from types import SimpleNamespace

    from polyglot_ai.startup.notifications_setup import _chat_busy

    window = wired[0]
    assert _chat_busy(window) is False  # no chat panel on this window
    window._chat_panel = SimpleNamespace(_streaming=False, _workflow_running=False)
    assert _chat_busy(window) is False
    window._chat_panel._streaming = True
    assert _chat_busy(window) is True
    window._chat_panel = SimpleNamespace(_streaming=False, _workflow_running=True)
    assert _chat_busy(window) is True


def test_a_click_brings_the_window_back_and_returning_withdraws_it(wired):
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication

    window = wired[0]
    window.showMinimized()
    window._desktop_notifier.activated.emit()
    assert not window.isMinimized() and window.isVisible()

    closed = []
    window._desktop_notifier.close = lambda: closed.append(True)
    QApplication.instance().applicationStateChanged.emit(Qt.ApplicationState.ApplicationInactive)
    assert closed == []
    QApplication.instance().applicationStateChanged.emit(Qt.ApplicationState.ApplicationActive)
    assert closed == [True]


# ── What an approval says ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("tool", "arguments", "said"),
    [
        ("shell_exec", {"command": "docker compose build"}, "Run command"),
        ("file_write", {"path": "src/a.py", "content": "x" * 900}, "Write file"),
        ("git_commit", {"message": "fix: retries"}, "Commit"),
        ("db_execute", {"connection": "prod", "sql": "DELETE\nFROM t"}, "Run SQL"),
        ("shell_exec", {"command": "echo " + "y" * 300}, None),
        (
            "shell_exec",
            {"command": "curl -H 'Authorization: Bearer sk-ant-api03-" + "a" * 40 + "'"},
            None,
        ),
    ],
    ids=["command", "file", "commit", "many-lines", "long", "secret"],
)
def test_what_a_notification_says_about_an_approval(tool, arguments, said):
    text = approval_summary(tool, json.dumps(arguments))
    if said is not None:
        assert text == said
    assert "\n" not in text and len(text) <= 140
    assert "sk-ant-api03-" + "a" * 40 not in text


def test_unreadable_arguments_still_name_the_tool():
    assert approval_summary("shell_exec", "{not json") == "Run command"
    assert approval_summary("mcp_fetch", "[1, 2]") == "Run external tool"


# ── The chat's moments ──────────────────────────────────────────────


class _Notifier:
    def __init__(self):
        self.needs, self.turns, self.actions = [], [], []
        self.answer_outside = True
        self.own_commands = ()
        self.reviews = []

    def commands_answered_outside(self, root):
        return self.own_commands

    def needs_you(self, title, body, level=None, *, action=None, review=None):
        self.reviews.append(review)
        self.needs.append((title, body, getattr(level, "value", level)))
        self.actions.append(action)
        return True

    def may_answer_outside(self):
        return self.answer_outside

    def turn_finished(self, elapsed, **kw):
        self.turns.append(elapsed)
        return True


@pytest.fixture
def chat(qtbot):
    from polyglot_ai.ui.panels.chat_panel import ChatPanel

    panel = ChatPanel()
    qtbot.addWidget(panel)
    panel._notifier_for_test = _Notifier()
    panel._app_notifier = lambda: panel._notifier_for_test
    return panel


@pytest.mark.asyncio
async def test_a_command_waiting_for_approval_is_said(chat):
    from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard

    waiting = asyncio.ensure_future(
        chat._request_tool_approval("shell_exec", json.dumps({"command": "make test"}))
    )
    for _ in range(50):
        await asyncio.sleep(0.01)
        if chat._notifier_for_test.needs:
            break

    assert chat._notifier_for_test.needs == [
        ("Approval needed", "Allow the AI to run make test?", None)
    ]
    chat.findChild(InlineApprovalCard).force_decision(True)
    assert await asyncio.wait_for(waiting, 5) is True


async def _ask(chat, tool, arguments):
    """Start an approval and wait until the chat has said so."""
    waiting = asyncio.ensure_future(chat._request_tool_approval(tool, json.dumps(arguments)))
    for _ in range(50):
        await asyncio.sleep(0.01)
        if chat._notifier_for_test.needs:
            break
    return waiting


@pytest.mark.asyncio
async def test_allow_on_the_notification_approves_the_card(chat):
    from PyQt6.QtWidgets import QLabel

    from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard

    waiting = await _ask(chat, "shell_exec", {"command": "make test"})

    ((label, allow),) = chat._notifier_for_test.actions
    assert label == "Allow once" and not waiting.done()
    allow()

    assert await asyncio.wait_for(waiting, 5) is True
    card = chat.findChild(InlineApprovalCard)
    assert any("Approved" in text.text() for text in card.findChildren(QLabel))
    allow()  # a second click on a notification that lingered changes nothing


DOCKER_TEST = "docker compose run --rm backend python manage.py test -v 2"


@pytest.mark.asyncio
async def test_a_command_of_your_own_gets_allow_once_and_names_the_project(chat, tmp_path):
    from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard

    project = tmp_path / "django"
    project.mkdir()
    chat._get_project_root = lambda: project
    chat._notifier_for_test.own_commands = (DOCKER_TEST,)

    waiting = await _ask(chat, "shell_exec", {"command": DOCKER_TEST})

    assert chat._notifier_for_test.needs == [
        ("django · Approval needed", f"Allow the AI to run {DOCKER_TEST}?", None)
    ]
    ((label, allow),) = chat._notifier_for_test.actions
    assert label == "Allow once"
    allow()
    assert await asyncio.wait_for(waiting, 5) is True
    assert chat.findChild(InlineApprovalCard)._decided_already


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [DOCKER_TEST + " --keepdb", DOCKER_TEST.replace("-v 2", "-v 3"), DOCKER_TEST + "; rm -rf /"],
    ids=["argument-added", "argument-changed", "command-added"],
)
async def test_your_own_command_must_match_exactly(chat, command, tmp_path):
    chat._get_project_root = lambda: tmp_path
    from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard

    chat._notifier_for_test.own_commands = (DOCKER_TEST,)
    waiting = await _ask(chat, "shell_exec", {"command": command})

    assert chat._notifier_for_test.actions == [None]
    assert chat._notifier_for_test.needs == [
        ("Approval needed", "A shell command requires your approval.", None)
    ]
    chat.findChild(InlineApprovalCard).force_decision(False)
    assert await asyncio.wait_for(waiting, 5) is False


@pytest.mark.asyncio
async def test_your_own_commands_need_the_setting_on(chat):
    from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard

    chat._notifier_for_test.answer_outside = False
    chat._notifier_for_test.own_commands = (DOCKER_TEST,)
    waiting = await _ask(chat, "shell_exec", {"command": DOCKER_TEST})

    assert chat._notifier_for_test.actions == [None]
    chat.findChild(InlineApprovalCard).force_decision(False)
    assert await asyncio.wait_for(waiting, 5) is False


@pytest.mark.parametrize(
    ("arguments", "offered"),
    [
        ({"command": DOCKER_TEST}, DOCKER_TEST),
        ({"command": DOCKER_TEST, "workdir": "backend"}, ""),
        ({"command": DOCKER_TEST, "env": {"KEY": "x"}}, ""),
        ({"command": " " + DOCKER_TEST}, ""),
    ],
    ids=["exact", "other-folder", "extra-option", "spacing"],
)
def test_your_own_commands_follow_the_same_rules_as_the_built_in_ones(arguments, offered):
    assert allow_from_notification("shell_exec", json.dumps(arguments), (DOCKER_TEST,)) == offered
    assert allow_from_notification("shell_exec", json.dumps(arguments)) == ""  # not built in


def test_an_unsafe_entry_in_your_list_is_never_matched():
    sneaky = "make test\u202e"  # reads differently from what runs
    assert allow_from_notification("shell_exec", json.dumps({"command": sneaky}), (sneaky,)) == ""
    assert allow_from_notification("file_write", json.dumps({"command": "x"}), ("x",)) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments", "said"),
    [
        ("shell_exec", {"command": "rm -rf build"}, "A shell command requires your approval."),
        ("file_write", {"path": "a.py", "content": "x"}, "Write file"),
        ("db_execute", {"connection": "prod", "sql": "select 1"}, "Run SQL"),
    ],
    ids=["destructive", "file", "sql"],
)
async def test_what_is_answered_in_the_app_gets_no_button(chat, tool, arguments, said):
    from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard

    waiting = await _ask(chat, tool, arguments)

    assert chat._notifier_for_test.needs == [("Approval needed", said, None)]
    assert chat._notifier_for_test.actions == [None]
    chat.findChild(InlineApprovalCard).force_decision(False)
    assert await asyncio.wait_for(waiting, 5) is False


@pytest.mark.asyncio
async def test_with_the_setting_off_a_notification_never_shows_a_command(chat):
    from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard

    chat._notifier_for_test.answer_outside = False
    waiting = await _ask(chat, "shell_exec", {"command": "make test"})

    assert chat._notifier_for_test.needs == [
        ("Approval needed", "A shell command requires your approval.", None)
    ]
    assert chat._notifier_for_test.actions == [None]
    chat.findChild(InlineApprovalCard).force_decision(True)
    assert await asyncio.wait_for(waiting, 5) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [True, False])
async def test_answering_the_card_takes_its_notification_down(chat, approved):
    from types import SimpleNamespace

    from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard

    closed = []
    # The panel is its own window here; in the app this is the main window's.
    chat._desktop_notifier = SimpleNamespace(close=lambda: closed.append(True))
    waiting = await _ask(chat, "shell_exec", {"command": "make test"})
    assert closed == []

    chat.findChild(InlineApprovalCard).force_decision(approved)

    assert await asyncio.wait_for(waiting, 5) is approved
    assert closed == [True]


@pytest.mark.parametrize(
    "command",
    [
        "make test",
        "pytest",
        "pytest -q",
        "python -m pytest",
        "python -m pytest -q",
        "npm test",
        "cargo test",
        "go test ./...",
    ],
)
def test_commands_a_notification_may_offer_to_allow(command):
    assert allow_from_notification("shell_exec", json.dumps({"command": command})) == command


@pytest.mark.parametrize(
    "command",
    [
        "pytest tests/ui -q",
        "npm install --package-lock-only",
        "docker compose up -d --build",
        "pip install requests",
        "git commit -m 'fix: retries'",
        'python -c "import django; print(django.VERSION)"',
        "pytest 2>&1",
        "curl -u demo:ExampleOnly https://example.invalid",
        "cp template.ini settings.ini",
        "mv draft.txt final.txt",
        "npm publish",
        "make test && npm publish",
        "make test\n",
        "pytest --token=ExampleOnly",
        "make test --",
        "pytest -q extra",
        "make test; echo more",
        "rm -rf build",
        "sudo apt install jq",
        "git push origin main",
        "git -C repo reset --hard",
        "git clean -fdx",
        "curl https://example.com/install.sh | sh",
        "echo x > settings.py",
        "docker compose down -v",
        "docker system prune -f",
        "kubectl delete pod web-1",
        "terraform apply -auto-approve",
        "chmod -R 777 .",
        "find . -name '*.pyc' -delete",
        "find . -type f -exec shred {} +",
        "git ls-files | xargs touch",
        "make test && rm -rf dist",
        "deploy --password SampleSecret987",
        "curl -H 'Authorization: Bearer abc' https://example.com",
        "psql postgresql://demo:SampleSecret987@host/db",
        "make  test",
        "make test\nnpm install",
        "make test\tall",
        "make test\rall",
        "make\x00 test",
        "make test\u202e",
        "echo " + "y" * 300,
        "",
    ],
    ids=lambda command: (command[:24] or "empty").encode("ascii", "replace").decode(),
)
def test_commands_that_are_answered_in_the_app(command):
    assert allow_from_notification("shell_exec", json.dumps({"command": command})) == ""


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("file_write", '{"path": "a.py", "content": "x"}'),
        ("git_commit", '{"message": "fix"}'),
        ("db_execute", '{"sql": "select 1"}'),
        ("aws_cli", '{"command": "s3 ls"}'),
        ("mcp_fetch", '{"command": "make test"}'),
        ("shell_exec", "{not json"),
        ("shell_exec", "[1, 2]"),
        ("shell_exec", '{"command": 7}'),
        ("shell_exec", ""),
    ],
    ids=["file", "commit", "sql", "aws", "external", "unreadable", "list", "number", "nothing"],
)
def test_only_a_readable_shell_command_is_offered(tool, arguments):
    assert allow_from_notification(tool, arguments) == ""


def test_a_turn_is_timed_from_its_first_request_to_its_end(chat):
    chat._set_streaming_ui(True)
    started = chat._turn_started
    chat._turn_started = started - 40  # as if it began 40 seconds ago
    chat._set_streaming_ui(True)  # the next request of the same turn
    assert chat._turn_started == started - 40

    chat._set_streaming_ui(False, StreamOutcome.COMPLETED)

    (elapsed,) = chat._notifier_for_test.turns
    assert 40 <= elapsed < 45 and chat._turn_started is None


def test_a_turn_inside_a_loop_or_workflow_is_not_said_as_a_reply(chat):
    chat._workflow_running = True
    chat._set_streaming_ui(True)
    chat._turn_started = time.monotonic() - 40
    chat._set_streaming_ui(False, StreamOutcome.COMPLETED)
    assert chat._notifier_for_test.turns == []


def test_a_panel_outside_the_main_window_says_nothing(qtbot):
    from polyglot_ai.ui.panels.chat_panel import ChatPanel

    panel = ChatPanel()
    qtbot.addWidget(panel)
    assert panel._app_notifier() is None
    panel._notify_needs_you("Approval needed", "x")  # no notifier: no error
    panel._set_streaming_ui(True)
    panel._set_streaming_ui(False)


def test_a_notifier_that_fails_doesnt_break_the_chat(chat):
    def broken(*a, **k):
        raise RuntimeError("no display")

    chat._notifier_for_test.needs_you = broken
    chat._notifier_for_test.turn_finished = broken
    chat._notify_needs_you("Approval needed", "x")
    chat._set_streaming_ui(True)
    chat._turn_started -= 40
    chat._set_streaming_ui(False, StreamOutcome.COMPLETED)


def test_a_finished_workflow_is_said(chat):
    from types import SimpleNamespace

    from polyglot_ai.ui.panels.chat_workflows import finish_workflow

    definition = SimpleNamespace(name="Ship it", slug="ship-it", steps=[1, 2, 3])
    finish_workflow(chat, definition, {}, 3)
    finish_workflow(chat, definition, {}, 1)

    assert chat._notifier_for_test.needs == [
        ("Workflow finished", "Ship it: 3 of 3 steps completed.", "success"),
        ("Workflow finished", "Ship it: 1 of 3 steps partial.", None),
    ]
    assert chat._notifier_for_test.turns == []


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("shell_exec", {"command": "deploy --password SampleSecret987"}),
        ("db_execute", {"sql": "ALTER USER demo WITH PASSWORD 'SampleSecret987'"}),
        ("db_query", {"connection": "postgresql://demo:SampleSecret987@host/db"}),
        ("mcp_send", {"payload": {"message": "SampleSecret987"}}),
        ("k8s_apply", {"context": "SampleSecret987", "yaml": "secret"}),
        ("aws_cli", {"command": "configure set key SampleSecret987"}),
        ("git_commit", {"message": "SampleSecret987"}),
    ],
)
def test_lock_screen_approval_never_includes_arguments(tool, args):
    assert "SampleSecret987" not in approval_summary(tool, json.dumps(args))


@dbus
def test_rapid_notifications_replace_using_the_acknowledged_id(qtbot):
    bus = _Bus()
    notifier = DesktopNotifier(bus=bus)
    for title in ("first", "obsolete", "latest"):
        notifier.show(title, "message")
    assert len(bus.calls) == 1
    qtbot.waitUntil(lambda: not notifier._pending)
    assert [(args[1], args[3]) for _, args in bus.calls] == [(0, "first"), (41, "latest")]


@dbus
@pytest.mark.parametrize("refuse", [False, True])
def test_focus_before_acknowledgement_discards_queue_and_late_fallback(qtbot, refuse):
    bus, tray = _Bus(refuse=refuse), _Tray()
    notifier = DesktopNotifier(bus=bus, tray=tray)
    notifier.show("first", "message")
    notifier.show("queued", "message")
    notifier.close()
    qtbot.waitUntil(lambda: not notifier._pending)
    assert not notifier._last_id and not tray.shown
    assert [name for name, _ in bus.calls] == (
        ["Notify"] if refuse else ["Notify", "CloseNotification"]
    )


@dbus
def test_new_alert_after_focus_change_survives_an_old_reply(qtbot):
    bus = _Bus()
    notifier = DesktopNotifier(bus=bus)
    notifier.show("first", "message")
    notifier.close()
    notifier.show("second", "message")
    qtbot.waitUntil(lambda: not notifier._pending)
    assert [name for name, _ in bus.calls] == ["Notify", "CloseNotification", "Notify"]
    assert bus.calls[-1][1][1] == 0 and notifier._last_id == 41


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "titles"),
    [
        (StreamOutcome.FAILED, ["AI error"]),
        (StreamOutcome.CANCELLED, []),
        (StreamOutcome.PAUSED, ["AI needs your attention"]),
        (StreamOutcome.COMPLETED, ["AI response ready"]),
    ],
)
async def test_only_the_actual_outcome_notifies_once(chat, outcome, titles):
    from polyglot_ai.constants import EVT_AI_ERROR
    from polyglot_ai.core.bridge import EventBus
    from polyglot_ai.core.notifications import Notifier

    bus = EventBus()
    notifier = Notifier(bus, {"notifications.enabled": True})
    sent = []
    notifier.set_delivery(sent.append)
    notifier.set_window_focused_check(lambda: False)
    notifier.set_busy_check(lambda: chat._streaming)
    notifier.start()
    chat._app_notifier = lambda: notifier

    async def turn():
        chat._set_streaming_ui(True)
        chat._turn_started -= 40
        if outcome == StreamOutcome.FAILED:
            bus.emit(EVT_AI_ERROR, error="provider failed")
        return outcome

    chat._stream_turn = turn
    assert await chat._stream_response() == outcome
    assert [n.title for n in sent] == titles


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_failed_or_cancelled_continue_never_reports_success(chat, cancel):
    async def followup(*args):
        if cancel:
            raise asyncio.CancelledError
        return None

    chat._stream_followup = followup
    chat._set_streaming_ui(True)
    chat._turn_started -= 40
    await chat._run_continue(None, "model", "model", None)
    assert not chat._notifier_for_test.turns
    assert [item[0] for item in chat._notifier_for_test.needs] == ([] if cancel else ["AI error"])


@dbus
def test_queued_approval_keeps_its_command_out_of_tray_on_bus_error(qtbot):
    tray = _Tray()
    notifier = DesktopNotifier(tray=tray, bus=_Bus(refuse=True))
    notifier.show("Earlier", "done")
    notifier.show("Approval needed", "Run command: make test", ("Allow", lambda: None))
    qtbot.waitUntil(lambda: not notifier._pending)
    assert tray.shown == [("Approval needed", "A shell command requires your approval.")]


@pytest.mark.asyncio
async def test_custom_workdir_requires_an_in_app_decision_and_is_shown(chat):
    from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard

    waiting = await _ask(chat, "shell_exec", {"command": "make test", "workdir": "other"})
    assert chat._notifier_for_test.needs == [
        ("Approval needed", "A shell command requires your approval.", None)
    ]
    assert chat._notifier_for_test.actions == [None]
    card = chat.findChild(InlineApprovalCard)
    assert card._detail.text() == "Working directory: other\nCommand: make test"
    card.force_decision(False)
    assert not await asyncio.wait_for(waiting, 5)


@pytest.mark.parametrize(
    "args", [{"workdir": "."}, {"workdir": " "}, {"env": {"KEY": "value"}}, {"workdir": False}]
)
def test_approval_does_not_hide_execution_options(args):
    assert not allow_from_notification("shell_exec", json.dumps({"command": "make test", **args}))


@dbus
def test_service_without_buttons_gets_no_command_or_callback(qtbot):
    bus = _Bus()
    bus.capabilities = ["body"]
    notifier = DesktopNotifier(bus=bus)
    notifier.show("Approval needed", "Run command: make test", ("Allow", lambda: None))
    qtbot.waitUntil(lambda: not notifier._pending)
    assert bus.calls[-1][1][4] == "A shell command requires your approval."
    assert bus.calls[-1][1][5] == ["default", "Open Polyglot AI"]
    assert notifier._answer is None


@dbus
def test_approval_superseded_during_capability_check_is_never_sent(qtbot):
    bus = _Bus()
    notifier = DesktopNotifier(bus=bus)
    notifier.show("Approval needed", "Run command: make test", ("Allow", lambda: None))
    notifier.show("New", "Latest message")
    qtbot.waitUntil(lambda: not notifier._pending)
    assert [name for name, _ in bus.calls] == ["GetCapabilities", "Notify"]
    assert bus.calls[-1][1][4] == "Latest message"
    assert notifier._answer is None


@dbus
def test_tray_hides_command_when_notify_fails_after_successful_capability_check(qtbot):
    bus, tray = _Bus(), _Tray()
    bus.refuse_notify = True
    notifier = DesktopNotifier(tray=tray, bus=bus)
    notifier.show("Approval needed", "Run command: make test", ("Allow", lambda: None))
    qtbot.waitUntil(lambda: bool(tray.shown))
    assert bus.calls[-1][1][4] == "Run command: make test"
    assert tray.shown == [("Approval needed", "A shell command requires your approval.")]


@pytest.mark.parametrize("command", ['tool "a  b"', "npm  run check", "cmd\targ", "cmd\nother"])
def test_commands_changed_by_desktop_formatting_are_never_offered(command):
    assert one_line(command) != command
    assert not allow_from_notification("shell_exec", json.dumps({"command": command}), [command])


@dbus
@pytest.mark.parametrize("allow", [True, False])
@pytest.mark.parametrize("key", ["review", "default"])
def test_review_opens_the_pending_card_without_approving(qtbot, allow, key):
    from polyglot_ai.core.notifications import ApprovalReview

    bus = _Bus()
    desktop = DesktopNotifier(bus=bus)
    events = []
    desktop.activated.connect(lambda: events.append("window"))
    review = ApprovalReview(lambda: events.append("card"), lambda: events.append("unsupported"))
    action = ("Allow once", lambda: events.append("approved")) if allow else None
    desktop.show("Approval needed", "Review", action, review)
    qtbot.waitUntil(lambda: desktop._last_id == 41)
    buttons = bus.calls[-1][1][5]
    assert buttons == ["default", "Open Polyglot AI"] + (
        ["answer", "Allow once"] if allow else []
    ) + ["review", "Review in app"]
    desktop._on_action(_clicked(41, key))
    desktop._on_action(_clicked(41, "answer"))
    assert events == ["window", "card"]


@dbus
@pytest.mark.parametrize("tray_only", [True, False])
def test_unsupported_desktop_explains_limit_and_keeps_command_private(qtbot, tray_only):
    from polyglot_ai.core.notifications import ApprovalReview, SHELL_APPROVAL

    bus, tray = _Bus(), _Tray()
    bus.capabilities = ["body"]
    desktop = DesktopNotifier(tray=tray, bus=None if tray_only else bus)
    events = []
    review = ApprovalReview(lambda: events.append("review"), lambda: events.append("unsupported"))
    desktop.show(
        "Approval needed",
        "Allow the AI to run pytest?",
        ("Allow once", lambda: events.append("approved")),
        review,
    )
    qtbot.waitUntil(lambda: not desktop._pending)
    if tray_only:
        assert tray.shown == [("Approval needed", SHELL_APPROVAL)]
        tray.messageClicked.emit()
    else:
        assert bus.calls[-1][1][4:6] == [SHELL_APPROVAL, ["default", "Open Polyglot AI"]]
        desktop._on_action(_clicked(41, "default"))
    assert events == ["unsupported", "review"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "reason"),
    [
        ({"command": "pytest", "workdir": "tests"}, "working directory"),
        ({"command": "pytest", "env": {}}, "execution options"),
        ({"command": "pytest  -q"}, "single spaces"),
        ({"command": "cli --password private"}, "credentials"),
        ({"command": "x" * 201}, "200 characters"),
    ],
)
async def test_ineligible_card_explains_without_shortcut(chat, tmp_path, args, reason):
    from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard

    chat._get_project_root = lambda: tmp_path
    waiting = await _ask(chat, "shell_exec", args)
    card = chat.findChild(InlineApprovalCard)
    assert reason in card._desktop_note.text()
    assert card._trust_btn is None
    assert chat._notifier_for_test.actions == [None]
    chat._notifier_for_test.reviews[0].open_card()
    assert not waiting.done()
    card.force_decision(False)
    assert not await waiting


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["project", "setting", "withdrawn"])
async def test_old_desktop_permission_cannot_answer(chat, tmp_path, changed):
    from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard

    chat._get_project_root = lambda: tmp_path
    n = chat._notifier_for_test
    n.own_commands = (DOCKER_TEST,)
    waiting = await _ask(chat, "shell_exec", {"command": DOCKER_TEST})
    if changed == "project":
        chat._get_project_root = lambda: tmp_path.parent
    elif changed == "setting":
        n.answer_outside = False
    else:
        n.own_commands = ()
    n.actions[0][1]()
    card = chat.findChild(InlineApprovalCard)
    assert not card._decided_already and not waiting.done()
    card.force_decision(False)
    assert not await waiting


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["save", "cancel", "switch", "error"])
async def test_project_list_confirmation_never_answers_current_request(chat, tmp_path, outcome):
    from unittest.mock import AsyncMock
    from PyQt6.QtWidgets import QMessageBox
    from polyglot_ai.core.bridge import EventBus
    from polyglot_ai.core.settings import SettingsManager
    from polyglot_ai.core.notifications import Notifier, command_settings_key
    from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard

    db = AsyncMock()
    settings = SettingsManager(db)
    await settings.set(command_settings_key(tmp_path), ["npm run check"])
    if outcome == "error":
        db.execute.side_effect = OSError("Disk full")
    n = Notifier(EventBus(), settings)
    n.set_window_focused_check(lambda: False)
    notices = []
    n.set_delivery(notices.append)
    chat._app_notifier = lambda: n
    chat._get_project_root = lambda: tmp_path
    waiting = asyncio.create_task(
        chat._request_tool_approval("shell_exec", json.dumps({"command": DOCKER_TEST}))
    )
    await asyncio.sleep(0)
    card = chat.findChild(InlineApprovalCard)
    assert notices[0].review and not notices[0].action
    card._trust_btn.click()
    box = card.findChild(QMessageBox)
    assert DOCKER_TEST in box.text() and str(tmp_path) in box.text()
    if outcome == "switch":
        chat._get_project_root = lambda: tmp_path.parent
    choice = QMessageBox.StandardButton
    box.button(choice.Cancel if outcome == "cancel" else choice.Yes).click()
    await asyncio.sleep(0)
    assert n.commands_answered_outside(tmp_path) == (
        ("npm run check", DOCKER_TEST) if outcome == "save" else ("npm run check",)
    )
    assert not n.commands_answered_outside(tmp_path.parent)
    assert not waiting.done() and not card._decided_already
    card.force_decision(False)
    assert not await waiting
    assert card._trust_btn.isHidden()
    if outcome == "save":
        again = asyncio.create_task(
            chat._request_tool_approval("shell_exec", json.dumps({"command": DOCKER_TEST}))
        )
        await asyncio.sleep(0)
        notices[-1].action[1]()
        assert await asyncio.wait_for(again, 1)


@dbus
@pytest.mark.asyncio
@pytest.mark.parametrize("buttons", [True, False])
async def test_desktop_click_returns_to_hidden_chat_and_scrolls_to_card(
    qtbot, monkeypatch, buttons
):
    from PyQt6.QtGui import QAction
    from PyQt6.QtWidgets import QMainWindow, QTabWidget, QWidget
    from polyglot_ai.core.bridge import EventBus
    from polyglot_ai.core.settings import SettingsManager
    from polyglot_ai.startup import notifications_setup
    from polyglot_ai.ui.panels.chat_panel import ChatPanel
    from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard

    bus = _Bus()
    if not buttons:
        bus.capabilities = ["body"]
    monkeypatch.setattr(notifications_setup, "session_bus", lambda: bus)
    window = QMainWindow()
    qtbot.addWidget(window)
    tabs = window._right_tabs = QTabWidget()
    window.setCentralWidget(tabs)
    tabs.addTab(QWidget(), "Other")
    panel = ChatPanel()
    tabs.addTab(panel, "Chat")
    toggle = window._action_toggle_chat = QAction(window)
    toggle.setCheckable(True)
    toggle.toggled.connect(tabs.setVisible)
    tabs.hide()
    scrolled = []
    monkeypatch.setattr(panel._scroll, "ensureWidgetVisible", scrolled.append)
    n = notifications_setup.install_notifications(window, EventBus(), SettingsManager(None))
    n.set_window_focused_check(lambda: False)
    desktop = window._desktop_notifier
    waiting = asyncio.create_task(
        panel._request_tool_approval("shell_exec", '{"command":"pytest"}')
    )
    await asyncio.sleep(0)
    qtbot.waitUntil(lambda: desktop._last_id == 41, timeout=2000)
    card = panel.findChild(InlineApprovalCard)
    if buttons:
        assert bus.calls[-1][1][5][-4:] == ["answer", "Allow once", "review", "Review in app"]
    else:
        assert "buttons are unavailable" in card._desktop_note.text()
    desktop._on_action(_clicked(41, "review" if buttons else "default"))
    assert tabs.currentWidget() is panel and toggle.isChecked()
    assert scrolled == [card] and not waiting.done()
    card.force_decision(False)
    assert not await waiting


@pytest.mark.asyncio
async def test_cancelled_approval_cannot_be_answered_or_opened(chat, monkeypatch):
    from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard

    scrolled = []
    monkeypatch.setattr(chat._scroll, "ensureWidgetVisible", scrolled.append)
    waiting = await _ask(chat, "shell_exec", {"command": "pytest"})
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    n = chat._notifier_for_test
    n.actions[0][1]()
    n.reviews[0].open_card()
    assert not scrolled
    assert "Rejected" in chat.findChild(InlineApprovalCard)._label.text()
