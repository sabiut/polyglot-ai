"""The same finding decisions exercised through each workflow's public entry points."""

from types import SimpleNamespace

import pytest

from polyglot_ai.core.review.loop import (
    LoopState,
    Stop,
    accept_risks,
    apply_review,
    apply_security,
    choose_findings,
    decide_after_review,
)
from polyglot_ai.core.review.quotes import decision_moves
from tests.core.test_loop_security import _hole, _reply, _state
from tests.core.test_pr_followup import BUG, _answer, _finding, pulls  # noqa: F401
from tests.core.test_pr_review import _model, fetch, origin  # noqa: F401

LINE = "return allow(user)"
READ = f"def read(user):\n    {LINE}\n"
DELETE = READ.replace("read", "delete")


def issue(line=2, **changes):
    return (
        _hole(category="security", line=line, end_line=line, side="after", evidence=LINE) | changes
    )


@pytest.mark.parametrize("workflow", ["audit", "build", "security"])
@pytest.mark.parametrize(
    ("text", "line", "covered"),
    [
        (READ, 2, True),
        (READ + "# footer\n", 2, True),
        ("# header\n" + READ, 3, True),
        (DELETE, 2, False),
        ("def read(user):\n    return False\n" + DELETE, 4, False),
        (DELETE + "\n" + READ, 2, False),
        (READ + "\n" + DELETE, 5, False),
        (None, 2, False),
    ],
)
def test_consent_matrix(workflow, text, line, covered):
    state = _state(require_checks=False)
    if workflow == "audit":
        state.audit = True
        state.audit_tree = state.last_tree
        apply_review(state, _reply(issue()), set())
        choose_findings(state, [])
    else:
        apply_security(state, [], _reply(issue()))
        accept_risks(state, ["F1"], "Read only")
    state = LoopState.from_json(state.to_json())
    state.round = 2
    snapshots = {"t1": READ, "t2": text}
    tracker = SimpleNamespace(snapshot_text=lambda tree: lambda path: snapshots[tree])
    moves = decision_moves(state, tracker, "t2")
    reply = _reply(issue(line))
    if workflow == "security":
        outcome = apply_security(state, [], reply, moves=moves)
        assert (outcome == "") == covered
    else:
        apply_review(state, reply, {"a.py"}, moves=moves)
        assert (decide_after_review(state) == ("done", Stop.APPROVED)) == covered
    assert bool(state.blocking()) != covered


@pytest.mark.parametrize("workflow", ["build", "audit", "security"])
@pytest.mark.parametrize(
    ("severity", "expected"), [("low", "parked"), ("medium", "parked"), ("high", "open")]
)
def test_eligibility_matrix(workflow, severity, expected):
    state = _state(floor="critical", require_checks=False)
    first = issue(severity="low")
    second = issue(severity=severity, body="Updated")
    if workflow == "security":
        apply_security(state, [], _reply(first))
        apply_security(state, [], _reply(second))
    else:
        ordinary = dict(second, category="bug", side="", end_line=None)
        if workflow == "audit":
            state.audit = True
            apply_review(state, _reply(first, ordinary), set())
        else:
            apply_review(state, _reply(first), {"a.py"})
            state.round = 2
            apply_review(state, _reply(ordinary, verdict="approve"), {"a.py"})
            assert (decide_after_review(state) == ("done", Stop.APPROVED)) == (expected == "parked")
    (item,) = state.ledger.values()
    assert (item.status, item.severity, item.category, item.verified) == (
        expected,
        severity,
        "security",
        True,
    )
    assert bool(state.blocking()) == (expected == "open")


@pytest.mark.parametrize("workflow", ["build", "security"])
@pytest.mark.parametrize(
    ("old", "new", "same"),
    [
        ("allow(user)", "disallow(user)", False),
        ('grant("a b")', 'grant("ab")', False),
        ("allow(user)", "allow(user)", True),
    ],
)
def test_recurrence_matrix(workflow, old, new, same):
    state = _state(max_rounds=5)
    apply_review(state, _reply(issue(evidence=old)), {"a.py"})
    state.round = 2
    fixed = _reply(verdict="approve")
    fixed.previous = [dict(id="F1", status="fixed")]
    apply_review(state, fixed, {"a.py"})
    state = LoopState.from_json(state.to_json())
    state.round = 3
    reply = _reply(issue(evidence=new))
    if workflow == "security":
        assert apply_security(state, [], reply) == ("ask" if same else "fix")
    else:
        apply_review(state, reply, {"a.py"})
        assert state.reopened == same
    if not same:
        assert state.ledger["F1"].status == "fixed"
        assert state.ledger["F2"].evidence == new


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "quote", "changed"),
    [
        ("a.py", BUG.strip(), False),
        ("a.py", "charge(order)", True),
        ("b.py", "return order.total", True),
    ],
)
async def test_confirmation_matrix(pulls, path, quote, changed):  # noqa: F811
    old = _finding(reason="Previous opinion", edited="My wording", counter_evidence="Old")
    if changed:
        old.quote, old.evidence = "missing", "missing()"
    last, work = pulls({}, old)
    await last.settle(work, _model(_answer("open", quote, path)), None)
    (item,) = last.findings
    assert item.verified and item.file == path and item.edited == "My wording"
    assert item.confirmed != changed
    if changed:
        assert not item.reason and not item.counter_evidence
    work.review.findings = last.findings
    second = _model(_answer("confirmed"))
    await work.challenge(second)
    assert len(second.provider.requests) == int(changed)
    assert item.confirmed


@pytest.mark.parametrize("workflow", ["audit", "build", "security"])
@pytest.mark.parametrize("moved_owner", ["delete", "read", None])
def test_consent_checks_the_enclosing_function(workflow, moved_owner):
    setup = "    user = normalize(user)\n"
    old = "def read(user):\n" + setup + "    " + LINE + "\n"
    new = (
        old.replace(setup, f"    return False\n\ndef {moved_owner}(user):\n" + setup)
        if moved_owner
        else "# header\n" + old
    )
    state = _state(require_checks=False)
    if workflow == "audit":
        state.audit = True
        state.audit_tree = state.last_tree
        apply_review(state, _reply(issue(3)), set())
        choose_findings(state, [])
    else:
        apply_security(state, [], _reply(issue(3)))
        accept_risks(state, ["F1"], "Read only")
    state = LoopState.from_json(state.to_json())
    state.round = 2
    tracker = SimpleNamespace(snapshot_text=lambda tree: lambda path: old if tree == "t1" else new)
    moves = decision_moves(state, tracker, "t2")
    reply = _reply(issue(6 if moved_owner else 4))
    if workflow == "security":
        apply_security(state, [], reply, moves=moves)
    else:
        apply_review(state, reply, {"a.py"}, moves=moves)
    assert bool(state.blocking()) == bool(moved_owner)


@pytest.mark.parametrize("workflow", ["build", "security"])
@pytest.mark.parametrize("reverse", [True, False])
def test_exact_recurrence_precedes_duplicate_grouping(workflow, reverse):
    state = _state(max_rounds=5)
    exact = issue(evidence="allow(user)")
    longer = issue(evidence="allow(user)\nlog(user)", end_line=3)
    apply_review(state, _reply(exact), {"a.py"})
    state.round = 2
    fixed = _reply(verdict="approve")
    fixed.previous = [dict(id="F1", status="fixed")]
    apply_review(state, fixed, {"a.py"})
    state = LoopState.from_json(state.to_json())
    state.round = 3
    reply = _reply(longer, exact) if reverse else _reply(exact, longer)
    if workflow == "security":
        assert apply_security(state, [], reply) == "ask"
    else:
        apply_review(state, reply, {"a.py"})
        assert state.reopened and decide_after_review(state) == ("done", Stop.SECURITY)
    (item,) = state.blocking()
    assert item.evidence == exact["evidence"]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [True, False])
@pytest.mark.parametrize("verdict", ["confirmed", "rejected", "uncertain"])
async def test_independent_verdict_is_bound_to_challenger(pulls, changed, verdict):  # noqa: F811
    from polyglot_ai.core.review.pr.followup import FollowUp

    old = _finding(reason="Previous model", verdict=verdict, edited="My draft", ticked=False)
    last, work = pulls({}, old)
    if changed:
        work.review.challenger = "new:model"
    last = FollowUp(last.earlier, work.snapshot, work.review)
    await last.settle(work, _model(_answer("open", BUG.strip())), None)
    work.review.findings = last.findings
    (item,) = last.findings
    assert item.edited == "My draft"
    assert item.verdict == ("" if changed else verdict)
    if changed:
        assert not item.reason and not item.counter_evidence
    second = _model(_answer("confirmed"))
    await work.challenge(second)
    assert len(second.provider.requests) == int(changed)


@pytest.mark.parametrize("status", ["open", "parked"])
@pytest.mark.parametrize("current", ["allow(user)", "disallow(user)", None])
def test_earlier_proof_must_still_exist_at_its_location(status, current):
    from polyglot_ai.core.review.quotes import review_context

    state = _state(floor="critical" if status == "parked" else "medium")
    apply_review(state, _reply(issue(evidence="allow(user)", severity="medium")), {"a.py"})
    assert state.ledger["F1"].status == status
    state = LoopState.from_json(state.to_json())
    state.round = 2
    text = "# header\n" + current + "\n" if current else None
    tracker = SimpleNamespace(snapshot_text=lambda tree: lambda path: text)
    context = review_context(state, tracker, "t2")
    incoming = issue(category="bug", side="", end_line=None, evidence=current or "disallow(user)")
    apply_review(state, _reply(incoming), {"a.py"}, **context)
    (item,) = state.blocking()
    assert item.severity == "high" and item.category == "security"
    assert item.evidence == incoming["evidence"]
    assert item.verified == (current == "allow(user)")


@pytest.mark.parametrize("current", ["allow(user)", "disallow(user)"])
def test_security_repeat_carries_current_evidence(current):
    from polyglot_ai.core.review.quotes import review_context

    state = _state()
    apply_security(state, [], _reply(issue(evidence="allow(user)")))
    tracker = SimpleNamespace(snapshot_text=lambda tree: lambda path: "# header\n" + current)
    context = review_context(state, tracker, "t2")
    apply_security(state, [], _reply(issue(evidence=current)), **context)
    (item,) = state.blocking()
    assert item.evidence == current and item.verified


@pytest.mark.parametrize("workflow", ["audit", "build", "security"])
@pytest.mark.parametrize("change", ["decorator", "guard", "comment"])
def test_consent_tracks_python_context(workflow, change):
    from polyglot_ai.core.review.quotes import review_context

    setup = "    user = normalize(user)\n"
    new = READ.replace("    return", setup + "    return")
    old = {
        "decorator": "@require_login\n" + new,
        "guard": new.replace(setup, "    require_login(user)\n" + setup),
        "comment": "# header\n" + new,
    }[change]
    state = _state(require_checks=False)
    if workflow == "audit":
        state.audit = True
        state.audit_tree = state.last_tree
        apply_review(state, _reply(issue(4)), set())
        choose_findings(state, [])
    else:
        apply_security(state, [], _reply(issue(4)))
        accept_risks(state, ["F1"], "Requires login")
    state = LoopState.from_json(state.to_json())
    state.round = 2
    tracker = SimpleNamespace(snapshot_text=lambda tree: lambda path: old if tree == "t1" else new)
    context = review_context(state, tracker, "t2")
    if workflow == "security":
        apply_security(state, [], _reply(issue(3)), **context)
    else:
        apply_review(state, _reply(issue(3)), {"a.py"}, **context)
    assert bool(state.blocking()) == (change != "comment")
    if workflow == "audit" and change == "comment":
        # A shifted, declined site must still be recognised after a restart.
        state = LoopState.from_json(state.to_json())
        assert not state.ledger["F1"].evidence
        state.round = 3
        apply_review(state, _reply(issue(3)), {"a.py"}, **review_context(state, tracker, "t3"))
        assert not state.blocking()


@pytest.mark.parametrize("workflow", ["previous", "omitted", "security"])
@pytest.mark.parametrize("current", [READ, READ.replace("allow", "deny"), None])
def test_unrefreshed_evidence(workflow, current):
    from polyglot_ai.core.review.loop import fix_message
    from polyglot_ai.core.review.quotes import review_context

    state = _state()
    apply_review(state, _reply(issue()), {"a.py"})
    state.round = 2
    tracker = SimpleNamespace(snapshot_text=lambda tree: lambda path: current)
    context = review_context(state, tracker, "t2")
    reply = _reply()
    if workflow == "security":
        apply_security(state, [], reply, **context)
    else:
        if workflow == "previous":
            reply.previous = [dict(id="F1", status="open")]
        apply_review(state, reply, {"a.py"}, **context)
    state = LoopState.from_json(state.to_json())
    (item,) = state.blocking()
    assert item.verified == (current == READ)
    assert (LINE in fix_message(state, "Reviewer", "findings")) == (current == READ)


@pytest.mark.parametrize("workflow", ["audit", "build", "security"])
@pytest.mark.parametrize("severity", ["high", "critical"])
def test_broad_quote_cannot_collapse_two_sites(workflow, severity):
    from itertools import permutations

    one, two = "first_action()", "second_action()"
    broad = issue(1, evidence=one + "\n" + two, end_line=2, severity=severity)
    for rows in permutations([issue(1, evidence=one), issue(2, evidence=two), broad]):
        state = _state()
        if workflow == "security":
            apply_security(state, [], _reply(*rows))
        else:
            state.audit = workflow == "audit"
            apply_review(state, _reply(*rows), {"a.py"})
        assert [(f.line, f.severity, f.evidence) for f in state.ledger.values()] == [
            (1, severity, one),
            (2, "high", two),
        ]


@pytest.mark.parametrize("workflow", ["build", "security", "audit"])
@pytest.mark.parametrize("change", ["removed_guard", "comment", "other_function", "invalid"])
def test_same_line_consent_checks_entire_function(workflow, change):
    from polyglot_ai.core.review.quotes import review_context

    header = "def read(user):"
    old = READ.replace("    return", "    require_login(user)\n    return")
    new = {
        "removed_guard": READ,
        "comment": old.replace("    require", "    # Verify login\n    require"),
        "other_function": old + "\n" + DELETE,
        "invalid": header + "\n    if\n",
    }[change]
    state = _state(require_checks=False)
    row = issue(1, evidence=header)
    if workflow == "audit":
        state.audit = True
        state.audit_tree = state.last_tree
        apply_review(state, _reply(row), set())
        choose_findings(state, [])
    else:
        apply_security(state, [], _reply(row))
        accept_risks(state, ["F1"], "Login enforced")
    state = LoopState.from_json(state.to_json())
    state.round = 2
    tracker = SimpleNamespace(snapshot_text=lambda t: lambda p: old if t == "t1" else new)
    context = review_context(state, tracker, "t2")
    if workflow == "security":
        apply_security(state, [], _reply(row), **context)
    else:
        apply_review(state, _reply(row), {"a.py"}, **context)
    assert bool(state.blocking()) == (change in {"removed_guard", "invalid"})


@pytest.mark.parametrize("current", [READ, READ.replace("allow", "deny"), None])
@pytest.mark.parametrize("reopen", [True, False])
def test_fixed_evidence_on_reopening(current, reopen):
    from polyglot_ai.core.review.loop import fix_message
    from polyglot_ai.core.review.quotes import review_context

    state = _state()
    apply_review(state, _reply(issue()), {"a.py"})
    state.round = 2
    fixed = _reply(verdict="approve")
    fixed.previous = [dict(id="F1", status="fixed")]
    apply_review(state, fixed, {"a.py"})
    state = LoopState.from_json(state.to_json())
    state.round = 3
    tracker = SimpleNamespace(snapshot_text=lambda t: lambda p: current)
    reply = _reply()
    if reopen:
        reply.previous = [dict(id="F1", status="open")]
    apply_review(state, reply, {"a.py"}, **review_context(state, tracker, "t3"))
    state = LoopState.from_json(state.to_json())
    item = state.ledger["F1"]
    assert item.status == ("open" if reopen else "fixed")
    assert item.closed == (None if reopen else 2)
    assert item.verified == (not reopen or current == READ)
    assert (LINE in fix_message(state, "Reviewer", "findings")) == (reopen and current == READ)


@pytest.mark.parametrize("mode", ["build", "audit", "unverified"])
@pytest.mark.parametrize("severity", ["high", "critical"])
def test_mixed_quote_order(mode, severity):
    from itertools import permutations

    from polyglot_ai.core.review.security_batches import snapshot_validator, verify_review

    one, two = "first_action()", "second_action()"
    text = one + "\n" + two
    tracker = SimpleNamespace(snapshot_text=lambda t: lambda p: text)
    verify = snapshot_validator(tracker, "t1")
    rows = [
        issue(1, category="bug", evidence=one, side="", end_line=None),
        issue(2, category="bug", evidence=two, side="", end_line=None),
        issue(1, evidence=text, end_line=2, severity=severity),
    ]
    for order in permutations(rows):
        state = _state()
        state.audit = mode == "audit"
        reply = _reply(*(dict(row) for row in order))
        if mode != "unverified":
            verify_review(reply, verify, state.ledger, audit=state.audit)
        apply_review(state, reply, {"a.py"})
        assert [(f.line, f.severity, f.category) for f in state.blocking()] == [
            (1, severity, "security"),
            (2, "high", "bug"),
        ]
        if mode != "unverified":
            assert [(f.evidence, f.verified) for f in state.blocking()] == [
                (one, True),
                (two, True),
            ]


@pytest.mark.parametrize("prefix", ["require_login(user)", "# note"])
def test_module_scope_consent_checks_preceding_guard(prefix):
    current = "user = normalize(user)\nallow(user)\n"
    old = prefix + "\n" + current
    state = _state()
    apply_security(state, [], _reply(issue(3, evidence="allow(user)")))
    accept_risks(state, ["F1"], "Requires login")
    tracker = SimpleNamespace(snapshot_text=lambda t: lambda p: old if t == "t1" else current)
    assert decision_moves(state, tracker, "t2") == {"F1": 2 if prefix == "# note" else None}


def test_security_recurrence_keeps_newly_verified_proof():
    from polyglot_ai.core.review.quotes import review_context

    state = _state(max_rounds=5)
    apply_review(state, _reply(issue()), {"a.py"})
    state.round = 2
    reply = _reply(verdict="approve")
    reply.previous = [dict(id="F1", status="fixed")]
    apply_review(state, reply, {"a.py"})
    state.round = 3
    tracker = SimpleNamespace(snapshot_text=lambda t: lambda p: READ)
    context = review_context(state, tracker, "t3")
    assert apply_security(state, [], _reply(issue()), **context) == "ask"
    (item,) = state.blocking()
    assert item.verified and item.evidence == LINE and item.closed is None


def test_unrelated_build_claim_is_not_promoted_to_verified():
    from polyglot_ai.core.review.security_batches import snapshot_validator, verify_review

    tracker = SimpleNamespace(snapshot_text=lambda t: lambda p: READ)
    reply = _reply(issue(), issue(title="Different issue", category="bug"))
    verify_review(reply, snapshot_validator(tracker, "t1"), {})
    assert reply.findings[0]["side"] == "after"
    assert "side" not in reply.findings[1]


@pytest.mark.parametrize("workflow", ["audit", "build", "security"])
@pytest.mark.parametrize(
    ("prefix", "covered"),
    [
        ("if not logged_in():\n    raise PermissionError\n", False),
        ("require_login()\n", False),
        ("# login checked elsewhere\n", True),
    ],
)
def test_module_guard_before_function(workflow, prefix, covered):
    from polyglot_ai.core.review.quotes import review_context

    state = _state(require_checks=False)
    original = issue(2 + prefix.count("\n"))
    if workflow == "audit":
        state.audit = True
        state.audit_tree = state.last_tree
        apply_review(state, _reply(original), set())
        choose_findings(state, [])
    else:
        apply_security(state, [], _reply(original))
        accept_risks(state, ["F1"], "Module checks login")
    state = LoopState.from_json(state.to_json())
    state.round = 2
    tracker = SimpleNamespace(
        snapshot_text=lambda t: lambda p: prefix + READ if t == "t1" else READ
    )
    context = review_context(state, tracker, "t2")
    if workflow == "security":
        apply_security(state, [], _reply(issue()), **context)
    else:
        apply_review(state, _reply(issue()), {"a.py"}, **context)
    assert bool(state.blocking()) != covered


@pytest.mark.parametrize("category", ["security", "bug"])
@pytest.mark.parametrize("mode", ["new", "explicit", "both", "changed", "missing"])
def test_confirmed_recurrence_uses_same_stop_rule(category, mode):
    from polyglot_ai.core.review.quotes import review_context

    state = _state(max_rounds=5)
    row = issue(category=category)
    apply_review(state, _reply(row), {"a.py"})
    state.round = 2
    fixed = _reply(verdict="approve")
    fixed.previous = [dict(id="F1", status="fixed")]
    apply_review(state, fixed, {"a.py"})
    state = LoopState.from_json(state.to_json())
    state.round = 3
    current = {"changed": READ.replace("allow", "deny"), "missing": None}.get(mode, READ)
    tracker = SimpleNamespace(snapshot_text=lambda t: lambda p: current)
    reply = _reply(row) if mode in ("new", "both") else _reply()
    if mode != "new":
        reply.previous = [dict(id="F1", status="open")]
    apply_review(state, reply, {"a.py"}, **review_context(state, tracker, "t3"))
    state = LoopState.from_json(state.to_json())
    (item,) = state.blocking()
    if mode != "new":
        assert item.id == "F1"
    if mode in ("changed", "missing"):
        assert not state.reopened and not item.verified
        assert decide_after_review(state) == ("fix", "findings")
    else:
        assert state.reopened and item.verified
        stop = Stop.SECURITY if category == "security" else Stop.CIRCLES
        assert decide_after_review(state) == ("done", stop)


@pytest.mark.parametrize("audit", [False, True])
@pytest.mark.parametrize("hint", [2, 9])
def test_rejected_quote_order_and_location(audit, hint):
    from itertools import permutations

    from polyglot_ai.core.review.security_batches import snapshot_validator, verify_review

    tracker = SimpleNamespace(snapshot_text=lambda t: lambda p: READ)
    verify = snapshot_validator(tracker, "t1")
    rows = [
        issue(),
        issue(hint, evidence="incorrect_quote()", severity="low"),
        issue(category="bug", evidence="allow(user)"),
    ]
    for order in permutations(rows):
        state = _state()
        state.audit = audit
        reply = _reply(*(dict(row) for row in order))
        verify_review(reply, verify, state.ledger, audit=audit)
        apply_review(state, reply, {"a.py"})
        state = LoopState.from_json(state.to_json())
        (item,) = state.blocking()
        assert item.verified and item.evidence == LINE and item.line == 2
        assert item.category == "security" and item.severity == "high"
        if hint == 2:
            assert len(state.ledger) == 1
        else:
            (other,) = [f for f in state.ledger.values() if f.id != item.id]
            assert other.reported_line == hint and not other.verified and not other.evidence


@pytest.mark.parametrize("quote", [None, LINE, "allow(user)"])
def test_unverified_reopen_needs_an_exact_repeat(quote):
    state = _state(max_rounds=5)
    row = issue(category="bug", side="", end_line=None)
    apply_review(state, _reply(row), {"a.py"})
    state.round = 2
    fixed = _reply(verdict="approve")
    fixed.previous = [dict(id="F1", status="fixed")]
    apply_review(state, fixed, {"a.py"})
    state.round = 3
    reply = _reply(dict(row, evidence=quote)) if quote else _reply()
    reply.previous = [dict(id="F1", status="open")]
    apply_review(state, reply, {"a.py"})
    assert state.reopened == (quote == LINE)


@pytest.mark.parametrize("other_line", [2, 81])
def test_rejected_audit_hint_preserves_priority_at_unrelated_sites(other_line):
    from polyglot_ai.core.review.security_batches import snapshot_validator, verify_review

    text = "retries = 0" + "\n" * (other_line - 1) + "unrelated = 1\n"
    tracker = SimpleNamespace(snapshot_text=lambda t: lambda p: text)
    reply = _reply(
        issue(other_line, category="bug", evidence="unrelated = 1", severity="low"),
        issue(1, evidence="missing()", severity="critical"),
    )
    state = _state()
    state.audit = True
    verify_review(reply, snapshot_validator(tracker, "t1"), state.ledger, audit=True)
    apply_review(state, reply, {"a.py"})
    first, second = state.ledger.values()
    assert (first.severity, first.reported_line, first.evidence) == ("critical", 1, "")
    assert (second.severity, second.line, second.verified) == ("low", other_line, True)


@pytest.mark.parametrize("workflow", ["build", "audit", "security"])
@pytest.mark.parametrize("change", ["guard", "comment", "unrelated"])
def test_consent_covers_every_declaration_in_multiline_quote(workflow, change):
    from polyglot_ai.core.review.quotes import review_context
    from polyglot_ai.core.review.security_batches import snapshot_validator, verify_review

    header = "# Read endpoint\ndef read(user):"
    old = header + "\n    require_login(user)\n    return allow(user)\n"
    new = {
        "guard": old.replace("    require_login(user)\n", ""),
        "comment": old.replace("    require", "    # Verify user\n    require"),
        "unrelated": old + "\n" + DELETE,
    }[change]
    tracker = SimpleNamespace(snapshot_text=lambda t: lambda p: old if t == "t1" else new)
    state = _state(require_checks=False)
    first = _reply(issue(1, evidence=header))
    verify_review(first, snapshot_validator(tracker, "t1"), state.ledger)
    if workflow == "audit":
        state.audit = True
        state.audit_tree = state.last_tree
        apply_review(state, first, set())
        choose_findings(state, [])
    else:
        apply_security(state, [], first)
        accept_risks(state, ["F1"], "Login enforced")
    state = LoopState.from_json(state.to_json())
    state.round = 2
    reply = _reply(issue(1, evidence=header))
    verify_review(reply, snapshot_validator(tracker, "t2"), state.ledger)
    context = review_context(state, tracker, "t2")
    if workflow == "security":
        apply_security(state, [], reply, **context)
    else:
        apply_review(state, reply, {"a.py"}, **context)
    assert bool(state.blocking()) == (change == "guard")


@pytest.mark.parametrize("category", ["security", "bug"])
@pytest.mark.parametrize("mode", ["new", "explicit", "stale"])
@pytest.mark.parametrize("reverse", [True, False])
def test_narrow_display_quote_preserves_confirmed_recurrence(category, mode, reverse):
    from polyglot_ai.core.review.quotes import review_context

    text = "first_action()\nsecond_action()"
    exact = issue(1, evidence=text, end_line=2, category=category)
    narrow = issue(1, evidence="first_action()", category=category)
    state = _state(max_rounds=5)
    apply_review(state, _reply(exact), {"a.py"})
    state.round = 2
    fixed = _reply(verdict="approve")
    fixed.previous = [dict(id="F1", status="fixed")]
    apply_review(state, fixed, {"a.py"})
    state = LoopState.from_json(state.to_json())
    state.round = 3
    current = text if mode != "stale" else "first_action()\nchanged()"
    tracker = SimpleNamespace(snapshot_text=lambda t: lambda p: current)
    rows = [exact, narrow] if mode != "stale" else [narrow]
    reply = _reply(*reversed(rows)) if reverse else _reply(*rows)
    if mode != "new":
        reply.previous = [dict(id="F1", status="open")]
    apply_review(state, reply, {"a.py"}, **review_context(state, tracker, "t3"))
    state = LoopState.from_json(state.to_json())
    (item,) = state.blocking()
    assert item.evidence == "first_action()" and item.verified
    assert state.reopened == (mode != "stale")
    stop = Stop.SECURITY if category == "security" else Stop.CIRCLES
    expected = ("fix", "findings") if mode == "stale" else ("done", stop)
    assert decide_after_review(state) == expected


@pytest.mark.parametrize("premerged", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_distinct_overlapping_audit_findings_keep_priority(premerged, reverse):
    from polyglot_ai.core.review.loop import reconcile_candidates
    from polyglot_ai.core.review.security_batches import snapshot_validator, verify_review

    text = "first_action()\nsecond_action()\nthird_action()"
    tracker = SimpleNamespace(snapshot_text=lambda t: lambda p: text)
    verify = snapshot_validator(tracker, "t1")
    rows = [
        issue(1, evidence="first_action()\nsecond_action()", severity="low"),
        issue(2, evidence="second_action()\nthird_action()", severity="critical"),
    ]
    state = _state()
    state.audit = True
    reply = _reply(*reversed(rows)) if reverse else _reply(*rows)
    verify_review(reply, verify, state.ledger, audit=True)
    if premerged:
        reply.findings = reconcile_candidates(reply.findings, set())
        verify_review(reply, verify, state.ledger, audit=True)
    apply_review(state, reply, set(), reconciled=premerged)
    state = LoopState.from_json(state.to_json())
    assert [(f.id, f.line, f.severity) for f in state.ledger.values()] == [
        ("F1", 2, "critical"),
        ("F2", 1, "low"),
    ]
    choose_findings(state, ["F1"])
    (chosen,) = state.blocking()
    assert chosen.severity == "critical"


@pytest.mark.parametrize("workflow", ["audit", "build", "security"])
@pytest.mark.parametrize(
    ("path", "header", "guard"),
    [
        (
            "TaskController.php",
            "public function show(Task $task) {",
            '$this->authorize("view", $task);',
        ),
        ("tasks.ts", "function show(task: Task) {", "requireAccess(task);"),
        ("tasks.rb", "def show(task)", "authorize(task)"),
    ],
)
@pytest.mark.parametrize("change", ["guard", "unchanged", "blank_before", "blank_after"])
def test_consent_without_structural_parser(workflow, path, header, guard, change):
    from polyglot_ai.core.review.quotes import review_context
    from polyglot_ai.core.review.security_batches import snapshot_validator, verify_review

    footer = "end" if path.endswith(".rb") else "}"
    old = f"{header}\n    {guard}\n{footer}\n"
    new = {
        "guard": old.replace(f"    {guard}\n", ""),
        "unchanged": old,
        "blank_before": "\n" + old,
        "blank_after": old + "\n",
    }[change]
    state = _state(require_checks=False)
    tracker = SimpleNamespace(
        snapshot_text=lambda t: lambda p: old if t == "t1" else new,
        snapshot_text_versions=lambda t: {path: old if t == "t1" else new},
    )
    first = _reply(issue(1, file=path, evidence=header))
    verify_review(first, snapshot_validator(tracker, "t1"), state.ledger)
    if workflow == "audit":
        state.audit = True
        state.audit_tree = state.last_tree
        apply_review(state, first, set())
        choose_findings(state, [])
    else:
        apply_security(state, [], first)
        accept_risks(state, ["F1"], "Authorization is checked in the method")
    state = LoopState.from_json(state.to_json())
    state.round = 2
    reply = _reply(issue(1, file=path, evidence=header))
    verify_review(reply, snapshot_validator(tracker, "t2"), state.ledger)
    context = review_context(state, tracker, "t2")
    if workflow == "security":
        apply_security(state, [], reply, **context)
    else:
        apply_review(state, reply, {path}, **context)
    assert bool(state.blocking()) == (change != "unchanged")


@pytest.mark.parametrize("category", ["security", "bug"])
@pytest.mark.parametrize("mode", ["exact", "explicit", "partial", "low", "outside"])
def test_recurrence_with_narrower_finding_already_open(category, mode):
    from polyglot_ai.core.review.quotes import review_context

    state = _state(max_rounds=5)
    wide = "allow_all()\nreturn allow(user)"
    snapshots = {"t1": wide + "\nother_issue()", "t2": "fixed()\n" + LINE, "t3": wide}
    tracker = SimpleNamespace(snapshot_text=lambda t: lambda p: snapshots[t])
    original = issue(1, evidence=wide, end_line=2, category=category)
    other = issue(3, title="Another issue", evidence="other_issue()")
    apply_review(state, _reply(original, other), {"a.py"})
    state.round = 2
    narrow = issue(category=category)
    reply = _reply(narrow)
    reply.previous = [dict(id=key, status="fixed") for key in ("F1", "F2")]
    apply_review(state, reply, {"a.py"}, **review_context(state, tracker, "t2"))
    assert not state.reopened
    state = LoopState.from_json(state.to_json())
    state.round = 3
    incoming = narrow if mode == "partial" else dict(original)
    if mode == "low":
        incoming["severity"] = "low"
    reply = _reply(incoming)
    if mode == "explicit":
        reply.previous = [dict(id="F1", status="open")]
    changed = set() if mode == "outside" else {"a.py"}
    apply_review(state, reply, changed, **review_context(state, tracker, "t3"))
    state = LoopState.from_json(state.to_json())
    if mode in ("exact", "explicit"):
        assert state.reopened
        stop = Stop.SECURITY if category == "security" else Stop.CIRCLES
        assert decide_after_review(state) == ("done", stop)
    else:
        assert not state.reopened
        assert decide_after_review(state) == ("fix", "findings")


@pytest.mark.parametrize("workflow", ["audit", "build", "security"])
@pytest.mark.parametrize("change", ["remove_blank", "add_blank", "unrelated_file"])
async def test_shell_continuation_consent(tmp_path, workflow, change):
    from polyglot_ai.core.review.loop_changes import ChangeTracker
    from polyglot_ai.core.review.quotes import review_context
    from polyglot_ai.core.review.security_batches import snapshot_validator, verify_review

    root = tmp_path / "project"
    root.mkdir()
    tracker = await ChangeTracker.open(root, tmp_path / ("b" * 32))
    path = root / "run.sh"
    header = "run_job() {"
    # Removing the blank line makes require_login an argument to echo.
    guarded = header + "\n  echo start \\\n\n  require_login\n  echo done\n}\n"
    joined = guarded.replace("\n\n", "\n")
    path.write_text(joined if change == "add_blank" else guarded)
    state = _state(require_checks=False)
    state.last_tree = await tracker.snapshot()
    first = _reply(issue(1, file=path.name, evidence=header))
    verify_review(first, snapshot_validator(tracker, state.last_tree), state.ledger)
    if workflow == "audit":
        state.audit = True
        state.audit_tree = state.last_tree
        apply_review(state, first, set())
        choose_findings(state, [])
    else:
        apply_security(state, [], first)
        accept_risks(state, ["F1"], "Reviewed script")
    state = LoopState.from_json(state.to_json())
    state.round = 2
    if change == "unrelated_file":
        (root / "notes.txt").write_text("Other changes")
    else:
        path.write_text(joined if change == "remove_blank" else guarded)
    current = await tracker.snapshot()
    reply = _reply(issue(1, file=path.name, evidence=header))
    verify_review(reply, snapshot_validator(tracker, current), state.ledger)
    context = review_context(state, tracker, current)
    if workflow == "security":
        apply_security(state, [], reply, **context)
    else:
        apply_review(state, reply, {path.name}, **context)
    assert bool(state.blocking()) == (change != "unrelated_file")


@pytest.mark.parametrize("category", ["security", "bug"])
@pytest.mark.parametrize("parked", [True, False])
@pytest.mark.parametrize("severity", ["low", "high"])
def test_recurrence_independent_of_duplicate_priority(category, parked, severity):
    from polyglot_ai.core.review.quotes import review_context

    state = _state(max_rounds=5)
    wide = "allow_all()\n" + LINE
    tracker = SimpleNamespace(snapshot_text=lambda t: lambda p: wide if p == "a.py" else READ)
    original = issue(1, evidence=wide, end_line=2, category=category)
    other = issue(file="b.py", title="Other issue")
    apply_review(state, _reply(original, other), {"a.py", "b.py"})
    state.round = 2
    reply = _reply(issue(category=category), issue(file="b.py", title="New issue"))
    reply.previous = [dict(id=k, status="fixed") for k in ("F1", "F2")]
    changed = {"b.py"} if parked else {"a.py", "b.py"}
    apply_review(state, reply, changed, **review_context(state, tracker, "t2"))
    assert state.ledger["F3"].status == ("parked" if parked else "open")
    assert decide_after_review(state) == ("fix", "findings")
    state = LoopState.from_json(state.to_json())
    state.round = 3
    reply = _reply(dict(original, severity=severity))
    reply.previous = [dict(id="F4", status="fixed")]
    apply_review(state, reply, {"a.py", "b.py"}, **review_context(state, tracker, "t3"))
    state = LoopState.from_json(state.to_json())
    (item,) = state.blocking()
    assert (item.id, item.severity, item.evidence) == ("F3", "high", LINE)
    assert state.reopened == (severity == "high")
    stop = Stop.SECURITY if category == "security" else Stop.CIRCLES
    expected = ("done", stop) if severity == "high" else ("fix", "findings")
    assert decide_after_review(state) == expected


def test_security_wording_variations_require_the_same_verified_span():
    from polyglot_ai.core.review.loop import reconcile_candidates

    row = dict(
        category="security",
        severity="medium",
        file="docker-compose.yml",
        line=32,
        end_line=35,
        side="after",
        evidence="DATABASE_USER: postgres",
        title="The application connects to PostgreSQL as the bootstrap superuser",
    )
    other = dict(
        row, severity="high", title="Application connects using the PostgreSQL bootstrap superuser"
    )
    for pair in ([row, other], [other, row]):
        merged = reconcile_candidates(pair, set())
        assert len(merged) == 1 and merged[0]["severity"] == "high"
    for change in (
        dict(line=33),
        dict(side="before"),
        dict(evidence=""),
        dict(end_line=36),
        dict(evidence="DATABASE_USER: worker"),
        dict(title="Application never connects using the PostgreSQL bootstrap superuser"),
    ):
        assert len(reconcile_candidates([row, dict(other, **change)], set())) == 2


def test_unverified_audit_duplicate_stays_parked_and_requires_revalidation():
    from polyglot_ai.core.review.loop import Finding, ledger_text, report

    state = _state(security="always")
    state.ledger["F6"] = Finding(
        "F6",
        "medium",
        "docker-compose.yml",
        32,
        "The application connects to PostgreSQL as the bootstrap superuser",
        category="security",
        status="fixed",
        side="after",
        end_line=35,
        evidence="DATABASE_USER: postgres",
    )
    state.ledger["F7"] = Finding(
        "F7",
        "medium",
        "docker-compose.yml",
        None,
        "The Laravel application connects using the PostgreSQL bootstrap superuser",
        category="security",
        status="parked",
        reported_line=9,
        parked_because="no evidence given",
    )
    from polyglot_ai.core.review.loop_security import request

    state = LoopState.from_json(state.to_json())
    for text in (
        ledger_text(state, for_reviewer=True),
        report(state, {}),
        request(state, "diff", "files", []),
    ):
        assert "Verified quote at docker-compose.yml:32-35" in text
        assert "Unverified report at docker-compose.yml:9" in text
        assert "Possible duplicate of F6 (fixed)" in text
    assert state.ledger["F7"].status == "parked" and not state.ledger["F7"].verified
    state.ledger["F6"].file = "other.yml"
    assert "Possible duplicate" not in ledger_text(state, for_reviewer=True)


@pytest.mark.parametrize("role", ["as", "using", "from"])
def test_distinct_security_roles_at_one_location_remain_separate(role):
    from polyglot_ai.core.review.loop import reconcile_candidates
    from polyglot_ai.core.review.pr.followup import _said_before
    from polyglot_ai.core.review.pr.review import merge
    from polyglot_ai.core.review.pr.models import PrFinding, Quote

    row = dict(
        category="security",
        severity="high",
        file="service.py",
        line=11,
        side="after",
        evidence="deliver(user, admin)",
        title="Service sends credentials to admin",
    )
    other = dict(row, title=f"Service sends credentials {role} admin")
    for a, b in [(row, other), (other, row)]:
        assert len(reconcile_candidates([a, b], set())) == 2
        for source in ("review", "security"):
            first = PrFinding("", **a, source="security", quote=Quote.FOUND)
            second = PrFinding("", **b, source=source, quote=Quote.FOUND)
            assert not _said_before(first, second)
            assert len(merge([[first], [second]])) == 2


@pytest.mark.parametrize("workflow", ["build", "audit", "security"])
@pytest.mark.parametrize("status", ["fixed", "withdrawn"])
def test_reversing_actor_and_recipient_is_a_new_security_finding(workflow, status):
    from polyglot_ai.core.review.loop import Finding
    from polyglot_ai.core.review.quotes import matches_finding, same_source, consent_matches

    state = _state(security="always", max_rounds=4)
    state.round = 2
    state.audit = workflow == "audit"
    row = _hole(
        category="security",
        title="Admin sends credentials to user",
        line=11,
        end_line=11,
        side="after",
        evidence="send_credentials(user, admin)",
    )
    first = Finding("F1", status=status, **row)
    state.ledger["F1"] = first
    changed = dict(row, title="User sends credentials to admin")
    second = Finding("F2", **changed)
    assert first.fingerprint == second.fingerprint
    for rule in (matches_finding, same_source, consent_matches):
        assert not rule(first, second)
        assert rule(first, Finding("F2", **row))
    if workflow == "security":
        assert apply_security(state, [], _reply(changed)) == "fix"
    else:
        apply_review(state, _reply(changed), {"a.py"})
        assert not state.reopened
    assert state.ledger["F1"].status == status
    assert state.ledger["F2"].title == second.title
