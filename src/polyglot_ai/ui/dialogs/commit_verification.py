"""Opt-in clean-copy verification. The model never sees custom commands or output."""

from dataclasses import replace
import subprocess

from PyQt6 import sip
from PyQt6.QtCore import Qt, QSignalBlocker
from PyQt6.QtWidgets import (
    QCheckBox,
    QTabBar,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QLayout,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
    QProgressBar,
)

from polyglot_ai.core.review import guided_verification as guided, loop_ship, published
from polyglot_ai.ui import theme_colors as tc
from .review_prompt import ReviewInput, style_actions


def _label(text="", *, heading=False):
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setText(text)
    if heading:
        label.setStyleSheet(f"color: {tc.get('text_heading')}; font-weight: 600;")
    return label


def _scroll():
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    contents = QWidget()
    contents.setObjectName("verificationRows")
    contents.setStyleSheet(
        f"#verificationRows {{background: {tc.get('bg_surface')};}}"
        f"QCheckBox {{color: {tc.get('text_heading')}; background: transparent; font-weight: 600; spacing: 8px; padding-top: 6px;}}"
        f"QCheckBox::indicator:unchecked {{border: 1px solid {tc.get('text_secondary')}; border-radius: 3px; background: {tc.get('bg_input')};}}"
        f"QCheckBox:disabled {{color: {tc.get('text_secondary')};}}"
        f"QLabel {{color: {tc.get('text_primary')};}}"
    )
    rows = QVBoxLayout(contents)
    rows.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)
    rows.setAlignment(Qt.AlignmentFlag.AlignTop)
    rows.setContentsMargins(12, 10, 12, 10)
    rows.setSpacing(6)
    scroll.setWidget(contents)
    scroll.setStyleSheet(
        f"QScrollArea {{ border: 1px solid {tc.get('border_input')}; border-radius: 6px; }}"
    )
    return scroll, rows


def _display(step):
    return step.command if step.directory == "." else f"[{step.directory}]  {step.command}"


class GuidedVerification(ReviewInput):
    def __init__(self, parent, root, sha, record, *, recovery=False, retry_plan=None):
        super().__init__(
            parent,
            "Verify commit " + sha[:12],
            "Choose checks to run on a temporary copy of this commit.",
            "Run selected checks",
            "Optional custom command at the project root",
        )
        self.root, self.sha = root, sha
        self.recovery = recovery
        self.loaded = False
        self.pending = retry_plan if retry_plan is not None else published.retry_plan(record)
        self.required_setup = {key for group in self.pending.values() for key in group}
        self.outstanding = published.outstanding(record)
        self.items = []
        self.selection = ()
        self.detected = _label("Reading the committed project…", heading=True)
        self.level = QTabBar()
        for level in guided.Level:
            self.level.addTab(level.name.capitalize())
        self.level.setStyleSheet(f"""
           QTabBar::tab {{
              background: {tc.get("bg_surface_raised")}; color: {tc.get("text_primary")};
              padding: 7px 11px; min-width: 36px; border: none; border-bottom: 2px solid transparent;
           }}
           QTabBar::tab:selected {{
              color: {tc.get("text_heading")}; font-weight: 600; border-bottom-color: {tc.get("accent_primary")};
           }}
           QTabBar::tab:hover {{background: {tc.get("bg_hover")};}}
        """)
        self.level.setCurrentIndex(guided.Level.RECOMMENDED)
        self.level.setMinimumHeight(30)
        self.level.setAccessibleName("Verification level")
        self.level.tabBarClicked.connect(self.preset)
        self.level.currentChanged.connect(self.preset)
        self.level.setEnabled(False)
        self.clear = QPushButton("Clear checks")
        self.clear.setAutoDefault(False)
        self.clear.clicked.connect(self.clear_checks)
        self.hint = _label()
        self.scroll, self.rows = _scroll()
        self.preflight = _label()
        self.prepare_inputs = QCheckBox()
        self.postgres = QCheckBox()
        for choice in (self.prepare_inputs, self.postgres):
            choice.hide()
            choice.setStyleSheet(f"color: {tc.get('text_primary')};")
            choice.toggled.connect(self.update_selection)
        self.field = self.findChild(QLineEdit)
        self.field.setMinimumWidth(0)
        self.field.setAccessibleName("Custom verification command")
        self.add = QPushButton("Add command")
        self.add.setAutoDefault(False)
        self.add.setMinimumHeight(34)
        secondary = f"""
          QPushButton {{
            color: {tc.get("text_primary")}; background: {tc.get("bg_surface_raised")};
            border: 1px solid {tc.get("border_input")}; border-radius: 5px; padding: 5px 9px;
          }}
          QPushButton:hover {{border-color: {tc.get("accent_primary")};}}
          QPushButton:disabled {{color: {tc.get("text_disabled")};}}
        """
        for control in (self.clear, self.add):
            control.setStyleSheet(secondary)
        self.add.clicked.connect(self.append_command)
        self.textValueChanged.connect(self.update_selection)
        heading = QHBoxLayout()
        heading.addWidget(self.detected, 1)
        heading.addWidget(self.level)
        heading.addWidget(self.clear)
        layout = self.layout()
        layout.insertLayout(1, heading)
        layout.insertWidget(2, self.hint)
        layout.insertWidget(3, self.scroll, 1)
        layout.insertWidget(4, self.preflight)
        layout.insertWidget(5, self.prepare_inputs)
        layout.insertWidget(6, self.postgres)
        layout.removeWidget(self.field)
        custom = QHBoxLayout()
        custom.addWidget(self.field, 1)
        custom.addWidget(self.add)
        layout.insertLayout(7, custom)
        layout.insertWidget(
            8,
            _label(
                "Only tracked files are copied. No untracked .env or Git metadata. Commands run with your account and network access and may affect other files and services. "
                "Never enter secrets. Only results and fingerprints are saved. 120 seconds per command."
            ),
        )
        self.action.setAutoDefault(False)
        self.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Cancel).setDefault(
            True
        )
        self.resize(
            min(720, int(self.screen().availableGeometry().width() * 0.92)),
            min(690, int(self.screen().availableGeometry().height() * 0.9)),
        )
        if recovery:
            self.setWindowTitle("Retry verification · " + sha[:12])
            self.level.setCurrentIndex(guided.Level.FULL)
            self.level.hide()
            self.add.hide()
            self.field.setPlaceholderText(
                "Enter the original custom command to retry with its setup"
            )
        self.update_selection()

    async def prepare(self, current, state=None):
        try:
            plan = await guided.suggest(self.root, self.sha, state, recovery=self.pending)
        except (OSError, ValueError, RuntimeError, loop_ship.ShipError, subprocess.SubprocessError):
            plan = guided.Plan(
                (), (), ("Unable to inspect this commit. Check that it is available locally.",)
            )
        if not sip.isdeleted(self) and self.isVisible() and current():
            self.populate(plan)

    def populate(self, plan):
        self.loaded = True
        touched = bool(self.items or self.textValue().strip())
        self.detected.setText(" · ".join(plan.detected) or "No supported project detected")
        self.level.setEnabled(bool(plan.checks))
        for step in guided.execution_plan(plan.checks):
            self._row(step)
        for note in plan.notes:
            self.rows.addWidget(_label(note))
        known = {published.command_key(s.key) for s in plan.checks}
        if self.required_setup - known:
            self.rows.addWidget(
                _label("Enter the original setup command first. Only its fingerprint was saved.")
            )
            if self.recovery:
                self.add.setText("Add setup")
                self.add.show()
        if self.outstanding - known:
            self.rows.addWidget(
                _label(
                    "An earlier check needs a retry. Its command was not saved. Enter the original command below."
                )
            )
        if not plan.checks:
            self.rows.addWidget(
                _label(
                    "No automatic checks available. Check the project's README or CI workflow and add a trusted command below."
                )
            )
        self.rows.activate()
        if not touched:
            self.preset()
        else:
            self.update_selection()

    def _row(self, step, position=None):
        text = step.title
        if published.command_key(step.key) in self.outstanding:
            text += "  ·  Retry needed"
        elif step.reviewed:
            text += "  ·  Passed in review"
        box = QCheckBox(text)
        box.setEnabled(not step.problem)
        box.setAccessibleDescription(_display(step) + " " + step.problem)
        box.toggled.connect(lambda checked: self.toggle(step, checked))
        command = _label(_display(step))
        command.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        command.setStyleSheet(
            f"padding-left: 21px; color: {tc.get('text_link')}; font-family: monospace;"
        )
        widgets = [box, command]
        if step.bin_root is not None:
            widgets.append(
                _label(
                    f"Uses the nearest installed Playwright in this package or its workspace up to {step.bin_root}/. No global fallback."
                )
            )
        if step.inputs.database:
            widgets.append(_label(f"Requires a test database ({step.inputs.database})."))
        if step.problem:
            widgets.append(_label(step.problem))
        if step.cleanup:
            widgets.append(_label("Automatic cleanup · " + step.cleanup))
        if position is None or position == len(self.items):
            for widget in widgets:
                self.rows.addWidget(widget)
            self.items.append((step, box))
        else:
            index = self.rows.indexOf(self.items[position][1])
            for offset, widget in enumerate(widgets):
                self.rows.insertWidget(index + offset, widget)
            self.items.insert(position, (step, box))
        return box

    def clear_checks(self):
        for _, box in self.items:
            box.setChecked(False)
        self.update_selection()

    def preset(self):
        level = self.level.currentIndex()
        self.hint.setText(
            (
                "Lightweight checks and configuration validation.",
                "Setup and standard project checks. Clear any checks you want to skip.",
                "Include available builds, browser and integration tests. Use disposable services.",
            )[level]
        )
        if self.recovery:
            self.hint.setText("Only outstanding checks and the setup they need can run.")
        for step, box in self.items:
            with QSignalBlocker(box):
                box.setChecked(box.isEnabled() and step.level <= level and not step.custom)
        if not any(box.isChecked() for _, box in self.items) and self.items:
            self.hint.setText(
                "No available checks at this level. Try Full, check the prerequisites below or add a custom command."
            )
        self.update_selection()

    def toggle(self, step, checked):
        for other, box in self.items:
            if checked and other.key in step.needs:
                box.setChecked(True)
            if not checked and step.key in other.needs:
                box.setChecked(False)
        self.update_selection()

    def append_command(self):
        if not self.add.isEnabled():
            return
        step = guided.Check.manual(self.textValue().strip())
        if self.recovery:
            # Only an exact, already-linked installer can be added here. Put
            # it alongside the other restored host installers in saved order.
            step = guided.Check("Restore earlier setup", step.command, setup=True)
            existing = [s for s, _ in self.items]
            order = guided.restore_order([*existing, step], self.pending)
            box = self._row(step, order.index(step))
        else:
            box = self._row(step)
        self.setTextValue("")
        box.setChecked(True)
        self.scroll.ensureWidgetVisible(box)

    def update_selection(self):
        text = self.textValue().strip()
        steps = [step for step, box in self.items if box.isChecked()]
        problem = published.command_problem(self.root, text) if text else ""
        self.clear.setEnabled(bool(steps))
        if len({step.key for step in steps}) != len(steps) or (
            text and any(step.key == text for step in steps)
        ):
            problem = "That command is already selected."
        command = guided.Check.manual(text) if text else None
        allowed = not self.recovery or (
            command is not None
            and command.setup
            and published.command_key(command.key) in self.required_setup
        )
        self.add.setEnabled(self.loaded and allowed and bool(text) and not problem)
        if command:
            steps.append(command)
        if not problem:
            steps = guided.execution_plan(steps)
            if guided.missing_setup(steps, self.pending):
                problem = "Select the original setup first, then add the check you want to retry."
        names = sorted({name for step in steps for name in step.inputs.credentials})
        images = sorted({step.inputs.image for step in steps if step.inputs.image})
        self.prepare_inputs.setVisible(bool(names))
        self.prepare_inputs.setText("Use temporary test credentials")
        self.prepare_inputs.setToolTip(
            "Only for the selected generated checks. Overrides these settings for this run · "
            + ", ".join(names)
        )
        self.postgres.setVisible(bool(images))
        self.postgres.setText("Start disposable PostgreSQL on localhost · Docker, local image only")
        self.postgres.setToolTip(
            "Uses the local Docker socket, a random loopback port and a fresh password. Removes the container and volumes after testing. "
            + ", ".join(images)
        )
        self.selection = tuple(
            replace(
                step,
                prepare=bool(step.inputs.credentials and self.prepare_inputs.isChecked()),
                disposable=bool(step.inputs.image and self.postgres.isChecked()),
            )
            for step in steps
        )
        problem = problem or guided.isolation_problem(self.selection, self.pending)
        if (
            not problem
            and self.recovery
            and guided.matching_steps(self.selection, self.pending) != self.selection
        ):
            problem = "Select the matching check with its setup, or enter its original command and keep the required setup selected."
        missing = guided.environment.missing_settings(self.selection)
        self.preflight.setText(missing)
        self.preflight.setVisible(bool(missing))
        self.preflight.setStyleSheet(f"color: {tc.get('accent_warning')};")
        self.action.setEnabled(bool(steps) and not problem)
        self.action.setText(
            f"Run selected checks ({len(steps)})" if steps else "Run selected checks"
        )
        message = "Review the commands below. Selected checks run in order in one temporary copy."
        if any(s.custom for s in steps):
            message = (
                "Custom commands run as written and may access existing services and containers."
            )
        self.setLabelText(problem or message)

    def preview_retry(self, steps):
        self.setWindowTitle("Retry verification · " + self.sha[:12])
        self.level.hide()
        self.level.setCurrentIndex(guided.Level.FULL)
        self.add.hide()
        self.field.hide()
        self.populate(guided.Plan(("Retry checks",), steps, guided.notes_for(steps)))
        for _, box in self.items:
            if box.isEnabled():
                box.setChecked(True)
        self.hint.setText("Review these checks and their prerequisites. They run in a fresh copy.")
        self.update_selection()

    def revalidate(self):
        self.update_selection()


class VerificationProgress(QDialog):
    def __init__(self, parent, sha, steps, *, retry=None):
        super().__init__(parent)
        self.setWindowTitle("Verifying commit " + sha[:12])
        self.setStyleSheet(
            f"QDialog {{background: {tc.get('bg_base')};}} QLabel {{color: {tc.get('text_primary')};}}"
        )
        self.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        self.stopping = self.done_running = False
        self.steps = steps
        self.sha = sha
        self.cleanup_warning = False
        self.notes = []
        self.results = ["waiting"] * len(steps)
        self.links = guided.setup_links(guided.execution_plan(steps))
        self.unsuccessful = set()
        self.title = _label("Preparing a clean copy…", heading=True)
        self.bar = QProgressBar()
        self.bar.setRange(0, len(steps))
        self.bar.setValue(0)
        scroll, rows = _scroll()
        self.scroll = scroll
        self.status = []
        self.details = []
        self.expand = QCheckBox("Show commands")
        self.expand.setStyleSheet(f"color: {tc.get('text_primary')};")
        self.expand.toggled.connect(self.show_commands)
        for step in steps:
            row = _label("Waiting · " + step.title, heading=True)
            self.status.append(row)
            rows.addWidget(row)
            note = _label()
            note.hide()
            self.notes.append(note)
            rows.addWidget(note)
            command = _label(_display(step))
            command.setStyleSheet(
                f"font-family: monospace; color: {tc.get('text_secondary')}; padding: 0 0 6px 16px;"
            )
            command.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            command.hide()
            self.details.append(command)
            rows.addWidget(command)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        header = QHBoxLayout()
        header.addWidget(self.title, 1)
        header.addWidget(self.expand)
        layout.addLayout(header)
        layout.addWidget(self.bar)
        layout.addWidget(scroll, 1)
        self.message = _label()
        layout.addWidget(self.message)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.button = buttons.button(QDialogButtonBox.StandardButton.Close)
        self.button.setText("Stop after current check")
        self.retry = buttons.addButton(
            "Retry failed checks…", QDialogButtonBox.ButtonRole.ActionRole
        )
        self.retry.hide()
        self.retry.setAutoDefault(False)
        self.on_retry = retry
        self.retry.clicked.connect(self.retry_checks)
        style_actions(buttons, self.retry)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.finished.connect(self.deleteLater)
        self.resize(
            min(640, int(self.screen().availableGeometry().width() * 0.9)),
            min(480, int(self.screen().availableGeometry().height() * 0.85)),
        )

    def show_commands(self, checked):
        for command in self.details:
            command.setVisible(checked)

    def retry_checks(self):
        if self.on_retry and self.done_running and self.retry_plan:
            if self.on_retry(self.retry_plan) is False:
                self.message.setText(
                    "The project or request status changed. Wait for a refresh or reopen verification."
                )
                return
            self.accept()

    def reject(self):
        if self.done_running:
            super().reject()
        else:
            self.stopping = True
            self.button.setDisabled(True)
            self.message.setText("Stopping after the current command and cleanup.")

    def update_step(self, i, status, note):
        step = self.steps[i]
        if status == "skipped" and guided.blocked_by_setup(step, self.links, self.unsuccessful):
            status = "blocked"
            if self.stopping:
                note = "A prerequisite did not pass. Retry this check with its setup."
        if status in ("failed", "incomplete", "blocked"):
            self.unsuccessful.add(step.key)
        if self.results[i] not in ("waiting", "running") and note:
            self.cleanup_warning = True
            note = " ".join(filter(None, (self.notes[i].text(), note)))
        self.results[i] = status
        icon, tone = {
            "passed": ("✓", "accent_success_muted"),
            "failed": ("✕", "accent_error"),
            "blocked": ("!", "accent_warning"),
            "incomplete": ("!", "accent_warning"),
            "skipped": ("–", "text_secondary"),
            "running": ("▶", "text_heading"),
        }.get(status, ("", "text_primary"))
        self.status[i].setStyleSheet(f"color: {tc.get(tone)}; font-weight: 600; padding: 3px 0;")
        self.status[i].setText(f"{icon} {status.capitalize()} · {self.steps[i].title}")
        self.notes[i].setText(note)
        self.notes[i].setVisible(bool(note))
        if status == "running":
            self.title.setText(f"Running check {i + 1} of {len(self.steps)}")
            self.scroll.ensureWidgetVisible(self.status[i])
        self.bar.setValue(sum(result not in ("waiting", "running") for result in self.results))

    def finish_checks(self, detail=""):
        self.done_running = True
        for i, status in enumerate(self.results):
            if status in ("waiting", "running"):
                self.update_step(i, "skipped", "")
        self.button.setEnabled(True)
        self.button.setText("Close")
        self.retry_plan = guided.retry_steps(self.steps, self.results)
        self.retry.setVisible(bool(self.on_retry and self.retry_plan))
        passed = all(status == "passed" for status in self.results) and not (
            detail or self.cleanup_warning
        )
        action = self.cleanup_warning or bool(self.retry_plan)
        heading = (
            "Selected checks passed"
            if passed
            else ("Action required" if action else "Verification incomplete")
        )
        self.setWindowTitle(heading + " · " + self.sha[:12])
        tone = (
            "accent_success"
            if passed
            else ("accent_error" if "failed" in self.results else "accent_warning")
        )
        self.bar.setFormat(
            "Stopped" if self.stopping else f"{len(self.results)} of {len(self.results)} processed"
        )
        self.bar.setStyleSheet(
            f"QProgressBar {{text-align:center; border: 1px solid {tc.get('border_input')}; color: {tc.get('text_heading')};}} QProgressBar::chunk {{background: {tc.get('bg_surface_raised')}; border-bottom: 3px solid {tc.get(tone)};}}"
        )
        self.title.setText(
            heading
            + " · "
            + " · ".join(
                f"{self.results.count(status)} {status}"
                for status in ("passed", "failed", "blocked", "incomplete", "skipped")
                if status in self.results
            )
        )
        self.message.setText(
            detail
            or ("Check the cleanup warning before continuing." if self.cleanup_warning else "")
        )
        self.scroll.verticalScrollBar().setValue(0)
        for i, status in enumerate(self.results):
            if status in {"failed", "blocked", "incomplete"}:
                self.scroll.ensureWidgetVisible(self.status[i])
                break
