"""Tests for ``PlanExecutor`` — plan-step execution with tool calling."""

import json

import pytest

from polyglot_ai.core.ai.models import StreamChunk
from polyglot_ai.core.ai.plan_executor import (
    EVT_PLAN_DONE,
    EVT_PLAN_STEP_COMPLETED,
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
