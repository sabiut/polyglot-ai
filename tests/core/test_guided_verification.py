"""The screen and the runner share commit-bound commands and dependency edges."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from polyglot_ai.core.review import execution_checks, guided_verification as g, published
from polyglot_ai.core.review.loop import LoopConfig, LoopState


def files(root, entries):
    for name, content in entries.items():
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(content, encoding="utf-8")


def commit(root, entries):
    if not shutil.which("git"):
        pytest.skip("requires git")
    files(root, entries)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, text=True).strip()

    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=Tester", "-c", "user.email=t@example.org", "commit", "-qm", "snapshot")
    return git("rev-parse", "HEAD")


@pytest.mark.parametrize(
    "manifest,expected",
    [
        (
            {"manage.py": "", "requirements.txt": "Django"},
            ["-m venv", "pip install", "manage.py check", "manage.py test"],
        ),
        (
            {"pyproject.toml": "[project]\nname='pkg'", "tests/test_example.py": ""},
            ["-m venv", "pip install", "-m pytest"],
        ),
        (
            {"composer.json": "{}", "artisan": ""},
            ["composer validate", "composer install", "php artisan test"],
        ),
        (
            {"composer.json": "{}", "phpunit.xml": ""},
            ["composer install", "php vendor/bin/phpunit"],
        ),
        ({"pom.xml": ""}, ["mvn validate", "mvn test", "mvn verify"]),
        ({"build.gradle.kts": ""}, ["gradle test", "gradle check"]),
        ({"go.mod": ""}, ["go mod verify", "go test ./...", "go test -race ./..."]),
        ({"app.sln": "", "tests/app.csproj": ""}, ["dotnet restore", "dotnet test --no-restore"]),
    ],
)
def test_frameworks_and_setup_order(tmp_path, manifest, expected):
    files(tmp_path, manifest)
    checks = g.discover(tmp_path).checks
    assert checks and all(c.directory == "." for c in checks)
    assert len({c.key for c in checks}) == len(checks)
    positions = [next(i for i, c in enumerate(checks) if part in c.command) for part in expected]
    assert positions == sorted(positions)
    for i, step in enumerate(checks):
        assert set(step.needs) <= {c.key for c in checks[:i]}


@pytest.mark.parametrize(
    "lock,manager,install",
    [
        ("package-lock.json", "npm", "npm ci"),
        ("pnpm-lock.yaml", "pnpm", "pnpm install --frozen-lockfile"),
        ("yarn.lock", "yarn", "yarn install --frozen-lockfile"),
        ("bun.lock", "bun", "bun install --frozen-lockfile"),
    ],
)
def test_package_managers_no_script_contents(tmp_path, lock, manager, install):
    files(
        tmp_path,
        {
            "client/package.json": json.dumps(
                {
                    "dependencies": {"react": "1"},
                    "scripts": {
                        "test": "private-command",
                        "build": "private-command",
                        "test:e2e": "private-command",
                        "deploy": "private-command",
                    },
                }
            ),
            "client/" + lock: "",
        },
    )
    plan = g.discover(tmp_path)
    assert {"Node.js", "React", manager} <= set(plan.detected)
    assert "private-command" not in repr(plan) and "deploy" not in repr(plan)
    setup, test, build, browser = plan.checks
    assert setup.command == install
    assert all(c.directory == "client" and setup.key in c.needs for c in (test, build, browser))
    assert test.level == g.Level.RECOMMENDED and browser.level == build.level == g.Level.FULL


def test_missing_tools_prevent_dependent_steps(tmp_path, monkeypatch):
    files(tmp_path, {"package.json": '{"scripts":{"test":"jest"}}'})
    monkeypatch.setattr(shutil, "which", lambda name: None)
    setup, test = g.discover(tmp_path).checks
    assert "npm" in setup.problem and "npm" in test.problem


def test_nested_tests_do_not_duplicate_project(tmp_path):
    files(
        tmp_path,
        {
            "pytest.ini": "",
            "tests/test_api.py": "",
            "tests/core/test_files.py": "",
            "src/test_helpers.py": "",
            "worker/pytest.ini": "",
            "worker/tests/test_example.py": "",
        },
    )
    plan = g.discover(tmp_path)
    assert [c.directory for c in plan.checks if not c.setup and "pytest" in c.command] == [
        ".",
        "worker",
    ]


async def test_prior_check_identity_and_commit_only(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    sha = commit(tmp_path, {"pytest.ini": ""})
    (tmp_path / "pytest.ini").unlink()
    files(tmp_path, {"go.mod": ""})
    state = LoopState(LoopConfig(), task="Verify", last_tree="final")

    def check(command, tree="final", **fields):
        return dict(
            tree=tree,
            passed=True,
            command="env API_KEY=private pytest",
            identity=execution_checks._check_identity(".", command),
            **fields,
        )

    state.checks = [
        check("pytest"),
        check("pytest -q", "old"),
        check("python -m pytest -q", invalidated=True),
    ]
    plan = await g.suggest(tmp_path, sha, state)
    assert plan.detected == ("Python",)
    assert [s.command for s in plan.checks if s.reviewed] == ["pytest"]
    assert "private" not in repr(plan)


async def execute(root, sha, steps, *, current=lambda: True, stopped=lambda: False):
    events = []
    record = {"commit": sha}

    links = g.setup_links(g.execution_plan(steps))

    async def save(key, status):
        return published.record_check(record, sha, key, status, prerequisites=links.get(key, ()))

    await g.run(root, sha, steps, current, lambda *event: events.append(event), save, stopped)
    return events, record


async def test_real_setup_and_tests_share_only_temporary_copy(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    sha = commit(
        tmp_path,
        {
            "api/setup.py": "from pathlib import Path\nPath('generated').write_text('ready')",
            "api/test_sample.py": "from pathlib import Path\ndef test_it(): assert Path('generated').read_text()=='ready'\n",
        },
    )
    (tmp_path / "api/test_sample.py").write_text("raise RuntimeError('local edit')")
    steps = [
        g.Check("Setup", "python setup.py", "api", setup=True),
        g.Check("Tests", "python -m pytest -q", "api", needs=("api\0python setup.py",)),
    ]
    paths = []
    export = published._export

    def remember(root, sha, folder):
        paths.append(folder)
        export(root, sha, folder)

    monkeypatch.setattr(published, "_export", remember)
    events, record = await execute(tmp_path, sha, steps)
    assert [status for _, status, _ in events] == ["running", "passed", "running", "passed"]
    assert len(paths) == 1 and not paths[0].exists()
    assert not (tmp_path / "api/generated").exists()
    assert len(published.commands(record, "passed")) == 2 and "pytest" not in json.dumps(record)


@pytest.mark.parametrize("status", ["incomplete", "failed", "unavailable"])
async def test_dependency_skip_and_independent_suites(tmp_path, monkeypatch, status):
    sha = commit(tmp_path, {"a/manifest": "", "b/manifest": ""})
    calls = []

    async def run(folder, cmd, **kwargs):
        calls.append((folder.name, cmd))
        if folder.name == "a" and status == "unavailable":
            raise published.NotRun("no tool")
        return status if folder.name == "a" else "passed"

    monkeypatch.setattr(published, "run_in_copy", run)
    a = g.Check("Prepare", "setup", "a", setup=True)
    steps = [
        a,
        g.Check("Test", "test", "a", needs=(a.key,)),
        g.Check("Prepare", "setup", "b", setup=True),
    ]
    events, record = await execute(tmp_path, sha, steps)
    assert calls == [("a", "setup"), ("b", "setup")]
    assert any(i == 1 and result == "skipped" for i, result, _ in events)
    assert bool(published.outstanding(record)) == (status != "unavailable")
    assert published.commands(record, "passed") == {published.command_key(steps[2].key)}
    assert any(note for i, _, note in events if i == 0)


@pytest.mark.parametrize("stop", ["stop", "changed"])
async def test_stop_or_stale_commit_skips_remaining(tmp_path, monkeypatch, stop):
    sha = commit(tmp_path, {"file": ""})
    calls = []

    async def run(folder, cmd, **kwargs):
        calls.append(cmd)
        return "passed"

    monkeypatch.setattr(published, "run_in_copy", run)
    events, record = await execute(
        tmp_path,
        sha,
        [g.Check.manual("one"), g.Check.manual("two")],
        current=lambda: stop != "changed" or not calls,
        stopped=lambda: stop == "stop" and calls,
    )
    assert calls == ["one"] and events[-1][1] == "skipped"
    assert published.commands(record, "passed") == {published.command_key("one")}


def compose(extra=""):
    return {
        "compose.yaml": "services:\n  web:\n    build: ./api\n"
        + extra
        + "  db:\n    image: postgres\n    volumes: [data:/db]\nvolumes:\n  data: {}\n",
        "api/manage.py": "",
        "api/Dockerfile": "FROM python",
        "api/requirements.txt": "Django",
    }


@pytest.mark.parametrize(
    "extra",
    [
        "    container_name: web\n",
        "    volumes: [./src:/src]\n",
        "    network_mode: host\n",
        "    image: prod:latest\n",
        "    build: ../app\n",
    ],
)
def test_ambiguous_or_shared_compose_is_config_only(tmp_path, extra):
    files(tmp_path, compose(extra))
    checks = g.discover(tmp_path).checks
    assert any(c.command.endswith("config --quiet") for c in checks)
    assert not any(c.cleanup for c in checks)


@pytest.fixture
def simulated_docker(monkeypatch):
    """The simulated Compose runner needs a matching discovery result on every OS."""
    which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, *a, **kw: "docker" if name == "docker" else which(name, *a, **kw),
    )


async def test_missing_docker_disables_compose_and_does_not_dispatch(tmp_path, monkeypatch):
    sha = commit(tmp_path, compose())
    which = shutil.which
    monkeypatch.setattr(
        shutil, "which", lambda name, *a, **kw: None if name == "docker" else which(name, *a, **kw)
    )
    checks = [s for s in g.discover(tmp_path).checks if s.command.startswith("docker compose")]
    assert len(checks) == 2 and all("docker" in s.problem for s in checks)
    monkeypatch.setattr(
        published, "run_in_copy", lambda *a, **kw: pytest.fail("Docker unavailable")
    )
    events, record = await execute(tmp_path, sha, checks)
    assert [status for _, status, _ in events] == ["skipped", "skipped"]
    assert record == {"commit": sha}


@pytest.mark.usefixtures("simulated_docker")
@pytest.mark.parametrize("outcome", ["passed", "failed", "cancel"])
async def test_isolated_compose_and_cleanup_on_all_paths(tmp_path, monkeypatch, outcome):
    sha = commit(tmp_path, compose())
    checks = [
        step for step in g.discover(tmp_path).checks if step.command.startswith("docker compose")
    ]
    assert len(checks) == 2
    calls = []

    async def run(folder, cmd, **kwargs):
        calls.append(cmd)
        if " run " in cmd:
            if outcome == "cancel":
                raise asyncio.CancelledError
            return outcome
        return "passed"

    monkeypatch.setattr(published, "run_in_copy", run)
    if outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await execute(tmp_path, sha, checks)
    else:
        _, one = await execute(tmp_path, sha, checks)
        _, two = await execute(tmp_path, sha, checks)
        assert one == two
        assert calls[0] != calls[3]
    assert all(" exec " not in c and "SESSION" not in c for c in calls)
    assert len({c.split()[3] for c in calls[:3]}) == 1
    assert "run --rm --build -T web python manage.py test" in calls[1]
    assert "down --volumes --remove-orphans" in calls[2]


@pytest.mark.skipif(
    not shutil.which("npm") or not shutil.which("node") or os.name == "nt",
    reason="needs native Node.js and npm",
)
async def test_real_offline_node_install_and_tests(tmp_path, monkeypatch):
    for key in ("offline", "ignore_scripts", "audit", "fund"):
        monkeypatch.setenv("npm_config_" + key, "true" if key == "offline" else "false")
    monkeypatch.setenv("npm_config_cache", str(tmp_path / "cache"))
    project = tmp_path / "app"
    info = {"name": "sample", "version": "1.0.0"}
    sha = commit(
        project,
        {
            "web/package.json": json.dumps(
                {**info, "scripts": {"prepare": "node prepare.js", "test": "node test.js"}}
            ),
            "web/package-lock.json": json.dumps(
                {**info, "lockfileVersion": 3, "packages": {"": info}}
            ),
            "web/prepare.js": "require('fs').writeFileSync('installed', '1')",
            "web/test.js": "if(!require('fs').existsSync('installed')) process.exit(2); console.log('1 passed')",
        },
    )
    steps = g.discover(project).checks
    assert [c.command for c in steps] == ["npm ci", "npm test"]
    events, record = await execute(project, sha, steps)
    assert [s for _, s, _ in events] == ["running", "passed", "running", "passed"]
    assert not published.outstanding(record) and not (project / "web/installed").exists()


async def test_real_compose_config_in_temporary_project(tmp_path):
    if (
        not shutil.which("docker")
        or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode
    ):
        pytest.skip("requires Docker Compose")
    sha = commit(tmp_path, compose())
    check = g.discover(tmp_path).checks[0]
    assert check.command.endswith("config --quiet")
    events, record = await execute(tmp_path, sha, [check])
    assert events[-1][1] == "passed" and not published.outstanding(record)


async def test_failure_explains_missing_dependency_without_persisting_output(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    sha = commit(
        tmp_path, {"check.py": "print('No module named private_marker')\nraise SystemExit(1)"}
    )
    events, record = await execute(tmp_path, sha, [g.Check.manual("python check.py")])
    assert events[-1][1] == "failed" and "dependency" in events[-1][2]
    assert "private_marker" not in repr((events, record))
    assert "check.py" not in json.dumps(record)


def test_compose_uses_only_recognized_template_and_never_replays_an_exec(tmp_path):
    files(tmp_path, {**compose(), ".env.example": "PORT=8080\n", "scripts/smoke_test.py": ""})
    previous = execution_checks._check_identity(
        ".", "docker compose exec web python manage.py test"
    )
    plan = g.discover(tmp_path, {previous})
    assert "--env-file .env.example" in plan.checks[0].command
    assert all(" exec " not in s.command and "smoke_test" not in s.command for s in plan.checks)
    assert not any(s.directory == "scripts" for s in plan.checks)
    (tmp_path / ".env.example").write_text("SECRET_KEY=some_private_value1234567890\n")
    plan = g.discover(tmp_path, {previous})
    assert "--env-file" not in plan.checks[0].command and "private_value" not in repr(plan)


@pytest.mark.usefixtures("simulated_docker")
async def test_compose_cleanup_precedes_host_setup_and_reports_a_failure(tmp_path, monkeypatch):
    sha = commit(tmp_path, compose())
    checks = [
        step for step in g.discover(tmp_path).checks if step.command.startswith("docker compose")
    ]
    calls = []

    async def run(folder, cmd, **kwargs):
        calls.append(cmd)
        return "failed" if " down " in cmd else "passed"

    monkeypatch.setattr(published, "run_in_copy", run)
    events, _ = await execute(tmp_path, sha, [*checks, g.Check.manual("my-setup")])
    assert " down " in calls[-2] and calls[-1] == "my-setup"
    assert any("Cleanup failed" in note and "SESSION" not in note for _, _, note in events)


@pytest.mark.parametrize(
    "manager,lock,install",
    [
        ("npm", "package-lock.json", "npm ci"),
        ("pnpm", "pnpm-lock.yaml", "pnpm install --frozen-lockfile"),
        ("yarn", "yarn.lock", "yarn install --frozen-lockfile"),
        ("bun", "bun.lock", "bun install --frozen-lockfile"),
    ],
)
def test_workspace_uses_one_root_setup_for_member_scripts(tmp_path, manager, lock, install):
    files(
        tmp_path,
        {
            "package.json": json.dumps(
                {"packageManager": manager + "@1", "workspaces": {"packages": ["packages/*"]}}
            ),
            lock: "",
            "packages/a/package.json": '{"scripts":{"build":"vite build"}}',
            "packages/b/package.json": '{"scripts":{"test":"vitest run"}}',
            "independent/package.json": '{"scripts":{"test":"jest"}}',
        },
    )
    steps = g.discover(tmp_path).checks
    root = [s for s in steps if s.directory == "."]
    assert len(root) == 1 and root[0].command == install
    assert root[0].level == g.Level.RECOMMENDED
    children = [s for s in steps if s.directory.startswith("packages/")]
    assert [s.command for s in children] == [
        manager + " run build",
        "bun run test" if manager == "bun" else manager + " test",
    ]
    assert all(s.needs == (install,) for s in children)
    assert [s.command for s in steps if s.directory == "independent"] == ["npm install", "npm test"]
    assert g.matching_steps(steps, {published.command_key(children[1].key)}) == (
        root[0],
        children[1],
    )


def test_pnpm_workspace_yaml_exclusions_and_conflicting_child(tmp_path):
    files(
        tmp_path,
        {
            "repo/pnpm-workspace.yaml": "packages: ['apps/**', '!apps/standalone']",
            "repo/pnpm-lock.yaml": "",
            **{
                f"repo/apps/{k}/package.json": '{"scripts":{"test":"jest"}}'
                for k in ("web", "conflict", "standalone")
            },
            "repo/apps/conflict/yarn.lock": "",
        },
    )
    plan = g.discover(tmp_path)
    assert [(s.directory, s.command) for s in plan.checks] == [
        ("repo/apps/standalone", "npm install"),
        ("repo/apps/standalone", "npm test"),
        ("repo", "pnpm install --frozen-lockfile"),
        ("repo/apps/web", "pnpm test"),
    ]
    assert any("conflicting" in note for note in plan.notes)


@pytest.mark.parametrize("config", ["[tool.ruff]", "# [tool.pytest.ini_options]", ""])
def test_javascript_tests_are_not_pytest_evidence_even_inside_compose(tmp_path, config):
    files(
        tmp_path,
        {
            "package.json": '{"scripts":{"test":"jest"}}',
            "tests/unit/a.js": "",
            "src/index.js": "",
            "pyproject.toml": config,
            "Dockerfile": "FROM node",
            "compose.yaml": "services: {web: {build: .}}",
        },
    )
    plan = g.discover(tmp_path)
    assert "Python" not in plan.detected
    assert any(s.command == "npm test" for s in plan.checks)
    assert not any("pytest" in s.command or s.cleanup for s in plan.checks)


@pytest.mark.parametrize(
    "file,content",
    [
        ("tests/unit/test_ok.py", ""),
        ("tests/unit/ok_test.py", ""),
        ("pyproject.toml", "[tool.pytest.ini_options]"),
        ("pytest.ini", ""),
    ],
)
def test_python_evidence_shared_by_host_and_service(tmp_path, file, content):
    files(
        tmp_path,
        {file: content, "Dockerfile": "FROM python", "compose.yaml": "services: {api: {build: .}}"},
    )
    checks = g.discover(tmp_path).checks
    assert [bool(s.cleanup) for s in checks if "pytest" in s.command and not s.setup] == [
        True,
        False,
    ]


@pytest.mark.parametrize("value", ["null", "123", "false", "[Dockerfile]", "{file: Dockerfile}"])
def test_invalid_compose_dockerfile_does_not_hide_sibling_checks(tmp_path, value):
    files(
        tmp_path,
        {
            "compose.yaml": "services:\n  api:\n    build:\n      context: .\n      dockerfile: "
            + value,
            "Dockerfile": "FROM python",
            "manage.py": "",
            "web/package.json": '{"scripts":{"test":"jest"}}',
        },
    )
    checks = g.discover(tmp_path).checks
    assert checks[0].command.endswith("config --quiet")
    assert not any(s.cleanup for s in checks)
    assert any(s.command.endswith("manage.py test") for s in checks)
    assert any(s.command == "npm test" for s in checks)


@pytest.mark.parametrize(
    "suffix,offered",
    [
        ('ENTRYPOINT ["echo","service online"]', False),
        ('ENTRYPOINT ["echo"]\nFROM base', False),
        ('ENTRYPOINT ["echo"]\nFROM base\nENTRYPOINT []', True),
        ('ENTRYPOINT ["echo"]\nFROM python', True),
        ('ENTRYPOINT ["echo"]\nFROM base\nCMD ["python","manage.py"]', False),
    ],
)
def test_compose_checks_the_actual_dockerfile_stage(tmp_path, suffix, offered):
    files(tmp_path, {**compose(), "api/Dockerfile": "FROM python AS base\n" + suffix})
    assert any(s.cleanup for s in g.discover(tmp_path).checks) is offered


@pytest.mark.parametrize(
    "test,output,expected",
    [
        ("npx playwright test", "service online", "incomplete"),
        ("npx --no-install playwright test", "#8 0.4 3 passed (1s)", "incomplete"),
        ("node_modules/.bin/playwright test", "  3 passed (1s)", "passed"),
        ("npx playwright test", "PASS functional", "incomplete"),
        ("python scripts/smoke_test.py", "service online", "incomplete"),
        ("python scripts/smoke_test.py", "PASS runtime", "incomplete"),
        ("python scripts/smoke_test.py", "PASS functional", "passed"),
        ("python scripts/smoke_test.py", "FAIL functional", "failed"),
        ("python manage.py test", "service online python manage.py test", "incomplete"),
        ("python manage.py test", "#18 0.6 Ran 10 tests in 0.1s\nservice online", "incomplete"),
        ("python manage.py test", "1 passed in 0.01s", "incomplete"),
        ("python manage.py test", "Ran 2 tests in 0.2s\n\nOK (skipped=2)", "incomplete"),
        ("python manage.py test", "Ran 3 tests in 0.2s\n\nOK (skipped=2)", "passed"),
        ("python manage.py test", "Ran 4 tests in 0.2s\nOK", "passed"),
        ("python manage.py test", "Ran 0 tests in 0.2s\nOK", "incomplete"),
        ("python -m pytest -q", "", "incomplete"),
        ("python -m pytest -q", "#7 0.22 3 passed in 0.01s", "incomplete"),
        ("python -m pytest -q", "==== 2 passed in 1.4s ====", "passed"),
        ("python -m pytest -q", "1 passed in 0.01s", "passed"),
        ("python -m pytest -q", "1 failed, 2 passed", "failed"),
        ("php artisan test", "Tests: 3 passed (6 assertions)", "passed"),
        ("php artisan test", "service online", "incomplete"),
        ("go test ./...", "ok  github.com/example/app  0.1s", "passed"),
    ],
)
async def test_compose_retry_requires_test_execution(tmp_path, monkeypatch, test, output, expected):
    from polyglot_ai.core.sandbox import Sandbox

    cmd = (
        "docker compose -p polyglot-check-123 -f compose.yaml --env-file .env.example run --rm --build -T web "
        + test
    )

    async def run(*a, **kw):
        return output, 0

    monkeypatch.setattr(Sandbox, "exec_command", run)
    monkeypatch.setattr(published, "_program_problem", lambda *a: "")
    record = {"commit": "a" * 40}
    published.record_check(record, record["commit"], cmd, "failed")
    result = await published.run_in_copy(tmp_path, cmd)
    assert result == expected
    published.record_check(record, record["commit"], cmd, result)
    assert bool(published.outstanding(record)) == (expected != "passed")


@pytest.mark.usefixtures("simulated_docker")
async def test_runner_enforces_phases_and_setup_even_for_unordered_input(tmp_path, monkeypatch):
    sha = commit(tmp_path, compose())
    config, test = [s for s in g.discover(tmp_path).checks if s.command.startswith("docker ")]
    setup = g.Check("Setup", "npm ci", setup=True)
    unit = g.Check("Tests", "npm test", needs=(setup.key,))
    other = g.Check.manual("python check.py")
    steps = [other, unit, test, setup, config]
    assert g.execution_plan(steps) == (config, test, setup, unit, other)
    calls = []

    async def run(folder, command, **kw):
        calls.append(command)
        return "passed"

    monkeypatch.setattr(published, "run_in_copy", run)
    await execute(tmp_path, sha, steps)
    assert "config --quiet" in calls[0] and " run " in calls[1] and " down " in calls[2]
    assert calls[3:] == ["npm ci", "npm test", "python check.py"]
    with pytest.raises(ValueError):
        g.execution_plan([setup, setup])
    with pytest.raises(ValueError):
        g.execution_plan([g.Check("a", "one", needs=("two",)), g.Check("b", "two", needs=("one",))])


async def test_custom_setup_failures_skip_dependent_checks(tmp_path, monkeypatch):
    sha = commit(tmp_path, {"package.json": "{}"})
    calls = []

    async def run(folder, command, **kw):
        calls.append(command)
        return "failed" if command == "npm ci" else "passed"

    monkeypatch.setattr(published, "run_in_copy", run)
    steps = [g.Check.manual(cmd) for cmd in ("npm ci", "npm run test:ci", "python independent.py")]
    events, _ = await execute(tmp_path, sha, steps)
    assert calls == ["npm ci", "python independent.py"]
    assert events[2][1] == "skipped"


async def test_legacy_fingerprint_recovery_and_serialized_setup_lifetime(db):
    head = "a" * 40
    url = "https://github.com/acme/example/pull/4"
    record = dict(
        pr=url,
        commit=head,
        snapshot_sha=head,
        setup_check="checked",
        setup_scan=published.SETUP_SCAN,
    )
    key = published.command_key("npm run test:ci")
    published.record_check(record, head, "npm run test:ci", "failed", prerequisites=("npm ci",))
    published.record_check(record, head, "go mod verify", "passed")
    assert published.retry_plan(record) == {key: [published.command_key("npm ci")]}
    origin = await db.create_conversation("legacy", "model")
    await db.set_review_loop(origin, json.dumps({"project_key": "p", "shipped": record}))
    await db.execute(
        "UPDATE publication_blockers SET recovery=? WHERE origin=?",
        (json.dumps(["p", [key]]), origin),
    )
    await db.delete_conversation(origin)
    assert await db.orphan_checks(url, head, "p", include_setup=True) == {key: []}
    await db.resolve_orphan_check(url, head, "p", key)
    assert not await db.publication_problem(url, head)
    published.record_check(record, head, "npm run test:ci", "passed")
    assert not published.retry_plan(record) and "setup_links" not in record


async def test_missing_workspace_installer_disables_children(tmp_path, monkeypatch):
    files(
        tmp_path,
        {
            "package.json": '{"workspaces":["apps/*"], "packageManager":"pnpm@9"}',
            "pnpm-lock.yaml": "",
            "apps/web/package.json": '{"scripts":{"test":"vitest"}}',
        },
    )
    monkeypatch.setattr(shutil, "which", lambda name: None)
    setup, child = g.discover(tmp_path).checks
    assert setup.problem and child.problem
    assert child.needs == (setup.key,)


@pytest.mark.parametrize("count,expected", [(2, 0), (3, 1)])
@pytest.mark.parametrize("clip", [True, False])
def test_unittest_skips_use_executed_count_across_consumers(count, expected, clip):
    from polyglot_ai.core.review import verification_adapters as adapters
    from polyglot_ai.core.sandbox import _bounded_output

    text = f"Ran {count} tests in 0.010s\r\n\r\nOK (skipped=2)\r\n"
    if clip:
        padding = "log line\n" * 1200
        text = _bounded_output((padding + text + padding).encode())
        assert "skipped=2" not in text
    facts = g.loop_verification.runner_results(text)
    for tool in ("manage.py test", "unittest"):
        result = facts.for_test(tool)
        assert result.result == (adapters.Result.PASSED if expected else adapters.Result.SKIPPED)
        assert facts.count == expected and facts.ran == bool(expected)
        assert result.command_passed == bool(expected)
        assert facts.confirms_compose_test(tool, result) == bool(expected)


@pytest.mark.parametrize("case", ["malformed", "oversized", "non-object"])
def test_unreadable_owner_is_not_an_independent_npm_project(tmp_path, case):
    # pytest exports the test ID in PYTEST_CURRENT_TEST. Keep the large
    # payload out of collection and the Windows process environment.
    if case == "oversized":
        manifest = json.dumps({"workspaces": ["apps/*"], "description": "x" * 524288})
    else:
        manifest = '{"workspaces": ["apps/*"],' if case == "malformed" else "[]"
    child = '{"scripts":{"test":"jest"}}'
    files(
        tmp_path,
        {
            "repo/package.json": manifest,
            "repo/yarn.lock": "",
            "repo/apps/ui/package.json": child,
            "repo/apps/lib/package.json": '{"workspaces":["*"],"scripts":{"test":"jest"}}',
            "standalone/package.json": child,
        },
    )
    plan = g.discover(tmp_path)
    assert [(s.directory, s.command) for s in plan.checks] == [
        ("standalone", "npm install"),
        ("standalone", "npm test"),
    ]
    assert any("repo/package.json" in note for note in plan.notes)


@pytest.mark.parametrize(
    "installer,command",
    [
        ("npm ci", "npm run test:ci"),
        ("npm ci", "node scripts/check.js"),
        ("npm ci", "npx --no-install playwright test"),
        ("npm ci", "node_modules/.bin/vitest run"),
        ("pnpm install --frozen-lockfile", "./node_modules/.bin/vitest run"),
        ("bun install", "bunx vitest run"),
        ("yarn install", "node scripts/check.js"),
    ],
)
def test_custom_retries_require_linked_installer_before_command(installer, command):
    setup, test = map(g.Check.manual, (installer, command))
    ordered = g.execution_plan([setup, test])
    expected = {published.command_key(test.key): [published.command_key(setup.key)]}
    assert g.setup_links(ordered) == {test.key: (setup.key,)}
    assert g.matching_steps(ordered, expected) == ordered
    for attempt in ([test], [test, setup], [g.Check("setup", installer, "app", setup=True), test]):
        steps = g.execution_plan(attempt)
        assert g.missing_setup(steps, expected)
        assert not g.matching_steps(steps, expected)


def test_setup_links_preserve_dependency_chain_and_manager_identity():
    env = g.Check("env", "python -m venv v", setup=True)
    deps = g.Check("deps", "v/bin/pip install .", needs=(env.key,), setup=True)
    test = g.Check("test", "v/bin/pytest", needs=(deps.key,))
    steps = g.execution_plan([test, deps, env])
    assert g.setup_links(steps)[test.key] == (env.key, deps.key)
    assert not g.setup_links(
        g.execution_plan([g.Check.manual("npm ci"), g.Check.manual("yarn test")])
    )


@pytest.mark.parametrize(
    "location", ["member", "owner", "missing", "above", "escape", "unlaunchable"]
)
async def test_workspace_browser_command_is_local_and_commit_bound(tmp_path, monkeypatch, location):
    sha = commit(
        tmp_path,
        {
            "repo/package.json": '{"workspaces":["apps/*"]}',
            "repo/package-lock.json": "{}",
            "repo/apps/web/package.json": '{"devDependencies":{"@playwright/test":"1"}}',
            "repo/apps/web/playwright.config.ts": "",
        },
    )
    with monkeypatch.context() as tools:
        tools.setattr(shutil, "which", lambda *a, **kw: "npm")
        steps = g.discover(tmp_path).checks
    setup, browser = steps
    calls = []
    name = "node_modules/.bin/playwright" + (".cmd" if os.name == "nt" else "")

    async def run(folder, command, **kwargs):
        calls.append(command)
        if command == "npm ci":
            if location in {"member", "owner", "unlaunchable"}:
                files(folder, {name: "hoisted"})
            if location == "member":
                files(folder / "apps/web", {name: "local"})
            if location in {"above", "escape"}:
                files(folder.parent, {name: "outside"})
                if location == "escape":
                    (folder / name).parent.mkdir(parents=True)
                    try:
                        (folder / name).symlink_to(folder.parent / name)
                    except OSError:
                        pytest.skip("symlinks unavailable")
        else:
            if location == "unlaunchable":
                raise published.NotRun("not executable")
            assert folder.parts[-2:] == ("apps", "web")
            program, args = g.shlex.split(command)
            assert args == "test"
            assert (folder / program).read_text() == (
                "local" if location == "member" else "hoisted"
            )
        return "passed"

    monkeypatch.setattr(published, "run_in_copy", run)
    events, record = await execute(tmp_path, sha, steps)
    assert browser.key == "repo/apps/web\0node_modules/.bin/playwright test"
    if location in {"member", "owner"}:
        assert len(calls) == 2 and events[-1][1] == "passed"
        assert published.command_key(browser.key) in published.commands(record, "passed")
    else:
        assert calls[0] == "npm ci" and len(calls) == (2 if location == "unlaunchable" else 1)
        assert events[-1][1] == "incomplete"
        assert "Playwright" in events[-1][2]
        assert published.retry_plan(record) == {
            published.command_key(browser.key): [published.command_key(setup.key)]
        }


@pytest.mark.parametrize("manager,lock", [("npm", "package-lock.json"), ("yarn", "yarn.lock")])
def test_scoped_workspace_members_share_install_and_respect_exclusions(tmp_path, manager, lock):
    files(
        tmp_path,
        {
            "package.json": json.dumps(
                {"workspaces": ["packages/*", "packages/@acme/*", "!packages/@acme/docs"]}
            ),
            lock: "",
            "packages/api/package.json": '{"scripts":{"test":"node --test"}}',
            "packages/@acme/web/package.json": '{"scripts":{"test":"node --test"}}',
            "packages/@acme/docs/package.json": '{"scripts":{"test":"node --test"}}',
            ".internal/package.json": '{"scripts":{"test":"node --test"}}',
        },
    )
    steps = g.discover(tmp_path).checks
    setup = next(s for s in steps if s.setup and s.directory == ".")
    assert setup.command.startswith(manager + " ")
    assert {s.directory for s in steps if s.needs == (setup.key,)} == {
        "packages/api",
        "packages/@acme/web",
    }
    assert [s.command for s in steps if s.directory == "packages/@acme/docs"] == [
        "npm install",
        "npm test",
    ]
    assert not any(s.directory == ".internal" for s in steps)


@pytest.mark.parametrize(
    "cmd",
    [
        "env CI=true npm test",
        "env CI=true node check.js",
        "env npm_config_offline=true CI=true npm test",
        "env -u DEBUG env CI=true npx --no-install playwright test",
        "/usr/bin/env CI=1 node_modules/.bin/vitest run",
    ],
)
async def test_env_wrapped_checks_require_actual_setup(tmp_path, monkeypatch, cmd):
    head = commit(tmp_path, {"package.json": "{}"})
    steps = [g.Check.manual("npm ci"), g.Check.manual(cmd)]
    calls = []

    async def run(folder, command, **kw):
        calls.append(command)
        return "failed"

    monkeypatch.setattr(published, "run_in_copy", run)
    events, _ = await execute(tmp_path, head, steps)
    assert calls == ["npm ci"] and events[-1][1] == "skipped"
    links = {published.command_key(cmd): [published.command_key("npm ci")]}
    assert g.matching_steps(steps, links) == g.execution_plan(steps)
    assert not g.matching_steps(steps[1:], links)
    assert not g.matching_steps([steps[0], g.Check.manual(cmd.replace("CI=", "OTHER="))], links)


@pytest.mark.parametrize(
    "cmd", ["env -C ui npm test", "env CI=true yarn test", "docker compose exec api npm test"]
)
def test_launcher_does_not_mix_other_install_targets(cmd):
    assert not g.setup_links(g.execution_plan([g.Check.manual("npm ci"), g.Check.manual(cmd)]))


@pytest.mark.parametrize(
    "patterns,member",
    [
        (["!packages/@acme/standalone", "packages/@acme/*"], False),
        (["packages/@acme/*", "!packages/@acme/standalone"], False),
        (["!packages/@acme/standalone", "packages/@acme/{web,standalone}"], False),
        (["packages/@acme/*", "!packages/@acme/standalone", "packages/@acme/standalone"], True),
        (["!packages/@acme/*", "packages/@acme/*"], True),
    ],
)
def test_npm_scoped_exclusion_controls_installer_and_settings(tmp_path, patterns, member):
    root = tmp_path
    folder = "packages/@acme/standalone"
    files(
        root,
        {
            "package.json": json.dumps({"private": True, "workspaces": patterns}),
            "package-lock.json": "{}",
            "packages/@acme/web/package.json": '{"name":"@acme/web","scripts":{"test":"node --test"}}',
            folder
            + "/package.json": '{"name":"@acme/standalone","scripts":{"test":"node --test"}}',
        },
    )
    plan = g.discover(root)
    tests = {s.directory: s for s in plan.checks if s.command == "npm test"}
    assert tests["packages/@acme/web"].needs == ("npm ci",)
    assert tests[folder].needs == (("npm ci",) if member else (folder + "\0npm install",))
    project, package = g.npm_settings._package_folder(root / folder, root, None, False)
    assert package == root / folder and project == (root if member else root / folder)
    found = {
        name
        for name, _ in g.npm_settings.workspace_packages(
            root, g.npm_settings.workspace_patterns({"workspaces": patterns})
        )
    }
    assert (root / folder in found) == member


@pytest.mark.parametrize("manager", ["pnpm", "yarn"])
def test_npm_workspace_exclusion_rules_are_manager_specific(tmp_path, manager):
    patterns = ["!pkg/ui", "pkg/*"]
    files(
        tmp_path,
        {
            "package.json": json.dumps({"packageManager": manager + "@1", "workspaces": patterns}),
            "pkg/ui/package.json": '{"scripts":{"test":"node --test"}}',
        },
    )
    setup, check = g.discover(tmp_path).checks
    assert setup.directory == "." and check.needs == (setup.key,)
    assert check.command == manager + " test"


@pytest.mark.parametrize("decl", [[], {"packages": []}])
def test_empty_npm_workspace_is_a_valid_package(tmp_path, decl):
    files(
        tmp_path,
        {
            "package.json": json.dumps({"workspaces": decl, "scripts": {"test": "node --test"}}),
            "package-lock.json": "{}",
            "child/package.json": '{"scripts":{"test":"jest"}}',
            "child/package-lock.json": "{}",
        },
    )
    plan = g.discover(tmp_path)
    assert not plan.notes
    assert [(s.directory, s.needs) for s in plan.checks] == [
        (".", ()),
        (".", ("npm ci",)),
        ("child", ()),
        ("child", ("child\0npm ci",)),
    ]


@pytest.mark.parametrize("decl", [{}, {"packages": None}, False, "apps/*"])
def test_invalid_workspace_still_suppresses_children(tmp_path, decl):
    files(
        tmp_path,
        {
            "package.json": json.dumps({"workspaces": decl}),
            "app/package.json": '{"scripts":{"test":"jest"}}',
        },
    )
    plan = g.discover(tmp_path)
    assert not plan.checks and plan.notes


@pytest.mark.parametrize(
    "command",
    [
        "npm --prefix frontend test",
        "npm --prefix=./frontend test",
        "npm -C frontend test",
        "env -C frontend npm test",
        "env --chdir=frontend CI=1 node check.js",
        "env -C frontend npm --prefix . test",
        "env CI=true npm test --prefix frontend",
    ],
)
async def test_effective_folder_links_survive_recovery(tmp_path, monkeypatch, command):
    head = commit(
        tmp_path,
        {
            "frontend/package.json": '{"scripts":{"test":"node check.js"}}',
            "frontend/package-lock.json": "{}",
            "other/package.json": '{"scripts":{"test":"node check.js"}}',
            "other/package-lock.json": "{}",
        },
    )
    steps = g.discover(tmp_path).checks
    installs = [s for s in steps if s.setup]
    test = g.Check.manual(command)
    planned = g.execution_plan([*installs, test])
    assert planned[-1].needs == ("frontend\0npm ci",)
    record = {"commit": head}
    published.record_check(
        record, head, command, "failed", prerequisites=g.setup_links(planned)[command]
    )
    recovery = published.retry_plan(record)
    preview = await g.suggest(tmp_path, head, recovery=recovery)
    assert [s.key for s in preview.checks] == ["frontend\0npm ci"]
    assert not g.matching_steps([test], recovery)
    assert not g.matching_steps([installs[1], test], recovery)
    assert len(g.matching_steps([*preview.checks, test], recovery)) == 2


@pytest.mark.parametrize(
    "command",
    [
        "npm --prefix other test",
        "npm --prefix ../frontend test",
        "env -C /frontend npm test",
        "env -C ../frontend npm test",
        "npm test -- --prefix frontend",
        "docker compose exec frontend npm test",
    ],
)
def test_effective_package_does_not_bind_other_installations(command):
    setup = g.Check("Install", "npm ci", "frontend", setup=True)
    assert not g.setup_links(g.execution_plan([setup, g.Check.manual(command)]))


def test_workspace_mapped_installer_and_retyped_prefix(tmp_path):
    files(
        tmp_path,
        {
            "package.json": '{"workspaces":["packages/*"]}',
            "package-lock.json": "{}",
            "packages/web/package.json": '{"scripts":{"test":"node --test"}}',
        },
    )
    installer = g.discover(tmp_path).checks[0]
    test = g.Check.manual("env -C packages/web npm test")
    assert g.execution_plan([installer, test])[-1].needs == (installer.key,)
    custom = g.Check.manual("npm --prefix packages/web ci")
    assert custom.setup and g.execution_plan([custom, test])[-1].needs == (custom.key,)
    assert not g.execution_plan([g.Check.manual("npm ci"), test])[-1].needs


@pytest.mark.parametrize("code", [0, 1])
@pytest.mark.parametrize("container", [True, False])
async def test_smoke_obligations_survive_save_reload_and_partial_retries(
    tmp_path, monkeypatch, code, container
):
    from polyglot_ai.core.sandbox import Sandbox

    head = "b" * 40
    cmd = (
        "docker compose run --rm api " if container else ""
    ) + "python scripts/smoke_test.py --persistence"
    record = {"commit": head}
    key = published.command_key(cmd)

    async def attempt(output, code=0):
        async def run(*a, **kw):
            return output, code

        monkeypatch.setattr(Sandbox, "exec_command", run)
        monkeypatch.setattr(published, "_program_problem", lambda *a: "")
        result = await published.run_in_copy(tmp_path, cmd)
        return published.record_check(record, head, cmd, result)

    assert await attempt("PASS functional\nFAIL persistence\nprivate-data", code) == "failed"
    state = LoopState(LoopConfig(), "Review", shipped=record)
    record = LoopState.from_json(state.to_json()).shipped
    assert published.retry_goals(record) == {key: ["persistence"]}
    assert "private-data" not in json.dumps(record)
    assert await attempt("PASS functional") == "incomplete"
    assert "persistence" in published.summary(record)
    assert await attempt("FAIL browser") == "failed"
    assert await attempt("PASS functional\nPASS persistence") == "incomplete"
    assert published.retry_goals(record) == {key: ["browser", "persistence"]}
    assert await attempt("PASS browser") == "incomplete"
    assert await attempt("PASS functional\nPASS browser\nPASS persistence") == "passed"
    assert not published.blocker(record) and "verification_goals" not in record


def test_unreadable_saved_assertions_cannot_be_waived_or_expose_saved_text():
    head = "c" * 40
    step = g.Check.manual("python scripts/smoke_test.py")
    record = {"commit": head}
    published.record_check(record, head, step.key, "failed")
    for raw in ["{", json.dumps({published.command_key(step.key): ["private-data"]})]:
        record["verification_goals"] = raw
        result = published.record_check(record, head, step.key, "passed")
        assert result == "incomplete" and published.blocker(record)
        assert "unreadable" in g.guidance(step, result)
        assert "unreadable" in published.summary(record)
        assert "private-data" not in str(record)
    record["commit"] = "d" * 40
    assert published.record_check(record, record["commit"], step.key, "passed") == "passed"
    assert "verification_goals" not in record


@pytest.mark.parametrize(
    "launch",
    [
        "env -C frontend npm run test:ci",
        "env --chdir=frontend npm test",
        "env -C frontend npm --prefix . test",
        "env -C apps npm --prefix ../frontend test",
        "env -C apps env -C ../frontend npm test",
    ],
)
async def test_effective_npm_directory_supplies_settings_and_retry_evidence(
    tmp_path, monkeypatch, launch
):
    from polyglot_ai.core.sandbox import Sandbox

    files(
        tmp_path,
        {
            "package.json": "{}",
            "frontend/package.json": "{}",
            "frontend/.npmrc": "if-present=true",
            "apps/package.json": "{}",
        },
    )

    async def run(*a, **kw):
        return "", 0

    monkeypatch.setattr(Sandbox, "exec_command", run)
    monkeypatch.setattr(published, "_program_problem", lambda *a: "")
    assert execution_checks.npm_config(launch, tmp_path).optional
    assert execution_checks.local_execution(launch).package == "frontend"
    head = "a" * 40
    record = {"commit": head}
    published.record_check(record, head, launch, "failed")
    result = await published.run_in_copy(tmp_path, launch)
    assert published.record_check(record, head, launch, result) == "incomplete"
    assert published.outstanding(record) == {published.command_key(launch)}
    assert not execution_checks.npm_config(launch + " --if-present=false", tmp_path).optional
    assert not execution_checks.npm_config("npm test -- --prefix frontend", tmp_path).optional


@pytest.mark.parametrize("workspaces", [[], {"packages": []}])
@pytest.mark.parametrize("excluded", [True, False])
async def test_empty_member_declaration_preserves_parent_install_and_settings(
    tmp_path, monkeypatch, workspaces, excluded
):
    from polyglot_ai.core.sandbox import Sandbox

    member = "apps/web"
    patterns = ["apps/*"] + (["!apps/web"] if excluded else [])
    head = commit(
        tmp_path,
        {
            "package.json": json.dumps({"private": True, "workspaces": patterns}),
            ".npmrc": "if-present=true",
            "package-lock.json": "{}",
            member + "/package.json": json.dumps(
                {
                    "name": "web",
                    "workspaces": workspaces,
                    "scripts": {"test": "node check.js"},
                    "devDependencies": {"@playwright/test": "1"},
                }
            ),
            member + "/playwright.config.js": "",
        },
    )
    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, *a, **kw: "npm" if name == "npm" else real_which(name, *a, **kw),
    )
    install, test, browser = g.discover(tmp_path).checks
    assert browser.bin_root == install.directory == (member if excluded else ".")
    assert install.command == ("npm install" if excluded else "npm ci")
    assert test.directory == browser.directory == member
    assert test.needs == browser.needs == (install.key,)
    outcomes = []

    async def run(self, command, **kwargs):
        outcomes.append((self._root, command))
        return "", 0

    monkeypatch.setattr(Sandbox, "exec_command", run)
    events, record = await execute(tmp_path, head, [install, test])
    assert len(outcomes) == 2
    assert outcomes[1][0].relative_to(outcomes[0][0]).as_posix() == ("." if excluded else member)
    assert events[-1][1] == ("passed" if excluded else "incomplete")
    assert bool(published.outstanding(record)) != excluded


@pytest.mark.parametrize(
    "command",
    [
        "npm --prefix frontend ci --offline",
        "npm -C frontend --offline ci",
        "env -C frontend npm ci --no-audit --no-fund",
        "env -C frontend npm install --ignore-scripts",
        "npm ci --omit dev --prefix frontend",
        "npm ci --prefix frontend --legacy-peer-deps --cache=cache",
    ],
)
def test_npm_installer_options_keep_the_original_retry_fingerprint(command):
    setup = g.Check.manual(command)
    test = g.Check.manual("npm --prefix frontend test")
    assert setup.setup
    steps = g.execution_plan([setup, test])
    assert g.setup_links(steps)[test.key] == (command,)
    pending = {published.command_key(test.key): [published.command_key(command)]}
    assert g.matching_steps(steps, pending) == steps
    assert not g.matching_steps([test], pending)
    assert not g.matching_steps([test, setup], pending)
    assert not g.matching_steps([g.Check.manual("npm --prefix frontend ci"), test], pending)


@pytest.mark.parametrize(
    "command",
    [
        "npm ci --help",
        "npm ci --dry-run",
        "npm install some-package",
        "npm test -- --offline",
        "npm run ci --offline",
        "npm ci --prefix ../outside",
        "npm ci --cache",
        "npm --prefix frontend ci --prefix backend",
    ],
)
def test_npm_unrelated_operations_are_not_installers(command):
    assert not g.Check.manual(command).setup


async def test_orphan_retry_respects_independent_assertions_and_installer_order(db):
    head, url = "b" * 40, "https://github.com/acme/app/pull/11"
    cmd = "npm run test:ci"
    key = published.command_key(cmd)
    order = ("npm ci", "npm install")
    sequence = list(map(published.command_key, order))
    for goal, setup in [("browser", order), ("persistence", order), ("runtime", order[::-1])]:
        record = dict(
            pr=url,
            commit=head,
            snapshot_sha=head,
            setup_check="checked",
            setup_scan=published.SETUP_SCAN,
        )
        published.record_check(
            record, head, cmd, published.CheckOutcome("failed", [goal]), prerequisites=setup
        )
        conv = await db.create_conversation("review", "model")
        await db.set_review_loop(conv, json.dumps({"project_key": "project", "shipped": record}))
        await db.delete_conversation(conv)

    async def retry(goals, prerequisites):
        return await db.resolve_orphan_check(
            url,
            head,
            "project",
            key,
            outcome=published.CheckOutcome("passed", passed_goals=goals),
            prerequisites=prerequisites,
        )

    assert await db.orphan_checks(url, head, "project", include_setup=True) == {key: sequence}
    assert await retry(["browser", "persistence"], []) == "incomplete"
    assert len(await db._publication_rows(url, head)) == 3
    partial = await retry(["browser"], sequence)
    assert partial == "incomplete" and partial.failed_goals == ("persistence",)
    assert len(await db._publication_rows(url, head)) == 2
    assert await retry(["persistence"], sequence) == "passed"
    assert await db.orphan_checks(url, head, "project", include_setup=True) == {key: sequence[::-1]}
    assert await retry(["runtime"], sequence) == "incomplete"
    assert await db.publication_problem(url, head)
    assert await retry(["runtime"], sequence[::-1]) == "passed"
    assert not await db.publication_problem(url, head)


@pytest.mark.skipif(
    not shutil.which("npm") or not shutil.which("node") or not sys.platform.startswith("linux"),
    reason="needs GNU env and npm",
)
async def test_real_offline_npm_chdir_skipped_script_does_not_clear_failure(tmp_path, monkeypatch):
    for key in ("offline", "audit", "fund"):
        monkeypatch.setenv("npm_config_" + key, "true" if key == "offline" else "false")
    monkeypatch.setenv("npm_config_cache", str(tmp_path / "cache"))
    root = tmp_path / "app"
    info = {"name": "frontend", "version": "1.0.0"}
    head = commit(
        root,
        {
            "frontend/.npmrc": "if-present=true\n",
            "frontend/package.json": json.dumps(info),
            "frontend/package-lock.json": json.dumps(
                {**info, "lockfileVersion": 3, "packages": {"": info}}
            ),
        },
    )
    setup = g.Check.manual("npm --prefix frontend ci --offline")
    check = g.Check.manual("env -C frontend npm run test:ci")
    events, record = await execute(root, head, [setup, check])
    assert [s for _, s, _ in events] == ["running", "passed", "running", "incomplete"]
    assert published.retry_plan(record) == {
        published.command_key(check.key): [published.command_key(setup.key)]
    }
    assert not g.matching_steps([check], published.retry_plan(record))
