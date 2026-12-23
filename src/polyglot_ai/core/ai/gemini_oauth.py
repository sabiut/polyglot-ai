"""Gemini chat on a Google account, through the user's Antigravity CLI (``agy``).

Since June 2026 a personal Google account (free, Google AI Plus, Pro or
Ultra) reaches Gemini from the terminal through the Antigravity CLI;
the older Gemini CLI now serves organisations only. Antigravity owns
the sign-in: it keeps the credentials in the system keyring and this
module never reads them. It asks the CLI three things:

* ``agy login --status``: is a Google account signed in?
* ``agy models``: which models does this account have?
* a headless run fed one message: answer this conversation, streamed.

Antigravity is a coding agent and has no switch that removes its tools.
So every run is started in an empty directory, with a settings override
that denies every kind of tool action and asks before any other, and
the stream is watched: if a tool reports that it ran anyway, the run is
stopped and the reply is refused. By itself it can only answer in text.

Polyglot AI's own tools (Plan, Agent, web search, files, the shell)
reach the model without that changing. The CLI is told they exist (see
``tool_listing``) and still refuses, like any other tool action, when
the model asks for one. The refused request is in the CLI's output:
it is read from there, the CLI is stopped, and the call goes to the
chat like any other provider's. The chat runs it, with its own
approvals, and asks again with the result in the conversation.

Nothing here may spend money the user did not choose to spend: an API
key in the environment is hidden from the CLI, key-based sign-in is
switched off for the run, and so are paid credit overages.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import sys
import secrets
import time
from pathlib import Path
from typing import AsyncGenerator

from polyglot_ai.constants import DATA_DIR
from polyglot_ai.core.ai import agy_sandbox, model_catalog
from polyglot_ai.core.ai.claude_oauth import CliError, _cli_events, _exposed_tools, _turns
from polyglot_ai.core.ai.errors import ErrorKind
from polyglot_ai.core.ai.stream_guard import ReplyCutOff, guarded
from polyglot_ai.core.ai.tool_listing import SERVER_NAME, ToolListing
from polyglot_ai.core.ai.models import StreamChunk
from polyglot_ai.core.ai.provider import PROBE_PROMPT, AIProvider, ModelListCache
from polyglot_ai.core.bridge import EventBus

logger = logging.getLogger(__name__)

CLI_NAME = "agy"
INSTALL_URL = "https://antigravity.google/cli/install.sh"
# The manual fallback also waits for curl to finish before running Bash.
INSTALL_COMMAND = (
    """(file=$(mktemp) || exit 1; trap 'rm -f "$file"' EXIT; """
    f'curl --disable -fsSL --proto =https --proto-redir =https -o "$file" {INSTALL_URL} '
    '&& bash "$file")'
)
_DISABLED = DATA_DIR / "gemini-disconnected"
# Where Google's installer puts ``agy``. An app started from the desktop
# menu often has no ``~/.local/bin`` on its PATH, and one that was
# already running when the CLI was installed never will.
_INSTALL_DIR = Path.home() / ".local" / "bin"
_INSTALL_TIMEOUT = 300
_DOWNLOAD_TIMEOUT = 120
# An install script is a few kilobytes. Anything near this is not one.
_INSTALLER_MAX_BYTES = 1_000_000
_PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY")

#: Stands for "whatever model the account uses by default": the run is
#: started without ``--model``. Offered when the CLI can't list models,
#: so the sign-in is still usable.
ACCOUNT_DEFAULT = "gemini-default"
DEFAULT_MODELS = [ACCOUNT_DEFAULT]

# How long the CLI gets to exit once it has given its result. Until then
# ``stream_guard`` says how long to wait for the model.
_EXIT_TIMEOUT = 180
_STATUS_TIMEOUT = 10
_MODELS_TIMEOUT = 30
_LOGIN_TIMEOUT = 300
_LOGOUT_TIMEOUT = 30

# Every kind of action Antigravity's permission rules know. Deny rules
# win over allow and ask rules and apply in every mode.
_DENY_EVERYTHING = [
    "command(*)",
    "unsandboxed(*)",
    "read_file(*)",
    "write_file(*)",
    "read_url(*)",
    "execute_url(*)",
    "download_url(*)",
    "mcp(*)",
]

# Applied to each run with ``--settings``; never written to the user's
# own settings file.
_RUN_SETTINGS = {
    # No tool action may run, and anything not covered must ask first.
    # A headless run has nobody to ask, so the CLI refuses it.
    "permissions": {"allow": [], "ask": [], "deny": _DENY_EVERYTHING},
    "toolPermission": "strict",
    # Not "auto", which approves actions inside the sandbox on its own.
    "agentMode": "",
    "allowNonWorkspaceAccess": False,
    # The Google account, never an API key someone configured for agy.
    "modelProvider": "",
    # Never buy extra credit when the plan's allowance runs out.
    "useG1Credits": False,
    "disableSlashCommands": True,
}

# Stands in for the account when ``agy login --status`` names nobody:
# refusals are then filed under "this sign-in", which ends at the next
# Sign in or Disconnect (``_forget_refusals``).
_SESSION = secrets.token_hex(16)
_ENV_KEYS = {
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_CONFIG_HOME",
    "SYSTEMROOT",
    "LOCALAPPDATA",
    "APPDATA",
    "TEMP",
    "TMP",
}

_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_ADDRESS = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


class ToolRan(CliError):
    """Antigravity ran a tool itself although every tool action is denied."""


def _env() -> dict[str, str]:
    """The environment for the CLI: ours, minus anything that changes who pays."""
    env = {name: value for name, value in os.environ.items() if name in _ENV_KEYS}
    # An update in the middle of a chat request would stall the reply.
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    return env


def _find_cli() -> str | None:
    """The path to ``agy``: on PATH, or where its installer leaves it."""
    found = shutil.which(CLI_NAME)
    if found:
        return found
    candidate = _INSTALL_DIR / CLI_NAME
    try:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    except OSError:
        pass
    return None


def _run_command(args: list[str], env: dict[str, str], timeout: float) -> tuple[int | None, str]:
    """Run ``args`` to the end. Returns ``(exit code, last line it printed)``.

    The exit code is ``None`` when it ran out of time; everything it
    started is stopped with it, not just the process itself.
    """
    proc = subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        cwd=tempfile.gettempdir(),
        env=env,
        start_new_session=True,  # its own group, so the whole of it can be stopped
    )
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        proc.communicate()
        return None, ""
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    return proc.returncode, (lines[-1][:200] if lines else "")


def _installer_problem(script: Path) -> str:
    """Why a downloaded installer must not be run, or ``""`` if it may be."""
    try:
        data = script.read_bytes()
    except OSError:
        return "nothing was downloaded"
    if not data.strip():
        return "the download was empty"
    if len(data) > _INSTALLER_MAX_BYTES:
        return "the download is too large to be an install script"
    if not data.startswith(b"#!") or b"\0" in data:
        # An error page, a captive portal's sign-in form, a binary.
        return "what was downloaded is not an install script"
    return ""


def install_cli() -> tuple[bool, str]:
    """Download Google's installer for the Antigravity CLI and run it. No sudo.

    Blocks. Only ever called after the person pressed Install. Returns
    ``(installed, message)``.

    The script is fetched whole, over HTTPS only, before any of it
    runs: piped straight into a shell, a download cut off half-way
    would be run as far as it got. Google publishes no checksum or
    signature for it, so there is nothing further to check it against;
    what vouches for it is the HTTPS connection to Google's own host.
    """
    if _find_cli():
        return True, "Antigravity CLI is installed"
    missing = [tool for tool in ("curl", "bash") if not shutil.which(tool)]
    if missing:
        return False, f"{' and '.join(missing)} is needed to install it"
    env = _env()
    for key in _PROXY_KEYS:
        for name in (key, key.lower()):
            if name in os.environ:
                env[name] = os.environ[name]
    logger.info("Installing the Antigravity CLI from %s", INSTALL_URL)
    try:
        with tempfile.TemporaryDirectory(prefix="polyglot-agy-") as folder:
            script = Path(folder) / "install.sh"
            code, said = _run_command(
                [
                    "curl",
                    "--disable",  # Must be first to ignore user curl configuration.
                    "--fail",
                    "--silent",
                    "--show-error",
                    "--location",
                    "--proto",
                    "=https",
                    "--proto-redir",
                    "=https",
                    "--max-filesize",
                    str(_INSTALLER_MAX_BYTES),
                    "--output",
                    str(script),
                    INSTALL_URL,
                ],
                env,
                _DOWNLOAD_TIMEOUT,
            )
            if code is None:
                return False, "The installer took too long to download"
            if code != 0:
                return (
                    False,
                    f"The installer could not be downloaded: {said or f'curl exit {code}'}",
                )
            problem = _installer_problem(script)
            if problem:
                return False, f"The installer was not run: {problem}"
            code, said = _run_command(["bash", str(script)], env, _INSTALL_TIMEOUT)
    except OSError as exc:
        return False, f"The installer could not be started ({exc.strerror or exc})"
    if code is None:
        return False, "The installer took too long and was stopped"
    if code == 0 and _find_cli():
        return True, "Antigravity CLI installed"
    logger.error("Antigravity install failed (exit %s): %s", code, said)
    if code == 0:
        return False, f"The installer finished, but agy is not in {_INSTALL_DIR}"
    return False, f"The installer failed: {said or f'exit code {code}'}"


class StatusUnavailable(Exception):
    """The CLI could not establish whether anyone is signed in."""


def _status() -> tuple[bool | None, str]:
    """Ask Antigravity who is signed in. Blocks briefly.

    The first item is None for an inconclusive check. Only an explicit
    signed-out reply can establish that logout succeeded.

    Returns ``(signed in, address)``, the address as the status line
    gives it ("Signed in as <address> (Google OAuth).") or ``""`` when
    the CLI doesn't give one.
    """
    cli = _find_cli()
    if not cli:
        return None, ""
    try:
        result = subprocess.run(
            [cli, "login", "--status"],
            capture_output=True,
            timeout=_STATUS_TIMEOUT,
            cwd=tempfile.gettempdir(),
            env=_env(),
        )
    except (OSError, subprocess.SubprocessError):
        logger.warning("Could not check the Antigravity sign-in")
        return None, ""
    if result.returncode != 0:
        message = (result.stdout or b"") + b"\n" + (result.stderr or b"")
        if result.returncode == 1 and re.search(
            rb"(?im)^\s*(?:error:\s*)?not signed in(?:[.;]|\s*$)", message
        ):
            return False, ""
        return None, ""
    found = _ADDRESS.search(result.stdout.decode(errors="replace"))
    return True, (found.group(0).lower() if found else "")


def _sign_in() -> tuple[bool | None, str]:
    """Ask Antigravity who is signed in. Blocks briefly.

    Returns ``(signed in, account)``. The first is None when Antigravity
    gave no answer, which is not the same as signed out. ``account`` is a fingerprint of
    the address on the status line, or ``""`` when the CLI doesn't give
    one. The address itself is not kept: the fingerprint is enough to
    tell two accounts apart, and it is all that reaches the
    availability record.
    """
    from polyglot_ai.core.ai import model_availability

    signed_in, address = _status()
    who = model_availability.fingerprint("antigravity", address) if address else ""
    if signed_in is None and not _find_cli():
        signed_in = False  # nothing to be signed in with
    return signed_in, who


def _parse_models(text: str) -> list[tuple[str, str]]:
    """``(slug, display name)`` for each line of ``agy models``.

    The CLI prints one model per line: its slug, a tab (or padding),
    then the name people see. Anything that isn't shaped like that
    ("Fetching available models...") is skipped.
    """
    models: list[tuple[str, str]] = []
    seen: set[str] = set()
    for line in text.splitlines():
        slug, _, name = line.strip().partition("\t")
        if not name:  # padded with spaces instead
            slug, _, name = line.strip().partition(" ")
        name = name.strip()
        if not name or not _SLUG.match(slug) or "-" not in slug or slug in seen:
            continue
        seen.add(slug)
        models.append((slug, name))
    return models


def _list_models() -> list[tuple[str, str]]:
    """Run ``agy models``. Blocks; raises :class:`CliError` when it can't answer."""
    cli = _find_cli()
    if not cli:
        raise CliError("Antigravity CLI not found")
    try:
        result = subprocess.run(
            [cli, "models"],
            capture_output=True,
            timeout=_MODELS_TIMEOUT,
            cwd=tempfile.gettempdir(),
            env=_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CliError(f"Antigravity could not list models: {exc}") from exc
    output = result.stdout.decode(errors="replace")
    models = _parse_models(output)
    if result.returncode != 0 or not models:
        reason = result.stderr.decode(errors="replace").strip() or output.strip()
        raise CliError(reason[:300] or "Antigravity did not list any models.")
    return models


# The tool Antigravity gives the model for calling an MCP server's tool.
_CALL_TOOL = "call_mcp_tool"
# A reply's tool requests reach the output together. Once one has been
# read, this long without another means there are no more: the next
# thing the CLI prints is the model's following turn, seconds away.
_MORE_CALLS_WITHIN = 0.4
_WITH_TOOLS_INTRO = (
    "Continue this conversation as the assistant by answering its last turn. It is "
    "given below as JSON, after the tools.\n"
    "You are inside the Polyglot AI desktop app, not Antigravity's own workspace. "
    "Your built-in tools (files, commands, browser, search) are switched off here "
    "and every call to one is refused. The only tools that work are the app's, "
    f"listed below with their parameters: call one with {_CALL_TOOL}, ServerName "
    f'"{SERVER_NAME}", ToolName the tool\'s name, and Arguments matching its '
    "parameters. Do not look their definitions up anywhere else, and never write "
    "a tool call as text. When several calls are independent, make them together.\n"
)


def _prompt(
    messages: list[dict],
    system_prompt: str | None,
    tools: list[dict] | None = None,
    names: dict[str, str] | None = None,
) -> str:
    """The whole conversation as one message for the CLI.

    Antigravity takes one user message per run and has no system-prompt
    option, so the turns travel as text. It goes in on standard input,
    never on the command line, where other processes could read it.

    With ``tools`` (as an MCP server lists them), their definitions go
    in too: the CLI keeps those in files the model is not allowed to
    read here.
    """
    turns = _turns(
        messages,
        system_prompt,
        names,
        no_images="For image attachments, select Gemini with a Google API key.",
    )
    if system_prompt:
        turns.insert(0, {"role": "system", "content": system_prompt})
    if not tools:
        return (
            "Continue this conversation. Answer the latest user message in text only. "
            "You cannot run tools, read or change files, or browse here.\n"
            + json.dumps(turns, ensure_ascii=False)
        )
    offered = [
        {
            "name": tool["name"],
            "description": tool["description"],
            "parameters": tool["inputSchema"],
        }
        for tool in tools
    ]
    return (
        _WITH_TOOLS_INTRO
        + "Tools: "
        + json.dumps(offered, ensure_ascii=False)
        + "\nConversation: "
        + json.dumps(turns, ensure_ascii=False)
    )


# A silence from the CLI this long, mid-run, is worth a line in the log.
_QUIET = 15.0


class _Timing:
    """Where one run's time went, for the log.

    A reply that takes minutes looks the same in the chat whether the
    CLI was slow to start, the model was thinking, or Google refused
    the request and the CLI was quietly trying again. Runs are
    sandboxed and the CLI's own log goes with the sandbox, so this is
    the only record. Sizes and timings only: nothing anybody wrote.
    """

    def __init__(self, model: str, prompt_bytes: int, tools: bool, clock=time.monotonic) -> None:
        self._clock = clock
        self._model = model
        self._size = prompt_bytes
        self._tools = tools
        self._began = self._last = clock()
        # Seconds the CLI had been running before the prompt, if it was
        # started ahead of it.
        self.started_ahead: float | None = None
        self._marks: dict[str, float] = {}
        self._quiet = 0.0
        self._errors = 0
        self._retries = 0
        self._seen_steps: set[tuple[str, str | int]] = set()
        self._anonymous_step = ""

    def heard(self, event: dict) -> None:
        """Note one event from the CLI."""
        now = self._clock()
        gap, self._last = now - self._last, now
        kind = event.get("event") or event.get("type")
        body = event.get(kind) if isinstance(kind, str) else None
        body = body if isinstance(body, dict) else {}
        step = str(body.get("step_type") or "")
        if gap >= _QUIET:
            self._quiet += gap
            logger.warning(
                "Google sign-in (%s): nothing from Antigravity for %.0fs, then %s",
                self._model,
                gap,
                f"{kind} {step}".strip(),
            )
        if kind == "init":
            self._marks.setdefault("CLI ready", now - self._began)
        elif kind == "result":
            self._marks.setdefault("result", now - self._began)
        elif kind == "step_update":
            if step in ("agent_response", "tool"):
                self._marks.setdefault("first output", now - self._began)
            if step in ("user_input", "agent_response", "tool"):
                self._anonymous_step = ""
            elif step in ("error_message", "retry"):
                # ACTIVE and DONE may describe the same step. Without an
                # identifier, group repeated updates until the run advances.
                step_id = body.get("step_id")
                if isinstance(step_id, (str, int)) and step_id != "":
                    key = (step, step_id)
                    if key in self._seen_steps:
                        return
                    self._seen_steps.add(key)
                    self._anonymous_step = ""
                elif self._anonymous_step == step:
                    return
                else:
                    self._anonymous_step = step
                if step == "retry":
                    self._retries += 1
                else:
                    self._errors += 1
                logger.warning(
                    "Google sign-in (%s): Antigravity reported %s %.0fs in",
                    self._model,
                    step,
                    now - self._began,
                )

    def report(self) -> None:
        now = self._clock()
        total = now - self._began
        # A timeout or cancellation has no next event to close the gap.
        tail = now - self._last
        quiet = self._quiet + (tail if tail >= _QUIET else 0.0)
        marks = ", ".join(f"{name} at {at:.1f}s" for name, at in self._marks.items())
        logger.info(
            "Google sign-in (%s): %.1fs for a %d KB prompt%s%s (%s; error steps: %d, retries: %d, %.0fs silent)",
            self._model,
            total,
            round(self._size / 1024),
            " with tools" if self._tools else "",
            "" if self.started_ahead is None else f", CLI started {self.started_ahead:.0f}s ahead",
            marks or "the CLI never got going",
            self._errors,
            self._retries,
            quiet,
        )


def _asked_for(step: dict, names: dict[str, str]) -> dict | None:
    """The app tool a refused step was a request for, in the chat's own format."""
    if step.get("state") != "ERROR":
        return None
    info = step.get("tool_info")
    info = info if isinstance(info, dict) else {}
    asked = info.get("parameters")
    if str(step.get("tool_name") or info.get("name") or "") != _CALL_TOOL:
        return None
    if not isinstance(asked, dict) or asked.get("ServerName") != SERVER_NAME:
        return None
    name = names.get(str(asked.get("ToolName") or ""))
    if not name:
        return None
    arguments = asked.get("Arguments")
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments if isinstance(arguments, dict) else {})
    return {
        # Antigravity doesn't number its requests; the chat needs each
        # one told apart from the next.
        "id": f"call_{secrets.token_hex(8)}",
        "function": {"name": name, "arguments": arguments},
    }


def _add_usage(total: dict, step: dict) -> None:
    usage = step.get("usage")
    if isinstance(usage, dict):
        for key in ("input_tokens", "output_tokens"):
            total[key] = total.get(key, 0) + int(usage.get(key) or 0)


def _failure(reason: str, fallback: str) -> CliError:
    """Antigravity's own error, with the two sign-in cases said plainly."""
    lower = reason.lower()
    if "keyring is locked" in lower:
        return CliError(
            "Antigravity can't read its sign-in because the system keyring is locked. "
            "Unlock it (log in to the desktop session) and try again.",
            status_code=401,
        )
    if "authentication required" in lower:
        return CliError(
            "Not signed in. Sign in to Antigravity with your Google account "
            "(Settings → Accounts → Sign in with Google).",
            status_code=401,
        )
    return CliError(reason[-500:] or fallback)


def _usage(result: dict) -> dict | None:
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return None
    prompt = int(usage.get("input_tokens") or 0)
    completion = int(usage.get("output_tokens") or 0)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": int(usage.get("total_tokens") or prompt + completion),
    }


def _forget_refusals() -> None:
    """A sign-in ended: drop what was recorded against an unnamed account.

    Refusals are filed under the account ``agy login --status`` names,
    and those are kept: the same account finds them again. A CLI that
    names nobody leaves only "whoever this sign-in is" to file them
    under, and that stops meaning anything at Sign in, at Disconnect,
    and whenever Antigravity is found signed out.
    """
    from polyglot_ai.core.ai import model_availability

    global _SESSION
    key = model_availability.fingerprint("antigravity", _SESSION)
    model_availability.store().clear("gemini_oauth", account=key)
    _SESSION = secrets.token_hex(16)


_NOT_CHECKED = (
    "Couldn't check your Google sign-in: Antigravity didn't answer, so your message was "
    "not sent. The connection may be slow. Please try again."
)
_NOT_SIGNED_IN = (
    "Not signed in. Sign in to Antigravity with your Google account "
    "(Settings → Accounts → Sign in with Google)."
)

# How long a CLI started ahead of time is kept waiting for a prompt.
# Well inside the hour its sign-in token lasts, and short enough that
# an app left open overnight is not holding one.
_WARM_FOR = 600.0


def _check_started(event: dict) -> None:
    """Refuse a CLI that did not start as told: before it is given a prompt."""
    init = event.get("init")
    mode = init.get("permission_mode") if isinstance(init, dict) else None
    if mode == "always-proceed":
        raise ToolRan("Antigravity is set to approve every tool action. The prompt was withheld.")
    if event.get("event") == "result" and isinstance(event.get("result"), dict):
        # It gave up before starting: say what it said, which is
        # usually that nobody is signed in.
        body = event["result"]
        status = str(body.get("status") or "no status")
        raise _failure(str(body.get("error") or "").strip(), f"Antigravity stopped ({status}).")
    if event.get("event") != "init" or mode not in ("strict", "request-review"):
        raise ToolRan("Could not verify Antigravity permissions. The prompt was withheld.")


def _run_key(cli: str, model: str, tools: list[dict] | None) -> tuple:
    """What a started CLI was started for. A prompt needing anything else needs another."""
    listed = json.dumps(tools or [], sort_keys=True, ensure_ascii=False)
    return (cli, model or ACCOUNT_DEFAULT, listed)


class _Run:
    """One sandboxed CLI, from its start to its end.

    Starting one costs seconds before any prompt is looked at: it signs
    in and fetches the account's settings from Google every time. So it
    is started first and given its prompt afterwards, which may be at
    once, or minutes later for one started ahead of the next message
    (see :meth:`GeminiOAuthClient.warm_up`). Either way it is the same
    process in the same sandbox, and has passed :func:`_check_started`
    before it is handed anything.

    It signs in as it starts, as whichever Google account Antigravity
    holds at that moment, and keeps that sign-in for as long as it
    runs. ``account`` is which one the app took that to be when it
    started this (see :meth:`GeminiOAuthClient._signed_in_as`): a
    prompt written for anyone else must never be given to it. For one
    kept waiting, taking is not enough, and ``vouched`` says whether
    Antigravity was asked while it was starting and named the same
    account (see :meth:`GeminiOAuthClient._vouch_for_waiting`).

    Create it inside the event loop. Nothing has been sent to the model,
    and none of the account's allowance used, until :meth:`events`.
    """

    def __init__(
        self, cli: str, model: str, tools: list[dict] | None, account: object = None
    ) -> None:
        self.key = _run_key(cli, model, tools)
        self.account = account
        self.vouched = False
        self.began = time.monotonic()
        # When it said it was ready: its sign-in happened before this.
        self.ready_at: float | None = None
        self.loop = asyncio.get_running_loop()
        self._cli, self._model, self._tools = cli, model, tools
        self._prompt: asyncio.Future = self.loop.create_future()
        self._cleanup = contextlib.AsyncExitStack()
        self._events: AsyncGenerator[dict, None] | None = None
        self._process = None
        self._first: dict | None = None
        self._closed = False
        self._starting = asyncio.ensure_future(self._start())
        # One that fails while nobody is waiting on it is found unusable
        # when it is wanted. Its failure is looked at here so the loop
        # does not report it as never looked at.
        self._starting.add_done_callback(lambda task: task.cancelled() or task.exception())

    def _seen(self, process) -> None:
        self._process = process

    def when_started(self, tell) -> None:
        """Call ``tell(self)`` once starting has ended, however it ended."""
        self._starting.add_done_callback(lambda _task: tell(self))

    async def _start(self) -> None:
        try:
            await self._begin()
        except BaseException:
            # Nothing will come of this one. What it was given goes now,
            # not when somebody next looks at it.
            await self._take_down()
            raise
        if (self._first or {}).get("type") == "exit":
            # It ended before saying anything. Its exit is kept, to be
            # reported to whoever asks; the rest is not needed.
            await self._take_down()

    async def _begin(self) -> None:
        args = [
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--settings",
            json.dumps(_RUN_SETTINGS),
        ]
        if self._model and self._model != ACCOUNT_DEFAULT:
            args += ["--model", self._model]
        env = {
            k: v
            for k, v in _env().items()
            if k in ("LANG", "LC_ALL", "DBUS_SESSION_BUS_ADDRESS", "AGY_CLI_DISABLE_AUTO_UPDATE")
        }
        launcher = Path(__file__).with_name("agy_sandbox.py")
        folder = None
        if self._tools:
            # Where the app's tools are listed, for as long as this
            # run lasts, and the file that tells the CLI so.
            listing = await self._cleanup.enter_async_context(ToolListing(self._tools))
            folder = self._cleanup.enter_context(tempfile.TemporaryDirectory())
            servers = Path(folder, "tool-servers.json")
            servers.write_text(json.dumps(listing.servers), encoding="utf-8")
            env[agy_sandbox.TOOL_SERVERS_ENV] = str(servers)
        self._events = _cli_events(
            sys.executable,
            ("-I", "-S", str(launcher), self._cli, *args),
            # Keep stdin open until events() writes the authorized prompt.
            self._prompt,
            env=env,
            ready=_check_started,
            folder=folder,
            started=self._seen,
        )
        # Its first word, which is where it stops and waits for input.
        self._first = await self._events.__anext__()
        self.ready_at = time.monotonic()

    @property
    def usable(self) -> bool:
        """False once it has ended, failed to start, or been closed."""
        if self._closed:
            return False
        if self._process is not None and self._process.returncode is not None:
            return False
        if not self._starting.done():
            return True
        if self._starting.cancelled() or self._starting.exception() is not None:
            return False
        return (self._first or {}).get("type") != "exit"

    async def events(self, data: bytes, allowed=None) -> AsyncGenerator[dict, None]:
        """Give it ``data`` as its prompt and yield what it prints, start included.

        ``allowed`` is called with this run once it has started. It
        raises if the prompt must not go to this CLI after all:
        starting takes seconds, and the sign-in can end or change in
        them. Nothing is awaited between that call and the prompt being
        written to the pipe buffer.
        Closing this, or leaving it early, stops the CLI.
        """
        try:
            # Raises here whatever starting it raised.
            await self._starting
            if not self._prompt.done():
                if allowed is not None:
                    allowed(self)
                # A queued logout must not run between authorization and write.
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self._process.stdin.write(data)
                self._prompt.set_result(None)
                # Let the feeder drain and close stdin alongside the reader.
                await asyncio.sleep(0)
            if self._first is not None:
                yield self._first
            async for event in self._events:
                yield event
        finally:
            await self.close()

    async def close(self) -> None:
        """Stop the CLI, if it is still going, and take down what it was given."""
        if self._closed:
            return
        self._closed = True
        if not self._starting.done():
            self._starting.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._starting
        await self._take_down()

    async def _take_down(self) -> None:
        """Kill the process, withdraw the prompt, close the tool listing
        and remove its folder. Safe to do twice."""
        if not self._prompt.done():
            # First, so nothing below can be followed by a write.
            self._prompt.cancel()
        try:
            if self._events is not None:
                # Closing the reader is what kills the process.
                with contextlib.suppress(Exception):
                    await self._events.aclose()
        finally:
            await self._cleanup.aclose()


class GeminiOAuthClient(AIProvider):
    """Text chat via the Antigravity CLI. The CLI must never run a tool."""

    name = "gemini_oauth"
    display_name = "Gemini (Google account)"

    def __init__(self, event_bus: EventBus, *, check: bool = True) -> None:
        """``check=False`` skips the sign-in check, which runs the CLI.

        Code on the UI thread passes it and awaits :meth:`refresh`
        instead, so starting the app or opening Settings never waits
        on a subprocess.
        """
        super().__init__(event_bus)
        self.is_authenticated = False
        self._model_cache = ModelListCache(DEFAULT_MODELS, self.display_name, keep_order=True)
        self._listed: set[str] = set()
        self._status_generation = 0
        # Goes up whenever the sign-in ends or becomes another account's.
        # A CLI started before that is signed in as someone else.
        self._sign_in_generation = 0
        # Whether Antigravity names the account that is signed in. When
        # it does not, a change of account cannot be seen from here.
        self._named = False
        # The model and tools the chat is using, or None while it is
        # using another provider (see ``warm_up`` and ``release``).
        self._wanted: tuple | None = None
        self._vouching: set[asyncio.Task] = set()
        # A CLI started ahead of the next prompt, and when to give up on it.
        self._warm: _Run | None = None
        self._warm_timer: asyncio.TimerHandle | None = None
        self._closing: set[asyncio.Task] = set()
        model_catalog.learn(
            ACCOUNT_DEFAULT,
            name="Gemini (account default)",
            desc="Whichever model your Google account uses by default",
            # Reached the same way as a named model, so it has the app's
            # tools too. Images are this route's limit, not the model's.
            tools=True,
            vision=False,
        )
        #: The last check got no answer. ``is_authenticated`` is then what was known before.
        self.sign_in_unknown = False
        if check:
            self.reload_tokens()

    def update_api_key(self, api_key: str) -> None:
        pass

    # ── Sign-in ─────────────────────────────────────────────────────

    def reload_tokens(self) -> None:
        """Ask Antigravity whether a Google account is signed in. Blocks."""
        self._status_generation += 1
        self._apply_status(*((False, "") if _DISABLED.exists() else _sign_in()))

    def _apply_status(self, signed_in: bool | None, who: str) -> None:
        self.sign_in_unknown = signed_in is None
        if signed_in is None:
            return  # No answer changes nothing: a slow moment is not a sign-out.
        self.is_authenticated = signed_in
        self._named = signed_in and bool(who)
        # The list can arrive after the first chat refusal. Keep its account
        # key stable. Explicit Refresh models resets refusals after a plan change.
        if signed_in:
            changed = self._credentials_changed("antigravity", who or _SESSION)
        else:
            changed = self._credentials_changed()
            _forget_refusals()
        if changed:
            self._listed.clear()
        if changed or not signed_in:
            # Whatever was started ahead signed in as the account before.
            # It is stopped, and one still starting is refused its prompt.
            self._sign_in_generation += 1
            self._stop_waiting()

    def _signed_in_as(self) -> tuple:
        """Which sign-in a CLI started now would be using.

        The account's fingerprint, and a count of the times the sign-in
        has ended or changed. The count is what tells apart two
        sign-ins of an account the CLI does not name.
        """
        return (self.account_key, self._sign_in_generation)

    def _check_still_signed_in(self, run: _Run) -> None:
        """Raise unless ``run`` may be given a prompt now.

        Called with the prompt in hand and the CLI ready for it, and
        nothing is awaited between this and the write.
        """
        if not self.is_authenticated or _DISABLED.exists():
            raise ValueError(_NOT_SIGNED_IN)
        if run.account != self._signed_in_as():
            raise CliError(
                "The Google sign-in changed while Antigravity was starting, so your "
                "message was not sent. Please send it again."
            )

    async def refresh(self) -> bool:
        """Only the CLI call runs in a worker. Publish state on the event loop."""
        await self._check_sign_in()
        return self.is_authenticated

    async def _check_sign_in(self) -> bool:
        """Ask who is signed in, and say whether the answer is the one in force.

        False when Antigravity gave no answer (``sign_in_unknown``), or
        a later check, or Disconnect, began while this one was out: its
        answer was discarded. What is known about the sign-in is then no
        newer than before the call.
        """
        self._status_generation += 1
        generation = self._status_generation
        asked_at = time.monotonic()
        status = (False, "") if _DISABLED.exists() else await asyncio.to_thread(_sign_in)
        if generation != self._status_generation:
            return False
        self._apply_status(*status)
        if self.sign_in_unknown:
            return False
        self._vouch_for_waiting(asked_at)
        return True

    def _vouch_for_waiting(self, asked_at: float) -> None:
        """Antigravity was asked at ``asked_at`` who is signed in: does
        that settle which account the CLI started ahead signed in as?

        The CLI signs in by itself as it starts, and what it is marked
        with is only what the app last heard, perhaps minutes before.
        It is vouched for when Antigravity was asked while the CLI was
        starting and named that same account. Asked later, the answer
        says who is signed in now, not who was when the CLI started. A
        different answer has stopped the CLI by the time this runs.
        """
        run = self._warm
        if run is None or run.vouched:
            return
        while_starting = asked_at >= run.began and (
            run.ready_at is None or asked_at <= run.ready_at
        )
        if while_starting and self._named and run.account == self._signed_in_as():
            run.vouched = True

    @staticmethod
    def is_cli_available() -> bool:
        return _find_cli() is not None

    @staticmethod
    def signed_in_account(*, connected_only: bool = False) -> str | None:
        """Return the address, "" for unnamed, or None for signed out.

        A failed check raises StatusUnavailable. The address is for display
        only and is never kept on the provider or written to disk.
        """
        if connected_only and _DISABLED.exists():
            return None
        if not GeminiOAuthClient.is_cli_available():
            return None
        signed_in, address = _status()
        if signed_in is None:
            raise StatusUnavailable
        return address if signed_in else None

    @staticmethod
    def browser_login() -> str | None:
        """Start an explicit browser login and report the resulting account."""
        cli = _find_cli()
        if not cli:
            return None
        try:
            subprocess.run(
                [cli, "login"],
                timeout=_LOGIN_TIMEOUT,
                check=True,
                cwd=tempfile.gettempdir(),
                env=_env(),
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return GeminiOAuthClient.signed_in_account()

    @staticmethod
    def connect_account() -> None:
        """Allow this app to use a verified sign-in."""
        _forget_refusals()
        _DISABLED.unlink(missing_ok=True)

    @staticmethod
    def run_login() -> bool:
        """Connect the current sign-in or start a browser login. Blocks."""
        try:
            account = GeminiOAuthClient.signed_in_account()
            if account is None and GeminiOAuthClient.browser_login() is None:
                return False
            GeminiOAuthClient.connect_account()
            return True
        except (OSError, StatusUnavailable):
            return False

    @staticmethod
    def sign_out_of_cli() -> bool:
        """Sign Antigravity itself out, to sign in as another account. Blocks.

        Unlike :meth:`logout` this is not only this app letting go: it
        runs ``agy logout``, so the terminal is signed out as well.
        True when nobody is signed in afterwards, whatever the command
        said: one that fails or asks a question leaves the sign-in in
        place, and the next sign-in would quietly be the same account.
        """
        cli = _find_cli()
        if not cli:
            return False
        try:
            subprocess.run(
                [cli, "logout"],
                stdin=subprocess.DEVNULL,  # a question is refused, not waited on
                capture_output=True,
                timeout=_LOGOUT_TIMEOUT,
                cwd=tempfile.gettempdir(),
                env=_env(),
            )
        except (OSError, subprocess.SubprocessError):
            logger.warning("Could not run the Antigravity sign-out")
        return _status()[0] is False

    async def test_connection(self) -> tuple[bool, str]:
        """Is a Google account signed in to Antigravity? (No chat request.)"""
        if not self.is_cli_available():
            return False, "Not signed in. The Antigravity CLI (agy) is not installed."
        if await self.refresh():
            if not self.sign_in_unknown:
                return True, "Signed in through Antigravity"
        if self.sign_in_unknown:
            return False, "Couldn't check the Google sign-in: Antigravity didn't answer. Try again."
        return False, "Not signed in. Sign in to Antigravity with your Google account."

    def logout(self) -> str:
        """Stop using the sign-in here. Antigravity itself stays signed in."""
        _DISABLED.parent.mkdir(parents=True, exist_ok=True)
        _DISABLED.touch()
        self._status_generation += 1
        self.sign_in_unknown = False
        # Stops a CLI started ahead, and withholds the prompt from one
        # that is still starting for a message already sent.
        self._apply_status(False, "")
        return "Disconnected from Polyglot AI"

    # ── A CLI started ahead of the next prompt ──────────────────────

    def warm_up(self, model: str, tools: list[dict] | None = None) -> None:
        """Start a CLI now for the next prompt to ``model`` with ``tools``.

        Every reply otherwise begins with the CLI signing in and
        fetching settings from Google, some three seconds before the
        prompt is looked at. One started here has done that by the time
        the prompt comes. It waits in the same sandbox, with every tool
        action denied, and nothing is sent to the model meanwhile.

        This is also how the chat says which model it will use next.
        Until :meth:`release`, each reply from that model ends by
        starting the CLI for the one after it.

        Does nothing where it cannot: not signed in, not on Linux, no
        event loop. Never raises. At most one is kept; it is dropped
        after ``_WARM_FOR`` seconds, when the sign-in ends or changes,
        and when a different model or set of tools is asked for.
        """
        try:
            self._wanted = self._use(model, tools)
        except Exception:
            self._wanted = None
            logger.debug("Could not note what the chat will use next", exc_info=True)
            return
        self._start_ahead(model, tools)

    @staticmethod
    def _use(model: str, tools: list[dict] | None) -> tuple:
        """A model and a set of tools, as one thing to compare."""
        listed, _names = _exposed_tools(tools or [], prefix="")
        return _run_key("", model, listed)[1:]

    def _start_ahead(self, model: str, tools: list[dict] | None) -> None:
        """Start the CLI for the next prompt, in place of one waiting
        for anything else. Never raises."""
        try:
            if not sys.platform.startswith("linux") or not self.is_authenticated:
                return
            if _DISABLED.exists() or not self._named:
                # Unnamed: nobody could tell if the account changed
                # while one waited. Each reply starts its own instead.
                return
            cli = _find_cli()
            if not cli:
                return
            loop = asyncio.get_running_loop()
            listed, _names = _exposed_tools(tools or [], prefix="")
            key = _run_key(cli, model, listed)
            waiting = self._warm
            if (
                waiting is not None
                and waiting.usable
                and waiting.key == key
                and waiting.account == self._signed_in_as()
            ):
                return
            self._stop_waiting()
            run = _Run(cli, model, listed, self._signed_in_as())
            self._warm = run
            self._warm_timer = loop.call_later(_WARM_FOR, self._expire, run)
            run.when_started(self._forget_if_failed)
            # Ask Antigravity who is signed in while this one signs in:
            # what it was just marked with is only what was last heard.
            asking = loop.create_task(self._check_sign_in(), name="gemini-sign-in-check")
            self._vouching.add(asking)
            asking.add_done_callback(self._looked_at)
        except Exception:
            # Being ready early is a convenience. A reply never depends on it.
            logger.debug("Could not start Antigravity ahead of the next prompt", exc_info=True)

    def _looked_at(self, task: asyncio.Task) -> None:
        """A background task ended: look at how, so the loop does not
        report its failure as one nobody looked at."""
        self._vouching.discard(task)
        self._closing.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.debug("Google sign-in: a background step failed", exc_info=task.exception())

    def _forget_if_failed(self, run: _Run) -> None:
        """One that did not start has already taken itself down. Stop
        keeping it, and its timer, as if it were waiting."""
        if self._warm is run and not run.usable:
            self._stop_waiting()

    def _expire(self, run: _Run) -> None:
        if self._warm is run:
            logger.info("Google sign-in: the CLI started ahead was not used; stopping it")
            self._stop_waiting()

    def release(self) -> None:
        """The chat has moved to another provider: stop waiting for it.

        Stops the CLI started ahead, and no other is started until
        :meth:`warm_up` says this provider is in use again. A reply
        still being written when this is called finishes, and starts
        nothing.
        """
        self._wanted = None
        self._stop_waiting()

    def _stop_waiting(self) -> None:
        """Stop the CLI started ahead, if there is one.

        Usually called on the event loop. A sign-in check that blocks
        (``reload_tokens``) may be run on a worker thread, and then the
        stopping is handed to the loop the CLI belongs to.
        """
        run = self._warm
        if run is None:
            return
        try:
            here = asyncio.get_running_loop()
        except RuntimeError:
            here = None
        if here is run.loop:
            self._stop(run)
            return
        try:
            run.loop.call_soon_threadsafe(self._stop, run)
        except RuntimeError:
            # Its loop has closed: the sandbox ended with the app.
            self._warm = None
            self._warm_timer = None

    def _stop(self, run: _Run) -> None:
        """On the event loop: stop ``run`` and stop keeping it."""
        if self._warm is run:
            self._warm = None
            if self._warm_timer is not None:
                self._warm_timer.cancel()
                self._warm_timer = None
        closing = run.loop.create_task(run.close())
        self._closing.add(closing)
        closing.add_done_callback(self._looked_at)

    def _take_warm(self, cli: str, model: str, tools: list[dict] | None) -> _Run | None:
        """The CLI started ahead, if it was started for exactly this.

        Never one that signed in as another account, or under a sign-in
        that has since ended: that one is stopped here.
        """
        run = self._warm
        if run is None:
            return None
        ours = (
            self.is_authenticated
            and not _DISABLED.exists()
            and run.vouched
            and run.account == self._signed_in_as()
        )
        if not ours or not run.usable:
            self._stop_waiting()
            return None
        if run.key != _run_key(cli, model, tools):
            # One started for something else is left for what it was
            # started for: a side request must not cost the chat its CLI.
            return None
        self._warm = None
        if self._warm_timer is not None:
            self._warm_timer.cancel()
            self._warm_timer = None
        return run

    # ── Models ──────────────────────────────────────────────────────

    async def list_models(self) -> list[str]:
        """The models Antigravity offers this account, in its order."""
        if not self.is_authenticated:
            return []
        return await self._model_cache.get(self._fetch_models)

    async def _fetch_models(self) -> list[str]:
        generation = self._model_cache.generation
        models = await asyncio.to_thread(_list_models)
        if generation != self._model_cache.generation:
            # Even model display names must not leak out of a discarded fetch.
            return []
        for slug, name in models:
            # Name only. That this route passes on no tools or images is the
            # provider's limit (``model_catalog._PROVIDER_LIMITS``), not the
            # model's: the same id through an API key keeps both.
            model_catalog.learn(slug, name=name)
        self._listed = {slug for slug, _name in models}
        return [slug for slug, _name in models]

    def is_featured(self, model_id: str) -> bool | None:
        if self._model_cache.verified and model_id in self._listed:
            return True
        return None

    async def refresh_models(self) -> list[str]:
        await self.refresh()
        return await super().refresh_models()

    async def _probe_models(self) -> list[str]:
        models = self.visible_models(await self.list_models())
        # A real request against the plan's allowance: lightest first.
        light = [m for m in models if "flash" in m or "lite" in m or m.endswith("-low")]
        return light + [m for m in models if m not in light]

    # ── Chat ────────────────────────────────────────────────────────

    async def _ask(
        self,
        model: str,
        prompt: str,
        *,
        tools: list[dict] | None = None,
        names: dict[str, str] | None = None,
    ) -> AsyncGenerator[str | list | dict, None]:
        """Yield the reply's text as it arrives, then a ``usage`` dict.

        With ``tools`` (as an MCP server lists them, with their
        ``names``), the tools the model asks for are yielded too, as one
        list of tool calls in the chat's own format. The CLI has refused
        them by then, as it refuses every tool action, and is stopped:
        running them is the chat's job. They are yielded only once the
        run has ended without a fault. One that fails after the model
        asked (a tool the CLI ran by itself, say) gives none.

        Raises :class:`CliError` when Antigravity reports a failure or
        gives no answer, :class:`ToolRan` when it ran a tool, and
        ``ValueError`` when it isn't usable at all.
        """
        # First, while nothing has been started or taken that a failure
        # here would leave running (a name that cannot be encoded, say).
        message = {"event": "user", "message": {"content": prompt}}
        data = json.dumps(message, ensure_ascii=False).encode() + b"\n"

        cli = _find_cli()
        # Asked every time, a CLI waiting or not: the one waiting signed
        # in minutes ago, and only this says whether the same Google
        # account is still the one signed in. A change stops it.
        checked = bool(cli) and await self._check_sign_in()
        if cli and self.sign_in_unknown:
            checked = await self._check_sign_in()
            if self.sign_in_unknown:
                # Still nothing says whose account this would go to.
                raise CliError(_NOT_CHECKED)
        if not cli or not self.is_authenticated:
            raise ValueError(_NOT_SIGNED_IN)
        # Without an answer of its own (a newer check is still out),
        # nothing says the one waiting is this account's: start afresh.
        run = self._take_warm(cli, model, tools) if checked else None
        ahead = run is not None
        if run is None:
            if not sys.platform.startswith("linux"):
                raise CliError(
                    "Isolated Google account chat requires Linux. Use a Google API key here."
                )
            run = _Run(cli, model, tools, self._signed_in_as())

        said = False
        exit_deadline: float | None = None
        timing = _Timing(model, len(data), bool(tools))
        if ahead:
            timing.started_ahead = time.monotonic() - run.began
        names = names or {}
        asked: list[dict] = []
        interrupted_batch = False
        collect_until = 0.0
        spent: dict = {}
        async with contextlib.AsyncExitStack() as cleanup:
            # Logged however the run ends: where its time went.
            cleanup.callback(timing.report)
            # The CLI's events from its start, whenever that was. Leaving
            # here stops it.
            events = run.events(data, self._check_still_signed_in)
            async with contextlib.aclosing(events):
                while True:
                    try:
                        remaining = None
                        if exit_deadline is not None:
                            # One budget for the entire exit, including progress
                            # events and the final wait for the process.
                            remaining = exit_deadline - time.monotonic()
                            if remaining <= 0:
                                raise asyncio.TimeoutError
                        elif asked:
                            remaining = collect_until - time.monotonic()
                            if remaining <= 0:
                                break
                        event = await asyncio.wait_for(events.__anext__(), remaining)
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError:
                        # Only the short collection window may expire normally.
                        # After a result, timing out means the CLI failed to exit.
                        if asked and exit_deadline is None:
                            break
                        raise
                    timing.heard(event)
                    if event.get("type") == "exit":
                        # The CLI ended by itself (stopping it, as is done
                        # once the requests are read, gives no such event).
                        # A bad ending is a failed run whatever the model
                        # had asked for by then.
                        if asked and exit_deadline is None:
                            # Why, if it said: a used-up plan is not asked
                            # again, a lost connection is.
                            why = str(event.get("stderr") or "").strip()[:300]
                            raise ReplyCutOff(
                                "The connection dropped: Antigravity stopped while the model "
                                f"was asking for tools. None of them were run. {why}".strip()
                            )
                        if exit_deadline is None or event.get("returncode") != 0:
                            raise _failure(
                                event.get("stderr") or "",
                                "Antigravity ended without answering. Try `agy update`.",
                            )
                        break
                    kind = event.get("event")
                    body = event.get(kind) if isinstance(kind, str) else None
                    if not isinstance(body, dict):
                        continue
                    if kind == "init":
                        _check_started(event)
                    elif kind == "step_update":
                        step = body.get("step_type")
                        if step == "tool":
                            self._check_tool_step(body)
                            if exit_deadline is not None:
                                continue
                            call = _asked_for(body, names)
                            if call:
                                call["index"] = len(asked)
                                asked.append(call)
                                yield StreamChunk(activity="asking")
                                collect_until = time.monotonic() + _MORE_CALLS_WITHIN
                        elif asked:
                            if exit_deadline is not None:
                                continue  # nothing matters now but the exit
                            if step in ("error_message", "retry"):
                                # Never dispatch this batch, even if the CLI
                                # recovers. Keep reading for the actual failure
                                # reason within the normal collection window.
                                interrupted_batch = True
                            elif step == "agent_response":
                                # Only a new response ends the tool batch.
                                # Progress updates may separate parallel calls.
                                break
                        elif step == "agent_response":
                            _add_usage(spent, body)
                            if body.get("text_delta"):
                                said = said or bool(str(body["text_delta"]).strip())
                                yield str(body["text_delta"])
                    elif kind == "result":
                        if exit_deadline is None:
                            exit_deadline = time.monotonic() + _EXIT_TIMEOUT
                        status = str(body.get("status") or "")
                        if status != "SUCCESS":
                            # Checked before anything else: a run that
                            # ended in an error (a used-up allowance,
                            # say) passes no tool request on.
                            raise _failure(
                                str(body.get("error") or "").strip(),
                                f"Antigravity stopped ({status or 'no status'}).",
                            )
                        if asked:
                            # Polyglot handles the tools. Ignore the CLI's refusal
                            # or empty answer, but still verify its exit status.
                            continue
                        answer = str(body.get("response") or "")
                        if not said and answer.strip():
                            # A CLI that only gives the finished answer.
                            said = True
                            yield answer
                        if not said:
                            raise CliError("Antigravity finished without writing a reply.")
                        usage = _usage(body)
                        if usage:
                            yield usage
        if interrupted_batch:
            raise ReplyCutOff(
                "The connection dropped: Antigravity interrupted the tool request. "
                "No tools were sent to the chat."
            )
        if asked:
            yield asked
            yield _usage({"usage": spent}) or {}

    @staticmethod
    def _check_tool_step(step: dict) -> None:
        """Refuse to go on if a tool reports that it actually ran.

        This is found out after the fact: stopping here ends the run, it
        does not undo what the tool did. What keeps a tool from running
        is Antigravity honouring the deny rules it was started with.
        """
        if step.get("state") != "DONE":
            return
        info = step.get("tool_info")
        info = info if isinstance(info, dict) else {}
        if info.get("error"):
            return  # denied, as it should be
        name = str(step.get("tool_name") or info.get("name") or "a tool")
        logger.error("Antigravity ran %s although every tool action is denied", name)
        raise ToolRan(
            f"Antigravity ran {name} even though its tools are switched off for this chat. "
            "The reply was stopped, but whatever that tool did has been done. Please "
            "report this; until it is fixed, use Gemini with a Google API key."
        )

    async def _probe_chat(self, model: str) -> None:
        # Read to the end: a reply can start and still finish in an
        # error, and ``_ask`` only raises once the result says so.
        said = False
        replies = self._ask(model, PROBE_PROMPT)
        async with contextlib.aclosing(replies):
            async for piece in replies:
                said = said or (isinstance(piece, str) and bool(piece))
        if not said:
            raise CliError("Antigravity finished without writing a reply.")

    @guarded(whole_calls=True)
    async def stream_chat(
        self,
        messages: list[dict],
        model: str = ACCOUNT_DEFAULT,
        tools: list[dict] | None = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        system_prompt: str | None = None,
        **kwargs,
    ) -> AsyncGenerator[StreamChunk, None]:
        try:
            # Antigravity shows a listed tool to the model under its own name.
            listed, names = _exposed_tools(tools or [], prefix="")
            use = _run_key("", model, listed)[1:]
            if tools and self._wanted is not None and self._wanted[0] == use[0]:
                # The chat's own request, on the model it said it is
                # using: these are its tools now, whatever it had said.
                self._wanted = use
            prompt = _prompt(messages, system_prompt, listed, names)
            replies = self._ask(model, prompt, tools=listed, names=names)
            usage = None
            asked = False
            async with contextlib.aclosing(replies):
                async for piece in replies:
                    if isinstance(piece, dict):
                        usage = piece or None
                    elif isinstance(piece, list):
                        asked = True
                        yield StreamChunk(tool_calls=piece)
                    elif isinstance(piece, StreamChunk):
                        yield piece
                    else:
                        yield self._emit_text_delta(piece)
            if tools and self._wanted == use:
                # The chat is still using this model with these tools:
                # its next message, or the next step of this task, is
                # likely the same again. Started before the finish is
                # handed over, so the CLI is on its way while any tools
                # run. Not if the chat moved to another model, other
                # tools or another provider while this reply was being
                # written: then what it asked for since is left alone.
                self._start_ahead(model, tools)
            yield StreamChunk(finish_reason="tool_calls" if asked else "stop", usage=usage)
            self._emit_stream_done()
        except (ValueError, OSError, asyncio.TimeoutError, CliError, ReplyCutOff) as exc:
            failed = self._handle_stream_error(exc, model=model)
            if isinstance(exc, ToolRan):
                # Whatever it says, never one to ask again: that could
                # do what the tool did a second time.
                failed.error_kind = ErrorKind.UNKNOWN.value
            yield failed
