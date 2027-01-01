"""Static prerequisites and opt-in, process-local inputs for guided checks."""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from dataclasses import dataclass, field

import yaml

from . import compose_checks, env_template


# These are test credentials, never substitutes for arbitrary API keys or URLs.
GENERATED = frozenset({"DJANGO_SECRET_KEY", "SECRET_KEY", "POSTGRES_PASSWORD", "APP_KEY"})
_POSTGRES_IMAGE = re.compile(r"postgres:[0-9]{1,2}(?:\.[0-9]{1,2})?(?:-alpine)?")
_POSTGRES = {
    "NAME": "POSTGRES_DB",
    "USER": "POSTGRES_USER",
    "PASSWORD": "POSTGRES_PASSWORD",
    "HOST": "POSTGRES_HOST",
    "PORT": "POSTGRES_PORT",
}
_DRIVER = {
    "PGHOSTADDR": "POSTGRES_HOST",
    "PGHOST": "POSTGRES_HOST",
    "PGPORT": "POSTGRES_PORT",
    "PGDATABASE": "POSTGRES_DB",
    "PGUSER": "POSTGRES_USER",
}
_UNSET = ("PGSERVICE", "PGSERVICEFILE", "PGPASSWORD", "PGPASSFILE")


@dataclass(frozen=True)
class Inputs:
    required: tuple[str, ...] = ()
    database: str = ""
    image: str = ""
    supplied: tuple[str, ...] = ()
    module: str = ""
    optional_credentials: tuple[str, ...] = ()
    uncertain: bool = False

    @property
    def credentials(self):
        return GENERATED.intersection((*self.required, *self.optional_credentials))

    @property
    def missing(self):
        return tuple(
            name
            for name in self.required
            if not os.environ.get(name, "present" if name in self.supplied else "")
        )


TEMPORARY = 1
DISPOSABLE = 2
INVALID = 4


def isolation(step):
    if step.custom:
        return 0
    return (TEMPORARY if step.prepare and step.inputs.credentials else 0) | (
        DISPOSABLE if step.disposable and step.inputs.image else 0
    )


def missing_settings(steps):
    missing = set()
    for step in steps:
        names = set(step.inputs.missing)
        if step.prepare:
            names.difference_update(GENERATED)
        if step.disposable:
            names.difference_update(_POSTGRES.values())
        missing.update(names)
    return "Missing settings · " + env_template._names(sorted(missing)) if missing else ""


def template_note(folder, directory):
    """Cross-framework advisory only. Empty examples need not be mandatory."""
    for filename in (".env.example", ".env.sample", ".env.template"):
        path = folder / filename
        if not path.is_file() or path.stat().st_size > env_template.MAX_BYTES:
            continue
        missing = []
        database = False
        for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            key, sep, value = line.partition("=")
            key = key.strip().removeprefix("export ")
            if not sep or not env_template._is_name(key):
                continue
            if key in {
                "DATABASE_URL",
                "DB_CONNECTION",
                "DB_HOST",
                "POSTGRES_HOST",
                "MYSQL_HOST",
                "SPRING_DATASOURCE_URL",
            }:
                database = True
            if not value.strip().strip("\"'") and not os.environ.get(key):
                missing.append(key)
        notes = []
        if missing:
            notes.append("Empty example settings · " + env_template._names(missing))
        if database:
            notes.append("Check test database access before running.")
        if notes:
            return f"[{directory}] {filename} · " + " ".join(notes)
    return ""


def _compose_references(text, names, credentials):
    """Read scalar values after YAML quoting, following aliases without expanding them."""
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    if not isinstance(root, yaml.MappingNode):
        return False
    complete = True
    pending = [(root, "root")]
    seen = set()
    while pending:
        node, scope = pending.pop()
        if (node, scope) in seen:
            continue
        seen.add((node, scope))
        if node.tag.startswith("!"):
            complete = False
        if isinstance(node, yaml.ScalarNode):
            value = node.value.replace("$$", "")
            credentials.update(
                GENERATED.intersection(re.findall(r"\$(?:\{)?([A-Za-z_]\w*)", value))
            )
            names.update(re.findall(r"\$\{([A-Za-z_]\w*):?\?", value))
            if scope == "environment" and value in GENERATED:
                credentials.add(value)
        elif isinstance(node, yaml.SequenceNode):
            pending.extend((item, scope) for item in node.value)
        else:
            for key, child in node.value:
                if not isinstance(key, yaml.ScalarNode):
                    complete = False
                    continue
                field = key.value
                child_scope = ""
                if key.tag == "tag:yaml.org,2002:merge":
                    child_scope = scope
                elif scope == "root" and field == "services":
                    child_scope = "services"
                elif scope == "services":
                    child_scope = "service"
                elif scope == "service" and field == "environment":
                    child_scope = "environment"
                elif (
                    scope == "environment"
                    and field in GENERATED
                    and child.tag == "tag:yaml.org,2002:null"
                ):
                    credentials.add(field)
                elif (scope, field) in {
                    ("root", "include"),
                    ("service", "extends"),
                    ("service", "env_file"),
                }:
                    complete = False
                pending.append((child, child_scope))
    return complete


def compose(manifests, dotenv):
    """Only direct required substitutions. Let Compose resolve dynamic expressions."""
    names = set()
    credentials = set()
    supplied = set()
    uncertain = False
    for path in manifests:
        try:
            text = compose_checks._read(path.parent, path)
            if not _compose_references(text, names, credentials):
                uncertain = True
        except (OSError, ValueError, RecursionError, yaml.YAMLError):
            uncertain = True
    if dotenv.is_file() and dotenv.stat().st_size <= env_template.MAX_BYTES:
        for line in dotenv.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            key, sep, value = line.partition("=")
            if sep and value.strip().strip("\"'"):
                supplied.add(key.strip().removeprefix("export "))
    return Inputs(
        tuple(sorted(n for n in names if env_template._is_name(n))),
        supplied=tuple(sorted(names & supplied)),
        optional_credentials=tuple(sorted(credentials - names)),
        uncertain=uncertain,
    )


def _module(path):
    if path.is_file() and path.stat().st_size <= 256 * 1024:
        return ast.parse(path.read_text(encoding="utf-8-sig"))
    return ast.Module(body=[], type_ignores=[])


def _value(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def _setting(node):
    if (
        isinstance(node, ast.Call)
        and ast.unparse(node.func) in ("os.environ.get", "os.getenv")
        and node.args
    ):
        return _value(node.args[0])
    if isinstance(node, ast.Subscript) and ast.unparse(node.value) == "os.environ":
        return _value(node.slice)
    return ""


def _image(root, folder):
    # Only the version of an official Postgres image is reused. No project
    # commands, volumes, networking, build contexts or service configuration.
    paths = compose_checks._manifest_paths(root, folder, [])
    if len(paths) != 1:
        return ""
    doc = compose_checks._manifest(root, paths[0]) or {}
    services = doc.get("services")
    if not isinstance(services, dict):
        return ""
    images = {
        s["image"]
        for s in services.values()
        if isinstance(s, dict)
        and isinstance(s.get("image"), str)
        and _POSTGRES_IMAGE.fullmatch(s["image"])
    }
    return images.pop() if len(images) == 1 else ""


def django(root, folder):
    """Inspect literal, project-relative Django settings without importing project code."""
    required = set()
    optional = set()
    database = image = ""
    try:
        launcher = _module(folder / "manage.py")
        declarations = [
            n
            for n in ast.walk(launcher)
            if isinstance(n, ast.Call)
            and len(n.args) == 2
            and _value(n.args[0]) == "DJANGO_SETTINGS_MODULE"
            and ast.unparse(n.func) == "os.environ.setdefault"
        ]
        module = _value(declarations[0].args[1]) if declarations else "settings"
        standard = (
            len(declarations) == 1
            and sum(_value(n) == "DJANGO_SETTINGS_MODULE" for n in ast.walk(launcher)) == 1
        )
        if not re.fullmatch(r"\w+(?:\.\w+)*", module):
            return Inputs()
        settings = _module(folder.joinpath(*module.split(".")).with_suffix(".py"))
        # Reject aliases, conditional writes, update(), subscripts and subsequent
        # assignments. The runtime check also catches changes made through imports.
        standard = (
            standard
            and sum(isinstance(n, ast.Name) and n.id == "DATABASES" for n in ast.walk(settings))
            == 1
        )
        for statement in settings.body:
            if not isinstance(statement, (ast.Assign, ast.AnnAssign)) or statement.value is None:
                continue
            value = statement.value
            targets = (
                statement.targets if isinstance(statement, ast.Assign) else (statement.target,)
            )
            is_database = any(isinstance(t, ast.Name) and t.id == "DATABASES" for t in targets)
            # Literal getenv/get lookups can inherit credentials even with defaults.
            # Offer overrides without making these optional settings mandatory.
            target = value
            while isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute):
                target = target.func.value
            for node in ast.walk(value):
                if isinstance(node, ast.Call):
                    optional.add(_setting(node))
                elif isinstance(node, ast.Subscript):
                    # A lookup nested in a conditional may never run. Still
                    # override inherited credentials when preparation is selected.
                    if is_database or node is target:
                        required.add(_setting(node))
                    else:
                        optional.add(_setting(node))
            if not is_database:
                continue
            database = image = ""
            if not isinstance(value, ast.Dict):
                continue
            if list(map(_value, value.keys)) != ["default"] or not isinstance(
                value.values[0], ast.Dict
            ):
                continue
            default = value.values[0]
            options = {_value(k): v for k, v in zip(default.keys, default.values)}
            engine = _value(options.get("ENGINE")).removeprefix("django.db.backends.")
            if engine in {"postgresql", "mysql", "oracle"}:
                database = engine
            if (
                standard
                and len(targets) == 1
                and engine == "postgresql"
                and not os.environ.get("DJANGO_SETTINGS_MODULE")
                and len(options) == len(default.keys)
                and set(options) <= {"ENGINE", "OPTIONS", *_POSTGRES}
                and all(_setting(options.get(k)) == v for k, v in _POSTGRES.items())
            ):
                extra = options.get("OPTIONS")
                if extra is None or (
                    isinstance(extra, ast.Dict)
                    and all(_value(k) == "connect_timeout" for k in extra.keys)
                ):
                    image = _image(root, folder)
    except (OSError, ValueError, TypeError, SyntaxError, RecursionError, yaml.YAMLError):
        pass  # Advisory detection must never suppress the normal Django checks.
    return Inputs(
        tuple(sorted(n for n in required if env_template._is_name(n))),
        database,
        image,
        module=module if image else "",
        optional_credentials=tuple(sorted(GENERATED.intersection(optional - required))),
    )


# Run inside the selected interpreter during normal Django settings import.
# Compare against the parent process's snapshot. The launcher can change
# its own environment before importing this module.
_GUARD = """
import hashlib as _hashlib
import importlib as _imports
import json as _json
import os as _os
from pathlib import Path as _Path
def _confirm(values):
    if _hashlib.sha256(_json.dumps(values).encode()).hexdigest() != _expected:
        raise RuntimeError("Temporary database destination mismatch")
def _confirm_environment():
    _confirm([_os.environ[var] for var in _mapping.values()])
    if (any(_os.environ.get(key) != _os.environ[var] for key, var in _driver.items())
        or any(key in _os.environ for key in _unset)):
        raise RuntimeError("Temporary database destination mismatch")
_confirm_environment()
_source = _imports.import_module(_module)
_confirm_environment()
_db = _source.DATABASES
if (set(_db) != {"default"}
    or _db["default"].get("ENGINE") != "django.db.backends.postgresql"
    or set(_db["default"]) - {*_mapping, "ENGINE", "OPTIONS"}
    or set(_db["default"].get("OPTIONS", {})) - {"connect_timeout"}):
    raise RuntimeError("Temporary database destination mismatch")
_confirm([str(_db["default"][key]) for key in _mapping])
globals().update({k:v for k,v in vars(_source).items() if k.isupper()})
_Path(__file__).with_suffix(".verified").touch()
"""


@contextmanager
def guarded_settings(inputs, overrides):
    """Verify effective settings in the same process, before Django initializes."""
    if not inputs.module or not overrides or "POSTGRES_PORT" not in overrides:
        yield overrides, None
        return
    with tempfile.TemporaryDirectory(
        prefix="polyglot-settings-", ignore_cleanup_errors=True
    ) as folder:
        name = "_polyglot_settings_" + secrets.token_hex(12)
        path = Path(folder) / (name + ".py")
        # Include the per-run random password in the comparison without
        # writing it, or any other connection values, into the module.
        expected = [str(overrides[var]) for var in _POSTGRES.values()]
        digest = hashlib.sha256(json.dumps(expected).encode()).hexdigest()
        path.write_text(
            f"_mapping={_POSTGRES!r}\n_expected={digest!r}\n_module={inputs.module!r}\n"
            f"_driver={_DRIVER!r}\n_unset={_UNSET!r}\n" + _GUARD,
            encoding="utf-8",
        )
        search = os.pathsep.join(filter(None, (folder, os.environ.get("PYTHONPATH"))))
        # libpq can use hostaddr instead of Django's HOST, or obtain a
        # second destination from a service definition.
        child = dict(overrides, DJANGO_SETTINGS_MODULE=name, PYTHONPATH=search)
        child.update({key: overrides[var] for key, var in _DRIVER.items()})
        child.update(dict.fromkeys(_UNSET))
        yield child, path.with_suffix(".verified")


def diagnosis(output, inputs, facts=None, *, database_verified=True):
    """Return a status and a safe hint. Never echo raw error text or arbitrary keys."""
    if facts is None:
        from .loop_verification import runner_results

        facts = runner_results(output)
    if (
        facts.failed
        or facts.failed_goals
        or facts.php[0] == "failed"
        or any(summary.result == "failed" for _, summary in facts.summaries)
        or (facts.playwright and facts.playwright.result == "failed")
    ):
        return (
            "failed",
            "The test runner reported a failure. Inspect the failing tests before retrying.",
        )
    for pattern in (
        r"required variable ([A-Za-z_]\w*) (?:is missing|has no value)",
        r"(?m)^KeyError: ['\"]([A-Z][A-Z0-9_]+)['\"]\s*$",
        r"Set the ([A-Z][A-Z0-9_]+) environment variable",
        r"(?:Missing environment variable|Environment variable not found):? ([A-Z][A-Z0-9_]+)",
    ):
        if match := re.search(pattern, str(output)):
            name = match[1]
            if name in inputs.required:
                action = (
                    "Retry with temporary test credentials."
                    if name in GENERATED
                    else "Configure the test environment and retry."
                )
                return "blocked", f"Missing setting · {name}. {action}"
            if name in GENERATED and database_verified:
                return "failed", f"Check the test environment for {name}."
    if not database_verified:
        return (
            "blocked",
            "Django did not confirm the disposable database destination. Check the settings and retry.",
        )
    text = str(output).lower()
    if inputs.database and any(
        token in text
        for token in (
            "could not translate host name",
            "password authentication failed",
            "could not connect to server",
            "connection refused",
            "failed to resolve host",
        )
    ):
        return (
            "blocked",
            "The test database is unreachable or rejected the connection. Check the database settings and access.",
        )

    for patterns, hint in (
        (
            ("no application encryption key has been specified", "missingencryptionkeyexception"),
            "Laravel needs an APP_KEY for testing. Check the test configuration.",
        ),
        (
            (
                "could not resolve placeholder",
                "missing environment variable",
                "environment variable not found",
                "undefined environment variable",
                "required variable ",
            ),
            "A required setting is missing. Check the committed example and the test environment.",
        ),
        (
            ("executable doesn't exist", "browser was not found"),
            "Install the required browser and check the browser test configuration.",
        ),
        (
            ("java_home is not defined", "java_home is not set", "no java runtime"),
            "Check the JDK installation and JAVA_HOME.",
        ),
        (
            ("netsdk", "compatible .net sdk"),
            "Check the installed .NET SDK and the project's target framework.",
        ),
        (
            ("missing go.sum entry", "updates to go.mod needed"),
            "Check go.mod and go.sum for missing dependencies.",
        ),
        (
            ("command timed out after",),
            "The 120-second limit was reached. Try a smaller check or run the longer test in CI.",
        ),
        (
            (
                "modulenotfounderror",
                "no module named",
                "cannot find module",
                "could not find driver",
                "cannot find package",
                "could not resolve dependencies",
                "classnotfoundexception",
                "no such file or directory: vendor/autoload.php",
            ),
            "A dependency is missing. Include dependency setup and check the project’s test extras.",
        ),
        (
            ("cannot connect to the docker daemon", "docker daemon socket"),
            "Check that Docker is running and your account can use it.",
        ),
        (
            (
                "connection refused",
                "econnrefused",
                "sqlstate[08006]",
                "sqlstate[hy000] [2002]",
                "could not connect to server",
                "could not translate host name",
                "failed to resolve host",
                "could not resolve host",
                "name or service not known",
                "getaddrinfo failed",
                "connection is bad",
                "password authentication failed",
            ),
            "A service is unavailable. Check the test database and server settings.",
        ),
        (("permission denied",), "Check access to the required files or service before retrying."),
        (
            ("no tests ran", "no tests found", "no tests were executed"),
            "No tests were discovered. Check the folder, runner and test filters.",
        ),
        (
            ("lock file", "lockfile", "package-lock.json"),
            "Check that the committed lockfile matches the dependency manifest.",
        ),
    ):
        if any(pattern in text for pattern in patterns):
            return "failed", hint
    return "failed", ""


class Unavailable(Exception):
    """Fixed, safe messages only."""


# The CLI's "default" context still honors DOCKER_HOST. Use the native
# local transport explicitly for the whole disposable database lifetime.
LOCAL_DOCKER = (
    "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
)


async def _docker(*args, password=None):
    executable = shutil.which("docker")
    if not executable:
        raise Unavailable("Docker is required for a disposable PostgreSQL database.")
    child = {k: v for k, v in os.environ.items() if not k.startswith("DOCKER_")}
    child.pop("POSTGRES_PASSWORD", None)
    if password:
        child["POSTGRES_PASSWORD"] = password
    proc = await asyncio.create_subprocess_exec(
        executable,
        "--host",
        LOCAL_DOCKER,
        *args,
        env=child,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), 15)
    except (TimeoutError, asyncio.CancelledError):
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        raise
    if proc.returncode:
        raise Unavailable("Check Docker and the local PostgreSQL image. No images are downloaded.")
    return stdout.decode(errors="replace").strip()


@dataclass
class Session:
    """Generated values never enter a command, check fingerprint, file or global environment."""

    values: dict = field(default_factory=dict, repr=False)
    containers: dict = field(default_factory=dict)
    databases: dict = field(default_factory=dict, repr=False)
    _daemon: str = field(default="", init=False, repr=False)

    async def _confirm_daemon(self):
        identity = await _docker("info", "--format", "{{.ID}}")
        if not identity or identity == "<no value>" or (self._daemon and self._daemon != identity):
            raise Unavailable("Could not confirm the original local Docker daemon.")
        self._daemon = identity

    def credentials(self, step):
        if not step.prepare or step.custom:
            return {}
        values = self.values.setdefault(step.directory, {})
        for name in step.inputs.credentials:
            if name not in values:
                values[name] = (
                    "base64:" + base64.b64encode(secrets.token_bytes(32)).decode("ascii")
                    if name == "APP_KEY"
                    else secrets.token_urlsafe(48)
                )
        return {k: v for k, v in values.items() if k in step.inputs.credentials}

    async def database(self, step):
        image = step.inputs.image
        if (
            not step.disposable
            or not image
            or step.custom
            or os.environ.get("DJANGO_SETTINGS_MODULE")
        ):
            raise Unavailable("Recheck the Django settings before using a temporary database.")
        if not _POSTGRES_IMAGE.fullmatch(image):
            raise Unavailable("Unsupported PostgreSQL image.")
        await self._confirm_daemon()
        if step.directory in self.databases:
            return self.databases[step.directory]
        password = secrets.token_urlsafe(48)
        name = "polyglot-db-" + secrets.token_hex(10)
        try:
            await _docker(
                "run",
                "--detach",
                "--rm",
                "--pull=never",
                "--name",
                name,
                "--publish",
                "127.0.0.1::5432",
                "--env",
                "POSTGRES_PASSWORD",
                image,
                password=password,
            )
        except (TimeoutError, asyncio.CancelledError):
            # Creation may have reached the daemon even if the CLI was interrupted.
            self.containers[name] = step.key
            raise
        self.containers[name] = step.key
        port = await _docker("port", name, "5432/tcp")
        if not re.fullmatch(r"127\.0\.0\.1:\d{1,5}", port):
            raise Unavailable("Could not confirm the temporary database port.")
        async with asyncio.timeout(40):
            while True:
                try:
                    await _docker("exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres")
                    break
                except Unavailable:
                    await asyncio.sleep(0.5)
        self.databases[step.directory] = dict(
            POSTGRES_PASSWORD=password,
            POSTGRES_DB="postgres",
            POSTGRES_USER="postgres",
            POSTGRES_HOST="127.0.0.1",
            POSTGRES_PORT=port.split(":")[1],
        )

        return self.databases[step.directory]

    async def close(self):
        self.databases.clear()
        self.values.clear()
        failures = []
        for name, key in self.containers.items():
            try:
                await self._confirm_daemon()
                await _docker("rm", "-f", "-v", name)
            except (OSError, Unavailable):
                failures.append((key, name))
        self.containers.clear()
        self._daemon = ""
        return failures
