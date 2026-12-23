"""Git tools: status, diff, log, commit, show file."""

from __future__ import annotations

import logging
import re
import shlex

logger = logging.getLogger(__name__)


async def git_status(sandbox, args: dict) -> str:
    command = "git status --porcelain"
    allowed, reason = sandbox.validate_command(command)
    if not allowed:
        return f"Command blocked: {reason}"

    output, returncode = await sandbox.exec_command(command)
    if returncode != 0:
        return f"Error running git status: {output}"
    if not output or not output.strip():
        return "Working tree is clean. No changes."
    return f"Git status:\n{output.strip()}"


async def git_diff(sandbox, args: dict) -> str:
    mode = args.get("mode", "working")

    if mode == "staged":
        command = "git diff --cached"
    elif mode == "branch":
        detect_cmd = "git rev-parse --verify main"
        allowed, reason = sandbox.validate_command(detect_cmd)
        if allowed:
            output, rc = await sandbox.exec_command(detect_cmd)
            base = "main" if rc == 0 else "master"
        else:
            base = "main"
        # ``base`` is currently hard-coded, but shlex-quote it so a
        # future change that lets callers (or rev-parse output) feed
        # this branch can't smuggle shell syntax into the command.
        command = f"git diff {shlex.quote(base)}...HEAD"
    else:
        command = "git diff"

    allowed, reason = sandbox.validate_command(command)
    if not allowed:
        return f"Command blocked: {reason}"

    output, returncode = await sandbox.exec_command(command)
    if returncode != 0:
        return f"Error running git diff: {output}"
    if not output or not output.strip():
        return f"No changes found ({mode} mode)."

    if len(output) > 30000:
        output = output[:30000] + "\n... (truncated)"

    return f"Git diff ({mode}):\n{output}"


async def git_log(sandbox, args: dict) -> str:
    count = min(args.get("count", 20), 50)
    command = f"git log --oneline -{count}"

    allowed, reason = sandbox.validate_command(command)
    if not allowed:
        return f"Command blocked: {reason}"

    output, returncode = await sandbox.exec_command(command)
    if returncode != 0:
        return f"Error running git log: {output}"
    if not output or not output.strip():
        return "No commits found."
    return f"Git log (last {count} commits):\n{output.strip()}"


#: Never staged by the commit tool: the app's own backups of edited
#: files, which can hold old versions of files, secrets included. A
#: backup folder ignores itself in Git once the app writes to it again,
#: but folders made by older versions don't, so they are left out here.
_BACKUPS = "**/.polyglot-backups/**"
_NOT_STAGED = ":(exclude,top,glob)" + _BACKUPS


async def git_commit(sandbox, args: dict) -> str:
    """Stage everything except the app's backups, then commit.

    It runs only after the user approved its card: ``git_commit`` is in
    ``REQUIRES_APPROVAL`` and nothing approves it automatically, Agent
    mode included. That approval is passed to the sandbox, whose
    read-only git rule used to refuse even an approved ``git add``, so
    every commit failed at staging.
    """
    message = args.get("message", "")
    if not message:
        return "Error: No commit message provided"

    # Excluding a path from add leaves existing index entries untouched.
    # Refuse before altering the index. Staged deletions are safe and let
    # users remove previously committed backups.
    output, returncode = await sandbox.exec_argv(
        [
            "git",
            "diff",
            "--cached",
            "--quiet",
            "--no-renames",
            "--diff-filter=d",
            "--",
            ":(top,glob)" + _BACKUPS,
        ],
        user_approved=True,
    )
    if returncode == 1:
        return "Commit blocked: .polyglot-backups files are already staged. Unstage them and retry."
    if returncode != 0:
        return f"Commit blocked: could not verify staged backups. {output}"

    # Step 1: stage the whole repository, backups left out
    output, returncode = await sandbox.exec_argv(
        ["git", "add", "--all", "--", ":/", _NOT_STAGED], user_approved=True
    )
    if returncode != 0:
        return f"Staging failed: {output}"

    # Step 2: git commit -m <message>
    # Use exec_argv to avoid shell-style quoting issues with the message
    output, returncode = await sandbox.exec_argv(
        ["git", "commit", "-m", message], user_approved=True
    )
    if returncode != 0:
        return f"Commit failed: {output}"
    return f"Commit successful:\n{output.strip()}" if output else "Commit successful."


async def git_show_file(sandbox, args: dict) -> str:
    path = args.get("path", "")
    ref = args.get("ref", "HEAD")
    if not path:
        return "Error: No file path provided"

    if not re.match(r"^[a-zA-Z0-9_./@^~\-]+$", ref):
        return f"Error: Invalid git ref: {ref}"
    if not re.match(r"^[a-zA-Z0-9_./ \-]+$", path):
        return f"Error: Invalid file path: {path}"

    # Same policy as file_read: this tool is auto-approved, and a secret
    # file committed in the past (even one deleted since) would otherwise
    # be returned verbatim via ``git show HEAD~N:.env``.
    from pathlib import PurePosixPath

    from polyglot_ai.core.file_safety import check_blocked_file
    from polyglot_ai.core.security import is_secret_file

    if check_blocked_file(path) or is_secret_file(PurePosixPath(path)):
        return f"Error: Cannot show {PurePosixPath(path).name} — file appears to contain secrets"

    git_ref_path = shlex.quote(f"{ref}:{path}")
    command = f"git show {git_ref_path}"

    allowed, reason = sandbox.validate_command(command)
    if not allowed:
        return f"Command blocked: {reason}"

    output, returncode = await sandbox.exec_command(command)
    if returncode != 0:
        return f"Error: {output}"

    if output and len(output) > 50000:
        output = output[:50000] + "\n... (truncated)"

    from polyglot_ai.core.ai.tool_results import ToolContent

    return ToolContent(output if output else "(empty file)")
