"""Async SQLite database with schema migrations."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from functools import wraps
import hashlib
import json
import logging
from pathlib import Path

import aiosqlite

logger = logging.getLogger(__name__)

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    title      TEXT NOT NULL,
    model      TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role            TEXT NOT NULL CHECK(role IN ('system','user','assistant','tool')),
    content         TEXT,
    tool_calls      TEXT,
    tool_call_id    TEXT,
    model           TEXT,
    tokens_in       INTEGER,
    tokens_out      INTEGER,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp  TEXT NOT NULL DEFAULT (datetime('now')),
    event_type TEXT NOT NULL,
    detail     TEXT
);
"""

SCHEMA_V2_SQL = """
CREATE TABLE IF NOT EXISTS attachments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id      INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    filename        TEXT NOT NULL,
    mime_type       TEXT NOT NULL,
    file_path       TEXT,
    file_size       INTEGER,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_attachments_msg ON attachments(message_id);
"""

SCHEMA_V3_SQL = """
CREATE TABLE IF NOT EXISTS prompt_templates (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    content     TEXT NOT NULL,
    category    TEXT NOT NULL DEFAULT 'custom',
    is_builtin  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# The model's notes on a long task in a conversation (see
# ``core.ai.task_memory``). One row per conversation, gone with it.
SCHEMA_V7_SQL = """
CREATE TABLE IF NOT EXISTS task_notes (
    conversation_id INTEGER PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
    task            TEXT NOT NULL,
    content         TEXT NOT NULL,
    covers          INTEGER NOT NULL,
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# A review loop's state (``core.review.loop.LoopState`` as JSON), so a
# loop that stopped can be resumed. One per conversation, gone with it.
SCHEMA_V9_SQL = """
CREATE TABLE IF NOT EXISTS review_loops (
    conversation_id INTEGER PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
    state           TEXT NOT NULL,
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# Reviews of pull requests (``core.review.pr.models.PrReview`` as JSON).
# Found again by repository and number; gone with their conversation.
SCHEMA_V11_SQL = """
CREATE TABLE IF NOT EXISTS pr_reviews (
    id              TEXT PRIMARY KEY,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    repository      TEXT NOT NULL,
    number          INTEGER NOT NULL,
    head            TEXT NOT NULL,
    state           TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_pr_reviews_pr ON pr_reviews(repository, number);
CREATE INDEX IF NOT EXISTS idx_pr_reviews_conversation ON pr_reviews(conversation_id);
"""

# Latest schema version
LATEST_VERSION = 37


def _serialized(method):
    """Keep unrelated tasks out of a transaction on the shared SQLite connection."""

    @wraps(method)
    async def run(self, *args, **kwargs):
        async with self._access():
            return await method(self, *args, **kwargs)

    return run


class Database:
    """Async SQLite database wrapper with migration support."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._access_lock = asyncio.Lock()
        self._access_owner = None
        self._batch = False

    @asynccontextmanager
    async def _access(self):
        task = asyncio.current_task()
        if task is self._access_owner:
            yield
            return
        async with self._access_lock:
            self._access_owner = task
            try:
                yield
            except BaseException:
                # Even a failed standalone INSERT can start a transaction.
                # Recover before the next task can acquire this connection.
                # Cancellation stops the waiter, not aiosqlite's worker. Queue
                # rollback behind any outstanding statement even if BEGIN
                # hasn't finished yet. Keep ownership through repeated Stop.
                if self._conn is not None:
                    rollback = asyncio.create_task(self._conn.rollback())
                    while not rollback.done():
                        try:
                            await asyncio.shield(rollback)
                        except asyncio.CancelledError:
                            continue
                    rollback.result()
                raise
            finally:
                self._access_owner = None

    @asynccontextmanager
    async def message_batch(self):
        """Commit a chat and its new messages together, including tool results."""
        async with self._access():
            if self._conn is None or self._batch:
                raise RuntimeError("Cannot start a message transaction")
            self._batch = True
            try:
                await self._conn.execute("BEGIN")
                yield
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise
            finally:
                self._batch = False

    async def init(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self._db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        await self._run_migrations()

    async def _run_migrations(self) -> None:
        if self._conn is None:
            raise RuntimeError("Database not initialised — call await db.init() first")
        current = await self._get_version()

        # Each migration is an explicit function for clarity and maintainability
        migration_steps = {
            1: self._migrate_v1,
            2: self._migrate_v2,
            3: self._migrate_v3,
            4: self._migrate_v4,
            5: self._migrate_v5,
            6: self._migrate_v6,
            7: self._migrate_v7,
            8: self._migrate_v8,
            9: self._migrate_v9,
            10: self._migrate_v10,
            11: self._migrate_v11,
            12: self._migrate_v12,
            13: self._migrate_v13,
            14: self._reindex_publications,
            15: self._reindex_publications,
            16: self._reindex_publications,
            17: self._reindex_publications,
            18: self._reindex_publications,
            19: self._reindex_publications,
            20: self._reindex_publications,
            21: self._reindex_publications,
            22: self._reindex_publications,
            23: self._reindex_publications,
            24: self._reindex_publications,
            25: self._reindex_publications,
            26: self._reindex_publications,
            27: self._reindex_publications,
            28: self._reindex_publications,
            29: self._migrate_v29,
            30: self._migrate_v30,
            31: self._reindex_publications,
            32: self._reindex_publications,
            33: self._reindex_publications,
            34: self._reindex_publications,
            35: self._reindex_publications,
            36: self._reindex_publications,
            37: self._reindex_publications,
        }
        assert max(migration_steps) == LATEST_VERSION, (
            f"LATEST_VERSION ({LATEST_VERSION}) != max migration ({max(migration_steps)})"
        )

        for version in sorted(migration_steps):
            if version > current:
                logger.info("Running migration v%d", version)
                # Consecutive scanner upgrades need just one rebuild with current rules.
                if migration_steps[version] != migration_steps.get(version + 1):
                    await migration_steps[version]()
                await self._conn.execute(
                    "INSERT OR REPLACE INTO schema_version (version) VALUES (?)",
                    (version,),
                )
                await self._conn.commit()

    async def _migrate_v1(self) -> None:
        """Initial schema: settings, conversations, messages, audit_log."""
        await self._conn.executescript(SCHEMA_V1)

    # Pre-declared ALTER TABLE statements for migrations.
    # All identifiers are constants — no dynamic SQL construction needed.
    _V2_ALTERS = [
        (
            "conversations",
            "pinned",
            "ALTER TABLE conversations ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0",
        ),
        (
            "conversations",
            "archived",
            "ALTER TABLE conversations ADD COLUMN archived INTEGER NOT NULL DEFAULT 0",
        ),
    ]
    _V3_ALTERS = [
        (
            "conversations",
            "parent_conversation_id",
            "ALTER TABLE conversations ADD COLUMN parent_conversation_id INTEGER",
        ),
        (
            "conversations",
            "fork_point_message_id",
            "ALTER TABLE conversations ADD COLUMN fork_point_message_id INTEGER",
        ),
    ]
    _V4_ALTERS = [
        (
            "conversations",
            "category",
            "ALTER TABLE conversations ADD COLUMN category TEXT NOT NULL DEFAULT 'all'",
        ),
    ]
    _V5_ALTERS = [
        # ``reasoning_content`` carries the chain-of-thought emitted
        # by thinking-mode models (DeepSeek's deepseek-reasoner /
        # V4-pro). Stored on the assistant turn so it can be echoed
        # back to the API on the next request — DeepSeek rejects the
        # request otherwise. Nullable: only a few model families
        # populate it.
        (
            "messages",
            "reasoning_content",
            "ALTER TABLE messages ADD COLUMN reasoning_content TEXT",
        ),
    ]

    async def _migrate_v30(self) -> None:
        # Forks have no review loop from which to recover a previous location.
        if not await self._column_exists("attachments", "original_path"):
            await self._conn.execute("ALTER TABLE attachments ADD COLUMN original_path TEXT")

    async def _migrate_v29(self) -> None:
        # Older installations may have a partial schema. Never backfill a
        # digest from the current contents of a previously saved path.
        await self._conn.executescript(SCHEMA_V2_SQL)
        if not await self._column_exists("attachments", "sha256"):
            await self._conn.execute("ALTER TABLE attachments ADD COLUMN sha256 TEXT")

    async def _migrate_v2(self) -> None:
        """Add attachments table and conversation columns."""
        await self._conn.executescript(SCHEMA_V2_SQL)
        for table, column, stmt in self._V2_ALTERS:
            if not await self._column_exists(table, column):
                await self._conn.execute(stmt)

    async def _migrate_v3(self) -> None:
        """Add conversation branching columns and prompt templates table."""
        await self._conn.executescript(SCHEMA_V3_SQL)
        for table, column, stmt in self._V3_ALTERS:
            if not await self._column_exists(table, column):
                await self._conn.execute(stmt)

    async def _migrate_v4(self) -> None:
        """Add conversation category column for standalone chat mode."""
        for table, column, stmt in self._V4_ALTERS:
            if not await self._column_exists(table, column):
                await self._conn.execute(stmt)

    async def _migrate_v5(self) -> None:
        """Add reasoning_content column for thinking-mode models (DeepSeek R1, V4-pro)."""
        for table, column, stmt in self._V5_ALTERS:
            if not await self._column_exists(table, column):
                await self._conn.execute(stmt)

    # ``project_root`` scopes a conversation to the project folder that
    # was open when it started, so the history sidebar can show only
    # this project's chats. NULL = started with no project open (or
    # before this column existed); those show under every project.
    _V6_ALTERS = [
        (
            "conversations",
            "project_root",
            "ALTER TABLE conversations ADD COLUMN project_root TEXT",
        ),
    ]

    async def _migrate_v6(self) -> None:
        """Add conversations.project_root for per-project chat history."""
        for table, column, stmt in self._V6_ALTERS:
            if not await self._column_exists(table, column):
                await self._conn.execute(stmt)
        await self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_conversations_project ON conversations(project_root)"
        )

    async def _migrate_v7(self) -> None:
        """Add task_notes: the model's notes on a long task, per conversation."""
        await self._conn.executescript(SCHEMA_V7_SQL)

    async def _migrate_v9(self) -> None:
        """Add review_loops: a review loop's state, per conversation."""
        await self._conn.executescript(SCHEMA_V9_SQL)

    async def _migrate_v10(self) -> None:
        """Keep execution status separate from tool text across reloads and forks."""
        if not await self._column_exists("messages", "tool_status"):
            await self._conn.execute("ALTER TABLE messages ADD COLUMN tool_status TEXT")
        if not await self._column_exists("messages", "tool_exit"):
            await self._conn.execute("ALTER TABLE messages ADD COLUMN tool_exit INTEGER")

    async def _migrate_v11(self) -> None:
        """Add pr_reviews: reviews of pull requests."""
        await self._conn.executescript(SCHEMA_V11_SQL)

    async def _migrate_v12(self):
        """Keep outstanding publication checks independent of the active chat."""
        await self._conn.execute(
            "CREATE TABLE IF NOT EXISTS publication_blockers ("
            "request_key TEXT NOT NULL, head TEXT NOT NULL, origin INTEGER NOT NULL, "
            "problem TEXT NOT NULL, PRIMARY KEY(request_key, head, origin))"
        )

    async def _migrate_v13(self):
        """Keep only the evidence needed to retry a check after removing its chat."""
        if not await self._column_exists("publication_blockers", "recovery"):
            await self._conn.execute("ALTER TABLE publication_blockers ADD COLUMN recovery TEXT")

    async def _reindex_publications(self):
        """Rebuild the publication index, including unlinked branch pushes."""
        for row in await self.fetchall("SELECT conversation_id, state FROM review_loops"):
            await self._index_publication(row["conversation_id"], row["state"])

    async def _migrate_v8(self) -> None:
        """Message provenance and stable task identity. Never infer origin from a prefix."""
        if not await self._column_exists("messages", "origin"):
            await self._conn.execute(
                "ALTER TABLE messages ADD COLUMN origin TEXT NOT NULL DEFAULT 'user'"
            )
        if not await self._column_exists("messages", "task_id"):
            await self._conn.execute("ALTER TABLE messages ADD COLUMN task_id TEXT")
        await self._conn.execute(
            "UPDATE messages SET task_id = lower(hex(randomblob(16))) "
            "WHERE role = 'user' AND task_id IS NULL"
        )

        # A v7 note used the hash of the prompt alone. Only reconnect it
        # when exactly one opening message in this conversation matches.
        rows = await self.fetchall("SELECT conversation_id, task FROM task_notes")
        for row in rows:
            users = await self.fetchall(
                "SELECT task_id, content FROM messages WHERE conversation_id = ? AND role = 'user'",
                (row["conversation_id"],),
            )
            matches = []
            for user in users:
                raw = json.dumps(user["content"], ensure_ascii=False)
                if hashlib.sha256(raw.encode()).hexdigest()[:24] == row["task"]:
                    matches.append(user["task_id"])
            if len(matches) == 1:
                await self._conn.execute(
                    "UPDATE task_notes SET task = ? WHERE conversation_id = ?",
                    (matches[0], row["conversation_id"]),
                )

    # Tables and columns that may be referenced in _column_exists().
    # Only these identifiers are allowed in the PRAGMA query.
    _VALID_TABLES = frozenset(
        {
            "conversations",
            "messages",
            "attachments",
            "prompt_templates",
            "settings",
            "audit_log",
            "publication_blockers",
            "schema_version",
        }
    )
    _VALID_COLUMNS = frozenset(
        {
            "pinned",
            "archived",
            "parent_conversation_id",
            "fork_point_message_id",
            "category",
            "reasoning_content",
            "project_root",
            "origin",
            "task_id",
            "tool_status",
            "tool_exit",
            "recovery",
            "sha256",
            "original_path",
        }
    )

    async def _column_exists(self, table: str, column: str) -> bool:
        """Check if a column already exists in a table.

        Only accepts identifiers from the internal allowlist to prevent
        SQL injection if this method is ever called with external input.
        """
        if self._conn is None:
            raise RuntimeError("Database not initialised — call await db.init() first")
        if table not in self._VALID_TABLES:
            raise ValueError(f"Invalid table name: {table}")
        if column not in self._VALID_COLUMNS:
            raise ValueError(f"Invalid column name: {column}")
        cursor = await self._conn.execute(f"PRAGMA table_info({table})")
        rows = await cursor.fetchall()
        return any(row[1] == column for row in rows)

    async def _get_version(self) -> int:
        if self._conn is None:
            raise RuntimeError("Database not initialised — call await db.init() first")
        try:
            cursor = await self._conn.execute("SELECT MAX(version) FROM schema_version")
            row = await cursor.fetchone()
            return row[0] if row and row[0] else 0
        except aiosqlite.OperationalError:
            return 0

    # ── Internal SQL helpers ──────────────────────────────────────────
    # These accept raw SQL and MUST only be called with trusted,
    # hardcoded query strings — never with user/AI-generated SQL.
    # All callers must use parameterized placeholders (?) for values.

    @_serialized
    async def execute(self, sql: str, params: tuple = ()) -> aiosqlite.Cursor:
        """Execute a trusted SQL statement. Use parameterized queries only."""
        if self._conn is None:
            raise RuntimeError("Database not initialised — call await db.init() first")
        if not isinstance(params, tuple):
            raise TypeError("params must be a tuple — use (value,) for single values")
        cursor = await self._conn.execute(sql, params)
        if not self._batch:
            await self._conn.commit()
        return cursor

    @_serialized
    async def fetchone(self, sql: str, params: tuple = ()) -> dict | None:
        """Fetch one row from a trusted SQL query."""
        if self._conn is None:
            raise RuntimeError("Database not initialised — call await db.init() first")
        cursor = await self._conn.execute(sql, params)
        row = await cursor.fetchone()
        if row is None:
            return None
        return dict(row)

    @_serialized
    async def fetchall(self, sql: str, params: tuple = ()) -> list[dict]:
        """Fetch all rows from a trusted SQL query."""
        if self._conn is None:
            raise RuntimeError("Database not initialised — call await db.init() first")
        cursor = await self._conn.execute(sql, params)
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    @_serialized
    async def close(self) -> None:
        if self._conn:
            await self._conn.close()
            self._conn = None

    # Convenience methods for conversations and messages

    async def create_conversation(
        self,
        title: str,
        model: str,
        category: str = "all",
        project_root: str | None = None,
    ) -> int:
        cursor = await self.execute(
            "INSERT INTO conversations (title, model, category, project_root) VALUES (?, ?, ?, ?)",
            (title, model, category, project_root),
        )
        return cursor.lastrowid

    @staticmethod
    def _project_scope_clause(project_root: str | None) -> tuple[str, tuple]:
        """SQL fragment limiting rows to ``project_root`` plus unscoped chats.

        ``None`` means "all projects" — no restriction. Conversations
        with no project (standalone mode, or older than the column)
        always show, so scoping never hides history the user knows exists.
        """
        if project_root is None:
            return "", ()
        return "(project_root = ? OR project_root IS NULL)", (project_root,)

    async def list_conversations(
        self,
        category: str | None = None,
        project_root: str | None = None,
    ) -> list[dict]:
        clauses: list[str] = []
        params: list = []
        if category and category != "all":
            clauses.append("category = ?")
            params.append(category)
        scope_sql, scope_params = self._project_scope_clause(project_root)
        if scope_sql:
            clauses.append(scope_sql)
            params.extend(scope_params)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return await self.fetchall(
            f"SELECT * FROM conversations{where} ORDER BY updated_at DESC",
            tuple(params),
        )

    async def insert_message(
        self,
        conversation_id: int,
        role: str,
        content: str | None = None,
        tool_calls: list | None = None,
        tool_call_id: str | None = None,
        model: str | None = None,
        tokens_in: int | None = None,
        tokens_out: int | None = None,
        reasoning_content: str | None = None,
        origin: str = "user",
        task_id: str | None = None,
    ) -> int:
        tc_json = json.dumps(tool_calls) if tool_calls else None
        status = code = None
        if role == "tool":
            from polyglot_ai.core.ai.tool_results import stored_status

            status, code = stored_status(content)
        cursor = await self.execute(
            """INSERT INTO messages
               (conversation_id, role, content, tool_calls, tool_call_id,
                model, tokens_in, tokens_out, reasoning_content, origin, task_id, tool_status, tool_exit)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                conversation_id,
                role,
                content,
                tc_json,
                tool_call_id,
                model,
                tokens_in,
                tokens_out,
                reasoning_content,
                origin,
                task_id,
                status,
                code,
            ),
        )
        await self.execute(
            "UPDATE conversations SET updated_at = datetime('now') WHERE id = ?",
            (conversation_id,),
        )
        return cursor.lastrowid

    async def update_tool_calls(self, conversation_id: int, message_id: int, calls: list) -> None:
        await self.execute(
            "UPDATE messages SET tool_calls = ? WHERE conversation_id = ? AND id = ? AND role = 'assistant'",
            (json.dumps(calls), conversation_id, message_id),
        )

    async def get_messages(self, conversation_id: int) -> list[dict]:
        rows = await self.fetchall(
            "SELECT * FROM messages WHERE conversation_id = ? ORDER BY id",
            (conversation_id,),
        )
        attachments = await self._conversation_attachments(conversation_id, rows)
        for row in rows:
            for image in attachments.get(row["id"], ()):
                if image["sha256"] is not None:
                    row.setdefault("saved_images", []).append(
                        dict(
                            filename=image["filename"],
                            mime_type=image["mime_type"],
                            path=image["file_path"],
                            size=image["file_size"],
                            sha256=image["sha256"],
                            **(
                                {"original_path": image["original_path"]}
                                if image.get("original_path")
                                else {}
                            ),
                        )
                    )
            if row.get("tool_status") and row["role"] == "tool":
                from polyglot_ai.core.ai.tool_results import restore

                row["content"] = restore(row["content"], row["tool_status"], row["tool_exit"])
            if row.get("tool_calls"):
                row["tool_calls"] = json.loads(row["tool_calls"])
        return rows

    async def rename_conversation(self, conv_id: int, title: str) -> None:
        await self.execute(
            "UPDATE conversations SET title = ?, updated_at = datetime('now') WHERE id = ?",
            (title, conv_id),
        )

    async def set_conversation_model(self, conv_id: int, model: str) -> None:
        """Record the model a conversation is now using."""
        await self.execute("UPDATE conversations SET model = ? WHERE id = ?", (model, conv_id))

    async def get_review_loop(self, conv_id: int) -> str | None:
        """The saved state of the conversation's review loop, as JSON."""
        row = await self.fetchone(
            "SELECT state FROM review_loops WHERE conversation_id = ?", (conv_id,)
        )
        return row["state"] if row else None

    async def _index_publication(self, conv_id, state):
        from .review import published

        try:
            data = json.loads(state)
        except (ValueError, TypeError):
            return
        record = data.get("shipped") if isinstance(data, dict) else None
        if not isinstance(record, dict):
            return
        key = published.publication_key(record)
        if key and record.get("pr"):
            pending = published.publication_key(dict(record, pr=""))
            if pending and pending != key:
                await self._conn.execute(
                    "DELETE FROM publication_blockers WHERE request_key=? AND head=? AND origin=?",
                    (*pending, conv_id),
                )
        if not key:
            return
        if "excluded" not in record and isinstance(data.get("approved"), dict):
            if any(
                isinstance(v, list) and v and v[-1] == "withheld" for v in data["approved"].values()
            ):
                record["excluded"] = 1
        problem = published.blocker(record)
        if problem:
            recovery = None
            if (
                problem.startswith("Clean-copy")
                and published.outstanding(record)
                and record.get("snapshot_sha") == record.get("commit")
                and record.get("setup_check") == "checked"
                and data.get("project_key")
            ):
                plan = published.retry_plan(record)
                recovery = json.dumps(
                    [
                        data["project_key"],
                        plan,
                        published.retry_goals(record),
                        plan.isolation,
                    ]
                )
            await self._conn.execute(
                "INSERT OR REPLACE INTO publication_blockers VALUES (?, ?, ?, ?, ?)",
                (*key, conv_id, problem, recovery),
            )
        else:
            await self._conn.execute(
                "DELETE FROM publication_blockers WHERE request_key=? AND head=? AND origin=?",
                (*key, conv_id),
            )

    async def _publication_rows(self, url, head, status=None):
        from .review import published

        key = published.request_key(url, head)
        if not key:
            return []
        pending = published.status_key(url, head, status)
        return await self.fetchall(
            "SELECT b.*,l.state AS loop_state FROM publication_blockers b "
            "LEFT JOIN review_loops l ON l.conversation_id=b.origin "
            "WHERE b.head=? AND b.request_key IN (?,?) ORDER BY b.origin, b.request_key",
            (key[1], key[0], pending[0] if pending else key[0]),
        )

    async def _orphan_rows(self, url, head, project, status):
        from .review import published

        if not project:
            return
        for row in await self._publication_rows(url, head, status):
            if not row["recovery"]:
                continue
            owner, pending, *extra = json.loads(row["recovery"])
            goals = extra[0] if extra else {}
            if isinstance(pending, list):  # legacy fingerprint-only rows
                pending = {key: [] for key in pending}
            if owner != project:
                continue
            try:
                saved = json.loads(row["loop_state"] or "{}").get("shipped") or {}
                if published.publication_key(saved) == (row["request_key"], row["head"]):
                    continue
            except (AttributeError, ValueError, TypeError):
                continue
            isolation = extra[1] if len(extra) > 1 else {}
            plan = published.RetryPlan(pending, isolation if isolation is not None else False)
            yield row, plan, published.saved_assertions(plan, goals)

    async def orphan_checks(self, url, head, project, status=None, *, include_setup=False):
        from .review import published

        plan = published.RetryPlan()
        async for _, pending, _ in self._orphan_rows(url, head, project, status):
            for key, dependencies in pending.items():
                # One preview can contain a command only once. Offer its oldest
                # unresolved setup first, then reload for different sequences.
                plan.setdefault(key, dependencies)
                if key in pending.isolation:
                    plan.isolation[key] = plan.isolation.get(key, 0) | pending.isolation[key]
        return plan if include_setup else set(plan)

    async def resolve_orphan_check(
        self, url, head, project, fingerprint, status=None, *, outcome="passed", prerequisites=()
    ):
        """Resolve only the setup sequence verified at dispatch, per original loop."""
        from .review import published

        rows = [
            (row, pending, goals)
            async for row, pending, goals in self._orphan_rows(url, head, project, status)
            if pending.get(fingerprint) == list(prerequisites)
        ]
        if not rows:
            return published.CheckOutcome("incomplete")
        if any(
            pending.isolation.get(fingerprint, 0) & ~getattr(outcome, "isolation", 0)
            for row, pending, goals in rows
        ):
            return published.CheckOutcome("blocked")
        remaining = set()
        for row, pending, goals in rows:
            result = published.reconcile_outcome(outcome, goals.get(fingerprint, ()))
            remaining.update(result.failed_goals)
            origin, raw, state = row["origin"], row["recovery"], row["loop_state"]
            if result == "passed":
                pending.pop(fingerprint)
                goals.pop(fingerprint, None)
                pending.isolation.pop(fingerprint, None)
            else:
                if result.failed_goals:
                    goals[fingerprint] = result.failed_goals
                if result.isolation:
                    pending.isolation[fingerprint] = result.isolation
                if not result.failed_goals and not result.isolation:
                    continue
            condition = (
                " WHERE request_key=? AND head=? AND origin=? AND recovery=? "
                "AND (SELECT state FROM review_loops WHERE conversation_id=?) IS ?"
            )
            args = (row["request_key"], row["head"], origin, raw, origin, state)
            if pending:
                await self.execute(
                    "UPDATE publication_blockers SET recovery=?,problem='Clean-copy checks outstanding'"
                    + condition,
                    (json.dumps([project, pending, goals, pending.isolation]), *args),
                )
            else:
                await self.execute("DELETE FROM publication_blockers" + condition, args)
        return published.reconcile_outcome(outcome, remaining)

    async def publication_problem(self, url, head, status=None):
        rows = await self._publication_rows(url, head, status)
        messages = list(dict.fromkeys(row["problem"] for row in rows))
        if status and not getattr(status, "source_repo", "") and getattr(status, "source", ""):
            from .review.pr import publication, gitlab

            target = publication.destination(url).casefold()
            provider = "gitlab" if gitlab.parse_link(url) else "github"
            for row in await self.fetchall(
                "SELECT request_key FROM publication_blockers WHERE head=? AND request_key LIKE 'pending:%'",
                (head.lower(),),
            ):
                kind, repo, _, branch = json.loads(row["request_key"][8:])
                if (kind, repo, branch) == (provider, target, status.source):
                    messages.append("Source repository unverified. Refresh before merging.")
                    break
        return " · ".join(messages)

    @_serialized
    async def set_review_loop(self, conv_id: int, state: str) -> None:
        await self._index_publication(conv_id, state)
        await self.execute(
            "INSERT OR REPLACE INTO review_loops (conversation_id, state, updated_at)"
            " VALUES (?, ?, datetime('now'))",
            (conv_id, state),
        )

    async def get_pr_review(self, conv_id: int) -> str | None:
        """The conversation's latest pull request review, as JSON."""
        row = await self.fetchone(
            "SELECT state FROM pr_reviews WHERE conversation_id = ?"
            " ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (conv_id,),
        )
        return row["state"] if row else None

    async def pr_reviews_of(self, repository: str, number: int) -> list[str]:
        """The latest reviews of one pull request as JSON, the newest first."""
        rows = await self.fetchall(
            "SELECT state FROM pr_reviews WHERE repository = ? COLLATE NOCASE AND number = ?"
            " ORDER BY created_at DESC, rowid DESC LIMIT 20",
            (repository, number),
        )
        return [row["state"] for row in rows]

    async def list_pr_reviews(self, limit: int = 10) -> list[dict]:
        """The latest review of each pull request, the newest first."""
        return await self.fetchall(
            "SELECT conversation_id, repository, number, state, created_at, times FROM ("
            " SELECT *, rowid AS at, COUNT(*) OVER same AS times, ROW_NUMBER() OVER"
            " (PARTITION BY lower(repository), number ORDER BY created_at DESC, rowid DESC) AS place"
            " FROM pr_reviews WINDOW same AS (PARTITION BY lower(repository), number)"
            ") WHERE place = 1 ORDER BY created_at DESC, at DESC LIMIT ?",
            (limit,),
        )

    async def set_pr_review(
        self, review_id: str, conv_id: int, repository: str, number: int, head: str, state: str
    ) -> None:
        await self.execute(
            "INSERT INTO pr_reviews (id, conversation_id, repository, number, head, state)"
            " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET"
            # Another view may have loaded before the POST completed. A saved
            # receipt is immutable even when that view subsequently saves edits.
            " head = excluded.head, state = CASE"
            " WHEN json_valid(pr_reviews.state) AND json_valid(excluded.state) THEN"
            " CASE WHEN json_type(pr_reviews.state,'$.posted_id')='integer'"
            " THEN json_set(excluded.state,'$.posted_id',json_extract(pr_reviews.state,'$.posted_id'))"
            " ELSE excluded.state END ELSE excluded.state END, updated_at = datetime('now')",
            (review_id, conv_id, repository, number, head, state),
        )

    async def record_pr_receipt(
        self, review_id: str, conv_id: int, receipt: int, *, fallback=None
    ) -> None:
        """Save delivery without replacing newer edits or reviving a deleted conversation."""
        if fallback is not None:
            repository, number, head, state = fallback
            # Initial review persistence might have failed. Insert only if the
            # parent still exists. A concurrent save always keeps its own edits.
            await self.execute(
                "INSERT INTO pr_reviews (id, conversation_id, repository, number, head, state)"
                " SELECT ?, id, ?, ?, ?, json_set(?, '$.posted_id', ?) FROM conversations"
                " WHERE id=? ON CONFLICT(id) DO NOTHING",
                (review_id, repository, number, head, state, receipt, conv_id),
            )
        cursor = await self.execute(
            "UPDATE pr_reviews SET state=json_set(state,'$.posted_id',?), updated_at=datetime('now')"
            " WHERE id=? AND conversation_id=? AND json_extract(state,'$.posted_id') IS NULL",
            (receipt, review_id, conv_id),
        )
        if cursor.rowcount:
            return
        row = await self.fetchone(
            "SELECT json_extract(state,'$.posted_id') AS receipt FROM pr_reviews"
            " WHERE id=? AND conversation_id=?",
            (review_id, conv_id),
        )
        if not row:
            raise LookupError("The original review or conversation is missing.")
        if row["receipt"] != receipt:
            raise ValueError("The saved review has a different GitHub receipt.")

    async def get_task_notes(self, conv_id: int) -> dict | None:
        """The saved task notes of a conversation: ``task``, ``content`` and ``covers``."""
        return await self.fetchone(
            "SELECT task, content, covers FROM task_notes WHERE conversation_id = ?",
            (conv_id,),
        )

    async def set_task_notes(self, conv_id: int, task: str, content: str, covers: int) -> None:
        await self.execute(
            "INSERT OR REPLACE INTO task_notes (conversation_id, task, content, covers, updated_at)"
            " VALUES (?, ?, ?, ?, datetime('now'))",
            (conv_id, task, content, covers),
        )

    async def delete_conversation(self, conv_id: int) -> None:
        # Messages and attachments are deleted via ON DELETE CASCADE
        await self.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))

    async def search_conversations(self, query: str, project_root: str | None = None) -> list[dict]:
        # Escape LIKE wildcards to prevent unintended pattern matching
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        scope_sql, scope_params = self._project_scope_clause(project_root)
        scope = f" AND {scope_sql.replace('project_root', 'c.project_root')}" if scope_sql else ""
        return await self.fetchall(
            f"""SELECT DISTINCT c.* FROM conversations c
               LEFT JOIN messages m ON m.conversation_id = c.id
               WHERE (c.title LIKE ? ESCAPE '\\' OR m.content LIKE ? ESCAPE '\\'){scope}
               ORDER BY c.updated_at DESC""",
            (f"%{escaped}%", f"%{escaped}%", *scope_params),
        )

    async def pin_conversation(self, conv_id: int, pinned: bool = True) -> None:
        await self.execute(
            "UPDATE conversations SET pinned = ? WHERE id = ?",
            (1 if pinned else 0, conv_id),
        )

    # Whitelisted category values — anything outside this set is a bug
    # somewhere up-stack and we'd rather not write it to the DB.
    _ALLOWED_CATEGORIES = frozenset({"all", "work", "personal", "research"})

    async def set_conversation_category(self, conv_id: int, category: str) -> None:
        """Update a conversation's category.

        Accepts "all" (the reset-to-default value) plus the three
        category buckets the sidebar filters by. Invalid values are
        coerced to "all" rather than raising — categorisation is a
        soft signal, not a constraint, so a stray value shouldn't lock
        a user out of their conversation.
        """
        if category not in self._ALLOWED_CATEGORIES:
            logger.warning(
                "set_conversation_category: invalid category %r — coercing to 'all'",
                category,
            )
            category = "all"
        await self.execute(
            "UPDATE conversations SET category = ?, updated_at = datetime('now') WHERE id = ?",
            (category, conv_id),
        )

    async def get_conversation_category(self, conv_id: int) -> str:
        """Return the stored category for a conversation, or "all" if unknown.

        Used by the auto-classifier to gate on "is this still default?"
        — we only want the AI to set a category once, and never
        override an explicit user choice.
        """
        row = await self.fetchone("SELECT category FROM conversations WHERE id = ?", (conv_id,))
        return row["category"] if row else "all"

    async def insert_attachment(
        self,
        message_id: int,
        filename: str,
        mime_type: str,
        file_path: str | None = None,
        file_size: int | None = None,
        sha256: str | None = None,
        original_path: str | None = None,
    ) -> int:
        cursor = await self.execute(
            """INSERT INTO attachments
               (message_id, filename, mime_type, file_path, file_size, sha256, original_path)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (message_id, filename, mime_type, file_path, file_size, sha256, original_path),
        )
        return cursor.lastrowid

    async def get_attachments(self, message_id: int) -> list[dict]:
        return await self.fetchall(
            "SELECT * FROM attachments WHERE message_id = ? ORDER BY id",
            (message_id,),
        )

    async def log_audit(self, event_type: str, detail: dict | None = None) -> None:
        detail_json = json.dumps(detail) if detail else None
        await self.execute(
            "INSERT INTO audit_log (event_type, detail) VALUES (?, ?)",
            (event_type, detail_json),
        )

    # Conversation forking

    async def _conversation_attachments(self, conv_id, messages):
        """Resolve reattached paths before either displaying or forking a transcript."""
        by_message: dict[int, list[dict]] = {}
        if not messages:
            return by_message
        rows = await self.fetchall(
            "SELECT a.message_id, a.filename, a.mime_type, a.file_path, a.file_size, a.sha256, a.original_path "
            "FROM attachments a JOIN messages m ON m.id = a.message_id "
            "WHERE m.conversation_id = ? AND m.id <= ? ORDER BY a.id",
            (conv_id, messages[-1]["id"]),
        )
        for row in rows:
            by_message.setdefault(row["message_id"], []).append(row)
        await self._include_loop_images(conv_id, messages, by_message)
        return by_message

    async def _include_loop_images(self, conv_id, messages, attachments_by_msg):
        """Use the latest matching path and include older loop-only images."""
        raw = await self.get_review_loop(conv_id)
        if not raw:
            return
        from .review.loop import LoopState, reconcile_images

        try:
            state = LoopState.from_json(raw)
        except (TypeError, ValueError):
            return
        if not state.store or not state.images:
            return
        # Match the same user turns as the loop, starting at the initial
        # request (-1). Never promote a legacy path without a fingerprint.
        turns = (
            row
            for row in messages
            if row["role"] == "user" and row["origin"] != "app" and row["task_id"] == state.store
        )
        for answer, row in enumerate(turns, -1):
            images = [r for r in state.images if r["answer"] == answer and r.get("sha256")]
            if not images:
                continue
            existing = attachments_by_msg.setdefault(row["id"], [])
            pinned = [a for a in existing if a.get("sha256")]
            resolved, _ = await asyncio.to_thread(
                reconcile_images,
                [
                    dict(sha256=att["sha256"], path=att["file_path"], size=att["file_size"])
                    for att in pinned
                ],
                images,
            )
            if pinned:
                for att, image in zip(pinned, resolved, strict=True):
                    if att["file_path"] != image["path"]:
                        att["original_path"] = att.get("original_path") or att["file_path"]
                        att["file_path"] = image["path"]
                continue
            existing.extend(
                dict(
                    filename=r["filename"],
                    mime_type=r["mime_type"],
                    file_path=r["path"],
                    original_path=r.get("original_path"),
                    file_size=r["size"],
                    sha256=r["sha256"],
                )
                for r in resolved
            )

    @_serialized
    async def fork_conversation(
        self,
        conv_id: int,
        fork_message_id: int,
    ) -> int:
        """Create a new conversation forking from a specific message.

        Runs in a single transaction for atomicity and performance.
        """
        if self._conn is None:
            raise RuntimeError("Database not initialised — call await db.init() first")
        conv = await self.fetchone(
            "SELECT title, model, project_root FROM conversations WHERE id = ?",
            (conv_id,),
        )
        if not conv:
            raise ValueError(f"Conversation {conv_id} not found")

        messages = await self.fetchall(
            "SELECT id, role, content, tool_calls, tool_call_id, model, tokens_in, tokens_out, "
            "reasoning_content, origin, task_id, tool_status, tool_exit "
            "FROM messages WHERE conversation_id = ? AND id <= ? ORDER BY id",
            (conv_id, fork_message_id),
        )

        attachments_by_msg = await self._conversation_attachments(conv_id, messages)

        try:
            # Create forked conversation
            cursor = await self._conn.execute(
                """INSERT INTO conversations
                   (title, model, parent_conversation_id, fork_point_message_id, project_root)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    f"{conv['title']} (fork)",
                    conv["model"],
                    conv_id,
                    fork_message_id,
                    conv["project_root"],
                ),
            )
            new_conv_id = cursor.lastrowid

            # Copy messages and their attachments
            for msg in messages:
                cursor2 = await self._conn.execute(
                    """INSERT INTO messages
                       (conversation_id, role, content, tool_calls, tool_call_id,
                        model, tokens_in, tokens_out, reasoning_content, origin, task_id, tool_status, tool_exit)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        new_conv_id,
                        msg["role"],
                        msg["content"],
                        msg["tool_calls"],
                        msg["tool_call_id"],
                        msg["model"],
                        msg["tokens_in"],
                        msg["tokens_out"],
                        msg["reasoning_content"],
                        msg["origin"],
                        msg["task_id"],
                        msg["tool_status"],
                        msg["tool_exit"],
                    ),
                )
                new_msg_id = cursor2.lastrowid

                for att in attachments_by_msg.get(msg["id"], []):
                    await self._conn.execute(
                        """INSERT INTO attachments
                           (message_id, filename, mime_type, file_path, file_size, sha256, original_path)
                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (
                            new_msg_id,
                            att["filename"],
                            att["mime_type"],
                            att["file_path"],
                            att["file_size"],
                            att["sha256"],
                            att.get("original_path"),
                        ),
                    )

            await self._conn.commit()
        except Exception:
            await self._conn.rollback()
            raise

        return new_conv_id

    # Prompt templates

    async def list_prompt_templates(self) -> list[dict]:
        return await self.fetchall("SELECT * FROM prompt_templates ORDER BY is_builtin DESC, name")

    async def create_prompt_template(
        self,
        name: str,
        content: str,
        category: str = "custom",
        is_builtin: bool = False,
    ) -> int:
        cursor = await self.execute(
            """INSERT INTO prompt_templates (name, content, category, is_builtin)
               VALUES (?, ?, ?, ?)""",
            (name, content, category, 1 if is_builtin else 0),
        )
        return cursor.lastrowid

    async def delete_prompt_template(self, template_id: int) -> None:
        await self.execute(
            "DELETE FROM prompt_templates WHERE id = ? AND is_builtin = 0",
            (template_id,),
        )
