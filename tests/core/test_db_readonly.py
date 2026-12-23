"""Tests for SQL read-only detection.

The auto-approve gate for ``db_query`` runs every statement through
``is_readonly_query`` first. False negatives (a write that looks
read-only) are catastrophic; false positives (a SELECT marked as a
write) only cost an extra approval click. These tests pin both
directions so neither slips during refactors.
"""

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from polyglot_ai.core.ai.tools import ToolRegistry, db_tools
from polyglot_ai.core.ai.tools.db_tools import is_readonly_query
from polyglot_ai.core.db_explorer import DatabaseConnection
from polyglot_ai.core.sandbox import Sandbox


class TestIsReadOnlyQuery:
    # ── True read-only ─────────────────────────────────────────────

    def test_simple_select_is_readonly(self):
        assert is_readonly_query("SELECT * FROM users") is True

    def test_select_with_trailing_semicolon_is_readonly(self):
        assert is_readonly_query("SELECT 1;") is True

    def test_pure_cte_select_is_readonly(self):
        sql = "WITH u AS (SELECT id FROM users) SELECT * FROM u"
        assert is_readonly_query(sql) is True

    def test_keyword_inside_string_literal_does_not_trigger(self):
        # The historical concern: a write keyword embedded in a
        # string literal must not be flagged as a write.
        for sql in (
            "SELECT 'DROP TABLE foo' AS msg",
            "SELECT '\"; DROP TABLE users--' AS x",
            'SELECT "DROP" FROM t',
            "SELECT 'a''DELETE FROM b' AS y",
        ):
            assert is_readonly_query(sql) is True, sql

    def test_keyword_inside_block_comment_does_not_trigger(self):
        assert is_readonly_query("SELECT 1 /* DELETE FROM users */") is True

    def test_keyword_inside_line_comment_does_not_trigger(self):
        assert is_readonly_query("SELECT 1 -- DROP TABLE x") is True

    # ── True writes ────────────────────────────────────────────────

    def test_insert_is_write(self):
        assert is_readonly_query("INSERT INTO users (id) VALUES (1)") is False

    def test_update_is_write(self):
        assert is_readonly_query("UPDATE users SET name = 'x'") is False

    def test_delete_is_write(self):
        assert is_readonly_query("DELETE FROM users") is False

    def test_data_modifying_cte_is_write(self):
        # Postgres allows writes inside CTEs — must not be auto-approved.
        sql = "WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x"
        assert is_readonly_query(sql) is False

    def test_stacked_statements_are_rejected(self):
        # Multi-statement injection — even if both halves look safe.
        sql = "SELECT 1; SELECT 2"
        assert is_readonly_query(sql) is False

    def test_empty_query_is_not_readonly(self):
        assert is_readonly_query("") is False
        assert is_readonly_query("   ") is False


class TestMarkersInsideTheOtherKind:
    """A comment marker in a string is text, and so is a quote in a comment."""

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT '/*'; DELETE FROM users -- */",
            'SELECT "/*"; DELETE FROM users -- */',
            "SELECT `/*`; DELETE FROM users -- */",
            "SELECT '/*' INTO backup_users FROM users -- */",
            "SELECT 1 -- /*\n; DELETE FROM users -- */",
            "SELECT 1 -- '\n; DELETE FROM users -- '",
            "SELECT 1 /* ' */; DELETE FROM users -- '",
        ],
    )
    def test_a_hidden_write_is_found(self, sql):
        assert is_readonly_query(sql) is False

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT '/*' AS a, '*/' AS b",
            "SELECT '/* DELETE */ -- DROP' AS a -- it's fine",
            "SELECT 1 /* it's a DELETE */ + 2",
            "-- don't DROP\nSELECT 1",
        ],
    )
    def test_reads_stay_reads(self, sql):
        assert is_readonly_query(sql) is True


@pytest.mark.parametrize(
    "sql",
    ["DELETE FROM users", "SELECT '/*'; DELETE FROM users -- */"],
    ids=["plain", "hidden"],
)
async def test_db_query_cannot_write_to_a_read_only_connection(tmp_path, monkeypatch, sql):
    path = tmp_path / "app.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE users (id INTEGER)")
        db.execute("INSERT INTO users VALUES (1)")
        db.commit()
    conn = DatabaseConnection("app", "sqlite", str(path), read_only=True)
    manager = SimpleNamespace(get_connection=lambda _name: conn, connection_names=["app"])
    monkeypatch.setattr(db_tools, "get_global_db_manager", lambda: manager)
    try:
        refused = await db_tools.db_query({"connection": "app", "sql": sql})
        rows = await db_tools.db_query({"connection": "app", "sql": "SELECT id FROM users"})
    finally:
        await conn.disconnect()
    assert "is read-only" in refused
    assert "returned 1 row" in rows


async def test_the_registry_refuses_a_hidden_write_on_a_writable_connection(tmp_path, monkeypatch):
    def no_connection():
        raise AssertionError("the query reached the database")

    monkeypatch.setattr(db_tools, "get_global_db_manager", no_connection)
    result = await ToolRegistry(Sandbox(tmp_path), None).execute(
        "db_query",
        json.dumps({"connection": "app", "sql": "SELECT '/*'; DELETE FROM users -- */"}),
    )
    assert "Only read-only queries are allowed" in result


class TestQuotingOfOneEngine:
    """Syntax only some engines have must not hide a write from the check."""

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT 1 AS ['] INTO t FROM users --'",
            r"""SELECT '\'' INTO OUTFILE "/tmp/x" -- '""",
            "SELECT 1 /*! INTO OUTFILE '/tmp/x' */",
            "SELECT 1 # '\n INTO OUTFILE \"/tmp/x\" -- '",
            "SELECT $$'$$ AS a INTO t --'",
            "SELECT $q$'$q$ AS a INTO t --'",
            "SELECT 1 AS a /* /* */ ' */ INTO t --'",
            r"SELECT E'\'' AS a INTO t --'",
            "SELECT 1 AS a -- x\r INTO t",
            "SELECT 1 AS a$$ INTO t --$$",
            "SELECT 5--'1' INTO OUTFILE '/tmp/x'",
            "SELECT 1 /*!50000INTO OUTFILE '/tmp/x' */",
            "SELECT q'[']' INTO t FROM dual --'",
        ],
        ids=[
            "mssql-brackets",
            "mysql-backslash",
            "mysql-versioned-comment",
            "mysql-hash-comment",
            "pg-dollar-quote",
            "pg-tagged-dollar-quote",
            "pg-nested-comment",
            "pg-escape-string",
            "pg-carriage-return",
            "pg-dollars-in-a-name",
            "mysql-dashes-without-a-space",
            "mysql-versioned-comment-with-number",
            "oracle-q-quote",
        ],
    )
    def test_a_hidden_write_is_found(self, sql):
        assert is_readonly_query(sql) is False

    @pytest.mark.parametrize(
        "sql",
        [
            r"SELECT * FROM files WHERE path = 'C:\temp'",
            "SELECT [it's] FROM [dbo].[Orders]",
            "SELECT data #>> '{a,b}' FROM docs",
            "SELECT $$it's fine$$ AS a",
            "SELECT ARRAY['a', 'b']",
        ],
    )
    def test_reads_stay_reads(self, sql):
        assert is_readonly_query(sql) is True


class TestPragma:
    def test_pragma_query_form_is_readonly(self):
        assert is_readonly_query("PRAGMA foreign_keys") is True
        assert is_readonly_query("PRAGMA database_list") is True

    def test_pragma_function_form_conservatively_needs_approval(self):
        # ``PRAGMA table_info(users)`` is genuinely read-only, but the
        # conservative '(' rule marks it non-readonly. That only costs an
        # extra approval click — the safe direction to err in.
        assert is_readonly_query("PRAGMA table_info(users)") is False

    def test_pragma_assignment_is_write(self):
        assert is_readonly_query("PRAGMA journal_mode=WAL") is False
        assert is_readonly_query("PRAGMA foreign_keys=OFF") is False
        assert is_readonly_query("PRAGMA writable_schema=ON") is False

    def test_pragma_assignment_with_spaces_is_write(self):
        assert is_readonly_query("PRAGMA journal_mode = DELETE") is False


class TestStatementsThatOnlyLookLikeReads:
    """Found when adding SQL Server: each starts with SELECT, none is a read."""

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT * INTO backup_users FROM users",  # creates a table (SQL Server, PostgreSQL)
            "SELECT * FROM users INTO OUTFILE '/tmp/users.csv'",  # writes a server file (MySQL)
            "SELECT * FROM OPENROWSET(BULK 'C:\\secrets.txt', SINGLE_CLOB) AS x",
            "SELECT * FROM OPENQUERY(other_server, 'DELETE FROM t')",
            "SELECT * FROM OPENDATASOURCE('SQLNCLI', 'Data Source=x').db.dbo.t",
        ],
    )
    def test_not_read_only(self, sql):
        assert not is_readonly_query(sql)

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT TOP 5 * FROM [dbo].[Orders] WHERE note = 'put it into the box'",
            "SELECT name FROM sys.tables",
            "SELECT * FROM v$session",
            "SELECT 1 FROM dual",
            'SELECT * FROM "USERS" FETCH FIRST 100 ROWS ONLY',
        ],
    )
    def test_ordinary_sql_server_and_oracle_reads(self, sql):
        assert is_readonly_query(sql)
