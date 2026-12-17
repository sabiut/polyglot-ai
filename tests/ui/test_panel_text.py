"""What a panel shows, written down as text for the AI to read."""

from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QLabel,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.ui import panel_text
from polyglot_ai.ui.panel_text import describe


def _panel(qtbot, *widgets) -> QWidget:
    panel = QWidget()
    layout = QVBoxLayout(panel)
    for widget in widgets:
        layout.addWidget(widget)
    qtbot.addWidget(panel)
    return panel


def test_labels_are_read_top_to_bottom_without_their_markup(qtbot):
    panel = _panel(qtbot, QLabel("DOCKER"), QLabel("<b>3</b> containers <i>running</i>"))

    assert describe(panel) == "DOCKER\n3 containers running"


def test_a_table_is_read_with_its_headings_and_the_selected_row_marked(qtbot):
    table = QTableWidget(2, 2)
    table.setHorizontalHeaderLabels(["Name", "Status"])
    for row, (name, status) in enumerate([("web-1", "Up 2 hours"), ("db-1", "Exited (1)")]):
        table.setItem(row, 0, QTableWidgetItem(name))
        table.setItem(row, 1, QTableWidgetItem(status))
    table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    table.selectRow(1)

    assert describe(_panel(qtbot, table)).splitlines() == [
        "Name | Status",
        "web-1 | Up 2 hours",
        "db-1 | Exited (1)  ← selected",
    ]


def test_a_tree_shows_open_branches_and_only_names_closed_ones(qtbot):
    tree = QTreeWidget()
    tree.setHeaderHidden(True)
    src = QTreeWidgetItem(tree, ["src"])
    QTreeWidgetItem(src, ["app.py"])
    tests = QTreeWidgetItem(tree, ["tests"])
    QTreeWidgetItem(tests, ["test_app.py"])
    src.setExpanded(True)

    assert describe(_panel(qtbot, tree)).splitlines() == [
        "src",
        "  app.py",
        "tests  (collapsed)",
    ]


def test_an_empty_list_says_so(qtbot):
    assert describe(_panel(qtbot, QLabel("STAGED CHANGES"), QListWidget())).splitlines() == [
        "STAGED CHANGES",
        "(empty list)",
    ]


def test_a_long_list_is_cut_and_says_it_was(qtbot, monkeypatch):
    monkeypatch.setattr(panel_text, "_MAX_ROWS", 3)
    rows = QListWidget()
    rows.addItems([f"pod-{n}" for n in range(10)])

    assert describe(_panel(qtbot, rows)).splitlines() == [
        "pod-0",
        "pod-1",
        "pod-2",
        "… (more rows than are listed here)",
    ]


def test_ticked_rows_and_options_show_their_state(qtbot):
    rows = QListWidget()
    rows.addItem("README.md")
    rows.item(0).setFlags(rows.item(0).flags() | Qt.ItemFlag.ItemIsUserCheckable)
    rows.item(0).setCheckState(Qt.CheckState.Checked)
    on, off = QCheckBox("Show stopped"), QCheckBox("Follow logs")
    on.setChecked(True)

    assert describe(_panel(qtbot, rows, on, off)).splitlines() == [
        "[x] README.md",
        "[x] Show stopped",
        "[ ] Follow logs",
    ]


def test_filters_and_fields_show_what_is_chosen_and_typed(qtbot):
    region = QComboBox()
    region.addItems(["us-east-1", "ap-southeast-2"])
    region.setCurrentIndex(1)
    search = QLineEdit("keycloak")
    search.setPlaceholderText("Filter containers")

    assert describe(_panel(qtbot, region, search)).splitlines() == [
        "Selected: ap-southeast-2",
        "Filter containers: keycloak",
    ]


def test_a_password_box_is_never_read(qtbot):
    secret = QLineEdit("hunter2")
    secret.setEchoMode(QLineEdit.EchoMode.Password)
    hidden_as_typed = QLineEdit("hunter3")
    hidden_as_typed.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)

    text = describe(_panel(qtbot, QLabel("Connection"), secret, hidden_as_typed))

    assert text == "Connection"


def test_what_the_panel_has_hidden_is_left_out(qtbot):
    details = QLabel("Advanced: token abc")
    panel = _panel(qtbot, QLabel("Summary"), details)
    details.hide()

    assert describe(panel) == "Summary"


def test_it_reads_the_same_whether_or_not_the_panel_is_in_front(qtbot):
    """A side panel that is not the current one is still readable."""
    stack = QStackedWidget()
    docker = _panel(qtbot, QLabel("DOCKER"), QLabel("37 containers"))
    stack.addWidget(_panel(qtbot, QLabel("FILES")))
    stack.addWidget(docker)
    qtbot.addWidget(stack)
    stack.setCurrentIndex(0)

    assert describe(docker) == "DOCKER\n37 containers"


def test_tabs_are_named_and_only_the_open_one_is_read(qtbot):
    tabs = QTabWidget()
    tabs.addTab(_panel(qtbot, QLabel("3 pods")), "Pods")
    tabs.addTab(_panel(qtbot, QLabel("2 services")), "Services")
    tabs.setCurrentIndex(1)

    assert describe(_panel(qtbot, tabs)).splitlines() == [
        "Tabs (the open one in brackets): Pods | [Services]",
        "2 services",
    ]


def test_long_text_keeps_its_end(qtbot, monkeypatch):
    monkeypatch.setattr(panel_text, "_MAX_TEXT", 20)
    log = QPlainTextEdit()
    log.setPlainText("first line\n" * 20 + "the last line")

    lines = describe(_panel(qtbot, log)).splitlines()

    assert lines[0] == "… (earlier text left out)"
    assert lines[-1] == "the last line"


def test_buttons_to_press_are_not_part_of_what_it_shows(qtbot):
    assert describe(_panel(qtbot, QLabel("Images"), QPushButton("Refresh"))) == "Images"


def test_a_widget_placed_in_a_row_is_read_as_that_row(qtbot):
    tree = QTreeWidget()
    tree.setHeaderHidden(True)
    row = QTreeWidgetItem(tree, [""])
    card = QWidget()
    inside = QVBoxLayout(card)
    inside.addWidget(QLabel("api-7c9d"))
    inside.addWidget(QLabel("Running"))
    tree.setItemWidget(row, 0, card)

    assert describe(_panel(qtbot, tree)) == "api-7c9d · Running"


def test_a_panel_showing_nothing_reads_as_nothing(qtbot):
    assert describe(_panel(qtbot)) == ""


def test_table_preserves_empty_columns_and_repeated_rows(qtbot):
    table = QTableWidget(3, 3)
    table.setHorizontalHeaderLabels(["ID", "Alias", "City"])
    for row, values in enumerate([("1", "", "Sydney"), ("1", "", "Sydney"), ("", "Sam", "")]):
        for column, value in enumerate(values):
            table.setItem(row, column, QTableWidgetItem(value))
    assert describe(_panel(qtbot, table)).splitlines() == [
        "ID | Alias | City",
        "1 |  | Sydney",
        "1 |  | Sydney",
        " | Sam |",
    ]


def test_hidden_cell_and_masked_editable_combo_are_omitted(qtbot):
    table = QTableWidget(1, 2)
    table.setItem(0, 0, QTableWidgetItem("visible"))
    hidden = QLabel("private cell")
    table.setCellWidget(0, 1, hidden)
    hidden.hide()
    combo = QComboBox()
    combo.setEditable(True)
    combo.lineEdit().setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
    combo.setEditText("private input")
    text = describe(_panel(qtbot, table, combo))
    assert "visible" in text and "private" not in text


def test_hidden_tab_titles_and_hidden_current_page_stay_private(qtbot):
    tabs = QTabWidget()
    tabs.addTab(QLabel("private page"), "Open")
    tabs.addTab(QLabel("other"), "private tab")
    tabs.setTabVisible(1, False)
    tabs.currentWidget().hide()
    assert "private" not in describe(_panel(qtbot, tabs))


def test_redaction_precedes_log_and_cell_limits(qtbot, monkeypatch):
    monkeypatch.setattr(panel_text, "_MAX_TEXT", 40)
    monkeypatch.setattr(panel_text, "_MAX_CELL", 32)
    token = "dummy-credential"
    log = QPlainTextEdit()
    log.setPlainText("Authorization: Bearer " + token + "\n" + "." * 23)
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    table = QTableWidget(1, 1)
    value = "x" * 20 + key
    table.setItem(0, 0, QTableWidgetItem(value))
    field = QLineEdit(value)
    text = describe(_panel(qtbot, log, table, field))
    assert token not in text
    assert key[:12] not in text
    assert "REDACTED" in text


def test_single_column_empty_rows_are_not_an_empty_table(qtbot):
    table = QTableWidget(2, 1)
    assert describe(_panel(qtbot, table)).splitlines() == ["(empty cell)", "(empty cell)"]
