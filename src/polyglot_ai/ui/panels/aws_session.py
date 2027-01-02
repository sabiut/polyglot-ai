"""Private local AWS CLI terminals for setup and verified Session Manager connections."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import QVBoxLayout, QWidget

from polyglot_ai.core.aws_cli import CliRuntime
from polyglot_ai.core.aws_connection import AwsConnectionContext, next_request_order
from polyglot_ai.core.ssh import ssm_argv
from polyglot_ai.core.terminal.pty_process import PTY_AVAILABLE, PtyProcess
from polyglot_ai.core.terminal.windows_job import ConsoleJob


class _TerminalEvents(QObject):
    """The reader can finish while Qt is destroying the session window."""

    output = pyqtSignal(bytes)
    exited = pyqtSignal()


class _AwsTerminal(QWidget):
    """Run the CLI directly, keeping session I/O separate from the shared shell."""

    sensitive_input = False

    def __init__(self, parent: QWidget, title: str):
        super().__init__(parent, Qt.WindowType.Window)
        self.setWindowTitle(title)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setProperty("excludeFromPanelRead", True)
        self._pty: PtyProcess | None = None
        self._console: ConsoleJob | None = None
        self._ended = False
        self._poll = QTimer(self)
        self._poll.timeout.connect(self._check_process)

    def start(self, runtime: CliRuntime, args: list[str], check_launch: Callable[[], None]) -> None:
        argv = [runtime.executable, *args]
        if os.name == "nt":
            # The built-in emulator requires a POSIX PTY. Windows provides
            # an interactive console for a directly launched executable.
            check_launch()
            self._console = ConsoleJob(argv, cwd=runtime.cwd, env=runtime.env)
            self.destroyed.connect(self._console.terminate)
            self._poll.start(500)
            return
        if not PTY_AVAILABLE:
            raise RuntimeError("No local terminal available")

        from polyglot_ai.core.terminal.emulator import TerminalEmulator
        from polyglot_ai.ui.panels.terminal_panel import TerminalWidget

        self.resize(900, 560)
        self.terminal = TerminalWidget()
        self.terminal.auto_copy = not self.sensitive_input
        # The shared terminal's restart and chat actions don't apply here.
        self.terminal.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        QVBoxLayout(self).addWidget(self.terminal)
        self.emulator = TerminalEmulator(24, 80)
        self.terminal.set_emulator(self.emulator)
        # Keep the reader's signals independent of the widget's C++ lifetime.
        self._events = _TerminalEvents()
        self._events.output.connect(self._feed)
        self._events.exited.connect(self._finish)
        self._pty = PtyProcess(self._events.output.emit, self._events.exited.emit)
        self.destroyed.connect(self._pty.terminate)
        self.terminal.set_pty(self._pty)
        check_launch()
        self._pty.start_program(argv, env=runtime.env, cwd=Path(runtime.cwd))
        self._poll.setSingleShot(True)
        self._poll.start(500)
        self.show()
        self.terminal.setFocus()

    def _feed(self, data: bytes) -> None:
        self.emulator.feed(data)

    def _check_process(self) -> None:
        if self._ended:
            return
        if self._console is not None:
            code = self._console.poll()
            if code is not None:
                self._finish(code)
                self.close()
                return
        elif self._pty is None or not self._pty.is_running:
            return
        self._running()

    def _running(self) -> None:
        pass

    def _finish(self, code: int | None = None, *, closed: bool = False) -> None:
        """Release both adapters once, including after an early CLI failure."""
        if self._ended:
            return
        self._ended = True
        self._poll.stop()
        if self._pty is not None:
            self._pty.terminate()
            code = self._pty.exit_code
        if self._console is not None:
            self._console.terminate()
        self._complete(code, closed)

    def _complete(self, code: int | None, closed: bool) -> None:
        raise NotImplementedError

    def closeEvent(self, event) -> None:
        self._finish(closed=True)
        super().closeEvent(event)


class AwsSetupWindow(_AwsTerminal):
    """Report only the exit outcome and discard the setup terminal on exit."""

    completed = pyqtSignal(str)
    sensitive_input = True

    def _complete(self, code: int | None, closed: bool) -> None:
        if not closed:
            self.close()
        self.completed.emit("cancelled" if closed else "success" if code == 0 else "failed")


class AwsSessionWindow(_AwsTerminal):
    status = pyqtSignal(str)
    finished = pyqtSignal()
    _running_reported = False

    def _running(self) -> None:
        if not self._running_reported:
            self._running_reported = True
            self.status.emit("Session Manager running")

    def _complete(self, code: int | None, closed: bool) -> None:
        message = "Session Manager ended"
        if not closed and code != 0:
            # Do not copy terminal output (even on error) into panel state.
            message = "SSM failed · check plugin and permissions"
            if self._pty is not None:
                output = self.emulator.get_all_text().lower()
                if "sessionmanagerplugin is not found" in output:
                    message = "SSM failed · install Session Manager plugin"
        if self._pty is not None:
            self._feed(
                b"\r\n[Session ended]\r\n"
                if closed or code == 0
                else b"\r\n[Session failed. Check the Session Manager plugin and instance access.]\r\n"
            )
        self.status.emit(message)
        self.finished.emit()


class AwsSessions:
    """One panel's reservations, active targets and private terminal history."""

    def __init__(self, parent: QWidget, status):
        self._parent = parent
        self._status = status
        self.pending: dict[str, int] = {}
        self.active: dict[str, AwsSessionWindow] = {}
        self._latest = ""

    def report(self, target: str, message: str) -> None:
        if self._latest == target:
            self._status(f"{message} · {target}")

    def cancel_pending(self) -> None:
        if self._latest in self.pending:
            self.report(self._latest, "Session check cancelled by refresh. Connect again")
        self.pending.clear()

    def reserve(self, target: str) -> bool:
        if target in self.pending:
            return False
        self._latest = target
        session = self.active.get(target)
        if session is not None:
            session.raise_()
            session.activateWindow()
            self._status(f"  Session already open for {target}.")
            return False
        self.pending[target] = next_request_order()
        self._status(f"  Verifying session target {target}…")
        return True

    def launch(self, target: str, context: AwsConnectionContext, runtime: CliRuntime) -> None:
        # Keep the reservation order through terminal setup. A late rejection
        # may arrive after the preflight callback but before process creation.
        started = self.pending.pop(target, None)
        if started is None:
            started = next_request_order()

        def check_launch() -> None:
            # Terminal setup can run while a worker observes a different caller.
            if not context.can_dispatch(started):
                raise RuntimeError("Session caller changed")

        if not context.can_dispatch(started):
            self.report(target, "Review the account and reconnect.")
            return
        session = AwsSessionWindow(
            self._parent,
            f"SSM · {target} · {context.account} · {context.profile} · {context.region}",
        )
        self.active[target] = session

        def report(message: str) -> None:
            if self.active.get(target) is session and context.authenticated:
                self.report(target, message)

        def release() -> None:
            if self.active.get(target) is session:
                del self.active[target]

        session.status.connect(report)
        session.finished.connect(release)
        report("Starting Session Manager")
        try:
            session.start(
                runtime, ssm_argv(target, context.profile, context.region)[1:], check_launch
            )
        except (OSError, RuntimeError, ImportError):
            release()
            session.close()
            self.report(target, "Could not open a local Session Manager terminal")

    def reset(self) -> None:
        self._latest = ""
        self.pending.clear()
        self.active.clear()
        self._status("")
        # Finished terminals can still contain private scrollback.
        for window in self._parent.findChildren(AwsSessionWindow):
            window.close()
