"""Explicit, per-snippet review before delegating to the panel."""

from difflib import unified_diff
from pathlib import Path

from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
    QMessageBox,
)
from PyQt6.QtCore import Qt

from .chat_markdown import project_path


def handle_snippet(message, action, name, lang, code):
    if action == "Copy":
        QApplication.clipboard().setText(code)
        return
    if action == "Save":
        filename, _ = QFileDialog.getSaveFileName(message, "Save snippet", "snippet.txt")
        if filename:
            try:
                with Path(filename).open("x", encoding="utf-8") as stream:
                    stream.write(code)
            except OSError as exc:
                QMessageBox.warning(message, "Choose a new file", str(exc))
        return

    root = message.markdown.root
    if not root or message.current_root() != root or not message.markdown.actions:
        return
    guard = message.snippet_guard
    if guard and not guard():
        return
    if action == "Run":
        preview = code.strip().removeprefix("$ ")
        title = f"Run in {root}"
    else:
        path = project_path(root, name)
        if not path:
            return
        try:
            if path.exists() and (not path.is_file() or path.stat().st_size > 1_048_576):
                raise ValueError("Review this file in the editor.")
            before = path.read_bytes() if path.exists() else None
            original = before.decode("utf-8") if before is not None else ""
        except (OSError, ValueError) as exc:
            QMessageBox.warning(message, "Cannot preview change", str(exc))
            return
        content = code.removesuffix("\n")
        preview = "\n".join(
            unified_diff(
                original.splitlines(),
                (content + "\n").splitlines(),
                fromfile=name,
                tofile=name,
                lineterm="",
            )
        )
        title = f"Replace {path}" if path.exists() else f"Create {path}"
    dialog = QDialog(message)
    dialog.setWindowTitle("Review snippet")
    layout = QVBoxLayout(dialog)
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(title)
    label.setWordWrap(True)
    layout.addWidget(label)
    view = QPlainTextEdit()
    view.setPlainText(preview or "No line changes")
    view.setReadOnly(True)
    layout.addWidget(view)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
    buttons.rejected.connect(dialog.reject)
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
    if action != "Diff":
        buttons.addButton(action, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(dialog.accept)
    layout.addWidget(buttons)
    dialog.resize(640, 420)
    accepted = dialog.exec()
    dialog.deleteLater()
    if accepted and message.current_root() == root and (not guard or guard()):
        if action == "Run" and message.on_run_command:
            message.on_run_command(preview)
        elif action == "Apply" and message.on_apply_code and project_path(root, name) == path:
            try:
                current = (
                    path.read_bytes()
                    if path.is_file() and path.stat().st_size <= 1_048_576
                    else None
                )
                if current != before or (current is None and path.exists()):
                    raise ValueError("The file changed during review. Please review the new diff.")
            except (ValueError, OSError) as exc:
                QMessageBox.warning(message, "Cannot apply", str(exc))
                return
            message.on_apply_code([dict(path=name, language=lang, content=content)])
