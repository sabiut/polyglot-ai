"""About dialog."""

from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QDialog, QLabel, QPushButton, QVBoxLayout, QWidget

from polyglot_ai.constants import APP_NAME, APP_VERSION
from polyglot_ai.ui import theme_colors as tc


class AboutDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"About {APP_NAME}")
        self.setMinimumSize(400, 300)
        self.resize(400, 300)

        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        title = QLabel(APP_NAME)
        title.setStyleSheet(
            f"font-size: {tc.FONT_3XL}px; font-weight: bold; color: {tc.get('text_heading')};"
        )
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)

        version = QLabel(f"Version {APP_VERSION}")
        version.setStyleSheet(f"font-size: {tc.FONT_LG}px; color: {tc.get('text_secondary')};")
        version.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(version)

        desc = QLabel(
            "Linux desktop AI coding app where one model\n"
            "builds and another reviews.\n\n"
            "Supports OpenAI, Anthropic, Google, and DeepSeek.\n"
            "Built with PyQt6 and QScintilla."
        )
        desc.setStyleSheet(f"font-size: {tc.FONT_BASE}px;")
        desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        desc.setWordWrap(True)
        layout.addWidget(desc)

        license_label = QLabel("License: LGPL-3.0-or-later")
        license_label.setStyleSheet(f"font-size: {tc.FONT_SM}px; color: {tc.get('text_disabled')};")
        license_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(license_label)

        ok_btn = QPushButton("OK")
        ok_btn.setFixedWidth(80)
        ok_btn.clicked.connect(self.accept)
        layout.addWidget(ok_btn, alignment=Qt.AlignmentFlag.AlignCenter)
