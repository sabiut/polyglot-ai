"""Cost estimates use per-request token thresholds even when grouped by model."""

import sqlite3

from polyglot_ai.ui.panels.usage_panel import UsagePanel


async def test_haiku_dashboard_combines_short_and_long_requests(qtbot):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row

    class Database:
        async def fetchall(self, sql, params=()):
            return db.execute(sql, params).fetchall()

    try:
        db.execute(
            "CREATE TABLE messages (model TEXT, tokens_in INT, tokens_out INT, created_at TEXT)"
        )
        db.executemany(
            "INSERT INTO messages VALUES ('anthropic:claude-haiku-5-5', ?, 10000, '2026-12-01')",
            [(60000,), (60000,), (200000,)],
        )
        panel = UsagePanel()
        qtbot.addWidget(panel)
        panel.set_database(Database())
        await panel._do_refresh()
        assert panel._table.rowCount() == 1
        assert [panel._table.item(0, i).text() for i in range(1, 5)] == [
            "320,000",
            "30,000",
            "3",
            "$0.1470",
        ]
    finally:
        db.close()
