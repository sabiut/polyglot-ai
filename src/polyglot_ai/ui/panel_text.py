"""What a panel is showing, as plain text, for the AI to read.

The AI cannot look at the window. This walks a panel's widgets and
writes down what a person would read there: labels, the rows of lists,
trees and tables (with which are selected), the chosen entry of each
drop-down, what is typed in each box, ticked options, and which tab is
open. Nothing hidden is included: a collapsed branch is marked as
collapsed, a tab that is not open is only named.

It works on any panel without the panel knowing, so a new panel is
readable as soon as it exists. Run it on the GUI thread.
"""

from __future__ import annotations

from PyQt6.QtCore import QModelIndex, Qt
from PyQt6.QtGui import QTextDocumentFragment
from PyQt6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QComboBox,
    QGroupBox,
    QLabel,
    QLineEdit,
    QListView,
    QPlainTextEdit,
    QScrollArea,
    QSplitter,
    QStackedWidget,
    QTableView,
    QTabWidget,
    QTextEdit,
    QTreeView,
    QWidget,
)

from polyglot_ai.core.security import redact_panel_text

# One list with thousands of rows must not crowd out the rest.
_MAX_ROWS = 300
# Logs and other long text: the end is what is on screen.
_MAX_TEXT = 4_000
_MAX_CELL = 300


def describe(panel: QWidget) -> str:
    """The text ``panel`` shows, top to bottom. "" when it shows none."""
    lines: list[str] = []
    _walk(panel, lines, top=True)
    # Repeated rows and log lines carry information.
    return "\n".join(line.rstrip() for line in lines if line.strip())


def _plain(text: str) -> str:
    """``text`` without markup, on one line."""
    if Qt.mightBeRichText(text):
        text = QTextDocumentFragment.fromHtml(text).toPlainText()
    return " ".join(text.split())


def _children(widget: QWidget) -> list[QWidget]:
    """Direct children in the order they are laid out, not created."""
    found: list[QWidget] = []

    def from_layout(layout) -> None:
        for at in range(layout.count()):
            item = layout.itemAt(at)
            if item.widget() is not None:
                found.append(item.widget())
            elif item.layout() is not None:
                from_layout(item.layout())

    if widget.layout() is not None:
        from_layout(widget.layout())
    direct = Qt.FindChildOption.FindDirectChildrenOnly
    for child in widget.findChildren(QWidget, options=direct):
        if not any(child is seen for seen in found):
            found.append(child)
    return found


def _walk(widget: QWidget, lines: list[str], top: bool = False) -> None:
    # ``isHidden`` is what the panel itself decided, so this reads the
    # same whether or not the panel is the one in front just now.
    if widget.property("excludeFromPanelRead") or (not top and widget.isHidden()):
        return
    if isinstance(widget, QAbstractItemView):
        _rows(widget, lines)
    elif isinstance(widget, QTabWidget):
        shown = []
        for at in range(widget.count()):
            if widget.isTabVisible(at):
                name = _plain(widget.tabText(at)) or f"tab {at + 1}"
                shown.append(f"[{name}]" if at == widget.currentIndex() else name)
        if shown:
            lines.append("Tabs (the open one in brackets): " + " | ".join(shown))
        if widget.currentWidget() is not None:
            _walk(widget.currentWidget(), lines)
    elif isinstance(widget, QStackedWidget):
        if widget.currentWidget() is not None:
            _walk(widget.currentWidget(), lines)
    elif isinstance(widget, QComboBox):
        editor = widget.lineEdit()
        if editor is not None and (
            editor.isHidden() or editor.echoMode() != QLineEdit.EchoMode.Normal
        ):
            return
        if widget.currentText().strip():
            lines.append(f"Selected: {_plain(widget.currentText())}")
    elif isinstance(widget, QLineEdit):
        # Never a password box, whatever is typed in it.
        if widget.echoMode() == QLineEdit.EchoMode.Normal and widget.text().strip():
            label = _plain(widget.placeholderText())
            field = redact_panel_text(f"{label or 'Typed'}: {widget.text().strip()}")
            lines.append(field[: len(label or "Typed") + 2 + _MAX_CELL])
    elif isinstance(widget, (QPlainTextEdit, QTextEdit)):
        # A panel that knows what its text is can say what of it the AI
        # may read: ``widget.ai_text()``. The AWS panel does, because a
        # function's environment only looks secret to something that
        # knows it is one.
        reader = getattr(widget, "ai_text", None)
        shown = reader() if callable(reader) else widget.toPlainText()
        text = redact_panel_text(str(shown or "").strip())
        if len(text) > _MAX_TEXT:
            text = "… (earlier text left out)\n" + text[-_MAX_TEXT:]
        lines.extend(text.splitlines())
    elif isinstance(widget, QLabel):
        if widget.text().strip():
            lines.append(_plain(widget.text()))
    elif isinstance(widget, QAbstractButton):
        # Options that are on or off. Plain buttons are things to press,
        # not things the panel is saying.
        if widget.isCheckable() and widget.text().strip():
            lines.append(f"[{'x' if widget.isChecked() else ' '}] {_plain(widget.text())}")
    else:
        if isinstance(widget, QGroupBox) and widget.title().strip():
            lines.append(_plain(widget.title()))
        if isinstance(widget, QScrollArea):
            inside = [widget.widget()] if widget.widget() is not None else []
        elif isinstance(widget, QSplitter):
            inside = [widget.widget(at) for at in range(widget.count())]
        else:
            inside = _children(widget)
        for child in inside:
            _walk(child, lines)


def _cell(view: QAbstractItemView, index: QModelIndex) -> str:
    """What one cell shows: its text, or the text of a widget placed in it."""
    placed = view.indexWidget(index)
    if placed is not None:
        inner: list[str] = []
        _walk(placed, inner)
        text = " · ".join(part.strip() for part in inner if part.strip())
        return redact_panel_text(text)[:_MAX_CELL]
    shown = index.data(Qt.ItemDataRole.DisplayRole)
    text = "" if shown is None else " ".join(str(shown).split())
    ticked = index.data(Qt.ItemDataRole.CheckStateRole)
    if ticked is not None and index.flags() & Qt.ItemFlag.ItemIsUserCheckable:
        on = ticked in (Qt.CheckState.Checked, Qt.CheckState.Checked.value)
        text = f"[{'x' if on else ' '}] {text}"
    return redact_panel_text(text)[:_MAX_CELL]


def _rows(view: QAbstractItemView, lines: list[str]) -> None:
    model = view.model()
    if model is None:
        return
    root = view.rootIndex()
    header = None
    if isinstance(view, QTreeView):
        header = view.header()
    elif isinstance(view, QTableView):
        header = view.horizontalHeader()
    if isinstance(view, QListView):
        columns = [view.modelColumn()]
    else:
        columns = [
            column
            for column in range(model.columnCount(root))
            if header is None or not header.isSectionHidden(column)
        ]
    if not columns:
        return
    if header is not None and not header.isHidden() and len(columns) > 1:
        across = Qt.Orientation.Horizontal
        titles = [str(model.headerData(column, across) or "") for column in columns]
        if any(title.strip() for title in titles):
            lines.append(" | ".join(titles))
    selection = view.selectionModel()
    written = 0

    def hidden(row: int, parent: QModelIndex) -> bool:
        if isinstance(view, QTreeView):
            return view.isRowHidden(row, parent)
        if isinstance(view, (QListView, QTableView)):
            return view.isRowHidden(row)
        return False

    def below(parent: QModelIndex, depth: int) -> bool:
        """Write the rows under ``parent``. False once the limit is reached."""
        nonlocal written
        for row in range(model.rowCount(parent)):
            if hidden(row, parent):
                continue
            if written >= _MAX_ROWS:
                lines.append("  " * depth + "… (more rows than are listed here)")
                return False
            cells = [_cell(view, model.index(row, column, parent)) for column in columns]
            text = " | ".join(cells)
            if not text and isinstance(view, QTableView):
                text = "(empty cell)"
            first = model.index(row, 0, parent)
            is_branch = isinstance(view, QTreeView) and model.hasChildren(first)
            if is_branch and not view.isExpanded(first):
                text += "  (collapsed)"
            if selection is not None and selection.isRowSelected(row, parent):
                text += "  ← selected"
            if text.strip():
                lines.append("  " * depth + text)
                written += 1
            if is_branch and view.isExpanded(first) and not below(first, depth + 1):
                return False
        return True

    below(root, 0)
    if not written:
        lines.append("(empty list)")
