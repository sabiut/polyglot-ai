"""Plan step card widget — shows a single step with status and actions."""

from __future__ import annotations

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.core.ai.plan_models import PlanStatus, PlanStep, PlanStepStatus
from polyglot_ai.ui import theme_colors as tc

# Status → (icon, border color token, text color token)
_STATUS_STYLE = {
    PlanStepStatus.PENDING: ("○", "plan_pending", "text_secondary"),
    PlanStepStatus.APPROVED: ("◉", "plan_approved", "plan_approved"),
    PlanStepStatus.SKIPPED: ("⊘", "plan_skipped", "text_muted"),
    PlanStepStatus.IN_PROGRESS: ("◐", "plan_in_progress", "plan_in_progress"),
    PlanStepStatus.COMPLETED: ("✓", "plan_completed", "plan_completed"),
    PlanStepStatus.NEEDS_INPUT: ("?", "accent_info", "accent_info"),
    PlanStepStatus.FAILED: ("✗", "plan_failed", "plan_failed"),
}

_BTN_STYLE = """
    QPushButton {{
        background: {bg}; color: {fg}; font-size: {fs}px; font-weight: 600;
        border: none; border-radius: 4px; padding: 3px 10px;
    }}
    QPushButton:hover {{ background: {hover}; }}
"""


class PlanStepCard(QWidget):
    """A single step in a plan — shows status, title, files, and action buttons."""

    approve_clicked = pyqtSignal(int)  # step index
    skip_clicked = pyqtSignal(int)
    retry_clicked = pyqtSignal(int)

    def __init__(self, step: PlanStep, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._step = step
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        self.setObjectName("stepCard")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(4)

        # Row 1: status icon + step number + title + action buttons
        top_row = QHBoxLayout()
        top_row.setSpacing(8)

        self._status_icon = QLabel()
        self._status_icon.setFixedWidth(18)
        top_row.addWidget(self._status_icon)

        step_num = QLabel(f"{step.index + 1}.")
        step_num.setFixedWidth(20)
        step_num.setStyleSheet(
            f"color: {tc.get('text_tertiary')}; font-size: {tc.FONT_MD}px; "
            f"font-weight: bold; background: transparent;"
        )
        top_row.addWidget(step_num)

        title_label = QLabel(step.title)
        title_label.setStyleSheet(
            f"color: {tc.get('text_heading')}; font-size: {tc.FONT_BASE}px; "
            f"font-weight: 600; background: transparent;"
        )
        title_label.setWordWrap(True)
        top_row.addWidget(title_label, stretch=1)

        # Action buttons
        self._btn_container = QWidget()
        self._btn_container.setStyleSheet("background: transparent;")
        btn_layout = QHBoxLayout(self._btn_container)
        btn_layout.setContentsMargins(0, 0, 0, 0)
        btn_layout.setSpacing(4)

        def action(label, signal, bg, fg, hover):
            button = QPushButton(label)
            button.setStyleSheet(
                _BTN_STYLE.format(bg=tc.get(bg), fg=tc.get(fg), hover=tc.get(hover), fs=tc.FONT_SM)
            )
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda: signal.emit(self._step.index))
            btn_layout.addWidget(button)
            return button

        self._approve = action(
            "Approve",
            self.approve_clicked,
            "bg_feedback_pos",
            "accent_success_muted",
            "bg_feedback_pos_hover",
        )
        self._skip = action(
            "Skip", self.skip_clicked, "border_secondary", "text_secondary", "border_menu"
        )
        self._retry = action(
            "Retry", self.retry_clicked, "bg_feedback_neg", "accent_error", "bg_feedback_neg_hover"
        )

        top_row.addWidget(self._btn_container)
        layout.addLayout(top_row)

        if step.verification:
            required = QLabel()
            required.setTextFormat(Qt.TextFormat.PlainText)
            required.setWordWrap(True)
            label = (
                "Equivalent pytest check"
                if step.verification_mode == "equivalent"
                else "Required check"
            )
            required.setText(f"{label} · {step.verification}")
            layout.addWidget(required)
        if step.verification_outputs:
            required = QLabel()
            required.setTextFormat(Qt.TextFormat.PlainText)
            required.setWordWrap(True)
            required.setText("Generated reports · " + ", ".join(step.verification_outputs))
            layout.addWidget(required)

        # Row 2: files affected (as chips)
        if step.files_affected:
            files_row = QHBoxLayout()
            files_row.setSpacing(4)
            files_row.setContentsMargins(26, 0, 0, 0)
            for f in step.files_affected[:5]:
                chip = QLabel(f)
                chip.setStyleSheet(
                    f"background: {tc.get('bg_info')}; color: {tc.get('accent_info')}; "
                    f"font-size: {tc.FONT_SM}px; "
                    f"padding: 1px 6px; border-radius: 3px; font-family: monospace;"
                )
                files_row.addWidget(chip)
            files_row.addStretch()
            layout.addLayout(files_row)

        # Row 3: description (compact)
        if step.description and step.description != step.title:
            desc = QLabel(step.description[:150])
            desc.setWordWrap(True)
            desc.setStyleSheet(
                f"color: {tc.get('text_tertiary')}; font-size: {tc.FONT_SM}px; "
                f"background: transparent; padding-left: 26px;"
            )
            layout.addWidget(desc)

        self._result = QLabel()
        self._result.setTextFormat(Qt.TextFormat.PlainText)
        self._result.setWordWrap(True)
        self._result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self._result)
        self._displayed = None
        self.update_step(step)

    def update_step(self, step: PlanStep, plan_status=PlanStatus.DRAFT) -> None:
        """Refresh even when the same mutable step object changes status."""
        self._step = step
        displayed = (plan_status, step.status, step.result)
        if self._displayed == displayed:
            return
        self._displayed = displayed
        pending = plan_status == PlanStatus.DRAFT and step.status == PlanStepStatus.PENDING
        retry = plan_status == PlanStatus.PAUSED and step.status == PlanStepStatus.FAILED
        for button, enabled in (
            (self._approve, pending),
            (self._skip, pending),
            (self._retry, retry),
        ):
            button.setEnabled(enabled)
            button.setVisible(enabled)
        self._btn_container.setVisible(pending or retry)
        text = step.result or ""
        if step.status == PlanStepStatus.COMPLETED:
            text = text[:100] + ("…" if len(text) > 100 else "")
        elif step.status not in (PlanStepStatus.FAILED, PlanStepStatus.NEEDS_INPUT) and not (
            plan_status == PlanStatus.PAUSED and step.status == PlanStepStatus.APPROVED
        ):
            text = ""
        self._result.setText(text)
        self._result.setVisible(bool(text))
        color = tc.get(_STATUS_STYLE[step.status][2])
        self._result.setStyleSheet(
            f"color: {color}; font-size: {tc.FONT_SM}px; background: transparent; "
            "padding-left: 26px; font-style: italic;"
        )
        icon, border_token, text_token = _STATUS_STYLE.get(
            step.status, ("○", "plan_pending", "text_secondary")
        )
        self._status_icon.setText(icon)
        self._status_icon.setStyleSheet(
            f"color: {tc.get(text_token)}; font-size: {tc.FONT_LG}px; background: transparent;"
        )
        self.setStyleSheet(
            f"QWidget#stepCard {{ background: {tc.get('bg_surface')}; "
            f"border-left: 3px solid {tc.get(border_token)}; border-radius: 6px; }}"
        )
