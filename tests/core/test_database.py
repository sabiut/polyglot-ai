"""Tests for Database."""

import pytest


@pytest.mark.asyncio
async def test_schema_created(db):
    row = await db.fetchone("SELECT MAX(version) as v FROM schema_version")
    assert row["v"] == 11


@pytest.mark.asyncio
async def test_project_scoped_listing_and_search(db):
    a = await db.create_conversation("Alpha work", "m", project_root="/p/alpha")
    b = await db.create_conversation("Beta work", "m", project_root="/p/beta")
    general = await db.create_conversation("General chat", "m")
    await db.insert_message(b, "user", content="needle in beta")

    ids = {c["id"] for c in await db.list_conversations(project_root="/p/alpha")}
    assert ids == {a, general}, "scoped list = this project's chats + unscoped chats"
    ids = {c["id"] for c in await db.list_conversations()}
    assert ids == {a, b, general}

    hits = {c["id"] for c in await db.search_conversations("needle", project_root="/p/alpha")}
    assert hits == set()
    hits = {c["id"] for c in await db.search_conversations("needle", project_root="/p/beta")}
    assert hits == {b}
    hits = {c["id"] for c in await db.search_conversations("work")}
    assert hits == {a, b}


@pytest.mark.asyncio
async def test_fork_keeps_project_root(db):
    conv = await db.create_conversation("Root", "m", project_root="/p/x")
    msg = await db.insert_message(conv, "user", content="hi")
    forked = await db.fork_conversation(conv, msg)
    row = await db.fetchone("SELECT project_root FROM conversations WHERE id = ?", (forked,))
    assert row["project_root"] == "/p/x"


@pytest.mark.asyncio
async def test_settings_crud(db):
    await db.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?)",
        ("test_key", '"test_value"'),
    )
    row = await db.fetchone("SELECT value FROM settings WHERE key = ?", ("test_key",))
    assert row["value"] == '"test_value"'


@pytest.mark.asyncio
async def test_conversation_and_messages(db):
    conv_id = await db.create_conversation("Test Chat", "gpt-4o")
    assert conv_id is not None

    msg_id = await db.insert_message(conv_id, "user", content="Hello")
    assert msg_id is not None

    messages = await db.get_messages(conv_id)
    assert len(messages) == 1
    assert messages[0]["role"] == "user"
    assert messages[0]["content"] == "Hello"


@pytest.mark.asyncio
async def test_conversation_list(db):
    await db.create_conversation("Chat 1", "gpt-4o")
    await db.create_conversation("Chat 2", "gpt-4o")
    convs = await db.list_conversations()
    assert len(convs) == 2


@pytest.mark.asyncio
async def test_message_with_tool_calls(db):
    conv_id = await db.create_conversation("Test", "gpt-4o")
    tool_calls = [{"id": "call_1", "function": {"name": "file_read", "arguments": "{}"}}]
    await db.insert_message(conv_id, "assistant", tool_calls=tool_calls)
    messages = await db.get_messages(conv_id)
    assert messages[0]["tool_calls"] == tool_calls


@pytest.mark.asyncio
async def test_reasoning_content_round_trip(db):
    """Thinking-mode models (DeepSeek R1 / V4-pro) emit reasoning_content
    alongside the visible content. The DB must persist it on the assistant
    turn so the next API call can echo it back — DeepSeek rejects the
    request otherwise.
    """
    conv_id = await db.create_conversation("Test", "deepseek-v4-pro")
    await db.insert_message(
        conv_id,
        "assistant",
        content="The answer is 42.",
        reasoning_content="Let me think... 6 * 7 = 42.",
    )
    messages = await db.get_messages(conv_id)
    assert len(messages) == 1
    assert messages[0]["role"] == "assistant"
    assert messages[0]["content"] == "The answer is 42."
    assert messages[0]["reasoning_content"] == "Let me think... 6 * 7 = 42."


@pytest.mark.asyncio
async def test_reasoning_content_defaults_to_null(db):
    """Messages from non-thinking-mode providers should not carry a
    spurious empty string for reasoning_content — the DB column is
    nullable and the absent case must round-trip as None.
    """
    conv_id = await db.create_conversation("Test", "gpt-5.5")
    await db.insert_message(conv_id, "assistant", content="Hello")
    messages = await db.get_messages(conv_id)
    assert messages[0]["reasoning_content"] is None


@pytest.mark.asyncio
async def test_audit_log(db):
    await db.log_audit("test_event", {"key": "value"})
    rows = await db.fetchall("SELECT * FROM audit_log")
    assert len(rows) == 1
    assert rows[0]["event_type"] == "test_event"


@pytest.mark.asyncio
async def test_v7_upgrade_preserves_messages_and_only_unambiguous_notes(tmp_path):
    import hashlib
    import json
    import sqlite3

    from polyglot_ai.core.database import Database, SCHEMA_V1, SCHEMA_V7_SQL

    path = tmp_path / "legacy.db"
    key = hashlib.sha256(json.dumps("Continue").encode()).hexdigest()[:24]
    connection = sqlite3.connect(path)
    try:
        connection.executescript(SCHEMA_V1 + SCHEMA_V7_SQL)
        connection.execute("INSERT INTO schema_version VALUES (7)")
        for i in (1, 2):
            connection.execute(
                "INSERT INTO conversations (id, title, model) VALUES (?, 'demo', 'm')", (i,)
            )
            for _ in range(i):
                connection.execute(
                    "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'user', 'Continue')",
                    (i,),
                )
            connection.execute(
                "INSERT INTO task_notes (conversation_id, task, content, covers) VALUES (?, ?, 'old notes', 1)",
                (i, key),
            )
        connection.commit()
    finally:
        connection.close()
    database = Database(path)
    await database.init()
    try:
        (only,) = await database.get_messages(1)
        assert only["origin"] == "user" and only["content"] == "Continue"
        assert (await database.get_task_notes(1))["task"] == only["task_id"]
        repeated = await database.get_messages(2)
        assert len({m["task_id"] for m in repeated}) == 2
        assert (await database.get_task_notes(2))["task"] not in {m["task_id"] for m in repeated}
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_tool_status_survives_storage_and_fork_without_guessing_from_text(db):
    from polyglot_ai.core.ai.tool_results import DeferredTool, ToolContent, ToolFailure, exit_code
    from polyglot_ai.core.sandbox import SandboxBlocked

    conv = await db.create_conversation("Check", "m")
    outputs = [
        ToolContent("Error handling tests"),
        ToolFailure("", 7),
        SandboxBlocked("Denied", 1),
        DeferredTool(),
        "Command blocked: ordinary text",
    ]
    for result in outputs:
        last = await db.insert_message(conv, "tool", result)
    fork = await db.fork_conversation(conv, last)
    for key in (conv, fork):
        restored = [m["content"] for m in await db.get_messages(key)]
        assert restored == outputs
        assert list(map(type, restored)) == list(map(type, outputs))
        assert list(map(exit_code, restored)) == [0, 7, 1, None, None]
