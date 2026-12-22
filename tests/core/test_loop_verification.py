"""Regression coverage for review evidence and token diagnostics."""

import json

import pytest

from polyglot_ai.core.ai.context_budget import RequestContext, estimate
from polyglot_ai.core.review import loop_verification as v
from polyglot_ai.core.review.loop import LoopConfig, LoopState, RoundRecord, Stop, report
from polyglot_ai.core.review.loop_ship import review_section


def test_plan_for_full_stack_and_small_change():
    assert v.plan("Add a limit") == []
    assert v.plan("Add a limit", required=True) == ["functional"]
    assert v.plan(
        "Create a Next.js frontend with PostgreSQL", ["backend/manage.py", "docker-compose.yml"]
    ) == list(v.LABELS)


@pytest.mark.parametrize(
    ("task", "paths"),
    [
        ("Fix the typo in the database docs", []),
        ("Make the CLI react to Ctrl+C", []),
        ("Rename a variable in our Django settings", ["config/settings.py"]),
        ("Update the website link in README", ["README.md"]),
        ("Write a guide to our Next.js frontend", ["docs/guide.md"]),
    ],
)
def test_naming_a_technology_is_not_a_plan(task, paths):
    assert v.plan(task, paths) == []


def test_a_plan_for_words_or_files():
    assert "browser" in v.plan("create a 3 tier next.js fronent, django backend and db")
    assert "browser" in v.plan("Build a React app")
    assert "browser" in v.plan("Fix the login in our Next.js app", required=True)
    assert "runtime" in v.plan("Fix the port", ["docker-compose.yml"])


def test_a_project_with_nothing_to_start_can_reach_every_level():
    state = _state()
    state.verification_plan = ["functional"]
    state.checks = [
        dict(command="pytest", kind="test", tree="snapshot", passed=True, output="3 passed"),
        dict(command="pytest tests/e2e", tree="snapshot", passed=True, observations=["functional"]),
    ]
    assert v.level(state) == 4
    state.requirements = [dict(text="save", status="met", note="C2")]
    state.evidence_verified = True
    assert v.level(state) == 5


@pytest.mark.parametrize("exit_code", [0, 1])
def test_service_status_neither_passes_nor_blocks_the_checks(exit_code):
    from polyglot_ai.core.review.loop import checks_summary

    state = _state()
    status = dict(command="docker compose ps", kind="runtime", tree="snapshot", exit=exit_code)
    state.checks = [dict(status, passed=True)]
    assert not state.checks_ok()
    state.checks = [
        dict(status, passed=False),
        dict(command="pytest", kind="test", tree="snapshot", passed=True),
    ]
    assert state.checks_ok()
    assert ("not every service" in checks_summary(state)) is (exit_code == 0)


@pytest.mark.parametrize(
    "output",
    [
        "",
        "0 passed",
        "1 passed 1 failed",
        "no tests found",
        "1 skipped, 2 passed",
        "FAILED\nPASS functional",
        "All working.",
    ],
)
def test_no_functional_credit_for_incomplete_output(output):
    assert not v.observations("functional", output)


def test_runtime_requires_healthy_results():
    healthy = dict(Health="healthy", State="running")
    assert v.observations("services", json.dumps(healthy)) == ["runtime"]
    assert v.observations("services", json.dumps([healthy, healthy])) == ["runtime"]
    assert not v.observations("services", json.dumps([healthy, dict(healthy, State="exited")]))
    assert not v.observations("services", "[]")
    assert not v.observations("services", "healthy")
    assert v.observations("browser", "2 passed (5s)") == ["browser", "functional", "runtime"]
    assert v.observations("functional", "3 passed") == ["functional"]
    assert v.observations("functional", "PASS runtime\nPASS persistence") == [
        "persistence",
        "runtime",
    ]


def _state():
    state = LoopState(
        LoopConfig(require_functional=True, require_evidence=True, fix_minor=True),
        "task",
        last_tree="snapshot",
        round=1,
        rounds=[RoundRecord(1, "approve", 0, 0, 0)],
    )
    state.verification_plan = ["runtime", "functional", "persistence"]
    state.finish(Stop.APPROVED)
    return state


def test_levels_current_checks_only_and_saved_report():
    state = _state()
    assert v.level(state) == 1
    state.checks = [
        dict(command="pytest", kind="test", tree="snapshot", passed=True, output="3 passed")
    ]
    assert v.level(state) == 2
    state.checks.append(
        dict(command="python smoke.py", tree="snapshot", passed=True, observations=["runtime"])
    )
    assert v.level(state) == 3
    state.checks[-1]["observations"].append("functional")
    assert v.level(state) == 4 and state.needs_checks()
    assert "persistence" in review_section(state, {}, "", summary_only=True)
    state.checks[-1]["observations"].append("persistence")
    state.requirements = [dict(text="save", status="met", note="C2")]
    state.evidence_verified = True
    assert not state.needs_checks() and v.level(state) == 5
    restored = LoopState.from_json(state.to_json())
    assert restored.config == state.config and v.level(restored) == 5
    sections = []
    compact = report(restored, {}, sections=sections)
    assert "Level 5" in compact and "python smoke.py" not in compact
    assert report(restored, {}) == "\n\n".join([compact, *[body for _, body in sections]])
    restored.pending_tree = "edited"
    assert v.level(restored) == 1 and restored.needs_checks() and not v.current(restored)


@pytest.mark.parametrize(
    "field,value",
    [
        ("verification_plan", ["bad"]),
        ("checks", [dict(command="ls", observations=["bogus"])]),
        ("usage", [{"in": 1, "cached": 2}]),
        ("repeated_reads", -2),
    ],
)
def test_invalid_saved_metrics_rejected(field, value):
    data = json.loads(_state().to_json())
    data[field] = value
    with pytest.raises(ValueError):
        LoopState.from_json(json.dumps(data))


def test_compact_older_tools_keep_latest_source_and_original_history():
    build = "#1 step\n" + "b" * 10000
    source = "#2 code\n" + "x" * 7000

    def tool(key, text):
        return dict(role="tool", tool_call_id=key, content=text)

    messages = [
        dict(role="assistant", tool_calls=[dict(id="a", function=dict(name="shell_exec"))]),
        tool("a", build),
        tool("b", source),
        tool("c", "r" * 1400),
        dict(role="assistant", content="ok"),
        tool("d", "r" * 1400),
        tool("e", build + "final"),
        dict(role="user", content="continue"),
    ]
    before = json.dumps(messages)
    request = RequestContext(messages, estimate(messages), 100000, 0, ())
    after = v.compact_request(request)
    assert after.trimmed == 2 and after.estimated < request.estimated
    assert "shortened" in after.messages[1]["content"]
    assert after.messages[2] == messages[2]
    assert "Identical" in after.messages[3]["content"]
    assert after.messages[-4:] == messages[-4:] and json.dumps(messages) == before


def test_request_metrics_distinguish_missing_cache_and_zero():
    state = _state()
    context = RequestContext([], 0, 1000, 1, ())
    for phase, cached in [("build", 70), ("fix", None), ("review 1", 0)]:
        metrics = v.request_metrics(context, {"prompt_tokens": 100, "cached_tokens": cached})
        state.usage.append({"phase": phase, "in": 100, "out": 1, **metrics})
    state.repeated_reads = 2
    text = v.efficiency(LoopState.from_json(state.to_json()))
    assert "Builder · 2 requests" in text and "Reviewer · 1 request" in text
    assert "1/2 requests · 70 cached · 30 uncached" in text
    assert "0 cached · 100 uncached" in text
    assert "Repeated file reads · 2" in text and "compacted history · 3" in text


def test_citations_survive_reordering_and_require_a_fresh_assessment():
    state = _state()
    old = [dict(command=name, tree="snapshot", passed=True) for name in ["pytest", "ruff"]]
    v.assign_ids([], old)
    again = [dict(command="pytest", tree="snapshot", passed=True)]
    v.assign_ids(old, again)
    state.checks = [old[1], again[0]]
    assert v.evidence_list(state) == "C2 ruff\nC1 pytest"
    state.requirements = [dict(text="old", status="met", note="C1")]
    assert v.evidence_problem(state, [dict(text="new", status="met", note="C1")], {})
    assert not v.evidence_problem(state, state.requirements, {})
    state.checks[1]["tree"] = "older"
    assert v.evidence_problem(state, state.requirements, {})


@pytest.mark.parametrize(
    ("output", "nothing"),
    [
        ("ok  \tx/a\t0.01s\nok  \tx/b\t0.01s [no tests to run]", False),
        ("ok  \tx/a\t(cached)\nok  \tx/b\t0.01s [no tests to run]", False),
        ("ok  \tx/a\t0.01s [no tests to run]\nok  \tx/b\t0.02s [no tests to run]", True),
        ("ok  \tx/a\t0.01s\tcoverage: 0.0% of statements [no tests to run]", True),
        ("Tests run: 5, Failures: 0\nTests run: 0, Failures: 0", False),
        ("Tests run: 0, Failures: 0", True),
        ("0 passing\n5 passing (20ms)", False),
        ("# tests 0\n# tests 5", False),
    ],
)
def test_one_empty_package_among_others_is_not_an_empty_run(output, nothing):
    assert v.ran_nothing(output) is nothing


@pytest.mark.parametrize(
    "path",
    [
        "requirements.txt",
        "backend/requirements-dev.txt",
        "constraints.txt",
        "CMakeLists.txt",
        "config/settings.txt",
        "docs/requirements.txt",
    ],
)
def test_plain_text_project_inputs_keep_the_required_plan(path):
    goals = v.plan("Upgrade Django and the database", ["README.md", path], required=True)
    assert goals == ["runtime", "migrations", "functional", "persistence"]


@pytest.mark.parametrize(
    "path", ["README.txt", "docs/setup.txt", "wiki/usage.txt", "docs/intro.rst"]
)
def test_documentation_only_plan_stays_small(path):
    assert v.plan("Write Django instructions", [path]) == []
    assert v.plan("Write Django instructions", [path], required=True) == ["functional"]


@pytest.mark.parametrize(
    "arguments",
    [
        ["--ignore", "tests/e2e"],
        ["--ignore=tests/e2e"],
        ["--ignore-glob", "tests/smoke/*"],
        ["--deselect", "tests/e2e/test_login.py::test_page"],
        ["-k", "smoke"],
        ["-m", "e2e"],
        ["--basetemp", "build/smoke"],
        ["--plugin-option", "tests/e2e"],
        ["tests/unit", "tests/e2e"],
        ["tests/e2e/../unit"],
    ],
)
def test_pytest_options_and_ambiguous_targets_are_not_workflow_evidence(arguments):
    assert v.runner(["pytest", *arguments]) == ""


@pytest.mark.parametrize(
    "arguments",
    [
        ["--ignore", "tests/unit", "tests/e2e"],
        ["-q", "tests/smoke/test_page.py::test_login"],
        ["-p", "no:cacheprovider", "tests/e2e"],
        ["--", "tests/test_smoke.py"],
    ],
)
def test_pytest_explicit_workflows_still_count(arguments):
    assert v.runner(["python", "-m", "pytest", *arguments]) == "functional"


@pytest.mark.parametrize(
    "labels",
    [
        None,
        {},
        "",
        "a=b",
        "com.docker.compose.project.working_dir=",
        "com.docker.compose.project.working_dir=.",
        {"com.docker.compose.project.working_dir": None},
    ],
)
def test_unknown_ownership_is_not_project_health(tmp_path, labels):
    row = dict(State="running", Health="healthy", Project="other", Labels=labels)
    assert not v.observations("services", json.dumps(row), tmp_path)


def test_every_service_must_be_from_this_project(tmp_path):
    owned = dict(
        State="running",
        Health="healthy",
        Labels={"com.docker.compose.project.working_dir": str(tmp_path)},
    )
    assert v.observations("services", json.dumps(owned), tmp_path) == ["runtime"]
    unknown = dict(State="running", Health="healthy", Project="other")
    assert not v.observations("services", json.dumps([owned, unknown]), tmp_path)


def test_current_bad_health_overrides_browser_and_smoke_but_not_project_checks():
    state = _state()
    state.verification_plan = ["runtime", "browser", "functional"]
    state.requirements = [dict(text="login", status="met", note="C2")]
    state.evidence_verified = True
    state.checks = [
        dict(command="pytest", kind="test", passed=True, output="4 passed", tree="snapshot"),
        dict(
            command="npx playwright test",
            kind="test",
            passed=True,
            observations=["runtime", "browser", "functional"],
            tree="snapshot",
        ),
        dict(
            command="docker compose ps --format json",
            kind="runtime",
            passed=False,
            exit=0,
            tree="snapshot",
        ),
    ]
    assert state.checks_ok() and state.needs_checks()
    assert v.missing(state) == ["runtime"]
    assert v.level(state) == 2 and "health — not verified" in v.summary(state)
    assert "Unverified steps · runtime" in review_section(state, {}, "", summary_only=True)
    assert v.level(LoopState.from_json(state.to_json())) == 2
    state.config.require_functional = False
    assert not state.needs_checks() and v.level(state) == 2
    state.config.require_functional = True
    state.checks[-1]["tree"] = "old"
    assert not state.needs_checks() and v.level(state) == 5
