"""Changeset panel — review, approve, and rollback AI-proposed file changes.

Collects all pending file changes from the AI agent and presents them
in a unified review interface. Users can:
  - See all changed files in a list
  - View diffs per file
  - Apply or reject individual files
  - Apply all / reject all
  - Rollback previously applied changes
"""

from __future__ import annotations

import difflib
import logging
from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.core.hunks import apply_hunks, split_hunks
from polyglot_ai.ui import theme_colors as tc

logger = logging.getLogger(__name__)


@dataclass
class FileChange:
    """A single proposed file change."""

    path: str  # Relative to project root
    original: str = ""  # Original content (empty for new files)
    proposed: str = ""  # Proposed new content
    status: str = "pending"  # pending | applied | rejected | rolled_back
    backup_path: str | None = None  # Path to backup file
    # Written straight to disk by the AI in Agent mode, and recorded
    # here afterwards. Rolling back restores ``original`` (or removes
    # the file when the AI created it) instead of reading a backup.
    in_place: bool = False
    created: bool = False
    # Exact bytes for an in-place change: what was on disk before the
    # first edit, and what the AI last wrote. Rollback restores the
    # former byte for byte (line endings and encoding included);
    # ``original`` / ``proposed`` are the decoded text for the diff.
    disk_original: bytes | None = None
    disk_written: bytes | None = None
    # The project this change belongs to. Applying and rolling back use
    # it, never whichever project happens to be open at the time.
    root: Path | None = None
    # Set when (part of) this change was found by comparing the project
    # before and after a command, rather than made through a file tool.
    # The comparison can't prove who wrote a file, so rolling such a
    # change back always asks first.
    during_command: str | None = None


def _root_key(root: Path | None) -> Path | None:
    """One key per project, however its path was spelled."""
    if root is None:
        return None
    try:
        return Path(root).resolve()
    except OSError:
        return Path(root)


def _as_bytes(content: bytes | str | None) -> bytes | None:
    if content is None or isinstance(content, bytes):
        return content
    return content.encode("utf-8")


def _as_text(content: bytes | None) -> str:
    """Text for the diff view; undecodable bytes show as U+FFFD."""
    return "" if content is None else content.decode("utf-8", errors="replace")


def _same_content(change: FileChange, on_disk: bytes) -> bool:
    """True if ``on_disk`` is what ``change`` last put in the file."""
    if change.disk_written is not None:
        return change.disk_written == on_disk
    return change.proposed.encode("utf-8") == on_disk


class ChangesetPanel(QWidget):
    """Panel for reviewing and managing AI-proposed file changes."""

    change_applied = pyqtSignal(str)  # file path
    change_rejected = pyqtSignal(str)  # file path
    change_rolledback = pyqtSignal(str)  # file path

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._changes: dict[str, FileChange] = {}
        self._project_root: Path | None = None
        # Changes are kept per project. Opening another project puts
        # the current list aside and shows that project's own; paths
        # are project-relative, so one list for both would let a
        # rollback for project A write into project B.
        self._changes_by_root: dict[Path | None, dict[str, FileChange]] = {None: self._changes}

        self._build_ui()

    def set_project_root(self, root: str | Path | None) -> None:
        new_root = Path(root) if isinstance(root, str) else root
        old_key, new_key = _root_key(self._project_root), _root_key(new_root)
        self._project_root = new_root
        if new_key == old_key:
            return
        self._changes = self._changes_by_root.setdefault(new_key, {})
        self._refresh_list()
        if self._file_list.count():
            self._file_list.setCurrentRow(0)
        else:
            self._file_path_label.setText("")
            self._file_status_label.setText("")
            self._apply_btn.setVisible(False)
            self._reject_btn.setVisible(False)
            self._rollback_btn.setVisible(False)
            self._show_empty_state()

    def _root_of(self, change: FileChange) -> Path | None:
        """The project ``change`` was recorded in."""
        return change.root if change.root is not None else self._project_root

    @property
    def project_root(self) -> Path | None:
        """Current project root, or None if no project is open."""
        return self._project_root

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Header bar
        header = QWidget()
        header.setFixedHeight(40)
        header.setStyleSheet(
            f"background-color: {tc.get('bg_base')}; border-bottom: 1px solid {tc.get('border_secondary')};"
        )
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(12, 0, 12, 0)

        title = QLabel("PENDING CHANGES")
        title.setStyleSheet(
            f"font-size: {tc.FONT_SM}px; font-weight: bold; color: {tc.get('text_tertiary')}; letter-spacing: 1px;"
        )
        header_layout.addWidget(title)

        self._count_label = QLabel("0 files")
        self._count_label.setStyleSheet(
            f"font-size: {tc.FONT_SM}px; color: {tc.get('text_muted')};"
        )
        header_layout.addWidget(self._count_label)

        self._summary_label = QLabel("")
        self._summary_label.setStyleSheet(
            f"font-size: {tc.FONT_XS}px; color: {tc.get('accent_info')};"
        )
        header_layout.addWidget(self._summary_label)

        header_layout.addStretch()

        # Review All navigation buttons
        self._prev_btn = QPushButton("◀ Prev")
        self._prev_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {tc.get('text_tertiary')}; border: 1px solid {tc.get('border_card')}; "
            f"border-radius: 3px; padding: 2px 8px; font-size: {tc.FONT_XS}px; }}"
            f"QPushButton:hover {{ color: {tc.get('text_heading')}; border-color: {tc.get('border_input')}; }}"
        )
        self._prev_btn.clicked.connect(self._review_prev)
        self._prev_btn.hide()
        header_layout.addWidget(self._prev_btn)

        self._next_btn = QPushButton("Next ▶")
        self._next_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {tc.get('text_tertiary')}; border: 1px solid {tc.get('border_card')}; "
            f"border-radius: 3px; padding: 2px 8px; font-size: {tc.FONT_XS}px; }}"
            f"QPushButton:hover {{ color: {tc.get('text_heading')}; border-color: {tc.get('border_input')}; }}"
        )
        self._next_btn.clicked.connect(self._review_next)
        self._next_btn.hide()
        header_layout.addWidget(self._next_btn)

        # Apply all button
        self._apply_all_btn = QPushButton("✓ Apply All")
        self._apply_all_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {tc.get("accent_success")}; color: {tc.get("text_on_accent")}; font-weight: 600;
                padding: 4px 14px; border: none; border-radius: {tc.RADIUS_SM}px; font-size: {tc.FONT_SM}px;
            }}
            QPushButton:hover {{ background-color: {tc.get("accent_success_hover")}; }}
            QPushButton:disabled {{ background-color: {tc.get("border_secondary")}; color: {tc.get("text_muted")}; }}
        """)
        self._apply_all_btn.setToolTip("Write all pending changes to disk (originals backed up)")
        self._apply_all_btn.clicked.connect(self._apply_all)
        self._apply_all_btn.setEnabled(False)
        header_layout.addWidget(self._apply_all_btn)

        # Reject all button
        self._reject_all_btn = QPushButton("✗ Reject All")
        self._reject_all_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: transparent; color: {tc.get("accent_error")};
                padding: 4px 14px; border: 1px solid {tc.get("border_input")}; border-radius: {tc.RADIUS_SM}px; font-size: {tc.FONT_SM}px;
            }}
            QPushButton:hover {{ background-color: {tc.get("bg_feedback_neg")}; }}
            QPushButton:disabled {{ background-color: transparent; color: {tc.get("border_card")}; border-color: {tc.get("border_secondary")}; }}
        """)
        self._reject_all_btn.setToolTip("Discard all pending changes without touching your files")
        self._reject_all_btn.clicked.connect(self._reject_all)
        self._reject_all_btn.setEnabled(False)
        header_layout.addWidget(self._reject_all_btn)

        # Clear button: tidies away entries that are no longer waiting
        # for a decision (applied, rejected, rolled back).
        self._clear_btn = QPushButton("Clear")
        self._clear_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: transparent; color: {tc.get("text_tertiary")};
                padding: 4px 12px; border: 1px solid {tc.get("border_input")}; border-radius: {tc.RADIUS_SM}px; font-size: {tc.FONT_SM}px;
            }}
            QPushButton:hover {{ color: {tc.get("text_heading")}; }}
            QPushButton:disabled {{ color: {tc.get("border_card")}; border-color: {tc.get("border_secondary")}; }}
        """)
        self._clear_btn.setToolTip(
            "Remove applied, rejected and rolled-back entries from this list. "
            "Your files are not touched, but a cleared change can no longer be "
            "rolled back from here."
        )
        self._clear_btn.clicked.connect(self.clear_reviewed)
        self._clear_btn.setEnabled(False)
        header_layout.addWidget(self._clear_btn)

        layout.addWidget(header)

        # Splitter: file list | diff view
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setStyleSheet(f"""
            QSplitter::handle {{ background-color: {tc.get("border_secondary")}; width: 1px; }}
        """)

        # File list
        self._file_list = QListWidget()
        self._file_list.setStyleSheet(f"""
            QListWidget {{
                background-color: {tc.get("bg_base")}; border: none; outline: none;
                font-size: {tc.FONT_MD}px;
            }}
            QListWidget::item {{
                padding: 8px 12px; color: {tc.get("text_primary")}; border-bottom: 1px solid {tc.get("border_subtle")};
            }}
            QListWidget::item:selected {{
                background-color: {tc.get("bg_surface_overlay")}; color: {tc.get("text_on_accent")};
            }}
            QListWidget::item:hover:!selected {{
                background-color: {tc.get("bg_surface")};
            }}
        """)
        self._file_list.currentRowChanged.connect(self._on_file_selected)
        splitter.addWidget(self._file_list)

        # Right side: diff + actions
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)

        # File action bar
        action_bar = QWidget()
        action_bar.setFixedHeight(36)
        action_bar.setStyleSheet(
            f"background-color: {tc.get('bg_surface')}; border-bottom: 1px solid {tc.get('border_secondary')};"
        )
        action_layout = QHBoxLayout(action_bar)
        action_layout.setContentsMargins(12, 0, 12, 0)

        self._file_path_label = QLabel("")
        self._file_path_label.setStyleSheet(
            f"font-size: {tc.FONT_MD}px; color: {tc.get('text_heading')}; font-weight: bold;"
        )
        action_layout.addWidget(self._file_path_label)

        self._file_status_label = QLabel("")
        self._file_status_label.setStyleSheet(
            f"font-size: {tc.FONT_SM}px; color: {tc.get('text_tertiary')};"
        )
        action_layout.addWidget(self._file_status_label)

        action_layout.addStretch()

        self._apply_btn = QPushButton("Apply")
        self._apply_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {tc.get("accent_success")}; color: {tc.get("text_on_accent")}; font-weight: 600;
                padding: 3px 12px; border: none; border-radius: {tc.RADIUS_SM}px; font-size: {tc.FONT_SM}px;
            }}
            QPushButton:hover {{ background-color: {tc.get("accent_success_hover")}; }}
        """)
        self._apply_btn.setToolTip("Write this change to disk (backs up the original file)")
        self._apply_btn.clicked.connect(self._apply_selected)
        action_layout.addWidget(self._apply_btn)

        self._reject_btn = QPushButton("Reject")
        self._reject_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: transparent; color: {tc.get("accent_error")};
                padding: 3px 12px; border: 1px solid {tc.get("border_input")}; border-radius: {tc.RADIUS_SM}px; font-size: {tc.FONT_SM}px;
            }}
            QPushButton:hover {{ background-color: {tc.get("bg_feedback_neg")}; }}
        """)
        self._reject_btn.setToolTip("Discard this proposed change without modifying the file")
        self._reject_btn.clicked.connect(self._reject_selected)
        action_layout.addWidget(self._reject_btn)

        self._rollback_btn = QPushButton("↩ Rollback")
        self._rollback_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: transparent; color: {tc.get("accent_warning")};
                padding: 3px 12px; border: 1px solid {tc.get("border_input")}; border-radius: {tc.RADIUS_SM}px; font-size: {tc.FONT_SM}px;
            }}
            QPushButton:hover {{ background-color: {tc.get("bg_feedback_warn_hover")}; }}
        """)
        self._rollback_btn.setToolTip(
            "Restore the file to its state before this change was applied"
        )
        self._rollback_btn.clicked.connect(self._rollback_selected)
        self._rollback_btn.setVisible(False)
        action_layout.addWidget(self._rollback_btn)

        right_layout.addWidget(action_bar)

        # Per-hunk selection bar (visible only for pending multi-hunk changes)
        self._hunk_section = QWidget()
        self._hunk_section.setStyleSheet(
            f"background-color: {tc.get('bg_surface')}; border-bottom: 1px solid {tc.get('border_secondary')};"
        )
        hunk_layout = QVBoxLayout(self._hunk_section)
        hunk_layout.setContentsMargins(12, 6, 12, 6)
        hunk_layout.setSpacing(4)

        hunk_header_layout = QHBoxLayout()
        hunk_header_layout.setContentsMargins(0, 0, 0, 0)

        hunk_title = QLabel("PARTIAL APPLY")
        hunk_title.setStyleSheet(
            f"font-size: {tc.FONT_XS}px; font-weight: bold; color: {tc.get('text_tertiary')}; letter-spacing: 1px;"
        )
        hunk_header_layout.addWidget(hunk_title)
        hunk_header_layout.addStretch()

        self._apply_hunks_btn = QPushButton("Apply Selected Hunks")
        self._apply_hunks_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {tc.get("accent_success")}; color: {tc.get("text_on_accent")}; font-weight: 600;
                padding: 3px 12px; border: none; border-radius: {tc.RADIUS_SM}px; font-size: {tc.FONT_SM}px;
            }}
            QPushButton:hover {{ background-color: {tc.get("accent_success_hover")}; }}
            QPushButton:disabled {{ background-color: {tc.get("border_secondary")}; color: {tc.get("text_muted")}; }}
        """)
        self._apply_hunks_btn.setToolTip(
            "Write only the checked hunks to disk (backs up the original file); "
            "unchecked hunks stay pending for later review"
        )
        self._apply_hunks_btn.clicked.connect(self._apply_selected_hunks)
        hunk_header_layout.addWidget(self._apply_hunks_btn)

        hunk_layout.addLayout(hunk_header_layout)

        hunk_scroll = QScrollArea()
        hunk_scroll.setWidgetResizable(True)
        hunk_scroll.setMaximumHeight(140)
        hunk_scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")

        self._hunk_list_widget = QWidget()
        self._hunk_list_layout = QVBoxLayout(self._hunk_list_widget)
        self._hunk_list_layout.setContentsMargins(0, 0, 0, 0)
        self._hunk_list_layout.setSpacing(2)
        hunk_scroll.setWidget(self._hunk_list_widget)
        hunk_layout.addWidget(hunk_scroll)

        self._hunk_checkboxes: list[QCheckBox] = []
        self._hunk_section.setVisible(False)
        right_layout.addWidget(self._hunk_section)

        # Diff viewer
        self._diff_view = QTextEdit()
        self._diff_view.setReadOnly(True)
        self._diff_view.setFont(QFont("Consolas, Monaco, Courier New", 12))
        self._diff_view.setStyleSheet(f"""
            QTextEdit {{
                background-color: {tc.get("bg_code_block")}; color: {tc.get("text_primary")}; border: none;
                font-family: 'Consolas', 'Monaco', 'Courier New', monospace;
                font-size: {tc.FONT_MD}px; line-height: 150%;
            }}
        """)
        right_layout.addWidget(self._diff_view)

        splitter.addWidget(right)
        splitter.setSizes([220, 580])

        layout.addWidget(splitter)

        # Welcome state
        self._show_empty_state()

    def _show_empty_state(self) -> None:
        self._hunk_section.setVisible(False)
        self._diff_view.setHtml(
            f'<div style="color:{tc.get("text_muted")}; padding:40px; text-align:center; font-size:{tc.FONT_BASE}px;">'
            "No pending changes.<br><br>"
            "When the AI proposes file modifications, they will appear here<br>"
            "for review before being applied to your project.<br><br>"
            "In Agent mode the AI edits files directly; those edits are listed<br>"
            "here too, each with a diff and a Rollback button."
            "</div>"
        )

    # ── Public API ───────────────────────────────────────────────

    def add_change(self, path: str, original: str, proposed: str) -> None:
        """Add a proposed file change for review."""
        change = FileChange(
            path=path, original=original, proposed=proposed, root=self._project_root
        )
        self._changes[path] = change
        self._refresh_list()

    def update_change(self, path: str, proposed: str) -> None:
        """Update the proposed content of an existing tracked change.

        If the path is not already tracked, adds it as a new change
        (reading the original content from disk if the project root is set).
        """
        if path in self._changes:
            self._changes[path].proposed = proposed
            self._refresh_list()
        elif self._project_root:
            # New file change — read original from disk
            original = ""
            target = self._project_root / path
            if target.exists():
                try:
                    original = target.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    pass
            self.add_change(path, original, proposed)

    def record_applied(
        self,
        path: str,
        original: bytes | str | None,
        written: bytes | str,
        *,
        root: str | Path | None = None,
        command: str | None = None,
    ) -> None:
        """Record an edit the AI already made to disk (Agent mode).

        ``original`` is the file's content just before the edit, or
        ``None`` if the edit created the file. Bytes are kept exactly so
        a rollback restores line endings and encoding too. The entry is
        listed as applied, with a diff and a Rollback button.

        Several edits to one file fold into a single entry that still
        rolls back to the content from before the first of them, as long
        as nothing else touched the file in between. If something did
        (the user edited it by hand), a new entry starts from that
        content, so a rollback can't discard work the AI didn't do.

        A change applied earlier through the review flow folds in the
        same way, keeping the content from before that change as the
        rollback point. Any other entry for the path (a proposal still
        pending, a rejected or rolled-back one) describes a file that no
        longer exists in that form and is replaced.

        ``root`` is the project the edit was made in (the open one by
        default). An edit reported for a project that is no longer the
        open one is filed under its own project, not shown here.

        ``command`` is given when the edit was found by comparing the
        project before and after a shell command (a formatter, say),
        not made through a file tool.
        """
        before = _as_bytes(original)
        after = _as_bytes(written) or b""
        project = Path(root) if root is not None else self._project_root
        visible = _root_key(project) == _root_key(self._project_root)
        changes = (
            self._changes if visible else self._changes_by_root.setdefault(_root_key(project), {})
        )
        existing = changes.get(path)
        if (
            existing is not None
            and existing.status == "applied"
            and before is not None
            and _same_content(existing, before)
        ):
            if not existing.in_place:
                # Applied from a proposal: from here on it is restored
                # from memory like any other in-place change.
                existing.in_place = True
                existing.created = existing.backup_path is None and not existing.original
                existing.disk_original = None if existing.created else _as_bytes(existing.original)
            existing.proposed = _as_text(after)
            existing.disk_written = after
            existing.during_command = command or existing.during_command
        else:
            # Re-inserted so the newest edit is last in the list.
            changes.pop(path, None)
            changes[path] = FileChange(
                path=path,
                original=_as_text(before),
                proposed=_as_text(after),
                status="applied",
                in_place=True,
                created=before is None,
                disk_original=before,
                disk_written=after,
                root=project,
                during_command=command,
            )
        if not visible:
            return
        self._refresh_list()
        if self._get_selected_path() == path:
            self._on_file_selected(self._file_list.currentRow())

    def show_change(self, path: str) -> bool:
        """Select ``path`` in the list. False if it isn't tracked."""
        for row in range(self._file_list.count()):
            if self._file_list.item(row).data(Qt.ItemDataRole.UserRole) == path:
                self._file_list.setCurrentRow(row)
                return True
        return False

    def clear_reviewed(self) -> int:
        """Drop every entry that isn't waiting for a decision.

        Returns how many were removed. Nothing on disk changes: this
        only tidies the list once applied, rejected and rolled-back
        entries have been looked at.
        """
        done = [p for p, c in self._changes.items() if c.status != "pending"]
        for path in done:
            del self._changes[path]
        if done:
            self._refresh_list()
            if not self._changes:
                self._show_empty_state()
        return len(done)

    def clear(self) -> None:
        """Remove all changes."""
        self._changes.clear()
        self._refresh_list()
        self._show_empty_state()

    # ── Internal ─────────────────────────────────────────────────

    def _refresh_list(self) -> None:
        # Remember the selection: clear() drops it, and post-apply UI
        # (status label, hunk section) is rebuilt via _on_file_selected,
        # which needs a valid current row to fire.
        selected_path = self._get_selected_path()
        self._file_list.clear()
        pending = 0
        for path, change in self._changes.items():
            status_icons = {
                "pending": "●",
                "applied": "✓",
                "rejected": "✗",
                "rolled_back": "↩",
            }
            status_colors = {
                "pending": tc.get("cs_pending"),
                "applied": tc.get("cs_applied"),
                "rejected": tc.get("cs_rejected"),
                "rolled_back": tc.get("cs_rolledback"),
            }
            icon = status_icons.get(change.status, "?")
            color = status_colors.get(change.status, tc.get("cs_rolledback"))

            item = QListWidgetItem(f"{icon}  {path}")
            item.setForeground(QColor(color))
            item.setData(Qt.ItemDataRole.UserRole, path)
            self._file_list.addItem(item)

            if change.status == "pending":
                pending += 1

            if path == selected_path:
                self._file_list.setCurrentRow(self._file_list.count() - 1)

        # Summary stats
        total_added = 0
        total_removed = 0
        for change in self._changes.values():
            orig_lines = len(change.original.splitlines())
            prop_lines = len(change.proposed.splitlines())
            if prop_lines > orig_lines:
                total_added += prop_lines - orig_lines
            else:
                total_removed += orig_lines - prop_lines

        self._count_label.setText(f"{len(self._changes)} files · {pending} pending")
        if total_added or total_removed:
            self._summary_label.setText(f"+{total_added} / -{total_removed} lines")
        else:
            self._summary_label.setText("")
        self._apply_all_btn.setEnabled(pending > 0)
        self._reject_all_btn.setEnabled(pending > 0)
        self._clear_btn.setEnabled(len(self._changes) > pending)
        self._update_nav_buttons()
        if self._file_list.count() and self._file_list.currentRow() < 0:
            # A list with files in it always shows one of them. With
            # nothing selected the pane kept its "No pending changes"
            # text beside a full list of the agent's edits, which read
            # as "there is nothing to look at".
            self._file_list.setCurrentRow(0)

    def _on_file_selected(self, row: int) -> None:
        if row < 0:
            self._hunk_section.setVisible(False)
            return
        item = self._file_list.item(row)
        if not item:
            return
        path = item.data(Qt.ItemDataRole.UserRole)
        change = self._changes.get(path)
        if not change:
            return

        self._file_path_label.setText(path)

        status_text = {
            "pending": "Pending review",
            "applied": "Applied ✓",
            "rejected": "Rejected",
            "rolled_back": "Rolled back",
        }
        label = status_text.get(change.status, "")
        if change.in_place and change.status == "applied":
            label = "Created by the agent ✓" if change.created else "Edited by the agent ✓"
            if change.during_command:
                label = "Changed while a command ran ✓"
        self._file_status_label.setText(label)

        # Show/hide buttons based on status
        is_pending = change.status == "pending"
        is_applied = change.status == "applied"
        self._apply_btn.setVisible(is_pending)
        self._reject_btn.setVisible(is_pending)
        self._rollback_btn.setVisible(is_applied)

        # Per-hunk selection
        self._populate_hunks(change)

        # Generate diff
        self._show_diff(change)

    def _show_diff(self, change: FileChange) -> None:
        """Show a colored unified diff."""
        original_lines = change.original.splitlines(keepends=True)
        proposed_lines = change.proposed.splitlines(keepends=True)

        diff = difflib.unified_diff(
            original_lines,
            proposed_lines,
            fromfile=f"a/{change.path}",
            tofile=f"b/{change.path}",
            lineterm="",
        )

        html_parts = [
            f'<pre style="font-family:monospace; font-size:{tc.FONT_MD}px; line-height:160%; margin:8px;">'
        ]

        # Every line ends in a newline inside the <pre>. Added and
        # removed lines used to rely on ``display:block``, which Qt's
        # rich text ignores on a span, so they ran together on one line.
        for line in diff:
            line = line.rstrip("\n")
            escaped = line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

            if line.startswith("+++") or line.startswith("---"):
                html_parts.append(
                    f'<span style="color:{tc.get("diff_meta_fg")};">{escaped}</span>\n'
                )
            elif line.startswith("@@"):
                html_parts.append(
                    f'<span style="color:{tc.get("diff_hunk_fg")};">{escaped}</span>\n'
                )
            elif line.startswith("+"):
                html_parts.append(
                    f'<span style="background:{tc.get("bg_diff_add")}; color:{tc.get("diff_add_fg")};">'
                    f"{escaped}</span>\n"
                )
            elif line.startswith("-"):
                html_parts.append(
                    f'<span style="background:{tc.get("bg_diff_del")}; color:{tc.get("diff_del_fg")};">'
                    f"{escaped}</span>\n"
                )
            else:
                html_parts.append(
                    f'<span style="color:{tc.get("diff_meta_fg")};">{escaped}</span>\n'
                )

        html_parts.append("</pre>")

        if len(html_parts) == 2:
            # No diff (new file)
            html_parts = [
                f'<pre style="font-family:monospace; font-size:{tc.FONT_MD}px; margin:8px;">',
                f'<span style="color:{tc.get("diff_add_fg")};">New file — full content shown below:</span>\n\n',
            ]
            escaped = (
                change.proposed.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            )
            html_parts.append(f'<span style="color:{tc.get("text_primary")};">{escaped}</span>')
            html_parts.append("</pre>")

        self._diff_view.setHtml("".join(html_parts))

    def _get_selected_path(self) -> str | None:
        item = self._file_list.currentItem()
        if not item:
            return None
        return item.data(Qt.ItemDataRole.UserRole)

    def _write_change(self, change: FileChange, content: str) -> None:
        """Back up the on-disk file (once) and write ``content`` to it.

        The backup is only taken the first time a change touches disk
        (``backup_path is None``), so after a partial hunk apply a later
        apply/rollback still restores the true pre-change file.
        """
        root = self._root_of(change)
        if not root:
            return
        target = root / change.path
        if target.exists() and change.backup_path is None:
            # Backup using centralized backup location
            from polyglot_ai.core.ai.code_applier import _create_backup

            backup_path = _create_backup(target)
            if backup_path:
                change.backup_path = str(backup_path)

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def _apply_selected(self) -> None:
        path = self._get_selected_path()
        if not path:
            return
        change = self._changes.get(path)
        if not change or change.status != "pending":
            return

        self._write_change(change, change.proposed)
        logger.info("Applied change to %s", path)

        change.status = "applied"
        self._refresh_list()
        self._on_file_selected(self._file_list.currentRow())
        self.change_applied.emit(path)

    # ── Per-hunk apply ───────────────────────────────────────────
    #
    # Partial-apply model: applying a subset of hunks writes the
    # composed content to disk and rebases the change on it —
    # ``original`` becomes the newly written content, ``proposed``
    # stays, status stays "pending". The remaining hunks are then
    # recomputed naturally on the next render (the diff of the new
    # original vs proposed is exactly the unapplied hunks). Selecting
    # every hunk short-circuits into the ordinary whole-file apply, so
    # the change flips to "applied" only when everything is taken.
    # Rollback keeps working because _write_change backs the file up
    # only on the first write.

    def _populate_hunks(self, change: FileChange) -> None:
        """Rebuild the per-hunk checkbox list for the selected change.

        The section is shown only for pending changes with two or more
        hunks — with a single hunk, partial apply degenerates to the
        whole-file Apply button.
        """
        while self._hunk_list_layout.count():
            item = self._hunk_list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._hunk_checkboxes = []

        hunks = split_hunks(change.original, change.proposed) if change.status == "pending" else []
        if len(hunks) < 2:
            self._hunk_section.setVisible(False)
            return

        for i, hunk in enumerate(hunks):
            first_change = next((line for line in hunk.lines if line.startswith(("+", "-"))), "")
            if len(first_change) > 60:
                first_change = first_change[:57] + "…"
            checkbox = QCheckBox(f"Hunk {i + 1}  {hunk.header}  {first_change}")
            checkbox.setChecked(True)
            checkbox.setStyleSheet(
                f"QCheckBox {{ color: {tc.get('text_primary')}; font-size: {tc.FONT_SM}px; "
                f"font-family: 'Consolas', 'Monaco', 'Courier New', monospace; spacing: 6px; }}"
            )
            checkbox.setToolTip(hunk.preview)
            checkbox.toggled.connect(self._update_apply_hunks_btn)
            self._hunk_list_layout.addWidget(checkbox)
            self._hunk_checkboxes.append(checkbox)

        self._hunk_section.setVisible(True)
        self._update_apply_hunks_btn()

    def _update_apply_hunks_btn(self) -> None:
        checked = sum(1 for cb in self._hunk_checkboxes if cb.isChecked())
        total = len(self._hunk_checkboxes)
        self._apply_hunks_btn.setText(f"Apply Selected Hunks ({checked}/{total})")
        self._apply_hunks_btn.setEnabled(checked > 0)

    def _apply_selected_hunks(self) -> None:
        path = self._get_selected_path()
        if not path:
            return
        change = self._changes.get(path)
        if not change or change.status != "pending":
            return

        selected = [i for i, cb in enumerate(self._hunk_checkboxes) if cb.isChecked()]
        if not selected:
            return
        if len(selected) == len(self._hunk_checkboxes):
            # Everything checked — identical to a whole-file apply.
            self._apply_selected()
            return

        partial = apply_hunks(change.original, change.proposed, selected)
        self._write_change(change, partial)
        logger.info("Applied %d/%d hunks to %s", len(selected), len(self._hunk_checkboxes), path)

        # Rebase: the written content is the new baseline; the change
        # stays pending with only the unapplied hunks remaining.
        change.original = partial
        self._refresh_list()
        self._on_file_selected(self._file_list.currentRow())
        # The file on disk changed — notify listeners just like a full
        # apply (the signal means "this path was written", not "done").
        self.change_applied.emit(path)

    def _reject_selected(self) -> None:
        path = self._get_selected_path()
        if not path:
            return
        change = self._changes.get(path)
        if not change or change.status != "pending":
            return

        change.status = "rejected"
        self._refresh_list()
        self._on_file_selected(self._file_list.currentRow())
        self.change_rejected.emit(path)

    def _rollback_selected(self) -> None:
        path = self._get_selected_path()
        if not path:
            return
        change = self._changes.get(path)
        if not change or change.status != "applied":
            return

        if change.in_place:
            if not self._rollback_in_place(change):
                return
        elif self._root_of(change) and change.backup_path:
            target = self._root_of(change) / path
            backup = Path(change.backup_path)
            if backup.exists():
                target.write_text(backup.read_text(encoding="utf-8"), encoding="utf-8")
                backup.unlink()
                logger.info("Rolled back %s", path)

        change.status = "rolled_back"
        self._refresh_list()
        self._on_file_selected(self._file_list.currentRow())
        self.change_rolledback.emit(path)

    def _rollback_in_place(self, change: FileChange) -> bool:
        """Undo an Agent-mode edit. False if nothing was changed.

        The file is put back to ``change.original``, or removed if the
        AI created it. When the file no longer holds what the AI wrote
        (someone edited it since), the user is asked first, because the
        rollback would discard that later edit too.
        """
        root = self._root_of(change)
        if not root:
            return False
        target = root / change.path
        try:
            current = target.read_bytes() if target.is_file() else None
        except OSError:
            current = None
        if current != change.disk_written:
            if not self._confirm_discard_later_edits(change.path):
                return False
        elif change.during_command and not self._confirm_command_rollback(change):
            return False
        try:
            if change.created or change.disk_original is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(change.disk_original)
        except OSError as exc:
            logger.warning("Could not roll back %s: %s", change.path, exc)
            QMessageBox.warning(self, "Rollback", f"Couldn't roll back {change.path}:\n{exc}")
            return False
        logger.info("Rolled back agent edit to %s", change.path)
        return True

    def _confirm_command_rollback(self, change: FileChange) -> bool:
        """Ask before undoing a change that a command is believed to have made.

        It was found by comparing the project before and after the
        command. A save made at the same moment outside this app (in
        another editor) looks identical, so the user gets to say.
        """
        answer = QMessageBox.question(
            self,
            "Rollback",
            f"{change.path} changed while this command was running:\n\n"
            f"    {change.during_command}\n\n"
            "If you also edited the file in another program during that time, "
            "rolling back will discard that edit too. Roll back?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _confirm_discard_later_edits(self, path: str) -> bool:
        answer = QMessageBox.question(
            self,
            "Rollback",
            f"{path} has changed since the AI edited it.\n\n"
            "Rolling back will also discard those later changes. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _apply_all(self) -> None:
        paths = [p for p, c in self._changes.items() if c.status == "pending"]
        for path in paths:
            self._file_list.setCurrentRow(
                next(
                    i
                    for i in range(self._file_list.count())
                    if self._file_list.item(i).data(Qt.ItemDataRole.UserRole) == path
                )
            )
            self._apply_selected()

    def _reject_all(self) -> None:
        for path, change in self._changes.items():
            if change.status == "pending":
                change.status = "rejected"
                self.change_rejected.emit(path)
        self._refresh_list()

    # ── Review All navigation ────────────────────────────────────

    def _review_prev(self) -> None:
        row = self._file_list.currentRow()
        if row > 0:
            self._file_list.setCurrentRow(row - 1)
        self._update_nav_buttons()

    def _review_next(self) -> None:
        row = self._file_list.currentRow()
        if row < self._file_list.count() - 1:
            self._file_list.setCurrentRow(row + 1)
        self._update_nav_buttons()

    def _update_nav_buttons(self) -> None:
        count = self._file_list.count()
        show = count > 1
        self._prev_btn.setVisible(show)
        self._next_btn.setVisible(show)
        if show:
            row = self._file_list.currentRow()
            self._prev_btn.setEnabled(row > 0)
            self._next_btn.setEnabled(row < count - 1)
