"""Project file preferences across independent chat and SQLite sessions."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QDialog, QListWidget, QPushButton

from polyglot_ai.core import async_utils
from polyglot_ai.core.ai.context import ContextBuilder
from polyglot_ai.core.database import Database
from polyglot_ai.core.settings import SettingsManager
from polyglot_ai.ui.panels.chat_panel import ChatPanel


@pytest.fixture
def session(qtbot, tmp_path, monkeypatch):
    original = async_utils.safe_task

    @asynccontextmanager
    async def start(root):
        tasks = []

        def track(coro, **kwargs):
            task = original(coro, **kwargs)
            tasks.append(task)
            return task

        monkeypatch.setattr(async_utils, "safe_task", track)
        db = Database(tmp_path / "settings.db")
        await db.init()
        try:
            settings = SettingsManager(db)
            await settings.load()
            chat = ChatPanel()
            qtbot.addWidget(chat)
            chat._settings = settings
            chat.file_explorer = SimpleNamespace(project_root=root)
            builder = ContextBuilder(root.resolve())
            builder.set_indexer(
                SimpleNamespace(is_ready=True, query=lambda *a, **kw: [("skip.py", 1)])
            )
            chat.set_context_builder(builder)
            await asyncio.gather(*tasks)
            yield chat
        finally:
            await asyncio.gather(*tasks)
            await db.close()

    return start


def choose(monkeypatch, chat, changes, *, accept=True):
    """Use the real file list and buttons without starting a nested Qt loop."""

    def interact(dialog):
        files = dialog.findChild(QListWidget)
        items = {
            files.item(i).data(Qt.ItemDataRole.UserRole): files.item(i)
            for i in range(files.count())
        }
        buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
        for path, mode in changes.items():
            files.clearSelection()
            items[path].setSelected(True)
            buttons[mode].click()
        return int(accept)

    monkeypatch.setattr(QDialog, "exec", interact)
    chat._manage_context()


@pytest.mark.asyncio
async def test_reopen_projects_with_identical_names_and_different_rules(
    session, tmp_path, monkeypatch
):
    a = tmp_path / "a" / "app"
    b = tmp_path / "b" / "app"
    for root in (a, b):
        root.mkdir(parents=True)
        (root / "skip.py").write_text("automatic_excerpt")
        (root / "extra.py").write_text("priority_excerpt")
    async with session(a) as chat:
        choose(monkeypatch, chat, {"skip.py": "Exclude", "extra.py": "Pin"})
        assert chat._manage_btn.text() == "Files (2)"
    async with session(b) as chat:
        assert chat._manage_btn.text() == "Files"
        prompt = await chat._project_prompt("review", "")
        assert "automatic_excerpt" in prompt and "priority_excerpt" not in prompt
        chat._pin_context(b, "skip.py")
        chat.file_explorer.project_root = a
        chat.refresh_project_files()
        assert chat._manage_btn.text() == "Files (2)"
        assert chat._input._project_files == []
    async with session(a) as chat:
        assert chat._manage_btn.text() == "Files (2)"
        prompt = await chat._project_prompt("review", "")
        assert "priority_excerpt" in prompt and "automatic_excerpt" not in prompt
    async with session(b) as chat:
        assert chat._rules_for(b) == {"skip.py": "Pin"}


@pytest.mark.asyncio
async def test_link_pin_cancel_and_reset_survive_restart(session, tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "extra.py").write_text("priority_excerpt")
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    async with session(alias) as chat:
        msg = chat._make_message("assistant", "`extra.py`")
        chat._message_layout.addWidget(msg)
        msg.on_pin("extra.py")
        choose(monkeypatch, chat, {"extra.py": "Exclude"}, accept=False)
    async with session(root) as chat:
        assert chat._manage_btn.text() == "Files (1)"
        assert "priority_excerpt" in await chat._project_prompt("review", "")
        choose(monkeypatch, chat, {"extra.py": "Auto"})
        assert chat._manage_btn.text() == "Files"
    async with session(alias) as chat:
        assert chat._rules_for(root) == {}
        assert "priority_excerpt" not in await chat._project_prompt("review", "")


def test_bad_saved_rules_do_not_enter_context(qtbot, tmp_path):
    chat = ChatPanel()
    qtbot.addWidget(chat)
    chat._settings = {
        chat._context_key(tmp_path): {
            "../outside": "Pin",
            "/absolute": "Pin",
            "bad.py": "other",
            "keep.py": "Exclude",
        },
        chat._context_key(tmp_path / "other"): ["unexpected"],
    }
    assert chat._rules_for(tmp_path) == {"keep.py": "Exclude"}
    assert chat._rules_for(tmp_path / "other") == {}
