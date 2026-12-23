"""What the security check looks for, and what it leaves alone."""

from __future__ import annotations

import pytest

from polyglot_ai.core.review import loop_security as security
from polyglot_ai.core.review.loop import (
    LoopConfig,
    LoopState,
    ReviewReply,
    RoundRecord,
    Stop,
    apply_review,
    apply_security,
    rule_on_dispute,
)
from polyglot_ai.core.review.loop_changes import ChangeTracker, Changes, FileChange
from polyglot_ai.core.security import find_secrets, redact_secrets_in_content

BODY = "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9"


@pytest.mark.parametrize(
    ("text", "kind", "certain"),
    [
        ("AKIA" + "Q3R7TZ9WPLM2XN8V", "AWS access key", True),
        (f"sk-ant-api03-{BODY}", "API key", True),
        ("AIza" + BODY + "xY2z", "Google API key", True),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA7bqk3Zxw9", "Private key", True),
        ('password = "hunter2pass"', "Password or key", False),
        ("DATABASE_PASSWORD=hunter2pass", "Password or key", False),
        ("postgres://app:s3cretPw9@db/x", "Password in an address", False),
    ],
)
def test_a_secret_is_found_once_named_and_redacted(text, kind, certain):
    ((_, found, sure, value),) = find_secrets(text)
    assert (found, sure) == (kind, certain)
    assert redact_secrets_in_content(text) != text
    if "PRIVATE KEY" not in text:
        assert value not in redact_secrets_in_content(text)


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


def test_an_unknown_setting_is_automatic_and_an_old_loop_loads():
    assert LoopConfig(security="maybe").security == "auto"
    old = _state()
    data = __import__("json").loads(old.to_json())
    del data["security"], data["config"]["security"]
    loaded = LoopState.from_json(__import__("json").dumps(data))
    assert loaded.security == {} and security.section(loaded) == ""
