"""What the security check looks for, and what it leaves alone."""

from __future__ import annotations

import hmac
import os

import pytest

from polyglot_ai.core.review import loop_security as security
from polyglot_ai.core.review.loop import (
    LoopConfig,
    LoopState,
    ReviewReply,
    RoundRecord,
    Stop,
    accept_risks,
    apply_review,
    apply_security,
    rule_on_dispute,
)
from polyglot_ai.core.review.loop_changes import (
    ChangeTracker,
    Changes,
    FileChange,
    TrackingError,
    fingerprint_key,
)
from polyglot_ai.core.security import find_secrets, redact_secrets_in_content

BODY = "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9"
LINES = f"{BODY}{BODY}\n{BODY}{BODY}=="
PEM = ("Private key", True)


@pytest.mark.parametrize(
    ("text", "kind", "certain"),
    [
        ("AKIA" + "Q3R7TZ9WPLM2XN8V", "AWS access key", True),
        (f"sk-ant-api03-{BODY}", "API key", True),
        ("AIza" + BODY + "xY2z", "Google API key", True),
        (f"-----BEGIN RSA PRIVATE KEY-----\n{LINES}\n-----END RSA PRIVATE KEY-----", *PEM),
        (f"-----BEGIN PRIVATE KEY-----\n{LINES}", *PEM),
        (f"-----BEGIN ENCRYPTED PRIVATE KEY-----\n{LINES}", *PEM),
        (f"-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\n\n{LINES}", *PEM),
        ('K = "-----BEGIN PRIVATE KEY-----\\n' + BODY + "\\n" + BODY + '\\n"', *PEM),
        *((f"f('gh{kind}_{BODY}{BODY}')", "GitHub token", True) for kind in "pousr"),
        ("f('glpat-" + "aB3dE5f_G7hJ9kL1mN3pQ5r')", "GitLab token", True),
        ("f('glpat-" + "aB3dE5fG7hJ9kL1mN3pQ5_rS7t')", "GitLab token", True),
        ('password = "hunter2pass"', "Password or key", False),
        ("DATABASE_PASSWORD=hunter2pass", "Password or key", False),
        ("postgres://app:s3cretPw9@db/x", "Password in an address", False),
    ],
)
def test_a_secret_is_found_once_named_and_redacted(text, kind, certain):
    ((_, found, sure, value),) = find_secrets(text)
    assert (found, sure) == (kind, certain)
    hidden = redact_secrets_in_content(f"before\n{text}\nafter = 1\n")
    assert value not in hidden and find_secrets(hidden) == []
    assert hidden.startswith("before\n") and hidden.endswith("\nafter = 1\n")
    assert hidden.count("\n") == text.count("\n") + 3  # line numbers still fit the file


@pytest.mark.parametrize(
    "text",
    [
        "AKIAIOSFODNN7EXAMPLE",
        'password = "Enter your password"',
        "DB_PASSWORD=${DB_PASSWORD}",
        "API_KEY=your-key-here12",
        'SECRET_KEY = os.environ["SECRET_KEY1"]',
        'token = "authToken"',
        "postgres://postgres:postgres@db",
        'if "-----BEGIN PRIVATE KEY-----" in text:',
    ],
)
def test_a_placeholder_is_not_reported(text):
    assert find_secrets(text) == []


def test_a_password_in_a_test_is_left_out_and_a_real_key_is_not():
    row = {"line": 1, "kind": "Password or key", "certain": False, "print": "p"}
    files = ["tests/test_a.py", ".sample.yml", "docs/a.md", "src/a.py"]
    found = security.secret_findings([{**row, "file": f} for f in files])
    assert [f["file"] for f in found] == ["src/a.py"]
    sure = security.secret_findings([{**row, "certain": True, "file": files[0]}])
    assert sure[0]["severity"] == "high"


def _changes(path, patch):
    return Changes([FileChange("modified", path)], {path: patch})


@pytest.mark.parametrize(
    ("path", "patch", "area"),
    [
        ("app/thing.py", "-    if not user.is_staff:\n", "login and permissions"),
        ("app/thing.py", "+cursor.execute(q)\n", "database queries"),
        *(
            ("app/thing.py", f"-    {line}\n", "login and permissions")
            for line in (
                "if not user.is_authenticated:",
                "if check_password(raw):",
                "user_session = start()",
                "if user.has_perm('tasks.edit'):",
                "@staff_member_required",
                "class Edit(LoginRequiredMixin):",
                "if task.owner != user:",
                "if (!isAdmin(user)) return",
            )
        ),
        ("web/a.jsx", "+<p dangerouslySetInnerHTML={x} />\n", "HTML output"),
        ("frontend/package.json", '+"left-pad": "1"\n', "packages"),
        ("docker-compose.yml", "+ports:\n", "deployment settings"),
        ("backend/tasks/serializers.py", "+x = 1\n", "requests from outside"),
    ],
)
def test_what_a_change_touches(path, patch, area):
    assert area in security.areas(_changes(path, patch))


@pytest.mark.parametrize(
    ("path", "patch"),
    [
        ("src/calc.py", "+total = a + b\n context login\n"),
        *(
            ("src/calc.py", f"+{line}\n")
            for line in ("author = book.author", "log_output(x)", "logInfo(x)", "assigning = 1")
        ),
        ("README.md", "+Set your password and login\n"),
        ("tests/test_login.py", "+client.login(password='x')\n"),
        ("src/styles.css", "+.author { color: red }\n"),
    ],
)
def test_a_change_that_touches_nothing_sensitive(path, patch):
    assert security.areas(_changes(path, patch)) == []


@pytest.mark.asyncio
async def test_private_and_binary_files_are_named_not_passed(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    tracker = await ChangeTracker.open(root, tmp_path / ("a" * 32))
    before = await tracker.snapshot()
    (root / ".env").write_text("KEY=1\n")
    (root / "logo.png").write_bytes(b"\0\1")
    (root / "a.py").write_text("x = 1\n")
    found = await tracker.new_secrets(before, await tracker.snapshot())
    assert found == {"rows": [], "files": 1, "unscanned": [".env", "logo.png"]}


@pytest.mark.asyncio
async def test_a_moved_secret_is_not_new_and_no_value_is_stored(tmp_path):
    root, store = tmp_path / "p", tmp_path / ("b" * 32)
    root.mkdir()
    line = 'password = "hunter2pass"\n'
    (root / "a.py").write_text(line)
    tracker = await ChangeTracker.open(root, store)
    before = await tracker.snapshot()
    (root / "a.py").write_text("x = 1\n")
    (root / "b.py").write_text(line)
    assert (await tracker.new_secrets(before, await tracker.snapshot()))["rows"] == []
    assert not any(b"hunter2pass" in f.read_bytes() for f in store.iterdir())


def _state(**config):
    state = LoopState(LoopConfig(**config), "t", round=1, last_tree="t1")
    state.rounds = [RoundRecord(1, "approve", 0, 0, 0)]
    return state


def _hole(**more):
    return {
        "severity": "high",
        "file": "a.py",
        "title": "Open to anyone",
        "evidence": "x = y",
        **more,
    }


def _reply(*findings, verdict="changes_requested"):
    return ReviewReply(verdict, "", [], list(findings), "")


def test_what_follows_a_check():
    assert apply_security(_state(), [], _reply(verdict="approve")) == ""
    assert apply_security(_state(), [], _reply(_hole())) == "fix"
    assert apply_security(_state(max_rounds=1), [], _reply(_hole())) == "ask"
    assert apply_security(_state(), [], _reply()) == "unclear"
    assert apply_security(_state(), [], _reply(_hole(evidence=""))) == "unclear"
    state = _state(floor="high")
    assert apply_security(state, [], _reply(_hole(severity="medium"))) == ""
    assert state.ledger["F1"].parked_because == "below the floor"
    state.security = {"tree": "t1", "reviewed": True}
    assert "1 minor security finding left" == security.short(state)


def test_a_ruling_for_the_builder_also_settles_the_security_check():
    state = _state()
    apply_security(state, [], _reply(_hole()))
    state.ledger["F1"].dispute = "checked upstream"
    state.disputed_id = "F1"
    state.finish(Stop.DISAGREEMENT)
    rule_on_dispute(state, builder_is_right=True)
    assert state.ledger["F1"].status == "accepted"
    assert apply_security(state, [], _reply(_hole())) == ""


def test_the_reviewer_cannot_reopen_a_risk_the_user_accepted():
    state = _state()
    apply_security(state, [], _reply(_hole()))
    state.ledger["F1"].status = "accepted"
    state.round = 2
    apply_review(state, _reply(_hole()), {"a.py"})
    assert not state.blocking() and state.rounds[-1].verdict == "approve"
    assert "a risk you accepted" in state.rounds[-1].reviewer_summary


def test_accepting_one_risk_covers_only_that_code_at_that_severity():
    def after(**other):
        state = _state()
        first = _hole(title="SQL injection", line=3, evidence="cursor.execute(query)")
        apply_security(state, [], _reply(first))
        accept_risks(state, ["F1"], "local only")
        return apply_security(state, [], _reply({**first, **other})), state

    assert after()[0] == ""
    # No snapshot proves that this is the same occurrence.
    assert after(evidence="+    cursor.execute(query)\n     return rows", line=9)[0] == "fix"
    for other in (
        {"evidence": "cursor.execute(raw)", "line": 90},
        {"line": 90},
        {"severity": "critical"},
        {"severity": "critical", "evidence": ""},
    ):
        follows, state = after(**other)
        assert follows == "fix" and state.ledger["F1"].status == "accepted"
        assert [f.id for f in state.blocking()] == ["F2"]
        # The ordinary review keeps to the same rule.
        state = _state()
        apply_security(state, [], _reply(_hole(title="SQL injection", evidence="execute(query)")))
        accept_risks(state, ["F1"], "local only")
        apply_review(state, _reply(_hole(title="SQL injection", severity="critical")), {"a.py"})
        assert len(state.blocking()) == 1


@pytest.mark.parametrize("fold", ["review", "security"])
def test_two_places_with_one_title_are_two_findings(fold):
    state = _state(max_rounds=5)
    pair = [_hole(line=3, evidence="execute(one)"), _hole(line=90, evidence="execute(two)")]
    said = _reply(*pair, pair[0], _hole(evidence=""))
    if fold == "security":
        apply_security(state, [], said)
    else:
        apply_review(state, said, {"a.py"})
    assert [(f.id, f.line) for f in state.blocking()] == [("F1", 3), ("F2", 90)]
    if fold == "security":
        # Both reported as fixed, and both still there: neither replaces the other.
        for finding in state.ledger.values():
            finding.status = "fixed"
        assert apply_security(state, [], _reply(*pair)) == "ask"
        assert {f.line for f in state.blocking()} == {3, 90}


@pytest.mark.parametrize(("mode", "blocks"), [("off", False), ("auto", True)])
def test_a_high_security_finding_of_the_ordinary_review(mode, blocks):
    """Off is off: such a finding then follows the floor like any other."""
    state = _state(floor="critical", security=mode)
    apply_review(state, _reply(_hole(category="security")), {"a.py"})
    assert bool(state.blocking()) is blocks
    state.ledger["F1"].status = "open"
    assert bool(state.blocking()) is blocks


@pytest.mark.asyncio
async def test_fingerprints_need_a_key_that_is_not_in_the_store(tmp_path):
    root, store = tmp_path / "p", tmp_path / ("c" * 32)
    root.mkdir()
    key = fingerprint_key(tmp_path / "data")
    assert len(key) == 32 and fingerprint_key(tmp_path / "data") == key
    if os.name == "posix":
        assert (tmp_path / "data" / "loop-fingerprints.key").stat().st_mode & 0o077 == 0
    tracker = await ChangeTracker.open(root, store, key=key)
    before = await tracker.snapshot()
    (root / "a.py").write_text('password = "hunter2pass"\n')
    after = await tracker.snapshot()
    (row,) = (await tracker.new_secrets(before, after))["rows"]
    guess = hmac.new(store.name.encode(), b"hunter2pass", "sha256").hexdigest()
    assert not guess.startswith(row["print"])
    assert not any(key in f.read_bytes() for f in store.iterdir())
    # Reopened it compares the same; with another key it says it can't.
    again = await ChangeTracker.open(root, store, key=key)
    assert (await again.new_secrets(before, after))["rows"] == [row]
    other = await ChangeTracker.open(root, store, key=b"x" * 32)
    with pytest.raises(TrackingError, match="record of the secrets"):
        await other.new_secrets(before, after)


def test_an_unknown_setting_is_automatic_and_an_old_loop_loads():
    assert LoopConfig(security="maybe").security == "auto"
    old = _state()
    data = __import__("json").loads(old.to_json())
    del data["security"], data["config"]["security"]
    loaded = LoopState.from_json(__import__("json").dumps(data))
    assert loaded.security == {} and security.section(loaded) == ""


@pytest.mark.parametrize("fold", ["review", "security"])
def test_accepted_risk_preserves_repository_path_case(fold):
    state = _state()
    first = _hole(
        file="src/App.py", line=1, end_line=1, side="after", evidence="check_order(order)"
    )
    apply_security(state, [], _reply(first))
    accept_risks(state, ["F1"], "local only")
    assert apply_security(state, [], _reply(dict(first, file="./src/App.py"))) == ""
    other = _reply(dict(first, file="src/app.py"))
    if fold == "review":
        apply_review(state, other, {"src/App.py", "src/app.py"})
    else:
        assert apply_security(state, [], other) == "fix"
    assert state.ledger["F1"].status == "accepted"
    assert [f.file for f in state.blocking()] == ["src/app.py"]


@pytest.mark.parametrize("fold", ["review", "security"])
@pytest.mark.parametrize("status", ["open", "parked"])
def test_distinct_verified_site_survives_later_round(fold, status):
    from polyglot_ai.core.review.loop import decide_after_review

    state = _state(require_checks=False)
    first = _hole(
        category="security", line=1, end_line=1, side="after", evidence="check_order(order)"
    )
    apply_review(state, _reply(first), {"a.py"})
    state.ledger["F1"].status = status
    state.audit = status == "parked"
    state.round = 2
    other = dict(first, line=3, end_line=3, severity="critical", evidence="check_refund(refund)")
    if fold == "review":
        apply_review(state, _reply(other), {"a.py"})
        assert decide_after_review(state) == ("fix", "findings")
    else:
        assert apply_security(state, [], _reply(other)) == "fix"
    assert [(f.line, f.status, f.severity) for f in state.ledger.values()] == [
        (1, status, "high"),
        (3, "open", "critical"),
    ]


@pytest.mark.parametrize("fold", ["review", "security"])
@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("allow(user)", "disallow(user)"),
        ('grant("a b")', 'grant("ab")'),
        ("allow(user)", "allow(user) and allowed"),
    ],
)
def test_consent_requires_unchanged_source_lines(fold, old, new):
    state = _state()
    first = _hole(category="security", line=1, end_line=1, side="after", evidence=old)
    apply_security(state, [], _reply(first))
    accept_risks(state, ["F1"], "exception")
    state = LoopState.from_json(state.to_json())
    state.round = 2
    second = _reply(dict(first, evidence=new))
    if fold == "review":
        apply_review(state, second, {"a.py"})
    else:
        assert apply_security(state, [], second) == "fix"
    assert [f.evidence for f in state.blocking()] == [new]


def test_security_repeat_updates_severity():
    state = _state()
    apply_security(state, [], _reply(_hole()))
    apply_security(state, [], _reply(_hole(severity="critical")))
    assert [(f.id, f.severity) for f in state.blocking()] == [("F1", "critical")]


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [True, False])
@pytest.mark.parametrize("audit", [True, False])
async def test_only_proven_source_shift_preserves_consent(tmp_path, duplicate, audit):
    from polyglot_ai.core.review.quotes import decision_moves
    from polyglot_ai.core.review.loop import choose_findings

    root = tmp_path / "project"
    root.mkdir()
    tracker = await ChangeTracker.open(root, tmp_path / ("a" * 32))
    original = "cursor.execute(query)\nreturn rows\n"
    path = root / "a.py"
    path.write_text(original)
    state = _state()
    state.last_tree = await tracker.snapshot()
    first = _hole(
        category="security", line=1, end_line=1, side="after", evidence="cursor.execute(query)"
    )
    if audit:
        state.audit = True
        state.audit_tree = state.last_tree
        apply_review(state, _reply(first), set())
        choose_findings(state, [])
    else:
        apply_security(state, [], _reply(first))
        accept_risks(state, ["F1"], "one exception")
    state = LoopState.from_json(state.to_json())
    path.write_text((original if duplicate else "# header\n# more\n") + original)
    current = await tracker.snapshot()
    moves = decision_moves(state, tracker, current)
    assert moves == ({"F1": None} if duplicate else {"F1": 3})
    state.round = 2
    second = _reply(dict(first, line=3, end_line=3))
    if audit:
        apply_review(state, second, {"a.py"}, moves=moves)
    else:
        apply_security(state, [], second, moves=moves)
    assert bool(state.blocking()) == duplicate


def test_matching_suffix_in_another_function_does_not_prove_movement():
    from types import SimpleNamespace
    from polyglot_ai.core.review.quotes import decision_moves

    state = _state()
    apply_security(state, [], _reply(_hole(line=2, evidence="return allow(user)")))
    accept_risks(state, ["F1"], "one exception")
    snapshots = {
        "t1": "def read(user):\n    return allow(user)\n",
        "t2": "# permissions\ndef delete(user):\n    return allow(user)\n",
        "t3": "# permissions\ndef read(user):\n    return allow(user)\n",
    }
    tracker = SimpleNamespace(snapshot_text=lambda tree: lambda path: snapshots[tree])
    assert decision_moves(state, tracker, "t2") == {"F1": None}
    assert decision_moves(state, tracker, "t3") == {"F1": 3}
