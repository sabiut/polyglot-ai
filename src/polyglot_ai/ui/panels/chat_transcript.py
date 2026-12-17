"""Transcript navigation and compact tool results."""

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QKeySequence, QShortcut, QTextCursor
from PyQt6.QtWidgets import (
    QWidget,
    QPushButton,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QHBoxLayout,
    QPlainTextEdit,
    QLineEdit,
)

from polyglot_ai.ui import theme_colors as tc
from .chat_message import ChatMessage


class Transcript(QScrollArea):
    def __init__(self):
        super().__init__()
        self.following = True
        self.latest = QPushButton("↓ Latest", self.viewport())
        self.latest.clicked.connect(self.resume)
        self.latest.hide()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._follow)
        bar = self.verticalScrollBar()
        bar.valueChanged.connect(self._position_changed)
        bar.rangeChanged.connect(self.request_scroll)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.latest.adjustSize()
        self.latest.move(
            self.viewport().width() - self.latest.width() - 16,
            self.viewport().height() - self.latest.height() - 12,
        )

    def _position_changed(self, value):
        self.following = self.verticalScrollBar().maximum() - value <= 20
        self.latest.setVisible(not self.following)
        self.latest.raise_()

    def request_scroll(self, *_):
        if self.following and not self._timer.isActive():
            self._timer.start(25)

    def _follow(self):
        bar = self.verticalScrollBar()
        if self.following and not bar.isSliderDown():
            bar.setValue(bar.maximum())

    def resume(self):
        self.following = True
        self.latest.hide()
        self._follow()
        self.request_scroll()


class ToolActivity(QWidget):
    def __init__(self):
        super().__init__()
        self.count = self.failed = 0
        self.seconds = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 2, 6, 2)
        self.toggle = QPushButton()
        self.toggle.setCheckable(True)
        self.setStyleSheet(f"""
            QPushButton {{ text-align:left; border:none; padding:4px;
                background:transparent; color:{tc.get("text_secondary")}; }}
            QPushButton:hover, QPushButton:focus {{ background:{tc.get("bg_hover_subtle")}; color:{tc.get("text_primary")}; }}
        """)
        layout.addWidget(self.toggle)
        self.details = QWidget()
        self.rows = QVBoxLayout(self.details)
        self.rows.setContentsMargins(8, 0, 0, 0)
        layout.addWidget(self.details)
        self.details.hide()
        self.toggle.toggled.connect(self._expand)

    def _expand(self, checked):
        self.details.setVisible(checked)
        self.toggle.setText(("▾ " if checked else "▸ ") + self.summary)

    def add(self, html, failed, arguments, result, elapsed):
        self.count += 1
        self.failed += int(failed)
        self.seconds += elapsed or 0
        self.summary = f"{self.count} tool call" + ("s" if self.count != 1 else "")
        if elapsed is not None:
            self.summary += f" · {self.seconds:.1f}s"
        if self.failed:
            self.summary += f" · {self.failed} failed"
            self.toggle.setStyleSheet(f"color:{tc.get('accent_error')}")
        line = QHBoxLayout()
        button = QPushButton("Details")
        button.setCheckable(True)
        label = QLabel()
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setText(html + (f" · {elapsed:.2f}s" if elapsed is not None else ""))
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        if failed:
            label.setStyleSheet(f"color:{tc.get('accent_error')}")
        line.addWidget(label, 1)
        line.addWidget(button)
        self.rows.addLayout(line)
        holder = QVBoxLayout()
        self.rows.addLayout(holder)

        def bounded(value):
            return value[:16000] + ("\n… truncated" if len(value) > 16000 else "")

        text = f"Arguments\n{bounded(arguments)}\n\nOutput\n{bounded(result)}"

        def expand(checked):
            if not holder.count():
                view = QPlainTextEdit()
                view.setPlainText(text)
                view.setReadOnly(True)
                view.setFixedHeight(155)
                holder.addWidget(view)
            holder.itemAt(0).widget().setVisible(checked)

        button.toggled.connect(expand)
        if failed:
            self.toggle.setChecked(True)
        self._expand(self.toggle.isChecked())


class TranscriptSearch(QWidget):
    def __init__(self, panel):
        super().__init__()
        self.panel = panel
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 2, 8, 2)
        self.query = QLineEdit()
        self.query.setPlaceholderText("Find in chat")
        self.query.setClearButtonEnabled(True)
        self.query.returnPressed.connect(self.find)
        self.query.textChanged.connect(self.reset)
        layout.addWidget(self.query)
        self.status = QLabel()
        layout.addWidget(self.status)
        self.star = QPushButton("★")
        self.star.setCheckable(True)
        self.star.setToolTip("Bookmarked responses only")
        self.star.clicked.connect(self.reset)
        layout.addWidget(self.star)
        for title, tip, callback in [
            ("↑", "Previous", lambda: self.find(True)),
            ("↓", "Next", lambda: self.find()),
            ("×", "Close", self.close_search),
        ]:
            button = QPushButton(title)
            button.setToolTip(tip)
            button.setFixedWidth(28)
            button.clicked.connect(callback)
            layout.addWidget(button)
        self.escape = QShortcut(QKeySequence("Escape"), self)
        self.escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.escape.activated.connect(self.close_search)
        self.current = None
        self.hide()

    def open_search(self):
        self.show()
        self.query.setFocus()
        self.query.selectAll()

    def reset(self):
        if self.current:
            browser = self.current._content_label
            cursor = browser.textCursor()
            cursor.clearSelection()
            browser.setTextCursor(cursor)
        self.current = None
        self.status.clear()

    def close_search(self):
        self.reset()
        self.hide()
        self.panel._input.setFocus()

    def find(self, backward=False):
        layout = self.panel._message_layout
        query = self.query.text()
        matches = []
        selected = None
        for i in range(layout.count()):
            msg = layout.itemAt(i).widget()
            if not isinstance(msg, ChatMessage) or msg.isHidden():
                continue
            if self.star.isChecked() and not (
                hasattr(msg, "bookmark") and msg.bookmark.isChecked()
            ):
                continue
            doc = msg._content_label.document()
            cursor = doc.find(query) if query else QTextCursor(doc)
            while not cursor.isNull():
                if (
                    msg is self.current
                    and cursor.position() == msg._content_label.textCursor().position()
                ):
                    selected = len(matches)
                matches.append((msg, cursor))
                if not query:
                    break
                cursor = doc.find(query, cursor)
        if not matches:
            self.reset()
            self.status.setText("No matches")
            return
        index = selected if selected is not None else (0 if backward else -1)
        self.reset()
        index = (index + (-1 if backward else 1)) % len(matches)
        msg, cursor = matches[index]
        self.current = msg
        self.status.setText(f"{index + 1}/{len(matches)}")
        browser = msg._content_label
        browser.setTextCursor(cursor)
        point = browser.viewport().mapTo(self.panel._message_widget, browser.cursorRect().center())
        self.panel._scroll.ensureVisible(point.x(), point.y(), 0, 70)
