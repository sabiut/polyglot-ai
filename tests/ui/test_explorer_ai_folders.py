"""Adding a folder to the Explorer is what lets the AI read it.

``FileOperations`` decides what can be read (``tests/core/test_extra_folders.py``).
This is the wire between the two: the Explorer's list of folders
reaches the file tools and the prompt as it changes, and leaves them
again when a folder is removed or becomes the project.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from polyglot_ai.core.ai.context import ContextBuilder
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.file_ops import FileOperations
from polyglot_ai.startup.ui_wiring import wire_project_events
from polyglot_ai.ui.panels.file_explorer import FileExplorer


@pytest.fixture
def wired(qtbot, tmp_path):
    project, other, third = tmp_path / "lab", tmp_path / "pathfinder", tmp_path / "docs-site"
    for folder in (project, other, third):
        folder.mkdir()
    (other / "README.md").write_text("Pathfinder\n", encoding="utf-8")
    explorer = FileExplorer()
    qtbot.addWidget(explorer)
    file_ops = FileOperations(EventBus())
    builder = ContextBuilder()
    window = SimpleNamespace(_file_explorer=explorer)
    wire_project_events(
        EventBus(), window, None, None, file_ops, builder, None, None, None, indexer=None
    )

    def open_project(path, **kw):
        """What opening a project does to the three of them."""
        file_ops.set_project_root(path)
        builder.set_project_root(path)
        explorer.set_root(path, **kw)

    open_project(project)
    return SimpleNamespace(
        explorer=explorer,
        file_ops=file_ops,
        builder=builder,
        open_project=open_project,
        project=project,
        other=other,
        third=third,
    )


def test_a_folder_added_to_the_explorer_can_be_read_by_the_ai(wired):
    assert wired.file_ops.extra_folders() == {}

    wired.explorer.add_folder(wired.other)

    assert list(wired.file_ops.extra_folders()) == ["../pathfinder"]
    assert wired.file_ops.read("../pathfinder/README.md") == "Pathfinder\n"
    assert "`../pathfinder`" in wired.builder.build_system_prompt()


def test_every_added_folder_is_offered(wired):
    wired.explorer.add_folder(wired.other)
    wired.explorer.add_folder(wired.third)

    assert list(wired.file_ops.extra_folders()) == ["../pathfinder", "../docs-site"]
    prompt = wired.builder.build_system_prompt()
    assert "`../pathfinder`, `../docs-site`" in prompt


def test_a_folder_removed_from_the_explorer_is_closed_to_the_ai(wired):
    wired.explorer.add_folder(wired.other)

    wired.explorer.remove_folder(wired.other)

    assert wired.file_ops.extra_folders() == {}
    with pytest.raises(PermissionError):
        wired.file_ops.read("../pathfinder/README.md")
    assert "pathfinder" not in wired.builder.build_system_prompt()


def test_making_an_added_folder_the_project_swaps_the_two(wired):
    """Set as Project: Pathfinder becomes writable, the lab becomes the one to read."""
    wired.explorer.add_folder(wired.other)

    wired.open_project(wired.other, keep_previous=True)

    assert list(wired.file_ops.extra_folders()) == ["../lab"]
    wired.file_ops.write("notes.md", "now editable\n")
    assert (wired.other / "notes.md").read_text(encoding="utf-8") == "now editable\n"
    with pytest.raises(PermissionError):
        wired.file_ops.write("../lab/notes.md", "no")


def test_opening_another_project_drops_the_old_one(wired):
    wired.explorer.add_folder(wired.other)

    wired.open_project(wired.third)

    assert list(wired.file_ops.extra_folders()) == ["../pathfinder"]
    with pytest.raises(PermissionError):
        wired.file_ops.read("../lab/anything")


def test_duplicate_handles_are_reserved_across_removal_and_readd(wired):
    first = wired.other
    second = wired.third / first.name
    second.mkdir()
    (second / "README.md").write_text("second", encoding="utf-8")
    wired.explorer.add_folder(first)
    wired.explorer.add_folder(second)
    wired.explorer.remove_folder(first)
    assert wired.file_ops.extra_folders() == {"../pathfinder-2": second.resolve()}
    assert wired.file_ops.read("../pathfinder-2/README.md") == "second"
    with pytest.raises(PermissionError):
        wired.file_ops.read("../pathfinder/README.md")
    prompt = wired.builder.build_system_prompt()
    assert "`../pathfinder-2`" in prompt and "`../pathfinder`" not in prompt
    wired.explorer.add_folder(first)
    assert wired.file_ops.read("../pathfinder/README.md") == "Pathfinder\n"
    assert wired.file_ops.read("../pathfinder-2/README.md") == "second"
