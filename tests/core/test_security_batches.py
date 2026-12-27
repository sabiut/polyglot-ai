"""Security coverage invariants shared by every project layout."""

import json

import pytest

from polyglot_ai.core.review import loop_security as security
from polyglot_ai.core.review.loop import LoopConfig, LoopState, ReviewReply
from polyglot_ai.core.review.loop_changes import Changes, FileChange
from polyglot_ai.core.review.security_batches import Plan, dependency_summary


def added(body):
    return "diff --git a/path b/path\n--- /dev/null\n+++ b/path\n@@ -0,0 +1 @@\n" + "".join(
        "+" + line + "\n" for line in body.splitlines()
    )


def setup_plan(path, body, state=None):
    changes = Changes([FileChange("added", path)], {path: added(body)})
    state = state or LoopState(
        LoopConfig(), "task", base_tree="a", last_tree="b", reviewer_id="model"
    )
    required = security.SecurityDelivery(changes).required
    assert required == {path}
    return state, Plan(state, changes, required, 6000)


@pytest.mark.parametrize(
    "path",
    [
        "django/poetry.lock",
        "laravel/composer.lock",
        "ui/package-lock.json",
        "other/unknown.lock",
        "unfamiliar/service.xyz",
    ],
)
def test_all_projects_receive_every_character_and_resume_after_split(path):
    body = 'password = "placeholder"\n' + ("part 📋 " * 1500) + "\n" + ("line\n" * 1560)
    state, plan = setup_plan(path, body)
    assert plan.split()
    assert len(plan.queue) > 3
    assert "".join(
        plan.patches[p][start:end] for b in plan.queue for p, start, end in b.parts
    ) == added(body)
    assert plan.complete(ReviewReply("approve", "", [], [], ""))
    assert not state.security_done
    assert "part 📋" not in state.to_json()
    restored, again = setup_plan(path, body, LoopState.from_json(state.to_json()))
    assert again.index == 1 and again.queue == plan.queue
    assert restored.security["outstanding"] == [path]
    while again.index < len(again.queue):
        assert again.complete(ReviewReply("approve", "", [], [], ""))
    assert restored.security["outstanding"] == []
    assert len(restored.security["receipts"]) == len(plan.queue)


@pytest.mark.parametrize(
    "change", ["tree", "base", "model", "mode", "task", "patch", "corrupt", "order"]
)
def test_saved_coverage_cannot_skip_changed_input_or_damaged_batches(change):
    path = "composer.lock"
    body = "old text\n" * 2000
    state, plan = setup_plan(path, body)
    for _ in range(2):
        assert plan.complete(ReviewReply("approve", "", [], [], ""))
    if change == "tree":
        state.last_tree = "new"
    if change == "base":
        state.base_tree = "other"
    if change == "model":
        state.reviewer_id = "different"
    if change == "mode":
        state.config.security = "always"
    if change == "task":
        state.answers.append("new request")
    if change == "patch":
        body += "extra\n"
    if change == "corrupt":
        state.security["receipts"][0] = "invalid"
    if change == "order":
        state.security["receipts"].reverse()
    _, new = setup_plan(path, body, LoopState.from_json(state.to_json()))
    assert new.index == 0 and not new.receipts


@pytest.mark.parametrize(
    "path,data,summary",
    [
        (
            "composer.lock",
            {
                "packages": [{"name": "x", "version": "1", "type": "composer-plugin"}],
                "packages-dev": [],
            },
            "1 runtime · 0 development · 1 plugins",
        ),
        (
            "package-lock.json",
            {"packages": {"": {}, "node_modules/a": {"hasInstallScript": True}}},
            "1 entries · 1 with install scripts",
        ),
        ("Pipfile.lock", {"default": {"a": {}}, "develop": {"b": {}}}, "1 runtime · 1 development"),
        ("uv.lock", '[[package]]\nname = "example"\nversion = "1"', "1 package entries"),
        ("other.lock", {}, "No structured inventory"),
        ("composer.lock", {"packages": [False]}, "unreadable"),
        ("composer.lock", "bad json", "unreadable"),
    ],
)
def test_dependency_inventory_is_local_and_does_not_replace_raw_review(path, data, summary):
    body = data if isinstance(data, str) else json.dumps(data)
    state, plan = setup_plan(path, body)
    assert summary in state.security["dependencies"][0]
    assert added(body) in plan.current.text
    assert "example" not in state.security["dependencies"][0]
    assert "raw" in dependency_summary("composer.lock", '-old\n+{"packages":[]}')


def test_incomplete_security_record_never_counts_as_reviewed():
    state, plan = setup_plan("composer.lock", "test\n" * 2500)
    state.security.update(tree=state.last_tree, reviewed=True, needed=True)
    assert not state.security_done
    state.security["outstanding"] = []
    assert not state.security_done
    state.security["batches_done"] = "1"
    restored = LoopState.from_json(state.to_json())
    assert not restored.security_done and restored.security["invalid_record"]


@pytest.mark.parametrize(
    "name,body,expected",
    [
        ("pylock.toml", '[[packages]]\nname="demo"', "1 package entries"),
        ("pylock.dev.toml", '[[packages]]\nname="demo"', "1 package entries"),
        ("Package.resolved", '{"pins":[{"state":{"revision":"demo"}}]}', "1 pins"),
        ("go.work.sum", "demo v1.0.0 h1:abc", "1 modules"),
    ],
)
def test_additional_lock_formats(name, body, expected):
    _, plan = setup_plan("service/" + name, body)
    assert expected in plan.dependencies[0] and "demo" not in plan.dependencies[0]
    assert body in plan.current.text.replace("\n+", "\n")


@pytest.mark.asyncio
async def test_modified_lockfile_uses_verified_snapshots_for_inventory(tmp_path):
    from polyglot_ai.core.review.loop_changes import ChangeTracker
    from polyglot_ai.core.review.security_batches import prepare

    root = tmp_path / "app"
    root.mkdir()
    path = "composer.lock"
    tracker = await ChangeTracker.open(root, tmp_path / "store")
    (root / path).write_text('{"packages":[]}')
    before = await tracker.snapshot()
    (root / path).write_text('{"packages":[{"name":"demo","version":"1"}]}')
    after = await tracker.snapshot()
    changes = Changes([FileChange("modified", path)], {path: "-old\n+new"})
    state = LoopState(LoopConfig(), "task", base_tree=before, last_tree=after)
    plan = await prepare(state, changes, {path}, 5000, tracker=tracker, before=before, after=after)
    assert "before Composer · 0 runtime" in plan.dependencies[0]
    assert "after Composer · 1 runtime" in plan.dependencies[0]
    assert "-old\n+new" in plan.current.text


@pytest.mark.parametrize(
    "path",
    [
        "go.work",
        "ios/Package.swift",
        "client/pubspec.yaml",
        "Directory.Packages.props",
        "src/App.csproj",
        "lib/app.FSPROJ",
        "app.vbproj",
        "pnpm-workspace.yaml",
        "requirements-dev.txt",
        "build.gradle.kts",
    ],
)
def test_manifest_alone_triggers_review(path):
    changes = Changes([FileChange("modified", path)], {path: "+version = 2"})
    assert security.areas(changes) == ["packages"]
    assert security.SecurityDelivery(changes).required == {path}
    assert not security.areas(
        Changes([FileChange("modified", path + ".bak")], {path + ".bak": "+version = 2"})
    )


@pytest.mark.parametrize(
    "field",
    ["pending_findings", "pending_scan", "dependencies", "audit_paths", "retained", "outstanding"],
)
def test_malformed_saved_loop_progress_requires_a_fresh_check(field):
    from polyglot_ai.core.review.loop import report

    state = LoopState(
        LoopConfig(),
        "task",
        last_tree="tree",
        security={"tree": "tree", "reviewed": True, field: 1},
    )
    restored = LoopState.from_json(state.to_json())
    assert not restored.security_done
    assert "invalid" in report(restored, {})


@pytest.mark.asyncio
async def test_evidence_matches_before_or_after_blobs_and_never_the_live_file(tmp_path):
    from polyglot_ai.core.review.loop_changes import ChangeTracker
    from polyglot_ai.core.review.security_batches import snapshot_validator

    root = tmp_path / "project"
    root.mkdir()
    tracker = await ChangeTracker.open(root, tmp_path / "store")
    path = root / "demo.py"
    path.write_text("old_call()\n")
    before = await tracker.snapshot()
    path.write_text("new_call()\n")
    after = await tracker.snapshot()
    path.write_text("live_call()\n")
    verify = snapshot_validator(tracker, after, base=before)
    assert verify(dict(file="demo.py", line=1, evidence="old_call()"))
    assert verify(dict(file="demo.py", line=1, evidence="new_call()"))
    assert not verify(dict(file="demo.py", line=1, evidence="live_call()"))
    assert not verify(dict(file="other.py", line=1, evidence="new_call()"))


def test_withdrawn_claim_is_not_reopened_by_restoring_receipts():
    path = "composer.lock"
    body = "old text\n" * 2000
    state, plan = setup_plan(path, body)
    finding = dict(title="Outdated package", file=path, severity="medium", evidence="old text")
    assert plan.complete(ReviewReply("changes_requested", "", [], [finding], ""))
    (key,) = plan.claims.rows
    previous = [dict(id=key, status="withdrawn", note="The package is a development fixture.")]
    assert plan.complete(ReviewReply("approve", "", previous, [], ""))
    restored, retry = setup_plan(path, body, LoopState.from_json(state.to_json()))
    assert retry.index == 2 and not retry.combined()
    assert "development fixture" in restored.security["decisions"][0]


@pytest.mark.parametrize(
    "proof,accepted",
    [
        ("ok", False),
        ("original_call(request)", False),
        ("old_guard(request)", False),
        ("require_owner(request)", True),
    ],
)
def test_high_security_withdrawal_requires_distinct_current_evidence(proof, accepted):
    from types import SimpleNamespace

    from polyglot_ai.core.review.security_batches import snapshot_validator, verify_review

    def snapshot_text(tree):
        return lambda path: (
            "original_call(request)\nrequire_owner(request)"
            if tree == "new"
            else "old_guard(request)"
        )

    verify = snapshot_validator(SimpleNamespace(snapshot_text=snapshot_text), "new", base="old")
    claim = SimpleNamespace(
        file="view.py",
        severity="high",
        evidence="original_call(request)",
        category="security",
        key="",
    )
    decision = dict(
        id="F1",
        status="withdrawn",
        note="The handler now enforces ownership.",
        evidence=proof,
        line=1,
    )
    reply = ReviewReply("approve", "", [decision], [], "")
    verify_review(reply, verify, {"F1": claim})
    assert decision["status"] == ("withdrawn" if accepted else "open")


@pytest.mark.parametrize(
    "proof", ["first_call(request)\r\nsecond_call(request)", "second_call(request)"]
)
def test_withdrawal_requires_new_lines_not_a_reformatted_original(proof):
    from types import SimpleNamespace
    from polyglot_ai.core.review.security_batches import justified, snapshot_validator

    body = "first_call(request)\nsecond_call(request)"
    tracker = SimpleNamespace(snapshot_text=lambda tree: lambda path: body)
    verify = snapshot_validator(tracker, "new")
    claim = dict(file="view.py", severity="critical", evidence=body, line=1)
    assert verify(claim)
    assert not justified(
        dict(note="The handler already validates ownership.", evidence=proof, line=1), claim, verify
    )


@pytest.mark.asyncio
async def test_rejected_audit_quote_retains_only_location_across_restart():
    from polyglot_ai.core.review import security_batches as engine
    from polyglot_ai.core.review.loop import apply_review

    state = LoopState(LoopConfig(), "audit", audit=True, round=1, pending_tree="tree")
    claim = dict(
        file="a.py",
        title="Missing check",
        category="security",
        severity="high",
        line=2,
        evidence="fabricated()",
    )
    reply = ReviewReply("changes_requested", "", [], [claim], "")
    engine.verify_review(reply, lambda row: False, {})
    state.security = engine.save_audit(state, "tree", {"a.py": "source"}, reply)
    assert "fabricated" not in state.security["audit_reply"]

    async def read(tool, args):
        return "source"

    state = LoopState.from_json(state.to_json())
    _, restored = await engine.restore_audit(state, read)
    for _ in range(2):
        engine.verify_review(restored, lambda row: False, {}, audit=True)
    apply_review(state, restored, set())
    (item,) = LoopState.from_json(state.to_json()).ledger.values()
    assert item.reported_line == 2 and item.line is None and not item.evidence


@pytest.mark.parametrize("second", [2, 81])
def test_rejected_audit_quotes_keep_distinct_hints_after_restart(second):
    from polyglot_ai.core.review import security_batches as engine
    from polyglot_ai.core.review.loop import apply_review

    state = LoopState(LoopConfig(), "audit", audit=True, round=1)
    claim = dict(
        file="a.py",
        title="Missing check",
        category="security",
        severity="high",
        line=1,
        evidence="invented()",
    )
    reply = ReviewReply(
        "changes_requested", "", [], [claim, dict(claim, line=second), dict(claim)], ""
    )
    engine.verify_review(reply, lambda row: False, {}, audit=True)
    apply_review(state, reply, set())
    items = list(LoopState.from_json(state.to_json()).ledger.values())
    assert [item.reported_line for item in items] == [1, second]
    assert all(item.status == "parked" and not item.line and not item.evidence for item in items)


@pytest.mark.asyncio
async def test_unreadable_group_splits_and_resumes_only_the_unfinished_child():
    from polyglot_ai.core.review import security_batches as engine

    paths = ["a.py", "b.php"]
    changes = Changes(
        [FileChange("added", path) for path in paths],
        {path: added("password = 'placeholder'") for path in paths},
    )
    state = LoopState(LoopConfig(), "task", base_tree="a", last_tree="b", reviewer_id="model")
    plan = Plan(state, changes, set(paths), 6000)
    attempts = []
    checkpoints = []

    async def save():
        checkpoints.append(state.to_json())

    async def guard():
        assert len(attempts) < 5

    async def ask(label, payload, received, before_correction):
        received(payload)
        attempts.append(payload)
        if len(attempts) in (3, 5):
            return ReviewReply("approve", "", [], [], "")

    with pytest.raises(engine.Incomplete, match="automatic retries"):
        await engine.run_batches(plan, ask, guard=guard, checkpoint=save)
    assert len(attempts) == 4
    state = LoopState.from_json(checkpoints[-1])
    assert state.security["verdict_gap"] and not engine.complete(state.security)
    assert state.security["batches_done"] == 1
    assert state.security["outstanding"] == ["b.php"]
    again = Plan(state, changes, set(paths), 6000)
    assert again.index == 1
    result = await engine.run_batches(again, ask, guard=guard, checkpoint=save)
    assert result.verdict == "approve" and engine.complete(state.security)
    assert "b.php" in attempts[-1] and "a.py" not in attempts[-1]


@pytest.mark.asyncio
async def test_unreadable_large_batch_has_global_retry_limit():
    from polyglot_ai.core.review import security_batches as engine

    state, plan = setup_plan("app.py", "password = 1\n" + "x" * 20000)
    calls = []

    async def ask(label, payload, received, before_correction):
        calls.append(label)
        received(payload)

    async def guard():
        assert len(calls) < 4

    async def save():
        pass

    with pytest.raises(engine.Incomplete):
        await engine.run_batches(plan, ask, guard=guard, checkpoint=save)
    assert 2 <= len(calls) <= 4
    assert plan.index == 0 and state.security["verdict_gap"]
    assert state.security["fresh_retries"] == 1
    assert 1 <= state.security["verdict_splits"] <= 2
    assert not engine.complete({"verdict_gap": True, "reviewed": True})
    assert not engine.valid_record({"invalid_replies": True})
    assert "private" not in str(
        engine.progress({"reply_issue": "private", "response_finish": "private"})
    )


@pytest.mark.asyncio
async def test_rejected_call_keeps_only_supported_text_findings_after_approval():
    from polyglot_ai.core.review import security_batches as engine
    from tests.core.test_loop_reviewer import _Reviewer, _call, _review

    state, plan = setup_plan("docker-compose.yml", "privileged: true")
    claim = dict(
        file="docker-compose.yml",
        line=1,
        title="Check container privileges",
        severity="high",
        evidence="privileged: true",
    )

    def validate(row):
        return row["evidence"] == claim["evidence"]

    plan.validate = plan.claims.validate = validate
    call = _call(1, "file_read", path="private-tool-argument")
    call.delta_content = json.dumps(
        {"findings": [claim, dict(claim, evidence="unsupported text", title="Unsupported")]}
    )
    provider = _Reviewer([[call]])
    ran = []
    snapshots = []

    async def save():
        snapshots.append(state.to_json())

    async def guard():
        pass

    async def ask(label, payload, received, before_correction):
        received(payload)
        result = await _review(
            provider,
            ran=ran,
            max_tool_rounds=0,
            security_record=state.security,
            before_correction=before_correction,
        )
        return result.reply

    verdict = await engine.run_batches(plan, ask, guard=guard, checkpoint=save)
    assert not ran and len(provider.requests) == 2
    assert state.security["reply_issue"] == "tool_call"
    assert verdict.verdict == "changes_requested"
    assert [row["title"] for row in verdict.findings] == [claim["title"]]
    assert any(json.loads(s)["security"].get("retained") for s in snapshots[:-1])
    assert all("private-tool-argument" not in s and "unsupported text" not in s for s in snapshots)


@pytest.mark.asyncio
async def test_small_group_resizes_on_context_rejection_and_resumes_only_remaining_file():
    from polyglot_ai.core.review import security_batches as engine

    paths = ["a.py", "b.php"]
    changes = Changes(
        [FileChange("modified", p) for p in paths], {p: "+" + "x" * 1100 for p in paths}
    )
    state = LoopState(LoopConfig(), "task", base_tree="a", last_tree="b", reviewer_id="model")
    plan = Plan(state, changes, set(paths), 6000)
    assert len(plan.queue) == 1 and len(plan.current.text) < engine.MIN_WIDTH
    calls = []

    async def guard():
        assert len(calls) < 4

    async def save():
        pass

    async def ask(label, payload, received, before_correction):
        calls.append(payload)
        if len(payload) > 2000 or len(calls) == 3:
            raise engine.ResizeBatch
        received(payload)
        return ReviewReply("approve", "", [], [], "")

    with pytest.raises(engine.RetryBatch):
        await engine.run_batches(plan, ask, guard=guard, checkpoint=save)
    assert state.security["outstanding"] == ["b.php"] and not engine.complete(state.security)
    again = Plan(LoopState.from_json(state.to_json()), changes, set(paths), 6000)
    assert again.index == 1 and not again.split()
    result = await engine.run_batches(again, ask, guard=guard, checkpoint=save)
    assert result.verdict == "approve" and engine.complete(again.record)
    assert len(calls) == 4 and "a.py" not in calls[-1] and "b.php" in calls[-1]
