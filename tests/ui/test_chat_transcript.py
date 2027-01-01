"""Chat transcript behaviour with real Qt documents and simulated provider output."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QTextTable
from PyQt6.QtWidgets import QDialog, QPlainTextEdit, QPushButton, QFileDialog

from polyglot_ai.core.ai.context import ContextBuilder
from polyglot_ai.core.ai.models import Conversation, Message, StreamChunk
from polyglot_ai.ui.panels.chat_markdown import ChatMarkdown
from polyglot_ai.ui.panels.chat_message import ChatMessage
from polyglot_ai.ui.panels.chat_panel import ChatPanel
from polyglot_ai.ui.panels.chat_transcript import ToolActivity


@pytest.fixture
def panel(qtbot):
    widget = ChatPanel()
    qtbot.addWidget(widget)
    widget.resize(620, 520)
    widget.show()
    widget._welcome.hide()
    return widget


def test_table_in_transcript_is_a_table(qtbot):
    msg = ChatMessage("assistant", "| Path | Contents |\n| --- | --- |\n| `ansible/` | playbook |")
    qtbot.addWidget(msg)
    doc = msg._content_label.document()
    table = doc.find("playbook").currentTable()
    assert isinstance(table, QTextTable)
    assert (table.rows(), table.columns()) == (2, 2)
    assert "|" not in doc.toPlainText()


def test_safe_markdown():
    renderer = ChatMarkdown()
    html = renderer.render("""<img src="file:///tmp/test">

[bad](snippet:0) [local](file:///etc/passwd) ![image](https://example.com/image)
[good](https://example.com)

> quote

- [x] done
  - nested
- [ ] later

```python
print("<b>")
```
""")
    assert "<img" not in html and 'href="file:' not in html and "example.com/image" not in html
    assert "<a " in html and 'href="https://example.com"' in html
    assert 'href="snippet:0">bad' not in html
    assert "☑" in html and "☐" in html and html.count("<ul>") == 2
    assert "<blockquote>" in html and "<span" in html and "&lt;b&gt;" in html


def test_activity_group_and_failure(panel):
    panel._add_tool_activity("Read file", '{"path":"file.txt"}', "ok", 0.2)
    group = panel.findChild(ToolActivity)
    assert group.details.isHidden()
    panel._add_tool_activity("Ran command", "{}", "Error: <b>failed</b>", 0.4)
    assert len(panel.findChildren(ToolActivity)) == 1
    assert "2 tool calls · 0.6s · 1 failed" in group.toggle.text()
    assert not group.details.isHidden()
    assert not group.findChildren(QPlainTextEdit)
    group.details.findChildren(QPushButton)[1].click()
    assert "Error: <b>failed</b>" in group.findChild(QPlainTextEdit).toPlainText()
    panel._add_message_widget("user", "next")
    panel._add_tool_activity("Read file", "{}", "ok")
    assert len(panel.findChildren(ToolActivity)) == 2


def test_scroll_pauses_and_resumes(panel, qtbot):
    area = panel._scroll
    bar = area.verticalScrollBar()
    panel._add_message_widget("assistant", "line\n" * 100)
    qtbot.waitUntil(lambda: bar.maximum() > 300 and bar.value() == bar.maximum())
    area.request_scroll()
    bar.setValue(60)
    panel._add_message_widget("assistant", "more\n" * 20)
    qtbot.wait(100)
    assert bar.value() == 60 and area.latest.isVisible()
    area.latest.click()
    assert bar.value() == bar.maximum() and area.latest.isHidden()
    panel._add_message_widget("assistant", "end\n" * 20)
    qtbot.wait(100)
    assert bar.value() == bar.maximum()


def test_bookmark_search_and_reset(panel, qtbot):
    panel._add_message_widget("assistant", "matches one")
    panel._add_message_widget("assistant", "matches two")
    qtbot.wait(10)
    msg = panel.findChildren(ChatMessage)[1]
    msg.bookmark.click()
    panel._find_btn.click()
    search = panel._transcript_search
    search.query.setText("matches")
    search.find()
    assert search.current is not msg
    search.star.click()
    search.find()
    assert search.current is msg and search.status.text() == "1/1"
    panel._new_conversation()
    assert search.current is None and search.isHidden()


def test_project_links_recheck_paths(panel, tmp_path):
    (tmp_path / "folder").mkdir()
    file = tmp_path / "name.py"
    file.write_text("print(1)")
    (tmp_path / ".env").write_text("SECRET")
    panel.file_explorer = SimpleNamespace(project_root=tmp_path, reveal_path=Mock())
    panel.editor_panel = Mock()
    msg = panel._make_message(
        "assistant", "`name.py:7` `folder/` `.env` `../escaped` [bad](project:0)"
    )
    panel._message_layout.addWidget(msg)
    assert list(msg.markdown.refs.values()) == [("name.py", 7), ("folder/", None)]
    msg._on_link_clicked(QUrl("project:0"))
    panel.editor_panel.open_file_at.assert_called_once_with(file, 7)
    msg._on_link_clicked(QUrl("project:1"))
    panel.file_explorer.reveal_path.assert_called_once_with(tmp_path / "folder")
    file.unlink()
    file.symlink_to(tmp_path / ".env")
    msg._on_link_clicked(QUrl("project:0"))
    assert panel.editor_panel.open_file_at.call_count == 1


def test_snippets_require_explicit_review(panel, tmp_path, monkeypatch):
    panel.file_explorer = SimpleNamespace(project_root=tmp_path)
    msg = panel._make_message(
        "assistant", "```python example.py\nprint(1)\n```\n\n```sh\necho hello\n```"
    )
    panel._message_layout.addWidget(msg)
    msg.on_apply_code = Mock()
    msg.on_run_command = Mock()
    msg.set_usage(200, 10, complete=True)
    assert "200 in" in msg._meta.text()
    keys = {value[0]: QUrl(key) for key, value in msg.markdown.snippets.items()}
    previews = []

    def reject(dialog):
        previews.append(dialog.findChild(QPlainTextEdit).toPlainText())
        return 0

    monkeypatch.setattr(QDialog, "exec", reject)
    for key in ("Diff", "Apply", "Run"):
        msg._on_link_clicked(keys[key])
    assert "+print(1)" in previews[0] and previews[-1] == "echo hello"
    msg.on_apply_code.assert_not_called()
    msg.on_run_command.assert_not_called()
    monkeypatch.setattr(QDialog, "exec", lambda self: 1)
    msg._on_link_clicked(keys["Run"])
    msg.on_run_command.assert_called_once_with("echo hello")
    msg._on_link_clicked(keys["Apply"])
    msg.on_apply_code.assert_called_once_with(
        [dict(path="example.py", content="print(1)", language="python")]
    )
    panel.file_explorer.project_root = tmp_path.parent
    msg._on_link_clicked(keys["Run"])
    assert msg.on_run_command.call_count == 1
    dest = tmp_path / "saved.txt"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(dest), ""))
    msg._on_link_clicked(keys["Save"])
    assert dest.read_text() == "echo hello\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["length", None, "stop"])
async def test_stream_action_gating(panel, tmp_path, finish):
    async def stream_chat(**kwargs):
        yield StreamChunk(delta_content="```sh\necho hi\n```", finish_reason=finish)

    panel.file_explorer = SimpleNamespace(project_root=tmp_path)
    provider = SimpleNamespace(display_name="test", stream_chat=stream_chat)
    panel._provider_manager = SimpleNamespace(
        get_provider_for_model=lambda _: (provider, "gpt-5.5")
    )
    panel._get_selected_model = lambda: ("openai:gpt-5.5", "GPT")
    panel._current_conversation = Conversation(messages=[Message(role="user", content="hello")])
    await panel._stream_response()
    msg = next(m for m in panel.findChildren(ChatMessage) if m._role == "assistant")
    actions = {v[0] for v in msg.markdown.snippets.values()}
    assert "Copy" in actions and ("Run" in actions) == (finish == "stop")


@pytest.mark.asyncio
async def test_history_groups_tools_and_restores_bookmark(panel):
    panel._db = SimpleNamespace(
        fetchone=AsyncMock(return_value={"model": "gpt-5.5", "title": "Build"}),
        get_messages=AsyncMock(
            return_value=[
                dict(
                    role="assistant",
                    content="Checking",
                    tool_calls=[dict(id="a", function=dict(name="git_status", arguments="{}"))],
                ),
                dict(role="tool", content="clean", tool_call_id="a"),
                dict(
                    id=7,
                    role="assistant",
                    content="```bash\necho done\n```",
                    model="Gemini",
                    tokens_out=13,
                ),
            ]
        ),
    )
    panel._settings = {"chat.bookmark.7": True}
    await panel._load_conversation(1)
    assert panel._header_label.text() == "Build"
    assert panel.findChild(ToolActivity).count == 1
    first, last = panel.findChildren(ChatMessage)
    assert first._action_widget.isHidden() and not last._action_widget.isHidden()
    assert last.bookmark.isChecked() and "13 out" in last._meta.text()
    assert not last.markdown.actions
    assert len(panel._current_conversation.messages) == 3


def test_modes_are_exclusive(panel):
    panel._agent_btn.click()
    assert panel.agent_mode() and not panel._chat_btn.isChecked()
    panel._plan_btn.click()
    assert panel._plan_mode and not panel.agent_mode()
    panel._chat_btn.click()
    assert panel._chat_btn.isChecked() and not panel.agent_mode() and not panel._plan_mode


def test_pins_exclusions_and_off_mode(tmp_path):
    (tmp_path / "included.py").write_text("included_content")
    (tmp_path / "skip.py").write_text("excluded_content")
    (tmp_path / ".env").write_text("hidden_content")
    builder = ContextBuilder(tmp_path)
    options = dict(pinned=["included.py", "skip.py", ".env"], excluded={"skip.py"})
    prompt = builder.build_augmented_prompt("task", **options)
    assert (
        "included_content" in prompt
        and "excluded_content" not in prompt
        and "hidden_content" not in prompt
    )
    assert "included_content" not in builder.build_augmented_prompt("task", mode="off", **options)
    builder.set_indexer(SimpleNamespace(is_ready=True, query=lambda *a, **k: [("skip.py", 1)]))
    prompt = builder.build_augmented_prompt(
        "task", active="skip.py", selection="excluded_selection", **options
    )
    assert "excluded_selection" not in prompt and "excluded_content" not in prompt


def test_shell_body_is_not_a_file_header():
    from polyglot_ai.core.ai.code_applier import parse_code_blocks

    assert parse_code_blocks("```bash\npwd\nls\n```") == []
    assert parse_code_blocks("```text notes.txt\n    indented\n```")[0]["content"] == "    indented"


def test_window_find_routes_to_chat_and_steps_every_match(panel, qtbot):
    from polyglot_ai.ui.main_window import MainWindow

    window = SimpleNamespace(_chat_panel=panel, _editor_panel=Mock())
    panel._add_message_widget("assistant", "result and result")
    qtbot.waitUntil(panel.findChild(ChatMessage).isVisible)
    panel.activateWindow()
    panel._input.setFocus()
    qtbot.waitUntil(panel._input.hasFocus)
    MainWindow._forward_find(window)
    search = panel._transcript_search
    assert search.isVisible()
    search.query.setText("result")
    search.find()
    assert search.status.text() == "1/2"
    search.find()
    assert search.status.text() == "2/2"
    search.find(True)
    assert search.status.text() == "1/2"
    window._editor_panel.show_find_bar.assert_not_called()


def test_changed_file_invalidates_review(panel, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    panel.file_explorer = SimpleNamespace(project_root=tmp_path)
    msg = panel._make_message("assistant", "```text notes.txt\nnext\n```")
    panel._message_layout.addWidget(msg)
    msg.set_usage(complete=True)
    msg.on_apply_code = Mock()

    def concurrent_edit(dialog):
        (tmp_path / "notes.txt").write_text("unsaved")
        return 1

    monkeypatch.setattr(QDialog, "exec", concurrent_edit)
    monkeypatch.setattr(QMessageBox, "warning", Mock())
    key = next(key for key, value in msg.markdown.snippets.items() if value[0] == "Apply")
    msg._on_link_clicked(QUrl(key))
    msg.on_apply_code.assert_not_called()
    QMessageBox.warning.assert_called_once()


@pytest.mark.asyncio
async def test_context_choices_stay_with_project(panel, tmp_path):
    root = tmp_path / "one"
    other = tmp_path / "two"
    for directory in [root, other]:
        directory.mkdir()
        (directory / "lib.py").write_text("lib_body")
    panel.file_explorer = SimpleNamespace(project_root=root)
    panel._context_builder = ContextBuilder(root)
    panel._pin_context(root, "lib.py")
    assert "lib_body" in await panel._project_prompt("help", "")
    panel.file_explorer.project_root = other
    panel._context_builder.set_project_root(other)
    panel._context_builder.set_indexer(SimpleNamespace(is_ready=True, query=lambda *a, **kw: []))
    assert "lib_body" not in await panel._project_prompt("help", "")


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_project_welcome_commands_draft_only(qtbot, monkeypatch, tmp_path, theme):
    from polyglot_ai.ui import theme_colors as tc

    monkeypatch.setattr(tc, "_current_theme", theme)
    panel = ChatPanel()
    qtbot.addWidget(panel)
    panel.resize(430, 720)
    panel.show()
    welcome = panel._welcome
    assert welcome.open_project.isVisible() and welcome.settings.isVisible()
    assert "Gemini" in welcome.tip.text() and "Claude" in welcome.tip.text()
    assert {k for k, v in welcome.commands.items() if v.isVisible()} == {"help", "status"}
    panel._action_open_project = Mock()
    panel._action_settings = Mock()
    welcome.settings.click()
    welcome.open_project.click()
    panel._action_open_project.trigger.assert_called_once()
    panel._action_settings.trigger.assert_called_once()
    project = tmp_path / ("<folder>" + "x" * 140)
    monkeypatch.setattr(panel, "_get_project_root", lambda: project)
    panel.set_provider_manager(SimpleNamespace(has_providers=True))
    assert welcome.project.full_text() == project.name
    assert not welcome.settings.isVisible() and not welcome.open_project.isVisible()
    assert welcome.minimumSizeHint().width() < 400
    assert {k for k, v in welcome.commands.items() if v.isVisible()} == {
        "loop",
        "review",
        "audit",
        "test",
        "explain",
        "pr",
    }
    assert "unstaged" in welcome.commands["review"].toolTip()
    submissions = []
    panel._input.submit_requested.connect(lambda: submissions.append(1))
    for command, button in welcome.commands.items():
        if button.isVisible():
            button.click()
            assert panel._input.toPlainText() == f"/{command} "
            assert panel._input.textCursor().atEnd()
            assert not button.isEnabled()
            panel._input.clear()
    assert not submissions
    panel._input.setPlainText("keep this draft")
    welcome.commands["review"].click()
    assert panel._input.toPlainText() == "keep this draft"
    panel._input.clear()
    monkeypatch.setattr(panel._attachments, "has_pending", lambda: True)
    welcome.commands["audit"].click()
    assert panel._input.document().isEmpty()
    monkeypatch.setattr(panel, "_get_project_root", lambda: None)
    panel._refresh_welcome()
    assert welcome.open_project.isVisible() and not welcome.commands["loop"].isVisible()
