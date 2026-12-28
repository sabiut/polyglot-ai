"""Compact live task controls. Activity entries never contain tool arguments."""

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from polyglot_ai.ui import theme_colors as tc
from polyglot_ai.ui.panels.chat_transcript import format_elapsed
from polyglot_ai.ui.panels.database_widgets import ElidedLabel


class TaskStrip(QWidget):
    def __init__(self, panel):
        super().__init__()
        self.panel = panel
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 2, 4, 4)
        layout.setSpacing(4)
        row = QHBoxLayout()
        layout.addLayout(row)
        self.summary = ElidedLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        row.addWidget(self.summary, 1)
        self.expand = QPushButton("Activity")
        self.expand.setCheckable(True)

        self.expand.clicked.connect(self.refresh)
        row.addWidget(self.expand)
        self.pause = QPushButton("Pause")
        self.pause.setToolTip(
            "Finish the current operation and wait before the next tool or request"
        )
        self.pause.clicked.connect(self.toggle)
        row.addWidget(self.pause)
        self.details, self.usage, self.history = ElidedLabel(), ElidedLabel(), ElidedLabel()
        for line in (self.details, self.usage, self.history):
            line.setTextFormat(Qt.TextFormat.PlainText)
            line.hide()
            self.expand.toggled.connect(line.setVisible)
            layout.addWidget(line)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.hide()

    def apply_theme(self):
        self.setStyleSheet(f"""
            QLabel {{ background: transparent; color: {tc.get("text_primary")}; font-size: {tc.FONT_SM}px; }}
            QPushButton {{
                color: {tc.get("text_primary")}; background: transparent;
                font-size: {tc.FONT_SM}px; padding: 4px 9px;
                border: 1px solid {tc.get("border_input")}; border-radius: {tc.RADIUS_SM}px;
            }}
            QPushButton:hover, QPushButton:checked {{ background: {tc.get("bg_hover")}; }}
            QPushButton:focus {{ border-color: {tc.get("accent_primary")}; }}
        """)

    def start(self):
        self.pause.setText("Pause")
        self.expand.setChecked(False)
        self.timer.start(1000)
        self.refresh()
        self.show()

    def finish(self):
        self.timer.stop()
        self.hide()

    def toggle(self):
        run = self.panel._task_run
        if run:
            if self.panel._executing_plan is not None:
                # Plan pauses unwind the step, including a pending retry.
                # Resume belongs to the Plan panel after the executor exits.
                self.panel._interrupt_plan()
                self.pause.setText("Pausing…")
                return
            run.pause(run.ready.is_set())
            self.pause.setText("Pause" if run.ready.is_set() else "Resume")
            self.refresh()

    def refresh(self):
        run = self.panel._task_run
        if not run:
            return
        state = run.state
        role = run.role
        if state:
            number = min(state.round + int(role == "Review"), state.config.max_rounds)
            role += (
                f" · review {number}/{state.config.max_rounds}" if number else " · before review"
            )
        if not run.ready.is_set():
            role = "Pause requested · " + role
        idle = format_elapsed(run.clock() - run.last_activity)
        queued = len(self.panel._message_queue.items)
        self.summary.set_full_text(
            f"{role} · {format_elapsed(run.elapsed)} · last activity {idle} ago"
            + (f" · {queued} queued" if queued else "")
        )
        if self.expand.isChecked():
            model = (
                state.reviewer_id
                if state and run.role in ("Review", "Security", "Audit")
                else self.panel._run_model
            )
            checks = ""
            if state:
                checks = (
                    f" · {len(state.project_checks)} recorded checks"
                    f" · {len(state.blocking())} open blockers"
                )
            self.details.set_full_text(f"{model} · {run.rounds} tool rounds{checks}")
            self.usage.set_full_text(
                f"{run.used:,} input tokens tracked · {run.attempts}/{run.retries} retries"
            )
            self.history.set_full_text(" → ".join(run.activity[-4:]))
