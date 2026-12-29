"""Shared check recognition, execution evidence and rerun coverage for plans and review loops."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import sys

from polyglot_ai.core.ai import tool_results
from polyglot_ai.core.sandbox import env_command
from . import loop_verification as verification


def _scope_hash(parts: list) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


_DEFAULT_COMPOSE_CONFIG = _scope_hash(["config", []])


def _covers(new: dict, old: dict) -> bool:
    """Whether a later pass verifies every target of an earlier check."""
    if not old.get("targets") or not new.get("targets"):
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


def _replaces(new: dict, old: dict) -> bool:
    """Whether a later pass settles ``old``, which didn't pass."""
    if old.get("invalidated"):
        return False
    if old.get("runner_missing") or old.get("sandbox_blocked"):
        if old.get("kind") == "test":
            return equivalent_test(new.get("test_scope"), old.get("test_scope"))
        return bool(old.get("kind")) and new.get("kind") == old["kind"]
    return old.get("kind") != "test" and _covers(new, old)


def _attempt_trees(item):
    attempts = item.get("attempts", [])
    trees = item.get("attempt_trees", [])
    return trees if len(trees) == len(attempts) else [""] * len(attempts)


def combine_checks(checks: list[dict]) -> list[dict]:
    """Keep the latest results and require exact reruns for real test failures."""
    latest: dict[str, dict] = {}
    for check in checks:
        key = check.get("identity") or check["command"]
        previous = latest.get(key)
        if previous and previous.get("unconfirmed_pass"):
            # A marker holds no result of its own.
            latest.pop(key)
            previous = None
        if check.get("unconfirmed_pass"):
            # The same command, in the same place, now passes. That is as much
            # as its earlier failure ever showed, so it settles that failure
            # and nothing else: no pass is recorded and no evidence is earned.
            if previous is None or (
                previous.get("unresolved_runner") and not previous.get("invalidated")
            ):
                latest.pop(key, None)
                latest[key] = check
            continue
        original = check.get("original_identity")
        pending = latest.get(original)
        if (
            pending
            and pending.get("unresolved_runner")
            and not pending.get("invalidated")
            and not pending.get("passed")
            and check.get("passed")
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


# Modes that can exit successfully without exercising the project.
_NON_CHECK_FLAGS = frozenset(
    {
        "--help",
        "--version",
        "--dry-run",
        "--collect-only",
        "--collectonly",
        "--co",
        "-h",
        "-V",
        "-help",
        "-version",
        "--list-files",
        "--list-optional",
        "--list-hosts",
        "--list-tasks",
        "--list-tags",
        "--list-rules",
        "--list-profiles",
        "--list-tests",
        "--listTests",
        "--list",
        "--init",
        "--print-config",
        "--show-config",
        "--showConfig",
        "--show-settings",
        "--show-files",
        "--fixtures",
        "--fixtures-per-test",
        "--markers",
        "--setup-plan",
    }
)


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


def _known_python(executable):
    """Recognize the active interpreter by its installed path, never by basename alone."""
    path = Path(executable)
    return path.is_absolute() and path == Path(sys.executable) and path.is_file()


def pytest_requirement(command, root=None):
    """Fingerprint simple local pytest runs. Never unwrap env, containers or selectors."""
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if not words:
        return None
    exe = words[0]
    if exe == "pytest":
        args = words[1:]
    elif (
        exe in ("python", "python3")
        or (root and _known_python(exe) and not (Path(root) / ".venv").exists())
    ) and words[1:3] == ["-m", "pytest"]:
        args = words[3:]
    else:
        path = Path(exe)
        if not root:
            return None
        folder = Path(root).resolve()
        executable = folder / path
        if (
            executable.parent != folder / ".venv" / "bin"
            or not executable.is_file()
            or not os.access(executable, os.X_OK)
            or executable.parent.is_symlink()
            or (path.name == "pytest" and executable.is_symlink())
        ):
            return None
        if not (folder / ".venv" / "pyvenv.cfg").is_file() or (folder / ".venv").is_symlink():
            return None
        if path.name == "pytest":
            args = words[1:]
        elif path.name in ("python", "python3") and words[1:3] == ["-m", "pytest"]:
            args = words[3:]
        else:
            return None
    args = [arg for arg in args if arg not in {"-q", "--quiet", "-v", "-vv", "-x", "--verbose"}]
    if any(not re.fullmatch(r"[\w.][\w./-]*", a) or ".." in PurePosixPath(a).parts for a in args):
        return None
    return _scope_hash(["pytest", *args])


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
    if any(word.partition("=")[0] in _NON_CHECK_FLAGS for word in argv):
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
    if root and Path(argv[0]).is_absolute() and pytest_requirement(command, root):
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
    if _known_python(argv[0]) and argv[1:3] == ["-m", "pytest"]:
        return is_verification_command(shlex.join(["python", *argv[1:]]))
    if verification.php_check(argv) or verification.runner(argv):
        return True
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
_TARGET_TOOLS = frozenset({"make", "rake", "mvn", "gradle", "gradlew"})
_SUBCOMMAND_TOOLS = frozenset({"cargo", "go", "dotnet", "composer", "next", "manage.py"})
_SCRIPT_TOOLS = frozenset({"npm", "pnpm", "yarn", "bun"})


#: Options that change how a container or a tool runs or reports, not what a
#: passing check has shown.
_NEUTRAL_CONTAINER_FLAGS = _CONTAINER_FLAGS - {"--no-deps"}
_NEUTRAL_TEST_FLAGS = {
    "pytest": frozenset(
        {
            "-q",
            "-v",
            "-vv",
            "--quiet",
            "--verbose",
            "-x",
            "-pno:cacheprovider",
            "--disable-warnings",
            "--disable-pytest-warnings",
        }
    ),
    "manage.py": frozenset({"--noinput", "--no-input", "--keepdb", "--failfast"}),
}
_NEUTRAL_TEST_OPTIONS = {
    "pytest": {"-p": r"no:cacheprovider", "--tb": r"auto|long|short|line|native|no"},
    "manage.py": {"-v": r"[0-3]", "--verbosity": r"[0-3]"},
}


def _without_neutral_options(base: str, args: list[str]) -> list[str]:
    kept, at = [], 0
    options = _NEUTRAL_TEST_OPTIONS[base]
    while at < len(args):
        if args[at] == "--":
            return kept + args[at:]
        option, sep, value = args[at].partition("=")
        if args[at] in _NEUTRAL_TEST_FLAGS[base]:
            at += 1
        elif option in options and sep and re.fullmatch(options[option], value):
            at += 1
        elif (
            option in options
            and not sep
            and at + 1 < len(args)
            and re.fullmatch(options[option], args[at + 1])
        ):
            at += 2
        else:
            kept.append(args[at])
            at += 1
    return kept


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
        args = _without_neutral_options(base, args)
    elif base == "manage.py" and args[:1] == ["test"]:
        # Labels are dotted names below the project: ``tasks.tests.ApiTests``.
        # Another manage.py is another project.
        root = ["django", argv[0]]
        args = [
            a if a.startswith("-") or "/" in a else a.replace(".", "/") or a
            for a in _without_neutral_options(base, args[1:])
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


_COMPOSE_SELECTORS = frozenset(
    {
        "COMPOSE_PROJECT_NAME",
        "COMPOSE_FILE",
        "COMPOSE_PATH_SEPARATOR",
        "COMPOSE_ENV_FILES",
        "COMPOSE_DISABLE_ENV_FILE",
        "COMPOSE_PROFILES",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
    }
)


class _ComposeEnvironment(dict):
    """Final explicit selectors shared by service lookup and coverage identity."""

    def bind(self, name, value):
        if name is None:
            self.clear()
            self["-i"] = None
        elif name in _COMPOSE_SELECTORS:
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
                # An inner process has its own environment.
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
        evidence["full"] = _full_suite(base, rest, php)
        if evidence["full"]:
            # Canonicalize only coverage fingerprints for known unfiltered
            # forms. Keep executable paths, exact checks and failure IDs intact.
            if php:
                argv = argv[: 1 + int(base == "php") + int(php == "artisan")]
            elif base in _SCRIPT_TOOLS:
                argv = [argv[0], "test"]
            elif base in {"jest", "vitest", "unittest"}:
                argv = argv[:1]
    if php:
        return php, "lint/type" if php == "pint" else "test", service, _check_targets(argv)
    words = [word for word in rest if not word.startswith("-")]
    if base in _SCRIPT_TOOLS:
        words = words[1:2] if words[:1] in (["run"], ["run-script"]) else words[:1]
        what = "test" if words == ["t"] else " ".join(words)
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
    runs_tests = re.search(r"test|spec", what) or (
        base in ("mvn", "gradle", "gradlew") and re.search(r"check|verify", what)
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
                    for arg in _without_neutral_options(base, rest)
                    if not re.fullmatch(r"-r[fEsxXwpaAP]+", arg)
                ],
            ]
            for parts in _pytest_paths(argv[1:]):
                components.update(parts)
                evidence.setdefault("target_labels", []).append([_label(c) for c in parts])
        elif base in _SCRIPT_TOOLS:
            components.update(what.split(":")[1:])
    return f"{base} {what}".strip(), kind, service, _check_targets(argv)


def _full_suite(base, args, php):
    """Only recognize unfiltered invocations. Unknown selectors cannot prove breadth."""
    if base == "pytest":
        return all(
            x == "." or re.fullmatch(r"-r[fEsxXwpaAP]+", x)
            for x in _without_neutral_options(base, args)
        )
    if base == "manage.py" and args[:1] == ["test"]:
        return not _without_neutral_options(base, args[1:])
    if php:
        tail = args[1:] if base == "php" else args
        if php == "artisan":
            tail = tail[1:]
        return all(x in {"--no-coverage", "--no-progress", "--parallel", "--compact"} for x in tail)
    if base in _SCRIPT_TOOLS:
        return args in (["test"], ["t"], ["run", "test"], ["run-script", "test"])
    if base in ("make", "rake", "cargo", "mvn", "gradle", "gradlew", "dotnet"):
        return args == ["test"]
    if base == "go":
        return args == ["test", "./..."]
    if base == "node":
        return args == ["--test"]
    if base == "unittest":
        return [x for x in args if x not in ("-q", "-v")] in ([], ["discover"])
    if base == "jest":
        return all(x in {"--runInBand", "--ci"} for x in args)
    if base == "vitest":
        return args in ([], ["run"], ["--run"])
    return base == "rspec" and not args


def _label(value):
    return _scope_hash([value.casefold()])


_ROOT = _scope_hash(["."])
# Shared directory names indicate layout, not the component a service runs.
_LAYOUT_LABELS = frozenset(_label(c) for c in ("tests", "test", "src", "spec", "specs"))


_CONTAINER_VERSION = 2  # Includes explicit Compose environment selectors.


def test_scope(command, directory="."):
    """Only fingerprints leave this parser, including for saved review checks."""
    path = PurePosixPath(directory or ".")
    evidence = {"paths": set(), "launches": []}
    tool, kind, _, targets = _describe_check(command, evidence=evidence)
    if kind != "test":
        return None
    launches = evidence["launches"]
    if any("compose_env" in item and item.get("volume_override") for item in launches):
        return None
    launch = launches[-1] if launches else {}
    service = launch.get("service", "")
    cwd = launch.get("cwd", "")
    labels = evidence["paths"] | set(path.parts)
    if service:
        labels.add(service)
    return {
        "runner": _scope_hash([tool]),
        "directory": _scope_hash([str(path)]),
        "components": sorted(_label(c) for c in labels),
        "targets": targets,
        "full": evidence["full"],
        **({"container_version": _CONTAINER_VERSION} if launches else {}),
        "container": _scope_hash(launches) if launches else "",
        "service": _label(service) if service else "",
        "workdir": _label(PurePosixPath(cwd).name) if cwd else "",
        "target_names": sorted(_label(c) for c in evidence["paths"]),
        "target_labels": evidence.get("target_labels", []),
    }


def _location_matches(
    actual, required, *, directory, components=frozenset(), allow_component_host=False
):
    """Compare execution locations for plan evidence, retries and missing runners.

    The host directory selects the project. Inside a container the service
    and explicit working directory determine where tests actually run.
    """
    # Even two equal legacy hashes can describe different Compose projects.
    for scope in (actual, required):
        if scope and scope["container"] and scope.get("container_version") != _CONTAINER_VERSION:
            return False
    host = actual["directory"]
    if required and required["container"]:
        # A container-to-container retry must keep its original launch binding.
        return actual["container"] == required["container"] and host == required["directory"]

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


def equivalent_test(actual, required):
    """An alternate launch must cover the check that could not start."""
    return bool(
        actual
        and required
        and actual["runner"] == required["runner"]
        and covers_targets(actual["targets"], required["targets"])
        and _location_matches(actual, required, directory=required["directory"])
    )


def matches_test_scope(scope, *, command=None, components=(), directory=None, full=False):
    if not scope or (full and not scope["full"]):
        return False
    labels = {_label(name) for name in components}
    if not labels.issubset(scope["components"]):
        return False
    # A service or workdir name alone cannot override explicitly selected
    # test paths. Check the union so a run can cover several components.
    if labels and scope["target_names"] and not labels.issubset(scope["target_names"]):
        return False
    required = test_scope(command, directory) if command else None
    # A filtered run with no recognized target cannot establish component
    # coverage from a service name alone. Explicit selectors still match exactly.
    if (
        labels
        and not scope["full"]
        and not scope["target_names"]
        and (not required or required["full"])
    ):
        return False
    if required and scope["runner"] != required["runner"]:
        return False
    if command and not required:
        return False

    # A component-only request can be satisfied by an explicit test path.
    # It still has to pass the same service and cwd checks as a full run.
    targeted = labels and required and required["full"] and not full
    if required and not targeted and not covers_targets(scope["targets"], required["targets"]):
        return False
    location = None
    if directory is not None or command or full:
        location = _scope_hash([str(PurePosixPath(directory or "."))])
    return _location_matches(
        scope,
        None if targeted else required,
        directory=location,
        components=labels,
        allow_component_host=directory is None,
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
        command, effective = (
            resolved[call.id]
            if call and resolved is not None and call.id in resolved
            else _resolve_check(call, root)
        )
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
        identity = _check_identity(
            directory, command if command == effective else [command, effective]
        )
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
        # The exit code decides whether a check passed. Output the app can't read
        # earns no credit towards the plan, but is no failure either.
        passed = not failed
        if mode == "services":
            passed = bool(observations)
        elif mode in ("functional", "browser"):
            kind = "test"
        summary = ""
        details = {}
        if not failed and tool in ("artisan", "phpunit", "pest", "pint"):
            summary, count = facts.pint if tool == "pint" else facts.php
            passed = summary == "passed"
            if count:
                details["php_tests"] = count
            if summary == "incomplete":
                details["summary_missing"] = True
        if kind == "test":
            details["suite_id"] = _suite_id(effective)
            if not failed and not summary:
                details.update(reported_tests=facts.count, tests_run=facts.ran)
        empty_suite = (
            summary == "empty" if summary else (not failed and kind == "test" and facts.empty)
        )
        if empty_suite:
            passed = False
        expanded = command != effective and is_check(command)
        if kind == "test" and facts.failed:
            passed = False
            observations = []
            details.clear()
            summary = "failed"
        if unresolved:
            if not failed and not empty_suite and summary != "failed":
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
        if kind == "test" and not unresolved and (scope := test_scope(effective, directory)):
            details["test_scope"] = scope
        if OUTPUT_TRUNCATED in output.splitlines():
            details["output_truncated"] = True
        checks.append(
            {
                "identity": identity,
                "directory_id": hashlib.sha256(directory.encode()).hexdigest(),
                "command": label,
                "output": redact_secrets_in_content(output)[-300:].replace("\n", " "),
                "tree": (trees or {}).get(call.id),
                "kind": kind,
                "tool": hashlib.sha256(tool.encode()).hexdigest(),
                "targets": targets,
                "observations": observations,
                **details,
                "empty_suite": empty_suite,
                "service": hashlib.sha256(service.encode()).hexdigest() if service else "",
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
