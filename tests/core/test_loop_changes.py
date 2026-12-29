"""What a review loop changed: snapshots and the diff between them.

Pinned here, against real git in temporary folders: new untracked files
are included; work left uncommitted before the loop is not; the user's
staging area, branch and files are left alone; secret files are named
but withheld and secrets in other files are redacted; a folder inside a
repository gets paths relative to itself; a folder that isn't a
repository is tracked privately without its dependency folders; and a
diff too large for one request is cut with the left-out files named.
"""

from __future__ import annotations

import os
import shutil
import sys
import subprocess

import pytest

from polyglot_ai.core.review.loop_changes import ChangeTracker, Changes, FileChange, TrackingError

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _git(repo, *args) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "core.autocrlf", "false")
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return root


async def _tracker(root, tmp_path, name="store"):
    return await ChangeTracker.open(root, tmp_path / name)


@pytest.mark.asyncio
async def test_new_files_are_included_and_earlier_work_is_not(repo, tmp_path):
    (repo / "earlier.py").write_text("the user's own work\n", encoding="utf-8")
    tracker = await _tracker(repo, tmp_path)
    base = await tracker.snapshot()

    (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "new.py").write_text("print(1)\n", encoding="utf-8")
    changes = await tracker.changes(base, await tracker.snapshot())

    assert {(f.status, f.path) for f in changes.files} == {
        ("modified", "a.py"),
        ("added", "new.py"),
    }
    assert "+x = 2" in changes.patches["a.py"]
    assert "+print(1)" in changes.patches["new.py"]
    assert "earlier.py" not in changes.paths


@pytest.mark.asyncio
async def test_the_users_repository_is_left_alone(repo, tmp_path):
    (repo / "staged.py").write_text("s\n", encoding="utf-8")
    _git(repo, "add", "staged.py")
    before = _git(repo, "status", "--porcelain")
    tracker = await _tracker(repo, tmp_path)

    base = await tracker.snapshot()
    (repo / "new.py").write_text("n\n", encoding="utf-8")
    await tracker.changes(base, await tracker.snapshot())

    after = _git(repo, "status", "--porcelain")
    assert after.replace("?? new.py\n", "") == before
    assert _git(repo, "diff", "--cached", "--name-only").split() == ["staged.py"]


@pytest.mark.asyncio
async def test_each_round_sees_only_what_changed_since_the_last(repo, tmp_path):
    tracker = await _tracker(repo, tmp_path)
    first = await tracker.snapshot()
    (repo / "one.py").write_text("1\n", encoding="utf-8")
    second = await tracker.snapshot()
    (repo / "two.py").write_text("2\n", encoding="utf-8")
    third = await tracker.snapshot()

    assert (await tracker.changes(second, third)).paths == {"two.py"}
    assert (await tracker.changes(first, third)).paths == {"one.py", "two.py"}
    assert (await tracker.changes(third, third)).empty


@pytest.mark.asyncio
async def test_deleted_and_renamed_files(repo, tmp_path):
    (repo / "keep.py").write_text("line\n" * 20, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "more")
    tracker = await _tracker(repo, tmp_path)
    base = await tracker.snapshot()

    (repo / "a.py").unlink()
    (repo / "keep.py").rename(repo / "kept.py")
    changes = await tracker.changes(base, await tracker.snapshot())

    statuses = {f.path: (f.status, f.old_path) for f in changes.files}
    assert statuses["a.py"] == ("deleted", None)
    assert statuses["kept.py"] == ("renamed", "keep.py")


@pytest.mark.asyncio
async def test_secret_files_are_withheld_and_secrets_redacted(repo, tmp_path):
    tracker = await _tracker(repo, tmp_path)
    base = await tracker.snapshot()
    key = "sk-" + "a1B2c3D4" * 6
    (repo / ".env").write_text(f"OPENAI_API_KEY={key}\n", encoding="utf-8")
    (repo / "config.py").write_text(f'API_KEY = "{key}"\n', encoding="utf-8")

    changes = await tracker.changes(base, await tracker.snapshot())

    assert ".env" in changes.paths
    assert "withheld" in changes.patches[".env"]
    assert key not in changes.patches[".env"]
    assert key not in changes.patches["config.py"]


@pytest.mark.asyncio
async def test_a_folder_inside_a_repository_gets_its_own_paths(repo, tmp_path):
    (repo / "app").mkdir()
    (repo / "app" / "main.py").write_text("m\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "app")
    tracker = await _tracker(repo / "app", tmp_path)
    base = await tracker.snapshot()

    (repo / "app" / "main.py").write_text("m2\n", encoding="utf-8")
    (repo / "outside.py").write_text("o\n", encoding="utf-8")
    changes = await tracker.changes(base, await tracker.snapshot())

    assert changes.paths == {"main.py"}


@pytest.mark.asyncio
async def test_a_repository_without_commits(tmp_path):
    root = tmp_path / "fresh"
    root.mkdir()
    _git(root, "init", "-q")
    tracker = await _tracker(root, tmp_path)
    base = await tracker.snapshot()
    (root / "first.py").write_text("f\n", encoding="utf-8")

    changes = await tracker.changes(base, await tracker.snapshot())

    assert changes.paths == {"first.py"}


@pytest.mark.asyncio
async def test_a_plain_folder_is_tracked_privately(tmp_path):
    root = tmp_path / "plain"
    root.mkdir()
    (root / "notes.txt").write_text("a\n", encoding="utf-8")
    tracker = await _tracker(root, tmp_path)
    assert tracker.private
    base = await tracker.snapshot()

    (root / "notes.txt").write_text("b\n", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "lib.js").write_text("x\n", encoding="utf-8")
    changes = await tracker.changes(base, await tracker.snapshot())

    assert changes.paths == {"notes.txt"}
    assert not (root / ".git").exists()
    tracker.close()
    assert not (tmp_path / "store").exists()


@pytest.mark.asyncio
async def test_a_missing_folder_cannot_be_tracked(tmp_path):
    with pytest.raises(TrackingError, match="doesn't exist"):
        await _tracker(tmp_path / "nowhere", tmp_path)


@pytest.mark.asyncio
async def test_without_git_the_reason_is_given(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    root = tmp_path / "plain"
    root.mkdir()
    tracker = await _tracker(root, tmp_path)
    first = await tracker.snapshot()
    (root / "file").write_text("hello")
    assert (await tracker.changes(first, await tracker.snapshot())).paths == {"file"}
    (root / ".git").mkdir()
    with pytest.raises(TrackingError, match="Git is needed"):
        await _tracker(root, tmp_path)


# ── Rendering for the reviewer ──────────────────────────────────────


def _changes(sizes: dict[str, int]) -> Changes:
    return Changes(
        files=[FileChange("modified", path) for path in sizes],
        patches={
            path: f"diff --git a/{path} b/{path}\n" + "+" * size for path, size in sizes.items()
        },
    )


def test_a_diff_that_fits_is_shown_whole():
    changes = _changes({"a.py": 100, "b.py": 100})
    text = changes.render(10_000)
    assert "a.py" in text and "b.py" in text
    assert "not shown" not in text


def test_a_diff_too_large_names_what_it_leaves_out():
    changes = _changes({"small.py": 100, "huge.py": 50_000})
    text = changes.render(5_000)
    assert len(text) <= 5_000
    assert "+" * 100 in text
    assert "huge.py" in text.split("loop_changes")[-1]
    assert changes.for_path("huge.py").startswith("diff --git")
    assert changes.for_path("./small.py") is not None


@pytest.mark.asyncio
async def test_snapshots_never_write_git_objects_or_store_secret_contents(repo, tmp_path):
    before = _git(repo, "count-objects", "-v")
    tracker = await _tracker(repo, tmp_path)
    base = await tracker.snapshot()
    (repo / ".env").write_text("SECRET_PLAIN_TEXT")
    (repo / "deep/.ssh").mkdir(parents=True)
    (repo / "deep/.ssh/id").write_text("SECRET_PLAIN_TEXT")
    path = ".github/workflows/ci.yml"
    (repo / path).parent.mkdir(parents=True)
    key = "sk-" + "a1B2c3D4" * 6
    (repo / path).write_text("run: echo hi\n# " + key)
    (repo / "link").symlink_to(repo / ".env")
    changes = await tracker.changes(base, await tracker.snapshot())
    assert "echo hi" in changes.for_path("./" + path)
    assert "link" not in changes.paths
    assert _git(repo, "count-objects", "-v") == before
    for entry in tracker.store.iterdir():
        assert b"SECRET_PLAIN_TEXT" not in entry.read_bytes()
        assert key.encode() not in entry.read_bytes()


def test_expiration_only_removes_old_loop_stores(tmp_path):
    import os
    from polyglot_ai.core.review.loop_changes import prune_stores

    old = tmp_path / ("1" * 32)
    new = tmp_path / ("2" * 32)
    other = tmp_path / "other"
    for folder in (old, new, other):
        folder.mkdir()
    for folder in (old, other):
        os.utime(folder, (1, 1))
    prune_stores(tmp_path)
    assert not old.exists() and new.exists() and other.exists()


# ── The app's own backups ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_apps_backup_folders_are_never_part_of_the_changes(repo, tmp_path):
    tracker = await _tracker(repo, tmp_path)
    base = await tracker.snapshot()

    backups = repo / "src" / ".polyglot-backups"
    backups.mkdir(parents=True)
    (backups / "a.py.20260101_120000.bak").write_text("old secret\n", encoding="utf-8")
    (repo / "a.py").write_text("x = 3\n", encoding="utf-8")
    changes = await tracker.changes(base, await tracker.snapshot())

    assert changes.paths == {"a.py"}


@pytest.mark.asyncio
async def test_backups_are_left_out_of_a_plain_folder_too(tmp_path):
    root = tmp_path / "plain"
    (root / ".polyglot-backups").mkdir(parents=True)
    tracker = await _tracker(root, tmp_path)
    base = await tracker.snapshot()
    (root / ".polyglot-backups" / "f.bak").write_text("b\n", encoding="utf-8")

    assert (await tracker.changes(base, await tracker.snapshot())).empty


def test_a_backup_folder_ignores_itself_in_git(repo):
    """``git add -A`` (the AI's commit tool) used to commit backups, old secrets and all."""
    from polyglot_ai.core.ai.code_applier import _create_backup

    backup = _create_backup(repo / "a.py")

    assert backup is not None and backup.is_file()
    assert (backup.parent / ".gitignore").read_text(encoding="utf-8").strip().endswith("*")
    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == ""
    _git(repo, "add", "-A")
    assert _git(repo, "diff", "--cached", "--name-only") == ""


def test_an_existing_ignore_file_in_a_backup_folder_is_kept(repo):
    from polyglot_ai.core.ai.code_applier import _create_backup

    folder = repo / ".polyglot-backups"
    folder.mkdir()
    (folder / ".gitignore").write_text("mine\n", encoding="utf-8")

    _create_backup(repo / "a.py")

    assert (folder / ".gitignore").read_text(encoding="utf-8").startswith("mine\n")
    assert list(folder.glob("*.bak"))
    _git(repo, "add", "-A")
    assert _git(repo, "diff", "--cached", "--name-only") == ""


# ── Review from the last commit ─────────────────────────────────────


@pytest.mark.asyncio
async def test_the_last_commit_includes_work_left_uncommitted_before_the_loop(repo, tmp_path):
    (repo / "b.py").write_text("b = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "b")
    # Before the loop: one edited, one staged, one deleted, one new file.
    (repo / "a.py").write_text("x = 9\n", encoding="utf-8")
    (repo / "staged.py").write_text("s\n", encoding="utf-8")
    _git(repo, "add", "staged.py")
    (repo / "b.py").unlink()
    (repo / "new.py").write_text("n\n", encoding="utf-8")
    tracker = await _tracker(repo, tmp_path)

    current = await tracker.snapshot()
    committed = await tracker.committed_snapshot(current)
    changes = await tracker.changes(committed, current)

    assert {(f.status, f.path) for f in changes.files} == {
        ("modified", "a.py"),
        ("added", "staged.py"),
        ("deleted", "b.py"),
        ("added", "new.py"),
    }
    assert "-x = 1" in changes.patches["a.py"] and "+x = 9" in changes.patches["a.py"]


@pytest.mark.asyncio
async def test_a_clean_tree_matches_its_last_commit(repo, tmp_path):
    tracker = await _tracker(repo, tmp_path)
    current = await tracker.snapshot()

    assert (await tracker.changes(await tracker.committed_snapshot(current), current)).empty


@pytest.mark.asyncio
async def test_the_last_commit_of_a_folder_inside_a_repository(repo, tmp_path):
    (repo / "app").mkdir()
    (repo / "app" / "main.py").write_text("m\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "app")
    (repo / "app" / "main.py").write_text("m2\n", encoding="utf-8")
    (repo / "a.py").write_text("outside\n", encoding="utf-8")
    tracker = await _tracker(repo / "app", tmp_path)

    current = await tracker.snapshot()
    changes = await tracker.changes(await tracker.committed_snapshot(current), current)

    assert changes.paths == {"main.py"}


@pytest.mark.asyncio
async def test_secrets_in_the_last_commit_stay_withheld(repo, tmp_path):
    key = "sk-" + "Q9w8E7r6" * 6
    (repo / ".env").write_text(f"KEY={key}\n", encoding="utf-8")
    (repo / "conf.py").write_text(f'TOKEN = "{key}"\n', encoding="utf-8")
    _git(repo, "add", "-f", ".")
    _git(repo, "commit", "-qm", "secrets")
    (repo / ".env").write_text("KEY=other\n", encoding="utf-8")
    (repo / "conf.py").write_text("TOKEN = None\n", encoding="utf-8")
    tracker = await _tracker(repo, tmp_path)

    current = await tracker.snapshot()
    changes = await tracker.changes(await tracker.committed_snapshot(current), current)

    assert key not in "".join(changes.patches.values())
    assert "withheld" in changes.patches[".env"]


@pytest.mark.asyncio
async def test_a_repository_without_commits_has_everything_new(tmp_path):
    root = tmp_path / "fresh"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "first.py").write_text("f\n", encoding="utf-8")
    tracker = await _tracker(root, tmp_path)

    current = await tracker.snapshot()
    changes = await tracker.changes(await tracker.committed_snapshot(current), current)

    assert changes.paths == {"first.py"}


@pytest.mark.asyncio
async def test_a_plain_folder_has_no_last_commit(tmp_path):
    root = tmp_path / "plain"
    root.mkdir()
    tracker = await _tracker(root, tmp_path)

    with pytest.raises(TrackingError, match="isn't a Git repository"):
        await tracker.committed_snapshot(await tracker.snapshot())


@pytest.mark.asyncio
async def test_backups_committed_in_the_past_dont_show_as_deleted(repo, tmp_path):
    folder = repo / ".polyglot-backups"
    folder.mkdir()
    (folder / "a.py.bak").write_text("old\n", encoding="utf-8")
    _git(repo, "add", "-f", ".polyglot-backups/a.py.bak")
    _git(repo, "commit", "-qm", "oops, backups")
    tracker = await _tracker(repo, tmp_path)

    current = await tracker.snapshot()
    assert (await tracker.changes(await tracker.committed_snapshot(current), current)).empty


@pytest.mark.asyncio
async def test_an_unchanged_secret_file_isnt_reported_as_changed(repo, tmp_path):
    (repo / ".env").write_text("KEY=1\n", encoding="utf-8")
    _git(repo, "add", "-f", ".env")
    _git(repo, "commit", "-qm", "env")
    tracker = await _tracker(repo, tmp_path)

    current = await tracker.snapshot()
    assert (await tracker.changes(await tracker.committed_snapshot(current), current)).empty


@pytest.mark.asyncio
async def test_committed_symlink_is_not_a_deleted_file(repo, tmp_path):
    link = repo / "shortcut"
    link.symlink_to("a.py")
    _git(repo, "add", "shortcut")
    _git(repo, "commit", "-qm", "shortcut")
    tracker = await _tracker(repo, tmp_path)
    current = await tracker.snapshot()
    committed = await tracker.committed_snapshot(current)
    assert (await tracker.changes(committed, current)).empty
    link.unlink()
    link.write_text("regular now")
    changes = await tracker.changes(committed, await tracker.snapshot())
    assert [(f.path, f.status) for f in changes.files] == [("shortcut", "added")]


def test_backup_ignore_overrides_negation_only_once(repo):
    from polyglot_ai.core.ai.code_applier import _create_backup

    folder = repo / ".polyglot-backups"
    folder.mkdir()
    marker = folder / ".gitignore"
    marker.write_bytes(b"*\n!*.bak")  # bytes: text mode writes \r\n on Windows
    assert _create_backup(repo / "a.py")
    rules = marker.read_bytes()
    assert rules.startswith(b"*\n!*.bak\n")
    assert _create_backup(repo / "a.py")
    assert marker.read_bytes() == rules
    _git(repo, "add", "-A")
    assert not _git(repo, "diff", "--cached", "--name-only")


@pytest.mark.parametrize("failure", ["marker", "git", "symlink"])
def test_backup_skipped_when_exclusion_is_not_safe(repo, tmp_path, monkeypatch, failure):
    from polyglot_ai.core.ai.code_applier import _create_backup

    folder = repo / ".polyglot-backups"
    folder.mkdir()
    marker = folder / ".gitignore"
    if failure == "marker":
        marker.mkdir()
    elif failure == "symlink":
        marker.symlink_to(tmp_path / "unrelated")
    else:
        monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 1))
    assert _create_backup(repo / "a.py") is None
    assert not list(folder.glob("*.bak"))
    assert not (tmp_path / "unrelated").exists()


# ── Found in review: what Git doesn't list, line endings, odd files ─


def _init(root):
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")


@pytest.mark.asyncio
async def test_changes_inside_a_nested_repository_are_seen(repo, tmp_path):
    nested = repo / "vendor" / "lib"
    _init(nested)
    (nested / "code.py").write_text("v = 1\n", encoding="utf-8")
    tracker = await _tracker(repo, tmp_path)
    base = await tracker.snapshot()

    (nested / "code.py").write_text("v = 2\n", encoding="utf-8")
    changes = await tracker.changes(base, await tracker.snapshot())

    assert changes.paths == {"vendor/lib/code.py"}


@pytest.mark.asyncio
async def test_a_submodule_is_named_as_skipped_not_silently_empty(repo, tmp_path):
    sub = repo / "sub"
    _init(sub)
    (sub / "s.py").write_text("s\n", encoding="utf-8")
    _git(sub, "add", ".")
    _git(sub, "commit", "-qm", "s")
    _git(repo, "add", "sub")  # a gitlink, as a submodule is
    _git(repo, "commit", "-qm", "add sub")
    tracker = await _tracker(repo, tmp_path)

    await tracker.snapshot()

    assert tracker.skipped == {"sub"}


@pytest.mark.asyncio
async def test_a_project_its_parent_repository_ignores_is_tracked_as_a_folder(tmp_path):
    home = tmp_path / "home"
    _init(home)
    (home / ".gitignore").write_text("*\n", encoding="utf-8")
    project = home / "proj"
    project.mkdir()
    (project / "main.py").write_text("m = 1\n", encoding="utf-8")
    tracker = await _tracker(project, tmp_path)
    assert tracker.ignored
    base = await tracker.snapshot()

    (project / "main.py").write_text("m = 2\n", encoding="utf-8")
    changes = await tracker.changes(base, await tracker.snapshot())

    assert changes.paths == {"main.py"}
    with pytest.raises(TrackingError, match="Git ignores this folder"):
        await tracker.committed_snapshot(base)


@pytest.mark.asyncio
async def test_the_last_commit_is_read_with_line_ending_conversion(tmp_path):
    root = tmp_path / "crlf"
    _init(root)
    _git(root, "config", "core.autocrlf", "true")
    (root / "a.txt").write_bytes(b"one\r\ntwo\r\nthree\r\nfour\r\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "crlf")
    (root / "a.txt").write_bytes(b"one\r\ntwo\r\nTHREE\r\nfour\r\n")
    tracker = await _tracker(root, tmp_path)

    current = await tracker.snapshot()
    patch = (await tracker.changes(await tracker.committed_snapshot(current), current)).patches[
        "a.txt"
    ]

    removed = [
        line for line in patch.splitlines() if line.startswith("-") and not line.startswith("---")
    ]
    assert removed == ["-three\r"] or removed == ["-three"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything")
@pytest.mark.asyncio
async def test_an_unreadable_file_is_listed_without_stopping_the_snapshot(repo, tmp_path):
    locked = repo / "root_owned.log"
    locked.write_text("secret-ish\n", encoding="utf-8")
    locked.chmod(0)
    try:
        tracker = await _tracker(repo, tmp_path)
        base = await tracker.snapshot()
        (repo / "a.py").write_text("x = 5\n", encoding="utf-8")
        changes = await tracker.changes(base, await tracker.snapshot())
    finally:
        locked.chmod(0o644)

    assert changes.paths == {"a.py"}


@pytest.mark.asyncio
async def test_a_form_feed_does_not_split_a_line(repo, tmp_path):
    (repo / "m.py").write_text("a = 1\n\f\nb = 2\n", encoding="utf-8")
    tracker = await _tracker(repo, tmp_path)
    base = await tracker.snapshot()
    (repo / "m.py").write_text("a = 1\n\f\nb = 3\n", encoding="utf-8")

    patch = (await tracker.changes(base, await tracker.snapshot())).patches["m.py"]

    assert "No newline at end of file" not in patch
    assert "-b = 2" in patch and "+b = 3" in patch


@pytest.mark.asyncio
@pytest.mark.parametrize("git_parent", [True, False])
async def test_nested_repositories_respect_local_ignores(tmp_path, git_parent):
    root = tmp_path / "project"
    root.mkdir()
    if git_parent:
        _git(root, "init", "-q")
    inner = root / "inner"
    _init(inner)
    (inner / ".gitignore").write_text("private.txt\n")
    tracker = await _tracker(root, tmp_path)
    base = await tracker.snapshot()
    (inner / "private.txt").write_text("do not send")
    (inner / "visible.txt").write_text("public")
    changes = await tracker.changes(base, await tracker.snapshot())
    assert changes.paths == {"inner/visible.txt"}
    assert not any(b"do not send" in f.read_bytes() for f in tracker.store.iterdir())


@pytest.mark.asyncio
async def test_unreadable_file_edit_invalidates_snapshot(repo, tmp_path, monkeypatch):
    locked = repo / "locked.txt"
    locked.write_text("first")
    tracker = await _tracker(repo, tmp_path)
    original = tracker._file_entry

    def read(path, name):
        if path == locked:
            raise PermissionError()
        return original(path, name)

    monkeypatch.setattr(tracker, "_file_entry", read)
    before = await tracker.snapshot()
    assert before == await tracker.snapshot()
    locked.write_text("changed private content")
    after = await tracker.snapshot()
    assert after != before
    changes = await tracker.changes(before, after)
    assert changes.paths == {"locked.txt"}
    assert "unreadable" in changes.for_path("locked.txt")
    assert "private content" not in changes.for_path("locked.txt")


# ── A folder without Git still has ignore rules ─────────────────────


async def test_generated_files_are_ignored_without_git(tmp_path):
    root = tmp_path / "app"
    web = root / "frontend"
    (web / "logs").mkdir(parents=True)
    (root / ".gitignore").write_text(".next/\nnext-env.d.ts\n*.log\n/only-root.txt\n")
    (web / ".gitignore").write_text("!keep.log\n")
    (web / "page.tsx").write_text("page\n")
    tracker = await ChangeTracker.open(root, tmp_path / "store")
    before = await tracker.snapshot()

    (web / ".next" / "types").mkdir(parents=True)
    (web / ".next" / "types" / "routes.d.ts").write_text("generated\n")
    (web / "next-env.d.ts").write_text("generated\n")
    (web / "logs" / "a.log").write_text("noise\n")
    assert await tracker.snapshot() == before

    (web / "logs" / "keep.log").write_text("wanted\n")
    (web / "only-root.txt").write_text("not at the root\n")
    (web / "page.tsx").write_text("changed\n")
    changes = await tracker.changes(before, await tracker.snapshot())
    assert changes.paths == {
        "frontend/logs/keep.log",
        "frontend/only-root.txt",
        "frontend/page.tsx",
    }


async def test_ignore_rules_match_gits_own_answer(tmp_path):
    """The same tree, with and without a repository, lists the same files."""
    rules = "*.tmp\n!a.tmp\nout/\n!out/kept.txt\ndocs/*.md\n**/cache/\n# note\n\\#odd\n"
    names = ["a.tmp", "b.tmp", "out/kept.txt", "docs/x.md", "docs/deep/y.md", "s/cache/z", "#odd"]
    listed = []
    for kind in ("plain", "git"):
        root = tmp_path / kind
        for name in names:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("x\n")
        (root / ".gitignore").write_text(rules)
        if kind == "git":
            subprocess.run(["git", "init", "-q", str(root)], check=True)
        tracker = await ChangeTracker.open(root, tmp_path / f"{kind}-store")
        listed.append(sorted(tracker._paths()))
    assert listed[0] == listed[1]
    assert "a.tmp" in listed[0] and "out/kept.txt" not in listed[0]


async def test_an_unusable_ignore_file_hides_nothing(tmp_path):
    root = tmp_path / "app"
    root.mkdir()
    (root / "a.py").write_text("x\n")
    (root / ".gitignore").mkdir()
    tracker = await ChangeTracker.open(root, tmp_path / "store")
    assert list(tracker._paths()) == ["a.py"]


def test_diffs_are_those_of_difflib():
    import difflib
    import random

    from polyglot_ai.core.review.loop_changes import _unified

    pick = random.Random(3)
    for size in [0, 1, 2, 5, 30, 300] * 40:
        old = [f"{pick.randrange(size + 1)}\n" for _ in range(size)]
        new = [line for line in old if pick.random() > 0.1]
        for _ in range(pick.randrange(4)):
            new.insert(pick.randrange(len(new) + 1), "new\n")
        ours = list(_unified(old, new, "a", "b", float("inf"), lambda: None))
        assert ours == list(difflib.unified_diff(old, new, "a", "b"))


def _applied(old, patch) -> tuple[list[str], list[str]]:
    """What a patch says was there, and what it makes of it, over all of ``old``."""
    import re

    was, now, at = [], [], 0
    for line in patch[2:]:
        if found := re.match(r"@@ -(\d+)(?:,(\d+))? ", line):
            start = int(found[1]) - (found[2] != "0")
            was += old[at:start]
            now += old[at:start]
            at = start
            continue
        if line[0] in " -":
            was.append(line[1:])
            at += 1
        if line[0] in " +":
            now.append(line[1:])
    return was + old[at:], now + old[at:]


def test_a_diff_that_takes_too_long_still_shows_every_change():
    import random

    from polyglot_ai.core.review.loop_changes import _unified

    pick = random.Random(5)
    for size in [0, 1, 2, 5, 30, 300] * 60:
        old = [f"{pick.randrange(3 * size + 1)}\n" for _ in range(size)]
        new = [line for line in old if pick.random() > 0.1]
        for _ in range(pick.randrange(5)):
            new.insert(pick.randrange(len(new) + 1), f"{pick.randrange(9)}\n")
        if pick.random() < 0.2:
            pick.shuffle(new)
        patch = list(_unified(old, new, "a", "b", 0, lambda: None))
        assert _applied(old, patch) == (old, new)


def test_a_long_lock_file_is_still_compared_in_detail():
    from polyglot_ai.core.review.loop_changes import _unified

    old = []
    for i in range(6000):
        old += [f'"pkg{i}": {{\n', f'"version": "{i % 90}"\n', f'"hash": "{i}"\n', '"dev": 1\n']
        old += ["},\n"]
    new = list(old)
    for i in range(0, 6000, 100):
        new[i * 5 + 2] = f'"hash": "new{i}"\n'
    patch = list(_unified(old, new, "a", "b", 0, lambda: None))
    assert sum(line[0] in "+-" for line in patch) == 2 + 2 * 60


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [".env.example", ".env.sample", ".env.template"])
async def test_only_private_template_summary_is_stored(repo, tmp_path, name):
    tracker = await _tracker(repo, tmp_path)
    before = await tracker.snapshot()
    path = repo / name
    path.write_text('DJANGO_SECRET_KEY="replace-me"\nDB_HOST=db\nPORT=8000\n')
    safe = await tracker.snapshot()
    changes = await tracker.changes(before, safe)
    assert "validation passed" in changes.patches[name]
    assert "placeholders 1, ordinary settings 2" in changes.patches[name]
    path.write_text("DJANGO_SECRET_KEY=never-send-this\n")
    unsafe = await tracker.snapshot()
    changes = await tracker.changes(safe, unsafe)
    assert "needs inspection" in changes.patches[name]
    assert "never-send-this" not in changes.render(5000)
    assert all(
        b"never-send-this" not in file.read_bytes()
        for file in tracker.store.iterdir()
        if file.is_file()
    )
    path.write_text("DJANGO_SECRET_KEY=another-unknown\n")
    assert await tracker.snapshot() != unsafe


@pytest.mark.parametrize(
    "bad",
    [
        b"no equals",
        b"PORT=123\nPORT=123",
        b"SECRET=1234",
        b"DB_PASSWORD=$(something)",
        b"\xff",
        b"DEBUG=1\x00",
        b"# API_KEY=sk-abc123DEF456ghi789JKL012mno345PQR\nPORT=80",
    ],
)
def test_ambiguous_template_needs_inspection(bad):
    from polyglot_ai.core.review import env_template

    assert env_template.validate(bad).startswith(env_template.CHECK)


@pytest.mark.parametrize(
    "row, status",
    [
        ("DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1", "PASSED"),
        ("ALLOWED_HOSTS=localhost, .localhost,[::1],backend:8000", "PASSED"),
        ("CORS_ALLOWED_ORIGINS=http://localhost:3000,http://127.0.0.1:5173", "PASSED"),
        ("ALLOWED_HOSTS=localhost,shop.example.com", "NOTED"),
        ("APP_NAME=Task board", "NOTED"),
        ("LOG_LEVEL=info", "NOTED"),
        # Any of these could be a secret, whatever the setting is called.
        ("API_KEY=abc", "CHECK"),
        ("DATABASE_URL=postgres://me:hunter2@db/shop", "CHECK"),
        ("CORS_ALLOWED_ORIGINS=http://me:hunter2@localhost", "CHECK"),
        ("DSN=host=db password=hunter2", "CHECK"),
        ("SENTRY=9f86d081884c7d65", "CHECK"),
        ("THING=correcthorsebatterystaple", "CHECK"),
        ("DB_PW=hunter2", "CHECK"),
        ("ADMIN=hunter2", "CHECK"),
        ("SMTP_LOGIN=me:hunter2", "CHECK"),
        ("PIN=4821", "CHECK"),
        ("MNEMONIC=legal winner thank year", "CHECK"),
        ("SIGNING=xK9#mP2$vL5!qR", "CHECK"),
        ("DATABASE_URL=mysql://db/shop?user=me&p=hunter2", "CHECK"),
        ("HOOK=https://h.io/T01/xK9mPq2", "CHECK"),
        ("APP=x # old one hunter2", "CHECK"),
    ],
)
def test_an_unknown_setting_is_named_and_only_holds_up_if_it_could_be_secret(row, status):
    from polyglot_ai.core.review import env_template

    summary = env_template.validate(row.encode())
    key, value = row.split("=", 1)
    assert summary.startswith(getattr(env_template, status))
    assert env_template.clean(summary) == (status == "PASSED")
    assert (key in summary) == (status != "PASSED") and value not in summary
    assert not env_template.has_credential(summary) or status == "CHECK"


@pytest.mark.asyncio
async def test_unsafe_hidden_template_path_requires_inspection_without_following(repo, tmp_path):
    tracker = await _tracker(repo, tmp_path)
    before = await tracker.snapshot()
    target = tmp_path / "private"
    target.write_text("DB_PASSWORD=private-value\n")
    folder = repo / ".devcontainer"
    folder.mkdir()
    (folder / ".env.example").symlink_to(target)
    changes = await tracker.changes(before, await tracker.snapshot())
    assert "needs inspection" in changes.patches[".devcontainer/.env.example"]
    assert "private-value" not in changes.render(2000)


@pytest.mark.asyncio
async def test_template_link_retarget_changes_private_risk_identity(repo, tmp_path):
    tracker = await _tracker(repo, tmp_path)
    base = await tracker.snapshot()
    link = repo / ".env.example"
    link.symlink_to(tmp_path / "private-a")
    first = await tracker.snapshot()
    assert first == await tracker.snapshot()
    link.unlink()
    link.symlink_to(tmp_path / "private-b")
    second = await tracker.snapshot()
    assert not (await tracker.changes(first, second)).empty
    old = await tracker.changes(base, first)
    new = await tracker.changes(base, second)
    assert old.templates[link.name][0] != new.templates[link.name][0]
    assert "private-b" not in new.render(2000)
    assert "needs inspection" in new.render(2000)


@pytest.mark.parametrize("line", ["c2VjcmV0c2F1Y2U=", "c2VjcmV0c2F1Yw==", "MIIabcDEF12xyzQ=="])
def test_a_line_of_a_wrapped_key_isnt_shown_as_a_setting(line):
    from polyglot_ai.core.review import env_template

    summary = env_template.validate(f"PORT=8000\n{line}\n".encode())
    assert summary.startswith(env_template.CHECK) and line.rstrip("=") not in summary


def test_cumulative_review_omits_only_identical_delivered_patches():
    files = [FileChange("modified", p) for p in ("a", "b", "c")]
    delta = Changes(files, {"a": "patch A", "b": "patch B", "c": "recent C"})
    cumulative = Changes(files, {"a": "patch A", "b": "patch B", "c": "full C"})
    assert cumulative.render_remaining(delta, "patch A\nrecent C", 1000) == "patch B\nfull C"
    assert cumulative.for_path("a") == "patch A"


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [4, 2_000_001])
async def test_placeholder_is_not_reviewed_content(repo, tmp_path, size):
    from polyglot_ai.core.review import published
    from polyglot_ai.core.review.loop import LoopConfig, LoopState, patch_status
    from polyglot_ai.core.review.loop_reviewer import PatchDelivery

    tracker = await _tracker(repo, tmp_path)
    base = await tracker.snapshot()
    prior = {}
    for value in (b"a", b"b"):
        (repo / "data.bin").write_bytes(value * size if size > 4 else b"\0" + value * size)
        tree = await tracker.snapshot()
        changes = await tracker.changes(base, tree)
        delivery = PatchDelivery(changes, changes, prior)
        delivery.prompt(changes.render(1024))
        state = LoopState(LoopConfig(), "task")
        state.approved = await tracker.fingerprints(tree, ["data.bin"])
        state.patch_manifest = changes.fingerprints()
        state.patch_coverage = delivery.snapshot()
        state.shipped = dict(
            commit="head",
            snapshot_sha="head",
            setup_check="checked",
            setup_scan=published.SETUP_SCAN,
        )
        saved = LoopState.from_json(state.to_json())
        assert "0/1 complete" in patch_status(saved)[0]
        assert "binary or oversized" in patch_status(saved)[0]
        assert saved.patch_manifest != prior
        prior = saved.patch_coverage
        for action in ("merge", "direct", "release"):
            assert "Incomplete review" in published.eligibility(
                saved, action, partial=True, direct=True
            )


@pytest.mark.asyncio
async def test_template_is_local_validation_only(repo, tmp_path):
    from polyglot_ai.core.review.loop import LoopConfig, LoopState, patch_status

    tracker = await _tracker(repo, tmp_path)
    base = await tracker.snapshot()
    (repo / ".env.example").write_text("PORT=3000\n")
    changes = await tracker.changes(base, await tracker.snapshot())
    state = LoopState(LoopConfig(), "task")
    state.patch_manifest = state.patch_coverage = changes.fingerprints()
    detail, limited = patch_status(LoopState.from_json(state.to_json()))
    assert not limited and "0/1 complete" in detail and "locally validated templates" in detail


@pytest.mark.parametrize("flag", ["false", "TRUE", "0", "1"])
def test_laravel_template_recognizes_only_the_key_placeholder_and_debug_boolean(flag):
    from polyglot_ai.core.review import env_template as env

    data = f'APP_KEY="base64:change-me"\nAPP_DEBUG={flag}\nPOSTGRES_PASSWORD=change-me\n'
    summary = env.validate(data.encode())
    assert env.clean(summary)
    assert "placeholders 2, ordinary settings 1" in summary
    assert "change-me" not in summary and "APP_KEY" not in summary


@pytest.mark.parametrize(
    "row",
    [
        "APP_KEY=base64:change-me-extra",
        "API_KEY=base64:change-me",
        "APP_KEY=base64:" + "A" * 43 + "=",
        "APP_KEY=base64:change-me # trailing",
        "APP_KEY=base64:change-me\nAPP_KEY=base64:change-me",
        "APP_DEBUG=not-a-boolean-with-123",
    ],
)
def test_laravel_template_keeps_unknown_keys_private(row):
    from polyglot_ai.core.review import env_template as env

    result = env.validate(row.encode())
    assert result.startswith(env.CHECK)
    assert row.partition("=")[2].splitlines()[0] not in result


async def test_freshness_ignores_only_generated_untracked_bytecode(repo, tmp_path):
    import py_compile

    tracker = await _tracker(repo, tmp_path)
    initial = await tracker.snapshot()
    key = os.urandom(32)
    before = ChangeTracker.project_fingerprint(repo, key)
    cache = py_compile.compile(str(repo / "a.py"), doraise=True)
    assert ChangeTracker.project_fingerprint(repo, key) == before
    assert await tracker.snapshot() == initial
    _git(repo, "add", "-f", cache)
    tracked = ChangeTracker.project_fingerprint(repo, key)
    assert tracked != before
    with open(cache, "ab") as out:
        out.write(b"changed")
    assert ChangeTracker.project_fingerprint(repo, key) != tracked
    (repo / "a.py").write_text("x=2")
    assert await tracker.snapshot() != initial
