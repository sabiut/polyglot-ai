"""The review loop in the chat, end to end.

A real chat panel works on a real git project: the builder's edits are
made by the app's own tools and the reviewer is shown the real diff.
Only the two models are scripted. Pinned here: a loop that converges in
two rounds; what the reviewer is and isn't shown; nothing to review;
a disagreement settled by the user; the round cap and One more round;
Stop and a provider limit, with Resume; models and Agent mode put back
afterwards; the loop saved with the conversation and shown again when
it is reopened; and how a loop is started.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QPushButton

from polyglot_ai.core.ai.models import Conversation, StreamChunk
from polyglot_ai.core.ai.tools import ToolRegistry
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.file_ops import FileOperations
from polyglot_ai.core.review.loop import LoopState, Phase, Stop
from polyglot_ai.core.review.loop_changes import ChangeTracker, TrackingError
from polyglot_ai.core.sandbox import CommandStartError, Sandbox, SandboxBlocked
from polyglot_ai.ui.panels import chat_review_loop
from polyglot_ai.ui.panels.chat_message import ChatMessage
from polyglot_ai.ui.panels.chat_panel import ChatPanel
from polyglot_ai.ui.panels.chat_review_loop import checks_run, parse_loop_command, start_loop
from polyglot_ai.ui.widgets.model_picker import ModelOption
from tests.routing_cases import INSPECTIONS, TEST_REQUESTS

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

BUILDER = "claude_oauth:claude-opus-4-8"
REVIEWER = "openai_oauth:gpt-5.6-sol"
START = "openai_oauth:gpt-5.5"


def _write(i: int, path: str, content: str) -> list[StreamChunk]:
    args = json.dumps({"path": path, "content": content})
    return [
        StreamChunk(
            tool_calls=[
                {"index": 0, "id": f"w{i}", "function": {"name": "file_write", "arguments": args}}
            ],
            finish_reason="tool_calls",
        )
    ]


def _say(text: str) -> list[StreamChunk]:
    return [StreamChunk(delta_content=text, finish_reason="stop")]


def _verdict(
    verdict="changes_requested", findings=(), previous=(), requirements=()
) -> list[StreamChunk]:
    body = {
        "verdict": verdict,
        "summary": "s",
        "findings": list(findings),
        "previous": list(previous),
        "requirements": list(requirements),
    }
    return _say("I read the diff.\n" + json.dumps(body))


FINDING = {
    "severity": "high",
    "category": "bug",
    "file": "src/upload.py",
    "line": 1,
    "title": "Retries never stop",
    "body": "No limit.",
    "evidence": "retries = forever",
}


class _Model:
    """A provider that plays its script, one entry per request."""

    def __init__(self, name: str, script) -> None:
        self.name = name
        self.display_name = name
        self.script = list(script)
        self.requests: list[dict] = []

    async def stream_chat(self, *, messages, model, tools=None, system_prompt=None, **kw):
        self.requests.append({"messages": messages, "system": system_prompt, "tools": tools})
        step = self.script.pop(0) if self.script else _say("Nothing more.")
        if callable(step):
            step = await step()
        for chunk in step:
            yield chunk


class _Providers:
    has_providers = True

    def __init__(self, *models: _Model) -> None:
        self.models = {m.name: m for m in models}

    def get_provider_for_model(self, full_id):
        provider, _, model = full_id.partition(":")
        found = self.models.get(provider)
        return (found, model) if found else None


def _git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def project(tmp_path, monkeypatch):
    import polyglot_ai.constants as constants

    monkeypatch.setattr(constants, "DATA_DIR", tmp_path / "data")
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "core.autocrlf", "false")
    (root / "src" / "upload.py").write_text("retries = 0\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return root


def _panel(qtbot, project, builder_model: _Model, reviewer_model: _Model, **config):
    panel = ChatPanel()
    qtbot.addWidget(panel)
    file_ops = FileOperations(EventBus())
    file_ops.set_project_root(project)
    panel.set_tools([], ToolRegistry(Sandbox(project), file_ops))
    panel._get_project_root = lambda: project
    panel._db = None
    panel._mcp_client = None
    panel._context_builder = None
    panel._provider_manager = _Providers(builder_model, reviewer_model)
    panel._model_picker.set_options(
        [
            ModelOption("claude_oauth", "Claude (Subscription)", "claude-opus-4-8", True),
            ModelOption("openai_oauth", "ChatGPT", "gpt-5.6-sol", True),
            ModelOption("openai_oauth", "ChatGPT", "gpt-5.5", False),
        ]
    )
    panel._model_picker.select(START)
    settings = {
        "review_loop.config": {"require_checks": False, "security": "off", **config},
        chat_review_loop.CONFIRMED_KEY + "." + panel._context_key(project).split(".")[-1]: [
            "claude_oauth",
            "openai_oauth",
        ],
        "ai.task_notes": False,
        "ai.completion_check": False,
    }
    if config.get("from_commit"):
        settings[
            chat_review_loop.CONFIRMED_KEY
            + "."
            + panel._context_key(project).split(".")[-1]
            + ".from_commit"
        ] = ["claude_oauth", "openai_oauth"]
    original = panel._setting
    panel._setting = lambda key: settings[key] if key in settings else original(key)
    panel._settings_for_test = settings
    panel._current_conversation = Conversation(title="t", model=START)
    return panel


async def _run(panel, task="Add a retry limit") -> LoopState:
    assert start_loop(panel, task)
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    return panel._saved_loop


def _texts(panel) -> list[str]:
    return [m.content for m in panel.findChildren(ChatMessage)]


def _buttons(panel) -> dict[str, QPushButton]:
    return {
        b.text(): b for b in panel.findChildren(QPushButton, "reviewLoopAction") if b.isEnabled()
    }


def _resume(panel) -> QPushButton | None:
    """The button that continues a stopped loop, named for its next step."""
    found = [
        button
        for text, button in _buttons(panel).items()
        if text in ("Start review", "Continue build", "Continue fix")
    ]
    assert len(found) <= 1, [b.text() for b in found]
    return found[0] if found else None


# ── A loop that converges ───────────────────────────────────────────


def _draft(message) -> bool:
    """The app's request for a commit message after approval."""
    return message.origin == "app" and "Draft the commit message" in (message.content or "")


@pytest.mark.asyncio
async def test_build_review_fix_review_approved(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = forever\n"),
            _say("Done: added retries."),
            _write(2, "src/upload.py", "retries = 5\n"),
            _say("Capped them.\nF1: fixed — capped at 5"),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(findings=[FINDING]),
            _verdict("approve", previous=[{"id": "F1", "status": "fixed"}]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    assert state.stop == Stop.APPROVED
    assert state.round == 2
    assert state.ledger["F1"].status == "fixed"
    assert (project / "src" / "upload.py").read_text(encoding="utf-8") == "retries = 5\n"
    # Round 1 saw the build; round 2 saw only the fix.
    first, second = (r["messages"][0]["content"] for r in reviewer.requests)
    assert "+retries = forever" in first and "-retries = 0" in first
    assert "-retries = forever" in second and "+retries = 5" in second
    assert "Review loop: Approved by GPT-5.6 Sol (ChatGPT)** (converged)" in "\n".join(
        _texts(panel)
    )


@pytest.mark.asyncio
async def test_the_reviewer_sees_the_request_and_the_diff_not_the_builders_reasoning(
    qtbot, project
):
    builder = _Model(
        "claude_oauth", [_write(1, "src/upload.py", "x = 1\n"), _say("SECRET REASONING: trust me.")]
    )
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)

    await _run(panel)

    request = reviewer.requests[0]
    sent = json.dumps(request["messages"])
    assert "Add a retry limit" in sent
    assert "+x = 1" in sent
    assert "SECRET REASONING" not in sent
    assert "cannot change anything" in request["system"]


@pytest.mark.asyncio
async def test_findings_reach_the_builder_as_an_app_message(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [_write(1, "src/upload.py", "a\n"), _say("Done."), _say("F1: disputed — fine as is")],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(findings=[FINDING]),
            _verdict("approve", previous=[{"id": "F1", "status": "withdrawn"}]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    fix = [m for m in panel._current_conversation.messages if m.origin == "app" and not _draft(m)]
    assert len(fix) == 1 and "F1 [high] src/upload.py:1 — Retries never stop" in fix[0].content
    assert fix[0].content not in _texts(panel)  # kept, not shown
    # The review card is shown, and kept out of the builder's conversation.
    assert any("Review round 1 of 3 — Changes requested" in t for t in _texts(panel))
    assert not any(
        "Review round 1 of 3 — Changes requested" in (m.content or "")
        for m in panel._current_conversation.messages
    )
    assert state.stop == Stop.APPROVED


@pytest.mark.asyncio
async def test_models_and_agent_mode_are_put_back(qtbot, project):
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "y\n"), _say("Done.")])
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    assert not panel._agent_mode

    await _run(panel)

    assert panel._model_picker.current_id() == START
    assert not panel._agent_mode
    assert not panel._workflow_running and not panel._loop_running
    assert panel._workflow_task is None


# ── Stops ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_builder_that_changes_nothing_pauses_for_the_user(qtbot, project):
    """A blocked builder used to end the loop as "nothing to review", with no way on."""
    builder = _Model("claude_oauth", [_say("The work is blocked: that folder is read-only.")])
    reviewer = _Model("openai_oauth", [])
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    assert state.stop == Stop.NEEDS_YOU and state.waiting_for_user
    assert state.stopped_in == Phase.BUILD.value
    assert reviewer.requests == []
    assert state.files == ""
    assert "View changes" not in _buttons(panel) and _resume(panel) is None
    shown = "\n".join(_texts(panel))
    assert "changed no files" in shown and "Reply to continue this loop" in shown
    assert "No files changed yet." in shown
    assert "converged" not in shown  # no review yet: nothing to have converged
    assert "Project: project" in shown


@pytest.mark.asyncio
async def test_a_reply_after_an_empty_build_continues_the_same_loop(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [
            _say("The work is blocked: I can't tell which file you mean."),
            _write(1, "src/upload.py", "retries = 3\n"),
            _say("Done."),
        ],
    )
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    state = await _run(panel)
    base = state.base_tree
    # A file you touch while it waits is not "changed while paused".
    (project / "notes.txt").write_text("mine\n", encoding="utf-8")

    panel._input.setPlainText("src/upload.py")
    panel._on_send()
    await asyncio.wait_for(panel._workflow_task, timeout=20)

    assert state is panel._saved_loop
    assert state.stop == Stop.APPROVED and state.base_tree == base
    assert state.answers == ["src/upload.py"]
    request = reviewer.requests[0]["messages"][0]["content"]
    assert "Add a retry limit" in request and "+retries = 3" in request


@pytest.mark.asyncio
async def test_nothing_left_after_a_fix_round_ends_the_loop(qtbot, project):
    """The builder undid its own work: then there really is nothing to review."""
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = forever\n"),
            _say("Done."),
            _write(2, "src/upload.py", "retries = 0\n"),
            _say("F1: fixed - put it back."),
        ],
    )
    reviewer = _Model("openai_oauth", [_verdict(findings=[FINDING])])
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    assert state.stop == Stop.NOTHING and not state.waiting_for_user
    assert len(reviewer.requests) == 1
    assert any("No changes remain since the start of the loop." in t for t in _texts(panel))


@pytest.mark.asyncio
async def test_a_disagreement_is_settled_by_the_user(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "a\n"),
            _say("Done."),
            _say("F1: disputed — the caller limits it"),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(findings=[FINDING]),
            _verdict(previous=[{"id": "F1", "status": "open", "note": "it doesn't"}]),
            _verdict("approve"),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=5)

    state = await _run(panel)

    assert state.stop == Stop.DISAGREEMENT
    texts = "\n".join(_texts(panel))
    assert "Builder: the caller limits it" in texts
    buttons = _buttons(panel)
    assert {"Builder is right", "Reviewer is right"} <= set(buttons)

    buttons["Builder is right"].click()
    assert state.ledger["F1"].status == "withdrawn"
    await panel._workflow_task
    assert state.stop == Stop.APPROVED and state.round == 3


@pytest.mark.asyncio
async def test_the_round_cap_offers_one_more_round(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "a\n"),
            _say("Done."),
            _write(2, "src/upload.py", "b\n"),
            _say("F1: fixed — ok"),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(findings=[FINDING]),
            _verdict("approve", previous=[{"id": "F1", "status": "fixed"}]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=1)

    state = await _run(panel)
    assert state.stop == Stop.ROUND_CAP
    assert "(not converged)" in "\n".join(_texts(panel))

    _buttons(panel)["One more round"].click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    state = panel._saved_loop
    assert state.stop == Stop.APPROVED
    assert state.config.max_rounds == 2
    assert (project / "src" / "upload.py").read_text(encoding="utf-8") == "b\n"


@pytest.mark.asyncio
async def test_stop_during_the_build_and_resume(qtbot, project):
    gate = asyncio.Event()

    async def slow():
        await gate.wait()
        return _say("never")

    builder = _Model("claude_oauth", [slow, _write(2, "src/upload.py", "z\n"), _say("Carried on.")])
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)

    assert start_loop(panel, "Add a retry limit")
    for _ in range(200):
        await asyncio.sleep(0.01)
        if builder.requests:
            break
    panel._stop_generation()
    await asyncio.wait([panel._workflow_task], timeout=10)
    state = panel._saved_loop
    assert state.stop == Stop.STOPPED
    assert state.phase == Phase.DONE.value

    _resume(panel).click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    state = panel._saved_loop
    assert state.stop == Stop.APPROVED
    resumed = [
        m for m in panel._current_conversation.messages if m.origin == "app" and not _draft(m)
    ]
    assert resumed and "Carry on with the task" in resumed[-1].content


@pytest.mark.asyncio
async def test_a_used_up_allowance_stops_the_loop(qtbot, project):
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "q\n"), _say("Done.")])
    limit = StreamChunk(
        delta_content="Allowance used up", finish_reason="error", error_kind="usage_limit"
    )
    reviewer = _Model("openai_oauth", [[limit]])
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    assert state.stop == Stop.LIMIT
    assert "usage limit" in state.stop_detail
    assert _resume(panel).text() == "Start review"


@pytest.mark.asyncio
async def test_a_builder_limit_is_told_apart_from_other_failures(qtbot, project):
    limit = StreamChunk(
        delta_content="Rate limited", finish_reason="error", error_kind="rate_limit"
    )
    builder = _Model("claude_oauth", [[limit]])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", []))

    state = await _run(panel)

    assert state.stop == Stop.LIMIT


@pytest.mark.asyncio
async def test_a_question_from_the_builder_pauses_for_the_user(qtbot, project):
    builder = _Model(
        "claude_oauth", [_write(1, "src/upload.py", "w\n"), _say("Should retries be 3 or 5?")]
    )
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", []))

    state = await _run(panel)

    assert state.stop == Stop.NEEDS_YOU
    assert state.waiting_for_user and _resume(panel) is None
    # It wrote a file before asking: that is in the report, and reviewable.
    assert "src/upload.py" in state.files
    assert "View changes" in _buttons(panel)


@pytest.mark.asyncio
async def test_a_question_before_any_change_offers_nothing_to_review(qtbot, project):
    """A question sent with the loop on ("can you see the project?") changes no files."""
    builder = _Model("claude_oauth", [_say("What would you like to do: review code or run tests?")])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", []))

    state = await _run(panel, "can you see the project")

    assert state.stop == Stop.NEEDS_YOU
    assert state.files == ""
    assert "View changes" not in _buttons(panel)
    assert any("No files changed yet." in t for t in _texts(panel))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        PermissionError("unreadable file"),
        TrackingError("missing snapshot"),
        subprocess.TimeoutExpired("git", 120),
    ],
)
async def test_report_failure_preserves_question_and_can_resume(qtbot, project, monkeypatch, error):
    async def fail_snapshot(self):
        raise error

    async def question():
        # Fail only after the baseline and the builder's real edit.
        patch.setattr(ChangeTracker, "snapshot", fail_snapshot)
        return _say("Keep the retry limit?")

    builder = _Model(
        "claude_oauth", [_write(1, "src/upload.py", "retries = 5\n"), question, _say("Done.")]
    )
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    with monkeypatch.context() as patch:
        state = await _run(panel)

    assert state.stop == Stop.NEEDS_YOU and state.waiting_for_user
    assert state.files is None
    assert "View changes" not in _buttons(panel)
    text = "\n".join(_texts(panel))
    assert "File changes could not be verified." in text
    assert "No files changed yet." not in text
    assert not reviewer.requests

    panel._input.setPlainText("Yes")
    panel._on_send()
    await panel._workflow_task
    assert state.stop == Stop.APPROVED
    assert "src/upload.py" in state.files
    assert "View changes" in _buttons(panel)


# ── Starting ────────────────────────────────────────────────────────


def test_a_loop_without_a_usable_model_does_not_start(qtbot, project):
    panel = _panel(
        qtbot,
        project,
        _Model("claude_oauth", []),
        _Model("openai_oauth", []),
        reviewer="latest:deepseek",
    )
    assert not start_loop(panel, "task")
    assert any("reviewer, Latest DeepSeek" in t for t in _texts(panel))
    assert not panel._workflow_running


def test_a_loop_needs_a_project(qtbot, project):
    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._get_project_root = lambda: None
    assert not start_loop(panel, "task")


def test_the_first_use_of_a_provider_asks_first(qtbot, project, monkeypatch):
    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._settings_for_test[
        chat_review_loop.CONFIRMED_KEY + "." + panel._context_key(project).split(".")[-1]
    ] = []
    asked = []
    monkeypatch.setattr(
        chat_review_loop,
        "ask_to_send",
        lambda _panel, names, **kwargs: asked.append(names) or False,
    )

    assert not start_loop(panel, "task")
    assert asked and "Claude Opus 4.8" in asked[0] and "GPT-5.6 Sol" in asked[0]


def test_same_family_is_warned_about(qtbot, project, monkeypatch):
    panel = _panel(
        qtbot,
        project,
        _Model("claude_oauth", []),
        _Model("openai_oauth", []),
        reviewer="latest:anthropic",
    )
    monkeypatch.setattr(chat_review_loop, "_launch", lambda *a, **k: None)
    assert start_loop(panel, "task")
    assert any("same family" in t for t in _texts(panel))


def test_sending_with_the_loop_on_starts_a_loop(qtbot, project, monkeypatch):
    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._settings_for_test["review_loop.enabled"] = True
    started = []
    monkeypatch.setattr(chat_review_loop, "start_loop", lambda p, text, **kw: started.append(text))
    panel._input.setPlainText("Add a retry limit")

    panel._on_send()

    assert started == ["Add a retry limit"]


@pytest.mark.parametrize(
    ("arg", "task", "overrides"),
    [
        ("fix the login", "fix the login", {}),
        (
            '"fix the login" --reviewer gpt-5.5 --rounds 2',
            "fix the login",
            {"reviewer": "gpt-5.5", "max_rounds": "2"},
        ),
        (
            "fix it --builder latest:openai --floor high",
            "fix it",
            {"builder": "latest:openai", "floor": "high"},
        ),
    ],
    ids=["plain", "quoted-with-flags", "builder-and-floor"],
)
def test_the_loop_command(arg, task, overrides):
    assert parse_loop_command(arg) == (task, overrides)


# ── Saved with the conversation ─────────────────────────────────────


@pytest.mark.asyncio
async def test_the_loop_is_saved_and_shown_again_on_reopening(qtbot, project, tmp_path):
    from polyglot_ai.core.database import Database

    db = Database(tmp_path / "chat.db")
    await db.init()
    try:
        builder = _Model("claude_oauth", [_write(1, "src/upload.py", "s\n"), _say("Done.")])
        reviewer = _Model("openai_oauth", [_verdict(findings=[FINDING])])
        panel = _panel(qtbot, project, builder, reviewer, max_rounds=1)
        panel._db = db

        state = await _run(panel)
        conv_id = panel._current_conversation.id
        saved = LoopState.from_json(await db.get_review_loop(conv_id))
        assert saved.stop == Stop.ROUND_CAP == state.stop
        assert saved.ledger["F1"].title == "Retries never stop"

        other = _panel(qtbot, project, builder, reviewer)
        other._db = db
        await chat_review_loop.restore(other, conv_id)
        assert other._saved_loop.stop == Stop.ROUND_CAP
        assert "One more round" in _buttons(other)
    finally:
        await db.close()


# ── Checks ──────────────────────────────────────────────────────────


def test_checks_are_read_from_the_phases_commands():
    from polyglot_ai.core.ai.models import Message, ToolCall

    def call(i, command):
        return ToolCall(
            id=f"s{i}", function_name="shell_exec", arguments=json.dumps({"command": command})
        )

    messages = [
        Message(role="assistant", content=None, tool_calls=[call(1, "pytest -q"), call(2, "ls")]),
        Message(role="tool", content="3 failed\n[exit code: 1]", tool_call_id="s1"),
        Message(role="tool", content="a b", tool_call_id="s2"),
        Message(
            role="assistant",
            content=None,
            tool_calls=[call(3, "pytest -q"), call(4, "ruff check .")],
        ),
        Message(role="tool", content="all passed", tool_call_id="s3"),
        Message(role="tool", content="Error: ruff not found", tool_call_id="s4"),
    ]
    checks = {c["command"]: c["passed"] for c in checks_run(messages)}
    assert checks == {
        "pytest -q": True,
        "ruff check .": False,
    }  # ls is not a check; last run counts


@pytest.mark.asyncio
async def test_interrupted_review_retries_same_snapshot_after_reopen(qtbot, project, tmp_path):
    from polyglot_ai.core.database import Database

    db = Database(tmp_path / "loop.db")
    await db.init()
    try:
        builder = _Model("claude_oauth", [_write(1, "src/upload.py", "q\n"), _say("Done.")])
        reviewer = _Model(
            "openai_oauth",
            [[StreamChunk(finish_reason="error", error_kind="usage_limit")], _verdict("approve")],
        )
        panel = _panel(qtbot, project, builder, reviewer, max_rounds=1)
        panel._db = db
        state = await _run(panel)
        assert state.round == 0 and state.pending_tree and state.last_tree == state.base_tree
        other = _panel(qtbot, project, builder, reviewer)
        other._db = db
        other._current_conversation = panel._current_conversation
        await chat_review_loop.restore(other, panel._current_conversation.id)
        _resume(other).click()
        await other._workflow_task
        assert reviewer.requests[0] == reviewer.requests[1]
        assert other._saved_loop.stop == Stop.APPROVED and other._saved_loop.round == 1
        assert not (tmp_path / "data/review-loops" / state.store).exists()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_dispute_survives_automatic_completion_check(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "q\n"),
            _say("Done."),
            _say("Checked."),
            _write(2, "src/other.py", "t=1\n"),
            _say("F1: disputed — caller limits it"),
            _say("Checked."),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(findings=[FINDING]),
            _verdict(previous=[{"id": "F1", "status": "open", "note": "untrue"}]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=2)
    panel._settings_for_test["ai.completion_check"] = True
    state = await _run(panel)
    assert state.stop == Stop.DISAGREEMENT
    assert state.ledger["F1"].reviewer_note == "untrue"
    assert "+q" in reviewer.requests[-1]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_answer_continues_original_task_with_loop_enabled(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [_say("Three or five?"), _write(1, "src/upload.py", "five\n"), _say("Done.")],
    )
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    panel._settings_for_test["review_loop.enabled"] = True
    state = await _run(panel)
    base = state.base_tree
    panel._input.setPlainText("Five please")
    panel._on_send()
    await panel._workflow_task
    assert state.stop == Stop.APPROVED and base == state.base_tree
    assert state.answers == ["Five please"]
    assert "Five please" in reviewer.requests[0]["messages"][0]["content"]
    assert {
        m.task_id
        for m in panel._current_conversation.messages
        if m.role == "user" and not _draft(m)
    } == {state.store}


@pytest.mark.asyncio
async def test_changed_files_invalidate_verdict(qtbot, project):
    async def edit():
        (project / "another.py").write_text("second edit")
        return _verdict("approve")

    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "q\n"), _say("Done.")])
    reviewer = _Model("openai_oauth", [edit, _verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    state = await _run(panel)
    assert state.stop == Stop.CHANGED and state.round == 0
    _buttons(panel)["Review updated files"].click()
    await panel._workflow_task
    assert state.stop == Stop.APPROVED and "another.py" in state.files


@pytest.mark.asyncio
async def test_scope_and_round_limit(qtbot, project, monkeypatch):
    panel = _panel(
        qtbot, project, _Model("claude_oauth", [_say("Choose?")]), _Model("openai_oauth", [])
    )
    state = await _run(panel)
    panel._get_project_root = lambda: project.parent
    assert not chat_review_loop.resume_loop(panel, state, answer="yes")
    monkeypatch.setattr(chat_review_loop, "ask_to_send", lambda *_, **kwargs: False)
    assert not chat_review_loop.confirm_providers(panel, [BUILDER])
    panel._get_project_root = lambda: project
    state.waiting_for_user = False
    state.round = state.config.max_rounds = 10
    state.finish(Stop.ROUND_CAP)
    chat_review_loop._show_end(panel, state)
    assert _resume(panel) is None and "One more round" not in _buttons(panel)
    assert not chat_review_loop.resume_loop(panel, state, more=True)
    assert not chat_review_loop.resume_loop(panel, state)


@pytest.mark.asyncio
async def test_rejected_tool_pauses_and_skips_batch(qtbot, project, monkeypatch):
    first = _write(1, "src/upload.py", "denied")
    second = _write(2, "src/other.py", "skipped")[0].tool_calls[0]
    second["index"] = 1
    first[0].tool_calls.append(second)
    builder = _Model("claude_oauth", [first, _say("Done.")])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", []))

    async def reject(*args):
        return False

    monkeypatch.setattr(panel, "_request_tool_approval", reject)
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: True)
    state = await _run(panel)
    assert state.waiting_for_user and state.stop == Stop.NEEDS_YOU
    assert len(builder.requests) == 1 and not (project / "src/other.py").exists()
    assert len([m for m in panel._current_conversation.messages if m.role == "tool"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command,edit,expected",
    [
        ("pytest", False, Stop.APPROVED),
        ("pytest", True, Stop.NEEDS_YOU),
        ("ruff format .", False, Stop.NEEDS_YOU),
    ],
)
async def test_only_checks_against_final_files_count(
    qtbot, project, monkeypatch, command, edit, expected
):
    shell = _write(2, "unused", "")
    shell[0].tool_calls[0]["function"] = {
        "name": "shell_exec",
        "arguments": json.dumps({"command": command}),
    }
    steps = [_write(1, "src/upload.py", "q\n"), shell]
    if edit:
        steps.append(_write(3, "src/other.py", "new\n"))
    builder = _Model("claude_oauth", [*steps, _say("Done.")])
    panel = _panel(
        qtbot,
        project,
        builder,
        _Model("openai_oauth", [_verdict("approve")]),
        require_checks=True,
        max_rounds=1,
    )
    execute = panel._tool_registry.execute

    async def tool(name, args):
        if name == "shell_exec":
            return "tests passed"
        return await execute(name, args)

    monkeypatch.setattr(panel._tool_registry, "execute", tool)
    state = await _run(panel)
    assert state.stop == expected


def _checks_panel(qtbot, project, monkeypatch, steps, reviews, shell, **config):
    """A loop that requires checks; ``shell(command)`` stands in for the terminal."""
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "q\n"), *steps])
    reviewer = _Model("openai_oauth", reviews)
    panel = _panel(qtbot, project, builder, reviewer, require_checks=True, **config)
    execute = panel._tool_registry.execute

    async def tool(name, args):
        if name == "shell_exec":
            return shell(json.loads(args)["command"])
        return await execute(name, args)

    monkeypatch.setattr(panel._tool_registry, "execute", tool)
    return panel, builder, reviewer


@pytest.mark.asyncio
async def test_approved_code_is_not_reviewed_again_for_its_checks(qtbot, project, monkeypatch):
    """Six more reviews of the same files, while only the checks were missing."""
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_say("Done."), _run_command(2, "pytest"), _say("They pass.")],
        [_verdict("approve")],
        lambda command: "3 passed",
    )
    state = await _run(panel)
    assert state.stop == Stop.APPROVED and state.round == 1
    assert len(reviewer.requests) == 1
    assert state.approved and state.checks_ok()


@pytest.mark.asyncio
async def test_code_changed_for_the_checks_is_reviewed(qtbot, project, monkeypatch):
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _say("Done."),
            _write(2, "src/upload.py", "fixed\n"),
            _run_command(3, "pytest"),
            _say("Fixed."),
        ],
        [_verdict("approve"), _verdict("approve")],
        lambda command: "3 passed",
    )
    state = await _run(panel)
    assert state.stop == Stop.APPROVED and state.round == 2
    assert len(reviewer.requests) == 2


@pytest.mark.asyncio
async def test_missing_checks_pause_for_you_and_can_be_waived(qtbot, project, monkeypatch):
    panel, builder, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_say("Done."), _say("There are no tests here.")],
        [_verdict("approve")],
        lambda command: "",
    )
    state = await _run(panel)
    assert state.stop == Stop.NEEDS_YOU and state.waiting_for_user and state.round == 1
    assert "recognised no test" in state.stop_detail
    assert "the reviewer approved, but the checks" in "\n".join(_texts(panel))
    assert LoopState.from_json(state.to_json()).paused_for_checks
    asked = len(builder.requests)

    _buttons(panel)["Approve anyway"].click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)

    assert state.stop == Stop.APPROVED and len(reviewer.requests) == 1
    assert len(builder.requests) == asked + 1  # only the commit message
    shown = "\n".join(_texts(panel))
    assert "accepted by you without its checks passing" in shown
    assert "checks passed" not in shown


@pytest.mark.asyncio
async def test_waiving_covers_only_the_files_that_were_approved(qtbot, project, monkeypatch):
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_say("Done."), _say("No tests here."), _say("Still none.")],
        [_verdict("approve"), _verdict("approve")],
        lambda command: "",
    )
    state = await _run(panel)
    (project / "src" / "upload.py").write_text("edited since\n", encoding="utf-8")

    _buttons(panel)["Approve anyway"].click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)

    assert len(reviewer.requests) == 2
    assert state.stop == Stop.NEEDS_YOU and not state.waived


@pytest.mark.asyncio
async def test_a_reply_while_paused_for_checks_is_shown_to_the_reviewer(
    qtbot, project, monkeypatch
):
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_say("Done."), _say("No tests."), _run_command(2, "pytest"), _say("Ran them.")],
        [
            _verdict("approve"),
            _verdict(
                "approve",
                requirements=[
                    dict(text="Add a retry limit", status="met", note="src/upload.py:1"),
                    dict(
                        text="Run pytest, and it must also handle zero",
                        status="met",
                        note="src/upload.py:1",
                    ),
                ],
            ),
        ],
        lambda command: "3 passed",
    )
    state = await _run(panel)
    panel._input.setPlainText("Run pytest, and it must also handle zero")
    panel._on_send()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    assert state.stop == Stop.APPROVED and len(reviewer.requests) == 2
    assert list(state.confirmed_rows) == ["R1", "R2"]
    assert (
        all(r["status"] == "met" for r in state.confirmed_rows.values()) and state.evidence_verified
    )
    assert "must also handle zero" in reviewer.requests[1]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_a_failing_check_is_never_approved_by_itself(qtbot, project, monkeypatch):
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_say("Done."), _run_command(2, "pytest"), _say("STATUS: completed")],
        [_verdict("approve")],
        lambda command: "1 failed\n[exit code: 1]",
    )
    state = await _run(panel)
    assert state.stop == Stop.NEEDS_YOU and len(reviewer.requests) == 1
    assert "pytest → failed" in state.stop_detail


@pytest.mark.asyncio
async def test_a_check_that_changes_files_says_so_and_counts_once_it_settles(
    qtbot, project, monkeypatch
):
    """``npm run typecheck`` exited 0, wrote generated files and was called "failed"."""

    def typecheck(command):
        (project / "types.d.ts").write_text("generated\n", encoding="utf-8")
        return "ok"

    run = "npm run typecheck"
    panel, builder, _ = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_run_command(2, run), _say("Done."), _run_command(3, run), _say("Again.")],
        [_verdict("approve")],
        typecheck,
    )
    state = await _run(panel)
    sent = "\n".join(str(m.get("content")) for m in builder.requests[-2]["messages"])
    assert "passed, but it changed project files" in sent and "(failed)" not in sent
    assert "run again until it changes nothing" in sent
    assert state.stop == Stop.APPROVED and state.round == 1


@pytest.mark.asyncio
async def test_loop_isolates_history_extra_roots_and_copies_report(qtbot, project, tmp_path):
    from PyQt6.QtWidgets import QApplication
    from polyglot_ai.core.ai.models import Message

    extra = tmp_path / "elsewhere"
    extra.mkdir()
    (extra / "example.txt").write_text("other project data")
    read = _write(3, "unused", "")
    read[0].tool_calls[0]["function"] = {
        "name": "file_read",
        "arguments": json.dumps({"path": "../elsewhere/example.txt"}),
    }
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "a\n"), _say("Done.")])
    reviewer = _Model("openai_oauth", [read, _verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    panel._tool_registry._file_ops.set_extra_roots([extra])
    panel._current_conversation.messages.append(Message(role="user", content="other chat data"))
    state = await _run(panel)
    assert state.stop == Stop.APPROVED
    assert "other chat data" not in str(builder.requests)
    assert "other project data" not in str(reviewer.requests)
    assert reviewer.requests[-1]["messages"][-1]["role"] == "tool"
    _buttons(panel)["Copy report"].click()
    report = QApplication.clipboard().text()
    assert BUILDER in report and REVIEWER in report and "src/upload.py" in report
    assert "usage unavailable" in report and "subscription" in report


@pytest.mark.asyncio
async def test_refusal_with_no_blockers_retries_same_round(qtbot, project):
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "a\n"), _say("Done.")])
    reviewer = _Model("openai_oauth", [_verdict(), _verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=1)
    state = await _run(panel)
    assert state.stop == Stop.FAILED and not state.rounds
    _resume(panel).click()
    await panel._workflow_task
    assert state.stop == Stop.APPROVED and state.round == 1
    assert reviewer.requests[0] == reviewer.requests[1]


@pytest.mark.asyncio
async def test_settling_last_dispute_cannot_start_round_eleven(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [_write(1, "src/upload.py", "a\n"), _say("Done."), _say("F1: disputed — already capped")],
    )
    reviewer = _Model(
        "openai_oauth",
        [_verdict(findings=[FINDING]), _verdict(previous=[{"id": "F1", "status": "open"}])],
    )
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=10)
    state = await _run(panel)
    assert state.stop == Stop.DISAGREEMENT
    state.round = 10
    _buttons(panel)["Reviewer is right"].click()
    await panel._workflow_task
    assert state.stop == Stop.ROUND_CAP and state.round == 10
    assert len(builder.requests) == 3 and len(reviewer.requests) == 2
    assert _resume(panel) is None and "One more round" not in _buttons(panel)


@pytest.mark.asyncio
async def test_interrupted_review_with_external_edits_requires_refresh(qtbot, project):
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "a\n"), _say("Done.")])
    reviewer = _Model(
        "openai_oauth",
        [[StreamChunk(delta_content='{"verdict":"approve"}', finish_reason="length")]],
    )
    panel = _panel(qtbot, project, builder, reviewer)
    state = await _run(panel)
    assert state.stop == Stop.FAILED and not state.rounds
    (project / "other.txt").write_text("concurrent edit")
    _resume(panel).click()
    await panel._workflow_task
    assert state.stop == Stop.CHANGED and state.round == 0 and len(reviewer.requests) == 1


# ── Checks found by trial ───────────────────────────────────────────


def _shell(i, command):
    from polyglot_ai.core.ai.models import ToolCall

    return ToolCall(
        id=f"t{i}", function_name="shell_exec", arguments=json.dumps({"command": command})
    )


def test_a_test_run_found_by_trial_counts_as_passed():
    """Only confirmed startup failures can be replaced by a different test run."""
    from polyglot_ai.core.ai.models import Message

    calls = [
        _shell(1, "python -m pytest -q -x"),
        _shell(2, "python3 -m pytest -q -x"),
        _shell(3, "docker compose exec backend pytest"),
    ]
    messages = [Message(role="assistant", content=None, tool_calls=calls)]
    messages += [
        Message(
            role="tool",
            content=CommandStartError("Error executing command: No such file\n[exit code: 1]", 1),
            tool_call_id="t1",
        ),
        Message(role="tool", content=CommandStartError("python3 missing", 1), tool_call_id="t2"),
        Message(role="tool", content="668 passed, 5 skipped", tool_call_id="t3"),
    ]
    checks = checks_run(messages)
    assert [c["command"] for c in checks] == ["docker compose exec backend pytest"]
    assert checks[0]["passed"]


def test_a_failure_after_a_pass_still_counts():
    from polyglot_ai.core.ai.models import Message

    calls = [_shell(1, "make test"), _shell(2, "python3 -m pytest")]
    messages = [
        Message(role="assistant", content=None, tool_calls=calls),
        Message(role="tool", content="ok", tool_call_id="t1"),
        Message(role="tool", content="2 failed\n[exit code: 1]", tool_call_id="t2"),
    ]
    checks = {c["command"]: c["passed"] for c in checks_run(messages)}
    assert checks == {"make test": True, "python3 -m pytest": False}


def test_a_command_run_again_is_judged_by_its_last_run():
    from polyglot_ai.core.ai.models import Message

    messages = [
        Message(
            role="assistant",
            content=None,
            tool_calls=[_shell(1, "pytest -q"), _shell(2, "ruff check .")],
        ),
        Message(role="tool", content="1 failed\n[exit code: 1]", tool_call_id="t1"),
        Message(role="tool", content="fine", tool_call_id="t2"),
        Message(role="assistant", content=None, tool_calls=[_shell(3, "pytest -q")]),
        Message(role="tool", content="all passed", tool_call_id="t3"),
    ]
    assert [(c["command"], c["passed"]) for c in checks_run(messages)] == [
        ("ruff check .", True),
        ("pytest -q", True),
    ]


# ── Review from the last commit ─────────────────────────────────────


@pytest.mark.asyncio
async def test_work_from_before_the_loop_is_counted_but_not_reviewed_by_default(qtbot, project):
    (project / "src" / "upload.py").write_text("retries = 'earlier work'\n", encoding="utf-8")
    builder = _Model("claude_oauth", [_say("Should I commit it?")])
    reviewer = _Model("openai_oauth", [])
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel, "commit the changes and have them reviewed")

    assert state.preexisting == 1
    assert reviewer.requests == []
    assert any("1 file already had uncommitted changes" in t for t in _texts(panel))


@pytest.mark.asyncio
async def test_review_from_the_last_commit_covers_work_from_before_the_loop(qtbot, project):
    (project / "src" / "upload.py").write_text("retries = forever\n", encoding="utf-8")
    builder = _Model("claude_oauth", [_say("Nothing to change; ready for review.")])
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer, from_commit=True)

    state = await _run(panel, "have the changes reviewed")

    assert state.stop == Stop.APPROVED
    sent = reviewer.requests[0]["messages"][0]["content"]
    assert "-retries = 0" in sent and "+retries = forever" in sent
    assert any("Changes since the last commit" in t for t in _texts(panel))
    assert "already had uncommitted changes" not in "\n".join(_texts(panel))


def test_the_loop_command_takes_from_commit():
    assert parse_loop_command("review my work --from-commit --rounds 2") == (
        "review my work",
        {"max_rounds": "2", "from_commit": True},
    )


def test_a_pass_of_another_kind_doesnt_hide_a_failure():
    from polyglot_ai.core.ai.models import Message

    calls = [_shell(1, "ruff check ."), _shell(2, "make test")]
    messages = [
        Message(role="assistant", content=None, tool_calls=calls),
        Message(role="tool", content="E501\n[exit code: 1]", tool_call_id="t1"),
        Message(role="tool", content="ok", tool_call_id="t2"),
    ]
    assert {c["command"]: c["passed"] for c in checks_run(messages)} == {
        "ruff check .": False,
        "make test": True,
    }


def test_the_option_is_kept_in_the_saved_setup():
    from polyglot_ai.core.review.loop import LoopConfig

    saved = {}

    class _Panel:
        def _save_setting(self, key, value):
            saved[key] = value

    chat_review_loop.save_config(_Panel(), LoopConfig(from_commit=True))
    assert LoopConfig.from_dict(saved[chat_review_loop.CONFIG_KEY]).from_commit


@pytest.mark.parametrize(
    "failed,passed",
    [
        ("pytest -q", "pytest tests/unit -q"),
        ("ruff check .", "mypy src"),
        ("make build", "cargo build"),
    ],
)
def test_unrelated_success_cannot_hide_a_real_failure(failed, passed):
    from polyglot_ai.core.ai.models import Message
    from polyglot_ai.core.review.loop import LoopConfig

    messages = [
        Message(role="assistant", content=None, tool_calls=[_shell(1, failed), _shell(2, passed)]),
        Message(role="tool", content="3 failed\n[exit code: 1]", tool_call_id="t1"),
        Message(role="tool", content="passed", tool_call_id="t2"),
    ]
    state = LoopState(config=LoopConfig(), task="check", pending_tree="tree")
    state.checks = checks_run(messages, {"t1": "tree", "t2": "tree"})
    assert [(c["command"], c["passed"]) for c in state.checks] == [(failed, False), (passed, True)]
    assert not state.checks_ok()


@pytest.mark.parametrize(
    "task",
    [
        '"document the --from-commit flag"',
        "'document --builder foo --rounds 3 --from-commit here'",
        'explain "how --from-commit works"',
        "don't change `how --from-commit works`",
    ],
)
def test_quoted_flags_cannot_broaden_review(task):
    expected = task[1:-1] if task[0] in ("'", '"') else task
    assert parse_loop_command(task + " --floor high") == (expected, {"floor": "high"})


def test_from_commit_requires_explicit_scope_consent(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    prompts = []

    def decline(box):
        prompts.append(box.text())
        return QMessageBox.StandardButton.Cancel

    monkeypatch.setattr(QMessageBox, "exec", decline)
    assert chat_review_loop.confirm_providers(panel, [BUILDER, REVIEWER])
    assert not start_loop(panel, "Add a retry limit", {"from_commit": True})
    assert len(prompts) == 1
    assert "last commit" in prompts[0] and "pre-existing uncommitted work" in prompts[0]
    assert not panel._loop_running


@pytest.mark.asyncio
@pytest.mark.parametrize("edit_after_check", [False, True])
async def test_paused_report_checks_the_actual_pause_snapshot(
    qtbot, project, monkeypatch, edit_after_check
):
    from polyglot_ai.core.review.loop import checks_summary

    shell = _write(2, "unused", "")
    shell[0].tool_calls[0]["function"] = {
        "name": "shell_exec",
        "arguments": json.dumps({"command": "pytest"}),
    }
    steps = [_write(1, "src/upload.py", "q\n"), shell]
    if edit_after_check:
        steps.append(_write(3, "src/extra.py", "x\n"))
    panel = _panel(
        qtbot,
        project,
        _Model("claude_oauth", [*steps, _say("Continue?")]),
        _Model("openai_oauth", []),
    )
    execute = panel._tool_registry.execute

    async def tool(name, args):
        if name == "shell_exec":
            return "all passed"
        return await execute(name, args)

    monkeypatch.setattr(panel._tool_registry, "execute", tool)
    state = LoopState.from_json((await _run(panel)).to_json())
    assert state.stop == Stop.NEEDS_YOU
    assert state.last_tree == state.base_tree and not state.pending_tree
    assert checks_summary(state) == (
        "pytest → passed before later changes" if edit_after_check else "pytest → passed"
    )


@pytest.mark.parametrize(
    ("text", "task", "overrides"),
    [
        ("document the --from-commit flag", "document the --from-commit flag", {}),
        ("explain how --rounds 3 works here", "explain how --rounds 3 works here", {}),
        ("--rounds 2 fix it", "fix it", {"max_rounds": "2"}),
        ('fix it --reviewer "gpt 5"', "fix it", {"reviewer": "gpt 5"}),
    ],
    ids=["flag-mid-sentence", "valued-flag-mid-sentence", "leading-option", "quoted-value"],
)
def test_options_count_only_at_the_start_or_end(text, task, overrides):
    """Unquoted, a flag inside the task used to switch the option on and vanish from it."""
    assert parse_loop_command(text) == (task, overrides)


# ── Found in review: the chat while a loop runs ─────────────────────


def _run_command(i: int, command: str) -> list[StreamChunk]:
    args = json.dumps({"command": command})
    return [
        StreamChunk(
            tool_calls=[
                {"index": 0, "id": f"c{i}", "function": {"name": "shell_exec", "arguments": args}}
            ],
            finish_reason="tool_calls",
        )
    ]


def _gate():
    gate = asyncio.Event()

    async def wait():
        await gate.wait()
        return _say("Done.")

    return gate, wait


async def _until(condition, timeout=5.0):
    for _ in range(int(timeout / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


@pytest.mark.asyncio
async def test_the_conversation_cannot_change_under_a_running_loop(qtbot, project, monkeypatch):
    """Its replies are written to the current conversation as they arrive."""
    from PyQt6.QtWidgets import QListWidgetItem, QMessageBox

    asked = []
    monkeypatch.setattr(QMessageBox, "exec", lambda self: asked.append(1) or 0)

    from polyglot_ai.ui.panels import chat_conversation_list

    gate, wait = _gate()
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "x = 1\n"), wait])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", [_verdict("approve")]))
    assert start_loop(panel, "task")
    await _until(lambda: len(builder.requests) >= 2)
    conversation = panel._current_conversation

    panel._new_conversation()
    panel._db = object()  # only the guard may look at it
    await panel._load_conversation(999)
    panel._db = None
    chat_conversation_list.delete(panel, QListWidgetItem("other"), 999)
    panel._regenerate_last()

    assert panel._current_conversation is conversation
    assert asked == []  # Delete didn't get as far as asking
    # New, open and delete say why; Regenerate is already refused mid-stream.
    assert sum("Click Stop before you" in t for t in _texts(panel)) == 3
    gate.set()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    roles = [m.role for m in conversation.messages]
    assert roles[:1] == ["user"] and "assistant" in roles and "tool" in roles


@pytest.mark.asyncio
async def test_stop_stays_in_reach_between_phases(qtbot, project):
    gate = asyncio.Event()

    async def slow_review():
        await gate.wait()
        return _verdict("approve")

    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "x = 2\n"), _say("Done.")])
    reviewer = _Model("openai_oauth", [slow_review])
    panel = _panel(qtbot, project, builder, reviewer)
    assert start_loop(panel, "task")
    await _until(lambda: reviewer.requests)

    assert panel._streaming and not panel._stop_btn.isHidden()
    assert not panel._input.isReadOnly() and not panel._send_btn.isHidden()  # for a follow-up
    assert not panel._agent_btn.isEnabled() and not panel._plan_btn.isEnabled()
    gate.set()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    assert not panel._streaming and panel._stop_btn.isHidden()
    assert panel._agent_btn.isEnabled() and panel._plan_btn.isEnabled()


@pytest.mark.asyncio
async def test_review_cards_offer_nothing_to_act_on(qtbot, project):
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "x = 3\n"), _say("Done.")])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", [_verdict("approve")]))

    await _run(panel)

    cards = panel.findChildren(ChatMessage, "reviewLoopCard")
    assert cards
    card = cards[0]
    assert card.on_regenerate is None and card.on_apply_code is None and card.on_run_command is None
    assert all(b.isHidden() for b in card.findChildren(QPushButton) if b.toolTip() == "Regenerate")


@pytest.mark.asyncio
async def test_a_failed_review_still_reports_its_tokens(qtbot, project):
    read = json.dumps({"path": "src/upload.py"})
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "x = 4\n"), _say("Done.")])
    reviewer = _Model(
        "openai_oauth",
        [
            [
                StreamChunk(
                    tool_calls=[
                        {
                            "index": 0,
                            "id": "r1",
                            "function": {"name": "file_read", "arguments": read},
                        }
                    ],
                    finish_reason="tool_calls",
                    usage={"prompt_tokens": 50000, "completion_tokens": 900},
                )
            ],
            [
                StreamChunk(
                    delta_content="Slow down", finish_reason="error", error_kind="rate_limit"
                )
            ],
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    assert state.stop == Stop.LIMIT
    review = [u for u in state.usage if u["phase"].startswith("review")]
    assert review and (review[0]["in"], review[0]["out"]) == (50000, 900)


@pytest.mark.skipif(shutil.which("make") is None, reason="needs make")
@pytest.mark.asyncio
async def test_checks_from_before_a_stop_still_count_after_resume(qtbot, project):
    (project / "Makefile").write_text("test:\n\t@echo all passed\n", encoding="utf-8")
    gate, wait = _gate()
    builder = _Model(
        "claude_oauth",
        [_write(1, "src/upload.py", "x = 5\n"), _run_command(2, "make test"), wait, _say("Done.")],
    )
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", [_verdict("approve")]))
    panel._settings_for_test["review_loop.config"]["require_checks"] = True
    assert start_loop(panel, "task")
    await _until(lambda: len(builder.requests) >= 3)
    panel._stop_generation()
    await asyncio.wait([panel._workflow_task], timeout=10)
    assert panel._saved_loop.stop == Stop.STOPPED

    _resume(panel).click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)

    state = panel._saved_loop
    assert [c["command"] for c in state.checks] == ["make test"]
    assert state.stop == Stop.APPROVED


def test_resume_is_refused_when_the_loop_changed_during_the_dialog(qtbot, project, monkeypatch):
    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    state = LoopState.from_json(json.dumps({"task": "t", "store": "a" * 32}))
    state.builder_id, state.reviewer_id = "claude_oauth:claude-opus-4-8", "openai_oauth:gpt-5.6-sol"
    state.project_key = panel._context_key(project)
    state.finish(Stop.STOPPED)
    panel._saved_loop = state

    def other_loop_meanwhile(*_args, **_kwargs):
        panel._saved_loop = LoopState.from_json(json.dumps({"task": "other"}))
        return True

    monkeypatch.setattr(chat_review_loop, "confirm_providers", other_loop_meanwhile)
    assert chat_review_loop.resume_loop(panel, state) is False
    assert not panel._workflow_running


@pytest.mark.asyncio
async def test_plan_mode_is_put_back_after_a_loop(qtbot, project):
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "x = 6\n"), _say("Done.")])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", [_verdict("approve")]))
    panel._toggle_plan_mode()
    assert panel._plan_mode and not panel._agent_mode

    await _run(panel)

    assert panel._plan_mode and not panel._agent_mode


def test_the_setup_popup_is_freed_when_it_closes(qtbot, project):
    from PyQt6.QtCore import Qt

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    setup = chat_review_loop.LoopSetup(panel)
    assert setup.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)


def test_a_refused_start_keeps_the_typed_task(qtbot, project):
    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._settings_for_test["review_loop.enabled"] = True
    panel._get_project_root = lambda: None
    panel._input.setPlainText("Add a retry limit")

    panel._on_send()

    assert panel._input.toPlainText() == "Add a retry limit"


@pytest.mark.asyncio
async def test_stop_stays_in_reach_while_the_changes_are_recorded(qtbot, project, monkeypatch):
    """Between the build and the review the loop takes snapshots, which can be slow."""
    panel = None
    seen = []
    real = ChangeTracker.snapshot

    async def watched(self):
        seen.append(
            (panel._streaming, not panel._stop_btn.isHidden(), not panel._input.isReadOnly())
        )
        return await real(self)

    monkeypatch.setattr(ChangeTracker, "snapshot", watched)
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "x = 7\n"), _say("Done.")])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", [_verdict("approve")]))

    await _run(panel)

    assert len(seen) >= 3  # the baseline, before the review, after it
    assert all(seen_now == (True, True, True) for seen_now in seen), seen


# ── The builder knows it is in a review loop ────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("from_commit", "scope"),
    [(False, "the changes you make in this loop"), (True, "including work done before")],
)
async def test_the_builder_is_told_about_the_loop(qtbot, project, from_commit, scope):
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "x = 8\n"), _say("Done.")])
    panel = _panel(
        qtbot,
        project,
        builder,
        _Model("openai_oauth", [_verdict("approve")]),
        from_commit=from_commit,
    )

    await _run(panel)

    system = builder.requests[0]["system"]
    assert "[REVIEW LOOP]" in system
    assert "GPT-5.6 Sol" in system and scope in system
    assert "Don't commit, push or open a pull request" in system
    assert "Makefile" in system


@pytest.mark.asyncio
async def test_an_ordinary_chat_is_not_told_about_a_loop(qtbot, project):
    builder = _Model("claude_oauth", [_say("Hello.")])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", []))
    panel._model_picker.select("claude_oauth:claude-opus-4-8")

    await panel._stream_response()

    assert "[REVIEW LOOP]" not in (builder.requests[0]["system"] or "")


# ── A task about a folder the loop can't change ─────────────────────


def _with_extra(panel, tmp_path, name="django"):
    extra = tmp_path / name
    extra.mkdir()
    panel._tool_registry._file_ops.set_extra_roots([extra])
    return extra


@pytest.mark.parametrize(
    ("task", "named"),
    [
        ("in the django project can we create a docker compose file", True),
        ("Add a compose file for Django", True),
        ("fix ../django/settings.py", True),
        ("django: add a health check", True),
        ("add a compose file in django.", True),
        ("pin djangorestframework", False),
        ("rename my-django-app", False),
        ("bump python-django", False),
        ("read django.conf and explain it", False),
        ("Add a retry limit", False),
    ],
    ids=[
        "named",
        "capitalised",
        "as-a-path",
        "with-a-colon",
        "end-of-sentence",
        "longer-word",
        "hyphenated",
        "hyphenated-before",
        "module",
        "unrelated",
    ],
)
def test_which_tasks_name_an_extra_folder(qtbot, project, tmp_path, task, named):
    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    extra = _with_extra(panel, tmp_path)

    found = chat_review_loop.mentioned_extra_folders(panel, task)

    assert found == ({"django": extra} if named else {})


def test_no_extra_folders_means_nothing_to_ask(qtbot, project):
    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    assert chat_review_loop.mentioned_extra_folders(panel, "in the django project") == {}


def test_a_task_about_an_extra_folder_asks_before_anything_is_sent(
    qtbot, project, tmp_path, monkeypatch
):
    """It used to run the whole build against the project and change nothing."""
    builder = _Model("claude_oauth", [])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", []))
    _with_extra(panel, tmp_path)
    asked = []
    monkeypatch.setattr(
        chat_review_loop,
        "ask_about_extra_folders",
        lambda panel, names, project: asked.append((names, project)) or "",
    )

    assert start_loop(panel, "in the django project add a compose file") is False

    assert asked == [(["django"], "project")]
    assert builder.requests == [] and not panel._workflow_running
    assert any("Set as Project" in t and "django" in t for t in _texts(panel))


@pytest.mark.asyncio
async def test_start_here_runs_the_loop_in_the_project(qtbot, project, tmp_path, monkeypatch):
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "x = 1\n"), _say("Done.")])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", [_verdict("approve")]))
    _with_extra(panel, tmp_path)
    monkeypatch.setattr(chat_review_loop, "ask_about_extra_folders", lambda *a: "here")

    state = await _run(panel, "copy the settings from django into src/upload.py")

    assert state.stop == Stop.APPROVED and state.project_name == "project"


@pytest.mark.asyncio
async def test_set_as_project_and_start_runs_the_loop_in_that_folder(
    qtbot, project, tmp_path, monkeypatch
):
    builder = _Model("claude_oauth", [_write(1, "compose.yml", "services: {}\n"), _say("Done.")])
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    extra = _with_extra(panel, tmp_path)
    switched = []

    def switch(panel, folder):
        # What the Explorer's Set as Project does, as far as the chat sees.
        switched.append(folder)
        file_ops = FileOperations(EventBus())
        file_ops.set_project_root(folder)
        file_ops.set_extra_roots([project])
        panel.set_tools([], ToolRegistry(Sandbox(folder), file_ops))
        panel._get_project_root = lambda: folder
        return True

    monkeypatch.setattr(chat_review_loop, "ask_about_extra_folders", lambda *a: "switch")
    monkeypatch.setattr(chat_review_loop, "set_as_project", switch)
    monkeypatch.setattr(chat_review_loop, "confirm_providers", lambda *a, **k: True)

    state = await _run(panel, "in the django project add a compose file")

    assert switched == [extra]
    assert state.stop == Stop.APPROVED and state.project_name == "django"
    assert (extra / "compose.yml").read_text(encoding="utf-8") == "services: {}\n"
    assert not (project / "compose.yml").exists()
    assert any("django is now the project." in t for t in _texts(panel))


def test_a_switch_that_didnt_happen_doesnt_start_the_loop(qtbot, project, tmp_path, monkeypatch):
    builder = _Model("claude_oauth", [])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", []))
    _with_extra(panel, tmp_path)
    monkeypatch.setattr(chat_review_loop, "ask_about_extra_folders", lambda *a: "switch")

    # This panel has no Explorer to ask.
    assert start_loop(panel, "in the django project add a compose file") is False

    assert builder.requests == [] and not panel._workflow_running
    assert any("Couldn't make django the project" in t for t in _texts(panel))


def test_set_as_project_goes_through_the_explorer(qtbot, project, tmp_path):
    from types import SimpleNamespace

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    extra = _with_extra(panel, tmp_path)
    asked = []

    def emit(folder):
        asked.append(folder)
        panel._get_project_root = lambda: folder

    panel.file_explorer = SimpleNamespace(set_as_project_requested=SimpleNamespace(emit=emit))
    assert chat_review_loop.set_as_project(panel, extra) is True
    assert asked == [extra]

    # An Explorer that didn't switch (the folder went away, say) is not a success.
    panel.file_explorer = SimpleNamespace(
        set_as_project_requested=SimpleNamespace(emit=lambda folder: None)
    )
    panel._get_project_root = lambda: project
    assert chat_review_loop.set_as_project(panel, extra) is False


@pytest.mark.parametrize(
    ("names", "click", "answer"),
    [
        (["django"], "Set django as Project and start", "switch"),
        (["django"], "Start in pathfinder", "here"),
        (["django"], "Cancel", ""),
        (["django", "api"], "Start in pathfinder", "here"),
    ],
    ids=["switch", "here", "cancel", "two-folders"],
)
def test_the_question_about_an_extra_folder(qtbot, project, monkeypatch, names, click, answer):
    from PyQt6.QtWidgets import QMessageBox

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    seen = {}

    def show(box):
        seen["text"] = box.text() + " " + box.informativeText()
        seen["buttons"] = [b.text().replace("&", "") for b in box.buttons()]
        seen["clicked"] = next(b for b in box.buttons() if b.text().replace("&", "") == click)
        return 0

    monkeypatch.setattr(QMessageBox, "exec", show)
    monkeypatch.setattr(QMessageBox, "clickedButton", lambda box: seen["clicked"])

    assert chat_review_loop.ask_about_extra_folders(panel, names, "pathfinder") == answer

    assert "can only change files in the project, which is pathfinder" in seen["text"]
    # One click to switch only when it's clear which folder is meant.
    assert [b for b in seen["buttons"] if b.startswith("Set ")] == (
        ["Set django as Project and start"] if len(names) == 1 else []
    )


@pytest.mark.asyncio
async def test_the_builder_is_told_which_folder_it_can_change(qtbot, project):
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "x = 8\n"), _say("Done.")])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", [_verdict("approve")]))

    await _run(panel)

    system = builder.requests[0]["system"]
    assert "You can change files only in project" in system
    assert "read-only" in system and "say so in one or two lines and stop" in system


def test_a_paused_loop_from_another_project_doesnt_take_your_messages(
    qtbot, project, tmp_path, monkeypatch
):
    """After Set as Project every message was refused: "Reopen the original project"."""
    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._settings_for_test["review_loop.enabled"] = True
    state = LoopState.from_json(json.dumps({"task": "t", "store": "a" * 32}))
    state.builder_id, state.reviewer_id = BUILDER, REVIEWER
    state.project_key = panel._context_key(project)
    state.waiting_for_user = True
    state.finish(Stop.NEEDS_YOU)
    panel._saved_loop = state
    assert panel._loop_awaits_answer()

    other = tmp_path / "django"
    other.mkdir()
    panel._get_project_root = lambda: other
    started = []
    monkeypatch.setattr(
        chat_review_loop, "start_loop", lambda p, text, **kw: started.append(text) or True
    )
    panel._input.setPlainText("add a compose file")

    assert not panel._loop_awaits_answer()
    panel._on_send()

    assert started == ["add a compose file"]
    assert not any("Reopen the original project" in t for t in _texts(panel))


# ── A project folder you can't write to ─────────────────────────────


@pytest.mark.skipif(
    sys.platform == "win32" or getattr(os, "geteuid", lambda: 1)() == 0,
    reason="needs POSIX permissions, and a user they apply to",
)
def test_a_folder_you_cant_write_to_is_noticed(tmp_path):
    folder = tmp_path / "my project"
    folder.mkdir()
    assert chat_review_loop.unwritable_project(folder) == ""

    folder.chmod(0o555)
    try:
        problem = chat_review_loop.unwritable_project(folder)
    finally:
        folder.chmod(0o755)

    assert "**my project**" in problem and "can't create or change files" in problem
    # It is the user's own: permissions are the cause, and sudo isn't needed.
    assert f"chmod u+wx '{folder.resolve()}'" in problem
    assert "chown" not in problem and "sudo" not in problem


@pytest.fixture
def not_yours(tmp_path, monkeypatch):
    """An unwritable folder in the user's home; call it with the owner's id."""
    if sys.platform == "win32":
        pytest.skip("folders have no owner id")
    home = tmp_path / "home"
    folder = home / "my project"
    folder.mkdir(parents=True)
    monkeypatch.setattr(chat_review_loop.Path, "home", lambda: home)
    monkeypatch.setattr(chat_review_loop.os, "access", lambda *a: False)
    monkeypatch.setattr(chat_review_loop.os, "getuid", lambda: 1000)
    monkeypatch.setattr(chat_review_loop.os, "getgid", lambda: 1000)

    def owned_by(uid):
        monkeypatch.setattr(chat_review_loop, "_owner_uid", lambda _folder: uid)
        return folder

    return owned_by


def test_an_empty_folder_of_roots_comes_with_the_command_to_take_it_over(not_yours):
    folder = not_yours(0)

    problem = chat_review_loop.unwritable_project(folder)

    assert "belongs to **root**" in problem
    # Whole path and numeric ids: right in a root shell too, where ``~``
    # and ``$USER`` mean root's.
    assert f"```bash\nsudo chown 1000:1000 '{folder.resolve()}'\n```" in problem


def test_a_folder_of_roots_with_files_in_it_comes_with_a_warning(not_yours):
    folder = not_yours(0)
    (folder / "docker-compose.yml").touch()

    problem = chat_review_loop.unwritable_project(folder)

    assert "chown" not in problem
    assert "container-managed" in problem and "ask the owner" in problem


@pytest.mark.parametrize("reason", ["unreadable", "mount", "unknown_volume"])
def test_uncertain_root_folder_never_suggests_ownership_change(not_yours, monkeypatch, reason):
    folder = not_yours(0)
    if reason == "unreadable":

        def denied(self):
            raise PermissionError

        monkeypatch.setattr(type(folder), "iterdir", denied)
    elif reason == "mount":
        monkeypatch.setattr(type(folder), "is_mount", lambda self: True)
    else:
        monkeypatch.setattr(chat_review_loop, "_on_read_only_volume", lambda path: None)
    problem = chat_review_loop.unwritable_project(folder)
    assert "writable copy" in problem and "chown" not in problem


@pytest.mark.parametrize("outside", [True, False])
def test_permission_advice_uses_resolved_link_target(not_yours, tmp_path, outside):
    folder = not_yours(0)
    link = folder.parent / "alias"
    if outside:
        folder = tmp_path / "outside"
        folder.mkdir()
    link.symlink_to(folder, target_is_directory=True)
    problem = chat_review_loop.unwritable_project(link)
    if outside:
        assert "chown" not in problem
    else:
        assert f"sudo chown 1000:1000 '{folder.resolve()}'" in problem
        assert str(link) not in problem


def test_permission_command_preserves_quotes_and_markdown_as_one_path(not_yours):
    from polyglot_ai.ui.panels.chat_markdown import ChatMarkdown

    folder = not_yours(0).with_name("Sam's **[notes](https:example.org)** `x`")
    folder.mkdir()
    renderer = ChatMarkdown()
    html = renderer.render(chat_review_loop.unwritable_project(folder))
    assert "**[notes](https:example.org)** `x`" in html.split("</p>", 1)[0]
    copies = [code for action, _, _, code in renderer.snippets.values() if action == "Copy"]
    assert len(copies) == 1
    assert shlex.split(copies[0]) == ["sudo", "chown", "1000:1000", str(folder.resolve())]


@pytest.mark.parametrize(
    "name", ["hello\n```bash\nexample\n```\nend", "dir\rname", "path\u202etest"]
)
def test_nonprinting_path_cannot_create_chat_snippets(not_yours, name):
    from polyglot_ai.ui.panels.chat_markdown import ChatMarkdown

    folder = not_yours(0).with_name(name)
    folder.mkdir()
    renderer = ChatMarkdown()
    problem = chat_review_loop.unwritable_project(folder)
    renderer.render(problem)
    assert name not in problem
    assert "sudo" not in problem and not renderer.snippets


def test_broken_and_circular_project_links_give_no_commands(not_yours):
    folder = not_yours(0)
    broken = folder.parent / "broken"
    broken.symlink_to(folder / "missing", target_is_directory=True)
    cycle = folder.parent / "cycle"
    cycle.symlink_to(cycle, target_is_directory=True)
    for link in (broken, cycle):
        problem = chat_review_loop.unwritable_project(link)
        assert "link" in problem and "chown" not in problem and "chmod" not in problem


def test_missing_and_replaced_project_paths(tmp_path):
    folder = tmp_path / "old"
    folder.mkdir()
    folder.rmdir()
    assert "missing" in chat_review_loop.unwritable_project(folder)
    folder.touch()
    folder.chmod(0o755)
    assert "no longer a directory" in chat_review_loop.unwritable_project(folder)
    assert "file" in chat_review_loop.unwritable_project(folder / "nested")


def test_a_file_in_the_path_is_named_when_the_system_says_not_found(tmp_path, monkeypatch):
    """Windows reports it as a missing path, not as "not a directory"."""
    (tmp_path / "old").touch()

    def not_found(self, *, strict):
        raise FileNotFoundError

    with monkeypatch.context() as patch:
        patch.setattr(type(tmp_path), "resolve", not_found)
        nested = chat_review_loop.unwritable_project(tmp_path / "old" / "nested" / "deeper")
        missing = chat_review_loop.unwritable_project(tmp_path / "gone")
    assert "is a file" in nested
    assert "missing" in missing


def test_inaccessible_parent_never_suggests_changing_the_project(tmp_path, monkeypatch):
    def denied(self, *, strict):
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(type(tmp_path), "resolve", denied)
        problem = chat_review_loop.unwritable_project(tmp_path / "project")
    assert "parent folders" in problem and "chmod" not in problem and "chown" not in problem


def test_owner_with_write_and_search_permissions_gets_no_chmod(not_yours):
    folder = not_yours(1000)
    folder.chmod(0o700)
    problem = chat_review_loop.unwritable_project(folder)
    assert "access controls" in problem and "chmod" not in problem and "chown" not in problem


def test_another_users_folder_is_not_offered_for_taking_over(not_yours):
    """A shared project or a container's volume belongs to somebody on purpose."""
    problem = chat_review_loop.unwritable_project(not_yours(987654))

    assert "belongs to **user 987654**" in problem
    assert "ask the owner" in problem and "writable copy" in problem
    assert "chown" not in problem


def test_a_folder_of_roots_outside_home_is_not_offered_for_taking_over(
    not_yours, tmp_path, monkeypatch
):
    folder = not_yours(0)
    monkeypatch.setattr(chat_review_loop.Path, "home", lambda: tmp_path / "elsewhere")

    problem = chat_review_loop.unwritable_project(folder)

    assert "belongs to **root**" in problem and "chown" not in problem


def test_a_read_only_volume_is_named_as_the_cause(not_yours, monkeypatch):
    monkeypatch.setattr(chat_review_loop, "_on_read_only_volume", lambda _folder: True)

    problem = chat_review_loop.unwritable_project(not_yours(0))

    assert "read-only volume" in problem and "chown" not in problem


def test_a_loop_doesnt_start_in_a_folder_it_cant_write_to(qtbot, project, monkeypatch):
    """It used to plan the whole task, fail every write, and only then say so."""
    builder = _Model("claude_oauth", [])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", []))
    panel._settings_for_test["review_loop.enabled"] = True
    checked = []
    monkeypatch.setattr(
        chat_review_loop,
        "unwritable_project",
        lambda root: checked.append(root) or "You can't create or change files there.",
    )
    panel._input.setPlainText("Add a retry limit")

    panel._on_send()

    assert checked == [project]
    assert builder.requests == [] and not panel._workflow_running
    assert panel._input.toPlainText() == "Add a retry limit"
    assert any("The review loop was not started. You can't create" in t for t in _texts(panel))


@pytest.mark.asyncio
async def test_a_reply_is_kept_while_the_folder_is_still_unwritable(qtbot, project, monkeypatch):
    builder = _Model(
        "claude_oauth",
        [
            _say("Every write failed: permission denied."),
            _write(1, "src/upload.py", "retries = 3\n"),
            _say("Done."),
        ],
    )
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", [_verdict("approve")]))
    state = await _run(panel)
    assert state.stop == Stop.NEEDS_YOU
    sent = len(builder.requests)

    monkeypatch.setattr(chat_review_loop, "unwritable_project", lambda root: "Still not yours.")
    panel._input.setPlainText("done")
    panel._on_send()

    assert len(builder.requests) == sent and not panel._workflow_running
    assert panel._input.toPlainText() == "done"
    assert any("The loop is still paused. Still not yours." in t for t in _texts(panel))

    monkeypatch.setattr(chat_review_loop, "unwritable_project", lambda root: "")
    panel._on_send()
    await asyncio.wait_for(panel._workflow_task, timeout=20)

    assert state.stop == Stop.APPROVED and state.answers == ["done"]


# ── Checks run inside containers ────────────────────────────────────


@pytest.mark.parametrize(
    ("command", "counts"),
    [
        ("docker compose exec -T backend python manage.py test", True),
        ("docker compose exec -T backend python manage.py check", True),
        ("docker compose exec -T frontend npx next build --no-lint", True),
        ("docker compose run --rm backend pytest -q", True),
        ("docker compose -f dev.yml exec --user app backend pytest", True),
        ("docker-compose exec web npm test", True),
        ("podman exec web pytest", True),
        ("docker compose config", True),
        ("docker compose build", True),
        ("docker build .", True),
        ("python manage.py test", True),
        ("npx tsc --noEmit", True),
        ("pytest -q", True),
        # Commands real loops ran that were reported as "none were run".
        ("docker compose -p x --env-file .env.example run --rm --build web npm test", True),
        ("docker run --rm -v /home/me/lab:/repo:ro -w /repo lab/ci-tools:1 ci/lint.sh", True),
        ("ci/lint.sh", True),
        ("bash ./scripts/run-unit-tests.sh", True),
        ("shellcheck ci/lint.sh ci/helm.sh", True),
        ("yamllint .", True),
        ("python3 -m yamllint .", True),
        ("helm lint charts/web -f values.yaml", True),
        ("terraform validate", True),
        ("ansible-playbook site.yml --syntax-check", True),
        ("bash -n ci/lint.sh", True),
        ("CI=1 npm test", True),
        ("env CI=1 NODE_ENV=test npm test", True),
        ("uv run pytest -q", True),
        # Named for more than checking, outside the project, or steered elsewhere.
        ("ci/test-and-deploy.sh", False),
        ("ci/verify.sh", False),
        ("ci/report.sh", False),
        ("/tmp/lint.sh", False),
        ("../lint.sh", False),
        ("bash -c ci/lint.sh", False),
        ("test -f ci/lint.sh", False),
        ("helm install web charts/web", False),
        ("terraform apply", False),
        ("ansible-playbook site.yml", False),
        ("env PATH=/tmp/bin:/usr/bin ci/lint.sh", False),
        ("PYTEST_ADDOPTS=--co pytest", False),
        ("MAKEFLAGS=-n make test", False),
        ("CI=1", False),
        ("env", False),
        ("uv run server.py", False),
        ("yamllint --list-files .", False),
        ("python -m yamllint --list-files .", False),
        ("shellcheck --list-optional", False),
        ("tflint --init", False),
        ("ansible-lint -L", False),
        ("ansible-playbook --syntax-check --list-hosts site.yml", False),
        ("terraform validate -help", False),
        ("uv run pytest --co", False),
        ("poetry run python -m pytest --collectonly", False),
        ("npm test -- --listTests", False),
        ("docker run -e PYTEST_ADDOPTS=--co ci pytest", False),
        ("docker run --env=PYTEST_ADDOPTS=--co ci pytest", False),
        ("docker compose exec --env PYTEST_ADDOPTS backend pytest", False),
        ("podman run --env-file .env ci pytest", False),
        ("docker compose run --env-file=.env ci pytest", False),
        ("docker compose exec -e CI=1 backend uv run pytest", True),
        ("docker run --env=CI=true ci env NODE_ENV=test npm test", True),
        ("docker run ci env PYTEST_ADDOPTS=--co pytest", False),
        ("uv run env MAKEFLAGS=-n make test", False),
        ("docker exec web poetry run env PATH=bin pytest", False),
        # Starting, looking and changing things are not checks.
        ("docker compose up -d", False),
        ("docker compose ps", False),
        ("docker compose exec backend python manage.py migrate", False),
        ("docker compose exec backend sh", False),
        ("docker compose exec backend", False),
        ("python manage.py runserver", False),
        ("npx cowsay hi", False),
        ("curl -s http://127.0.0.1:8000/api/health/", False),
        # Options that change what runs, or hide its result: not read as a check.
        ("docker compose exec -d backend pytest", False),
        ("docker compose run --entrypoint sh backend pytest", False),
        ("docker compose exec --privileged backend pytest", False),
    ],
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_what_counts_as_a_check(command, counts):
    assert chat_review_loop.is_check(command) is counts


@pytest.mark.parametrize("command", ["ci/lint.sh", "helm lint charts/web", "uv run pytest"])
def test_counting_as_a_check_does_not_let_agent_mode_run_it_unasked(command):
    from polyglot_ai.core.ai.tools.agent_policy import is_agent_approved

    assert chat_review_loop.is_check(command)
    assert not is_agent_approved("shell_exec", {"command": command})


def test_a_dry_run_inside_a_container_is_still_not_a_check():
    call = _shell(1, "docker compose exec -T backend python manage.py check --dry-run")
    assert chat_review_loop.check_command(call) == ""
    call = _shell(2, "docker compose exec -T backend python manage.py check")
    assert chat_review_loop.check_command(call).endswith("manage.py check")


def test_a_project_checked_inside_its_containers_has_checks():
    """django: every check ran in a container, and the report said "none were run"."""
    from polyglot_ai.core.ai.models import Message

    calls = [
        _shell(1, "docker compose config"),
        _shell(2, "docker compose up -d"),
        _shell(3, "docker compose exec -T backend python manage.py test"),
        _shell(4, "docker compose exec -T frontend npx next build --no-lint"),
    ]
    messages = [Message(role="assistant", content=None, tool_calls=calls)]
    messages += [
        Message(role="tool", content="services: {}", tool_call_id="t1"),
        Message(role="tool", content="Started", tool_call_id="t2"),
        Message(role="tool", content="Ran 7 tests\nOK", tool_call_id="t3"),
        Message(role="tool", content="Build failed\n[exit code: 1]", tool_call_id="t4"),
    ]

    checks = {c["command"]: c for c in checks_run(messages, {f"t{i}": "a" * 64 for i in (1, 3, 4)})}

    assert list(checks) == [
        calls[i].arguments and json.loads(calls[i].arguments)["command"] for i in (0, 2, 3)
    ]
    assert checks["docker compose config"]["passed"]
    test = checks["docker compose exec -T backend python manage.py test"]
    assert test["passed"] and test["kind"] == "test"
    build = checks["docker compose exec -T frontend npx next build --no-lint"]
    assert not build["passed"] and build["kind"] == "build" and build["exit"] == 1


# ── The button that continues a stopped loop says what it does ──────


@pytest.mark.parametrize(
    ("stopped_in", "label", "sentence"),
    [
        ("review", "Start review", "GPT-5.6 Sol reviews the changes (review 2 of 3)"),
        ("build", "Continue build", "Claude Opus 4.8 carries on with the task"),
        ("fix", "Continue fix", "Claude Opus 4.8 carries on fixing what the review found"),
        ("", "Start review", "reviews the changes"),  # a loop saved before phases
    ],
    ids=["review", "build", "fix", "older-loop"],
)
def test_the_next_step_is_named(stopped_in, label, sentence):
    state = LoopState.from_json(json.dumps({"task": "t", "store": "a" * 32}))
    state.builder_id, state.reviewer_id = BUILDER, REVIEWER
    state.round, state.stopped_in = 1, stopped_in

    button, what_next = chat_review_loop.next_step(state)

    assert button == label
    assert sentence in what_next and f"**{label}**" in what_next


@pytest.mark.asyncio
async def test_a_stopped_loop_says_who_goes_next_and_the_button_matches(qtbot, project):
    """ "Resume loop" didn't say the click sends the changes to the reviewer."""
    failing = StreamChunk(delta_content="No allowance", finish_reason="error")
    failing.error_kind = "usage_limit"
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "a\n"), _say("Done.")])
    reviewer = _Model("openai_oauth", [[failing], _verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    assert state.stop == Stop.LIMIT
    assert set(_buttons(panel)) == {"Start review", "Copy report", "View changes"}
    assert any(
        "**Next:** GPT-5.6 Sol reviews the changes (review 1 of 3)" in t for t in _texts(panel)
    )

    _resume(panel).click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)

    assert state.stop == Stop.APPROVED


@pytest.mark.asyncio
async def test_a_finished_loop_has_no_next_step(qtbot, project):
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "a\n"), _say("Done.")])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", [_verdict("approve")]))

    state = await _run(panel)

    assert state.stop == Stop.APPROVED and _resume(panel) is None
    assert not any("**Next:**" in t for t in _texts(panel))


@pytest.mark.parametrize(
    "first,second,folders",
    [
        ("pytest", "pytest", ("backend", "frontend")),
        (
            "pytest " + "tests/unit/long_path.py " * 12 + "a.py",
            "pytest " + "tests/unit/long_path.py " * 12 + "b.py",
            (".", "."),
        ),
    ],
)
def test_distinct_checks_survive_resume(first, second, folders):
    from polyglot_ai.core.ai.models import Message
    from polyglot_ai.core.review.loop import LoopConfig

    def run(command, folder, output):
        call = _shell(1, command)
        call.arguments = json.dumps({"command": command, "workdir": folder})
        return checks_run(
            [
                Message(role="assistant", content=None, tool_calls=[call]),
                Message(role="tool", content=output, tool_call_id=call.id),
            ],
            {call.id: "snapshot"},
        )

    state = LoopState(task="test", config=LoopConfig(), last_tree="snapshot")
    state.checks = run(first, folders[0], "failed\n[exit code: 1]")
    restored = LoopState.from_json(state.to_json())
    restored.checks = chat_review_loop.combine_checks(
        [*restored.checks, *run(second, folders[1], "passed")]
    )
    assert len(restored.checks) == 2
    assert len({c["command"] for c in restored.checks}) == 2
    assert not restored.checks_ok()
    restored.checks = chat_review_loop.combine_checks(
        [*restored.checks, *run(first, folders[0], "passed")]
    )
    assert len(restored.checks) == 2 and restored.checks_ok()


@pytest.mark.parametrize(
    "command,counts",
    [
        ("docker compose build --print", False),
        ("docker compose build --print=true", False),
        ("docker build --call=outline .", False),
        ("docker compose config --services", False),
        ("docker compose config --format json", True),
        ("docker compose config --format=yaml", True),
        ("docker compose config --quiet", True),
        ("docker compose exec backend pytest --collect-only", False),
        ("docker compose build --no-cache backend", True),
    ],
)
def test_container_checks_require_actual_verification(command, counts):
    from polyglot_ai.core.ai.models import Message

    call = _shell(1, command)
    assert (
        bool(
            checks_run(
                [
                    Message(role="assistant", content=None, tool_calls=[call]),
                    Message(role="tool", content="ok", tool_call_id=call.id),
                ]
            )
        )
        == counts
    )


# ── What the builder says about its own work ────────────────────────


def _edited(*replies) -> _Model:
    return _Model("claude_oauth", [_write(1, "src/upload.py", "retries = 5\n"), *replies])


@pytest.mark.asyncio
async def test_finished_work_goes_to_review_whatever_its_last_sentence(qtbot, project):
    """A courtesy question after finished work used to pause the loop for an answer."""
    builder = _edited(_say("Capped at 5.\nSTATUS: completed\n\nWant me to walk you through it?"))
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    assert state.stop == Stop.APPROVED and len(reviewer.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("line", "detail"),
    [
        (
            "STATUS: blocked — Docker isn't running",
            "The builder is blocked: Docker isn't running. Reply to continue this loop.",
        ),
        (
            "STATUS: needs_input — three retries or five",
            "The builder needs a decision from you: three retries or five. "
            "Reply to continue this loop.",
        ),
        ("STATUS: blocked", "The builder is blocked. Reply to continue this loop."),
        (
            # The model's own full stop, or question mark, is not doubled.
            "STATUS: blocked — the lockfile is missing.",
            "The builder is blocked: the lockfile is missing. Reply to continue this loop.",
        ),
        (
            "STATUS: needs_input — three retries or five?",
            "The builder needs a decision from you: three retries or five? "
            "Reply to continue this loop.",
        ),
    ],
    ids=["blocked", "needs-input", "no-note", "own-full-stop", "question"],
)
async def test_a_builder_that_says_it_needs_you_pauses_without_a_question_mark(
    qtbot, project, line, detail
):
    builder = _edited(_say("I changed the limit.\n" + line))
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    assert state.stop == Stop.NEEDS_YOU and state.waiting_for_user
    assert state.stop_detail == detail
    assert not reviewer.requests  # nothing is reviewed until you have answered
    # Your answer continues the same loop, and then it is reviewed.
    builder.script.append(_say("Used five.\nSTATUS: completed"))
    panel._input.setPlainText("Five")
    panel._on_send()
    await panel._workflow_task
    assert state.stop == Stop.APPROVED and state.answers == ["Five"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("line", "shown"),
    [
        ("STATUS: partial — the tests are left", "unfinished work"),
        ("STATUS: verification_failed — two tests fail", "failing checks"),
    ],
    ids=["partial", "verification-failed"],
)
async def test_unfinished_work_is_sent_back_to_the_builder_not_to_you(qtbot, project, line, shown):
    builder = _edited(_say("Half way.\n" + line), _say("All of it now.\nSTATUS: completed"))
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    assert state.stop == Stop.APPROVED
    sent = builder.requests[2]["messages"][-1]
    assert sent["role"] == "user" and sent["content"] == chat_review_loop._KEEP_GOING
    assert f"**Continue** · the builder reported {shown}" in _texts(panel)
    # The app's nudge is the app's, not something you said.
    nudge = [m for m in panel._current_conversation.messages if m.content == sent["content"]]
    assert [m.origin for m in nudge] == ["app"]
    assert len(reviewer.requests) == 1


@pytest.mark.asyncio
async def test_a_builder_that_stays_unfinished_is_handed_to_you_after_two_tries(qtbot, project):
    again = "Still going.\nSTATUS: partial — the tests are left"
    builder = _edited(_say(again), _say(again), _say(again), _say("never asked for"))
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    assert state.stop == Stop.NEEDS_YOU and state.waiting_for_user
    assert state.stop_detail == (
        "The builder says the work is not finished: the tests are left. Reply to continue this loop."
    )
    assert len(builder.requests) == 4  # the edit, then three replies: two nudges
    assert chat_review_loop.MAX_KEEP_GOING == 2
    assert not reviewer.requests


@pytest.mark.asyncio
async def test_an_old_unfinished_status_doesnt_outlive_the_work_that_finished_it(qtbot, project):
    """Sent back once, the builder finishes and forgets the STATUS line."""
    builder = _edited(
        _say("Half way.\nSTATUS: partial — the tests are left"), _say("All done now.")
    )
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    # Two for the work, one to carry on, one for the commit message.
    assert state.stop == Stop.APPROVED and len(builder.requests) == 4


@pytest.mark.asyncio
async def test_the_status_in_the_summary_counts_when_a_later_answer_has_none(qtbot, project):
    """The app's own "are you done?" check is answered after the summary."""
    builder = _edited(_say("Stuck.\nSTATUS: blocked — no database"), _say("Checked."))
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", []))
    panel._settings_for_test["ai.completion_check"] = True

    state = await _run(panel)

    assert state.stop == Stop.NEEDS_YOU
    assert state.stop_detail.startswith("The builder is blocked: no database")


@pytest.mark.asyncio
async def test_without_a_status_line_a_closing_question_still_pauses(qtbot, project):
    builder = _edited(_say("Should the limit be 3 or 5?"))
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", []))

    state = await _run(panel)

    assert state.stop == Stop.NEEDS_YOU
    assert state.stop_detail == "Send your answer to continue this loop."


@pytest.mark.asyncio
async def test_the_builder_is_told_how_to_work_and_how_to_report(qtbot, project):
    builder = _edited(_say("Done.\nSTATUS: completed"))
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", [_verdict("approve")]))

    await _run(panel)

    told = builder.requests[0]["system"]
    for line in (
        "STATUS: completed\n",
        "STATUS: needs_input — the decision you need\n",
        "STATUS: blocked — what stops you\n",
        "STATUS: verification_failed — what still fails\n",
        "STATUS: partial — what is left\n",
        "Before you change anything: read the whole request",
        "what depends on them and the tests that cover them",
        "fix causes, not symptoms",
        "add a regression test",
        "Say where you are at natural milestones",
        "read your own final diff",
        "Say what you could not verify.",
    ):
        assert line in told, line


# ── What the reviewer has to show ───────────────────────────────────

BARE_FINDING = {k: v for k, v in FINDING.items() if k != "evidence"}


@pytest.mark.asyncio
async def test_the_reviewer_is_asked_once_for_missing_evidence(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = forever\n"),
            _say("Done.\nSTATUS: completed"),
            _write(2, "src/upload.py", "retries = 5\n"),
            _say("F1: fixed — capped\nSTATUS: completed"),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(findings=[BARE_FINDING]),
            _verdict(findings=[FINDING]),
            _verdict("approve", previous=[{"id": "F1", "status": "fixed"}]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    assert state.stop == Stop.APPROVED and state.round == 2
    asked = reviewer.requests[1]["messages"][-1]["content"]
    assert asked.startswith("These findings have no evidence:\n- Retries never stop\n")
    assert state.ledger["F1"].evidence == "retries = forever"
    # The builder was given the evidence, not a bare claim.
    assert "retries = forever" in builder.requests[2]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_a_finding_the_reviewer_cant_back_up_is_not_sent_to_the_builder(qtbot, project):
    builder = _edited(_say("Done.\nSTATUS: completed"))
    reviewer = _Model(
        "openai_oauth",
        [_verdict(findings=[BARE_FINDING]), _verdict(findings=[BARE_FINDING]), _verdict("approve")],
    )
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    assert len(reviewer.requests) == 2  # asked once for the evidence, not again
    assert len(builder.requests) == 2  # nothing came back to fix
    assert state.stop == Stop.FAILED and not state.rounds
    assert state.stop_detail == (
        "The reviewer asked for changes but showed no evidence for its finding, even when "
        "asked: Retries never stop. Nothing was sent to the builder."
    )
    # The review can be asked for again, and counts as the same round.
    _resume(panel).click()
    await panel._workflow_task
    assert state.stop == Stop.APPROVED and state.round == 1


@pytest.mark.asyncio
async def test_an_approval_that_leaves_part_of_the_request_out_is_sent_back(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = 5\n"),
            _say("Done.\nSTATUS: completed"),
            _write(2, "src/test_upload.py", "def test_limit(): pass\n"),
            _say("F1: fixed — added the test\nSTATUS: completed"),
        ],
    )

    def reply(verdict, status, previous=()):
        body = {
            "verdict": verdict,
            "summary": "s",
            "findings": [],
            "previous": list(previous),
            "requirements": [
                {"text": "Add a retry limit", "status": "met"},
                {"text": "Test it", "status": status, "note": "no test added"},
            ],
        }
        return _say(json.dumps(body))

    reviewer = _Model(
        "openai_oauth",
        [reply("approve", "missing"), reply("approve", "met", [{"id": "F1", "status": "fixed"}])],
    )
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel, "Add a retry limit and test it")

    assert state.stop == Stop.APPROVED and state.round == 2
    assert state.ledger["F1"].title == "Not done: Test it"
    assert "Not done: Test it" in builder.requests[2]["messages"][-1]["content"]
    shown = "\n".join(_texts(panel))
    assert "| What you asked for | Review |" in shown
    assert "| Test it | missing: no test added |" in shown
    assert [r["status"] for r in state.requirements] == ["met", "met"]


# ── How far the reviewer looks ──────────────────────────────────────


def _indexed(panel, project):
    from polyglot_ai.core.ai.context import ContextBuilder
    from polyglot_ai.core.indexer import ProjectIndexer

    indexer = ProjectIndexer()
    indexer._build_sync(project)
    assert indexer.is_ready
    context = ContextBuilder(project)
    context.set_indexer(indexer)
    panel._context_builder = context
    return indexer


def _offered(model: _Model) -> list[str]:
    return [tool["function"]["name"] for tool in model.requests[0]["tools"]]


def _find(i: int, query: str) -> list[StreamChunk]:
    call = {
        "index": 0,
        "id": f"r{i}",
        "function": {"name": "related_files", "arguments": json.dumps({"query": query})},
    }
    return [StreamChunk(tool_calls=[call], finish_reason="tool_calls")]


@pytest.mark.asyncio
async def test_a_standard_review_can_ask_the_project_index_for_related_files(qtbot, project):
    builder = _edited(_say("Done.\nSTATUS: completed"))
    reviewer = _Model("openai_oauth", [_find(1, "upload retries"), _verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    _indexed(panel, project)

    state = await _run(panel)

    assert state.stop == Stop.APPROVED
    assert "related_files" in _offered(reviewer) and "file_write" not in _offered(reviewer)
    assert "Depth: standard." in reviewer.requests[0]["system"]
    assert "related_files" in reviewer.requests[0]["system"]
    answer = reviewer.requests[1]["messages"][-1]
    assert answer["role"] == "tool" and "src/upload.py" in answer["content"].splitlines()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("depth", "context"),
    [
        ("standard", "smart"),
        ("deep", "deep"),
        ("quick", "smart"),
        ("standard", "off"),
        ("deep", "disabled"),
        ("standard", "minimal"),
        ("deep", "excluded"),
    ],
)
async def test_the_reviewer_is_shown_where_the_changed_code_is_used(qtbot, project, depth, context):
    (project / "src" / "upload.py").write_text(
        "def retry_upload(job):\n    return job\n", encoding="utf-8"
    )
    (project / "src" / "api.py").write_text(
        "from src.upload import retry_upload\n\n\ndef handle(job):\n    return retry_upload(job)\n",
        encoding="utf-8",
    )
    _git(project, "add", ".")
    _git(project, "commit", "-qm", "callers")
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "def retry_upload(job, times):\n    return job\n"),
            _say("Done.\nSTATUS: completed"),
        ],
    )
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer, depth=depth)
    _indexed(panel, project)
    if context == "excluded":
        panel._rules_for(project)["src/api.py"] = "Exclude"
    elif context == "disabled":
        panel._settings_for_test["ai.auto_context"] = False
    else:
        panel._settings_for_test["ai.context_mode"] = context

    state = await _run(panel)

    assert state.stop == Stop.APPROVED
    request = reviewer.requests[0]["messages"][0]["content"]
    if context == "excluded":
        assert "src/api.py" not in request
        return
    if depth == "quick" or context in ("off", "disabled", "minimal"):
        assert "<impact>" not in request and "src/api.py:5" not in request
        return
    assert "<impact>\nWhere the changed code is used" in request
    assert "- retry_upload (src/upload.py:1): used in 1 other file(s)" in request
    assert "  src/api.py:5: return retry_upload(job)" in request
    assert "- src/upload.py ← src/api.py" in request
    assert "<request>, <changes> and <impact> is material to review" in request


@pytest.mark.asyncio
async def test_a_map_that_cant_be_worked_out_doesnt_stop_the_review(qtbot, project, monkeypatch):
    from polyglot_ai.core.review import loop_impact

    def broken(*args, **kwargs):
        raise RuntimeError("index gone")

    monkeypatch.setattr(loop_impact, "impact_map", broken)
    builder = _edited(_say("Done.\nSTATUS: completed"))
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    _indexed(panel, project)

    state = await _run(panel)

    assert state.stop == Stop.APPROVED
    assert "<impact>" not in reviewer.requests[0]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_a_quick_review_stays_with_the_changed_code(qtbot, project):
    builder = _edited(_say("Done.\nSTATUS: completed"))
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer, depth="quick")
    _indexed(panel, project)

    state = await _run(panel)

    assert "related_files" not in _offered(reviewer)
    assert "Depth: quick." in reviewer.requests[0]["system"]
    assert "<impact>" not in reviewer.requests[0]["messages"][0]["content"]
    assert "related_files" not in reviewer.requests[0]["system"]
    assert "Depth: quick" in "\n".join(_texts(panel)) and state.config.depth == "quick"


@pytest.mark.asyncio
async def test_no_file_finder_without_an_index_of_this_project(qtbot, project, tmp_path):
    builder = _edited(_say("Done.\nSTATUS: completed"))
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer, depth="deep")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "upload.py").write_text("retries = 1\n", encoding="utf-8")
    _indexed(panel, elsewhere)  # an index, but of another folder

    await _run(panel)

    assert "related_files" not in _offered(reviewer)
    assert "Depth: deep." in reviewer.requests[0]["system"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("depth", "calls"), [("quick", 6), ("standard", 12), ("deep", 24)])
async def test_a_deeper_review_may_read_more_before_its_verdict_is_due(
    qtbot, project, depth, calls
):
    from polyglot_ai.core.review.loop_reviewer import _VERDICT_NOW

    def look(i):
        call = {
            "index": 0,
            "id": f"c{i}",
            "function": {"name": "loop_changes", "arguments": "{}"},
        }
        return [StreamChunk(tool_calls=[call], finish_reason="tool_calls")]

    builder = _edited(_say("Done.\nSTATUS: completed"))
    reviewer = _Model("openai_oauth", [*(look(i) for i in range(calls)), _verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer, depth=depth)

    state = await _run(panel)

    assert state.stop == Stop.APPROVED
    told = [
        index
        for index, request in enumerate(reviewer.requests)
        if request["messages"][-1]["content"] == _VERDICT_NOW
    ]
    assert told == [calls]  # told once, after exactly this many rounds of reading


def test_the_file_finder_lists_only_what_the_reviewer_may_read(project):
    from types import SimpleNamespace

    ops = FileOperations(EventBus())
    ops.set_project_root(project)
    asked = []

    def query(text, top_k, deep):
        asked.append((text, top_k, deep))
        return [(".env", 9.0), ("src/upload.py", 4.0), (".git/config", 1.0)]

    index = SimpleNamespace(query=query)
    found = chat_review_loop.related_files(index, ops, json.dumps({"query": "x" * 600}), True)

    assert found == "src/upload.py"
    assert asked == [("x" * 500, 12, True)]
    assert chat_review_loop.related_files(index, ops, "{}", False) == "Error: give a query."
    assert chat_review_loop.related_files(index, ops, "not json", False) == "Error: give a query."
    index.query = lambda *a, **k: []
    assert chat_review_loop.related_files(index, ops, '{"query": "x"}', False).startswith(
        "No related files found."
    )

    def broken(*a, **k):
        raise RuntimeError("index gone")

    index.query = broken
    assert chat_review_loop.related_files(index, ops, '{"query": "x"}', False).startswith(
        "Error: the project index is not available."
    )


def test_the_loop_command_takes_a_depth():
    assert parse_loop_command("--depth deep Add a retry limit") == (
        "Add a retry limit",
        {"depth": "deep"},
    )


def test_choosing_a_depth_sets_its_usual_rounds_and_is_saved(qtbot, project):
    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    saved = {}
    panel._save_setting = saved.__setitem__
    setup = chat_review_loop.LoopSetup(panel)
    qtbot.addWidget(setup)
    assert setup.depth.currentData() == "standard"
    assert [setup.depth.itemText(i) for i in range(setup.depth.count())] == [
        "Quick",
        "Standard",
        "Deep",
    ]

    for depth, rounds in (("deep", 5), ("quick", 2), ("standard", 3)):
        setup.depth.setCurrentIndex(setup.depth.findData(depth))
        assert setup.rounds.value() == rounds
        assert saved[chat_review_loop.CONFIG_KEY]["depth"] == depth
        assert saved[chat_review_loop.CONFIG_KEY]["max_rounds"] == rounds

    # The number of rounds stays yours to change.
    setup.rounds.setValue(4)
    assert (
        saved[chat_review_loop.CONFIG_KEY] | {"depth": "standard", "max_rounds": 4}
        == saved[chat_review_loop.CONFIG_KEY]
    )
    assert setup.config().depth == "standard" and setup.config().max_rounds == 4


@pytest.mark.asyncio
async def test_approval_omitting_docs_after_a_code_fix_needs_another_round(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = forever\n"),
            _say("STATUS: completed"),
            _write(2, "src/upload.py", "retries = 5\n"),
            _say("F1: fixed — capped\nSTATUS: completed"),
            _write(3, "README.md", "Upload retries are capped at five.\n"),
            _say("F2: fixed — documented\nSTATUS: completed"),
        ],
    )
    first = {
        "verdict": "changes_requested",
        "findings": [FINDING],
        "requirements": [{"text": "Update the docs", "status": "missing"}],
    }
    reviewer = _Model(
        "openai_oauth",
        [
            _say(json.dumps(first)),
            _verdict("approve", previous=[{"id": "F1", "status": "fixed"}]),
            _verdict("approve", previous=[{"id": "F2", "status": "fixed"}]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)
    state = await _run(panel, "Cap retries and update the docs")
    assert state.stop == Stop.APPROVED and state.round == 3
    assert state.requirements[0]["status"] == "met"
    assert "Update the docs" in builder.requests[2]["messages"][-1]["content"]
    assert "Update the docs" in builder.requests[4]["messages"][-1]["content"]
    assert (project / "README.md").is_file()


@pytest.mark.asyncio
async def test_corrected_builder_status_stops_before_review(qtbot, project):
    builder = _edited(_say("STATUS: completed\nSTATUS: blocked — need access"))
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    state = await _run(panel)
    assert state.stop == Stop.NEEDS_YOU
    assert "need access" in state.stop_detail
    assert not reviewer.requests


# ── Telling a user who has left the window ──────────────────────────


@pytest.mark.parametrize(
    ("stop", "detail", "waiting", "said"),
    [
        (
            Stop.APPROVED,
            "",
            False,
            (
                "Review loop approved",
                "The reviewer approved the changes (round 2 of 3). Ready to commit.",
                True,
            ),
        ),
        (
            Stop.NEEDS_YOU,
            "The builder is blocked: no database. Reply to continue this loop.",
            True,
            (
                "Review loop needs you",
                "Paused: the builder needs an answer from you (round 2 of 3). "
                "The builder is blocked: no database. Reply to continue this loop.",
                False,
            ),
        ),
        (
            Stop.DISAGREEMENT,
            "",
            False,
            (
                "Review loop needs you",
                "Stopped: the models disagree, and it's your call (round 2 of 3)",
                False,
            ),
        ),
        (
            Stop.LIMIT,
            "GPT: usage limit.",
            False,
            (
                "Review loop stopped",
                "Stopped: a provider's limit was reached (round 2 of 3). GPT: usage limit.",
                False,
            ),
        ),
    ],
    ids=["approved", "needs-you", "disagreement", "limit"],
)
def test_what_a_loop_says_when_it_ends_while_you_are_away(stop, detail, waiting, said):
    from polyglot_ai.core.review.loop import LoopConfig

    state = LoopState(task="t", config=LoopConfig(max_rounds=3))
    state.round, state.waiting_for_user = 2, waiting
    state.finish(stop, detail)
    assert chat_review_loop.end_notification(state) == said


@pytest.mark.asyncio
async def test_a_loop_reports_its_end_once_and_not_as_an_ordinary_reply(qtbot, project):
    builder = _edited(_say("Done.\nSTATUS: completed"))
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", [_verdict("approve")]))
    said, turns = [], []

    class _Notifier:
        def needs_you(self, title, body, level=None):
            said.append((title, getattr(level, "value", level)))

        def turn_finished(self, elapsed, **kw):
            turns.append(elapsed)

    panel._app_notifier = lambda: _Notifier()

    await _run(panel)

    assert said == [("Review loop approved", "success")]
    assert turns == []  # each builder turn is part of the loop, not a reply of its own


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "said"),
    [
        ("needs an npm install; npm ci follows.", "needs an npm install; npm ci follows."),
        ("no network", "no network."),
    ],
    ids=["own-full-stop", "none"],
)
async def test_a_finding_the_builder_cannot_fix_pauses_with_what_it_did_fix(
    qtbot, project, reason, said
):
    second = {**FINDING, "title": "No lockfile", "file": "package.json"}
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = forever\n"),
            _say("Done.\nSTATUS: completed"),
            _write(2, "src/upload.py", "retries = 5\n"),
            _say(f"F1: fixed — capped at 5\nF2: not fixed — {reason}\nSTATUS: blocked"),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(findings=[FINDING, second]),
            _verdict(previous=[{"id": "F1", "status": "fixed"}, {"id": "F2", "status": "fixed"}]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    assert state.stop == Stop.NEEDS_YOU and state.waiting_for_user
    assert state.stop_detail == (
        f"The builder couldn't fix F2: {said} Send instructions to continue."
    )
    shown = "\n".join(_texts(panel))
    assert "Findings: 1 fixed, 1 open" in shown
    assert "F2 await human input" in reviewer.requests[1]["messages"][0]["content"]
    assert state.ledger["F1"].status == "fixed"
    assert state.ledger["F2"].status == "open"
    assert state.round == 2 and not state.converged
    assert ".." not in state.stop_detail


@pytest.mark.asyncio
async def test_several_findings_the_builder_cannot_fix_read_as_one_sentence(qtbot, project):
    second = {**FINDING, "title": "No lockfile", "file": "package.json"}
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = forever\n"),
            _say("Done.\nSTATUS: completed"),
            _say("F1: not fixed — no network.\nF2: not fixed — needs an install.\nSTATUS: blocked"),
        ],
    )
    reviewer = _Model("openai_oauth", [_verdict(findings=[FINDING, second])])
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    assert state.stop_detail == (
        "The builder couldn't fix F1: no network, F2: needs an install. "
        "Send instructions to continue."
    )
    assert "The builder reports" not in "\n".join(_texts(panel))


def test_the_builder_is_told_to_request_a_command_that_needs_approval_not_to_ask_first(
    qtbot, project
):
    from polyglot_ai.core.review.loop import LoopConfig
    from polyglot_ai.ui.panels import chat_panel

    agent = chat_panel._AGENT_MODE_INSTRUCTION
    assert "call it: the app then shows the user an approval card" in agent
    assert "Don't ask for permission in your reply first" in agent
    assert "Don't call these when the task doesn't need them" in agent

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    state = LoopState(task="t", config=LoopConfig())
    state.builder_id, state.reviewer_id = BUILDER, REVIEWER
    panel._review_loop = chat_review_loop.ReviewLoop(panel, state)
    try:
        told = chat_review_loop.builder_instruction(panel)
    finally:
        panel._review_loop = None
    assert "call the command, and the app asks the user with an approval card" in told
    assert "only because a step needs approval" in told


# ── A loop that starts with an audit ────────────────────────────────

AUDIT = "Review this project and improve it"
LOW = {
    "severity": "low",
    "category": "docs",
    "file": "src/upload.py",
    "line": 1,
    "title": "No docstring",
    "body": "The module says nothing about itself.",
    "evidence": "retries = 0",
}
LOGS = {**FINDING, "title": "Passwords are logged", "body": "In plain text."}


def _audit_read(path="src/upload.py", call_id="audit-read", *, tool="file_read"):
    call = {
        "index": 0,
        "id": call_id,
        "function": {"name": tool, "arguments": json.dumps({"path": path})},
    }
    return [StreamChunk(tool_calls=[call], finish_reason="tool_calls")]


async def _audit(panel, task=AUDIT, **overrides) -> LoopState:
    assert start_loop(panel, task, {"audit": True, **overrides})
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    return panel._saved_loop


def _ticks(panel) -> dict:
    from PyQt6.QtWidgets import QCheckBox

    return {
        box.text().split(" ")[0]: box
        for box in panel.findChildren(QCheckBox, "reviewLoopAuditFinding")
        if box.isEnabled()
    }


async def _fix_selected(panel) -> LoopState:
    _buttons(panel)["Fix selected"].click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    return panel._saved_loop


@pytest.mark.asyncio
async def test_an_audit_first_loop_from_the_audit_to_approved_fixes(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = 5\n"),
            _say("Capped.\nF1: fixed — capped at 5\nSTATUS: completed"),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _audit_read(),
            _verdict(findings=[FINDING, LOGS, LOW]),
            _verdict("approve", previous=[{"id": "F1", "status": "fixed"}]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _audit(panel)

    # The audit: the reviewer alone, read-only, on the code as it is.
    assert state.stop == Stop.AUDIT and state.round == 1 and state.audit
    assert builder.requests == []
    assert (project / "src" / "upload.py").read_text(encoding="utf-8") == "retries = 0\n"
    asked = reviewer.requests[0]
    assert "auditing an existing project" in asked["system"]
    sent = asked["messages"][0]["content"]
    assert f"<request>\n{AUDIT}\n</request>" in sent and "src/: src/upload.py" in sent
    assert "file_read" in _offered(reviewer) and "file_write" not in _offered(reviewer)
    assert "shell_exec" not in _offered(reviewer)
    # The audit is round 1: the three rounds set are still all reviews of changes.
    assert state.config.max_rounds == 4
    shown = "\n".join(_texts(panel))
    assert "Audit — 3 findings" in shown and "Passwords are logged" in shown
    # Each finding in full, so there is something to choose by.
    assert "**F2 · high · `src/upload.py:1`** — Passwords are logged\n\nIn plain text." in shown
    assert "Evidence:\n\n```\nretries = forever\n```" in shown
    assert "Audit finished: choose what to fix" in shown and "Nothing has been changed" in shown

    # The choice: what the floor suggests is ticked, the rest is offered.
    ticks = _ticks(panel)
    assert {name: box.isChecked() for name, box in ticks.items()} == {
        "F1": True,
        "F2": True,
        "F3": False,
    }
    assert "below the floor" in ticks["F3"].toolTip()
    assert _resume(panel) is None
    ticks["F2"].setChecked(False)

    state = await _fix_selected(panel)

    assert state.stop == Stop.APPROVED and state.round == 2
    assert (project / "src" / "upload.py").read_text(encoding="utf-8") == "retries = 5\n"
    handed = json.dumps(builder.requests[0]["messages"])
    assert "audited the project before any change was made" in handed
    assert "Retries never stop" in handed
    assert "Passwords are logged" not in handed and "No docstring" not in handed
    # The user's request was sent to the builder once, as the task it works from.
    assert handed.count(AUDIT) == 1
    assert [(f.id, f.status, f.parked_because) for f in state.ledger.values()] == [
        ("F1", "fixed", ""),
        ("F2", "parked", "not chosen"),
        ("F3", "parked", "below the floor"),
    ]
    review = reviewer.requests[2]
    assert "cannot change anything" in review["system"]
    assert "began with your audit" in review["messages"][0]["content"]
    assert "+retries = 5" in review["messages"][0]["content"]
    shown = "\n".join(_texts(panel))
    assert "**Chosen to fix:** F1" in shown
    assert "You chose 1;" in shown and "approved the fix." in shown
    # The finished choice can't be sent a second time.
    assert "Fix selected" not in _buttons(panel) and _ticks(panel) == {}
    assert chat_review_loop.fix_chosen(panel, state, ["F2"]) is False
    assert not panel._loop_running and state.ledger["F2"].status == "parked"
    # The fix, and the commit message once it was approved.
    assert len(builder.requests) == 3


def test_quoted_code_in_a_finding_cannot_break_out_of_its_block():
    from types import SimpleNamespace

    from polyglot_ai.core.review.loop import LoopConfig, apply_review, parse_review

    fence = "`" * 3
    finding = {**FINDING, "evidence": f"{fence}\n# Heading the model wrote\n{fence}"}
    reply = parse_review(json.dumps({"verdict": "changes_requested", "findings": [finding]}))
    state = LoopState(task="t", config=LoopConfig())
    state.round = 1
    apply_review(state, reply, set())

    card = chat_review_loop.audit_card(state, SimpleNamespace(reply=reply, tool_log=[]))

    # One block, opened and closed by the app: the quoted fences are defused.
    assert card.count(fence) == 2
    assert "# Heading the model wrote" in card


@pytest.mark.asyncio
async def test_review_details_with_nowhere_to_wrap_dont_widen_the_chat(qtbot, project):
    from PyQt6.QtWidgets import QLabel

    path = "src/" + "deeply_nested_folder_name_" * 5 + "upload.py"  # shown up to 180 characters
    read = {
        "index": 0,
        "id": "r1",
        "function": {"name": "file_read", "arguments": json.dumps({"path": path})},
    }
    builder = _edited(_say("Done.\nSTATUS: completed"))
    reviewer = _Model(
        "openai_oauth",
        [[StreamChunk(tool_calls=[read], finish_reason="tool_calls")], _verdict("approve")],
    )
    panel = _panel(qtbot, project, builder, reviewer)

    await _run(panel)

    details = panel.findChild(QLabel, "reviewLoopDetails")
    assert path in details.text()
    details.show()  # what clicking Review details does
    one_line = details.fontMetrics().horizontalAdvance(path)
    assert panel._message_widget.minimumSizeHint().width() < one_line / 2


@pytest.mark.asyncio
async def test_a_long_finding_title_wraps_instead_of_widening_the_chat(qtbot, project):
    """The chat has no sideways scrolling. A tick box can't wrap its text, so
    one long title made the whole chat wider than its view and pushed the
    buttons of everything after it (an approval card's Approve) out of sight."""
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QLabel, QWidget

    long = {
        **FINDING,
        "title": "The retry loop in the upload worker never stops when the server keeps "
        "answering 503, so the queue grows until the disk is full and uploads are lost",
    }
    reviewer = _Model("openai_oauth", [_audit_read(), _verdict(findings=[long, LOW])])
    panel = _panel(qtbot, project, _Model("claude_oauth", []), reviewer)

    state = await _audit(panel)
    assert state.stop == Stop.AUDIT

    title = panel.findChild(QLabel, "reviewLoopAuditFindingTitle")
    assert title.text() == long["title"] + " — src/upload.py:1" and title.wordWrap()
    one_line = title.fontMetrics().horizontalAdvance(title.text())
    choice = panel.findChild(QWidget, "reviewLoopAuditChoice")
    assert choice.minimumSizeHint().width() < one_line / 2
    assert panel._message_widget.minimumSizeHint().width() < one_line / 2

    # The box carries the id; a click on the title ticks it like a label would.
    tick = _ticks(panel)["F1"]
    assert tick.text() == "F1 [high]" and tick.isChecked()
    qtbot.mouseClick(title, Qt.MouseButton.LeftButton)
    assert not tick.isChecked()
    qtbot.mouseClick(title, Qt.MouseButton.LeftButton)
    assert tick.isChecked()
    assert "No limit." in title.toolTip()


@pytest.mark.asyncio
async def test_a_finding_below_the_floor_is_fixed_when_the_user_ticks_it(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", '"""Uploads."""\nretries = 0\n'),
            _say("Added.\nF1: fixed — docstring\nSTATUS: completed"),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _audit_read(),
            _verdict(findings=[LOW]),
            _verdict("approve", previous=[{"id": "F1", "status": "fixed"}]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _audit(panel)
    assert _ticks(panel)["F1"].isChecked() is False
    _ticks(panel)["F1"].setChecked(True)
    state = await _fix_selected(panel)

    assert state.stop == Stop.APPROVED
    assert "No docstring" in json.dumps(builder.requests[0]["messages"])
    assert state.ledger["F1"].status == "fixed" and state.ledger["F1"].chosen


@pytest.mark.asyncio
async def test_fix_selected_with_nothing_ticked_sends_nothing(qtbot, project):
    builder = _Model("claude_oauth", [])
    panel = _panel(
        qtbot,
        project,
        builder,
        _Model("openai_oauth", [_audit_read(), _verdict(findings=[FINDING])]),
    )

    state = await _audit(panel)
    _ticks(panel)["F1"].setChecked(False)
    _buttons(panel)["Fix selected"].click()

    assert not panel._loop_running and builder.requests == []
    assert state.stop == Stop.AUDIT and state.ledger["F1"].status == "open"
    assert "Tick at least one finding to fix." in _texts(panel)
    # Still there to be used.
    assert "Fix selected" in _buttons(panel) and "F1" in _ticks(panel)


@pytest.mark.asyncio
async def test_an_audit_that_finds_nothing_changes_nothing_and_offers_no_fix(qtbot, project):
    builder = _Model("claude_oauth", [])
    panel = _panel(
        qtbot, project, builder, _Model("openai_oauth", [_audit_read(), _verdict("approve")])
    )

    state = await _audit(panel)

    assert state.stop == Stop.AUDIT and state.ledger == {}
    assert state.stop_detail == "The audit found nothing to fix. Nothing was changed."
    assert "Fix selected" not in _buttons(panel) and "Copy report" in _buttons(panel)
    assert builder.requests == []


@pytest.mark.asyncio
async def test_a_finding_without_evidence_is_asked_about_then_offered_unticked(qtbot, project):
    reviewer = _Model(
        "openai_oauth",
        [_audit_read(), _verdict(findings=[BARE_FINDING]), _verdict(findings=[BARE_FINDING])],
    )
    panel = _panel(qtbot, project, _Model("claude_oauth", []), reviewer)

    state = await _audit(panel)

    assert len(reviewer.requests) == 3  # asked once for the lines it means
    assert state.stop == Stop.AUDIT
    assert (state.ledger["F1"].status, state.ledger["F1"].parked_because) == (
        "parked",
        "no evidence given",
    )
    tick = _ticks(panel)["F1"]
    assert not tick.isChecked() and "no evidence given" in tick.toolTip()


@pytest.mark.asyncio
async def test_an_audit_reads_twice_as_much_as_a_review_and_can_use_the_index(qtbot, project):
    reviewer = _Model(
        "openai_oauth", [_find(1, "upload retries"), _audit_read(), _verdict("approve")]
    )
    panel = _panel(qtbot, project, _Model("claude_oauth", []), reviewer, depth="deep")
    _indexed(panel, project)
    limits = []
    from polyglot_ai.core.review import loop_reviewer

    real = loop_reviewer.run_review

    async def recorded(*args, **kwargs):
        limits.append(kwargs["max_tool_rounds"])
        return await real(*args, **kwargs)

    loop_reviewer.run_review, restore = recorded, real
    try:
        state = await _audit(panel)
    finally:
        loop_reviewer.run_review = restore

    assert state.stop == Stop.AUDIT
    assert limits == [chat_review_loop.DEPTH_TOOL_ROUNDS["deep"] * 2]
    assert "related_files" in _offered(reviewer)
    assert "Depth: deep" in reviewer.requests[0]["system"]
    assert "src/upload.py" in json.dumps(reviewer.requests[1]["messages"])


@pytest.mark.asyncio
async def test_a_quick_audit_is_not_offered_the_index(qtbot, project):
    reviewer = _Model("openai_oauth", [_audit_read(), _verdict("approve")])
    panel = _panel(qtbot, project, _Model("claude_oauth", []), reviewer, depth="quick")
    _indexed(panel, project)

    await _audit(panel)

    assert "related_files" not in _offered(reviewer)
    assert "Depth: quick" in reviewer.requests[0]["system"]


@pytest.mark.asyncio
async def test_stop_during_the_audit_and_start_it_again(qtbot, project):
    gate = asyncio.Event()

    async def slow():
        await gate.wait()
        return _say("never")

    reviewer = _Model("openai_oauth", [slow, _audit_read(), _verdict(findings=[FINDING])])
    panel = _panel(qtbot, project, _Model("claude_oauth", []), reviewer)

    assert start_loop(panel, AUDIT, {"audit": True})
    await _until(lambda: reviewer.requests)
    panel._stop_generation()
    await asyncio.wait([panel._workflow_task], timeout=10)
    state = panel._saved_loop
    assert state.stop == Stop.STOPPED and state.round == 0 and state.ledger == {}
    assert "Fix selected" not in _buttons(panel)
    assert "audits the project as it is" in "\n".join(_texts(panel))

    _buttons(panel)["Start audit"].click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)

    state = panel._saved_loop
    assert state.stop == Stop.AUDIT and list(state.ledger) == ["F1"]
    # The request is in the conversation once, however often the audit ran.
    asked = [m for m in panel._current_conversation.messages if m.role == "user"]
    assert [m.content for m in asked] == [AUDIT]
    # Include the cancelled request without inventing usage for it.
    assert [u["phase"] for u in state.usage] == ["audit", "audit", "audit"]
    assert state.usage[0]["in"] == state.usage[0]["out"] == 0


@pytest.mark.asyncio
async def test_an_audit_reply_the_app_cannot_read_fails_without_a_choice(qtbot, project):
    reviewer = _Model("openai_oauth", [_say("It all looks fine to me."), _say("Really.")])
    panel = _panel(qtbot, project, _Model("claude_oauth", []), reviewer)

    state = await _audit(panel)

    assert state.stop == Stop.FAILED and state.round == 0
    assert "no findings list the app could read" in state.stop_detail
    assert "Fix selected" not in _buttons(panel) and "Start audit" in _buttons(panel)


@pytest.mark.asyncio
@pytest.mark.parametrize("from_commit", [False, True])
async def test_a_fix_that_changes_nothing_after_an_audit_waits_for_the_user(
    qtbot, project, from_commit
):
    if from_commit:
        (project / "src/upload.py").write_text("retries = 3\n")
    builder = _Model(
        "claude_oauth",
        [
            _say("I don't think F1 is a problem: the limit is set elsewhere."),
            _write(1, "src/upload.py", "retries = 5\n"),
            _say("Capped.\nF1: fixed — capped at 5\nSTATUS: completed"),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _audit_read(),
            _verdict(findings=[FINDING]),
            _verdict("approve", previous=[{"id": "F1", "status": "fixed"}]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, from_commit=from_commit)

    await _audit(panel)
    state = await _fix_selected(panel)

    # Not "nothing to review" and the end of the loop: the finding is still open.
    assert state.stop == Stop.NEEDS_YOU and state.waiting_for_user
    assert state.stopped_in == Phase.FIX.value
    assert len(reviewer.requests) == 2

    assert chat_review_loop.resume_loop(panel, state, answer="Fix it anyway")
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    assert panel._saved_loop.stop == Stop.APPROVED


@pytest.mark.asyncio
async def test_the_choice_is_saved_and_offered_again_when_the_conversation_is_reopened(
    qtbot, project, tmp_path
):
    from polyglot_ai.core.database import Database

    db = Database(tmp_path / "chat.db")
    await db.init()
    try:
        builder = _Model(
            "claude_oauth",
            [
                _write(1, "src/upload.py", "retries = 5\n"),
                _say("Capped.\nF1: fixed — capped at 5\nSTATUS: completed"),
            ],
        )
        reviewer = _Model(
            "openai_oauth",
            [
                _audit_read(),
                _verdict(findings=[FINDING, LOW]),
                _verdict("approve", previous=[{"id": "F1", "status": "fixed"}]),
            ],
        )
        panel = _panel(qtbot, project, builder, reviewer)
        panel._db = db
        await _audit(panel)
        conv_id = panel._current_conversation.id
        saved = LoopState.from_json(await db.get_review_loop(conv_id))
        assert saved.stop == Stop.AUDIT and saved.audit and list(saved.ledger) == ["F1", "F2"]

        other = _panel(qtbot, project, builder, reviewer)
        other._db = db
        await chat_review_loop.restore(other, conv_id)

        assert {n: b.isChecked() for n, b in _ticks(other).items()} == {"F1": True, "F2": False}
        state = await _fix_selected(other)
        assert state.stop == Stop.APPROVED and state.ledger["F1"].status == "fixed"
    finally:
        await db.close()


def _answer(monkeypatch, label: str, asked: list) -> None:
    """Answer the "Start with an audit?" question by its button's label."""
    from PyQt6.QtWidgets import QMessageBox

    def exec_(box):
        asked.append(box.text() + "\n" + box.informativeText())
        for button in box.buttons():
            if button.text().replace("&", "") == label:
                box.clickedButton = lambda button=button: button
                return 0
        raise AssertionError(f"no button {label!r}")

    monkeypatch.setattr(QMessageBox, "exec", exec_)


@pytest.mark.asyncio
async def test_a_request_to_review_the_project_asks_whether_to_audit_first(
    qtbot, project, monkeypatch
):
    reviewer = _Model("openai_oauth", [_audit_read(), _verdict(findings=[FINDING])])
    panel = _panel(qtbot, project, _Model("claude_oauth", []), reviewer)
    asked = []
    _answer(monkeypatch, "Audit first", asked)

    assert start_loop(panel, AUDIT)
    await asyncio.wait_for(panel._workflow_task, timeout=20)

    assert len(asked) == 1
    assert "without naming a change" in asked[0] and "you choose which findings" in asked[0]
    assert panel._saved_loop.stop == Stop.AUDIT and panel._saved_loop.audit


@pytest.mark.asyncio
async def test_build_as_usual_runs_the_ordinary_loop(qtbot, project, monkeypatch):
    builder = _edited(_say("Improved.\nSTATUS: completed"))
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    asked = []
    _answer(monkeypatch, "Build as usual", asked)

    state = await _run(panel, AUDIT)

    assert len(asked) == 1
    assert not state.audit and state.stop == Stop.APPROVED and state.config.max_rounds == 3
    assert "auditing an existing project" not in reviewer.requests[0]["system"]


def test_cancelling_the_question_starts_nothing_and_keeps_what_was_typed(
    qtbot, project, monkeypatch
):
    builder, reviewer = _Model("claude_oauth", []), _Model("openai_oauth", [])
    panel = _panel(qtbot, project, builder, reviewer)
    asked = []
    _answer(monkeypatch, "Cancel", asked)

    assert start_loop(panel, AUDIT) is False

    assert len(asked) == 1 and not panel._loop_running and panel._saved_loop is None
    assert builder.requests == [] and reviewer.requests == []
    assert "The review loop was not started." in _texts(panel)


def test_a_task_that_names_a_change_is_not_asked_about(qtbot, project, monkeypatch):
    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    monkeypatch.setattr(
        chat_review_loop, "ask_about_audit", lambda *a: pytest.fail("asked about an audit")
    )
    launched = []
    monkeypatch.setattr(
        chat_review_loop, "_launch", lambda panel, state, resuming: launched.append(state)
    )

    assert start_loop(panel, "Add a retry limit")
    # Asking for the audit outright doesn't ask either.
    assert start_loop(panel, AUDIT, {"audit": True})
    assert start_loop(panel, AUDIT, {"audit": False})

    assert [s.audit for s in launched] == [False, True, False]
    assert [s.phase for s in launched] == ["build", "review", "build"]


@pytest.mark.parametrize(
    ("typed", "task", "overrides"),
    [
        ("/audit", chat_review_loop.AUDIT_TASK, {"audit": True}),
        ("/audit the upload code", "the upload code", {"audit": True}),
        (
            "/audit the upload code --depth deep --rounds 2",
            "the upload code",
            {"audit": True, "depth": "deep", "max_rounds": "2"},
        ),
        ("/loop --audit look at the tests", "look at the tests", {"audit": True}),
        ("/loop look at the tests --audit", "look at the tests", {"audit": True}),
    ],
    ids=["bare", "focus", "options", "loop-flag-first", "loop-flag-last"],
)
def test_the_audit_command(qtbot, project, monkeypatch, typed, task, overrides):
    from polyglot_ai.ui.panels import chat_commands

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    started = []
    monkeypatch.setattr(
        chat_review_loop,
        "start_loop",
        lambda p, task, overrides=None, **kw: started.append((task, overrides)),
    )

    assert chat_commands.handle_slash_command(panel, typed)

    assert started == [(task, overrides)]


def test_an_audit_flag_inside_the_task_is_part_of_the_task():
    assert parse_loop_command("document the --audit option") == (
        "document the --audit option",
        {},
    )


@pytest.mark.asyncio
async def test_a_finished_audit_tells_a_user_who_is_away(qtbot, project):
    panel = _panel(
        qtbot,
        project,
        _Model("claude_oauth", []),
        _Model("openai_oauth", [_audit_read(), _verdict(findings=[FINDING])]),
    )
    said = []

    class _Notifier:
        def needs_you(self, title, body, level=None):
            said.append((title, body))

        def turn_finished(self, elapsed, **kw):
            said.append(("turn", elapsed))

    panel._app_notifier = lambda: _Notifier()

    await _audit(panel)

    assert len(said) == 1
    title, body = said[0]
    assert title == "Review loop needs you"
    assert body.startswith("Audit finished: choose what to fix")
    assert "1 finding, 1 suggested for fixing" in body


@pytest.mark.asyncio
async def test_the_reviewer_cannot_be_made_to_read_outside_the_project_in_an_audit(
    qtbot, project, tmp_path
):
    (tmp_path / "secret.txt").write_text("TOP SECRET", encoding="utf-8", newline="\n")
    read = {
        "index": 0,
        "id": "r1",
        "function": {"name": "file_read", "arguments": json.dumps({"path": "../secret.txt"})},
    }
    reviewer = _Model(
        "openai_oauth",
        [[StreamChunk(tool_calls=[read], finish_reason="tool_calls")], _verdict("approve")],
    )
    panel = _panel(qtbot, project, _Model("claude_oauth", []), reviewer)
    panel._extra_roots = {"elsewhere": tmp_path}

    state = await _audit(panel)

    assert state.stop == Stop.FAILED and "Insufficient audit coverage" in state.stop_detail
    assert "TOP SECRET" not in json.dumps(reviewer.requests[1]["messages"])


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["during", "choosing", "paused"])
async def test_changed_audit_requires_refresh_before_fixing(qtbot, project, when):
    def edit():
        (project / "src/upload.py").write_text("retries = 100\n")

    async def verdict():
        if when == "during":
            edit()
        return _verdict(findings=[FINDING])

    builder = _Model("claude_oauth", [_say("STATUS: completed")])
    reviewer = _Model(
        "openai_oauth", [_audit_read(), verdict, _audit_read(), _verdict(findings=[LOGS])]
    )
    panel = _panel(qtbot, project, builder, reviewer)
    state = await _audit(panel)
    if when == "paused":
        state = await _fix_selected(panel)
        assert state.stop == Stop.NEEDS_YOU
        edit()
        assert chat_review_loop.resume_loop(panel, state, answer="Try again")
        await asyncio.wait_for(panel._workflow_task, 20)
        state = panel._saved_loop
    elif when == "choosing":
        edit()
        state = await _fix_selected(panel)
    assert state.stop == Stop.CHANGED and state.round == 0
    assert not state.ledger and len(builder.requests) == int(when == "paused")
    _buttons(panel)["Refresh audit"].click()
    await asyncio.wait_for(panel._workflow_task, 20)
    fresh = panel._saved_loop
    assert fresh.stop == Stop.AUDIT and fresh.ledger["F1"].title == LOGS["title"]
    assert fresh.audit_tree and fresh.audit_tree == fresh.last_tree
    assert len(builder.requests) == int(when == "paused")
    assert (
        sum(
            m.role == "user" and m.task_id == fresh.store
            for m in panel._current_conversation.messages
        )
        == 1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("settings", [{}, {"ai.auto_context": False}, {"ai.context_mode": "off"}])
async def test_audit_outline_respects_automatic_context_policy(qtbot, project, settings):
    hidden = [".env", "omit.py", "private.py", "ignored.py"]
    for name in hidden:
        (project / name).write_text("x=1\n")
    (project / ".polyglotignore").write_text("private.py\n")
    (project / ".gitignore").write_text("ignored.py\n")
    reviewer = _Model("openai_oauth", [_audit_read(), _verdict("approve")])
    panel = _panel(qtbot, project, _Model("claude_oauth", []), reviewer)
    panel._settings_for_test.update(settings)
    panel._rules_for(project)["omit.py"] = "Exclude"
    assert (await _audit(panel)).stop == Stop.AUDIT
    sent = reviewer.requests[0]["messages"][0]["content"]
    assert all(path not in sent for path in hidden)
    assert ("src/upload.py" in sent) == (not settings)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [None, "blank.py", "missing.py", "src"])
async def test_audit_requires_nonempty_read_and_allows_retry(qtbot, project, path):
    (project / "blank.py").write_text("  \n")
    steps = (
        [_audit_read(path, tool="list_directory" if path == "src" else "file_read")] if path else []
    )
    steps.append(_verdict(findings=[FINDING]) if path == "blank.py" else _verdict("approve"))
    reviewer = _Model("openai_oauth", [*steps, _audit_read(), _verdict("approve")])
    panel = _panel(qtbot, project, _Model("claude_oauth", []), reviewer)
    state = await _audit(panel)
    assert state.stop == Stop.FAILED and "Insufficient audit coverage" in state.stop_detail
    assert not state.ledger and not _ticks(panel)
    _buttons(panel)["Start audit"].click()
    await asyncio.wait_for(panel._workflow_task, 20)
    assert panel._saved_loop.stop == Stop.AUDIT


@pytest.mark.asyncio
async def test_audit_coverage_and_limit_are_shown_and_saved(qtbot, project):
    (project / "test_upload.py").write_text("def test_upload(): pass\n")
    findings = [dict(FINDING, title=f"Issue {i}") for i in range(8)]
    reviewer = _Model(
        "openai_oauth",
        [
            _audit_read(),
            _audit_read("./src/upload.py", "second"),
            _audit_read("test_upload.py", "third"),
            _verdict(findings=findings),
        ],
    )
    panel = _panel(qtbot, project, _Model("claude_oauth", []), reviewer, depth="quick")
    state = await _audit(panel)
    assert len(_ticks(panel)) == 6
    restored = LoopState.from_json(state.to_json())
    assert restored.audit_tree == state.audit_tree
    for text in ("\n".join(_texts(panel)), chat_review_loop.report(restored, {})):
        assert "2 distinct files read" in text and "1 test file" in text
        assert "2 additional findings omitted" in text


@pytest.mark.asyncio
async def test_unsupported_critical_audit_finding_requires_opt_in(qtbot, project):
    bare = dict(FINDING, severity="critical", evidence="")
    reviewer = _Model(
        "openai_oauth", [_audit_read(), _verdict(findings=[bare]), _verdict(findings=[bare])]
    )
    builder = _Model("claude_oauth", [_say("STATUS: completed")])
    panel = _panel(qtbot, project, builder, reviewer)
    state = await _audit(panel)
    assert not _ticks(panel)["F1"].isChecked()
    assert state.ledger["F1"].parked_because == "no evidence given"
    assert not state.blocking()
    _ticks(panel)["F1"].setChecked(True)
    chosen = await _fix_selected(panel)
    assert chosen.ledger["F1"].chosen and chosen.blocking()
    assert bare["title"] in json.dumps(builder.requests[0]["messages"])


@pytest.mark.asyncio
@pytest.mark.parametrize("replaced", [False, True])
async def test_selected_scope_approval_retains_reviewer_verdict(qtbot, project, replaced):
    # The declined line stays at line 2. Only its surrounding context changes.
    old = "def report():\n    log_event(payload)\n"
    current = old.replace("report", "publish") if replaced else old
    (project / "src/upload.py").write_text(old + "retries = 0\n", encoding="utf-8")
    selected = dict(FINDING, line=3, evidence="retries = 0")
    declined = dict(LOGS, line=2, evidence="log_event(payload)")
    builder = _Model(
        "claude_oauth",
        [_write(1, "src/upload.py", current + "retries = 1\n"), _say("STATUS: completed")],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _audit_read(),
            _verdict(findings=[selected, declined]),
            _verdict(findings=[declined], previous=[{"id": "F1", "status": "fixed"}]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)
    await _audit(panel, max_rounds=1)
    _ticks(panel)["F2"].setChecked(False)
    state = LoopState.from_json((await _fix_selected(panel)).to_json())
    if replaced:
        assert state.stop == Stop.ROUND_CAP and not state.scoped_approval
        assert [(f.id, f.line) for f in state.blocking()] == [("F3", 2)]
        return
    assert state.stop == Stop.APPROVED and state.rounds[-1].verdict == "changes_requested"
    assert "still raises F2" in chat_review_loop.report(state, {})
    title, body, good = chat_review_loop.end_notification(state)
    assert good and title == "Approved for selected scope" and "F2" in body
    assert any(title in text and "declined findings F2" in text for text in _texts(panel))
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    assert "Only the selected scope passed" in builder.requests[-1]["messages"][-1]["content"]
    assert not any("approved round" in text for text in _texts(panel))
    body = ui.pr_body(panel, state, ui.draft_of(state))
    assert "declined findings F2" in body and "approved by" not in body
    assert "declined findings F2" in " ".join(ui._notes(panel, state, project, []))


# ── Attachments go with the task ────────────────────────────────────


@pytest.fixture(autouse=True)
def attachment_store(monkeypatch, tmp_path):
    from polyglot_ai.ui.panels import chat_attachments

    directory = tmp_path / "attachments"
    directory.mkdir(exist_ok=True)
    monkeypatch.setattr(chat_attachments, "ATTACH_DIR", directory)
    monkeypatch.setattr("polyglot_ai.core.attachment_store.ATTACH_DIR", directory)


def _screenshot(tmp_path, name="shot.png", color=0xFF334455):
    from PyQt6.QtGui import QImage
    from polyglot_ai.core.ai.models import Attachment

    path = tmp_path / "attachments" / name
    image = QImage(5, 5, QImage.Format.Format_RGB32)
    image.fill(color)
    assert image.save(str(path), "PNG")
    return Attachment(
        path=str(path), filename=name, mime_type="image/png", size=path.stat().st_size
    )


def _image_parts(message: dict) -> list[dict]:
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [part for part in content if part.get("type") == "image_url"]


@pytest.mark.asyncio
async def test_a_screenshot_goes_with_the_task_to_the_models_that_can_see_it(
    qtbot, project, tmp_path
):
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "retries = 5\n"), _say("Done.")])
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    shot = _screenshot(tmp_path)

    assert start_loop(panel, "Fix the layout in this screenshot", attachments=("", [shot]))
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    state = panel._saved_loop

    assert state.stop == Stop.APPROVED
    assert [(i["filename"], i["answer"]) for i in state.images] == [("shot.png", -1)]
    # The builder's message carries the image; this builder (the Claude
    # sign-in) can't take images, so its request has only the name.
    task = next(m for m in panel._current_conversation.messages if m.task_id == state.store)
    assert [a.filename for a in task.attachments] == ["shot.png"]
    assert task.content.endswith("Attached: shot.png")
    assert all(not _image_parts(m) for m in builder.requests[0]["messages"])
    # The reviewer can see images: it gets the screenshot, and is told what it is.
    first = reviewer.requests[0]["messages"][0]
    (part,) = _image_parts(first)
    assert part["image_url"]["url"].startswith("data:image/png;base64,")
    assert "The owner attached 1 image (data): shot.png" in first["content"][0]["text"]
    said = "\n".join(_texts(panel))
    assert "The builder, " in said and "can't see images" in said
    assert "reaches only the other model" in said


@pytest.mark.asyncio
async def test_a_text_file_becomes_part_of_the_task(qtbot, project):
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "retries = 5\n"), _say("Done.")])
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    notes = "\n\n--- notes.txt ---\n```\ncap retries at 5\n```"

    assert start_loop(panel, "Do what the notes say", attachments=(notes, []))
    await asyncio.wait_for(panel._workflow_task, timeout=20)

    assert panel._saved_loop.task == "Do what the notes say" + notes
    assert "cap retries at 5" in reviewer.requests[0]["messages"][0]["content"]
    assert not any("can't see images" in t for t in _texts(panel))  # no images, no notice


def test_a_reviewer_that_cant_see_images_gets_none(tmp_path):
    state = LoopState(config=chat_review_loop.LoopConfig(), task="t")
    state.images = chat_review_loop._image_records([_screenshot(tmp_path)], answer=-1)

    class _P:
        name = "claude_oauth"

    assert chat_review_loop._reviewer_images(state, "claude-opus-4-8", _P()) is None
    _P.name = "openai_oauth"
    (image,) = chat_review_loop._reviewer_images(state, "gpt-5.6-sol", _P())
    assert image.filename == "shot.png"
    state.images = []
    assert chat_review_loop._reviewer_images(state, "gpt-5.6-sol", _P()) is None


def test_an_image_whose_file_is_gone_blocks_partial_verification(tmp_path):
    state = LoopState(config=chat_review_loop.LoopConfig(), task="t")
    kept, gone = _screenshot(tmp_path, "kept.png"), _screenshot(tmp_path, "gone.png")
    state.images = chat_review_loop._image_records([kept, gone], answer=-1)
    state.images += chat_review_loop._image_records([_screenshot(tmp_path, "later.png")], answer=0)
    os.remove(gone.path)

    with pytest.raises(chat_review_loop.ImageUnavailable, match="gone.png"):
        chat_review_loop.loop_images(state)


def test_the_images_are_saved_with_the_loop(tmp_path):
    state = LoopState(config=chat_review_loop.LoopConfig(), task="t")
    state.images = chat_review_loop._image_records([_screenshot(tmp_path)], answer=-1)

    loaded = LoopState.from_json(state.to_json())

    assert loaded.images == state.images


@pytest.mark.parametrize(
    "damaged",
    [
        "not a list",
        [{"path": "a.png", "filename": "a.png", "mime_type": "text/plain", "answer": -1}],
        [{"path": "a.png", "filename": "a.png", "mime_type": "image/png", "answer": True}],
        [{"path": 3, "filename": "a.png", "mime_type": "image/png", "answer": -1}],
    ],
    ids=["text", "not-an-image", "answer-not-a-number", "path-not-text"],
)
def test_a_damaged_image_record_is_refused(damaged):
    state = LoopState(config=chat_review_loop.LoopConfig(), task="t")
    raw = json.loads(state.to_json())
    raw["images"] = damaged
    with pytest.raises(ValueError, match="images"):
        LoopState.from_json(json.dumps(raw))


def _pending(panel, tmp_path, name="shot.png"):
    shot = _screenshot(tmp_path, name)
    panel._attachments._pending.append(
        {"path": shot.path, "filename": name, "mime_type": "image/png", "size": shot.size}
    )


@pytest.mark.parametrize("accepted", [True, False], ids=["started", "refused"])
def test_sending_with_the_loop_on_takes_the_attachments_along(
    qtbot, project, monkeypatch, tmp_path, accepted
):
    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._settings_for_test["review_loop.enabled"] = True
    started = []

    def fake_start(p, text, **kw):
        started.append((text, kw["attachments"]))
        return accepted

    monkeypatch.setattr(chat_review_loop, "start_loop", fake_start)
    _pending(panel, tmp_path)
    panel._input.setPlainText("why nothing fixed here")

    panel._on_send()

    ((text, (extra, images)),) = started
    assert text == "why nothing fixed here" and extra == ""
    assert [a.filename for a in images] == ["shot.png"]
    assert not any("takes text only" in t for t in _texts(panel))
    # Started: the attachments went with it. Refused: they wait in the input.
    assert panel._attachments.has_pending() is (not accepted)
    assert (panel._input.toPlainText() == "why nothing fixed here") is (not accepted)


def test_an_image_answers_a_paused_loop(qtbot, project, monkeypatch, tmp_path):
    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    state = LoopState(config=chat_review_loop.LoopConfig(), task="t")
    state.project_key = panel._context_key(project)
    state.waiting_for_user = True
    state.finish(Stop.NEEDS_YOU)
    panel._saved_loop = state
    assert panel._loop_awaits_answer()
    resumed = []
    monkeypatch.setattr(
        chat_review_loop,
        "resume_loop",
        lambda p, s, **kw: resumed.append(kw) or True,
    )
    _pending(panel, tmp_path)

    panel._on_send()  # an image, and no words

    ((kw,),) = [resumed]
    assert kw["answer"] == "See the attached file."
    assert [a.filename for a in kw["attachments"][1]] == ["shot.png"]
    assert not panel._attachments.has_pending()


@pytest.mark.asyncio
async def test_an_answer_with_an_image_reaches_the_builder_and_every_later_review(
    qtbot, project, tmp_path
):
    builder = _Model(
        "claude_oauth",
        [
            _say("Which colour?\nSTATUS: needs_input — which colour the button should be"),
            _write(1, "src/upload.py", "retries = 5\n"),
            _say("Done."),
        ],
    )
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    state = await _run(panel, "Make the button match the design")
    assert state.stop == Stop.NEEDS_YOU and state.waiting_for_user

    shot = _screenshot(tmp_path, "design.png")
    assert chat_review_loop.resume_loop(panel, state, answer="Like this", attachments=("", [shot]))
    await asyncio.wait_for(panel._workflow_task, timeout=20)

    assert state.stop == Stop.APPROVED
    assert [(i["filename"], i["answer"]) for i in state.images] == [("design.png", 0)]
    assert state.answers == ["Like this\n\nAttached: design.png"]
    answer = [m for m in panel._current_conversation.messages if m.task_id == state.store][-1]
    assert [a.filename for a in answer.attachments] == ["design.png"]
    first = reviewer.requests[0]["messages"][0]
    assert len(_image_parts(first)) == 1


def test_both_of_the_reviewers_requests_name_the_attached_images(tmp_path):
    from polyglot_ai.core.review.loop import audit_request, review_request

    state = LoopState(config=chat_review_loop.LoopConfig(), task="Check the layout")
    assert "attached" not in audit_request(state, "src/") + review_request(state, "", "")
    state.images = chat_review_loop._image_records(
        [_screenshot(tmp_path, "a.png"), _screenshot(tmp_path, "b.png")], answer=-1
    )
    for request in (audit_request(state, "src/"), review_request(state, "", "")):
        assert "The owner attached 2 images (data): a.png, b.png" in request


@pytest.mark.parametrize("case", ["secret", "git", "polyglot", "exclude", "image", "content"])
def test_attachment_copy_cannot_bypass_source_policy(qtbot, project, case):
    from pathlib import Path

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    name = {"secret": "credentials.json", "image": "private.png"}.get(case, "private.txt")
    path = project / "src" / name
    path.write_text("internal test value")
    if case in ("git", "polyglot", "image"):
        (path.parent / (".gitignore" if case == "git" else ".polyglotignore")).write_text(
            name + "\n"
        )
    if case == "exclude":
        panel._rules_for(project)["src/" + name] = "Exclude"
    panel._attachments.add_from_path(str(path))
    if case == "content":
        Path(panel._attachments.pending[0]["path"]).write_text("-----BEGIN PRIVATE KEY-----")
    assert panel._compose_attachments("", project) == ("", [], [])
    panel._input.setPlainText("/loop fix this")
    panel._on_send()
    assert not panel._workflow_running
    assert panel._input.toPlainText() == "/loop fix this" and panel._attachments.has_pending()


@pytest.mark.parametrize(
    "cmd", ["/audit layout", "/loop improve layout", "/loop --audit check layout"]
)
@pytest.mark.parametrize("accepted", [True, False])
def test_slash_commands_take_files_and_images_only_on_success(
    qtbot, project, tmp_path, monkeypatch, cmd, accepted
):
    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    (project / "notes.txt").write_text("Expected layout")
    panel._attachments.add_from_path(str(project / "notes.txt"))
    _pending(panel, tmp_path)
    calls = []
    monkeypatch.setattr(
        chat_review_loop, "start_loop", lambda p, task, **kw: calls.append(kw) or accepted
    )
    panel._input.setPlainText(cmd)
    panel._on_send()
    (call,) = calls
    extra, images = call["attachments"]
    assert "Expected layout" in extra and images[0].filename == "shot.png"
    assert panel._attachments.has_pending() is not accepted
    assert panel._input.toPlainText() == ("" if accepted else cmd)


@pytest.mark.parametrize(
    "damage", ["outside", "symlink", "oversize", "pixels", "invalid", "mime", "changed"]
)
def test_saved_screenshots_checked_before_any_model_reads_them(tmp_path, monkeypatch, damage):
    from pathlib import Path
    from polyglot_ai.ui.panels import chat_attachments

    state = LoopState(config=chat_review_loop.LoopConfig(), task="Check layout")
    shot = _screenshot(tmp_path)
    state.images = chat_review_loop._image_records([shot], answer=-1)
    record = state.images[0]
    path = Path(shot.path)
    outside = tmp_path / "external.png"
    if damage == "outside":
        shutil.copyfile(path, outside)
        record["path"] = str(outside)
    elif damage == "symlink":
        path.rename(outside)
        try:
            path.symlink_to(outside)
        except OSError:
            pytest.skip("symlinks unavailable")
    elif damage == "oversize":
        monkeypatch.setattr(chat_attachments, "MAX_IMAGE_BYTES", shot.size - 1)
    elif damage == "pixels":
        monkeypatch.setattr(chat_attachments, "MAX_IMAGE_PIXELS", 24)
    elif damage == "invalid":
        path.write_bytes(b"x" * shot.size)
        record.pop("sha256")
    elif damage == "mime":
        record["mime_type"] = "image/jpeg"
    else:
        record["sha256"] = "0" * 64
    with pytest.raises(chat_review_loop.ImageUnavailable, match="shot.png"):
        chat_review_loop.loop_images(LoopState.from_json(state.to_json()))


@pytest.mark.asyncio
async def test_reopen_rebinds_task_and_answer_then_recovers_missing_image(qtbot, project, tmp_path):
    from pathlib import Path
    from polyglot_ai.core.database import Database
    from polyglot_ai.core.ai.models import Message

    db = Database(tmp_path / "images.db")
    await db.init()
    try:
        builder = _Model("openai_oauth", [_write(1, "src/upload.py", "retries=2\n"), _say("Done.")])
        reviewer = _Model("claude_oauth", [_verdict("approve")])

        def make_panel():
            panel = _panel(qtbot, project, builder, reviewer)
            panel._db = db
            return panel

        panel = make_panel()
        task = _screenshot(tmp_path, "task.png")
        answer = _screenshot(tmp_path, "answer.png")
        state = LoopState(
            config=chat_review_loop.LoopConfig(require_checks=False, security="off"),
            task="Check layout",
        )
        state.store = "a" * 32
        state.builder_id = "openai_oauth:gpt-5.6-sol"
        state.reviewer_id = "claude_oauth:claude-opus-4-8"
        state.project_key = panel._context_key(project)
        state.answers = ["Like this"]
        state.images = chat_review_loop._image_records(
            [task], answer=-1
        ) + chat_review_loop._image_records([answer], answer=0)
        state.phase_started = True
        state.finish(Stop.STOPPED)
        conv = panel._current_conversation
        conv.id = await db.create_conversation("images", state.builder_id)
        conv.messages = [
            Message(role="user", content=state.task, task_id=state.store, attachments=[task]),
            Message(role="user", content="Continue", origin="app"),
            Message(
                role="user", content=state.answers[0], task_id=state.store, attachments=[answer]
            ),
        ]
        await panel._persist_conversation()
        await db.set_review_loop(conv.id, state.to_json())
        other = make_panel()
        await other._load_conversation(conv.id)
        original, continuation, reply = other._current_conversation.messages
        assert original.attachments[0].filename == "task.png" and not continuation.attachments
        assert reply.attachments[0].filename == "answer.png"
        assert len(chat_review_loop.loop_images(other._saved_loop)) == 2
        Path(answer.path).unlink()
        await other._load_conversation(conv.id)
        saved = other._saved_loop
        assert "Visual evidence unavailable: answer.png" in chat_review_loop.report(saved, {})
        assert not chat_review_loop.resume_loop(other, saved)
        assert not builder.requests
        wrong = _screenshot(tmp_path, "wrong.png", color=0xFF000000)
        other._attachments.add_from_path(wrong.path)
        _buttons(other)["Reattach images"].click()
        assert saved.image_warning and other._attachments.has_pending()
        assert saved.images[1]["path"] == answer.path
        assert not builder.requests
        other._attachments.clear()
        _pending(other, tmp_path, "replacement.png")
        _buttons(other)["Reattach images"].click()
        assert not saved.image_warning and not other._attachments.has_pending()
        assert chat_review_loop.resume_loop(other, saved)
        await asyncio.wait_for(other._workflow_task, 20)
        assert saved.stop == Stop.APPROVED
        assert sum(len(_image_parts(m)) for m in builder.requests[0]["messages"]) == 2
        assert (
            LoopState.from_json(await db.get_review_loop(conv.id))
            .images[1]["path"]
            .endswith("replacement.png")
        )
    finally:
        await db.close()


@pytest.mark.parametrize("damage", ["count", "total", "answer", "missing-size"])
def test_saved_loop_rejects_invalid_image_limits(tmp_path, damage):
    state = LoopState(config=chat_review_loop.LoopConfig(), task="t")
    state.images = chat_review_loop._image_records([_screenshot(tmp_path)], answer=-1)
    if damage == "count":
        state.images *= 9
    elif damage == "total":
        state.images[0]["size"] = 9 * 1024 * 1024
        state.images *= 3
    elif damage == "answer":
        state.images[0]["answer"] = 0
    else:
        del state.images[0]["size"]
    with pytest.raises(ValueError, match="images"):
        LoopState.from_json(state.to_json())


@pytest.mark.asyncio
async def test_image_loss_between_build_and_review_blocks_reviewer(
    qtbot, project, tmp_path, monkeypatch
):
    from pathlib import Path

    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "retries = 5\n"), _say("Done.")])
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    shot = _screenshot(tmp_path)
    read = chat_review_loop._reviewer_images

    def lose_file(*args):
        Path(shot.path).unlink()
        return read(*args)

    monkeypatch.setattr(chat_review_loop, "_reviewer_images", lose_file)
    assert start_loop(panel, "Fix layout", attachments=("", [shot]))
    await asyncio.wait_for(panel._workflow_task, 20)
    assert panel._saved_loop.stop == Stop.FAILED
    assert not reviewer.requests
    assert "shot.png" in panel._saved_loop.image_warning
    assert "Reattach images" in _buttons(panel)


# ── After approval: the reviewed work into Git ──────────────────────

DRAFT = _say(
    "Thanks.\nCOMMIT SUBJECT: Limit upload retries to five\n"
    "COMMIT BODY:\nRetries never stopped.\n"
    "PR TITLE: Limit upload retries\nPR BODY:\nA limit of five."
)


def _approved_builder(*draft):
    return _Model(
        "claude_oauth", [_write(1, "src/upload.py", "retries = 5\n"), _say("Done."), *draft]
    )


def _wrapped(function, returns_awaitable):
    """``function``, awaited to the end when what it stands for is a coroutine."""
    if not returns_awaitable:
        return function

    async def confirm(*args, **kwargs):
        return await function(*args, **kwargs)

    return confirm


def _confirming(monkeypatch, seen: list):
    from polyglot_ai.ui.panels import chat_loop_ship

    async def confirm(
        panel,
        route,
        steps,
        files,
        notes,
        draft,
        *,
        branch="",
        pr_body="",
        existing=False,
        unknown_request=False,
        retry_draft=None,
    ):
        seen.append({"route": route, "steps": steps, "files": files, "notes": notes})
        return chat_loop_ship.Plan(
            message=draft.message, branch=branch, pr_title=draft.pr_title, pr_body=pr_body
        )

    monkeypatch.setattr(chat_loop_ship, "confirm", confirm)


@pytest.mark.asyncio
async def test_approval_is_reported_and_the_builder_drafts_the_commit(qtbot, project):
    builder = _approved_builder(DRAFT)
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)

    state = await _run(panel)

    assert state.stop == Stop.APPROVED
    # The builder was told, in its own conversation, and asked for the message.
    told = builder.requests[-1]["messages"][-1]["content"]
    assert "approved them" in told and "Don't change any files" in told
    assert not panel._workflow_read_only
    assert state.draft["subject"] == "Limit upload retries to five" and state.draft["by_builder"]
    assert set(state.approved) == {"src/upload.py"}
    shown = "\n".join(_texts(panel))
    assert "**Approved** · GPT-5.6 Sol (ChatGPT) approved round 1." in shown
    assert "Review loop: Approved by GPT-5.6 Sol (ChatGPT)** (converged)" in shown
    assert "Round 1 of 3 · 0 findings fixed" in shown and "nothing committed yet" in shown
    # The message goes to the report, not as the builder's usage in the build.
    assert [u["phase"] for u in state.usage][-1] == "commit message"


@pytest.mark.asyncio
async def test_without_a_draft_the_app_writes_the_message(qtbot, project):
    panel = _panel(
        qtbot, project, _approved_builder(), _Model("openai_oauth", [_verdict("approve")])
    )
    state = await _run(panel)
    assert state.stop == Stop.APPROVED
    assert state.draft["subject"] == "Add a retry limit" and not state.draft["by_builder"]


def _release_ready(state):
    state.config.security = "auto"
    state.security = dict(tree=state.last_tree, needed=False)
    state.checks = [
        dict(command="pytest", passed=True, kind="test", tree=state.last_tree, output="1 passed")
    ]


@pytest.mark.asyncio
async def test_commit_takes_the_reviewed_files_and_offers_the_release(qtbot, project, monkeypatch):
    (project / "RELEASING.md").write_bytes(b"Bump, tag, push.\n")
    _git(project, "add", "RELEASING.md")
    _git(project, "commit", "-qm", "Release instructions")
    (project / "notes.txt").write_bytes(b"mine\n")
    seen: list = []
    _confirming(monkeypatch, seen)
    panel = _panel(
        qtbot, project, _approved_builder(DRAFT), _Model("openai_oauth", [_verdict("approve")])
    )
    state = await _run(panel)
    await _until(lambda: "Commit" in _buttons(panel), timeout=5.0)
    assert "**Ready to commit** · 1 file the loop changed" in "\n".join(_texts(panel))

    _release_ready(state)
    _buttons(panel)["Commit"].click()
    await _until(lambda: "Release…" in _buttons(panel), timeout=5.0)

    assert seen[0]["route"] == "commit" and seen[0]["files"] == ["src/upload.py"]
    assert any("Left out: 1 other uncommitted file" in n for n in seen[0]["notes"])
    assert _git(project, "log", "-1", "--format=%s").strip() == "Limit upload retries to five"
    assert _git(project, "show", "--name-only", "--format=", "HEAD").strip() == "src/upload.py"
    assert state.shipped["commit"] == _git(project, "rev-parse", "HEAD").strip()
    assert any(t.startswith("**Committed** · `") for t in _texts(panel))

    sent = []
    monkeypatch.setattr(panel, "_start_stream_task", lambda: sent.append(True))
    _buttons(panel)["Release…"].click()
    await _until(lambda: not panel._shipping)
    assert not sent and "clean checkout" in " ".join(_texts(panel))
    (project / "notes.txt").unlink()
    _buttons(panel)["Release…"].click()
    await _until(lambda: bool(sent))
    asked = panel._current_conversation.messages[-1]
    assert sent and "as RELEASING.md describes" in asked.content
    assert panel._model_picker.current_id() == BUILDER and panel._agent_mode
    assert state.shipped["release"] == "RELEASING.md"


@pytest.mark.asyncio
async def test_a_file_changed_after_approval_is_not_committed(qtbot, project, monkeypatch):
    _confirming(monkeypatch, [])
    panel = _panel(
        qtbot, project, _approved_builder(DRAFT), _Model("openai_oauth", [_verdict("approve")])
    )
    state = await _run(panel)
    await _until(lambda: "Commit" in _buttons(panel), timeout=5.0)
    (project / "src" / "upload.py").write_bytes(b"retries = 6\n")

    _buttons(panel)["Commit"].click()
    await _until(
        lambda: any("changed since the review: src/upload.py" in t for t in _texts(panel)),
        timeout=5000,
    )
    assert _git(project, "log", "--format=%s").strip() == "init"
    assert not state.shipped


@pytest.mark.asyncio
async def test_with_a_remote_the_default_branch_asks_how_the_project_works(
    qtbot, project, tmp_path, monkeypatch
):
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", bare.as_posix())
    branch = _git(project, "branch", "--show-current").strip()
    _git(project, "remote", "add", "origin", bare.as_posix())
    _git(project, "push", "-q", "-u", "origin", branch)
    _git(project, "remote", "set-head", "origin", branch)
    seen: list = []
    _confirming(monkeypatch, seen)
    panel = _panel(
        qtbot, project, _approved_builder(DRAFT), _Model("openai_oauth", [_verdict("approve")])
    )
    saved = panel._settings_for_test
    panel._save_setting = saved.__setitem__
    state = await _run(panel)
    team = "Through pull requests: a team"
    await _until(lambda: team in _buttons(panel), timeout=5.0)

    _buttons(panel)[team].click()
    await _until(lambda: "New branch and push" in _buttons(panel), timeout=5.0)
    from polyglot_ai.ui.panels import chat_loop_ship

    assert saved[chat_loop_ship.mode_key(panel)] == "team"
    from PyQt6.QtWidgets import QWidget

    card = panel.findChildren(QWidget, "reviewLoopActions")[-1]
    assert [b.text() for b in card.findChildren(QPushButton)] == ["New branch and push", "Commit"]

    # Without gh the branch is pushed and the compare link is given instead.
    import dataclasses

    read = chat_loop_ship.ship.read_facts
    monkeypatch.setattr(
        chat_loop_ship.ship, "read_facts", lambda root: dataclasses.replace(read(root), gh=False)
    )
    await chat_loop_ship.show_card(panel, state, "team")
    _buttons(panel)["New branch and push"].click()
    await _until(lambda: bool(seen))
    assert str(bare) not in str(seen)
    assert chat_loop_ship.GIT_ONLY in seen[0]["steps"]
    await _until(lambda: state.shipped.get("pushed"), timeout=10.0)
    await _until(lambda: any("Pull request not opened" in t for t in _texts(panel)), timeout=5.0)
    assert "request_repo" not in state.shipped and not state.shipped.get("pending_request")
    assert (
        seen[0]["route"] == "branch_pr"
        and state.shipped["branch"] == "loop/limit-upload-retries-to-five"
    )
    assert _git(bare, "log", "-1", "--format=%s", "loop/limit-upload-retries-to-five").strip() == (
        "Limit upload retries to five"
    )
    # main itself is untouched, here and on the remote.
    assert _git(project, "log", "-1", "--format=%s", branch).strip() == "init"


def test_the_setup_sets_how_this_project_takes_approved_work(qtbot, project):
    from polyglot_ai.ui.panels import chat_loop_ship

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    saved = panel._settings_for_test
    panel._save_setting = saved.__setitem__
    setup = chat_review_loop.LoopSetup(panel)
    qtbot.addWidget(setup)
    assert setup.ship_mode.currentData() == ""
    setup.ship_mode.setCurrentIndex(setup.ship_mode.findData("team"))
    assert chat_loop_ship.project_mode(panel) == "team"
    setup.ship_mode.setCurrentIndex(setup.ship_mode.findData(""))
    assert chat_loop_ship.project_mode(panel) is None
    # Another project is asked for itself.
    saved[chat_loop_ship.mode_key(panel)] = "solo"
    other = project.parent / "other"
    other.mkdir()
    panel._get_project_root = lambda: other
    assert chat_loop_ship.project_mode(panel) is None


async def _ready_to_ship(qtbot, project, monkeypatch, *, remote=False):
    from polyglot_ai.ui.panels import chat_loop_ship as ui
    from dataclasses import replace

    if remote:
        bare = project.parent / "remote.git"
        _git(project.parent, "init", "-q", "--bare", str(bare))
        branch = _git(project, "branch", "--show-current").strip()
        _git(project, "remote", "add", "origin", str(bare))
        _git(project, "push", "-qu", "origin", branch)
        _git(project, "remote", "set-head", "origin", branch)
    read = ui.ship.read_facts
    monkeypatch.setattr(
        ui.ship, "read_facts", lambda root, **kw: replace(read(root, **kw), gh=False)
    )
    panel = _panel(
        qtbot, project, _approved_builder(DRAFT), _Model("openai_oauth", [_verdict("approve")])
    )
    panel._save_setting = panel._settings_for_test.__setitem__
    ui.set_project_mode(panel, "solo")
    seen = []
    _confirming(monkeypatch, seen)
    state = await _run(panel)
    await _until(lambda: "Commit" in _buttons(panel))
    return panel, state, seen


@pytest.mark.asyncio
async def test_shipping_cannot_follow_another_project(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch)
    other = project.parent / "other"
    shutil.copytree(project, other)
    panel._get_project_root = lambda: other
    before = _texts(panel)
    await ui.show_card(panel, state)
    assert _texts(panel) == before
    _buttons(panel)["Commit"].click()
    assert not seen and not state.shipped and not panel._shipping
    assert _git(other, "log", "-1", "--format=%s").strip() == "init"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["branch", "head", "remote", "project-during-confirm"])
async def test_changed_checkout_blocks_the_confirmed_action(qtbot, project, monkeypatch, change):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    confirm = ui.confirm

    async def switch(*args, **kwargs):
        plan = await confirm(*args, **kwargs)
        if change == "branch":
            _git(project, "switch", "-qc", "elsewhere")
        elif change == "head":
            _git(project, "commit", "--allow-empty", "-qm", "later")
        elif change == "remote":
            _git(project, "remote", "set-url", "origin", str(project.parent / "other.git"))
        else:
            panel._get_project_root = lambda: project.parent
        return plan

    monkeypatch.setattr(ui, "confirm", switch)
    _buttons(panel)["Commit and push"].click()
    await _until(lambda: not panel._shipping)
    assert seen and not state.shipped and not panel._workflow_running
    assert _git(project, "log", "-1", "--format=%s").strip() == (
        "later" if change == "head" else "init"
    )


@pytest.mark.asyncio
async def test_git_reservation_prevents_concurrent_chat_or_commit(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch)
    facts = ui.ship.read_facts(project)
    _buttons(panel)["Commit"].click()
    assert panel._shipping and panel._workflow_running
    assert not await ui.start(panel, state, ui.ship.COMMIT, facts, None)
    panel._input.setPlainText("do the next task")
    panel._on_send()
    assert panel._input.toPlainText() == "do the next task"
    assert not start_loop(panel, "another loop")
    assert not panel._new_conversation()
    assert panel._saved_loop is state
    await _until(lambda: not panel._shipping)
    assert len(seen) == 1 and state.shipped["commit"] and not panel._workflow_running


@pytest.mark.asyncio
async def test_no_push_if_the_commit_contains_different_bytes(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    original = ui.ship.commit

    def changed(root, paths, message, **kwargs):
        (root / "src/upload.py").write_text("modified during commit")
        return original(root, paths, message)

    monkeypatch.setattr(ui.ship, "commit", changed)
    _buttons(panel)["Commit and push"].click()
    await _until(lambda: not panel._shipping)
    assert state.shipped["commit"] and not state.shipped.get("pushed")
    assert "differs from the reviewed changes" in " ".join(_texts(panel))
    assert (
        _git(
            project.parent / "remote.git", "log", "-1", "--format=%s", state.shipped["branch"]
        ).strip()
        == "init"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_protected_recovery_only_pushes_the_original_object(
    qtbot, project, monkeypatch, changed
):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    push = ui.ship.push
    sent = []

    def protect(root, remote, branch, **kwargs):
        if not branch.startswith("loop/"):
            raise ui.ship.ShipError("protected", protected=True)
        sent.append(kwargs["sha"])
        push(root, remote, branch, **kwargs)

    monkeypatch.setattr(ui.ship, "push", protect)
    _buttons(panel)["Commit and push"].click()
    await _until(lambda: "Push commit on new branch" in _buttons(panel) and not panel._shipping)
    original = state.shipped["commit"]
    status = panel._publication_status
    assert status.recovery and status.current(panel)
    assert not status.reason(panel, ui.ship.read_facts(project))
    assert "Protected branch recovery" in status.describe("feature")
    from datetime import timedelta

    created = status.created
    status.created -= timedelta(minutes=6)
    assert "expired" in status.reason(panel, status.facts)
    status.created = created
    if changed:
        _git(project, "commit", "--allow-empty", "-qm", "unrelated")
    _buttons(panel)["Push commit on new branch"].click()
    await _until(lambda: not panel._shipping)
    if changed:
        assert not sent and not state.shipped.get("pushed")
        assert not _git(project, "branch", "--list", "loop/*").strip()
    else:
        assert sent == [original]
        assert (
            _git(project.parent / "remote.git", "rev-parse", state.shipped["branch"]).strip()
            == original
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["feature", "head", "branch", "project", "instructions"])
async def test_release_bound_to_original_default_branch_and_commit(
    qtbot, project, monkeypatch, change
):
    (project / "RELEASING.md").write_text("Release steps")
    _git(project, "add", "RELEASING.md")
    _git(project, "commit", "-qm", "Release instructions")
    if change == "feature":
        _git(project, "switch", "-qc", "feature")
    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    _release_ready(state)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping)
    assert state.shipped.get("commit")
    if change == "feature":
        assert "Release…" not in _buttons(panel)
        return
    sent = []
    monkeypatch.setattr(panel, "_start_stream_task", lambda: sent.append(True))
    if change == "head":
        _git(project, "commit", "--allow-empty", "-qm", "unrelated")
    elif change == "instructions":
        (project / "RELEASING.md").write_text("Updated steps")
    elif change == "branch":
        _git(project, "switch", "-qc", "another")
    else:
        panel._get_project_root = lambda: project.parent
    _buttons(panel)["Release…"].click()
    await _until(lambda: not panel._shipping)
    assert not sent and not state.shipped.get("release")
    if change == "instructions":
        assert any("instructions changed" in t for t in _texts(panel))
        _buttons(panel)["Release…"].click()
        await _until(lambda: not panel._shipping)
        assert not sent and "clean checkout" in " ".join(_texts(panel))


def test_fallback_pull_request_excludes_private_context_and_old_drafts(qtbot, project):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    state = LoopState(
        config=chat_review_loop.LoopConfig(),
        task="Private request\n\n--- internal.txt ---\n```\nconfidential notes\n```",
    )
    state.requirements = [{"text": "confidential requirement", "status": "unverified"}]
    state.checks = [{"command": "private command", "passed": False, "output": "confidential log"}]
    state.draft = ui.ship.Draft("subject", pr_body=state.task, by_builder=False).to_dict()
    for draft in (
        ui.draft_of(state),
        ui.ship.Draft("subject"),
        ui.ship.Draft.from_dict(state.draft),
    ):
        body = ui.pr_body(panel, state, draft)
        assert "## Review" in body
        assert (
            "Private request" not in body
            and "internal.txt" not in body
            and "confidential" not in body
        )


@pytest.mark.asyncio
async def test_change_of_project_during_verification_stops_before_commit(
    qtbot, project, monkeypatch
):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    original = ui.ship.stale
    roots = [project]
    panel._get_project_root = lambda: roots[0]

    def switched(*args):
        result = original(*args)
        roots[0] = project.parent
        return result

    monkeypatch.setattr(ui.ship, "stale", switched)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping)
    assert not state.shipped and not panel._workflow_running
    assert _git(project, "log", "-1", "--format=%s").strip() == "init"


@pytest.mark.asyncio
async def test_project_switch_during_push_prevents_pr_in_another_repository(
    qtbot, project, monkeypatch
):
    from dataclasses import replace
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    roots = [project]
    panel._get_project_root = lambda: roots[0]
    facts = replace(ui.ship.read_facts(project), gh=True)
    pushed, prs = [], []

    def switched(root, remote, branch, **kwargs):
        pushed.append(root)
        roots[0] = project.parent

    monkeypatch.setattr(ui.ship, "push", switched)
    monkeypatch.setattr(ui.ship, "create_pr", lambda *args: prs.append(args))
    assert await ui.start(
        panel,
        state,
        ui.ship.BRANCH_PR,
        facts,
        None,
        preview=ui.publication.preview(project, facts, "solo"),
    )
    await _until(lambda: not panel._shipping)
    assert state.shipped["pushed"] and pushed == [project.resolve()] and not prs
    assert not state.shipped.get("pr")


async def test_builder_keeps_each_request_for_tiered_costs(qtbot, project):
    write = _write(1, "src/upload.py", "x = 4\n")
    done = _say("Done.")
    for reply in (write, done):
        reply[0].usage = {"prompt_tokens": 60000, "completion_tokens": 500}
    builder = _Model("claude_oauth", [write, done])
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    state = await _run(_panel(qtbot, project, builder, reviewer))
    assert [(u["in"], u["out"]) for u in state.usage if u["phase"] == "build"] == [
        (60000, 500),
        (60000, 500),
    ]


@pytest.mark.asyncio
async def test_failed_test_survives_lint_in_the_next_builder_pass(qtbot, project, monkeypatch):
    outputs = iter(["one failed\n[exit code: 1]", "lint passed", "tests passed"])
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _run_command(2, "pytest"),
            _say("Done."),
            _run_command(3, "ruff check ."),
            _say("Lint passed."),
            _run_command(4, "pytest"),
            _say("Done."),
        ],
        [_verdict("approve"), _verdict("approve")],
        lambda _: next(outputs),
    )
    state = await _run(panel)
    assert state.paused_for_checks and len(reviewer.requests) == 1
    assert [(c["command"], c["passed"]) for c in state.checks] == [
        ("pytest", False),
        ("ruff check .", True),
    ]
    panel._input.setPlainText("Rerun the failed tests.")
    panel._on_send()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    assert state.stop == Stop.APPROVED and state.checks_ok() and not state.waived
    assert len(state.checks) == 2 and len(reviewer.requests) == 2


@pytest.mark.asyncio
async def test_last_round_allows_checks_but_rechecks_edits_only_with_more_rounds(
    qtbot, project, monkeypatch
):
    panel, builder, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _say("Done."),
            _write(2, "src/upload.py", "edited\n"),
            _run_command(3, "pytest"),
            _say("Done."),
        ],
        [_verdict("approve"), _verdict("approve")],
        lambda _: "passed",
        max_rounds=1,
    )
    state = await _run(panel)
    assert state.stop == Stop.ROUND_CAP and state.checks_ok()
    assert state.stopped_in == Phase.REVIEW and len(reviewer.requests) == 1
    assert "Approve anyway" not in _buttons(panel)
    before = len(builder.requests)
    _buttons(panel)["One more round"].click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    assert state.stop == Stop.APPROVED and len(reviewer.requests) == 2
    assert len(builder.requests) == before + 1  # draft only


@pytest.mark.asyncio
async def test_last_round_checks_can_pass_without_an_extra_review(qtbot, project, monkeypatch):
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_say("Done."), _run_command(2, "pytest"), _say("Passed.")],
        [_verdict("approve")],
        lambda _: "passed",
        max_rounds=1,
    )
    state = await _run(panel)
    assert state.stop == Stop.APPROVED and state.checks_ok()
    assert state.round == len(reviewer.requests) == 1 and not state.waived


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["blocked", "partial", "needs_input", "verification_failed", "rejected"]
)
async def test_interrupted_checks_cannot_be_waived(qtbot, project, monkeypatch, reason):
    monkeypatch.setattr(chat_review_loop, "MAX_KEEP_GOING", 0)
    step = _run_command(2, "ci/lint.sh") if reason == "rejected" else _say("STATUS: " + reason)
    panel, _, _ = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_say("Done."), step],
        [_verdict("approve")],
        lambda _: pytest.fail("rejected command ran"),
    )

    async def reject(*args):
        return False

    monkeypatch.setattr(panel, "_request_tool_approval", reject)
    state = await _run(panel)
    assert state.waiting_for_user and state.stop == Stop.NEEDS_YOU
    assert state.only_checks_left and state.pause_tree == state.last_tree
    assert not LoopState.from_json(state.to_json()).paused_for_checks
    assert "Approve anyway" not in _buttons(panel)
    assert not chat_review_loop.resume_loop(panel, state, waive_checks=True)


@pytest.mark.asyncio
async def test_reopen_last_round_checks_pause_and_waive(qtbot, project, tmp_path, monkeypatch):
    from polyglot_ai.core.database import Database

    db = Database(tmp_path / "paused.db")
    await db.init()
    try:
        panel, builder, reviewer = _checks_panel(
            qtbot,
            project,
            monkeypatch,
            [_say("Done."), _say("No checks here.")],
            [_verdict("approve")],
            lambda _: "",
            max_rounds=1,
        )
        panel._db = db
        state = await _run(panel)
        assert state.paused_for_checks
        raw = json.loads(state.to_json())
        raw.pop("checks_pause")
        assert not LoopState.from_json(json.dumps(raw)).paused_for_checks
        other = _panel(qtbot, project, builder, reviewer)
        other._db = db
        other._current_conversation.id = panel._current_conversation.id
        await chat_review_loop.restore(other, other._current_conversation.id)
        assert other._saved_loop.paused_for_checks
        _buttons(other)["Approve anyway"].click()
        await asyncio.wait_for(other._workflow_task, timeout=20)
        saved = LoopState.from_json(await db.get_review_loop(other._current_conversation.id))
        assert saved.waived and saved.stop == Stop.APPROVED and not saved.checks_pause
        assert len(reviewer.requests) == 1
        assert "without passing checks" in chat_review_loop.end_notification(saved)[1]
    finally:
        await db.close()


def test_missing_runner_on_retry_does_not_erase_a_real_failure():
    from polyglot_ai.core.ai.models import Message

    calls = [_shell(1, "pytest"), _shell(2, "pytest"), _shell(3, "make test")]
    messages = [
        Message(role="assistant", content=None, tool_calls=calls),
        Message(role="tool", content="one failed\n[exit code: 1]", tool_call_id="t1"),
        Message(
            role="tool",
            content=CommandStartError("Error executing command: No such file\n[exit code: 1]", 1),
            tool_call_id="t2",
        ),
        Message(role="tool", content="passed", tool_call_id="t3"),
    ]
    checks = checks_run(messages)
    assert [(c["command"], c["passed"]) for c in checks] == [("pytest", False), ("make test", True)]
    assert "one failed" in checks[0]["output"]


@pytest.mark.parametrize("by_builder", [True, False])
def test_pr_body_discloses_only_the_current_snapshot_waiver(qtbot, project, by_builder):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    state = LoopState(
        config=chat_review_loop.LoopConfig(),
        task="fix",
        builder_id=BUILDER,
        reviewer_id=REVIEWER,
        round=1,
        last_tree="approved",
        checks_waived="approved",
    )
    draft = ui.ship.Draft("subject", pr_body="Summary", by_builder=by_builder)
    disclosure = "Accepted by the user without its checks passing."
    assert ui.pr_body(panel, state, draft).count(disclosure) == 1
    state.last_tree = "changed"
    assert disclosure not in ui.pr_body(panel, state, draft)


@pytest.mark.parametrize(
    ("command", "tool", "kind", "service"),
    [
        ("pytest -q tests/a.py", "pytest test", "test", ""),
        (".venv/bin/python -m pytest", "pytest test", "test", ""),
        ("ruff check tests", "ruff", "lint/type", ""),
        ("uv run ruff check .", "ruff", "lint/type", ""),
        ("npm run typecheck", "npm typecheck", "lint/type", ""),
        ("npm run build", "npm run build", "build", ""),
        ("CI=1 npm test", "npm test", "test", [["CI=1"]]),
        ("make lint", "make lint", "lint/type", ""),
        ("./gradlew check", "gradlew check", "test", ""),
        ("node --test", "node test", "test", ""),
        ("npx next build", "next build", "build", ""),
        ("python manage.py test", "manage.py test", "test", ""),
        ("python manage.py check", "manage.py check", "lint/type", ""),
        ("bash ci/lint.sh", "ci/lint.sh lint", "lint/type", ""),
        ("shellcheck ci/run-tests.sh", "shellcheck", "lint/type", ""),
        (
            "docker compose exec -T backend pytest",
            "pytest test",
            "test",
            [["docker", "compose", "exec", "backend"]],
        ),
        (
            "docker run --rm img:latest ci/lint.sh",
            "ci/lint.sh lint",
            "lint/type",
            [["docker", "run", "img:latest"]],
        ),
        (
            "docker compose --env-file x config --quiet",
            "container config",
            "lint/type",
            [["docker", "compose"]],
        ),
        (
            "docker compose -f dev.yml config",
            "container config",
            "lint/type",
            [["docker", "compose", ["-f", "dev.yml"]]],
        ),
        ("docker compose build web", "container build", "build", [["docker", "compose"]]),
    ],
)
def test_a_check_is_described_by_the_tool_that_does_it(command, tool, kind, service):
    assert chat_review_loop.is_check(command)
    name, category, context, targets = chat_review_loop._describe_check(command)
    assert (name, category) == (tool, kind)
    assert (json.loads(context) if context else "") == service
    assert targets


@pytest.mark.parametrize(
    ("failed", "passed", "kept"),
    [
        ("docker compose config", "docker compose --env-file .env.example config", False),
        ("ruff check .", "ruff check src", True),
        ("ruff check src", "ruff check .", False),
        ("ruff check backend", "ruff check frontend", True),
        ("ruff check src/api/a.py", "ruff check src", False),
        ("ruff check src/api", "ruff check src/api2", True),
        ("ruff check src/api src/web", "ruff check src/api", True),
        ("ruff check src/api src/web", "ruff check src", False),
        ("ruff check .", "ruff check --select F .", True),
        ("python -m py_compile bad.py", "python -m py_compile good.py", True),
        ("docker compose --env-file a config", "docker compose --env-file b config", True),
        ("docker compose config", "docker compose --profile web config", True),
        (
            "docker compose config --quiet",
            "docker compose -p django-tasks-check --env-file .env.example config --quiet",
            False,
        ),
        (
            "docker compose exec -T api ruff check .",
            "docker compose exec api ruff check --no-cache .",
            False,
        ),
        (
            "docker compose run --rm --no-deps api ruff check .",
            "docker compose run --rm api ruff check .",
            True,
        ),
        (
            "docker compose -f a.yml exec api ruff check .",
            "docker compose -f b.yml exec api ruff check .",
            True,
        ),
        (
            "docker compose -p a exec api ruff check .",
            "docker compose -p b exec api ruff check .",
            True,
        ),
        (
            "docker compose exec -w /app api ruff check .",
            "docker compose exec -w /web api ruff check .",
            True,
        ),
        (
            "docker compose exec -w /app api ruff check src",
            "docker compose exec -w /app api ruff check .",
            False,
        ),
        (
            "docker compose --project-directory a config",
            "docker compose --project-directory b config",
            True,
        ),
        (
            "docker compose -p config -f a.yml config",
            "docker compose -p config -f b.yml config",
            True,
        ),
        (
            "docker run -v src:/app ci ruff check .",
            "docker run -v other:/app ci ruff check .",
            True,
        ),
        ("ruff check .", "mypy src", True),
        ("npm run lint", "npm run typecheck", True),
        ("docker compose build web", "docker compose build api", True),
        ("docker compose -f a.yml config", "docker compose -f b.yml config", True),
        ("docker compose exec api ruff check .", "docker compose exec web ruff check .", True),
        # A failed test is only ever settled by the same command.
        ("pytest", "pytest tests/a.py", True),
        ("pytest tests/a.py", "pytest", True),
    ],
)
def test_what_can_replace_a_failed_check(failed, passed, kept):
    from polyglot_ai.core.ai.models import Message

    messages = [
        Message(role="assistant", content=None, tool_calls=[_shell(1, failed), _shell(2, passed)]),
        Message(role="tool", content="no\n[exit code: 1]", tool_call_id="t1"),
        Message(role="tool", content="ok", tool_call_id="t2"),
    ]
    commands = [c["command"] for c in checks_run(messages)]
    assert commands == ([failed, passed] if kept else [passed])


def test_a_later_failure_is_not_replaced_by_an_earlier_pass():
    from polyglot_ai.core.ai.models import Message

    calls = [_shell(1, "ruff check src"), _shell(2, "ruff check .")]
    messages = [
        Message(role="assistant", content=None, tool_calls=calls),
        Message(role="tool", content="ok", tool_call_id="t1"),
        Message(role="tool", content="no\n[exit code: 1]", tool_call_id="t2"),
    ]
    assert [c["passed"] for c in checks_run(messages)] == [True, False]


def test_only_older_passes_give_way_to_a_check_on_the_final_files():
    def check(name, tree, kind="test", service="", passed=True, earlier=True):
        return dict(command=name, directory_id="d", tree=tree, kind=kind, service=service, tool="pytest", targets=[["root"]],
                    passed=passed, earlier=earlier)  # fmt: skip

    checks = [
        check("old pass", "old"),
        check("old failure", "old", passed=False),
        check("old lint", "old", kind="lint/type"),
        check("other container", "old", service="api"),
        check("this round, before an edit", "old", earlier=False),
        check("final", "new", earlier=False),
    ]
    kept = [c["command"] for c in chat_review_loop.settle_checks(checks, "new")]
    assert kept == [c["command"] for c in checks[1:]]
    assert chat_review_loop.settle_checks(checks[:3], "new") == checks[:3]


@pytest.mark.asyncio
async def test_a_fix_round_need_not_repeat_every_earlier_command(qtbot, project, monkeypatch):
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _run_command(2, "pytest tests/test_upload.py"),
            _run_command(3, "pytest"),
            _say("Done."),
            _write(4, "src/upload.py", "retries = 5\n"),
            _run_command(5, "pytest"),
            _say("F1: fixed - capped\nSTATUS: completed"),
        ],
        [
            _verdict(findings=[FINDING]),
            _verdict("approve", previous=[{"id": "F1", "status": "fixed"}]),
        ],
        lambda _: "passed",
    )
    state = await _run(panel)
    assert state.stop == Stop.APPROVED and state.round == len(reviewer.requests) == 2
    assert [c["command"] for c in state.checks] == ["pytest"]
    assert LoopState.from_json(state.to_json()).checks_ok()


def _coverage_check(command, output="ok", tree="new", directory="."):
    from polyglot_ai.core.ai.models import Message

    call = _shell(1, command)
    call.arguments = json.dumps({"command": command, "workdir": directory})
    return checks_run(
        [
            Message(role="assistant", content=None, tool_calls=[call]),
            Message(role="tool", content=output, tool_call_id=call.id),
        ],
        {call.id: tree},
    )[0]


@pytest.mark.parametrize(
    "first, final, covered",
    [
        ("pytest tests/backend", "pytest tests/frontend", False),
        ("pytest", "pytest tests/backend", False),
        ("pytest tests/a.py", "pytest -q", True),
        ("pytest tests/a.py", "pytest tests", True),
        ("pytest tests/backend", "pytest -k frontend", False),
        ("pytest tests/backend", "npm test", False),
        ("docker compose build api", "docker compose build web", False),
        ("docker compose config", "ruff check .", False),
        ("docker compose config", "docker compose --env-file .env.example config", True),
        ("docker compose --profile a build web", "docker compose --profile b build web", False),
        (
            "docker compose -f a.yml exec api pytest",
            "docker compose -f b.yml exec api pytest",
            False,
        ),
        ("docker compose exec api pytest tests/a.py", "docker compose exec api pytest", True),
        (
            "docker compose exec --workdir=/app api pytest",
            "docker compose exec --workdir=/web api pytest",
            False,
        ),
        ("docker run ci docker exec api pytest", "docker run other docker exec api pytest", False),
        ("docker compose exec api pytest", "docker compose exec web pytest", False),
        ("ruff check src", "ruff check .", True),
        ("ruff check .", "ruff check src", False),
        ("python -m py_compile a.py", "python -m py_compile b.py", False),
        ("npm run build -- --workspace=a", "npm run build -- --workspace=b", False),
        ("pytest tests/a.py -q", "pytest -q -p no:cacheprovider", True),
        ("pytest tests/a.py", "pytest -p other_plugin", False),
        ("python manage.py test tasks", "python manage.py test", True),
        ("python manage.py test tasks.tests.Api -v 2", "python manage.py test tasks", True),
        ("python manage.py test", "python manage.py test tasks", False),
        ("python manage.py test tasks", "python manage.py test tasks2", False),
        ("python manage.py test tasks", "python manage.py test --tag fast", False),
        ("python manage.py test tasks", "python manage.py test -k tasks", False),
        ("python a/manage.py test tasks", "python b/manage.py test", False),
        ("python manage.py test tasks", "python manage.py check", False),
        (
            "docker compose exec -T api pytest tests/a.py",
            "docker compose exec api pytest",
            True,
        ),
    ],
)
def test_coverage_survives_restart_for_old_passes(first, final, covered):
    old = _coverage_check(first, "passed", "old")
    old["earlier"] = True
    state = LoopState(
        task="verify", config=chat_review_loop.LoopConfig(), last_tree="new", checks=[old]
    )
    restored = LoopState.from_json(state.to_json())
    checks = chat_review_loop.combine_checks([*restored.checks, _coverage_check(final)])
    restored.checks = chat_review_loop.settle_checks(checks, "new")
    assert restored.checks_ok() is covered
    assert len(restored.checks) == (1 if covered else 2)


@pytest.mark.parametrize(
    ("missing", "directory", "final", "replaced"),
    [
        ("pytest", ".", "docker compose exec -T backend pytest", True),
        (
            "python manage.py test",
            "backend",
            "docker compose run --rm backend python manage.py test",
            True,
        ),
        ("python manage.py test", "backend", "docker compose run --rm backend pytest", False),
        ("pytest tests/a.py", "api", "make test", False),
        ("pytest tests/billing", ".", "docker compose exec search pytest tests", False),
        ("pytest tests/billing tests/search", ".", "docker compose exec search pytest", False),
        ("pytest tests/billing/a tests/billing/b", ".", "docker compose exec billing pytest", True),
        ("pytest tests/billing tests/search", ".", "docker compose exec tests pytest", False),
        ("pytest tests/billing", ".", "docker compose exec tests pytest tests/billing", True),
        (
            "pytest tests/billing",
            ".",
            "docker compose exec -w /app/search/tests search pytest tests/billing",
            False,
        ),
        (
            "pytest tests/billing",
            ".",
            "docker compose exec -w /app/billing billing pytest tests/billing",
            True,
        ),
        ("npm test", ".", "docker compose exec frontend npm run test", True),
        ("jest", ".", "jest --runInBand", True),
        ("jest", ".", "jest --runInBand src/app.test.js", False),
        ("pytest tests/billing", ".", "npm test", False),
        ("pytest tests/billing", ".", "pytest tests/search", False),
        ("pytest tests/billing", ".", "docker compose exec search pytest", False),
        ("pytest tests/billing", ".", "docker compose exec backend pytest tests/billing", True),
        ("pytest", ".", "pytest tests/billing", False),
        ("pytest -k billing", ".", "pytest -k search", False),
        ("yamllint .", ".", "docker run --rm ci ci/lint.sh", True),
        # Lint says nothing about the tests that never ran, nor the reverse.
        ("pytest", ".", "ruff check .", False),
        ("yamllint .", ".", "pytest", False),
    ],
)
def test_missing_test_runner_requires_matching_coverage(missing, directory, final, replaced):
    output = CommandStartError("Error executing command: No such file\n[exit code: 1]", 1)
    old = _coverage_check(missing, output, directory=directory)
    assert old["runner_missing"]
    state = LoopState(task="retry", config=chat_review_loop.LoopConfig(), checks=[old])
    old = LoopState.from_json(state.to_json()).checks[0]
    new = _coverage_check(final)
    assert chat_review_loop.combine_checks([old, new]) == ([new] if replaced else [old, new])
    # A test that ran and failed is another matter.
    failed = _coverage_check("pytest tests/b.py", "1 failed\n[exit code: 1]", directory=directory)
    assert chat_review_loop.combine_checks([failed, new]) == [failed, new]


def test_legacy_check_without_targets_requires_exact_rerun():
    old = _coverage_check("ruff check backend", "failed\n[exit code: 1]")
    old.pop("targets")
    new = _coverage_check("ruff check .")
    assert chat_review_loop.combine_checks([old, new]) == [old, new]
    exact = _coverage_check("ruff check backend")
    assert chat_review_loop.combine_checks([old, exact]) == [
        dict(exact, attempts=["failed"], attempt_trees=[old["tree"]])
    ]


def test_coverage_metadata_does_not_store_unredacted_arguments():
    entry = _coverage_check(
        "docker compose -f private.yml exec -w /private api pytest private/test_a.py"
    )
    entry.pop("command")
    assert "private" not in json.dumps(entry)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first, retry, approved",
    [
        ("docker compose config", "docker compose --env-file .env.example config", True),
        ("ruff check backend/", "ruff check frontend/", False),
        ("ruff check backend/", "ruff check .", True),
    ],
)
async def test_checks_only_retry_requires_coverage(
    qtbot, project, monkeypatch, first, retry, approved
):
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_run_command(2, first), _say("Done."), _run_command(3, retry), _say("Done.")],
        [_verdict("approve")],
        lambda command: "failed\n[exit code: 1]" if command == first else "passed",
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel)
    assert len(reviewer.requests) == 1
    assert state.stop == (Stop.APPROVED if approved else Stop.NEEDS_YOU)
    assert state.paused_for_checks is not approved
    assert state.checks_ok() is approved
    assert not state.waived


def _met(note):
    return _say(
        json.dumps(
            dict(
                verdict="approve",
                summary="Reviewed",
                findings=[],
                previous=[],
                requirements=[dict(text="Limit retries", status="met", note=note)],
            )
        )
    )


@pytest.mark.asyncio
async def test_functional_pass_precedes_review_and_report_expands(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QToolButton
    from polyglot_ai.core.review import loop_verification as verification

    panel, builder, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _run_command(2, "pytest"),
            _say("Done."),
            _run_command(3, "python scripts/smoke_test.py"),
            _say("Verified."),
        ],
        [_met("C2 passed")],
        lambda cmd: "4 passed" if cmd == "pytest" else "PASS runtime\nPASS functional",
        require_functional=True,
        require_evidence=True,
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel)
    assert state.stop == Stop.APPROVED, state.stop_detail
    assert len(reviewer.requests) == 1 and "C2 python scripts/smoke_test.py" in str(
        reviewer.requests[0]["messages"]
    )
    assert verification.level(state) == 5 and state.evidence_verified
    assert sum(bool(u.get("request")) for u in state.usage) == len(builder.requests) + len(
        reviewer.requests
    )
    buttons = panel.findChildren(QToolButton, "reviewReportToggle")
    button = next(b for b in buttons if b.text() == "Requirements and evidence")
    detail = next(
        m for m in panel.findChildren(ChatMessage) if m.content.startswith("Evidence references")
    )
    assert detail.isHidden()
    button.click()
    assert not detail.isHidden()
    button.click()
    assert detail.isHidden()
    assert "Run verification" in _buttons(panel)


@pytest.mark.asyncio
async def test_no_waiver_for_required_functionality(qtbot, project, monkeypatch):
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_run_command(2, "pytest"), _say("Done."), _say("No browser."), _say("No browser.")],
        [_verdict("approve")],
        lambda _: "4 passed",
        require_functional=True,
    )
    state = await _run(panel, "Build a Next.js frontend")
    assert state.stop == Stop.NEEDS_YOU and state.waiting_for_user
    assert "browser" in state.stop_detail and "Approve anyway" not in _buttons(panel)
    assert len(reviewer.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "note,stop",
    [("src/upload.py:1", Stop.APPROVED), ("src/upload.py:77", Stop.FAILED), ("C9", Stop.FAILED)],
)
async def test_strict_evidence_one_correction(qtbot, project, note, stop):
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "q\n"), _say("Done.")])
    reviewer = _Model("openai_oauth", [_met("looks fine"), _met(note)])
    panel = _panel(qtbot, project, builder, reviewer, require_evidence=True)
    state = await _run(panel)
    assert len(reviewer.requests) == 2
    assert state.stop == stop, state.stop_detail
    assert state.evidence_verified == (stop == Stop.APPROVED)


@pytest.mark.asyncio
async def test_minor_finding_requires_fix_and_another_review(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "q\n"),
            _say("Done."),
            _write(2, "src/upload.py", "fixed\n"),
            _say("F1: fixed — capped at 5"),
        ],
    )
    minor = dict(FINDING, severity="low", suggestion="cap retries", simple_fix=True)
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict("approve", [minor]),
            _verdict("approve", previous=[dict(id="F1", status="fixed")]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, fix_minor=True)
    state = await _run(panel)
    assert state.stop == Stop.APPROVED and state.round == 2
    assert state.ledger["F1"].status == "fixed"


@pytest.mark.asyncio
async def test_verification_follow_up_no_new_edits_or_commit(qtbot, project, monkeypatch):
    panel, builder, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_run_command(2, "pytest"), _say("Done.")],
        [_verdict("approve", [dict(FINDING, severity="low")])],
        lambda _: "PASS runtime\nPASS functional",
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    first = await _run(panel)
    assert first.converged and "Fix remaining findings" in _buttons(panel)
    builder.script.extend(
        [
            _write(3, "src/upload.py", "should not change"),
            _run_command(4, "python scripts/smoke_test.py"),
            _say("Done."),
        ]
    )
    reviewer.script.append(_verdict("approve"))
    panel._input.setPlainText("draft")
    _buttons(panel)["Run verification"].click()
    assert panel._saved_loop is first
    panel._input.clear()
    _buttons(panel)["Run verification"].click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    state = panel._saved_loop
    assert state.verification_only and state.converged, state.stop_detail
    assert not state.approved and not state.files
    assert (Path(project) / "src/upload.py").read_text() == "q\n"
    assert "commit" not in chat_review_loop.end_notification(state)[1]


@pytest.mark.parametrize(
    ("command", "output", "observed"),
    [
        ("docker compose config -q", "(no output)", ["compose"]),
        (
            "docker compose exec -T backend python manage.py migrate --check",
            "(no output)",
            ["migrations"],
        ),
        ("docker compose ps --format json", '{"State":"running","Health":"healthy"}', ["runtime"]),
        ("docker compose ps --format=json", '{"State":"running","Health":"starting"}', []),
        ("npx playwright test", "2 passed (1.5s)", ["browser", "functional", "runtime"]),
        ("python -m pytest tests/e2e", "1 passed", ["functional"]),
        ("python scripts/smoke_test.py", "PASS functional\n[exit code: 1]", []),
        ("npm run test:e2e", "0 passed", []),
        (
            "npx playwright test",
            "3 passed (4s)\nshows 'payment failed'",
            ["browser", "functional", "runtime"],
        ),
        ("pytest tests/e2e", "3 passed, 0 failed", ["functional"]),
        ("npx playwright test --list", "1 passed", None),
        ("pytest --collect-only tests/e2e", "1 passed", None),
        ("echo smoke_test.py", "PASS functional", None),
    ],
)
def test_verification_commands(command, output, observed):
    from polyglot_ai.core.ai.models import Message, ToolCall

    call = ToolCall(
        id="check", function_name="shell_exec", arguments=json.dumps(dict(command=command))
    )
    checks = checks_run(
        [
            Message(role="assistant", content="PASS functional", tool_calls=[call]),
            Message(role="tool", tool_call_id="check", content=output),
        ],
        {"check": "snapshot"},
    )
    if observed is None:
        assert not checks
    else:
        assert checks[0]["observations"] == observed
        assert checks[0]["passed"] == bool(observed)


@pytest.mark.parametrize(
    ("command", "output"),
    [
        ("python scripts/smoke_test.py", "ok: add\nok: complete\nok: delete"),
        ("npm run test:e2e", "All specs passed!"),
        ("pytest tests/smoke", "2 passed, 1 skipped in 0.3s"),
    ],
)
def test_a_success_the_app_cannot_read_passes_without_credit(command, output):
    (check,) = checks_run(_command_result(command, output), {"check": "snapshot"})
    assert check["passed"] and check["exit"] == 0 and check["observations"] == []


def _command_result(command, output):
    from polyglot_ai.core.ai.models import Message, ToolCall

    call = ToolCall(
        id="check", function_name="shell_exec", arguments=json.dumps(dict(command=command))
    )
    return [
        Message(role="assistant", content=None, tool_calls=[call]),
        Message(role="tool", tool_call_id="check", content=output),
    ]


@pytest.mark.parametrize(("folder", "counts"), [("app", True), ("app/api", True), ("other", False)])
def test_services_of_another_project_are_no_evidence(tmp_path, folder, counts):
    row = dict(
        State="running",
        Health="healthy",
        Labels="com.docker.compose.project=x,"
        f"com.docker.compose.project.working_dir={tmp_path / folder},a=b",
    )
    messages = _command_result("docker compose -p x ps --format json", json.dumps(row))
    (check,) = checks_run(messages, {"check": "snapshot"}, tmp_path / "app")
    assert check["observations"] == (["runtime"] if counts else [])


def test_each_model_may_read_a_file_once():
    from types import SimpleNamespace

    loop = SimpleNamespace(state=SimpleNamespace(repeated_reads=0), _reads=set())
    count = chat_review_loop.ReviewLoop._count_read
    count(loop, "builder", "file_read", '{"path": "a.py"}')
    count(loop, "reviewer", "file_read", {"path": "a.py"})
    assert loop.state.repeated_reads == 0
    count(loop, "reviewer", "file_read", {"path": "a.py"})
    assert loop.state.repeated_reads == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("required", [False, True])
async def test_a_smoke_test_with_its_own_output(qtbot, project, monkeypatch, required):
    """It must not block an ordinary loop, nor satisfy one that asks for proof."""
    turn = [_run_command(2, "pytest"), _run_command(3, "python smoke_test.py"), _say("Done.")]
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [*turn, _say("Nothing to add."), _say("Nothing to add.")] if required else turn,
        [_verdict("approve")],
        lambda command: "4 passed" if command == "pytest" else "ok: add\nok: delete",
        require_functional=required,
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel)
    assert state.stop == (Stop.NEEDS_YOU if required else Stop.APPROVED), state.stop_detail


@pytest.mark.asyncio
async def test_service_status_is_not_a_project_check(qtbot, project, monkeypatch):
    healthy = '{"State":"running","Health":"healthy"}'
    panel, _, _ = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_run_command(2, "docker compose ps --format json"), _say("Done."), _say("No tests.")],
        [_verdict("approve")],
        lambda _: healthy,
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel)
    assert state.stop == Stop.NEEDS_YOU and not state.checks_ok()


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [True, False])
async def test_real_smoke_harness_verifies_read_before_absence(
    qtbot, project, monkeypatch, success
):
    import sqlite3

    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    script = """import sqlite3
db=sqlite3.connect(':memory:')
db.execute('CREATE TABLE tasks(id INTEGER PRIMARY KEY, done INT)')
db.execute('INSERT INTO tasks VALUES (1,0)')
assert db.execute('SELECT done FROM tasks WHERE id=1').fetchone()==(0,)
db.execute('UPDATE tasks SET done=1 WHERE id=1')
assert db.execute('SELECT done FROM tasks WHERE id=1').fetchone()==(1,)
db.execute('DELETE FROM tasks WHERE id=1')
"""
    if not success:
        script += "db.close()\n"
    script += "assert db.execute('SELECT id FROM tasks').fetchall()==[]\nprint('PASS functional')\n"
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "smoke_test.py", script),
            _run_command(2, "python smoke_test.py"),
            _say("Done."),
        ],
    )
    panel = _panel(
        qtbot,
        project,
        builder,
        _Model("openai_oauth", [_verdict("approve")]),
        require_functional=True,
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel, "Add a smoke test")
    assert state.converged is success, (state.stop_detail, state.checks)
    assert state.checks[0]["observations"] == (["functional"] if success else [])
    if not success:
        assert sqlite3.ProgrammingError.__name__ in state.checks[0]["output"]


@pytest.mark.asyncio
async def test_fix_parked_finding_starts_separate_review(qtbot, project, monkeypatch):
    panel, builder, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_run_command(2, "pytest"), _say("Done.")],
        [_verdict("approve", [dict(FINDING, severity="low")])],
        lambda _: "4 passed",
    )
    first = await _run(panel)
    builder.script.extend(
        [_write(3, "src/upload.py", "corrected\n"), _run_command(4, "pytest"), _say("Done.")]
    )
    reviewer.script.append(_verdict("approve"))
    _buttons(panel)["Fix remaining findings"].click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    second = panel._saved_loop
    assert second is not first and second.converged and not second.verification_only
    assert FINDING["title"] in second.task and first.ledger["F1"].status == "parked"
    assert len(reviewer.requests) == 2 and second.checks_ok()


@pytest.mark.asyncio
async def test_verification_only_rejects_side_effects_of_test(qtbot, project, monkeypatch):
    def check(command):
        (project / "src/upload.py").write_text("changed")
        return "PASS functional"

    panel, builder, reviewer = _checks_panel(qtbot, project, monkeypatch, [], [], check)
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    builder.script = [_run_command(1, "python smoke_test.py"), _say("Done.")]
    assert start_loop(
        panel, "Run a smoke test", {"require_functional": True}, verification_only=True
    )
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    state = panel._saved_loop
    assert state.stop == Stop.VERIFICATION_FAILED and not state.approved and not reviewer.requests
    assert "Review updated files" not in _buttons(panel)


@pytest.mark.parametrize(
    ("command", "output"),
    [
        ("python manage.py test", "Found 0 test(s).\nRan 0 tests in 0.000s\nOK"),
        ("docker compose exec -T backend python manage.py test", "Ran 0 tests\nOK"),
        ("python -m unittest", "Ran 0 tests in 0.000s\nOK"),
        ("pytest", "no tests ran in 0.1s"),
        ("uv run pytest", "collected 0 items"),
        ("npm test", "No tests found, exiting with code 0"),
        ("npx jest", "Tests:       0 total"),
        ("vitest run", "No test files found"),
        ("node --test", "# tests 0\n# pass 0"),
        ("npm run test:e2e", "0 passing (1ms)"),
        ("npx playwright test", "\x1b[32m0 passed\x1b[0m"),
    ],
)
def test_a_zero_exit_with_no_tests_cannot_approve(command, output):
    from polyglot_ai.core.review.loop import LoopConfig, checks_summary, checks_text

    state = LoopState(LoopConfig(), "task", last_tree="final")
    state.checks = checks_run(_command_result(command, output), {"check": "final"})
    (check,) = state.checks
    assert not check["passed"] and check["exit"] == 0 and check["observations"] == []
    assert not state.checks_ok() and state.needs_checks()
    restored = LoopState.from_json(state.to_json())
    assert "no tests ran" in checks_summary(restored) and "no tests ran" in checks_text(restored)


@pytest.mark.parametrize(
    ("command", "output"),
    [
        ("pytest", "10 passed"),
        ("python manage.py test", "Ran 10 tests in 0.05s\nOK"),
        ("npm test", "Tests: 10 passed, 10 total"),
        ("ruff check .", "no tests found"),
        ("cargo test", "running 0 tests\nrunning 2 tests\ntest result: ok. 2 passed"),
    ],
)
def test_nonempty_runs_and_nontest_commands_still_pass(command, output):
    (check,) = checks_run(_command_result(command, output), {"check": "final"})
    assert check["passed"]


def test_real_pytest_ignored_workflow_cannot_satisfy_functional_verification(tmp_path):
    from polyglot_ai.core.review.loop import LoopConfig

    tests = tmp_path / "tests"
    (tests / "e2e").mkdir(parents=True)
    (tests / "test_unit.py").write_text("def test_unit(): assert True\n")
    (tests / "e2e/test_workflow.py").write_text("def test_workflow(): assert False\n")
    args = ["--ignore", "tests/e2e"]
    result = subprocess.run(
        [sys.executable, "-m", "pytest", *args],
        cwd=tmp_path,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0 and "1 passed" in result.stdout
    state = LoopState(
        LoopConfig(require_functional=True),
        "task",
        last_tree="final",
        verification_plan=["functional"],
    )
    state.checks = checks_run(
        _command_result("pytest --ignore tests/e2e", result.stdout), {"check": "final"}
    )
    assert state.checks_ok() and not state.checks[0]["observations"] and state.needs_checks()


@pytest.mark.asyncio
async def test_run_verification_rebuilds_plan_and_keeps_file_goals(qtbot, project, monkeypatch):
    panel, builder, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_run_command(2, "pytest"), _say("Done.")],
        [_verdict("approve")],
        lambda cmd: "3 passed" if cmd == "pytest" else "PASS functional",
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    first = await _run(panel, "Fix the login in our Next.js app")
    assert first.converged and not first.verification_plan
    first.verification_plan = ["compose"]
    first.answers = ["Check Django too.\n\n--- notes.txt ---\nPostgreSQL"]
    builder.script.extend(
        [_run_command(3, "python smoke_test.py"), _say("Done."), _say("No browser.")]
    )
    reviewer.script.append(_verdict("approve"))
    _buttons(panel)["Run verification"].click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    state = panel._saved_loop
    assert state.verification_only and state.stop == Stop.NEEDS_YOU
    assert set(state.verification_plan) == {
        "compose",
        "runtime",
        "migrations",
        "functional",
        "browser",
    }
    assert "browser" in state.stop_detail and "Approve anyway" not in _buttons(panel)


@pytest.mark.asyncio
@pytest.mark.parametrize("recovers", [True, False])
async def test_unhealthy_stack_needs_another_health_check(qtbot, project, monkeypatch, recovers):
    status = "docker compose ps --format json"
    probes = []

    def output(command):
        if command != status:
            return "3 passed"
        health = "healthy" if probes and recovers else "unhealthy"
        probes.append(health)
        return json.dumps(
            dict(
                State="running",
                Health=health,
                Labels=f"com.docker.compose.project.working_dir={project}",
            )
        )

    panel, _, _ = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _run_command(2, "pytest"),
            _run_command(3, "npx playwright test"),
            _run_command(4, status),
            _say("Done."),
            _run_command(5, status),
            _say("Checked again."),
            _say("Still unavailable."),
        ],
        [_met("C2 passed")],
        output,
        require_functional=True,
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel, "Build a Next.js frontend")
    assert len(probes) == 2 and state.checks_ok()
    assert state.stop == (Stop.APPROVED if recovers else Stop.NEEDS_YOU), state.stop_detail


_E2E = (
    "env COMPOSE_PROJECT_NAME=taskboard-e2e POSTGRES_PASSWORD=throwaway-value-1 "
    "DJANGO_SECRET_KEY=throwaway-value-2 FRONTEND_PORT=3002 docker compose "
)
_BLOCKED = SandboxBlocked("Command blocked: Dangerous flag 'exec' is not allowed\n[exit code: 1]")


@pytest.mark.parametrize(
    ("first", "output", "then", "settled"),
    [
        ("exec -T backend python manage.py test", _BLOCKED, "run --rm backend pytest", False),
        (
            "exec -T backend python manage.py test",
            _BLOCKED,
            "run --rm backend python manage.py test",
            True,
        ),
        # Lint can't stand in for tests that never ran.
        ("exec -T backend python manage.py test", _BLOCKED, "run --rm backend ruff check .", False),
        ("exec -T backend pytest", "1 failed\n[exit code: 1]", "run --rm backend pytest", False),
        ("exec -T backend pytest", "User rejected this tool call.", "run backend pytest", False),
        # What a suite prints about blocked commands is its own failure.
        ("exec -T backend pytest", "test_a\n" + _BLOCKED, "run --rm backend pytest", False),
    ],
)
def test_a_check_the_app_blocked_never_ran(first, output, then, settled):
    from polyglot_ai.core.review.loop import LoopConfig, checks_summary, fix_message

    state = LoopState(LoopConfig(), "task", last_tree="final")
    state.checks = checks_run(_command_result(_E2E + first, output), {"check": "final"})
    blocked = isinstance(output, SandboxBlocked)
    assert ("Polyglot AI blocked it: Dangerous flag" in checks_summary(state)) is blocked
    assert ("running it again won't help" in fix_message(state, "GPT", "checks")) is blocked
    later = checks_run(_command_result(_E2E + then, "8 passed"), {"check": "final"})
    state.checks = chat_review_loop.combine_checks([*state.checks, *later])
    assert state.checks_ok() is settled


@pytest.mark.parametrize(
    ("command", "label"),
    [
        (_E2E + "exec -T backend pytest", "env … docker compose exec -T backend pytest"),
        ("CI=1 pytest -q", "CI=1 pytest -q"),
        (
            "A='two words here' B=\"and some more\" LONG=value-value-value pytest -k 'a b'",
            "env … pytest -k 'a b'",
        ),
        ("pytest tests/" + "a" * 60 + ".py", "pytest tests/" + "a" * 60 + ".py"),
    ],
)
def test_check_names_drop_a_long_run_of_variables(command, label):
    (check,) = checks_run(_command_result(command, "1 passed"), {"check": "final"})
    assert check["command"] == label and "throwaway" not in json.dumps(check)


@pytest.mark.asyncio
async def test_blocked_test_then_another_way_is_approved(qtbot, project, monkeypatch):
    blocked, allowed = _E2E + "exec -T backend pytest", _E2E + "run --rm backend pytest"
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _run_command(2, blocked),
            _say("The app blocked the tests."),
            _run_command(3, allowed),
            _say("They pass."),
        ],
        [_verdict("approve")],
        lambda command: _BLOCKED if command == blocked else "8 passed",
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel)
    assert state.stop == Stop.APPROVED, state.stop_detail
    assert len(reviewer.requests) == 1


@pytest.mark.asyncio
async def test_only_real_sandbox_refusals_can_be_replaced(project):
    from polyglot_ai.core.ai.tools.shell_tools import shell_exec
    from polyglot_ai.core.review.loop import LoopConfig, not_started

    output = await shell_exec(Sandbox(project), {"command": "pytest -k exec"})
    assert isinstance(output, SandboxBlocked)
    later = checks_run(_command_result("python -m pytest -k exec", "4 passed"), {"check": "final"})
    unrelated = checks_run(_command_result("pytest tests/ui", "4 passed"), {"check": "final"})
    for result, blocked in [
        (output, True),
        (str(output), False),
        ("Command blocked: API rejected operation\n[exit code: 1]", False),
    ]:
        state = LoopState(LoopConfig(), "task", last_tree="final")
        state.checks = checks_run(_command_result("pytest -k exec", result), {"check": "final"})
        state = LoopState.from_json(state.to_json())
        (check,) = state.checks
        assert check["sandbox_blocked"] is blocked and not check["runner_missing"]
        assert bool(not_started(check)) is blocked
        assert len(chat_review_loop.combine_checks([check, *unrelated])) == 2
        state.checks = chat_review_loop.combine_checks([check, *later])
        assert state.checks_ok() is blocked


def test_blocked_retry_cannot_erase_previous_test_failure():
    calls = [
        ("pytest", "1 failed\n[exit code: 1]"),
        ("pytest", _BLOCKED),
        ("pytest tests/ui", "4 passed"),
    ]
    checks = [checks_run(_command_result(cmd, out), {"check": "final"})[0] for cmd, out in calls]
    kept = chat_review_loop.combine_checks(checks)
    assert kept == [checks[0], checks[2]]


@pytest.mark.parametrize(
    "prefix",
    [
        "env -i CI=1",
        "/usr/bin/env -u HOME CI=1",
        "env --unset=HOME",
        "env --ignore-environment -- CI=1",
        "env A=1 env B=2",
    ],
)
def test_env_check_parsing_agrees_with_sandbox(project, prefix):
    cmd = prefix + " docker compose exec -T backend python -m pytest tests/e2e"
    assert Sandbox(project).validate_command(cmd, user_approved=True)[0]
    assert not Sandbox(project).validate_command(cmd)[0]
    (check,) = checks_run(_command_result(cmd, "3 passed"), {"check": "final"})
    assert check["kind"] == "test" and check["observations"] == ["functional"]


@pytest.mark.parametrize(
    "prefix",
    [
        "env -u PATH",
        "env --unset=PYTEST_ADDOPTS",
        "env -i PYTHONPATH=other",
        "/usr/bin/env -u HOME MAKEFLAGS=-n",
        "env -C other",
        "env --chdir=other",
        "env -S",
        "env --split-string=x",
        "env -i env NODE_OPTIONS=x",
        "env -u",
    ],
)
def test_unsafe_or_ambiguous_env_scopes_do_not_earn_credit(prefix):
    assert not chat_review_loop.is_check(prefix + " pytest")


@pytest.mark.parametrize(
    "assignment",
    [
        r"PASSWORD=firstpart\ secondpart",
        r'API_KEY="firstpart\" secondpart"',
        "X='firstpart secondpart'",
        "token='abc'",
        "A=firstpart\\ secondpart",
    ],
)
@pytest.mark.parametrize("prefix", ["env ", "env COMPOSE_PROJECT_NAME=long-taskboard-project-123 "])
def test_assignment_fragments_never_enter_reports(assignment, prefix):
    from polyglot_ai.core.review.loop import LoopConfig, report, checks_text

    state = LoopState(LoopConfig(), "task", last_tree="final")
    cmd = prefix + assignment + " pytest -k 'a b'"
    state.checks = checks_run(_command_result(cmd, "1 passed"), {"check": "final"})
    (check,) = state.checks
    assert check["command"].endswith("pytest -k 'a b'")
    saved = state.to_json() + report(state, {}) + checks_text(state)
    assert all(part not in saved for part in ("firstpart", "secondpart", "'abc'"))
    different = checks_run(
        _command_result(prefix + "PASSWORD=other pytest -k 'a b'", "1 passed"), {"check": "final"}
    )
    assert different[0]["identity"] != check["identity"]


@pytest.mark.asyncio
@pytest.mark.parametrize("edited", [False, True])
async def test_reopen_legacy_env_pause_rechecks_snapshot_without_waiver(
    qtbot, project, tmp_path, monkeypatch, edited
):
    from polyglot_ai.core.database import Database

    blocked = _E2E + "exec -T backend python manage.py test"
    allowed = _E2E + "run --rm --build -T backend python manage.py test"
    db = Database(tmp_path / "legacy.db")
    await db.init()
    try:
        panel, builder, reviewer = _checks_panel(
            qtbot,
            project,
            monkeypatch,
            [
                _run_command(2, blocked),
                _run_command(3, allowed),
                _say("Done."),
                _say("No further checks."),
            ],
            [_verdict("approve")],
            lambda cmd: str(_BLOCKED) if cmd == blocked else "Ran 7 tests\nOK",
        )
        panel._db = db
        monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
        state = await _run(panel)
        assert state.paused_for_checks
        conv = panel._current_conversation
        raw = json.loads(state.to_json())
        for c in raw["checks"]:
            c.pop("sandbox_blocked")
        raw["checks"][0]["command"] = "env … docker compose exec -T backend python manage.py test"
        await db.set_review_loop(conv.id, json.dumps(raw))
        other = _panel(qtbot, project, builder, reviewer)
        other._db = db
        await other._load_conversation(conv.id)
        restored = other._saved_loop
        assert "approved the saved version" in "\n".join(_texts(other))
        assert "not approved yet" not in "\n".join(_texts(other))
        assert restored.checks_ok() and not restored.converged
        assert len(restored.checks) == 1 and not restored.waived
        assert "Approve anyway" not in _buttons(other)
        if edited:
            (project / "src/upload.py").write_text("new work\n")
        _buttons(other)["Confirm reviewed files"].click()
        await asyncio.wait_for(other._workflow_task, timeout=20)
        saved = LoopState.from_json(await db.get_review_loop(conv.id))
        assert saved.stop == (Stop.CHANGED if edited else Stop.APPROVED)
        assert not saved.waived and len(reviewer.requests) == 1
        if edited:
            assert "approved it after" not in "\n".join(_texts(other))
    finally:
        await db.close()


@pytest.mark.parametrize(
    "mismatch", ["identity", "diagnostic", "new", "tree", "no_call", "ordinary"]
)
def test_legacy_repair_requires_corroborating_evidence(mismatch):
    from polyglot_ai.core.review.loop import LoopConfig, RoundRecord

    cmd = "pytest" if mismatch == "ordinary" else _E2E + "exec backend pytest"
    messages = _command_result(cmd, str(_BLOCKED))
    (failed,) = checks_run(messages, {"check": "final"})
    if mismatch != "new":
        failed.pop("sandbox_blocked")
    if mismatch == "identity":
        failed["identity"] = "0" * 64
    if mismatch == "diagnostic":
        failed["output"] = "Command blocked: API rejected operation [exit code: 1]"
    if mismatch == "tree":
        failed["tree"] = "other"
    (later,) = checks_run(_command_result("pytest tests/ui", "4 passed"), {"check": "final"})
    state = LoopState(
        LoopConfig(),
        "task",
        round=1,
        rounds=[RoundRecord(1, "approve", 0, 0, 0)],
        last_tree="final",
        pause_tree="final",
        waiting_for_user=True,
        fix_reason="checks",
        checks=[failed, later],
    )
    state.finish(Stop.NEEDS_YOU, checks_pause=True)
    assert state.paused_for_checks
    chat_review_loop._recover_legacy_checks(state, [] if mismatch == "no_call" else messages)
    assert state.paused_for_checks and not state.checks_ok() and len(state.checks) == 2


@pytest.mark.parametrize("command", ["PATH=/tmp/env pytest", "./env pytest", "/tmp/env pytest"])
def test_assignment_or_project_executable_is_not_a_system_env_wrapper(command):
    assert not chat_review_loop.is_check(command)


def test_legacy_output_only_runner_flag_cannot_erase_a_test():
    from polyglot_ai.core.review.loop import LoopConfig

    (first,) = checks_run(
        _command_result("pytest tests/backend", str(_BLOCKED)), {"check": "final"}
    )
    first.pop("sandbox_blocked")
    first["runner_missing"] = True
    state = LoopState(LoopConfig(), "task", last_tree="final", checks=[first])
    restored = LoopState.from_json(state.to_json())
    other = checks_run(_command_result("pytest tests/ui", "1 passed"), {"check": "final"})
    restored.checks = chat_review_loop.combine_checks([*restored.checks, *other])
    assert not restored.checks_ok() and len(restored.checks) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("fails_first", [False, True])
async def test_a_real_refusal_reaches_the_loop(qtbot, project, monkeypatch, fails_first):
    """Through the real tools and sandbox: a stand-in terminal hid a lost marker."""
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    # Python writes these when it runs the tests; unignored, they are edits to review.
    (project / ".gitignore").write_text("__pycache__/\n")
    (project / "test_ok.py").write_text("def test_ok(): assert True\n")
    (project / "test_bad.py").write_text("def test_bad(): assert False\n")
    first = "pytest -p no:cacheprovider test_bad.py" if fails_first else "pytest -rf test_ok.py"
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "q\n"),
            _run_command(2, first),
            _say("Done."),
            _run_command(3, "pytest -p no:cacheprovider test_ok.py"),
            _say("Passes."),
        ],
    )
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer, require_checks=True)
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel)
    assert state.stop == (Stop.NEEDS_YOU if fails_first else Stop.APPROVED), state.stop_detail


def _sends(panel_of, text, then):
    async def step():
        panel_of[0]._input.setPlainText(text)
        panel_of[0]._on_send()
        return then

    return step


@pytest.mark.asyncio
@pytest.mark.parametrize("while_finishing", [False, True])
async def test_a_follow_up_reaches_the_builder_and_the_reviewer(qtbot, project, while_finishing):
    ref = []
    text = "Also handle zero"
    write = _write(1, "src/upload.py", "x = 1\n")
    done = _say("Done.\nSTATUS: completed")
    if while_finishing:
        script = [write, _sends(ref, text, done), done]
    else:
        # The queued instruction supersedes the first proposed write.
        revised = _write(2, "src/upload.py", "x = 0\n")
        script = [_sends(ref, text, write), revised, done]
    builder = _Model("claude_oauth", script)
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(
                "approve",
                requirements=[
                    dict(text="Add a retry limit", status="met", note="src/upload.py:1"),
                    dict(text="Also handle zero", status="met", note="src/upload.py:1"),
                ],
            )
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)
    ref.append(panel)
    state = await _run(panel)

    assert state.stop == Stop.APPROVED, state.stop_detail
    assert state.answers == [text]
    if not while_finishing:
        assert builder.requests[1]["messages"][-1]["content"] == text
        assert (project / "src/upload.py").read_text() == "x = 0\n"
    assert any(m.get("content") == text for m in builder.requests[-1]["messages"])
    assert text in str(reviewer.requests[0]["messages"])
    assert not panel._message_queue.items and panel._input.toPlainText() == ""


@pytest.mark.asyncio
async def test_a_follow_up_during_the_review_is_read_before_the_fix_begins(qtbot, project):
    ref = []
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "x = 1\n"),
            _say("Done."),
            _say("Done."),
            _write(2, "src/upload.py", "x = 2\n"),
            _say("F1: fixed - limit\nSTATUS: completed"),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _sends(ref, "Also handle zero", _verdict(findings=[FINDING])),
            _verdict(
                "approve",
                requirements=[
                    dict(text="Add a retry limit", status="met", note="src/upload.py:1"),
                    dict(text="Also handle zero", status="met", note="src/upload.py:1"),
                ],
                previous=[{"id": "F1", "status": "fixed"}],
            ),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)
    ref.append(panel)
    state = await _run(panel)
    assert state.stop == Stop.APPROVED, state.stop_detail
    assert state.answers == ["Also handle zero"]
    assert "Also handle zero" in str(reviewer.requests[-1]["messages"])
    # With the findings, before the builder has changed anything.
    fix = next(r["messages"] for r in builder.requests if "F1" in str(r["messages"]))
    assert fix[-1]["content"] == "Also handle zero"
    assert not any("x = 2" in str(m) for m in fix)


@pytest.mark.asyncio
async def test_a_follow_up_the_loop_never_read_comes_back(qtbot, project):
    ref = []
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "x = 1\n"), _say("Done.")])
    reviewer = _Model("openai_oauth", [_sends(ref, "What next?", _verdict("approve"))])
    panel = _panel(qtbot, project, builder, reviewer)
    ref.append(panel)
    state = await _run(panel)
    assert state.stop == Stop.APPROVED and state.answers == []
    assert panel._input.toPlainText() == "What next?"
    assert not panel._message_queue.items


@pytest.mark.asyncio
async def test_a_follow_up_after_approval_is_not_added_to_what_was_reviewed(qtbot, project):
    """While the commit message is drafted, the request is closed: it was approved."""
    ref = []
    builder = _Model(
        "claude_oauth",
        [_write(1, "src/upload.py", "x = 1\n"), _say("STATUS: completed")],
    )
    builder.script.append(_sends(ref, "And now?", _say("Subject: x")))
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", [_verdict("approve")]))
    ref.append(panel)
    state = await _run(panel)
    assert state.stop == Stop.APPROVED and state.answers == []
    assert panel._input.toPlainText() == "And now?"


@pytest.mark.asyncio
async def test_follow_up_for_another_model_stays_out_of_the_fix(qtbot, project, tmp_path):
    attachment = tmp_path / "private.txt"
    attachment.write_text("private attachment payload")

    async def switch_and_queue():
        assert panel._model_picker.select(START, by_user=True)
        panel._attachments.add_from_path(str(attachment))
        panel._input.setPlainText("Only for the newly selected model")
        panel._on_send()
        return _verdict(findings=[FINDING])

    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "x = 1\n"),
            _say("STATUS: completed"),
            _write(2, "src/upload.py", "x = 2\n"),
            _say("F1: fixed - limit\nSTATUS: completed"),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [switch_and_queue, _verdict("approve", previous=[{"id": "F1", "status": "fixed"}])],
    )
    panel = _panel(qtbot, project, builder, reviewer)
    state = await _run(panel)

    assert state.stop == Stop.APPROVED, state.stop_detail
    assert state.answers == []
    assert panel._input.toPlainText() == "Only for the newly selected model"
    assert [item["filename"] for item in panel._attachments.pending] == ["private.txt"]
    for request in builder.requests + reviewer.requests:
        assert "Only for the newly selected model" not in str(request)
        assert "private attachment payload" not in str(request)


@pytest.mark.asyncio
@pytest.mark.parametrize("follow_up", [True, False])
async def test_builder_is_pinned_on_every_continuation(qtbot, project, follow_up):
    async def switch_before_continuing():
        if follow_up:
            panel._input.setPlainText("Also handle zero")
            panel._on_send()
        assert panel._model_picker.select(START, by_user=True)
        return _say("STATUS: completed" if follow_up else "STATUS: partial")

    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "x = 1\n"),
            switch_before_continuing,
            _say("STATUS: completed"),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(
                "approve",
                requirements=[
                    dict(text="Add a retry limit", status="met", note="src/upload.py:1"),
                    dict(text="Also handle zero", status="met", note="src/upload.py:1"),
                ]
                if follow_up
                else [],
            )
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)
    state = await _run(panel)

    assert state.stop == Stop.APPROVED, state.stop_detail
    assert len(builder.requests) >= 3 and len(reviewer.requests) == 1
    if follow_up:
        assert builder.requests[2]["messages"][-1]["content"] == "Also handle zero"


@pytest.mark.asyncio
async def test_invalidated_pass_requires_real_rerun_and_second_review(qtbot, project, monkeypatch):
    from polyglot_ai.core.review import loop_verification as v

    command = "python scripts/smoke_test.py"
    finding = dict(
        FINDING,
        severity="low",
        evidence_impact="invalidated",
        affected_checks=["C2"],
        evidence_reason="The task list never loaded",
    )
    panel, builder, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _run_command(2, "pytest"),
            _run_command(3, command),
            _say("STATUS: completed"),
            _write(4, "src/upload.py", "fixed\n"),
            _run_command(5, "pytest"),
            _run_command(6, command),
            _say("F1: fixed - wait for load\nSTATUS: completed"),
        ],
        [
            _verdict("approve", findings=[finding]),
            _say(
                json.dumps(
                    dict(
                        verdict="approve",
                        summary="Verified",
                        findings=[],
                        previous=[dict(id="F1", status="fixed")],
                        requirements=[dict(text="Limit retries", status="met", note="C2 passed")],
                    )
                )
            ),
        ],
        lambda cmd: "4 passed" if cmd == "pytest" else "PASS runtime\nPASS functional",
        require_functional=True,
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel)
    assert state.stop == Stop.APPROVED, state.stop_detail
    assert len(reviewer.requests) == 2 and state.ledger["F1"].status == "fixed"
    assert any(
        "Rerun after fixing verification" in str(req["messages"]) for req in builder.requests
    )
    assert not v.invalidated(state) and v.level(state) == 5
    assert state.checks[-1]["check_id"] == 2


def test_invalidated_check_cannot_be_replaced_by_lint_or_missing_assertions():
    from polyglot_ai.ui.panels.chat_review_loop import combine_checks, settle_checks

    command = "python scripts/smoke_test.py --persistence"
    old = _coverage_check(command, "PASS functional\nPASS persistence", tree="old")
    old.update(invalidated=True, passed=False)
    other = _coverage_check("ruff check .")
    partial = _coverage_check(command, "PASS functional")
    fresh = _coverage_check(command, "PASS functional\nPASS persistence")
    assert combine_checks([old, other])[0]["invalidated"]
    assert combine_checks([old, partial])[0]["invalidated"]
    restored = combine_checks([old, fresh])
    assert restored[0]["passed"] and not restored[0].get("invalidated")
    assert settle_checks(restored, "edited")[0]["invalidated"]


@pytest.mark.asyncio
async def test_invalidated_check_not_cleared_by_reviewer_alone(qtbot, project, monkeypatch):
    finding = dict(
        FINDING,
        severity="low",
        evidence_impact="invalidated",
        affected_checks=["C1"],
        evidence_reason="No workflow assertion",
    )
    panel, _, _ = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _run_command(2, "python scripts/smoke_test.py"),
            _say("STATUS: completed"),
            _write(3, "src/upload.py", "new\n"),
            _say("F1: fixed - repaired\nSTATUS: completed"),
            _run_command(4, "ruff check ."),
            _say("STATUS: completed"),
        ],
        [
            _verdict("approve", findings=[finding]),
            _verdict("approve", previous=[dict(id="F1", status="fixed")]),
        ],
        lambda cmd: "PASS functional" if "smoke" in cmd else "OK",
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel)
    assert state.stop == Stop.NEEDS_YOU and not state.approved
    assert "Invalidated evidence" in state.stop_detail
    assert "Approve anyway" not in _buttons(panel)
    assert LoopState.from_json(state.to_json()).needs_checks()


def test_invalidated_test_needs_a_new_positive_count():
    from polyglot_ai.ui.panels.chat_review_loop import combine_checks

    old = _coverage_check("pytest", "8 passed")
    old.update(invalidated=True, passed=False, require_count=True)
    quiet = _coverage_check("pytest", "ok")
    positive = _coverage_check("pytest", "7 passed")
    assert combine_checks([old, quiet])[0]["invalidated"]
    assert combine_checks([old, quiet, positive])[0]["passed"]


def _broken_smoke_loop(qtbot, project, monkeypatch, second, output, *, first=None, fixed="fixed"):
    """C1 was a false pass; ``second`` is what the builder runs after its fix."""
    finding = dict(
        FINDING,
        severity="low",
        evidence_impact="invalidated",
        affected_checks=["C1"],
        evidence_reason="It never restarted the tested service",
    )
    first = first or ("python scripts/smoke_test.py", "PASS functional")
    ran = []

    def shell(command):
        ran.append(command)
        return first[1] if len(ran) == 1 else output

    panel, builder, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _run_command(2, first[0]),
            _say("STATUS: completed"),
            _write(3, "src/upload.py", "new\n"),
            _run_command(4, second),
            _say("F1: fixed - repaired\nSTATUS: completed"),
            _run_command(5, second),
            _say("STATUS: completed"),
        ],
        [
            _verdict("approve", findings=[finding]),
            _verdict("approve", previous=[dict(id="F1", status=fixed)]),
        ],
        shell,
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    return panel, builder, reviewer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second", "output"),
    [
        (None, "python scripts/smoke_v2.py", "PASS functional"),
        (("pytest tests/test_old.py", "3 passed"), "pytest tests/test_new.py", "4 passed"),
    ],
    ids=["smoke test", "plain tests"],
)
async def test_a_renamed_check_takes_the_place_of_the_invalidated_one(
    qtbot, project, monkeypatch, first, second, output
):
    panel, builder, reviewer = _broken_smoke_loop(
        qtbot, project, monkeypatch, second, output, first=first
    )
    state = await _run(panel)
    assert state.stop == Stop.APPROVED, state.stop_detail
    assert [c["command"] for c in state.checks] == [second]
    assert "renamed or replaced" in str(builder.requests[-1]["messages"])
    assert "take the place of an invalidated check" in str(reviewer.requests[-1]["messages"])
    assert LoopState.from_json(state.to_json()).checks == state.checks
    # Held to the old one's rule: an edit after it means running it again.
    from polyglot_ai.ui.panels.chat_review_loop import settle_checks

    assert settle_checks(state.checks, "edited")[0]["invalidated"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("second", "output"),
    [
        ("python scripts/smoke_v2.py", "all good"),
        ("python scripts/smoke_v2.py", "PASS runtime"),
        ("ruff check .", "ok"),
    ],
)
async def test_a_new_command_that_proves_less_replaces_nothing(
    qtbot, project, monkeypatch, second, output
):
    panel, _, _ = _broken_smoke_loop(qtbot, project, monkeypatch, second, output)
    state = await _run(panel)
    assert state.stop == Stop.NEEDS_YOU and not state.approved
    assert "a new one that proves the same steps" in state.stop_detail


@pytest.mark.asyncio
async def test_a_rerun_without_its_pass_line_says_which_is_missing(qtbot, project, monkeypatch):
    panel, builder, _ = _broken_smoke_loop(
        qtbot, project, monkeypatch, "python scripts/smoke_test.py", "all good"
    )
    state = await _run(panel)
    assert state.stop == Stop.NEEDS_YOU
    assert "the last run passed but didn't show PASS functional" in state.stop_detail
    assert "didn't show PASS functional" in str(builder.requests[-1]["messages"])
    assert LoopState.from_json(state.to_json()).checks == state.checks


def test_what_may_replace_an_invalidated_check():
    from polyglot_ai.core.review import loop_verification as v
    from polyglot_ai.core.review.loop import Finding, LoopConfig

    def state(
        status="fixed", *, output="PASS functional", new_id=3, known=2, old="PASS functional"
    ):
        s = LoopState(LoopConfig(), "task", last_tree="new")
        broken = _coverage_check(
            "python scripts/smoke_test.py" if old.startswith("PASS") else "pytest a.py", old
        )
        broken.update(check_id=1, invalidated=True, passed=False, known_checks=known)
        new = _coverage_check(
            "python scripts/smoke_v2.py" if old.startswith("PASS") else "pytest b.py", output
        )
        new["check_id"] = new_id
        s.checks = [broken, new]
        s.ledger["F1"] = Finding("F1", "low", "a", 1, "t", status=status)
        s.ledger["F1"].evidence_impact, s.ledger["F1"].evidence_checks = "invalidated", "C1"
        return s

    def replaced(s, **kw):
        v.replace_invalidated(s, **kw)
        return not v.invalidated(s)

    assert replaced(state())
    assert not replaced(state("open"))  # the builder's word is not enough
    assert not replaced(state(new_id=2))  # it was there all along
    # No recorded steps to compare: only a review that saw it will do.
    assert not replaced(state(old="3 passed", output="4 passed"))
    assert replaced(state(old="3 passed", output="4 passed"), reviewed=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["needs_input — three or five", "blocked — no database"])
async def test_the_builders_own_check_cannot_answer_for_the_user(qtbot, project, status):
    builder = _Model(
        "claude_oauth",
        [_write(1, "src/upload.py", "x\n"), _say(f"STATUS: {status}"), _say("STATUS: completed")],
    )
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    panel._settings_for_test["ai.completion_check"] = True

    state = await _run(panel)

    assert state.stop == Stop.NEEDS_YOU and state.waiting_for_user
    assert reviewer.requests == [] and len(builder.requests) == 2


@pytest.mark.asyncio
async def test_a_queued_message_is_read_before_the_builder_is_sent_back(qtbot, project):
    from polyglot_ai.ui.panels.chat_queue import QueuedMessage

    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "x\n"),
            _say("STATUS: partial — the second file"),
            _say("Left it alone.\nSTATUS: completed"),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(
                "approve",
                requirements=[
                    dict(text="Add a retry limit", status="met", note="src/upload.py:1"),
                    dict(text="Do not edit second.py", status="met", note="src/upload.py:1"),
                ],
            )
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)
    panel._settings_for_test["ai.completion_check"] = True
    stream = builder.stream_chat

    async def stream_chat(**kw):
        async for chunk in stream(**kw):
            if len(builder.requests) == 2 and not panel._message_queue.items:
                panel._message_queue.add(
                    QueuedMessage(
                        "Do not edit second.py",
                        "Do not edit second.py",
                        panel._current_conversation,
                        model=panel._review_loop.state.builder_id,
                    )
                )
            yield chunk

    builder.stream_chat = stream_chat
    state = await _run(panel)

    assert "Do not edit second.py" in str(builder.requests[2]["messages"][-1])
    assert state.answers == ["Do not edit second.py"]
    assert "Do not edit second.py" in str(reviewer.requests[0]["messages"])


@pytest.mark.asyncio
@pytest.mark.parametrize("repeats,blocked", [(3, False), (4, False), (3, True)])
async def test_reminder_cannot_turn_a_failed_check_into_approval(
    qtbot, project, monkeypatch, repeats, blocked
):
    from polyglot_ai.core.ai.tool_results import ToolFailure

    output = _BLOCKED if blocked else ToolFailure("1 failed, 3 passed\n[exit code: 1]", 1)
    panel, builder, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            *[_run_command(i + 2, "pytest") for i in range(repeats)],
            _say("STATUS: completed"),
            _say("STATUS: completed"),
        ],
        [_verdict("approve")],
        lambda command: output,
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel)

    assert reviewer.requests and state.stop == Stop.NEEDS_YOU
    assert not state.checks_ok()
    (check,) = state.checks
    assert not check["passed"] and check["exit"] == 1
    assert check["sandbox_blocked"] is blocked
    assert "Polyglot AI:" not in check["output"]
    assert "Try a different approach" in str(builder.requests[repeats + 1]["messages"])


def test_activity_and_checks_agree_with_execution_status():
    from polyglot_ai.core.ai.tool_results import DeferredTool, ToolContent, ToolFailure
    from polyglot_ai.ui.panels.chat_panel import format_tool_activity

    for output, passed, code in (
        (ToolContent("Error handling tests\n3 passed"), True, 0),
        (ToolContent("example [exit code: 1]"), True, 0),
        (ToolFailure("3 tests ran", 2), False, 2),
        ("1 failed, 3 passed\n[exit code: 1]", False, 1),
        (_BLOCKED, False, 1),
    ):
        (check,) = checks_run(_command_result("pytest", output))
        assert check["passed"] is passed and check["exit"] == code
        html, failed = format_tool_activity("Ran command", "{}", output)
        assert failed is not passed and html.startswith("✓" if passed else "✗")
    assert not checks_run(_command_result("pytest", DeferredTool()))


@pytest.mark.asyncio
async def test_new_instruction_during_completion_defers_write(qtbot, project):
    from polyglot_ai.ui.panels import chat_queue

    async def during_completion():
        chat_queue.queue_message(panel, "Do not edit second.py")
        return _write(2, "second.py", "unwanted\n")

    builder = _edited(_say("Done."), during_completion, _say("Understood.\nSTATUS: completed"))
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", [_verdict("approve")]))
    panel._settings_for_test["ai.completion_check"] = True
    state = await _run(panel)
    assert not (project / "second.py").exists()
    assert state.answers == ["Do not edit second.py"]
    followup = builder.requests[3]["messages"]
    assert followup[-1]["content"] == state.answers[0]
    assert followup[-3]["role"] == "tool" and "Deferred" in followup[-3]["content"]


@pytest.mark.asyncio
async def test_an_audit_counts_a_file_whose_text_starts_like_an_error(qtbot, project):
    (project / "src" / "upload.py").write_text("Error: = 'how it starts'\n", encoding="utf-8")
    reviewer = _Model("openai_oauth", [_audit_read(), _verdict(findings=[FINDING])])
    panel = _panel(qtbot, project, _Model("claude_oauth", []), reviewer)
    state = await _audit(panel)
    assert state.stop == Stop.AUDIT, state.stop_detail


@pytest.mark.parametrize("width", [900, 420])
def test_action_buttons_line_up_with_the_text_and_never_run_off(qtbot, width):
    from PyQt6.QtCore import QPoint
    from PyQt6.QtWidgets import QTextBrowser

    panel = ChatPanel()
    qtbot.addWidget(panel)
    panel.resize(width, 600)
    panel._welcome.hide()
    panel._add_system_message("**Approved**")
    side = ["Copy report", "View changes", "Run verification", "Fix remaining findings"]
    for labels in (side, ["Commit and push", "Commit", "New branch and PR"]):
        chat_review_loop._add_actions(panel, [(label, lambda: None) for label in labels])
    panel.show()
    area = panel._message_widget
    buttons = panel.findChildren(QPushButton, "reviewLoopAction")
    qtbot.waitUntil(lambda: buttons[-1].mapTo(area, QPoint()).y() > 0 and buttons[-1].width() > 20)

    def left(widget):
        return widget.mapTo(area, QPoint()).x()

    text = panel.findChild(ChatMessage).findChild(QTextBrowser)
    # The browser keeps a margin of its own around the words.
    words = left(text) + int(text.document().documentMargin())
    assert left(buttons[0]) == left(buttons[4]) == words
    assert len({b.height() for b in buttons}) == 1
    assert all(left(b) + b.width() <= area.width() for b in buttons)
    # One filled button, and it is the next step.
    filled = [b.text() for b in buttons if "background-color: transparent" not in b.styleSheet()]
    assert filled == ["Commit and push"]


@pytest.mark.asyncio
async def test_copy_disagreement_and_send_latest_reason_after_user_ruling(qtbot, project, tmp_path):
    from PyQt6.QtWidgets import QApplication

    from polyglot_ai.ui.panels.chat_markdown import ChatMarkdown

    body = "The code turns `a  b` into `a b` and 'x  y' into 'x y'."
    note = "The worker bypasses the caller. Reproduce with a background upload."
    note += "\n```sh\n  echo 'x  y'\n```\n~~~"
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = forever\n"),
            _say("Done."),
            _say("F1: disputed — the caller limits it"),
            _write(2, "src/upload.py", "retries = 3\n"),
            _say("F1: fixed — capped worker retries"),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(findings=[dict(FINDING, body=body)]),
            _verdict(previous=[{"id": "F1", "status": "open", "note": note}]),
            _verdict("approve", previous=[{"id": "F1", "status": "fixed"}]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=5)
    state = await _run(panel)
    assert state.stop == Stop.DISAGREEMENT
    assert "\n".join(_texts(panel)).count(note) == 1
    _buttons(panel)["Copy report"].click()
    copied = QApplication.clipboard().text()
    assert body in copied
    message = next(m for m in panel.findChildren(ChatMessage) if "Original problem:" in m.content)
    assert (
        "The code turns a  b into a b and 'x  y' into 'x y'."
        in message._content_label.toPlainText()
    )
    assert "Builder: the caller limits it" in copied and note in copied
    renderer = ChatMarkdown(tmp_path)
    renderer.actions = True
    renderer.render(copied)
    assert any(note in code for _, _, _, code in renderer.snippets.values())
    assert all(action not in ("Run", "Apply") for action, *_ in renderer.snippets.values())
    _buttons(panel)["Reviewer is right"].click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    assert json.dumps(note, ensure_ascii=False) in builder.requests[3]["messages"][-1]["content"]
    assert state.stop == Stop.APPROVED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value, stop",
    [
        ("change-me", Stop.APPROVED),
        ("unique-unknown-pass", Stop.SECURITY),
        ("sk-abc123DEF456ghi789JKL012mno345PQR", Stop.SECURITY),
    ],
)
@pytest.mark.parametrize("parent", ["", ".devcontainer", ".docker", ".github"])
async def test_template_values_never_reach_reviewer_or_report(qtbot, project, value, stop, parent):
    (project / parent).mkdir(exist_ok=True)
    (project / parent / ".env.example").write_text(
        f"POSTGRES_PASSWORD={value}\nFRONTEND_PORT=3002\n"
    )
    builder = _Model("claude_oauth", [_say("Ready for review.")])
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer, from_commit=True)
    state = await _run(panel, "Verify merge readiness")
    assert state.stop == stop
    sent = reviewer.requests[0]["messages"][0]["content"]
    assert "Local template validation" in sent
    assert value not in sent + state.to_json() + "\n".join(_texts(panel))
    if stop == Stop.SECURITY:
        shown = "\n".join(_texts(panel))
        assert "Merge readiness · Blocked" in shown and "Independent review · Approved" in shown
        assert state.can_accept_risk
        (finding,) = state.blocking()
        assert finding.severity == ("critical" if value.startswith("sk-") else "high")
        assert "POSTGRES_PASSWORD" in finding.body or value.startswith("sk-")


@pytest.mark.asyncio
async def test_local_hosts_in_a_template_dont_hold_up_approval(qtbot, project):
    (project / ".env.example").write_text("DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1\nTHEME=dark\n")
    builder = _Model("claude_oauth", [_say("Ready for review.")])
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer, from_commit=True)
    state = await _run(panel, "Verify merge readiness")
    shown = "\n".join(_texts(panel))
    assert state.stop == Stop.APPROVED and "Not recognised: THEME." in shown
    assert "Merge readiness · Manual review needed" in shown and "dark" not in shown


@pytest.mark.asyncio
@pytest.mark.parametrize("recognised", [True, False])
async def test_resuming_rechecks_the_template_without_the_builder(
    qtbot, project, monkeypatch, recognised
):
    """Also when a later version of the app knows a setting that this one didn't."""
    from polyglot_ai.core.review import env_template

    row = "ALLOWED_HOSTS=localhost,127.0.0.1" if recognised else "API_KEY=who-knows"
    (project / ".env.example").write_text(row + "\n")
    builder = _Model("claude_oauth", [_say("Ready for review.")])
    reviewer = _Model("openai_oauth", [_verdict("approve")] * (1 + recognised))
    panel = _panel(qtbot, project, builder, reviewer, from_commit=True, max_rounds=1)
    before = "Local template validation needs inspection (suspected credentials 0, unknown 1)."
    with monkeypatch.context() as patch:
        if recognised:
            patch.setattr(env_template, "validate", lambda data: before)
        state = await _run(panel, "Verify merge readiness")
    assert state.stop == Stop.SECURITY
    state = panel._saved_loop = LoopState.from_json(state.to_json())
    chat_review_loop._show_end(panel, state)
    text = chat_review_loop.report(state, {})
    assert "environment template needs local inspection" in text
    assert "Recheck templates" in text and ".env.example" in text
    assert "Send to the builder" not in _buttons(panel)
    _buttons(panel)["Recheck templates"].click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    assert state.stop == (Stop.APPROVED if recognised else Stop.SECURITY)
    # The reviewer only because the app's result reads differently now.
    assert len(reviewer.requests) == 1 + recognised
    # The builder only writes the commit message, once it is approved.
    later = [str(q["messages"][-1]) for q in builder.requests[1:]]
    assert len(later) == recognised and all("Draft the commit message" in m for m in later)
    assert state.can_accept_risk != recognised


@pytest.mark.asyncio
async def test_a_corrected_template_lets_the_loop_finish(qtbot, project):
    template = project / ".env.example"
    template.write_text("API_KEY=who-knows\n")
    builder = _Model("claude_oauth", [_say("Ready for review."), _say("Ready.")])
    reviewer = _Model("openai_oauth", [_verdict("approve"), _verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer, from_commit=True, max_rounds=4)
    state = await _run(panel, "Verify merge readiness")
    assert state.stop == Stop.SECURITY
    template.write_text("API_KEY=changeme\n")
    assert chat_review_loop.resume_loop(panel, state)
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    assert state.stop == Stop.APPROVED, state.stop_detail
    assert [f.status for f in state.ledger.values()] == ["fixed"]


def test_failed_smoke_retry_keeps_history_without_reusing_failed_output():
    from polyglot_ai.core.review.loop import report

    state = LoopState(config=chat_review_loop.LoopConfig(), task="Verify merge readiness", round=1)
    state.waiting_for_user = True
    state.requirements = [{"text": "Ready?", "status": "unverified", "note": "Smoke failed"}]
    command = "python3 scripts/smoke_test.py"
    state.checks = chat_review_loop.combine_checks(
        [
            {
                "command": command,
                "passed": False,
                "output": "private earlier output",
                "check_id": 1,
            },
            {"command": command, "passed": True, "check_id": 1},
        ]
    )
    state.finish(Stop.NEEDS_YOU)
    text = report(LoopState.from_json(state.to_json()), {})
    assert "C1 " + command + " → failed → passed" in text
    assert text.count("Smoke failed") == 1
    assert "Earlier reviewer assessment" in text and "Merge readiness · Blocked" in text
    assert "private earlier output" not in text


@pytest.mark.asyncio
async def test_recheck_smoke_without_an_edit_before_template_question(qtbot, project, monkeypatch):
    command = "python3 scripts/smoke_test.py"
    outputs = iter(["failed assertion\n[exit code: 1]", "PASS runtime\nPASS functional"])
    # The reviewer can cite the consuming code, never the private template.
    (project / "settings.py").write_text('load_settings(".env.example")\n')
    template = dict(
        FINDING,
        file="settings.py",
        title="Inspect template",
        category="security",
        evidence='load_settings(".env.example")',
    )
    smoke = dict(FINDING, file="scripts/smoke_test.py", title="Smoke failed")
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _run_command(2, command),
            _say("Ready for review."),
            _run_command(3, command),
            _say(
                "F1: not fixed — inspect locally.\nF2: fixed — retry passed.\nSTATUS: needs_input"
            ),
        ],
        [
            _verdict(findings=[template, smoke]),
            _verdict(previous=[{"id": "F2", "status": "fixed"}]),
        ],
        lambda cmd: next(outputs),
        security="auto",
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel)
    assert state.stop == Stop.NEEDS_YOU and state.round == 2
    assert state.ledger["F2"].status == "fixed" and state.ledger["F1"].status == "open"
    assert "Earlier attempts, oldest first: failed" in str(reviewer.requests[-1]["messages"])
    text = chat_review_loop.report(state, {})
    assert "Level 4" in text and "Merge readiness · Blocked" in text
    assert "Security verification · Needs attention" in text
    assert "failed → passed" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("builder_right", [False, True])
async def test_mixed_disagreement_and_answer_survive_reload_at_cap(
    qtbot, project, monkeypatch, builder_right
):
    rows = [
        dict(FINDING, title=title, line=i) for i, title in enumerate(["one", "two", "three"], 1)
    ]
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = forever\n"),
            _say("Done."),
            _write(2, "src/upload.py", "retries = 5\n"),
            _say(
                "F1: fixed — capped\nF2: not fixed — need input\nF3: disputed — caller limits it\nSTATUS: blocked"
            ),
            _write(3, "src/upload.py", "retries = 3\n"),
            _say("F2: fixed — adjusted\nF3: fixed — capped"),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(findings=rows),
            _verdict(
                previous=[
                    dict(id="F1", status="fixed"),
                    dict(id="F2", status="open"),
                    dict(id="F3", status="open", note="still broken in worker"),
                ]
            ),
            _verdict(
                "approve", previous=[dict(id="F2", status="fixed"), dict(id="F3", status="fixed")]
            ),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=2)
    state = await _run(panel)
    assert state.stop == Stop.DISAGREEMENT and state.disputed_id == "F3"
    assert state.ledger["F1"].status == "fixed" and state.deferred_blockers
    state = panel._saved_loop = LoopState.from_json(state.to_json())
    assert chat_review_loop.resume_loop(panel, state, ruling=builder_right)
    await panel._workflow_task
    assert state.stop == Stop.NEEDS_YOU and state.waiting_for_user
    assert "F2" in state.stop_detail and "one more review round" in state.stop_detail
    assert len(builder.requests) == 4
    monkeypatch.setattr(chat_review_loop, "_confirm_extra_round", lambda *_: False)
    assert not chat_review_loop.resume_loop(panel, state, answer="Try three retries")
    assert not state.answers and state.config.max_rounds == 2
    monkeypatch.setattr(chat_review_loop, "_confirm_extra_round", lambda *_: True)
    assert chat_review_loop.resume_loop(panel, state, answer="Try three retries")
    await panel._workflow_task
    assert state.stop == Stop.APPROVED and state.round == state.config.max_rounds == 3
    messages = str(builder.requests[4]["messages"])
    assert "Try three retries" in messages
    assert ("sided with the builder" if builder_right else "sided with the reviewer") in messages
    assert ("still broken in worker" in messages) == (not builder_right)
    assert not state.deferred_blockers


def test_mixed_review_never_offers_an_eleventh_round():
    state = LoopState(config=chat_review_loop.LoopConfig(max_rounds=10), task="Review", round=10)
    state.deferred_blockers = ["F2: needs input"]
    chat_review_loop._pause_for_blockers(state)
    assert state.stop == Stop.ROUND_CAP and not state.waiting_for_user


@pytest.mark.asyncio
async def test_revert_to_baseline_preserves_builder_question(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = forever\n"),
            _say("Done."),
            _write(2, "src/upload.py", "retries = 0\n"),
            _say("F1: fixed — reverted\nF2: not fixed — need input\nSTATUS: blocked"),
            _write(3, "src/upload.py", "retries = 3\n"),
            _say("F1: fixed — bounded\nF2: fixed — configured"),
        ],
    )
    second = dict(FINDING, title="Missing configuration", line=2)
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(findings=[FINDING, second]),
            _verdict(
                "approve", previous=[dict(id="F1", status="fixed"), dict(id="F2", status="fixed")]
            ),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=4)
    state = await _run(panel)
    assert state.stop == Stop.NEEDS_YOU and state.waiting_for_user
    assert "F2: need input" in state.stop_detail
    assert state.pause_tree == state.base_tree and not state.pending_tree
    assert state.stop in chat_review_loop.RESUMABLE
    state = panel._saved_loop = LoopState.from_json(state.to_json())
    assert chat_review_loop.resume_loop(panel, state, answer="Use three retries")
    await panel._workflow_task
    assert "Use three retries" in str(builder.requests[4]["messages"])
    assert state.stop == Stop.APPROVED and not state.deferred_blockers


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["corrected", "missing", "invalid", "withdrawn", "generic"])
async def test_confirmed_earlier_suggestions_require_individual_evidence(
    qtbot, project, monkeypatch, case
):
    from polyglot_ai.core.ai.models import Message

    builder = _Model(
        "claude_oauth", [_write(1, "src/upload.py", "retries = 5\ndelay = 1\n"), _say("Done.")]
    )
    second = dict(id="R2", text="Add delay", status="met", note="src/upload.py:2")
    if case == "withdrawn":
        second["status"] = "withdrawn"
    if case == "invalid":
        second["note"] = "src/upload.py:90"
    if case == "generic":
        second["text"] = "Implemented suggestions"
    correction = _say(json.dumps(dict(verdict="approve", findings=[], requirements=[second])))
    reviewer = _Model(
        "openai_oauth",
        [_met("src/upload.py:1"), _met("src/upload.py:1") if case == "missing" else correction],
    )
    panel = _panel(qtbot, project, builder, reviewer, require_evidence=False)
    panel._current_conversation.messages.extend(
        [
            Message(role="user", content="Other private discussion"),
            Message(role="tool", content="1. Tool output"),
            Message(
                role="assistant",
                content="Suggestions\n1. Limit retries\n2. Add delay\n3. Remove me",
                reasoning_content="Private reasoning",
            ),
        ]
    )

    def confirm(owner, draft):
        assert draft == "Limit retries\nAdd delay\nRemove me"
        return draft.splitlines()[:2]

    monkeypatch.setattr(chat_review_loop, "_confirm_checklist", confirm)
    state = await _run(panel, "Implement the suggested improvement features in the app")
    saved = LoopState.from_json(state.to_json())
    assert saved.confirmed_count == 2
    assert [row["text"] for row in saved.requirements] == ["Limit retries", "Add delay"]
    for model in (builder, reviewer):
        sent = str(model.requests[0]["messages"])
        assert "Limit retries" in sent and "Add delay" in sent
        for private in (
            "Other private discussion",
            "Tool output",
            "Remove me",
            "Private reasoning",
        ):
            assert private not in sent
    assert len(reviewer.requests) == 2
    assert "R2" in reviewer.requests[1]["messages"][-1]["content"]
    if case == "corrected":
        assert state.stop == Stop.APPROVED and saved.evidence_verified, state.stop_detail
        shown = "\n".join(_texts(panel))
        assert "R1 · Limit retries" in shown and "R2 · Add delay" in shown
    else:
        assert state.stop == Stop.NEEDS_YOU and not state.evidence_verified
        assert not state.converged


def test_cancel_followup_keeps_original_chat(qtbot, project, monkeypatch):
    from polyglot_ai.core.ai.models import Message

    builder, reviewer = _Model("claude_oauth", []), _Model("openai_oauth", [])
    panel = _panel(qtbot, project, builder, reviewer)
    original = panel._current_conversation
    original.messages.append(Message(role="assistant", content="No list here"))
    monkeypatch.setattr(chat_review_loop, "_confirm_checklist", lambda panel, draft: None)
    assert not start_loop(panel, "Apply your suggestions")
    assert (
        panel._current_conversation is original and not builder.requests and not reviewer.requests
    )


@pytest.mark.asyncio
async def test_fix_round_omits_large_prior_write_only_on_wire(qtbot, project):
    body = "retries = forever\n" + "# large content\n" * 500
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", body),
            _say("Done."),
            _write(2, "src/upload.py", "retries = 5\n"),
            _say("F1: fixed — capped"),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(findings=[FINDING]),
            _verdict("approve", previous=[dict(id="F1", status="fixed")]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)
    state = await _run(panel)
    assert state.stop == Stop.APPROVED
    assert "large content" in str(builder.requests[1]["messages"])
    later = str(builder.requests[2]["messages"])
    assert "Earlier successful write omitted" in later and "large content" not in later
    assert "Add a retry limit" in later and "Retries never stop" in later
    assert "large content" in str(panel._current_conversation.messages)
    assert any(r.get("saved_tokens", 0) > 1000 for r in state.usage)


@pytest.mark.asyncio
async def test_confirmed_source_reference_revalidated_after_checks_without_second_review(
    qtbot, project, monkeypatch
):
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_say("Done."), _run_command(2, "pytest"), _say("They pass.")],
        [_met("src/upload.py:1")],
        lambda command: "3 passed",
    )
    monkeypatch.setattr(chat_review_loop, "_confirm_checklist", lambda *_: ["Limit retries"])
    state = await _run(panel, "Apply your suggestions")
    assert state.stop == Stop.APPROVED and state.evidence_verified
    assert not state.requirements[0].get("prior") and len(reviewer.requests) == 1
    state.requirements[0]["note"] = "C99"
    assert not state.only_checks_left


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["omitted_finding", "withdrawal", "title", "queued"])
async def test_checklist_correction_preserves_scope_and_findings(qtbot, project, monkeypatch, case):
    row = dict(id="R1", text="Limit retries", status="met", note="src/upload.py:1")
    initial = dict(row)
    if case == "withdrawal":
        initial["status"] = "withdrawn"
    if case == "title":
        initial["text"] = "Retry settings"
    if case == "omitted_finding":
        initial["note"] = "Needs citation"

    def verdict(item, findings=()):
        return _say(json.dumps(dict(verdict="approve", requirements=[item], findings=findings)))

    ref = []
    done = _say("Done.\nSTATUS: completed")
    script = [
        _write(
            1,
            "src/upload.py",
            "retries = forever\n" if case == "omitted_finding" else "retries = 3\n",
        )
    ]
    if case == "queued":
        script.append(_sends(ref, "Also add a 30 second timeout", done))
    builder = _Model("claude_oauth", [*script, done])
    reviewer = _Model(
        "openai_oauth",
        [verdict(initial, [FINDING] if case == "omitted_finding" else []), verdict(row)],
    )
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=1)
    ref.append(panel)
    monkeypatch.setattr(chat_review_loop, "_confirm_checklist", lambda *_: ["Limit retries"])
    state = await _run(panel, "Implement the suggestions")
    assert len(reviewer.requests) == 2
    if case == "omitted_finding":
        assert state.stop == Stop.ROUND_CAP and state.ledger["F1"].status == "open"
    elif case == "queued":
        assert state.stop == Stop.NEEDS_YOU and "R2" in state.stop_detail
        assert state.requirements[1]["text"] == "Also add a 30 second timeout"
    else:
        assert state.stop == Stop.APPROVED and state.evidence_verified


@pytest.mark.asyncio
@pytest.mark.parametrize("corrected", [True, False])
async def test_contradictory_linked_review_requires_clarification(
    qtbot, project, monkeypatch, corrected
):
    row = dict(id="R1", text="Limit retries", status="met", note="src/upload.py:1")
    first = _verdict(requirements=[dict(row, status="missing", note="no limit")])
    conflict = _verdict(
        "approve", previous=[dict(id="F1", status="open", note="still missing")], requirements=[row]
    )
    correction = _verdict(
        "approve", previous=[dict(id="F1", status="fixed", note="now capped")], requirements=[row]
    )
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = forever\n"),
            _say("Done."),
            _write(2, "src/upload.py", "retries = 3\n"),
            _say("F1: fixed — done"),
        ],
    )
    reviewer = _Model("openai_oauth", [first, conflict, correction if corrected else conflict])
    panel = _panel(qtbot, project, builder, reviewer)
    monkeypatch.setattr(chat_review_loop, "_confirm_checklist", lambda *_: ["Limit retries"])
    state = await _run(panel, "Implement the suggestions")
    assert len(reviewer.requests) == 3
    prompt = reviewer.requests[-1]["messages"][-1]["content"]
    assert "F1" in prompt and "R1" in prompt
    assert state.stop == (Stop.APPROVED if corrected else Stop.FAILED)
    assert state.ledger["F1"].status == ("fixed" if corrected else "open")


@pytest.mark.asyncio
async def test_only_queued_work_cannot_earn_approval(qtbot, project):
    ref = []
    done = _say("Done.\nSTATUS: completed")
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "timeout = 30\n"),
            _sends(ref, "Also add a timeout", done),
            done,
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(
                "approve",
                requirements=[
                    dict(text="Also add a timeout", status="met", note="src/upload.py:1")
                ],
            )
        ]
        * 2,
    )
    panel = _panel(qtbot, project, builder, reviewer)
    ref.append(panel)
    state = await _run(panel, "Limit retries")
    assert state.stop == Stop.NEEDS_YOU and "R1" in state.stop_detail
    assert list(state.confirmed_rows) == ["R1", "R2"]


@pytest.mark.asyncio
async def test_pr_fix_checked_before_build_and_after_restart(qtbot, project):
    _git(project, "checkout", "-b", "feature")
    _git(project, "remote", "add", "origin", "https://github.com/team/tool.git")
    head = _git(project, "rev-parse", "HEAD").strip()
    builder = _Model("claude_oauth", [_say("Done")])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", []))
    target = (project, "feature", head, "github.com/team/tool")
    assert start_loop(panel, "Repair selected findings", pr_target=target, pr_items=["F1"])
    _git(project, "checkout", "-b", "other")
    await asyncio.wait_for(panel._workflow_task, timeout=15)
    state = panel._saved_loop = LoopState.from_json(panel._saved_loop.to_json())
    assert state.stop == Stop.STOPPED and not builder.requests
    assert state.pr_checkout["branch"] == "feature"
    assert not chat_review_loop.resume_loop(panel, state)
    _git(project, "checkout", "feature")
    assert chat_review_loop.resume_loop(panel, state)
    await asyncio.wait_for(panel._workflow_task, timeout=15)
    assert builder.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("switch_at", ["model", "approval"])
async def test_pr_fix_pauses_before_write_on_midpass_branch_change(
    qtbot, project, monkeypatch, switch_at
):
    _git(project, "checkout", "-b", "feature")
    _git(project, "remote", "add", "origin", "https://github.com/team/tool.git")
    target = (
        project,
        "feature",
        _git(project, "rev-parse", "HEAD").strip(),
        "github.com/team/tool",
    )

    async def delayed():
        if switch_at == "model":
            _git(project, "checkout", "-b", "other")
        calls = _write(1, "src/upload.py", "retries = 5\n")
        second = _write(2, "src/second.py", "changed = True\n")[0].tool_calls[0]
        calls[0].tool_calls.append({**second, "index": 1})
        return calls

    async def approve(*args):
        _git(project, "checkout", "-b", "other")
        return True

    builder = _Model("claude_oauth", [delayed, _say("Done")])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", []))
    monkeypatch.setattr(
        panel._tool_registry, "needs_approval", lambda *args: switch_at == "approval"
    )
    monkeypatch.setattr(panel, "_request_tool_approval", approve)
    assert start_loop(panel, "Repair selected findings", pr_target=target, pr_items=["F1"])
    await asyncio.wait_for(panel._workflow_task, timeout=15)
    assert _git(project, "branch", "--show-current").strip() == "other"
    assert (project / "src/upload.py").read_text() == "retries = 0\n"
    assert panel._saved_loop.stop == Stop.STOPPED
    assert "PR fixes paused" in panel._saved_loop.stop_detail
    assert len(builder.requests) == 1
    assert not (project / "src/second.py").exists()
    assert {
        m.tool_call_id
        for m in panel._current_conversation.messages
        if m.role == "tool" and "PR fixes paused" in m.content
    } == {"w1", "w2"}


@pytest.fixture
def pr_target(project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship

    _git(project, "checkout", "-b", "feature")
    _git(project, "remote", "add", "origin", "https://github.com/team/tool.git")
    monkeypatch.setattr(chat_loop_ship.ship, "open_pr", lambda *args: None)
    return project, "feature", _git(project, "rev-parse", "HEAD").strip(), "github.com/team/tool"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["review", "draft", "restore", "lookup"])
async def test_pr_checkout_protected_through_approval_and_reopen(
    qtbot, project, pr_target, stage, monkeypatch
):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    async def review():
        if stage == "review":
            _git(project, "checkout", "-b", "different")
        return _verdict(
            "approve",
            requirements=[
                dict(
                    id="R1",
                    text="Limit retries",
                    status="met",
                    note="src/upload.py:1 shows retries = 5",
                )
            ],
        )

    async def draft():
        if stage == "draft":
            _git(project, "checkout", "-b", "different")
        return _say("Limit retries")

    panel = _panel(qtbot, project, _approved_builder(draft), _Model("openai_oauth", [review]))
    if stage in ("restore", "lookup"):
        monkeypatch.setattr(ui, "offer", lambda *args: None)
    assert start_loop(
        panel, "Repair selected findings", pr_target=pr_target, pr_items=["Limit retries"]
    )
    await asyncio.wait_for(panel._workflow_task, timeout=15)
    state = panel._saved_loop
    if stage in ("review", "draft"):
        assert state.stop == Stop.STOPPED and "PR fixes paused" in state.stop_detail
        assert not state.approved
        return
    assert state.stop == Stop.APPROVED and state.approved
    state = panel._saved_loop = LoopState.from_json(state.to_json())
    if stage == "lookup":
        from dataclasses import replace

        read = ui.ship.read_facts

        def lookup(*args):
            _git(project, "checkout", "-b", "different")

        with monkeypatch.context() as patch:
            patch.setattr(ui.ship, "read_facts", lambda root: replace(read(root), gh=True))
            patch.setattr(ui.ship, "open_pr", lookup)
            await ui.show_card(panel, state)
    else:
        _git(project, "checkout", "-b", "different")
        await ui.show_card(panel, state)
    assert not any(label.startswith("Commit") for label in _buttons(panel))
    assert any("PR fixes paused" in message for message in _texts(panel))
    # Even a card built with fresh facts for the wrong branch cannot commit.
    facts = ui.ship.read_facts(project)
    op = ui._Operation(panel, state, panel._current_conversation, project, facts)
    await ui.run(
        op,
        ui.ship.COMMIT,
        None,
        ui.Plan(message="Limit retries", branch="", pr_title="", pr_body=""),
    )
    assert not state.shipped
    assert _git(project, "rev-parse", "HEAD").strip() == pr_target[2]
    _git(project, "checkout", "feature")
    # Older saved loops have no request URL, and discovery may return nothing.
    from dataclasses import replace

    legacy_read = ui.ship.read_facts
    monkeypatch.setattr(ui.ship, "read_facts", lambda root: replace(legacy_read(root), gh=True))
    await ui.show_card(panel, state)
    assert "Commit" in _buttons(panel) and "Commit and push" not in _buttons(panel)
    assert "Commit and open PR" not in _buttons(panel)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["Yes, apply", "Run", "queued run"])
async def test_pr_delayed_chat_approval_requires_original_checkout(
    qtbot, project, pr_target, monkeypatch, action
):
    from unittest.mock import AsyncMock
    from polyglot_ai.core.ai import code_applier

    run = AsyncMock(return_value=("ok", 0))
    monkeypatch.setattr(code_applier, "run_command_safe", run)
    fence = "`" * 3
    answer = f"{fence}python src/sample.py\nretries = 6  # Retry transient upload errors.\n{fence}\n$ echo hello"
    panel = _panel(
        qtbot, project, _Model("claude_oauth", [_say(answer)]), _Model("openai_oauth", [])
    )
    assert start_loop(
        panel, "Repair selected findings", pr_target=pr_target, pr_items=["Limit retries"]
    )
    await asyncio.wait_for(panel._workflow_task, timeout=15)
    label = "Run" if action == "queued run" else action
    button = next(b for b in panel.findChildren(QPushButton) if b.text() == label)
    assert button.isEnabled()
    if action == "queued run":
        button.click()
    _git(project, "checkout", "-b", "different")
    if action != "queued run":
        button.click()
    await asyncio.sleep(0)
    assert not (project / "src/sample.py").exists()
    run.assert_not_awaited()
    assert not button.isEnabled()
    assert any("PR fixes paused" in message for message in _texts(panel))


def _row(ref, text, note="src/upload.py:1", status="met"):
    return dict(id=ref, text=text, status=status, note=note)


def _with_checklist(monkeypatch, *rows):
    monkeypatch.setattr(chat_review_loop, "_confirm_checklist", lambda *_: list(rows))


@pytest.mark.asyncio
async def test_your_ruling_on_a_checklist_item_is_final(qtbot, project, monkeypatch):
    """The reviewer was told to verify it again, which nobody could ever satisfy."""
    _with_checklist(monkeypatch, "Limit retries", "Add delay")
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "a\n"),
            _say("Done."),
            _say("F1: disputed — the platform already delays"),
        ],
    )
    missing = [_row("R1", "Limit retries"), _row("R2", "Add delay", "absent", "missing")]
    after = [_row("R1", "Limit retries"), _row("R2", "Add delay", "you decided", "withdrawn")]
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(requirements=missing),
            _verdict(previous=[dict(id="F1", status="open", note="no")], requirements=missing),
            _verdict("approve", requirements=after),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=5)
    state = await _run(panel, "Apply your suggestions")
    assert state.stop == Stop.DISAGREEMENT
    _buttons(panel)["Builder is right"].click()
    await panel._workflow_task
    assert state.stop == Stop.APPROVED
    assert state.requirements[1]["status"] == "withdrawn"


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["button", "Drop R1", "Accept R1"])
async def test_an_item_without_evidence_is_yours_to_decide(qtbot, project, monkeypatch, reply):
    _with_checklist(monkeypatch, "Do not touch second.py", "Limit retries")
    rows = [_row("R1", "Do not touch second.py", "It is untouched."), _row("R2", "Limit retries")]
    reviewer = _Model("openai_oauth", [_verdict("approve", requirements=rows)] * 6)
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "a\n"), _say("Done.")])
    panel = _panel(qtbot, project, builder, reviewer)
    state = await _run(panel, "Apply your suggestions")
    assert state.stop == Stop.NEEDS_YOU and state.unproven == ["R1"]
    state = panel._saved_loop = LoopState.from_json(state.to_json())
    if reply == "button":
        _buttons(panel)["Accept without evidence"]
        assert chat_review_loop.resume_loop(panel, state, answer="Accept R1")
    else:
        panel._input.setPlainText(reply)
        panel._on_send()
    await panel._workflow_task
    assert state.stop == Stop.APPROVED
    assert "Checklist updated · R1" in "\n".join(_texts(panel))
    assert bool(state.requirements[0].get("user_withdrawn")) == (reply == "Drop R1")


@pytest.mark.asyncio
async def test_removed_code_can_be_cited(qtbot, project, monkeypatch):
    _with_checklist(monkeypatch, "Remove the unused upload line")
    row = _row("R1", "Remove the unused upload line", "gone: src/upload.py:-1")
    reviewer = _Model("openai_oauth", [_verdict("approve", requirements=[row])])
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", ""), _say("Done.")])
    panel = _panel(qtbot, project, builder, reviewer)
    assert (await _run(panel, "Apply your suggestions")).stop == Stop.APPROVED


@pytest.mark.asyncio
async def test_a_plain_answer_adds_no_requirement(qtbot, project):
    builder = _Model(
        "claude_oauth",
        [_say("May I change upload.py?"), _write(1, "src/upload.py", "a\n"), _say("Done.")],
    )
    row = dict(text="Add a retry limit", status="met", note="implemented")
    reviewer = _Model("openai_oauth", [_verdict("approve", requirements=[row])])
    panel = _panel(qtbot, project, builder, reviewer)
    state = await _run(panel)
    panel._input.setPlainText("Allow it")
    panel._on_send()
    await panel._workflow_task
    assert state.stop == Stop.APPROVED and not state.confirmed_rows


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [True, False])
async def test_a_consistent_second_answer_settles_a_conflict(qtbot, project, monkeypatch, listed):
    _with_checklist(monkeypatch, "Limit retries")
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "a\n"),
            _say("Done."),
            _write(2, "src/upload.py", "b\n"),
            _say("F1: fixed — limited"),
        ],
    )
    fixed = [dict(id="F1", status="fixed", note="ok")]
    partly = _row("R1", "Limit retries", "hm", "partial")
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(requirements=[_row("R1", "Limit retries", "no", "missing")]),
            _verdict(previous=fixed, requirements=[partly]),
            _verdict("approve", previous=fixed, requirements=[_row("R1", "Limit retries")]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)
    task = "Apply your suggestions" if listed else "Limit retries"
    assert (await _run(panel, task)).stop == Stop.APPROVED


@pytest.mark.asyncio
async def test_separate_answers_replace_one_for_everything(qtbot, project, monkeypatch):
    _with_checklist(monkeypatch, "Limit retries")
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "a\n"), _say("Done.")])
    everything = dict(text="Implement the suggestions", status="met", note="done")
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict("approve", requirements=[everything]),
            _verdict("approve", requirements=[_row("R1", "Limit retries")]),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)
    state = await _run(panel, "Apply your suggestions")
    assert state.stop == Stop.APPROVED and len(state.requirements) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["builder", "reviewer"])
@pytest.mark.parametrize("timing", ["before", "during"])
async def test_pr_stops_without_sending_another_branch_read(
    qtbot, project, pr_target, role, timing, monkeypatch
):
    from polyglot_ai.core.ai.tools import ToolRegistry

    _git(project, "checkout", "-b", "other")
    marker = "UNRELATED_BRANCH_CONTENT"
    (project / "other.txt").write_text(marker)
    _git(project, "add", "other.txt")
    _git(project, "commit", "-m", "Unrelated work")
    _git(project, "checkout", "feature")
    reads = []
    original = ToolRegistry.execute

    async def read(self, name, arguments):
        if name == "file_read":
            reads.append(name)
            if timing == "during":
                await asyncio.to_thread(_git, project, "checkout", "other")
        return await original(self, name, arguments)

    monkeypatch.setattr(ToolRegistry, "execute", read)

    async def switched():
        if timing == "before":
            _git(project, "checkout", "other")
        return _audit_read("other.txt")

    builder = _approved_builder() if role == "reviewer" else _Model("claude_oauth", [switched])
    reviewer = _Model("openai_oauth", [switched, _verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    assert start_loop(
        panel, "Repair selected findings", pr_target=pr_target, pr_items=["Limit retries"]
    )
    await asyncio.wait_for(panel._workflow_task, timeout=15)
    state = panel._saved_loop
    assert state.stop == Stop.STOPPED and "PR fixes paused" in state.stop_detail
    assert reads == (["file_read"] if timing == "during" else [])
    assert len((reviewer if role == "reviewer" else builder).requests) == 1
    assert marker not in str(builder.requests + reviewer.requests)
    assert marker not in str(panel._current_conversation.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["github", "gitlab"])
@pytest.mark.parametrize(
    "stage",
    [
        "retarget",
        "merge_base",
        "author",
        "current",
        "closed",
        "merged",
        "new_head",
        "confirmation",
        "after_commit",
    ],
)
async def test_pr_fix_restores_original_request_and_only_pushes_branch(
    qtbot, project, pr_target, provider, monkeypatch, stage
):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    monkeypatch.setattr(ui.publication, "request_tip", lambda *_: "f" * 40)
    gitlab = provider == "gitlab"
    repo = "gitlab.com/team/sub/tool" if gitlab else "github.com/team/tool"
    url = (
        "https://gitlab.com/team/sub/tool/-/merge_requests/42"
        if gitlab
        else "https://github.com/upstream/tool/pull/42"
    )
    _git(project, "remote", "set-url", "origin", f"https://{repo}.git")
    target = (*pr_target[:3], repo)
    calls = []
    from polyglot_ai.core.review.pr import gitlab as gl, github as gh
    from types import SimpleNamespace

    live = SimpleNamespace(
        author="sam",
        fork=False,
        state="open",
        branch="feature",
        head=target[2],
        base="main",
        merge_base="a" * 40,
    )
    monkeypatch.setattr(gh, "_json", lambda *args: {"login": "sam"})
    monkeypatch.setattr(gh, "_merge_base", lambda *_: live.merge_base)
    monkeypatch.setattr(ui.publication, "verify_fork", lambda *_: ui.publication.Fork("sam", 1, 2))
    monkeypatch.setattr(
        gh,
        "_api",
        lambda *args: dict(
            state=live.state,
            merged=live.state == "merged",
            base=dict(ref=live.base),
            user=dict(login=live.author),
            head=dict(
                ref=live.branch,
                sha=live.head,
                repo=dict(full_name="team/tool", default_branch="main"),
            ),
        ),
    )
    monkeypatch.setattr(gl, "_api", lambda *args: dict(username="sam", default_branch="main"))
    monkeypatch.setattr(gl, "_read", lambda *args: live)
    monkeypatch.setattr(ui, "offer", lambda *args: None)
    monkeypatch.setattr(ui.ship, "open_pr", lambda *args: calls.append("lookup"))
    monkeypatch.setattr(ui.ship, "create_pr", lambda *args: calls.append("create"))
    monkeypatch.setattr(
        ui.ship,
        "push",
        lambda root, remote, branch, **kw: calls.append((remote, branch, kw["sha"])),
    )
    seen = []
    _confirming(monkeypatch, seen)
    verdict = _verdict(
        "approve",
        requirements=[
            dict(
                id="R1",
                text="Limit retries",
                status="met",
                note="src/upload.py:1 shows retries = 5",
            )
        ],
    )
    panel = _panel(qtbot, project, _approved_builder(DRAFT), _Model("openai_oauth", [verdict]))
    assert start_loop(
        panel,
        "Repair selected findings",
        pr_target=target,
        pr_items=["Limit retries"],
        pr_url=url,
        pr_scope=dict(url=url, target="main", author="sam", merge_base="a" * 40),
    )
    await asyncio.wait_for(panel._workflow_task, timeout=15)
    state = panel._saved_loop = LoopState.from_json(panel._saved_loop.to_json())
    assert state.stop == Stop.APPROVED and state.pr_url == url
    if stage in ("closed", "merged"):
        live.state = stage
    elif stage == "retarget":
        live.base = "other"
    elif stage == "merge_base":
        live.merge_base = "c" * 40
    elif stage == "author":
        live.author = "other"
    elif stage == "new_head":
        live.head = "b" * 40
    elif stage == "confirmation":
        confirm = ui.confirm

        async def close_during_confirmation(*args, **kwargs):
            live.state = "closed"
            return await confirm(*args, **kwargs)

        monkeypatch.setattr(ui, "confirm", close_during_confirmation)
    elif stage == "after_commit":
        commit = ui.ship.commit

        def merge_during_commit(*args, **kwargs):
            result = commit(*args, **kwargs)
            live.state = "merged"
            return result

        monkeypatch.setattr(ui.ship, "commit", merge_during_commit)
    await ui.show_card(panel, state)
    label = "Commit and push to MR !42" if gitlab else "Commit and push to PR #42"
    assert "Commit and open PR" not in _buttons(panel)
    if stage in ("retarget", "merge_base", "author", "closed", "merged", "new_head"):
        assert label not in _buttons(panel) and "Commit" in _buttons(panel)
        assert not calls
        return
    _buttons(panel)[label].click()
    await _until(lambda: not panel._shipping, timeout=10)
    if stage in ("confirmation", "after_commit"):
        assert not calls and not state.shipped.get("pushed")
        assert bool(state.shipped.get("commit")) == (stage == "after_commit")
        assert any("Push unavailable" in t for t in _texts(panel))
        return
    assert state.shipped["pr"] == url
    assert calls == [("origin", "feature", state.shipped["commit"])]
    assert ("merge request !42" if gitlab else "pull request #42") in seen[0]["steps"][-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["Apply", "Run"])
@pytest.mark.parametrize("stage", ["before", "dialog", "restored", "unchanged"])
async def test_pr_inline_snippet_rechecks_checkout(
    qtbot, project, pr_target, db, monkeypatch, action, stage
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from PyQt6.QtCore import QUrl
    from PyQt6.QtWidgets import QDialog
    from polyglot_ai.ui.panels.chat_message import ChatMessage
    from polyglot_ai.core.ai import code_applier

    fence = "`" * 3
    answer = f"{fence}python src/sample.py\nretries = 6  # Retry transient upload errors.\n{fence}\n\n{fence}bash\necho hello\n{fence}"
    panel = _panel(
        qtbot, project, _Model("claude_oauth", [_say(answer)]), _Model("openai_oauth", [])
    )
    assert start_loop(panel, "Fix selected items", pr_target=pr_target, pr_items=["Limit retries"])
    await asyncio.wait_for(panel._workflow_task, timeout=15)
    if stage == "restored":
        conv = await db.create_conversation("Fix", START)
        await db.insert_message(conv, "assistant", content=answer, model=START)
        await db.set_review_loop(conv, panel._saved_loop.to_json())
        panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
        panel._db = db
        await panel._load_conversation(conv)
        assert panel._saved_loop.pr_checkout
    panel.file_explorer = SimpleNamespace(project_root=project)
    run = AsyncMock(return_value=("ok", 0))
    monkeypatch.setattr(code_applier, "run_command_safe", run)
    dialogs = []

    def accept(dialog):
        dialogs.append(dialog.windowTitle())
        if stage == "dialog":
            _git(project, "checkout", "-b", "other")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", accept)
    if stage in ("before", "restored"):
        _git(project, "checkout", "-b", "other")
    if stage == "restored":
        # Saved messages have no completion flag. Never re-enable a partial reply.
        restored = next(
            m
            for m in panel.findChildren(ChatMessage)
            if m._role == "assistant" and "sample.py" in m.content
        )
        assert not restored.markdown.actions
        assert all(v[0] not in ("Apply", "Run") for v in restored.markdown.snippets.values())
        assert restored.on_apply_code is None and restored.on_run_command is None
        return
    msg, key = next(
        (m, k)
        for m in panel.findChildren(ChatMessage)
        for k, v in m.markdown.snippets.items()
        if v[0] == action
    )
    msg._on_link_clicked(QUrl(key))
    await asyncio.sleep(0)
    assert bool(dialogs) == (stage in ("dialog", "unchanged"))
    assert (project / "src/sample.py").exists() == (stage == "unchanged" and action == "Apply")
    assert run.await_count == int(stage == "unchanged" and action == "Run")
    if stage != "unchanged":
        assert any("PR fixes paused" in text for text in _texts(panel))


@pytest.mark.asyncio
async def test_branch_changed_during_auto_context_never_reaches_builder(qtbot, project, pr_target):
    _git(project, "checkout", "-b", "other")
    (project / "other.txt").write_text("UNRELATED_BRANCH_CONTENT")
    _git(project, "add", "other.txt")
    _git(project, "commit", "-m", "Other work")
    _git(project, "checkout", "feature")
    builder = _Model("claude_oauth", [_say("Done")])
    panel = _panel(qtbot, project, builder, _Model("openai_oauth", []))

    class Context:
        _project_root = project

        def build_augmented_prompt(self, *args, **kwargs):
            _git(project, "checkout", "other")
            return (project / "other.txt").read_text()

    panel._context_builder = Context()
    assert start_loop(
        panel, "Repair selected findings", pr_target=pr_target, pr_items=["Limit retries"]
    )
    loop = panel._review_loop
    loop.excerpts["old"] = "old content"
    old_prefix = loop.prefix
    await asyncio.wait_for(panel._workflow_task, timeout=15)
    assert not builder.requests
    assert not loop.excerpts and loop.prefix is not old_prefix
    assert panel._saved_loop.stop == Stop.STOPPED
    assert "PR fixes paused" in panel._saved_loop.stop_detail
    assert "UNRELATED_BRANCH_CONTENT" not in str(panel._current_conversation.messages)


def test_passed_repetitions_retain_snapshot_counts():
    from polyglot_ai.core.review.loop import checks_summary
    from types import SimpleNamespace

    checks = chat_review_loop.combine_checks(
        [dict(command="pytest", passed=True, tree=t, identity="one") for t in ("old", "new", "new")]
    )
    text = checks_summary(
        SimpleNamespace(checks=checks, last_tree="new", pause_tree="", pending_tree="")
    )
    assert "2 on final files, 1 before changes" in text


@pytest.mark.asyncio
async def test_remote_merge_cancel_confirm_and_reopen(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox
    from polyglot_ai.ui.panels import chat_loop_ship, chat_merge
    from polyglot_ai.core.review.pr import merge_gate as gate

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    url = "https://github.com/acme/demo/pull/1"
    state.config.security = "auto"
    state.security = dict(tree=state.last_tree, needed=False)
    state.checks = [
        dict(command="pytest", passed=True, tree=state.last_tree, kind="test", output="1 passed")
    ]
    state.shipped = dict(
        commit="a" * 40,
        snapshot_sha="a" * 40,
        setup_check="checked",
        setup_scan=chat_loop_ship.published.SETUP_SCAN,
        branch="topic",
        pushed=True,
        pr=url,
        excluded=0,
        review_base="b" * 40,
        review_head="a" * 40,
        earlier_commits=0,
    )
    snapshot = gate.Status(
        url,
        "alice",
        "pr",
        "open",
        "topic",
        "a" * 40,
        "main",
        "b" * 40,
        "success",
        "approved",
        ("squash",),
        (),
        False,
        False,
    )
    from dataclasses import replace

    snapshot = replace(snapshot, approvals=1, current_approvals=1)
    calls = []
    monkeypatch.setattr(gate, "read", lambda *args: snapshot)
    monkeypatch.setattr(gate, "submit", lambda *args, **kw: calls.append(args) or "merged")
    chat_loop_ship.offer(panel, state)
    card = panel.findChild(chat_merge.Card)
    assert card and not card.merge.isEnabled()
    card.reload()
    await _until(lambda: card.merge.isEnabled())
    from PyQt6.QtWidgets import QLabel, QPlainTextEdit

    dialog = chat_loop_ship.edit_policy(panel, target="github.com/acme/demo", card=card)
    summary = dialog.findChild(QLabel, "policySummary")
    assert "Ready to merge" in summary.text() and "@alice" in summary.text()
    from PyQt6.QtWidgets import QComboBox

    assert "Host requirements" in summary.text() and "Local policy" in summary.text()
    assert "Policy destination · github.com/acme/demo" in summary.text()
    assert "CI and approvals checked · unknown" not in summary.text()
    from PyQt6.QtWidgets import QCheckBox

    ci = next(
        b
        for b in dialog.findChildren(QCheckBox)
        if b.text().startswith("Require successful remote CI")
    )
    card.snapshot = replace(snapshot, ci="pending", can_queue=True, blockers=("Waiting for CI",))
    ci.setChecked(False)
    assert "Merge immediately · Blocked → Blocked" in summary.text()
    assert "Enable auto-merge · Blocked → Allowed" in summary.text()
    card.controls()
    assert not card.queue.isEnabled()
    card.snapshot = snapshot
    ci.setChecked(True)
    method = dialog.findChild(QComboBox, "preferredMergeMethod")
    method.setCurrentText("rebase")
    assert "Preferred method rebase unavailable" in summary.text()
    assert "Proposed · Ready to merge · squash" in summary.text()
    assert card.method.currentText() == "squash"
    actors = []
    monkeypatch.setattr(chat_loop_ship.shutil, "which", lambda cmd: cmd)
    monkeypatch.setattr(
        chat_loop_ship.publication,
        "current_actor",
        lambda host, lab: actors.append((host, lab)) or "sam",
    )
    dialog.findChild(QComboBox, "repositoryProvider").setCurrentText("GitLab")
    next(b for b in dialog.findChildren(QPushButton) if b.text() == "Check connection").click()
    await _until(lambda: "@sam" in dialog.findChild(QLabel, "providerStatus").text())
    assert actors == [("github.com", False)]
    assert "Refresh required" in summary.text() and "Ready to merge" not in summary.text()
    assert not card.merge.isEnabled()
    snapshot = replace(snapshot, account="sam")
    next(b for b in dialog.findChildren(QPushButton) if b.text() == "Refresh all").click()
    await _until(lambda: card.merge.isEnabled() and len(actors) == 2)
    qtbot.waitUntil(lambda: "Ready to merge" in summary.text())
    assert "@sam" in summary.text()
    actor = chat_loop_ship.publication.current_actor

    def signed_out(*_):
        raise chat_loop_ship.publication.Error("signed out")

    monkeypatch.setattr(chat_loop_ship.publication, "current_actor", signed_out)
    next(b for b in dialog.findChildren(QPushButton) if b.text() == "Check connection").click()
    await _until(
        lambda: (
            "Connection or access unverified" in dialog.findChild(QLabel, "providerStatus").text()
        )
    )
    assert "Refresh required" in summary.text() and "Ready to merge" not in summary.text()
    assert not card.merge.isEnabled() and not card.queue.isEnabled() and card.snapshot is None
    monkeypatch.setattr(chat_loop_ship.publication, "current_actor", actor)
    next(b for b in dialog.findChildren(QPushButton) if b.text() == "Refresh all").click()
    await _until(lambda: card.merge.isEnabled() and len(actors) == 3)
    qtbot.waitUntil(lambda: "Ready to merge" in summary.text())
    dialog.findChild(QPlainTextEdit).setPlainText("QA: bob")
    assert "Merge blocked" in summary.text() and "QA: bob" in summary.text()
    assert "Current · Ready to merge" in summary.text() and "New blocker" in summary.text()
    assert "Proposed · Merge blocked" in summary.text()
    card.snapshot = replace(
        snapshot, ci="failed", current_approvals=0, blockers=("Unresolved discussions",)
    )
    dialog.findChild(QPlainTextEdit).setPlainText("QA: bob\nBackend: jane")
    for blocker in (
        "Remote CI",
        "Latest revision approval",
        "QA: bob",
        "Backend: jane",
        "Unresolved discussions",
    ):
        assert any("✗" in row and blocker in row for row in summary.text().splitlines())
    assert "✓ Security verification" in summary.text()
    card.snapshot = snapshot
    dialog.reject()
    panel._policy_saving = True
    card.controls()
    assert not card.merge.isEnabled()
    card.confirm(False)
    assert not card.busy and not calls
    panel._policy_saving = False
    card.controls()
    card.merge.click()
    box = card.findChild(QMessageBox)
    assert box.defaultButton() == box.button(QMessageBox.StandardButton.Cancel)
    box.reject()
    assert not calls
    card.merge.click()
    box = next(b for b in card.findChildren(QMessageBox) if b.isVisible())
    # A new passing result changes the evidence even though the gate still passes.
    chat_loop_ship.published.record_check(state.shipped, snapshot.head, "pytest", "passed")
    next(b for b in box.buttons() if b.text() == "Merge now").click()
    assert not calls and not card.busy and not panel._shipping
    card.merge.click()
    box = next(b for b in card.findChildren(QMessageBox) if b.isVisible())
    next(b for b in box.buttons() if b.text() == "Merge now").click()
    await _until(lambda: not panel._shipping)
    assert calls == [(snapshot, "squash")] and state.shipped["merged"]
    assert not card.merge.isEnabled()
    snapshot = replace(snapshot, state="merged", merge_commit="c" * 40)
    state.shipped.update(checkout="bound", fork=True)
    card.reload()
    await _until(lambda: bool(card.followups))
    assert snapshot.merge_commit in card.label.text()
    assert [b.text() for b in card.followups] == [
        "View merged changes",
        "Sync fork with upstream…",
        "Delete local feature branch…",
        "Done",
    ]
    card.followups[-1].click()
    assert all(b.isHidden() for b in card.followups)
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("note", ["src/upload.py:1", "Reviewed the changed implementation"])
async def test_ordinary_approval_after_checks_has_no_false_pending_warning(
    qtbot, project, monkeypatch, note
):
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_say("Done."), _run_command(2, "pytest"), _say("They pass.")],
        [_met(note)],
        lambda command: "3 passed",
    )
    state = await _run(panel)
    assert state.stop == Stop.APPROVED and len(reviewer.requests) == 1 and state.requirements
    assert not state.requirements[0].get("prior")
    assert "pending revalidation" not in chat_review_loop.report(state, {})


@pytest.mark.asyncio
async def test_shipping_card_explains_and_excludes_withheld_paths(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch)
    state.approved.update(
        {".env": [0, "withheld"], ".env.example": [0, "key", "template", "withheld"]}
    )
    await ui.show_card(panel, state)
    assert "3 reviewed paths · 1 eligible · 2 excluded" in "\n".join(_texts(panel))
    assert "Excluded from this commit · .env, .env.example" in "\n".join(_texts(panel))
    assert "Inspect templates…" in _buttons(panel)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping)
    assert seen[-1]["files"] == ["src/upload.py"] and state.shipped["excluded"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["unchanged", "head", "branch", "remote"])
async def test_publish_local_commit_after_reopening(qtbot, project, monkeypatch, change):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    _buttons(panel)["Commit"].click()
    await _until(lambda: "Push" in _buttons(panel))
    assert not state.shipped.get("pushed")
    old = _buttons(panel)["Push"]
    saved = panel._saved_loop = LoopState.from_json(state.to_json())
    if change == "head":
        _git(project, "commit", "--allow-empty", "-qm", "another")
    elif change == "branch":
        _git(project, "switch", "-qc", "other")
    elif change == "remote":
        _git(project, "remote", "set-url", "origin", str(project.parent / "different.git"))
    await ui.show_card(panel, saved)
    old.click()
    assert not panel._shipping
    if change != "unchanged":
        said = "has newer commits than" if change == "head" else "Publication paused"
        assert said in " ".join(_texts(panel))
        return
    assert _buttons(panel)["Push"] is not old
    _buttons(panel)["Push"].click()
    await _until(lambda: not panel._shipping)
    assert saved.shipped["pushed"] and len(seen) == 2 and not seen[1]["files"]
    assert (
        _git(project.parent / "remote.git", "rev-parse", saved.shipped["branch"]).strip()
        == state.shipped["commit"]
    )
    assert _git(project, "rev-list", "--count", "HEAD").strip() == "2"


@pytest.mark.asyncio
async def test_fork_publishes_only_to_origin_and_requests_upstream(qtbot, project, monkeypatch):
    from dataclasses import replace
    from polyglot_ai.core import async_utils
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    upstream = project.parent / "upstream.git"
    origin = project.parent / "remote.git"
    _git(project, "clone", "--bare", "-q", str(origin), str(upstream))
    _git(project, "remote", "add", "upstream", str(upstream))
    initial = _git(project, "rev-parse", "HEAD").strip()
    original = ui.ship.read_facts

    def read(root, *, fork=False):
        facts = original(root, fork=fork)
        return replace(
            facts,
            fork=fork,
            gh=True,
            remote_url="github.com:me/app.git",
            target_url="github.com:team/app.git",
            target_id="upstream",
        )

    monkeypatch.setattr(ui.ship, "read_facts", read)
    created = []

    def create(*args, **kwargs):
        created.append((args, kwargs))
        return "https://github.com/team/app/pull/7"

    monkeypatch.setattr(ui.publication.github, "posting_token", lambda *_: "pinned")
    monkeypatch.setattr(ui.ship, "create_pr", create)
    monkeypatch.setattr(
        ui.publication,
        "bind",
        lambda url, head, source, branch: ui.publication.Request(
            url, head, source, branch, "me", original(project).default
        ),
    )
    monkeypatch.setattr(ui.publication, "verify_fork", lambda *_: ui.publication.Fork("me", 1, 2))
    ui.set_project_mode(panel, ui.ship.FORK)
    await ui.show_card(panel, state)

    # This route launches two tasks and many real Git processes. Await both
    # so a slow Windows checkout cannot exhaust the short UI polling budget.
    tasks = {}
    schedule = async_utils.safe_task

    def track(*args, **kwargs):
        task = schedule(*args, **kwargs)
        if task.get_name() in {"publication_preflight", "review_loop_ship"}:
            tasks[task.get_name()] = task
        return task

    monkeypatch.setattr(async_utils, "safe_task", track)
    _buttons(panel)["New branch and PR"].click()
    async with asyncio.timeout(45):
        await tasks["publication_preflight"]
        assert "review_loop_ship" in tasks, _texts(panel)[-2:]
        await tasks["review_loop_ship"]
    assert not panel._shipping and not panel._workflow_running
    assert state.shipped.get("pushed") and state.shipped["pr"].endswith("/7")
    assert state.shipped["review_base"] == initial and state.shipped["earlier_commits"] == 0
    branch = state.shipped["branch"]
    assert (
        created[0][0][2] == "me:" + branch and created[0][1]["repository"] == "github.com/team/app"
    )
    assert "github.com/me/app" in " ".join(seen[0]["notes"])
    assert _git(origin, "rev-parse", branch).strip() == state.shipped["commit"]
    assert _git(upstream, "rev-parse", "HEAD").strip() == initial
    assert not _git(upstream, "branch", "--list", branch).strip()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["confirmation", "commit", "reopen", "unchanged"])
async def test_discovered_request_guard_through_publication(qtbot, project, monkeypatch, stage):
    from polyglot_ai.ui.panels import chat_loop_ship as ui
    from dataclasses import replace

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    _git(project, "switch", "-qc", "topic")
    _git(project, "push", "-qu", "origin", "topic")
    head = _git(project, "rev-parse", "HEAD").strip()
    source = "github.com/team/app"
    url = "https://github.com/team/app/pull/7"
    read = ui.ship.read_facts
    monkeypatch.setattr(
        ui.ship,
        "read_facts",
        lambda root: replace(
            read(root),
            gh=True,
            remote_url=f"https://{source}.git",
            target_url=f"https://{source}.git",
        ),
    )
    pub = ui.publication
    target = [read(project).default]
    monkeypatch.setattr(
        pub, "discover", lambda *a: pub.Request(url, head, source, "topic", "me", target[0])
    )
    monkeypatch.setattr(
        pub, "bind", lambda *a: pub.Request(url, head, source, "topic", "me", target[0])
    )
    await ui.show_card(panel, state)
    if stage == "reopen":
        _buttons(panel)["Commit"].click()
        await _until(lambda: "Push to PR #7" in _buttons(panel))
        saved = panel._saved_loop = LoopState.from_json(state.to_json())
        target[0] = "release"
        await ui.show_card(panel, saved)
        assert "original request changed" in " ".join(_texts(panel))
        return
    if stage in ("confirmation", "commit"):
        parent, name = (ui, "confirm") if stage == "confirmation" else (ui.ship, "commit")
        func = getattr(parent, name)

        def retarget(*args, **kwargs):
            result = func(*args, **kwargs)
            target[0] = "release"
            return result

        monkeypatch.setattr(parent, name, _wrapped(retarget, stage == "confirmation"))
    _buttons(panel)["Commit and push to PR #7"].click()
    await _until(lambda: not panel._shipping)
    tip = _git(project.parent / "remote.git", "rev-parse", "topic").strip()
    if stage == "unchanged":
        assert state.shipped["pushed"] and tip == state.shipped["commit"]
    else:
        assert tip == head and not state.shipped.get("pushed")
        assert bool(state.shipped.get("commit")) == (stage == "commit")


def test_publication_policy_by_mode_and_project(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QDialog, QCheckBox, QComboBox
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._save_setting = panel._settings_for_test.__setitem__
    repo = "github.com/team/app"
    monkeypatch.setattr(ui, "repository_resolution", lambda *_: (repo, ""))
    ui.set_project_mode(panel, ui.ship.TEAM)

    def choose(dialog):
        boxes = dialog.findChildren(QCheckBox)
        assert not next(b for b in boxes if "direct default" in b.text()).isEnabled()
        next(b for b in boxes if "human approval" in b.text()).setChecked(True)
        dialog.findChild(QComboBox, "preferredMergeMethod").setCurrentText("squash")
        next(b for b in boxes if "cleanup" in b.text()).setChecked(False)
        return QDialog.DialogCode.Accepted

    from PyQt6.QtWidgets import QDialogButtonBox

    dialog = ui.edit_policy(panel)
    choose(dialog)
    dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()
    remote, _ = ui.repository_rules(panel, repo)
    assert remote.approval and remote.method == "squash" and remote.cleanup
    assert not ui.policy(panel).cleanup and ui.policy(panel).method == "repository"
    ui.set_project_mode(panel, ui.ship.SOLO)
    assert ui.policy(panel).direct and ui.policy(panel).cleanup
    ui.set_project_mode(panel, ui.ship.TEAM)
    assert not ui.policy(panel).cleanup
    panel._get_project_root = lambda: project.parent / "other"
    assert ui.policy(panel, ui.ship.TEAM).cleanup
    assert ui.repository_rules(panel, repo)[0] == remote


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
async def test_resume_request_after_interrupted_creation(qtbot, project, monkeypatch, existing):
    from dataclasses import replace
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    read = ui.ship.read_facts

    def facts(root, *, fork=False):
        return replace(
            read(root),
            gh=True,
            remote_url="github.com:me/demo.git",
            target_url="github.com:me/demo.git",
        )

    monkeypatch.setattr(ui.ship, "read_facts", facts)
    monkeypatch.setattr(ui.publication.github, "posting_token", lambda *_: "pinned")
    monkeypatch.setattr(ui.publication, "current_actor", lambda *_: "me")
    monkeypatch.setattr(ui.publication, "discover", lambda *_: None)
    calls = []

    def create(*args, **kw):
        calls.append("create")
        if len(calls) == 1:
            raise ui.ship.ShipError("Response lost")
        return "https://github.com/me/demo/pull/7"

    monkeypatch.setattr(ui.ship, "create_pr", create)
    ui.set_project_mode(panel, ui.ship.TEAM)
    await ui.show_card(panel, state)
    _buttons(panel)["New branch and PR"].click()
    await _until(lambda: not panel._shipping)
    assert state.shipped["pushed"] and state.shipped["pending_request"]
    state = panel._saved_loop = LoopState.from_json(state.to_json())
    f = facts(project)
    req = ui.publication.Request(
        "https://github.com/me/demo/pull/7", f.head, "github.com/me/demo", f.branch, "me", f.default
    )
    monkeypatch.setattr(ui.publication, "bind", lambda *_: req)
    if existing:
        monkeypatch.setattr(ui.publication, "discover", lambda *_: req)
    monkeypatch.setattr(ui.ship, "commit", lambda *_a, **kw: pytest.fail("duplicate commit"))
    monkeypatch.setattr(ui.ship, "push", lambda *_a, **kw: pytest.fail("duplicate push"))
    from polyglot_ai.ui.panels import chat_merge

    monkeypatch.setattr(chat_merge, "after_push", lambda *_: None)
    ui.offer(panel, state)
    panel._policy_saving = True
    _buttons(panel)["Check or resume request…"].click()
    assert not panel._shipping and calls == ["create"]
    panel._policy_saving = False
    if not existing:
        monkeypatch.setattr(ui.publication, "current_actor", lambda *_: "other")
        _buttons(panel)["Check or resume request…"].click()
        await _until(lambda: not panel._shipping)
        assert not state.shipped.get("pr") and calls == ["create"]
        assert "original publishing account" in " ".join(_texts(panel))
        monkeypatch.setattr(ui.publication, "current_actor", lambda *_: "me")
        for change in ("workflow", "provider"):
            with monkeypatch.context() as context:

                def change_settings(*_):
                    key = ui.repo_key("github.com/me/demo") + ".rules"
                    if change == "workflow":
                        panel._settings_for_test[ui.mode_key(panel)] = "solo"
                    else:
                        panel._settings_for_test[key] = dict(provider="gitlab")

                context.setattr(ui.publication, "discover", change_settings)
                _buttons(panel)["Check or resume request…"].click()
                await _until(lambda: not panel._shipping)
                assert calls == ["create"] and state.shipped["pending_request"]
                panel._settings_for_test[ui.mode_key(panel)] = "team"
                panel._settings_for_test.pop(ui.repo_key("github.com/me/demo") + ".rules", None)
    _buttons(panel)["Check or resume request…"].click()
    await _until(lambda: not panel._shipping)
    assert state.shipped.get("pr") == req.url and not state.shipped["pending_request"]
    assert len(calls) == (1 if existing else 2)
    assert facts(project).head == f.head


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_cancelled_reviewers_keep_polling(qtbot, monkeypatch, theme):
    from types import SimpleNamespace
    from PyQt6.QtCore import QTimer, Qt
    from PyQt6.QtWidgets import QDialogButtonBox, QWidget
    from polyglot_ai.ui import theme_colors as tc
    from polyglot_ai.ui.dialogs.review_prompt import ReviewInput
    from polyglot_ai.ui.panels.chat_merge import Card

    monkeypatch.setattr(tc, "_current_theme", theme)
    card = QWidget()
    qtbot.addWidget(card)
    card.current = lambda: True
    card.busy = False
    card.panel = SimpleNamespace(_workflow_running=False, _streaming=False)
    card.snapshot = SimpleNamespace(author="sam")
    card.timer = QTimer(card)
    card.timer.start(20000)
    calls = []
    card._continue_manage = lambda s, names: calls.append((s, names))
    Card.manage(card, True)
    dialog = card.findChild(ReviewInput)
    assert dialog.windowTitle() == "Request reviewers"
    assert not dialog.windowFlags() & Qt.WindowType.WindowMinMaxButtonsHint
    assert dialog.width() >= min(480, int(dialog.screen().availableGeometry().width() * 0.9))
    box = dialog.findChild(QDialogButtonBox)
    cancel = box.button(QDialogButtonBox.StandardButton.Cancel)
    assert all(button.icon().isNull() for button in box.buttons())
    assert dialog.action.text() == "Preview request"
    assert tc.get("accent_primary") in dialog.action.styleSheet()
    assert tc.get("bg_surface_raised") in cancel.styleSheet()
    for invalid in ("", "invalid name", "sam"):
        dialog.setTextValue(invalid)
        assert not dialog.action.isEnabled()
    dialog.setTextValue("@alex, Alex, jo, @JO")
    assert dialog.action.isEnabled()
    qtbot.keyClick(dialog, Qt.Key.Key_Escape)
    assert not calls and card.timer.isActive()
    Card.manage(card, True)
    dialog = next(d for d in card.findChildren(ReviewInput) if d.isVisible())
    dialog.setTextValue("@alex, Alex, jo, @JO")
    dialog.action.click()
    assert calls == [(card.snapshot, ("alex", "jo"))]


@pytest.mark.asyncio
async def test_local_commit_shortcut_and_preferences(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    panel._save_setting(
        ui.mode_key(panel) + ".policy.solo", dict(prefix="[tasks]", include_body=False)
    )
    await ui.show_card(panel, state)
    button = _buttons(panel)["Commit"]
    assert button.shortcut().toString() == "Ctrl+Alt+K"
    choices = []

    async def cancel(panel, route, steps, files, notes, draft, **kwargs):
        choices.append((route, draft.subject, draft.body))

    monkeypatch.setattr(ui, "confirm", cancel)
    button.click()
    await _until(lambda: not panel._shipping)
    assert button.isEnabled()
    assert choices == [(ui.ship.COMMIT, "[tasks] Limit upload retries to five", "")]
    assert not state.shipped


def test_policy_screen_saves_remote_groups_separately(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QDialog, QPlainTextEdit, QTabWidget
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._save_setting = panel._settings_for_test.__setitem__
    ui.set_project_mode(panel, ui.ship.SOLO)

    def choose(dialog):
        assert dialog.findChild(QTabWidget).count() == 3
        dialog.findChild(QPlainTextEdit).setPlainText("sam, bob\nalice")
        return QDialog.DialogCode.Accepted

    from PyQt6.QtWidgets import QDialogButtonBox

    dialog = ui.edit_policy(panel, target="github.com/team/app")
    choose(dialog)
    dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()
    policy, _ = ui.remote_policy(panel, "https://github.com/team/app/pull/1", "")
    assert policy.groups == "sam, bob\nalice" and policy.latest
    assert ui.policy(panel).direct and not ui.policy(panel).groups


def test_policy_overview_confirmation_and_saved_destinations(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import (
        QComboBox,
        QPlainTextEdit,
        QDialogButtonBox,
        QMessageBox,
        QTabWidget,
        QPushButton,
        QLabel,
    )
    from polyglot_ai.ui.panels import chat_loop_ship as ui, chat_pr_review

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    data = panel._settings_for_test
    panel._save_setting = data.__setitem__
    repo = "code.example.org/org/app"
    _git(project, "remote", "add", "origin", f"https://{repo}.git")
    ui.set_project_mode(panel, ui.ship.SOLO)
    answers = iter([QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Yes])
    monkeypatch.setattr(QMessageBox, "question", lambda *a: next(answers))

    def edit(dialog):
        tabs = dialog.findChild(QTabWidget)
        assert tabs.count() == 4 and tabs.tabText(0) == "Overview"
        assert any(
            "Local publication · Individual" in label.text()
            for label in dialog.findChildren(QLabel)
        )
        dialog.findChild(QComboBox, "repositoryProvider").setCurrentText("GitLab")
        groups = dialog.findChild(QPlainTextEdit)
        groups.setPlainText("Backend: sam")
        next(b for b in tabs.widget(3).findChildren(QPushButton) if "Reset" in b.text()).click()
        assert not groups.toPlainText()
        save = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save)
        groups.setPlainText("Backend: bad name")
        save.click()
        assert not dialog.result()
        groups.setPlainText("Backend: sam")
        dialog.findChild(QComboBox, "mergePreset").activated.emit(1)
        save.click()
        assert not dialog.result() and not ui.saved_repositories(data)
        save.click()
        return dialog.result()

    edit(ui.edit_policy(panel))
    assert ui.saved_repositories(data) == [repo]
    assert ui.provider_for(panel, repo) == "gitlab"
    assert chat_pr_review.review_destination(panel) == (repo, True)
    opened = []
    monkeypatch.setattr(chat_pr_review, "begin", lambda panel, url, *a, **k: opened.append(url))
    chat_pr_review.handle_pr_command(panel, "42")
    assert opened == ["https://code.example.org/org/app/-/merge_requests/42"]
    rules, _ = ui.repository_rules(panel, repo)
    assert not rules.ci and not rules.latest and rules.groups == "Backend: sam"
    ui.set_project_mode(panel, ui.ship.FORK)
    assert ui.repository_rules(panel, repo)[0] == rules
    assert not ui.policy(panel).direct


@pytest.mark.asyncio
async def test_method_override_and_cleanup_after_policy_change(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui, chat_merge, pr_workspace
    from polyglot_ai.core.review.pr import post_merge, merge_gate

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    url = "https://github.com/team/app/pull/1"
    state.shipped = dict(commit="a" * 40, pr=url, checkout="bound", pushed=True)
    card = chat_merge.Card(panel, url, "a" * 40, state=state)
    card.timer.stop()
    methods = ("merge", "squash")
    card.update_methods(methods)
    panel._save_setting(ui.repo_key("github.com/team/app") + ".rules", dict(method="squash"))
    card.update_methods(methods)
    assert card.method.currentText() == "squash"
    card.method.textActivated.emit("merge")
    card.update_methods(methods)
    assert card.method.currentText() == "merge"
    card.update_methods(("squash",))
    card.update_methods(methods)
    assert card.method.currentText() == "squash"
    card.snapshot = merge_gate.Status(
        url,
        "alice",
        "id",
        "merged",
        "topic",
        "a" * 40,
        "main",
        "b" * 40,
        "success",
        "approved",
        methods,
        (),
        False,
        False,
    )
    card.show_receipt(card.snapshot)
    key = ui.mode_key(panel) + ".policy.solo"

    async def disable(*args, **kwargs):
        panel._save_setting(key, dict(cleanup=False))
        return True

    monkeypatch.setattr(pr_workspace, "confirm", disable)
    monkeypatch.setattr(
        post_merge, "prepare", lambda *a: type("Plan", (), {"describe": lambda self: "delete"})()
    )
    monkeypatch.setattr(merge_gate, "read", lambda *a: pytest.fail("cleanup no longer allowed"))
    monkeypatch.setattr(
        post_merge, "execute", lambda *a: pytest.fail("deleted despite disabled cleanup")
    )
    await card.follow_up("delete", "Delete")
    card.update_cleanup()
    assert card.followups[-2].isHidden()
    panel._save_setting(key, dict(cleanup=True))
    card.update_cleanup()
    assert not card.followups[-2].isHidden()


@pytest.mark.asyncio
async def test_manual_github_handoff_restores_after_cli_login(qtbot, project, monkeypatch):
    from dataclasses import replace
    from polyglot_ai.ui.panels import chat_loop_ship as ui, chat_merge, pr_workspace

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    original = ui.ship.read_facts
    installed = False

    def facts(root, *, fork=False):
        return replace(
            original(root),
            gh=installed,
            remote_url="github.com:me/demo.git",
            target_url="github.com:me/demo.git",
        )

    monkeypatch.setattr(ui.ship, "read_facts", facts)
    ui.set_project_mode(panel, ui.ship.TEAM)
    await ui.show_card(panel, state)
    _buttons(panel)["New branch and push, then continue on GitHub"].click()
    await _until(lambda: not panel._shipping)
    assert (
        state.shipped["earlier_commits"] == 0
        and state.shipped["review_head"] == state.shipped["commit"]
    )
    assert state.shipped["manual_request"] and "Continue on GitHub" in seen[-1]["steps"][-1]
    installed = True
    state = panel._saved_loop = LoopState.from_json(state.to_json())
    f = facts(project)
    req = ui.publication.Request(
        "https://github.com/me/demo/pull/5",
        f.head,
        "github.com/me/demo",
        f.branch,
        "alice",
        f.default,
    )
    monkeypatch.setattr(ui.publication, "discover", lambda *args: req)
    monkeypatch.setattr(chat_merge, "after_push", lambda *a: None)
    monkeypatch.setattr(ui.ship, "push", lambda *a, **kw: pytest.fail("repeated push"))
    answers = iter([False, True])

    async def answer(*a, **kw):
        assert "@alice" in a[2] and f.head in a[3]
        confirmed = next(answers)
        if confirmed:
            _git(project.parent / "remote.git", "branch", "coworker/search", f.head)
        return confirmed

    monkeypatch.setattr(pr_workspace, "confirm", answer)
    await ui.retry_request(panel, state, panel._current_conversation)
    assert state.shipped["manual_request"] and not state.shipped.get("pr")
    await ui.retry_request(panel, state, panel._current_conversation)
    assert state.shipped["pr"] == req.url and state.shipped["request_actor"] == "alice"
    assert state.shipped["earlier_commits"] == 0 and state.shipped["review_head"] == f.head


@pytest.mark.asyncio
async def test_saved_repository_picker_reopens_persisted_destination(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QLineEdit, QListWidget
    from polyglot_ai.ui.panels import chat_loop_ship as ui
    from types import SimpleNamespace

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    persisted = {}

    async def save(changes):
        await asyncio.sleep(0)
        persisted.update(changes)

    panel._settings = SimpleNamespace(set_many=save, get_all=lambda: persisted)
    repo = "code.example.org/team/app"
    key = ui.repo_key(repo) + ".rules"
    ui.save_preferences(panel, {key: dict(repository=repo, groups="QA: alex")})
    await _until(lambda: key in persisted)
    selected = []
    monkeypatch.setattr(ui, "edit_policy", lambda panel, *, target: selected.append(target))
    dialog = ui.manage_policies(panel)
    search = dialog.findChild(QLineEdit)
    listing = dialog.findChild(QListWidget)
    search.setText("nothing")
    assert not listing.count()
    search.setText("TEAM")
    listing.itemDoubleClicked.emit(listing.currentItem())
    assert selected == [repo]


def test_fork_review_commands_use_upstream_or_require_explicit_url(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui, chat_pr_review as pr

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._save_setting = panel._settings_for_test.__setitem__
    ui.set_project_mode(panel, ui.ship.FORK)
    target = "github.com/upstream/repo"
    monkeypatch.setattr(
        ui, "repository_resolution", lambda root, mode: (target, "Cannot identify upstream.")
    )
    seen = []
    monkeypatch.setattr(pr, "begin", lambda panel, url, *a, **kw: seen.append(url))
    monkeypatch.setattr(pr, "show_open", lambda panel, *a, **kw: seen.append(kw["repository"]))
    pr.handle_pr_command(panel, "list")
    pr.handle_pr_command(panel, "4")
    target = ""
    pr.handle_pr_command(panel, "5")
    pr.handle_pr_command(panel, "https://github.com/other/org/pull/6")
    assert seen == [
        "github.com/upstream/repo",
        "https://github.com/upstream/repo/pull/4",
        "https://github.com/other/org/pull/6",
    ]


@pytest.mark.asyncio
async def test_loop_earlier_commits_require_full_review_for_merge_and_queue(
    qtbot, project, monkeypatch
):
    from polyglot_ai.ui.panels import chat_loop_ship as ui, chat_merge, chat_pr_review
    from polyglot_ai.core.review.pr import merge_gate
    from dataclasses import replace

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    real = ui.ship.read_facts
    _git(project, "commit", "--allow-empty", "-m", "Earlier work")

    def facts(root, *, fork=False):
        return replace(
            real(root),
            gh=False,
            remote_url="github.com:me/app.git",
            target_url="github.com:me/app.git",
        )

    monkeypatch.setattr(ui.ship, "read_facts", facts)
    ui.set_project_mode(panel, ui.ship.TEAM)
    await ui.show_card(panel, state)
    _buttons(panel)["New branch and push, then continue on GitHub"].click()
    await _until(lambda: not panel._shipping)
    assert state.shipped["earlier_commits"] == 1
    url = "https://github.com/me/app/pull/3"
    state.shipped.update(pr=url, pending_request=False)
    state = panel._saved_loop = LoopState.from_json(state.to_json())
    head = state.shipped["commit"]
    status = merge_gate.Status(
        url,
        "me",
        "id",
        "open",
        state.shipped["branch"],
        head,
        "main",
        state.shipped["review_base"],
        "success",
        "approved",
        ("merge",),
        (),
        False,
        False,
        approvals=1,
        current_approvals=1,
    )
    monkeypatch.setattr(merge_gate, "read", lambda *a: status)
    card = chat_merge.after_push(panel, state)
    card.reload()
    await _until(lambda: card.snapshot is not None)
    assert "1 earlier commit" in card.local_problem() and not card.merge.isEnabled()
    card.snapshot = replace(status, can_queue=True, blockers=("Waiting for CI",))
    card.controls()
    assert not card.queue.isEnabled()
    calls = []
    monkeypatch.setattr(
        chat_pr_review, "begin", lambda panel, url, depth, again: calls.append((url, again))
    )
    assert card.again.text() == "Review full PR"
    card.again.click()
    assert calls == [(url, False)]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["team", "fork", "solo"])
async def test_ask_first_invalidates_all_existing_publish_modes(qtbot, project, monkeypatch, mode):
    from types import SimpleNamespace
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    panel._settings_for_test[ui.mode_key(panel)] = mode
    button = _buttons(panel)["Commit"]
    ui.set_project_mode(panel, None)
    assert not button.isEnabled() and button.shortcut().isEmpty()
    button.click()
    assert not seen
    await _until(lambda: "Through pull requests: a team" in _buttons(panel))
    op = ui._Operation(panel, state, panel._current_conversation, project, object())
    preview = SimpleNamespace(
        mode=mode, source_default="main", routes=lambda _: [ui.ship.COMMIT_PR]
    )
    with pytest.raises(ui.ship.ShipError, match="settings changed"):
        await op.verify_request(SimpleNamespace(preview=preview), ui.ship.COMMIT_PR, "topic")


@pytest.mark.asyncio
async def test_policy_atomic_retry_history_login_and_removal(qtbot, project, monkeypatch):
    from types import SimpleNamespace
    from PyQt6.QtWidgets import QDialogButtonBox, QLabel, QMessageBox, QPlainTextEdit, QComboBox
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    repo = "code.example.org/team/demo"
    key = ui.repo_key(repo)
    local = ui.mode_key(panel) + ".policy.None"
    settings = panel._settings_for_test
    settings[key + ".rules"] = dict(repository=repo, groups="QA: sam", provider="gitlab")
    settings[key + ".policy.team"] = dict(groups="old")
    attempts = []

    async def save(changes):
        attempts.append(changes)
        if len(attempts) == 1:
            raise OSError("disk full")
        settings.update(changes)

    async def delete(keys):
        for k in keys:
            settings.pop(k, None)

    panel._settings = SimpleNamespace(
        set_many=save, delete_many=delete, get=settings.get, get_all=lambda: settings
    )
    monkeypatch.setattr(ui, "repository_resolution", lambda *_: (repo, ""))
    monkeypatch.setattr(ui.shutil, "which", lambda name: name)
    actors = []
    monkeypatch.setattr(
        ui.publication, "current_actor", lambda host, lab: actors.append((host, lab)) or "alice"
    )

    def click(dialog, label):
        next(b for b in dialog.findChildren(QPushButton) if b.text() == label).click()

    dialog = ui.edit_policy(panel)
    click(dialog, "Check connection")
    await _until(lambda: "@alice" in dialog.findChild(QLabel, "providerStatus").text())
    assert actors == [("code.example.org", True)]
    groups = dialog.findChild(QPlainTextEdit)
    groups.setPlainText("QA: sam\nUI: joe")
    button = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save)
    button.click()
    assert panel._policy_saving and not dialog.isEnabled()
    assert not ui.save_preferences(panel, {"extra": 1})
    await _until(lambda: not panel._policy_saving)
    assert dialog.isEnabled() and dialog.isVisible() and "joe" in groups.toPlainText()
    assert any("not saved" in x.text() for x in dialog.findChildren(QLabel))
    assert local not in settings and key + ".history" not in settings
    button.click()
    await _until(lambda: not panel._policy_saving)
    assert len(attempts) == 2 and attempts[1].keys() == {local, key + ".rules", key + ".history"}
    assert "joe" in settings[key + ".rules"]["groups"]
    dialog = ui.edit_policy(panel, target=repo)
    assert dialog.findChild(QComboBox, "policyHistory").count() == 1
    click(dialog, "Restore previous rules")
    assert dialog.findChild(QPlainTextEdit).toPlainText() == "QA: sam"
    assert "joe" in settings[key + ".rules"]["groups"]
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Cancel)
    click(dialog, "Save")
    assert not dialog.result() and len(attempts) == 2
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    click(dialog, "Save")
    await _until(lambda: not panel._policy_saving)
    assert settings[key + ".rules"]["groups"] == "QA: sam"
    dialog = ui.manage_policies(panel)
    click(dialog, "Remove policy…")
    await _until(lambda: not panel._policy_saving)
    assert local in settings and not any(k.startswith(key) for k in settings)
    rules, _ = ui.repository_rules(panel, repo)
    assert rules.latest and rules.ci and not rules.groups


@pytest.mark.asyncio
async def test_protected_branch_waits_for_persistence_and_allows_retry(qtbot, project, monkeypatch):
    from types import SimpleNamespace
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    gate = asyncio.Event()
    saves = []
    data = panel._settings_for_test

    async def save(changes):
        saves.append(changes)
        await gate.wait()
        if len(saves) == 1:
            raise OSError("disk full")
        data.update(changes)

    panel._settings = SimpleNamespace(set_many=save, get=data.get)

    def protected(*a, **kwargs):
        raise ui.ship.ShipError("protected", protected=True)

    monkeypatch.setattr(ui.ship, "push", protected)
    _buttons(panel)["Commit and push"].click()
    await _until(lambda: bool(saves))
    head = state.shipped["commit"]
    assert "Push commit on new branch" not in _buttons(panel)
    assert ui.project_mode(panel) == "solo"
    gate.set()
    await _until(lambda: "Retry Team setup" in _buttons(panel))
    assert "Push commit on new branch" not in _buttons(panel)
    _buttons(panel)["Retry Team setup"].click()
    await _until(lambda: "Push commit on new branch" in _buttons(panel))
    assert ui.project_mode(panel) == "team"
    assert len(saves) == 2 and state.shipped["commit"] == head and not state.shipped.get("pushed")


def test_policy_case_history_comparison_and_fork_preset(qtbot, project):
    from PyQt6.QtWidgets import QCheckBox, QComboBox, QDialogButtonBox, QLabel, QPlainTextEdit
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    data = panel._settings_for_test
    panel._save_setting = data.__setitem__
    repo = "github.com/Team/Demo"
    key = ui.repo_key(repo)
    data[key + ".rules"] = dict(
        repository=repo, groups="QA: bob", method="merge", ci=False, approval=True
    )
    data[key + ".history"] = [dict(time="yesterday", rules=dict(repository=repo, method="squash"))]
    dialog = ui.edit_policy(panel, target=repo.lower())
    previous = dialog.findChild(QComboBox, "policyHistory")
    assert (
        previous.count() == 1
        and "yesterday" in previous.currentText()
        and "→" in previous.currentText()
    )
    next(b for b in dialog.findChildren(QPushButton) if b.text() == "Compare").click()
    comparison = next(v for v in dialog.findChildren(QPlainTextEdit) if v.isReadOnly())
    assert "merge → squash" in comparison.toPlainText()
    comparison.window().reject()
    groups = next(v for v in dialog.findChildren(QPlainTextEdit) if not v.isReadOnly())
    assert groups.toPlainText() == "QA: bob"
    groups.setPlainText("Backend: sam")
    dialog.findChild(QComboBox, "mergePreset").activated.emit(3)
    assert "QA: bob" in groups.toPlainText() and "Backend: sam" in groups.toPlainText()
    assert all(
        b.isChecked() for b in dialog.findChildren(QCheckBox) if b.text().startswith("Require")
    )
    summary = dialog.findChild(QLabel, "policySummary").text()
    assert "Remote CI · Off → On" in summary and "None → Backend: sam" in summary
    assert not data[key + ".rules"]["ci"]
    dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()
    assert data[key + ".rules"]["method"] == "merge" and data[key + ".rules"]["ci"]
    assert [e["rules"]["method"] for e in data[key + ".history"]] == ["merge", "squash"]


@pytest.mark.asyncio
async def test_policy_overview_fork_destination_and_access(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QLabel
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._save_setting = panel._settings_for_test.__setitem__
    _git(project, "remote", "add", "origin", "ssh://git@github.com:2222/me/demo.git")
    _git(project, "remote", "add", "upstream", "https://github.com/org/demo.git")
    ui.set_project_mode(panel, ui.ship.FORK)
    calls = []
    which = ui.shutil.which
    monkeypatch.setattr(ui.shutil, "which", lambda cmd: which(cmd) if cmd == "ssh" else cmd)
    monkeypatch.setattr(
        ui.publication,
        "verify_fork",
        lambda *args: calls.append(args) or ui.publication.Fork("sam", 1, 2),
    )
    dialog = ui.edit_policy(panel)
    summary = dialog.findChild(QLabel, "policySummary").text()
    assert "origin · github.com/me/demo" in summary and "Upstream · github.com/org/demo" in summary
    assert "2222" not in summary and not calls
    next(b for b in dialog.findChildren(QPushButton) if b.text() == "Check connection").click()
    await _until(
        lambda: "write access verified" in dialog.findChild(QLabel, "providerStatus").text()
    )
    assert calls == [("github.com/me/demo", "github.com/org/demo", False)]
    dialog.reject()


@pytest.mark.asyncio
async def test_policy_gitlab_request_pins_probe_and_manual_method(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QComboBox, QLabel
    from polyglot_ai.ui.panels import chat_loop_ship as ui, chat_merge
    from polyglot_ai.core.review.pr import merge_gate

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    repo = "code.example.org/team/app"
    url = f"https://{repo}/-/merge_requests/7"
    state.shipped = dict(
        commit="a" * 40, branch="topic", pr=url, pushed=True, source="code.example.org/me/app"
    )
    card = chat_merge.Card(panel, url, "a" * 40, state=state)
    card.timer.stop()
    methods = ("project default", "squash")
    card.snapshot = merge_gate.Status(
        url,
        "me",
        "mr",
        "open",
        "topic",
        "a" * 40,
        "main",
        "b" * 40,
        "success",
        "approved",
        methods,
        (),
        False,
        False,
        squash_setting=False,
    )
    card.update_methods(methods)
    card.method.textActivated.emit("squash")
    card.update_methods(methods)
    card.status_checked_at = ui.datetime.now(ui.timezone.utc)
    probes = []
    monkeypatch.setattr(ui.shutil, "which", lambda cmd: cmd)
    monkeypatch.setattr(
        ui.publication, "current_actor", lambda host, lab: probes.append((host, lab)) or "me"
    )
    assert ui.edit_policy(panel, target="other.org/team/demo", card=card) is None
    dialog = ui.edit_policy(panel, target=repo, card=card)
    dialog.findChild(QComboBox, "repositoryProvider").setCurrentText("GitHub")
    summary = dialog.findChild(QLabel, "policySummary")
    assert "Manual selection · squash" in summary.text()
    assert "Published from · code.example.org/me/app · topic" in summary.text()
    next(b for b in dialog.findChildren(QPushButton) if b.text() == "Check connection").click()
    await _until(lambda: "@me" in dialog.findChild(QLabel, "providerStatus").text())
    assert probes == [("code.example.org", True)]
    assert "Provider · GitLab" in summary.text()
    assert "Hosting account · @me" in summary.text()
    assert any(b.text() == "View on GitLab" for b in dialog.findChildren(QPushButton))
    from datetime import timedelta
    from PyQt6.QtCore import QTimer

    card.status_checked_at -= timedelta(minutes=6)
    dialog.findChild(QTimer, "policyWatcher").timeout.emit()
    assert "Refresh required" in summary.text() and "Manual selection" not in summary.text()
    assert "Merge and auto-merge eligibility · Unknown" in summary.text()
    assert card.snapshot is None
    dialog.reject()


@pytest.mark.asyncio
async def test_unknown_remote_requires_acknowledgement_with_gh_installed(
    qtbot, project, monkeypatch
):
    from dataclasses import replace
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    read = ui.ship.read_facts
    url = "https://code.example.org:8443/org/demo.git?key=opaque123"
    f = replace(read(project), branch="topic", remote_url=url, target_url=url, gh=True)
    monkeypatch.setattr(ui.ship, "read_facts", lambda root: f)
    monkeypatch.setattr(
        ui.publication, "advertised", lambda *_: ("main", dict(main=f.head, topic=f.head))
    )
    monkeypatch.setattr(ui.publication, "discover", lambda *_: pytest.fail("No provider lookup"))
    seen = []

    async def cancel(*args, **kwargs):
        seen.append((args[4], kwargs["unknown_request"]))

    monkeypatch.setattr(ui, "confirm", cancel)
    await ui.show_card(panel, state)
    _buttons(panel)["Review push risk…"].click()
    await _until(lambda: not panel._shipping)
    assert seen and seen[0][1]
    text = str(_texts(panel)) + str(seen)
    assert "No open request found" not in text and "opaque123" not in text
    assert "Request status unknown" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["branch", "fork", "port"])
async def test_policy_refresh_after_checkout_change(qtbot, project, monkeypatch, drift):
    from PyQt6.QtWidgets import QLabel, QDialogButtonBox
    from PyQt6.QtCore import QTimer
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._save_setting = panel._settings_for_test.__setitem__
    _git(project, "remote", "add", "origin", "ssh://git@github.com:2222/me/demo.git")
    _git(project, "remote", "add", "upstream", "https://github.com/org/demo.git")
    ui.set_project_mode(panel, ui.ship.FORK)
    which = ui.shutil.which
    monkeypatch.setattr(ui.shutil, "which", lambda cmd: which(cmd) if cmd == "ssh" else cmd)
    monkeypatch.setattr(
        ui.publication, "verify_fork", lambda *args: ui.publication.Fork("sam", 1, 2)
    )
    dialog = ui.edit_policy(panel)

    def button(label):
        return next(b for b in dialog.findChildren(QPushButton) if b.text() == label)

    status = dialog.findChild(QLabel, "providerStatus")
    summary = dialog.findChild(QLabel, "policySummary")
    save = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save)
    button("Check connection").click()
    await _until(lambda: "write access verified" in status.text())
    assert "Feature branch push · Allowed → Allowed" in summary.text()
    assert "Feature branch push · Verification required" in summary.text()
    assert "Workflow · Fork" in summary.text()
    if drift == "branch":
        _git(project, "switch", "-c", "changed")
    else:
        new = "other/demo" if drift == "fork" else "me/demo"
        _git(project, "remote", "set-url", "origin", f"ssh://git@github.com:3333/{new}.git")
    if drift == "port":
        dialog.findChild(QTimer, "policyWatcher").timeout.emit()
        await _until(lambda: "Checkout changed" in status.text())
    save.click()
    assert dialog.isVisible() and "verified" not in status.text()
    assert "Checkout changed" in summary.text() and "Local push" not in summary.text()
    button("Refresh all").click()
    await _until(lambda: "write access verified" in status.text())
    assert "Git destination checked" in summary.text()
    assert ("changed" if drift == "branch" else new) in summary.text()
    save.click()
    assert not dialog.isVisible()


@pytest.mark.asyncio
async def test_individual_policy_scope_and_expiry(qtbot, project, monkeypatch):
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QLabel, QCheckBox
    from datetime import timedelta
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._save_setting = panel._settings_for_test.__setitem__
    _git(project, "remote", "add", "origin", "https://github.com/me/demo.git")
    ui.set_project_mode(panel, ui.ship.SOLO)
    which = ui.shutil.which
    monkeypatch.setattr(ui.shutil, "which", lambda cmd: which(cmd) if cmd == "ssh" else cmd)
    monkeypatch.setattr(ui.publication, "current_actor", lambda *_: "sam")
    dialog = ui.edit_policy(panel)
    summary = dialog.findChild(QLabel, "policySummary")
    assert any(
        "Host protections apply to everyone" in label.text()
        for label in dialog.findChildren(QLabel)
    )
    for box in dialog.findChildren(QCheckBox):
        if box.text().startswith(("Allow direct", "Offer local")):
            box.setChecked(False)
    assert "Direct default push · Allowed → Blocked" in summary.text()
    assert "Offer local branch cleanup · Allowed → Blocked" in summary.text()
    assert "Merge and auto-merge eligibility · Unknown" in summary.text()
    status = dialog.findChild(QLabel, "providerStatus")
    next(b for b in dialog.findChildren(QPushButton) if b.text() == "Refresh all").click()
    await _until(lambda: "@sam" in status.text())

    class Later(ui.datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(minutes=6)

    monkeypatch.setattr(ui, "datetime", Later)
    dialog.findChild(QTimer, "policyWatcher").timeout.emit()
    assert "expired" in status.text() and "@sam" not in status.text()
    dialog.reject()


@pytest.mark.parametrize("mode", ["solo", "team"])
def test_automatic_github_commands_pin_push_destination(qtbot, project, monkeypatch, mode):
    from polyglot_ai.ui.panels import chat_loop_ship as ui, chat_pr_review as pr

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._save_setting = panel._settings_for_test.__setitem__
    ui.set_project_mode(panel, mode)
    _git(project, "remote", "add", "origin", "https://github.com/other/app.git")
    _git(project, "remote", "add", "work", "git@github.com:team/app.git")
    _git(project, "config", "remote.pushDefault", "work")
    monkeypatch.setenv("GH_REPO", "unrelated/app")
    seen = []
    monkeypatch.setattr(pr, "begin", lambda panel, url, *a, **kw: seen.append(url))
    monkeypatch.setattr(pr, "show_open", lambda panel, *a, **kw: seen.append(kw["repository"]))
    pr.handle_pr_command(panel, "list")
    pr.handle_pr_command(panel, "42 again")
    assert seen == ["github.com/team/app", "https://github.com/team/app/pull/42"]
    assert "Review destination" in " ".join(_texts(panel))


@pytest.mark.parametrize("lab", [False, True])
def test_protected_recovery_manual_handoff(lab, monkeypatch):
    from types import SimpleNamespace as NS
    from polyglot_ai.ui.panels import chat_loop_ship as ui, chat_review_loop

    captured = []
    monkeypatch.setattr(ui, "_current", lambda *a: True)
    monkeypatch.setattr(ui, "project_mode", lambda panel: ui.ship.TEAM)
    monkeypatch.setattr(ui, "set_project_mode", lambda *a, done, **kw: done(""))
    monkeypatch.setattr(
        chat_review_loop, "_add_actions", lambda panel, actions: captured.extend(actions)
    )
    panel = NS(_shipping=False, _add_system_message=lambda *_: None)
    op = NS(
        panel=panel,
        state=NS(shipped={"commit": "abc"}),
        conversation=None,
        facts=ui.ship.GitFacts(repo=True, branch="main"),
    )
    preview = ui.publication.Preview(
        "code.org/me/app", "code.org/me/app", "main", "abc", {}, (), lab=lab, manual=True
    )
    ui._protected_recovery(op, NS(preview=preview), "abc")
    assert captured[0][0] == "New branch and push, then continue on " + (
        "GitLab" if lab else "GitHub"
    )


@pytest.mark.asyncio
async def test_policy_live_actions_require_matching_active_preview(qtbot, project, monkeypatch):
    from dataclasses import replace
    from PyQt6.QtWidgets import QLabel, QPushButton
    from PyQt6.QtGui import QDesktopServices
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    read = ui.ship.read_facts
    url = "ssh://git@github.com:2222/me/demo.git"
    monkeypatch.setattr(
        ui.ship, "read_facts", lambda root: replace(read(root), remote_url=url, target_url=url)
    )
    await ui.show_card(panel, state)
    assert "Commit and push" not in _buttons(panel)
    assert "Local checks incomplete" in " ".join(_texts(panel))
    _release_ready(state)
    await ui.show_card(panel, state)
    dialog = ui.edit_policy(panel)
    summary = dialog.findChild(QLabel, "policySummary")
    await _until(lambda: "Local commit · Available" in summary.text())
    assert "Direct default push · Confirmation available" in summary.text()
    assert "Hosting account · Unverified" in summary.text()
    from PyQt6.QtCore import QTimer

    timer = dialog.findChild(QTimer, "policyWatcher")
    # Availability comes from the shared preview, never from visible buttons.
    panel._publication_buttons = []
    path = project / "src/upload.py"
    approved = path.read_bytes()
    path.write_text("changed after approval")
    timer.timeout.emit()
    await _until(lambda: "Review required — files changed since approval" in summary.text())
    assert "Confirmation available" not in summary.text()
    path.write_bytes(approved)
    timer.timeout.emit()
    await _until(lambda: "Local commit · Available" in summary.text())
    assert "Confirmation available" in summary.text()
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))
    next(b for b in dialog.findChildren(QPushButton) if b.text() == "View on GitHub").click()
    assert opened == ["https://github.com/me/demo"]
    panel._publication_generation += 1
    timer.timeout.emit()
    assert "Local commit · No active preview" in summary.text()
    assert "Direct default push · Verification required" in summary.text()
    dialog.reject()


@pytest.mark.parametrize("mode", ["solo", "team", "fork"])
@pytest.mark.parametrize("problem", ["multiple", "missing", "local", "none"])
def test_request_commands_never_guess_invalid_destination(
    qtbot, project, monkeypatch, mode, problem
):
    from polyglot_ai.ui.panels import chat_loop_ship as ui, chat_pr_review as pr

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._save_setting = panel._settings_for_test.__setitem__
    ui.set_project_mode(panel, mode)
    if problem != "none":
        _git(project, "remote", "add", "origin", "https://github.com/me/app.git")
        _git(project, "remote", "add", "upstream", "https://github.com/org/app.git")
    if problem == "multiple":
        for owner in ("me", "org"):
            _git(
                project,
                "remote",
                "set-url",
                "--add",
                "--push",
                "origin",
                f"git@github.com:{owner}/app.git",
            )
    elif problem == "missing":
        _git(project, "config", "remote.pushDefault", "gone")
    elif problem == "local":
        _git(
            project,
            "remote",
            "set-url",
            "upstream" if mode == "fork" else "origin",
            "local/org/demo.git",
        )
    monkeypatch.setenv("GH_REPO", "unrelated/repo")
    calls = []
    monkeypatch.setattr(pr, "begin", lambda panel, what, *a, **k: calls.append(what))
    monkeypatch.setattr(pr, "show_open", lambda *a, **k: pytest.fail("unbound CLI"))
    for command in ("42", "list", "!2", "gitlab"):
        pr.handle_pr_command(panel, command)
    assert not calls and "paste the full request URL" in " ".join(_texts(panel))
    url = "https://github.com/acme/demo/pull/12"
    pr.handle_pr_command(panel, url)
    assert calls == [url]


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", ["bob", ""])
async def test_policy_connection_discards_inflight_merge_status(qtbot, project, monkeypatch, actor):
    from threading import Event
    from polyglot_ai.ui.panels import chat_merge
    from polyglot_ai.core.review.pr import merge_gate

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    url = "https://github.com/org/app/pull/42"
    head = "a" * 40
    state.shipped = dict(pr=url, commit=head, pushed=True, branch="topic")
    card = chat_merge.Card(panel, url, head, state=state)
    card.timer.stop()
    started, finish = Event(), Event()

    def read(*args):
        started.set()
        assert finish.wait(5)
        return merge_gate.Status(
            url,
            "alice",
            "id",
            "open",
            "topic",
            head,
            "main",
            "b" * 40,
            "success",
            "approved",
            ("merge",),
            (),
            False,
            False,
        )

    monkeypatch.setattr(merge_gate, "read", read)
    card.reload()
    try:
        await _until(started.is_set)
        card.connection_checked(actor)
    finally:
        finish.set()
    await _until(lambda: not card.busy)
    assert card.snapshot is None and card.status_checked_at is None
    assert ("Account changed" if actor else "Connection unverified") in card.label.text()
    assert not card.merge.isEnabled() and not card.queue.isEnabled()
    card.reload()
    await _until(lambda: card.snapshot is not None)
    assert card.snapshot.account == "alice"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["solo", "team", "fork"])
async def test_publication_rechecks_before_confirmation_and_allows_retry(
    qtbot, project, monkeypatch, mode
):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    read = ui.ship.read_facts
    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch)
    monkeypatch.setattr(ui.ship, "read_facts", read)
    panel._settings_for_test[ui.mode_key(panel)] = mode
    await ui.show_card(panel, state)
    path = project / "src/upload.py"
    original = path.read_bytes()
    path.write_text("unreviewed")
    button = _buttons(panel)["Commit"]
    button.click()
    await _until(lambda: not panel._shipping)
    assert not seen and not state.shipped
    status = panel._publication_status
    assert "Review required" in status.reason(panel, status.facts)
    path.write_bytes(original)
    button.click()
    await _until(lambda: not panel._shipping)
    assert len(seen) == 1 and state.shipped["commit"]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_publication_expiry_revalidates_selected_template(
    qtbot, project, monkeypatch, tmp_path, changed
):
    from datetime import timedelta
    from polyglot_ai import constants
    from polyglot_ai.core.review import env_template
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch)
    monkeypatch.setattr(constants, "DATA_DIR", tmp_path / "data")
    name = ".env.example"
    data = b"POSTGRES_PASSWORD=changeme\n"
    (project / name).write_bytes(data)
    mark = ui.ship._template_digest(data)
    state.approved = {
        name: ui.ship.manifest_fingerprint([0, "template", mark, env_template.validate(data)])
    }
    await ui.show_card(panel, state, included=(name,))
    old = panel._publication_status
    old.created -= timedelta(minutes=6)
    if changed:
        (project / name).write_bytes(data + b"PORT=1234\n")
    _buttons(panel)["Commit"].click()
    await _until(lambda: panel._publication_status not in (None, old))
    fresh = panel._publication_status
    assert not seen and not state.shipped
    assert (name in fresh.approved) is not changed
    assert (ui.ship.COMMIT in fresh.routes) is not changed
    if changed:
        assert "Inspect templates again" in " ".join(_texts(panel))
    else:
        _buttons(panel)["Commit"].click()
        await _until(lambda: not panel._shipping)
        assert seen[0]["files"] == [name]


async def _bound_fork(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    read = ui.ship.read_facts
    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch)
    monkeypatch.setattr(ui.ship, "read_facts", read)
    _git(project, "remote", "add", "origin", "git@github.com:alice/app.git")
    _git(project, "remote", "add", "upstream", "git@github.com:team/app.git")
    _git(project, "switch", "-qc", "topic")
    panel._settings_for_test[ui.mode_key(panel)] = "fork"
    head = read(project).head
    source = "github.com/alice/app"
    state.pr_checkout = dict(branch="topic", head=head, remote=source)
    state.pr_url = "https://github.com/team/app/pull/43"
    state.pr_scope = {"merge_base": head, "target": "main"}
    pub = ui.publication
    req = pub.Request(state.pr_url, head, source, "topic", "alice", "main")
    monkeypatch.setattr(pub, "bind", lambda *args: req)
    monkeypatch.setattr(pub, "verify_fork", lambda *args: pub.Fork("alice", 1, 2))
    monkeypatch.setattr(pub, "request_tip", lambda *args: head)
    return panel, state, seen


@pytest.mark.asyncio
async def test_policy_bound_fork_uses_source_and_pinned_upstream(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QLabel
    from PyQt6.QtCore import QTimer
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, seen = await _bound_fork(qtbot, project, monkeypatch)
    await ui.show_card(panel, state)
    dialog = ui.edit_policy(panel)
    summary = dialog.findChild(QLabel, "policySummary")
    await _until(lambda: "Local commit · Available" in summary.text())
    assert "Policy source ·" in summary.text()
    assert "Source repository · github.com/alice/app" in summary.text()
    assert "Policy destination · github.com/team/app" in summary.text()
    assert "PR #43 already exists" in summary.text()
    path = project / "src/upload.py"
    data = path.read_bytes()
    path.write_text("unexpected edit")
    dialog.findChild(QTimer, "policyWatcher").timeout.emit()
    await _until(lambda: "Review required" in summary.text())
    path.write_bytes(data)
    dialog.reject()
    _git(project, "remote", "set-url", "upstream", "https://github.com/team/app.git")
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping)
    assert not seen and "Checkout changed" in " ".join(_texts(panel))


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", ["bob", None])
async def test_policy_probe_invalidates_all_matching_cards(qtbot, project, monkeypatch, actor):
    from types import SimpleNamespace
    from polyglot_ai.ui.panels import chat_loop_ship as ui, chat_merge
    from polyglot_ai.core.review.pr import merge_gate

    panel, _, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    head = "a" * 40
    repo = "github.com/team/app"

    def make(url):
        review = SimpleNamespace(pr=SimpleNamespace(url=url, head=head), depth="standard")
        card = chat_merge.Card(panel, url, head, review=review)
        card.timer.stop()
        card.snapshot = merge_gate.Status(
            url,
            "alice",
            "id",
            "open",
            "topic",
            head,
            "main",
            "b" * 40,
            "success",
            "approved",
            ("merge",),
            (),
            False,
            False,
        )
        card.status_checked_at = ui.datetime.now(ui.timezone.utc)
        return card

    cards = [make(f"https://{repo}/pull/{i}") for i in (1, 2)]
    other = make("https://gitlab.com/team/app/-/merge_requests/7")

    def login(*args):
        if not actor:
            raise ui.publication.Error("offline")
        return actor

    monkeypatch.setattr(ui.shutil, "which", lambda cmd: cmd)
    monkeypatch.setattr(ui.publication, "current_actor", login)
    dialog = ui.edit_policy(panel, target=repo)
    next(b for b in dialog.findChildren(QPushButton) if b.text() == "Check connection").click()
    await _until(lambda: all(c.snapshot is None for c in cards))
    assert all(not c.merge.isEnabled() and not c.queue.isEnabled() for c in cards)
    assert other.snapshot and other.snapshot.account == "alice"
    dialog.reject()


@pytest.mark.asyncio
async def test_publication_background_refresh_cannot_replace_selected_card(
    qtbot, project, monkeypatch
):
    from threading import Event
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch)
    status = panel._publication_status
    read = ui.ship.read_facts
    started, resume = Event(), Event()

    def delayed(root):
        facts = read(root)
        if not started.is_set():
            started.set()
            assert resume.wait(5)
        return facts

    monkeypatch.setattr(ui.ship, "read_facts", delayed)
    refresh = asyncio.create_task(ui.show_card(panel, state))
    try:
        await _until(started.is_set)
        _buttons(panel)["Commit"].click()
    finally:
        resume.set()
    await refresh
    await _until(lambda: not panel._shipping)
    assert panel._publication_status is status
    assert len(seen) == 1 and state.shipped["commit"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["preview", "confirmation", "commit"])
async def test_publication_fork_mismatch_keeps_push_blocked(qtbot, project, monkeypatch, stage):
    from polyglot_ai.ui.panels import chat_loop_ship as ui
    from PyQt6.QtWidgets import QLabel

    panel, state, seen = await _bound_fork(qtbot, project, monkeypatch)

    def change():
        _git(project, "remote", "set-url", "upstream", "git@github.com:other/app.git")

    monkeypatch.setattr(ui.ship, "push", lambda *a, **kw: pytest.fail("unexpected push"))
    if stage == "preview":
        change()
    await ui.show_card(panel, state)
    if stage == "preview":
        assert panel._publication_status.routes == (ui.ship.COMMIT,)
        assert "Fork upstream does not match" in " ".join(_texts(panel))
        dialog = ui.edit_policy(panel)
        summary = dialog.findChild(QLabel, "policySummary")
        assert "Fork upstream does not match" in summary.text()
        await _until(lambda: "Local commit · Available" in summary.text())
        dialog.reject()
        _buttons(panel)["Commit"].click()
    else:
        module, name = (ui, "confirm") if stage == "confirmation" else (ui.ship, "commit")
        original = getattr(module, name)

        def switch(*args, **kwargs):
            result = original(*args, **kwargs)
            change()
            return result

        monkeypatch.setattr(module, name, _wrapped(switch, stage == "confirmation"))
        _buttons(panel)["Commit and push to PR #43"].click()
    await _until(lambda: not panel._shipping)
    assert len(seen) == 1
    assert bool(state.shipped.get("commit")) == (stage != "confirmation")
    assert not state.shipped.get("pushed")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "bytes", "approval"])
async def test_policy_save_revalidates_template_and_retires_actions(
    qtbot, project, monkeypatch, change
):
    from polyglot_ai.ui.panels import chat_loop_ship as ui
    from polyglot_ai.core.review import env_template
    from PyQt6.QtWidgets import QDialogButtonBox

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch)
    name = ".env.example"
    data = b"POSTGRES_PASSWORD=changeme\n"

    def approve(content):
        (project / name).write_bytes(content)
        state.approved[name] = ui.ship.manifest_fingerprint(
            [0, "template", ui.ship._template_digest(content), env_template.validate(content)]
        )

    approve(data)
    await ui.show_card(panel, state, included=(name,))
    old = panel._publication_status
    buttons = panel._publication_buttons[:]
    dialog = ui.edit_policy(panel, target="github.com/team/other")
    if change == "bytes":
        (project / name).write_bytes(data + b"PORT=3333\n")
    if change == "approval":
        approve(data + b"PORT=4444\n")
    dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()
    await _until(lambda: panel._publication_status not in (None, old))
    assert (name in panel._publication_status.approved) == (change == "none")
    for button in buttons:
        assert not button.isEnabled() and button.shortcut().isEmpty()
    previous = panel._publication_buttons[:]
    await ui.show_card(panel, state)
    assert all(not b.isEnabled() and "replaced" in b.toolTip() for b in previous)
    assert (name in panel._publication_status.approved) == (change == "none")
    assert not seen


@pytest.mark.asyncio
@pytest.mark.parametrize("lab", [False, True])
async def test_policy_request_selector_isolates_status_and_recovery(
    qtbot, project, monkeypatch, lab
):
    from types import SimpleNamespace
    from PyQt6.QtGui import QDesktopServices
    from PyQt6.QtWidgets import QComboBox, QLabel, QPlainTextEdit
    from polyglot_ai.ui.panels import chat_loop_ship as ui, chat_merge, chat_pr_review
    from polyglot_ai.core.review.pr import merge_gate

    panel, _, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    repo = "code.example.org/team/app"
    path = "-/merge_requests" if lab else "pull"

    def make(i, actor, ci):
        url = f"https://{repo}/{path}/{i}"
        head = str(i) * 40
        review = SimpleNamespace(
            pr=SimpleNamespace(url=url, head=head, title=f"Work {i}"),
            depth="standard",
            gaps=lambda: [],
        )
        card = chat_merge.Card(panel, url, head, review=review)
        card.timer.stop()
        card.snapshot = merge_gate.Status(
            url,
            actor,
            "id",
            "open",
            "feature",
            head,
            "main",
            "b" * 40,
            ci,
            "approved",
            ("merge",),
            (),
            False,
            False,
            approvals=i,
        )
        card.status_checked_at = ui.datetime.now(ui.timezone.utc)
        monkeypatch.setattr(card, "readiness", lambda policy: policy.remote_checks(card.snapshot))
        return card

    first = make(1, "alice", "success")
    second = make(2, "bob", "pending")
    opened = []
    reviews = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))
    monkeypatch.setattr(
        chat_pr_review, "begin", lambda panel, url, depth, again: reviews.append((url, again))
    )
    dialog = ui.edit_policy(panel, target=repo, card=first)
    selector = dialog.findChild(QComboBox, "policyRequest")
    summary = dialog.findChild(QLabel, "policySummary")
    assert "Work 1" in selector.currentText() and "@alice" in summary.text()
    groups = dialog.findChild(QPlainTextEdit)
    groups.setPlainText("QA: sam")
    selector.setCurrentIndex(
        next(i for i in range(selector.count()) if "Work 2" in selector.itemText(i))
    )
    assert "CI pending" in summary.text() and "@bob" in summary.text()
    assert "@alice" not in summary.text() and first.url not in summary.text()
    assert "Independent approvals · 2" in summary.text() and "222222222222" in summary.text()
    assert groups.toPlainText() == "QA: sam"
    for label in ("View checks", "View reviewers", "Review full MR" if lab else "Review full PR"):
        next(b for b in dialog.findChildren(QPushButton) if b.text() == label).click()
    assert opened == [second.url + ("/pipelines" if lab else "/checks"), second.url]
    assert reviews == [(second.url, False)]
    selector.setCurrentIndex(0)
    assert "@bob" not in summary.text() and "Select a request" in summary.text()
    dialog.reject()


@pytest.mark.asyncio
async def test_policy_recovery_actions_refresh_and_show_safe_remotes(qtbot, project, monkeypatch):
    from datetime import timedelta
    from PyQt6.QtWidgets import QLabel, QMessageBox
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _bound_fork(qtbot, project, monkeypatch)
    await ui.show_card(panel, state)
    old = panel._publication_status
    old_buttons = panel._publication_buttons[:]
    old.created -= timedelta(minutes=6)
    dialog = ui.edit_policy(panel)
    summary = dialog.findChild(QLabel, "policySummary")

    def button(label):
        return next(b for b in dialog.findChildren(QPushButton) if b.text() == label)

    assert "Preview expired" in summary.text()
    button("Refresh destination").click()
    await _until(lambda: "Local commit · Available" in summary.text())
    assert all(not b.isEnabled() and b.shortcut().isEmpty() for b in old_buttons)
    assert not state.shipped
    (project / "src/upload.py").write_text("changed")
    current = panel._publication_status
    button("Refresh destination").click()
    await _until(
        lambda: panel._publication_status is not current and "Review required" in summary.text()
    )
    assert not button("Review changes").isHidden()
    changes = []
    monkeypatch.setattr(
        panel.window(), "show_changes", lambda arg: changes.append(arg), raising=False
    )
    button("Review changes").click()
    assert changes == [None]
    seen = []
    monkeypatch.setattr(QMessageBox, "information", lambda parent, title, text: seen.append(text))
    _git(project, "remote", "set-url", "upstream", "https://fake:private@example.org/team/app.git")
    button("View Git remotes").click()
    assert "private" not in seen[0] and "example.org/team/app" in seen[0]
    assert "Reviewed destination · github.com/team/app" in seen[0]
    dialog.reject()


@pytest.mark.asyncio
async def test_a_background_fetch_doesnt_pause_a_local_commit(qtbot, project, monkeypatch):
    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    other = project.parent / "teammate"
    _git(project.parent, "clone", "-q", str(project.parent / "remote.git"), str(other))
    identity = ("-c", "user.name=Teammate", "-c", "user.email=teammate@example.com")
    _git(other, *identity, "commit", "--allow-empty", "-qm", "theirs")
    _git(other, "push", "-q")
    _git(project, "fetch", "-q")
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping)
    assert seen and state.shipped["commit"]


@pytest.mark.asyncio
async def test_a_changed_checkout_brings_a_fresh_card(qtbot, project, monkeypatch):
    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch)
    _git(project, "commit", "--allow-empty", "-qm", "mine")
    old = _buttons(panel)["Commit"]
    old.click()
    await _until(lambda: _buttons(panel).get("Commit", old) is not old)
    assert not seen and "Checkout changed" in " ".join(_texts(panel))
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping)
    assert seen and state.shipped["commit"]


@pytest.mark.asyncio
async def test_first_push_to_an_empty_repository(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _seen = await _ready_to_ship(qtbot, project, monkeypatch)
    bare = project.parent / "empty.git"
    _git(project.parent, "init", "-q", "--bare", str(bare))
    _git(project, "remote", "add", "origin", str(bare))
    branch = _git(project, "branch", "--show-current").strip()
    ui.set_project_mode(panel, "team")
    await ui.show_card(panel, state)
    assert "Loop → After approval" in _texts(panel)[-2] and "Commit and push" not in _buttons(panel)
    ui.set_project_mode(panel, None)
    await ui.show_card(panel, state)
    assert "still empty" in _texts(panel)[-1]
    _buttons(panel)[f"Straight to {branch}: I work alone"].click()
    await _until(lambda: "Commit and push" in _buttons(panel))
    _buttons(panel)["Commit and push"].click()
    await _until(lambda: not panel._shipping)
    assert _git(bare, "rev-parse", branch).strip() == state.shipped["commit"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["older version", "no remote", "pushed by hand"])
async def test_a_finished_commit_isnt_called_paused(qtbot, project, monkeypatch, case):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch, remote=case != "no remote")
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping and state.shipped.get("commit"))
    await _until(lambda: case == "no remote" or "Push" in _buttons(panel))
    if case == "older version":
        for name in ("checkout", "remote_id", "remote", "target_id"):
            state.shipped.pop(name)
    else:
        _git(project, "commit", "--allow-empty", "-qm", "later")
    if case == "pushed by hand":
        _git(project, "push", "-q")
    before = _texts(panel)
    await ui.show_card(panel, state)
    assert _texts(panel) == before


@pytest.mark.asyncio
async def test_saving_a_policy_without_files_says_nothing_about_secrets(
    qtbot, project, monkeypatch
):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    state.approved = {}
    ui.save_preferences(panel, {ui.mode_key(panel): "team"})
    await asyncio.sleep(0.3)
    assert "look like secrets" not in " ".join(_texts(panel))


@pytest.mark.asyncio
async def test_a_file_changed_behind_the_window_leaves_usable_buttons(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    confirm = ui.confirm

    async def edited(*args, **kwargs):
        plan = await confirm(*args, **kwargs)
        (project / "src/upload.py").write_text("retries = 9\n")
        return plan

    monkeypatch.setattr(ui, "confirm", edited)
    old = _buttons(panel)["Commit"]
    old.click()
    await _until(lambda: _buttons(panel).get("Commit", old) is not old)
    assert "changed since the review" in " ".join(_texts(panel)) and not state.shipped
    assert _buttons(panel)["Commit"].isEnabled()


@pytest.mark.asyncio
async def test_policy_background_fetch_preserves_fork_probe_watcher_and_save(
    qtbot, project, monkeypatch
):
    from dataclasses import replace
    from PyQt6.QtWidgets import QLabel, QDialogButtonBox
    from PyQt6.QtCore import QTimer
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _bound_fork(qtbot, project, monkeypatch)
    read = ui.ship.read_facts
    count = [0]

    def fetch(root, *, fork=False):
        count[0] += 1
        return replace(read(root, fork=fork), ahead=count[0], behind=count[0] + 1)

    monkeypatch.setattr(ui.ship, "read_facts", fetch)
    which = ui.shutil.which
    monkeypatch.setattr(ui.shutil, "which", lambda cmd: which(cmd) if cmd == "ssh" else cmd)
    await ui.show_card(panel, state)
    assert ui.ship.PUSH_PR in panel._publication_status.routes
    dialog = ui.edit_policy(panel)
    status = dialog.findChild(QLabel, "providerStatus")
    summary = dialog.findChild(QLabel, "policySummary")

    def button(label):
        return next(b for b in dialog.findChildren(QPushButton) if b.text() == label)

    await _until(lambda: button("Refresh all").isEnabled())
    button("Check connection").click()
    await _until(lambda: "write access verified" in status.text())
    dialog.findChild(QTimer, "policyWatcher").timeout.emit()
    await _until(lambda: button("Refresh all").isEnabled())
    assert "Checkout changed" not in summary.text()
    assert "write access verified" in status.text()
    dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()
    assert not dialog.isVisible()
    await _until(lambda: panel._publication_status is not None)


@pytest.mark.parametrize("host", ["bitbucket.org", "codeberg.org"])
def test_git_only_policy_and_pr_commands_do_not_assume_github(qtbot, project, monkeypatch, host):
    from PyQt6.QtWidgets import QLabel, QComboBox
    from polyglot_ai.ui.panels import chat_loop_ship as ui, chat_pr_review as pr

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    _git(project, "remote", "add", "origin", f"https://{host}/team/app.git")
    monkeypatch.setattr(ui.shutil, "which", lambda cmd: cmd)
    monkeypatch.setattr(pr, "begin", lambda *a, **k: pytest.fail("unexpected review"))
    monkeypatch.setattr(pr, "show_open", lambda *a, **k: pytest.fail("unexpected provider lookup"))
    for command in ("list", "42"):
        pr.handle_pr_command(panel, command)
    assert "Git-only destination" in " ".join(_texts(panel))
    dialog = ui.edit_policy(panel)
    summary = dialog.findChild(QLabel, "policySummary")
    assert "Provider · Git only" in summary.text()
    buttons = {b.text(): b for b in dialog.findChildren(QPushButton)}
    assert "View repository" in buttons and not buttons["Check connection"].isEnabled()
    dialog.findChild(QComboBox, "repositoryProvider").setCurrentText("GitHub")
    assert "Provider · GitHub" in summary.text() and buttons["Check connection"].isEnabled()
    dialog.reject()


@pytest.mark.asyncio
async def test_unread_ssh_settings_dont_say_the_checkout_changed(qtbot, project, monkeypatch):
    from dataclasses import replace
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    read = ui.ship.read_facts
    unread = [True]

    def facts(*args, **options):
        found = read(*args, **options)
        if not unread[0]:
            return found
        return replace(found, remote_id="0" * 64, push_problem=ui.ship.SSH_UNREAD)

    monkeypatch.setattr(ui.ship, "read_facts", facts)
    old = _buttons(panel)["Commit"]
    old.click()
    await _until(lambda: _buttons(panel).get("Commit", old) is not old)
    said = " ".join(_texts(panel))
    assert "read the SSH settings" in said and "Checkout changed" not in said and not seen
    unread[0] = False
    await ui.show_card(panel, state)
    assert "Commit and push" in _buttons(panel)


@pytest.mark.asyncio
async def test_local_commit_during_persistent_ssh_outage(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch)
    _git(project, "remote", "add", "origin", "git@github.com:me/app.git")
    monkeypatch.setattr(ui.ship, "_ssh_host", lambda *_, **kwargs: None)
    await ui.show_card(panel, state)
    assert "You can still commit locally" in " ".join(_texts(panel))
    assert "Commit and push" not in _buttons(panel)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping)
    assert seen and not state.shipped.get("pushed")
    assert state.shipped["commit"] == _git(project, "rev-parse", "HEAD").strip()
    assert "Committed" in " ".join(_texts(panel))


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["watch", "save", "refresh"])
async def test_policy_ssh_outage_and_recovery(qtbot, project, monkeypatch, trigger):
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QLabel, QDialogButtonBox
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._save_setting = panel._settings_for_test.__setitem__
    _git(project, "remote", "add", "origin", "git@github.com:me/app.git")
    endpoint = ("github.com", "git", "22")
    monkeypatch.setattr(ui.ship, "_ssh_host", lambda *_, **kwargs: endpoint)
    which = ui.shutil.which
    monkeypatch.setattr(
        ui.shutil, "which", lambda cmd: None if cmd in ("gh", "glab") else which(cmd)
    )
    dialog = ui.edit_policy(panel)
    status = dialog.findChild(QLabel, "providerStatus")
    summary = dialog.findChild(QLabel, "policySummary")
    save = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save)
    refresh = next(b for b in dialog.findChildren(QPushButton) if b.text() == "Refresh all")
    endpoint = None
    if trigger == "watch":
        dialog.findChild(QTimer, "policyWatcher").timeout.emit()
    elif trigger == "save":
        save.click()
    else:
        refresh.click()
    await _until(lambda: ui.ship.SSH_UNREAD in status.text())
    assert ui.ship.SSH_UNREAD in summary.text() and not save.isEnabled()
    assert "Checkout changed" not in summary.text() and "Local push" not in summary.text()
    endpoint = ("github.com", "git", "22")
    refresh.click()
    await _until(lambda: save.isEnabled() and "Git destination checked" in summary.text())
    assert not any(ui.ship.SSH_UNREAD in label.text() for label in dialog.findChildren(QLabel))
    save.click()
    assert not dialog.isVisible()


@pytest.mark.asyncio
async def test_legacy_pr_card_saves_pinned_ssh_destination(qtbot, project, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from polyglot_ai.core.review.pr import workspace
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _bound_fork(qtbot, project, monkeypatch)
    endpoint = ("github.com", "git", "22")
    monkeypatch.setattr(ui.ship, "_ssh_host", lambda *_, **kwargs: endpoint)
    facts = ui.ship.read_facts(project)
    state.pr_checkout["remote_id"] = facts.legacy_remote_id
    state.pr_scope = {}
    save = AsyncMock()
    panel._current_conversation.id = 42
    panel._db = SimpleNamespace(set_review_loop=save)
    await ui.show_card(panel, state)
    save.assert_awaited_once()
    restored = type(state).from_json(save.await_args.args[1])
    assert restored.pr_checkout["remote_id"] == facts.remote_id != facts.legacy_remote_id
    endpoint = ("github.com", "git", "2222")
    assert "Restore the original" in workspace.checkout_problem(project, restored.pr_checkout)


@pytest.mark.asyncio
async def test_active_fork_policy_keeps_upstream_ssh_diagnostic(qtbot, project, monkeypatch):
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QLabel
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _bound_fork(qtbot, project, monkeypatch)
    _git(project, "remote", "set-url", "upstream", "git@team-alias:team/app.git")
    offline = False
    monkeypatch.setattr(
        ui.ship,
        "_ssh_host",
        lambda host, *_, **kwargs: (
            None if offline and host == "team-alias" else ("github.com", "git", "22")
        ),
    )
    await ui.show_card(panel, state)
    dialog = ui.edit_policy(panel)
    summary = dialog.findChild(QLabel, "policySummary")
    await _until(lambda: "Local commit · Available" in summary.text())
    offline = True
    dialog.findChild(QTimer, "policyWatcher").timeout.emit()
    await _until(lambda: ui.ship.SSH_UNREAD in summary.text())
    assert "Checkout changed" not in summary.text()
    dialog.reject()
    await ui.show_card(panel, state)
    assert ui.ship.SSH_UNREAD in " ".join(_texts(panel))
    assert "Fork upstream does not match" not in " ".join(_texts(panel))


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "remote", "after_preview"])
async def test_confirm_recovered_destination_before_publishing(qtbot, project, monkeypatch, change):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, seen = await _ready_to_ship(qtbot, project, monkeypatch)
    # The recovered hosted destination requires local checks.
    _release_ready(state)
    _git(project, "remote", "add", "origin", "git@work:me/app.git")
    endpoint = None
    monkeypatch.setattr(ui.ship, "_ssh_host", lambda *_, **kwargs: endpoint)
    previews = []
    pushes = []

    def advertised(*args, **kwargs):
        previews.append(args)
        return branch, {branch: parent}

    monkeypatch.setattr(ui.publication, "advertised", advertised)
    monkeypatch.setattr(ui.ship, "push", lambda *args, **kw: pushes.append(kw["sha"]))
    await ui.show_card(panel, state)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping and "Refresh destination" in _buttons(panel))
    saved = panel._saved_loop = LoopState.from_json(state.to_json())
    parent, branch = saved.shipped["parent"], saved.shipped["branch"]
    assert saved.shipped["unverified_destination"] and not saved.shipped["remote_id"]
    await ui.show_card(panel, saved)
    if change == "remote":
        _git(project, "remote", "set-url", "origin", "git@other:me/app.git")
    endpoint = ("github.com", "git", "22")
    _buttons(panel)["Refresh destination"].click()
    if change == "remote":
        await _until(lambda: "Restore the original" in " ".join(_texts(panel)))
        assert "Confirm destination" not in _buttons(panel) and not previews
        return
    await _until(lambda: "Confirm destination" in _buttons(panel))
    assert "github.com/me/app" in " ".join(_texts(panel))
    assert not previews and not pushes and "Push" not in _buttons(panel)
    if change == "after_preview":
        endpoint = ("github.com", "git", "2222")
    _buttons(panel)["Confirm destination"].click()
    if change == "after_preview":
        await _until(lambda: "github.com:2222" in " ".join(_texts(panel)))
        assert saved.shipped["unverified_destination"] and not previews and not pushes
        return
    await _until(lambda: "Push" in _buttons(panel))
    assert "unverified_destination" not in saved.shipped and not pushes
    _buttons(panel)["Push"].click()
    await _until(lambda: not panel._shipping)
    assert pushes == [saved.shipped["commit"]] and len(seen) == 2
    assert _git(project, "rev-list", "--count", "HEAD").strip() == "2"


def test_policy_opens_during_ssh_outage_and_recovers(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QLabel, QDialogButtonBox
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._save_setting = panel._settings_for_test.__setitem__
    _git(project, "remote", "add", "origin", "git@work:me/app.git")
    endpoint = None
    monkeypatch.setattr(ui.ship, "_ssh_host", lambda *_, **kwargs: endpoint)
    dialog = ui.edit_policy(panel)
    assert ui.ship.SSH_UNREAD in dialog.findChild(QLabel, "providerStatus").text()
    assert (
        not dialog.findChild(QDialogButtonBox)
        .button(QDialogButtonBox.StandardButton.Save)
        .isEnabled()
    )
    refresh = next(b for b in dialog.findChildren(QPushButton) if b.text() == "Refresh all")
    refresh.click()
    assert dialog.isVisible()
    endpoint = ("github.com", "git", "22")
    refresh.click()
    recovered = next(d for d in panel.findChildren(ui._PolicyDialog) if d.isVisible())
    assert "github.com/me/app" in recovered.findChild(QLabel, "policySummary").text()
    assert (
        recovered.findChild(QDialogButtonBox)
        .button(QDialogButtonBox.StandardButton.Save)
        .isEnabled()
    )
    recovered.reject()


@pytest.mark.parametrize("choice", ["approve", "cancel", "edited", "destination"])
def test_policy_config_trust_before_ssh(qtbot, project, monkeypatch, choice):
    from PyQt6.QtWidgets import QMessageBox, QLabel
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    config = project.parent / "work config"
    config.write_text("Host work\n  HostName github.com\n")
    _git(project, "remote", "add", "origin", "git@work:me/app.git")
    _git(project, "config", "core.sshCommand", f'ssh -F "{config.as_posix()}"')
    calls = []

    def host(*args, **kwargs):
        calls.append(kwargs)
        return ("github.com", "git", "22")

    def prompt(box):
        assert config.as_posix() in box.text()
        assert box.defaultButton() == box.button(QMessageBox.StandardButton.Cancel)
        if choice == "destination":
            _git(project, "remote", "set-url", "origin", "git@work:other/app.git")
        if choice == "edited":
            config.write_text("Host work\n  HostName gitlab.com\n")
        if choice != "cancel":
            button = next(b for b in box.buttons() if b.text() == "Trust for this session")
            box.clickedButton = lambda: button
        return 0

    monkeypatch.setattr(ui.ship, "_ssh_host", host)
    monkeypatch.setattr(QMessageBox, "exec", prompt)
    dialog = ui.edit_policy(panel)
    assert not calls
    next(b for b in dialog.findChildren(QPushButton) if "Review SSH" in b.text()).click()
    active = next(d for d in panel.findChildren(ui._PolicyDialog) if d.isVisible())
    if choice == "approve":
        assert calls and "github.com/me/app" in active.findChild(QLabel, "policySummary").text()
    else:
        assert not calls and ui.ship.SSH_TRUST in active.findChild(QLabel, "providerStatus").text()
    active.reject()


@pytest.mark.asyncio
async def test_bound_https_fork_with_trusted_ssh_upstream(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _bound_fork(qtbot, project, monkeypatch)
    _git(project, "remote", "set-url", "origin", "https://github.com/alice/app.git")
    _git(project, "remote", "set-url", "upstream", "git@team:team/app.git")
    config = project.parent / "team"
    config.write_text("Host team\n  HostName github.com\n")
    _git(project, "config", "core.sshCommand", f'ssh -F "{config.as_posix()}"')
    pending = ui.ship.read_facts(project, fork=True)
    assert pending.push_problem == ui.ship.SSH_TRUST
    ui.ship.ssh_trust.approve(pending.ssh_request)
    await ui.show_card(panel, state)
    assert ui.ship.PUSH_PR in panel._publication_status.routes
    config.write_text("Host team\n  HostName gitlab.com\n")
    await ui.show_card(panel, state)
    assert ui.ship.PUSH_PR not in panel._publication_status.routes
    assert ui.ship.SSH_TRUST in " ".join(_texts(panel))


def test_policy_open_before_remote_added_requires_trust(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QDialogButtonBox, QLabel
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._save_setting = lambda *args: pytest.fail("stale policy saved")
    dialog = ui.edit_policy(panel)
    _git(project, "remote", "add", "origin", "git@work:me/app.git")
    config = project.parent / "config"
    config.write_text("Host work\n  HostName github.com\n")
    _git(project, "config", "core.sshCommand", f'ssh -F "{config.as_posix()}"')
    save = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save)
    save.click()
    assert dialog.isVisible() and not save.isEnabled()
    assert any(ui.ship.SSH_TRUST in label.text() for label in dialog.findChildren(QLabel))
    assert any("Review SSH" in b.text() and b.isVisible() for b in dialog.findChildren(QPushButton))
    dialog.reject()


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
async def test_policy_preserves_local_draft_across_destination_refresh(
    qtbot, project, monkeypatch, existing
):
    from PyQt6.QtWidgets import QDialogButtonBox, QLineEdit, QCheckBox, QMessageBox
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    panel._save_setting = lambda *_: pytest.fail("draft persisted without confirmation")
    if existing:
        _git(project, "remote", "add", "origin", "https://github.com/me/old.git")
    dialog = ui.edit_policy(panel)

    def setting(parent, text):
        return next(b for b in parent.findChildren(QCheckBox) if text in b.text())

    def prefix(parent):
        return next(b for b in parent.findChildren(QLineEdit) if "[tasks]" in b.placeholderText())

    prefix(dialog).setText("draft-prefix")
    cleanup = setting(dialog, "branch cleanup")
    wanted = not cleanup.isChecked()
    cleanup.setChecked(wanted)
    _git(
        project,
        "remote",
        "set-url" if existing else "add",
        "origin",
        "https://github.com/me/new.git",
    )
    dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()
    if existing:
        rule = setting(dialog, "Require passing local checks")
        default = rule.isChecked()
        rule.setChecked(not default)
        refresh = next(b for b in dialog.findChildren(QPushButton) if b.text() == "Refresh all")
        monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Cancel)
        refresh.click()
        await _until(refresh.isEnabled)
        assert dialog.isVisible() and rule.isChecked() != default
        monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Discard)
        refresh.click()
        await _until(lambda: not dialog.isVisible())
    else:
        next(
            b for b in dialog.findChildren(QPushButton) if b.text().startswith("Refresh repository")
        ).click()
    new = next(d for d in panel.findChildren(ui._PolicyDialog) if d.isVisible())
    assert prefix(new).text() == "draft-prefix"
    assert setting(new, "branch cleanup").isChecked() == wanted
    if existing:
        assert setting(new, "Require passing local checks").isChecked() == default
    new.reject()


def test_repeated_reads_distinguish_identical_and_changed_results():
    from types import SimpleNamespace

    state = SimpleNamespace(repeated_reads=0, identical_reads=0, changed_reads=0)
    loop = SimpleNamespace(state=state, _reads=set(), _read_digests={})
    for result in ("first", "first", "changed"):
        chat_review_loop.ReviewLoop._count_read(
            loop, "builder", "file_read", {"path": "a.py"}, result
        )
    assert (state.repeated_reads, state.identical_reads, state.changed_reads) == (2, 1, 1)
    assert "first" not in str(loop._read_digests)


@pytest.mark.asyncio
async def test_clean_copy_check_is_opt_in_and_recorded(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QInputDialog
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping)
    sha = state.shipped["commit"]
    calls = []

    async def check(root, revision, command, current):
        assert current() and revision == sha
        calls.append(command)
        return "failed"

    monkeypatch.setattr(ui.published, "clean_check", check)
    _buttons(panel)["Verify local commit…"].click()
    dialog = panel.findChild(QInputDialog)
    assert not calls
    dialog.setTextValue("python setup.py")
    dialog.accept()
    await _until(lambda: state.shipped.get("install_sha") == sha)
    assert calls == ["python setup.py"]
    assert "Merge readiness · Blocked" in chat_review_loop.report(state, {})
    assert "python setup.py" not in state.to_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [None, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18])
async def test_reopened_excluded_setup_template_blocks_merge(qtbot, project, monkeypatch, stale):
    from polyglot_ai.ui.panels import chat_loop_ship as ui, chat_merge
    from types import SimpleNamespace

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    setup = project / "setup.py"
    setup.write_text('open(".env.example")')
    state.approved["setup.py"] = ui.ship.fingerprint(project, "setup.py")
    state.approved[".env.example"] = [0, "private", "template", "withheld"]
    await ui.show_card(panel, state)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping)
    assert "setup.py" in state.shipped["missing_inputs"]
    if stale:
        state.shipped.update(setup_scan=stale, missing_inputs="")
        assert "pending" in ui.published.blocker(state.shipped)
    else:
        for key in ("snapshot_sha", "setup_check", "missing_inputs"):
            del state.shipped[key]
    loaded = panel._saved_loop = LoopState.from_json(state.to_json())
    ui.offer(panel, loaded)
    await _until(lambda: bool(loaded.shipped.get("missing_inputs")))
    assert loaded.shipped["setup_scan"] == ui.published.SETUP_SCAN
    assert "Resolve excluded files…" in _buttons(panel)
    stub = SimpleNamespace(state=loaded, snapshot=None)
    checks = chat_merge.Card.readiness(stub, ui.policy(panel))
    assert "setup.py" in dict(checks)["Published commit"]
    assert "Merge readiness · Blocked" in chat_review_loop.report(loaded, {})


@pytest.mark.parametrize("changed", [True, False])
def test_reviewer_prompt_survives_poll_and_checks_revision(qtbot, changed):
    from types import SimpleNamespace
    from PyQt6.QtWidgets import QWidget
    from polyglot_ai.ui.panels.chat_merge import Card

    card = QWidget()
    qtbot.addWidget(card)
    card.current = lambda: True
    card.busy = False
    card.panel = SimpleNamespace(_workflow_running=False, _streaming=False)
    card.snapshot = SimpleNamespace(author="sam", head="a", ci="pending")
    calls = []
    card._continue_manage = lambda s, n: calls.append((s, n))
    Card.manage(card, True)
    dialog = card._reviewer_prompt
    dialog.setTextValue("alex, jo")
    card.snapshot = None
    card.busy = True
    dialog.action.click()
    assert dialog.isVisible() and not calls and dialog.textValue() == "alex, jo"
    card.busy = False
    card.snapshot = SimpleNamespace(author="sam", head="b" if changed else "a", ci="passed")
    dialog.revalidate()
    if changed:
        assert "changed" in dialog.labelText() and not dialog.action.isEnabled()
        assert dialog.textValue() == "alex, jo"
        dialog.reject()
    else:
        dialog.action.click()
        assert calls == [(card.snapshot, ("alex", "jo"))]


@pytest.mark.asyncio
@pytest.mark.parametrize("auto", [False, True])
async def test_full_review_rechecks_saved_blocker_before_merge(db, monkeypatch, auto):
    from types import SimpleNamespace as NS
    from polyglot_ai.ui.panels.chat_merge import Card, merge_gate

    url = "https://github.com/me/app/pull/42"
    panel = NS(_db=db, _saved_loop=None, _shipping=True, _workflow_running=True)
    review = NS(
        pr=NS(url=url, head="abc", base="main"),
        freshness="current",
        evidence_checks=lambda: [],
        gaps=lambda: [],
        evidence_problems=lambda: [],
        findings=[],
    )
    messages = []
    card = NS(
        panel=panel,
        review=review,
        state=None,
        url=url,
        head="abc",
        current=lambda: True,
        snapshot=None,
        label=NS(setText=messages.append),
        controls=lambda: None,
    )
    card.refresh_publication = lambda: Card.refresh_publication(card)
    card.snapshot = NS(target="main")
    card.local_problem = lambda: next(
        (
            err
            for _, err in Card.readiness(card, NS(partial=False, remote_checks=lambda _: []))
            if err
        ),
        "",
    )
    await card.refresh_publication()
    assert not card.local_problem()
    conv = await db.create_conversation("old", "model")
    await db.set_review_loop(
        conv,
        json.dumps(
            dict(shipped=dict(pr=url, commit="abc", install_sha="abc", install_result="failed"))
        ),
    )
    monkeypatch.setattr(
        merge_gate, "submit", lambda *a, **kw: pytest.fail("blocked request submitted")
    )
    await Card.submit(card, card.snapshot, "merge", auto)
    assert "failed" in messages[-1]


@pytest.mark.asyncio
async def test_orphan_retry_matches_project_revision_and_command(db, monkeypatch, tmp_path):
    from types import SimpleNamespace as NS
    from polyglot_ai.ui.panels.chat_merge import Card, published
    from polyglot_ai.core.review.loop import LoopState, LoopConfig

    url = "https://github.com/acme/app/pull/42"
    head = "a" * 40
    state = LoopState(LoopConfig(), "task", project_key="project")
    state.shipped = dict(
        pr=url,
        commit=head,
        snapshot_sha=head,
        setup_check="checked",
        setup_scan=published.SETUP_SCAN,
    )
    for command in ("setup", "lint"):
        published.record_check(state.shipped, head, command, "failed")
    origin = await db.create_conversation("original", "m")
    await db.set_review_loop(origin, state.to_json())
    assert not await db.orphan_checks(url, head, "project")
    await db.delete_conversation(origin)
    assert await db.orphan_checks(url, head, "project")
    assert not await db.orphan_checks(url, head, "other")
    assert not await db.orphan_checks(url, "b" * 40, "project")
    calls = []

    async def check(root, sha, cmd, current):
        assert current() and sha == head and root == tmp_path
        calls.append(cmd)
        return "failed" if len(calls) == 1 else "passed"

    monkeypatch.setattr(published, "clean_check", check)
    panel = NS(
        _db=db,
        _context_key=lambda root: "project",
        _shipping=False,
        _workflow_running=False,
        _streaming=False,
        _add_system_message=lambda msg: None,
    )
    card = NS(
        panel=panel,
        project=tmp_path,
        url=url,
        head=head,
        snapshot=NS(head=head),
        busy=False,
        current=lambda: True,
        controls=lambda: None,
        reload=lambda: None,
    )
    for command in ("unknown", "setup", "setup"):
        await Card.retry_orphan(card, command)
        assert await db.publication_problem(url, head)
    await Card.retry_orphan(card, "lint")
    assert calls == ["setup", "setup", "lint"]
    assert not await db.publication_problem(url, head)


@pytest.mark.asyncio
async def test_direct_push_stops_after_commit_inspection(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    monkeypatch.setattr(
        ui.published,
        "inspect_commit",
        lambda root, sha, excluded: dict(
            snapshot_sha=sha, setup_check="checked", missing_inputs=".env.example"
        ),
    )
    monkeypatch.setattr(ui.ship, "push", lambda *a, **k: pytest.fail("must stay local"))
    _buttons(panel)["Commit and push"].click()
    await _until(lambda: not panel._shipping)
    assert state.shipped["commit"] and not state.shipped.get("pushed")
    assert "Default branch publication blocked" in " ".join(_texts(panel))


@pytest.mark.asyncio
async def test_release_rechecks_verification_after_offer(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    (project / "RELEASING.md").write_text("Release steps")
    _git(project, "add", "RELEASING.md")
    _git(project, "commit", "-qm", "Release instructions")
    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    _release_ready(state)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping)
    monkeypatch.setattr(panel, "_start_stream_task", lambda: pytest.fail("must not release"))
    ui.published.record_check(state.shipped, state.shipped["commit"], "setup", "failed")
    _buttons(panel)["Release…"].click()
    assert not panel._shipping and not state.shipped.get("release")


@pytest.mark.asyncio
async def test_direct_confirmation_expires_on_evidence_change(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    original = ui.confirm
    before = _git(project, "rev-parse", "HEAD")

    async def changed(*args, **kwargs):
        plan = await original(*args, **kwargs)
        state.checks_waived = state.last_tree
        return plan

    monkeypatch.setattr(ui, "confirm", changed)
    _buttons(panel)["Commit and push"].click()
    await _until(lambda: "Verification changed" in " ".join(_texts(panel)))
    assert not state.shipped and before == _git(project, "rev-parse", "HEAD")


@pytest.mark.asyncio
async def test_clean_copy_recovery_refreshes_actions(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QInputDialog
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    (project / "RELEASING.md").write_text("Release the project.")
    _git(project, "add", "RELEASING.md")
    _git(project, "commit", "-qm", "Release instructions")
    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    _release_ready(state)
    _buttons(panel)["Commit"].click()
    await _until(lambda: "Release…" in _buttons(panel) and not panel._shipping)
    results = iter(["failed", "passed"])

    async def check(root, revision, command, current):
        return next(results)

    monkeypatch.setattr(ui.published, "clean_check", check)
    for passed in (False, True):
        _buttons(panel)["Verify local commit…"].click()
        dialog = next(d for d in panel.findChildren(QInputDialog) if d.isVisible())
        dialog.setTextValue("pytest")
        dialog.accept()
        await _until(
            lambda: (
                ("Release…" in _buttons(panel)) == passed and ("Push" in _buttons(panel)) == passed
            )
        )
        assert ("Merge readiness · Blocked" in panel._publication_report[1].content) != passed


@pytest.mark.asyncio
async def test_a_command_that_never_ran_is_not_held_against_the_commit(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QInputDialog
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping and "Verify local commit…" in _buttons(panel))
    _buttons(panel)["Verify local commit…"].click()
    dialog = next(d for d in panel.findChildren(QInputDialog) if d.isVisible())
    # A command the runner always refuses can't be submitted at all.
    dialog.setTextValue("pip install -e . && pytest")
    assert not dialog.action.isEnabled() and "can't run here" in dialog.labelText()
    dialog.accept()
    assert dialog.isVisible()
    # A program that doesn't exist never starts: nothing is recorded.
    dialog.setTextValue("polyglot-no-such-program --version")
    assert dialog.action.isEnabled()
    dialog.accept()
    await _until(lambda: any("Nothing ran and nothing was recorded" in t for t in _texts(panel)))
    await _until(lambda: not panel._shipping)
    assert "install_sha" not in state.shipped and not ui.published.blocker(state.shipped)
    assert "Merge readiness · Blocked" not in chat_review_loop.report(state, {})


@pytest.mark.asyncio
async def test_verification_buttons_are_replaced_not_stacked(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch, remote=True)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping and "Verify local commit…" in _buttons(panel))

    def verify():
        return [
            b.text()
            for b in panel.findChildren(QPushButton, "reviewLoopAction")
            if b.isEnabled() and b.text().startswith("Verify")
        ]

    assert verify() == ["Verify local commit…"]
    ui.offer(panel, state)
    await _until(lambda: not panel._shipping and "Push" in _buttons(panel))
    assert verify() == ["Verify local commit…"]
    _buttons(panel)["Push"].click()
    await _until(lambda: not panel._shipping and state.shipped.get("pushed"), timeout=10)
    assert verify() == ["Verify published commit…"]


@pytest.mark.asyncio
async def test_reopen_and_revalidate_unidentified_failure(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QInputDialog
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    (project / "RELEASING.md").write_text("Release steps.")
    _git(project, "add", "RELEASING.md")
    _git(project, "commit", "-qm", "Release instructions")
    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    _release_ready(state)
    _buttons(panel)["Commit"].click()
    await _until(lambda: "Release…" in _buttons(panel) and not panel._shipping)
    _buttons(panel)["Release…"].setEnabled(False)
    state.shipped.update(install_sha=state.shipped["commit"], install_result="failed")
    saved = type(state).from_json(state.to_json())
    panel._saved_loop = saved
    ui.offer(panel, saved)
    assert "Release…" not in _buttons(panel)

    async def check(root, revision, command, current):
        assert current() and command == "pytest"
        return "passed"

    monkeypatch.setattr(ui.published, "clean_check", check)
    _buttons(panel)["Revalidate earlier failure…"].click()
    dialog = next(d for d in panel.findChildren(QInputDialog) if d.isVisible())
    assert "replacement" in dialog.labelText()
    dialog.setTextValue("pytest")
    dialog.accept()
    await _until(lambda: "Release…" in _buttons(panel))
    assert "Revalidate earlier failure…" not in _buttons(panel)
    assert not ui.published.blocker(saved.shipped)


@pytest.mark.asyncio
async def test_destination_can_require_local_checks_for_optional_loop(qtbot, project, monkeypatch):
    from types import SimpleNamespace
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    preview = SimpleNamespace(target="github.com/acme/repo")
    assert not state.config.require_checks and not state.checks
    panel._save_setting(ui.repo_key(preview.target) + ".rules", {"local": True})
    assert "Local checks" in ui._direct_problem(panel, state, preview, before=True)
    _release_ready(state)
    assert not ui._direct_problem(panel, state, preview, before=True)


@pytest.mark.asyncio
async def test_copy_failure_keeps_prior_verification_evidence(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QInputDialog
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping and "Verify local commit…" in _buttons(panel))
    record = state.shipped
    ui.published.record_check(record, record["commit"], "pytest", "failed")
    previous = record.copy()

    def cannot_write(*args):
        raise OSError("disk full")

    monkeypatch.setattr(ui.published, "_export", cannot_write)
    _buttons(panel)["Verify local commit…"].click()
    dialog = next(d for d in panel.findChildren(QInputDialog) if d.isVisible())
    dialog.setTextValue("python --version")
    dialog.accept()
    await _until(lambda: any("Could not prepare a temporary copy" in t for t in _texts(panel)))
    await _until(lambda: not panel._shipping)
    assert state.shipped == previous
    assert "failed" in ui.published.blocker(state.shipped)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "diagnostic", ["Error executing command: No such file", "No module named pytest"]
)
async def test_child_diagnostic_cannot_discard_failure(project, monkeypatch, diagnostic):
    from polyglot_ai.core.ai.tools.shell_tools import shell_exec
    from polyglot_ai.core.ai import tool_results

    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    (project / "pytest.py").write_text(f"print({diagnostic!r})\nraise SystemExit(1)\n")
    command = "python -m pytest tests/backend"
    output = await shell_exec(Sandbox(project), {"command": command})
    assert diagnostic in output and tool_results.command_outcome(output) == "failed"
    for result in (
        output,
        str(output),
        tool_results.restore(str(output), *tool_results.stored_status(output)),
    ):
        old = _coverage_check(command, result)
        assert not old["runner_missing"] and not old["passed"]
        other = _coverage_check("pytest tests/frontend")
        assert chat_review_loop.combine_checks([old, other]) == [old, other]


@pytest.mark.asyncio
async def test_real_start_error_survives_shell_and_saved_review(project, monkeypatch):
    from polyglot_ai.core.ai.tools.shell_tools import shell_exec
    from polyglot_ai.core.ai import tool_results
    from polyglot_ai.core.review.loop import LoopConfig

    monkeypatch.setenv("PATH", str(project))
    output = await shell_exec(Sandbox(project), {"command": "pytest tests/backend"})
    assert isinstance(output, CommandStartError)
    assert tool_results.command_outcome(output) == "start_error"
    old = _coverage_check("pytest tests/backend", output)
    state = LoopState(LoopConfig(), "task", checks=[old])
    other = _coverage_check("python -m pytest tests/backend")
    restored = LoopState.from_json(state.to_json()).checks
    assert len(chat_review_loop.combine_checks([*restored, _coverage_check("make test")])) == 2
    assert chat_review_loop.combine_checks([*restored, other]) == [other]
    old.pop("start_error")
    restored = LoopState.from_json(state.to_json()).checks
    assert not restored[0]["runner_missing"]
    assert len(chat_review_loop.combine_checks([*restored, other])) == 2


@pytest.mark.asyncio
async def test_inspection_failure_is_not_a_command_attempt(qtbot, project, monkeypatch):
    from PyQt6.QtWidgets import QInputDialog
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping and "Verify local commit…" in _buttons(panel))
    record = state.shipped
    original = ui.ship.verify_commit
    calls = []

    def unavailable(*args):
        raise ui.ship.ShipError("unavailable")

    async def run(root, sha, command, current):
        calls.append(command)
        return "passed"

    def submit(command):
        _buttons(panel)["Verify local commit…"].click()
        dialog = next(d for d in panel.findChildren(QInputDialog) if d.isVisible())
        dialog.setTextValue(command)
        dialog.accept()

    monkeypatch.setattr(ui.published, "clean_check", run)
    monkeypatch.setattr(ui.ship, "verify_commit", unavailable)
    submit("pytest")
    await _until(lambda: not panel._shipping and record.get("setup_check") == "incomplete")
    assert not calls and "install_result" not in record
    assert ui.published.blocker(record) == "Commit inspection incomplete"
    monkeypatch.setattr(ui.ship, "verify_commit", original)
    submit("python --version")
    await _until(lambda: not panel._shipping and record.get("install_result") == "passed")
    assert not ui.published.blocker(record) and calls == ["python --version"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reload", ["same", "already_loading", "detached", "replacement"])
async def test_clean_copy_result_stays_with_original_revision(
    qtbot, project, monkeypatch, db, reload
):
    from PyQt6.QtWidgets import QInputDialog
    from polyglot_ai.core.review import published

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping and "Verify local commit…" in _buttons(panel))
    conversation = panel._current_conversation
    conv_id = conversation.id = await db.create_conversation("Verification", state.builder_id)
    await db.set_review_loop(conv_id, state.to_json())
    panel._db = db
    started, finish = asyncio.Event(), asyncio.Event()

    async def check(*args):
        started.set()
        await finish.wait()
        return "failed"

    monkeypatch.setattr(published, "clean_check", check)
    if reload == "already_loading":
        waiting = asyncio.Event()

        async def delayed_get_messages(_):
            waiting.set()
            await started.wait()
            return []

        monkeypatch.setattr(db, "get_messages", delayed_get_messages)
        task = asyncio.create_task(panel._load_conversation(conv_id))
        await asyncio.wait_for(waiting.wait(), 3)

    _buttons(panel)["Verify local commit…"].click()
    dialog = next(d for d in panel.findChildren(QInputDialog) if d.isVisible())
    dialog.setTextValue("pytest")
    dialog.accept()
    await asyncio.wait_for(started.wait(), 5)
    try:
        if reload == "same":
            await panel._load_conversation(conv_id)
        elif reload == "already_loading":
            await task
        else:
            panel._current_conversation = Conversation(id=999, model=state.builder_id)
            if reload == "replacement":
                replacement = LoopState.from_json(state.to_json())
                replacement.shipped["commit"] = "b" * 40
                await db.set_review_loop(conv_id, replacement.to_json())
    finally:
        finish.set()
    await _until(lambda: not panel._shipping)
    if reload in ("same", "already_loading"):
        assert panel._current_conversation is conversation and panel._saved_loop is state
    saved = LoopState.from_json(await db.get_review_loop(conv_id))
    if reload == "replacement":
        assert saved.shipped["commit"] == "b" * 40 and "install_result" not in saved.shipped
    else:
        assert saved.shipped["install_result"] == "failed"
        assert "failed" in published.blocker(saved.shipped)


@pytest.mark.asyncio
async def test_setup_scan_ambiguous_shell_survives_reload(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    (project / "setup.sh").write_text(
        "cat <<'EOF' | custom-filter | bash\ncat .env.example # private-marker\nEOF\n"
    )
    state.approved["setup.sh"] = ui.ship.fingerprint(project, "setup.sh")
    state.approved[".env.example"] = [0, "private", "template", "withheld"]
    await ui.show_card(panel, state)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping)
    restored = LoopState.from_json(state.to_json())
    assert restored.shipped["setup_check"] == "incomplete"
    assert "heredoc" in ui.published.blocker(restored.shipped)
    report = chat_review_loop.report(restored, {})
    assert "Review its input" in report and "private-marker" not in report
    assert "Merge readiness · Blocked" in report


@pytest.mark.asyncio
async def test_reviewer_context_resume_does_not_restart_builder_or_claim_a_verdict(qtbot, project):
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "x = 4\n"), _say("Done.")])
    read = StreamChunk(
        tool_calls=[
            {
                "index": 0,
                "id": "r1",
                "function": {
                    "name": "loop_changes",
                    "arguments": json.dumps({"path": "src/upload.py"}),
                },
            }
        ],
        finish_reason="tool_calls",
    )
    error = StreamChunk(finish_reason="error", error_kind="context", delta_content="private marker")
    reviewer = _Model("openai_oauth", [[read], [error], [error], [error]])
    panel = _panel(qtbot, project, builder, reviewer)
    state = await _run(panel)
    assert state.stop == Stop.FAILED and state.stopped_in == "review"
    assert "Review context exhausted" in state.stop_detail
    assert "private marker" not in state.stop_detail
    assert state.round == 0 and not state.converged and not state.patch_coverage
    assert "src/upload.py" in state.review_progress
    assert "No verdict was recorded" in chat_review_loop.report(state, {})
    builder_count = len(builder.requests)
    notification = chat_review_loop.end_notification(state)[1]
    reviewer.script = [_verdict("approve")]
    assert chat_review_loop.resume_loop(panel, state)
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    # Approval normally requests a commit draft, never a new build.
    assert len(builder.requests) == builder_count + 1
    assert "Draft the commit message" in builder.requests[-1]["messages"][-1]["content"]
    assert "Paused: review context exhausted" in notification
    assert state.round == 1 and state.converged
    assert not state.review_progress and not state.review_progress_key


@pytest.mark.asyncio
@pytest.mark.parametrize("allowance", [190, 650])
async def test_context_audit_rejects_omitted_or_shortened_only_read(
    qtbot, project, monkeypatch, allowance
):
    from polyglot_ai.core.ai import context_budget

    (project / "src/upload.py").write_text("unique-marker-" + "x" * 11000, encoding="utf-8")
    reviewer = _Model("openai_oauth", [_audit_read(), _verdict("approve")])
    panel = _panel(qtbot, project, _Model("claude_oauth", []), reviewer)
    original = context_budget.prepare

    def limited(messages, *args, **kwargs):
        if len(messages) > 1:
            kwargs["input_cap"] = (
                kwargs["prefix"].cost(*args[:2]) + context_budget.estimate(messages[:1]) + allowance
            )
        return original(messages, *args, **kwargs)

    monkeypatch.setattr(context_budget, "prepare", limited)
    state = await _audit(panel)
    sent = reviewer.requests[-1]["messages"][-1]["content"]
    assert ("Read omitted" if allowance == 190 else "left out") in sent
    assert state.stop == Stop.FAILED and "Insufficient audit coverage" in state.stop_detail
    assert not state.rounds


def _service_result(root, command, output, directory="."):
    from polyglot_ai.core.ai.models import Message

    call = _shell(1, command)
    call.arguments = json.dumps({"command": command, "workdir": directory})
    return checks_run(
        [
            Message(role="assistant", content=None, tool_calls=[call]),
            Message(role="tool", tool_call_id=call.id, content=output),
        ],
        {call.id: "final"},
        root,
    )


def _laravel_stack(root):
    (root / "compose.yaml").write_text(
        """services:
  e2e:
    build:
      context: ./ui
      target: browser
  backend-test:
    build:
      context: ./api
      target: test
  dev:
    build: ./ui
  style:
    command: vendor/bin/pint --test
  explicit:
    command: [npx, playwright, test]
""",
        encoding="utf-8",
    )
    for name in ["ui", "api"]:
        (root / name).mkdir()
    (root / "ui/package.json").write_text(json.dumps({"scripts": {"test:e2e": "playwright test"}}))
    (root / "ui/Dockerfile").write_text(
        'FROM node AS browser\nCMD ["npm","run","test:e2e"]\nFROM nginx\nCMD ["nginx"]\n'
    )
    (root / "api/Dockerfile").write_text(
        'FROM php AS base\nRUN echo build \\\n && echo done\nCMD ["php","artisan","test"]\nFROM base AS test\nFROM base AS runtime\nCMD ["apache"]\n'
    )


@pytest.mark.parametrize(
    "prefix",
    [
        "docker compose run --rm",
        "docker-compose --profile test run -T --build",
        "docker compose -f compose.yaml run --rm",
    ],
)
def test_laravel_compose_discovers_real_runners(tmp_path, prefix):
    from polyglot_ai.core.review import loop_verification as v

    _laravel_stack(tmp_path)
    (web,) = _service_result(tmp_path, prefix + " e2e", "7 passed (4.0s)")
    (api,) = _service_result(
        tmp_path, prefix + " backend-test", "Tests: \x1b[32;1m22 passed\x1b[0m (102 assertions)"
    )
    (style,) = _service_result(tmp_path, prefix + " style", "PASS .................. 36 files")
    assert [web["kind"], api["kind"], style["kind"]] == ["test", "test", "lint/type"]
    assert all(c["passed"] for c in (web, api, style))
    assert web["command"] == prefix + " e2e" and v.test_count(web) == 7
    assert v.test_count(api) == 22 and not api["observations"]
    assert "browser" in web["observations"]
    assert not _service_result(tmp_path, prefix + " dev", "7 passed")


@pytest.mark.parametrize(
    "command",
    [
        "docker compose run -d e2e",
        "docker compose run --entrypoint echo e2e",
        "docker compose run --rm e2e echo ok",
        "docker run --rm e2e",
        "docker compose exec e2e",
        "docker compose -f compose.yaml -f compose.yaml run e2e",
        "docker compose run --rm unknown",
    ],
)
def test_laravel_ambiguous_runs_are_not_checks(tmp_path, command):
    _laravel_stack(tmp_path)
    assert not _service_result(tmp_path, command, "7 passed")


@pytest.mark.parametrize(
    "spec",
    [
        "image: tests",
        "command: echo success",
        "command: npx playwright test --list",
        "command: [sh, -c, 'playwright test']",
        "command: ${RUNNER}",
        "build: ../outside",
        "build: {context: ./ui, target: missing}",
        "command: npx playwright test\n    entrypoint: echo",
    ],
)
def test_laravel_no_credit_from_service_name_or_unresolved_config(tmp_path, spec):
    (tmp_path / "compose.yaml").write_text("services:\n  e2e:\n    " + spec + "\n")
    assert not _service_result(tmp_path, "docker compose run --rm e2e", "7 passed")


def test_laravel_compose_workdir_overrides_and_explicit_commands(tmp_path):
    _laravel_stack(tmp_path)
    (check,) = _service_result(tmp_path, "docker compose run --rm explicit", "7 passed", "ui")
    assert "browser" in check["observations"]
    (tmp_path / "compose.override.yml").write_text("services: {}")
    assert not _service_result(tmp_path, "docker compose run --rm explicit", "7 passed")
    (check,) = _service_result(tmp_path, "docker compose run --rm e2e php artisan test", "3 passed")
    assert check["passed"] and not check["observations"]


@pytest.mark.parametrize(
    "command,output,count",
    [
        ("php artisan test", "Tests: 2 passed (6 assertions)", 2),
        ("vendor/bin/phpunit", "OK (3 tests, 12 assertions)", 3),
        ("php vendor/bin/pest", "Tests: 4 passed", 4),
        ("docker compose run --rm backend-test php artisan test --filter=Example", "1 passed", 1),
        ("docker compose run --rm backend-test vendor/bin/pint --test", "PASS ...... 36 files", 0),
    ],
)
def test_laravel_explicit_checks(command, output, count):
    from polyglot_ai.core.review import loop_verification as v

    check = _coverage_check(command, output)
    assert check["passed"] and v.test_count(check) == count
    assert not _coverage_check(command, "No tests executed!")["passed"]
    assert not _coverage_check(command, "1 failed, 2 passed")["passed"]
    assert not _coverage_check(command, output + "\n[exit code: 1]")["passed"]


@pytest.mark.parametrize(
    "command",
    [
        "php artisan migrate",
        "php artisan test --help",
        "vendor/bin/pest --list-tests",
        "vendor/bin/phpunit --list-suites",
        "vendor/bin/pint",
        "vendor/bin/pint --repair --test",
    ],
)
def test_laravel_non_checks_are_excluded(command):
    assert not chat_review_loop.is_check(command)


@pytest.mark.asyncio
async def test_laravel_compose_live_checks_get_snapshots(qtbot, project, monkeypatch):
    _laravel_stack(project)
    panel, _, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _run_command(2, "docker compose run --rm e2e"),
            _run_command(3, "docker compose run --rm backend-test"),
            _say("Done."),
        ],
        [_verdict("approve")],
        lambda cmd: "7 passed" if cmd.endswith("e2e") else "22 passed",
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel)
    assert state.converged and len(reviewer.requests) == 1
    assert len(state.checks) == 2 and all(c["tree"] == state.last_tree for c in state.checks)
    assert "browser" in state.checks[0]["observations"]


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [True, False])
async def test_laravel_browser_retry_is_bounded_and_uses_same_approval(
    qtbot, project, monkeypatch, success
):
    run = _run_command(3, "docker compose run --rm e2e npx playwright test")
    panel, builder, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _run_command(2, "python smoke_test.py"),
            _say("Done."),
            _say("Verified."),
            _say("Checks complete."),
            *([run] if success else []),
            _say("Done."),
        ],
        [_verdict("approve")],
        lambda cmd: "7 passed" if "playwright" in cmd else "PASS runtime\nPASS functional",
        require_functional=True,
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel, "Build a React frontend")
    assert len(reviewer.requests) == 1 and state.round == 1
    assert (
        sum(
            "Browser verification is still missing" in str(req["messages"][-1])
            for req in builder.requests
        )
        == 1
    )
    assert state.browser_retry_tree == state.last_tree
    if not success:
        assert state.paused_for_verification and "Approve anyway" not in _buttons(panel)
        assert LoopState.from_json(state.to_json()).paused_for_verification
        text = chat_review_loop.report(state, {})
        assert "Paused: verification incomplete" in text and "Level 3" in text
        assert "Local verification · Incomplete" in text and "builder needs an answer" not in text
        assert "verification incomplete" in chat_review_loop.end_notification(state)[1]
        builder.script.extend([run, _say("Verified.")])
        _buttons(panel)["Retry verification"].click()
        await asyncio.wait_for(panel._workflow_task, timeout=20)
    assert state.converged and len(reviewer.requests) == 1
    assert "Local verification · Passed" in chat_review_loop.report(state, {})


def test_laravel_unrelated_stage_entrypoint_and_literal_cmd(tmp_path):
    (tmp_path / "compose.yml").write_text(
        "services:\n  api:\n    build: {context: ., target: test}\n"
    )
    image = tmp_path / "Dockerfile"
    image.write_text(
        'FROM php AS test\nCMD php artisan test\nFROM alpine AS other\nENTRYPOINT ["echo"]\n'
    )
    cmd = "docker compose run --rm api"
    assert _service_result(tmp_path, cmd, "3 passed")[0]["passed"]
    image.write_text(
        'FROM php AS base\nENTRYPOINT ["echo"]\nFROM base AS test\nCMD php artisan test\n'
    )
    assert not _service_result(tmp_path, cmd, "3 passed")


def test_laravel_service_rejects_empty_failing_or_stale_browser_evidence(tmp_path):
    from polyglot_ai.core.review import loop_verification as v

    _laravel_stack(tmp_path)
    for output in ("0 passed", "7 passed, 1 failed", "7 passed\n[exit code: 1]", "started"):
        (check,) = _service_result(tmp_path, "docker compose run --rm e2e", output)
        assert "browser" not in check["observations"]
    (check,) = _service_result(tmp_path, "docker compose run --rm e2e", "7 passed")
    state = LoopState(
        config=chat_review_loop.LoopConfig(), builder_id=BUILDER, reviewer_id=REVIEWER, task="check"
    )
    state.last_tree = "different"
    state.verification_plan = ["browser"]
    state.checks = [check]
    assert v.missing(state) == ["browser"] and not v.local_passed(state)


@pytest.mark.parametrize(
    "target,clear,recognized",
    [
        ("base", False, False),
        ("child", False, False),
        ("child", True, True),
        ("clean", False, True),
        ("other", False, True),
        ("missing", False, False),
    ],
)
def test_laravel_compose_override_keeps_image_entrypoint(tmp_path, target, clear, recognized):
    (tmp_path / "compose.yml").write_text(
        "services:\n  test:\n    command: [npx, playwright, test]\n"
        f"    build: {{context: ., target: {target}}}\n" + ("    entrypoint: []\n" if clear else "")
    )
    (tmp_path / "Dockerfile").write_text(
        'FROM node AS base\nENTRYPOINT ["npm","run","unit","--"]\n'
        "FROM base AS child\nFROM child AS clean\nENTRYPOINT []\nFROM node AS other\n"
    )
    checks = _service_result(tmp_path, "docker compose run --rm test", "7 passed")
    assert bool(checks) == recognized
    if recognized:
        assert "browser" in checks[0]["observations"]


@pytest.mark.parametrize(
    "script,browser",
    [
        ("vitest run unit", False),
        ("npx playwright test", True),
        ("npx --no-install playwright test", True),
        ("pnpm exec playwright test", True),
        ("echo done", None),
        ("npm run e2e", None),
        ("playwright test || true", None),
        ("playwright test --list", None),
        ("$RUNNER", None),
        (None, None),
    ],
)
def test_laravel_compose_uses_script_implementation(tmp_path, script, browser):
    _laravel_stack(tmp_path)
    (tmp_path / "ui/package.json").write_text(json.dumps({"scripts": {"test:e2e": script}}))
    checks = _service_result(tmp_path, "docker compose run --rm e2e", "7 passed")
    if browser is None:
        assert not checks
    else:
        (check,) = checks
        assert check["kind"] == "test" and check["passed"]
        assert ("browser" in check["observations"]) == browser
        assert ("functional" in check["observations"]) == browser


@pytest.mark.parametrize(
    "cmd,output,expected",
    [
        ("vendor/bin/pest", "Other package: 7 passed\nNo tests executed!", "no tests ran"),
        (
            "php artisan test",
            "Tests: 0 passed (0 assertions)\nOther job: 12 passed",
            "no tests ran",
        ),
        ("php artisan test", "Tests: 1 failed, 7 passed", "failed"),
        ("vendor/bin/phpunit", "Tests: 22, Assertions: 102, Failures: 1.", "failed"),
        ("vendor/bin/phpunit", "Other job: 7 passed", "verification incomplete"),
        ("vendor/bin/pint --test", '{"result":"pass"}', "verification incomplete"),
        ("vendor/bin/pint --test", '{"result":"pass"}\n[exit code: 1]', "failed"),
    ],
)
def test_laravel_distinguishes_exit_and_summary(cmd, output, expected):
    from polyglot_ai.core.review.loop import checks_summary, checks_text

    check = _coverage_check(cmd, output)
    state = LoopState(chat_review_loop.LoopConfig(), "task", last_tree="new", checks=[check])
    restored = LoopState.from_json(state.to_json())
    assert not restored.checks_ok()
    assert expected in checks_summary(restored) and expected in checks_text(restored)
    if expected == "verification incomplete":
        assert check["exit"] == 0 and "failed" not in checks_summary(restored)
        assert chat_review_loop.combine_checks([check, _coverage_check(cmd, output)])[0][
            "attempts"
        ] == ["incomplete"]


@pytest.mark.parametrize(
    "cmd,summary,count",
    [
        (
            "vendor/bin/phpunit",
            "OK, but there were issues!\nTests: 22, Assertions: 102, Warnings: 1.",
            22,
        ),
        ("vendor/bin/phpunit", "OK (1 test, 1 assertion)", 1),
        ("php artisan test", "Tests: 2 skipped, 13 passed (50 assertions)", 13),
    ],
)
def test_laravel_saved_count_precedes_clipped_log_tail(cmd, summary, count):
    from polyglot_ai.core.review import loop_verification as v

    check = _coverage_check(cmd, summary + "\n" + "." * 400 + "\nOther package: 89 passed")
    state = LoopState(chat_review_loop.LoopConfig(), "task", last_tree="new", checks=[check])
    restored = LoopState.from_json(state.to_json())
    assert restored.checks_ok() and v.test_count(restored.checks[0]) == count


@pytest.mark.asyncio
async def test_laravel_manual_retry_includes_new_failure_and_browser(qtbot, project, monkeypatch):
    api = iter(["1 failed\n[exit code: 1]", "Tests: 22 passed (102 assertions)"])

    def shell(cmd):
        if cmd == "php artisan test":
            return next(api)
        if "playwright" in cmd:
            return "7 passed"
        return "PASS runtime\nPASS functional"

    panel, builder, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _run_command(2, "python smoke_test.py"),
            _say("Done."),
            _say("Verified."),
            _say("Checks complete."),
            _run_command(3, "php artisan test"),
            _say("Still incomplete."),
        ],
        [_verdict("approve")],
        shell,
        require_functional=True,
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel, "Build a React frontend")
    assert state.paused_for_verification and "php artisan test" in state.stop_detail
    assert "browser" in state.stop_detail
    index = len(builder.requests)
    builder.script.extend(
        [_run_command(4, "php artisan test"), _run_command(5, "npx playwright test"), _say("Done.")]
    )
    _buttons(panel)["Retry verification"].click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    prompt = str(builder.requests[index]["messages"][-1])
    assert "php artisan test" in prompt and "npx playwright test" in prompt
    assert "python smoke_test.py" not in prompt
    assert state.converged and len(reviewer.requests) == 1


@pytest.mark.parametrize(
    "counts,passed",
    [
        ("Skipped: 5", 0),
        ("Skipped: 3, Incomplete: 1, Risky: 1", 0),
        ("Skipped: 1, Incomplete: 1, Risky: 1", 2),
        ("Warnings: 1, Skipped: 2", 3),
        ("Skipped: 6", 0),
        ("Deprecations: 1, Notices: 2", 5),
    ],
)
def test_laravel_phpunit_credits_only_completed_tests(counts, passed):
    from polyglot_ai.core.review import loop_verification as v

    output = f"OK, but there were issues!\nTests: 5, Assertions: 0, {counts}."
    check = _coverage_check("vendor/bin/phpunit", output)
    state = LoopState(chat_review_loop.LoopConfig(), "task", last_tree="new", checks=[check])
    state = LoopState.from_json(state.to_json())
    assert state.checks_ok() == bool(passed)
    assert v.test_count(state.checks[0]) == passed
    if not passed:
        assert "Regression tests — passed" not in v.summary(state)
    else:
        assert f"({passed} passed)" in v.summary(state)


@pytest.mark.parametrize("command", ["", " npx playwright test", " npm run test:e2e"])
@pytest.mark.parametrize(
    "entry,compose,allowed",
    [
        ('ENTRYPOINT ["npm","run","unit","--"]', "", False),
        ('ENTRYPOINT ["echo"]', "    entrypoint: []\n", True),
        ("", "    entrypoint: [echo]\n", False),
        ("", "", True),
    ],
)
def test_laravel_explicit_and_default_entrypoint_checks(tmp_path, command, entry, compose, allowed):
    (tmp_path / "compose.yml").write_text(
        "services:\n  e2e:\n    build: .\n    command: npx playwright test\n" + compose
    )
    (tmp_path / "Dockerfile").write_text(f"FROM node AS base\n{entry}\nFROM base\nCOPY . .\n")
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test:e2e": "playwright test"}}))
    checks = _service_result(tmp_path, "docker compose run --rm e2e" + command, "7 passed")
    assert bool(checks) == allowed
    if allowed:
        assert "browser" in checks[0]["observations"]


@pytest.mark.parametrize(
    "copies,allow",
    [
        ("COPY package.json package-lock.json ./\nCOPY e2e ./e2e", True),
        ("COPY unit/package.json ./", False),
        ("COPY . .\nCOPY unit/package.json /app/package.json", False),
        ('COPY ["unit/package.json", "./"]', False),
        ("COPY unit/ .", False),
        ("COPY . .\nCOPY unit/package.json /app/unit/", True),
    ],
)
def test_laravel_compose_package_copy_destination(tmp_path, copies, allow):
    (tmp_path / "compose.yml").write_text("services:\n  e2e:\n    build: .\n")
    (tmp_path / "Dockerfile").write_text(
        f"FROM node\nWORKDIR /app\n{copies}\nCMD npm run test:e2e\n"
    )
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test:e2e": "playwright test"}}))
    (tmp_path / "package-lock.json").write_text("{}")
    (tmp_path / "unit").mkdir()
    (tmp_path / "unit/package.json").write_text(json.dumps({"scripts": {"test:e2e": "vitest run"}}))
    for suffix in ("", " npm run test:e2e"):
        checks = _service_result(tmp_path, "docker compose run --rm e2e" + suffix, "7 passed")
        assert bool(checks) == allow
    assert not _service_result(
        tmp_path, "docker compose run -w /app/unit e2e npm run test:e2e", "7 passed"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["manual", "auto", "side_effect"])
async def test_laravel_retry_permissions_and_approval_snapshot(qtbot, project, monkeypatch, mode):
    observed = []

    def shell(cmd):
        observed.append(cmd)
        if "playwright" in cmd:
            if mode == "side_effect":
                (project / "src/upload.py").write_text("changed by a test\n")
            return "7 passed"
        return "PASS runtime\nPASS functional"

    retry = [
        _write(4, "src/extra.py", "edited\n"),
        _run_command(5, "echo something"),
        _run_command(6, "npx playwright test"),
        _say("Done."),
    ]
    panel, builder, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _run_command(2, "python smoke_test.py"),
            _say("Done."),
            _say("Verified."),
            _say("Checks complete."),
            *([_say("Incomplete.")] if mode == "manual" else retry),
        ],
        [_verdict("approve")],
        shell,
        require_functional=True,
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel, "Build a React frontend")
    if mode == "manual":
        assert state.paused_for_verification
        (project / "src/upload.py").write_text("changed externally\n")
        builder.script.extend(retry)
        count = len(builder.requests)
        _buttons(panel)["Retry verification"].click()
        await asyncio.wait_for(panel._workflow_task, timeout=20)
        assert len(builder.requests) == count
    assert not (project / "src/extra.py").exists()
    assert observed == ["python smoke_test.py"] + (
        [] if mode == "manual" else ["npx playwright test"]
    )
    assert len(reviewer.requests) == 1
    if mode == "auto":
        assert state.converged
    else:
        assert state.stop == Stop.CHANGED and state.pause_tree != state.last_tree
        assert "Review updated files" in _buttons(panel)


@pytest.mark.parametrize(
    "command",
    [
        "docker compose run --rm api php artisan test",
        "docker-compose run -T api vendor/bin/phpunit",
        "docker compose run --rm api npx playwright test",
    ],
)
def test_laravel_unresolved_compose_keeps_explicit_failure(tmp_path, command):
    from polyglot_ai.core.ai import tool_results

    manifest = tmp_path / "compose.yml"
    manifest.write_text(
        "services:\n  api:\n    image: app\n    environment: &env\n      APP_ENV: test\n  web:\n    image: app\n    environment: *env\n"
    )
    (failed,) = _service_result(tmp_path, command, "1 failed\n[exit code: 1]")
    assert failed["exit"] == 1 and not failed["passed"] and not failed["observations"]
    assert not _service_result(tmp_path, command, "7 passed")
    assert not _service_result(tmp_path, command, tool_results.DeferredTool())
    assert not chat_review_loop.check_command(_shell(1, command), tmp_path)
    lint = _coverage_check("ruff check .", "All checks passed!", tree="final")
    state = LoopState(
        chat_review_loop.LoopConfig(),
        "task",
        last_tree="final",
        checks=chat_review_loop.combine_checks([failed, lint]),
    )
    restored = LoopState.from_json(state.to_json())
    assert restored.needs_checks() and not restored.checks_ok()
    manifest.write_text("services:\n  api:\n    image: app\n")
    (verified,) = _service_result(tmp_path, command, "7 passed")
    restored.checks = chat_review_loop.combine_checks([*restored.checks, verified])
    assert restored.checks_ok() and restored.checks[-1]["attempts"] == ["failed"]


@pytest.mark.parametrize("source", ["unit.v2/", "unit.v2", '["unit.v2", "."]'])
@pytest.mark.parametrize("prior", ["", "COPY . .\n"])
def test_laravel_compose_dotted_directory_can_replace_package(tmp_path, source, prior):
    (tmp_path / "compose.yaml").write_text("services:\n  e2e:\n    build: .\n")
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test:e2e": "playwright test"}}))
    nested = tmp_path / "unit.v2"
    nested.mkdir()
    (nested / "package.json").write_text(json.dumps({"scripts": {"test:e2e": "vitest run"}}))
    copy = source if source.startswith("[") else source + " ."
    image = tmp_path / "Dockerfile"
    image.write_text(f"FROM node\nWORKDIR /app\n{prior}COPY {copy}\nCMD npm run test:e2e\n")
    for suffix in ("", " npm run test:e2e"):
        assert not _service_result(tmp_path, "docker compose run --rm e2e" + suffix, "7 passed")
    (tmp_path / "config.js").write_text("export default {}")
    image.write_text("FROM node\nWORKDIR /app\nCOPY . .\nCOPY config.js .\nCMD npm run test:e2e\n")
    (check,) = _service_result(tmp_path, "docker compose run --rm e2e", "7 passed")
    assert "browser" in check["observations"]


@pytest.mark.asyncio
async def test_laravel_queued_message_keeps_retry_read_only(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_queue

    observed = []
    question = "Please keep me updated on the verification results."

    async def message():
        chat_queue.queue_message(panel, question)
        return _say("Okay.")

    async def attempted_edit():
        state = panel._review_loop.state
        observed.append(
            (
                state.reviewer_approved,
                state.checks_only,
                LoopState.from_json(state.to_json()).checks_only,
            )
        )
        return _write(8, "src/extra.py", "edited\n")

    commands = []
    panel, builder, reviewer = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [
            _run_command(2, "python smoke_test.py"),
            _say("Done."),
            _say("Verified."),
            _say("Checks complete."),
            message,
            attempted_edit,
            _run_command(9, "echo unexpected"),
            _run_command(10, "npx playwright test"),
            _say("Done."),
        ],
        [
            _verdict("approve"),
            _verdict(
                "approve",
                requirements=[
                    dict(text="Build a React frontend", status="met", note="src/upload.py:1"),
                    dict(text=question, status="met", note="src/upload.py:1"),
                ],
            ),
        ],
        lambda cmd: (
            commands.append(cmd)
            or ("7 passed" if "playwright" in cmd else "PASS runtime\nPASS functional")
        ),
        require_functional=True,
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel, "Build a React frontend")
    assert observed == [(False, True, True)]
    assert not (project / "src/extra.py").exists()
    assert commands == ["python smoke_test.py", "npx playwright test"]
    assert state.answers == [question] and not state.retry_in_progress
    assert state.converged, state.stop_detail
    assert len(reviewer.requests) == 2 and question in str(reviewer.requests[-1]["messages"])


def _ambiguous_compose(root):
    manifest = root / "compose.yml"
    manifest.write_text(
        "services:\n  api:\n    build: .\n    environment: &shared\n      CI: '1'\n  worker:\n    image: node\n    environment: *shared\n"
    )
    return manifest


@pytest.mark.parametrize(
    "runner,output,empty",
    [
        ("php artisan test", "Tests: 1 failed, 7 passed (9 assertions)", False),
        ("php artisan test", "Tests: 0 passed (0 assertions)", True),
        ("vendor/bin/phpunit", "Tests: 3, Assertions: 0, Skipped: 3.", True),
        ("vendor/bin/phpunit", "FAILURES!\nTests: 1, Assertions: 1, Failures: 1.", False),
        ("vendor/bin/pest", "No tests executed!", True),
        ("npx playwright test", "1 failed\n7 passed", False),
        ("npm run test:e2e", "0 passed", True),
        ("npm run test:e2e", "7 passed, 1 failed", False),
    ],
)
def test_laravel_unresolved_compose_zero_exit_negative_evidence(tmp_path, runner, output, empty):
    from polyglot_ai.core.ai.tool_results import ToolContent

    _ambiguous_compose(tmp_path)
    cmd = "docker compose run --rm api " + runner
    (failure,) = _service_result(tmp_path, cmd, ToolContent(output))
    assert failure["exit"] == 0 and not failure["passed"] and failure["empty_suite"] == empty
    assert not failure["observations"] and failure["unresolved_runner"]
    lint = _coverage_check("ruff check .", "All checks passed!", tree="final")
    state = LoopState(
        chat_review_loop.LoopConfig(),
        "task",
        last_tree="final",
        checks=chat_review_loop.combine_checks([failure, lint]),
    )
    assert LoopState.from_json(state.to_json()).needs_checks()
    assert not _service_result(tmp_path, cmd, ToolContent("7 passed"))
    assert not _service_result(tmp_path, cmd, ToolContent("Starting service"))


@pytest.mark.parametrize(
    "output,attempt", [("1 failed\n[exit code: 1]", "failed"), ("0 passed", "incomplete")]
)
def test_laravel_unresolved_script_settled_only_by_verified_retry(tmp_path, output, attempt):
    from polyglot_ai.core.review import loop_verification as v

    manifest = _ambiguous_compose(tmp_path)
    cmd = "docker compose run --rm api npm run test:e2e"
    (failed,) = _service_result(tmp_path, cmd, output)
    failed.update(tree="old", check_id=7)
    state = LoopState(chat_review_loop.LoopConfig(), "task", last_tree="final", checks=[failed])
    state = LoopState.from_json(state.to_json())
    manifest.write_text("services:\n  api:\n    build: .\n  other:\n    build: .\n")
    (tmp_path / "Dockerfile").write_text("FROM node\nWORKDIR /app\nCOPY package.json .\n")
    pkg = tmp_path / "package.json"
    pkg.write_text(json.dumps({"scripts": {"test:e2e": "npx playwright test"}}))
    (tmp_path / "src").mkdir()
    for other, folder in [(cmd.replace("api", "other"), "."), (cmd, "src")]:
        (different,) = _service_result(tmp_path, other, "7 passed", folder)
        assert len(chat_review_loop.combine_checks([failed, different])) == 2
    (retry,) = _service_result(tmp_path, cmd, "7 passed")
    assert (
        retry["identity"] != failed["identity"] and retry["original_identity"] == failed["identity"]
    )
    v.assign_ids(state.checks, [retry])
    state.checks = chat_review_loop.combine_checks([*state.checks, retry])
    restored = LoopState.from_json(state.to_json())
    assert restored.checks_ok() and len(restored.checks) == 1
    assert restored.checks[0]["check_id"] == 7 and restored.checks[0]["attempts"] == [attempt]
    # A known failing implementation must retain its own identity.
    (known,) = _service_result(tmp_path, cmd, "1 failed\n[exit code: 1]")
    pkg.write_text(json.dumps({"scripts": {"test:e2e": "vitest run unit"}}))
    (unit,) = _service_result(tmp_path, cmd, "5 passed")
    assert len(chat_review_loop.combine_checks([known, unit])) == 2
    assert len(chat_review_loop.combine_checks([failed, unit])) == 2


@pytest.mark.parametrize("source", ["src", "src.v2"])
@pytest.mark.parametrize("instruction", ["COPY", "ADD"])
def test_laravel_package_preserved_by_ordinary_directory_copy(tmp_path, source, instruction):
    (tmp_path / "compose.yml").write_text("services:\n  api:\n    build: .\n")
    (tmp_path / "Dockerfile").write_text(
        f"FROM node\nWORKDIR /app\nCOPY package.json .\n{instruction} {source}/ .\nCMD npm run test:e2e\n"
    )
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test:e2e": "playwright test"}}))
    folder = tmp_path / source
    cmd = "docker compose run --rm api"
    assert not _service_result(tmp_path, cmd, "7 passed")
    (folder / "nested").mkdir(parents=True)
    (folder / "nested/package.json").write_text("{}")
    (folder / "test.js").write_text("export default {}")
    for suffix in ("", " npm run test:e2e"):
        (check,) = _service_result(tmp_path, cmd + suffix, "7 passed")
        assert "browser" in check["observations"]
    (folder / "package.json").write_text(json.dumps({"scripts": {"test:e2e": "vitest run"}}))
    assert not _service_result(tmp_path, cmd, "7 passed")


_SAIL = (
    "FROM ubuntu:24.04\nWORKDIR /var/www/html\n"
    'COPY start-container /usr/local/bin/start-container\nENTRYPOINT ["start-container"]\n'
)
_SAIL_RUN = "docker compose run --rm laravel.test php artisan test"
_SAIL_FAIL = "  FAIL  Tests\\Feature\\PayTest\n  Tests:    1 failed, 2 passed\n[exit code: 1]"
_SAIL_PASS = "  PASS  Tests\\Feature\\PayTest\n  Tests:    3 passed (4 assertions)\n"


def _phases(root, *phases, changed=()):
    """Record each builder phase the way the loop does, and return its checks."""
    from polyglot_ai.core.ai.models import Message
    from polyglot_ai.ui.panels.chat_review_loop import combine_checks

    kept, number = [], 0
    for phase in phases:
        messages, trees = [], {}
        for command, output in phase:
            number += 1
            call = _shell(number, command)
            call.arguments = json.dumps({"command": command})
            messages += [
                Message(role="assistant", content=None, tool_calls=[call]),
                Message(role="tool", tool_call_id=call.id, content=output),
            ]
            if number not in changed:
                trees[call.id] = "tree"
        found = checks_run(messages, trees, root, settling=True)
        kept = [
            check for check in combine_checks([*kept, *found]) if not check.get("unconfirmed_pass")
        ]
    return kept


@pytest.fixture
def sail(tmp_path):
    (tmp_path / "compose.yaml").write_text("services:\n  laravel.test:\n    build: .\n")
    (tmp_path / "Dockerfile").write_text(_SAIL)
    return tmp_path


def test_unresolved_failure_is_settled_by_the_same_command_passing(sail):
    # In one phase, and across a fix round.
    assert _phases(sail, [(_SAIL_RUN, _SAIL_FAIL), (_SAIL_RUN, _SAIL_PASS)]) == []
    assert _phases(sail, [(_SAIL_RUN, _SAIL_FAIL)], [(_SAIL_RUN, _SAIL_PASS)]) == []
    # The pass itself is still no evidence and leaves no check behind.
    assert _phases(sail, [(_SAIL_RUN, _SAIL_PASS)]) == []
    assert not _service_result(sail, _SAIL_RUN, _SAIL_PASS)


@pytest.mark.parametrize(
    "later",
    [
        # Not a pass the app can read.
        (_SAIL_RUN, "done\n"),
        (_SAIL_RUN, "  Tests:    0 passed\n"),
        (_SAIL_RUN, "No tests executed!\n"),
        (_SAIL_RUN, _SAIL_FAIL),
        # A different command is a different check.
        (_SAIL_RUN + " --filter=Other", _SAIL_PASS),
        ("docker compose run --rm laravel.test vendor/bin/pint --test", "  PASS  .. 3 files\n"),
    ],
)
def test_unresolved_failure_stays_without_a_counted_pass_of_that_command(sail, later):
    checks = _phases(sail, [(_SAIL_RUN, _SAIL_FAIL)], [later])
    failures = [c for c in checks if c.get("unresolved_runner")]
    assert failures and not any(c["passed"] for c in failures)
    assert not any(c.get("unconfirmed_pass") for c in checks)


def test_unresolved_pass_that_changed_files_settles_nothing(sail):
    checks = _phases(sail, [(_SAIL_RUN, _SAIL_FAIL)], [(_SAIL_RUN, _SAIL_PASS)], changed={2})
    assert [c.get("unresolved_runner") for c in checks] == [True] and not checks[0]["passed"]


def test_unresolved_pass_then_failure_keeps_the_failure(sail):
    (check,) = _phases(sail, [(_SAIL_RUN, _SAIL_PASS), (_SAIL_RUN, _SAIL_FAIL)])
    assert check["unresolved_runner"] and not check["passed"] and not check.get("attempts")


def test_unconfirmed_pass_never_clears_a_resolved_failure(tmp_path):
    (tmp_path / "compose.yaml").write_text("services:\n  laravel.test:\n    build: .\n")
    (tmp_path / "Dockerfile").write_text("FROM php:8.3\nWORKDIR /app\nCOPY . .\n")
    failed = _phases(tmp_path, [(_SAIL_RUN, _SAIL_FAIL)])
    assert len(failed) == 1 and not failed[0].get("unresolved_runner")
    # The service gains an entrypoint: the same text is now an unresolved command.
    (tmp_path / "Dockerfile").write_text(_SAIL)
    from polyglot_ai.ui.panels.chat_review_loop import combine_checks

    marker = checks_run(*_messages_for(_SAIL_RUN, _SAIL_PASS), tmp_path, settling=True)
    assert [c.get("unconfirmed_pass") for c in marker] == [True]
    kept = [c for c in combine_checks([*failed, *marker]) if not c.get("unconfirmed_pass")]
    assert kept == failed


def _messages_for(command, output):
    from polyglot_ai.core.ai.models import Message

    call = _shell(1, command)
    call.arguments = json.dumps({"command": command})
    return (
        [
            Message(role="assistant", content=None, tool_calls=[call]),
            Message(role="tool", tool_call_id=call.id, content=output),
        ],
        {call.id: "tree"},
    )


@pytest.mark.parametrize(
    "tree,note", [("old", "Passed after file changes"), ("new", "Possible flaky test")]
)
def test_laravel_failed_check_retry_retains_snapshots_without_output(tree, note):
    cmd = "vendor/bin/phpunit"
    first = _coverage_check(cmd, "private failure output\n[exit code: 1]", tree=tree)
    last = _coverage_check(cmd, "OK (25 tests, 123 assertions)")
    state = LoopState(
        chat_review_loop.LoopConfig(),
        "task",
        last_tree="new",
        checks=chat_review_loop.combine_checks([first, last]),
    )
    restored = LoopState.from_json(state.to_json())
    assert restored.checks[0]["attempt_trees"] == [tree]
    assert note in chat_review_loop.report(restored, {})
    assert "private failure output" not in state.to_json()


def test_laravel_truncated_phpunit_summary_and_retry():
    from polyglot_ai.core.review import loop_verification as v
    from polyglot_ai.core.sandbox import _bounded_output

    cmd = "docker compose run --rm api vendor/bin/phpunit"
    long_log = "building\n" * 2000
    run = _coverage_check(
        cmd, _bounded_output((long_log + "OK (25 tests, 123 assertions)\n").encode())
    )
    assert run["passed"] and v.test_count(run) == 25
    assert run["output_truncated"]
    clipped = _coverage_check(cmd, "building\n... (output truncated)")
    state = LoopState(chat_review_loop.LoopConfig(), "task", last_tree="new", checks=[clipped])
    assert "output truncated" in chat_review_loop.checks_summary(state) and state.needs_checks()
    state.checks = chat_review_loop.combine_checks([clipped, run])
    text = chat_review_loop.report(LoopState.from_json(state.to_json()), {})
    assert "Passed after previously truncated output" in text and "flaky" not in text
    assert state.checks_ok()


def test_laravel_report_groups_identical_suite_only_and_preserves_citations(tmp_path):
    from polyglot_ai.core.review import loop_verification as v

    _laravel_stack(tmp_path)
    base = "docker compose run --rm backend-test"
    commands = [
        base,
        base.replace("run", "run --build"),
        base + " php artisan test --filter Example",
        "docker compose run --rm other php artisan test",
    ]
    checks = [_service_result(tmp_path, cmd, "Tests: 25 passed")[0] for cmd in commands]
    v.assign_ids([], checks)
    state = LoopState(chat_review_loop.LoopConfig(), "task", last_tree="final", checks=checks)
    restored = LoopState.from_json(state.to_json())
    summary = v.summary(restored)
    assert "C1 + C2 (25 passed · same suite, 2 runs)" in summary
    assert "C3 (25 passed)" in summary and "C4 (25 passed)" in summary
    assert len(v.cited_checks(restored)) == 4 and restored.checks_ok()
    assert "4/4" in summary
    restored.checks[1]["php_tests"] = 24
    assert "same suite" not in v.summary(restored)
    restored.checks[1]["passed"] = False
    assert not restored.checks_ok() and "C2" not in v.cited_checks(restored)


@pytest.mark.asyncio
@pytest.mark.parametrize("placeholder", [True, False])
async def test_laravel_template_security_gate_and_pending_report(qtbot, project, placeholder):
    value = "base64:change-me" if placeholder else "base64:" + "A" * 43 + "="
    (project / ".env.example").write_text(f"APP_DEBUG=false\nAPP_KEY={value}\n")
    builder = _Model("claude_oauth", [_say("Ready.")])
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer, from_commit=True, security="auto")
    state = await _run(panel, "Verify merge readiness")
    text = chat_review_loop.report(state, {})
    assert value not in text + state.to_json() + str(reviewer.requests)
    if placeholder:
        assert state.converged, state.stop_detail
        assert "Secret scan · Completed" in text
    else:
        assert state.stop == Stop.SECURITY
        assert "Secret scan · Pending · awaiting template inspection" in text
        assert "Security review · Pending · awaiting template inspection" in text
        assert "Merge readiness · Blocked" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "middle,empty",
    [
        ("FAILURES!", False),
        ("Tests: 1, Assertions: 0, Failures: 1.", False),
        ("No tests executed!", True),
        ("Tests: 0 passed", True),
    ],
)
async def test_php_summary_survives_shell_redaction_and_clipping(tmp_path, middle, empty):
    import shlex
    import sys
    from polyglot_ai.core.ai import tool_results
    from polyglot_ai.core.ai.tools.shell_tools import shell_exec
    from polyglot_ai.core.sandbox import Sandbox

    (tmp_path / "runner.py").write_text(
        "print('build log\\n' * 700)\n"
        f"print({middle!r})\n"
        "print('after\\n' * 1500)\n"
        "print('OK (25 tests, 30 assertions)')\n"
    )
    output = await shell_exec(
        Sandbox(tmp_path), {"command": shlex.join([sys.executable, "runner.py"])}
    )
    assert middle not in output and "25 tests" in output
    # The registry reconstructs the text after redaction.
    result = _coverage_check("vendor/bin/phpunit", tool_results.like(str(output), output))
    assert result["exit"] == 0 and result["output_truncated"]
    assert not result["passed"] and result["empty_suite"] is empty
    assert "php_tests" not in result


@pytest.mark.parametrize("length", [80, 1600])
@pytest.mark.parametrize(
    "cmd,summary,expected",
    [
        ("pytest", "25 passed in 0.23s", "25 passed"),
        ("python manage.py test", "Ran 13 tests in 0.3s\nOK", "13 tests run"),
        ("npx playwright test", "7 passed", "7 passed"),
    ],
)
def test_runner_count_and_unit_survive_saved_excerpt(cmd, summary, expected, length):
    from polyglot_ai.core.review import loop_verification as v
    from polyglot_ai.core.sandbox import _bounded_output

    padding = "cleanup\n" * length
    output = _bounded_output((padding + summary + "\n" + padding).encode())
    check = _coverage_check(cmd, output)
    assert expected not in check["output"]
    state = LoopState(chat_review_loop.LoopConfig(), "task", last_tree="new", checks=[check])
    restored = LoopState.from_json(state.to_json())
    assert f"C1 ({expected})" in v.summary(restored)
    assert v.test_count(dict(check, passed=False)) == 0


@pytest.mark.parametrize(
    "left,right",
    [
        (".venv-a/bin/pytest", ".venv-b/bin/pytest"),
        (".venv/bin/python -m pytest", "python -m pytest"),
        ("pytest", "pytest ."),
        ("env APP_ENV=testing pytest", "env APP_ENV=local pytest"),
    ],
)
def test_reporting_keeps_distinct_test_runners_separate(left, right):
    from polyglot_ai.core.review import loop_verification as v

    checks = [_coverage_check(cmd, "4 passed") for cmd in (left, right)]
    state = LoopState(chat_review_loop.LoopConfig(), "task", last_tree="new", checks=checks)
    text = v.summary(LoopState.from_json(state.to_json()))
    assert "C1 (4 passed), C2 (4 passed)" in text
    assert "same suite" not in text and state.checks_ok()


def test_legacy_checks_without_runner_identity_stay_separate():
    from polyglot_ai.core.review import loop_verification as v

    check = _coverage_check("pytest", "4 passed")
    for field in ("suite_id", "reported_tests", "tests_run"):
        check.pop(field)
    state = LoopState(
        chat_review_loop.LoopConfig(), "task", last_tree="new", checks=[check, dict(check)]
    )
    assert "C1 (4 passed), C2 (4 passed)" in v.summary(LoopState.from_json(state.to_json()))


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["review", "draft", "last round"])
async def test_new_scope_before_publication_requires_another_review(qtbot, project, during):
    async def correct():
        panel._input.setPlainText("Use five retries instead")
        panel._on_send()
        return _say("Draft") if during == "draft" else _verdict("approve")

    script = [_write(1, "src/upload.py", "retries = 3\n"), _say("Done")]
    if during == "draft":
        script.append(correct)
    script.extend([_write(2, "src/upload.py", "retries = 5\n"), _say("Updated")])
    builder = _Model("claude_oauth", script)
    reviewer = _Model(
        "openai_oauth", [_verdict("approve") if during == "draft" else correct, _verdict("approve")]
    )
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=1 if during == "last round" else 3)
    state = await _run(panel)
    assert state.answers == ["Use five retries instead"]
    if during == "last round":
        assert state.stop == Stop.ROUND_CAP and not state.reviewer_approved
        assert not state.approved and not state.draft
        assert chat_review_loop.resume_loop(panel, state, more=True)
        await panel._workflow_task
    assert state.stop == Stop.APPROVED
    assert state.round == 2 and len(reviewer.requests) == 2
    assert "Use five retries instead" in str(reviewer.requests[-1]["messages"])
    assert (project / "src/upload.py").read_text() == "retries = 5\n"


@pytest.mark.asyncio
async def test_builder_tool_limit_is_resumable_without_a_question(qtbot, project):
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "limit = 4\n"), _say("Done")])
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    panel._settings_for_test["ai.max_tool_rounds_total"] = 1
    state = await _run(panel)
    assert state.stop == Stop.STOPPED and not state.waiting_for_user
    assert "tool round limit reached" in "\n".join(_texts(panel))
    _resume(panel).click()
    await panel._workflow_task
    assert state.stop == Stop.APPROVED


@pytest.mark.asyncio
async def test_budget_shared_by_builder_and_reviewer_and_resumable(qtbot, project):
    answer = _say("Done")
    answer[-1].usage = {"prompt_tokens": 100}
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "limit = 4\n"), answer])
    builder.script[0][-1].usage = {"prompt_tokens": 10}
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    panel._settings_for_test["ai.task_tokens"] = 105
    state = await _run(panel)
    assert state.stop == Stop.STOPPED and not reviewer.requests
    assert LoopState.from_json(state.to_json()).task_input == 110
    panel._settings_for_test["ai.task_tokens"] = 0
    assert chat_review_loop.resume_loop(panel, state)
    await panel._workflow_task
    assert state.stop == Stop.APPROVED
    assert len([r for r in builder.requests if r["tools"]]) <= 3


@pytest.mark.asyncio
async def test_multiple_corrections_persist_before_extra_round(qtbot, project, db):
    corrections = ["Use five retries", "Update the docs too"]

    async def correct():
        for text in corrections:
            panel._input.setPlainText(text)
            panel._on_send()
        return _verdict("approve")

    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "limit = 4\n"), _say("Done")])
    reviewer = _Model("openai_oauth", [correct])
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=1)
    panel._db = db
    state = await _run(panel)
    assert state.stop == Stop.ROUND_CAP
    conv_id = panel._current_conversation.id
    saved = LoopState.from_json(await db.get_review_loop(conv_id))
    assert saved.answers == corrections and not saved.reviewer_approved
    messages = await db.get_messages(conv_id)
    assert [m["content"] for m in messages if m.get("task_id") == state.store][-2:] == corrections


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text", ["Can you use five retries instead?", "Any progress? Add tests too."]
)
async def test_questions_with_actionable_scope_still_require_review(qtbot, project, text):
    ref = []
    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "limit = 3\n"), _say("Done")])
    reviewer = _Model("openai_oauth", [_sends(ref, text, _verdict("approve"))])
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=1)
    ref.append(panel)
    state = await _run(panel)
    assert state.stop == Stop.ROUND_CAP and state.answers == [text]
    assert not state.reviewer_approved


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["resume", "stop", "changed", "correction"])
async def test_pause_during_checkout_holds_builder_write(qtbot, project, monkeypatch, action):
    from polyglot_ai.core.ai.task_run import TaskRun
    from polyglot_ai.core.ai.models import ToolCall
    from polyglot_ai.core.ai.tool_results import DeferredTool

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    state = LoopState(config=chat_review_loop.LoopConfig(), task="Build")
    state.builder_id = panel._get_selected_model()[0]
    loop = chat_review_loop.ReviewLoop(panel, state)
    panel._review_loop = loop
    run = panel._task_run = TaskRun(panel._setting, panel._add_system_message)
    monkeypatch.setattr(loop, "active", lambda: True)
    paused = asyncio.Event()
    validations = []

    async def checkout():
        validations.append(True)
        if len(validations) == 1:
            run.pause(True)
            paused.set()
        elif action == "changed":
            loop.checkout_error = "Checkout changed"
            return False
        return True

    monkeypatch.setattr(loop, "checkout_ready", checkout)
    path = project / "src/upload.py"
    original = path.read_text()
    args = json.dumps({"path": "src/upload.py", "content": "retries = 3\n"})
    call = ToolCall(id="write", function_name="file_write", arguments=args)
    task = asyncio.create_task(loop.execute(call, args))
    await asyncio.wait_for(paused.wait(), 2)
    assert not task.done() and path.read_text() == original
    if action == "stop":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert path.read_text() == original
        return
    if action == "correction":
        panel._streaming = True
        panel._input.setPlainText("Leave upload.py alone")
        panel._on_send()
    run.pause(False)
    result = await asyncio.wait_for(task, 5)
    assert len(validations) == 2
    if action == "correction":
        assert isinstance(result, DeferredTool)
    if action == "changed":
        assert result == "Checkout changed"
    assert path.read_text() == ("retries = 3\n" if action == "resume" else original)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [10, 15])
async def test_resume_builder_completion_check_once_after_budget_pause(qtbot, project, limit, db):
    from polyglot_ai.core.ai.task_memory import COMPLETION_CHECK

    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = 3\n"),
            _say("Done."),
            _write(2, "src/upload.py", "retries = 4\n"),
            _say("Checked."),
            _say("Draft"),
        ],
    )
    for step in builder.script:
        step[-1].usage = {"prompt_tokens": 5}
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    panel._db = db
    panel._settings_for_test.update({"ai.task_tokens": limit, "ai.completion_check": True})
    paused = await _run(panel)
    assert paused.stop == Stop.STOPPED and paused.pause_kind == "budget"
    conversation_id = panel._current_conversation.id
    panel = _panel(qtbot, project, builder, reviewer)
    panel._db = db
    await panel._load_conversation(conversation_id)
    state = panel._saved_loop
    assert state.completion_pending
    panel._settings_for_test.update({"ai.task_tokens": 0, "ai.completion_check": True})
    assert chat_review_loop.resume_loop(panel, state)
    await panel._workflow_task
    assert state.stop == Stop.APPROVED and not state.completion_pending
    assert builder.requests[2]["messages"][-1]["content"] == COMPLETION_CHECK
    assert builder.requests[3]["messages"][-1]["role"] == "tool"
    assert sum(m.content == COMPLETION_CHECK for m in panel._current_conversation.messages) == 1
    assert (project / "src/upload.py").read_text() == "retries = 4\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply,enabled,checks",
    [("Done.", True, 1), ("STATUS: completed", True, 0), ("Done.", False, 0)],
)
async def test_reopened_builder_remembers_tool_work_before_check(
    qtbot, project, db, reply, enabled, checks
):
    from polyglot_ai.core.ai.task_memory import COMPLETION_CHECK

    write = _write(1, "src/upload.py", "retries = 3\n")
    write[-1].usage = {"prompt_tokens": 5}
    builder = _Model("claude_oauth", [write, _say(reply), _say("Checked."), _say("Draft")])
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    panel._db = db
    panel._settings_for_test.update({"ai.task_tokens": 5, "ai.completion_check": enabled})
    paused = await _run(panel)
    assert paused.stop == Stop.STOPPED and paused.pause_kind == "budget"
    other = _panel(qtbot, project, builder, reviewer)
    other._db = db
    other._settings_for_test.update({"ai.task_tokens": 0, "ai.completion_check": enabled})
    await other._load_conversation(panel._current_conversation.id)
    state = other._saved_loop
    assert state.completion_due and not state.completion_pending
    assert chat_review_loop.resume_loop(other, state)
    await other._workflow_task
    assert state.stop == Stop.APPROVED and not state.completion_due
    assert (
        sum(m.content == COMPLETION_CHECK for m in other._current_conversation.messages) == checks
    )
    assert len(builder.requests) == 3 + checks


@pytest.mark.asyncio
async def test_guarded_retry_report_matches_budget(qtbot, project):
    from polyglot_ai.core.ai.stream_guard import guarded

    class Builder(_Model):
        first = True

        @guarded
        async def stream_chat(self, **kwargs):
            if self.first:
                self.first = False
                yield StreamChunk(
                    tool_calls=[{"index": 0, "function": {"name": "file_read", "arguments": "{"}}]
                )
                yield StreamChunk(
                    finish_reason="error",
                    error_kind="network",
                    usage={"prompt_tokens": 43, "completion_tokens": 2},
                )
                return
            async for chunk in super().stream_chat(**kwargs):
                yield chunk

    builder = Builder(
        "claude_oauth", [_write(1, "src/upload.py", "retries = 3\n"), _say("Done."), _say("Draft")]
    )
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    for step in builder.script + reviewer.script:
        step[-1].usage = {"prompt_tokens": 5}
    panel = _panel(qtbot, project, builder, reviewer)
    panel._settings_for_test["ai.task_retries"] = 1
    state = await _run(panel)
    assert state.stop == Stop.APPROVED and state.recoveries == 1
    assert sum(row["in"] for row in state.usage) == state.task_input == 63
    assert sum(row["out"] for row in state.usage) == 2
    assert len(state.usage) == 5


@pytest.mark.asyncio
async def test_switch_project_during_agent_reply_cannot_redirect_write(qtbot, project, tmp_path):
    from polyglot_ai.core.ai.models import Message
    from polyglot_ai.ui.panels.chat_panel import StreamOutcome

    other = tmp_path / "other"
    (other / "src").mkdir(parents=True)
    path = "src/upload.py"
    (other / path).write_text("second project")
    before = (project / path).read_text()

    async def switch():
        ops = FileOperations(EventBus())
        ops.set_project_root(other)
        panel._get_project_root = lambda: other
        panel.set_tools([], ToolRegistry(Sandbox(other), ops))
        return _write(1, path, "retries = 123\n")

    panel = _panel(qtbot, project, _Model("claude_oauth", [switch]), _Model("openai_oauth", []))
    panel._model_picker.select(BUILDER)
    panel.set_agent_mode(True, save=False)
    panel._current_conversation.messages.append(Message(role="user", content="Update retry limit"))
    assert await panel._stream_response() == StreamOutcome.CANCELLED
    assert (project / path).read_text() == before and (other / path).read_text() == "second project"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["network", "billing"])
async def test_failed_correction_during_completion_retry_stops_before_review(qtbot, project, error):
    text = "Also update README"

    async def correction():
        panel._input.setPlainText(text)
        panel._on_send()
        return [StreamChunk(finish_reason="error", error_kind="network", delta_content="Dropped")]

    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = 3\n"),
            _say("Done."),
            correction,
            [StreamChunk(finish_reason="error", error_kind=error, delta_content="Request failed")],
        ],
    )
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    panel._settings_for_test.update({"ai.task_retries": 1, "ai.completion_check": True})
    state = await _run(panel)
    assert state.stop == (Stop.LIMIT if error == "billing" else Stop.FAILED)
    assert not reviewer.requests and len(builder.requests) == 4
    assert builder.requests[-1]["messages"][-1]["content"] == text
    assert state.answers == [text] and not state.reviewer_approved


@pytest.mark.asyncio
async def test_failed_reviewer_retry_keeps_both_attempts(qtbot, project):
    from polyglot_ai.core.ai.stream_guard import guarded

    class Reviewer(_Model):
        @guarded
        async def stream_chat(self, **kwargs):
            async for chunk in super().stream_chat(**kwargs):
                yield chunk

    builder = _Model("claude_oauth", [_write(1, "src/upload.py", "retries = 3\n"), _say("Done.")])
    for step in builder.script:
        step[-1].usage = {"prompt_tokens": 5}
    reviewer = Reviewer(
        "openai_oauth",
        [
            [
                StreamChunk(delta_reasoning="Thinking"),
                StreamChunk(
                    finish_reason="error", error_kind="network", usage={"prompt_tokens": 43}
                ),
            ],
            [
                StreamChunk(
                    finish_reason="error",
                    error_kind="network",
                    delta_content="Dropped",
                    usage={"prompt_tokens": 5},
                )
            ],
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer)
    panel._settings_for_test["ai.task_retries"] = 1
    state = LoopState.from_json((await _run(panel)).to_json())
    assert state.stop == Stop.FAILED and state.recoveries == 1
    assert [row["in"] for row in state.usage] == [5, 5, 43, 5]
    assert sum(row["in"] for row in state.usage) == state.task_input == 58


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["builder", "reviewer"])
async def test_missing_queued_screenshot_blocks_approval_and_keeps_entire_batch(
    qtbot, project, tmp_path, stage, db
):
    shot = _screenshot(tmp_path)
    requests = ["Also add tests", "Apply this screenshot before approval"]

    async def queue():
        for text in requests:
            panel._input.setPlainText(text)
            panel._on_send()
        panel._message_queue.items[-1].images = [shot]
        Path(shot.path).unlink()
        return _say("Done.") if stage == "builder" else _verdict("approve")

    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = 3\n"),
            queue if stage == "builder" else _say("Done."),
            _say("STATUS: completed"),
        ],
    )
    reviewer = _Model("openai_oauth", [queue if stage == "reviewer" else _verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer)
    panel._db = db
    panel._settings_for_test["ai.completion_check"] = stage == "builder"
    state = await _run(panel)
    assert state.stop == Stop.NEEDS_YOU and state.waiting_for_user
    assert not state.answers and not state.approved and not state.draft
    assert panel._input.toPlainText() == "\n\n".join(requests)
    assert len(reviewer.requests) == int(stage == "reviewer")
    saved = LoopState.from_json(await db.get_review_loop(panel._current_conversation.id))
    assert saved.waiting_for_user and "Queued instructions" in saved.stop_detail
    assert not chat_review_loop.resume_loop(panel, state)
    answer = "Continue without the screenshot"
    panel._input.setPlainText(answer)
    panel._on_send()
    await panel._workflow_task
    assert state.answers == [answer]
    assert builder.requests[2]["messages"][-1]["content"] == answer


@pytest.mark.parametrize("change", ["deleted", "replaced"])
def test_queued_screenshot_dispatches_only_verified_bytes(qtbot, project, tmp_path, change):
    from polyglot_ai.core.review.loop import LoopConfig
    import base64
    from polyglot_ai.ui.panels.chat_queue import QueuedMessage

    panel = _panel(qtbot, project, _Model("claude_oauth", []), _Model("openai_oauth", []))
    state = LoopState(LoopConfig(), "Task", "openai:gpt-4o", "openai:gpt-4o")
    loop = chat_review_loop.ReviewLoop(panel, state)
    shot = _screenshot(tmp_path)
    path = Path(shot.path)
    expected = base64.b64encode(path.read_bytes()).decode()
    item = QueuedMessage("look", "look", panel._current_conversation, [shot])
    (prepared,) = loop.prepare_follow_ups([item])
    message = loop.follow_up(item, prepared)
    if change == "deleted":
        path.unlink()
    else:
        _screenshot(tmp_path, color=0xFF123456)
    (image,) = _image_parts(message.to_api_dict(include_images=True))
    assert image["image_url"]["url"] == "data:image/png;base64," + expected
    assert expected not in state.to_json()


@pytest.mark.asyncio
async def test_fork_saved_loop_keeps_verified_screenshot_without_approval(
    qtbot, project, tmp_path, db
):
    from types import SimpleNamespace
    from polyglot_ai.core.ai.models import Message
    from pathlib import Path

    panel = _panel(qtbot, project, _Model("openai_oauth", []), _Model("claude_oauth", []))
    panel._db = db
    state = LoopState(chat_review_loop.LoopConfig(), "Look", store="a" * 32)
    state.images = chat_review_loop._image_records([_screenshot(tmp_path)], answer=-1)
    image = chat_review_loop.loop_images(state, -1)[0]
    conv = panel._current_conversation
    conv.messages = [Message(role="user", task_id=state.store, content="Look", attachments=[image])]
    panel._review_loop = SimpleNamespace(state=state)
    await panel._persist_conversation()
    panel._review_loop = None
    row = (await db.get_messages(conv.id))[0]
    assert row["saved_images"][0]["sha256"] == state.images[0]["sha256"]
    await db.set_review_loop(conv.id, state.to_json())
    fork = await db.fork_conversation(conv.id, row["id"])
    assert not await db.get_review_loop(fork)
    await panel._load_conversation(fork)
    message = panel._current_conversation.messages[0]
    assert len(message.attachments) == 1
    assert message.attachments[0].image_data == image.image_data
    Path(image.path).unlink()
    await panel._load_conversation(fork)
    assert not panel._current_conversation.messages[0].attachments


@pytest.mark.asyncio
async def test_reopen_loop_resolves_identical_replacement_before_warning(
    qtbot, project, tmp_path, db, monkeypatch
):
    from pathlib import Path
    from polyglot_ai.core.ai.models import Message

    panel = _panel(qtbot, project, _Model("openai_oauth", []), _Model("claude_oauth", []))
    panel._db = db
    state = LoopState(chat_review_loop.LoopConfig(), "Look", store="a" * 32)
    state.project_key = panel._context_key(project)
    state.finish(Stop.STOPPED)
    state.images = chat_review_loop._image_records([_screenshot(tmp_path)], answer=-1)
    image = chat_review_loop.loop_images(state, -1)[0]
    conv = panel._current_conversation
    conv.messages = [Message(role="user", task_id=state.store, content="Look", attachments=[image])]
    await panel._persist_conversation()
    replacement = Path(image.path).rename(tmp_path / "attachments" / "replacement.png")
    state.images[0]["path"] = str(replacement)
    await db.set_review_loop(conv.id, state.to_json())
    notices = []
    monkeypatch.setattr(panel, "_add_system_message", notices.append)
    await panel._load_conversation(conv.id)
    message = panel._current_conversation.messages[0]
    assert message.attachments[0].image_data == image.image_data
    assert not any("saved screenshot is missing" in text for text in notices)
    replacement.unlink()
    await panel._load_conversation(conv.id)
    assert not panel._current_conversation.messages[0].attachments
    assert any("saved screenshot is missing" in text for text in notices)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True])
async def test_conflicting_saved_screenshot_uses_transcript_for_review_and_fork(
    qtbot, project, tmp_path, db, monkeypatch, missing
):
    from pathlib import Path
    from polyglot_ai.core.ai.models import Message

    panel = _panel(qtbot, project, _Model("openai_oauth", []), _Model("claude_oauth", []))
    panel._db = db
    state = LoopState(chat_review_loop.LoopConfig(), "Look", store="a" * 32)
    state.project_key = panel._context_key(project)
    state.finish(Stop.STOPPED)
    state.images = chat_review_loop._image_records(
        [_screenshot(tmp_path, "original.png")], answer=-1
    )
    original = chat_review_loop.loop_images(state, -1)[0]
    conv = panel._current_conversation
    conv.messages = [
        Message(role="user", task_id=state.store, content="Look", attachments=[original])
    ]
    await panel._persist_conversation()
    if missing:
        Path(original.path).unlink()
    state.images = chat_review_loop._image_records(
        [_screenshot(tmp_path, "different.png", 0xFF000000)], answer=-1
    )
    await db.set_review_loop(conv.id, state.to_json())
    notices = []
    monkeypatch.setattr(panel, "_add_system_message", notices.append)
    await panel._load_conversation(conv.id)
    assert any("screenshot records disagree" in n for n in notices)
    restored = panel._saved_loop
    assert restored.images[0]["path"] == original.path
    if missing:
        with pytest.raises(chat_review_loop.ImageUnavailable):
            chat_review_loop.loop_images(restored)
    else:
        assert chat_review_loop.loop_images(restored)[0].image_data == original.image_data
    mid = (await db.get_messages(conv.id))[0]["id"]
    fork = await db.fork_conversation(conv.id, mid)
    for cid in (conv.id, fork):
        await panel._load_conversation(cid)
        message = panel._current_conversation.messages[0]
        assert message.saved_images[0]["path"] == original.path
        if missing:
            assert not message.attachments
        else:
            assert message.attachments[0].image_data == original.image_data


@pytest.mark.parametrize(
    "change", [{"size": 12345}, {"mime_type": "image/jpeg"}, {"filename": "wrong.png"}]
)
def test_matching_digest_restores_chat_metadata_at_new_path(qapp, tmp_path, change):
    from types import SimpleNamespace
    from polyglot_ai.core.ai.models import Message

    state = LoopState(chat_review_loop.LoopConfig(), "Look", store="a" * 32)
    (original,) = chat_review_loop._image_records([_screenshot(tmp_path)], answer=-1)
    (copy,) = chat_review_loop._image_records([_screenshot(tmp_path, "copy.png")], answer=-1)
    state.images = [dict(original, path=copy["path"], **change)]
    msg = Message(role="user", task_id=state.store, content="Look", saved_images=[original])
    notices = []
    panel = SimpleNamespace(
        _current_conversation=SimpleNamespace(messages=[msg]), _add_system_message=notices.append
    )
    chat_review_loop._bind_images(panel, state)
    assert notices and not state.image_warning
    assert (
        state.images
        == msg.saved_images
        == [dict(original, path=copy["path"], original_path=original["path"])]
    )
    assert chat_review_loop.loop_images(state)[0].image_data == msg.attachments[0].image_data
    chat_review_loop._bind_images(panel, state)
    assert len(notices) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["missing", "changed", "valid"])
async def test_restore_and_fork_choose_only_verified_replacement(
    qtbot, project, tmp_path, db, replacement
):
    from pathlib import Path
    from polyglot_ai.core.ai.models import Message

    panel = _panel(qtbot, project, _Model("openai_oauth", []), _Model("claude_oauth", []))
    panel._db = db
    state = LoopState(chat_review_loop.LoopConfig(), "Look", store="a" * 32)
    state.project_key = panel._context_key(project)
    state.finish(Stop.STOPPED)
    state.images = chat_review_loop._image_records(
        [_screenshot(tmp_path, "original.png")], answer=-1
    )
    original = chat_review_loop.loop_images(state)[0]
    conv = panel._current_conversation
    conv.messages = [
        Message(role="user", task_id=state.store, content="Look", attachments=[original])
    ]
    await panel._persist_conversation()
    copy = _screenshot(tmp_path, "replacement.png")
    state.images[0]["path"] = copy.path
    if replacement == "missing":
        Path(copy.path).unlink()
    elif replacement == "changed":
        Path(copy.path).write_bytes(b"x" * original.size)
    else:
        Path(original.path).unlink()
    await db.set_review_loop(conv.id, state.to_json())
    mid = (await db.get_messages(conv.id))[0]["id"]
    fork = await db.fork_conversation(conv.id, mid)
    for cid in (conv.id, fork):
        await panel._load_conversation(cid)
        message = panel._current_conversation.messages[0]
        assert message.attachments[0].image_data == original.image_data
        assert message.saved_images[0]["path"] == (
            copy.path if replacement == "valid" else original.path
        )
        if cid == conv.id:
            assert not panel._saved_loop.image_warning
            assert (
                chat_review_loop.loop_images(panel._saved_loop)[0].image_data == original.image_data
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["delete", "change"])
async def test_screenshot_fallback_after_loading_chat_and_fork(
    qtbot, project, tmp_path, db, damage
):
    from pathlib import Path
    from polyglot_ai.core.ai.models import Message

    panel = _panel(qtbot, project, _Model("openai_oauth", []), _Model("claude_oauth", []))
    panel._db = db
    state = LoopState(chat_review_loop.LoopConfig(), "Look", store="a" * 32)
    state.project_key = panel._context_key(project)
    state.finish(Stop.STOPPED)
    state.images = chat_review_loop._image_records(
        [_screenshot(tmp_path, "original.png")], answer=-1
    )
    original = chat_review_loop.loop_images(state)[0]
    conv = panel._current_conversation
    conv.messages = [
        Message(role="user", task_id=state.store, content="Look", attachments=[original])
    ]
    await panel._persist_conversation()
    copy = _screenshot(tmp_path, "replacement.png")
    state.images[0]["path"] = copy.path
    await db.set_review_loop(conv.id, state.to_json())
    mid = (await db.get_messages(conv.id))[0]["id"]
    fork = await db.fork_conversation(conv.id, mid)
    await panel._load_conversation(conv.id)
    saved = panel._saved_loop
    assert chat_review_loop.loop_images(saved)[0].path == copy.path
    if damage == "delete":
        Path(copy.path).unlink()
    else:
        Path(copy.path).write_bytes(b"x" * original.size)
    assert chat_review_loop._ready_to_resume(panel, saved)
    assert panel._current_conversation.messages[0].attachments[0].path == original.path
    restored = LoopState.from_json(saved.to_json())
    assert chat_review_loop.loop_images(restored)[0].image_data == original.image_data
    await panel._load_conversation(fork)
    message = panel._current_conversation.messages[0]
    assert message.attachments[0].path == original.path
    Path(original.path).write_bytes(b"x" * original.size)
    assert not panel._verify_saved_images([message]) and not message.attachments
    with pytest.raises(chat_review_loop.ImageUnavailable):
        chat_review_loop.loop_images(restored)


@pytest.mark.asyncio
async def test_reopened_pre_discovery_scan_without_exclusions(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    setup = project / "setup.py"
    setup.write_text('open(".env.example")')
    state.approved["setup.py"] = ui.ship.fingerprint(project, "setup.py")
    await ui.show_card(panel, state)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping)
    assert not state.shipped.get("excluded")
    assert "setup.py" in state.shipped["missing_inputs"]
    state.shipped.update(setup_scan=19, missing_inputs="")
    assert "pending" in ui.published.blocker(state.shipped)
    loaded = panel._saved_loop = LoopState.from_json(state.to_json())
    ui.offer(panel, loaded)
    await _until(lambda: bool(loaded.shipped.get("missing_inputs")))
    assert ".env.example" in ui.published.blocker(loaded.shipped)


@pytest.mark.parametrize(
    "service,workdir,replaced",
    [
        ("frontend", "", False),
        ("frontend", "-w /app/backend", False),
        ("backend", "-w /app/frontend", False),
        ("backend", "-w /app/backend", True),
        ("backend", "", True),
    ],
)
def test_missing_runner_cannot_use_host_folder_to_mask_container_service(
    service, workdir, replaced
):
    missing = CommandStartError("Error executing command: No such file\n[exit code: 1]", 1)
    old = _coverage_check("pytest", missing, directory="backend")
    new = _coverage_check(f"docker compose exec {workdir} {service} pytest", directory="backend")
    state = LoopState(task="retry", config=chat_review_loop.LoopConfig(), checks=[old, new])
    saved = LoopState.from_json(state.to_json()).checks
    assert chat_review_loop.combine_checks(saved) == (saved[1:] if replaced else saved)


@pytest.mark.parametrize("failure", [_BLOCKED, CommandStartError("missing", 1)])
@pytest.mark.parametrize(
    "before,after,replaced",
    [
        ("env COMPOSE_PROJECT_NAME=private-alpha", "env COMPOSE_PROJECT_NAME=private-beta", False),
        ("env COMPOSE_PROJECT_NAME=private-alpha", "", False),
        ("", "COMPOSE_PROJECT_NAME=private-alpha", False),
        ("COMPOSE_FILE=private-alpha.yml", "COMPOSE_FILE=private-beta.yml", False),
        (
            "env COMPOSE_FILE='private-alpha one.yml'",
            "env COMPOSE_FILE='private-alpha two.yml'",
            False,
        ),
        ("env COMPOSE_FILE=private-alpha.yml", "/usr/bin/env COMPOSE_FILE=private-alpha.yml", True),
        (
            "env COMPOSE_PROJECT_NAME=private-alpha COMPOSE_FILE=a.yml",
            "env COMPOSE_FILE=a.yml COMPOSE_PROJECT_NAME=private-alpha",
            True,
        ),
        (
            "env COMPOSE_PROJECT_NAME=private-alpha",
            "env CI=1 COMPOSE_PROJECT_NAME=private-alpha",
            True,
        ),
        (
            "env COMPOSE_PROJECT_NAME=private-alpha",
            "env COMPOSE_PROJECT_NAME=private-alpha env -u COMPOSE_PROJECT_NAME",
            False,
        ),
        ("env COMPOSE_PROJECT_NAME=private-alpha env -i", "env -i", True),
        (
            "env COMPOSE_PROJECT_NAME=private-alpha env COMPOSE_PROJECT_NAME=private-beta",
            "env COMPOSE_PROJECT_NAME=private-beta",
            True,
        ),
    ],
)
def test_compose_env_identity_survives_review_reload(failure, before, after, replaced):
    old = _coverage_check(f"{before} docker compose exec -T backend pytest".strip(), failure)
    new = _coverage_check(f"{after} docker compose run --rm backend pytest".strip(), "3 passed")
    state = LoopState(task="retry", config=chat_review_loop.LoopConfig(), checks=[old, new])
    saved = state.to_json()
    assert "private-alpha" not in saved and "private-beta" not in saved
    checks = LoopState.from_json(saved).checks
    assert len(checks) == 2
    assert chat_review_loop.combine_checks(checks) == (checks[1:] if replaced else checks)


def test_old_compose_fingerprint_cannot_claim_default_project():
    from polyglot_ai.core.review.execution_checks import _scope_hash

    old = _coverage_check(
        "env COMPOSE_PROJECT_NAME=private-alpha docker compose exec backend pytest", _BLOCKED
    )
    # Previous releases omitted the environment when hashing the launch.
    old["test_scope"].pop("container_version")
    old["test_scope"]["container"] = _scope_hash(
        [{"project": _scope_hash(["docker", "compose"]), "service": "backend"}]
    )
    new = _coverage_check("docker compose run --rm backend pytest", "3 passed")
    assert chat_review_loop.combine_checks([old, new]) == [old, new]


@pytest.mark.parametrize("failure", [_BLOCKED, CommandStartError("missing", 1)])
@pytest.mark.parametrize("legacy", [(0,), (1,), (0, 1)])
def test_legacy_compose_retry_requires_current_identity_on_both_sides(failure, legacy):
    command = "env COMPOSE_PROJECT_NAME=alpha docker compose exec backend pytest"
    old = _coverage_check(command, failure)
    new = _coverage_check(
        "env COMPOSE_PROJECT_NAME=beta docker compose run --rm backend pytest", "3 passed"
    )
    # Simulate the collision from versions that hashed only CLI options.
    old["test_scope"]["container"] = new["test_scope"]["container"]
    state = LoopState(task="retry", config=chat_review_loop.LoopConfig(), checks=[old, new])
    for index in legacy:
        state.checks[index]["test_scope"].pop("container_version")
    saved = LoopState.from_json(state.to_json()).checks
    assert len(saved) == 2
    assert chat_review_loop.combine_checks(saved) == saved
    retry = _coverage_check(command, "3 passed")
    combined = chat_review_loop.combine_checks([saved[0], retry])
    assert len(combined) == 1 and combined[0]["passed"]


@pytest.mark.parametrize("suffix", [" pytest", ""])
@pytest.mark.parametrize("same", [True, False])
def test_compose_file_retry_uses_selected_service_and_saved_identity(tmp_path, suffix, same):
    folder = tmp_path / "ci"
    folder.mkdir()
    for name in ("private one.yml", "private two.yml"):
        (folder / name).write_text(
            "services:\n  backend:\n    image: python\n    command: [pytest]\n"
        )
    (folder / "compose.yml").write_text("services:\n  backend:\n    entrypoint: echo\n")

    def check(command, result):
        messages = _command_result(command, result)
        messages[0].tool_calls[0].arguments = json.dumps(dict(command=command, workdir="ci"))
        return checks_run(messages, {"check": "snapshot"}, root=tmp_path)[0]

    old = check(
        "env COMPOSE_FILE='private one.yml' docker compose exec backend pytest tests/unit", _BLOCKED
    )
    which = "one" if same else "two"
    new = check(
        f"env COMPOSE_FILE=missing.yml env COMPOSE_FILE='private {which}.yml' docker compose run --rm backend{suffix}",
        "3 passed",
    )
    assert new["passed"]
    data = LoopState(
        task="retry", config=chat_review_loop.LoopConfig(), checks=[old, new]
    ).to_json()
    assert "private one" not in data and "private two" not in data
    saved = LoopState.from_json(data).checks
    assert len(saved) == 2
    assert chat_review_loop.combine_checks(saved) == (saved[1:] if same else saved)


@pytest.mark.parametrize(
    "selector,options",
    [
        ("missing.yml", ""),
        ("../outside.yml", ""),
        ("unsafe.yml", ""),
        ("ci.yml:other.yml", ""),
        ("ci.yml,other.yml COMPOSE_PATH_SEPARATOR=,", ""),
        ("ci.yml", "-f missing.yml"),
        ("", ""),
        ("-", ""),
    ],
)
def test_compose_file_retry_rejects_unresolved_selection(tmp_path, selector, options):
    root = tmp_path / "project"
    root.mkdir()
    manifest = "services:\n  backend:\n    image: python\n    command: [pytest]\n"
    for path in (root / "compose.yml", root / "ci.yml", tmp_path / "outside.yml"):
        path.write_text(manifest)
    (root / "unsafe.yml").write_text("services:\n  backend:\n    entrypoint: echo\n")
    command = f"env COMPOSE_FILE={selector} docker compose {options} run backend"
    for suffix in ("", " pytest"):
        assert not checks_run(
            _command_result(command + suffix, "3 passed"), {"check": "snapshot"}, root=root
        )


@pytest.mark.parametrize("suffix", ["", " pytest"])
def test_compose_run_cli_file_controls_service_even_with_env_selector(tmp_path, suffix):
    safe = "services:\n  backend:\n    image: python\n    command: [pytest]\n"
    (tmp_path / "ci.yml").write_text(safe)
    (tmp_path / "blocked.yml").write_text(safe + "    entrypoint: echo\n")
    for env_file, cli_file, allowed in (
        ("ci.yml", "ci.yml", True),
        ("blocked.yml", "ci.yml", True),
        ("ci.yml", "blocked.yml", False),
    ):
        command = (
            f"env COMPOSE_FILE={env_file} docker compose -f {cli_file} run --rm backend{suffix}"
        )
        results = _service_result(tmp_path, command, "3 passed")
        assert bool(results) is allowed
        if allowed:
            assert results[0]["passed"]


@pytest.mark.parametrize(
    "wrapper",
    [
        "uv run",
        "poetry run",
        "pipenv run",
        "bundle exec",
        "pnpm exec",
        "npx --yes",
        "/usr/bin/uv run poetry run",
    ],
)
@pytest.mark.parametrize("suffix", [" pytest", ""])
def test_wrapped_compose_retry_validates_selected_service(tmp_path, wrapper, suffix):
    (tmp_path / "compose.yml").write_text(
        "services:\n  backend:\n    image: python\n    command: [pytest]\n"
    )
    selected = tmp_path / "private-ci.yml"
    selected.write_text(
        "services:\n  backend:\n    image: python\n    entrypoint: echo\n    command: [pytest]\n"
    )
    prefix = "env COMPOSE_FILE=private-ci.yml docker compose"
    old = _service_result(tmp_path, f"{prefix} exec backend pytest tests/unit", _BLOCKED)
    cmd = f"env COMPOSE_FILE=ignored.yml {wrapper} {prefix} run --rm backend{suffix}"
    assert not _service_result(tmp_path, cmd, "pytest\n[exit code: 0]")
    assert not chat_review_loop.check_command(_shell(1, cmd), tmp_path)
    if suffix:
        (failed,) = _service_result(tmp_path, cmd, "1 failed\n[exit code: 1]")
        assert not failed["passed"] and failed["unresolved_runner"]
    selected.write_text("services:\n  backend:\n    image: python\n    command: [pytest]\n")
    (new,) = _service_result(tmp_path, cmd, "3 passed")
    assert new["passed"] and "private-ci" not in new["command"]
    assert len(old) == 1 and chat_review_loop.combine_checks([*old, new]) == [new]


@pytest.mark.parametrize(
    "option",
    ["-v ./frontend:/app", "--volume ./frontend:/app:ro", "--volume=cache:/app", "-v=/app"],
)
@pytest.mark.parametrize(
    "launcher", ["docker compose", "uv run docker-compose", "poetry run podman compose"]
)
def test_compose_volume_retry_cannot_replace_project_evidence(tmp_path, option, launcher):
    from polyglot_ai.core.review import execution_checks

    (tmp_path / "compose.yml").write_text(
        "services:\n  backend:\n    image: python\n    working_dir: /app\n    command: [pytest]\n"
    )
    old = _service_result(tmp_path, f"{launcher} exec backend pytest tests/unit", _BLOCKED)
    assert len(old) == 1
    run = f"{launcher} run --rm {option} backend"
    for command in (run, run + " pytest"):
        assert not _service_result(tmp_path, command, "3 passed")
        assert not chat_review_loop.check_command(_shell(1, command), tmp_path)
    assert not execution_checks.test_scope(run + " pytest")
    assert not _service_result(None, run + " pytest", "3 passed")
    (failed,) = _service_result(tmp_path, run + " pytest", "1 failed\n[exit code: 1]")
    assert not failed["passed"] and failed["unresolved_runner"]
    # The same token in runner arguments is verbosity, not a bind mount.
    (passed,) = _service_result(tmp_path, f"{launcher} run --rm backend pytest -v", "3 passed")
    assert passed["passed"] and chat_review_loop.combine_checks([*old, passed]) == [passed]


@pytest.mark.asyncio
async def test_reopen_reinspects_old_commit_even_without_exclusions(qtbot, project, monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping and "Verify local commit…" in _buttons(panel))
    assert not state.shipped.get("excluded")
    state.shipped["setup_scan"] = 19
    loaded = panel._saved_loop = LoopState.from_json(state.to_json())
    assert "pending" in ui.published.blocker(loaded.shipped)
    ui.offer(panel, loaded)
    await _until(lambda: loaded.shipped.get("setup_scan") == ui.published.SETUP_SCAN)
    assert not ui.published.blocker(loaded.shipped)


def test_directory_question_answered_locally_even_with_strict_loop_settings(qtbot, project):
    builder, reviewer = _Model("claude_oauth", []), _Model("openai_oauth", [])
    panel = _panel(qtbot, project, builder, reviewer, require_functional=True, from_commit=True)
    panel._settings_for_test["review_loop.enabled"] = True
    (project / ".env.example").write_text("PORT=8000\n")
    panel._input.setPlainText("what is our work direatory")
    panel._on_send()
    assert not panel._review_loop and not panel._saved_loop
    assert not builder.requests and not reviewer.requests
    assert str(project) in panel._current_conversation.messages[-1].content
    assert panel._current_conversation.messages[-1].origin == "app"
    assert not panel._input.toPlainText() and panel._loop_enabled()
    assert (project / ".env.example").read_text() == "PORT=8000\n"


@pytest.mark.asyncio
async def test_inspection_cannot_write_or_execute_and_next_build_is_normal(qtbot, project):
    builder = _Model("claude_oauth", [_write(3, "src/upload.py", "new\n"), _say("Done.")])
    selected = _Model(
        "openai_oauth",
        [
            _write(1, "src/upload.py", "unsafe\n"),
            _run_command(2, "pytest"),
            _say("Explained."),
            _verdict("approve"),
        ],
    )
    panel = _panel(qtbot, project, builder, selected)
    panel._settings_for_test["review_loop.enabled"] = True
    panel.set_agent_mode(True, save=False)
    panel._input.setPlainText("Explain how authentication works.")
    panel._on_send()
    await asyncio.wait_for(panel._stream_task, timeout=10)
    assert not builder.requests
    assert "Read-only review" in selected.requests[0]["system"]
    assert (project / "src/upload.py").read_text() == "retries = 0\n"
    blocked = [
        m
        for m in panel._current_conversation.messages
        if m.role == "tool" and "Blocked by read-only" in m.content
    ]
    assert len(blocked) == 2
    panel._input.setPlainText("Fix the upload")
    panel._on_send()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    assert panel._saved_loop.converged
    assert (project / "src/upload.py").read_text() == "new\n"


@pytest.mark.asyncio
async def test_test_request_runs_only_named_suite_no_unrelated_smoke(qtbot, project, monkeypatch):
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "unsafe"),
            _run_command(2, "python scripts/smoke_test.py"),
            _run_command(3, "pytest"),
            _say("Tests passed."),
        ],
    )
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer, from_commit=True, require_functional=True)
    panel._settings_for_test["review_loop.enabled"] = True
    (project / ".env.example").write_text("PORT=8000\n")
    calls = []

    async def execute(name, args):
        calls.append((name, json.loads(args)["command"]))
        return "2 passed"

    approvals = []

    async def approve(name, args):
        approvals.append(json.loads(args)["command"])
        return True

    monkeypatch.setattr(panel, "_request_tool_approval", approve)
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: True)
    monkeypatch.setattr(panel._tool_registry, "execute", execute)
    panel._input.setPlainText("Can you run pytest?")
    panel._on_send()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    state = panel._saved_loop
    assert state.verification_only and state.converged, state.stop_detail
    assert not state.verification_plan and not state.approved
    assert approvals == ["pytest"]
    assert calls == [("shell_exec", "pytest")]
    assert (project / "src/upload.py").read_text() == "retries = 0\n"
    assert panel._settings_for_test["review_loop.config"]["from_commit"]


@pytest.mark.asyncio
async def test_initial_work_and_directory_facts_reach_reviewer_without_private_text(
    qtbot, project, monkeypatch
):
    from polyglot_ai.core.ai.tool_results import ToolContent
    from polyglot_ai.core.review.loop import report

    builder = _Model(
        "claude_oauth", [_run_command(1, "pwd"), _say(f"Working in `{project}`. private reply")]
    )
    reviewer = _Model("openai_oauth", [_verdict("approve")])
    panel = _panel(qtbot, project, builder, reviewer, from_commit=True)
    (project / "README.md").write_text("earlier work\n")

    async def execute(name, args):
        return ToolContent(str(project) + "\n")

    monkeypatch.setattr(panel._tool_registry, "execute", execute)
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel, "Check the directory and the current change")
    prompt = reviewer.requests[0]["messages"][0]["content"]
    assert "already had uncommitted changes" in prompt and "unchanged since this loop" in prompt
    assert "pwd returned" in prompt and "Builder reply contains" in prompt
    assert "private reply" not in prompt and str(project) not in prompt
    restored = LoopState.from_json(state.to_json())
    assert restored.preexisting_paths == ["README.md"]
    assert "Already changed when the loop started" in report(restored, {})
    assert not state.checks


@pytest.mark.asyncio
async def test_local_directory_answer_saved_without_classification_or_loop(
    qtbot, project, tmp_path
):
    from polyglot_ai.core.database import Database

    db = Database(tmp_path / "local.db")
    await db.init()
    try:
        builder, reviewer = _Model("claude_oauth", []), _Model("openai_oauth", [])
        panel = _panel(qtbot, project, builder, reviewer)
        panel._settings_for_test["review_loop.enabled"] = True
        panel._db = db
        panel._input.setPlainText("pwd")
        panel._on_send()
        await panel._stream_task
        conv = panel._current_conversation
        saved = await db.get_messages(conv.id)
        assert [m["role"] for m in saved] == ["user", "assistant"]
        assert str(project) in saved[1]["content"]
        panel._input.setPlainText("Keep my draft")
        panel._regenerate_last()
        await panel._stream_task
        assert panel._input.toPlainText() == "Keep my draft"
        assert [m.role for m in panel._current_conversation.messages] == ["user", "assistant"]
        assert str(project) in panel._current_conversation.messages[-1].content
        assert not await db.get_review_loop(conv.id)
        assert not builder.requests and not reviewer.requests
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_identical_unverified_requirement_pauses_and_accepts_clarification(qtbot, project):
    row = dict(text="Confirm the retry limit", status="unverified", note="Missing evidence")
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = forever\n"),
            _say("Done."),
            _say("Still checking."),
            _write(2, "src/upload.py", "retries = 3\n"),
            _say("F1: fixed — set to three."),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(findings=[FINDING], requirements=[row]),
            _verdict(
                previous=[{"id": "F1", "status": "open"}],
                requirements=[dict(row, note="Still missing evidence")],
            ),
            _verdict(
                "approve",
                previous=[{"id": "F1", "status": "fixed"}],
                requirements=[
                    dict(row, id="R1", status="met", note="src/upload.py:1"),
                    dict(
                        id="R2",
                        text="The limit should be three.",
                        status="met",
                        note="src/upload.py:1",
                    ),
                ],
            ),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=4)
    state = await _run(panel)
    assert state.stop == Stop.NEEDS_YOU and state.waiting_for_user, state.stop_detail
    assert "same unverified requirement" in state.stop_detail and len(reviewer.requests) == 2
    assert state.stopped_in == Phase.FIX.value
    panel._input.setPlainText("The limit should be three.")
    panel._on_send()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    assert state.converged and state.round == 3, state.stop_detail
    assert (project / "src/upload.py").read_text() == "retries = 3\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("question", INSPECTIONS)
@pytest.mark.parametrize("reopen", [False, True])
async def test_routing_inspection_regenerate_after_tool_result(
    qtbot, project, tmp_path, question, reopen, monkeypatch
):
    from polyglot_ai.core.database import Database

    # Keep background history classification from consuming a scripted tool call.
    async def ignore_category(*args):
        pass

    monkeypatch.setattr(ChatPanel, "_auto_classify_new_conversation", ignore_category)
    db = Database(tmp_path / "inspection.db")
    await db.init()
    try:
        selected = _Model(
            "openai_oauth",
            [
                _run_command(1, "pytest"),
                _say("Here is how."),
                _write(2, "src/upload.py", "unsafe"),
                _say("Explained."),
            ],
        )
        builder = _Model("claude_oauth", [])
        panel = _panel(qtbot, project, builder, selected)
        panel._settings_for_test["review_loop.enabled"] = True
        panel.set_agent_mode(True, save=False)
        panel._db = db if reopen else None
        panel._input.setPlainText(question)
        panel._on_send()
        await asyncio.wait_for(panel._stream_task, timeout=10)
        if reopen:
            conv_id = panel._current_conversation.id
            assert conv_id
            panel = _panel(qtbot, project, builder, selected)
            panel._db = db
            panel.set_agent_mode(True, save=False)
            await panel._load_conversation(conv_id)
        panel._settings_for_test["review_loop.enabled"] = False
        panel._regenerate_last()
        await asyncio.wait_for(panel._stream_task, timeout=10)
        assert not builder.requests
        assert len(selected.requests) == 4
        assert all("Read-only review" in req["system"] for req in selected.requests)
        assert (project / "src/upload.py").read_text() == "retries = 0\n"
        assert "Blocked by read-only" in panel._current_conversation.messages[-2].content
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("text,allowed,blocked", TEST_REQUESTS)
async def test_routing_verification_matrix(
    qtbot, project, monkeypatch, tmp_path, text, allowed, blocked
):
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "unsafe"),
            _run_command(2, blocked),
            _run_command(3, allowed),
            _say("Done."),
        ],
    )
    panel = _panel(
        qtbot, project, builder, _Model("openai_oauth", [_verdict("approve")]), from_commit=True
    )
    panel._settings_for_test["review_loop.enabled"] = True
    pdf = tmp_path / "output.pdf"
    pdf.write_bytes(b"fixture")
    panel._attachments._pending.append(
        dict(path=pdf, filename=pdf.name, size=7, mime_type="application/pdf")
    )
    seen = []

    async def approve(name, args):
        seen.append(("approve", json.loads(args)["command"]))
        return True

    async def execute(name, args):
        seen.append(("execute", json.loads(args)["command"]))
        return "PASS runtime\nPASS functional\n2 passed"

    monkeypatch.setattr(panel, "_request_tool_approval", approve)
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: True)
    monkeypatch.setattr(panel._tool_registry, "execute", execute)
    panel._input.setPlainText(text)
    panel._on_send()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    state = panel._saved_loop
    assert seen == [("approve", allowed), ("execute", allowed)]
    assert state.verification_only and state.converged, state.stop_detail
    assert state.test_instruction == text and "[Attached: output.pdf" in state.task
    assert LoopState.from_json(state.to_json()).checks_ok()
    assert (project / "src/upload.py").read_text() == "retries = 0\n"


@pytest.mark.asyncio
async def test_routing_unverified_approval_pauses_despite_passing_smoke(
    qtbot, project, monkeypatch
):
    from polyglot_ai.core.review.loop import report

    row = dict(text="Add a retry limit", status="unverified", note="No proof")
    panel, _, _ = _checks_panel(
        qtbot,
        project,
        monkeypatch,
        [_run_command(2, "python scripts/smoke_test.py"), _say("Done.")],
        [_verdict("approve", requirements=[row])],
        lambda command: "PASS runtime\nPASS functional",
        require_functional=True,
    )
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: False)
    state = await _run(panel)
    assert state.checks_ok()
    assert state.stop == Stop.NEEDS_YOU and state.waiting_for_user, state.stop_detail
    assert not state.approved and not state.draft and not state.reviewer_approved
    assert "could not verify any" in state.stop_detail
    text = report(state, {})
    assert "request unverified" in text and "Level 4" not in text
    assert "Independent review · Approved" not in text


@pytest.mark.asyncio
async def test_routing_unverified_answer_at_cap_needs_consent_and_reaches_builder(
    qtbot, project, monkeypatch
):
    row = dict(text="Add a retry limit", status="unverified", note="No proof")
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = 3\n"),
            _say("Done."),
            _say("Confirmed the limit on line 1."),
        ],
    )
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict("approve", requirements=[row]),
            _verdict(
                "approve", requirements=[dict(row, id="R1", status="met", note="src/upload.py:1")]
            ),
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=1)
    state = await _run(panel)
    assert state.stop == Stop.NEEDS_YOU and not state.approved
    answer = "Three."
    panel._input.setPlainText(answer)
    monkeypatch.setattr(chat_review_loop, "_confirm_extra_round", lambda *_: False)
    panel._on_send()
    assert panel._input.toPlainText() == answer and not state.answers
    assert state.config.max_rounds == 1 and len(builder.requests) == 2
    monkeypatch.setattr(chat_review_loop, "_confirm_extra_round", lambda *_: True)
    panel._on_send()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    assert state.config.max_rounds == state.round == 2 and state.converged, state.stop_detail
    assert [m["content"] for m in builder.requests[2]["messages"] if m["role"] == "user"].count(
        answer
    ) == 1
    assert answer in reviewer.requests[-1]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_routing_clarification_gets_another_round_even_with_same_finding(qtbot, project):
    row = dict(text="Confirm the retry limit", status="unverified", note="Missing evidence")
    builder = _Model(
        "claude_oauth",
        [
            _write(1, "src/upload.py", "retries = forever\n"),
            _say("Done."),
            _say("Still checking."),
            _write(2, "src/upload.py", "retries = 3\n"),
            _say("F1: fixed — set to three."),
            _say("Checked again."),
        ],
    )
    still_open = _verdict(previous=[{"id": "F1", "status": "open"}], requirements=[row])
    reviewer = _Model(
        "openai_oauth",
        [
            _verdict(findings=[FINDING], requirements=[row]),
            still_open,
            still_open,
            still_open,
        ],
    )
    panel = _panel(qtbot, project, builder, reviewer, max_rounds=5)
    state = await _run(panel)
    assert state.stop == Stop.NEEDS_YOU and state.round == 2
    panel._input.setPlainText("Three.")
    panel._on_send()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    assert state.stop == Stop.NEEDS_YOU and state.round == 4, state.stop_detail
    assert [m["content"] for m in builder.requests[3]["messages"] if m["role"] == "user"].count(
        "Three."
    ) == 1
    assert "same unverified requirement" in state.stop_detail
    assert (project / "src/upload.py").read_text() == "retries = 3\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("passes", [True, False])
async def test_routing_real_pytest_integration(qtbot, project, monkeypatch, tmp_path, passes):
    """Only model replies and the approval click are scripted. Execute pytest in a real checkout."""
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    (project / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    (project / "test_example.py").write_text(f"def test_example(): assert {passes}\n")
    before = _git(project, "status", "--porcelain")
    command = "python -m pytest -q"
    builder = _Model(
        "claude_oauth",
        [
            _run_command(1, "npm test"),
            _run_command(2, command),
            _say("Finished."),
        ],
    )
    panel = _panel(
        qtbot,
        project,
        builder,
        _Model("openai_oauth", [_verdict("approve")]),
        from_commit=True,
        require_functional=True,
    )
    panel._settings_for_test["review_loop.enabled"] = True
    pdf = tmp_path / "result.pdf"
    pdf.write_bytes(b"fixture")
    panel._attachments._pending.append(
        dict(path=pdf, filename=pdf.name, size=7, mime_type="application/pdf")
    )
    approved = []

    async def approve(name, args):
        approved.append(json.loads(args)["command"])
        return approved[-1] == command

    monkeypatch.setattr(panel, "_request_tool_approval", approve)
    monkeypatch.setattr(panel._tool_registry, "needs_approval", lambda *a, **kw: True)
    panel._input.setPlainText("Please run pytest -q and summarize the results.")
    panel._on_send()
    await asyncio.wait_for(panel._workflow_task, timeout=30)
    state = panel._saved_loop
    assert approved == [command]
    assert state.verification_only and not state.approved
    assert state.converged == passes, (state.stop_detail, state.checks)
    assert [(c["passed"], c["exit"]) for c in state.checks] == [(passes, 0 if passes else 1)]
    assert LoopState.from_json(state.to_json()).checks_ok() == passes
    assert before == _git(project, "status", "--porcelain")


def test_guided_verification_presets_dependencies_and_custom_commands(qtbot, project):
    from polyglot_ai.core.review import guided_verification as g, published
    from polyglot_ai.ui.dialogs.commit_verification import GuidedVerification

    dialog = GuidedVerification(
        None, project, "a" * 40, {"failed_commands": published.command_key("npm test")}
    )
    qtbot.addWidget(dialog)
    dialog.open()
    steps = (
        g.Check("Validate", "go mod verify", level=g.Level.QUICK),
        g.Check("Install", "npm ci", setup=True),
        g.Check("Test", "npm test", needs=("npm ci",)),
        g.Check("Build", "npm run build", level=g.Level.FULL, needs=("npm ci",)),
        g.Check("Browser", "npm run test:e2e", level=g.Level.FULL, problem="Missing tool"),
    )
    dialog.populate(g.Plan(("Node.js",), steps, ()))
    assert dialog.selection == steps[:3] and dialog.action.isEnabled()
    assert "Retry needed" in dialog.items[2][1].text()
    dialog.level.setCurrentIndex(g.Level.QUICK)
    assert dialog.selection == steps[:1]
    dialog.level.setCurrentIndex(g.Level.FULL)
    assert dialog.selection == steps[:4]
    dialog.items[1][1].click()
    assert dialog.selection == steps[:1]
    dialog.items[2][1].click()
    assert dialog.selection == steps[:3]
    dialog.setTextValue("npm ci && npm test")
    assert not dialog.action.isEnabled() and not dialog.add.isEnabled()
    dialog.setTextValue("python check.py")
    dialog.add.click()
    assert dialog.selection[-1].command == "python check.py" and not dialog.textValue()
    assert not dialog.items[4][1].isEnabled()
    dialog.reject()


@pytest.mark.asyncio
async def test_guided_verification_end_to_end_runs_real_tests_on_commit(
    qtbot, project, monkeypatch
):
    from polyglot_ai.core.review import published
    from polyglot_ai.ui.dialogs.commit_verification import GuidedVerification, VerificationProgress

    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    test = project / "test_committed.py"
    test.write_text("def test_committed(): assert True\n")
    _git(project, "add", ".")
    _git(project, "commit", "-qm", "add tests")
    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping and "Verify local commit…" in _buttons(panel))
    test.write_text("def test_committed(): assert False\n")
    _buttons(panel)["Verify local commit…"].click()
    dialog = panel.findChild(GuidedVerification)
    await _until(lambda: len(dialog.selection) == 2)
    assert "install_sha" not in state.shipped
    assert any("pytest" in s.command for s in dialog.selection)
    dialog.action.click()
    await _until(lambda: "install_sha" in state.shipped and not panel._shipping, timeout=20)
    progress = panel.findChild(VerificationProgress)
    assert progress.done_running and progress.results == ["passed", "passed"]
    assert len(published.commands(state.shipped, "passed")) == 2
    assert not published.outstanding(state.shipped)
    assert "assert False" in test.read_text()
    progress.reject()


@pytest.mark.asyncio
async def test_guided_verification_cancel_before_detection_does_not_execute(
    qtbot, project, monkeypatch
):
    from polyglot_ai.core.review import guided_verification as g
    from polyglot_ai.ui.dialogs.commit_verification import GuidedVerification

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping and "Verify local commit…" in _buttons(panel))
    finished = asyncio.Event()

    async def slow(*args, **kwargs):
        await asyncio.sleep(0.03)
        finished.set()
        return g.Plan(("Python",), (g.Check("Test", "pytest"),), ())

    monkeypatch.setattr(g, "suggest", slow)
    _buttons(panel)["Verify local commit…"].click()
    dialog = panel.findChild(GuidedVerification)
    dialog.reject()
    await asyncio.wait_for(finished.wait(), 3)
    assert "install_sha" not in state.shipped and not panel._shipping


@pytest.mark.asyncio
async def test_guided_verification_orphan_nested_check_requires_exact_setup_and_folder(
    db, qtbot, monkeypatch, project
):
    from types import SimpleNamespace as NS
    from PyQt6.QtWidgets import QWidget
    from polyglot_ai.core.review import guided_verification as g, published
    from polyglot_ai.core.review.loop import LoopConfig
    from polyglot_ai.ui.panels.chat_merge import Card
    from polyglot_ai.ui.dialogs.commit_verification import GuidedVerification, VerificationProgress

    for folder in ("web", "mobile"):
        (project / folder).mkdir()
        (project / folder / "package.json").write_text(
            '{"scripts":{"test":"jest","build":"vite build"}}'
        )
        (project / folder / "package-lock.json").write_text("{}")
    _git(project, "add", ".")
    _git(project, "commit", "-qm", "two packages")
    head = _git(project, "rev-parse", "HEAD").strip()
    url = "https://github.com/acme/app/pull/9"
    state = LoopState(LoopConfig(), "task", project_key="project")
    state.shipped = dict(
        pr=url,
        commit=head,
        snapshot_sha=head,
        setup_check="checked",
        setup_scan=published.SETUP_SCAN,
    )
    target = g.Check("Test", "npm run test", "web")
    published.record_check(state.shipped, head, target.key, "failed")
    conv = await db.create_conversation("old", "m")
    await db.set_review_loop(conv, state.to_json())
    await db.delete_conversation(conv)
    calls = []

    async def run(folder, command, **kwargs):
        calls.append((folder.name, command))
        return "passed"

    monkeypatch.setattr(published, "run_in_copy", run)
    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda program, *args, **kw: (
            "npm" if program == "npm" else real_which(program, *args, **kw)
        ),
    )
    card = QWidget()
    qtbot.addWidget(card)
    card.panel = NS(
        _db=db,
        _context_key=lambda root: "project",
        _shipping=False,
        _workflow_running=False,
        _streaming=False,
        _add_system_message=lambda msg: None,
    )
    card.project, card.url, card.head = project, url, head
    card.snapshot = NS(head=head)
    card.current = lambda: True
    card.busy = False
    card.controls = card.reload = lambda: None
    card.retry_orphan = lambda steps: Card.retry_orphan(card, steps)
    card.recoverable = await db.orphan_checks(url, head, "project")
    await card.retry_orphan((g.Check("Test", "npm run test", "mobile"),))
    assert not calls
    Card.retry_check(card)
    dialog = card.findChild(GuidedVerification)
    await _until(lambda: len(dialog.items) > 0)
    assert [(s.directory, s.command) for s in dialog.selection] == [
        ("web", "npm ci"),
        ("web", "npm run test"),
    ]
    dialog.action.click()
    await _until(lambda: len(calls) == 2 and not card.busy)
    assert calls == [("web", "npm ci"), ("web", "npm run test")]
    assert not await db.orphan_checks(url, head, "project")
    card.findChild(VerificationProgress).reject()


def test_guided_verification_custom_typed_during_discovery_runs_last(qtbot, project):
    from polyglot_ai.core.review import guided_verification as g
    from polyglot_ai.ui.dialogs.commit_verification import GuidedVerification

    dialog = GuidedVerification(None, project, "a" * 40, {})
    qtbot.addWidget(dialog)
    dialog.open()
    dialog.setTextValue("python setup.py")
    dialog.add.click()
    assert not dialog.add.isEnabled() and not dialog.items
    assert dialog.textValue() == "python setup.py"
    host = g.Check("Setup", "npm ci", setup=True)
    config = g.Check("Compose", "docker compose config --quiet")
    dialog.populate(g.Plan(("npm", "Docker Compose"), (host, config), ()))
    assert dialog.add.isEnabled()
    dialog.add.click()
    for _, box in dialog.items:
        box.setChecked(True)
    assert dialog.selection == (config, host, g.Check.manual("python setup.py"))
    assert [s for s, _ in dialog.items] == list(dialog.selection)
    dialog.reject()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "generated,command",
    [
        (True, "npm test"),
        (True, "npm run test:ci"),
        (False, "npm run test:ci"),
        (False, "node scripts/check.js"),
        (True, "env CI=true npm test"),
        (False, "env CI=true node check.js"),
        (True, "node_modules/.bin/vitest run"),
        (True, "npx --no-install playwright test"),
    ],
)
async def test_guided_verification_deleted_chat_recovers_custom_with_its_install(
    db, qtbot, monkeypatch, project, generated, command
):
    from types import SimpleNamespace as NS
    from PyQt6.QtWidgets import QWidget
    from polyglot_ai.core.review import guided_verification as g, published
    from polyglot_ai.ui.panels.chat_merge import Card
    from polyglot_ai.ui.dialogs.commit_verification import GuidedVerification, VerificationProgress

    scripts = {"test:ci": "jest --ci"}
    if generated:
        scripts["test"] = "jest"
    (project / "package.json").write_text(json.dumps({"scripts": scripts}))
    (project / "package-lock.json").write_text("{}")
    _git(project, "add", ".")
    _git(project, "commit", "-qm", "package")
    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping and "Verify local commit…" in _buttons(panel))
    head = state.shipped["commit"]
    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, *a, **kw: "npm" if name == "npm" else real_which(name, *a, **kw),
    )
    seen = []

    async def run(folder, cmd, **kw):
        seen.append((folder, cmd))
        return "failed" if len(seen) == 2 else "passed"

    monkeypatch.setattr(published, "run_in_copy", run)
    _buttons(panel)["Verify local commit…"].click()
    original = panel.findChild(GuidedVerification)
    await _until(lambda: original.loaded)
    original.clear_checks()
    if generated:
        next(box for s, box in original.items if s.command == "npm ci").click()
    else:
        original.setTextValue("npm ci")
        original.add.click()
    if command == "npm test":
        next(box for s, box in original.items if s.command == command).click()
    else:
        original.setTextValue(command)
    original.action.click()
    await _until(lambda: len(seen) == 2 and not panel._shipping)
    panel.findChild(VerificationProgress).reject()
    key = published.command_key(command)
    links = {key: [published.command_key("npm ci")]}
    assert published.retry_plan(state.shipped) == links
    assert "test:ci" not in json.dumps(state.shipped) and "npm ci" not in json.dumps(state.shipped)
    # Retyping an automatic check and adding setup afterwards cannot clear it.
    retry = GuidedVerification(None, project, head, state.shipped)
    qtbot.addWidget(retry)
    retry.populate(g.discover(project))
    retry.clear_checks()
    retry.setTextValue(command)
    assert not retry.action.isEnabled()
    retry.add.click()
    retry.setTextValue("npm ci")
    assert not retry.action.isEnabled()
    retry.reject()
    state.project_key = "same-project"
    url = "https://github.com/example/app/pull/125"
    state.shipped["pr"] = url
    conv = await db.create_conversation("old", "m")
    await db.set_review_loop(conv, LoopState.from_json(state.to_json()).to_json())
    await db.delete_conversation(conv)
    card = QWidget()
    qtbot.addWidget(card)
    card.panel = NS(
        _db=db,
        _context_key=lambda path: "same-project",
        _shipping=False,
        _workflow_running=False,
        _streaming=False,
        _add_system_message=lambda msg: None,
    )
    card.project, card.head, card.url = project, head, url
    card.snapshot = NS(head=head)
    card.busy = False
    card.current = lambda: True
    card.controls = card.reload = lambda: None
    card.retry_orphan = lambda steps: Card.retry_orphan(card, steps)
    card.recoverable = await db.orphan_checks(url, head, "same-project", include_setup=True)
    assert card.recoverable == links
    assert not await db.orphan_checks(url, head, "different-project", include_setup=True)
    await card.retry_orphan(command)
    await card.retry_orphan((g.Check.manual(command), g.Check.manual("npm ci")))
    await card.retry_orphan((g.Check.manual("npm install"), g.Check.manual(command)))
    assert len(seen) == 2
    Card.retry_check(card)
    dialog = card.findChild(GuidedVerification)
    await _until(lambda: dialog.loaded)
    if command == "npm test":
        assert [s.command for s in dialog.selection] == ["npm ci", "npm test"]
        assert dialog.action.isEnabled()
        dialog.items[1][1].click()
    assert [s.command for s in dialog.selection] == ["npm ci"]
    assert not dialog.action.isEnabled()
    dialog.setTextValue("npm run deploy")
    assert not dialog.action.isEnabled()
    dialog.setTextValue(command)
    assert dialog.action.isEnabled()
    dialog.items[0][1].click()
    assert not dialog.action.isEnabled()
    dialog.items[0][1].click()
    dialog.action.click()
    await _until(lambda: len(seen) == 4 and not card.busy)
    assert [c for _, c in seen] == ["npm ci", command] * 2
    assert seen[0][0] != seen[2][0] == seen[3][0]
    assert not await db.publication_problem(url, head)
    card.findChild(VerificationProgress).reject()


@pytest.mark.parametrize(
    "setup",
    [
        ("npm install", "npm ci"),
        ("npm ci", "npm install"),
        ("env CI=true npm ci",),
        ("env CI=true npm install", "npm ci"),
    ],
)
async def test_guided_verification_restores_saved_install_order(qtbot, project, monkeypatch, setup):
    from polyglot_ai.core.review import guided_verification as g, published
    from polyglot_ai.ui.dialogs.commit_verification import GuidedVerification

    (project / "package.json").write_text('{"scripts":{"test:ci":"node check.js"}}')
    _git(project, "add", ".")
    _git(project, "commit", "-qm", "custom scripts")
    head = _git(project, "rev-parse", "HEAD").strip()
    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, *a, **kw: "npm" if name == "npm" else real_which(name, *a, **kw),
    )
    cmd = "env CI=true npm run test:ci"
    steps = g.execution_plan([g.Check.manual(x) for x in (*setup, cmd)])
    assert g.setup_links(steps)[cmd] == setup
    record = {"commit": head}
    published.record_check(record, head, cmd, "failed", prerequisites=setup)
    assert "CI=true" not in json.dumps(record)
    pending = published.retry_plan(record)
    dialog = GuidedVerification(None, project, head, record, recovery=True)
    qtbot.addWidget(dialog)
    dialog.populate(await g.suggest(project, head, recovery=pending))
    if setup[0].startswith("env"):
        dialog.setTextValue("env CI=false npm ci")
        assert not dialog.add.isEnabled()
        dialog.setTextValue(setup[0])
        assert dialog.add.isEnabled()
        dialog.add.click()
    assert not dialog.action.isEnabled()
    dialog.setTextValue(cmd)
    assert dialog.action.isEnabled()
    assert tuple(s.command for s in dialog.selection) == (*setup, cmd)
    assert g.matching_steps(dialog.selection, pending) == dialog.selection
    if len(setup) > 1:
        reversed_steps = g.execution_plan([g.Check.manual(x) for x in (*reversed(setup), cmd)])
        assert not g.matching_steps(reversed_steps, pending)
    dialog.reject()


async def test_guided_verification_orphan_preserves_partial_smoke_failure(
    db, monkeypatch, tmp_path
):
    from types import SimpleNamespace as NS
    from polyglot_ai.ui.panels.chat_merge import Card, published
    from polyglot_ai.core.review.loop import LoopState, LoopConfig
    from polyglot_ai.core.sandbox import Sandbox

    url = "https://github.com/acme/app/pull/44"
    head = "c" * 40
    command = "docker compose run --rm api python scripts/smoke_test.py --persistence"
    state = LoopState(LoopConfig(), "task", project_key="project")
    state.shipped = dict(
        pr=url,
        commit=head,
        snapshot_sha=head,
        setup_check="checked",
        setup_scan=published.SETUP_SCAN,
    )
    replies = iter(
        [
            ("FAIL persistence", 1),
            ("PASS functional", 0),
            ("FAIL browser", 0),
            ("PASS persistence\nPASS functional", 0),
            ("PASS functional\nPASS browser\nPASS persistence", 0),
        ]
    )

    async def run(*a, **kw):
        return next(replies)

    monkeypatch.setattr(Sandbox, "exec_command", run)
    monkeypatch.setattr(published, "_program_problem", lambda *a: "")

    async def check(root, sha, cmd, current):
        return await published.run_in_copy(root, cmd)

    monkeypatch.setattr(published, "clean_check", check)
    first = await published.run_in_copy(tmp_path, command)
    published.record_check(state.shipped, head, command, first)
    conv = await db.create_conversation("Original", "m")
    await db.set_review_loop(conv, state.to_json())
    await db.delete_conversation(conv)
    messages = []
    panel = NS(
        _db=db,
        _context_key=lambda root: "project",
        _shipping=False,
        _workflow_running=False,
        _streaming=False,
        _add_system_message=messages.append,
    )
    card = NS(
        panel=panel,
        project=tmp_path,
        url=url,
        head=head,
        snapshot=NS(head=head),
        busy=False,
        current=lambda: True,
        controls=lambda: None,
        reload=lambda: None,
    )
    for goal in ["persistence", "browser", "browser"]:
        messages.clear()
        await Card.retry_orphan(card, command)
        assert await db.publication_problem(url, head)
        assert any(goal in m for m in messages)
        assert not any("Retry passed" in m for m in messages)
    await Card.retry_orphan(card, command)
    assert not await db.publication_problem(url, head)
    assert "Retry passed" in messages[-1]


async def test_guided_verification_retry_separates_saved_setups(db, qtbot, project, monkeypatch):
    from types import SimpleNamespace as NS
    from PyQt6.QtWidgets import QWidget
    from polyglot_ai.ui.panels.chat_merge import Card, published
    from polyglot_ai.core.review import guided_verification as g
    from polyglot_ai.ui.dialogs.commit_verification import GuidedVerification

    (project / "package.json").write_text('{"scripts":{"test:ci":"node check.js"}}')
    _git(project, "add", ".")
    _git(project, "commit", "-qm", "custom scripts")
    head = _git(project, "rev-parse", "HEAD").strip()
    url = "https://github.com/acme/app/pull/50"
    cmd = "npm run test:ci"
    orders = [("npm ci --offline", "npm install"), ("npm install", "npm ci --offline")]
    for order in orders:
        record = dict(
            pr=url,
            commit=head,
            snapshot_sha=head,
            setup_check="checked",
            setup_scan=published.SETUP_SCAN,
        )
        published.record_check(record, head, cmd, "failed", prerequisites=order)
        origin = await db.create_conversation("original", "model")
        await db.set_review_loop(origin, json.dumps({"project_key": "project", "shipped": record}))
        await db.delete_conversation(origin)
    calls, messages = [], []

    async def run(folder, command, **kwargs):
        calls.append(command)
        return "passed"

    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, *a, **kw: "npm" if name == "npm" else real_which(name, *a, **kw),
    )
    monkeypatch.setattr(published, "run_in_copy", run)
    card = QWidget()
    qtbot.addWidget(card)
    card.panel = NS(
        _db=db,
        _context_key=lambda path: "project",
        _shipping=False,
        _workflow_running=False,
        _streaming=False,
        _add_system_message=messages.append,
    )
    card.project, card.url, card.head = project, url, head
    card.snapshot = NS(head=head)
    card.current = lambda: True
    card.busy = False
    card.controls = card.reload = lambda: None
    for index, order in enumerate(orders):
        plan = await db.orphan_checks(url, head, "project", include_setup=True)
        dialog = GuidedVerification(
            None,
            project,
            head,
            {"failed_commands": published.command_key(cmd)},
            recovery=True,
            retry_plan=plan,
        )
        qtbot.addWidget(dialog)
        dialog.populate(await g.suggest(project, head, recovery=plan))
        dialog.setTextValue(cmd)
        assert not dialog.action.isEnabled()
        dialog.setTextValue("npm ci")
        assert not dialog.add.isEnabled()
        dialog.setTextValue("npm ci --offline")
        assert dialog.add.isEnabled()
        dialog.add.click()
        dialog.setTextValue(cmd)
        assert dialog.action.isEnabled()
        assert [s.command for s in dialog.selection] == [*order, cmd]
        await Card.retry_orphan(card, dialog.selection)
        assert calls[-3:] == [*order, cmd]
        assert bool(await db.publication_problem(url, head)) == (index == 0)
        assert ("remaining checks" in messages[-1]) == (index == 0)
        dialog.reject()


async def test_interrupted_verification_failed_save_keeps_publication_blocked(
    qtbot, project, monkeypatch
):
    from polyglot_ai.ui.dialogs.commit_verification import GuidedVerification, VerificationProgress
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    panel, state, _ = await _ready_to_ship(qtbot, project, monkeypatch)
    _buttons(panel)["Commit"].click()
    await _until(lambda: not panel._shipping and "Verify local commit…" in _buttons(panel))
    attempts = []

    async def check(*args):
        return "passed"

    async def failed_write(*args):
        attempts.append(1)
        return False

    monkeypatch.setattr(ui.published, "clean_check", check)
    monkeypatch.setattr(ui, "_save", failed_write)
    _buttons(panel)["Verify local commit…"].click()
    page = panel.findChild(GuidedVerification)
    await _until(lambda: page.loaded)
    page.clear_checks()
    page.setTextValue("python setup.py")
    page.accept()
    await _until(lambda: bool(attempts) and not panel._shipping)
    dialog = panel.findChild(VerificationProgress)
    assert dialog.results == ["incomplete"] and dialog.retry_plan
    assert ui.published.outstanding(state.shipped) == {ui.published.command_key("python setup.py")}
    assert len(attempts) == 1
