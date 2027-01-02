"""Private, on-demand reporting for the verified AWS account."""

from datetime import timedelta

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.core.aws_advisor import METRIC_LIMIT
from polyglot_ai.ui import theme_colors as tc

_SECTIONS = {
    "costs": ("Service costs", ["AWS service", "Unblended cost", "Currency"]),
    "idle": (
        "Idle resources",
        ["Resource", "Type", "Finding", "Est. savings / mo", "Lookback", "Updated"],
    ),
    "activity": ("Recent activity", ["Resource", "Service", "Activity", "Metric", "Value"]),
}


def _label(text):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


class LocalFilter(QLineEdit):
    """Filter as you type without forwarding Return to a dialog's default action."""

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()
            return
        super().keyPressEvent(event)


class AdvisorDialog(QDialog):
    requested = pyqtSignal()

    def __init__(self, parent, context):
        super().__init__(parent)
        self.setWindowTitle("AWS costs and usage")
        self.setProperty("excludeFromPanelRead", True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint)
        self.resize(980, 600)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        title = _label("Costs and usage")
        title.setStyleSheet("font-size: 20px; font-weight: 600;")
        layout.addWidget(title)
        self._destination = f"{context.account} · {context.profile} · {context.region}"
        self.identity = _label("")
        self.set_production(context.production)
        layout.addWidget(self.identity)
        layout.addWidget(
            _label(
                "Read-only report. AWS may charge for Cost Explorer and CloudWatch API requests. Choose what to load."
            )
        )
        choices = QHBoxLayout()
        self.options = {}
        for key, (name, _) in _SECTIONS.items():
            option = QCheckBox(name)
            option.setChecked(True)
            option.toggled.connect(self._enable)
            choices.addWidget(option)
            self.options[key] = option
        choices.addStretch()
        self.run = QPushButton("Run report")
        self.run.setAutoDefault(False)
        self.run.clicked.connect(self.requested)
        choices.addWidget(self.run)
        layout.addLayout(choices)
        self.status = _label(
            "Costs cover all regions for this account. Idle recommendations and activity cover the selected region."
        )
        layout.addWidget(self.status)
        self.search = LocalFilter()
        self.search.setPlaceholderText("Filter results by service, resource or finding…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        self.search.hide()
        layout.addWidget(self.search)
        self.tabs = QTabWidget()
        self.tables = {}
        self.notes = {}
        for key, (name, headers) in _SECTIONS.items():
            page = QWidget()
            pane = QVBoxLayout(page)
            note = _label("")
            pane.addWidget(note)
            table = QTreeWidget()
            table.setRootIsDecorated(False)
            table.setHeaderLabels(headers)
            table.setAlternatingRowColors(True)
            table.setAccessibleName(name)
            table.header().setStretchLastSection(False)
            table.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
            table.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            table.header().setMinimumSectionSize(105)
            pane.addWidget(table)
            self.tables[key] = table
            self.notes[key] = note
            self.tabs.addTab(page, name)
        layout.addWidget(self.tabs, 1)
        self.busy = False
        self.periods = {
            "costs": "Cost Explorer · Last 30 complete UTC days · Costs by service across all regions",
            "idle": "Compute Optimizer · Idle, unused and unattached resources · Up to 100 recommendations",
            "activity": f"CloudWatch · Last 14 complete UTC days · Up to {METRIC_LIMIT} loaded EC2, Lambda, RDS, SQS, SNS and application load balancer resources",
        }
        for key, text in self.periods.items():
            self.notes[key].setText(text)
        bottom = QHBoxLayout()
        bottom.addWidget(_label("Review dependencies before stopping or deleting any resource."), 1)
        self.close_button = QPushButton("Close")
        self.close_button.setAutoDefault(False)
        self.close_button.clicked.connect(self.reject)
        bottom.addWidget(self.close_button)
        layout.addLayout(bottom)

    def set_production(self, marked: bool):
        """Update the warning without changing the account or requesting data."""
        self.identity.setText(("PRODUCTION · " if marked else "") + self._destination)
        self.identity.setStyleSheet(
            f"color: {tc.get('accent_warning' if marked else 'text_link')};"
        )

    def _enable(self):
        self.run.setEnabled(not self.busy and any(c.isChecked() for c in self.options.values()))

    def _filter(self, text):
        for table in self.tables.values():
            for i in range(table.topLevelItemCount()):
                item = table.topLevelItem(i)
                item.setHidden(
                    not any(
                        text.casefold() in item.text(c).casefold()
                        for c in range(table.columnCount())
                    )
                )

    def begin(self):
        self.busy = True
        self._enable()
        self.close_button.setText("Cancel")
        self.status.setText("Verifying the account and fetching the selected reports…")
        self.search.clear()
        self.search.hide()
        for i, (key, option) in enumerate(self.options.items()):
            option.setEnabled(False)
            self.tables[key].clear()
            self.notes[key].setText(self.periods[key])
            self.tabs.setTabVisible(i, option.isChecked())
        return {key for key, c in self.options.items() if c.isChecked()}

    def finish(self, sections, end):
        self.busy = False
        for option in self.options.values():
            option.setEnabled(True)
        self._enable()
        self.close_button.setText("Close")
        self.status.setText(
            f"Report through {end - timedelta(days=1)} UTC · Billing and activity data can be delayed."
            if sections
            else "Could not verify this report. Refresh the AWS panel and retry."
        )
        self.search.setVisible(any(s.rows for s in sections.values()))
        for key, section in sections.items():
            self.notes[key].setText(self.periods[key] + "\n" + section.summary)
            for row in section.rows:
                item = QTreeWidgetItem([str(value) for value in row])
                for i, value in enumerate(row):
                    item.setToolTip(i, str(value))
                self.tables[key].addTopLevelItem(item)
