"""The app's backups never reach a commit, and the commit tool works.

Polyglot AI keeps a copy of each file it edits in a ``.polyglot-backups``
folder next to it. Those copies can hold old secrets. Each folder now
ignores itself in Git, but folders made by older versions didn't, and
the AI's commit tool staged everything with ``git add -A``. That tool
also never worked: the sandbox's read-only git rule refused its own
``git add`` even after the user approved the commit.

Pinned here: the commit tool commits, from a project that is a subfolder
of its repository too, and leaves backups out; approval lifts the
sandbox's read-only git rule but not its protections against code
injection or global config changes; and opening a project protects the
backup folders already in it.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from polyglot_ai.core.ai.code_applier import protect_existing_backups
from polyglot_ai.core.ai.tools.git_tools import git_commit
from polyglot_ai.core.sandbox import Sandbox

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _git(root, *args) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "core.autocrlf", "false")
    return root


def _old_backups(folder):
    """A backup folder as older versions left it: no ignore file."""
    backups = folder / ".polyglot-backups"
    backups.mkdir(parents=True)
    (backups / "a.py.20260101_120000.bak").write_text("API_KEY=old\n", encoding="utf-8")
    return backups


# ── The commit tool ─────────────────────────────────────────────────


@needs_git
def test_the_commit_tool_commits_and_leaves_backups_out(repo):
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    _old_backups(repo / "src")
    (repo / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")

    result = asyncio.run(git_commit(Sandbox(repo), {"message": "First"}))

    assert result.startswith("Commit successful")
    assert sorted(_git(repo, "show", "--name-only", "--format=", "HEAD").split()) == [
        "a.py",
        "src/b.py",
    ]
    assert _git(repo, "log", "-1", "--format=%s") == "First\n"
    assert "src/.polyglot-backups/" in _git(repo, "status", "--porcelain")


@needs_git
def test_the_commit_tool_works_from_a_subfolder_project(repo):
    (repo / "app").mkdir()
    (repo / "app" / "main.py").write_text("m\n", encoding="utf-8")
    (repo / "top.py").write_text("t\n", encoding="utf-8")

    result = asyncio.run(git_commit(Sandbox(repo / "app"), {"message": "All"}))

    assert result.startswith("Commit successful")
    # As ``git add -A`` did: the whole repository.
    assert sorted(_git(repo, "show", "--name-only", "--format=", "HEAD").split()) == [
        "app/main.py",
        "top.py",
    ]


@needs_git
def test_nothing_to_commit_is_reported_not_hidden(repo):
    result = asyncio.run(git_commit(Sandbox(repo), {"message": "Empty"}))
    assert result.startswith("Commit failed")


def test_a_commit_needs_a_message(tmp_path):
    assert asyncio.run(git_commit(Sandbox(tmp_path), {})) == "Error: No commit message provided"


def test_the_commit_tool_always_asks_first():
    from polyglot_ai.core.ai.tools import ToolRegistry

    registry = ToolRegistry()
    assert registry.needs_approval("git_commit", {"message": "m"})
    registry.set_agent_mode(True)
    assert registry.needs_approval("git_commit", {"message": "m"})


# ── The sandbox's git rule ──────────────────────────────────────────


@pytest.mark.parametrize(
    "command", ["git add -A", "git commit -m x", "git push", "git config user.name x"]
)
def test_approval_lifts_the_read_only_git_rule(tmp_path, command):
    sandbox = Sandbox(tmp_path)
    assert not sandbox.validate_command(command)[0]
    assert sandbox.validate_command(command, user_approved=True)[0]


@pytest.mark.parametrize(
    "command",
    [
        "git -c core.pager=evil status",
        "git --exec-path=/tmp status",
        "git config --global user.name x",
        "git -C /etc status",
        "git add -A; rm -rf /",
    ],
    ids=["dash-c", "exec-path", "global-config", "dash-C-outside", "shell-operator"],
)
def test_approval_does_not_lift_the_protections(tmp_path, command):
    assert not Sandbox(tmp_path).validate_command(command, user_approved=True)[0]


def test_read_only_git_still_runs_without_asking(tmp_path):
    assert Sandbox(tmp_path).validate_command("git status")[0]


# ── Backup folders already in a project ─────────────────────────────


@needs_git
def test_old_backup_folders_are_protected(repo):
    first = _old_backups(repo / "src")
    second = _old_backups(repo / "tests" / "unit")
    (repo / "a.py").write_text("x\n", encoding="utf-8")

    assert protect_existing_backups(repo) == 2

    for folder in (first, second):
        assert (folder / ".gitignore").read_text(encoding="utf-8").strip().endswith("*")
    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == "?? a.py\n"


def test_dependency_folders_are_not_searched(tmp_path):
    hidden = _old_backups(tmp_path / "node_modules" / "pkg")
    assert protect_existing_backups(tmp_path) == 0
    assert not (hidden / ".gitignore").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges")
def test_a_symlinked_backup_folder_is_left_alone(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (project / ".polyglot-backups").symlink_to(elsewhere, target_is_directory=True)

    protect_existing_backups(project)

    assert not (elsewhere / ".gitignore").exists()


@pytest.mark.asyncio
async def test_opening_a_project_protects_its_backup_folders(tmp_path):
    from polyglot_ai.core.bridge import EventBus
    from polyglot_ai.constants import EVT_PROJECT_OPENED
    from polyglot_ai.core.file_ops import FileOperations
    from polyglot_ai.startup.ui_wiring import wire_project_events

    project = tmp_path / "project"
    backups = _old_backups(project / "src")
    bus = EventBus()
    window = MagicMock()
    window._file_explorer = SimpleNamespace(extra_folders=[], folders_changed=MagicMock())
    chat = MagicMock()
    chat.populate_conversations = AsyncMock()
    mcp = MagicMock()
    mcp.get_tool_definitions.return_value = []
    mcp.connect_all = AsyncMock()
    context = MagicMock()
    context.set_extra_folders = MagicMock()
    wire_project_events(
        bus, window, chat, MagicMock(), FileOperations(bus), context, mcp, None, None
    )

    bus.emit(EVT_PROJECT_OPENED, path=str(project))
    for _ in range(100):
        if (backups / ".gitignore").exists():
            break
        await asyncio.sleep(0.02)

    assert (backups / ".gitignore").exists()


@needs_git
@pytest.mark.parametrize("subfolder", [False, True])
def test_pre_staged_backup_blocks_commit_without_changing_index(repo, subfolder):
    folder = _old_backups(repo / "src")
    _git(repo, "add", "-f", str(folder))
    if subfolder:
        _git(repo, "commit", "-qm", "previous")
        (folder / "new.bak").write_text("old file")
        _git(repo, "add", "-f", str(folder))
    before = _git(repo, "ls-files", "--stage")
    (repo / "new.txt").write_text("keep unstaged")
    result = asyncio.run(
        git_commit(Sandbox(repo / "src" if subfolder else repo), {"message": "blocked"})
    )
    assert "already staged" in result
    assert _git(repo, "ls-files", "--stage") == before
    assert "?? new.txt" in _git(repo, "status", "--porcelain")


@needs_git
def test_staged_backup_removal_can_be_committed(repo):
    folder = _old_backups(repo)
    _git(repo, "add", "-f", str(folder))
    _git(repo, "commit", "-qm", "previous")
    _git(repo, "rm", "--cached", "-r", str(folder))
    result = asyncio.run(git_commit(Sandbox(repo), {"message": "remove old backups"}))
    assert result.startswith("Commit successful")
    assert ".bak" not in _git(repo, "ls-tree", "-r", "--name-only", "HEAD")
