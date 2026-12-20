"""Tests for the Notifier policy.

These tests cover only the pure-Python policy layer in
``core/notifications.py``; the toast widget + tray wiring is
exercised manually since it requires a live Qt event loop and
display server.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import pytest

from polyglot_ai.constants import EVT_AI_ERROR, EVT_AI_STREAM_CHUNK, EVT_AI_STREAM_DONE
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.notifications import Notification, NotificationLevel, Notifier
from polyglot_ai.core.task_manager import EVT_TASK_STATE_CHANGED


class _StubSettings:
    """Minimal SettingsManager double — no DB, no async."""

    def __init__(self, **overrides: Any) -> None:
        self._values: dict[str, Any] = {
            "notifications.enabled": True,
            "notifications.ai_long_response_seconds": 8,
        }
        self._values.update(overrides)

    def get(self, key: str) -> Any:
        return self._values.get(key)


@dataclass
class _Capture:
    """Records every Notification handed to the delivery callback."""

    received: list[Notification]

    def __call__(self, n: Notification) -> None:
        self.received.append(n)


@pytest.fixture
def harness():
    """Builds a Notifier + capture sink + a window-focus toggle."""
    bus = EventBus()
    settings = _StubSettings()
    notifier = Notifier(bus, settings)
    capture = _Capture(received=[])
    notifier.set_delivery(capture)

    state = {"focused": False}
    notifier.set_window_focused_check(lambda: state["focused"])
    notifier.start()
    return bus, settings, notifier, capture, state


# ── AI stream duration filter ────────────────────────────────────────


def test_short_stream_does_not_notify(harness):
    """A stream that finishes under the threshold is not noisy."""
    bus, _settings, _notifier, capture, _state = harness
    bus.emit(EVT_AI_STREAM_CHUNK, content="hi")
    bus.emit(EVT_AI_STREAM_DONE)
    assert capture.received == []


def test_long_unfocused_stream_notifies(harness, monkeypatch):
    bus, _settings, notifier, capture, state = harness
    state["focused"] = False
    # Pin the start time so the duration calc is deterministic.
    notifier._stream_started_at = time.monotonic() - 30.0
    bus.emit(EVT_AI_STREAM_DONE)
    assert len(capture.received) == 1
    n = capture.received[0]
    assert n.level == NotificationLevel.SUCCESS
    assert "30s" in n.body
    assert n.prefer_os is True


def test_long_focused_stream_does_not_notify(harness):
    """If the user is looking at the window we don't interrupt."""
    bus, _settings, notifier, capture, state = harness
    state["focused"] = True
    notifier._stream_started_at = time.monotonic() - 30.0
    bus.emit(EVT_AI_STREAM_DONE)
    assert capture.received == []


def test_done_without_chunk_is_safe(harness):
    """A stray DONE without a preceding CHUNK must not crash or fire."""
    bus, _settings, _notifier, capture, _state = harness
    bus.emit(EVT_AI_STREAM_DONE)
    assert capture.received == []


def test_chunk_only_stamps_first_arrival(harness):
    """The duration measurement starts at the first chunk, not the latest."""
    bus, _settings, notifier, _capture, _state = harness
    bus.emit(EVT_AI_STREAM_CHUNK, content="a")
    first = notifier._stream_started_at
    assert first is not None
    time.sleep(0.01)
    bus.emit(EVT_AI_STREAM_CHUNK, content="b")
    assert notifier._stream_started_at == first


# ── Errors ───────────────────────────────────────────────────────────


def test_error_always_notifies(harness):
    bus, _settings, _notifier, capture, _state = harness
    bus.emit(EVT_AI_ERROR, error="HTTP 500: provider exploded")
    assert len(capture.received) == 1
    n = capture.received[0]
    assert n.level == NotificationLevel.ERROR
    assert "provider exploded" in n.body


def test_error_truncates_long_body(harness):
    bus, _settings, _notifier, capture, _state = harness
    long = "x" * 500
    bus.emit(EVT_AI_ERROR, error=long)
    body = capture.received[0].body
    # 140 chars + ellipsis.
    assert len(body) <= 141
    assert body.endswith("…")


def test_error_uses_default_body_when_empty(harness):
    bus, _settings, _notifier, capture, _state = harness
    bus.emit(EVT_AI_ERROR, error="")
    assert capture.received[0].body == "AI request failed."


def test_error_focused_window_does_not_request_os(harness):
    bus, _settings, _notifier, capture, state = harness
    state["focused"] = True
    bus.emit(EVT_AI_ERROR, error="boom")
    assert capture.received[0].prefer_os is False


# ── Task state ───────────────────────────────────────────────────────


def test_task_done_notifies(harness):
    bus, _settings, _notifier, capture, _state = harness
    bus.emit(EVT_TASK_STATE_CHANGED, task_id="abc12345xyz", state="done")
    assert len(capture.received) == 1
    n = capture.received[0]
    assert n.level == NotificationLevel.SUCCESS
    assert "abc12345" in n.body  # truncated to first 8


def test_task_failed_notifies_as_error(harness):
    bus, _settings, _notifier, capture, _state = harness
    bus.emit(EVT_TASK_STATE_CHANGED, task_id="zzz", state="failed")
    assert capture.received[0].level == NotificationLevel.ERROR


def test_task_in_progress_does_not_notify(harness):
    """Intermediate task state changes are too chatty for notifications."""
    bus, _settings, _notifier, capture, _state = harness
    bus.emit(EVT_TASK_STATE_CHANGED, task_id="x", state="in_progress")
    assert capture.received == []


# ── Master switch ────────────────────────────────────────────────────


def test_disabled_swallows_everything(harness):
    bus, settings, notifier, capture, _state = harness
    settings._values["notifications.enabled"] = False
    notifier._stream_started_at = time.monotonic() - 30.0
    bus.emit(EVT_AI_STREAM_DONE)
    bus.emit(EVT_AI_ERROR, error="boom")
    bus.emit(EVT_TASK_STATE_CHANGED, task_id="x", state="done")
    assert capture.received == []


def test_threshold_falls_back_on_garbage(harness):
    """A non-numeric setting must not break the filter — fall back to default."""
    bus, settings, notifier, capture, state = harness
    settings._values["notifications.ai_long_response_seconds"] = "not-a-number"
    state["focused"] = False
    notifier._stream_started_at = time.monotonic() - 30.0
    bus.emit(EVT_AI_STREAM_DONE)
    # Default threshold is 8s; 30s elapsed → still fires.
    assert len(capture.received) == 1


# ── Work that is waiting for the user ───────────────────────────────


def test_waiting_work_is_said_to_a_user_who_is_away(harness):
    _bus, _settings, notifier, capture, state = harness
    state["focused"] = False

    assert notifier.needs_you("Approval needed", "Run command: make test") is True

    (sent,) = capture.received
    assert (sent.title, sent.body) == ("Approval needed", "Run command: make test")
    assert sent.level == NotificationLevel.WARN and sent.prefer_os is True


def test_waiting_work_is_not_said_to_a_user_who_is_looking(harness):
    _bus, _settings, notifier, capture, state = harness
    state["focused"] = True
    assert notifier.needs_you("Approval needed", "Run command: make test") is False
    assert capture.received == []


def test_waiting_work_can_carry_a_button(harness):
    _bus, _settings, notifier, capture, _state = harness
    allow = ("Allow", lambda: None)

    notifier.needs_you("Approval needed", "Run command: make test", action=allow)
    notifier.needs_you("Approval needed", "Write file")

    assert [sent.action for sent in capture.received] == [allow, None]


@pytest.mark.parametrize(
    ("stored", "may"),
    [(None, False), (True, True), (False, False), ("false", False), (1, False)],
    ids=["null", "on", "off", "invalid", "number"],
)
def test_only_a_boolean_true_enables_answering_from_a_notification(stored, may):
    settings = _StubSettings(**{"notifications.approve_from_notification": stored})
    assert Notifier(EventBus(), settings).may_answer_outside() is may


def test_good_news_keeps_its_level(harness):
    _bus, _settings, notifier, capture, _state = harness
    notifier.needs_you("Review loop approved", "after 2 rounds", NotificationLevel.SUCCESS)
    assert capture.received[0].level == NotificationLevel.SUCCESS


# ── A whole turn, not each request in it ────────────────────────────


def test_a_request_inside_a_running_turn_says_nothing(harness):
    """An agent run is many requests: each one used to say "AI response ready"."""
    bus, _settings, notifier, capture, _state = harness
    notifier.set_busy_check(lambda: True)
    notifier._stream_started_at = time.monotonic() - 30.0
    bus.emit(EVT_AI_STREAM_DONE)
    assert capture.received == []
    # Requests made outside the chat (a review, a commit message) still say so.
    notifier.set_busy_check(lambda: False)
    notifier._stream_started_at = time.monotonic() - 30.0
    bus.emit(EVT_AI_STREAM_DONE)
    assert len(capture.received) == 1


@pytest.mark.parametrize(
    ("elapsed", "focused", "sent"),
    [(30.0, False, True), (30.0, True, False), (3.0, False, False)],
    ids=["long-and-away", "long-but-looking", "quick"],
)
def test_the_end_of_a_turn(harness, elapsed, focused, sent):
    _bus, _settings, notifier, capture, state = harness
    state["focused"] = focused

    assert notifier.turn_finished(elapsed) is sent

    assert len(capture.received) == int(sent)
    if sent:
        note = capture.received[0]
        assert note.title == "AI response ready" and "30s" in note.body
        assert note.level == NotificationLevel.SUCCESS and note.prefer_os is True


def test_nothing_is_said_with_notifications_off(harness):
    _bus, settings, notifier, capture, _state = harness
    settings._values["notifications.enabled"] = False
    assert notifier.needs_you("Approval needed", "x") is False
    assert notifier.turn_finished(60.0) is False
    assert capture.received == []


# ── Your own commands to allow from the notification ─────────────


def test_your_commands_are_kept_exactly_once_each():
    from polyglot_ai.core.notifications import clean_allowed_commands

    assert clean_allowed_commands(
        ["  docker compose run --rm backend python manage.py test -v 2 ", "", "pytest", "pytest"]
    ) == ("docker compose run --rm backend python manage.py test -v 2", "pytest")


@pytest.mark.parametrize(
    "entry",
    [
        "make\ttest",
        "make test\nrm -rf /",
        "make\x1b[2Jtest",
        "make test\u202e",
        "x\u200by",
        "y" * 201,
        7,
        None,
    ],
    ids=["tab", "newline", "escape", "bidi", "zero-width", "too-long", "number", "none"],
)
def test_an_entry_a_notification_could_not_show_exactly_is_dropped(entry):
    from polyglot_ai.core.notifications import clean_allowed_commands

    assert clean_allowed_commands(["pytest", entry]) == ("pytest",)


@pytest.mark.parametrize(
    "stored", [None, "pytest", {"pytest": 1}, 3], ids=["none", "text", "dict", "number"]
)
def test_a_stored_value_that_is_not_a_list_allows_nothing(stored, tmp_path):
    from polyglot_ai.core.notifications import command_settings_key

    settings = _StubSettings(**{command_settings_key(tmp_path): stored})
    assert Notifier(EventBus(), settings).commands_answered_outside(tmp_path) == ()


def test_the_notifier_reads_your_list(tmp_path):
    from polyglot_ai.core.notifications import command_settings_key

    settings = _StubSettings(**{command_settings_key(tmp_path): ["  npm run e2e "]})
    assert Notifier(EventBus(), settings).commands_answered_outside(tmp_path) == ("npm run e2e",)


def test_custom_commands_do_not_cross_projects_or_inherit_global_entries(tmp_path):
    from polyglot_ai.core.notifications import command_settings_key

    a, b = tmp_path / "first" / "repo", tmp_path / "other" / "repo"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    settings = _StubSettings(
        **{
            "notifications.allowed_commands": ["old global"],
            command_settings_key(a): ["npm run check"],
        }
    )
    notifier = Notifier(EventBus(), settings)
    assert notifier.commands_answered_outside(a) == ("npm run check",)
    assert notifier.commands_answered_outside(b) == ()
    assert notifier.commands_answered_outside(None) == ()
    assert notifier.commands_answered_outside(tmp_path / "missing") == ()
