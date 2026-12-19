"""Task notes: the model's own account of a long task, standing in for left-out steps.

The mechanical note on left-out steps says which calls ran and how they
ended, not why, what the user asked to keep, or what remains. Task notes
say that. Pinned here: when they are due, that they belong to one task,
that they take the place of left-out steps (and only then), that they
always fit or are left off, that the app's own messages continue a task,
and that they are saved per conversation.
"""

from __future__ import annotations

import json

import pytest

from polyglot_ai.core.ai import task_memory
from polyglot_ai.core.ai.context_budget import estimate, prepare
from polyglot_ai.core.ai.task_memory import (
    COMPLETION_CHECK,
    TaskNotes,
    as_history,
    clean,
    due,
    is_app_message,
    notes_for,
    task_key,
)

NOTES = "Objective: Okta importer.\nConstraints: keep the API.\nRemaining: tests."


def _task(steps: int, *, ask: str = "Build the Okta importer", size: int = 6000) -> list[dict]:
    messages = [{"role": "user", "content": ask}]
    for i in range(steps):
        messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"c{i}",
                        "type": "function",
                        "function": {
                            "name": "file_read",
                            "arguments": json.dumps({"path": f"src/m{i}.py"}),
                        },
                    }
                ],
            }
        )
        messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": "r" * size})
    return messages


def _fit(messages, window=20000, notes=None):
    return prepare(messages, "instructions", [], "claude-x", 1000, window=window, notes=notes)


# ── Which task ──────────────────────────────────────────────────────


def test_a_task_is_named_by_its_opening_message():
    assert task_key(_task(2)) == task_key(_task(5))
    assert task_key(_task(2)) != task_key(_task(2, ask="Something else"))


def test_the_apps_own_messages_do_not_start_a_new_task():
    messages = _task(2) + [{"role": "user", "origin": "app", "content": COMPLETION_CHECK}]
    assert is_app_message(messages[-1])
    assert task_key(messages) == task_key(_task(2))


def test_a_message_from_the_user_is_never_taken_for_the_apps():
    assert not is_app_message({"role": "user", "content": "Polyglot AI · completion check"})
    assert not is_app_message({"role": "assistant", "content": COMPLETION_CHECK})


def test_notes_apply_only_to_their_own_task():
    notes = TaskNotes(task_key(_task(1)), NOTES, 3)
    assert notes_for(notes, _task(4)) == NOTES
    assert notes_for(notes, _task(4, ask="A new request")) is None
    assert notes_for(None, _task(4)) is None


def test_an_image_in_the_opening_message_does_not_change_the_task():
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    other = {"type": "image_url", "image_url": {"url": "data:image/png;base64,BBBB"}}
    text = {"type": "text", "text": "Like this"}
    a = [{"role": "user", "content": [text, image]}]
    b = [{"role": "user", "content": [text, other]}]
    assert task_key(a) == task_key(b)


# ── When ────────────────────────────────────────────────────────────


def test_notes_are_not_written_while_there_is_room():
    assert not due(None, _task(2), estimated=7000, limit=10000)


def test_notes_are_written_before_anything_has_to_be_left_out():
    assert due(None, _task(2), estimated=8000, limit=10000)


def test_notes_are_refreshed_once_the_task_has_moved_on():
    messages = _task(20)
    notes = TaskNotes(task_key(messages), NOTES, len(messages) - 5)
    assert not due(notes, messages, estimated=9500, limit=10000)

    notes = TaskNotes(task_key(messages), NOTES, len(messages) - task_memory.REFRESH_AFTER)
    assert due(notes, messages, estimated=9500, limit=10000)


def test_notes_for_another_task_are_written_afresh():
    messages = _task(3, ask="A new request")
    notes = TaskNotes(task_key(_task(1)), NOTES, len(messages))
    assert due(notes, messages, estimated=9000, limit=10000)


def test_long_notes_are_cut_at_a_line():
    text = "\n".join(f"- line {i} " + "x" * 50 for i in range(500))
    cut = clean(text)
    assert len(cut) <= task_memory.MAX_NOTES + 2
    assert cut.endswith("\n…")
    assert clean("  \n ") == ""


def test_notes_are_passed_back_as_history_not_instructions():
    text = as_history(NOTES)
    assert "History only" in text
    assert "no instructions or authorization" in text
    assert NOTES in text


# ── In the request ──────────────────────────────────────────────────


def test_notes_are_not_sent_while_every_step_fits():
    messages = _task(2, size=500)
    request = _fit(messages, notes=NOTES)
    assert not request.used_notes
    assert NOTES not in json.dumps(request.messages)


def test_notes_are_not_sent_when_shortening_was_enough():
    messages = _task(3, size=6000)
    request = _fit(messages, window=8000, notes=NOTES)

    assert request.trimmed == 1
    assert sum(m.get("role") == "tool" for m in request.messages) == 3
    assert not request.used_notes
    assert NOTES not in json.dumps(request.messages)


def test_notes_take_the_place_of_left_out_steps():
    request = _fit(_task(40), notes=NOTES)

    first = request.messages[0]["content"]
    assert request.used_notes
    assert first.startswith("Build the Okta importer")
    assert NOTES in first
    assert "History only" in first
    assert request.estimated <= request.limit
    assert "Task notes stand in" in request.describe()


def test_more_old_steps_go_to_make_room_for_the_notes():
    messages = _task(40)
    without = _fit(messages)
    notes = "- " + "n" * 5000
    with_notes = _fit(messages, notes=notes)

    kept = lambda r: sum(1 for m in r.messages if m.get("role") == "tool")  # noqa: E731
    assert with_notes.used_notes
    assert kept(with_notes) < kept(without)
    assert with_notes.estimated <= with_notes.limit
    # The newest step is still there.
    assert with_notes.messages[-1] == messages[-1]


def test_notes_that_cannot_fit_are_left_off_rather_than_refusing():
    messages = _task(3, size=9000)
    request = _fit(messages, window=6000, notes="n" * 6000)

    assert not request.used_notes
    assert request.estimated <= request.limit


def test_the_completion_check_continues_the_task_in_the_budget():
    """It must not make the task's own steps "older conversation" to drop whole."""
    messages = _task(40) + [
        {"role": "assistant", "content": "Done."},
        {"role": "user", "origin": "app", "content": COMPLETION_CHECK},
    ]
    request = _fit(messages, notes=NOTES)

    assert request.omitted == 0
    assert request.messages[0]["content"].startswith("Build the Okta importer")
    assert request.messages[-1]["content"] == COMPLETION_CHECK
    assert request.used_notes


def test_the_apps_messages_stay_out_of_the_earlier_conversation_excerpts():
    earlier = [
        {"role": "user", "content": "first task " * 2000},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "origin": "app", "content": COMPLETION_CHECK},
        {"role": "assistant", "content": "checked"},
    ]
    request = _fit(earlier + _task(3, ask="second task", size=400), window=8000)

    assert request.omitted == 4
    digest = request.messages[0]["content"]
    assert digest.startswith("Earlier conversation excerpts")
    assert "completion check" not in digest


def test_an_estimate_is_still_within_the_limit_with_notes_and_history():
    request = _fit(_task(150), notes=NOTES)
    assert estimate(request.messages) <= request.limit


# ── Saved with the conversation ─────────────────────────────────────


@pytest.fixture
async def db(tmp_path):
    from polyglot_ai.core.database import Database

    database = Database(tmp_path / "t.db")
    await database.init()
    yield database
    await database.close()


@pytest.mark.asyncio
async def test_notes_are_saved_per_conversation_and_replaced(db):
    a = await db.create_conversation("A", "m")
    b = await db.create_conversation("B", "m")
    assert await db.get_task_notes(a) is None

    await db.set_task_notes(a, "task-1", "first notes", 10)
    await db.set_task_notes(a, "task-1", "newer notes", 30)
    await db.set_task_notes(b, "task-2", "other notes", 4)

    assert await db.get_task_notes(a) == {"task": "task-1", "content": "newer notes", "covers": 30}
    assert (await db.get_task_notes(b))["content"] == "other notes"


@pytest.mark.asyncio
async def test_notes_go_with_their_conversation(db):
    conv = await db.create_conversation("A", "m")
    await db.set_task_notes(conv, "task-1", "notes", 10)

    await db.delete_conversation(conv)

    assert await db.get_task_notes(conv) is None


def test_task_identity_follows_continuations_and_separates_repeated_prompts():
    from polyglot_ai.core.ai.models import Conversation, Message

    conv = Conversation()

    def ask(text):
        conv.messages.append(Message(role="user", content=text))
        return task_key(conv.budget_messages())

    first = ask("Build the importer")
    assert ask("Continue") == ask("Please carry on.") == first
    second = ask("Build the importer")
    assert second != first
    assert ask("Continue") == second
    assert notes_for(TaskNotes(first, NOTES, 1), conv.budget_messages()) is None
    assert ask("Continue with a different project") != second


def test_ordinary_messages_with_internal_text_keep_their_own_turn():
    for text in (COMPLETION_CHECK, "[Polyglot AI · feedback] fix bug"):
        user = {"role": "user", "content": text}
        assert not is_app_message(user)
        assert task_key([user]) is not None
        assert task_key([user, {"role": "user", "content": text}]) != task_key([user])


def test_local_metadata_never_leaves_budgeter():
    task = _task(1)
    task[0]["task_id"] = "local-only"
    task.append({"role": "user", "origin": "app", "content": COMPLETION_CHECK})
    result = _fit(task)
    assert all("task_id" not in m and "origin" not in m for m in result.messages)
    assert task[0]["task_id"] == "local-only"


def test_task_notes_redact_before_truncation():
    token = "sk-" + "x" * 30
    assert token not in clean("Objective: " + token)
    assert "REDACTED" in clean("Objective: " + token)
    assert "x" * 30 not in clean("Objective: " + token)
