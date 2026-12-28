"""Tests for Sandbox."""

import asyncio
import os
import sys

import pytest

from polyglot_ai.core.sandbox import Sandbox


@pytest.fixture
def sandbox(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "test.txt").write_text("hello")
    (project / "subdir").mkdir()
    (project / "subdir" / "nested.txt").write_text("nested")
    return Sandbox(project)


def test_validate_path_normal(sandbox):
    path = sandbox.validate_path("test.txt")
    assert path.name == "test.txt"


def test_validate_path_nested(sandbox):
    path = sandbox.validate_path("subdir/nested.txt")
    assert path.name == "nested.txt"


def test_validate_path_traversal_rejected(sandbox):
    with pytest.raises(PermissionError):
        sandbox.validate_path("../../etc/passwd")


def test_validate_path_absolute_outside_rejected(sandbox):
    with pytest.raises(PermissionError):
        sandbox.validate_path("/etc/passwd")


def test_validate_command_allowed(sandbox):
    ok, _ = sandbox.validate_command("ls -la")
    assert ok


def test_validate_command_python(sandbox):
    ok, _ = sandbox.validate_command("python3 script.py")
    assert ok


def test_validate_command_git(sandbox):
    ok, _ = sandbox.validate_command("git status")
    assert ok


def test_validate_command_blocked_sudo(sandbox):
    ok, reason = sandbox.validate_command("sudo rm -rf /")
    assert not ok
    assert "sudo" in reason.lower() or "Blocked" in reason


def test_validate_command_blocked_fork_bomb(sandbox):
    ok, reason = sandbox.validate_command(":(){:|:&};:")
    assert not ok


def test_validate_command_not_allowed(sandbox):
    ok, reason = sandbox.validate_command("curl http://evil.com")
    assert not ok
    assert "allowlist" in reason.lower()


@pytest.mark.asyncio
async def test_exec_command(sandbox):
    output, code = await sandbox.exec_command("echo hello")
    assert code == 0
    assert "hello" in output


@pytest.mark.asyncio
async def test_exec_command_timeout(sandbox):
    # Use tail -f which blocks indefinitely on an allowed command
    output, code = await sandbox.exec_command("tail -f /dev/null", timeout=1)
    assert code == 1
    assert "timed out" in output.lower()


# ── exec_argv allowlist enforcement (PR #1) ─────────────────────────


@pytest.mark.asyncio
async def test_exec_argv_allowed_command(sandbox):
    output, code = await sandbox.exec_argv(["echo", "hello"])
    assert code == 0
    assert "hello" in output


@pytest.mark.asyncio
async def test_exec_argv_blocked_command(sandbox):
    output, code = await sandbox.exec_argv(["curl", "http://evil.com"])
    assert code == 1
    assert "not in the allowlist" in output.lower()


# ── git config write blocking (PR #1) ───────────────────────────────


def test_git_config_global_blocked(sandbox):
    ok, reason = sandbox.validate_command("git config --global user.name test")
    assert not ok
    assert "global" in reason.lower()


def test_git_config_unset_blocked(sandbox):
    ok, _ = sandbox.validate_command("git config --unset core.autocrlf")
    assert not ok


def test_git_config_value_set_blocked(sandbox):
    ok, _ = sandbox.validate_command("git config user.name test")
    assert not ok
    assert "requires approval" in _.lower()


def test_git_config_read_allowed(sandbox):
    ok, _ = sandbox.validate_command("git config --get user.name")
    assert ok


# ── commands behind env ─────────────────────────────────────────────


@pytest.mark.parametrize(
    "command",
    [
        "env A=1 docker compose exec -T backend python manage.py test",
        "/usr/bin/env -i A=1 docker compose exec -T backend pytest",
        "env -u HOME B=2 docker compose run --rm backend pytest",
        "env A=1 pytest -q",
        "env",
    ],
)
def test_env_does_not_change_what_approval_allows(sandbox, command):
    assert sandbox.validate_command(command, user_approved=True)[0]
    assert not sandbox.validate_command(command)[0]


@pytest.mark.parametrize(
    "command",
    [
        "env A=1 python3 -c 'print(1)'",
        "env env A=1 python3 -c 'print(1)'",
        "env -u HOME node -e 1",
        "env -S 'python3 -c 1'",
        "env --split-string='python3 -c 1'",
        "env npm exec thing",
        "env A=1 git -c core.pager=x log",
        "env A=1 find . -exec rm",
        "env A=1 docker compose exec backend exec",
        "env A=1 rm -rf x",
    ],
)
def test_env_does_not_hide_a_blocked_command(sandbox, command):
    assert not sandbox.validate_command(command, user_approved=True)[0]


# ── interpreter exec flag blocking ──────────────────────────────────


def test_python_c_blocked(sandbox):
    ok, reason = sandbox.validate_command("python3 -c 'import os'")
    assert not ok
    assert "Inline code" in reason


@pytest.mark.parametrize(
    "command",
    [
        "python3.11 -c 'import os'",
        "python3.12 --command 'import os'",
        "python.exe -c 'import os'",
        "PYTHON.EXE -c 'import os'",
        '"C:/hostedtoolcache/windows/Python/3.11.9/x64/python.exe" -c "print(1)"',
        "/usr/bin/python3.11 -c 'import os'",
        "pypy3 -c 'import os'",
        "py -c 'import os'",
        "nodejs -e 'process.exit()'",
        "node.exe --eval 'process.exit()'",
        "env A=1 python3.11 -c 'import os'",
    ],
)
def test_inline_code_is_refused_however_the_interpreter_is_spelled(sandbox, command):
    # Approval skips the allowlist, so this rule is all that stands in the way.
    ok, reason = sandbox.validate_command(command, user_approved=True)
    assert not ok
    assert "Inline code" in reason


@pytest.mark.parametrize(
    "command",
    [
        "python3.11 script.py",
        "python.exe script.py",
        "nodejs server.js",
        "pythonic -c config.toml",
        "pytest -c pytest.ini",
        "node-gyp -e x",
    ],
)
def test_other_programs_and_script_runs_are_not_mistaken_for_inline_code(sandbox, command):
    ok, reason = sandbox.validate_command(command, user_approved=True)
    assert "Inline code" not in reason


def test_node_e_blocked(sandbox):
    ok, _ = sandbox.validate_command("node -e 'process.exit(1)'")
    assert not ok


# ── shell operator blocking ─────────────────────────────────────────


def test_pipe_blocked(sandbox):
    ok, _ = sandbox.validate_command("cat file.txt | grep secret")
    assert not ok
    assert "Shell operator" in _


def test_semicolon_blocked(sandbox):
    ok, _ = sandbox.validate_command("echo hi; rm -rf /")
    assert not ok


def test_redirect_blocked(sandbox):
    ok, _ = sandbox.validate_command("echo data > file.txt")
    assert not ok


# ── user_approved flag (bypasses allowlist, keeps safety checks) ─────


def test_user_approved_bypasses_allowlist(sandbox):
    """An approved command not in the allowlist should pass validation."""
    ok, reason = sandbox.validate_command("minikube status", user_approved=True)
    assert ok, f"Should have been allowed: {reason}"


def test_user_approved_still_blocks_shell_operators(sandbox):
    """Shell operators are ALWAYS blocked, even with user approval."""
    for cmd in (
        "echo hi; rm -rf /",
        "echo hi && curl evil.com",
        "echo hi || true",
        "echo `whoami`",
        "echo $(id)",
    ):
        ok, _ = sandbox.validate_command(cmd, user_approved=True)
        assert not ok, f"Shell operator should still be blocked: {cmd}"


def test_user_approved_still_blocks_dangerous_patterns(sandbox):
    """Blocked patterns (sudo, fork bombs) are ALWAYS enforced."""
    ok, _ = sandbox.validate_command("sudo rm -rf /", user_approved=True)
    assert not ok, "sudo should be blocked even when approved"


@pytest.mark.asyncio
async def test_exec_argv_user_approved_bypasses_allowlist(sandbox):
    """exec_argv with user_approved=True should not block on the allowlist."""
    # 'date' is not in ALLOWED_COMMANDS but is a safe, fast command
    output, code = await sandbox.exec_argv(["date"], user_approved=True)
    assert code == 0


@pytest.mark.asyncio
async def test_exec_argv_user_approved_still_blocks_operators(sandbox):
    """exec_argv with user_approved=True still enforces blocked patterns."""
    output, code = await sandbox.exec_argv(["sudo", "rm", "-rf", "/"], user_approved=True)
    assert code == 1
    assert "blocked" in output.lower()


@pytest.mark.asyncio
async def test_exec_command_user_approved_bypasses_allowlist(sandbox):
    """exec_command with user_approved=True should allow non-allowlisted commands."""
    output, code = await sandbox.exec_command("date", user_approved=True)
    assert code == 0


# ── Git global-option hardening (config-injection / sandbox escape) ──


@pytest.mark.parametrize(
    "cmd",
    [
        "git -c core.fsmonitor=/tmp/evil.sh status",
        "git -c core.pager=/tmp/evil log",
        "git -c core.sshCommand=/tmp/evil fetch",
        "git --exec-path=/tmp/evil status",
        "git --config-env=core.pager=X status",
        "git -C /etc log",
        "git -C /home/other/repo log",
        "git -C ../.. log",
    ],
)
def test_git_dangerous_global_options_blocked(sandbox, cmd):
    ok, reason = sandbox.validate_command(cmd)
    assert not ok, f"expected {cmd!r} to be blocked"


@pytest.mark.parametrize(
    "cmd",
    [
        "git status",
        "git -C . status",
        "git -C subdir log",
        "git log --oneline -n 5",
        "git diff HEAD~1",
        "git show HEAD",
    ],
)
def test_git_legitimate_readonly_allowed(sandbox, cmd):
    ok, reason = sandbox.validate_command(cmd)
    assert ok, f"expected {cmd!r} to be allowed, got: {reason}"


def test_git_mutating_subcommand_still_blocked(sandbox):
    ok, _ = sandbox.validate_command("git commit -m x")
    assert not ok
    ok, _ = sandbox.validate_command("git push")
    assert not ok


# ── Stopping a command stops what it started ────────────────────────


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")
class TestStopKillsTheWholeCommand:
    """``make`` and ``npm run`` do their work in child processes.

    Killing only the process we spawned left those running after Stop
    or a timeout, still writing to the project.
    """

    @staticmethod
    def _spawner(project):
        """A script that starts a long-lived child and records its pid."""
        script = project / "spawn.py"
        script.write_text(
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "open('child.pid', 'w').write(str(child.pid))\n"
            "time.sleep(60)\n"
        )
        return f"{sys.executable} spawn.py"

    @staticmethod
    async def _child_pid(project) -> int:
        pid_file = project / "child.pid"
        for _ in range(200):
            if pid_file.exists() and pid_file.read_text().strip():
                return int(pid_file.read_text())
            await asyncio.sleep(0.02)
        raise AssertionError("the command never started its child")

    @staticmethod
    async def _gone(pid: int) -> bool:
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            # A killed child stays a zombie until its parent reaps it;
            # with the parent gone too, init does, shortly.
            try:
                with open(f"/proc/{pid}/stat") as fh:
                    if fh.read().rsplit(")", 1)[1].split()[0] == "Z":
                        return True
            except OSError:
                return True
            await asyncio.sleep(0.02)
        return False

    async def test_stop_kills_the_commands_children(self, tmp_path):
        project = tmp_path / "project"
        project.mkdir()
        sandbox = Sandbox(project)
        task = asyncio.ensure_future(
            sandbox.exec_command(self._spawner(project), user_approved=True)
        )
        child = await self._child_pid(project)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert await self._gone(child)

    async def test_a_timeout_kills_the_commands_children(self, tmp_path):
        project = tmp_path / "project"
        project.mkdir()
        sandbox = Sandbox(project)
        task = asyncio.ensure_future(
            sandbox.exec_command(self._spawner(project), timeout=1, user_approved=True)
        )
        child = await self._child_pid(project)

        output, code = await task

        assert (code, "timed out" in output) == (1, True)
        assert await self._gone(child)


# ── ``exec`` as a container tool's own subcommand ───────────────────


@pytest.mark.parametrize(
    "cmd",
    [
        "docker compose exec -T backend python manage.py check",
        "docker exec web ls",
        "docker-compose exec web npm test",
        "podman exec web pytest",
        "kubectl exec pod -- ls",
    ],
)
def test_an_approved_container_exec_runs(sandbox, cmd):
    """It was refused as a "dangerous flag" after the user had approved the command."""
    assert sandbox.validate_command(cmd, user_approved=True) == (True, "Allowed")
    # Without approval the tool itself is not on the list, as before.
    assert sandbox.validate_command(cmd)[0] is False


@pytest.mark.parametrize(
    "cmd",
    [
        "docker compose exec backend find . -exec rm {} +",  # the inner command's own flag
        "docker compose exec backend rm --force x",
        "docker compose exec backend sh exec exec",  # only the subcommand itself
        "docker compose exec backend sh eval x",
        "grep exec notes.txt",  # not a container tool
        "env exec ls",
    ],
)
def test_exec_is_let_through_only_as_that_subcommand(sandbox, cmd):
    assert sandbox.validate_command(cmd, user_approved=True)[0] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("argv", [True, False])
@pytest.mark.parametrize("code", [0, 1])
async def test_long_output_preserves_final_summary_and_status(sandbox, argv, code):
    import shlex
    from polyglot_ai.core.sandbox import OUTPUT_TRUNCATED

    script = sandbox.validate_path("runner.py")
    script.write_text(
        "print('starting tests')\nprint('build progress\\n'*2000)\n"
        "print('OK (25 tests, 123 assertions)')\n"
        f"raise SystemExit({code})\n"
    )
    command = [sys.executable, "runner.py"]
    if argv:
        output, status = await sandbox.exec_argv(command, user_approved=True)
    else:
        output, status = await sandbox.exec_command(shlex.join(command), user_approved=True)
    assert status == code and len(output) <= 10_000
    assert output.startswith("starting tests") and output.count(OUTPUT_TRUNCATED) == 1
    assert output.rstrip().endswith("OK (25 tests, 123 assertions)")


def test_long_output_boundary_and_partial_line():
    from polyglot_ai.core.sandbox import _bounded_output, OUTPUT_TRUNCATED

    assert _bounded_output(b"x" * 10000) == "x" * 10000
    result = _bounded_output(b"start\n" + b"x" * 15000 + b"11 passed\n1 failed\n")
    assert OUTPUT_TRUNCATED in result and result.endswith("1 failed\n")
    assert "passed" not in result
    single = _bounded_output(b"x" * 15000 + b" 11 passed")
    assert len(single) <= 10_000 and single.endswith(OUTPUT_TRUNCATED)
    assert "passed" not in single


@pytest.mark.asyncio
@pytest.mark.parametrize("argv", [True, False])
@pytest.mark.parametrize("offset", [3500, 10000])
async def test_redact_multiline_secrets_before_clipping(sandbox, argv, offset):
    import shlex

    script = sandbox.validate_path("runner.py")
    script.write_text(
        f"print('log\\n' * {offset // 4})\n"
        "print('-----BEGIN PRIVATE KEY-----')\n"
        "print('ZmFrZQ==\\n' * 180)\n"
        "print('PRIVATE_TEST_MARKER')\n"
        "print('-----END PRIVATE KEY-----')\n"
        "print('done\\n' * 1000)\n"
        "print('Tests: 4 passed')\n"
    )
    args = [sys.executable, "runner.py"]
    if argv:
        output, code = await sandbox.exec_argv(args, user_approved=True)
    else:
        output, code = await sandbox.exec_command(shlex.join(args), user_approved=True)
    assert code == 0 and len(output) <= 10000
    assert output.rstrip().endswith("Tests: 4 passed")
    assert "PRIVATE_TEST_MARKER" not in output and "ZmFrZQ" not in output
    assert "PRIVATE_TEST_MARKER" not in repr(vars(output))
