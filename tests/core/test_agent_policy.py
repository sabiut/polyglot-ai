"""Agent mode: what runs without an approval card, and what is reported.

The rule is in ``core/ai/tools/agent_policy.py``; the registry applies
it only while Agent mode is on, and tells a listener about each file
the AI edits so the UI can list it for review and rollback.
"""

from __future__ import annotations

import json
import sys

import pytest

from polyglot_ai.core.ai.tools import ToolRegistry
from polyglot_ai.core.ai.tools.agent_policy import is_agent_approved, is_verification_command
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.file_ops import FileOperations
from polyglot_ai.core.sandbox import Sandbox


# The file tools write text with the platform's line endings, so tests
# that compare the exact bytes on disk only hold where that is "\n".
exact_bytes = pytest.mark.skipif(sys.platform == "win32", reason="asserts exact bytes on disk")


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    return root


@pytest.fixture
def registry(project):
    file_ops = FileOperations(EventBus())
    file_ops.set_project_root(project)
    return ToolRegistry(Sandbox(project), file_ops)


# ── Verification commands ───────────────────────────────────────────


@pytest.mark.parametrize(
    "command",
    [
        "pytest",
        "pytest tests/ui -q -k 'not slow'",
        "python -m pytest tests",
        "python3 -m unittest discover",
        "python -m ruff check src",
        "ruff check --fix src tests",
        "ruff format .",
        "mypy src",
        "npm test",
        "npm t",
        "npm run lint",
        "npm run build -- --verbose",
        "pnpm run typecheck",
        "yarn test",
        "yarn run lint",
        "tsc --noEmit",
        "eslint src --fix",
        "cargo test",
        "cargo clippy --all-targets",
        "go test ./...",
        "go vet ./...",
        "make test",
        "./gradlew test",
        "node --test",
        "./node_modules/.bin/eslint src",
        "cargo test -r",
        "pytest -ra -e fast",
    ],
)
def test_checks_and_builds_are_verification(command):
    assert is_verification_command(command) is True


@pytest.mark.parametrize(
    "command",
    [
        "",
        "   ",
        "rm -rf build",
        "git push",
        "git commit -m x",
        "curl https://example.com",
        "pip install requests",
        "npm install",
        "npm run deploy",
        "npm exec something",
        "npx eslint src",
        "yarn add left-pad",
        "python script.py",
        "python -c 'import os'",
        "python -m http.server",
        "python -m pip install x",
        "cargo run",
        "cargo publish",
        "go run main.go",
        "make deploy",
        "make",
        "node server.js",
        "docker compose up",
        "cat .env",
        "pytest 'unterminated",
    ],
)
def test_everything_else_still_asks(command):
    assert is_verification_command(command) is False


@pytest.mark.parametrize(
    "command",
    [
        # A formatter or --fix linter rewrites what it is pointed at.
        "ruff format /home/user/other",
        "ruff check --fix ../sibling",
        "black ~/notes",
        "prettier --write ../../elsewhere",
        "ruff check --config=/etc/ruff.toml",
        "pytest --rootdir=/tmp",
        "npm --prefix /srv/app run test",
        "cargo test --manifest-path ../other/Cargo.toml",
        "make -C ../other test",
        "/usr/local/bin/pytest",
        "../venv/bin/pytest",
        "pytest -o cache_dir=/tmp/elsewhere",
        "pytest --basetemp=~/tmp",
        # Short flags with the value attached.
        "make -C/tmp/x test",
        "make -C../other test",
        "make -Csub test",
        "mvn -f../pom.xml test",
        "pytest -c../x.ini",
        "pytest --pythonpath=src:/opt/lib",
    ],
)
def test_anything_pointing_outside_the_project_asks(command):
    assert is_verification_command(command) is False


@pytest.mark.parametrize(
    "command",
    [
        "go test -exec ./wrapper ./...",
        "go build -toolexec ./tool ./...",
        "go vet -vettool=./tool ./...",
        "npm test --script-shell=./sh",
        "node --test --require ./setup.js",
        "node --test -e 1",
        "pylint --init-hook 'import os' src",
        "python -m pylint --init-hook='import os' src",
        "cargo test --config 'target.x.runner=\"sh\"'",
        "make test --eval='x:;echo hi'",
    ],
)
def test_flags_that_run_another_program_ask(command):
    assert is_verification_command(command) is False


@pytest.mark.parametrize(
    "command",
    [
        # These tools run every target they are given.
        "make test deploy",
        "make lint install",
        "mvn test deploy",
        "gradle build publish",
        "./gradlew test publish",
        "rake test db:drop",
        "make -f test deploy",
        "make test SHELL=./sh",
        # A flag in front could swallow the word we take for the subcommand.
        "npm --loglevel test run deploy",
        "cargo --color test run",
        "yarn --cwd test deploy",
    ],
)
def test_a_second_target_or_a_leading_flag_asks(command):
    assert is_verification_command(command) is False


def test_several_allowed_targets_are_fine():
    assert is_verification_command("make lint test") is True
    assert is_verification_command("mvn compile test") is True
    assert is_verification_command("go test ./...") is True


def test_file_edits_are_agent_approved_and_deletes_are_not():
    assert is_agent_approved("file_write", {"path": "a.py"}) is True
    assert is_agent_approved("file_patch", {"path": "a.py"}) is True
    assert is_agent_approved("file_delete", {"path": "a.py"}) is False
    assert is_agent_approved("dir_delete", {"path": "pkg"}) is False
    assert is_agent_approved("git_commit", {"message": "x"}) is False
    assert is_agent_approved("db_execute", {"sql": "DELETE FROM t"}) is False


def test_shell_exec_without_arguments_is_not_agent_approved():
    # Unparseable arguments arrive as None: judge on the name alone.
    assert is_agent_approved("shell_exec", None) is False
    assert is_agent_approved("shell_exec", {}) is False


# ── Registry ────────────────────────────────────────────────────────


def test_agent_mode_is_off_by_default(registry):
    assert registry.is_agent_mode() is False
    assert registry.needs_approval("file_write", {"path": "a.py"}) is True
    assert registry.needs_approval("shell_exec", {"command": "pytest"}) is True


def test_agent_mode_lets_edits_and_checks_through(registry):
    registry.set_agent_mode(True)

    assert registry.needs_approval("file_write", {"path": "a.py"}) is False
    assert registry.needs_approval("file_patch", {"path": "a.py"}) is False
    assert registry.needs_approval("shell_exec", {"command": "pytest -q"}) is False
    assert registry.is_auto_approved("shell_exec", {"command": "npm test"}) is True


def test_agent_mode_still_asks_for_everything_risky(registry):
    registry.set_agent_mode(True)

    for tool, args in [
        ("file_delete", {"path": "a.py"}),
        ("dir_delete", {"path": "pkg", "recursive": True}),
        ("git_commit", {"message": "x"}),
        ("shell_exec", {"command": "rm -rf build"}),
        ("shell_exec", {"command": "pip install requests"}),
        ("shell_exec", {"command": "git push"}),
        ("docker_remove", {"container": "db"}),
        ("k8s_apply", {"manifest": "x"}),
        ("db_execute", {"sql": "DROP TABLE t"}),
        ("aws_cli", {"command": "s3 rm s3://bucket/key"}),
        ("mcp_something", {}),
        ("a_tool_added_later", {}),
    ]:
        assert registry.needs_approval(tool, args) is True, tool
        assert registry.is_auto_approved(tool, args) is False, tool


def test_turning_agent_mode_off_restores_the_cards(registry):
    registry.set_agent_mode(True)
    registry.set_agent_mode(False)

    assert registry.needs_approval("file_write", {"path": "a.py"}) is True
    assert registry.needs_approval("shell_exec", {"command": "pytest"}) is True


# ── Edit listener ───────────────────────────────────────────────────


@pytest.fixture
def edits(registry):
    seen: list[tuple[str, bytes | None, bytes]] = []
    registry.set_agent_edit_listener(
        lambda rel, before, after, _root, _command: seen.append((rel, before, after))
    )
    return seen


@exact_bytes
async def test_new_file_is_reported_with_no_original(registry, edits, project):
    registry.set_agent_mode(True)

    result = await registry.execute("file_write", json.dumps({"path": "a.txt", "content": "hi\n"}))

    assert "Successfully wrote" in result
    assert edits == [("a.txt", None, b"hi\n")]


@exact_bytes
async def test_patch_is_reported_with_before_and_after(registry, edits, project):
    (project / "a.txt").write_text("one\ntwo\n")
    registry.set_agent_mode(True)

    await registry.execute(
        "file_patch", json.dumps({"path": "./a.txt", "old_text": "two", "new_text": "2"})
    )

    assert edits == [("a.txt", b"one\ntwo\n", b"one\n2\n")]


@exact_bytes
async def test_failed_edit_is_not_reported(registry, edits, project):
    (project / "a.txt").write_text("one\n")
    registry.set_agent_mode(True)

    result = await registry.execute(
        "file_patch", json.dumps({"path": "a.txt", "old_text": "missing", "new_text": "x"})
    )

    assert result.startswith("Error")
    assert edits == []


@exact_bytes
async def test_rewrite_with_identical_content_is_not_reported(registry, edits, project):
    (project / "a.txt").write_text("same\n")
    registry.set_agent_mode(True)

    await registry.execute("file_write", json.dumps({"path": "a.txt", "content": "same\n"}))

    assert edits == []


@exact_bytes
async def test_nothing_is_reported_outside_agent_mode(registry, edits, project):
    # With Agent mode off the user approved the edit on its card.
    await registry.execute("file_write", json.dumps({"path": "a.txt", "content": "hi\n"}))

    assert (project / "a.txt").read_text() == "hi\n"
    assert edits == []


@exact_bytes
async def test_a_failing_listener_does_not_fail_the_edit(registry, project):
    def boom(*_args):
        raise RuntimeError("listener broke")

    registry.set_agent_edit_listener(boom)
    registry.set_agent_mode(True)

    result = await registry.execute("file_write", json.dumps({"path": "a.txt", "content": "hi\n"}))

    assert "Successfully wrote" in result
    assert (project / "a.txt").read_text() == "hi\n"


async def test_the_original_is_reported_byte_for_byte(registry, edits, project):
    """CRLF endings and declared non-UTF-8 bytes must survive for the rollback."""
    original = b"# coding: latin-1\r\n# caf\xe9\r\n# line two\r\n"
    target = project / "legacy.py"
    target.write_bytes(original)
    registry.set_agent_mode(True)

    result = await registry.execute(
        "file_patch", json.dumps({"path": "legacy.py", "old_text": "two", "new_text": "2"})
    )

    assert result.startswith("Patched")
    assert target.read_bytes() == original.replace(b"two", b"2")
    assert len(edits) == 1
    assert edits[0][0] == "legacy.py"
    assert edits[0][1] == original


async def test_unknown_encoding_creates_no_agent_edit(registry, edits, project):
    target = project / "legacy.txt"
    original = b"caf\xe9\r\nline two\r\n"
    target.write_bytes(original)
    registry.set_agent_mode(True)
    result = await registry.execute(
        "file_patch", json.dumps({"path": "legacy.txt", "old_text": "two", "new_text": "2"})
    )
    assert result.startswith("Error")
    assert target.read_bytes() == original
    assert edits == []


# ── Edits made by auto-approved commands ────────────────────────────


@exact_bytes
async def test_a_formatter_run_is_reported_like_any_other_edit(registry, edits, project):
    """``ruff format`` rewrites files without going through the file tools."""
    (project / "a.py").write_text("x=1\n")
    (project / "b.py").write_text("y = 2\n")
    registry.set_agent_mode(True)

    async def formatter():
        (project / "a.py").write_text("x = 1\n")
        return "1 file reformatted"

    result = await registry._run_agent_command({"command": "ruff format ."}, formatter)

    assert result == "1 file reformatted"
    assert edits == [("a.py", b"x=1\n", b"x = 1\n")]


@exact_bytes
async def test_command_edits_carry_the_project_they_were_made_in(registry, project):
    seen = []
    registry.set_agent_edit_listener(
        lambda rel, _b, _a, root, command: seen.append((rel, root, command))
    )
    (project / "a.py").write_text("x=1\n")
    registry.set_agent_mode(True)

    async def formatter():
        (project / "a.py").write_text("x = 1\n")
        return "ok"

    await registry._run_agent_command({"command": "black ."}, formatter)
    await registry.execute("file_write", json.dumps({"path": "new.py", "content": "z = 3\n"}))

    # A command edit names the command; a file-tool edit has none.
    assert seen == [("a.py", project, "black ."), ("new.py", project, None)]


@exact_bytes
async def test_a_command_the_user_approved_is_not_tracked(registry, edits, project):
    """Only what ran without a card needs listing: the user saw the rest."""
    (project / "a.py").write_text("x=1\n")
    registry.set_agent_mode(True)

    async def sed():
        (project / "a.py").write_text("x = 1\n")
        return "ok"

    await registry._run_agent_command({"command": "sed -i s/=/==/ a.py"}, sed)

    assert edits == []


@exact_bytes
async def test_commands_are_not_tracked_outside_agent_mode(registry, edits, project):
    (project / "a.py").write_text("x=1\n")

    async def formatter():
        (project / "a.py").write_text("x = 1\n")
        return "ok"

    await registry._run_agent_command({"command": "ruff format ."}, formatter)

    assert edits == []


@exact_bytes
async def test_shell_exec_goes_through_the_tracking(registry, edits, project, monkeypatch):
    from polyglot_ai.core.ai.tools import shell_tools

    (project / "a.py").write_text("x=1\n")
    registry.set_agent_mode(True)

    async def fake_shell_exec(_sandbox, _args):
        (project / "a.py").write_text("x = 1\n")
        return "1 file reformatted"

    monkeypatch.setattr(shell_tools, "shell_exec", fake_shell_exec)

    result = await registry.execute("shell_exec", json.dumps({"command": "ruff format ."}))

    assert result == "1 file reformatted"
    assert edits == [("a.py", b"x=1\n", b"x = 1\n")]


# ── The user saving while a command runs ────────────────────────────


@pytest.fixture
def bus_registry(project):
    """A registry whose file_ops shares a bus with "the editor"."""
    bus = EventBus()
    file_ops = FileOperations(bus)
    file_ops.set_project_root(project)
    registry = ToolRegistry(Sandbox(project), file_ops)
    registry.set_agent_mode(True)
    seen: list[tuple[str, bytes | None, bytes | None]] = []
    registry.set_agent_edit_listener(
        lambda rel, before, after, _root, _command: seen.append((rel, before, after))
    )

    def editor_save(name: str, text: str) -> None:
        (project / name).write_text(text)
        bus.emit("file:saved", path=str(project / name))

    return registry, seen, editor_save


@exact_bytes
async def test_a_file_the_user_saves_during_a_command_is_not_an_agent_edit(bus_registry, project):
    """Saving in the editor while the tests run must not be listed.

    It was recorded as the agent's change, and rolling that back
    restored the pre-save content without asking, discarding the save.
    """
    registry, seen, editor_save = bus_registry
    (project / "mine.py").write_text("draft\n")
    (project / "a.py").write_text("x=1\n")

    async def tests_running():
        editor_save("mine.py", "my finished work\n")
        (project / "a.py").write_text("x = 1\n")  # the command's own change
        return "ok"

    await registry._run_agent_command({"command": "ruff format ."}, tests_running)

    assert seen == [("a.py", b"x=1\n", b"x = 1\n")]


@exact_bytes
async def test_a_command_edit_on_top_of_a_user_save_rolls_back_to_the_save(bus_registry, project):
    registry, seen, editor_save = bus_registry
    (project / "mine.py").write_text("draft\n")

    async def formatter():
        editor_save("mine.py", "x=1\n")
        (project / "mine.py").write_text("x = 1\n")  # then the formatter gets to it
        return "ok"

    await registry._run_agent_command({"command": "ruff format ."}, formatter)

    # From the user's saved version, never from the older draft.
    assert seen == [("mine.py", b"x=1\n", b"x = 1\n")]


@exact_bytes
async def test_saves_are_only_watched_while_the_command_runs(bus_registry, project):
    registry, seen, editor_save = bus_registry
    (project / "a.py").write_text("x=1\n")

    async def formatter():
        (project / "a.py").write_text("x = 1\n")
        return "ok"

    await registry._run_agent_command({"command": "ruff format ."}, formatter)
    editor_save("a.py", "x = 2\n")

    assert seen == [("a.py", b"x=1\n", b"x = 1\n")]
    assert registry._file_ops.event_bus._subscribers["file:saved"] == []


# ── Stopping ────────────────────────────────────────────────────────


@exact_bytes
async def test_a_stopped_command_still_reports_what_it_changed(registry, edits, project):
    """Stop pressed mid-format: the files already rewritten stay rewritten."""
    import asyncio

    (project / "a.py").write_text("x=1\n")
    (project / "b.py").write_text("y=2\n")
    registry.set_agent_mode(True)
    started = asyncio.Event()

    async def formatter():
        (project / "a.py").write_text("x = 1\n")
        started.set()
        await asyncio.sleep(30)  # still working on b.py when Stop arrives
        (project / "b.py").write_text("y = 2\n")
        return "done"

    task = asyncio.ensure_future(registry._run_agent_command({"command": "black ."}, formatter))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert edits == [("a.py", b"x=1\n", b"x = 1\n")]


@exact_bytes
async def test_a_stop_during_a_file_write_still_records_the_edit(registry, edits, project):
    """The write finishes in its worker thread whether or not we wait."""
    import asyncio

    registry.set_agent_mode(True)
    started = asyncio.Event()

    async def write_in_progress():
        started.set()
        await asyncio.sleep(0.05)  # Stop arrives while the write is under way
        (project / "a.txt").write_text("hi\n")
        return "Successfully wrote to a.txt"

    task = asyncio.ensure_future(
        registry._run_file_edit("file_write", {"path": "a.txt"}, write_in_progress)
    )
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert (project / "a.txt").read_text() == "hi\n"
    assert edits == [("a.txt", None, b"hi\n")]


@exact_bytes
async def test_a_stop_before_the_write_starts_writes_nothing(registry, edits, project):
    import asyncio

    registry.set_agent_mode(True)
    task = asyncio.ensure_future(
        registry.execute("file_write", json.dumps({"path": "a.txt", "content": "hi\n"}))
    )
    await asyncio.sleep(0)  # scheduled, still reading the file's current state
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    assert not (project / "a.txt").exists()
    assert edits == []
