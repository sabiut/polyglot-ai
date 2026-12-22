"""Rendering checks for the review loop popup, independent of Git and providers."""

import tempfile
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import QStyle, QStyleOptionButton, QWidget

from polyglot_ai.ui import theme_colors as tc
from polyglot_ai.ui.panels.chat_review_loop import LoopSetup


def _indicator_colors(box):
    pixmap = box.grab()
    option = QStyleOptionButton()
    box.initStyleOption(option)
    rect = box.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, option, box)
    scale = pixmap.devicePixelRatio()
    image = pixmap.copy(*(round(v * scale) for v in rect.getRect())).toImage()
    return {
        image.pixelColor(x, y).name() for x in range(image.width()) for y in range(image.height())
    }


@pytest.mark.parametrize("theme", ["dark", "light"])
@pytest.mark.parametrize(
    "direction", [Qt.LayoutDirection.LeftToRight, Qt.LayoutDirection.RightToLeft]
)
def test_loop_checkboxes_render_without_temp_files(qtbot, monkeypatch, theme, direction):
    panel = QWidget()
    qtbot.addWidget(panel)
    panel._model_picker = SimpleNamespace(options=lambda: [])
    panel._setting = lambda key: None
    panel._save_setting = lambda key, value: None
    panel._show_loop_state = lambda enabled: None

    def unexpected_write(*args, **kwargs):
        pytest.fail("Checkbox rendering must work without writing an icon to disk")

    original = tc.current_theme()
    try:
        tc.set_theme(theme)
        monkeypatch.setattr(tempfile, "mkdtemp", unexpected_write)
        monkeypatch.setattr(QPixmap, "save", unexpected_write)
        popup = LoopSetup(panel)
        popup.setLayoutDirection(direction)
        popup.adjustSize()
        for box in (
            popup.enabled,
            popup.checks,
            popup.require_functional,
            popup.require_evidence,
            popup.fix_minor,
        ):
            box.setChecked(False)
            unchecked = _indicator_colors(box)
            assert tc.get("text_tertiary") in unchecked
            assert tc.get("accent_primary") not in unchecked
            box.click()
            checked = _indicator_colors(box)
            assert tc.get("accent_primary") in checked
            assert "#ffffff" in checked
            box.click()
            assert _indicator_colors(box) == unchecked
    finally:
        tc.set_theme(original)
