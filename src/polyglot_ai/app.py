"""Application entry point — bootstrap Qt + asyncio event loop."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

# First project import on purpose: it timestamps "before Qt loads".
from polyglot_ai.startup.timing import exit_after_startup, startup_timer

from PyQt6.QtCore import QLockFile
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import QApplication

from polyglot_ai.constants import APP_NAME, DATA_DIR, LOG_DIR
from polyglot_ai.ui.main_window import MainWindow
from polyglot_ai.ui.theme import ThemeManager

logger = logging.getLogger(__name__)


def run_until_done(loop: asyncio.AbstractEventLoop, awaitable):
    """``loop.run_until_complete(awaitable)``, without qasync's extra pass.

    qasync's ``run_until_complete`` stops the loop, tells asyncio that no
    loop is running, and only then lets Qt process its events once more.
    Every asyncio callback is a Qt timer, so a task that was waking up as
    the step finished (a reply streaming in, an MCP server's output) is
    resumed in that pass with no running loop, and fails with "no running
    event loop" / "unknown async library". Shutdown made six such calls
    while startup's requests were still in flight.

    Running the loop until the awaitable is done and stopping it from the
    awaitable's own callback leaves anything still waiting for the next
    run, inside the loop. Works on any asyncio loop.
    """
    future = asyncio.ensure_future(awaitable, loop=loop)

    active = True

    def stop(_done) -> None:
        if active:
            loop.stop()

    future.add_done_callback(stop)
    try:
        loop.run_forever()
    finally:
        # A completed future may already have queued stop on the loop.
        # Removing the callback alone cannot cancel that queued invocation.
        active = False
        future.remove_done_callback(stop)
    if not future.done():
        raise RuntimeError("Event loop stopped before the awaitable completed.")
    return future.result()


def close_databases(loop: asyncio.AbstractEventLoop, timeout: float = 8.0) -> None:
    """Disconnect the Database panel's connections and stop their tunnels.

    An SSH or Session Manager tunnel is a separate process in its own
    session, so quitting the app doesn't end it: without this, the
    forwarded port and the login on the bastion stayed open after the
    window closed. Must be called while ``loop`` is not running.

    Never raises, and never holds shutdown up for long: a disconnect
    that is stuck (a query still running, a driver that won't close) is
    abandoned after ``timeout`` and the tunnels are stopped directly.
    """
    # Only if the panel was ever used — neither module is loaded otherwise.
    explorer = sys.modules.get("polyglot_ai.core.db_explorer")
    manager = getattr(explorer, "_global_db_manager", None)
    if manager is not None:
        try:
            run_until_done(loop, asyncio.wait_for(manager.disconnect_all(), timeout))
        except Exception:
            logger.exception("Error disconnecting databases at shutdown")
    tunnels = sys.modules.get("polyglot_ai.core.db_tunnel")
    if tunnels is not None:
        try:
            left = tunnels.stop_all()
            if left:
                logger.warning("Stopped %d database tunnel(s) left running at shutdown", left)
        except Exception:
            logger.exception("Error stopping database tunnels at shutdown")


def cancel_pending_tasks(loop: asyncio.AbstractEventLoop) -> int:
    """Cancel and drain any still-pending tasks before the loop closes.

    Long-lived background work (e.g. the Arduino panel's periodic board
    detection) can be mid-``await`` when the user quits. If the loop is
    torn down with those tasks still pending, asyncio logs
    "Task was destroyed but it is pending!" and the coroutine's ``finally``
    blocks never run. Cancelling them here lets each unwind cleanly.

    Returns the number of tasks that were cancelled. Safe to call with no
    pending tasks (returns 0). Must be called while ``loop`` is not already
    running (i.e. between ``run_until_done`` calls at shutdown).
    """
    try:
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
    except RuntimeError:
        # No event loop / already closed — nothing to do.
        return 0
    if not pending:
        return 0
    for task in pending:
        task.cancel()
    # Drain so each cancelled task runs its except/finally to completion.
    run_until_done(loop, asyncio.gather(*pending, return_exceptions=True))
    return len(pending)


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "polyglot-ai.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_path),
        ],
    )
    # Restrict log file permissions — logs may contain sensitive paths/errors
    try:
        log_path.chmod(0o600)
    except OSError:
        pass
    _install_excepthook(log_path)


# Single-instance helpers live in startup/single_instance.py so the
# unit tests can exercise them without dragging the full UI tree
# into their import chain. ``app.main`` calls them via thin wrappers.


def _install_excepthook(log_path: "Path") -> None:
    """Route unhandled exceptions to the log + stderr.

    Without this, a crash in a Qt event handler or a background
    task vanishes into Python's default ``sys.excepthook`` and the
    user is left with no clue what went wrong. By writing every
    unhandled exception to the same log file the rest of the app
    uses, bug reports become "attach this file" rather than "try
    to reproduce in a terminal".
    """

    def _log_unhandled(exc_type, exc_value, exc_tb) -> None:
        # KeyboardInterrupt is the user — let it terminate normally.
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        logger.critical(
            "Unhandled exception — see %s", log_path, exc_info=(exc_type, exc_value, exc_tb)
        )

    sys.excepthook = _log_unhandled


def migrate_then_setup_logging() -> None:
    """Migrate legacy Codex Desktop data, then start logging.

    In this order because the log file lives in the data directory:
    creating it first made the migration find a data directory already
    there and skip, every time. What the migration logs is held back and
    written once the log file is open.

    Exits with a message if the old data could not be moved: going on
    would create an empty data directory, and no later start would try
    the migration again.
    """
    from logging.handlers import MemoryHandler

    from polyglot_ai.constants import LEGACY_DATA_DIR
    from polyglot_ai.migration import migrate_legacy_data

    migration_logger = logging.getLogger("polyglot_ai.migration")
    held = MemoryHandler(capacity=1000, flushLevel=logging.CRITICAL + 1)
    level = migration_logger.level
    migration_logger.addHandler(held)
    migration_logger.setLevel(logging.INFO)
    try:
        data_error = migrate_legacy_data()
    finally:
        migration_logger.removeHandler(held)
        migration_logger.setLevel(level)
    # A data directory set elsewhere (POLYGLOT_AI_DATA_DIR, XDG_DATA_HOME)
    # doesn't get in the way of the next attempt.
    stop = data_error is not None and DATA_DIR == LEGACY_DATA_DIR.with_name("polyglot-ai")
    if not stop:
        setup_logging()
    for record in held.buffer:
        migration_logger.handle(record)  # to stderr when there is no log file
    if stop:
        from polyglot_ai.startup.preflight import _fatal

        _fatal(
            "Polyglot AI couldn't move your Codex Desktop data.",
            (
                f"Your data is still in {LEGACY_DATA_DIR}, and nothing was lost. Check that "
                "the disk has free space and that you can read that folder, then start "
                "Polyglot AI again to retry. To start without the old data, rename that "
                f"folder first.\n\nTechnical detail: {data_error}"
            ),
            code=13,
        )


def main() -> None:
    startup_timer.mark("imports (Qt, main window, panels)")
    migrate_then_setup_logging()
    logger.info("Starting %s", APP_NAME)

    # Pre-flight: verify Qt is loadable and a display is reachable
    # *before* QApplication is created. Without this, a missing
    # platform plugin or a headless session produces an unhelpful
    # ``qFatal`` dump instead of an actionable error message.
    from polyglot_ai.startup.preflight import run_preflight

    run_preflight()

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    # Platform integration (desktop files, icons, Wayland)
    from polyglot_ai.startup.platform import setup_platform

    icon_path = setup_platform()
    startup_timer.mark("preflight, migration, platform setup")

    # Set the desktop file name *before* QApplication is constructed.
    # On Wayland the QApplication ctor registers an XDG portal app
    # ID immediately, and once that's registered with a default ID
    # ("python3" / argv[0]), Qt logs:
    #
    #     Failed to register with host portal — Connection already
    #     associated with an application ID
    #
    # …and the launcher / dock can't match the running window back
    # to ``polyglot-ai.desktop``. ``QGuiApplication.setDesktopFileName``
    # is a static method that latches the name into the registration
    # used by the upcoming QApplication. Set it here.
    QGuiApplication.setDesktopFileName("polyglot-ai")

    # Window decorations on Wayland. GNOME doesn't draw server-side
    # decorations, so Qt paints its own title bar. The default
    # "bradient" plugin uses a fixed light gradient that ignores the
    # app palette — a white title bar over a dark UI. The "adwaita"
    # plugin ships with the same wheels, looks like GNOME's own
    # windows, and follows the desktop's dark/light preference.
    # Respect an explicit user choice via the env var.
    if os.environ.get("WAYLAND_DISPLAY") and "QT_WAYLAND_DECORATION" not in os.environ:
        os.environ["QT_WAYLAND_DECORATION"] = "adwaita"

    # Qt application
    app = QApplication(sys.argv)
    startup_timer.mark("QApplication")
    app.setApplicationName(APP_NAME)
    if icon_path:
        from PyQt6.QtGui import QIcon

        app.setWindowIcon(QIcon(str(icon_path)))

    # Single-instance lock.
    #
    # ``QLockFile`` writes the running app's PID into the lock file
    # and removes it on clean exit. If the previous run *crashed*
    # (segfault, kill -9, power loss), the file is left behind and
    # — by default — Qt refuses to acquire the lock again forever.
    # The user sees the app silently fail to launch with no window
    # and no actionable error, until they discover the stale file
    # under ``~/.local/share/polyglot-ai/polyglot-ai.lock`` and
    # delete it manually.
    #
    # ``setStaleLockTime(0)`` tells Qt to verify the PID in the lock
    # file is still alive before refusing; if the process is dead,
    # the stale lock is removed and we proceed normally. This is the
    # single-line fix for "the app won't launch after a crash".
    lock_path = str(DATA_DIR / "polyglot-ai.lock")
    lock = QLockFile(lock_path)
    lock.setStaleLockTime(0)
    if not lock.tryLock(100):
        # Qt's ``setStaleLockTime(0)`` only checks "is this PID
        # alive". It can't tell whether the live PID belongs to
        # *us* or to some unrelated long-lived process (sshd,
        # systemd unit, terminal multiplexer) that Linux happened
        # to recycle the PID for. The result, hit by real users:
        # the lock file claims PID 12345 is "Polyglot AI", PID
        # 12345 is actually nginx, and the user is permanently
        # locked out.
        #
        # Manual fallback: read the recorded PID, verify its
        # cmdline mentions polyglot-ai, otherwise treat the lock
        # as stale-with-PID-reuse and retry once.
        from polyglot_ai.startup.single_instance import (
            lock_owner_is_unrelated,
            notify_already_running,
        )

        if lock_owner_is_unrelated(lock):
            logger.info("Stale lock at %s belongs to an unrelated PID — clearing", lock_path)
            lock.removeStaleLockFile()
            if lock.tryLock(100):
                logger.info("Lock acquired after clearing stale PID-reuse lock")
            else:
                logger.warning("Another instance is already running (lock at %s)", lock_path)
                notify_already_running(app, lock_path)
                sys.exit(1)
        else:
            logger.warning("Another instance is already running (lock at %s)", lock_path)
            notify_already_running(app, lock_path)
            sys.exit(1)

    theme_manager = ThemeManager(app)

    # Core services
    from polyglot_ai.startup.services import create_core_services, register_ai_providers

    event_bus, db, settings, keyring_store, audit, bridge = create_core_services()

    # Async event loop (qasync)
    import qasync

    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)

    # Silence a known-harmless shutdown race between anyio and qasync.
    # When MCP stdio servers disconnect, anyio schedules CancelScope
    # ._deliver_cancellation callbacks on the next loop tick. If the
    # loop closes before they run we get:
    #   RuntimeError: no running event loop
    # …from inside _deliver_cancellation. The process is already
    # exiting, nothing leaks — the traceback is just noise on stderr.
    # We install a targeted exception handler that swallows *only*
    # that specific combination; any other loop exception still goes
    # to the default handler.
    def _quiet_anyio_shutdown_noise(loop_obj, context):
        exc = context.get("exception")
        msg = context.get("message", "")
        if (
            isinstance(exc, RuntimeError)
            and "no running event loop" in str(exc)
            and "_deliver_cancellation" in msg
        ):
            logger.debug("Suppressed harmless anyio shutdown race: %s", msg)
            return
        loop_obj.default_exception_handler(context)

    loop.set_exception_handler(_quiet_anyio_shutdown_noise)

    async def init_services() -> None:
        await db.init()
        await settings.load()
        logger.info("Core services initialized")

    run_until_done(loop, init_services())
    startup_timer.mark("lock, core services, database + settings load")

    # Load custom fonts if available
    from PyQt6.QtGui import QFontDatabase

    fonts_dir = Path(__file__).parent / "resources" / "fonts"
    if fonts_dir.is_dir():
        for font_file in fonts_dir.glob("*.ttf"):
            QFontDatabase.addApplicationFont(str(font_file))

    theme_manager.apply_theme(settings.get("theme"))

    # AI providers
    from polyglot_ai.core.ai.context import ContextBuilder
    from polyglot_ai.core.ai.provider_manager import ProviderManager
    from polyglot_ai.core.file_ops import FileOperations
    from polyglot_ai.core.embeddings import NeuralSearch
    from polyglot_ai.core.indexer import ProjectIndexer
    from polyglot_ai.core.mcp_client import MCPClient, load_mcp_config

    provider_manager = ProviderManager()
    context_builder = ContextBuilder()
    indexer = ProjectIndexer(DATA_DIR / "code-index", neural=NeuralSearch(DATA_DIR))
    context_builder.set_indexer(indexer)
    # Providers are registered after the window is up (post_show_init):
    # the SDK imports behind them are the single biggest startup cost.
    startup_timer.mark("fonts, theme")

    # Main window
    window = MainWindow()
    startup_timer.mark("MainWindow construction")
    window.event_bus = event_bus
    window.db = db
    window.settings = settings
    window.keyring_store = keyring_store
    window.audit = audit
    window.bridge = bridge
    window.theme_manager = theme_manager

    # Notifications: wire here so the Notifier exists before any panel
    # has a chance to emit. ``install_notifications`` attaches the
    # toast manager + tray hook to ``window`` and connects the
    # delivery callback. Failure here must not block app startup —
    # the worst case is "no notifications", not a crashed window.
    try:
        from polyglot_ai.startup.notifications_setup import install_notifications

        install_notifications(window, event_bus, settings)
    except Exception:  # pragma: no cover — best-effort wiring
        import logging

        logging.getLogger(__name__).exception(
            "Notification system failed to install — continuing without it"
        )

    # Release update check — needs the toast manager from
    # install_notifications, hence the ordering. Same best-effort
    # stance: a broken check must never block startup.
    try:
        from polyglot_ai.startup.update_notifier import install_update_check

        install_update_check(window, event_bus)
    except Exception:  # pragma: no cover — best-effort wiring
        import logging

        logging.getLogger(__name__).exception(
            "Update check failed to install — continuing without it"
        )

    # MCP
    mcp_client = MCPClient()
    window._mcp_client = mcp_client
    window._settings = settings
    window._keyring = keyring_store
    for server_cfg in load_mcp_config():
        mcp_client.add_server(server_cfg)

    file_ops = FileOperations(event_bus)

    # Wire panels and events
    from polyglot_ai.startup.ui_wiring import (
        restore_last_project,
        run_onboarding,
        wire_changeset_events,
        wire_chat_panel,
        wire_open_project,
        wire_plan_events,
        wire_project_events,
        wire_review_panel,
        wire_settings_dialog,
    )

    chat = wire_chat_panel(window, db, context_builder, provider_manager, mcp_client)
    review = wire_review_panel(window, provider_manager)

    # Minimal tools for standalone chat (no project needed)
    from polyglot_ai.core.ai.tools import ToolRegistry

    standalone_registry = ToolRegistry()
    chat.set_tools(standalone_registry.get_tool_definitions(), registry=standalone_registry)
    window.mcp_sidebar.set_mcp_client(mcp_client)
    window.database_panel.set_mcp_client(mcp_client)
    window._file_explorer.set_event_bus(event_bus)

    # Initialise the TaskManager singleton with the shared event bus
    # BEFORE any panel calls set_event_bus(). Panels like git_panel and
    # test_panel fetch the singleton during their set_event_bus() to
    # record activity on the active task — if init_task_manager hasn't
    # run yet they'd grab a manager with no event bus wired and every
    # write would silently fail to propagate.
    from polyglot_ai.core.plan_generator import PlanGenerator
    from polyglot_ai.core.task_manager import init_task_manager

    task_manager = init_task_manager(event_bus)
    # Inject the AI plan generator so the task detail dialog can ask
    # the configured provider to draft a checklist for FEATURE tasks.
    # The generator is loose-typed on the manager so this module is
    # the only place that knows about the AI layer.
    task_manager.set_plan_generator(PlanGenerator(provider_manager))

    window.git_panel.set_event_bus(event_bus)
    window.test_panel.set_event_bus(event_bus)
    window._editor_panel.set_event_bus(event_bus)

    window.tasks_panel.set_task_manager(task_manager)
    window.tasks_panel.set_event_bus(event_bus)
    # Today landing page — same wiring pattern. It reads the task
    # manager for active tasks and listens for project:opened to
    # kick off the gh-based attention fetch.
    window.today_panel.set_task_manager(task_manager)
    window.today_panel.set_event_bus(event_bus)
    # Chat panel re-scopes per task: switches conversations and
    # injects task context into the system prompt.
    chat.set_event_bus(event_bus)
    # Review panel: defaults to Branch vs Main when the active task
    # has a branch, and records each review on the task timeline.
    try:
        window.review_panel.set_event_bus(event_bus)
    except Exception:
        logger.exception("app: could not wire review panel to event bus")
    # CI/CD panel: filters runs by the active task's branch and
    # records the latest CI status onto the task.
    try:
        window.cicd_panel.set_event_bus(event_bus)
    except Exception:
        logger.exception("app: could not wire CI/CD panel to event bus")
    window.usage_panel.set_database(db)
    window.editor_panel.set_ai_services(provider_manager, settings)

    wire_plan_events(event_bus, window.plan_panel)
    wire_changeset_events(event_bus, window.changeset_panel, window)
    wire_project_events(
        event_bus,
        window,
        chat,
        review,
        file_ops,
        context_builder,
        mcp_client,
        audit,
        settings,
        indexer=indexer,
    )
    wire_open_project(window, event_bus, settings=settings)
    wire_settings_dialog(
        window,
        settings,
        keyring_store,
        mcp_client,
        provider_manager,
        chat,
        theme_manager,
        event_bus,
    )

    startup_timer.mark("notifications, MCP config, panel wiring")

    # Start terminal
    terminal = window.terminal_panel
    terminal.start_terminal(event_bus, shell=settings.get("terminal.shell"))
    terminal.set_font_size(settings.get("terminal.font_size"))
    startup_timer.mark("terminal start")

    # Show window
    window.show()
    startup_timer.mark("window.show()")
    audit.log("app_started")

    # Measurement mode (POLYGLOT_AI_EXIT_AFTER_STARTUP): no modal
    # first-run dialogs, since nobody is there to dismiss them.
    measuring = exit_after_startup()

    # Missing-dependency check — warn the user once about runtimes
    # (Node.js, uv, docker, kubectl, gh) that are needed for optional
    # features. Respects a "dependency_check.dismissed" setting so
    # experienced users aren't pestered on every launch. A failure
    # here must never prevent the app from starting.
    try:
        from polyglot_ai.core.async_utils import safe_task as _safe_task
        from polyglot_ai.core.dependency_check import missing_dependencies
        from polyglot_ai.ui.dialogs.dependency_dialog import DependencyDialog

        if not settings.get("dependency_check.dismissed") and not measuring:
            missing = missing_dependencies()
            if missing:
                dlg = DependencyDialog(missing, parent=window)
                dlg.exec()
                if dlg.dont_show_again:
                    _safe_task(
                        settings.set("dependency_check.dismissed", True),
                        name="save_dep_dismissed",
                    )
    except ImportError:
        logger.exception("Dependency check module not available — skipping")
    except Exception:
        logger.exception("Dependency check failed — continuing without it")
        # Best-effort status bar hint so the user knows something went
        # wrong without blocking startup.
        try:
            window.statusBar().showMessage("Dependency check failed — see logs for details", 8000)
        except Exception:
            pass

    startup_timer.mark("dependency check")

    # Restore session
    session_data = {
        "session.open_tabs": settings.get("session.open_tabs"),
        "session.active_tab_index": settings.get("session.active_tab_index"),
        "session.splitter_sizes": settings.get("session.splitter_sizes"),
        "session.window_geometry": settings.get("session.window_geometry"),
    }
    window.restore_session(session_data)

    # Re-open the project that was active at last shutdown so the
    # git/CI/Docker/Database panels and the file explorer come back
    # populated. No-op if the path was never saved or no longer exists.
    try:
        restore_last_project(window, settings)
    except Exception:
        logger.exception("restore_last_project failed")
    startup_timer.mark("session + last project restore")

    # Post-show initialization
    from polyglot_ai.core.async_utils import safe_task

    async def post_show_init():
        await chat.populate_conversations()
        await chat._init_builtin_templates()
        startup_timer.mark("post-show: conversations + templates")

        # AI providers. The SDK imports (openai / anthropic / google-genai)
        # are the biggest single startup cost, so they run on a worker
        # thread while the freshly shown window stays responsive;
        # registration itself is then cheap.
        from polyglot_ai.startup.services import preload_provider_sdks

        try:
            await asyncio.get_running_loop().run_in_executor(
                None, preload_provider_sdks, keyring_store
            )
        except Exception:
            logger.exception("Provider SDK preload failed — importing inline")
        try:
            register_ai_providers(provider_manager, keyring_store, event_bus)
        except Exception:
            # One broken provider (or keyring) must not abort the rest of
            # startup — onboarding, the model list and the no-provider
            # hint below still need to run.
            logger.exception("Registering AI providers failed")
        startup_timer.mark("post-show: AI providers (SDK import + keyring)")

        if not measuring:
            run_onboarding(window, settings, keyring_store, provider_manager, event_bus)

        # The Claude subscription and the Google sign-in are checked by
        # running their CLIs (Claude Code, Antigravity). Awaited on
        # worker threads, after onboarding (which may have just signed
        # in), so the window never waits on them.
        from polyglot_ai.startup.services import keep_checking_sign_ins, sync_cli_subscriptions

        await sync_cli_subscriptions(provider_manager, event_bus)
        startup_timer.mark("post-show: CLI sign-in checks")

        await chat.populate_models()
        startup_timer.mark("post-show: model list")
        if not measuring:
            keep_checking_sign_ins(provider_manager, event_bus, chat.populate_models)
        if provider_manager.unanswered and not provider_manager.has_providers:
            # Not "nothing is set up": it is being asked about again.
            window.statusBar().showMessage(
                "Couldn't check your AI sign-in yet. Trying again in the background…", 15_000
            )
        elif not provider_manager.has_providers:
            # No providers configured — user either skipped
            # onboarding or has no keys / OAuth tokens. Without
            # this nudge the chat panel just sits there with an
            # empty model dropdown and the user has no clue what
            # to do next. We surface a persistent statusbar
            # message + a chat-input placeholder pointing at the
            # Help → Show Onboarding… menu item (which we added
            # earlier this session) so the path forward is one
            # click away.
            try:
                window.statusBar().showMessage(
                    "No AI providers configured — open Help → Show Onboarding "
                    "to sign in or paste an API key.",
                    0,  # persistent until cleared
                )
                # Also update the chat input placeholder so users
                # who land in the chat tab first (not the menubar)
                # see the same hint inline.
                input_widget = getattr(chat, "_input", None) or getattr(
                    chat, "_message_input", None
                )
                if input_widget is not None and hasattr(input_widget, "setPlaceholderText"):
                    input_widget.setPlaceholderText(
                        "No AI providers yet — open Help → Show Onboarding to set one up."
                    )
            except Exception:
                logger.exception("post_show_init: could not show no-provider hint")
        startup_timer.emit_report()
        if measuring:
            app.quit()

    safe_task(post_show_init(), name="post_show_init")

    # Run event loop
    try:
        with loop:
            loop.run_forever()
            indexer.neural.invalidate()

            # Save session before cleanup
            try:
                session = window.save_session()

                async def _save_session():
                    for key, value in session.items():
                        await settings.set(key, value)

                run_until_done(loop, _save_session())
            except Exception:
                logger.exception("Error saving session")

            # Cleanup while the loop is still active
            terminal.stop_terminal()
            close_databases(loop)
            try:
                run_until_done(loop, mcp_client.disconnect_all())
                run_until_done(loop, db.close())
                # Cancel any still-pending background tasks (e.g. the Arduino
                # panel's in-flight board detection) so the loop doesn't get
                # torn down with tasks mid-await — which logs "Task was
                # destroyed but it is pending!" and skips their finally blocks.
                cancelled = cancel_pending_tasks(loop)
                if cancelled:
                    logger.debug("Cancelled %d pending task(s) at shutdown", cancelled)
                # Yield once so anyio task-group cancel scopes can finish
                # unwinding before loop close; otherwise stdio_client cleanup
                # raises 'no running event loop' on the final tick. 0.15s
                # chosen empirically — long enough to drain, short enough to
                # not delay shutdown noticeably.
                import asyncio as _asyncio

                run_until_done(loop, _asyncio.sleep(0.15))
            except Exception:
                logger.exception("Error during async cleanup")
    finally:
        lock.unlock()
        logger.info("Application closed")
