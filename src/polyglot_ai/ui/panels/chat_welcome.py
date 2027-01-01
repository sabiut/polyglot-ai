"""Project-aware starting points for an empty chat."""

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QSizePolicy

from polyglot_ai.ui import theme_colors as tc
from . import chat_icons
from .database_widgets import ElidedLabel


class ChatWelcome(QFrame):
    """Only draft commands. Sending and execution stay in the usual chat flow."""

    draft = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.setObjectName("chatWelcome")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(6)
        heading = QHBoxLayout()
        heading.addWidget(QLabel("Polyglot AI", objectName="brand"))
        self.project = ElidedLabel()
        self.project.setTextFormat(Qt.TextFormat.PlainText)
        self.project.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        heading.addWidget(self.project, 1)
        layout.addLayout(heading)
        self.intro = QLabel()
        self.intro.setWordWrap(True)
        layout.addWidget(self.intro)
        layout.addSpacing(4)
        self.open_project = QPushButton(" Open a project")
        layout.addWidget(self.open_project)
        self.commands = {}
        for name, caption in (
            ("explain", "Explore the project"),
            ("test", "Run project tests"),
            ("review", "Review my changes"),
            ("audit", "Audit existing code"),
            ("loop", "Build with a reviewer"),
            ("pr", "Review a pull request"),
            ("help", "Browse chat commands"),
            ("status", "Check session details"),
        ):
            button = QPushButton()
            button.setAccessibleName(f"{caption} /{name}")
            if name == "review":
                button.setToolTip(
                    "Draft /review for unstaged edits. For staged files, select Staged Changes in the Review tab."
                )
            else:
                button.setToolTip(f"Draft /{name} in the message box")
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            row = QHBoxLayout(button)
            row.setContentsMargins(12, 0, 12, 0)
            title = ElidedLabel(caption)
            title.setToolTip("")
            row.addWidget(title, 1)
            row.addWidget(QLabel("/" + name, objectName="command"))
            for label in button.findChildren(QLabel):
                label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            button.clicked.connect(lambda checked=False, key=name: self.draft.emit(key))
            layout.addWidget(button)
            self.commands[name] = button
        self.tip = QLabel()
        self.tip.setWordWrap(True)
        layout.addSpacing(4)
        layout.addWidget(self.tip)
        self.settings = QPushButton(" Connect an AI provider")
        layout.addWidget(self.settings)
        for button in self.findChildren(QPushButton):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setAutoDefault(False)

    def refresh(self, project, configured, has_draft):
        self.project.set_full_text(project)
        self.open_project.setVisible(not project)
        self.settings.setVisible(not configured)
        self.intro.setText(
            "Choose a command to draft it, or type your own question."
            if project
            else "Ask a question here, or open a project to work on code."
        )
        for name, button in self.commands.items():
            button.setVisible(bool(project) == (name not in {"status", "help"}))
            button.setEnabled(not has_draft)
        if has_draft:
            self.intro.setText("Send or clear your draft to choose another command.")
        if not configured:
            tip = "Sign in with ChatGPT, Claude or Gemini, or add an API key in Settings."
        elif project:
            tip = "Agent can edit files and run commands. Loop adds an independent review."
        else:
            tip = "Use / to browse commands. Send a message when you’re ready."
        self.tip.setText(tip)

    def apply_theme(self):
        self.open_project.setIcon(chat_icons.make_menu_icon("folder"))
        self.settings.setIcon(chat_icons.make_menu_icon("gear"))
        self.setStyleSheet(f"""
            QFrame#chatWelcome {{
                background: {tc.get("bg_surface_raised")};
                border-radius: {tc.RADIUS_MD}px;
            }}
            QLabel {{ background: transparent; border: none; padding: 0;
                font-size: {tc.FONT_MD}px; color: {tc.get("text_secondary")}; }}
            QLabel#brand {{ font-size: 18px; font-weight: bold; color: {tc.get("text_heading")}; }}
            QPushButton {{ background: {tc.get("bg_surface")}; min-height: 34px;
                border: 1px solid {tc.get("border_secondary")}; border-radius: {tc.RADIUS_SM}px;
                color: {tc.get("text_primary")}; font-size: {tc.FONT_BASE}px; padding: 0; }}
            QPushButton QLabel {{ font-size: {tc.FONT_BASE}px; color: {tc.get("text_primary")}; }}
            QPushButton QLabel#command {{ color: {tc.get("accent_info")}; font-weight: bold; }}
            QPushButton:hover, QPushButton:focus {{ background: {tc.get("bg_hover_subtle")};
                border-color: {tc.get("accent_primary")}; }}
            QPushButton QLabel:disabled {{ color: {tc.get("text_secondary")}; }}
        """)
