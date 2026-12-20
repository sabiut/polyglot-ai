"""Chat input widget, its @mention popup and its list of /commands.

Extracted from ``chat_panel.py``. The classes are self-contained —
they communicate back to the panel purely through Qt signals
(``submit_requested``, ``file_dropped``, ``image_pasted``), so the
panel does not need to reach into their internals.
"""

from __future__ import annotations

from PyQt6.QtCore import QPoint, QRect, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPixmap
from PyQt6.QtWidgets import (
    QFrame,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.ui import theme_colors as tc

#: Where a list item keeps its command.
_COMMAND = Qt.ItemDataRole.UserRole
#: Rows shown before the list scrolls.
COMMAND_ROWS = 16


class _CommandRow(QStyledItemDelegate):
    """Draws one command: its name, then what it does in whatever room is left.

    Drawn by hand so a long description is cut with "…" instead of
    widening the list or being wrapped under the name.
    """

    PAD = 10

    def sizeHint(self, option, index) -> QSize:
        return QSize(0, QFontMetrics(option.font).height() + 12)

    def paint(self, painter, option, index) -> None:
        command = index.data(_COMMAND)
        background = QStyleOptionViewItem(option)
        self.initStyleOption(background, index)
        background.text = ""  # the style draws the highlight; the text is drawn below
        style = background.widget.style() if background.widget is not None else None
        if style is not None:
            style.drawControl(
                QStyle.ControlElement.CE_ItemViewItem, background, painter, background.widget
            )
        if command is None:
            return
        painter.save()
        name_font = QFont(option.font)
        name_font.setBold(True)
        name = f"/{command.name}"
        row = option.rect.adjusted(self.PAD, 0, -self.PAD, 0)
        painter.setFont(name_font)
        painter.setPen(QColor(tc.get("text_primary")))
        # One column for every name, so the descriptions line up.
        column = min(QFontMetrics(name_font).horizontalAdvance("/workflow") + 16, row.width())
        painter.drawText(
            QRect(row.left(), row.top(), column, row.height()),
            int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
            QFontMetrics(name_font).elidedText(name, Qt.TextElideMode.ElideRight, column),
        )
        room = row.width() - column
        if room > 24:
            painter.setFont(option.font)
            painter.setPen(QColor(tc.get("text_secondary")))
            painter.drawText(
                QRect(row.left() + column, row.top(), room, row.height()),
                int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                QFontMetrics(option.font).elidedText(
                    command.summary, Qt.TextElideMode.ElideRight, room
                ),
            )
        painter.restore()


class CommandPopup(QFrame):
    """The commands that match what is typed after ``/``, listed above the input.

    A plain child of the window, not a window of its own: it never takes
    the keyboard, so typing carries on in the input, and nothing depends
    on what the desktop lets a popup window do. The input moves the
    selection and chooses; a click chooses too.
    """

    chosen = pyqtSignal(object)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("slashCommands")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setStyleSheet(f"""
            QFrame#slashCommands {{ background: {tc.get("bg_surface_raised")};
                border: 1px solid {tc.get("border_input")}; border-radius: 6px; }}
            QListWidget {{ background: transparent; border: none; outline: none;
                font-size: {tc.FONT_BASE}px; }}
            QListWidget::item {{ border-radius: 3px; }}
            QListWidget::item:hover {{ background: {tc.get("bg_hover")}; }}
            QListWidget::item:selected {{ background: {tc.get("bg_active")}; }}
            QLabel {{ color: {tc.get("text_muted")}; font-size: {tc.FONT_SM}px;
                background: transparent; border: none; padding: 2px 8px; }}
            QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px 1px; }}
            QScrollBar::handle:vertical {{ background: {tc.get("border_input")};
                border-radius: 3px; min-height: 24px; }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: none; }}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(2)
        self.explicit_selection = False
        self._list = QListWidget()
        self._list.setObjectName("slashCommandList")
        # A click must leave the keyboard in the input.
        self._list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list.setItemDelegate(_CommandRow(self._list))
        self._list.setMouseTracking(True)
        self._list.itemClicked.connect(lambda item: self.chosen.emit(item.data(_COMMAND)))
        layout.addWidget(self._list)
        self._hint = QLabel("↑↓ choose · Enter select · Esc close")
        self._hint.setObjectName("slashCommandHint")
        self._hint.setMinimumWidth(0)
        layout.addWidget(self._hint)

    def show_commands(self, commands) -> None:
        """List ``commands``, keeping the selected one selected where it is still there."""
        # Typing a prefix is not a deliberate choice. In particular, backing
        # out of /cl must restore the default for /c and then /.
        before = self.current() if self.isVisible() and self.explicit_selection else None
        self._list.clear()
        for command in commands:
            item = QListWidgetItem()
            item.setData(_COMMAND, command)
            # What a screen reader says, and the whole of what the row may cut short.
            item.setData(Qt.ItemDataRole.AccessibleTextRole, f"{command.usage}: {command.summary}")
            item.setToolTip(f"{command.usage} — {command.summary}")
            self._list.addItem(item)
        names = [command.name for command in commands]
        self.explicit_selection = before is not None and before.name in names
        row = names.index(before.name) if self.explicit_selection else 0
        self._list.setCurrentRow(row if commands else -1)

    def commands(self) -> list:
        return [self._list.item(row).data(_COMMAND) for row in range(self._list.count())]

    def current(self):
        item = self._list.currentItem()
        return item.data(_COMMAND) if item is not None else None

    def move_selection(self, delta: int) -> None:
        """Move up or down, going round at the ends."""
        count = self._list.count()
        if count:
            self.explicit_selection = True
            self._list.setCurrentRow((self._list.currentRow() + delta) % count)

    def fit(self, available: int) -> int:
        """Size the list for its rows within ``available`` pixels; the popup's height.

        Every row is shown when there is room; with less, the list
        scrolls and the selection stays in view.
        """
        row = self._list.sizeHintForRow(0) if self._list.count() else 0
        # Margins, the gap above the hint, the hint, and the frame's border.
        chrome = 8 + 2 + self._hint.sizeHint().height() + 2
        frame = 2 * self._list.frameWidth()
        rows = min(self._list.count(), COMMAND_ROWS, max(1, (available - chrome - frame) // row))
        self._list.setFixedHeight(rows * row + frame)
        self._list.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            if rows >= self._list.count()
            else Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        return rows * row + frame + chrome


class FileMentionPopup(QWidget):
    """Popup for @file mention fuzzy search."""

    file_selected = None  # Set by ChatInput to its insert-mention callback

    def __init__(self, parent=None):
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setStyleSheet(f"""
            QWidget {{ background: {tc.get("bg_surface_raised")}; border: 1px solid {tc.get("border_input")}; border-radius: 6px; }}
            QListWidget {{ background: transparent; border: none; color: {tc.get("text_primary")};
                          font-size: {tc.FONT_BASE}px; font-family: monospace; }}
            QListWidget::item {{ padding: 4px 8px; border-radius: 3px; }}
            QListWidget::item:selected {{ background: {tc.get("bg_active")}; }}
            QListWidget::item:hover {{ background: {tc.get("bg_hover")}; }}
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        self._list = QListWidget()
        self._list.setMaximumHeight(200)
        self._list.itemActivated.connect(self._on_select)
        layout.addWidget(self._list)
        self._files: list[str] = []

    def set_files(self, files: list[str]) -> None:
        self._files = files

    def update_filter(self, query: str) -> None:
        self._list.clear()
        q = query.lower()
        matches = [f for f in self._files if q in f.lower()][:15]
        for m in matches:
            self._list.addItem(m)
        if matches:
            self._list.setCurrentRow(0)

    def _on_select(self, item) -> None:
        if self.file_selected:
            self.file_selected(item.text())
        self.hide()

    def select_current(self) -> None:
        item = self._list.currentItem()
        if item:
            self._on_select(item)

    def move_selection(self, delta: int) -> None:
        row = self._list.currentRow() + delta
        row = max(0, min(row, self._list.count() - 1))
        self._list.setCurrentRow(row)


class ChatInput(QTextEdit):
    """Text input with Enter-to-send, drag-drop files, clipboard paste, and @mention."""

    submit_requested = pyqtSignal()
    file_dropped = pyqtSignal(str)
    image_pasted = pyqtSignal(QPixmap)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self._mention_popup = FileMentionPopup(self)
        self._mention_popup.file_selected = self._insert_mention
        self._mention_start = -1  # cursor pos where @ was typed
        self._project_files: list[str] = []
        self._commands: tuple = ()
        self._command_popup: CommandPopup | None = None
        # Esc closes the list for the command being typed; it comes back
        # for the next one, once the input no longer starts with "/".
        self._commands_dismissed = False
        # Only typing opens the list: text the app puts in the input doesn't.
        self._typing = False
        self.textChanged.connect(self._refresh_commands)

    def set_project_files(self, files: list[str]) -> None:
        """Update available files for @mention."""
        self._project_files = files
        self._mention_popup.set_files(files)

    # ── The list of /commands ──

    def set_commands(self, commands) -> None:
        """The commands offered when the input starts with ``/``."""
        self._commands = tuple(commands)

    def commands_showing(self) -> bool:
        return self._command_popup is not None and self._command_popup.isVisible()

    def _command_matches(self) -> list:
        """The commands that start with what is typed, while only a command is typed.

        The whole input after the ``/`` must be the start of a name, so a
        space after the command, a path or a ``/`` later in a sentence
        match nothing.
        """
        text = self.toPlainText()
        if not text.startswith("/"):
            return []
        typed = text[1:].lower()
        return [command for command in self._commands if command.name.startswith(typed)]

    def _refresh_commands(self) -> None:
        if not self.toPlainText().startswith("/"):
            self._commands_dismissed = False
        matches = [] if self._commands_dismissed else self._command_matches()
        if not matches or not (self._typing or self.commands_showing()):
            self._hide_commands()
            return
        popup = self._command_popup
        host = self.window()
        if popup is None:
            popup = self._command_popup = CommandPopup(host)
            popup.chosen.connect(lambda command: self._choose_command(command, run=True))
        elif popup.parent() is not host:  # the panel moved to another window
            popup.setParent(host)
        popup.show_commands(matches)
        # Above the input, as wide as it is, and never taller than the
        # room there: it must not cover what is being typed.
        top_left = self.mapTo(host, QPoint(0, 0)) if host is not self else QPoint(0, 0)
        height = popup.fit(max(0, top_left.y() - 8))
        popup.setGeometry(top_left.x(), top_left.y() - height - 4, self.width(), height)
        popup.show()
        popup.raise_()

    def _hide_commands(self) -> None:
        if self._command_popup is not None:
            self._command_popup.hide()

    def _choose_command(self, command, *, run: bool) -> None:
        """Put ``command`` in the input; send it at once when nothing can follow it.

        A command that takes details (a branch, a task, a message) is
        filled in with a space after it, ready for them; Enter sends it.
        """
        if command is None:
            return
        self._hide_commands()
        if run and not command.arguments:
            self.setPlainText(f"/{command.name}")
            self.submit_requested.emit()
            return
        self.setPlainText(f"/{command.name} ")
        cursor = self.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        self.setTextCursor(cursor)
        self.setFocus()

    def _command_key(self, event) -> bool:
        """Keys the list takes while it is open. True when the key was used."""
        popup = self._command_popup
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self._commands_dismissed = True
            popup.hide()
            return True
        if key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
            popup.move_selection(1 if key == Qt.Key.Key_Down else -1)
            return True
        if key == Qt.Key.Key_Tab:
            self._choose_command(popup.current(), run=False)
            return True
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
            event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            current = popup.current()
            typed = self.toPlainText()[1:].lower()
            if current is None or typed == current.name:
                # The whole command is typed already: Enter sends it, as always.
                popup.hide()
                return False
            # An automatically highlighted /clear requires a second Enter.
            self._choose_command(current, run=current.name != "clear" or popup.explicit_selection)
            return True
        return False

    def focusOutEvent(self, event):
        self._hide_commands()
        super().focusOutEvent(event)

    def hideEvent(self, event):
        self._hide_commands()
        super().hideEvent(event)

    def keyPressEvent(self, event):
        if self.commands_showing() and self._command_key(event):
            return
        self._typing = True
        try:
            self._key_pressed(event)
        finally:
            self._typing = False

    def _key_pressed(self, event):
        # Handle mention popup navigation
        if self._mention_popup.isVisible():
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._mention_popup.select_current()
                return
            if event.key() == Qt.Key.Key_Escape:
                self._mention_popup.hide()
                return
            if event.key() == Qt.Key.Key_Down:
                self._mention_popup.move_selection(1)
                return
            if event.key() == Qt.Key.Key_Up:
                self._mention_popup.move_selection(-1)
                return
            if event.key() == Qt.Key.Key_Tab:
                self._mention_popup.select_current()
                return

        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                super().keyPressEvent(event)
            else:
                self.submit_requested.emit()
            return

        super().keyPressEvent(event)

        # Check for @ trigger
        text = self.toPlainText()
        cursor_pos = self.textCursor().position()
        if event.text() == "@" and self._project_files:
            self._mention_start = cursor_pos
            self._show_mention_popup("")
        elif self._mention_popup.isVisible() and self._mention_start >= 0:
            # Update filter as user types after @
            if cursor_pos > self._mention_start:
                query = text[self._mention_start : cursor_pos]
                self._show_mention_popup(query)
            else:
                self._mention_popup.hide()

    def _show_mention_popup(self, query: str) -> None:
        self._mention_popup.update_filter(query)
        # Position above the cursor
        cursor_rect = self.cursorRect()
        pos = self.mapToGlobal(cursor_rect.topLeft())
        self._mention_popup.setFixedWidth(min(400, self.width()))
        self._mention_popup.move(pos.x(), pos.y() - self._mention_popup.sizeHint().height() - 4)
        self._mention_popup.show()

    def _insert_mention(self, filepath: str) -> None:
        """Replace @query with @filepath."""
        cursor = self.textCursor()
        # Select from @ to current position
        cursor.setPosition(self._mention_start - 1)  # -1 for the @ char
        cursor.setPosition(
            cursor.position() + (self.textCursor().position() - self._mention_start + 1),
            cursor.MoveMode.KeepAnchor,
        )
        cursor.insertText(f"@{filepath} ")
        self.setTextCursor(cursor)
        self._mention_start = -1

    def canInsertFromMimeData(self, source):
        return source.hasImage() or source.hasUrls() or source.hasText()

    def insertFromMimeData(self, source):
        """Handle paste — images from clipboard, files from drag."""
        if source.hasImage():
            image = source.imageData()
            if image:
                pixmap = QPixmap.fromImage(image)
                if not pixmap.isNull():
                    self.image_pasted.emit(pixmap)
                    return

        if source.hasUrls():
            for url in source.urls():
                if url.isLocalFile():
                    self.file_dropped.emit(url.toLocalFile())
            return

        # Fall back to text
        super().insertFromMimeData(source)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dropEvent(self, event):
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    self.file_dropped.emit(url.toLocalFile())
            event.acceptProposedAction()
        else:
            super().dropEvent(event)
