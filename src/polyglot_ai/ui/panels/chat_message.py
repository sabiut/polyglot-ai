"""Single chat message widget — clean, modern chat design."""

from __future__ import annotations

from html import escape
from pathlib import Path
from .chat_markdown import ChatMarkdown, project_path
from .chat_snippets import handle_snippet

from PyQt6.QtCore import QEvent, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QPainter
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QApplication,
    QGraphicsOpacityEffect,
    QSizePolicy,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.ui import theme_colors as tc


#: Where a message's text starts, from the transcript's edge. Buttons and
#: notes under a message start there too.
TEXT_LEFT = 10


class AvatarWidget(QWidget):
    """Small colored circle with an initial letter."""

    def __init__(self, letter: str, color: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._letter = letter
        self._color = QColor(color)
        self.setFixedSize(28, 28)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(self._color)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(0, 0, 28, 28, 6, 6)
        painter.setPen(QColor(tc.get("text_on_accent")))
        font = QFont("sans-serif", 12, QFont.Weight.Bold)
        painter.setFont(font)
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._letter)
        painter.end()


class ChatMessage(QWidget):
    """A single message row in the chat — avatar + content."""

    def __init__(
        self,
        role: str,
        content: str = "",
        model: str | None = None,
        parent: QWidget | None = None,
        *,
        project_root=None,
    ) -> None:
        super().__init__(parent)
        self._role = role
        self.markdown = ChatMarkdown(project_root)
        self._model = model
        self.on_pin = None
        self._content = content
        # Collapsible "thinking" panel — built lazily the first time a
        # reasoning delta arrives (only assistant messages ever get one).
        self._content_col: QVBoxLayout | None = None
        self._reasoning_toggle: QToolButton | None = None
        self._reasoning_view: QTextBrowser | None = None
        self._reasoning_buffer = ""
        # Throttle markdown re-renders during streaming so the GUI stays
        # responsive.  Instead of re-rendering on every token, we buffer
        # incoming text and flush at most every 80 ms.
        self._render_dirty = False
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(80)
        self._render_timer.timeout.connect(self._flush_render)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        self.setStyleSheet("background: transparent;")

        _icon_btn_style = """
            QPushButton {
                background-color: transparent; border: none;
                border-radius: 5px; padding: 3px;
            }
            QPushButton:hover { background-color: rgba(255,255,255,0.1); }
        """

        is_user = role == "user"
        self._is_user = is_user

        # Outer layout — minimal margins so text uses full width
        outer = QHBoxLayout(self)
        outer.setContentsMargins(4, 12 if is_user else 3, 4, 3)
        outer.setSpacing(0)

        if is_user:
            # ── User message: right-aligned bubble ──
            outer.addStretch()

            # For short messages use a compact bubble, for long ones go wider
            self._is_long = len(content) > 200 or content.count("\n") > 3

            bubble = QWidget()
            if self._is_long:
                # Long/pasted content: wider card with subtle left border
                bubble.setStyleSheet(
                    f"QWidget {{ background-color: {tc.get('bg_user_bubble_long')}; border-radius: 12px; "
                    f"border-left: 3px solid {tc.get('accent_primary')}; }}"
                )
            else:
                bubble.setStyleSheet(
                    f"QWidget {{ background-color: {tc.get('bg_user_bubble')}; border-radius: 18px; }}"
                )
            bubble_layout = QVBoxLayout(bubble)
            bubble_layout.setContentsMargins(14, 10, 14, 10)
            bubble_layout.setSpacing(0)

            self._content_label = QTextBrowser()
            self._content_label.setReadOnly(True)
            self._content_label.setOpenExternalLinks(False)
            self._content_label.setFrameShape(QTextBrowser.Shape.NoFrame)
            self._content_label.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._content_label.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self._content_label.setSizePolicy(
                QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum
            )
            # Dynamic max-width: ~70% of parent for long, ~55% for short,
            # with sensible floor/ceiling so it works on any screen size
            self._update_bubble_max_width()
            self._content_label.setStyleSheet(
                f"QTextBrowser {{ color: {tc.get('text_user_msg')}; font-size: {tc.FONT_BASE}px; background: transparent; "
                "border: none; padding: 0px; font-family: -apple-system, 'Segoe UI', sans-serif; "
                "line-height: 145%; }"
            )
            self._connect_browser()
            self._content_label.document().contentsChanged.connect(self._resize_content)
            if content:
                self._set_content(content)
            bubble_layout.addWidget(self._content_label)
            self._bubble = bubble
            outer.addWidget(bubble)

            # Edit & resend, tucked against the bubble. The panel side
            # (``on_edit`` → ``_edit_and_resend``) has existed all
            # along; the button that triggers it was never built.
            edit_btn = self._make_icon_btn("edit", "Edit & resend", self._on_edit)
            edit_btn.setIcon(self._create_edit_icon())
            outer.addWidget(edit_btn, alignment=Qt.AlignmentFlag.AlignBottom)

        else:
            # ── AI / System / Tool message: clean left-aligned ──
            content_col = QVBoxLayout()
            content_col.setSpacing(2)
            content_col.setContentsMargins(2, 0, 0, 0)
            # Kept so a reasoning panel can be inserted above the content
            # if the model streams extended-thinking output.
            self._content_col = content_col

            # Content
            self._content_label = QTextBrowser()
            self._content_label.setReadOnly(True)
            self._content_label.setOpenExternalLinks(False)
            self._content_label.setFrameShape(QTextBrowser.Shape.NoFrame)
            self._content_label.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._content_label.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self._content_label.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
            )
            self._content_label.setStyleSheet(
                f"QTextBrowser {{ color: {tc.get('text_ai_msg')}; font-size: {tc.FONT_LG}px; background: transparent; "
                "border: none; padding: 0px; font-family: -apple-system, 'Segoe UI', 'Helvetica Neue', sans-serif; "
                "line-height: 150%; }"
                f"QTextBrowser a {{ color: {tc.get('text_link')}; text-decoration: none; }}"
            )
            self._connect_browser()
            self._content_label.document().contentsChanged.connect(self._resize_content)
            if content:
                self._set_content(content)
            content_col.addWidget(self._content_label)

            # Emphasize actions on hover and keyboard focus
            if role == "assistant":
                action_widget = QWidget()
                action_widget.setStyleSheet("background: transparent;")
                self._action_bar = QHBoxLayout(action_widget)
                self._action_bar.setContentsMargins(0, 2, 0, 0)
                self._action_bar.setSpacing(1)
                self._action_bar.addWidget(
                    self._make_icon_btn("copy", "Copy", self._copy_to_clipboard)
                )
                self._action_bar.addWidget(
                    self._make_icon_btn("thumbs_up", "Good response", self._on_thumbs_up)
                )
                self._action_bar.addWidget(
                    self._make_icon_btn("thumbs_down", "Bad response", self._on_thumbs_down)
                )
                self._action_bar.addWidget(
                    self._make_icon_btn("regenerate", "Regenerate", self._on_regenerate)
                )
                self._copy_btn = self._action_bar.itemAt(0).widget()
                self.bookmark = QToolButton()
                self.bookmark.setText("☆")
                self.bookmark.setCheckable(True)
                self.bookmark.setToolTip("Bookmark response")
                self.bookmark.toggled.connect(self._toggle_bookmark)
                self._action_bar.addWidget(self.bookmark)
                self._action_bar.addStretch()
                self._meta = QLabel()
                self._meta.setTextFormat(Qt.TextFormat.PlainText)
                self._meta.setStyleSheet(f"color:{tc.get('text_primary')};font-size:{tc.FONT_SM}px")
                self._meta.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                self._action_bar.addWidget(self._meta, 2)
                self._effect = QGraphicsOpacityEffect(action_widget)
                action_widget.setGraphicsEffect(self._effect)
                self._effect.setOpacity(0.75)
                for child in action_widget.findChildren(QWidget):
                    child.installEventFilter(self)
                self._action_widget = action_widget
                self.set_usage()
                content_col.addWidget(action_widget)

            outer.addLayout(content_col, stretch=1)

        # Callbacks set by the chat panel
        self.snippet_guard = None
        self.on_apply_code = None
        self.on_run_command = None
        self.on_regenerate = None
        self.on_edit = None  # Called with (message_widget, content) for user edit & resend
        self.on_fork = None  # Called with (message_widget) to fork conversation from this point
        self.message_db_id: int | None = None  # DB id set by chat panel for forking

    def _toggle_bookmark(self, checked):
        self.bookmark.setText("★" if checked else "☆")
        self._refresh_actions()

    def _refresh_actions(self):
        if hasattr(self, "_action_widget"):
            focused = self._action_widget.isAncestorOf(QApplication.focusWidget())
            self._effect.setOpacity(
                1 if focused or self.underMouse() or self.bookmark.isChecked() else 0.75
            )

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            self._refresh_actions()
        return super().eventFilter(watched, event)

    def enterEvent(self, event):
        self._refresh_actions()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._refresh_actions()
        super().leaveEvent(event)

    def set_usage(self, incoming=None, outgoing=None, *, interim=False, complete=False):
        self._action_widget.setHidden(interim)
        fields = [self._model] if self._model else []
        if incoming is not None:
            fields.append(f"{incoming:,} in")
        if outgoing is not None:
            fields.append(f"{outgoing:,} out")
        self._meta.setText(" · ".join(fields))
        self._meta.setToolTip(self._meta.text())
        self.markdown.actions = complete and not interim
        if self.markdown.actions and self.markdown.snippets:
            self._set_content(self._content)

    def _connect_browser(self):
        browser = self._content_label
        browser.setOpenLinks(False)
        browser.anchorClicked.connect(self._on_link_clicked)
        browser.highlighted.connect(self._preview_link)
        browser.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        browser.customContextMenuRequested.connect(self._context_menu)

    def current_root(self):
        explorer = getattr(self.window(), "file_explorer", None)
        root = getattr(explorer, "project_root", None)
        return Path(root) if root else None

    def _reference(self, key):
        ref = self.markdown.refs.get(key)
        if ref and self.current_root() == self.markdown.root:
            name, line = ref
            path = project_path(self.markdown.root, name)
            if path and path.exists():
                return path, line
        return None, None

    def _preview_link(self, url):
        from polyglot_ai.core.context_files import read_source

        path, line = self._reference(url.toString())
        tip = ""
        if path:
            tip = str(path)
            if path.is_file():
                source = read_source(path, self.markdown.root, any_type=True)
                if source:
                    start = (line or 1) - 1
                    tip += "\n" + "\n".join(source.splitlines()[start : start + 4])[:400]
        elif url.scheme() in ("http", "https"):
            tip = url.toString()
        self._content_label.viewport().setToolTip("<pre>" + escape(tip) + "</pre>" if tip else "")

    def _context_menu(self, pos):
        browser = self._content_label
        key = browser.anchorAt(pos)
        path, _ = self._reference(key)
        menu = browser.createStandardContextMenu()
        if path:
            name = path.relative_to(self.markdown.root).as_posix()
            menu.addAction("Copy relative path", lambda: QApplication.clipboard().setText(name))
            if path.is_file() and self.on_pin:
                menu.addAction("Pin to project context", lambda: self.on_pin(name))
        menu.exec(browser.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _on_link_clicked(self, url) -> None:
        """Prompt user before opening external links from AI output."""
        from PyQt6.QtWidgets import QMessageBox
        from PyQt6.QtGui import QDesktopServices

        url_str = url.toString()
        if url_str in self.markdown.snippets:
            handle_snippet(self, *self.markdown.snippets[url_str])
            return
        path, line = self._reference(url_str)
        if path:
            window = self.window()
            if path.is_dir():
                window.file_explorer.reveal_path(path)
            elif hasattr(window, "editor_panel"):
                window.editor_panel.open_file_at(path, line)
            return
        # Only allow http/https — block file://, javascript:, data:, etc.
        if not url_str.startswith(("http://", "https://")):
            return
        reply = QMessageBox.question(
            self,
            "Open Link",
            f"Open this link in your browser?\n\n{url_str[:200]}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            QDesktopServices.openUrl(url)

    def _set_content(self, content: str) -> None:
        html = self.markdown.render(content)
        self._content_label.setHtml(html)
        self._resize_content()

    def _resize_content(self) -> None:
        """Resize the text browser to exactly fit its content — no scrollbar."""
        doc = self._content_label.document()
        # Use the widget width, not viewport (which can be 0 or too small)
        available = self._content_label.width()
        if available < 100:
            # Before first layout — use parent width as best guess
            p = self._content_label.parentWidget()
            while p and p.width() < 100:
                p = p.parentWidget()
            available = (p.width() - 40) if p else 800
        # Account for margins/padding
        text_width = max(available - 8, 100)
        doc.setTextWidth(text_width)
        doc_height = int(doc.size().height()) + 4
        if doc.size().width() > available:
            doc_height += self._content_label.horizontalScrollBar().sizeHint().height()
        self._content_label.setMinimumHeight(doc_height)
        self._content_label.setMaximumHeight(doc_height)

    def _make_icon_btn(self, icon_type: str, tooltip: str, callback) -> QWidget:
        """Create a small icon button for the action bar."""
        from PyQt6.QtWidgets import QPushButton

        btn = QPushButton()
        btn.setFixedSize(28, 28)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip(tooltip)
        btn.setIcon(self._draw_action_icon(icon_type))
        btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: none; border-radius: 5px; padding: 4px;
            }}
            QPushButton:hover {{ background-color: {tc.get("bg_hover")}; }}
        """)
        btn.clicked.connect(callback)
        return btn

    @staticmethod
    def _draw_action_icon(icon_type: str):
        """Draw small action icons matching ChatGPT style."""
        from PyQt6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap

        size = 16
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(tc.get("text_muted")))
        pen.setWidthF(1.3)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        if icon_type == "copy":
            painter.drawRoundedRect(4, 1, 9, 11, 1.5, 1.5)
            painter.drawRoundedRect(2, 4, 9, 11, 1.5, 1.5)
        elif icon_type == "thumbs_up":
            # Thumb up
            painter.drawLine(4, 14, 4, 9)
            painter.drawLine(4, 9, 6, 5)
            painter.drawLine(6, 5, 8, 3)
            painter.drawLine(8, 3, 9, 5)
            painter.drawLine(9, 5, 13, 5)
            painter.drawLine(13, 5, 13, 10)
            painter.drawLine(13, 10, 7, 10)
            painter.drawLine(7, 10, 4, 14)
            painter.drawLine(1, 9, 1, 14)
            painter.drawLine(1, 14, 4, 14)
            painter.drawLine(1, 9, 4, 9)
        elif icon_type == "thumbs_down":
            # Thumb down (flipped)
            painter.drawLine(4, 2, 4, 7)
            painter.drawLine(4, 7, 6, 11)
            painter.drawLine(6, 11, 8, 13)
            painter.drawLine(8, 13, 9, 11)
            painter.drawLine(9, 11, 13, 11)
            painter.drawLine(13, 11, 13, 6)
            painter.drawLine(13, 6, 7, 6)
            painter.drawLine(7, 6, 4, 2)
            painter.drawLine(1, 2, 1, 7)
            painter.drawLine(1, 7, 4, 7)
            painter.drawLine(1, 2, 4, 2)
        elif icon_type == "regenerate":
            # Circular arrow
            from PyQt6.QtCore import QRectF

            painter.drawArc(QRectF(3, 3, 10, 10), 30 * 16, 300 * 16)
            # Arrow head
            painter.drawLine(11, 2, 13, 5)
            painter.drawLine(13, 5, 10, 5)

        painter.end()
        return QIcon(pixmap)

    def _on_thumbs_up(self) -> None:
        """User liked this response."""
        if hasattr(self, "_action_bar"):
            # Brief feedback
            for i in range(self._action_bar.count()):
                w = self._action_bar.itemAt(i).widget()
                if w and w.toolTip() == "Good response":
                    w.setStyleSheet(
                        "QPushButton { background: transparent; border: none; "
                        "border-radius: 5px; padding: 4px; } "
                        f"QPushButton {{ background-color: {tc.get('bg_feedback_pos')}; }}"
                    )
                    break

    def _on_thumbs_down(self) -> None:
        """User disliked this response."""
        if hasattr(self, "_action_bar"):
            for i in range(self._action_bar.count()):
                w = self._action_bar.itemAt(i).widget()
                if w and w.toolTip() == "Bad response":
                    w.setStyleSheet(
                        "QPushButton { background: transparent; border: none; "
                        "border-radius: 5px; padding: 4px; } "
                        f"QPushButton {{ background-color: {tc.get('bg_feedback_neg')}; }}"
                    )
                    break

    def _on_regenerate(self) -> None:
        """Request regeneration."""
        if self.on_regenerate:
            self.on_regenerate()

    def _on_edit(self) -> None:
        """Request edit & resend for this user message."""
        if self.on_edit:
            self.on_edit(self, self._content)

    @staticmethod
    def _create_edit_icon():
        """Draw a pencil/edit icon."""
        from PyQt6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap

        size = 16
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(tc.get("text_tertiary")))
        pen.setWidthF(1.3)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        # Pencil body (diagonal line)
        painter.drawLine(3, 13, 12, 4)
        # Pencil tip
        painter.drawLine(12, 4, 13, 3)
        painter.drawLine(13, 3, 14, 4)
        painter.drawLine(14, 4, 12, 4)
        # Pencil base
        painter.drawLine(3, 13, 2, 14)
        painter.drawLine(2, 14, 3, 13)
        painter.end()
        return QIcon(pixmap)

    @staticmethod
    def _create_copy_icon():
        """Draw a clipboard/copy icon."""
        from PyQt6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap

        size = 16
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(tc.get("text_tertiary")))
        pen.setWidthF(1.3)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        # Back rectangle (slightly offset)
        painter.drawRoundedRect(4, 1, 9, 11, 1.5, 1.5)
        # Front rectangle
        painter.drawRoundedRect(2, 4, 9, 11, 1.5, 1.5)
        painter.end()
        return QIcon(pixmap)

    @staticmethod
    def _create_check_icon():
        """Draw a checkmark icon for 'copied' feedback."""
        from PyQt6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap

        size = 16
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(tc.get("accent_success_muted")))
        pen.setWidthF(2.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        # Checkmark
        painter.drawLine(3, 8, 6, 12)
        painter.drawLine(6, 12, 13, 4)
        painter.end()
        return QIcon(pixmap)

    def _copy_to_clipboard(self) -> None:
        """Copy the raw message text to clipboard."""
        from PyQt6.QtWidgets import QApplication

        clipboard = QApplication.clipboard()
        if clipboard:
            clipboard.setText(self._content)
            if hasattr(self, "_copy_btn"):
                self._copy_btn.setIcon(self._create_check_icon())
                self._copy_btn.setToolTip("Copied!")
                from PyQt6.QtCore import QTimer

                QTimer.singleShot(1500, self._restore_copy_icon)

    def _restore_copy_icon(self) -> None:
        if hasattr(self, "_copy_btn"):
            self._copy_btn.setIcon(self._create_copy_icon())
            self._copy_btn.setToolTip("Copy to clipboard")

    def contextMenuEvent(self, event) -> None:
        from PyQt6.QtWidgets import QMenu

        menu = QMenu(self)
        menu.setStyleSheet(f"""
            QMenu {{ background: {tc.get("bg_surface_overlay")}; border: 1px solid {tc.get("border_menu")}; color: {tc.get("text_primary")}; font-size: {tc.FONT_MD}px; padding: 4px 0; }}
            QMenu::item {{ padding: 4px 20px; }}
            QMenu::item:selected {{ background: {tc.get("bg_active")}; }}
        """)
        copy_act = menu.addAction("Copy")
        copy_act.triggered.connect(self._copy_to_clipboard)
        if self.on_fork and self.message_db_id:
            fork_act = menu.addAction("Fork from here")
            fork_act.triggered.connect(lambda: self.on_fork(self))
        menu.exec(event.globalPos())

    def _update_bubble_max_width(self) -> None:
        """Set user-bubble max-width as a fraction of the available width."""
        if not getattr(self, "_is_user", False):
            return
        # Walk up to find a parent with meaningful width
        parent_w = 0
        p = self.parentWidget()
        while p and p.width() < 200:
            p = p.parentWidget()
        if p:
            parent_w = p.width()
        if parent_w < 300:
            parent_w = 800  # fallback before first layout

        is_long = getattr(self, "_is_long", False)
        ratio = 0.70 if is_long else 0.55
        max_w = max(280, min(int(parent_w * ratio), 900))
        self._content_label.setMaximumWidth(max_w)

    def resizeEvent(self, event) -> None:
        """Recalculate content height and bubble width when widget resizes."""
        super().resizeEvent(event)
        self._update_bubble_max_width()
        self._resize_content()

    def restart_reply(self) -> None:
        """Clear an interrupted attempt before displaying its replacement."""
        self.set_final_content("")
        self._reasoning_buffer = ""
        if self._reasoning_view:
            self._reasoning_view.clear()
            self._reasoning_toggle.setChecked(False)
            self._reasoning_toggle.hide()

    def append_content(self, text: str) -> None:
        """Buffer streaming chunks and render at most every 80 ms.

        Without throttling, every single token triggers a full
        markdown→HTML conversion + QTextBrowser reflow which blocks the
        Qt event loop and causes "not responding" on long responses.
        """
        self._content += text
        self._render_dirty = True
        if not self._render_timer.isActive():
            self._render_timer.start()

    def _flush_render(self) -> None:
        """Actually re-render the accumulated content."""
        if self._render_dirty:
            self._render_dirty = False
            self._set_content(self._content)

    def append_reasoning(self, text: str) -> None:
        """Stream extended-thinking / reasoning text into a collapsible panel.

        No-op for user/system rows. The panel is built on first use and
        sits above the answer, collapsed by default so it doesn't crowd
        out the response. Used for Claude's extended thinking and any
        other provider that exposes chain-of-thought summaries.
        """
        if self._is_user or not text or self._content_col is None:
            return
        if self._reasoning_view is None:
            self._build_reasoning_ui()
        self._reasoning_toggle.show()
        self._reasoning_buffer += text
        self._reasoning_view.setPlainText(self._reasoning_buffer)
        # Grow the panel to fit, capped so a long chain-of-thought scrolls
        # rather than pushing the answer off-screen.
        doc_h = int(self._reasoning_view.document().size().height()) + 8
        self._reasoning_view.setFixedHeight(min(max(doc_h, 24), 220))

    def _build_reasoning_ui(self) -> None:
        toggle = QToolButton()
        toggle.setText("Thinking")
        toggle.setCheckable(True)
        toggle.setChecked(False)
        toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        toggle.setStyleSheet(
            f"QToolButton {{ background: transparent; color: {tc.get('text_secondary')}; border: none; "
            f"font-size: {tc.FONT_MD}px; font-style: italic; padding: 2px 0; text-align: left; }}"
            f"QToolButton:hover {{ color: {tc.get('text_primary')}; }}"
        )

        view = QTextBrowser()
        view.setReadOnly(True)
        view.setFrameShape(QTextBrowser.Shape.NoFrame)
        view.setVisible(False)
        view.setStyleSheet(
            f"QTextBrowser {{ color: {tc.get('text_secondary')}; font-size: {tc.FONT_MD}px; background: {tc.get('bg_input_deep')}; "
            f"border-left: 2px solid {tc.get('border_card')}; border-radius: 4px; padding: 6px 8px; "
            "font-family: -apple-system, 'Segoe UI', sans-serif; line-height: 140%; }"
        )
        toggle.toggled.connect(view.setVisible)

        # Insert above the answer (content label is at index 0 in the column).
        self._content_col.insertWidget(0, view)
        self._content_col.insertWidget(0, toggle)
        self._reasoning_toggle = toggle
        self._reasoning_view = view

    def set_final_content(self, content: str) -> None:
        self._render_timer.stop()
        self._render_dirty = False
        self._content = content
        self._set_content(content)

    @property
    def content(self) -> str:
        return self._content
