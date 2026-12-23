"""One review round of a review loop: the reviewer's own small, read-only agent.

The reviewer gets a fresh request each round: the review contract as its
system prompt, and the user's request, the changes and the ledger as its
message (``loop.review_request``). It doesn't see the builder's
conversation, so it isn't anchored on the builder's reasoning, and no
tool history is handed from one provider to another.

It may look around the project with tools that read and never change:
reading and searching files, listing folders, reading a file as of a
commit, and ``loop_changes`` for the diff of one file the round's
message had no room for. Nothing it can call changes anything, so it
needs no approvals, and any other tool it asks for is refused.

It has at most ``MAX_TOOL_ROUNDS`` rounds of tools. After that it is
asked for its verdict without them. A reply with no readable verdict is
asked once more for the JSON alone.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from polyglot_ai.core.ai.models import FINISH_ERROR, FINISH_STOP, ToolCall
from polyglot_ai.core.ai.tool_streaming import ToolCallAccumulator
from polyglot_ai.core.review.loop import (
    ReviewReply,
    _evidence,
    _last_json_object,
    _requirement_key,
    own_words,
    parse_review,
)
from polyglot_ai.core.review.loop_verification import compact_request, request_metrics

logger = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 12
#: The tools a reviewer may call, besides ``loop_changes``.
READ_TOOLS = ("file_read", "file_search", "list_directory", "git_show_file")

LOOP_CHANGES_TOOL = {
    "type": "function",
    "function": {
        "name": "loop_changes",
        "description": (
            "The changes made during this review loop, as a unified diff. Give a path for "
            "that file's diff, or no path for the list of changed files."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "offset": {
                    "type": "integer",
                    "description": "Character offset for another page of a long patch or list.",
                },
                "scope": {"type": "string", "enum": ["round", "cumulative"]},
                "path": {"type": "string", "description": "A changed file's path"},
            },
            "required": [],
        },
    },
}

#: Finds files by subject, from the project's own index. The reviewer is
#: shown the changes; this is how it reaches the callers, tests and
#: similar code that the changes don't show.
RELATED_FILES_TOOL = {
    "type": "function",
    "function": {
        "name": "related_files",
        "description": (
            "Project files most related to a description, a function or class name, or a "
            "feature ('where account switching is handled', 'tests for upload retries'). "
            "Returns paths, best match first, to read with file_read."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to look for"},
            },
            "required": ["query"],
        },
    },
}
#: Tools answered by the loop itself rather than by the app's registry.
OWN_TOOLS = ("loop_changes", "related_files")

_VERDICT_NOW = (
    "You have used all your tool calls. Give your verdict now from what you have seen: "
    "finish with the JSON object, and don't call any tools."
)
_JSON_ONLY = (
    "Your reply had no readable verdict. Reply with the JSON object only, exactly as the "
    "instructions describe."
)


class ReviewerFailed(Exception):
    """The reviewer's request failed. ``kind`` is an ``ErrorKind`` value, if known."""

    def __init__(self, message: str, kind: str | None = None) -> None:
        super().__init__(message)
        self.kind = kind


@dataclass
class ReviewRound:
    reply: ReviewReply | None
    text: str
    #: (tool name, arguments, first line of the result) per call, for the review card.
    tool_log: list[tuple[str, str, str]] = field(default_factory=list)
    requests: list[tuple[int, int]] = field(default_factory=list)
    metrics: list[dict] = field(default_factory=list)

    @property
    def tokens_in(self) -> int:
        return sum(tin for tin, _ in self.requests)

    @property
    def tokens_out(self) -> int:
        return sum(tout for _, tout in self.requests)


def tool_definitions(all_tools: list[dict], *, related_files: bool = False) -> list[dict]:
    """The reviewer's tools, from the app's definitions."""
    chosen = [t for t in all_tools if t.get("function", {}).get("name") in READ_TOOLS]
    return [*chosen, LOOP_CHANGES_TOOL, *([RELATED_FILES_TOOL] if related_files else [])]


Execute = Callable[[str, str], Awaitable[str]]


#: Characters of a diff that one ``loop_changes`` call gives.
CHANGES_PAGE = 12_000


def _merge_correction(
    first: ReviewReply,
    reply: ReviewReply,
    text: str,
    requirements: list[dict],
    confirmed: dict[str, dict],
    conflicts: set[str],
) -> None:
    """A correction can be partial. Keep separate unresolved claims from the first answer."""
    first.requirements = own_words(confirmed, first.requirements)
    reply.requirements = own_words(confirmed, reply.requirements)
    ids = {_requirement_key(row["text"]): f"R{i}" for i, row in enumerate(requirements, 1)}

    def key(row):
        name = _requirement_key(row["text"])
        return (
            ("id", row.get("id") or ids[name]) if row.get("id") or name in ids else ("text", name)
        )

    corrected = {key(row) for row in reply.requirements}
    # Asked which of two contradicting answers holds, the new one replaces the old.
    settled = {("id", ref) for ref in conflicts} & corrected
    named = {("id", ref) for ref in confirmed}
    kept = [
        row
        for row in first.requirements
        if key(row) not in settled
        and (key(row) not in corrected or row["status"] in ("missing", "partial"))
        # One row for "all of it" is what the separate answers replace.
        and not (named & corrected and key(row)[0] == "text" and row["status"] == "met")
    ]
    reply.requirements = kept + reply.requirements
    # A citation correction is not permission to silently drop an existing F ID.
    reply.previous = [
        row
        for row in reply.previous
        if row["status"] != "withdrawn"
        or (isinstance(row.get("note"), str) and row["note"].strip())
    ]
    ruled = {row["id"].strip().upper() for row in reply.previous}
    reply.previous += [row for row in first.previous if row["id"].strip().upper() not in ruled]

    withdrawals = (_last_json_object(text) or {}).get("withdrawals")
    reasons = (
        {
            item["id"]: item["reason"].strip()[:500]
            for item in withdrawals
            if isinstance(item, dict)
            and isinstance(item.get("id"), str)
            and isinstance(item.get("reason"), str)
            and item["reason"].strip()
        }
        if isinstance(withdrawals, list)
        else {}
    )
    for i, original in enumerate(first.findings, 1):
        if not _evidence(original.get("evidence")):
            continue
        if reason := reasons.get(f"N{i}"):
            reply.summary += f"\nWithdrawn after correction: {original['title']} — {reason}"
            continue
        if not any(
            all(item.get(k) == original.get(k) for k in ("title", "file", "line", "severity"))
            and _evidence(item.get("evidence"))
            for item in reply.findings
        ):
            reply.findings.append(original)


async def run_review(
    provider,
    model_id: str,
    system_prompt: str,
    request: str,
    *,
    tools: list[dict],
    execute: Execute,
    loop_changes: Callable[..., str],
    max_tokens: int = 8000,
    max_tool_rounds: int = MAX_TOOL_ROUNDS,
    ensure_active: Callable[[], None] | None = None,
    check_checkout: Callable[[], Awaitable[None]] | None = None,
    on_status: Callable[[str], None] | None = None,
    result: ReviewRound | None = None,
    follow_up: Callable[[ReviewReply], str] | None = None,
    images: list | None = None,
    parse: Callable[[str], object | None] = parse_review,
    requirements: list[dict] | None = None,
    merge_correction: bool = True,
    confirmed: dict[str, dict] | None = None,
    conflicts: Callable[[ReviewReply], set[str]] | None = None,
    own_tools: tuple[str, ...] = (),
    on_delivery: Callable[[ToolCall, str, str | None], None] | None = None,
) -> ReviewRound:
    """Run one review round to its verdict.

    ``result``, when given, is filled in as the round goes, so the
    tokens used so far are known even if it fails or is stopped.
    ``follow_up`` may return one more question about a readable verdict
    (findings without evidence); it is asked once, and the answer to it
    is the verdict if it can be read, else the first one stands.
    ``parse`` reads the reply, for a caller that asks for other JSON than
    a review's. ``own_tools`` are further reading tools ``execute`` answers.
    """
    from polyglot_ai.core.ai.context_budget import RequestPrefix, prepare

    prefix = RequestPrefix()

    allowed = {t["function"]["name"] for t in tools} & {*READ_TOOLS, *OWN_TOOLS, *own_tools}
    first: dict = {"role": "user", "content": request}
    if images:
        # The owner's screenshots, in the shape every provider client reads.
        from polyglot_ai.core.ai.models import Message

        first = Message(role="user", content=request, attachments=list(images)).to_api_dict(
            include_images=True
        )
    messages: list[dict] = [first]
    result = result if result is not None else ReviewRound(reply=None, text="")
    pending: list[tuple[ToolCall, str]] = []
    rounds = 0
    asked_for_json = False
    first: ReviewReply | None = None  # the verdict a follow-up question was asked about
    while True:
        # The tools stay on offer even when no more calls will be run:
        # some providers refuse a history of tool calls without them.
        if ensure_active:
            ensure_active()
        if check_checkout:
            await check_checkout()
        fitted = compact_request(
            prepare(messages, system_prompt, tools, model_id, max_tokens, prefix=prefix)
        )
        text, calls, usage = await _one_reply(
            provider, model_id, system_prompt, fitted.messages, tools, max_tokens
        )
        if ensure_active:
            ensure_active()
        if pending and on_delivery:
            # Match only the latest tool exchange. Providers can reuse IDs in later turns.
            delivered = {}
            for message in reversed(fitted.messages):
                if message.get("role") == "assistant":
                    break
                if message.get("role") == "tool":
                    delivered[message.get("tool_call_id")] = message.get("content")
            for call, original in pending:
                on_delivery(call, original, delivered.get(call.id))
            pending.clear()
        tin = usage.get("prompt_tokens") or 0
        tout = usage.get("completion_tokens") or 0
        result.requests.append((tin, tout))
        result.metrics.append(request_metrics(fitted, usage))
        if calls and rounds < max_tool_rounds:
            rounds += 1
            messages.append(
                {
                    "role": "assistant",
                    "content": text or None,
                    "tool_calls": [c.as_dict() for c in calls],
                }
            )
            for call in calls:
                if on_status:
                    on_status(_status(call))
                # Check outside _run_tool: a checkout change stops the round,
                # it must never be converted into a tool result for the model.
                if check_checkout:
                    await check_checkout()
                output = await _run_tool(call, allowed, execute, loop_changes)
                if check_checkout:
                    await check_checkout()
                if on_delivery:
                    pending.append((call, output))
                result.tool_log.append(
                    (call.function_name, call.arguments, output.split("\n", 1)[0][:160])
                )
                messages.append({"role": "tool", "tool_call_id": call.id, "content": output})
            if rounds >= max_tool_rounds:
                messages.append({"role": "user", "origin": "app", "content": _VERDICT_NOW})
            continue
        reply = None if calls else parse(text)
        if first is not None:
            # The answer to the follow-up. Unreadable, and the verdict
            # it was asked about stands as it was.
            if reply is not None:
                if merge_correction:
                    _merge_correction(
                        first,
                        reply,
                        text,
                        requirements or [],
                        confirmed or {},
                        conflicts(first) if conflicts else set(),
                    )
                result.text, result.reply = text, reply
            return result
        result.text, result.reply = text, reply
        question = follow_up(reply) if reply is not None and follow_up else ""
        if question:
            if merge_correction and reply.previous:
                question += (
                    " To withdraw an existing F ID, explain why in its previous entry's note."
                )
            if merge_correction and any(_evidence(f.get("evidence")) for f in reply.findings):
                question += (
                    " Earlier supported findings remain open. To explicitly withdraw one, include "
                    '"withdrawals": [{"id":"N1","reason":"specific justification"}] '
                    "using its 1-based position in the original findings array."
                )
            first = reply
            messages.append({"role": "assistant", "content": text})
            messages.append({"role": "user", "origin": "app", "content": question})
            rounds = max_tool_rounds  # no more tool calls: the answer is due
            continue
        if result.reply is not None or asked_for_json:
            return result
        asked_for_json = True
        messages.append({"role": "assistant", "content": text or "(no reply)"})
        messages.append({"role": "user", "origin": "app", "content": _JSON_ONLY})
        # From here on a tool call is not answered: the verdict is due.
        rounds = max_tool_rounds


async def _one_reply(provider, model_id, system_prompt, messages, tools, max_tokens):
    text = ""
    usage: dict = {}
    acc = ToolCallAccumulator()
    async for chunk in provider.stream_chat(
        messages=messages,
        model=model_id,
        tools=tools,
        system_prompt=system_prompt,
        temperature=0.1,
        max_tokens=max_tokens,
    ):
        if chunk.finish_reason == FINISH_ERROR:
            raise ReviewerFailed(
                chunk.delta_content or "The reviewer's request failed.", chunk.error_kind
            )
        if chunk.delta_content:
            text += chunk.delta_content
        if chunk.usage:
            usage = chunk.usage
        acc.take(chunk)
    calls = acc.finished_calls()
    if not acc.whole or (not calls and acc.finish_reason != FINISH_STOP):
        raise ReviewerFailed("Incomplete reviewer response. Resume to retry.")
    return text, calls, usage


async def _run_tool(call: ToolCall, allowed: set[str], execute: Execute, loop_changes) -> str:
    name = call.function_name
    if name not in allowed:
        return f"Error: {name} is not available to the reviewer. You can only read."
    if name == "loop_changes":
        try:
            args = json.loads(call.arguments or "{}")
        except ValueError:
            args = {}
        if not isinstance(args, dict):
            return "Error: invalid arguments"
        path = str(args.get("path") or "")
        offset = args.get("offset", 0)
        if not isinstance(offset, int) or offset < 0:
            return "Error: invalid offset"
        content = (
            loop_changes(path, "cumulative")
            if args.get("scope") == "cumulative"
            else loop_changes(path)
        )
        end = offset + CHANGES_PAGE
        return content[offset:end] + (
            f"\n[More available. Call loop_changes again with offset {end}.]"
            if end < len(content)
            else ""
        )
    try:
        return await execute(name, call.arguments or "{}")
    except Exception as exc:  # a tool failure is the reviewer's to read
        logger.warning("review loop: reviewer tool %s failed: %s", name, exc)
        return f"Error: {exc}"


def _status(call: ToolCall) -> str:
    try:
        args = json.loads(call.arguments or "{}")
    except ValueError:
        args = {}
    if not isinstance(args, dict):
        args = {}
    target = args.get("path") or args.get("pattern") or ""
    verb = {
        "file_read": "Reading",
        "file_search": "Searching",
        "list_directory": "Listing",
        "git_show_file": "Reading",
        "loop_changes": "Reading the changes in",
        "file_before": "Reading the earlier",
        "related_files": "Finding files about",
    }.get(call.function_name, "Using")
    target = target or (args.get("query") if call.function_name == "related_files" else "") or ""
    return f"{verb} {str(target)[:80]}".strip() + "..."
