"""Conversation sidebar actions — rename, delete, pin, export, search, context menu.

Extracted from ``chat_panel.py``. These are the right-click-menu actions
and the search-filter behaviour of the conversation list sidebar. They
all operate on the panel's ``_conv_list`` widget and its ``_db`` — the
panel owns the widget and the DB; this module owns the actions.

Lifecycle methods (populate, load, create-new, clear) are *not* here —
they're too entangled with the panel's message-rendering state
(`_message_layout`, `_welcome`, `_persisted_message_count`, etc.) to
extract cleanly without a bigger refactor.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QFileDialog,
    QInputDialog,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
)

from polyglot_ai.ui import theme_colors as tc

if TYPE_CHECKING:
    from polyglot_ai.ui.panels.chat_panel import ChatPanel

logger = logging.getLogger(__name__)


def show_context_menu(panel: "ChatPanel", position) -> None:
    """Right-click menu for a conversation row.

    Hooked up to ``_conv_list.customContextMenuRequested``. Does
    nothing if the click isn't over an item.
    """
    item = panel._conv_list.itemAt(position)
    if not item:
        return

    conv_id = item.data(Qt.ItemDataRole.UserRole)
    menu = QMenu(panel)
    menu.setStyleSheet(f"""
        QMenu {{
            background-color: {tc.get("bg_surface_overlay")};
            border: 1px solid {tc.get("border_menu")};
            padding: 4px 0;
            color: {tc.get("text_primary")};
            font-size: {tc.FONT_MD}px;
        }}
        QMenu::item {{ padding: 4px 20px; }}
        QMenu::item:selected {{ background-color: {tc.get("bg_active")}; }}
        QMenu::separator {{
            height: 1px;
            background: {tc.get("border_menu")};
            margin: 4px 8px;
        }}
    """)

    rename_act = menu.addAction("Rename...")
    rename_act.triggered.connect(lambda: rename(panel, item, conv_id))

    pin_act = menu.addAction("Pin / Unpin")
    pin_act.triggered.connect(lambda: pin(panel, conv_id))

    # Move-to-category submenu. The four entries match the filter
    # tabs at the top of the sidebar; "All" is the reset option that
    # un-categorises a conversation.
    move_menu = menu.addMenu("Move to category")
    for label, value in (
        ("All", "all"),
        ("Work", "work"),
        ("Personal", "personal"),
        ("Research", "research"),
    ):
        # Bind ``value`` per iteration so each lambda captures its own
        # category string instead of the loop's last value.
        act = move_menu.addAction(label)
        act.triggered.connect(lambda _checked=False, c=value: set_category(panel, conv_id, c))

    menu.addSeparator()

    export_act = menu.addAction("Export as Markdown...")
    export_act.triggered.connect(lambda: export(panel, conv_id))

    menu.addSeparator()

    delete_act = menu.addAction("Delete")
    delete_act.triggered.connect(lambda: delete(panel, item, conv_id))

    menu.exec(panel._conv_list.viewport().mapToGlobal(position))


def set_category(panel: "ChatPanel", conv_id: int, category: str) -> None:
    """Persist a new category for a conversation and refresh the sidebar.

    Triggers ``populate_conversations`` so the row immediately appears
    under the right filter tab — without the refresh, the list keeps
    showing the old position until the next reload.
    """
    if not panel._db:
        return
    from polyglot_ai.core.async_utils import safe_task

    async def _do_set() -> None:
        await panel._db.set_conversation_category(conv_id, category)
        # Re-populate so the item moves to the right category bucket.
        await panel.populate_conversations()

    safe_task(_do_set(), name="db_set_category")


def rename(panel: "ChatPanel", item: QListWidgetItem, conv_id: int) -> None:
    """Prompt for a new title and persist it."""
    new_name, ok = QInputDialog.getText(panel, "Rename Conversation", "New name:", text=item.text())
    if ok and new_name:
        item.setText(new_name)
        item.setToolTip(new_name)
        if (
            getattr(panel, "_current_conversation", None)
            and panel._current_conversation.id == conv_id
        ):
            panel._set_title(new_name)
        if panel._db:
            from polyglot_ai.core.async_utils import safe_task

            safe_task(panel._db.rename_conversation(conv_id, new_name), name="db_rename")


def delete(panel: "ChatPanel", item: QListWidgetItem, conv_id: int) -> None:
    """Confirm and delete. If the deleted conversation is the active
    one, start a fresh conversation so the panel isn't left showing
    orphaned messages.

    Uses an explicit ``QMessageBox`` instance (not ``QMessageBox.question``)
    so we can: (a) give it enough vertical room that the buttons aren't
    clipped by the window-manager's default compact sizing, (b) default
    to ``No`` so an accidental Enter doesn't delete, and (c) truncate the
    conversation title to keep the message a sane single line.
    """
    if panel._busy_with_run("delete a conversation"):
        return
    # Keep the title readable in the dialog even for long titles
    display_title = item.text()
    if len(display_title) > 50:
        display_title = display_title[:47] + "…"

    box = QMessageBox(panel)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("Delete Conversation")
    box.setText(f"Delete '{display_title}'?")
    box.setInformativeText("This cannot be undone.")
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
    box.setDefaultButton(QMessageBox.StandardButton.No)
    # Give the dialog enough room that no theme / window manager clips
    # the button row. 420x160 is comfortable for two-line content plus
    # the standard button row.
    box.setMinimumWidth(420)

    if box.exec() == QMessageBox.StandardButton.Yes:
        row = panel._conv_list.row(item)
        panel._conv_list.takeItem(row)
        if panel._current_conversation and panel._current_conversation.id == conv_id:
            panel._new_conversation()
        if panel._db:
            from polyglot_ai.core.async_utils import safe_task

            safe_task(panel._db.delete_conversation(conv_id), name="db_delete")


def pin(panel: "ChatPanel", conv_id: int) -> None:
    """Toggle the pinned state of a conversation in the DB.

    The list is re-rendered by whichever UI path triggered the change
    (category filter, next populate call) — we don't force a refresh
    here to avoid fighting an in-flight list update.
    """
    if panel._db:
        from polyglot_ai.core.async_utils import safe_task

        safe_task(panel._db.pin_conversation(conv_id), name="db_pin")


def export(panel: "ChatPanel", conv_id: int) -> None:
    """Write the conversation to a Markdown file chosen via dialog."""
    path, _ = QFileDialog.getSaveFileName(
        panel, "Export Conversation", "conversation.md", "Markdown (*.md);;Text Files (*.txt)"
    )
    if not path:
        return

    async def _do_export():
        if not panel._db:
            return
        rows = await panel._db.fetchall("SELECT * FROM conversations WHERE id = ?", (conv_id,))
        conv = rows[0] if rows else {}
        messages = await panel._db.get_messages(conv_id)
        text = format_conversation_markdown(conv, messages)
        from polyglot_ai.core.async_utils import run_blocking

        await run_blocking(Path(path).write_text, text, "utf-8")

    from polyglot_ai.core.async_utils import safe_task

    safe_task(_do_export(), name="export_conversation")


def format_conversation_markdown(conv: dict, messages: list[dict]) -> str:
    """Render a conversation as Markdown: title, metadata, messages.

    Tool calls become fenced JSON blocks and tool results fenced text
    blocks, so agentic turns stay readable instead of dumping raw
    payloads mid-paragraph. Kept as a pure function for testability.
    """
    from datetime import datetime

    lines = [f"# {conv.get('title') or 'Conversation'}", ""]
    meta = [
        ("Model", conv.get("model")),
        ("Created", conv.get("created_at")),
        ("Updated", conv.get("updated_at")),
        ("Exported", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    ]
    lines += [f"- **{k}:** {v}" for k, v in meta if v]
    lines += ["", "---", ""]

    for msg in messages:
        role = msg.get("role", "?")
        if role == "system":
            continue  # boilerplate context, not part of the dialogue
        heading = role.capitalize()
        if role == "assistant" and msg.get("model"):
            heading += f" ({msg['model']})"
        lines.append(f"## {heading}")
        lines.append("")
        if role == "tool":
            lines += ["```", (msg.get("content") or "").rstrip(), "```"]
        elif msg.get("content"):
            lines.append(msg["content"].rstrip())
        for tc_entry in msg.get("tool_calls") or []:
            fn = tc_entry.get("function", {}) if isinstance(tc_entry, dict) else {}
            lines += [
                "",
                f"**Tool call: `{fn.get('name', '?')}`**",
                "",
                "```json",
                fn.get("arguments", "{}"),
                "```",
            ]
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def filter_by_search(
    conv_list: QListWidget,
    query: str,
    content_match_ids: set[int] | None = None,
) -> None:
    """Hide rows whose title doesn't match ``query``.

    ``content_match_ids`` — conversation ids whose *message contents*
    matched (from ``Database.search_conversations``) — keeps rows
    visible even when the title alone doesn't match. The panel passes
    it after the debounced async content search completes; the initial
    keystroke filters on titles only, so typing stays instant.
    """
    q = query.lower().strip()
    ids = content_match_ids or set()
    for i in range(conv_list.count()):
        item = conv_list.item(i)
        if item:
            title_hit = q in item.text().lower()
            content_hit = item.data(Qt.ItemDataRole.UserRole) in ids
            item.setHidden(bool(q) and not title_hit and not content_hit)
