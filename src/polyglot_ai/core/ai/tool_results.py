"""Whether a tool call worked, kept apart from what it returned.

Results are plain text for the model. A tool that hands over something it
didn't write (a file, a command's output, an MCP server's answer) says so
with one of these, because the words in it prove nothing: a source file
may well contain ``error = None``. Other tools write their own results,
which start with the error when there is one.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from collections import Counter
from enum import Enum


def missing_results(calls, replies):
    """Pair results within one batch. Call IDs may be reused in another turn."""
    from polyglot_ai.core.ai.models import Message

    answered = Counter(m.tool_call_id for m in replies if m.role == "tool")
    for call in calls:
        if answered[call.id]:
            answered[call.id] -= 1
            continue
        yield Message(
            role="tool",
            tool_call_id=call.id,
            content=DeferredTool(
                "Cancelled or skipped. No result was recorded. Check for changes before retrying."
            ),
        )


def repair_history(messages):
    """Restore interrupted exchanges in memory without replaying any tool."""
    restored = []
    start = 0
    pending = None
    for message in messages:
        if pending and message.role != "tool":
            restored.extend(missing_results(pending, restored[start:]))
            pending = None
        restored.append(message)
        if message.role == "assistant" and message.tool_calls:
            pending = message.tool_calls
            start = len(restored)
    if pending:
        restored.extend(missing_results(pending, restored[start:]))
    messages[:] = restored


@contextmanager
def tool_batch(conversation, calls):
    """Close only this batch, including a partially completed batch on Stop."""
    messages = conversation.messages
    start = len(messages)
    try:
        yield
    finally:
        messages.extend(missing_results(calls, messages[start:]))


class Delivery(Enum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    OMITTED = "omitted"


class OmittedRead(str):
    """A wire notice replacing a read, distinguishable from identical file text."""


def delivery(original: str, sent: str | None) -> Delivery:
    """Classify only the result in a request the provider accepted."""
    if not sent or isinstance(sent, OmittedRead):
        return Delivery.OMITTED
    return Delivery.COMPLETE if sent == original else Delivery.PARTIAL


class ToolContent(str):
    """What a successful call returned, word for word."""


class ToolFailure(str):
    """What a failed call returned, with a process status when available."""

    def __new__(cls, text: str, exit_code: int | None = None):
        result = super().__new__(cls, text)
        result.exit_code = exit_code
        return result


class DeferredTool(ToolFailure):
    """A queued correction superseded this call before it ran."""

    def __new__(
        cls, text="Deferred for new user instructions. Reconsider this call.", exit_code=None
    ):
        return super().__new__(cls, text, exit_code)


_FAILED = re.compile(
    r"✗|\(?(?:(?:git )?(?:commit|staging|search|query|statement|command) )?"
    r"(?:error|failed|failure|blocked)\b|couldn['’]t\b|user rejected|skipped after rejection",
    re.I,
)
# Older transcripts appended this reminder directly to the output.
_EXIT_CODE = re.compile(
    r"\[exit code:\s*(-?\d+)\]"
    r"(?:\n\n\[Polyglot AI: for \d+ rounds in a row these calls returned equivalent results\. "
    r"Repeating them will not change anything\. Try a different approach, "
    r"or stop and say what is blocking you\.\])?\s*\Z",
    re.I,
)


def like(text: str, original: str) -> str:
    """``text``, made from ``original``, with what that said about the call."""
    kind = type(original)
    if isinstance(original, ToolFailure):
        result = kind(text, original.exit_code)
    else:
        result = kind(text) if issubclass(kind, str) and kind is not str else text
    if hasattr(original, "runner_results"):
        result.runner_results = original.runner_results
    return result


def exit_code(result: str) -> int | None:
    """Prefer the execution boundary. Older transcripts have only a text suffix."""
    if isinstance(result, ToolContent):
        return 0
    if isinstance(result, ToolFailure) and result.exit_code is not None:
        return result.exit_code
    match = _EXIT_CODE.search(result)
    if not match:
        return None
    try:
        return int(match[1])
    except ValueError:
        return None


def failed(result: str) -> bool:
    if isinstance(result, ToolFailure):
        return True
    if isinstance(result, ToolContent):
        return False
    return bool(_FAILED.match(result.lstrip()) or exit_code(result))


def stored_status(result: str | None) -> tuple[str | None, int | None]:
    """Keep legacy text unclassified. Never infer a sandbox refusal from output."""
    from polyglot_ai.core.sandbox import CommandStartError, SandboxBlocked

    if isinstance(result, DeferredTool):
        return "deferred", None
    if isinstance(result, CommandStartError):
        return "start_error", result.exit_code
    if isinstance(result, SandboxBlocked):
        return "blocked", result.exit_code
    if isinstance(result, ToolFailure):
        return "failed", result.exit_code
    if isinstance(result, ToolContent):
        return "success", 0
    return None, None


def restore(text: str, status: str, code: int | None) -> str:
    from polyglot_ai.core.sandbox import CommandStartError, SandboxBlocked

    if status == "success":
        return ToolContent(text)
    kind = {
        "start_error": CommandStartError,
        "failed": ToolFailure,
        "blocked": SandboxBlocked,
        "deferred": DeferredTool,
    }.get(status)
    return kind(text, code) if kind else text


def command_outcome(result: str, returncode: int | None = None) -> str:
    """Classify raw runner output or a saved shell tool result.

    Only the runner can attest that no child started. Unclassified legacy
    messages may establish failure but cannot prove a missing executable.
    """
    status, _ = stored_status(result)
    if status in ("blocked", "start_error", "deferred"):
        return status
    if returncode is not None:
        return "passed" if returncode == 0 else "failed"
    if failed(result) or (not result and exit_code(result) is None):
        return "failed"
    return "passed"
