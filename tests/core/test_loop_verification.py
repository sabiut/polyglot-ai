"""Regression coverage for review evidence and token diagnostics."""

import json

import pytest

from polyglot_ai.core.ai.context_budget import RequestContext, estimate
from polyglot_ai.core.review import loop_verification as v
from polyglot_ai.core.review.loop import LoopConfig, LoopState, RoundRecord, Stop, report
from polyglot_ai.core.review.loop_ship import review_section
from polyglot_ai.core.review.published import SETUP_SCAN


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
    assert v.level(state) == 3 and state.needs_checks()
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
    assert "Average reported input · 100" in text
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


def _verified_stack():
    state = _state()
    state.config.fix_minor = False
    state.checks = [
        dict(
            command="manage.py test",
            check_id=6,
            kind="test",
            passed=True,
            tree="snapshot",
            output="Ran 8 tests in 0.2s OK",
        ),
        dict(
            command="npx playwright test",
            check_id=7,
            kind="test",
            passed=True,
            tree="snapshot",
            output="2 passed",
            observations=["runtime", "functional", "browser"],
        ),
        dict(
            command="python smoke.py",
            check_id=8,
            kind="test",
            passed=True,
            tree="snapshot",
            observations=["runtime", "functional", "persistence"],
        ),
    ]
    state.requirements = [dict(text="Save tasks", status="met", note="C8 survived restart")]
    state.evidence_verified = True
    return state


def test_step_citations_counts_and_single_command_list():
    state = _verified_stack()
    sections = []
    compact = report(state, {}, sections=sections)
    assert "Level 5" in compact and compact.count("3/3 checks passed") == 1
    assert "C6 (8 tests run)" in compact and "C7 (2 passed)" in compact
    assert "C8" in next(line for line in compact.splitlines() if "persistence" in line)
    assert "python smoke.py" not in compact
    assert report(state, {}).count("python smoke.py") == 1
    state.checks[1]["tree"] = "older"
    assert "C7" not in v.summary(state)
    assert "2/3" in v.summary(state)
    assert v.evidence_problem(state, [dict(text="Save tasks", status="met", note="C8 and C7")], {})


@pytest.mark.parametrize(
    "impact,level", [("unaffected", 5), ("potentially_affected", 4), ("invalidated", 1)]
)
def test_low_finding_affects_evidence_independently_of_severity(impact, level):
    from polyglot_ai.core.review.loop import ReviewReply, apply_review, decide_after_review

    state = _verified_stack()
    state.rounds.clear()
    finding = dict(
        severity="low",
        title="Custom URL can produce a false pass",
        file="smoke.py",
        evidence="restart(db)",
        evidence_impact=impact,
        affected_checks=["C8"],
        evidence_reason="Check the service URL",
    )
    apply_review(state, ReviewReply("approve", "", [], [finding], ""), {"smoke.py"})
    state = LoopState.from_json(state.to_json())
    assert v.level(state) == level
    assert "Check the service URL" in report(state, {})
    assert state.ledger["F1"].evidence_checks == "C8"
    if impact == "invalidated":
        assert decide_after_review(state) == ("fix", "findings")
        assert "C8" not in v.evidence_list(state)
        assert "persistence" in v.missing(state)
        assert "C7" in v.evidence_list(state)
        state.config.require_checks = state.config.require_functional = False
        state.ledger["F1"].status = "fixed"
        assert state.needs_checks() and decide_after_review(state) == ("fix", "checks")
    else:
        assert decide_after_review(state) == ("done", Stop.APPROVED)
        assert state.ledger["F1"].status == "parked"
        assert ("Potentially affected" in v.summary(state)) == (level == 4)


def test_compaction_savings_cache_rates_and_preserved_recent_results():
    from polyglot_ai.core.ai.context_budget import prepare

    source = "line\n" * 400
    success = "collecting\n" * 1200 + "12 passed"
    failed = "collecting\n" * 1200 + "FAILED\n[exit code: 1]"
    history = [dict(role="user", content="do it")]
    for i, (tool, output) in enumerate(
        [
            ("file_read", source),
            ("shell_exec", success),
            ("shell_exec", failed),
            ("file_read", source),
            ("file_read", source),
        ]
    ):
        call = dict(id=str(i), function=dict(name=tool, arguments="{}"))
        history.extend(
            [
                dict(role="assistant", tool_calls=[call]),
                dict(role="tool", tool_call_id=str(i), content=output),
            ]
        )
    original = json.dumps(history)
    req = prepare(history, source, None, "claude")
    smaller = v.compact_request(req, source)
    assert smaller.messages[-4:] == history[-4:]
    assert smaller.messages[6]["content"] == failed
    assert "shortened" in smaller.messages[4]["content"]
    assert "project context" in smaller.messages[2]["content"]
    assert smaller.saved_tokens == req.estimated - smaller.estimated > 0
    assert json.dumps(history) == original
    metrics = v.request_metrics(smaller, dict(prompt_tokens=200, cached_tokens=150))
    state = _state()
    state.usage = [{"phase": "build", "in": 200, **metrics}]
    text = v.efficiency(LoopState.from_json(state.to_json()))
    assert "75.0%" in text and f"{smaller.saved_tokens:,} tokens" in text
    assert "peak reported input 200" in text


def test_budget_compaction_and_prefix_invalidation():
    from polyglot_ai.core.ai.context_budget import RequestPrefix, prepare

    prefix = RequestPrefix()
    tools = [dict(function=dict(name="read"))]
    messages = [dict(role="user", content="old " * 2000), dict(role="user", content="new")]
    for prompt in ["one", "one", "new system"]:
        for name in ("read", "write_file"):
            tools[0]["function"]["name"] = name
            req = prepare(messages, prompt, tools, "m", output=100, window=1000, prefix=prefix)
            assert req == prepare(messages, prompt, tools, "m", output=100, window=1000)
            assert req.saved_tokens == estimate(messages) - estimate(req.messages) > 0


def test_invalidated_claim_requires_current_ids_and_quoted_evidence():
    from polyglot_ai.core.review.loop import ReviewReply

    state = _verified_stack()
    finding = dict(
        evidence_impact="invalidated", affected_checks=["C8", "C20"], evidence="restart(db)"
    )
    reply = ReviewReply("approve", "", [], [finding], "")
    assert v.impact_problem(state, reply)
    finding["affected_checks"] = ["C8"]
    assert not v.impact_problem(state, reply)
    finding.pop("evidence")
    assert v.impact_problem(state, reply)
    assert v.level(state) == 5


def test_legacy_false_pass_finding_warns_until_reassessed():
    from polyglot_ai.core.review.loop import ReviewReply, apply_review

    state = _verified_stack()
    state.rounds.clear()
    finding = dict(
        severity="low",
        title="Custom smoke-test URLs can produce a false persistence pass",
        body="A different service can pass without restarting the tested database.",
    )
    apply_review(state, ReviewReply("approve", "", [], [finding], ""), set())
    assert "Evidence warning" in v.summary(state) and v.level(state) == 4
    state.round += 1
    apply_review(
        state, ReviewReply("approve", "", [dict(id="F1", status="withdrawn")], [], ""), set()
    )
    assert not v.concerns(state) and v.level(state) == 5


def test_prefix_preserves_tool_order_but_never_restores_removed_permissions():
    from polyglot_ai.core.ai.context_budget import RequestPrefix

    prefix = RequestPrefix()
    read = dict(function=dict(name="file_read"))
    write = dict(function=dict(name="file_write"))
    original = prefix.tools([read, write])
    assert prefix.tools([write, read]) is original
    assert prefix.tools([read]) == [read]
    read["function"]["name"] = "list_directory"
    assert prefix.tools([read]) == [read]
    assert original[0]["function"]["name"] == "file_read"


def test_new_duplicate_between_compactions_keeps_previous_prompt_prefix():
    messages = [dict(role="user", content="first"), dict(role="tool", content="a" * 2000)]
    messages += [dict(role="assistant", content=str(i)) for i in range(10)]
    before = v.compact_history(messages)
    messages.extend(
        [dict(role="assistant", content="again"), dict(role="tool", content="a" * 2000)]
    )
    assert v.compact_history(messages)[: len(before)] == before
    messages.extend([dict(role="assistant", content="done")] * 6)
    assert "Identical" in v.compact_history(messages)[1]["content"]


def test_reopened_legacy_report_flags_false_persistence_pass_without_rewriting_verdict():
    from polyglot_ai.core.review.loop import Finding

    state = _verified_stack()
    state.ledger["F1"] = Finding(
        "F1",
        "low",
        "smoke.py",
        2,
        "Custom URLs can produce a false persistence pass",
        status="parked",
    )
    data = json.loads(state.to_json())
    for key in ("evidence_impact", "evidence_reason", "evidence_checks"):
        data["ledger"]["F1"].pop(key)
    restored = LoopState.from_json(json.dumps(data))
    assert restored.converged and v.level(restored) == 4
    assert "Evidence warning" in v.summary(restored)


def test_stale_requirement_citation_cannot_keep_level_five():
    state = _verified_stack()
    state.checks[2]["check_id"] = 9
    assert not v.missing(state)
    assert v.level(state) == 4 and "references checked" not in v.summary(state)
    state.requirements[0]["note"] = "C9"
    assert v.level(state) == 5
    state.checks[0]["output"] = "2 passed 1 failed"
    assert v.level(state) == 4


def test_a_versioned_smoke_script_is_recognised_but_a_helper_is_not():
    for name in ("smoke_test.py", "smoke_v2.py", "smoke_test2.py", "smoke-test-v3.sh", "e2e_2.js"):
        assert v.runner(["python", f"scripts/{name}"]) == "functional", name
    for name in ("smoke_data.py", "smoke_test_setup.py", "smoke_v2.txt", "mysmoke_v2.py"):
        assert v.runner(["python", f"scripts/{name}"]) == "", name


def test_earlier_write_compaction_protects_errors_and_active_calls():
    content = "x" * 9000

    def exchange(result):
        call = dict(
            id="reused",
            function=dict(name="file_write", arguments=json.dumps(dict(path="a", content=content))),
        )
        return [
            dict(role="assistant", tool_calls=[call]),
            dict(role="tool", tool_call_id="reused", content=result),
        ]

    marker = dict(role="user", origin="app", content="[Polyglot AI · review loop] Fix F1")
    messages = exchange("Error: rejected") + exchange("OK") + [marker] + exchange("OK")
    compact, n = v.compact_earlier_writes(messages)
    assert n == 1 and compact[:2] == messages[:2] and compact[3:] == messages[3:]
    assert content in str(messages[2]) and content not in str(compact[2])
    marker["origin"] = "user"
    assert v.compact_earlier_writes(messages)[1] == 0


@pytest.mark.parametrize("bad", ["src/app.py:999", "gone.py:1", "src/app.py:1-999", "src/app.py:2"])
def test_each_source_citation_needs_current_evidence(bad):
    state = _state()
    patches = {"src/app.py": "@@ -1 +1,2 @@\n+added\n existing"}
    rows = [dict(text="Add tags", status="met", note=f"src/app.py:1 and {bad}")]
    assert bad in v.evidence_problem(state, rows, patches)
    rows[0]["note"] = "See (src/app.py:1) and ./src/app.py:1"
    assert not v.evidence_problem(state, rows, patches)


def test_passing_check_cannot_cover_invalid_source_reference():
    state = _state()
    state.checks = [dict(command="pytest", tree="snapshot", passed=True)]
    row = dict(text="Limit retries", status="met", note="C1 and src/app.py:9")
    assert "src/app.py:9" in v.evidence_problem(state, [row], {})


@pytest.mark.parametrize("filename", ["Dockerfile", "Makefile", "Jenkinsfile", "Procfile"])
def test_extensionless_citation_cannot_hide_behind_valid_line(filename):
    state = _state()
    patches = {"app.py": "@@ -0,0 +1 @@\n+x"}
    bad = f"{filename}:999"
    assert bad in v.evidence_problem(
        state, [dict(text="T", status="met", note="app.py:1 and " + bad)], patches
    )
    assert not v.evidence_problem(
        state, [dict(text="T", status="met", note="app.py:1 at 12:30 on localhost:3000")], patches
    )


@pytest.mark.parametrize("citation", ["app.py:999", "C99"])
def test_evidence_past_display_limit_is_validated(citation):
    from polyglot_ai.core.review.loop import parse_review

    rows = [dict(text="Save", status="met", note="app.py:1 " + "word " * 500 + citation)]
    reply = parse_review(json.dumps(dict(verdict="approve", requirements=rows)))
    assert v.evidence_problem(_state(), reply.requirements, {"app.py": "@@ -0,0 +1 @@\n+save()"})


@pytest.mark.parametrize(
    "note",
    [
        "C1 passed; compose uses postgres:16",
        "src/app.py:1 pins python:3.12-slim",
        "C1; it listens on db:5432 and returns status:200",
        "C1 max-age:3600 from example.com:443",
        "src/app.py:1:5",
        "src\\app.py:1",
        "docs/my file.md:1",
        "`docs/my file.md:1`",
        "gone: src/old.py:-2",
    ],
)
def test_only_file_names_are_read_as_citations(note):
    state = _state()
    state.checks = [dict(command="pytest", tree="snapshot", passed=True)]
    patches = {
        "src/app.py": "@@ -0,0 +1 @@\n+a",
        "docs/my file.md": "@@ -0,0 +1 @@\n+a",
        "src/old.py": "@@ -1,2 +1 @@\n kept\n-gone",
    }
    row = dict(text="T", status="met", note=note)
    assert not v.evidence_problem(state, [row], patches)
    assert v.evidence_problem(state, [dict(row, note="src/old.py:-1")], patches)


def test_report_separates_scope_security_push_and_merge():
    state = _verified_stack()
    state.round = 1
    state.security = dict(tree=state.last_tree, needed=False, reviewed=False)
    state.approved = {"app": [0, "x"], ".env.example": [0, "withheld"]}
    text = report(state, {})
    assert (
        "Secret scan · Completed" in text
        and "Security review · Skipped by automatic policy" in text
    )
    assert "1 eligible · 1 excluded" in text and "Awaiting push" in text
    state.shipped = dict(
        commit="abc", pushed=True, pr="https://github.com/acme/demo/pull/1", excluded=1
    )
    assert "Manual review needed" in report(state, {})
    assert "Full request coverage unverified" in report(state, {})
    state.shipped.update(excluded=0, review_head="abc", review_base="base", earlier_commits=2)
    assert "2 earlier commits outside loop review" in report(
        LoopState.from_json(state.to_json()), {}
    )
    state.shipped.update(earlier_commits=0, checked_base="new")
    assert "Request target revision changed" in report(state, {})
    state.shipped.update(checked_base="base")
    assert "Patch coverage · Unknown" in report(state, {})
    assert "Merge readiness · Full review required" in report(state, {})
    state.patch_coverage = {path: "a" * 64 for path in state.approved}
    state.patch_manifest = state.patch_coverage.copy()
    assert "Merge readiness · Check live request status" in report(state, {})
    state.shipped.update(excluded=0, auto_merge=True)
    assert "Auto-merge requested" in report(state, {})
    state.shipped.update(merged=True)
    assert "Merge readiness · Merged" in report(LoopState.from_json(state.to_json()), {})


def test_compact_repeated_medium_source_preserves_recent_and_original():
    output = "line\n" * 120
    history = []
    for i in range(3):
        history.extend(
            [
                dict(
                    role="assistant", tool_calls=[dict(id=str(i), function=dict(name="file_read"))]
                ),
                dict(role="tool", tool_call_id=str(i), content=output),
            ]
        )
    compact = v.compact_history(history)
    assert "Identical" in compact[1]["content"]
    assert history[1]["content"] == output and compact[-4:] == history[-4:]


def test_publication_blocker_and_exclusions_survive_reopening():
    state = _state()
    state.approved = {"app.py": [0, "x"], ".env.example": [0, "key", "template", "withheld"]}
    state.files = "modified app.py\nadded .env.example"
    state.shipped = dict(
        commit="abc",
        pushed=True,
        pr="https://github.com/acme/demo/pull/1",
        excluded=1,
        review_head="abc",
        review_base="base",
        earlier_commits=4,
        snapshot_sha="abc",
        setup_check="checked",
        missing_inputs=".env.example (referenced by setup.py)",
    )
    shown = report(LoopState.from_json(state.to_json()), {})
    for part in (
        "merge blocked",
        "1/2 reviewed paths included",
        "1 reviewed path left out",
        "Reviewed changes",
        "Local workspace before commit",
        "Clean-copy command · not run",
        "validated template",
        "Merge readiness · Blocked",
        "4 earlier commits",
        "setup.py",
    ):
        assert part in shown
    assert "Changes since" not in shown
    state.shipped.update(
        templates='[".env.example"]',
        excluded=0,
        missing_inputs="",
        earlier_commits=0,
        install_sha="abc",
        install_result="failed",
    )
    assert "Merge readiness · Blocked" in report(state, {})
    state.shipped.update(install_result="passed")
    shown = report(state, {})
    assert "Clean-copy command · passed" in shown and "Excluded files" not in shown
    state.shipped.update(install_sha="old")
    assert "Clean-copy command · not run" in report(state, {})


def test_compact_matching_file_reads_uses_surviving_prefix():
    history = []

    def read(name, result):
        history.extend(
            [
                dict(
                    role="assistant",
                    tool_calls=[
                        dict(
                            id="id",
                            function=dict(name="file_read", arguments=json.dumps({"path": name})),
                        )
                    ],
                ),
                dict(role="tool", tool_call_id="id", content=result),
            ]
        )

    content = "source" * 200
    read("a", content)
    read("b", content)
    read("a", content)
    read("a", "changed" * 200)
    read("a", content)
    result = v.compact_history(history)
    assert result[1]["content"] == result[3]["content"] == content
    assert "Identical" in result[5]["content"]
    assert result[7:] == history[7:]
    assert v.compact_history(history[4:])[1]["content"] == content
    assert history[5]["content"] == content


def test_incremental_review_prioritizes_current_changes():
    from polyglot_ai.core.review.loop_changes import Changes, FileChange

    files = [FileChange("modified", path) for path in ("a.py", "b.py")]
    recent = Changes(files[:1], {"a.py": "latest delta"})
    cumulative = Changes(files, {"a.py": "full new patch", "b.py": "old patch" * 500})
    text = cumulative.render_followup(
        recent, "latest delta", 1000, coverage=cumulative.fingerprints()
    )
    assert "full new patch" in text and "b.py" in text and "old patch" not in text
    assert "scope cumulative" in text and cumulative.for_path("b.py") == "old patch" * 500
    identical = Changes(files[:1], {"a.py": "full new patch"})
    note = cumulative.render_followup(
        identical, "full new patch", 1000, coverage=cumulative.fingerprints()
    )
    assert "b.py" in note and "All cumulative patches" not in note
    disputed = cumulative.render_followup(
        recent, "latest delta", 8000, unresolved={"b.py"}, coverage=cumulative.fingerprints()
    )
    assert "old patch" in disputed and "full new patch" in disputed


def test_clean_copy_failure_requires_same_command_on_same_commit():
    from polyglot_ai.core.review import published

    record = {"commit": "abc"}
    published.record_check(record, "abc", "python setup.py", "failed")
    published.record_check(record, "abc", "python lint.py", "passed")
    assert "setup.py" not in str(record) and "failed" in published.blocker(record)
    published.record_check(record, "abc", "python setup.py", "passed")
    assert not published.blocker(record)


def test_report_aggregate_clean_copy_after_unrelated_success():
    from polyglot_ai.core.review import published

    state = _state()
    state.shipped = dict(commit="abc")
    for command, result in [("setup", "failed"), ("lint", "passed"), ("lint", "passed")]:
        published.record_check(state.shipped, "abc", command, result)
    text = report(LoopState.from_json(state.to_json()), {})
    assert "Clean-copy verification · failed · 2 distinct checks · 1 passed · 1 outstanding" in text
    assert "Latest attempt · passed" in text and "Merge readiness · Blocked" in text
    published.record_check(state.shipped, "abc", "setup", "passed")
    assert "2 passed · 0 outstanding" in report(state, {})
    assert not published.blocker(state.shipped)


def test_patch_delivery_tracks_complete_fitted_pages_and_changed_content():
    from types import SimpleNamespace
    from polyglot_ai.core.review.loop_changes import Changes, FileChange
    from polyglot_ai.core.review.loop_reviewer import PatchDelivery, CHANGES_PAGE

    patch = "X" * CHANGES_PAGE + "tail"
    changes = Changes([FileChange("modified", "old.py")], {"old.py": patch})
    recent = Changes()
    delivery = PatchDelivery(changes, recent, {})
    delivery.prompt(changes.render(500))
    assert not delivery.coverage
    assert patch in changes.render_followup(recent, "", 20000, coverage=delivery.coverage)

    def page(start, original, sent):
        call = SimpleNamespace(
            function_name="loop_changes",
            arguments=json.dumps(dict(path="old.py", scope="cumulative", offset=start)),
        )
        delivery.tool(call, original, sent)

    page(CHANGES_PAGE, "tail", "tail")
    page(0, patch[:CHANGES_PAGE], "trimmed")
    assert delivery.coverage["old.py"].startswith("partial:")
    assert patch in changes.render_followup(recent, "", 20000, coverage=delivery.coverage)
    page(0, patch[:CHANGES_PAGE], patch[:CHANGES_PAGE])
    state = _state()
    state.patch_coverage = delivery.coverage
    saved = LoopState.from_json(state.to_json()).patch_coverage
    assert patch not in changes.render_followup(recent, "", 20000, coverage=saved)
    changes.patches["old.py"] += "edited"
    assert patch in changes.render_followup(recent, "", 20000, coverage=saved)
    delivery = PatchDelivery(changes, recent, saved)
    delivery.prompt(changes.render(20000))
    assert delivery.coverage == changes.fingerprints()


@pytest.mark.parametrize("status", ["blocked", "incomplete", "failed"])
def test_clean_copy_outstanding_outcomes(status):
    from polyglot_ai.core.review import published

    record = dict(commit="abc")
    for cmd, result in [("lint", "passed"), ("setup", status), ("lint", "passed")]:
        published.record_check(record, "abc", cmd, result)
    assert status in published.blocker(record)
    assert "1 passed · 1 outstanding" in published.summary(record)
    published.record_check(record, "abc", "setup", "passed")
    assert not published.blocker(record)
    assert "2 passed · 0 outstanding" in published.summary(record)


def test_patch_readiness_and_merge_presets():
    from types import SimpleNamespace
    from polyglot_ai.core.review.pr.publication import Policy
    from polyglot_ai.ui.panels.chat_merge import Card

    state = _state()
    state.patch_coverage = {"a": "a" * 64, "b": "partial:" + "b" * 64, "c": "omitted"}
    state.patch_manifest = {p: p * 64 for p in "abc"}
    state.shipped = dict(
        commit="head", snapshot_sha="head", setup_check="checked", setup_scan=SETUP_SCAN
    )
    state = LoopState.from_json(state.to_json())
    text = report(state, {})
    assert "Publication readiness" in text and "1/3 complete · 1 partial · 1 omitted" in text
    assert "Manual review needed" in text
    card = SimpleNamespace(state=state, snapshot=None, review=None)
    assert Card.coverage_gaps(card)
    for mode in ("solo", "team", "fork"):
        policy = Policy.for_mode(mode, None)
        assert ("Patch coverage" in dict(Card.readiness(card, policy))) == (mode != "solo")
        assert "Patch coverage" not in dict(
            Card.readiness(card, Policy.for_mode(mode, dict(partial=True)))
        )
    state.patch_coverage = {"a": "a" * 64}
    state.patch_manifest = state.patch_coverage.copy()
    assert not Card.coverage_gaps(card)


@pytest.mark.parametrize(
    "change", ["missing", "extra", "stale", "missing_manifest", "wrong_paths", "unknown"]
)
def test_unknown_patch_evidence_blocks_every_preset(change):
    from polyglot_ai.core.review import published
    from polyglot_ai.core.review.loop import valid_manifest

    state = _state()
    state.approved = {
        "old": None,
        "new": [0, "blob"],
        "removed": None,
        ".env.example": [0, "private", "template", "withheld"],
    }
    state.rename_sources = ["old"]
    state.patch_manifest = {p: "a" * 64 for p in ("new", "removed", ".env.example")}
    state.patch_coverage = state.patch_manifest.copy()
    state.shipped = dict(
        commit="head", snapshot_sha="head", setup_check="checked", setup_scan=SETUP_SCAN
    )
    assert valid_manifest(LoopState.from_json(state.to_json()))
    if change == "missing":
        state.patch_coverage.pop("new")
    if change == "extra":
        state.patch_coverage["extra"] = "b" * 64
    if change == "stale":
        state.patch_coverage["new"] = "partial:" + "b" * 64
    if change == "missing_manifest":
        state.patch_manifest.clear()
    if change == "wrong_paths":
        state.patch_manifest.pop("new")
        state.patch_coverage.pop("new")
    if change == "unknown":
        state.patch_coverage.clear()
    saved = LoopState.from_json(state.to_json())
    for action in ("merge", "direct", "release"):
        for partial in (False, True):
            assert "Unknown" in published.eligibility(saved, action, partial=partial, direct=True)


def test_outstanding_checks_block_all_publication_actions():
    from polyglot_ai.core.review import published

    state = _verified_stack()
    state.security = dict(tree=state.last_tree, needed=False)
    state.patch_manifest = {"file": "a" * 64}
    state.patch_coverage = state.patch_manifest.copy()
    state.shipped = dict(
        commit="head", snapshot_sha="head", setup_check="checked", setup_scan=SETUP_SCAN
    )
    assert published.eligibility(state, "direct")
    for action in ("merge", "direct", "release"):
        assert not published.eligibility(state, action, direct=True)
        published.record_check(state.shipped, "head", "setup", "failed")
        assert "failed" in published.eligibility(state, action, direct=True, partial=True)
        published.record_check(state.shipped, "head", "setup", "passed")
    state.patch_coverage["file"] = "omitted"
    assert published.eligibility(state, "release", partial=True)
    assert not published.eligibility(state, "direct", partial=True, direct=True)


@pytest.mark.parametrize("problem", ["waived", "security", "requirements", "failed"])
def test_prevent_publication_with_incomplete_verification(problem):
    from polyglot_ai.core.review import published

    state = _verified_stack()
    state.security = dict(tree=state.last_tree, needed=False)
    state.patch_manifest = state.patch_coverage = {"file": "a" * 64}
    state.shipped = dict(
        commit="head", snapshot_sha="head", setup_check="checked", setup_scan=SETUP_SCAN
    )
    if problem == "waived":
        state.checks_waived = state.last_tree
    elif problem == "security":
        state.security.clear()
    elif problem == "requirements":
        state.requirements = [dict(status="met", prior=True)]
    else:
        state.checks[0]["passed"] = False
    for action in ("direct", "release"):
        assert "incomplete" in published.eligibility(state, action, direct=True, partial=True)


@pytest.mark.parametrize("result", ["failed", "blocked", "incomplete"])
def test_legacy_failure_requires_explicit_revalidation(result):
    from polyglot_ai.core.review import published

    state = _verified_stack()
    state.shipped = dict(commit="head", install_sha="head", install_result=result)
    published.record_check(state.shipped, "head", "lint", "passed")
    record = LoopState.from_json(state.to_json()).shipped
    assert "revalidate" in published.blocker(record)
    published.record_check(record, "head", "setup", "failed", revalidate=True)
    assert "revalidate" in published.blocker(record)
    published.record_check(record, "head", "lint", "passed", revalidate=True)
    assert "rerun" in published.blocker(record)
    published.record_check(record, "head", "setup", "passed")
    assert not published.blocker(record)


def test_legacy_binary_notice_never_proves_full_coverage():
    from polyglot_ai.core.review.loop import valid_manifest
    from polyglot_ai.core.review.loop_changes import Changes

    state = _state()
    changes = Changes()
    changes.patches["data"] = "diff --git a/data b/data\n[Contents withheld: binary or large]"
    state.patch_manifest = state.patch_coverage = changes.fingerprints()
    assert not valid_manifest(state)


@pytest.mark.parametrize("pause,pending", [("paused", "pending"), ("paused", ""), ("", "pending")])
def test_snapshot_selection_consistent_without_plan(pause, pending):
    from polyglot_ai.core.review.loop import checks_summary, checks_text

    state = _state()
    state.verification_plan = []
    state.checks = [dict(command="pytest", tree="snapshot", passed=True, kind="test")]
    state.pause_tree = pause
    state.pending_tree = pending
    state.finish(Stop.STOPPED)
    state = LoopState.from_json(state.to_json())
    assert v.snapshot(state) == (pause or pending)
    assert not state.checks_ok() and not v.local_passed(state) and not v.current(state)
    assert "out of date" in checks_text(state)
    assert "passed before later changes" in checks_summary(state)
    text = report(state, {})
    assert "Local verification · Passed" not in text and "Independent review · Approved" not in text
    state.checks[0]["tree"] = pause or pending
    assert state.checks_ok() and v.local_passed(state) and v.current(state)
    state.checks[0]["changed_files"] = True
    assert not state.checks_ok() and not v.current(state)


def test_browser_recovery_recomputes_all_outstanding_checks_after_resume():
    from polyglot_ai.core.review.loop import fix_message

    state = _state()
    state.browser_retry_tree = state.last_tree
    state.verification_plan = ["browser", "persistence"]
    state.checks = [dict(command="ruff check .", tree="snapshot", passed=True)]
    first = fix_message(state, "Reviewer", "checks")
    assert "npx playwright test" in first and v.LABELS["persistence"] in first
    assert "ruff check" not in first
    state.checks.extend(
        [
            dict(command="php artisan test", tree="snapshot", passed=False),
            dict(command="pytest", tree="old", passed=True),
            dict(command="python smoke_test.py", tree="snapshot", passed=False, invalidated=True),
        ]
    )
    retry = fix_message(LoopState.from_json(state.to_json()), "Reviewer", "checks")
    assert "php artisan test" in retry and "pytest" in retry and "python smoke_test.py" in retry
    assert "invalidated check" in retry and "ruff check" not in retry
    assert v.LABELS["persistence"] in retry and "npx playwright test" in retry


@pytest.mark.parametrize(
    "tool,output,expected",
    [
        # Every state Pest prints beside "passed" that is not a failure.
        ("pest", "  Tests:    1 todo, 2 passed (2 assertions)\n", ("passed", 2)),
        ("pest", "  Tests:    1 deprecated, 2 passed (2 assertions)\n", ("passed", 2)),
        ("pest", "  Tests:    1 warning, 1 notice, 2 passed (2 assertions)\n", ("passed", 2)),
        # A passing test may be named after a failure.
        (
            "pest",
            "  ✓ it marks FAILED payments\n  ✓ it returns 3 errors for bad input\n\n"
            "  Tests:    2 passed (2 assertions)\n",
            ("passed", 2),
        ),
        ("phpunit", "✔ Order FAILED is refunded\n\nOK (4 tests, 9 assertions)\n", ("passed", 4)),
        # The runner's own failure lines still win.
        ("pest", "  Tests:    1 failed, 2 passed (2 assertions)\n", ("failed", 0)),
        ("pest", "   FAIL  Tests\\Feature\\PayTest\n  Tests:    2 passed\n", ("failed", 0)),
        ("phpunit", "FAILURES!\nTests: 5, Assertions: 9, Failures: 1.\n", ("failed", 0)),
        ("phpunit", "ERRORS!\nTests: 5, Assertions: 9, Errors: 2.\n", ("failed", 0)),
        ("pint", "    FAIL   .............. 7 files, 1 style issue\n", ("failed", 0)),
    ],
)
def test_php_summary_reads_only_the_runners_own_lines(tool, output, expected):
    from polyglot_ai.core.review.loop_verification import php_summary

    assert php_summary(tool, output) == expected


def test_listing_tests_is_not_a_php_check():
    from polyglot_ai.core.review.loop_verification import php_check

    assert php_check(["vendor/bin/phpunit", "--list-tests"]) == ""
    assert php_check(["vendor/bin/phpunit"]) == "phpunit"


@pytest.mark.parametrize(
    "dockerfile,service,expected",
    [
        # The image runs where the context root was copied: its package.json is the one npm reads.
        (
            "FROM node:22\nWORKDIR /app\nCOPY . .\nCMD npm run test:e2e\n",
            "",
            ["playwright", "test"],
        ),
        (
            "FROM node:22\nCOPY . /srv\nWORKDIR /srv\nCMD npm run test:e2e\n",
            "",
            ["playwright", "test"],
        ),
        (
            "FROM node:22 AS base\nWORKDIR /app\nCOPY . .\nFROM base\nCMD npm run test:e2e\n",
            "",
            ["playwright", "test"],
        ),
        # Nothing says the context root is elsewhere.
        (
            "FROM node:22\nWORKDIR /app\nCOPY package.json .\nCMD npm run test:e2e\n",
            "",
            ["playwright", "test"],
        ),
        ("FROM node:22\nCMD npm run test:e2e\n", "", ["playwright", "test"]),
        # It runs somewhere else, so another package.json decides what the script is.
        ("FROM node:22\nCOPY . /app\nWORKDIR /app/frontend\nCMD npm run test:e2e\n", "", []),
        (
            "FROM node:22\nWORKDIR /app\nCOPY . .\nCMD npm run test:e2e\n",
            "    working_dir: /app/web\n",
            [],
        ),
        # A literal runner needs no package.json.
        (
            "FROM node:22\nWORKDIR /app/frontend\nCMD npx playwright test\n",
            "",
            ["npx", "playwright", "test"],
        ),
    ],
)
def test_compose_npm_script_is_read_only_from_the_directory_the_image_runs_in(
    tmp_path, dockerfile, service, expected
):
    import json

    from polyglot_ai.core.review.compose_checks import default_command

    (tmp_path / "compose.yaml").write_text("services:\n  e2e:\n    build: .\n" + service)
    (tmp_path / "Dockerfile").write_text(dockerfile)
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test:e2e": "playwright test"}}))
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package.json").write_text(
        json.dumps({"scripts": {"test:e2e": "vitest run"}})
    )

    assert (
        default_command(str(tmp_path), ".", ["docker", "compose", "run", "--rm", "e2e"]) == expected
    )


@pytest.mark.parametrize("paused", [True, False])
@pytest.mark.parametrize("reviewed", [True, False])
def test_snapshot_selection_marks_old_security_results_as_historical(paused, reviewed):
    state = _state()
    state.config.security = "auto"
    state.security = {"tree": state.last_tree, "needed": reviewed, "reviewed": reviewed, "files": 2}
    state.finish(Stop.STOPPED)
    old = report(state, {})
    assert "Secret scan · Completed" in old
    assert (
        "Security review · Completed"
        if reviewed
        else "Security review · Skipped by automatic policy"
    ) in old
    if paused:
        state.pause_tree = "changed"
    else:
        state.pending_tree = "changed"
    text = report(LoopState.from_json(state.to_json()), {})
    assert "Security verification · Incomplete" in text
    assert "Secret scan · Incomplete" in text and "Security review · Incomplete" in text
    assert "Earlier snapshot" in text
    assert "Secret scan · Completed" not in text and "Security review · Completed" not in text


@pytest.mark.parametrize(
    "description",
    [
        "✔ No tests found message is rendered",
        "✓ it shows 0 passed for empty results",
        "Tests: 0 results are displayed",
        "No tests executed warning is translated",
    ],
)
def test_php_summary_empty_words_in_test_descriptions(description):
    assert v.php_summary("phpunit", description + "\nOK (4 tests, 9 assertions)") == ("passed", 4)


@pytest.mark.parametrize(
    "summary",
    [
        "No tests executed!",
        "  INFO  No tests found.",
        "0 passed",
        "Tests: 0 passed (0 assertions)",
        "Tests: 0, Assertions: 0.",
        "OK (0 tests, 0 assertions)",
    ],
)
def test_php_summary_actual_empty_suite_wins(summary):
    assert v.php_summary("phpunit", "7 passed\n" + summary + "\r\n") == ("empty", 0)


@pytest.mark.parametrize(
    "record,scan,review",
    [
        ({}, "Pending", "Pending"),
        (
            {"scan_error": "could not scan", "needed": True},
            "Failed",
            "Pending · awaiting secret scan",
        ),
        (
            {"scan_error": "io", "scan_skipped": "io", "reviewed": True},
            "Skipped by user after failure",
            "Completed",
        ),
        ({"needed": True, "review_failed": True}, "Completed", "Failed"),
        ({"needed": True, "no_text": True}, "Completed", "Skipped · no reviewable text"),
        ({"needed": False}, "Completed", "Skipped by automatic policy"),
        ({"needed": True, "reviewed": True, "unscanned": ["a"]}, "Partial", "Completed"),
    ],
)
def test_security_progress_distinguishes_pending_failed_and_skipped(record, scan, review):
    state = _state()
    state.finish(Stop.FAILED)
    state.security = dict(record, tree=state.last_tree) if record else {}
    text = report(LoopState.from_json(state.to_json()), {})
    assert f"Secret scan · {scan}  \n" in text
    assert f"Security review · {review}  \n" in text


@pytest.mark.parametrize(
    "first,expected",
    [
        ("snapshot", "Possible flaky test (passed on unchanged files)"),
        ("older", "Passed after file changes"),
        ("", "snapshot comparison unavailable"),
    ],
)
def test_retry_notes_use_the_first_subsequent_pass(first, expected):
    state = _state()
    state.checks = [
        dict(
            command="pytest",
            kind="test",
            passed=True,
            tree="snapshot",
            output="3 passed",
            attempts=["failed", "passed"],
            attempt_trees=[first, "snapshot"],
        )
    ]
    text = report(LoopState.from_json(state.to_json()), {})
    assert expected in text
    assert ("flaky" in text) == (first == "snapshot")
    state.checks[0].pop("attempt_trees")
    legacy = report(LoopState.from_json(state.to_json()), {})
    assert "snapshot comparison unavailable" in legacy and "flaky" not in legacy


def test_verification_update_distinguishes_new_checks_from_reviewer_notes():
    state = _state()
    state.requirements = [
        {"text": "Deliver the app", "status": "met", "note": "Browser test not repeated yet."}
    ]
    state.checks = [
        dict(
            command="npx playwright test",
            kind="test",
            passed=True,
            tree="snapshot",
            output="5 passed",
            after_review=True,
            check_id=9,
        ),
        dict(
            command="pytest",
            kind="test",
            passed=True,
            tree="old",
            output="1 passed",
            after_review=True,
            check_id=8,
        ),
        dict(
            command="make test",
            kind="test",
            passed=False,
            tree="snapshot",
            output="failed",
            after_review=True,
            check_id=7,
        ),
    ]
    text = report(LoopState.from_json(state.to_json()), {})
    assert "Browser test not repeated yet." in text
    update = next(line for line in text.splitlines() if line.startswith("Verification update"))
    assert "C9" in update and "C8" not in update and "C7" not in update
    assert not state.checks_ok()
    state.checks = state.checks[:1]
    state.checks[0].pop("after_review")
    state.checks[0]["attempts"] = ["passed"]
    assert "Latest verification" in report(state, {})
    state.checks.append(
        dict(
            command="docker compose ps",
            kind="runtime",
            passed=False,
            tree="snapshot",
            exit=0,
            output="unhealthy",
        )
    )
    text = report(state, {})
    assert "All recorded checks passed" not in text
    assert "Runtime health remains unconfirmed" in text


@pytest.mark.parametrize("word", ["FAILURES!", "ERRORS!"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_php_failure_banner_is_read_with_either_line_ending(word, newline):
    # Windows runners end every line with a carriage return.
    output = newline.join(["build", word, "done", "OK (5 tests, 8 assertions)", ""])
    assert v.php_summary("phpunit", output) == ("failed", 0)
    assert v.runner_results(output).php == ("failed", 0)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_php_pass_is_still_read_with_either_line_ending(newline):
    output = newline.join(["it flags FAILURES! in the log", "OK (5 tests, 8 assertions)", ""])
    assert v.php_summary("phpunit", output) == ("passed", 5)


@pytest.mark.parametrize(
    "summary,failed",
    [
        ("1 failed in 0.08s", True),
        ("=== 1 failed, 2 passed in 0.08s ===", True),
        ("\x1b[31m== 1 error in 60.00s (0:01:00) ==\x1b[0m\r\n", True),
        ("12 passed, 0 failed in 0.1s", False),
        ("1 xfailed, 9 passed in 0.1s", False),
        ("test titled 2 failed in 0.1s", False),
        ("12 passed in 0.08s", False),
    ],
)
def test_pytest_wrapper_summary_evidence(summary, failed):
    assert v.runner_results(summary).failed == failed


@pytest.mark.parametrize(
    "summary,failed,empty",
    [
        ("1 deselected, 1 error in 0.04s", True, False),
        ("1 xfailed, 1 error in 0.05s", True, False),
        ("=== 2 skipped, 1 deselected in 0.08s ===", False, True),
        ("1 skipped in 0.01s", False, True),
        ("1 skipped, 2 passed in 0.04s", False, False),
    ],
)
def test_pytest_summary_distinguishes_errors_and_empty_runs(summary, failed, empty):
    result = v.runner_results(summary)
    assert (result.failed, result.empty) == (failed, empty)
