"""Narrow, scrollable recovery view for the AWS resource browser."""

from PyQt6.QtCore import QElapsedTimer, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.core.aws_connection import IdentityAttempt, Issue
from polyglot_ai.ui import theme_colors as tc
from polyglot_ai.ui.panels.aws_setup import METHODS


class IdentityWait(QWidget):
    """Show the current STS attempt and keep cancellation available throughout."""

    interrupted = pyqtSignal(bool)
    LIMIT_MS = 15_000

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 4)
        row = QHBoxLayout()
        self.label = QLabel()
        self.label.setWordWrap(True)
        row.addWidget(self.label, 1)
        self.cancel = QPushButton("Cancel")
        self.cancel.setAccessibleName("Cancel AWS identity check")
        self.cancel.clicked.connect(lambda: self.interrupted.emit(False))
        row.addWidget(self.cancel)
        layout.addLayout(row)
        self.bar = QProgressBar()
        self.bar.setAccessibleName("Time remaining for AWS identity check")
        self.bar.setFixedHeight(4)
        self.bar.setTextVisible(False)
        layout.addWidget(self.bar)
        self.slow = QLabel()
        self.slow.setWordWrap(True)
        layout.addWidget(self.slow)
        self.clock = QElapsedTimer()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.hide()

    def apply_theme(self):
        self.label.setStyleSheet(f"font-size: {tc.FONT_SM}px; color: {tc.get('text_primary')};")
        self.slow.setStyleSheet(f"font-size: {tc.FONT_SM}px; color: {tc.get('text_secondary')};")
        self.bar.setStyleSheet(
            f"QProgressBar {{ border: none; background: {tc.get('border_card')}; }}"
            f"QProgressBar::chunk {{ background: {tc.get('accent_primary')}; }}"
        )
        self.cancel.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {tc.get('text_primary')}; "
            f"border: 1px solid {tc.get('border_card')}; border-radius: 4px; padding: 4px 8px; }}"
            f"QPushButton:hover, QPushButton:focus {{ background: {tc.get('bg_active')}; }}"
        )

    def start(self, attempt: IdentityAttempt):
        self.attempt = attempt
        self.clock.start()
        self.bar.setRange(0, self.LIMIT_MS)
        self.timer.start(100)
        self.show()
        self._tick()

    def stop(self):
        self.timer.stop()
        self.hide()

    def _tick(self):
        if not self.timer.isActive():
            return
        elapsed = self.clock.elapsed()
        remaining = self.LIMIT_MS - elapsed
        if remaining <= 0:
            self.interrupted.emit(True)
            return
        self.bar.setValue(remaining)
        prefix = "Automatic retry" if self.attempt.retrying else "Checking identity"
        self.label.setText(f"{prefix} · {(remaining + 999) // 1000}s left")
        if elapsed >= 5000:
            if self.attempt.stage == "queued":
                self.slow.setText("Waiting for Polyglot to start the AWS CLI check.")
            elif self.attempt.stage == "returned":
                self.slow.setText("AWS CLI finished. Waiting for Polyglot to display the result.")
            elif self.attempt.retrying:
                self.slow.setText("Waiting for the AWS CLI. This is the final attempt.")
            else:
                self.slow.setText(
                    "Waiting for the AWS CLI. Polyglot will retry once if this times out."
                )
        self.slow.setVisible(elapsed >= 5000)


class AwsRecovery(QScrollArea):
    def __init__(self):
        super().__init__()
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 16, 14, 12)
        layout.setSpacing(8)

        def label():
            widget = QLabel()
            widget.setTextFormat(Qt.TextFormat.PlainText)
            widget.setWordWrap(True)
            layout.addWidget(widget)
            return widget

        def button(text):
            widget = QPushButton(text)
            layout.addWidget(widget)
            return widget

        self.title = label()
        self.hint = label()
        self.wait_slot = QVBoxLayout()
        layout.addLayout(self.wait_slot)
        self.setup = {method: button(method.label) for method in METHODS}
        self.already_configured = label()
        self.already_configured.setText("Already configured?")
        self.add_account = button("Add AWS account…")
        self.cancel_setup = button("Cancel setup")
        self.login = button("Sign in with AWS SSO")
        self.renew = button("Sign in again")
        self.check = button("Test connection")
        self.refresh = button("Load resources")
        self.switch = button("Switch profile")
        self.reload = button("Reload profiles")
        self.help = button("AWS setup guide ↗")
        self.help.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(self.url)))
        self.details = button("Technical details")
        self.details.setCheckable(True)
        self.diagnostic = label()
        self.diagnostic.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.copy = button("Copy diagnostics")
        self.ai = button("Ask AI to diagnose…")
        for widget in (self.diagnostic, self.copy, self.ai):
            self.details.toggled.connect(widget.setVisible)
        self.details.toggled.connect(
            lambda checked: self.details.setText(
                "▾ Technical details" if checked else "▸ Technical details"
            )
        )
        self.details.setText("▸ Technical details")
        self.primary = None
        self._waiting_session = ""
        layout.addStretch()
        self.setWidget(content)
        self.hide()

    def apply_theme(self):
        self.title.setStyleSheet(
            f"font-size: {tc.FONT_MD}px; font-weight: 600; color: {tc.get('text_heading')};"
        )
        for button in self.widget().findChildren(
            QPushButton, options=Qt.FindChildOption.FindDirectChildrenOnly
        ):
            if button is self.primary:
                button.setStyleSheet("")
                continue
            link = button in (self.help, self.details, self.ai)
            button.setStyleSheet(
                f"QPushButton {{background: transparent; font-weight: 500; padding: 6px; "
                f"color: {tc.get('text_link' if link else 'text_primary')}; "
                f"border: 1px solid {'transparent' if link else tc.get('border_card')}; "
                f"border-radius: 4px;}}"
                f"QPushButton:hover, QPushButton:focus {{ background: {tc.get('bg_active')}; }}"
            )
        self.hint.setStyleSheet(f"color: {tc.get('text_secondary')};")
        self.diagnostic.setStyleSheet(
            f"color: {tc.get('text_secondary')}; background: {tc.get('bg_surface')}; "
            f"padding: 8px; font-size: {tc.FONT_XS}px;"
        )

    def display(
        self,
        title: str,
        hint: str,
        *,
        issue: Issue | None = None,
        sso: str = "",
        console: str = "",
        connected: bool = False,
        waiting_session: str = "",
        retry_test: bool = False,
        onboarding: bool = False,
        setting_up: bool = False,
    ):
        self._waiting_session = waiting_session
        if waiting_session:
            hint = "Sign-in already in progress for this SSO session. Finish in the browser, then retry the connection here."
        self.login.setEnabled(not waiting_session)
        self.title.setText(title)
        self.hint.setText(hint)
        self.details.setChecked(False)
        for widget in (self.diagnostic, self.copy, self.ai):
            widget.hide()
        self.diagnostic.setText(issue.diagnostic(sso=bool(sso)) if issue else "")
        cancelled = bool(issue and issue.kind == "cancelled")
        self.details.setVisible(bool(issue) and not cancelled)
        missing = bool(issue and issue.kind == "cli")
        for option in self.setup.values():
            option.setVisible(onboarding)
        self.already_configured.setVisible(onboarding)
        self.cancel_setup.setVisible(setting_up)
        self.add_account.setVisible(
            bool(
                issue
                and issue.kind
                in {
                    "credentials",
                    "invalid",
                    "expired",
                    "profile",
                    "InvalidClientTokenId",
                    "setup",
                    "login",
                    "unknown",
                }
            )
            and not onboarding
            and not sso
            and not console
        )
        self.url = (
            "https://aws.amazon.com/cli/"
            if missing
            else "https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-files.html"
        )
        self.help.setText("Install AWS CLI ↗" if missing else "AWS setup guide ↗")
        self.help.setVisible(onboarding or (bool(issue) and not cancelled))
        self.login.setVisible(bool(sso and issue and issue.offers_login))
        self.renew.setVisible(bool(console))
        self.check.setVisible(onboarding or (bool(issue) and not missing))
        self.check.setText("Retry connection test" if retry_test else "Test connection")
        self.refresh.setVisible(connected or (bool(issue) and not missing and not onboarding))
        self.refresh.setText("Load resources" if connected else "Retry and load resources")
        self.switch.setVisible(bool(issue) and not missing)
        self.reload.setVisible(onboarding or bool(issue))
        self.primary = (
            self.check
            if retry_test
            else next(
                (
                    w
                    for w in (
                        self.login,
                        self.renew,
                        *self.setup.values(),
                        self.add_account,
                        self.refresh,
                        self.help,
                    )
                    if not w.isHidden() and w.isEnabled()
                ),
                None,
            )
        )
        self.apply_theme()
        self.verticalScrollBar().setValue(0)

    def shared_login_finished(self, session: str, success: bool) -> None:
        """An earlier profile finished signing in. Leave reconnection to the user."""
        if self._waiting_session != session:
            return
        self._waiting_session = ""
        self.login.setEnabled(True)
        if success:
            self.hint.setText(
                "Shared sign-in finished. Choose Retry connection to verify this profile and load its resources."
            )
            self.refresh.setText("Retry connection")
            self.primary = self.refresh
        else:
            self.hint.setText(
                "Shared sign-in did not finish. Sign in with AWS SSO to try again for this profile."
            )
            self.primary = self.login
        self.apply_theme()
