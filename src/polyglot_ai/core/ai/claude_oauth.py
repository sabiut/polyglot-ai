"""Claude subscription chat through the user's installed Claude Code CLI.

Claude Code owns the sign-in: it stores and refreshes the credentials,
and this module never reads them. It asks the CLI three things:

* ``claude auth status``: is a Claude subscription signed in?
* an ``initialize`` request: which models does this account have?
  (answered locally by the CLI, no chat request is made)
* ``claude --print``: answer this conversation, streamed as it is written.

The CLI is started with its own tools switched off, in an empty
directory, so by itself it can only reply in text.

Polyglot AI's tools (Plan, Agent, web search, files, the shell) reach
the model without the CLI ever running one. The CLI is shown their
definitions (see ``claude_tool_bridge``); when the model asks for one,
the request is read from the CLI's output, the CLI is stopped, and the
call goes to the chat like any other provider's. The chat runs it, with
its own approvals, and asks again with the result in the conversation.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncGenerator

from polyglot_ai.constants import DATA_DIR
from polyglot_ai.core.ai import claude_tool_bridge as bridge
from polyglot_ai.core.ai import model_catalog
from polyglot_ai.core.ai.models import StreamChunk
from polyglot_ai.core.ai.provider import PROBE_PROMPT, AIProvider, ModelListCache
from polyglot_ai.core.ai.stream_guard import ReplyCutOff, guarded, request_progress
from polyglot_ai.core.bridge import EventBus

logger = logging.getLogger(__name__)
_DISABLED = DATA_DIR / "claude-disconnected"
# Shown only when the CLI can't say which models the account has (an
# older Claude Code). The CLI's own answer is used whenever it gives one.
DEFAULT_MODELS = model_catalog.default_models("anthropic")

_DISCOVERY_TIMEOUT = 30
# How long the CLI gets to exit by itself once it has listed its models.
_SETTLE_TIMEOUT = 5
_RECHECK_TIMEOUT = 3  # Extra wall time for the optional second handshake.
# One line of the CLI's output can carry the whole reply.
_LINE_LIMIT = 32 * 1024 * 1024

# What makes the CLI a plain chat endpoint: no customisations, none of
# its own tools, no MCP servers, nothing written to its session history.
_CHAT_ONLY = (
    "--print",
    "--safe-mode",
    "--tools",
    "",
    "--strict-mcp-config",
    "--no-session-persistence",
)
# The same, for a request that offers Polyglot AI's tools. Safe mode
# would switch off the server that lists them, so what it covers is
# switched off piece by piece: no settings files (and with them no
# CLAUDE.md, hooks or installed plugins), no skills or commands, no
# other MCP servers, none of the CLI's own tools.
_WITH_TOOLS = (
    "--print",
    "--setting-sources",
    "",
    "--disable-slash-commands",
    "--tools",
    "",
    "--strict-mcp-config",
    "--no-session-persistence",
)
# Every tool is listed to the model up front, never fetched on demand,
# and the CLI's own memory of earlier sessions stays out of the chat.
_TOOLS_ENV = {"ENABLE_TOOL_SEARCH": "false", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
# The CLI's own system prompt describes Claude Code in a folder that is
# not the user's project, so one is always given in its place.
_DEFAULT_SYSTEM = "You are an AI assistant inside the Polyglot AI desktop app."
_WITH_TOOLS_INTRO = (
    "Below is the conversation so far, one turn per block, each a JSON object. "
    "Continue it as the assistant by answering the last turn. When a tool would "
    "help, call it through your tool interface; never write a tool call as text."
)
# A tool's name as the model sees it is this plus the bridge's prefix,
# and the two together must fit in 64 characters.
_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,48}")
# Where ``_ask`` notes, beside the usage, why the model's reply ended.
_ENDED = "stop_reason"
_BROKE_OFF = "The connection dropped while Claude was asking for tools. None of them were run."
# The endings that mean the reply is not all there, in the app's words.
_CUT_SHORT = {
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "refusal": "content_filter",
}


@dataclass(frozen=True)
class _Doing:
    """A sign of the model that isn't text: what it does, and what to say of it."""

    activity: str
    text: str = ""


class CliError(Exception):
    """Claude Code reported a failure, or gave no answer."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def drop_unsupported_stream_kwargs(stream_fn, kwargs: dict) -> dict:
    """Return ``kwargs`` minus anything ``stream_fn``'s signature doesn't accept.

    anthropic SDK 1.x removed ``temperature`` from ``messages.stream()``
    and ``messages.create()`` altogether, so passing it raises a Python
    ``TypeError`` *before* any request is made — the 400-based
    strip-and-retry below never gets a chance. Filtering against the
    real signature works for every SDK version at once.
    """
    import inspect

    try:
        params = inspect.signature(stream_fn).parameters
    except (TypeError, ValueError):
        return kwargs
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    dropped = [k for k in kwargs if k not in params]
    if dropped:
        logger.info("Dropping parameters this anthropic SDK doesn't accept: %s", dropped)
    return {k: v for k, v in kwargs.items() if k in params}


def _is_temperature_deprecated_error(error_text: str) -> bool:
    """Detect the 400 newer Claude models return for ``temperature``.

    Anthropic's response is::

        invalid_request_error: `temperature` is deprecated for this
        model.

    Claude Sonnet 4.5+ / Opus 4.7+ raise it; older models still
    accept the parameter. Substring + case-insensitive match for
    the same robustness reason as the OAuth check above.
    """
    if not error_text:
        return False
    lower = error_text.lower()
    return "`temperature`" in lower and "deprecated" in lower


_STATUS_TIMEOUT = 10


def _status() -> dict | None:
    """The sign-in as Claude Code reports it: ``{}`` for none, None for no answer.

    Leaves credential storage, refresh and keychain access to Claude Code.
    """
    cli = shutil.which("claude")
    if not cli:
        return {}
    try:
        result = subprocess.run(
            [cli, "auth", "status", "--json"],
            capture_output=True,
            timeout=_STATUS_TIMEOUT,
            cwd=tempfile.gettempdir(),
        )
        data = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        logger.warning("Could not check Claude Code sign-in")
        return None
    if not isinstance(data, dict) or not isinstance(data.get("loggedIn"), bool):
        logger.warning("Could not read Claude Code's sign-in status")
        return None
    if data["loggedIn"] and data.get("authMethod") == "claude.ai":
        return data if result.returncode == 0 else None
    return {}


def _exposed_tools(
    tools: list[dict], prefix: str = bridge.PREFIX
) -> tuple[list[dict], dict[str, str]]:
    """``tools`` as an MCP server lists them, and {the model's name: ours} for each.

    ``prefix`` is what the CLI puts in front of a listed tool's name
    when it shows it to the model.
    """
    functions = [tool.get("function") if isinstance(tool, dict) else None for tool in tools]
    functions = [function if isinstance(function, dict) else {} for function in functions]
    # Every name that is listed as it is, before any stand-in is made
    # up: a stand-in must not be a name another tool already has.
    taken = {
        str(function.get("name") or "")
        for function in functions
        if _TOOL_NAME.fullmatch(str(function.get("name") or ""))
    }
    listed: list[dict] = []
    names: dict[str, str] = {}
    seen: set[str] = set()
    for number, function in enumerate(functions):
        name = str(function.get("name") or "")
        if not name or name in seen:
            continue  # nameless, or the same tool offered twice
        seen.add(name)
        shown = name
        if not _TOOL_NAME.fullmatch(name):
            # A name the CLI would not accept is listed under a stand-in.
            while (shown := f"tool_{number}") in taken:
                number += 1
            taken.add(shown)
        schema = function.get("parameters")
        if not isinstance(schema, dict) or schema.get("type") != "object":
            schema = {"type": "object", "properties": {}}
        listed.append(
            {
                "name": shown,
                "description": str(function.get("description") or ""),
                "inputSchema": schema,
            }
        )
        names[prefix + shown] = name
    return listed, names


_NO_IMAGES = "For image attachments, select Claude with an Anthropic API key."


def _turns(
    messages: list[dict],
    system_prompt: str | None,
    names: dict[str, str] | None = None,
    no_images: str = _NO_IMAGES,
) -> list[dict]:
    """The conversation as plain turns, earlier tool calls and results included.

    ``names`` is {the model's name for a tool: ours}; a call made earlier
    is shown under the name the model would use to make it again.
    ``no_images`` is what to say when a turn carries an image.
    """
    shown = {ours: theirs for theirs, ours in (names or {}).items()}
    turns = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "system" and system_prompt:
            continue
        if isinstance(content, list):
            if any(part.get("type") != "text" for part in content):
                raise ValueError(no_images)
            content = "\n".join(part["text"] for part in content)
        turn = {"role": role, "content": content or ""}
        if role == "assistant" and msg.get("tool_calls"):
            turn["tool_calls"] = [_earlier_call(call, shown) for call in msg["tool_calls"]]
        elif role == "tool":
            turn["tool_call_id"] = msg.get("tool_call_id", "")
        turns.append(turn)
    return turns


def _earlier_call(call: dict, shown: dict[str, str]) -> dict:
    function = call.get("function") or {}
    name = str(function.get("name") or "")
    arguments = function.get("arguments") or "{}"
    try:
        arguments = json.loads(arguments)
    except (TypeError, ValueError):
        pass  # shown as the model wrote it
    return {"id": call.get("id", ""), "name": shown.get(name, name), "arguments": arguments}


def _prompt(messages: list[dict], system_prompt: str | None) -> bytes:
    # Keep project context and chat text out of process arguments.
    turns = _turns(messages, system_prompt)
    if system_prompt:
        turns.insert(0, {"role": "system", "content": system_prompt})
    return (
        "Continue this conversation. Answer the latest user message in text. "
        "You cannot run IDE tools or change files.\n" + json.dumps(turns, ensure_ascii=False)
    ).encode()


def _prompt_with_tools(
    messages: list[dict], system_prompt: str | None, names: dict[str, str]
) -> bytes:
    """The conversation as one message of many blocks, a turn in each.

    A turn is its own block so that the next request, which repeats this
    one and adds to it, is recognised as a continuation and the part
    already read is not counted against the plan in full again.
    """
    blocks = [_WITH_TOOLS_INTRO]
    blocks += [
        json.dumps(turn, ensure_ascii=False) for turn in _turns(messages, system_prompt, names)
    ]
    message = {"role": "user", "content": [{"type": "text", "text": block} for block in blocks]}
    return json.dumps({"type": "user", "message": message}, ensure_ascii=False).encode() + b"\n"


def _offer_tools(folder: str, listed: list[dict], system_prompt: str | None) -> tuple[str, ...]:
    """Write what the CLI needs to list ``listed`` and return the arguments for it.

    Files, not arguments: tool definitions and the system prompt (which
    carries project context) stay out of the process list.
    """
    tools_file = Path(folder, "tools.json")
    tools_file.write_text(json.dumps(listed), encoding="utf-8")
    server = {
        "command": sys.executable,
        "args": ["-I", "-S", str(Path(bridge.__file__).resolve()), str(tools_file)],
    }
    servers_file = Path(folder, "servers.json")
    servers_file.write_text(
        json.dumps({"mcpServers": {bridge.SERVER_NAME: server}}), encoding="utf-8"
    )
    system_file = Path(folder, "system.txt")
    system_file.write_text(system_prompt or _DEFAULT_SYSTEM, encoding="utf-8")
    return (
        "--mcp-config",
        str(servers_file),
        "--allowedTools",
        f"mcp__{bridge.SERVER_NAME}",
        "--system-prompt-file",
        str(system_file),
        "--input-format",
        "stream-json",
    )


def _tokens_in(usage: dict) -> int:
    """Everything the model read: what was sent fresh and what it already held."""
    return sum(
        int(usage.get(key) or 0)
        for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )


async def _feed(stdin, data) -> None:
    """Write the prompt to the CLI and close its input.

    Gemini writes synchronously with its sign-in check and signals
    when the pipe can be drained. Claude supplies the prompt directly.
    """
    try:
        if isinstance(data, (bytes, bytearray)):
            stdin.write(data)
        else:
            await data
        await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass  # the CLI exited early; its exit status says why
    finally:
        try:
            stdin.close()
        except Exception:
            pass


async def _cli_events(
    cli: str,
    args: tuple[str, ...],
    data,
    *,
    idle_timeout: float | None = None,
    env: dict[str, str] | None = None,
    ready=None,
    folder: str | None = None,
    started=None,
) -> AsyncGenerator[dict, None]:
    """Run the CLI and yield each JSON event it prints, as it prints it.

    The last event is ``{"type": "exit", "returncode": ..., "stderr": ...}``.
    The process is killed if the caller stops listening (Stop pressed,
    an error) or the CLI goes quiet for ``idle_timeout`` seconds.
    ``env`` replaces the inherited environment when given. The CLI runs
    in ``folder``, or in an empty one of its own. ``data`` may be a
    signal that the prompt was written (see :func:`_feed`), and
    ``started`` is called with the process once it exists.
    """
    own = tempfile.TemporaryDirectory() if folder is None else contextlib.nullcontext(folder)
    with own as cwd:
        proc = await asyncio.create_subprocess_exec(
            cli,
            *args,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=_LINE_LIMIT,
        )
        if started is not None:
            started(proc)
        # Fed and drained alongside the read loop: a long conversation
        # is larger than a pipe buffer, and the CLI must never block on
        # a full stderr while we wait for its stdout.
        feeder = asyncio.ensure_future(_feed(proc.stdin, data)) if ready is None else None
        errors = asyncio.ensure_future(proc.stderr.read())
        # Discovery sets its own deadline. Chat and health probes are already
        # bounded by their callers, including the retry before the first word.
        handshake_timeout = min(idle_timeout, 30) if idle_timeout is not None else 30
        try:
            await asyncio.sleep(0)
            while True:
                line = await asyncio.wait_for(
                    proc.stdout.readline(), timeout=idle_timeout if feeder else handshake_timeout
                )
                if not line:
                    break
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    if feeder is None:
                        ready(event)
                        feeder = asyncio.ensure_future(_feed(proc.stdin, data))
                        await asyncio.sleep(0)
                    yield event
            returncode = await asyncio.wait_for(proc.wait(), timeout=idle_timeout)
            stderr = (await errors).decode(errors="replace").strip()
            yield {"type": "exit", "returncode": returncode, "stderr": stderr}
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
            for task in (feeder, errors):
                if task is not None and not task.done():
                    task.cancel()


def _account_models(response: dict) -> list[tuple[str, str, str, bool]]:
    """``(model id, name, description, featured)`` from the CLI's answer.

    The CLI lists aliases ("opus", "sonnet") next to the full ids they
    stand for, plus older models marked ``overflow``. Each model is
    kept once, under its full id, in the CLI's order: the model it
    recommends comes first.
    """
    found: dict[str, tuple[str, str, bool]] = {}
    entries = response.get("models")
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        alias = str(entry.get("value") or "")
        model_id = str(entry.get("resolvedModel") or "")
        if not model_id and alias.startswith("claude-"):
            model_id = alias
        if not model_id:
            continue
        name = str(entry.get("displayName") or "")
        desc = str(entry.get("description") or "")
        if alias == "default":
            # "Default (recommended)" / "Opus 5.5 · For complex work…":
            # the model's own name is in the description.
            name, _, desc = desc.partition(" · ")
            if model_id in found:
                continue
        elif model_id in found and found[model_id][0] and alias != model_id:
            continue
        if name and not name.lower().startswith("claude"):
            name = f"Claude {name}"
        featured = not entry.get("overflow")
        if model_id in found:
            featured = featured or found[model_id][2]
        found[model_id] = (name, desc, featured)
    return [(model_id, *info) for model_id, info in found.items()]


class ClaudeOAuthClient(AIProvider):
    """Text chat via Claude Code. The CLI must never execute IDE tools."""

    name = "claude_oauth"
    display_name = "Claude (Subscription)"

    def __init__(self, event_bus: EventBus, *, check: bool = True) -> None:
        """``check=False`` skips the sign-in check, which runs the CLI.

        Code on the UI thread passes it and awaits :meth:`refresh`
        instead, so starting the app or opening Settings never waits
        on a subprocess.
        """
        super().__init__(event_bus)
        self.is_authenticated = False
        #: The last check got no answer. ``is_authenticated`` is then what was known before.
        self.sign_in_unknown = False
        self._subscription_type: str | None = None
        self._account = ""
        self._model_cache = ModelListCache(DEFAULT_MODELS, self.display_name, keep_order=True)
        self._featured: dict[str, bool] = {}
        if check:
            self.reload_tokens()

    def update_api_key(self, api_key: str) -> None:
        pass

    def reload_tokens(self) -> None:
        """Ask Claude Code whether a subscription is signed in. Blocks."""
        self._apply_status(self._read_status())

    @staticmethod
    def _read_status() -> dict | None:
        return {} if _DISABLED.exists() else _status()

    def _apply_status(self, status: dict | None) -> None:
        self.sign_in_unknown = status is None
        if status is None:
            return  # No answer changes nothing: a slow moment is not a sign-out.
        self.is_authenticated = bool(status)
        self._subscription_type = status.get("subscriptionType")
        # Signing in to Claude Code as someone else, or moving to another
        # plan, is another account as far as models go: its list is asked
        # for again and the last one's refusals don't apply to it.
        changed = self._credentials_changed(
            status.get("email"),
            status.get("orgId"),
            status.get("subscriptionType"),
            status.get("planTier"),
        )
        if changed:
            self._account = ""
            self._featured = {}

    async def refresh(self) -> bool:
        """The same check, off the calling thread. Returns ``is_authenticated``."""
        generation = self._model_cache.generation
        status = await asyncio.to_thread(self._read_status)
        # Publish on the same event loop as discovery. A newer sign-in or
        # logout may already have invalidated the status we just read.
        if generation == self._model_cache.generation:
            self._apply_status(status)
        return self.is_authenticated

    @property
    def account_label(self) -> str:
        if self._account:
            return self._account
        plan = self._subscription_type or ""
        return f"Claude {plan.replace('_', ' ').title()}" if plan else ""

    @staticmethod
    def run_claude_login() -> bool:
        cli = shutil.which("claude")
        if not cli:
            return False
        try:
            if not _status():
                subprocess.run([cli, "auth", "login", "--claudeai"], timeout=180, check=True)
            _DISABLED.unlink(missing_ok=True)
            return True
        except (OSError, subprocess.SubprocessError):
            return False

    @staticmethod
    def is_claude_available() -> bool:
        return shutil.which("claude") is not None

    # ── Models ──────────────────────────────────────────────────────

    async def list_models(self) -> list[str]:
        """The models Claude Code offers this account, recommended first."""
        if not self.is_authenticated:
            return []
        return await self._model_cache.get(self._fetch_models)

    @staticmethod
    async def _ask_for_models(cli: str, *, settle: bool) -> tuple[dict, bool]:
        """``(the CLI's answer, whether it then exited by itself)``.

        With ``settle`` the CLI is given a moment to finish after it has
        answered; otherwise it is stopped as soon as the answer is in.
        """
        request = {
            "type": "control_request",
            "request_id": "models",
            "request": {"subtype": "initialize"},
        }
        args = (*_CHAT_ONLY, "--input-format", "stream-json", "--output-format", "stream-json")
        response: dict = {}
        # Only the handshake is sent: with no user message after it the
        # CLI answers from what it already knows and exits, so nothing
        # is charged to the plan.
        events = _cli_events(
            cli,
            (*args, "--verbose"),
            json.dumps(request).encode() + b"\n",
            idle_timeout=_DISCOVERY_TIMEOUT,
        )
        async with contextlib.aclosing(events):
            async for event in events:
                if event.get("type") != "control_response":
                    continue
                outer = event.get("response")
                inner = outer.get("response") if isinstance(outer, dict) else None
                if isinstance(inner, dict):
                    response = inner
                    break
            if not response or not settle:
                return response, False

            async def _finish() -> None:
                async for _event in events:
                    pass

            try:
                await asyncio.wait_for(_finish(), timeout=_SETTLE_TIMEOUT)
            except asyncio.TimeoutError:
                return response, False
        return response, True

    async def _fetch_models(self) -> list[str]:
        cli = shutil.which("claude")
        if not cli:
            raise CliError("Claude Code CLI not found")
        # The CLI answers from a list it keeps on disk. When that is out
        # of date it still answers from it, and downloads the new one
        # before it exits. So it is left to exit, then asked once more:
        # stopping it at its first answer would keep the old list, and
        # hide newly released models, for good.
        generation = self._model_cache.generation
        response, finished = await self._ask_for_models(cli, settle=True)
        if generation != self._model_cache.generation:
            return []
        if finished:
            try:
                again, _ = await asyncio.wait_for(
                    self._ask_for_models(cli, settle=False), timeout=_RECHECK_TIMEOUT
                )
            except asyncio.TimeoutError:
                logger.debug("Claude model recheck timed out, using the first response")
            except Exception:
                logger.warning("Claude Code did not list its models again", exc_info=True)
            else:
                if _account_models(again):
                    response = again
        # ModelListCache guards its list, but the plan, featured flags and
        # shared catalogue must also belong to the current account.
        if generation != self._model_cache.generation:
            return []
        models = _account_models(response)
        if not models:
            raise CliError("Claude Code did not list any models. Update Claude Code.")
        account = response.get("account")
        if isinstance(account, dict) and account.get("subscriptionType"):
            self._account = str(account["subscriptionType"])
        for model_id, name, desc, _featured in models:
            model_catalog.learn(model_id, name=name, desc=desc)
        self._featured = {model_id: featured for model_id, _n, _d, featured in models}
        return [model_id for model_id, *_ in models]

    def is_featured(self, model_id: str) -> bool | None:
        if self._model_cache.verified and model_id in self._featured:
            return self._featured[model_id]
        return None

    async def _probe_models(self) -> list[str]:
        models = self.visible_models(await self.list_models())
        # The check is a real request against the plan's allowance:
        # start with the lightest current model.
        light = [m for m in models if "haiku" in m and self._featured.get(m, True)]
        return light + [m for m in models if m not in light]

    async def refresh_models(self) -> list[str]:
        # The sign-in is looked at again first: the account may be a
        # different one than when the list was last read.
        await self.refresh()
        return await super().refresh_models()

    # ── Sign-in ─────────────────────────────────────────────────────

    async def test_connection(self) -> tuple[bool, str]:
        """Is a Claude subscription signed in to Claude Code? (No chat request.)"""
        if await self.refresh() and not self.sign_in_unknown:
            return True, "Signed in through Claude Code"
        if self.sign_in_unknown:
            return False, "Couldn't check the Claude sign-in: Claude Code didn't answer. Try again."
        return False, "Not signed in. Sign in to Claude Code with a Claude subscription."

    def logout(self) -> str:
        _DISABLED.parent.mkdir(parents=True, exist_ok=True)
        _DISABLED.touch()
        self.is_authenticated = False
        self.sign_in_unknown = False
        self._subscription_type = None
        self._account = ""
        self._featured = {}
        self._credentials_changed()
        self._model_cache.clear()
        return "Disconnected from Polyglot AI"

    # ── Chat ────────────────────────────────────────────────────────

    async def _ask(
        self,
        model: str,
        prompt: bytes,
        *,
        tools: list[dict] | None = None,
        names: dict[str, str] | None = None,
        system_prompt: str | None = None,
    ) -> AsyncGenerator[str | list | dict | _Doing, None]:
        """Yield the reply's text as it arrives, then a ``usage`` dict.

        With ``tools`` (as :func:`_exposed_tools` gives them, with their
        ``names``), the tools the model asks for are yielded too, as one
        list of tool calls in the chat's own format, and the CLI is
        stopped: running them is the chat's job. They are yielded only
        once the model has finished asking. A reply that fails part-way
        gives none, however much of a request it had written.

        Raises :class:`CliError` when Claude Code reports a failure or
        gives no answer, and ``ValueError`` when it isn't usable at all.
        :class:`ReplyCutOff` is for a reply that broke off while the model
        was asking for tools. The CLI starts on each request as soon as
        it is written, so after such a reply it went through them one by
        one, a minute's failure each, and looked busy all the while. What
        it prints about that is no sign of the model, and yields nothing.
        """
        cli = shutil.which("claude")
        # Checked before every request, not remembered: if Claude Code
        # has been switched to an API key since the last message, this
        # request must not be billed to that key.
        if cli:
            await self.refresh()
            if self.sign_in_unknown:
                await self.refresh()
            if self.sign_in_unknown:
                # Still nothing says this wouldn't be billed to an API key.
                raise CliError(
                    "Couldn't check your Claude sign-in: Claude Code didn't answer, so your "
                    "message was not sent. Please try again."
                )
        if not cli or not self.is_authenticated:
            raise ValueError(
                "Not signed in. Sign in with Claude in Settings, check `claude auth status` "
                "and make sure Claude Code is using your subscription."
            )
        names = names or {}
        streamed = False
        result: dict = {}
        finished: dict = {}
        # The model's tool requests in the message being written, by
        # block number. Held here until that message has completed.
        asked: dict[object, dict] = {}
        complete: list[dict] = []
        asked_usage: dict | None = None
        # Why the model's last message ended ("end_turn", "max_tokens").
        ended = ""
        shown = ""
        with contextlib.ExitStack() as cleanup:
            mode: tuple[str, ...] = _CHAT_ONLY
            folder = env = None
            if tools:
                folder = cleanup.enter_context(tempfile.TemporaryDirectory())
                mode = (*_WITH_TOOLS, *_offer_tools(folder, tools, system_prompt))
                env = {**os.environ, **_TOOLS_ENV}
            args = (
                *mode,
                "--model",
                model,
                "--output-format",
                "stream-json",
                "--verbose",
                "--include-partial-messages",
            )
            # Closed explicitly so the CLI is stopped the moment this stops
            # listening (Stop pressed, an error, a tool asked for), not
            # when the garbage collector gets round to it.
            events = _cli_events(cli, args, prompt, env=env, folder=folder)
            async with contextlib.aclosing(events):
                async for event in events:
                    kind = event.get("type")
                    if kind == "system" and event.get("subtype") == "init":
                        if event.get("apiKeySource") not in (None, "", "none"):
                            # Second line of defence behind the check above.
                            raise ValueError(
                                "Claude Code is using an API key, not your subscription. "
                                "Sign in to Claude Code with your Claude account."
                            )
                    elif kind == "stream_event":
                        inner = event.get("event")
                        if not isinstance(inner, dict):
                            continue
                        what = inner.get("type")
                        delta = inner.get("delta")
                        delta = delta if isinstance(delta, dict) else {}
                        if what == "message_start":
                            if asked:
                                # A new message with a request left half
                                # written: whatever it says, it was told
                                # that request failed.
                                raise ReplyCutOff(_BROKE_OFF)
                            yield _Doing("thinking")
                        elif what == "content_block_start":
                            block = inner.get("content_block")
                            # Only a tool Polyglot AI offered. Anything else
                            # is the CLI's to refuse, which it does itself.
                            if (
                                isinstance(block, dict)
                                and block.get("type") == "tool_use"
                                and block.get("name") in names
                            ):
                                asked[inner.get("index")] = {
                                    "index": len(asked),
                                    "id": str(block.get("id") or ""),
                                    "function": {
                                        "name": names[block["name"]],
                                        "arguments": "",
                                    },
                                }
                                yield _Doing("asking")
                            else:
                                writes = isinstance(block, dict) and block.get("type") == "text"
                                yield _Doing("writing" if writes else "thinking")
                        elif what == "content_block_delta":
                            if delta.get("type") == "text_delta" and delta.get("text"):
                                streamed = True
                                yield str(delta["text"])
                            elif (
                                delta.get("type") == "input_json_delta"
                                and delta.get("partial_json")
                                and inner.get("index") in asked
                            ):
                                call = asked[inner.get("index")]["function"]
                                call["arguments"] += str(delta["partial_json"])
                                text = request_progress(call["name"], call["arguments"])
                                yield _Doing("asking", text if text != shown else "")
                                shown = text
                            elif delta.get("thinking") or delta.get("signature"):
                                yield _Doing("thinking")
                        elif what == "message_delta" and not asked:
                            ended = str(delta.get("stop_reason") or ended)
                        elif what == "message_delta":
                            if delta.get("stop_reason") == "tool_use":
                                # The request is complete. Leaving here
                                # stops the CLI before it does anything
                                # about it.
                                usage = inner.get("usage")
                                asked_usage = usage if isinstance(usage, dict) else {}
                                complete = list(asked.values())
                                break
                            if delta.get("stop_reason") in _CUT_SHORT:
                                # Asking again would only end the same way.
                                raise CliError(
                                    "Claude's reply was cut short before it finished asking for "
                                    f"tools ({delta['stop_reason']}). None of them were run. "
                                    "Try asking for the work in smaller steps."
                                )
                        elif what == "message_stop" and asked:
                            # Over, and never said to be complete.
                            raise ReplyCutOff(_BROKE_OFF)
                    elif kind == "result":
                        result = event
                    elif kind == "exit":
                        finished = event

        if asked_usage is not None:
            yield complete
            yield asked_usage
            return
        if asked and not result.get("is_error"):
            # Whatever the CLI made of it, the model had not finished
            # asking: neither an answer nor a request to run.
            raise ReplyCutOff(f"{_BROKE_OFF} {str(finished.get('stderr') or '')[:300]}".strip())
        answer = result.get("result")
        answer = answer if isinstance(answer, str) else ""
        # No result at all is a CLI that stopped part-way, whatever it
        # had written by then: that is not a reply either.
        if (
            finished.get("returncode")
            or not result
            or result.get("is_error")
            or not (streamed or answer)
        ):
            stderr = str(finished.get("stderr") or "")
            if "unknown option" in stderr or "unknown argument" in stderr:
                raise CliError(
                    "This Claude Code is too old for Polyglot AI. "
                    f"Update it with `claude update`. ({stderr.splitlines()[0][:120]})"
                )
            detail = (answer if result.get("is_error") else stderr) or answer or stderr
            status = result.get("api_error_status")
            raise CliError(
                detail.strip()[:600]
                or "Claude Code returned no answer. Check the model and update Claude Code.",
                status if isinstance(status, int) else None,
            )
        if not streamed:
            # A CLI that sends the reply only once it is complete.
            yield answer
        usage = result.get("usage")
        usage = dict(usage) if isinstance(usage, dict) else {}
        # Carried with the usage: how the reply ended, for stream_chat.
        usage[_ENDED] = ended
        yield usage

    async def _probe_chat(self, model: str) -> None:
        reply = self._ask(model, PROBE_PROMPT.encode())
        async with contextlib.aclosing(reply):
            async for _piece in reply:
                pass

    @guarded
    async def stream_chat(
        self,
        messages: list[dict],
        model: str = "claude-sonnet-4-6",
        tools: list[dict] | None = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        system_prompt: str | None = None,
    ) -> AsyncGenerator[StreamChunk, None]:
        try:
            listed, names = _exposed_tools(tools or [])
            if listed:
                prompt = _prompt_with_tools(messages, system_prompt, names)
            else:
                prompt = _prompt(messages, system_prompt)
            usage: dict = {}
            asked = False
            reply = self._ask(model, prompt, tools=listed, names=names, system_prompt=system_prompt)
            async with contextlib.aclosing(reply):
                async for piece in reply:
                    if isinstance(piece, dict):
                        usage = piece
                    elif isinstance(piece, list):
                        asked = True
                        yield StreamChunk(tool_calls=piece)
                    elif isinstance(piece, _Doing):
                        yield StreamChunk(activity=piece.activity, progress=piece.text or None)
                    else:
                        yield self._emit_text_delta(piece)
            tokens_in = _tokens_in(usage)
            tokens_out = int(usage.get("output_tokens") or 0)
            # "stop" for a reply the CLI finished and reported on. One
            # the model itself had to cut short is passed on as that.
            finish = _CUT_SHORT.get(str(usage.get(_ENDED) or ""), "stop")
            yield StreamChunk(
                finish_reason="tool_calls" if asked else finish,
                usage={
                    **(
                        {"cached_tokens": usage["cache_read_input_tokens"]}
                        if type(usage.get("cache_read_input_tokens")) is int
                        else {}
                    ),
                    "prompt_tokens": tokens_in,
                    "completion_tokens": tokens_out,
                    "total_tokens": tokens_in + tokens_out,
                },
            )
            self._emit_stream_done()
        except Exception as exc:
            yield self._handle_stream_error(exc, model=model)
