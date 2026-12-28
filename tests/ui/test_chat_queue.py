"""Messages sent while the AI is still working (``chat_queue``)."""

from __future__ import annotations

import asyncio

import pytest

from polyglot_ai.core.ai.models import Conversation, Message, StreamChunk
from polyglot_ai.ui.panels.chat_panel import ChatPanel


def _call(i, path="a.py"):
    return [
        StreamChunk(
            tool_calls=[
                {
                    "index": 0,
                    "id": f"c{i}",
                    "function": {"name": "file_read", "arguments": f'{{"path": "{path}{i}"}}'},
                }
            ],
            finish_reason="tool_calls",
        )
    ]


def _say(text):
    return [StreamChunk(delta_content=text, finish_reason="stop")]


class _Provider:
    """Plays its script. A callable step runs first, while the panel is busy."""

    name = display_name = "fake"
    has_providers = True

    def __init__(self, *script):
        self.script = list(script)
        self.requests = []

    def get_provider_for_model(self, full_id):
        return self, "m"

    async def stream_chat(self, *, messages, model, tools=None, system_prompt=None, **kw):
        self.requests.append(messages)
        step = self.script.pop(0)
        if callable(step):
            step = await step()
        for chunk in step:
            yield chunk


class _Registry:
    def needs_approval(self, name, args=None):
        return False

    def is_auto_approved(self, name, args=None):
        return True

    async def execute(self, name, arguments):
        return "contents"


@pytest.fixture
def make(qtbot):
    def build(*script):
        panel = ChatPanel()
        qtbot.addWidget(panel)
        panel._provider_manager = _Provider(*script)
        panel._tool_registry = _Registry()
        panel._tools = []
        panel._get_selected_model = lambda: ("fake:m", "M")
        original = panel._setting
        panel._setting = lambda key: False if key == "ai.task_notes" else original(key)
        panel._current_conversation = Conversation(title="t", model="fake:m")
        return panel

    return build


def _type(panel, text):
    panel._input.setPlainText(text)
    panel._on_send()


def _while_busy(panel_of, text, then):
    async def step():
        _type(panel_of[0], text)
        return then

    return step


async def _settled(panel):
    for _ in range(500):
        await asyncio.sleep(0.01)
        # The task too: a queued message leaves the queue a moment before
        # its reply starts streaming.
        replying = panel._stream_task is not None and not panel._stream_task.done()
        if not replying and not panel._streaming and not panel._message_queue.items:
            return
    raise AssertionError("still busy")


def _said(panel):
    return [(m.role, m.content) for m in panel._current_conversation.messages if m.origin != "app"]


@pytest.mark.asyncio
async def test_a_follow_up_joins_a_run_after_the_current_tool(make):
    ref = []
    panel = make(_while_busy(ref, "also check b", _call(1)), _call(2), _say("Both fine."))
    ref.append(panel)
    _type(panel, "check a")
    await _settled(panel)

    roles = [m.role for m in panel._current_conversation.messages]
    assert roles == ["user", "assistant", "tool", "user", "user", "assistant", "tool", "assistant"]
    second = panel._provider_manager.requests[1]
    assert second[-1]["content"] == "also check b"
    assert "carry on" in second[-2]["content"]
    assert len(panel._provider_manager.requests) == 3  # one run, not two
    # Still the same task: earlier work is not cut as an older request's.
    users = [
        m
        for m in panel._current_conversation.messages
        if m.role == "user" and not m.origin == "app"
    ]
    assert users[0].task_id == users[1].task_id


@pytest.mark.asyncio
async def test_a_follow_up_to_a_plain_reply_is_sent_when_it_ends(make):
    ref = []
    panel = make(_while_busy(ref, "and why?", _say("Four.")), _say("Because."))
    ref.append(panel)
    _type(panel, "what is 2+2?")
    await _settled(panel)

    assert _said(panel) == [
        ("user", "what is 2+2?"),
        ("assistant", "Four."),
        ("user", "and why?"),
        ("assistant", "Because."),
    ]
    assert panel._message_queue.isHidden() and panel._stop_btn.isHidden()


@pytest.mark.asyncio
async def test_stop_hands_the_message_back(make):
    gate = asyncio.Event()

    async def slow():
        await gate.wait()

    panel = make(slow)
    _type(panel, "go")
    await asyncio.sleep(0.05)
    _type(panel, "first")
    _type(panel, "second")
    panel._input.setPlainText("still typing")
    assert len(panel._message_queue.items) == 2 and not panel._message_queue.isHidden()
    panel._stop_generation()
    await _settled(panel)
    await asyncio.sleep(0.05)

    assert panel._input.toPlainText() == "first\n\nsecond\n\nstill typing"
    assert len(panel._provider_manager.requests) == 1
    assert ("user", "first") not in _said(panel)


@pytest.mark.asyncio
async def test_a_failed_reply_hands_the_message_back(make):
    ref = []

    async def fails():
        _type(ref[0], "next")
        raise RuntimeError("offline")

    panel = make(fails)
    ref.append(panel)
    _type(panel, "go")
    await _settled(panel)
    await asyncio.sleep(0.05)
    assert panel._input.toPlainText() == "next"
    assert len(panel._provider_manager.requests) == 1


@pytest.mark.asyncio
async def test_edit_remove_and_commands_while_busy(make):
    gate = asyncio.Event()

    async def slow():
        await gate.wait()
        return _say("Done.")

    panel = make(slow)
    _type(panel, "go")
    await asyncio.sleep(0.05)
    conversation = panel._current_conversation
    _type(panel, "/clear")
    assert panel._current_conversation is conversation and not panel._message_queue.items
    assert panel._input.toPlainText() == "/clear"

    _type(panel, "one")
    _type(panel, "two")
    one, two = panel._message_queue.items
    panel._message_queue.remove(one)
    panel._message_queue.edit_requested.emit(two)
    assert not panel._message_queue.items and panel._input.toPlainText() == "two"
    gate.set()
    await _settled(panel)
    assert len(panel._provider_manager.requests) == 1


@pytest.mark.asyncio
async def test_files_go_with_the_message_and_come_back_with_it(make, tmp_path):
    gate = asyncio.Event()

    async def slow():
        await gate.wait()

    panel = make(slow)
    _type(panel, "go")
    await asyncio.sleep(0.05)
    (tmp_path / "log.txt").write_text("boom")
    panel._attachments.add_from_path(str(tmp_path / "log.txt"))
    _type(panel, "see this")
    assert not panel._attachments.pending
    assert "boom" in panel._message_queue.items[0].content
    panel._stop_generation()
    await _settled(panel)
    assert [a["filename"] for a in panel._attachments.pending] == ["log.txt"]


@pytest.mark.asyncio
async def test_a_message_never_reaches_another_conversation(make):
    gate = asyncio.Event()

    async def slow():
        await gate.wait()
        return _say("Done.")

    panel = make(slow)
    _type(panel, "go")
    await asyncio.sleep(0.05)
    _type(panel, "about this one")
    other = panel._current_conversation = Conversation(title="other", model="fake:m")
    other.messages.append(Message(role="user", content="hi"))
    gate.set()
    await _settled(panel)
    assert panel._input.toPlainText() == "about this one"
    assert all(m.content != "about this one" for m in other.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("mid_run", [False, True])
async def test_a_message_only_goes_to_the_model_it_was_written_to(make, tmp_path, mid_run):
    ref = []

    async def step():
        _type(ref[0], "for this model")
        (tmp_path / "notes.txt").write_text("private")
        ref[0]._attachments.add_from_path(str(tmp_path / "notes.txt"))
        _type(ref[0], "and this file")
        assert len(ref[0]._message_queue.items) == 2
        ref[0]._get_selected_model = lambda: ("other:m", "Other")
        return _call(1) if mid_run else _say("Done.")

    panel = make(step, _say("Done."))
    ref.append(panel)
    _type(panel, "go")
    await _settled(panel)
    await asyncio.sleep(0.05)

    requests = panel._provider_manager.requests
    if mid_run:
        # The run was on that model and had not ended: that is who read it.
        assert len(requests) == 2 and "private" in str(requests[1])
        return
    assert len(requests) == 1
    assert panel._input.toPlainText() == "for this model\n\nand this file"
    assert [a["filename"] for a in panel._attachments.pending] == ["notes.txt"]


@pytest.mark.asyncio
async def test_a_message_for_another_model_is_not_read_by_the_run(make):
    """Picked a new model while the old one works, then wrote: it is for the new one."""
    ref = []

    async def step():
        ref[0]._get_selected_model = lambda: ("other:m", "Other")
        _type(ref[0], "for the new one")
        return _call(1)

    panel = make(step, _say("Old done."), _say("New here."))
    ref.append(panel)
    _type(panel, "go")
    await _settled(panel)

    requests = panel._provider_manager.requests
    assert len(requests) == 3 and "for the new one" not in str(requests[1])
    assert _said(panel)[-2:] == [("user", "for the new one"), ("assistant", "New here.")]


@pytest.mark.asyncio
async def test_stop_keeps_every_message_and_every_file(make, tmp_path):
    gate = asyncio.Event()

    async def slow():
        await gate.wait()

    panel = make(slow)
    _type(panel, "go")
    await asyncio.sleep(0.05)
    for name in ("one", "two", "three"):
        (tmp_path / f"{name}.txt").write_text(name)
        panel._attachments.add_from_path(str(tmp_path / f"{name}.txt"))
        _type(panel, name)
    assert len(panel._message_queue.items) == 3
    panel._stop_generation()
    await _settled(panel)
    assert panel._input.toPlainText() == "one\n\ntwo\n\nthree"
    assert [a["filename"] for a in panel._attachments.pending] == [
        "one.txt",
        "two.txt",
        "three.txt",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("during_approval", [False, True])
async def test_correction_defers_remaining_writes_with_matching_results(make, during_approval):
    calls = [
        {
            "index": i,
            "id": f"w{i}",
            "function": {"name": "file_write", "arguments": f'{{"path":"file{i}"}}'},
        }
        for i in range(3)
    ]
    panel = make([StreamChunk(tool_calls=calls, finish_reason="tool_calls")], _say("Understood."))
    executed = []
    approvals = []

    async def approve(name, arguments):
        approvals.append(arguments)
        _type(panel, "Stop writing")
        return True

    async def execute(name, arguments):
        executed.append(arguments)
        _type(panel, "Stop writing")
        return "Written"

    panel._request_tool_approval = approve
    panel._tool_registry.needs_approval = lambda *args: during_approval
    panel._tool_registry.execute = execute
    _type(panel, "write three files")
    await _settled(panel)
    assert len(approvals) == int(during_approval)
    assert len(executed) == (0 if during_approval else 1)
    messages = panel._provider_manager.requests[1]
    results = [m for m in messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == ["w0", "w1", "w2"]
    assert all("Deferred" in m["content"] for m in results[len(executed) :])
    assert messages[-1]["content"] == "Stop writing"


def test_another_recipient_cannot_hide_a_correction(make):
    from polyglot_ai.ui.panels import chat_queue

    panel = make()
    panel._run_model = "fake:m"
    conversation = panel._current_conversation
    for model, text in [("other:m", "private"), ("fake:m", "Stop writing")]:
        panel._message_queue.add(chat_queue.QueuedMessage(text, text, conversation, model=model))
    assert chat_queue.pending(panel)
    assert chat_queue.deliver(panel)
    assert conversation.messages[-1].content == "Stop writing"
    assert "private" not in str(conversation.messages)
    assert [m.content for m in panel._message_queue.items] == ["private"]
    assert not chat_queue.pending(panel)


@pytest.mark.asyncio
@pytest.mark.parametrize("mid_run", [True, False])
@pytest.mark.parametrize("damage", ["deleted", "replaced", "intact"])
async def test_screenshot_queue_validates_whole_batch_before_delivery(
    make, tmp_path, monkeypatch, mid_run, damage
):
    from PyQt6.QtGui import QPixmap
    from pathlib import Path
    from polyglot_ai.ui.panels import chat_attachments

    monkeypatch.setattr(chat_attachments, "ATTACH_DIR", tmp_path)
    image = QPixmap(6, 6)
    image.fill()

    async def step():
        _type(panel, "first correction")
        panel._attachments.add_from_pixmap(image)
        path = Path(panel._attachments.pending[0]["path"])
        _type(panel, "second correction")
        assert len(panel._message_queue.items) == 2
        if damage == "deleted":
            path.unlink()
        elif damage == "replaced":
            data = path.read_bytes()
            path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        return _call(1) if mid_run else _say("Done.")

    panel = make(step, _say("Done."))
    _type(panel, "go")
    await _settled(panel)
    messages = panel._current_conversation.messages
    if damage == "intact":
        delivered = next(m for m in messages if m.content == "second correction")
        assert delivered.attachments[0].image_data
        assert len(panel._provider_manager.requests) == 2
    else:
        assert not any("correction" in (m.content or "") for m in messages)
        assert len(panel._provider_manager.requests) == 1
        assert panel._input.toPlainText() == "first correction\n\nsecond correction"
        assert panel._attachments.has_pending()


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [True, False])
@pytest.mark.parametrize("damage", ["missing", "substituted"])
async def test_invalid_screenshot_stays_blocked_until_replaced(
    make, monkeypatch, tmp_path, queued, damage
):
    from pathlib import Path
    from PyQt6.QtGui import QPixmap, QColor
    from polyglot_ai.ui.panels import chat_attachments, chat_queue

    monkeypatch.setattr(chat_attachments, "ATTACH_DIR", tmp_path)
    panel = make(_say("done"))
    image = QPixmap(8, 8)
    image.fill(QColor("red"))
    panel._attachments.add_from_pixmap(image)
    path = Path(panel._attachments.pending[0]["path"])
    original = path.read_bytes()
    if queued:
        chat_queue.queue_message(panel, "look")
    else:
        panel._input.setPlainText("look")
    if damage == "missing":
        path.unlink()
    else:
        # Change a valid PNG without relying on zlib compressing two colors equally.
        replacement = image.toImage()
        replacement.setDotsPerMeterX(replacement.dotsPerMeterX() + 1)
        assert replacement.save(str(path), "PNG")
        assert path.read_bytes() != original and len(path.read_bytes()) == len(original)
    if queued:
        chat_queue._send_now(panel)
    panel._on_send()
    assert panel._input.toPlainText() == "look"
    assert panel._attachments.has_pending() and not panel._current_conversation.messages
    assert not panel._provider_manager.requests
    panel._attachments.remove(0)
    panel._attachments.add_from_pixmap(image)
    panel._on_send()
    await _settled(panel)
    assert len(panel._provider_manager.requests) == 1
    assert panel._current_conversation.messages[0].attachments[0].image_data


@pytest.mark.asyncio
async def test_other_model_correction_stops_pending_agent_write(make):
    async def step():
        panel._get_selected_model = lambda: ("other:m", "Other")
        _type(panel, "Do not change a.py")
        chunks = _call(1)
        chunks[0].tool_calls[0]["function"]["name"] = "file_write"
        return chunks

    panel = make(step, _say("done"))
    panel._agent_mode = True
    writes = []

    async def write(*args):
        writes.append(args)
        return "done"

    panel._tool_registry.execute = write
    _type(panel, "make a change")
    await _settled(panel)
    assert not writes
    assert len(panel._provider_manager.requests) == 1
    assert panel._input.toPlainText() == "Do not change a.py"
    assert panel._current_conversation.messages[-1].role == "tool"
