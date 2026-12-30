"""Shared test fixtures."""

from __future__ import annotations

import os
import shutil
import subprocess

import keyring
import keyring.backend
import keyring.core
import pytest
import pytest_asyncio

from polyglot_ai.core import aws_resources
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.database import Database

_REAL_RUNNING_INSTANCES = aws_resources.running_instances

# The developer's own ``aws`` program, if this machine has one. No test
# may start it: it would run with their credentials against their
# account. Replacing ``aws_cli.run`` per test is not enough, because a
# panel's background thread can outlive its test, and once that test's
# stand-in is removed the thread's next call reached the real program
# (three AWS panel tests did this on every run). So the block sits
# where every route ends, and stays for the whole session. A test that
# puts its own stand-in ``aws`` first on PATH still runs that.
_REAL_AWS = shutil.which("aws")
_Popen = subprocess.Popen


class _NoRealAws(_Popen):
    def __init__(self, args, *rest, **kwargs):
        program = args[0] if isinstance(args, (list, tuple)) and args else args
        if _REAL_AWS and isinstance(program, str) and os.path.basename(program) == "aws":
            env = kwargs.get("env") or os.environ
            if shutil.which("aws", path=env.get("PATH")) == _REAL_AWS:
                self._child_created = False  # what Popen's own cleanup looks at
                raise FileNotFoundError("Tests don't run the real AWS CLI.")
        super().__init__(args, *rest, **kwargs)


if _REAL_AWS:
    subprocess.Popen = _NoRealAws


@pytest.fixture(autouse=True)
def _no_instance_lookup_in_tests(monkeypatch):
    """No test reaches the AWS CLI through the connection dialog by accident.

    The dialog lists the account's running EC2 instances whenever
    Session Manager is the route, in the background. On a developer's
    machine that would run ``aws`` with their own credentials from any
    test that opens such a dialog. Tests of the lookup itself ask for
    :func:`real_running_instances` and replace the CLI underneath it.
    """
    monkeypatch.setattr(aws_resources, "running_instances", lambda profile="", region="": ([], ""))


@pytest.fixture(autouse=True)
def _no_real_ai_accounts_in_tests(monkeypatch, tmp_path):
    """No test reaches the developer's own AI accounts by accident.

    Opening Settings looks up the Claude Code sign-in by running the
    ``claude`` CLI, and a failed request records the model as
    unavailable in the app's data directory. On a developer's machine
    that would run their CLI and write to their real settings from any
    test that opens the dialog or exercises an error path. Here the CLI
    is "not installed" and the record lives in a temporary file; tests
    of either put their own stand-in on top.
    """
    from polyglot_ai.core.ai import claude_oauth, gemini_oauth, model_availability, model_catalog

    real_which = claude_oauth.shutil.which
    monkeypatch.setattr(
        claude_oauth.shutil,
        "which",
        lambda name, *a, **kw: None if name in ("claude", "agy") else real_which(name, *a, **kw),
    )
    # ... nor found where its installer puts it, on a machine that has it.
    monkeypatch.setattr(gemini_oauth, "_INSTALL_DIR", tmp_path / "no-agy-here")
    previous = model_availability.use_store(
        model_availability.ModelAvailability(tmp_path / "model-availability.json")
    )
    yield
    model_availability.use_store(previous)
    model_catalog.forget_learned()


# What a program started by a test uses, and what the app would fall back
# to in a thread that outlives its test's stand-in below: a keyring that
# stores nothing, never the desktop's own.
os.environ["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"


class MemoryKeyring(keyring.backend.KeyringBackend):
    """Holds secrets for one test, in memory."""

    priority = 1

    def __init__(self):
        super().__init__()
        self.items = {}

    def get_password(self, service, username):
        return self.items.get((service, username))

    def set_password(self, service, username, password):
        self.items[(service, username)] = password

    def delete_password(self, service, username):
        self.items.pop((service, username), None)


@pytest.fixture(autouse=True)
def _no_machine_npm_settings(monkeypatch, tmp_path):
    """Keep this machine's npm settings from deciding whether a check counts.

    ``if-present`` in the developer's own ``~/.npmrc`` or environment makes
    npm scripts optional, which changes what a quiet exit proves.
    """
    for name in list(os.environ):
        if name.lower().startswith("npm_config_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("NPM_CONFIG_USERCONFIG", str(tmp_path / "no-user-npmrc"))
    monkeypatch.setenv("NPM_CONFIG_GLOBALCONFIG", str(tmp_path / "no-global-npmrc"))


@pytest.fixture(autouse=True)
def memory_keyring(monkeypatch):
    """No test reaches the developer's own keyring by accident.

    The app keeps API keys, database passwords and MCP secrets there.
    Any test that built the main window asked it for the password of
    every database connection saved on the machine: read silently while
    the keyring was unlocked, and an "Authentication required" prompt in
    the middle of a run when it was not. Each test gets an empty keyring
    of its own; tests of a missing or failing keyring replace
    ``keyring.get_keyring`` on top of this as before.
    """
    store = MemoryKeyring()
    monkeypatch.setattr(keyring.core, "_keyring_backend", store)
    return store


@pytest.fixture
def real_running_instances():
    return _REAL_RUNNING_INSTANCES


@pytest.fixture
def event_bus() -> EventBus:
    return EventBus()


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.db")
    await database.init()
    yield database
    await database.close()
