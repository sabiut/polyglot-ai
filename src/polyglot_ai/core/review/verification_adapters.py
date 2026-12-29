"""Static verification semantics. No adapter authorizes commands or runs project code."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import sys


def _scope_hash(parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def known_python(executable):
    """Recognize the active interpreter by its installed path, never by basename alone."""
    path = Path(executable)
    return path.is_absolute() and path == Path(sys.executable) and path.is_file()


def _pytest_requirement(words, root):
    """Fingerprint simple local pytest runs. Never unwrap env, containers or selectors."""
    exe = words[0]
    if exe == "pytest":
        args = words[1:]
    elif (
        exe in ("python", "python3")
        or (root and known_python(exe) and not (Path(root) / ".venv").exists())
    ) and words[1:3] == ["-m", "pytest"]:
        args = words[3:]
    else:
        path = Path(exe)
        if not root or path.name not in {"python", "python3", "pytest"}:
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


def without_neutral_options(base: str, args: list[str]) -> list[str]:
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


PACKAGE_MANAGERS = frozenset({"npm", "pnpm", "yarn", "bun"})
JAVA_TOOLS = frozenset({"mvn", "mvnw", "gradle", "gradlew"})


def _python(argv):
    exe, args = argv[0], argv[1:]
    base = PurePosixPath(exe).name
    if base == "pytest" and all(
        x == "." or re.fullmatch(r"-r[fEsxXwpaAP]+", x) for x in without_neutral_options(base, args)
    ):
        return (exe,)
    if base == "manage.py" and args[:1] == ["test"] and not without_neutral_options(base, args[1:]):
        return (exe, "test")
    if base == "unittest" and [x for x in args if x not in ("-q", "-v")] in ([], ["discover"]):
        return (exe,)


def _node(argv):
    exe, args = argv[0], argv[1:]
    base = PurePosixPath(exe).name
    if base in PACKAGE_MANAGERS and args in (
        ["test"],
        ["t"],
        ["run", "test"],
        ["run-script", "test"],
    ):
        return (exe, "test")
    if base == "node" and args == ["--test"]:
        return (exe, "--test")
    if base == "jest" and all(x in {"--runInBand", "--ci"} for x in args):
        return (exe,)
    if base == "vitest" and args in ([], ["run"], ["--run"]):
        return (exe,)


def _php(argv):
    at = int(PurePosixPath(argv[0]).name == "php")
    if len(argv) <= at:
        return None
    tool = PurePosixPath(argv[at]).name
    end = at + 1
    if tool == "artisan" and argv[end : end + 1] == ["test"]:
        end += 1
    elif tool not in {"phpunit", "pest"}:
        return None
    if all(x in {"--no-coverage", "--no-progress", "--parallel", "--compact"} for x in argv[end:]):
        return tuple(argv[:end])


def _java(argv):
    exe = argv[0]
    base = PurePosixPath(exe).name
    flags = {"-q", "--quiet"}
    if base in ("mvn", "mvnw"):
        flags.update({"-B", "--batch-mode", "-ntp", "--no-transfer-progress"})
    else:
        flags.update({"--console=plain", "--no-daemon"})
    if [a for a in argv[1:] if a not in flags] == ["test"]:
        return (exe, "test")


def java_test(argv):
    return argv[0] in JAVA_TOOLS | {"./gradlew", "./mvnw"} and _java(argv) is not None


def _go(argv):
    if argv[1:2] == ["test"] and [a for a in argv[2:] if a != "-v"] == ["./..."]:
        return (argv[0], "test", "./...")


def _dotnet(argv):
    if argv[1:2] != ["test"]:
        return None
    options = iter(argv[2:])
    for arg in options:
        if arg == "--nologo":
            continue
        if arg in ("-v", "--verbosity") and next(options, None) in {
            "q",
            "quiet",
            "m",
            "minimal",
            "n",
            "normal",
            "d",
            "detailed",
            "diag",
            "diagnostic",
        }:
            continue
        return None
    return (argv[0], "test")


def non_execution(argv):
    """Reject known successful no-op modes, including options hidden inside wrappers."""
    base = PurePosixPath(argv[0]).name
    args = argv[1:]
    if base in JAVA_TOOLS:
        return any(
            a in {"-m", "--dry-run", "-x", "--exclude-task"}
            or a.startswith(("-x", "--exclude-task="))
            or re.fullmatch(
                r"-D(?:skipTests|maven\.test\.skip|maven\.test\.skip\.exec)(?:=(?!false$).*)?",
                a,
                re.I,
            )
            for a in args
        )
    if base == "go" and args[:1] == ["test"]:
        return any(a.split("=")[0] in {"-c", "-n", "-list"} for a in args)
    if base == "dotnet" and args[:1] == ["test"]:
        return any(a.split("=")[0] in {"-t", "--list-tests", "--listTests", "--help"} for a in args)
    return False


@dataclass(frozen=True)
class Summary:
    """Facts only. A quiet run has no summary and keeps its process outcome."""

    failed: bool = False
    empty: bool = False
    passed: int = 0
    ran: bool = False


def _aggregate(rows):
    # Maven may repeat per-class totals in an aggregate. Never add those up.
    seen = False
    positives = []
    for failed, count in rows:
        if failed:
            return Summary(failed=True)
        seen = True
        if count:
            positives.append(count)
    return Summary(
        empty=seen and not positives,
        passed=positives[0] if len(positives) == 1 else 0,
        ran=bool(positives),
    )


_MAVEN = re.compile(
    r"^(?:\[(?:INFO|ERROR|WARNING)\]\s+)?Tests run:\s*(\d{1,9}),\s*Failures:\s*(\d{1,9}),"
    r"\s*Errors:\s*(\d{1,9}),\s*Skipped:\s*(\d{1,9})(?:\s*(?:,|--|<<<).*)?$"
)
_GRADLE = re.compile(r"^(\d{1,9}) tests? completed(?:, (\d{1,9}) failed)?(?:, (\d{1,9}) skipped)?$")
_DOTNET = re.compile(
    r"^(?:Passed!|Failed!|Skipped!)\s*-\s*Failed:\s*(\d{1,9}),\s*Passed:\s*(\d{1,9}),"
    r"\s*Skipped:\s*(\d{1,9}),\s*Total:\s*(\d{1,9})(?:\s*,.*)?$"
)


def _java_rows(lines):
    for line in lines:
        if match := _MAVEN.fullmatch(line):
            total, failed, errors, skipped = map(int, match.groups())
            yield failed or errors, max(0, total - skipped)
        elif match := _GRADLE.fullmatch(line):
            total, failed, skipped = map(int, match.groups("0"))
            yield failed, max(0, total - skipped)
        elif line in ("BUILD FAILURE", "[INFO] BUILD FAILURE") or line.startswith(
            "BUILD FAILED in "
        ):
            yield True, 0


def _dotnet_rows(lines):
    for line in lines:
        if match := _DOTNET.fullmatch(line):
            failed, passed, skipped, total = map(int, match.groups())
            yield failed or line.startswith("Failed!") or passed + skipped != total, passed
        elif line.startswith(
            ("No test is available in ", "No test matches the given testcase filter")
        ):
            yield False, 0


def _node_rows(lines):
    for line in lines:
        if re.fullmatch(r"# (?:pass|fail|cancelled) \d{1,9}", line):
            _, label, number = line.split()
            if label == "pass" or int(number):
                yield label != "pass", int(number) if label == "pass" else 0
        elif re.fullmatch(
            r"Tests:?\s+(?:\d{1,9} (?:passed|failed|skipped|todo|pending)(?:, | \| | ))+(?:\d{1,9} total|\(\d{1,9}\))",
            line,
        ):
            counts = {label: int(n) for n, label in re.findall(r"(\d+) (\w+)", line)}
            yield counts.get("failed"), counts.get("passed", 0)


def _go_rows(lines):
    # Go prints packages, not individual test totals.
    for line in lines:
        if line == "FAIL" or re.fullmatch(r"FAIL\s+\S+(?:\s+.*)?", line):
            yield True, 0
        elif re.fullmatch(r"\?\s+\S+\s+\[no test files\]", line):
            yield False, 0
        elif re.fullmatch(r"ok\s+\S+\s+(?:[\d.]+s|\(cached\))(?:\s+\[no tests to run\])?", line):
            yield False, int("[no tests to run]" not in line)


def summaries(text):
    """Extract bounded, runner-specific facts before sandbox output clipping."""
    if not any(
        marker in text
        for marker in (
            "Tests",
            "tests",
            "test ",
            "Failed!",
            "Passed!",
            "Skipped!",
            "FAIL",
            "# pass",
            "# fail",
            "# cancelled",
            "ok ",
        )
    ):
        return ()
    lines = [line.strip() for line in text.splitlines() if len(line) < 4096]
    results = []
    for adapter in ADAPTERS:
        if adapter.rows:
            summary = _aggregate(adapter.rows(lines))
            if adapter.name == "Go" and summary.ran:
                summary = Summary(ran=True)
            if summary != Summary():
                results.append((adapter.name, summary))
    return tuple(results)


def summary_for(tool, results):
    adapter = _BY_TOOL.get(tool.partition(" ")[0])
    if adapter:
        for family, result in results:
            if family == adapter.name:
                return result
    return None


@dataclass(frozen=True)
class Adapter:
    name: str
    tools: frozenset[str]
    runner: str
    suite: Callable[[list[str]], tuple[str, ...] | None]
    rows: Callable | None = None


ADAPTERS = (
    Adapter(
        "Python",
        frozenset({"pytest", "manage.py", "unittest", "tox", "nox"}),
        r"pytest|unittest|(?:python3? )?manage\.py test|tox|nox",
        _python,
    ),
    Adapter(
        "Node.js",
        PACKAGE_MANAGERS | {"jest", "vitest", "node", "playwright"},
        r"(?:npx )?(?:jest|vitest(?: run)?)|node --test|(?:npm|pnpm|yarn|bun) (?:run )?test",
        _node,
        _node_rows,
    ),
    Adapter(
        "PHP",
        frozenset({"artisan", "pest", "phpunit"}),
        r"(?:php )?(?:vendor/bin/)?(?:phpunit|pest)|(?:php )?artisan test",
        _php,
    ),
    Adapter(
        "Java",
        JAVA_TOOLS,
        r"(?:mvn|gradle|(?:\./)?(?:mvnw|gradlew)) (?:(?:-q|--quiet|-B|--no-daemon|--batch-mode|--no-transfer-progress|--console=plain|-ntp) )*test",
        _java,
        _java_rows,
    ),
    Adapter("Go", frozenset({"go"}), r"go test", _go, _go_rows),
    Adapter(".NET", frozenset({"dotnet"}), r"dotnet test", _dotnet, _dotnet_rows),
)
_BY_TOOL = {tool: adapter for adapter in ADAPTERS for tool in adapter.tools}
RUNNER_LABELS = "|".join(re.escape(tool) for tool in sorted(_BY_TOOL))
RUNNER_PATTERN = (
    r"(?:python3? -m )?(" + "|".join(a.runner for a in ADAPTERS) + r"|cargo test|make test|rspec)\b"
)


def full_suite(argv, php=""):
    """Return a canonical full run, or None when coverage is uncertain."""
    base = PurePosixPath(argv[0]).name
    adapter = _BY_TOOL.get(php or base)
    if adapter:
        return adapter.suite(argv)
    if base in {"make", "rake", "cargo"} and argv[1:] == ["test"]:
        return tuple(argv)
    if base == "rspec" and len(argv) == 1:
        return tuple(argv)
    return None


def requirement(command, root=None):
    """Equivalence for generated checks is stricter than inferred coverage."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if not argv:
        return None
    if key := _pytest_requirement(argv, root):
        return key
    if argv[:3] in (["python", "-m", "unittest"], ["python3", "-m", "unittest"]):
        argv = argv[2:]
    if argv[0] in ("python", "python3") and argv[1:3] == ["manage.py", "test"]:
        argv = argv[1:]
    npx = argv[0] == "npx" and argv[1:2] in (["jest"], ["vitest"])
    if npx:
        argv = argv[1:]
    base = argv[0]
    if base == "php" and len(argv) > 1:
        base = argv[1]
    if base not in _BY_TOOL and base not in {
        "./mvnw",
        "./gradlew",
        "vendor/bin/phpunit",
        "vendor/bin/pest",
    }:
        return None
    adapter = _BY_TOOL.get(PurePosixPath(base).name)
    if not adapter or base == "pytest":
        return None
    suite = adapter.suite(argv)
    return _scope_hash([adapter.name, npx, *suite]) if suite else None


def default_mode(command, request):
    """Respect user-named runners, including wrapper paths and aliases."""
    if not requirement(command):
        return "exact"
    if re.search(r"(?i)(?<!\w)" + RUNNER_PATTERN, request) or command in request:
        return "exact"
    return "equivalent"
