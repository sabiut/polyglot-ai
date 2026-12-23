"""A pull request's two commits, in a private copy the reviewers can read.

The copy is a repository of its own, not a worktree: it shares no refs,
configuration or hooks with yours. Git's own ``checkout``, ``archive``
and ``diff`` aren't used on it, because the pull request's
``.gitattributes`` steers them: it can run filters, leave files out, or
turn a file's diff into "binary". The app reads the blobs and compares
them itself.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import threading
import time
import unicodedata
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from polyglot_ai.core.file_ops import FileOperations
from polyglot_ai.core.review import env_template
from polyglot_ai.core.review.loop_changes import ChangeTracker, Changes, TrackingError
from polyglot_ai.core.review.pr.models import PullRequest

#: Larger files are named, not written: no reviewer reads them.
MAX_BYTES = 2_000_000
#: The whole copy. Past it, unchanged files are left out.
MAX_TOTAL = 400_000_000
_FETCH_TIMEOUT = 600
#: Network settings a computer may need to reach GitHub at all. The rest
#: of the user's Git configuration stays out.
_NETWORK = ("http.proxy", "http.sslBackend", "http.sslCAInfo", "http.sslCAPath")
_LFS = b"version https://git-lfs.github.com/spec/"
_SHA = re.compile(r"[0-9a-f]{40,64}")


class Updated(TrackingError):
    """The pull request changed between being described and being fetched."""


class Stopped(Exception):
    pass


@dataclass
class Snapshot:
    root: Path  # the pull request's files, as they are after it
    folder: Path  # everything of this review
    tracker: ChangeTracker
    before: str  # manifests of the changed files
    after: str
    changes: Changes = field(default_factory=Changes)
    #: Changed files the reviewers can't be shown: {"path", "why"}.
    skipped: list[dict] = field(default_factory=list)
    #: Unchanged ones left out, for the reviewer to know they exist.
    left_out: list[str] = field(default_factory=list)
    #: New text hidden from the reviewers as a secret, which the scan doesn't
    #: report as one: "path:line". It could be code.
    hidden: list[str] = field(default_factory=list)
    #: What the pull request does to each changed file, as a keyed fingerprint.
    versions: dict[str, str] = field(default_factory=dict)
    total_files: int = 0
    executables: set[str] = field(default_factory=set)
    transformed: set[str] = field(default_factory=set)

    def before_text(self, path: str) -> str | None:
        """A changed file as it was at the merge base, without its secrets."""
        old = next((f.old_path for f in self.changes.files if f.path == path and f.old_path), path)
        return self._text(self.before, old)

    def after_text(self, path: str) -> str | None:
        """Any file as the pull request leaves it, as a reviewer reads it."""
        text = self._text(self.after, path)
        if text is not None:
            return text
        from polyglot_ai.core.bridge import EventBus
        from polyglot_ai.core.security import redact_secrets_in_content

        ops = FileOperations(EventBus())
        ops.set_project_root(self.root)
        try:
            return redact_secrets_in_content(ops.read(path))
        except (OSError, ValueError):
            return None

    def _text(self, manifest: str, path: str) -> str | None:
        entry = json.loads(self.tracker._read(manifest)).get(path)
        return self.tracker._read(entry[3]) if entry and entry[1] == "text" else None

    def close(self) -> None:
        remove(self.folder)


def remove(folder: Path) -> None:
    def writable(func, path, _error):
        # Git's object files are read-only, which stops their removal on Windows.
        try:
            os.chmod(path, stat.S_IWRITE)
            func(path)
        except OSError:
            pass

    shutil.rmtree(folder, onerror=writable)


def prune(parent: Path, days: int = 7) -> None:
    """Copies left behind when the app was closed during a review."""
    if not parent.is_dir():
        return
    for folder in parent.iterdir():
        if (
            re.fullmatch("[0-9a-f]{32}", folder.name)
            and not folder.is_symlink()
            and folder.is_dir()
            and time.time() - folder.stat().st_mtime > days * 86400
        ):
            remove(folder)


class _Git:
    """Git in the private repository, with none of the user's configuration."""

    def __init__(self, repo: Path, stop: threading.Event, *, protocol: str = "https") -> None:
        git = shutil.which("git")
        if not git:
            raise TrackingError("Reviewing pull requests needs Git.")
        self.git, self.repo, self.stop = git, repo, stop
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        settings = {
            "core.hooksPath": os.devnull,
            "core.fsmonitor": "false",
            "credential.helper": "",
            "protocol.allow": "never",
            f"protocol.{protocol}.allow": "always",
            "gc.auto": "0",
            **self._network(),
        }
        self.env = env | {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GH_PROMPT_DISABLED": "1",
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_CONFIG_COUNT": str(len(settings)),
        }
        for index, (key, value) in enumerate(settings.items()):
            self.env[f"GIT_CONFIG_KEY_{index}"] = key
            self.env[f"GIT_CONFIG_VALUE_{index}"] = value

    def _network(self) -> dict:
        found = {}
        for key in _NETWORK:
            # Outside any repository, so only the system's and the user's own.
            result = subprocess.run(
                [self.git, "config", "--get", key],
                cwd=self.repo.parent,
                capture_output=True,
                timeout=20,
            )
            if result.returncode == 0:
                found[key] = os.fsdecode(result.stdout).strip()
        return found

    def run(self, *args: str, timeout: int = 120) -> bytes:
        process = subprocess.Popen(
            [self.git, *args],
            cwd=self.repo,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    out, err = process.communicate(timeout=0.3)
                    break
                except subprocess.TimeoutExpired:
                    if self.stop.is_set():
                        raise Stopped from None
                    if time.monotonic() > deadline:
                        raise TrackingError("Fetching the pull request took too long.") from None
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
        if process.returncode:
            from polyglot_ai.core.security import redact_secrets_in_content

            said = redact_secrets_in_content(os.fsdecode(err).strip())[-300:]
            raise TrackingError(f"Git couldn't fetch the pull request: {said}")
        return out

    def tree(self, commit: str) -> dict[str, tuple[int, str, str, int]]:
        """Path → (mode, kind, blob, size) of every entry in ``commit``."""
        found = {}
        for item in self.run("ls-tree", "-r", "-l", "-z", commit).split(b"\0"):
            if not item:
                continue
            meta, raw = item.split(b"\t", 1)
            mode, kind, sha, size = meta.split()
            found[os.fsdecode(raw)] = (
                int(mode, 8),
                kind.decode(),
                sha.decode(),
                0 if size == b"-" else int(size),
            )
        return found

    def blobs(self, shas):
        """The contents of ``shas``, one at a time."""
        process = subprocess.Popen(
            [self.git, "cat-file", "--batch"],
            cwd=self.repo,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            for sha in shas:
                if self.stop.is_set():
                    raise Stopped
                process.stdin.write(sha.encode() + b"\n")
                process.stdin.flush()
                header = process.stdout.readline().split()
                if len(header) != 3 or header[1] != b"blob":
                    raise TrackingError("A file of the pull request couldn't be read.")
                data = process.stdout.read(int(header[2]))
                process.stdout.read(1)
                yield data
        finally:
            process.kill()
            process.communicate()


def _unsafe(name: str, *, windows: bool = os.name == "nt") -> bool:
    parts = name.split("/")
    # Windows drops a last dot or space, so "a.py." would be written over "a.py".
    if windows and ("\\" in name or ":" in name or any(p[-1:] in (".", " ") for p in parts)):
        return True
    return name.startswith("/") or any(
        part in ("", ".", "..") or part.lower() == ".git" for part in parts
    )


def _why_not(name: str, entry) -> str:
    """Why a file can't be shown to the reviewers; "" when it can."""
    mode, kind, _sha, size = entry
    if kind == "commit":
        return "a submodule"
    if stat.S_ISLNK(mode):
        return "a symbolic link"
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return "its name can't be read"
    if env_template.is_template(name) and size <= env_template.MAX_BYTES:
        return ""
    if FileOperations._read_block(Path(name), directory=False):
        return "private or hidden"
    return "larger than 2 MB" if size > MAX_BYTES else ""


_HIDDEN = "[SECRET_REDACTED]"
#: What a hidden value may be without a second look: one word, a placeholder,
#: or a value read from the environment. None of them runs anything.
_WORD = re.compile(
    r"(?:[\w.\-/+=]*|<[\w\- ]*>|\$\w+|\$\{\w+\}|\$\{\{[\w.]*\}\}"
    r"|(?:os\.)?(?:environ(?:\.get)?|getenv)[\[(]|process\.env\[)[;)\]}]*"
)
_KEY_EDGE = re.compile(r"[\s\"'+,#*|>\\]*-----(?:BEGIN|END) [A-Z0-9 ]+-----[\s\"'+,;)\\nr]*")


def _suspects(raw: str, redacted: str) -> dict[int, str]:
    """Lines whose hidden part isn't a secret the scan reports, nor a plain word.

    Hiding goes by the look of things and takes too much rather than too
    little, so a pull request could write code that nobody is shown.
    """
    from polyglot_ai.core.security import find_secrets

    if _HIDDEN not in redacted:
        return {}
    known: dict[int, int] = {}
    for line, _kind, _certain, value in find_secrets(raw):
        for at in range(line, line + value.count("\n") + 1):
            known[at] = known.get(at, 0) + 1
    found = {}
    for number, (was, now) in enumerate(zip(raw.split("\n"), redacted.split("\n")), 1):
        if (
            was == now
            or _KEY_EDGE.fullmatch(was)
            or known.get(number, 0) >= max(1, now.count(_HIDDEN))
        ):
            continue
        # What is left of the line, in order, shows what was taken out of it.
        pieces, at, gone = now.split(_HIDDEN), 0, []
        if len(pieces) > 1:
            at = len(pieces[0])
            for piece in pieces[1:-1]:
                start = was.find(piece, at)
                gone.append(was[at:start])
                at = start + len(piece)
            gone.append(was[at : len(was) - len(pieces[-1])])
        else:
            gone.append(was)
        if not all(_WORD.fullmatch(part) for part in gone):
            found[number] = was
    return found


def _shown(name: str) -> str:
    return name.encode("utf-8", "replace").decode("utf-8")


def fetch(
    pr: PullRequest,
    folder: Path,
    *,
    key: bytes,
    stop: threading.Event | None = None,
    url: str = "",
    protocol: str = "https",
) -> Snapshot:
    """Fetch ``pr`` into ``folder``. Blocks: run it in a thread.

    ``url`` and ``protocol`` are for tests, which have no network.
    """
    if not _SHA.fullmatch(pr.head) or not _SHA.fullmatch(pr.merge_base):
        raise TrackingError("The host gave no commits for this pull request.")
    folder.mkdir(mode=0o700, parents=True)
    try:
        return _fetch(pr, folder, key, stop or threading.Event(), url, protocol)
    except BaseException:
        remove(folder)
        raise


def _gitlab_size(pr, git, changed, before, after, old, wanted):
    """Compare original blobs in memory, retaining only counts for consent."""
    from ..loop_changes import _blocks, _DIFF_ALL, _DIFF_FILE

    pr.files = len(changed)
    pr.additions = pr.deletions = 0
    pr.partial_stats = False
    pairs = []
    remaining = MAX_TOTAL
    for name in sorted(changed):
        if (
            (name in before and name not in old)
            or (name in after and name not in wanted)
            or env_template.is_template(name)
        ):
            pr.partial_stats = True
            continue
        left, right = old.get(name), wanted.get(name)
        if left and right and left[2] == right[2]:
            continue
        remaining -= sum(entry[3] for entry in (left, right) if entry)
        if remaining < 0:
            pr.partial_stats = True
            break
        pairs.append((left, right))

    def check():
        if git.stop.is_set():
            raise Stopped

    def lines(data):
        # Latin-1 maps each byte one-to-one. Keep CR and missing final LF distinct.
        return [s for s in re.split(r"(?<=\n)", data.decode("latin1")) if s]

    deadline = time.monotonic() + _DIFF_ALL
    shas = (entry[2] for pair in pairs for entry in pair if entry)
    with closing(git.blobs(shas)) as blobs:
        for left, right in pairs:
            check()
            if time.monotonic() >= deadline:
                pr.partial_stats = True
                break
            a = next(blobs) if left else b""
            b = next(blobs) if right else b""
            if b"\0" in a or b"\0" in b or a.startswith(_LFS) or b.startswith(_LFS):
                pr.partial_stats = True
                continue
            if not a or not b:
                pr.additions += b.count(b"\n") + int(bool(b) and not b.endswith(b"\n"))
                pr.deletions += a.count(b"\n") + int(bool(a) and not a.endswith(b"\n"))
                continue
            if a.count(b"\n") + b.count(b"\n") > 250_000:
                pr.partial_stats = True
                continue
            groups = _blocks(
                lines(a), lines(b), min(deadline, time.monotonic() + _DIFF_FILE), check
            )
            for group in groups:
                for kind, i, j, k, end in group:
                    if kind != "equal":
                        pr.deletions += j - i
                        pr.additions += end - k


def _fetch(pr, folder, key, stop, url, protocol) -> Snapshot:
    repo, root, store = folder / "repo", folder / "files", folder / "store"
    for path in (repo, root, store):
        path.mkdir(mode=0o700)
    git = _Git(repo, stop, protocol=protocol)
    git.run("init", "-q", "--bare", "--template=", ".")
    credentials = []
    if not url:
        url = f"https://{pr.host}/{pr.owner}/{pr.repo}.git"
        # The token goes to this fetch and nothing else; Git runs the helper.
        cli = "glab" if pr.provider == "gitlab" else "gh"
        if pr.provider == "gitlab":
            from .gitlab import environment

            git.env = environment(git.env)
        helper = shlex.quote(Path(shutil.which(cli) or cli).as_posix())
        credentials = ["-c", f"credential.helper=!{helper} auth git-credential"]
    git.run(
        *credentials,
        "fetch",
        "-q",
        "--no-tags",
        "--no-recurse-submodules",
        "--depth=1",
        url,
        pr.merge_base,
        f"+refs/{'merge-requests' if pr.provider == 'gitlab' else 'pull'}/{pr.number}/head:refs/review/head",
        timeout=_FETCH_TIMEOUT,
    )
    if git.run("rev-parse", "refs/review/head").decode().strip() != pr.head:
        raise Updated("The pull request was updated while it was being fetched.")

    before, after = git.tree(pr.merge_base), git.tree(pr.head)
    if bad := next((name for name in after if _unsafe(name)), None):
        raise TrackingError(f"The pull request has an unsafe path: {_shown(bad)!r}.")
    # On a disk that ignores case, one of two such files would replace the
    # other, and the reviewers would read the wrong one. Neither is written.
    seen: dict[str, list[str]] = {}
    for name in after:
        seen.setdefault(unicodedata.normalize("NFC", name).casefold(), []).append(name)
    clashing = {name for names in seen.values() if len(names) > 1 for name in names}

    changed = {
        name
        for name in before.keys() | after.keys()
        if (before.get(name) or ())[:3] != (after.get(name) or ())[:3]
    }
    snapshot = Snapshot(root, folder, ChangeTracker(root, store, None, key=key), "", "")
    snapshot.total_files = len(after)
    snapshot.executables = {name for name, entry in after.items() if entry[0] == 0o100755}
    wanted, reasons = {}, {}
    total = 0
    # Changed files first, so that the size limit only costs unchanged ones.
    for name in sorted(after, key=lambda n: (n not in changed, n)):
        if name not in changed and env_template.is_template(name):
            continue
        why = _why_not(name, after[name])
        if not why:
            total += after[name][3]
            if total > MAX_TOTAL:
                why = "the project is very large"
            elif name in clashing and name not in changed:
                why = "its name differs from another only by case"
        if why:
            reasons[name] = why
        else:
            wanted[name] = after[name]
    old = {}
    for name in sorted(changed & before.keys()):
        if why := _why_not(name, before[name]):
            reasons.setdefault(name, why)
        else:
            old[name] = before[name]

    if pr.provider == "gitlab":
        _gitlab_size(pr, git, changed, before, after, old, wanted)
    entries: tuple[dict, dict] = ({}, {})
    suspects: dict[str, dict[int, str]] = {}
    tracker = snapshot.tracker
    for name, data in zip(wanted, git.blobs(e[2] for e in wanted.values())):
        pointer = data.startswith(_LFS) and len(data) < 1024
        if name in changed:
            entry = tracker._entry_from_bytes(name, data, after[name][0])
            entries[1][name] = entry
            if entry[1] == "template":
                if not env_template.clean(entry[3]):
                    reasons[name] = entry[3]
                continue  # Never materialise templates for the model's file tools.
            if entry[1] == "text":
                if pointer:
                    reasons[name] = "kept in Git LFS"
                redacted = tracker._read(entry[3])
                if odd := _suspects(data.decode("utf-8", "replace"), redacted):
                    suspects[name] = odd
                safe = redacted.encode()
                if safe != data:
                    snapshot.transformed.add(name)
                data = safe
            else:
                reasons[name] = "private" if entry[1] == "withheld" else "not a text file"
        # Keep the pointer in the diff, but never index or test it as file content.
        if pointer:
            continue
        if name in clashing:
            continue  # its diff is shown; there is no file to open
        path = root / name
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as file:
                file.write(data)
        except OSError:
            reasons[name] = "it couldn't be written on this computer"
    for name, data in zip(old, git.blobs(e[2] for e in old.values())):
        entries[0][name] = tracker._entry_from_bytes(name, data, before[name][0])
        if suspects and not env_template.is_template(
            name
        ):  # a line that was there before is not the pull request's
            lines = set(data.decode("utf-8", "replace").split("\n"))
            for odd in suspects.values():
                for number in [n for n, line in odd.items() if line in lines]:
                    del odd[number]
    snapshot.hidden = [f"{_shown(name)}:{n}" for name, odd in sorted(suspects.items()) for n in odd]
    # A change to something that can't be shown is still a change: it is
    # named, by an entry that holds its hash and nothing of its contents.
    for side, tree in ((entries[0], before), (entries[1], after)):
        for name in changed & tree.keys():
            if name not in side:
                side[_shown(name)] = [tree[name][0] & 0o111, "withheld", tree[name][2]]

    snapshot.before = tracker._put(json.dumps(entries[0], sort_keys=True).encode())
    snapshot.after = tracker._put(json.dumps(entries[1], sort_keys=True).encode())

    def check() -> None:
        if stop.is_set():
            raise Stopped

    snapshot.changes = tracker._changes(snapshot.before, snapshot.after, check)
    shown = {f.path for f in snapshot.changes.files}
    snapshot.skipped = [
        {"path": _shown(name), "why": why}
        for name, why in sorted(reasons.items())
        if _shown(name) in shown
    ]
    old_names, new_names = ({_shown(n): n for n in tree} for tree in (before, after))
    for file in snapshot.changes.files:
        sides = (
            before.get(old_names.get(file.old_path or file.path)),
            after.get(new_names.get(file.path)),
        )
        text = json.dumps([file.old_path, *(side and side[:3] for side in sides)])
        snapshot.versions[file.path] = hmac.new(key, text.encode(), "sha256").hexdigest()[:32]
    if pr.provider == "gitlab":
        pr.partial_stats |= bool(snapshot.skipped)
    snapshot.left_out = [_shown(name) for name in sorted(reasons) if name not in changed]
    return snapshot
