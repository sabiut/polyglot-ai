"""Clean-copy prerequisites, disposable settings, real subprocesses and retry identity."""

import asyncio
import base64
from dataclasses import replace
import json
import os
import shutil
import subprocess

import pytest

from polyglot_ai.core.review import (
    guided_verification as g,
    published,
    verification_environment as env,
)
from tests.core.test_guided_verification import commit, execute, files


DJANGO = {
    "compose.yaml": """services:
  db:
    image: postgres:18-alpine
    environment:
      PASSWORD: ${POSTGRES_PASSWORD:?required}
      KEY: ${DJANGO_SECRET_KEY?required}
      DEBUG: ${DEBUG:-off}
      DOLLAR: $${UNUSED:?escaped}
    # ${COMMENT:?ignored}
""",
    "backend/manage.py": """import os
os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')
from config import settings
assert len(settings.SECRET_KEY) >= 40
""",
    "backend/config/settings.py": """import os
SECRET_KEY = os.environ['DJANGO_SECRET_KEY']
DATABASES = {'default': {
    'ENGINE':'django.db.backends.postgresql',
    'NAME':os.getenv('POSTGRES_DB','app'),
    'USER':os.environ.get('POSTGRES_USER','app'),
    'PASSWORD':os.environ['POSTGRES_PASSWORD'],
    'HOST':os.getenv('POSTGRES_HOST','db'),
    'PORT':os.getenv('POSTGRES_PORT','5432'),
}}
""",
}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in (*env.GENERATED, "DJANGO_SETTINGS_MODULE"):
        monkeypatch.delenv(name, raising=False)


def test_preflight_is_static_project_local_and_optional(tmp_path, monkeypatch):
    files(tmp_path, DJANGO)
    checks = g.discover(tmp_path).checks
    config, check, test = [s for s in checks if s.inputs.required]
    assert (
        config.inputs.missing
        == check.inputs.missing
        == test.inputs.missing
        == ("DJANGO_SECRET_KEY", "POSTGRES_PASSWORD")
    )
    assert test.inputs.image == "postgres:18-alpine" and test.inputs.database == "postgresql"
    assert not any(s.prepare or s.disposable for s in checks)
    assert not any(tmp_path.rglob("__pycache__"))
    monkeypatch.setenv("DJANGO_SECRET_KEY", "never disclose this")
    assert test.inputs.missing == ("POSTGRES_PASSWORD",)
    assert "never disclose" not in env.missing_settings([test])
    files(tmp_path, {".env.example": "POSTGRES_PASSWORD=changeme\n"})
    assert not g.discover(tmp_path).checks[0].inputs.missing
    assert test.inputs.missing == ("POSTGRES_PASSWORD",)


@pytest.mark.parametrize(
    "change", ["external", "dynamic", "override", "unknown", "multiple", "settings_module"]
)
def test_do_not_offer_an_unbound_database(tmp_path, change, monkeypatch):
    project = DJANGO.copy()
    if change == "external":
        project["compose.yaml"] = project["compose.yaml"].replace("postgres:", "some-org/postgres:")
    elif change == "override":
        project["compose.override.yaml"] = "services: {}"
    elif change == "dynamic":
        project["backend/config/settings.py"] += "DATABASES = load_another_database()\n"
    elif change == "unknown":
        project["backend/config/settings.py"] = project["backend/config/settings.py"].replace(
            "POSTGRES_HOST", "SQL_HOST"
        )
    elif change == "multiple":
        project["backend/config/settings.py"] = project["backend/config/settings.py"].replace(
            "{'default':", "{'other':{},'default':"
        )
    else:
        monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "live.settings")
    files(tmp_path, project)
    assert not any(step.inputs.image for step in g.discover(tmp_path).checks)


@pytest.mark.parametrize(
    "manifest",
    [
        "package.json",
        "composer.json",
        "go.mod",
        "pom.xml",
        "build.gradle",
        "sample.csproj",
        "pytest.ini",
    ],
)
def test_shared_template_advisory_keeps_values_private(tmp_path, manifest, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    files(tmp_path, {manifest: "{}", ".env.sample": "DATABASE_URL=\nOTHER=private_marker\n"})
    plan = g.discover(tmp_path)
    assert any("DATABASE_URL" in note and "database" in note for note in plan.notes)
    assert "private_marker" not in repr(plan)


def test_laravel_ephemeral_key_requires_opt_in(tmp_path):
    files(
        tmp_path,
        {
            "composer.json": "{}",
            "artisan": "",
            "config/app.php": "<?php return ['key' => env('APP_KEY')];",
        },
    )
    step = g.discover(tmp_path).checks[-1]
    session = env.Session()
    assert session.credentials(step) == {}
    approved = replace(step, prepare=True)
    key = session.credentials(approved)["APP_KEY"]
    assert key.startswith("base64:") and len(base64.b64decode(key[7:])) == 32
    assert key not in repr(session)
    assert not session.credentials(replace(approved, custom=True))
    assert session.credentials(approved)["APP_KEY"] == key
    assert session.credentials(replace(approved, directory="other"))["APP_KEY"] != key


@pytest.mark.parametrize(
    "message,part",
    [
        ("No module named private_marker", "dependency"),
        ("Cannot find module 'private_marker'", "dependency"),
        ("No application encryption key has been specified", "APP_KEY"),
        ("JAVA_HOME is not set", "JDK"),
        ("missing go.sum entry", "go.mod"),
        ("NETSDK1045", "SDK"),
        ("ECONNREFUSED", "service"),
        ("SQLSTATE[HY000] [2002]", "service"),
        ("Required variable PRIVATE_MARKER is missing a value", "required setting"),
        ("Executable doesn't exist", "browser"),
        ("Command timed out after 120s", "120-second"),
    ],
)
def test_shared_failure_diagnosis(message, part):
    status, hint = env.diagnosis(message, env.Inputs())
    assert status == "failed" and part in hint and "private_marker" not in hint.lower()


async def test_django_missing_input_and_real_recovery(tmp_path):
    sha = commit(tmp_path, DJANGO)
    files(tmp_path, {".env": "DJANGO_SECRET_KEY=private_marker"})
    async with published.clean_workspace(tmp_path, sha) as folder:
        check = next(
            step for step in g.discover(folder).checks if step.command.endswith("manage.py check")
        )
    events, record = await execute(tmp_path, sha, [check])
    assert events[-1][1] == "blocked" and "DJANGO_SECRET_KEY" in events[-1][2]
    assert "private_marker" not in repr((record, events))
    assert published.outstanding(record) == {published.command_key(check.key)}
    approved = replace(check, prepare=True)

    async def save(key, status):
        return published.record_check(record, sha, key, status)

    await g.run(tmp_path, sha, [approved], lambda: True, lambda *args: None, save, lambda: False)
    assert not published.outstanding(record) and record["install_result"] == "passed"
    assert "DJANGO_SECRET_KEY" not in json.dumps(record)
    assert not os.getenv("DJANGO_SECRET_KEY") and not (tmp_path / "backend/.env").exists()


async def test_real_compose_missing_variables_then_recovery(tmp_path):
    if (
        not shutil.which("docker")
        or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode
    ):
        pytest.skip("requires Compose")
    sha = commit(tmp_path, DJANGO)
    step = g.discover(tmp_path).checks[0]
    events, _ = await execute(tmp_path, sha, [step])
    assert events[-1][1] == "blocked" and any(key in events[-1][2] for key in step.inputs.required)
    events, _ = await execute(tmp_path, sha, [replace(step, prepare=True)])
    assert events[-1][1] == "passed"


@pytest.mark.parametrize("mode", ["ok", "cancel", "changed", "port", "error", "cleanup"])
async def test_disposable_postgres_lifetime(tmp_path, monkeypatch, mode):
    sha = commit(tmp_path, DJANGO)
    step = replace(g.discover(tmp_path).checks[-1], prepare=True, disposable=True)
    calls = []
    launches = []

    async def docker(*args, password=None):
        calls.append(args)
        if args[0] == "info":
            return "local-daemon"
        if args[0] == "run":
            assert "--pull=never" in args and "127.0.0.1::5432" in args
            assert password and password not in repr(args)
        if args[0] == "rm" and mode == "cleanup":
            raise env.Unavailable("failed")
        return "0.0.0.0:1234" if mode == "port" else "127.0.0.1:1234"

    async def run(folder, command, **kwargs):
        launches.append(command)
        values = kwargs["test_environment"]
        assert values["POSTGRES_HOST"] == "127.0.0.1" and values["POSTGRES_PORT"] == "1234"
        assert values["POSTGRES_PASSWORD"] and values["DJANGO_SECRET_KEY"]
        if mode == "cancel":
            raise asyncio.CancelledError
        if mode == "error":
            raise OSError
        return "passed"

    monkeypatch.setattr(env, "_docker", docker)
    monkeypatch.setattr(published, "run_in_copy", run)
    if mode == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await execute(tmp_path, sha, [step])
    else:
        events, _ = await execute(
            tmp_path, sha, [step], current=lambda: mode != "changed" or not calls
        )
        assert events[-1][1] == {
            "changed": "skipped",
            "error": "incomplete",
            "port": "blocked",
        }.get(mode, "passed")
        assert ("cleanup" in events[-1][2]) == (mode == "cleanup")
    assert bool(launches) == (mode not in {"port", "changed"})
    assert calls[0][0] == calls[-2][0] == "info"
    launch = next(c for c in calls if c[0] == "run")
    assert calls[-1] == ("rm", "-f", "-v", launch[launch.index("--name") + 1])


@pytest.mark.parametrize(
    "cmd",
    [
        "pytest",
        "npm test",
        "php artisan test",
        "./gradlew test",
        "mvn test",
        "go test ./...",
        "dotnet test",
        "custom",
    ],
)
def test_retry_includes_original_dependency_chain_only(cmd):
    unrelated = g.Check("Other", cmd, "other")
    one = g.Check("First", "setup", "pkg", setup=True)
    two = g.Check("Second", "install", "pkg", needs=(one.key,), setup=True)
    step = g.Check("Test", cmd, "pkg", needs=(two.key,), custom=cmd == "custom")
    steps = (unrelated, one, two, step)
    assert g.retry_steps(steps, ["passed", "passed", "passed", "failed"]) == (one, two, step)
    assert g.retry_steps(steps, ["passed", "failed", "blocked", "blocked"]) == (one, two, step)
    assert not g.retry_steps(steps, ["passed", "passed", "skipped", "skipped"])


@pytest.mark.parametrize(
    "reference",
    ["${POSTGRES_PASSWORD:?required}", "${POSTGRES_PASSWORD:-fallback}", "$POSTGRES_PASSWORD"],
)
def test_prepare_overrides_template_and_host_values(tmp_path, monkeypatch, reference):
    files(
        tmp_path,
        {
            ".env.example": "POSTGRES_PASSWORD=changeme\n",
            "compose.yaml": f"services:\n  db:\n    environment:\n      PASSWORD: {reference}\n",
        },
    )
    step = g.discover(tmp_path).checks[0]
    assert "--env-file" in step.command and not step.inputs.missing
    monkeypatch.setenv("POSTGRES_PASSWORD", "host-value")
    session = env.Session()
    assert session.credentials(step) == {}
    approved = replace(step, prepare=True)
    value = session.credentials(approved)["POSTGRES_PASSWORD"]
    assert value and value not in {"host-value", "changeme"}
    assert session.credentials(approved)["POSTGRES_PASSWORD"] == value
    assert os.environ["POSTGRES_PASSWORD"] == "host-value"
    assert value not in repr((session, step))


@pytest.mark.parametrize(
    "change",
    [
        "DATABASES['default'].update(HOST='shared-db',PORT='5432')",
        "db = DATABASES['default']\ndb['HOST']='shared-db'",
        "DATABASES['default']['TEST']={'NAME':'shared'}",
        "DATABASES = {}",
        "if True: DATABASES['other'] = {}",
    ],
)
def test_django_mutations_disable_disposable_choice(tmp_path, change):
    name = "backend/config/settings.py"
    files(tmp_path, {**DJANGO, name: DJANGO[name] + change + "\n"})
    steps = [s for s in g.discover(tmp_path).checks if "manage.py " in s.command]
    assert len(steps) == 2 and not any(s.inputs.image for s in steps)


@pytest.mark.parametrize("changed", [False, True])
async def test_real_django_destination_guard(tmp_path, changed):
    name = "backend/config/settings.py"
    launcher = """import os,importlib,pathlib
module = os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')
importlib.import_module(module)
pathlib.Path('initialized').touch()
"""
    files(
        tmp_path,
        {
            **DJANGO,
            "backend/manage.py": launcher,
            name: DJANGO[name]
            + ("globals()['DATABASES']['default']['HOST']='shared'\n" if changed else ""),
        },
    )
    folder = tmp_path / "backend"
    inputs = env.django(tmp_path, folder)
    assert inputs.module == "config.settings"
    settings = dict(
        POSTGRES_PASSWORD="dummy",
        POSTGRES_DB="test",
        POSTGRES_USER="user",
        POSTGRES_HOST="127.0.0.1",
        POSTGRES_PORT="6001",
        DJANGO_SECRET_KEY="key",
    )
    outcome = await published.run_in_copy(
        folder, "python manage.py check", inputs=inputs, test_environment=settings
    )
    assert outcome == ("blocked" if changed else "passed")
    assert (folder / "initialized").exists() is not changed
    assert "dummy" not in outcome.hint and "DJANGO_SETTINGS_MODULE" not in settings


@pytest.mark.parametrize(
    "summary",
    [
        "1 failed, 2 passed",
        "Ran 3 tests in 0.02s\nFAILED (failures=1)",
        "Tests: 1 failed, 2 passed, 3 total",
        "Tests: 3, Assertions: 4, Failures: 1.",
        "Tests run: 3, Failures: 1, Errors: 0, Skipped: 0",
        "3 tests completed, 1 failed",
        "FAIL\tapp/pkg\t0.011s",
        "Failed!  - Failed: 1, Passed: 2, Skipped: 0, Total: 3",
        "FAIL functional",
    ],
)
@pytest.mark.parametrize("noise", ["Connection refused", "KeyError: 'SECRET_KEY'"])
def test_runner_failure_outranks_environment_hints(summary, noise):
    status, hint = env.diagnosis(noise + "\n" + summary, env.Inputs(("SECRET_KEY",), "postgresql"))
    assert status == "failed" and "runner" in hint


@pytest.mark.parametrize(
    "cmd",
    [
        "pytest",
        "npm test",
        "php artisan test",
        "mvn test",
        "gradle test",
        "go test ./...",
        "dotnet test",
        "docker compose run app pytest",
        "custom",
    ],
)
async def test_failed_prerequisite_persists_selected_chain(tmp_path, monkeypatch, cmd):
    sha = commit(tmp_path, {"file": "data"})
    prefix = "docker compose " if cmd.startswith("docker compose ") else ""
    first = g.Check("Install", prefix + "installer", setup=True)
    second = g.Check("Prepare", prefix + "prepare", needs=(first.key,), setup=True)
    test = g.Check("Test", cmd, needs=(second.key,), custom=cmd == "custom")

    async def fail(folder, command, **kw):
        assert command == first.command
        return "failed"

    monkeypatch.setattr(published, "run_in_copy", fail)
    _, record = await execute(tmp_path, sha, [first, second, test])
    record = json.loads(json.dumps(record))
    key = published.command_key(test.key)
    assert published.commands(record, "blocked") == {published.command_key(second.key), key}
    for step in (first, second):
        published.record_check(record, sha, step.key, "passed")
    assert published.blocker(record) and published.retry_plan(record) == {
        key: [published.command_key(s.key) for s in (first, second)]
    }
    assert g.missing_setup([test], published.retry_plan(record))
    published.record_check(record, sha, test.key, "passed", prerequisites=[first.key, second.key])
    assert not published.blocker(record)


@pytest.mark.parametrize("mode", [1, 2, 3])
async def test_saved_isolation_and_failed_setup_survive_deleted_pr(db, tmp_path, monkeypatch, mode):
    sha = commit(tmp_path, {"file": ""})
    url = "https://github.com/acme/app/pull/42"
    setup = g.Check("Install", "npm ci", setup=True)
    test = g.Check(
        "Tests",
        "npm test",
        needs=(setup.key,),
        inputs=env.Inputs(("SECRET_KEY",), "postgresql", "postgres:18-alpine"),
        prepare=bool(mode & 1),
        disposable=bool(mode & 2),
    )

    async def fail(folder, command, **kw):
        assert command == setup.command
        return "failed"

    monkeypatch.setattr(published, "run_in_copy", fail)
    _, record = await execute(tmp_path, sha, [setup, test])
    key = published.command_key(test.key)
    pending = published.retry_plan(json.loads(json.dumps(record)))
    assert pending.isolation == {key: mode}
    weak = replace(test, prepare=False, disposable=False)
    assert not g.matching_steps([setup, weak], pending)
    assert g.matching_steps([setup, test], pending) == (setup, test)
    assert published.record_check(record.copy(), sha, test.key, "passed") == "blocked"
    record.update(pr=url, snapshot_sha=sha, setup_check="checked", setup_scan=published.SETUP_SCAN)
    origin = await db.create_conversation("recovery", "model")
    await db.set_review_loop(origin, json.dumps({"project_key": "p", "shipped": record}))
    await db.delete_conversation(origin)
    install = published.command_key(setup.key)
    await db.resolve_orphan_check(url, sha, "p", install)
    saved = await db.orphan_checks(url, sha, "p", include_setup=True)
    assert saved == {key: [install]} and saved.isolation == {key: mode}
    assert await db.resolve_orphan_check(url, sha, "p", key, prerequisites=[install]) == "blocked"
    assert await db.publication_problem(url, sha)
    assert (
        await db.resolve_orphan_check(
            url,
            sha,
            "p",
            key,
            outcome=published.CheckOutcome("passed", isolation=3),
            prerequisites=[install],
        )
        == "passed"
    )
    assert not await db.publication_problem(url, sha)


async def test_restored_preview_retains_only_matching_preflight_notes(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    sha = commit(
        tmp_path,
        {
            **DJANGO,
            "backend/.env.sample": "DATABASE_URL=\n",
            "other/go.mod": "",
            "other/.env.example": "OTHER_SETTING=\n",
        },
    )
    test = next(c for c in g.discover(tmp_path).checks if "manage.py test" in c.key)
    plan = await g.suggest(tmp_path, sha, recovery={published.command_key(test.key): []})
    assert plan.notes == g.notes_for(plan.checks)
    assert "DATABASE_URL" in repr(plan.notes) and "Django" in repr(plan.notes)
    assert "OTHER_SETTING" not in repr(plan.notes)


@pytest.mark.parametrize(
    "field", ["POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"]
)
async def test_real_django_launcher_cannot_change_expected_destination(tmp_path, field):
    launcher = f"""import importlib, os
module = os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')
os.environ[{field!r}] = 'changed'
importlib.import_module(module)
"""
    files(
        tmp_path,
        {
            **DJANGO,
            "backend/manage.py": launcher,
            "backend/config/settings.py": "from pathlib import Path\nPath('imported').touch()\n"
            + DJANGO["backend/config/settings.py"],
        },
    )
    folder = tmp_path / "backend"
    inputs = env.django(tmp_path, folder)
    assert inputs.image
    settings = dict(
        POSTGRES_PASSWORD="dummy-secret",
        POSTGRES_DB="temporary-db",
        POSTGRES_USER="user",
        POSTGRES_HOST="127.0.0.1",
        POSTGRES_PORT="6001",
        DJANGO_SECRET_KEY="key",
    )
    with env.guarded_settings(inputs, settings) as (_, marker):
        script = marker.with_suffix(".py").read_text(encoding="utf-8")
        assert all(value not in script for value in ("dummy-secret", "temporary-db", "127.0.0.1"))
    outcome = await published.run_in_copy(
        folder, "python manage.py check", inputs=inputs, test_environment=settings
    )
    assert outcome == "blocked" and "destination" in outcome.hint
    assert not (folder / "imported").exists()


async def test_real_django_missing_key_before_database_validation(tmp_path):
    launcher = """import os, importlib
module = os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')
importlib.import_module(module)
"""
    files(tmp_path, {**DJANGO, "backend/manage.py": launcher})
    folder = tmp_path / "backend"
    inputs = env.django(tmp_path, folder)
    settings = dict(
        POSTGRES_PASSWORD="dummy",
        POSTGRES_DB="test",
        POSTGRES_USER="user",
        POSTGRES_HOST="127.0.0.1",
        POSTGRES_PORT="6001",
    )
    outcome = await published.run_in_copy(
        folder, "python manage.py check", inputs=inputs, test_environment=settings
    )
    assert outcome == "blocked" and "DJANGO_SECRET_KEY" in outcome.hint
    assert "temporary test credentials" in outcome.hint and "destination" not in outcome.hint
    settings["DJANGO_SECRET_KEY"] = "temporary"
    assert (
        await published.run_in_copy(
            folder, "python manage.py check", inputs=inputs, test_environment=settings
        )
        == "passed"
    )


@pytest.mark.parametrize("getter", ["os.getenv", "os.environ.get"])
async def test_real_django_optional_credentials_override_host_only_with_consent(
    tmp_path, monkeypatch, getter
):
    path = "backend/config/settings.py"
    config = (
        DJANGO[path]
        .replace(
            "SECRET_KEY = os.environ['DJANGO_SECRET_KEY']",
            f"SECRET_KEY: str = {getter}('DJANGO_SECRET_KEY','local')",
        )
        .replace("os.environ['POSTGRES_PASSWORD']", f"{getter}('POSTGRES_PASSWORD')")
    )
    config += "OTHER=os.getenv('THIRD_PARTY_KEY')\n"
    launcher = (
        DJANGO["backend/manage.py"]
        + """
assert settings.SECRET_KEY != 'host-secret'
assert settings.DATABASES['default']['PASSWORD'] != 'host-password'
assert settings.OTHER == 'keep-me'
"""
    )
    sha = commit(tmp_path, {**DJANGO, path: config, "backend/manage.py": launcher})
    check = next(
        step for step in g.discover(tmp_path).checks if step.command.endswith("manage.py check")
    )
    assert not check.inputs.required and not check.inputs.missing
    assert check.inputs.credentials == {"POSTGRES_PASSWORD", "DJANGO_SECRET_KEY"}
    monkeypatch.setenv("DJANGO_SECRET_KEY", "host-secret")
    monkeypatch.setenv("POSTGRES_PASSWORD", "host-password")
    monkeypatch.setenv("THIRD_PARTY_KEY", "keep-me")
    assert env.Session().credentials(check) == {}
    events, record = await execute(tmp_path, sha, [replace(check, prepare=True)])
    assert events[-1][1] == "passed"
    assert os.environ["POSTGRES_PASSWORD"] == "host-password" and "host-password" not in repr(
        record
    )


@pytest.mark.parametrize("change", ["", "PGHOSTADDR", "PGSERVICE"])
async def test_real_django_driver_isolation(tmp_path, monkeypatch, change):
    inherited = {
        "PGHOSTADDR": "127.0.0.2",
        "PGHOST": "other",
        "PGPORT": "9999",
        "PGDATABASE": "other",
        "PGUSER": "other",
        "PGSERVICE": "other",
        "PGSERVICEFILE": "other",
        "PGPASSWORD": "inherited",
        "PGPASSFILE": "other",
    }
    for key, value in inherited.items():
        monkeypatch.setenv(key, value)
    launcher = """import os, importlib
module = os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')
assert os.environ['PGHOSTADDR'] == os.environ['PGHOST'] == '127.0.0.1'
assert os.environ['PGPORT'] == '6001'
assert os.environ['PGDATABASE'] == 'test'
assert os.environ['PGUSER'] == 'user'
assert not {'PGSERVICE','PGSERVICEFILE','PGPASSWORD','PGPASSFILE'}.intersection(os.environ)
importlib.import_module(module)
"""
    path = "backend/config/settings.py"
    settings = DJANGO[path] + (f"\nos.environ[{change!r}] = 'other'\n" if change else "")
    files(tmp_path, {**DJANGO, "backend/manage.py": launcher, path: settings})
    folder = tmp_path / "backend"
    inputs = env.django(tmp_path, folder)
    assert inputs.module
    overrides = dict(
        POSTGRES_PASSWORD="dummy",
        POSTGRES_DB="test",
        POSTGRES_USER="user",
        POSTGRES_HOST="127.0.0.1",
        POSTGRES_PORT="6001",
        DJANGO_SECRET_KEY="dummy",
    )
    outcome = await published.run_in_copy(
        folder, "python manage.py check", inputs=inputs, test_environment=overrides
    )
    assert outcome == ("blocked" if change else "passed")
    assert all(os.environ[key] == value for key, value in inherited.items())
    assert inherited.keys().isdisjoint(overrides)


@pytest.mark.parametrize(
    "declaration",
    [
        "[POSTGRES_PASSWORD, SECRET_KEY=, APP_KEY=explicit, API_TOKEN]",
        "{POSTGRES_PASSWORD: null, SECRET_KEY: '', APP_KEY: explicit, API_TOKEN: null}",
        "\n      POSTGRES_PASSWORD:\n      SECRET_KEY: ''",
    ],
)
def test_compose_inherited_credentials_only(tmp_path, monkeypatch, declaration):
    monkeypatch.setenv("POSTGRES_PASSWORD", "inherited-value")
    files(
        tmp_path,
        {
            "compose.yaml": f"services:\n  db:\n    image: postgres:16\n    environment: {declaration}\n"
        },
    )
    step = g.discover(tmp_path).checks[0]
    assert not step.inputs.required and step.inputs.credentials == {"POSTGRES_PASSWORD"}
    session = env.Session()
    assert not session.credentials(step)
    value = session.credentials(replace(step, prepare=True))["POSTGRES_PASSWORD"]
    assert value and value != os.environ["POSTGRES_PASSWORD"]


@pytest.mark.parametrize(
    "expression,required",
    [
        ("os.environ['DJANGO_SECRET_KEY'].strip().rstrip()", True),
        ("os.environ['DJANGO_SECRET_KEY'] if enabled else 'fallback'", False),
    ],
)
def test_nested_django_credentials(tmp_path, monkeypatch, expression, required):
    path = "backend/config/settings.py"
    files(tmp_path, {**DJANGO, path: "import os\nSECRET_KEY = " + expression})
    step = next(c for c in g.discover(tmp_path).checks if c.command.endswith("manage.py check"))
    assert ("DJANGO_SECRET_KEY" in step.inputs.missing) == required
    monkeypatch.setenv("DJANGO_SECRET_KEY", "host-secret")
    session = env.Session()
    assert not session.credentials(step)
    assert session.credentials(replace(step, prepare=True))["DJANGO_SECRET_KEY"] != "host-secret"


@pytest.mark.parametrize("action", ["info", "run", "port", "exec", "rm"])
async def test_disposable_docker_pins_local_socket(monkeypatch, action):
    from unittest.mock import AsyncMock

    for key in (
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
        "DOCKER_TLS_VERIFY",
        "DOCKER_CERT_PATH",
    ):
        monkeypatch.setenv(key, "inherited")
    monkeypatch.setenv("POSTGRES_PASSWORD", "host-value")
    monkeypatch.setattr(env.shutil, "which", lambda _: "docker")
    proc = AsyncMock()
    proc.returncode = 0
    proc.communicate.return_value = (b"ok", b"")
    launch = AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    password = "temporary" if action == "run" else None
    await env._docker(action, password=password)
    endpoint = (
        "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
    )
    assert launch.call_args.args == ("docker", "--host", endpoint, action)
    child = launch.call_args.kwargs["env"]
    assert not any(key.startswith("DOCKER_") for key in child)
    assert child.get("POSTGRES_PASSWORD") == password
    assert (
        os.environ["DOCKER_HOST"] == "inherited" and os.environ["POSTGRES_PASSWORD"] == "host-value"
    )


@pytest.mark.parametrize("original", ["", "daemon-a"])
async def test_disposable_docker_checks_identity_before_creation_reuse_and_cleanup(
    monkeypatch, original
):
    calls = []
    identity = original

    async def docker(*args, **kwargs):
        calls.append(args[0])
        return {"info": identity, "port": "127.0.0.1:6001"}.get(args[0], "")

    monkeypatch.setattr(env, "_docker", docker)
    db = env.Session()
    step = g.Check(
        "Django", "python manage.py test", disposable=True, inputs=env.Inputs(image="postgres:16")
    )
    if not original:
        with pytest.raises(env.Unavailable):
            await db.database(step)
        assert calls == ["info"]
        return
    await db.database(step)
    identity = "daemon-b"
    with pytest.raises(env.Unavailable):
        await db.database(step)
    assert await db.close()
    assert calls == ["info", "run", "port", "exec", "info", "info"]


@pytest.mark.parametrize(
    "template",
    [
        "x-vars: &vars\n  POSTGRES_PASSWORD:\nservices:\n  db:\n    environment:\n      <<: *vars\n      SECRET_KEY: $SECRET_KEY\n",
        "x-base: &base\n  environment: [POSTGRES_PASSWORD, SECRET_KEY]\nservices:\n  db:\n    <<: [*base]\n",
        'services:\n  db:\n    environment:\n      POSTGRES_PASSWORD: "example # ${POSTGRES_PASSWORD:?required}" # $APP_KEY\n      SECRET_KEY: $SECRET_KEY\n',
        "services:\n  db:\n    environment:\n      POSTGRES_PASSWORD: |-\n        prefix # $POSTGRES_PASSWORD\n      SECRET_KEY: $SECRET_KEY\n",
    ],
)
def test_compose_credential_yaml_rules(tmp_path, monkeypatch, template):
    files(tmp_path, {"compose.yaml": template})
    monkeypatch.setenv("POSTGRES_PASSWORD", "synthetic-host-marker")
    step = g.discover(tmp_path).checks[0]
    assert step.inputs.credentials == {"POSTGRES_PASSWORD", "SECRET_KEY"}
    assert not step.inputs.uncertain
    assert ("POSTGRES_PASSWORD" in step.inputs.required) == (":?required" in template)
    values = env.Session().credentials(replace(step, prepare=True))
    assert values["POSTGRES_PASSWORD"] != os.environ["POSTGRES_PASSWORD"]


@pytest.mark.parametrize(
    "template",
    [
        "include: [other.yaml]\nservices: {}",
        "services: {web: {env_file: example.env}}",
        "services: [",
        "services: {web: {environment: !override [APP_KEY]}}",
    ],
)
def test_compose_credential_uncertainty_is_visible_on_retry(tmp_path, template):
    files(tmp_path, {"compose.yaml": template})
    plan = g.discover(tmp_path)
    assert plan.checks[0].inputs.uncertain
    assert any("inherited settings" in note for note in plan.notes)
    assert g.notes_for(g.retry_steps(plan.checks, ["failed"])) == plan.notes


def test_real_compose_credential_overrides_yaml(tmp_path, monkeypatch):
    if (
        not shutil.which("docker")
        or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode
    ):
        pytest.skip("requires Compose")
    files(
        tmp_path,
        {
            "compose.yaml": """x-shared: &shared
  POSTGRES_PASSWORD:
services:
  db:
    image: postgres:16
    environment:
      <<: *shared
      NOTE: "prefix # $DJANGO_SECRET_KEY"
      SECOND: $$SECRET_KEY
"""
        },
    )
    monkeypatch.setenv("POSTGRES_PASSWORD", "inherited")
    monkeypatch.setenv("DJANGO_SECRET_KEY", "inherited")
    step = g.discover(tmp_path).checks[0]
    values = env.Session().credentials(replace(step, prepare=True))
    config = json.loads(
        subprocess.check_output(
            [
                "docker",
                "compose",
                "-p",
                "temporary-fixture",
                "-f",
                "compose.yaml",
                "config",
                "--format",
                "json",
            ],
            cwd=tmp_path,
            env={**os.environ, **values},
        )
    )
    rendered = config["services"]["db"]["environment"]
    assert rendered["POSTGRES_PASSWORD"] == values["POSTGRES_PASSWORD"]
    assert rendered["NOTE"] == "prefix # " + values["DJANGO_SECRET_KEY"]
    assert "SECRET_KEY" not in values
