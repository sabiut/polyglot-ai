"""Cross-framework regressions for plans, retries, saved checks and clean copies."""

import json
import pytest

from polyglot_ai.core.ai.models import Message, ToolCall
from polyglot_ai.core.ai.plan_parser import parse_plan_from_tool_call
from polyglot_ai.core.ai.plan_models import Plan, PlanStatus
from polyglot_ai.core.ai.tool_results import ToolContent, ToolFailure
from polyglot_ai.core.review import execution_checks as checks
from polyglot_ai.core.review import loop_verification, published
from polyglot_ai.core.review.loop import LoopConfig, LoopState
from polyglot_ai.core.sandbox import CommandStartError, Sandbox, _bounded_output
from tests.core.test_plan_executor import (
    CheckRegistry,
    FakeProvider,
    _executor,
    _shell_turn,
    _text_turn,
)

# Request, same scope, narrower or different scope, runner output.
MATRIX = [
    ("pytest -q", "python -m pytest", "pytest -k admin", "3 passed"),
    (
        "python -m unittest",
        "python -m unittest discover",
        "python -m unittest tests.test_admin",
        "Ran 3 tests in 0.3s",
    ),
    (
        "python manage.py test",
        "python manage.py test --noinput",
        "python manage.py test tasks",
        "Ran 3 tests in 0.3s",
    ),
    ("npm test", "npm run test", "npm test -- users.test.js", "Tests: 3 passed, 3 total"),
    ("jest", "jest --ci", "jest users.test.js", "Tests: 3 passed, 3 total"),
    ("vitest", "vitest run", "vitest run users", "Tests  3 passed (3)"),
    (
        "php artisan test",
        "php artisan test --parallel",
        "php artisan test --filter users",
        "Tests: 3 passed (4 assertions)",
    ),
    (
        "vendor/bin/phpunit",
        "vendor/bin/phpunit --no-coverage",
        "vendor/bin/phpunit --filter users",
        "OK (3 tests, 3 assertions)",
    ),
    (
        "mvn test",
        "mvn -q test",
        "mvn test -Dtest=Users",
        "[INFO] Tests run: 3, Failures: 0, Errors: 0, Skipped: 0",
    ),
    (
        "./mvnw test",
        "./mvnw test -B",
        "mvn test",
        "Tests run: 3, Failures: 0, Errors: 0, Skipped: 0",
    ),
    ("./gradlew test", "./gradlew --no-daemon test", "gradle test", "3 tests completed"),
    ("go test ./...", "go test -v ./...", "go test ./users", "ok  example.org/users  0.021s"),
    (
        "dotnet test",
        "dotnet test --verbosity minimal",
        "dotnet test --filter Category=Unit",
        "Passed! - Failed: 0, Passed: 3, Skipped: 0, Total: 3, Duration: 1 s",
    ),
]


def _draft(command, request=""):
    steps = [{"title": "Run the full suite with " + command, "verification": command}]
    plan = parse_plan_from_tool_call(json.dumps({"steps": steps}), request)
    plan = Plan.from_dict(plan.to_dict())
    plan.approve_all()
    return plan


def _result(command, output):
    call = ToolCall("check", "shell_exec", json.dumps({"command": command}))
    return checks.checks_run(
        [Message("assistant", tool_calls=[call]), Message("tool", output, tool_call_id="check")],
        {"check": "final"},
    )[0]


@pytest.mark.parametrize("required,alias,narrow,summary", MATRIX)
@pytest.mark.parametrize(
    "case", ["equivalent", "explicit", "narrow", "other_folder", "actual_failure"]
)
async def test_plan_matching(required, alias, narrow, summary, case):
    plan = _draft(required, "Run " + required if case == "explicit" else "")
    assert plan.steps[0].verification_mode == ("exact" if case == "explicit" else "equivalent")
    turns = []
    results = []
    if case == "actual_failure":
        turns.append(_shell_turn(required))
        results.append(ToolFailure("failed", 1))
    turns.extend(
        [
            _shell_turn(
                narrow if case == "narrow" else alias, "other" if case == "other_folder" else "."
            ),
            _text_turn("STATUS: completed"),
        ]
    )
    registry = CheckRegistry([*results, ToolContent(summary)])
    await _executor(FakeProvider(turns), registry).execute(plan)
    assert plan.status == (PlanStatus.COMPLETED if case == "equivalent" else PlanStatus.PAUSED), (
        plan.steps[0].result
    )


@pytest.mark.parametrize("required,alias,narrow,summary", MATRIX)
async def test_automatic_recovery_and_review_reopen(required, alias, narrow, summary):
    for candidate, allowed in [(alias, True), (narrow, False)]:
        command = f"docker compose exec backend {candidate}"
        plan = _draft(required)
        plan.steps[0].verification = None
        call = _shell_turn(command)
        call[0].delta_content = f"I can't run {required} locally, so I'll use the container."
        registry = CheckRegistry([ToolContent(summary)])
        await _executor(FakeProvider([call, _text_turn("STATUS: completed")]), registry).execute(
            plan
        )
        assert bool(registry.executed) == allowed
        assert plan.status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)
        if not checks.is_check(command):
            assert not allowed
            continue
        old = _result(required, CommandStartError("missing", 1))
        new = _result(command, ToolContent(summary))
        saved = LoopState.from_json(
            LoopState(task="retry", config=LoopConfig(), checks=[old, new]).to_json()
        ).checks
        assert len(saved) == 2
        assert checks.combine_checks(saved) == (saved[1:] if allowed else saved)
        if allowed:
            assert loop_verification.test_count(new) == (0 if required.startswith("go ") else 3)


OUTCOMES = [
    ("npm test", "Tests: 1 failed, 2 passed, 3 total", "failed"),
    ("node --test", "# tests 3\n# pass 0\n# fail 0\n# skipped 3", "incomplete"),
    ("vitest run", "Tests  2 failed | 3 passed (5)", "failed"),
    ("mvn test", "[ERROR] Tests run: 3, Failures: 0, Errors: 1, Skipped: 0", "failed"),
    ("mvn test", "[INFO] Tests run: 3, Failures: 0, Errors: 0, Skipped: 3", "incomplete"),
    ("gradle test", "4 tests completed, 2 failed", "failed"),
    ("gradle test", "2 tests completed, 2 skipped", "incomplete"),
    ("dotnet test", "Failed! - Failed: 1, Passed: 2, Skipped: 0, Total: 3", "failed"),
    ("dotnet test", "Passed! - Failed: 0, Passed: 0, Skipped: 2, Total: 2", "incomplete"),
    (
        "go test ./...",
        "?  example.org/a [no test files]\n? example.org/b [no test files]",
        "incomplete",
    ),
    ("go test ./...", "ok  example.org/a  0.02s\nFAIL example.org/b 0.8s", "failed"),
    ("go test ./...", "?  example.org/a [no test files]\nok  example.org/b  (cached)", "passed"),
    ("pytest", "3 skipped", "incomplete"),
    ("php artisan test", "Tests: 2 failed, 3 passed", "failed"),
]


@pytest.mark.parametrize("command,summary,expected", OUTCOMES)
@pytest.mark.parametrize("clipped", [True, False])
async def test_runner_summary_shared_with_clean_copy(
    monkeypatch, tmp_path, command, summary, expected, clipped
):
    output = summary
    if clipped:
        padding = "text\n" * 1400
        output = _bounded_output((padding + summary + "\n" + padding).encode())
        assert summary not in output
    record = _result(command, output)
    assert record["passed"] == (expected == "passed")
    assert record["empty_suite"] == (expected == "incomplete")

    async def run(*args, **kwargs):
        return output, 0

    monkeypatch.setattr(published, "_export", lambda *args: None)
    monkeypatch.setattr(published, "_program_problem", lambda *args: "")
    monkeypatch.setattr(published, "command_problem", lambda *args: "")
    monkeypatch.setattr(Sandbox, "exec_command", run)
    assert await published.clean_check(tmp_path, "a" * 40, command, lambda: True) == expected


@pytest.mark.parametrize(
    "cmd",
    [
        "gradle test --dry-run",
        "mvn test -DskipTests",
        "mvn test -Dmaven.test.skip=true",
        "go test -c",
        "go test -list .",
        "dotnet test --list-tests",
        "npm test -- --listTests",
        "phpunit --list-tests",
        "pytest --collect-only",
    ],
)
def test_noop_is_never_evidence(cmd):
    assert not checks.is_check(cmd)
    assert not checks.is_check("docker compose exec backend " + cmd)


@pytest.mark.parametrize("command", ["mvn -q test", "./mvnw test", "gradle --no-daemon test"])
def test_recognition_never_grants_tool_approval(command):
    from polyglot_ai.core.ai.tools.agent_policy import is_agent_approved

    assert checks.is_check(command)
    assert not is_agent_approved("shell_exec", {"command": command})


@pytest.mark.parametrize(
    "command,output,count",
    [
        ("node --test", "# tests 3\n# pass 2\n# fail 0\n# skipped 1", 2),
        ("go test ./...", "ok  example.org/pkg  (cached)", 0),
        ("mvn test", "[INFO] Tests run: 5, Failures: 0, Errors: 0, Skipped: 2", 3),
        ("dotnet test", "Passed! - Failed: 0, Passed: 3, Skipped: 1, Total: 4", 3),
    ],
)
def test_positive_native_counts_survive_clipping_and_reload(command, output, count):
    padding = "a\n" * 3500
    result = _result(command, _bounded_output((padding + output + "\n" + padding).encode()))
    saved = LoopState.from_json(
        LoopState(task="check", config=LoopConfig(), checks=[result]).to_json()
    ).checks
    assert len(saved) == 1 and saved[0]["passed"]
    assert loop_verification.test_count(saved[0]) == count


def test_no_cross_runner_output_or_mixed_suite_approval():
    assert _result(
        "go test ./...", ToolContent("4 tests completed, 2 failed\nok example.org/pkg (cached)")
    )["passed"]
    assert not _result(
        "mvn test",
        ToolContent(
            "Tests run: 1, Failures: 1, Errors: 0, Skipped: 0\nTests run: 1, Failures: 0, Errors: 0, Skipped: 0"
        ),
    )["passed"]
