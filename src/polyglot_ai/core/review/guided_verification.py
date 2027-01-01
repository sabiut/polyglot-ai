"""Suggest commands from a committed tree, without executing it or replaying model text."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shlex
import shutil
import tomllib
from dataclasses import dataclass, field, replace
from enum import IntEnum
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

import yaml

from . import (
    compose_checks,
    env_template,
    execution_checks,
    loop_verification,
    npm_settings,
    published,
    verification_environment as environment,
)


class Level(IntEnum):
    QUICK = 0
    RECOMMENDED = 1
    FULL = 2


@dataclass(frozen=True)
class Check:
    title: str
    command: str
    directory: str = "."
    level: Level = Level.RECOMMENDED
    needs: tuple[str, ...] = ()
    problem: str = ""
    reviewed: bool = False
    cleanup: str = ""
    setup: bool = False
    custom: bool = False
    # Only generated Node binaries may search up to their declared owner.
    bin_root: str | None = None
    members: tuple[str, ...] = ()
    inputs: environment.Inputs = environment.Inputs()
    prepare: bool = False
    disposable: bool = False
    required_isolation: int = 0
    notes: tuple[str, ...] = ()

    @classmethod
    def manual(cls, text):
        text = text.strip()
        launch = execution_checks.local_execution(text)
        installer = launch.argv in _INSTALL_ARGV
        if launch.npm:
            installer = "--" not in launch.argv and npm_settings.is_install(launch.npm)
        return cls(
            "Custom command",
            text,
            custom=True,
            setup=installer and launch.package is not None,
        )

    @property
    def key(self):
        # Keep root retries compatible. A command in a different package
        # must never resolve this package's outstanding failure.
        if self.directory == ".":
            return self.command
        return self.directory + "\0" + self.command


@dataclass(frozen=True)
class Plan:
    detected: tuple[str, ...]
    checks: tuple[Check, ...]
    notes: tuple[str, ...]


def _text(path):
    if path.is_file() and path.stat().st_size <= 512 * 1024:
        return path.read_text(encoding="utf-8-sig", errors="replace")
    return ""


def _package(path):
    """An absent manifest is valid at a pnpm root. Never guess through unreadable JSON."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return {}
    if size > 512 * 1024:
        raise ValueError("package.json exceeds the inspection limit")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("invalid package.json")
    return data


def _program(command):
    return shlex.split(command)[0]


def _python_tests(folder, files, manifest):
    """A generic tests directory or a linter's pyproject is not a test suite."""
    tools = manifest.get("tool")
    if isinstance(tools, dict) and isinstance(tools.get("pytest"), dict):
        return True
    if files & {"pytest.ini", "conftest.py", ".pytest.ini"}:
        return True

    def test_file(name):
        if folder.name == "scripts" and name == "smoke_test.py":
            # The parent owns this application check. In a Compose project
            # it must not reappear as a standalone pytest package.
            return False
        return name.endswith(".py") and (
            name.startswith("test_")
            or name.endswith("_test.py")
            or name in {"test.py", "tests.py", "conftest.py"}
        )

    if any(map(test_file, files)):
        return True
    for path, dirs, names in os.walk(folder / "tests"):
        if len(Path(path).relative_to(folder).parts) >= 4:
            dirs.clear()
        if any(map(test_file, names)):
            return True
    return False


_MANAGERS = {
    "pnpm": ({"pnpm-lock.yaml"}, "pnpm install --frozen-lockfile"),
    "yarn": ({"yarn.lock"}, "yarn install --frozen-lockfile"),
    "bun": ({"bun.lock", "bun.lockb"}, "bun install --frozen-lockfile"),
    "npm": ({"package-lock.json", "npm-shrinkwrap.json"}, "npm ci"),
}


_INSTALL_COMMANDS = (
    {cmd for _, cmd in _MANAGERS.values()}
    | {f"{manager} install" for manager in _MANAGERS}
    | {"composer install --no-interaction", "dotnet restore"}
)
_INSTALL_ARGV = {tuple(shlex.split(cmd)) for cmd in _INSTALL_COMMANDS}


@dataclass
class _Workspace:
    project: _Project
    patterns: list | None
    manager: str
    locked: bool
    setup: Check | None = None
    members: list[str] = field(default_factory=list)

    def install(self, member, level):
        if self.setup is None:
            if not self.locked:
                member.notes.append(
                    f"No lockfile in {self.project.directory}. Dependency versions may change."
                )
            cmd = _MANAGERS[self.manager][1] if self.locked else f"{self.manager} install"
            self.setup = self.project.add("Install Node.js dependencies", cmd, level, setup=True)
            # The owner may already have been visited before its first runnable child.
            if member is not self.project:
                member.checks.append(self.setup)
        return self.setup


def _workspace(project, package, owners):
    """Resolve membership before choosing a manager. Never mix package managers."""
    files = project.files
    if any(
        parent in owners and owners[parent].patterns is None for parent in project.folder.parents
    ):
        raise ValueError("unreadable workspace")
    locks = {name for name, (names, _) in _MANAGERS.items() if files & names}
    hints = locks.copy()
    if declared := str(package.get("packageManager", "")).split("@")[0]:
        hints.add(declared)
    if "pnpm-workspace.yaml" in files:
        hints.add("pnpm")
    if "pnpm-workspace.yaml" in files or "workspaces" in package:
        # Keep an unreadable boundary so its children cannot silently fall back to npm.
        owners[project.folder] = _Workspace(project, None, "", False)
        manager = next(iter(hints), "npm")
        if "pnpm-workspace.yaml" in files:
            data = yaml.safe_load(_text(project.folder / "pnpm-workspace.yaml"))
            if not isinstance(data, dict):
                raise ValueError("invalid pnpm workspace")
            patterns = npm_settings.workspace_patterns(
                {"workspaces": data.get("packages", ["**"])}, manager="pnpm"
            )
        else:
            patterns = npm_settings.workspace_patterns(package, manager=manager)
        if not patterns and (manager != "npm" or len(hints) > 1):
            raise ValueError("empty workspace")
        if not patterns:
            # A valid empty npm list declares no members. Do not leave the
            # provisional unreadable boundary blocking independent children.
            owners.pop(project.folder)
    else:
        patterns = []
    owner = None
    if not patterns:
        # An empty list declares no children. It says nothing about this
        # package's membership in an enclosing workspace.
        parent = npm_settings.workspace_owner(
            project.folder,
            ((path, owners[path].patterns) for path in project.folder.parents if path in owners),
        )
        if parent is not None:
            owner = owners[parent]
            hints.add(owner.manager)
    if len(hints) > 1 or hints - _MANAGERS.keys():
        return None
    if owner:
        owner.members.append(project.directory)
        return owner
    manager = next(iter(hints), "npm")
    workspace = _Workspace(project, patterns, manager, bool(locks))
    if patterns:
        owners[project.folder] = workspace
    return workspace


class _Project:
    """One package. Prerequisites refer only to earlier rows, never display labels."""

    def __init__(self, folder, directory, evidence, outstanding):
        self.folder = folder
        self.directory = directory
        self.evidence = evidence
        self.outstanding = outstanding
        self.files = {p.name for p in folder.iterdir() if p.is_file()}
        self.names = []
        self.checks = []
        self.notes = []

    def passed(self, command):
        return execution_checks._check_identity(self.directory, command) in self.evidence

    def preferred(self, variants):
        for command in variants:
            if published.command_key(Check("", command, self.directory).key) in self.outstanding:
                return command
        return next((v for v in variants if self.passed(v)), variants[0])

    def add(
        self,
        title,
        command,
        level=Level.RECOMMENDED,
        *,
        needs=(),
        setup=False,
        generated=False,
        bin_root=None,
        inputs=environment.Inputs(),
        cleanup="",
        problem="",
    ):
        program = _program(command)
        if not generated:
            if "/" in program:
                found = (self.folder / program).is_file()
            else:
                found = shutil.which(program)
            if not found:
                problem = f"Install {program} or add it to PATH."
        problem = problem or published.command_problem(self.folder, command)
        if not problem and any(step.problem for step in needs):
            problem = "Resolve the missing prerequisite first."
        step = Check(
            title,
            command,
            self.directory,
            level,
            tuple(s.key for s in needs),
            problem,
            self.passed(command),
            cleanup,
            setup,
            bin_root=bin_root,
            inputs=inputs,
        )
        self.checks.append(step)
        return step

    def python(self, root):
        django = "manage.py" in self.files
        smoke = (self.folder / "scripts/smoke_test.py").is_file()
        if smoke and self.files.intersection(compose_checks._DEFAULT_FILES):
            self.notes.append(
                "Review the smoke script manually. Its Docker project and endpoints cannot be isolated automatically."
            )
            smoke = False
        try:
            manifest = tomllib.loads(_text(self.folder / "pyproject.toml"))
        except (ValueError, RecursionError):
            manifest = {}
        project = manifest.get("project", {})
        extras = project.get("optional-dependencies", {}) if isinstance(project, dict) else {}
        pytest = _python_tests(self.folder, self.files, manifest)
        if not (
            django
            or pytest
            or smoke
            or project
            or self.files & {"requirements.txt", "setup.py"}
            or manifest
            and (
                any(n.endswith(".py") for n in self.files)
                or any((self.folder / "src").glob("*.py"))
            )
        ):
            return
        self.names.append("Django" if django else "Python")
        python = "python" if shutil.which("python") else "python3"
        quick = "manage.py" if django else "src" if (self.folder / "src").is_dir() else "."
        self.add("Check Python syntax", f"{python} -m compileall -q {quick}", Level.QUICK)
        if not (pytest or django or smoke):
            return
        installs = []
        if "requirements.txt" in self.files:
            installs.append("-r requirements.txt")
        if "requirements-dev.txt" in self.files:
            installs.append("-r requirements-dev.txt")
        if isinstance(extras, dict) and (
            extra := next((k for k in ("test", "tests", "dev") if k in extras), "")
        ):
            installs.append(f".[{extra}]")
        elif not installs and (project or "setup.py" in self.files):
            installs.append(".")
        if pytest and not django and (installs or not shutil.which("pytest")):
            installs.append("pytest")
        needs = []
        if installs:
            venv = self.add(
                "Create an isolated Python environment",
                f"{python} -m venv .polyglot-venv",
                setup=True,
                problem="Reserved verification directory already exists."
                if (self.folder / ".polyglot-venv").exists()
                else "",
            )
            python = ".polyglot-venv/" + ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            needs = [
                self.add(
                    "Install Python dependencies",
                    f"{python} -m pip install " + " ".join(installs),
                    needs=[venv],
                    setup=True,
                    generated=True,
                )
            ]
        if django:
            inputs = environment.django(root, self.folder)
            self.add(
                "Check Django configuration",
                f"{python} manage.py check",
                inputs=inputs,
                needs=needs,
                generated=bool(needs),
            )
            self.add(
                "Run Django tests",
                f"{python} manage.py test",
                inputs=inputs,
                needs=needs,
                generated=bool(needs),
            )
            self.notes.append("Django may require database access and environment settings.")
        elif pytest:
            variants = [f"{python} -m pytest -q", f"{python} -m pytest"]
            if not needs:
                variants.extend(
                    ["pytest -q", "pytest", "python3 -m pytest -q", "python3 -m pytest"]
                )
            cmd = self.preferred(variants)
            self.add("Run Python tests", cmd, needs=needs, generated=bool(needs))
        if smoke:
            self.add(
                "Run application smoke test",
                f"{python} scripts/smoke_test.py",
                Level.FULL,
                needs=needs,
                generated=bool(needs),
            )
            self.notes.append(
                "Smoke tests may start services or contact running applications. Use disposable data."
            )

    def node(self, owners):
        if not self.files & {"package.json", "pnpm-workspace.yaml"}:
            return
        try:
            package = _package(self.folder / "package.json")
        except (OSError, ValueError, RecursionError):
            owners[self.folder] = _Workspace(self, None, "", False)
            self.notes.append(
                f"Cannot read {self.directory}/package.json. Check its JSON and the 512 KiB limit. "
                "Automatic Node.js setup is unavailable here and in child packages."
            )
            return
        scripts = package.get("scripts")
        names = (
            {k for k, v in scripts.items() if isinstance(v, str) and v.strip()}
            if isinstance(scripts, dict)
            else set()
        )
        self.names.append("Node.js")
        for dep, label in (
            ("react", "React"),
            ("next", "Next.js"),
            ("vue", "Vue"),
            ("@playwright/test", "Playwright"),
        ):
            if any(
                isinstance(package.get(k), dict) and dep in package[k]
                for k in ("dependencies", "devDependencies")
            ):
                self.names.append(label)
        workspace = _workspace(self, package, owners)
        if not workspace:
            self.notes.append(
                f"{self.directory} has conflicting package manager settings. Choose a custom command."
            )
            return
        manager = workspace.manager
        self.names.append(manager)
        for entry in (
            "index.js",
            "server.js",
            "vite.config.js",
            "eslint.config.js",
            "src/index.js",
        ):
            if (self.folder / entry).is_file():
                self.add("Check JavaScript syntax", f"node --check {entry}", Level.QUICK)
                break
        targets = [
            ("test", "Run Node.js tests", Level.RECOMMENDED),
            ("test:unit", "Run unit tests", Level.RECOMMENDED),
            ("lint", "Lint application code", Level.RECOMMENDED),
            ("build", "Build application", Level.FULL),
            ("test:integration", "Run integration tests", Level.FULL),
            ("test:e2e", "Run browser tests", Level.FULL),
            ("e2e", "Run end-to-end tests", Level.FULL),
        ]
        available = [(key, label, level) for key, label, level in targets if key in names]
        playwright = (
            any(n.startswith("playwright.config.") for n in self.files)
            and "Playwright" in self.names
        )
        if not available and not playwright:
            if not workspace.patterns:
                self.notes.append(
                    f"No standard test or build scripts found in {self.directory}/package.json."
                )
            return
        setup = workspace.install(self, min((t[2] for t in available), default=Level.FULL))
        for key, label, level in available:
            cmd = f"{manager} run {key}"
            if key == "test" and manager != "bun":
                cmd = self.preferred([f"{manager} test", cmd])
            self.add(label, cmd, level, needs=[setup])
        if playwright and not names & {"test:e2e", "e2e"}:
            self.add(
                "Run Playwright browser tests",
                "node_modules/.bin/playwright test",
                Level.FULL,
                needs=[setup],
                generated=True,
                bin_root=workspace.project.directory,
            )
        if playwright or names & {"test:e2e", "e2e"}:
            self.notes.append(
                "Browser tests may need installed browsers and a running test server."
            )

    def other(self):
        if "composer.json" in self.files:
            laravel = "artisan" in self.files
            self.names.append("Laravel" if laravel else "PHP")
            self.add(
                "Check Composer configuration", "composer validate --no-check-publish", Level.QUICK
            )
            if (
                laravel
                or self.files & {"phpunit.xml", "phpunit.xml.dist"}
                or (self.folder / "tests").is_dir()
            ):
                install = self.add(
                    "Install PHP dependencies", "composer install --no-interaction", setup=True
                )
                self.add(
                    "Run PHP tests",
                    "php artisan test" if laravel else "php vendor/bin/phpunit",
                    needs=[install],
                    inputs=environment.Inputs(("APP_KEY",))
                    if laravel
                    and re.search(
                        r"""env\(\s*['"]APP_KEY['"]\s*\)""", _text(self.folder / "config/app.php")
                    )
                    else environment.Inputs(),
                )
        if "pom.xml" in self.files:
            self.names.append("Maven")
            mvn = "./mvnw" if "mvnw" in self.files and os.name != "nt" else "mvn"
            self.add("Validate Maven project", f"{mvn} validate", Level.QUICK)
            self.add("Run Java tests", f"{mvn} test")
            self.add("Verify integration tests", f"{mvn} verify", Level.FULL)
        if self.files & {"build.gradle", "build.gradle.kts"}:
            self.names.append("Gradle")
            gradle = "./gradlew" if "gradlew" in self.files and os.name != "nt" else "gradle"
            self.add("Run Java tests", f"{gradle} test")
            self.add("Run Gradle checks", f"{gradle} check", Level.FULL)
        if "go.mod" in self.files:
            self.names.append("Go")
            self.add("Check Go dependencies", "go mod verify", Level.QUICK)
            self.add("Run Go tests", "go test ./...")
            self.add("Run Go race detector", "go test -race ./...", Level.FULL)
        solutions = [f for f in self.files if f.endswith((".sln", ".slnx"))]
        projects = solutions or [
            f for f in self.files if f.endswith((".csproj", ".fsproj", ".vbproj"))
        ]
        if projects:
            self.names.append(".NET")
            if len(projects) == 1:
                restore = self.add("Restore .NET dependencies", "dotnet restore", setup=True)
                self.add("Run .NET tests", "dotnet test --no-restore", needs=[restore])
            else:
                self.notes.append(
                    f"Several .NET targets in {self.directory}. Specify a target in a custom command."
                )


def _isolated_services(doc):
    """Accept only ordinary project-scoped resources and local image builds."""
    if not isinstance(doc, dict) or doc.keys() - {
        "name",
        "version",
        "services",
        "volumes",
        "networks",
    }:
        return {}
    services = doc.get("services")
    if not isinstance(services, dict):
        return {}
    for kind in ("volumes", "networks"):
        resources = doc.get(kind, {})
        if not isinstance(resources, dict) or any(v not in (None, {}) for v in resources.values()):
            return {}
    for name, spec in services.items():
        if not isinstance(name, str) or not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]*", name):
            return {}
        if not isinstance(spec, dict) or spec.keys() - {
            "image",
            "build",
            "command",
            "working_dir",
            "environment",
            "depends_on",
            "volumes",
            "networks",
            "healthcheck",
            "restart",
            "ports",
            "expose",
            "user",
            "init",
            "shm_size",
        }:
            return {}
        if not isinstance(spec.get("volumes", []), list):
            return {}
        for mount in spec.get("volumes", []):
            if not isinstance(mount, str) or not re.fullmatch(
                r"[A-Za-z0-9][\w.-]*:/[\w./-]+(?::ro)?", mount
            ):
                return {}
            if mount.partition(":")[0] not in doc.get("volumes", {}):
                return {}
        if "build" in spec:
            # Don't retag a user image, use an outside context or inherit an override.
            if "image" in spec or _context(spec) is None:
                return {}
    return services


def _context(spec):
    build = spec.get("build")
    if isinstance(build, dict) and build.keys() <= {"context", "dockerfile"}:
        dockerfile = build.get("dockerfile", "Dockerfile")
        if not isinstance(dockerfile, str) or not re.fullmatch(r"[\w.-]+", dockerfile):
            return None
        build = build.get("context", ".")
    if (
        isinstance(build, str)
        and re.fullmatch(r"[\w./-]+", build)
        and not build.startswith("/")
        and ".." not in build.split("/")
    ):
        return Path(build)
    return None


def _compose(project, root):
    manifests = compose_checks._manifest_paths(root, project.folder, [])
    manifest = manifests[0]
    project.names.append("Docker Compose")
    prefix = "docker compose -p polyglot-check-SESSION " + " ".join(
        f"-f {m.name}" for m in manifests
    )
    example = project.folder / ".env.example"
    if (
        example.is_file()
        and example.stat().st_size <= env_template.MAX_BYTES
        and env_template.clean(env_template.validate(example.read_bytes()))
    ):
        prefix += " --env-file .env.example"
    inputs = environment.compose(
        manifests, example if "--env-file" in prefix else project.folder / ".env"
    )
    if inputs.uncertain:
        project.notes.append(
            f"[{project.directory}] Some Compose settings could not be inspected. "
            "Temporary credentials cover only recognized names. Check inherited settings before running."
        )
    config = project.add(
        "Validate Compose configuration", prefix + " config --quiet", Level.QUICK, inputs=inputs
    )
    try:
        services = (
            _isolated_services(compose_checks._manifest(root, manifest))
            if len(manifests) == 1
            else {}
        )
    except (ValueError, yaml.YAMLError, RecursionError):
        services = {}
    offered = False
    for name, spec in services.items():
        context = _context(spec)
        if context is None or any(
            other != name and service.get("ports") for other, service in services.items()
        ):
            continue
        source = project.folder / context
        build = spec["build"]
        dockerfile = (
            build.get("dockerfile", "Dockerfile") if isinstance(build, dict) else "Dockerfile"
        )
        if not (source / dockerfile).is_file():
            continue
        try:
            stage = compose_checks._image_stage(root, source, {"dockerfile": dockerfile})
            if not stage or stage[1]:
                # A non-empty ENTRYPOINT can consume the test argv without launching it.
                continue
            if (source / "manage.py").is_file():
                command = "python manage.py test"
            elif (source / "artisan").is_file():
                command = "php artisan test"
            elif _python_tests(
                source,
                {p.name for p in source.iterdir() if p.is_file()},
                tomllib.loads(_text(source / "pyproject.toml")),
            ):
                command = "python -m pytest -q"
            else:
                continue
        except (OSError, ValueError, TypeError, RecursionError):
            continue
        project.add(
            f"Test {name} in a new Compose project",
            prefix + f" run --rm --build -T {name} {command}",
            Level.FULL,
            needs=[config],
            inputs=inputs,
            cleanup=prefix + " down --volumes --remove-orphans --rmi local",
        )
        offered = True
    if offered:
        project.notes.append(
            "SESSION is a fresh project ID. After testing, Compose removes its containers, networks and volumes."
        )
    else:
        project.notes.append(
            "Only Compose configuration is suggested. No supported isolated test service was found."
        )


def discover(root: Path, evidence=(), outstanding=()) -> Plan:
    """Read the exported tree only. Never invoke scripts or evaluate a manifest."""
    detected, checks, notes = [], [], []
    python_roots = set()
    solution_roots = set()
    owners = {}
    root = root.resolve()
    for base, dirs, files in os.walk(root):
        folder = Path(base)
        directory = folder.relative_to(root).as_posix()
        dirs[:] = sorted(
            d
            for d in dirs
            if re.fullmatch(r"@?[\w][\w. -]*", d)
            and d not in {"vendor", "node_modules", "dist", "target", "build", "__pycache__"}
        )
        if len(folder.relative_to(root).parts) >= 4:
            dirs.clear()
        if not files and "tests" not in dirs and "scripts" not in dirs:
            continue
        project = _Project(folder, directory, evidence, outstanding)

        def inspect(label, detect, *args):
            try:
                detect(*args)
            except (OSError, ValueError, TypeError, RecursionError, yaml.YAMLError):
                project.notes.append(
                    f"Could not fully inspect {label} in {directory}. Check its configuration."
                )

        if project.files.intersection(compose_checks._DEFAULT_FILES):
            inspect("Compose", _compose, project, root)
        # A tests/ directory or a test_*.py module inside an existing package
        # is evidence for that package, not a second independent project.
        if not python_roots.intersection(folder.parents) or project.files & {
            "pyproject.toml",
            "manage.py",
            "requirements.txt",
            "setup.py",
            "pytest.ini",
        }:
            inspect("Python", project.python, root)
            if "Python" in project.names or "Django" in project.names:
                python_roots.add(folder)
        inspect("Node.js", project.node, owners)
        if solution_roots.intersection(folder.parents):
            project.files = {
                name
                for name in project.files
                if not name.endswith((".csproj", ".fsproj", ".vbproj"))
            }
        if any(name.endswith((".sln", ".slnx")) for name in project.files):
            solution_roots.add(folder)
        inspect("project files", project.other)
        if not project.names and not project.notes:
            continue
        if project.names:
            try:
                if note := environment.template_note(folder, directory):
                    project.notes.append(note)
            except OSError:
                project.notes.append(f"Check the example settings in {directory}.")
        detected.extend(project.names)
        checks.extend(replace(step, notes=tuple(project.notes)) for step in project.checks)
        notes.extend(project.notes)
        if len(checks) >= 80 or len(notes) >= 40:
            notes.append("Large project. Only the first packages are shown.")
            break
    members = {w.setup.key: tuple(w.members) for w in owners.values() if w.setup}
    checks = execution_plan(
        replace(s, members=members[s.key]) if s.key in members else s for s in checks
    )
    # A workspace can list a build-only package before a package with unit tests.
    levels = {s.key: s.level for s in checks}
    for step in reversed(checks):
        for key in step.needs:
            levels[key] = min(levels[key], levels[step.key])
    checks = tuple(replace(s, level=levels[s.key]) for s in checks)
    return Plan(tuple(dict.fromkeys(detected)), checks, tuple(dict.fromkeys(notes)))


def _uses_setup(setup, step):
    """Connect custom checks to compatible earlier installers in their own package."""
    if not setup.setup:
        return False
    install = execution_checks.local_execution(setup.command, setup.directory)
    check = execution_checks.local_execution(step.command, step.directory)
    if (
        install.package is None
        or check.package is None
        or (check.package != install.package and check.package not in setup.members)
    ):
        return False
    installer, program = install.argv[0], check.argv[0]
    if installer in _MANAGERS:
        # Shared Node launchers use local dependencies. Explicit package managers
        # and their own executors must not inherit another manager's install.
        if program in {"node", "nodejs", "npx"} or Path(program).parent == Path(
            "node_modules/.bin"
        ):
            return True
        return {"pnpx": "pnpm", "bunx": "bun"}.get(program, program) == installer

    def family(tool):
        if tool.startswith(("python", ".polyglot-venv/")) or tool == "pytest":
            return "python"
        return "composer" if tool == "php" else tool

    return family(installer) == family(program)


def execution_plan(steps):
    """One stable order for preview, dispatch and recovery. Never add an unselected command."""

    def phase(step):
        if step.custom:
            return 2
        return 0 if step.command.startswith("docker compose ") else 1

    ordered = sorted(steps, key=phase)
    by_key = {s.key: s for s in ordered}
    if len(by_key) != len(ordered):
        raise ValueError("Duplicate verification command")
    planned = {}
    visiting = set()

    def visit(step):
        if step.key in planned:
            return
        if step.key in visiting:
            raise ValueError("Circular verification prerequisites")
        visiting.add(step.key)
        if step.custom and not step.setup:
            # Custom root checks can depend on selected setup, never on a
            # different package or an arbitrary earlier custom command.
            setup = tuple(s.key for s in planned.values() if _uses_setup(s, step))
            step = replace(step, needs=tuple(dict.fromkeys(step.needs + setup)))
        for key in step.needs:
            if key in by_key:
                parent = by_key[key]
                if phase(parent) > phase(step):
                    raise ValueError("Invalid verification phase")
                visit(parent)
        visiting.remove(step.key)
        planned[step.key] = step

    for step in ordered:
        visit(step)
    return tuple(planned.values())


def setup_links(steps):
    """Ordered, transitive prerequisites actually linked in this execution plan."""
    prior = []
    links = {}
    for step in steps:
        required = set(step.needs)
        for key in step.needs:
            required.update(links.get(key, ()))
        if required:
            links[step.key] = tuple(key for key in prior if key in required)
        prior.append(step.key)
    return links


def blocked_by_setup(step, links, unsuccessful):
    """A selected check stays blocked by a failed prerequisite even after Stop."""
    return not step.problem and any(key in unsuccessful for key in links.get(step.key, ()))


def missing_setup(steps, links):
    """A retry must depend on the saved prerequisites, in the same order."""
    actual = setup_links(steps)
    for step in steps:
        required = links.get(published.command_key(step.key), ())
        if required:
            earlier = (published.command_key(k) for k in actual.get(step.key, ()))
            if any(key not in earlier for key in required):
                return True
    return False


def notes_for(steps):
    return tuple(dict.fromkeys(note for step in steps for note in step.notes))


def _minimum(step, pending):
    return step.required_isolation | getattr(pending, "isolation", {}).get(
        published.command_key(step.key), 0
    )


def isolation_problem(steps, pending=()):
    """Retry permissions are fresh, but the previous isolation is a minimum."""
    missing = 0
    for step in steps:
        minimum = _minimum(step, pending)
        available = environment.isolation(replace(step, prepare=True, disposable=True))
        if minimum & ~available:
            return "This retry needs the original generated check and its temporary environment. Reopen verification."
        missing |= minimum & ~environment.isolation(step)
    choices = []
    if missing & environment.TEMPORARY:
        choices.append("temporary test credentials")
    if missing & environment.DISPOSABLE:
        choices.append("disposable PostgreSQL")
    return "Confirm " + " and ".join(choices) + " again to retry." if choices else ""


def matching_steps(steps, outstanding, *, preview=False):
    """Intersect the selected checks with current failures and known prerequisites."""
    links = outstanding if isinstance(outstanding, dict) else {}
    steps = execution_plan(steps)
    needed = {s.key for s in steps if published.command_key(s.key) in outstanding}
    allowed = {published.command_key(s.key): s.key for s in steps if s.setup}
    if not preview and (missing_setup(steps, links) or isolation_problem(steps, links)):
        return ()
    selected = {published.command_key(key) for key in needed}
    for fingerprint, dependencies in links.items():
        if preview or fingerprint in selected:
            needed.update(allowed[key] for key in dependencies if key in allowed)
    for step in reversed(steps):
        if step.key in needed:
            if step.custom:
                # Reconstructing a typed command must not authorize unrelated setup.
                continue
            needed.update(step.needs)
    return tuple(
        replace(s, required_isolation=_minimum(s, links)) if preview else s
        for s in steps
        if s.key in needed
    )


def restore_order(steps, pending):
    """Merge recorded installer sequences before preview, without adding permissions."""
    installers = {published.command_key(s.key): s for s in steps if s.setup}
    order = TopologicalSorter()
    for sequence in pending.values():
        previous = None
        for key in sequence:
            if key in installers:
                if previous is not None:
                    order.add(key, previous)
                previous = key
    try:
        keys = list(order.static_order())
    except CycleError:
        # Conflicting records still have to pass missing_setup individually.
        return steps
    reordered = iter(installers[key] for key in keys)
    affected = {installers[key].key for key in keys}
    return tuple(next(reordered) if step.key in affected else step for step in steps)


async def suggest(root, sha, state=None, *, recovery=()):
    evidence = (
        {c["identity"] for c in loop_verification.current(state) if c.get("identity")}
        if state
        else set()
    )
    pending = published.retry_plan(state.shipped) if state else recovery
    outstanding = set(pending)
    if isinstance(pending, dict):
        for prerequisites in pending.values():
            outstanding.update(prerequisites)
    async with published.clean_workspace(root, sha) as folder:
        plan = await asyncio.to_thread(discover, folder, evidence, outstanding)
        if isinstance(pending, dict) and pending:
            # A standard root installer may have been entered manually in a
            # project that has only custom scripts. Restore only an exact match.
            missing = set(outstanding)
            missing.difference_update(published.command_key(s.key) for s in plan.checks)
            setup = _Project(folder, ".", evidence, outstanding)
            for cmd in sorted(_INSTALL_COMMANDS):
                if published.command_key(cmd) in missing:
                    setup.add("Restore earlier setup", cmd, setup=True)
            ordered = restore_order((*plan.checks, *setup.checks), pending)
            plan = replace(plan, checks=execution_plan(ordered))
    if state is None:
        selected = matching_steps(plan.checks, recovery, preview=True)
        return Plan(plan.detected, selected, notes_for(selected) if selected else plan.notes)
    return plan


def retry_steps(steps, results):
    """Rebuild the attempted subset in the same order, including its prerequisites."""
    status_by_key = {step.key: status for step, status in zip(steps, results, strict=True)}
    needed = {
        key
        for key, status in status_by_key.items()
        if status in {"failed", "blocked", "incomplete"}
    }
    ordered = execution_plan(steps)
    links = setup_links(ordered)
    for step in ordered:
        if status_by_key[step.key] == "skipped" and blocked_by_setup(step, links, needed):
            needed.add(step.key)
    for step in reversed(ordered):
        if step.key in needed:
            needed.update(step.needs)
    return tuple(
        replace(
            step,
            prepare=False,
            disposable=False,
            required_isolation=step.required_isolation | environment.isolation(step),
        )
        for step in ordered
        if step.key in needed
    )


def guidance(step, outcome):
    if goals := getattr(outcome, "failed_goals", ()):
        if published.UNKNOWN_ASSERTION in goals:
            return published.UNREADABLE_EVIDENCE
        return "Retry this check and confirm all required assertions together · " + ", ".join(goals)
    if outcome == "blocked":
        return "Check the required environment settings and services before retrying."
    if outcome == "incomplete":
        return "Check test discovery, skipped tests and dry-run options. Retry this check."
    if outcome != "failed":
        return ""
    if step.setup:
        return "Check the package manager, lockfile and network access. Retry setup with its tests."
    if step.command.startswith("docker compose"):
        return "Check Docker, the Compose plugin, service configuration and required variables."
    if "browser" in step.title.lower():
        return "Check browser installation and test server settings before retrying."
    return "Reproduce this command locally with the same dependencies. Retry the same check after resolving the failure."


def _workspace_command(folder, cwd, step):
    """Resolve a generated local binary after install, without changing its logical key."""
    owner = folder / step.bin_root
    if not owner.is_relative_to(folder) or not cwd.is_relative_to(owner):
        return None
    program, *args = shlex.split(step.command)
    if Path(program).parent != Path("node_modules/.bin"):
        return None
    directory = cwd
    while True:
        binary = directory / program
        if os.name == "nt":
            binary = binary.with_suffix(".cmd")
        if binary.exists() or binary.is_symlink():
            if not binary.is_file() or not binary.resolve(strict=True).is_relative_to(owner):
                return None
            # Relative on POSIX to keep the temporary path out of the command.
            # Windows resolves executables against the parent's cwd.
            path = binary if os.name == "nt" else Path(os.path.relpath(binary, cwd))
            return shlex.join([path.as_posix(), *args])
        if directory == owner:
            return None
        directory = directory.parent


class _Verification:
    """One owner for dispatch, durable results and progress across both execution paths."""

    def __init__(self, steps, progress, record):
        self.steps = steps
        self.progress = progress
        self.record = record
        self.links = setup_links(steps)
        self.results = {}

    def show(self, index, status, note=""):
        if self.progress:
            self.progress(index, status, note)

    async def dispatch(self, index, command, *, single=False):
        # Single commands export their workspace inside clean_check. That
        # path signals CheckInterrupted only after the final confirmation.
        try:
            return await command
        except asyncio.CancelledError as error:
            if single and not isinstance(error, published.CheckInterrupted):
                self.show(index, "skipped", "Verification stopped before launch.")
            else:
                await self.finish(
                    index,
                    "incomplete",
                    "Verification was interrupted. Retry this check with its prerequisites.",
                )
            raise

    async def finish(self, index, result, hint=""):
        step = self.steps[index]
        blocked = ()
        if result != "passed":
            blocked = tuple(
                (child.key, self.links[child.key], environment.isolation(child))
                for child in self.steps
                if blocked_by_setup(child, self.links, {step.key})
            )
        outcome = published.CheckOutcome(
            result,
            getattr(result, "failed_goals", ()),
            getattr(result, "passed_goals", ()),
            hint=getattr(result, "hint", ""),
            isolation=environment.isolation(step),
            blocked=blocked,
        )

        # A completed check owns its result, even if Stop arrives while
        # SQLite is saving it. Never replay a write or replace a failure
        # with "skipped". Limit the shutdown wait for an unresponsive store.
        write = asyncio.create_task(self.record(step.key, outcome))
        interrupted = None
        try:
            try:
                saved = await asyncio.shield(write)
            except asyncio.CancelledError as error:
                interrupted = error
                saved = await asyncio.wait_for(write, timeout=2)
            outcome = saved or outcome
            note = hint or getattr(result, "hint", "") or guidance(step, outcome)
        except (Exception, asyncio.CancelledError):
            if not write.done():
                write.cancel()
            self.results[step.key] = status = "incomplete" if result == "passed" else result
            self.show(index, status, "Could not confirm the saved result. Retry this check.")
            if interrupted:
                raise interrupted from None
            raise
        self.results[step.key] = outcome
        self.show(index, outcome, note)
        if interrupted:
            raise interrupted
        return note


async def run_single(root, sha, step, current, progress, record, stopped):
    """Use the same interruption and retry semantics for custom and legacy checks."""
    session = _Verification((step,), progress, record)
    session.show(0, "running")
    result = await session.dispatch(
        0,
        published.clean_check(root, sha, step.command, lambda: current() and not stopped()),
        single=True,
    )
    if result:
        note = await session.finish(0, result)
        if current():
            return note
    return ""


async def run(root, sha, steps, current, progress, record, stopped):
    """Run approved steps in order, including post-install binary validation."""
    steps = execution_plan(steps)
    if problem := isolation_problem(steps):
        raise published.NotRun(problem)
    verification = _Verification(steps, progress, record)
    results = verification.results
    projects = {}
    cleanup = {}
    session = environment.Session()
    by_key = {s.key: s for s in steps}

    async def teardown():
        for cwd, (index, command) in cleanup.items():
            try:
                overrides = session.credentials(steps[index])
                ok = (
                    await published.run_in_copy(
                        cwd, command, **({"test_environment": overrides} if overrides else {})
                    )
                    == "passed"
                )
            except (OSError, ValueError, RuntimeError, published.NotRun):
                ok = False
            if not ok:
                progress(
                    index,
                    results.get(steps[index].key, "skipped"),
                    f"Cleanup failed. Check Docker and run {command} in the same project directory.",
                )
        cleanup.clear()

    async with published.clean_workspace(root, sha) as folder:
        folder = folder.resolve()
        try:
            for i, step in enumerate(steps):
                # Tear down while manifests are still pristine. Host setup
                # and manually entered commands may rewrite them.
                if cleanup and (step.custom or not step.command.startswith("docker compose ")):
                    await teardown()
                if stopped() or not current():
                    progress(i, "skipped", "Verification stopped or the selected commit changed.")
                    continue
                if step.problem:
                    progress(i, "skipped", step.problem)
                    continue
                if any(results.get(key) != "passed" for key in step.needs):
                    parent = next(
                        (
                            by_key[k]
                            for k in step.needs
                            if k in by_key and results.get(k) != "passed"
                        ),
                        None,
                    )
                    progress(
                        i,
                        "skipped",
                        "A prerequisite did not pass."
                        + (" Retry " + parent.title + " first." if parent else ""),
                    )
                    continue
                cwd = folder / step.directory
                if not cwd.is_dir() or cwd.resolve() != cwd or not cwd.is_relative_to(folder):
                    progress(i, "skipped", "The package directory is unavailable.")
                    continue
                command = step.command
                if not step.custom and command.startswith(
                    "docker compose -p polyglot-check-SESSION "
                ):
                    project = projects.setdefault(cwd, secrets.token_hex(10))
                    command = command.replace("-SESSION ", f"-{project} ", 1)
                    if step.cleanup:
                        cleanup[cwd] = (i, step.cleanup.replace("-SESSION ", f"-{project} ", 1))
                hint = ""
                progress(i, "running", "")
                try:
                    if step.bin_root is not None:
                        command = _workspace_command(folder, cwd, step)
                    if not command:
                        hint = "Playwright was not found inside the installed workspace. Check the package dependencies and retry with setup."
                        result = "incomplete"
                    else:
                        overrides = session.credentials(step)
                        if step.disposable:
                            progress(i, "running", "Preparing temporary PostgreSQL…")
                            try:
                                # Setup may have changed the launcher or connection settings.
                                if (
                                    not step.inputs.module
                                    or environment.django(folder, cwd) != step.inputs
                                ):
                                    raise environment.Unavailable(
                                        "Django settings changed. Recheck the temporary database configuration."
                                    )
                                overrides.update(await session.database(step))
                            except (OSError, environment.Unavailable) as error:
                                hint = (
                                    str(error)
                                    if isinstance(error, environment.Unavailable)
                                    else "Could not prepare PostgreSQL. Check Docker and retry."
                                )
                            if stopped() or not current():
                                progress(
                                    i,
                                    "skipped",
                                    "Verification stopped or the selected commit changed.",
                                )
                                continue
                        if hint:
                            result = "blocked"
                        else:
                            result = await verification.dispatch(
                                i,
                                published.run_in_copy(
                                    cwd,
                                    command,
                                    inputs=step.inputs,
                                    copy_root=folder,
                                    **({"test_environment": overrides} if overrides else {}),
                                ),
                            )
                except published.NotRun:
                    if step.bin_root is None:
                        progress(
                            i,
                            "skipped",
                            "Could not start. Check that the tool and its prerequisites are installed.",
                        )
                        continue
                    hint = "Installed Playwright could not start. Check the local executable and retry with setup."
                    result = "incomplete"
                except asyncio.CancelledError:
                    if step.key not in results:
                        verification.show(i, "skipped", "Verification stopped before launch.")
                    raise
                except (ValueError, OSError, RuntimeError):
                    result = "incomplete"
                await verification.finish(i, result, hint)
        finally:
            try:
                await teardown()
            finally:
                for key, name in await session.close():
                    index = steps.index(by_key[key])
                    progress(
                        index,
                        results.get(key, "skipped"),
                        f"Confirm the original local Docker daemon before cleanup. Check docker --host {environment.LOCAL_DOCKER} ps -a --filter name={name} and remove the temporary container and its volumes if present.",
                    )
