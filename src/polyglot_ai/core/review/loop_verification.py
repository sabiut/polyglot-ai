"""Evidence from project checks, scoped to the snapshot under review."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from pathlib import Path, PurePosixPath

from . import verification_adapters as adapters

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


def without_attachments(text: str) -> str:
    """Recover the instruction from older transcripts and follow-up answers."""
    return re.split(r"\n\n(?:--- |\[?Attached: )", text, maxsplit=1)[0].strip()


def request_text(state) -> str:
    """Use the original instructions and clarifications, excluding attached file bodies."""
    dropped = [row for row in state.requirements if row.get("user_withdrawn")]
    gone = {row["text"].strip() for row in dropped}
    # The message that dropped it names it too.
    notes = [row.get("note", "") for row in dropped]
    kept = []
    for text in (
        state.test_instruction or state.task,
        *(row["text"] for row in state.requirements),
        *state.answers,
    ):
        text = without_attachments(text)
        if text and text not in gone and not any(note.endswith(": " + text) for note in notes):
            kept.append("\n".join(line for line in text.splitlines() if line.strip() not in gone))
    return "\n".join(kept)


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


def php_check(argv):
    """Recognize test runners and Pint's read-only mode. Never infer tests from a service name."""
    if not argv:
        return ""
    if PurePosixPath(argv[0]).name == "php":
        argv = argv[1:]
    if not argv:
        return ""
    tool = PurePosixPath(argv[0]).name
    args = argv[1:]
    if any(
        a.split("=")[0]
        in {
            "--list-suites",
            "--list-groups",
            "--list-covers",
            "--list-uses",
            "--list-tests",
            "--list-tests-xml",
            "--generate-configuration",
            "--migrate-configuration",
            "--help",
            "--version",
            "--init",
            "--profile-only",
            "--explain",
            "--dry-run",
            "--list",
            "-h",
            "-V",
        }
        for a in args
    ):
        return ""
    if any(re.search(r"[;&|`<>\n]", a) for a in argv):
        return ""
    if tool == "artisan" and args[:1] == ["test"]:
        return "artisan"
    if tool in {"phpunit", "pest"}:
        return tool
    if tool == "pint" and "--test" in args and "--repair" not in args:
        return "pint"
    return ""


def plain_output(output):
    return re.sub(r"\x1b\[[0-9;]*m", "", output)


# Every state Pest prints beside "passed" that is not a failure.
_PEST_OTHER = r"(?:skipped|pending|incomplete|risky|warnings?|todos?|deprecated|notices?)"


def php_summary(tool, output):
    """Classify a zero exit using runner summaries, before clipping the saved tail."""
    # Read the runner's own lines only. A passing test may be named after a
    # failure ("it marks FAILED payments", "it returns 3 errors").
    if re.search(
        r"(?m)^[ \t]*(?:(?:FAILURES|ERRORS)![ \t\r]*$|FAIL(?:ED)?\b"
        r"|Tests:.*\b(?:[1-9]\d* (?:failed|errors?)|(?:Failures|Errors):\s*[1-9]))",
        output,
    ):
        return "failed", 0
    if tool == "pint":
        if re.search(r"(?m)^[ \t]*PASS[ \t]+.*?\b[1-9]\d* files?\s*$", output):
            return "passed", 0
        return "incomplete", 0
    if re.search(
        r"^[ \t]*(?:(?:INFO[ \t]+)?no tests? (?:were )?(?:executed|found|ran)[.!]?"
        r"|(?:Tests?:[ \t]*)?0 passed(?:[ \t]+\(\d+ assertions?\))?"
        r"|Tests?:[ \t]*0(?:, [A-Za-z ]+: \d+)*\.?"
        r"|OK \(0 tests?, \d+ assertions?\))[ \t\r]*$",
        output,
        re.I | re.M,
    ):
        return "empty", 0
    for line in reversed(output.splitlines()):
        line = line.strip()
        match = re.fullmatch(
            r"OK \(([1-9]\d{0,8}) tests?, \d+ assertions?\)"
            r"|Tests:\s*([1-9]\d{0,8}), Assertions: \d+(?:, [A-Za-z ]+: \d+)*\.?",
            line,
        )
        if match:
            # PHPUnit reports the suite size, including tests without a passing
            # result. Warnings and deprecations are events, not failed tests.
            total = int(match[1] or match[2])
            for amount in re.findall(
                r", (?:Skipped|Incomplete|Risky|Risky tests): (\d+)", line, re.I
            ):
                if len(amount) > 9:
                    return "incomplete", 0
                total -= int(amount)
            if total == 0:
                return "empty", 0
            if total < 0:
                return "incomplete", 0
            return "passed", total
        match = re.fullmatch(
            rf"(?:Tests:\s*)?(?:\d+ {_PEST_OTHER},\s*)*"
            rf"([1-9]\d{{0,8}}) passed(?:, \d+ {_PEST_OTHER})*"
            r"(?:\s+\(\d+ assertions?\))?",
            line,
        )
        if match:
            return "passed", int(match[1])
    return "incomplete", 0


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
    if base in ("playwright", "playwright.cmd") and rest[:1] == ["test"]:
        return "browser"
    if (script := adapters.package_script(argv)) and script.name in {
        "test:e2e",
        "e2e",
        "smoke",
        "test:smoke",
    }:
        return "functional"
    if re.fullmatch(
        # A version may follow: a repaired script is often saved as smoke_v2.py.
        r"(?:smoke[_-]?test|test[_-]?smoke|e2e|test[_-]?e2e|smoke)(?:[_-]?v?\d+)?"
        r"\.(?:py|sh|js|mjs)",
        base,
    ):
        return "functional"
    if base == "pytest" and _pytest_workflow(rest):
        return "functional"
    return ""


# The smoke protocol uses whole lines. A test name or a log message
# mentioning a failure is not a harness verdict.
_WORKFLOW_MARKER = re.compile(
    r"^(PASS|FAIL|FAILED)[ \t]+(runtime|functional|browser|persistence)[ \t]*\r?$", re.M
)


def failed_test_summary(output: str) -> bool:
    """Only a runner summary, never a test title containing the word failed."""
    from polyglot_ai.core.ai.test_results import failure_count

    return failure_count(output) > 0 or any(
        verdict != "PASS" for verdict, _ in _WORKFLOW_MARKER.findall(output)
    )


_UNITTEST_SUMMARY = re.compile(
    r"(?m)^[ \t]*Ran ([1-9]\d{0,8}) tests?\b[^\r\n]*"
    r"(?:\s*OK[ \t]*\(([^\r\n)]*)\))?"
)


def _unittest_executed(text):
    """unittest includes skipped tests in 'Ran N'. Pair each total with its own footer."""
    if "Ran " not in text:
        return None
    total = None
    for row in _UNITTEST_SUMMARY.finditer(text):
        skip = re.search(r"\bskipped\s*=\s*(\d{1,9})\b", row[2] or "")
        executed = int(row[1]) - (int(skip[1]) if skip else 0)
        total = (total or 0) + max(0, executed)
    return total


def ran_nothing(output: str) -> bool:
    """Explicit empty-suite summaries, without guessing from a quiet successful run."""
    text = plain_output(output)
    return _empty_suite(text, _unittest_executed(text))


def _empty_suite(text, unittest_count):
    from polyglot_ai.core.ai.test_results import pytest_empty

    if unittest_count == 0:
        return True
    # One empty package or module among others that ran tests is normal.
    if re.search(
        r"\b(?:[1-9]\d* pass(?:ed|ing)|ran [1-9]\d* tests?|[1-9]\d* tests? passed|"
        r"(?:tests run|total tests?):\s*[1-9]\d*)\b|^# tests [1-9]|"
        r"^ok\s+\S+\s+(?:[\d.]+s|\(cached\))(?!.*\[no tests to run\])",
        text,
        re.I | re.M,
    ):
        return False
    return pytest_empty(text) or bool(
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
    output = plain_output(output)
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
    tags = {tag for verdict, tag in _WORKFLOW_MARKER.findall(output) if verdict == "PASS"}
    if passed:
        tags.add(mode)
    if "browser" in tags:
        tags.add("functional")
        tags.add("runtime")
    return sorted(tags)


@dataclass(frozen=True, slots=True)
class RunnerResults:
    """Facts extracted before clipping. Never retain command text or log fragments."""

    php: tuple[str, int]
    pint: tuple[str, int]
    empty: bool
    failed: bool
    count: int
    ran: bool
    workflow: tuple[str, ...]
    browser: tuple[str, ...]
    healthy: bool
    summaries: tuple[tuple[str, adapters.Summary], ...] = ()
    skipped: bool = False
    npm_launches: frozenset[str] = frozenset()
    unmatched_filter: bool = False
    failed_goals: tuple[str, ...] = ()
    passed_goals: tuple[str, ...] = ()
    python_suites: tuple[str, ...] = ()
    playwright: adapters.Summary | None = None
    passed_line: bool = False

    def confirms_compose_test(self, tool, summary, mode=""):
        """A Compose client exit alone cannot prove that the service ran its tests."""
        if mode in ("functional", "browser"):
            if not summary.command_passed:
                return False
            if mode in self.passed_goals or (
                mode == "functional" and "browser" in self.passed_goals
            ):
                return True
            # An anchored pass line is also how Playwright reports text results.
            # Build progress and service startup messages are not runner output.
            return summary.result == adapters.Result.PASSED and bool(
                self.playwright or self.passed_line or adapters.summary_for(tool, self.summaries)
            )
        if summary.result != adapters.Result.PASSED:
            return False
        if tool in ("manage.py test", "pytest test"):
            return tool in self.python_suites
        # For example, a Go package summary can establish a pass without
        # reporting the number of individual tests.
        return True

    def for_command(
        self, argv, tool, *, failed=False, optional=None, config=None, mode="", compose=False
    ):
        """Use the same execution proof in plans, reviews and clean copies."""
        config = config or adapters.npm_config(argv)
        # A later JSON reporter must not hide a failed earlier suite, even
        # when a package script returns only the last process's exit code.
        if (
            failed
            or self.failed
            or (
                self.playwright
                and (
                    self.playwright.result == adapters.Result.FAILED
                    or any(
                        summary.result == adapters.Result.FAILED for _, summary in self.summaries
                    )
                )
            )
        ):
            return adapters.Summary(adapters.Result.FAILED)
        if config.usage or (
            self.unmatched_filter and argv and PurePosixPath(argv[0]).name == "pnpm"
        ):
            return adapters.Summary(adapters.Result.INCOMPLETE)
        optional = optional or config.needs_proof
        script = adapters.package_script(argv) if optional or self.playwright else None
        if optional and script and not script.test:
            # A launch message only proves a real shell was handed the script.
            if config.unproven_shell or not script.was_launched(self.npm_launches, config):
                return adapters.Summary(adapters.Result.INCOMPLETE)
            return adapters.Summary(adapters.Result.PASSED)
        mode = mode or runner(argv)
        if self.playwright and (
            mode == "browser" or (script and (script.test or mode == "functional"))
        ):
            result = self.playwright
        else:
            result = self.for_test(tool, failed=failed, require_summary=optional)
        if config.multiple_packages and config.unproven_shell and result.command_passed:
            # An aggregate count from a sibling cannot vouch for a package
            # whose script may never have started.
            return adapters.Summary(adapters.Result.INCOMPLETE)
        needs_proof = mode in ("functional", "browser") or (tool and tool != "pint")
        if compose and needs_proof and result.command_passed:
            if not self.confirms_compose_test(tool, result, mode):
                return adapters.Summary(adapters.Result.INCOMPLETE)
            if result.result == adapters.Result.UNKNOWN:  # Explicit PASS from the harness.
                return adapters.Summary(adapters.Result.PASSED)
        return result

    def for_test(self, tool, *, failed=False, require_summary=False):
        """Classify once for plan steps, review checks and clean copies."""
        # An unnamed clean-copy setup script may itself invoke PHP tests.
        if failed or self.failed or (not tool and self.php[0] == "failed"):
            return adapters.Summary(adapters.Result.FAILED)
        if tool in ("artisan", "phpunit", "pest", "pint"):
            status, count = self.pint if tool == "pint" else self.php
            return adapters.Summary(adapters.Result(status), count)
        if native := adapters.summary_for(tool, self.summaries):
            return native
        if self.empty or (not tool and self.php[0] == "empty"):
            return adapters.Summary(
                adapters.Result.SKIPPED if self.skipped else adapters.Result.EMPTY
            )
        if self.count:
            return adapters.Summary(adapters.Result.PASSED, self.count, self.ran)
        if require_summary:
            # npm --if-present returns zero even when there is no script.
            return adapters.Summary(adapters.Result.INCOMPLETE)
        return adapters.Summary()

    def observations(self, mode):
        if mode in ("compose", "migrations"):
            return [mode]
        if mode == "services" and self.healthy:
            return ["runtime"]
        if self.playwright and mode in ("functional", "browser"):
            if self.playwright.result != adapters.Result.PASSED:
                return []
            return ["browser", "functional", "runtime"] if mode == "browser" else ["functional"]
        if mode == "functional":
            return list(self.workflow)
        if mode == "browser":
            return list(self.browser)
        return []


def runner_results(output, root=None):
    """Use the execution result when available, or parse a complete legacy message."""
    saved = getattr(output, "runner_results", None)
    if isinstance(saved, RunnerResults):
        return saved
    text = plain_output(output)
    playwright, text = adapters.extract_playwright(text)
    unittest_count = _unittest_executed(text)
    count, ran = _test_counts(text, unittest_count)
    # Match the runner's own lines before clipping. A BuildKit progress
    # line such as '#9 0.42 5 passed' describes a different execution.
    suites = []
    passed_line = bool(
        count
        and re.search(
            r"(?m)^[= \t]*(?:\d+ (?:skipped|deselected|xfailed|xpassed), )*[1-9]\d* passed\b", text
        )
    )
    if ran and unittest_count:
        suites.append("manage.py test")
    if passed_line:
        suites.append("pytest test")
    markers = set(_WORKFLOW_MARKER.findall(text))
    return RunnerResults(
        php_summary("phpunit", text),
        php_summary("pint", text),
        _empty_suite(text, unittest_count),
        failed_test_summary(text),
        count,
        ran,
        tuple(observations("functional", text)),
        tuple(observations("browser", text)),
        bool(text.lstrip().startswith(("{", "[")) and observations("services", text, root)),
        adapters.summaries(text),
        bool(re.search(r"\b[1-9]\d* skipped\b", text)) or unittest_count == 0,
        adapters.npm_launches(text),
        bool(re.search(r"(?im)^\s*No projects matched the filters?\b", text)),
        tuple(sorted({goal for verdict, goal in markers if verdict != "PASS"})),
        tuple(sorted(goal for verdict, goal in markers if verdict == "PASS")),
        tuple(suites),
        playwright,
        passed_line,
    )


def snapshot(state):
    """The files being reported, which can differ from the last reviewed files."""
    return state.pause_tree or state.pending_tree or state.last_tree


def _snapshot_checks(state):
    tree = snapshot(state)
    return [
        c for c in state.checks if tree and c.get("tree") == tree and not c.get("changed_files")
    ]


def current(state):
    return [c for c in _snapshot_checks(state) if c.get("passed") and not c.get("invalidated")]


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


OUTSIDE_TEST_REQUEST = "Blocked: run only the requested tests in the requested location."


def requested_tests(state):
    """Only a standalone test request has a command obligation here.

    Explicit workflow verification (the report action) keeps its functional
    goals. For a test-only turn reuse Plan's runner and location matching.
    """
    if not state.verification_only:
        return ""
    from .task_routing import Route, instruction, route

    if state.test_instruction:
        return instruction(state.test_instruction)
    text = without_attachments(state.task)
    return instruction(text) if route(text) == Route.VERIFY else ""


def test_launch(state, call, root):
    """Use the same preflight as Plan, including the resolved Compose runner."""
    from polyglot_ai.core.ai.plan_models import PlanStep
    from polyglot_ai.core.ai.plan_verification import retry_commands

    step = PlanStep(index=0, title=requested_tests(state), description="")
    step.checks = list(state.checks)
    prepared = {}
    if not retry_commands([call], root, step=step, snapshots=prepared):
        return "", ""
    return prepared[0].command, prepared[0].effective


def test_request_gap(state):
    if not (request := requested_tests(state)):
        return ""
    from polyglot_ai.core.ai.plan_models import PlanStep
    from polyglot_ai.core.ai.plan_verification import outstanding

    step = PlanStep(index=0, title=request, description="")
    step.checks = current(state)
    return outstanding(step)


def unverified_request(state):
    active = [
        row
        for row in state.requirements
        if row.get("status") != "withdrawn" and not row.get("user_withdrawn")
    ]
    return bool(not state.audit and state.rounds and active) and all(
        row.get("status") == "unverified" and not row.get("user_accepted") for row in active
    )


def local_passed(state):
    """A successful command set alone cannot satisfy an unfinished plan."""
    return state.checks_ok() and not runtime_unconfirmed(state) and not missing(state)


def browser_retry():
    return (
        "Browser verification is still missing. Run the browser check "
        "on the approved files without editing them. Use the project's installed Playwright "
        "runner explicitly, for example npx playwright test in the frontend or "
        "docker compose run --rm e2e npx playwright test if e2e is its browser service. "
        "Use the actual service and project settings. Keep normal approvals and isolated "
        "test data. Report real passed counts. If unavailable, explain the blocker and stop."
    )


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


def check_key(check):
    """A command's citations and retries belong to the stack it actually targeted."""
    return check.get("identity") or check["command"], check.get("compose_project", "")


def assign_ids(previous, found):
    """Keep citations attached to a command across reruns and reordered checks."""
    next_id = max((c.get("check_id", 0) for c in previous), default=0)
    known = {}
    for check in [*previous, *found]:
        key = check_key(check)
        if "check_id" not in check:
            if key not in known:
                next_id += 1
                known[key] = next_id
            check["check_id"] = known[key]
        known[key] = check["check_id"]


def numbered(state):
    """Use saved IDs even if checks were reordered. Legacy checks get unused IDs."""
    used = {c["check_id"] for c in state.checks if "check_id" in c}
    fallback = 1
    for check in state.checks:
        number = check.get("check_id")
        if number is None:
            while fallback in used:
                fallback += 1
            number = fallback
            fallback += 1
        yield f"C{number}", check


def cited_checks(state):
    valid = {id(c) for c in current(state)}
    return {key: c for key, c in numbered(state) if id(c) in valid}


def affected_ids(raw):
    targets = raw.get("affected_checks")
    if isinstance(targets, str):
        targets = targets.replace(",", " ").split()
    return {str(key).strip().upper() for key in targets} if isinstance(targets, list) else set()


def impact_problem(state, reply):
    """Ask for repair before letting a claim invalidate another check."""
    from polyglot_ai.core.review.loop import _evidence

    sources = cited_checks(state)
    for raw in reply.findings:
        if str(raw.get("evidence_impact", "")).lower().strip() != "invalidated":
            continue
        ids = affected_ids(raw)
        if not ids or not ids <= sources.keys() or not _evidence(raw.get("evidence")):
            return (
                "For an invalidated result quote the faulty assertion in evidence and list "
                "the current passing check IDs in affected_checks. If the impact is uncertain, "
                "use potentially_affected. Return the complete corrected review JSON."
            )
    return ""


def assess_finding(finding, raw, sources):
    """Keep reviewer assessments separate from check output and severity."""
    impact = str(raw.get("evidence_impact", "")).lower().strip().replace(" ", "_")
    if impact not in {"unaffected", "potentially_affected", "invalidated"}:
        # Older reviewers can flag a false pass in prose. Never infer a
        # confirmed failure from wording alone.
        if not sources or not re.search(
            r"false (?:positive|(?:\w+ ){0,2}pass)\b|can pass (?:even |when |without )|"
            r"does not (?:assert|verify)|can mask (?:a )?failure",
            finding.title + " " + finding.body,
            re.I,
        ):
            return
        impact = "potentially_affected"
    ids = affected_ids(raw) & sources.keys()
    finding.evidence_checks = ", ".join(key for key in sources if key in ids)
    finding.evidence_impact = impact
    finding.evidence_reason = " ".join(
        str(raw.get("evidence_reason") or finding.body or finding.title).split()
    )[:400]
    if impact == "invalidated":
        for key in ids:
            check = sources[key]
            if test_count(check):
                check["require_count"] = True
            check.update(invalidated=True, passed=False)


def invalidated(state):
    return any(c.get("invalidated") for c in state.checks)


def note_known_checks(state):
    """Remember which commands existed when a check was invalidated.

    Only one added since can take its place: an older one was no answer
    to the finding.
    """
    newest = max((c.get("check_id", 0) for c in state.checks), default=0)
    for check in state.checks:
        if check.get("invalidated"):
            check.setdefault("known_checks", newest)


def replace_invalidated(state, *, reviewed=False):
    """Let a new command take the place of an invalidated one.

    Repairing a check often renames it, and the old command then has
    nothing left to run. The reviewer must have confirmed every finding
    that invalidated it, and the new command must pass on the final files
    and prove the same steps. A check that recorded no steps can only be
    matched by kind, so that needs ``reviewed``: a review that saw the
    new command.
    """
    for old in [c for c in state.checks if c.get("invalidated")]:
        ref = f"C{old.get('check_id')}"
        findings = [
            f
            for f in state.ledger.values()
            if f.evidence_impact == "invalidated" and ref in f.evidence_checks.split(", ")
        ]
        if (
            "known_checks" not in old
            or not findings
            or any(f.status not in ("fixed", "withdrawn") for f in findings)
        ):
            continue
        goals = set(old.get("observations", []))
        for new in current(state):
            if (
                new.get("check_id", 0) > old["known_checks"]
                and new.get("kind") == old.get("kind")
                and (goals <= set(new.get("observations", [])) if goals else reviewed)
                and (test_count(new) or not old.get("require_count"))
            ):
                # Held to the same rule from here on: a later edit means
                # running it again.
                new["reverified"] = True
                if old.get("require_count"):
                    new["require_count"] = True
                new["known_checks"] = max(c.get("check_id", 0) for c in state.checks)
                state.checks = [c for c in state.checks if c is not old]
                break


def rerun_text(check):
    """An invalidated check in a few words, with what its last run left unproven."""
    text = "invalidated, rerun required"
    if check.get("unproven"):
        text += "; the last run passed but didn't show " + ", ".join(
            f"PASS {goal}"
            if goal in ("runtime", "functional", "browser", "persistence")
            else LABELS[goal]
            for goal in check["unproven"]
        )
    elif check.get("uncounted"):
        text += "; the last run passed but didn't show how many tests ran"
    return text


def concerns(state):
    return [
        f
        for f in state.ledger.values()
        if f.evidence_impact in ("potentially_affected", "invalidated")
        and f.status not in ("fixed", "withdrawn")
    ]


def impact_text(f):
    checks = f" ({f.evidence_checks})" if f.evidence_checks else ""
    return (
        f"{f.id} · {f.evidence_impact.replace('_', ' ').capitalize()}{checks} — {f.evidence_reason}"
    )


def test_count(check):
    """Only count an explicit positive summary from this test run."""
    if check.get("kind") != "test" or not check.get("passed"):
        return 0
    if "php_tests" in check:
        return check["php_tests"]
    if "reported_tests" in check:
        return check["reported_tests"]
    return _reported_tests(check.get("output", ""))[0]


def _ran_unit(check):
    if "reported_tests" in check:
        return check.get("tests_run", False)
    return _reported_tests(check.get("output", ""))[1]


def _reported_tests(text):
    text = plain_output(text)
    return _test_counts(text, _unittest_executed(text))


def _test_counts(text, unittest_count):
    if re.search(r"\b(?:[1-9]\d* (?:failed|errors?)|FAIL(?:ED)?)\b", text):
        return 0, False
    if unittest_count is not None:
        return unittest_count, bool(unittest_count)
    summaries = re.findall(
        r"\b(?:([1-9]\d{0,8}) passed|Ran ([1-9]\d{0,8}) tests?|OK \(([1-9]\d{0,8}) tests?)\b",
        text,
    )
    if not summaries:
        return 0, False
    return int(next(filter(None, summaries[-1]))), bool(summaries[-1][1])


def evidence_rows(state):
    checks = cited_checks(state)
    done = verified(state)
    for key, label in LABELS.items():
        if (
            key not in state.verification_plan
            and key not in done
            and not (key == "runtime" and runtime_unconfirmed(state))
        ):
            continue
        refs = [
            ref for ref, c in checks.items() if key in c.get("observations", []) and key in done
        ]
        yield label, refs
    regression = [ref for ref, c in checks.items() if not c.get("observations") and test_count(c)]
    if regression:
        yield "Regression tests", regression


def _references(state):
    return {key: c["command"] for key, c in cited_checks(state).items()}


def evidence_list(state) -> str:
    return "\n".join(f"{key} {command}" for key, command in _references(state).items())


_CITATION = re.compile(
    r"(?:\x60([^\x60\n]+)\x60|([^\s\x60'\"()[\]{},;]+)):(-?)(\d+)(?:[-–](\d+))?\b"
)
#: What names a file, unlike an image tag, a port or a header: a suffix, or a known name.
_FILE = re.compile(
    r"(?:^|/)(?:[^/:]*\.[A-Za-z][A-Za-z0-9]{0,9}|(?:Docker|Make|Jenkins|Proc|Rake|Gem|Vagrant|Brew)file|"
    r"LICENSE|README|CMakeLists)$"
)
_HOST = re.compile(r"[\w.-]+\.(?:com|org|net|io|dev|local|localhost|internal|example|test)", re.I)


def _removed_lines(patch: str) -> set[int]:
    """Line numbers in the earlier version, for work that only takes something away."""
    removed = set()
    number = None
    for line in patch.split("\n"):
        hunk = re.match(r"@@ -(\d+)", line)
        if hunk:
            number = int(hunk[1])
        elif number is not None and line.startswith((" ", "-")):
            if line.startswith("-"):
                removed.add(number)
            number += 1
    return removed


def _added_lines(patch: str) -> set[int]:
    added = set()
    number = None
    for line in patch.split("\n"):
        hunk = re.match(r"@@ -[\d,]+ \+(\d+)", line)
        if hunk:
            number = int(hunk[1])
        elif number is not None and line.startswith((" ", "+")):
            if line.startswith("+"):
                added.add(number)
            number += 1
    return added


def _source_references(note, patches, cache):
    """Check every cited line, including both ends and the interior of ranges."""
    found = False
    for path in patches:
        if " " in path:  # a space would end the name
            note = note.replace(path, path.replace(" ", "\0"))
    for match in _CITATION.finditer(note):
        path, start, end = (match[1] or match[2]).replace("\0", " "), match[4], match[5]
        if column := re.fullmatch(r"(.+?):(\d+)", path):  # file:line:column
            path, start, end = column[1], column[2], None
        path = path.replace("\\", "/").removeprefix("./")
        # A time, port, image tag or count isn't a source citation.
        if path not in patches and (
            "://" in path or _HOST.fullmatch(path) or not _FILE.search(path)
        ):
            continue
        end = end or start
        if path not in patches or max(len(start), len(end)) > 9:
            return False, match[0].replace("\0", " ")
        key = (path, match[3])
        if key not in cache:
            cache[key] = (_removed_lines if match[3] else _added_lines)(patches[path])
        lines = cache[key]
        first, last = int(start), int(end)
        if not 0 < last - first + 1 <= len(lines) or any(
            n not in lines for n in range(first, last + 1)
        ):
            return False, match[0].replace("\0", " ")
        found = True
    return found, ""


def evidence_problem(state, rows, patches) -> str:
    return next((text for _ref, text in _evidence_problems(state, rows, patches)), "")


def unproven(state, rows, patches) -> list[str]:
    """Your confirmed items that only you can settle: nothing the app can check shows them."""
    refs = [ref for ref, _text in _evidence_problems(state, rows, patches)]
    return [ref for ref in state.confirmed_rows if ref in refs]


def _evidence_problems(state, rows, patches):
    """``(R number or "", what is wrong)``, first problem first."""
    if state.audit:
        return
    from polyglot_ai.core.review.loop import (
        _merge_requirements,
        _requirement_key,
        confirmed_problem,
        own_words,
    )

    confirmed = state.confirmed_rows
    accepted = {ref for ref, row in confirmed.items() if row.get("user_accepted")}
    # What the reviewer added to your list needs evidence only if you asked for that.
    everything = state.config.require_evidence or not confirmed
    rows = own_words(confirmed, rows)
    for item in rows:
        if issue := confirmed_problem(confirmed, item):
            yield issue.split()[1 if issue.startswith("Return") else 0], issue
    names = {_requirement_key(item["text"]) for item in rows}
    missing = [
        ref
        for ref, row in confirmed.items()
        if ref not in accepted and _requirement_key(row["text"]) not in names
    ]
    for ref in missing:
        yield (
            ref,
            "Recheck "
            + ", ".join(missing)
            + " separately. Include original text and current evidence for each.",
        )
    if not rows or not any(r["status"] != "withdrawn" for r in rows):
        if not accepted and any(not r.get("user_withdrawn") for r in state.requirements or [{}]):
            yield "", "Provide the requested requirements checklist."
    # Use the same identity and correction rules as the findings ledger.
    merged = [dict(r) for r in state.requirements]
    seen = _merge_requirements(merged, rows)
    cache = {}
    sources = set(_references(state))
    for index, row in enumerate(merged, 1):
        ref = f"R{index}"
        if row["status"] == "withdrawn" or ref in accepted:
            continue
        if not everything and ref not in confirmed:
            continue
        if index <= len(state.requirements) and index - 1 not in seen:
            yield ref, f"Recheck requirement {ref} on the current files and include its evidence."
            continue
        note = row.get("note", "")
        prefix = f"{ref}: " if confirmed else ""
        if row["status"] != "met":
            yield ref, prefix + "A requirement is still unverified."
            continue
        cited = set(re.findall(r"\bC[1-9]\d*\b", note))
        if cited - sources:
            yield ref, prefix + "Replace outdated or unknown check IDs with current evidence."
            continue
        found, bad = _source_references(note, patches, cache)
        if bad:
            yield (
                ref,
                prefix + f"Replace invalid source citation {bad} with a current added line, or "
                "file:-line for a removed one.",
            )
        elif not (cited or found):
            yield (
                ref,
                prefix
                + "Each met requirement needs a current check ID or a changed file:line reference. "
                "For removed code use file:-line with its old line number.",
            )


def references_current(state):
    if not state.evidence_verified or invalidated(state):
        return False
    ids = cited_checks(state).keys()
    return all(
        set(re.findall(r"\bC[1-9]\d*\b", row.get("note", ""))) <= ids
        for row in state.requirements
        if row["status"] == "met"
    )


def level(state) -> int:
    if not state.rounds or (state.audit and state.round == 1):
        return 0
    if invalidated(state) or not state.checks_ok() or not current(state):
        return 1
    done = verified(state)
    if runtime_unconfirmed(state) or unverified_request(state):
        return 2
    # A library or command-line tool has nothing to start.
    if "runtime" not in done and ("runtime" in state.verification_plan or "functional" not in done):
        return 2
    if "functional" not in done or missing(state):
        return 3 if "runtime" in done else 2
    regression = any(test_count(c) and not c.get("observations") for c in current(state))
    if (
        state.converged
        and regression
        and not concerns(state)
        and state.verification_plan
        and not missing(state)
        and references_current(state)
        and not state.waived
    ):
        return 5
    return 4


def _evidence_groups(label, refs, checks):
    """Group only completed regression runs with matching scope and counts.

    The individual commands, approval gates and evidence IDs stay independent.
    Legacy records without complete scope data are never inferred from labels.
    """
    groups = {}
    for ref in refs:
        c = checks[ref]
        key = ref
        if (
            label == "Regression tests"
            and all(c.get(k) for k in ("directory_id", "tool", "targets", "tree", "suite_id"))
            and "service" in c
        ):
            key = (
                c["tree"],
                c["directory_id"],
                c["suite_id"],
                c["service"],
                c["tool"],
                tuple(tuple(t) for t in c["targets"]),
                test_count(c),
                _ran_unit(c),
            )
        groups.setdefault(key, []).append(ref)
    return groups.values()


def summary(state, *, show_count=True) -> str:
    score = level(state)
    lines = [
        f"**Verification · Level {score} · {LEVELS[score]}**"
        if score
        else "**Verification · Awaiting review**"
    ]
    checks = cited_checks(state)
    if state.checks and show_count:
        lines.append(f"Checks passed on these files · {len(checks)}/{len(state.checks)}")
    if unverified_request(state) and checks:
        lines.append(
            "The checks passed locally. The reviewer could not verify the requested outcome."
            if state.checks_ok()
            else "The requested outcome remains unverified."
        )
    if gap := test_request_gap(state):
        lines.append(gap)
    if gaps := missing(state):
        lines.append("Verification incomplete · " + ", ".join(LABELS[g] for g in gaps))
    rows = list(evidence_rows(state))
    if rows:
        lines.extend(["", "| Verification | Evidence |", "|---|---|"])
    for label, refs in rows:
        details = []
        for group in _evidence_groups(label, refs, checks):
            ref = group[0]
            check = checks[ref]
            goals = check.get("observations", [])
            # A browser run can also establish runtime and workflow coverage.
            # Show the count once on its most specific row.
            primary = (
                "browser" if "browser" in goals else "functional" if "functional" in goals else None
            )
            count = test_count(check) if not primary or label == LABELS[primary] else 0
            if count:
                # Django's "Ran N tests" can include skips. Report the run count.
                ran = _ran_unit(check)
                unit = f"test{'s' if count != 1 else ''} run" if ran else "passed"
                if len(group) > 1:
                    details.append(
                        f"{' + '.join(group)} ({count} {unit} · same suite, {len(group)} runs)"
                    )
                else:
                    details.append(f"{ref} ({count} {unit})")
            else:
                details.append(ref)
        if unverified_request(state) and label == LABELS["functional"]:
            label = "Application smoke or browser workflow (separate from the request)"
        result = "passed" if refs else "not verified"
        lines.append(f"| {label} — {result} | {', '.join(details) or '—'} |")
    if rows:
        lines.append("")
    parked = len(state.by_status("parked"))
    if parked:
        lines.append(f"{parked} non-blocking finding{'s' if parked != 1 else ''} parked")
    if invalidated(state):
        lines.append("**Evidence invalidated. Rerun the affected checks on the final files.**")
    for f in concerns(state):
        lines.append("- **Evidence warning** · " + impact_text(f))
    if state.requirements:
        if lines[-1]:
            lines.append("")
        total = [r for r in state.requirements if r["status"] != "withdrawn"]
        met = sum(r["status"] == "met" for r in total)
        lines.append(
            f"Requirements met · {met}/{len(total)} · "
            + ("references checked" if references_current(state) else "reviewer assessment")
        )
    return "\n".join(lines).rstrip()


def compact_earlier_writes(messages):
    """Keep paths and tool pairs, dropping large successful write bodies from prior passes."""
    from polyglot_ai.core.ai import tool_results

    boundary = next(
        (
            i
            for i in range(len(messages) - 1, -1, -1)
            if messages[i].get("role") == "user"
            and messages[i].get("origin") == "app"
            and str(messages[i].get("content")).startswith("[Polyglot AI · review loop]")
        ),
        0,
    )
    if not boundary:
        return messages, 0
    result = list(messages)
    outcomes = {}
    count = 0
    for i in range(boundary - 1, -1, -1):
        message = messages[i]
        if message.get("role") == "tool":
            outcomes[message.get("tool_call_id")] = message.get("content")
            continue
        calls = message.get("tool_calls") or []
        updated = list(calls)
        for j, call in enumerate(calls):
            function = call.get("function") or {}
            raw = function.get("arguments")
            output = outcomes.get(call.get("id"))
            if (
                function.get("name") != "file_write"
                or not call.get("id")
                or not isinstance(raw, str)
                or len(raw) < 4000
                or not isinstance(output, str)
                or not output
                or tool_results.failed(output)
            ):
                continue
            try:
                args = json.loads(raw)
            except ValueError:
                continue
            if (
                not isinstance(args, dict)
                or not isinstance(args.get("content"), str)
                or len(args["content"]) < 4000
            ):
                continue
            args["content"] = (
                "[Earlier successful write omitted. Read the current file before editing.]"
            )
            updated[j] = dict(
                call, function=dict(function, arguments=json.dumps(args, ensure_ascii=False))
            )
            count += 1
        outcomes.clear()
        if updated != calls:
            result[i] = dict(message, tool_calls=updated)
    return result, count


def compact_history(messages, system=""):
    """Trim only older, redundant tool payloads in a copy for this request."""
    result = list(messages)
    functions = {
        call["id"]: call.get("function") or {}
        for msg in messages
        if msg.get("role") == "assistant"
        for call in msg.get("tool_calls") or []
        if isinstance(call, dict) and call.get("id")
    }
    # Reuse only an actual surviving result from this fitted request. Never
    # cache a path across requests: edits, redaction and permissions can change.
    from polyglot_ai.core.ai import tool_results

    reads = {}
    source_indices = set()
    pending = {}
    for index, message in enumerate(messages):
        if message.get("role") == "assistant":
            pending = {
                call.get("id"): call.get("function") or {}
                for call in message.get("tool_calls") or []
                if call.get("id")
            }
        if message.get("role") != "tool":
            continue
        fn = pending.pop(message.get("tool_call_id"), {})
        if fn.get("name") != "file_read":
            continue
        args = fn.get("arguments")
        try:
            args = json.loads(args) if isinstance(args, str) else args
            if not isinstance(args, dict) or not args.get("path"):
                continue
            key = json.dumps(args, sort_keys=True)
        except (TypeError, ValueError):
            continue
        text = message.get("content")
        if not isinstance(text, str) or len(text) < 256 or tool_results.failed(text):
            reads.pop(key, None)
            continue
        source_indices.add(index)
        if reads.get(key) == text:
            result[index] = dict(
                message,
                content=tool_results.OmittedRead(
                    "[Identical to the earlier file_read for this path and range in this request.]"
                ),
            )
        else:
            reads[key] = text

    # Compact in batches. Appending a tool exchange between boundaries
    # leaves the previous request's prefix byte-for-byte intact.
    cutoff = max(0, len(messages) - 4)
    if cutoff >= 8:
        cutoff -= cutoff % 8
    seen = set()
    for index in range(min(len(messages), cutoff + 4) - 1, -1, -1):
        message = messages[index]
        text = message.get("content")
        if message.get("role") != "tool" or not isinstance(text, str):
            continue
        name = functions.get(message.get("tool_call_id"), {}).get("name")
        # Repeated source excerpts are often shorter than full tool logs.
        if len(text) < (480 if name == "file_read" else 1200):
            continue
        if index in source_indices:
            if index < cutoff and system and text in system and result[index] is message:
                result[index] = dict(
                    message, content="[Identical content included in project context.]"
                )
            continue
        if index < cutoff:
            if name == "file_read" and system and text in system:
                result[index] = dict(
                    message, content="[Identical content included in project context.]"
                )
            elif text in seen:
                result[index] = dict(
                    message, content="[Identical result repeated later in this conversation.]"
                )
            elif (
                name == "shell_exec"
                and not re.search(r"\[exit code: -?[1-9]\d*\]\s*$", text)
                and len(text) > 6000
                and re.search(r"(?m)^(?:#\d+ |Step \d+/\d+ : |\[\+\] Building )", text)
            ):
                result[index] = dict(
                    message,
                    content=text[:1000] + "\n[Earlier build log shortened]\n" + text[-3000:],
                )
            elif (
                name == "shell_exec"
                and len(text) > 10000
                and re.search(r"\b(?:[1-9]\d* passed|Ran [1-9]\d* tests?)\b", text[-1000:])
                and not re.search(r"\[exit code: -?[1-9]\d*\]\s*$", text)
                and not re.search(r"(?im)\b(?:error|failed|failure|warning|traceback)\b", text)
            ):
                result[index] = dict(
                    message,
                    content=text[:1500]
                    + "\n[Earlier successful command output shortened]\n"
                    + text[-2500:],
                )
        seen.add(text)
    return result


def efficiency(state):
    lines = ["**Context efficiency**"]
    for role in ("Builder", "Reviewer"):
        rows = [
            u
            for u in state.usage
            if (u.get("phase", "").startswith(("review", "audit", "security")))
            == (role == "Reviewer")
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
        planned = [row for row in rows if row.get("input_limit")]
        if planned:
            latest = planned[-1]
            retries = sum(row.get("context_retries", 0) for row in planned)
            lines.append(
                f"Latest input estimate · {latest.get('estimated_input', 0):,} of {latest['input_limit']:,} tokens"
                + (
                    " · 1 automatic context retry"
                    if retries == 1
                    else f" · {retries} automatic context retries"
                    if retries
                    else ""
                )
            )
        measured = [u["in"] for u in rows if u.get("in")]
        if len(measured) > 1:
            lines.append(
                f"Average reported input · {sum(measured) / len(measured):,.0f} tokens per request"
            )
        known = [u for u in rows if "cached" in u]
        if known:
            cached = sum(u["cached"] for u in known)
            uncached = sum(u["in"] for u in known) - cached
            lines.append(
                f"Cache data for {len(known)}/{len(rows)} requests · {cached:,} cached · {uncached:,} uncached input tokens"
            )
            if cached + uncached:
                lines[-1] += f" · {cached / (cached + uncached):.1%} of reported input cached"
        else:
            lines.append("Cache usage unavailable")
        saved = [u["saved_tokens"] for u in rows if "saved_tokens" in u]
        if saved:
            lines.append(
                f"Estimated input removed by compaction · {sum(saved):,} tokens across {len(saved)} request{'s' if len(saved) != 1 else ''}"
            )
    if any(u.get("request") for u in state.usage):
        lines.append(
            f"Requests with compacted history · {sum(bool(u.get('compacted')) for u in state.usage)}"
        )
        lines.append(f"Repeated file reads · {state.repeated_reads}")
        if state.identical_reads or state.changed_reads:
            lines.append(
                f"Compared read results · {state.identical_reads} identical · {state.changed_reads} changed"
            )

    return "\n\n".join(lines) if len(lines) > 1 else "Request metrics unavailable."


def compact_request(request, system=""):
    """Work on the already fitted history so a duplicate always has a surviving copy."""
    from dataclasses import replace
    from polyglot_ai.core.ai.context_budget import estimate

    shortened = compact_history(request.messages, system)
    changed = sum(a is not b for a, b in zip(request.messages, shortened))
    if not changed:
        return request
    saved = max(0, estimate(request.messages) - estimate(shortened))
    return replace(
        request,
        messages=shortened,
        trimmed=request.trimmed + changed,
        saved_tokens=request.saved_tokens + saved,
        estimated=max(0, request.estimated - saved),
    )


def request_metrics(request, usage):
    result = {"request": True, "compacted": bool(request.trimmed or request.omitted)}
    result["saved_tokens"] = request.saved_tokens
    usage = usage or {}
    cached = usage.get("cached_tokens")
    if type(cached) is int and 0 <= cached <= (usage.get("prompt_tokens") or 0):
        result["cached"] = cached
    return result
