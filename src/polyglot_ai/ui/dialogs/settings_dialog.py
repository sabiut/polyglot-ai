"""Settings dialog — modern sidebar navigation with MCP marketplace."""

from __future__ import annotations

import asyncio
import logging
import math

from PyQt6.QtCore import QEvent, QRect, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QTextOption
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QPlainTextEdit,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.core.keyring_store import KeyringStore
from polyglot_ai.core.settings import SettingsManager
from polyglot_ai.ui import theme_colors as tc
from polyglot_ai.ui.dialogs.mcp_config_dialog import MCPConfigDialog
from polyglot_ai.ui.panels import nav_icons

logger = logging.getLogger(__name__)

PROVIDERS = [
    {
        "name": "openai",
        "display": "OpenAI",
        "placeholder": "sk-...",
        "url": "platform.openai.com/api-keys",
    },
    {
        "name": "anthropic",
        "display": "Anthropic",
        "placeholder": "sk-ant-...",
        "url": "platform.claude.com/settings/keys",
    },
    {
        "name": "google",
        "display": "Google (Gemini)",
        "placeholder": "AIza...",
        "url": "aistudio.google.com/apikey",
    },
    {
        "name": "deepseek",
        "display": "DeepSeek",
        "placeholder": "sk-...",
        "url": "platform.deepseek.com/api_keys",
    },
]

# ── Shared Styles ────────────────────────────────────────────────
_CARD_STYLE = (
    f"QGroupBox {{"
    f"  background-color: {tc.get('bg_card')};"
    f"  border: 1px solid {tc.get('border_card')};"
    f"  border-radius: {tc.RADIUS_MD}px;"
    f"  margin-top: 6px;"
    f"  padding: 16px 14px 12px 14px;"
    f"  font-weight: bold;"
    f"  color: {tc.get('text_heading')};"
    f"}}"
    f"QGroupBox::title {{"
    f"  subcontrol-origin: margin;"
    f"  left: 14px;"
    f"  padding: 0 6px;"
    f"}}"
    # Text sits on the card, not on a strip of the page colour behind it.
    f"QGroupBox QLabel {{ background: transparent; }}"
)
_BTN_PRIMARY = (
    f"QPushButton {{"
    f"  background-color: {tc.get('accent_primary')}; color: {tc.get('text_on_accent')}; font-weight: 600;"
    f"  padding: 7px 18px; border: none; border-radius: {tc.RADIUS_MD}px; font-size: {tc.FONT_MD}px;"
    f"}}"
    f"QPushButton:hover {{ background-color: {tc.get('accent_primary_hover')}; }}"
    f"QPushButton:pressed {{ background-color: {tc.get('accent_primary_pressed')}; }}"
    f"QPushButton:disabled {{ background-color: {tc.get('bg_hover')}; color: {tc.get('text_muted')}; }}"
)
_BTN_SUCCESS = (
    f"QPushButton {{"
    f"  background-color: {tc.get('accent_success')}; color: {tc.get('text_on_accent')}; font-weight: 600;"
    f"  padding: 7px 18px; border: none; border-radius: {tc.RADIUS_MD}px; font-size: {tc.FONT_MD}px;"
    f"}}"
    f"QPushButton:hover {{ background-color: {tc.get('accent_success_hover')}; }}"
)
_BTN_DANGER = (
    f"QPushButton {{"
    f"  background-color: {tc.get('accent_danger')}; color: {tc.get('text_on_accent')}; font-weight: 600;"
    f"  padding: 7px 18px; border: none; border-radius: {tc.RADIUS_MD}px; font-size: {tc.FONT_MD}px;"
    f"}}"
    f"QPushButton:hover {{ background-color: {tc.get('accent_danger_hover')}; }}"
)
_BTN_OUTLINE = (
    f"QPushButton {{"
    f"  background-color: transparent; color: {tc.get('text_secondary')}; font-size: {tc.FONT_SM}px;"
    f"  padding: 5px 12px; border: 1px solid {tc.get('border_input')}; border-radius: 5px;"
    f"}}"
    f"QPushButton:hover {{ background-color: {tc.get('border_secondary')}; color: {tc.get('text_heading')}; }}"
)
_INPUT_STYLE = (
    f"QLineEdit {{"
    f"  background-color: {tc.get('bg_base')}; color: {tc.get('text_primary')}; border: 1px solid {tc.get('border_card')};"
    f"  border-radius: 5px; padding: 6px 10px; font-size: {tc.FONT_BASE}px;"
    f"}}"
    f"QLineEdit:focus {{ border-color: {tc.get('accent_primary')}; }}"
)
_CHECKBOX_STYLE = (
    f"QCheckBox {{ color: {tc.get('text_primary')}; font-size: {tc.FONT_BASE}px; }}"
    f"QCheckBox::indicator {{ width: 14px; height: 14px; }}"
)
_SECTION_TITLE = f"font-size: {tc.FONT_XL}px; font-weight: bold; color: {tc.get('text_heading')}; margin-bottom: 2px;"
_SECTION_DESC = f"font-size: {tc.FONT_MD}px; color: {tc.get('text_tertiary')}; margin-bottom: 12px;"


class _StatusText(QTextEdit):
    """Selectable plain text that wraps long addresses without changing the copied text."""

    def __init__(self, text: str = "") -> None:
        super().__init__()
        self.setReadOnly(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFrameShape(QTextEdit.Shape.NoFrame)
        self.viewport().setAutoFillBackground(False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.document().setDocumentMargin(0)
        self.document().documentLayout().documentSizeChanged.connect(self._fit_height)
        self.setText(text)

    def setStyleSheet(self, style: str) -> None:  # noqa: N802
        # Override the global input-field theme, including after a status colour change.
        super().setStyleSheet("background: transparent; border: none; padding: 0; " + style)

    def _fit_height(self, size):
        self.setFixedHeight(math.ceil(size.height()))

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(64, self.fontMetrics().height())

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(120, self.fontMetrics().height())

    def setText(self, text: str) -> None:  # noqa: N802
        self.setPlainText(text)

    def text(self) -> str:
        return self.toPlainText()

    def wheelEvent(self, event):  # noqa: N802
        event.ignore()  # scroll the settings page


class _PageScroll(QScrollArea):
    """Reserve the page's natural width when there is room on screen."""

    def setWidget(self, widget: QWidget) -> None:  # noqa: N802 - Qt name
        super().setWidget(widget)
        widget.installEventFilter(self)

    def eventFilter(self, watched, event):  # noqa: N802 - Qt name
        if watched is self.widget() and event.type() == QEvent.Type.LayoutRequest:
            self.updateGeometry()  # the page's needs changed: so do ours
        return super().eventFilter(watched, event)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt name
        hint = super().minimumSizeHint()
        page = self.widget()
        if page is None:
            return hint
        needed = (
            page.minimumSizeHint().expandedTo(page.minimumSize()).width()
            + self.verticalScrollBar().sizeHint().width()
            + 2 * self.frameWidth()
        )
        return QSize(max(hint.width(), needed), hint.height())


def _scrolling(page: QWidget) -> QWidget:
    """``page`` in a scroll area, unless it is one already.

    A page taller than the dialog isn't scrolled by Qt but squeezed:
    every field is drawn shorter than its text, which is how the AI
    page's fields came to be cut in half once it outgrew 640 pixels.
    """
    if isinstance(page, QScrollArea):
        return page
    scroll = _PageScroll()
    scroll.setWidgetResizable(True)
    scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")
    scroll.setWidget(page)
    return scroll


# How a ``ProviderHealth.state`` is shown: (mark, theme colour).
_HEALTH_MARKS = {
    "ok": ("✓", "accent_success_muted"),
    "warning": ("⚠", "accent_warning"),
    "error": ("✗", "accent_error"),
}


class SettingsDialog(QDialog):
    """Application settings dialog with sidebar navigation."""

    #: The smallest the dialog gets, unless a page needs more width.
    SMALLEST = (700, 540)

    def event(self, event):  # noqa: N802 - Qt name
        if event.type() == QEvent.Type.LayoutRequest:
            self._fit_widest_page()
        return super().event(event)

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        handle = self.windowHandle()
        if handle is not None and handle is not self._tracked_window:
            self._tracked_window = handle
            handle.screenChanged.connect(self._track_screen)
        self._track_screen(self.screen())

    def _track_screen(self, screen):
        if screen is not self._tracked_screen:
            if self._tracked_screen is not None:
                self._tracked_screen.availableGeometryChanged.disconnect(self._fit_widest_page)
            self._tracked_screen = screen
            if screen is not None:
                screen.availableGeometryChanged.connect(self._fit_widest_page)
        self._fit_widest_page()

    def _available_geometry(self) -> QRect:
        return (self._tracked_screen or self.screen()).availableGeometry()

    def _fit_widest_page(self) -> None:
        """Fit the widest page up to the screen edge, then let the page scroll."""
        layout = self.layout()
        if layout is None:
            return
        area = self._available_geometry()
        frame = max(0, self.frameGeometry().width() - self.width())
        limit = max(1, area.width() - frame)
        needed = max(self.SMALLEST[0], layout.totalMinimumSize().width())
        minimum = min(needed, limit)
        if self.minimumWidth() != minimum:
            self.setMinimumWidth(minimum)
        if self.maximumWidth() != limit:
            self.setMaximumWidth(limit)
        # A late layout change can grow a centred window past the right edge.
        if self.isVisible():
            rect = self.frameGeometry()
            left = max(area.left(), min(rect.left(), area.right() + 1 - rect.width()))
            if left != rect.left():
                self.move(left, rect.top())

    oauth_status_changed = pyqtSignal(str, str)
    claude_oauth_status_changed = pyqtSignal(str, str)
    gemini_oauth_status_changed = pyqtSignal(str, str)
    gemini_status_found = pyqtSignal(int)
    # Which Google account Antigravity is signed in as (generation, address).
    gemini_account_found = pyqtSignal(int, str)
    # Each worker hands its result back to the same sign-in attempt.
    gemini_step_finished = pyqtSignal(int, object, object)
    # A sign-in just succeeded (emitted from the sign-in thread, with
    # the provider's name): time to check that chat really works.
    subscription_signed_in = pyqtSignal(str)
    # A sign-in attempt is over, whichever way it went (provider name).
    sign_in_finished = pyqtSignal(str)

    def __init__(
        self,
        settings: SettingsManager,
        keyring_store: KeyringStore,
        parent: QWidget | None = None,
        *,
        project_root=None,
    ) -> None:
        super().__init__(parent)
        from polyglot_ai.core.notifications import command_settings_key

        if project_root is None:
            project_root = getattr(getattr(parent, "file_explorer", None), "project_root", None)
        self._commands_key = command_settings_key(project_root)
        self._commands_project = str(project_root) if self._commands_key else ""
        self._settings = settings
        self._keyring = keyring_store
        self._save_task: asyncio.Task | None = None
        self._mcp_client = None  # Set externally if available
        self._provider_manager = None  # Set externally if available
        self._status_rows: dict[str, dict] = {}
        self._mcp_viewport = None
        self._tracked_window = None
        self._tracked_screen = None

        self.setWindowTitle("Settings")
        self.setMinimumSize(*self.SMALLEST)
        self.resize(860, 640)
        self.setStyleSheet(f"QDialog {{ background-color: {tc.get('bg_base')}; }}")

        self.oauth_status_changed.connect(self._set_openai_oauth_status)
        self.claude_oauth_status_changed.connect(self._set_claude_oauth_status)
        self.gemini_oauth_status_changed.connect(self._set_gemini_oauth_status)
        self.subscription_signed_in.connect(self._verify_subscription)
        self.sign_in_finished.connect(self._end_sign_in)
        # Providers with a sign-in under way: installing, in the browser,
        # or being checked. Their button stays off until it is over.
        self._signing_in: set[str] = set()
        self._gemini_generation = 0
        self.gemini_status_found.connect(self._apply_initial_gemini_status)
        self.gemini_account_found.connect(self._on_gemini_account_found)
        self.gemini_step_finished.connect(self._finish_gemini_step)
        self.finished.connect(self._cancel_gemini_steps)
        # The address the card shows, and the status line last set.
        self._gemini_account_name = ""
        self._gemini_status = ("", tc.get("text_tertiary"))

        # Main layout: sidebar | content
        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # ── Sidebar ──
        sidebar = QWidget()
        sidebar.setFixedWidth(190)
        sidebar.setStyleSheet(
            f"background-color: {tc.get('bg_surface')}; border-right: 1px solid {tc.get('border_secondary')};"
        )
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(0, 12, 0, 12)
        sidebar_layout.setSpacing(0)

        # App title in sidebar
        title = QLabel("Settings")
        title.setStyleSheet(
            f"font-size: {tc.FONT_BASE}px; font-weight: bold; color: {tc.get('text_tertiary')}; "
            f"padding: 8px 16px 12px 16px;"
        )
        sidebar_layout.addWidget(title)

        # Nav items
        self._nav_list = QListWidget()
        self._nav_list.setStyleSheet(
            f"QListWidget {{"
            f"  background: transparent; border: none; outline: none;"
            f"  font-size: {tc.FONT_BASE}px;"
            f"}}"
            f"QListWidget::item {{"
            f"  color: {tc.get('text_primary')}; padding: 10px 16px; border: none;"
            f"  border-left: 3px solid transparent;"
            f"}}"
            f"QListWidget::item:selected {{"
            f"  color: {tc.get('text_on_accent')}; background-color: {tc.get('bg_surface_overlay')};"
            f"  border-left: 3px solid {tc.get('accent_primary')};"
            f"}}"
            f"QListWidget::item:hover:!selected {{"
            f"  background-color: {tc.get('bg_hover_subtle')}; color: {tc.get('text_heading')};"
            f"}}"
        )
        self._nav_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        sections = [
            ("Accounts", nav_icons.make_accounts_icon()),
            ("Editor", nav_icons.make_editor_icon()),
            ("Panels", nav_icons.make_panels_icon()),
            ("AI", nav_icons.make_ai_icon()),
            ("Terminal", nav_icons.make_terminal_icon()),
            ("MCP Servers", nav_icons.make_mcp_icon()),
        ]
        for label, icon in sections:
            item = QListWidgetItem(icon, label)
            item.setSizeHint(item.sizeHint().__class__(190, 40))
            self._nav_list.addItem(item)

        self._nav_list.setCurrentRow(0)
        self._nav_list.currentRowChanged.connect(self._switch_section)
        sidebar_layout.addWidget(self._nav_list)
        sidebar_layout.addStretch()

        # Version label
        from polyglot_ai.constants import APP_VERSION

        ver = QLabel(f"v{APP_VERSION}")
        ver.setStyleSheet(
            f"color: {tc.get('border_input')}; font-size: {tc.FONT_XS}px; padding: 8px 16px;"
        )
        sidebar_layout.addWidget(ver)

        main_layout.addWidget(sidebar)

        # ── Content area ──
        content_area = QWidget()
        content_area.setStyleSheet(f"background-color: {tc.get('bg_base')};")
        content_layout = QVBoxLayout(content_area)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)

        # Stacked widget for sections
        self._stack = QStackedWidget()
        for page in (
            self._create_accounts_section(),
            self._create_editor_section(),
            self._create_panels_section(),
            self._create_ai_section(),
            self._create_terminal_section(),
            self._create_mcp_section(),
        ):
            self._stack.addWidget(_scrolling(page))
            for field in page.findChildren((QSpinBox, QComboBox)):
                # WheelFocus would give focus to the field on the first scroll.
                field.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
                field.installEventFilter(self)
        content_layout.addWidget(self._stack)

        # Bottom buttons
        btn_bar = QWidget()
        btn_bar.setStyleSheet(
            f"background-color: {tc.get('bg_surface')}; border-top: 1px solid {tc.get('border_secondary')};"
        )
        btn_layout = QHBoxLayout(btn_bar)
        btn_layout.setContentsMargins(16, 10, 16, 10)
        btn_layout.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setStyleSheet(_BTN_OUTLINE)
        cancel_btn.clicked.connect(self.reject)
        btn_layout.addWidget(cancel_btn)

        save_btn = QPushButton("Save Changes")
        save_btn.setStyleSheet(_BTN_PRIMARY)
        save_btn.clicked.connect(self._save_and_close)
        self._save_btn = save_btn
        btn_layout.addWidget(save_btn)

        content_layout.addWidget(btn_bar)
        main_layout.addWidget(content_area)

    def set_mcp_client(self, mcp_client) -> None:
        self._mcp_client = mcp_client
        self._refresh_mcp_cards()

    def set_provider_manager(self, provider_manager) -> None:
        """Give the dialog the live providers, for the Connection Status card."""
        self._provider_manager = provider_manager
        self._rebuild_status_rows()

    def _switch_section(self, index: int) -> None:
        self._stack.setCurrentIndex(index)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Wheel and isinstance(watched, (QComboBox, QSpinBox)):
            if not watched.hasFocus():
                # Forward rather than dropping the wheel delta when the pointer
                # crosses a field. Keep native wheel handling after click or Tab.
                viewport = self._stack.currentWidget().viewport()
                QApplication.sendEvent(viewport, event)
                return True
        elif event.type() == QEvent.Type.Resize and watched is self._mcp_viewport:
            self._fit_server_cards(event.size().width())
        return super().eventFilter(watched, event)

    # ── Section: Accounts ────────────────────────────────────────

    def _create_accounts_section(self) -> QWidget:
        scroll = _PageScroll()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")

        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(8)

        # Header
        h = QLabel("Accounts & API Keys")
        h.setStyleSheet(_SECTION_TITLE)
        layout.addWidget(h)
        d = QLabel("Sign in with your subscription or add API keys for pay-as-you-go access.")
        d.setStyleSheet(_SECTION_DESC)
        d.setWordWrap(True)
        layout.addWidget(d)

        layout.addWidget(self._create_status_card())

        # ── OAuth card ──
        oauth_card = QGroupBox("Subscription Sign-In")
        oauth_card.setStyleSheet(_CARD_STYLE)
        oauth_layout = QVBoxLayout(oauth_card)
        oauth_layout.setSpacing(8)

        row = QHBoxLayout()
        self._openai_oauth_btn = QPushButton("Sign in with ChatGPT")
        self._openai_oauth_btn.setStyleSheet(_BTN_SUCCESS)
        self._openai_oauth_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._openai_oauth_btn.setToolTip("Opens a terminal — requires Node.js")
        self._openai_oauth_btn.clicked.connect(self._login_openai_oauth)
        row.addWidget(self._openai_oauth_btn)

        self._openai_oauth_status = _StatusText()
        self._openai_oauth_status.setStyleSheet(
            f"font-size: {tc.FONT_MD}px; color: {tc.get('text_tertiary')};"
        )
        row.addWidget(self._openai_oauth_status, stretch=1)

        logout_btn = QPushButton("Sign Out")
        logout_btn.setStyleSheet(_BTN_OUTLINE)
        logout_btn.clicked.connect(self._logout_openai_oauth)
        row.addWidget(logout_btn)
        oauth_layout.addLayout(row)

        # Check current status
        from polyglot_ai.core.ai.openai_oauth import OpenAIOAuthClient
        from polyglot_ai.core.bridge import EventBus

        _check = OpenAIOAuthClient(EventBus())
        if _check.is_authenticated:
            self._set_openai_oauth_status("Signed in ✓", tc.get("accent_success_muted"))
        del _check

        note = QLabel("Works with ChatGPT Plus, Pro, Business, and Enterprise plans.")
        note.setStyleSheet(f"font-size: {tc.FONT_SM}px; color: {tc.get('text_tertiary')};")
        note.setWordWrap(True)
        oauth_layout.addWidget(note)
        layout.addWidget(oauth_card)

        # ── Claude OAuth card ──
        claude_card = QGroupBox("Claude Subscription")
        claude_card.setStyleSheet(_CARD_STYLE)
        claude_layout_inner = QVBoxLayout(claude_card)
        claude_layout_inner.setSpacing(8)

        claude_row = QHBoxLayout()
        self._claude_oauth_btn = QPushButton("Sign in with Claude")
        self._claude_oauth_btn.setStyleSheet(
            f"QPushButton {{ background: {tc.get('accent_claude')}; color: {tc.get('text_on_accent')}; font-size: {tc.FONT_BASE}px; "
            f"font-weight: 600; border: none; border-radius: {tc.RADIUS_MD}px; padding: 6px 16px; }}"
            f"QPushButton:hover {{ background: {tc.get('accent_claude_hover')}; }}"
        )
        self._claude_oauth_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._claude_oauth_btn.setToolTip("Connect Claude Code to chat on your Claude plan")
        self._claude_oauth_btn.clicked.connect(self._login_claude_oauth)
        claude_row.addWidget(self._claude_oauth_btn)

        self._claude_oauth_status = _StatusText()
        self._claude_oauth_status.setStyleSheet(
            f"font-size: {tc.FONT_MD}px; color: {tc.get('text_tertiary')};"
        )
        claude_row.addWidget(self._claude_oauth_status, stretch=1)

        claude_logout_btn = QPushButton("Disconnect")
        claude_logout_btn.setStyleSheet(_BTN_OUTLINE)
        claude_logout_btn.clicked.connect(self._logout_claude_oauth)
        claude_row.addWidget(claude_logout_btn)
        claude_layout_inner.addLayout(claude_row)

        # Claude's sign-in state comes from running the Claude Code CLI,
        # so it is looked up on a worker thread and filled in when it
        # arrives; the dialog opens without waiting for it.
        self._check_claude_status_in_background()

        claude_note = QLabel(
            "Chat, Plan, Agent and web search through Claude Code. "
            "For images, use an Anthropic API key."
        )
        claude_note.setStyleSheet(f"font-size: {tc.FONT_SM}px; color: {tc.get('text_tertiary')};")
        claude_note.setWordWrap(True)
        claude_layout_inner.addWidget(claude_note)
        layout.addWidget(claude_card)

        # ── Google account (Gemini) card ──
        gemini_card = QGroupBox("Google Account (Gemini)")
        gemini_card.setStyleSheet(_CARD_STYLE)
        gemini_inner = QVBoxLayout(gemini_card)
        gemini_inner.setSpacing(8)

        gemini_row = QHBoxLayout()
        self._gemini_oauth_btn = QPushButton("Sign in with Google")
        self._gemini_oauth_btn.setStyleSheet(
            f"QPushButton {{ background: {tc.get('accent_primary')}; color: {tc.get('text_on_accent')}; font-size: {tc.FONT_BASE}px; "
            f"font-weight: 600; border: none; border-radius: {tc.RADIUS_MD}px; padding: 6px 16px; }}"
            f"QPushButton:hover {{ background: {tc.get('accent_primary_hover')}; }}"
        )
        self._gemini_oauth_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gemini_oauth_btn.setToolTip(
            "Connect Google's Antigravity CLI (agy) for Gemini on your Google account"
        )
        self._gemini_oauth_btn.clicked.connect(self._login_gemini_oauth)
        gemini_row.addWidget(self._gemini_oauth_btn)

        self._gemini_oauth_status = _StatusText()
        self._gemini_oauth_status.setStyleSheet(
            f"font-size: {tc.FONT_MD}px; color: {tc.get('text_tertiary')};"
        )
        gemini_row.addWidget(self._gemini_oauth_status, stretch=1)

        # Nothing to disconnect until a sign-in is found.
        self._gemini_logout_btn = QPushButton("Disconnect")
        self._gemini_logout_btn.setStyleSheet(
            _BTN_OUTLINE + f"QPushButton:disabled {{ color: {tc.get('text_disabled')}; "
            f"border-color: {tc.get('border_secondary')}; }}"
        )
        self._gemini_logout_btn.clicked.connect(self._logout_gemini_oauth)
        self._gemini_logout_btn.setEnabled(False)
        gemini_row.addWidget(self._gemini_logout_btn)
        gemini_inner.addLayout(gemini_row)

        # Which account it is, and the way to another one. Disconnect
        # alone can't do that: Antigravity stays signed in, and signing
        # in again finds the same account without opening the browser.
        self._gemini_account = _StatusText()
        self._gemini_account.setStyleSheet(
            f"font-size: {tc.FONT_SM}px; color: {tc.get('text_secondary')};"
        )
        self._gemini_account.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        # Give the address the full row so it fits beside no other controls.
        self._gemini_account.hide()
        gemini_inner.addWidget(self._gemini_account)
        self._gemini_switch_btn = QPushButton("Use a different account…")
        self._gemini_switch_btn.setStyleSheet(
            _BTN_OUTLINE + f"QPushButton:disabled {{ color: {tc.get('text_disabled')}; "
            f"border-color: {tc.get('border_secondary')}; }}"
        )
        self._gemini_switch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gemini_switch_btn.setToolTip(
            "Sign this Google account out of Antigravity, then choose\n"
            "another account in your browser"
        )
        self._gemini_switch_btn.clicked.connect(self._switch_gemini_account)
        self._gemini_switch_btn.setEnabled(False)
        gemini_inner.addWidget(self._gemini_switch_btn, alignment=Qt.AlignmentFlag.AlignRight)

        # Shown only when the CLI is missing: the command to install it,
        # on a line of its own so it can be selected and copied.
        self._gemini_install_hint = QLabel("")
        self._gemini_install_hint.setWordWrap(True)
        self._gemini_install_hint.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self._gemini_install_hint.setStyleSheet(
            f"font-family: monospace; font-size: {tc.FONT_SM}px; color: {tc.get('text_primary')};"
        )
        self._gemini_install_hint.hide()
        gemini_inner.addWidget(self._gemini_install_hint)

        # Like Claude's, this state comes from running a CLI: looked up
        # on a worker thread, filled in when it arrives.
        self._check_gemini_status_in_background()

        gemini_note = QLabel(
            "Chat, Plan, Agent and web search on your Google account's Gemini plan (free, Plus, "
            "Pro or Ultra), through Google's Antigravity CLI. For images, use a Google API key."
        )
        gemini_note.setStyleSheet(f"font-size: {tc.FONT_SM}px; color: {tc.get('text_tertiary')};")
        gemini_note.setWordWrap(True)
        gemini_inner.addWidget(gemini_note)
        layout.addWidget(gemini_card)

        # ── API Keys card ──
        api_card = QGroupBox("API Keys (Pay-as-you-go)")
        api_card.setStyleSheet(_CARD_STYLE)
        api_layout = QVBoxLayout(api_card)
        api_layout.setSpacing(10)

        self._api_inputs: dict[str, QLineEdit] = {}
        self._test_labels: dict[str, _StatusText] = {}

        for provider in PROVIDERS:
            row = QHBoxLayout()
            row.setSpacing(8)

            # Status dot
            has_key = bool(self._keyring.get_key(provider["name"]))
            dot = QLabel("●")
            dot.setFixedWidth(14)
            dot.setStyleSheet(
                f"color: {tc.get('accent_success_muted') if has_key else tc.get('border_input')}; font-size: {tc.FONT_LG}px;"
            )
            row.addWidget(dot)

            # Provider name
            name_lbl = QLabel(provider["display"])
            name_lbl.setFixedWidth(100)
            name_lbl.setStyleSheet(
                f"font-weight: bold; font-size: {tc.FONT_BASE}px; color: {tc.get('text_heading')};"
            )
            row.addWidget(name_lbl)

            # Key input
            key_input = QLineEdit()
            key_input.setEchoMode(QLineEdit.EchoMode.Password)
            key_input.setPlaceholderText(provider["placeholder"])
            key_input.setStyleSheet(_INPUT_STYLE)
            existing = self._keyring.get_key(provider["name"])
            if existing:
                key_input.setText(existing)
            self._api_inputs[provider["name"]] = key_input
            row.addWidget(key_input, stretch=1)

            # "Get key" button — opens the provider's dashboard URL in
            # the user's default browser. The actual API key still has
            # to be pasted into the field on the left; this is just a
            # discovery/convenience shortcut. We expose it for every
            # provider that has a ``url`` entry in ``PROVIDERS`` so the
            # dashboard for OpenAI / Anthropic / Google / DeepSeek is
            # one click away regardless of which one the user picks.
            url_path = provider.get("url", "")
            if url_path:
                full_url = url_path if url_path.startswith("http") else f"https://{url_path}"
                get_key_btn = QPushButton("Get key")
                get_key_btn.setFixedWidth(70)
                get_key_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                get_key_btn.setToolTip(f"Open {url_path} in your browser")
                get_key_btn.setStyleSheet(
                    f"QPushButton {{ background: transparent; color: {tc.get('accent_primary')}; "
                    f"  border: 1px solid {tc.get('border_input')}; "
                    f"  border-radius: {tc.RADIUS_SM}px; padding: 5px; "
                    f"  font-size: {tc.FONT_SM}px; }}"
                    f"QPushButton:hover {{ background: {tc.get('bg_hover')}; "
                    f"  border-color: {tc.get('accent_primary')}; }}"
                )

                def _open_url(_=False, u=full_url):
                    from PyQt6.QtCore import QUrl
                    from PyQt6.QtGui import QDesktopServices

                    QDesktopServices.openUrl(QUrl(u))

                get_key_btn.clicked.connect(_open_url)
                row.addWidget(get_key_btn)

            # Test button
            test_btn = QPushButton("Test")
            test_btn.setFixedWidth(55)
            test_btn.setStyleSheet(
                f"QPushButton {{ background: {tc.get('border_secondary')}; color: {tc.get('text_primary')}; border: 1px solid {tc.get('border_input')};"
                f"  border-radius: {tc.RADIUS_SM}px; padding: 5px; font-size: {tc.FONT_SM}px; }}"
                f"QPushButton:hover {{ background: {tc.get('border_card')}; }}"
            )
            pname = provider["name"]
            test_btn.setToolTip(
                "Checks that the provider accepts this key and that a model answers.\n"
                "Sends one short test message. The key is not saved."
            )
            test_btn.clicked.connect(lambda checked, p=pname: self._test_provider(p))
            row.addWidget(test_btn)

            # Test result
            test_label = _StatusText()
            test_label.hide()
            test_label.setStyleSheet(
                f"font-size: {tc.FONT_SM}px; color: {tc.get('text_tertiary')};"
            )
            self._test_labels[provider["name"]] = test_label
            api_layout.addLayout(row)
            api_layout.addWidget(test_label)

        # backend_ok is False when keyring fell back to its fail/null
        # backend (no Secret Service / KWallet / pass on this system) —
        # keys typed here would silently vanish on the next launch, so
        # warn instead of making a false safety claim.
        if self._keyring.backend_ok:
            key_note = QLabel("Keys are stored securely in your system keyring.")
            note_colour = tc.get("text_muted")
        else:
            key_note = QLabel(
                "No usable system keyring found — API keys will NOT be saved "
                "between sessions. Install gnome-keyring or KWallet to fix this."
            )
            note_colour = tc.get("accent_warning")
        key_note.setWordWrap(True)
        key_note.setStyleSheet(f"font-size: {tc.FONT_SM}px; color: {note_colour}; margin-top: 4px;")
        api_layout.addWidget(key_note)
        layout.addWidget(api_card)

        layout.addStretch()
        scroll.setWidget(page)
        return scroll

    # ── Section: Editor ──────────────────────────────────────────

    def _create_editor_section(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)

        h = QLabel("Editor")
        h.setStyleSheet(_SECTION_TITLE)
        layout.addWidget(h)
        d = QLabel("Configure the built-in code editor.")
        d.setStyleSheet(_SECTION_DESC)
        layout.addWidget(d)

        card = QGroupBox()
        card.setStyleSheet(_CARD_STYLE)
        form = QFormLayout(card)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setSpacing(12)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self._font_family = QComboBox()
        self._font_family.addItems(["Monospace", "Courier New", "DejaVu Sans Mono", "Fira Code"])
        self._font_family.setCurrentText(self._settings.get("editor.font_family"))
        form.addRow("Font Family:", self._font_family)

        self._font_size = QSpinBox()
        self._font_size.setRange(8, 24)
        self._font_size.setValue(self._settings.get("editor.font_size"))
        form.addRow("Font Size:", self._font_size)

        self._tab_size = QSpinBox()
        self._tab_size.setRange(2, 8)
        self._tab_size.setValue(self._settings.get("editor.tab_size"))
        form.addRow("Tab Size:", self._tab_size)

        self._theme_combo = QComboBox()
        self._theme_combo.addItems(["dark", "light"])
        self._theme_combo.setCurrentText(self._settings.get("theme"))
        form.addRow("Theme:", self._theme_combo)

        self._word_wrap = QCheckBox()
        self._word_wrap.setStyleSheet(_CHECKBOX_STYLE)
        self._word_wrap.setChecked(bool(self._settings.get("editor.word_wrap")))
        self._word_wrap.setToolTip(
            "Wrap long lines at the window edge instead of scrolling horizontally"
        )
        form.addRow("Word Wrap:", self._word_wrap)

        self._show_line_numbers = QCheckBox()
        self._show_line_numbers.setStyleSheet(_CHECKBOX_STYLE)
        self._show_line_numbers.setChecked(bool(self._settings.get("editor.show_line_numbers")))
        self._show_line_numbers.setToolTip("Show the line-number margin in the editor")
        form.addRow("Line Numbers:", self._show_line_numbers)

        self._ai_completions = QCheckBox()
        self._ai_completions.setStyleSheet(_CHECKBOX_STYLE)
        self._ai_completions.setChecked(bool(self._settings.get("editor.ai_completions")))
        self._ai_completions.setToolTip(
            "Suggest inline AI completions while you type (requires a configured provider)"
        )
        form.addRow("Inline AI Completions:", self._ai_completions)

        layout.addWidget(card)

        note = QLabel("Editor changes apply to tabs opened after saving.")
        note.setStyleSheet(
            f"font-size: {tc.FONT_SM}px; color: {tc.get('text_muted')}; margin-top: 6px;"
        )
        note.setWordWrap(True)
        layout.addWidget(note)

        layout.addStretch()
        return page

    # ── Section: Panels ──────────────────────────────────────────

    def _create_panels_section(self) -> QWidget:
        from polyglot_ai.ui.widgets.activity_bar import HIDEABLE_PANELS

        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)

        h = QLabel("Panels")
        h.setStyleSheet(_SECTION_TITLE)
        layout.addWidget(h)
        d = QLabel(
            "Choose which tools appear in the activity bar. Hidden panels stay one "
            "step away in the View menu, their shortcut, and the command palette "
            "(Ctrl+Shift+P)."
        )
        d.setStyleSheet(_SECTION_DESC)
        d.setWordWrap(True)
        layout.addWidget(d)

        card = QGroupBox()
        card.setStyleSheet(_CARD_STYLE)
        form = QFormLayout(card)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        hidden = set(self._settings.get("ui.hidden_panels") or [])
        self._panel_checks: dict[str, QCheckBox] = {}
        for key, label, shortcut in HIDEABLE_PANELS:
            cb = QCheckBox()
            cb.setStyleSheet(_CHECKBOX_STYLE)
            cb.setChecked(key not in hidden)
            cb.setToolTip(f"Show {label} in the activity bar ({shortcut})")
            form.addRow(f"{label}:", cb)
            self._panel_checks[key] = cb

        layout.addWidget(card)

        note = QLabel("Explorer, Search and Source Control are always shown.")
        note.setStyleSheet(
            f"font-size: {tc.FONT_SM}px; color: {tc.get('text_muted')}; margin-top: 6px;"
        )
        layout.addWidget(note)
        layout.addStretch()
        return page

    def hidden_panels(self) -> list[str]:
        """Panel names the user has unticked, in bar order."""
        return [key for key, cb in self._panel_checks.items() if not cb.isChecked()]

    # ── Section: AI ──────────────────────────────────────────────

    def _create_ai_section(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)

        h = QLabel("AI Assistant")
        h.setStyleSheet(_SECTION_TITLE)
        layout.addWidget(h)
        d = QLabel("Configure default model, temperature, and system prompt.")
        d.setStyleSheet(_SECTION_DESC)
        layout.addWidget(d)

        card = QGroupBox()
        card.setStyleSheet(_CARD_STYLE)
        form = QFormLayout(card)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setSpacing(12)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self._default_model = QComboBox()
        self._default_model.setEditable(True)
        # Same list as the chat's model picker, so a model can't be in
        # one and missing from the other. Still editable: a model the
        # catalogue doesn't know yet can be typed in.
        from polyglot_ai.core.ai import model_catalog

        self._default_model.addItems([m.id for m in model_catalog.all_models()])
        self._default_model.setCurrentText(self._settings.get("ai.default_model"))
        form.addRow("Default Model:", self._default_model)

        self._temperature = QSpinBox()
        self._temperature.setRange(0, 20)
        self._temperature.setValue(int(self._settings.get("ai.temperature") * 10))
        self._temperature.setSuffix(" / 10")
        form.addRow("Temperature:", self._temperature)

        self._max_tokens = QSpinBox()
        self._max_tokens.setRange(256, 128000)
        self._max_tokens.setSingleStep(256)
        self._max_tokens.setValue(self._settings.get("ai.max_tokens"))
        form.addRow("Max Tokens:", self._max_tokens)

        self._max_tool_rounds = QSpinBox()
        self._max_tool_rounds.setRange(5, 500)
        self._max_tool_rounds.setSingleStep(5)
        try:
            self._max_tool_rounds.setValue(int(self._settings.get("ai.max_tool_rounds")))
        except (TypeError, ValueError):
            self._max_tool_rounds.setValue(50)
        self._max_tool_rounds.setSuffix(" rounds")
        self._max_tool_rounds.setToolTip(
            "How often a run's progress is checked. A round is the AI calling tools and "
            "reading the results. At each check a run that is still doing new work "
            "carries on by itself; one that mostly repeats earlier work pauses with a "
            "Continue button."
        )
        form.addRow("Check Progress Every:", self._max_tool_rounds)

        self._max_tool_rounds_total = QSpinBox()
        self._max_tool_rounds_total.setRange(10, 1000)
        self._max_tool_rounds_total.setSingleStep(10)
        self._max_tool_rounds_total.setSuffix(" rounds")
        try:
            self._max_tool_rounds_total.setValue(
                int(self._settings.get("ai.max_tool_rounds_total"))
            )
        except (TypeError, ValueError):
            self._max_tool_rounds_total.setValue(200)

        def clamp_checkpoint(ceiling):
            self._max_tool_rounds.setMaximum(min(500, ceiling))

        self._max_tool_rounds_total.valueChanged.connect(clamp_checkpoint)
        clamp_checkpoint(self._max_tool_rounds_total.value())
        self._max_tool_rounds_total.setToolTip(
            "The most tool rounds the AI may make for one message, however well it is "
            "going. It then pauses with a Continue button. Each round uses tokens."
        )
        form.addRow("Most Tool Rounds:", self._max_tool_rounds_total)

        self._task_limits = {}
        for name, label, maximum, step, default in (
            ("task_minutes", "Active minutes per task", 10080, 5, 0),
            ("task_tokens", "Input tokens per task", 1000000000, 10000, 0),
            ("task_retries", "Connection retries per task", 5, 1, 1),
        ):
            box = QSpinBox()
            box.setRange(0, maximum)
            box.setSingleStep(step)
            box.setSpecialValueText("Off")
            box.setToolTip(
                "Agent and review loop limits are checked between requests. "
                "Retries apply only before the model starts answering."
            )
            try:
                box.setValue(int(self._settings.get("ai." + name)))
            except (TypeError, ValueError, OverflowError):
                box.setValue(default)
            self._task_limits[name] = box
            form.addRow(label, box)

        self._completion_check = QCheckBox("Check the work before finishing (Agent mode)")
        self._completion_check.setChecked(self._settings.get("ai.completion_check") is not False)
        self._completion_check.setToolTip(
            "After an Agent run that used tools, the AI checks its work against your "
            "request and carries on if something you asked for is not done. Uses one "
            "more request per run."
        )
        form.addRow(self._completion_check)

        self._task_notes = QCheckBox("Keep task notes on long runs")
        self._task_notes.setChecked(self._settings.get("ai.task_notes") is not False)
        self._task_notes.setToolTip(
            "As a long run nears the model's input limit, the AI writes notes on the "
            "task (objective, constraints, what is done and what remains). They stand "
            "in for the earlier steps that have to be left out, and are saved with the "
            "conversation. Uses an extra request now and then on long runs."
        )
        form.addRow(self._task_notes)

        self._system_prompt = QTextEdit()
        self._system_prompt.setPlaceholderText("Additional system prompt instructions...")
        self._system_prompt.setFixedHeight(100)  # about five lines, on any page height
        self._system_prompt.setStyleSheet(
            f"background: {tc.get('bg_input_deep')}; color: {tc.get('text_primary')}; border: 1px solid {tc.get('border_card')}; "
            f"border-radius: 5px; padding: 6px; font-size: {tc.FONT_MD}px;"
        )
        self._system_prompt.setText(self._settings.get("ai.system_prompt") or "")
        form.addRow("System Prompt:", self._system_prompt)

        self._context_mode = QComboBox()
        for mode in ("Off", "Minimal", "Smart", "Deep"):
            self._context_mode.addItem(mode, mode.lower())
        mode = self._settings.get("ai.context_mode") or "smart"
        if self._settings.get("ai.auto_context") is False:
            mode = "off"
        self._context_mode.setCurrentText(mode.title())
        self._context_mode.setToolTip(
            "Off sends only conversation and explicit attachments. Minimal adds project details "
            "and the active file. Smart searches code. Deep adds imports, Git changes and local neural search (24 MB model download on first use)."
        )
        form.addRow("Project context:", self._context_mode)

        layout.addWidget(card)

        # ── Notifications ──
        notif_card = QGroupBox("Notifications")
        notif_card.setStyleSheet(_CARD_STYLE)
        notif_form = QFormLayout(notif_card)
        notif_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        notif_form.setSpacing(12)
        notif_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self._notifications_enabled = QCheckBox("Enable notifications")
        self._notifications_enabled.setStyleSheet(_CHECKBOX_STYLE)
        self._notifications_enabled.setChecked(bool(self._settings.get("notifications.enabled")))
        self._notifications_enabled.setToolTip(
            "Show desktop notifications when the app is in the background"
        )
        notif_form.addRow(self._notifications_enabled)

        self._notify_long_response_secs = QSpinBox()
        self._notify_long_response_secs.setRange(5, 600)
        self._notify_long_response_secs.setSuffix(" s")
        self._notify_long_response_secs.setValue(
            int(self._settings.get("notifications.ai_long_response_seconds"))
        )
        self._notify_long_response_secs.setToolTip(
            "AI responses that finish faster than this don't trigger a notification"
        )
        notif_form.addRow(
            "Notify when a response takes longer than:", self._notify_long_response_secs
        )

        self._approve_from_notification = QCheckBox("Allow commands from the notification")
        self._approve_from_notification.setStyleSheet(_CHECKBOX_STYLE)
        allow = self._settings.get("notifications.approve_from_notification")
        self._approve_from_notification.setChecked(allow is True)
        self._approve_from_notification.setToolTip(
            "On Linux, offer Allow for specific test commands such as make test "
            "in the project root. These commands may run project code and appear "
            "on the lock screen. Other approvals stay in the app."
        )
        notif_form.addRow(self._approve_from_notification)

        from polyglot_ai.core.notifications import clean_allowed_commands

        self._allowed_commands = QPlainTextEdit()
        self._allowed_commands.setPlaceholderText(
            "One command per line, exactly as the AI runs it, e.g.\n"
            "docker compose run --rm backend python manage.py test -v 2"
        )
        self._allowed_commands.setPlainText(
            "\n".join(clean_allowed_commands(self._settings.get(self._commands_key)))
            if self._commands_key
            else ""
        )
        self._allowed_commands.setFixedHeight(76)
        self._allowed_commands.setStyleSheet(
            f"background: {tc.get('bg_input_deep')}; color: {tc.get('text_primary')}; "
            f"border: 1px solid {tc.get('border_card')}; border-radius: 5px; padding: 4px; "
            f"font-size: {tc.FONT_MD}px; font-family: 'JetBrains Mono', 'Fira Code', monospace;"
        )
        self._allowed_commands.setToolTip(
            "Your own commands that may be allowed from the notification too, "
            "besides make test, pytest and the other built-in test commands. "
            "Each must match exactly, run in the project root: the same command "
            "with anything added or changed is approved in the app. They can run "
            "anything they are written to run, and are shown on the notification."
        )
        if self._commands_key:
            self._allowed_commands.setEnabled(self._approve_from_notification.isChecked())
            self._approve_from_notification.toggled.connect(self._allowed_commands.setEnabled)
            self._allowed_commands.setToolTip(
                self._commands_project + "\n" + self._allowed_commands.toolTip()
            )
        else:
            self._allowed_commands.setEnabled(False)
            self._allowed_commands.setPlaceholderText("Open a project to add commands.")
        notif_form.addRow("Also allow in this project:", self._allowed_commands)

        layout.addWidget(notif_card)
        layout.addStretch()
        return page

    # ── Section: Terminal ────────────────────────────────────────

    def _create_terminal_section(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)

        h = QLabel("Terminal")
        h.setStyleSheet(_SECTION_TITLE)
        layout.addWidget(h)
        d = QLabel("Configure the built-in terminal emulator.")
        d.setStyleSheet(_SECTION_DESC)
        layout.addWidget(d)

        card = QGroupBox()
        card.setStyleSheet(_CARD_STYLE)
        form = QFormLayout(card)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setSpacing(12)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self._shell_path = QLineEdit()
        self._shell_path.setText(self._settings.get("terminal.shell"))
        self._shell_path.setStyleSheet(_INPUT_STYLE)
        form.addRow("Shell:", self._shell_path)

        self._term_font_size = QSpinBox()
        self._term_font_size.setRange(8, 24)
        self._term_font_size.setValue(self._settings.get("terminal.font_size"))
        form.addRow("Font Size:", self._term_font_size)

        layout.addWidget(card)
        layout.addStretch()
        return page

    # ── Section: MCP Marketplace ─────────────────────────────────

    def _create_mcp_section(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")

        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(8)

        h = QLabel("MCP Servers")
        h.setStyleSheet(_SECTION_TITLE)
        layout.addWidget(h)
        d = QLabel("Extend the AI assistant with third-party tools via Model Context Protocol.")
        d.setStyleSheet(_SECTION_DESC)
        d.setWordWrap(True)
        layout.addWidget(d)

        # Server cards grid
        self._mcp_grid = QGridLayout()
        self._mcp_grid.setSpacing(10)
        self._mcp_cards: dict[str, dict] = {}  # id -> {card, btn, status}

        from polyglot_ai.core.mcp_client import MCP_CATALOG

        for i, entry in enumerate(MCP_CATALOG):
            card = self._create_server_card(entry)
            self._mcp_grid.addWidget(card, i, 0)
        self._mcp_columns = 1

        layout.addLayout(self._mcp_grid)

        # Custom server section
        layout.addSpacing(16)
        custom_header = QLabel("Custom Server")
        custom_header.setStyleSheet(
            f"font-size: {tc.FONT_LG}px; font-weight: bold; color: {tc.get('text_primary')}; margin-top: 8px;"
        )
        layout.addWidget(custom_header)

        custom_card = QGroupBox()
        custom_card.setStyleSheet(_CARD_STYLE)
        custom_layout = QFormLayout(custom_card)
        custom_layout.setSpacing(8)

        self._custom_name = QLineEdit()
        self._custom_name.setPlaceholderText("my-server")
        self._custom_name.setStyleSheet(_INPUT_STYLE)
        custom_layout.addRow("Name:", self._custom_name)

        self._custom_command = QLineEdit()
        self._custom_command.setPlaceholderText("npx -y @org/server-name")
        self._custom_command.setStyleSheet(_INPUT_STYLE)
        custom_layout.addRow("Command:", self._custom_command)

        self._custom_env = QLineEdit()
        self._custom_env.setPlaceholderText("API_KEY=xxx, OTHER=yyy")
        self._custom_env.setStyleSheet(_INPUT_STYLE)
        custom_layout.addRow("Env vars:", self._custom_env)

        add_btn = QPushButton("Add Server")
        add_btn.setStyleSheet(_BTN_PRIMARY)
        add_btn.setToolTip("Add and connect this server immediately")
        add_btn.clicked.connect(self._add_custom_server)
        custom_layout.addRow("", add_btn)

        layout.addWidget(custom_card)
        layout.addStretch()

        scroll.setWidget(page)
        self._mcp_viewport = scroll.viewport()
        self._mcp_viewport.installEventFilter(self)
        return scroll

    def _fit_server_cards(self, width: int) -> None:
        """Use two columns only when the viewport can fit both cards."""
        cards = [entry["card"] for entry in self._mcp_cards.values()]
        margins = self._mcp_grid.parentWidget().layout().contentsMargins()
        available = width - margins.left() - margins.right()
        minimum = max((card.minimumSizeHint().width() for card in cards), default=0)
        columns = 2 if available >= 2 * minimum + self._mcp_grid.spacing() else 1
        if columns == self._mcp_columns:
            return
        self._mcp_columns = columns
        for index, card in enumerate(cards):
            self._mcp_grid.removeWidget(card)
            self._mcp_grid.addWidget(card, *divmod(index, columns))

    def _create_server_card(self, entry: dict) -> QWidget:
        """Create a marketplace card for one MCP server."""
        card = QWidget()
        card.setMinimumHeight(124)
        card.setStyleSheet(
            f"QWidget {{"
            f"  background-color: {tc.get('bg_card')}; border: 1px solid {tc.get('border_card')};"
            f"  border-radius: {tc.RADIUS_MD}px;"
            f"}}"
        )
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(4)

        # Top row: icon + name + connect button
        top = QHBoxLayout()
        icon_label = QLabel(entry["icon"])
        icon_label.setStyleSheet(
            f"font-size: {tc.FONT_2XL}px; background: transparent; border: none;"
        )
        icon_label.setFixedWidth(28)
        top.addWidget(icon_label)

        name_label = QLabel(entry["name"])
        name_label.setStyleSheet(
            f"font-size: {tc.FONT_BASE}px; font-weight: bold; color: {tc.get('text_heading')}; "
            f"background: transparent; border: none;"
        )
        top.addWidget(name_label)
        top.addStretch()

        btn = QPushButton("Connect")
        btn.setFixedSize(100, 28)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(
            f"QPushButton {{"
            f"  background-color: {tc.get('accent_primary')}; color: {tc.get('text_on_accent')}; font-size: {tc.FONT_SM}px;"
            f"  font-weight: 600; border: none; border-radius: 5px;"
            f"}}"
            f"QPushButton:hover {{ background-color: {tc.get('accent_primary_hover')}; }}"
        )
        entry_id = entry["id"]
        btn.clicked.connect(lambda checked, eid=entry_id: self._toggle_mcp_server(eid))
        top.addWidget(btn)
        layout.addLayout(top)

        # Description
        desc = QLabel(entry["description"])
        desc.setStyleSheet(
            f"font-size: {tc.FONT_SM}px; color: {tc.get('text_tertiary')}; background: transparent; border: none;"
        )
        desc.setWordWrap(True)
        layout.addWidget(desc)

        # Status + per-server approval switch
        bottom = QHBoxLayout()
        status = QLabel("")
        status.setStyleSheet(
            f"font-size: {tc.FONT_XS}px; color: {tc.get('accent_success_muted')}; background: transparent; border: none;"
        )
        status.setWordWrap(True)
        bottom.addWidget(status)
        bottom.addStretch()
        auto = QCheckBox("Run tools without asking")
        auto.setStyleSheet(
            _CHECKBOX_STYLE + " QCheckBox { border: none; background: transparent; }"
        )
        auto.setToolTip(
            "When off, Polyglot asks before each of this server's tools runs. "
            "Only turn on for servers you trust with your project: text in files "
            "or web pages can steer the AI into calling them."
        )
        auto.hide()
        auto.toggled.connect(
            lambda checked, eid=entry["id"]: self._set_mcp_auto_approve(eid, checked)
        )
        bottom.addWidget(auto)
        layout.addLayout(bottom)

        self._mcp_cards[entry["id"]] = {"card": card, "btn": btn, "status": status, "auto": auto}
        return card

    def _set_mcp_auto_approve(self, server_id: str, value: bool) -> None:
        if self._mcp_client:
            self._mcp_client.set_auto_approve(server_id, value)

    def _refresh_mcp_cards(self) -> None:
        """Update card states based on connected servers."""
        if not self._mcp_client:
            return
        connected = set(self._mcp_client.connected_servers)
        configs = {c.name: c for c in self._mcp_client.get_server_configs()}
        registered = set(configs)

        for sid, widgets in self._mcp_cards.items():
            auto = widgets.get("auto")
            if auto is not None:
                config = configs.get(sid)
                auto.setVisible(config is not None)
                if config is not None:
                    auto.blockSignals(True)
                    auto.setChecked(bool(config.auto_approve))
                    auto.blockSignals(False)
            if sid in connected:
                widgets["btn"].setText("Disconnect")
                widgets["btn"].setStyleSheet(
                    f"QPushButton {{"
                    f"  background-color: {tc.get('accent_danger')}; color: {tc.get('text_on_accent')}; font-size: {tc.FONT_SM}px;"
                    f"  font-weight: 600; border: none; border-radius: 5px;"
                    f"}}"
                    f"QPushButton:hover {{ background-color: {tc.get('accent_danger_hover')}; }}"
                )
                tools = [
                    t for t in self._mcp_client.available_tools.values() if t.server_name == sid
                ]
                widgets["status"].setText(f"✓ Connected · {len(tools)} tools")
            elif sid in registered:
                widgets["btn"].setText("Connect")
                widgets["btn"].setStyleSheet(
                    f"QPushButton {{"
                    f"  background-color: {tc.get('accent_primary')}; color: {tc.get('text_on_accent')}; font-size: {tc.FONT_SM}px;"
                    f"  font-weight: 600; border: none; border-radius: 5px;"
                    f"}}"
                    f"QPushButton:hover {{ background-color: {tc.get('accent_primary_hover')}; }}"
                )
                widgets["status"].setText("Registered · not connected")
                widgets["status"].setStyleSheet(
                    f"font-size: {tc.FONT_XS}px; color: {tc.get('accent_warning')}; background: transparent; border: none;"
                )
            else:
                widgets["btn"].setText("Connect")
                widgets["status"].setText("")
        self._fit_server_cards(self._mcp_viewport.width())

    def _toggle_mcp_server(self, server_id: str) -> None:
        """Connect or disconnect an MCP server from the catalog."""
        if not self._mcp_client:
            QMessageBox.warning(self, "MCP", "MCP client not available.")
            return

        connected = set(self._mcp_client.connected_servers)

        if server_id in connected:
            # Disconnect
            from polyglot_ai.core.async_utils import safe_task

            safe_task(self._disconnect_mcp(server_id), name="mcp_disconnect")
        else:
            # Need config?
            from polyglot_ai.core.mcp_client import MCP_CATALOG

            entry = next((e for e in MCP_CATALOG if e["id"] == server_id), None)
            if not entry:
                return

            config_fields = entry.get("config_fields", [])
            if config_fields:
                dialog = MCPConfigDialog(entry["name"], entry.get("icon", ""), config_fields, self)
                if dialog.exec() != QDialog.DialogCode.Accepted:
                    return
                config_values = dialog.get_values()
                if not config_values:
                    return
            else:
                config_values = {}

            try:
                self._mcp_client.install_from_catalog(server_id, config_values)
                from polyglot_ai.core.async_utils import safe_task

                safe_task(self._connect_mcp(server_id), name="mcp_connect")
            except Exception as e:
                QMessageBox.warning(self, "MCP Error", str(e))

    async def _connect_mcp(self, server_id: str) -> None:
        widgets = self._mcp_cards.get(server_id, {})
        if widgets.get("status"):
            widgets["status"].setText("Connecting...")
            widgets["status"].setStyleSheet(
                f"font-size: {tc.FONT_XS}px; color: {tc.get('accent_warning')}; background: transparent; border: none;"
            )

        success = await self._mcp_client.connect(server_id)
        if success:
            self._refresh_mcp_cards()
        else:
            if widgets.get("status"):
                widgets["status"].setText("Failed to connect")
                widgets["status"].setStyleSheet(
                    f"font-size: {tc.FONT_XS}px; color: {tc.get('accent_error')}; background: transparent; border: none;"
                )

    async def _disconnect_mcp(self, server_id: str) -> None:
        await self._mcp_client.disconnect(server_id)
        self._mcp_client.uninstall_server(server_id)
        self._refresh_mcp_cards()

    def _add_custom_server(self) -> None:
        """Add a custom MCP server from the form."""
        if not self._mcp_client:
            QMessageBox.warning(self, "MCP", "MCP client not available.")
            return

        name = self._custom_name.text().strip()
        cmd_full = self._custom_command.text().strip()
        env_text = self._custom_env.text().strip()

        if not name or not cmd_full:
            QMessageBox.warning(self, "MCP", "Name and command are required.")
            return

        parts = cmd_full.split()
        command = parts[0]
        args = parts[1:] if len(parts) > 1 else []

        env: dict[str, str] = {}
        if env_text:
            for pair in env_text.split(","):
                pair = pair.strip()
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    env[k.strip()] = v.strip()

        from polyglot_ai.core.mcp_client import MCPServerConfig

        config = MCPServerConfig(
            name=name, command=command, args=args, env=env if env else None, enabled=True
        )
        self._mcp_client.add_server(config)
        self._mcp_client._save_config()

        self._custom_name.clear()
        self._custom_command.clear()
        self._custom_env.clear()

        from polyglot_ai.core.async_utils import safe_task

        safe_task(self._mcp_client.connect(name), name="mcp_connect_custom")
        QMessageBox.information(self, "MCP", f"Server '{name}' added and connecting.")

    # ── OAuth ────────────────────────────────────────────────────

    def _sign_in_button(self, provider_name: str) -> QPushButton:
        return {
            "openai_oauth": self._openai_oauth_btn,
            "claude_oauth": self._claude_oauth_btn,
            "gemini_oauth": self._gemini_oauth_btn,
        }[provider_name]

    def _begin_sign_in(self, provider_name: str) -> bool:
        """Mark a sign-in as under way. False if one already is.

        The button stays disabled until :meth:`_end_sign_in`, through
        installing, the browser and the chat check. It used to come
        back with the first status line ("finish in your browser…"),
        so a second click started a second sign-in beside the first.
        """
        if provider_name in self._signing_in:
            return False
        if provider_name == "gemini_oauth":
            self._gemini_generation += 1
            self._gemini_logout_btn.setEnabled(False)
            self._gemini_switch_btn.setEnabled(False)
        self._signing_in.add(provider_name)
        self._sign_in_button(provider_name).setEnabled(False)
        return True

    def _end_sign_in(self, provider_name: str) -> None:
        self._signing_in.discard(provider_name)
        try:
            self._sign_in_button(provider_name).setEnabled(True)
        except RuntimeError:
            pass  # the dialog was closed while the sign-in was running

    def _set_openai_oauth_status(self, text: str, color: str) -> None:
        self._openai_oauth_status.setText(text)
        self._openai_oauth_status.setStyleSheet(f"font-size: {tc.FONT_MD}px; color: {color};")
        self._openai_oauth_btn.setEnabled("openai_oauth" not in self._signing_in)

    def _login_openai_oauth(self) -> None:
        from polyglot_ai.core.ai.openai_oauth import OpenAIOAuthClient

        if not self._begin_sign_in("openai_oauth"):
            return
        self.oauth_status_changed.emit("Logging in via terminal...", tc.get("text_secondary"))

        import threading

        def run() -> None:
            # ``npx --version`` can take seconds on a cold npm cache, so
            # it is probed here, on the worker thread, not on the click.
            try:
                if not OpenAIOAuthClient.is_codex_available():
                    self.oauth_status_changed.emit(
                        "Node.js is needed (for npx): sudo apt install nodejs npm",
                        tc.get("accent_error"),
                    )
                elif not OpenAIOAuthClient.run_codex_login():
                    self.oauth_status_changed.emit(
                        "Login failed or cancelled", tc.get("accent_error")
                    )
                else:
                    from polyglot_ai.core.bridge import EventBus

                    if OpenAIOAuthClient(EventBus()).is_authenticated:
                        self.oauth_status_changed.emit(
                            "Signed in ✓ · checking chat…", tc.get("accent_success_muted")
                        )
                        # The chat check ends the sign-in when it is done.
                        self.subscription_signed_in.emit("openai_oauth")
                        return
                    self.oauth_status_changed.emit(
                        "Login completed but no token found", tc.get("accent_warning")
                    )
                self.sign_in_finished.emit("openai_oauth")
            except RuntimeError:
                pass  # the dialog was closed before sign-in finished

        threading.Thread(target=run, daemon=True).start()

    def _logout_openai_oauth(self) -> None:
        from polyglot_ai.core.ai.openai_oauth import OpenAIOAuthClient
        from polyglot_ai.core.bridge import EventBus

        client = OpenAIOAuthClient(EventBus())
        client.logout()
        self._set_openai_oauth_status("Signed out", tc.get("text_secondary"))

    # ── Claude OAuth ─────────────────────────────────────────────

    def _set_claude_oauth_status(self, text: str, color: str) -> None:
        self._claude_oauth_status.setText(text)
        self._claude_oauth_status.setStyleSheet(f"font-size: {tc.FONT_MD}px; color: {color};")
        self._claude_oauth_btn.setEnabled("claude_oauth" not in self._signing_in)

    def _login_claude_oauth(self) -> None:
        from polyglot_ai.core.ai.claude_oauth import ClaudeOAuthClient
        from polyglot_ai.core.bridge import EventBus

        if not ClaudeOAuthClient.is_claude_available():
            self._set_claude_oauth_status(
                "Claude Code CLI not found. Install from claude.ai/download", tc.get("accent_error")
            )
            return

        if not self._begin_sign_in("claude_oauth"):
            return
        self.claude_oauth_status_changed.emit(
            "Logging in via terminal...", tc.get("text_secondary")
        )

        import threading

        def run():
            try:
                if not ClaudeOAuthClient.run_claude_login():
                    self.claude_oauth_status_changed.emit(
                        "Login failed or cancelled", tc.get("accent_error")
                    )
                elif ClaudeOAuthClient(EventBus()).is_authenticated:
                    self.claude_oauth_status_changed.emit(
                        "Signed in ✓ · checking chat…", tc.get("accent_success_muted")
                    )
                    # The chat check ends the sign-in when it is done.
                    self.subscription_signed_in.emit("claude_oauth")
                    return
                else:
                    self.claude_oauth_status_changed.emit(
                        "Check your Claude Code subscription login", tc.get("accent_warning")
                    )
                self.sign_in_finished.emit("claude_oauth")
            except RuntimeError:
                pass  # the dialog was closed before sign-in finished

        threading.Thread(target=run, daemon=True).start()

    def _logout_claude_oauth(self) -> None:
        from polyglot_ai.core.ai.claude_oauth import ClaudeOAuthClient
        from polyglot_ai.core.bridge import EventBus

        # ``check=False``: disconnecting only writes a marker file. The
        # default would first run the Claude CLI to ask whether it is
        # signed in, which can hold the window for seconds.
        client = ClaudeOAuthClient(EventBus(), check=False)
        client.logout()
        self._set_claude_oauth_status("Disconnected", tc.get("text_secondary"))

    # ── Google account (Gemini, through the Antigravity CLI) ─────

    def _set_gemini_oauth_status(self, text: str, color: str) -> None:
        try:
            self._gemini_status = (text, color)
            self._gemini_oauth_status.setText(text)
            self._gemini_oauth_status.setStyleSheet(f"font-size: {tc.FONT_MD}px; color: {color};")
            self._gemini_oauth_btn.setEnabled("gemini_oauth" not in self._signing_in)
            signed_in = text.startswith("Signed in")
            idle = "gemini_oauth" not in self._signing_in
            self._gemini_logout_btn.setEnabled(idle and signed_in)
            self._gemini_switch_btn.setEnabled(idle and signed_in)
            self._show_gemini_account(signed_in)
        except RuntimeError:
            pass  # the dialog was closed while a check was running

    def _show_gemini_account(self, signed_in: bool) -> None:
        """Name the account under the status line, while one is in use."""
        name = self._gemini_account_name if signed_in else ""
        self._gemini_account.setText(f"Account: {name}" if name else "")
        self._gemini_account.setVisible(bool(name))

    def _on_gemini_account_found(self, generation: int, account: str) -> None:
        if generation != self._gemini_generation:
            return  # asked before a sign-in or a disconnect that came since
        self._gemini_account_name = account
        try:
            self._show_gemini_account(self._gemini_status[0].startswith("Signed in"))
        except RuntimeError:
            pass  # the dialog was closed while a check was running

    def _show_gemini_install_hint(self, status: str) -> None:
        """The CLI is missing and wasn't installed here: say what to run."""
        from polyglot_ai.core.ai.gemini_oauth import INSTALL_COMMAND

        try:
            self._set_gemini_oauth_status(status, tc.get("accent_error"))
            self._gemini_install_hint.setText(
                "To install it yourself, run this in a terminal, then press "
                "Sign in with Google again:\n" + INSTALL_COMMAND
            )
            self._gemini_install_hint.show()
        except RuntimeError:
            pass  # the dialog was closed while the installer was running

    def _confirm_antigravity_install(self) -> bool:
        """Ask before downloading and running Google's installer."""
        from polyglot_ai.core.ai.gemini_oauth import INSTALL_URL

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Install Antigravity CLI")
        box.setText("Sign in with Google needs Google's Antigravity CLI (agy).")
        box.setInformativeText(
            "Install it now? This downloads Google's install script from\n\n"
            f"{INSTALL_URL}\n\n"
            "and runs it once the whole of it has arrived. It installs into "
            "~/.local/bin for your user only. No administrator password is needed."
        )
        install = box.addButton("Install", QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        return box.clickedButton() is install

    def _install_antigravity_then_sign_in(self) -> None:
        from polyglot_ai.core.ai.gemini_oauth import install_cli

        self._gemini_install_hint.hide()
        self._gemini_oauth_status.setText("Installing the Antigravity CLI…")
        self._gemini_oauth_status.setStyleSheet(
            f"font-size: {tc.FONT_MD}px; color: {tc.get('text_secondary')};"
        )
        self._run_on_worker(
            install_cli,
            lambda result: self._on_gemini_install_finished(*result),
            name="gemini-install",
        )

    def _on_gemini_install_finished(self, installed: bool, message: str) -> None:
        if installed:
            self._start_gemini_login()  # the same sign-in, still under way
        else:
            self._end_sign_in("gemini_oauth")
            self._show_gemini_install_hint(message)

    def _login_gemini_oauth(self) -> None:
        """Sign in with Google was pressed."""
        from polyglot_ai.core.ai.gemini_oauth import GeminiOAuthClient

        if "gemini_oauth" in self._signing_in:
            return
        if GeminiOAuthClient.is_cli_available():
            if self._begin_sign_in("gemini_oauth"):
                self._start_gemini_login()
        elif not self._confirm_antigravity_install():
            self._show_gemini_install_hint("Antigravity CLI (agy) is not installed")
        elif self._begin_sign_in("gemini_oauth"):
            self._install_antigravity_then_sign_in()

    def _start_gemini_login(self) -> None:
        """A sign-in is under way: is Antigravity signed in already?

        When it is, signing in would take that account without opening
        the browser, so the person is asked first whether that is the
        account they mean.
        """
        from polyglot_ai.core.ai.gemini_oauth import GeminiOAuthClient

        self._gemini_install_hint.hide()
        self._gemini_oauth_status.setText("Checking Antigravity…")
        self._gemini_oauth_status.setStyleSheet(
            f"font-size: {tc.FONT_MD}px; color: {tc.get('text_secondary')};"
        )
        self._run_on_worker(GeminiOAuthClient.signed_in_account, self._choose_or_login)

    def _choose_or_login(self, account: str | None) -> None:
        if account is None:
            self._open_google_login()
        else:
            self._on_gemini_already_signed_in(account)

    def _ask_which_google_account(self, account: str) -> str:
        """Antigravity is signed in already: "keep" it, "switch", or "cancel"."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Sign in with Google")
        who = f"as {account}" if account else "with a Google account"
        box.setText(f"Antigravity is already signed in {who}.")
        box.setInformativeText(
            "Use this account here, or sign it out and choose another in your "
            "browser?\n\nSigning out applies to the Antigravity CLI (agy) everywhere "
            "on this computer, the terminal included."
        )
        keep = box.addButton("Use this account", QMessageBox.ButtonRole.AcceptRole)
        switch = box.addButton("Use a different account", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(keep)
        box.exec()
        clicked = box.clickedButton()
        return "keep" if clicked is keep else "switch" if clicked is switch else "cancel"

    def _on_gemini_already_signed_in(self, account: str) -> None:
        if "gemini_oauth" not in self._signing_in:
            return
        before = self._gemini_status
        generation = self._gemini_generation
        choice = self._ask_which_google_account(account)
        if generation != self._gemini_generation:
            return
        if choice == "cancel":
            self._end_sign_in("gemini_oauth")
            self._set_gemini_oauth_status(*before)
            if not before[0]:
                # Pressed before the card had found the sign-in, and the
                # press discarded that answer: look again.
                self._check_gemini_status_in_background()
            return
        self._verify_google_choice(account, switch=choice == "switch")

    def _confirm_google_switch(self, account: str) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Use a different Google account")
        who = account or "this Google account"
        box.setText(f"Sign out of {who} and sign in with another account?")
        box.setInformativeText(
            "This signs the Antigravity CLI (agy) out everywhere on this computer, "
            "the terminal included, then opens your browser so you can choose the "
            "account to use."
        )
        go = box.addButton("Sign out and choose", QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        return box.clickedButton() is go

    def _switch_gemini_account(self) -> None:
        """Use a different account… was pressed."""
        from polyglot_ai.core.ai.gemini_oauth import GeminiOAuthClient

        if "gemini_oauth" in self._signing_in or not GeminiOAuthClient.is_cli_available():
            return
        account = self._gemini_account_name
        generation = self._gemini_generation
        if not self._confirm_google_switch(account) or generation != self._gemini_generation:
            return
        if self._begin_sign_in("gemini_oauth"):
            self._gemini_install_hint.hide()
            self._verify_google_choice(account, switch=True)

    def _cancel_gemini_steps(self) -> None:
        # A parented dialog can be hidden but still receive queued signals.
        self._gemini_generation += 1
        self._signing_in.discard("gemini_oauth")

    def _finish_gemini_step(self, generation: int, done, result) -> None:
        if generation == self._gemini_generation and "gemini_oauth" in self._signing_in:
            done(result)

    def _run_on_worker(self, work, done, *, name="gemini-login") -> None:
        """Deliver every blocking step on the GUI thread only if still current."""
        import threading

        from polyglot_ai.core.ai.gemini_oauth import StatusUnavailable

        generation = self._gemini_generation

        def run() -> None:
            if generation != self._gemini_generation:
                return
            try:
                result = work()
                callback = done
            except StatusUnavailable:
                result = "Could not verify the Antigravity account. Please try again."
                callback = self._google_login_failed
            except Exception:
                logger.exception("Google sign-in failed")
                result = "Google sign-in failed"
                callback = self._google_login_failed
            try:
                self.gemini_step_finished.emit(generation, callback, result)
            except RuntimeError:
                pass  # the dialog has been deleted

        threading.Thread(target=run, daemon=True, name=name).start()

    def _google_login_failed(self, message: str) -> None:
        self._end_sign_in("gemini_oauth")
        self._set_gemini_oauth_status(message, tc.get("accent_error"))

    def _verify_google_choice(self, expected: str, *, switch: bool) -> None:
        """The terminal may have changed accounts while the question was open."""
        from polyglot_ai.core.ai.gemini_oauth import GeminiOAuthClient

        generation = self._gemini_generation

        def sign_out() -> tuple[str | None, bool]:
            # Disconnecting the live provider requires a GUI round trip.
            # Check again at the global CLI boundary before running logout.
            current = GeminiOAuthClient.signed_in_account()
            if generation != self._gemini_generation or current != expected:
                return current, False
            return current, GeminiOAuthClient.sign_out_of_cli()

        def after_logout(result: tuple[str | None, bool]) -> None:
            current, confirmed = result
            if current != expected:
                self._set_gemini_oauth_status("Disconnected", tc.get("text_secondary"))
                verified(current)
            elif confirmed:
                self._open_google_login()
            else:
                self._end_sign_in("gemini_oauth")
                self._on_gemini_sign_out_failed()

        def verified(current: str | None) -> None:
            if current is None:
                self._google_login_failed("Antigravity signed out. Please sign in again.")
            elif current != expected:
                if self._gemini_status[0].startswith("Signed in"):
                    self._gemini_account_name = current
                    self._set_gemini_oauth_status("Signed in ✓", tc.get("accent_success_muted"))
                self._on_gemini_already_signed_in(current)
            elif switch:
                self._disconnect_gemini()
                self._set_gemini_oauth_status(
                    "Signing out of Antigravity…", tc.get("text_secondary")
                )
                self._run_on_worker(sign_out, after_logout)
            else:
                self._complete_google_login(current)

        self._run_on_worker(GeminiOAuthClient.signed_in_account, verified)

    def _open_google_login(self) -> None:
        from polyglot_ai.core.ai.gemini_oauth import GeminiOAuthClient

        self._set_gemini_oauth_status(
            "Signing in: finish in your browser…", tc.get("text_secondary")
        )
        self._run_on_worker(GeminiOAuthClient.browser_login, self._complete_google_login)

    def _complete_google_login(self, account: str | None) -> None:
        from polyglot_ai.core.ai.gemini_oauth import GeminiOAuthClient

        if account is None:
            self._google_login_failed("Sign-in failed or was cancelled")
            return
        try:
            GeminiOAuthClient.connect_account()
        except OSError:
            self._google_login_failed("Could not enable the Google sign-in")
            return
        self._gemini_account_name = account
        self._set_gemini_oauth_status(
            "Signed in ✓ · checking chat…", tc.get("accent_success_muted")
        )
        self.subscription_signed_in.emit("gemini_oauth")

    def _on_gemini_sign_out_failed(self) -> None:
        """``agy logout`` left the account signed in: say how to do it by hand."""
        try:
            self._set_gemini_oauth_status(
                "Could not sign out of Antigravity", tc.get("accent_error")
            )
            self._gemini_install_hint.setText(
                "Check the current account with agy login --status. If it is still signed in "
                "and you want to sign it out, run agy logout. Then press Sign in with Google again."
            )
            self._gemini_install_hint.show()
        except RuntimeError:
            pass  # the dialog was closed while it was signing out

    def _disconnect_gemini(self) -> None:
        """Stop using the Google sign-in, here and in the provider the chat uses."""
        from polyglot_ai.core.ai.gemini_oauth import GeminiOAuthClient
        from polyglot_ai.core.bridge import EventBus

        # ``check=False``: disconnecting only writes a marker file; no
        # need to run the CLI (and wait for it) first.
        GeminiOAuthClient(EventBus(), check=False).logout()
        # The provider the chat is using is told as well, now and not
        # when this dialog closes: it may be keeping a CLI ready for the
        # next message, signed in as the account being disconnected.
        manager = self._provider_manager
        live = manager.get_provider("gemini_oauth") if manager else None
        if live is not None:
            try:
                live.logout()
            except Exception:
                logger.exception("Could not disconnect the Google sign-in in use")
        self._gemini_account_name = ""

    def _logout_gemini_oauth(self) -> None:
        self._disconnect_gemini()
        self._gemini_generation += 1
        self._end_sign_in("gemini_oauth")
        self._set_gemini_oauth_status("Disconnected", tc.get("text_secondary"))

    def _apply_initial_gemini_status(self, generation: int) -> None:
        if generation == self._gemini_generation:
            self._set_gemini_oauth_status("Signed in ✓", tc.get("accent_success_muted"))

    def _check_gemini_status_in_background(self) -> None:
        import threading

        generation = self._gemini_generation

        def run() -> None:
            from polyglot_ai.core.ai.gemini_oauth import GeminiOAuthClient

            try:
                account = GeminiOAuthClient.signed_in_account(connected_only=True)
                if account is not None:
                    self.gemini_account_found.emit(generation, account)
                    self.gemini_status_found.emit(generation)
            except RuntimeError:
                pass  # the dialog was closed before the answer came back
            except Exception:
                logger.exception("Antigravity sign-in check failed")

        threading.Thread(target=run, daemon=True, name="gemini-status").start()

    # ── Provider testing ─────────────────────────────────────────

    def _test_provider(self, provider_name: str) -> None:
        """Check the key in the field: is it accepted, and does a model answer?"""
        api_key = self._api_inputs[provider_name].text().strip()
        label = self._test_labels[provider_name]

        def show(text: str, colour: str, tip: str = "") -> None:
            try:
                label.setText(text)
                label.show()
                label.setToolTip(tip)
                label.setStyleSheet(f"font-size: {tc.FONT_SM}px; color: {tc.get(colour)};")
            except RuntimeError:
                pass  # the dialog was closed while the check was running

        if not api_key:
            show("No key", "accent_error")
            return
        show("Testing...", "text_secondary")

        async def test():
            from polyglot_ai.core.bridge import EventBus
            from polyglot_ai.startup.services import make_api_provider

            try:
                client = make_api_provider(provider_name, api_key, EventBus())
                # The key being tried may not be the saved one, so what
                # it can't reach is not recorded against the account.
                health = await client.check_health(record=False)
            except Exception as e:
                show("✗ Failed", "accent_error", str(e)[:300])
                return
            mark, colour = _HEALTH_MARKS[health.state]
            show(f"{mark} {health.badge}", colour, health.explanation)

        from polyglot_ai.core.async_utils import safe_task

        safe_task(test(), name="provider_test")

    # ── Subscription sign-in state ───────────────────────────────

    def _check_claude_status_in_background(self) -> None:
        import threading

        def run() -> None:
            from polyglot_ai.core.ai.claude_oauth import ClaudeOAuthClient
            from polyglot_ai.core.bridge import EventBus

            try:
                client = ClaudeOAuthClient(EventBus())  # runs the CLI: fine on this thread
                if client.is_authenticated:
                    plan = client.account_label
                    self.claude_oauth_status_changed.emit(
                        f"Signed in ✓{' (' + plan + ')' if plan else ''}",
                        tc.get("accent_success_muted"),
                    )
            except RuntimeError:
                pass  # the dialog was closed before the answer came back
            except Exception:
                logger.exception("Claude Code sign-in check failed")

        threading.Thread(target=run, daemon=True, name="claude-status").start()

    def _verify_subscription(self, provider_name: str) -> None:
        """After a sign-in: check that a model answers, not just that the login took.

        A sign-in can succeed on an account whose plan doesn't include
        chat access here, or that has already used its allowance. Saying
        "Signed in ✓" and leaving the user to find that out on their
        first message is the thing this avoids.
        """
        from polyglot_ai.core.async_utils import safe_task

        emit, label = {
            "openai_oauth": (self.oauth_status_changed, self._openai_oauth_status),
            "claude_oauth": (self.claude_oauth_status_changed, self._claude_oauth_status),
            "gemini_oauth": (self.gemini_oauth_status_changed, self._gemini_oauth_status),
        }[provider_name]

        generation = self._gemini_generation

        def superseded() -> bool:
            return provider_name == "gemini_oauth" and generation != self._gemini_generation

        async def verify() -> None:
            from polyglot_ai.core.bridge import EventBus

            if superseded():
                return
            if provider_name == "openai_oauth":
                from polyglot_ai.core.ai.openai_oauth import OpenAIOAuthClient

                client = OpenAIOAuthClient(EventBus())
            elif provider_name == "gemini_oauth":
                from polyglot_ai.core.ai.gemini_oauth import GeminiOAuthClient

                client = GeminiOAuthClient(EventBus(), check=False)
            else:
                from polyglot_ai.core.ai.claude_oauth import ClaudeOAuthClient

                client = ClaudeOAuthClient(EventBus(), check=False)
            try:
                health = await client.check_health()
            except Exception:
                logger.exception("Chat check after sign-in failed")
                if not superseded():
                    self._end_sign_in(provider_name)
                    emit.emit("Chat verification failed", tc.get("accent_error"))
                return
            if superseded():
                return
            # The sign-in is over: the button comes back with the result.
            self._end_sign_in(provider_name)
            plan = f" ({health.account})" if health.account else ""
            try:
                if health.ok:
                    emit.emit(f"Signed in ✓{plan} · chat works", tc.get("accent_success_muted"))
                elif health.signed_in:
                    emit.emit(f"Signed in{plan}, but: {health.badge}", tc.get("accent_warning"))
                else:
                    emit.emit(health.headline, tc.get("accent_error"))
                label.setToolTip(health.explanation)
            except RuntimeError:
                pass  # the dialog was closed while the check was running

        check = verify()
        try:
            safe_task(check, name="verify_subscription")
        except RuntimeError:
            # No event loop to run the check on: don't leave the button off.
            check.close()
            self._end_sign_in(provider_name)

    # ── Connection status ────────────────────────────────────────

    def _create_status_card(self) -> QGroupBox:
        """Every provider that is set up, and whether it can actually answer."""
        card = QGroupBox("Connection Status")
        card.setStyleSheet(_CARD_STYLE)
        outer = QVBoxLayout(card)
        outer.setSpacing(8)

        head = QHBoxLayout()
        intro = QLabel(
            "Signed in is not the same as working. A check signs in, then sends "
            "one short test message to see that a model answers."
        )
        intro.setWordWrap(True)
        intro.setStyleSheet(f"font-size: {tc.FONT_SM}px; color: {tc.get('text_tertiary')};")
        head.addWidget(intro, stretch=1)
        self._refresh_models_btn = QPushButton("Refresh models")
        self._refresh_models_btn.setStyleSheet(_BTN_OUTLINE)
        self._refresh_models_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._refresh_models_btn.setToolTip(
            "Ask each provider again which models this account has, and offer\n"
            "again any that were hidden after being refused. For after a plan\n"
            "change or switching accounts. Sends no chat message."
        )
        self._refresh_models_btn.clicked.connect(self._refresh_all_models)
        head.addWidget(self._refresh_models_btn)
        self._check_all_btn = QPushButton("Check all")
        self._check_all_btn.setStyleSheet(_BTN_OUTLINE)
        self._check_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._check_all_btn.clicked.connect(self._check_all_providers)
        head.addWidget(self._check_all_btn)
        outer.addLayout(head)

        self._status_layout = QVBoxLayout()
        self._status_layout.setSpacing(6)
        outer.addLayout(self._status_layout)

        self._status_empty = QLabel("Nothing is set up yet. Sign in or add a key below, then save.")
        self._status_empty.setWordWrap(True)
        self._status_empty.setStyleSheet(
            f"font-size: {tc.FONT_MD}px; color: {tc.get('text_tertiary')};"
        )
        outer.addWidget(self._status_empty)
        self._check_all_btn.setEnabled(False)
        self._refresh_models_btn.setEnabled(False)
        return card

    def _rebuild_status_rows(self) -> None:
        while self._status_layout.count():
            item = self._status_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self._status_rows = {}
        manager = self._provider_manager
        providers = manager.get_all_providers() if manager is not None else []
        self._status_empty.setVisible(not providers)
        self._check_all_btn.setEnabled(bool(providers))
        self._refresh_models_btn.setEnabled(bool(providers))

        for provider in providers:
            holder = QWidget()
            row = QHBoxLayout(holder)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(8)

            dot = QLabel("●")
            dot.setFixedWidth(14)
            dot.setStyleSheet(f"color: {tc.get('border_input')}; font-size: {tc.FONT_LG}px;")
            row.addWidget(dot)

            # Name over plan-and-models, in one column: side by side they
            # left the result too narrow to read at the dialog's default width.
            who = QVBoxLayout()
            who.setContentsMargins(0, 0, 0, 0)
            who.setSpacing(1)
            name = QLabel(provider.display_name)
            name.setFixedWidth(180)
            name.setStyleSheet(
                f"font-weight: bold; font-size: {tc.FONT_BASE}px; color: {tc.get('text_heading')};"
            )
            who.addWidget(name)
            info = QLabel("")
            info.setFixedWidth(180)
            info.setStyleSheet(f"font-size: {tc.FONT_SM}px; color: {tc.get('text_tertiary')};")
            who.addWidget(info)
            row.addLayout(who)

            status = _StatusText("Not checked")
            status.setStyleSheet(f"font-size: {tc.FONT_SM}px; color: {tc.get('text_tertiary')};")
            row.addWidget(status, stretch=1)

            button = QPushButton("Check")
            button.setFixedWidth(64)
            button.setStyleSheet(_BTN_OUTLINE)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda _=False, n=provider.name: self._check_provider(n))
            row.addWidget(button)

            self._status_layout.addWidget(holder)
            self._status_rows[provider.name] = {
                "dot": dot,
                "info": info,
                "status": status,
                "button": button,
            }
            self._start(self._load_provider_info(provider), "provider_info")

    @staticmethod
    def _start(coro, name: str) -> None:
        """Run ``coro`` on the app's event loop; drop it when there isn't one."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return
        from polyglot_ai.core.async_utils import safe_task

        safe_task(coro, name=name)

    async def _load_provider_info(self, provider) -> None:
        """Fill in the plan and how many models the account has."""
        try:
            models = await provider.list_models()
        except Exception:
            logger.exception("Could not list %s models", provider.display_name)
            models = []
        offered = provider.visible_models(models)
        count = len(offered)
        parts = [f"{count} model{'' if count == 1 else 's'}"]
        if provider.account_label:
            parts.insert(0, provider.account_label)
        tips = []
        cache = getattr(provider, "_model_cache", None)
        if cache is not None and not provider.models_verified:
            parts[-1] += " (built-in)"
            tips.append(
                "The provider didn't return this account's models, so the app's own "
                "list is shown. Some of them may not be available to you."
            )
        hidden = provider.hidden_models()
        if hidden:
            tips.append(
                "Hidden because this account was refused: "
                + ", ".join(hidden)
                + ". Refresh models offers them again."
            )
        row = self._status_rows.get(provider.name)
        if row is None:
            return
        try:
            row["info"].setText(" · ".join(parts))
            row["info"].setToolTip("\n\n".join(tips))
        except RuntimeError:
            pass  # the dialog was closed while the list was loading

    def _refresh_all_models(self) -> None:
        manager = self._provider_manager
        providers = manager.get_all_providers() if manager is not None else []
        if providers:
            self._start(self._run_models_refresh(providers), "refresh_models")

    async def _run_models_refresh(self, providers) -> None:
        self._refresh_models_btn.setEnabled(False)
        for provider in providers:
            row = self._status_rows.get(provider.name)
            if row is not None:
                row["info"].setText("Asking…")
        for provider in providers:
            try:
                await provider.refresh_models()
            except Exception:
                logger.exception("Could not refresh %s models", provider.display_name)
            await self._load_provider_info(provider)
        try:
            self._refresh_models_btn.setEnabled(True)
        except RuntimeError:
            pass  # the dialog was closed while the lists were loading

    def _check_all_providers(self) -> None:
        for name in list(self._status_rows):
            self._check_provider(name)

    def _check_provider(self, provider_name: str) -> None:
        manager = self._provider_manager
        provider = manager.get_provider(provider_name) if manager is not None else None
        row = self._status_rows.get(provider_name)
        if provider is None or row is None:
            return
        row["button"].setEnabled(False)
        row["status"].setText("Checking…")
        row["status"].setToolTip("")
        self._start(self._run_provider_check(provider), "provider_check")

    async def _run_provider_check(self, provider) -> None:
        try:
            health = await provider.check_health()
        except Exception:
            logger.exception("Health check failed for %s", provider.display_name)
            health = None
        row = self._status_rows.get(provider.name)
        if row is None:
            return
        try:
            row["button"].setEnabled(True)
            if health is None:
                row["status"].setText("The check itself failed; see the log")
                return
            _mark, colour = _HEALTH_MARKS[health.state]
            text = health.headline
            if health.ok and health.model:
                from polyglot_ai.core.ai import model_catalog

                text = f"Chat working ({model_catalog.display_name(health.model)} replied)"
            row["dot"].setStyleSheet(f"color: {tc.get(colour)}; font-size: {tc.FONT_LG}px;")
            row["status"].setText(text)
            row["status"].setToolTip(health.explanation)
            row["status"].setStyleSheet(f"font-size: {tc.FONT_SM}px; color: {tc.get(colour)};")
        except RuntimeError:
            return  # the dialog was closed while the check was running
        # The check may have hidden a model or brought one back.
        await self._load_provider_info(provider)

    # ── Save ─────────────────────────────────────────────────────

    def _save_and_close(self) -> None:
        self._save_btn.setEnabled(False)
        self._save_btn.setText("Saving...")
        self._save_task = asyncio.ensure_future(self._save())
        self._save_task.add_done_callback(self._on_save_complete)

    def _on_save_complete(self, task: asyncio.Task) -> None:
        self._save_btn.setEnabled(True)
        self._save_btn.setText("Save Changes")
        try:
            task.result()
        except Exception as exc:
            logger.exception("Failed to save settings")
            QMessageBox.critical(self, "Save Failed", str(exc))
            return
        self.accept()

    async def _save(self) -> None:
        for provider in PROVIDERS:
            key = self._api_inputs[provider["name"]].text().strip()
            if key:
                self._keyring.store_key(provider["name"], key)
            else:
                self._keyring.delete_key(provider["name"])

        await self._settings.set("editor.font_family", self._font_family.currentText())
        await self._settings.set("editor.font_size", self._font_size.value())
        await self._settings.set("editor.tab_size", self._tab_size.value())
        await self._settings.set("editor.word_wrap", self._word_wrap.isChecked())
        await self._settings.set("editor.show_line_numbers", self._show_line_numbers.isChecked())
        await self._settings.set("editor.ai_completions", self._ai_completions.isChecked())
        await self._settings.set("theme", self._theme_combo.currentText())
        await self._settings.set("ui.hidden_panels", self.hidden_panels())
        await self._settings.set("ai.default_model", self._default_model.currentText())
        await self._settings.set("ai.temperature", self._temperature.value() / 10.0)
        await self._settings.set("ai.max_tokens", self._max_tokens.value())
        await self._settings.set("ai.max_tool_rounds", self._max_tool_rounds.value())
        await self._settings.set(
            "ai.max_tool_rounds_total",
            self._max_tool_rounds_total.value(),
        )
        for name, box in self._task_limits.items():
            await self._settings.set("ai." + name, box.value())
        await self._settings.set("ai.completion_check", self._completion_check.isChecked())
        await self._settings.set("ai.task_notes", self._task_notes.isChecked())
        await self._settings.set("ai.system_prompt", self._system_prompt.toPlainText())
        mode = self._context_mode.currentData()
        await self._settings.set("ai.context_mode", mode)
        await self._settings.set("ai.auto_context", mode != "off")
        await self._settings.set("terminal.shell", self._shell_path.text())
        await self._settings.set("terminal.font_size", self._term_font_size.value())
        await self._settings.set("notifications.enabled", self._notifications_enabled.isChecked())
        await self._settings.set(
            "notifications.approve_from_notification",
            self._approve_from_notification.isChecked(),
        )
        from polyglot_ai.core.notifications import clean_allowed_commands

        if self._commands_key:
            await self._settings.set(
                self._commands_key,
                list(
                    clean_allowed_commands(
                        self._allowed_commands.document().toRawText().split("\u2029")
                    )
                ),
            )
        await self._settings.set(
            "notifications.ai_long_response_seconds", self._notify_long_response_secs.value()
        )

        logger.info("Settings saved")
