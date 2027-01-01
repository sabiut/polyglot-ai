"""Shared check recognition, execution evidence and rerun coverage for plans and review loops."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
import shlex

from polyglot_ai.core.ai import tool_results
from polyglot_ai.core.sandbox import env_command
from . import loop_verification as verification
from . import npm_settings
from . import verification_adapters as adapters


def _scope_hash(parts: list) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


_DEFAULT_COMPOSE_CONFIG = _scope_hash(["config", []])
# Older checkpoints hashed a missing project name as [null]. Recognize
# that value for diagnostics, never as proof that two launches agree.
UNKNOWN_PROJECT = _scope_hash([None])


def _same_project(new, old):
    """Host checks may move to a local service. A bound stack may not change."""
    if UNKNOWN_PROJECT in (new.get("compose_project"), old.get("compose_project")):
        return False
    return not old.get("compose_project") or old["compose_project"] == new.get("compose_project")


def _covers(new: dict, old: dict) -> bool:
    """Whether a later pass verifies every target of an earlier check."""
    if not _same_project(new, old) or not old.get("targets") or not new.get("targets"):
        # Old sessions have only a truncated, redacted command label. Only
        # the exact identity match in combine_checks is safe for them.
        return False
    if not all(old.get(k) for k in ("directory_id", "tool", "kind")):
        return False
    if any(new.get(k) != old.get(k) for k in ("directory_id", "service", "kind")):
        return False
    if new.get("tool") != old["tool"]:
        return False
    if old["targets"] == [[_DEFAULT_COMPOSE_CONFIG]]:
        return True
    return covers_targets(new["targets"], old["targets"])


def covers_targets(actual, required):
    """A parent directory covers a child. Opaque argument lists require equality."""
    roots = {chain[-1] for chain in actual if chain}
    return all(roots.intersection(chain) for chain in required)


def _failure_outstanding(check: dict) -> bool:
    """Read the durable flag, falling back to history only for older records."""
    if "pending_failure" in check:
        return bool(check["pending_failure"])
    attempts = check.get("attempts", [])
    for outcome in reversed(attempts):
        if outcome == "passed":
            return False
        if outcome in ("failed", "invalidated"):
            return True
    # A full legacy buffer of inconclusive results may have lost a failure.
    return len(attempts) >= 32


def _replaces(new: dict, old: dict) -> bool:
    """Whether a later pass settles ``old``, which didn't pass."""
    if old.get("invalidated") or old.get("failed_goals") or not _same_project(new, old):
        return False
    if old.get("runner_missing") or old.get("sandbox_blocked"):
        if old.get("kind") == "test":
            if expected := old.get("pending_exact_scope"):
                # A browser or smoke command has no suite coverage. Only
                # proven execution of that command can settle its obligation.
                actual = new.get("exact_scope")
                return matches_exact_command(actual, expected) and _location_matches(
                    actual, expected, directory=expected["directory"]
                )
            return equivalent_test(new.get("test_scope"), old.get("test_scope"))
        return bool(old.get("kind")) and new.get("kind") == old["kind"]
    if old.get("kind") != "test" and _covers(new, old):
        return True
    # An optional script that showed no sign of running has not failed. The
    # same script, in the same place, with proof that it ran settles it.
    # A real failure never takes this path and still needs its exact rerun.
    if (
        not old.get("summary_missing")
        or old.get("exit") != 0
        or _failure_outstanding(old)
        or not old.get("script_id")
        or any(new.get(k) != old.get(k) for k in ("directory_id", "service", "kind"))
    ):
        return False
    if new.get("script_id") == old["script_id"]:
        return True
    # Once an unreadable config is repaired, allow an exact rerun with
    # no implicit selection. Never drop a known workspace or a real failure.
    original = old.get("command_identity")
    return bool(
        original
        and new.get("identity") == original
        and old.get("identity") == _scope_hash([original, [npm_settings.UNKNOWN_SELECTION]])
    )


def _attempt_trees(item):
    attempts = item.get("attempts", [])
    trees = item.get("attempt_trees", [])
    return trees if len(trees) == len(attempts) else [""] * len(attempts)


def pending_goals(required, successful, failed_goals, passed_goals):
    """One successful execution must prove every outstanding assertion together."""
    required = set(required)
    if successful and not failed_goals and required.issubset(passed_goals):
        return []
    return sorted(required.union(failed_goals))


def _proves_goals(previous, check):
    return check.get("passed") and not pending_goals(
        previous.get("failed_goals", ()),
        True,
        check.get("failed_goals", ()),
        check.get("passed_goals", ()),
    )


def _reconcile_goals(previous, check):
    """Only one successful rerun proving every failed assertion discharges them."""
    if _proves_goals(previous, check):
        return check
    required = set(previous["failed_goals"])
    required.update(check.get("failed_goals", ()))
    check = dict(check, failed_goals=sorted(required))
    if check.get("passed"):
        check.update(
            passed=False,
            summary_missing=True,
            test_result=adapters.Result.INCOMPLETE.value,
            observations=[],
        )
        check.pop("exact_scope", None)
    return check


def combine_checks(checks: list[dict]) -> list[dict]:
    """Keep the latest results and require exact reruns for real test failures."""
    latest = {}
    for check in checks:
        key = verification.check_key(check)
        # An older checkpoint has no resolved stack. Upgrade its identical
        # command once, without ever replacing an already bound project.
        legacy = (key[0], "")
        if key[1] and legacy in latest and key not in latest:
            latest[key] = latest.pop(legacy)
        previous = latest.get(key)
        if previous and not previous.get("passed") and key[1] == UNKNOWN_PROJECT:
            # A positive result on an unidentified stack cannot settle this
            # failure, even when the command text and service are identical.
            if check.get("passed") or check.get("unconfirmed_pass"):
                continue
        if previous and previous.get("unconfirmed_pass"):
            # A marker holds no result of its own.
            latest.pop(key)
            previous = None
        if previous and not previous.get("passed") and check.get("passed"):
            if previous.get("pending_exact_scope") and not check.get("exact_scope"):
                # Preserve the missing runner's eligibility for a local fallback.
                continue
            if check.get("unproven_exact") and not previous.get("invalidated"):
                # A custom harness can exit successfully without reporting
                # results. After a failure it must demonstrate the workflow.
                # Keep this attempt in the history as incomplete.
                check = dict(
                    check,
                    passed=False,
                    summary_missing=True,
                    test_result=adapters.Result.INCOMPLETE.value,
                )
        if check.get("unconfirmed_pass"):
            # The same command, in the same place, now passes. That is as much
            # as its earlier failure ever showed, so it settles that failure
            # and nothing else: no pass is recorded and no evidence is earned.
            if previous is None or (
                previous.get("unresolved_runner")
                and not previous.get("invalidated")
                and not previous.get("failed_goals")
            ):
                latest.pop(key, None)
                latest[key] = check
            continue
        original = (check.get("original_identity"), key[1])
        pending = latest.get(original)
        if (
            pending
            and pending.get("unresolved_runner")
            and _same_project(check, pending)
            and not pending.get("invalidated")
            and not pending.get("passed")
            and _proves_goals(pending, check)
            and pending.get("kind") == check.get("kind")
        ):
            latest.pop(original)
            if previous is None:
                previous = pending
                if "check_id" in pending:
                    check = dict(check, check_id=pending["check_id"])
            else:
                # A previously known runner can also have its own history.
                check = dict(
                    check,
                    attempt_trees=[
                        *_attempt_trees(pending),
                        pending.get("tree") or "",
                        *_attempt_trees(check),
                    ],
                    attempts=[
                        *pending.get("attempts", []),
                        "incomplete" if pending.get("empty_suite") else "failed",
                        *check.get("attempts", []),
                    ],
                )
        if (
            (check.get("runner_missing") or check.get("sandbox_blocked"))
            and previous
            and not (
                previous.get("runner_missing")
                or previous.get("sandbox_blocked")
                or previous.get("passed")
            )
        ):
            # A retry that never started cannot erase a real test failure.
            continue
        if previous and previous.get("failed_goals"):
            check = _reconcile_goals(previous, check)
        if previous and (previous.get("invalidated") or previous.get("reverified")):
            # Only an exact rerun proving the affected assertions can restore credit.
            goals = previous.get("observations", [])
            kept = {k: previous[k] for k in ("require_count", "known_checks") if k in previous}
            check = dict(check, **kept)
            unproven = [goal for goal in goals if goal not in check.get("observations", [])]
            uncounted = bool(check.get("require_count") and not verification.test_count(check))
            if not check.get("passed") or unproven or uncounted:
                ran = bool(check.get("passed"))
                check = dict(
                    check,
                    passed=False,
                    invalidated=True,
                    observations=goals,
                    unproven=unproven if ran else [],
                    uncounted=ran and uncounted,
                )
            else:
                check = dict(check, reverified=True)
        if previous:
            outcome = (
                "not started"
                if previous.get("runner_missing") or previous.get("sandbox_blocked")
                else "invalidated"
                if previous.get("invalidated")
                else "truncated"
                if previous.get("summary_missing") and previous.get("output_truncated")
                else "incomplete"
                if previous.get("changed_files")
                or previous.get("empty_suite")
                or previous.get("summary_missing")
                else "passed"
                if previous.get("passed")
                else "failed"
            )
            history = [*previous.get("attempts", []), outcome, *check.get("attempts", [])]

            # Carry the exact command's obligation across inconclusive runs,
            # independently of how many attempts the report can display.
            if check.get("script_id") and not check.get("passed"):
                pending_failure = outcome in ("failed", "invalidated") or (
                    outcome != "passed" and _failure_outstanding(previous)
                )
                check = dict(check, pending_failure=pending_failure or _failure_outstanding(check))

            # Failures also need a snapshot to distinguish fixes from flaky reruns.
            trees = [*_attempt_trees(previous), previous.get("tree") or "", *_attempt_trees(check)]
            check = dict(check, attempts=history[-32:], attempt_trees=trees[-32:])
        latest.pop(key, None)
        latest[key] = check
    passes = []
    kept = []
    for check in reversed(list(latest.values())):
        if check.get("passed"):
            passes.append(check)
        elif not check.get("changed_files") and any(_replaces(new, check) for new in passes):
            continue
        kept.append(check)
    return kept[::-1]


def settle_checks(checks: list[dict], tree: str) -> list[dict]:
    """Drop earlier passes only when covered on the final snapshot."""
    checks = [
        dict(c, passed=False, invalidated=True)
        if c.get("reverified") and c.get("tree") != tree
        else c
        for c in checks
    ]
    current = [c for c in checks if c.get("passed") and c.get("tree") == tree]
    return [
        c
        for c in checks
        if not (
            c.get("earlier")
            and c.get("passed")
            and c.get("tree") != tree
            and any(_covers(new, c) for new in current)
        )
    ]


#: Options of ``docker compose``, ``exec`` and ``run`` that take a value.
_CONTAINER_VALUE_OPTIONS = frozenset(
    {
        "-f",
        "--file",
        "-p",
        "--project-name",
        "--project-directory",
        "--env-file",
        "--profile",
        "-e",
        "--env",
        "-u",
        "--user",
        "-w",
        "--workdir",
        "--index",
        "--name",
        "-v",
        "--volume",
        "--network",
        "--platform",
    }
)
#: The ones that don't. Anything else (``-d``, ``--entrypoint``) and the
#: command is not read as a check.
_CONTAINER_FLAGS = frozenset(
    {
        "-T",
        "--no-TTY",
        "--no-tty",
        "--rm",
        "-i",
        "-t",
        "-it",
        "--interactive",
        "--tty",
        "--no-deps",
        "--build",
        "--quiet-pull",
    }
)
_CONTAINER_TOOLS = frozenset({"docker", "podman", "docker-compose", "podman-compose"})


def _past_options(words: list[str], at: int, *, execution: bool = False, launch=None) -> int | None:
    """The index after the options at ``at``; None if one isn't known."""
    while at < len(words) and words[at].startswith("-"):
        option, sep, value = words[at].partition("=")
        at += 1
        if option in _CONTAINER_FLAGS and not sep:
            continue
        if option not in _CONTAINER_VALUE_OPTIONS:
            return None
        if not sep:
            if at == len(words):
                return None
            value = words[at]
            at += 1
        if launch is not None and execution and option in ("-v", "--volume"):
            launch["volume_override"] = True
        if launch is not None and option in ("-w", "--workdir"):
            launch["cwd"] = str(PurePosixPath(value))
        if option in ("-e", "--env") and _steers_check(value):
            return None
        # A run-time env file can supply arbitrary flags. Compose's global
        # --env-file is a separate option used for config interpolation.
        if execution and option == "--env-file":
            return None
    return at


def _container_command(argv: list[str], *, launch=None, environment=None) -> tuple[str, list[str]]:
    """``(subcommand, what it runs)`` for a docker or compose command.

    ``("exec", ["python", "manage.py", "test"])`` for ``docker compose
    exec -T backend python manage.py test``; ``("config", [])`` for
    ``docker compose config``; ``("", [])`` when it can't be read.
    """
    from pathlib import PurePosixPath

    if not argv or PurePosixPath(argv[0]).name not in _CONTAINER_TOOLS:
        return "", []
    compose = PurePosixPath(argv[0]).name.endswith("-compose")
    words = argv[1:]
    at = _past_options(words, 0)
    if at is not None and not compose and at < len(words) and words[at] == "compose":
        compose, at = True, _past_options(words, at + 1)
    if at is None or at >= len(words):
        return "", []
    sub = words[at]
    if sub == "build" or (compose and sub in ("config", "ps")):
        return sub, words[at + 1 :]
    if sub not in ("exec", "run"):
        return "", []
    if launch is not None:
        launch["project"] = _scope_hash(argv[: at + 1])
        if compose:
            # Include even the default binding so an old fingerprint that
            # discarded env assignments cannot match a new default project.
            launch["compose_env"] = _scope_hash(sorted((environment or {}).items()))
        elif environment:
            # A direct Docker or Podman launch can also select a remote host.
            launch["engine_env"] = _scope_hash(sorted(environment.items()))
    at = _past_options(words, at + 1, execution=True, launch=launch)
    # The service (or container, or image), then the command it runs.
    if at is None or at + 1 >= len(words):
        return "", []
    return sub, words[at + 1 :]


#: Linters and test runners Agent mode still asks about before running,
#: but whose result says something about the project.
_CHECK_TOOLS = frozenset(
    {
        "yamllint",
        "shellcheck",
        "ansible-lint",
        "hadolint",
        "actionlint",
        "tflint",
        "stylelint",
        "markdownlint",
        "bats",
    }
)
_CHECK_SUBCOMMANDS = {
    "helm": "lint",
    "terraform": "validate",
    "tofu": "validate",
    "golangci-lint": "run",
}
#: What runs a tool from the project's own environment (``uv run pytest``).
_ENVIRONMENT_RUNNERS = {
    "uv": "run",
    "poetry": "run",
    "pipenv": "run",
    "bundle": "exec",
    "pnpm": "exec",
}
_SHELLS = frozenset({"sh", "bash"})
#: A script counts by its name, so every word of it has to say what it does:
#: ``ci/lint.sh`` and ``run-unit-tests.sh``, never ``test-and-deploy.sh``.
_CHECK_WORDS = frozenset({"lint", "test", "tests", "check", "checks", "typecheck"})
_PLAIN_WORDS = frozenset({"run", "all", "unit", "integration", "e2e", "ci", "code", "type"})
#: Variables that change which program runs or what a check covers.
_STEERING_VARIABLE = re.compile(
    r"\w*(?:PATH|OPTIONS|OPTS|FLAGS)|ENV|BASH_ENV|LD_\w+|npm_config_\w+", re.IGNORECASE
)


def _steers_check(assignment: str) -> bool:
    # Container --env NAME also imports a value from the host.
    name = assignment.partition("=")[0]
    return not re.fullmatch(r"[A-Za-z_]\w*", name) or bool(_STEERING_VARIABLE.fullmatch(name))


def _without_variables(argv: list[str], *, on_environment=None) -> list[str] | None:
    """``argv`` after ``env`` and ``NAME=value``; None if one of them steers the check."""
    return env_command(argv, reject_assignment=_steers_check, on_environment=on_environment) or None


def _relative_folder(directory, path):
    """Resolve a project-relative selector without consulting the live checkout."""
    if not path or path.startswith(("/", "~")) or "\\" in path or ":" in path:
        return None
    folder = posixpath.normpath(posixpath.join(directory or ".", path))
    return None if folder == ".." or folder.startswith("../") else folder


@dataclass(frozen=True)
class LocalExecution:
    """Separate the launch cwd from the package selected by npm's own options."""

    argv: tuple[str, ...] = ()
    directory: str | None = None
    package: str | None = None
    npm: npm_settings.Invocation | None = None


def local_execution(command, directory="."):
    """Resolve local dependencies and settings without changing the command fingerprint."""
    try:
        words = shlex.split(command)
    except ValueError:
        return LocalExecution()  # Incomplete input while typing.
    changes = []
    argv = env_command(
        words,
        reject_assignment=lambda word: not re.fullmatch(r"[A-Za-z_]\w*", word.partition("=")[0]),
        on_directory=changes.append,
    )
    if not argv:
        return LocalExecution()
    for change in changes:
        directory = _relative_folder(directory, change)
        if directory is None:
            return LocalExecution(tuple(argv))
    package = directory
    invocation = None
    if argv[0] == "npm":
        owned = argv[1 : argv.index("--")] if "--" in argv else argv[1:]
        invocation = npm_settings.parse(owned)
        if "prefix" in invocation.options:
            package = (
                None
                if invocation.uncertain
                else _relative_folder(directory, invocation.options["prefix"])
            )
    return LocalExecution(tuple(argv), directory, package, invocation)


def _is_check_script(path: str) -> bool:
    """Whether ``path`` is one of the project's own scripts, named only for checking."""
    from pathlib import PurePosixPath

    script = PurePosixPath(path)
    if script.is_absolute() or path.startswith("~") or ".." in script.parts:
        return False
    if script.suffix not in ("", ".sh", ".bash"):
        return False
    words = set(re.split(r"[-_.]", script.stem.lower()))
    return bool(words & _CHECK_WORDS) and words <= _CHECK_WORDS | _PLAIN_WORDS


def _is_project_check(argv: list[str]) -> bool:
    """The checks Agent mode asks about first: other linters, and the project's scripts."""
    from pathlib import PurePosixPath

    from polyglot_ai.core.ai.tools.agent_policy import _points_outside_project

    if any(_points_outside_project(word) for word in argv):
        return False
    base, rest = PurePosixPath(argv[0]).name, argv[1:]
    if base == "ansible-lint" and any(word in {"-L", "-T", "-P"} for word in rest):
        return False
    if base in _CHECK_TOOLS:
        return bool(rest) or base in ("actionlint", "ansible-lint", "tflint")
    if base in _CHECK_SUBCOMMANDS:
        return rest[:1] == [_CHECK_SUBCOMMANDS[base]]
    if base == "ansible-playbook":
        return "--syntax-check" in rest
    if re.fullmatch(r"python[\d.]*", base):
        return len(rest) >= 3 and rest[:2] == ["-m", "yamllint"]
    if base in _SHELLS:
        # ``bash -n x.sh`` only parses it; any other option can change what runs.
        if rest[:1] == ["-n"]:
            return len(rest) >= 2 and not rest[1].startswith("-")
        return bool(rest) and _is_check_script(rest[0])
    # With a folder, so that ``test -f x`` stays the shell's own test.
    return "/" in argv[0] and _is_check_script(argv[0])


def _wrapper_inner(argv):
    """Peel one supported launcher, leaving any nested env for the next pass."""
    base, rest = PurePosixPath(argv[0]).name, argv[1:]
    if base == "npx":
        while rest and rest[0] in ("--no-install", "--yes", "-y", "--no"):
            rest = rest[1:]
        return rest
    if base in _ENVIRONMENT_RUNNERS and rest[:1] == [_ENVIRONMENT_RUNNERS[base]]:
        return rest[1:]
    return None


def _local_health(argv):
    # No arbitrary URLs, credentials, uploads, redirects or non-failing HTTP errors.
    return (
        len(argv) >= 3
        and argv[0] == "curl"
        and bool(
            re.fullmatch(
                r"https?://(?:localhost|127\.0\.0\.1)(?::[0-9]{1,5})?/(?:api/)?(?:health|healthz|ready|readyz)/?",
                argv[-1],
            )
        )
        and all(
            a in {"--fail", "--silent", "--show-error"} or re.fullmatch("-[fsS]+", a)
            for a in argv[1:-1]
        )
        and any(a == "--fail" or (a.startswith("-") and "f" in a) for a in argv[1:-1])
    )


def _runner_argv(command, *, on_environment=None):
    """Only the inner runner owns its flags, including package-script arguments."""
    argv = shlex.split(command)
    while argv:
        if on_environment and re.fullmatch(r"[A-Za-z_]\w*=.*", argv[0], re.S):
            # Bare assignment before the executable. Once the runner is
            # reached, neither its options nor forwarded words are bindings.
            name, _, value = argv[0].partition("=")
            on_environment(name, value)
            argv = argv[1:]
            continue
        plain = env_command(argv, on_environment=on_environment)
        if not plain:
            break
        if plain != argv:
            argv = plain
            continue
        sub, inner = _container_command(argv)
        child = inner if sub in ("run", "exec") else _wrapper_inner(argv)
        if not child:
            break
        argv = child
    return argv


def non_execution(command: str) -> bool:
    return adapters.non_execution(_runner_argv(command))


def npm_config(command: str, root=None, directory=None):
    """Resolve settings against the launched command and its actual project directory."""
    environment = npm_settings.Environment()
    argv = _runner_argv(command, on_environment=environment.bind)
    if not argv or PurePosixPath(argv[0]).name not in ("npm", "pnpm", "bun"):
        return npm_settings.Settings()
    base = Path(root).resolve() if root else None
    folder = None
    local_manifest = PurePosixPath(argv[0]).name in ("bun", "pnpm")
    # A host manifest cannot establish what a wrapped command (in
    # particular a container) will find in its working directory.
    if base and (not local_manifest or argv == shlex.split(command)):
        launch = local_execution(command, directory or ".")
        # Only unwrap local directory changes. A container's working directory
        # is not a path in the host snapshot. npm resolves --prefix once below.
        cwd = launch.directory if launch.argv == tuple(argv) else directory or "."
        folder = (base / cwd).resolve() if cwd else None
        if folder is None or not folder.is_relative_to(base):
            return npm_settings.Settings(require_result=True, unproven_shell=True)
    return adapters.npm_config(argv, folder=folder, root=base, environment=environment)


def requires_summary(command: str, root=None, directory=None) -> bool:
    return npm_config(command, root, directory).needs_proof


def is_check(command: str, *, root=None) -> bool:
    """Whether ``command`` tests, lints, type-checks or builds the project.

    Wider than what Agent mode runs without asking: this decides only
    what counts as a check once it has run. It also reads a check run
    inside a container (``docker compose exec backend pytest``), Django's
    own runner (``python manage.py test``), ``npx`` in front of a known
    tool, and a compose file being validated or built. A project whose
    tools live in its containers could otherwise never show a check, and
    a loop that requires checks could never be approved. For the same
    reason it reads other linters, a tool run from the project's own
    environment (``uv run pytest``) and the project's scripts named only
    for checking (``ci/lint.sh``). It grants nothing: Agent mode still
    asks before running those.
    """
    import shlex
    from pathlib import PurePosixPath

    from polyglot_ai.core.ai.tools.agent_policy import is_verification_command

    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    if not argv:
        return False
    if non_execution(command):
        return False
    plain = _without_variables(argv)
    if plain is None:
        return False
    if plain != argv:
        return is_check(shlex.join(plain))
    sub, inner = _container_command(argv)
    if sub == "ps":
        return inner in (["--format", "json"], ["--format=json"])
    if sub == "config":
        # Only validation and normal rendering count, not service or image listings.
        return inner in (
            [],
            ["-q"],
            ["--quiet"],
            ["--format", "json"],
            ["--format", "yaml"],
            ["--format=json"],
            ["--format=yaml"],
        )
    if sub == "build":
        return not any(
            word.split("=", 1)[0] in {"--print", "--call", "--list-targets", "--outline", "--check"}
            for word in inner
        )
    if inner:
        return is_check(shlex.join(inner))
    if adapters.java_test(argv):
        return True
    if (plain := adapters.without_clean(argv)) is not None:
        # ``mvn clean verify`` checks what ``mvn verify`` checks. This only
        # recognizes the run: approval is still decided on the real command.
        return is_check(shlex.join(plain))
    if root and Path(argv[0]).is_absolute() and adapters.requirement(command, root):
        return True
    if argv[0] in {"tox", "nox"}:
        return len(argv) == 1 or (
            len(argv) == 3
            and argv[1] == ("-e" if argv[0] == "tox" else "-s")
            and bool(
                re.fullmatch(
                    r"(?:py[0-9]{1,3}|tests?|unit|integration|pytest)(?:-[0-9.]+)?", argv[2]
                )
            )
        )
    if argv[0] == "curl":
        return _local_health(argv)
    if adapters.known_python(argv[0]) and argv[1:3] == ["-m", "pytest"]:
        return is_verification_command(shlex.join(["python", *argv[1:]]))
    if verification.php_check(argv) or verification.runner(argv):
        return True
    if script := adapters.package_script(argv):
        if script.unresolved:
            return False
        # Reuse the existing path and option guards for recognized test names.
        # This is evidence classification only. Tool approval sees the real command.
        args = list(script.arguments)
        if argv[0] == "npm":
            # Credit a relative package prefix after dispatch. Keep its path
            # in the existing path guard and its full selector in the scope.
            for index, arg in enumerate(args):
                if arg == "--":
                    break
                if arg.startswith("--prefix="):
                    args[index] = arg.split("=", 1)[1]
        if script.test:
            return is_verification_command(shlex.join([argv[0], "test", *args]))
        if script.name in {"build", "check", "lint", "typecheck", "type-check"}:
            return is_verification_command(shlex.join([argv[0], "run", script.name, *args]))
    if is_verification_command(command):
        return not any(word in {"format", "fmt"} for word in argv) and not any(
            PurePosixPath(word).name in {"black", "isort", "gofmt", "rustfmt", "prettier"}
            for word in argv[:3]
        )
    base, rest = PurePosixPath(argv[0]).name, argv[1:]
    if (
        re.fullmatch(r"python[\d.]*", base)
        and len(rest) >= 2
        and PurePosixPath(rest[0]).name == "manage.py"
    ):
        return rest[1] in ("test", "check")
    if (wrapped := _wrapper_inner(argv)) is not None:
        return bool(wrapped) and (
            (base == "npx" and wrapped[:2] == ["next", "build"]) or is_check(shlex.join(wrapped))
        )
    return _is_project_check(argv)


_TEST_TOOLS = frozenset({"tox", "nox", "pytest", "unittest", "jest", "vitest", "rspec", "bats"})
_TARGET_TOOLS = frozenset({"make", "rake", "mvn", "mvnw", "gradle", "gradlew"})
_SUBCOMMAND_TOOLS = frozenset({"cargo", "go", "dotnet", "composer", "next", "manage.py"})
_SCRIPT_TOOLS = adapters.PACKAGE_MANAGERS


#: Options that change how a container or a tool runs or reports, not what a
#: passing check has shown.
_NEUTRAL_CONTAINER_FLAGS = _CONTAINER_FLAGS - {"--no-deps"}


def _pytest_paths(args):
    """Extract positional evidence without weakening exact selector comparison."""
    paths = []
    tokens = iter(args)
    for arg in tokens:
        if arg in ("-k", "-m"):
            if not next(tokens, None):
                return []
        elif arg.startswith(("-k=", "-m=")):
            continue
        elif arg.startswith(("-", "@")):
            # An unfamiliar option may consume a value or change discovery.
            return []
        else:
            path = PurePosixPath(arg.split("::", 1)[0])
            if path.is_absolute() or ".." in path.parts or len(path.parts) > 64:
                return []
            paths.append(path.parts)
    return paths


def _check_targets(argv: list[str]) -> list[list[str]]:
    """Hash target paths and their ancestors. Unknown syntax matches only itself."""
    base, args = PurePosixPath(argv[0]).name, argv[1:]
    exact = [[_scope_hash(["exact", *argv])]]
    root = ["path"]
    if base == "ruff" and args[:1] == ["check"]:
        args = [a for a in args[1:] if a not in {"--no-cache", "-q", "--quiet"}]
    elif base == "pytest":
        args = adapters.without_neutral_options(base, args)
    elif base == "manage.py" and args[:1] == ["test"]:
        # Labels are dotted names below the project: ``tasks.tests.ApiTests``.
        # Another manage.py is another project.
        root = ["django", argv[0]]
        args = [
            a if a.startswith("-") or "/" in a else a.replace(".", "/") or a
            for a in adapters.without_neutral_options(base, args[1:])
        ]
    elif base == "make" and args in (["test"], ["tests"]):
        args = []
    elif not args or base not in {"mypy", "eslint", "flake8", "yamllint", "pyright"}:
        return exact

    targets = []
    for arg in args or ["."]:
        path = PurePosixPath(arg)
        # An option may narrow the tests/rules, or consume the next argument.
        # Never interpret its value, globs, or a pytest node id as a directory.
        if (
            not arg
            or arg.startswith(("-", "@", "~"))
            or path.is_absolute()
            or ".." in path.parts
            or any(c in arg for c in "*?[]:\\")
            or len(path.parts) > 64
        ):
            return exact
        targets.append([_scope_hash([*root, str(p)]) for p in (*reversed(path.parents), path)])
    return targets


def _suite_id(command):
    """Keep executable paths, environment wrappers and explicit selection arguments.

    Only normalize container launch flags. Coverage matching deliberately uses
    broader equivalences and cannot establish that two runs are the same suite.
    """
    argv = shlex.split(command)
    plain = _without_variables(argv)
    sub, inner = _container_command(plain)
    if sub in ("run", "exec") and inner:
        prefix = argv[: -len(inner)]
        argv = [w for w in prefix if w not in _NEUTRAL_CONTAINER_FLAGS] + inner
    return _scope_hash(argv)


_PROJECT_VARIABLE = re.compile(r"(?:COMPOSE|DOCKER|PODMAN|CONTAINER)_\w*")


class _ComposeEnvironment(dict):
    """Final explicit selectors shared by service lookup and coverage identity."""

    def bind(self, name, value):
        if name is None:
            self.clear()
            self["-i"] = None
        elif _PROJECT_VARIABLE.fullmatch(name):
            self[name] = value


def _describe_check(command: str, *, evidence=None) -> tuple[str, str, str, list[list[str]]]:
    """Tool, kind, execution context and target fingerprints for a recognized check."""
    context = []
    environment = _ComposeEnvironment()
    argv = shlex.split(command)
    while True:
        plain = _without_variables(
            argv, on_environment=environment.bind if evidence is not None else None
        ) or [""]
        if plain != argv:
            context.append(argv[: -len(plain)])
        argv = plain
        launch = {} if evidence is not None else None
        sub, inner = _container_command(argv, launch=launch, environment=environment)
        if sub == "ps":
            return "compose health", "runtime", json.dumps([*context, argv]), [[_scope_hash(argv)]]
        if sub in ("config", "build"):
            # Slice at the parsed subcommand, even if an option value is
            # itself named "config" or "build".
            prefix = argv[: len(argv) - len(inner) - 1]
            env_files = []
            options = []
            it = iter(prefix)
            for token in it:
                key, sep, value = token.partition("=")
                if key in _CONTAINER_VALUE_OPTIONS:
                    value = value if sep else next(it)
                    if key == "--env-file" and sub == "config":
                        env_files.append(value)
                        continue
                    if sub == "config" and key in ("-p", "--project-name"):
                        continue  # names the stack; the files stay the same
                    options.append([key, value])
                else:
                    options.append(token)
            context.append(options)
            if sub == "config":
                # A default config retry may supply a missing env file. Two
                # explicitly different env files are separate validations.
                targets = [[_scope_hash(["config", env_files])]]
                return "container config", "lint/type", json.dumps(context), targets
            return "container build", "build", json.dumps(context), [[_scope_hash(inner)]]
        base, rest = PurePosixPath(argv[0]).name, argv[1:]
        if inner:
            if evidence is not None:
                launch["service"] = argv[-len(inner) - 1]
                evidence["launches"].append(launch)
                # The launch exactly as written, so its boundaries in the
                # command never have to be rebuilt from a filtered copy.
                evidence.setdefault("launch_words", []).append(list(argv[: -len(inner)]))
                # Keep final bindings for manifest resolution, separate from
                # the hashed launch data saved with a check.
                evidence.setdefault("launch_environments", []).append(dict(environment))
                environment.clear()
            # Include every enclosing container, its options, image/service,
            # compose files, project and internal working directory.
            context.append([w for w in argv[: -len(inner)] if w not in _NEUTRAL_CONTAINER_FLAGS])
            argv = inner
        elif (wrapped := _wrapper_inner(argv)) is not None:
            argv = wrapped
        elif re.fullmatch(r"python[\d.]*", base) and rest:
            argv = rest[1:] if rest[0] == "-m" else rest
        elif base in _SHELLS and rest and rest[0] != "-n":
            argv = rest
        else:
            break
    service = json.dumps(context) if context else ""
    if _local_health(argv):
        return "HTTP health", "runtime", service, _check_targets(argv)
    php = verification.php_check(argv)
    if evidence is not None:
        decision = evidence["decision"] = adapters.classify(argv, php)
        if decision.suite is not None:
            # Only coverage uses canonical forms. Exact command and failure
            # identities still refer to the original execution.
            argv = list(decision.suite)
    if php:
        return php, "lint/type" if php == "pint" else "test", service, _check_targets(argv)
    words = [word for word in rest if not word.startswith("-")]
    script = adapters.package_script(argv)
    if base in _SCRIPT_TOOLS:
        what = script.name if script else ""
        if evidence is not None and script and script.test:
            argv = list(script.canonical(argv[0]))
    elif adapters.java_test(argv):
        what = "test"
    elif base in _TARGET_TOOLS:
        what = " ".join(words)
    elif base in _SUBCOMMAND_TOOLS or base in _CHECK_SUBCOMMANDS:
        what = " ".join(words[:1])
    elif base in _TEST_TOOLS or (base == "node" and "--test" in rest):
        what = "test"
    elif _is_check_script(argv[0]) and base not in _CHECK_TOOLS:
        what, base = PurePosixPath(base).stem, argv[0]
    else:
        what = ""
    runs_tests = (
        (script and script.test)
        or re.search(r"test|spec", what)
        or (base in adapters.JAVA_TOOLS and re.search(r"check|verify", what))
    )
    if runs_tests:
        kind = "test"
    elif re.search(r"build|compile", what):
        # Which target was built matters as much as what built it.
        kind, what = "build", " ".join(rest)
    else:
        kind = "lint/type"
    if evidence is not None and kind == "test":
        components = evidence["paths"]
        if base == "pytest":
            # Normalize display-only flags even when selectors require an
            # exact comparison. Never use selector values as path components.
            argv = [
                base,
                *[
                    arg
                    for arg in adapters.without_neutral_options(base, rest)
                    if not re.fullmatch(r"-r[fEsxXwpaAP]+", arg)
                ],
            ]
            for parts in _pytest_paths(argv[1:]):
                components.update(parts)
                evidence.setdefault("target_labels", []).append([_label(c) for c in parts])
        elif base in _SCRIPT_TOOLS:
            components.update(what.split(":")[1:])
            # The runner must identify native Bun separately even when
            # component matching allows a narrower set of test targets.
            if script:
                what = script.key
    return f"{base} {what}".strip(), kind, service, _check_targets(argv)


def _label(value):
    return _scope_hash([value.casefold()])


_ROOT = _scope_hash(["."])
# Shared directory names indicate layout, not the component a service runs.
_LAYOUT_LABELS = frozenset(_label(c) for c in ("tests", "test", "src", "spec", "specs"))


_CONTAINER_VERSION = 3  # Records which Compose project a launch selects.


_RELOCATED = ("directory", "components", "targets", "coverage", "full", "target_names")


def _package_folder_run(command, directory, config):
    """The same npm script as if started inside the folder ``--prefix`` names.

    ``npm --prefix web test`` and ``npm test`` run from ``web`` launch one
    script in one package, so either satisfies a step that names the other.
    Only a single relative prefix on a plain host command is rewritten.
    """
    argv = _runner_argv(command)
    if (config and config.selection) or not argv or argv != shlex.split(command):
        return None
    script = adapters.package_script(argv)
    if PurePosixPath(argv[0]).name != "npm" or not script or not script.arguments:
        return None
    first, rest = script.arguments[0], script.arguments[1:]
    owned = rest[: rest.index("--")] if "--" in rest else rest
    if not first.startswith("--prefix=") or any(
        arg.startswith(("--prefix=", "--workspace", "--include-workspace-root")) for arg in owned
    ):
        return None
    prefix = first.split("=", 1)[1]
    folder = _relative_folder(directory, prefix)
    if folder is None:
        return None
    plain = adapters.PackageScript(script.name, rest).canonical(argv[0])
    return shlex.join(plain), folder


def test_scope(command, directory=".", *, config=None, foreign=False):
    """Only fingerprints leave this parser, including for saved review checks."""
    path = PurePosixPath(directory or ".")
    evidence = {"paths": set(), "launches": []}
    tool, kind, _, targets = _describe_check(command, evidence=evidence)
    if kind != "test" or not evidence["decision"].eligible:
        return None
    decision = evidence["decision"]
    if config and config.usage:
        return None
    command_scope = {}
    if config and config.selection:
        # The unconfigured target answers "did this command run?" only.
        # Full-suite and cross-run coverage always use the effective targets.
        command_scope["command_target"] = _scope_hash(targets)
        argv = _runner_argv(command)
        script = adapters.package_script(argv, config.selection)
        if not script:
            return None
        targets = _check_targets(list(script.canonical(argv[0])))
        decision = adapters.Verification(True, adapters.Coverage.TARGETED)
    launches = evidence["launches"]
    if any("compose_env" in item and item.get("volume_override") for item in launches):
        return None
    launch = launches[-1] if launches else {}
    service = launch.get("service", "")
    cwd = launch.get("cwd", "")
    labels = evidence["paths"] | set(path.parts)
    if service:
        labels.add(service)
    if not launches and (moved := _package_folder_run(command, directory, config)):
        if inner := test_scope(*moved):
            command_scope["relocated"] = {key: inner[key] for key in _RELOCATED}
    return {
        **command_scope,
        "runner": _scope_hash([tool]),
        "directory": _scope_hash([str(path)]),
        "components": sorted(_label(c) for c in labels),
        "targets": targets,
        "coverage": decision.coverage.value,
        "full": decision.coverage == adapters.Coverage.FULL,
        **({"execution": list(decision.requirements)} if decision.requirements else {}),
        **({"container_version": _CONTAINER_VERSION} if launches else {}),
        "container": _scope_hash(launches) if launches else "",
        "service": _label(service) if service else "",
        "workdir": _label(PurePosixPath(cwd).name) if cwd else "",
        **_selected_project(command, evidence, foreign),
        "target_names": sorted(_label(c) for c in evidence["paths"]),
        "target_labels": evidence.get("target_labels", []),
    }


_LAUNCH_ENVIRONMENT = ("-e", "--env", "--env-file")


def _inside_project(path):
    """A relative path that stays in the project folder, as far as its text says."""
    return bool(path) and not (
        path.startswith(("/", "~", "\\"))
        or "$" in path
        or ":" in path
        or ".." in PurePosixPath(path.replace("\\", "/")).parts
    )


def _project_selection(words, files=None):
    """Which of a launch's leading options choose another stack.

    A Compose file or profile inside this project is still this project:
    ``-f ci.yml`` runs the services this repository defines. Such files are
    added to ``files`` so they can be validated against the project on
    disk. A project name, a project directory, a Docker host or context,
    an environment file, or a file outside the folder is somewhere else,
    or not known to be here. An option this reader does not know is
    treated the same way.
    """
    selected = []
    it = iter(words)
    for word in it:
        key, sep, value = word.partition("=")
        if key.startswith("-") and not sep and key in _CONTAINER_VALUE_OPTIONS | {"-H", "-c"}:
            value = next(it, "")
        if key in ("-f", "--file"):
            if files is not None:
                files.append(value)
            if _inside_project(value):
                continue
        if key == "--profile":
            continue
        selected.append([key, value])
    return selected


def _environment_selection(environment, *, cli_files):
    """Classify the final bindings observed by the launch parser.

    Explicit unsets and a reset stay in the launch fingerprint. They do
    not select a foreign project, and neither do the values they removed.
    """
    selected = []
    for name, value in sorted(environment.items()):
        if value is None:
            continue
        if name == "COMPOSE_FILE" and (cli_files or _inside_project(value)):
            continue
        if name == "COMPOSE_PROFILES":
            continue
        selected.append([name, value])
    return selected


def _launch_parts(launch):
    """Separate global options from execution flags, skipping option values."""
    at = _past_options(launch, 1)
    if at is None:
        return None, launch
    before = launch[1:at]
    if launch[at : at + 1] == ["compose"]:
        start = at + 1
        at = _past_options(launch, start)
        if at is None:
            return None, launch
        before += launch[start:at]
    if at >= len(launch) or launch[at] not in ("run", "exec"):
        return None, launch
    options = [w for w in launch[at + 1 : -1] if w not in _NEUTRAL_CONTAINER_FLAGS]
    return before, options


def _launch_selection(command):
    """``(selection, files, explicit project names)``: everything a command says about which stack it runs.

    ``selection`` is every leading option and ``COMPOSE_*`` / ``DOCKER_*``
    assignment, local files included: the identity a retry must keep.
    ``files`` are the effective manifests, or None for an unclear selection.
    """
    from .compose_checks import selected_files

    evidence = {"paths": set(), "launches": []}
    try:
        _describe_check(command, evidence=evidence)
    except ValueError:
        return [], [], []
    launches = evidence.get("launch_words", [])
    if not launches:
        return [], [], []
    files = []
    selection = []
    projects = []
    for launch, environment, details in zip(
        launches, evidence["launch_environments"], evidence["launches"], strict=True
    ):
        before, _ = _launch_parts(launch)
        selection.append((sorted(environment.items()), before if before is not None else launch))
        cli_files = []
        options = _project_selection(before or [], cli_files)
        if "compose_env" in details:
            name = environment.get("COMPOSE_PROJECT_NAME")
            for key, value in options:
                if key in ("-p", "--project-name"):
                    name = value
            projects.append(name)
        effective = selected_files(cli_files, environment)
        # Files from separate container launches never form one Compose stack.
        if effective is None or (files and effective):
            files = None
        elif effective and files is not None:
            files = effective
    return (selection if any(env or opts for env, opts in selection) else []), files, projects


def launch_selection(command):
    selection, files, _ = _launch_selection(command)
    return selection, files


def _stack_binding(command, root, directory):
    """Resolve once per dispatch. Never persist project names or file contents."""
    if not root or not command:
        return False, ""
    from .compose_checks import project_name

    _, files, projects = _launch_selection(command)
    if not projects:
        return False, ""
    selected = project_name(root, directory, files) if files is not None else None
    foreign = files is None or bool(
        files and (not selected or selected != project_name(root, directory))
    )
    if selected is None and files is not None:
        # A service alias can obscure the runner without obscuring the
        # project. Preserve the conservative foreign classification above.
        selected = project_name(root, directory, files, binding_only=True)
    resolved = [name or selected for name in projects]
    if not all(resolved):
        return True, UNKNOWN_PROJECT
    return foreign, _scope_hash(resolved)


def other_stack(command, root, directory):
    """Whether a launch's local Compose files fail validation against the project on disk."""
    return _stack_binding(command, root, directory or ".")[0]


def _command_prefix(words, first):
    """Leave selector-only env wrappers to the launch fingerprint.

    Use the same env parser as discovery. A wrapper or a setting such as
    BASE_URL still belongs to the exact command, including explicit unsets.
    """
    if not first:
        return []
    prefix = words[:first]
    remaining = env_command(
        words[: first + 1],
        reject_assignment=lambda part: not _PROJECT_VARIABLE.fullmatch(part.partition("=")[0]),
    )
    if remaining == [words[first]]:
        return []
    return [
        w for w in prefix if "=" not in w or not _PROJECT_VARIABLE.fullmatch(w.partition("=")[0])
    ]


def _exact_words(command, launches):
    """``(outside, launch, inside, options)`` around a container launch.

    ``launches`` are the launch words the parser recorded, as written.
    Nothing else is dropped: environment bindings and launcher options such
    as ``env BASE_URL=...`` or ``npx --no-install`` change what a browser
    run exercises, so they belong to its identity. Only hashes are kept.
    """
    words = shlex.split(command)
    if not launches:
        # A host run is the same words as the inside of a container run, so
        # "npx playwright test in the web container" can name either.
        return [], [], words, []
    first = last = None
    at = 0
    for launch in launches:
        size = len(launch)
        found = next(
            (i for i in range(at, len(words) - size + 1) if words[i : i + size] == launch), None
        )
        if found is None:
            # Unreadable layout: the whole command is its own identity.
            return [], words, [], [words]
        at = found + size
        first = found if first is None else first
        last = at
    neutral = [w for w in words[first:last] if w not in _NEUTRAL_CONTAINER_FLAGS]
    options = [_launch_parts(item)[1] for item in launches]
    return _command_prefix(words, first), neutral, words[last:], options


def _selected_project(command, evidence, foreign=False):
    """``{"project": digest}`` when a launch selects its own Compose project.

    Use the same per-launch bindings as service lookup and retry identity.
    ``foreign`` marks local files that failed project validation on disk.
    """
    if not evidence["launches"]:
        return {}
    project = []
    for launch, environment in zip(
        evidence["launch_words"], evidence["launch_environments"], strict=True
    ):
        before, _ = _launch_parts(launch)
        if before is None:
            project.append(["unknown", launch])
            continue
        cli_files = []
        options = _project_selection(before, cli_files)
        project.extend(_environment_selection(environment, cli_files=cli_files))
        project.extend(options)
    if foreign:
        project = [*project, ["unvalidated", launch_selection(command)[1]]]
    return {"project": _scope_hash(project)} if project else {}


def exact_scope(command, directory=".", *, foreign=False):
    """Identity and location of a browser or functional run, in test_scope's shape.

    These runs have no coverage fingerprint. This one says which command
    ran, with which environment and launcher options, and where: the host
    folder as well as any container. The shared location rules then apply
    to it too. It is never coverage: ``full`` is always False, and it is
    kept apart from ``test_scope`` so no coverage rule ever reads it.
    """
    try:
        if not is_check(command) or _verification_mode(command) not in ("browser", "functional"):
            return None
        path = PurePosixPath(directory or ".")
        evidence = {"paths": set(), "launches": []}
        tool = _describe_check(command, evidence=evidence)[0]
        outside, launch, inside, options = _exact_words(command, evidence.get("launch_words", []))
    except ValueError:
        return None
    launches = evidence["launches"]
    if bool(launches) != bool(launch):
        return None
    if any("compose_env" in item and item.get("volume_override") for item in launches):
        return None
    last = launches[-1] if launches else {}
    service, cwd = last.get("service", ""), last.get("cwd", "")
    labels = set(path.parts) | ({service} if service else set())
    return {
        "runner": _scope_hash([tool]),
        "directory": _scope_hash([str(path)]),
        "components": sorted(_label(c) for c in labels),
        # Every word of the command, around the launch: a different argument,
        # environment binding or launcher option is a different run. So is a
        # launch that sets the environment itself (``exec -e BASE_URL=...``).
        "targets": [[_scope_hash(["exact", outside, inside, [o for o in options if o]])]],
        "coverage": adapters.Coverage.UNKNOWN.value,
        "full": False,
        **({"container_version": _CONTAINER_VERSION} if launches else {}),
        # The launch as written, without flags that change nothing (-T, --rm).
        "container": _scope_hash([launches, launch]) if launches else "",
        "service": _label(service) if service else "",
        "workdir": _label(PurePosixPath(cwd).name) if cwd else "",
        "target_names": [],
        "target_labels": [],
        # A launch that selects its own Compose project, file or Docker host.
        # A service name alone does not say which stack was exercised.
        **_selected_project(command, evidence, foreign),
    }


def matches_exact_command(actual, required):
    """Compare the complete inner command independently of where it was run."""
    return bool(
        actual
        and required
        and actual["runner"] == required["runner"]
        and actual["targets"] == required["targets"]
    )


def matches_project(actual, required=None, *, bind_project=True):
    """Apply the same project boundary before dispatch and when settling evidence.

    A host check can move to a local service. A different stack is only
    eligible when the original request named that launch. An unplaced,
    standalone result has no previous project to recover.
    """
    for scope in (actual, required):
        if scope and scope["container"] and scope.get("container_version") != _CONTAINER_VERSION:
            return False
    if required and required["container"]:
        return actual["container"] == required["container"]
    return not bind_project or not actual.get("project")


def _location_matches(
    actual,
    required,
    *,
    directory,
    components=frozenset(),
    allow_component_host=False,
    bind_project=True,
):
    """Check the host folder, service and explicit cwd within the selected project."""
    if not matches_project(actual, required, bind_project=bind_project):
        return False
    host = actual["directory"]
    if required and required["container"]:
        return host == required["directory"]

    host_matches = (
        directory is None or host == directory or (allow_component_host and host in components)
    )
    if not actual["container"]:
        return host_matches

    service, cwd = actual["service"], actual["workdir"]
    named_directory = directory not in (None, _ROOT)
    if named_directory:
        if host not in (_ROOT, directory) or service != directory:
            return False
    elif not host_matches:
        return False

    # Never use the folder from which Compose was invoked as evidence of
    # the component tested inside the container.
    if not components.issubset({service, *actual["target_names"]}):
        return False

    # A matching label can explain an explicit cwd even for a named full
    # suite. Otherwise the cwd must agree with every requested target.
    check_cwd = cwd and cwd != directory and cwd not in components
    if not required:
        return not check_cwd
    exact = {chain[-1] for chain in actual["targets"]}
    labels = required.get("target_labels", [])
    for index, chain in enumerate(required["targets"]):
        # Older snapshots only retained the union of all path components.
        names = (
            labels[index]
            if len(labels) == len(required["targets"])
            else (required["target_names"] if len(required["targets"]) == 1 else [])
        )
        if check_cwd and (cwd in _LAYOUT_LABELS or cwd not in names):
            return False
        # A named host directory already matched the service above. Its
        # relative targets need not repeat that name (backend/tests/billing).
        # Without that binding each widened target must identify the service.
        if chain[-1] not in exact:
            if named_directory:
                if cwd and cwd != directory:
                    return False
            elif service in _LAYOUT_LABELS or service not in names:
                return False
    return True


def _scope_views(scope, other):
    """Package relocation applies only when both sides are on the host."""
    yield scope
    if (
        scope
        and not scope["container"]
        and not (other and other["container"])
        and (moved := scope.get("relocated"))
    ):
        yield {**scope, **moved}


def _same_runner(actual, required):
    return actual["runner"] == required["runner"] and adapters.satisfies_execution(actual, required)


def equivalent_test(actual, required):
    """An alternate launch must cover the check that could not start."""
    return bool(
        actual
        and required
        and _same_runner(actual, required)
        and any(
            covers_targets(run["targets"], need["targets"])
            and _location_matches(run, need, directory=need["directory"])
            for run in _scope_views(actual, required)
            for need in _scope_views(required, actual)
        )
    )


def matches_test_scope(
    scope,
    *,
    command=None,
    components=(),
    directory=None,
    full=False,
    inherit_location=False,
    require_container=False,
    retry=False,
):
    if not scope or (require_container and not scope["container"]):
        return False
    required = test_scope(command, directory) if command else None
    if command and (not required or not _same_runner(scope, required)):
        return False
    bind_project = bool(retry or components or directory is not None or require_container)
    # Compare both spellings in either direction. A prefix never moves a
    # host request into a container or widens a package run to the root.
    for need in _scope_views(required, scope):
        relocated = need is not required
        location = None
        if relocated:
            location = need["directory"]
        elif directory is not None or (command and not inherit_location) or full:
            location = _scope_hash([str(PurePosixPath(directory or "."))])
        for run in _scope_views(scope, required):
            if _matches_coverage(
                run,
                need,
                components,
                full,
                inherit_location,
                location,
                allow_component_host=directory is None and not relocated,
                bind_project=bind_project,
            ):
                return True
    return False


def _matches_coverage(
    scope,
    required,
    components,
    full,
    inherit_location,
    location,
    *,
    allow_component_host,
    bind_project,
):
    if full and not scope["full"]:
        return False
    labels = {_label(name) for name in components}
    if not labels.issubset(scope["components"]):
        return False
    # A service or workdir name alone cannot override explicitly selected
    # test paths. Check the union so a run can cover several components.
    if labels and scope["target_names"] and not labels.issubset(scope["target_names"]):
        return False
    # A filtered run with no recognized target cannot establish component
    # coverage from a service name alone. Explicit selectors still match exactly.
    if (
        labels
        and not scope["full"]
        and not scope["target_names"]
        and (not required or required["full"])
    ):
        return False
    if required and not full and scope.get("command_target") == _scope_hash(required["targets"]):
        # A literal npm command may select a workspace via settings. All
        # component, service and working-directory constraints still apply.
        required = dict(required, targets=scope["targets"])
    # Describing the proposed call is stricter than satisfying an earlier
    # request. A broader run doesn't match the announced selector.
    if (
        inherit_location
        and required
        and not required["full"]
        and scope["targets"] != required["targets"]
    ):
        return False

    # A component-only request can be satisfied by an explicit test path.
    # It still has to pass the same service and cwd checks as a full run.
    targeted = labels and required and not required["container"] and required["full"] and not full
    if required and not targeted and not covers_targets(scope["targets"], required["targets"]):
        return False
    return _location_matches(
        scope,
        None if targeted else required,
        directory=location,
        components=labels,
        allow_component_host=allow_component_host,
        bind_project=bind_project,
    )


def _verification_mode(command):
    argv = shlex.split(command)
    while argv:
        argv = _without_variables(argv)
        if not argv:
            return ""
        sub, inner = _container_command(argv)
        if sub == "config":
            return "compose"
        if sub == "ps":
            return "services"
        if sub == "build":
            return ""
        if inner:
            argv = inner
        elif (wrapped := _wrapper_inner(argv)) is not None:
            argv = wrapped
        else:
            return verification.runner(argv)
    return ""


def _short_command(command: str) -> str:
    """Format parsed tokens only. Never split a quoted or escaped value for display."""
    from polyglot_ai.core.security import redact_secrets_in_content

    try:
        words = shlex.split(command)
    except ValueError:
        return "(unreadable command)"
    plain = _without_variables(words)
    if not plain:
        return "(unrecognized command)"
    prefix = words[: len(words) - len(plain)]

    # Keep the short, familiar CI flag. Hide other environment values even
    # when the variable name gives no hint that the value is sensitive.
    def mask(word):
        name, sep, value = word.partition("=")
        if sep and re.fullmatch(r"[A-Za-z_]\w*", name):
            return (
                word
                if name == "CI" and value in {"0", "1", "true", "false"}
                else name + "=[REDACTED]"
            )
        if name in ("--env", "-e") and sep:
            return name + "=[REDACTED]"
        return word

    safe = [mask(word) for word in words]
    if prefix and len(shlex.join(prefix)) > 40:
        label = "env … " + shlex.join(safe[len(prefix) :])
    elif safe != words:
        label = shlex.join(safe)
    else:
        label = command
    return redact_secrets_in_content(label)


def _check_identity(directory, command):
    return hashlib.sha256(json.dumps([directory, command]).encode()).hexdigest()


def restore_pending_exact_scope(check):
    """Upgrade a legacy host check only if its label is the complete original command."""
    if (
        check.get("kind") != "test"
        or check.get("passed")
        or not (check.get("start_error") or check.get("sandbox_blocked"))
        or any(k in check for k in ("pending_exact_scope", "exact_scope", "test_scope"))
        or check.get("unresolved_runner")
    ):
        return
    command = check["command"]
    # Only a project-root command can match. Redaction, clipping or a
    # folder prefix changes the digest. Never infer an old stack selection.
    if check.get("identity") == _check_identity(".", command):
        expected = exact_scope(command)
        if expected and not expected["container"]:
            check["pending_exact_scope"] = expected


def _resolve_check(call, root=None):
    """Return the original command and its verified runner.

    An explicit check with an unresolved Compose service keeps its label
    for failure tracking. An empty runner never authorizes a retry or a pass.
    """
    from polyglot_ai.core.review.compose_checks import default_command, resolve_run

    if not call or call.function_name != "shell_exec":
        return "", ""
    try:
        args = json.loads(call.arguments or "{}")
        command = str(args.get("command") or "")
        words = shlex.split(command)
    except (ValueError, TypeError, AttributeError):
        return "", ""
    environment = _ComposeEnvironment()
    plain = words
    while plain:
        plain = _without_variables(plain, on_environment=environment.bind)
        if not plain or (wrapped := _wrapper_inner(plain)) is None:
            break
        plain = wrapped
    if is_check(command, root=root):
        if plain:
            launch = {}
            sub, inner = _container_command(plain, launch=launch, environment=environment)
            if sub == "run" and inner and "compose_env" in launch:
                # A runtime mount can replace the checkout even for a known
                # runner. Never infer coverage from its service or workdir.
                if launch.get("volume_override"):
                    return command, ""
                if not root:
                    return command, command
                prefix = plain[: -len(inner)]
                resolved = resolve_run(
                    root, args.get("workdir") or ".", prefix, inner, environment=environment
                )
                if not resolved:
                    return command, ""
                if resolved != inner:
                    effective = shlex.join([*words[: -len(inner)], *resolved])
                    return command, effective if is_check(effective) else ""
        return command, command
    if not root or not plain:
        return "", ""
    inner = default_command(root, args.get("workdir") or ".", plain, environment=environment)
    if inner and is_check(shlex.join(inner)):
        effective = shlex.join([*words, *inner])
        if is_check(effective):
            return command, effective
    return "", ""


@dataclass(frozen=True)
class PreparedCheck:
    """Launch-time inputs. Keep raw settings out of persisted check records."""

    command: str
    effective: str
    config: npm_settings.Settings = field(repr=False)
    # The launch's local Compose files are not this project's own stack.
    foreign: bool = False
    compose_project: str = ""

    def identity_fields(self, directory, service, argv):
        """Use the same launch keys for retry preflight and collected evidence."""
        effective = self.effective or self.command
        identity = _check_identity(
            directory, self.command if self.command == effective else [self.command, effective]
        )
        fields = {
            "identity": identity,
            "directory_id": hashlib.sha256(directory.encode()).hexdigest(),
            "service": hashlib.sha256(service.encode()).hexdigest() if service else "",
        }
        if self.compose_project:
            fields["compose_project"] = self.compose_project
        selection = self.config.selection
        if selection:
            fields["command_identity"] = identity
            fields["identity"] = _scope_hash([identity, selection])
        if self.effective and (script := adapters.package_script(argv, selection)):
            fields["script_id"] = _scope_hash(
                [PurePosixPath(argv[0]).name, script.key, *script.arguments]
            )
        return fields


def retry_candidate(prepared, directory, scope):
    """Transient launch metadata only. Never record a proposed call as a pass."""
    command = prepared.effective
    tool, _, service, _ = _describe_check(command)
    candidate = prepared.identity_fields(directory, service, _runner_argv(command))
    candidate["tool"] = hashlib.sha256(tool.encode()).hexdigest()
    candidate["kind"] = "test"
    candidate["exact_scope" if scope.get("exact") else "test_scope"] = scope
    if command != prepared.command and is_check(prepared.command):
        candidate["original_identity"] = _check_identity(directory, prepared.command)
    return candidate


def separate_diagnostic(candidate, pending):
    """A different test invocation in the same execution context."""
    return candidate["identity"] != pending.get("identity") and all(
        candidate.get(k) == pending.get(k)
        for k in ("tool", "directory_id", "service", "compose_project")
    )


def can_retry(candidate, pending):
    """A proposed rerun must be capable of settling the saved check if it passes."""
    return _same_project(candidate, pending) and (
        candidate["identity"] == pending.get("identity")
        or (
            pending.get("unresolved_runner")
            and candidate.get("original_identity") == pending.get("identity")
        )
        or _replaces(candidate, pending)
    )


def prepare_check(call, root=None, *, resolved=None):
    command, effective = resolved if resolved is not None else _resolve_check(call, root)
    config = npm_settings.Settings()
    if command:
        directory = json.loads(call.arguments).get("workdir")
        config = npm_config(effective or command, root, directory)
        foreign, project = _stack_binding(effective or command, root, directory or ".")
        return PreparedCheck(command, effective, config, foreign, project)
    return PreparedCheck(command, effective, config)


def check_command(call, root=None):
    command, effective = _resolve_check(call, root)
    return command if effective else ""


def checks_run(messages, trees=None, root=None, *, resolved=None, settling=False) -> list[dict]:
    from polyglot_ai.core.sandbox import OUTPUT_TRUNCATED
    from polyglot_ai.core.security import redact_secrets_in_content

    calls = {
        call.id: call
        for message in messages
        if message.role == "assistant" and message.tool_calls
        for call in message.tool_calls
    }
    checks = []
    for message in messages:
        if message.role != "tool":
            continue
        call = calls.get(message.tool_call_id)
        prepared = resolved.get(call.id) if call and resolved is not None else None
        if not isinstance(prepared, PreparedCheck):
            # Imported messages and older callers can lack a dispatch snapshot.
            prepared = prepare_check(call, root, resolved=prepared)
        command, effective = prepared.command, prepared.effective
        if not command:
            if (
                call
                and call.function_name
                in (
                    "file_write",
                    "file_patch",
                    "file_delete",
                    "dir_delete",
                    "dir_create",
                    "shell_exec",
                )
                and trees is None
            ):
                for entry in checks:
                    entry["passed"] = False
            continue
        output = message.content if message.content is not None else ""
        outcome = tool_results.command_outcome(output)
        if outcome == "deferred":
            continue  # No execution, so don't replace any earlier evidence.
        unresolved = not effective
        if unresolved:
            # Parse explicit negative evidence even on exit zero. A command
            # that never started cannot supply a test result.
            if outcome not in ("failed", "passed"):
                continue
            effective = command
        code = tool_results.exit_code(output)
        failed = outcome != "passed"
        # Store only redacted labels and fingerprints in the check report.
        # Deduplicate by their full values, never by the shortened display label.
        directory = str(json.loads(call.arguments).get("workdir") or ".")
        label = _short_command(command)
        if len(label) > 200:
            label = label[:119] + "…" + label[-80:]
        if directory != ".":
            label = f"[{redact_secrets_in_content(directory)[:100]}] {label}"
        tool, kind, service, targets = _describe_check(effective)
        mode = _verification_mode(effective)
        facts = verification.runner_results(output, root)
        output = verification.plain_output(output)
        observations = facts.observations(mode) if not failed and not unresolved else []
        # Runner evidence can veto a zero exit, never rescue a failed process.
        passed = not failed
        if mode == "services":
            passed = bool(observations)
        elif mode in ("functional", "browser"):
            kind = "test"
        empty_suite = False
        summary = adapters.Summary()
        argv = _runner_argv(effective)
        details = {}
        config = prepared.config
        if config.selection:
            # Changing the configured workspace cannot discharge a failure
            # or an incomplete attempt for another workspace.
            targets = [[_scope_hash([targets, config.selection])]]
        if kind == "test" or tool == "pint" or config.needs_proof:
            summary = facts.for_command(
                argv,
                tool,
                failed=failed,
                config=config,
                mode=mode,
                compose=mode in ("browser", "functional") and bool(_launch_selection(effective)[2]),
            )
            passed = summary.command_passed
            empty_suite = summary.no_tests
            if (kind == "test" or tool == "pint") and outcome in ("passed", "failed"):
                details["test_result"] = summary.result.value
            if not passed:
                observations = []
            if summary.result == adapters.Result.INCOMPLETE:
                details["summary_missing"] = True
            if tool in ("artisan", "phpunit", "pest", "pint"):
                if summary.count:
                    details["php_tests"] = summary.count
            elif passed and kind == "test":
                details.update(reported_tests=summary.count, tests_run=summary.tests_run)
            if kind == "test":
                if facts.failed_goals and outcome in ("passed", "failed"):
                    details["failed_goals"] = list(facts.failed_goals)
                if passed and facts.passed_goals:
                    details["passed_goals"] = list(facts.passed_goals)
                details["suite_id"] = _suite_id(effective)
                if config.selection:
                    details["suite_id"] = _scope_hash([details["suite_id"], config.selection])
        expanded = command != effective and is_check(command)
        if unresolved:
            if not failed and not empty_suite and summary.result != adapters.Result.FAILED:
                counted = kind != "test" or verification.test_count(
                    {"kind": "test", "passed": True, "output": output, **details}
                )
                if not (settling and passed and counted and (trees is None or call.id in trees)):
                    continue
                # Reported to the caller only to clear this command's own failure.
                passed = False
                observations = []
                details = {"unconfirmed_pass": True}
            details["unresolved_runner"] = True
        elif expanded:
            # Only link an explicit script retry if it demonstrates the
            # requested workflow. A unit suite behind test:e2e is insufficient.
            requested = _verification_mode(command)
            if not requested or requested in observations:
                details["original_identity"] = _check_identity(directory, command)
        if (
            kind == "test"
            and not unresolved
            and (scope := test_scope(effective, directory, config=config, foreign=prepared.foreign))
        ):
            details["test_scope"] = scope
        elif not unresolved and kind == "test" and mode in ("browser", "functional"):
            # Keep an unstarted command's obligation separate from evidence.
            # Actual failures still need an identical rerun.
            exact = exact_scope(command, directory, foreign=prepared.foreign)
            if exact and outcome in ("blocked", "start_error"):
                details["pending_exact_scope"] = exact
            elif exact and passed and _verification_mode(command) in observations:
                details["exact_scope"] = exact
            elif exact and passed:
                # The earlier failure may be in a different turn or saved loop.
                details["unproven_exact"] = True
        if OUTPUT_TRUNCATED in output.splitlines():
            details["output_truncated"] = True
        checks.append(
            {
                **prepared.identity_fields(directory, service, argv),
                "command": label,
                "output": redact_secrets_in_content(output)[-300:].replace("\n", " "),
                "tree": (trees or {}).get(call.id),
                "kind": kind,
                "tool": hashlib.sha256(tool.encode()).hexdigest(),
                "targets": targets,
                "observations": observations,
                **details,
                "empty_suite": empty_suite,
                "exit": code if code is not None else "unknown" if failed else 0,
                "passed": passed and (trees is None or call.id in trees),
                "changed_files": not unresolved
                and not failed
                and trees is not None
                and call.id not in trees,
                "sandbox_blocked": outcome == "blocked",
                "runner_missing": outcome == "start_error",
                "start_error": outcome == "start_error",
            }
        )
    return combine_checks(checks)
