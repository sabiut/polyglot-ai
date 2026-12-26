"""The review loop's security check, end to end, with only the models scripted."""

from __future__ import annotations

import asyncio
import json

import pytest
from PyQt6.QtWidgets import QLabel

from polyglot_ai.core.ai.models import StreamChunk
from polyglot_ai.core.review.loop import LoopState, Phase, Stop
from polyglot_ai.core.review.loop_changes import ChangeTracker, TrackingError
from polyglot_ai.ui.panels import chat_loop_ship, chat_review_loop
from polyglot_ai.ui.panels.chat_ship_dialog import RiskDialog

from tests.ui import test_chat_review_loop as loop_tests
from tests.ui.test_chat_review_loop import (
    _buttons,
    _git,
    _Model,
    _panel,
    _run,
    _say,
    _texts,
    _verdict,
    _write,
)

project = loop_tests.project  # the fixture

KEY = "AKIA" + "Q3R7TZ9WPLM2XN8V"
LEAK = f'KEY = "{KEY}"\n'
CLEAN = 'import os\n\nKEY = os.environ["KEY"]\n'
HOLE = {
    "severity": "high",
    "category": "security",
    "file": "src/views.py",
    "line": 1,
    "title": "Any user can edit another user's task",
    "body": "The owner is not checked.",
    "evidence": "Task.objects.get(id=request.GET['id'])",
}
VIEW = "task = Task.objects.get(id=request.GET['id'])\n"
SAFE_VIEW = "task = Task.objects.get(id=request.GET['id'], owner=request.user)\n"


def _models(builder, reviewer):
    return _Model("claude_oauth", builder), _Model("openai_oauth", reviewer)


async def _press(panel, text):
    _buttons(panel)[text].click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)


def _fixed(finding="F1"):
    return _verdict("approve", previous=[{"id": finding, "status": "fixed"}])


def _security_requests(reviewer):
    return [r for r in reviewer.requests if "security check" in r["system"]]


@pytest.mark.asyncio
async def test_a_key_the_loop_added_goes_back_and_is_never_shown(qtbot, project):
    builder, reviewer = _models(
        [
            _write(1, "src/calc.py", LEAK),
            _say("Done."),
            _write(2, "src/calc.py", CLEAN),
            _say("F1: fixed — read from the environment"),
        ],
        [_verdict("approve"), _fixed()],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="auto")

    state = await _run(panel)

    assert state.stop == Stop.APPROVED and state.round == 2
    assert state.ledger["F1"].status == "fixed" and state.ledger["F1"].severity == "high"
    # Nothing here touches security-relevant code: no model review was spent on it.
    assert not _security_requests(reviewer) and len(reviewer.requests) == 2
    to_builder = [m.content for m in panel._current_conversation.messages if m.origin == "app"]
    assert any("AWS access key written into the project" in t for t in to_builder)
    for where in (
        "\n".join(_texts(panel)),
        "\n".join(t for t in to_builder),
        json.dumps([r["messages"] for r in reviewer.requests]),
        state.to_json(),
    ):
        assert KEY not in where
    report = chat_review_loop.report(state, {})
    assert "Secrets: none found in 1 changed file" in report and "Fixed: F1" in report


@pytest.mark.asyncio
async def test_a_key_that_was_there_before_is_not_the_loops(qtbot, project):
    (project / "src" / "calc.py").write_text(LEAK, encoding="utf-8")
    _git(project, "add", ".")
    _git(project, "commit", "-qm", "leak")
    builder, reviewer = _models(
        [_write(1, "src/calc.py", "# settings\n" + LEAK + "x = 1\n"), _say("Done.")],
        [_verdict("approve")],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="auto")

    state = await _run(panel)

    assert state.stop == Stop.APPROVED and not state.ledger


@pytest.mark.asyncio
async def test_a_changed_key_on_the_same_line_is_new(qtbot, project):
    (project / "src" / "calc.py").write_text(LEAK, encoding="utf-8")
    _git(project, "add", ".")
    _git(project, "commit", "-qm", "leak")
    other = LEAK.replace("Q3R7", "W8K2")
    builder, reviewer = _models(
        [_write(1, "src/calc.py", other), _say("Done.")], [_verdict("approve")]
    )
    panel = _panel(qtbot, project, builder, reviewer, security="auto", max_rounds=1)

    state = await _run(panel)

    assert state.stop == Stop.SECURITY and state.ledger["F1"].key.startswith("secret:src/calc.py:")


@pytest.mark.asyncio
async def test_a_security_review_finds_a_hole_and_checks_the_fix(qtbot, project):
    builder, reviewer = _models(
        [
            _write(1, "src/views.py", VIEW),
            _say("Done."),
            _write(2, "src/views.py", SAFE_VIEW),
            _say("F1: fixed — checks the owner"),
        ],
        [_verdict("approve"), _verdict(findings=[HOLE]), _fixed(), _verdict("approve")],
    )
    # High holds approval up even in a loop that sends back only critical findings.
    panel = _panel(qtbot, project, builder, reviewer, security="auto", floor="critical")

    state = await _run(panel)

    assert state.stop == Stop.APPROVED and state.round == 2
    assert state.ledger["F1"].status == "fixed" and state.security["reviewed"]
    assert len(_security_requests(reviewer)) == 2
    again = json.dumps(_security_requests(reviewer)[1]["messages"])
    assert "Check that the fixes hold" in again and "owner=request.user" in again
    assert "requests from outside" in state.security["areas"]
    sent = [m.content for m in panel._current_conversation.messages if m.origin == "app"]
    assert any("the security check after round 1 did not" in t for t in sent)
    assert "no security problems found" in "\n".join(_texts(panel))


@pytest.mark.asyncio
async def test_a_risk_is_accepted_only_by_the_user_with_a_reason(qtbot, project, monkeypatch):
    builder, reviewer = _models(
        [_write(1, "src/views.py", VIEW), _say("Done.")],
        [_verdict("approve"), _verdict(findings=[HOLE])],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="auto", max_rounds=1)
    state = await _run(panel)
    assert state.stop == Stop.SECURITY and state.stopped_in == Phase.REVIEW.value
    assert {"Send to the builder", "Accept risk…"} <= set(_buttons(panel))
    assert "Any user can edit another user's task" in "\n".join(_texts(panel))
    assert not chat_review_loop.resume_loop(panel, state, accept=(["F1"], "  "))
    assert not chat_review_loop.resume_loop(panel, state, accept=([], "why"))
    # Saved and reopened, it still waits for the same decision.
    assert LoopState.from_json(state.to_json()).can_accept_risk

    monkeypatch.setattr(
        chat_review_loop, "ask_about_risks", lambda *_: (["F1"], "Only I use this app")
    )
    await _press(panel, "Accept risk…")

    assert state.stop == Stop.APPROVED and state.ledger["F1"].status == "accepted"
    assert len(reviewer.requests) == 2  # your decision needed no model
    report = chat_review_loop.report(LoopState.from_json(state.to_json()), {})
    assert "Reason: Only I use this app" in report and "1 security risk accepted by you" in report
    notes = chat_loop_ship._notes(panel, state, project, ["src/views.py"])
    assert any("You accepted a security risk" in note for note in notes)


@pytest.mark.asyncio
async def test_send_to_the_builder_adds_a_round(qtbot, project):
    builder, reviewer = _models(
        [
            _write(1, "src/views.py", VIEW),
            _say("Done."),
            _write(2, "src/views.py", SAFE_VIEW),
            _say("F1: fixed — checks the owner"),
        ],
        [_verdict("approve"), _verdict(findings=[HOLE]), _fixed(), _verdict("approve")],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="auto", max_rounds=1)
    state = await _run(panel)

    await _press(panel, "Send to the builder")

    assert state.stop == Stop.APPROVED and state.round == state.config.max_rounds == 2


@pytest.mark.asyncio
async def test_the_two_models_cannot_wave_a_found_key_through(qtbot, project):
    builder, reviewer = _models(
        [
            _write(1, "src/calc.py", LEAK),
            _say("Done."),
            _say("F1: disputed — it is a dummy"),
        ],
        [
            _verdict("approve"),
            _verdict("approve", previous=[{"id": "F1", "status": "withdrawn"}]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="auto")

    state = await _run(panel)

    assert state.stop == Stop.SECURITY and state.ledger["F1"].status == "open"
    shown = "\n".join(_texts(panel))
    assert "still finds F1" in shown and "it is a dummy" in shown


@pytest.mark.asyncio
async def test_an_accepted_key_does_not_cover_the_next_one(qtbot, project):
    second = "AKIA" + "Z8P4NC6YBQK5RD3W"
    builder, reviewer = _models(
        [
            _write(1, "src/calc.py", LEAK + f'OTHER = "{second}"\n'),
            _say("Done."),
            _write(2, "src/calc.py", LEAK),
            _say("F2: fixed — removed"),
        ],
        [_verdict("approve"), _fixed("F2")],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="auto", max_rounds=1)
    state = await _run(panel)
    assert state.stop == Stop.SECURITY and set(state.ledger) == {"F1", "F2"}

    assert chat_review_loop.resume_loop(panel, state, accept=(["F1"], "revoked"))
    await asyncio.wait_for(panel._workflow_task, timeout=20)

    assert state.stop == Stop.APPROVED
    assert [state.ledger[i].status for i in ("F1", "F2")] == ["accepted", "fixed"]
    assert "Secrets: 1 found" in chat_review_loop.report(state, {})


@pytest.mark.asyncio
async def test_a_check_cut_short_is_not_a_pass_and_resumes_alone(qtbot, project):
    builder, reviewer = _models(
        [_write(1, "src/views.py", VIEW), _say("Done.")],
        [
            _verdict("approve"),
            [StreamChunk(delta_content="I can't tell.", finish_reason="stop")],
            [StreamChunk(delta_content="Still can't.", finish_reason="stop")],
            _verdict("approve"),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="auto")
    state = await _run(panel)
    assert state.stop == Stop.FAILED and not state.security["reviewed"]
    report = chat_review_loop.report(state, {})
    assert "The security check hasn't finished" in report and "**not finished**" in report
    assert "Security review · Failed" in report

    await _press(panel, "Start security check")

    assert state.stop == Stop.APPROVED and state.round == 1
    assert len(reviewer.requests) == 4
    assert "Security review · Completed" in chat_review_loop.report(state, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["Scan again", "Continue without the scan"])
async def test_a_failed_scan_pauses_and_the_user_decides(qtbot, project, monkeypatch, choice):
    scan, errors = ChangeTracker.new_secrets, ["The disk is full", "The disk is full"]

    async def failing(self, *trees):
        if errors:
            raise TrackingError(errors.pop())
        return await scan(self, *trees)

    monkeypatch.setattr(ChangeTracker, "new_secrets", failing)
    builder, reviewer = _models(
        [_write(1, "src/views.py", SAFE_VIEW), _say("Done.")],
        [_verdict("approve"), _verdict("approve")],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="auto")
    state = await _run(panel)
    assert state.stop == Stop.FAILED and state.scan_failed
    assert len(reviewer.requests) == 1  # no security review was paid for yet
    assert {"Scan again", "Continue without the scan"} <= set(_buttons(panel))
    if choice == "Scan again":
        errors.clear()

    await _press(panel, choice)

    assert state.stop == Stop.APPROVED and state.security["reviewed"]
    report = chat_review_loop.report(LoopState.from_json(state.to_json()), {})
    notes = "\n".join(chat_loop_ship._notes(panel, state, project, ["src/views.py"]))
    skipped = choice != "Scan again"
    assert ("You chose to continue without the scan" in report) is skipped
    assert ("You continued without the secret scan" in notes) is skipped
    assert ("secrets not scanned" in report) is skipped


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "reviews"), [("off", 0), ("auto", 0), ("always", 1)])
async def test_the_setting_decides_what_runs(qtbot, project, mode, reviews):
    builder, reviewer = _models(
        [_write(1, "src/calc.py", "x = 1\n"), _say("Done.")],
        [_verdict("approve"), _verdict("approve")],
    )
    panel = _panel(qtbot, project, builder, reviewer, security=mode)

    state = await _run(panel)

    assert state.stop == Stop.APPROVED and len(_security_requests(reviewer)) == reviews
    assert bool(state.security) is (mode != "off")
    assert ("Security check:" in chat_review_loop.report(state, {})) is (mode != "off")


def test_the_setup_saves_the_choice_and_the_command_overrides_it(qtbot, project):
    panel = _panel(qtbot, project, *_models([], []), security="auto")
    setup = chat_review_loop.LoopSetup(panel)
    qtbot.addWidget(setup)
    assert setup.config().security == "auto"
    setup.security.setCurrentIndex(setup.security.findData("always"))
    assert setup.config().security == "always"
    assert chat_review_loop.parse_loop_command("add x --security off")[1] == {"security": "off"}


def test_the_risk_dialog_needs_a_choice_and_a_reason(qtbot):
    from polyglot_ai.core.review.loop import Finding

    findings = [
        Finding(f"F{i}", "high", "a.py", 3, f"<b>Hole {i}</b>", category="security") for i in (1, 2)
    ]
    one, two = RiskDialog(None, findings[:1]), RiskDialog(None, findings)
    for dialog in (one, two):
        qtbot.addWidget(dialog)
        assert not dialog.go.isEnabled()
        dialog.reason.setText(" local only ")
    assert one.go.isEnabled() and one.answer() == (["F1"], "local only")
    assert not two.go.isEnabled()
    two.ticks[1][1].setChecked(True)
    assert two.go.isEnabled() and two.answer() == (["F2"], "local only")
    assert any(label.text() == "<b>Hole 1</b>" for label in one.findChildren(QLabel))


@pytest.mark.asyncio
async def test_context_security_rejected_patch_requires_new_delivery(qtbot, project):
    err = StreamChunk(finish_reason="error", error_kind="context", delta_content="private")
    builder, reviewer = _models(
        [_write(1, "src/upload.py", "# unique-marker-" + "x" * 15000 + "\n"), _say("Done.")],
        [_verdict("approve"), [err], _verdict("approve"), _verdict("approve")],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always")
    state = await _run(panel)
    assert state.stop == Stop.FAILED and not state.security["reviewed"]
    assert "Security review incomplete" in state.stop_detail
    assert ["unique-marker" in str(r["messages"]) for r in _security_requests(reviewer)] == [
        True,
        False,
        False,
    ]
    reviewer.script = [_verdict("approve")]
    await _press(panel, "Start security check")
    assert state.stop == Stop.APPROVED and state.security["reviewed"] and state.round == 1


@pytest.mark.asyncio
async def test_a_change_with_no_readable_text_finishes_with_a_note(qtbot, project):
    """Asking again could never deliver a patch, so it must not pause."""
    builder, reviewer = _models(
        [_write(1, "assets/logo.bin", "\x00\x01\x02 binary \x00"), _say("Done.")],
        [_verdict("approve")],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always")

    state = await _run(panel)

    assert state.stop == Stop.APPROVED and state.security_done
    assert state.security["no_text"] is True and not state.security["reviewed"]
    assert not _security_requests(reviewer)
    from polyglot_ai.core.review import loop_security as security

    assert "No changed file was available as text" in security.section(state)
    from polyglot_ai.core.review.loop import security_summary

    assert security_summary(state) == "Limited"
    assert LoopState.from_json(state.to_json()).security_done


def test_unreviewable_is_only_when_every_target_is_unreadable():
    from polyglot_ai.core.review import loop_security as security
    from polyglot_ai.core.review.loop_changes import Changes, FileChange

    binary = "diff --git a/logo.png b/logo.png\n[Contents withheld: binary or large]"
    text = "diff --git a/a.py b/a.py\n+x = 1\n"
    only = Changes(
        [FileChange("added", "logo.png")], {"logo.png": binary}, non_text={"logo.png": "binary:x"}
    )
    mixed = Changes(
        [FileChange("added", "logo.png"), FileChange("modified", "a.py")],
        {"logo.png": binary, "a.py": text},
        non_text={"logo.png": "binary:x"},
    )
    assert security.SecurityDelivery(only, all_paths=True).unreviewable
    assert not security.SecurityDelivery(mixed, all_paths=True).unreviewable
    assert security.SecurityDelivery(mixed, all_paths=True, skipped={"a.py"}).unreviewable
    # Nothing triggered the automatic check: there is no pass to report on.
    assert not security.SecurityDelivery(mixed).unreviewable
    assert not security.SecurityDelivery(Changes(), all_paths=True).unreviewable
