"""Shutdown-teardown hygiene.

Two shutdown-time noise sources, both reproduced from a real session log:

1. ``cancel_pending_tasks`` — a background task still mid-await when the
   loop is torn down logs "Task was destroyed but it is pending!" and skips
   its finally block. We cancel and drain stragglers first.

2. MCPClient routes subprocess stderr to a log file (not the launching
   terminal), so a child's shutdown BrokenPipeError traceback doesn't spam
   the shell.
"""

from __future__ import annotations

import asyncio

import pytest

from polyglot_ai.app import cancel_pending_tasks, close_databases, run_until_done


def test_cancel_pending_tasks_drains_stragglers():
    loop = asyncio.new_event_loop()
    try:
        finally_ran = {"v": False}

        async def straggler():
            try:
                await asyncio.sleep(3600)  # would outlive the app
            finally:
                finally_ran["v"] = True

        # Schedule the task and let it start running (reach its await).
        task = loop.create_task(straggler())
        loop.run_until_complete(asyncio.sleep(0))
        assert not task.done()

        n = cancel_pending_tasks(loop)

        assert n >= 1
        assert task.cancelled()
        assert finally_ran["v"] is True, "task's finally must run on cancel"
    finally:
        loop.close()


def test_cancel_pending_tasks_noop_when_idle():
    loop = asyncio.new_event_loop()
    try:
        assert cancel_pending_tasks(loop) == 0
    finally:
        loop.close()


class _Manager:
    def __init__(self, hang: bool = False) -> None:
        self.hang = hang
        self.disconnected = False

    async def disconnect_all(self) -> None:
        if self.hang:
            await asyncio.sleep(3600)  # a query that never comes back
        self.disconnected = True


def test_close_databases_disconnects_and_then_sweeps_tunnels(monkeypatch):
    """Quitting used to leave SSH / Session Manager tunnels running: the
    shutdown sequence disconnected MCP servers but never the databases."""
    from polyglot_ai.core import db_explorer, db_tunnel

    manager = _Manager()
    swept = []
    monkeypatch.setattr(db_explorer, "_global_db_manager", manager)
    monkeypatch.setattr(db_tunnel, "stop_all", lambda: swept.append(True) or 0)
    loop = asyncio.new_event_loop()
    try:
        close_databases(loop)
    finally:
        loop.close()
    assert manager.disconnected and swept == [True]


def test_close_databases_gives_up_on_a_stuck_disconnect_but_still_stops_tunnels(monkeypatch):
    import time

    from polyglot_ai.core import db_explorer, db_tunnel

    manager = _Manager(hang=True)
    swept = []
    monkeypatch.setattr(db_explorer, "_global_db_manager", manager)
    monkeypatch.setattr(db_tunnel, "stop_all", lambda: swept.append(True) or 1)
    loop = asyncio.new_event_loop()
    try:
        start = time.monotonic()
        close_databases(loop, timeout=0.2)  # must not raise
        assert time.monotonic() - start < 2
    finally:
        loop.close()
    assert not manager.disconnected and swept == [True]


def test_close_databases_is_quiet_when_the_panel_was_never_used(monkeypatch):
    from polyglot_ai.core import db_explorer

    monkeypatch.setattr(db_explorer, "_global_db_manager", None)
    loop = asyncio.new_event_loop()
    try:
        close_databases(loop)
    finally:
        loop.close()


def test_shutdown_sequence_closes_databases_while_the_loop_is_usable():
    """Pin the wiring: after the event loop stops, before it is closed."""
    import inspect

    import polyglot_ai.app as app

    source = inspect.getsource(app)
    stopped = source.index("loop.run_forever()")
    assert stopped < source.index("close_databases(loop)", stopped) < source.index("lock.unlock()")


async def test_mcp_stderr_routed_to_log_file(tmp_path, monkeypatch):
    from polyglot_ai.core import mcp_client as mc
    import polyglot_ai.constants as constants

    # Point LOG_DIR at a temp dir so we don't touch the real log.
    monkeypatch.setattr(constants, "LOG_DIR", tmp_path)

    client = mc.MCPClient()
    fh = client._mcp_stderr_log()
    # A real, writable file under LOG_DIR — not the process stderr.
    import sys

    try:
        assert fh is not sys.stderr
        assert (tmp_path / "mcp-servers.log").exists()
        # Second call returns the same handle (opened once).
        assert client._mcp_stderr_log() is fh
        fh.write("diagnostic line\n")
        fh.flush()
        assert "diagnostic line" in (tmp_path / "mcp-servers.log").read_text()
    finally:
        await client.disconnect_all()
    assert fh.closed


async def test_disconnect_all_closes_stderr_log(tmp_path, monkeypatch):
    from polyglot_ai.core import mcp_client as mc
    import polyglot_ai.constants as constants

    monkeypatch.setattr(constants, "LOG_DIR", tmp_path)
    client = mc.MCPClient()
    fh = client._mcp_stderr_log()
    assert not fh.closed
    await client.disconnect_all()
    assert fh.closed
    assert client._stderr_log is None


# ── Driving the Qt loop through startup and shutdown ────────────────


def _qt_loop(qapp):
    qasync = pytest.importorskip("qasync")
    return qasync.QEventLoop(qapp)


def test_a_task_waking_up_as_a_shutdown_step_ends_stays_inside_the_loop(qapp):
    """Reproduced from a session log: quitting while startup's requests were
    in flight logged "no running event loop" from httpcore and the MCP
    client. qasync's ``run_until_complete`` lets Qt run once more after it
    has cleared the running loop, and a task resumed there fails."""
    loop = _qt_loop(qapp)
    outside = []

    async def streaming():  # a reply arriving chunk by chunk
        while True:
            await asyncio.sleep(0)
            if asyncio._get_running_loop() is None:
                outside.append(1)

    async def instant():
        return None

    try:
        task = loop.create_task(streaming())
        run_until_done(loop, asyncio.sleep(0.02))
        for _ in range(6):  # as many steps as shutdown takes
            run_until_done(loop, instant())
        assert not task.done()  # still waiting, for the next run
        assert cancel_pending_tasks(loop) >= 1
        assert task.cancelled()
    finally:
        loop.close()
    assert outside == []


def test_run_until_done_returns_the_result_and_raises_the_error(qapp):
    loop = _qt_loop(qapp)

    async def answer():
        await asyncio.sleep(0)
        return 42

    async def broken():
        await asyncio.sleep(0)
        raise ValueError("disconnect failed")

    try:
        assert run_until_done(loop, answer()) == 42
        with pytest.raises(ValueError, match="disconnect failed"):
            run_until_done(loop, broken())
        assert run_until_done(loop, answer()) == 42  # the loop still runs
        assert not loop.is_running()
    finally:
        loop.close()


def test_run_until_done_works_on_a_plain_asyncio_loop():
    loop = asyncio.new_event_loop()
    try:

        async def answer():
            await asyncio.sleep(0)
            return "done"

        assert run_until_done(loop, answer()) == "done"
        assert not loop.is_running()
    finally:
        loop.close()


def test_a_loop_stopped_early_says_so_and_a_later_run_is_not_stopped():
    loop = asyncio.new_event_loop()
    try:
        first = asyncio.ensure_future(asyncio.sleep(0.05), loop=loop)
        loop.call_soon(loop.stop)  # something else stops the loop first
        with pytest.raises(RuntimeError, match="stopped before"):
            run_until_done(loop, first)

        async def answer():
            await asyncio.sleep(0.3)  # the first one finishes meanwhile
            return 1

        assert run_until_done(loop, answer()) == 1
        assert first.done()
    finally:
        loop.close()


def test_shutdown_never_drives_the_loop_with_qasyncs_run_until_complete():
    from pathlib import Path

    import polyglot_ai.app as app_module

    source = Path(app_module.__file__).read_text(encoding="utf-8")
    calls = [
        line
        for line in source.splitlines()
        if "loop.run_until_complete(" in line and "``" not in line  # code, not the docstring
    ]
    assert calls == [], calls


@pytest.mark.parametrize("use_qt", [False, True], ids=["asyncio", "qasync"])
def test_stop_already_queued_by_a_completed_step_cannot_stop_next_run(qapp, use_qt):
    loop = _qt_loop(qapp) if use_qt else asyncio.new_event_loop()

    async def finish_and_stop():
        # Completion queues the done callback after the independent stop.
        if use_qt:
            qapp.quit()
        else:
            loop.stop()
        return 1

    try:
        assert run_until_done(loop, finish_and_stop()) == 1
        assert run_until_done(loop, asyncio.sleep(0.01, result=2)) == 2
    finally:
        cancel_pending_tasks(loop)
        loop.close()
