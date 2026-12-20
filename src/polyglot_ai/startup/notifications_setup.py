"""Wires the :class:`Notifier` to the UI layer.

This module is the seam between the pure-Python notification policy
in ``core/notifications.py`` and the Qt-bound delivery surface
(toast widget + system tray). Keeping the seam in its own file means
the ``Notifier`` itself stays unit-testable without Qt fixtures and
the wiring can be skipped on platforms or test runs that don't load
a window.

The single entry point is :func:`install_notifications`. It's called
once from ``app.py`` after the main window exists and before the
Qt event loop starts.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon

from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.notifications import Notification, Notifier
from polyglot_ai.core.settings import SettingsManager
from polyglot_ai.ui.desktop_notify import DesktopNotifier, session_bus
from polyglot_ai.ui.widgets.toast import ToastManager

if TYPE_CHECKING:  # pragma: no cover
    from polyglot_ai.ui.main_window import MainWindow

logger = logging.getLogger(__name__)


def install_notifications(
    window: "MainWindow", event_bus: EventBus, settings: SettingsManager
) -> Notifier:
    """Attach a Notifier + delivery surface to ``window``.

    Returns the constructed :class:`Notifier` so callers (mostly the
    app bootstrap, occasionally a test harness) can prod it directly.
    The notifier is also stashed on ``window._notifier`` so panels
    can reach it later if they want to fire ad-hoc notifications
    without re-resolving the dependency graph.
    """
    notifier = Notifier(event_bus, settings)
    toast_manager = ToastManager(window)

    # Try to instantiate a system-tray icon. Many Linux desktop
    # environments support it (KDE, GNOME, XFCE, Cinnamon), but a
    # headless display or a minimal WM may not — ``isSystemTrayAvailable``
    # is the official check. We treat tray as a strict enhancement;
    # toasts always work as long as Qt is up.
    tray: QSystemTrayIcon | None = None
    if QSystemTrayIcon.isSystemTrayAvailable():
        try:
            tray = QSystemTrayIcon(window)
            # Reuse the main window icon so the tray entry has a
            # consistent identity. windowIcon() returns an empty icon
            # when none is set, which the tray quietly accepts.
            icon = window.windowIcon()
            if not icon.isNull():
                tray.setIcon(icon)
            else:
                # Fall back to a generic Qt-supplied icon so the tray
                # entry is at least visible. Using a missing icon on
                # GNOME hides the tray item entirely.
                tray.setIcon(QIcon.fromTheme("dialog-information"))
            tray.setToolTip("Polyglot AI")
            tray.show()
            _maybe_warn_gnome_wayland_tray()
        except Exception:
            logger.exception("System tray init failed — falling back to toasts only")
            tray = None

    # Outside the window: the desktop's own notifications where there
    # are any (no tray needed, which GNOME doesn't have), else the tray.
    desktop = DesktopNotifier(window, tray=tray, bus=session_bus())

    def deliver(notification: Notification) -> None:
        # The toast is always shown; it costs nothing and gives the
        # user a record they can scroll back to. The notification
        # outside the window fires only when the policy asked for it
        # (the user is away, an error, and so on).
        toast_manager.show(notification)
        if notification.prefer_os:
            desktop.show(
                notification.title, notification.body, notification.action, notification.review
            )
            # The taskbar entry asks for attention too, until the
            # window is looked at.
            QApplication.alert(window, 0)

    def bring_forward() -> None:
        if window.isMinimized():
            window.showNormal()
        window.show()
        window.raise_()
        window.activateWindow()

    def app_state_changed(state) -> None:
        if state == Qt.ApplicationState.ApplicationActive:
            desktop.close()  # back in the app: nothing left to point at

    desktop.activated.connect(bring_forward)
    app = QApplication.instance()
    if app is not None:
        app.applicationStateChanged.connect(app_state_changed)

    notifier.set_delivery(deliver)
    # Any of the app's windows counts (Settings, a dialog): someone in
    # one of them is in the app, and sees its toasts.
    notifier.set_window_focused_check(lambda: QApplication.activeWindow() is not None)
    notifier.set_busy_check(lambda: _chat_busy(window))
    notifier.start()

    # Stash on the window for panels that want to fire ad-hoc
    # notifications. Names prefixed with ``_`` to keep typed-attribute
    # surface clean — there's no MainWindow.notifier slot.
    window._notifier = notifier  # type: ignore[attr-defined]
    window._toast_manager = toast_manager  # type: ignore[attr-defined]
    window._desktop_notifier = desktop  # type: ignore[attr-defined]
    if tray is not None:
        window._tray = tray  # type: ignore[attr-defined]

    return notifier


def _chat_busy(window) -> bool:
    """True while the chat is in the middle of a turn (an agent run, a loop)."""
    chat = getattr(window, "_chat_panel", None)
    return bool(
        chat is not None
        and (getattr(chat, "_streaming", False) or getattr(chat, "_workflow_running", False))
    )


def _maybe_warn_gnome_wayland_tray() -> None:
    """Log an actionable hint when the tray is likely invisible.

    On GNOME-Wayland, ``QSystemTrayIcon.isSystemTrayAvailable()``
    returns True but the icon often vanishes into the void because
    GNOME Shell doesn't render Status Notifier Items by default.
    The user sees nothing, no error, no log — they just assume the
    tray feature is broken. The fix on their side is to install
    the AppIndicator extension; surfacing that here costs us a
    five-line probe and saves a support ticket.

    Heuristic only: any GNOME-Wayland session triggers the hint,
    even if the user does have AppIndicator installed (in which
    case the hint is harmless noise in the log). Probing for the
    extension via D-Bus would be more accurate but the API surface
    is brittle and varies by GNOME Shell version — not worth it
    for a debug-friendly hint.
    """
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "")
    session = os.environ.get("XDG_SESSION_TYPE", "")
    if "GNOME" not in desktop.upper() or session.lower() != "wayland":
        return
    logger.info(
        "Tray icon may not be visible on GNOME-Wayland without the "
        "AppIndicator extension. Install it with: "
        "sudo apt install gnome-shell-extension-appindicator "
        "(or the equivalent for your distro), enable it in the "
        "Extensions app, and log out / back in."
    )
