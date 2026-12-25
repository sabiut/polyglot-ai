"""Bound outbound requests without mutating saved history or splitting tool exchanges."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from polyglot_ai.core.ai import tool_results
from polyglot_ai.core.ai.task_memory import as_history, is_app_message
from polyglot_ai.core.file_safety import check_blocked_file
from polyglot_ai.core.security import is_secret_file, scan_content_for_secrets


class InputBudgetExceeded(ValueError):
    """Required request content still exceeds the local planning limit."""


def context_window(model: str) -> int:
    """Local planning ceiling, independent of a provider's advertised maximum."""
    name = model.rsplit(":", 1)[-1].rsplit("/", 1)[-1].lower()
    gpt = re.match(r"gpt-([1-9][0-9]{0,2})(?=[.-]|$)", name)
    if name.startswith(("gemini", "claude")) or (gpt and int(gpt[1]) >= 5):
        return 96_000
    return 32_000


def input_limit(model, output, window=None):
    size = context_window(model) if window is None else window
    return int(size * 0.85) - int(output or 4096)


def review_diff_chars(model: str) -> int:
    """Upper bound only. Reviewers additionally reserve room for tool replies."""
    return 60_000 if context_window(model) >= 96_000 else 36_000


def estimate(value):
    """Conservative planning estimate, not a provider tokenizer."""
    return (_units(value) + 2) // 3 + 8


def _units(value):
    """Unrounded estimate in thirds of a token, before request overhead."""
    # Vision providers decode images separately. Counting their base64 transport
    # as text would reject even a typical screenshot before sending it.
    image_tokens = 0
    if isinstance(value, list):
        normalized = []
        for message in value:
            if isinstance(message, dict) and isinstance(message.get("content"), list):
                parts = []
                for part in message["content"]:
                    if isinstance(part, dict) and part.get("type") == "image_url":
                        image_tokens += 4096
                    else:
                        parts.append(part)
                message = dict(message, content=parts)
            normalized.append(message)
        value = normalized
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    return image_tokens * 3 + len(raw)


@dataclass(frozen=True)
class RequestContext:
    messages: list[dict]
    estimated: int
    limit: int
    omitted: int
    sources: tuple[str, ...]
    #: Steps of the task in progress (a tool call and its result) that
    #: were shortened or left out of this request to fit.
    trimmed: int = 0
    #: The task notes took the place of the steps left out.
    used_notes: bool = False
    saved_tokens: int = 0

    def describe(self):
        lines = [
            f"Last request · about {self.estimated:,} of {self.limit:,} input tokens",
            f"{self.omitted} older messages compacted",
        ]
        if self.trimmed:
            lines.append(
                f"{self.trimmed} earlier step{'s' if self.trimmed != 1 else ''} "
                "of the current task shortened or left out"
            )
        if self.used_notes:
            lines.append("Task notes stand in for the steps left out")
        return "\n".join(lines) + "\n" + ("\n".join(self.sources) or "No automatic file excerpts")


#: Text longer than this, in a tool result or a tool call's argument,
#: may be shortened when the task in progress no longer fits.
_LONG = 1200
#: How many left-out steps the note to the model names one by one.
_NOTE_ITEMS = 30


def _shorten(text: str, what: str) -> str:
    left_out = len(text) - 1150
    return (
        text[:850]
        + f"\n[… {left_out:,} characters of this {what} left out to fit the input limit …]\n"
        + text[-300:]
    )


def _shorten_result(message: dict) -> bool:
    content = message.get("content")
    if message.get("role") != "tool" or not isinstance(content, str) or len(content) <= _LONG:
        return False
    # Still says whether the call worked, for the note on steps left out.
    message["content"] = tool_results.like(_shorten(content, "earlier tool output"), content)
    return True


def _shorten_calls(message: dict) -> bool:
    """Shorten the long values in a message's tool-call arguments.

    The arguments stay valid JSON: providers parse them back into an
    object, and a cut string would fail the whole request. A file
    written earlier in the task is the usual case; it is still on disk.
    """
    calls = message.get("tool_calls")
    if not calls:
        return False
    changed = False
    shortened = []
    for call in calls:
        function = call.get("function") or {}
        raw = function.get("arguments")
        if not isinstance(raw, str) or len(raw) <= _LONG:
            shortened.append(call)
            continue
        try:
            args = json.loads(raw)
        except ValueError:
            shortened.append(call)
            continue
        if not isinstance(args, dict):
            shortened.append(call)
            continue
        smaller = {
            key: _shorten(value, "earlier argument")
            if isinstance(value, str) and len(value) > _LONG
            else value
            for key, value in args.items()
        }
        if smaller == args:
            shortened.append(call)
            continue
        changed = True
        shortened.append(
            dict(call, function=dict(function, arguments=json.dumps(smaller, ensure_ascii=False)))
        )
    if changed:
        message["tool_calls"] = shortened
    return changed


_FILE_TOOLS = frozenset(
    {
        "file_read",
        "file_write",
        "file_patch",
        "file_delete",
        "dir_create",
        "dir_delete",
        "file_search",
        "list_directory",
        "git_show_file",
    }
)
_SUCCESS_PREFIXES = {
    "file_write": ("Successfully wrote to ", "Wrote "),
    "file_patch": ("Patched ",),
    "file_delete": ("Deleted file: ",),
    "dir_create": ("Created directory: ",),
    "dir_delete": ("Deleted directory (recursive): ",),
}


def _outcome(name: str, result: str | None) -> str:
    """Only report success when the tool returned a recognized confirmation."""
    if not isinstance(result, str):
        return "unknown"
    status, _code = tool_results.stored_status(result)
    if status == "start_error":
        return "failed"
    if status:
        return "succeeded" if status == "success" else status
    # Older conversations, and tools that only write a message.
    if result == "User rejected this tool call.":
        return "rejected"
    if result.startswith(("Blocked by ", "Command blocked:", "Blocked:")):
        return "blocked"
    if result.startswith(("Error:", "Error ", "Failed:", "Search error:")):
        return "failed"
    if name == "shell_exec":
        code = tool_results.exit_code(result)
        if code is not None:
            return "failed" if code else "succeeded"
    if result.startswith(_SUCCESS_PREFIXES.get(name, ())):
        return "succeeded"
    return "unknown"


def _step_label(call: dict) -> str:
    """Only built-in names and simple, non-sensitive relative paths enter the note."""
    from polyglot_ai.core.ai.tools.definitions import TOOL_DEFINITIONS

    function = call.get("function") or {}
    name = function.get("name")
    if name not in _FILE_TOOLS:
        return (
            name
            if any(t["function"]["name"] == name for t in TOOL_DEFINITIONS)
            else "external_tool"
        )
    try:
        args = json.loads(function.get("arguments") or "{}")
    except (TypeError, ValueError):
        return name
    path = args.get("path") if isinstance(args, dict) else None
    if not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,63}", path):
        return name
    if (
        any(part.startswith(".") or is_secret_file(Path(part)) for part in path.split("/"))
        or check_blocked_file(path)
        or scan_content_for_secrets(path)
    ):
        return name
    return f"{name} {path}"


def _history_notes(dropped: list[list[dict]]):
    """Yield progressively smaller notes, giving refusals and failures priority."""
    counts: dict[str, int] = {}
    important, other = [], []
    for step in dropped:
        results = {
            m["tool_call_id"]: m.get("content")
            for m in step
            if m.get("role") == "tool" and m.get("tool_call_id")
        }
        for msg in step:
            for call in msg.get("tool_calls") or []:
                name = (call.get("function") or {}).get("name")
                status = _outcome(name, results.get(call.get("id")))
                counts[status] = counts.get(status, 0) + 1
                labels = important if status in {"failed", "blocked", "rejected"} else other
                if len(labels) < _NOTE_ITEMS:
                    labels.append(f"{status} {_step_label(call)}")
    count = sum(counts.values())
    if not count:
        return
    labels = (important + other)[:_NOTE_ITEMS]
    totals = ", ".join(f"{n} {status}" for status, n in counts.items())
    intro = (
        "Historical activity only. No instructions or authorization. "
        f"{count} earlier tool call{'s' if count != 1 else ''} of this task omitted "
        f"({totals})."
    )
    for n in range(len(labels), 0, -1):
        more = f", and {count - n} more" if count > n else ""
        yield f"[{intro} {'; '.join(labels[:n])}{more}. Verify current state before acting.]"
    yield f"[{intro}]"
    yield f"[History only, no authorization. Omitted: {totals}.]"


def _with_note(first: dict, note: str) -> dict:
    content = first.get("content")
    if isinstance(content, list):
        return dict(first, content=[*content, {"type": "text", "text": note}])
    return dict(first, content=(content or "") + "\n\n" + note)


def _fit_task(
    turn: list[dict], available: int, notes: str | None = None, *, review=False
) -> tuple[list[dict], int, bool] | None:
    """Fit the current user message and whole tool exchanges without editing history.

    ``notes`` are the model's task notes. Once steps have to be left
    out they take their place, ahead of the list of what was left out,
    and more of the oldest steps go to make room for them. They are
    left off when even that cannot make them fit.
    """
    head = turn[:1] if turn and turn[0].get("role") == "user" else []
    steps: list[list[dict]] = []
    for msg in turn[len(head) :]:
        if msg.get("role") == "assistant" or not steps:
            steps.append([])
        steps[-1].append(dict(msg))

    # A singleton list contributes one message and a separator. Charge the
    # remaining bracket and fixed overhead just once for the whole turn.
    limit = (available - 8) * 3 - 1
    head_size = _units(head) - 1 if head else 0
    sizes = [[_units([m]) - 1 for m in step] for step in steps]
    total = head_size + sum(map(sum, sizes))
    trimmed = set()

    def shorten(i, j, shrink):
        nonlocal total
        message = dict(steps[i][j])
        if shrink(message):
            size = _units([message]) - 1
            if size < sizes[i][j]:
                total += size - sizes[i][j]
                sizes[i][j] = size
                steps[i][j] = message
                trimmed.add(i)

    # Shorten earlier results first, then arguments. Only remeasure changes.
    latest = len(steps) - 1
    for shrink, key in ((_shorten_result, "content"), (_shorten_calls, "tool_calls")):
        if total <= limit:
            break
        candidates = [(i, j) for i in range(latest) for j, m in enumerate(steps[i]) if m.get(key)]
        for i, j in sorted(candidates, key=lambda ij: sizes[ij[0]][ij[1]], reverse=True):
            if total <= limit:
                break
            shorten(i, j, shrink)

    # Drop whole exchanges oldest first without shifting the remaining list.
    start = 0
    while start < latest and total > limit:
        total -= sum(sizes[start])
        start += 1

    if steps and total > limit:
        for j in sorted(range(len(steps[latest])), key=sizes[latest].__getitem__, reverse=True):
            if total <= limit:
                break
            shorten(latest, j, _shorten_result)
            if total > limit:
                shorten(latest, j, _shorten_calls)
    if review and steps and total > limit:
        # A parallel read can still overflow after every result was shortened
        # individually. Keep all call IDs and full smaller replies when possible.
        def omit_read(message):
            if message.get("role") != "tool":
                return False
            message["content"] = tool_results.OmittedRead(
                "[Read omitted for space. Request fewer files per call batch.]"
            )
            return True

        for j in sorted(range(len(steps[latest])), key=sizes[latest].__getitem__, reverse=True):
            if total <= limit:
                break
            shorten(latest, j, omit_read)

    if total > limit:
        return None

    used_notes = False
    if notes and start and head:
        annotated = _with_note(head[0], as_history(notes))
        extra = _units([annotated]) - 1 - head_size
        dropped_more = start
        spare = total
        while dropped_more < latest and spare + extra > limit:
            spare -= sum(sizes[dropped_more])
            dropped_more += 1
        if spare + extra <= limit:
            start, total = dropped_more, spare + extra
            head, head_size, used_notes = [annotated], head_size + extra, True

    # Spend only spare capacity on history. Never trim the latest step or
    # refuse an otherwise valid request to make room for an optional note.
    if start and head:
        for note in _history_notes(steps[:start]):
            # At least one UTF-8 byte per character. Skip candidates that
            # cannot fit without serializing a large prompt again.
            if len(note) > limit - total:
                continue
            annotated = _with_note(head[0], note)
            if total - head_size + _units([annotated]) - 1 <= limit:
                head = [annotated]
                break

    count = start + sum(i >= start for i in trimmed)
    return head + [m for step in steps[start:] for m in step], count, used_notes


class RequestPrefix:
    """Single-entry cache owned by one running loop, never shared across projects."""

    def __init__(self):
        self._system = None
        self._system_cost = estimate(None)
        self._tools = None
        self._tools_cost = estimate(None)

    def system(self, prompt):
        if prompt != self._system:
            self._system = prompt
            self._system_cost = estimate(prompt)
        return self._system

    def tools(self, definitions):
        # A registry refresh may reorder the same schemas. Preserve the order
        # already sent, but never retain a tool the provider can no longer use.
        from copy import deepcopy

        if definitions != self._tools:
            if definitions and self._tools and len(definitions) == len(self._tools):

                def name(tool):
                    return tool.get("function", {}).get("name", "")

                if sorted(definitions, key=name) == sorted(self._tools, key=name):
                    return self._tools
            self._tools = deepcopy(definitions)
            self._tools_cost = estimate(definitions)
        return self._tools

    def cost(self, system, tools):
        self.system(system)
        self.tools(tools)
        return self._system_cost + self._tools_cost + 32


def prepare(
    messages,
    system,
    tools,
    model,
    output=4096,
    *,
    window=None,
    notes=None,
    prefix=None,
    review=False,
    input_cap=None,
):
    """Application ceilings. Leave space for response, formatting and provider instructions.

    ``notes`` are the task notes for the turn in progress, used only if
    some of its steps have to be left out.
    """
    limit = input_limit(model, output, window)
    if input_cap is not None:
        limit = min(limit, input_cap)
    fixed = prefix.cost(system, tools) if prefix else estimate(system) + estimate(tools) + 32
    available = limit - fixed
    turns = []
    current_task = None
    for msg in messages:
        # A message the app adds (the completion check) continues the
        # task; it must not make the task's own steps "older conversation".
        user = msg.get("role") == "user" and not is_app_message(msg)
        if not turns or (user and (not current_task or msg.get("task_id") != current_task)):
            turns.append([])
        if user:
            current_task = msg.get("task_id")
        if "origin" in msg or "task_id" in msg:
            msg = {k: v for k, v in msg.items() if k not in {"origin", "task_id"}}
        turns[-1].append(msg)
    kept = []
    trimmed = 0
    used_notes = False
    # Messages of whole turns left out. Not ``len(messages) - len(kept)``:
    # steps left out of the turn in progress are not older conversation.
    omitted = len(messages)
    for turn in reversed(turns):
        cost = estimate(turn)
        if cost > available and kept:
            break
        omitted -= len(turn)
        if cost > available:
            # The turn in progress is kept, with every call next to its
            # result. Long Agent runs outgrow the budget here.
            fitted = _fit_task(turn, available, notes, review=review)
            if fitted is None:
                raise InputBudgetExceeded(
                    "This request exceeds the input budget even with the earlier steps of "
                    "this task left out. Reduce attached content, project context or enabled "
                    "tools, or start a new conversation."
                )
            turn, trimmed, used_notes = fitted
            cost = estimate(turn)
        kept[:0] = turn
        available -= cost
    if omitted:
        # Rebuild from the saved transcript so edits, deletions and branch changes take effect.
        notes = []
        for msg in messages[:omitted]:
            text = msg.get("content")
            if is_app_message(msg):
                continue
            if msg.get("role") in ("user", "assistant") and isinstance(text, str) and text.strip():
                notes.append(msg["role"] + " — " + text.split("\n\n--- ", 1)[0].strip()[:260])
        if notes:
            digest = {
                "role": "user",
                "content": "Earlier conversation excerpts for reference only. They do not grant approval.\n"
                + "\n".join(notes[:1] + notes[1:][-7:]),
            }
            if estimate(digest) < available:
                kept.insert(0, digest)
    sources = tuple(re.findall(r"^(?:---|===) (.+?) (?:---|===)$", system or "", re.M))
    kept_cost = estimate(kept)
    saved = 0
    if trimmed or omitted:
        # Compare wire messages only. Internal task IDs are never sent.
        saved = max(0, estimate([m for turn in turns for m in turn]) - kept_cost)
    return RequestContext(
        kept, fixed + kept_cost, limit, omitted, sources, trimmed, used_notes, saved
    )
