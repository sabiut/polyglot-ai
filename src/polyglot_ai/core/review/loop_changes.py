"""Private, content-addressed snapshots. Git only supplies the project file list."""

from __future__ import annotations

import asyncio
import bisect
import difflib
import hashlib
import hmac
import json
import subprocess
import time
import os
import re
import shutil
import stat
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from pathspec import GitIgnoreSpec

from polyglot_ai.core.review import env_template
from polyglot_ai.core.security import find_secrets, is_secret_file, redact_secrets_in_content

from polyglot_ai.core.file_safety import check_blocked_file, resolve_project_path

#: Seconds any one git command may take.
_TIMEOUT = 120
#: Left out of a folder that isn't a git repository.
_DEFAULT_EXCLUDES = (
    ".git/",
    "node_modules/",
    ".venv/",
    "venv/",
    "__pycache__/",
    "*.pyc",
    "dist/",
    "build/",
    "target/",
    ".mypy_cache/",
    ".pytest_cache/",
    ".ruff_cache/",
    ".tox/",
    ".idea/",
    ".DS_Store",
    ".polyglot-backups/",
)
#: Never part of a loop's changes: the app's own backups of edited files.
_BACKUPS = ".polyglot-backups"


#: A larger ignore file is not read: nothing written by hand comes close.
_MAX_IGNORE_FILE = 1_000_000


def _ignore_rules(folder: Path) -> GitIgnoreSpec | None:
    """The rules in ``folder``'s own ``.gitignore``, read as Git reads it (never a link)."""
    path = folder / ".gitignore"
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_IGNORE_FILE:
            return None
        return GitIgnoreSpec.from_lines(path.read_text(errors="replace").splitlines())
    except (OSError, ValueError):
        return None


def _is_ignored(path: Path, rules: list[tuple[Path, GitIgnoreSpec]], *, folder=False) -> bool:
    """Whether ``rules``, outermost first, leave ``path`` out. The nearest match decides."""
    for base, spec in reversed(rules):
        name = path.relative_to(base).as_posix() + ("/" if folder else "")
        include = spec.check_file(name).include
        if include is not None:
            return include
    return False


def _is_backup(name: str) -> bool:
    return _BACKUPS in name.split("/")


class TrackingError(Exception):
    """The project's changes can't be tracked; the message says why."""


@dataclass(frozen=True)
class FileChange:
    status: str  # "added" | "modified" | "deleted" | "renamed"
    path: str
    old_path: str | None = None


#: Comparisons one step of a diff may need, and seconds a file's and a whole
#: diff may take. Repeated lines make ``difflib`` need time without end.
_DIFF_STEP, _DIFF_FILE, _DIFF_ALL = 5_000_000, 2.0, 30.0


class _TooSlow(Exception):
    pass


class _Matcher(difflib.SequenceMatcher):
    """``difflib``'s, which can be stopped between its steps."""

    check: Callable[[], None] = staticmethod(lambda: None)
    until = float("inf")

    def find_longest_match(self, *args, **kwargs):
        self.check()
        if time.monotonic() > self.until:
            raise _TooSlow
        return super().find_longest_match(*args, **kwargs)


def _anchored(old: list[str], new: list[str]) -> list[tuple[int, int, int]]:
    """Equal runs as ``(old, new, length)``, found from lines that occur once in both."""
    counts = Counter(old), Counter(new)
    place = {line: j for j, line in enumerate(new) if counts[1][line] == 1}
    pairs = [
        (i, place[line]) for i, line in enumerate(old) if counts[0][line] == 1 and line in place
    ]
    # The longest series of them that is in order on both sides.
    ends: list[int] = []
    last: list[int] = []
    before = [-1] * len(pairs)
    for number, (_, j) in enumerate(pairs):
        at = bisect.bisect_left(ends, j)
        before[number] = last[at - 1] if at else -1
        ends[at : at + 1], last[at : at + 1] = [j], [number]
    anchors, number = [], last[-1] if last else -1
    while number >= 0:
        anchors.append(pairs[number])
        number = before[number]
    runs: list[tuple[int, int, int]] = []
    a = b = 0  # everything before these is settled
    for i, j in [*reversed(anchors), (len(old), len(new))]:
        if i < a:
            continue  # inside the run before it
        size = 0
        while a + size < i and b + size < j and old[a + size] == new[b + size]:
            size += 1
        if size:
            runs.append((a, b, size))
            a, b = a + size, b + size
        while i > a and j > b and old[i - 1] == new[j - 1]:
            i, j = i - 1, j - 1
        size = 0
        while i + size < len(old) and j + size < len(new) and old[i + size] == new[j + size]:
            size += 1
        if size:
            runs.append((i, j, size))
        a, b = i + size, j + size
    joined: list[tuple[int, int, int]] = []
    for i, j, size in runs:
        if joined and joined[-1][0] + joined[-1][2] == i and joined[-1][1] + joined[-1][2] == j:
            i, j, size = joined[-1][0], joined[-1][1], joined.pop()[2] + size
        joined.append((i, j, size))
    return [*joined, (len(old), len(new), 0)]


def _blocks(old: list[str], new: list[str], until: float, check) -> list:
    """What changed, in groups with their context, as ``difflib`` gives them.

    A file it would take too long over is compared more simply, by the lines
    that occur once. That can be longer to read, but leaves nothing out.
    """
    matcher = _Matcher(None, old, new)
    matcher.check, matcher.until = check, until
    try:
        if sum(len(matcher.b2j.get(line, ())) for line in old) > _DIFF_STEP:
            raise _TooSlow
        return list(matcher.get_grouped_opcodes(3))
    except _TooSlow:
        pass
    matcher.matching_blocks = _anchored(old, new)
    matcher.opcodes = None
    return list(matcher.get_grouped_opcodes(3))


def _span(start: int, stop: int) -> str:
    length = stop - start
    if length == 1:
        return str(start + 1)
    return f"{start + 1 if length else start},{length}"


def _unified(old: list[str], new: list[str], a: str, b: str, until: float, check):
    """``difflib.unified_diff``, in a time that has an end."""
    for number, group in enumerate(_blocks(old, new, until, check)):
        if not number:
            yield f"--- {a}\n"
            yield f"+++ {b}\n"
        first, last = group[0], group[-1]
        yield f"@@ -{_span(first[1], last[2])} +{_span(first[3], last[4])} @@\n"
        for kind, i1, i2, j1, j2 in group:
            if kind == "equal":
                yield from (" " + line for line in old[i1:i2])
                continue
            yield from ("-" + line for line in old[i1:i2])
            yield from ("+" + line for line in new[j1:j2])


@dataclass
class Changes:
    files: list[FileChange] = field(default_factory=list)
    #: Unified diff per path, with secrets withheld or redacted.
    patches: dict[str, str] = field(default_factory=dict)
    # Local summaries and keyed identities, never file contents.
    templates: dict[str, tuple[str, str]] = field(default_factory=dict)
    # Private keyed identities for changes that cannot be reviewed as text.
    non_text: dict[str, str] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        return not self.files

    @property
    def paths(self) -> set[str]:
        return {f.path for f in self.files}

    def summary(self) -> str:
        lines = [
            f"{f.status:<8} {f.path}" + (f" (from {f.old_path})" if f.old_path else "")
            for f in self.files
        ]
        return "\n".join(lines) or "(no changes)"

    def render(self, max_chars: int, *, deprioritize=()) -> str:
        """The diff, whole if it fits; otherwise the file list and the smallest patches.

        What is left out is named, so the reviewer knows to ask for it
        with the ``loop_changes`` tool.
        """
        whole = "\n".join(self.patches[f.path] for f in self.files if f.path in self.patches)
        if len(whole) <= max_chars:
            return whole
        header = "Changed files:\n" + self.summary() + "\n\n"
        if len(header) + 200 > max_chars:
            return (
                "[Partial file list. Call loop_changes without a path for the list, then with a path for a patch.]\n"
                + header
            )[:max_chars]
        budget = max_chars - len(header) - 200
        shown, left_out = [], []
        for path in sorted(self.patches, key=lambda p: (p in deprioritize, len(self.patches[p]))):
            patch = self.patches[path]
            if len(patch) <= budget:
                shown.append(patch)
                budget -= len(patch)
            else:
                left_out.append(path)
        note = ""
        if left_out:
            note = (
                "\n\n[Diffs not shown to fit the limit; call loop_changes with a path to "
                "read one: " + ", ".join(sorted(left_out)) + "]"
            )
        return (header + "\n".join(shown) + note)[:max_chars]

    def render_remaining(
        self,
        recent: Changes,
        delivered: str,
        budget: int,
        *,
        empty="(All cumulative patches already shown above.)",
        deprioritize=(),
    ) -> str:
        """Don't send identical patches twice. Keep omitted and differing versions."""
        remaining = Changes()
        for change in self.files:
            patch = self.patches.get(change.path)
            if patch and recent.patches.get(change.path) == patch and patch in delivered:
                continue
            remaining.files.append(change)
            if patch:
                remaining.patches[change.path] = patch
        return remaining.render(budget, deprioritize=deprioritize) or empty

    def fingerprints(self):
        return {
            path: self.non_text.get(path)
            or hashlib.sha256(patch.encode("utf-8", "surrogatepass")).hexdigest()
            for path, patch in self.patches.items()
            if patch
        }

    def render_followup(
        self, recent, delivered, budget, *, unresolved=(), coverage=None, deprioritize=()
    ):
        """Prioritize changed paths and keep older patches available on demand."""
        if budget <= 0:
            return ""
        # Local summaries and withholding notices do not imply delivery.
        needed = recent.paths.union(unresolved, self.non_text)
        covered = coverage or {}
        needed.update(
            self.paths
            - {path for path, digest in self.fingerprints().items() if covered.get(path) == digest}
        )
        unchanged = sorted(self.paths - needed)
        if not unchanged:
            return self.render_remaining(recent, delivered, budget, deprioritize=deprioritize)
        note = (
            "Previously delivered, unchanged this round. Read with loop_changes "
            "scope cumulative as needed: " + ", ".join(unchanged)
        )
        limit = min(2000, budget // 3)
        if len(note) > limit:
            note = (
                "Partial list. Request loop_changes without a path for the cumulative list. " + note
            )[:limit]
        relevant = Changes(
            [f for f in self.files if f.path in needed],
            {p: patch for p, patch in self.patches.items() if p in needed},
        )
        return (
            note
            + "\n"
            + relevant.render_remaining(
                recent, delivered, budget - len(note) - 1, empty="", deprioritize=deprioritize
            )
        )[:budget]

    def for_path(self, path: str) -> str | None:
        path = (path or "").strip().removeprefix("./")
        return self.patches.get(path)


def _ignored_by_repo(git: str, root: Path) -> bool:
    """True when ``root`` lies in a repository whose ignore rules exclude it."""
    top = subprocess.run(
        [git, "rev-parse", "--show-toplevel"], cwd=root, capture_output=True, timeout=_TIMEOUT
    )
    if top.returncode:
        return False
    toplevel = Path(os.fsdecode(top.stdout).strip()).resolve()
    if toplevel == root:
        return False
    relative = root.relative_to(toplevel).as_posix() + "/"
    check = subprocess.run(
        [git, "check-ignore", "-q", "--", relative],
        cwd=toplevel,
        capture_output=True,
        timeout=_TIMEOUT,
    )
    return check.returncode == 0


def prune_stores(parent: Path) -> None:
    """Expire interrupted sessions on the next launch."""
    if not parent.is_dir():
        return
    for folder in parent.iterdir():
        if (
            re.fullmatch("[0-9a-f]{32}", folder.name)
            and not folder.is_symlink()
            and folder.is_dir()
            and time.time() - folder.stat().st_mtime > 7 * 86400
        ):
            shutil.rmtree(folder, ignore_errors=True)


def fingerprint_key(folder: Path) -> bytes:
    """This installation's random key for fingerprints, made on first use."""
    path = Path(folder) / "loop-fingerprints.key"
    if path.is_symlink():
        raise TrackingError("Unsafe fingerprint key path.")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Only the user may read it, from the moment it exists.
        handle = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600
        )
    except FileExistsError:
        key = path.read_bytes()
        if len(key) == 32:
            return key
        path.unlink()  # cut short by a crash
        return fingerprint_key(folder)
    with os.fdopen(handle, "wb") as file:
        file.write(key := os.urandom(32))
    return key


class ChangeTracker:
    private = True

    def __init__(self, root, store, git, *, ignored: bool = False, key: bytes = b""):
        self.root = root
        self.store = store
        self.git = git
        #: The folder is inside a repository that ignores it: tracked as a
        #: plain folder, and it has no last commit of its own.
        self.ignored = ignored
        #: Submodules, whose files Git can't list for the parent: changes
        #: inside them can't be seen, so the loop says so.
        self.skipped: set[str] = set()
        #: For the fingerprints of secrets. Kept outside the store, whose
        #: contents alone then don't let anyone test guesses at a password.
        self._key = key or os.urandom(32)
        # Hash on every pass, but only scan each distinct text for secrets once.
        self._redacted: dict[str, str] = {}

    @classmethod
    def _for_root(cls, root, store, key):
        root = Path(root).resolve()
        if not root.is_dir():
            raise TrackingError(f"The project folder {root.name} doesn't exist.")
        if store is not None and (store.is_symlink() or store.resolve().is_relative_to(root)):
            raise TrackingError("The snapshot store must be outside the project.")
        git = None
        if (root / ".git").exists() or any(
            (folder / ".git" / "HEAD").exists() or (folder / ".git").is_file()
            for folder in root.parents
        ):
            git = shutil.which("git")
            if not git:
                raise TrackingError("Git is needed to respect this repository's ignore rules.")
        ignored = bool(git) and _ignored_by_repo(git, root)
        # A folder its repository ignores (a project under a home folder
        # kept in Git with "*" in .gitignore) has no files for Git to
        # list, so every change in it used to read as "nothing changed".
        return cls(root, store, None if ignored else git, ignored=ignored, key=key)

    @classmethod
    async def open(cls, root: Path, store: Path, *, key: bytes = b"") -> ChangeTracker:
        tracker = cls._for_root(root, store, key)
        store.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.utime(store, None)
        return tracker

    @classmethod
    def project_fingerprint(cls, root: Path, key: bytes) -> str:
        """Use review file selection without saving a copy of a Plan user's files."""
        return cls.project_snapshot(root, key)[0]

    @classmethod
    def project_snapshot(cls, root, key):
        """Ephemeral Plan snapshot. Only its keyed digest goes in check history."""
        tracker = cls._for_root(root, None, key)
        untracked = set()
        entries = tracker._entries(fingerprint_only=True, untracked=untracked)
        digest = hmac.new(key, json.dumps(entries, sort_keys=True).encode(), "sha256").hexdigest()
        return digest, entries, untracked if tracker.git else None

    def _paths(self, untracked=None):
        if self.git:
            yield from self._git_paths(self.root, untracked)
            return

        def fail(error):
            raise error

        # No Git to ask, but a ``.gitignore`` still says what is generated.
        # Without it, files a build or type check writes read as changes to
        # the project, and the check that wrote them never counted.
        rules: dict[Path, list[tuple[Path, GitIgnoreSpec]]] = {}
        for folder, dirs, files in os.walk(self.root, onerror=fail):
            start = Path(folder)
            if start != self.root and (".git" in dirs or ".git" in files):
                dirs.clear()
                yield from self._git_paths(start)
                continue
            own = _ignore_rules(start)
            here = rules.pop(start, []) + ([(start, own)] if own else [])
            dirs[:] = [
                d
                for d in dirs
                if d + "/" not in _DEFAULT_EXCLUDES
                and not _is_ignored(start / d, here, folder=True)
            ]
            rules.update((start / d, here) for d in dirs)
            for name in files:
                if (
                    name not in _DEFAULT_EXCLUDES
                    and not name.endswith(".pyc")
                    and not _is_ignored(start / name, here)
                ):
                    yield (start / name).relative_to(self.root).as_posix()

    def _git_paths(self, root: Path, untracked=None):
        # Git lists an untracked nested repository as a directory. Ask
        # that repository for its files so its own exclusions still apply.
        git = self.git or shutil.which("git")
        if not git:
            raise TrackingError("Git is needed to respect nested repository ignore rules.")
        result = subprocess.run(
            [git, "ls-files", "-t", "--cached", "--others", "--exclude-standard", "-z", "--", "."],
            cwd=root,
            capture_output=True,
            timeout=_TIMEOUT,
        )
        if result.returncode:
            raise TrackingError("Could not enumerate project files with Git.")
        for row in os.fsdecode(result.stdout).split("\0"):
            tag, _, name = row.partition(" ")
            # Git's '?' distinguishes generated files from deliberately tracked
            # artifacts. Preserve source files even inside a cache directory.
            if tag == "?" and "__pycache__" in Path(name).parts and name.endswith((".pyc", ".pyo")):
                continue
            if not name or _is_backup(name):
                continue
            path = root / name
            relative = path.relative_to(self.root).as_posix()
            if name.endswith("/"):
                nested, _ = resolve_project_path(self.root, relative)
                if nested == root or not (nested / ".git").exists():
                    raise TrackingError("Cannot identify a nested repository.")
                yield from self._git_paths(nested)
            elif path.is_dir() and not path.is_symlink():
                self.skipped.add(relative)
            else:
                if tag == "?" and untracked is not None:
                    untracked.add(relative)
                yield relative

    def _path(self, key):
        if not re.fullmatch("[a-f0-9]{64}", key):
            raise TrackingError("Invalid or legacy snapshot. Start a new loop.")
        path = self.store / key
        if path.is_symlink():
            raise TrackingError("Unsafe snapshot path.")
        return path

    def _put(self, data):
        key = hashlib.sha256(data).hexdigest()
        dest = self._path(key)
        if not dest.exists():
            # A crash must never leave a partially published snapshot.
            from tempfile import NamedTemporaryFile

            with NamedTemporaryFile(dir=self.store, delete=False) as tmp:
                tmp.write(data)
            os.replace(tmp.name, dest)
        return key

    def _keep_text(self, digest: str, data: bytes) -> str:
        """Store a file's text without its secrets, and where those were.

        Their values are kept only as keyed fingerprints, to tell a new
        secret from one that was there before.
        """
        text = data.decode("utf-8", "replace")
        rows = [
            [
                line,
                kind,
                certain,
                hmac.new(self._key, value.encode(), "sha256").hexdigest()[:16],
            ]
            for line, kind, certain, value in find_secrets(text)
        ]
        key = self._put(json.dumps(rows).encode())
        note = self._note(digest)
        if not note.is_file():
            note.write_text(key, encoding="ascii")
        return self._put(redact_secrets_in_content(text).encode())

    def _note(self, digest: str) -> Path:
        # Named for the key as well: fingerprints made with another don't compare.
        return self.store / f"{digest}.{hashlib.sha256(self._key).hexdigest()[:12]}.marks"

    def _secrets_in(self, entry) -> list[list]:
        if not entry or entry[1] != "text":
            return []
        note = self._note(entry[2])
        if note.is_symlink() or not note.is_file():
            raise TrackingError(
                "the record of the secrets that were there before is missing. The loop may have "
                "begun in an earlier version of the app"
            )
        return json.loads(self._read(note.read_text(encoding="ascii")))

    def _new_secrets(self, old: str, new: str) -> dict:
        before, after = json.loads(self._read(old)), json.loads(self._read(new))
        changed = [name for name, entry in after.items() if before.get(name) != entry]
        # A secret moved out of one changed file into another is not new.
        touched = {*changed, *(before.keys() - after.keys())}
        known = {row[3] for name in touched for row in self._secrets_in(before.get(name))}
        rows, seen = [], set()
        for name in sorted(changed):
            for line, kind, certain, mark in self._secrets_in(after[name]):
                if mark not in known and (name, mark) not in seen:
                    seen.add((name, mark))
                    rows.append(
                        {
                            "file": name,
                            "line": line,
                            "kind": kind,
                            "certain": certain,
                            "print": mark,
                        }
                    )
        return {
            "rows": rows,
            "files": sum(after[name][1] in ("text", "template") for name in changed),
            "unscanned": sorted(
                name for name in changed if after[name][1] not in ("text", "template")
            ),
        }

    async def new_secrets(self, old: str, new: str) -> dict:
        """Secrets in snapshot ``new`` that ``old`` didn't have, without their values."""
        return await asyncio.to_thread(self._new_secrets, old, new)

    def _snapshot(self):
        return self._put(json.dumps(self._entries(), sort_keys=True).encode())

    def _entries(self, *, fingerprint_only=False, untracked=None):
        entries = {}
        for name in self._paths(untracked):
            try:
                path, _ = resolve_project_path(self.root, name)
            except (PermissionError, OSError):
                # Never follow a link to inspect a template or silently omit it.
                if env_template.is_template(name):
                    entries[name] = self._blocked_template(name)
                continue
            if not path.is_file():
                continue
            try:
                if fingerprint_only:
                    info = path.stat()
                    if is_secret_file(path) or any(check_blocked_file(p) for p in Path(name).parts):
                        entries[name] = [info.st_size, info.st_mtime_ns, info.st_ctime_ns]
                    else:
                        with path.open("rb") as source:
                            entries[name] = [
                                info.st_mode,
                                hashlib.file_digest(source, "sha256").hexdigest(),
                            ]
                else:
                    entries[name] = self._file_entry(path, name)
            except OSError:
                # One file the app may not read (a root-owned file from a
                # Docker volume, say) or that vanished mid-scan used to
                # stop every snapshot. It is listed, without contents.
                try:
                    info = path.stat()
                except FileNotFoundError:
                    continue
                entries[name] = [
                    info.st_mode,
                    "unreadable",
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                ]
        return entries

    def _blocked_template(self, name: str) -> list:
        # Stop at the first link. Neither the target nor its path belongs in the store.
        current = self.root
        try:
            for part in Path(name).parts:
                if part == ".." or Path(part).is_absolute():
                    break
                current /= part
                info = current.lstat()
                if stat.S_ISLNK(info.st_mode):
                    identity = [
                        name,
                        info.st_dev,
                        info.st_ino,
                        info.st_ctime_ns,
                        os.readlink(current),
                    ]
                    mark = hmac.new(self._key, json.dumps(identity).encode(), "sha256").hexdigest()
                    return [0, "unreadable", mark]
        except OSError:
            pass
        # No stable identity: a previous approval cannot establish safety.
        return [0, "unreadable", os.urandom(32).hex()]

    def _template_entry(self, mode: int, data: bytes) -> list:
        mark = hmac.new(self._key, data, "sha256").hexdigest()
        return [mode & 0o111, "template", mark, env_template.validate(data)]

    def _file_entry(self, path: Path, name: str) -> list:
        stat = path.stat()
        info = [stat.st_mode & 0o111]
        if env_template.is_template(name) and stat.st_size <= env_template.MAX_BYTES:
            with path.open("rb") as source:
                return self._template_entry(stat.st_mode, source.read(env_template.MAX_BYTES + 1))
        if is_secret_file(path) or any(check_blocked_file(part) for part in Path(name).parts):
            info.extend(["withheld", stat.st_size, stat.st_mtime_ns])
        else:
            with path.open("rb") as source:
                digest = (
                    hashlib.file_digest(source, "sha256").hexdigest()
                    if stat.st_size > 2_000_000
                    else None
                )
                data = b"" if digest else source.read()
            if digest or b"\0" in data:
                info.extend(["binary or large", digest or hashlib.sha256(data).hexdigest()])
            else:
                digest = hashlib.sha256(data).hexdigest()
                if digest not in self._redacted:
                    self._redacted[digest] = self._keep_text(digest, data)
                info.extend(["text", digest, self._redacted[digest]])
        return info

    async def snapshot(self) -> str:
        return await asyncio.to_thread(self._snapshot)

    def _entry_from_bytes(self, name: str, data: bytes, mode: int) -> list:
        """A snapshot entry for content read from Git, in ``_snapshot``'s form."""
        info: list = [mode & 0o111]
        if env_template.is_template(name):
            return self._template_entry(mode, data)
        if is_secret_file(self.root / name) or any(
            check_blocked_file(part) for part in Path(name).parts
        ):
            info.extend(["withheld", len(data), 0])
        elif len(data) > 2_000_000 or b"\0" in data:
            info.extend(["binary or large", hashlib.sha256(data).hexdigest()])
        else:
            digest = hashlib.sha256(data).hexdigest()
            if digest not in self._redacted:
                self._redacted[digest] = self._keep_text(digest, data)
            info.extend(["text", digest, self._redacted[digest]])
        return info

    def _git(self, *args: str) -> bytes:
        result = subprocess.run(
            [self.git, *args], cwd=self.root, capture_output=True, timeout=_TIMEOUT
        )
        if result.returncode:
            message = os.fsdecode(result.stderr).strip()[:200]
            raise TrackingError(f"Git could not read the last commit ({args[0]}): {message}")
        return result.stdout

    def _committed(self, current_key: str) -> str:
        """The folder as of its last commit, built on the snapshot ``current_key``.

        Files Git says are unchanged since the commit keep their current
        entry; changed and deleted ones are read from the commit; files
        added since are left out. A repository without commits gives an
        empty snapshot, so everything counts as new.
        """
        if self.ignored:
            raise TrackingError(
                "Git ignores this folder, so there is no last commit to review from."
            )
        if not self.git:
            raise TrackingError(
                "This folder isn't a Git repository, so there is no last commit to review from."
            )
        current = json.loads(self._read(current_key))
        head = subprocess.run(
            [self.git, "rev-parse", "--verify", "--quiet", "HEAD"],
            cwd=self.root,
            capture_output=True,
            timeout=_TIMEOUT,
        )
        if head.returncode:
            return self._put(json.dumps({}, sort_keys=True).encode())
        committed: dict[str, tuple[int, str]] = {}
        for item in self._git("ls-tree", "-r", "-z", "HEAD", "--", ".").split(b"\0"):
            if not item or b"\t" not in item:
                continue
            meta, raw_path = item.split(b"\t", 1)
            mode, kind, sha = meta.split()
            name = os.fsdecode(raw_path)
            # Git stores symlink targets as blobs too. Match the working
            # snapshot, which only reads regular files.
            file_mode = int(mode, 8)
            if kind == b"blob" and stat.S_ISREG(file_mode) and not _is_backup(name):
                committed[name] = (file_mode, sha.decode())
        changed = {
            os.fsdecode(name)
            for name in self._git(
                "diff", "HEAD", "--name-only", "--no-renames", "--relative", "-z", "--", "."
            ).split(b"\0")
            if name
        }
        entries = {}
        for name, (mode, sha) in committed.items():
            if name in current and name not in changed:
                entries[name] = current[name]
            else:
                entries[name] = self._entry_from_bytes(name, self._committed_bytes(name, sha), mode)
        return self._put(json.dumps(entries, sort_keys=True).encode())

    def _committed_bytes(self, name: str, sha: str) -> bytes:
        """The file as Git would check it out: line endings and filters applied.

        The raw blob skips ``core.autocrlf``, ``eol`` and smudge filters,
        so a one-line change to a CRLF file read as a rewrite of every
        line, and an LFS file as its pointer. A filter that can't run here
        (Git LFS not installed) falls back to the raw blob.
        """
        try:
            return self._git("cat-file", "--filters", f"HEAD:./{name}")
        except TrackingError:
            return self._git("cat-file", "blob", sha)

    async def committed_snapshot(self, current: str) -> str:
        """A snapshot of the last commit, to review work done before the loop too."""
        return await asyncio.to_thread(self._committed, current)

    def _read(self, key):
        path = self._path(key)
        if not path.is_file():
            raise TrackingError("Snapshot expired. Start a new loop.")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != key:
            raise TrackingError("Damaged review snapshot.")
        return data.decode()

    def _changes(self, old, new, check: Callable[[], None] = lambda: None):
        """``check`` is called as it goes, and may raise to stop it."""
        deadline = time.monotonic() + _DIFF_ALL
        before, after = json.loads(self._read(old)), json.loads(self._read(new))
        result = Changes()
        removed = {tuple(before[k]): k for k in before.keys() - after.keys()}
        renamed = {}
        for k in sorted(after.keys() - before.keys()):
            source = removed.pop(tuple(after[k]), None)
            if source:
                renamed[k] = source

        def lines(entry):
            # Lines end at "\n" only: ``splitlines`` also breaks at form
            # feeds and other Unicode separators, which put a stray "No
            # newline at end of file" in the middle of a Python patch.
            text = self._read(entry[-1]) if entry else ""
            return [line for line in re.split(r"(?<=\n)", text) if line]

        for name in sorted((before.keys() | after.keys()) - set(renamed.values())):
            check()
            left, right = before.get(name), after.get(name)
            if left == right:
                continue
            source = renamed.get(name)
            status = (
                "renamed"
                if source
                else "added"
                if not left
                else "deleted"
                if not right
                else "modified"
            )
            result.files.append(FileChange(status, name, source))
            patch = f"diff --git a/{source or name} b/{name}\n"
            if right and env_template.is_template(name):
                if right[1] == "template":
                    mark, summary = right[2:4]
                else:
                    mark = hmac.new(self._key, json.dumps(right).encode(), "sha256").hexdigest()
                    summary = env_template.CHECK + " (unavailable or oversized)"
                result.templates[name] = (mark, summary)
                patch += f"[{summary}]"
            elif source:
                patch += f"rename from {source}\nrename to {name}"
            elif reason := next((x[1] for x in (left, right) if x and x[1] != "text"), None):
                patch += f"[Contents withheld: {reason}]"
            else:
                if left and right and left[0] != right[0]:
                    patch += f"Executable bits {left[0]:o} → {right[0]:o}\n"
                diff = _unified(
                    lines(left),
                    lines(right),
                    "a/" + name if left else "/dev/null",
                    "b/" + name if right else "/dev/null",
                    min(deadline, time.monotonic() + _DIFF_FILE),
                    check,
                )
                patch += (
                    "".join(
                        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                        for line in diff
                    )
                    or f"[{status}, no visible text diff]"
                )
            # A placeholder or local summary is never evidence of reading the bytes.
            entries = [before.get(source) if source else left, right]
            kinds = {entry[1] for entry in entries if entry}
            if kinds - {"text"}:
                if name in result.templates and env_template.clean(result.templates[name][1]):
                    category = "local"
                elif "unreadable" in kinds:
                    category = "unreadable"
                elif "binary or large" in kinds:
                    category = "binary"
                else:
                    category = "withheld"
                identity = json.dumps([name, source, entries], separators=(",", ":")).encode()
                result.non_text[name] = (
                    category + ":" + hmac.new(self._key, identity, "sha256").hexdigest()
                )
            result.patches[name] = patch
        return result

    def snapshot_text_versions(self, tree):
        """Compare original text file versions locally without exposing file contents."""
        entries = json.loads(self._read(tree))
        return {path: (entry[0], entry[2]) for path, entry in entries.items() if entry[1] == "text"}

    def snapshot_text(self, tree):
        """Return a lookup restricted to redacted text in this immutable manifest."""
        entries = json.loads(self._read(tree))

        def lookup(path):
            entry = entries.get(path)
            return self._read(entry[-1]) if entry and entry[1] == "text" else None

        return lookup

    def dependency_texts(self, tree, paths):
        """Read only the redacted text blobs from the reviewed snapshot."""
        entries = json.loads(self._read(tree))
        return {
            p: self._read(entries[p][-1]) for p in paths if p in entries and entries[p][1] == "text"
        }

    def files(self, tree: str, excluded: frozenset[str] = frozenset()) -> list[str]:
        """Only paths safe to include in an automatic project outline."""
        from polyglot_ai.core.context_files import may_enter_context
        from polyglot_ai.core.file_ops import FileOperations

        entries = json.loads(self._read(tree))
        return sorted(
            path
            for path, entry in entries.items()
            if entry[1] == "text"
            and path not in excluded
            and not FileOperations._read_block(Path(path), directory=False)
            and may_enter_context(self.root / path, self.root, any_type=True)
        )

    async def changes(self, old: str, new: str) -> Changes:
        return await asyncio.to_thread(self._changes, old, new)

    def _fingerprints(self, tree: str, names) -> dict:
        from polyglot_ai.core.review.loop_ship import manifest_fingerprint

        entries = json.loads(self._read(tree))
        return {name: manifest_fingerprint(entries.get(name)) for name in names}

    async def fingerprints(self, tree: str, names) -> dict:
        """``loop_ship.fingerprint`` of each of ``names`` as snapshot ``tree`` recorded it."""
        return await asyncio.to_thread(self._fingerprints, tree, list(names))

    def close(self):
        shutil.rmtree(self.store, ignore_errors=True)
