"""Shared in-memory snapshots of UI panel state.

Panels publish compact, plain-dict summaries of their current state
here so the AI can see them WITHOUT each panel having to hold a
reference to the context builder or the tool registry.

Current consumers:

- :class:`polyglot_ai.core.ai.context.ContextBuilder` reads
  :func:`get_last_review` when assembling the system prompt and
  renders a ``--- PANEL STATE ---`` block. This is what lets the
  chat model answer questions like "what did the last review find?"
  without the user pasting anything.

- ``core/ai/tools/panel_tools.py`` exposes
  :func:`polyglot_ai.core.ai.tools.panel_tools.get_review_findings`,
  which reads the same snapshot to return filtered findings on
  demand. The snapshot is the single source of truth, so the summary
  the model sees and the drill-down the tool returns cannot drift.

Publishers:

- :class:`polyglot_ai.ui.panels.review_panel.ReviewPanel` calls
  :func:`set_last_review` at the end of ``_run_review`` with a dict
  built by :func:`polyglot_ai.core.review.snapshot.build_review_snapshot`.

This module is deliberately tiny and has no imports from ``core.ai``
or ``ui`` so any module can depend on it without creating import
cycles. State is process-wide (the app is single-process) and
guarded by a lock so Qt and asyncio workers can't race.
"""

from __future__ import annotations

from threading import Lock
from typing import Any, Callable

_lock = Lock()
_last_review: dict[str, Any] | None = None
_last_workflow_run: dict[str, Any] | None = None
_last_arduino_state: dict[str, Any] | None = None
# Unlike the snapshot values above, the terminal publishes a *reader*
# callback instead of pushing state: terminal output churns constantly
# and copying the whole buffer on every PTY write would be wasteful.
# The reader is called lazily when the AI actually asks.
_terminal_reader: Callable[[], str | None] | None = None
# (profile, region) selected in the AWS panel, once it has loaded.
_aws_context: tuple[str, str] | None = None
# What each panel is showing, read when the AI asks: key -> (title,
# reader). Readers, like the terminal's, because a panel changes all
# the time and is asked about rarely.
_panel_readers: dict[str, tuple[str, Callable[[], str | None]]] = {}
# Says which of those panels the user has in front, if any.
_front_panel: Callable[[], str | None] | None = None


def set_last_review(snapshot: dict[str, Any] | None) -> None:
    """Publish the most recent review snapshot.

    Pass ``None`` to clear. Callers should build the dict via
    :func:`polyglot_ai.core.review.snapshot.build_review_snapshot` so
    the shape stays consistent across publishers.
    """
    global _last_review
    with _lock:
        _last_review = snapshot


def get_last_review() -> dict[str, Any] | None:
    """Return a shallow copy of the most recent review snapshot, or ``None``.

    Returns a copy so consumers cannot accidentally mutate the shared
    state. The lock only guards the pointer read — post-read mutation
    of the original dict would be a data race without this copy.
    """
    with _lock:
        return dict(_last_review) if _last_review is not None else None


def set_last_workflow_run(snapshot: dict[str, Any] | None) -> None:
    """Publish the most recent workflow run result."""
    global _last_workflow_run
    with _lock:
        _last_workflow_run = snapshot


def get_last_workflow_run() -> dict[str, Any] | None:
    """Return a shallow copy of the last workflow run, or ``None``."""
    with _lock:
        return dict(_last_workflow_run) if _last_workflow_run is not None else None


def set_last_arduino_state(snapshot: dict[str, Any] | None) -> None:
    """Publish a compact snapshot of the Arduino panel.

    Read by :meth:`ContextBuilder.build_system_prompt` so the AI
    knows what project is loaded, what board is connected, and what
    the entry-file code looks like. The snapshot is intentionally
    compact (project metadata + a clipped code preview, not raw
    serial output) so it stays under token budget without losing
    the bits the model actually needs to help.
    """
    global _last_arduino_state
    with _lock:
        _last_arduino_state = snapshot


def get_last_arduino_state() -> dict[str, Any] | None:
    """Return a shallow copy of the Arduino panel snapshot, or ``None``."""
    with _lock:
        return dict(_last_arduino_state) if _last_arduino_state is not None else None


def set_terminal_reader(reader: Callable[[], str | None] | None) -> None:
    """Register a callable that returns the terminal buffer as plain text.

    The terminal panel registers this once at startup; pass ``None``
    to unregister. The reader should return the full buffer
    (scrollback + visible rows) or ``None`` when no terminal is
    running. It is invoked on the GUI thread (the app's qasync loop),
    so touching the emulator from it is safe.
    """
    global _terminal_reader
    with _lock:
        _terminal_reader = reader


def read_terminal() -> str | None:
    """Return the current terminal buffer text, or ``None`` if unavailable.

    ``None`` means either no reader is registered (terminal panel not
    constructed) or the reader itself reported no running terminal.
    The lock guards only the pointer read — the reader is called
    outside it so a slow read can't block publishers.
    """
    with _lock:
        reader = _terminal_reader
    if reader is None:
        return None
    return reader()


def set_aws_context(profile: str, region: str) -> None:
    """Publish the profile and region selected in the AWS panel.

    The AI's AWS tools default to these, so "why is my Lambda failing?"
    looks at the account the user has on screen rather than whatever
    the CLI's default profile happens to be.
    """
    global _aws_context
    with _lock:
        _aws_context = (profile, region)


def get_aws_context() -> tuple[str, str] | None:
    """``(profile, region)`` from the AWS panel, or ``None`` if it never loaded."""
    with _lock:
        return _aws_context


def set_panel_reader(key: str, title: str, reader: Callable[[], str | None] | None) -> None:
    """Make a panel readable by the AI, or (``reader=None``) stop it being so.

    ``reader`` returns what the panel is showing as plain text. Like the
    terminal's, it is called on the GUI thread when the AI asks.
    """
    with _lock:
        if reader is None:
            _panel_readers.pop(key, None)
        else:
            _panel_readers[key] = (title, reader)


def panels() -> dict[str, str]:
    """The readable panels, ``key -> title``, in the order they were added."""
    with _lock:
        return {key: title for key, (title, _reader) in _panel_readers.items()}


def read_panel(key: str) -> str | None:
    """What panel ``key`` is showing, or ``None`` if there is no such panel."""
    with _lock:
        entry = _panel_readers.get(key)
    if entry is None:
        return None
    return entry[1]() or ""


def set_front_panel(finder: Callable[[], str | None] | None) -> None:
    """Register how to tell which panel the user has in front."""
    global _front_panel
    with _lock:
        _front_panel = finder


def front_panel() -> str | None:
    """The key of the readable panel in front, or ``None``."""
    with _lock:
        finder = _front_panel
        known = set(_panel_readers)
    key = finder() if finder is not None else None
    return key if key in known else None


def clear() -> None:
    """Reset all panel state. Primarily used by tests."""
    global _last_review, _last_workflow_run, _last_arduino_state, _terminal_reader, _aws_context
    global _front_panel
    with _lock:
        _panel_readers.clear()
        _front_panel = None
        _aws_context = None
        _last_review = None
        _last_workflow_run = None
        _last_arduino_state = None
        _terminal_reader = None
