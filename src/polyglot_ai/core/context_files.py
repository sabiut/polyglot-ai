"""Which project files may be sent to an AI provider, and how they are read.

Everything that puts file contents into a request goes through here:
the files gathered for the system prompt, the search index, and the
files a message names with ``@path``. Each used to carry its own copy
of the rules and they had drifted apart: the gatherer followed a link
out of the project, and ``@path`` read any path at all, ``.env``
included.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pathspec import GitIgnoreSpec

from polyglot_ai.constants import CODE_EXTENSIONS, SKIP_DIRS
from polyglot_ai.core.security import is_secret_file, scan_content_for_secrets

# The most of one ``@path`` file that goes into a message. Larger than
# the limit on files picked automatically: this one was asked for.
MENTION_MAX_CHARS = 200_000


INDEX_BYTES = 1_048_576


@lru_cache(maxsize=512)
def _rules(path: Path, stamp: int, size: int):
    if size > INDEX_BYTES:
        raise ValueError("Ignore file too large")
    return GitIgnoreSpec.from_lines(path.read_text(errors="replace").splitlines())


def ignored(path: Path, root: Path) -> bool:
    """Apply nested Git and Polyglot exclusions, including ignored parents."""
    try:
        relative = path.relative_to(root)
        for parent in reversed(relative.parents):
            base = root / parent
            for name in (".gitignore", ".polyglotignore"):
                rules = base / name
                if rules.is_symlink() or not rules.is_file():
                    continue
                stat = rules.stat()
                spec = _rules(rules, stat.st_mtime_ns, stat.st_size)
                if spec.match_file(
                    path.relative_to(base).as_posix() + ("/" if path.is_dir() else "")
                ):
                    return True
    except (OSError, ValueError):
        return True
    return False


def read_source(path: Path, root: Path, *, any_type=False) -> str | None:
    if not may_enter_context(path, root, any_type=any_type):
        return None
    try:
        with path.open("rb") as stream:
            data = stream.read(INDEX_BYTES + 1)
        if len(data) > INDEX_BYTES or b"\0" in data:
            return None
        text = data.decode()
        return None if scan_content_for_secrets(text, max_scan=len(text)) else text
    except (UnicodeError, OSError):
        return None


def _inside(path: Path, root: Path) -> tuple[str, ...] | None:
    """``path``'s parts below ``root``, or ``None`` when a link is on the way.

    A link is refused wherever it points. Following one is how a file
    outside the project ends up in a prompt; one that stays inside only
    names a file that is reached under its own path anyway.
    """
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return None
    current = root
    for part in parts:
        current = current / part
        if part == ".." or current.is_symlink():
            return None
    return parts


def may_enter_context(path: Path, root: Path, *, any_type: bool = False) -> bool:
    """Whether ``path`` may be read into a prompt without being asked for.

    ``any_type`` drops the check on the file's extension, for the few
    files (``Makefile``, ``pyproject.toml``) that are picked by name.
    """
    try:
        parts = _inside(path, root)
        if (
            not parts
            or path.name in (".gitignore", ".polyglotignore")
            or any(part in SKIP_DIRS for part in parts)
        ):
            return False
        if not path.is_file() or is_secret_file(path):
            return False
        if not any_type and path.suffix not in CODE_EXTENSIONS and path.name not in CODE_EXTENSIONS:
            return False
        return path.stat().st_size <= INDEX_BYTES and not ignored(path, root)
    except OSError:
        return False


def may_descend(directory: Path) -> bool:
    """Whether a walk of the project may go into ``directory``."""
    try:
        return directory.name not in SKIP_DIRS and not directory.is_symlink() and directory.is_dir()
    except OSError:
        return False


def attachment_exclusion(source: Path, root: Path | None, rules: dict) -> str:
    """Check the original attachment before its UUID-prefixed copy is read."""
    if is_secret_file(source):
        return "its name says it holds secrets"
    try:
        if source.is_symlink():
            return "symbolic links cannot be attached"
        if not root:
            return ""
        base = Path(root).resolve()
        path = source.absolute()
        resolved = path.resolve()
        if not (path.is_relative_to(root) or resolved.is_relative_to(base)):
            return ""  # a file explicitly selected outside the project
        relative = (
            path.relative_to(root) if path.is_relative_to(root) else resolved.relative_to(base)
        )
        full = base / relative
        if (
            not _inside(full, base)
            or not resolved.is_relative_to(base)
            or ignored(full, base)
            or any(part in SKIP_DIRS for part in relative.parts)
            or rules.get(relative.as_posix()) == "Exclude"
        ):
            return "it is excluded from project context"
    except (OSError, RuntimeError, ValueError):
        return "its source could not be verified"
    return ""


def read_mentioned(root: Path, rel_path: str) -> tuple[str | None, str]:
    """Read a file a message named with ``@path``.

    Returns ``(text, note)``. ``text`` is ``None`` when the file is not
    to be sent, and ``note`` says why in words for the person who typed
    it. A file that was cut short comes back with its text and a note.
    """
    try:
        base = root.resolve()
        full = (root / rel_path).resolve()
        full.relative_to(base)
    except (OSError, ValueError, RuntimeError):
        return None, "it is outside the project"
    if is_secret_file(Path(rel_path)) or is_secret_file(full):
        return None, "its name says it holds secrets"
    try:
        if not full.is_file():
            return None, "it is not a file"
        if (
            not _inside(root / rel_path, root)
            or ignored(full, base)
            or any(part in SKIP_DIRS for part in full.relative_to(base).parts)
        ):
            return None, "it is excluded from project context"
        with open(full, "rb") as handle:
            raw = handle.read(MENTION_MAX_CHARS * 4 + 1)
    except OSError as exc:
        return None, f"it could not be read ({exc.strerror or exc})"
    if b"\0" in raw:
        return None, "it is not a text file"
    text = raw.decode("utf-8", errors="replace")
    if scan_content_for_secrets(text, max_scan=len(text)):
        return None, "it contains what looks like a password or key"
    if len(text) > MENTION_MAX_CHARS:
        shown = MENTION_MAX_CHARS
        return text[:shown] + "\n... (truncated)", f"only its first {shown:,} characters were sent"
    return text, ""
