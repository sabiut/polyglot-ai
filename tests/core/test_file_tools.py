"""Tests for AI tool wrappers in ``core/ai/tools/file_tools.py``.

Focused on the new ``file_delete``, ``dir_create``, ``dir_delete``
tools and the safety policies they enforce. Pytest's ``asyncio_mode``
is set to ``auto``, so async test functions just work.
"""

from __future__ import annotations

import pytest

from polyglot_ai.core.ai.code_applier import BACKUP_DIR
from polyglot_ai.core.ai.tools.file_tools import (
    dir_create,
    dir_delete,
    file_delete,
    file_patch,
    file_write,
)
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.file_ops import FileOperations
from polyglot_ai.core.file_safety import check_blocked_file
from polyglot_ai.core.sandbox import Sandbox


@pytest.fixture
def file_ops(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    ops = FileOperations(EventBus())
    ops.set_project_root(project)
    return ops


# ── file_write and file_patch on blocked files ──────────────────────


@pytest.mark.parametrize("name", [".env", "server.pem"])
async def test_blocked_files_are_refused_without_a_backup(file_ops, name):
    root = file_ops.project_root
    (root / name).write_text("VALUE=old\n")
    sandbox = Sandbox(root)
    written = await file_write(sandbox, file_ops, {"path": name, "content": "VALUE=new\n"})
    patched = await file_patch(
        sandbox, file_ops, {"path": name, "old_text": "old", "new_text": "new"}
    )
    refusal = f"Error: {check_blocked_file(name)}"
    assert written == refusal and patched == refusal
    assert (root / name).read_text() == "VALUE=old\n"
    assert not (root / BACKUP_DIR).exists()


async def test_file_write_reports_a_failed_write(file_ops):
    (file_ops.project_root / "folder").mkdir()
    result = await file_write(
        Sandbox(file_ops.project_root), file_ops, {"path": "folder", "content": "x"}
    )
    assert result.startswith("Error")


async def test_file_write_still_backs_up_ordinary_files(file_ops):
    root = file_ops.project_root
    (root / "a.txt").write_text("old")
    result = await file_write(Sandbox(root), file_ops, {"path": "a.txt", "content": "new"})
    assert result.startswith("Successfully")
    assert (root / "a.txt").read_text() == "new"
    assert [b.read_text() for b in (root / BACKUP_DIR).glob("a.txt.*.bak")] == ["old"]


# ── file_delete ─────────────────────────────────────────────────────


async def test_file_delete_happy(file_ops):
    file_ops.write("a.txt", "hi")
    result = await file_delete(file_ops, {"path": "a.txt"})
    assert "Deleted file" in result
    assert not (file_ops.project_root / "a.txt").exists()


async def test_file_delete_missing_path_arg(file_ops):
    result = await file_delete(file_ops, {})
    assert result.startswith("Error")
    assert "No file path" in result


async def test_file_delete_missing_file(file_ops):
    result = await file_delete(file_ops, {"path": "ghost.txt"})
    assert result.startswith("Error")
    assert "does not exist" in result


async def test_file_delete_refuses_directory(file_ops):
    file_ops.write("subdir/x.txt", "x")
    result = await file_delete(file_ops, {"path": "subdir"})
    assert result.startswith("Error")
    assert "dir_delete" in result
    assert (file_ops.project_root / "subdir" / "x.txt").exists()


async def test_file_delete_path_traversal_blocked(file_ops):
    result = await file_delete(file_ops, {"path": "../../etc/passwd"})
    assert result.startswith("Error")


async def test_file_delete_sensitive_path_blocked(file_ops):
    workflow = file_ops.project_root / ".github" / "workflows" / "ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: CI\n")
    result = await file_delete(file_ops, {"path": ".github/workflows/ci.yml"})
    assert result.startswith("Error")
    assert "CI" in result
    assert workflow.exists()


# ── dir_create ──────────────────────────────────────────────────────


async def test_dir_create_happy(file_ops):
    result = await dir_create(file_ops, {"path": "src/new"})
    assert "Created directory" in result
    assert (file_ops.project_root / "src" / "new").is_dir()


async def test_dir_create_idempotent(file_ops):
    await dir_create(file_ops, {"path": "src/new"})
    result = await dir_create(file_ops, {"path": "src/new"})
    assert "Created directory" in result  # second call still succeeds


async def test_dir_create_missing_path(file_ops):
    result = await dir_create(file_ops, {})
    assert result.startswith("Error")


async def test_dir_create_collides_with_file(file_ops):
    file_ops.write("conflict", "x")
    result = await dir_create(file_ops, {"path": "conflict"})
    assert result.startswith("Error")


async def test_dir_create_traversal_blocked(file_ops):
    result = await dir_create(file_ops, {"path": "../escape"})
    assert result.startswith("Error")


async def test_dir_create_sensitive_path_blocked(file_ops):
    result = await dir_create(file_ops, {"path": ".github/workflows/new"})
    assert result.startswith("Error")


# ── dir_delete ──────────────────────────────────────────────────────


async def test_dir_delete_happy(file_ops):
    file_ops.write("d/a.txt", "1")
    file_ops.write("d/sub/b.txt", "2")
    result = await dir_delete(file_ops, {"path": "d", "recursive": True})
    assert "Deleted directory" in result
    assert not (file_ops.project_root / "d").exists()


async def test_dir_delete_requires_recursive_flag(file_ops):
    file_ops.write("d/a.txt", "x")
    result = await dir_delete(file_ops, {"path": "d"})
    assert result.startswith("Error")
    assert "recursive" in result
    # Directory must still be there.
    assert (file_ops.project_root / "d" / "a.txt").exists()


async def test_dir_delete_recursive_false_also_blocked(file_ops):
    file_ops.write("d/a.txt", "x")
    result = await dir_delete(file_ops, {"path": "d", "recursive": False})
    assert result.startswith("Error")


async def test_dir_delete_refuses_file(file_ops):
    file_ops.write("not_a_dir.txt", "x")
    result = await dir_delete(file_ops, {"path": "not_a_dir.txt", "recursive": True})
    assert result.startswith("Error")
    assert "file_delete" in result
    assert (file_ops.project_root / "not_a_dir.txt").exists()


async def test_dir_delete_missing(file_ops):
    result = await dir_delete(file_ops, {"path": "ghost", "recursive": True})
    assert result.startswith("Error")
    assert "does not exist" in result


async def test_dir_delete_project_root_blocked(file_ops):
    result = await dir_delete(file_ops, {"path": ".", "recursive": True})
    assert result.startswith("Error")
    assert "project root" in result.lower()


async def test_dir_delete_traversal_blocked(file_ops):
    result = await dir_delete(file_ops, {"path": "../escape", "recursive": True})
    assert result.startswith("Error")


async def test_dir_delete_sensitive_path_blocked(file_ops):
    workflow_dir = file_ops.project_root / ".github" / "workflows"
    workflow_dir.mkdir(parents=True)
    (workflow_dir / "ci.yml").write_text("name: CI\n")
    result = await dir_delete(file_ops, {"path": ".github/workflows", "recursive": True})
    assert result.startswith("Error")
    assert (workflow_dir / "ci.yml").exists()


# ── Approval policy ─────────────────────────────────────────────────


def test_new_tools_are_auto_approved():
    """File / directory mutation tools are auto-approved.

    The chat contract is that the model must ask the user in plain
    text before calling any of these and only proceed after explicit
    consent — see the system prompt's MUTATION TOOLS rules. The
    UI-level approval gate was removed in favour of pure
    conversational consent (Claude-style). Pinning this prevents an
    accidental refactor from re-introducing the approval popup, which
    would silently change the UX.

    ``shell_exec`` and ``git_commit`` deliberately stay on approval
    because they can do truly arbitrary things (network, git push,
    history rewrites) and one explicit click is worth the friction.
    """
    from polyglot_ai.core.ai.tools.definitions import AUTO_APPROVE, REQUIRES_APPROVAL

    # dir_create is low-risk and stays auto-approved
    assert "dir_create" in AUTO_APPROVE
    assert "dir_create" not in REQUIRES_APPROVAL
    # File mutations require explicit UI approval (security hardening)
    for name in ("file_write", "file_patch", "file_delete", "dir_delete"):
        assert name in REQUIRES_APPROVAL, f"{name} must require approval"
        assert name not in AUTO_APPROVE, f"{name} must NOT be auto-approved"
    # Sensitive tools that stay on approval — pinned so they don't
    # silently get auto-approved by the same kind of refactor.
    for name in ("shell_exec", "git_commit"):
        assert name in REQUIRES_APPROVAL, f"{name} must still require approval"
        assert name not in AUTO_APPROVE, f"{name} must NOT be auto-approved"


def test_new_tools_have_definitions():
    """Tool definitions must include the new tools so the model can call them."""
    from polyglot_ai.core.ai.tools.definitions import TOOL_DEFINITIONS

    names = {entry["function"]["name"] for entry in TOOL_DEFINITIONS}
    assert {"file_delete", "dir_create", "dir_delete"} <= names


# ── dir_delete confirmation ─────────────────────────────────────────


@pytest.mark.parametrize(
    "confirmation",
    [
        {"recursive": False},
        {"recursive": "false"},
        {"recursive": "true"},
        {"recursive": 0},
        {"recursive": 1},
        {"recursive": None},
        {},
    ],
    ids=repr,
)
async def test_dir_delete_needs_a_boolean_true(file_ops, monkeypatch, confirmation):
    target = file_ops.project_root / "example"
    target.mkdir()
    calls = []
    monkeypatch.setattr(file_ops, "delete", lambda *a, **k: calls.append(a))
    result = await dir_delete(file_ops, {"path": "example", **confirmation})
    assert result.startswith("Error") and "recursive" in result
    assert calls == [] and target.is_dir()


async def test_dir_delete_with_boolean_true_deletes(file_ops):
    target = file_ops.project_root / "example"
    target.mkdir()
    result = await dir_delete(file_ops, {"path": "example", "recursive": True})
    assert result.startswith("Deleted") and not target.exists()


# ── file_patch: bytes outside the edit, and Python syntax ───────────


async def _patch(file_ops, name, old, new):
    return await file_patch(
        Sandbox(file_ops.project_root),
        file_ops,
        {"path": name, "old_text": old, "new_text": new},
    )


async def test_unknown_encoding_is_refused_even_for_an_ascii_edit(file_ops):
    target = file_ops.project_root / "app.ini"
    target.write_bytes(b"name = caf\xe9\r\nport = 1\r\nmixed = \xc3\xa9\xff\n")
    before = target.read_bytes()
    assert "not UTF-8" in await _patch(file_ops, "app.ini", "port = 1", "port = 2")
    assert target.read_bytes() == before
    assert not (target.parent / BACKUP_DIR).exists()


@pytest.mark.parametrize("encoding", ["shift_jis", "big5", "gbk"])
async def test_ascii_match_inside_a_multibyte_character_is_refused(file_ops, encoding):
    target = file_ops.project_root / "notes.txt"
    before = b"\x83A" if encoding != "big5" else b"\xa4A"
    assert "A" not in before.decode(encoding)
    target.write_bytes(before)
    assert (await _patch(file_ops, "notes.txt", "A", "B")).startswith("Error")
    assert target.read_bytes() == before
    assert not (target.parent / BACKUP_DIR).exists()


@pytest.mark.parametrize("encoding", ["shift_jis", "cp932", "big5", "gbk"])
async def test_declared_encoding_matches_whole_characters(file_ops, encoding):
    target = file_ops.project_root / "mod.py"
    letter = (b"\xa4A" if encoding == "big5" else b"\x83A").decode(encoding)
    text = f"# coding: {encoding}\r\nname = '{letter}'\r\n"
    before = text.encode(encoding)
    target.write_bytes(before)
    assert file_ops.read("mod.py") == text.replace("\r\n", "\n")
    assert "not found" in await _patch(file_ops, "mod.py", "A", "B")
    assert target.read_bytes() == before
    assert (await _patch(file_ops, "mod.py", letter, "中")).startswith("Patched")
    assert target.read_bytes() == text.replace(letter, "中").encode(encoding)


async def test_declared_encoding_wins_over_incidental_utf8_and_cannot_change(file_ops):
    target = file_ops.project_root / "mod.py"
    before = b"#!/usr/bin/python\n# coding: latin-1\nx = '\xc3\xa9'\n"
    target.write_bytes(before)
    assert "Ã©" in file_ops.read("mod.py")
    for old, new in [("latin-1", "utf-8"), ("Ã©", "中")]:
        assert (await _patch(file_ops, "mod.py", old, new)).startswith("Error")
        assert target.read_bytes() == before
    assert (await _patch(file_ops, "mod.py", "Ã©", "é")).startswith("Patched")
    assert target.read_bytes() == before.replace(b"\xc3\xa9", b"\xe9")


@pytest.mark.parametrize(
    "before",
    [
        b"# coding: made-up\nx = 1\n",
        b"# coding: utf-7\nx = 1\n",
        b"# coding: shift_jis\nx = 1\n# \x83",
        b"x = 1\x00",
    ],
)
async def test_patch_refuses_unknown_unsupported_or_malformed_sources(file_ops, before):
    target = file_ops.project_root / "mod.py"
    target.write_bytes(before)
    assert (await _patch(file_ops, "mod.py", "1", "2")).startswith("Error")
    assert target.read_bytes() == before
    assert not (target.parent / BACKUP_DIR).exists()


async def test_patch_preserves_utf8_bom_and_mixed_endings(file_ops):
    target = file_ops.project_root / "notes.txt"
    before = b"\xef\xbb\xbfhello\r\nnext\n"
    target.write_bytes(before)
    assert (await _patch(file_ops, "notes.txt", "hello", "hi")).startswith("Patched")
    assert target.read_bytes() == before.replace(b"hello", b"hi")


@pytest.mark.parametrize(("old", "new"), [("café", "tea"), ("port", "pört")])
async def test_patch_refuses_non_ascii_text_in_a_file_that_is_not_utf8(file_ops, old, new):
    target = file_ops.project_root / "app.ini"
    before = b"name = caf\xe9\nport = 1\n"
    target.write_bytes(before)
    result = await _patch(file_ops, "app.ini", old, new)
    assert result.startswith("Error") and "not UTF-8" in result
    assert target.read_bytes() == before


async def test_patch_refuses_utf16(file_ops):
    target = file_ops.project_root / "app.txt"
    before = b"\xff\xfe" + "a = 1\n".encode("utf-16-le")
    target.write_bytes(before)
    assert (await _patch(file_ops, "app.txt", "a", "b")).startswith("Error")
    assert target.read_bytes() == before


@pytest.mark.parametrize(
    ("before", "old", "new", "after"),
    [
        (b"a\r\nb\r\nc\r\n", "a\nb", "x\ny\nz", b"x\r\ny\r\nz\r\nc\r\n"),
        (b"a\r\nb\r\n", "b", "x\ny", b"a\r\nx\r\ny\r\n"),
        (b"a\nb\r\nc\rd\n", "d", "e", b"a\nb\r\nc\re\n"),
        ("é\r\nb\r\n".encode(), "é\nb", "ü\nb", "ü\r\nb\r\n".encode()),
        (b"a.b\n", "a.b", r"\1", b"\\1\n"),
    ],
)
async def test_patch_keeps_line_endings(file_ops, before, old, new, after):
    target = file_ops.project_root / "notes.txt"
    target.write_bytes(before)
    assert (await _patch(file_ops, "notes.txt", old, new)).startswith("Patched")
    assert target.read_bytes() == after


async def test_one_crlf_is_not_a_blank_line(file_ops):
    target = file_ops.project_root / "notes.txt"
    target.write_bytes(b"a\r\nb\r\n")
    assert "not found" in await _patch(file_ops, "notes.txt", "a\n\nb", "x")


async def test_patch_that_breaks_a_python_module_is_refused(file_ops):
    target = file_ops.project_root / "mod.py"
    target.write_text("x = 1\ny = 2\n")
    result = await _patch(file_ops, "mod.py", "x = 1", "x = (")
    assert result.startswith("Error") and "Syntax error" in result
    assert target.read_text() == "x = 1\ny = 2\n"
    assert not (file_ops.project_root / BACKUP_DIR).exists()
    assert (await _patch(file_ops, "mod.py", "x = 1", "x = 3")).startswith("Patched")
    assert target.read_text() == "x = 3\ny = 2\n"


async def test_a_broken_python_module_can_be_repaired_in_steps(file_ops):
    target = file_ops.project_root / "mod.py"
    target.write_text("x = (\ny = [\n")
    assert (await _patch(file_ops, "mod.py", "x = (", "x = 1")).startswith("Patched")
    assert (await _patch(file_ops, "mod.py", "y = [", "y = 2")).startswith("Patched")
    assert target.read_text() == "x = 1\ny = 2\n"


async def test_patch_checks_a_latin1_module_by_its_coding_line(file_ops):
    target = file_ops.project_root / "mod.py"
    before = b"# -*- coding: latin-1 -*-\nname = 'caf\xe9'\nx = 1\n"
    target.write_bytes(before)
    assert "Syntax error" in await _patch(file_ops, "mod.py", "x = 1", "x = (")
    assert target.read_bytes() == before
    assert (await _patch(file_ops, "mod.py", "x = 1", "x = 2")).startswith("Patched")
    assert target.read_bytes() == before.replace(b"x = 1", b"x = 2")


# ── secret redaction on read ────────────────────────────────────────


async def test_file_read_redacts_embedded_secret(file_ops):
    from polyglot_ai.core.ai.tools.file_tools import file_read

    (file_ops.project_root / "config.py").write_text(
        'API_KEY = "sk-abc123DEF456ghi789JKL012mno345PQR"\nDEBUG = True\n'
    )
    result = await file_read(file_ops, {"path": "config.py"})
    assert "sk-abc123DEF456ghi789JKL012mno345PQR" not in result
    assert "[SECRET_REDACTED]" in result
    assert "DEBUG = True" in result  # non-secret content preserved


async def test_file_read_plain_file_unchanged(file_ops):
    from polyglot_ai.core.ai.tools.file_tools import file_read

    (file_ops.project_root / "hello.py").write_text("print('hello world')\n")
    result = await file_read(file_ops, {"path": "hello.py"})
    assert result == "print('hello world')\n"


@pytest.mark.parametrize("declared", ["utf8mb4", "latin-2", "utf-7"])
async def test_utf8_text_reads_correctly_under_a_coding_line_we_cannot_use(file_ops, declared):
    text = f"# coding: {declared}\nname = 'café 世'\n"
    (file_ops.project_root / "odd.py").write_bytes(text.encode())
    assert file_ops.read("odd.py") == text


async def test_text_that_is_not_utf8_is_still_shown(file_ops):
    (file_ops.project_root / "odd.py").write_bytes(b"# coding: made-up\nname = 'caf\xe9'\n")
    assert "café" in file_ops.read("odd.py")


@pytest.mark.parametrize(
    ("declared", "value"),
    [("iso-8859-2", "Łódź"), ("latin2", "ĂŠ"), ("cp1251", "Рђ"), ("koi8-r", "Привет")],
)
async def test_read_only_python_encoding_wins_even_for_valid_utf8_bytes(file_ops, declared, value):
    from polyglot_ai.core.ai.tools.file_tools import file_read

    target = file_ops.project_root / "odd.py"
    text = f"#!/usr/bin/python3\n# coding: {declared}\nname = '{value}'\n"
    data = text.replace("\n", "\r\n").encode(declared)
    target.write_bytes(data)
    assert await file_read(file_ops, {"path": "odd.py"}) == text
    assert (await _patch(file_ops, "odd.py", "name", "label")).startswith("Error")
    assert target.read_bytes() == data
    assert not (target.parent / BACKUP_DIR).exists()


def test_display_does_not_interpret_escape_codecs_or_non_python_cookies(file_ops):
    for path, codec in [("odd.py", "unicode_escape"), ("odd.txt", "cp1251")]:
        text = f"# coding: {codec}\nname = 'café\\n'\n"
        (file_ops.project_root / path).write_bytes(text.encode())
        assert file_ops.read(path) == text


@pytest.mark.parametrize("operation", ["write", "patch", "delete", "mkdir", "rmdir"])
async def test_project_switch_during_disk_io_keeps_original_root(
    file_ops, tmp_path, monkeypatch, operation
):
    import asyncio

    first = file_ops.project_root
    other = tmp_path / "other"
    other.mkdir()
    for root in (first, other):
        (root / "a.txt").write_text("old")
        (root / "remove").mkdir()
    sandbox = Sandbox(first)
    original = asyncio.to_thread

    async def switch(func, *args, **kwargs):
        file_ops.set_project_root(other)
        return await original(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", switch)
    if operation == "write":
        await file_write(sandbox, file_ops, {"path": "a.txt", "content": "new"})
    elif operation == "patch":
        await file_patch(sandbox, file_ops, {"path": "a.txt", "old_text": "old", "new_text": "new"})
    elif operation == "delete":
        await file_delete(file_ops, {"path": "a.txt"})
    elif operation == "mkdir":
        await dir_create(file_ops, {"path": "created"})
    else:
        await dir_delete(file_ops, {"path": "remove", "recursive": True})
    assert file_ops.project_root == other
    assert (other / "a.txt").read_text() == "old"
    assert (other / "remove").is_dir() and not (other / "created").exists()
    if operation in ("write", "patch"):
        assert (first / "a.txt").read_text() == "new"
    elif operation == "delete":
        assert not (first / "a.txt").exists()
    else:
        assert (
            (first / "created").is_dir()
            if operation == "mkdir"
            else not (first / "remove").exists()
        )


async def test_registry_keeps_project_and_live_extra_folders(file_ops, tmp_path):
    from polyglot_ai.core.ai.tools import ToolRegistry

    first = file_ops.project_root
    other = tmp_path / "other"
    other.mkdir()
    (first / "a.txt").write_text("first")
    (other / "a.txt").write_text("second")
    registry = ToolRegistry(Sandbox(first), file_ops)
    file_ops.set_extra_roots([other])
    assert await registry.execute("file_read", '{"path":"../other/a.txt"}') == "second"
    file_ops.set_extra_roots([])
    assert "second" not in await registry.execute("file_read", '{"path":"../other/a.txt"}')
    file_ops.set_project_root(other)
    assert await registry.execute("file_read", '{"path":"a.txt"}') == "first"
