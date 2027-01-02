"""PTY process management — fork, read, write, resize.

Threading
---------
``_read_loop`` runs on a background thread and invokes the ``on_output``
and ``on_exited`` callbacks supplied by the caller. Those callbacks
**will be called from the reader thread**, so callers that need GUI
work (e.g. updating Qt widgets, emitting on the EventBus) MUST marshal
back onto the GUI thread themselves.

The expected pattern is to wire a ``pyqtSignal`` to the relevant slot
and pass ``signal.emit`` as the callback — Qt's auto-connection
between threads gives queued, thread-safe delivery without coupling
this module to Qt.
"""

from __future__ import annotations

import logging
import os
import select
import signal
import struct
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

try:
    import fcntl
    import pty
    import termios

    PTY_AVAILABLE = True
except ImportError:  # Windows: no POSIX pty. The module still imports
    fcntl = pty = termios = None  # type: ignore[assignment]
    PTY_AVAILABLE = False

logger = logging.getLogger(__name__)


def _terminate_program(program: subprocess.Popen) -> int | None:
    """Stop the CLI and any surviving plugin before reaping the group leader."""
    # Keep the leader's PID reserved through both signals. Polling between
    # them could allow a recycled process group to receive the second one.
    try:
        os.killpg(program.pid, signal.SIGTERM)
    except ProcessLookupError:
        return program.wait()
    except PermissionError:
        # macOS may report EPERM for a group whose leader has already
        # exited. Still try to stop any surviving plugin before polling.
        pass
    time.sleep(0.05)
    try:
        os.killpg(program.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        if program.poll() is None:
            try:
                program.kill()
            except ProcessLookupError:
                pass
            except PermissionError:
                # Do not block Qt or leak the PTY when neither signal is
                # allowed. Collect the child when it eventually exits.
                logger.warning("Could not stop the terminal program")
                threading.Thread(target=program.wait, daemon=True).start()
                return None
    return program.wait()


class PtyProcess:
    """Manages a PTY subprocess for terminal emulation."""

    def __init__(
        self,
        on_output: Callable[[bytes], None],
        on_exited: Callable[[], None],
    ) -> None:
        self._on_output = on_output
        self._on_exited = on_exited
        self._master_fd: int | None = None
        self._pid: int | None = None
        self._program: subprocess.Popen | None = None
        self.exit_code: int | None = None
        self._reader_thread: threading.Thread | None = None
        self._running = False

    def start(
        self,
        shell: str = "/bin/bash",
        cwd: Path | None = None,
        rows: int = 24,
        cols: int = 80,
    ) -> None:
        """Fork a new PTY process."""
        if not PTY_AVAILABLE:
            raise RuntimeError("The built-in terminal needs a POSIX pty (not available here)")
        if self._running:
            return

        env = os.environ.copy()
        env["TERM"] = "xterm-256color"
        env["COLORTERM"] = "truecolor"

        pid, fd = pty.fork()

        if pid == 0:
            # Child process. Any exception here must end in _exit(), not
            # raise — raising would let the Python runtime try to run
            # cleanup that's meant to run in the parent. Print a clear
            # error first so the user sees why the terminal is empty.
            try:
                if cwd:
                    os.chdir(str(cwd))
                os.execvpe(shell, [shell], env)
            except FileNotFoundError:
                os.write(
                    2,
                    f"\x1b[31mShell not found: {shell}\x1b[0m\r\n"
                    "Check Settings → Terminal, or install the shell.\r\n".encode(),
                )
                os._exit(127)
            except OSError as exc:
                os.write(
                    2,
                    f"\x1b[31mFailed to start shell '{shell}': {exc}\x1b[0m\r\n".encode(),
                )
                os._exit(126)
            except BaseException:
                # Anything else must still never return: a forked child
                # that falls out of start() would carry on running the
                # whole Qt application as a second process.
                os._exit(1)
        else:
            self._attach(pid, fd, shell, rows, cols)

    def start_program(self, argv: list[str], *, env: dict[str, str], cwd: Path) -> None:
        """Run an interactive program directly without a shell or Python after fork."""
        if not PTY_AVAILABLE:
            raise RuntimeError("No local PTY available")
        if self._running or self._program is not None:
            raise RuntimeError("Terminal already running")
        self.exit_code = None
        master, slave = pty.openpty()
        try:
            self._program = subprocess.Popen(
                argv,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=cwd,
                env=env,
                start_new_session=True,
            )
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self._attach(self._program.pid, master, argv[0], 24, 80)

    def _attach(self, pid: int, fd: int, shell: str, rows: int, cols: int) -> None:
        self._master_fd = fd
        self._pid = pid
        self._running = True

        # Set initial size
        self.resize(rows, cols)

        # Set non-blocking
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)

        # Start reader thread
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()
        logger.info("PTY started: pid=%d, shell=%s", pid, shell)

    def _read_loop(self) -> None:
        """Background thread reading PTY output.

        Callbacks are invoked from this thread; the caller is responsible
        for marshaling onto the GUI thread. See module docstring.
        """
        while self._running:
            fd = self._master_fd
            if fd is None:
                break
            try:
                ready, _, _ = select.select([fd], [], [], 0.1)
                if ready:
                    try:
                        data = os.read(fd, 65536)
                        if data:
                            try:
                                self._on_output(data)
                            except Exception:
                                logger.exception("PTY on_output callback failed")
                        else:
                            # EOF — process exited
                            break
                    except (OSError, TypeError):
                        break
            except (ValueError, OSError, TypeError):
                break

        self._running = False
        # The direct program owns a process group. Leave its leader waitable
        # until terminate() has signalled the whole group, even on EOF.
        if self._program is None:
            self._reap(block=False)
        try:
            self._on_exited()
        except Exception:
            logger.exception("PTY on_exited callback failed")
        logger.info("PTY reader loop ended")

    def _reap(self, *, block: bool) -> bool:
        """Collect the child's exit status so it doesn't linger as a zombie.

        Returns True once the child is gone (or was never ours to reap).
        """
        pid = self._pid
        if pid is None:
            return True
        try:
            done_pid, _ = os.waitpid(pid, 0 if block else os.WNOHANG)
        except ChildProcessError:
            done_pid = pid
        except OSError:
            return False
        if done_pid != pid:
            return False
        # A subsequent close must not signal an already reaped PID.
        self._pid = None
        return True

    def write(self, data: bytes) -> None:
        """Write data to the PTY."""
        if self._master_fd is not None and self._running:
            try:
                os.write(self._master_fd, data)
            except OSError:
                logger.exception("Failed to write to PTY")

    def resize(self, rows: int, cols: int) -> None:
        """Resize the PTY window."""
        if self._master_fd is not None:
            winsize = struct.pack("HHHH", rows, cols, 0, 0)
            fcntl.ioctl(self._master_fd, termios.TIOCSWINSZ, winsize)

    def terminate(self) -> None:
        """Terminate the PTY process."""
        self._running = False

        # Stop the reader *before* closing the fd. Closing first raced
        # the reader's select()/read(): if the OS recycled the fd number
        # for another thread's file, the reader fed that data into the
        # terminal. (Skip the join when called from the reader itself,
        # e.g. via the on_exited callback — a thread can't join itself.)
        reader = self._reader_thread
        if reader and reader.is_alive() and reader is not threading.current_thread():
            reader.join(timeout=2)

        if self._program is not None:
            self.exit_code = _terminate_program(self._program)
            self._program = None
            self._pid = None
        elif self._pid is not None:
            try:
                os.kill(self._pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            # Give the shell a moment to exit, then escalate. Without
            # the waitpid, every closed terminal tab left a zombie.
            deadline = time.monotonic() + 1.0
            while not self._reap(block=False):
                if time.monotonic() > deadline:
                    try:
                        os.kill(self._pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    self._reap(block=True)
                    break
                time.sleep(0.02)

        if self._master_fd is not None:
            try:
                os.close(self._master_fd)
            except OSError:
                pass
            self._master_fd = None

        self._pid = None
        logger.info("PTY terminated")

    @property
    def is_running(self) -> bool:
        return self._running
