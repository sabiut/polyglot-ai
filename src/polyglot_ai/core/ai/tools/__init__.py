"""Tool registry for AI function calling.

Domain-specific implementations are in submodules:
  - file_tools: file_read, file_write, file_patch, file_delete,
                dir_create, dir_delete, file_search, list_directory
  - git_tools: git_status, git_diff, git_log, git_commit, git_show_file
  - shell_tools: shell_exec, web_search
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from polyglot_ai.core.ai.tools.definitions import (
    AUTO_APPROVE,
    REQUIRES_APPROVAL as REQUIRES_APPROVAL,
    TOOL_DEFINITIONS,
)
from polyglot_ai.constants import EVT_FILE_SAVED
from polyglot_ai.core.file_ops import FileOperations
from polyglot_ai.core.sandbox import SHELL_OPERATORS, Sandbox

logger = logging.getLogger(__name__)


#: Tools advertised to chat before a project is opened.
_STANDALONE_CHAT_NAMES = frozenset(
    {
        "web_search",
        "create_plan",
        # Docker
        "docker_list_containers",
        "docker_container_logs",
        "docker_inspect",
        "docker_restart",
        "docker_stop",
        "docker_start",
        "docker_remove",
        "docker_list_images",
        # Kubernetes
        "k8s_current_context",
        "k8s_list_pods",
        "k8s_list_deployments",
        "k8s_list_services",
        "k8s_pod_logs",
        "k8s_describe",
        "k8s_delete_pod",
        "k8s_restart_deployment",
        "k8s_scale_deployment",
        "k8s_apply",
        # Database
        "db_list_connections",
        "db_get_schema",
        "db_query",
        "db_execute",
        "panel_read",
    }
)

#: The registry can also dispatch tools for dedicated features without
#: advertising extra access to a standalone chat.
_STANDALONE_TOOL_NAMES = _STANDALONE_CHAT_NAMES | frozenset(
    {
        "get_review_findings",
        "terminal_read",
        # Arduino — read panel state and run arduino-cli / mpremote.
        # Standalone-safe: the service uses subprocess directly, not
        # the sandbox / file-ops layer.
        "arduino_get_state",
        "arduino_list_boards",
        "arduino_list_starters",
        "arduino_compile",
        "arduino_upload",
        "arduino_load_starter",
        "arduino_create_blank",
    }
)


def parse_arguments(arguments: str) -> dict | None:
    """A tool call's JSON arguments as a dict, or ``None`` if they aren't one.

    For the approval check. ``None`` makes the registry decide on the
    tool's name alone, which is the cautious answer for anything that
    needs its arguments to be judged safe.
    """
    try:
        args = json.loads(arguments) if arguments else None
    except (json.JSONDecodeError, TypeError):
        return None
    return args if isinstance(args, dict) else None


#: Tools whose missing profile/region come from the AWS panel's selection.
_AWS_CONTEXT_TOOLS = frozenset({"aws_cli", "aws_logs_tail"})


def _several_calls_problem(tool_name: str, arguments: str) -> str | None:
    """Why ``{…}{…}`` arguments can't run as one call of this tool, or ``None``.

    Some models send several calls' arguments run together. That is fine
    for a tool that never asks, but an approval card shows one call: it
    could not read these and showed an empty command. Nor can the AWS
    panel's profile and region be pinned into them.
    """
    if tool_name in AUTO_APPROVE and tool_name not in _AWS_CONTEXT_TOOLS:
        return None
    if not ToolRegistry._split_concat_json(arguments or ""):
        return None
    return (
        f"{tool_name} was sent several JSON objects in one call, so nothing was run. "
        "Make a separate call for each one."
    )


def prepare_arguments(tool_name: str, arguments: str) -> str:
    """Pin context-dependent defaults into a tool call's arguments.

    Raises ``ValueError``, with a message for the model, when the call
    can't be shown for approval as what would run.

    Callers run this once, before asking for approval, and use the
    result for both the approval card and :meth:`execute`. The AWS
    tools default to the profile and region selected in the AWS
    panel; resolving that at execution time instead would let the
    selection change while a card is waiting, so the command that
    ran would not be the one that was approved.
    """
    if tool_name == "panel_read":
        from .panel_tools import parse_panel_arguments, resolve_panel

        args = parse_panel_arguments(arguments)
        # Keep unknown names for the tool's help message. If no sidebar
        # is open, pin that too so a later switch cannot reveal data.
        return json.dumps({"panel": resolve_panel(args) or args.get("panel", "")})
    problem = _several_calls_problem(tool_name, arguments)
    if problem:
        raise ValueError(problem)
    if tool_name not in _AWS_CONTEXT_TOOLS:
        return arguments
    try:
        args = json.loads(arguments) if arguments else {}
    except (json.JSONDecodeError, TypeError):
        return arguments
    if not isinstance(args, dict):
        return arguments
    from polyglot_ai.core.ai.tools.aws_tools import with_panel_context

    pinned = with_panel_context(args)
    return arguments if pinned is args else json.dumps(pinned)


async def _finish_despite_cancel(awaitable):
    """Await ``awaitable`` to the end even if this task is cancelled.

    Returns ``(result, cancelled)``. For short pieces of work that must
    not be left half-reported: the caller finishes its bookkeeping and
    then raises ``CancelledError`` itself.
    """
    task = asyncio.ensure_future(awaitable)
    cancelled = False
    while True:
        try:
            return await asyncio.shield(task), cancelled
        except asyncio.CancelledError:
            if task.done():
                # The work itself was cancelled, not just the wait.
                raise
            cancelled = True


class _UserSaves:
    """Files the user saved in the app while a command was running.

    The editor (and the Changes tab's apply and rollback) announce each
    save on the event bus. Remembering what was on disk at that moment
    is what lets the comparison afterwards tell the user's edit from
    the command's.
    """

    def __init__(self, root, event_bus) -> None:
        self.saved: dict[str, bytes | None] = {}
        self._root = root
        self._bus = event_bus
        if event_bus is not None:
            event_bus.subscribe(EVT_FILE_SAVED, self._on_saved)

    def _on_saved(self, path: str = "", **_kwargs) -> None:
        from pathlib import Path

        from .project_snapshot import MAX_FILE_BYTES

        try:
            target = Path(path)
            rel = target.resolve().relative_to(Path(self._root).resolve()).as_posix()
        except (OSError, ValueError):
            return
        try:
            content = target.read_bytes() if target.stat().st_size <= MAX_FILE_BYTES else None
        except OSError:
            content = None
        self.saved[rel] = content

    def close(self) -> None:
        if self._bus is not None:
            self._bus.unsubscribe(EVT_FILE_SAVED, self._on_saved)
            self._bus = None


class ToolRegistry:
    """Manages tool execution with sandboxing.

    sandbox and file_ops are optional — when not provided, only standalone
    tools (docker, k8s, database, web_search, create_plan) can execute.
    """

    def __init__(
        self, sandbox: Sandbox | None = None, file_ops: FileOperations | None = None
    ) -> None:
        self._sandbox = sandbox
        self._file_ops = file_ops.bound() if isinstance(file_ops, FileOperations) else file_ops
        self._mcp_client = None
        # Bootstrap mode — a time-boxed window during which shell_exec
        # is auto-approved so the user doesn't have to click through
        # every `npm install`, `pip install`, `go mod tidy`, etc. when
        # scaffolding a greenfield project. See ``enable_bootstrap_mode``
        # for the contract. Stored as a monotonic deadline (seconds) so
        # clock changes can't extend or shrink it.
        self._bootstrap_deadline: float = 0.0
        # Agent mode — the user has asked the AI to work through tasks
        # on its own. Project file edits and verification commands
        # (tests, linters, builds) run without an approval card; see
        # ``agent_policy`` for the exact rule.
        self._agent_mode = False
        # Called as ``listener(rel_path, before, after, root, command)``
        # after each Agent-mode file edit, with the file's bytes and
        # the project it belongs to. ``before`` is None for a new file;
        # ``after`` is None when a command changed a file too large to
        # keep a copy of; ``command`` is the shell command that made
        # the change, or None for a file tool. The UI lists these in
        # the Changes tab so they can be reviewed and rolled back.
        self._agent_edit_listener = None

    @property
    def project_root(self):
        return self._sandbox.project_root if self._sandbox is not None else None

    def get_tool_definitions(self) -> list[dict]:
        if self._sandbox is not None or self._file_ops is not None:
            return TOOL_DEFINITIONS
        return [
            tool for tool in TOOL_DEFINITIONS if tool["function"]["name"] in _STANDALONE_CHAT_NAMES
        ]

    def set_agent_mode(self, enabled: bool) -> None:
        """Turn Agent mode on or off for this registry."""
        enabled = bool(enabled)
        if enabled != self._agent_mode:
            logger.info("Agent mode %s", "enabled" if enabled else "disabled")
        self._agent_mode = enabled

    def is_agent_mode(self) -> bool:
        return self._agent_mode

    def set_agent_edit_listener(self, listener) -> None:
        """Be told about every file the AI edits while Agent mode is on."""
        self._agent_edit_listener = listener

    async def _read_project_file(self, path: str) -> tuple[str, bytes | None] | None:
        """``(project-relative path, content)`` for an AI-supplied path.

        Content is the file's exact bytes, so a rollback can restore
        line endings and encoding as they were; None when the file
        doesn't exist. Returns None when the path can't be judged
        (outside the project, unreadable), in which case the edit
        simply isn't recorded.
        """
        if self._file_ops is None or not path:
            return None
        try:
            resolved, rel = self._file_ops.project_path(path)
        except (PermissionError, ValueError):
            return None

        def _read() -> bytes | None:
            return resolved.read_bytes() if resolved.is_file() else None

        try:
            return rel, await asyncio.to_thread(_read)
        except OSError:
            return None

    async def _run_file_edit(self, tool_name: str, args: dict, run) -> str:
        """Run a file edit and, in Agent mode, report what it changed."""
        listener = self._agent_edit_listener if self._agent_mode else None
        if listener is None:
            return await run()
        before = await self._read_project_file(str(args.get("path") or ""))
        # Stop can arrive while the write is in a worker thread, which
        # finishes regardless. Let it land so the edit is recorded
        # before the stop takes effect, instead of leaving an edit on
        # disk that nothing lists.
        result, stopped = await _finish_despite_cancel(run())
        if before is not None and not (isinstance(result, str) and result.startswith("Error")):
            rel, old_content = before
            after = await self._read_project_file(rel)
            if after is not None and after[1] is not None and after[1] != old_content:
                self._report_agent_edit(listener, rel, old_content, after[1])
        if stopped:
            raise asyncio.CancelledError()
        return result

    def _report_agent_edit(self, listener, rel, before, after, command=None) -> None:
        root = self._sandbox.project_root if self._sandbox is not None else None
        try:
            listener(rel, before, after, root, command)
        except Exception:
            logger.exception("agent edit listener failed for %s", rel)

    async def _run_agent_command(self, args: dict, run) -> str:
        """Run a shell command and, if Agent mode let it through
        without a card, report the files it rewrote.

        Formatters and fixing linters edit source directly, not through
        the file tools, so without this their changes would never reach
        the Changes tab. A command the user approved on its card is not
        tracked: they saw it.

        Two things keep the report honest. Files the user saves in the
        app while the command runs are theirs, not the command's, and
        are told apart (see ``project_snapshot.without_user_saves``).
        And a command that is stopped has still changed whatever it got
        to, so the comparison runs on that path too.
        """
        listener = self._agent_edit_listener if self._agent_mode else None
        if (
            listener is None
            or self._sandbox is None
            or not self._is_agent_approved("shell_exec", args)
        ):
            return await run()

        from . import project_snapshot

        root = self._sandbox.project_root
        command = str(args.get("command") or "")
        try:
            before = await asyncio.to_thread(project_snapshot.take, root)
        except Exception:
            logger.exception("could not snapshot the project before an agent command")
            return await run()

        saves = _UserSaves(root, getattr(self._file_ops, "event_bus", None))
        stopped = False
        result = ""
        try:
            try:
                result = await run()
            except asyncio.CancelledError:
                stopped = True
            finally:
                saves.close()
            try:
                edits, cancelled = await _finish_despite_cancel(
                    asyncio.to_thread(project_snapshot.changed_since, root, before)
                )
                stopped = stopped or cancelled
            except Exception:
                logger.exception("could not compare the project after an agent command")
                edits = []
            for edit in project_snapshot.without_user_saves(edits, saves.saved):
                self._report_agent_edit(listener, edit.path, edit.before, edit.after, command)
        finally:
            saves.close()
        if stopped:
            raise asyncio.CancelledError()
        return result

    def _is_agent_approved(self, tool_name: str, args: dict | None) -> bool:
        if not self._agent_mode:
            return False
        from .agent_policy import is_agent_approved

        return is_agent_approved(tool_name, args)

    def needs_approval(self, tool_name: str, args: dict | None = None) -> bool:
        """Check if a tool requires user approval.

        Fail-safe: any tool NOT in AUTO_APPROVE requires approval,
        including unknown tools and MCP tools.

        When bootstrap mode is active, ``shell_exec`` is auto-approved
        only for safelisted command prefixes (package installs and
        project scaffolding). Destructive commands still require
        explicit approval.

        In Agent mode, project file edits and verification commands
        run without asking; deletes, commits and everything else that
        changes state outside the project's files still ask.
        """
        if self._is_bootstrap_approved(tool_name, args):
            return False
        if self._is_agent_approved(tool_name, args):
            return False
        if self._is_aws_read_only(tool_name, args):
            return False
        if self._is_open_panel_read(tool_name, args):
            return False
        return tool_name not in AUTO_APPROVE

    def is_auto_approved(self, tool_name: str, args: dict | None = None) -> bool:
        """Check if a tool can run without user approval.

        Mirrors :meth:`needs_approval` so they can't disagree — the
        bootstrap-mode and Agent-mode overrides apply here too.
        """
        if self._is_bootstrap_approved(tool_name, args):
            return True
        if self._is_agent_approved(tool_name, args):
            return True
        if self._is_aws_read_only(tool_name, args):
            return True
        if self._is_open_panel_read(tool_name, args):
            return True
        return tool_name in AUTO_APPROVE

    @staticmethod
    def _is_open_panel_read(tool_name: str, args: dict | None) -> bool:
        """``panel_read`` looks at what is already on the user's screen
        and runs without a prompt, except for a panel that shows the
        user's own data (the Database panel's query results), which
        asks first as ``db_query`` does."""
        if (
            tool_name != "panel_read"
            or not isinstance(args, dict)
            or set(args) != {"panel"}
            or not isinstance(args["panel"], str)
        ):
            return False
        from .panel_tools import ASKS_FIRST, resolve_panel

        return resolve_panel(args) not in ASKS_FIRST

    @staticmethod
    def _is_aws_read_only(tool_name: str, args: dict | None) -> bool:
        """``aws_cli`` is approval-gated as a tool, but describe/list/get
        style calls only read state and run without a prompt. The
        classifier is conservative: unknown verbs count as mutations."""
        if tool_name != "aws_cli":
            return False
        from .aws_tools import is_read_only

        return is_read_only(args)

    def _is_bootstrap_approved(self, tool_name: str, args: dict | None = None) -> bool:
        """Return True if bootstrap mode approves this specific invocation.

        Approval is granted only when the parsed argv matches an entry
        in ``_BOOTSTRAP_SAFE_ARGVS``. Prefix matching on the raw string
        is intentionally avoided because it would let a flag like
        ``npm install --script-shell=/bin/bash`` slip through — the
        flag changes how post-install scripts are executed and turns
        a "safe" install into arbitrary code execution.
        """
        if tool_name != "shell_exec" or not self.is_bootstrap_active():
            return False
        if args is None:
            return False
        cmd = (args.get("command") or "").strip()
        if not cmd:
            return False
        # The sandbox refuses these when the command runs. The approval
        # rule must not lean on that: anything beyond one plain command
        # is not the install the safelist describes.
        if any(op in cmd for op in (*SHELL_OPERATORS, "&", "\n", "\r")):
            return False

        import shlex

        try:
            argv = shlex.split(cmd)
        except ValueError:
            return False
        if not argv:
            return False

        from pathlib import Path as _Path

        base = _Path(argv[0]).name
        rule = self._BOOTSTRAP_SAFE_ARGVS.get(base)
        if rule is None:
            return False

        required_subcmds, banned_flag_substrings = rule
        if required_subcmds:
            if len(argv) < 2 or argv[1] not in required_subcmds:
                return False

        # Reject any flag whose name (the part before ``=``) contains a
        # banned substring. Catches both ``--foo`` and ``--foo=bar``
        # forms without needing per-tool flag whitelists.
        for token in argv[1:]:
            if not token.startswith("-"):
                continue
            head = token.split("=", 1)[0]
            if any(b in head for b in banned_flag_substrings):
                return False

        return True

    # ── Bootstrap mode ──────────────────────────────────────────────
    #
    # A short, time-boxed relaxation of shell_exec approval so
    # greenfield scaffolding (``npm install``, ``pip install -r``,
    # ``go mod tidy``, ``cargo new``, …) doesn't require the user to
    # click through dozens of dialogs. Only shell_exec is affected —
    # every other tool in REQUIRES_APPROVAL still prompts. The mode
    # auto-expires via a monotonic deadline and can be disabled
    # explicitly.

    # Default window. Chosen to be long enough for a Next.js + Prisma
    # + Tailwind install to finish on a slow connection but short
    # enough that an idle toggle doesn't linger dangerously.
    BOOTSTRAP_DEFAULT_SECONDS = 15 * 60

    # argv-level safelist for bootstrap mode. Each entry maps the
    # parsed ``argv[0]`` (basename) to ``(allowed subcommands,
    # banned flag substrings)``. An empty subcommand set means the
    # base command takes no subcommand (e.g. ``mkdir``). Banned flag
    # substrings are checked against the part of any flag before
    # ``=`` so both ``--foo`` and ``--foo=value`` forms are caught.
    #
    # Deliberately excluded — these are code-execution primitives:
    #   - npx, yarn dlx, pnpm dlx
    #   - cargo run, cargo script
    #   - bare ``yarn`` / ``pnpm`` (would match yarn run, pnpm exec)
    #   - ``pip install -e`` from arbitrary paths runs setup.py code,
    #     but we accept the existing risk: the sandbox already
    #     contains it inside the project root.
    _BOOTSTRAP_SAFE_ARGVS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
        # npm: --script-shell, --ignore-scripts=false, --foreground-scripts
        # all influence how lifecycle scripts run; the safe shape is to
        # use defaults only.
        "npm": (
            frozenset({"install", "i", "ci"}),
            frozenset({"--script-shell", "--foreground-scripts", "--ignore-scripts"}),
        ),
        "yarn": (
            frozenset({"install", "add"}),
            frozenset({"--script-shell"}),
        ),
        "pnpm": (
            frozenset({"install", "i", "add"}),
            frozenset({"--script-shell", "--shell-emulator"}),
        ),
        "pip": (
            frozenset({"install"}),
            # ``--prefix`` / ``--target`` / ``--root`` could redirect
            # writes outside the project; ``--index-url`` / ``--extra-index-url``
            # let the model swap in an attacker-controlled registry.
            frozenset({"--prefix", "--target", "--root", "--index-url", "--extra-index-url"}),
        ),
        "pip3": (
            frozenset({"install"}),
            frozenset({"--prefix", "--target", "--root", "--index-url", "--extra-index-url"}),
        ),
        "go": (
            frozenset({"mod"}),
            frozenset(),
        ),
        "cargo": (
            frozenset({"build", "new", "init", "fetch", "add"}),
            frozenset(),
        ),
        "bundle": (frozenset({"install"}), frozenset()),
        "composer": (frozenset({"install"}), frozenset()),
        "mkdir": (frozenset(), frozenset()),
        "touch": (frozenset(), frozenset()),
    }

    def enable_bootstrap_mode(self, duration_seconds: int | None = None) -> float:
        """Relax ``shell_exec`` approval for up to ``duration_seconds``.

        Returns the monotonic deadline. Pass ``None`` for the default
        (15 minutes). Re-calling while active REPLACES the deadline —
        it does not stack — so a user click always extends to exactly
        the requested window.
        """
        seconds = (
            duration_seconds if duration_seconds is not None else self.BOOTSTRAP_DEFAULT_SECONDS
        )
        if seconds <= 0:
            self._bootstrap_deadline = 0.0
            return 0.0
        self._bootstrap_deadline = time.monotonic() + float(seconds)
        logger.info("Bootstrap mode enabled for %ds", seconds)
        return self._bootstrap_deadline

    def disable_bootstrap_mode(self) -> None:
        """Immediately end bootstrap mode regardless of remaining time."""
        if self._bootstrap_deadline:
            logger.info("Bootstrap mode disabled")
        self._bootstrap_deadline = 0.0

    def is_bootstrap_active(self) -> bool:
        """Return True if bootstrap mode is still within its window."""
        return self._bootstrap_deadline > time.monotonic()

    def bootstrap_seconds_remaining(self) -> int:
        """Return seconds left on the bootstrap window, 0 if inactive."""
        remaining = self._bootstrap_deadline - time.monotonic()
        return int(remaining) if remaining > 0 else 0

    def set_mcp_client(self, mcp_client) -> None:
        """Set MCP client for delegating mcp_* tool calls."""
        self._mcp_client = mcp_client

    # Max argument payload size (bytes) — reject oversized AI-generated args
    _MAX_ARGS_SIZE = 100_000

    async def execute(self, tool_name: str, arguments: str) -> str:
        """Execute a tool and return the result as a string.

        Every result passes through secret redaction before it can reach
        the model. Individual tools used to opt in (file_read, shell did;
        git_show_file, git_diff, aws_cli and others didn't), so one
        forgotten call site leaked credentials to the provider.
        """
        from polyglot_ai.core.ai.tool_results import like
        from polyglot_ai.core.security import redact_secrets_in_content

        result = await self._execute_unredacted(tool_name, arguments)
        if not isinstance(result, str):
            return result
        # Redaction returns plain text. Whether the call worked, or was blocked
        # before it ran, still has to reach the agent and the review loop.
        return like(redact_secrets_in_content(result), result)

    async def _execute_unredacted(self, tool_name: str, arguments: str) -> str:
        # Reject oversized payloads
        if arguments and len(arguments) > self._MAX_ARGS_SIZE:
            return f"Error: Arguments too large ({len(arguments)} bytes, max {self._MAX_ARGS_SIZE})"

        if tool_name == "panel_read":
            from .panel_tools import parse_panel_arguments

            try:
                args = parse_panel_arguments(arguments)
            except ValueError as exc:
                return f"Error: {exc}"
            return await self._execute_single(tool_name, args)

        try:
            args = json.loads(arguments) if arguments else {}
        except json.JSONDecodeError:
            # Checked here too, for callers that skip prepare_arguments.
            problem = _several_calls_problem(tool_name, arguments)
            if problem:
                return f"Error: {problem}"
            parsed = self._split_concat_json(arguments)
            if parsed:
                results = []
                for single_args in parsed:
                    results.append(await self._execute_single(tool_name, single_args))
                return "\n---\n".join(results)
            return f"Error: Invalid JSON arguments: {arguments}"

        # Validate args is a dict (not list, string, etc.)
        if not isinstance(args, dict):
            return f"Error: Expected JSON object, got {type(args).__name__}"

        return await self._execute_single(tool_name, args)

    async def _execute_single(self, tool_name: str, args: dict) -> str:
        """Execute a single tool invocation with parsed arguments."""
        # Guard: when running in standalone mode (no sandbox/file_ops),
        # reject file/shell/git tool calls instead of hitting an
        # AttributeError inside the per-tool branches below.
        if self._sandbox is None and self._file_ops is None:
            is_mcp = tool_name.startswith("mcp_") and self._mcp_client is not None
            if not is_mcp and tool_name not in _STANDALONE_TOOL_NAMES:
                return (
                    f"Error: tool '{tool_name}' requires an open project. "
                    "Open a folder from the File menu first."
                )

        try:
            # File tools
            if tool_name == "file_read":
                from .file_tools import file_read

                return await file_read(self._file_ops, args)
            elif tool_name == "file_write":
                from .file_tools import file_write

                return await self._run_file_edit(
                    tool_name, args, lambda: file_write(self._sandbox, self._file_ops, args)
                )
            elif tool_name == "file_patch":
                from .file_tools import file_patch

                return await self._run_file_edit(
                    tool_name, args, lambda: file_patch(self._sandbox, self._file_ops, args)
                )
            elif tool_name == "file_delete":
                from .file_tools import file_delete

                return await file_delete(self._file_ops, args)
            elif tool_name == "dir_create":
                from .file_tools import dir_create

                return await dir_create(self._file_ops, args)
            elif tool_name == "dir_delete":
                from .file_tools import dir_delete

                return await dir_delete(self._file_ops, args)
            elif tool_name == "file_search":
                from .file_tools import file_search

                return await file_search(self._file_ops, args)
            elif tool_name == "list_directory":
                from .file_tools import list_directory

                return await list_directory(self._file_ops, args)

            # Shell tools
            elif tool_name == "shell_exec":
                from .shell_tools import shell_exec

                return await self._run_agent_command(args, lambda: shell_exec(self._sandbox, args))
            elif tool_name == "web_search":
                from .shell_tools import web_search

                return await web_search(args)

            # Git tools
            elif tool_name == "git_status":
                from .git_tools import git_status

                return await git_status(self._sandbox, args)
            elif tool_name == "git_diff":
                from .git_tools import git_diff

                return await git_diff(self._sandbox, args)
            elif tool_name == "git_log":
                from .git_tools import git_log

                return await git_log(self._sandbox, args)
            elif tool_name == "git_commit":
                from .git_tools import git_commit

                return await git_commit(self._sandbox, args)
            elif tool_name == "git_show_file":
                from .git_tools import git_show_file

                return await git_show_file(self._sandbox, args)

            # Plan tool
            elif tool_name == "create_plan":
                return json.dumps(args)

            # Docker tools
            elif tool_name == "docker_list_containers":
                from .docker_tools import docker_list_containers

                return await docker_list_containers(args)
            elif tool_name == "docker_list_images":
                from .docker_tools import docker_list_images

                return await docker_list_images(args)
            elif tool_name == "docker_container_logs":
                from .docker_tools import docker_container_logs

                return await docker_container_logs(args)
            elif tool_name == "docker_inspect":
                from .docker_tools import docker_inspect

                return await docker_inspect(args)
            elif tool_name == "docker_restart":
                from .docker_tools import docker_restart

                return await docker_restart(args)
            elif tool_name == "docker_stop":
                from .docker_tools import docker_stop

                return await docker_stop(args)
            elif tool_name == "docker_start":
                from .docker_tools import docker_start

                return await docker_start(args)
            elif tool_name == "docker_remove":
                from .docker_tools import docker_remove

                return await docker_remove(args)

            # Kubernetes tools
            elif tool_name == "k8s_current_context":
                from .k8s_tools import k8s_current_context

                return await k8s_current_context(args)
            elif tool_name == "k8s_list_pods":
                from .k8s_tools import k8s_list_pods

                return await k8s_list_pods(args)
            elif tool_name == "k8s_list_deployments":
                from .k8s_tools import k8s_list_deployments

                return await k8s_list_deployments(args)
            elif tool_name == "k8s_list_services":
                from .k8s_tools import k8s_list_services

                return await k8s_list_services(args)
            elif tool_name == "k8s_pod_logs":
                from .k8s_tools import k8s_pod_logs

                return await k8s_pod_logs(args)
            elif tool_name == "k8s_describe":
                from .k8s_tools import k8s_describe

                return await k8s_describe(args)
            elif tool_name == "k8s_delete_pod":
                from .k8s_tools import k8s_delete_pod

                return await k8s_delete_pod(args)
            elif tool_name == "aws_cli":
                from .aws_tools import aws_cli_tool

                return await aws_cli_tool(args)
            elif tool_name == "aws_logs_tail":
                from .aws_tools import aws_logs_tail

                return await aws_logs_tail(args)
            elif tool_name == "k8s_restart_deployment":
                from .k8s_tools import k8s_restart_deployment

                return await k8s_restart_deployment(args)
            elif tool_name == "k8s_scale_deployment":
                from .k8s_tools import k8s_scale_deployment

                return await k8s_scale_deployment(args)
            elif tool_name == "k8s_apply":
                from .k8s_tools import k8s_apply

                root = self._sandbox.project_root if self._sandbox else None
                return await k8s_apply(args, project_root=root)

            # Database tools
            elif tool_name == "db_list_connections":
                from .db_tools import db_list_connections

                return await db_list_connections(args)
            elif tool_name == "db_get_schema":
                from .db_tools import db_get_schema

                return await db_get_schema(args)
            elif tool_name == "db_query":
                from .db_tools import db_query, is_readonly_query

                # Reject non-read-only SQL at execution time
                sql = args.get("sql", "") or args.get("query", "")
                if sql and not is_readonly_query(sql):
                    return (
                        "Error: Only read-only queries are allowed via db_query. "
                        "Use db_execute for write statements (INSERT/UPDATE/DELETE/DDL)."
                    )
                return await db_query(args)
            elif tool_name == "db_execute":
                from .db_tools import db_execute

                return await db_execute(args)

            # Panel state tools
            elif tool_name == "get_review_findings":
                from .panel_tools import get_review_findings

                return await get_review_findings(args)
            elif tool_name == "terminal_read":
                from .panel_tools import terminal_read

                return await terminal_read(args)
            elif tool_name == "panel_read":
                from .panel_tools import panel_read

                return await panel_read(args)

            # Arduino panel tools
            elif tool_name == "arduino_get_state":
                from .arduino_tools import arduino_get_state

                return await arduino_get_state(args)
            elif tool_name == "arduino_list_boards":
                from .arduino_tools import arduino_list_boards

                return await arduino_list_boards(args)
            elif tool_name == "arduino_compile":
                from .arduino_tools import arduino_compile

                return await arduino_compile(args)
            elif tool_name == "arduino_upload":
                from .arduino_tools import arduino_upload

                return await arduino_upload(args)
            elif tool_name == "arduino_list_starters":
                from .arduino_tools import arduino_list_starters

                return await arduino_list_starters(args)
            elif tool_name == "arduino_load_starter":
                from .arduino_tools import arduino_load_starter

                return await arduino_load_starter(args)
            elif tool_name == "arduino_create_blank":
                from .arduino_tools import arduino_create_blank

                return await arduino_create_blank(args)

            # MCP tools
            elif self._mcp_client and tool_name.startswith("mcp_"):
                return await self._execute_mcp_tool(tool_name, args)
            elif self._mcp_client and tool_name in self._mcp_client.available_tools:
                return await self._execute_mcp_tool(tool_name, args)
            else:
                return f"Error: Unknown tool '{tool_name}'"
        except Exception as e:
            logger.exception("Tool execution error: %s", tool_name)
            return f"Error: {e}"

    @staticmethod
    def _split_concat_json(raw: str) -> list[dict] | None:
        """Split concatenated JSON objects like '{"a":1}{"b":2}' into a list.

        Returns None if the string can't be parsed this way.
        """
        results: list[dict] = []
        decoder = json.JSONDecoder()
        idx = 0
        raw = raw.strip()
        while idx < len(raw):
            # Skip whitespace between objects
            while idx < len(raw) and raw[idx] in " \t\n\r":
                idx += 1
            if idx >= len(raw):
                break
            try:
                obj, end = decoder.raw_decode(raw, idx)
                if isinstance(obj, dict):
                    results.append(obj)
                idx = end
            except json.JSONDecodeError:
                return None
        return results if len(results) > 1 else None

    # Max MCP tool output size — truncate to prevent prompt blowout
    # from unexpectedly large external tool responses.
    _MAX_MCP_OUTPUT = 50_000

    async def _execute_mcp_tool(self, tool_name: str, args: dict) -> str:
        """Execute a tool via MCP client.

        Output is truncated to ``_MAX_MCP_OUTPUT`` characters and error
        messages are sanitised to avoid leaking connection strings or
        credentials from external services.
        """
        try:
            result = await self._mcp_client.call_tool(tool_name, args)
            output = str(result) if result else "Tool returned no output."
            if len(output) > self._MAX_MCP_OUTPUT:
                output = (
                    output[: self._MAX_MCP_OUTPUT] + f"\n... (truncated, {len(output)} chars total)"
                )
            return output
        except Exception as e:
            # Sanitise: MCP errors can contain connection URIs, tokens,
            # or internal paths from the remote service.
            msg = str(e)
            if len(msg) > 200:
                msg = msg[:200] + "..."
            return f"MCP tool error: {msg}"
