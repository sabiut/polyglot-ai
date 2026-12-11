"""What Agent mode may run without asking.

In Agent mode the AI works through a task on its own: it edits project
files and runs the project's tests, linters, type checkers and builds
without an approval card for each step. This module is the rule for the
second half: which ``shell_exec`` commands count as "checking the work".

It is deliberately a short list of verification commands, judged on the
parsed argv (never on a string prefix), and it refuses anything that
points outside the project. Everything else keeps its approval card.

This is a guard against accidents, not a sandbox. A test run executes
the project's code, including code the AI has just written, so turning
Agent mode on means trusting the AI to run code in the project. The
sandbox still applies underneath: no shell operators, no ``sudo``, no
inline ``python -c``.
"""

from __future__ import annotations

import re
import shlex
from pathlib import PurePosixPath

#: File tools that write inside the project. The tools themselves refuse
#: paths outside the project root and CI/workflow/hook files.
AGENT_FILE_TOOLS = frozenset({"file_write", "file_patch"})

#: Commands that are verification whatever their arguments.
_ANY_ARGS = frozenset(
    {
        # Python
        "pytest",
        "ruff",
        "mypy",
        "pyright",
        "black",
        "isort",
        "flake8",
        "pylint",
        # JavaScript / TypeScript
        "tsc",
        "eslint",
        "prettier",
        "jest",
        "vitest",
        # Go, Rust, Ruby
        "gofmt",
        "rustfmt",
        "rspec",
        "rubocop",
    }
)

#: Commands that are verification only with one of these subcommands.
_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "cargo": frozenset({"test", "check", "build", "clippy", "fmt"}),
    "go": frozenset({"test", "build", "vet", "fmt"}),
    "dotnet": frozenset({"test", "build"}),
    "mvn": frozenset({"test", "verify", "compile"}),
    "gradle": frozenset({"test", "check", "build"}),
    "gradlew": frozenset({"test", "check", "build"}),
    "make": frozenset({"test", "tests", "check", "lint", "build", "format", "fmt", "typecheck"}),
    "rake": frozenset({"test", "spec"}),
    "composer": frozenset({"test"}),
}

#: ``npm run <script>`` style: the script must be one of these.
_SCRIPTS = frozenset(
    {"test", "tests", "lint", "build", "typecheck", "type-check", "check", "format", "fmt"}
)
_SCRIPT_RUNNERS: dict[str, frozenset[str]] = {
    # runner -> subcommands that take a script name next
    "npm": frozenset({"run", "run-script"}),
    "pnpm": frozenset({"run"}),
    "yarn": frozenset({"run"}),
    "bun": frozenset({"run"}),
}
#: Runners whose first argument may itself be the script (``yarn test``).
_BARE_SCRIPT_RUNNERS = frozenset({"npm", "pnpm", "yarn", "bun"})

#: ``python -m <module>``: the module must be one of these.
_PYTHON_MODULES = frozenset(
    {
        "pytest",
        "unittest",
        "ruff",
        "mypy",
        "black",
        "isort",
        "flake8",
        "pylint",
        "compileall",
        "py_compile",
    }
)
_PYTHON = frozenset({"python", "python3"})

#: Tools that run *every* target they are given (``make test deploy``
#: runs both), so every word has to be an allowed one.
_MULTI_TARGET = frozenset({"make", "rake", "mvn", "gradle", "gradlew"})

#: Flags that change *where* a tool works rather than what it checks.
_ELSEWHERE_FLAGS = frozenset(
    {"--prefix", "--cwd", "--manifest-path", "--directory", "--rootdir", "-C"}
)

#: Flags that hand the run to another program (``go test -exec CMD``,
#: ``npm test --script-shell=CMD``). With one of these the command is no
#: longer just the check it is named after.
_RUNS_SOMETHING_ELSE_FLAGS = frozenset(
    {
        "-exec",
        "--exec",
        "-toolexec",
        "-vettool",
        "--script-shell",
        "--shell-emulator",
        "--node-options",
    }
)
#: The same, for flags that only mean that on one tool.
_TOOL_CODE_FLAGS: dict[str, frozenset[str]] = {
    # Load or evaluate other code.
    "node": frozenset({"-e", "--eval", "-p", "--print", "-r", "--require", "--import", "--loader"}),
    # ``--config 'target.x.runner="sh -c …"'`` swaps in another program.
    "cargo": frozenset({"--config", "-Z"}),
    # Runs inline Python before linting.
    "pylint": frozenset({"--init-hook"}),
    # Evaluates makefile text given on the command line.
    "make": frozenset({"--eval", "-E"}),
}

# An absolute or home-relative path, or a ``..`` hop, anywhere a path can
# start inside one argument: at the beginning, or after ``=``, ``:`` or
# ``,``. ``./...`` (Go's "all packages") is not a hop.
_ESCAPES_PROJECT = re.compile(r"(?:^|[=:,])[/~]|(?:^|[=:,/])\.\.(?:/|$)")


def _points_outside_project(token: str) -> bool:
    """True if an argument names a location outside the project.

    Formatters and ``--fix`` linters rewrite the files they are given,
    so an absolute path, a home-relative path or a ``..`` hop would let
    an unprompted command edit something that isn't the project.
    """
    token = token.replace("\\", "/")
    candidates = [token]
    if token.startswith("-") and not token.startswith("--") and len(token) > 2:
        # A short flag with its value attached: ``-C/tmp/x``, ``-f../pom.xml``.
        candidates.append(token[2:])
    return any(_ESCAPES_PROJECT.search(candidate) for candidate in candidates)


def _has_flag(tokens: list[str], flags: frozenset[str]) -> bool:
    """True if any token is one of ``flags``, in any spelling.

    Matches ``--flag``, ``--flag=value`` and, for one-letter flags, the
    attached form ``-Cdir``.
    """
    for token in tokens:
        if not token.startswith("-"):
            continue
        if token.split("=", 1)[0] in flags:
            return True
        if not token.startswith("--") and token[:2] in flags:
            return True
    return False


def is_verification_command(command: str) -> bool:
    """True if ``command`` only tests, lints, type-checks, formats or builds.

    Conservative: anything unparseable, unknown or pointed outside the
    project is not, and so asks as usual.
    """
    command = (command or "").strip()
    if not command:
        return False
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    if not argv:
        return False

    head = argv[0]
    # ``./gradlew`` and ``./node_modules/.bin/eslint`` are fine; a path
    # leading out of the project is not.
    if _points_outside_project(head):
        return False
    base = PurePosixPath(head).name
    rest = argv[1:]

    if any(_points_outside_project(token) for token in rest):
        return False
    if _has_flag(rest, _ELSEWHERE_FLAGS) or _has_flag(rest, _RUNS_SOMETHING_ELSE_FLAGS):
        return False

    if base in _PYTHON:
        # ``python -m pytest``: judged as the module it runs.
        if len(rest) < 2 or rest[0] != "-m" or rest[1] not in _PYTHON_MODULES:
            return False
        tool, rest = rest[1], rest[2:]
        return not _has_flag(rest, _TOOL_CODE_FLAGS.get(tool, frozenset()))

    if _has_flag(rest, _TOOL_CODE_FLAGS.get(base, frozenset())):
        return False
    if base in _ANY_ARGS:
        return True
    if base == "node":
        return bool(rest) and rest[0] == "--test"

    # The subcommand comes first. A flag in front of it could take the
    # next word as its value (``npm --loglevel test run deploy``), which
    # would make this read a different command from the one that runs.
    if not rest or rest[0].startswith("-"):
        return False
    sub = rest[0]
    if base in _MULTI_TARGET:
        words = [token for token in rest if not token.startswith("-")]
        return all(word in _SUBCOMMANDS[base] for word in words)
    if base in _SUBCOMMANDS:
        return sub in _SUBCOMMANDS[base]
    if base in _BARE_SCRIPT_RUNNERS:
        if sub in _SCRIPT_RUNNERS[base]:
            return len(rest) >= 2 and rest[1] in _SCRIPTS
        return sub in _SCRIPTS or (base == "npm" and sub == "t")
    return False


def is_agent_approved(tool_name: str, args: dict | None) -> bool:
    """True if Agent mode lets this call run without an approval card."""
    if tool_name in AGENT_FILE_TOOLS:
        return True
    if tool_name == "shell_exec":
        return isinstance(args, dict) and is_verification_command(str(args.get("command") or ""))
    return False
