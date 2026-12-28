import asyncio
from unittest.mock import AsyncMock

import pytest

from polyglot_ai.core.ai.models import StreamChunk
from polyglot_ai.core.ai.stream_guard import guarded
from polyglot_ai.core.ai.task_run import TaskLimit, TaskRun


def test_task_time_pauses_and_warns_once():
    now = [0]
    notices = []
    run = TaskRun(lambda k: 1 if k.endswith("minutes") else 0, notices.append, clock=lambda: now[0])
    now[0] = 49
    run.check()
    run.pause(True)
    now[0] += 100
    run.check()
    assert run.elapsed == 49 and len(notices) == 1
    run.pause(False)
    now[0] += 11
    with pytest.raises(TaskLimit):
        run.check()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,partial,expected",
    [
        ("network", False, 2),
        ("timeout", False, 2),
        ("overloaded", False, 2),
        ("network", True, 1),
        ("auth", False, 1),
        ("billing", False, 1),
    ],
)
async def test_bounded_recovery_does_not_replay_content(monkeypatch, kind, partial, expected):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    class Client:
        calls = 0

        async def stream_chat(self):
            self.calls += 1
            if partial:
                yield StreamChunk(delta_content="Started")
            yield StreamChunk(finish_reason="error", error_kind=kind)

    client = Client()
    run = TaskRun(lambda key: int(key.endswith("retries")), lambda _: None)
    guard = AsyncMock()
    replies = [c async for c in run.stream(client, guard)]
    assert replies[-1].finish_reason == "error"
    assert client.calls == guard.await_count == expected
    assert sleep.await_count == run.attempts == expected - 1


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [0, 1])
async def test_guard_and_task_share_recovery_allowance(monkeypatch, allowed):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    class Client:
        calls = 0
        display_name = "Fake"

        @guarded
        async def stream_chat(self):
            self.calls += 1
            yield StreamChunk(delta_reasoning="Thinking")
            yield StreamChunk(finish_reason="error", error_kind="network")

    client = Client()
    run = TaskRun(lambda key: allowed if key.endswith("retries") else 0, lambda _: None)
    replies = [c async for c in run.stream(client, AsyncMock())]
    assert client.calls == 1 + allowed
    assert replies[-1].finish_reason == "error"


@pytest.mark.asyncio
async def test_pause_blocks_next_request_and_cumulative_usage_counted_once():
    class Client:
        async def stream_chat(self):
            for tokens in (9, 10, 10):
                yield StreamChunk(usage={"prompt_tokens": tokens})

    run = TaskRun(lambda k: 10 if k.endswith("tokens") else 0, lambda _: None)
    guard = AsyncMock()
    run.pause(True)

    async def collect():
        return [c async for c in run.stream(Client(), guard)]

    task = asyncio.create_task(collect())
    await asyncio.sleep(0)
    assert not task.done() and not guard.called
    run.pause(False)
    await task
    assert run.used == 10
    with pytest.raises(TaskLimit):
        await collect()


def test_user_approval_and_pause_do_not_double_charge_idle_time():
    now = [0]
    run = TaskRun(lambda _: 0, lambda _: None, clock=lambda: now[0])
    now[0] = 3
    run.waiting(True)
    now[0] = 5
    run.pause(True)
    now[0] = 10
    run.waiting(False)
    now[0] = 15
    run.pause(False)
    assert run.elapsed == 3


@pytest.mark.parametrize(
    "kind,title",
    [
        ("progress", "no progress detected"),
        ("rounds", "tool round limit reached"),
        ("repeat", "repeated tool calls"),
        ("budget", "task limit reached"),
    ],
)
def test_technical_pause_survives_reload(kind, title):
    from polyglot_ai.core.review.loop import LoopState, Stop, stop_title, LoopConfig

    state = LoopState(config=LoopConfig(), task="Build")
    state.pause_kind = kind
    state.finish(Stop.STOPPED, "A technical pause.")
    saved = LoopState.from_json(state.to_json())
    assert title in stop_title(saved, Stop.STOPPED)
    assert not saved.waiting_for_user


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True])
async def test_pause_during_validation_revalidates_before_request(monkeypatch, retry):
    sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    run = TaskRun(lambda key: int(key.endswith("retries")), lambda _: None)
    paused = asyncio.Event()
    calls = []

    async def guard():
        calls.append("guard")
        if calls.count("guard") == 1 + int(retry):
            run.pause(True)
            paused.set()

    class Client:
        async def stream_chat(self):
            calls.append("send")
            if retry and calls.count("send") == 1:
                yield StreamChunk(finish_reason="error", error_kind="network")
            else:
                yield StreamChunk(delta_content="ok", finish_reason="stop")

    async def collect():
        return [c async for c in run.stream(Client(), guard)]

    task = asyncio.create_task(collect())
    await asyncio.wait_for(paused.wait(), 2)
    await sleep(0)
    assert calls[-1] == "guard" and not task.done()
    run.pause(False)
    assert (await asyncio.wait_for(task, 2))[-1].delta_content == "ok"
    assert calls[-3:] == ["guard", "guard", "send"]


@pytest.mark.asyncio
@pytest.mark.parametrize("budget,reported", [(10, None), (1000, None), (1000, 7)])
async def test_guarded_partial_tool_accounted_before_retry(monkeypatch, budget, reported):
    from polyglot_ai.core.ai.context_budget import estimate

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    messages = [{"role": "user", "content": "x" * 300}]
    cost = reported or estimate(messages) + 2 * estimate("")
    run = TaskRun(
        lambda key: budget if key.endswith("tokens") else int(key.endswith("retries")),
        lambda _: None,
    )

    class Client:
        calls = 0
        display_name = "Fake"

        @guarded
        async def stream_chat(self, messages):
            self.calls += 1
            if self.calls == 1:
                yield StreamChunk(
                    tool_calls=[{"index": 0, "function": {"name": "file_read", "arguments": "{"}}]
                )
                yield StreamChunk(
                    finish_reason="error",
                    error_kind="network",
                    usage={"prompt_tokens": reported} if reported else None,
                )
            else:
                yield StreamChunk(
                    delta_content="OK", finish_reason="stop", usage={"prompt_tokens": 5}
                )

    client = Client()
    chunks = []

    async def collect():
        async for chunk in run.stream(client, AsyncMock(), messages=messages):
            chunks.append(chunk)

    if cost >= budget:
        with pytest.raises(TaskLimit):
            await collect()
        assert client.calls == 1 and run.attempts == 0 and run.used == cost
    else:
        await collect()
        assert client.calls == 2 and run.attempts == 1 and run.used == cost + 5
    assert not any(c.tool_calls for c in chunks)


@pytest.mark.asyncio
@pytest.mark.parametrize("inside_guard", [False, True])
async def test_every_dispatch_refreshes_only_after_validation(monkeypatch, inside_guard):
    events = []
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    class Client:
        display_name = "Fake"

        async def stream_chat(self, *, messages):
            events.append(messages)
            if messages == "old":
                if inside_guard:
                    yield StreamChunk(delta_reasoning="Thinking")
                yield StreamChunk(finish_reason="error", error_kind="network")
            else:
                yield StreamChunk(finish_reason="stop")

    if inside_guard:
        Client.stream_chat = guarded(Client.stream_chat)

    async def validate():
        events.append("validate")

    def refresh():
        events.append("refresh")
        return {"messages": "new"} if "old" in events else None

    run = TaskRun(lambda k: int(k.endswith("retries")), lambda _: None)
    replies = [c async for c in run.stream(Client(), validate, refresh=refresh, messages="old")]
    assert replies[-1].finish_reason == "stop"
    assert events == ["validate", "refresh", "old", "validate", "refresh", "new"]
    assert run.attempts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["Builder", "Review", "Security", "Audit", "Commit draft"])
@pytest.mark.parametrize("reported", [True, False])
async def test_discarded_attempt_has_separate_usage(monkeypatch, role, reported):
    from polyglot_ai.core.review.loop import LoopConfig, LoopState

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    state = LoopState(config=LoopConfig(), task="Build", builder_id="b", reviewer_id="r")
    run = TaskRun(lambda k: 10000 if k.endswith("tokens") else 1, lambda _: None, state=state)
    run.role = role

    class Provider:
        display_name = "Fake"
        calls = 0

        @guarded
        async def stream_chat(self):
            self.calls += 1
            if self.calls == 1:
                yield StreamChunk(
                    delta_reasoning="Thinking", usage={"prompt_tokens": 40} if reported else None
                )
                yield StreamChunk(
                    finish_reason="error",
                    error_kind="network",
                    usage={"prompt_tokens": 43, "completion_tokens": 4, "cached_tokens": 7}
                    if reported
                    else None,
                )
            else:
                yield StreamChunk(delta_content="done", finish_reason="stop")
                if not reported:
                    yield StreamChunk(usage={"prompt_tokens": 5})

    chunks = [c async for c in run.stream(Provider(), AsyncMock())]
    saved = LoopState.from_json(state.to_json())
    row, replacement = saved.usage
    assert replacement["in"] == (0 if reported else 5)
    assert row["model"] == ("b" if role in ("Builder", "Commit draft") else "r")
    assert row["request"] and saved.recoveries == 1
    if reported:
        assert (row["in"], row["out"], row["cached"]) == (43, 4, 7)
        assert not any(c.usage for c in chunks)
        assert run.used >= 43
    else:
        assert row["in"] == row["out"] == 0 and "cached" not in row
        assert chunks[-1].usage["prompt_tokens"] == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed", "cancelled", "exception"])
async def test_task_records_terminal_attempt_even_without_completed_reply(outcome):
    from polyglot_ai.core.review.loop import LoopConfig, LoopState

    state = LoopState(config=LoopConfig(), task="Review", reviewer_id="reviewer")
    run = TaskRun(lambda _: 0, lambda _: None, state=state)
    run.role = "Review"

    class Client:
        async def stream_chat(self):
            yield StreamChunk(usage={"prompt_tokens": 8, "cached_tokens": 6})
            yield StreamChunk(usage={"prompt_tokens": 9, "completion_tokens": 2})
            if outcome == "cancelled":
                raise asyncio.CancelledError
            if outcome == "exception":
                raise ConnectionError
            yield StreamChunk(finish_reason="error", error_kind="network")

    async def collect():
        return [c async for c in run.stream(Client(), AsyncMock())]

    if outcome == "failed":
        assert (await collect())[-1].finish_reason == "error"
    else:
        with pytest.raises(asyncio.CancelledError if outcome == "cancelled" else ConnectionError):
            await collect()
    (row,) = LoopState.from_json(state.to_json()).usage
    assert row["model"] == "reviewer" and row["in"] == state.task_input == 9
    assert (row["out"], row["cached"]) == (2, 6)


def test_cancelled_batch_only_fills_missing_results_even_with_reused_ids():
    from polyglot_ai.core.ai import tool_results
    from polyglot_ai.core.ai.models import Conversation, Message, ToolCall

    conv = Conversation()
    calls = [ToolCall(id=i, function_name="file_read", arguments="{}") for i in "abc"]
    conv.messages.append(Message(role="tool", tool_call_id="b", content="older result"))
    with pytest.raises(asyncio.CancelledError), tool_results.tool_batch(conv, calls):
        conv.messages.append(Message(role="tool", tool_call_id="a", content="done"))
        raise asyncio.CancelledError
    assert [m.tool_call_id for m in conv.messages] == ["b", "a", "b", "c"]
    assert conv.messages[1].content == "done"
    assert all(tool_results.failed(m.content) for m in conv.messages[2:])


def test_repair_interrupted_history_is_idempotent_and_batch_local():
    from polyglot_ai.core.ai import tool_results
    from polyglot_ai.core.ai.models import Message, ToolCall

    calls = [ToolCall(id=i, function_name="file_read", arguments="{}") for i in "ab"]
    messages = [
        Message(role="assistant", tool_calls=calls),
        Message(role="tool", tool_call_id="a", content="done"),
        Message(role="user", content="Continue"),
        Message(role="assistant", tool_calls=calls),
        Message(role="tool", tool_call_id="b", content="done"),
    ]
    tool_results.repair_history(messages)
    tool_results.repair_history(messages)
    assert [m.tool_call_id for m in messages if m.role == "tool"] == ["a", "b", "b", "a"]
    assert messages[1].content == messages[5].content == "done"
    for i in (2, 6):
        assert tool_results.command_outcome(messages[i].content) == "deferred"


@pytest.mark.parametrize("renew", [False, True])
def test_checkpoint_carries_only_active_time_and_never_replenishes_retries(renew):
    now = [0]
    run = TaskRun(lambda _: 0, lambda _: None, clock=lambda: now[0])
    run.used, run.rounds, run.attempts = 60, 2, 1
    run.warned.add("input tokens")
    now[0] = 15
    run.waiting(True)
    now[0] = 70
    saved = run.checkpoint(renew=renew)
    now[0] = 500
    resumed = TaskRun(lambda _: 0, lambda _: None, clock=lambda: now[0])
    resumed.restore_allowance(saved)
    now[0] += 3
    assert resumed.elapsed == (3 if renew else 18)
    assert resumed.used == (0 if renew else 60)
    assert resumed.warned == (set() if renew else {"input tokens"})
    assert (resumed.rounds, resumed.attempts) == (2, 1)
