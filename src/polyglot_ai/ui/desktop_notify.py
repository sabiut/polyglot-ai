"""Notifications outside the app's window: the desktop's own, where there is one.

The tray icon was the only way out of the window, and ``QSystemTrayIcon``
needs a tray: on GNOME there is none without an extension, so a command
waiting for approval said nothing to someone who had moved to the
browser. On Linux the desktop's notification service
(``org.freedesktop.Notifications``) is asked directly instead; it needs
no tray and is what every desktop's notification list shows. Anywhere
that isn't available, the tray's message is used as before.

One notification at a time: a new one replaces the last, so a run that
asks for approval five times while the user is away leaves one entry,
not five. Clicking it brings the window back, and it is withdrawn when
the user returns to the app by other means.
"""

from __future__ import annotations

import html
import logging
import os
import sys

from PyQt6.QtCore import QMetaType, QObject, QVariant, pyqtSignal, pyqtSlot

logger = logging.getLogger(__name__)

SERVICE = "org.freedesktop.Notifications"
PATH = "/org/freedesktop/Notifications"
#: The app's desktop entry: how the desktop finds its name, icon and window.
DESKTOP_ENTRY = "polyglot-ai"
BODY_CHARS = 240

try:  # QtDBus is missing from some builds; the tray is the fallback.
    from PyQt6.QtDBus import (
        QDBusConnection,
        QDBusMessage,
        QDBusPendingCallWatcher,
        QDBusPendingReply,
    )
except ImportError:  # pragma: no cover - depends on the platform's Qt
    QDBusConnection = None  # type: ignore[assignment,misc]


def _dbus_slot(function):
    """A slot for a D-Bus signal, where Qt has D-Bus; a plain method where it hasn't."""
    return pyqtSlot(QDBusMessage)(function) if QDBusConnection is not None else function


def _headless() -> bool:
    from PyQt6.QtGui import QGuiApplication

    platform = (
        QGuiApplication.platformName()
        if QGuiApplication.instance() is not None
        else os.environ.get("QT_QPA_PLATFORM", "")
    )
    return platform.split(":")[0] in ("offscreen", "minimal")


def session_bus():
    """The session bus, or None where there is none to talk to."""
    if QDBusConnection is None or not sys.platform.startswith("linux"):
        return None
    if _headless():
        return None  # no desktop to tell (and a test run must not notify the developer)
    try:
        bus = QDBusConnection.sessionBus()
    except Exception:
        logger.debug("no session bus", exc_info=True)
        return None
    return bus if bus.isConnected() else None


def _uint(value: int) -> QVariant:
    """``value`` as D-Bus UINT32; a plain int is sent as INT32 and refused."""
    variant = QVariant(int(value))
    variant.convert(QMetaType(QMetaType.Type.UInt.value))
    return variant


def _strings(values: list[str]) -> QVariant:
    """``values`` as a D-Bus string array; a plain list is sent as variants and refused."""
    variant = QVariant(list(values))
    variant.convert(QMetaType(QMetaType.Type.QStringList.value))
    return variant


def one_line(text: str, limit: int = BODY_CHARS) -> str:
    """``text`` as one short line: what fits in a notification."""
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


class DesktopNotifier(QObject):
    """Shows one notification outside the window and says when it is clicked."""

    #: The user clicked the notification: bring the window back.
    activated = pyqtSignal()

    def __init__(self, parent=None, *, tray=None, bus=None) -> None:
        super().__init__(parent)
        self._tray = tray
        self._bus = bus
        self._last_id = 0
        self._pending = False
        self._queued: tuple[str, str] | None = None
        self._withdraw_pending = False
        if tray is not None:
            tray.messageClicked.connect(self.activated)
        if bus is not None:
            for signal, slot in (
                ("ActionInvoked", self._on_action),
                ("ActivationToken", self._on_token),
            ):
                bus.connect(SERVICE, PATH, SERVICE, signal, slot)

    @property
    def available(self) -> bool:
        return self._bus is not None or self._tray is not None

    def show(self, title: str, body: str) -> None:
        body = one_line(body)
        if self._bus is None:
            self._show_in_tray(title, body)
            return
        # Wait for the replacement ID before posting the latest request.
        if self._pending:
            self._queued = (title, body)
            return
        message = QDBusMessage.createMethodCall(SERVICE, PATH, SERVICE, "Notify")
        message.setArguments(
            [
                "Polyglot AI",
                _uint(self._last_id),  # replaces the one before, if it is still up
                DESKTOP_ENTRY,
                title,
                # The service reads the body as simple markup.
                html.escape(body, quote=False),
                _strings(["default", "Open Polyglot AI"]),
                {"desktop-entry": DESKTOP_ENTRY},
                -1,
            ]
        )
        # Never wait for the desktop: a notification service that hangs
        # must not freeze the chat.
        watcher = QDBusPendingCallWatcher(self._bus.asyncCall(message), self)
        self._pending = True
        watcher.finished.connect(lambda done, t=title, b=body: self._sent(done, t, b))

    def close(self) -> None:
        """Withdraw the notification: the user is back and has seen it."""
        self._queued = None
        self._withdraw_pending = self._pending
        self._withdraw()

    def _withdraw(self) -> None:
        if self._bus is None or not self._last_id:
            return
        message = QDBusMessage.createMethodCall(SERVICE, PATH, SERVICE, "CloseNotification")
        message.setArguments([_uint(self._last_id)])
        self._last_id = 0
        self._bus.asyncCall(message)

    # ── Internals ──

    def _sent(self, watcher, title: str, body: str) -> None:
        self._pending = False
        queued, self._queued = self._queued, None
        withdrawn, self._withdraw_pending = self._withdraw_pending, False
        reply = QDBusPendingReply(watcher)
        watcher.deleteLater()
        if reply.isError():
            # No notification service on this desktop (or a sandbox that
            # doesn't let the app reach it): the tray from here on.
            logger.info("Desktop notifications unavailable: %s", reply.error().message())
            self._bus = None
            if queued or not withdrawn:
                self._show_in_tray(*(queued or (title, body)))
            return
        try:
            self._last_id = int(reply.argumentAt(0) or 0)
        except (TypeError, ValueError):
            self._last_id = 0
        if withdrawn:
            self._withdraw()
        if queued:
            self.show(*queued)

    def _show_in_tray(self, title: str, body: str) -> None:
        if self._tray is None:
            return
        try:
            from PyQt6.QtWidgets import QSystemTrayIcon

            self._tray.showMessage(title, body, QSystemTrayIcon.MessageIcon.Information, 8_000)
        except Exception:
            # The tray can go away under the app (a session restart).
            logger.debug("Tray showMessage failed", exc_info=True)

    @_dbus_slot
    def _on_token(self, message) -> None:
        # Wayland lets a window come forward only with a token from the
        # action that asked for it; Qt reads it from here when activating.
        arguments = message.arguments()
        if len(arguments) >= 2 and arguments[0] == self._last_id and arguments[1]:
            os.environ["XDG_ACTIVATION_TOKEN"] = str(arguments[1])

    @_dbus_slot
    def _on_action(self, message) -> None:
        arguments = message.arguments()
        # Every app hears every notification's clicks: only ours counts.
        if arguments and self._last_id and arguments[0] == self._last_id:
            self._last_id = 0
            self.close()
            self.activated.emit()
