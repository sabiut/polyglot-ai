"""End-to-end smoke tests: the AI's database and file tools, as chat calls them.

Every call goes through ``ToolRegistry.execute`` with JSON arguments, to the
real database manager and file operations. Results are checked on disk, not
only in the tool's reply. All data is temporary.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from polyglot_ai.core import db_explorer
from polyglot_ai.core.ai.code_applier import BACKUP_DIR
from polyglot_ai.core.ai.tools import ToolRegistry
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.file_ops import FileOperations
from polyglot_ai.core.sandbox import Sandbox

HIDDEN_DELETE = "SELECT '/*'; DELETE FROM notes -- */"


@pytest.fixture
def project(tmp_path):
    root = tmp_path.resolve() / "project"
    root.mkdir()
    return root


@pytest.fixture
def call(project):
    ops = FileOperations(EventBus())
    ops.set_project_root(project)
    registry = ToolRegistry(Sandbox(project), ops)

    async def run(tool: str, **args) -> str:
        return await registry.execute(tool, json.dumps(args))

    return run


async def test_database_workflow(call, tmp_path, monkeypatch):
    path = tmp_path / "smoke.db"

    def on_disk() -> list[tuple]:
        with closing(sqlite3.connect(path)) as db:
            return db.execute("SELECT id, body FROM notes").fetchall()

    manager = db_explorer.DatabaseManager()
    monkeypatch.setattr(db_explorer, "_global_db_manager", manager)
    await manager.add_connection("writable", "sqlite", str(path), read_only=False)
    try:
        # Create, read and update a record.
        await call(
            "db_execute",
            connection="writable",
            sql="CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)",
        )
        await call(
            "db_execute", connection="writable", sql="INSERT INTO notes VALUES (1, 'smoke-first')"
        )
        read = await call("db_query", connection="writable", sql="SELECT body FROM notes")
        assert "returned 1 row" in read and "smoke-first" in read
        await call(
            "db_execute",
            connection="writable",
            sql="UPDATE notes SET body = 'smoke-second' WHERE id = 1",
        )
        assert on_disk() == [(1, "smoke-second")]

        # db_query can't write, openly or hidden, even on a writable connection.
        for sql in ("DELETE FROM notes", HIDDEN_DELETE):
            refused = await call("db_query", connection="writable", sql=sql)
            assert "Only read-only queries are allowed" in refused
        assert on_disk() == [(1, "smoke-second")]

        # A read-only connection refuses db_execute too, and still reads.
        await manager.add_connection("guarded", "sqlite", str(path), read_only=True)
        for sql in ("DELETE FROM notes", HIDDEN_DELETE):
            refused = await call("db_execute", connection="guarded", sql=sql)
            assert "read-only" in refused
        read = await call(
            "db_query",
            connection="guarded",
            sql="SELECT body, '/* text */' AS mark FROM notes -- it's a read",
        )
        assert "returned 1 row" in read and "smoke-second" in read
        assert on_disk() == [(1, "smoke-second")]

        # Delete it; the read has to succeed before its absence means anything.
        await call("db_execute", connection="writable", sql="DELETE FROM notes WHERE id = 1")
        read = await call("db_query", connection="writable", sql="SELECT COUNT(*) AS n FROM notes")
        assert "returned 1 row" in read and '"n": "0"' in read
        assert on_disk() == []
    finally:
        await manager.disconnect_all()


async def test_file_workflow(call, project):
    # An ordinary file: create, read, patch and overwrite, with backups.
    created = await call("file_write", path="notes.txt", content="one\n")
    assert created.startswith("Successfully")
    assert await call("file_read", path="notes.txt") == "one\n"
    patched = await call("file_patch", path="notes.txt", old_text="one", new_text="two")
    assert patched.startswith("Patched")
    assert (project / "notes.txt").read_text() == "two\n"
    written = await call("file_write", path="notes.txt", content="three\n")
    assert written.startswith("Successfully")
    assert (project / "notes.txt").read_text() == "three\n"
    assert list((project / BACKUP_DIR).glob("notes.txt.*.bak"))

    # A secret file: refused with a message, unchanged, and never copied.
    (project / ".env").write_text("VALUE=old\n")
    for refused in (
        await call("file_write", path=".env", content="VALUE=new\n"),
        await call("file_patch", path=".env", old_text="old", new_text="new"),
    ):
        assert refused.startswith("Error: Cannot write to hidden file")
    assert (project / ".env").read_text() == "VALUE=old\n"
    copies = [p for p in (project / BACKUP_DIR).rglob("*") if p.is_file()]
    assert all("VALUE=old" not in copy.read_text() for copy in copies)
