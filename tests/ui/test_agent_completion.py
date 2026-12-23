"""The end of an Agent run, and the notes a long run keeps.

Completion check: after an Agent run that used tools, the model is asked
once to check its work against the request. If authorized work remains
it carries on; if not, it says so in a line. It is not asked in Chat
mode, in a workflow, when it ended by asking the user something, or
when the setting is off. The check is kept in the conversation but not
shown, before or after a reload.

Task notes: as a run nears its input limit the model writes notes on
the task. They are saved with the conversation, stand in for the steps
left out of later requests, and are picked up again when the
conversation is reopened.
"""

from __future__ import annotations

import json

import pytest

from polyglot_ai.core.ai.models import Conversation, Message, StreamChunk
from polyglot_ai.core.ai.task_memory import COMPLETION_CHECK, NOTES_REQUEST, TaskNotes, task_key
from polyglot_ai.ui.panels.chat_message import ChatMessage
from polyglot_ai.ui.panels.chat_panel import ChatPanel


def _tool_call(i: int, path: str) -> StreamChunk:
    return StreamChunk(
        tool_calls=[
            {
                "index": 0,
                "id": f"call_{i}",
                "function": {"name": "file_read", "arguments": json.dumps({"path": path})},
            }
        ],
        finish_reason="tool_calls",
    )


class _Scripted:
    """Answers each request with the next reply in ``script``.

    A reply is a path to read (a tool call) or text. Requests for task
    notes are answered with ``notes`` and kept apart.
    """

    display_name = "Fake"
    name = "fake"

    def __init__(self, script, notes="Objective: importer.\nRemaining: tests."):
        self.script = list(script)
        self.notes = notes
        self.requests: list[list[dict]] = []
        self.notes_requests: list[list[dict]] = []

    async def stream_chat(self, *, messages, model, tools=None, system_prompt=None, **kw):
        if messages and messages[-1].get("content") == NOTES_REQUEST:
            self.notes_requests.append(messages)
            yield StreamChunk(delta_content=self.notes, finish_reason="stop")
            return
        self.requests.append(messages)
        reply = self.script.pop(0) if self.script else "Nothing more."
        if reply.startswith("read:"):
            yield _tool_call(len(self.requests), reply[5:])
        else:
            yield StreamChunk(delta_content=reply, finish_reason="stop")


class _Registry:
    def __init__(self, size: int = 10) -> None:
        self.ran: list[str] = []
        self.size = size

    def needs_approval(self, name, args=None):
        return False

    def is_auto_approved(self, name, args=None):
        return True

    async def execute(self, name, arguments):
        self.ran.append(json.loads(arguments)["path"])
        return f"contents of {self.ran[-1]} " + "x" * self.size


class _ProviderManager:
    def __init__(self, provider):
        self._provider = provider

    def get_provider_for_model(self, full_id):
        return self._provider, "m"


def _panel(qtbot, provider, registry, *, agent=True, settings=None):
    panel = ChatPanel()
    qtbot.addWidget(panel)
    panel._db = None
    panel._provider_manager = _ProviderManager(provider)
    panel._tool_registry = registry
    panel._tools = []
    panel._mcp_client = None
    panel._context_builder = None
    panel._get_selected_model = lambda: ("fake:m", "M")
    panel._agent_mode = agent
    overrides = {"ai.task_notes": False, **(settings or {})}
    original = panel._setting
    panel._setting = lambda key: overrides[key] if key in overrides else original(key)
    conversation = Conversation(title="t", model="fake:m")
    conversation.messages.append(Message(role="user", content="Build the importer"))
    panel._current_conversation = conversation
    return panel, conversation


def _checks(conversation) -> int:
    return sum(m.role == "user" and m.content == COMPLETION_CHECK for m in conversation.messages)


def _shown(panel) -> list[str]:
    return [m.content for m in panel.findChildren(ChatMessage)]


# ── Completion check ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_an_agent_run_is_checked_once_and_ends_when_it_is_done(qtbot):
    provider = _Scripted(["read:a.py", "Done: wrote the importer.", "All done, tests pass."])
    panel, conversation = _panel(qtbot, provider, _Registry())

    await panel._stream_response()

    assert _checks(conversation) == 1
    assert len(provider.requests) == 3
    assert provider.requests[-1][-1]["content"] == COMPLETION_CHECK
    assert conversation.messages[-1].content == "All done, tests pass."


@pytest.mark.asyncio
async def test_work_found_at_the_check_is_carried_on(qtbot):
    provider = _Scripted(["read:a.py", "Done.", "read:tests.py", "Now really done."])
    registry = _Registry()
    panel, conversation = _panel(qtbot, provider, registry)

    await panel._stream_response()

    assert registry.ran == ["a.py", "tests.py"]
    assert _checks(conversation) == 1  # once per message
    assert conversation.messages[-1].content == "Now really done."


@pytest.mark.asyncio
async def test_the_check_is_not_shown_in_the_transcript(qtbot):
    provider = _Scripted(["read:a.py", "Done.", "All done."])
    panel, _conversation = _panel(qtbot, provider, _Registry())

    await panel._stream_response()

    assert not any(COMPLETION_CHECK in (text or "") for text in _shown(panel))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "agent", "settings"),
    [
        (["Just an answer."], True, {}),
        (["read:a.py", "Which database should I use?"], True, {}),
        (["read:a.py", "Done."], False, {}),
        (["read:a.py", "Done."], True, {"ai.completion_check": False}),
    ],
    ids=["no-tools-used", "asks-the-user", "chat-mode", "setting-off"],
)
async def test_when_there_is_no_check(qtbot, script, agent, settings):
    provider = _Scripted(script)
    panel, conversation = _panel(qtbot, provider, _Registry(), agent=agent, settings=settings)

    await panel._stream_response()

    assert _checks(conversation) == 0
    assert len(provider.requests) == len(script)


@pytest.mark.asyncio
async def test_no_check_inside_a_workflow(qtbot):
    provider = _Scripted(["read:a.py", "Done."])
    panel, conversation = _panel(qtbot, provider, _Registry())
    panel._workflow_running = True

    await panel._stream_response()

    assert _checks(conversation) == 0


@pytest.mark.asyncio
async def test_a_reloaded_conversation_hides_the_check(qtbot):
    panel, _ = _panel(qtbot, _Scripted([]), _Registry())
    panel._display_stored(Message(role="user", origin="app", content=COMPLETION_CHECK), {})
    panel._display_stored(Message(role="user", content="My own message"), {})

    texts = [m.content for m in panel.findChildren(ChatMessage)]
    assert "My own message" in texts
    assert COMPLETION_CHECK not in texts


# ── Task notes ──────────────────────────────────────────────────────


class _Db:
    def __init__(self, row=None) -> None:
        self.saved: list[tuple] = []
        self.row = row

    async def set_task_notes(self, conv_id, task, content, covers):
        self.saved.append((conv_id, task, content, covers))

    async def get_task_notes(self, conv_id):
        return self.row


@pytest.mark.asyncio
async def test_a_long_run_writes_notes_and_they_replace_left_out_steps(qtbot, monkeypatch):
    # Small window for the fake model, so a dozen reads fill it.
    from polyglot_ai.core.ai import context_budget

    real = context_budget.prepare
    monkeypatch.setattr(
        context_budget, "prepare", lambda *a, **kw: real(*a, **{**kw, "window": 12000})
    )
    reads = [f"read:f{i}.py" for i in range(14)]
    provider = _Scripted([*reads, "Done."])
    panel, conversation = _panel(
        qtbot,
        provider,
        _Registry(size=3000),
        agent=False,
        settings={"ai.task_notes": True},
    )
    db = _Db()
    panel._db = db
    conversation.id = 7

    await panel._stream_response()

    assert provider.notes_requests, "the notes were never asked for"
    assert panel._task_notes is not None
    assert panel._task_notes.task == task_key(conversation.budget_messages())
    assert db.saved and db.saved[-1][0] == 7
    # Once steps were left out, the notes came with the task's own message.
    later = [r for r in provider.requests if "Objective: importer." in json.dumps(r)]
    assert later, "the notes never reached the model"
    assert later[-1][0]["content"].startswith("Build the importer")
    assert "History only" in later[-1][0]["content"]
    assert conversation.messages[-1].content == "Done."


@pytest.mark.asyncio
async def test_notes_are_not_written_while_there_is_room(qtbot):
    provider = _Scripted(["read:a.py", "read:b.py", "Done."])
    panel, _ = _panel(qtbot, provider, _Registry(), agent=False, settings={"ai.task_notes": True})

    await panel._stream_response()

    assert provider.notes_requests == []
    assert panel._task_notes is None


@pytest.mark.asyncio
async def test_notes_that_fail_do_not_stop_the_run(qtbot, monkeypatch):
    from polyglot_ai.core.ai import task_memory

    monkeypatch.setattr(task_memory, "due", lambda *a: True)

    class _NoNotes(_Scripted):
        async def stream_chat(self, *, messages, **kw):
            if messages[-1].get("content") == NOTES_REQUEST:
                raise RuntimeError("rate limited")
            async for chunk in super().stream_chat(messages=messages, **kw):
                yield chunk

    provider = _NoNotes(["read:a.py", "Done."])
    panel, conversation = _panel(
        qtbot, provider, _Registry(), agent=False, settings={"ai.task_notes": True}
    )

    await panel._stream_response()

    assert panel._task_notes is None
    assert conversation.messages[-1].content == "Done."


@pytest.mark.asyncio
async def test_notes_are_picked_up_when_the_conversation_is_reopened(qtbot):
    panel, _ = _panel(qtbot, _Scripted([]), _Registry(), settings={"ai.task_notes": True})
    panel._db = _Db(row={"task": "abc", "content": "Objective: x", "covers": 12})

    await panel._load_task_notes(3)

    assert panel._task_notes == TaskNotes("abc", "Objective: x", 12)


@pytest.mark.asyncio
async def test_a_new_conversation_starts_without_notes(qtbot):
    panel, _ = _panel(qtbot, _Scripted([]), _Registry())
    panel._task_notes = TaskNotes("abc", "Objective: x", 12)

    panel._new_conversation()

    assert panel._task_notes is None


def _long_task(conversation):
    from polyglot_ai.core.ai.models import ToolCall

    for i in range(100):
        conversation.messages.extend(
            [
                Message(role="assistant", tool_calls=[ToolCall(str(i), "file_read", "{}")]),
                Message(role="tool", content="x" * 5000, tool_call_id=str(i)),
            ]
        )
    return conversation.budget_messages()


@pytest.mark.asyncio
async def test_disabled_memory_neither_loads_nor_transmits_notes(qtbot):
    from unittest.mock import AsyncMock

    provider = _Scripted([])
    panel, conv = _panel(qtbot, provider, _Registry())
    panel._db = AsyncMock()
    await panel._load_task_notes(1)
    panel._db.get_task_notes.assert_not_awaited()
    messages = _long_task(conv)
    panel._task_notes = TaskNotes(task_key(messages), "PRIVATE NOTES", 1)
    request, _ = panel._prepare_request(messages, "", provider, "m")
    assert "PRIVATE NOTES" not in json.dumps(request.messages)
    assert not await panel._write_task_notes(provider, "m", "", messages, request)
    assert not provider.notes_requests


@pytest.mark.asyncio
async def test_note_prompt_is_in_budget_and_tools_are_disabled(qtbot):
    from polyglot_ai.core.ai.context_budget import estimate

    class Recorder(_Scripted):
        async def stream_chat(self, *, messages, tools, **kwargs):
            assert tools is None
            async for chunk in super().stream_chat(messages=messages, **kwargs):
                yield chunk

    provider = Recorder([])
    panel, conv = _panel(qtbot, provider, _Registry(), settings={"ai.task_notes": True})
    messages = _long_task(conv)
    request, _ = panel._prepare_request(messages, "", provider, "m")
    assert await panel._write_task_notes(provider, "m", "", messages, request)
    sent = provider.notes_requests[0]
    assert sent[-1]["content"] == NOTES_REQUEST
    assert estimate(sent) + estimate("") + estimate(None) + 32 <= request.limit
    assert all("origin" not in m and "task_id" not in m for m in sent)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["length", "content_filter", "tool_calls", "error", None, "exception"]
)
async def test_failed_notes_keep_previous_memory_and_back_off(qtbot, reason):
    class Broken(_Scripted):
        async def stream_chat(self, *, messages, **kwargs):
            self.notes_requests.append(messages)
            if reason == "exception":
                raise RuntimeError("rate limited")
            yield StreamChunk(delta_content="Partial notes", finish_reason=reason)

    provider = Broken([])
    panel, conv = _panel(qtbot, provider, _Registry(), settings={"ai.task_notes": True})
    messages = _long_task(conv)
    conv.id = 5
    panel._db = _Db()
    old = panel._task_notes = TaskNotes(task_key(messages), "Previous notes", 1)
    request, _ = panel._prepare_request(messages, "", provider, "m")
    for _ in range(3):
        assert not await panel._write_task_notes(provider, "m", "", messages, request)
    assert panel._task_notes == old and not panel._db.saved
    assert len(provider.notes_requests) == 1
    assert not panel._working.active
    messages.extend([{"role": "assistant", "content": "working"}] * 20)
    await panel._write_task_notes(provider, "m", "", messages, request)
    assert len(provider.notes_requests) == 2


@pytest.mark.asyncio
async def test_restart_preserves_task_and_distinguishes_user_and_app_text(qtbot, tmp_path):
    from polyglot_ai.core.database import Database
    from polyglot_ai.core.ai.task_memory import notes_for

    path = tmp_path / "agent.db"
    db = Database(path)
    await db.init()
    try:
        provider = _Scripted([])
        panel, conv = _panel(qtbot, provider, _Registry(), settings={"ai.task_notes": True})
        conv.id = await db.create_conversation("Demo", "fake:m")
        panel._db = db
        conv.messages.extend(
            [
                Message(role="user", content=COMPLETION_CHECK),
                Message(role="user", content=COMPLETION_CHECK, origin="app"),
            ]
        )
        key = task_key(conv.budget_messages())
        await panel._persist_conversation()
        await db.set_task_notes(conv.id, key, "Remember this", 3)
        rows = await db.get_messages(conv.id)
        fork = await db.fork_conversation(conv.id, rows[-1]["id"])
        assert (await db.get_messages(fork))[-1]["origin"] == "app"
        assert await db.get_task_notes(fork) is None
    finally:
        await db.close()

    db = Database(path)
    await db.init()
    try:
        restored, _ = _panel(qtbot, provider, _Registry(), settings={"ai.task_notes": True})
        restored._db = db
        await restored._load_conversation(conv.id)
        assert _shown(restored).count(COMPLETION_CHECK) == 1
        reopened = restored._current_conversation
        reopened.messages.append(Message(role="user", content="Keep going"))
        assert notes_for(restored._task_notes, reopened.budget_messages()) == "Remember this"
        messages = _long_task(reopened)
        request, _ = restored._prepare_request(messages, "", provider, "m")
        assert "Remember this" in json.dumps(request.messages)
    finally:
        await db.close()


# ── What comes before the check ─────────────────────────────────────


@pytest.mark.asyncio
async def test_what_the_user_sent_is_read_before_the_check(qtbot):
    from polyglot_ai.ui.panels.chat_queue import QueuedMessage

    class Provider(_Scripted):
        async def stream_chat(self, **kw):
            async for chunk in super().stream_chat(**kw):
                if len(self.requests) == 2:  # sent as the reply is finishing
                    panel._message_queue.add(
                        QueuedMessage(
                            "Do not edit second.py",
                            "Do not edit second.py",
                            conversation,
                            model="fake:m",
                        )
                    )
                yield chunk

    provider = Provider(["read:a.py", "Done.", "Understood.", "All done."])
    panel, conversation = _panel(qtbot, provider, _Registry())

    await panel._stream_response()

    # The model answers the user first, and only then checks its work.
    assert provider.requests[2][-1]["content"] == "Do not edit second.py"
    assert COMPLETION_CHECK not in [m.get("content") for m in provider.requests[2]]
    assert provider.requests[3][-1]["content"] == COMPLETION_CHECK
    assert _checks(conversation) == 1 and len(provider.requests) == 4
    assert not panel._message_queue.items


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "checks"),
    [("completed", 0), ("needs_input — three or five", 0), ("blocked — no key", 0)],
)
async def test_a_stated_outcome_is_not_checked(qtbot, status, checks):
    provider = _Scripted(["read:a.py", f"Summary.\nSTATUS: {status}", "STATUS: completed"])
    panel, conversation = _panel(qtbot, provider, _Registry())

    await panel._stream_response()

    assert _checks(conversation) == checks
