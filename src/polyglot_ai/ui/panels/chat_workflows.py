"""Workflow command handling for the chat panel.

Extracted from ``chat_panel.py``. Handles:

* ``/workflow`` — list available workflows
* ``/workflow seed`` — copy the built-in catalogue into ``.polyglot/workflows/``
* ``/workflow <name> [--key value ...]`` — run a workflow autonomously

Workflows are multi-step prompt sequences defined in YAML. Each step
is injected as a user message and the normal streaming loop handles
the response — the "autonomous" framing is just a prompt prefix that
discourages the model from asking for confirmation mid-run.

The functions here take ``panel`` as the first argument so they can
reach whatever state they need (current conversation, model picker,
task manager, welcome widget, etc.) without a formal interface. The
panel still owns all widget mutation and the streaming call.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from polyglot_ai.ui.panels import chat_queue

if TYPE_CHECKING:
    from polyglot_ai.ui.panels.chat_panel import ChatPanel

logger = logging.getLogger(__name__)


def handle_workflow_command(panel: "ChatPanel", arg: str) -> None:
    """Entry point for ``/workflow [...]``."""
    from polyglot_ai.core.workflow_engine import (
        WorkflowLoader,
        parse_workflow_args,
        validate_inputs,
    )

    project_root = panel._get_project_root()

    if not arg.strip():
        # List available workflows
        workflows = WorkflowLoader.list_workflows(project_root)
        if not workflows:
            panel._add_system_message(
                "No workflows found. Add YAML files to "
                "`.polyglot/workflows/` or run `/workflow seed` to "
                "create the built-in defaults."
            )
            return
        lines = ["**Available workflows:**"]
        for wf in workflows:
            inputs_hint = ""
            required = [i for i in wf.inputs if i.required]
            if required:
                inputs_hint = " " + " ".join(f"--{i.name} <value>" for i in required)
            lines.append(f"• `/workflow {wf.slug}{inputs_hint}` — {wf.description}")
        panel._add_system_message("\n".join(lines))
        return

    if arg.strip() == "seed":
        if not project_root:
            panel._add_system_message("Open a project first to seed workflows.")
            return
        count = WorkflowLoader.seed_defaults(project_root)
        panel._add_system_message(
            f"Seeded {count} workflow(s) to `.polyglot/workflows/`. "
            "Run `/workflow` to see the list."
        )
        return

    name, inputs = parse_workflow_args(arg)
    definition, load_error = WorkflowLoader.load(name, project_root)
    if not definition:
        msg = f"Workflow '{name}' not found. Run `/workflow` to see available workflows."
        if load_error:
            msg = f"Workflow '{name}' could not be loaded: {load_error}"
        panel._add_system_message(msg)
        return

    ok, filled_inputs, missing = validate_inputs(definition, inputs)
    if not ok:
        missing_hints = ", ".join(f"`--{m}`" for m in missing)
        panel._add_system_message(
            f"Missing required inputs for **{definition.name}**: {missing_hints}\n\n"
            f"Usage: `/workflow {name} {' '.join(f'--{m} <value>' for m in missing)}`"
        )
        return

    start_workflow(panel, definition, filled_inputs)


def start_workflow(panel: "ChatPanel", definition, inputs: dict[str, str]) -> None:
    """Kick off a workflow — ensures a conversation exists, then runs steps."""
    if panel._workflow_running or panel._workflow_task is not None:
        panel._add_system_message("A workflow is already running.")
        return
    if not panel._provider_manager or not panel._provider_manager.has_providers:
        panel._add_system_message("Please sign in or add an API key first.")
        return

    full_id, display_model = panel._get_selected_model()
    if not full_id:
        panel._add_system_message("Please select a model from the dropdown.")
        return

    # Which model each step runs on, settled before anything is sent: a
    # workflow that finds its reviewer missing at step two has already
    # spent step one.
    models, problem = step_models(panel, definition, inputs, full_id)
    if problem:
        panel._add_system_message(problem)
        return
    switches = any(model != full_id for model in models)

    if definition.project_local and any(
        model.partition(":")[0] != full_id.partition(":")[0] for model in models
    ):
        if not _confirm_provider_change(panel, definition, models):
            panel._add_system_message("Workflow cancelled before sending any messages.")
            return

    # Ensure a conversation exists
    if panel._current_conversation is None:
        from polyglot_ai.core.ai.models import Conversation

        panel._current_conversation = Conversation(model=full_id or display_model)
        panel._persisted_message_count = 0

    panel._welcome.hide()
    panel._workflow_running = True
    # Pin the entire schedule, even if every step uses the same model.
    # User picks change the return target, never a later step's destination.
    panel._workflow_models = {"preferred": full_id, "conversation": panel._current_conversation}

    # Show workflow start banner
    input_summary = ", ".join(f"{k}={v}" for k, v in inputs.items())
    banner = (
        f"**Starting workflow: {definition.name}**\n"
        f"{definition.description}\n"
        f"Inputs: {input_summary}\n"
        f"Steps: {len(definition.steps)}"
    )
    if switches:
        banner += "\nModels: " + "; ".join(
            f"{step.name} → {model_label(panel, model)}"
            for step, model in zip(definition.steps, models)
        )
    panel._add_system_message(banner)

    # Record on active task (best-effort — don't let audit trail fail the run)
    if hasattr(panel, "_task_manager") and panel._task_manager:
        try:
            panel._task_manager.add_note(
                "workflow_started",
                f"Workflow started: {definition.name}",
                data={
                    "workflow": definition.slug,
                    "inputs": inputs,
                    "steps": len(definition.steps),
                },
                category="workflow",
            )
        except Exception:
            logger.debug("Failed to record workflow_started note", exc_info=True)

    from polyglot_ai.core.async_utils import safe_task

    try:
        task = safe_task(
            _run_workflow_steps(panel, definition, inputs, models, switches),
            name=f"workflow_{definition.slug}",
        )
        panel._workflow_task = task

        def cancelled_before_start(done: asyncio.Task) -> None:
            # Cancellation before the first event loop tick skips the coroutine's finally.
            if done.cancelled() and panel._workflow_task is done:
                panel._add_system_message("Workflow cancelled.")
                finish_workflow(panel, definition, inputs, 0)

        task.add_done_callback(cancelled_before_start)
    except Exception:
        panel._workflow_running = False
        panel._workflow_models = None
        panel._add_system_message("Failed to start workflow.")


def _confirm_provider_change(panel, definition, models: list[str]) -> bool:
    """Project files can override bundled workflows. Confirm destinations first."""
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QMessageBox

    box = QMessageBox(panel)
    box.setWindowTitle("Share this conversation with other providers?")
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(
        "This project workflow changes providers. Earlier messages, project context "
        "and tool results may be shared. API-key usage may incur charges."
    )
    box.setInformativeText(
        "\n".join(
            f"Step {i}: {model_label(panel, model)} [{model}]" for i, model in enumerate(models, 1)
        )
    )
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(QMessageBox.StandardButton.Cancel)
    return box.exec() == QMessageBox.StandardButton.Yes


def model_label(panel: "ChatPanel", full_id: str) -> str:
    """“GPT-5.5 (OpenAI (Subscription))”: the model and how it is reached."""
    from polyglot_ai.core.ai import model_catalog

    name = model_catalog.display_name(full_id)
    for option in panel._model_picker.options():
        if option.full_id == full_id:
            return f"{name} ({option.provider_label})"
    return name


def step_models(
    panel: "ChatPanel", definition, inputs: dict[str, str], start: str
) -> tuple[list[str], str]:
    """``(the full model id for each step, what is wrong)``.

    A step that names no model gets ``start``, the model selected when
    the workflow was launched. A name is matched as ``/model`` matches
    it. The second value is a message for the user when a step names a
    model that isn't offered, and the list is then not to be used.
    """
    from polyglot_ai.core.workflow_engine import step_model

    models: list[str] = []
    for number, step in enumerate(definition.steps, 1):
        try:
            wanted = step_model(step, definition, inputs)
        except ValueError as error:
            return [], f"Workflow **{definition.name}** was not started. {error}"
        if not wanted:
            models.append(start)
            continue
        found = panel._model_picker.find(wanted)
        if not found:
            return [], (
                f"Workflow **{definition.name}** was not started. Step {number} "
                f"({step.name}) asks for the model “{wanted}”, which isn't one of the "
                "models you have. Press Ctrl+Alt+M to see them, or connect its "
                "provider in Settings → Accounts."
            )
        models.append(found)
    return models, ""


def _restore_model(panel: "ChatPanel") -> None:
    state, panel._workflow_models = panel._workflow_models, None
    if not state or panel._current_conversation is not state["conversation"]:
        return
    picker = panel._model_picker
    target = state["preferred"]
    changed = picker.current_id() != target
    if changed and not picker.select(target):
        picker.clear_selection()
        panel._add_system_message("The previous model is unavailable. Select a model to continue.")
        return
    panel._remember_conversation_model(target)
    if changed:
        panel._add_system_message(f"Back on {model_label(panel, target)}.")


async def _run_workflow_steps(
    panel: "ChatPanel", definition, inputs: dict[str, str], models: list[str], switches: bool
) -> None:
    """Only a complete response allows the next step to start."""
    from polyglot_ai.ui.panels.chat_panel import StreamOutcome
    from polyglot_ai.core.ai.models import Message
    from polyglot_ai.core.workflow_engine import render_step_prompt

    completed = 0
    try:
        for i, step in enumerate(definition.steps):
            if not panel._workflow_running:
                break  # cancelled
            if panel._current_conversation is not panel._workflow_models["conversation"]:
                panel._add_system_message("Conversation changed during workflow.")
                break

            # Show step header, with the model when steps differ in it
            header = f"**Step {i + 1}/{len(definition.steps)}: {step.name}**"
            panel._workflow_read_only = step.permissions == "read_only"
            if not panel._model_picker.select(models[i]):
                panel._add_system_message(
                    f"{header}\n{model_label(panel, models[i])} is no longer available, "
                    "so the workflow stopped here."
                )
                break
            if switches:
                header += f" · {model_label(panel, models[i])}"
            if panel._workflow_read_only:
                header += " · Read only"
            panel._add_system_message(header)

            instruction = (
                "Read-only review. Inspect the changes and report findings without editing."
                if panel._workflow_read_only
                else "Execute this step now. If something fails, fix it and retry."
            )
            prompt = f"[AUTONOMOUS WORKFLOW MODE — {instruction}]\n\n" + render_step_prompt(
                step, inputs
            )
            panel._current_conversation.messages.append(Message(role="user", content=prompt))
            panel._add_message_widget("user", prompt)

            # Stream the AI response (reuses the full tool-calling loop)
            outcome = await panel._stream_response()
            if panel._workflow_task.cancelling() or outcome == StreamOutcome.CANCELLED:
                panel._add_system_message("Workflow cancelled.")
                break
            if outcome != StreamOutcome.COMPLETED:
                reason = "paused" if outcome == StreamOutcome.PAUSED else "failed"
                panel._add_system_message(
                    f"Workflow {reason} at step {i + 1}. Later steps were skipped."
                )
                break
            completed += 1

    except asyncio.CancelledError:
        panel._add_system_message("Workflow cancelled.")
    except Exception as e:
        logger.exception("Workflow step failed")
        panel._add_system_message(f"Workflow error at step {completed + 1}: {e}")
    finally:
        finish_workflow(panel, definition, inputs, completed)


def finish_workflow(
    panel: "ChatPanel", definition, inputs: dict[str, str], steps_completed: int
) -> None:
    """Clean up after a workflow completes or fails."""
    panel._workflow_running = False
    panel._workflow_task = None
    panel._workflow_read_only = False
    # The workflow reports its own end below, not as an ordinary reply.
    panel._turn_started = None
    if panel._streaming:
        panel._set_streaming_ui(False)
    try:
        _restore_model(panel)
    except Exception:
        logger.debug("Could not return to the model the workflow started on", exc_info=True)
    total = len(definition.steps)
    status = "completed" if steps_completed == total else "partial"

    panel._add_system_message(
        f"**Workflow finished: {definition.name}** — {steps_completed}/{total} steps {status}"
    )
    panel._notify_needs_you(
        "Workflow finished",
        f"{definition.name}: {steps_completed} of {total} steps {status}.",
        good_news=steps_completed == total,
    )
    chat_queue.settle(panel, send=steps_completed == total)

    # Record on active task (best-effort — the run already finished)
    if hasattr(panel, "_task_manager") and panel._task_manager:
        try:
            panel._task_manager.add_note(
                "workflow_run",
                f"Workflow {status}: {definition.name} ({steps_completed}/{total} steps)",
                data={
                    "workflow": definition.slug,
                    "inputs": inputs,
                    "steps_completed": steps_completed,
                    "steps_total": total,
                    "status": status,
                },
                category="workflow",
            )
        except Exception:
            logger.debug("Failed to record workflow_run note", exc_info=True)

    # Publish to panel state so AI tool calls can see the last run.
    # Failure here is purely observability — never bubble it up.
    try:
        from polyglot_ai.core import panel_state

        panel_state.set_last_workflow_run(
            {
                "workflow": definition.slug,
                "name": definition.name,
                "status": status,
                "steps_completed": steps_completed,
                "steps_total": total,
                "inputs": inputs,
            }
        )
    except Exception:
        logger.debug("Failed to publish workflow state", exc_info=True)
