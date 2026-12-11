"""What a command changed in the project (Agent mode command tracking).

``project_snapshot`` is how edits made by auto-approved commands, such
as formatters, reach the Changes tab: a snapshot before, a comparison
after. Pins what counts as a change and what is deliberately left out.
"""

from __future__ import annotations

import shutil
import subprocess
import sys

import pytest

from polyglot_ai.core.ai.tools import project_snapshot
from polyglot_ai.core.ai.tools.project_snapshot import Edit


@pytest.fixture
def root(tmp_path):
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)
    (project / "src" / "a.py").write_bytes(b"x=1\n")
    (project / "src" / "b.py").write_bytes(b"y = 2\n")
    return project


def test_nothing_changed_reports_nothing(root):
    before = project_snapshot.take(root)

    assert project_snapshot.changed_since(root, before) == []


def test_a_rewritten_file_is_reported_with_both_versions(root):
    before = project_snapshot.take(root)

    (root / "src" / "a.py").write_bytes(b"x = 1\n")

    assert project_snapshot.changed_since(root, before) == [Edit("src/a.py", b"x=1\n", b"x = 1\n")]


def test_a_created_file_has_no_original(root):
    before = project_snapshot.take(root)

    (root / "src" / "new.py").write_bytes(b"z = 3\n")

    assert project_snapshot.changed_since(root, before) == [Edit("src/new.py", None, b"z = 3\n")]


def test_a_file_rewritten_with_the_same_bytes_is_not_a_change(root):
    before = project_snapshot.take(root)

    (root / "src" / "b.py").write_bytes(b"y = 2\n")

    assert project_snapshot.changed_since(root, before) == []


def test_line_endings_are_kept_exactly(root):
    (root / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
    before = project_snapshot.take(root)

    (root / "crlf.txt").write_bytes(b"one\ntwo\n")

    assert project_snapshot.changed_since(root, before) == [
        Edit("crlf.txt", b"one\r\ntwo\r\n", b"one\ntwo\n")
    ]


@pytest.mark.parametrize("folder", ["node_modules", ".venv", "__pycache__", "dist", ".git"])
def test_dependency_build_and_cache_folders_are_skipped(root, folder):
    (root / folder).mkdir()
    (root / folder / "f.txt").write_bytes(b"old\n")
    before = project_snapshot.take(root)

    (root / folder / "f.txt").write_bytes(b"new\n")
    (root / folder / "created.txt").write_bytes(b"new\n")

    assert project_snapshot.changed_since(root, before) == []


def test_binary_files_are_left_out(root):
    (root / "data.bin").write_bytes(b"\x00\x01old")
    before = project_snapshot.take(root)

    (root / "data.bin").write_bytes(b"\x00\x01new")
    (root / ".coverage").write_bytes(b"SQLite format 3\x00")

    assert project_snapshot.changed_since(root, before) == []


def test_a_changed_file_too_large_to_keep_is_reported_without_content(root, monkeypatch):
    monkeypatch.setattr(project_snapshot, "MAX_FILE_BYTES", 16)
    (root / "big.txt").write_bytes(b"a" * 100)
    before = project_snapshot.take(root)

    (root / "big.txt").write_bytes(b"b" * 120)
    (root / "src" / "a.py").write_bytes(b"x = 1\n")

    assert project_snapshot.changed_since(root, before) == [
        Edit("big.txt", None, None),
        Edit("src/a.py", b"x=1\n", b"x = 1\n"),
    ]


def test_content_past_the_total_budget_is_not_kept(root, monkeypatch):
    monkeypatch.setattr(project_snapshot, "MAX_TOTAL_BYTES", 5)

    snapshot = project_snapshot.take(root)

    kept = [rel for rel, entry in snapshot.items() if entry.content is not None]
    assert len(kept) == 1  # the first 4-byte file fits, the 6-byte one doesn't
    assert set(snapshot) == {"src/a.py", "src/b.py"}


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_symlinks_are_not_followed(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"old\n")
    (root / "link").symlink_to(outside, target_is_directory=True)
    before = project_snapshot.take(root)

    (outside / "secret.txt").write_bytes(b"new\n")

    assert "link/secret.txt" not in before
    assert project_snapshot.changed_since(root, before) == []


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_files_git_ignores_are_left_out_but_tracked_ones_never_are(root):
    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=root,
            check=True,
            capture_output=True,
        )

    (root / ".gitignore").write_bytes(b"*.log\ngenerated.py\n")
    (root / "generated.py").write_bytes(b"old\n")
    git("init", "-q")
    git("add", "-f", ".gitignore", "generated.py", "src")
    git("commit", "-q", "-m", "init")
    before = project_snapshot.take(root)

    (root / "run.log").write_bytes(b"noise\n")  # ignored, untracked
    (root / "generated.py").write_bytes(b"new\n")  # matches a pattern but is tracked
    (root / "src" / "a.py").write_bytes(b"x = 1\n")

    assert project_snapshot.changed_since(root, before) == [
        Edit("generated.py", b"old\n", b"new\n"),
        Edit("src/a.py", b"x=1\n", b"x = 1\n"),
    ]


def test_a_same_size_rewrite_right_after_the_snapshot_is_still_seen(root):
    """File times move with the clock tick, so the stamp can stand still."""
    import os

    target = root / "src" / "a.py"
    before = project_snapshot.take(root)
    stamp = target.stat()

    target.write_bytes(b"x=9\n")  # same size
    os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))  # same time

    assert project_snapshot.changed_since(root, before) == [Edit("src/a.py", b"x=1\n", b"x=9\n")]


# ── The user's own saves ────────────────────────────────────────────


def test_a_file_that_still_holds_the_users_save_is_theirs():
    edits = [Edit("mine.py", b"draft", b"saved"), Edit("a.py", b"x=1", b"x = 1")]

    kept = project_snapshot.without_user_saves(edits, {"mine.py": b"saved"})

    assert kept == [Edit("a.py", b"x=1", b"x = 1")]


def test_a_command_edit_after_the_save_starts_from_the_save():
    edits = [Edit("mine.py", b"draft", b"formatted")]

    kept = project_snapshot.without_user_saves(edits, {"mine.py": b"saved"})

    assert kept == [Edit("mine.py", b"saved", b"formatted")]


def test_a_save_whose_content_is_unknown_is_left_out():
    edits = [Edit("big.sql", b"old", b"new"), Edit("huge.sql", None, None)]

    assert project_snapshot.without_user_saves(edits, {"big.sql": None, "huge.sql": b"x"}) == []


def test_no_saves_changes_nothing():
    edits = [Edit("a.py", b"x=1", b"x = 1")]

    assert project_snapshot.without_user_saves(edits, {}) is edits
