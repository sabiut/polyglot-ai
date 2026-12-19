"""Parse AI responses for code blocks with filenames and apply them safely.

Security measures:
- Path traversal blocked via resolve() + relative_to()
- Python files syntax-checked before writing
- Dangerous file types blocked
- Backups created before overwriting
- Commands validated through Sandbox
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from polyglot_ai.core.file_safety import (
    check_blocked_file,
    is_sensitive_path,
    validate_python_syntax,
)

logger = logging.getLogger(__name__)


def parse_code_blocks(text: str) -> list[dict]:
    """Extract code blocks that have file paths from AI response.

    Returns list of {path: str, content: str, language: str}
    """
    blocks = []

    # Pattern 1: ```lang path/to/file.ext\ncode\n```
    # Also supports extensionless files: ```docker Dockerfile
    pattern1 = re.compile(
        r"```(\w+)[ \t]+([\w./\-]+(?:\.\w+)?)[ \t]*\r?\n(.*?)```",
        re.DOTALL,
    )
    for match in pattern1.finditer(text):
        lang = match.group(1)
        path = match.group(2)
        # Skip if it looks like a code block without a path (just a language)
        if "/" not in path and "." not in path and path == lang:
            continue
        if ".." in path:
            continue
        blocks.append(
            {
                "path": path,
                "content": match.group(3).removesuffix("\n"),
                "language": lang,
            }
        )

    if blocks:
        return blocks

    # Pattern 2: filename before code block
    # Supports: `path/file.py`:\n```...\n or **path**\n```...\n or === path ===\n```...\n
    pattern2 = re.compile(
        r"(?:`([\w./\-]+(?:\.\w+)?)`|(?:\*\*)([\w./\-]+(?:\.\w+)?)(?:\*\*)"
        r"|=== ([\w./\-]+(?:\.\w+)?) ===)"
        r"\s*:?\s*\n```\w*\n(.*?)```",
        re.DOTALL,
    )
    for match in pattern2.finditer(text):
        path = match.group(1) or match.group(2) or match.group(3)
        if ".." in path:
            continue
        blocks.append(
            {
                "path": path,
                "content": match.group(4).removesuffix("\n"),
                "language": "",
            }
        )

    return blocks


#: The folder, next to an edited file, that holds its earlier copies.
BACKUP_DIR = ".polyglot-backups"
_IGNORE_ALL = (
    "# Polyglot AI's backups of files it edited. Kept out of Git: they can\n"
    "# hold old versions of files, secrets included.\n*\n"
)


def _ignore_in_git(backup: Path) -> bool:
    """Keep custom rules and ensure the final rule excludes every backup."""
    folder = backup.parent
    marker = folder / ".gitignore"
    if folder.is_symlink() or marker.is_symlink():
        return False
    if marker.exists():
        if not marker.is_file() or marker.stat().st_nlink != 1:
            return False
        rules = marker.read_bytes()
        if rules.splitlines()[-1:] != [b"*"]:
            with marker.open("ab") as stream:
                stream.write(b"\n" + _IGNORE_ALL.encode())
    else:
        with marker.open("x", encoding="utf-8") as stream:
            stream.write(_IGNORE_ALL)

    # Outside a repository the marker protects a future git init. In a
    # working tree ask Git about the exact path, including its index.
    if not any((p / ".git" / "HEAD").is_file() or (p / ".git").is_file() for p in folder.parents):
        return True
    result = subprocess.run(
        ["git", "check-ignore", "-q", "--", backup.name],
        cwd=folder,
        capture_output=True,
        timeout=10,
    )
    return result.returncode == 0


def protect_existing_backups(root: Path) -> int:
    """Make every backup folder already in the project ignore itself in Git.

    A folder is protected when the app next writes a backup into it, so
    folders made by older versions stayed committable until then: a
    plain ``git add -A`` picked up every old ``.bak`` file. Run when a
    project opens. Dependency and build folders are not searched, and
    nothing inside a backup folder is. Returns how many folders it saw.
    """
    from polyglot_ai.constants import SKIP_DIRS

    seen = 0
    for folder, dirs, _files in os.walk(root):
        if BACKUP_DIR in dirs:
            target = Path(folder) / BACKUP_DIR
            if not target.is_symlink():
                seen += 1
                try:
                    _ignore_in_git(target / ".gitignore")
                except (OSError, subprocess.SubprocessError):
                    logger.warning("Could not protect %s", target, exc_info=True)
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and d != BACKUP_DIR]
    return seen


def _create_backup(full_path: Path) -> Path | None:
    """Only create a new backup when its exclusion can be established."""
    if not full_path.exists():
        return None
    backup_dir = full_path.parent / BACKUP_DIR
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_path = backup_dir / f"{full_path.name}.{timestamp}.bak"
    try:
        backup_dir.mkdir(mode=0o700, exist_ok=True)
        if not _ignore_in_git(backup_path):
            logger.warning("Skipping backup without a safe Git exclusion: %s", backup_path)
            return None
        with full_path.open("rb") as source, backup_path.open("xb") as dest:
            shutil.copyfileobj(source, dest)
        shutil.copystat(full_path, backup_path)
        logger.info("Backup created: %s", backup_path)
        return backup_path
    except (OSError, subprocess.SubprocessError):
        logger.exception("Failed to create backup")
        return None


def apply_code_block(project_root: Path, block: dict) -> tuple[bool, str]:
    """Write a code block to the project with safety checks.

    Returns (success, message).
    """
    content = block["content"]

    # Resolve once, safely: refuses paths outside the project, '..', and
    # symlinked components (checked as written — the old post-resolve
    # check never fired, so a block for notes.txt -> .env overwrote
    # .env). Every rule below judges the canonical relative path, so an
    # absolute or ./-prefixed spelling can't dodge the CI/hooks rules.
    from polyglot_ai.core.file_safety import resolve_project_path

    try:
        full_path, rel_path = resolve_project_path(project_root, block["path"])
    except PermissionError as exc:
        return False, f"Rejected {block['path']}: {exc}"
    if not rel_path:
        return False, f"Rejected {block['path']}: not a file path"

    # Check blocked files
    blocked = check_blocked_file(rel_path)
    if blocked:
        return False, f"Rejected {rel_path}: {blocked}"

    # Warn about sensitive CI/workflow/hooks paths
    if is_sensitive_path(rel_path):
        return False, (
            f"Rejected {rel_path}: this is a CI/workflow/hooks config path. "
            f"Modifications to automation files require manual editing."
        )

    # Validate Python syntax before writing
    syntax_error = validate_python_syntax(content, rel_path)
    if syntax_error:
        return False, f"Rejected {rel_path}: {syntax_error}"

    # Reject suspiciously short files (likely truncated), but allow
    # legitimately small files like __init__.py, conftest.py, etc.
    if rel_path.endswith(".py") and len(content.strip()) < 20:
        import os

        basename = os.path.basename(rel_path)
        # These are often very short or even empty
        allowed_short = {"__init__.py", "__main__.py", "conftest.py", "setup.py"}
        if basename not in allowed_short:
            return False, f"Rejected {rel_path}: content too short (likely truncated)"

    try:
        # Backup existing file before overwriting
        backup = _create_backup(full_path)

        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_text(content + "\n", encoding="utf-8")
        logger.info("Applied code block to: %s", rel_path)

        msg = f"Written: {rel_path}"
        if backup:
            msg += f" (backup: {backup.name})"
        return True, msg
    except Exception as e:
        return False, f"Failed to write {rel_path}: {e}"


async def run_command_safe(
    project_root: Path,
    command: str,
    timeout: int = 60,
    *,
    user_approved: bool = False,
) -> tuple[str, int]:
    """Run a command after Sandbox validation.

    Uses Sandbox.validate_command() to check blocklist and shell
    operators. When ``user_approved`` is True the command allowlist
    is skipped (the user clicked "Run" in the UI).
    """
    from polyglot_ai.core.sandbox import Sandbox

    sandbox = Sandbox(project_root)

    # Execute through sandbox — exec_command validates internally
    output, returncode = await sandbox.exec_command(
        command, timeout=timeout, user_approved=user_approved
    )
    return output, returncode
