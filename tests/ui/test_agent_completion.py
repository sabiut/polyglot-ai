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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply,checks",
    [
        ("STATUS: verification_failed", 1),
        ("STATUS: partial", 1),
        ("Which file?", 0),
        ("STATUS: completed", 0),
    ],
)
async def test_text_only_continue_checks_prior_work_once(qtbot, reply, checks):
    provider = _Scripted(["read:a.py", reply, "Checked."])
    panel, conversation = _panel(
        qtbot, provider, _Registry(), settings={"ai.max_tool_rounds_total": 1}
    )
    await panel._stream_response()
    panel._paused_run.button.click()
    await panel._stream_task
    assert _checks(conversation) == checks
    assert len(provider.requests) == 2 + checks
    assert panel._task_strip.isHidden()


@pytest.mark.asyncio
async def test_activity_and_pause_prevent_next_tool_until_resume(qtbot):
    import asyncio

    registry = _Registry()

    class Pausing(_Scripted):
        async def stream_chat(self, **kwargs):
            async for chunk in super().stream_chat(**kwargs):
                if chunk.tool_calls:
                    panel._task_strip.pause.click()
                    panel._task_strip.expand.click()
                    reached.set()
                yield chunk

    reached = asyncio.Event()
    provider = Pausing(["read:a.py", "STATUS: completed"])
    panel, _ = _panel(qtbot, provider, registry)
    task = asyncio.create_task(panel._stream_response())
    await asyncio.wait_for(reached.wait(), 5)
    assert not registry.ran and not task.done()
    strip = panel._task_strip
    assert "last activity" in strip.summary.full_text()
    assert "fake:m" in strip.details.full_text()
    assert strip.pause.text() == "Resume"
    strip.pause.click()
    await asyncio.wait_for(task, 5)
    assert registry.ran == ["a.py"]
    assert not strip.timer.isActive() and strip.isHidden()


@pytest.mark.asyncio
@pytest.mark.parametrize("queued,stale", [(True, False), (True, True), (False, False)])
async def test_continue_resumes_exact_budget_boundary(qtbot, queued, stale):
    from polyglot_ai.core.ai.task_run import PendingTurn
    from polyglot_ai.ui.panels.chat_panel import StreamOutcome

    correction = "Also update README"

    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            async for chunk in super().stream_chat(**kwargs):
                chunk.usage = {"prompt_tokens": 5}
                if queued and chunk.delta_content == "Done.":
                    panel._input.setPlainText(correction)
                    panel._on_send()
                yield chunk

    provider = Provider(["read:a.py", "Done.", "Checked.", "All done."])
    registry = _Registry()
    panel, conv = _panel(
        qtbot, provider, registry, settings={"ai.task_tokens": 10, "ai.completion_check": True}
    )
    assert await panel._stream_response() == StreamOutcome.PAUSED
    paused = panel._paused_run
    assert paused.point.pending == (PendingTurn.INSTRUCTION if queued else PendingTurn.CHECK)
    assert len(provider.requests) == 2 and not panel._message_queue.items
    if stale:
        conv.messages[-1] = Message(role="user", content="A replacement request")
    paused.button.click()
    if stale:
        assert panel._stream_task is None and not paused.button.isEnabled()
        assert len(provider.requests) == 2
        return
    await panel._stream_task
    assert provider.requests[2][-1]["content"] == (correction if queued else COMPLETION_CHECK)
    assert len(provider.requests) == 3 + int(queued)
    assert _checks(conv) == 1
    assert registry.ran == ["a.py"]
    assert panel._paused_run is None


@pytest.mark.asyncio
async def test_completion_check_that_uses_tools_stays_checked_across_continue(qtbot):
    provider = _Scripted(["read:a.py", "Done.", "read:b.py", "Checked."])
    registry = _Registry()
    panel, conv = _panel(qtbot, provider, registry, settings={"ai.max_tool_rounds_total": 2})
    await panel._stream_response()
    assert panel._paused_run.point.checking
    panel._paused_run.button.click()
    await panel._stream_task
    assert registry.ran == ["a.py", "b.py"]
    assert _checks(conv) == 1 and len(provider.requests) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["Chat", "Plan"])
async def test_continue_requires_original_mode_and_preserves_allowance(qtbot, mode):
    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            async for chunk in super().stream_chat(**kwargs):
                chunk.usage = {"prompt_tokens": 5}
                yield chunk

    provider = Provider(["read:a.py", "Done.", "Checked."])
    panel, conv = _panel(
        qtbot,
        provider,
        _Registry(),
        settings={"ai.max_tool_rounds_total": 1, "ai.task_tokens": 10, "ai.completion_check": True},
    )
    await panel._stream_response()
    paused = panel._paused_run
    panel.set_agent_mode(False, save=False)
    if mode == "Plan":
        panel._toggle_plan_mode()
    paused.button.click()
    assert panel._stream_task is None and panel._paused_run is paused
    assert "Agent" in paused.label.text() and paused.button.isEnabled()
    panel.set_agent_mode(True, save=False)
    paused.button.click()
    assert panel._task_run.used == 5
    await panel._stream_task
    assert panel._paused_run.point.checking and len(provider.requests) == 2
    panel._paused_run.button.click()
    await panel._stream_task
    assert _checks(conv) == 1 and len(provider.requests) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("followup", [False, True])
async def test_retry_includes_correction_queued_during_backoff(qtbot, monkeypatch, followup):
    import asyncio

    correction = "Actually skip the next step"
    sleep = asyncio.sleep

    async def backoff(delay):
        if delay == 1:
            panel._input.setPlainText(correction)
            panel._on_send()
            return
        await sleep(delay)

    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            if len(self.requests) == int(followup):
                self.requests.append(kwargs["messages"])
                yield StreamChunk(finish_reason="error", error_kind="network")
                return
            async for chunk in super().stream_chat(**kwargs):
                yield chunk

    provider = Provider(["read:a.py"] * followup + ["STATUS: completed"])
    panel, conv = _panel(qtbot, provider, _Registry(), settings={"ai.task_retries": 1})
    monkeypatch.setattr(asyncio, "sleep", backoff)
    await panel._stream_response()
    assert provider.requests[1 + followup][-1]["content"] == correction
    assert len(provider.requests) == 2 + followup
    assert sum(m.content == correction for m in conv.messages) == 1
    assert not panel._message_queue.items


@pytest.mark.asyncio
async def test_second_pause_holds_approved_tool(qtbot):
    import asyncio

    registry = _Registry()
    registry.needs_approval = lambda *args: True
    panel, _ = _panel(qtbot, _Scripted(["read:a.py", "STATUS: completed"]), registry)
    repaused = asyncio.Event()

    async def approve(*args):
        run = panel._task_run
        run.pause(True)
        loop = asyncio.get_running_loop()
        loop.call_soon(run.pause, False)
        loop.call_soon(run.pause, True)
        loop.call_soon(repaused.set)
        return True

    panel._request_tool_approval = approve
    task = asyncio.create_task(panel._stream_response())
    await asyncio.wait_for(repaused.wait(), 3)
    try:
        assert not registry.ran and not task.done()
    finally:
        panel._task_run.pause(False)
        await asyncio.wait_for(task, 3)
    assert registry.ran == ["a.py"]


@pytest.mark.asyncio
@pytest.mark.parametrize("start_agent", [False, True])
async def test_mode_locked_until_tool_dispatch_even_without_task_run(qtbot, start_agent):
    from polyglot_ai.ui.panels.chat_panel import StreamOutcome

    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            assert all(
                not btn.isEnabled() for btn in (panel._agent_btn, panel._chat_btn, panel._plan_btn)
            )
            assert bool(panel._task_run) == start_agent
            panel.set_agent_mode(not start_agent, save=False)
            yield _tool_call(1, "a.py")

    registry = _Registry()
    panel, conv = _panel(qtbot, Provider([]), registry, agent=start_agent)
    assert await panel._stream_response() == StreamOutcome.CANCELLED
    assert not registry.ran and len(conv.messages) == 1
    assert panel._chat_btn.isEnabled()


@pytest.mark.asyncio
async def test_chat_revalidates_mode_after_tool_approval(qtbot):
    from polyglot_ai.ui.panels.chat_panel import StreamOutcome

    registry = _Registry()
    registry.needs_approval = lambda *args: True
    panel, conv = _panel(qtbot, _Scripted(["read:a.py"]), registry, agent=False)

    async def approve(*args):
        panel.set_agent_mode(True, save=False)
        return True

    panel._request_tool_approval = approve
    assert await panel._stream_response() == StreamOutcome.CANCELLED
    assert not registry.ran
    conv.messages.append(Message(role="user", content="Continue"))
    await panel._stream_response()
    sent = panel._provider_manager._provider.requests[-1]
    assert [m["role"] for m in sent] == ["user", "assistant", "tool", "user"]
    assert sent[2]["tool_call_id"] == sent[1]["tool_calls"][0]["id"]
    assert "Cancelled" in sent[2]["content"]


@pytest.mark.asyncio
async def test_paused_followup_refreshes_before_first_dispatch(qtbot):
    import asyncio

    registry = _Registry()
    provider = _Scripted(["read:a.py", "STATUS: completed"])
    panel, conv = _panel(qtbot, provider, registry)
    paused = asyncio.Event()
    execute = registry.execute

    async def hold(*args):
        result = await execute(*args)
        panel._task_run.pause(True)
        paused.set()
        return result

    registry.execute = hold
    task = asyncio.create_task(panel._stream_response())
    await asyncio.wait_for(paused.wait(), 3)
    assert len(provider.requests) == 1
    correction = "Please stop reading files"
    panel._input.setPlainText(correction)
    panel._on_send()
    panel._task_run.pause(False)
    await asyncio.wait_for(task, 3)
    assert provider.requests[1][-1]["content"] == correction
    assert len(provider.requests) == 2 and registry.ran == ["a.py"]
    assert sum(m.content == correction for m in conv.messages) == 1
    assert not panel._message_queue.items


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["root", "registry", "conversation"])
@pytest.mark.parametrize("followup", [False, True])
async def test_execution_binding_survives_model_wait(qtbot, tmp_path, changed, followup):
    from polyglot_ai.ui.panels.chat_panel import StreamOutcome

    root = tmp_path
    first, second = _Registry(), _Registry()

    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            nonlocal root
            async for chunk in super().stream_chat(**kwargs):
                if len(self.requests) == 1 + followup:
                    if changed == "root":
                        root = tmp_path / "other"
                    elif changed == "registry":
                        panel._tool_registry = second
                    else:
                        panel._current_conversation = Conversation()
                yield chunk

    provider = Provider(["read:initial.py"] * followup + ["read:blocked.py"])
    panel, _ = _panel(qtbot, provider, first)
    panel._get_project_root = lambda: root
    assert await panel._stream_response() == StreamOutcome.CANCELLED
    assert first.ran == ["initial.py"] * followup
    assert not second.ran
    if changed == "conversation":
        assert not panel._current_conversation.messages


@pytest.mark.asyncio
async def test_first_save_after_project_switch_keeps_original_history(qtbot, db, tmp_path):
    from polyglot_ai.ui.panels.chat_panel import StreamOutcome

    original, other = tmp_path / "original", tmp_path / "other"
    original.mkdir()
    other.mkdir()

    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            panel._get_project_root = lambda: other
            yield StreamChunk(delta_content="reply", finish_reason="stop")

    panel, conv = _panel(qtbot, Provider([]), _Registry())
    panel._db = db
    panel._get_project_root = lambda: original
    assert await panel._stream_response() == StreamOutcome.CANCELLED
    assert (await db.list_conversations(project_root=str(original)))[0]["id"] == conv.id
    assert not await db.list_conversations(project_root=str(other))
    assert not panel._conv_list.count()


@pytest.mark.asyncio
async def test_stop_during_followup_save_closes_unsent_tool_and_reloads(qtbot, db, monkeypatch):
    import asyncio
    from polyglot_ai.ui.panels.chat_panel import StreamOutcome
    from polyglot_ai.core.ai.tool_results import DeferredTool

    registry = _Registry()
    panel, conv = _panel(qtbot, _Scripted(["read:a.py", "read:b.py"]), registry)
    panel._db = db
    entered, release = asyncio.Event(), asyncio.Event()
    insert = db.insert_message

    async def hold(*args, **kwargs):
        result = await insert(*args, **kwargs)
        if kwargs.get("tool_calls") and kwargs["tool_calls"][0]["id"] == "call_2":
            entered.set()
            await release.wait()
        return result

    monkeypatch.setattr(db, "insert_message", hold)
    task = asyncio.create_task(panel._stream_response())
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    release.set()
    assert await asyncio.wait_for(task, 5) == StreamOutcome.CANCELLED
    assert registry.ran == ["a.py"]
    rows = await db.get_messages(conv.id)
    assert [r["role"] for r in rows] == ["user", "assistant", "tool", "assistant", "tool"]
    assert isinstance(rows[-1]["content"], DeferredTool)
    assert rows[-1]["tool_call_id"] == "call_2"
    await panel._load_conversation(conv.id)
    assert len(panel._current_conversation.messages) == 5


@pytest.mark.asyncio
async def test_reopen_incomplete_saved_call_repairs_wire_without_replay(qtbot, db):
    from polyglot_ai.core.ai.tool_results import DeferredTool

    registry = _Registry()
    panel, _ = _panel(qtbot, _Scripted([]), registry)
    panel._db = db
    cid = await db.create_conversation("Interrupted", "fake:m")
    await db.insert_message(cid, "assistant", tool_calls=_tool_call(1, "a.py").tool_calls)
    await panel._load_conversation(cid)
    conv = panel._current_conversation
    assert isinstance(conv.messages[-1].content, DeferredTool)
    conv.messages.append(Message(role="user", content="Continue"))
    await panel._persist_conversation()
    await panel._load_conversation(cid)
    wire = panel._current_conversation.get_api_messages()
    assert [m["role"] for m in wire] == ["assistant", "tool", "user"]
    assert wire[1]["tool_call_id"] == "call_1" and not registry.ran


@pytest.mark.asyncio
async def test_send_after_project_cancellation_uses_fresh_transcript(qtbot, tmp_path, db):
    from polyglot_ai.ui.panels.chat_panel import StreamOutcome

    class Switch(_Scripted):
        async def stream_chat(self, **kwargs):
            panel._get_project_root = lambda: tmp_path / "B"
            panel._tool_registry = _Registry()
            yield StreamChunk(delta_content="Private A", finish_reason="stop")

    panel, original = _panel(qtbot, Switch([]), _Registry())
    panel._get_project_root = lambda: tmp_path / "A"
    panel._db = db
    assert await panel._stream_response() == StreamOutcome.CANCELLED
    provider = _Scripted(["Done"])
    panel._provider_manager._provider = provider
    panel._provider_manager.has_providers = True
    panel._input.setPlainText("work in B")
    panel._on_send()
    await panel._stream_task
    assert [m["content"] for m in provider.requests[0]] == ["work in B"]
    assert panel._current_conversation.id != original.id
    assert len(await db.list_conversations(project_root=str(tmp_path / "B"))) == 1
    assert all("work in B" not in (m["content"] or "") for m in await db.get_messages(original.id))


@pytest.mark.asyncio
@pytest.mark.parametrize("force_switch", [False, True])
async def test_inflight_result_stays_with_requesting_chat(qtbot, force_switch):
    from polyglot_ai.ui.panels.chat_panel import StreamOutcome

    class Registry(_Registry):
        async def execute(self, name, arguments):
            panel._new_conversation()
            assert panel._current_conversation is original
            if force_switch:
                panel._current_conversation = Conversation(model="fake:m")
            return "private tool result"

    panel, original = _panel(qtbot, _Scripted(["read:a.py", "Done"]), Registry())
    outcome = await panel._stream_response()
    assert [(m.tool_call_id, m.content) for m in original.messages if m.role == "tool"] == [
        ("call_1", "private tool result")
    ]
    if force_switch:
        assert outcome == StreamOutcome.CANCELLED
    else:
        assert outcome == StreamOutcome.COMPLETED
        panel._new_conversation()
    assert not panel._current_conversation.messages


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["get_messages", "get_task_notes"])
async def test_latest_history_selection_wins(qtbot, db, monkeypatch, stage):
    panel, _ = _panel(qtbot, _Scripted([]), _Registry(), settings={"ai.task_notes": True})
    panel._db = db
    a, b = [await db.create_conversation(name, "fake:m") for name in ("A", "B")]
    for cid, name in [(a, "A"), (b, "B")]:
        await db.insert_message(cid, "user", content=name)
        await db.set_task_notes(cid, name, "Objective: " + name, 1)
    read = getattr(db, stage)

    async def overlap(cid):
        if cid == a:
            await panel._load_conversation(b)
        return await read(cid)

    monkeypatch.setattr(db, stage, overlap)
    await panel._load_conversation(a)
    assert panel._current_conversation.id == b
    assert [m.content for m in panel._current_conversation.messages] == ["B"]
    assert panel._task_notes == TaskNotes("B", "Objective: B", 1)
    assert panel._persisted_message_count == 1


@pytest.mark.asyncio
async def test_saved_chat_from_another_project_is_readable_but_not_sent(qtbot, db, tmp_path):
    provider = _Scripted(["OK"])
    panel, _ = _panel(qtbot, provider, _Registry())
    panel._provider_manager.has_providers = True
    panel._db = db
    panel._get_project_root = lambda: tmp_path / "B"
    cid = await db.create_conversation("Other project", "fake:m", project_root=str(tmp_path / "A"))
    await db.insert_message(cid, "user", content="Project A only")
    await panel._load_conversation(cid)
    assert panel._current_conversation.messages[0].content == "Project A only"
    panel._input.setPlainText("Only project B")
    panel._on_send()
    await panel._stream_task
    assert [m["content"] for m in provider.requests[0]] == ["Only project B"]
    assert [m["content"] for m in await db.get_messages(cid)] == ["Project A only"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed", ["project", "conversation", "registry", "during_prompt", "none"]
)
async def test_plan_bound_to_original_chat_and_registry(qtbot, tmp_path, changed):
    from polyglot_ai.core.ai.models import ToolCall
    from polyglot_ai.core.ai.plan_models import PlanStatus

    provider = _Scripted(["read:one.py", "done"])
    registry = _Registry()
    registry.get_tool_definitions = lambda: []
    panel, conv = _panel(qtbot, provider, registry)
    panel._get_project_root = lambda: tmp_path
    call = ToolCall("1", "create_plan", '{"steps":[{"title":"step"}]}')
    conv.messages.append(Message(role="assistant", tool_calls=[call]))
    await panel._handle_plan_creation(call, "")
    plan = panel._current_plan
    if changed == "project":
        panel._get_project_root = lambda: tmp_path / "B"
    elif changed == "conversation":
        panel._new_conversation()
    elif changed == "registry":
        panel._tool_registry = _Registry()
    elif changed == "during_prompt":
        panel._context_builder = object()

        async def prompt(*args):
            panel._get_project_root = lambda: tmp_path / "B"
            return "prompt"

        panel._project_prompt = prompt
    await panel._run_plan_execution(plan)
    if changed == "none":
        assert registry.ran == ["one.py"] and plan.status == PlanStatus.COMPLETED
    else:
        assert not provider.requests and not registry.ran


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [False, True])
async def test_revision_reopens_with_matching_tool_results(qtbot, db, monkeypatch, edit):
    from PyQt6.QtWidgets import QInputDialog

    provider = _Scripted(["read:a.py", "New reply"])
    panel, conv = _panel(qtbot, provider, _Registry(), settings={"ai.completion_check": False})
    panel._db = db
    conv.id = await db.create_conversation("Saved", "fake:m")
    conv.messages.extend(
        [
            Message(role="assistant", content="first"),
            Message(role="user", content="Build the importer"),
            Message(role="assistant", content="old reply"),
        ]
    )
    await panel._persist_conversation()
    await panel._load_conversation(conv.id)
    if edit:
        monkeypatch.setattr(QInputDialog, "getMultiLineText", lambda *a: ("Updated", True))
        widget = next(
            w
            for w in panel.findChildren(ChatMessage)
            if getattr(w, "edit_source", None) is panel._current_conversation.messages[2]
        )
        widget._on_edit()
    else:
        panel._regenerate_last()
    await panel._stream_task
    revised = panel._current_conversation.id
    assert revised != conv.id
    assert (await db.get_messages(conv.id))[-1]["content"] == "old reply"
    await panel._load_conversation(revised)
    wire = panel._current_conversation.get_api_messages()
    assert [m["role"] for m in wire] == [
        "user",
        "assistant",
        "user",
        "assistant",
        "tool",
        "assistant",
    ]
    assert wire[2]["content"] == ("Updated" if edit else "Build the importer")
    assert wire[3]["tool_calls"][0]["id"] == wire[4]["tool_call_id"]
    assert wire[-1]["content"] == "New reply"


@pytest.mark.asyncio
async def test_orphan_from_older_revision_not_sent(qtbot, db):
    panel, _ = _panel(qtbot, _Scripted([]), _Registry())
    panel._db = db
    cid = await db.create_conversation("Old revision", "fake:m")
    await db.insert_message(cid, "assistant", content="no tool call")
    await db.insert_message(cid, "tool", tool_call_id="old", content="orphan")
    await panel._load_conversation(cid)
    assert [m["role"] for m in panel._current_conversation.get_api_messages()] == ["assistant"]
    panel._current_conversation.messages.append(Message(role="user", content="next"))
    await panel._persist_conversation()
    assert [m["content"] for m in await db.get_messages(cid)] == ["no tool call", "orphan", "next"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["root", "category", "same"])
async def test_sidebar_ignores_late_project_and_category_results(qtbot, tmp_path, change):
    panel, _ = _panel(qtbot, _Scripted([]), _Registry())
    panel._get_project_root = lambda: tmp_path

    class History:
        first = True

        async def list_conversations(self, **kw):
            if self.first:
                self.first = False
                if change == "root":
                    panel._get_project_root = lambda: tmp_path / "other"
                if change == "category":
                    panel._active_category = "work"
                await panel.populate_conversations()
                return [{"id": 1, "title": "Old"}]
            return [{"id": 2, "title": "Current"}]

    panel._db = History()
    await panel.populate_conversations()
    assert panel._conv_list.count() == 1 and panel._conv_list.item(0).text() == "Current"


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [True, False])
async def test_failed_save_retry_commits_one_complete_exchange(qtbot, db, monkeypatch, existing):
    from polyglot_ai.core.ai.models import ToolCall

    panel, conv = _panel(qtbot, _Scripted([]), _Registry())
    panel._db = db
    if existing:
        await panel._persist_conversation()
    conv.messages.extend(
        [
            Message(role="assistant", tool_calls=[ToolCall("id", "file_read", "{}")]),
            Message(role="tool", tool_call_id="id", content="read"),
            Message(role="assistant", content="done"),
        ]
    )
    insert = db.insert_message

    async def fail(cid, role, **kwargs):
        result = await insert(cid, role, **kwargs)
        if role == "tool":
            raise OSError("disk unavailable")
        return result

    monkeypatch.setattr(db, "insert_message", fail)
    with pytest.raises(OSError):
        await panel._persist_conversation()
    if existing:
        assert [row["role"] for row in await db.get_messages(conv.id)] == ["user"]
    else:
        assert conv.id is None and not await db.list_conversations()
        assert not panel._conv_list.count()
    monkeypatch.setattr(db, "insert_message", insert)
    await panel._persist_conversation()
    await panel._load_conversation(conv.id)
    assert [m.role for m in panel._current_conversation.messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]
    assert panel._current_conversation.messages[2].content == "read"


@pytest.mark.asyncio
async def test_concurrent_saves_persist_only_their_snapshot(qtbot, db, monkeypatch):
    import asyncio

    panel, conv = _panel(qtbot, _Scripted([]), _Registry())
    panel._db = db
    started, release = asyncio.Event(), asyncio.Event()
    insert = db.insert_message

    async def hold(*a, **kw):
        started.set()
        await release.wait()
        return await insert(*a, **kw)

    monkeypatch.setattr(db, "insert_message", hold)
    first = asyncio.create_task(panel._persist_conversation())
    await asyncio.wait_for(started.wait(), 5)
    conv.messages.append(Message(role="user", content="arrived later"))
    second = asyncio.create_task(panel._persist_conversation())
    release.set()
    await asyncio.wait_for(asyncio.gather(first, second), 5)
    assert [m["content"] for m in await db.get_messages(conv.id)] == [
        "Build the importer",
        "arrived later",
    ]
    assert len(await db.list_conversations()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["create", "rename", "delete", "pin"])
async def test_slow_sidebar_snapshot_cannot_undo_mutations(qtbot, db, monkeypatch, mutation):
    import asyncio
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QInputDialog, QMessageBox
    from polyglot_ai.ui.panels import chat_conversation_list as actions

    panel, conv = _panel(qtbot, _Scripted([]), _Registry())
    panel._db = db
    cid = await db.create_conversation("old", "fake:m")
    await panel.populate_conversations()
    read = db.list_conversations
    ready, release, refreshed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def lag(**kw):
        rows = await read(**kw)
        if not ready.is_set():
            ready.set()
            await release.wait()
        else:
            refreshed.set()
        return rows

    monkeypatch.setattr(db, "list_conversations", lag)
    task = asyncio.create_task(panel.populate_conversations())
    await asyncio.wait_for(ready.wait(), 5)
    item = panel._conv_list.item(0)
    assert item.data(Qt.ItemDataRole.UserRole) == cid
    if mutation == "create":
        await panel._persist_conversation()
    elif mutation == "rename":
        monkeypatch.setattr(QInputDialog, "getText", lambda *a, **kw: ("renamed", True))
        actions.rename(panel, item, cid)
    elif mutation == "delete":
        monkeypatch.setattr(QMessageBox, "exec", lambda *a: QMessageBox.StandardButton.Yes)
        actions.delete(panel, item, cid)
    else:
        actions.pin(panel, cid)
    await asyncio.wait_for(refreshed.wait(), 5)
    release.set()
    await task
    rows = [panel._conv_list.item(i).text() for i in range(panel._conv_list.count())]
    if mutation == "create":
        assert len(rows) == 2 and "old" in rows
    else:
        assert rows == {"rename": ["renamed"], "delete": [], "pin": ["• old"]}[mutation]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action", ["pause", "quick_resume", "correct", "switch", "correct_stop", "switch_stop"]
)
async def test_plan_interrupt_before_write(qtbot, action):
    import asyncio
    from tests.core.test_plan_executor import FakeRegistry, _tool_call_turn, _text_turn
    from polyglot_ai.core.ai.plan_models import PlanStatus
    from polyglot_ai.core.ai.models import ToolCall

    correction = action not in ("pause", "quick_resume")

    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            self.requests.append(kwargs)
            if len(self.requests) == 1:
                if correction:
                    if action.startswith("switch"):
                        panel._get_selected_model = lambda: ("other:m", "Other")
                    panel._input.setPlainText("Do not write to a.py")
                    panel._on_send()
                    if action.endswith("stop"):
                        panel._stop_generation()
                        await asyncio.sleep(0)
                else:
                    panel._task_strip.toggle()
                    if action == "quick_resume":
                        panel._task_strip.toggle()
                for chunk in _tool_call_turn('{"path":"a.py"}'):
                    yield chunk
            else:
                for chunk in _text_turn():
                    yield chunk

    provider = Provider([])
    registry = FakeRegistry()
    panel, conv = _panel(qtbot, provider, registry)
    call = ToolCall("plan", "create_plan", '{"steps":[{"title":"Step"}]}')
    conv.messages.append(Message(role="assistant", tool_calls=[call]))
    await panel._handle_plan_creation(call, "")
    plan = panel._current_plan
    panel._execute_plan(plan)
    if action.endswith("stop"):
        with pytest.raises(asyncio.CancelledError):
            await panel._stream_task
    else:
        await panel._stream_task
    assert not registry.executed
    if correction:
        assert plan.status == PlanStatus.CANCELLED
        assert "Do not write" in panel._input.toPlainText()
        await panel._run_plan_execution(plan)
        assert len(provider.requests) == 1
    else:
        assert plan.status == PlanStatus.PAUSED
        await panel._run_plan_execution(plan)
        assert plan.status == PlanStatus.COMPLETED
    assert not registry.executed


@pytest.mark.asyncio
@pytest.mark.parametrize("clear", [True, False])
async def test_delete_during_load_does_not_reopen_deleted_chat(qtbot, db, monkeypatch, clear):
    import asyncio
    from PyQt6.QtWidgets import QMessageBox
    from polyglot_ai.ui.panels import chat_conversation_list as actions

    panel, _ = _panel(qtbot, _Scripted([]), _Registry())
    panel._db = db
    cid = await db.create_conversation("deleted", "fake:m")
    await db.insert_message(cid, "user", content="deleted message")
    await panel.populate_conversations()
    original = db.get_messages
    monkeypatch.setattr(QMessageBox, "exec", lambda *a: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)

    async def race(key):
        rows = await original(key)
        if clear:
            panel.clear_all_history()
        else:
            actions.delete(panel, panel._conv_list.item(0), key)
        await panel._load_conversation(key)
        while panel._clearing_history or panel._deleting_chats:
            await asyncio.sleep(0.001)
        return rows

    monkeypatch.setattr(db, "get_messages", race)
    await asyncio.wait_for(panel._load_conversation(cid), 5)
    assert not await db.list_conversations()
    await panel._load_conversation(cid)
    assert panel._current_conversation.id is None
    panel._current_conversation.messages.append(Message(role="user", content="new message"))
    await panel._persist_conversation()
    assert (await original(panel._current_conversation.id))[-1]["content"] == "new message"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["regenerate", "edit", "changed", "missing"])
async def test_saved_screenshot_replay(qtbot, db, monkeypatch, tmp_path, action):
    from pathlib import Path
    from PyQt6.QtGui import QPixmap
    from PyQt6.QtWidgets import QInputDialog
    from polyglot_ai.ui.panels import chat_attachments
    from polyglot_ai.core.ai import model_catalog

    monkeypatch.setattr(
        model_catalog, "capabilities", lambda *a, **k: dict(vision=True, tools=True)
    )
    monkeypatch.setattr(chat_attachments, "ATTACH_DIR", tmp_path)
    provider = _Scripted(["OK", "New answer"])
    panel, _ = _panel(qtbot, provider, _Registry())
    provider.name = "claude_oauth"
    panel._provider_manager.has_providers = True
    panel._db = db
    panel._new_conversation()
    image = QPixmap(8, 8)
    image.fill()
    panel._attachments.add_from_pixmap(image)
    panel._input.setPlainText("What is in this screenshot?")
    panel._on_send()
    await panel._stream_task
    conv = panel._current_conversation
    original = conv.messages[0].attachments[0]
    assert "image_url" in str(provider.requests[0])
    await panel._load_conversation(conv.id)
    restored = panel._current_conversation
    assert restored.messages[0].attachments[0].image_data == original.image_data
    if action == "changed":
        replacement = QPixmap(12, 12)
        replacement.fill()
        assert replacement.save(str(original.path))
    elif action == "missing":
        Path(original.path).unlink()
        await panel._load_conversation(conv.id)
        restored = panel._current_conversation
        assert not restored.messages[0].attachments
    if action == "edit":
        monkeypatch.setattr(QInputDialog, "getMultiLineText", lambda *a: ("Updated", True))
        widget = next(
            w
            for w in panel.findChildren(ChatMessage)
            if getattr(w, "edit_source", None) is restored.messages[0]
        )
        widget._on_edit()
    else:
        panel._regenerate_last()
    if action in ("changed", "missing"):
        assert panel._current_conversation is restored
        assert len(provider.requests) == 1
        return
    await panel._stream_task
    assert len(provider.requests) == 2
    assert "image_url" in str(provider.requests[-1])
    await panel._load_conversation(panel._current_conversation.id)
    assert panel._current_conversation.messages[0].attachments[0].image_data == original.image_data


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["agent", "plan", "correction"])
async def test_plan_interrupt_withdraws_open_approval(qtbot, control):
    import asyncio
    from tests.core.test_plan_executor import FakeRegistry, FakeProvider, _tool_call_turn
    from polyglot_ai.core.ai.models import ToolCall
    from polyglot_ai.core.ai.plan_models import PlanStatus
    from polyglot_ai.ui.panels.plan_panel import PlanPanel

    registry = FakeRegistry(auto_approved=False)
    provider = FakeProvider([_tool_call_turn('{"path":"a.py"}')])
    panel, conv = _panel(qtbot, provider, registry)
    panel._plan_panel = PlanPanel(panel)
    call = ToolCall("plan", "create_plan", '{"steps":[{"title":"Step"}]}')
    conv.messages.append(Message(role="assistant", tool_calls=[call]))
    await panel._handle_plan_creation(call, "")
    plan = panel._current_plan
    cards = []

    def interrupt(*args):
        cards.append(panel._plan_approval)
        if control == "agent":
            panel._task_strip.toggle()
        elif control == "plan":
            panel._plan_panel._on_pause()
        else:
            panel._input.setPlainText("Skip the write")
            panel._on_send()

    panel._notify_approval = interrupt
    await asyncio.wait_for(panel._run_plan_execution(plan), 3)
    assert cards and cards[0]._decided_already
    assert panel._plan_approval is None
    assert not registry.executed
    assert plan.status == (PlanStatus.CANCELLED if control == "correction" else PlanStatus.PAUSED)


@pytest.mark.asyncio
async def test_screenshot_save_failure_retries_message_and_image_together(
    qtbot, db, monkeypatch, tmp_path
):
    from PyQt6.QtGui import QPixmap
    from polyglot_ai.ui.panels import chat_attachments

    monkeypatch.setattr(chat_attachments, "ATTACH_DIR", tmp_path)
    panel, conv = _panel(qtbot, _Scripted([]), _Registry())
    panel._db = db
    image = QPixmap(5, 5)
    image.fill()
    panel._attachments.add_from_pixmap(image)
    conv.messages[0].attachments = [chat_attachments.snapshot_image(panel._attachments.pending[0])]
    insert = db.insert_attachment

    async def fail(*args):
        await insert(*args)
        raise OSError("save failed")

    monkeypatch.setattr(db, "insert_attachment", fail)
    with pytest.raises(OSError):
        await panel._persist_conversation()
    assert conv.id is None and not await db.list_conversations()
    monkeypatch.setattr(db, "insert_attachment", insert)
    await panel._persist_conversation()
    rows = await db.get_messages(conv.id)
    assert len(rows) == 1 and len(rows[0]["saved_images"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [0, 1, 2])
async def test_delete_selected_chat_never_opens_neighbour(qtbot, db, monkeypatch, row):
    import asyncio
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QMessageBox
    from polyglot_ai.ui.panels import chat_conversation_list as actions

    panel, _ = _panel(qtbot, _Scripted([]), _Registry())
    panel._db = db
    for title in ("one", "two", "three"):
        cid = await db.create_conversation(title, "fake:m")
        await db.insert_message(cid, "user", content=title)
    await panel.populate_conversations()
    loaded = []
    original = panel._load_conversation
    ready = asyncio.Event()

    async def load(cid):
        loaded.append(cid)
        await original(cid)
        ready.set()

    monkeypatch.setattr(panel, "_load_conversation", load)
    monkeypatch.setattr(QMessageBox, "exec", lambda *a: QMessageBox.StandardButton.Yes)
    item = panel._conv_list.item(row)
    cid = item.data(Qt.ItemDataRole.UserRole)
    panel._conv_list.setCurrentRow(row)
    await asyncio.wait_for(ready.wait(), 3)
    assert panel._current_conversation.id == cid
    actions.delete(panel, item, cid)
    for _ in range(200):
        await asyncio.sleep(0.005)
        if not panel._deleting_chats:
            break
    assert len(await db.list_conversations()) == 2
    assert loaded == [cid]
    assert panel._current_conversation.id is None
    assert not panel._current_conversation.messages


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 10])
async def test_plan_obeys_agent_input_limit_before_write_and_resumes_fresh(qtbot, limit):
    from tests.core.test_plan_executor import (
        FakeProvider,
        FakeRegistry,
        _tool_call_turn,
        _text_turn,
    )
    from polyglot_ai.core.ai.models import ToolCall
    from polyglot_ai.core.ai.plan_models import PlanStatus

    turn = _tool_call_turn('{"path":"a.py"}')
    turn[-1].usage = {"prompt_tokens": 1000}
    registry = FakeRegistry()
    provider = FakeProvider([turn, _text_turn()])
    panel, conv = _panel(qtbot, provider, registry, settings={"ai.task_tokens": limit})
    call = ToolCall("plan", "create_plan", '{"steps":[{"title":"Step"}]}')
    conv.messages.append(Message(role="assistant", tool_calls=[call]))
    await panel._handle_plan_creation(call, "")
    plan = panel._current_plan
    await panel._run_plan_execution(plan)
    if limit:
        assert not registry.executed
        assert plan.status == PlanStatus.PAUSED
        assert "input tokens" in plan.steps[0].result
        assert len(provider._turns) == 1
        await panel._run_plan_execution(plan)
        assert not registry.executed
    else:
        assert len(registry.executed) == 1
    assert plan.status == PlanStatus.COMPLETED


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["pause", "correct"])
async def test_plan_interruption_during_agent_retry_blocks_resend(qtbot, action):
    import asyncio
    from polyglot_ai.core.ai.models import ToolCall
    from polyglot_ai.core.ai.plan_models import PlanStatus
    from tests.core.test_plan_executor import FakeRegistry

    class Unavailable(_Scripted):
        async def stream_chat(self, **kwargs):
            self.requests.append(kwargs)
            asyncio.get_running_loop().call_soon(interrupt)
            raise ConnectionError("connection lost")
            yield

    def interrupt():
        if action == "pause":
            panel._task_strip.toggle()
        else:
            panel._get_selected_model = lambda: ("other:m", "Other")
            panel._input.setPlainText("Skip the change")
            panel._on_send()

    provider = Unavailable([])
    panel, conv = _panel(qtbot, provider, FakeRegistry(), settings={"ai.task_retries": 1})
    call = ToolCall("plan", "create_plan", '{"steps":[{"title":"Step"}]}')
    conv.messages.append(Message(role="assistant", tool_calls=[call]))
    await panel._handle_plan_creation(call, "")
    plan = panel._current_plan
    await asyncio.wait_for(panel._run_plan_execution(plan), 5)
    assert len(provider.requests) == 1
    assert plan.status == (PlanStatus.PAUSED if action == "pause" else PlanStatus.CANCELLED)
    if action == "correct":
        assert panel._input.toPlainText() == "Skip the change"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "status", "permission", "unseen"])
async def test_paused_plan_bound_to_instructions_and_permissions(qtbot, action):
    from polyglot_ai.core.ai.models import ToolCall
    from polyglot_ai.core.ai.plan_models import PlanStatus
    from tests.core.test_plan_executor import FakeRegistry, _tool_call_turn, _text_turn

    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            self.requests.append(kwargs)
            if len(self.requests) == 1:
                panel._task_strip.toggle()
                chunks = _tool_call_turn('{"path":"old.py"}')
            elif panel._executing_plan and not registry.executed:
                chunks = _tool_call_turn('{"path":"new.py"}')
            else:
                chunks = _text_turn("Understood.")
            for chunk in chunks:
                yield chunk

    provider, registry = Provider([]), FakeRegistry()
    panel, conv = _panel(qtbot, provider, registry)
    panel._provider_manager.has_providers = True
    call = ToolCall("plan", "create_plan", '{"steps":[{"title":"Write a.py"}]}')
    conv.messages.append(Message(role="assistant", tool_calls=[call]))
    await panel._handle_plan_creation(call, "")
    plan = panel._current_plan
    await panel._run_plan_execution(plan)
    assert plan.status == PlanStatus.PAUSED and not registry.executed
    if action == "permission":
        panel.set_agent_mode(False, save=False)
        await panel._run_plan_execution(plan)
        assert plan.status == PlanStatus.PAUSED and len(provider.requests) == 1
        panel.set_agent_mode(True, save=False)
    elif action == "unseen":
        conv.messages.append(Message(role="user", content="Cancel this plan."))
        conv.messages.append(Message(role="assistant", content="Understood."))
    else:
        panel._input.setPlainText("Any updates?" if action == "status" else "Do not write a.py.")
        panel._on_send()
        if action == "cancel":
            assert plan.status == PlanStatus.CANCELLED
        await panel._stream_task
    before = len(provider.requests)
    await panel._run_plan_execution(plan)
    if action in ("cancel", "unseen"):
        assert plan.status == PlanStatus.CANCELLED
        assert not registry.executed and len(provider.requests) == before
    else:
        assert plan.status == PlanStatus.COMPLETED
        assert len(registry.executed) == 1 and "new.py" in registry.executed[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_plan_manual_resume_carries_tokens_and_retries_until_limit(qtbot, stop):
    import asyncio
    from polyglot_ai.core.ai.models import ToolCall
    from polyglot_ai.core.ai.plan_models import PlanStatus
    from tests.core.test_plan_executor import (
        FakeProvider,
        FakeRegistry,
        _tool_call_turn,
        _text_turn,
    )

    class Registry(FakeRegistry):
        async def execute(self, name, args):
            result = await super().execute(name, args)
            if len(self.executed) == 1:
                panel._task_run.attempts = 1
                if stop:
                    panel._stop_generation()
                    await asyncio.sleep(0)
                else:
                    panel._task_strip.toggle()
            return result

    turns = [_tool_call_turn('{"path":"a.py"}'), _tool_call_turn('{"path":"b.py"}')]
    for turn in turns:
        turn[-1].usage = {"prompt_tokens": 60}
    provider, registry = FakeProvider([*turns, _text_turn()]), Registry()
    panel, conv = _panel(qtbot, provider, registry, settings={"ai.task_tokens": 100})
    call = ToolCall("plan", "create_plan", '{"steps":[{"title":"Step"}]}')
    conv.messages.append(Message(role="assistant", tool_calls=[call]))
    await panel._handle_plan_creation(call, "")
    plan = panel._current_plan
    panel._execute_plan(plan)
    if stop:
        with pytest.raises(asyncio.CancelledError):
            await panel._stream_task
    else:
        await panel._stream_task
    assert plan.status == PlanStatus.PAUSED
    assert panel._plan_resume.allowance.used == 60
    await panel._run_plan_execution(plan)
    assert plan.status == PlanStatus.PAUSED and "input tokens" in plan.steps[0].result
    assert len(registry.executed) == 1 and len(provider._turns) == 1
    assert panel._plan_resume.allowance.used == 0
    assert panel._plan_resume.allowance.attempts == 1
    await panel._run_plan_execution(plan)
    assert plan.status == PlanStatus.COMPLETED and len(registry.executed) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("delete_current", [False, True])
async def test_delete_different_chat_during_selection_keeps_requested_load(
    qtbot, db, monkeypatch, delete_current
):
    import asyncio
    from PyQt6.QtWidgets import QMessageBox
    from polyglot_ai.ui.panels import chat_conversation_list as actions

    panel, _ = _panel(qtbot, _Scripted([]), _Registry())
    panel._db = db
    a, b, c = [await db.create_conversation(title, "fake:m") for title in "ABC"]
    await db.insert_message(b, "user", content="B")
    await panel.populate_conversations()
    await panel._load_conversation(a)
    read = db.get_messages
    victim = a if delete_current else c
    monkeypatch.setattr(QMessageBox, "exec", lambda *a: QMessageBox.StandardButton.Yes)

    async def race(cid):
        rows = await read(cid)
        actions.delete(panel, panel._conv_list.item(actions._row_for(panel, victim)), victim)
        while panel._deleting_chats:
            await asyncio.sleep(0.001)
        return rows

    monkeypatch.setattr(db, "get_messages", race)
    await asyncio.wait_for(panel._load_conversation(b), 5)
    assert panel._current_conversation.id == b
    assert panel._current_conversation.messages[0].content == "B"
    assert victim not in [c["id"] for c in await db.list_conversations()]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "switch", "status", "saving"])
async def test_correction_before_plan_delivery_prevents_execution(qtbot, action, monkeypatch):
    from tests.core.test_plan_executor import FakeRegistry, _tool_call_turn, _text_turn
    from polyglot_ai.core.ai.plan_models import PlanStatus
    from polyglot_ai.ui.panels.plan_panel import PlanPanel

    def send():
        if action == "switch":
            panel._get_selected_model = lambda: ("other:m", "Other")
        panel._input.setPlainText(
            "Any updates?" if action == "status" else "Cancel this plan. Do not write a.py"
        )
        panel._on_send()

    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            self.requests.append(kwargs)
            if len(self.requests) == 1:
                if action != "saving":
                    send()
                chunks = _tool_call_turn('{"steps":[{"title":"Write a.py"}]}', "plan")
                chunks[0].tool_calls[0]["function"]["name"] = "create_plan"
            elif len(self.requests) == 2:
                chunks = _tool_call_turn('{"path":"a.py"}')
            else:
                chunks = _text_turn()
            for chunk in chunks:
                yield chunk

    provider, registry = Provider([]), FakeRegistry()
    panel, conv = _panel(qtbot, provider, registry)
    panel._plan_panel = PlanPanel(panel)
    if action == "saving":

        async def save():
            if panel._current_plan:
                send()

        monkeypatch.setattr(panel, "_persist_conversation", save)
    await panel._stream_response()
    plan = panel._current_plan
    assert conv.messages[-1].role == "tool" and conv.messages[-1].tool_call_id == "plan"
    if action == "status":
        assert plan.status == PlanStatus.DRAFT
        await panel._run_plan_execution(plan)
        assert plan.status == PlanStatus.COMPLETED and len(registry.executed) == 1
    else:
        assert plan.status == PlanStatus.CANCELLED
        assert panel._plan_panel._execute_btn.isHidden()
        assert panel._plan_resume is None
        assert "Do not write" in panel._input.toPlainText()
        await panel._run_plan_execution(plan)
        assert not registry.executed and len(provider.requests) == 1


@pytest.mark.asyncio
async def test_plan_resumes_completed_work_once_without_replaying_tools(qtbot):
    from tests.core.test_plan_executor import FakeRegistry, _tool_call_turn, _text_turn
    from polyglot_ai.core.ai.models import ToolCall
    from polyglot_ai.core.ai.plan_models import PlanStatus

    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            self.requests.append(kwargs)
            n = len(self.requests)
            if n == 1:
                chunks = _tool_call_turn('{"path":"one.py"}', "first")
            elif n == 2:
                chunks = _text_turn("Choose unique filename foo642.py")
            elif n in (3, 4):
                panel._task_strip.toggle()
                chunks = _tool_call_turn('{"path":"unfinished.py"}', "pending")
            else:
                chunks = _text_turn("Done.")
            for chunk in chunks:
                yield chunk

    provider, registry = Provider([]), FakeRegistry()
    panel, conv = _panel(qtbot, provider, registry)
    call = ToolCall(
        "plan",
        "create_plan",
        '{"steps":[{"title":"Choose filename"},{"title":"Use chosen filename"}]}',
    )
    conv.messages.append(Message(role="assistant", tool_calls=[call]))
    await panel._handle_plan_creation(call, "")
    plan = panel._current_plan
    for _ in range(2):
        await panel._run_plan_execution(plan)
        assert plan.status == PlanStatus.PAUSED and plan.completed_count == 1
    await panel._run_plan_execution(plan)
    assert plan.status == PlanStatus.COMPLETED and len(registry.executed) == 1
    for request in provider.requests[2:]:
        messages = request["messages"]
        assert str(messages).count("foo642.py") == 1
        assert str(messages).count("Build the importer") == 1
        assert "unfinished.py" not in str(messages)
        assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == ["plan", "first"]
    assert not panel._plan_resume.completed
    assert "foo642.py" not in str(conv.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["followup", "continue", "correction"])
async def test_plan_after_read_stops_batch_and_preserves_request(qtbot, route):
    from polyglot_ai.core.ai.plan_models import PlanStatus
    from polyglot_ai.ui.panels.plan_panel import PlanPanel

    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            self.requests.append(kwargs)
            if len(self.requests) == 1:
                yield _tool_call(1, "a.py")
                return
            if route == "correction":
                panel._input.setPlainText("Cancel this plan")
                panel._on_send()
            chunk = _tool_call(2, "should-not-run.py")
            chunk.tool_calls.append(
                {
                    "index": 1,
                    "id": "plan",
                    "function": {
                        "name": "create_plan",
                        "arguments": '{"steps":[{"title":"Build"}]}',
                    },
                }
            )
            yield chunk

    provider, registry = Provider([]), _Registry()
    panel, conv = _panel(
        qtbot,
        provider,
        registry,
        agent=route == "continue",
        settings={"ai.max_tool_rounds_total": 1 if route == "continue" else 10},
    )
    panel._plan_mode = route != "continue"
    panel._plan_panel = PlanPanel(panel)
    await panel._stream_response()
    if route == "continue":
        panel._paused_run.button.click()
        await panel._stream_task
    assert registry.ran == ["a.py"]
    assert len(provider.requests) == 2
    assert panel._current_plan.original_request == "Build the importer"
    assert {m.tool_call_id for m in conv.messages[-2:]} == {"call_2", "plan"}
    cancelled = route == "correction"
    assert panel._current_plan.status == (PlanStatus.CANCELLED if cancelled else PlanStatus.DRAFT)
    assert panel._plan_panel._execute_btn.isHidden() == cancelled


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "steps", [[], [{}], [{"title": " "}], [{"title": "Build", "files_affected": [1]}]]
)
async def test_invalid_draft_never_publishes_execute_controls(qtbot, steps):
    from polyglot_ai.core.ai.models import ToolCall

    panel, conv = _panel(qtbot, _Scripted([]), _Registry())
    call = ToolCall("plan", "create_plan", json.dumps({"steps": steps}))
    conv.messages.append(Message(role="assistant", tool_calls=[call]))
    await panel._handle_plan_creation(call, "")
    assert panel._current_plan is None and panel._plan_resume is None
    assert any("Failed to parse plan" in text for text in _shown(panel))


@pytest.mark.asyncio
@pytest.mark.parametrize("agent,read_first", [(False, False), (True, True), (False, True)])
async def test_preplan_aws_arguments_survive_followup_and_reload(
    qtbot, db, monkeypatch, agent, read_first
):
    from polyglot_ai.core import panel_state
    from tests.core.test_plan_executor import FakeRegistry, _tool_call_turn, _text_turn

    monkeypatch.setattr(panel_state, "get_aws_context", lambda: ("dev", "eu-west-1"))

    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            self.requests.append(kwargs)
            n = len(self.requests) - int(read_first)
            if n == 0:
                yield _tool_call(1, "readme")
                return
            if n == 1:
                chunks = _tool_call_turn('{"command":"lambda list-functions"}', "aws")
                chunks[0].tool_calls[0]["function"]["name"] = "aws_cli"
            elif n == 2:
                chunks = _tool_call_turn('{"steps":[{"title":"Build"}]}', "plan")
                chunks[0].tool_calls[0]["function"]["name"] = "create_plan"
            else:
                chunks = _text_turn()
            for chunk in chunks:
                yield chunk

    reg, provider = FakeRegistry(), Provider([])
    reg.needs_approval = lambda *a: False
    panel, conv = _panel(qtbot, provider, reg, agent=agent)
    panel._db = db
    panel._plan_mode = not agent and read_first
    await panel._stream_response()
    monkeypatch.setattr(panel_state, "get_aws_context", lambda: ("other", "us-east-1"))
    await panel._run_plan_execution(panel._current_plan)
    await panel._load_conversation(conv.id)
    for messages in (
        provider.requests[-1]["messages"],
        panel._current_conversation.get_api_messages(),
    ):
        (call,) = [c for msg in messages for c in msg.get("tool_calls", []) if c["id"] == "aws"]
        assert ("aws_cli", call["function"]["arguments"]) in reg.executed
        assert json.loads(call["function"]["arguments"]) == {
            "command": "lambda list-functions",
            "profile": "dev",
            "region": "eu-west-1",
        }


@pytest.mark.asyncio
async def test_plan_cards_follow_nested_pause_and_cannot_reopen_completed_step(qtbot):
    from PyQt6.QtWidgets import QPushButton
    from polyglot_ai.core.ai.plan_models import PlanStepStatus, PlanStatus
    from polyglot_ai.core.ai.plan_parser import parse_plan_from_tool_call
    from polyglot_ai.core.bridge import EventBus
    from polyglot_ai.startup.ui_wiring import wire_plan_events
    from polyglot_ai.ui.panels.plan_panel import PlanPanel
    from tests.core.test_plan_executor import (
        FakeProvider,
        FakeRegistry,
        _executor,
        _text_turn,
        _tool_call_turn,
    )

    panel = PlanPanel()
    qtbot.addWidget(panel)
    bus = EventBus()
    wire_plan_events(bus, panel)
    plan = parse_plan_from_tool_call('{"steps":[{"title":"Write"},{"title":"Check"}]}')
    panel.set_plan(plan)
    first, second = panel._step_cards
    approve = next(b for b in first.findChildren(QPushButton) if b.text() == "Approve")
    nested = _tool_call_turn('{"steps":[{"title":"Replacement"}]}', "plan")
    nested[0].tool_calls[0]["function"]["name"] = "create_plan"
    provider = FakeProvider(
        [_tool_call_turn('{"path":"a.py"}'), _text_turn("Written"), nested, _text_turn("Checked")]
    )
    registry = FakeRegistry()
    executor = _executor(provider, registry, bus)
    panel._approve_btn.click()
    await executor.execute(plan)
    assert plan.status == PlanStatus.PAUSED and "paused" in panel._stats.text()
    assert first._result.text() == "Written"
    assert second._result.text() == plan.steps[1].result and "another plan" in second._result.text()
    assert not second._result.isHidden() and not second._retry.isHidden()
    assert not approve.isEnabled() and approve.isHidden()
    approve.click()
    first.approve_clicked.emit(0)
    first.skip_clicked.emit(0)
    first.retry_clicked.emit(0)
    assert plan.steps[0].status == PlanStepStatus.COMPLETED
    requests = []
    panel._on_execute = requests.append
    second._retry.click()
    assert requests == [plan]
    await executor.execute(plan)
    assert len(registry.executed) == 1 and plan.status == PlanStatus.COMPLETED
    assert second._retry.isHidden() and second._result.text() == "Checked"
    panel._execute_btn.click()
    assert requests == [plan]


@pytest.mark.asyncio
@pytest.mark.parametrize("skip_all", [True, False])
async def test_skip_final_step_distinguishes_partial_execution(qtbot, skip_all):
    from polyglot_ai.core.ai.plan_models import PlanStatus
    from polyglot_ai.core.ai.models import ToolCall
    from polyglot_ai.ui.panels.plan_panel import PlanPanel
    from tests.core.test_plan_executor import FakeRegistry

    provider = _Scripted(["Done."])
    panel, conv = _panel(qtbot, provider, FakeRegistry())
    controls = panel._plan_panel = PlanPanel(panel)
    call = ToolCall("plan", "create_plan", '{"steps":[{"title":"One"},{"title":"Two"}]}')
    conv.messages.append(Message(role="assistant", tool_calls=[call]))
    await panel._handle_plan_creation(call, "")
    plan = panel._current_plan
    controls._step_cards[0]._skip.click()
    if skip_all:
        controls._step_cards[1]._skip.click()
        assert plan.status == PlanStatus.SKIPPED
        assert controls._execute_btn.isHidden() and controls._approve_btn.isHidden()
        assert "All steps skipped" in controls._stats.text()
        assert any("All steps skipped" in text for text in _shown(panel))
        assert panel._plan_resume is None
    await panel._run_plan_execution(plan)
    assert len(provider.requests) == (0 if skip_all else 1)
    assert plan.status == (PlanStatus.SKIPPED if skip_all else PlanStatus.COMPLETED)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["new", "history", "registry", "project", "revision"])
async def test_plan_controls_belong_to_the_active_chat(qtbot, db, tmp_path, monkeypatch, action):
    from polyglot_ai.core.ai.models import ToolCall
    from polyglot_ai.core.ai.plan_models import PlanStatus, PlanStepStatus
    from polyglot_ai.ui.panels.plan_panel import PlanPanel

    panel, conv = _panel(qtbot, _Scripted([]), _Registry())
    panel._db = db
    controls = panel._plan_panel = PlanPanel(panel)
    call = ToolCall("plan", "create_plan", '{"steps":[{"title":"Old draft"}]}')
    conv.messages.append(Message(role="assistant", tool_calls=[call]))
    await panel._handle_plan_creation(call, "")
    plan = panel._current_plan
    card = controls._step_cards[0]
    if action == "new":
        panel._new_conversation()
    elif action == "history":
        other = await db.create_conversation("Other", "fake:m")
        await panel._load_conversation(other)
    elif action == "registry":
        from polyglot_ai.core.ai.tools import ToolRegistry

        panel.set_tools([], ToolRegistry())
    elif action == "project":
        panel._get_project_root = lambda: tmp_path / "other"
        card.skip_clicked.emit(0)
        monkeypatch.setattr(panel, "refresh_project_files", lambda: None)
        panel.set_context_builder(None)
    else:
        monkeypatch.setattr(panel, "_start_stream_task", lambda: None)
        panel._revise_transcript(conv.messages[:1])
    assert controls._plan is None and panel._plan_resume is None
    assert not controls._step_cards and controls._execute_btn.isHidden()
    assert not controls._welcome.isHidden()
    card.skip_clicked.emit(0)
    card.approve_clicked.emit(0)
    controls._on_approve_all()
    controls._on_execute_clicked()
    assert plan.status == PlanStatus.DRAFT and plan.steps[0].status == PlanStepStatus.PENDING
    assert not panel._stream_task


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["regenerate", "edit"])
@pytest.mark.parametrize("fallback_active", [True, False])
async def test_revised_screenshot_preserves_both_verified_locations(
    qtbot, db, tmp_path, monkeypatch, action, fallback_active
):
    from PyQt6.QtGui import QPixmap
    from PyQt6.QtWidgets import QInputDialog
    from polyglot_ai.ui.panels import chat_attachments

    monkeypatch.setattr(chat_attachments, "ATTACH_DIR", tmp_path)
    panel, conv = _panel(qtbot, _Scripted(["Revised"]), _Registry())
    panel._db = db
    panel._provider_manager.has_providers = True
    primary, original = tmp_path / "copy.png", tmp_path / "original.png"
    pixmap = QPixmap(5, 5)
    pixmap.fill()
    assert pixmap.save(str(original))
    raw = original.read_bytes()
    primary.write_bytes(raw)
    import hashlib

    cid = await db.create_conversation("Original", "fake:m")
    mid = await db.insert_message(cid, "user", content="Look")
    await db.insert_attachment(
        mid,
        "original.png",
        "image/png",
        str(primary),
        len(raw),
        hashlib.sha256(raw).hexdigest(),
        str(original),
    )
    await db.insert_message(cid, "assistant", content="First reply")
    if fallback_active:
        primary.unlink()
    await panel._load_conversation(cid)
    user = panel._current_conversation.messages[0]
    if action == "regenerate":
        panel._regenerate_last()
    else:
        monkeypatch.setattr(QInputDialog, "getMultiLineText", lambda *args: ("Look again", True))
        widget = next(
            w for w in panel.findChildren(ChatMessage) if getattr(w, "edit_source", None) is user
        )
        widget._on_edit()
    await panel._stream_task
    revised = panel._current_conversation.id
    assert revised and revised != cid
    used, other = (original, primary) if fallback_active else (primary, original)
    used.unlink()
    other.write_bytes(raw)
    await panel._load_conversation(revised)
    msg = panel._current_conversation.messages[0]
    assert msg.attachments[0].path == str(other) and msg.attachments[0].image_data == raw
    other.write_bytes(b"x" * len(raw))
    assert not panel._verify_saved_images([msg])
    assert (await db.get_messages(cid))[0]["content"] == "Look"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action", ["answer", "cancel", "blank", "switch", "mode", "new", "scheduled_switch"]
)
async def test_plan_answer_only_resumes_the_owned_question(qtbot, monkeypatch, action):
    from PyQt6.QtWidgets import QInputDialog
    from polyglot_ai.core.ai.models import ToolCall
    from polyglot_ai.core.ai.plan_models import PlanStatus
    from polyglot_ai.ui.panels.plan_panel import PlanPanel
    from tests.core.test_plan_executor import FakeRegistry

    question = "STATUS: needs_input Which configuration should I use?"
    provider = _Scripted(["Chose path 456.", question, "Applied.", "Checked."])
    panel, conv = _panel(qtbot, provider, FakeRegistry())
    controls = panel._plan_panel = PlanPanel(panel)
    call = ToolCall(
        "p",
        "create_plan",
        '{"steps":[{"title":"Choose path"},{"title":"Apply"},{"title":"Check"}]}',
    )
    conv.messages.append(Message(role="assistant", tool_calls=[call]))
    await panel._handle_plan_creation(call, "")
    plan = panel._current_plan
    await panel._run_plan_execution(plan)
    assert plan.status == PlanStatus.PAUSED and plan.completed_count == 1
    assert controls._execute_btn.text() == "Answer…"
    assert "needs your answer" in controls._stats.text()
    assert controls._step_cards[1]._result.text() == question
    assert controls._step_cards[1]._retry.isHidden()
    await panel._run_plan_execution(plan)
    assert len(provider.requests) == 2

    def switch():
        panel._get_selected_model = lambda: ("other:m", "Other")

    def respond(*args):
        if action == "switch":
            switch()
        elif action == "new":
            panel._new_conversation()
        elif action == "mode":
            panel.set_agent_mode(False, save=False)
        return ("  " if action == "blank" else "Use config-123", action != "cancel")

    monkeypatch.setattr(QInputDialog, "getMultiLineText", respond)
    controls._execute_btn.click()
    if action == "scheduled_switch":
        switch()
    if panel._stream_task:
        await panel._stream_task
    if action == "answer":
        assert len(provider.requests) == 4 and plan.status == PlanStatus.COMPLETED
        assert str(provider.requests[2]).count("Chose path 456.") == 1
        assert "Use config-123" in provider.requests[2][-1]["content"]
        assert "Execute step 2" in provider.requests[2][-1]["content"]
        assert "Execute step 3" in provider.requests[3][-1]["content"]
        assert "Use config-123" not in str(conv.messages)
    else:
        assert len(provider.requests) == 2 and plan.waiting_step is plan.steps[1]


@pytest.mark.asyncio
async def test_plan_answer_interrupted_before_reply_restores_answer_button(qtbot, monkeypatch):
    from PyQt6.QtWidgets import QInputDialog
    from polyglot_ai.core.ai.models import ToolCall
    from polyglot_ai.core.ai.plan_models import PlanStatus
    from polyglot_ai.ui.panels.plan_panel import PlanPanel
    from tests.core.test_plan_executor import FakeRegistry

    class InterruptedProvider(_Scripted):
        async def stream_chat(self, **kwargs):
            if "config-old" in str(kwargs["messages"]):
                plan.interrupt()
                yield StreamChunk(delta_content="Partial")
                return
            async for chunk in super().stream_chat(**kwargs):
                yield chunk

    question = "Which configuration should I use?\n- A\n- B"
    provider = InterruptedProvider([question, "Applied."])
    panel, conv = _panel(qtbot, provider, FakeRegistry())
    controls = panel._plan_panel = PlanPanel(panel)
    call = ToolCall("p", "create_plan", '{"steps":[{"title":"Configure"}]}')
    conv.messages.append(Message(role="assistant", tool_calls=[call]))
    await panel._handle_plan_creation(call, "")
    plan = panel._current_plan
    await panel._run_plan_execution(plan)
    answers = iter(["config-old", "config-new"])
    monkeypatch.setattr(QInputDialog, "getMultiLineText", lambda *args: (next(answers), True))
    for _ in range(2):
        assert controls._execute_btn.text() == "Answer…"
        assert controls._step_cards[0]._result.text() == question
        assert plan.status == PlanStatus.PAUSED and not plan.completed_count
        controls._execute_btn.click()
        await panel._stream_task
    assert plan.status == PlanStatus.COMPLETED
    assert "config-new" in provider.requests[-1][-1]["content"]
    assert "config-old" not in str(provider.requests[-1])


@pytest.mark.asyncio
@pytest.mark.parametrize("followup", [True, False])
async def test_restarted_reply_replaces_incomplete_chat_content(qtbot, followup):
    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            if followup and not self.requests:
                self.requests.append(kwargs["messages"])
                yield _tool_call(1, "a.py")
                return
            if not self.script:
                yield StreamChunk(delta_content="Completed.", finish_reason="stop")
                return
            self.script.clear()
            yield StreamChunk(delta_content="obsolete attempt", delta_reasoning="obsolete")
            yield StreamChunk(restart_reply=True)
            yield StreamChunk(delta_content="Final response.", finish_reason="stop")

    panel, conversation = _panel(qtbot, Provider(["retry"]), _Registry())
    await panel._stream_response()
    assert "obsolete" not in str(conversation.messages)
    assert "obsolete" not in str(_shown(panel))
    assert "Final response." in _shown(panel)


def test_required_check_is_visible_before_approval_as_plain_text(qtbot):
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QLabel
    from polyglot_ai.core.ai.plan_models import PlanStep
    from polyglot_ai.ui.widgets.plan_step_card import PlanStepCard

    command = 'pytest -k "a<b"'
    card = PlanStepCard(PlanStep(0, "Verify", "", verification=command))
    qtbot.addWidget(card)
    card.show()
    label = next(label for label in card.findChildren(QLabel) if command in label.text())
    assert label.isVisible() and label.textFormat() == Qt.TextFormat.PlainText


@pytest.mark.asyncio
@pytest.mark.parametrize("followup", [False, True])
@pytest.mark.parametrize(
    "decision",
    [
        "Approval is required before I can proceed.",
        "I need you to grant permission before I can continue.",
        'DECISION: {"permission_required":true,"question":"Use staging?"}',
        'Decision: {"permission_required":true}',
        '**DECISION:** {"permission_required":true}',
        '1. **Decision:** {"permission_required":true,"question":"Confirm staging access."}',
        '2) Decision: {"permission_required":true,"question":"May I use staging?"}',
        'DECISION: {"permission_required":false,"question":"May I deploy?"}',
        "I need you to grant me permission before I can continue.",
    ],
)
async def test_pending_approval_drops_tool_batch_and_completion_retry(qtbot, followup, decision):
    from polyglot_ai.ui.panels.chat_review_loop import ReviewLoop

    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            self.requests.append(kwargs["messages"])
            if followup and len(self.requests) == 1:
                yield _tool_call(1, "initial.py")
                return
            if len(self.requests) > 1 + int(followup):
                yield StreamChunk(delta_content="unexpected", finish_reason="stop")
                return
            yield StreamChunk(delta_content=decision + "\nSTATUS: completed")
            yield _tool_call(2, "blocked.py")

    provider = Provider([])
    registry = _Registry()
    panel, conversation = _panel(qtbot, provider, registry)
    await panel._stream_response()
    assert registry.ran == (["initial.py"] if followup else [])
    assert not conversation.messages[-1].tool_calls
    assert len(provider.requests) == 1 + int(followup)
    assert ReviewLoop._completion(conversation.messages)[0] == "needs_input"


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["valid", "invalid", "tools", "text"])
async def test_invalid_verification_gets_one_draft_only_repair(qtbot, reply):
    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            self.requests.append(kwargs)
            chunk = _tool_call(len(self.requests), "never.py")
            if len(self.requests) == 2 and reply == "text":
                yield StreamChunk(delta_content="No draft.", finish_reason="stop")
                return
            if len(self.requests) == 1 or reply != "tools":
                verification = (
                    "pytest -q"
                    if len(self.requests) == 2 and reply == "valid"
                    else "look at the page"
                )
                chunk.tool_calls.append(
                    {
                        "index": 1,
                        "id": f"draft{len(self.requests)}",
                        "function": {
                            "name": "create_plan",
                            "arguments": json.dumps(
                                {"steps": [{"title": "Verify", "verification": verification}]}
                            ),
                        },
                    }
                )
            yield chunk

    provider, registry = Provider([]), _Registry()
    panel, conv = _panel(qtbot, provider, registry, agent=False)
    panel._plan_mode = True
    applied = []

    async def apply(text):
        applied.append(text)

    panel._auto_apply = apply
    await panel._stream_response()
    assert len(provider.requests) == 2
    assert not registry.ran and not applied
    assert any(
        m.tool_call_id == "draft1" and "recognized verification" in m.content for m in conv.messages
    )
    assert bool(panel._current_plan) == (reply == "valid")


@pytest.mark.asyncio
@pytest.mark.parametrize("turn", [1, 2])
async def test_reported_ui_copy_does_not_drop_agent_calls(qtbot, turn):
    class Provider(_Scripted):
        async def stream_chat(self, **kwargs):
            self.requests.append(kwargs)
            n = len(self.requests)
            if n > turn:
                yield StreamChunk(delta_content="STATUS: completed", finish_reason="stop")
                return
            chunk = _tool_call(n, f"file{n}.py")
            if n == turn:
                chunk.delta_content = (
                    'It shows "Please provide your email" when empty.\nSTATUS: completed'
                )
            yield chunk

    provider, registry = Provider([]), _Registry()
    panel, _ = _panel(qtbot, provider, registry)
    await panel._stream_response()
    assert registry.ran == [f"file{n}.py" for n in range(1, turn + 1)]
