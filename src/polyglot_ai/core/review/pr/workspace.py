"""Explicit local actions on a completed review."""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import subprocess
import tarfile
import threading
import time
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

from polyglot_ai.core.file_ops import FileOperations
from polyglot_ai.core.security import redact_secrets_in_content

from .. import env_template, loop_ship
from ..loop_changes import fingerprint_key
from . import github, gitlab, posting, report, snapshot
from .github import GitHubError
from .models import PrReview, PullRequest, State


def _validate(review):
    pr = review.pr
    if pr.provider == "github":
        posting.validate_target(review)
    elif (
        pr.provider != "gitlab"
        or review.state != State.READY
        or gitlab.parse_link(pr.url) != (pr.host, pr.owner, pr.repo, pr.number)
    ):
        raise GitHubError("Open a finished review with a valid destination.")


def fix_items(review: PrReview):
    items = [f"{f.id} · {f.where}\n{report.comment(f)}" for f in review.in_order() if f.ticked]
    if not items:
        raise GitHubError("Select at least one finding first.")
    return items


def check_checkout(root, branch, head, remote, *, clean=True, remote_id=None, facts=None):
    """Require a clean start. Existing builder edits are expected on later passes."""
    facts = facts or loop_ship.read_facts(root)
    if unread := loop_ship.ssh_problem(facts):
        raise GitHubError(unread)
    url = loop_ship.repository(facts.remote_url)
    if (
        not facts.repo
        or not branch
        or not facts.remote_id
        or facts.branch != branch
        or facts.head != head
        or facts.on_default
        or facts.busy
        or not url
        or url.casefold() != remote.casefold()
        or (remote_id is not None and remote_id not in (facts.remote_id, facts.legacy_remote_id))
        or loop_ship._git(root, "rev-parse", "--show-prefix")
        or (
            clean
            and loop_ship._git(root, "status", "--porcelain", "--untracked-files=normal").strip()
        )
    ):
        raise GitHubError(
            "Open the repository root on the reviewed branch, commit and remote."
            + (" Start with a clean checkout." if clean else "")
        )
    return dict(branch=branch, head=head, remote=remote, remote_id=facts.remote_id)


def checkout_problem(root, binding, *, facts=None):
    if not binding:
        return ""
    try:
        validated = check_checkout(root, **binding, clean=False, facts=facts)
        # Upgrade legacy URL-only bindings before the resumed loop saves its state.
        binding["remote_id"] = validated["remote_id"]
    except (GitHubError, loop_ship.ShipError, OSError, subprocess.SubprocessError) as exc:
        if str(exc) in loop_ship.SSH_PROBLEMS:
            return f"PR fixes paused. {exc}"
        return "PR fixes paused. Restore the original repository root, remote, branch and commit before resuming."
    return ""


def _live_source(pr, *, details=False, scope=None):
    """Check the provider's open request and its source, including upstream PRs from forks."""
    if pr.provider == "github":
        login = github._json(["api", "--hostname", pr.host, "user"])["login"]
        raw = github._api(pr, f"pulls/{pr.number}")
        head = raw["head"]
        repo = head.get("repo") or {}
        source = repo.get("full_name")
        target = (raw.get("base") or {}).get("ref", "")
        if scope and (
            target != scope["target"] or github._merge_base(pr, target) != scope["merge_base"]
        ):
            raise GitHubError("The original review target or merge base changed.")
        default = repo.get("default_branch")
        valid = (
            source
            and raw["state"] == "open"
            and raw["user"]["login"] == login
            and head["ref"] == pr.branch
            and head["sha"] == pr.head
            and not raw.get("merged")
            and (not pr.base or github.freshness(pr)[0] == "current")
        )
    else:
        login = gitlab._api(pr.host, "user")["username"]
        live = gitlab._read(pr.host, pr.owner, pr.repo, pr.number)
        source = f"{pr.owner}/{pr.repo}"
        target = getattr(live, "base", "")
        if scope and (target, live.merge_base) != (scope["target"], scope["merge_base"]):
            raise GitHubError("The original review target or merge base changed.")
        if live.fork and details:
            raw = gitlab._api(pr.host, f"{gitlab._path(pr.owner, pr.repo)}/{pr.number}")
            if (
                not raw.get("source_project_id")
                or raw["sha"] != live.head
                or raw["source_branch"] != live.branch
                or raw["target_branch"] != target
            ):
                raise GitHubError("The GitLab source changed.")
            project = gitlab._api(pr.host, f"projects/{int(raw['source_project_id'])}")
            source = project["path_with_namespace"]
        else:
            project = gitlab._api(pr.host, gitlab.project_path(pr.owner, pr.repo))
        default = project.get("default_branch")
        valid = (
            (not live.fork or details)
            and live.state == "open"
            and live.author == login
            and live.branch == pr.branch
            and live.head == pr.head
            and (not pr.base or (live.base, live.merge_base) == (pr.base, pr.merge_base))
        )
    if (
        not valid
        or not login
        or (pr.author and login != pr.author)
        or (scope and login != scope["author"])
    ):
        raise GitHubError(
            "Fix these requires your own open, current review and a verified source branch."
        )
    if not isinstance(default, str) or not default.strip():
        raise GitHubError("Could not verify the source repository's default branch.")
    if pr.branch == default:
        raise GitHubError(
            "Fix these requires a feature branch, not the source repository's default branch."
        )
    if details:
        return f"{pr.host}/{source}", login, target
    return f"{pr.host}/{source}"


def push_problem(binding, url):
    """The saved local commit is the expected remote tip until the push succeeds."""
    if not binding:
        return ""
    if not url:
        return "No saved request link. Review the request again before pushing."
    try:
        link = github.parse_link(url)
        provider = "github" if link else "gitlab"
        link = link or gitlab.parse_link(url)
        if not link or link[0].casefold() != binding["remote"].split("/")[0].casefold():
            return "The request host does not match the original checkout."
        pr = PullRequest(
            *link, url, provider=provider, head=binding["head"], branch=binding["branch"]
        )
        if _live_source(pr).casefold() == binding["remote"].casefold():
            return ""
    except (
        GitHubError,
        OSError,
        subprocess.SubprocessError,
        AttributeError,
        TypeError,
        KeyError,
        ValueError,
    ):
        pass
    return "Push unavailable. Could not verify the original open request, account, source branch and commit. Review again before pushing."


def fix_target(review, root):
    """Check live authorship, source and local checkout. Never switch branches."""
    _validate(review)
    pr = review.pr
    if not root or not pr.author or not pr.base or pr.branch == pr.base:
        raise GitHubError("Open your reviewed feature branch as the project first.")
    source = _live_source(pr)
    target = (root, pr.branch, pr.head, source)
    check_checkout(*target)
    return target


def _files(root, *, transformed=None):
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        name = rel.as_posix()
        if (
            path.is_symlink()
            or not path.is_file()
            or env_template.is_template(name)
            or FileOperations._read_block(rel, directory=False)
            or path.stat().st_size > snapshot.MAX_BYTES
        ):
            continue
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeError:
            continue
        if "\0" not in text:
            safe = redact_secrets_in_content(text)
            if transformed is not None and safe != text:
                transformed.add(name)
            yield name, safe


def _omissions(count):
    return f"{count} file{'s' if count != 1 else ''} omitted"


@dataclass
class SearchIndex:
    lines: list[tuple[str, str]]
    words: dict[str, list[int]]
    limited: bool = False
    omitted: int = 0

    @classmethod
    def build(cls, root, *, total_files=0):
        index = cls([], {}, omitted=total_files)
        remaining = 4_000_000
        for name, text in _files(root):
            index.omitted = max(0, index.omitted - 1)
            for n, line in enumerate(text.split("\n"), 1):
                remaining -= len(line) + len(name) + 1
                if remaining < 0 or len(index.lines) >= 80000:
                    index.limited = True
                    return index
                for word in {word.casefold() for word in re.findall(r"\w+", line)}:
                    index.words.setdefault(word, []).append(len(index.lines))
                index.lines.append((f"{name}:{n}", line))
        return index

    def _excerpt(self, i, term):
        location, line = self.lines[i]
        if len(line) > 500:
            # Fold each identifier separately so Unicode case expansion does
            # not move the window away from its original source position.
            match = next(m for m in re.finditer(r"\w+", line) if m.group().casefold() == term)
            width = max(500, len(match.group()))
            start = max(
                0, min(match.start() - (width - len(match.group())) // 2, len(line) - width)
            )
            end = start + width
            line = ("…" if start else "") + line[start:end] + ("…" if end < len(line) else "")
        shown = re.sub(r"[\x00-\x08\x0a-\x1f\x85\u2028\u2029]", "", line)
        return f"{location}  {shown}"

    def search(self, query):
        term = query.strip().casefold()
        hits = self.words.get(term, [])
        return "\n".join(
            [
                f"{len(hits)} matching lines · showing up to 100"
                + (" · partial index" if self.limited or self.omitted else "")
                + (f" · {_omissions(self.omitted)}" if self.omitted else ""),
                *(self._excerpt(i, term) for i in hits[:100]),
            ]
        )


def _archive(root, executables, *, transformed=None):
    included = 0
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for name, text in _files(root, transformed=transformed):
            data = text.encode()
            if stream.tell() + len(data) > 32 * 1024 * 1024:
                raise GitHubError("The filtered snapshot exceeds the 32 MiB test limit.")
            info = tarfile.TarInfo(name)
            # Only the regular-file executable bit is carried from the Git tree.
            info.mode = 0o755 if name in executables else 0o644
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
            included += 1
    return stream.getvalue(), included


def archive(root, *, executables=frozenset()):
    return _archive(root, executables)[0]


def _docker():
    """Pin the daemon for both run and cleanup. Never upload code to a remote context."""
    endpoint = os.environ.get("DOCKER_HOST") if not os.environ.get("DOCKER_CONTEXT") else None
    if not endpoint:
        context = subprocess.run(
            ["docker", "context", "inspect"], capture_output=True, timeout=15, check=True
        )
        endpoint = json.loads(context.stdout)[0]["Endpoints"]["docker"]["Host"]
    if not endpoint.startswith(("unix:///", "npipe:////./pipe/")):
        raise GitHubError("Select a local Docker socket or named pipe for isolated tests.")
    return ["docker", "--host", endpoint]


def local_image(image):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:@-]*", image):
        raise GitHubError("Choose an installed Docker image.")
    result = subprocess.run(
        [*_docker(), "image", "inspect", image], capture_output=True, timeout=15, check=True
    )
    info = json.loads(result.stdout)[0]
    if info["Config"].get("Volumes") or not re.fullmatch("sha256:[a-f0-9]{64}", info["Id"]):
        raise GitHubError("Use a local image without declared volumes.")
    return info["Id"]


def run_tests(root, image_id, command, *, stop=None, revision=None):
    args = shlex.split(command)
    if not args or not re.fullmatch("sha256:[a-f0-9]{64}", image_id):
        raise GitHubError("Choose an installed image and enter a test command.")
    transformed = set(revision.transformed) if revision else set()
    data, included = _archive(
        root, revision.executables if revision else (), transformed=transformed
    )
    coverage = ""
    if revision:
        omitted = revision.total_files - included
        if omitted > 0:
            coverage = (
                f"Partial snapshot · {_omissions(omitted)}. Results cover filtered files only.\n"
            )
    if transformed:
        names = ", ".join(repr(name) for name in sorted(transformed)[:10])
        more = " …" if len(transformed) > 10 else ""
        noun = "file" if len(transformed) == 1 else "files"
        coverage += (
            f"Warning · redaction or encoding changed {len(transformed)} {noun} · {names}{more}\n"
            "Tests ran on modified content and may differ from the reviewed commit.\n"
        )
    if stop and stop.is_set():
        raise snapshot.Stopped
    name = "polyglot-pr-" + uuid.uuid4().hex
    docker = _docker()
    cmd = [
        *docker,
        "run",
        "--name",
        name,
        "--rm",
        "-i",
        "--pull=never",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--read-only",
        "--user=65534:65534",
        "--pids-limit=128",
        "--memory=512m",
        "--cpus=1",
        "--log-driver=none",
        "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777",
        # Docker tmpfs defaults to noexec. Only the private test directory
        # needs to run Git-tracked test launchers.
        "--tmpfs=/work:rw,nosuid,nodev,exec,size=64m,mode=1777",
        "-w",
        "/work",
        "-e",
        "HOME=/tmp",
        # Docker can inject the user's authenticated proxy settings by default.
        *(
            f"--env={key}{suffix}="
            for suffix in ("_PROXY", "_proxy")
            for key in (
                ("HTTP", "HTTPS", "FTP", "NO", "ALL")
                if suffix.isupper()
                else ("http", "https", "ftp", "no", "all")
            )
        ),
        "--entrypoint=/bin/sh",
        image_id,
        "-c",
        'mkdir code && cd code && tar -xf - && exec "$@"',
        "runner",
        *args,
    ]
    output = bytearray()
    with tempfile.TemporaryFile() as input_file:
        input_file.write(data)
        input_file.seek(0)
        with subprocess.Popen(
            cmd, stdin=input_file, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        ) as proc:

            def drain():
                while chunk := proc.stdout.read(8192):
                    output.extend(chunk[: 65537 - len(output)])

            reader = threading.Thread(target=drain)
            reader.start()
            try:
                if stop is None:
                    proc.wait(timeout=120)
                else:
                    deadline = time.monotonic() + 120
                    while proc.poll() is None:
                        if stop.wait(0.2) or time.monotonic() >= deadline:
                            raise subprocess.TimeoutExpired(cmd, 120)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                subprocess.run(
                    [*docker, "rm", "-f", name], capture_output=True, timeout=15, check=True
                )
                raise GitHubError("Container tests timed out after two minutes.") from None
            finally:
                reader.join()
    text = redact_secrets_in_content(output[:65536].decode("utf8", "replace"))
    return (
        f"{coverage}Container exit code {proc.returncode}"
        + (" · output truncated" if len(output) > 65536 else "")
        + "\n"
        + text
    )


def inspect_revision(review, directory: Path, image_id="", command="", *, stop=None):
    _validate(review)
    folder = directory / "pr-reviews" / uuid.uuid4().hex
    copy = snapshot.fetch(review.pr, folder, key=fingerprint_key(directory), stop=stop)
    try:
        if image_id:
            return run_tests(copy.root, image_id, command, stop=stop, revision=copy)
        return SearchIndex.build(copy.root, total_files=copy.total_files)
    finally:
        copy.close()
