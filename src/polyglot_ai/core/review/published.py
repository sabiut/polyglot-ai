"""Compare reviewed paths with a Git commit. Never publish template contents or command output."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
import hashlib
import json
import os
import posixpath
from pathlib import Path
import re
from functools import partial
import shutil
import subprocess
import tempfile

from . import env_template, loop_ship as ship, template_references


def request_key(url, head):
    from .pr import github, gitlab

    if not isinstance(url, str) or not isinstance(head, str) or not head:
        return None
    lab = gitlab.parse_link(url)
    parsed = lab or github.parse_link(url)
    if not parsed:
        return None
    host, owner, repo, number = parsed
    kind = "mr" if lab else "pr"
    return (f"{host}/{owner}/{repo}/{kind}/{number}".casefold(), head.lower())


def pending_key(provider, target, source, branch, head):
    """A pushed branch can precede its PR. Never match by commit alone."""
    if provider not in ("github", "gitlab") or not all(
        isinstance(x, str) and x for x in (target, source, branch, head)
    ):
        return None
    return (
        "pending:" + json.dumps([provider, target.casefold(), source.casefold(), branch]),
        head.lower(),
    )


def publication_key(record):
    linked = request_key(record.get("pr"), record.get("commit"))
    if linked or not record.get("pushed"):
        return linked
    target = record.get("request_repo") or ("" if record.get("fork") else record.get("source"))
    if not isinstance(target, str) or not target:
        return None
    from .pr.publication import is_gitlab

    provider = record.get("request_provider") or ("gitlab" if is_gitlab(target) else "github")
    return pending_key(
        provider, target, record.get("source"), record.get("branch"), record.get("commit")
    )


def status_key(url, head, status):
    from .pr import gitlab, publication

    if not status or getattr(status, "head", None) != head or getattr(status, "url", None) != url:
        return None
    return pending_key(
        "gitlab" if gitlab.parse_link(url) else "github",
        publication.destination(url),
        getattr(status, "source_repo", ""),
        status.source,
        head,
    )


def excluded_paths(state):
    hidden = ship.withheld(state.approved)
    record = state.shipped
    if not record.get("commit"):
        return hidden
    try:
        selected = json.loads(record.get("templates", "[]"))
        if isinstance(selected, list):
            return [
                p
                for p in hidden
                if not (p in selected and state.approved[p][2:] == ["template", "withheld"])
            ]
    except (TypeError, ValueError):
        pass
    return hidden


def reason(entry):
    if entry[2:] == ["template", "withheld"]:
        return "validated template, local approval required"
    if entry[0] in ("unreadable", "not a file"):
        return "unreadable or unsupported file"
    return "private or unverified content"


def _git(root, *args, stdin=None, grep=False):
    git = shutil.which("git")
    if not git:
        raise ship.ShipError("Git unavailable.")
    result = ship._run([git, "--no-replace-objects", *args], root, stdin=stdin, timeout=30)
    if result.returncode and not (grep and result.returncode == 1):
        raise ship.ShipError("Could not inspect the Git snapshot.")
    return result.stdout


def validate_revision(sha):
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha):
        raise ship.ShipError("Invalid commit ID.")


SETUP_SCAN = 26
AmbiguousShell = template_references.AmbiguousShell


def _source_text(root, source, sha):
    """Read only a matched configuration file, from the same tree as grep."""
    limit = 2 * 1024 * 1024
    if sha:
        spec = f"{sha}:./{source}"
        if int(_git(root, "cat-file", "-s", spec)) > limit:
            raise ship.ShipError("Configuration too large for template inspection.")
        data = _git(root, "cat-file", "blob", spec)
    else:
        path = Path(root) / source
        if not path.resolve().is_relative_to(Path(root).resolve()) or not path.is_file():
            raise ship.ShipError("Cannot inspect configuration outside the project.")
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
    if len(data) > limit:
        raise ship.ShipError("Configuration too large for template inspection.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ship.ShipError("Could not decode setup file for template inspection.") from None


def _committed_templates(root, sha):
    """Only ordinary tracked blobs satisfy setup dependencies, never local files."""
    tree = _git(root, "ls-tree", "-rz", sha, "--", ".")
    return {
        os.fsdecode(row.partition(b"\t")[2])
        for row in tree.split(b"\0")
        if row.startswith((b"100644 blob ", b"100755 blob ")) and b".env." in row
    }


def references(root, paths, sha=None, *, advisories=None, discover=False):
    """Inspect matching lines locally. Only paths enter the saved inspection."""
    if sha is not None:
        validate_revision(sha)
    present = _committed_templates(root, sha) if sha else set()
    targets = {p for p in paths if env_template.is_template(p)} - present
    if not targets and not discover:
        return []
    matches = _git(
        root,
        "-c",
        "grep.lineNumber=false",
        "-c",
        "grep.column=false",
        "grep",
        "-n",
        "--no-textconv",
        "-I",
        "-z",
        "-E",
        *([] if sha else ["--untracked"]),
        "-e",
        r"\.env\.(example|sample|template)|/\*|\*/",
        *([sha] if sha else []),
        "--",
        *(
            ":(icase)" + pattern
            for pattern in (
                "*.py",
                "*.sh",
                "*.ps1",
                "*.js",
                "*.ts",
                "*.mjs",
                "*.json",
                "*.jsonc",
                "*.toml",
                "*.cjs",
                "*.cmd",
                "*.bat",
                "*.yml",
                "*.yaml",
                "*Makefile",
                "*Dockerfile*",
                "*README*",
                "*.md",
                "*.rst",
            )
        ),
        grep=True,
    )

    sources, docs, triggers = {}, {}, {}

    def record(
        source,
        name,
        *,
        infer,
        advisory=False,
        local=False,
        deferred=False,
        anywhere=False,
        project=False,
    ):
        name = name.replace("\\", "/")
        if anywhere:
            # The folder in front is unknown, so any template ending in this path may be meant.
            tail = posixpath.normpath(name)
            while tail.startswith("../"):
                tail = tail[3:]
            found = {path for path in targets if path == tail or path.endswith("/" + tail)}
            # An unknown working directory can match a known exclusion,
            # but cannot establish a new project-relative path.
            candidates = set()
        else:
            candidates = set()
            if not project:
                candidates.add(posixpath.normpath(posixpath.join(posixpath.dirname(source), name)))
            if not local:
                candidates.add(posixpath.normpath(name))
            found = targets.intersection(candidates)
        if infer and not found and not candidates.intersection(present):
            # The command can be relative to the project or its setup file.
            # Report one path only when neither location supplies the input.
            # Never turn arbitrary command text into a saved path.
            for path in sorted(candidates, key=lambda p: (p.count("/"), p)):
                if (
                    len(path) <= 512
                    and not path.startswith("../")
                    and not re.match(r"(?i)(?:cat|cp|mv|echo|printf|type|source|copy)\s+", name)
                    and re.fullmatch(r"(?:[\w. -]+/)*\.env\.(?:example|sample|template)", path)
                ):
                    found.add(path)
                    break
        for path in found:
            bucket = triggers if deferred else docs if advisory else sources
            bucket.setdefault(path, source)

    blocks = set()
    inspected = set()
    python_files = {}
    for row in matches.split(b"\n"):
        raw, sep, hit = row.partition(b"\0")
        if not sep:
            continue
        source = os.fsdecode(raw).removeprefix(f"{sha}:")
        file = Path(source)
        number, _, hit = hit.partition(b"\0")
        line = os.fsdecode(hit)
        if source in inspected:
            continue
        if (
            discover
            and file.suffix.lower() == ".py"
            and ".env." in line
            and source not in python_files
            and template_references.discovery_file(file)
        ):
            paths, python_files[source] = template_references.python_inputs(
                _source_text(root, source, sha), source
            )
            for path in paths:
                record(
                    source,
                    path,
                    infer=True,
                    project=True,
                    anywhere=isinstance(path, template_references.Anywhere),
                )
        if source in python_files:
            line = template_references.unresolved_line(line, python_files[source].get(int(number)))
        parser = template_references.parser_for(file)
        infer = discover and ".env." in line and template_references.discovery_source(file, line)
        emit = partial(record, source, infer=infer)
        if parser:
            if ".env." in line and (targets or infer):
                inspected.add(source)
                template_references.parse(parser, file, _source_text(root, source, sha), emit)
        elif template_references.parse_line(file, line, source in blocks, emit):
            blocks.add(source)
        else:
            blocks.discard(source)
    if advisories is not None:
        advisories.extend(
            f"{path} (deferred ONBUILD in {triggers[path]})"
            for path in sorted(triggers.keys() - sources.keys())
        )
        advisories.extend(
            f"{path} (mentioned in {docs[path]})"
            for path in sorted(docs.keys() - sources.keys() - triggers.keys())
        )
    return [f"{path} (referenced by {sources[path]})" for path in sorted(sources)]


def inspect_commit(root, sha, excluded):
    try:
        advisories = []
        refs = references(root, excluded, sha, advisories=advisories, discover=True)
    except (ship.ShipError, OSError, subprocess.SubprocessError) as error:
        return dict(
            snapshot_sha=sha,
            setup_check="incomplete",
            missing_inputs="",
            setup_advisory="",
            setup_reason="ambiguous_shell" if isinstance(error, AmbiguousShell) else "",
        )
    return dict(
        snapshot_sha=sha,
        setup_scan=SETUP_SCAN,
        setup_reason="",
        setup_check="checked",
        missing_inputs=", ".join(refs),
        setup_advisory=", ".join(advisories),
    )


def command_key(command):
    return hashlib.sha256(command.strip().encode()).hexdigest()


OUTCOMES = ("passed", "failed", "blocked", "incomplete")


def commands(record, outcome):
    return set(str(record.get(outcome + "_commands") or "").split())


def outstanding(record):
    return set().union(*(commands(record, status) for status in OUTCOMES[1:]))


def legacy_failure(record):
    sha = record.get("commit")
    if not sha or record.get("install_sha") != sha:
        return False
    latest = record.get("install_result")
    return record.get("unidentified_failure") == sha or (
        latest in OUTCOMES[1:] and not commands(record, latest)
    )


def record_check(record, sha, command, outcome, *, revalidate=False):
    """Only a successful retry of the matching command resolves it."""
    if record.get("install_sha") == sha and legacy_failure(record):
        record["unidentified_failure"] = sha
    if revalidate and outcome == "passed" and record.get("unidentified_failure") == sha:
        record.pop("unidentified_failure")
    key = command_key(command)
    if outcome not in OUTCOMES:
        outcome = "incomplete"
    for status in OUTCOMES:
        keys = commands(record, status) if record.get("install_sha") == sha else set()
        keys.discard(key)
        if status == outcome:
            keys.add(key)
        record[status + "_commands"] = " ".join(sorted(keys))
    record.update(install_sha=sha, install_result=outcome)


def evidence_key(state):
    """Bind a pending confirmation to the evidence displayed when it opened."""
    if state is None:
        return None
    record = state.shipped
    return hashlib.sha256(
        json.dumps(
            [
                state.approved,
                state.patch_manifest,
                state.patch_coverage,
                state.rename_sources,
                state.checks,
                state.checks_waived,
                state.last_tree,
                state.pending_tree,
                state.config.security,
                state.config.require_checks,
                state.config.require_functional,
                state.config.require_evidence,
                state.verification_plan,
                state.template_checks,
                state.security,
                state.requirements,
                {k: v for k, v in record.items() if k not in ("checked_at", "ci")},
            ],
            sort_keys=True,
        ).encode()
    ).digest()


def eligibility(state, action, *, partial=False, direct=False, preview=False, require_checks=False):
    """Shared local gate. Branch publication remains available to share work."""
    from .loop import patch_status, valid_manifest, approval_checks, security_summary

    if action not in {"merge", "direct", "release"}:
        raise ValueError("Unknown publication action")
    if action == "direct" and not direct:
        return "Direct pushes disabled by policy"
    record = state.shipped
    if problem := blocker(record):
        return problem
    if (not preview or record.get("commit")) and (
        not record.get("commit")
        or record.get("snapshot_sha") != record["commit"]
        or record.get("setup_check") != "checked"
    ):
        return "Commit inspection required"
    if not valid_manifest(state):
        return "Unknown patch coverage · review the full request"
    hidden = [
        path
        for path, mark in state.patch_manifest.items()
        if mark.startswith(("binary:", "unreadable:", "withheld:"))
    ]
    if hidden:
        return (
            "Incomplete review coverage · inspect withheld or non-text files separately: "
            + ", ".join(sorted(hidden)[:5])
        )
    coverage, limited = patch_status(state)
    if limited and (action == "release" or not partial):
        return coverage + " · Review the full request before publishing."
    if action in ("direct", "release"):
        checks = approval_checks(
            state,
            require_checks=require_checks or state.config.require_checks or action == "release",
        )
        for label, ok in checks:
            if ok:
                continue
            if (
                label == "Security verification"
                and action == "direct"
                and security_summary(state) == "Disabled"
                and not state.security.get("scan_error")
            ):
                continue
            return (
                f"{label} incomplete · run a fresh review with passing checks before publication."
            )
    return ""


def blocker(record):
    sha = record.get("commit")
    if not sha:
        return ""
    if record.get("excluded") and not record.get("snapshot_sha"):
        return "Commit inspection pending · reopen the original review"
    if record.get("snapshot_sha"):
        if record["snapshot_sha"] != sha or record.get("setup_check") != "checked":
            if record["snapshot_sha"] == sha and record.get("setup_reason") == "ambiguous_shell":
                return "Commit inspection incomplete · " + AmbiguousShell.guidance
            return "Commit inspection incomplete"
        if record.get("missing_inputs"):
            return "Missing setup inputs · " + str(record["missing_inputs"])
        if record.get("setup_scan") != SETUP_SCAN:
            return "Commit inspection pending · reopen the original review"
    if legacy_failure(record):
        return (
            "Earlier clean-copy check failed without a command fingerprint · revalidate explicitly"
        )
    if record.get("install_sha") == sha and record.get("failed_commands"):
        return "Clean-copy check failed · rerun the failing command"
    if record.get("install_sha") == sha:
        for status in ("blocked", "incomplete"):
            if commands(record, status):
                return f"Clean-copy check {status} · retry the outstanding command"
    if record.get("install_sha") == sha and record.get("install_result") != "passed":
        return "Clean-copy check " + str(record.get("install_result", "incomplete"))
    return ""


def advisory_message(advisory):
    if "(deferred ONBUILD in " in advisory:
        return "Setup advisory · Check deferred ONBUILD inputs in downstream builds · " + advisory
    return "Documentation only · Check whether this template is needed · " + advisory


def summary(record):
    sha = record.get("commit")
    if not sha:
        return ""
    checked = record.get("snapshot_sha") == sha and record.get("setup_check") == "checked"
    if record.get("setup_scan") != SETUP_SCAN:
        checked = False
    outcome = "Included changes match the reviewed files" if checked else "Unverified"
    if record.get("excluded"):
        outcome += " · partial selection"
    check = record.get("install_result") if record.get("install_sha") == sha else None
    lines = [f"Commit verification · {outcome}"]
    if checked and (advisory := record.get("setup_advisory")):
        lines.append(advisory_message(advisory))
    if check:
        failed = len(outstanding(record)) + int(legacy_failure(record))
        passed = len(commands(record, "passed"))
        status = (
            "unverified"
            if legacy_failure(record)
            else next((s for s in OUTCOMES[1:] if commands(record, s)), check)
        )
        if passed + failed:
            unit = "check" if passed + failed == 1 else "checks"
            lines.append(
                f"Clean-copy verification · {status} · {passed + failed} distinct {unit} · {passed} passed · {failed} outstanding"
            )
            lines.append(f"Latest attempt · {check}")
        else:
            lines.append(f"Clean-copy command · {check}")
    else:
        lines.append("Clean-copy command · not run")
    if problem := blocker(record):
        lines.append(f"Publication blocker · {problem}")
    return "  \n".join(lines)


def _export(root, sha, folder):
    """Materialize exact ordinary blobs only. No hooks, filters, links or untracked files."""
    validate_revision(sha)
    rows = _git(root, "ls-tree", "-rlz", sha, "--", ".").split(b"\0")
    files = []
    total = 0
    for row in rows:
        if not row:
            continue
        header, raw = row.split(b"\t", 1)
        mode, kind, oid, size = header.split()
        name = os.fsdecode(raw)
        path = Path(name)
        if (
            mode not in (b"100644", b"100755")
            or kind != b"blob"
            or path.anchor
            or ".." in path.parts
            or "\\" in name
            or ":" in name
            or any(part.lower() == ".git" for part in path.parts)
        ):
            raise ship.ShipError("Clean copy requires regular project files.")
        total += int(size)
        if total > 128 * 1024 * 1024 or len(files) >= 20000:
            raise ship.ShipError("Project too large for a temporary verification copy.")
        files.append((folder / path, oid, int(size), mode))
    if not files:
        raise ship.ShipError("Empty project snapshot.")
    data = _git(root, "cat-file", "--batch", stdin=b"".join(oid + b"\n" for _, oid, _, _ in files))
    pos = 0
    for path, oid, size, mode in files:
        head = oid + b" blob " + str(size).encode() + b"\n"
        if not data.startswith(head, pos) or len(data) < pos + len(head) + size + 1:
            raise ship.ShipError("Incomplete project snapshot.")
        pos += len(head)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as out:
            out.write(data[pos : pos + size])
        if mode == b"100755":
            path.chmod(0o755)
        pos += size + 1


class NotRun(ship.ShipError):
    """The command never started, so there is no outcome to record."""


def command_problem(root, command):
    """Why the command runner would refuse this command, before anything is recorded."""
    from polyglot_ai.core.sandbox import Sandbox

    allowed, why = Sandbox(Path(root)).validate_command(command, user_approved=True)
    return "" if allowed else f"This command can't run here. {why}. Enter one plain command."


def _program_problem(folder, command):
    import shlex

    program = shlex.split(command)[0]
    if "/" in program or os.sep in program:
        found = (folder / program).exists()
    else:
        found = bool(shutil.which(program))
    return "" if found else f"Program not found: {program}"


async def clean_check(root, sha, command, current):
    """Only called after explicit user confirmation. A temporary copy is not OS isolation.

    Raises NotRun when nothing started: a refused command, a project that
    cannot be copied or a missing program. Only a real run has an outcome.
    """
    from polyglot_ai.core.ai.tool_results import command_outcome
    from . import execution_checks, verification_adapters as adapters
    from .loop_verification import runner_results
    from polyglot_ai.core.sandbox import Sandbox

    validate_revision(sha)
    if problem := command_problem(root, command):
        raise NotRun(problem)
    with ExitStack() as stack:
        try:
            tmp = stack.enter_context(
                tempfile.TemporaryDirectory(prefix="polyglot-check-", ignore_cleanup_errors=True)
            )
            folder = Path(tmp)
            await asyncio.to_thread(_export, root, sha, folder)
            if not current():
                return None
            problem = _program_problem(folder, command)
        except ship.ShipError as error:
            raise NotRun(str(error)) from None
        except (OSError, subprocess.SubprocessError):
            raise NotRun(
                "Could not prepare a temporary copy. Check disk space and permissions."
            ) from None
        if problem:
            raise NotRun(problem)
        config = execution_checks.npm_config(command, folder)
        output, code = await Sandbox(folder).exec_command(command, timeout=120, user_approved=True)
        outcome = command_outcome(output, code)
        if outcome not in ("passed", "failed"):
            raise NotRun(str(output))
        if outcome == "passed":
            # Setup commands need not be recognized checks. A known dry run
            # or skipped test command must never fall back to quiet success.
            if execution_checks.non_execution(command):
                return "incomplete"
            facts = runner_results(output, folder)
            tool = ""
            if execution_checks.is_check(command):
                runner, kind, _, _ = execution_checks._describe_check(command)
                if kind == "test" or runner == "pint":
                    tool = runner
            summary = facts.for_command(
                execution_checks._runner_argv(command),
                tool,
                config=config,
            )
            if summary.result == adapters.Result.FAILED:
                return "failed"
            if not summary.command_passed:
                return "incomplete"
        return outcome
