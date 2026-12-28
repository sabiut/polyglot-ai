"""One guard around every provider's reply: it can't hang, and is asked again once.

A reply can break off in ways its connection doesn't report. The server
keeps sending "still here" signals and nothing else, the Claude CLI goes
on printing about work of its own, or the stream just ends half-way
through a tool request. The chat then waited on a dead reply.

``guarded`` wraps ``stream_chat`` and

* times the *model*, not the connection. Only a chunk with something in
  it counts: text, reasoning, a piece of a tool request, or an
  ``activity`` a provider reports for what it doesn't pass on. Pings,
  status lines and empty chunks don't;
* holds a tool request back until the reply has ended, so that a broken
  one is never seen, and never mixed with the next attempt's;
* asks again, once, when that is safe: nothing the model asked for has
  been run, and no answer is on screen that would be written twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import re
from dataclasses import replace

from polyglot_ai.constants import EVT_AI_ERROR
from polyglot_ai.core.ai.errors import ErrorKind
from polyglot_ai.core.ai.models import FINISH_ERROR, StreamChunk

logger = logging.getLogger(__name__)

# Seconds without a sign of the model, once it is writing.
WORKING_LIMIT = 180
# The same before it has written anything and while it thinks: some
# models think for minutes and send nothing until they are done.
THINKING_LIMIT = 600

# Failures of the connection or the server, not of the request.
_WORTH_ANOTHER_TRY = frozenset(
    {ErrorKind.NETWORK.value, ErrorKind.TIMEOUT.value, ErrorKind.OVERLOADED.value}
)
_PREPARING = "Preparing the next step..."
_WRITES_FILES = frozenset({"file_write", "file_patch"})
# The file a tool request is about, read from arguments still being written.
_TARGET = re.compile(r'"path"\s*:\s*"((?:[^"\\]|\\.)+)"')


class ReplyCutOff(Exception):
    """The reply broke off while the model was asking for tools. None was run."""


class ReplyStalled(Exception):
    """Nothing came from the model for too long."""


def request_progress(name: str | None, arguments: str) -> str:
    """What to say while a tool request is written: 'Writing src/app.py...'."""
    if name not in _WRITES_FILES:
        return _PREPARING
    match = _TARGET.search(arguments[:2000])
    if not match:
        return _PREPARING
    try:
        path = json.loads(f'"{match.group(1)}"')
    except ValueError:
        return _PREPARING
    return f"Writing {' '.join(str(path).split())}..."


class _Attempt:
    """What one attempt at the reply has sent so far."""

    def __init__(self) -> None:
        self.started = self.said = self.asking = self.ended = False
        self.thinking = True
        self.held: list[list[dict]] = []
        self._calls: dict[int, list] = {}
        self._shown = ""

    def note(self, chunk: StreamChunk) -> None:
        self.started = True
        if chunk.tool_calls or chunk.activity == "asking":
            self.asking, self.thinking = True, False
        elif chunk.delta_content or chunk.activity == "writing":
            self.said = self.said or bool((chunk.delta_content or "").strip())
            self.thinking = False
        elif chunk.delta_reasoning or chunk.activity == "thinking":
            self.thinking = True

    def hold(self, chunk: StreamChunk) -> StreamChunk:
        """Keep the pieces of a request; what is passed on says only what it is."""
        if not chunk.tool_calls:
            return chunk
        self.held.append(chunk.tool_calls)
        text = ""
        for piece in chunk.tool_calls:
            function = piece.get("function") or {}
            call = self._calls.setdefault(piece.get("index", 0), [None, ""])
            call[0] = function.get("name") or call[0]
            if len(call[1]) < 4000:
                call[1] += function.get("arguments") or ""
                text = request_progress(*call)
        if text and text != self._shown:
            self._shown = text
            return replace(chunk, tool_calls=None, progress=text)
        return replace(chunk, tool_calls=None)


def _shows(chunk: StreamChunk) -> bool:
    return any(
        value is not None
        for value in (
            chunk.delta_content,
            chunk.delta_reasoning,
            chunk.tool_calls,
            chunk.finish_reason,
            chunk.usage,
            chunk.progress,
        )
    )


def guarded(stream_chat=None, *, whole_calls: bool = False):
    """Decorate a provider's ``stream_chat``. See the module's own words.

    ``whole_calls``: the provider sends a tool request in one piece, so a
    long file is written in silence and gets the longer limit.
    """
    if stream_chat is None:
        return functools.partial(guarded, whole_calls=whole_calls)

    @functools.wraps(stream_chat)
    async def stream(self, *args, **kwargs):
        model = str(kwargs.get("model") or (args[1] if len(args) > 1 else ""))
        recover = kwargs.pop("_task_recover", None)
        for last_try in (False, True):
            seen = _Attempt()
            failure: StreamChunk | None = None
            stalled = False
            waited = 0.0  # seconds spent on this reply since the model's last sign
            now = asyncio.get_running_loop().time
            async with contextlib.aclosing(stream_chat(self, *args, **kwargs)) as source:
                while failure is None:
                    limit = THINKING_LIMIT if seen.thinking or whole_calls else WORKING_LIMIT
                    clock = asyncio.timeout(max(0.0, limit - waited))
                    began = now()
                    try:
                        async with clock:
                            if waited >= limit:
                                # Buffered metadata can yield synchronously. Give
                                # the expired timer a chance to cancel this read.
                                await asyncio.sleep(0)
                            chunk = await anext(source)
                    except StopAsyncIteration:
                        if seen.asking and not seen.ended:
                            failure = self._handle_stream_error(
                                ReplyCutOff(
                                    "The connection dropped while the model was asking for "
                                    "tools. None of them were run."
                                ),
                                model=model,
                            )
                        break
                    except TimeoutError:
                        if not clock.expired():
                            raise
                        if seen.ended:
                            break  # the reply is whole; only its totals are missing
                        stalled = True
                        failure = self._handle_stream_error(
                            ReplyStalled(
                                f"The reply timed out: nothing came from the model for "
                                f"{limit / 60:g} minutes."
                            ),
                            model=model,
                        )
                        break
                    if chunk.finish_reason == FINISH_ERROR:
                        if recover is not None and chunk.usage:
                            yield StreamChunk(usage=chunk.usage)
                        failure = chunk
                        break
                    # Usage and UI metadata can arrive repeatedly on an idle
                    # connection. Forward them without renewing the deadline.
                    if (
                        chunk.delta_content
                        or chunk.delta_reasoning
                        or chunk.tool_calls
                        or chunk.activity
                        or chunk.finish_reason
                    ):
                        waited = 0.0
                        seen.note(chunk)
                    else:
                        waited += now() - began
                        if chunk.usage is not None or chunk.progress:
                            yield chunk
                        continue
                    if chunk.finish_reason:
                        seen.ended = True
                    passed = seen.hold(chunk)
                    if recover is not None and chunk.tool_calls and not seen.ended:
                        # Signal consumed input without exposing a partial tool call.
                        passed = replace(passed, activity="asking")
                    if seen.ended and seen.held:
                        for pieces in seen.held:
                            yield StreamChunk(tool_calls=pieces)
                        seen.held = []
                    if _shows(passed) or (recover is not None and passed.activity):
                        yield passed
            if failure is None:
                return
            again = (
                not last_try
                and not seen.ended
                and failure.error_kind in _WORTH_ANOTHER_TRY
                and (seen.asking or not seen.said)
                # Before the first word a provider retries a failed
                # connection itself; only silence is left to notice here.
                and (seen.started or stalled)
            )
            if again and recover is not None:
                again = await recover(kwargs)
            if not again:
                # Announced here, not where it happened: a failure that
                # the second attempt makes good is not one to report.
                if failure.error_summary:
                    self._event_bus.emit(EVT_AI_ERROR, error=failure.error_summary)
                yield failure
                return
            logger.warning("%s: the reply broke off, asking once more", self.display_name)
            yield StreamChunk(progress="The reply broke off. Asking again...")
            if seen.said:
                yield self._emit_text_delta(
                    "\n\n*The reply broke off here, so the model was asked again.*\n\n"
                )

    stream.task_recovery = True
    return stream
