"""Evidence from project checks, scoped to the snapshot under review."""

from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath

LABELS = {
    "compose": "Validate the Compose configuration",
    "runtime": "Start the local application and verify service health",
    "migrations": "Check that database migrations are applied",
    "functional": "Exercise the requested workflow end to end",
    "browser": "Exercise the user interface in a browser",
    "persistence": "Verify persistence across a test restart",
}
LEVELS = (
    "No completed review",
    "Code reviewed",
    "Checks passed",
    "Runtime verified",
    "Functionally verified",
    "Fully validated",
)


_BUILDS = re.compile(
    r"\b(?:add|build|create|develop|generate|implement|make|scaffold|set(?:ting)? up|write)\b"
)


def _documentation(path) -> bool:
    file = PurePosixPath(str(path).lower().replace("\\", "/"))
    if file.suffix != ".txt":
        return file.suffix in {".md", ".rst", ".adoc"}
    # Plain text also includes build inputs, dependency pins and project data.
    if file.stem.startswith(("requirements", "constraints")) or file.name == "cmakelists.txt":
        return False
    return file.stem in {
        "readme",
        "license",
        "changelog",
        "contributing",
        "authors",
        "notice",
    } or any(part in {"doc", "docs", "documentation", "wiki"} for part in file.parts[:-1])


def plan(task: str, paths=(), *, required=False) -> list[str]:
    """Infer checks from the request and the files actually changed.

    Naming a technology isn't enough: "fix the typo in the database docs"
    needs no database. Its words count when the request is to build
    something, or when you require functional verification.
    """
    paths = list(paths)
    if paths and all(_documentation(p) for p in paths):
        return ["functional"] if required else []
    text = task.lower()
    if not required and not _BUILDS.search(text):
        text = ""
    files = {PurePosixPath(p).name.lower() for p in paths}
    compose = bool(
        re.search(r"\b(?:docker[ -]?compose|compose\.ya?ml)\b", text)
        or files.intersection(
            {"docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"}
        )
    )
    django = "django" in text or "manage.py" in files or "wsgi.py" in files
    web = bool(
        re.search(
            r"\b(?:front[ -]?end|next\.?js|web app|website|browser|playwright|react(?!s? to\b)|vue)\b",
            text,
        )
        or files.intersection(
            {
                "next.config.js",
                "next.config.ts",
                "next.config.mjs",
                "index.html",
                "page.tsx",
                "app.vue",
            }
        )
    )
    db = bool(
        re.search(r"\b(?:postgres(?:ql)?|mysql|database|persistence|persistent storage)\b", text)
    )
    app = bool(
        compose
        or django
        or web
        or re.search(
            r"\b(?:back[ -]?end|web service|rest api|fastapi|full[ -]?stack|three[ -]?tier)\b", text
        )
    )
    goals = {
        "compose": compose,
        "runtime": app,
        "migrations": django or "alembic.ini" in files,
        "functional": required
        or app
        or db
        or bool(re.search(r"\b(?:e2e|end.to.end|smoke test)\b", text)),
        "browser": web,
        "persistence": db,
    }
    return [key for key, needed in goals.items() if needed]


def request_text(state) -> str:
    """Use the original instructions and clarifications, excluding attached file bodies."""
    return "\n".join(text.split("\n\n--- ", 1)[0] for text in (state.task, *state.answers))


def _pytest_workflow(args: list[str]) -> bool:
    """A passed count proves a workflow only when all selected targets are workflows."""
    targets = []
    words = iter(args)
    for word in words:
        if word == "--":
            targets.extend(words)
            break
        if word in {
            "--ignore",
            "--ignore-glob",
            "--deselect",
            "-k",
            "-m",
            "-p",
            "-c",
            "-o",
            "--rootdir",
            "--basetemp",
            "--tb",
            "--maxfail",
            "--junitxml",
            "--junit-xml",
        }:
            if next(words, None) is None:
                return False
        elif word.startswith("-"):
            if (
                "=" not in word
                and word
                not in {
                    "--quiet",
                    "--verbose",
                    "--disable-warnings",
                    "--no-header",
                    "--no-summary",
                    "--exitfirst",
                }
                and not re.fullmatch(r"-[qvsx]+", word)
            ):
                return False  # Unknown options may consume the next path.
        else:
            targets.append(word)
    for target in targets:
        path = target.partition("::")[0].replace("\\", "/")
        if ".." in path.split("/") or not re.search(r"(?:^|[/_.-])(?:e2e|smoke)(?:$|[/_.-])", path):
            return False
    return bool(targets)


def runner(argv: list[str]) -> str:
    """Recognized functional commands. This never grants permission to run one."""
    if not argv:
        return ""
    base = PurePosixPath(argv[0]).name
    rest = argv[1:]
    if re.fullmatch(r"python[\d.]*", base) and rest:
        if rest[0] == "-m":
            return runner(rest[1:])
        if PurePosixPath(rest[0]).name == "manage.py" and rest[1:] == ["migrate", "--check"]:
            return "migrations"
        base = PurePosixPath(rest[0]).name
    if base == "playwright" and rest[:1] == ["test"]:
        return "browser"
    if base in ("npm", "pnpm", "yarn", "bun"):
        if rest[:1] == ["run"]:
            rest = rest[1:]
        if rest[:1] in (["test:e2e"], ["e2e"], ["smoke"], ["test:smoke"]):
            return "functional"
    if re.fullmatch(
        r"(?:smoke[_-]?test|test[_-]?smoke|e2e|test[_-]?e2e|smoke)\.(?:py|sh|js|mjs)", base
    ):
        return "functional"
    if base == "pytest" and _pytest_workflow(rest):
        return "functional"
    return ""


def ran_nothing(output: str) -> bool:
    """Explicit empty-suite summaries, without guessing from a quiet successful run."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", output)
    # One empty package or module among others that ran tests is normal.
    if re.search(
        r"\b(?:[1-9]\d* pass(?:ed|ing)|ran [1-9]\d* tests?|[1-9]\d* tests? passed|"
        r"(?:tests run|total tests?):\s*[1-9]\d*)\b|^# tests [1-9]|"
        r"^ok\s+\S+\s+(?:[\d.]+s|\(cached\))(?!.*\[no tests to run\])",
        text,
        re.I | re.M,
    ):
        return False
    return bool(
        re.search(
            r"\b(?:no tests? (?:(?:were )?(?:ran|found|collected|executed)|to run)|no test files found|0 passed|"
            r"(?:ran|found|running|executed) 0 tests?|collected 0 items?|0 tests? (?:ran|found|executed)|"
            r"tests?:\s*0 total|total tests?:\s*0|0 passing|tests run:\s*0)\b|^(?:# tests 0|0 tests?)\s*$",
            text,
            re.I | re.M,
        )
    )


_WORKDIR = "com.docker.compose.project.working_dir"


def _belongs_to_project(row, root) -> bool:
    """Only a known absolute working directory can link a service to this project."""
    if root is None:
        return True  # Standalone output parsing without a project scope.
    labels = row.get("Labels")
    if isinstance(labels, str):
        values = [
            part[len(_WORKDIR) + 1 :]
            for part in labels.split(",")
            if part.startswith(_WORKDIR + "=")
        ]
        folder = values[0] if len(values) == 1 else None
    elif isinstance(labels, dict):
        folder = labels.get(_WORKDIR)
    else:
        return False
    if not isinstance(folder, str) or not Path(folder).is_absolute():
        return False
    try:
        return Path(folder).resolve().is_relative_to(Path(root).resolve())
    except (OSError, RuntimeError, ValueError):
        return False


def observations(mode: str, output: str, root=None) -> list[str]:
    """What a successful command showed, from its output only, never assistant prose.

    An empty list means no credit towards the plan, not that the command failed.
    """
    if mode in ("compose", "migrations"):
        return [mode]
    if mode == "services":
        try:
            data = output.strip()
            rows = (
                json.loads(data)
                if data.startswith("[")
                else [json.loads(line) for line in data.splitlines() if line.strip()]
            )
        except (ValueError, RecursionError):
            return []
        if rows and all(
            isinstance(row, dict)
            and row.get("State") == "running"
            and row.get("Health") == "healthy"
            and _belongs_to_project(row, root)
            for row in rows
        ):
            return ["runtime"]
        return []
    if mode not in ("functional", "browser"):
        return []
    # Upper case only for the bare words: "payment failed" may be what the page shows.
    if ran_nothing(output) or re.search(
        r"\b(?:[1-9]\d* (?i:failed|errors?|skipped)|FAILED|FAIL)\b", output
    ):
        return []
    passed = bool(re.search(r"\b[1-9]\d* passed\b", output))
    # A project's smoke harness may report individual completed assertions.
    tags = set(re.findall(r"(?m)^PASS (runtime|functional|browser|persistence)\s*$", output))
    if passed:
        tags.add(mode)
    if "browser" in tags:
        tags.add("functional")
        tags.add("runtime")
    return sorted(tags)


def _snapshot_checks(state):
    tree = state.pause_tree or state.pending_tree or state.last_tree
    return [
        c for c in state.checks if tree and c.get("tree") == tree and not c.get("changed_files")
    ]


def current(state):
    return [c for c in _snapshot_checks(state) if c.get("passed")]


def runtime_unconfirmed(state):
    """A completed health probe takes precedence over indirect browser evidence."""
    return any(
        c.get("kind") == "runtime" and c.get("exit") == 0 and not c.get("passed")
        for c in _snapshot_checks(state)
    )


def verified(state):
    done = {goal for c in current(state) for goal in c.get("observations", [])}
    if runtime_unconfirmed(state):
        done.discard("runtime")
    return done


def missing(state):
    done = verified(state)
    return [g for g in state.verification_plan if g not in done]


def instructions(state) -> str:
    if not state.verification_plan:
        return ""
    return (
        "\nVerification plan for the final files:\n"
        + "\n".join("- " + LABELS[g] for g in state.verification_plan)
        + "\nUse existing project tools and normal approvals. Use only local disposable test data. "
        "Never reset live data, stop unrelated services, or use production credentials. "
        + (
            "Use the running test stack. Report any unavailable services. "
            if state.verification_only
            else ""
        )
        + (
            "For Compose, validate config and check the isolated stack with docker compose ps --format json. "
            if "compose" in state.verification_plan
            else ""
        )
        + (
            "For Django use python manage.py migrate --check. "
            if "migrations" in state.verification_plan
            else ""
        )
        + "Use real smoke tests (python scripts/smoke_test.py) "
        "or npx playwright test with a passed count. Exercise the requested user actions and verify "
        "successful reads before asserting absence after deletion. For CRUD, create, read, update "
        "and delete a unique test record. Where requested verify persistence after restarting an isolated test service. "
        "A smoke test can print a separate PASS runtime, PASS functional, PASS browser or PASS persistence "
        "line only after the corresponding real assertions pass. Never echo results to simulate tests. "
        "Report anything unavailable. Avoid rereading unchanged files or repeating successful checks."
    )


def assign_ids(previous, found):
    """Keep citations attached to a command across reruns and reordered checks."""
    next_id = max((c.get("check_id", 0) for c in previous), default=0)
    known = {}
    for check in [*previous, *found]:
        key = check.get("identity") or check["command"]
        if "check_id" not in check:
            if key not in known:
                next_id += 1
                known[key] = next_id
            check["check_id"] = known[key]
        known[key] = check["check_id"]


def _references(state):
    return {f"C{c.get('check_id', i)}": c["command"] for i, c in enumerate(current(state), 1)}


def evidence_list(state) -> str:
    return "\n".join(f"{key} {command}" for key, command in _references(state).items())


def _changed_line(note, patches):
    for match in re.finditer(r"([^\s`'\"]+):(\d{1,9})\b", note):
        patch = patches.get(match[1])
        if not patch:
            continue
        target = int(match[2])
        number = None
        for line in patch.splitlines():
            hunk = re.match(r"@@ -[\d,]+ \+(\d+)", line)
            if hunk:
                number = int(hunk[1])
            elif number is not None and line.startswith((" ", "+")):
                if number == target and line.startswith("+"):
                    return True
                number += 1
    return False


def evidence_problem(state, rows, patches) -> str:
    if state.audit:
        return ""
    if not rows or not any(r["status"] != "withdrawn" for r in rows):
        return "Provide the requested requirements checklist."
    # Use the same identity and correction rules as the findings ledger.
    from polyglot_ai.core.review.loop import _merge_requirements

    merged = [dict(r) for r in state.requirements]
    seen = _merge_requirements(merged, rows)
    for i, prior in enumerate(state.requirements):
        if prior["status"] != "withdrawn" and i not in seen:
            return f"Recheck requirement R{i + 1} on the current files and include its evidence."
    rows = merged
    sources = set(_references(state))
    for row in rows:
        note = row.get("note", "")
        if row["status"] not in ("met", "withdrawn"):
            return "A requirement is still unverified."
        if row["status"] == "met" and not (
            sources.intersection(re.findall(r"\bC[1-9]\d*\b", note)) or _changed_line(note, patches)
        ):
            return "Each met requirement needs a current check ID or a changed file:line reference."
    return ""


def level(state) -> int:
    if not state.rounds or (state.audit and state.round == 1):
        return 0
    if not state.checks_ok() or not current(state):
        return 1
    done = verified(state)
    if runtime_unconfirmed(state):
        return 2
    # A library or command-line tool has nothing to start.
    if "runtime" not in done and ("runtime" in state.verification_plan or "functional" not in done):
        return 2
    if "functional" not in done:
        return 3
    regression = any(
        c.get("kind") == "test"
        and not c.get("observations")
        and re.search(r"\b(?:[1-9]\d* passed|Ran [1-9]\d* tests?)\b", c.get("output", ""))
        for c in current(state)
    )
    if (
        state.converged
        and regression
        and state.verification_plan
        and not missing(state)
        and state.evidence_verified
        and not state.waived
    ):
        return 5
    return 4


def summary(state) -> str:
    score = level(state)
    lines = [
        f"**Verification · Level {score} · {LEVELS[score]}**"
        if score
        else "**Verification · Awaiting review**"
    ]
    done = verified(state)
    for key in LABELS:
        if (
            key not in state.verification_plan
            and key not in done
            and not (key == "runtime" and runtime_unconfirmed(state))
        ):
            continue
        lines.append(f"- {LABELS[key]} — " + ("passed" if key in done else "not verified"))
    if state.requirements:
        total = [r for r in state.requirements if r["status"] != "withdrawn"]
        met = sum(r["status"] == "met" for r in total)
        lines.append(
            f"Requirements met · {met}/{len(total)} · "
            + ("references checked" if state.evidence_verified else "reviewer assessment")
        )
    return "\n".join(lines)


def compact_history(messages):
    """Trim only older, redundant tool payloads in a copy for this request."""
    result = list(messages)
    shells = {
        call.get("id")
        for msg in messages
        if msg.get("role") == "assistant"
        for call in msg.get("tool_calls") or []
        if isinstance(call, dict)
        and (call.get("function") or {}).get("name") == "shell_exec"
        and call.get("id")
    }
    seen = set()
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        text = message.get("content")
        if message.get("role") != "tool" or not isinstance(text, str) or len(text) < 1200:
            continue
        if index < len(messages) - 4:
            if text in seen:
                result[index] = dict(
                    message, content="[Identical result repeated later in this conversation.]"
                )
            elif (
                message.get("tool_call_id") in shells
                and len(text) > 6000
                and re.search(r"(?m)^(?:#\d+ |Step \d+/\d+ : |\[\+\] Building )", text)
            ):
                result[index] = dict(
                    message,
                    content=text[:1000] + "\n[Earlier build log shortened]\n" + text[-3000:],
                )
        seen.add(text)
    return result


def efficiency(state):
    lines = ["**Context efficiency**"]
    for role in ("Builder", "Reviewer"):
        rows = [
            u
            for u in state.usage
            if (u.get("phase", "").startswith(("review", "audit"))) == (role == "Reviewer")
            and u.get("request")
        ]
        if not rows:
            continue
        peak = max(u.get("in", 0) for u in rows)
        lines.append(
            f"{role} · {len(rows)} request{'s' if len(rows) != 1 else ''} · peak reported input {peak:,} tokens"
            if peak
            else f"{role} · {len(rows)} requests · token usage unavailable"
        )
        known = [u for u in rows if "cached" in u]
        if known:
            cached = sum(u["cached"] for u in known)
            uncached = sum(u["in"] for u in known) - cached
            lines.append(
                f"Cache data for {len(known)}/{len(rows)} requests · {cached:,} cached · {uncached:,} uncached input tokens"
            )
        else:
            lines.append("Cache usage unavailable")
    if any(u.get("request") for u in state.usage):
        lines.append(
            f"Requests with compacted history · {sum(bool(u.get('compacted')) for u in state.usage)}"
        )
        lines.append(f"Repeated file reads · {state.repeated_reads}")
    return "\n\n".join(lines) if len(lines) > 1 else "Request metrics unavailable."


def compact_request(request):
    """Work on the already fitted history so a duplicate always has a surviving copy."""
    from dataclasses import replace
    from polyglot_ai.core.ai.context_budget import estimate

    shortened = compact_history(request.messages)
    changed = sum(a is not b for a, b in zip(request.messages, shortened))
    if not changed:
        return request
    saved = max(0, estimate(request.messages) - estimate(shortened))
    return replace(
        request,
        messages=shortened,
        trimmed=request.trimmed + changed,
        estimated=max(0, request.estimated - saved),
    )


def request_metrics(request, usage):
    result = {"request": True, "compacted": bool(request.trimmed or request.omitted)}
    usage = usage or {}
    cached = usage.get("cached_tokens")
    if type(cached) is int and 0 <= cached <= (usage.get("prompt_tokens") or 0):
        result["cached"] = cached
    return result
