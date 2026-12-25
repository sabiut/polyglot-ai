"""Consistent dialog actions without changing keyboard confirmation defaults."""

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QDialogButtonBox, QInputDialog, QLabel, QLineEdit

from polyglot_ai.ui import theme_colors as tc


def style_actions(box, primary):
    """The emphasized action and the safe Enter key default can be different."""
    for button in box.buttons():
        active = button is primary
        button.setIcon(QIcon())
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setStyleSheet(f"""
            QPushButton {{
                background: {tc.get("accent_primary" if active else "bg_surface_raised")};
                color: {tc.get("text_on_accent" if active else "text_primary")};
                border: 1px solid {tc.get("accent_primary" if active else "border_input")};
                border-radius: {tc.RADIUS_MD}px;
                padding: 7px 15px;
                font-weight: {600 if active else 500};
            }}
            QPushButton:hover {{
                background: {tc.get("accent_primary_hover" if active else "bg_hover")};
                border-color: {tc.get("accent_primary")};
            }}
            QPushButton:pressed {{
                background: {tc.get("accent_primary_pressed" if active else "bg_surface")};
            }}
            QPushButton:focus {{
                border-color: {tc.get("text_on_accent" if active else "border_focus")};
            }}
            QPushButton:disabled {{
                background: {tc.get("bg_hover")};
                color: {tc.get("text_disabled")};
                border-color: {tc.get("border_input")};
            }}
        """)


class ReviewInput(QInputDialog):
    def __init__(self, parent, title, label, action, placeholder, *, validate=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
            | Qt.WindowType.CustomizeWindowHint
        )
        self.setWindowTitle(title)
        self.setLabelText(label)
        self.setOkButtonText(action)
        self.setCancelButtonText("Cancel")
        self.setTextValue("")
        width = min(480, int(self.screen().availableGeometry().width() * 0.9))
        self.setStyleSheet(f"""
            QInputDialog {{ background: {tc.get("bg_base")}; }}
            QLabel {{ color: {tc.get("text_primary")}; background: transparent; }}
            QLineEdit {{
                padding: 8px; background: {tc.get("bg_input")}; color: {tc.get("text_heading")};
                border: 1px solid {tc.get("border_input")}; border-radius: {tc.RADIUS_SM}px;
            }}
            QLineEdit:focus {{ border-color: {tc.get("border_focus")}; }}
        """)
        self.layout().setContentsMargins(20, 16, 20, 16)
        self.layout().setSpacing(12)
        self.findChild(QLabel).setWordWrap(True)
        field = self.findChild(QLineEdit)
        field.setMinimumWidth(max(120, width - 40))
        field.setPlaceholderText(placeholder)
        field.setAccessibleName(title)
        box = self.findChild(QDialogButtonBox)
        self.action = box.button(QDialogButtonBox.StandardButton.Ok)
        style_actions(box, self.action)

        def update(text):
            error = validate(text) if validate and text.strip() else ""
            self.action.setEnabled(bool(text.strip()) and not error)
            self.setLabelText(error or label)
            field.setAccessibleDescription(error or label)

        self._update = update
        self.textValueChanged.connect(update)
        update("")

    def revalidate(self):
        self._update(self.textValue())

    def accept(self):
        self.revalidate()
        if self.action.isEnabled():
            super().accept()
