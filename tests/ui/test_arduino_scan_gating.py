"""The Arduino panel must not scan boards while hidden.

Board detection shells out to arduino-cli (about a second) and the
panel is hidden at startup — the startup timer showed the scan landing
on the GUI thread right after the window appeared.
"""

from __future__ import annotations

import asyncio
import inspect
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("PyQt6")


from polyglot_ai.ui.panels.arduino_panel import ArduinoPanel  # noqa: E402


@pytest.fixture
def panel(qapp):
    p = ArduinoPanel()
    yield p
    p._poll_timer.stop()
    p.deleteLater()


async def test_hidden_panel_does_not_scan(panel, monkeypatch):
    scan = AsyncMock()
    monkeypatch.setattr(panel, "_run_detect", scan)
    assert not panel.isVisible()
    panel._kick_detect()
    scan.assert_not_called()
    assert getattr(panel, "_detecting", False) is False


async def test_visible_panel_scans(panel, monkeypatch):
    detect = AsyncMock(return_value=[])
    monkeypatch.setattr(panel._service, "list_connected_boards", detect)
    received = Mock()
    monkeypatch.setattr(panel, "_on_boards_detected", received)
    panel.show()
    try:
        panel._kick_detect()
        panel._kick_detect()  # another tick cannot start a concurrent scan
        await asyncio.sleep(0)
    finally:
        panel.hide()
    detect.assert_awaited_once_with()
    received.assert_called_once_with([])
    assert not panel._detecting


def test_timer_without_running_loop_does_not_create_a_coroutine(panel, monkeypatch):
    scan = AsyncMock()
    monkeypatch.setattr(panel, "_run_detect", scan)
    panel.show()
    try:
        panel._kick_detect()
    finally:
        panel.hide()
    scan.assert_not_called()
    assert not getattr(panel, "_detecting", False)


def test_rejected_scan_is_closed_and_can_be_retried(panel, monkeypatch):
    loop = Mock()
    loop.create_task.side_effect = RuntimeError("Event loop is closed")
    panel.show()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "get_running_loop", lambda: loop)
            panel._kick_detect()
    finally:
        panel.hide()
    loop.create_task.assert_called_once()
    scan = loop.create_task.call_args.args[0]
    assert inspect.getcoroutinestate(scan) == inspect.CORO_CLOSED
    assert not panel._detecting


def test_main_window_builds_arduino_panel_lazily(qapp, tmp_path, monkeypatch):
    from polyglot_ai.ui.main_window import MainWindow

    roots = []
    monkeypatch.setattr(ArduinoPanel, "set_project_root", lambda self, p: roots.append(p))
    window = MainWindow()
    try:
        assert window._arduino_panel is None
        # A project opened before the panel exists is applied on construction.
        window._arduino_project_root = tmp_path
        panel = window.arduino_panel
        assert isinstance(panel, ArduinoPanel)
        assert panel is window.arduino_panel  # cached
        assert roots == [tmp_path]
    finally:
        window.close()
