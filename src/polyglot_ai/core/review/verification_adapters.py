"""Static verification semantics. No adapter authorizes commands or runs project code."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
import hashlib
import itertools
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import sys

import yaml

from . import npm_settings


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


# Share package-script syntax between plan text, execution and retries.
# A bare test alias and a literal script passed to "run" are distinct.
_TEST_SCRIPT = r"(?:tests?|test:[\w.-]+(?::[\w.-]+)*|e2e|smoke)"
_SWITCH = r"--(?:no-)?if-present(?:=[^\s,]*)?"
_PACKAGE_LOCATION = {
    "pnpm": {"--filter": "--filter", "-F": "--filter", "-C": "--dir", "--dir": "--dir"},
    "bun": {"--cwd": "--cwd"},
}
_PLACE_OPTIONS = "|".join(sorted({flag for flags in _PACKAGE_LOCATION.values() for flag in flags}))
_PLACE_VALUE = r"""(?:"[^"\n]*"|'[^'\n]*'|[^\s,"'-][^\s,]*)"""
_NPM_RUN = "|".join(npm_settings.RUN_ALIASES)
_NPM_TEST = "|".join(npm_settings.TEST_ALIASES)
_PACKAGE_RUNNER = (
    # The lookahead finds candidate test clauses, including option-led
    # launches. Only package_script decides which command they actually name.
    rf"npm(?=\s+(?:{_NPM_TEST}|{_TEST_SCRIPT}|(?:{_NPM_RUN}|-\S+)\s+"
    rf"[^,\n]*?\b(?:{_NPM_TEST}|{_TEST_SCRIPT}))(?![\w:-]))"
    # Only locate the runner here. The shared shell-word reader preserves
    # quoted arguments and the launcher parser decides which options it owns.
    rf"""|(?:pnpm|bun)(?=\s+(?:(?:run|(?:{_PLACE_OPTIONS})\s+{_PLACE_VALUE}|-\S+)\s+)*["']?{_TEST_SCRIPT}(?![\w:-]))"""
    rf"|yarn(?=\s+(?:run\s+)?{_TEST_SCRIPT}(?![\w:-]))"
)


class PackageKind(StrEnum):
    PROJECT = "project"
    NATIVE = "native"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True)
class PackageScript:
    """One parsed package command: which script runs and what reaches it."""

    name: str
    arguments: tuple[str, ...]
    kind: PackageKind = PackageKind.PROJECT
    # The launcher was told to exit zero when the script is missing.
    optional: bool = False
    # Kept before the script in canonical commands. A forwarded --filter
    # must never have the identity of a launcher's workspace selector.
    location: tuple[str, ...] = ()
    # Some pnpm versions consume location options after a shorthand script.
    # Keep this distinct from both a known location and a forwarded option.
    ambiguous_location: bool = False
    # "pnpm <script> ..." whose words pnpm itself may take, or whose "--"
    # it drops. Its own identity, without changing what evidence is needed.
    shorthand: bool = False

    @property
    def native(self):
        return self.kind == PackageKind.NATIVE

    @property
    def unresolved(self):
        return self.kind == PackageKind.UNRESOLVED

    @property
    def test(self):
        return bool(re.fullmatch(_TEST_SCRIPT, self.name))

    @property
    def location_flags(self):
        # Keep the equals form for native Bun. This also separates older
        # ambiguous cwd fingerprints from confirmed native launches.
        if self.native and self.location:
            return ("=".join(self.location),)
        return self.location

    @property
    def key(self):
        """Identity of what runs, so a native runner never stands in for a script."""
        key = ("native:" if self.native else "") + self.name
        if self.ambiguous_location or self.shorthand:
            key = "pnpm-shorthand:" + key
        return _scope_hash([key, *self.location_flags]) if self.location else key

    def canonical(self, executable):
        """Normalize the launcher only. Keep the script, -- and every selector."""
        if self.native or self.ambiguous_location or self.shorthand:
            return (executable, *self.location_flags, self.name, *self.arguments)
        base = PurePosixPath(executable).name
        explicit = base == "bun" or (
            base == "pnpm" and _pnpm_uncertain_dispatch(self.arguments, "--" in self.arguments)
        )
        prefix = ("test",) if self.name == "test" and not explicit else ("run", self.name)
        return (executable, *self.location_flags, *prefix, *self.arguments)

    def was_launched(self, launches, config):
        return self.kind == PackageKind.PROJECT and (
            _scope_hash([self.name]) in launches
            or (bool(config.launch_digest) and config.launch_digest in launches)
        )


def _package_options(argv):
    boundary = argv.index("--") if "--" in argv else len(argv)
    return argv[1:boundary], argv[boundary:]


# pnpm and bun take the same switch: a missing script then exits zero.
_OPTIONAL_SWITCH = re.compile(_SWITCH, re.S)
_SWITCH_MANAGERS = frozenset({"pnpm", "bun"})


def _can_skip(words):
    return any(
        _OPTIONAL_SWITCH.fullmatch(word) and word not in ("--no-if-present", "--if-present=false")
        for word in words
    )


# pnpm options that change which packages a script runs in. After
# "pnpm test" the launcher takes them; after "pnpm run test" the script does.
_PNPM_SCOPE = frozenset(
    {*_PACKAGE_LOCATION["pnpm"], "--filter-prod", "--recursive", "--workspace-root"}
    | {"--include-workspace-root", "--parallel", "--sequential", "--reverse", "--resume-from"}
    | {"--workspace-concurrency", "--test-pattern", "--changed-files-ignore-pattern"}
)


def _pnpm_location_option(words):
    for word in words:
        if word == "--":
            break
        flag = word.partition("=")[0]
        if flag.startswith("--no-"):
            flag = "--" + flag[5:]
        # -r and -w also combine with each other and with others, as in -rs.
        if flag in _PNPM_SCOPE or re.fullmatch(r"-[A-Za-z]*[rw][A-Za-z]*", flag):
            return True
    return False


def _pnpm_uncertain_dispatch(rest, forwarded):
    """Whether "pnpm <script> ..." and "pnpm run <script> ..." may differ.

    Proven the same: no arguments, or plain words such as a file name.
    After the shorthand pnpm may take any option for itself, and it drops
    the "--" that "run" hands on to the script (pnpm 9.15.4).
    """
    return bool(forwarded) or any(word.startswith("-") for word in rest)


def _switch_script(base, owned, forwarded):
    """Who owns each word of a pnpm or bun launch.

    Options before the script name are the launcher's. After explicit
    ``run <script>``, arguments belong to the script. Without ``run``, pnpm
    versions disagree about trailing launcher options.
    """
    optional, at, explicit = False, 0, False
    bun_script = False
    location = ()
    locations = _PACKAGE_LOCATION[base]
    while at < len(owned):
        word = owned[at]
        flag, sep, value = word.partition("=")
        if flag in locations:
            # Bun 1.5: "bun --cwd web test" runs package.json's test,
            # whereas "bun --cwd=web test" invokes the native test runner.
            bun_script = base == "bun" and not sep
            if not sep and at + 1 < len(owned):
                value = owned[at + 1]
                at += 1
            # Only one literal package or project-relative directory.
            # Ranges, globs and combined filters cannot prove one scope.
            if (
                location
                or not re.fullmatch(r"[\w@.][\w@./ -]*", value)
                or ".." in value
                or value == "."
            ):
                return PackageScript("", (), PackageKind.UNRESOLVED, _can_skip(owned))
            location = (locations[flag], value)
        elif _OPTIONAL_SWITCH.fullmatch(word):
            # Among the launcher's own, the last one decides.
            optional = word not in ("--no-if-present", "--if-present=false")
        elif word == "--silent" or (base == "pnpm" and word == "-s"):
            pass
        elif word == "run" and not explicit:
            explicit = True
        else:
            break
        at += 1
    if at == len(owned) or owned[at].startswith("-"):
        return PackageScript("", (), PackageKind.UNRESOLVED, optional=_can_skip(owned))
    name, rest = owned[at], owned[at + 1 :]
    if base == "bun" and name in {"test", "build"} and not (explicit or bun_script):
        return PackageScript(name, (*rest, *forwarded), PackageKind.NATIVE, location=location)
    if not explicit and _can_skip(rest):
        # Without "run" the launcher may still claim the switch for itself.
        optional = True
    return PackageScript(
        name,
        (*rest, *forwarded),
        optional=optional,
        location=location,
        ambiguous_location=base == "pnpm" and not explicit and _pnpm_location_option(rest),
        shorthand=base == "pnpm" and not explicit and _pnpm_uncertain_dispatch(rest, forwarded),
    )


def _package_at(folder, root):
    """The first local manifest wins, even when the script is absent."""
    for directory in (folder, *folder.parents):
        path = directory / "package.json"
        if path.is_symlink() or path.exists():
            return npm_settings.read_manifest(path)
        if directory == root:
            break
    return {}


def _filtered_package(folder, root, selector):
    """Resolve one literal pnpm filter. A command alone cannot identify a package."""
    for project in (folder, *folder.parents):
        workspace = project / "pnpm-workspace.yaml"
        if workspace.is_symlink():
            return {}
        if workspace.is_file():
            if workspace.stat().st_size > 1_000_000:
                return {}
            data = yaml.safe_load(workspace.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                return {}
            patterns = npm_settings.workspace_patterns(
                {"workspaces": data.get("packages", [])}, manager="pnpm"
            )
            break
        if project == root:
            project = folder
            patterns = []
            break
    exact, short = [], []
    packages = npm_settings.workspace_packages(project, patterns)
    if (project / "package.json").is_file():
        packages = itertools.chain(
            [(project, npm_settings.read_manifest(project / "package.json"))], packages
        )
    for path, package in packages:
        name = package.get("name")
        if selector.startswith("./"):
            if path == folder / selector:
                exact.append(package)
        elif name == selector:
            exact.append(package)
        elif isinstance(name, str) and name.startswith("@") and name.partition("/")[2] == selector:
            short.append(package)
    matches = exact or short
    return matches[0] if len(matches) == 1 else {}


def _declared_script(folder, root, script):
    """Take a bounded snapshot before launching a local project script."""
    if folder is None or root is None or script.kind != PackageKind.PROJECT:
        return ""
    try:
        if script.location and script.location[0] in ("--dir", "--cwd"):
            folder = Path(folder) / script.location[1]
        folder, root = Path(folder).resolve(), Path(root).resolve()
        if not folder.is_relative_to(root):
            return ""
        package = (
            _filtered_package(folder, root, script.location[1])
            if script.location[:1] == ("--filter",)
            else _package_at(folder, root)
        )
        scripts = package.get("scripts")
        value = scripts.get(script.name) if isinstance(scripts, dict) else None
        return value.strip() if isinstance(value, str) else ""
    except (OSError, RuntimeError, ValueError, yaml.YAMLError):
        return ""


def npm_config(argv, *, folder=None, root=None, environment=None):
    base = PurePosixPath(argv[0]).name if argv else ""
    if base in _SWITCH_MANAGERS:
        script = _switch_script(base, *_package_options(argv))
        # A missing Bun script can invoke /usr/bin/test with a successful
        # exit. Without a declaration, require a real test result.
        needs_result = False
        launch_digest = ""
        if base == "bun" and not script.native:
            if script.unresolved:
                needs_result = any(re.fullmatch(_TEST_SCRIPT, word) for word in argv[1:])
            elif script.test:
                needs_result = not _declared_script(folder, root, script)
        if base == "pnpm":
            # Even an unmatched filter can exit zero with no output in silent mode.
            needs_result = (
                script.location[:1] == ("--filter",)
                or script.ambiguous_location
                or (script.unresolved and _pnpm_location_option(argv[1:]))
            )
            if (
                (needs_result or script.optional)
                and not script.test
                and not script.ambiguous_location
            ):
                if body := _declared_script(folder, root, script):
                    expected = body + (
                        " " + shlex.join(script.arguments) if script.arguments else ""
                    )
                    launch_digest = _scope_hash(["pnpm-command", expected])
        return npm_settings.Settings(
            optional=script.optional, require_result=needs_result, launch_digest=launch_digest
        )
    if base != "npm":
        return npm_settings.Settings()
    owned, _ = _package_options(argv)
    return npm_settings.resolve(owned, folder=folder, root=root, environment=environment)


def requires_summary(argv, **kwargs):
    return npm_config(argv, **kwargs).needs_proof


def npm_launches(text):
    """Capture only fingerprints of npm lifecycle headers followed by a command."""
    launches = set()
    # pnpm adds the package folder after the script name, and prints a bare
    # "@" for a package with no name or version.
    for match in re.finditer(
        r"(?m)^> (?:\S{0,256}@[^@\s]* )?([\w:.-]+)(?: (?:/|[A-Za-z]:\\)[^\r\n]{0,4096})?[ \t]*\r?\n> \S",
        text,
    ):
        launches.add(_scope_hash([match[1]]))
        if len(launches) == 64:
            return frozenset(launches)
    # pnpm 11 no longer names the lifecycle event. Only a matching
    # pre-dispatch manifest digest can use this kind of evidence.
    for match in re.finditer(r"(?m)^\$ ([^\r\n]{1,8192})\r?$", text):
        launches.add(_scope_hash(["pnpm-command", match[1]]))
        if len(launches) == 64:
            break
    return frozenset(launches)


def package_script(argv, selection=()):
    if not argv or (base := PurePosixPath(argv[0]).name) not in PACKAGE_MANAGERS:
        return None
    owned, forwarded = _package_options(argv)
    selectors = ()
    if base == "npm":
        invocation = npm_settings.parse(owned)
        if invocation.uncertain:
            return None
        owned = list(invocation.words)
        selectors = invocation.selectors + selection
    elif base in _SWITCH_MANAGERS:
        return _switch_script(base, owned, forwarded)
    if not owned:
        return None
    if owned[0] == "run" or (base == "npm" and owned[0] in npm_settings.RUN_ALIASES):
        owned = owned[1:]
    elif base == "npm" and owned[0] in npm_settings.TEST_ALIASES:
        owned[0] = "test"
    if not owned or owned[0].startswith("-"):
        return None
    return PackageScript(owned[0], (*selectors, *owned[1:], *forwarded))


def _node(argv):
    exe, args = argv[0], argv[1:]
    base = PurePosixPath(exe).name
    if script := package_script(argv):
        if script.name == "test" and not script.arguments and not script.location:
            return script.canonical(exe)
        return None
    if (
        base == "node"
        and args[:1] == ["--test"]
        and args[1:] in ([], ["--test-reporter=spec"], ["--test-reporter=tap"])
    ):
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


class Coverage(StrEnum):
    FULL = "full"
    TARGETED = "targeted"
    UNKNOWN = "unknown"


_MAVEN_FLAGS = {
    "-q",
    "--quiet",
    "-B",
    "--batch-mode",
    "-ntp",
    "--no-transfer-progress",
    "-o",
    "--offline",
    "-e",
    "--errors",
}
_GRADLE_FLAGS = {
    "-q",
    "--quiet",
    "--console=plain",
    "--no-daemon",
    "-i",
    "--info",
    "-s",
    "--stacktrace",
    "--offline",
}
_MAVEN_MODULES = re.compile(r"[\w.:/-]+(?:,[\w.:/-]+)*")
_GRADLE_PROJECT_TEST = re.compile(r"(?::[\w.-]+)*:test")
_MAVEN_TARGET = r"-Dtest=[\w.$*#?,!+-]+"
_GRADLE_TARGET = re.compile(r"[\w$*][\w.$*?]*")


def without_clean(argv):
    """The same build without a leading ``clean``, or None when there is none to drop.

    Cleaning first never narrows what the next task checks. Only flags
    known to take no value may come before it, so ``clean`` is a task
    here and never another option's argument.
    """
    base = PurePosixPath(argv[0]).name
    if base not in JAVA_TOOLS:
        return None
    flags = _MAVEN_FLAGS if base in {"mvn", "mvnw"} else _GRADLE_FLAGS
    for at, arg in enumerate(argv[1:], 1):
        if arg == "clean":
            rest = argv[:at] + argv[at + 1 :]
            return rest if len(rest) > at else None
        if arg not in flags:
            return None
    return None


def java_coverage(argv):
    """Only accept a single test task and literal selectors, never extra tasks."""
    maven = PurePosixPath(argv[0]).name in {"mvn", "mvnw"}
    flags = _MAVEN_FLAGS if maven else _GRADLE_FLAGS
    task = targeted = False
    args = iter(argv[1:])
    for arg in args:
        if arg in flags:
            continue
        if arg == "clean" and not task:
            continue
        if arg == "test" and not task:
            task = True
        elif maven and arg in ("-pl", "--projects"):
            # A list of modules is a part of the build, never all of it.
            if not _MAVEN_MODULES.fullmatch(next(args, "")):
                return Coverage.UNKNOWN
            targeted = True
        elif maven and targeted and arg in ("-am", "--also-make"):
            continue
        elif not maven and not task and _GRADLE_PROJECT_TEST.fullmatch(arg):
            # ``:app:test`` runs one project's tests, ``:test`` only the root's.
            task = targeted = True
        elif maven and re.fullmatch(_MAVEN_TARGET, arg):
            targeted = True
        elif not maven and task and (arg == "--tests" or arg.startswith("--tests=")):
            selector = next(args, "") if arg == "--tests" else arg.partition("=")[2]
            if not _GRADLE_TARGET.fullmatch(selector):
                return Coverage.UNKNOWN
            targeted = True
        else:
            return Coverage.UNKNOWN
    if not task:
        return Coverage.UNKNOWN
    return Coverage.TARGETED if targeted else Coverage.FULL


def _java(argv):
    if java_coverage(argv) == Coverage.FULL:
        return (argv[0], "test")


def java_test(argv):
    return (
        argv[0] in JAVA_TOOLS | {"./gradlew", "./mvnw"} and java_coverage(argv) != Coverage.UNKNOWN
    )


# How a run is reported, scheduled or instrumented, never which tests it selects.
# ``-short`` is left out: tests commonly skip themselves under it.
_GO_FLAGS = re.compile(
    r"-(?:v|json|race|cover|failfast|count=[1-9]\d{0,3}|timeout=\d{1,6}(?:ms|s|m|h)"
    r"|p=[1-9]\d{0,2}|parallel=[1-9]\d{0,2})"
)


def _go(argv):
    # Repeated values cannot establish two different execution requirements.
    if sum(arg.startswith("-count=") for arg in argv[2:]) > 1:
        return None
    if argv[1:2] == ["test"] and [a for a in argv[2:] if not _GO_FLAGS.fullmatch(a)] == ["./..."]:
        return (argv[0], "test", "./...")


def _dotnet(argv):
    if argv[1:2] != ["test"] or sum(arg in {"-c", "--configuration"} for arg in argv[2:]) > 1:
        return None
    options = iter(argv[2:])
    for arg in options:
        # ``--no-build`` is left out: it tests whatever was built before the edit.
        if arg in ("--nologo", "--no-restore"):
            continue
        if arg in ("-c", "--configuration") and re.fullmatch(
            r"[A-Za-z][\w.-]{0,40}", next(options, "")
        ):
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


def non_execution(argv):
    """Recognize known no-op modes independently of runner recognition or output."""
    if not argv:
        return True
    base = PurePosixPath(argv[0]).name
    args = argv[1:]
    script = package_script(argv)
    if base == "npm":
        owned, _ = _package_options(argv)
        # npm prints usage for these and exits zero without running a script.
        if npm_settings.parse(owned).options.get("usage") or any(
            arg.partition("=")[0] in {"-v", "--versions", "-?", "-H", "-h", "--help"}
            for arg in owned
        ):
            return True
    if base in {"vitest", "jest"} and "-v" in _package_options(argv)[0]:
        return True
    if base == "node" and (
        args[:1] == ["-v"] or (args[:1] == ["--test"] and "-v" in _package_options(argv)[0])
    ):
        return True
    if base == "vitest" and args[:1] == ["list"]:
        return True
    # npm passes everything after -- to the project script. A build may
    # legitimately consume --version. Test scripts still need the no-op guard.
    checked = args
    if script and not script.test and "--" in args:
        owned, forwarded = _package_options(argv)
        checked = owned + [arg for arg in forwarded if arg.partition("=")[0] != "--version"]
    flags = {word.partition("=")[0] for word in checked}
    if flags & _NON_CHECK_FLAGS:
        return True
    if "--init" in flags and (
        base == "tflint"
        or (script and script.test)
        or (not script and base in _BY_TOOL)
        or (args[:1] == ["-m"] and len(args) > 1 and args[1] in _BY_TOOL)
    ):
        return True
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
        for index, arg in enumerate(args[1:], 1):
            flag, sep, value = arg.partition("=")
            if flag in {"-c", "-n", "-list", "-test.list"}:
                return True
            if flag in {"-count", "--count", "-test.count", "--test.count"}:
                if not sep and index + 1 < len(args):
                    value = args[index + 1]
                if re.fullmatch(r"\+?(?:0[xXbBoO])?0+", value):
                    return True
        return False
    if base == "dotnet" and args[:1] == ["test"]:
        return any(a.split("=")[0] in {"-t", "--list-tests", "--listTests", "--help"} for a in args)
    return False


class Result(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    EMPTY = "empty"
    SKIPPED = "skipped"
    INCOMPLETE = "incomplete"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Summary:
    """Evidence extracted from complete output, without command text or logs."""

    result: Result = Result.UNKNOWN
    count: int = 0
    tests_run: bool = False

    @property
    def no_tests(self):
        return self.result in (Result.EMPTY, Result.SKIPPED)

    @property
    def command_passed(self):
        # A quiet zero exit can still verify the command. Never invent a count.
        return self.result in (Result.PASSED, Result.UNKNOWN)


def _aggregate(rows):
    # Do not add per-class totals to module totals. A failure always wins.
    result = Result.UNKNOWN
    count = 0
    for row in rows:
        if row.result == Result.FAILED:
            return row
        if row.result == Result.INCOMPLETE:
            result = Result.INCOMPLETE
        elif result == Result.INCOMPLETE:
            continue
        elif row.result == Result.PASSED:
            count = 0 if result == Result.PASSED else row.count
            result = Result.PASSED
        elif result != Result.PASSED and row.result == Result.SKIPPED:
            result = Result.SKIPPED
        elif result == Result.UNKNOWN:
            result = row.result
    return Summary(result, count if result == Result.PASSED else 0)


def _counts(passed, failed=0, skipped=0):
    if failed:
        return Summary(Result.FAILED)
    if passed > 0:
        return Summary(Result.PASSED, passed)
    if passed < 0:
        return Summary(Result.INCOMPLETE)
    return Summary(Result.SKIPPED if skipped else Result.EMPTY)


_MAVEN = re.compile(
    r"^(?:\[(?:INFO|ERROR|WARNING)\]\s+)?Tests run:\s*(\d{1,9}),\s*Failures:\s*(\d{1,9}),"
    r"\s*Errors:\s*(\d{1,9}),\s*Skipped:\s*(\d{1,9})(\s*(?:,|--|<<<).*)?$"
)
_GRADLE = re.compile(r"^(\d{1,9}) tests? completed(?:, (\d{1,9}) failed)?(?:, (\d{1,9}) skipped)?$")
_DOTNET = re.compile(
    r"^(?:Passed!|Failed!|Skipped!)\s*-\s*Failed:\s*(\d{1,9}),\s*Passed:\s*(\d{1,9}),"
    r"\s*Skipped:\s*(\d{1,9}),\s*Total:\s*(\d{1,9})(?:\s*,.*)?$"
)


# The terminal logger (the default from .NET 9) prints this instead of ``Passed!``.
_DOTNET_SUMMARY = re.compile(
    r"^Test summary:\s*total:\s*(\d{1,9}),\s*failed:\s*(\d{1,9}),\s*succeeded:\s*(\d{1,9}),"
    r"\s*skipped:\s*(\d{1,9})(?:\s*,.*)?$"
)


def _java_rows(lines):
    # Maven prints a line for each test class (with a time or a failure
    # marker after the counts) and a bare totals line for each module.
    # Count one kind, never both: the totals when present, else the classes.
    classes, totals = [], []
    for line in lines:
        if match := _MAVEN.fullmatch(line):
            *numbers, detail = match.groups()
            (classes if detail else totals).append(tuple(map(int, numbers)))
        elif match := _GRADLE.fullmatch(line):
            total, failed, skipped = map(int, match.groups("0"))
            yield _counts(total - skipped, failed, skipped)
        elif re.fullmatch(r"(?:\[INFO\]\s+)?Tests are skipped\.?", line):
            yield Summary(Result.SKIPPED)
        elif task := re.fullmatch(r"> Task (?::[^\s:]+)*:test (NO-SOURCE|SKIPPED|FAILED)", line):
            yield Summary(
                {"NO-SOURCE": Result.EMPTY, "SKIPPED": Result.SKIPPED, "FAILED": Result.FAILED}[
                    task[1]
                ]
            )
        elif line in ("BUILD FAILURE", "[INFO] BUILD FAILURE") or line.startswith(
            "BUILD FAILED in "
        ):
            yield Summary(Result.FAILED)
    if rows := totals or classes:
        total, failed, errors, skipped = map(sum, zip(*rows))
        broken = failed or errors or any(row[1] or row[2] for row in classes)
        yield _counts(min(total - skipped, 999_999_999), broken, skipped)


def _dotnet_rows(lines):
    total = None
    counts = {}

    def finish():
        failed = counts.get("Failed", 0)
        passed = counts.get("Passed", 0)
        skipped = counts.get("Skipped", 0)
        if not failed and passed + skipped != total:
            return Summary(Result.INCOMPLETE)
        return _counts(passed, failed, skipped)

    for line in lines:
        if total is not None:
            if field := re.fullmatch(r"(Passed|Failed|Skipped):\s*(\d{1,9})", line):
                counts[field[1]] = int(field[2])
                continue
            yield finish()
            total = None
        if match := _DOTNET.fullmatch(line):
            failed, passed, skipped, size = map(int, match.groups())
            yield _counts(
                passed, failed or line.startswith("Failed!") or passed + skipped != size, skipped
            )
        elif match := _DOTNET_SUMMARY.fullmatch(line):
            size, failed, passed, skipped = map(int, match.groups())
            yield _counts(passed, failed or passed + skipped != size, skipped)
        elif line in {"Test Run Failed.", "Test Run Failed", "Test Run Aborted."}:
            yield Summary(Result.FAILED)
        elif match := re.fullmatch(r"Total tests:\s*(\d{1,9})", line):
            total, counts = int(match[1]), {}
        elif line.startswith(
            ("No test is available in ", "No test matches the given testcase filter")
        ):
            yield Summary(Result.EMPTY)
    if total is not None:
        yield finish()


_BUN_COUNT = re.compile(r"(\d{1,9}) (pass|skip|todo|fail)")


def _playwright_summary(report):
    if not isinstance(report, dict) or not isinstance(report.get("suites"), list):
        return None
    stats = report.get("stats")
    if not isinstance(stats, dict) or not {"expected", "unexpected"}.intersection(stats):
        return None
    errors = report.get("errors", [])
    if not isinstance(errors, list):
        return Summary(Result.INCOMPLETE)
    if errors:
        return Summary(Result.FAILED)
    counts = [stats.get(k) for k in ("expected", "flaky", "unexpected", "skipped")]
    if any(type(n) is not int or not 0 <= n < 10**9 for n in counts):
        return Summary(Result.INCOMPLETE)
    expected, flaky, unexpected, skipped = counts
    return _counts(expected + flaky, unexpected, skipped)


def extract_playwright(text):
    """Separate complete reporter objects from surrounding npm hooks and harness output."""
    if '"stats"' not in text or '"suites"' not in text:
        return None, text
    decoder = json.JSONDecoder()
    results, surrounding = [], []
    cursor = kept = bad = 0
    for match in re.finditer(r"(?m)^[ \t]*(\{)", text):
        start = match.start(1)
        if start < cursor:
            continue
        try:
            report, cursor = decoder.raw_decode(text, start)
        except (ValueError, RecursionError):
            # Bound work on malformed or deeply nested output.
            bad += 1
            if bad >= 8:
                results.append(Summary(Result.INCOMPLETE))
                break
            continue
        summary = _playwright_summary(report)
        if summary is not None:
            results.append(summary)
            surrounding.append(text[kept:start])
            kept = cursor
    if not results:
        return None, text
    surrounding.append(text[kept:])
    return _aggregate(results), "\n".join(surrounding)


def _node_rows(lines):
    # Bun's "Ran N tests" includes skips and todos. Read the contiguous
    # result block instead of promoting that discovery total to a pass.
    bun = {}
    for line in lines:
        if row := _BUN_COUNT.fullmatch(line):
            number, kind = row.groups()
            if kind == "pass":
                bun = {"pass": int(number)}
            elif bun:
                bun[kind] = int(number)
                if kind == "fail":
                    yield _counts(bun["pass"], bun["fail"], bun.get("skip") or bun.get("todo"))
                    bun = {}
            continue
        bun = {}
        if match := re.fullmatch(r"(?:#|ℹ)\s+(pass|fail|cancelled|skipped|todo)\s+(\d{1,9})", line):
            label, number = match[1], int(match[2])
            if label == "pass":
                yield _counts(number)
            elif number:
                yield Summary(Result.SKIPPED if label in {"skipped", "todo"} else Result.FAILED)
        elif re.fullmatch(
            r"Tests:?\s+(?:\d{1,9} (?:passed|failed|skipped|todo|pending)(?:, | \| | ))+(?:\d{1,9} total|\(\d{1,9}\))",
            line,
        ):
            counts = {label: int(n) for n, label in re.findall(r"(\d+) (\w+)", line)}
            yield _counts(
                counts.get("passed", 0),
                counts.get("failed"),
                any(counts.get(k) for k in ("skipped", "todo", "pending")),
            )


def _go_rows(lines):
    # Package successes prove execution, never a count of individual tests.
    individual = package_pass = False
    for line in lines:
        if line.startswith("{") and '"Action"' in line:
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict):
                continue
            action = event.get("Action")
            if action == "build-fail" and event.get("ImportPath"):
                yield Summary(Result.FAILED)
            if not isinstance(event.get("Package"), str):
                continue
            if action in ("fail", "build-fail"):
                yield Summary(Result.FAILED)
            elif action in ("pass", "skip") and event.get("Test"):
                individual = True
                yield Summary(Result.PASSED if action == "pass" else Result.SKIPPED)
            elif action == "skip":
                yield Summary(Result.EMPTY)
            elif action == "pass":
                package_pass = True
            elif action == "output" and isinstance(event.get("Output"), str):
                # An ok package line can follow a suite in which every test
                # was skipped. Prefer the individual JSON test events.
                if "[no tests to run]" in event["Output"]:
                    individual = True
                    yield Summary(Result.EMPTY)
            continue
        if line == "FAIL" or re.fullmatch(r"FAIL\s+\S+(?:\s+.*)?", line):
            yield Summary(Result.FAILED)
        elif re.fullmatch(r"\?\s+\S+\s+\[no test files\]", line):
            yield Summary(Result.EMPTY)
        elif re.fullmatch(
            r"ok\s+\S+\s+(?:[\d.]+s|\(cached\))(?:\s+coverage: (?:[\d.]+% of statements(?: in .*)?|\[no statements\]))?(?:\s+\[no tests to run\])?",
            line,
        ):
            yield Summary(Result.EMPTY if "[no tests to run]" in line else Result.PASSED)

    if package_pass and not individual:
        yield Summary(Result.PASSED)


def summaries(text):
    """Extract runner-specific facts before clipping, with bounded line parsing."""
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
            "Test Run",
            "Test summary",
            "# pass",
            "# fail",
            "# cancelled",
            " pass\n",
            " pass\r",
            "ℹ",
            "ok ",
            "ok\t",
            '"Action"',
        )
    ):
        return ()
    lines = [line.strip() for line in text.splitlines() if len(line) < 4096]
    results = []
    for adapter in ADAPTERS:
        if adapter.rows:
            summary = _aggregate(adapter.rows(lines))
            if summary.result != Result.UNKNOWN:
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
        r"(?:npx )?(?:jest|vitest(?: run)?)|node --test|" + _PACKAGE_RUNNER,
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
        # Capture only the launcher. The shared argument parser handles the
        # task, flags, case-sensitive project names and module lists.
        r"(?:mvn|gradle|(?:\./)?(?:mvnw|gradlew))(?=\s+(?:-|:|(?:clean|test|verify|check)\b))",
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


_FILTERS = {
    "pytest": {"-k", "-m"},
    "manage.py": {"-k", "--tag", "--exclude-tag"},
    "unittest": {"-k"},
    "go": {"-run", "-skip"},
    "dotnet": {"--filter"},
    "node": {"--test-name-pattern", "--test-skip-pattern"},
    "jest": {"-t", "--testNamePattern", "--runTestsByPath"},
    "vitest": {"-t", "--testNamePattern"},
    "phpunit": {"--filter", "--testsuite", "--group"},
    "pest": {"--filter", "--testsuite", "--group"},
    "artisan": {"--filter", "--testsuite", "--group"},
}


def coverage(argv, php=""):
    """Return breadth and canonical full command. Selectors retain original arguments."""
    if suite := full_suite(argv, php):
        return Coverage.FULL, suite
    base = php or PurePosixPath(argv[0]).name
    if base in JAVA_TOOLS:
        return java_coverage(argv), None
    args = argv[1:]
    if base in {"go", "dotnet", "manage.py"}:
        if args[:1] != ["test"]:
            return Coverage.UNKNOWN, None
        args = args[1:]
    elif php:
        args = argv[1 + int(PurePosixPath(argv[0]).name == "php") + int(php == "artisan") :]
    elif base in PACKAGE_MANAGERS:
        script = package_script(argv)
        if not script or not script.test:
            return Coverage.UNKNOWN, None
        if (
            script.location
            or script.name != "test"
            or (
                base == "npm"
                and any(
                    arg.startswith(("--workspace=", "--prefix=")) for arg in script.arguments[:1]
                )
            )
        ):
            return Coverage.TARGETED, None
        args = list(script.arguments)
    elif base == "node" and args[:1] == ["--test"]:
        args = args[1:]
    elif base not in {"pytest", "unittest", "jest", "vitest"}:
        return Coverage.UNKNOWN, None
    if base in ("pytest", "manage.py"):
        args = without_neutral_options(base, args)
    elif base == "go":
        args = [a for a in args if a != "./..." and not _GO_FLAGS.fullmatch(a)]
    elif base == "vitest" and args[:1] == ["run"]:
        args = args[1:]
    elif base == "unittest" and args[:1] == ["discover"]:
        args = args[1:]
    if args[:1] == ["--"]:
        args = args[1:]
    if args:
        flag, _, value = args[0].partition("=")
        if not flag.startswith("-") or (
            flag in _FILTERS.get(base, ()) and (value or len(args) > 1)
        ):
            return Coverage.TARGETED, None
    return Coverage.UNKNOWN, None


@dataclass(frozen=True)
class Verification:
    """A known no-op cannot earn credit. Unknown syntax retains exact matching."""

    eligible: bool
    coverage: Coverage = Coverage.UNKNOWN
    suite: tuple[str, ...] | None = None
    requirements: tuple[str, ...] = ()


def _execution_options(argv):
    """Keep requested behavior separate from test selection and reporting flags."""
    base = PurePosixPath(argv[0]).name
    if base == "go":
        for option in argv[2:]:
            if option in {"-race", "-cover"} or option.startswith("-count="):
                yield option
    elif base == "dotnet":
        args = iter(argv[2:])
        for option in args:
            if option in {"-c", "--configuration"}:
                yield "configuration=" + next(args, "")
            elif option == "--no-restore":
                yield option
    elif base in JAVA_TOOLS:
        if "clean" in argv[1:]:
            yield "clean"
        if "--offline" in argv or (base in {"mvn", "mvnw"} and "-o" in argv):
            yield "--offline"


def classify(argv, php=""):
    """One decision for command eligibility, target breadth and required behavior."""
    if non_execution(argv):
        return Verification(False)
    breadth, suite = coverage(argv, php)
    # Filtered/unknown runs already retain their original argument fingerprints.
    options = _execution_options(argv) if suite else ()
    return Verification(True, breadth, suite, tuple(sorted({_scope_hash([v]) for v in options})))


def satisfies_execution(actual, required):
    """A stronger run may cover a plain request. The reverse is unsafe."""
    return set((required or {}).get("execution", ())).issubset((actual or {}).get("execution", ()))


def requirement(command, root=None, *, selection=()):
    """Local suite key. Also check satisfies_execution before crediting an alternative."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if non_execution(argv):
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
    if base == "npm":
        # This key compares requested command spellings. Effective workspace
        # scope is captured separately when a command is dispatched.
        script = package_script(argv, selection)
        if not script or not script.test:
            return None
        # An equivalent generated check may use another npm alias for the
        # identical selection. This does not make it a full run.
        return _scope_hash([adapter.name, npx, *script.canonical(base)])
    suite = classify(argv, PurePosixPath(base).name if argv[0] == "php" else "").suite
    return _scope_hash([adapter.name, npx, *suite]) if suite else None


def default_mode(command, request):
    """Respect user-named runners, including wrapper paths and aliases."""
    if not requirement(command):
        return "exact"
    if re.search(r"(?i)(?<!\w)" + RUNNER_PATTERN, request) or command in request:
        return "exact"
    return "equivalent"
