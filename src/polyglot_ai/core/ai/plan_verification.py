"""Step-local evidence from dispatched tools only, independent of model history."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import PurePosixPath
import re
import shlex
import subprocess

from polyglot_ai.core.ai.models import Message, ToolCall
from polyglot_ai.core.ai.plan_models import PlanStep
from polyglot_ai.core.ai.tool_results import exit_code
from polyglot_ai.core.review import execution_checks as checks

_KEY = os.urandom(32)
# Only these command forms are inferred from prose. Execution identity,
# target breadth and container scope come from the shared check parser.
_RUNNER = (
    r"(?:python3? -m )?(pytest|unittest|phpunit|jest|vitest|npm (?:run )?test|"
    r"(?:python3? )?manage\.py test|php artisan test|cargo test|dotnet test|"
    r"go test|make test|rspec)\b"
)
_TEST_REQUEST = re.compile(
    r"(?i)^\s*(?:run|execute|rerun)\s+(?:the\s+)?(?:full |entire |all |unit |integration |regression |frontend |backend )*`?"
    rf"(?:tests?\b|suite\b|{_RUNNER})"
)


_INTRO = re.compile(r"(?i)\b(?:with|using|via)\s+`?")
_NAMED = re.compile(_RUNNER, re.I)
_NEXT = re.compile(r"(?i)(?:,\s*(?:and\s+)?|\s+and\s+)(?:run\s+)?`?")


def _request(text, match):
    """Read bare targets and selector values together, preserving quoted expressions."""
    runner = match[1].lower()
    tail = text[match.end() :].split("`", 1)[0].split("\n", 1)[0]
    # A period attached to the runner ends a sentence. A separate dot is
    # an actual path argument, so inspect it before stripping whitespace.
    if re.match(r"^\.(?:\s|$)", tail):
        tail = ""
    try:
        args = shlex.split(tail)
    except ValueError:
        return None
    words = []
    for word in args:
        if word in (",", ";"):
            break
        if word.casefold() in {
            "and",
            "then",
            "before",
            "after",
            "locally",
            "in",
            "on",
            "for",
            "to",
            "with",
            "from",
            "using",
        }:
            break
        words.append(word.rstrip(".,;") if word not in (".", "./...") else word)
        if word.endswith((",", ";")):
            break
    return shlex.join([*runner.split(), *words])


def retry_commands(calls, root):
    """Only a batch consisting entirely of recognizable test runs can be a fallback."""
    scopes = []
    for call in calls:
        _, command = checks._resolve_check(call, root)
        if not command:
            return []
        scope = checks.test_scope(command, json.loads(call.arguments).get("workdir"))
        if not scope:
            return []
        scopes.append(scope)
    return scopes


def _qualifiers(tail, inherited):
    """Read location and component constraints within one runner's clause."""
    directory = inherited["directory"]
    components = set(inherited["components"])
    if location := re.search(
        r"""(?i)\b(?:in|from)\s+(?:the\s+)?(?:[`'"]([^`'"]+)[`'"]|([\w./-]+))""", tail
    ):
        name = (location[1] or location[2]).rstrip(",;")
        if name.casefold() not in {"docker", "container", "a", "the"}:
            directory = name.rstrip(".") if name != "." else name
    if component := re.search(r"(?i)\bfor (?:the )?([\w-]+)", tail):
        components.add(component[1])
    return dict(components=components, directory=directory, full=inherited["full"])


def _requirements(text, match, fallback=()):
    """Use identical runner clauses for recovery and final verification."""
    start = match.end() if match else 0
    intro = None
    if match and not match[1]:
        intro = _INTRO.search(text, start)
        if intro:
            match = _NAMED.match(text, intro.end())
            if not match:
                return []
    prefix = (
        text[: intro.start()] if intro else text[: match.start(1)] if match and match[1] else text
    )
    common = dict(
        components=set(
            re.findall(
                r"(?i)\b(?:frontend|backend|integration|unit|e2e)\b",
                text[:start] if intro else prefix,
            )
        ),
        directory=None,
        full=bool(re.search(r"(?i)\b(?:full|entire|all|suite)\b", prefix)),
    )
    if not match or not match[1]:
        generic = _qualifiers(text[start:], common)
        if not generic["components"] and not generic["directory"]:
            generic["components"].update(set(fallback) - {"full", "entire", "suite"})
        return [dict(command=None, **generic)]
    if intro:
        # A location before "with" applies to the whole list. Each runner
        # may supply a more specific location in its own clause.
        common = _qualifiers(text[start : intro.start()], common)

    # Match each named runner separately. Never turn a partial list of
    # successes into evidence for the whole request.
    runners = []
    # Keep quoted pytest expressions such as -k "auth and jest" intact.
    outside = re.sub(r"""(?:'[^'\n]*'|"[^"\n]*")""", lambda m: " " * len(m[0]), text)
    if re.search(r"(?i)\s(?:or|[+&]|&&)\s", outside[match.end() :]):
        return []
    current = match
    for separator in _NEXT.finditer(outside, match.end()):
        if current:
            runners.append((current, separator.start()))
        current = _NAMED.match(text, separator.end())
        if not current:
            # Skip only this action. Later clauses can still name required
            # runners, and unknown list entries still require clarification.
            if not re.match(
                r"(?i)(?:report|summarize|fix|verify|confirm|require)\b", text[separator.end() :]
            ):
                return []
    if current:
        runners.append((current, len(text)))
    requirements = []
    for runner, end in runners:
        command = _request(text[:end], runner)
        if not command or not checks.test_scope(command):
            return []
        qualifiers = _qualifiers(text[runner.end() : end], common)
        requirements.append(dict(command=command, **qualifiers))
    return requirements


def matches_retry(operation, commands, scopes):
    if not commands:
        return False
    match = _TEST_REQUEST.match(operation) or re.search(rf"(?i)\b{_RUNNER}", operation)
    requirements = _requirements(operation, match, scopes)
    # A retry may perform one requested suite at a time. Completion below
    # still requires evidence for every suite.
    return bool(requirements) and all(
        any(checks.matches_test_scope(scope, **required) for required in requirements)
        for scope in commands
    )


async def _fingerprint(root):
    from polyglot_ai.core.review.loop_changes import ChangeTracker, TrackingError

    try:
        return await asyncio.to_thread(ChangeTracker.project_snapshot, root, _KEY)
    except (OSError, TrackingError, subprocess.SubprocessError) as error:
        raise RuntimeError(
            "Could not verify the current project files. Retry this step."
        ) from error


async def before_check(call, root):
    if root and checks._resolve_check(call, root)[0]:
        return await _fingerprint(root)
    return None


def _changed(before, after):
    return {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}


async def finish_check(step, root, before, record):
    """Only accept reports generated during the observed successful test itself."""
    if not before or not record or not record["passed"]:
        return
    from .plan_parser import valid_output

    previous, entries, untracked = before
    current, files, now_untracked = await _fingerprint(root)
    if all(not c["passed"] or c.get("tree") == previous for c in step.checks):
        step.changed_paths.clear()
    if previous == current:
        return
    changed = _changed(entries, files)
    outputs = {"report.txt", "junit.xml", "coverage.xml", ".coverage", "lcov.info"}
    outputs.update(name for name in step.verification_outputs if valid_output(name))
    planned = {str(PurePosixPath(name)) for name in step.files_affected}
    generated = {
        name
        for name in changed
        if record["kind"] == "test"
        and name in outputs
        and name not in planned
        and name in files
        and (
            (
                untracked is None
                and now_untracked is None
                and (name not in entries or name in step.verification_outputs)
            )
            or (
                untracked is not None
                and now_untracked is not None
                and name in now_untracked
                and (name not in entries or name in untracked)
            )
        )
    }
    if changed - generated:
        step.changed_paths = sorted(changed - generated)[:5]
        return
    # Rebase only results verified on the identical inputs immediately before
    # this run. Later edits to these reports remain visible to refresh().
    for check in step.checks:
        if check.get("passed") and check.get("tree") == previous:
            check["tree"] = current


async def refresh(step, root):
    """Compare with the files each check actually started on, including across Resume."""
    if not root or not any(c["passed"] for c in step.checks):
        return
    current, _, _ = await _fingerprint(root)
    for check in step.checks:
        if check.get("tree") != current:
            check["passed"] = False


def observe(step: PlanStep, call: ToolCall, result: str, root, before=None) -> dict | None:
    if call.function_name in {
        "file_write",
        "file_patch",
        "file_delete",
        "dir_delete",
        "dir_create",
    }:
        # A pass before an edit cannot verify the edited files.
        for check in step.checks:
            check["passed"] = False
        return
    if call.function_name != "shell_exec":
        return
    resolved = checks._resolve_check(call, root)
    records = checks.checks_run(
        [Message("assistant", tool_calls=[call]), Message("tool", result, tool_call_id=call.id)],
        root=root,
        resolved={call.id: resolved},
    )
    if not records and not root:
        # Without a project snapshot we cannot rule out a shell edit.
        for check in step.checks:
            check["passed"] = False
    for record in records:
        record["tree"] = before[0] if before else None
        if step.verification_mode == "equivalent" and record["passed"]:
            args = json.loads(call.arguments)
            if (args.get("workdir") or ".") == ".":
                record["pytest_requirement"] = checks.pytest_requirement(args["command"], root)
        record.pop("output", None)
        if exit_code(result) != 0:
            record["passed"] = False
    step.checks = checks.combine_checks([*step.checks, *records])
    return records[-1] if records else None


def outstanding(step: PlanStep) -> str:
    pending = [item["command"] for item in step.checks if not item["passed"]]
    if pending:
        detail = ""
        if step.changed_paths:
            detail = ". Files changed during verification: " + json.dumps(step.changed_paths)[:500]
        return "Checks still need a successful rerun: " + ", ".join(pending[:5]) + detail
    if step.verification:
        required = checks._check_identity(".", step.verification)
        equivalent = (
            checks.pytest_requirement(step.verification)
            if step.verification_mode == "equivalent"
            else None
        )
        if not any(
            required in (c["identity"], c.get("original_identity"))
            or (equivalent and c.get("pytest_requirement") == equivalent)
            for c in step.checks
        ):
            return "Required verification has not passed in the project root: " + step.verification
    for text in (step.title, step.description):
        match = _TEST_REQUEST.match(text)
        if not match:
            continue
        requirements = _requirements(text, match)
        if not requirements:
            return "Unclear test coverage. Specify each runner in a separate step: " + text[:120]
        for required in requirements:
            if not any(
                checks.matches_test_scope(c.get("test_scope"), **required) for c in step.checks
            ):
                return f"This step requires a successful {required['command'] or 'test'} run covering {text[:120]}."
    return ""
