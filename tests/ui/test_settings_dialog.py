"""Tests for the settings dialog's newly exposed settings controls.

Audit findings: ``editor.word_wrap``, ``editor.show_line_numbers``,
``editor.ai_completions``, ``notifications.enabled`` and
``notifications.ai_long_response_seconds`` were all honored (or at
least defined) in code but had no UI. These tests pin down that the
dialog loads current values into the new controls, that saving writes
them through the SettingsManager, and that an EditorTab applies the
word-wrap / line-number settings once they're injected.
"""

from __future__ import annotations

import asyncio

import pytest
from PyQt6.Qsci import QsciScintilla

from polyglot_ai.core.database import Database
from polyglot_ai.core.settings import DEFAULTS, SettingsManager
from polyglot_ai.ui.dialogs.settings_dialog import SettingsDialog
from polyglot_ai.ui.panels.editor_tab import EditorTab


class _StubKeyring:
    """In-memory stand-in so tests never touch the system keyring."""

    backend_ok = True

    def __init__(self) -> None:
        self._keys: dict[str, str] = {}

    def get_key(self, provider: str) -> str | None:
        return self._keys.get(provider)

    def store_key(self, provider: str, key: str) -> None:
        self._keys[provider] = key

    def delete_key(self, provider: str) -> None:
        self._keys.pop(provider, None)


class _StubSettings:
    """Minimal SettingsManager stand-in for EditorTab injection tests."""

    def __init__(self, values: dict) -> None:
        self._values = values

    def get(self, key: str):
        if key in self._values:
            return self._values[key]
        return DEFAULTS.get(key)


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
def settings(tmp_path, loop):
    """Real SettingsManager against a temp SQLite file."""
    db = Database(tmp_path / "settings-test.db")
    loop.run_until_complete(db.init())
    mgr = SettingsManager(db)
    loop.run_until_complete(mgr.load())
    yield mgr
    loop.run_until_complete(db.close())


@pytest.fixture
def dialog(qtbot, settings, tmp_path):
    dlg = SettingsDialog(settings, _StubKeyring(), project_root=tmp_path)
    qtbot.addWidget(dlg)
    return dlg


class TestDialogLoadsValues:
    def test_defaults_reflected(self, dialog):
        assert dialog._word_wrap.isChecked() is False
        assert dialog._show_line_numbers.isChecked() is True
        assert dialog._ai_completions.isChecked() is True
        assert dialog._notifications_enabled.isChecked() is True
        assert dialog._notify_long_response_secs.value() == 8

    def test_stored_values_reflected(self, qtbot, settings, loop):
        loop.run_until_complete(settings.set("editor.word_wrap", True))
        loop.run_until_complete(settings.set("editor.show_line_numbers", False))
        loop.run_until_complete(settings.set("editor.ai_completions", False))
        loop.run_until_complete(settings.set("notifications.enabled", False))
        loop.run_until_complete(settings.set("notifications.ai_long_response_seconds", 42))

        dlg = SettingsDialog(settings, _StubKeyring())
        qtbot.addWidget(dlg)

        assert dlg._word_wrap.isChecked() is True
        assert dlg._show_line_numbers.isChecked() is False
        assert dlg._ai_completions.isChecked() is False
        assert dlg._notifications_enabled.isChecked() is False
        assert dlg._notify_long_response_secs.value() == 42

    def test_spinbox_range(self, dialog):
        assert dialog._notify_long_response_secs.minimum() == 5
        assert dialog._notify_long_response_secs.maximum() == 600


class TestDefaultModelList:
    def test_offers_exactly_the_catalogued_models(self, dialog):
        from polyglot_ai.core.ai import model_catalog

        offered = [dialog._default_model.itemText(i) for i in range(dialog._default_model.count())]
        assert offered == [m.id for m in model_catalog.all_models()]

    def test_shows_a_default_starred_in_the_picker(self, qtbot, settings, loop):
        # The picker saves a provider-qualified id; the dialog must show
        # it as-is rather than snap to the first item.
        loop.run_until_complete(settings.set("ai.default_model", "anthropic:claude-opus-4-8"))
        dlg = SettingsDialog(settings, _StubKeyring())
        qtbot.addWidget(dlg)
        assert dlg._default_model.currentText() == "anthropic:claude-opus-4-8"


class TestDialogSavesValues:
    def test_save_writes_changed_values(self, dialog, settings, loop):
        dialog._word_wrap.setChecked(True)
        dialog._show_line_numbers.setChecked(False)
        dialog._ai_completions.setChecked(False)
        dialog._notifications_enabled.setChecked(False)
        dialog._notify_long_response_secs.setValue(30)
        assert dialog._approve_from_notification.isChecked()  # on unless turned off
        dialog._approve_from_notification.setChecked(False)

        loop.run_until_complete(dialog._save())

        assert settings.get("editor.word_wrap") is True
        assert settings.get("editor.show_line_numbers") is False
        assert settings.get("editor.ai_completions") is False
        assert settings.get("notifications.enabled") is False
        assert settings.get("notifications.ai_long_response_seconds") == 30
        assert settings.get("notifications.approve_from_notification") is False

    def test_save_persists_to_disk(self, dialog, settings, loop):
        dialog._word_wrap.setChecked(True)
        dialog._notify_long_response_secs.setValue(120)
        loop.run_until_complete(dialog._save())

        # A fresh manager over the same DB sees the persisted values.
        fresh = SettingsManager(settings._db)
        loop.run_until_complete(fresh.load())
        assert fresh.get("editor.word_wrap") is True
        assert fresh.get("notifications.ai_long_response_seconds") == 120


class TestEditorTabHonorsSettings:
    def test_defaults_before_injection(self, qtbot):
        tab = EditorTab()
        qtbot.addWidget(tab)
        assert tab._editor.wrapMode() == QsciScintilla.WrapMode.WrapNone
        assert tab._editor.marginWidth(0) > 0

    def test_word_wrap_true_applied_on_injection(self, qtbot):
        tab = EditorTab()
        qtbot.addWidget(tab)
        tab.set_ai_services(None, _StubSettings({"editor.word_wrap": True}))
        assert tab._editor.wrapMode() == QsciScintilla.WrapMode.WrapWord

    def test_word_wrap_false_applied_on_injection(self, qtbot):
        tab = EditorTab()
        qtbot.addWidget(tab)
        tab.set_ai_services(None, _StubSettings({"editor.word_wrap": False}))
        assert tab._editor.wrapMode() == QsciScintilla.WrapMode.WrapNone

    def test_line_numbers_hidden_on_injection(self, qtbot):
        tab = EditorTab()
        qtbot.addWidget(tab)
        tab.set_ai_services(None, _StubSettings({"editor.show_line_numbers": False}))
        assert tab._editor.marginWidth(0) == 0


def test_progress_interval_is_clamped_without_raising_spending_ceiling(dialog, loop, settings):
    dialog._max_tool_rounds.setValue(50)
    dialog._max_tool_rounds_total.setValue(10)
    assert dialog._max_tool_rounds.maximum() == 10
    loop.run_until_complete(dialog._save())
    assert settings.get("ai.max_tool_rounds_total") == settings.get("ai.max_tool_rounds") == 10


def test_the_default_for_allow_from_the_notification_is_on():
    assert DEFAULTS["notifications.approve_from_notification"] is True


def _too_wide(page) -> str:
    """Why a page scrolls sideways: the widgets that need the most width."""
    from PyQt6.QtWidgets import QWidget

    inner = page.widget()
    rows = sorted(
        (
            (max(c.minimumSizeHint().width(), c.minimumWidth()), type(c).__name__, c)
            for c in inner.findChildren(QWidget)
            if c.isVisibleTo(inner) and type(c).__name__ not in ("QWidget", "QFrame", "QGroupBox")
        ),
        key=lambda row: -row[0],
    )[:6]
    named = ", ".join(
        f"{width} {kind} {getattr(c, 'text', lambda: '')()[:30]!r}" for width, kind, c in rows
    )
    return (
        f"page needs {inner.minimumSizeHint().width()} px, viewport has "
        f"{page.viewport().width()} px; widest: {named}"
    )


@pytest.mark.parametrize(
    "index", range(6), ids=["accounts", "editor", "panels", "ai", "terminal", "mcp"]
)
@pytest.mark.parametrize("size", [(860, 640), (700, 540)], ids=["default", "minimum"])
def test_every_page_scrolls_instead_of_squeezing_its_fields(
    dialog, qtbot, monkeypatch, index, size
):
    """A page taller than the dialog was squeezed: the AI page's fields were
    drawn shorter than their text once it outgrew the default height."""
    from PyQt6.QtWidgets import QComboBox, QScrollArea, QSpinBox, QTextEdit

    from PyQt6.QtCore import QRect

    # A monitor with room for every page. Offscreen Qt's screen is 800
    # pixels wide, less than Windows' wider fonts need.
    monkeypatch.setattr(dialog, "_available_geometry", lambda: QRect(0, 0, 3000, 1080))
    dialog.resize(*size)
    dialog.show()
    dialog._stack.setCurrentIndex(index)
    qtbot.waitExposed(dialog)
    page = dialog._stack.currentWidget()
    assert isinstance(page, QScrollArea)
    # The page fills the dialog's width; only its height scrolls.
    assert page.horizontalScrollBar().maximum() == 0, _too_wide(page)
    assert page.widgetResizable() and page.widget().width() == page.viewport().width()
    cut = [
        f"{type(field).__name__} {field.height()} < {field.sizeHint().height()}"
        for field in page.findChildren((QComboBox, QSpinBox))
        if field.isVisibleTo(page) and field.height() < field.sizeHint().height()
    ]
    assert cut == []
    for box in page.findChildren(QTextEdit):
        if box.isVisibleTo(page):
            assert box.height() >= min(box.maximumHeight(), box.sizeHint().height())


@pytest.mark.parametrize(
    ("stored", "ticked"),
    [(None, False), (True, True), (False, False), ("false", False), (1, False)],
    ids=["null", "on", "off", "invalid", "number"],
)
def test_the_allow_checkbox_shows_the_stored_choice(qtbot, stored, ticked):
    dlg = SettingsDialog(
        _StubSettings({"notifications.approve_from_notification": stored}), _StubKeyring()
    )
    qtbot.addWidget(dlg)
    assert dlg._approve_from_notification.isChecked() is ticked


def test_missing_and_stored_null_have_different_approval_policies(settings, loop, qtbot):
    from polyglot_ai.core.bridge import EventBus
    from polyglot_ai.core.notifications import Notifier

    notifier = Notifier(EventBus(), settings)
    assert notifier.may_answer_outside()
    loop.run_until_complete(settings.set("notifications.approve_from_notification", None))
    loop.run_until_complete(settings.load())
    assert not notifier.may_answer_outside()
    dlg = SettingsDialog(settings, _StubKeyring())
    qtbot.addWidget(dlg)
    assert not dlg._approve_from_notification.isChecked()


@pytest.mark.parametrize(
    "name",
    ["_default_model", "_temperature", "_max_tokens", "_max_tool_rounds_total", "_context_mode"],
)
def test_wheel_scrolls_page_until_field_is_focused(dialog, qtbot, name):
    from PyQt6.QtCore import Qt, QPoint, QPointF
    from PyQt6.QtGui import QWheelEvent
    from PyQt6.QtWidgets import QApplication, QComboBox

    dialog.resize(700, 540)
    dialog._stack.setCurrentIndex(3)
    dialog.show()
    dialog.activateWindow()
    qtbot.waitExposed(dialog)
    field = getattr(dialog, name)
    read = field.currentText if isinstance(field, QComboBox) else field.value
    page = dialog._stack.currentWidget()
    bar = page.verticalScrollBar()
    dialog._system_prompt.setFocus()
    qtbot.waitUntil(dialog._system_prompt.hasFocus)
    page.ensureWidgetVisible(field)
    direction = 120 if bar.value() else -120
    start = bar.value()
    before = read()

    def wheel(delta):
        point = field.rect().center()
        event = QWheelEvent(
            QPointF(point),
            QPointF(field.mapToGlobal(point)),
            QPoint(),
            QPoint(0, delta),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.ScrollUpdate,
            False,
        )
        QApplication.sendEvent(field, event)

    wheel(direction)
    assert read() == before and not field.hasFocus()
    assert bar.value() != start
    field.setFocus()
    qtbot.waitUntil(field.hasFocus)
    start = bar.value()
    wheel(-120)
    assert read() != before
    assert bar.value() == start


def test_mcp_grid_reflows_on_resize(dialog, qtbot, monkeypatch):
    from PyQt6.QtCore import QRect

    monkeypatch.setattr(dialog, "_available_geometry", lambda: QRect(0, 0, 3000, 1080))
    dialog._stack.setCurrentIndex(5)
    dialog.show()
    qtbot.waitExposed(dialog)
    page = dialog._stack.currentWidget()
    first, second, *_ = list(dialog._mcp_cards.values())
    cards = [entry["card"] for entry in dialog._mcp_cards.values()]
    grid = dialog._mcp_grid
    margins = grid.parentWidget().layout().contentsMargins()
    two_columns = 2 * max(c.minimumSizeHint().width() for c in cards) + grid.spacing()
    # As narrow as the dialog goes (wider than 700 where the other pages
    # need it, as on Windows), and wide enough for two cards.
    narrow = dialog.minimumWidth()
    wide = narrow + two_columns + margins.left() + margins.right()
    for width in (wide, narrow, wide):
        dialog.resize(width, 540)
        qtbot.waitUntil(lambda: page.viewport().width() <= width)
        room = page.viewport().width() - margins.left() - margins.right()
        side_by_side = room >= two_columns
        qtbot.waitUntil(lambda: (first["card"].y() == second["card"].y()) == side_by_side)
        assert page.horizontalScrollBar().maximum() == 0
    assert side_by_side  # back to two columns at the end


def test_accounts_fit_with_a_long_address_and_api_test_result(dialog, qtbot, monkeypatch):
    from PyQt6.QtCore import QRect

    # A monitor with room for every page. Offscreen Qt's screen is 800
    # pixels wide, less than Windows' wider fonts need.
    monkeypatch.setattr(dialog, "_available_geometry", lambda: QRect(0, 0, 3000, 1080))
    dialog.resize(700, 540)
    dialog.show()
    qtbot.waitExposed(dialog)
    dialog._gemini_account_name = "an.unusually.long.google.account.name@example.org"
    dialog._show_gemini_account(True)
    dialog._api_inputs["anthropic"].clear()
    dialog._test_provider("anthropic")
    qtbot.waitUntil(dialog._test_labels["anthropic"].isVisible)
    page = dialog._stack.currentWidget()
    assert dialog._gemini_account.isVisible()
    assert page.horizontalScrollBar().maximum() == 0, _too_wide(page)
    assert page.widget().width() == page.viewport().width()


def test_your_commands_are_saved_one_per_line_and_cleaned(dialog, settings, loop):
    assert dialog._allowed_commands.toPlainText() == ""
    assert dialog._allowed_commands.isEnabled()  # the Allow setting is on
    dialog._allowed_commands.setPlainText(
        "docker compose run --rm backend python manage.py test -v 2\n\n  npm run e2e  \nnpm run e2e\n"
    )
    loop.run_until_complete(dialog._save())
    assert settings.get(dialog._commands_key) == [
        "docker compose run --rm backend python manage.py test -v 2",
        "npm run e2e",
    ]


def test_your_saved_commands_are_shown_again(qtbot, tmp_path):
    from polyglot_ai.core.notifications import command_settings_key

    dlg = SettingsDialog(
        _StubSettings({command_settings_key(tmp_path): ["npm run e2e", "a\tb", 5]}),
        _StubKeyring(),
        project_root=tmp_path,
    )
    qtbot.addWidget(dlg)
    assert dlg._allowed_commands.toPlainText() == "npm run e2e"


def test_the_list_is_greyed_out_while_allow_is_off(dialog):
    dialog._approve_from_notification.setChecked(False)
    assert not dialog._allowed_commands.isEnabled()
    dialog._approve_from_notification.setChecked(True)
    assert dialog._allowed_commands.isEnabled()


def test_the_list_starts_empty():
    assert DEFAULTS["notifications.allowed_commands"] == []


def test_project_commands_require_a_project_and_do_not_load_old_global_list(
    qtbot, settings, loop, tmp_path
):
    from polyglot_ai.core.notifications import command_settings_key

    loop.run_until_complete(settings.set("notifications.allowed_commands", ["global command"]))
    for root in (None, tmp_path):
        dlg = SettingsDialog(settings, _StubKeyring(), project_root=root)
        qtbot.addWidget(dlg)
        assert dlg._allowed_commands.isEnabled() is bool(root)
        assert not dlg._allowed_commands.toPlainText()
        dlg._allowed_commands.setPlainText('tool "a  b"\ntool\u00a0arg\nnpm run check')
        loop.run_until_complete(dlg._save())
        assert settings.get("notifications.allowed_commands") == ["global command"]
    assert settings.get(command_settings_key(tmp_path)) == ["npm run check"]


def test_with_room_to_spare_the_smallest_size_stays_as_it_was(dialog, qtbot, monkeypatch):
    from PyQt6.QtCore import QRect

    monkeypatch.setattr(dialog, "_available_geometry", lambda: QRect(0, 0, 3000, 1080))
    dialog.show()
    qtbot.waitExposed(dialog)
    # 700 wide, unless a page needs more (Windows' wider widgets: 944).
    needed = dialog.layout().totalMinimumSize().width()
    assert dialog.minimumWidth() == max(SettingsDialog.SMALLEST[0], needed)
    assert dialog.minimumHeight() == SettingsDialog.SMALLEST[1]


def test_mcp_viewport_crosses_the_two_column_boundary(dialog, qtbot):
    """Exercise the real resize filter even when other pages force a wide dialog."""
    from PyQt6.QtCore import Qt

    page = dialog._stack.widget(5)
    dialog._stack.removeWidget(page)
    page.setParent(None)
    qtbot.addWidget(page)
    page.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
    page.show()
    qtbot.waitExposed(page)
    grid = dialog._mcp_grid
    cards = [entry["card"] for entry in dialog._mcp_cards.values()]
    margins = page.widget().layout().contentsMargins()
    threshold = (
        2 * max(card.minimumSizeHint().width() for card in cards)
        + grid.horizontalSpacing()
        + margins.left()
        + margins.right()
    )
    chrome = page.width() - page.viewport().width()
    for width, columns in [(threshold - 1, 1), (threshold, 2), (threshold - 1, 1)]:
        page.resize(width + chrome, 540)
        qtbot.waitUntil(lambda: page.viewport().width() == width)
        qtbot.waitUntil(lambda: dialog._mcp_columns == columns)
        for i, card in enumerate(cards):
            assert grid.getItemPosition(grid.indexOf(card))[:2] == divmod(i, columns)
        assert page.horizontalScrollBar().maximum() == 0


@pytest.mark.parametrize("screen_width", [640, 800])
def test_screen_limits_dialog_and_keeps_save_visible(dialog, qtbot, monkeypatch, screen_width):
    from PyQt6.QtCore import QRect

    area = QRect(0, 0, screen_width, 900)
    monkeypatch.setattr(dialog, "_available_geometry", lambda: area)
    dialog._stack.setCurrentIndex(3)
    dialog.show()
    qtbot.waitExposed(dialog)
    page = dialog._stack.currentWidget()
    dialog._allowed_commands.setMinimumWidth(1150)
    qtbot.waitUntil(lambda: page.horizontalScrollBar().maximum() > 0)
    assert dialog.frameGeometry().width() <= area.width()
    assert area.contains(dialog._save_btn.mapToGlobal(dialog._save_btn.rect().topRight()))
    assert page.viewport().width() < page.widget().width()
    area.setWidth(2000)
    dialog._fit_widest_page()
    qtbot.waitUntil(lambda: page.horizontalScrollBar().maximum() == 0)
    assert dialog.minimumWidth() > screen_width
    area.setWidth(screen_width)
    dialog._fit_widest_page()
    qtbot.waitUntil(lambda: page.horizontalScrollBar().maximum() > 0)
    assert dialog.frameGeometry().width() <= screen_width
    assert area.contains(dialog._save_btn.mapToGlobal(dialog._save_btn.rect().topRight()))


def test_large_font_cannot_push_the_dialog_offscreen(dialog, qtbot, monkeypatch):
    from PyQt6.QtCore import QRect

    area = QRect(0, 0, 800, 900)
    monkeypatch.setattr(dialog, "_available_geometry", lambda: area)
    font = dialog.font()
    font.setPixelSize(32)
    dialog.setFont(font)
    dialog._stack.setCurrentIndex(3)
    dialog.show()
    qtbot.waitExposed(dialog)
    assert dialog.frameGeometry().width() <= area.width()
    assert area.contains(dialog._save_btn.mapToGlobal(dialog._save_btn.rect().topRight()))


def test_account_and_status_wrap_without_enlarging_dialog(dialog, qtbot, monkeypatch):
    from types import SimpleNamespace
    from PyQt6.QtCore import QRect
    from polyglot_ai.ui.theme import _generate_qss

    monkeypatch.setattr(dialog, "_available_geometry", lambda: QRect(0, 0, 2400, 1080))
    dialog.setStyleSheet(_generate_qss())
    provider = SimpleNamespace(name="demo", display_name="Demo")
    dialog.set_provider_manager(SimpleNamespace(get_all_providers=lambda: [provider]))
    dialog.resize(700, 540)
    dialog.show()
    qtbot.waitExposed(dialog)
    page = dialog._stack.currentWidget()
    start = dialog.width(), dialog.minimumWidth()
    address = "a" * 60 + "@" + "b" * 50 + ".example.org"
    dialog._gemini_account_name = address
    dialog._show_gemini_account(True)
    labels = [
        dialog._gemini_account,
        dialog._gemini_oauth_status,
        dialog._openai_oauth_status,
        dialog._claude_oauth_status,
        dialog._test_labels["anthropic"],
        dialog._status_rows["demo"]["status"],
    ]
    for label in labels[1:]:
        label.setText("X" * 180)
        label.show()
    qtbot.waitUntil(lambda: all(label.height() > label.fontMetrics().height() for label in labels))
    assert dialog._gemini_account.text() == "Account: " + address
    for label in labels:
        assert label.horizontalScrollBar().maximum() == 0
        assert label.verticalScrollBar().maximum() == 0
    assert page.horizontalScrollBar().maximum() == 0
    assert (dialog.width(), dialog.minimumWidth()) == start
    dialog._show_gemini_account(False)
    for label in labels[1:]:
        label.setText("OK")
    qtbot.waitUntil(
        lambda: all(label.height() <= 2 * label.fontMetrics().height() for label in labels[1:])
    )
    assert (dialog.width(), dialog.minimumWidth()) == start
