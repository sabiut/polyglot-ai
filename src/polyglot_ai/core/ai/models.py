"""Data models for AI conversations."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class ToolCall:
    id: str
    function_name: str
    arguments: str  # JSON string
    gemini_signature: str | None = None
    gemini_id: str | None = None

    def as_dict(self):
        call = {
            "id": self.id,
            "type": "function",
            "function": {"name": self.function_name, "arguments": self.arguments},
        }
        if self.gemini_signature:
            call["gemini_signature"] = self.gemini_signature
        if self.gemini_id:
            call["gemini_id"] = self.gemini_id
        return call


@dataclass
class Attachment:
    """File or image attachment on a message."""

    path: str
    filename: str
    mime_type: str
    size: int = 0
    # A validated snapshot avoids reopening a mutable path during dispatch.
    image_data: bytes | None = field(default=None, repr=False, compare=False)


@dataclass
class Message:
    role: str  # system, user, assistant, tool
    content: str | None = None
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = None
    model: str | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    attachments: list[Attachment] | None = None
    # ``reasoning_content`` carries the chain-of-thought emitted by
    # thinking-mode models (DeepSeek's deepseek-reasoner / V4-pro,
    # potentially others). DeepSeek's API REQUIRES this be echoed back
    # on the assistant message in subsequent turns — sending the
    # conversation without it causes the API to reject the request:
    #   "The reasoning_content in the thinking mode must be passed
    #    back to the API."
    # We never display it in the UI; it's purely a round-trip payload.
    reasoning_content: str | None = None
    created_at: datetime = field(default_factory=datetime.now)

    # Local metadata only. Never included in provider messages.
    origin: str = "user"
    task_id: str | None = None
    loop_metrics: dict | None = None
    saved_images: list[dict] | None = None
    saved_message_id: int | None = field(default=None, compare=False, repr=False)

    def to_api_dict(self, include_images: bool = False) -> dict:
        """Convert to OpenAI API message format.

        If include_images is True and there are image attachments,
        content becomes a list of content parts (text + image_url).
        """
        import base64

        msg: dict = {"role": self.role}

        # Build multimodal content if images are attached
        if include_images and self.attachments:
            image_atts = [a for a in self.attachments if a.mime_type.startswith("image/")]
            if image_atts:
                parts: list[dict] = []
                if self.content:
                    parts.append({"type": "text", "text": self.content})
                for att in image_atts:
                    try:
                        raw = att.image_data
                        if raw is None:
                            with open(att.path, "rb") as f:
                                raw = f.read()
                        b64 = base64.b64encode(raw).decode("utf-8")
                        parts.append(
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:{att.mime_type};base64,{b64}",
                                    "detail": "auto",
                                },
                            }
                        )
                    except (OSError, IOError):
                        pass  # Skip unreadable images
                msg["content"] = parts if parts else self.content
            else:
                if self.content is not None:
                    msg["content"] = self.content
        elif self.content is not None:
            msg["content"] = self.content

        if self.tool_calls:
            msg["tool_calls"] = [tc.as_dict() for tc in self.tool_calls]
        if self.tool_call_id:
            msg["tool_call_id"] = self.tool_call_id
        # Echo back reasoning_content on assistant turns. Required by
        # DeepSeek's thinking mode; OpenAI silently ignores unknown
        # fields so this is safe to always include when present.
        # Anthropic uses a different shape (extended-thinking blocks
        # inside ``content``), handled by anthropic_client.py.
        if self.role == "assistant" and self.reasoning_content:
            msg["reasoning_content"] = self.reasoning_content
        return msg


@dataclass
class Conversation:
    id: int | None = None
    title: str = "New Conversation"
    model: str = "gpt-5.5"
    messages: list[Message] = field(default_factory=list)
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)

    def budget_messages(self, include_images: bool = False) -> list[dict]:
        """Prepare local turn metadata for context_budget, which strips it before dispatch."""
        from uuid import uuid4

        from polyglot_ai.core.ai.task_memory import continues_task

        messages = self.get_api_messages(include_images)
        current = None
        for message, payload in zip(self.messages, messages):
            if message.role != "user":
                continue
            if message.origin == "app":
                payload["origin"] = "app"
                continue
            if not message.task_id:
                resume = not message.attachments and continues_task(message.content)
                message.task_id = current if current and resume else uuid4().hex
            current = message.task_id
            payload["task_id"] = current
        return messages

    def get_api_messages(self, include_images: bool = False) -> list[dict]:
        """Get all messages in OpenAI API format."""
        return [m.to_api_dict(include_images=include_images) for m in self.messages]


#: ``finish_reason`` of the chunk a failed reply ends with. Its
#: ``delta_content`` is the error as shown in the chat. Tool calls
#: streamed before it belong to a reply that never completed and must
#: not be run.
FINISH_ERROR = "error"
#: The ``finish_reason`` values that say a reply ended, whole, by asking
#: for tools. Tool calls are run after one of these and after nothing
#: else: not a reply cut short ("length"), stopped by a filter, failed,
#: or one whose stream simply ended.
FINISH_TOOL_CALLS = frozenset({"tool_calls", "tool_use"})
#: A reply that ended early for a reason that is not an error.
FINISH_CUT_SHORT = frozenset({"length", "max_tokens", "content_filter"})
#: The ``finish_reason`` of a reply that ended, whole, without asking
#: for anything. Every provider ends a completed text reply with it:
#: a stream that just stops, with no finish at all, was interrupted.
FINISH_STOP = "stop"
#: Other spellings of the same, from servers that have their own.
_STOP_SPELLINGS = frozenset({"stop", "end_turn", "stop_sequence", "eos", "eos_token"})


def plain_finish(reason: str | None) -> str | None:
    """``reason`` with every spelling of a normal ending turned into "stop"."""
    return FINISH_STOP if reason in _STOP_SPELLINGS else reason


@dataclass
class StreamChunk:
    delta_content: str | None = None
    # Delta of the model's chain-of-thought, when the provider exposes
    # one (e.g. DeepSeek's ``reasoning_content`` field). Accumulated
    # alongside ``delta_content`` in the agent loop and persisted on
    # the assistant ``Message`` so it can be echoed back on the next
    # turn — DeepSeek's API enforces this round-trip strictly.
    delta_reasoning: str | None = None
    tool_calls: list[dict] | None = None
    finish_reason: str | None = None
    usage: dict | None = None
    #: On a failed reply (``finish_reason="error"``): what kind of
    #: failure it was, an ``errors.ErrorKind`` value such as
    #: ``"usage_limit"``. Lets a caller tell a used-up allowance from a
    #: dropped connection without reading the message.
    error_kind: str | None = None
    #: What the model is doing where nothing shows in the chat, such as
    #: "Writing src/app.py...". For the status line only.
    progress: str | None = None
    #: What the model is doing when the provider passes nothing of it on:
    #: "thinking", "writing" or "asking" (for a tool). Read by
    #: ``stream_guard``, which times the model by it.
    activity: str | None = None
    #: On a failed reply: the failure in a few words, for a notification.
    error_summary: str | None = None
    # Discard provisional reply data, but retain per-attempt accounting.
    restart_reply: bool = False
