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
from polyglot_ai.ui.panels.inline_approval_card import approval_summary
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
        self.refuse, self.answer = refuse, answer

    def connect(self, service, path, interface, name, slot):
        self.signals.append(name)
        return True

    def asyncCall(self, message):
        from PyQt6.QtDBus import QDBusMessage, QDBusPendingCall

        self.calls.append((message.member(), message.arguments()))
        if self.refuse:
            reply = QDBusMessage.createError(
                "org.freedesktop.DBus.Error.ServiceUnknown", "no notification service"
            )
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
    window._desktop_notifier.show = lambda title, body: shown.append((title, body))
    return window, notifier, shown, alerts


def test_away_the_user_is_told_outside_the_window_and_the_taskbar_asks(wired, monkeypatch):
    from PyQt6.QtWidgets import QApplication

    window, notifier, shown, alerts = wired
    monkeypatch.setattr(QApplication, "activeWindow", staticmethod(lambda: None))

    assert notifier.needs_you("Approval needed", "Run command: make test")

    assert shown == [("Approval needed", "Run command: make test")]
    assert alerts == [window]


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
        self.needs, self.turns = [], []

    def needs_you(self, title, body, level=None):
        self.needs.append((title, body, getattr(level, "value", level)))
        return True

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

    assert chat._notifier_for_test.needs == [("Approval needed", "Run command", None)]
    chat.findChild(InlineApprovalCard).force_decision(True)
    assert await asyncio.wait_for(waiting, 5) is True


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
