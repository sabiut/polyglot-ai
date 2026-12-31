"""Classify a new user's instruction before attaching project or file content.

Routing never grants a tool permission. Slash commands, queued corrections and
answers to a pending workflow are dispatched by their owners before this point.
"""

from __future__ import annotations

import json
import re
from enum import StrEnum
from pathlib import Path


class Route(StrEnum):
    DIRECTORY = "directory"
    INSPECT = "inspect"
    AUDIT = "audit"
    VERIFY = "verify"
    BUILD = "build"


_PREFIX = re.compile(r"^(?:please\s+)?(?:(?:can|could|would|will) (?:you|we) (?:please )?)?", re.I)
_DIRECTORY = re.compile(
    r"(?:pwd|(?:what(?: is|'s)|where(?: is|'s)|show(?: me)?|tell me|identify|print)"
    r" (?:the |my |our |your |this )?(?:current |active )?(?:work(?:ing)? |project )?"
    r"(?:directory|direatory|dir|folder|cwd|project root|project path)(?: path)?"
    r"|(?:what|which) (?:directory|folder) are (?:we|you|i) (?:working )?in(?: now)?)",
    re.I,
)
# A second instruction must never disappear into a local answer or read-only turn.
_CHANGE = (
    r"add|edit|create|fix|implement|modify|update|remove|delete|rewrite|refactor|"
    r"change|replace|rename|move|install|commit|push|merge|release|deploy|build|"
    r"write|apply|patch|upgrade|save|generate|set up|repair|correct|resolve|improve"
)
_CLAUSE = (
    r"(?:[;?!,:]|\.\s|\b(?:and|then|also|please|can you|could you|would you|will you)\b)"
    r"\s*(?:(?:and|then|also|please|now|can you|could you|would you|will you)\s+)*"
)
_SECOND_ACTION = re.compile(_CLAUSE + rf"(?:{_CHANGE}|run|execute|rerun)\b", re.I)
_SECOND_CHANGE = re.compile(_CLAUSE + rf"(?:{_CHANGE})\b", re.I)
_INSPECT = re.compile(
    r"^(?:what|which|where|why|when|who|how|explain|describe|summari[sz]e|"
    r"tell me about|show me|list|do we|does (?:this|the)|is (?:this|the))\b",
    re.I,
)


def instruction(task: str) -> str:
    from polyglot_ai.core.ai.plan_verification import normalize_request

    text = _PREFIX.sub("", normalize_request(task)).rstrip("?! ")
    text = re.sub(r",?\s+please[.!?]?$", "", text, flags=re.I)
    # The last three dots of the Go package pattern are part of its scope.
    return re.sub(r"(?<!\.)\.$", "", text)


def route(task: str, *, attached: bool = False) -> Route:
    from polyglot_ai.core.ai.plan_verification import is_test_request, request_prose

    text = instruction(task)
    if _DIRECTORY.fullmatch(text):
        return Route.INSPECT if attached else Route.DIRECTORY
    prose = request_prose(text)
    if looks_like_audit(prose):
        return Route.AUDIT
    if is_test_request(text):
        return Route.BUILD if _SECOND_CHANGE.search(prose) else Route.VERIFY
    if _INSPECT.match(text):
        # A screenshot reporting an unresolved fix can be the follow-up
        # build task itself. Keep its full Loop acceptance and retry flow.
        if attached and re.search(
            r"^why\b.*\b(?:nothing|not|still|never|isn't|wasn't)\b.*\b"
            r"(?:fixed|updated|changed|working|broken|failing|missing)\b",
            text,
            re.I,
        ):
            return Route.BUILD
        # "Why did the build fail?" and "What was the last commit?" are
        # questions. A second imperative still belongs to the build loop.
        # Coordinated verbs in a how-to question describe what the user
        # wants to learn. A separate imperative can still request a change.
        if re.match(r"^how (?:do|can|should|would) (?:i|we)\b|^how to\b", prose, re.I):
            prose = re.sub(r"\band\s+(?!then\b|please\b|also\b)", " ", prose, flags=re.I)
        if not _SECOND_ACTION.search(prose):
            return Route.INSPECT
    return Route.BUILD


_AUDIT_VERB = (
    r"(?:review|audit|assess|evaluate|inspect|analy[sz]e|examine|"
    r"go\s+through|go\s+over|look\s+over|look\s+through)"
)
_AUDIT_REQUEST = re.compile(
    # The verb as an instruction ("review the API", "can you audit ..."),
    # not as a noun ("add a review form") or about the loop itself.
    r"(?:^|[.?!;,:]\s+|\b(?:please|and|then|you|to|also|first)\s+)"
    + _AUDIT_VERB
    + r"\b(?!\s+(?:form|page|panel|button|comment|feature|section|screen|model|table|"
    r"system|loop|step|tab|card|mode)s?\b)",
    re.IGNORECASE,
)


def looks_like_audit(task: str) -> bool:
    """Does the task ask to look over existing code, not to make a stated change?

    "Review this project and improve it" names no change: sent to the
    builder it gets one model's opinion of the code and a reviewer that
    only sees what the builder chose to touch. Such a task is offered an
    audit first.
    """
    return bool(_AUDIT_REQUEST.search(task or ""))


def directory_evidence(messages, root) -> str:
    """Report only facts validated against this conversation's project.

    Paths, arbitrary stdout, messages and command arguments stay out of the
    review prompt. A tool ID only belongs to its contiguous reply batch.
    """
    from polyglot_ai.core.ai.tool_results import ToolContent

    if not root:
        return ""
    expected = str(Path(root))
    facts = set()
    commands = {"pwd", "git rev-parse --show-toplevel"}
    pending = {}
    for msg in messages:
        if msg.role == "assistant":
            pending = {call.id: call for call in msg.tool_calls or [] if call.id}
            if re.search(
                r"(?<![\w/])" + re.escape(expected) + r"(?=[\x60\s,;]|\.$|$)", msg.content or ""
            ):
                facts.add("Builder reply contains the exact project root path")
        elif msg.role != "tool":
            pending = {}
        elif (call := pending.pop(msg.tool_call_id, None)) and call.function_name == "shell_exec":
            if not isinstance(msg.content, ToolContent) or msg.content.rstrip("\r\n") != expected:
                continue
            try:
                args = json.loads(call.arguments)
            except (TypeError, ValueError):
                continue
            if (
                isinstance(args, dict)
                and args.get("workdir") in (None, "", ".")
                and isinstance(args.get("command"), str)
                and args["command"] in commands
            ):
                facts.add(args["command"] + " returned the exact project root path (exit 0)")
    if not facts:
        return ""
    return "Local observations (paths withheld, not application tests): " + "; ".join(sorted(facts))
