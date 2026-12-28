"""When an agent run carries on, and when it pauses.

A fixed limit of 50 rounds used to pause a run however well it was going,
and the same call three rounds in a row paused it even while the result
kept changing. ``RunProgress`` decides instead: a run doing new work at a
progress check carries on, up to a ceiling; one mostly repeating itself
pauses; and a repeat means the same calls *and* the same results.
"""

from __future__ import annotations

import pytest

from polyglot_ai.core.ai.agent_progress import NUDGE_AFTER, PAUSE_AFTER, RunProgress


def _round(progress: RunProgress, *calls) -> None:
    progress.record([(name, args, result) for name, args, result in calls])


def _read(progress, path, result="contents"):
    _round(progress, ("file_read", f'{{"path": "{path}"}}', result))


def test_the_checkpoint_never_increases_the_ceiling():
    progress = RunProgress(checkpoint=50, ceiling=10)
    assert progress.ceiling == 10
    assert progress.checkpoint == progress.next_check == 10


def test_new_work_is_productive_at_the_checkpoint():
    progress = RunProgress(checkpoint=4, ceiling=100)
    for i in range(4):
        _read(progress, f"f{i}.py")

    assert progress.at_checkpoint
    assert progress.productive


def test_going_round_the_same_files_is_not_productive():
    progress = RunProgress(checkpoint=8, ceiling=100)
    for i in range(8):
        _read(progress, f"f{i % 2}.py")

    assert progress.at_checkpoint
    assert not progress.productive
    assert not progress.stuck  # it alternates, so no single repeat run


def test_half_new_rounds_are_still_productive():
    progress = RunProgress(checkpoint=4, ceiling=100)
    for path in ("a.py", "b.py", "a.py", "b.py"):
        _read(progress, path)

    assert progress.productive


def test_carrying_on_moves_the_next_check_and_starts_a_fresh_count():
    progress = RunProgress(checkpoint=4, ceiling=100)
    for i in range(4):
        _read(progress, f"f{i}.py")
    progress.carry_on()

    assert progress.next_check == 8
    assert progress.extended == 1
    assert not progress.at_checkpoint
    # The new window is judged on its own rounds: these repeat earlier work.
    for i in range(4):
        _read(progress, f"f{i}.py")
    assert progress.at_checkpoint
    assert not progress.productive


def test_the_next_check_never_passes_the_ceiling():
    progress = RunProgress(checkpoint=4, ceiling=6)
    for i in range(4):
        _read(progress, f"f{i}.py")
    progress.carry_on()

    assert progress.next_check == 6


def test_the_ceiling_is_reached():
    progress = RunProgress(checkpoint=2, ceiling=3)
    for i in range(3):
        _read(progress, f"f{i}.py")

    assert progress.at_ceiling


def test_the_same_call_and_result_counts_up_to_a_pause():
    progress = RunProgress(checkpoint=50, ceiling=200)
    seen = []
    for _ in range(PAUSE_AFTER):
        _read(progress, "a.py")
        seen.append((progress.repeats, progress.needs_nudge, progress.stuck))

    assert seen[0] == (1, False, False)
    assert seen[NUDGE_AFTER - 1] == (NUDGE_AFTER, True, False)
    assert seen[-1] == (PAUSE_AFTER, False, True)


def test_the_nudge_says_how_many_times_and_what_to_do():
    progress = RunProgress(checkpoint=50, ceiling=200)
    for _ in range(NUDGE_AFTER):
        _read(progress, "a.py")

    text = progress.nudge()
    assert f"{NUDGE_AFTER} rounds in a row" in text
    assert "Try a different approach" in text


@pytest.mark.parametrize(
    "results",
    [
        ["12 failed", "5 failed", "1 failed", "1 failed", "all passed"],
        ["building", "building", "building", "deployed", "deployed"],
    ],
    ids=["tests-improving", "deployment-finishing"],
)
def test_a_result_that_changes_resets_the_count(results):
    progress = RunProgress(checkpoint=50, ceiling=200)
    for result in results:
        _round(progress, ("shell_exec", '{"command": "pytest"}', result))
        assert not progress.stuck
    assert progress.repeats <= 3


def test_different_arguments_are_not_a_repeat():
    progress = RunProgress(checkpoint=50, ceiling=200)
    for i in range(PAUSE_AFTER + 2):
        _read(progress, f"f{i}.py", result="same text")

    assert progress.repeats == 1
    assert not progress.stuck


def test_a_round_of_several_calls_repeats_only_as_a_whole():
    progress = RunProgress(checkpoint=50, ceiling=200)
    for i in range(PAUSE_AFTER):
        _round(
            progress,
            ("file_read", '{"path": "a.py"}', "x"),
            ("file_read", '{"path": "b.py"}', "y" if i < 3 else f"y{i}"),
        )

    assert progress.repeats < PAUSE_AFTER


def test_timing_and_progress_noise_do_not_extend_failing_runs():
    progress = RunProgress(checkpoint=5, ceiling=50)
    for i in range(5):
        result = f"2026-04-01T12:00:0{i}Z attempt {i} {i}% failed after {120 + i}ms\n[exit code: 1]"
        _round(progress, ("shell_exec", '{"command":"pytest"}', result))
    assert progress.at_checkpoint and progress.stuck and not progress.productive


def test_unique_errors_do_not_count_as_work_but_improving_tests_do():
    progress = RunProgress(3, 50)
    for i in range(3):
        _round(progress, ("shell_exec", "{}", f"Error: different problem {i}"))
    assert not progress.productive
    progress = RunProgress(3, 50)
    for count in (12, 5, 1):
        _round(progress, ("shell_exec", "{}", f"{count} failed in 12.3s\n[exit code: 1]"))
    assert progress.productive and not progress.stuck


def test_the_same_arguments_written_differently_are_a_repeat():
    progress = RunProgress(checkpoint=5, ceiling=50)
    for args in (
        '{"path":"a.py","depth":1}',
        '{ "path": "a.py", "depth": 1 }',
        '{\n  "depth": 1,\n  "path": "a.py"\n}',
        '{"path":"\\u0061.py","depth":1}',
        '{"depth":1,"path":"a.py"} ',
    ):
        _round(progress, ("file_read", args, "contents"))
    assert progress.stuck and not progress.productive


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ('{"a": [1, 2]}', '{"a": [2, 1]}'),
        ('{"a": 1}', '{"a": "1"}'),
        ('{"a": 1}', '{"a": true}'),
        ('{"a": "x y"}', '{"a": "x  y"}'),
        ('{"a": 1', '{"a":1'),  # not JSON: compared as it is
    ],
)
def test_different_values_stay_different(one, other):
    progress = RunProgress(checkpoint=50, ceiling=200)
    _round(progress, ("panel_read", one, "same"))
    _round(progress, ("panel_read", other, "same"))
    assert progress.repeats == 1


@pytest.mark.asyncio
async def test_reading_files_that_mention_errors_is_work(tmp_path):
    from polyglot_ai.core.ai.tools import ToolRegistry
    from polyglot_ai.core.bridge import EventBus
    from polyglot_ai.core.file_ops import FileOperations
    from polyglot_ai.core.sandbox import Sandbox

    ops = FileOperations(EventBus())
    ops.set_project_root(tmp_path)
    registry = ToolRegistry(Sandbox(tmp_path), ops)
    progress = RunProgress(checkpoint=5, ceiling=50)
    for i, text in enumerate(
        (
            "import logging\n\nerror = None\n",
            "Error: is how every message in this file starts\n",
            "failed = []\n",
            "log = '''\n[exit code: 1]\n'''\n",
            "blocked = True\n",
        )
    ):
        (tmp_path / f"f{i}.py").write_text(text, encoding="utf-8")
        args = f'{{"path": "f{i}.py"}}'
        _round(progress, ("file_read", args, await registry.execute("file_read", args)))
    assert progress.productive

    # Reads that really fail are still no progress.
    progress = RunProgress(checkpoint=3, ceiling=50)
    for i in range(3):
        args = f'{{"path": "missing{i}.py"}}'
        _round(progress, ("file_read", args, await registry.execute("file_read", args)))
    assert not progress.productive


@pytest.mark.asyncio
async def test_the_exit_code_says_whether_a_command_worked(tmp_path):
    from polyglot_ai.core.ai.tools.shell_tools import shell_exec

    class Shell:
        code = 0

        async def exec_command(self, *args, **kwargs):
            return "error: is only a word here", self.code

    productive = []
    for code in (0, 2):
        shell = Shell()
        shell.code = code
        progress = RunProgress(checkpoint=1, ceiling=5)
        args = '{"command": "grep -n error a.py"}'
        _round(progress, ("shell_exec", args, await shell_exec(shell, {"command": "ls"})))
        productive.append(progress.productive)
    assert productive == [True, False]


@pytest.mark.asyncio
async def test_an_mcp_server_says_whether_its_tool_failed():
    from types import SimpleNamespace

    from polyglot_ai.core.mcp_client import MCPClient

    productive = []
    for failed in (False, True):

        async def call_tool(name, arguments, failed=failed):
            text = "it broke" if failed else "Error handling, chapter 1"
            return SimpleNamespace(content=[SimpleNamespace(text=text)], isError=failed)

        client = MCPClient.__new__(MCPClient)
        client._tools = {"mcp_docs_read": SimpleNamespace(server_name="docs", name="read")}
        client._sessions = {"docs": SimpleNamespace(call_tool=call_tool)}
        progress = RunProgress(checkpoint=1, ceiling=5)
        _round(progress, ("mcp_docs_read", "{}", await client.call_tool("mcp_docs_read", {})))
        productive.append(progress.productive)
    assert productive == [True, False]


def test_reading_historical_failure_counts_is_productive():
    from polyglot_ai.core.ai.tool_results import ToolContent

    progress = RunProgress(3, 50)
    for i in range(3):
        _round(progress, ("shell_exec", f'{{"command":"cat log{i}"}}', ToolContent("2 failed")))
    assert progress.productive


def test_empty_mcp_failure_does_not_count_as_work():
    from polyglot_ai.core.ai.tool_results import ToolFailure

    progress = RunProgress(3, 50)
    for i in range(3):
        _round(progress, ("mcp_read", f'{{"id":{i}}}', ToolFailure("")))
    assert not progress.productive


def test_redaction_preserves_the_real_exit_code_and_refusal():
    from polyglot_ai.core.ai import tool_results
    from polyglot_ai.core.sandbox import SandboxBlocked

    for kind in (tool_results.ToolFailure, SandboxBlocked):
        output = tool_results.like("redacted", kind("original", 7))
        assert isinstance(output, kind)
        assert tool_results.exit_code(output) == 7
        assert tool_results.failed(output)


@pytest.mark.parametrize("command,productive", [("python -m pytest", True), ("cat report", False)])
def test_only_failed_test_runs_get_credit_for_declining_counts(command, productive):
    from polyglot_ai.core.ai.tool_results import ToolFailure

    progress = RunProgress(3, 50)
    for count in (12, 5, 1):
        result = ToolFailure(f"{count} failed", 1)
        _round(progress, ("shell_exec", f'{{"command":"{command}"}}', result))
    assert progress.productive is productive


def test_legacy_reminder_after_exit_code_keeps_failure():
    from polyglot_ai.core.ai import tool_results

    progress = RunProgress(5, 50, repeats=3)
    legacy = "1 failed, 3 passed\n[exit code: 1]" + progress.nudge()
    assert tool_results.failed(legacy)
    assert tool_results.exit_code(legacy) == 1


@pytest.mark.parametrize(
    "command",
    [
        "make check",
        "tox",
        "nox -s unit",
        "mvn verify",
        "npm run e2e",
        "pytest-3 -q",
        "python scripts/smoke_test.py",
        "./scripts/run-tests.sh",
        "bash -c 'cd app && pytest -q'",
        "docker compose exec web sh -c 'pytest -q'",
    ],
)
def test_fewer_failures_are_progress_however_the_tests_are_run(command):
    import json

    from polyglot_ai.core.ai.tool_results import ToolFailure

    progress = RunProgress(4, 50)
    for count in (12, 9, 5, 1):
        result = ToolFailure(f"{count} failed\n[exit code: 1]", 1)
        _round(progress, ("shell_exec", json.dumps({"command": command}), result))
    assert progress.productive


@pytest.mark.asyncio
async def test_tools_that_hand_over_others_words_say_they_worked(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from polyglot_ai.core import aws_cli
    from polyglot_ai.core.ai import tool_results
    from polyglot_ai.core.ai.tools import ToolRegistry, aws_tools, docker_tools, k8s_tools
    from polyglot_ai.core.bridge import EventBus
    from polyglot_ai.core.file_ops import FileOperations
    from polyglot_ai.core.sandbox import Sandbox

    (tmp_path / "error.py").write_text("needle", encoding="utf-8")
    ops = FileOperations(EventBus())
    ops.set_project_root(tmp_path)
    registry = ToolRegistry(Sandbox(tmp_path), ops)
    found = await registry.execute("file_search", json.dumps({"pattern": "needle"}))
    assert found.startswith("error.py") and not tool_results.failed(found)

    log, code = "Error: refused\nretrying\nconnected", 0

    async def kubectl(*args, **kwargs):
        return log, code

    monkeypatch.setattr(k8s_tools, "_run_kubectl", kubectl)
    monkeypatch.setattr(docker_tools, "_check_docker", lambda: True)
    monkeypatch.setattr(
        docker_tools.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(stdout=log, stderr="", returncode=code),
    )
    monkeypatch.setattr(aws_cli, "run", lambda *a, **kw: (log, code))
    calls = (
        (docker_tools.docker_container_logs, {"container": "web"}),
        (k8s_tools.k8s_pod_logs, {"pod": "web", "name": "web", "namespace": "default"}),
        (aws_tools.aws_logs_tail, {"log_group": "/app"}),
        (aws_tools.aws_cli_tool, {"command": "s3 ls"}),
    )
    for tool, args in calls:
        result = await tool(args)
        assert "refused" in result and not tool_results.failed(result), tool.__name__
    # The same tools failing, in words that don't start like an error.
    log, code = "Unable to locate credentials", 255
    for tool, args in calls:
        assert tool_results.failed(await tool(args)), tool.__name__


@pytest.mark.parametrize(
    "command,summary",
    [
        ("vendor/bin/phpunit", "Tests: 20, Assertions: 30, Errors: 1, Failures: {}."),
        ("docker compose exec -T backend python manage.py test", "FAILED (failures={}, errors=1)"),
        ("php artisan test", "  Tests: {} failed, 5 passed"),
        ("pytest", "{} failed, 1 error"),
    ],
)
def test_runner_failure_totals_are_shared(command, summary):
    import json
    from polyglot_ai.core.ai.test_results import failure_count
    from polyglot_ai.core.ai.tool_results import ToolFailure
    from polyglot_ai.core.review.loop_verification import failed_test_summary

    progress = RunProgress(4, 20)
    for number in [8, 6, 4, 2]:
        text = summary.format(number)
        assert failed_test_summary(text)
        assert failure_count(text) == number + int("error" in text.lower())
        progress.record([("shell_exec", json.dumps({"command": command}), ToolFailure(text, 1))])
    assert progress.productive and progress.at_checkpoint
    assert not failed_test_summary("test: FAILED payments with 7 errors")


def test_later_empty_failure_total_cannot_hide_a_failed_suite():
    from polyglot_ai.core.review.loop_verification import failed_test_summary

    assert failed_test_summary("2 failed\nTests: 3, Failures: 0, Errors: 0.")
