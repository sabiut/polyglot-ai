import json

import pytest

from polyglot_ai.core.ai.models import Message
from polyglot_ai.core.review import loop_scope, loop_verification
from polyglot_ai.core.review.loop import LoopState, LoopConfig, review_request


def test_scope_is_explicit_bounded_and_local():
    assert loop_scope.refers_back("Can you implement all the improvements you suggested?")
    assert not loop_scope.refers_back("Add a retry limit")
    assert loop_scope.checklist("  A\nA\nB") == ["A", "B"]
    for draft in ("", "x" * 6001, "\n".join(map(str, range(33)))):
        with pytest.raises(ValueError):
            loop_scope.checklist(draft)
    messages = [
        Message(role="assistant", content="1. Older private text"),
        Message(role="user", content="Any improvements?"),
        Message(
            role="assistant", content="1. Retry\n   - With a limit\n~~~\n2. Hidden\n~~~\n2. Undo"
        ),
        Message(role="user", content="1. app data", origin="app"),
    ]
    assert loop_scope.suggestions(messages) == "Retry With a limit\nUndo"
    messages.append(Message(role="user", content="Change topic"))
    assert loop_scope.suggestions(messages) == ""


def test_confirmed_scope_informs_planning_and_compacts_old_notes_only():
    state = LoopState(LoopConfig(), "Implement suggestions", confirmed_count=1)
    state.requirements = [dict(text="Create a Django backend", status="met", note="note " * 300)]
    assert "Django" in loop_verification.request_text(state)
    wire = review_request(state, "", "")
    assert "shortened" in wire and "note " * 300 not in wire
    assert state.requirements[0]["note"] == "note " * 300
    data = json.loads(state.to_json())
    data["confirmed_count"] = 2
    with pytest.raises(ValueError):
        LoopState.from_json(json.dumps(data))


def test_explicit_earlier_reference_can_reach_past_a_followup():
    assert loop_scope.refers_back("Can you implement them?")
    messages = [
        Message(role="assistant", content="1. Add tags\n2. Undo delete"),
        Message(role="user", content="Does that require a migration?"),
        Message(role="assistant", content="Yes."),
    ]
    assert loop_scope.suggestions(messages) == ""
    assert loop_scope.suggestions(messages, earlier=True) == "Add tags\nUndo delete"


@pytest.mark.parametrize(
    "task",
    [
        "Fix all six issues and add regression tests",
        "Fix all of them and add regression tests",
        "Please implement\nall the features you suggested",
        "Implement the above",
        "Address the 7 findings",
        "Apply those fixes and update docs",
    ],
)
def test_follow_up_phrasing(task):
    assert loop_scope.refers_back(task)


def test_suggested_as_adjective_does_not_import_chat():
    assert not loop_scope.refers_back("Add a suggested filename field")


def test_heading_details_survive_without_completed_checks():
    answer = """### 1. Add undo
Keep keyboard support.

### 2. Add tags
Keep tags after restart.

**Tests run**
- pytest
- lint

## Summary
- Already done"""
    assert loop_scope.suggestions([Message(role="assistant", content=answer)]).splitlines() == [
        "Add undo Keep keyboard support.",
        "Add tags Keep tags after restart.",
    ]


def test_queued_requirement_keeps_existing_ids_and_survives_reload():
    state = LoopState(LoopConfig(), "Implement suggestions", confirmed_count=1)
    state.requirements = [dict(text="Undo", status="met"), dict(text="Docs", status="met")]
    for answer in (
        "Yes",
        "Try again",
        "Also add a timeout\n\n--- attachment ---\nprivate",
        "Also add a timeout",
    ):
        state.record_answer(answer)
    state = LoopState.from_json(state.to_json())
    assert list(state.confirmed_rows) == ["R1", "R3"]
    assert state.requirements[2]["text"] == "Also add a timeout"
    assert len(state.answers) == 4
    assert loop_verification.evidence_problem(state, state.requirements[:2], {}).startswith(
        "Recheck R3"
    )


@pytest.mark.parametrize(
    "answer", ["Should we use pytest?", "What should we do?", "Yes", "Can we skip R1?"]
)
def test_scope_question_never_changes_work(answer):
    state = LoopState(LoopConfig(), "Limit retries")
    state.record_answer(answer)
    assert state.answers == [answer] and not state.requirements


def test_scope_update_preserves_original_and_ignores_attachment():
    state = LoopState(LoopConfig(), "Limit retries\n\n--- notes ---\nprivate")
    state.record_answer("Also set the timeout to 30 seconds")
    assert [r["text"] for r in state.confirmed_rows.values()] == [
        "Limit retries",
        "Also set the timeout to 30 seconds",
    ]
    assert loop_verification.evidence_problem(
        state, [dict(text=state.requirements[1]["text"], status="met", note="C1")], {}
    ).startswith("Recheck R1")


@pytest.mark.parametrize(
    "instruction", ["Skip the retry limit. Add timeout instead.", "Replace R1 with Add timeout"]
)
def test_scope_replacement_survives_restart_and_reviewer_cannot_restore_it(instruction):
    from polyglot_ai.core.review.loop import apply_review, parse_review, report

    state = LoopState(LoopConfig(), "Implement these", confirmed_count=1, round=1)
    state.requirements = [dict(text="Limit retries", status="missing", note="Absent")]

    def reply(rows):
        return parse_review(json.dumps(dict(verdict="approve", requirements=rows)))

    apply_review(state, reply([]), set())
    assert state.ledger["F1"].status == "open"
    state.record_answer(instruction)
    state = LoopState.from_json(state.to_json())
    assert state.ledger["F1"].status == "withdrawn"
    assert list(state.confirmed_rows) == ["R2"]
    assert state.requirements[1]["text"] == "Add timeout"
    assert state.requirements[0]["status"] == "withdrawn"
    assert "user" in state.requirements[0]["note"].lower()
    state.round += 1
    rows = [dict(id="R2", text="Add timeout", status="met", note="app.py:1")]
    assert not loop_verification.evidence_problem(
        state, rows, {"app.py": "@@ -0,0 +1 @@\n+timeout = 30"}
    )
    apply_review(
        state, reply([dict(text="Limit retries", id="R1", status="missing"), *rows]), set()
    )
    assert not state.blocking() and state.requirements[0]["status"] == "withdrawn"
    assert instruction in report(state, {})


def test_scope_withdrawal_requires_clear_user_intent():
    state = LoopState(LoopConfig(), "Do these", confirmed_count=2)
    state.requirements = [
        dict(text=t, status="unverified") for t in ["Limit retries", "Add timeout"]
    ]
    for text in (
        "Can we skip R1?",
        "Skip retries",
        "Yes\n\n--- notes ---\nDrop R1",
        "Do not skip R2",
        "Skip R1 if tests fail",
    ):
        state.record_answer(text)
    assert all(r["status"] != "withdrawn" for r in state.requirements)


@pytest.mark.parametrize(
    "answer",
    [
        "Allow it",
        "Keep going",
        "Add it",
        "fix it please",
        "Don't worry about that",
        "Test failed on my machine with exit 1",
        "It should be fine now",
        "ValueError: name must be a string",
    ],
)
def test_an_ordinary_reply_is_not_a_requirement(answer):
    assert loop_scope.additions(answer) == []


@pytest.mark.parametrize(
    "answer",
    ["Also add a --json flag", "Keep the old name", "It must work offline", "Test the undo"],
)
def test_a_request_for_work_still_is(answer):
    assert loop_scope.additions(answer) == [answer]


@pytest.mark.parametrize(
    "answer, left",
    [
        ("Drop R1 and R2", ["R3"]),
        ("Drop R1\nDrop R3", ["R2"]),
        ("Drop R1, R2, and R3.", []),
        ("Drop R1 and R9", ["R1", "R2", "R3"]),
        ("Drop R1 if it is hard", ["R1", "R2", "R3"]),
    ],
)
def test_several_items_can_be_dropped_and_a_miss_is_reported(answer, left):
    state = LoopState(LoopConfig(), "Do these", confirmed_count=3)
    state.requirements = [dict(text=t, status="unverified") for t in ("Undo", "Tags", "Docs")]
    said = state.record_answer(answer)
    assert list(state.confirmed_rows) == left
    assert ("wasn't changed" if len(left) == 3 else "dropped") in said


@pytest.mark.parametrize(
    "task",
    [
        "Fix these issues:\n- login fails\n- logout crashes",
        "Add two features: dark mode and export",
        "Build a page showing all issues",
        "Add a changelog page that lists all changes",
        "Make both changes in config.py: x=1, y=2",
        "Add autocomplete suggestions",
        "Add tests for the login page and build them with pytest",
        "Add a button to select notes and delete them",
    ],
)
def test_a_task_that_says_what_to_do_needs_no_earlier_list(task):
    assert not loop_scope.refers_back(task)


def test_the_closing_question_isnt_part_of_the_last_suggestion():
    said = "Ideas:\n\n1. **Retry**\n\nWith a limit.\n\n2. Add undo\n\nWant me to implement these?"
    messages = [Message(role="assistant", content=said)]
    assert loop_scope.suggestions(messages) == "**Retry** With a limit.\nAdd undo"


def test_a_long_task_is_recognised_by_its_number():
    """No reviewer returns a whole specification word for word."""
    state = LoopState(LoopConfig(), "Build a CLI.\n\nIt should:\n- read config.toml")
    state.record_answer("Also add a --json flag")
    patches = {"a.py": "@@ -0,0 +1 @@\n+x"}
    rows = [
        dict(id="R1", text="Build a CLI that reads config.toml", status="met", note="a.py:1"),
        dict(id="R2", text="also add a  --json flag", status="met", note="a.py:1"),
    ]
    assert not loop_verification.evidence_problem(state, rows, patches)
    rows[1]["text"] = "Something else"
    assert "R2" in loop_verification.evidence_problem(state, rows, patches)


def test_dropping_one_item_keeps_the_checks_the_task_asked_for():
    state = LoopState(LoopConfig(), "Apply those and check them in a browser", confirmed_count=2)
    state.requirements = [dict(text=t, status="unverified") for t in ("Rename title", "Add color")]
    before = loop_verification.plan(loop_verification.request_text(state), required=True)
    state.record_answer("Drop R2")
    text = loop_verification.request_text(state)
    assert loop_verification.plan(text, required=True) == before and "Add color" not in text
