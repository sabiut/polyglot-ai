"""Incremental assembly of streamed tool calls.

Providers stream a tool call as a sequence of partial chunks: the first
chunk for a call carries its ``id`` and function ``name``, and later
chunks append fragments of the JSON ``arguments`` string. Every chunk is
tagged with an integer ``index`` that ties the fragments of one call
together.

This accumulator centralises the reassembly that used to be copy-pasted
into the (since-removed) AgentLoop and — twice — into the
chat panel's streaming loop. Keeping it in one place means the fragile
fragment-concatenation logic is implemented, and hardened, exactly once.

It is also where it is decided whether the calls may be run at all.
:meth:`ToolCallAccumulator.finished_calls` gives them out only for a
reply that ended by asking for them (a ``FINISH_TOOL_CALLS`` finish
reason). Anything else that was streamed is the start of a request, not
a request: a reply that failed (``FINISH_ERROR``), ran out of output
tokens, was stopped by a filter, or whose stream just ended gives none.
A failed reply's calls are dropped the moment the failure arrives.
"""

from __future__ import annotations

import logging

from polyglot_ai.core.ai.models import (
    FINISH_CUT_SHORT,
    FINISH_ERROR,
    FINISH_STOP,
    FINISH_TOOL_CALLS,
    StreamChunk,
    ToolCall,
)

logger = logging.getLogger(__name__)


class ToolCallAccumulator:
    """Reassembles streamed tool-call fragments into :class:`ToolCall` objects."""

    def __init__(self) -> None:
        # Insertion-ordered so the assembled calls keep provider order.
        self._data: dict[int, dict] = {}
        self._failed = False
        # How the reply ended, as far as it has said.
        self._finish: str | None = None

    def take(self, chunk: StreamChunk) -> None:
        """Fold one stream chunk in. Every consumer of a reply calls this.

        A chunk that says the reply failed empties the buffer for good:
        calls streamed before it, and any that might follow, are never
        built.
        """
        if chunk.finish_reason == FINISH_ERROR:
            self.discard()
            return
        self.add_chunk(chunk.tool_calls)
        if chunk.finish_reason:
            self._finish = chunk.finish_reason

    @property
    def finish_reason(self) -> str | None:
        """How the reply ended: the last reason a chunk gave, if any did."""
        return FINISH_ERROR if self._failed else self._finish

    @property
    def cut_short(self) -> bool:
        """True when the reply said it ended early (out of tokens, filtered)."""
        return not self._failed and self._finish in FINISH_CUT_SHORT

    @property
    def unfinished(self) -> str:
        """Why streamed tool calls will not be run, or "" when they will be.

        A sentence fragment for the user: something was asked for and
        then nothing happened, which needs saying.
        """
        if self._failed or not self._data or self._finish in FINISH_TOOL_CALLS:
            return ""
        if self._finish in ("length", "max_tokens"):
            return "the reply ran out of output tokens before it finished asking"
        if self._finish == "content_filter":
            return "the reply was stopped by a content filter"
        if self._finish is None:
            return "the reply ended without saying it was complete"
        return f"the reply ended ({self._finish}) without finishing the request"

    @property
    def whole(self) -> bool:
        """True when the reply ended, by its provider's own word, complete.

        With a tool request, or with a plain "stop" and nothing asked
        for. A stream that simply ran out says neither, and is not
        whole: it may have been interrupted anywhere.
        """
        if self._failed:
            return False
        if self._finish in FINISH_TOOL_CALLS:
            return True
        return self._finish == FINISH_STOP and not self._data

    @property
    def incomplete(self) -> bool:
        """True when the reply is not a whole one, tool calls or not.

        It failed, was cut short, or stopped without saying it was done.
        Nothing in such a reply is acted on: not its tool calls, and
        not the file changes or commands in its text either (a command
        cut off mid-line is a different command).
        """
        return not self.whole

    @property
    def stopped_early(self) -> str:
        """Why a reply that asked for no tool is not whole, or "".

        A sentence fragment for the user, as :attr:`unfinished` is for
        a reply that did ask. A failed reply gives "": its error is
        already in the chat.
        """
        if self._failed or self._data or self.whole:
            return ""
        if self._finish in ("length", "max_tokens"):
            return "the reply ran out of output tokens"
        if self._finish == "content_filter":
            return "the reply was stopped by a content filter"
        if self._finish is None:
            return "the reply ended without saying it was complete"
        return f"the reply ended early ({self._finish})"

    def finished_calls(self) -> list[ToolCall]:
        """The calls to run: those of a reply that ended by asking for them.

        What every consumer runs. :meth:`build` only assembles; it does
        not say whether the reply the calls came from was a whole one.
        """
        reason = self.unfinished
        if reason:
            logger.warning(
                "Not running %d tool call(s) %s: %s",
                len(self._data),
                [entry["function"]["name"] for entry in self._data.values()],
                reason,
            )
            return []
        return self.build()

    def discard(self) -> None:
        """The reply failed: forget its tool calls and accept no more."""
        if self._data:
            logger.warning(
                "Dropping %d tool call(s) from a reply that failed: %s",
                len(self._data),
                [entry["function"]["name"] for entry in self._data.values()],
            )
        self._data.clear()
        self._failed = True

    @property
    def failed(self) -> bool:
        """True once the reply these calls came from has failed."""
        return self._failed

    def add_chunk(self, tool_calls: list[dict] | None) -> None:
        """Fold one stream chunk's ``tool_calls`` list into the buffer.

        Accepts ``None``/empty for chunks that carry no tool-call data, so
        callers can pass ``chunk.tool_calls`` unconditionally.
        """
        if not tool_calls or self._failed:
            return
        for tc in tool_calls:
            idx = tc.get("index", 0)
            incoming_id = tc.get("id") or ""
            entry = self._data.get(idx)

            # Hardening: a well-behaved provider sends a call's ``id`` once,
            # on its opening chunk, and never reuses an ``index`` for a
            # different call. If a *different* non-empty id lands on an
            # index we're already accumulating, the provider has reused the
            # slot — concatenating the new call's argument fragments onto
            # the old call would silently corrupt both. Detect it and give
            # the new call its own slot instead of trusting the index.
            if entry is not None and incoming_id and entry["id"] and incoming_id != entry["id"]:
                logger.warning(
                    "Tool-call index %s reused for a new id (%s, had %s) — "
                    "allocating a separate slot to avoid argument corruption",
                    idx,
                    incoming_id,
                    entry["id"],
                )
                idx = self._next_free_index()
                entry = None

            if entry is None:
                entry = {"id": incoming_id, "function": {"name": "", "arguments": ""}}
                self._data[idx] = entry

            if incoming_id:
                entry["id"] = incoming_id
            for key in ("gemini_signature", "gemini_id"):
                if tc.get(key):
                    entry[key] = tc[key]
            func = tc.get("function") or {}
            if func.get("name"):
                entry["function"]["name"] = func["name"]
            if func.get("arguments"):
                entry["function"]["arguments"] += func["arguments"]

    def _next_free_index(self) -> int:
        # Synthetic index above every key in use, so a reused-slot call
        # gets its own entry without clobbering anything already buffered.
        return max(self._data) + 1 if self._data else 0

    @property
    def empty(self) -> bool:
        return not self._data

    def summary(self) -> dict[int, dict]:
        """Compact, log-safe view: id, name, and argument length per call.

        Deliberately omits the raw ``arguments`` string, which can contain
        user data, so the result is safe to drop straight into a log line.
        """
        return {
            idx: {
                "id": e["id"],
                "name": e["function"]["name"],
                "args_len": len(e["function"]["arguments"]),
            }
            for idx, e in self._data.items()
        }

    def build(self) -> list[ToolCall]:
        """Materialise the buffered fragments into :class:`ToolCall` objects.

        Calls that never received a function name are dropped — a name-less
        tool call can't be dispatched and is always a provider artifact.
        """
        return [
            ToolCall(
                id=e["id"],
                function_name=e["function"]["name"],
                arguments=e["function"]["arguments"],
                gemini_signature=e.get("gemini_signature"),
                gemini_id=e.get("gemini_id"),
            )
            for e in self._data.values()
            if e["function"]["name"]
        ]
