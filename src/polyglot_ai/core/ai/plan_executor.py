"""Plan executor — runs approved plan steps with AI assistance."""

from __future__ import annotations

import asyncio
from contextlib import aclosing, nullcontext
import json
import logging
import re
from typing import Any, Callable

from polyglot_ai.core.ai import plan_verification
from polyglot_ai.core.review import verification_adapters
from polyglot_ai.core.ai.models import ToolCall
from polyglot_ai.core.ai.plan_models import Plan, PlanStatus, PlanStep, PlanStepStatus
from polyglot_ai.core.ai.task_run import TaskLimit, TaskRun
from polyglot_ai.core.ai.tool_streaming import ToolCallAccumulator
from polyglot_ai.core.bridge import EventBus

logger = logging.getLogger(__name__)

EVT_PLAN_STEP_STARTED = "plan:step_started"
EVT_PLAN_STEP_COMPLETED = "plan:step_completed"
EVT_PLAN_STEP_NEEDS_INPUT = "plan:step_needs_input"
EVT_PLAN_STEP_FAILED = "plan:step_failed"
EVT_PLAN_DONE = "plan:done"


def _requested_choice(prose: str) -> bool:
    """A choice can be followed by inline options or instructions."""
    if not re.search(r"[?？]", prose):
        return False
    offer = re.search(
        r"(?i)(?:[.!]\s+|\n)(?:want me to|would you like me to)\b[^?？]*[?？]$", prose
    )
    if not offer:
        return True
    before = prose[: offer.start()]
    return bool(
        re.search(r"(?i)[?？]|\b(?:missing|not|unavailable|failed|blocked)\b", before)
        or not re.search(
            r"(?i)\b(?:pass(?:ed)?|succeeded|successfully|completed?|done|finished|verified)\b"
            r"[^.!?？]*$",
            before,
        )
    )


def _check_fallback(operation: str, followup: str, retries) -> bool:
    """A retry of a test can explain a local test failure, never a different task."""
    original = operation.strip(" ,")
    operation = original.casefold()
    if operation == "validate locally" and retries is None:
        return bool(
            re.fullmatch(
                r"(?i)[,\s]*all checks passed(?: in the container| in docker)?[.!]?", followup
            )
        )
    if not re.search(r"\b(?:tests?|testing|suite|specs?)\b", operation) and not re.search(
        r"(?<!\w)" + verification_adapters.RUNNER_PATTERN, operation
    ):
        # A smoke script is a test run too, though its name is one word.
        if not plan_verification.exact_operation(original):
            return False
    if re.search(r"\b(?:migrat\w*|deploy\w*|build|lint|install|schema)\b", operation):
        return False

    if retries is not None:
        if not plan_verification.matches_retry(original, retries, followup=followup):
            return False
    elif not plan_verification.matches_retry_report(operation, followup):
        return False
    if retries and re.match(
        r"(?i)[,\s]*I(?:'ll|’ll| will| am going to)\s+(?:use|retry|try|run|rerun|switch)\b",
        followup,
    ):
        return True
    return bool(
        re.search(
            r"(?i)\b(?:all (?:tests|checks) pass(?:ed)?|(?:tests|checks) passed|"
            r"[1-9]\d* passed|(?:pytest|phpunit|jest|vitest) (?:passed|succeeded|ran successfully))\b",
            followup,
        )
        and not re.search(
            r"(?i)\b(?:no tests|no checks|failed|failures?|errors?|failing|never|not|0 passed)\b",
            re.sub(r"(?i)\b0 (?:failed|failures?|errors?)\b", "", followup),
        )
    )


def _step_outcome(text: str, *, has_calls: bool, test_retry=None) -> PlanStepStatus:
    """Honor the shared status protocol, with a fallback for plain replies."""
    from polyglot_ai.core.review.loop import decision_prose, execution_decision

    status, _, prose = execution_decision(text)
    if status in ("needs_input", "blocked"):
        return PlanStepStatus.NEEDS_INPUT
    if status in ("partial", "verification_failed"):
        return PlanStepStatus.FAILED

    # Literal examples and URL query strings are not questions.
    questions = re.sub(r"https?://\S+", "", decision_prose(prose))
    optional = status == "completed" and re.fullmatch(
        r"(?i)(?:would you like|do you want) (?:a summary|me to (?:explain|summarize))\?", questions
    )
    if not optional and _requested_choice(questions):
        return PlanStepStatus.NEEDS_INPUT

    # A failed local check may already have succeeded elsewhere, or the
    # model may be requesting a tool to try that fallback now.
    for failure in re.finditer(
        r"(?i)\bI (?:cannot|can't|can’t|could not|couldn't|couldn’t|am unable to|was unable to) "
        r"(?:run|validate)\b",
        prose,
    ):
        recovery = plan_verification.recovery_boundary(prose[failure.end() :])
        if not recovery:
            return PlanStepStatus.NEEDS_INPUT
        tail = prose[failure.end() :]
        operation = failure.group().split()[-1] + tail[: recovery.start()]
        followup = tail[recovery.end() :]
        if callable(test_retry):
            # Only a recovery proposal needs a preflight scope check. Actual
            # evidence is captured after approvals, at the point of dispatch.
            test_retry = test_retry()
        if not _check_fallback(operation, followup, test_retry):
            return PlanStepStatus.NEEDS_INPUT
    if callable(test_retry) and not plan_verification.allows_standalone_retry(prose, test_retry):
        return PlanStepStatus.NEEDS_INPUT
    if not text.strip() and not has_calls:
        return PlanStepStatus.FAILED
    return PlanStepStatus.COMPLETED


class _PlanInterrupted(Exception):
    """Stop at a dispatch boundary without failing the current step."""


class PlanExecutor:
    """Execute a plan step-by-step using an AI provider and tool registry."""

    def __init__(
        self,
        provider,
        model_id: str,
        tool_registry,
        event_bus: EventBus,
        system_prompt: str = "",
        is_current: Callable[[], bool] | None = None,
        should_pause: Callable[[], bool] | None = None,
        project_root=None,
    ) -> None:
        self._project_root = project_root or getattr(tool_registry, "project_root", None)
        self._is_current = is_current
        self._should_pause = should_pause
        self._provider = provider
        self._model_id = model_id
        self._tools = tool_registry
        self._bus = event_bus
        self._system_prompt = system_prompt
        self._messages: list[dict] = []
        self._context_start = 0

    def _check_execution(self, plan: Plan) -> None:
        if plan.status != PlanStatus.EXECUTING or (self._should_pause and self._should_pause()):
            raise _PlanInterrupted
        if self._is_current is not None and not self._is_current():
            raise RuntimeError("The project, conversation or tools changed. Create a new plan.")

    def set_messages(self, messages: list[dict], *, completed=()) -> None:
        """Rebuild the chat prefix once, then append only the plan's completed work."""
        self._context_start = len(messages)
        self._messages = [*messages, *completed]

    def execution_context(self) -> tuple[dict, ...]:
        """In-memory provider history only. Contains no pending dispatches or grants."""
        return tuple(self._messages[self._context_start :])

    def _discard_empty_step(self, start: int) -> None:
        # A completed exchange contains a prompt, a call and a result.
        # Drop a lone prompt so repeated pauses don't grow the history.
        if len(self._messages) == start + 1:
            del self._messages[start:]

    async def execute(
        self,
        plan: Plan,
        on_stream: Callable[[int, str], None] | None = None,
        on_tool_approval: Callable[[str, str], Any] | None = None,
        task_run: TaskRun | None = None,
        *,
        answer: str | None = None,
    ) -> None:
        """Execute all approved steps in a plan."""
        if plan.status == PlanStatus.CANCELLED:
            return
        waiting = plan.waiting_step
        if waiting is not None and not (answer and answer.strip()):
            plan.status = PlanStatus.PAUSED
            return
        if waiting is None and answer is not None:
            raise ValueError("This plan is not awaiting an answer.")
        if plan.all_skipped:
            plan.status = PlanStatus.SKIPPED
            self._bus.emit(EVT_PLAN_DONE, plan=plan)
            return
        if not plan.steps:
            plan.status = PlanStatus.FAILED
            self._bus.emit(EVT_PLAN_DONE, plan=plan)
            return
        plan.status = PlanStatus.EXECUTING

        for step in plan.steps:
            if plan.status != PlanStatus.EXECUTING:
                break
            if step.status in (PlanStepStatus.COMPLETED, PlanStepStatus.SKIPPED):
                continue
            if waiting is not None and step is not waiting:
                plan.interrupt()
                break
            if step.status not in (
                PlanStepStatus.NEEDS_INPUT,
                PlanStepStatus.APPROVED,
                PlanStepStatus.FAILED,
                PlanStepStatus.IN_PROGRESS,
            ):
                break

            if step is waiting and not step.inputs:
                step.ask(step.result or "")
            step.status = PlanStepStatus.IN_PROGRESS
            self._bus.emit(EVT_PLAN_STEP_STARTED, plan=plan, step=step)

            start = len(self._messages)
            try:
                self._check_execution(plan)
                if answer:
                    step.record_answer(answer)
                outcome = await self._execute_step(
                    plan, step, on_stream, on_tool_approval, task_run
                )
                waiting = None
                answer = None
                step.status = outcome
                if outcome == PlanStepStatus.NEEDS_INPUT:
                    plan.interrupt()
                    self._bus.emit(EVT_PLAN_STEP_NEEDS_INPUT, plan=plan, step=step)
                    break
                step.inputs.clear()
                self._bus.emit(EVT_PLAN_STEP_COMPLETED, plan=plan, step=step)
            except (asyncio.CancelledError, _PlanInterrupted, TaskLimit) as error:
                # Resume requests the interrupted step afresh. Never reuse an
                # approval or send an unfinished tool batch to the provider.
                self._discard_empty_step(start)
                step.resume_after_interrupt()
                if isinstance(error, TaskLimit):
                    step.result += f" {error}"
                    if task_run:
                        task_run.notify(str(error))
                plan.interrupt()
                self._bus.emit(EVT_PLAN_DONE, plan=plan)
                if isinstance(error, asyncio.CancelledError):
                    raise
                return
            except Exception as e:
                self._discard_empty_step(start)
                if step.inputs and step.inputs[-1].answer is None:
                    # The ownership guard failed before we recorded the answer.
                    step.resume_after_interrupt()
                    self._bus.emit(EVT_PLAN_STEP_NEEDS_INPUT, plan=plan, step=step)
                else:
                    step.status = PlanStepStatus.FAILED
                    step.result = str(e)
                    self._bus.emit(EVT_PLAN_STEP_FAILED, plan=plan, step=step)
                plan.interrupt()
                self._bus.emit(EVT_PLAN_DONE, plan=plan)
                return

        if plan.status == PlanStatus.EXECUTING:
            finished = all(
                s.status in (PlanStepStatus.COMPLETED, PlanStepStatus.SKIPPED) for s in plan.steps
            )
            plan.status = PlanStatus.COMPLETED if finished else PlanStatus.PAUSED
        self._bus.emit(EVT_PLAN_DONE, plan=plan)

    async def _execute_step(
        self,
        plan: Plan,
        step: PlanStep,
        on_stream: Callable[[int, str], None] | None,
        on_tool_approval: Callable[[str, str], Any] | None,
        task_run: TaskRun | None,
    ) -> PlanStepStatus:
        """Execute a single plan step with tool calling loop."""
        from polyglot_ai.core.review.loop import PERMISSION_INSTRUCTION, permission_question

        # Keep the scope in the budgeted system prefix even after compaction.
        # Titles are model output, so supply them as data in the user turn.
        skipped = {
            str(s.index + 1): s.title for s in plan.steps if s.status == PlanStepStatus.SKIPPED
        }
        system = (
            (self._system_prompt or "")
            + (
                "\nIf a decision or missing prerequisite prevents completing this step, "
                "stop without calling tools and end with STATUS: needs_input followed by "
                "the specific question. If you need permission, use STATUS: needs_input and "
                "wait for the answer. Only report STATUS: completed when the step is done."
            )
            + PERMISSION_INSTRUCTION
        )
        if skipped:
            system += (
                f"\nThe user skipped plan steps {', '.join(skipped)}. "
                "Do not perform those steps or their work, even if described in earlier messages. "
                f"Execute only step {step.index + 1}. If it depends on skipped work, ask the user."
            )
        # Build step prompt
        step_prompt = (
            f"Execute step {step.index + 1}: {step.title}\n\nDescription: {step.description}\n"
        )
        if skipped:
            step_prompt += (
                "Skipped steps (excluded from execution): "
                + json.dumps(skipped, ensure_ascii=False)
                + "\n"
            )
        if step.result and step.result.startswith("Interrupted."):
            step_prompt += "This step was interrupted. Inspect existing changes before repeating any operation.\n"
        if step.verification:
            step_prompt += f"Required project-root check: {step.verification}\n"
            if step.verification_mode == "equivalent":
                step_prompt += "Use the same local runner and targets. Only recognized equivalent launch forms and display options can substitute.\n"
        if problem := plan_verification.outstanding(step):
            step_prompt += problem + " Use tools to verify before reporting completion.\n"
        if step.files_affected:
            step_prompt += f"Files: {', '.join(step.files_affected)}\n"

        # Attach answers to the current user turn, which prepare() keeps
        # intact. Never rely on an excerpt of a previous attempt.
        prompt_index = len(self._messages)
        self._messages.append({"role": "user", "content": step_prompt})
        if step.inputs:
            decisions = [{"question": item.question, "answer": item.answer} for item in step.inputs]
            step_prompt += (
                "Continue this step using the user's answers. Existing exclusions and tool "
                "approvals still apply.\n" + json.dumps(decisions, ensure_ascii=False)
            )

        async def guard():
            # Also runs before a retry, after the backoff.
            self._check_execution(plan)

        # Tool-calling loop
        max_iterations = 10
        for iteration in range(max_iterations):
            # Get tool definitions
            tools = self._tools.get_tool_definitions() if self._tools else None

            if tools:
                tools = [t for t in tools if t.get("function", t).get("name") != "create_plan"]

            # Stream response
            full_content = ""
            tool_acc = ToolCallAccumulator()
            finish_reason = None
            failure = ""

            from polyglot_ai.core.ai.context_budget import prepare

            history = self._messages
            if step.inputs:
                history = history.copy()
                history[prompt_index] = {"role": "user", "content": step_prompt}
            request = prepare(history, system, tools, self._model_id)
            messages = (
                [{"role": "system", "content": system}] if system else []
            ) + request.messages
            self._check_execution(plan)
            params = dict(messages=messages, model=self._model_id, tools=tools)
            stream = (
                task_run.stream(self._provider, guard, **params)
                if task_run
                else self._provider.stream_chat(**params)
            )
            # Finalize partial usage before the UI snapshots the allowance.
            async with aclosing(stream) if task_run else nullcontext():
                async for chunk in stream:
                    self._check_execution(plan)
                    if getattr(chunk, "restart_reply", False):
                        full_content = failure = ""
                        tool_acc = ToolCallAccumulator()
                        finish_reason = None
                        continue
                    if chunk.delta_content:
                        full_content += chunk.delta_content
                        if on_stream:
                            on_stream(step.index, chunk.delta_content)

                    tool_acc.take(chunk)

                    if chunk.finish_reason:
                        finish_reason = chunk.finish_reason
                        if tool_acc.failed:
                            failure = chunk.delta_content or ""

            self._check_execution(plan)
            if tool_acc.failed:
                # Raised so execute() fails the step and pauses the plan.
                # Carrying on would count a reply that never finished as
                # the step's result, and its tool calls are gone.
                raise RuntimeError(failure.strip() or "The AI's reply failed.")
            if tool_acc.unfinished:
                # It began asking for a tool and never finished: the step
                # is not done, and there is nothing whole to run.
                raise RuntimeError(f"The AI started to ask for a tool, but {tool_acc.unfinished}.")
            if tool_acc.cut_short:
                raise RuntimeError(
                    f"The AI's reply was cut short ({finish_reason}) before the step was done."
                )
            if tool_acc.stopped_early:
                # No error, no tool, and no word that it was finished: a
                # stream that was interrupted. Half a reply is not the
                # step's result.
                why = tool_acc.stopped_early
                raise RuntimeError(f"{why[0].upper()}{why[1:]}, so the step is not done.")

            tool_calls = tool_acc.finished_calls()
            for item in step.inputs:
                item.delivered = True

            # Check the entire batch before any approval or side effect.
            if any(tc.function_name == "create_plan" for tc in tool_calls):
                raise RuntimeError(
                    "The AI proposed another plan. No tools in that batch ran. "
                    "Resume the original step or request a revised plan in chat."
                )

            recovery = {}

            def retry(mode="fallback"):
                return plan_verification.retry_commands(
                    tool_calls, self._project_root, step=step, mode=mode, snapshots=recovery
                )

            outcome = _step_outcome(
                full_content, has_calls=bool(tool_calls), test_retry=retry if tool_calls else None
            )
            if outcome == PlanStepStatus.FAILED:
                raise RuntimeError(full_content.strip() or "The AI returned no step result.")
            if outcome == PlanStepStatus.NEEDS_INPUT:
                if not full_content.strip():
                    raise RuntimeError(
                        "The proposed retry conflicts with the saved check. "
                        + plan_verification.outstanding(step)
                    )
                # Drop any proposed calls in this turn. The answer supplies
                # context only and cannot authorize a pending operation.
                step.ask(permission_question(full_content) or full_content.strip())
                self._messages.append({"role": "assistant", "content": step.result})
                return outcome

            # Normalize missing ids once — the id stored in the assistant
            # message must match the tool_call_id of the corresponding
            # tool-result message, or the provider rejects the next request.
            tool_call_ids = [tc.id or f"call_{i}" for i, tc in enumerate(tool_calls)]

            if not tool_calls or finish_reason not in ("tool_calls", "tool_use"):
                self._messages[prompt_index]["content"] = step_prompt
                self._messages.append({"role": "assistant", "content": full_content})
                await plan_verification.refresh(step, self._project_root)
                self._check_execution(plan)
                if problem := plan_verification.outstanding(step):
                    raise RuntimeError(problem)
                step.result = full_content
                return PlanStepStatus.COMPLETED

            # Publish each call only once its result exists. A pause in a
            # multi-call turn retains the finished prefix, never its suffix.
            assistant_msg = {"role": "assistant", "content": "", "tool_calls": []}
            if task_run:
                task_run.check()
                task_run.rounds += 1
            # Execute tool calls
            for tc_idx, tc in enumerate(tool_calls):
                tool_name = tc.function_name
                tool_call_id = tool_call_ids[tc_idx]
                # Pin defaults (the AWS panel's profile/region) once, so the
                # approval card shows exactly the call that then runs.
                from polyglot_ai.core.ai.tools import parse_arguments, prepare_arguments

                arguments = prepare_arguments(tool_name, tc.arguments)
                try:
                    args = json.loads(arguments)
                except Exception:
                    args = {}

                # Check approval — the callback expects the raw JSON string
                # (InlineApprovalCard json.loads()es it), not the parsed dict.
                # The registry gets the arguments too: a read-only AWS call
                # doesn't need asking, the same tool changing something does.
                needs_approval = self._tools and not self._tools.is_auto_approved(
                    tool_name, parse_arguments(arguments)
                )
                if needs_approval and tool_name == "panel_read" and not on_tool_approval:
                    raise RuntimeError("Reading this panel requires approval")
                self._check_execution(plan)
                if needs_approval and on_tool_approval:
                    approved = await on_tool_approval(tool_name, arguments)
                    self._check_execution(plan)
                    if not approved:
                        # Raise so execute()'s failure path handles it —
                        # returning here would let the caller mark the
                        # step COMPLETED and keep executing the plan.
                        raise RuntimeError(f"User rejected {tool_name}")

                # Execute tool — ToolRegistry.execute() expects a JSON string
                args_str = json.dumps(args)
                executed = ToolCall(tool_call_id, tool_name, args_str)
                before, prepared = await plan_verification.before_check(
                    executed, self._project_root
                )
                if tc_idx in recovery and recovery[tc_idx] != prepared:
                    raise RuntimeError(
                        "The verification launch changed during approval. Retry this step."
                    )
                if self._tools:
                    self._check_execution(plan)
                    if task_run:
                        task_run.check()
                    result = await self._tools.execute(tool_name, args_str)
                else:
                    result = "No tool registry available"

                if tc_idx == 0:
                    self._messages.append(assistant_msg)
                # Preserve provider metadata but record the resolved arguments
                # sent to the registry, even if panel defaults change on Resume.
                call = tc.as_dict()
                call["id"] = tool_call_id
                call["function"]["arguments"] = args_str
                assistant_msg["tool_calls"].append(call)
                if tc_idx == len(tool_calls) - 1:
                    assistant_msg["content"] = full_content
                self._messages.append(
                    {
                        "role": "tool",
                        "content": result,
                        "tool_call_id": tool_call_id,
                    }
                )
                record = plan_verification.observe(
                    step, executed, result, self._project_root, before, prepared=prepared
                )
                await plan_verification.finish_check(step, self._project_root, before, record)
                self._check_execution(plan)
        else:
            raise RuntimeError("Plan step reached the tool round limit before completing.")
