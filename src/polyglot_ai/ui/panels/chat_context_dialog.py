"""Manage automatic excerpts for the current project."""

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QAbstractItemView,
)


def edit_rules(parent, files, rules) -> dict[str, str] | None:
    dialog = QDialog(parent)
    dialog.setWindowTitle("Project context")
    dialog.resize(480, 520)
    layout = QVBoxLayout(dialog)
    note = QLabel(
        "Pins get priority within the context budget. Exclusions skip automatic excerpts only. History, explicit mentions and tools are separate. Project safety rules still apply. Choices are saved locally for this project. Choose Auto to remove a rule."
    )
    note.setWordWrap(True)
    layout.addWidget(note)
    query = QLineEdit()
    query.setPlaceholderText("Filter project files")
    layout.addWidget(query)
    listing = QListWidget()
    listing.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
    layout.addWidget(listing)
    pending = rules.copy()
    role = Qt.ItemDataRole.UserRole

    def update(item):
        name = item.data(role)
        item.setText(f"{pending.get(name, 'Auto')}  ·  {name}")

    for name in dict.fromkeys([*rules, *files]):
        item = QListWidgetItem(listing)
        item.setData(role, name)
        update(item)

    def filter_files(text):
        for i in range(listing.count()):
            item = listing.item(i)
            item.setHidden(text.casefold() not in item.data(role).casefold())

    query.textChanged.connect(filter_files)
    actions = QHBoxLayout()
    layout.addLayout(actions)

    def set_mode(mode):
        for item in listing.selectedItems():
            if not item.isHidden():
                name = item.data(role)
                if mode == "Auto":
                    pending.pop(name, None)
                else:
                    pending[name] = mode
                update(item)

    for mode in ["Auto", "Pin", "Exclude"]:
        button = QPushButton(mode)
        button.clicked.connect(lambda _, m=mode: set_mode(m))
        actions.addWidget(button)
    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
    )
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    accepted = dialog.exec()
    dialog.deleteLater()
    return pending if accepted else None
