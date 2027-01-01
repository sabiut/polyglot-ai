"""Security sandbox — path confinement and command validation."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import signal
from collections.abc import Callable
from pathlib import Path

from polyglot_ai.constants import (
    ALLOWED_COMMANDS,
    BLOCKED_PATTERNS,
    COMMAND_TIMEOUT,
    DANGEROUS_COMMANDS,
)
from polyglot_ai.core.ai.tool_results import ToolFailure

logger = logging.getLogger(__name__)

# Each command starts in its own process group (POSIX), so that stopping
# it also stops whatever it started. ``make`` and ``npm run`` hand the
# real work to child processes; killing only the one we spawned left
# those running after Stop or a timeout, still writing to the project.
_OWN_GROUP: dict = {"start_new_session": True} if os.name == "posix" else {}


#: Shell syntax refused in every command, approved or not. Commands run
#: without a shell, so these would only ever be passed on as plain words.
SHELL_OPERATORS = (";", "&&", "||", "`", "$(", "${", "|", ">>", ">", "<")


OUTPUT_TRUNCATED = "... (output truncated)"


def _interpreter(name: str) -> str:
    """The interpreter a program name stands for: python3.11, python.exe, nodejs."""
    name = name.lower()
    for suffix in (".exe", ".cmd", ".bat"):
        name = name.removesuffix(suffix)
    if re.fullmatch(r"(?:python|pypy)[\d.]*|py", name):
        return "python"
    return "node" if name == "nodejs" else name


class ProcessedOutput(str):
    """Bounded text with non-text verification facts from the complete stream."""


def _bounded_output(stdout: bytes, root=None, argv=()) -> str:
    """Keep startup diagnostics and final runner summaries within the same budget."""
    text = stdout.decode("utf-8", errors="replace") if stdout else ""
    if len(text) <= 10_000:
        return text
    from polyglot_ai.core.review.loop_verification import runner_results
    from polyglot_ai.core.security import redact_command_output

    facts = runner_results(text, root)
    aws_argv = next(
        (
            argv[i + 1 :]
            for i, arg in enumerate(argv)
            if str(arg).lower().replace("\\", "/").rsplit("/", 1)[-1] in ("aws", "aws.exe")
        ),
        None,
    )
    safe = redact_command_output(text, aws_argv)
    result = ProcessedOutput(_excerpt(safe))
    result.runner_results = facts
    return result


def _excerpt(text):
    if len(text) <= 10_000:
        return text
    # Do not turn a partial line into a runner result (e.g. 110 passed -> 10 passed).
    head = text[:4000]
    head = head.rpartition("\n")[0] if "\n" in head else head + "..."
    remaining = 10_000 - len(head) - len(OUTPUT_TRUNCATED) - 2
    tail = text[-remaining:]
    if text[-remaining - 1] != "\n":
        # Never expose a suffix without the context of its line (a key name,
        # for example). Fall back to the original prefix for single-line logs.
        tail = tail.partition("\n")[2]
        if not tail:
            return text[: 10_000 - len(OUTPUT_TRUNCATED) - 1] + "\n" + OUTPUT_TRUNCATED
    return f"{head}\n{OUTPUT_TRUNCATED}\n{tail}"


class CommandStartError(ToolFailure):
    """The runner could not start the process. Child output cannot produce this type."""


class SandboxBlocked(ToolFailure):
    """A policy refusal from the execution boundary. Child output is always plain text."""


def env_command(
    parts: list[str],
    *,
    reject_assignment: Callable[[str], bool] | None = None,
    on_environment: Callable[[str | None, str | None], None] | None = None,
    on_directory: Callable[[str], None] | None = None,
) -> list[str] | None:
    """Unwrap env without executing it. Unknown syntax cannot establish a check.

    Verification supplies a predicate for variables that steer test coverage.
    Directory overrides cannot be credited to the caller's working directory.
    The optional observer receives assignments in order. A missing value
    unsets a name and a missing name clears the inherited environment.
    """
    at = 0
    while at < len(parts):
        wrapped = "=" not in parts[at] and Path(parts[at]).name == "env"
        if wrapped:
            if reject_assignment is not None and parts[at] not in (
                "env",
                "/bin/env",
                "/usr/bin/env",
            ):
                return None
            at += 1
            while at < len(parts) and parts[at].startswith("-"):
                option, sep, value = parts[at].partition("=")
                at += 1
                if option in ("-", "-i", "--ignore-environment") and not sep:
                    if on_environment:
                        on_environment(None, None)
                    if option == "-":
                        break
                    continue
                if option == "--" and not sep:
                    break
                if option not in ("-u", "--unset", "-C", "--chdir") or (
                    sep and option in ("-u", "-C")
                ):
                    return None
                if not sep:
                    if at == len(parts):
                        return None
                    value = parts[at]
                    at += 1
                if option in ("-C", "--chdir") and on_directory is not None:
                    on_directory(value)
                    continue
                if reject_assignment is not None and (
                    option in ("-C", "--chdir") or "=" in value or reject_assignment(value)
                ):
                    return None
                if on_environment and option in ("-u", "--unset"):
                    on_environment(value, None)
        elif reject_assignment is None:
            break
        while at < len(parts) and "=" in parts[at]:
            if reject_assignment is not None and reject_assignment(parts[at]):
                return None
            if on_environment:
                name, _, value = parts[at].partition("=")
                on_environment(name, value)
            at += 1
        if at == len(parts) or Path(parts[at]).name != "env":
            break
    return parts[at:]


class Sandbox:
    """Enforces path confinement and command allowlist/blocklist."""

    def __init__(self, project_root: Path) -> None:
        self._root = project_root.resolve()

    @property
    def project_root(self) -> Path:
        return self._root

    def validate_path(self, path: str) -> Path:
        """Resolve path and verify it's within project root. Returns absolute path."""
        resolved = (self._root / path).resolve()

        # Check for path traversal
        try:
            resolved.relative_to(self._root)
        except ValueError:
            raise PermissionError(f"Path '{path}' escapes project root '{self._root}'")

        # Check for symlinks escaping root
        if resolved.is_symlink():
            real = resolved.resolve()
            try:
                real.relative_to(self._root)
            except ValueError:
                raise PermissionError(f"Symlink '{path}' points outside project root")

        return resolved

    # Commands that can mutate the filesystem or execute arbitrary code.
    # These always require explicit user approval via the approval dialog.
    _MUTATING_COMMANDS = frozenset(
        {
            "python",
            "python3",
            "pip",
            "pip3",
            "node",
            "npm",
            "npx",
            "rm",
            "cp",
            "mv",
            "mkdir",
            "touch",
            "git",
            "make",
            "cmake",
            "cargo",
            "rustc",
            "sed",
            "awk",
            "tee",
        }
    )

    def validate_command(self, command: str, *, user_approved: bool = False) -> tuple[bool, str]:
        """Check if a command is allowed. Returns (allowed, reason).

        When ``user_approved`` is True, the command allowlist is skipped
        — the user has explicitly clicked "Approve" in the UI. Shell
        composition operators and blocked patterns are ALWAYS enforced
        regardless of approval.
        """
        # Check blocked patterns — always enforced
        cmd_lower = command.lower()
        for pattern in BLOCKED_PATTERNS:
            if pattern in cmd_lower:
                return False, f"Blocked pattern: {pattern}"

        # Block shell composition operators — must check BEFORE shlex.split
        # so we catch raw shell syntax even if quoting is odd.
        # Always enforced even for approved commands.
        for char in SHELL_OPERATORS:
            if char in command:
                return False, f"Shell operator '{char}' is not allowed"

        # Parse command to get the base command
        try:
            parts = shlex.split(command)
        except ValueError:
            return False, "Invalid command syntax"

        if not parts:
            return False, "Empty command"

        base_cmd = Path(parts[0]).name  # Strip path, get just command name

        # When user has explicitly approved, skip the allowlist check.
        # The blocked-patterns and shell-operator checks above still
        # protect against injection even for approved commands.
        if not user_approved:
            # Reject absolute/relative paths to bypass the allowlist
            if "/" in parts[0] and base_cmd not in ALLOWED_COMMANDS:
                return False, f"Path-based command '{parts[0]}' is not allowed"

            # Check allowlist
            if base_cmd not in ALLOWED_COMMANDS:
                return False, f"Command '{base_cmd}' is not in the allowlist"

        # The rules below are about the program that runs. Behind "env A=1"
        # they missed "python3 -c", and refused the "docker compose exec"
        # they allow without it. The allowlist above still judges the
        # command as written: variables can change what a safe one does.
        words = parts
        parts = env_command(parts)
        if parts is None:
            return False, "This 'env' option is not allowed: it hides the command it runs"
        if not parts:
            return True, "Allowed"
        base_cmd = Path(parts[0]).name

        # Block interpreter inline-execution flags that allow arbitrary code
        _INTERPRETER_EXEC_FLAGS = {
            "python": {"-c", "--command"},
            "python3": {"-c", "--command"},
            "node": {"-e", "--eval", "-p", "--print"},
            "npm": {"exec"},
            "npx": set(),  # npx itself is an executor — require approval always
        }
        # By the interpreter, not the spelling: "python3.11 -c" and Windows'
        # "python.exe -c" run inline code exactly as "python -c" does.
        blocked_flags = _INTERPRETER_EXEC_FLAGS.get(_interpreter(base_cmd), set())
        if blocked_flags:
            for part in parts[1:]:
                if part in blocked_flags:
                    return False, (
                        f"Inline code execution via '{base_cmd} {part}' is not allowed. "
                        f"Write code to a file and run it instead."
                    )

        # Block dangerous subcommand patterns
        _DANGEROUS_FLAGS = frozenset(
            {
                "-exec",
                "-delete",
                "--delete",
                "--exec",
                "-rf",
                "--force",
                "--no-preserve-root",
                "eval",
                "exec",
                "-ok",
                "-execdir",
            }
        )
        # ``exec`` is also the ordinary subcommand of container tools
        # ("docker compose exec backend python manage.py test"). Refused
        # there, after the user had approved that exact command, it
        # protected nothing: "docker compose run" does the same and was
        # allowed. Only that one word is let through; what follows it is
        # still read by the rules below.
        container_exec = user_approved and base_cmd in {
            "docker",
            "docker-compose",
            "podman",
            "podman-compose",
            "nerdctl",
            "kubectl",
        }
        for part in words[1:]:
            if part == "exec" and container_exec:
                container_exec = False
                continue
            if part in _DANGEROUS_FLAGS:
                return False, f"Dangerous flag '{part}' is not allowed"
            # Block env-var-like injection in arguments
            if part.startswith("$") or part.startswith("`"):
                return False, f"Shell expansion '{part}' is not allowed in arguments"

        # Git subcommand restrictions — only allow read-only subcommands
        # without explicit approval. Mutating git ops go through the
        # git_commit tool which has its own approval flow.
        if base_cmd == "git" and len(parts) > 1:
            _SAFE_GIT_SUBCMDS = frozenset(
                {
                    "status",
                    "diff",
                    "log",
                    "show",
                    "branch",
                    "tag",
                    "remote",
                    "stash",
                    "blame",
                    "shortlog",
                    "describe",
                    "rev-parse",
                    "ls-files",
                    "ls-tree",
                    "cat-file",
                    "reflog",
                    "config",  # read-only by default
                }
            )
            # Parse the git-level global options that precede the
            # subcommand. Git treats options *before* the subcommand
            # specially, and several of them turn a "read-only" command
            # into arbitrary code execution or a sandbox escape:
            #   -c core.fsmonitor=… / core.pager=… / core.sshCommand=…
            #     → runs an arbitrary binary during `status`/`log`/…
            #   --exec-path=DIR → git looks for its helpers in DIR
            #   --config-env / -C <path outside root> → config injection
            #     or reading a repo outside the project.
            # The previous flag-skipping loop mis-parsed value-consuming
            # options (it treated a `-c` value as the subcommand), which
            # accidentally blocked the injection *and* legitimate
            # `git -C <path> status`. Parse them explicitly instead.
            _VALUE_OPTS = {"-c", "-C", "--exec-path", "--config-env", "--git-dir", "--work-tree"}
            _BLOCKED_GLOBAL_OPTS = {"-c", "--config-env", "--exec-path"}
            i = 1
            subcmd = None
            while i < len(parts):
                tok = parts[i]
                if not tok.startswith("-"):
                    subcmd = tok
                    break
                # ``--opt=value`` form — check the bare option name.
                opt_name = tok.split("=", 1)[0]
                if opt_name in _BLOCKED_GLOBAL_OPTS:
                    return False, (
                        f"Git global option '{opt_name}' is not allowed — it can run "
                        f"arbitrary code or escape the project. Use the git_commit "
                        f"tool or run it manually with approval."
                    )
                if opt_name == "-C":
                    # Confine -C to the project root. The path is either
                    # glued (`-C=x`, unusual) or the next token.
                    if "=" in tok:
                        cpath = tok.split("=", 1)[1]
                    else:
                        cpath = parts[i + 1] if i + 1 < len(parts) else ""
                    try:
                        (self._root / cpath).resolve().relative_to(self._root)
                    except (ValueError, OSError):
                        return False, ("git -C may only target paths inside the project root.")
                # Skip this option's value token when it takes one as a
                # separate argument (not the ``--opt=value`` glued form).
                if opt_name in _VALUE_OPTS and "=" not in tok:
                    i += 2
                else:
                    i += 1
            if subcmd is None:
                subcmd = parts[1]
            # Approval lifts the read-only rule, as it lifts the allowlist
            # for every other command. It used to be checked regardless,
            # so an approved ``git add``/``git commit`` (the git_commit
            # tool's own, after its card was approved) was always refused.
            # The global options above stay blocked even when approved.
            if subcmd not in _SAFE_GIT_SUBCMDS and not user_approved:
                return False, (
                    f"Git subcommand '{subcmd}' requires approval. "
                    f"Only read-only git commands are auto-allowed."
                )
            # Block git config writes — any set/unset requires approval
            if subcmd == "config":
                # Block global/system scope entirely
                if any(p in ("--global", "--system") for p in parts[2:]):
                    return False, "Modifying global/system git config is not allowed"
                # Block unset operations
                if not user_approved and any(
                    p in ("--unset", "--unset-all", "--remove-section", "--rename-section")
                    for p in parts[2:]
                ):
                    return False, "Modifying git config requires approval"
                # Block value-setting: `git config <key> <value>` has 2+ non-flag args after "config"
                non_flag_args = [p for p in parts[2:] if not p.startswith("-")]
                if len(non_flag_args) >= 2 and not user_approved:
                    return False, "Writing to git config requires approval"

        # find restrictions — block dangerous flags not caught above
        if base_cmd == "find":
            for part in parts[1:]:
                if part in ("-ok", "-execdir", "-fls", "-fprintf"):
                    return False, f"Dangerous find flag '{part}' is not allowed"

        return True, "Allowed"

    @staticmethod
    def is_dangerous_command(command: str) -> bool:
        """Check if a command requires explicit user approval.

        Returns True for interpreters, package managers, build tools,
        and file-mutating commands. These are allowed by the sandbox
        but must be approved by the user before execution. Static so
        UI code (approval card risk tinting) can call it without a
        sandbox instance.
        """
        try:
            parts = shlex.split(command)
        except ValueError:
            return True  # When in doubt, require approval
        if not parts:
            return True
        base_cmd = Path(parts[0]).name
        return base_cmd in DANGEROUS_COMMANDS

    async def _command_output(self, stdout, argv):
        # Only long output needs full-log scanning off the event loop.
        if not stdout or len(stdout) <= 10_000:
            return _bounded_output(stdout)
        return await asyncio.to_thread(_bounded_output, stdout, self._root, argv)

    async def exec_argv(
        self,
        argv: list[str],
        workdir: str | None = None,
        timeout: int = COMMAND_TIMEOUT,
        *,
        user_approved: bool = False,
    ) -> tuple[str, int]:
        """Execute a pre-split command as argv list.

        Bypasses shlex parsing — caller provides the exact argv.
        Still enforces the command allowlist and path confinement for
        workdir unless ``user_approved`` is True, in which case only
        blocked patterns are checked.
        Returns (output, returncode).
        """
        if not argv:
            return "Empty command", 1

        # Reconstruct the command string for full validation (blocked
        # patterns, shell operators, interpreter flags) — not just the
        # allowlist check. This ensures exec_argv has the same safety
        # guarantees as exec_command.
        import shlex as _shlex

        reconstructed = " ".join(_shlex.quote(a) for a in argv)
        allowed, reason = self.validate_command(reconstructed, user_approved=user_approved)
        if not allowed:
            return SandboxBlocked(f"Command blocked: {reason}"), 1

        cwd = self._root
        if workdir:
            cwd = self.validate_path(workdir)
            if not cwd.is_dir():
                return f"Not a directory: {workdir}", 1

        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=cwd,
                **_OWN_GROUP,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            output = await self._command_output(stdout, argv)
            return output, proc.returncode or 0
        except asyncio.TimeoutError:
            await _kill_and_reap(proc)
            return f"Command timed out after {timeout}s", 1
        except asyncio.CancelledError:
            await _kill_and_reap(proc)
            raise
        except Exception as e:
            await _kill_and_reap(proc)
            message = f"Error executing command: {e}"
            return (CommandStartError(message) if proc is None else message), 1

    async def exec_command(
        self,
        command: str,
        workdir: str | None = None,
        timeout: int = COMMAND_TIMEOUT,
        *,
        user_approved: bool = False,
        test_environment: dict[str, str | None] | None = None,
    ) -> tuple[str, int]:
        """Execute a command in the sandbox with timeout.

        Enforces command validation at the execution boundary —
        callers do NOT need to call validate_command() separately.
        Uses create_subprocess_exec (not shell) to prevent shell injection.

        When ``user_approved`` is True, the command allowlist is
        bypassed (the user clicked "Approve" in the UI). Blocked
        patterns and shell operators are still enforced.
        Returns (output, returncode).
        """
        if test_environment and not user_approved:
            return SandboxBlocked("Test environment requires approval."), 1
        # Enforce policy at execution boundary
        allowed, reason = self.validate_command(command, user_approved=user_approved)
        if not allowed:
            return SandboxBlocked(f"Command blocked: {reason}"), 1

        cwd = self._root
        if workdir:
            cwd = self.validate_path(workdir)
            if not cwd.is_dir():
                return f"Not a directory: {workdir}", 1

        # Parse into argv — NO shell execution
        try:
            args = shlex.split(command)
        except ValueError as e:
            return f"Invalid command syntax: {e}", 1

        if not args:
            return "Empty command", 1

        child_env = None
        if test_environment:
            child_env = os.environ.copy()
            for key, value in test_environment.items():
                if value is None:
                    child_env.pop(key, None)
                else:
                    child_env[key] = value
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=cwd,
                **({"env": child_env} if child_env is not None else {}),
                **_OWN_GROUP,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            output = await self._command_output(stdout, args)
            return output, proc.returncode or 0

        except asyncio.TimeoutError:
            await _kill_and_reap(proc)
            return f"Command timed out after {timeout}s", 1
        except asyncio.CancelledError:
            # The user pressed Stop mid-command. CancelledError is a
            # BaseException, so the generic handler below never saw it
            # and the child (a long build, a test run) kept going
            # detached with nothing left to kill it.
            await _kill_and_reap(proc)
            raise
        except Exception as e:
            await _kill_and_reap(proc)
            message = f"Error executing command: {e}"
            return (CommandStartError(message) if proc is None else message), 1


async def _kill_and_reap(proc) -> None:
    """Kill a command and everything it started, and wait for it.

    The whole process group goes (see ``_OWN_GROUP``), so no child keeps
    running, and no zombie or open pipe is left behind.
    """
    if proc is None or proc.returncode is not None:
        return
    try:
        if _OWN_GROUP:
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError):
        return
    except OSError:
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            return
    try:
        await asyncio.wait_for(proc.wait(), timeout=2)
    except (asyncio.TimeoutError, Exception):
        pass
