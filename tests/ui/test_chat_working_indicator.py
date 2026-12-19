"""The line at the end of the transcript that says the AI is still at work.

A run in Agent mode is mostly silence: the model thinking between tool
calls, a command running, a file being composed. The transcript used to
end at the last tool result with nothing after it, so a run in progress
looked the same as one that had finished or hung. The only status was a
small still line under the input box.

Pinned here: the line is there for the whole run and gone when the run
ends, however it ends; it names each phase and counts its seconds; and
while the run waits for the user's approval it says so and stops moving.
"""

from __future__ import annotations

import asyncio

import pytest

from polyglot_ai.core.ai.models import Conversation, Message, StreamChunk
from polyglot_ai.ui.panels.chat_panel import ChatPanel
from polyglot_ai.ui.panels.chat_transcript import WorkingIndicator, format_elapsed
from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return _Clock()


@pytest.fixture
def line(qtbot, clock):
    widget = WorkingIndicator(clock=clock)
    widget.resize(480, 40)  # Leave room for ordinary phase names as they change.
    qtbot.addWidget(widget)
    return widget


# ── The line itself ─────────────────────────────────────────────────


def test_nothing_is_shown_until_a_run_starts(line):
    assert line.isHidden()
    assert not line.active
    assert not line.animating


def test_a_phase_is_named_and_the_dots_move(line):
    line.show_phase("Running command...")

    assert not line.isHidden()
    assert line.text.text() == "Running command..."
    assert line.animating
    before = line.dots.text()
    line._tick()
    assert line.dots.text() != before


def test_a_phase_that_has_just_begun_shows_no_time(line, clock):
    line.show_phase("Reading file...")
    clock.now += 1
    line._tick()

    assert line.note.isHidden()


def test_the_seconds_are_counted_once_a_phase_runs_on(line, clock):
    line.show_phase("Running command...")
    clock.now += 12
    line._tick()

    assert line.note.text() == "12s"
    assert not line.note.isHidden()


def test_reporting_the_same_phase_again_keeps_the_count(line, clock):
    line.show_phase("Writing...")
    clock.now += 5
    line.show_phase("Writing...")
    clock.now += 5
    line._tick()

    assert line.note.text() == "10s"


def test_a_new_phase_starts_its_own_count(line, clock):
    line.show_phase("Running command...")
    clock.now += 40
    line.show_phase("Analyzing results...", "round 2 of 50")

    assert line.note.text() == "round 2 of 50"
    clock.now += 3
    line._tick()
    assert line.note.text() == "round 2 of 50 · 3s"


def test_waiting_on_the_user_holds_still_and_counts_nothing(line, clock):
    line.show_phase("Running command...")
    line.show_phase("Waiting for your approval", waiting_on_user=True)
    clock.now += 90
    line._draw()

    assert line.waiting_on_user
    assert not line.animating
    assert line.text.text() == "Waiting for your approval"
    assert line.note.isHidden()


def test_work_resumes_after_the_user_answers(line, clock):
    line.show_phase("Waiting for your approval", waiting_on_user=True)
    clock.now += 90
    line.show_phase("Running command...")
    clock.now += 2
    line._tick()

    assert line.animating
    assert not line.waiting_on_user
    assert line.note.text() == "2s"


def test_the_end_of_a_run_removes_the_line(line):
    line.show_phase("Writing...")
    line.finish()

    assert line.isHidden()
    assert not line.active
    assert not line.animating


def test_an_empty_phase_ends_the_run(line):
    line.show_phase("Writing...")
    line.show_phase("")

    assert line.isHidden()
    assert not line.animating


@pytest.mark.parametrize(
    ("seconds", "shown"),
    [(0, "0s"), (7.9, "7s"), (59, "59s"), (60, "1m 00s"), (65, "1m 05s"), (754, "12m 34s")],
)
def test_time_is_written_briefly(seconds, shown):
    assert format_elapsed(seconds) == shown


# ── In the chat panel ───────────────────────────────────────────────


@pytest.fixture
def panel(qtbot):
    p = ChatPanel()
    qtbot.addWidget(p)
    p.show()
    return p


def test_the_line_sits_under_the_messages_and_is_not_one_of_them(panel):
    layout = panel._message_layout
    members = [layout.itemAt(i).widget() for i in range(layout.count())]

    assert panel._working not in members
    body = panel._scroll.widget()
    assert panel._working.parent() is body
    assert panel._message_widget.parent() is body
    assert body.layout().indexOf(panel._working) > body.layout().indexOf(panel._message_widget)


def test_it_stays_under_messages_added_during_a_run(panel, qtbot):
    panel._set_streaming_ui(True)
    panel._add_message_widget("assistant", "line\n" * 30)
    panel._add_tool_activity("Ran command", '{"command": "ls"}', "ok", 0.1)
    qtbot.wait(50)

    last = panel._message_layout.itemAt(panel._message_layout.count() - 1).widget()
    bottom_of_messages = last.mapTo(panel._scroll.widget(), last.rect().bottomLeft()).y()
    assert panel._working.y() >= bottom_of_messages
    panel._set_streaming_ui(False)


def test_a_run_shows_the_line_and_its_end_removes_it(panel):
    assert panel._working.isHidden()

    panel._set_streaming_ui(True)
    assert not panel._working.isHidden()
    assert panel._working.phase == "Thinking..."
    assert panel._working.animating

    panel._set_streaming_ui(False)
    assert panel._working.isHidden()
    assert not panel._working.animating


def test_the_label_under_the_input_says_the_same(panel):
    panel._set_streaming_ui(True)
    panel._set_agent_status("Analyzing results...", "round 3 of 50")

    assert panel._agent_status_label.text() == "⏳ Analyzing results... (round 3 of 50)"
    assert not panel._agent_status_label.isHidden()

    panel._set_agent_status("Waiting for your approval", waiting_on_user=True)
    assert panel._agent_status_label.text() == "⏳ Waiting for your approval"

    panel._set_streaming_ui(False)
    assert panel._agent_status_label.isHidden()


def test_a_status_repeated_on_every_chunk_is_drawn_once(panel, monkeypatch):
    drawn: list[str] = []
    real = panel._working.show_phase

    def spy(phase, *args, **kwargs):
        drawn.append(phase)
        real(phase, *args, **kwargs)

    monkeypatch.setattr(panel._working, "show_phase", spy)
    for _ in range(50):
        panel._show_stream_progress(StreamChunk(delta_content="word "))

    assert drawn == ["Writing..."]


@pytest.mark.parametrize(
    ("chunk", "phase"),
    [
        (StreamChunk(delta_content="Here is"), "Writing..."),
        (StreamChunk(delta_reasoning="Let me see"), "Thinking..."),
        (
            StreamChunk(tool_calls=[{"index": 0, "function": {"arguments": '{"pa'}}]),
            "Preparing the next step...",
        ),
    ],
    ids=["text", "reasoning", "tool-call"],
)
def test_what_the_model_is_sending_is_named(panel, chunk, phase):
    panel._set_streaming_ui(True)
    panel._set_agent_status("Analyzing results...")
    panel._show_stream_progress(chunk)

    assert panel._working.phase == phase
    panel._set_streaming_ui(False)


def test_a_chunk_with_nothing_to_show_leaves_the_phase_alone(panel):
    panel._set_streaming_ui(True)
    panel._set_agent_status("Analyzing results...", "round 1 of 200")
    panel._show_stream_progress(StreamChunk(usage={"total_tokens": 5}))

    assert panel._working.phase == "Analyzing results..."
    panel._set_streaming_ui(False)


# ── A whole run ─────────────────────────────────────────────────────


class _Gate:
    """A point a fake provider or tool stops at until the test lets it go."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self.open = asyncio.Event()

    async def wait(self) -> None:
        self.reached.set()
        await self.open.wait()


class _Provider:
    """First turn: one command to run. Second turn: a text answer."""

    display_name = "Anthropic"

    def __init__(self, fail: bool = False) -> None:
        self.first = _Gate()
        self.second = _Gate()
        self.answer = _Gate()
        self.fail = fail
        self.turns = 0

    async def stream_chat(self, *, messages, model, tools=None, system_prompt=None, **kwargs):
        self.turns += 1
        if self.turns == 1:
            await self.first.wait()
            if self.fail:
                raise RuntimeError("provider is down")
            yield StreamChunk(
                tool_calls=[
                    {
                        "index": 0,
                        "id": "call_1",
                        "function": {"name": "shell_exec", "arguments": '{"command": "ls"}'},
                    }
                ],
                finish_reason="tool_calls",
            )
            return
        await self.second.wait()
        yield StreamChunk(delta_content="Two files.")
        await self.answer.wait()
        yield StreamChunk(delta_content=" Done.", finish_reason="stop")


class _Registry:
    def __init__(self, ask: bool = False) -> None:
        self.ask = ask
        self.tool = _Gate()

    def needs_approval(self, name, args=None):
        return self.ask

    def is_auto_approved(self, name, args=None):
        return not self.ask

    async def execute(self, name, arguments):
        await self.tool.wait()
        return "a.py\nb.py"


class _ProviderManager:
    def __init__(self, provider):
        self._provider = provider

    def get_provider_for_model(self, full_id):
        return self._provider, "claude-x"


def _run_panel(qtbot, provider, registry):
    panel = ChatPanel()
    qtbot.addWidget(panel)
    panel.show()
    panel._db = None
    panel._provider_manager = _ProviderManager(provider)
    panel._tool_registry = registry
    panel._tools = []
    panel._mcp_client = None
    panel._context_builder = None
    panel._get_selected_model = lambda: ("anthropic:claude-x", "Claude X")
    conversation = Conversation(title="t", model="anthropic:claude-x")
    conversation.messages.append(Message(role="user", content="list files"))
    panel._current_conversation = conversation
    return panel


async def _reach(gate: _Gate) -> None:
    await asyncio.wait_for(gate.reached.wait(), timeout=5)


async def _until(condition) -> None:
    """Let the run go on until ``condition`` holds (qtbot's wait would stop it)."""
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the run never got there")


def _state(panel) -> tuple[str, str, bool, bool]:
    line = panel._working
    return (line.phase, line._detail, not line.isHidden(), line.animating)


@pytest.mark.asyncio
async def test_every_silent_stretch_of_a_run_is_named(qtbot):
    provider, registry = _Provider(), _Registry()
    panel = _run_panel(qtbot, provider, registry)
    task = asyncio.ensure_future(panel._stream_response())

    # Waiting for the model's first word.
    await _reach(provider.first)
    assert _state(panel) == ("Thinking...", "", True, True)

    # The command is running.
    provider.first.open.set()
    await _reach(registry.tool)
    assert _state(panel) == ("Running command...", "", True, True)

    # The model has the result and has not answered yet: the stretch in
    # which the transcript used to end at "1 tool call" with nothing after.
    registry.tool.open.set()
    await _reach(provider.second)
    assert _state(panel) == ("Analyzing results...", "round 1 of 200", True, True)

    # The answer is being written.
    provider.second.open.set()
    await _reach(provider.answer)
    assert _state(panel) == ("Writing...", "round 1 of 200", True, True)

    # Done: the line goes, and so does the label under the input.
    provider.answer.open.set()
    await asyncio.wait_for(task, timeout=5)
    assert _state(panel) == ("", "", False, False)
    assert panel._agent_status_label.isHidden()


@pytest.mark.asyncio
async def test_waiting_for_approval_says_whose_turn_it_is(qtbot):
    provider, registry = _Provider(), _Registry(ask=True)
    panel = _run_panel(qtbot, provider, registry)
    task = asyncio.ensure_future(panel._stream_response())
    provider.first.open.set()

    def card():
        return panel.findChild(InlineApprovalCard)

    await _until(lambda: panel._working.waiting_on_user)
    assert card() is not None
    # The command has not started, so nothing may say it is running.
    assert _state(panel) == ("Waiting for your approval", "", True, False)
    assert panel._working.waiting_on_user
    assert panel._agent_status_label.text() == "⏳ Waiting for your approval"
    assert not registry.tool.reached.is_set()

    card().decided.emit(True)
    await _reach(registry.tool)
    assert _state(panel) == ("Running command...", "", True, True)

    registry.tool.open.set()
    provider.second.open.set()
    provider.answer.open.set()
    await asyncio.wait_for(task, timeout=5)
    assert panel._working.isHidden()


@pytest.mark.asyncio
async def test_stopping_a_run_removes_the_line(qtbot):
    provider, registry = _Provider(), _Registry()
    panel = _run_panel(qtbot, provider, registry)
    task = asyncio.ensure_future(panel._stream_response())
    provider.first.open.set()
    await _reach(registry.tool)

    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert _state(panel) == ("", "", False, False)


@pytest.mark.asyncio
async def test_stopping_while_approval_is_awaited_removes_the_line(qtbot):
    provider, registry = _Provider(), _Registry(ask=True)
    panel = _run_panel(qtbot, provider, registry)
    task = asyncio.ensure_future(panel._stream_response())
    provider.first.open.set()
    await _until(lambda: panel._working.waiting_on_user)

    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert _state(panel) == ("", "", False, False)


@pytest.mark.asyncio
async def test_a_failed_request_removes_the_line(qtbot):
    provider, registry = _Provider(fail=True), _Registry()
    panel = _run_panel(qtbot, provider, registry)
    task = asyncio.ensure_future(panel._stream_response())
    await _reach(provider.first)
    assert panel._working.phase == "Thinking..."

    provider.first.open.set()
    await asyncio.wait_for(task, timeout=5)

    assert _state(panel) == ("", "", False, False)


def _settled_width(panel, qtbot) -> int:
    """The panel's width once its layout has stopped moving.

    A fixed short wait measured too early on a busy machine: the panel
    was still growing to its minimum, and that growth was then blamed on
    the status text.
    """
    width = -1
    for _ in range(50):
        qtbot.wait(30)
        if panel.width() == width:
            break
        width = panel.width()
    return width


def test_long_tool_keeps_timer_visible_and_does_not_expand_chat(panel, qtbot):
    panel.resize(420, 600)
    panel._set_streaming_ui(True)
    width = _settled_width(panel, qtbot)
    minimum = panel.minimumSizeHint().width()
    phase = "Running mcp_" + "project_management_" * 12 + "search..."
    panel._set_agent_status(phase, "round 12 of 50")
    line = panel._working
    line._since -= 75
    line._tick()

    assert _settled_width(panel, qtbot) == width
    assert panel.minimumSizeHint().width() <= minimum
    assert panel._scroll.widget().width() <= panel._scroll.viewport().width()
    for label in (line.text, panel._agent_status_label):
        assert "…" in label.text()
        assert phase in label.toolTip()
        assert label.fontMetrics().horizontalAdvance(label.text()) <= label.contentsRect().width()
    assert "1m " in line.note.text()
    assert line.note.geometry().right() < line.width()
    assert line.note.width() >= line.note.sizeHint().width()
    panel._set_streaming_ui(False)


def test_phase_elision_tracks_resize(line, qtbot):
    phase = "Running mcp_project_management_search_repositories..."
    line.resize(230, 40)
    line.show_phase(phase)
    qtbot.wait(20)
    assert "…" in line.text.text() and line.text.toolTip() == phase
    line.resize(800, 40)
    qtbot.wait(20)
    assert line.text.text() == phase
