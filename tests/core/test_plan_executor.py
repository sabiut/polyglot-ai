"""Tests for ``PlanExecutor`` — plan-step execution with tool calling."""

import json

import pytest

from polyglot_ai.core.ai.models import StreamChunk
from polyglot_ai.core.ai.plan_executor import (
    EVT_PLAN_DONE,
    EVT_PLAN_STEP_COMPLETED,
    EVT_PLAN_STEP_FAILED,
    EVT_PLAN_STEP_STARTED,
    PlanExecutor,
)
from polyglot_ai.core.ai.plan_models import Plan, PlanStep, PlanStatus, PlanStepStatus
from polyglot_ai.core.bridge import EventBus


class FakeProvider:
    """Yields one scripted list of chunks per stream_chat() call."""

    def __init__(self, turns: list[list[StreamChunk]]) -> None:
        self._turns = list(turns)

    async def stream_chat(self, messages, model, tools=None):
        for chunk in self._turns.pop(0):
            yield chunk


class FakeRegistry:
    def __init__(self, auto_approved: bool = True) -> None:
        self._auto_approved = auto_approved
        self.executed: list[tuple[str, str]] = []

    def get_tool_definitions(self):
        return [{"name": "file_write"}]

    def is_auto_approved(self, tool_name, args=None):
        return self._auto_approved

    async def execute(self, tool_name, args_str):
        self.executed.append((tool_name, args_str))
        return "ok"


def _plan() -> Plan:
    plan = Plan(
        title="Test plan",
        summary="",
        steps=[PlanStep(index=0, title="Do the thing", description="desc")],
    )
    plan.approve_all()
    return plan


def _tool_call_turn(arguments: str, call_id: str = "") -> list[StreamChunk]:
    """One assistant turn that requests a single tool call."""
    tc = {"index": 0, "function": {"name": "file_write", "arguments": arguments}}
    if call_id:
        tc["id"] = call_id
    return [
        StreamChunk(tool_calls=[tc]),
        StreamChunk(finish_reason="tool_calls"),
    ]


def _text_turn(text: str = "done") -> list[StreamChunk]:
    return [StreamChunk(delta_content=text), StreamChunk(finish_reason="stop")]


def _executor(provider, registry, bus=None) -> PlanExecutor:
    return PlanExecutor(
        provider=provider,
        model_id="test-model",
        tool_registry=registry,
        event_bus=bus or EventBus(),
    )


async def test_approval_callback_receives_raw_json_string():
    # The chat panel forwards the second argument verbatim to
    # InlineApprovalCard, which json.loads()es it — so it must be the
    # raw JSON string, never the parsed dict.
    raw_args = '{"path": "a.py", "content": "x"}'
    provider = FakeProvider([_tool_call_turn(raw_args, call_id="call_abc"), _text_turn()])
    registry = FakeRegistry(auto_approved=False)
    received: list = []

    async def on_tool_approval(tool_name, arguments):
        received.append((tool_name, arguments))
        return True

    await _executor(provider, registry).execute(_plan(), on_tool_approval=on_tool_approval)

    assert received == [("file_write", raw_args)]
    tool_name, arguments = received[0]
    assert isinstance(arguments, str)
    assert json.loads(arguments) == {"path": "a.py", "content": "x"}
    # Approval granted → the tool actually ran.
    assert registry.executed and registry.executed[0][0] == "file_write"


async def test_rejected_approval_fails_step_without_executing():
    provider = FakeProvider([_tool_call_turn('{"path": "a.py"}', call_id="call_abc")])
    registry = FakeRegistry(auto_approved=False)

    async def on_tool_approval(tool_name, arguments):
        return False

    plan = _plan()
    await _executor(provider, registry).execute(plan, on_tool_approval=on_tool_approval)

    assert registry.executed == []
    assert plan.steps[0].status == PlanStepStatus.FAILED
    assert "rejected" in (plan.steps[0].result or "")
    assert plan.status == PlanStatus.PAUSED


async def test_missing_tool_call_id_is_consistent_across_messages():
    # When the provider streams no id, the fallback id recorded in the
    # assistant message must equal the tool_call_id of the tool-result
    # message — a mismatch makes the next API request invalid.
    provider = FakeProvider([_tool_call_turn('{"path": "a.py"}'), _text_turn()])
    registry = FakeRegistry()
    executor = _executor(provider, registry)

    await executor.execute(_plan())

    assistant_msgs = [m for m in executor._messages if m.get("tool_calls")]
    tool_msgs = [m for m in executor._messages if m.get("role") == "tool"]
    assert len(assistant_msgs) == 1 and len(tool_msgs) == 1
    assistant_id = assistant_msgs[0]["tool_calls"][0]["id"]
    assert assistant_id  # never empty
    assert tool_msgs[0]["tool_call_id"] == assistant_id


async def test_provider_supplied_tool_call_id_is_preserved():
    provider = FakeProvider([_tool_call_turn('{"path": "a.py"}', call_id="call_xyz"), _text_turn()])
    registry = FakeRegistry()
    executor = _executor(provider, registry)

    await executor.execute(_plan())

    assistant_msgs = [m for m in executor._messages if m.get("tool_calls")]
    tool_msgs = [m for m in executor._messages if m.get("role") == "tool"]
    assert assistant_msgs[0]["tool_calls"][0]["id"] == "call_xyz"
    assert tool_msgs[0]["tool_call_id"] == "call_xyz"


async def test_lifecycle_events_emitted_on_provided_bus():
    provider = FakeProvider([_text_turn()])
    bus = EventBus()
    events: list[tuple[str, dict]] = []
    for evt in (EVT_PLAN_STEP_STARTED, EVT_PLAN_STEP_COMPLETED, EVT_PLAN_DONE):
        bus.subscribe(evt, lambda _evt=evt, **kw: events.append((_evt, kw)))

    plan = _plan()
    await _executor(provider, FakeRegistry(), bus=bus).execute(plan)

    assert [name for name, _ in events] == [
        EVT_PLAN_STEP_STARTED,
        EVT_PLAN_STEP_COMPLETED,
        EVT_PLAN_DONE,
    ]
    assert all(kw["plan"] is plan for _, kw in events)
    assert plan.status == PlanStatus.COMPLETED
    assert plan.steps[0].status == PlanStepStatus.COMPLETED


async def test_approval_check_is_given_the_call_arguments():
    """Whether a call needs asking depends on what it does: the registry
    must see the arguments, not just the tool's name."""
    raw_args = '{"path": "a.py", "content": "x"}'
    seen: list = []

    class Registry(FakeRegistry):
        def is_auto_approved(self, tool_name, args=None):
            seen.append((tool_name, args))
            return True

    provider = FakeProvider([_tool_call_turn(raw_args, call_id="call_abc"), _text_turn()])
    await _executor(provider, Registry()).execute(_plan())
    assert seen == [("file_write", {"path": "a.py", "content": "x"})]


async def test_read_only_aws_call_in_a_plan_is_not_sent_for_approval():
    from polyglot_ai.core.ai.tools import ToolRegistry

    class Registry(ToolRegistry):
        def __init__(self) -> None:
            super().__init__()
            self.executed: list[tuple[str, str]] = []

        async def execute(self, tool_name, args_str):
            self.executed.append((tool_name, args_str))
            return "{}"

    def aws_turn(command: str) -> list[StreamChunk]:
        call = {"name": "aws_cli", "arguments": json.dumps({"command": command})}
        return [
            StreamChunk(tool_calls=[{"index": 0, "id": "call_1", "function": call}]),
            StreamChunk(finish_reason="tool_calls"),
        ]

    asked: list = []

    async def on_tool_approval(tool_name, arguments):
        asked.append(json.loads(arguments)["command"])
        return True

    for command in ("lambda list-functions", "lambda delete-function --function-name f"):
        registry = Registry()
        provider = FakeProvider([aws_turn(command), _text_turn()])
        await _executor(provider, registry).execute(_plan(), on_tool_approval=on_tool_approval)
        assert [json.loads(a)["command"] for _, a in registry.executed] == [command]
    assert asked == ["lambda delete-function --function-name f"]


async def test_a_tool_call_from_a_reply_that_failed_is_not_run():
    """The reply asked for a tool, then ended in an error: nothing may run."""
    from polyglot_ai.core.ai.models import FINISH_ERROR

    tool_call = {"index": 0, "id": "call_1"}
    tool_call["function"] = {"name": "file_write", "arguments": '{"path": "a.py"}'}
    failed_turn = [
        StreamChunk(tool_calls=[tool_call]),
        StreamChunk(delta_content="**Rate limited**", finish_reason=FINISH_ERROR),
    ]
    provider = FakeProvider([failed_turn, _text_turn()])
    registry = FakeRegistry()
    plan = _plan()

    await _executor(provider, registry).execute(plan)

    assert registry.executed == []
    # The step failed and the plan stopped there, instead of taking the
    # error for the step's result and moving on.
    assert plan.steps[0].status == PlanStepStatus.FAILED
    assert "Rate limited" in plan.steps[0].result
    assert plan.status == PlanStatus.PAUSED


@pytest.mark.parametrize(
    ("ending", "why"),
    [
        ([StreamChunk(finish_reason="length")], "ran out of output tokens"),
        ([StreamChunk(finish_reason="content_filter")], "content filter"),
        ([], "without saying it was complete"),
        ([StreamChunk(finish_reason="stop")], "without finishing the request"),
    ],
)
async def test_a_tool_call_from_a_reply_that_did_not_finish_pauses_the_plan(ending, why):
    """Out of tokens, filtered, or simply stopped: the step is not done."""
    asked = _tool_call_turn('{"path": "a.py"}', call_id="call_1")[:1]
    provider = FakeProvider([asked + ending, _text_turn()])
    registry = FakeRegistry()
    plan = _plan()

    await _executor(provider, registry).execute(plan)

    assert registry.executed == []
    assert plan.steps[0].status == PlanStepStatus.FAILED
    assert why in plan.steps[0].result
    assert plan.status == PlanStatus.PAUSED


@pytest.mark.parametrize("ending", ["length", "max_tokens", "content_filter"])
async def test_a_step_whose_reply_was_cut_short_is_not_marked_complete(ending):
    """No tool asked for, but the reply never reached its end."""
    cut = [StreamChunk(delta_content="First I will"), StreamChunk(finish_reason=ending)]
    plan = _plan()

    await _executor(FakeProvider([cut]), FakeRegistry()).execute(plan)

    assert plan.steps[0].status == PlanStepStatus.FAILED
    assert "cut short" in plan.steps[0].result
    assert plan.status == PlanStatus.PAUSED


async def test_a_whole_reply_still_completes_the_step():
    provider = FakeProvider([_tool_call_turn('{"path": "a.py"}', call_id="call_1"), _text_turn()])
    registry = FakeRegistry()
    plan = _plan()

    await _executor(provider, registry).execute(plan)

    assert [name for name, _ in registry.executed] == ["file_write"]
    assert plan.steps[0].status == PlanStepStatus.COMPLETED
    assert plan.status == PlanStatus.COMPLETED


async def test_a_text_reply_interrupted_before_its_end_pauses_the_plan():
    """No tool, no error, and no word that it was finished: not a result."""
    interrupted = [StreamChunk(delta_content="First I will")]
    plan = _plan()

    await _executor(FakeProvider([interrupted]), FakeRegistry()).execute(plan)

    assert plan.steps[0].status == PlanStepStatus.FAILED
    assert "ended without saying it was complete" in plan.steps[0].result
    assert plan.status == PlanStatus.PAUSED


async def test_a_text_reply_that_ended_whole_completes_the_step():
    plan = _plan()

    await _executor(FakeProvider([_text_turn("All done.")]), FakeRegistry()).execute(plan)

    assert plan.steps[0].status == PlanStepStatus.COMPLETED
    assert plan.steps[0].result == "All done."
    assert plan.status == PlanStatus.COMPLETED


async def test_several_calls_in_one_pause_the_plan_with_the_reason():
    """The arguments were replaced by ``{}`` and the tool was run with those."""
    turn = _tool_call_turn('{"path": "a.py"}{"path": "b.py"}', call_id="call_1")
    registry = FakeRegistry(auto_approved=False)
    asked: list = []

    async def on_tool_approval(tool_name, arguments):
        asked.append(arguments)
        return True

    plan = _plan()
    await _executor(FakeProvider([turn, _text_turn()]), registry).execute(
        plan, on_tool_approval=on_tool_approval
    )

    assert asked == [] and registry.executed == []
    assert plan.steps[0].status == PlanStepStatus.FAILED
    assert "separate call" in plan.steps[0].result
    assert plan.status == PlanStatus.PAUSED


@pytest.mark.parametrize("raw", ['{"panel":"docker"}{"panel":"database"}', '{"panel":"database"}'])
async def test_plan_cannot_read_database_without_approval(raw):
    from polyglot_ai.core.ai.tools import ToolRegistry
    from polyglot_ai.core import panel_state

    reads = []
    panel_state.set_panel_reader("database", "Database", lambda: reads.append(True) or "private")
    try:
        turn = _tool_call_turn(raw)
        turn[0].tool_calls[0]["function"]["name"] = "panel_read"
        plan = _plan()
        await _executor(FakeProvider([turn, _text_turn()]), ToolRegistry()).execute(plan)
        assert not reads
        assert plan.status == PlanStatus.PAUSED
    finally:
        panel_state.set_panel_reader("database", "Database", None)


async def test_plan_revalidates_owner_after_approval():
    registry = FakeRegistry(auto_approved=False)
    provider = FakeProvider([_tool_call_turn('{"path":"a.py"}')])
    current = True

    async def approve(*args):
        nonlocal current
        current = False
        return True

    executor = PlanExecutor(provider, "m", registry, EventBus(), is_current=lambda: current)
    plan = _plan()
    await executor.execute(plan, on_tool_approval=approve)
    assert plan.status == PlanStatus.PAUSED
    assert not registry.executed


async def test_project_change_during_tool_stops_later_plan_requests():
    registry = FakeRegistry()
    provider = FakeProvider([_tool_call_turn("{}"), _text_turn()])
    executor = PlanExecutor(
        provider, "m", registry, EventBus(), is_current=lambda: not registry.executed
    )
    plan = _plan()
    await executor.execute(plan)
    assert plan.status == PlanStatus.PAUSED
    assert len(registry.executed) == len(provider._turns) == 1


@pytest.mark.parametrize("cancel", [False, True])
async def test_pause_or_stop_during_approval_requires_fresh_step(cancel):
    import asyncio

    registry = FakeRegistry(False)
    provider = FakeProvider([_tool_call_turn("{}"), _tool_call_turn("{}"), _text_turn()])
    executor = _executor(provider, registry)
    plan = _plan()

    async def interrupt(*args):
        if cancel:
            raise asyncio.CancelledError
        plan.status = PlanStatus.PAUSED
        return True

    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await executor.execute(plan, on_tool_approval=interrupt)
    else:
        await executor.execute(plan, on_tool_approval=interrupt)
    assert not registry.executed
    assert plan.status == PlanStatus.PAUSED
    assert plan.steps[0].status == PlanStepStatus.APPROVED
    asked = []

    async def approve(*args):
        asked.append(args)
        return True

    await executor.execute(plan, on_tool_approval=approve)
    assert len(asked) == len(registry.executed) == 1
    assert plan.status == PlanStatus.COMPLETED
    assert plan.completed_count == 1


async def test_pause_during_tool_stops_next_request_and_keeps_completed_steps():
    plan = _plan()
    plan.steps.insert(0, PlanStep(0, "done", "", status=PlanStepStatus.COMPLETED))

    class PauseRegistry(FakeRegistry):
        async def execute(self, *args):
            plan.status = PlanStatus.PAUSED
            return await super().execute(*args)

    provider = FakeProvider([_tool_call_turn("{}"), _text_turn()])
    executor = _executor(provider, PauseRegistry())
    await executor.execute(plan)
    assert plan.status == PlanStatus.PAUSED and plan.completed_count == 1
    assert len(provider._turns) == 1
    await executor.execute(plan)
    assert plan.completed_count == 2


async def test_interrupted_legacy_step_is_not_skipped():
    plan = _plan()
    plan.steps[0].status = PlanStepStatus.IN_PROGRESS
    await _executor(FakeProvider([_text_turn("resumed")]), FakeRegistry()).execute(plan)
    assert plan.steps[0].result == "resumed"
    assert plan.completed_count == 1


async def test_round_limit_does_not_complete_a_tool_only_step():
    plan = _plan()
    await _executor(
        FakeProvider([_tool_call_turn("{}") for _ in range(10)]), FakeRegistry()
    ).execute(plan)
    assert plan.status == PlanStatus.PAUSED and not plan.completed_count


async def test_agent_interruption_invalidates_pending_plan_approval():
    registry = FakeRegistry(auto_approved=False)
    provider = FakeProvider([_tool_call_turn('{"path":"a.py"}')])
    paused = False

    async def approve(*args):
        nonlocal paused
        paused = True
        return True

    executor = PlanExecutor(provider, "m", registry, EventBus(), should_pause=lambda: paused)
    plan = _plan()
    await executor.execute(plan, on_tool_approval=approve)
    assert plan.status == PlanStatus.PAUSED
    assert plan.steps[0].status == PlanStepStatus.APPROVED
    assert not registry.executed


@pytest.mark.parametrize("failure", [False, True])
async def test_invalidated_plan_cannot_resume_even_after_approval_error(failure):
    plan = _plan()
    registry = FakeRegistry(False)
    provider = FakeProvider([_tool_call_turn("{}"), _text_turn()])
    executor = _executor(provider, registry)

    async def invalidate(*args):
        plan.interrupt(invalidate=True)
        plan.interrupt()
        if failure:
            raise RuntimeError("approval closed")
        return True

    await executor.execute(plan, on_tool_approval=invalidate)
    plan.approve_all()
    await executor.execute(plan)
    assert plan.status == PlanStatus.CANCELLED
    assert len(provider._turns) == 1
    assert not registry.executed


async def test_plan_pause_finalizes_unreported_usage_before_checkpoint():
    from polyglot_ai.core.ai.task_run import TaskRun

    run = TaskRun(lambda k: 10000 if k == "ai.task_tokens" else 0, lambda _: None)
    plan = _plan()
    executor = _executor(FakeProvider([_text_turn("partial")]), FakeRegistry())
    await executor.execute(plan, on_stream=lambda *_: plan.interrupt(), task_run=run)
    assert plan.status == PlanStatus.PAUSED
    assert run.checkpoint().used > 0
    assert not run.limit_reached


@pytest.mark.parametrize("action", ["pause_after_tool", "pause_at_approval", "reject", "stop"])
async def test_resume_keeps_only_completed_prefix_of_tool_batch(action):
    import asyncio

    plan = _plan()
    turn = _tool_call_turn('{"path":"first.py"}', "first")
    turn[0].tool_calls.append(
        dict(
            index=1,
            id="pending",
            function=dict(name="file_write", arguments='{"path":"second.py"}'),
        )
    )
    turn[0].delta_content = "unfinished batch"

    class Registry(FakeRegistry):
        async def execute(self, name, args):
            await super().execute(name, args)
            if action == "pause_after_tool":
                plan.interrupt()
            return "first-result"

    registry = Registry(False)
    executor = _executor(FakeProvider([turn]), registry)
    executor.set_messages([dict(role="user", content="original chat")])

    async def approve(*args):
        if registry.executed:
            if action == "stop":
                raise asyncio.CancelledError
            if action == "reject":
                return False
            plan.interrupt()
        return True

    if action == "stop":
        with pytest.raises(asyncio.CancelledError):
            await executor.execute(plan, on_tool_approval=approve)
    else:
        await executor.execute(plan, on_tool_approval=approve)
    assert plan.status == PlanStatus.PAUSED
    history = executor.execution_context()
    assert [m["role"] for m in history] == ["user", "assistant", "tool"]
    assert [c["id"] for c in history[1]["tool_calls"]] == ["first"]
    assert history[-1] == dict(role="tool", content="first-result", tool_call_id="first")
    assert "second.py" not in str(history) and "unfinished batch" not in str(history)
    assert len(registry.executed) == 1


async def test_resume_records_resolved_aws_arguments_after_panel_change(monkeypatch):
    from polyglot_ai.core import panel_state

    monkeypatch.setattr(panel_state, "get_aws_context", lambda: ("dev", "eu-west-1"))
    chunks = _tool_call_turn('{"command":"lambda list-functions"}', "aws")
    chunks[0].tool_calls[0]["function"]["name"] = "aws_cli"
    plan, registry = _plan(), FakeRegistry()

    class PauseAfterCall(FakeProvider):
        async def stream_chat(self, **kwargs):
            if registry.executed:
                plan.interrupt()
            async for chunk in super().stream_chat(**kwargs):
                yield chunk

    first = _executor(PauseAfterCall([chunks, _text_turn()]), registry)
    await first.execute(plan)
    assert plan.status == PlanStatus.PAUSED
    monkeypatch.setattr(panel_state, "get_aws_context", lambda: ("other", "us-east-1"))
    seen = []

    class Resume(FakeProvider):
        async def stream_chat(self, **kwargs):
            seen.extend(kwargs["messages"])
            async for chunk in super().stream_chat(**kwargs):
                yield chunk

    second = _executor(Resume([_text_turn()]), registry)
    second.set_messages([], completed=first.execution_context())
    await second.execute(plan)
    assert plan.status == PlanStatus.COMPLETED
    (call,) = [c for msg in seen for c in msg.get("tool_calls", [])]
    assert registry.executed == [("aws_cli", call["function"]["arguments"])]
    assert json.loads(call["function"]["arguments"]) == {
        "command": "lambda list-functions",
        "profile": "dev",
        "region": "eu-west-1",
    }


@pytest.mark.parametrize("first", [True, False])
async def test_nested_plan_stops_entire_batch_before_dispatch(first):
    from polyglot_ai.core.ai.tools import ToolRegistry

    class Registry(ToolRegistry):
        async def execute(self, name, arguments):
            calls.append(name)
            return "ok"

    class Provider(FakeProvider):
        async def stream_chat(self, **kwargs):
            offered.extend(t["function"]["name"] for t in kwargs["tools"])
            async for chunk in super().stream_chat(**kwargs):
                yield chunk

    calls, offered = [], []
    registry = Registry(sandbox=object())
    registry.set_agent_mode(True)
    chunks = _tool_call_turn('{"path":"a.py","content":"changed"}', "write")
    chunks[0].tool_calls.insert(
        0 if first else 1,
        {
            "index": 1,
            "id": "nested",
            "function": {"name": "create_plan", "arguments": '{"steps":[{"title":"Replace"}]}'},
        },
    )
    plan = _plan()
    executor = _executor(Provider([chunks, _text_turn()]), registry)
    await executor.execute(plan)
    assert "file_write" in offered and "create_plan" not in offered
    assert not calls and plan.status == PlanStatus.PAUSED
    assert "another plan" in plan.steps[0].result
    assert not executor.execution_context()
    await executor.execute(plan)
    assert plan.status == PlanStatus.COMPLETED and not calls


async def test_empty_plan_cannot_report_success():
    plan = Plan(title="Empty", summary="", steps=[])
    await _executor(FakeProvider([]), FakeRegistry()).execute(plan)
    assert plan.status == PlanStatus.FAILED


async def test_all_skipped_is_terminal_without_provider_or_tool_calls():
    plan = _plan()
    plan.steps[0].status = PlanStepStatus.SKIPPED
    registry = FakeRegistry()
    await _executor(FakeProvider([]), registry).execute(plan)
    assert plan.status == PlanStatus.SKIPPED and not registry.executed
    restored = Plan.from_dict(plan.to_dict())
    restored.approve_all()
    assert restored.status == PlanStatus.SKIPPED and restored.completed_count == 0


async def test_skipped_plan_scope_survives_tool_turn_and_resume():
    from polyglot_ai.core.ai.plan_parser import parse_plan_from_tool_call

    plan = parse_plan_from_tool_call(
        '{"steps":[{"title":"Publish"},{"title":"Write notes"},{"title":"Tag"}]}'
    )
    plan.steps[0].status = plan.steps[2].status = PlanStepStatus.SKIPPED
    plan.approve_all()
    seen = []

    class Provider(FakeProvider):
        async def stream_chat(self, **kw):
            seen.append(kw["messages"])
            if len(seen) == 2:
                plan.interrupt()
            async for chunk in super().stream_chat(**kw):
                yield chunk

    provider = Provider([_tool_call_turn('{"path":"notes.md"}'), _text_turn(), _text_turn()])
    tools = FakeRegistry()
    first = _executor(provider, tools)
    await first.execute(plan)
    assert plan.status == PlanStatus.PAUSED
    second = PlanExecutor(provider, "test-model", tools, EventBus(), system_prompt="Project rules")
    second.set_messages([], completed=first.execution_context())
    await second.execute(plan)
    assert plan.status == PlanStatus.COMPLETED and plan.completed_count == 1
    assert len(seen) == 3 and len(tools.executed) == 1
    for messages in seen:
        assert messages[0]["role"] == "system"
        assert "skipped plan steps 1, 3" in messages[0]["content"]
        assert "Execute only step 2" in messages[0]["content"]
        assert "Publish" not in messages[0]["content"]
        prompt = [m["content"] for m in messages if m["role"] == "user"][-1]
        assert "Publish" in prompt and "Tag" in prompt and "excluded" in prompt
    assert "Project rules" in seen[-1][0]["content"]


@pytest.mark.parametrize(
    "question",
    [
        "I cannot validate the schema without the skipped step. Should I use an existing schema?",
        "STATUS: needs_input Please select a schema.",
        "STATUS: blocked Missing schema",
        "I need your confirmation before proceeding.",
        "Which schema should I use?",
        "The schema is missing. Would you like me to use an existing one?",
        "Which schema should I use?\n- Production\n- Staging",
        "Which schema should I use?\n1. Production\n2. Staging",
        "I couldn't run pytest locally, but no tests passed in Docker.",
        "I need your permission. I couldn't run pytest locally, but all tests passed in Docker.",
    ],
)
async def test_plan_needs_input_stops_before_later_writes_and_resumes_same_step(question):
    from polyglot_ai.core.ai.plan_executor import EVT_PLAN_STEP_NEEDS_INPUT
    from polyglot_ai.core.ai.plan_parser import parse_plan_from_tool_call

    plan = parse_plan_from_tool_call(
        '{"steps":[{"title":"Generate schema"},{"title":"Validate"},{"title":"Update docs"}]}'
    )
    plan.steps[0].status = PlanStepStatus.SKIPPED
    plan.approve_all()
    requests = []

    class Provider(FakeProvider):
        async def stream_chat(self, **kwargs):
            requests.append(kwargs["messages"])
            async for chunk in super().stream_chat(**kwargs):
                yield chunk

    provider = Provider(
        [
            _text_turn(question),
            _text_turn("Validated."),
            _tool_call_turn('{"path":"docs.md"}'),
            _text_turn("Updated."),
        ]
    )
    registry = FakeRegistry()
    bus = EventBus()
    events = []
    for event in (EVT_PLAN_STEP_COMPLETED, EVT_PLAN_STEP_NEEDS_INPUT, EVT_PLAN_STEP_FAILED):
        bus.subscribe(event, lambda step, e=event, **kw: events.append((e, step.index)))
    executor = _executor(provider, registry, bus)
    await executor.execute(plan)
    assert plan.status == PlanStatus.PAUSED and plan.waiting_step is plan.steps[1]
    assert plan.waiting_step.result == question and plan.completed_count == 0
    assert plan.steps[2].status == PlanStepStatus.APPROVED
    assert events == [(EVT_PLAN_STEP_NEEDS_INPUT, 1)]
    restored = Plan.from_dict(plan.to_dict())
    assert restored.waiting_step.result == question
    restored.approve_all()
    for blank in (None, "", "  "):
        await executor.execute(restored, answer=blank)
    assert len(requests) == 1 and not registry.executed
    second = _executor(provider, registry, bus)
    second.set_messages([], completed=executor.execution_context())
    await second.execute(restored, answer="Use existing-v2.json")
    assert "Execute step 2" in requests[1][-1]["content"]
    assert "existing-v2.json" in requests[1][-1]["content"]
    assert "skipped plan steps 1" in requests[1][0]["content"]
    assert [name for name, args in registry.executed] == ["file_write"]
    assert restored.status == PlanStatus.COMPLETED and restored.completed_count == 2
    assert events[1:] == [(EVT_PLAN_STEP_COMPLETED, 1), (EVT_PLAN_STEP_COMPLETED, 2)]


async def test_needs_input_discards_sibling_write_and_requires_fresh_approval():
    mixed = _tool_call_turn('{"path":"old.py"}', "old")
    mixed[0].delta_content = "STATUS: needs_input Choose a file."
    registry = FakeRegistry(auto_approved=False)
    provider = FakeProvider([mixed, _tool_call_turn('{"path":"new.py"}', "new"), _text_turn()])
    asked = []

    async def approve(name, args):
        asked.append(json.loads(args)["path"])
        return True

    plan = _plan()
    executor = _executor(provider, registry)
    await executor.execute(plan, on_tool_approval=approve)
    assert plan.waiting_step and not asked and not registry.executed
    assert "old.py" not in str(executor.execution_context())
    await executor.execute(plan, on_tool_approval=approve, answer="new.py")
    assert asked == ["new.py"] and len(registry.executed) == 1


@pytest.mark.parametrize(
    "text,expected",
    [
        ("STATUS: partial More work remains", PlanStepStatus.FAILED),
        ("STATUS: verification_failed Tests failed", PlanStepStatus.FAILED),
        ("", PlanStepStatus.FAILED),
        ("All tests pass. Want me to walk you through it?", PlanStepStatus.COMPLETED),
        ("Added an example.\n```text\nSTATUS: needs_input\n```", PlanStepStatus.COMPLETED),
        ("Would you like a summary?\nSTATUS: completed", PlanStepStatus.COMPLETED),
    ],
)
async def test_plan_step_completion_outcomes(text, expected):
    plan = _plan()
    await _executor(FakeProvider([_text_turn(text)]), FakeRegistry()).execute(plan)
    assert plan.steps[0].status == expected


@pytest.mark.parametrize(
    "reply",
    [
        "I couldn't run pytest locally, but all tests passed in Docker.",
        "I couldn’t validate locally. All checks passed in the container.",
        "I can't run pytest locally, so I'll use the container.",
    ],
)
async def test_plan_recovery_can_proceed(reply):
    registry = FakeRegistry()
    plan = _plan()
    if "I'll" in reply:
        call = _tool_call_turn("{}")
        call[0].delta_content = reply
        turns = [call, _text_turn("All tests passed.")]
    else:
        turns = [_text_turn(reply)]
    await _executor(FakeProvider(turns), registry).execute(plan)
    assert plan.status == PlanStatus.COMPLETED
    assert len(registry.executed) == len(turns) - 1


@pytest.mark.parametrize("boundary", ["before_prompt", "before_stream", "during_stream"])
async def test_interrupted_answer_never_allows_unanswered_resume(boundary):
    question = "STATUS: needs_input Which config?"
    plan = _plan()
    registry = FakeRegistry()

    class Provider(FakeProvider):
        async def stream_chat(self, **kwargs):
            if boundary == "during_stream" and "config-a" in str(kwargs["messages"]):
                plan.interrupt()
                yield StreamChunk(delta_content="Incomplete")
                return
            async for chunk in super().stream_chat(**kwargs):
                yield chunk

    provider = Provider([_text_turn(question), _tool_call_turn("{}"), _text_turn()])
    executor = _executor(provider, registry)
    await executor.execute(plan)
    checks = 0

    def pause():
        nonlocal checks
        checks += 1
        return checks == {"before_prompt": 1, "before_stream": 2}.get(boundary)

    executor = PlanExecutor(provider, "m", registry, EventBus(), should_pause=pause)
    await executor.execute(plan, answer="config-a")
    assert plan.waiting_step is plan.steps[0] and plan.waiting_step.result == question
    assert not plan.waiting_step.inputs[-1].delivered
    await executor.execute(plan)
    assert not registry.executed and len(provider._turns) == 2
    assert "config-a" not in str(executor.execution_context())
    await executor.execute(plan, answer="config-b")
    assert plan.status == PlanStatus.COMPLETED and len(registry.executed) == 1
    assert "config-b" in str(executor.execution_context())
    assert "config-a" not in str(executor.execution_context())


async def test_answer_survives_large_tool_result_pause_and_compaction(monkeypatch):
    from polyglot_ai.core.ai import context_budget

    monkeypatch.setattr(context_budget, "context_window", lambda model: 8192)
    plan = _plan()
    question = "STATUS: needs_input " + "Project configuration details. " * 12 + "Which config?"
    requests = []

    class Provider(FakeProvider):
        async def stream_chat(self, **kwargs):
            requests.append(kwargs["messages"])
            async for chunk in super().stream_chat(**kwargs):
                yield chunk

    class Registry(FakeRegistry):
        async def execute(self, *args):
            await super().execute(*args)
            plan.interrupt()
            return "result " * 2200

    registry = Registry()
    provider = Provider([_text_turn(question), _tool_call_turn("{}"), _text_turn()])
    executor = _executor(provider, registry)
    await executor.execute(plan)
    await executor.execute(plan, answer="config-a")
    assert plan.status == PlanStatus.PAUSED and not plan.waiting_step
    assert plan.steps[0].inputs[0].delivered
    saved = plan.to_dict()
    assert "config-a" not in str(saved)
    assert Plan.from_dict(saved).waiting_step.result == question
    resumed = _executor(provider, registry)
    resumed.set_messages([], completed=executor.execution_context())
    await resumed.execute(plan)
    assert len(registry.executed) == 1 and len(requests) == 3
    for request in requests[1:]:
        assert request[-1]["role"] == "user"
        assert question in request[-1]["content"]
        assert str(request).count("config-a") == 1
    assert plan.status == PlanStatus.COMPLETED and not plan.steps[0].inputs


async def test_multiple_decisions_survive_retry_until_step_finishes():
    plan = _plan()
    provider = FakeProvider(
        [
            _text_turn("STATUS: needs_input Which schema?"),
            _text_turn("STATUS: needs_input Which region?"),
            _text_turn("STATUS: verification_failed retry"),
            _text_turn("done"),
        ]
    )
    executor = _executor(provider, FakeRegistry())
    await executor.execute(plan)
    await executor.execute(plan, answer="schema-v2")
    assert plan.waiting_step and len(plan.waiting_step.inputs) == 2
    await executor.execute(plan, answer="region-3")
    assert plan.steps[0].status == PlanStepStatus.FAILED
    await executor.execute(plan)
    prompt = executor.execution_context()[-2]["content"]
    assert "region-3" in prompt and "schema-v2" in prompt
    assert not plan.steps[0].inputs and plan.status == PlanStatus.COMPLETED
