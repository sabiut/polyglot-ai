"""Sandboxed file operations for the project and extra Explorer folders.

Changes are confined to the project. Reading also reaches the other
folders the user has added to the Explorer (see ``set_extra_roots``).
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import time
from collections.abc import Iterator
from copy import copy
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from polyglot_ai.constants import EVT_FILE_CHANGED, EVT_FILE_CREATED, EVT_FILE_DELETED
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.file_safety import ALLOWED_HIDDEN_DIRS, check_blocked_file, source_encoding
from polyglot_ai.core.security import is_secret_file

logger = logging.getLogger(__name__)


@dataclass
class _ExplorerFolders:
    """Share live read permissions within one project, never across a switch."""

    active: dict[str, Path]


class FileOperations:
    """Read workspace files and restrict changes to the current project."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus
        self._project_root: Path | None = None
        self._folders = _ExplorerFolders({})
        self._bound = False
        # Reserve removed names too. A reference in chat must never silently
        # switch to a different folder during this session.
        self._reserved_handles: dict[Path, str] = {}

    def set_project_root(self, root: Path) -> None:
        resolved = root.resolve()
        if resolved != self._project_root:
            if self._bound:
                raise ValueError("Cannot switch a project-bound file service")
            self._folders = _ExplorerFolders(self._folders.active)
            self._project_root = resolved

    def bound(self) -> FileOperations:
        """Pin the writable root before any asynchronous read, backup or edit."""
        if self._bound:
            return self
        ops = copy(self)
        ops._bound = True
        return ops

    # ── Other folders open in the Explorer ───────────────────────────
    #
    # The user added them to the workspace, so the AI may look inside:
    # read a file, list a directory, search. Nothing else reaches them.
    # Writes, deletes, shell and git stay in the project, whose
    # approvals, backups and undo all assume one root.
    #
    # The AI names one as ``../<folder name>/…``, which is what a model
    # tries unprompted for a folder beside the project. It is a name,
    # not a place: the folder may be anywhere on disk, and nothing else
    # outside the project can be reached by spelling a path that way.
    # The absolute path is accepted too, but never given to the model:
    # it carries the home directory, and with it the user's name.

    def set_extra_roots(self, roots) -> None:
        """The folders shown in the Explorer besides the project."""
        active = {}
        taken = {handle.casefold() for handle in self._reserved_handles.values()}
        for root in roots or []:
            resolved = Path(root).resolve()
            handle = self._reserved_handles.get(resolved)
            if handle is None:
                name = resolved.name or "folder"
                handle, number = f"../{name}", 1
                while handle.casefold() in taken:
                    number += 1
                    handle = f"../{name}-{number}"
                self._reserved_handles[resolved] = handle
                taken.add(handle.casefold())
            active[handle] = resolved
        self._folders.active = active

    def extra_folders(self) -> dict[str, Path]:
        """Active handles in Explorer order, excluding the project during swaps."""
        return {
            handle: root
            for handle, root in self._folders.active.items()
            if root != self._project_root and root.is_dir() and root.resolve() == root
        }

    def _extra_for(self, path: str) -> tuple[str, Path, str] | None:
        """``(handle, folder, the rest of the path)`` if ``path`` names an extra folder."""
        folders = self.extra_folders()
        if not folders:
            return None
        raw = Path(path)
        if raw.is_absolute():
            if self._project_root is not None:
                try:
                    raw.relative_to(self._project_root)
                    return None  # the project's own, even if a folder also holds it
                except ValueError:
                    pass
            # The deepest folder that holds it, when one is inside another.
            for handle, root in sorted(folders.items(), key=lambda item: -len(item[1].parts)):
                try:
                    return handle, root, raw.relative_to(root).as_posix()
                except ValueError:
                    continue
            return None
        parts = raw.parts
        if len(parts) < 2 or parts[0] != "..":
            return None
        wanted = f"../{parts[1]}"
        rest = "/".join(parts[2:])
        if wanted in folders:
            return wanted, folders[wanted], rest
        # "PATHFINDER", as the Explorer's heading shows it.
        alike = [handle for handle in folders if handle.casefold() == wanted.casefold()]
        if len(alike) == 1:
            return alike[0], folders[alike[0]], rest
        return None

    def in_extra_folder(self, path: str) -> bool:
        """Whether ``path`` names something in one of the Explorer's other folders."""
        return self._extra_for(path) is not None

    def readable_path(self, path: str) -> tuple[Path, str, str]:
        """Where a path the AI wants to *read* is.

        Returns ``(absolute, relative to its folder, as shown to the AI)``.
        In the project this is :meth:`project_path`. In an extra folder
        the same rules hold inside that folder: no ``..``, no symlinks.
        The safety rules (secret files, hidden directories) are to be
        checked against the relative form, as for the project.
        """
        if self._project_root is None:
            raise ValueError("No project is open")
        from polyglot_ai.core.file_safety import resolve_project_path

        extra = self._extra_for(path)
        if extra is None:
            resolved, rel = self.project_path(path)
            return resolved, rel, rel
        handle, root, rest = extra
        resolved, rel = resolve_project_path(root, rest)
        return resolved, rel, f"{handle}/{rel}" if rel else handle

    def _outside_project(self, path: str, why: str) -> str:
        """The refusal for a path outside the project, saying what would work."""
        extra = self._extra_for(path)
        if extra is not None:
            handle = extra[0]
            return (
                f"{handle} is an extra folder in the Explorer: you can read it, but changes "
                "are only made in the project. To change files there, ask the user to make "
                "it the project (right-click its heading in the Explorer → Set as Project)."
            )
        folders = self.extra_folders()
        # Only for a path that left the project: a refused symlink
        # inside it has nothing to do with the other folders.
        if folders and why.startswith(("Path escapes", "'..'")):
            return f"{why}. The folders you can read besides the project: {', '.join(folders)}"
        return why

    @property
    def project_root(self) -> Path | None:
        return self._project_root

    @property
    def event_bus(self) -> EventBus:
        """The app-wide bus this instance announces file changes on."""
        return self._event_bus

    def validate_path(self, path: str) -> Path:
        """Resolve a path and ensure it's within the project root."""
        if self._project_root is None:
            raise ValueError("No project is open")

        resolved = (self._project_root / path).resolve()

        try:
            resolved.relative_to(self._project_root)
        except ValueError as exc:
            raise PermissionError(
                self._outside_project(path, f"Path escapes project root: {path}")
            ) from exc

        return resolved

    def project_path(self, path: str) -> tuple[Path, str]:
        """``(absolute, project-relative)`` for an AI-supplied path.

        Refuses paths outside the project, ``..``, and symlinked
        components (see :func:`file_safety.resolve_project_path`). Safety
        rules must be checked against the relative form it returns, never
        the raw string: an absolute or ``./``-prefixed path used to slip
        past the CI/hooks protection (``/proj/.git/hooks/pre-commit``).
        """
        if self._project_root is None:
            raise ValueError("No project is open")
        from polyglot_ai.core.file_safety import resolve_project_path

        try:
            return resolve_project_path(self._project_root, path)
        except PermissionError as exc:
            raise PermissionError(self._outside_project(path, str(exc))) from exc

    def reject_symlinks(self, path: str) -> None:
        """Refuse ``path`` if it leaves the project, uses ``..`` or goes through a symlink."""
        self.project_path(path)

    def _check_writable(self, rel: str, action: str) -> None:
        from polyglot_ai.core.file_safety import check_blocked_file, is_sensitive_path

        blocked = check_blocked_file(rel)
        if blocked:
            raise PermissionError(blocked)
        if is_sensitive_path(rel):
            raise PermissionError(
                f"Cannot {action} '{rel}': CI/workflow/hooks config paths "
                "require manual editing for security."
            )

    def read(self, path: str) -> str:
        resolved, rel, _shown = self.readable_path(path)
        reason = self._read_block(Path(rel), directory=False)
        if reason:
            raise PermissionError(f"Cannot read {resolved.name} — {reason}")
        if not resolved.is_file():
            raise FileNotFoundError(f"File not found: {path}")

        data = resolved.read_bytes()
        try:
            # A recognized declaration wins even if the bytes also form UTF-8.
            text = data.decode(source_encoding(data, rel, for_read=True))
        except ValueError:
            # Best effort for display only. Never infer a writable encoding.
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = data.decode("latin-1")
        return io.StringIO(text, newline=None).read()

    def write(self, path: str, content: str | bytes) -> None:
        """Write a project file: text as UTF-8, bytes exactly as given."""
        # The approval card showed ``path``: the write must land on exactly
        # that file (no symlink target), and the rules must judge the
        # canonical relative path, whatever spelling the model used.
        resolved, rel = self.project_path(path)
        self._check_writable(rel, "write to")

        is_new = not resolved.exists()
        resolved.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            resolved.write_bytes(content)
        else:
            resolved.write_text(content, encoding="utf-8")
        event = EVT_FILE_CREATED if is_new else EVT_FILE_CHANGED
        self._event_bus.emit(event, path=str(resolved))
        logger.info("Wrote file: %s", resolved)

    def delete(self, path: str, force_directory: bool = False) -> None:
        """Delete a file or directory inside the project root.

        Same safety policy as :meth:`write` — no symlinks anywhere on the
        path, no ``..``, blocked/sensitive rules on the canonical relative
        path — plus: the project root itself can never be deleted, and
        recursive directory removal requires ``force_directory=True``.
        """
        resolved, rel = self.project_path(path)
        if not rel:
            raise PermissionError("Refusing to delete the project root itself.")
        if not resolved.exists():
            raise FileNotFoundError(f"Path does not exist: {path}")
        self._check_writable(rel, "delete")

        if resolved.is_file():
            resolved.unlink()
            self._event_bus.emit(EVT_FILE_DELETED, path=str(resolved))
            logger.info("Deleted file: %s", resolved)
            return

        if resolved.is_dir():
            if not force_directory:
                raise PermissionError(
                    f"Refusing to recursively delete directory '{path}'. "
                    "Pass force_directory=True to confirm."
                )
            import shutil

            shutil.rmtree(resolved)
            self._event_bus.emit(EVT_FILE_DELETED, path=str(resolved))
            logger.info("Deleted directory: %s", resolved)

    def make_directory(self, path: str) -> None:
        """Create a directory (including parents) inside the project root.

        Refuses sensitive paths and existing non-directory targets.
        Idempotent: creating an already-existing directory is a no-op.
        """
        resolved, rel = self.project_path(path)
        self._check_writable(rel, "create")

        if resolved.exists():
            if resolved.is_dir():
                return
            raise FileExistsError(f"Path exists and is not a directory: {path}")

        resolved.mkdir(parents=True, exist_ok=True)
        self._event_bus.emit(EVT_FILE_CREATED, path=str(resolved))
        logger.info("Created directory: %s", resolved)

    @staticmethod
    def _read_block(relative: Path, *, directory: bool) -> str | None:
        """Apply the same visibility rules to explicit paths and discovered entries."""
        parts = relative.parts if directory else relative.parts[:-1]
        for name in parts:
            if name.startswith(".") and name not in ALLOWED_HIDDEN_DIRS:
                return f"it is inside a hidden directory ({name})"
        if not directory:
            if is_secret_file(relative):
                return "file appears to contain secrets"
            return check_blocked_file(relative.as_posix())
        return None

    def _directory(self, path: str) -> tuple[Path, Path, str]:
        """Resolve the exact requested directory. Never widen a failed lookup."""
        resolved, rel, shown = self.readable_path(path or ".")
        relative = Path(rel)
        reason = self._read_block(relative, directory=True)
        if reason:
            raise PermissionError(f"Cannot read directory — {reason}")
        if not resolved.is_dir():
            raise NotADirectoryError(f"Not a directory: {path}")
        return resolved, relative, shown

    def _entries(self, directory: Path, relative: Path) -> Iterator[tuple[Path, bool]]:
        """Only traverse ordinary directories and files under the selected root."""
        try:
            if directory.resolve() != directory:
                return
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        continue
                    is_dir = entry.is_dir(follow_symlinks=False)
                    if not is_dir and not entry.is_file(follow_symlinks=False):
                        continue
                    if not self._read_block(relative / entry.name, directory=is_dir):
                        yield Path(entry.path), is_dir
        except (OSError, RuntimeError):
            # An inaccessible directory, or a link loop after a concurrent rename.
            return

    _MAX_SEARCH_PATTERN_LEN = 500

    def search(self, pattern: str, path: str = ".", max_results: int = 50) -> list[dict]:
        """Search visible files only. Prefer search_async from the UI."""
        return self._search(pattern, path, max_results, Event())

    async def search_async(
        self, pattern: str, path: str = ".", max_results: int = 50
    ) -> list[dict]:
        """Run the same traversal off the UI thread and stop it on cancellation."""
        cancelled = Event()
        try:
            return await asyncio.to_thread(self._search, pattern, path, max_results, cancelled)
        finally:
            cancelled.set()

    def _search(self, pattern: str, path: str, max_results: int, cancelled: Event) -> list[dict]:
        if (
            self._project_root is None
            or len(pattern) > self._MAX_SEARCH_PATTERN_LEN
            or max_results <= 0
        ):
            return []
        target, relative, shown = self._directory(path)
        deadline = time.monotonic() + 10
        needle = pattern.encode("utf-8")
        results = []
        pending = [target]
        while pending and not cancelled.is_set() and time.monotonic() < deadline:
            directory = pending.pop()
            rel = relative / directory.relative_to(target)
            for entry, is_dir in self._entries(directory, rel):
                if cancelled.is_set() or time.monotonic() >= deadline:
                    return results
                if is_dir:
                    pending.append(entry)
                    continue
                # Keep enough bytes for a match split across two chunks.
                try:
                    with entry.open("rb") as stream:
                        tail = b""
                        while chunk := stream.read(65536):
                            if cancelled.is_set() or time.monotonic() >= deadline:
                                return results
                            data = tail + chunk
                            if needle in data:
                                name = (Path(shown) / entry.relative_to(target)).as_posix()
                                results.append({"file": name})
                                if len(results) >= max_results:
                                    return results
                                break
                            if len(needle) > 1:
                                tail = data[1 - len(needle) :]
                except OSError:
                    continue
        return results

    def list_dir(self, path: str = ".", depth: int = 3) -> str:
        """Return a tree-formatted directory listing."""
        resolved, relative, _shown = self._directory(path)
        lines = []
        self._build_tree(resolved, relative, "", depth, lines, max_entries=200)
        return "\n".join(lines)

    def _build_tree(
        self,
        directory: Path,
        relative: Path,
        prefix: str,
        depth: int,
        lines: list[str],
        max_entries: int,
    ) -> None:
        if depth <= 0 or len(lines) >= max_entries:
            return

        skip = {"__pycache__", "venv", "node_modules"}
        entries = sorted(
            (
                (entry, is_dir)
                for entry, is_dir in self._entries(directory, relative)
                if entry.name not in skip
            ),
            key=lambda item: (not item[1], item[0].name),
        )
        for i, (entry, is_dir) in enumerate(entries):
            if len(lines) >= max_entries:
                lines.append(f"{prefix}... (truncated)")
                return
            is_last = i == len(entries) - 1
            connector = "└── " if is_last else "├── "
            lines.append(f"{prefix}{connector}{entry.name}")
            if is_dir:
                extension = "    " if is_last else "│   "
                self._build_tree(
                    entry, relative / entry.name, prefix + extension, depth - 1, lines, max_entries
                )
