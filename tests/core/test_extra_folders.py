"""The AI can read the other folders open in the Explorer, and only read them.

With two folders in the Explorer the AI could see the second one's name
and nothing else: its file tools stopped at the project, so "what is
left to build in Pathfinder?" could not be answered. A folder the user
added is now readable (read, list, search), named ``../<folder name>``.
Everything that changes something stays in the project.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

from polyglot_ai.core.ai.context import ContextBuilder
from polyglot_ai.core.ai.tools.file_tools import (
    dir_create,
    dir_delete,
    file_delete,
    file_patch,
    file_read,
    file_search,
    file_write,
    list_directory,
)
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.file_ops import FileOperations
from polyglot_ai.core.sandbox import Sandbox

_NEEDS_SYMLINKS = pytest.mark.skipif(
    sys.platform == "win32", reason="making a symlink needs a privilege on Windows"
)


@pytest.fixture
def space(tmp_path):
    """A project, a folder added beside it, and a folder that was never added."""
    project = tmp_path / "k8s-lab"
    other = tmp_path / "elsewhere" / "pathfinder"  # not a sibling: the name is a handle
    private = tmp_path / "private"
    for folder in (project, other / "src", other / "docs", private):
        folder.mkdir(parents=True)
    (project / "README.md").write_text("the lab\n", encoding="utf-8")
    (other / "README.md").write_text("Pathfinder: route planning\n", encoding="utf-8")
    (other / "src" / "planner.py").write_text("def plan():\n    return 'todo'\n", encoding="utf-8")
    (other / "docs" / "roadmap.md").write_text("- todo: caching\n", encoding="utf-8")
    (private / "notes.txt").write_text("not shared\n", encoding="utf-8")
    ops = FileOperations(EventBus())
    ops.set_project_root(project)
    ops.set_extra_roots([other])
    return ops, project, other, private


# ── Reading ──────────────────────────────────────────────────────────


async def test_a_file_in_an_added_folder_can_be_read(space):
    ops, *_ = space

    assert await file_read(ops, {"path": "../pathfinder/README.md"}) == (
        "Pathfinder: route planning\n"
    )


async def test_the_name_is_matched_as_the_explorer_shows_it(space):
    """Its heading is in capitals, and that is what the model has seen."""
    ops, *_ = space

    assert "route planning" in await file_read(ops, {"path": "../PATHFINDER/README.md"})


async def test_the_full_path_works_too(space):
    ops, _project, other, _private = space

    assert "route planning" in await file_read(ops, {"path": str(other / "README.md")})


async def test_an_added_folder_can_be_listed(space):
    ops, *_ = space

    listing = await list_directory(ops, {"path": "../pathfinder"})

    assert "README.md" in listing and "planner.py" in listing and "roadmap.md" in listing
    assert "src" in await list_directory(ops, {"path": "../pathfinder", "depth": 1})
    assert "planner.py" in await list_directory(ops, {"path": "../pathfinder/src"})


async def test_an_added_folder_can_be_searched_and_the_results_read_back(space):
    ops, *_ = space

    found = (await file_search(ops, {"pattern": "todo", "path": "../pathfinder"})).splitlines()

    assert sorted(found) == ["../pathfinder/docs/roadmap.md", "../pathfinder/src/planner.py"]
    assert "todo" in await file_read(ops, {"path": found[0]})


async def test_a_search_can_be_narrowed_to_a_directory_of_it(space):
    ops, *_ = space

    found = await file_search(ops, {"pattern": "todo", "path": "../pathfinder/docs"})

    assert found == "../pathfinder/docs/roadmap.md"


async def test_a_search_with_no_path_is_still_the_project_only(space):
    ops, *_ = space

    assert await file_search(ops, {"pattern": "the lab"}) == "README.md"
    assert await file_search(ops, {"pattern": "route planning"}) == "No matches found."


async def test_the_project_reads_as_before(space):
    ops, project, *_ = space

    assert await file_read(ops, {"path": "README.md"}) == "the lab\n"
    assert await file_read(ops, {"path": str(project / "README.md")}) == "the lab\n"
    assert "README.md" in await list_directory(ops, {})


# ── What still cannot be reached ─────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    [
        "../private/notes.txt",
        "../elsewhere",
        "../../etc/passwd",
        "..",
        "../pathfinder/../../private/notes.txt",
        "../pathfinder/../pathfinder/README.md",
        "../pathfinder/docs/../../../private/notes.txt",
    ],
    ids=["a-sibling", "the-folders-parent", "up-twice", "up", "out-through", "round", "deep-out"],
)
async def test_only_the_added_folder_is_reachable_that_way(space, path):
    ops, *_ = space

    result = await file_read(ops, {"path": path})

    assert result.startswith("Error"), result
    with pytest.raises(PermissionError):
        ops.list_dir(path)


async def test_an_absolute_path_outside_every_folder_is_refused(space):
    ops, _project, other, private = space

    assert (await file_read(ops, {"path": str(private / "notes.txt")})).startswith("Error")
    out = str(other) + "/../../private/notes.txt"
    assert (await file_read(ops, {"path": out})).startswith("Error")


async def test_the_refusal_says_which_folders_can_be_read(space):
    ops, *_ = space

    result = await file_read(ops, {"path": "../private/notes.txt"})

    assert "../pathfinder" in result


@_NEEDS_SYMLINKS
async def test_a_symlink_in_an_added_folder_is_not_followed(space):
    ops, _project, other, private = space
    os.symlink(private / "notes.txt", other / "notes-link.txt")
    os.symlink(private, other / "linked")

    assert (await file_read(ops, {"path": "../pathfinder/notes-link.txt"})).startswith("Error")
    assert (await file_read(ops, {"path": "../pathfinder/linked/notes.txt"})).startswith("Error")


async def test_secret_files_are_withheld_there_as_in_the_project(space):
    ops, _project, other, _private = space
    (other / ".env").write_text("API_KEY=sk-live-0123456789abcdefghij\n", encoding="utf-8")
    (other / ".git").mkdir()
    (other / ".git" / "config").write_text("[remote]\n", encoding="utf-8")

    assert "Cannot read" in await file_read(ops, {"path": "../pathfinder/.env"})
    assert "Cannot read" in await file_read(ops, {"path": "../pathfinder/.git/config"})


async def test_a_hidden_directory_there_is_closed_at_any_depth(space):
    """An added folder may hold several repositories, each with its own .git."""
    ops, _project, other, _private = space
    nested = other / "vendor" / "lib" / ".git"
    nested.mkdir(parents=True)
    (nested / "config").write_text("[remote]\n", encoding="utf-8")
    (other / ".github" / "workflows").mkdir(parents=True)
    (other / ".github" / "workflows" / "ci.yml").write_text("on: push\n", encoding="utf-8")

    refused = await file_read(ops, {"path": "../pathfinder/vendor/lib/.git/config"})

    assert "hidden directory (.git)" in refused
    # The ones a repository keeps its own configuration in stay readable.
    assert await file_read(ops, {"path": "../pathfinder/.github/workflows/ci.yml"}) == "on: push\n"


async def test_the_projects_own_git_directory_is_not_opened_by_adding_its_parent(tmp_path):
    parent = tmp_path / "work"
    project = parent / "app"
    (project / ".git").mkdir(parents=True)
    (project / ".git" / "config").write_text("[remote]\n", encoding="utf-8")
    ops = FileOperations(EventBus())
    ops.set_project_root(project)
    ops.set_extra_roots([parent])

    for path in ("../work/app/.git/config", str(project / ".git" / "config"), ".git/config"):
        assert "Cannot read" in await file_read(ops, {"path": path}), path


async def test_secrets_inside_an_ordinary_file_are_redacted_there_too(space):
    ops, _project, other, _private = space
    (other / "settings.py").write_text(
        'TOKEN = "ghp_0123456789abcdefghijklmnopqrstuvwxyzAB"\n', encoding="utf-8"
    )

    shown = await file_read(ops, {"path": "../pathfinder/settings.py"})

    assert "ghp_" not in shown and "TOKEN" in shown


async def test_a_search_there_leaves_secret_files_out(space):
    ops, _project, other, _private = space
    (other / ".env").write_text("todo=1\n", encoding="utf-8")

    found = await file_search(ops, {"pattern": "todo", "path": "../pathfinder"})

    assert sorted(found.splitlines()) == [
        "../pathfinder/docs/roadmap.md",
        "../pathfinder/src/planner.py",
    ]


async def test_a_folder_that_was_removed_can_no_longer_be_read(space):
    ops, *_ = space

    ops.set_extra_roots([])

    assert (await file_read(ops, {"path": "../pathfinder/README.md"})).startswith("Error")
    with pytest.raises(PermissionError):
        ops.list_dir("../pathfinder")


async def test_with_no_added_folders_the_refusals_read_as_they_did(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    ops = FileOperations(EventBus())
    ops.set_project_root(project)

    outside = str(tmp_path / "outside.txt")  # absolute on every system
    with pytest.raises(PermissionError, match=f"^Path escapes project root: {re.escape(outside)}$"):
        ops.project_path(outside)
    with pytest.raises(PermissionError, match=r"^'\.\.' is not allowed in paths: \.\./x$"):
        ops.project_path("../x")


# ── Nothing there can be changed ─────────────────────────────────────


async def test_an_added_folder_cannot_be_written_to(space):
    ops, project, other, _private = space
    sandbox = Sandbox(project)
    before = (other / "README.md").read_text(encoding="utf-8")

    written = await file_write(sandbox, ops, {"path": "../pathfinder/new.py", "content": "x = 1\n"})
    patched = await file_patch(
        sandbox,
        ops,
        {"path": "../pathfinder/README.md", "old_text": "route", "new_text": "trip"},
    )
    by_full_path = await file_write(
        sandbox, ops, {"path": str(other / "new.py"), "content": "x = 1\n"}
    )

    for result in (written, patched, by_full_path):
        assert result.startswith("Error"), result
    assert not (other / "new.py").exists()
    assert (other / "README.md").read_text(encoding="utf-8") == before


async def test_nothing_in_an_added_folder_can_be_deleted_or_created(space):
    ops, _project, other, _private = space

    results = [
        await file_delete(ops, {"path": "../pathfinder/README.md"}),
        await dir_delete(ops, {"path": "../pathfinder/src", "recursive": True}),
        await dir_delete(ops, {"path": "../pathfinder", "recursive": True}),
        await dir_create(ops, {"path": "../pathfinder/build"}),
    ]

    assert all(result.startswith("Error") for result in results), results
    assert (other / "README.md").is_file() and (other / "src" / "planner.py").is_file()
    assert not (other / "build").exists()


async def test_the_refusal_to_change_says_how_it_can_be_done(space):
    ops, project, *_ = space

    result = await file_write(
        Sandbox(project), ops, {"path": "../pathfinder/new.py", "content": "x = 1\n"}
    )

    assert "../pathfinder is an extra folder" in result
    assert "you can read it" in result and "Set as Project" in result


def test_the_direct_write_and_delete_refuse_as_well(space):
    """Under the tools, for anything else that calls them."""
    ops, _project, other, _private = space

    for change in (
        lambda: ops.write("../pathfinder/x.txt", "x"),
        lambda: ops.delete("../pathfinder/README.md"),
        lambda: ops.make_directory("../pathfinder/build"),
        lambda: ops.write(str(other / "x.txt"), "x"),
    ):
        with pytest.raises(PermissionError):
            change()
    assert not (other / "x.txt").exists() and (other / "README.md").is_file()


# ── Which folders, and what they are called ──────────────────────────


def test_each_added_folder_gets_a_name_and_the_project_does_not(space):
    ops, project, other, _private = space

    ops.set_extra_roots([other, project])  # the project, mid-swap, is not an extra

    assert ops.extra_folders() == {"../pathfinder": other.resolve()}


def test_two_folders_with_one_name_are_told_apart(tmp_path):
    project, first, second = tmp_path / "p", tmp_path / "a" / "api", tmp_path / "b" / "API"
    for folder in (project, first, second):
        folder.mkdir(parents=True)
    (first / "one.txt").write_text("first\n", encoding="utf-8")
    (second / "two.txt").write_text("second\n", encoding="utf-8")
    ops = FileOperations(EventBus())
    ops.set_project_root(project)
    ops.set_extra_roots([first, second])

    assert list(ops.extra_folders()) == ["../api", "../API-2"]
    assert ops.read("../api/one.txt") == "first\n"
    assert ops.read("../API-2/two.txt") == "second\n"
    with pytest.raises(FileNotFoundError):
        ops.read("../API/two.txt")  # "API" alone is the first one's name, in capitals


def test_a_folder_that_no_longer_exists_is_not_offered(space):
    ops, _project, other, _private = space
    gone = other.parent / "gone"

    ops.set_extra_roots([gone, other])

    assert list(ops.extra_folders()) == ["../pathfinder"]


def test_a_project_folder_with_the_same_spelling_is_not_shadowed(space):
    """``sub/../x`` and plain project paths never go to an added folder."""
    ops, project, *_ = space
    (project / "pathfinder").mkdir()
    (project / "pathfinder" / "README.md").write_text("the lab's own\n", encoding="utf-8")

    assert ops.read("pathfinder/README.md") == "the lab's own\n"
    with pytest.raises(PermissionError):
        ops.read("pathfinder/../../pathfinder/README.md")


def test_a_file_in_the_project_is_the_projects_even_inside_an_added_parent(tmp_path):
    """Adding the parent folder must not make project files read-only-by-name."""
    parent = tmp_path / "work"
    project = parent / "app"
    project.mkdir(parents=True)
    ops = FileOperations(EventBus())
    ops.set_project_root(project)
    ops.set_extra_roots([parent])

    ops.write(str(project / "a.txt"), "hi")

    assert (project / "a.txt").read_text(encoding="utf-8") == "hi"
    # Named by its full path it is still shown as the project's file,
    # not as one in the folder above.
    assert ops.readable_path(str(project / "a.txt"))[1:] == ("a.txt", "a.txt")
    assert not ops.in_extra_folder(str(project / "a.txt"))


# ── The model is told ────────────────────────────────────────────────


def test_the_prompt_names_the_folders_and_what_can_be_done_with_them(space):
    ops, project, *_ = space
    builder = ContextBuilder(project)
    builder.set_extra_folders(list(ops.extra_folders()))

    prompt = builder.build_system_prompt()

    assert "`../pathfinder`" in prompt and "../pathfinder/README.md" in prompt
    assert "file_read, list_directory and file_search" in prompt
    assert "cannot change them" in prompt and "Set as Project" in prompt


def test_the_prompt_never_carries_where_the_folder_is(space):
    """The path holds the home directory, and with it the user's name."""
    ops, project, other, _private = space
    builder = ContextBuilder(project)
    builder.set_extra_folders(list(ops.extra_folders()))

    prompt = builder.build_system_prompt()

    assert str(other) not in prompt and str(other.parent) not in prompt
    assert "elsewhere" not in prompt


def test_with_no_added_folders_the_prompt_says_nothing_of_them(space):
    _ops, project, *_ = space

    prompt = ContextBuilder(project).build_system_prompt()

    assert "Other folders open in the Explorer" not in prompt


async def test_the_refusals_do_not_carry_the_location_either(space):
    ops, project, other, _private = space

    refused = await file_write(
        Sandbox(project), ops, {"path": "../pathfinder/x.py", "content": "x = 1\n"}
    )
    missed = await file_read(ops, {"path": "../private/notes.txt"})

    assert str(other.parent) not in refused + missed


def test_path_is_a_name_not_a_place(space):
    """``../pathfinder`` is not beside the project on disk at all."""
    _ops, project, other, _private = space

    assert not (project.parent / "pathfinder").exists()
    assert Path(other).parent.name == "elsewhere"


@_NEEDS_SYMLINKS
async def test_tree_and_search_skip_nested_links(space):
    ops, _, other, private = space
    nested = other / "src"
    (nested / "escape").symlink_to(private, target_is_directory=True)
    (nested / "alias.txt").symlink_to(private / "notes.txt")
    (nested / "loop").symlink_to(other, target_is_directory=True)
    listing = await list_directory(ops, {"path": "../pathfinder", "depth": 8})
    for name in ("escape", "alias.txt", "loop", "notes.txt"):
        assert name not in listing
    assert "planner.py" in listing
    assert ops.search("not shared", "../pathfinder") == []
    for tool in (file_search, list_directory):
        result = await tool(ops, {"path": "../pathfinder/src/escape", "pattern": "not shared"})
        assert result.startswith("Error:") and "symlink" in result


@pytest.mark.parametrize("prefix", ["", "../pathfinder/"])
async def test_hidden_and_allowed_paths_agree_across_tools(space, prefix):
    ops, project, other, _ = space
    root = other if prefix else project
    marker = "shared visibility test"
    for name in (
        ".env",
        "nested/.git/config",
        "nested/.private/notes.txt",
        "nested/id_rsa",
        ".github/workflows/ci.yml",
        "github/workflows/ci.yml",
    ):
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(marker, encoding="utf-8")
    path = prefix or "."
    listing = await list_directory(ops, {"path": path, "depth": 5})
    assert ".github" in listing and "ci.yml" in listing
    for name in (".env", "config", ".private", "notes.txt", "id_rsa"):
        assert name not in listing
    expected = [prefix + ".github/workflows/ci.yml", prefix + "github/workflows/ci.yml"]
    assert sorted(r["file"] for r in ops.search(marker, path)) == expected
    found = await file_search(ops, {"path": path, "pattern": marker})
    assert sorted(found.splitlines()) == expected
    for name in expected:
        assert await file_read(ops, {"path": name}) == marker
    for tool in (list_directory, file_search, file_read):
        path = prefix + "nested/.private" + ("/notes.txt" if tool is file_read else "")
        result = await tool(ops, {"path": path, "pattern": marker})
        assert result.startswith("Error:") and "hidden directory" in result


@pytest.mark.parametrize(
    "path", ["missing", "README.md", "../pathfinder/missing", "../pathfinder/README.md"]
)
async def test_invalid_search_scope_never_widens(space, path):
    ops, *_ = space
    with pytest.raises(NotADirectoryError):
        ops.search("todo", path)
    with pytest.raises(NotADirectoryError):
        await ops.search_async("todo", path)
    assert (
        await file_search(ops, {"path": path, "pattern": "todo"})
        == f"Error: Not a directory: {path}"
    )


async def test_search_preserves_chunk_boundary_matches_and_limits(space):
    ops, _, other, _ = space
    text = "x" * 65535 + "café"
    (other / "long.txt").write_text(text, encoding="utf-8")
    assert await ops.search_async("café", "../pathfinder") == [{"file": "../pathfinder/long.txt"}]
    assert len(ops.search("todo", "../pathfinder", max_results=1)) == 1
    assert ops.search("todo", "../pathfinder", max_results=0) == []


def test_search_does_not_open_blocked_files(space, monkeypatch):
    ops, _, other, _ = space
    (other / ".env").write_text("todo", encoding="utf-8")
    (other / "docs" / "credentials.json").write_text("todo", encoding="utf-8")
    opened = []
    original = Path.open

    def record(file, *args, **kwargs):
        opened.append(file.name)
        return original(file, *args, **kwargs)

    monkeypatch.setattr(Path, "open", record)
    ops.search("todo", "../pathfinder")
    assert "planner.py" in opened
    assert ".env" not in opened and "credentials.json" not in opened


def test_old_handle_cannot_be_reassigned_to_a_new_folder(space):
    ops, _, other, private = space
    replacement = private / other.name.upper()
    replacement.mkdir()
    ops.set_extra_roots([])
    ops.set_extra_roots([replacement])
    assert ops.extra_folders() == {"../PATHFINDER-2": replacement.resolve()}
    with pytest.raises(PermissionError):
        ops.list_dir("../pathfinder")
