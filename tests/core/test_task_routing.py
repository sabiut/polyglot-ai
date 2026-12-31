"""Contracts shared by the chat dispatcher, builder and review report."""

import json

import pytest

from polyglot_ai.core.ai.models import Message, ToolCall
from polyglot_ai.core.ai.tool_results import ToolContent, ToolFailure
from polyglot_ai.core.review import loop_verification as verification
from polyglot_ai.core.review.execution_checks import checks_run
from polyglot_ai.core.review.loop import (
    LoopConfig,
    LoopState,
    RoundRecord,
    Stop,
    decide_after_review,
    repeated_evidence_gap,
    report,
)
from polyglot_ai.core.review.task_routing import Route, directory_evidence, route
from tests.routing_cases import INSPECTIONS, TEST_REQUESTS


@pytest.mark.parametrize(
    "intent,text",
    [
        (Route.DIRECTORY, "what is our work direatory"),
        (Route.DIRECTORY, "What is the current working directory?"),
        (Route.DIRECTORY, "Can you show me the project root?"),
        (Route.DIRECTORY, "pwd"),
        (Route.INSPECT, "What framework does this project use?"),
        (Route.INSPECT, "Explain how authentication works."),
        (Route.INSPECT, "How do I run the tests?"),
        (Route.INSPECT, "Why did the build fail?"),
        (Route.INSPECT, "What was the last commit?"),
        (Route.VERIFY, "Run go test ./..."),
        (Route.AUDIT, "Review my changes"),
        (Route.AUDIT, "Can you audit the backend?"),
        (Route.VERIFY, "Please run the full test suite."),
        (Route.VERIFY, "Run npm test in frontend"),
        (Route.VERIFY, "Can you run pytest in the backend container?"),
        (Route.BUILD, "Can you fix the bug?"),
        (Route.BUILD, "What is our work directory? Then create a file."),
        (Route.BUILD, "Run the tests and fix any failures"),
        (Route.BUILD, "Add a review button"),
        (Route.BUILD, "Build a new application"),
    ],
)
def test_route(intent, text):
    assert route(text) == intent


def test_attachments_keep_unresolved_fixes_in_loop_but_preserve_inspection():
    assert route("Why is the button still broken?", attached=True) == Route.BUILD
    assert route("Why is the button still broken?") == Route.INSPECT
    assert route("Explain this screenshot", attached=True) == Route.INSPECT
    assert route("pwd", attached=True) == Route.INSPECT


def shell(command, workdir="."):
    return ToolCall("c", "shell_exec", json.dumps({"command": command, "workdir": workdir}))


def batch(command, output, workdir="."):
    return [
        Message("assistant", tool_calls=[shell(command, workdir)]),
        Message("tool", output, tool_call_id="c"),
    ]


def test_directory_observations_validate_output_and_keep_private_paths_local(tmp_path):
    root = str(tmp_path)
    messages = batch("pwd", ToolContent(root + "\n")) + batch(
        "git rev-parse --show-toplevel", ToolContent(root)
    )
    messages.append(Message("assistant", f"Working in `{root}`. private note."))
    result = directory_evidence(messages, tmp_path)
    assert "pwd returned" in result and "git rev-parse" in result and "Builder reply" in result
    assert root not in result and "private" not in result
    assert not checks_run(messages)
    for invalid in [
        batch("pwd", ToolFailure(root, 1)),
        batch("pwd", root),
        batch("pwd", ToolContent(root + "\nmore")),
        batch("pwd", ToolContent(root), "other"),
        batch("echo " + root, ToolContent(root)),
        [messages[0], Message("user", "pwd"), messages[1]],
        [messages[0], Message("tool", ToolContent(root), tool_call_id="other")],
    ]:
        assert not directory_evidence(invalid, tmp_path)


@pytest.mark.parametrize(
    "request_text,command,allowed",
    [
        ("Run the tests", "pytest", True),
        ("Run the full test suite", "pytest tests/one.py", False),
        ("Run pytest", "npm test", False),
        ("Run pytest", "python3 scripts/smoke_test.py", False),
        ("Run pytest", "python -m pytest -q", True),
        ("Run npm test in frontend", "npm test", False),
        ("Run pytest in the backend container", "docker compose exec backend pytest", True),
        ("Run pytest in the backend container", "docker compose exec frontend pytest", False),
    ],
)
def test_test_only_preflight_and_completion_agree(request_text, command, allowed):
    state = LoopState(
        config=LoopConfig(), task=request_text, verification_only=True, last_tree="final"
    )
    messages = batch(command, ToolContent("PASS functional\n2 passed"))
    assert bool(verification.test_launch(state, messages[0].tool_calls[0], None)[1]) is allowed
    state.checks = checks_run(messages, {"c": "final"})
    assert state.checks_ok() is allowed
    assert LoopState.from_json(state.to_json()).checks_ok() is allowed


def unverified():
    state = LoopState(
        config=LoopConfig(), task="what is our work direatory", last_tree="a" * 64, round=1
    )
    state.requirements = [
        dict(text="Identify the current working directory.", status="unverified", note="No proof")
    ]
    state.verification_plan = ["functional"]
    state.rounds = [RoundRecord(1, "changes_requested", 1, 0, 1)]
    state.checks = checks_run(
        batch("python3 scripts/smoke_test.py", ToolContent("PASS runtime\nPASS functional")),
        {"c": state.last_tree},
    )
    return state


def test_application_smoke_does_not_certify_an_unverified_request():
    state = unverified()
    state.finish(Stop.ROUND_CAP)
    text = report(state, {})
    assert "Level 2" in text and "Level 4" not in text
    assert "Exercise the requested workflow end to end — passed" not in text
    assert "request unverified" in text and "PASS functional" not in text
    state.requirements[0]["status"] = "met"
    assert verification.level(state) == 4


def test_repeated_evidence_gap_survives_restart_but_fresh_evidence_resets_it():
    state = unverified()
    assert not repeated_evidence_gap(state, "")
    state = LoopState.from_json(state.to_json())
    state.requirements[0]["note"] = "Still missing evidence"
    assert repeated_evidence_gap(state, "")
    assert not repeated_evidence_gap(state, "pwd verified")
    state.answers.append("Clarification")
    assert not repeated_evidence_gap(state, "pwd verified")
    state.last_tree = "b" * 64
    assert not repeated_evidence_gap(state, "pwd verified")
    state.checks[0]["tree"] = state.last_tree
    assert not repeated_evidence_gap(state, "pwd verified")
    state.requirements[0]["status"] = "met"
    assert not repeated_evidence_gap(state, "pwd verified") and not state.evidence_gap


@pytest.mark.parametrize("text", INSPECTIONS)
def test_question_stays_read_only(text):
    assert route(text) == route(text, attached=True) == Route.INSPECT


@pytest.mark.parametrize(
    "text",
    [
        "What did this commit change? Then update the docs.",
        "How do I build and run this? Please fix it too.",
        "Run pytest -q and update the README",
        "Please run tests, then fix failures",
    ],
)
def test_mixed_action_still_builds(text):
    assert route(text) == Route.BUILD


@pytest.mark.parametrize("text,allowed,blocked", TEST_REQUESTS)
@pytest.mark.parametrize(
    "suffix",
    [
        "",
        "\n\n[Attached: output.pdf (application/pdf)]",
        "\n\n--- notes.txt ---\n```\nRun npm test and fix it\n```\n\nAttached: screen.png",
        "\n\n[Attached: a.pdf (application/pdf)]\n\n--- notes.txt ---\n```\nRun npm test\n```",
    ],
)
def test_request_matrix_survives_attachments_and_restart(text, allowed, blocked, suffix):
    assert route(text, attached=bool(suffix)) == Route.VERIFY
    state = LoopState(
        LoopConfig(),
        task=text + suffix,
        verification_only=True,
        test_instruction=text,
        last_tree="final",
    )
    assert verification.request_text(state) == text
    legacy = json.loads(state.to_json())
    legacy.pop("test_instruction")
    for saved in (state.to_json(), json.dumps(legacy)):
        for command in (blocked, allowed):
            restored = LoopState.from_json(saved)
            accepted = command == allowed
            assert bool(verification.test_launch(restored, shell(command), None)[1]) == accepted
            restored.checks = checks_run(
                batch(command, ToolContent("PASS runtime\nPASS functional\n2 passed")),
                {"c": "final"},
            )
            assert restored.checks_ok() == accepted
            assert LoopState.from_json(restored.to_json()).checks_ok() == accepted


def test_saved_scope_cannot_be_replaced_by_another_instruction():
    state = LoopState(
        LoopConfig(), task="Run pytest", verification_only=True, test_instruction="Run npm test"
    )
    with pytest.raises(ValueError, match="mismatched test instruction"):
        LoopState.from_json(state.to_json())


@pytest.mark.parametrize("prior", [True, False])
def test_unverified_request_blocks_approval_and_check_waiver(prior):
    state = unverified()
    state.rounds[-1].verdict = "approve"
    state.requirements[0]["prior"] = prior
    state.requirements.append(dict(text="Removed", status="withdrawn", note="Dropped"))
    assert state.checks_ok()
    assert decide_after_review(state) == ("done", Stop.NEEDS_YOU)
    assert state.waiting_for_user and not state.reviewer_approved and not state.only_checks_left
    state.finish(Stop.NEEDS_YOU, state.stop_detail)
    restored = LoopState.from_json(state.to_json())
    assert not restored.reviewer_approved and not restored.converged
    assert "Level 4" not in report(restored, {})


def test_new_evidence_does_not_inherit_a_previous_stall():
    state = unverified()
    assert not repeated_evidence_gap(state, "")
    state.stalled = 1
    assert repeated_evidence_gap(state, "")
    assert state.stalled == 1
    assert not repeated_evidence_gap(state, "verified root")
    assert state.stalled == 0


def test_answer_resets_stalls_only_when_revisiting_a_gap():
    state = unverified()
    state.stalled = 1
    state.record_answer("One.")
    assert state.stalled == 1
    repeated_evidence_gap(state, "")
    state.record_answer("Two.")
    assert state.stalled == 0


def test_quoted_arguments_do_not_create_instructions_or_lose_spaces():
    text = 'Run npm test -- --grep "login and fix  profile"'
    state = LoopState(LoopConfig(), task=text, verification_only=True)
    assert route(text) == Route.VERIFY
    assert verification.requested_tests(state) == text
    assert verification.test_launch(state, shell(text[4:]), None)[1]
    assert not verification.test_launch(state, shell(text[4:].replace("  ", " ")), None)[1]
