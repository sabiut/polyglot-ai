"""The window that asks before an approved loop's changes are committed."""

from __future__ import annotations

import html

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QIcon, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.ui import theme_colors as tc
from polyglot_ai.ui.panels.git_dialogs import validate_branch_name

_WIDTH = 640


def _label(text: str = "", color: str = "text_primary", *, size=tc.FONT_BASE, bold=False) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setStyleSheet(
        f"color: {tc.get(color)}; font-size: {size}px; background: transparent; border: none;"
        + (" font-weight: 600;" if bold else "")
    )
    return label


def _card(name: str, *, background="bg_card", border="border_card") -> tuple[QFrame, QVBoxLayout]:
    card = QFrame()
    card.setObjectName(name)
    card.setStyleSheet(
        f"QFrame#{name} {{ background: {tc.get(background)}; "
        f"border: 1px solid {tc.get(border)}; border-radius: {tc.RADIUS_MD}px; }}"
    )
    layout = QVBoxLayout(card)
    layout.setContentsMargins(14, 12, 14, 12)
    layout.setSpacing(8)
    return card, layout


def _path_html(path: str) -> str:
    """The folder quieter than the name, which is what is looked for."""
    folder, slash, name = path.rpartition("/")
    return (
        f'<span style="color:{tc.get("text_tertiary")}">{html.escape(folder + slash)}</span>'
        f"{html.escape(name)}"
    )


def _quiet_button(text: str) -> QPushButton:
    button = QPushButton(text)
    button.setIcon(QIcon())
    button.setAutoDefault(False)
    button.setStyleSheet(
        f"QPushButton {{ background: transparent; color: {tc.get('text_primary')}; "
        f"border: 1px solid {tc.get('border_input')}; font-weight: normal; }}"
        f"QPushButton:hover {{ background: {tc.get('bg_hover')}; }}"
        f"QPushButton:focus {{ border-color: {tc.get('border_focus')}; }}"
    )
    return button


class ShipDialog(QDialog):
    """What will happen, the text to check, the files, and one main button."""

    def __init__(
        self,
        parent: QWidget | None,
        action: str,
        steps: list[str],
        files: list[str],
        notes: list[str],
        *,
        unknown_request: bool = False,
        message: str | None = None,
        branch: str | None = None,
        pr_title: str | None = None,
        pr_body: str = "",
    ) -> None:
        """``None`` leaves a field out: this action has no use for it."""
        super().__init__(parent)
        self.setWindowTitle(action)
        self._steps, self._branch = steps, branch
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        content = QWidget()
        content.setObjectName("shipContent")
        content.setStyleSheet("QWidget#shipContent { background: transparent; }")
        body = QVBoxLayout(content)
        body.setContentsMargins(20, 18, 20, 18)
        body.setSpacing(16)

        body.addWidget(self._steps_card())
        if notes:
            body.addWidget(self._notes_card(notes))
        self.acknowledge = None
        if unknown_request:
            self.acknowledge = QCheckBox(
                "I checked the destination and want to push to this branch"
            )
            body.addWidget(self.acknowledge)
        self.branch_edit = self.message_edit = self.title_edit = self.body_edit = None
        if branch is not None:
            self.branch_edit = QLineEdit(branch)
            self.branch_error = _label("", "accent_error", size=tc.FONT_MD)
            self.branch_error.hide()
            self._field(body, "Branch name", self.branch_edit, self.branch_error)
        if message is not None:
            self.message_edit = self._editor(message, 7)
            self._field(body, "Commit message", self.message_edit)
        self.draft = QCheckBox("Open as draft") if pr_title is not None else None
        if pr_title is not None:
            self.title_edit = QLineEdit(pr_title)
            self.title_edit.setCursorPosition(0)
            self.body_edit = self._editor(pr_body, 9)
            self._field(body, "Pull request title", self.title_edit)
            self._field(body, "Pull request description", self.body_edit)
            body.addWidget(self.draft)
        if files:
            self._field(body, f"Files to commit ({len(files)})", self._files_card(files))
        body.addStretch()

        scroll = QScrollArea()
        scroll.setObjectName("shipScroll")
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea#shipScroll { background: transparent; border: none; }")
        scroll.viewport().setAutoFillBackground(False)
        scroll.setWidget(content)
        outer.addWidget(scroll, stretch=1)
        footer = self._footer(action)
        outer.addWidget(footer)

        for edit in (self.branch_edit, self.message_edit, self.title_edit):
            if edit is not None:
                edit.textChanged.connect(self._refresh)
        if self.acknowledge:
            self.acknowledge.toggled.connect(self._refresh)
        self._refresh()
        # The button says what Enter does; nothing is selected to type over.
        self.go.setFocus()

        # As tall as it needs to be, and never taller than the screen: the
        # buttons stay in view and what is above them scrolls.
        self.setMinimumWidth(480)
        content.ensurePolished()
        needed = body.heightForWidth(_WIDTH) if body.hasHeightForWidth() else 0
        needed = max(needed, content.sizeHint().height()) + footer.sizeHint().height()
        screen = (parent.screen() if parent else None) or self.screen()
        limit = int(screen.availableGeometry().height() * 0.85) if screen else 800
        self.resize(_WIDTH, min(needed, limit))

    # ── Parts ──

    def _steps_card(self) -> QFrame:
        card, layout = _card("shipSteps")
        self._step_labels = []
        for number, step in enumerate(self._steps, 1):
            row = QHBoxLayout()
            row.setSpacing(10)
            if len(self._steps) > 1:
                badge = QLabel(str(number))
                badge.setFixedSize(20, 20)
                badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
                badge.setStyleSheet(
                    f"background: {tc.get('bg_active')}; color: {tc.get('text_heading')}; "
                    f"border-radius: 10px; font-size: {tc.FONT_SM}px; font-weight: 600;"
                )
                row.addWidget(badge, alignment=Qt.AlignmentFlag.AlignTop)
            label = _label(step)
            self._step_labels.append(label)
            row.addWidget(label, stretch=1)
            layout.addLayout(row)
        return card

    @staticmethod
    def _notes_card(notes: list[str]) -> QFrame:
        card, layout = _card(
            "shipNotes", background="bg_feedback_warn", border="border_feedback_warn"
        )
        layout.addWidget(_label("⚠  Before you continue", "text_heading", bold=True))
        for note in notes:
            if note.startswith("Existing commits in the outgoing range\n"):
                viewer = QPlainTextEdit()
                viewer.setReadOnly(True)
                viewer.setPlainText(note)
                viewer.setMinimumHeight(130)
                layout.addWidget(viewer)
            else:
                layout.addWidget(_label(note))
        return card

    @staticmethod
    def _editor(text: str, lines: int) -> QPlainTextEdit:
        edit = QPlainTextEdit(text)
        edit.setTabChangesFocus(True)
        edit.setFixedHeight(edit.fontMetrics().lineSpacing() * lines + 22)
        return edit

    @staticmethod
    def _files_card(files: list[str]) -> QScrollArea:
        listing = QLabel("<br>".join(_path_html(path) for path in files))
        listing.setTextFormat(Qt.TextFormat.RichText)
        listing.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        listing.setAlignment(Qt.AlignmentFlag.AlignTop)
        listing.setStyleSheet(
            f"color: {tc.get('text_primary')}; font-size: {tc.FONT_MD}px; "
            "background: transparent; border: none; padding: 8px 12px;"
        )
        area = QScrollArea()
        area.setObjectName("shipFiles")
        area.setWidgetResizable(True)
        area.setStyleSheet(
            f"QScrollArea#shipFiles {{ background: {tc.get('bg_card')}; "
            f"border: 1px solid {tc.get('border_card')}; border-radius: {tc.RADIUS_MD}px; }}"
        )
        area.viewport().setAutoFillBackground(False)
        area.setWidget(listing)
        listing.setAutoFillBackground(False)
        listing.ensurePolished()
        area.setFixedHeight(min(listing.sizeHint().height() + 4, 230))
        return area

    @staticmethod
    def _field(layout: QVBoxLayout, name: str, *widgets: QWidget) -> None:
        box = QVBoxLayout()
        box.setSpacing(6)
        title = _label(name, "text_secondary", size=tc.FONT_MD, bold=True)
        title.setBuddy(widgets[0])
        widgets[0].setAccessibleName(name)
        box.addWidget(title)
        for widget in widgets:
            box.addWidget(widget)
        layout.addLayout(box)

    def _footer(self, action: str) -> QFrame:
        footer = QFrame()
        footer.setObjectName("shipFooter")
        footer.setStyleSheet(
            f"QFrame#shipFooter {{ background: {tc.get('bg_surface')}; "
            f"border: none; border-top: 1px solid {tc.get('border_primary')}; }}"
        )
        row = QHBoxLayout(footer)
        row.setContentsMargins(20, 12, 20, 12)
        row.setSpacing(8)
        row.addStretch()
        self.cancel = _quiet_button("Cancel")
        self.cancel.clicked.connect(self.reject)
        self.go = QPushButton(action)
        self.go.setDefault(True)
        self.go.clicked.connect(self.accept)
        for button in (self.cancel, self.go):
            button.setMinimumHeight(32)
            row.addWidget(button)
        for keys in ("Ctrl+Return", "Ctrl+Enter"):  # from inside a text box
            QShortcut(QKeySequence(keys), self, activated=self.go.click)
        return footer

    # ── As it is edited ──

    def _refresh(self) -> None:
        """Keep the steps true to the branch, and the button to what is filled in."""
        ready = self.acknowledge is None or self.acknowledge.isChecked()
        if self.branch_edit is not None:
            name = self.branch_edit.text().strip()
            wrong = "Enter a branch name." if not name else validate_branch_name(name)
            self.branch_error.setText(wrong or "")
            self.branch_error.setVisible(bool(wrong))
            ready = ready and not wrong
            if self._branch and not wrong:
                for label, step in zip(self._step_labels, self._steps):
                    label.setText(step.replace(self._branch, name))
        if self.message_edit is not None:
            ready = ready and bool(self.message_edit.toPlainText().strip())
        if self.title_edit is not None:
            ready = ready and bool(self.title_edit.text().strip())
        self.go.setEnabled(ready)


class RiskDialog(QDialog):
    """Which security problems to leave as they are, and why. The reason is kept."""

    def __init__(self, parent: QWidget | None, findings: list) -> None:
        super().__init__(parent)
        self.setWindowTitle("Accept a security risk")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(14)
        layout.addWidget(
            _label(
                "The problem stays in the code. What you don't tick goes back to the builder."
                if len(findings) > 1
                else "The problem stays in the code."
            )
        )
        card, rows = _card(
            "riskFindings", background="bg_feedback_warn", border="border_feedback_warn"
        )
        self.ticks: list[tuple[str, QCheckBox]] = []
        for finding in findings:
            tick = QCheckBox(f"{finding.id} · {finding.severity}")
            # One is what the button was clicked for; several are chosen one by one.
            tick.setChecked(len(findings) == 1)
            tick.setVisible(len(findings) > 1)
            tick.toggled.connect(self._refresh)
            self.ticks.append((finding.id, tick))
            rows.addWidget(tick)
            rows.addWidget(_label(finding.title, "text_heading", bold=True))
            where = f"{finding.file}:{finding.line}" if finding.line else finding.file
            rows.addWidget(_label(where, "text_secondary", size=tc.FONT_MD))
            if finding.impact:
                rows.addWidget(_label(finding.impact))
        layout.addWidget(card)
        self.reason = QLineEdit()
        self.reason.setPlaceholderText("For example: only used on my own computer")
        self.reason.textChanged.connect(self._refresh)
        ShipDialog._field(layout, "Why is this acceptable? (kept in the report)", self.reason)
        row = QHBoxLayout()
        row.addStretch()
        self.cancel = _quiet_button("Cancel")
        self.cancel.clicked.connect(self.reject)
        self.go = QPushButton("Accept risk")
        self.go.setDefault(True)
        self.go.clicked.connect(self.accept)
        for button in (self.cancel, self.go):
            button.setMinimumHeight(32)
            row.addWidget(button)
        layout.addLayout(row)
        self._refresh()
        self.reason.setFocus()

    def answer(self) -> tuple[list[str], str]:
        return [i for i, tick in self.ticks if tick.isChecked()], self.reason.text().strip()

    def _refresh(self, *_) -> None:
        chosen, reason = self.answer()
        self.go.setEnabled(bool(chosen and reason))


def inspect_templates(panel, root, approved, names, included):
    """Local-only, opt-in inspection. No template text enters the conversation."""
    from polyglot_ai.core.review import loop_ship
    from polyglot_ai.core.review.loop_changes import TrackingError

    dialog = QDialog(panel)
    dialog.setWindowTitle("Inspect environment templates locally")
    dialog.resize(660, 500)
    layout = QVBoxLayout(dialog)
    layout.addWidget(
        _label(
            "Check each file for real values before including it. The next step still requires commit confirmation."
        )
    )
    area = QScrollArea()
    area.setWidgetResizable(True)
    container = QWidget()
    rows = QVBoxLayout(container)
    choices = {}
    for name in names:
        rows.addWidget(_label(name, bold=True))
        try:
            text = loop_ship.inspect_template(root, name, approved[name])
        except (OSError, ValueError, TrackingError, loop_ship.ShipError):
            rows.addWidget(
                _label("Unavailable or changed. Review again before including this file.")
            )
            continue
        viewer = QPlainTextEdit()
        viewer.setReadOnly(True)
        viewer.setMinimumHeight(170)
        viewer.setPlainText(text)
        rows.addWidget(viewer)
        check = QCheckBox("I inspected this template and want to include it")
        check.setChecked(name in included)
        rows.addWidget(check)
        choices[name] = check
    area.setWidget(container)
    layout.addWidget(area)
    cancel = _quiet_button("Cancel")
    cancel.clicked.connect(dialog.reject)
    save = _quiet_button("Update selection")
    save.clicked.connect(dialog.accept)
    layout.addWidget(save)
    layout.addWidget(cancel)
    try:
        if dialog.exec() == QDialog.DialogCode.Accepted:
            return tuple(name for name, box in choices.items() if box.isChecked())
    finally:
        dialog.deleteLater()


def outgoing_dialog(panel, preview, paths, excluded, existing):
    """The subject list stays local even when the chat is exported."""
    dialog = QDialog(panel)
    dialog.setWindowTitle("Preview outgoing changes")
    dialog.resize(700, 480)
    layout = QVBoxLayout(dialog)
    layout.addWidget(_label(f"Destination · {preview.source}", bold=True))
    text = QPlainTextEdit()
    text.setReadOnly(True)
    lines = [f"Existing commits ({len(preview.commits)})", *preview.commits]
    if preview.request_commits:
        lines.extend(
            [
                "",
                f"Earlier commits in request to {preview.target} ({len(preview.request_commits)})",
                *preview.request_commits,
            ]
        )
    lines.extend(["", "Reviewed files in the commit" if existing else "Files to commit", *paths])
    if excluded:
        lines.extend(["", "Excluded", *excluded])
    text.setPlainText("\n".join(lines))
    layout.addWidget(text)
    close = _quiet_button("Close")
    close.clicked.connect(dialog.reject)
    layout.addWidget(close)
    try:
        dialog.exec()
    finally:
        dialog.deleteLater()
