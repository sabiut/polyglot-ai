"""The main window's title: the project, then the app, and no version number."""

from polyglot_ai.constants import APP_VERSION
from polyglot_ai.ui.main_window import window_title


def test_the_title_names_the_project_then_the_app():
    assert window_title("polyglot-ai") == "polyglot-ai · Polyglot AI"


def test_without_a_project_the_title_is_the_app():
    assert window_title() == "Polyglot AI"


def test_the_version_is_left_to_about():
    assert APP_VERSION not in window_title("x") + window_title()
