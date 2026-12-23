"""Database AI tools — let the AI query database schemas and data."""

from __future__ import annotations

import json
import logging
import re

from polyglot_ai.core.db_explorer import get_global_db_manager

logger = logging.getLogger(__name__)


def _sanitize_db_error(err: Exception) -> str:
    """Strip connection strings, credentials, and internal paths from DB errors.

    Database drivers often embed DSN strings, usernames, passwords, or
    host:port in their exception messages. We scrub known patterns and
    truncate the message to prevent leaking internals to the AI.
    """
    msg = str(err)
    # Strip anything that looks like a connection URI
    msg = re.sub(
        r"(mysql|postgres|postgresql|sqlite|mssql|oracle|mongodb)(\+\w+)?://[^\s'\"]+",
        r"\1://***",
        msg,
        flags=re.IGNORECASE,
    )
    # Strip host:port patterns after @ (user:pass@host:port)
    msg = re.sub(r"@[\w.\-]+:\d+", "@***:***", msg)
    # Strip password= fragments
    msg = re.sub(r"password\s*=\s*\S+", "password=***", msg, flags=re.IGNORECASE)
    # Truncate to avoid dumping multi-line driver tracebacks
    if len(msg) > 300:
        msg = msg[:300] + "... (truncated)"
    return msg


# SQL statements that are read-only and safe to auto-approve.
# Note: WITH is intentionally NOT in this list because Postgres supports
# data-modifying CTEs (WITH x AS (DELETE FROM t RETURNING *) SELECT ...).
# WITH is handled specially after confirming no write keywords appear.
_READONLY_PREFIXES = ("SELECT", "SHOW", "DESCRIBE", "DESC", "EXPLAIN", "PRAGMA", "VALUES")

# Any of these tokens outside of string literals means the query is a write.
# Matched as whole words only.
_WRITE_KEYWORDS = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "ALTER",
    "CREATE",
    "TRUNCATE",
    "REPLACE",
    "GRANT",
    "REVOKE",
    "MERGE",
    "CALL",
    "EXEC",
    "EXECUTE",
    "ATTACH",
    "DETACH",
    "VACUUM",
    "REINDEX",
    "COPY",
    "LOCK",
    "COMMIT",
    "ROLLBACK",
    "SAVEPOINT",
    "SET",
    "RESET",
    "LOAD",
    "UNLOAD",
    # ``SELECT … INTO new_table`` creates a table (SQL Server, PostgreSQL);
    # ``SELECT … INTO OUTFILE`` writes a file on the server (MySQL).
    "INTO",
    # SQL Server: read files on the server or query another server.
    "OPENROWSET",
    "OPENDATASOURCE",
    "OPENQUERY",
)

_WRITE_KEYWORD_RE = re.compile(
    r"\b(" + "|".join(_WRITE_KEYWORDS) + r")\b",
    re.IGNORECASE,
)

# Quoted text and comments, whose contents must not trigger the write-keyword
# check. Engines disagree on what counts: ``[']`` is a name in SQL Server but
# opens a string in PostgreSQL. So there is one pattern per engine.
_SINGLE = r"'(?:''|[^'])*'"
_DOUBLE = r"\"(?:\"\"|[^\"])*\""
_BACKTICK = r"`(?:``|[^`])*`"
_BLOCK = r"/\*.*?\*/"
_NESTED_BLOCK = r"(?P<nested>/\*)"  # _comment_end finds where it closes
_LINE = r"--[^\n]*"


def _syntax(quoted: tuple[str, ...], comments: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile(f"(?P<quoted>{'|'.join(quoted)})|{'|'.join(comments)}", re.DOTALL)


_SYNTAXES = (
    # SQLite
    _syntax((_SINGLE, _DOUBLE, _BACKTICK, r"\[[^\]]*\]"), (_BLOCK, _LINE)),
    # SQL Server
    _syntax((_SINGLE, _DOUBLE, r"\[(?:\]\]|[^\]])*\]"), (_NESTED_BLOCK, _LINE)),
    # PostgreSQL: E'\'' and $tag$...$tag$ strings; \r also ends a line comment.
    _syntax(
        (
            r"(?<![\w$])[eE]'(?:''|\\.|[^'\\])*'",
            _SINGLE,
            _DOUBLE,
            r"(?<![\w$])(?P<tag>\$(?:[^\W\d]\w*)?\$).*?(?P=tag)",
        ),
        (_NESTED_BLOCK, r"--[^\r\n]*"),
    ),
    # MySQL and MariaDB: backslash escapes, and ``--`` needs a space after it.
    # The contents of ``/*! ... */`` are run, so only its opening is removed.
    _syntax(
        (r"'(?:''|\\.|[^'\\])*'", r"\"(?:\"\"|\\.|[^\"\\])*\"", _BACKTICK),
        (r"/\*M?!\d*", _BLOCK, r"--(?=[\x00-\x20]|\Z)[^\n]*", r"\#[^\n]*"),
    ),
    # Oracle: q'[...]' strings
    _syntax(
        (
            r"(?<![\w$#])[nN]?[qQ]'(?:\[.*?\]|\{.*?\}|\(.*?\)|<.*?>"
            r"|(?P<delimiter>[^\s\[{(<]).*?(?P=delimiter))'",
            _SINGLE,
            _DOUBLE,
        ),
        (_BLOCK, _LINE),
    ),
)

_COMMENT_MARK_RE = re.compile(r"/\*|\*/")


def _comment_end(sql: str, start: int) -> int | None:
    """Where the nestable comment opening at *start* ends, if it does."""
    depth = 0
    for mark in _COMMENT_MARK_RE.finditer(sql, start):
        depth += 1 if mark[0] == "/*" else -1
        if depth == 0:
            return mark.end()
    return None


def _strip_comments_and_strings(sql: str, syntax: re.Pattern[str]) -> str:
    """Remove comments and quoted text, as one engine reads them.

    Both are matched in **one** left-to-right pass, so whichever opens
    first wins, as in the database's own parser. With a pass for each,
    a marker inside the other kind was taken for a real one: the ``/*``
    in ``SELECT '/*'; DELETE FROM users -- */`` is only text, but
    stripping block comments first hid the ``DELETE`` from the scan.
    """
    kept = []
    position = 0
    while match := syntax.search(sql, position):
        kept.append(sql[position : match.start()])
        kept.append("''" if match["quoted"] else " ")
        position = match.end()
        if "nested" in syntax.groupindex and match["nested"]:
            # Never closed: an error in the engine. Keep scanning its text.
            position = _comment_end(sql, match.start()) or position
    kept.append(sql[position:])
    return "".join(kept)


def is_readonly_query(sql: str) -> bool:
    """Check if a SQL query is read-only (safe to auto-approve).

    Rejects:
    - Empty queries
    - Multi-statement queries (anything with `;` followed by non-whitespace)
    - Queries containing any write keyword outside of string literals
    - Queries whose first non-comment token is not in _READONLY_PREFIXES
      (with a special allowance for pure SELECT-only CTEs starting with WITH)

    The engine isn't known here, so the query must pass as each supported
    engine would read it. Refusing an odd read is the safe mistake.
    """
    if not sql or not sql.strip():
        return False
    return all(
        _is_readonly_text(_strip_comments_and_strings(sql, syntax).strip()) for syntax in _SYNTAXES
    )


def _is_readonly_text(cleaned: str) -> bool:
    """The checks of :func:`is_readonly_query`, on SQL already stripped."""
    if not cleaned:
        return False

    # Reject stacked statements: any `;` followed by more non-whitespace content.
    # A single trailing semicolon is fine.
    stripped_trailing = cleaned.rstrip().rstrip(";").rstrip()
    if ";" in stripped_trailing:
        return False

    # Any write keyword outside string literals / comments is a write.
    if _WRITE_KEYWORD_RE.search(cleaned):
        return False

    # Check the first token is an allowed read-only keyword, or WITH
    # (which we now know contains no write keywords, so it's a SELECT CTE).
    upper = cleaned.upper().lstrip()
    if upper.startswith("WITH"):
        return True
    # PRAGMA is read-only only in its *query* form (``PRAGMA foreign_keys``).
    # The assignment forms mutate connection/database state —
    # ``PRAGMA journal_mode=WAL``, ``PRAGMA foreign_keys=OFF``,
    # ``PRAGMA writable_schema=ON`` (the last enables sqlite_master
    # tampering) — and most don't contain a _WRITE_KEYWORD to catch
    # them. Treat any PRAGMA that assigns a value ('=' or '(...)') as
    # a write.
    if upper.startswith("PRAGMA"):
        rest = cleaned[len("PRAGMA") :]
        if "=" in rest or "(" in rest:
            return False
    return upper.startswith(_READONLY_PREFIXES)


async def db_list_connections(args: dict) -> str:
    """List all available database connections."""
    mgr = get_global_db_manager()
    names = mgr.connection_names
    if not names:
        return "No database connections configured. Add one via the Database panel."

    lines = [f"Found {len(names)} connection(s):\n"]
    for name in names:
        conn = mgr.get_connection(name)
        if conn:
            lines.append(f"- {name} (type: {conn.db_type})")
    return "\n".join(lines)


async def db_get_schema(args: dict) -> str:
    """Get the schema (tables and columns) of a database."""
    conn_name = args.get("connection", "") or args.get("name", "")
    if not conn_name:
        return "Error: 'connection' name is required. Use db_list_connections to see available connections."

    mgr = get_global_db_manager()
    conn = mgr.get_connection(conn_name)
    if not conn:
        return f"Error: Connection '{conn_name}' not found. Available: {', '.join(mgr.connection_names) or '(none)'}"

    try:
        ok, msg = await conn.ensure_connected()
        if not ok:
            return f"Error connecting to '{conn_name}': {msg}"
    except Exception as e:
        return f"Error: {_sanitize_db_error(e)}"

    try:
        tables = await conn.get_schema()
    except Exception as e:
        return f"Error getting schema: {_sanitize_db_error(e)}"

    if not tables:
        return f"Database '{conn_name}' has no tables."

    lines = [f"Database '{conn_name}' has {len(tables)} table(s):\n"]
    for table in tables:
        lines.append(f"\n## {table.name}")
        for col in table.columns:
            pk = " [PK]" if col.primary_key else ""
            nn = "" if col.nullable else " NOT NULL"
            lines.append(f"  - {col.name}: {col.data_type}{nn}{pk}")
    return "\n".join(lines)


async def db_query(args: dict) -> str:
    """Execute a SQL query against a database connection."""
    conn_name = args.get("connection", "") or args.get("name", "")
    sql = args.get("sql", "") or args.get("query", "")
    max_rows = args.get("max_rows", 100)

    if not conn_name:
        return "Error: 'connection' name is required."
    if not sql:
        return "Error: 'sql' query is required."

    if not isinstance(max_rows, int):
        try:
            max_rows = int(max_rows)
        except (ValueError, TypeError):
            max_rows = 100

    mgr = get_global_db_manager()
    conn = mgr.get_connection(conn_name)
    if not conn:
        return f"Error: Connection '{conn_name}' not found. Available: {', '.join(mgr.connection_names) or '(none)'}"

    try:
        ok, msg = await conn.ensure_connected()
        if not ok:
            return f"Error connecting: {msg}"
    except Exception as e:
        return f"Error: {_sanitize_db_error(e)}"

    try:
        result = await conn.execute_query(sql, max_rows=max_rows)
    except Exception as e:
        return f"Query error: {_sanitize_db_error(e)}"

    if result.error:
        return f"Query error: {result.error}"

    # Non-SELECT result
    if not result.columns:
        affected = result.affected_rows
        if affected is not None:
            return f"Query OK. {affected} row(s) affected."
        return "Query OK."

    # Format as readable table
    if not result.rows:
        return f"Query returned 0 rows. Columns: {', '.join(result.columns)}"

    # Build output
    lines = [f"Query returned {result.row_count} row(s) in {result.execution_time:.3f}s\n"]
    lines.append("Columns: " + ", ".join(result.columns))
    lines.append("")

    # Return first N rows as JSON for clarity
    display_rows = result.rows[:50]
    for i, row in enumerate(display_rows, 1):
        row_data = {
            col: (str(val) if val is not None else None) for col, val in zip(result.columns, row)
        }
        lines.append(f"Row {i}: {json.dumps(row_data, default=str)}")

    if len(result.rows) > 50:
        lines.append(f"\n... ({len(result.rows) - 50} more rows not shown)")

    return "\n".join(lines)


async def db_execute(args: dict) -> str:
    """Execute a write SQL statement (INSERT/UPDATE/DELETE/DDL). Requires approval."""
    conn_name = args.get("connection", "") or args.get("name", "")
    sql = args.get("sql", "") or args.get("query", "")

    if not conn_name:
        return "Error: 'connection' name is required."
    if not sql:
        return "Error: 'sql' statement is required."

    mgr = get_global_db_manager()
    conn = mgr.get_connection(conn_name)
    if not conn:
        return f"Error: Connection '{conn_name}' not found. Available: {', '.join(mgr.connection_names) or '(none)'}"

    if conn.read_only:
        return (
            f"Error: Connection '{conn_name}' is read-only. "
            "Enable write access in the Database panel to run write statements."
        )

    try:
        ok, msg = await conn.ensure_connected()
        if not ok:
            return f"Error connecting: {msg}"
    except Exception as e:
        return f"Error: {_sanitize_db_error(e)}"

    try:
        result = await conn.execute_query(sql)
    except Exception as e:
        return f"Statement error: {_sanitize_db_error(e)}"

    if result.error:
        return f"Statement error: {result.error}"

    affected = result.affected_rows
    if affected is not None:
        return f"Statement executed. {affected} row(s) affected."
    return "Statement executed successfully."
