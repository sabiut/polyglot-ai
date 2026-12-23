"""After an approved review loop: the reviewed work into Git.

The loop never commits on its own. These helpers read the repository's
state, work out which routes make sense (commit, push, a pull request),
and carry out the one the user confirmed. Only the files the loop
changed are committed, and only while they still match what the
reviewer approved. Nothing here amends, rebases, merges or forces.

Everything that runs Git or ``gh`` is blocking: call it in a thread.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

_TIMEOUT = 60
_NETWORK_TIMEOUT = 180

#: Route keys, in the order they are usually offered.
COMMIT = "commit"
COMMIT_PUSH = "commit_push"
COMMIT_PR = "commit_pr"
PUSH_PR = "push_pr"
BRANCH_PR = "branch_pr"
ROUTES = (COMMIT, COMMIT_PUSH, COMMIT_PR, PUSH_PR, BRANCH_PR)
#: Routes that open (or add to) a pull request.
PR_ROUTES = frozenset({COMMIT_PR, PUSH_PR, BRANCH_PR})
#: How a project takes changes on its default branch.
SOLO, TEAM = "solo", "team"


class ShipError(Exception):
    """A Git or ``gh`` step failed. ``output`` is what the command said."""

    def __init__(self, message: str, output: str = "", *, protected: bool = False):
        super().__init__(message)
        self.output = output
        #: The remote refused a push to a protected branch.
        self.protected = protected


def _env() -> dict:
    # Never wait for a password or a question nobody can see.
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}


def _run(args, root, *, timeout=_TIMEOUT, stdin: bytes | None = None):
    return subprocess.run(
        args,
        cwd=root,
        input=stdin,
        capture_output=True,
        timeout=timeout,
        env=_env(),
    )


def _text(data: bytes) -> str:
    return os.fsdecode(data).strip()


# ── What the repository looks like ──────────────────────────────────


@dataclass(frozen=True)
class GitFacts:
    repo: bool
    #: None for a detached HEAD.
    branch: str | None = None
    #: The branch pull requests go to, when it can be told.
    default: str | None = None
    upstream: str | None = None
    #: The remote a push goes to, if there is one.
    remote: str | None = None
    #: Host and path only: never the credentials a URL can carry.
    remote_url: str = ""
    ahead: int = 0
    behind: int = 0
    #: "a merge", "a rebase", … when Git is in the middle of one.
    busy: str = ""
    gh: bool = False
    head: str = ""
    git_dir: str = ""
    # Detect changes to fetch and push destinations without retaining credentials.
    remote_id: str = ""

    @property
    def on_default(self) -> bool:
        return bool(self.branch) and self.branch == self.default


def _safe_url(url: str) -> str:
    """``url`` without a user name, password or token."""
    url = url.strip()
    match = re.match(r"^([a-z+]+://)(?:[^@/]*@)?(.*)$", url)
    if match:
        return match.group(1) + match.group(2)
    return re.sub(r"^[^@/:]+@", "", url)  # git@host:owner/repo


def read_facts(root) -> GitFacts:
    """The repository's branch, remote and state, as seen from ``root``."""
    git = shutil.which("git")
    root = Path(root)
    if not git:
        return GitFacts(repo=False)

    def out(*args: str) -> str | None:
        result = _run([git, *args], root)
        return _text(result.stdout) if result.returncode == 0 else None

    git_dir = out("rev-parse", "--absolute-git-dir")
    if not git_dir:
        return GitFacts(repo=False)
    marks = (
        ("MERGE_HEAD", "a merge"),
        ("rebase-merge", "a rebase"),
        ("rebase-apply", "a rebase"),
        ("CHERRY_PICK_HEAD", "a cherry-pick"),
        ("REVERT_HEAD", "a revert"),
        ("BISECT_LOG", "a bisect"),
    )
    busy = next((what for name, what in marks if (Path(git_dir) / name).exists()), "")
    branch = out("symbolic-ref", "--quiet", "--short", "HEAD")
    remotes = (out("remote") or "").split()
    remote = None
    if branch:
        remote = out("config", "--get", f"branch.{branch}.remote")
        if remote == ".":
            remote = None
    if remote not in remotes:
        remote = "origin" if "origin" in remotes else (remotes[0] if remotes else None)
    remote_url = remote_id = ""
    if remote:
        fetch = out("remote", "get-url", remote)
        push_urls = out("remote", "get-url", "--push", "--all", remote)
        if not fetch or not push_urls or len(push_urls.splitlines()) != 1:
            busy = busy or "an ambiguous remote configuration"
        else:
            remote_id = hashlib.sha256(os.fsencode(fetch + "\0" + push_urls)).hexdigest()
            remote_url = _safe_url(push_urls)
    default = None
    if remote:
        head = out("symbolic-ref", "--quiet", "--short", f"refs/remotes/{remote}/HEAD")
        if head and head.startswith(remote + "/"):
            default = head[len(remote) + 1 :]
    if not default:
        for name in ("main", "master", "trunk", "develop"):
            if out("show-ref", "--verify", "--quiet", f"refs/heads/{name}") is not None:
                default = name
                break
    if not default and branch and branch in ("main", "master"):
        default = branch  # a new repository: the branch has no commit yet
    upstream = out("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}") if branch else None
    ahead = behind = 0
    if upstream:
        counts = (out("rev-list", "--left-right", "--count", "@{u}...HEAD") or "").split()
        if len(counts) == 2 and all(c.isdigit() for c in counts):
            behind, ahead = int(counts[0]), int(counts[1])
    return GitFacts(
        repo=True,
        head=out("rev-parse", "--verify", "HEAD") or "",
        git_dir=str(Path(git_dir).resolve()),
        branch=branch,
        default=default,
        upstream=upstream,
        remote=remote,
        remote_url=remote_url,
        remote_id=remote_id,
        ahead=ahead,
        behind=behind,
        busy=busy,
        gh=bool(shutil.which("gh")),
    )


def verify_checkout(root, expected: GitFacts, branch: str, head: str) -> GitFacts:
    """Recheck the local checkout and the destination the user confirmed."""
    current = read_facts(root)
    if (
        not current.repo
        or current.busy
        or current.git_dir != expected.git_dir
        or current.branch != branch
        or current.head != head
        or current.default != expected.default
        or current.remote != expected.remote
        or current.remote_id != expected.remote_id
    ):
        raise ShipError(
            "The repository, branch, HEAD or remote changed. Review the current checkout before continuing."
        )
    return current


def open_pr(root, branch: str) -> tuple[int, str] | None:
    """``(number, url)`` of the branch's open pull request, if ``gh`` can tell."""
    gh = shutil.which("gh")
    if not gh or not branch:
        return None
    try:
        result = _run([gh, "pr", "view", branch, "--json", "number,url,state"], root, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    try:
        data = json.loads(result.stdout or b"{}")
    except ValueError:
        return None
    if (
        isinstance(data, dict)
        and data.get("state") == "OPEN"
        and isinstance(data.get("number"), int)
        and isinstance(data.get("url"), str)
    ):
        return data["number"], data["url"]
    return None


# ── Which routes make sense ─────────────────────────────────────────


def routes(facts: GitFacts, mode: str | None, pr: tuple[int, str] | None = None):
    """``(route keys, why none)``: the primary route first.

    ``mode`` is how the project takes changes on its default branch
    (``SOLO`` or ``TEAM``), or None when that hasn't been asked yet: the
    caller asks first, and both kinds of route are offered meanwhile.
    """
    if not facts.repo:
        return [], "This project isn't a Git repository, so there's nothing to commit to."
    if facts.busy:
        return [], (
            f"Git is in the middle of {facts.busy}. Finish or abort it first, "
            "then commit from Source Control."
        )
    if not facts.branch:
        return [], "Git isn't on a branch (detached HEAD). Switch to a branch first."
    if not facts.remote:
        return [COMMIT], ""
    if not facts.on_default:
        if pr:
            return [PUSH_PR, COMMIT], ""
        if not facts.default:
            # No branch to open a pull request against.
            return [COMMIT_PUSH, COMMIT], ""
        return [COMMIT_PR, COMMIT], ""
    if mode == TEAM:
        return [BRANCH_PR, COMMIT], ""
    if mode == SOLO:
        return [COMMIT_PUSH, COMMIT, BRANCH_PR], ""
    return [COMMIT_PUSH, BRANCH_PR, COMMIT], ""


def request_name(pr: tuple[int, str], *, short=False) -> str:
    if "/-/merge_requests/" in pr[1]:
        return f"MR !{pr[0]}" if short else f"merge request !{pr[0]}"
    return f"PR #{pr[0]}" if short else f"pull request #{pr[0]}"


def label(route: str, pr: tuple[int, str] | None = None) -> str:
    return {
        COMMIT: "Commit",
        COMMIT_PUSH: "Commit and push",
        COMMIT_PR: "Commit and open PR",
        PUSH_PR: f"Commit and push to {request_name(pr, short=True)}" if pr else "Commit and push",
        BRANCH_PR: "New branch and PR",
    }[route]


def steps(route: str, facts: GitFacts, files: int, branch: str = "", pr=None) -> list[str]:
    """What a route does, one step per line, for the confirmation."""
    what = f"{files} file{'s' if files != 1 else ''}"
    target = branch if route == BRANCH_PR else facts.branch
    out = []
    if route == BRANCH_PR:
        out.append(f"Create the branch {branch} from {facts.branch}, keeping the changes.")
    out.append(f"Commit {what} on {target}.")
    if route in (COMMIT_PUSH, COMMIT_PR, PUSH_PR, BRANCH_PR):
        out.append(f"Push {target} to {facts.remote}.")
    if route in (COMMIT_PR, BRANCH_PR):
        out.append(f"Open a pull request from {target} into {facts.default}.")
    if route == PUSH_PR and pr:
        out.append(f"The push updates {request_name(pr)}.")
    return out


def branch_name(task: str, existing=frozenset()) -> str:
    """``loop/<a few words of the task>``, not already taken."""
    words = re.findall(r"[a-z0-9]+", (task or "").lower())
    slug = ""
    for word in words:
        if len(slug) + len(word) + 1 > 40:
            break
        slug = f"{slug}-{word}" if slug else word
    # Cut short, it can end on a word that leads nowhere: "due-dates-and".
    slug = re.sub(r"(?:-(?:a|an|and|as|at|by|for|from|in|of|on|or|so|the|to|with))+$", "", slug)
    name = "loop/" + (slug or "changes")
    candidate, n = name, 2
    while candidate in existing:
        candidate, n = f"{name}-{n}", n + 1
    return candidate


def local_branches(root) -> set[str]:
    git = shutil.which("git")
    if not git:
        return set()
    result = _run([git, "for-each-ref", "--format=%(refname:short)", "refs/heads"], root)
    return set(_text(result.stdout).splitlines()) if result.returncode == 0 else set()


def valid_branch(root, name: str) -> bool:
    git = shutil.which("git")
    if not git or not name or name.startswith("-"):
        return False
    return _run([git, "check-ref-format", "--branch", name], root).returncode == 0


def uncommitted(root) -> list[str]:
    """Uncommitted paths under ``root``, relative to it: changed, new, deleted or staged."""
    git = shutil.which("git")
    if not git:
        return []
    names: set[str] = set()
    for args in (
        ["ls-files", "--modified", "--deleted", "--others", "--exclude-standard", "-z", "--", "."],
        ["diff", "--cached", "--name-only", "--relative", "-z", "--", "."],
    ):
        try:
            result = _run([git, *args], root)
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0:
            names.update(n for n in os.fsdecode(result.stdout).split("\0") if n)
    return sorted(names)


# ── Is it still what was reviewed? ──────────────────────────────────


def fingerprint(root, name: str) -> list | None:
    """A file's identity for the staleness check: None when it doesn't exist.

    Matches ``manifest_fingerprint`` of a snapshot entry: the executable
    bits and a SHA-256 of the contents; for a file withheld from review
    (a secret), only that it was withheld.
    """
    from polyglot_ai.core.file_safety import check_blocked_file
    from polyglot_ai.core.security import is_secret_file

    relative = Path(name)
    if not relative.parts or relative.anchor or ".." in relative.parts or ".git" in relative.parts:
        raise ShipError("An approved path is outside the project.")
    path = Path(root)
    try:
        for part in relative.parts:
            path = path / part
            if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                return ["not a file"]
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not path.is_file():
        return ["not a file"]
    bits = info.st_mode & 0o111
    if is_secret_file(path) or any(check_blocked_file(part) for part in Path(name).parts):
        return [bits, "withheld"]
    with path.open("rb") as source:
        return [bits, hashlib.file_digest(source, "sha256").hexdigest()]


def manifest_fingerprint(entry) -> list | None:
    """``fingerprint`` of a ``ChangeTracker`` snapshot entry."""
    if not entry:
        return None
    if entry[1] in ("text", "binary or large"):
        return [entry[0], entry[2]]
    if entry[1] in ("withheld", "template"):
        return [entry[0], "withheld"]
    return ["unreadable"]


def stale(root, approved: dict) -> list[str]:
    """Approved paths whose files changed since the review."""
    return sorted(
        name
        for name, expected in approved.items()
        if (fingerprint(root, name) or None) != (expected or None)
    )


def withheld(approved: dict) -> list[str]:
    """Paths the reviewer never saw the contents of: never committed by the loop."""
    return sorted(
        name
        for name, value in approved.items()
        if value and (value[-1] == "withheld" or value[0] in ("unreadable", "not a file"))
    )


# ── Doing it ────────────────────────────────────────────────────────


def _git(root, *args: str, stdin: bytes | None = None, timeout=_TIMEOUT) -> str:
    git = shutil.which("git")
    if not git:
        raise ShipError("Git isn't installed.")
    command = next((a for a in args if not a.startswith("-")), "")
    try:
        result = _run([git, *args], root, stdin=stdin, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise ShipError(f"git {command} took too long and was stopped.") from error
    if result.returncode:
        output = (_text(result.stderr) + "\n" + _text(result.stdout)).strip()
        raise ShipError(f"git {command} failed.", output[-4000:])
    return _text(result.stdout)


def _pathspec(paths) -> bytes:
    return b"\0".join(os.fsencode(p) for p in paths)


def switch_branch(root, name: str, *, at: str = "") -> None:
    """A new branch at HEAD, taking the uncommitted changes with it."""
    if not valid_branch(root, name):
        raise ShipError(f"{name} isn't a valid branch name.")
    if name in local_branches(root):
        raise ShipError(f"A branch called {name} already exists.")
    _git(root, "switch", "-c", name, *([at] if at else []))


def commit(
    root, paths, message: str, *, approved: dict | None = None, checkout: GitFacts | None = None
) -> str:
    """Commit exactly ``paths`` as they are in the working tree; the new commit's SHA.

    Changes staged for other paths stay staged and out of the commit. New
    files are marked with intent-to-add only, so a failed commit (a hook
    that refuses it) leaves the index as it was.
    """
    paths = sorted(set(paths))
    if not paths:
        raise ShipError("There is nothing to commit.")
    if not message.strip():
        raise ShipError("The commit message is empty.")
    spec = _pathspec(paths)
    wanted = set(paths)
    untracked = [
        p
        for p in _git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", ".").split(
            "\0"
        )
        if p in wanted
    ]
    if approved is not None:
        if wanted != set(approved):
            raise ShipError("The selected files differ from the approved paths.")
        changed = stale(root, approved)
        if changed:
            raise ShipError(
                "Not committed. Files changed since the review: " + ", ".join(changed[:10])
            )
    if checkout is not None:
        verify_checkout(root, checkout, checkout.branch, checkout.head)
    if untracked:
        _git(
            root,
            "--literal-pathspecs",
            "add",
            "--intent-to-add",
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            stdin=_pathspec(untracked),
        )
    with tempfile.NamedTemporaryFile("wb", suffix=".txt", delete=False) as handle:
        handle.write(message.strip().encode("utf-8") + b"\n")
    try:
        _git(
            root,
            "--literal-pathspecs",
            "commit",
            "--only",
            "--file",
            handle.name,
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            stdin=spec,
            timeout=_NETWORK_TIMEOUT,  # hooks can run the tests
        )
    except ShipError as error:
        if untracked:
            try:
                _git(
                    root,
                    "--literal-pathspecs",
                    "rm",
                    "--cached",
                    "--quiet",
                    "--pathspec-from-file=-",
                    "--pathspec-file-nul",
                    stdin=_pathspec(untracked),
                )
            except ShipError:
                pass
        raise ShipError(
            "The commit didn't go through. Nothing was committed.", error.output
        ) from error
    finally:
        os.unlink(handle.name)
    return _git(root, "rev-parse", "HEAD")


def verify_commit(root, sha: str, parent: str, approved: dict) -> None:
    """Check the actual Git objects, including changes outside a nested project.

    Hooks can alter the index. Never push or release an unexpected tree, and
    never try to undo a local commit on the user's behalf.
    """
    problem = "The local commit differs from the reviewed changes. Inspect it in Source Control before publishing."
    if _git(root, "rev-list", "--parents", "-n", "1", sha).split() != [sha] + (
        [parent] if parent else []
    ):
        raise ShipError(problem)
    git = shutil.which("git")
    prefix = _git(root, "rev-parse", "--show-prefix")
    wanted = {prefix + name: entry for name, entry in approved.items()}
    result = _run(
        [
            git,
            "diff-tree",
            "--root",
            "-r",
            "--no-renames",
            "--no-commit-id",
            "--no-abbrev",
            "--raw",
            "-z",
            sha,
        ],
        root,
    )
    fields = result.stdout.split(b"\0")
    if result.returncode or fields[-1] or len(fields) != 2 * len(wanted) + 1:
        raise ShipError(problem)
    for header, path in zip(fields[::2], fields[1::2]):
        _, mode, _, oid, status = header.split()
        name = os.fsdecode(path)
        if name not in wanted:
            raise ShipError(problem)
        entry = wanted.pop(name)
        if entry is None and status == b"D":
            continue
        if not entry or mode not in (b"100644", b"100755"):
            raise ShipError(problem)
        blob = _run([git, "cat-file", "blob", oid.decode("ascii")], root)
        bits = int(mode, 8) & 0o111
        if blob.returncode or [bits, hashlib.sha256(blob.stdout).hexdigest()] != entry:
            raise ShipError(problem)


_PROTECTED = re.compile(
    r"protected branch|GH006|pre-receive hook declined|not allowed to push|"
    r"push access .* denied|You are not allowed to force|changes must be made through a pull request",
    re.IGNORECASE,
)
_BEHIND = re.compile(r"non-fast-forward|fetch first|\[rejected\]", re.IGNORECASE)


def push(root, remote: str, branch: str, *, set_upstream: bool, sha: str = "") -> None:
    # The branch can move after verification. Send only the verified object.
    source = sha or _git(root, "rev-parse", "--verify", f"refs/heads/{branch}")
    args = ["push", "--", remote, f"{source}:refs/heads/{branch}"]
    try:
        _git(root, *args, timeout=_NETWORK_TIMEOUT)
    except ShipError as error:
        if _PROTECTED.search(error.output):
            raise ShipError(
                f"{remote} refused the push: {branch} is protected. "
                "Changes go in through a pull request.",
                error.output,
                protected=True,
            ) from error
        if _BEHIND.search(error.output):
            raise ShipError(
                f"{remote} has commits on {branch} that this copy doesn't. "
                "The commit stays local: pull, then push.",
                error.output,
            ) from error
        raise ShipError(f"The push to {remote} failed. The commit stays local.", error.output)

    if set_upstream:
        try:
            _git(root, "branch", "--set-upstream-to", f"{remote}/{branch}", branch)
        except ShipError:
            # The push succeeded even if a restricted fetch refspec prevents tracking.
            pass


def create_pr(root, base: str, branch: str, title: str, body: str) -> str:
    """Open a pull request with ``gh``; its URL."""
    gh = shutil.which("gh")
    if not gh:
        raise ShipError("The GitHub CLI (gh) isn't installed.")
    try:
        result = _run(
            [
                gh,
                "pr",
                "create",
                "--base",
                base,
                "--head",
                branch,
                "--title",
                title,
                "--body-file",
                "-",
            ],
            root,
            stdin=body.encode("utf-8"),
            timeout=_NETWORK_TIMEOUT,
        )
    except subprocess.TimeoutExpired as error:
        raise ShipError("gh pr create took too long and was stopped.") from error
    output = (_text(result.stdout) + "\n" + _text(result.stderr)).strip()
    if result.returncode:
        raise ShipError("gh couldn't open the pull request.", output[-4000:])
    urls = re.findall(r"https?://\S+", output)
    return urls[-1] if urls else ""


def compare_url(remote_url: str, base: str, branch: str) -> str:
    """Where to open a pull request by hand, for GitHub and GitLab remotes."""
    match = re.match(
        r"^(?:[a-z+]+://)?(?:[^@/]*@)?([^/:]+)[:/](.+?)(?:\.git)?/?$", remote_url or ""
    )
    if not match:
        return ""
    host, path = match.group(1).lower(), match.group(2)
    if host == "github.com":
        return f"https://github.com/{path}/compare/{base}...{branch}?expand=1"
    if "gitlab" in host:
        return (
            f"https://{host}/{path}/-/merge_requests/new"
            f"?merge_request%5Bsource_branch%5D={branch}&merge_request%5Btarget_branch%5D={base}"
        )
    return ""


# ── Release ─────────────────────────────────────────────────────────

_RELEASE_WORD = re.compile(r"\brelease\b", re.IGNORECASE)
_RELEASE_HEADING = re.compile(r"^#+ .*\breleas", re.IGNORECASE | re.MULTILINE)
_RELEASE_TARGET = re.compile(r"^release\s*:", re.MULTILINE)


def release_doc(root) -> str | None:
    """The file that says how this project releases, relative to ``root``."""
    root = Path(root)

    def read(name: str) -> str:
        try:
            return (root / name).read_text(encoding="utf-8", errors="replace")[:200_000]
        except OSError:
            return ""

    for name in ("RELEASING.md", "RELEASE.md", "docs/RELEASING.md", "docs/release.md"):
        if (root / name).is_file():
            return name
    docs = root / "docs"
    if docs.is_dir():
        for path in sorted(docs.glob("releas*.md")):
            if path.is_file():
                return path.relative_to(root).as_posix()
    if _RELEASE_HEADING.search(read("CONTRIBUTING.md")):
        return "CONTRIBUTING.md"
    for name in ("CLAUDE.md", "AGENTS.md"):
        if _RELEASE_WORD.search(read(name)):
            return name
    for name in ("Makefile", "justfile", "Justfile"):
        if _RELEASE_TARGET.search(read(name)):
            return name
    return None


def release_request(doc: str, commit_sha: str, branch: str) -> str:
    return (
        f"The review loop's changes are committed on {branch} as {commit_sha[:12]}. "
        f"Release them as {doc} describes. Read it first and follow it step by step; "
        "if it leaves a decision open (the version number, for example), ask me. "
        "Stop and tell me if a step fails."
    )


# ── The builder's draft ─────────────────────────────────────────────


@dataclass
class Draft:
    subject: str
    body: str = ""
    pr_title: str = ""
    pr_body: str = ""
    #: The builder wrote it; False when the app had to.
    by_builder: bool = True

    @property
    def message(self) -> str:
        return self.subject.strip() + (f"\n\n{self.body.strip()}" if self.body.strip() else "")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data) -> Draft | None:
        if not isinstance(data, dict) or not isinstance(data.get("subject"), str):
            return None
        fields = {k: data.get(k) for k in ("subject", "body", "pr_title", "pr_body")}
        if not all(isinstance(v, str) for v in fields.values()):
            return None
        return cls(**fields, by_builder=data.get("by_builder") is not False)


def draft_request(reviewer: str, round_: int, declined: str = "") -> str:
    verdict = (
        f"Only the selected scope passed in round {round_}. {reviewer} still requested changes for declined findings {declined}. Do not claim full approval. "
        if declined
        else f"{reviewer} reviewed your changes in round {round_} and approved them. "
    )
    return (
        verdict
        + "Describe the changes without copying private prompts, attachments or credentials. "
        "Nothing is committed yet. Don't change any files and don't run anything.\n\n"
        "Draft the commit message and a pull request description for the changes, "
        "in exactly this format:\n\n"
        "COMMIT SUBJECT: <one line, at most 72 characters, saying what the change does>\n"
        "COMMIT BODY:\n<a few short lines: what changed and why>\n"
        "PR TITLE: <one line>\n"
        "PR BODY:\n<what changed, why, and how it was checked>\n\n"
        "The user reviews and edits this before anything is committed."
    )


_SECTION = re.compile(
    r"^\s*\**\s*(COMMIT SUBJECT|COMMIT BODY|PR TITLE|PR BODY)\s*\**\s*:\s*\**",
    re.IGNORECASE | re.MULTILINE,
)


def parse_draft(text: str) -> Draft | None:
    """The builder's draft, or None when it isn't in the asked-for format."""
    text = re.sub(r"^```[a-z]*\s*$", "", text or "", flags=re.MULTILINE)
    marks = list(_SECTION.finditer(text))
    parts: dict[str, str] = {}
    for i, mark in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        value = text[mark.end() : end]
        value = re.sub(r"^\s*STATUS:.*$", "", value, flags=re.MULTILINE | re.IGNORECASE)
        parts.setdefault(mark.group(1).upper(), value.strip())
    subject = parts.get("COMMIT SUBJECT", "").splitlines()[0:1]
    subject = subject[0].strip().strip("`*").strip() if subject else ""
    if not subject:
        return None
    title = (parts.get("PR TITLE", "").splitlines() or [""])[0].strip().strip("`*").strip()
    return Draft(
        subject=subject[:100],
        body=parts.get("COMMIT BODY", ""),
        pr_title=(title or subject)[:200],
        pr_body=parts.get("PR BODY", ""),
    )


def fallback_draft(state) -> Draft:
    """A message made from the task and the fixed findings, when the builder gave none."""
    first = next((line.strip() for line in (state.task or "").splitlines() if line.strip()), "")
    first = re.sub(r"^/(loop|audit)\b\s*", "", first).strip().strip('"').strip()
    subject = first[:1].upper() + first[1:] if first else "Changes from the review loop"
    if len(subject) > 72:
        subject = subject[:72].rsplit(" ", 1)[0].rstrip(",.;:")
    fixed = [f for f in state.ledger.values() if f.status == "fixed"]
    body = "\n".join(f"- {f.title}" for f in fixed[:12])
    count = len(getattr(state, "approved", {}))
    summary = f"Reviewed changes to {count} file{'s' if count != 1 else ''}."
    return Draft(
        subject=subject.rstrip("."),
        body=("Fixed in review:\n" + body) if body else "",
        pr_title="Changes from the review loop",
        pr_body=summary,
        by_builder=False,
    )


def review_section(state, names: dict[str, str], checks: str, *, summary_only: bool = False) -> str:
    """The pull request's *Review* section, written by the app from the loop."""
    reviewer = names.get(state.reviewer_id, state.reviewer_id)
    builder = names.get(state.builder_id, state.builder_id)
    rounds = f"{state.round} round{'s' if state.round != 1 else ''}"
    if getattr(state, "scoped_approval", False):
        outcome = (
            f"Built by {builder}. Only the selected scope passed after {rounds}. "
            f"{reviewer} still requested changes for declined findings {state.rounds[-1].declined_only}."
        )
    else:
        outcome = f"Built by {builder} and approved by {reviewer} after {rounds}."
    lines = ["## Review", "", outcome]
    if getattr(state, "verification_plan", None):
        from polyglot_ai.core.review import loop_verification as verification

        score = verification.level(state)
        lines.extend(["", f"Verification level {score} · {verification.LEVELS[score]}"])
        gaps = verification.missing(state)
        if gaps:
            lines.append("Unverified steps · " + ", ".join(gaps))
    if state.waived:
        lines.extend(["", "Accepted by the user without its checks passing."])
    fixed = [f for f in state.ledger.values() if f.status == "fixed"]
    withdrawn = [f for f in state.ledger.values() if f.status == "withdrawn"]
    parked = [f for f in state.ledger.values() if f.status == "parked"]
    if summary_only:
        # Requirements, finding titles and logs can quote the private request.
        unchecked = sum(r.get("status") == "unverified" for r in state.requirements)
        lines.extend(
            [
                "",
                f"Findings: {len(fixed)} fixed, {len(withdrawn)} withdrawn, {len(parked)} parked.",
                f"Unverified requirements: {unchecked}.",
            ]
        )
        if not state.waived:
            lines.extend(
                ["", "Checks passed." if state.checks_ok() else "No passing checks recorded."]
            )
        return "\n".join(lines)
    if fixed:
        lines.append("")
        lines.append("Fixed in review:")
        lines.extend(f"- {f.id} [{f.severity}] {f.title}" for f in fixed)
    if withdrawn:
        lines.append("")
        lines.append("Withdrawn: " + ", ".join(f"{f.id} {f.title}" for f in withdrawn))
    if parked:
        lines.append("")
        lines.append(
            f"Not sent back to the builder: {len(parked)} "
            + ("finding" if len(parked) == 1 else "findings")
            + " ("
            + ", ".join(sorted({f.parked_because for f in parked if f.parked_because}) or ["low"])
            + ")."
        )
    lines.append("")
    lines.append(f"Checks: {checks}")
    unverified = [r["text"] for r in state.requirements if r.get("status") == "unverified"]
    if unverified:
        lines.append("")
        lines.append("Not verified by the review:")
        lines.extend(f"- {text}" for text in unverified)
    return "\n".join(lines)
