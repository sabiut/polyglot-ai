"""Which files may be sent to a provider (``core/context_files.py``).

The system prompt's file gatherer, the search index and ``@path`` in a
message each had their own idea of this. The gatherer followed a link
out of the project; ``@path`` read anything, ``.env`` included.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from polyglot_ai.core.ai.context import ContextBuilder
from polyglot_ai.core.context_files import (
    MENTION_MAX_CHARS,
    may_enter_context,
    read_mentioned,
)
from polyglot_ai.core.indexer import ProjectIndexer

_KEY = "sk-" + "a1B2c3D4e5" * 3


@pytest.fixture
def project(tmp_path):
    """A project, and a folder next to it that is none of its business."""
    root = tmp_path / "project"
    outside = tmp_path / "outside"
    (root / "src").mkdir(parents=True)
    (outside / "more").mkdir(parents=True)
    # Written as it is compared: a file named with @path is sent as it
    # is on disk, and Windows would otherwise end this line with \r\n.
    (root / "src" / "main.py").write_text("INSIDE = 1\n", newline="\n")
    (outside / "notes.py").write_text("OUTSIDE_FILE = 1\n")
    (outside / "more" / "deep.py").write_text("OUTSIDE_FOLDER = 1\n")
    return root


# ── Files gathered without being asked for ───────────────────────────


def test_a_link_to_a_file_outside_the_project_is_not_followed(project):
    os.symlink(project.parent / "outside" / "notes.py", project / "src" / "link.py")

    prompt = ContextBuilder(project).build_system_prompt()

    assert "INSIDE = 1" in prompt
    assert "OUTSIDE_FILE" not in prompt


def test_a_link_to_a_folder_outside_the_project_is_not_walked(project):
    os.symlink(project.parent / "outside" / "more", project / "vendored")

    prompt = ContextBuilder(project).build_system_prompt()

    assert "OUTSIDE_FOLDER" not in prompt
    # Not its contents, and not the names of what is in it either.
    assert "deep.py" not in prompt


def test_a_linked_readme_is_not_read_as_one_of_the_named_files(project):
    (project.parent / "outside" / "README.md").write_text("OUTSIDE_README\n")
    os.symlink(project.parent / "outside" / "README.md", project / "README.md")

    assert "OUTSIDE_README" not in ContextBuilder(project).build_system_prompt()


def test_a_file_that_became_a_link_after_indexing_is_not_sent(project):
    """The index is as old as its last build; the file is checked when read."""
    target = project / "src" / "billing.py"
    target.write_text("def billing_total(): return 1\n")
    for n in range(4):  # a word is only worth something if most files lack it
        (project / "src" / f"other{n}.py").write_text(f"OTHER_{n} = {n}\n")
    indexer = ProjectIndexer()
    asyncio.run(indexer.build_index(project))
    builder = ContextBuilder(project)
    builder.set_indexer(indexer)
    assert "RELEVANT FILES" in builder.build_augmented_prompt("billing_total")

    target.unlink()
    os.symlink(project.parent / "outside" / "notes.py", target)

    assert "OUTSIDE_FILE" not in builder.build_augmented_prompt("billing_total")


def test_the_index_and_the_prompt_agree_on_what_may_be_sent(project):
    os.symlink(project.parent / "outside" / "notes.py", project / "src" / "link.py")
    (project / ".env").write_text("TOKEN=x\n")
    (project / "node_modules").mkdir()
    (project / "node_modules" / "lib.js").write_text("x\n")
    (project / "src" / "logo.png").write_bytes(b"\x89PNG")

    allowed = {
        p.relative_to(project).as_posix()
        for p in project.rglob("*")
        if may_enter_context(p, project)
    }
    indexer = ProjectIndexer()
    asyncio.run(indexer.build_index(project))

    assert allowed == indexer._files == {"src/main.py"}
    assert [p.name for p in ContextBuilder(project)._walk_files(project)] == ["main.py"]


# ── Files named with @path ───────────────────────────────────────────


def test_a_file_in_the_project_is_read(project):
    assert read_mentioned(project, "src/main.py") == ("INSIDE = 1\n", "")


@pytest.mark.parametrize("path", ["../outside/notes.py", "src/../../outside/notes.py"])
def test_a_path_that_climbs_out_of_the_project_is_refused(project, path):
    assert read_mentioned(project, path) == (None, "it is outside the project")


def test_an_absolute_path_is_refused(project):
    outside = project.parent / "outside" / "notes.py"

    assert read_mentioned(project, str(outside)) == (None, "it is outside the project")


def test_a_link_out_of_the_project_is_refused(project):
    os.symlink(project.parent / "outside" / "notes.py", project / "link.py")

    assert read_mentioned(project, "link.py") == (None, "it is outside the project")


@pytest.mark.parametrize("name", [".env", "id_rsa", "server.pem"])
def test_a_secrets_file_is_refused_by_its_name(project, name):
    (project / name).write_text("nothing much\n")

    text, why = read_mentioned(project, name)

    assert text is None and "secrets" in why


def test_a_file_with_a_key_in_it_is_refused(project):
    (project / "settings.py").write_text(f'API = "{_KEY}"\n')

    text, why = read_mentioned(project, "settings.py")

    assert text is None and "password or key" in why


def test_a_key_far_down_a_long_file_is_still_found(project):
    (project / "long.py").write_text("x = 1\n" * 20_000 + f'API = "{_KEY}"\n')

    assert read_mentioned(project, "long.py")[0] is None


def test_a_binary_file_is_refused(project):
    (project / "app.bin").write_bytes(b"\x7fELF\x00\x00\x01")

    assert read_mentioned(project, "app.bin") == (None, "it is not a text file")


def test_a_very_large_file_is_cut_and_says_so(project):
    (project / "big.txt").write_text("line of text\n" * 40_000)

    text, note = read_mentioned(project, "big.txt")

    assert text.endswith("... (truncated)") and len(text) < MENTION_MAX_CHARS + 50
    assert "first 200,000 characters" in note


def test_a_folder_is_not_a_file(project):
    assert read_mentioned(project, "src") == (None, "it is not a file")
