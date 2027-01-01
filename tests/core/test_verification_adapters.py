"""Cross-framework regressions for plans, retries, saved checks and clean copies."""

import json
import os
import pytest

from polyglot_ai.core.ai import plan_verification
from polyglot_ai.core.ai.models import Message, ToolCall
from polyglot_ai.core.ai.plan_parser import InvalidVerification, parse_plan_from_tool_call
from polyglot_ai.core.ai.plan_models import Plan, PlanStatus
from polyglot_ai.core.ai.tool_results import ToolContent, ToolFailure
from polyglot_ai.core.review import execution_checks as checks
from polyglot_ai.core.review import loop_verification, published
from polyglot_ai.core.review.loop import LoopConfig, LoopState, checks_summary, checks_text
from polyglot_ai.core.sandbox import CommandStartError, Sandbox, SandboxBlocked, _bounded_output
from tests.core.test_plan_executor import (
    CheckRegistry,
    FakeProvider,
    _executor,
    _shell_turn,
    _text_turn,
)

# Request, same scope, narrower or different scope, runner output.
MATRIX = [
    (
        "mvn clean test",
        "mvn -B clean test",
        "mvn test",
        "Tests run: 3, Failures: 0, Errors: 0, Skipped: 0",
    ),
    (
        "./gradlew --offline test",
        "./gradlew test --offline --info",
        "./gradlew test",
        "3 tests completed",
    ),
    (
        "./gradlew clean test",
        "./gradlew --info clean test",
        "./gradlew :app:test",
        "3 tests completed",
    ),
    (
        "mvn --offline -e test",
        "mvn -o test",
        "mvn test",
        "Tests run: 3, Failures: 0, Errors: 0, Skipped: 0",
    ),
    ("go test -race ./...", "go test -v -race ./...", "go test ./...", "ok example.org/app 0.01s"),
    (
        "go test -cover -count=1 ./...",
        "go test -count=1 -cover -v ./...",
        "go test -cover ./...",
        "ok example.org/app 0.01s",
    ),
    (
        "dotnet test -c Release",
        "dotnet test --configuration Release --nologo",
        "dotnet test -c Debug",
        "Passed! - Failed: 0, Passed: 3, Skipped: 0, Total: 3",
    ),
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
    (
        "node --test",
        "node --test --test-reporter=spec",
        "node --test --test-name-pattern=users",
        "ℹ tests 3\nℹ pass 3\nℹ fail 0",
    ),
    ("npm t", "npm run test", "pytest", "Tests: 3 passed, 3 total"),
    ("npm run-script test", "npm test", "npm run test:e2e", "Tests: 3 passed, 3 total"),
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
    (
        "./gradlew test",
        "./gradlew test -q",
        "./gradlew test --tests com.acme.Users",
        "3 tests completed",
    ),
    (
        "mvn -B test",
        "mvn test",
        "mvn -B test -Dtest=Users",
        "Tests run: 3, Failures: 0, Errors: 0, Skipped: 0",
    ),
    (
        "./mvnw -B test",
        "./mvnw test",
        "./mvnw -Dtest=AdminTest test",
        "Tests run: 3, Failures: 0, Errors: 0, Skipped: 0",
    ),
    (
        "go test ./...",
        "go test -json ./...",
        "go test -json ./users",
        '{"Action":"pass","Package":"example.org/users","Test":"TestRead"}',
    ),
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


SPEC = "node --test --test-reporter=spec --experimental-test-isolation=none"
OUTCOMES = [
    ("python3 scripts/smoke_test.py --persistence", "PASS functional\nFAIL persistence", "failed"),
    ("python3 scripts/smoke_test.py", "FAILED runtime\nPASS functional", "failed"),
    ("npx playwright test", "3 passed (1.2s)\nFAIL browser", "failed"),
    (
        SPEC,
        "ℹ tests 1\nℹ suites 0\nℹ pass 0\nℹ fail 0\nℹ cancelled 0\nℹ skipped 1\nℹ todo 0",
        "incomplete",
    ),
    (SPEC, "ℹ tests 2\nℹ pass 1\nℹ fail 1", "failed"),
    (SPEC, "ℹ pass 1\nℹ cancelled 1", "failed"),
    (SPEC, "ℹ pass 1\nℹ fail 0\nℹ skipped 1", "passed"),
    ("mvn test", "[INFO] Tests are skipped.\n[INFO] BUILD SUCCESS", "incomplete"),
    (
        "./mvnw test",
        "[INFO] Tests are skipped.\n[INFO] Tests run: 2, Failures: 0, Errors: 0, Skipped: 0",
        "passed",
    ),
    ("./gradlew test", "> Task :test NO-SOURCE\nBUILD SUCCESSFUL in 1s", "incomplete"),
    ("./gradlew test", "> Task :lib:test SKIPPED\nBUILD SUCCESSFUL in 1s", "incomplete"),
    ("./gradlew test", "> Task :lib:test SKIPPED\n> Task :api:test\n3 tests completed", "passed"),
    ("./gradlew test", "> Task :lib:test SKIPPED\n> Task :api:test FAILED", "failed"),
    ("dotnet test", "Test Run Failed.\nTotal tests: 3\n     Passed: 1\n     Failed: 2", "failed"),
    ("dotnet test", "Total tests: 3\n     Passed: 1\n     Failed: 2", "failed"),
    ("dotnet test", "Test Run Successful.\nTotal tests: 3\n     Skipped: 3", "incomplete"),
    ("dotnet test", "Total tests: 2\n Passed: 1\n Skipped: 1", "passed"),
    (
        "go test -cover ./...",
        "ok  example.org/pkg 0.03s coverage: 75.0% of statements\n?  example.org/cmd [no test files]",
        "passed",
    ),
    (
        "go test -json ./...",
        '{"Action":"fail","Package":"example.org/pkg","Elapsed":0.123}',
        "failed",
    ),
    (
        "go test -json ./...",
        '{"Action":"pass","Package":"a","Test":"TestA"}\n{"Action":"fail","Package":"b"}',
        "failed",
    ),
    (
        "go test -json ./...",
        '{"Action":"skip","Package":"a"}\n{"Action":"pass","Package":"b","Test":"TestB"}',
        "passed",
    ),
    (
        "go test -json ./...",
        '{"Action":"skip","Package":"a","Test":"TestA"}\n{"Action":"output","Package":"a","Output":"ok a 0.03s"}\n{"Action":"pass","Package":"a"}',
        "incomplete",
    ),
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
        "go test -count=0 ./...",
        "go test -count 0 ./...",
        "go test ./... -test.count=0",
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


@pytest.mark.parametrize(
    "command,full",
    [
        ("./gradlew test --tests com.acme.Users", "./gradlew test"),
        ("gradle test --tests=com.acme.Users", "gradle test"),
        ("./mvnw test -Dtest=AdminTest", "./mvnw test"),
        ("mvn -Dtest=AdminTest -B test", "mvn -B test"),
    ],
)
async def test_java_selector_failure_requires_exact_rerun(command, full):
    assert checks.is_check(command)
    failed = _result(command, ToolFailure("failed", 1))
    assert failed["test_result"] == "failed"
    assert failed["test_scope"]["coverage"] == "targeted"
    assert not checks.matches_test_scope(failed["test_scope"], command=full, full=True)
    assert checks.matches_test_scope(failed["test_scope"], command=command)
    passed = _result(full, ToolContent("BUILD SUCCESS"))
    assert checks.combine_checks([failed, passed]) == [failed, passed]
    assert all(
        c["passed"]
        for c in checks.combine_checks(
            [failed, passed, _result(command, ToolContent("BUILD SUCCESS"))]
        )
    )
    plan = _draft(full)
    await _executor(
        FakeProvider([_shell_turn(command), _shell_turn(full), _text_turn("STATUS: completed")]),
        CheckRegistry([ToolFailure("failed", 1), ToolContent("BUILD SUCCESS")]),
    ).execute(plan)
    assert plan.status == PlanStatus.PAUSED


@pytest.mark.parametrize(
    "command,coverage",
    [
        ("pytest -k user", "targeted"),
        ("npm test -- users.test.js", "targeted"),
        ("php artisan test --filter users", "targeted"),
        ("go test -json ./users", "targeted"),
        ("dotnet test --filter Category=Unit", "targeted"),
        ("mvn -B test", "full"),
        ("go test -json ./...", "full"),
        ("pytest --unknown", "unknown"),
        ("go test ./... -invalid", "unknown"),
        ("./gradlew test --tests", "unknown"),
    ],
)
def test_coverage_keeps_exact_scope_and_legacy_saves(command, coverage):
    scope = checks.test_scope(command)
    assert scope["coverage"] == coverage
    assert checks.matches_test_scope(scope, full=True) == (coverage == "full")
    legacy = dict(scope)
    del legacy["coverage"]
    assert checks.matches_test_scope(legacy, full=True) == (coverage == "full")
    state = LoopState(
        task="review", config=LoopConfig(), checks=[{"command": command, "test_scope": legacy}]
    )
    assert LoopState.from_json(state.to_json()).checks == state.checks


@pytest.mark.parametrize(
    "command,output,result",
    [
        ("mvn test", "BUILD SUCCESS", "unknown"),
        ("mvn test", "[INFO] Tests are skipped.", "skipped"),
        ("./gradlew test", "> Task :test NO-SOURCE", "empty"),
        ("dotnet test", "Total tests: 5\n Passed: 2", "incomplete"),
        ("go test ./...", "ok example.org/a (cached)", "passed"),
        ("node --test", "ℹ pass 0\nℹ skipped 1", "skipped"),
        ("node --test", "ℹ pass 1\nℹ fail 1", "failed"),
        ("pytest", "2 skipped", "skipped"),
        ("php artisan test", "no summary", "incomplete"),
    ],
)
def test_result_is_distinct_from_coverage_after_reload(command, output, result):
    row = _result(command, ToolContent(output))
    state = LoopState.from_json(LoopState(task="test", config=LoopConfig(), checks=[row]).to_json())
    [saved] = state.checks
    assert saved["test_result"] == result
    assert saved["test_scope"]["coverage"] == "full"
    assert saved["passed"] == (result in {"unknown", "passed"})
    assert not loop_verification.test_count(saved)
    if result == "skipped":
        for report in (checks_summary, checks_text):
            assert "tests skipped (no tests ran)" in report(state)


@pytest.mark.parametrize(
    "field,value", [("test_result", "invented"), ("coverage", "partial"), ("coverage", "full")]
)
def test_invalid_saved_classifications_are_rejected(field, value):
    row = _result("mvn test -Dtest=AdminTest", ToolContent("BUILD SUCCESS"))
    if field == "coverage":
        row["test_scope"][field] = value
    else:
        row[field] = value
    state = LoopState(task="review", config=LoopConfig(), checks=[row])
    with pytest.raises(ValueError, match="damaged field: checks"):
        LoopState.from_json(state.to_json())


@pytest.mark.parametrize(
    "command", ["./gradlew test --tests com.acme.Users", "./mvnw test -Dtest=AdminTest"]
)
def test_new_selectors_do_not_change_approval_or_allow_noops(command):
    from polyglot_ai.core.ai.tools.agent_policy import is_agent_approved

    assert not is_agent_approved("shell_exec", {"command": command})
    noop = " --dry-run" if "gradle" in command else " -DskipTests"
    assert not checks.is_check(command + noop)
    assert not checks.is_check("docker compose exec backend " + command + noop)
    assert checks.is_check("docker compose exec backend " + command)


@pytest.mark.parametrize(
    "command,coverage",
    [
        ("mvn clean test", "full"),
        ("mvn -q clean test", "full"),
        ("./gradlew clean test", "full"),
        ("mvn -pl api test", "targeted"),
        ("mvn -pl api,web -am test", "targeted"),
        ("./gradlew :app:test", "targeted"),
        ("./gradlew :test", "targeted"),
        ("mvn clean verify", "unknown"),
        ("gradle clean check", "unknown"),
    ],
)
def test_clean_modules_and_project_tasks_are_recognized_without_approval(command, coverage):
    from polyglot_ai.core.ai.tools.agent_policy import is_agent_approved

    assert checks.is_check(command)
    assert checks.test_scope(command)["coverage"] == coverage
    assert not is_agent_approved("shell_exec", {"command": command})


@pytest.mark.parametrize(
    "command",
    [
        "mvn clean",
        "mvn clean deploy",
        "mvn clean test deploy",
        "mvn test clean",
        "mvn clean test -DskipTests",
        "./gradlew clean test -x test",
        "mvn -pl !api test",
    ],
)
def test_clean_never_makes_another_task_a_check(command):
    assert not checks.is_check(command)


@pytest.mark.parametrize(
    "command,coverage",
    [
        ("go test -race ./...", "full"),
        ("go test -count=1 -cover -failfast ./...", "full"),
        ("go test -timeout=30s -p=4 -parallel=8 ./...", "full"),
        ("go test -race ./pkg", "targeted"),
        ("go test -run TestUser -race ./...", "targeted"),
        # These change which tests run, or whether a fresh build is tested.
        ("go test -short ./...", "unknown"),
        ("dotnet test --no-build", "unknown"),
        ("dotnet test -c", "unknown"),
        ("dotnet test --no-restore", "full"),
        ("dotnet test -c Release", "full"),
        ("dotnet test --configuration Debug --nologo", "full"),
        ("mvn test -o", "full"),
        ("mvn --offline -e test", "full"),
        ("./gradlew test --info", "full"),
        ("gradle test --stacktrace --offline", "full"),
    ],
)
def test_reporting_and_scheduling_flags_keep_a_full_run_full(command, coverage):
    scope = checks.test_scope(command)
    assert scope["coverage"] == coverage
    assert checks.matches_test_scope(scope, full=True) == (coverage == "full")


@pytest.mark.parametrize(
    "required,alias,same",
    [
        ("mvn test", "mvn clean test", True),
        ("go test ./...", "go test -race -count=1 ./...", True),
        ("dotnet test", "dotnet test -c Release --no-restore", True),
        ("dotnet test", "dotnet test --no-build", False),
        ("./gradlew test", "./gradlew :app:test", False),
        ("mvn test", "mvn -pl api test", False),
    ],
)
def test_suite_key_and_directional_requirements(required, alias, same):
    from polyglot_ai.core.review import verification_adapters as adapters

    assert adapters.requirement(required)
    assert (adapters.requirement(required) == adapters.requirement(alias)) == same
    assert checks.matches_test_scope(checks.test_scope(alias), command=required) == same
    if same:
        assert not checks.matches_test_scope(checks.test_scope(required), command=alias)


_MAVEN_CLASS = (
    "[INFO] Tests run: 3, Failures: 0, Errors: 0, Skipped: 0, Time elapsed: 0.05 s -- in a.AppTest"
)
_MAVEN_TOTAL = "[INFO] Tests run: 3, Failures: 0, Errors: 0, Skipped: 0"


@pytest.mark.parametrize(
    "output,result,count",
    [
        # One class line and the module's totals line describe the same three tests.
        (_MAVEN_CLASS + "\n[INFO] Results:\n" + _MAVEN_TOTAL, "passed", 3),
        # Two modules: their totals add up.
        (
            "\n".join(
                [
                    _MAVEN_CLASS,
                    _MAVEN_TOTAL,
                    _MAVEN_CLASS.replace("3,", "4,"),
                    _MAVEN_TOTAL.replace("3,", "4,"),
                ]
            ),
            "passed",
            7,
        ),
        # Output cut before the totals still counts its classes once.
        (_MAVEN_CLASS + "\n" + _MAVEN_CLASS.replace("3,", "2,"), "passed", 5),
        (
            "Tests run: 2, Failures: 0, Errors: 0, Skipped: 1, Time elapsed: 0.1 sec - in X\n"
            "Results :\nTests run: 2, Failures: 0, Errors: 0, Skipped: 1",
            "passed",
            1,
        ),
        # A failed class is a failure even beside a clean totals line.
        (
            _MAVEN_CLASS.replace("Failures: 0", "Failures: 1").replace(
                "-- in", "<<< FAILURE! -- in"
            )
            + "\n"
            + _MAVEN_TOTAL,
            "failed",
            0,
        ),
        ("[WARNING] Tests run: 2, Failures: 0, Errors: 0, Skipped: 2", "skipped", 0),
        ("[INFO] Tests run: 0, Failures: 0, Errors: 0, Skipped: 0", "empty", 0),
    ],
)
def test_maven_counts_classes_or_totals_never_both(output, result, count):
    row = _result("mvn test", ToolContent(output))
    assert row["test_result"] == result
    assert row["passed"] == (result == "passed")
    assert loop_verification.test_count(row) == count


@pytest.mark.parametrize(
    "summary,result,count",
    [
        ("total: 5, failed: 0, succeeded: 5, skipped: 0, duration: 1.0s", "passed", 5),
        ("total: 5, failed: 0, succeeded: 3, skipped: 2, duration: 1.0s", "passed", 3),
        ("total: 5, failed: 1, succeeded: 4, skipped: 0, duration: 1.0s", "failed", 0),
        ("total: 2, failed: 0, succeeded: 0, skipped: 2, duration: 1.0s", "skipped", 0),
        ("total: 0, failed: 0, succeeded: 0, skipped: 0, duration: 0.1s", "empty", 0),
        # Counts that don't add up are never a pass.
        ("total: 9, failed: 0, succeeded: 5, skipped: 0, duration: 1.0s", "failed", 0),
    ],
)
def test_dotnet_terminal_logger_summary_is_read(summary, result, count):
    row = _result("dotnet test", ToolContent(f"Test summary: {summary}\nBuild succeeded in 2.3s"))
    assert row["test_result"] == result
    assert row["passed"] == (result == "passed")
    assert loop_verification.test_count(row) == count


@pytest.mark.parametrize(
    "required,wrong",
    [
        ("mvn -pl api,web -am test", "mvn -pl api test"),
        ("mvn test -pl api,web", "mvn test -pl web"),
        ("./mvnw test --projects App,Shared", "./mvnw test --projects app,shared"),
        ("./mvnw test -Dtest=AppTest,UserTest", "./mvnw test -Dtest=AppTest"),
        ("./gradlew :App:test", "./gradlew :app:test"),
        ("./gradlew :app:test", "pytest"),
    ],
)
async def test_named_java_selection_in_prose_and_recovery(required, wrong):
    for command, matches in [(required, True), (wrong, False)]:
        step_title = "Run " + required
        plan = _draft(required)
        step = plan.steps[0]
        step.verification = None
        step.title = step_title
        await _executor(
            FakeProvider([_shell_turn(command), _text_turn("STATUS: completed")]),
            CheckRegistry([ToolContent("BUILD SUCCESS")]),
        ).execute(plan)
        assert plan.status == (PlanStatus.COMPLETED if matches else PlanStatus.PAUSED)
        scope = checks.test_scope("docker compose exec app " + command)
        assert plan_verification.matches_retry(step_title, [scope], []) is matches


@pytest.mark.parametrize("separator", [", and run ", ", ", " and "])
async def test_maven_module_commas_do_not_consume_another_runner(separator):
    cmd = "mvn test -pl api,web"
    for both in (True, False):
        plan = _draft(cmd)
        plan.steps[0].title = "Run " + cmd + separator + "npm test"
        turns = [_shell_turn(cmd)]
        if both:
            turns.append(_shell_turn("npm test"))
        turns.append(_text_turn("STATUS: completed"))
        await _executor(
            FakeProvider(turns),
            CheckRegistry([ToolContent("BUILD SUCCESS"), ToolContent("3 passed")]),
        ).execute(plan)
        assert plan.status == (PlanStatus.COMPLETED if both else PlanStatus.PAUSED)


@pytest.mark.parametrize(
    "required,other",
    [
        ("go test -race ./...", "go test ./..."),
        ("go test -cover ./...", "go test -race ./..."),
        ("go test -count=2 ./...", "go test -count=1 ./..."),
        ("go test -count=2 ./...", "go test -count=2 -count=1 ./..."),
        ("dotnet test -c Release", "dotnet test -c Release --configuration Debug"),
        ("dotnet test -c Release", "dotnet test -c Debug"),
        ("dotnet test -c Release", "dotnet test"),
        ("dotnet test --no-restore", "dotnet test"),
    ],
)
async def test_requirement_remains_binding_without_runner_in_title(required, other):
    plan = _draft(required)
    plan.steps[0].title = "Verify the implementation"
    await _executor(
        FakeProvider([_shell_turn(other), _text_turn("STATUS: completed")]),
        CheckRegistry([ToolContent("passed")]),
    ).execute(plan)
    assert plan.status == PlanStatus.PAUSED
    assert "Required verification" in plan.steps[0].result
    required_scope = checks.test_scope(required)
    assert "Release" not in json.dumps(required_scope)
    legacy = dict(required_scope)
    del legacy["execution"]
    assert not checks.equivalent_test(legacy, required_scope)


@pytest.mark.parametrize(
    "command,output,code,expected",
    [
        (
            "mvn test -DskipTests",
            "[INFO] Tests are skipped.\n[INFO] BUILD SUCCESS",
            0,
            "incomplete",
        ),
        ("env CI=1 ./mvnw -Dmaven.test.skip=true test", "BUILD SUCCESS", 0, "incomplete"),
        ("gradle test --dry-run", ":test SKIPPED\nBUILD SUCCESSFUL", 0, "incomplete"),
        ("./gradlew test -x test", "BUILD SUCCESSFUL", 0, "incomplete"),
        ("go test -count=0 ./...", "ok example.org/app 0.01s", 0, "incomplete"),
        (
            "docker compose exec app go test -count 0 ./...",
            "ok example.org/app (cached)",
            0,
            "incomplete",
        ),
        ("python -m pytest --collect-only", "3 tests collected", 0, "incomplete"),
        ("gradle test --dry-run", "BUILD FAILED", 1, "failed"),
        ("python scripts/setup.py", "", 0, "passed"),
        ("python3 setup.py --init", "initialized", 0, "passed"),
        ("git submodule update --init", "", 0, "passed"),
        ("git submodule update --init", "no git metadata", 1, "failed"),
        ("npm run build -- --version", "built", 0, "passed"),
        ("env CI=1 npm run build -- --version", "built", 0, "passed"),
        ("npm run build -- --version", "build failed", 1, "failed"),
        ("npm run build --version", "1.0", 0, "incomplete"),
        ("npm run build -- --dry-run", "", 0, "incomplete"),
        ("npm run build -- --help", "", 0, "incomplete"),
        ("npm test -- --version", "1.0", 0, "incomplete"),
        ("npm test -- --listTests", "names", 0, "incomplete"),
        ("tflint --init", "initialized", 0, "incomplete"),
        ("npm test --if-present", "", 0, "incomplete"),
        ("npm test --if-present=0", "", 0, "incomplete"),
        ("npm run build --if-present=null", "", 0, "incomplete"),
        ("npm test --if-present=undefined", "Tests: 3 passed, 3 total", 0, "passed"),
        ("npm test --if-present=false", "", 1, "failed"),
        ("npm run build --if-present", "", 0, "incomplete"),
        ("npm run check --if-present", "3 passed", 0, "incomplete"),
        ("npm run lint --if-present", "> lint\n> eslint .", 0, "passed"),
        ("npm run lint --if-present", "> lint\n> eslint .", 1, "failed"),
        ("npm run lint --if-present", "> prelint\n> echo ok", 0, "incomplete"),
        ("npm run build --if-present", "> app@0.1.0 build\n> vite build", 0, "passed"),
        ("npm test -v", "10.9.8", 0, "incomplete"),
        ("npm test --versions", "{}", 0, "incomplete"),
        ("npx vitest list", "spec.test.ts", 0, "incomplete"),
        ("pytest -v", "1 passed", 0, "passed"),
        ("npm --silent test --if-present", "", 0, "incomplete"),
        ("npm --prefix web test --if-present", "", 0, "incomplete"),
        ("npm --silent run test --if-present", "Tests: 1 passed, 1 total", 0, "passed"),
        ("npm run test --if-present", "Tests: 3 passed, 3 total", 0, "passed"),
        ("npm run --if-present test", "Tests: 1 failed, 1 total", 0, "failed"),
        ("env CI=1 npm --if-present test", "", 0, "incomplete"),
        ("docker compose exec app npm run test:e2e --if-present", "", 0, "incomplete"),
        ("npm test --if-present", "failure", 1, "failed"),
        ("go test -count=1 ./...", "ok example.org/app 0.01s", 0, "passed"),
    ],
)
async def test_clean_copy_execution_eligibility(
    monkeypatch, tmp_path, command, output, code, expected
):
    async def run(*args, **kwargs):
        return output, code

    monkeypatch.setattr(published, "_export", lambda *args: None)
    monkeypatch.setattr(published, "_program_problem", lambda *args: "")
    monkeypatch.setattr(Sandbox, "exec_command", run)
    assert await published.clean_check(tmp_path, "a" * 40, command, lambda: True) == expected


@pytest.mark.parametrize(
    "command",
    [
        "go test -count=0 ./...",
        "go test ./... -count 0",
        "go test -test.count=00 ./...",
        "docker compose exec backend go test -count=0 ./...",
    ],
)
async def test_go_zero_count_cannot_complete_generic_step(command):
    with pytest.raises(InvalidVerification):
        _draft(command)
    assert checks.test_scope(command) is None
    plan = _draft("go test ./...")
    plan.steps[0].title = "Run the tests"
    plan.steps[0].verification = None
    await _executor(
        FakeProvider([_shell_turn(command), _text_turn("STATUS: completed")]),
        CheckRegistry([ToolContent("ok example.org/pkg 0.01s")]),
    ).execute(plan)
    assert plan.status == PlanStatus.PAUSED


def test_execution_requirements_are_hashed_and_validated():
    row = _result("dotnet test -c Release", ToolContent("OK"))
    scope = row["test_scope"]
    assert "Release" not in json.dumps(scope)
    scope["execution"] = ["Release"]
    state = LoopState(task="test", config=LoopConfig(), checks=[row])
    with pytest.raises(ValueError, match="damaged field: checks"):
        LoopState.from_json(state.to_json())


@pytest.mark.parametrize(
    "required,actual",
    [
        ("mvn test", "mvn clean test"),
        ("go test ./...", "go test -race -count=1 ./..."),
        ("dotnet test", "dotnet test -c Release"),
    ],
)
async def test_stronger_execution_still_covers_plain_generated_requirement(required, actual):
    plan = _draft(required)
    await _executor(
        FakeProvider([_shell_turn(actual), _text_turn("STATUS: completed")]),
        CheckRegistry([ToolContent("OK")]),
    ).execute(plan)
    assert plan.status == PlanStatus.COMPLETED


async def _prose_plan(title, commands, *, retry=None, output="3 passed"):
    plan = _draft("npm test")
    step = plan.steps[0]
    step.title = title
    step.verification = None
    turns = [_shell_turn(command) for command in commands]
    if retry:
        turns[0][0].delta_content = f"I can't run {retry} locally, so I'll use the container."
    registry = CheckRegistry([ToolContent(output) for _ in commands])
    await _executor(FakeProvider([*turns, _text_turn("STATUS: completed")]), registry).execute(plan)
    return plan.status, bool(registry.executed)


@pytest.mark.parametrize(
    "cmd",
    [
        "npm test --if-present",
        "npm run test --if-present",
        "npm --if-present test",
        "npm run --if-present test",
        "npm --silent test --if-present",
        "npm run --silent --if-present test",
        "npm run-script test --if-present=true",
        "npm t --if-present",
        "env CI=1 npm run test:e2e --if-present",
        "docker compose exec app npm test --if-present",
    ],
)
@pytest.mark.parametrize(
    "output,expected",
    [
        ("", "incomplete"),
        ("npm notice up to date", "incomplete"),
        ("Tests: 1 failed, 1 total", "failed"),
        ("Tests: 3 passed, 3 total", "passed"),
    ],
)
async def test_optional_npm_scripts_require_evidence_in_plans_and_saved_reviews(
    cmd, output, expected
):
    result = _result(cmd, ToolContent(output))
    [saved] = LoopState.from_json(
        LoopState(task="tests", config=LoopConfig(), checks=[result]).to_json()
    ).checks
    assert saved["test_result"] == expected
    assert saved["passed"] == (expected == "passed")
    status, _ = await _prose_plan("Run tests", [cmd], output=output)
    assert status == (PlanStatus.COMPLETED if expected == "passed" else PlanStatus.PAUSED)


def test_only_npm_owned_optional_flag_requires_summary():
    for command in ("npm test", "npm test --if-present=false", "npm test -- --if-present"):
        assert not checks.requires_summary(command)
        assert _result(command, ToolContent(""))["passed"]
    output = _bounded_output(("x\n" * 3500 + "Tests: 1 passed, 1 total\n" + "y\n" * 3500).encode())
    assert "1 passed" not in output
    assert _result("npm test --if-present", output)["passed"]


@pytest.mark.parametrize(
    "separator", [" then run ", ", then ", " and then run ", ", and then execute ", " and ", ", "]
)
@pytest.mark.parametrize("commands", [("mvn test",), ("npm t",), ("mvn test", "npm t")])
async def test_all_instructions_keep_both_runners(separator, commands):
    title = "Run mvn test" + separator + "npm run-script test"
    status, _ = await _prose_plan(title, commands)
    assert status == (PlanStatus.COMPLETED if len(commands) == 2 else PlanStatus.PAUSED)


@pytest.mark.parametrize(
    "title,cmd,allowed",
    [
        ("Run mvn test, then summarize", "mvn test", True),
        ("Run pytest and then report results", "pytest", True),
        ("Run mvn test -pl api,web, then summarize", "mvn test -pl api,web", True),
        ("Run mvn test -pl api,web, then summarize", "mvn test -pl api", False),
        ("Run pytest then mysteryrunner", "pytest", False),
        ("Run tests then run npm t", "pytest", False),
        ("Run npm t", "pytest", False),
        ("Run npm --silent test", "pytest", False),
        ("Run npm --silent test", "npm t", True),
        ("Run npm run-script test", "pytest", False),
        ("Run npm run test:e2e", "npm run test:e2e", True),
        ("Run npm run test:e2e", "npm run-script test:e2e", True),
        ("Run npm run test:e2e", "npm test", False),
        ("Run npm run test:Unit", "npm run test:unit", False),
        ("Run npm run test:unit", "npm run test:unit", True),
        ("Run the full suite with npm t", "npm run test:e2e", False),
    ],
)
async def test_package_scripts_and_followup_actions(title, cmd, allowed):
    status, _ = await _prose_plan(title, [cmd])
    assert status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)


@pytest.mark.parametrize(
    "requested,actual,allowed",
    [
        ("npm t", "npm test", True),
        ("npm run-script test", "npm run test", True),
        ("npm t", "pytest", False),
        ("npm run test:e2e", "npm run test:e2e", True),
        ("npm run test:e2e", "npm test", False),
        ("npm run test:e2e", "npm run test:smoke", False),
        ("mvn test then run npm t", "npm test", True),
        ("mvn test then run npm t", "pytest", False),
    ],
)
async def test_package_aliases_and_lists_during_retry(requested, actual, allowed):
    commands = ["docker compose exec frontend " + actual]
    if "then" in requested:
        commands.append("mvn test")
    status, executed = await _prose_plan("Run " + requested, commands, retry=requested)
    assert executed == allowed
    assert status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)


@pytest.mark.parametrize(
    "selector", ["auth and jest", "auth then run npm t", "auth, then run npm t"]
)
async def test_quoted_selector_survives_following_instruction(selector):
    first = f'pytest -k "{selector}"'
    for actual in [first, "pytest -k auth"]:
        status, _ = await _prose_plan(f"Run {first} then run npm test", [actual, "npm test"])
        assert status == (PlanStatus.COMPLETED if actual == first else PlanStatus.PAUSED)


def test_named_scripts_keep_approval_and_target_boundaries():
    from polyglot_ai.core.ai.tools.agent_policy import is_agent_approved

    for cmd in ("npm run test:e2e", "npm run test:unit", "npm run-script test:e2e"):
        assert checks.is_check(cmd)
        assert not is_agent_approved("shell_exec", {"command": cmd})
        assert checks.test_scope(cmd)["coverage"] == "targeted"
    for cmd in (
        "npm run t",
        "npm run deploy",
        "npm --loglevel test run deploy",
        "npm test --script-shell=./sh",
    ):
        assert not checks.is_check(cmd)


@pytest.mark.parametrize(
    "command,script",
    [
        ("npm run build --if-present", "build"),
        ("npm run lint --if-present", "lint"),
        ("npm run check --if-present", "check"),
        ("npm --if-present run typecheck", "typecheck"),
        ("env CI=1 npm run-script --if-present type-check", "type-check"),
        ("docker compose exec web npm run build --if-present=true", "build"),
    ],
)
@pytest.mark.parametrize(
    "output,passed",
    [
        ("", False),
        ("npm notice update available", False),
        ("Tests: 4 passed, 4 total", False),
        ("> demo@1.0.0 pre{script}\n> node prepare.js", False),
        ("> {script}\n> node verify.js", True),
        ("> @org/app@1.2.3 {script}\r\n> node verify.js\r\n", True),
    ],
)
async def test_optional_script_execution_evidence(command, script, output, passed):
    result = ToolContent(output.format(script=script))
    row = _result(command, result)
    assert row["passed"] is passed
    assert "test_result" not in row
    assert row.get("summary_missing", False) is not passed
    state = LoopState.from_json(
        LoopState(task="check", config=LoopConfig(), checks=[row]).to_json()
    )
    assert state.checks[0]["passed"] is passed
    if not passed:
        assert "optional script launch unconfirmed" in checks_text(state)
    plan = _draft(command)
    plan.steps[0].title = "Verify project"
    await _executor(
        FakeProvider([_shell_turn(command), _text_turn("STATUS: completed")]),
        CheckRegistry([result]),
    ).execute(plan)
    assert plan.status == (PlanStatus.COMPLETED if passed else PlanStatus.PAUSED)


def test_optional_script_proof_survives_clipping_without_weakening_tests():
    out = _bounded_output(("x\n" * 3500 + "> build\n> node build.js\n" + "y\n" * 3500).encode())
    assert "build" not in out
    assert _result("npm run build --if-present", out)["passed"]
    assert not _result("npm run lint --if-present", out)["passed"]
    banner = "> test\n> node test.js"
    assert not _result("npm test --if-present", ToolContent(banner))["passed"]
    assert not _result("npm run build --if-present", ToolFailure("> build\n> build", 1))["passed"]
    for command in (
        "npm run lint",
        "npm run build --if-present=false",
        "npm run build -- --if-present",
    ):
        assert _result(command, ToolContent(""))["passed"]


@pytest.mark.parametrize(
    "command",
    [
        "npm test -v",
        "npm test --versions",
        "npm run test -v",
        "npm t -v",
        "npm run test:e2e --versions",
        "env CI=1 npm test -v",
        "docker compose exec app npm test -v",
        "vitest list",
        "npx vitest list --json",
        "npx jest -v",
        "vitest -v",
    ],
)
async def test_version_or_discovery_never_verifies_a_plan(command):
    assert checks.non_execution(command)
    assert not checks.is_check(command)
    assert not checks.test_scope(command)
    with pytest.raises(InvalidVerification):
        _draft(command)
    status, _ = await _prose_plan("Run tests", [command], output="10.9.8")
    assert status == PlanStatus.PAUSED


@pytest.mark.parametrize(
    "command",
    [
        "pytest -v",
        "python -m pytest -v",
        "go test -v ./...",
        "npm test -- -v",
        "npm run build -- --versions",
        "vitest run list",
        "dotnet test -v normal",
    ],
)
def test_version_guards_respect_the_runner_and_forwarding(command):
    assert not checks.non_execution(command)
    assert checks.is_check(command)


@pytest.mark.parametrize("container", [True, False])
@pytest.mark.parametrize(
    "title",
    [
        "Run tests in backend then run npm test in frontend",
        "Run backend tests and then run npm test in frontend",
        "Run tests for backend, then run npm test in frontend",
    ],
)
@pytest.mark.parametrize(
    "locations,allowed",
    [
        (("backend", "frontend"), True),
        (("frontend", "backend"), False),
        (("backend", "backend"), False),
        (("frontend", "frontend"), False),
    ],
)
async def test_generic_check_and_named_runner_have_separate_locations(
    title, locations, allowed, container
):
    plan = _draft("npm test")
    step = plan.steps[0]
    step.title = title
    step.verification = None
    turns = [
        _shell_turn(f"docker compose exec {directory} {command}")
        if container
        else _shell_turn(command, directory)
        for directory, command in zip(locations, ("pytest", "npm test"), strict=True)
    ]
    await _executor(
        FakeProvider([*turns, _text_turn("STATUS: completed")]),
        CheckRegistry([ToolContent("3 passed")] * 2),
    ).execute(plan)
    assert plan.status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)


@pytest.mark.parametrize(
    "reported,actual,allowed",
    [
        ("npm test", "npm test", True),
        ("npm t", "npm run test", True),
        ("mvn test", "mvn test", True),
        ("npm test", "mvn test", False),
        ("mvn test", "npm test", False),
        ("pytest", "npm test", False),
        ("npm test", "pytest", False),
    ],
)
@pytest.mark.parametrize("finish", [True, False])
async def test_named_single_retry_in_multi_runner_step(reported, actual, allowed, finish):
    plan = _draft("npm test")
    step = plan.steps[0]
    step.title = "Run mvn test then run npm t"
    step.verification = None
    first = _shell_turn("docker compose exec app " + actual)
    first[
        0
    ].delta_content = (
        f"I can't run mvn test then run npm t locally, so I'll run {reported} in the container."
    )
    turns = [first]
    if finish:
        turns.append(_shell_turn("npm test" if actual == "mvn test" else "mvn test"))
    registry = CheckRegistry([ToolContent("3 passed")] * len(turns))
    await _executor(FakeProvider([*turns, _text_turn("STATUS: completed")]), registry).execute(plan)
    assert bool(registry.executed) is allowed
    assert plan.status == (PlanStatus.COMPLETED if allowed and finish else PlanStatus.PAUSED)


@pytest.mark.parametrize("launcher", ["npm test", "npm t", "npm run test", "npm run-script test"])
@pytest.mark.parametrize(
    "args,allowed",
    [
        ("-- auth", True),
        ("-- Auth", False),
        ("-- billing", False),
        ("", False),
        ("-- auth --watch", False),
        ("auth", False),
    ],
)
async def test_filtered_npm_launchers_preserve_arguments(launcher, args, allowed):
    requested = "npm test -- auth"
    actual = f"{launcher} {args}".strip()
    status, _ = await _prose_plan("Run " + requested, [actual])
    assert status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)
    status, dispatched = await _prose_plan(
        "Run " + requested, ["docker compose exec web " + actual], retry=requested
    )
    assert dispatched is allowed
    assert status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)
    assert not checks.test_scope(requested)["full"]


@pytest.mark.parametrize("explicit,failed", [(False, False), (True, False), (False, True)])
async def test_filtered_npm_alias_preserves_exact_commands_and_failed_attempts(explicit, failed):
    cmd = 'npm test -- --grep "auth and billing"'
    alias = 'npm run-script test -- --grep "auth and billing"'
    plan = _draft(cmd, "Run " + cmd if explicit else "")
    step = plan.steps[0]
    step.title = "Run " + cmd
    turns = [_shell_turn(cmd)] if failed else []
    results = [ToolFailure("failed", 1)] if failed else []
    await _executor(
        FakeProvider([*turns, _shell_turn(alias), _text_turn("STATUS: completed")]),
        CheckRegistry([*results, ToolContent("3 passed")]),
    ).execute(plan)
    assert plan.status == (PlanStatus.PAUSED if explicit or failed else PlanStatus.COMPLETED)


# npm settings, help modes, quoted arguments, recovery and named retries.
def _observe(step, command, output, *, root=None, workdir=None, call_id="c"):
    arguments = {"command": command, **({"workdir": workdir} if workdir else {})}
    call = ToolCall(call_id, "shell_exec", json.dumps(arguments))
    return plan_verification.observe(step, call, output, root, None)


def _prose_step(title):
    step = _draft("npm test").steps[0]
    step.title, step.verification = title, None
    return step


_LAUNCHED = "\n> demo@1.0.0 build\n> echo built\n\nbuilt\n"


@pytest.mark.parametrize(
    "source", ["project", "parent", "user", "global", "variable", "prefix", "env"]
)
@pytest.mark.parametrize("command", ["npm test", "npm run build", "npm run lint"])
def test_npm_settings_that_make_scripts_optional_need_proof(tmp_path, monkeypatch, source, command):
    """``if-present`` outside the command line also lets a missing script exit zero."""
    root = tmp_path / "project"
    (root / "web").mkdir(parents=True)
    (root / "package.json").write_text("{}")
    workdir = None
    ran = command
    if source == "project":
        (root / ".npmrc").write_text("; settings\nif-present = true\n")
    elif source == "parent":
        (root / ".npmrc").write_text('"if-present"="true"\n')
        workdir = "web"
    elif source == "user":
        (tmp_path / "no-user-npmrc").write_text("if-present=true\n")
    elif source == "global":
        (tmp_path / "no-global-npmrc").write_text("if-present\n")
    elif source == "variable":
        monkeypatch.setenv("NPM_CONFIG_IF_PRESENT", "true")
    elif source == "prefix":
        ran = "npm_config_if_present=true " + command
    else:
        ran = "env npm_config_if-present=1 " + command
    assert checks.requires_summary(ran, str(root), workdir)
    assert not checks.requires_summary(command + " --if-present=false", str(root), workdir)
    if source in ("prefix", "env"):
        return
    step = _prose_step("Add feature")
    quiet = _observe(step, command, ToolContent(""), root=str(root), workdir=workdir)
    assert not quiet["passed"] and quiet["summary_missing"] and quiet["exit"] == 0
    assert plan_verification.outstanding(step)
    proof = (
        "Tests: 3 passed, 3 total"
        if command == "npm test"
        else _LAUNCHED.replace("build", command.split()[-1])
    )
    shown = _observe(step, command, ToolContent(proof), root=str(root), workdir=workdir)
    assert shown["passed"]
    assert not plan_verification.outstanding(step)


@pytest.mark.parametrize(
    "text",
    ["", "if-present=false\n", "#if-present=true\n", "other-if-present=true\n", "if-present=0\n"],
)
def test_npm_settings_that_leave_scripts_required_change_nothing(tmp_path, text):
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / ".npmrc").write_text(text)
    for command in ("npm test", "npm run build", "npm_config_if_present=false npm test"):
        assert not checks.requires_summary(command, str(tmp_path))
    step = _prose_step("Add feature")
    assert _observe(step, "npm run build", ToolContent(""), root=str(tmp_path))["passed"]
    # Only a package script can be skipped this way.
    (tmp_path / ".npmrc").write_text("if-present=true\n")
    assert not checks.requires_summary("npm ci", str(tmp_path))
    assert not checks.requires_summary("pytest", str(tmp_path))


def test_a_full_suite_requirement_is_not_met_by_a_skipped_npm_script(tmp_path):
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / ".npmrc").write_text("if-present=true\n")
    step = _prose_step("Run the full test suite")
    _observe(step, "npm test", ToolContent(""), root=str(tmp_path))
    assert plan_verification.outstanding(step)


@pytest.mark.parametrize(
    "command",
    [
        "npm test --usage",
        "npm test -?",
        "npm test -H",
        "npm run lint --usage",
        "npm run build --usage=true",
        "npm run-script test:unit -?",
        "docker compose exec web npm test --usage",
        "env CI=1 npm test --usage",
    ],
)
def test_npm_help_modes_are_never_checks(command):
    assert not checks.is_check(command)
    assert checks.non_execution(command)
    assert checks.test_scope(command) is None
    step = _prose_step("Run npm test")
    _observe(step, command, ToolContent("Test a package\n\nUsage:\nnpm test [-- <args>]\n"))
    assert plan_verification.outstanding(step)


@pytest.mark.parametrize(
    "command", ["npm test -- --usage", "npm run build -- -H", "npm run lint -- -?"]
)
def test_arguments_after_the_separator_belong_to_the_script(command):
    assert checks.is_check(command)
    assert not checks.non_execution(command)


_GREP = 'npm test -- --grep "sign in form"'
_JEST = "Tests: 3 passed, 3 total"


@pytest.mark.parametrize(
    "title,command,workdir,done",
    [
        (f"Run {_GREP} in frontend", _GREP, "frontend", True),
        (f"Run {_GREP} in frontend", _GREP, "form", False),
        (f"Run {_GREP} in frontend", _GREP, None, False),
        (f"Run {_GREP} in frontend", "npm test -- --grep sign", "frontend", False),
        ('Run npm test -- --grep "auth."', 'npm test -- --grep "auth."', None, True),
        ('Run npm test -- --grep "auth."', "npm test -- --grep auth", None, False),
        ("Run npm test -- --grep auth.", "npm test -- --grep auth", None, True),
        (
            'Run npm test -- --grep "for the admin" for the api',
            'npm test -- --grep "for the admin"',
            "api",
            True,
        ),
        (
            'Run npm test -- --grep "a, then b" in "my dir"',
            'npm test -- --grep "a, then b"',
            "my dir",
            True,
        ),
        (
            'Run npm test -- --grep "a, then b" in "my dir"',
            'npm test -- --grep "a, then b"',
            "dir",
            False,
        ),
        ("Run npm test in `frontend`", "npm test", "frontend", True),
        ("Run npm test in frontend.", "npm test", "frontend", True),
        ("Run npm test in frontend.", "npm test", None, False),
    ],
)
def test_quoted_arguments_are_never_read_as_prose(title, command, workdir, done):
    step = _prose_step(title)
    _observe(step, command, ToolContent(_JEST), workdir=workdir)
    assert (not plan_verification.outstanding(step)) is done


@pytest.mark.parametrize(
    "first,second,settled",
    [
        ("npm run build --if-present --silent", "npm run build --if-present", True),
        ("npm run build --if-present --silent", "npm run build", True),
        ("npm run build --if-present --silent", "npm run-script build --if-present", True),
        ("npm run build --if-present --silent", "npm run lint --if-present", False),
        ("npm run build --if-present --silent", "npm run build --if-present -- --prod", False),
        ("npm run build --if-present --silent", "pnpm run build", False),
    ],
)
def test_a_proven_run_of_the_same_script_settles_an_incomplete_attempt(first, second, settled):
    step = _prose_step("Add feature")
    quiet = _observe(step, first, ToolContent("built\n"), call_id="a")
    assert not quiet["passed"] and quiet["summary_missing"]
    name = second.split(" --")[0].split()[-1]
    again = _observe(step, second, ToolContent(_LAUNCHED.replace("build", name)), call_id="b")
    assert again["passed"]
    assert (not plan_verification.outstanding(step)) is settled
    if settled:
        saved = LoopState.from_json(
            LoopState(task="t", config=LoopConfig(), checks=step.checks).to_json()
        ).checks
        assert [c["script_id"] for c in saved] == [again["script_id"]]


def test_an_incomplete_attempt_elsewhere_or_a_real_failure_still_needs_its_rerun():
    step = _prose_step("Add feature")
    _observe(
        step, "npm run build --if-present --silent", ToolContent(""), workdir="web", call_id="a"
    )
    _observe(step, "npm run build --if-present", ToolContent(_LAUNCHED), call_id="b")
    assert "[web] npm run build" in plan_verification.outstanding(step)

    step = _prose_step("Add feature")
    failed = _observe(step, "npm run build --silent", ToolFailure("boom", exit_code=1), call_id="a")
    assert not failed["passed"] and not failed.get("summary_missing")
    _observe(step, "npm run build", ToolContent(_LAUNCHED), call_id="b")
    assert "npm run build --silent" in plan_verification.outstanding(step)


_MIXED = "I can't run tests in backend then run npm test in frontend. "
_SCRIPTS = "I can't run npm run test:unit in frontend then run npm run test:e2e in frontend. "


@pytest.mark.parametrize(
    "prose,command,workdir,continues",
    [
        (
            _MIXED + "I'll run the backend check in the container.",
            "docker compose exec backend pytest",
            None,
            True,
        ),
        (
            _MIXED + "I'll run pytest in the backend container.",
            "docker compose exec backend pytest",
            None,
            True,
        ),
        (_MIXED + "I'll run pytest in the backend container.", "pytest", "backend", False),
        (
            _MIXED + "I'll run pytest in the backend container.",
            "docker compose exec frontend npm test",
            None,
            False,
        ),
        (
            _MIXED + "I'll run pytest in the frontend container.",
            "docker compose exec backend pytest",
            None,
            False,
        ),
        (
            _MIXED + "I'll run pytest tests/billing in the backend container.",
            "docker compose exec backend pytest tests/auth",
            None,
            False,
        ),
        (_MIXED + "I'll run npm test in the frontend container.", "npm test", "frontend", False),
        (
            _MIXED + "I'll run npm test in the frontend container.",
            "docker compose exec backend pytest",
            None,
            False,
        ),
        (_MIXED + "I'll run jest in the frontend container.", "npm test", "frontend", False),
        (
            _SCRIPTS + "I'll run npm run test:unit in the container.",
            "docker compose exec frontend npm run test:unit",
            None,
            True,
        ),
        (
            _SCRIPTS + "I'll run npm run test:e2e in the container.",
            "docker compose exec frontend npm run test:unit",
            None,
            False,
        ),
        (
            _SCRIPTS + "I'll run npm run test:unit in backend.",
            "npm run test:unit",
            "frontend",
            False,
        ),
        (
            "I can't run pytest. I'll run pytest in the container.",
            "docker compose exec app pytest",
            None,
            True,
        ),
        (
            "I can't run pytest. I'll run pytest inside the container.",
            "docker compose exec app pytest",
            None,
            True,
        ),
        (
            "I can't run pytest. I'll run phpunit in the container.",
            "docker compose exec app pytest",
            None,
            False,
        ),
        (
            "I can't run the tests locally. I'll run pytest in the container.",
            "docker compose exec app pytest",
            None,
            True,
        ),
    ],
)
def test_a_named_retry_is_matched_against_the_tool_it_proposes(prose, command, workdir, continues):
    from polyglot_ai.core.ai.plan_executor import _step_outcome
    from polyglot_ai.core.ai.plan_models import PlanStepStatus

    arguments = {"command": command, **({"workdir": workdir} if workdir else {})}
    call = ToolCall("c", "shell_exec", json.dumps(arguments))
    retry = plan_verification.retry_commands([call], None)
    outcome = _step_outcome(prose, has_calls=True, test_retry=retry)
    assert (outcome == PlanStepStatus.COMPLETED) is continues


# Each value below was run through npm 10.9.8 with a missing test script:
# True where ``npm test`` exited zero without running anything.
_NPM_VALUES = [
    ("=true", True),
    ("=off", True),
    ("=no", True),
    ("=False", True),
    ("=FALSE", True),
    ("=1", True),
    ("=", True),
    ("", True),
    ("= true ", True),
    ("=false", False),
    ('="false"', False),
    ("=0", False),
    ("=00", False),
    ("=0.0", False),
    ("=null", False),
    ("=undefined", False),
]


@pytest.mark.parametrize("value,optional", _NPM_VALUES)
def test_npm_setting_values_are_read_as_npm_reads_them(tmp_path, monkeypatch, value, optional):
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / ".npmrc").write_text("if-present" + value + "\n")
    assert checks.requires_summary("npm test", str(tmp_path)) is optional
    assert checks.requires_summary("npm run build", str(tmp_path)) is optional
    (tmp_path / ".npmrc").unlink()
    word = value[1:].strip().strip('"')
    if word:
        # npm skips a variable set to nothing, so only real values are compared.
        assert checks.requires_summary(f"npm_config_if_present={word} npm test") is optional
        monkeypatch.setenv("npm_config_if_present", word)
        assert checks.requires_summary("npm test", str(tmp_path)) is optional
        # npm's CLI parses a switch separately from file and environment values.
        assert checks.requires_summary(f"npm test --if-present={word}") is (word != "false")


def test_npm_settings_follow_npms_order(tmp_path, monkeypatch):
    """Command line, variables, the package's file, the user's file, then the global one."""
    root = tmp_path / "project"
    (root / "web" / "src").mkdir(parents=True)
    (root / "package.json").write_text("{}")
    user, system = tmp_path / "no-user-npmrc", tmp_path / "no-global-npmrc"

    def optional(command="npm test", workdir=None):
        return checks.requires_summary(command, str(root), workdir)

    system.write_text("if-present=true\n")
    assert optional()
    user.write_text("if-present=false\n")
    assert not optional()
    user.write_text("if-present=true\n")
    (root / ".npmrc").write_text("if-present=false\n")
    assert not optional()
    monkeypatch.setenv("NPM_CONFIG_IF_PRESENT", "true")
    assert optional()
    assert not optional("npm_config_if_present=false npm test")
    assert optional("npm_config_if_present=false npm test --if-present")
    monkeypatch.setenv("NPM_CONFIG_IF_PRESENT", "")
    assert not optional()
    # The last line in a file wins, and keys under a section are not settings.
    (root / ".npmrc").write_text("if-present=false\nif-present=true\n")
    assert optional()
    (root / ".npmrc").write_text("[section]\nif-present=false\n")
    assert optional()  # falls through to the user's file
    # Only the nearest package's file is the project file.
    (root / ".npmrc").write_text("if-present=false\n")
    assert not optional(workdir="web/src")
    (root / "web" / "package.json").write_text("{}")
    assert optional(workdir="web/src")
    (root / "web" / ".npmrc").write_text("if-present=false\n")
    assert not optional(workdir="web")
    assert optional(workdir=None) is False


@pytest.mark.parametrize(
    "command",
    [
        "npm --prefix web test",
        "npm test --prefix web",
        "npm test --prefix=web",
        "npm -C web test",
        "npm run build --prefix web",
        "npm --prefix web run build",
        "npm --prefix web run-script lint",
    ],
)
def test_a_nested_package_is_judged_by_its_own_settings(tmp_path, command):
    (tmp_path / "web").mkdir()
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "web" / "package.json").write_text("{}")
    assert not checks.requires_summary(command, str(tmp_path))
    (tmp_path / "web" / ".npmrc").write_text("if-present=true\n")
    assert checks.requires_summary(command, str(tmp_path))
    assert not checks.requires_summary(command.replace("web", "api"), str(tmp_path))
    # Where the package lives is unknown without the project folder.
    assert checks.requires_summary(command)
    argv = checks._runner_argv(command)
    quiet = loop_verification.runner_results(ToolContent(""), tmp_path)
    assert quiet.for_command(argv, "", optional=True).result.value == "incomplete"
    name = "test" if "test" in command.split() else "build" if "build" in command else "lint"
    proof = "Tests: 3 passed, 3 total" if name == "test" else f"\n> web@1.0.0 {name}\n> echo ok\n"
    shown = loop_verification.runner_results(ToolContent(proof), tmp_path)
    # The launch header can only prove a build with known shell settings.
    assert shown.for_command(argv, "", config=checks.npm_config(command, tmp_path)).command_passed


@pytest.mark.parametrize(
    "command,optional",
    [
        ("npm --prefix web --prefix api test", True),
        ("npm test --prefix", True),
        ("npm --color always test", True),
        ("npm --loglevel silent test", False),
        ("npm -s test", False),
        ("npm --workspace web run build", True),
        ("npm --loglevel silent ci", False),
        ("npm install test", False),
        ("npm ci --prefix web", False),
    ],
)
def test_an_npm_script_whose_place_cannot_be_read_needs_proof(tmp_path, command, optional):
    (tmp_path / "package.json").write_text("{}")
    assert checks.requires_summary(command, str(tmp_path)) is optional


_FAILED = ToolFailure("Tests: 1 failed, 2 passed, 3 total", exit_code=1)


@pytest.mark.parametrize(
    "runs,settled",
    [
        (
            [
                ("npm test --if-present", _FAILED),
                ("npm test --if-present", ""),
                ("npm test", _JEST),
            ],
            False,
        ),
        ([("npm test --if-present", _FAILED), ("npm test", _JEST)], False),
        ([("npm test --if-present", ""), ("npm test", _JEST)], True),
        ([("npm test --if-present", ""), ("npm test --if-present", ""), ("npm test", _JEST)], True),
        (
            [
                ("npm test --if-present", _FAILED),
                ("npm test --if-present", ""),
                ("npm test --if-present", _JEST),
            ],
            True,
        ),
        (
            [
                ("npm test --if-present", _FAILED),
                ("npm test --if-present", _JEST),
                ("npm test --if-present", ""),
                ("npm test", _JEST),
            ],
            True,
        ),
        (
            [
                ("npm run build --if-present", ToolFailure("boom", exit_code=2)),
                ("npm run build --if-present", ""),
                ("npm run build", _LAUNCHED),
            ],
            False,
        ),
    ],
)
def test_an_incomplete_attempt_never_hides_the_failure_before_it(runs, settled):
    step = _prose_step("Add feature")
    for number, (command, output) in enumerate(runs):
        if type(output) is str:  # ToolFailure is itself a string
            output = ToolContent(output)
        _observe(step, command, output, call_id=f"c{number}")
    assert (not plan_verification.outstanding(step)) is settled
    saved = LoopState.from_json(
        LoopState(task="t", config=LoopConfig(), checks=step.checks).to_json()
    ).checks
    assert checks.combine_checks(saved) == saved


@pytest.mark.parametrize(
    "title,command,workdir,done",
    [
        (
            r'Run npm test -- --grep "user \"sign in form\" here"',
            r'npm test -- --grep "user \"sign in form\" here"',
            None,
            True,
        ),
        (
            r'Run npm test -- --grep "user \"sign in form\" here"',
            "npm test -- --grep user",
            None,
            False,
        ),
        (r"Run npm test -- --grep user\ name", 'npm test -- --grep "user name"', None, True),
        (r"Run npm test -- --grep user\ name", "npm test -- --grep user", None, False),
        (r"Run npm test -- --grep auth\.", "npm test -- --grep auth.", None, True),
        ('Run npm test in "front end".', "npm test", "front end", True),
        ('Run npm test in "front end".', "npm test", "front", False),
        ('Run npm test in "front end".', "npm test", None, False),
        (r"Run npm test in front\ end, then summarize", "npm test", "front end", True),
        ("Run npm test in 'front end', then summarize", "npm test", "front end", True),
        ('Run npm test -- --grep "abc', "npm test -- --grep", None, False),
        ('Run npm test -- --grep "abc', "npm test", None, False),
    ],
)
def test_escaped_arguments_and_quoted_folders_are_read_whole(title, command, workdir, done):
    step = _prose_step(title)
    _observe(step, command, ToolContent(_JEST), workdir=workdir)
    assert (not plan_verification.outstanding(step)) is done


_FRONT = "I can't run npm test in frontend. "
_MODULES = "I can't run mvn -pl api,web test. "
_CLASSES = "I can't run mvn test -Dtest=UserTest,AdminTest. "


@pytest.mark.parametrize(
    "prose,command,workdir,continues",
    [
        (
            _FRONT + "I'll run npm test in frontend.",
            "docker compose exec frontend npm test",
            None,
            True,
        ),
        (_FRONT + "I'll run npm test.", "docker compose exec frontend npm test", None, True),
        (_FRONT + "I'll run npm test.", "npm test", "frontend", True),
        (_FRONT + "I'll run npm test.", "docker compose exec backend npm test", None, False),
        (_FRONT + "I'll run npm test.", "npm test", None, False),
        (
            _FRONT + "I'll run npm test in backend.",
            "docker compose exec frontend npm test",
            None,
            False,
        ),
        (
            _FRONT + "I'll run npm run test:e2e.",
            "docker compose exec frontend npm test",
            None,
            False,
        ),
        (
            _MODULES + "I'll run mvn -pl api,web test in the container.",
            "docker compose exec app mvn -pl api,web test",
            None,
            True,
        ),
        (
            _MODULES + "I'll run mvn -pl api,web test in the container.",
            "docker compose exec app mvn -pl api test",
            None,
            False,
        ),
        (
            _MODULES + "I'll run mvn -pl api test in the container.",
            "docker compose exec app mvn -pl api,web test",
            None,
            False,
        ),
        (
            _CLASSES + "I'll run mvn test -Dtest=UserTest,AdminTest in the container.",
            "docker compose exec app mvn test -Dtest=UserTest,AdminTest",
            None,
            True,
        ),
        (
            _CLASSES + "I'll run mvn test -Dtest=UserTest in the container.",
            "docker compose exec app mvn test -Dtest=UserTest,AdminTest",
            None,
            False,
        ),
        (
            "I can't run pytest. I'll run pytest in the container, it's quicker.",
            "docker compose exec app pytest",
            None,
            True,
        ),
    ],
)
def test_a_retry_inherits_the_place_it_leaves_out(prose, command, workdir, continues):
    from polyglot_ai.core.ai.plan_executor import _step_outcome
    from polyglot_ai.core.ai.plan_models import PlanStepStatus

    arguments = {"command": command, **({"workdir": workdir} if workdir else {})}
    call = ToolCall("c", "shell_exec", json.dumps(arguments))
    retry = plan_verification.retry_commands([call], None)
    outcome = _step_outcome(prose, has_calls=True, test_retry=retry)
    assert (outcome == PlanStepStatus.COMPLETED) is continues


@pytest.mark.parametrize("value", ["0", "00", "0.0", "null", "undefined", "False", "off"])
@pytest.mark.parametrize("command", ["npm test", "npm run build"])
def test_optional_cli_value_needs_execution_proof(value, command):
    cmd = f"{command} --if-present={value}"
    step = _prose_step("Run tests" if command == "npm test" else "Check build")
    quiet = _observe(step, cmd, ToolContent(""))
    assert quiet["summary_missing"] and not quiet["passed"]
    assert plan_verification.outstanding(step)
    _observe(step, cmd, ToolContent(_JEST if command == "npm test" else _LAUNCHED), call_id="b")
    assert not plan_verification.outstanding(step)


@pytest.mark.parametrize(
    "flags,optional",
    [
        ("--if-present false", False),
        ("--no-if-present", False),
        ("--no-if-present=false", True),
        ("--if-present=0 --if-present=false", False),
        ("--if-present=false --if-present=0", True),
        ("--if-present=false -- --if-present", False),
        ("--if-present 0", True),
    ],
)
def test_cli_optional_switch_order_and_boundary(tmp_path, flags, optional):
    (tmp_path / ".npmrc").write_text("if-present=true\n")
    assert checks.requires_summary(f"npm test {flags}", tmp_path) is optional


@pytest.mark.parametrize(
    "patterns,member",
    [
        (["packages/web"], True),
        (["./packages/web/"], True),
        (["packages/*"], True),
        ({"packages": ["packages/*"]}, True),
        (["**/web"], True),
        (["packages/**"], True),
        (["packages/w?b"], True),
        (["packages/*", "!packages/web"], False),
        (["web"], False),
        (["*"], False),
        (["packages/api"], False),
        ([], False),
    ],
)
@pytest.mark.parametrize("root_optional", [True, False])
def test_workspace_members_use_root_settings_but_explicit_prefix_selects_package(
    tmp_path, patterns, member, root_optional
):
    web = tmp_path / "packages" / "web"
    (web / "src").mkdir(parents=True)
    (web / "package.json").write_text('{"name":"web"}')
    (tmp_path / "package.json").write_text(json.dumps({"workspaces": patterns}))
    (tmp_path / ".npmrc").write_text(f"if-present={str(root_optional).lower()}\n")
    (web / ".npmrc").write_text(f"if-present={str(not root_optional).lower()}\n")
    optional = root_optional if member else not root_optional
    for directory in ("packages/web", "packages/web/src"):
        assert checks.requires_summary("npm test", tmp_path, directory) is optional
        step = _prose_step("Run tests")
        observed = _observe(step, "npm test", ToolContent(""), root=tmp_path, workdir=directory)
        assert observed["passed"] is not optional
        assert bool(plan_verification.outstanding(step)) is optional
    for command in ("npm --prefix packages/web test", "npm test -C packages/web"):
        assert checks.requires_summary(command, tmp_path) is not root_optional


def test_workspace_settings_without_member_npmrc_and_uncertain_manifests(tmp_path):
    web = tmp_path / "web"
    web.mkdir()
    (web / "package.json").write_text('{"name":"web"}')
    manifest = tmp_path / "package.json"
    manifest.write_text('{"workspaces":["web"]}')
    (tmp_path / ".npmrc").write_text("if-present=true\n")
    assert checks.requires_summary("npm run build", tmp_path, "web")
    assert not checks.requires_summary("npm run build --if-present=false", tmp_path, "web")
    assert not checks.requires_summary("npm --prefix web test", tmp_path)
    (tmp_path / ".npmrc").unlink()
    # A plain brace list is spelled out. Ranges and nesting stay unreadable.
    manifest.write_text('{"workspaces":["{web,api}"]}')
    assert not checks.requires_summary("npm test", tmp_path, "web")
    for bad in (
        '{"workspaces":["{1..3}"]}',
        '{"workspaces":["{web,{api}}"]}',
        '{"workspaces": "web"}',
        "{",
    ):
        manifest.write_text(bad)
        assert checks.requires_summary("npm test", tmp_path, "web")
    assert checks.requires_summary("npm --prefix ../outside test", tmp_path)


@pytest.mark.parametrize(
    "command",
    [
        "npm test -- npm_config_if_present=false",
        "npm run build -- NPM_CONFIG_IF_PRESENT=false",
        "npm test -- --grep npm_config_if_present=false",
        "env CI=1 npm test -- npm_config_if_present=false",
        "docker compose exec web npm test -- npm_config_if_present=false",
    ],
)
def test_script_arguments_cannot_set_environment(tmp_path, command):
    (tmp_path / ".npmrc").write_text("if-present=true\n")
    assert checks.requires_summary(command, tmp_path)
    row = _observe(_prose_step("Check project"), command, ToolContent(""), root=tmp_path)
    assert row["summary_missing"] and not row["passed"]
    (tmp_path / ".npmrc").write_text("if-present=false\n")
    assert not checks.requires_summary(command.replace("false", "true"), tmp_path)


@pytest.mark.parametrize(
    "command,optional",
    [
        ("env npm_config_if_present=false npm test", False),
        ("NPM_CONFIG_IF_PRESENT=false env CI=true npm test", False),
        ("env npm_config_if_present=false env npm_config_if_present=true npm test", True),
        ("env -i npm test", False),
        ("env -u npm_config_if_present npm test", False),
        ("env CI=1 npm test -- npm_config_if_present=false", True),
        ("env npm_config_if_present=false npm test -- npm_config_if_present=true", False),
        ("env npm_config_if_present=false npm test --if-present", True),
    ],
)
def test_only_launcher_assignments_can_override_inherited_setting(
    tmp_path, monkeypatch, command, optional
):
    monkeypatch.setenv("npm_config_if_present", "true")
    assert checks.requires_summary(command, tmp_path) is optional


@pytest.mark.parametrize("failed", [True, False])
@pytest.mark.parametrize("count", [32, 33, 65])
@pytest.mark.parametrize("command", ["npm test", "npm run build"])
def test_pending_failure_survives_report_clipping_and_resume(command, count, failed):
    plan = _draft("npm test")
    step = plan.steps[0]
    step.title, step.verification = "Verify project", None
    optional = command + " --if-present"
    if failed:
        _observe(step, optional, ToolFailure("failed", 1))
    for n in range(count):
        _observe(step, optional, ToolContent(""), call_id=str(n))
    [record] = step.checks
    assert len(record["attempts"]) <= 32
    assert record["pending_failure"] is failed
    state = LoopState.from_json(
        LoopState(task="test", config=LoopConfig(), checks=step.checks).to_json()
    )
    assert state.checks == step.checks
    step = Plan.from_dict(plan.to_dict()).steps[0]
    proof = ToolContent(_JEST if command == "npm test" else _LAUNCHED)
    _observe(step, command, proof, call_id="alias")
    assert bool(plan_verification.outstanding(step)) is failed
    _observe(step, optional, proof, call_id="exact")
    assert not plan_verification.outstanding(step)
    _observe(step, optional, ToolContent(""), call_id="quiet")
    _observe(step, command, proof, call_id="last")
    assert not plan_verification.outstanding(step)


def test_legacy_truncated_history_and_bad_failure_marker():
    old = _result("npm test --if-present", ToolContent(""))
    old["attempts"] = ["incomplete"] * 32
    alias = _result("npm test", ToolContent(_JEST))
    assert len(checks.combine_checks([old, alias])) == 2
    old["pending_failure"] = "false"
    with pytest.raises(ValueError, match="damaged field: checks"):
        LoopState.from_json(LoopState(task="test", config=LoopConfig(), checks=[old]).to_json())


@pytest.mark.parametrize(
    "request_text,reported,command,directory,allowed",
    [
        ("tests", "npm test", "npm test", "frontend", True),
        ("tests", "npm test in frontend", "npm t", "frontend", True),
        ("tests", "pytest", "pytest", "backend", True),
        ("tests", "npm test", "npm test", ".", True),
        ("tests", "npm test in backend", "npm test", "frontend", False),
        ("tests", "npm test", "pytest", "frontend", False),
        ("tests", "npm run test:unit", "npm run test:e2e", "frontend", False),
        ("npm test", "npm test", "npm test", "frontend", False),
        ("npm test in frontend", "npm test", "npm test", "backend", False),
        ("the full suite", "npm test", "npm test -- auth", "frontend", False),
    ],
)
async def test_generic_retry_inherits_actual_location_only_when_unspecified(
    request_text, reported, command, directory, allowed
):
    plan = _draft("npm test")
    step = plan.steps[0]
    step.title, step.verification = "Run " + request_text, None
    turn = _shell_turn(command, directory)
    turn[0].delta_content = f"I can't run {request_text} locally, so I'll run {reported}."
    registry = CheckRegistry([ToolContent("3 passed")])
    await _executor(FakeProvider([turn, _text_turn("STATUS: completed")]), registry).execute(plan)
    assert bool(registry.executed) is allowed
    assert plan.status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)


# Each row was compared with npm 10.9.8 on a package with no scripts: True
# where npm exited zero without running anything, so proof is required.
_NPM_FILE_MATRIX = [
    ("if-present=true\n", True),
    ("\ufeffif-present=true\n", True),
    ("if-present=true\r\n", True),
    ("if-present[]=true\n", True),
    ("if-present=true ; why\n", True),
    ("\tif-present=true # why\n", True),
    ("IF-PRESENT=true\n", False),
    ("if_present=true\n", False),
    ("ifPresent=true\n", False),
    ("if-present='false'\n", False),
    ("if-present=false # why\n", False),
]


@pytest.mark.parametrize("text,optional", _NPM_FILE_MATRIX)
def test_npm_settings_file_matrix(tmp_path, text, optional):
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / ".npmrc").write_text(text, encoding="utf-8", newline="")
    assert checks.requires_summary("npm test", str(tmp_path)) is optional


_NPM_COMMAND_MATRIX = [
    ("npm test", True),
    ("npm t", True),
    ("npm tst", True),
    ("npm run build", True),
    ("npm run-script build", True),
    ("npm rum build", True),
    ("npm urn build", True),
    ("npm start", True),
    ("npm stop", True),
    ("npm restart", True),
    ("npm --silent test", True),
    ("npm test --silent", True),
    ("npm test --no-if-present", False),
    ("npm test --if-present=false", False),
    ("npm --if-present=false test", False),
    ("npm_config_if_present=false npm test", False),
    ("npm test -- --no-if-present", True),
]


@pytest.mark.parametrize("command,optional", _NPM_COMMAND_MATRIX)
def test_npm_command_matrix_with_optional_scripts_configured(tmp_path, command, optional):
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / ".npmrc").write_text("if-present=true\n")
    assert checks.requires_summary(command, str(tmp_path)) is optional


@pytest.mark.parametrize("alias", ["rum", "urn"])
def test_npm_run_aliases_name_the_same_script(tmp_path, alias):
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / ".npmrc").write_text("if-present=true\n")
    step = _prose_step("Add feature")
    quiet = _observe(step, f"npm {alias} build", ToolContent(""), root=str(tmp_path), call_id="a")
    assert not quiet["passed"] and quiet["summary_missing"]
    again = _observe(step, "npm run build", ToolContent(_LAUNCHED), root=str(tmp_path), call_id="b")
    assert again["passed"] and again["script_id"] == quiet["script_id"]
    assert not plan_verification.outstanding(step)


# npm 10.9.8: each row here exits successfully on a package with no scripts.
# Exercise both evidence consumers, not just the setting lookup.
@pytest.mark.parametrize(
    "command,filename,text",
    [
        ("npm test --userconfig=custom.rc", "custom.rc", "if-present=true"),
        ("npm test --globalconfig custom.rc", "custom.rc", "if-present=true"),
        ("npm --userconfig custom.rc run lint", "custom.rc", "if-present=true"),
        ("npm run build --userc=custom.rc", "custom.rc", "if-present=true"),
        ("npm test --globalc=custom.rc", "custom.rc", "if-present=true"),
        ("npm test --if-pres", ".npmrc", ""),
        ("npm run build --if", ".npmrc", ""),
        ("npm test", ".npmrc", "usage=true"),
        ("npm run build", ".npmrc", "usage=true"),
        ("npm test --userconfig=custom.rc", "custom.rc", "usage=true"),
        ("npm test", ".npmrc", "if-present # optional"),
        ("npm test", ".npmrc", "if-present ; optional"),
        ("npm test", ".npmrc", 'if-present="false" # comment'),
        ("npm test", ".npmrc", "if-present[]=true\nif-present=false"),
        ("npm rum test", ".npmrc", "if-present[]=false\nif-present=0"),
    ],
)
async def test_npm_quiet_skip_is_incomplete_everywhere(
    tmp_path, monkeypatch, command, filename, text
):
    def export(_root, _sha, folder):
        (folder / "package.json").write_text("{}")
        (folder / filename).write_text(text + "\n")

    export(None, None, tmp_path)
    output = ToolContent("Test a package\n\nUsage:\nnpm test" if "usage=true" in text else "")
    step = _prose_step("Verify project")
    record = _observe(step, command, output, root=tmp_path)
    assert not record["passed"] and record["summary_missing"]
    assert plan_verification.outstanding(step)
    assert not LoopState.from_json(
        LoopState(task="check", config=LoopConfig(), checks=[record]).to_json()
    ).checks[0]["passed"]

    async def run(*args, **kwargs):
        return output, 0

    monkeypatch.setattr(published, "_export", export)
    monkeypatch.setattr(published, "_program_problem", lambda *_: "")
    monkeypatch.setattr(Sandbox, "exec_command", run)
    assert await published.clean_check(tmp_path, "a" * 40, command, lambda: True) == "incomplete"


@pytest.mark.parametrize("setting", ["userconfig", "globalconfig"])
def test_npm_explicit_config_relative_to_workdir(tmp_path, monkeypatch, setting):
    web = tmp_path / "web"
    web.mkdir()
    (web / "package.json").write_text("{}")
    (web / "custom file.rc").write_text("if-present=true\n")
    (tmp_path / "custom file.rc").write_text("if-present=false\n")
    flag = f'--{setting} "custom file.rc"'
    command = "npm test " + flag
    assert checks.requires_summary(command, tmp_path, "web")
    assert not checks.requires_summary(command, tmp_path)
    assert not checks.requires_summary("npm test -- " + flag, tmp_path, "web")
    assert not checks.requires_summary(command + " --if-present=false", tmp_path, "web")
    assert checks.requires_summary(
        f'env npm_config_{setting}="custom file.rc" npm test', tmp_path, "web"
    )
    assert checks.requires_summary(f"npm test --{setting}=../outside", tmp_path)
    (web / ".npmrc").write_text("if-present=false\n")
    assert not checks.requires_summary(command, tmp_path, "web")
    monkeypatch.setenv("npm_config_if_present", "true")
    assert checks.requires_summary(command, tmp_path, "web")


@pytest.mark.parametrize("mode", ["--no-workspaces", "--workspaces=false", "--workspaces false"])
@pytest.mark.parametrize("optional", [True, False])
def test_disabled_workspaces_use_member_settings(tmp_path, mode, optional):
    web = tmp_path / "web"
    (web / "sub").mkdir(parents=True)
    (web / "package.json").write_text('{"name":"web"}')
    (tmp_path / "package.json").write_text('{"workspaces":["web"]}')
    (web / ".npmrc").write_text(f"if-present={str(optional).lower()}\n")
    (tmp_path / ".npmrc").write_text(f"if-present={str(not optional).lower()}\n")
    for cmd in (f"npm test {mode}", f"npm {mode} test"):
        step = _prose_step("Run tests")
        record = _observe(step, cmd, ToolContent(""), root=tmp_path, workdir="web/sub")
        assert record["passed"] is not optional
        assert bool(plan_verification.outstanding(step)) is optional
    assert checks.requires_summary("npm test -- " + mode, tmp_path, "web") is not optional


@pytest.mark.parametrize("source", ["environment", "project", "user", "global", "list", "custom"])
def test_npm_workspace_selection_limits_coverage_and_survives_resume(tmp_path, monkeypatch, source):
    (tmp_path / "package.json").write_text('{"workspaces":["packages/*"]}')
    command = "npm test"
    if source == "environment":
        monkeypatch.setenv("NPM_CONFIG_WORKSPACE", "private-workspace")
    else:
        name = {"user": "no-user-npmrc", "global": "no-global-npmrc", "custom": "custom.rc"}.get(
            source, ".npmrc"
        )
        key = "workspace[]" if source == "list" else "workspace"
        (tmp_path / name).write_text(f"{key}=private-workspace\n")
        if source == "custom":
            command += " --userconfig=custom.rc"
    step = _prose_step("Run the full test suite")
    record = _observe(step, command, ToolContent(_JEST), root=tmp_path)
    assert record["passed"] and record["test_scope"]["coverage"] == "targeted"
    assert plan_verification.outstanding(step)
    step.title = "Run tests"
    assert not plan_verification.outstanding(step)
    saved = LoopState(task="test", config=LoopConfig(), checks=[record]).to_json()
    assert "private-workspace" not in saved
    assert LoopState.from_json(saved).checks == [record]
    call = ToolCall("x", "shell_exec", json.dumps({"command": command}))
    scopes = plan_verification.retry_commands([call], tmp_path)
    assert scopes and not plan_verification.matches_retry("run the full suite", scopes)


@pytest.mark.parametrize("command", ["npm test", "npm run build"])
@pytest.mark.parametrize("failed", [True, False])
def test_a_different_workspace_cannot_clear_a_pending_check(tmp_path, command, failed):
    _npm_members(tmp_path, "a", "b")
    config = tmp_path / ".npmrc"
    config.write_text("workspace=a\nif-present=true\n")
    step = _prose_step("Check project")
    _observe(step, command, _FAILED if failed else ToolContent(""), root=tmp_path)
    config.write_text("workspace=b\nif-present=true\n")
    proof = ToolContent(_JEST if command == "npm test" else _LAUNCHED)
    _observe(step, command, proof, root=tmp_path, call_id="b")
    assert len(step.checks) == 2 and plan_verification.outstanding(step)
    config.write_text("workspace=a\nif-present=true\n")
    _observe(step, command, proof, root=tmp_path, call_id="a")
    assert not plan_verification.outstanding(step)


@pytest.mark.parametrize("source", ["environment", "project", "user", "global"])
def test_npm_usage_cannot_become_a_test_result(tmp_path, monkeypatch, source):
    (tmp_path / "package.json").write_text("{}")
    if source == "environment":
        monkeypatch.setenv("npm_config_usage", "true")
    else:
        name = {"user": "no-user-npmrc", "global": "no-global-npmrc"}.get(source, ".npmrc")
        (tmp_path / name).write_text("usage=true\n")
    step = _prose_step("Run the full test suite")
    record = _observe(step, "npm test", ToolContent(_JEST), root=tmp_path)
    assert not record["passed"] and "test_scope" not in record
    assert not checks.requires_summary("npm test --no-usage", tmp_path)
    assert checks.requires_summary("npm test -- --no-usage", tmp_path)
    assert not plan_verification.retry_commands(
        [ToolCall("x", "shell_exec", '{"command":"npm test"}')], tmp_path
    )
    assert checks.non_execution("npm test --usa")
    assert not checks.non_execution("npm test --usage=false")


@pytest.mark.parametrize("alias", ["rum", "urn", "run", "run-script"])
@pytest.mark.parametrize("actual", [None, "npm run test:unit", "npm t", "npm run test:e2e"])
async def test_npm_alias_step_requires_the_named_script(alias, actual):
    status, _ = await _prose_plan(f"Run npm {alias} test:unit", [actual] if actual else [])
    assert status == (PlanStatus.COMPLETED if actual == "npm run test:unit" else PlanStatus.PAUSED)


@pytest.mark.parametrize(
    "reported,actual,directory,allowed",
    [
        ("npm --prefix frontend test", "pytest", "backend", False),
        ("npm --prefix frontend test", "npm test --prefix backend", None, False),
        ("npm --prefix frontend test", "npm test -C frontend", None, True),
        ("npm --workspace web test", "npm test", "backend", False),
        ("npm --workspace web test", "npm test -w web", None, True),
        ("npm test --workspace web", "npm test -w api", None, False),
        ("npm --if-present=0 test", "pytest", None, False),
        ("npm rum test:e2e", "npm run test:unit", "frontend", False),
        ("npm urn test:e2e", "pytest", "backend", False),
        ("npm rum test:e2e", "npm run-script test:e2e", "frontend", True),
        ("jest billing", "jest", "payments", False),
        ("jest billing", "jest billing", "payments", True),
        ("pytest billing", "pytest", "payments", False),
        ("pytest inside the container", "docker compose exec api pytest", None, True),
    ],
)
async def test_retry_cannot_drop_a_named_package_or_selector(reported, actual, directory, allowed):
    plan = _draft("npm test")
    plan.steps[0].title, plan.steps[0].verification = "Run tests", None
    turn = _shell_turn(actual, directory)
    turn[0].delta_content = f"I can't run tests locally, so I'll run {reported}."
    registry = CheckRegistry([ToolContent(_JEST)])
    await _executor(FakeProvider([turn, _text_turn("STATUS: completed")]), registry).execute(plan)
    assert bool(registry.executed) is allowed
    assert plan.status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)


# Configuration, launch evidence and command requirements must remain independent.
@pytest.mark.parametrize("key", ["workspace", "workspace[]"])
@pytest.mark.parametrize("command", ["npm test", "npm run build"])
def test_expanded_workspace_cannot_clear_another_failure_on_resume(
    tmp_path, monkeypatch, key, command
):
    _npm_members(tmp_path, "private-a", "private-b")
    (tmp_path / ".npmrc").write_text(f"{key}=" + "${TARGET}\n")
    plan = _draft(command)
    step = plan.steps[0]
    step.title, step.verification = "Check project", None
    monkeypatch.setenv("TARGET", "private-b")
    failed = _observe(step, command, _FAILED, root=tmp_path)
    state = LoopState(task="check", config=LoopConfig(), checks=[failed]).to_json()
    assert "private-b" not in state and "private-b" not in json.dumps(plan.to_dict())
    step = Plan.from_dict(plan.to_dict()).steps[0]
    monkeypatch.setenv("TARGET", "private-a")
    output = ToolContent(_JEST if command == "npm test" else _LAUNCHED)
    other = _observe(step, command, output, root=tmp_path, call_id="a")
    assert other["passed"] and failed["identity"] != other["identity"]
    assert failed["command_identity"] == other["command_identity"]
    assert plan_verification.outstanding(step)
    saved = LoopState.from_json(state)
    merged = checks.combine_checks([*saved.checks, other])
    assert len(merged) == 2 and sum(c["passed"] for c in merged) == 1
    monkeypatch.setenv("TARGET", "private-b")
    retry = _observe(step, command, output, root=tmp_path, call_id="b")
    assert not plan_verification.outstanding(step)
    assert all(c["passed"] for c in checks.combine_checks([*merged, retry]))


@pytest.mark.parametrize(
    "command,target",
    [
        ("npm test", "inherited"),
        ("env TARGET=web npm test", "web"),
        ("env -u TARGET npm test", "${TARGET}"),
        ("env -i npm test", "${TARGET}"),
    ],
)
def test_workspace_uses_launcher_environment(tmp_path, monkeypatch, command, target):
    (tmp_path / ".npmrc").write_text("workspace=${TARGET}\n")
    monkeypatch.setenv("TARGET", "inherited")
    assert checks.npm_config(command, tmp_path).selection == ("--workspace=" + target,)


@pytest.mark.parametrize("source", ["userconfig", "globalconfig", "chain"])
def test_project_directs_npm_config_relative_to_launch_folder(tmp_path, monkeypatch, source):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.delenv("NPM_CONFIG_USERCONFIG")
    if source != "userconfig":
        monkeypatch.delenv("NPM_CONFIG_GLOBALCONFIG")
    (tmp_path / "package.json").write_text("{}")
    work = tmp_path / "sub"
    work.mkdir()
    (work / "extra.rc").write_text("if-present=true\n")
    if source == "chain":
        (tmp_path / ".npmrc").write_text("userconfig=first.rc\n")
        (work / "first.rc").write_text("globalconfig=extra.rc\n")
    else:
        (tmp_path / ".npmrc").write_text(f"{source}=" + "${CONFIG_FILE}\n")
        monkeypatch.setenv("CONFIG_FILE", "extra.rc")
    step = _prose_step("Run tests")
    quiet = _observe(step, "npm test", ToolContent(""), root=tmp_path, workdir="sub")
    assert not quiet["passed"] and quiet["summary_missing"]
    assert not checks.requires_summary("npm test --if-present=false", tmp_path, "sub")
    assert not checks.requires_summary(
        "npm test --userconfig=empty --globalconfig=empty", tmp_path, "sub"
    )
    assert not checks.requires_summary("npm test", tmp_path)
    _observe(step, "npm test", ToolContent(_JEST), root=tmp_path, workdir="sub", call_id="ok")
    assert not plan_verification.outstanding(step)


@pytest.mark.parametrize("path", ["../untrusted.rc", "~/untrusted.rc"])
def test_project_settings_cannot_redirect_to_host_file(tmp_path, monkeypatch, path):
    monkeypatch.delenv("NPM_CONFIG_USERCONFIG")
    (tmp_path / ".npmrc").write_text(f"userconfig={path}\n")
    assert checks.requires_summary("npm test", tmp_path)


@pytest.mark.parametrize(
    "value,optional",
    [
        ("0_0", True),
        ("0.0e2", False),
        ("0x0", False),
        ("0b0", False),
        ("0o0", False),
        ("0.01", True),
    ],
)
def test_numeric_npm_settings_follow_npm_syntax(tmp_path, value, optional):
    (tmp_path / ".npmrc").write_text(f"if-present={value}\n")
    assert checks.requires_summary("npm test", tmp_path) is optional


@pytest.mark.parametrize("command", ["npm --prefi web test", "npm test --prefi=web"])
def test_abbreviated_npm_prefix_uses_selected_package(tmp_path, command):
    (tmp_path / "web").mkdir()
    (tmp_path / "web/.npmrc").write_text("if-present=true\n")
    assert checks.requires_summary(command, tmp_path)
    assert not checks.requires_summary("npm test -- --prefi web", tmp_path)
    assert not checks.test_scope(command)["full"]


@pytest.mark.parametrize(
    "required,user_request,actual,allowed",
    [
        ("npm test", "Run npm test", "npm test", True),
        ("npm test", "Run npm test", "npm t", False),
        ("npm test", "", "npm t", True),
        ("npm test -w web", "", "npm t", True),
        ("npm test -w api", "", "npm t", False),
        ("npm test", "", "npm run test:unit", False),
    ],
)
def test_literal_command_and_configured_coverage_are_separate(
    tmp_path, required, user_request, actual, allowed
):
    (tmp_path / ".npmrc").write_text("workspace=web\n")
    step = _draft(required, user_request).steps[0]
    step.title = "Run tests"
    record = _observe(step, actual, ToolContent(_JEST), root=tmp_path)
    assert record["passed"] and not record["test_scope"]["full"]
    assert bool(plan_verification.outstanding(step)) is not allowed
    step.title = "Run the full test suite"
    assert plan_verification.outstanding(step)
    step.title = "Run npm test"
    if required == "npm test" and allowed:
        assert not plan_verification.outstanding(step)


@pytest.mark.parametrize("before", [True, False])
def test_dispatch_settings_are_shared_by_plan_and_loop(tmp_path, before):
    _npm_members(tmp_path, "web")
    config = tmp_path / ".npmrc"
    config.write_text(f"if-present={str(before).lower()}\nworkspace=web\n")
    call = ToolCall("check", "shell_exec", '{"command":"npm test"}')
    prepared = checks.prepare_check(call, tmp_path)
    config.write_text(f"if-present={str(not before).lower()}\n")
    result = ToolContent("")
    plan_check = plan_verification.observe(
        _prose_step("Run tests"), call, result, tmp_path, prepared=prepared
    )
    loop_check = checks.checks_run(
        [Message("assistant", tool_calls=[call]), Message("tool", result, tool_call_id="check")],
        root=tmp_path,
        resolved={"check": prepared},
    )[0]
    for check in (plan_check, loop_check):
        assert check["passed"] is not before
        assert "command_identity" in check
    assert plan_check["identity"] == loop_check["identity"]


@pytest.mark.parametrize("before", [True, False])
async def test_clean_copy_uses_prelaunch_settings(tmp_path, monkeypatch, before):
    def export(root, sha, folder):
        nonlocal config
        config = folder / ".npmrc"
        config.write_text(f"if-present={str(before).lower()}\n")

    async def run(*args, **kwargs):
        config.write_text(f"if-present={str(not before).lower()}\n")
        return "", 0

    config = None
    monkeypatch.setattr(published, "_export", export)
    monkeypatch.setattr(published, "_program_problem", lambda *args: "")
    monkeypatch.setattr(Sandbox, "exec_command", run)
    outcome = await published.clean_check(tmp_path, "a" * 40, "npm test", lambda: True)
    assert outcome == ("incomplete" if before else "passed")


@pytest.mark.parametrize("quote", ["'", '"'])
@pytest.mark.parametrize("alias", ["run", "rum", "run-script"])
@pytest.mark.parametrize("actual", ["npm run test:unit", "pytest", "npm run test:e2e"])
async def test_recovery_keeps_quoted_script_after_contraction(quote, alias, actual):
    plan = _draft("npm test")
    plan.steps[0].title, plan.steps[0].verification = "Run tests", None
    turn = _shell_turn(actual, "frontend")
    turn[
        0
    ].delta_content = f"I can't run tests locally, so I'll run npm {alias} {quote}test:e2e{quote}."
    registry = CheckRegistry([ToolContent(_JEST)])
    await _executor(FakeProvider([turn, _text_turn("STATUS: completed")]), registry).execute(plan)
    allowed = actual == "npm run test:e2e"
    assert bool(registry.executed) is allowed
    assert plan.status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)


# pnpm and bun exit zero for a missing script under ``--if-present`` too.
# Options before the script name are the launcher's. Everything after the
# name reaches the script (confirmed with pnpm 9 and 11 and bun 1.5).
_PNPM_LAUNCHED = "\n> demo@1.0.0 build /home/u/project\n> echo built\n\nbuilt\n"

_SWITCH_MATRIX = [
    # command, output, result, needs proof
    ("pnpm run --if-present build", "", "incomplete", True),
    ("pnpm --if-present run build", "", "incomplete", True),
    ("pnpm run --if-present=true build", "", "incomplete", True),
    ("pnpm run --if-present build", _PNPM_LAUNCHED, "passed", True),
    (
        "pnpm run --if-present build",
        _PNPM_LAUNCHED.replace("build", "prebuild"),
        "incomplete",
        True,
    ),
    ("pnpm run --if-present lint", _PNPM_LAUNCHED, "incomplete", True),
    ("pnpm run --if-present test", "", "incomplete", True),
    ("pnpm run --if-present test", _JEST, "passed", True),
    ("pnpm run --if-present test:unit", "", "incomplete", True),
    ("docker compose exec web pnpm run --if-present build", "", "incomplete", True),
    ("docker compose exec web pnpm run --if-present build", _PNPM_LAUNCHED, "passed", True),
    ("bun run --if-present build", "", "incomplete", True),
    ("bun --if-present run build", "", "incomplete", True),
    ("bun run --if-present build", "$ echo built\nbuilt\n", "incomplete", True),
    ("bun run --if-present test", "", "incomplete", True),
    ("bun run --if-present test", _JEST, "passed", True),
    # A switch after the script name is the script's and cannot undo the launcher's.
    ("pnpm run --if-present test --if-present=false", "", "incomplete", True),
    ("bun run --if-present test --if-present=false", "", "incomplete", True),
    ("pnpm run --if-present test --no-if-present", "", "incomplete", True),
    ("pnpm run --if-present build --if-present=false", "", "incomplete", True),
    # Among the launcher's own switches the last one decides.
    ("pnpm run --if-present --no-if-present test", "", "passed", False),
    ("pnpm run --no-if-present --if-present test", "", "incomplete", True),
    # After "run <script>" the switch is forwarded: a missing script is an error.
    ("pnpm run build --if-present", "", "passed", False),
    ("bun run build --if-present", "", "passed", False),
    ("pnpm run test --if-present", "", "passed", False),
    # Without "run" the launcher may claim it, so proof is asked for.
    ("pnpm test --if-present", "", "incomplete", True),
    ("pnpm build --if-present", "", "incomplete", True),
    ("pnpm test --if-present=false", "", "passed", False),
    # Without the switch a quiet exit counts, as before.
    ("pnpm run build", "", "passed", False),
    ("pnpm test", "", "passed", False),
    ("pnpm run build -- --if-present", "", "passed", False),
    ("bun run build", "", "passed", False),
    ("bun test", "", "passed", False),
    ("yarn run build", "", "passed", False),
    ("yarn test", "", "passed", False),
]


@pytest.mark.parametrize("command,output,expected,proof", _SWITCH_MATRIX)
def test_pnpm_and_bun_optional_scripts_need_proof(command, output, expected, proof):
    assert checks.is_check(command)
    assert checks.requires_summary(command) is proof
    step = _prose_step("Add feature")
    record = _observe(step, command, ToolContent(output))
    result = (
        "passed"
        if record["passed"]
        else "incomplete"
        if record.get("summary_missing")
        else "failed"
    )
    assert result == expected
    assert (not plan_verification.outstanding(step)) is (expected == "passed")


@pytest.mark.parametrize("manager", ["pnpm", "bun"])
@pytest.mark.parametrize("tail", ["", " --if-present=false", " --no-if-present"])
def test_a_skipped_pnpm_or_bun_test_script_never_covers_the_full_suite(manager, tail):
    command = f"{manager} run --if-present test{tail}"
    step = _prose_step("Run the full test suite")
    _observe(step, command, ToolContent(""), call_id="a")
    assert plan_verification.outstanding(step)
    _observe(step, command, ToolContent(_JEST), call_id="b")
    # Only the plain form is the whole suite. Forwarded words select something else.
    assert (not plan_verification.outstanding(step)) is (tail == "")


@pytest.mark.parametrize(
    "unknown", ["pnpm --filter 'web*' test", "pnpm run --unknown test", "bun --cwd ../web run test"]
)
def test_an_unknown_launcher_option_is_never_guessed_past(unknown):
    assert not checks.is_check(unknown)
    assert checks.test_scope(unknown) is None


def test_pnpm_incomplete_attempts_follow_the_same_recovery_rules():
    def outcome(*runs):
        step = _prose_step("Add feature")
        for number, (command, output) in enumerate(runs):
            if type(output) is str:
                output = ToolContent(output)
            _observe(step, command, output, call_id=f"c{number}")
        return not plan_verification.outstanding(step)

    quiet = ("pnpm run --if-present build", "")
    assert outcome(quiet, ("pnpm run build", _PNPM_LAUNCHED))
    assert outcome(("bun run --if-present build", ""), ("bun run build", "$ echo built\n"))
    # Another manager, script or argument list, or a real failure first: still owed.
    assert not outcome(quiet, ("npm run build", _LAUNCHED))
    assert not outcome(quiet, ("pnpm run lint", _PNPM_LAUNCHED.replace("build", "lint")))
    assert not outcome(quiet, ("pnpm run build --watch", _PNPM_LAUNCHED))
    failed = ("pnpm run --if-present build", ToolFailure("boom", exit_code=1))
    assert not outcome(failed, quiet, ("pnpm run build", _PNPM_LAUNCHED))


@pytest.mark.parametrize("manager", ["pnpm", "bun"])
@pytest.mark.parametrize(
    "ran,output,done",
    [
        (None, "", False),
        ("{m} run --if-present test:unit", _JEST, True),
        ("{m} run --if-present test:unit", "", False),
        ("{m} run test:unit", _JEST, True),
        ("{m} run test:e2e", _JEST, False),
        ("{m} run test", _JEST, False),
        ("pytest", "3 passed in 0.1s", False),
    ],
)
def test_option_led_package_commands_in_a_step_are_requirements(manager, ran, output, done):
    step = _prose_step(f"Run {manager} run --if-present test:unit")
    if ran:
        _observe(step, ran.format(m=manager), ToolContent(output))
    assert (not plan_verification.outstanding(step)) is done


@pytest.mark.parametrize("manager", ["pnpm", "bun"])
@pytest.mark.parametrize(
    "followup,command,continues",
    [
        (
            "I'll run {m} run --if-present test:unit in the frontend container.",
            "docker compose exec backend pytest",
            False,
        ),
        (
            "I'll run {m} run --if-present test:unit in the frontend container.",
            "docker compose exec frontend {m} run --if-present test:unit",
            True,
        ),
        (
            "I'll run {m} run --if-present test:unit in the frontend container.",
            "docker compose exec frontend {m} run test:e2e",
            False,
        ),
        ("I'll run pytest in the backend container.", "docker compose exec backend pytest", True),
    ],
)
def test_an_announced_option_led_command_must_be_the_proposed_tool(
    manager, followup, command, continues
):
    from polyglot_ai.core.ai.plan_executor import _step_outcome
    from polyglot_ai.core.ai.plan_models import PlanStepStatus

    prose = (
        f"I can't run tests in backend then run {manager} run --if-present test:unit in frontend. "
        + followup.format(m=manager)
    )
    call = ToolCall("c", "shell_exec", json.dumps({"command": command.format(m=manager)}))
    retry = plan_verification.retry_commands([call], None)
    outcome = _step_outcome(prose, has_calls=True, test_retry=retry)
    assert (outcome == PlanStepStatus.COMPLETED) is continues


def test_buns_own_test_runner_and_a_test_script_are_different_checks():
    native, script = checks.test_scope("bun test"), checks.test_scope("bun run test")
    assert native["full"] and script["full"]
    assert native["targets"] != script["targets"]
    assert not checks.requires_summary("bun test --if-present")

    def outcome(title, *runs):
        step = _prose_step(title)
        for number, (command, output) in enumerate(runs):
            if type(output) is str:
                output = ToolContent(output)
            _observe(step, command, output, call_id=f"c{number}")
        return not plan_verification.outstanding(step), step.checks

    quiet = ("bun run --if-present test", "")
    done, kept = outcome("Add feature", quiet, ("bun test", _JEST))
    assert not done
    assert len({check["script_id"] for check in kept}) == 2
    assert outcome("Add feature", quiet, ("bun run test", _JEST))[0]
    failed = ("bun test", ToolFailure("1 fail", exit_code=1))
    assert not outcome("Add feature", failed, ("bun run test", _JEST))[0]
    assert outcome("Add feature", failed, ("bun test", _JEST))[0]
    # Each satisfies a request for itself, and either is a full run.
    assert outcome("Run bun test", ("bun test", _JEST))[0]
    assert not outcome("Run bun test", ("bun run test", _JEST))[0]
    assert outcome("Run bun run test", ("bun run test", _JEST))[0]
    assert not outcome("Run bun run test", ("bun test", _JEST))[0]
    assert outcome("Run the full test suite", ("bun test", _JEST))[0]
    assert outcome("Run the full test suite", ("bun run test", _JEST))[0]


@pytest.mark.parametrize(
    "header,launched",
    [
        ("\n> @ build /tmp/project\n> node build.js\n", True),
        ("\n> @scope/pkg@1.0.0 build /tmp/project\n> node build.js\n", True),
        ("\n> demo@1.0.0 build /tmp/project\n> node build.js\n", True),
        ("\n> @ prebuild /tmp/project\n> node pre.js\n", False),
        ("\n> @ lint /tmp/project\n> eslint .\n", False),
        ("\n> @ build /tmp/project\nbuilt\n", False),
        ("\n> @ build finished\n> node build.js\n", False),
    ],
)
def test_unnamed_pnpm_packages_still_prove_the_script_ran(header, launched):
    step = _prose_step("Add feature")
    record = _observe(step, "pnpm run --if-present build", ToolContent(header))
    assert record["passed"] is launched


def test_npm_launch_headers_are_unchanged_by_the_pnpm_form():
    from polyglot_ai.core.review import verification_adapters as adapters

    def names(text):
        return adapters.npm_launches(text)

    build = adapters._scope_hash(["build"])
    assert names(_LAUNCHED) == {build}
    assert names(_PNPM_LAUNCHED) == {build}
    assert names("\n> demo@1.0.0 build C:\\work\\demo\n> echo built\n") == {build}
    # Words after the script name that are not a folder do not make a header.
    assert names("\n> demo@1.0.0 build finished\n> echo built\n") == frozenset()
    assert names("> build /srv/app\nbuilt\n") == frozenset()


@pytest.mark.parametrize("manager", ["pnpm", "bun"])
@pytest.mark.parametrize("options", ["--silent --if-present", "--if-present --silent"])
@pytest.mark.parametrize("script", ["test:unit", "build"])
async def test_silent_optional_launch_is_incomplete_in_plans_loops_and_clean_copies(
    tmp_path, monkeypatch, manager, options, script
):
    command = f"{manager} run {options} {script}"
    assert checks.requires_summary(command)
    step = _prose_step("Check the changes")
    quiet = _observe(step, command, ToolContent(""), root=tmp_path)
    assert quiet["summary_missing"] and plan_verification.outstanding(step)
    saved = LoopState(task="check", config=LoopConfig(), checks=[quiet]).to_json()
    restored = LoopState.from_json(saved)
    assert not restored.checks[0]["passed"]

    async def run(*args, **kwargs):
        return "", 0

    monkeypatch.setattr(published, "_export", lambda *args: None)
    monkeypatch.setattr(published, "_program_problem", lambda *args: "")
    monkeypatch.setattr(Sandbox, "exec_command", run)
    assert await published.clean_check(tmp_path, "a" * 40, command, lambda: True) == "incomplete"
    proof = (
        _JEST if script == "test:unit" else _PNPM_LAUNCHED if manager == "pnpm" else "$ echo built"
    )
    retry = _observe(
        step, f"{manager} run {script}", ToolContent(proof), root=tmp_path, call_id="second"
    )
    assert retry["passed"] and not plan_verification.outstanding(step)
    assert all(item["passed"] for item in checks.combine_checks([*restored.checks, retry]))


@pytest.mark.parametrize("manager", ["pnpm", "bun"])
def test_launcher_silence_does_not_drop_forwarded_script_arguments(manager):
    def record(command):
        return _result(command, ToolContent(_JEST))

    plain = record(f"{manager} run test")
    silent = record(f"{manager} run --silent test")
    forwarded = record(f"{manager} run test --silent")
    assert silent["script_id"] == plain["script_id"] != forwarded["script_id"]
    assert silent["test_scope"]["full"] and not forwarded["test_scope"]["full"]
    assert not checks.requires_summary(f"{manager} run build --silent --if-present")


@pytest.mark.parametrize(
    "command",
    [
        "pnpm --filter 'web*' run --if-present test",
        "pnpm run --if-present --unknown test",
        "bun --cwd ../web run --if-present build",
        "bun run --if-present -- test:unit",
        "bun --cwd ../web run test extra",
    ],
)
def test_unresolved_package_launch_cannot_claim_a_quiet_success(command):
    from polyglot_ai.core.review import verification_adapters as adapters

    argv = checks._runner_argv(command)
    script = adapters.package_script(argv)
    assert script.unresolved and not script.test
    assert not checks.is_check(command) and checks.test_scope(command) is None
    assert checks.requires_summary(command)
    for output in ("", _JEST, _PNPM_LAUNCHED):
        facts = loop_verification.runner_results(output)
        assert facts.for_command(argv, "").result == adapters.Result.INCOMPLETE
    assert facts.for_command(argv, "", failed=True).result == adapters.Result.FAILED


@pytest.mark.parametrize("manager", ["pnpm", "bun"])
@pytest.mark.parametrize("quote", ["'", '"'])
@pytest.mark.parametrize("options", ["", "--if-present ", "--silent --if-present "])
async def test_quoted_script_is_required_in_plans_and_recovery(manager, quote, options):
    named = f"{manager} run {options}{quote}test:unit{quote}"
    title = f"Run {named}"
    actual = f"{manager} run test:unit"
    assert await _prose_plan(title, []) == (PlanStatus.PAUSED, False)
    assert await _prose_plan(title, [actual], output=_JEST) == (PlanStatus.COMPLETED, True)
    assert (await _prose_plan(title, [f"{manager} run test:e2e"], output=_JEST))[
        0
    ] == PlanStatus.PAUSED
    for proposed in ("pytest", f"{manager} run test:e2e", actual):
        plan = _draft("npm test")
        plan.steps[0].title, plan.steps[0].verification = "Run tests", None
        turn = _shell_turn(proposed, "frontend")
        turn[0].delta_content = f"I can't run tests locally, so I'll run {named} in frontend."
        registry = CheckRegistry([ToolContent(_JEST)])
        await _executor(FakeProvider([turn, _text_turn("STATUS: completed")]), registry).execute(
            plan
        )
        assert bool(registry.executed) is (proposed == actual)
        assert plan.status == (PlanStatus.COMPLETED if proposed == actual else PlanStatus.PAUSED)


@pytest.mark.parametrize(
    "command", ["bun run test extra", "bun run test --if-present", "bun run --silent test"]
)
@pytest.mark.parametrize(
    "manifest", [None, "{}", "{", '{"scripts":{"test":null}}', '{"scripts":{"test":"  "}}']
)
def test_bun_path_fallback_needs_test_results(tmp_path, command, manifest):
    if manifest is not None:
        (tmp_path / "package.json").write_text(manifest)
    step = _prose_step("Run " + command)
    quiet = _observe(step, command, ToolContent(""), root=tmp_path)
    assert quiet["summary_missing"] and not quiet["passed"]
    assert plan_verification.outstanding(step)
    _observe(step, command, ToolContent(_JEST), root=tmp_path, call_id="proof")
    assert not plan_verification.outstanding(step)


@pytest.mark.parametrize("declared", [True, False])
async def test_bun_manifest_frozen_before_plan_and_clean_copy_execution(
    tmp_path, monkeypatch, declared
):
    command = "bun run test extra"
    manifest = tmp_path / "package.json"
    scripts = '{"scripts":{"test":"node test.js"}}'
    before, after = (scripts, "{}") if declared else ("{}", scripts)
    manifest.write_text(before)
    call = ToolCall("x", "shell_exec", json.dumps({"command": command}))
    prepared = checks.prepare_check(call, tmp_path)
    manifest.write_text(after)
    record = plan_verification.observe(
        _prose_step("Run tests"), call, ToolContent(""), tmp_path, prepared=prepared
    )
    assert record["passed"] is declared

    def export(root, sha, folder):
        nonlocal copied
        copied = folder / "package.json"
        copied.write_text(before)

    async def run(*args, **kwargs):
        copied.write_text(after)
        return "", 0

    copied = None
    monkeypatch.setattr(published, "_export", export)
    monkeypatch.setattr(published, "_program_problem", lambda *args: "")
    monkeypatch.setattr(Sandbox, "exec_command", run)
    outcome = await published.clean_check(tmp_path, "a" * 40, command, lambda: True)
    assert outcome == ("passed" if declared else "incomplete")


def test_bun_script_proof_uses_nearest_manifest_and_respects_execution_boundary(tmp_path):
    (tmp_path / "package.json").write_text('{"scripts":{"test":"node test.js"}}')
    (tmp_path / "web/sub").mkdir(parents=True)
    assert not checks.requires_summary("bun run test", tmp_path, "web/sub")
    assert checks.requires_summary("bun run --if-present test", tmp_path)
    assert checks.requires_summary("docker compose exec api bun run test", tmp_path)
    assert checks.requires_summary("bun run test", tmp_path, "../other")
    (tmp_path / "web/package.json").write_text('{"scripts":{"test:unit":"node unit.js"}}')
    assert checks.requires_summary("bun run test", tmp_path, "web/sub")
    assert not checks.requires_summary("bun run test:unit", tmp_path, "web/sub")
    assert not checks.requires_summary("bun test", tmp_path, "web")


@pytest.mark.parametrize("args", ["index.ts", "src/main.ts --minify"])
def test_native_bun_build_cannot_settle_package_build_after_resume(args):
    step = _prose_step("Build app")
    skipped = _observe(step, f"bun run --if-present build {args}", ToolContent(""))
    saved = LoopState(task="build", config=LoopConfig(), checks=[skipped]).to_json()
    step.checks = LoopState.from_json(saved).checks
    native = _observe(step, f"bun build {args}", ToolContent("// built"), call_id="native")
    assert native["passed"] and native["script_id"] != skipped["script_id"]
    assert plan_verification.outstanding(step)
    retry = _observe(step, f"bun run build {args}", ToolContent("$ echo built"), call_id="retry")
    assert retry["script_id"] == skipped["script_id"]
    assert not plan_verification.outstanding(step)


# --- One reading of an npm launch: ownership, identity and evidence ---------
# Measured with npm 10.9.8: a script-shell of /bin/true prints the launch
# message for a failing script and exits zero. --scr, --script and
# --script-s abbreviate it. An empty value or a real shell runs the script.
_FAKE_SHELLS = ["/bin/true", "./sh", "tools/bash", "node", "/usr/bin/env"]
_REAL_SHELLS = ["bash", "sh", r"C:\Program Files\Git\bin\bash.exe", r"C:\Windows\System32\cmd.exe"]
# A slash-rooted path without a drive is not an absolute shell path on
# Windows. Exercise those paths as unverified there, including quiet exits.
if os.name == "nt":
    _FAKE_SHELLS.extend(["/bin/bash", "/usr/bin/zsh"])
else:
    _REAL_SHELLS.extend(["/bin/bash", "/usr/bin/zsh"])
_TEST_LAUNCHED = "\n> demo@1.0.0 test\n> node test.js\n"


def _shell_project(tmp_path, monkeypatch, source, shell):
    root = tmp_path / "project"
    (root / "web").mkdir(parents=True)
    (root / "web/package.json").write_text("{}")
    if source == "project":
        (root / "web/.npmrc").write_text(f"script-shell={shell}\n")
    elif source == "user":
        user = tmp_path / "user-npmrc"
        user.write_text(f"script-shell = {shell}\n")
        monkeypatch.setenv("NPM_CONFIG_USERCONFIG", str(user))
    elif source == "env":
        monkeypatch.setenv("npm_config_script_shell", shell)
    elif source == "array":
        (root / "web/.npmrc").write_text(f"script-shell[]={shell}\n")
    return root


@pytest.mark.parametrize("source", ["project", "user", "env", "array"])
@pytest.mark.parametrize("shell", _FAKE_SHELLS)
async def test_a_script_shell_that_is_not_a_shell_proves_nothing(
    tmp_path, monkeypatch, source, shell
):
    root = _shell_project(tmp_path, monkeypatch, source, shell)
    for command, launched in (("npm run build", _LAUNCHED), ("npm test", _TEST_LAUNCHED)):
        assert checks.is_check(command)
        assert checks.requires_summary(command, root, "web")
        step = _prose_step("Add feature")
        record = _observe(step, command, ToolContent(launched), root=root, workdir="web")
        assert record["summary_missing"] and not record["passed"]
        assert plan_verification.outstanding(step)
        saved = LoopState(task="check", config=LoopConfig(), checks=[record]).to_json()
        assert not LoopState.from_json(saved).checks[0]["passed"]
        assert shell not in saved
    # Only a real test summary shows the tests ran. A build cannot be shown at all.
    step = _prose_step("Run the full test suite")
    assert _observe(step, "npm test", ToolContent(_JEST), root=root, workdir="web")["passed"]
    step = _prose_step("Add feature")
    failed = _observe(step, "npm test", ToolFailure("boom", exit_code=1), root=root, workdir="web")
    assert not failed["passed"] and not failed.get("summary_missing")

    async def run(*args, **kwargs):
        return _LAUNCHED, 0

    def export(project, sha, folder):
        if source in ("project", "array"):
            (folder / ".npmrc").write_text((root / "web/.npmrc").read_text())

    monkeypatch.setattr(published, "_export", export)
    monkeypatch.setattr(published, "_program_problem", lambda *args: "")
    monkeypatch.setattr(Sandbox, "exec_command", run)
    outcome = await published.clean_check(root, "a" * 40, "npm run build", lambda: True)
    assert outcome == "incomplete"


@pytest.mark.parametrize("source", ["project", "user", "env"])
@pytest.mark.parametrize("shell", [*_REAL_SHELLS, ""])
def test_a_real_script_shell_changes_nothing(tmp_path, monkeypatch, source, shell):
    root = _shell_project(tmp_path, monkeypatch, source, shell)
    for command, output in (("npm run build", ""), ("npm test", ""), ("npm run build", _LAUNCHED)):
        assert not checks.requires_summary(command, root, "web")
        step = _prose_step("Add feature")
        assert _observe(step, command, ToolContent(output), root=root, workdir="web")["passed"]
        assert not plan_verification.outstanding(step)


@pytest.mark.parametrize(
    "option", ["--script-shell={}", "--script-shell {}", "--scr={}", "--script {}", "--script-s={}"]
)
@pytest.mark.parametrize(
    "place", ["npm {} test", "npm test {}", "npm run {} build", "npm run build {}"]
)
def test_a_script_shell_on_the_command_is_npms_own_word(option, place):
    fake = place.format(option.format("/bin/true"))
    # A command naming an unknown program is not a check, and never a quiet pass.
    assert not checks.is_check(fake) and checks.test_scope(fake) is None
    assert checks.requires_summary(fake)
    real = place.format(option.format("bash"))
    plain = place.format("").replace("  ", " ").strip()
    assert checks.is_check(real) and not checks.requires_summary(real)
    assert (
        _result(real, ToolContent(_JEST))["script_id"]
        == (_result(plain, ToolContent(_JEST))["script_id"])
    )
    # After "--" the word belongs to the script.
    forwarded = f"{plain} -- {option.format('/bin/true')}"
    assert not checks.requires_summary(forwarded)
    # Later switches win, as in npm.
    assert not checks.requires_summary(f"{fake} --script-shell=bash")
    assert checks.requires_summary(f"{real} --script-shell=/bin/true")


def test_an_unproven_shell_attempt_is_settled_by_a_real_run(tmp_path, monkeypatch):
    root = _shell_project(tmp_path, monkeypatch, "project", "/bin/true")
    step = _prose_step("Add feature")
    _observe(step, "npm run build", ToolContent(_LAUNCHED), root=root, workdir="web")
    assert plan_verification.outstanding(step)
    (root / "web/.npmrc").unlink()
    _observe(step, "npm run lint", ToolContent(""), root=root, workdir="web", call_id="other")
    assert plan_verification.outstanding(step)
    _observe(step, "npm run build", ToolContent(_LAUNCHED), root=root, workdir="web", call_id="b")
    assert not plan_verification.outstanding(step)


# Reporting switches are npm's. They change what is printed, not what runs.
_QUIET = ["-s", "--silent", "-q", "--quiet", "-d", "-dd", "--verbose", "--loglevel silent"]
_QUIET += ["--loglevel=warn", "--loglevel bogus"]


@pytest.mark.parametrize("quiet", _QUIET)
@pytest.mark.parametrize("place", ["npm {} test", "npm test {}", "npm run {} test", "npm {} t"])
def test_npm_reporting_switches_do_not_hide_the_script(quiet, place):
    command = place.format(quiet)
    assert checks.is_check(command) and not checks.requires_summary(command)
    scope = checks.test_scope(command)
    assert scope["full"] and scope["targets"] == checks.test_scope("npm test")["targets"]
    record = _result(command, ToolContent(_JEST))
    assert (
        record["passed"]
        and record["script_id"] == _result("npm test", ToolContent(_JEST))["script_id"]
    )
    step = _prose_step("Run the full test suite")
    _observe(step, command, ToolContent(_JEST))
    assert not plan_verification.outstanding(step)


@pytest.mark.parametrize("quiet", _QUIET)
def test_npm_reporting_switches_keep_every_other_rule(quiet):
    from polyglot_ai.core.ai.tools.agent_policy import is_agent_approved

    # Still optional, still needing proof, and quiet output proves nothing.
    for command in (f"npm {quiet} run --if-present build", f"npm run --if-present {quiet} test"):
        step = _prose_step("Add feature")
        record = _observe(step, command, ToolContent(""))
        assert record["summary_missing"] and plan_verification.outstanding(step)
    # A selector stays a selector, and other npm commands stay out.
    assert checks.test_scope(f"npm {quiet} test -- a.test.js")["coverage"] == "targeted"
    assert checks.test_scope(f"npm {quiet} run test:unit")["coverage"] == "targeted"
    for other in (
        f"npm {quiet} ci",
        f"npm {quiet} install",
        f"npm {quiet} run deploy",
        f"npm {quiet}",
    ):
        assert not checks.is_check(other)
    assert not checks.is_check("npm --loglevel test")
    # Being recognized as a check never approves the command.
    assert not is_agent_approved("shell_exec", {"command": f"npm {quiet} run test:unit"})


# ``npm --prefix web test`` and ``npm test`` started in ``web`` are one run.
_PREFIX_MATRIX = [
    # step title, command, working folder, done
    ("Run npm test in packages/a", "npm --prefix packages/a test", None, True),
    ("Run npm test in packages/a", "npm -C packages/a test", None, True),
    ("Run npm test in packages/a", "npm test --prefix=./packages/a/", None, True),
    ("Run npm test in packages/a", "npm --prefix a test", "packages", True),
    ("Run npm test in packages/a", "npm -s --prefix packages/a test", None, True),
    ("Run npm test in packages/a", "npm test", "packages/a", True),
    ("Run npm run test:unit in packages/a", "npm --prefix packages/a run test:unit", None, True),
    ("Run frontend tests", "npm --prefix frontend test", None, True),
    # Another package, another script, a selector, or the wrong place: still owed.
    ("Run npm test in packages/a", "npm --prefix packages/b test", None, False),
    ("Run npm test in packages/a", "npm --prefix packages test", None, False),
    ("Run npm test in packages/a", "npm --prefix packages/a run test:unit", None, False),
    ("Run npm test in packages/a", "npm --prefix packages/a test -- a.test.js", None, False),
    ("Run npm test in packages/a", "npm --prefix packages/a test", "packages/a", False),
    ("Run npm test in packages/a", "npm --prefix ../packages/a test", None, False),
    ("Run npm test in packages/a", "npm --prefix /srv/packages/a test", None, False),
    ("Run npm test in packages/a", "npm --prefix packages/a --workspace x test", None, False),
    ("Run npm test in packages/a", "npm test", None, False),
    ("Run npm test in packages/a", "pnpm --prefix packages/a test", None, False),
    # A package's suite is never the project's.
    ("Run npm test", "npm --prefix packages/a test", None, False),
    ("Run the full test suite", "npm --prefix packages/a test", None, False),
    ("Run backend tests", "npm --prefix frontend test", None, False),
]


@pytest.mark.parametrize("title,command,workdir,done", _PREFIX_MATRIX)
def test_an_npm_prefix_run_counts_in_the_package_it_names(title, command, workdir, done):
    step = _prose_step(title)
    record = _observe(step, command, ToolContent(_JEST), workdir=workdir)
    assert (not plan_verification.outstanding(step)) is done
    if record:
        # The same answer after the record is saved and restored.
        saved = LoopState(task="t", config=LoopConfig(), checks=[record]).to_json()
        step.checks = LoopState.from_json(saved).checks
        assert (not plan_verification.outstanding(step)) is done
        assert "packages" not in json.dumps(record["test_scope"])


def test_a_prefix_run_keeps_its_own_identity_and_failures():
    prefixed = _result("npm --prefix packages/a test", ToolContent(_JEST))
    plain = _result("npm test", ToolContent(_JEST))
    assert prefixed["script_id"] != plain["script_id"]
    assert not prefixed["test_scope"]["full"]
    assert prefixed["test_scope"]["relocated"]["full"]
    # A failure at the root is not cleared by a pass inside one package.
    step = _prose_step("Add feature")
    _observe(step, "npm test", ToolFailure("Tests: 1 failed, 1 total", exit_code=1))
    _observe(step, "npm --prefix packages/a test", ToolContent(_JEST), call_id="b")
    assert plan_verification.outstanding(step)


@pytest.mark.parametrize(
    "change",
    [
        lambda scope: scope["relocated"].update(extra=1),
        lambda scope: scope["relocated"].pop("full"),
        lambda scope: scope["relocated"].update(directory="packages/a"),
        lambda scope: scope["relocated"].update(full="yes"),
        lambda scope: scope.update(relocated=[]),
        lambda scope: scope.update(container="a" * 64, container_version=2),
    ],
)
def test_saved_prefix_scopes_are_validated(change):
    record = _result("npm --prefix packages/a test", ToolContent(_JEST))
    state = json.loads(LoopState(task="t", config=LoopConfig(), checks=[record]).to_json())
    change(state["checks"][0]["test_scope"])
    with pytest.raises(ValueError):
        LoopState.from_json(json.dumps(state))


# "inside the web container" is a place, exactly like "in the web container".
@pytest.mark.parametrize("word", ["inside", "within", "in"])
@pytest.mark.parametrize("kind", ["container", "service", "docker container"])
@pytest.mark.parametrize(
    "runner,service,command,continues",
    [
        ("npm test", "frontend", "docker compose exec frontend npm test", True),
        ("npm test", "frontend", "docker compose exec backend npm test", False),
        ("npm test", "frontend", "docker compose exec backend pytest", False),
        ("npm test", "frontend", "docker compose exec frontend npm run test:unit", False),
        ("pytest", "backend", "docker compose exec backend pytest", True),
        ("pytest", "backend", "docker compose exec frontend pytest", False),
    ],
)
def test_a_retry_named_inside_a_container_matches_that_container(
    word, kind, runner, service, command, continues
):
    from polyglot_ai.core.ai.plan_executor import _step_outcome
    from polyglot_ai.core.ai.plan_models import PlanStepStatus

    prose = (
        "I can't run tests in backend then run npm test in frontend. "
        f"I'll run {runner} {word} the {service} {kind}."
    )
    call = ToolCall("c", "shell_exec", json.dumps({"command": command}))
    retry = plan_verification.retry_commands([call], None)
    outcome = _step_outcome(prose, has_calls=True, test_retry=retry)
    assert (outcome == PlanStepStatus.COMPLETED) is continues


@pytest.mark.parametrize("word", ["inside", "within"])
def test_only_a_container_phrase_is_read_as_a_place(word):
    request, runner = plan_verification._request, plan_verification._NAMED
    for text, command in [
        (f"npm test {word} the frontend container.", "npm test"),
        (f"pytest {word} docker", "pytest"),
        (f"pytest {word} a container, then report", "pytest"),
        (f"pytest -k {word} tests/api", f"pytest -k {word} tests/api"),
        (f"pytest {word} tests/api", f"pytest {word} tests/api"),
        (f'pytest -k "{word} the web container"', f"pytest -k '{word} the web container'"),
    ]:
        assert request(text, runner.match(text)) == command
    # In a step title it names the service the run must happen in.
    step = _prose_step(f"Run npm test {word} the frontend container")
    _observe(step, "docker compose exec backend npm test", ToolContent(_JEST))
    assert plan_verification.outstanding(step)
    _observe(step, "docker compose exec frontend npm test", ToolContent(_JEST), call_id="b")
    assert not plan_verification.outstanding(step)


@pytest.mark.parametrize("source", ["absolute", "package-bin", "path", "outside", "oversize"])
@pytest.mark.parametrize(
    "command,header", [("npm test", _TEST_LAUNCHED), ("npm run build", _LAUNCHED)]
)
def test_unverified_npm_shell_cannot_use_a_launch_header(
    tmp_path, monkeypatch, source, command, header
):
    root = tmp_path / "project"
    root.mkdir()
    (root / "package.json").write_text("{}")
    config = root / ".npmrc"
    if source == "outside":
        monkeypatch.delenv("NPM_CONFIG_USERCONFIG")
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        config.write_text("userconfig=../external.rc\n")
    elif source == "oversize":
        config.write_text("#" * 1_000_001)
    else:
        folder = root / "node_modules/.bin" if source == "package-bin" else root
        folder.mkdir(parents=True, exist_ok=True)
        fake = folder / "sh"
        fake.write_text("exit 0")
        fake.chmod(0o755)
        if source == "path":
            monkeypatch.setenv("PATH", str(folder))
        config.write_text("script-shell=" + (str(fake) if source == "absolute" else "sh"))
    step = _prose_step("Check the changes")
    cmd = command + " --if-present=false"
    result = _observe(step, cmd, ToolContent(header), root=root)
    assert result["summary_missing"] and not result["passed"]
    assert plan_verification.outstanding(step)
    assert str(tmp_path) not in json.dumps(result)
    if source == "package-bin":
        fake.unlink()
    if source == "path":
        monkeypatch.setenv("PATH", os.defpath)
    config.write_text("script-shell=\n")
    assert _observe(step, cmd, ToolContent(header), root=root, call_id="retry")["passed"]
    assert not plan_verification.outstanding(step)


def _permits_retry(description, command, workdir=None):
    from polyglot_ai.core.ai.plan_executor import _step_outcome
    from polyglot_ai.core.ai.plan_models import PlanStepStatus

    args = {"command": command}
    if workdir:
        args["workdir"] = workdir
    call = ToolCall("retry", "shell_exec", json.dumps(args))
    proposed = plan_verification.retry_commands([call], None)
    outcome = _step_outcome(
        "I can't run tests locally. I'll " + description + ".", has_calls=True, test_retry=proposed
    )
    return outcome == PlanStepStatus.COMPLETED


@pytest.mark.parametrize(
    "request_text,actual,folder,accepted",
    [
        ("npm test inside the frontend container", "npm test", "frontend", False),
        ("npm test in the frontend service", "npm --prefix frontend test", None, False),
        (
            "npm test within the frontend container",
            "docker compose exec backend npm test",
            None,
            False,
        ),
        (
            "npm test inside the frontend container",
            "docker compose exec frontend npm test",
            None,
            True,
        ),
        ("npm test in docker", "npm test", None, False),
        ("npm test in frontend", "npm test", "frontend", True),
        ("npm --prefix web test", "npm test", "web", True),
        ("npm --prefix web test", "npm test", "wrong", False),
        ("npm --prefix web test", "npm test -- -t auth", "web", False),
        ("npm test in web", "npm --prefix web test", None, True),
        ("frontend tests with bun run test", "bun test", "frontend", False),
        ("frontend tests with bun test", "bun run test", "frontend", False),
        ("frontend tests with bun test", "bun test", "frontend", True),
        ("frontend tests with bun run test", "bun run test", "frontend", True),
    ],
)
def test_package_execution_scope_in_steps_saved_checks_and_retries(
    request_text, actual, folder, accepted
):
    step = _prose_step("Run " + request_text)
    record = _observe(step, actual, ToolContent(_JEST), workdir=folder)
    assert (not plan_verification.outstanding(step)) is accepted
    saved = LoopState(task="check", config=LoopConfig(), checks=[record]).to_json()
    step.checks = LoopState.from_json(saved).checks
    assert (not plan_verification.outstanding(step)) is accepted
    assert _permits_retry("run " + request_text, actual, folder) is accepted


def test_generic_container_recovery_requires_a_container():
    assert not _permits_retry("use the container", "pytest")
    assert _permits_retry("use the container", "docker compose exec api pytest")


@pytest.mark.parametrize(
    "explicit,folder,command,accepted",
    [
        (False, "web", "npm run test", True),
        (False, "web", "npm test -- -t auth", False),
        (False, "other", "npm test", False),
        (True, "web", "npm test", False),
        (True, None, "npm --prefix web test", True),
    ],
)
def test_generated_package_verification_respects_exact_requests(
    explicit, folder, command, accepted
):
    required = "npm --prefix web test"
    step = _draft(required, "Run " + required if explicit else "").steps[0]
    step.title = "Run tests"
    _observe(step, command, ToolContent(_JEST), workdir=folder)
    assert (not plan_verification.outstanding(step)) is accepted


@pytest.mark.parametrize(
    "command,alias",
    [
        ("pnpm --filter web test", "pnpm -F web run test"),
        ("pnpm run --filter=web test", "pnpm --filter web test"),
        ("pnpm -C web test", "pnpm --dir=web run test"),
        ("bun --cwd web test", "bun --cwd=web run test"),
        ("bun --cwd web run test", "bun run --cwd=web test"),
    ],
)
async def test_workspace_runner_must_execute_in_the_named_package(command, alias):
    title = "Run " + command
    assert await _prose_plan(title, []) == (PlanStatus.PAUSED, False)
    assert await _prose_plan(title, [alias], output=_JEST) == (PlanStatus.COMPLETED, True)
    wrong = alias.replace("web", "api")
    assert await _prose_plan(title, [wrong], output=_JEST) == (PlanStatus.PAUSED, True)
    assert _permits_retry("run " + command, alias)
    assert not _permits_retry("run " + command, wrong)
    assert not _permits_retry("run " + command, "pytest")
    assert not checks.test_scope(alias)["full"]


@pytest.mark.parametrize("manager,location", [("pnpm", "--filter web"), ("bun", "--cwd web")])
def test_launcher_location_is_distinct_from_a_forwarded_argument(manager, location):
    # Compare parsed scopes independently of the agent policy, which also
    # rejects a forwarded --cwd before it can become a check.
    selected = checks.test_scope(f"{manager} {location} run test")
    forwarded = checks.test_scope(f"{manager} run test {location}")
    assert selected["runner"] != forwarded["runner"]
    assert not checks.equivalent_test(selected, forwarded)


@pytest.mark.parametrize("script,proof", [("test", _JEST), ("run build", _PNPM_LAUNCHED)])
@pytest.mark.parametrize("flag", ["--filter web", "--filter=web", "-F web"])
def test_a_pnpm_filter_needs_execution_even_when_the_launcher_exits_zero(script, proof, flag):
    command = f"pnpm {flag} {script}"
    step = _prose_step("Check the changes")
    marker = 'No projects matched the filters in "/work"\n'
    for index, output in enumerate(["", marker, marker + proof]):
        result = _observe(step, command, ToolContent(output), call_id=str(index))
        assert result["summary_missing"] and not result["passed"]
        assert plan_verification.outstanding(step)
    assert _observe(step, command, ToolContent(proof), call_id="ok")["passed"]
    assert not plan_verification.outstanding(step)


@pytest.mark.parametrize(
    "passed,other,failed,status,clean",
    [
        (0, "1 skip", 0, "skipped", "incomplete"),
        (0, "1 todo", 0, "skipped", "incomplete"),
        (0, "1 skip", 1, "failed", "failed"),
        (1, "1 skip", 0, "passed", "passed"),
    ],
)
async def test_bun_discovery_total_is_not_an_execution_count(
    tmp_path, monkeypatch, passed, other, failed, status, clean
):
    output = (
        f"bun test v1.5.0\n\n {passed} pass\n {other}\n {failed} fail\n"
        f"Ran {passed + failed + 1} tests across 1 file. [8.00ms]"
    )
    step = _prose_step("Run the full test suite")
    record = _observe(step, "bun test", ToolContent(output))
    assert record["test_result"] == status
    assert (not plan_verification.outstanding(step)) == (status == "passed")
    assert record.get("reported_tests", 0) == passed
    assert _result("bun test", ToolContent(output))["test_result"] == status

    async def run(*args, **kwargs):
        return output, 0

    monkeypatch.setattr(published, "_export", lambda *args: None)
    monkeypatch.setattr(published, "_program_problem", lambda *args: "")
    monkeypatch.setattr(Sandbox, "exec_command", run)
    assert await published.clean_check(tmp_path, "a" * 40, "bun test", lambda: True) == clean


@pytest.mark.parametrize("change", ["different folder", "different command", "failed", "workspace"])
def test_repaired_npm_settings_cannot_hide_a_different_obligation(tmp_path, change):
    (tmp_path / "web").mkdir()
    config = tmp_path / ".npmrc"
    config.write_text("#" * 1_000_001)
    step = _prose_step("Check the changes")
    output = ToolFailure("failed", exit_code=1) if change == "failed" else ToolContent("")
    first = _observe(step, "npm test", output, root=tmp_path)
    assert not first["passed"]
    config.write_text("workspace=web" if change == "workspace" else "")
    retry = _observe(
        step,
        "npm t" if change == "different command" else "npm test",
        ToolContent(_JEST),
        root=tmp_path,
        workdir="web" if change == "different folder" else None,
        call_id="retry",
    )
    assert retry["passed"]
    assert plan_verification.outstanding(step)


def _npm_members(root, *names):
    (root / "package.json").write_text(json.dumps({"workspaces": names}))
    for name in names:
        (root / name).mkdir()
        (root / name / "package.json").write_text(json.dumps({"name": name}))


def _script_workspace(root):
    (root / "package.json").write_text('{"workspaces":["apps/*"]}')
    (root / "pnpm-workspace.yaml").write_text("packages:\n  - apps/*\n")
    for folder, name in (("ui", "@team/web"), ("api", "api")):
        path = root / "apps" / folder
        path.mkdir(parents=True)
        (path / "package.json").write_text(
            json.dumps(
                {"name": name, "scripts": {"build": "echo " + folder, "test": "node tests.js"}}
            )
        )
    return root / "apps/ui"


def test_implicit_member_uses_workspace_settings_and_member_shell_path(tmp_path):
    web = _script_workspace(tmp_path)
    (tmp_path / ".npmrc").write_text("script-shell=sh\n")
    (web / ".npmrc").write_text("script-shell=/bin/sh\n")
    shadow = web / "node_modules/.bin/sh"
    shadow.parent.mkdir(parents=True)
    shadow.write_text("exit 0")
    assert checks.npm_config("npm test", tmp_path, "apps/ui").unproven_shell
    assert checks.npm_config("npm test", tmp_path, "apps/ui/src").unproven_shell
    assert not checks.npm_config("npm test", tmp_path, "apps/api").unproven_shell


@pytest.mark.parametrize(
    "selector",
    ["--prefix apps/ui", "-C apps/ui", "--workspace @team/web", "-w apps/ui", "--workspaces"],
)
@pytest.mark.parametrize("setting", ["script-shell=sh\n", "script-shell=\n", ""])
@pytest.mark.parametrize("script,header", [("test", _TEST_LAUNCHED), ("run build", _LAUNCHED)])
def test_script_shell_is_checked_in_the_selected_package(
    tmp_path, selector, script, header, setting
):
    web = _script_workspace(tmp_path)
    for folder in (tmp_path, web):
        (folder / ".npmrc").write_text(setting)
    shadow = web / "node_modules/.bin/sh"
    shadow.parent.mkdir(parents=True)
    shadow.write_text("exit 0")
    cmd = f"npm {selector} {script} --if-present=false"
    call = ToolCall("x", "shell_exec", json.dumps({"command": cmd}))
    snapshot = checks.prepare_check(call, tmp_path)
    shadowed = os.name == "posix" or setting == "script-shell=sh\n"
    assert snapshot.config.unproven_shell is shadowed
    assert not checks.npm_config("npm -w api test", tmp_path).unproven_shell
    shadow.unlink()
    step = _prose_step("Check project")
    record = plan_verification.observe(step, call, ToolContent(header), tmp_path, prepared=snapshot)
    assert record["passed"] is not shadowed
    assert bool(record.get("summary_missing")) is shadowed
    assert _observe(step, cmd, ToolContent(header), root=tmp_path, call_id="retry")["passed"]
    assert not plan_verification.outstanding(step)


@pytest.mark.parametrize("name", ["test", "build"])
def test_bun_cwd_syntax_preserves_native_and_script_identity(name):
    import shlex
    from polyglot_ai.core.review import verification_adapters as adapters

    project = "bun --cwd web " + name
    explicit = "bun --cwd=web run " + name
    native = "bun --cwd=web " + name
    for command in (project, explicit, native):
        script = adapters.package_script(shlex.split(command))
        assert script.native is (command == native)
        assert adapters.package_script(list(script.canonical("bun"))) == script
    results = [_result(c, ToolContent(_JEST)) for c in (project, explicit, native)]
    assert results[0]["script_id"] == results[1]["script_id"] != results[2]["script_id"]
    if name == "test":
        for needed, actual in [(native, project), (project, native)]:
            assert not _permits_retry("run " + needed, actual)
            step = _prose_step("Run " + needed)
            _observe(step, actual, ToolContent(_JEST))
            assert plan_verification.outstanding(step)
        assert checks.requires_summary(project)
        assert not checks.requires_summary(native)


@pytest.mark.parametrize("selector", ["web", "@team/web", "./apps/ui"])
@pytest.mark.parametrize("args", ["", " --production", " -- 'two words'"])
async def test_pnpm_command_evidence_matches_manifest_at_dispatch(
    tmp_path, monkeypatch, selector, args
):
    from polyglot_ai.core.ai.tools.shell_tools import shell_exec

    web = _script_workspace(tmp_path)
    command = f"pnpm --filter {selector} run build{args}"
    call = ToolCall("x", "shell_exec", json.dumps({"command": command}))
    prepared = checks.prepare_check(call, tmp_path)

    async def run(*unused, **kwargs):
        (web / "package.json").write_text('{"scripts":{"build":"echo changed"}}')
        return _bounded_output(
            ("x\n" * 3500 + "$ echo ui" + args + "\n" + "y\n" * 3500).encode()
        ), 0

    monkeypatch.setattr(Sandbox, "exec_command", run)
    output = await shell_exec(Sandbox(tmp_path), {"command": command})
    assert "echo ui" not in output
    step = _prose_step("Build")
    result = plan_verification.observe(step, call, output, tmp_path, prepared=prepared)
    assert result["passed"]
    loop = checks.checks_run(
        [Message("assistant", tool_calls=[call]), Message("tool", output, tool_call_id="x")],
        root=tmp_path,
        resolved={"x": prepared},
    )[0]
    assert loop["passed"]
    assert "echo ui" not in repr(output.runner_results)
    assert not _observe(step, command, output, root=tmp_path, call_id="retry")["passed"]


@pytest.mark.parametrize(
    "command,output",
    [
        ("pnpm --filter web run build", "$ echo before\n$ echo after"),
        ("pnpm --filter web run build", "$ echo api"),
        ("pnpm --filter web run build", "$ echo ui --production"),
        ("pnpm --filter web run build", "No projects matched the filters\n$ echo ui"),
        ("pnpm --filter web run build", ToolFailure("$ echo ui", 1)),
        ("pnpm --filter web test", "$ node tests.js"),
        ("pnpm --filter missing run build", "$ echo ui"),
        ("docker compose exec web pnpm --filter web run build", "$ echo ui"),
        ("bun run --if-present build", "$ echo ui"),
    ],
)
def test_unrelated_command_text_cannot_verify_a_package(tmp_path, command, output):
    _script_workspace(tmp_path)
    if type(output) is str:
        output = ToolContent(output)
    result = _observe(_prose_step("Build"), command, output, root=tmp_path)
    assert not result["passed"]


@pytest.mark.parametrize("problem", ["excluded", "ambiguous", "malformed", "escaping", "oversize"])
def test_uncertain_filter_cannot_use_pnpm_command_only(tmp_path, problem):
    _script_workspace(tmp_path)
    workspace = tmp_path / "pnpm-workspace.yaml"
    if problem == "ambiguous":
        (tmp_path / "apps/api/package.json").write_text('{"name":"@other/web"}')
    else:
        workspace.write_text(
            {
                "excluded": "packages: ['apps/*', '!apps/ui']",
                "malformed": "packages: [",
                "escaping": "packages: ['apps/*', '../other']",
                "oversize": "packages: ['apps/*']\n#" + "a" * 1_000_000,
            }[problem]
        )
    command = "pnpm --filter web run build"
    result = _observe(_prose_step("Build"), command, ToolContent("$ echo ui"), root=tmp_path)
    assert result["summary_missing"] and not result["passed"]


@pytest.mark.parametrize(
    "command,output,expected",
    [
        ("pnpm --filter web run build", "$ echo ui", "passed"),
        ("pnpm --filter web run build", "$ echo api", "incomplete"),
        ("pnpm --filter missing run build", "$ echo ui", "incomplete"),
        ("npm --prefix apps/ui test", _TEST_LAUNCHED, "incomplete"),
    ],
)
async def test_clean_copy_uses_exported_package_evidence(
    tmp_path, monkeypatch, command, output, expected
):
    def export(project, sha, folder):
        web = _script_workspace(folder)
        (web / ".npmrc").write_text("script-shell=sh\n")
        shadow = web / "node_modules/.bin/sh"
        shadow.parent.mkdir(parents=True)
        shadow.write_text("exit 0")

    async def run(*args, **kwargs):
        return output, 0

    monkeypatch.setattr(published, "_export", export)
    monkeypatch.setattr(published, "_program_problem", lambda *args: "")
    monkeypatch.setattr(Sandbox, "exec_command", run)
    assert await published.clean_check(tmp_path, "a" * 40, command, lambda: True) == expected


@pytest.mark.parametrize(
    "lead,named",
    [
        ("use the frontend container", True),
        ("use the frontend container to run npm test", True),
        ("run tests in the frontend container with npm test", True),
        ("run tests within the frontend service using npm test", True),
        ("use the container to run npm test", False),
        ("retry in Docker using npm test", False),
        ("run npm test using the container", False),
    ],
)
def test_recovery_respects_the_location_before_the_runner(lead, named):
    assert not _permits_retry(lead, "npm test")
    assert not _permits_retry(lead, "npm test", "frontend")
    assert _permits_retry(lead, "docker compose exec frontend npm test")
    assert _permits_retry(lead, "docker compose exec api npm test") is not named


@pytest.mark.parametrize(
    "command,workdir,allowed",
    [
        ("npm test", "web", True),
        ("npm test", "api", False),
        ("docker compose exec web npm test", None, False),
        ("docker compose exec api npm test", None, False),
    ],
)
def test_recovery_and_completion_agree_on_host_prefix_after_resume(command, workdir, allowed):
    from polyglot_ai.core.sandbox import SandboxBlocked

    required = "npm --prefix web test"
    for error in (CommandStartError("missing", 1), SandboxBlocked("blocked", 1)):
        step = _prose_step("Run " + required)
        old = _observe(step, required, error)
        saved = LoopState(task="verify", config=LoopConfig(), checks=[old]).to_json()
        step.checks = LoopState.from_json(saved).checks
        run = _observe(step, command, ToolContent(_JEST), workdir=workdir, call_id="retry")
        assert checks.matches_test_scope(run["test_scope"], command=required) is allowed
        assert (len(step.checks) == 1) is allowed
        assert (not plan_verification.outstanding(step)) is allowed


@pytest.mark.parametrize(
    "flags",
    [
        "--workspaces",
        "-w api -w @team/web",
        "-w apps",
        "--workspace=./apps",
        "--workspace apps/ui --include-workspace-root",
    ],
)
def test_one_workspace_result_cannot_cover_a_shadowed_sibling(tmp_path, flags):
    web = _script_workspace(tmp_path)
    (tmp_path / ".npmrc").write_text("script-shell=sh\n")
    shadow = web / "node_modules/.bin/sh"
    shadow.parent.mkdir(parents=True)
    shadow.write_text("exit 0")
    output = ToolContent(
        "> api@1.0.0 test\n> node tests.js\n" + _JEST + "\n> @team/web@1.0.0 test\n> node tests.js"
    )
    command = f"npm {flags} test"
    step = _prose_step("Run tests")
    mixed = _observe(step, command, output, root=tmp_path)
    assert not mixed["passed"] and mixed["summary_missing"]
    assert "reported_tests" not in mixed
    assert _observe(step, "npm -w api test", ToolContent(_JEST), root=tmp_path, call_id="api")[
        "passed"
    ]
    assert plan_verification.outstanding(step)
    failed = _observe(step, command, _FAILED, root=tmp_path, call_id="failed")
    assert failed["test_result"] == "failed"
    shadow.unlink()
    assert _observe(step, command, output, root=tmp_path, call_id="both")["passed"]
    assert not plan_verification.outstanding(step)


@pytest.mark.parametrize(
    "selector", ["-w apps", "--workspace=./apps", "-w apps/", "-w apps -w api"]
)
def test_npm_parent_workspace_checks_each_selected_shell(tmp_path, selector):
    web = _script_workspace(tmp_path)
    (tmp_path / ".npmrc").write_text("script-shell=sh\n")
    command = f"npm {selector} run build"
    config = checks.npm_config(command, tmp_path)
    assert config.multiple_packages and not config.unproven_shell
    step = _prose_step("Build workspace")
    assert _observe(step, command, ToolContent(_LAUNCHED), root=tmp_path)["passed"]
    shadow = web / "node_modules/.bin/sh"
    shadow.parent.mkdir(parents=True)
    shadow.write_text("exit 0")
    assert checks.npm_config(command, tmp_path).unproven_shell
    assert not _observe(step, command, ToolContent(_LAUNCHED), root=tmp_path, call_id="b")["passed"]


def test_npm_parent_selector_uses_directory_boundaries_and_deduplicates(tmp_path):
    _script_workspace(tmp_path)
    (tmp_path / "package.json").write_text('{"workspaces":["apps/*","apps-old/*"]}')
    other = tmp_path / "apps-old" / "other"
    (other / "node_modules/.bin").mkdir(parents=True)
    (other / "package.json").write_text('{"name":"other"}')
    (other / "node_modules/.bin/sh").write_text("exit 0")
    (tmp_path / ".npmrc").write_text("workspace=apps\nscript-shell=sh\n")
    config = checks.npm_config("npm test", tmp_path)
    assert config.multiple_packages and not config.unproven_shell
    exact = checks.npm_config("npm -w @team/web -w ./apps/ui test", tmp_path)
    assert not exact.multiple_packages and not exact.unproven_shell


@pytest.mark.parametrize("option", ["--filter web", "--filter=web", "-F web", "--dir apps/ui"])
async def test_pnpm_shorthand_location_is_version_dependent(option):
    shorthand = "pnpm test " + option
    explicit = "pnpm run test " + option
    assert checks.requires_summary(shorthand)
    assert not checks.requires_summary(explicit)
    assert not checks.equivalent_test(checks.test_scope(shorthand), checks.test_scope(explicit))
    for named, other in [(shorthand, explicit), (explicit, shorthand)]:
        assert not _permits_retry("run " + named, other)
        assert _permits_retry("run " + named, named)
        assert await _prose_plan("Run " + named, [other], output=_JEST) == (PlanStatus.PAUSED, True)
        assert await _prose_plan("Run " + named, [named], output=_JEST) == (
            PlanStatus.COMPLETED,
            True,
        )
    step = _prose_step("Run tests")
    quiet = _observe(step, shorthand, ToolContent(""))
    assert not quiet["passed"] and quiet["summary_missing"]
    root_run = _observe(step, explicit, ToolContent(_JEST), call_id="root")
    assert quiet["script_id"] != root_run["script_id"]
    assert plan_verification.outstanding(step)
    _observe(step, shorthand, ToolContent(_JEST), call_id="rerun")
    assert not plan_verification.outstanding(step)


def test_pnpm_trailing_directory_shortcut_keeps_the_existing_dispatch_guard():
    shorthand = "pnpm test -C apps/ui"
    explicit = "pnpm run test -C apps/ui"
    assert checks.requires_summary(shorthand)
    assert not checks.equivalent_test(checks.test_scope(shorthand), checks.test_scope(explicit))
    assert not checks.is_check(shorthand)
    assert not checks.is_check(explicit)


@pytest.mark.parametrize("tail", ["", " -- --filter web", " --reporter dot"])
def test_pnpm_unambiguous_aliases_still_match(tail):
    # Only the forms proven to dispatch alike are aliases. pnpm drops the
    # "--" that "run" hands on, and may take an option such as --reporter.
    assert _permits_retry("run pnpm test" + tail, "pnpm run test" + tail) is (tail == "")
    assert _permits_retry("run pnpm test" + tail, "pnpm test" + tail)
    assert not checks.requires_summary("pnpm test" + tail)


@pytest.mark.parametrize(
    "prefix",
    [
        "docker compose exec -T frontend",
        "docker-compose -p Demo exec -w /app frontend",
        "docker compose -f ci.yml run --rm frontend",
        "env COMPOSE_FILE=ci.yml docker compose exec frontend",
    ],
)
async def test_literal_compose_requirement_preserves_the_whole_launch(prefix):
    command = prefix + " npm test"
    title = "Run " + command
    assert await _prose_plan(title, []) == (PlanStatus.PAUSED, False)
    assert await _prose_plan(title, [command], output=_JEST) == (PlanStatus.COMPLETED, True)
    assert plan_verification.matches_retry(
        title, [checks.test_scope(command)], followup="I'll run " + command + "."
    )
    step = _prose_step("Check application")
    step.description = "Execute `" + command + "`"
    assert plan_verification.outstanding(step)
    for wrong in (
        "npm test",
        command.replace("frontend", "backend"),
        "docker compose -p other exec frontend npm test",
    ):
        assert await _prose_plan(title, [wrong], output=_JEST) == (PlanStatus.PAUSED, True)
        assert not _permits_retry("run " + command, wrong)
        assert not plan_verification.matches_retry(title, [checks.test_scope(wrong)])
    _observe(step, command, ToolContent(_JEST))
    assert not plan_verification.outstanding(step)


@pytest.mark.parametrize(
    "announcement,second,allowed",
    [
        ("use the frontend container to run npm test", "npm test", False),
        ("use the frontend container to run npm test", "docker compose exec api npm test", False),
        ("run npm test in the frontend container", "npm test", False),
        ("run docker compose exec frontend npm test", "docker compose exec api npm test", False),
        (
            "use the frontend container to run npm test and pytest",
            "docker compose exec frontend pytest",
            True,
        ),
        (
            "run npm test in the frontend container and pytest in the api container",
            "docker compose exec api pytest",
            True,
        ),
        (
            "run npm test in the frontend container and pytest in the api container",
            "docker compose exec frontend pytest",
            False,
        ),
    ],
)
async def test_recovery_accounts_for_the_entire_proposed_batch(announcement, second, allowed):
    plan = _draft("npm test")
    step = plan.steps[0]
    step.title, step.verification = "Run tests", None
    turn = _shell_turn("docker compose exec frontend npm test")
    turn[0].delta_content = f"I can't run tests locally. I'll {announcement}."
    other = _shell_turn(second)[0].tool_calls[0]
    turn[0].tool_calls.append(dict(other, id="second", index=1))
    registry = CheckRegistry([ToolContent(_JEST), ToolContent("3 passed")])
    await _executor(FakeProvider([turn, _text_turn("STATUS: completed")]), registry).execute(plan)
    assert len(registry.executed) == (2 if allowed else 0)
    assert plan.status == (PlanStatus.COMPLETED if allowed else PlanStatus.PAUSED)


# --- Uncertain coverage, equivalent workloads and one reading of location ---
# Measured with npm 10.9.8: "-w apps//" and "-w apps" each run every package
# below apps, for "apps/*" and for "apps/{api,web}" declarations alike.
def _two_apps(root, pattern, *, shadow=True):
    (root / "package.json").write_text(json.dumps({"name": "root", "workspaces": [pattern]}))
    for name in ("api", "web"):
        (root / "apps" / name).mkdir(parents=True)
        (root / "apps" / name / "package.json").write_text(json.dumps({"name": name}))
    if shadow:
        # A package-local "sh" means web's script may never really start.
        (root / "apps/web/node_modules/.bin").mkdir(parents=True)
        (root / "apps/web/node_modules/.bin/sh").write_text("exit 0")


@pytest.mark.parametrize("pattern", ["apps/*", "apps/{api,web}", "{apps,libs}/*"])
@pytest.mark.parametrize("selector", ["apps//", "apps", "./apps/", "apps/", "./apps//"])
def test_a_folder_selector_reaches_every_package_below_it(tmp_path, pattern, selector):
    _two_apps(tmp_path, pattern)
    # The fixture shadows sh. Select it explicitly even on hosts where
    # npm's default shell would never look for this executable.
    (tmp_path / ".npmrc").write_text("script-shell=sh\n")
    command = f"npm -w {selector} test"
    config = checks.npm_config(command, tmp_path)
    assert config.multiple_packages and config.unproven_shell
    step = _prose_step("Add feature")
    # One package's summary cannot vouch for the other.
    record = _observe(step, command, ToolContent(_JEST), root=tmp_path)
    assert record["summary_missing"] and not record["passed"]
    assert plan_verification.outstanding(step)
    assert not record["test_scope"]["full"]
    # Another selection passing does not settle it.
    _observe(step, "npm -w apps/api test", ToolContent(_JEST), root=tmp_path, call_id="b")
    assert plan_verification.outstanding(step)


@pytest.mark.parametrize("pattern", ["apps/*", "apps/{api,web}"])
@pytest.mark.parametrize("selector", ["apps/api", "apps/api/", "./apps/api", "apps//api", "api"])
def test_an_exact_selector_is_still_one_package(tmp_path, pattern, selector):
    _two_apps(tmp_path, pattern)
    config = checks.npm_config(f"npm -w {selector} test", tmp_path)
    assert not config.multiple_packages and not config.unproven_shell
    step = _prose_step("Add feature")
    assert _observe(step, f"npm -w {selector} test", ToolContent(_JEST), root=tmp_path)["passed"]
    assert not plan_verification.outstanding(step)


def test_workspace_declarations_that_cannot_be_listed_may_hide_packages(tmp_path):
    _two_apps(tmp_path, "apps/{1..3}", shadow=False)
    for selector in ("apps", "apps/api", "api"):
        config = checks.npm_config(f"npm -w {selector} test", tmp_path)
        assert config.multiple_packages and config.unproven_shell
        record = _observe(
            _prose_step("Add feature"), f"npm -w {selector} test", ToolContent(_JEST), root=tmp_path
        )
        assert record["summary_missing"]
    # With every package listed, a selector matching none makes npm fail.
    (tmp_path / "package.json").write_text('{"workspaces":["apps/*"]}')
    assert not checks.npm_config("npm -w nothing test", tmp_path).multiple_packages
    # No selection, no workspace question.
    assert not checks.npm_config("npm test", tmp_path).multiple_packages


def test_unreadable_workspace_blocks_aggregate_results_even_with_an_absolute_shell(tmp_path):
    _two_apps(tmp_path, "apps/*", shadow=False)
    (tmp_path / ".npmrc").write_text("script-shell=C:/Windows/System32/cmd.exe\n")
    manifest = tmp_path / "package.json"
    original = manifest.read_text()
    command = "npm -w apps test"
    step = _prose_step("Run tests")
    manifest.write_text('{"workspaces":')
    config = checks.npm_config(command, tmp_path)
    assert config.multiple_packages and config.unproven_shell
    attempt = _observe(step, command, ToolContent(_JEST), root=tmp_path)
    assert attempt["summary_missing"] and not attempt["passed"]
    assert plan_verification.outstanding(step)
    manifest.write_text(original)
    config = checks.npm_config(command, tmp_path)
    assert config.multiple_packages and not config.unproven_shell
    retry = _observe(step, command, ToolContent(_JEST), root=tmp_path, call_id="retry")
    assert retry["passed"] and not plan_verification.outstanding(step)


def test_brace_lists_are_spelled_out_and_bounded():
    from polyglot_ai.core.review import npm_settings

    read = npm_settings.workspace_patterns
    assert read({"workspaces": ["apps/{api,web}", "!apps/{old,tmp}"]}) == [
        "apps/api",
        "apps/web",
        "!apps/old",
        "!apps/tmp",
    ]
    assert read({"workspaces": ["{a,b}/{c,d}"]}) == ["a/c", "a/d", "b/c", "b/d"]
    assert set(read({"workspaces": ["{a,{b,c}}"]})) == {"a", "b", "c"}
    for unreadable in ("{1..3}", "{a}", "a/{b,c", "{a,{b}}"):
        assert read({"workspaces": [unreadable]}) == [unreadable]
    with pytest.raises(ValueError):
        read({"workspaces": ["/".join(["{a,b,c,d}"] * 8)]})


# Measured with pnpm 9.15.4: "pnpm test -r" runs the workspace's tests,
# "pnpm run test -r" runs the root's and hands "-r" to the script.
_PNPM_SCOPES = ["-r", "--recursive", "-w", "--workspace-root", "-rw", "--parallel"]
_PNPM_SCOPES += ["--include-workspace-root", "--workspace-concurrency=1", "--no-sequential"]


@pytest.mark.parametrize("option", _PNPM_SCOPES)
@pytest.mark.parametrize("script", ["test", "test:unit"])
def test_pnpm_shorthand_and_run_are_not_one_workload(option, script):
    short, explicit = f"pnpm {script} {option}", f"pnpm run {script} {option}"
    first, second = _result(short, ToolContent(_JEST)), _result(explicit, ToolContent(_JEST))
    assert first["script_id"] != second["script_id"]
    assert first["test_scope"]["targets"] != second["test_scope"]["targets"]
    assert not first["test_scope"]["full"] and not second["test_scope"]["full"]
    for named, ran in ((short, explicit), (explicit, short)):
        step = _prose_step("Run " + named)
        _observe(step, ran, ToolContent(_JEST))
        assert plan_verification.outstanding(step)
        _observe(step, named, ToolContent(_JEST), call_id="same")
        assert not plan_verification.outstanding(step)
        # A failure of one is not cleared by the other passing.
        step = _prose_step("Add feature")
        _observe(step, named, ToolFailure("Tests: 1 failed, 1 total", exit_code=1))
        _observe(step, ran, ToolContent(_JEST), call_id="other")
        assert plan_verification.outstanding(step)
    # Neither is the plain script, and neither is the whole suite.
    plain = _result(f"pnpm {script}", ToolContent(_JEST))
    assert plain["script_id"] not in (first["script_id"], second["script_id"])
    step = _prose_step("Run the full test suite")
    _observe(step, short, ToolContent(_JEST))
    assert plan_verification.outstanding(step)


def test_pnpm_forms_without_a_scope_option_stay_equivalent():
    for script, full in (("test", True), ("test:unit", False)):
        short = _result(f"pnpm {script}", ToolContent(_JEST))
        explicit = _result(f"pnpm run {script}", ToolContent(_JEST))
        assert short["script_id"] == explicit["script_id"]
        assert short["test_scope"]["targets"] == explicit["test_scope"]["targets"]
        assert short["test_scope"]["full"] is full
        step = _prose_step(f"Run pnpm {script}")
        _observe(step, f"pnpm run {script}", ToolContent(_JEST))
        assert not plan_verification.outstanding(step)
    # After "--" the word is the script's in both spellings.
    assert (
        _result("pnpm test -- -r", ToolContent(_JEST))["script_id"]
        != _result("pnpm test -r", ToolContent(_JEST))["script_id"]
    )
    # A leading scope option is still not guessed past.
    for unknown in ("pnpm -r test", "pnpm -w run test", "pnpm --recursive test"):
        assert not checks.is_check(unknown)


_PYTEST_OK, _PHPUNIT_OK = "3 passed in 0.1s", "OK (3 tests, 3 assertions)"
_PATH_COMMANDS = [
    ("docker compose exec api .venv/bin/pytest", _PYTEST_OK),
    ("docker compose exec api ./vendor/bin/phpunit", _PHPUNIT_OK),
    ("docker compose exec api vendor/bin/pest", _PHPUNIT_OK),
    ("docker compose exec web ./node_modules/.bin/jest", _JEST),
    ("docker compose exec api python manage.py test", "Ran 3 tests in 0.1s\n\nOK"),
    ("docker compose exec api .venv/bin/python -m pytest", _PYTEST_OK),
    (".venv/bin/pytest", _PYTEST_OK),
    ("./vendor/bin/phpunit", _PHPUNIT_OK),
    (".venv/bin/python -m pytest tests/api", _PYTEST_OK),
    ("./node_modules/.bin/vitest run", _JEST),
]


@pytest.mark.parametrize("command,output", _PATH_COMMANDS)
@pytest.mark.parametrize("wrap", ["Run {}", "Run `{}`", "Run {}.", "Execute {}"])
async def test_a_runner_written_with_its_folder_is_still_required(command, output, wrap):
    title = wrap.format(command)
    # Nothing ran: the step cannot finish.
    assert plan_verification.outstanding(_prose_step(title))
    assert await _prose_plan(title, []) == (PlanStatus.PAUSED, False)
    step = _prose_step(title)
    _observe(step, command, ToolContent(output))
    assert not plan_verification.outstanding(step)
    if command.startswith("docker compose exec"):
        # The same runner in another service is another run.
        service = command.split()[3]
        other = command.replace(f" {service} ", " other ", 1)
        step = _prose_step(title)
        _observe(step, other, ToolContent(output))
        assert plan_verification.outstanding(step)
    step = _prose_step(title)
    _observe(step, "go test ./...", ToolContent("ok  \tpkg\t0.1s"))
    assert plan_verification.outstanding(step)


@pytest.mark.parametrize(
    "title",
    [
        "Run docker compose up -d",
        "Run the migration script for billing",
        "Run ruff check .",
        "Run npm run build",
        "Update .venv/bin/pytest wrapper docs",
        "Document how to run ./vendor/bin/phpunit",
        "Run ./scripts/deploy.sh --dry-run",
    ],
)
def test_steps_that_are_not_test_commands_stay_free_of_test_requirements(title):
    assert not plan_verification.outstanding(_prose_step(title))


def test_a_test_command_the_engine_cannot_run_as_a_check_asks_instead_of_passing():
    # "./manage.py test" names a test run, but no executed command is
    # recorded for it. The step waits for a decision; it never just completes.
    for title in ("Run docker compose exec api ./manage.py test", "Run ./manage.py test"):
        assert plan_verification.outstanding(_prose_step(title))


def test_a_runner_folder_keeps_its_case_and_stays_one_word():
    request, named = plan_verification._request, plan_verification._NAMED
    for text, command in [
        ("docker compose exec api .venv/bin/pytest tests/api", None),
        ("Tools/Bin/pytest -k Auth", None),
        ("./vendor/bin/phpunit --filter Login", None),
    ]:
        match = named.match(text)
        assert match and match.end() <= len(text)
        assert request(text, match) == (command or text)


# The service a step names is kept however the phrase is ordered.
_SERVICE_WORDING = [
    "in Docker Compose service frontend.",
    "in the Compose service frontend",
    "in compose service `frontend`",
    "in the docker compose service named frontend",
    "in the container called frontend",
    "in service frontend",
    "in the frontend container.",
    "in the frontend service",
    "inside the Docker Compose frontend service",
    "within the `frontend` container",
    "in the docker-compose frontend container",
    "using the frontend container",
]


@pytest.mark.parametrize("wording", _SERVICE_WORDING)
@pytest.mark.parametrize("runner", ["npm test", "pytest"])
def test_a_named_compose_service_is_required_however_it_is_worded(wording, runner):
    title = f"Run {runner} {wording}"
    output = _JEST if runner == "npm test" else _PYTEST_OK
    for service, done in (("backend", False), ("frontend", True)):
        step = _prose_step(title)
        _observe(step, f"docker compose exec {service} {runner}", ToolContent(output))
        assert (not plan_verification.outstanding(step)) is done
    # On the host is not in the service either.
    step = _prose_step(title)
    _observe(step, runner, ToolContent(output), workdir="frontend")
    assert plan_verification.outstanding(step)


@pytest.mark.parametrize(
    "wording",
    [
        "in Docker",
        "in a container",
        "in the container.",
        "inside docker compose",
        "in a docker container",
    ],
)
def test_an_unnamed_container_accepts_any_service_but_not_the_host(wording):
    title = f"Run pytest {wording}"
    step = _prose_step(title)
    _observe(step, "pytest", ToolContent(_PYTEST_OK))
    assert plan_verification.outstanding(step)
    _observe(step, "docker compose exec api pytest", ToolContent(_PYTEST_OK), call_id="b")
    assert not plan_verification.outstanding(step)


def _recovery(followup, *calls):
    from polyglot_ai.core.ai.plan_executor import _step_outcome
    from polyglot_ai.core.ai.plan_models import PlanStepStatus

    proposed = [
        ToolCall(
            f"c{number}",
            "shell_exec",
            json.dumps({"command": command, **({"workdir": workdir} if workdir else {})}),
        )
        for number, (command, workdir) in enumerate(calls)
    ]
    retry = plan_verification.retry_commands(proposed, None)
    outcome = _step_outcome(
        "I can't run tests locally. " + followup, has_calls=True, test_retry=retry
    )
    return outcome == PlanStepStatus.COMPLETED


@pytest.mark.parametrize(
    "followup",
    [
        "I'll retry in frontend.",
        "I'll rerun them in frontend.",
        "I will run the tests in the frontend folder.",
        "I'll try again from frontend.",
        "I'll retry in `frontend`.",
    ],
)
def test_an_unnamed_retry_must_happen_where_it_was_announced(followup):
    here, there, root = ("npm test", "frontend"), ("npm test", "backend"), ("npm test", None)
    assert _recovery(followup, here)
    assert not _recovery(followup, there)
    assert not _recovery(followup, root)
    # One call in the right place cannot carry a second one elsewhere.
    assert not _recovery(followup, here, there)
    assert not _recovery(followup, there, here)
    assert _recovery(followup, here, ("npm run test:unit", "frontend"))


@pytest.mark.parametrize(
    "followup",
    [
        "I'll retry.",
        "I'll retry in parallel.",
        "I'll retry in a moment.",
        "I'll retry in 5 minutes.",
        "I'll retry in isolation.",
        "I'll run them in order.",
    ],
)
def test_words_that_are_not_a_place_do_not_restrict_a_retry(followup):
    assert _recovery(followup, ("npm test", "frontend"))
    assert _recovery(followup, ("npm test", "frontend"), ("npm test", "backend"))


def test_an_unnamed_container_retry_keeps_its_service():
    assert _recovery(
        "I'll retry in the frontend container.", ("docker compose exec frontend npm test", None)
    )
    assert not _recovery(
        "I'll retry in the frontend container.", ("docker compose exec backend npm test", None)
    )
    assert not _recovery(
        "I'll retry in Docker Compose service frontend.",
        ("docker compose exec backend npm test", None),
    )
    assert _recovery(
        "I'll retry in Docker Compose service frontend.",
        ("docker compose exec frontend npm test", None),
    )
    assert _recovery("I'll retry in Docker.", ("docker compose exec backend npm test", None))
    assert not _recovery("I'll retry in Docker.", ("npm test", "backend"))


# --- Literal commands, uncertain dispatch and one location reader -----------
_PLAYWRIGHT_OK = "  3 passed (4.1s)"
_LITERAL_TESTS = [
    ("uv run pytest", _PYTEST_OK),
    ("poetry run pytest", _PYTEST_OK),
    ("pipenv run pytest", _PYTEST_OK),
    ("uv run pytest -q", _PYTEST_OK),
    ("uv run docker compose exec api pytest", _PYTEST_OK),
    ("npx playwright test", _PLAYWRIGHT_OK),
    ("docker compose exec frontend npx playwright test", _PLAYWRIGHT_OK),
    ("make test", _PYTEST_OK),
]


@pytest.mark.parametrize("command,output", _LITERAL_TESTS)
@pytest.mark.parametrize("wrap", ["Run {}", "Run `{}`", "Run {}.", "Rerun {}"])
async def test_a_literal_test_command_is_required_whatever_its_punctuation(command, output, wrap):
    title = wrap.format(command)
    assert plan_verification.outstanding(_prose_step(title))
    assert await _prose_plan(title, []) == (PlanStatus.PAUSED, False)
    step = _prose_step(title)
    _observe(step, command, ToolContent(output))
    assert not plan_verification.outstanding(step)
    # A failed run, or another runner passing, leaves it owed.
    step = _prose_step(title)
    _observe(step, command, ToolFailure("boom", exit_code=1))
    assert plan_verification.outstanding(step)
    step = _prose_step(title)
    _observe(step, "go test ./...", ToolContent("ok  \tpkg\t0.1s"))
    assert plan_verification.outstanding(step)


def test_a_literal_browser_run_must_be_that_command():
    title = "Run docker compose exec frontend npx playwright test"
    for other in ("docker compose exec backend npx playwright test", "npx playwright test"):
        step = _prose_step(title)
        _observe(step, other, ToolContent(_PLAYWRIGHT_OK))
        assert plan_verification.outstanding(step)


@pytest.mark.parametrize(
    "title",
    [
        "Run hatch run docs",
        "Run uv sync",
        "Run poetry install",
        "Run uv run ruff check",
        "Run ruff check",
        "Run go vet",
        "Run npm install",
        "Run the linter",
        "Run the migration script",
        "Run docker compose up",
        "Run database migrations for billing",
    ],
)
def test_literal_commands_that_are_not_tests_add_no_test_requirement(title):
    assert not plan_verification.outstanding(_prose_step(title))


# Measured with pnpm 9.15.4: "pnpm test -rs" runs the workspace's tests and
# "pnpm run test -rs" the root script; "pnpm run test -- x" hands the script
# an extra "--" that "pnpm test -- x" drops.
_PNPM_UNCERTAIN = ["-rs", "-sr", "-- --test-name-pattern=one", "-- a.test.js", "--coverage"]
_PNPM_UNCERTAIN += ["--reporter dot", "-s", "--watch"]


@pytest.mark.parametrize("tail", _PNPM_UNCERTAIN)
@pytest.mark.parametrize("script", ["test", "test:unit"])
def test_pnpm_dispatch_identity_is_kept_when_argument_handling_is_uncertain(tail, script):
    short, explicit = f"pnpm {script} {tail}", f"pnpm run {script} {tail}"
    first, second = _result(short, ToolContent(_JEST)), _result(explicit, ToolContent(_JEST))
    assert first["passed"] and second["passed"]
    assert first["script_id"] != second["script_id"]
    assert first["test_scope"]["targets"] != second["test_scope"]["targets"]
    for named, ran in ((short, explicit), (explicit, short)):
        step = _prose_step("Run " + named)
        _observe(step, ran, ToolContent(_JEST))
        assert plan_verification.outstanding(step)
        _observe(step, named, ToolContent(_JEST), call_id="same")
        assert not plan_verification.outstanding(step)
        step = _prose_step("Add feature")
        _observe(step, named, ToolFailure("Tests: 1 failed, 1 total", exit_code=1))
        _observe(step, ran, ToolContent(_JEST), call_id="other")
        assert plan_verification.outstanding(step)
    step = _prose_step("Run the full test suite")
    _observe(step, short, ToolContent(_JEST))
    assert plan_verification.outstanding(step)


@pytest.mark.parametrize("tail", ["", " a.test.js", " src/api"])
@pytest.mark.parametrize("script", ["test", "test:unit"])
def test_proven_pnpm_aliases_stay_equivalent(tail, script):
    short, explicit = f"pnpm {script}{tail}", f"pnpm run {script}{tail}"
    first, second = _result(short, ToolContent(_JEST)), _result(explicit, ToolContent(_JEST))
    assert first["script_id"] == second["script_id"]
    assert first["test_scope"]["targets"] == second["test_scope"]["targets"]
    step = _prose_step("Run " + short)
    _observe(step, explicit, ToolContent(_JEST))
    assert not plan_verification.outstanding(step)
    # The evidence needed is unchanged by the identity rule.
    assert not checks.requires_summary(short) and not checks.requires_summary(explicit)
    assert not checks.requires_summary(f"pnpm {script} --coverage")
    # pnpm's own options before the script are the launcher's in both spellings.
    assert (
        _result(f"pnpm -s {script}", ToolContent(_JEST))["script_id"]
        == _result(f"pnpm run -s {script}", ToolContent(_JEST))["script_id"]
    )


@pytest.mark.parametrize("problem", ["oversized", "too many", "invalid", "not an object", "link"])
@pytest.mark.parametrize("selector", ["apps", "apps/api", "api"])
def test_a_workspace_manifest_that_cannot_be_read_may_hide_packages(tmp_path, problem, selector):
    _two_apps(tmp_path, "apps/*")
    manifest = tmp_path / "package.json"
    if problem == "oversized":
        manifest.write_text(json.dumps({"workspaces": ["apps/*"], "pad": "x" * 1_000_001}))
    elif problem == "too many":
        manifest.write_text(json.dumps({"workspaces": ["apps/*", *[f"p{n}" for n in range(1024)]]}))
    elif problem == "invalid":
        manifest.write_text('{"workspaces": ["apps/*"')
    elif problem == "not an object":
        manifest.write_text('["apps/*"]')
    else:
        real = tmp_path / "real.json"
        real.write_text(manifest.read_text())
        manifest.unlink()
        manifest.symlink_to(real)
    command = f"npm -w {selector} test"
    assert checks.npm_config(command, tmp_path).multiple_packages
    step = _prose_step("Add feature")
    record = _observe(step, command, ToolContent(_JEST), root=tmp_path)
    # One package's summary cannot vouch for one that may have been skipped.
    assert record["summary_missing"] and not record["passed"]
    assert plan_verification.outstanding(step)


def test_workspace_limits_are_unchanged_and_a_missing_manifest_is_not_many(tmp_path):
    from polyglot_ai.core.review import npm_settings

    with pytest.raises(ValueError):
        npm_settings.workspace_patterns({"workspaces": [f"p{n}" for n in range(1025)]})
    assert len(npm_settings.workspace_patterns({"workspaces": ["p"] * 1024})) == 1024
    # No manifest, no workspaces: npm itself fails for a selector.
    (tmp_path / ".npmrc").write_text("workspace=web\n")
    assert not checks.npm_config("npm test", tmp_path).multiple_packages


@pytest.mark.parametrize("word", ["in", "inside", "within", "from"])
@pytest.mark.parametrize("folder", ["frontend", "ci", "packages/web", "`frontend`"])
def test_every_preposition_keeps_an_unnamed_retrys_folder(word, folder):
    name = folder.strip("`")
    here, there = ("npm test", name), ("npm test", "backend")
    followup = f"I'll retry {word} {folder}."
    assert _recovery(followup, here)
    assert not _recovery(followup, there)
    assert not _recovery(followup, ("npm test", None))
    assert not _recovery(followup, here, there)


@pytest.mark.parametrize(
    "tail", ["", " instead", " now", " again", " first", " this time", " too", " next", " here"]
)
@pytest.mark.parametrize("phrase", ["in the container", "inside the container", "in Docker"])
def test_words_after_a_container_phrase_are_not_a_service_name(phrase, tail):
    followup = f"I'll retry {phrase}{tail}."
    assert _recovery(followup, ("docker compose exec api npm test", None))
    assert not _recovery(followup, ("npm test", "frontend"))
    # A real name before "container" is still kept.
    named = f"I'll retry in the web container{tail}."
    assert _recovery(named, ("docker compose exec web npm test", None))
    assert not _recovery(named, ("docker compose exec api npm test", None))


# --- Recovery: exact browser runs and one announced-place reader ------------
_PW = "npx playwright test"
_PW_FRONT = "docker compose exec frontend npx playwright test"
_PW_BACK = "docker compose exec backend npx playwright test"


@pytest.mark.parametrize(
    "followup,allowed",
    [
        (f"I'll run {_PW_FRONT}.", {_PW_FRONT}),
        (f"I'll run `{_PW_FRONT}`.", {_PW_FRONT}),
        (f"I'll run {_PW} in the frontend container.", {_PW_FRONT}),
        (f"I'll run {_PW} inside the frontend service.", {_PW_FRONT}),
        (f"I'll run {_PW}.", {_PW}),
        (f"I'll use {_PW} instead.", {_PW}),
        ("I'll run pytest.", {"pytest"}),
        # An unannounced browser run is never a retry of "tests".
        ("I'll retry.", {"pytest", "docker compose exec backend npm test"}),
    ],
)
def test_an_announced_browser_run_is_matched_by_exact_command(followup, allowed):
    for command in (_PW_FRONT, _PW_BACK, _PW, "docker compose exec backend npm test", "pytest"):
        assert _recovery(followup, (command, None)) is (command in allowed), command
    # A second, unannounced call cannot ride along.
    if _PW_FRONT in allowed:
        assert not _recovery(followup, (_PW_FRONT, None), ("pytest", None))
        assert not _recovery(followup, (_PW_FRONT, None), (_PW_BACK, None))


def test_a_browser_run_cannot_stand_in_for_a_named_runner():
    from polyglot_ai.core.ai.plan_executor import _step_outcome
    from polyglot_ai.core.ai.plan_models import PlanStepStatus

    call = ToolCall("c", "shell_exec", json.dumps({"command": _PW_FRONT}))
    retry = plan_verification.retry_commands([call], None)
    assert retry and retry[0]["exact"]
    prose = f"I can't run pytest in backend. I'll run {_PW_FRONT}."
    outcome = _step_outcome(prose, has_calls=True, test_retry=retry)
    assert outcome == PlanStepStatus.NEEDS_INPUT
    # Completion and recovery agree on what an exact run is.
    assert plan_verification.exact_run(_PW_FRONT) and plan_verification.exact_run(_PW)
    for other in ("pytest", "npm test", "npm run build", "ruff check .", "docker compose up"):
        assert not plan_verification.exact_run(other)


@pytest.mark.parametrize("proposed", [_PW_FRONT, "docker compose exec backend npm test", _PW_BACK])
async def test_the_executor_dispatches_only_the_announced_browser_run(proposed):
    plan = _draft("npm test")
    plan.steps[0].title, plan.steps[0].verification = "Run tests", None
    turn = _shell_turn(proposed)
    turn[0].delta_content = f"I can't run tests locally, so I'll run {_PW_FRONT}."
    registry = CheckRegistry([ToolContent(_PLAYWRIGHT_OK)])
    await _executor(FakeProvider([turn, _text_turn("STATUS: completed")]), registry).execute(plan)
    assert bool(registry.executed) is (proposed == _PW_FRONT)
    # Dispatch is not the end: the proven run also completes the step.
    assert plan.status == (PlanStatus.COMPLETED if proposed == _PW_FRONT else PlanStatus.PAUSED)


@pytest.mark.parametrize("word", ["in", "inside", "within", "from"])
@pytest.mark.parametrize(
    "shape",
    [
        "I'll retry {word} {folder}.",
        "I'll retry {word} {folder} using npm test.",
        "I'll retry {word} {folder} with npm test.",
        "I'll rerun the tests {word} {folder} using `npm test`.",
    ],
)
@pytest.mark.parametrize("folder", ["frontend", "2fa", "`2fa`", "ci", "`5`", "3d-viewer"])
def test_a_retrys_folder_is_enforced_with_or_without_a_named_runner(word, shape, folder):
    name = folder.strip("`")
    followup = shape.format(word=word, folder=folder)
    here, there = ("npm test", name), ("npm test", "backend")
    assert _recovery(followup, here)
    assert not _recovery(followup, there)
    assert not _recovery(followup, ("npm test", None))
    assert not _recovery(followup, here, there)


@pytest.mark.parametrize(
    "when",
    ["5 minutes", "2 seconds", "30s", "3.2s", "10 min", "1 hour", "250ms", "a moment", "parallel"],
)
@pytest.mark.parametrize("shape", ["I'll retry in {}.", "I'll retry in {} using npm test."])
def test_an_amount_of_time_is_not_a_folder(when, shape):
    followup = shape.format(when)
    assert _recovery(followup, ("npm test", "frontend"))
    assert _recovery(followup, ("npm test", "backend"))


def test_command_arguments_are_not_reread_as_a_place():
    # Only the prose around a command is normalized. Its own words are not.
    request, named = plan_verification._request, plan_verification._NAMED
    for text in ("pytest -k inside tests/api", "pytest within tests/api", "npm test -- inside"):
        assert request(text, named.match(text)) == text


# --- Exact runs: one rule from announcement to completion -------------------
_SMOKE = "python3 scripts/smoke_test.py --persistence"
_SMOKE_OK = "PASS persistence\nPASS functional\n"
_EXACT_RUNS = [(_PW, _PLAYWRIGHT_OK), (_PW_FRONT, _PLAYWRIGHT_OK), (_SMOKE, _SMOKE_OK)]


async def _lifecycle(title, prose, command, output):
    """Announce, dispatch, collect evidence and settle the step through the executor."""
    plan = _draft("npm test")
    plan.steps[0].title, plan.steps[0].verification = title, None
    turn = _shell_turn(command)
    turn[0].delta_content = prose
    registry = CheckRegistry([ToolContent(output)])
    await _executor(FakeProvider([turn, _text_turn("STATUS: completed")]), registry).execute(plan)
    return bool(registry.executed), plan.status == PlanStatus.COMPLETED


@pytest.mark.parametrize("command,output", _EXACT_RUNS)
@pytest.mark.parametrize("recovering", [False, True])
async def test_a_proven_exact_run_completes_a_generic_test_step(command, output, recovering):
    prose = f"I can't run tests locally, so I'll run {command}." if recovering else ""
    assert await _lifecycle("Run tests", prose, command, output) == (True, True)


@pytest.mark.parametrize("command,output", _EXACT_RUNS)
@pytest.mark.parametrize(
    "title", ["Run the full test suite", "Run pytest", "Run backend tests", "Run npm test"]
)
async def test_an_exact_run_never_meets_a_full_or_named_requirement(title, command, output):
    assert await _lifecycle(title, "", command, output) == (True, False)


@pytest.mark.parametrize(
    "title,command,done",
    [
        ("Run tests", _PW, True),
        ("Run tests", _PW_FRONT, True),
        ("Run tests in the frontend container", _PW_FRONT, True),
        ("Run tests in the frontend container", _PW_BACK, False),
        ("Run tests in the frontend container", _PW, False),
        ("Run tests in frontend", _PW_FRONT, True),
        ("Run frontend tests", _PW_FRONT, True),
        ("Run frontend tests", _PW, False),
        ("Run backend tests", _PW_FRONT, False),
        (f"Run {_PW}", _PW, True),
        (f"Run {_PW}", _PW_FRONT, False),
        (f"Run {_PW}", _PW + " --project=chromium", False),
        (f"Run {_PW_FRONT}", _PW_FRONT, True),
        (f"Run {_PW_FRONT}", _PW_BACK, False),
    ],
)
def test_completion_places_an_exact_run_by_the_shared_location_rules(title, command, done):
    step = _prose_step(title)
    _observe(step, command, ToolContent(_PLAYWRIGHT_OK))
    assert (plan_verification.outstanding(step) == "") is done


def test_an_exact_run_in_a_folder_meets_a_request_for_that_folder():
    for folder, done in (("frontend", True), ("backend", False), (None, False)):
        step = _prose_step("Run tests in frontend")
        _observe(step, _PW, ToolContent(_PLAYWRIGHT_OK), workdir=folder)
        assert (plan_verification.outstanding(step) == "") is done, folder


@pytest.mark.parametrize(
    "command,output",
    [
        (_PW, "Running 3 tests\n  1 failed\n  2 passed (4.1s)"),
        (_PW, ""),
        (_SMOKE, "ok"),
        (_SMOKE, "PASS persistence\nFAIL functional\n"),
    ],
)
def test_an_unproven_exact_run_completes_nothing(command, output):
    step = _prose_step("Run tests")
    record = _observe(step, command, ToolContent(output))
    assert "exact_scope" not in (record or {})
    assert plan_verification.outstanding(step)


def test_an_exact_scope_is_identity_and_place_never_coverage():
    scope = checks.exact_scope(_PW_FRONT)
    assert scope["full"] is False and scope["container"] and scope["service"]
    assert checks.exact_scope(_PW)["targets"] == scope["targets"]
    assert checks.exact_scope(_PW + " --project=chromium")["targets"] != scope["targets"]
    assert checks.exact_scope(_PW, "frontend")["directory"] != checks.exact_scope(_PW)["directory"]
    for other in ("pytest", "npm test", "ruff check .", "docker compose up", "echo 'unclosed"):
        assert checks.exact_scope(other) is None
    # A saved record must carry a well-formed one, and never a "full" one.
    from polyglot_ai.core.review.loop import _valid_check

    step = _prose_step("Run tests")
    record = _observe(step, _PW_FRONT, ToolContent(_PLAYWRIGHT_OK))
    assert record["exact_scope"] == scope and _valid_check(record)
    assert not _valid_check(dict(record, exact_scope=dict(scope, full=True)))
    assert not _valid_check(dict(record, exact_scope={"runner": "x"}))
    assert not plan_verification.exact_meets(dict(scope, full=True), full=True)


_ARGUMENTS = [
    (_PW + " --project=chromium", _PW),
    (_PW + " tests/checkout.spec.ts", _PW),
    (_PW + " -g checkout", _PW),
    (_PW, _PW + " --project=chromium"),
    (_SMOKE, "python3 scripts/smoke_test.py"),
    ("python3 scripts/smoke_test.py", _SMOKE),
    (_PW_FRONT + " --headed", _PW_FRONT),
]


@pytest.mark.parametrize("announced,ran", _ARGUMENTS)
@pytest.mark.parametrize("shape", ["I'll run {}.", "I'll run {} instead.", "I'll run `{}` now."])
def test_recovery_keeps_every_argument_of_an_announced_command(announced, ran, shape):
    assert not _recovery(shape.format(announced), (ran, None))
    assert _recovery(shape.format(announced), (announced, None))


@pytest.mark.parametrize("word", sorted(plan_verification._TRAILING_PROSE))
def test_only_recognized_closing_words_are_left_out_of_a_command(word):
    assert _recovery(f"I'll run {_PW} {word}.", (_PW, None))
    assert _recovery(
        f"I'll run {_PW} --project=chromium {word}.", (_PW + " --project=chromium", None)
    )
    # Between backticks nothing is prose.
    assert not _recovery(f"I'll run `{_PW} {word}`.", (_PW, None))
    # Any other trailing word is an argument.
    assert not _recovery(f"I'll run {_PW} checkout.", (_PW, None))


_HOST, _HOST_IN_FRONTEND = (_PW, None), (_PW, "frontend")
_PLACES = [
    # Announcement, then which of host, host in ./frontend, frontend and backend service may run.
    ("I'll use the frontend container to run npx playwright test.", (0, 0, 1, 0)),
    ("I'll run npx playwright test in the frontend container.", (0, 0, 1, 0)),
    ("I'll run npx playwright test inside the frontend service.", (0, 0, 1, 0)),
    ("I'll run npx playwright test in Docker.", (0, 0, 1, 1)),
    ("I'll run npx playwright test in frontend.", (0, 1, 1, 0)),
    # No place named: the project root, not a folder that happens to hold it.
    ("I'll run npx playwright test.", (1, 0, 0, 0)),
    (f"I'll run {_PW_FRONT}.", (0, 0, 1, 0)),
    (f"I'll run {_PW_BACK}.", (0, 0, 0, 1)),
]


@pytest.mark.parametrize("followup,allowed", _PLACES)
def test_an_announced_container_or_folder_binds_an_exact_run(followup, allowed):
    calls = [_HOST, _HOST_IN_FRONTEND, (_PW_FRONT, None), (_PW_BACK, None)]
    assert tuple(int(_recovery(followup, call)) for call in calls) == allowed


def test_a_place_given_by_the_request_binds_an_exact_run_announced_without_one():
    from polyglot_ai.core.ai.plan_executor import _step_outcome
    from polyglot_ai.core.ai.plan_models import PlanStepStatus

    def allowed(lead, command, workdir=None):
        arguments = {"command": command, **({"workdir": workdir} if workdir else {})}
        retry = plan_verification.retry_commands(
            [ToolCall("c", "shell_exec", json.dumps(arguments))], None
        )
        prose = f"{lead} I'll run npx playwright test."
        return _step_outcome(prose, has_calls=True, test_retry=retry) == PlanStepStatus.COMPLETED

    lead = "I can't run tests in the frontend container locally."
    assert allowed(lead, _PW_FRONT)
    assert not allowed(lead, _PW_BACK) and not allowed(lead, _PW)
    assert not allowed(lead, _PW, "frontend")
    lead = "I can't run tests in frontend."
    assert allowed(lead, _PW, "frontend") and allowed(lead, _PW_FRONT)
    assert not allowed(lead, _PW) and not allowed(lead, _PW_BACK)
    for lead in (
        "I can't run backend tests.",
        "I can't run the full test suite.",
        "I can't run pytest.",
    ):
        for call in ((_PW, None), (_PW, "frontend"), (_PW_FRONT, None), (_PW_BACK, None)):
            assert not allowed(lead, *call), (lead, call)


@pytest.mark.parametrize(
    "prose,command,dispatched,done",
    [
        (f"I can't run tests locally, so I'll run {_PW} --project=chromium.", _PW, False, False),
        (
            f"I can't run tests locally, so I'll run {_SMOKE}.",
            "python3 scripts/smoke_test.py",
            False,
            False,
        ),
        (
            "I can't run tests locally. I'll use the frontend container to run npx playwright test.",
            _PW,
            False,
            False,
        ),
        (
            "I can't run tests locally. I'll use the frontend container to run npx playwright test.",
            _PW_FRONT,
            True,
            True,
        ),
        (
            f"I can't run tests locally, so I'll run {_PW} --project=chromium.",
            _PW + " --project=chromium",
            True,
            True,
        ),
    ],
)
async def test_the_lifecycle_agrees_from_announcement_to_completion(
    prose, command, dispatched, done
):
    output = _SMOKE_OK if "smoke" in command else _PLAYWRIGHT_OK
    assert await _lifecycle("Run tests", prose, command, output) == (dispatched, done)


# --- Exact runs: command, environment, location and evidence ----------------
_URL3 = "env BASE_URL=http://localhost:3000 " + _PW
_URL4 = "env BASE_URL=http://localhost:4000 " + _PW
_NO_INSTALL = "npx --no-install playwright test"
_FRONT_A = "docker compose exec -e BASE_URL=http://a frontend " + _PW
_FRONT_B = "docker compose exec -e BASE_URL=http://b frontend " + _PW
_ENVIRONMENTS = [
    (_URL3, _URL4),
    (_URL3, _PW),
    (_PW, _URL3),
    (_NO_INSTALL, _PW),
    (_PW, _NO_INSTALL),
    ("BASE_URL=x " + _PW, "BASE_URL=y " + _PW),
    ("BASE_URL=x " + _PW, _PW),
    (_FRONT_A, _FRONT_B),
    (_FRONT_A, _PW_FRONT),
    (_PW_FRONT, _FRONT_A),
    ("CI=1 " + _PW_FRONT, _PW_FRONT),
    ("docker compose exec frontend env CI=1 " + _PW, _PW_FRONT),
    (_SMOKE, "env DB=other " + _SMOKE),
]


def _settles(command, output, *, title="Check", verification=None, workdir=None):
    step = _prose_step(title)
    step.verification = verification
    _observe(step, command, ToolContent(output), workdir=workdir)
    return plan_verification.outstanding(step) == ""


def _proof(command):
    return _SMOKE_OK if "smoke" in command else _PLAYWRIGHT_OK


@pytest.mark.parametrize("required,ran", _ENVIRONMENTS)
def test_another_environment_or_launcher_option_is_another_check(required, ran):
    assert checks.exact_scope(required) != checks.exact_scope(ran)
    for needed, done in ((required, ran), (ran, required)):
        assert not _settles(done, _proof(done), title=f"Run {needed}")
        assert not _settles(done, _proof(done), verification=needed)
        assert not _recovery(f"I'll run `{needed}`.", (done, None))
    for same in (required, ran):
        assert _settles(same, _proof(same), title=f"Run {same}")
        assert _settles(same, _proof(same), verification=same)
        assert _recovery(f"I'll run `{same}`.", (same, None))


def test_an_exact_fingerprint_holds_no_raw_values():
    secret = "sk-live-0123456789abcdef"
    command = f"env API_TOKEN={secret} npx --no-install playwright test"
    assert secret not in json.dumps(checks.exact_scope(command))
    assert checks.exact_scope(command) != checks.exact_scope(command.replace("abcdef", "abcdeg"))
    # A bare command named with a container is the inside of that launch,
    # environment included, and nothing else.
    assert _recovery(
        f"I'll run {_URL3} in the frontend container.",
        ("docker compose exec frontend " + _URL3, None),
    )
    assert not _recovery(
        f"I'll run {_PW} in the frontend container.",
        ("docker compose exec frontend " + _URL3, None),
    )
    assert not _recovery(f"I'll run {_PW} in the frontend container.", ("CI=1 " + _PW_FRONT, None))


@pytest.mark.parametrize("command", [_PW, _PW_FRONT, _SMOKE, _URL3])
@pytest.mark.parametrize("folder,done", [(None, True), ("frontend", False), ("another-app", False)])
def test_a_literal_exact_command_is_bound_to_the_project_root(command, folder, done):
    assert _settles(command, _proof(command), title=f"Run {command}", workdir=folder) is done
    assert _settles(command, _proof(command), verification=command, workdir=folder) is done
    assert _recovery(f"I'll run `{command}`.", (command, folder)) is done


def test_a_named_place_still_moves_a_bare_exact_command():
    assert _recovery(f"I'll run {_PW} in frontend.", (_PW, "frontend"))
    assert not _recovery(f"I'll run {_PW} in frontend.", (_PW, "another-app"))
    assert not _recovery(f"I'll run {_PW} in frontend.", (_PW, None))
    # A container named in prose keeps the host project folder it starts from.
    assert _recovery(f"I'll run {_PW} in the frontend container.", (_PW_FRONT, None))
    assert not _recovery(f"I'll run {_PW} in the frontend container.", (_PW_FRONT, "another-app"))
    # A generic request is placed by the shared rules, as before.
    assert _settles(_PW, _PLAYWRIGHT_OK, title="Run tests in frontend", workdir="frontend")
    assert not _settles(_PW, _PLAYWRIGHT_OK, title="Run tests in frontend", workdir="another-app")


_UNPROVEN = [
    (_PW, ""),
    (_PW, "Running 3 tests using 1 worker"),
    (_PW, "Running 3 tests\n  1 failed\n  2 passed (4.1s)"),
    (_PW_FRONT, ""),
    (_SMOKE, "ok"),
    (_SMOKE, "PASS persistence\nFAIL functional\n"),
    ("./scripts/e2e.sh", "done"),
]


@pytest.mark.parametrize("command,output", _UNPROVEN)
def test_a_named_exact_check_needs_execution_evidence(command, output):
    # However the requirement is written, identity alone is not a result.
    for how in ({"title": f"Run {command}"}, {"verification": command}):
        step = _prose_step(how.get("title", "Check"))
        step.verification = how.get("verification")
        record = _observe(step, command, ToolContent(output))
        assert "exact_scope" not in (record or {})
        problem = plan_verification.outstanding(step)
        assert problem and ("result in its output" in problem or "rerun" in problem), problem


@pytest.mark.parametrize("command", [_PW, _PW_FRONT, _SMOKE, _NO_INSTALL, _URL3])
def test_a_proven_exact_check_meets_its_own_requirement_however_written(command):
    assert _settles(command, _proof(command), title=f"Run {command}")
    assert _settles(command, _proof(command), verification=command)


@pytest.mark.parametrize(
    "command,output",
    [("pytest", "3 passed in 0.1s"), ("ruff check .", ""), ("npm run build", "built in 1s")],
)
def test_the_evidence_rule_leaves_other_named_checks_alone(command, output):
    assert not plan_verification.exact_run(command)
    assert _settles(command, output, verification=command)


@pytest.mark.parametrize(
    "command,output,workdir,done",
    [
        (_URL3, _PLAYWRIGHT_OK, None, True),
        (_URL4, _PLAYWRIGHT_OK, None, False),
        (_URL3, "", None, False),
        (_URL3, _PLAYWRIGHT_OK, "another-app", False),
    ],
)
async def test_the_lifecycle_requires_command_environment_place_and_evidence(
    command, output, workdir, done
):
    plan = _draft("npm test")
    plan.steps[0].title, plan.steps[0].verification = f"Run {_URL3}", None
    turn = _shell_turn(command, workdir or ".")
    registry = CheckRegistry([ToolContent(output)])
    await _executor(FakeProvider([turn, _text_turn("STATUS: completed")]), registry).execute(plan)
    assert registry.executed
    assert (plan.status == PlanStatus.COMPLETED) is done


# --- Exact runs: quoted and unquoted titles, launches, flags, environment ----
_SMOKE_PLAIN = "python3 scripts/smoke_test.py"
_FRONT = "docker compose exec frontend "
# Name, command, folder, and whether its output proves the result.
_RUNS = {
    "host": (_PW, None, True),
    "host in frontend": (_PW, "frontend", True),
    "frontend": (_FRONT + _PW, None, True),
    "frontend -T": ("docker compose exec -T frontend " + _PW, None, True),
    "frontend -it": ("docker compose exec -it frontend " + _PW, None, True),
    "frontend run --rm": ("docker compose run --rm frontend " + _PW, None, True),
    "frontend run --rm -T": ("docker compose run --rm -T frontend " + _PW, None, True),
    "docker-compose -T": ("docker-compose exec -T frontend " + _PW, None, True),
    "backend": ("docker compose exec -T backend " + _PW, None, True),
    "frontend -e": ("docker compose exec -e BASE_URL=http://x frontend " + _PW, None, True),
    "frontend --env": ("docker compose exec --env BASE_URL=http://x frontend " + _PW, None, True),
    "frontend --env=": ("docker compose exec --env=BASE_URL=x frontend " + _PW, None, True),
    "frontend run -e": ("docker compose run --rm -e CI=1 frontend " + _PW, None, True),
    "frontend env file": ("docker compose --env-file .env.x exec frontend " + _PW, None, True),
    "frontend inner env": (_FRONT + "env BASE_URL=http://x " + _PW, None, True),
    "frontend -u": ("docker compose exec -u root frontend " + _PW, None, True),
    "frontend unproven": (_FRONT + _PW, None, False),
    "frontend elsewhere": (_FRONT + _PW, "another-app", True),
}
_NEUTRAL = {"frontend", "frontend -T", "frontend -it", "frontend run --rm", "frontend run --rm -T"}
_IN_FRONTEND = _NEUTRAL | {"docker-compose -T"}
_PLACED = [
    # Where the title says to run, and which runs satisfy it.
    ("", {"host"}),
    (" in the frontend container", _IN_FRONTEND),
    (" inside the frontend service", _IN_FRONTEND),
    (" within the frontend container.", _IN_FRONTEND),
    (" in Docker", _IN_FRONTEND | {"backend"}),
    (" in frontend", _IN_FRONTEND | {"host in frontend"}),
    (" in `frontend`", _IN_FRONTEND | {"host in frontend"}),
]


@pytest.mark.parametrize("quote", ["`{}`", "{}"], ids=["quoted", "unquoted"])
@pytest.mark.parametrize(
    "place,accepted", _PLACED, ids=[row[0].strip() or "root" for row in _PLACED]
)
def test_a_title_names_a_command_and_its_place_quoted_or_not(quote, place, accepted):
    title = "Run " + quote.format(_PW) + place
    # Nothing has run: the step is never free of its requirement.
    assert plan_verification.outstanding(_prose_step(title))
    for name, (command, folder, proven) in _RUNS.items():
        output = _PLAYWRIGHT_OK if proven else ""
        assert _settles(command, output, title=title, workdir=folder) is (name in accepted), name


@pytest.mark.parametrize(
    "title,runs",
    [
        (
            "Run {} in backend",
            {
                (_SMOKE_PLAIN, "backend"): True,
                (_SMOKE_PLAIN, None): False,
                ("docker compose exec backend " + _SMOKE_PLAIN, None): True,
                (_FRONT + _SMOKE_PLAIN, None): False,
                (_SMOKE, "backend"): False,
            },
        ),
        (
            "Execute {} in the frontend container.",
            {(_FRONT + _PW + " --project=chromium", None): False, (_FRONT + _PW, None): True},
        ),
    ],
)
@pytest.mark.parametrize("quote", ["`{}`", "{}"], ids=["quoted", "unquoted"])
def test_other_exact_titles_with_a_place(title, runs, quote):
    command = _SMOKE_PLAIN if "backend" in title else _PW
    text = title.format(quote.format(command))
    assert plan_verification.outstanding(_prose_step(text))
    for (ran, folder), done in runs.items():
        assert _settles(ran, _proof(ran), title=text, workdir=folder) is done, (ran, folder)


@pytest.mark.parametrize(
    "title,command,folder,done",
    [
        ("Run `uv run pytest` in backend", "uv run pytest", "backend", True),
        ("Run `uv run pytest` in backend", "uv run pytest", None, False),
        ("Run `uv run pytest` in backend", None, None, False),
        ("Run `pytest` in the frontend container", _FRONT + "pytest", None, True),
        ("Run `pytest` in the frontend container", "pytest", None, False),
        ("Run `npx playwright test` and fix any failures", None, None, False),
        ("Run `npx playwright test` and fix any failures", _PW, None, True),
        # Not test runs: no test requirement comes from the title.
        ("Run `ruff check .` in backend", None, None, True),
        ("Run `npm run build` in frontend", None, None, True),
        ("Run the `migrate` script", None, None, True),
    ],
)
def test_a_quoted_command_followed_by_prose_keeps_its_requirement(title, command, folder, done):
    step = _prose_step(title)
    if command:
        output = "3 passed in 0.1s" if "pytest" in command else _PLAYWRIGHT_OK
        _observe(step, command, ToolContent(output), workdir=folder)
    assert (plan_verification.outstanding(step) == "") is done


@pytest.mark.parametrize(
    "title", ["Run `{}` in the frontend container", "Run {} in the frontend container"]
)
async def test_a_placed_title_cannot_complete_without_execution(title):
    plan = _draft("npm test")
    plan.steps[0].title, plan.steps[0].verification = title.format(_PW), None
    registry = CheckRegistry([])
    await _executor(FakeProvider([_text_turn("STATUS: completed")]), registry).execute(plan)
    assert not registry.executed and plan.status != PlanStatus.COMPLETED


@pytest.mark.parametrize(
    "title", ["Run `{}` in the frontend container", "Run {} in the frontend container"]
)
@pytest.mark.parametrize(
    "name", ["frontend -T", "frontend run --rm", "backend", "frontend -e", "host"]
)
async def test_a_placed_title_completes_through_the_executor(title, name):
    command = _RUNS[name][0]
    plan = _draft("npm test")
    plan.steps[0].title, plan.steps[0].verification = title.format(_PW), None
    registry = CheckRegistry([ToolContent(_PLAYWRIGHT_OK)])
    turns = [_shell_turn(command), _text_turn("STATUS: completed")]
    await _executor(FakeProvider(turns), registry).execute(plan)
    assert registry.executed
    assert (plan.status == PlanStatus.COMPLETED) is (name in _IN_FRONTEND)


@pytest.mark.parametrize("name", sorted(_RUNS))
@pytest.mark.parametrize(
    "followup",
    [
        "I'll run npx playwright test in the frontend container.",
        "I'll use the frontend container to run npx playwright test.",
        "I'll run `npx playwright test` inside the frontend service.",
    ],
)
def test_recovery_reads_launches_flags_and_environment_the_same_way(followup, name):
    command, folder, _ = _RUNS[name]
    allowed = name in _IN_FRONTEND | {"frontend unproven"}
    assert _recovery(followup, (command, folder)) is allowed


@pytest.mark.parametrize("name", sorted(_RUNS))
def test_every_launch_is_still_its_own_literal_command(name):
    command, folder, _ = _RUNS[name]
    # A retry of a request that named no stack stays in this project. Only
    # the launch the failed command itself used may select another one.
    selects = "project" in checks.exact_scope(command)
    assert _recovery(f"I'll run `{command}`.", (command, folder)) is (
        folder is None and not selects
    )
    assert _retry(f"`{command}`", "I'll retry.", command, folder) is (folder is None)
    assert _settles(command, _PLAYWRIGHT_OK, title=f"Run {command}", workdir=folder) is (
        folder is None
    )


def test_neutral_launch_flags_are_not_part_of_the_identity():
    plain = checks.exact_scope(_FRONT + _PW)
    for name in ("frontend -T", "frontend -it"):
        assert checks.exact_scope(_RUNS[name][0]) == plain, name
        assert _settles(_RUNS[name][0], _PLAYWRIGHT_OK, title=f"Run {_FRONT}{_PW}")
        assert _recovery(f"I'll run {_FRONT}{_PW}.", (_RUNS[name][0], None))
    # A fresh container is another launch, but the same command inside it.
    fresh = checks.exact_scope(_RUNS["frontend run --rm"][0])
    assert fresh["targets"] == plain["targets"] and fresh["container"] != plain["container"]
    assert fresh == checks.exact_scope(_RUNS["frontend run --rm -T"][0])
    # Launch options that change the run inside are part of the command.
    for name in (
        "frontend -e",
        "frontend --env",
        "frontend run -e",
        "frontend inner env",
        "frontend -u",
    ):
        assert checks.exact_scope(_RUNS[name][0])["targets"] != plain["targets"], name
    assert "BASE_URL" not in json.dumps(checks.exact_scope(_RUNS["frontend -e"][0]))
    # An environment file given to compose selects the project's settings.
    assert checks.exact_scope(_RUNS["frontend env file"][0])["project"]
    # The parser's recognized container tools are unchanged by this module.
    assert checks._CONTAINER_TOOLS == {"docker", "podman", "docker-compose", "podman-compose"}


# --- Exact runs: Compose project selection, and selectors kept by recovery ---
_OTHER_PROJECTS = [
    "docker compose -p other exec",
    "docker compose --project-name other exec",
    "docker compose -f ../other/docker-compose.yml exec",
    "docker compose --file=/srv/other/docker-compose.yml exec",
    "docker compose --project-directory other exec",
    "docker compose --env-file .env.other exec",
    "docker-compose -p other exec -T",
    "COMPOSE_FILE=../other/docker-compose.yml docker compose exec",
    "env COMPOSE_FILE=/srv/other.yml docker compose exec",
    "COMPOSE_PROJECT_NAME=other docker compose exec",
    "DOCKER_HOST=tcp://other docker compose exec",
    "docker -H tcp://other compose exec",
    "docker --context other compose exec",
]


@pytest.mark.parametrize("launch", _OTHER_PROJECTS)
def test_another_compose_project_is_not_the_named_service(launch):
    command = f"{launch} frontend {_PW}"
    for title in (
        f"Run {_PW} in the frontend container",
        f"Run `{_PW}` in the frontend container",
        "Run tests in the frontend container",
        "Run frontend tests",
        f"Run {_FRONT}{_PW}",
    ):
        assert not _settles(command, _PLAYWRIGHT_OK, title=title), title
    for followup in (
        f"I'll run {_PW} in the frontend container.",
        f"I'll use the frontend container to run {_PW}.",
        f"I'll run {_FRONT}{_PW}.",
    ):
        assert not _recovery(followup, (command, None)), followup
    # Naming that launch itself is still how to ask for it.
    scope = checks.exact_scope(command)
    if scope:
        assert scope["project"] and "other" not in json.dumps(scope)
        assert _settles(command, _PLAYWRIGHT_OK, title=f"Run {command}")
        assert not _recovery(f"I'll run `{command}`.", (command, None))
        assert _retry(f"`{command}`", "I'll retry.", command)


def test_the_default_project_carries_no_selection():
    from polyglot_ai.core.review.loop import _valid_check

    for name in sorted(_IN_FRONTEND):
        assert "project" not in checks.exact_scope(_RUNS[name][0]), name
    assert "project" not in checks.exact_scope(_PW)
    step = _prose_step("Run tests")
    record = _observe(
        step, "docker compose -p other exec frontend " + _PW, ToolContent(_PLAYWRIGHT_OK)
    )
    assert _valid_check(record)
    assert not _valid_check(dict(record, exact_scope=dict(record["exact_scope"], project="other")))
    assert not _valid_check(dict(record, exact_scope=dict(record["exact_scope"], full=True)))


_CHROMIUM = _PW + " --project=chromium"
_FIREFOX = _PW + " --project=firefox"


def _retry(operation, followup, command, workdir=None):
    from polyglot_ai.core.ai.plan_executor import _step_outcome
    from polyglot_ai.core.ai.plan_models import PlanStepStatus

    arguments = {"command": command, **({"workdir": workdir} if workdir else {})}
    retry = plan_verification.retry_commands(
        [ToolCall("c", "shell_exec", json.dumps(arguments))], None
    )
    outcome = _step_outcome(
        f"I can't run {operation}. {followup}", has_calls=True, test_retry=retry
    )
    return outcome == PlanStepStatus.COMPLETED


_OPERATIONS = [_CHROMIUM, f"`{_CHROMIUM}`", f"{_CHROMIUM} locally", f"`{_CHROMIUM}` on the host"]
_RETRIES = [
    # Follow-up, then which of: same command on the host, in the frontend service.
    ("I'll retry.", (1, 0)),
    ("I'll run it again.", (1, 0)),
    ("I'll retry in the frontend container.", (0, 1)),
    (f"I'll run {_CHROMIUM}.", (1, 0)),
    (f"I'll run `{_CHROMIUM}` again.", (1, 0)),
    (f"I'll run {_CHROMIUM} in the frontend container.", (0, 1)),
    (f"I'll run {_FRONT}{_CHROMIUM}.", (0, 1)),
    (f"I'll run {_FIREFOX}.", (0, 0)),
    (f"I'll run {_PW}.", (0, 0)),
]


@pytest.mark.parametrize("operation", _OPERATIONS)
@pytest.mark.parametrize("followup,allowed", _RETRIES)
def test_a_retry_of_an_exact_command_keeps_its_selectors(operation, followup, allowed):
    host, service = allowed
    assert _retry(operation, followup, _CHROMIUM) is bool(host)
    assert _retry(operation, followup, _FRONT + _CHROMIUM) is bool(service)
    # Whatever is said, another selector, environment or project is another command.
    for other in (
        _FIREFOX,
        _FRONT + _FIREFOX,
        _PW,
        _FRONT + _PW,
        "env BASE_URL=http://x " + _CHROMIUM,
        "docker compose exec -e BASE_URL=http://x frontend " + _CHROMIUM,
        "docker compose -p other exec frontend " + _CHROMIUM,
        "pytest",
    ):
        assert not _retry(operation, followup, other), other
    assert not _retry(operation, followup, _CHROMIUM, "another-app")


@pytest.mark.parametrize("quote", ["`{}`", "{}"], ids=["quoted", "unquoted"])
def test_a_failed_operation_in_a_container_is_retried_there(quote):
    operation = quote.format(_CHROMIUM) + " in the frontend container"
    for followup in ("I'll retry.", "I'll run it again.", f"I'll run {_FRONT}{_CHROMIUM}."):
        assert _retry(operation, followup, _FRONT + _CHROMIUM)
        assert _retry(operation, followup, "docker compose exec -T frontend " + _CHROMIUM)
        assert not _retry(operation, followup, _CHROMIUM)
        assert not _retry(operation, followup, _FRONT + _FIREFOX)
        assert not _retry(operation, followup, "docker compose exec backend " + _CHROMIUM)
    # The reviewer's case: a Chromium failure never retries as Firefox.
    assert not _retry(operation, f"I'll run {_FIREFOX}.", _FRONT + _FIREFOX)


def test_a_smoke_script_operation_is_read_the_same_way():
    assert plan_verification.exact_operation("run " + _SMOKE) == (
        _SMOKE,
        {"components": set(), "directory": None, "require_container": False},
    )
    assert _retry(
        _SMOKE, "I'll retry in the backend container.", "docker compose exec backend " + _SMOKE
    )
    assert not _retry(
        _SMOKE,
        "I'll retry in the backend container.",
        "docker compose exec backend " + _SMOKE_PLAIN,
    )
    # Operations that are not one exact command keep the existing rules.
    for operation in ("tests", "run the tests in backend", "pytest -k login", "run npm test", ""):
        assert plan_verification.exact_operation(operation) is None, operation


@pytest.mark.parametrize(
    "followup,command,dispatched",
    [
        ("so I'll retry in the frontend container.", _FRONT + _CHROMIUM, True),
        ("so I'll retry in the frontend container.", _FRONT + _FIREFOX, False),
        (f"so I'll run {_FIREFOX}.", _FIREFOX, False),
        (
            "so I'll retry in the frontend container.",
            "docker compose -p other exec frontend " + _CHROMIUM,
            False,
        ),
    ],
)
async def test_the_executor_retries_only_the_command_that_failed(followup, command, dispatched):
    title = f"Run {_CHROMIUM} in the frontend container"
    prose = f"I can't run {_CHROMIUM} locally, {followup}"
    assert await _lifecycle(title, prose, command, _PLAYWRIGHT_OK) == (dispatched, dispatched)


# --- Project identity, execution identity and announcements, for every runner ---
# A Compose file or profile inside this folder is still this project.
_THIS_PROJECT = [
    "docker compose exec",
    "docker compose exec -T",
    "docker compose run --rm",
    "docker compose -f ci.yml exec",
    "docker compose --file=compose/test.yml exec -T",
    "docker compose --profile e2e exec",
    "COMPOSE_FILE=ci.yml docker compose exec",
    "env COMPOSE_FILE=ci.yml docker compose run --rm",
    "COMPOSE_PROFILES=e2e docker compose exec",
]
_ADAPTER_RUNS = [
    ("pytest", "3 passed in 0.1s"),
    ("npm test", "Tests: 3 passed, 3 total"),
    ("vendor/bin/phpunit", "OK (3 tests, 3 assertions)"),
    ("mvn test", "Tests run: 3, Failures: 0, Errors: 0, Skipped: 0\nBUILD SUCCESS"),
    ("go test ./...", "ok  \texample.com/app\t0.1s"),
    ("dotnet test", "Passed!  - Failed: 0, Passed: 3, Skipped: 0, Total: 3"),
    (_PW, _PLAYWRIGHT_OK),
    (_SMOKE_PLAIN, _SMOKE_OK),
]
_ADAPTER_IDS = ["pytest", "npm", "phpunit", "maven", "go", "dotnet", "playwright", "smoke"]


@pytest.mark.parametrize("runner,output", _ADAPTER_RUNS, ids=_ADAPTER_IDS)
@pytest.mark.parametrize("launch", _OTHER_PROJECTS + _THIS_PROJECT)
def test_project_identity_is_one_rule_for_every_runner(runner, output, launch):
    here = launch in _THIS_PROJECT
    command = f"{launch} frontend {runner}"
    placed = ["Run tests in the frontend container", f"Run {runner} in the frontend container"]
    if checks.test_scope(command) is None and checks.exact_scope(command) is None:
        # The parser refuses the launch outright: nothing can complete on it.
        assert not here
        for title in placed:
            assert not _settles(command, output, title=title)
        return
    for title in placed:
        assert _settles(command, output, title=title) is here, title
    # A step that names no place does not ask which stack ran it.
    assert _settles(command, output, title="Run tests")
    # Recovery agrees with completion.
    assert _recovery(f"I'll run {runner} in the frontend container.", (command, None)) is here
    scope = checks.test_scope(command) or checks.exact_scope(command)
    assert ("project" in scope) is not here
    assert "other" not in json.dumps(scope)


@pytest.mark.parametrize("runner,output", _ADAPTER_RUNS, ids=_ADAPTER_IDS)
def test_a_selected_project_is_met_by_naming_that_launch(runner, output):
    command = f"docker compose -p other exec frontend {runner}"
    assert _settles(command, output, title=f"Run {command}")
    assert _settles(command, output, verification=command)
    assert not _settles(
        command, output, title=f"Run docker compose -p third exec frontend {runner}"
    )
    assert not _settles(command, output, title=f"Run docker compose exec frontend {runner}")


def test_a_saved_container_scope_from_before_the_project_rule_is_not_trusted():
    from polyglot_ai.core.review.loop import _valid_test_scope

    scope = checks.test_scope("docker compose -p other exec frontend pytest")
    assert scope["container_version"] == 3 and _valid_test_scope(scope)
    old = dict(scope, container_version=2)
    old.pop("project")
    assert not checks.matches_test_scope(old, components={"frontend"}, require_container=True)
    assert not _valid_test_scope(dict(scope, project="other"))
    assert not _valid_test_scope(dict(checks.test_scope("pytest"), project=scope["project"]))


@pytest.mark.parametrize("runner", [_PW, _SMOKE_PLAIN, "pytest", "npm test"])
def test_a_retry_keeps_the_project_of_the_command_that_failed(runner):
    orig = f"docker compose -p orig exec frontend {runner}"
    other = f"docker compose -p other exec frontend {runner}"
    default = f"docker compose exec frontend {runner}"
    for failed, ran, allowed in (
        (orig, orig, True),
        (orig, other, False),
        (orig, default, False),
        (default, other, False),
        (default, default, True),
    ):
        for followup in ("I'll retry.", f"I'll run `{ran}`."):
            assert _retry(f"`{failed}`", followup, ran) is allowed, (failed, ran, followup)


def test_host_to_container_recovery_and_neutral_flags_still_work():
    for ran in (
        _FRONT + _CHROMIUM,
        "docker compose exec -T frontend " + _CHROMIUM,
        "docker compose run --rm frontend " + _CHROMIUM,
        "docker compose -f ci.yml exec frontend " + _CHROMIUM,
    ):
        assert _retry(_CHROMIUM, "I'll retry in the frontend container.", ran), ran
    assert not _retry(
        _CHROMIUM,
        "I'll retry in the frontend container.",
        "docker compose -p other exec frontend " + _CHROMIUM,
    )
    for ran in (
        "docker compose exec frontend pytest",
        "docker compose exec -T frontend pytest",
        "docker compose -f ci.yml run --rm frontend pytest",
    ):
        assert _recovery("I'll run pytest in the frontend container.", (ran, None)), ran


_ANOTHER_RUNNER = [
    "I'll run pytest in the frontend container.",
    "I'll run npm test in the frontend container.",
    "I'll run pytest.",
    "I'll use pytest instead.",
    "I'll switch to npm test.",
]


@pytest.mark.parametrize("followup", _ANOTHER_RUNNER)
def test_a_retry_cannot_announce_a_different_runner(followup):
    for ran in (_CHROMIUM, _FRONT + _CHROMIUM):
        assert not _retry(_CHROMIUM, followup, ran), ran
        assert not _recovery(followup, (ran, None)), ran
        assert not _retry("pytest", followup.replace("pytest", "npm test"), ran)
    # Saying where, without naming another runner, is still a retry.
    assert _retry(_CHROMIUM, "I'll retry in the frontend container.", _FRONT + _CHROMIUM)


@pytest.mark.parametrize("followup", _ANOTHER_RUNNER[:2])
async def test_the_executor_does_not_dispatch_a_run_announced_as_another_runner(followup):
    prose = f"I can't run {_CHROMIUM}. {followup}"
    result = await _lifecycle("Run tests", prose, _FRONT + _CHROMIUM, _PLAYWRIGHT_OK)
    assert result == (False, False)


# --- Compose files on disk: location, project identity, CI compatibility -----
_SERVICE = "services:\n  frontend:\n    image: node\n"
# Selection, and whether it is this project's own stack once checked on disk.
_ON_DISK = [
    ("", True),
    ("-f ci.yml", True),
    ("--file=ci.yml", True),
    ("-f same.yml", True),
    # Compose names an unnamed manifest after its own folder: project "compose".
    ("-f compose/test.yml", False),
    ("-f other.yml", False),
    ("-f link.yml", False),
    ("-f linked/ci.yml", False),
    ("-f missing.yml", False),
    ("-f broken.yml", False),
    ("-f notes.txt", False),
    ("-f ci.yml -f other.yml", False),
]


@pytest.fixture
def stack(tmp_path):
    root, outside = tmp_path / "shop", tmp_path / "elsewhere"
    (root / "compose").mkdir(parents=True)
    outside.mkdir()
    for name in ("docker-compose.yml", "ci.yml", "compose/test.yml", "notes.txt"):
        (root / name).write_text(_SERVICE)
    (root / "same.yml").write_text("name: shop\n" + _SERVICE)
    (root / "other.yml").write_text("name: other\n" + _SERVICE)
    (root / "broken.yml").write_text("services: [1\n")
    (outside / "ci.yml").write_text(_SERVICE)
    try:
        (root / "link.yml").symlink_to(outside / "ci.yml")
        (root / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available here")
    return root


def _launch(selection, sub, runner):
    words = selection.split()
    env = " ".join(w for w in words if "=" in w and not w.startswith("-"))
    options = " ".join(w for w in words if w not in env.split())
    return " ".join(f"{env} docker compose {options} {sub} frontend {runner}".split())


def _on_disk(root, command, output, title):
    step = _prose_step(title)
    _observe(step, command, ToolContent(output), root=root)
    return plan_verification.outstanding(step) == ""


def _retry_on_disk(root, text, command):
    from polyglot_ai.core.ai.plan_executor import _step_outcome
    from polyglot_ai.core.ai.plan_models import PlanStepStatus

    call = ToolCall("c", "shell_exec", json.dumps({"command": command}))
    retry = plan_verification.retry_commands([call], root)
    return _step_outcome(text, has_calls=True, test_retry=retry) == PlanStepStatus.COMPLETED


@pytest.mark.parametrize("runner,output", _ADAPTER_RUNS, ids=_ADAPTER_IDS)
@pytest.mark.parametrize("selection,local", _ON_DISK, ids=[row[0] or "default" for row in _ON_DISK])
def test_a_selected_compose_file_is_validated_on_disk(stack, runner, output, selection, local):
    command = _launch(selection, "exec", runner)
    for title in ("Run tests in the frontend container", f"Run {runner} in the frontend container"):
        assert _on_disk(stack, command, output, title) is local, title
    text = f"I can't run tests locally. I'll run {runner} in the frontend container."
    assert _retry_on_disk(stack, text, command) is local
    # A different stack needs an explicit request: the step names that launch.
    assert _on_disk(stack, command, output, f"Run {command}")
    # A step that names no place does not ask which stack ran it.
    assert _on_disk(stack, command, output, "Run tests")


@pytest.mark.parametrize("selection,local", _ON_DISK[1:], ids=[row[0] for row in _ON_DISK[1:]])
def test_the_same_validation_holds_for_a_fresh_container(stack, selection, local):
    command = _launch(selection, "run --rm", "pytest")
    done = _on_disk(stack, command, "3 passed in 0.1s", "Run tests in the frontend container")
    assert done is local


def test_compose_file_validation_reads_names_and_real_paths(stack):
    from polyglot_ai.core.review.compose_checks import local_stack

    assert local_stack(stack, ".", ["ci.yml"]) and local_stack(stack, ".", ["same.yml"])
    assert local_stack(stack, ".", ["ci.yml", "compose/test.yml"])
    assert not local_stack(stack, ".", ["compose/test.yml", "ci.yml"])
    for files in (
        ["other.yml"],
        ["link.yml"],
        ["linked/ci.yml"],
        ["../elsewhere/ci.yml"],
        ["missing.yml"],
        ["broken.yml"],
        ["notes.txt"],
        ["ci.yml", "other.yml"],
    ):
        assert not local_stack(stack, ".", files), files
    # The default manifest's own name is this project's name.
    (stack / "docker-compose.yml").write_text("name: storefront\n" + _SERVICE)
    assert not local_stack(stack, ".", ["same.yml"])
    (stack / "same.yml").write_text("name: storefront\n" + _SERVICE)
    assert local_stack(stack, ".", ["same.yml"])
    # Nothing on disk to check against: the text of the command decides.
    assert not checks.other_stack("docker compose -f other.yml exec frontend pytest", None, ".")
    assert checks.other_stack("docker compose -f other.yml exec frontend pytest", stack, ".")
    assert not checks.other_stack("docker compose exec frontend pytest", stack, ".")
    assert not checks.other_stack("pytest", stack, ".")


@pytest.mark.parametrize("runner", [_PW, _SMOKE_PLAIN, "pytest", "npm test"])
@pytest.mark.parametrize(
    "failed,ran,allowed",
    [
        ("-f ci.yml", "-f ci.yml", True),
        ("-f ci.yml", "-f other.yml", False),
        ("-f ci.yml", "-f same.yml", False),
        ("-f ci.yml", "-f compose/test.yml", False),
        ("-f ci.yml", "", False),
        ("", "-f ci.yml", False),
        ("COMPOSE_FILE=ci.yml", "COMPOSE_FILE=ci.yml", True),
        ("COMPOSE_FILE=ci.yml", "COMPOSE_FILE=other.yml", False),
        ("--profile e2e", "--profile e2e", True),
        ("--profile e2e", "--profile smoke", False),
    ],
)
def test_a_selected_manifest_stays_binding_through_a_retry(stack, runner, failed, ran, allowed):
    before, after = _launch(failed, "exec", runner), _launch(ran, "exec", runner)
    for root in (stack, None):
        if root is None and "other" in ran and allowed:
            continue
        for followup in ("I'll retry.", f"I'll run `{after}`."):
            text = f"I can't run `{before}`. {followup}"
            assert _retry_on_disk(root, text, after) is allowed, (root, followup)


@pytest.mark.parametrize("runner,output", _ADAPTER_RUNS, ids=_ADAPTER_IDS)
@pytest.mark.parametrize("followup", ["I'll retry.", "I'll retry in the frontend container."])
def test_an_unspecific_retry_stays_in_this_project(stack, runner, output, followup):
    # Backticks keep "./..." apart from the full stop that ends the sentence.
    text = f"I can't run `{runner}`. {followup}"
    for selection in (
        "-p other",
        "-f other.yml",
        "-f link.yml",
        "--project-directory other",
        "COMPOSE_PROJECT_NAME=other",
        "DOCKER_CONTEXT=other",
    ):
        command = _launch(selection, "exec", runner)
        assert not _retry_on_disk(stack, text, command), selection
    # Legitimate host-to-container recovery, a local CI manifest and neutral flags.
    if "container" in followup:
        for selection, sub in (
            ("", "exec"),
            ("", "exec -T"),
            ("-f ci.yml", "exec"),
            ("", "run --rm"),
        ):
            assert _retry_on_disk(stack, text, _launch(selection, sub, runner)), (selection, sub)


async def test_the_executor_pauses_before_a_retry_into_another_stack(stack):
    for command, dispatched in (
        ("docker compose -f other.yml exec frontend pytest", False),
        ("docker compose -f ci.yml exec frontend pytest", True),
    ):
        plan = _draft("npm test")
        plan.steps[0].title, plan.steps[0].verification = (
            "Run pytest in the frontend container",
            None,
        )
        turn = _shell_turn(command)
        turn[
            0
        ].delta_content = "I can't run pytest locally, so I'll retry in the frontend container."
        registry = CheckRegistry([ToolContent("3 passed in 0.1s")])
        registry.project_root = stack
        turns = [turn, _text_turn("STATUS: completed")]
        await _executor(FakeProvider(turns), registry).execute(plan)
        assert bool(registry.executed) is dispatched, command
        assert (plan.status == PlanStatus.COMPLETED) is dispatched, command


# --- Effective Compose project names, as measured with Compose 2.26 ----------
_NAMED = "name: {}\n" + _SERVICE


def _project(tmp_path, files, folder="My_Sample.App"):
    root = tmp_path / folder
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    root.mkdir(parents=True, exist_ok=True)
    return root


@pytest.mark.parametrize(
    "defaults,expected",
    [
        # No default manifest: the folder, lower-cased, other characters dropped.
        ({}, "my_sampleapp"),
        ({"compose.yaml": _SERVICE}, "my_sampleapp"),
        ({"compose.yaml": _NAMED.format("primary")}, "primary"),
        # The first default file in Compose's order is the one it loads.
        (
            {
                "compose.yaml": _NAMED.format("primary"),
                "docker-compose.yml": _NAMED.format("second"),
            },
            "primary",
        ),
        (
            {
                "compose.yaml": _NAMED.format("primary"),
                "compose.yml": _NAMED.format("third"),
                "docker-compose.yml": _NAMED.format("second"),
            },
            "primary",
        ),
        (
            {"compose.yml": _NAMED.format("third"), "docker-compose.yml": _NAMED.format("second")},
            "third",
        ),
        (
            {
                "docker-compose.yaml": _NAMED.format("fourth"),
                "docker-compose.yml": _NAMED.format("second"),
            },
            "second",
        ),
        # An override file beside it is merged, and its name wins.
        (
            {
                "docker-compose.yml": _NAMED.format("second"),
                "docker-compose.override.yml": "name: fromoverride\n",
            },
            "fromoverride",
        ),
        (
            {
                "docker-compose.yml": _NAMED.format("second"),
                "compose.override.yaml": "name: wrongbase\n",
            },
            "wrongbase",
        ),
        (
            {
                "docker-compose.yml": _NAMED.format("second"),
                "compose.override.yaml": "name: wrongbase\n",
                "docker-compose.override.yml": "name: fromoverride\n",
            },
            "wrongbase",
        ),
        # Only the first override file is used.
        (
            {
                "compose.yaml": _SERVICE,
                "compose.override.yml": _SERVICE,
                "compose.override.yaml": "name: ov2\n",
            },
            "my_sampleapp",
        ),
    ],
)
def test_the_default_project_name_follows_compose(tmp_path, defaults, expected):
    from polyglot_ai.core.review.compose_checks import project_name

    root = _project(tmp_path, defaults)
    assert project_name(root, ".") == expected


@pytest.mark.parametrize(
    "selected,expected",
    [
        (["ci.yml"], "my_sampleapp"),
        (["compose/tests.yml"], "compose"),
        (["same.yml"], "primary"),
        (["other.yml"], "other"),
        # The last declared name wins; with none, the first file's folder.
        (["ci.yml", "other.yml"], "other"),
        (["other.yml", "same.yml"], "primary"),
        (["compose/tests.yml", "ci.yml"], "compose"),
        (["ci.yml", "compose/tests.yml"], "my_sampleapp"),
        (["missing.yml"], None),
        (["templated.yml"], None),
        (["../elsewhere.yml"], None),
    ],
)
def test_a_selected_manifests_project_name_follows_compose(tmp_path, selected, expected):
    from polyglot_ai.core.review.compose_checks import local_stack, project_name

    files = {
        "compose.yaml": _NAMED.format("primary"),
        "ci.yml": _SERVICE,
        "compose/tests.yml": _SERVICE,
        "same.yml": _NAMED.format("primary"),
        "other.yml": _NAMED.format("other"),
        "templated.yml": "name: ${STACK}\n" + _SERVICE,
    }
    root = _project(tmp_path, files)
    (tmp_path / "elsewhere.yml").write_text(_SERVICE)
    assert project_name(root, ".", selected) == expected
    # The default project here is "primary": only a selection that resolves
    # to it is this project's own stack.
    assert local_stack(root, ".", selected) is (expected == "primary")


@pytest.mark.parametrize("runner,output", _ADAPTER_RUNS, ids=_ADAPTER_IDS)
def test_an_unnamed_manifest_beside_a_named_default_is_another_project(tmp_path, runner, output):
    files = {
        "compose.yaml": _NAMED.format("primary"),
        "ci.yml": _SERVICE,
        "compose/tests.yml": _SERVICE,
        "same.yml": _NAMED.format("primary"),
    }
    root = _project(tmp_path, files, "sample")
    title = "Run tests in the frontend container"
    for selection, here in (
        ("", True),
        ("-f same.yml", True),
        ("-f ci.yml", False),
        ("-f compose/tests.yml", False),
    ):
        command = _launch(selection, "exec", runner)
        assert _on_disk(root, command, output, title) is here, selection
        assert _on_disk(root, command, output, f"Run {command}")
    # With no named default, the same local CI manifest is this project.
    plain = _project(tmp_path, {"compose.yaml": _SERVICE, "ci.yml": _SERVICE}, "plain")
    assert _on_disk(plain, _launch("-f ci.yml", "exec", runner), output, title)


def test_a_subfolder_launch_uses_the_parent_default(tmp_path):
    from polyglot_ai.core.review.compose_checks import local_stack, project_name

    root = _project(
        tmp_path,
        {
            "docker-compose.yml": _NAMED.format("second"),
            "ci.yml": _SERVICE,
            "sub/ci.yml": _NAMED.format("second"),
            "sub/plain.yml": _SERVICE,
        },
    )
    assert project_name(root, "sub") == "second"
    assert local_stack(root, "sub", ["ci.yml"])
    assert not local_stack(root, "sub", ["plain.yml"])
    assert not local_stack(root, "sub", ["../ci.yml"])


@pytest.mark.parametrize("runner,output", _ADAPTER_RUNS, ids=_ADAPTER_IDS)
@pytest.mark.parametrize(
    "selection", ["-f other.yml", "-f compose/test.yml", "-f ci.yml", "-p other"]
)
def test_an_identical_retry_of_a_requested_launch_goes_through(stack, runner, output, selection):
    command = _launch(selection, "exec", runner)
    # The step asks for that launch by name, so the first run completes it ...
    assert _on_disk(stack, command, output, f"Run {command}")
    # ... and retrying the very same command is the same request, on disk or not.
    for root in (stack, None):
        for followup in ("I'll retry.", f"I'll run `{command}`."):
            text = f"I can't run `{command}`. {followup}"
            assert _retry_on_disk(root, text, command), (root, followup)
    # Still never a different selection.
    other = _launch("-f same.yml", "exec", runner)
    assert not _retry_on_disk(stack, f"I can't run `{command}`. I'll retry.", other)


@pytest.mark.parametrize("runner,output", _ADAPTER_RUNS, ids=_ADAPTER_IDS)
@pytest.mark.parametrize("subcommand", ["exec -T", "run --rm"])
def test_cli_manifests_replace_compose_file_for_dispatch_and_completion(
    tmp_path, runner, output, subcommand
):
    root = _project(
        tmp_path,
        {
            "compose.yaml": _NAMED.format("primary"),
            "same.yml": _NAMED.format("primary"),
            "ci.yml": _SERVICE,
            "other.yml": _NAMED.format("other"),
        },
        "sample",
    )
    title = "Run tests in the frontend container"
    text = f"I can't run tests locally. I'll run {runner} in the frontend container."
    for selection, filename, local in (
        ("COMPOSE_FILE=same.yml docker compose -f ci.yml", "ci.yml", False),
        ("env COMPOSE_FILE=other.yml docker compose --file=same.yml", "same.yml", True),
        ("env COMPOSE_FILE=missing.yml docker compose --file same.yml", "same.yml", True),
        ("env COMPOSE_FILE=same.yml docker compose -f missing.yml", "missing.yml", False),
        ("env COMPOSE_FILE=same.yml env COMPOSE_FILE=ci.yml docker compose", "ci.yml", False),
    ):
        command = f"{selection} {subcommand} frontend {runner}"
        assert checks.launch_selection(command)[1] == [filename]
        assert _on_disk(root, command, output, title) is local, command
        assert _retry_on_disk(root, text, command) is local, command


def test_only_cli_files_participate_in_the_ordered_merge(tmp_path):
    root = _project(
        tmp_path,
        {
            "compose.yaml": _NAMED.format("primary"),
            "same.yml": _NAMED.format("primary"),
            "ci.yml": _SERVICE,
            "extra.yml": "services: {}\n",
            "other.yml": "name: other\n",
        },
        "sample",
    )
    for files, local in (
        (["ci.yml", "extra.yml"], False),
        (["ci.yml", "same.yml"], True),
        (["same.yml", "other.yml"], False),
    ):
        command = (
            f"env COMPOSE_FILE=same.yml docker compose -f {files[0]} --file={files[1]}"
            " exec frontend pytest"
        )
        assert checks.launch_selection(command)[1] == files
        assert checks.other_stack(command, root, ".") is not local
        # Resolving the command inside a merged service still needs Compose.
        assert not _retry_on_disk(
            root,
            "I can't run pytest. I'll retry in the frontend container.",
            command.replace(" exec ", " run "),
        )


@pytest.mark.parametrize("suffix", ["", " pytest"])
@pytest.mark.parametrize(
    "first,second",
    [
        ("compose.yaml", "compose.yml"),
        ("compose.yml", "docker-compose.yml"),
        ("docker-compose.yml", "docker-compose.yaml"),
    ],
)
def test_run_uses_the_first_default_in_the_nearest_directory(tmp_path, first, second, suffix):
    from polyglot_ai.core.review.compose_checks import project_name, resolve_run

    good = _NAMED.format("chosen") + "    command: [pytest]\n"
    blocked = _NAMED.format("ignored") + "    entrypoint: echo\n"
    root = _project(
        tmp_path, {"compose.yaml": blocked, "apps/" + first: good, "apps/" + second: blocked}
    )
    (root / "apps/ui").mkdir()
    launch = ["docker", "compose", "run", "--rm", "frontend"]
    assert project_name(root, "apps/ui") == "chosen"
    assert resolve_run(root, "apps/ui", launch, suffix.split()) == ["pytest"]
    (root / "apps" / first).write_text(blocked)
    (root / "apps" / second).write_text(good)
    assert not resolve_run(root, "apps/ui", launch, suffix.split())


def test_run_checks_only_the_selected_override(tmp_path):
    from polyglot_ai.core.review.compose_checks import project_name, resolve_run

    safe = "name: chosen\nservices: {}\n"
    blocked = _NAMED.format("ignored") + "    entrypoint: echo\n"
    root = _project(
        tmp_path,
        {
            "compose.yaml": _SERVICE + "    command: [pytest]\n",
            "compose.override.yml": safe,
            "compose.override.yaml": blocked,
        },
    )
    launch = ["docker", "compose", "run", "--rm", "frontend"]
    assert project_name(root, ".") == "chosen"
    assert resolve_run(root, ".", launch, ["pytest"]) == ["pytest"]
    assert not resolve_run(root, ".", launch)
    (root / "compose.override.yml").write_text(blocked)
    (root / "compose.override.yaml").write_text(safe)
    assert not resolve_run(root, ".", launch, ["pytest"])


async def test_executor_selects_default_manifest_and_rejects_shadowed_project(tmp_path):
    root = _project(
        tmp_path,
        {
            "compose.yaml": _NAMED.format("primary"),
            "docker-compose.yml": _SERVICE + "    entrypoint: echo\n",
            "ci.yml": _SERVICE,
        },
    )
    for prefix, dispatched in (
        ("docker compose", True),
        ("env COMPOSE_FILE=compose.yaml docker compose -f ci.yml", False),
        ("env COMPOSE_FILE=ci.yml docker compose -f compose.yaml", True),
    ):
        plan = _draft("npm test")
        plan.steps[0].title, plan.steps[0].verification = (
            "Run pytest in the frontend container",
            None,
        )
        turn = _shell_turn(prefix + " run --rm frontend pytest")
        turn[0].delta_content = "I can't run pytest locally. I'll retry in the frontend container."
        registry = CheckRegistry([ToolContent("3 passed in 0.1s")])
        registry.project_root = root
        turns = [turn, _text_turn("STATUS: completed")]
        await _executor(FakeProvider(turns), registry).execute(plan)
        assert bool(registry.executed) is dispatched
        assert (plan.status == PlanStatus.COMPLETED) is dispatched


# --- A pending host check keeps its project through save, restore and retry. ---
_DID_NOT_START = [
    CommandStartError("not installed", 1),
    SandboxBlocked("Command blocked: unavailable"),
]


@pytest.mark.parametrize("runner,output", _ADAPTER_RUNS[:6], ids=_ADAPTER_IDS[:6])
@pytest.mark.parametrize("failure", _DID_NOT_START, ids=["missing", "blocked"])
async def test_resumed_host_check_needs_local_evidence(tmp_path, runner, output, failure):
    root = _project(
        tmp_path,
        {
            "compose.yaml": _NAMED.format("shop"),
            "ci.yml": _NAMED.format("shop"),
            "other.yml": _NAMED.format("unrelated"),
        },
    )
    plan = _draft(runner)
    plan.steps[0].title, plan.steps[0].verification = "Run " + runner, None

    async def execute(command, result, *, dispatched=True):
        registry = CheckRegistry([result])
        registry.project_root = root
        provider = FakeProvider([_shell_turn(command), _text_turn("STATUS: completed")])
        await _executor(provider, registry).execute(plan)
        assert bool(registry.executed) is dispatched

    await execute(runner, failure)
    assert plan.status == PlanStatus.PAUSED
    for option in ("-p unrelated", "-f other.yml", "-f ci.yml"):
        plan = Plan.from_dict(json.loads(json.dumps(plan.to_dict())))
        command = f"docker compose {option} exec -T frontend {runner}"
        expected = option == "-f ci.yml"
        # Preflight and post-execution evidence use the same project boundary.
        text = f"I can't run `{runner}`. I'll retry."
        assert _retry_on_disk(root, text, command) is expected
        await execute(command, ToolContent(output), dispatched=expected)
        assert plan.status == (PlanStatus.COMPLETED if expected else PlanStatus.PAUSED)
        pending = plan.steps[0].to_dict()["pending_checks"]
        assert [c["command"] for c in pending] == ([] if expected else [runner])


@pytest.mark.parametrize("failure", _DID_NOT_START, ids=["missing", "blocked"])
@pytest.mark.parametrize(
    "selection",
    [
        "-p unrelated",
        "-f other.yml",
        "COMPOSE_FILE=other.yml",
        "DOCKER_CONTEXT=remote",
    ],
)
def test_review_reload_cannot_replace_pending_host_check_with_foreign_pass(
    tmp_path, failure, selection
):
    root = _project(tmp_path, {"compose.yaml": _SERVICE, "other.yml": _NAMED.format("other")})

    def record(command, result):
        step = _prose_step("Run pytest")
        return _observe(step, command, result, root=root)

    old = record("pytest", failure)
    foreign = record(_launch(selection, "exec", "pytest"), ToolContent("3 passed"))
    state = LoopState(task="review", config=LoopConfig(), checks=[old, foreign])
    restored = LoopState.from_json(state.to_json()).checks
    assert len(restored) == 2 and restored[1]["test_scope"]["project"]
    assert checks.combine_checks(restored) == restored
    local = record(_FRONT + "pytest", ToolContent("3 passed"))
    assert checks.combine_checks([*restored, local]) == [restored[1], local]


@pytest.mark.parametrize("runner,output", _ADAPTER_RUNS, ids=_ADAPTER_IDS)
@pytest.mark.parametrize(
    "prefix,local",
    [
        ("env COMPOSE_FILE=../outside.yml env COMPOSE_FILE=ci.yml", True),
        ("env COMPOSE_FILE=../outside.yml env -u COMPOSE_FILE", True),
        ("env COMPOSE_FILE=../outside.yml env --unset=COMPOSE_FILE", True),
        ("env COMPOSE_FILE=../outside.yml env -i", True),
        ("env COMPOSE_PROJECT_NAME=other env -u COMPOSE_PROJECT_NAME", True),
        ("env DOCKER_CONTEXT=other env --ignore-environment", True),
        ("env COMPOSE_FILE=ci.yml env COMPOSE_FILE=../outside.yml", False),
        ("env COMPOSE_FILE=../outside.yml env -i COMPOSE_FILE=other.yml", False),
        ("env DOCKER_HOST=tcp://elsewhere COMPOSE_FILE=../outside.yml env -u COMPOSE_FILE", False),
    ],
)
def test_project_classification_uses_final_environment(tmp_path, runner, output, prefix, local):
    root = _project(
        tmp_path,
        {"compose.yaml": _SERVICE, "ci.yml": _SERVICE, "other.yml": _NAMED.format("other")},
    )
    command = f"{prefix} docker compose exec frontend {runner}"
    title = f"Run {runner} in the frontend container"
    text = f"I can't run tests locally. I'll run {runner} in the frontend container."
    assert _on_disk(root, command, output, title) is local
    assert _retry_on_disk(root, text, command) is local


def test_final_selectors_do_not_weaken_exact_command_or_launch_binding():
    plain = _FRONT + _PW
    for prefix in ("env -u BASE_URL", "env BASE_URL=http://different"):
        assert (
            checks.exact_scope(prefix + " " + plain)["targets"]
            != checks.exact_scope(plain)["targets"]
        )
    before = "env COMPOSE_FILE=../private.yml env COMPOSE_FILE=ci.yml " + plain
    after = "env COMPOSE_FILE=ci.yml " + plain
    assert checks.exact_scope(before) == checks.exact_scope(after)
    assert checks.launch_selection(before) == checks.launch_selection(after)
    assert "private" not in json.dumps(checks.exact_scope(before))
    assert _retry(f"`{before}`", "I'll retry.", after)
    assert not _retry(f"`{before}`", "I'll retry.", plain)
    assert not _retry(f"`{before}`", "I'll retry.", "env COMPOSE_FILE=other.yml " + plain)


@pytest.mark.parametrize("runner,output", _ADAPTER_RUNS, ids=_ADAPTER_IDS)
@pytest.mark.parametrize(
    "prefix,shortened",
    [
        ("env COMPOSE_PROJECT_NAME=orig env CI=1 ", ""),
        ("env DOCKER_CONTEXT=remote env COMPOSE_FILE=ci.yml ", "env COMPOSE_FILE=ci.yml "),
        ("env COMPOSE_PROFILES=web,ci env CI=1 ", ""),
        ("env COMPOSE_FILE=other.yml env -u COMPOSE_FILE ", ""),
        ("env COMPOSE_PROJECT_NAME=other env -i ", ""),
        ("/usr/bin/env COMPOSE_PROJECT_NAME=orig /usr/bin/env CI=1 ", ""),
    ],
)
def test_recovery_preserves_wrapped_launch_in_both_clauses(runner, output, prefix, shortened):
    launch = prefix + _FRONT + runner
    other = shortened + _FRONT + runner
    for quote in ("`", ""):
        before = quote + launch + quote
        assert _retry(before, "I'll retry.", launch)
        assert not _retry(before, "I'll retry.", other)
        assert not _retry("tests locally", f"I'll run {before}.", other)
        assert not _settles(other, output, title=f"Run {before}")


@pytest.mark.parametrize("runner,output", _ADAPTER_RUNS, ids=_ADAPTER_IDS)
async def test_executor_preserves_the_original_project_with_nested_env(tmp_path, runner, output):
    root = _project(tmp_path, {"compose.yaml": _SERVICE})
    original = "env COMPOSE_PROJECT_NAME=orig env CI=1 " + _FRONT + runner
    for command in (_FRONT + runner, original):
        plan = _draft(runner)
        plan.steps[0].title, plan.steps[0].verification = "Run tests", None
        turn = _shell_turn(command)
        turn[0].delta_content = f"I can't run `{original}`. I'll retry."
        registry = CheckRegistry([ToolContent(output)])
        registry.project_root = root
        await _executor(FakeProvider([turn, _text_turn("STATUS: completed")]), registry).execute(
            plan
        )
        assert bool(registry.executed) is (command == original)
        assert (plan.status == PlanStatus.COMPLETED) is (command == original)


_EXACT_RETRIES = [(_CHROMIUM, _FIREFOX, _PLAYWRIGHT_OK), (_SMOKE, _SMOKE_PLAIN, _SMOKE_OK)]


@pytest.mark.parametrize("runner,other,output", _EXACT_RETRIES)
@pytest.mark.parametrize("failure", _DID_NOT_START, ids=["missing", "blocked"])
async def test_saved_exact_retry_settles_only_with_matching_evidence(
    tmp_path, runner, other, output, failure
):
    root = _project(tmp_path, {"compose.yaml": _SERVICE, "ci.yml": _SERVICE})
    plan = _draft(runner)
    plan.steps[0].title, plan.steps[0].verification = "Run tests in the frontend container", None
    for command, result in (
        (runner, failure),
        ("docker compose -p other exec frontend " + runner, ToolContent(output)),
        (_FRONT + other, ToolContent(output)),
        ("docker compose -f ci.yml exec -T frontend " + runner, ToolContent(output)),
    ):
        plan = Plan.from_dict(json.loads(json.dumps(plan.to_dict())))
        registry = CheckRegistry([result])
        registry.project_root = root
        turn = _shell_turn(command)
        complete = "-f ci.yml" in command
        if complete:
            turn[0].delta_content = f"I can't run `{runner}`. I'll retry in the frontend container."
        await _executor(FakeProvider([turn, _text_turn("STATUS: completed")]), registry).execute(
            plan
        )
        assert bool(registry.executed) is (command == runner or complete)
        assert plan.status == (PlanStatus.COMPLETED if complete else PlanStatus.PAUSED)
        pending = plan.steps[0].to_dict()["pending_checks"]
        if complete:
            assert not pending
        else:
            assert len(pending) == 1 and pending[0]["pending_exact_scope"] == checks.exact_scope(
                runner
            )
            assert "exact_scope" not in pending[0]


@pytest.mark.parametrize("runner,other,output", _EXACT_RETRIES)
@pytest.mark.parametrize("failure", _DID_NOT_START, ids=["missing", "blocked"])
def test_review_exact_retry_requires_matching_proven_run(runner, other, output, failure):
    from polyglot_ai.core.review.loop import _valid_check

    def record(command, result, folder=None):
        return _observe(_prose_step("Run tests"), command, result, workdir=folder)

    old = record(runner, failure)
    assert _valid_check(old) and "exact_scope" not in old
    assert not _valid_check(dict(old, pending_exact_scope={"raw": runner}))
    assert not _valid_check(dict(old, exact_scope=checks.exact_scope(runner)))
    assert runner not in json.dumps(old["pending_exact_scope"])
    state = LoopState(task="review", config=LoopConfig(), checks=[old])
    (pending,) = LoopState.from_json(state.to_json()).checks
    for command, result, folder in (
        (runner, "ok", None),
        (_FRONT + runner, "ok", None),
        (_FRONT + other, output, None),
        (_FRONT + runner, output, "elsewhere"),
        ("env BASE_URL=http://different " + _FRONT + runner, output, None),
        ("env DOCKER_CONTEXT=remote " + _FRONT + runner, output, None),
        ("docker compose -p other exec frontend " + runner, output, None),
    ):
        attempt = record(command, ToolContent(result), folder)
        assert pending in checks.combine_checks([pending, attempt])
    local = record(_FRONT + runner, ToolContent(output))
    assert checks.combine_checks([pending, local]) == [local]
    # An actual failure still requires the original launch.
    failed = record(runner, ToolFailure("failed", exit_code=1))
    assert not failed.get("pending_exact_scope")
    assert checks.combine_checks([failed, local]) == [failed, local]


def test_exact_retry_damaged_plan_fingerprint_keeps_the_original_obligation():
    plan = _draft(_PW)
    _observe(plan.steps[0], _PW, _DID_NOT_START[0])
    saved = plan.to_dict()
    saved["steps"][0]["pending_checks"][0]["pending_exact_scope"] = {"bad": "data"}
    step = Plan.from_dict(saved).steps[0]
    _observe(step, _PW_FRONT, ToolContent(_PLAYWRIGHT_OK))
    assert "pending_exact_scope" not in step.checks[0]
    assert not step.checks[0]["passed"]
    _observe(step, _PW, ToolContent(_PLAYWRIGHT_OK))
    assert all(c["passed"] for c in step.checks)


@pytest.mark.parametrize("runner,output", _ADAPTER_RUNS[-2:], ids=_ADAPTER_IDS[-2:])
@pytest.mark.parametrize("failure", _DID_NOT_START, ids=["missing", "blocked"])
def test_legacy_exact_retry_restores_only_a_verified_host_identity(runner, output, failure):
    plan = _draft(runner)
    old = _observe(plan.steps[0], runner, failure)
    old.pop("pending_exact_scope")
    local = _observe(_prose_step("Run tests"), _FRONT + runner, ToolContent(output))
    for label in (runner, runner + "…"):
        old["command"] = label
        state = LoopState(task="review", config=LoopConfig(), checks=[old])
        for saved in (
            LoopState.from_json(state.to_json()).checks,
            Plan.from_dict(json.loads(json.dumps(plan.to_dict()))).steps[0].checks,
        ):
            assert ("pending_exact_scope" in saved[0]) is (label == runner)
            assert (checks.combine_checks([*saved, local]) == [local]) is (label == runner)


@pytest.mark.parametrize("runner,other,proof", _EXACT_RETRIES)
@pytest.mark.parametrize("prefix", ["", _FRONT], ids=["host", "compose"])
async def test_exact_failure_needs_proof_after_plan_resume(tmp_path, runner, other, proof, prefix):
    root = _project(tmp_path, {"compose.yaml": _SERVICE})
    command = prefix + runner
    plan = _draft(runner)
    plan.steps[0].title, plan.steps[0].verification = "Run tests", None
    for attempts, complete in (
        ([(command, ToolFailure("failed", exit_code=1))], False),
        ([(command, ToolContent("ok")), ("pytest", ToolContent(_PYTEST_OK))], False),
        ([(command, ToolContent("")), (prefix + other, ToolContent(proof))], False),
        ([(command, ToolContent(proof))], True),
    ):
        plan = Plan.from_dict(json.loads(json.dumps(plan.to_dict())))
        registry = CheckRegistry([result for _, result in attempts])
        registry.project_root = root
        turns = [_shell_turn(name) for name, _ in attempts] + [_text_turn("STATUS: completed")]
        await _executor(FakeProvider(turns), registry).execute(plan)
        assert len(registry.executed) == len(attempts)
        assert plan.status == (PlanStatus.COMPLETED if complete else PlanStatus.PAUSED)
        pending = plan.steps[0].to_dict()["pending_checks"]
        assert [check["command"] for check in pending] == ([] if complete else [command])
    assert plan.steps[0].checks[0]["attempts"] == ["failed", "incomplete", "incomplete"]


@pytest.mark.parametrize("runner,other,proof", _EXACT_RETRIES)
@pytest.mark.parametrize("first", ["exit", "reported", "stale"])
def test_reloaded_loop_keeps_exact_failure_until_proven(runner, other, proof, first):
    def record(command, result):
        return dict(_observe(_prose_step("Run tests"), command, result), tree="current")

    failed = record(runner, ToolFailure("failed", exit_code=1))
    if first == "reported":
        failed = record(runner, ToolContent("1 failed in 1.2s"))
    elif first == "stale":
        failed = dict(record(runner, ToolContent(proof)), passed=False, tree="old")
    assert not failed["passed"]
    state = LoopState(task="Verify", config=LoopConfig(), last_tree="current", checks=[failed])
    quiet = record(runner, ToolContent("ok"))
    # Existing custom harnesses can still exit successfully without
    # earning browser or workflow credit when there is no prior failure.
    assert quiet["passed"] and not quiet["observations"] and "exact_scope" not in quiet
    for attempt in (quiet, record(other, ToolContent(proof)), quiet):
        state = LoopState.from_json(state.to_json())
        state.checks = checks.combine_checks([*state.checks, attempt])
        assert state.needs_checks() and not state.checks_ok()
        assert "verification incomplete" in checks_summary(state)
    state.checks = checks.combine_checks([*state.checks, record(runner, ToolContent(proof))])
    assert state.checks_ok() and not state.needs_checks()


@pytest.mark.parametrize("runner,other,proof", _EXACT_RETRIES)
@pytest.mark.parametrize(
    "original,proposed,allowed",
    [
        (_FRONT, "", False),
        (_FRONT, "docker compose exec backend ", False),
        (_FRONT, "docker exec frontend ", False),
        (_FRONT, "podman compose exec frontend ", False),
        (_FRONT, "docker compose run --rm frontend ", False),
        (_FRONT, "docker compose exec -T frontend ", True),
        ("docker compose -p shop exec frontend ", "docker compose -p shop exec backend ", False),
        ("docker compose -p shop exec frontend ", "docker compose -p shop exec -T frontend ", True),
        (
            "env COMPOSE_FILE=ci.yml " + _FRONT,
            "env COMPOSE_FILE=ci.yml docker compose exec backend ",
            False,
        ),
        ("", _FRONT, True),
    ],
)
async def test_announced_retry_respects_original_exact_launch(
    runner, other, proof, original, proposed, allowed
):
    command = proposed + runner
    prose = f"I can't run `{original}{runner}`. I'll run `{command}`."
    assert await _lifecycle("Run tests", prose, command, proof) == (allowed, allowed)


@pytest.mark.parametrize("runner,other,proof", _EXACT_RETRIES)
def test_retry_cannot_redirect_an_original_service_named_in_prose(runner, other, proof):
    operation = f"`{runner}` in the frontend container"
    wrong = "docker compose exec backend " + runner
    assert not _retry(operation, f"I'll run `{wrong}`.", wrong)
    assert not _retry(operation, "I'll retry in the backend container.", wrong)
    assert _retry(operation, f"I'll run `{_FRONT}{runner}`.", _FRONT + runner)


@pytest.mark.parametrize("goal", ["functional", "runtime", "browser", "persistence"])
def test_explicit_smoke_failure_survives_reload_and_unrelated_pass(goal):
    step = _prose_step("Run tests")
    failed = _observe(step, _SMOKE, ToolContent(f"PASS functional\nFAIL {goal}\nPASS runtime"))
    assert failed["exit"] == 0 and not failed["passed"]
    assert failed["test_result"] == "failed" and not failed["observations"]
    assert "exact_scope" not in failed
    _observe(step, "pytest", ToolContent(_PYTEST_OK))
    assert plan_verification.outstanding(step)
    state = LoopState(task="Check", config=LoopConfig(), checks=step.checks)
    saved = LoopState.from_json(state.to_json())
    assert saved.needs_checks() and not saved.checks_ok()
    fixed = _result(_SMOKE, _SMOKE_OK + f"PASS {goal}\n")
    saved.checks = checks.combine_checks([*saved.checks, fixed])
    assert saved.checks_ok()


@pytest.mark.parametrize(
    "text", ["custom output", "test name: FAIL functional", "FAIL functional label", "no failures"]
)
def test_custom_output_is_not_an_explicit_smoke_verdict(text):
    check = _result(_SMOKE, text)
    assert check["passed"] and not check["observations"]


_RECOVERY_RUNS = [(_CHROMIUM, _PLAYWRIGHT_OK), (_SMOKE, _SMOKE_OK), ("pytest", _PYTEST_OK)]


@pytest.mark.parametrize("runner,output", _RECOVERY_RUNS)
@pytest.mark.parametrize(
    "failure", [*_DID_NOT_START, ToolFailure("failed", 1)], ids=["missing", "blocked", "failed"]
)
@pytest.mark.parametrize("generic", [False, True])
async def test_saved_step_binds_automatic_retry_even_if_message_omits_service(
    runner, output, failure, generic
):
    plan = _draft(runner)
    plan.steps[0].title, plan.steps[0].verification = "Run tests", None
    _observe(plan.steps[0], _FRONT + runner, failure)
    for service in ("backend", "frontend"):
        restored = Plan.from_dict(json.loads(json.dumps(plan.to_dict())))
        command = f"docker compose exec {service} {runner}"
        action = _shell_turn(command)
        if generic:
            action[0].delta_content = f"I can't run tests locally. I'll run `{command}`."
        else:
            action[
                0
            ].delta_content = f"I can't run `{runner}`. I'll retry in the {service} container."
        registry = CheckRegistry([ToolContent(output)])
        await _executor(FakeProvider([action, _text_turn("STATUS: completed")]), registry).execute(
            restored
        )
        assert bool(registry.executed) is (service == "frontend")
        assert (restored.status == PlanStatus.COMPLETED) is (service == "frontend")


@pytest.mark.parametrize("runner,output", _RECOVERY_RUNS)
@pytest.mark.parametrize(
    "announcement",
    [
        "I'll retry the tests.",
        "I'll retry in the {service} container.",
        "I'll rerun the tests in the {service} container.",
        "Retrying `{command}`.",
        "I'll retry `{runner}`.",
    ],
)
async def test_standalone_retry_preserves_saved_service(runner, output, announcement):
    plan = _draft(runner)
    plan.steps[0].title, plan.steps[0].verification = "Run tests", None
    _observe(plan.steps[0], _FRONT + runner, _DID_NOT_START[0])
    for service in ("frontend", "backend"):
        restored = Plan.from_dict(json.loads(json.dumps(plan.to_dict())))
        command = f"docker compose exec {service} {runner}"
        turn = _shell_turn(command)
        turn[0].delta_content = announcement.format(service=service, command=command, runner=runner)
        registry = CheckRegistry([ToolContent(output)])
        await _executor(FakeProvider([turn, _text_turn("STATUS: completed")]), registry).execute(
            restored
        )
        assert bool(registry.executed) is (service == "frontend")
        assert (restored.status == PlanStatus.COMPLETED) is (service == "frontend")


@pytest.mark.parametrize("runner,output", _RECOVERY_RUNS)
async def test_standalone_retry_must_also_match_spoken_service(runner, output):
    prose = "I'll retry in the backend container."
    assert await _lifecycle("Run tests", prose, _FRONT + runner, output) == (False, False)


@pytest.mark.parametrize(
    "announced",
    ["npx playwright test --project=firefox", "docker compose exec backend " + _CHROMIUM],
)
async def test_saved_service_cannot_hide_a_different_retry_announcement(announced):
    plan = _draft(_CHROMIUM)
    plan.steps[0].title, plan.steps[0].verification = "Run tests", None
    _observe(plan.steps[0], _FRONT + _CHROMIUM, _DID_NOT_START[0])
    turn = _shell_turn(_FRONT + _CHROMIUM)
    turn[0].delta_content = f"I'll retry `{announced}`."
    registry = CheckRegistry([ToolContent(_PLAYWRIGHT_OK)])
    await _executor(FakeProvider([turn, _text_turn("STATUS: completed")]), registry).execute(plan)
    assert not registry.executed and plan.status == PlanStatus.PAUSED


async def test_standalone_retry_leaves_other_tasks_alone():
    assert await _lifecycle("Read file", "I'll retry reading the file.", "cat README.md", "ok") == (
        True,
        True,
    )


@pytest.mark.parametrize("runner,output", _RECOVERY_RUNS)
@pytest.mark.parametrize("source", ["title", "description", "verification"])
async def test_declared_location_applies_before_retry_dispatch(source, runner, output):
    for service in ("frontend", "backend"):
        plan = _draft(runner)
        step = plan.steps[0]
        step.title, step.verification = "Run tests", None
        if source == "verification":
            step.verification, step.verification_mode = _FRONT + runner, "exact"
        else:
            setattr(step, source, "Run tests in the frontend container")
        command = f"docker compose exec {service} {runner}"
        action = _shell_turn(command)
        action[0].delta_content = f"I can't run tests locally. I'll run `{command}`."
        registry = CheckRegistry([ToolContent(output)])
        await _executor(FakeProvider([action, _text_turn("STATUS: completed")]), registry).execute(
            plan
        )
        assert bool(registry.executed) is (service == "frontend")
        assert (plan.status == PlanStatus.COMPLETED) is (service == "frontend")


@pytest.mark.parametrize("runner,output", _RECOVERY_RUNS[:2])
@pytest.mark.parametrize("prefix", [_FRONT, "docker compose -p shop exec frontend "])
async def test_spoken_retry_destination_cannot_conflict_with_explicit_launch(
    runner, output, prefix
):
    command = prefix + runner
    for service in ("backend", "frontend"):
        prose = f"I can't run `{command}`. I'll retry in the {service} container."
        expected = service == "frontend"
        assert await _lifecycle("Run tests", prose, command, output) == (expected, expected)


async def test_wrong_step_destination_stops_entire_automatic_retry_batch():
    plan = _draft("npm test")
    step = plan.steps[0]
    step.title, step.verification = "Run tests in the frontend container", None
    first, second = _FRONT + "npm test", "docker compose exec backend pytest"
    turn = _shell_turn(first)
    turn[0].delta_content = f"I can't run tests locally. I'll run `{first}` and `{second}`."
    turn[0].tool_calls.append(dict(_shell_turn(second)[0].tool_calls[0], id="second", index=1))
    registry = CheckRegistry([ToolContent(_JEST), ToolContent(_PYTEST_OK)])
    await _executor(FakeProvider([turn, _text_turn("STATUS: completed")]), registry).execute(plan)
    assert not registry.executed and plan.status == PlanStatus.PAUSED


@pytest.mark.parametrize("runner,output", _RECOVERY_RUNS)
@pytest.mark.parametrize("project", ["shop", "unrelated"])
async def test_saved_project_accepts_only_its_own_shortened_retry(runner, output, project):
    plan = _draft(runner)
    step = plan.steps[0]
    step.title, step.verification = "Run tests", None
    original = "docker compose -p shop exec frontend " + runner
    _observe(step, original, _DID_NOT_START[0])
    plan = Plan.from_dict(json.loads(json.dumps(plan.to_dict())))
    turn = _shell_turn(f"docker compose -p {project} exec frontend {runner}")
    turn[0].delta_content = f"I can't run `{runner}`. I'll retry in the frontend container."
    registry = CheckRegistry([ToolContent(output)])
    await _executor(FakeProvider([turn, _text_turn("STATUS: completed")]), registry).execute(plan)
    assert bool(registry.executed) is (project == "shop")
    assert (plan.status == PlanStatus.COMPLETED) is (project == "shop")


# --- Recovery decisions must agree before dispatch, after reload and at completion. ---


@pytest.mark.parametrize("runner,output", _RECOVERY_RUNS)
@pytest.mark.parametrize("selection", ["-f ci.yml", "COMPOSE_FILE=ci.yml", ""])
@pytest.mark.parametrize("changed", [False, True])
async def test_recovery_binds_resolved_project_across_reload(
    tmp_path, runner, output, selection, changed
):
    root = _project(
        tmp_path, {"compose.yaml": _NAMED.format("shop"), "ci.yml": _NAMED.format("shop")}
    )
    cmd = _launch(selection, "exec", runner)
    plan = _draft(runner)
    step = plan.steps[0]
    step.title, step.verification = "Run tests", None
    old = _observe(step, cmd, _DID_NOT_START[0], root=root)
    assert "shop" not in json.dumps(old)
    restored = Plan.from_dict(json.loads(json.dumps(plan.to_dict())))
    if changed:
        (root / ("ci.yml" if selection else "compose.yaml")).write_text(_NAMED.format("other"))
    turn = _shell_turn(cmd)
    turn[0].delta_content = "I'll retry in the frontend container."
    registry = CheckRegistry([ToolContent(output)])
    registry.project_root = root
    await _executor(FakeProvider([turn, _text_turn("STATUS: completed")]), registry).execute(
        restored
    )
    assert bool(registry.executed) is not changed
    assert (restored.status == PlanStatus.COMPLETED) is not changed
    # A separately collected result must obey the same binding, with distinct citations.
    state = LoopState(task="Test", config=LoopConfig(), checks=[old])
    saved = LoopState.from_json(state.to_json())
    new = _observe(_prose_step("Run tests"), cmd, ToolContent(output), root=root)
    loop_verification.assign_ids(saved.checks, [new])
    assert (saved.checks[0]["check_id"] != new["check_id"]) is changed
    saved.checks = checks.combine_checks([*saved.checks, new])
    assert saved.checks_ok() is not changed
    assert len(saved.checks) == (2 if changed else 1)


@pytest.mark.parametrize(
    "prefix", ["docker compose -p pinned", "env COMPOSE_PROJECT_NAME=pinned docker compose"]
)
def test_explicit_project_takes_precedence_over_changed_manifest(tmp_path, prefix):
    root = _project(tmp_path, {"compose.yaml": _NAMED.format("shop")})
    cmd = prefix + " exec frontend pytest"
    step = _prose_step("Run tests")
    _observe(step, cmd, ToolFailure("1 failed", 1), root=root)
    (root / "compose.yaml").write_text(_NAMED.format("changed"))
    _observe(step, cmd, ToolContent(_PYTEST_OK), root=root)
    assert not plan_verification.outstanding(step)


async def test_recovery_rechecks_compose_project_after_approval(tmp_path):
    root = _project(tmp_path, {"compose.yaml": _NAMED.format("shop")})
    plan = _draft("pytest")
    step = plan.steps[0]
    step.title, step.verification = "Run tests", None
    cmd = _FRONT + "pytest"
    _observe(step, cmd, _DID_NOT_START[0], root=root)
    registry = CheckRegistry([ToolContent(_PYTEST_OK)])
    registry.project_root = root
    registry._auto_approved = False

    async def approve(name, args):
        (root / "compose.yaml").write_text(_NAMED.format("other"))
        return True

    provider = FakeProvider([_shell_turn(cmd), _text_turn("STATUS: completed")])
    await _executor(provider, registry).execute(plan, on_tool_approval=approve)
    assert not registry.executed and plan.status == PlanStatus.PAUSED
    assert "changed during approval" in step.result


@pytest.mark.parametrize("goal", ["runtime", "functional", "browser", "persistence"])
@pytest.mark.parametrize("marker", ["FAIL", "FAILED"])
def test_failed_smoke_goals_need_matching_positive_evidence_after_reload(goal, marker):
    padding = "line\n" * 2000
    failed = _bounded_output((padding + marker + " " + goal + "\n" + padding).encode())
    plan = _draft(_SMOKE)
    plan.steps[0].title = f"Run `{_SMOKE}`"
    _observe(plan.steps[0], _SMOKE, failed)
    plan = Plan.from_dict(json.loads(json.dumps(plan.to_dict())))
    step = plan.steps[0]
    other = "functional" if goal != "functional" else "browser"
    for text in ("1 passed", "PASS " + other, "ok"):
        _observe(step, _SMOKE, ToolContent(text))
        assert goal in plan_verification.outstanding(step)
        assert not step.checks[0]["passed"] and not step.checks[0]["observations"]
        assert "exact_scope" not in step.checks[0]
        state = LoopState(task="Test", config=LoopConfig(), checks=step.checks)
        restored = LoopState.from_json(state.to_json())
        assert not restored.checks_ok() and goal in checks_summary(restored)
    _observe(step, _SMOKE, ToolContent("PASS functional\nPASS " + goal))
    assert not plan_verification.outstanding(step)


def test_successive_smoke_failures_need_one_complete_rerun():
    step = _prose_step("Run tests")
    for text in (
        "FAIL persistence",
        "FAIL browser",
        "PASS browser",
        "PASS functional\nPASS persistence",
    ):
        _observe(step, _SMOKE, ToolContent(text))
        assert plan_verification.outstanding(step)
    assert step.checks[0]["failed_goals"] == ["browser", "persistence"]
    _observe(step, _SMOKE, ToolContent("PASS browser\nPASS persistence"))
    assert not plan_verification.outstanding(step)


@pytest.mark.parametrize("runner,output", _RECOVERY_RUNS)
@pytest.mark.parametrize(
    "words",
    [
        "",
        "I'll run the tests again in the backend container.",
        "I'll try the backend container instead.",
        "The frontend test failed. I'll run it in the backend container.",
    ],
)
async def test_pending_retry_cannot_redirect_by_changing_the_wording(runner, output, words):
    plan = _draft(runner)
    step = plan.steps[0]
    step.title, step.verification = "Run tests", None
    _observe(step, _FRONT + runner, _DID_NOT_START[0])
    restored = Plan.from_dict(json.loads(json.dumps(plan.to_dict())))
    turn = _shell_turn("docker compose exec backend " + runner)
    turn[0].delta_content = words
    registry = CheckRegistry([ToolContent(output)])
    registry._auto_approved = False

    async def approve(*args):
        pytest.fail("Conflicting retry reached approval")

    await _executor(FakeProvider([turn]), registry).execute(restored, on_tool_approval=approve)
    assert not registry.executed and restored.status == PlanStatus.PAUSED


@pytest.mark.parametrize("full_first", [True, False])
async def test_required_full_run_and_pending_target_can_progress_in_either_order(full_first):
    plan = _draft("pytest")
    target = "pytest tests/test_login.py"
    _observe(plan.steps[0], target, ToolFailure("1 failed", 1))
    plan = Plan.from_dict(json.loads(json.dumps(plan.to_dict())))
    commands = ["pytest", target] if full_first else [target, "pytest"]
    registry = CheckRegistry([ToolContent(_PYTEST_OK), ToolContent(_PYTEST_OK)])
    for index, cmd in enumerate(commands):
        action = _shell_turn(cmd)
        action[0].delta_content = f"I'll retry `{cmd}`."
        provider = FakeProvider([action, _text_turn("STATUS: completed")])
        await _executor(provider, registry).execute(plan)
        assert len(registry.executed) == index + 1
        assert plan.status == (PlanStatus.PAUSED if not index else PlanStatus.COMPLETED)


@pytest.mark.parametrize("first", ["frontend", "backend"])
async def test_step_retries_each_runner_in_its_own_declared_location(first):
    plan = _draft("pytest")
    step = plan.steps[0]
    step.title = "Run pytest in the backend container"
    step.description = "Run npm test in the frontend container"
    step.verification = None
    commands = {"frontend": _FRONT + "npm test", "backend": "docker compose exec backend pytest"}
    for command in commands.values():
        _observe(step, command, ToolFailure("1 failed", 1))
    restored = Plan.from_dict(json.loads(json.dumps(plan.to_dict())))
    order = [first, "backend" if first == "frontend" else "frontend"]
    turns = []
    outputs = []
    for service in order:
        action = _shell_turn(commands[service])
        action[0].delta_content = f"I'll retry in the {service} container."
        turns.append(action)
        outputs.append(ToolContent(_JEST if service == "frontend" else _PYTEST_OK))
    registry = CheckRegistry(outputs)
    await _executor(FakeProvider([*turns, _text_turn("STATUS: completed")]), registry).execute(
        restored
    )
    assert len(registry.executed) == 2 and restored.status == PlanStatus.COMPLETED


@pytest.mark.parametrize("runner,output", _RECOVERY_RUNS)
async def test_implicit_retry_honors_conflicting_spoken_destination(runner, output):
    plan = _draft(runner)
    step = plan.steps[0]
    step.title, step.verification = "Run tests", None
    _observe(step, _FRONT + runner, _DID_NOT_START[0])
    turn = _shell_turn(_FRONT + runner)
    turn[0].delta_content = "I'll try the backend container instead."
    registry = CheckRegistry([ToolContent(output)])
    await _executor(FakeProvider([turn]), registry).execute(plan)
    assert not registry.executed and plan.status == PlanStatus.PAUSED


@pytest.mark.parametrize("new_name", ["shop", "unrelated"])
@pytest.mark.parametrize("explicit", [False, True])
def test_service_alias_repair_preserves_only_the_same_project(tmp_path, new_name, explicit):
    alias = (
        _NAMED.format("shop")
        + "    environment: &opts\n      CI: '1'\n  worker:\n    environment: *opts\n"
    )
    filename = "ci.yml" if explicit else "compose.yaml"
    root = _project(tmp_path, {"compose.yaml": _NAMED.format("shop"), filename: alias})
    cmd = _launch("-f ci.yml" if explicit else "", "run --rm", "php artisan test")
    failed = _observe(_prose_step("Run tests"), cmd, ToolFailure("1 failed", 1), root=root)
    assert failed["unresolved_runner"] and not failed["passed"]
    if explicit:
        assert checks.other_stack(cmd, root, ".")
    (root / filename).write_text(_NAMED.format(new_name))
    passed = _observe(_prose_step("Run tests"), cmd, ToolContent("7 passed"), root=root)
    assert passed["passed"]
    reconciled = checks.combine_checks([failed, passed])
    if new_name == "shop":
        assert len(reconciled) == 1 and reconciled[0]["attempts"] == ["failed"]
    else:
        assert reconciled == [failed, passed]


# --- Cross-check the saved obligations, the proposed tools and the final evidence. ---


async def _resume_checks(plan, root, actions, *, allow):
    """Drive a real save/reload and count approvals as well as executions."""
    restored = Plan.from_dict(json.loads(json.dumps(plan.to_dict())))
    turns, results, approvals = [], [], []
    for message, batch in actions:
        turn = _shell_turn(batch[0][0])
        turn[0].delta_content = message
        for index, (cmd, result) in enumerate(batch):
            if index:
                extra = _shell_turn(cmd)[0].tool_calls[0]
                turn[0].tool_calls.append(dict(extra, id=f"extra{index}", index=index))
            results.append(ToolContent(result))
        turns.append(turn)

    async def approve(name, args):
        approvals.append(json.loads(args)["command"])
        return True

    registry = CheckRegistry(results)
    registry._auto_approved = False
    registry.project_root = root
    provider = FakeProvider([*turns, _text_turn("STATUS: completed")])
    await _executor(provider, registry).execute(restored, on_tool_approval=approve)
    expected = [cmd for _, batch in actions for cmd, _ in batch] if allow else []
    assert approvals == expected
    assert [json.loads(args)["command"] for _, args in registry.executed] == expected
    return restored


@pytest.mark.parametrize("runner,output", _RECOVERY_RUNS)
@pytest.mark.parametrize("selection", ["", "-f ci.yml", "COMPOSE_FILE=ci.yml"])
@pytest.mark.parametrize("pinned", [False, True])
async def test_unknown_compose_projects_cannot_settle_each_other(
    tmp_path, runner, output, selection, pinned
):
    name = "ci.yml" if selection else "compose.yaml"
    root = _project(tmp_path, {name: "name: ${STACK:-blue}\n" + _SERVICE})
    command = _launch(selection + (" -p known" if pinned else ""), "exec", runner)
    plan = _draft(runner)
    step = plan.steps[0]
    step.title, step.verification = "Run tests", None
    failed = _observe(step, command, ToolFailure("1 failed", 1), root=root)
    state = LoopState(task="Verify", config=LoopConfig(), checks=[failed])
    state = LoopState.from_json(state.to_json())
    (root / name).write_text("name: ${STACK:-green}\n" + _SERVICE)
    actions = [("I'll retry in the frontend container.", [(command, output)])]
    restored = await _resume_checks(plan, root, actions, allow=pinned)
    assert (restored.status == PlanStatus.COMPLETED) is pinned
    # Independent results reaching the review loop must use the same decision.
    later = _observe(_prose_step("Run tests"), command, ToolContent(output), root=root)
    state.checks = checks.combine_checks([*state.checks, later])
    assert state.checks_ok() is pinned
    if not pinned:
        assert not checks.can_retry(later, failed)
        assert not any(c["passed"] for c in state.checks)


@pytest.mark.parametrize(
    "words",
    [
        "I'll retry pytest in the frontend container.",
        "I'll run pytest in the frontend container.",
        "I'll run pytest again in the frontend container.",
    ],
)
@pytest.mark.parametrize("other", ["npm test", "npm run build", "php artisan test"])
@pytest.mark.parametrize("mixed", [False, True])
async def test_named_recovery_checks_every_proposed_tool_before_approval(words, other, mixed):
    plan = _draft("pytest")
    step = plan.steps[0]
    step.title, step.verification = "Run pytest in the frontend container", None
    _observe(step, _FRONT + "pytest", _DID_NOT_START[0])
    batch = [("docker compose exec backend " + other, "3 passed")]
    if mixed:
        batch.insert(0, (_FRONT + "pytest", _PYTEST_OK))
    restored = await _resume_checks(plan, None, [(words, batch)], allow=False)
    assert restored.status == PlanStatus.PAUSED and not restored.steps[0].checks[0]["passed"]


@pytest.mark.parametrize(
    "label,allowed",
    [
        ("pytest again", True),
        ("`pytest` again", True),
        ("pytest 'again'", False),
        ("`pytest again`", False),
        ("pytest -k again", False),
        ("pytest tests/again", False),
    ],
)
async def test_retry_prose_preserves_literal_again_selectors(label, allowed):
    plan = _draft("pytest")
    step = plan.steps[0]
    step.title, step.verification = "Run pytest in the frontend container", None
    command = _FRONT + "pytest"
    _observe(step, command, _DID_NOT_START[0])
    actions = [(f"I'll run {label} in the frontend container.", [(command, _PYTEST_OK)])]
    restored = await _resume_checks(plan, None, actions, allow=allowed)
    assert (restored.status == PlanStatus.COMPLETED) is allowed


@pytest.mark.parametrize("runner,output", _RECOVERY_RUNS)
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("field", ["description", "verification"])
async def test_same_runner_requirements_in_separate_fields_are_independent(
    runner, output, reverse, field
):
    plan = _draft(runner)
    step = plan.steps[0]
    step.title = f"Run `{runner}` in the frontend container"
    step.verification, step.verification_mode = None, "exact"
    if field == "description":
        step.description = f"Run `{runner}` in the backend container"
    else:
        step.verification = "docker compose exec backend " + runner
    order = ["backend", "frontend"] if reverse else ["frontend", "backend"]
    actions = []
    for service in order:
        command = f"docker compose exec {service} {runner}"
        _observe(step, command, ToolFailure("1 failed", 1))
        actions.append((f"I'll retry in the {service} container.", [(command, output)]))
    partial = await _resume_checks(plan, None, actions[:1], allow=True)
    assert partial.status == PlanStatus.PAUSED and plan_verification.outstanding(partial.steps[0])
    wrong = [
        ("I'll retry in the worker container.", [(f"docker compose exec worker {runner}", output)])
    ]
    assert (await _resume_checks(plan, None, wrong, allow=False)).status == PlanStatus.PAUSED
    assert (await _resume_checks(plan, None, actions, allow=True)).status == PlanStatus.COMPLETED


@pytest.mark.parametrize("goal", ["browser", "persistence"])
@pytest.mark.parametrize("proven", [False, True])
async def test_repaired_service_must_prove_the_original_failed_assertion(tmp_path, goal, proven):
    manifest = "services:\n  api:\n    build: .\n"
    root = _project(
        tmp_path,
        {
            "compose.yaml": manifest
            + "    environment: &opts\n      CI: '1'\n  worker:\n    environment: *opts\n",
            "Dockerfile": "FROM node\nWORKDIR /app\nCOPY package.json .\n",
            "package.json": json.dumps({"scripts": {"test:e2e": "npx playwright test"}}),
        },
    )
    command = "docker compose run --rm api npm run test:e2e"
    plan = _draft("pytest")
    step = plan.steps[0]
    step.title, step.verification = "Run tests", None
    failed = _observe(step, command, ToolFailure(f"FAIL {goal}", 1), root=root)
    assert failed["unresolved_runner"] and failed["failed_goals"] == [goal]
    state = LoopState(task="Verify", config=LoopConfig(), checks=[dict(failed, check_id=7)])
    state = LoopState.from_json(state.to_json())
    (root / "compose.yaml").write_text(manifest)
    output = "7 passed\nPASS " + (goal if proven else "functional")
    passed = _observe(_prose_step("Run tests"), command, ToolContent(output), root=root)
    assert passed["original_identity"] == failed["identity"] != passed["identity"]
    state.checks = checks.combine_checks([*state.checks, passed])
    assert state.checks_ok() is proven
    if proven:
        assert len(state.checks) == 1 and state.checks[0]["check_id"] == 7
        assert state.checks[0]["attempts"] == ["failed"]
    else:
        assert state.checks[0]["failed_goals"] == [goal]
    restored = await _resume_checks(
        plan, root, [("I'll retry in the api container.", [(command, output)])], allow=True
    )
    assert (restored.status == PlanStatus.COMPLETED) is proven


@pytest.mark.parametrize(
    "expected,flaky,unexpected,skipped,result",
    [
        (0, 0, 0, 1, "skipped"),
        (0, 0, 0, 0, "empty"),
        (1, 0, 0, 1, "passed"),
        (1, 0, 1, 0, "failed"),
        (0, 1, 0, 0, "passed"),
        (True, 0, 0, 0, "incomplete"),
    ],
)
@pytest.mark.parametrize(
    "command",
    ["npx playwright test", "docker compose run --rm web npx playwright test", "npm run test:e2e"],
)
async def test_playwright_json_in_every_verification_path(
    tmp_path, monkeypatch, command, expected, flaky, unexpected, skipped, result
):
    text = json.dumps(
        {
            "suites": [{"title": "1 failed 3 passed" + "x" * 11000}],
            "errors": [],
            "stats": {
                "expected": expected,
                "flaky": flaky,
                "unexpected": unexpected,
                "skipped": skipped,
            },
        },
        indent=2,
    )
    output = _bounded_output(("> test\n> playwright test\n" + text).encode())
    assert "1 failed" not in repr(output.runner_results)

    async def run(*args, **kw):
        return output, 0

    monkeypatch.setattr(Sandbox, "exec_command", run)
    monkeypatch.setattr(published, "_program_problem", lambda *a: "")
    passed = result == "passed"
    status = await published.run_in_copy(tmp_path, command)
    assert status == ("passed" if passed else "failed" if result == "failed" else "incomplete")
    review = _result(command, output)
    assert review["test_result"] == result
    assert review["passed"] == passed
    assert bool(review["observations"]) == passed
    step = _prose_step("Run " + command)
    check = _observe(step, command, ToolContent(text))
    assert check["passed"] == passed
    if passed:
        assert review["reported_tests"] == expected + flaky


@pytest.mark.parametrize(
    "cmd,proof",
    [
        ("npx playwright test", "2 passed (1.1s)"),
        ("python scripts/smoke_test.py", "PASS functional"),
    ],
)
def test_compose_workflows_reject_a_quiet_entrypoint_across_consumers(cmd, proof):
    command = "docker compose exec frontend " + cmd
    for text, passed in [("service online", False), (proof, True)]:
        assert _result(command, text)["passed"] == passed
        assert (
            _observe(_prose_step("Run " + command), command, ToolContent(text))["passed"] == passed
        )


@pytest.mark.parametrize("outcome", ["skipped", "passed", "failed"])
@pytest.mark.parametrize(
    "before,after",
    [
        ('{"event":"boot"}\n', "\n> web@1 posttest:e2e\n> node clean.js\n123\n"),
        ("npm pretest\n", "\nDone in 1s"),
        ("", '\n{"event":"done"}'),
    ],
)
async def test_playwright_report_survives_npm_hooks(tmp_path, monkeypatch, before, after, outcome):
    cmd = "npm run test:e2e"
    report = {
        "suites": [{"title": "1 failed\nFAIL persistence"}],
        "stats": {
            "expected": int(outcome == "passed"),
            "unexpected": int(outcome == "failed"),
            "flaky": 0,
            "skipped": int(outcome == "skipped"),
        },
    }
    output = before + json.dumps(report, indent=2) + after

    async def run(*a, **kw):
        return output, 0

    monkeypatch.setattr(Sandbox, "exec_command", run)
    monkeypatch.setattr(published, "_program_problem", lambda *a: "")
    assert _result(cmd, output)["test_result"] == outcome
    assert _observe(_prose_step("Run " + cmd), cmd, ToolContent(output))["passed"] == (
        outcome == "passed"
    )
    head = "c" * 40
    record = {"commit": head}
    published.record_check(record, head, cmd, "failed")
    status = await published.run_in_copy(tmp_path, cmd)
    published.record_check(record, head, cmd, status)
    assert bool(published.outstanding(record)) == (outcome != "passed")


def test_playwright_json_keeps_harness_failures_outside_the_report():
    report = json.dumps(
        {"suites": [], "stats": {"expected": 1, "flaky": 0, "skipped": 0, "unexpected": 0}}
    )
    for output in ["FAIL persistence\n" + report, report + "\nFAIL persistence"]:
        check = _result("npx playwright test", output)
        assert not check["passed"] and check["failed_goals"] == ["persistence"]


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize(
    "native", ["# pass 0\n# fail 1", "ℹ fail 1", "# cancelled 1", "Tests: 1 failed, 1 total"]
)
async def test_playwright_report_never_masks_failed_native_suite(
    tmp_path, monkeypatch, first, native
):
    command = "npm test"
    report = json.dumps(
        {
            "suites": [{"title": "# fail 1"}],
            "stats": {"expected": 1, "flaky": 0, "skipped": 0, "unexpected": 0},
        }
    )
    output = "\n".join([native, report] if first else [report, native])
    assert _result(command, output)["test_result"] == "failed"
    assert not _observe(_prose_step("Run npm test"), command, ToolContent(output))["passed"]

    async def run(*a, **kw):
        return output, 0

    monkeypatch.setattr(Sandbox, "exec_command", run)
    monkeypatch.setattr(published, "_program_problem", lambda *a: "")
    head = "c" * 40
    record = {"commit": head}
    published.record_check(record, head, command, "failed")
    result = await published.run_in_copy(tmp_path, command)
    assert published.record_check(record, head, command, result) == "failed"
    assert published.outstanding(record)
    output = "# pass 1\n# fail 0\n" + report
    assert await published.run_in_copy(tmp_path, command) == "passed"
