"""A native Windows console with a lifetime shared by all of its processes."""

from __future__ import annotations

import subprocess


class ConsoleJob:
    def __init__(self, argv: list[str], *, cwd: str, env: dict[str, str]) -> None:
        import win32api
        import win32con
        import win32job
        import win32process

        # Assign before resuming so even an immediately spawned plugin is
        # owned. Closing the last job handle also covers application exit.
        job = win32job.CreateJobObject(None, None)
        try:
            info = win32job.JobObjectExtendedLimitInformation
            limits = win32job.QueryInformationJobObject(job, info)
            limits["BasicLimitInformation"]["LimitFlags"] |= (
                win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            )
            win32job.SetInformationJobObject(job, info, limits)
            process, thread, _, _ = win32process.CreateProcess(
                argv[0],
                subprocess.list2cmdline(argv),
                None,
                None,
                False,
                subprocess.CREATE_NEW_CONSOLE
                | win32con.CREATE_SUSPENDED
                | win32con.CREATE_UNICODE_ENVIRONMENT,
                env,
                cwd,
                win32process.STARTUPINFO(),
            )
            try:
                win32job.AssignProcessToJobObject(job, process)
                win32process.ResumeThread(thread)
            except BaseException:
                win32api.TerminateProcess(process, 1)
                process.Close()
                raise
            finally:
                thread.Close()
        except BaseException:
            job.Close()
            raise
        self._job = job
        self._process = process

    def poll(self) -> int | None:
        import win32event
        import win32process

        if win32event.WaitForSingleObject(self._process, 0) == win32event.WAIT_TIMEOUT:
            return None
        return win32process.GetExitCodeProcess(self._process)

    def terminate(self) -> None:
        if self._job is not None:
            self._job.Close()
            self._job = None
            self._process.Close()
