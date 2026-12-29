"""Tests for Database."""

import pytest


@pytest.mark.asyncio
async def test_schema_created(db):
    row = await db.fetchone("SELECT MAX(version) as v FROM schema_version")
    assert row["v"] == 37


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
    from polyglot_ai.core.sandbox import CommandStartError, SandboxBlocked

    conv = await db.create_conversation("Check", "m")
    outputs = [
        ToolContent("Error handling tests"),
        ToolFailure("", 7),
        SandboxBlocked("Denied", 1),
        CommandStartError("Missing executable", 1),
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
        assert list(map(exit_code, restored)) == [0, 7, 1, 1, None, None]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    ["https://github.com/me/app/pull/2", "https://gitlab.com/me/group/app/-/merge_requests/2"],
)
async def test_publication_problem_survives_chat_and_database_restart(tmp_path, url):
    import json
    from polyglot_ai.core.database import Database

    db = Database(tmp_path / "loop.db")
    await db.init()
    failure = {"pr": url, "commit": "abc", "install_sha": "abc", "install_result": "failed"}
    try:
        conv = await db.create_conversation("loop", "model")
        await db.set_review_loop(conv, json.dumps({"shipped": failure}))
        await db.set_review_loop(conv, "{}")
    finally:
        await db.close()
    await db.init()
    try:
        assert "failed" in await db.publication_problem(url + "/", "abc")
        assert not await db.publication_problem(url, "def")
        assert not await db.publication_problem(url.replace("/me/", "/other/"), "abc")
        assert not await db.publication_problem(url[:-1] + "3", "abc")
        other = await db.create_conversation("new", "model")
        success = json.dumps({"shipped": dict(failure, install_result="passed")})
        await db.set_review_loop(other, success)
        assert await db.publication_problem(url, "abc")
        await db.set_review_loop(conv, success)
        assert not await db.publication_problem(url, "abc")
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_upgrade_indexes_existing_publication_problems(db):
    import json

    url = "https://github.com/me/app/pull/12"
    conv = await db.create_conversation("loop", "model")
    record = dict(
        pr=url,
        commit="aaa",
        snapshot_sha="aaa",
        setup_check="checked",
        missing_inputs=".env.example",
    )
    await db.execute(
        "INSERT INTO review_loops(conversation_id,state) VALUES (?,?)",
        (conv, json.dumps({"shipped": record})),
    )
    await db.execute("DROP TABLE publication_blockers")
    await db.execute("DELETE FROM schema_version WHERE version>=12")
    await db._run_migrations()
    assert ".env.example" in await db.publication_problem(url, "aaa")


@pytest.mark.asyncio
async def test_upgrade_blocks_uninspected_exclusions(db):
    import json

    url = "https://github.com/me/app/pull/12"
    conv = await db.create_conversation("legacy", "model")
    record = dict(pr=url, commit="aaa", excluded=1)
    await db.execute(
        "INSERT INTO review_loops(conversation_id,state) VALUES (?,?)",
        (conv, json.dumps({"shipped": record})),
    )
    await db.execute("DELETE FROM schema_version WHERE version>=13")
    await db._run_migrations()
    assert "pending" in await db.publication_problem(url, "aaa")
    record.update(snapshot_sha="aaa", setup_check="incomplete")
    await db.set_review_loop(conv, json.dumps({"shipped": record}))
    assert "incomplete" in await db.publication_problem(url, "aaa")
    from polyglot_ai.core.review import published

    record.update(setup_check="checked", setup_advisory="", setup_scan=2)
    await db.set_review_loop(conv, json.dumps({"shipped": record}))
    assert "pending" in await db.publication_problem(url, "aaa")
    record.update(setup_scan=published.SETUP_SCAN)
    await db.set_review_loop(conv, json.dumps({"shipped": record}))
    assert not await db.publication_problem(url, "aaa")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,host,suffix",
    [("github", "github.com", "pull/7"), ("gitlab", "gitlab.com", "-/merge_requests/7")],
)
@pytest.mark.parametrize("fork", [False, True])
async def test_pending_publication_matches_verified_source_and_recovers_replaced_loop(
    db, provider, host, suffix, fork
):
    from types import SimpleNamespace as NS
    import json
    from polyglot_ai.core.review import published

    target = host + "/org/app"
    source = host + "/alice/app" if fork else target
    url = "https://" + target + "/" + suffix
    head = "a" * 40
    status = NS(url=url, head=head, source="topic", source_repo=source)
    origin = await db.create_conversation("original", "m")
    record = dict(
        commit=head,
        pushed=True,
        request_repo=target,
        source=source,
        branch="topic",
        fork=fork,
        request_provider=provider,
        snapshot_sha=head,
        setup_check="checked",
        setup_scan=published.SETUP_SCAN,
    )
    published.record_check(record, head, "setup", "failed")
    await db.set_review_loop(origin, json.dumps(dict(project_key="project", shipped=record)))
    assert "failed" in await db.publication_problem(url, head, status)
    assert not await db.publication_problem(url, "b" * 40, status)
    status.source_repo = host + "/bob/app"
    assert not await db.publication_problem(url, head, status)
    status.source_repo = ""
    assert "unverified" in await db.publication_problem(url, head, status)
    status.source_repo = source
    status.source = "Topic"
    assert not await db.publication_problem(url, head, status)
    status.source = "topic"
    assert not await db.orphan_checks(url, head, "project", status)
    await db.set_review_loop(origin, json.dumps(dict(shipped=dict(pr=url, commit="b" * 40))))
    assert await db.orphan_checks(url, head, "project", status)
    await db.resolve_orphan_check(url, head, "project", published.command_key("setup"), status)
    assert not await db.publication_problem(url, head, status)
    assert "bbbb" in await db.get_review_loop(origin)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scan,upgrade",
    [
        (5, 15),
        (6, 16),
        (7, 17),
        (8, 18),
        (9, 19),
        (10, 20),
        (11, 21),
        (12, 22),
        (13, 23),
        (14, 24),
        (15, 25),
        (16, 26),
        (17, 27),
        (18, 28),
        (19, 31),
        (20, 32),
        (21, 33),
        (22, 34),
        (23, 35),
        (24, 36),
        (25, 37),
    ],
)
async def test_setup_scan_upgrade_reindexes_old_success_before_chat_reopens(db, scan, upgrade):
    import json
    from polyglot_ai.core.review import published

    url = "https://github.com/me/app/pull/24"
    conv = await db.create_conversation("review", "model")
    record = dict(
        commit="aaa",
        snapshot_sha="aaa",
        excluded=int(scan < 19),
        setup_check="checked",
        setup_scan=scan,
        pr=url,
    )
    await db.execute(
        "INSERT INTO review_loops(conversation_id,state) VALUES (?,?)",
        (conv, json.dumps({"shipped": record})),
    )
    await db.execute("DELETE FROM schema_version WHERE version >= ?", (upgrade,))
    assert not await db.publication_problem(url, "aaa")
    await db._run_migrations()
    assert "pending" in await db.publication_problem(url, "aaa")
    record.update(setup_scan=published.SETUP_SCAN)
    await db.set_review_loop(conv, json.dumps({"shipped": record}))
    assert not await db.publication_problem(url, "aaa")


@pytest.mark.asyncio
async def test_message_batch_isolated_from_parallel_saves(db):
    import asyncio

    cid = await db.create_conversation("test", "m")
    with pytest.raises(OSError):
        async with db.message_batch():
            await db.insert_message(cid, "assistant", content="partial")
            other = asyncio.create_task(db.insert_message(cid, "user", content="other"))
            reader = asyncio.create_task(db.get_messages(cid))
            await asyncio.sleep(0)
            assert not other.done() and not reader.done()
            raise OSError("failed tool row")
    await other
    assert all(m["content"] != "partial" for m in await reader)
    assert [m["content"] for m in await db.get_messages(cid)] == ["other"]


@pytest.mark.asyncio
async def test_cancelled_message_batch_discards_new_chat(db):
    import asyncio

    with pytest.raises(asyncio.CancelledError):
        async with db.message_batch():
            cid = await db.create_conversation("interrupted", "m")
            await db.insert_message(cid, "user", content="partial")
            raise asyncio.CancelledError
    assert not await db.list_conversations()
    async with db.message_batch():
        await db.create_conversation("retry", "m")
    assert len(await db.list_conversations()) == 1


@pytest.mark.asyncio
async def test_failed_standalone_write_does_not_poison_next_chat(db):
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        await db.insert_message(-1, "user", content="deleted")
    async with db.message_batch():
        cid = await db.create_conversation("fresh", "m")
        await db.insert_message(cid, "user", content="ok")
    assert (await db.get_messages(cid))[0]["content"] == "ok"


@pytest.mark.asyncio
async def test_fork_preserves_image_identity_without_trusting_legacy_paths(db):
    cid = await db.create_conversation("images", "m")
    mid = await db.insert_message(cid, "user", content="look")
    await db.insert_attachment(mid, "legacy.png", "image/png", "/old", 10)
    await db.insert_attachment(mid, "new.png", "image/png", "/new", 20, "a" * 64)
    fork = await db.fork_conversation(cid, mid)
    assert (await db.get_messages(fork))[0]["saved_images"] == [
        dict(filename="new.png", mime_type="image/png", path="/new", size=20, sha256="a" * 64)
    ]


@pytest.mark.asyncio
async def test_v28_chat_upgrade_keeps_messages_and_leaves_old_images_unverified(db):
    from polyglot_ai.core.database import SCHEMA_V2_SQL

    cid = await db.create_conversation("Legacy", "m")
    mid = await db.insert_message(cid, "user", content="original")
    await db.execute("DROP TABLE attachments")
    await db._conn.executescript(SCHEMA_V2_SQL)
    await db.execute(
        "INSERT INTO attachments(message_id, filename, mime_type, file_path) VALUES (?, ?, ?, ?)",
        (mid, "old.png", "image/png", "/old.png"),
    )
    await db.execute("DELETE FROM schema_version WHERE version >= 29")
    await db._run_migrations()
    message = (await db.get_messages(cid))[0]
    assert message["content"] == "original"
    assert "saved_images" not in message
    assert (await db.get_attachments(mid))[0]["sha256"] is None


@pytest.mark.asyncio
async def test_cancel_before_sqlite_begin_finishes_rolls_back_before_next_batch(db):
    import asyncio
    import threading

    started, release = threading.Event(), threading.Event()

    def hold_begin(sql):
        if sql.startswith("BEGIN"):
            started.set()
            release.wait(5)

    await db._conn.set_trace_callback(hold_begin)
    write = asyncio.create_task(db.create_conversation("cancelled", "m"))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        write.cancel()
        await asyncio.sleep(0)
        write.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await write
    await db._conn.set_trace_callback(None)
    async with db.message_batch():
        await db.create_conversation("fresh", "m")
    assert [row["title"] for row in await db.list_conversations()] == ["fresh"]


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [False, True])
async def test_fork_loop_images_follow_turn_and_reattachment_without_loop_state(
    db, pinned, tmp_path, monkeypatch
):
    import hashlib
    from polyglot_ai.core.review.loop import LoopConfig, LoopState

    monkeypatch.setattr("polyglot_ai.core.attachment_store.ATTACH_DIR", tmp_path)
    task = tmp_path / "task.png"
    task.write_bytes(b"image")
    fingerprint = hashlib.sha256(task.read_bytes()).hexdigest()
    cid = await db.create_conversation("review", "m")
    await db.insert_message(cid, "user", content="earlier", task_id="old")
    mid = await db.insert_message(cid, "user", content="task", task_id="store")
    if pinned:
        await db.insert_attachment(mid, "task.png", "image/png", "/old", 5, fingerprint)
    await db.insert_message(cid, "user", content="continue", task_id="store", origin="app")
    answer = await db.insert_message(cid, "user", content="answer", task_id="store")
    state = LoopState(LoopConfig(), "task", store="store", answers=["answer"])
    state.images = [
        dict(
            filename=name,
            path=str(task) if index == -1 else "/" + name,
            mime_type="image/png",
            size=5,
            sha256=digest,
            answer=index,
        )
        for index, name, digest in [(-1, "task.png", fingerprint), (0, "answer.png", "b" * 64)]
    ]
    await db.set_review_loop(cid, state.to_json())
    original = await db.get_messages(cid)
    assert [i["path"] for i in original[1]["saved_images"]] == [str(task)]
    assert original[3]["saved_images"][0]["path"] == "/answer.png"
    for end in (mid, answer):
        fork = await db.fork_conversation(cid, end)
        rows = await db.get_messages(fork)
        assert not await db.get_review_loop(fork)
        assert "saved_images" not in rows[0]
        assert [i["path"] for i in rows[1]["saved_images"]] == [str(task)]
        if end == answer:
            assert "saved_images" not in rows[2]
            assert rows[3]["saved_images"][0]["sha256"] == "b" * 64
        else:
            assert len(rows) == 2


@pytest.mark.asyncio
async def test_conflicting_loop_images_cannot_replace_transcript_or_fork(db, tmp_path, monkeypatch):
    import hashlib
    from polyglot_ai.core.review.loop import LoopConfig, LoopState

    cid = await db.create_conversation("review", "m")
    mid = await db.insert_message(cid, "user", content="task", task_id="store")
    monkeypatch.setattr("polyglot_ai.core.attachment_store.ATTACH_DIR", tmp_path)
    replacement = tmp_path / "new-b"
    replacement.write_bytes(b"image")
    digests = {
        "a": "a" * 64,
        "b": hashlib.sha256(replacement.read_bytes()).hexdigest(),
        "c": "c" * 64,
    }
    for name in ("a", "b"):
        await db.insert_attachment(mid, name + ".png", "image/png", "/" + name, 5, digests[name])
    state = LoopState(LoopConfig(), "task", store="store")
    state.images = [
        dict(
            filename=name + ".png",
            path=str(tmp_path / ("new-" + name)),
            mime_type="image/png",
            size=5,
            sha256=digests[name],
            answer=-1,
        )
        for name in ("b", "c")
    ]
    await db.set_review_loop(cid, state.to_json())
    for chat in (cid, await db.fork_conversation(cid, mid)):
        images = (await db.get_messages(chat))[0]["saved_images"]
        assert [i["sha256"] for i in images] == [digests["a"], digests["b"]]
        assert [i["path"] for i in images] == ["/a", str(replacement)]
