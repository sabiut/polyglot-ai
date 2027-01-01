"""Desktop clean-copy recovery stays explicit and tied to the original selection."""

import shutil

import pytest

from polyglot_ai.core.review import guided_verification as g, published
from polyglot_ai.ui import theme_colors as tc
from polyglot_ai.ui.dialogs.commit_verification import GuidedVerification, VerificationProgress
from tests.ui import test_chat_review_loop as loop_tests

project = loop_tests.project  # Shared Git fixture.


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_progress_retry_preview_and_command_details(qtbot, tmp_path, theme, monkeypatch):
    monkeypatch.setattr(tc, "_current_theme", theme)
    monkeypatch.delenv("DJANGO_SECRET_KEY", raising=False)
    sha = "e" * 40
    setup = g.Check("Setup", "pip install -r requirements.txt", "backend", setup=True)
    test = g.Check(
        "Tests",
        "python manage.py test",
        "backend",
        needs=(setup.key,),
        inputs=g.environment.Inputs(("DJANGO_SECRET_KEY",), "postgresql", "postgres:18-alpine"),
    )
    steps = (setup, test, g.Check("Independent", "npm test", "web"))
    previews = []
    w = VerificationProgress(None, sha, steps, retry=previews.append)
    w.open()
    assert not w.retry.isVisible() and w.details[1].isHidden()
    w.expand.click()
    assert w.details[1].isVisible() and "backend" in w.details[1].text()
    w.update_step(0, "failed", "Missing dependency")
    w.update_step(1, "skipped", "Setup failed")
    w.update_step(2, "passed", "")
    w.finish_checks()
    assert "Action required" in w.windowTitle() and "1 blocked" in w.title.text()
    assert "100%" not in w.bar.text() and w.retry.isVisible()
    assert len({s.styleSheet() for s in w.status}) == 3
    assert w.notes[0].text() == "Missing dependency"
    w.retry.click()
    assert previews == [(setup, test)]
    dialog = GuidedVerification(None, tmp_path, sha, {})
    qtbot.addWidget(dialog)
    dialog.preview_retry(previews[0])
    dialog.open()
    assert dialog.selection == (setup, test)
    assert "DJANGO_SECRET_KEY" in dialog.preflight.text()
    assert not dialog.prepare_inputs.isChecked() and not dialog.postgres.isChecked()
    dialog.prepare_inputs.click()
    dialog.postgres.click()
    assert dialog.preflight.isHidden() and dialog.selection[1].disposable
    assert dialog.selection[1].prepare and not dialog.selection[0].prepare
    assert dialog.selection[1].key == test.key
    dialog.items[0][1].click()
    assert not dialog.selection and not dialog.action.isEnabled()
    dialog.reject()


@pytest.mark.parametrize("status", ["passed", "skipped", "incomplete", "cleanup", "blocked"])
def test_outcome_distinct_from_completion(qtbot, status):
    progress = VerificationProgress(
        None, "abc", [g.Check("Test", "go test ./...")], retry=lambda _: False
    )
    progress.open()
    progress.update_step(0, "passed" if status == "cleanup" else status, "")
    if status == "cleanup":
        progress.update_step(0, "passed", "Cleanup failed")
    progress.finish_checks()
    assert ("Selected checks passed" in progress.title.text()) == (status == "passed")
    assert progress.retry.isVisible() == (status in {"incomplete", "blocked"})
    if progress.retry.isVisible():
        progress.retry.click()
        assert progress.isVisible() and "refresh" in progress.message.text()
    progress.reject()


def test_retry_preserves_private_custom_command_and_setup_only_in_preview(qtbot, tmp_path):
    original = g.execution_plan([g.Check.manual("npm ci"), g.Check.manual("npm run test:unit")])
    record = {"commit": "a" * 40}
    published.record_check(
        record, record["commit"], original[-1].key, "failed", prerequisites=[original[0].key]
    )
    w = GuidedVerification(None, tmp_path, record["commit"], record)
    qtbot.addWidget(w)
    w.preview_retry(g.retry_steps(original, ["passed", "failed"]))
    assert w.selection == original and w.action.isEnabled()
    assert "test:unit" not in repr(record)
    w.items[0][1].click()
    assert not w.action.isEnabled()


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
async def test_retry_button_runs_only_confirmed_checks_in_original_commit(
    qtbot, project, monkeypatch
):
    from tests.ui.test_chat_review_loop import _buttons, _ready_to_ship, _until, _git
    from tests.core.test_guided_verification import files

    monkeypatch.delenv("DJANGO_SECRET_KEY", raising=False)
    # Use the review fixture's byte-preserving Git configuration. Windows
    # autocrlf would otherwise change the reviewed upload.py during commit.
    files(
        project,
        {
            "backend/manage.py": "import os\nos.environ.setdefault('DJANGO_SETTINGS_MODULE','settings')\nimport settings\n",
            "backend/settings.py": "import os\nSECRET_KEY = os.environ['DJANGO_SECRET_KEY']\n",
        },
    )
    _git(project, "add", "backend")
    _git(project, "commit", "-qm", "Add Django checks")
    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)

    async def run_selection(dialog, expected):
        assert dialog.action.isEnabled(), dialog.labelText()
        dialog.action.click()

        # Wait for completion independently of the expected verdict so a
        # rejected snapshot or skipped check reports its actual reason.
        def completed():
            return [
                w
                for w in panel.findChildren(VerificationProgress)
                if w.isVisible() and w.done_running
            ]

        await _until(lambda: not panel._shipping and completed(), timeout=20)
        (progress,) = completed()
        assert progress.sha == state.shipped["commit"]
        assert progress.results == expected, (
            progress.message.text(),
            [n.text() for n in progress.notes],
        )
        return progress

    _buttons(panel)["Commit"].click()
    await _until(
        lambda: not panel._shipping and "Verify local commit…" in _buttons(panel), timeout=20
    )
    assert state.shipped.get("setup_check") == "checked", state.shipped.get("setup_reason")
    _buttons(panel)["Verify local commit…"].click()
    page = panel.findChild(GuidedVerification)
    await _until(lambda: page.loaded, timeout=20)
    page.clear_checks()
    for step, box in page.items:
        if step.command.endswith("manage.py check") or "compileall" in step.command:
            box.click()
    assert len(page.selection) == 2, page.labelText()
    blocked = published.command_key(page.selection[1].key)
    progress = await run_selection(page, ["passed", "blocked"])
    assert published.outstanding(state.shipped) == {blocked}
    progress.retry.click()
    preview = next(w for w in panel.findChildren(GuidedVerification) if w.isVisible())
    assert len(preview.selection) == 1 and preview.selection[0].command.endswith("manage.py check")
    assert published.command_key(preview.selection[0].key) == blocked
    assert not preview.selection[0].prepare
    preview.prepare_inputs.click()
    assert preview.selection[0].prepare
    retry = await run_selection(preview, ["passed"])
    assert not published.outstanding(state.shipped)
    assert len(published.commands(state.shipped, "passed")) == 2
    assert not (project / ".env").exists()
    retry.reject()


@pytest.mark.parametrize("path", ["immediate", "saved", "deleted"])
def test_retry_requires_fresh_consent_and_restores_warnings(qtbot, tmp_path, path):
    from PyQt6.QtWidgets import QLabel
    from dataclasses import replace

    sha = "a" * 40
    step = g.Check(
        "Tests",
        "python manage.py test",
        inputs=g.environment.Inputs(("SECRET_KEY",), "postgresql", "postgres:18-alpine"),
        notes=("Check fixture database access.",),
    )
    record = {"commit": sha}
    published.record_check(record, sha, step.key, published.CheckOutcome("failed", isolation=3))
    dialog = GuidedVerification(
        None,
        tmp_path,
        sha,
        record if path == "saved" else {},
        recovery=path == "deleted",
        retry_plan=published.retry_plan(record) if path == "deleted" else None,
    )
    qtbot.addWidget(dialog)
    if path == "immediate":
        dialog.preview_retry(
            g.retry_steps([replace(step, prepare=True, disposable=True)], ["failed"])
        )
    else:
        dialog.populate(g.Plan(("Django",), (step,), step.notes))
    dialog.open()
    assert any(step.notes[0] in label.text() for label in dialog.findChildren(QLabel))
    assert not dialog.prepare_inputs.isChecked() and not dialog.postgres.isChecked()
    assert not dialog.action.isEnabled()
    dialog.prepare_inputs.click()
    assert not dialog.action.isEnabled()
    dialog.postgres.click()
    assert dialog.action.isEnabled()
    if path == "saved":
        dialog.clear_checks()
        dialog.setTextValue(step.command)
        assert not dialog.action.isEnabled()
    dialog.reject()


@pytest.mark.parametrize("result", ["failed", "incomplete", "blocked", "passed"])
async def test_stop_during_setup_preserves_only_blocked_dependents(
    qtbot, tmp_path, monkeypatch, result
):
    from tests.core.test_guided_verification import commit

    sha = commit(tmp_path, {"manifest": ""})
    first = g.Check("Install", "npm ci", setup=True)
    second = g.Check("Prepare", "prepare", needs=(first.key,), setup=True)
    test = g.Check("Tests", "npm test", needs=(second.key,))
    steps = (first, second, test, g.Check("Independent", "pytest"))
    progress = VerificationProgress(None, sha, steps, retry=lambda _: None)
    progress.open()
    record = {"commit": sha}
    links = g.setup_links(steps)

    async def run(folder, command, **kw):
        assert command == first.command
        progress.button.click()
        assert progress.stopping
        return result

    async def save(key, outcome):
        return published.record_check(record, sha, key, outcome, prerequisites=links.get(key, ()))

    monkeypatch.setattr(published, "run_in_copy", run)
    await g.run(
        tmp_path, sha, steps, lambda: True, progress.update_step, save, lambda: progress.stopping
    )
    progress.finish_checks()
    dependent = "skipped" if result == "passed" else "blocked"
    assert progress.results == [result, dependent, dependent, "skipped"]
    expected = () if result == "passed" else steps[:3]
    assert progress.retry_plan == expected
    assert g.retry_steps(steps, [result, "skipped", "skipped", "skipped"]) == expected
    assert published.outstanding(record) == {published.command_key(s.key) for s in expected}
    progress.reject()


@pytest.mark.parametrize("single", [True, False])
async def test_interrupted_verification_retries_only_attempt_and_dependents(
    qtbot, tmp_path, monkeypatch, single
):
    import asyncio
    from tests.core.test_guided_verification import commit

    sha = commit(tmp_path, {"manifest": ""})
    steps = (g.Check.manual("npm ci"),)
    if not single:
        steps += (g.Check.manual("npm test"), g.Check.manual("pytest"))
    steps = g.execution_plan(steps)
    dialog = VerificationProgress(None, sha, steps, retry=lambda _: None)
    dialog.open()
    started = asyncio.Event()
    record = {"commit": sha}

    async def launch(*args, **kwargs):
        started.set()
        await asyncio.Future()

    async def save(key, outcome):
        return published.record_check(
            record, sha, key, outcome, prerequisites=g.setup_links(steps).get(key, ())
        )

    monkeypatch.setattr(published, "run_in_copy", launch)
    run = g.run_single if single else g.run
    job = asyncio.create_task(
        run(
            tmp_path,
            sha,
            steps[0] if single else steps,
            lambda: True,
            dialog.update_step,
            save,
            lambda: False,
        )
    )
    await asyncio.wait_for(started.wait(), 5)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    dialog.finish_checks()
    assert dialog.results == (["incomplete"] if single else ["incomplete", "blocked", "skipped"])
    assert "interrupted" in dialog.notes[0].text()
    assert dialog.retry.isVisible() and dialog.retry_plan == steps[:2]
    assert published.outstanding(record) == {
        published.command_key(s.key) for s in dialog.retry_plan
    }
    dialog.reject()


async def test_interrupted_verification_before_launch_has_no_obligation(tmp_path, monkeypatch):
    import asyncio
    from tests.core.test_guided_verification import commit

    sha = commit(tmp_path, {"manifest": ""})

    def interrupt(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(published, "_export", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await g.run_single(
            tmp_path,
            sha,
            g.Check.manual("npm test"),
            lambda: True,
            None,
            lambda *_: pytest.fail("never launched"),
            lambda: False,
        )


async def test_interrupted_verification_during_database_setup_has_no_retry(
    qtbot, tmp_path, monkeypatch
):
    import asyncio
    from tests.core.test_guided_verification import commit
    from tests.core.test_verification_environment import DJANGO
    from dataclasses import replace

    monkeypatch.delenv("DJANGO_SETTINGS_MODULE", raising=False)
    sha = commit(tmp_path, DJANGO)
    step = replace(g.discover(tmp_path).checks[-1], prepare=True, disposable=True)
    assert step.inputs.image
    dialog = VerificationProgress(None, sha, [step], retry=lambda _: None)
    qtbot.addWidget(dialog)
    started = asyncio.Event()
    calls = []

    async def docker(action, *args, **kw):
        calls.append(action)
        if action == "info":
            return "daemon"
        if action == "port":
            started.set()
            await asyncio.Future()
        return ""

    monkeypatch.setattr(g.environment, "_docker", docker)
    monkeypatch.setattr(published, "run_in_copy", lambda *a, **kw: pytest.fail("not dispatched"))
    job = asyncio.create_task(
        g.run(
            tmp_path,
            sha,
            [step],
            lambda: True,
            dialog.update_step,
            lambda *_: pytest.fail("unexpected saved attempt"),
            lambda: False,
        )
    )
    await asyncio.wait_for(started.wait(), 5)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    dialog.finish_checks()
    assert dialog.results == ["skipped"] and not dialog.retry_plan
    assert calls == ["info", "run", "port", "info", "rm"]


@pytest.mark.parametrize("single", [True, False])
@pytest.mark.parametrize("status", ["passed", "failed", "incomplete"])
@pytest.mark.parametrize("pause_before_save", [True, False])
async def test_interrupted_verification_while_saving_preserves_sqlite_outcome(
    qtbot, tmp_path, db, monkeypatch, single, status, pause_before_save
):
    import asyncio
    import json
    from tests.core.test_guided_verification import commit

    root = tmp_path / "project"
    root.mkdir()
    sha = commit(root, {"manifest": ""})
    steps = (g.Check.manual("npm ci"),)
    if not single:
        steps = g.execution_plan(steps + (g.Check.manual("npm test"),))
    dialog = VerificationProgress(None, sha, steps, retry=lambda _: None)
    qtbot.addWidget(dialog)
    record = {"commit": sha}
    conv = await db.create_conversation("recovery", "model")
    started, release = asyncio.Event(), asyncio.Event()
    attempts = []

    async def run(*args, **kwargs):
        return status

    async def save(key, outcome):
        attempts.append(key)
        if pause_before_save:
            started.set()
            await release.wait()
        result = published.record_check(record, sha, key, outcome)
        await db.set_review_loop(conv, json.dumps({"shipped": record, "project_key": "fixture"}))
        if not pause_before_save:
            started.set()
            await release.wait()
        return result

    monkeypatch.setattr(published, "run_in_copy", run)
    runner = g.run_single if single else g.run
    job = asyncio.create_task(
        runner(
            root,
            sha,
            steps[0] if single else steps,
            lambda: True,
            dialog.update_step,
            save,
            lambda: False,
        )
    )
    await asyncio.wait_for(started.wait(), 5)
    job.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await job
    dialog.finish_checks()
    saved = json.loads(await db.get_review_loop(conv))["shipped"]
    assert attempts == [steps[0].key]
    assert saved["install_result"] == dialog.results[0] == status
    if not single:
        assert dialog.results[1] == ("skipped" if status == "passed" else "blocked")
    assert dialog.retry_plan == (() if status == "passed" else steps)
    assert published.outstanding(saved) == {published.command_key(s.key) for s in dialog.retry_plan}
