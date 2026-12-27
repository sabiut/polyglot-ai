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
    "evidence": "task = Task.objects.get(id=request.GET['id'])",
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
            _say("no verdict"),
            _say("bad reply"),
            [StreamChunk(delta_content="Still can't.", finish_reason="stop")],
            _verdict("approve"),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="auto")
    state = await _run(panel)
    assert state.stop == Stop.FAILED and not state.security["reviewed"]
    report = chat_review_loop.report(state, {})
    assert "The security check hasn't finished" in report and "**not finished**" in report
    assert "Security review · Incomplete · unreadable verdict" in report
    assert (
        "Continue security review" in state.stop_detail and "Start audit" not in state.stop_detail
    )
    assert "4 unreadable replies" in report and "2 corrections" in report
    assert "a request failed" not in report and "Still can't" not in state.to_json()

    await _press(panel, "Continue security review")

    assert state.stop == Stop.APPROVED and state.round == 1
    assert len(reviewer.requests) == 6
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
    assert state.stop == Stop.APPROVED and state.security["reviewed"] and state.round == 1
    requests = _security_requests(reviewer)
    # The rejected request does not count. Both smaller pieces must arrive.
    assert len(requests) == 3
    assert state.security["batches_done"] == state.security["batches_total"] == 2
    assert "unique-marker" in str(requests[1]["messages"])
    assert "unique-marker" not in str(requests[2]["messages"])
    assert all("of 2" in str(r["messages"]) for r in requests[1:])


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


@pytest.mark.asyncio
@pytest.mark.parametrize("with_finding", [True, False])
async def test_batch_resume_skips_delivered_patches_and_preserves_findings(
    qtbot, project, monkeypatch, with_finding
):
    from polyglot_ai.core.review import security_batches

    monkeypatch.setattr(security_batches, "MAX_WIDTH", 4800)
    err = StreamChunk(finish_reason="error", error_kind="rate_limit", delta_content="limit")
    builder, reviewer = _models(
        [
            _write(1, "src/views.py", VIEW + "# first-batch\n" + "x" * 7200 + "\n# last-batch\n"),
            _say("Done."),
        ],
        [
            _verdict("approve"),
            _verdict(findings=[HOLE]) if with_finding else _verdict("approve"),
            [err],
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always", max_rounds=1)
    state = await _run(panel)
    assert state.stop == Stop.LIMIT, state.stop_detail
    assert state.security["batches_done"] == 1 and not state.security_done
    report = chat_review_loop.report(state, {})
    assert "1/2 batches" in report and "Outstanding patches · src/views.py" in report
    if with_finding:
        assert HOLE["title"] in report and "Findings: none" not in report
        assert not state.ledger and "Provisional security findings" in report
    state = panel._saved_loop = LoopState.from_json(state.to_json())
    chat_review_loop._show_end(panel, state)
    reviewer.script = [_verdict("approve")]
    await _press(panel, "Continue security review")
    assert len(_security_requests(reviewer)) == 3
    prompt = str(_security_requests(reviewer)[-1]["messages"])
    assert "first-batch" not in prompt and "last-batch" in prompt
    assert state.security_done and state.round == 1
    assert "receipts" not in state.security
    if with_finding:
        assert state.stop == Stop.SECURITY and state.ledger["F1"].title == HOLE["title"]
    else:
        assert state.stop == Stop.APPROVED


@pytest.mark.asyncio
async def test_security_context_gap_is_not_a_failed_request(qtbot, project):
    err = StreamChunk(finish_reason="error", error_kind="context", delta_content="private")
    builder, reviewer = _models(
        [_write(1, "src/views.py", VIEW), _say("Done.")], [_verdict("approve"), [err]]
    )
    panel = _panel(qtbot, project, builder, reviewer, security="auto")
    state = await _run(panel)
    assert state.stop == Stop.FAILED and not state.security_done
    report = chat_review_loop.report(state, {})
    assert "Paused: security review incomplete" in report
    assert "a request failed" not in report and "Security review · Failed" not in report
    assert "0/1 required files" in report and "Merge readiness · Blocked" in report
    reviewer.script = [_verdict("approve")]
    await _press(panel, "Continue security review")
    assert state.stop == Stop.APPROVED and state.round == 1


@pytest.mark.asyncio
async def test_local_alerts_remain_visible_when_security_pauses(qtbot, project):
    err = StreamChunk(finish_reason="error", error_kind="rate_limit", delta_content="limit")
    builder, reviewer = _models(
        [_write(1, "src/views.py", VIEW + LEAK), _say("done")], [_verdict("approve"), [err]]
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always")
    state = LoopState.from_json((await _run(panel)).to_json())
    assert state.stop == Stop.LIMIT and not state.security_done
    report = chat_review_loop.report(state, {})
    assert "Secrets: 1 found" in report and "Findings: none" not in report
    assert "Local scan alerts" in report and KEY not in report and KEY not in state.to_json()


@pytest.mark.asyncio
async def test_unsupported_last_batch_is_the_only_one_repeated(qtbot, project, monkeypatch):
    from polyglot_ai.core.review import security_batches

    monkeypatch.setattr(security_batches, "MAX_WIDTH", 4800)
    unsupported = _verdict(findings=[dict(HOLE, evidence="")])
    builder, reviewer = _models(
        [
            _write(1, "src/views.py", VIEW + "# first-batch\n" + "x" * 7200 + "\n# last-batch\n"),
            _say("done"),
        ],
        [_verdict("approve"), _verdict("approve"), unsupported, unsupported],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always")
    state = await _run(panel)
    assert state.stop == Stop.FAILED and state.security["batches_done"] == 1
    assert state.security["outstanding"] == ["src/views.py"] and not state.ledger
    reviewer.script = [_verdict("approve")]
    await _press(panel, "Continue security review")
    assert state.stop == Stop.APPROVED
    prompt = str(_security_requests(reviewer)[-1]["messages"])
    assert "first-batch" not in prompt and "last-batch" in prompt


@pytest.mark.asyncio
async def test_audit_reviews_only_inspected_excerpts_and_never_approves_a_build(qtbot, project):
    builder, reviewer = _models(
        [],
        [
            loop_tests._audit_read(),
            _verdict("approve"),
            _verdict(findings=[dict(HOLE, file="src/upload.py", evidence="retries = 0")]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always")
    state = await loop_tests._audit(panel)
    assert state.stop == Stop.AUDIT and not builder.requests
    assert state.security["audit_scope"] and state.security["batches_done"] == 1
    assert not state.security_done and state.ledger["F1"].category == "security"
    assert "retries = 0" in str(_security_requests(reviewer)[0]["messages"])
    assert (project / "src/upload.py").read_text() == "retries = 0\n"


@pytest.mark.asyncio
async def test_approval_with_unsupported_high_finding_retries_instead_of_sticking(
    qtbot, project, monkeypatch
):
    from polyglot_ai.core.review import security_batches

    monkeypatch.setattr(security_batches, "MAX_WIDTH", 4800)
    bad = _verdict("approve", findings=[dict(HOLE, evidence="")])
    builder, reviewer = _models(
        [_write(1, "src/views.py", VIEW + "x" * 7200), _say("done")],
        [_verdict("approve"), bad, bad],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always")
    state = await _run(panel)
    assert state.stop == Stop.FAILED and state.security["batches_done"] == 0
    assert state.security["evidence_gap"] and not state.security_done
    assert HOLE["title"] in chat_review_loop.report(state, {})
    reviewer.script = [
        _verdict("approve"),
        _verdict(findings=[dict(HOLE, title="Style", severity="low")]),
    ]
    before = len(reviewer.requests)
    await _press(panel, "Continue security review")
    assert len(reviewer.requests) == before + 2
    assert state.stop == Stop.APPROVED and state.security_done


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [True, False])
async def test_interrupted_audit_preserves_original_scope_and_both_reviews(
    qtbot, project, monkeypatch, changed
):
    from polyglot_ai.core.review import security_batches

    monkeypatch.setattr(security_batches, "MAX_WIDTH", 4800)
    path = project / "src/upload.py"
    path.write_text("retries = 0\n" + "x = 1\n" * 1000 + "# private-end-marker\n")
    (project / "src/plain.py").write_text("a=1\n")
    err = [StreamChunk(finish_reason="error", error_kind="rate_limit", delta_content="limit")]
    builder, reviewer = _models(
        [],
        [
            loop_tests._audit_read(),
            _verdict(findings=[loop_tests.FINDING]),
            _verdict(findings=[dict(HOLE, file="src/upload.py", evidence="retries = 0")]),
            err,
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="auto")
    state = await loop_tests._audit(panel)
    assert state.stop == Stop.LIMIT and state.security["batches_done"] == 1
    assert "private-end-marker" not in state.to_json()
    state = panel._saved_loop = LoopState.from_json(state.to_json())
    chat_review_loop._show_end(panel, state)
    if changed:
        path.write_text("changed\n")
    reviewer.script = [_verdict("approve")]
    before = len(reviewer.requests)
    await _press(panel, "Start audit")
    assert not builder.requests
    if changed:
        assert state.stop == Stop.CHANGED and not state.security
        assert len(reviewer.requests) == before
    else:
        assert state.stop == Stop.AUDIT and len(reviewer.requests) == before + 1
        assert {f.title for f in state.ledger.values()} == {
            HOLE["title"],
            loop_tests.FINDING["title"],
        }
        assert "private-end-marker" in str(reviewer.requests[-1]["messages"])
        assert state.security["reviewed"] and not state.security_done
        assert "audit_reply" not in state.security


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "withdrawal", [None, "", "ok", "The middleware already checks ownership.", "verified"]
)
async def test_supported_security_claim_survives_mixed_batch_and_restart(
    qtbot, project, withdrawal
):
    (project / "src/middleware.py").write_text("require_owner(request.user, task)\n")
    mixed = _verdict(findings=[HOLE, dict(HOLE, title="Missing evidence", evidence="")])
    builder, reviewer = _models(
        [_write(1, "src/views.py", VIEW), _say("done")], [_verdict("approve"), mixed, mixed]
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always", max_rounds=1)
    state = await _run(panel)
    assert state.stop == Stop.FAILED and not state.security_done
    assert len(state.security["retained"]) == 1
    state = panel._saved_loop = LoopState.from_json(state.to_json())
    chat_review_loop._show_end(panel, state)
    import re

    claim_id = re.search(r"S[a-f0-9]{12}", str(reviewer.requests[-1]["messages"]))[0]
    previous = (
        [] if withdrawal is None else [dict(id=claim_id, status="withdrawn", note=withdrawal)]
    )
    if withdrawal == "verified":
        withdrawal = "The middleware already checks ownership."
        previous[0].update(
            note=withdrawal,
            file="src/middleware.py",
            line=1,
            evidence="require_owner(request.user, task)",
        )
    reviewer.script = [_verdict("approve", previous=previous)]
    await _press(panel, "Continue security review")
    assert claim_id in str(reviewer.requests[-1]["messages"])
    if previous and previous[0].get("evidence"):
        assert state.stop == Stop.APPROVED and not state.ledger
        assert withdrawal in chat_review_loop.report(state, {})
    else:
        assert state.stop == Stop.SECURITY
        assert [f.title for f in state.ledger.values()] == [HOLE["title"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("audit", [False, True])
@pytest.mark.parametrize("quote", ["does_not_exist()", "retries", "retries  = 0"])
async def test_unmatched_security_evidence_is_not_accepted(qtbot, project, audit, quote):
    issue = dict(HOLE, file="src/upload.py", evidence=quote)
    builder, reviewer = _models(
        [_write(1, "src/upload.py", "retries = 1\n"), _say("done")],
        ([loop_tests._audit_read()] if audit else [])
        + [_verdict("approve"), _verdict(findings=[issue])],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always")
    state = await (loop_tests._audit(panel) if audit else _run(panel))
    assert state.stop == Stop.FAILED and state.security["evidence_gap"]
    assert not state.security_done and not state.ledger and not state.security["retained"]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_severity", ["high", "critical"])
async def test_duplicate_audit_preserves_security_priority(qtbot, project, first_severity):
    claim = dict(HOLE, file="src/upload.py", evidence="retries = 0")
    builder, reviewer = _models(
        [],
        [
            loop_tests._audit_read(),
            _verdict(findings=[dict(claim, category="bug", severity=first_severity)]),
            _verdict(findings=[claim]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always", floor="critical")
    state = await loop_tests._audit(panel)
    assert state.stop == Stop.AUDIT and len(state.ledger) == 1
    (problem,) = state.blocking()
    assert problem.category == "security" and problem.severity == first_severity
    assert problem.evidence == "retries = 0"


@pytest.mark.asyncio
async def test_audit_mixed_security_findings_survive_interrupted_correction(qtbot, project):
    claim = dict(HOLE, file="src/upload.py", evidence="retries = 0")
    err = [StreamChunk(finish_reason="error", error_kind="rate_limit", delta_content="limit")]
    builder, reviewer = _models(
        [],
        [
            loop_tests._audit_read(),
            _verdict("approve"),
            _verdict(findings=[claim, dict(claim, title="Missing", evidence="")]),
            err,
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always")
    state = await loop_tests._audit(panel)
    assert state.stop == Stop.LIMIT and state.security["retained"]
    reviewer.script = [_verdict("approve")]
    await _press(panel, "Start audit")
    assert state.stop == Stop.AUDIT and not builder.requests
    assert [f.title for f in state.blocking()] == [claim["title"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("audit", [True, False])
async def test_damage_requires_explicit_fresh_security_pass(qtbot, project, audit):
    claim = dict(HOLE, file="src/upload.py", evidence="retries = 0") if audit else HOLE
    mixed = _verdict(findings=[claim, dict(claim, title="Missing", evidence="")])
    builder, reviewer = _models(
        [] if audit else [_write(1, "src/views.py", VIEW), _say("done")],
        ([loop_tests._audit_read()] if audit else []) + [_verdict("approve"), mixed, mixed],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always", max_rounds=1)
    state = await (loop_tests._audit(panel) if audit else _run(panel))
    state.security["retained"][0] = "{broken"
    state = panel._saved_loop = LoopState.from_json(state.to_json())
    chat_review_loop._show_end(panel, state)
    reviewer.script = [_verdict("approve")]
    button = "Start audit" if audit else "Continue security review"
    await _press(panel, button)
    assert state.stop == Stop.FAILED and not state.security_done
    assert "Saved security findings" in chat_review_loop.report(state, {})
    assert state.security["batches_done"] == 0 and reviewer.script
    await _press(panel, button if audit else "Start security check")
    assert not reviewer.script and not state.security.get("recovery_required")
    assert state.stop == (Stop.AUDIT if audit else Stop.APPROVED)


@pytest.mark.asyncio
@pytest.mark.parametrize("dedicated", [False, True])
async def test_security_location_comes_from_snapshot(qtbot, project, dedicated):
    claim = dict(HOLE, line=9000, evidence=VIEW + "save(task)")
    builder, reviewer = _models(
        [_write(1, "src/views.py", "# header\n" + VIEW + "save(task)\n"), _say("done")],
        ([_verdict("approve")] if dedicated else []) + [_verdict(findings=[claim])],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always", max_rounds=1)
    state = await _run(panel)
    assert state.ledger, (state.stop, state.stop_detail, _texts(panel)[-1][:300])
    finding = LoopState.from_json(state.to_json()).ledger["F1"]
    assert (finding.line, finding.end_line, finding.side) == (2, 3, "after")
    assert "src/views.py:2-3" in chat_review_loop.report(state, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("severity", ["high", "critical"])
async def test_ordinary_security_quote_cannot_be_invented(qtbot, project, severity):
    claim = dict(HOLE, evidence="does_not_exist()", severity=severity)
    builder, reviewer = _models(
        [_write(1, "src/views.py", VIEW), _say("done")],
        [_verdict(findings=[claim]), _verdict(findings=[claim])],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always", max_rounds=1)
    state = await _run(panel)
    assert state.stop == Stop.FAILED and not state.ledger
    assert len(reviewer.requests) == 2 and "no evidence" in state.stop_detail
    assert not state.blocking()


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [True, False])
async def test_audit_duplicate_cannot_supply_invented_security_evidence(qtbot, project, reverse):
    fake = dict(HOLE, file="src/upload.py", evidence="fabricated_line()")
    rows = [fake, dict(fake, category="bug", side="after", end_line=1)]
    builder, reviewer = _models(
        [],
        [
            loop_tests._audit_read(),
            _verdict(findings=rows[::-1] if reverse else rows),
            _verdict("approve"),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always", floor="critical")
    state = await loop_tests._audit(panel)
    assert state.stop == Stop.AUDIT and not state.blocking()
    (item,) = state.ledger.values()
    assert item.status == "parked" and item.category == "security" and not item.evidence


@pytest.mark.asyncio
@pytest.mark.parametrize("severity", ["high", "critical"])
@pytest.mark.parametrize("resolution", ["quote", "withdraw", "omit", "bare"])
async def test_unsupported_approval_requires_resolution_across_restart(
    qtbot, project, severity, resolution
):
    fake = dict(HOLE, severity=severity, evidence="invented_code()")
    builder, reviewer = _models(
        [_write(1, "src/views.py", VIEW), _say("done")],
        [_verdict("approve", findings=[fake]), _verdict("approve")],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always", max_rounds=1)
    state = await _run(panel)
    assert state.stop == Stop.FAILED and not state.ledger and not _security_requests(reviewer)
    (key,) = state.security_questions
    assert key in str(reviewer.requests[-1]["messages"])
    assert HOLE["title"] in chat_review_loop.report(state, {})
    state = panel._saved_loop = LoopState.from_json(state.to_json())
    chat_review_loop._show_end(panel, state)
    if resolution == "quote":
        reviewer.script = [_verdict(findings=[dict(HOLE, severity=severity)])]
    else:
        reason = "The middleware already verifies ownership." if resolution == "withdraw" else "ok"
        decisions = [] if resolution == "omit" else [dict(id=key, status="withdrawn", note=reason)]
        reviewer.script = [_verdict("approve", previous=decisions), _verdict("approve")]
    await _press(panel, "Start review")
    if resolution in ("withdraw", "quote"):
        restored = LoopState.from_json(state.to_json())
        (entry,) = restored.clarification_history
        assert key in entry and HOLE["title"] in entry and severity in entry
        assert "invented_code" not in entry
        text = chat_review_loop.report(restored, {})
        assert entry in text and "Findings: none" not in text
        assert (reason if resolution == "withdraw" else "Quote verified") in entry
    if resolution == "withdraw":
        assert state.stop == Stop.APPROVED and not state.security_questions
    elif resolution == "quote":
        assert state.stop == Stop.SECURITY and state.blocking() and not state.security_questions
    else:
        assert state.stop == Stop.FAILED and key in state.security_questions


@pytest.mark.asyncio
async def test_interrupted_fresh_recovery_resumes_new_receipts_only(qtbot, project, monkeypatch):
    from polyglot_ai.core.review import security_batches

    monkeypatch.setattr(security_batches, "MAX_WIDTH", 4800)
    err = [StreamChunk(finish_reason="error", error_kind="rate_limit", delta_content="limit")]
    body = VIEW + "# first-batch\n" + "x" * 7200 + "\n# last-batch\n"
    builder, reviewer = _models(
        [_write(1, "src/views.py", body), _say("done")],
        [_verdict("approve"), _verdict(findings=[HOLE]), err],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always", max_rounds=1)
    state = await _run(panel)
    assert state.security["batches_done"] == 1
    state.security["retained"][0] = "{bad"
    state = panel._saved_loop = LoopState.from_json(state.to_json())
    chat_review_loop._show_end(panel, state)
    reviewer.script = [_verdict("approve"), err]
    await _press(panel, "Continue security review")
    assert state.stop == Stop.FAILED and not state.security["batches_done"]
    await _press(panel, "Start security check")
    assert state.stop == Stop.LIMIT and state.security["batches_done"] == 1
    assert state.security["recovery_required"] and not state.security_done
    assert "first-batch" in str(reviewer.requests[-2]["messages"])
    state = panel._saved_loop = LoopState.from_json(state.to_json())
    chat_review_loop._show_end(panel, state)
    reviewer.script = [_verdict("approve")]
    await _press(panel, "Continue security review")
    assert state.stop == Stop.APPROVED and state.security_done
    prompt = str(reviewer.requests[-1]["messages"])
    assert "first-batch" not in prompt and "last-batch" in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_audit_duplicate_keeps_verified_ordinary_quote(qtbot, project, reverse):
    unsupported = dict(HOLE, file="src/upload.py", evidence="fabricated_line()")
    rows = [
        unsupported,
        dict(unsupported, category="bug", severity="medium", evidence="retries = 0"),
    ]
    builder, reviewer = _models(
        [],
        [
            loop_tests._audit_read(),
            _verdict(findings=rows[::-1] if reverse else rows),
            _verdict("approve"),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always")
    state = await loop_tests._audit(panel)
    assert state.stop == Stop.AUDIT
    (item,) = state.blocking()
    assert (item.category, item.severity, item.evidence, item.line) == (
        "security",
        "high",
        "retries = 0",
        1,
    )
    assert item.verified


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["severity", "line", "unicode", "revision_path"])
async def test_unsupported_approval_cannot_be_cleared_by_another_finding(qtbot, project, mismatch):
    claim = dict(HOLE, severity="critical", evidence="invented_call()")
    correction = dict(HOLE, severity="critical")
    body = VIEW
    if mismatch == "severity":
        correction["severity"] = "low"
    elif mismatch == "line":
        body = "first_call()\n" + "\n" * 29 + VIEW
        correction["line"] = 31
    elif mismatch == "unicode":
        claim["title"] = "权限检查缺失"
        correction["title"] = "日志格式"
    else:
        claim["file"] = "src/Views.py"
    builder, reviewer = _models(
        [_write(1, "src/views.py", body), _say("done")],
        [
            _verdict("approve", findings=[claim]),
            _verdict("approve", findings=[correction]),
            _verdict("approve"),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always", max_rounds=1)
    state = await _run(panel)
    assert state.stop == Stop.FAILED and len(state.security_questions) == 1
    assert not state.reviewer_approved and not state.clarification_history
    assert claim["title"] in state.stop_detail


@pytest.mark.asyncio
async def test_security_questions_at_two_lines_need_independent_decisions(qtbot, project):
    fake = dict(HOLE, evidence="invented_call()")
    builder, reviewer = _models(
        [_write(1, "src/views.py", VIEW + "save(task)\n"), _say("done")],
        [_verdict("approve", findings=[fake, dict(fake, line=2)]), _verdict("approve")],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always")
    state = await _run(panel)
    assert state.stop == Stop.FAILED and len(state.security_questions) == 2
    assert "line 1" in state.stop_detail and "line 2" in state.stop_detail


@pytest.mark.asyncio
@pytest.mark.parametrize("line", [2, 81])
async def test_audit_cannot_borrow_verified_quote_from_another_line(qtbot, project, line):
    (project / "src/upload.py").write_text("retries = 0" + "\n" * (line - 1) + "unrelated = 1\n")
    claim = dict(HOLE, file="src/upload.py", evidence="missing()", line=1, severity="critical")
    other = dict(claim, category="bug", line=line, evidence="unrelated = 1", severity="low")
    builder, reviewer = _models(
        [], [loop_tests._audit_read(), _verdict(findings=[claim, other]), _verdict("approve")]
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always")
    state = await loop_tests._audit(panel)
    assert state.stop == Stop.AUDIT and not state.blocking()
    security, ordinary = state.ledger.values()
    assert security.category == "security" and not security.evidence and security.line is None
    assert (ordinary.category, ordinary.line, ordinary.severity) == ("bug", line, "low")


@pytest.mark.asyncio
@pytest.mark.parametrize("audit", [True, False])
async def test_security_recovers_automatically_on_a_fresh_request(qtbot, project, audit):
    builder, reviewer = _models(
        [] if audit else [_write(1, "src/views.py", VIEW), _say("Done.")],
        ([loop_tests._audit_read()] if audit else [])
        + [
            _verdict("approve"),
            _say("{private"),
            _say("no verdict"),
            _verdict("approve"),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always")
    state = await (loop_tests._audit(panel) if audit else _run(panel))
    assert state.stop == (Stop.AUDIT if audit else Stop.APPROVED)
    assert state.security["reviewed"] and state.security["fresh_retries"] == 1
    assert len(_security_requests(reviewer)) == 3
    assert "{private" not in str(_security_requests(reviewer)[-1]["messages"])
    assert "{private" not in state.to_json()


@pytest.mark.asyncio
async def test_unreadable_audit_verdict_offers_start_audit_and_resumes(qtbot, project):
    builder, reviewer = _models(
        [], [loop_tests._audit_read(), _verdict("approve"), *[_say("invalid") for _ in range(4)]]
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always")
    state = await loop_tests._audit(panel)
    assert state.stop == Stop.FAILED and state.security["verdict_gap"]
    assert (
        "Start audit" in state.stop_detail and "Continue security review" not in state.stop_detail
    )
    reviewer.script = [_verdict("approve")]
    await _press(panel, "Start audit")
    assert state.stop == Stop.AUDIT and state.security["reviewed"] and not builder.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("audit", [True, False])
async def test_security_trailing_comment_cannot_erase_supported_finding(qtbot, project, audit):
    claim = dict(HOLE, file="src/upload.py", evidence="retries = 0") if audit else HOLE
    bad = (
        json.dumps({"verdict": "changes_requested", "findings": [claim]})
        + "\nCheck before merging."
    )
    builder, reviewer = _models(
        [] if audit else [_write(1, "src/views.py", VIEW), _say("Done.")],
        ([loop_tests._audit_read()] if audit else [])
        + [_verdict("approve"), _say(bad), _verdict("approve")],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always", max_rounds=1)
    state = await (loop_tests._audit(panel) if audit else _run(panel))
    assert state.stop == (Stop.AUDIT if audit else Stop.SECURITY)
    assert [f.title for f in state.blocking()] == [claim["title"]]
    assert len(_security_requests(reviewer)) == 2
    assert "Check before merging." not in state.to_json()


def test_audit_card_and_choice_label_show_duplicate_proof_and_unverified_hint(qtbot, project):
    from types import SimpleNamespace
    from polyglot_ai.core.review.loop import Finding, LoopConfig, ReviewReply

    state = LoopState(LoopConfig(), "audit", audit=True, round=1, stop=Stop.AUDIT)
    state.ledger["F6"] = Finding(
        "F6",
        "medium",
        "docker-compose.yml",
        32,
        "The application connects to PostgreSQL as the bootstrap superuser",
        category="security",
        side="after",
        end_line=35,
        evidence="DATABASE_USER: postgres",
    )
    state.ledger["F7"] = Finding(
        "F7",
        "medium",
        "docker-compose.yml",
        None,
        "The Laravel application connects using the PostgreSQL bootstrap superuser",
        category="security",
        status="parked",
        reported_line=9,
        parked_because="no evidence given",
    )
    state = LoopState.from_json(state.to_json())
    panel = _panel(qtbot, project, *_models([], []), security="always")
    card = chat_review_loop.audit_card(
        state, SimpleNamespace(reply=ReviewReply("approve", "", [], [], ""), tool_log=[])
    )
    chat_review_loop._add_audit_choice(panel, state)
    labels = panel.findChildren(QLabel, "reviewLoopAuditFindingTitle")
    text = next(label.text() for label in labels if "Laravel" in label.text())
    for shown in (card, text):
        assert "Possible duplicate of F6" in shown
        assert "Verified quote at docker-compose.yml:32-35" in shown
        assert "Unverified report at docker-compose.yml:9" in shown
    assert state.ledger["F7"].status == "parked" and not state.ledger["F7"].verified


@pytest.mark.asyncio
@pytest.mark.parametrize("audit", [True, False])
@pytest.mark.parametrize("duplicate_key", [True, False])
async def test_conflicting_security_verdicts_do_not_silently_approve(
    qtbot, project, audit, duplicate_key
):
    claim = dict(HOLE, file="src/upload.py", evidence="retries = 0") if audit else HOLE
    conflict = (
        json.dumps({"verdict": "changes_requested", "findings": [claim]})
        + '\n{"verdict":"approve"}'
    )
    if duplicate_key:
        conflict = conflict.replace("}\n{", ",")
    builder, reviewer = _models(
        [] if audit else [_write(1, "src/views.py", VIEW), _say("Done.")],
        ([loop_tests._audit_read()] if audit else [])
        + [_verdict("approve"), _say(conflict), _verdict("approve")],
    )
    panel = _panel(qtbot, project, builder, reviewer, security="always", max_rounds=1)
    state = await (loop_tests._audit(panel) if audit else _run(panel))
    assert state.stop == (Stop.AUDIT if audit else Stop.SECURITY)
    assert len(_security_requests(reviewer)) == 2
    assert [f.title for f in state.blocking()] == [claim["title"]]
    assert state.security["reply_issue"] == "multiple"
