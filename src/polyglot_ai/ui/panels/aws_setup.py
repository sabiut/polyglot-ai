"""Choose a local AWS profile and an explicit CLI operation. No credential fields."""

from __future__ import annotations

import re
from dataclasses import dataclass

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.core import aws_cli
from polyglot_ai.ui import theme_colors as tc
from polyglot_ai.ui.thread_bridge import run_in_thread


@dataclass(frozen=True)
class SetupMethod:
    provider: str
    label: str
    command: tuple[str, ...]
    hint: str
    minimum: tuple[int, int, int] | None = None


CONSOLE = SetupMethod(
    "AWS Console",
    "Sign in with AWS Console",
    ("login",),
    "Continue in your browser with an AWS Console account. The AWS CLI manages temporary credentials.",
    (2, 32, 0),
)
SSO = SetupMethod(
    "AWS SSO",
    "Set up AWS SSO",
    ("configure", "sso"),
    "Use your organisation’s IAM Identity Center start URL and SSO region. Choose your account and role in the terminal.",
    (2, 0, 0),
)
KEYS = SetupMethod(
    "access keys",
    "Configure access keys",
    ("configure",),
    "Enter keys only in the dedicated terminal. The AWS CLI saves them locally. Keep your screen private while typing.",
)
METHODS = (CONSOLE, SSO, KEYS)


def setup_arguments(method: SetupMethod, profile: str) -> list[str]:
    """Never invoke a shell or let profile text become an option or INI section."""
    if method not in METHODS or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@+ -]*", profile):
        raise ValueError("Invalid AWS profile or setup method")
    return [*method.command, "--profile", profile]


class ProfileDialog(QDialog):
    """Review the destination and command before opening a dedicated CLI window."""

    def __init__(
        self,
        parent: QWidget,
        runtime: aws_cli.CliRuntime,
        profiles: dict[str, aws_cli.Profile],
        selected: str,
        method: SetupMethod | None = None,
        *,
        manage: bool = False,
        renew: bool = False,
    ):
        super().__init__(parent)
        self.setProperty("excludeFromPanelRead", True)
        self.setWindowTitle(
            "Sign in again" if renew else "Manage AWS profiles" if manage else "Add AWS account"
        )
        self.setMinimumWidth(340)
        self.resize(440, 390)
        self.runtime = runtime
        self.manage = manage
        self.profiles = profiles
        self.renew = renew
        self.checked = False
        self.version = None
        self.approved_existing: aws_cli.Profile | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)

        def label(text="", color="text_primary"):
            item = QLabel(text)
            item.setTextFormat(Qt.TextFormat.PlainText)
            item.setWordWrap(True)
            item.setStyleSheet(f"color: {tc.get(color)};")
            layout.addWidget(item)
            return item

        heading = label("Local profile" if manage else "Profile name")
        self.profile = QComboBox()
        self.profile.setEditable(not manage)
        self.profile.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.profile.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.profile.setAccessibleName(heading.text())
        self.profile.addItems(sorted(profiles, key=lambda name: name != "default"))
        if manage:
            self.profile.setCurrentIndex(self.profile.findText(selected))
            self.profile.setEnabled(not renew)
        else:
            self.profile.setCurrentIndex(-1)
            self.profile.lineEdit().setPlaceholderText("For example, team-dev")
            if not profiles:
                self.profile.setEditText("default")
        layout.addWidget(self.profile)
        self.metadata = label(color="text_secondary")
        label("Action" if manage else "Sign-in method")
        self.method = QComboBox()
        self.method.setAccessibleName("Profile action")
        if manage:
            self.method.addItem("Use this profile", None)
        for option in METHODS:
            self.method.addItem(option.label, option)
        if method:
            self.method.setCurrentText(method.label)
        self.method.setEnabled(not renew)
        layout.addWidget(self.method)
        self.description = label()
        self.preview = label(color="text_secondary")
        self.preview.setStyleSheet(
            f"font-family: monospace; color: {tc.get('text_primary')}; "
            f"background: {tc.get('bg_surface')}; padding: 8px; border-radius: 4px;"
        )
        self.warning = label(color="accent_warning")
        layout.addStretch()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setStyleSheet(
            f"QPushButton {{ background: transparent; color: {tc.get('text_primary')}; "
            f"border: 1px solid {tc.get('border_card')}; padding: 6px 14px; }}"
            f"QPushButton:hover, QPushButton:focus {{ background: {tc.get('bg_active')}; }}"
        )
        self.submit = buttons.addButton("Open terminal", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(self._submit)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.profile.currentTextChanged.connect(self._update)
        self.method.currentIndexChanged.connect(self._update)
        self._update()
        run_in_thread(
            runtime.version,
            self._version_ready,
            lambda exc: self._version_ready(None),
            name="aws-version",
            owner=self,
        )

    @property
    def name(self) -> str:
        return self.profile.currentText() if self.manage else self.profile.currentText().strip()

    def _version_ready(self, version):
        self.checked, self.version = True, version
        self._update()

    def _update(self):
        name = self.name
        existing = self.profiles.get(name)
        region = existing.region if existing else ""
        self.metadata.setText(
            f"Existing profile · {region or 'region not set'}"
            if existing
            else "Choose a new name to keep your other profiles unchanged."
        )
        method = self.method.currentData()
        self.submit.setText("Use profile" if method is None else "Open terminal")
        self.description.setText(
            method.hint
            if method
            else "Verify this profile with AWS STS, then load its resources. Switching closes the current AWS sessions."
        )
        error = ""
        preview = ""
        if method and name:
            try:
                args = setup_arguments(method, name)
                preview = "aws " + " ".join(args[:-1]) + f' "{name}"'
            except ValueError:
                error = "Start with a letter, number or underscore. Use letters, numbers, spaces or _ . @ + -"
            if not error and existing:
                error = existing.conflict(method.provider)
            if not error and method.minimum:
                if not self.checked:
                    error = "Checking the AWS CLI version…"
                elif not self.version or self.version < method.minimum:
                    minimum = ".".join(map(str, method.minimum))
                    error = f"This option requires AWS CLI {minimum} or newer. Update the CLI or choose another method."
        self.preview.setText(preview)
        self.preview.setVisible(bool(preview))
        self.warning.setText(error)
        self.warning.setVisible(bool(error))
        self.submit.setEnabled(bool(name) and not error)

    def _submit(self):
        if not self.submit.isEnabled():
            return
        name, method = self.name, self.method.currentData()
        if method is not None:
            try:
                existing = aws_cli.profiles(strict=True, runtime=self.runtime).get(name)
            except ValueError:
                self.warning.setText(
                    "Unable to check existing profiles. Check the AWS files and try again."
                )
                self.warning.show()
                return
            if existing != self.profiles.get(name) or (self.renew and not existing):
                self.warning.setText("The sign-in profile changed. Reload profiles and try again.")
                self.warning.show()
                return
            if existing:
                conflict = existing.conflict(method.provider)
                if conflict:
                    self.warning.setText(conflict)
                    self.warning.show()
                    return
                answer = QMessageBox.question(
                    self,
                    "Update existing AWS profile?",
                    f"Profile “{self.name}” already exists. This command may replace its sign-in settings or credentials. "
                    "Other tools using this profile may connect to a different account. Continue?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if (
                    answer != QMessageBox.StandardButton.Yes
                    or self.name != name
                    or self.method.currentData() != method
                    or not self.isVisible()
                ):
                    return
                self.approved_existing = existing
        self.accept()
