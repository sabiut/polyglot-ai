"""Editor panel — multi-tab code editor."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from polyglot_ai.core.coverage import CoverageReport

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (
    QFileDialog,
    QLabel,
    QMessageBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.ui import theme_colors as tc
from polyglot_ai.ui.panels.document_tab import DocumentTab
from polyglot_ai.ui.panels.editor_tab import EditorTab
from polyglot_ai.ui.panels.preview_tab import PREVIEW_EXTENSIONS, PreviewTab

logger = logging.getLogger(__name__)

MARKDOWN_EXTENSIONS = frozenset({".md", ".markdown"})

# Directory to store generated icons
_ICON_DIR = None


def _ensure_close_icons() -> str:
    """Generate close button PNG files and return the directory path."""
    global _ICON_DIR
    if _ICON_DIR:
        return _ICON_DIR

    import os
    import tempfile

    _ICON_DIR = tempfile.mkdtemp(prefix="codex-icons-")

    for name, color in [
        ("close", tc.get("text_primary")),
        ("close-hover", tc.get("text_on_accent")),
    ]:
        size = 16
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(color))
        pen.setWidth(2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        m = 4
        painter.drawLine(m, m, size - m, size - m)
        painter.drawLine(size - m, m, m, size - m)
        painter.end()
        pixmap.save(os.path.join(_ICON_DIR, f"{name}.png"))

    return _ICON_DIR


class EditorPanel(QTabWidget):
    """Multi-tab code editor container."""

    #: (errors, warnings) for the *current* tab whenever they change.
    problems_changed = pyqtSignal(int, int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._event_bus = None
        self.setTabsClosable(True)
        self.setMovable(True)
        self.setDocumentMode(True)
        self.tabCloseRequested.connect(self.close_tab)

        # Generate close icons and apply via QSS
        icon_dir = _ensure_close_icons()
        self.tabBar().setStyleSheet(f"""
            QTabBar::close-button {{
                image: url({icon_dir}/close.png);
                subcontrol-position: right;
                margin: 0px 4px 0px 0px;
                padding: 3px;
                border-radius: 3px;
            }}
            QTabBar::close-button:hover {{
                image: url({icon_dir}/close-hover.png);
                background-color: {tc.get("accent_danger")};
            }}
        """)

        # abs path -> tab widget. Widgets, not indices: tabs are movable,
        # and a dragged tab would leave an index pointing at another file.
        self._open_tabs: dict[str, QWidget] = {}

        # Placeholder when no files are open
        self._placeholder = QWidget()
        layout = QVBoxLayout(self._placeholder)
        label = QLabel("Open a file to begin editing")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setStyleSheet(f"color: {tc.get('text_disabled')}; font-size: {tc.FONT_XL}px;")
        layout.addWidget(label)
        self.addTab(self._placeholder, "Welcome")

    def _remove_placeholder(self) -> None:
        idx = self.indexOf(self._placeholder)
        if idx >= 0:
            self.removeTab(idx)

    def _show_placeholder(self) -> None:
        if self.count() == 0:
            self.addTab(self._placeholder, "Welcome")

    def open_file(self, path: Path | None = None) -> None:
        """Open a file in a new tab (or switch to existing tab)."""
        if path is None:
            file_path, _ = QFileDialog.getOpenFileName(self, "Open File", "", "All Files (*)")
            if not file_path:
                return
            path = Path(file_path)

        abs_path = str(path.resolve())

        # Switch to existing tab if already open
        existing = self._tab_index(abs_path)
        if existing >= 0:
            self.setCurrentIndex(existing)
            return

        suffix = path.suffix.lower()
        try:
            if suffix in MARKDOWN_EXTENSIONS:
                tab = DocumentTab()
                tab.load(path)
            elif suffix in PREVIEW_EXTENSIONS:
                tab = PreviewTab(path)
            else:
                tab = EditorTab()
                tab.load(path)
                if hasattr(self, "_ai_provider_manager"):
                    tab.set_ai_services(self._ai_provider_manager, self._ai_settings)
        except OSError as exc:
            logger.warning("Couldn't open %s: %s", path, exc)
            QMessageBox.warning(
                self,
                "Couldn't open file",
                f"{path.name} couldn't be opened:\n{exc}",
            )
            return

        self._remove_placeholder()
        index = self.addTab(tab, path.name)
        self.setCurrentIndex(index)
        self._open_tabs[abs_path] = tab

        # Track modification state for editable tabs
        if isinstance(tab, EditorTab):
            tab.editor.modificationChanged.connect(
                lambda _: self._update_tab_title(self.indexOf(tab))
            )
            tab.diagnostics_changed.connect(
                lambda errors, warnings, t=tab: self._on_tab_diagnostics(t, errors, warnings)
            )
            # If a coverage report is already in memory from a previous
            # test run, apply it to this freshly-opened tab so the
            # user doesn't have to re-run tests after every navigation.
            self._apply_coverage_to_tab(tab)
        elif isinstance(tab, DocumentTab):
            tab.source_editor.textChanged.connect(lambda: self._update_tab_title(self.indexOf(tab)))

        self._refresh_tab_map()

    def open_file_at(self, path: Path, line: int | None = None) -> None:
        """Open ``path`` and move the cursor to 1-based ``line``.

        ``line`` of ``None`` (or anything < 1) opens the file without
        scrolling — callers pass finding/test locations straight
        through without having to special-case "no line info".
        Non-code tabs (markdown/preview) just open normally.
        """
        self.open_file(path)
        if line is None or line < 1:
            return
        tab = self.get_current_tab()
        if not isinstance(tab, EditorTab):
            return
        editor = tab.editor
        target = min(line - 1, max(editor.lines() - 1, 0))
        editor.setCursorPosition(target, 0)
        editor.ensureLineVisible(target)
        editor.setFocus()

    def new_file(self) -> None:
        """Create a new untitled file tab."""
        self._remove_placeholder()
        tab = EditorTab()
        count = sum(1 for i in range(self.count()) if self.tabText(i).startswith("Untitled"))
        name = f"Untitled-{count + 1}"
        index = self.addTab(tab, name)
        self.setCurrentIndex(index)

    def set_event_bus(self, event_bus) -> None:
        """Wire the app-wide bus so saves broadcast ``file:saved``.

        The Git panel (dirty-list refresh) and Test panel (re-collect
        after a test file changes) both subscribe to that event; until
        this panel emits it, those refreshes never fire.
        """
        self._event_bus = event_bus

    def _emit_saved(self, tab) -> None:
        path = getattr(tab, "file_path", None)
        if self._event_bus is not None and path is not None:
            from polyglot_ai.constants import EVT_FILE_SAVED

            self._event_bus.emit(EVT_FILE_SAVED, path=str(path))

    def show_find_bar(self, *, replace: bool = False) -> None:
        """Open the find (or find+replace) bar on the current editor tab."""
        tab = self.currentWidget()
        if isinstance(tab, EditorTab):
            tab.show_find_bar(replace=replace)

    def save_current(self) -> bool:
        """Save the current tab's file."""
        tab = self.currentWidget()
        if not hasattr(tab, "save"):
            return False

        if hasattr(tab, "file_path") and tab.file_path is None:
            if isinstance(tab, EditorTab):
                return self._save_as(tab)
            return False

        if tab.save():
            self._update_tab_title(self.currentIndex())
            self._emit_saved(tab)
            return True
        self._report_save_failures([tab])
        return False

    def _on_tab_diagnostics(self, tab, errors: int, warnings: int) -> None:
        if tab is self.currentWidget():
            self.problems_changed.emit(errors, warnings)

    def current_problem_counts(self) -> tuple[int, int]:
        tab = self.currentWidget()
        if not isinstance(tab, EditorTab):
            return 0, 0
        diags = tab.diagnostics
        errors = sum(1 for d in diags if d.severity == "error")
        return errors, len(diags) - errors

    def goto_next_problem(self) -> bool:
        tab = self.currentWidget()
        return isinstance(tab, EditorTab) and tab.goto_next_problem()

    def reload_from_disk(self, path: Path | str) -> bool:
        """Re-read ``path`` into its open tab, if one exists and has no unsaved edits.

        Used when something other than the editor writes the file (an
        applied AI change, a rollback) so the tab doesn't keep showing
        stale text. Returns True when a tab was reloaded. A tab with
        unsaved edits is left alone — clobbering the user's work is
        worse than a stale view.
        """
        idx = self._tab_index(str(Path(path).resolve()))
        if idx < 0:
            return False
        tab = self.widget(idx)
        if not hasattr(tab, "load") or getattr(tab, "is_modified", False):
            return False
        file_path = getattr(tab, "file_path", None)
        if not file_path or not file_path.exists():
            return False

        editor = getattr(tab, "editor", None)
        cursor = editor.getCursorPosition() if editor is not None else None
        first_line = editor.firstVisibleLine() if editor is not None else None
        try:
            tab.load(file_path)
        except OSError as exc:
            logger.warning("Couldn't reload %s: %s", file_path, exc)
            return False
        if editor is not None and cursor is not None:
            line, col = cursor
            editor.setCursorPosition(min(line, max(editor.lines() - 1, 0)), col)
            editor.setFirstVisibleLine(first_line)
        self._update_tab_title(idx)
        return True

    def unsaved_tab_names(self) -> list[str]:
        """Display names of tabs with unsaved changes (for the close prompt)."""
        names = []
        for i in range(self.count()):
            tab = self.widget(i)
            if hasattr(tab, "is_modified") and hasattr(tab, "save") and tab.is_modified:
                names.append(self.tabText(i).lstrip("● ").strip())
        return names

    def save_all(self) -> None:
        """Save all modified tabs."""
        failed = []
        for i in range(self.count()):
            tab = self.widget(i)
            if hasattr(tab, "is_modified") and hasattr(tab, "save") and tab.is_modified:
                if tab.file_path is None:
                    self.setCurrentIndex(i)
                    self._save_as(tab)
                elif tab.save():
                    self._update_tab_title(i)
                    self._emit_saved(tab)
                else:
                    failed.append(tab)
        if failed:
            self._report_save_failures(failed)

    def _report_save_failures(self, tabs) -> None:
        # A failed save used to be log-only: the tab stayed marked
        # modified but nothing told the user, so they'd keep editing
        # (or quit) believing the work was on disk.
        lines = []
        for tab in tabs:
            path = getattr(tab, "file_path", None)
            reason = getattr(tab, "last_save_error", None) or "unknown error"
            lines.append(f"{path.name if path else 'Untitled'}: {reason}")
        QMessageBox.critical(
            self,
            "Couldn't save",
            "The following file(s) were NOT saved:\n\n"
            + "\n".join(lines)
            + "\n\nCheck the file's permissions and free disk space, then try again.",
        )

    def _save_as(self, tab: EditorTab) -> bool:
        """Ask for a destination and save ``tab`` there. False if cancelled or failed.

        A failed write is reported and the tab keeps its previous path,
        so the next Save asks for a destination again. A destination
        already open in another tab is refused: two tabs writing one
        file would overwrite each other's edits.
        """
        file_path, _ = QFileDialog.getSaveFileName(self, "Save File", "", "All Files (*)")
        if not file_path:
            return False
        path = Path(file_path)
        if self._other_tab_owning(path, tab) is not None:
            QMessageBox.warning(
                self,
                "File already open",
                f"{path.name} is already open in another tab, so it was not saved here.\n\n"
                "Close that tab first, or choose another name.",
            )
            return False
        previous = tab.file_path
        tab.file_path = path
        if not tab.save():
            self._report_save_failures([tab])
            tab.file_path = previous
            return False
        self._refresh_tab_map()
        self._update_tab_title(self.indexOf(tab))
        self._emit_saved(tab)
        return True

    def close_tab(self, index: int) -> None:
        """Close tab at index, prompting to save if modified."""
        widget = self.widget(index)
        if widget is self._placeholder:
            return

        # Any editable tab (code or Markdown) gets the prompt.
        if hasattr(widget, "save") and getattr(widget, "is_modified", False):
            name = self.tabText(index).rstrip(" *")
            reply = QMessageBox.question(
                self,
                "Unsaved Changes",
                f"Save changes to {name}?",
                QMessageBox.StandardButton.Save
                | QMessageBox.StandardButton.Discard
                | QMessageBox.StandardButton.Cancel,
            )
            if reply == QMessageBox.StandardButton.Cancel:
                return
            if reply == QMessageBox.StandardButton.Save:
                self.setCurrentIndex(index)
                if not self.save_current():
                    return

        self.removeTab(index)
        widget.deleteLater()
        self._refresh_tab_map()
        self._show_placeholder()

    def _update_tab_title(self, index: int) -> None:
        tab = self.widget(index)
        if hasattr(tab, "file_path"):
            name = tab.file_path.name if tab.file_path else "Untitled"
            if hasattr(tab, "is_modified") and tab.is_modified:
                name = f"● {name}"
            self.setTabText(index, name)

    def _refresh_tab_map(self) -> None:
        self._open_tabs.clear()
        for i in range(self.count()):
            tab = self.widget(i)
            if hasattr(tab, "file_path") and tab.file_path:
                self._open_tabs[str(tab.file_path.resolve())] = tab

    def _other_tab_owning(self, path: Path, tab: QWidget) -> QWidget | None:
        """Another open tab showing ``path``, or None.

        The resolved path catches symlinks. An existing destination is
        also compared by file identity (device and inode), so a hard
        link to an open file counts as that file.
        """
        owner = self._open_tabs.get(str(path.resolve()))
        if owner is not None and owner is not tab and self.indexOf(owner) >= 0:
            return owner
        try:
            target = path.stat()
        except OSError:
            return None  # a new file can't be open elsewhere
        for other in self._open_tabs.values():
            other_path = getattr(other, "file_path", None)
            if other is tab or other_path is None or self.indexOf(other) < 0:
                continue
            try:
                st = other_path.stat()
            except OSError:
                continue
            if (st.st_dev, st.st_ino) == (target.st_dev, target.st_ino):
                return other
        return None

    def _tab_index(self, abs_path: str) -> int:
        """Current index of the tab showing ``abs_path``, or -1."""
        widget = self._open_tabs.get(abs_path)
        return -1 if widget is None else self.indexOf(widget)

    def get_current_tab(self) -> QWidget | None:
        """Return current tab (EditorTab, DocumentTab, PreviewTab, or None)."""
        tab = self.currentWidget()
        if hasattr(tab, "file_path"):
            return tab
        return None

    def set_ai_services(self, provider_manager, settings) -> None:
        """Pass AI services to all current and future tabs for inline completions."""
        self._ai_provider_manager = provider_manager
        self._ai_settings = settings
        # Update existing tabs
        for i in range(self.count()):
            tab = self.widget(i)
            if isinstance(tab, EditorTab):
                tab.set_ai_services(provider_manager, settings)

    def apply_settings(self) -> None:
        """Re-read editor settings (font, tab size, wrap…) into every open tab.

        Called after the Settings dialog is saved so changes show up
        without reopening files.
        """
        for i in range(self.count()):
            tab = self.widget(i)
            if isinstance(tab, EditorTab) and tab._settings is not None:
                tab._apply_editor_settings()

    # ── Test coverage gutter ──────────────────────────────────────

    def apply_coverage(self, report: "CoverageReport") -> None:
        """Paint coverage markers in every open editor tab.

        Files in the report that aren't currently open are stashed
        so a tab opened later picks up the data — that's
        :py:meth:`_apply_coverage_to_tab` doing the lookup. Files
        without coverage data simply have their markers cleared.
        """
        self._coverage_report = report
        for i in range(self.count()):
            tab = self.widget(i)
            if isinstance(tab, EditorTab):
                self._apply_coverage_to_tab(tab)

    def clear_coverage(self) -> None:
        """Remove the stashed report and clear gutters in every tab."""
        self._coverage_report = None
        for i in range(self.count()):
            tab = self.widget(i)
            if isinstance(tab, EditorTab):
                tab.clear_coverage()

    def _apply_coverage_to_tab(self, tab: EditorTab) -> None:
        """Look up the open tab's path in the latest report and paint."""
        report = getattr(self, "_coverage_report", None)
        if report is None or tab.file_path is None:
            return
        key = str(tab.file_path.resolve())
        fc = report.files.get(key)
        if fc is None:
            # The current report covered other files; clear any stale
            # markers on this tab so a re-run doesn't keep ghost data.
            tab.clear_coverage()
        else:
            tab.set_coverage(fc)
