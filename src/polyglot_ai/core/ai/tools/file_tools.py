"""File operation tools: read, write, patch, search, list directory.

Every public function is ``async`` but the underlying ``file_ops`` calls
are synchronous disk I/O.  We offload them to a thread via
``asyncio.to_thread`` so they never block the Qt/asyncio event loop.
"""

from __future__ import annotations

import asyncio
import logging
import re

from polyglot_ai.core.file_ops import FileOperations

logger = logging.getLogger(__name__)


async def file_read(file_ops, args: dict) -> str:
    if isinstance(file_ops, FileOperations):
        file_ops = file_ops.bound()
    path = args.get("path", "")

    try:
        content = await asyncio.to_thread(file_ops.read, path)
    except (PermissionError, ValueError, FileNotFoundError) as exc:
        return f"Error: {exc}"
    # The filename checks in FileOperations only catch *known-secret* files (.env,
    # id_rsa, …). A hardcoded key sitting inside an ordinary source file
    # would otherwise flow verbatim to the LLM provider. file_read is
    # auto-approved and the highest-traffic tool in the app, so redact
    # the body the same way MCP tool output is redacted.
    from polyglot_ai.core.security import redact_secrets_in_content

    from polyglot_ai.core.ai.tool_results import ToolContent

    return ToolContent(redact_secrets_in_content(content))


_PLACEHOLDER = "[SECRET_REDACTED]"
_PLACEHOLDER_REFUSAL = (
    "Error: the new text contains [SECRET_REDACTED] placeholders that aren't in the "
    "file now. They came from a redacted read, and writing them would replace the real "
    "secrets in {path} with placeholder text. Use file_patch to change only the lines "
    "you need, keeping secret lines out of old_text and new_text."
)


def _adds_placeholders(new_text: str, current_text: str) -> bool:
    """True if a write would put *more* redaction placeholders on disk.

    file_read redacts secrets before the model sees a file. If the model
    then writes the whole file back, the real keys on disk become the
    literal placeholder — silent data loss (the original only survives in
    .polyglot-backups). Files that legitimately contain the placeholder
    text keep working: only an increase is refused.
    """
    return new_text.count(_PLACEHOLDER) > current_text.count(_PLACEHOLDER)


async def file_write(sandbox, file_ops, args: dict) -> str:
    if isinstance(file_ops, FileOperations):
        file_ops = file_ops.bound()
    path = args.get("path", "")
    content = args.get("content", "")

    from polyglot_ai.core.file_safety import (
        check_blocked_file,
        is_sensitive_path,
        validate_python_syntax,
    )

    try:
        _resolved, rel = file_ops.project_path(path)
    except (PermissionError, ValueError) as exc:
        return f"Error: {exc}"
    if is_sensitive_path(rel):
        return (
            f"Error: '{path}' is a CI/workflow/hooks config path. "
            f"Modifications to this path require explicit user approval "
            f"through the approval dialog."
        )
    # file_ops.write refuses these too, but only after the backup below
    # would have copied the secret file.
    blocked = check_blocked_file(rel)
    if blocked:
        return f"Error: {blocked}"

    syntax_error = validate_python_syntax(content, path)
    if syntax_error:
        return f"Error: {syntax_error}"

    resolved = sandbox.validate_path(path)
    if _PLACEHOLDER in content:
        current = ""
        if resolved.is_file():
            current = await asyncio.to_thread(
                resolved.read_text, encoding="utf-8", errors="replace"
            )
        if _adds_placeholders(content, current):
            return _PLACEHOLDER_REFUSAL.format(path=path)
    if resolved.is_file():
        from polyglot_ai.core.ai.code_applier import _create_backup

        await asyncio.to_thread(_create_backup, resolved)

    try:
        await asyncio.to_thread(file_ops.write, path, content)
    except (OSError, ValueError) as exc:  # PermissionError is an OSError
        return f"Error: {exc}"
    return f"Successfully wrote to {path}"


#: One line ending of any style; never half of a CRLF.
_NEWLINE = r"(?:\r\n|\r(?!\n)|(?<!\r)\n)"


def _replace_once(content: str, old_text: str, new_text: str) -> tuple[int, str]:
    """``(matches, content with the match replaced)``; replaces only a sole match.

    file_read shows every line ending as ``\\n``, so a ``\\n`` in ``old_text``
    matches any style, and the new text takes the style it replaces (or the
    file's first one). Line endings outside the match are left alone.
    """
    lines = old_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    matches = list(re.finditer(_NEWLINE.join(map(re.escape, lines)), content))
    if len(matches) != 1:
        return len(matches), content
    match = matches[0]
    newline = re.search(_NEWLINE, match.group()) or re.search(_NEWLINE, content)
    if newline:
        new_text = new_text.replace("\r\n", "\n").replace("\n", newline.group())
    return 1, content[: match.start()] + new_text + content[match.end() :]


async def file_patch(sandbox, file_ops, args: dict) -> str:
    """Apply a search-and-replace edit to a file."""
    if isinstance(file_ops, FileOperations):
        file_ops = file_ops.bound()
    path = args.get("path", "")
    old_text = args.get("old_text", "")
    new_text = args.get("new_text", "")
    if not path:
        return "Error: No file path provided"

    from polyglot_ai.core.file_safety import (
        check_blocked_file,
        is_sensitive_path,
        source_encoding,
        validate_python_syntax,
    )

    # Also refuses symlinks and '..': patch exactly the file named,
    # never a symlink's target (it's read directly below).
    try:
        _resolved, rel = file_ops.project_path(path)
    except (PermissionError, ValueError) as exc:
        return f"Error: {exc}"
    if is_sensitive_path(rel):
        return (
            f"Error: '{path}' is a CI/workflow/hooks config path. "
            f"Modifications require explicit user approval."
        )
    blocked = check_blocked_file(rel)  # before the backup, as in file_write
    if blocked:
        return f"Error: {blocked}"
    if not old_text:
        return "Error: No old_text provided"
    if _adds_placeholders(new_text, old_text):
        return _PLACEHOLDER_REFUSAL.format(path=path)

    resolved = sandbox.validate_path(path)
    if not resolved:
        return f"Error: Path not allowed: {path}"
    if not resolved.exists():
        return f"Error: File not found: {path}"

    try:
        original = await asyncio.to_thread(resolved.read_bytes)
        if b"\0" in original:
            return f"Error: {path} contains NUL bytes and cannot be patched as text."
        try:
            encoding = source_encoding(original, path)
            content = original.decode(encoding)
            # Some codecs have several byte sequences for the same character.
            if content.encode(encoding) != original:
                return f"Error: {path} cannot be patched losslessly as {encoding}."
        except UnicodeError:
            return (
                f"Error: {path} is not UTF-8 or does not match its declared encoding. "
                "Confirm the encoding and convert it explicitly before editing. "
                "Do not overwrite it with file_write."
            )
        except ValueError as exc:
            return f"Error: {exc}. Cannot safely patch {path}."

        count, new_content = _replace_once(content, old_text, new_text)
        if count == 0:
            if _PLACEHOLDER in old_text:
                return (
                    f"Error: old_text not found in {path}. It contains [SECRET_REDACTED], "
                    "which stands in for a real secret on disk; pick old_text that avoids "
                    "the secret lines."
                )
            return f"Error: old_text not found in {path}"
        if count > 1:
            return f"Error: old_text matches {count} locations in {path}. Make it more specific."

        try:
            encoded = new_content.encode(encoding)
            if encoded.decode(encoding) != new_content or b"\0" in encoded:
                return f"Error: The replacement cannot be represented losslessly in {encoding}."
            if source_encoding(encoded, path) != encoding:
                return f"Error: A patch cannot change the source encoding of {path}."
        except UnicodeError:
            return f"Error: The replacement cannot be represented in {encoding}. {path} was not changed."
        except ValueError as exc:
            return f"Error: {exc}. {path} was not changed."
        # A module that is already broken may take several patches to repair,
        # so only refuse to break one that is valid now.
        syntax_error = validate_python_syntax(encoded, path)
        if syntax_error and validate_python_syntax(original, path) is None:
            return f"Error: {syntax_error}. {path} was not changed."

        from polyglot_ai.core.ai.code_applier import _create_backup

        await asyncio.to_thread(_create_backup, resolved)

        await asyncio.to_thread(file_ops.write, path, encoded)
        return f"Patched {path}: replaced {len(old_text)} chars with {len(new_text)} chars"
    except Exception as e:
        return f"Error patching {path}: {e}"


async def file_delete(file_ops, args: dict) -> str:
    """Delete a single file inside the project root.

    Refuses to act on directories — use ``dir_delete`` for those, so
    the AI has to be explicit about recursive removal.
    """
    if isinstance(file_ops, FileOperations):
        file_ops = file_ops.bound()
    path = args.get("path", "")
    if not path:
        return "Error: No file path provided"
    try:
        resolved = file_ops.validate_path(path)
    except (PermissionError, ValueError) as exc:
        return f"Error: {exc}"

    if resolved.is_dir():
        return f"Error: '{path}' is a directory. Use dir_delete to remove it recursively."

    try:
        await asyncio.to_thread(file_ops.delete, path)
    except (PermissionError, FileNotFoundError) as exc:
        return f"Error: {exc}"
    return f"Deleted file: {path}"


async def dir_create(file_ops, args: dict) -> str:
    """Create a directory (and any missing parents) inside the project root."""
    if isinstance(file_ops, FileOperations):
        file_ops = file_ops.bound()
    path = args.get("path", "")
    if not path:
        return "Error: No directory path provided"
    try:
        await asyncio.to_thread(file_ops.make_directory, path)
    except (PermissionError, FileExistsError, ValueError) as exc:
        return f"Error: {exc}"
    return f"Created directory: {path}"


async def dir_delete(file_ops, args: dict) -> str:
    """Recursively delete a directory inside the project root.

    Requires the caller to pass ``recursive: true`` so the AI cannot
    accidentally wipe a folder by typing the wrong path. The
    underlying ``file_ops.delete`` enforces the same flag.
    """
    if isinstance(file_ops, FileOperations):
        file_ops = file_ops.bound()
    path = args.get("path", "")
    if not path:
        return "Error: No directory path provided"
    # Only a real boolean confirms: the string "false" is truthy.
    if args.get("recursive") is not True:
        return (
            "Error: dir_delete refuses to remove a directory unless 'recursive' "
            'is set to true. Pass {"path": ..., "recursive": true} to confirm.'
        )
    try:
        resolved = file_ops.validate_path(path)
    except (PermissionError, ValueError) as exc:
        return f"Error: {exc}"

    if not resolved.exists():
        return f"Error: Directory does not exist: {path}"
    if not resolved.is_dir():
        return f"Error: '{path}' is not a directory. Use file_delete instead."

    try:
        await asyncio.to_thread(file_ops.delete, path, force_directory=True)
    except (PermissionError, FileNotFoundError) as exc:
        return f"Error: {exc}"
    return f"Deleted directory (recursive): {path}"


async def file_search(file_ops, args: dict) -> str:
    if isinstance(file_ops, FileOperations):
        file_ops = file_ops.bound()
    pattern = args.get("pattern", "")
    search_path = args.get("path", ".")
    try:
        results = await file_ops.search_async(pattern, path=search_path)
    except (PermissionError, ValueError, NotADirectoryError) as exc:
        return f"Error: {exc}"
    if not results:
        return "No matches found."
    from polyglot_ai.core.ai.tool_results import ToolContent

    return ToolContent("\n".join(r["file"] for r in results))


async def list_directory(file_ops, args: dict) -> str:
    if isinstance(file_ops, FileOperations):
        file_ops = file_ops.bound()
    path = args.get("path", ".")
    depth = args.get("depth", 3)
    from polyglot_ai.core.ai.tool_results import ToolContent

    try:
        return ToolContent(await asyncio.to_thread(file_ops.list_dir, path, depth))
    except (PermissionError, ValueError, NotADirectoryError) as exc:
        return f"Error: {exc}"
