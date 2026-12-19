"""Workflow steps that run on a model of their own (``model:`` in the YAML).

One model does a task and another reviews it, without the user
switching between them. The chat is put on each step's model as the
step starts and returned to the model it was on when the workflow ends.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from polyglot_ai.core.ai.models import StreamChunk
from polyglot_ai.core.workflow_engine import (
    WorkflowDefinition,
    WorkflowInput,
    WorkflowLoader,
    WorkflowStep,
    step_model,
)
from polyglot_ai.ui.panels import chat_workflows
from polyglot_ai.ui.panels.chat_panel import ChatPanel, StreamOutcome

CLAUDE = "anthropic:claude-opus-4-8"
SONNET = "anthropic:claude-sonnet-5"
GPT = "openai:gpt-5.5"


class _Entry:
    def __init__(self, provider_name, provider_display, model_id):
        self.provider_name = provider_name
        self.provider_display = provider_display
        self.model_id = model_id


class _ProviderManager:
    has_providers = True

    def __init__(self, entries):
        self.entries = entries

    async def get_all_models(self):
        return self.entries


_LIVE = [
    _Entry("anthropic", "Anthropic", "claude-opus-4-8"),
    _Entry("anthropic", "Anthropic", "claude-sonnet-5"),
    _Entry("openai", "OpenAI", "gpt-5.5"),
    _Entry("openai", "OpenAI", "o4-mini"),
]


class _Chat:
    """A chat panel whose replies are recorded instead of requested."""

    def __init__(self, qtbot, monkeypatch) -> None:
        self.panel = ChatPanel()
        qtbot.addWidget(self.panel)
        self.panel.set_provider_manager(_ProviderManager(list(_LIVE)))
        self.steps: list[tuple[str, str]] = []  # (model the reply ran on, the prompt)
        self.said: list[str] = []
        self.during = None  # called with the step number while its reply "streams"
        monkeypatch.setattr(self.panel, "_stream_response", self._reply)
        monkeypatch.setattr(self.panel, "_add_system_message", self.said.append)
        monkeypatch.setattr(self.panel, "_add_message_widget", lambda *a, **kw: None)

    async def ready(self, model: str = CLAUDE) -> "_Chat":
        await self.panel.populate_models()
        assert self.panel._model_picker.select(model)
        return self

    async def _reply(self) -> StreamOutcome:
        prompt = self.panel._current_conversation.messages[-1].content
        model = self.panel._model_picker.current_id()
        self.steps.append((model, prompt))
        # As the real reply does: the conversation is now on this model.
        self.panel._remember_conversation_model(model)
        if self.during is not None:
            await self.during(len(self.steps))
        return StreamOutcome.COMPLETED

    @property
    def model(self) -> str:
        return self.panel._model_picker.current_id()

    @property
    def models_used(self) -> list[str]:
        return [model for model, _prompt in self.steps]

    def heard(self, text: str) -> bool:
        return any(text in said for said in self.said)

    async def run(self, definition, inputs=None) -> None:
        chat_workflows.start_workflow(self.panel, definition, dict(inputs or {}))
        for _ in range(200):
            if not self.panel._workflow_running:
                break
            await asyncio.sleep(0.01)
        assert not self.panel._workflow_running


def _workflow(*steps: tuple[str, str], inputs=()) -> WorkflowDefinition:
    """Steps given as ``(name, model)``."""
    return WorkflowDefinition(
        name="Two models",
        inputs=[WorkflowInput(name=name, required=required) for name, required in inputs],
        steps=[WorkflowStep(name=name, prompt=f"do {name}", model=model) for name, model in steps],
    )


# ── The YAML ─────────────────────────────────────────────────────────


def test_a_step_can_name_its_model(tmp_path: Path):
    path = tmp_path / "pair.yml"
    path.write_text(
        "name: Pair\n"
        "steps:\n"
        "  - name: Write\n"
        "    prompt: write it\n"
        "  - name: Review\n"
        "    model: gpt-5.5\n"
        "    prompt: review it\n",
        encoding="utf-8",
    )

    definition = WorkflowLoader._load_file(path)

    assert [(s.name, s.model) for s in definition.steps] == [("Write", ""), ("Review", "gpt-5.5")]


def test_workflows_written_before_this_load_as_they_did():
    definition, error = WorkflowLoader.load("security-audit", None)

    assert not error
    assert all(step.model == "" for step in definition.steps)


def test_a_model_can_come_from_an_input():
    definition = _workflow(("Review", "{{reviewer}}"), inputs=[("reviewer", True)])

    assert step_model(definition.steps[0], definition, {"reviewer": " gpt-5.5 "}) == "gpt-5.5"


def test_an_optional_input_left_out_means_the_starting_model():
    definition = _workflow(("Implement", "{{implementer}}"), inputs=[("implementer", False)])

    assert step_model(definition.steps[0], definition, {}) == ""


def test_a_placeholder_that_is_no_input_is_an_error_not_the_starting_model():
    """A typo would have the first model review its own work, unnoticed."""
    definition = _workflow(("Review", "{{reveiwer}}"), inputs=[("reviewer", True)])

    with pytest.raises(ValueError, match="reveiwer"):
        step_model(definition.steps[0], definition, {"reviewer": "gpt-5.5"})


# ── Running ──────────────────────────────────────────────────────────


async def test_each_step_runs_on_the_model_it_names(qtbot, monkeypatch):
    chat = await _Chat(qtbot, monkeypatch).ready(CLAUDE)

    await chat.run(_workflow(("Implement", ""), ("Review", "gpt-5.5"), ("Fix", "")))

    assert chat.models_used == [CLAUDE, GPT, CLAUDE]
    assert [prompt.rsplit("\n", 1)[-1] for _m, prompt in chat.steps] == [
        "do Implement",
        "do Review",
        "do Fix",
    ]


async def test_a_step_without_a_model_goes_back_to_the_starting_one(qtbot, monkeypatch):
    """Not to whatever the step before it was on."""
    chat = await _Chat(qtbot, monkeypatch).ready(SONNET)

    await chat.run(_workflow(("Review", "gpt-5.5"), ("Fix", "")))

    assert chat.models_used == [GPT, SONNET]


async def test_the_chat_is_back_on_its_own_model_afterwards(qtbot, monkeypatch):
    chat = await _Chat(qtbot, monkeypatch).ready(CLAUDE)

    await chat.run(_workflow(("Implement", ""), ("Review", "gpt-5.5")))

    assert chat.model == CLAUDE
    assert chat.panel._current_conversation.model == CLAUDE  # and reopens on it
    assert chat.heard("Back on Claude Opus 4.8 (Anthropic)")
    assert chat.panel._workflow_models is None


async def test_the_banner_and_each_step_say_which_model(qtbot, monkeypatch):
    chat = await _Chat(qtbot, monkeypatch).ready(CLAUDE)

    await chat.run(_workflow(("Implement", ""), ("Review", "gpt-5.5")))

    assert chat.heard("Models: Implement → Claude Opus 4.8 (Anthropic); Review → GPT-5.5 (OpenAI)")
    assert chat.heard("**Step 1/2: Implement** · Claude Opus 4.8 (Anthropic)")
    assert chat.heard("**Step 2/2: Review** · GPT-5.5 (OpenAI)")


async def test_a_name_is_matched_the_way_slash_model_matches_it(qtbot, monkeypatch):
    chat = await _Chat(qtbot, monkeypatch).ready(CLAUDE)

    await chat.run(_workflow(("A", "openai:gpt-5.5"), ("B", "sonnet"), ("C", "GPT-5.5")))

    assert chat.models_used == [GPT, SONNET, GPT]


async def test_a_model_that_is_not_offered_stops_it_before_anything_is_sent(qtbot, monkeypatch):
    """Found at step two, step one's request would already be spent."""
    chat = await _Chat(qtbot, monkeypatch).ready(CLAUDE)

    await chat.run(_workflow(("Implement", ""), ("Review", "gemini-9-ultra")))

    assert chat.steps == []
    assert chat.heard("was not started") and chat.heard("Step 2 (Review)")
    assert chat.heard("“gemini-9-ultra”")
    assert chat.model == CLAUDE and chat.panel._current_conversation is None


async def test_a_misspelt_placeholder_stops_it_too(qtbot, monkeypatch):
    chat = await _Chat(qtbot, monkeypatch).ready(CLAUDE)
    definition = _workflow(("Review", "{{reveiwer}}"), inputs=[("reviewer", True)])

    await chat.run(definition, {"reviewer": "gpt-5.5"})

    assert chat.steps == []
    assert chat.heard("was not started") and chat.heard("reveiwer")


async def test_a_workflow_that_names_no_model_is_left_as_it_was(qtbot, monkeypatch):
    chat = await _Chat(qtbot, monkeypatch).ready(SONNET)

    await chat.run(_workflow(("One", ""), ("Two", "")))

    assert chat.models_used == [SONNET, SONNET]
    assert not chat.heard("Models:") and not chat.heard("Back on")
    assert chat.heard("**Step 1/2: One**") and not chat.heard("**Step 1/2: One** ·")


async def test_naming_the_model_already_selected_changes_nothing(qtbot, monkeypatch):
    chat = await _Chat(qtbot, monkeypatch).ready(GPT)

    await chat.run(_workflow(("One", "gpt-5.5"), ("Two", "")))

    assert chat.models_used == [GPT, GPT]
    assert not chat.heard("Models:") and not chat.heard("Back on")


async def test_a_model_the_user_picks_during_the_run_is_kept(qtbot, monkeypatch):
    """Their choice came after the workflow's, so the workflow doesn't undo it."""
    chat = await _Chat(qtbot, monkeypatch).ready(CLAUDE)

    async def pick_another(step: int) -> None:
        if step == 2:
            chat.panel._model_picker.select("openai:o4-mini", by_user=True)

    chat.during = pick_another
    await chat.run(_workflow(("Implement", ""), ("Review", "gpt-5.5")))

    assert chat.model == "openai:o4-mini"
    assert not chat.heard("Back on")


async def test_a_step_that_fails_still_returns_the_chat_to_its_model(qtbot, monkeypatch):
    chat = await _Chat(qtbot, monkeypatch).ready(CLAUDE)

    async def fail(step: int) -> None:
        raise RuntimeError("the provider refused")

    chat.during = fail
    await chat.run(_workflow(("Review", "gpt-5.5"), ("Fix", "")))

    assert chat.models_used == [GPT]
    assert chat.model == CLAUDE
    assert chat.heard("Workflow error at step 1")


async def test_a_model_that_goes_away_mid_run_stops_the_workflow_there(qtbot, monkeypatch):
    """Signed out while step one ran: step two is not run on some other model."""
    chat = await _Chat(qtbot, monkeypatch).ready(CLAUDE)

    async def sign_out_of_openai(step: int) -> None:
        picker = chat.panel._model_picker
        picker.set_options([o for o in picker.options() if o.provider != "openai"])

    chat.during = sign_out_of_openai
    await chat.run(_workflow(("Implement", ""), ("Review", "gpt-5.5"), ("Fix", "")))

    assert chat.models_used == [CLAUDE]
    assert chat.heard("no longer available")
    assert chat.heard("1/3 steps partial")


async def test_cancelling_returns_the_chat_to_its_model(qtbot, monkeypatch):
    chat = await _Chat(qtbot, monkeypatch).ready(CLAUDE)

    async def cancel(step: int) -> None:
        raise asyncio.CancelledError

    chat.during = cancel
    await chat.run(_workflow(("Review", "gpt-5.5"), ("Fix", "")))

    assert chat.model == CLAUDE and chat.heard("Workflow cancelled.")


# ── The bundled workflow ─────────────────────────────────────────────


async def test_implement_and_review_runs_the_review_on_the_second_model(qtbot, monkeypatch):
    chat = await _Chat(qtbot, monkeypatch).ready(CLAUDE)
    monkeypatch.setattr(chat.panel, "_get_project_root", lambda: None)

    chat_workflows.handle_workflow_command(
        chat.panel, 'implement-and-review --task "add a retry to the uploader" --reviewer gpt-5.5'
    )
    for _ in range(200):
        if not chat.panel._workflow_running:
            break
        await asyncio.sleep(0.01)

    assert chat.models_used == [CLAUDE, GPT, CLAUDE]
    assert chat.heard("Read only")
    implement, review, fix = (prompt for _model, prompt in chat.steps)
    assert "add a retry to the uploader" in implement and "add a retry" in review
    assert "review only" in review and "git_diff" in review
    assert "{{" not in implement + review + fix
    assert chat.model == CLAUDE


async def test_implement_and_review_can_name_both_models(qtbot, monkeypatch):
    chat = await _Chat(qtbot, monkeypatch).ready("openai:o4-mini")
    monkeypatch.setattr(chat.panel, "_get_project_root", lambda: None)

    chat_workflows.handle_workflow_command(
        chat.panel, "implement-and-review --task x --reviewer gpt-5.5 --implementer sonnet"
    )
    for _ in range(200):
        if not chat.panel._workflow_running:
            break
        await asyncio.sleep(0.01)

    assert chat.models_used == [SONNET, GPT, SONNET]
    assert chat.model == "openai:o4-mini"


async def test_implement_and_review_needs_a_reviewer(qtbot, monkeypatch):
    chat = await _Chat(qtbot, monkeypatch).ready(CLAUDE)
    monkeypatch.setattr(chat.panel, "_get_project_root", lambda: None)

    chat_workflows.handle_workflow_command(chat.panel, "implement-and-review --task x")

    assert chat.steps == [] and chat.heard("`--reviewer`")


@pytest.mark.parametrize("reviewer", ["", GPT])
async def test_early_user_pick_changes_return_model_only(qtbot, monkeypatch, reviewer):
    chat = await _Chat(qtbot, monkeypatch).ready()

    async def pick(step):
        if step == 1:
            chat.panel._model_picker.select("openai:o4-mini", by_user=True)

    chat.during = pick
    await chat.run(_workflow(("Build", ""), ("Review", reviewer), ("Fix", "")))
    assert chat.models_used == [CLAUDE, reviewer or CLAUDE, CLAUDE]
    assert chat.model == chat.panel._current_conversation.model == "openai:o4-mini"


async def test_local_override_needs_consent_before_first_step(qtbot, monkeypatch, tmp_path):
    from PyQt6.QtWidgets import QMessageBox

    chat = await _Chat(qtbot, monkeypatch).ready()
    workflow = _workflow(("Build", ""), ("Review", GPT))
    workflow.source_path = tmp_path / "implement-and-review.yml"
    prompts = []

    def decline(box):
        prompts.append(box.informativeText())
        return QMessageBox.StandardButton.Cancel

    monkeypatch.setattr(QMessageBox, "exec", decline)
    await chat.run(workflow)
    assert GPT in prompts[0] and CLAUDE in prompts[0]
    assert not chat.steps and chat.panel._current_conversation is None
    monkeypatch.setattr(QMessageBox, "exec", lambda box: QMessageBox.StandardButton.Yes)
    await chat.run(workflow)
    assert chat.models_used == [CLAUDE, GPT]


def test_invalid_permissions_do_not_grant_standard_access(tmp_path):
    path = tmp_path / "review.yml"
    path.write_text("steps:\n  - name: Check\n    prompt: check\n    permissions: read_ony\n")
    assert WorkflowLoader._load_file(path) is None


async def test_stop_before_first_tick_cleans_up(qtbot, monkeypatch):
    chat = await _Chat(qtbot, monkeypatch).ready()
    chat_workflows.start_workflow(chat.panel, _workflow(("Review", GPT)), {})
    chat.panel._stop_generation()
    await asyncio.sleep(0.01)
    assert not chat.steps and chat.heard("0/1 steps partial")
    assert chat.panel._workflow_task is None and chat.panel._workflow_models is None


def _use_stream(chat, stream):
    panel = chat.panel
    panel._stream_response = ChatPanel._stream_response.__get__(panel)

    def resolve(full):
        name, model = full.split(":", 1)
        return SimpleNamespace(name=name, display_name="Test", stream_chat=stream), model

    panel._provider_manager.get_provider_for_model = resolve


@pytest.mark.parametrize(
    "reason", ["error", "length", None, "exception", "stop_button", "missing", "wrong"]
)
async def test_incomplete_first_stream_never_advances(qtbot, monkeypatch, reason):
    chat = await _Chat(qtbot, monkeypatch).ready()
    calls = []

    async def stream(**request):
        calls.append(request["model"])
        if reason == "exception":
            raise RuntimeError("provider error")
        if reason == "stop_button":
            asyncio.get_running_loop().call_soon(chat.panel._stop_btn.click)
            await asyncio.sleep(0.1)
        yield StreamChunk(delta_content="partial", finish_reason=reason)

    _use_stream(chat, stream)
    if reason in ("missing", "wrong"):
        guess = (SimpleNamespace(name="openai_oauth", stream_chat=stream), "gpt-5.5")
        chat.panel._provider_manager.get_provider_for_model = lambda _: (
            None if reason == "missing" else guess
        )
    await chat.run(_workflow(("Review", GPT), ("Fix", "")))
    assert calls == ([] if reason in ("missing", "wrong") else ["gpt-5.5"])
    assert chat.heard("0/2 steps partial") and chat.model == CLAUDE
    assert not chat.panel._streaming and chat.panel._workflow_task is None
    if reason == "stop_button":
        assert chat.heard("Workflow cancelled.")


@pytest.mark.parametrize("finish", ["stop", "error", "pause", "cancel", "exception"])
async def test_review_permissions_and_tool_followup(qtbot, monkeypatch, finish):
    chat = await _Chat(qtbot, monkeypatch).ready()
    panel = chat.panel
    panel.set_agent_mode(True, save=False)
    names = ["file_read", "file_write", "shell_exec", "create_plan", "mcp_remote"]
    panel._tools = [{"type": "function", "function": {"name": n}} for n in names]
    execute = AsyncMock(return_value="contents")
    panel._tool_registry = SimpleNamespace(needs_approval=lambda *args: False, execute=execute)
    panel._mcp_client = SimpleNamespace(is_mcp_tool=lambda n: n == "mcp_remote")
    panel._auto_apply = AsyncMock()
    offered = []

    async def stream(**request):
        offered.append([tool["function"]["name"] for tool in request["tools"]])
        if len(offered) == 1:
            yield StreamChunk(
                tool_calls=[
                    {"index": i, "id": str(i), "function": {"name": n, "arguments": "{}"}}
                    for i, n in enumerate(names)
                ],
                finish_reason="tool_calls",
            )
        elif finish == "cancel":
            asyncio.get_running_loop().call_soon(panel._stop_btn.click)
            await asyncio.sleep(0.1)
        elif finish == "exception":
            raise RuntimeError("follow-up unavailable")
        else:
            yield StreamChunk(
                delta_content="review" if len(offered) == 2 else "fix", finish_reason=finish
            )

    _use_stream(chat, stream)
    if finish == "pause":
        panel._max_tool_rounds = lambda: 1
        panel._max_total_rounds = lambda: 1
    workflow = _workflow(("Review", GPT), ("Fix", ""))
    workflow.steps[0].permissions = "read_only"
    await chat.run(workflow)
    execute.assert_awaited_once()
    assert execute.await_args.args[0] == "file_read"
    assert (
        sum(
            "Blocked by read-only" in (m.content or "")
            for m in panel._current_conversation.messages
        )
        == 4
    )
    expected = [["file_read"]] * (1 if finish == "pause" else 2)
    assert offered == expected + ([names] if finish == "stop" else [])
    assert not panel._workflow_read_only
    if finish == "stop":
        assert chat.heard("2/2 steps completed")
        panel._auto_apply.assert_awaited_once_with("fix")
    else:
        assert chat.heard("0/2 steps partial")
        panel._auto_apply.assert_not_awaited()


@pytest.mark.parametrize("placeholder,value", [("reviewer", "  "), ("typo", GPT)])
async def test_invalid_reviewer_input_stops_before_implementation(
    qtbot, monkeypatch, placeholder, value
):
    chat = await _Chat(qtbot, monkeypatch).ready()
    workflow = _workflow(
        ("Build", ""), ("Review", "{{" + placeholder + "}}"), inputs=[("reviewer", True)]
    )
    await chat.run(workflow, {placeholder: value})
    assert not chat.steps and chat.heard("was not started")
