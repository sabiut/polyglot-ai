"""Settings manager backed by SQLite."""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from polyglot_ai.core.database import Database

logger = logging.getLogger(__name__)


def default_shell(platform: str = sys.platform, env: dict | None = None) -> str:
    """Shell for the built-in terminal when the user hasn't chosen one."""
    env = os.environ if env is None else env
    if platform == "win32":
        return env.get("COMSPEC") or "cmd.exe"
    if Path("/bin/bash").exists():
        return "/bin/bash"
    return env.get("SHELL") or "/bin/sh"


DEFAULTS = {
    "theme": "dark",
    "editor.font_family": "Monospace",
    "editor.font_size": 11,
    "editor.tab_size": 4,
    "editor.show_line_numbers": True,
    "editor.word_wrap": False,
    "ai.default_model": "openai:gpt-5.5",
    "ai.temperature": 0.7,
    "ai.max_tokens": 4096,
    # Tool rounds between checks of a run's progress. A round = the model
    # calls tools, then reads the results. A run that mostly repeats
    # earlier work at a check pauses with a Continue button ...
    "ai.max_tool_rounds": 50,
    # ... except that a run still doing new work at that point carries on
    # by itself, up to this many rounds for one message.
    "ai.max_tool_rounds_total": 200,
    # Agent mode: after a run that used tools, the model checks its work
    # against the request and carries on if authorized work remains.
    "ai.completion_check": True,
    "ai.task_minutes": 0,
    "ai.task_tokens": 0,
    "ai.task_retries": 1,
    # Long runs: the model keeps notes on the task as it nears its input
    # limit, which stand in for the steps that have to be left out.
    "ai.task_notes": True,
    # Agent mode: the chat edits project files and runs tests, linters
    # and builds without an approval card for each step.
    "ai.agent_mode": False,
    "ai.system_prompt": "",
    # Review panel → "Reviewed by": a full model id, or "" for whichever
    # model the chat is on.
    "review.model": "",
    "terminal.shell": default_shell(),
    "terminal.font_size": 11,
    # Session restore
    "session.open_tabs": [],
    "session.active_tab_index": 0,
    # Extra folders shown in the explorer beside the project
    # (File → Add Folder to Explorer…); restored after the last project.
    "session.extra_folders": [],
    "session.splitter_sizes": {},
    "session.window_geometry": {},
    # AI features
    "editor.ai_completions": True,
    "ai.auto_context": True,
    "ai.context_mode": "smart",
    # Notifications — see core/notifications.py for the policy.
    # ``ai_long_response_seconds`` controls the threshold below which a
    # successfully-finished AI stream is considered "fast enough that
    # the user doesn't need a notification".
    "notifications.enabled": True,
    "notifications.ai_long_response_seconds": 8,
    # Allow, on the notification, for the short list of test commands in
    # inline_approval_card.allow_from_notification. On unless turned off.
    "notifications.approve_from_notification": True,
    # The user's own commands that may be allowed from the notification
    # too, matched exactly (see notifications.clean_allowed_commands).
    "notifications.allowed_commands": [],
    # Activity-bar panels hidden by default. The bar had grown to a
    # dozen icons; the niche ones start hidden and stay reachable via
    # the View menu / command palette. Settings → Panels toggles them.
    "ui.hidden_panels": ["arduino", "database"],
    # Terminal → New SSH Session…: last targets, most recent first.
    "ssh.recent_targets": [],
    # File explorer: show dotfiles (.env, .gitignore, .github, …).
    # .git, .venv and caches stay hidden regardless (HIDDEN_DIRS).
    "explorer.show_hidden": True,
}


class SettingsManager:
    """Read/write typed settings with in-memory cache and write-through to SQLite."""

    def __init__(self, db: Database) -> None:
        self._db = db
        self._cache: dict[str, Any] = {}

    async def load(self) -> None:
        rows = await self._db.fetchall("SELECT key, value FROM settings")
        for row in rows:
            try:
                self._cache[row["key"]] = json.loads(row["value"])
            except (json.JSONDecodeError, TypeError):
                # One corrupt row (interrupted write, hand-edited DB)
                # must not stop the app from starting; the key falls
                # back to its default until it's next saved.
                logger.warning("Ignoring corrupt setting %r", row["key"])

    def get(self, key: str) -> Any:
        if key in self._cache:
            return self._cache[key]
        return DEFAULTS.get(key)

    async def set(self, key: str, value: Any) -> None:
        await self.set_many({key: value})

    async def set_many(self, changes: dict[str, Any]) -> None:
        """Publish related settings to SQLite and the cache as one change."""
        if not changes:
            return
        values = dict(changes)
        placeholders = ", ".join(["(?, ?)"] * len(values))
        params = tuple(item for k, v in values.items() for item in (k, json.dumps(v)))
        await self._db.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES " + placeholders, params
        )
        self._cache.update(values)

    async def delete(self, key: str) -> None:
        await self.delete_many([key])

    async def delete_many(self, keys: list[str]) -> None:
        if not keys:
            return
        keys = tuple(keys)
        placeholders = ", ".join(["?"] * len(keys))
        await self._db.execute("DELETE FROM settings WHERE key IN (" + placeholders + ")", keys)
        for key in keys:
            self._cache.pop(key, None)

    def get_all(self) -> dict[str, Any]:
        result = dict(DEFAULTS)
        result.update(self._cache)
        return result
