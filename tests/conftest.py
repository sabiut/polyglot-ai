"""Shared test fixtures."""

from __future__ import annotations

import pytest
import pytest_asyncio

from polyglot_ai.core import aws_resources
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.database import Database

_REAL_RUNNING_INSTANCES = aws_resources.running_instances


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
