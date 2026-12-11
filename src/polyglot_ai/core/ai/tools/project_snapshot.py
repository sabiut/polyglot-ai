"""What a command changed in the project.

In Agent mode some shell commands run without an approval card, and a
few of them rewrite source files: ``ruff format``, ``black``,
``eslint --fix``, ``cargo fmt``, or a ``lint`` script that fixes as it
goes. Those edits don't go through the file tools, so nothing would
list them for review and rollback. This module takes a snapshot of the
project before such a command and reports what differs afterwards, with
the old bytes, so the UI can treat them like any other Agent-mode edit.

Bounded on purpose: build output, dependency folders and caches are
skipped, and only text files up to a size limit are kept in memory.
A changed file that was too large to keep is still reported, by name,
as changed-but-not-restorable. Files git ignores (``.coverage``, logs)
and binary files are left out, since they aren't the user's source.
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

#: Folders that hold dependencies, build output or caches.
SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".polyglot-backups",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".cache",
        ".gradle",
        ".next",
        ".idea",
        "target",
        "dist",
        "build",
        "htmlcov",
    }
)

#: Largest file whose content is kept for rollback.
MAX_FILE_BYTES = 512 * 1024
#: Total content kept across the project.
MAX_TOTAL_BYTES = 32 * 1024 * 1024
#: Files looked at before the walk gives up on the rest.
MAX_FILES = 100_000


@dataclass(frozen=True)
class _Entry:
    mtime_ns: int
    size: int
    content: bytes | None  # None: too large (or over budget) to keep


@dataclass(frozen=True)
class Edit:
    """One file a command changed.

    ``before`` is None for a file the command created. ``after`` is
    None when the change is known but can't be rolled back (the file
    was too large to keep a copy of).
    """

    path: str
    before: bytes | None
    after: bytes | None


def _walk(root: Path):
    """Yield ``(relative posix path, DirEntry)`` for the project's files."""
    seen = 0
    stack = [root]
    while stack:
        folder = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in SKIP_DIRS and not entry.name.endswith(".egg-info"):
                        stack.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            seen += 1
            if seen > MAX_FILES:
                return
            yield Path(entry.path).relative_to(root).as_posix(), entry


class Snapshot(dict):
    """``{relative path: _Entry}`` plus when the snapshot was started."""

    taken_ns: int = 0


#: A file modified this close to the snapshot may be rewritten again
#: without its timestamp moving: file times only advance with the
#: kernel's clock tick. Such files are compared by content instead.
_RACY_WINDOW_NS = 2_000_000_000


def take(root: Path) -> Snapshot:
    """Snapshot the project: every file's stamp, and content where it fits."""
    snapshot = Snapshot()
    snapshot.taken_ns = time.time_ns()
    budget = MAX_TOTAL_BYTES
    for rel, entry in _walk(root):
        try:
            stat = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        content = None
        if stat.st_size <= MAX_FILE_BYTES and stat.st_size <= budget:
            try:
                content = Path(entry.path).read_bytes()
            except OSError:
                content = None
            else:
                budget -= len(content)
        snapshot[rel] = _Entry(stat.st_mtime_ns, stat.st_size, content)
    return snapshot


def _git_ignored(root: Path, paths: list[str]) -> set[str]:
    """The subset of ``paths`` that git ignores (empty outside a repo).

    Tracked files are never reported, even if a pattern matches them,
    which is what we want: a tracked file is the user's source.
    """
    if not paths or not (root / ".git").exists():
        return set()
    try:
        done = subprocess.run(
            ["git", "check-ignore", "-z", "--stdin"],
            cwd=root,
            input="\0".join(paths).encode("utf-8", errors="surrogateescape"),
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if done.returncode not in (0, 1):
        return set()
    return {
        name for name in done.stdout.decode("utf-8", errors="surrogateescape").split("\0") if name
    }


def _is_binary(content: bytes | None) -> bool:
    return content is not None and b"\0" in content[:8192]


def changed_since(root: Path, before: Snapshot) -> list[Edit]:
    """Text files that were rewritten or created since ``before``.

    Deletions aren't reported: none of the commands this is used for
    remove source files, and a deletion can't be shown as a diff.
    """
    edits: list[Edit] = []
    racy_from = getattr(before, "taken_ns", 0) - _RACY_WINDOW_NS
    for rel, entry in _walk(root):
        try:
            stat = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        previous = before.get(rel)
        if (
            previous is not None
            and previous.mtime_ns == stat.st_mtime_ns
            and previous.size == stat.st_size
            and previous.mtime_ns < racy_from
        ):
            continue
        content = None
        if stat.st_size <= MAX_FILE_BYTES:
            try:
                content = Path(entry.path).read_bytes()
            except OSError:
                continue
        old = previous.content if previous is not None else None
        if _is_binary(content) or _is_binary(old):
            continue
        if previous is None:
            edits.append(Edit(rel, None, content))
        elif old is None or content is None:
            # One side was too large to keep. Only a moved stamp says it
            # changed; there is no content to compare.
            if previous.mtime_ns != stat.st_mtime_ns or previous.size != stat.st_size:
                edits.append(Edit(rel, None, None))
        elif old != content:
            edits.append(Edit(rel, old, content))
    if not edits:
        return []
    ignored = _git_ignored(root, [edit.path for edit in edits])
    return sorted((e for e in edits if e.path not in ignored), key=lambda e: e.path)


def without_user_saves(edits: list[Edit], saved: dict[str, bytes | None]) -> list[Edit]:
    """Take the user's own saves out of what a command is said to have changed.

    ``saved`` maps a path to what was on disk right after the user saved
    it in the app while the command ran (None if that wasn't kept).

    - The file still holds what the user saved: the change is theirs,
      and listing it would offer a rollback that discards their work.
    - It holds something else: the command rewrote it after the save,
      so the edit is listed from the user's version, which is what a
      rollback then restores.
    - What they saved isn't known: left out. An edit that goes unlisted
      is the smaller harm.
    """
    if not saved:
        return edits
    kept: list[Edit] = []
    for edit in edits:
        if edit.path not in saved:
            kept.append(edit)
            continue
        theirs = saved[edit.path]
        if theirs is None or edit.after is None or edit.after == theirs:
            continue
        kept.append(Edit(edit.path, theirs, edit.after))
    return kept
