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
from polyglot_ai.core.ai.tool_results import ToolContent, ToolFailure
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
        call = _shell_turn("docker compose exec backend pytest")
        registry = CheckRegistry([ToolContent("10 passed")])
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


@pytest.mark.parametrize(
    "reply",
    [
        "I need your permission before proceeding.\nSTATUS: completed",
        "STATUS: completed\nWhich database should I use?",
        "Please select an environment before I can proceed.",
        "I cannot run tests for billing, but the search tests passed.",
        "I cannot run pytest locally, so I'll use the container.",
        "Which schema should I use? A) Existing B) Create new",
        "The database is missing. Should I create it? Please let me know.",
        "I cannot run the database migrations, but all tests passed in Docker.",
        "I cannot run pytest, but 10 passed, 1 failed.",
        "I cannot run pytest locally, but all Jest tests passed.",
        "I cannot run the backend tests, but all frontend tests passed.",
        "I cannot run integration tests, but all unit tests passed.",
        "I cannot validate the schema, but 10 passed, 0 failed.",
    ],
)
async def test_required_decision_discards_tools_even_with_followup_text(reply):
    plan = _plan()
    call = _tool_call_turn("{}")
    call[0].delta_content = reply
    registry = FakeRegistry()
    await _executor(FakeProvider([call]), registry).execute(plan)
    assert plan.waiting_step is plan.steps[0] and not registry.executed


@pytest.mark.parametrize(
    "reply",
    [
        "I can’t run pytest locally, but 10 passed, 0 failed in Docker.",
        "All tests passed. Would you like me to explain?",
        "Updated https://localhost/tasks?view=all and the `ready?` label.",
    ],
)
async def test_resolved_checks_and_literal_question_marks_do_not_block(reply):
    plan = _plan()
    await _executor(FakeProvider([_text_turn(reply)]), FakeRegistry()).execute(plan)
    assert plan.status == PlanStatus.COMPLETED


async def test_interrupted_status_cannot_answer_retried_plan_step(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from polyglot_ai.core.ai.stream_guard import guarded
    from polyglot_ai.core.ai.task_run import TaskRun

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    class Client:
        calls = 0
        display_name = "Fake"

        @guarded
        async def stream_chat(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield StreamChunk(delta_content="STATUS: completed", usage={"prompt_tokens": 13})
                yield _tool_call_turn("{}")[0]
                yield StreamChunk(finish_reason="error", error_kind="network")
            else:
                yield StreamChunk(
                    delta_content="Which schema?", finish_reason="stop", usage={"prompt_tokens": 5}
                )

    plan = _plan()
    registry = FakeRegistry()
    run = TaskRun(lambda key: None, lambda message: None)
    executor = _executor(Client(), registry)
    await executor.execute(plan, task_run=run)
    assert run.used == 18 and run.attempts == 1
    assert plan.waiting_step.result == "Which schema?"
    assert not registry.executed and "STATUS: completed" not in str(executor.execution_context())


def _shell_turn(command, workdir="."):
    turn = _tool_call_turn(json.dumps({"command": command, "workdir": workdir}))
    turn[0].tool_calls[0]["function"]["name"] = "shell_exec"
    return turn


class CheckRegistry(FakeRegistry):
    def __init__(self, results):
        super().__init__()
        self.results = iter(results)

    async def execute(self, name, args):
        await super().execute(name, args)
        return next(self.results) if name == "shell_exec" else "ok"


@pytest.mark.parametrize(
    "result",
    [
        ToolFailure("1 failed in 0.08s", 1),
        ToolContent("1 deselected, 1 error in 0.04s"),
        ToolContent("2 skipped in 0.05s"),
        "unclassified response",
    ],
)
async def test_failed_check_survives_completion_claim_resume_and_unrelated_pass(result):
    plan = _plan()
    plan.steps[0].title = "Run pytest and require all tests to pass"
    plan.steps.append(PlanStep(1, "Publish", "", status=PlanStepStatus.APPROVED))
    registry = CheckRegistry([result, ToolContent("5 passed")])
    done = _text_turn("All tests passed.\nSTATUS: completed")
    provider = FakeProvider([_shell_turn("pytest"), done, _tool_call_turn("{}"), done])
    await _executor(provider, registry).execute(plan)
    assert plan.status == PlanStatus.PAUSED and plan.steps[0].status == PlanStepStatus.FAILED
    assert len(registry.executed) == 1 and "pytest" in plan.steps[0].result
    assert str(result) not in json.dumps(plan.to_dict())
    restored = Plan.from_dict(plan.to_dict())
    await _executor(FakeProvider([_shell_turn("pytest", "other"), done]), registry).execute(
        restored
    )
    assert restored.status == PlanStatus.PAUSED and restored.completed_count == 0
    # A redirected retry is rejected before the registry can run it.
    assert len(registry.executed) == 1
    provider = FakeProvider([_shell_turn("pytest"), done, _tool_call_turn("{}"), done])
    await _executor(provider, registry).execute(restored)
    assert restored.status == PlanStatus.COMPLETED
    assert [name for name, _ in registry.executed] == ["shell_exec"] * 2 + ["file_write"]


@pytest.mark.parametrize(
    "title,verification",
    [
        ("Run pytest", None),
        ("Validate", "pytest -q"),
        ("Run tests", None),
        ("Run the full suite", None),
        ("Run the entire suite with pytest", None),
    ],
)
async def test_required_check_needs_real_current_execution(title, verification):
    from polyglot_ai.core.ai.plan_parser import parse_plan_from_tool_call

    plan = parse_plan_from_tool_call(
        json.dumps({"steps": [{"title": title, "verification": verification}]})
    )
    plan.approve_all()
    done = _text_turn("All tests passed.\nSTATUS: completed")
    registry = CheckRegistry([ToolContent("1 passed"), ToolContent("1 passed")])
    for turns in ([done], [_shell_turn("pytest -q"), _tool_call_turn("{}"), done]):
        await _executor(FakeProvider(turns), registry).execute(plan)
        assert plan.status == PlanStatus.PAUSED
    await _executor(FakeProvider([_shell_turn("pytest -q"), done]), registry).execute(plan)
    assert plan.status == PlanStatus.COMPLETED


async def test_answer_and_interrupted_retry_do_not_clear_execution_failure():
    plan = _plan()
    registry = CheckRegistry([ToolFailure("1 failed", 1), ToolContent("1 passed")])
    interrupted = [
        _shell_turn("pytest")[0],
        StreamChunk(restart_reply=True),
        StreamChunk(delta_content="STATUS: completed", finish_reason="stop"),
    ]
    provider = FakeProvider(
        [
            _shell_turn("pytest"),
            _text_turn("STATUS: needs_input Which database?"),
            interrupted,
            _shell_turn("pytest"),
            _text_turn("STATUS: completed"),
        ]
    )
    executor = _executor(provider, registry)
    await executor.execute(plan)
    assert plan.waiting_step is plan.steps[0]
    await executor.execute(plan, answer="Local test database")
    assert plan.steps[0].inputs[0].delivered and len(registry.executed) == 1
    assert plan.status == PlanStatus.PAUSED and plan.completed_count == 0
    await executor.execute(plan)
    assert plan.status == PlanStatus.COMPLETED and len(registry.executed) == 2


async def test_required_command_is_exact_and_must_be_approved():
    plan = _plan()
    plan.steps[0].verification = "pytest -q"
    registry = CheckRegistry([ToolContent("2 passed"), ToolContent("2 passed")])
    registry._auto_approved = False
    decisions = iter([True, False, True])

    async def approve(name, args):
        return next(decisions)

    done = _text_turn("STATUS: completed")
    provider = FakeProvider(
        [_shell_turn("pytest"), done, _shell_turn("pytest -q"), _shell_turn("pytest -q"), done]
    )
    for expected in (PlanStatus.PAUSED, PlanStatus.PAUSED, PlanStatus.COMPLETED):
        await _executor(provider, registry).execute(plan, on_tool_approval=approve)
        assert plan.status == expected
    assert [json.loads(args)["command"] for _, args in registry.executed] == ["pytest", "pytest -q"]


@pytest.mark.parametrize(
    "reply",
    [
        "I need permission to continue.\nSTATUS: completed",
        "STATUS: completed\nI require approval before deploying.",
        "I need confirmation before proceeding.",
    ],
)
async def test_permission_without_possessive_drops_sibling_calls(reply):
    plan = _plan()
    registry = FakeRegistry()
    turn = _tool_call_turn('{"path":"unapproved.py"}')
    turn[0].delta_content = reply
    await _executor(FakeProvider([turn, _text_turn()]), registry).execute(plan)
    assert plan.waiting_step is plan.steps[0] and not registry.executed


@pytest.mark.parametrize(
    "title,required,command,passes",
    [
        ("Run pytest", "ruff check .", "ruff check .", False),
        ("Run pytest tests/billing", None, "pytest tests/search", False),
        ("Run pytest tests/billing", None, "pytest tests/billing -q", True),
        ("Run pytest tests/billing", None, "pytest -q", True),
        (
            "Run pytest tests/billing",
            None,
            "docker compose exec backend pytest tests/search",
            False,
        ),
        (
            "Run pytest tests/billing",
            None,
            "docker compose exec backend pytest tests/billing",
            True,
        ),
    ],
)
async def test_declared_check_and_requested_coverage_both_apply(title, required, command, passes):
    plan = _plan()
    step = plan.steps[0]
    step.title = title
    step.verification = required
    provider = FakeProvider([_shell_turn(command), _text_turn("STATUS: completed")])
    await _executor(provider, CheckRegistry([ToolContent("3 passed")])).execute(plan)
    assert plan.status == (PlanStatus.COMPLETED if passes else PlanStatus.PAUSED)


@pytest.mark.parametrize(
    "request_text,command,allowed",
    [
        ("pytest", "npm test", False),
        ("pytest tests/billing", "docker compose exec backend pytest tests/search", False),
        ("pytest tests/billing", "docker compose exec backend pytest tests/billing", True),
        ("pytest", "docker compose exec backend python -m pytest", True),
        ("tests for billing", "pytest tests/search", False),
    ],
)
async def test_recovery_checks_real_runner_and_targets(request_text, command, allowed):
    plan = _plan()
    retry = _shell_turn(command)
    retry[0].delta_content = f"I can't run {request_text} locally, so I'll use the container."
    registry = CheckRegistry([ToolContent("3 passed")])
    await _executor(FakeProvider([retry, _text_turn()]), registry).execute(plan)
    assert bool(registry.executed) == allowed
    assert plan.status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)


@pytest.mark.parametrize("edit", [True, False])
async def test_shell_after_verification_compares_project_files(tmp_path, edit):
    source = tmp_path / "app.py"
    source.write_text("before")

    class Registry(CheckRegistry):
        project_root = tmp_path

        async def execute(self, name, args):
            result = await super().execute(name, args)
            if json.loads(args)["command"] == "python generate.py" and edit:
                source.write_text("edited")
            return result

    registry = Registry([ToolContent("3 passed"), ToolContent("done"), ToolContent("3 passed")])
    plan = _plan()
    plan.steps[0].verification = "pytest"
    done = _text_turn("STATUS: completed")
    await _executor(
        FakeProvider([_shell_turn("pytest"), _shell_turn("python generate.py"), done]), registry
    ).execute(plan)
    if edit:
        assert plan.status == PlanStatus.PAUSED and plan.completed_count == 0
        await _executor(FakeProvider([_shell_turn("pytest"), done]), registry).execute(plan)
    assert plan.status == PlanStatus.COMPLETED


async def test_files_changed_while_waiting_require_new_execution(tmp_path):
    registry = CheckRegistry([ToolContent("3 passed")])
    registry.project_root = tmp_path
    plan = _plan()
    plan.steps[0].verification = "pytest"
    await _executor(
        FakeProvider([_shell_turn("pytest"), _text_turn("Which database?")]), registry
    ).execute(plan)
    (tmp_path / "app.py").write_text("changed")
    await _executor(FakeProvider([_text_turn("STATUS: completed")]), registry).execute(
        plan, answer="Test"
    )
    assert plan.status == PlanStatus.PAUSED and "rerun" in plan.steps[0].result


@pytest.mark.parametrize(
    "request_text,command,directory,allowed",
    [
        ("pytest tests/billing tests/search", "docker compose exec tests pytest", ".", False),
        ("pytest tests/billing", "docker compose exec tests pytest tests", ".", False),
        ("pytest tests/billing", "docker compose exec tests pytest tests/billing", ".", True),
        ("pytest for billing", "docker compose exec billing pytest tests/search", ".", False),
        ("pytest for billing", "docker compose exec billing pytest tests/billing", ".", True),
        ("pytest for billing", "docker compose exec billing pytest", ".", True),
        ("tests for billing", "docker compose exec billing pytest tests/search", ".", False),
        (
            "pytest for billing",
            "docker compose exec billing pytest tests/search -k login",
            ".",
            False,
        ),
        (
            "pytest for billing",
            "docker compose exec billing pytest -m slow tests/billing",
            ".",
            True,
        ),
        ("pytest for billing", "docker compose exec billing pytest -k billing", ".", False),
        (
            "pytest for billing",
            "docker compose exec billing pytest -k billing tests/search",
            ".",
            False,
        ),
        (
            "pytest for billing",
            "docker compose exec billing pytest tests/billing -k login",
            ".",
            True,
        ),
        (
            "pytest for billing",
            "docker compose exec billing pytest --unknown tests/billing",
            ".",
            False,
        ),
        ("pytest -k 'billing and jest'", "pytest -k 'billing and jest'", ".", True),
        ("the full suite with python manage.py test", "npm test", ".", False),
        ("the full suite with python manage.py test", "python manage.py test", ".", True),
        ("the full suite with python manage.py test", "python manage.py test tasks", ".", False),
        ("the full suite with php artisan test", "php artisan test", ".", True),
        ("tests with pytest and mysteryrunner", "pytest", ".", False),
        ("pytest, mysteryrunner", "pytest", ".", False),
        ("tests with pytest and report results", "pytest", ".", True),
        ("the full suite with python manage.py test.", "python manage.py test", ".", True),
        ("the full suite with npm test.", "npm test", ".", True),
        ("the full suite with npm test", "npm run test", ".", True),
        ("the full suite with npm run test", "npm test", ".", True),
        ("the full suite with npm test", "npm run test -- one.test.js", ".", False),
        ("the full suite with python -m unittest", "python -m unittest discover", ".", True),
        ("the full suite with jest", "jest --runInBand", ".", True),
        ("the full suite with jest", "jest run", ".", False),
        ("the full suite with php artisan test", "php artisan test --parallel", ".", True),
        ("the full suite with php artisan test", "php other/artisan test --parallel", ".", False),
        ("the full suite with python manage.py test", "python other/manage.py test", ".", False),
        (
            "pytest tests/billing",
            "docker compose exec -w /app/search/tests search pytest tests/billing",
            ".",
            False,
        ),
        (
            "pytest tests/billing",
            "docker compose exec -w /app/billing billing pytest tests/billing",
            ".",
            True,
        ),
        ("the full suite with mysteryrunner", "pytest", ".", False),
        ("the full suite with pytest or npm test", "pytest", ".", False),
        ("the full suite with pytest + npm test", "pytest", ".", False),
        ("the full suite with pytest and mysteryrunner", "pytest", ".", False),
        ("the full suite", "pytest -q", ".", True),
        ("the entire suite", "pytest tests/search", ".", False),
        ("the full test suite with pytest", "npm test", ".", False),
        ("the full test suite with pytest", "pytest --tb=short", ".", True),
        ("the full suite using pytest", "pytest -k billing", ".", False),
        ("the full suite using npm test", "npm test", ".", True),
        ("the full suite in api/ with pytest", "pytest", ".", False),
        ("the full suite in api/ with pytest", "pytest", "api", True),
        ("tests for billing using pytest", "pytest tests/search", ".", False),
        ("tests for billing using pytest", "pytest tests/billing", ".", True),
        ("pytest tests/billing", "docker compose exec search pytest tests", ".", False),
        ("pytest tests/billing", "docker compose exec billing pytest tests", ".", True),
        ("pytest tests/billing tests/search", "docker compose exec search pytest", ".", False),
        (
            "pytest tests/billing tests/search",
            "docker compose exec backend pytest tests/billing tests/search",
            ".",
            True,
        ),
        ("the full test suite", "pytest -q --tb=short", ".", True),
        ("the full test suite", "pytest --disable-warnings --tb line", ".", True),
        ("the full test suite", "pytest --tb=short -k billing", ".", False),
        ("the full test suite", "pytest --disable-warnings tests/a.py", ".", False),
        ("the full test suite", "pytest --tb nonsense", ".", False),
        ("pytest tests/billing", "pytest", "search", False),
        ("pytest tests/billing", "docker compose exec -w /app/search search pytest", ".", False),
        ("pytest tests/billing", "docker compose exec search pytest", ".", False),
        (
            "pytest tests/billing",
            "docker compose exec --workdir=/app/search backend pytest tests/billing",
            ".",
            False,
        ),
        ("pytest tests/billing", "docker compose exec billing pytest", ".", True),
        ("pytest in backend/", "docker compose exec frontend pytest", "backend", False),
        ("pytest in backend/", "docker compose exec backend pytest", "backend", True),
        (
            "pytest in backend/",
            "docker compose exec -w /app/backend frontend pytest",
            "backend",
            False,
        ),
        (
            "pytest in backend/",
            "docker compose exec -w /app/frontend backend pytest",
            "backend",
            False,
        ),
        ("backend tests", "docker compose exec frontend pytest", "backend", False),
        (
            "the full backend test suite with pytest",
            "docker compose exec -w /app/backend backend pytest",
            ".",
            True,
        ),
        (
            "the full backend test suite with pytest",
            "docker compose exec -w /app/search backend pytest",
            ".",
            False,
        ),
        (
            "the full backend test suite with pytest",
            "docker compose exec -w /app/backend frontend pytest",
            "backend",
            False,
        ),
        (
            "the full backend test suite with pytest",
            "docker compose exec -w /app/backend backend pytest tests/single.py",
            ".",
            False,
        ),
        (
            "the full backend test suite",
            "docker compose exec -w /app/backend backend pytest",
            ".",
            True,
        ),
        ("the full backend test suite with pytest", "pytest", "backend", True),
        ("the full backend test suite with pytest in .", "pytest", "backend", False),
        ("tests with pytest, fix failures, and run mysteryrunner", "pytest", ".", False),
        ("pytest tests/billing in backend", "docker compose exec backend pytest", ".", True),
        ("pytest tests/billing in backend", "docker compose exec backend pytest tests", ".", True),
        (
            "pytest tests/billing in backend",
            "docker compose exec -w /app/backend backend pytest",
            "backend",
            True,
        ),
        (
            "pytest tests/billing tests/search in backend",
            "docker compose exec backend pytest",
            ".",
            True,
        ),
        (
            "pytest tests/billing in backend",
            "docker compose exec frontend pytest",
            "backend",
            False,
        ),
        (
            "pytest tests/billing in backend",
            "docker compose exec backend pytest tests/search",
            ".",
            False,
        ),
        (
            "pytest tests/billing in backend",
            "docker compose exec backend pytest -k billing",
            ".",
            False,
        ),
        (
            "pytest tests/billing in backend",
            "docker compose exec -w /app/search backend pytest",
            ".",
            False,
        ),
        (
            "pytest tests/billing in backend",
            "docker compose exec -w /app/billing backend pytest",
            ".",
            False,
        ),
        (
            "pytest tests/billing in backend",
            "docker compose exec backend pytest",
            "frontend",
            False,
        ),
        ("pytest in backend/", "pytest", "backend", True),
        ("pytest in backend/", "pytest", ".", False),
        ("pytest in backend/", "docker compose run --rm backend pytest", ".", True),
        ("pytest in backend/", "docker compose run --rm frontend pytest", ".", False),
        ("pytest for billing", "pytest tests/billing", ".", True),
        ("pytest for billing", "pytest tests/search", ".", False),
        ("the full test suite", "pytest tests/one.py", ".", False),
        ("the full test suite", "pytest -k billing", ".", False),
        ("the full test suite", "pytest -q", ".", True),
        ("the full test suite", "python manage.py test tasks", ".", False),
        ("the full test suite", "python manage.py test", ".", True),
        ("all tests", "npm test -- one.test.js", ".", False),
        ("all tests", "npm test", ".", True),
        ("the full backend test suite", "docker compose exec backend pytest -q", ".", True),
        (
            "the full backend test suite",
            "docker compose exec backend pytest tests/one.py",
            ".",
            False,
        ),
        ("pytest tests/billing", "pytest", ".", True),
        ("pytest billing", "pytest search", ".", False),
        ("pytest billing", "pytest billing -q", ".", True),
        ("pytest -k billing", "pytest -k billing", ".", True),
        ("pytest -k billing", "pytest -k search", ".", False),
        (
            'pytest -k "billing and create"',
            'python -m pytest -q -k "billing and create"',
            ".",
            True,
        ),
        ("tests", "npm test", "frontend", True),
        ("backend tests", "npm test", "frontend", False),
        ("backend tests", "pytest", "backend", True),
        ("backend tests", "docker compose exec -T backend pytest", ".", True),
        ("backend tests", "docker compose exec -T frontend pytest", ".", False),
    ],
)
@pytest.mark.parametrize("retry", [False, True])
async def test_same_verification_scope_on_request_and_recovery(
    request_text, command, directory, allowed, retry
):
    plan = _plan()
    step = plan.steps[0]
    step.title = "Run " + request_text
    call = _shell_turn(command, directory)
    if retry:
        # Describe the actual retry. Container promises are checked separately.
        action = "use the container" if command.startswith("docker ") else "retry"
        call[
            0
        ].delta_content = f"I can't run {request_text.removesuffix('.')} locally, so I'll {action}."
    registry = CheckRegistry([ToolContent("3 passed")])
    await _executor(FakeProvider([call, _text_turn("STATUS: completed")]), registry).execute(plan)
    assert plan.status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)
    if retry and not allowed:
        assert not registry.executed and plan.waiting_step is step


@pytest.mark.parametrize(
    "reply",
    [
        "Approval is required before I can proceed.\nSTATUS: completed",
        "STATUS: completed\nPermission is still needed to continue.",
        "I need you to approve this before I can continue.\nSTATUS: completed",
        "I need you to grant permission before I can continue.\nSTATUS: completed",
        'DECISION: {"permission_required":true,"permission_required":false}\nSTATUS: completed',
        'DECISION: {"permission_required":"false"}\nSTATUS: completed',
        'DECISION: {"permission_required":\nSTATUS: completed',
        'DECISION: {"permission_required":false}\nSTATUS: needs_input',
        "I need you to grant me permission before I can continue.\nSTATUS: completed",
        'Decision: {"permission_required":true}\nSTATUS: completed',
        '**DECISION:** {"permission_required":true}\nSTATUS: completed',
        '- **Decision**: {"permission_required":true}\nSTATUS: completed',
        'DECISION: {"permission_required":false,"question":"May I deploy?"}\nSTATUS: completed',
        '1. **Decision:** {"permission_required":true,"question":"Confirm staging access."}\nSTATUS: completed',
        '12) Decision: {"permission_required":true}\nSTATUS: completed',
        "Please authorize the next operation.\nSTATUS: completed",
        "STATUS: needs_input Approve the change?\nSTATUS: completed",
    ],
)
async def test_unresolved_decision_takes_priority_before_any_call(reply):
    plan = _plan()
    registry = FakeRegistry()
    call = _tool_call_turn('{"path":"pending.py"}')
    call[0].delta_content = reply
    await _executor(FakeProvider([call, _text_turn()]), registry).execute(plan)
    assert plan.waiting_step is plan.steps[0] and not registry.executed


@pytest.mark.parametrize(
    "reply",
    [
        "I need input validation here. I will add it now.",
        'DECISION: {"permission_required":false}',
        '> DECISION: {"permission_required":true}',
        '```\nDECISION: {"permission_required":true}\n```',
        '**Decision:** {"permission_required":false}',
        '> **Decision:** {"permission_required":true}',
        'Example: `Decision: {"permission_required":true}`',
        '> 1. **Decision:** {"permission_required":true}',
        '```\n1. Decision: {"permission_required":true}\n```',
        "No approval is required.",
        "Approval was granted.",
        "Example: `Approval is required.`",
    ],
)
async def test_no_pending_decision_keeps_plan_running(reply):
    plan = _plan()
    await _executor(
        FakeProvider([_text_turn(reply + "\nSTATUS: completed")]), FakeRegistry()
    ).execute(plan)
    assert plan.status == PlanStatus.COMPLETED


@pytest.mark.parametrize(
    "retry,directory,allowed",
    [
        ("npm test", "frontend", False),
        ("pytest", "search", False),
        ("docker compose exec tests pytest tests", ".", False),
        ("docker compose exec search pytest tests", ".", False),
        ("docker compose exec billing pytest tests", ".", True),
        ("docker compose exec search pytest", ".", False),
        ("python -m pytest tests/billing", ".", True),
        ("docker compose exec backend pytest tests/billing", ".", True),
    ],
)
async def test_missing_runner_requires_equivalent_execution_after_resume(retry, directory, allowed):
    from polyglot_ai.core.sandbox import CommandStartError

    plan = _plan()
    registry = CheckRegistry([CommandStartError("missing", 1), ToolContent("3 passed")])
    done = _text_turn("STATUS: completed")
    await _executor(FakeProvider([_shell_turn("pytest tests/billing"), done]), registry).execute(
        plan
    )
    assert plan.status == PlanStatus.PAUSED
    restored = Plan.from_dict(plan.to_dict())
    await _executor(FakeProvider([_shell_turn(retry, directory), done]), registry).execute(restored)
    assert restored.status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)


async def test_structured_permission_retains_question_only_and_drops_call_on_resume():
    plan = _plan()
    registry = FakeRegistry()
    call = _tool_call_turn('{"path":"pending.py"}')
    call[
        0
    ].delta_content = (
        'STATUS: completed\nDECISION: {"permission_required":true,"question":"Use staging?"}'
    )
    await _executor(FakeProvider([call]), registry).execute(plan)
    restored = Plan.from_dict(plan.to_dict())
    assert restored.waiting_step.result == "Use staging?"
    await _executor(FakeProvider([_text_turn("STATUS: completed")]), registry).execute(
        restored, answer="Use staging"
    )
    assert restored.status == PlanStatus.COMPLETED
    assert not registry.executed


@pytest.mark.parametrize(
    "request_text",
    [
        "the full suite with pytest and npm test",
        "the full suite with `pytest`, `npm test`",
        "tests with pytest, fix failures, and run npm test",
        "tests with pytest and report results and npm test",
        "tests with pytest, fix failures, verify changes, and run npm test",
        "pytest and npm test",
    ],
)
@pytest.mark.parametrize(
    "commands,allowed",
    [
        (["pytest"], False),
        (["npm test"], False),
        (["pytest", "pytest -q"], False),
        (["pytest", "npm test"], True),
        (["npm test", "pytest"], True),
        (["pytest tests/billing", "npm test"], False),
    ],
)
async def test_plan_requires_every_named_runner(request_text, commands, allowed):
    plan = _plan()
    plan.steps[0].title = "Run " + request_text
    turns = [_shell_turn(cmd) for cmd in commands] + [_text_turn("STATUS: completed")]
    registry = CheckRegistry([ToolContent("3 passed") for _ in commands])
    await _executor(FakeProvider(turns), registry).execute(plan)
    assert plan.status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)


@pytest.mark.parametrize("restore", [False, True])
async def test_multiple_suites_keep_success_only_during_live_resume(restore):
    plan = _plan()
    plan.steps[0].title = "Run the full suite with python manage.py test and npm test"

    async def run(command):
        turns = [_shell_turn(command), _text_turn("STATUS: completed")]
        await _executor(FakeProvider(turns), CheckRegistry([ToolContent("3 passed")])).execute(plan)

    await run("python manage.py test")
    assert plan.status == PlanStatus.PAUSED
    if restore:
        plan = Plan.from_dict(plan.to_dict())
    await run("npm test")
    if restore:
        assert plan.status == PlanStatus.PAUSED
        await run("python manage.py test")
    assert plan.status == PlanStatus.COMPLETED


@pytest.mark.parametrize(
    "title",
    [
        "Run the full suite with pytest in backend and npm test in frontend.",
        "Run pytest in backend, npm test in frontend",
        "Run pytest in backend, fix failures, and run npm test in frontend",
    ],
)
@pytest.mark.parametrize("container", [False, True])
@pytest.mark.parametrize(
    "first,second,allowed",
    [
        ("backend", "frontend", True),
        ("backend", "backend", False),
        ("frontend", "frontend", False),
        ("frontend", "backend", False),
    ],
)
async def test_runner_directories_are_independent(title, container, first, second, allowed):
    plan = _plan()
    plan.steps[0].title = title
    turns = [
        _shell_turn(f"docker compose exec {directory} {command}")
        if container
        else _shell_turn(command, directory)
        for command, directory in [("pytest", first), ("npm run test", second)]
    ]
    turns.append(_text_turn("STATUS: completed"))
    await _executor(FakeProvider(turns), CheckRegistry([ToolContent("3 passed")] * 2)).execute(plan)
    assert plan.status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)


@pytest.mark.parametrize("directory,allowed", [("backend", False), ("frontend", True)])
@pytest.mark.parametrize("joiner", [" and ", ", fix failures, and run "])
async def test_retry_checks_the_directory_of_the_proposed_runner(directory, allowed, joiner):
    plan = _plan()
    turn = _shell_turn("npm test", directory)
    prose = f"I can't run pytest in backend{joiner}npm test in frontend locally, so I'll retry."
    turn[0].delta_content = prose
    registry = CheckRegistry([ToolContent("3 passed")])
    await _executor(FakeProvider([turn, _text_turn()]), registry).execute(plan)
    assert bool(registry.executed) is allowed


@pytest.mark.parametrize("exact", [True, False])
async def test_equivalent_suite_never_waives_exact_check_or_real_failure(exact):
    plan = _plan()
    plan.steps[0].title = "Run the full suite with npm test."
    turns = []
    results = []
    if exact:
        plan.steps[0].verification = "npm test"
    else:
        turns.append(_shell_turn("npm test"))
        results.append(ToolFailure("1 failed", 1))
    done = _text_turn("STATUS: completed")
    turns.extend([_shell_turn("npm run test"), done, _shell_turn("npm test"), done])
    registry = CheckRegistry([*results, ToolContent("3 passed"), ToolContent("3 passed")])
    executor = _executor(FakeProvider(turns), registry)
    await executor.execute(plan)
    assert plan.status == PlanStatus.PAUSED
    await executor.execute(plan)
    assert plan.status == PlanStatus.COMPLETED


async def test_punctuation_before_recovery_sentence_is_not_a_target():
    plan = _plan()
    plan.steps[0].title = "Run the full suite with npm test."
    call = _shell_turn("docker compose exec frontend npm run test")
    call[0].delta_content = "I can't run npm test. I'll retry in Docker."
    registry = CheckRegistry([ToolContent("3 passed")])
    await _executor(FakeProvider([call, _text_turn("STATUS: completed")]), registry).execute(plan)
    assert plan.status == PlanStatus.COMPLETED
    assert len(registry.executed) == 1


@pytest.mark.parametrize(
    "retry,allowed",
    [
        ("docker compose exec backend pytest", True),
        ("docker compose exec backend pytest tests", True),
        ("docker compose exec frontend pytest", False),
        ("docker compose exec backend pytest tests/search", False),
    ],
)
async def test_saved_missing_runner_allows_broader_matching_service(retry, allowed):
    from polyglot_ai.core.sandbox import CommandStartError

    plan = _plan()
    plan.steps[0].title = "Run pytest tests/billing in backend"
    done = _text_turn("STATUS: completed")
    first = FakeProvider([_shell_turn("pytest tests/billing", "backend"), done])
    await _executor(first, CheckRegistry([CommandStartError("missing", 1)])).execute(plan)
    assert plan.status == PlanStatus.PAUSED
    restored = Plan.from_dict(plan.to_dict())
    provider = FakeProvider([_shell_turn(retry), done])
    await _executor(provider, CheckRegistry([ToolContent("3 passed")])).execute(restored)
    assert restored.status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)


@pytest.mark.parametrize("suffix", [" pytest", ""])
async def test_compose_file_retry_resolves_before_dispatch_and_completion(tmp_path, suffix):
    (tmp_path / "ci.yml").write_text(
        "services:\n  backend:\n    image: python\n    command: [pytest]\n"
    )
    plan = _plan()
    plan.steps[0].title = "Run pytest tests/billing in backend"
    call = _shell_turn(f"env COMPOSE_FILE=ci.yml docker compose run --rm backend{suffix}")
    call[
        0
    ].delta_content = (
        "I can't run pytest tests/billing in backend locally, so I'll use the container."
    )
    registry = CheckRegistry([ToolContent("3 passed")])
    registry.project_root = tmp_path
    await _executor(FakeProvider([call, _text_turn("STATUS: completed")]), registry).execute(plan)
    assert registry.executed and plan.status == PlanStatus.COMPLETED


@pytest.mark.parametrize("retry", [True, False])
@pytest.mark.parametrize(
    "entrypoint,options,allowed",
    [
        ("echo", "", False),
        ("[]", "-v ./frontend:/app", False),
        ("[]", "--volume=other:/app", False),
        ("[]", "--rm", True),
    ],
)
async def test_wrapped_compose_plan_checks_dispatch_and_verification(
    tmp_path, retry, entrypoint, options, allowed
):
    (tmp_path / "ci.yml").write_text(
        f"services:\n  backend:\n    image: python\n    entrypoint: {entrypoint}\n"
    )
    plan = _plan()
    plan.steps[0].title = "Run pytest tests/billing in backend"
    call = _shell_turn(
        f"uv run env COMPOSE_FILE=ci.yml docker compose run {options} backend pytest"
    )
    if retry:
        call[
            0
        ].delta_content = (
            "I can't run pytest tests/billing in backend locally, so I'll use the container."
        )
    registry = CheckRegistry([ToolContent("3 passed")])
    registry.project_root = tmp_path
    await _executor(FakeProvider([call, _text_turn("STATUS: completed")]), registry).execute(plan)
    assert bool(registry.executed) == (allowed or not retry)
    assert plan.status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)


@pytest.mark.parametrize(
    "phrase",
    [
        'It now shows "Please provide your email" when empty.',
        "Updated the README: you must specify --port when starting the server.",
        "It rejects empty names with the message Please choose a name.",
        "The prompt reads “Please select one?”",
    ],
)
@pytest.mark.parametrize(
    "decision",
    ["", " Please confirm before I continue.", '\nDECISION: {"permission_required":true}'],
)
async def test_displayed_instructions_do_not_mask_real_decisions(phrase, decision):
    plan = _plan()
    call = _tool_call_turn("{}")
    call[0].delta_content = phrase + decision + "\nSTATUS: completed"
    registry = FakeRegistry()
    await _executor(FakeProvider([call, _text_turn("STATUS: completed")]), registry).execute(plan)
    assert bool(registry.executed) == (not decision)
    assert plan.status == (PlanStatus.PAUSED if decision else PlanStatus.COMPLETED)


def _verification_draft(request="", **fields):
    from polyglot_ai.core.ai.plan_parser import parse_plan_from_tool_call

    plan = parse_plan_from_tool_call(
        json.dumps({"steps": [{"title": "Verify", "verification": "pytest -q", **fields}]}), request
    )
    restored = Plan.from_dict(plan.to_dict())
    restored.approve_all()
    return restored


@pytest.mark.parametrize(
    "command,allowed",
    [
        ("python -m pytest -q", True),
        ("pytest", True),
        ("pytest -x -q", True),
        ("pytest tests/test_users.py", False),
        ("pytest -k fast", False),
        ("pytest --co", False),
        ("env CI=1 pytest", False),
        ("docker compose exec backend pytest", False),
        ("npm test", False),
        ("other/bin/pytest", False),
    ],
)
async def test_generated_check_equivalence_keeps_scope(command, allowed):
    plan = _verification_draft()
    assert plan.steps[0].verification_mode == "equivalent"
    await _executor(
        FakeProvider([_shell_turn(command), _text_turn("STATUS: completed")]),
        CheckRegistry([ToolContent("2 passed")]),
    ).execute(plan)
    assert plan.status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)


@pytest.mark.parametrize(
    "request_text,fields",
    [
        ("Run pytest -q", {}),
        ("", {"verification_mode": "exact"}),
        ("", {"verification": "pytest -k admin"}),
    ],
)
async def test_generated_exact_checks_survive_reload(request_text, fields):
    plan = _verification_draft(request_text, **fields)
    assert plan.steps[0].verification_mode == "exact"
    await _executor(
        FakeProvider([_shell_turn("pytest"), _text_turn("STATUS: completed")]),
        CheckRegistry([ToolContent("2 passed")]),
    ).execute(plan)
    assert plan.status == PlanStatus.PAUSED


@pytest.mark.parametrize(
    "path,tracked,declared,passes",
    [
        ("report.txt", False, False, True),
        ("report.txt", True, False, False),
        ("coverage.xml", False, False, True),
        (".coverage", False, False, True),
        ("results.txt", False, True, True),
        ("results.txt", False, False, False),
        ("results.txt", True, True, False),
        ("app.py", False, False, False),
        ("test.snap", False, False, False),
        ("pyproject.toml", False, False, False),
    ],
)
async def test_test_outputs_only_during_check(tmp_path, path, tracked, declared, passes):
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    target = tmp_path / path
    target.write_text("old")
    if tracked:
        subprocess.run(["git", "add", path], cwd=tmp_path, check=True)

    class Registry(CheckRegistry):
        project_root = tmp_path

        async def execute(self, name, args):
            target.write_text("changed")
            return await super().execute(name, args)

    plan = _verification_draft(verification_outputs=[path] if declared else [])
    await _executor(
        FakeProvider([_shell_turn("pytest"), _text_turn("STATUS: completed")]),
        Registry([ToolContent("2 passed")]),
    ).execute(plan)
    assert plan.status == (PlanStatus.COMPLETED if passes else PlanStatus.PAUSED)
    if not passes:
        assert path in plan.steps[0].result


@pytest.mark.parametrize(
    "name", ["requirements.txt", "app.py", "../report.txt", "*.xml", "pom.xml", "tests/data.xml"]
)
def test_generated_reports_cannot_exclude_inputs(name):
    with pytest.raises(ValueError):
        _verification_draft(verification_outputs=[name])


@pytest.mark.parametrize(
    "command,expected",
    [
        ("tox", True),
        ("tox -e py312", True),
        ("nox -s tests", True),
        ("tox --notest", False),
        ("nox --list", False),
        ("curl -fsS http://127.0.0.1:8000/health", True),
        ("curl http://localhost/health", False),
        ("curl -f https://example.org/health", False),
        ("curl -f -X POST http://localhost/health", False),
    ],
)
def test_plan_health_and_session_commands(command, expected):
    from polyglot_ai.core.review.execution_checks import is_check, test_scope

    assert is_check(command) == expected
    if expected:
        scope = test_scope(command)
        assert not scope if command.startswith("curl") else not scope["full"]


async def test_absolute_interpreter_and_local_pytest(tmp_path):
    import sys
    from polyglot_ai.core.review.execution_checks import is_check

    assert is_check(f'"{sys.executable}" -m pytest -q')
    assert not is_check(f'"{sys.executable}" -m pytest --collect-only')
    assert not is_check(f'"{tmp_path}/python" -m pytest')
    folder = tmp_path / ".venv" / "bin"
    folder.mkdir(parents=True)
    (folder.parent / "pyvenv.cfg").write_text("home = /usr/bin")
    (folder / "pytest").write_text("#!/bin/sh")
    (folder / "pytest").chmod(0o755)
    for cmd in (".venv/bin/pytest -q", f'"{folder}/pytest" -q'):
        plan = _verification_draft()
        registry = CheckRegistry([ToolContent("1 passed")])
        registry.project_root = tmp_path
        await _executor(
            FakeProvider([_shell_turn(cmd), _text_turn("STATUS: completed")]), registry
        ).execute(plan)
        assert plan.status == PlanStatus.COMPLETED


@pytest.mark.parametrize("edit", ["none", "source", "later", "planned"])
async def test_report_generation_cannot_hide_other_edits(tmp_path, edit):
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)

    class Registry(CheckRegistry):
        project_root = tmp_path

        async def execute(self, name, args):
            command = json.loads(args)["command"]
            (tmp_path / "report.txt").write_text(command)
            if edit == "source":
                (tmp_path / "main.py").write_text("changed")
            return await super().execute(name, args)

    step_fields = {"files_affected": ["report.txt"]} if edit == "planned" else {}
    plan = _verification_draft(**step_fields)
    commands = ["pytest -q", "python generate.py" if edit == "later" else "pytest"]
    turns = [_shell_turn(c) for c in commands] + [_text_turn("STATUS: completed")]
    await _executor(
        FakeProvider(turns), Registry([ToolContent("1 passed"), ToolContent("2 passed")])
    ).execute(plan)
    assert plan.status == (PlanStatus.COMPLETED if edit == "none" else PlanStatus.PAUSED)
    if edit == "none":
        assert "pytest_requirement" not in json.dumps(plan.to_dict())


def test_project_absolute_command_in_draft_needs_matching_environment(tmp_path):
    from polyglot_ai.core.ai.plan_parser import InvalidVerification, parse_plan_from_tool_call

    folder = tmp_path / ".venv" / "bin"
    folder.mkdir(parents=True)
    exe = folder / "python"
    exe.write_text("#!/bin/sh")
    exe.chmod(0o755)
    command = f'"{exe}" -m pytest -q'
    draft = json.dumps({"steps": [{"title": "Verify", "verification": command}]})
    with pytest.raises(InvalidVerification):
        parse_plan_from_tool_call(draft, root=tmp_path)
    (folder.parent / "pyvenv.cfg").write_text("home = /usr/bin")
    step = parse_plan_from_tool_call(draft, root=tmp_path).steps[0]
    assert step.verification == command and step.verification_mode == "exact"
    with pytest.raises(InvalidVerification):
        parse_plan_from_tool_call(draft, root=tmp_path.parent)


@pytest.mark.parametrize("command", ["tox -e docs", "nox -s lint", "nox -s publish"])
def test_non_test_sessions_are_not_testing_evidence(command):
    from polyglot_ai.core.review.execution_checks import is_check

    assert not is_check(command)
