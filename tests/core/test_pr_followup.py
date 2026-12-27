"""Reviewing a pull request again.

Pinned here: "fixed" needs proof in what changed, and the second model's
agreement; what can't be shown stays in the report; files that are the
same aren't read again, unless the last review didn't cover them; and
nothing new is swallowed as something already said.
"""

from __future__ import annotations

import ast
import hmac
import json
import shutil
from dataclasses import replace
from itertools import permutations
from unittest.mock import patch

import pytest

from polyglot_ai.core.review.pr import report
from polyglot_ai.core.review.pr.followup import FollowUp, stamp
from polyglot_ai.core.review.pr.models import PrFinding, PrReview, State
from polyglot_ai.core.review.pr.review import merge
from tests.core.test_pr_review import _model, _work, fetch, git, origin  # noqa: F401

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

BUG = "    order.paid = True  # before the charge"
A = f"def pay(order):\n{BUG}\n    charge(order)\n"
FIXED = "def pay(order):\n    charge(order)\n    order.paid = charged(order)\n"
B = "def refund(order):\n    return order.total\n"


def _finding(**options) -> PrFinding:
    values = dict(
        id="F1",
        severity="high",
        file="a.py",
        line=2,
        title="Paid before the charge",
        evidence=BUG.strip(),
        quote="found",
        verdict="confirmed",
        ticked=True,
    )
    return PrFinding(**{**values, **options})


@pytest.fixture
def pulls(origin, fetch):  # noqa: F811
    """The pull request as it was reviewed, and then as its author left it."""

    def make(after: dict, *findings, depth="standard", now="standard", **earlier):
        origin.branch()
        origin.write("a.py", A)
        origin.write("b.py", B)
        origin.commit()
        old = fetch(origin)
        coverage = dict.fromkeys(("opened", "earlier", "partly", "unseen", "hidden", "skipped"), [])
        coverage |= earlier.pop("coverage", {"sent": ["a.py", "b.py"]})
        then = PrReview(
            "r1",
            origin.pull(),
            "p:m",
            "q:n",
            depth,
            State.READY.value,
            findings=list(findings) or [_finding()],
            versions=old.versions,
            proof_lines=old.proof_lines,
            coverage=coverage,
            **{"manifest": ["a.py", "b.py"], **earlier},
        )
        for name, text in after.items():
            if text is None:
                (origin.root / name).unlink()
            else:
                origin.write(name, text)
        if after:
            origin.commit()
        copy = fetch(origin)
        work = _work(copy, origin.pull(), now)
        return FollowUp(PrReview.from_json(then.to_json()), copy, work.review), work

    return make


def _answer(verdict, evidence="", file="a.py", **more):
    item = {"id": "F1", "verdict": verdict, "reason": "Because.", "file": file}
    return json.dumps({"checks": [{**item, "evidence": evidence, **more}]})


@pytest.mark.asyncio
async def test_a_proven_fix_leaves_the_findings(pulls):
    last, work = pulls({"a.py": FIXED})
    said = _answer("fixed", "order.paid = charged(order)")
    await last.settle(work, _model(said), _model(said))
    assert not last.findings and [f.id for f in last.fixed] == ["F1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "after, evidence, file, second",
    [
        # Only a word for it: the code it was about is still there.
        ({"a.py": A + "# fixed\n"}, "", "a.py", "fixed"),
        ({"a.py": A + "# fixed\n"}, "raise NotPaid()", "a.py", "fixed"),
        # The quote is from code that was there at the time.
        ({"a.py": A + "# fixed\n"}, "return order.total", "b.py", "fixed"),
        # The code only moved to another file.
        ({"a.py": None, "c.py": A}, "", "a.py", "fixed"),
        # Nothing has changed at all.
        ({}, "charge(order)", "a.py", "fixed"),
        # The second model isn't convinced.
        ({"a.py": FIXED}, "order.paid = charged(order)", "a.py", "open"),
        ({"a.py": FIXED}, "order.paid = charged(order)", "a.py", "uncertain"),
    ],
)
async def test_an_unproven_fix_stays_as_cant_tell(pulls, after, evidence, file, second):
    last, work = pulls(after)
    await last.settle(work, _model(_answer("fixed", evidence, file)), _model(_answer(second)))
    assert not last.fixed
    (finding,) = last.findings
    assert finding.follow == "unclear" and finding.follow_note and not finding.verdict
    work.review.findings, work.review.state = last.findings, State.READY.value
    work.review.tick_defaults()
    assert work.review.suggestion()[0] == "Comment" and not finding.ticked


@pytest.mark.asyncio
@pytest.mark.parametrize("depth, severity", [("quick", "high"), ("standard", "low")])
async def test_an_old_line_isnt_proof_on_one_models_word(pulls, depth, severity):
    """The quote is real and its file changed, but the line was there all along."""
    last, work = pulls(
        {"a.py": A + "# tidy\n"}, _finding(severity=severity), depth=depth, now=depth
    )
    second = None if depth == "quick" else _model(_answer("open"))
    await last.settle(work, _model(_answer("fixed", "charge(order)")), second)
    assert not last.fixed and last.findings[0].follow == "unclear"


@pytest.mark.asyncio
async def test_a_rename_is_followed_not_taken_as_fixed(pulls):
    last, work = pulls({"a.py": None, "pay.py": A})
    await last.settle(work, _model(_answer("fixed")), _model(_answer("fixed")))
    assert not last.fixed
    last, work = FollowUp(last.earlier, last.snapshot, work.review), work
    await last.settle(work, _model(_answer("open", BUG.strip(), "pay.py")), None)
    assert [(f.follow, f.file) for f in last.findings] == [("open", "pay.py")]


@pytest.mark.asyncio
async def test_removed_code_counts_as_fixed_without_a_quote(pulls):
    last, work = pulls({"a.py": "def pay(order):\n    pass\n"})
    await last.settle(work, _model(_answer("fixed")), _model(_answer("fixed")))
    assert last.fixed and not last.findings


@pytest.mark.asyncio
async def test_no_answer_about_a_finding_doesnt_lose_it(pulls):
    last, work = pulls({"a.py": FIXED})
    await last.settle(work, _model('{"checks": []}'), _model())
    assert [f.follow for f in last.findings] == ["unclear"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ticked", [True, False])
async def test_a_finding_still_open_follows_its_line_and_your_choice(pulls, ticked):
    edited = "Look at `a.py:2` please."
    last, work = pulls(
        {"a.py": "import x\nimport y\n\n" + A}, _finding(ticked=ticked, edited=edited)
    )
    await last.settle(work, _model(_answer("open", BUG.strip())), _model())
    (finding,) = last.findings
    assert (finding.follow, finding.line, finding.quote) == ("open", 5, "found")
    assert finding.edited == "Look at `a.py:5` please."
    assert not finding.verdict  # its file changed: the second model looks again
    finding.verdict = "confirmed"
    work.review.findings = last.findings
    work.review.tick_defaults()
    assert finding.ticked == ticked


@pytest.mark.asyncio
async def test_open_with_other_code_takes_the_new_quote(pulls):
    last, work = pulls({"a.py": A.replace(BUG, "    order.settled = True")})
    await last.settle(work, _model(_answer("open", "order.settled = True")), _model())
    (finding,) = last.findings
    assert finding.follow == "open" and finding.evidence == "order.settled = True"


@pytest.mark.asyncio
async def test_a_rejection_is_kept_while_nothing_changed(pulls):
    last, work = pulls({}, _finding(verdict="rejected", ticked=False))
    await last.settle(work, _model(), _model())  # neither is asked
    assert [(f.follow, f.verdict) for f in last.findings] == [("kept", "rejected")]
    assert last.findings[0].disputed


@pytest.mark.asyncio
async def test_a_rejection_ends_when_another_file_changes(pulls):
    """What refuted it, such as a permission check, may be what was removed."""
    last, work = pulls({"b.py": B + "x = 1\n"}, _finding(verdict="rejected", ticked=False))
    await last.settle(work, _model(_answer("open", BUG.strip())), _model())
    assert [(f.follow, f.verdict) for f in last.findings] == [("open", "")]
    assert not last.findings[0].disputed


# ── What is read again ──────────────────────────────────────────────


def _reply(*findings):
    verdict = "changes_requested" if findings else "approve"
    return json.dumps({"verdict": verdict, "summary": "S.", "findings": list(findings)})


@pytest.mark.asyncio
async def test_only_what_changed_is_sent_again(pulls):
    last, work = pulls({"b.py": B + "extra = 1\n"})
    assert last.unchanged == {"a.py"}
    work.unchanged, work.known = last.unchanged, last.findings
    model = _model(_reply())
    await work.read(model)
    sent = model.provider.requests[0]["messages"][0]["content"]
    assert "+extra = 1" in sent and "+    charge(order)" not in sent
    assert "a.py:2: Paid before the charge" in sent
    assert work.review.coverage["sent"] == ["b.py"]
    assert work.review.coverage["earlier"] == ["a.py"] and not work.review.coverage["unseen"]
    assert "1 unchanged since the last review" in report.coverage(work.review)
    # The next review counts those as read as well.
    work.review.versions, work.review.state = work.snapshot.versions, State.READY.value
    assert not FollowUp(work.review, work.snapshot, work.review).unchanged  # nothing is new
    earlier = PrReview.from_json(work.review.to_json())
    earlier.pr.head, earlier.versions["b.py"] = "c" * 40, "other"
    assert FollowUp(earlier, work.snapshot, work.review).unchanged == {"a.py"}


@pytest.mark.parametrize(
    "options",
    [
        {"coverage": {"sent": ["b.py"], "partly": ["a.py"]}},
        {"coverage": {"sent": ["b.py"], "unseen": ["a.py"]}},
        {"depth": "quick"},
        {"now": "deep"},
        {"manifest": []},  # reviewed by 0.18.56 or earlier
    ],
)
def test_what_the_last_review_didnt_cover_is_read_now(pulls, options):
    last, _work = pulls({"b.py": B + "extra = 1\n"}, **options)
    assert not last.unchanged and [f.id for f in last.findings] == ["F1"]


def test_the_same_pull_request_again_is_read_in_full(pulls):
    last, _work = pulls({})
    assert not last.unchanged and not last.changed


def test_a_moved_target_only_matters_for_the_files_it_changes(pulls, origin, fetch):  # noqa: F811
    last, _work = pulls({"b.py": B + "extra = 1\n"})
    git(origin.root, "checkout", "-q", "main")
    origin.write("other.py", "x = 1\n")
    origin.commit()
    git(origin.root, "checkout", "-q", "feature")
    git(origin.root, "merge", "-q", "--no-edit", "main")
    copy = fetch(origin)
    assert copy.versions == last.snapshot.versions


@pytest.mark.asyncio
async def test_a_security_review_that_failed_is_done_for_everything(pulls):
    last, work = pulls({"b.py": B + "extra = 1\n"}, now="deep", depth="deep")
    work.unchanged, work.secure_all = last.unchanged, True
    model = _model(_reply())
    await work.secure(model)
    assert "+    charge(order)" in model.provider.requests[0]["messages"][0]["content"]


# ── What is new ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "new, swallowed",
    [
        (dict(title="Paid before the charge", line=3), True),
        (dict(title="Order is paid before the charge"), True),
        (dict(title="No permission check on this route"), False),  # the same line, another problem
        (dict(title="Paid before the charge", line=90, evidence="something_else()"), False),
        (dict(file="b.py"), False),
    ],
)
def test_only_the_same_problem_is_taken_as_said_before(pulls, new, swallowed):
    last, _work = pulls({"b.py": B + "extra = 1\n"})
    fresh = last.absorb([_finding(**new)])
    assert bool(fresh) != swallowed and len(last.findings) == 1


def test_a_rejected_finding_found_again_is_looked_at_again(pulls):
    old = _finding(severity="low", verdict="rejected", ticked=False)
    last, _work = pulls({"b.py": B + "extra = 1\n"}, old)
    assert not last.absorb([_finding(severity="critical", verdict="", ticked=False)])
    (finding,) = last.findings
    assert (finding.follow, finding.verdict, finding.severity) == ("open", "", "critical")


@pytest.mark.asyncio
async def test_a_fix_the_reviewer_finds_broken_is_open_again(pulls):
    last, work = pulls({"a.py": FIXED})
    said = _answer("fixed", "order.paid = charged(order)")
    await last.settle(work, _model(said), _model(said))
    (again,) = last.absorb([_finding(evidence="charge(order)", verdict="", ticked=False)])
    assert again.follow == "open" and not last.fixed


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", ["quick", "standard"])
async def test_a_quote_of_the_bug_itself_is_no_proof(pulls, depth):
    last, work = pulls({"a.py": A + "# note\n"}, depth=depth, now=depth)
    said = _answer("fixed", BUG.strip())
    await last.settle(work, _model(said), None if depth == "quick" else _model(said))
    assert not last.fixed and last.findings[0].follow == "unclear"


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", ["standard", "deep"])
@pytest.mark.parametrize(
    "case",
    ["rename", "shift", "excerpt", "base", "wider", "adjacent", "legacy", "no_identity", "indent"],
)
async def test_moved_problem_is_not_fix_evidence(
    origin,  # noqa: F811
    fetch,  # noqa: F811
    depth,
    case,
):
    if case == "base":
        origin.write("a.py", A)
        origin.commit()
    origin.branch()
    origin.write("a.py", A + "# feature\n")
    origin.commit()
    first = _work(fetch(origin), origin.pull(), depth)
    earlier = first.review
    earlier.versions = dict(first.snapshot.versions)
    earlier.file_identities = dict(first.snapshot.file_identities)
    proof = BUG.strip() + ("\n    charge(order)" if case in ("excerpt", "indent") else "")
    earlier.findings = [_finding(evidence=proof, edited="My draft", declined=True, ticked=False)]
    stamp(earlier)
    if case in ("legacy", "no_identity"):
        data = json.loads(earlier.to_json())
        if case == "no_identity":
            data.pop("file_identities")
        data["findings"][0].pop("proof_file_id", None)
        earlier = PrReview.from_json(json.dumps(data))
    (origin.root / "a.py").rename(origin.root / "pay.py")
    if case == "shift":
        origin.write("pay.py", "# moved\n" + A)
    if case == "indent":
        origin.write("pay.py", A.replace("    ", "        "))
    origin.commit()
    citation = {
        "wider": A.strip(),
        "no_identity": A.strip(),
        "legacy": BUG.strip() + "\n    charge(order)",
        "adjacent": "charge(order)",
        "indent": BUG.strip() + "\n        charge(order)",
    }.get(case, BUG.strip())
    said = _answer("fixed", citation, "pay.py")
    for retry in range(2):
        if retry:
            origin.write("notes.txt", "unrelated change\n")
            origin.commit()
        snapshot = fetch(origin)
        work = _work(snapshot, origin.pull(), depth)
        work.review.versions = dict(snapshot.versions)
        work.review.file_identities = dict(snapshot.file_identities)
        last = FollowUp(PrReview.from_json(earlier.to_json()), snapshot, work.review)
        await last.settle(work, _model(said), _model(said))
        assert not last.fixed
        (item,) = last.findings
        assert item.follow == "unclear" and not item.verdict
        assert item.edited == "My draft" and item.declined and not item.ticked
        assert item.proof == proof
        work.review.findings = last.findings
        assert first.snapshot.file_identities["a.py"] not in report.details(work.review, "R", "B")
        stamp(work.review, earlier)
        earlier = work.review

    if case in ("wider", "adjacent"):
        # The old fingerprint must stop blocking once a safeguard is added.
        guard = "validate_payment_before_marking_paid(order)"
        origin.write("pay.py", A.replace(BUG, "    " + guard + "\n" + BUG))
        origin.commit()
        snapshot = fetch(origin)
        work = _work(snapshot, origin.pull(), depth)
        last = FollowUp(PrReview.from_json(earlier.to_json()), snapshot, work.review)
        said = _answer("fixed", guard + "\n" + BUG, "pay.py")
        await last.settle(work, _model(said), _model(said))
        assert len(last.fixed) == 1 and not last.findings


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", ["quick", "standard"])
@pytest.mark.parametrize("indent", ["        ", "\t"])
async def test_reindented_move_cannot_count_as_removal(pulls, depth, indent):
    proof = BUG.strip() + "\n    charge(order)"
    old = _finding(evidence=proof, end_line=3, edited="Original draft")
    last, work = pulls(
        {"a.py": None, "pay.py": A.replace("    ", indent)}, old, depth=depth, now=depth
    )
    said = _answer("fixed")
    await last.settle(work, _model(said), None if depth == "quick" else _model(said))
    assert not last.fixed
    (item,) = last.findings
    assert item.follow == "unclear" and not item.verified
    assert item.file == "a.py" and item.edited == "Original draft"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["wider", "adjacent", "comment", "duplicate", "same_path", "guard"]
)
async def test_fix_needs_changed_code_in_the_citation(
    origin,  # noqa: F811
    fetch,  # noqa: F811
    case,
):
    origin.write("a.py", A)
    origin.commit()
    origin.branch()
    origin.write("a.py", A + "# old note\n")
    origin.commit()
    first = _work(fetch(origin), origin.pull(), "standard")
    earlier = first.review
    earlier.versions = dict(first.snapshot.versions)
    earlier.file_identities = dict(first.snapshot.file_identities)
    evidence = BUG.strip()
    if case == "duplicate":
        evidence += "\n    charge(order)"
    earlier.findings = [_finding(evidence=evidence, end_line=3 if case == "duplicate" else 2)]
    stamp(earlier)
    path = "a.py" if case == "same_path" else "moved.py"
    if path != "a.py":
        (origin.root / "a.py").rename(origin.root / path)
    code = A + "# unrelated change\n"
    citation = A.strip()
    if case == "adjacent":
        citation = "charge(order)"
    elif case == "comment":
        citation = code.strip()
    elif case == "duplicate":
        code += A.replace("def pay", "def retry").replace("    ", "        ")
        citation = BUG.strip() + "\n        charge(order)"
    elif case == "guard":
        citation = "validate_payment_before_marking_paid(order)\n" + BUG
        code = code.replace(BUG, "    " + citation)
    origin.write(path, code)
    origin.commit()
    for attempt in range(2):
        if attempt:
            origin.write("notes.txt", "unrelated change\n")
            origin.commit()
        snap = fetch(origin)
        work = _work(snap, origin.pull(), "standard")
        work.review.versions = dict(snap.versions)
        work.review.file_identities = dict(snap.file_identities)
        last = FollowUp(PrReview.from_json(earlier.to_json()), snap, work.review)
        said = _answer("fixed", citation, path)
        second = _model(_answer("uncertain") if case == "guard" and not attempt else said)
        await last.settle(work, _model(said), second)
        if case == "guard" and attempt:
            assert len(last.fixed) == 1 and not last.findings
        else:
            assert not last.fixed and last.findings[0].follow == "unclear"
            work.review.findings = last.findings
            stamp(work.review, earlier)
            earlier = work.review


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["old", "new", "missing", "key_change", "inline_comment"])
async def test_citation_compares_the_destination_and_keeps_marks_private(pulls, case):
    guard = "validate_payment_before_marking_paid(order)"
    added = "    " + guard + "\n"
    old = "return order.total"
    code = B.replace("    return", added + "    return")
    citation = guard
    if case == "old":
        citation = old
    if case == "inline_comment":
        citation = old + "  # checked"
        code = code.replace(old, citation)
    last, work = pulls({"b.py": code})
    marks = last.earlier.proof_lines[last.earlier.versions["b.py"]]
    assert old not in str(marks)
    if case == "missing":
        last.earlier.proof_lines.clear()
    elif case == "key_change":
        marks[0] = "0" * 24
    said = _answer("fixed", citation, "b.py")
    reviewer = _model(said)
    await last.settle(work, reviewer, _model(said))
    assert bool(last.fixed) == (case == "new")
    if last.findings:
        assert last.findings[0].follow == "unclear"
    work.review.findings = last.findings
    work.review.fixed = last.fixed
    visible = report.details(work.review, "R", "B") + report.copy_text(work.review)
    assert all(
        mark not in visible and mark not in str(reviewer.provider.requests) for mark in marks
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", ["quick", "standard"])
@pytest.mark.parametrize(
    "case", ["oversize", "private", "insert", "inline", "block", "same", "unchanged"]
)
async def test_removal_needs_readable_destinations_and_no_commented_move(
    pulls,
    origin,  # noqa: F811
    fetch,  # noqa: F811
    case,
    depth,
):
    proof = BUG.strip() + "\n    charge(order)"
    finding = _finding(evidence=proof, end_line=3, edited="Saved draft")
    changes = {"a.py": None}
    if case == "unchanged":
        origin.write(".env", "DEBUG=false\n")
    elif case == "oversize":
        changes["moved.py"] = A + "#" + "x" * 2_000_001
    elif case == "private":
        changes[".env"] = A
    elif case in ("inline", "same"):
        changes["a.py" if case == "same" else "moved.py"] = A.replace(
            "before the charge", "new description"
        )
    elif case == "block":
        changes["moved.js"] = (
            "order.paid = True // migrated\n/* provider\n * details */\ncharge(order)\n"
        )
    else:
        changes["moved.py"] = A.replace(
            "charge(order)", "# call the provider\n    charge(order)"
        ).replace("    ", "        ")
    last, work = pulls(changes, finding, depth=depth, now=depth)
    said = _answer("fixed")
    second = None if depth == "quick" else _model(said)
    await last.settle(work, _model(said), second)
    if case == "unchanged":
        assert last.fixed and not last.findings
        return
    assert not last.fixed and last.findings[0].follow == "unclear"
    assert last.findings[0].file == "a.py" and last.findings[0].edited == "Saved draft"
    if case == "oversize":
        assert work.snapshot.skipped
        review = work.review
        review.versions, review.findings = work.snapshot.versions, last.findings
        stamp(review, last.earlier)
        origin.write("notes.txt", "unrelated\n")
        origin.commit()
        snapshot = fetch(origin)
        next_work = _work(snapshot, origin.pull(), depth)
        retry = FollowUp(PrReview.from_json(review.to_json()), snapshot, next_work.review)
        await retry.settle(next_work, _model(said), None if depth == "quick" else _model(said))
        assert not retry.fixed and retry.findings[0].follow == "unclear"


@pytest.mark.asyncio
async def test_skipped_destination_does_not_block_verified_citation(pulls):
    last, work = pulls({"a.py": FIXED, ".env": "DEBUG=false\n"})
    assert work.snapshot.skipped
    said = _answer("fixed", "order.paid = charged(order)")
    await last.settle(work, _model(said), _model(said))
    assert last.fixed and not last.findings


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["charge( order )", "charge (order)", "charge(\torder\t)"])
async def test_spacing_in_a_wider_quote_is_not_a_fix(pulls, edit):
    changed = A.replace("charge(order)", edit)
    last, work = pulls({"a.py": None, "moved.py": changed})
    said = _answer("fixed", changed.strip(), "moved.py")
    await last.settle(work, _model(said), _model(said))
    assert not last.fixed and last.findings[0].follow == "unclear"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["wrap", "join", "comment", "guard", "outside", "oversize", "binary", "empty"]
)
async def test_fix_evidence_needs_context_and_readable_history(
    origin,  # noqa: F811
    fetch,  # noqa: F811
    case,
):
    original = "function pay(order) {\n  order.paid = true;\n  charge(order);\n}\n"
    wrapped = original.replace("charge(order)", "charge(\n    order\n  )")
    problem = "order.paid = true;"
    destination = "moved.js"
    helper = "function validate(order) { return order.valid; }\n"
    if case in ("oversize", "binary", "empty"):
        suffix = {"oversize": "//" + "x" * 2_000_001, "binary": "\0", "empty": ""}[case]
        origin.write(destination, helper + suffix if suffix else "")
        origin.commit()
    origin.branch()
    origin.write("pay.js", wrapped if case == "join" else original)
    origin.commit()
    first = _work(fetch(origin), origin.pull())
    earlier = first.review
    earlier.versions = first.snapshot.versions
    earlier.findings = [_finding(file="pay.js", evidence=problem, edited="Keep draft")]
    stamp(earlier)

    (origin.root / "pay.js").unlink()
    if case in ("wrap", "join"):
        code = wrapped if case == "wrap" else original
        quote = code.strip()
    elif case in ("comment", "guard", "outside"):
        guard = "  validate(order);\n"
        quote = "* explanatory note\n   */\n" + (guard if case == "guard" else "") + "  " + problem
        prefix = guard if case == "outside" else ""
        code = original.replace("  " + problem, prefix + "  /* moved\n   " + quote)
    else:
        code = original + helper
        quote = code.strip()
    origin.write(destination, code)
    origin.commit()
    for retry in range(2):
        if retry:
            origin.write("notes.txt", "unrelated\n")
            origin.commit()
        work = _work(fetch(origin), origin.pull())
        work.review.versions = work.snapshot.versions
        last = FollowUp(PrReview.from_json(earlier.to_json()), work.snapshot, work.review)
        said = _answer("fixed", quote, destination)
        await last.settle(work, _model(said), _model(said))
        if case in ("guard", "empty"):
            assert last.fixed and not last.findings
            return
        assert not last.fixed and last.findings[0].follow == "unclear"
        assert last.findings[0].edited == "Keep draft"
        work.review.findings = last.findings
        stamp(work.review, earlier)
        earlier = work.review


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", ["quick", "standard"])
@pytest.mark.parametrize(
    "case", ["move", "legacy", "removed", "comment_only", "legacy_inner", "legacy_plain"]
)
async def test_saved_proof_keeps_block_comment_context(
    origin,  # noqa: F811
    fetch,  # noqa: F811
    depth,
    case,
):
    origin.branch()
    statement = "order.paid = true;"
    original = "function pay(order) { /* billing\n * old note\n */\n  " + statement + "\n}\n"
    if case in ("legacy_inner", "legacy_plain"):
        note = ("* " if case == "legacy_inner" else "") + "process payment before authorization"
        original = original.replace("* old note", note)
    origin.write("pay.js", original)
    origin.commit()
    work = _work(fetch(origin), origin.pull(), depth)
    earlier = work.review
    earlier.versions = work.snapshot.versions
    proof = "* old note\n */" + ("" if case == "comment_only" else "\n  " + statement)
    if case in ("legacy_inner", "legacy_plain"):
        proof = note
    earlier.findings = [
        _finding(
            file="pay.js",
            evidence=proof,
            edited="Draft",
            end_line=1 + len(proof.splitlines()),
        )
    ]
    stamp(earlier, snapshot=work.snapshot)
    if case.startswith("legacy"):
        data = json.loads(earlier.to_json())
        data["findings"][0].pop("proof_code", None)
        data["findings"][0].pop("proof_context", None)
        earlier = PrReview.from_json(json.dumps(data))
    (origin.root / "pay.js").unlink()
    code = "function pay(order) {\n  " + statement + "\n}\n"
    if case == "removed":
        code = code.replace(statement, "charge(order);")
    origin.write("moved.js", code)
    origin.commit()
    for attempt in range(2):
        if attempt:
            origin.write("notes.txt", "other change\n")
            origin.commit()
        work = _work(fetch(origin), origin.pull(), depth)
        work.review.versions = work.snapshot.versions
        last = FollowUp(PrReview.from_json(earlier.to_json()), work.snapshot, work.review)
        said = _answer("fixed", code.strip() if depth == "standard" else "", "moved.js")
        await last.settle(work, _model(said), _model(said) if depth == "standard" else None)
        if case == "removed":
            assert last.fixed
            return
        assert not last.fixed and last.findings[0].edited == "Draft"
        work.review.findings = last.findings
        stamp(work.review, earlier, snapshot=work.snapshot)
        earlier = work.review


@pytest.mark.asyncio
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("change", ["wrap", "guard"])
async def test_python_explicit_continuation_is_not_a_fix(pulls, newline, change):
    call = "charge" if change == "wrap" else "validate_and_charge"
    code = A.replace("charge(order)", call + " \\" + newline + "        (order)")
    compile(code, "moved.py", "exec")
    last, work = pulls({"a.py": None, "moved.py": code})
    said = _answer("fixed", code.strip(), "moved.py")
    await last.settle(work, _model(said), _model(said))
    assert bool(last.fixed) == (change == "guard")


def test_python_continuation_keeps_token_pairs_and_quoted_backslashes(pulls):
    _, work = pulls({})
    snapshot = work.snapshot
    plain = "result = charge(order)"
    wrapped = "result = charge \\\n    (order)"
    assert snapshot.code_marks(wrapped, path="a.py") == snapshot.code_marks(plain, path="a.py")
    assert snapshot.code_marks(wrapped, path="a.js") != snapshot.code_marks(plain, path="a.js")
    assert snapshot.code_marks(r'return "a\\b"', path="a.py") != snapshot.code_marks(
        r'return "ab"', path="a.py"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", ["quick", "standard"])
@pytest.mark.parametrize(
    "case", ["lf", "crlf", "join", "legacy_join", "bytes", "formatted", "space", "raw"]
)
async def test_python_string_continuation_in_saved_review(
    origin,  # noqa: F811
    fetch,  # noqa: F811
    depth,
    case,
):
    origin.branch()
    prefix = {"bytes": "b", "formatted": "f", "raw": "r"}.get(case, "")
    old = "return charge(order, " + prefix + '"customer-id")'
    newline = "\r\n" if case == "crlf" else "\n"
    new = old.replace("-id", "\\" + newline + (" " if case == "space" else "") + "-id")
    if case in ("join", "legacy_join"):
        old, new = new, old
    header = "def pay(order):\n    "
    changed = case in ("raw", "space")
    assert (ast.dump(ast.parse(header + old)) != ast.dump(ast.parse(header + new))) == changed
    origin.write("a.py", header + old + "\n")
    origin.commit()
    first = _work(fetch(origin), origin.pull(), depth)
    earlier = first.review
    earlier.versions = first.snapshot.versions
    earlier.findings = [_finding(evidence=old, end_line=1 + len(old.splitlines()))]
    stamp(earlier, snapshot=first.snapshot)
    if case == "legacy_join":
        earlier.findings[0].proof_context = False
        earlier.findings[0].proof_code = 'return charge ( order , "customer \\ - id ")'
        earlier.proof_lines.clear()
    (origin.root / "a.py").unlink()
    origin.write("moved.py", header + new + "\n")
    origin.commit()
    work = _work(fetch(origin), origin.pull(), depth)
    last = FollowUp(PrReview.from_json(earlier.to_json()), work.snapshot, work.review)
    said = _answer("fixed", header + new if depth == "standard" else "", "moved.py")
    await last.settle(work, _model(said), None if depth == "quick" else _model(said))
    assert bool(last.fixed) == changed
    if not last.fixed:
        assert last.findings[0].follow == "unclear"


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", ["quick", "standard"])
@pytest.mark.parametrize("case", ["partial", "legacy", "no_context", "removed"])
async def test_saved_partial_literal_preserves_complete_statement_on_retry(
    origin,  # noqa: F811
    fetch,  # noqa: F811
    depth,
    case,
):
    origin.branch()
    old = 'def pay(order):\n    order.paid = True\n    charge(order, "cus\\\ntomer\\\n-id")\n'
    new = 'def pay(order):\n    order.paid = True\n    charge(order, "customer-id")\n'
    assert ast.dump(ast.parse(old)) == ast.dump(ast.parse(new))
    origin.write("a.py", old)
    origin.commit()
    first = _work(fetch(origin), origin.pull(), depth)
    earlier = first.review
    earlier.versions = first.snapshot.versions
    earlier.findings = [
        _finding(
            evidence="\n".join(old.splitlines()[1:4]).strip(),
            end_line=4,
            edited="My draft",
            declined=True,
            ticked=False,
        )
    ]
    stamp(earlier, snapshot=first.snapshot)
    assert earlier.findings[0].proof_code == "order . paid = True"
    if case in ("legacy", "no_context"):
        data = json.loads(earlier.to_json())
        item = data["findings"][0]
        item.pop("proof_context", None)
        if case == "legacy":
            item["proof_code"] = 'order . paid = True charge ( order , "cus tomer'
        else:
            item.pop("proof_code")
        earlier = PrReview.from_json(json.dumps(data))
    (origin.root / "a.py").unlink()
    if case == "removed":
        new = new.replace("    order.paid = True\n", "")
    origin.write("moved.py", new)
    origin.commit()
    for attempt in range(2):
        if attempt:
            origin.write("notes.txt", "unrelated\n")
            origin.commit()
        work = _work(fetch(origin), origin.pull(), depth)
        work.review.versions = work.snapshot.versions
        last = FollowUp(PrReview.from_json(earlier.to_json()), work.snapshot, work.review)
        said = _answer("fixed", new.strip() if depth == "standard" else "", "moved.py")
        await last.settle(work, _model(said), None if depth == "quick" else _model(said))
        if case == "removed":
            assert last.fixed and not last.findings
            return
        assert not last.fixed and last.findings[0].follow == "unclear"
        assert last.findings[0].declined and last.findings[0].edited == "My draft"
        work.review.findings = last.findings
        stamp(work.review, earlier, snapshot=work.snapshot)
        earlier = work.review


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", ["quick", "standard"])
@pytest.mark.parametrize("case", ["missing", "stale", "complete"])
@pytest.mark.parametrize(
    "identifier",
    [
        "tomer-identifier",
        "tomer#identifier",
        "tomer #identifier",
        "tomer#single",
        "tom\\\ner#identifier",
        "to\\\nm\\\ner#single",
        "background:#fff;\\\ncolor:#000",
        "to\\\nm#one\\\ner#single",
    ],
)
async def test_legacy_python_quote_starting_inside_a_string(
    origin,  # noqa: F811
    fetch,  # noqa: F811
    depth,
    case,
    identifier,
):
    origin.branch()
    old = 'def pay(order):\n    charge(order, "cus\\\ntomer-identifier")  # old note\n    order.paid = True\n'
    old = old.replace("tomer-identifier", identifier)
    if identifier.endswith("#single"):
        old = old.replace('"', "'")
    new = old.replace("\\\n", "").replace("old note", "new note")
    assert ast.dump(ast.parse(old)) == ast.dump(ast.parse(new))
    if case == "complete":
        old = new
        new = "def pay(order):\n    return None\n"
    origin.write("a.py", old)
    origin.commit()
    first = _work(fetch(origin), origin.pull(), depth)
    earlier = first.review
    earlier.versions = first.snapshot.versions
    start = 2 if case == "complete" else 3
    quote = "\n".join(old.splitlines()[start - 1 :]).strip()
    earlier.findings = [
        _finding(
            line=start,
            end_line=len(old.splitlines()),
            evidence=quote,
            edited="Keep draft",
            declined=True,
            ticked=False,
        )
    ]
    stamp(earlier, snapshot=first.snapshot)
    data = json.loads(earlier.to_json())
    item = data["findings"][0]
    item.pop("proof_context")
    if case == "stale":
        item["proof_code"] = (
            "tomer order . paid = True"
            if "#" in identifier
            else 'tomer - identifier ")  # old note order . paid = True'
        )
    else:
        item.pop("proof_code")
    earlier = PrReview.from_json(json.dumps(data))
    (origin.root / "a.py").unlink()
    origin.write("moved.py", new)
    origin.commit()
    for attempt in range(2):
        if attempt:
            origin.write("notes.txt", "unrelated\n")
            origin.commit()
        work = _work(fetch(origin), origin.pull(), depth)
        work.review.versions = work.snapshot.versions
        last = FollowUp(PrReview.from_json(earlier.to_json()), work.snapshot, work.review)
        said = _answer(
            "fixed", new.strip() if depth == "standard" and case != "complete" else "", "moved.py"
        )
        await last.settle(work, _model(said), None if depth == "quick" else _model(said))
        if case == "complete":
            assert last.fixed and not last.findings
            return
        assert not last.fixed and last.findings[0].follow == "unclear"
        assert last.findings[0].edited == "Keep draft" and last.findings[0].declined
        work.review.findings = last.findings
        stamp(work.review, earlier, snapshot=work.snapshot)
        earlier = work.review


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize(
    ("proof", "usable"),
    [
        ('tom\\\ner#identifier")', False),
        ("to\\\nm\\\ner#identifier')", False),
        ('background:#fff;\\\ncolor:#000")', False),
        ("to\\\nm#one\\\ner#two')", False),
        ('charge(order, "background:#fff;\\\ncolor:#000")', True),
        ("paid = True  # ordinary # note\ncharge(order)", True),
        ("paid = True\ncharge(order)  # note\\\nreturn order", True),
        ('charge(order, "tom\\\ner#identifier")', True),
        ("paid = \\\n    True  # ordinary note", True),
        ('paid = \\\n    True\ncharge(order)  # "verified"', True),
        ('paid = True\ncharge(order)  # "verified"', True),
    ],
)
def test_legacy_comment_ambiguity_stops_at_first_logical_newline(proof, usable, newline):
    from polyglot_ai.core.review.pr.followup import _proof_code

    finding = _finding(proof=proof.replace("\n", newline))
    assert bool(_proof_code(finding)) == usable


@pytest.mark.asyncio
async def test_current_python_comment_with_quote_still_allows_verified_removal(
    origin,  # noqa: F811
    fetch,  # noqa: F811
):
    origin.branch()
    line = """order.paid = True  # don't set "paid" here"""
    origin.write("a.py", "def pay(order):\n    " + line + "\n")
    origin.commit()
    first = _work(fetch(origin), origin.pull(), "quick")
    earlier = first.review
    earlier.versions = first.snapshot.versions
    earlier.findings = [_finding(evidence=line)]
    stamp(earlier, snapshot=first.snapshot)
    origin.write("a.py", "def pay(order):\n    return None\n")
    origin.commit()
    work = _work(fetch(origin), origin.pull(), "quick")
    last = FollowUp(PrReview.from_json(earlier.to_json()), work.snapshot, work.review)
    await last.settle(work, _model(_answer("fixed")), None)
    assert last.fixed and not last.findings


def test_continued_literal_needs_complete_physical_lines(pulls):
    _, work = pulls({})
    marks = work.snapshot.code_marks
    code = 'x = "cus\\\ntomer\\\n-id"\nvalidate(x)'
    assert marks(code, path="a.py", span=(1, 3)) == marks('x = "customer-id"', path="a.py")
    assert not marks(code, path="a.py", span=(1, 2))
    assert not marks(code, path="a.py", span=(2, 3))
    assert marks(code, path="a.py", span=(4, 4)) == marks("validate(x)", path="a.py")


@pytest.mark.asyncio
@pytest.mark.parametrize("padding", ["", "\n\n", "\r\n \t\r\n"])
@pytest.mark.parametrize("where", ["base", "previous", "current"])
@pytest.mark.parametrize(
    "version",
    [
        "https://git-lfs.github.com/spec/v1",
        "https://hawser.github.com/spec/v1",
        "http://git-media.io/v/2",
    ],
)
async def test_lfs_pointer_never_supplies_fix_evidence(
    origin,  # noqa: F811
    fetch,  # noqa: F811
    where,
    version,
    padding,
):
    pointer = f"version {version}\noid sha256:" + "1" * 64 + "\nsize 99\n" + padding
    path = "moved.py"
    if where == "base":
        origin.write(path, pointer)
        origin.commit()
    origin.branch()
    origin.write("a.py", A)
    if where == "previous":
        origin.write(path, pointer)
    origin.commit()
    first = _work(fetch(origin), origin.pull())
    earlier = first.review
    earlier.versions = first.snapshot.versions
    earlier.findings = [_finding()]
    stamp(earlier)
    (origin.root / "a.py").unlink()
    code = pointer if where == "current" else A + "def extra(): return 1\n"
    origin.write(path, code)
    origin.commit()
    work = _work(fetch(origin), origin.pull())
    last = FollowUp(PrReview.from_json(earlier.to_json()), work.snapshot, work.review)
    said = _answer("fixed", code.strip(), path)
    await last.settle(work, _model(said), _model(said))
    assert not last.fixed and last.findings[0].follow == "unclear"
    if where == "previous":
        assert earlier.versions[path] not in earlier.proof_lines
    if where == "current":
        assert work.snapshot.after_text(path) is None
        assert not (work.snapshot.root / path).exists()
        assert work.snapshot.versions[path] not in work.snapshot.proof_lines
    if padding and where == "base":
        work.review.versions = work.snapshot.versions
        work.review.findings = last.findings
        stamp(work.review, earlier, snapshot=work.snapshot)
        origin.write("notes.txt", "unrelated change\n")
        origin.commit()
        retry = _work(fetch(origin), origin.pull())
        again = FollowUp(PrReview.from_json(work.review.to_json()), retry.snapshot, retry.review)
        await again.settle(retry, _model(said), _model(said))
        assert not again.fixed and again.findings[0].follow == "unclear"


@pytest.mark.asyncio
async def test_intermediate_lfs_index_cannot_prove_a_fix_on_retry(
    origin,  # noqa: F811
    fetch,  # noqa: F811
):
    path = "moved.py"
    pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:" + "1" * 64 + "\nsize 99\n\n"
    origin.branch()
    origin.write("a.py", A)
    origin.write(path, pointer)
    origin.commit()
    first = _work(fetch(origin), origin.pull())
    earlier = first.review
    earlier.versions = first.snapshot.versions
    earlier.findings = [_finding(edited="Original draft", declined=True, ticked=False)]
    stamp(earlier, snapshot=first.snapshot)
    # Recreate the intermediate index which treated padded pointers as text.
    key = hmac.digest(first.snapshot.tracker._key, b"pr-fix-evidence-v5", "sha256")
    old = replace(first.snapshot, _line_key=key)
    with patch("polyglot_ai.core.review.pr.snapshot._lfs_pointer", return_value=False):
        for name, text in (("a.py", A), (path, pointer)):
            marks = old.code_marks(text, path=name)
            earlier.proof_lines[earlier.versions[name]] = [old.line_key_id, *sorted(marks)]
    (origin.root / "a.py").unlink()
    code = A + "def extra(): return 1\n"
    origin.write(path, code)
    origin.commit()
    for attempt in range(2):
        if attempt:
            origin.write("notes.txt", "unrelated change\n")
            origin.commit()
        work = _work(fetch(origin), origin.pull())
        work.review.versions = work.snapshot.versions
        last = FollowUp(PrReview.from_json(earlier.to_json()), work.snapshot, work.review)
        said = _answer("fixed", code.strip(), path)
        await last.settle(work, _model(said), _model(said))
        assert not last.fixed and last.findings[0].follow == "unclear"
        assert last.findings[0].edited == "Original draft" and last.findings[0].declined
        work.review.findings = last.findings
        stamp(work.review, earlier, snapshot=work.snapshot)
        assert all(marks[0] != old.line_key_id for marks in work.review.proof_lines.values())
        earlier = work.review


def test_evidence_index_is_complete_or_unavailable(pulls):
    _, work = pulls({})
    snapshot = work.snapshot
    old = "if total == expected: return expected"
    marks = snapshot.code_marks(old, path="a.py")
    assert marks
    assert snapshot.code_marks(old, path="a.py", limit=len(marks) - 1) is None
    baseline = [[snapshot.line_key_id, *marks]]
    for comparison, expected in (("==", False), ("!=", True)):
        text = f"if total {comparison} expected: return expected"
        assert snapshot.has_new_code("a.py", text, (1, 1), baseline, compare_base=False) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("literal", ['"a b"', "'a b'", '"a # b"', '"a // b"', '"a \\" b"'])
async def test_spacing_change_inside_string_is_distinct_evidence(origin, fetch, literal):  # noqa: F811
    origin.branch()
    old = "return check_access(" + literal + ")"
    new = old.replace("a ", "a  ")
    origin.write("a.py", "def check():\n    " + old + "\n")
    origin.commit()
    first = _work(fetch(origin), origin.pull())
    earlier = first.review
    earlier.versions = first.snapshot.versions
    earlier.findings = [_finding(evidence=old)]
    stamp(earlier)
    origin.write("a.py", "def check():\n    " + new + "\n")
    origin.commit()
    work = _work(fetch(origin), origin.pull())
    last = FollowUp(earlier, work.snapshot, work.review)
    said = _answer("fixed", new)
    await last.settle(work, _model(said), _model(said))
    assert last.fixed and not last.findings


@pytest.mark.asyncio
@pytest.mark.parametrize("copy_only", [True, False])
async def test_false_fix_at_new_path_keeps_decision_with_the_verified_site(pulls, copy_only):
    changes = {"pay.py": "# header\n" + A}
    if not copy_only:
        changes["a.py"] = None
    old = _finding(edited="See `a.py:2`", declined=True, ticked=False)
    last, work = pulls(changes, old)
    said = _answer("fixed", BUG.strip(), "pay.py")
    await last.settle(work, _model(said), _model(said))
    assert not last.fixed
    (item,) = last.findings
    assert item.follow == "unclear" and "original problem code" in item.follow_note
    fresh = _finding(file="pay.py", line=3, verdict="", ticked=False)
    rows = merge([last.findings, last.absorb([fresh])])
    if copy_only:
        assert len(rows) == 2 and item.edited == "See `a.py:2`"
        assert not fresh.edited and not fresh.declined
    else:
        assert len(rows) == 1 and item.edited == "See `pay.py:3`"
        assert item.follow == "open" and item.declined and not item.ticked


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", [False, True])
async def test_renamed_file_can_still_supply_distinct_fix_evidence(pulls, guard):
    if guard:
        evidence = "validate_payment_before_marking_paid(order)"
        code = A.replace(BUG, "    " + evidence + "\n" + BUG)
    else:
        evidence = "order.paid = charged(order)"
        code = FIXED
    last, work = pulls({"a.py": None, "pay.py": code})
    said = _answer("fixed", evidence, "pay.py")
    await last.settle(work, _model(said), _model(said))
    assert len(last.fixed) == 1 and not last.findings


@pytest.mark.asyncio
@pytest.mark.parametrize("push", [False, True])
@pytest.mark.parametrize("fixed", [FIXED, None, "def pay(order):\n    pass\n"])
async def test_a_fix_can_still_be_seen_a_review_later(pulls, origin, fetch, push, fixed):  # noqa: F811
    """One unsure answer mustn't leave a finding at "can't tell" for good."""
    last, work = pulls({"a.py": fixed})
    said = _answer("fixed", "order.paid = charged(order)" if fixed == FIXED else "")
    await last.settle(work, _model(said), _model(_answer("uncertain")))
    assert not last.fixed
    review = work.review
    review.findings, review.versions = last.findings, work.snapshot.versions
    review.state, review.coverage = State.READY.value, {"sent": ["a.py", "b.py"]}
    stamp(review, last.earlier)
    if push:
        origin.write("b.py", B + "x = 1\n")
        origin.commit()
    copy = fetch(origin)
    work = _work(copy, origin.pull())
    last = FollowUp(PrReview.from_json(review.to_json()), copy, work.review)
    await last.settle(work, _model(said), _model(said))
    assert len(last.fixed) == 1 and not last.findings


def test_the_same_title_about_other_code_is_another_finding(pulls):
    last, _work = pulls({"b.py": B + "x = 1\n"})
    other = _finding(line=12, evidence="refund_everything(order)", verdict="")
    assert last.absorb([other]) == [other]


def test_one_old_finding_takes_in_only_one_new_one(pulls):
    last, _work = pulls({"b.py": B + "x = 1\n"})
    assert len(last.absorb([_finding(verdict=""), _finding(verdict="")])) == 1


def test_a_skipped_file_doesnt_stop_a_second_look(pulls, origin):  # noqa: F811
    """With nothing new, all of it is read again, also when an image can't be."""
    origin.write("logo.png", b"\x89PNG\0\0")
    last, _work = pulls({})
    assert last.snapshot.skipped and not last.changed and not last.unchanged


def test_a_secret_isnt_gone_because_its_file_couldnt_be_scanned(pulls):
    secret = _finding(source="scan", quote="scan", verdict="", title="A key", ticked=False)
    last, _work = pulls({"a.py": A + "# more\n"}, secret)
    last.scan([], False, ["a.py"])
    assert not last.fixed and last.findings[0].follow == "unclear"


@pytest.mark.parametrize("still", [True, False])
def test_a_secret_the_target_may_have_by_now(pulls, still):
    """The scan leaves out what the target has, so its silence isn't enough then."""
    key = "AKIA" + "QYLPMN5HFIQR7XYA"
    secret = _finding(source="scan", quote="scan", verdict="", title="A key", ticked=False)
    last, _work = pulls({"a.py": A + (f'AWS = "{key}"\n' if still else "# gone\n")}, secret)
    last.base = "moved"
    last.scan([], False, [])
    assert len(last.fixed) == (not still)


@pytest.mark.parametrize("failed, there", [(False, True), (False, False), (True, False)])
def test_secrets_are_settled_by_the_scan_itself(pulls, failed, there):
    secret = _finding(
        source="scan",
        quote="scan",
        verdict="",
        title="A key",
        scan_fingerprint="1" * 16,
        ticked=False,
    )
    last, _work = pulls({"b.py": B + "extra = 1\n"}, secret)
    new = (
        [
            _finding(
                source="scan",
                quote="scan",
                verdict="",
                title="A key",
                scan_fingerprint="1" * 16,
                line=9,
            )
        ]
        if there
        else []
    )
    last.scan(new, failed, [])
    if there:
        assert new[0].follow == "open" and new[0].declined and not last.fixed
    elif failed:
        assert [f.follow for f in last.findings] == ["unclear"]
    else:
        assert "history" in last.fixed[0].follow_note and not last.findings


def test_the_report_says_what_became_of_the_last_findings(pulls):
    last, work = pulls({"a.py": FIXED})
    review = work.review
    review.follows = {"head": "b" * 40, "changed": 1, "unchanged": 1}
    review.findings = merge(
        [[_finding(follow="open"), _finding(title="New one", line=1, evidence="def pay(order):")]]
    )
    review.fixed = [_finding(title="Old <b>one</b>", follow="fixed", follow_note="Gone.")]
    review.state = State.READY.value
    review = PrReview.from_json(review.to_json())
    text = report.report(review, "one", "two")
    assert "Follows the review of `bbbbbbb`. 1 changed file differs from it." in text
    assert "1 fixed · 1 still open · 1 new" in text
    details = report.details(review, "one", "two")
    assert "**Still open** from the last review." in details
    assert "**Fixed since the last review**" in details and "Old \\<b\\>one" in details
    assert "(high, still open)" in report.copy_text(review)


@pytest.mark.asyncio
async def test_expanded_followup_resumes_only_unfinished_ranges(pulls, monkeypatch):
    from polyglot_ai.core.review import security_batches
    from polyglot_ai.core.ai.models import StreamChunk

    last, work = pulls(
        {"b.py": "# FIRST_BATCH\n" + "v=1\n" * 1700 + "# LAST_BATCH\n"},
        now="deep",
        depth="deep",
        security=dict(unscanned=[], wanted=True, reviewed=True),
    )
    work.unchanged = last.unchanged
    work.secure_all = not last.earlier.has_security_record()
    monkeypatch.setattr(security_batches, "MAX_WIDTH", 4800)
    await work.secure(
        _model(
            _reply(),
            StreamChunk(finish_reason="error", error_kind="rate_limit", delta_content="limit"),
        )
    )
    assert work.review.security["batches_done"] == 1 and work.review.security["required_files"] == 1
    work.review = PrReview.from_json(work.review.to_json())
    work.secure_all = not work.review.has_security_record()
    retry = _model(*[_reply()] * 6)
    await work.secure(retry)
    assert work.review.has_security_record() and work.review.security["required_files"] == 2
    sent = str(retry.provider.requests)
    assert "FIRST_BATCH" not in sent and "LAST_BATCH" in sent and "charge(order)" in sent
    assert len(retry.provider.requests) == 2


def test_followup_does_not_absorb_a_second_verified_security_site(pulls):
    last, _ = pulls({}, _finding(category="security"))
    other = _finding(category="security", source="security", line=3, evidence="charge(order)")
    assert last.absorb([other]) == [other]
    assert last.findings[0].line == 2


def test_followup_preserves_identical_verified_code_at_two_locations(pulls):
    last, _ = pulls({"a.py": A + "def retry(order):\n" + BUG + "\n"})
    second = _finding(line=5, category="security", source="security")
    assert last.absorb([second]) == [second]
    assert second.verified and second.line == second.end_line == 5
    assert last.findings[0].line == 2


def test_followup_cannot_lend_previous_proof_to_another_line(pulls):
    last, _ = pulls({}, _finding(category="security", source="security", severity="low"))
    claim = _finding(line=3, evidence="missing()", quote="missing", severity="critical")
    assert last.absorb([claim]) == [claim]
    assert not claim.verified
    assert last.findings[0].severity == "low"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"severity": "critical"},
        {"category": "security"},
        {"body": "Private data goes to another customer"},
        {"impact": "Incorrect billing"},
        {"reproduce": "Submit twice"},
        {"evidence": BUG.strip() + "\n    charge(order)"},
        {"severity": "critical", "category": "security", "body": "Changed claim"},
        {},
    ],
)
async def test_confirmation_belongs_only_to_the_checked_claim(pulls, change):
    old = _finding(
        severity="medium",
        category="bug",
        body="Old claim",
        reason="Old reason",
        edited="My draft",
        ticked=False,
        counter_evidence="old counter",
    )
    last, work = pulls({}, old)
    await last.settle(work, _model(_answer("open", BUG.strip())), None)
    incoming = _finding(
        **{"severity": "medium", "category": "bug", "body": "Old claim", "verdict": "", **change}
    )
    assert not last.absorb([incoming])
    work.review.findings = last.findings
    (item,) = last.findings
    assert item.follow == "open" and item.edited == "My draft" and item.declined
    if change:
        assert not item.verdict and not item.reason and not item.counter_evidence
        for name, value in change.items():
            assert getattr(item, name) == value
    second = _model(_answer("confirmed"))
    await work.challenge(second)
    assert len(second.provider.requests) == int(bool(change))
    assert item.confirmed
    work.review.tick_defaults()
    assert not item.ticked


@pytest.mark.parametrize("fixed", [True, False])
@pytest.mark.parametrize("source", ["review", "security"])
def test_distinct_security_claim_never_inherits_an_earlier_choice(pulls, fixed, source):
    from polyglot_ai.core.review.pr.review import merge

    old = _finding(
        title="Service sends credentials to admin",
        category="security",
        ticked=False,
        edited="Check the destination",
    )
    last, work = pulls({}, old)
    original = last.findings[0]
    assert original.declined
    if fixed:
        last.fixed.append(last.findings.pop())
    new = _finding(
        title="Service sends credentials as another admin",
        category="security",
        source=source,
        ticked=False,
        verdict="",
    )
    fresh = last.absorb([new])
    assert fresh == [new] and not new.follow
    work.review.findings = merge([last.findings, fresh])
    assert len(work.review.findings) == (1 if fixed else 2)
    assert not new.edited and not new.declined and not new.ticked
    assert original.edited == "Check the destination" and original.declined
    assert original.title == old.title


def test_paraphrase_cannot_inherit_a_users_draft_or_decline(pulls):
    from polyglot_ai.core.review.pr.review import merge

    last, work = pulls({}, _finding(ticked=False, edited="Original draft"))
    new = _finding(title="Order is paid before the charge", ticked=False, verdict="")
    fresh = last.absorb([new])
    assert fresh == [new]
    work.review.findings = merge([last.findings, fresh])
    assert len(work.review.findings) == 2
    assert not new.declined and not new.edited


def test_verified_security_claims_can_share_a_statement_without_being_duplicates():
    from polyglot_ai.core.review.pr.review import merge

    first = _finding(title="Service sends credentials to admin", category="security")
    other = _finding(
        title="Service sends credentials as another admin", category="security", source="security"
    )
    assert len(merge([[first], [other]])) == 2
    assert len(merge([[other], [first]])) == 2


def test_rejected_identical_quote_cannot_merge_unrelated_security_labels():
    from polyglot_ai.core.review.pr.review import merge

    first = _finding(title="Missing authentication", category="security", quote="missing")
    other = _finding(
        title="Unrestricted upload", category="security", source="security", quote="missing"
    )
    assert len(merge([[first], [other]])) == 2


@pytest.mark.asyncio
async def test_secret_replacement_and_move_across_saved_review(origin, fetch):  # noqa: F811
    # Local Git snapshots exercise the real scanner, including its keyed identity.
    old_value = "AKIA" + "Q7RZ5TY2WX8CV3BN"
    new_value = "AKIA" + "QYLPMN5HFIQR7XYA"
    origin.branch()
    origin.write("settings.py", f'AWS = "{old_value}"\n')
    origin.commit()
    initial = _work(fetch(origin), origin.pull(), "quick")
    initial.review.findings = merge(await initial.secure(_model()))
    (old,) = initial.review.findings
    old.edited = "Review settings"
    old.declined = True
    assert old.scan_fingerprint and old_value not in initial.review.to_json()
    saved = PrReview.from_json(initial.review.to_json())
    assert saved.findings[0].scan_fingerprint == old.scan_fingerprint
    for keep in (True, False):
        body = f'NEW = "{new_value}"\n'
        if keep:
            body += f'AWS = "{old_value}"\n'
        origin.write("settings.py", body)
        origin.commit()
        copy = fetch(origin)
        work = _work(copy, origin.pull(), "quick")
        last = FollowUp(saved, copy, work.review)
        (alerts,) = await work.secure(_model())
        last.scan(alerts, False, [])
        work.review.findings = merge([alerts])
        work.review.tick_defaults()
        replacement = next(f for f in alerts if f.line == 1)
        assert replacement.scan_fingerprint and replacement.scan_fingerprint != old.scan_fingerprint
        assert replacement.ticked and not replacement.declined and not replacement.edited
        assert not replacement.follow
        if keep:
            moved = next(f for f in alerts if f.line == 2)
            assert moved.declined and moved.edited == old.edited and moved.follow == "open"
            assert not last.fixed
        else:
            assert [f.id for f in last.fixed] == [old.id]
        shown = (
            report.report(work.review, "R", "B")
            + report.details(work.review, "R", "B")
            + report.copy_text(work.review)
        )
        assert all(f.scan_fingerprint not in shown for f in alerts)
        assert all(v not in work.review.to_json() for v in (new_value, old_value))


@pytest.mark.parametrize("identity", ["", "invalid", None, "a" * 16])
def test_missing_or_ambiguous_scan_identity_never_carries_decisions(pulls, identity):
    old = _finding(
        source="scan", quote="scan", scan_fingerprint=identity, edited="Old draft", ticked=False
    )
    last, _ = pulls({}, old)
    alerts = [
        _finding(source="scan", quote="scan", scan_fingerprint="a" * 16, line=line, ticked=False)
        for line in [2, 9]
    ]
    last.scan(alerts, False, [])
    assert all(not f.edited and not f.declined and not f.follow for f in alerts)
    assert last.findings[0].follow == "unclear" and not last.fixed


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    "start,end,excerpt,expected",
    [
        (2, 3, "log()\nupdate(second)", False),
        (2, 2, "log()", True),
        (2, 2, "update(first)", False),
        (1, 2, "update(first)\nlog()", True),
    ],
)
def test_shared_evidence_requires_aligned_containment(reverse, start, end, excerpt, expected):
    from polyglot_ai.core.review.pr.followup import _said_before

    first = _finding(
        source="review", category="security", line=1, end_line=2, evidence="update(first)\nlog()"
    )
    second = _finding(
        source="security", category="security", line=start, end_line=end, evidence=excerpt
    )
    a, b = (second, first) if reverse else (first, second)
    assert _said_before(a, b) is expected
    assert len(merge([[a], [b]])) == (1 if expected else 2)


@pytest.mark.parametrize("failed,unscanned", [(False, []), (True, []), (False, ["renamed.py"])])
def test_secret_rename_requires_complete_scan_and_matching_identity(pulls, failed, unscanned):
    old = _finding(
        source="scan",
        quote="scan",
        scan_fingerprint="1" * 16,
        edited="Look at `a.py:2`",
        ticked=False,
    )
    last, _ = pulls({}, old)
    last.renamed = {"a.py": "renamed.py"}
    new = _finding(
        source="scan",
        quote="scan",
        file="renamed.py",
        line=5,
        scan_fingerprint="1" * 16,
        ticked=False,
    )
    last.scan([new], failed, unscanned)
    if failed or unscanned:
        assert not new.edited and not new.declined and last.findings[0].follow == "unclear"
    else:
        assert new.declined and "renamed.py:5" in new.edited and "a.py:2" not in new.edited


@pytest.mark.parametrize("order", list(permutations(range(3))))
@pytest.mark.parametrize("wide_source", ["review", "security"])
def test_broad_pr_quote_cannot_join_two_distinct_sites(order, wide_source):
    other = "review" if wide_source == "security" else "security"

    def claim(source, start, end, text, severity="high"):
        return _finding(
            source=source,
            line=start,
            end_line=end,
            evidence=text,
            title="Missing access check",
            category="security",
            severity=severity,
            verdict="",
        )

    items = [
        claim(wide_source, 1, 2, "update(first)\nupdate(second)", "critical"),
        claim(other, 1, 1, "update(first)"),
        claim(other, 2, 2, "update(second)"),
    ]
    found = merge([[items[i]] for i in order])
    assert [(f.line, f.end_line, f.severity, f.evidence) for f in found] == [
        (1, 1, "critical", "update(first)"),
        (2, 2, "high", "update(second)"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["rename", "ambiguous", "copy", "legacy"])
async def test_added_secret_file_moved_between_pr_heads(origin, fetch, case):  # noqa: F811
    origin.branch()
    value = "AKIA" + "Q7RZ5TY2WX8CV3BN"
    body = f'AWS = "{value}"\n'
    origin.write("settings.py", body)
    origin.commit()
    initial = _work(fetch(origin), origin.pull(), "quick")
    initial.review.findings = merge(await initial.secure(_model()))
    (old,) = initial.review.findings
    old.declined, old.edited = True, "Inspect `settings.py:1`"
    saved = PrReview.from_json(initial.review.to_json())
    if case == "legacy":
        saved.file_identities.clear()
    if case == "copy":
        origin.write("renamed.py", body)
    else:
        (origin.root / "settings.py").rename(origin.root / "renamed.py")
    if case == "ambiguous":
        origin.write("another.py", body)
    origin.commit()
    snapshot = fetch(origin)
    work = _work(snapshot, origin.pull(), "quick")
    last = FollowUp(saved, snapshot, work.review)
    (alerts,) = await work.secure(_model())
    last.scan(alerts, False, [])
    assert alerts and not last.fixed
    for alert in alerts:
        if case == "rename" or alert.file == "settings.py":
            assert alert.declined and alert.follow == "open"
            assert alert.edited == f"Inspect `{alert.file}:1`"
        else:
            assert not alert.declined and not alert.edited and not alert.follow
    if case in ("ambiguous", "legacy"):
        assert last.findings[0].follow == "unclear"
    assert value not in work.review.to_json()


@pytest.mark.asyncio
async def test_duplicate_followup_verdict_cannot_close_finding(pulls):
    last, work = pulls({"a.py": FIXED})
    bad = '{"checks":[{"id":"F1","verdict":"open","verdict":"fixed"}]}'
    reviewer = _model(bad, _answer("uncertain"))
    await last.settle(work, reviewer, None)
    assert len(reviewer.provider.requests) == 2
    assert not last.fixed and last.findings[0].follow == "unclear"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("manual_tick", [True, False])
def test_overlapping_followup_keeps_user_choice_and_narrow_proof(pulls, reverse, manual_tick):
    wide = BUG.strip() + "\n    charge(order)"
    old = _finding(
        source="security",
        evidence=wide,
        end_line=3,
        edited="My draft",
        ticked=manual_tick,
        declined=not manual_tick,
        verdict="",
    )
    last, work = pulls({}, old)
    narrow = _finding(end_line=2, verdict="", ticked=False)
    broad = _finding(end_line=3, evidence=wide, severity="critical", verdict="", ticked=False)
    fresh = last.absorb([narrow, broad] if reverse else [broad, narrow])
    assert len(fresh) == 1
    work.review.findings = merge([last.findings, fresh])
    work.review.tick_defaults()
    (item,) = PrReview.from_json(work.review.to_json()).findings
    assert item.follow == "open" and item.edited == "My draft"
    assert item.ticked == manual_tick and item.declined != manual_tick
    assert item.since and item.proof == wide
    assert item.severity == "critical" and item.evidence == BUG.strip()
    assert item.end_line == 2 and not item.verdict


@pytest.mark.asyncio
@pytest.mark.parametrize("destination", ["added", "changed", "unchanged"])
@pytest.mark.parametrize("keep_source", [True, False])
async def test_disappeared_secret_and_unscanned_destination(
    origin,  # noqa: F811
    fetch,  # noqa: F811
    destination,
    keep_source,
):
    origin.branch()
    body = 'AWS = "AKIA' + 'Q7RZ5TY2WX8CV3BN"\n'
    origin.write("settings.py", body)
    if destination != "added":
        origin.write(".env", "DEBUG=false\n")
    origin.commit()
    initial = _work(fetch(origin), origin.pull(), "quick")
    initial.review.versions = dict(initial.snapshot.versions)
    initial.review.findings = merge(await initial.secure(_model()))
    stamp(initial.review)
    earlier = PrReview.from_json(initial.review.to_json())
    if keep_source:
        origin.write("settings.py", 'import os\nAWS = os.getenv("AWS")\n')
    else:
        (origin.root / "settings.py").unlink()
    if destination != "unchanged":
        origin.write(".env", body + "DEBUG=false\n")
    origin.commit()
    for attempt in range(2):
        snapshot = fetch(origin)
        work = _work(snapshot, origin.pull(), "quick")
        work.review.versions = dict(snapshot.versions)
        last = FollowUp(earlier, snapshot, work.review)
        (alerts,) = await work.secure(_model())
        assert work.review.security["unscanned"] == [".env"] and not alerts
        last.scan(alerts, False, work.review.security["unscanned"])
        if destination == "unchanged":
            assert len(last.fixed) == 1 and not last.findings
            break
        assert not last.fixed and last.findings[0].follow == "unclear"
        assert "destination" in last.findings[0].follow_note
        work.review.findings = last.findings
        stamp(work.review, earlier)
        earlier = PrReview.from_json(work.review.to_json())
        if not attempt:
            origin.write("notes.txt", "unrelated change")
            origin.commit()


def test_merge_never_drops_independent_saved_decisions():
    first = _finding(follow="open", edited="My wording", ticked=True, end_line=2)
    second = _finding(follow="open", source="security", declined=True, ticked=False, end_line=2)
    assert merge([[first, second]]) == [first, second]
    assert first.ticked and first.edited == "My wording"
    assert second.declined and not second.ticked


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["manual", "declined", "paraphrase"])
async def test_reopened_finding_keeps_only_matching_user_choices(pulls, choice):
    old = _finding(
        edited="My draft",
        ticked=choice == "manual",
        declined=choice == "declined",
        severity="low",
        reason="Previous confirmation",
    )
    last, work = pulls({"a.py": A + "    validate(order)\n"}, old)
    said = _answer("fixed", "validate(order)")
    await last.settle(work, _model(said), _model(said))
    assert len(last.fixed) == 1
    fresh = _finding(severity="low", ticked=False, verdict="", end_line=2)
    if choice == "paraphrase":
        fresh.title = "Order is paid before the charge"
    work.review.findings = merge([last.absorb([fresh])])
    work.review.tick_defaults()
    (item,) = PrReview.from_json(work.review.to_json()).findings
    assert not last.fixed and item.follow == "open"
    assert not item.verdict and not item.reason
    assert item.ticked == (choice == "manual")
    assert item.declined == (choice == "declined")
    assert item.edited == ("" if choice == "paraphrase" else "My draft")


def test_secret_moved_out_of_retained_file_is_not_closed_or_silenced(pulls):
    old = _finding(
        source="scan",
        quote="scan",
        verdict="",
        scan_fingerprint="1" * 16,
        edited="My draft",
        declined=True,
        ticked=False,
    )
    last, _ = pulls({"a.py": FIXED, "b.py": B + "# moved\n"}, old)
    moved = _finding(
        file="b.py", source="scan", quote="scan", verdict="", scan_fingerprint="1" * 16
    )
    last.scan([moved], False, [])
    assert not last.fixed and last.findings[0].follow == "unclear"
    assert not moved.declined and not moved.edited and not moved.follow


@pytest.mark.asyncio
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("exact_first", [False, True])
@pytest.mark.parametrize("declined", [False, True])
async def test_reopen_reserves_decision_for_exact_claim(pulls, split, exact_first, declined):
    old = _finding(
        edited="Saved draft", ticked=not declined, declined=declined, severity="low", verdict=""
    )
    last, work = pulls({"a.py": A + "    validate(order)\n"}, old)
    said = _answer("fixed", "validate(order)")
    await last.settle(work, _model(said), _model(said))
    assert len(last.fixed) == 1
    exact = _finding(severity="low", verdict="", ticked=False, end_line=2)
    other = _finding(
        title="Order is paid before the charge",
        severity="low",
        verdict="",
        ticked=False,
        end_line=2,
    )
    rows = [exact, other] if exact_first else [other, exact]
    if split:
        first = last.absorb(rows[:1])
        work.review.findings = merge([last.findings, first])
        groups = [last.absorb(rows[1:]), first]
    else:
        groups = [last.absorb(rows)]
    work.review.findings = merge(groups)
    work.review.tick_defaults()
    saved = PrReview.from_json(work.review.to_json())
    assert not last.fixed and len(saved.findings) == 2
    by_title = {f.title: f for f in saved.findings}
    match, paraphrase = by_title[old.title], by_title[other.title]
    assert match.follow == "open" and match.edited == old.edited
    assert match.declined == declined and match.ticked != declined and not match.verdict
    assert not (
        paraphrase.follow
        or paraphrase.follow_note
        or paraphrase.edited
        or paraphrase.ticked
        or paraphrase.declined
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("existing,rename", [(True, False), (False, False), (True, True)])
@pytest.mark.parametrize("reverse", [True, False])
async def test_duplicate_secret_removal_vs_move_across_saved_reviews(
    origin,  # noqa: F811
    fetch,  # noqa: F811
    existing,
    rename,
    reverse,
):
    origin.branch()
    body = 'AWS = "AKIA' + 'Q7RZ5TY2WX8CV3BN"\n'
    origin.write("settings.py", body)
    if existing:
        origin.write("other.py", "# other\n" + body)
    origin.commit()
    first = _work(fetch(origin), origin.pull(), "quick")
    first.review.versions = dict(first.snapshot.versions)
    first.review.findings = merge(await first.secure(_model()))
    assert len(first.review.findings) == (2 if existing else 1)
    for item in first.review.findings:
        item.edited = item.file
        item.declined = item.file == "settings.py"
    first.review.tick_defaults()
    if reverse:
        first.review.findings.reverse()
    stamp(first.review)
    earlier = PrReview.from_json(first.review.to_json())
    origin.write("settings.py", "AWS = None\n")
    if not existing:
        origin.write("other.py", "# other\n" + body)
    if rename:
        (origin.root / "other.py").rename(origin.root / "survivor.py")
    for attempt in range(2):
        if attempt:
            origin.write("notes.txt", "unrelated\n")
        origin.commit()
        snapshot = fetch(origin)
        work = _work(snapshot, origin.pull(), "quick")
        work.review.versions = dict(snapshot.versions)
        last = FollowUp(earlier, snapshot, work.review)
        (alerts,) = await work.secure(_model())
        assert not work.review.security["unscanned"]
        last.scan(alerts, False, [])
        (survivor,) = alerts
        assert survivor.file == ("survivor.py" if rename else "other.py")
        assert not survivor.declined
        assert survivor.edited == ("other.py" if existing else "")
        if existing:
            assert survivor.follow == "open" and not last.findings
            assert [f.file for f in last.fixed] == ([] if attempt else ["settings.py"])
        else:
            assert not last.fixed and [(f.file, f.follow) for f in last.findings] == [
                ("settings.py", "unclear")
            ]
        work.review.findings = merge([last.findings, alerts])
        work.review.fixed = last.fixed
        work.review.tick_defaults()
        stamp(work.review, earlier)
        earlier = PrReview.from_json(work.review.to_json())


def test_new_third_occurrence_still_needs_inspection(pulls):
    def alert(file):
        return _finding(
            file=file, source="scan", quote="scan", verdict="", scan_fingerprint="a" * 16
        )

    last, _ = pulls({"a.py": FIXED}, alert("a.py"), alert("b.py"))
    last.scan([alert("b.py"), alert("c.py")], False, [])
    assert not last.fixed
    assert [(f.file, f.follow) for f in last.findings] == [("a.py", "unclear")]


@pytest.mark.asyncio
@pytest.mark.parametrize("fixed_first", [False, True])
@pytest.mark.parametrize("separate_passes", [False, True])
@pytest.mark.parametrize("declined", [False, True])
async def test_exact_reopening_beats_similar_open_finding(
    pulls, fixed_first, separate_passes, declined
):
    similar = "Order is paid before the charge"
    fixed = _finding(
        id="F1",
        edited="Fixed draft",
        ticked=not declined,
        declined=declined,
        severity="low",
        verdict="",
    )
    active = _finding(
        id="F2",
        title=similar,
        edited="Open draft",
        ticked=declined,
        declined=not declined,
        severity="low",
        verdict="",
    )
    last, work = pulls({"a.py": A + "    validate(order)\n"}, fixed, active)
    said = _answer("fixed", "validate(order)")
    answers = json.dumps(
        {
            "checks": json.loads(said)["checks"]
            + json.loads(_answer("open", BUG.strip(), id="F2"))["checks"]
        }
    )
    await last.settle(work, _model(answers), _model(said))
    assert [item.id for item in last.fixed] == ["F1"]
    rows = [
        _finding(title=item.title, severity="low", end_line=2, ticked=False, verdict="")
        for item in (fixed, active)
    ]
    if not fixed_first:
        rows.reverse()
    if separate_passes:
        first = last.absorb(rows[:1])
        work.review.findings = merge([last.findings, first])
        groups = [last.absorb(rows[1:]), first]
    else:
        groups = [last.absorb(rows)]
    work.review.findings = merge([last.findings, *groups])
    work.review.fixed = last.fixed
    work.review.tick_defaults()
    saved = PrReview.from_json(work.review.to_json())
    assert not saved.fixed and len(saved.findings) == 2
    by_title = {item.title: item for item in saved.findings}
    for old in (fixed, active):
        item = by_title[old.title]
        assert item.follow == "open" and not item.verdict
        assert (item.edited, item.ticked, item.declined) == (old.edited, old.ticked, old.declined)


@pytest.mark.asyncio
async def test_unproven_rename_cannot_settle_another_occurrence(origin, fetch):  # noqa: F811
    origin.branch()
    body = 'AWS = "AKIA' + 'Q7RZ5TY2WX8CV3BN"\n'
    origin.write("settings.py", body)
    origin.write("other.py", "# other\n" + body)
    origin.commit()
    first = _work(fetch(origin), origin.pull(), "quick")
    first.review.versions = dict(first.snapshot.versions)
    first.review.findings = merge(await first.secure(_model()))
    first.review.tick_defaults()
    stamp(first.review)
    origin.write("settings.py", "AWS = None\n")
    (origin.root / "other.py").rename(origin.root / "renamed.py")
    origin.write("copy.py", "# other\n" + body)
    origin.commit()
    snapshot = fetch(origin)
    work = _work(snapshot, origin.pull(), "quick")
    last = FollowUp(first.review, snapshot, work.review)
    (alerts,) = await work.secure(_model())
    assert len(alerts) == 2
    last.scan(alerts, False, [])
    assert not last.fixed
    assert {f.file for f in last.findings if f.follow == "unclear"} == {"settings.py", "other.py"}
    assert all(not f.follow and not f.edited and not f.declined for f in alerts)


@pytest.mark.asyncio
@pytest.mark.parametrize("fixed_wide", [True, False])
@pytest.mark.parametrize("incoming_fixed", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
async def test_identical_quote_wins_over_compatible_context(
    pulls, fixed_wide, incoming_fixed, reverse
):
    narrow = BUG.strip()
    wide = narrow + "\n    charge(order)"
    fixed = _finding(
        id="F1",
        evidence=wide if fixed_wide else narrow,
        edited="Fixed draft",
        severity="low",
        ticked=True,
        verdict="",
    )
    active = _finding(
        id="F2",
        evidence=narrow if fixed_wide else wide,
        edited="Active draft",
        severity="low",
        ticked=False,
        declined=True,
        verdict="",
    )
    rows = [active, fixed] if reverse else [fixed, active]
    last, work = pulls({"a.py": A + "    validate(order)\n"}, *rows)
    said = _answer("fixed", "validate(order)")
    answers = json.dumps(
        {
            "checks": json.loads(said)["checks"]
            + json.loads(_answer("open", active.evidence, id="F2"))["checks"]
        }
    )
    await last.settle(work, _model(answers), _model(said))
    assert [item.id for item in last.fixed] == ["F1"]
    incoming = fixed if incoming_fixed else active
    fresh = _finding(evidence=incoming.evidence, severity="low", ticked=False, verdict="")
    work.review.findings = merge([last.findings, last.absorb([fresh])])
    work.review.fixed = last.fixed
    work.review.tick_defaults()
    saved = PrReview.from_json(work.review.to_json())
    assert [item.id for item in saved.fixed] == ([] if incoming_fixed else ["F1"])
    assert len(saved.findings) == (2 if incoming_fixed else 1)
    for item in saved.findings:
        old = active if item.evidence == active.evidence else fixed
        assert item.follow == "open"
        assert (item.edited, item.ticked, item.declined) == (old.edited, old.ticked, old.declined)


@pytest.mark.parametrize("identical", [True, False])
def test_tied_quotes_keep_fresh_claim_separate_from_saved_choices(pulls, identical):
    narrow = BUG.strip()
    wide = narrow + "\n    charge(order)"
    first = _finding(id="F1", edited="One", evidence=narrow, ticked=True)
    second = _finding(
        id="F2", edited="Two", evidence=narrow if identical else wide, declined=True, ticked=False
    )
    last, _ = pulls({"a.py": A + "    validate(order)\n"}, first, second)
    last.fixed.append(last.findings.pop())
    fresh = _finding(
        evidence=narrow if identical else wide + "\n    validate(order)", ticked=False, verdict=""
    )
    rows = merge([last.findings, last.absorb([fresh])])
    assert len(rows) == 2 and fresh.follow == "unclear"
    assert not fresh.edited and not fresh.declined and not fresh.ticked
    assert last.findings[0].edited == "One" and last.fixed[0].edited == "Two"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["rename", "second_rename", "new_copy", "changed", "missing_history"]
)
@pytest.mark.parametrize("interrupt", [False, True])
async def test_duplicate_secret_after_delayed_scan(
    origin,  # noqa: F811
    fetch,  # noqa: F811
    case,
    interrupt,
    monkeypatch,
):
    origin.branch()
    body = 'AWS = "AKIA' + 'Q7RZ5TY2WX8CV3BN"\n'
    origin.write("settings.py", body)
    if case != "new_copy":
        origin.write("other.py", "# survivor\n" + body)
    origin.commit()
    first = _work(fetch(origin), origin.pull(), "quick")
    first.review.versions = dict(first.snapshot.versions)
    first.review.findings = merge(await first.secure(_model()))
    first.review.tick_defaults()
    for finding in first.review.findings:
        if finding.file == "other.py":
            finding.edited = "Inspect `other.py:2` and keep `other.py:20`"
    stamp(first.review)
    earlier = PrReview.from_json(first.review.to_json())
    origin.write("settings.py", "AWS = None\n")
    origin.write(".env", "DEBUG=false\n")
    if case == "new_copy":
        origin.write("renamed.py", "# survivor\n" + body)
    else:
        (origin.root / "other.py").rename(origin.root / "renamed.py")
    for step in range(3):
        if step == 1:
            origin.write("notes.txt", "unrelated\n")
            if case == "second_rename":
                (origin.root / "renamed.py").rename(origin.root / "again.py")
            if case == "changed":
                origin.write("renamed.py", "# edited\n" + body)
        if step == 2:
            (origin.root / ".env").unlink()
            if case == "missing_history":
                earlier.history.clear()
        origin.commit()
        snapshot = fetch(origin)
        work = _work(snapshot, origin.pull(), "quick")
        work.review.versions = dict(snapshot.versions)
        last = FollowUp(earlier, snapshot, work.review)
        failed = interrupt and step == 1
        if failed:

            async def unavailable(*args):
                raise OSError("temporary scanner failure")

            monkeypatch.setattr(snapshot.tracker, "new_secrets", unavailable)
        groups = await work.secure(_model())
        assert bool(work.review.security.get("scan_error")) == failed
        alerts = [] if failed else groups[0]
        unscanned = work.review.security.get("unscanned", [])
        last.scan(alerts, failed, unscanned)
        if failed:
            assert not last.fixed and len(last.findings) == 2
            assert all(f.follow == "unclear" for f in last.findings)
        elif step == 2 and case in ("rename", "second_rename"):
            assert [f.file for f in last.fixed] == ["settings.py"]
            assert not last.findings and alerts[0].follow == "open"
        else:
            assert not last.fixed and [(f.file, f.follow) for f in last.findings] == [
                ("settings.py", "unclear")
            ]
        if not failed:
            assert len(alerts) == 1
            assert unscanned == ([".env"] if step < 2 else [])
        work.review.findings = merge([last.findings, alerts])
        work.review.fixed = last.fixed
        stamp(work.review, earlier)
        work.review.tick_defaults()
        earlier = PrReview.from_json(work.review.to_json())
        if case == "second_rename":
            path = "renamed.py" if step == 0 else "again.py"
            survivor = next(f for f in earlier.findings if f.file == path)
            assert survivor.edited == f"Inspect `{path}:2` and keep `other.py:20`"
            if step == 2:
                assert survivor.edited in report.copy_text(earlier)
        if step < 2 and case in ("rename", "second_rename"):
            survivor = next(f for f in earlier.findings if f.file != "settings.py")
            assert survivor.scan_origins
            for mark in survivor.scan_origins.values():
                assert mark not in report.details(earlier, "R", "B") + report.copy_text(earlier)
        if last.fixed:
            assert all(not f.scan_origins for f in earlier.findings)


@pytest.mark.parametrize("reverse", [True, False])
def test_second_pass_duplicate_keeps_severity_with_identical_carried_quote(reverse):
    narrow = _finding(follow="open", edited="First", end_line=2)
    wide = _finding(
        follow="open", edited="Second", end_line=3, evidence=BUG.strip() + "\n    charge(order)"
    )
    duplicate = _finding(
        end_line=3, evidence=wide.evidence, source="security", severity="critical", verdict=""
    )
    groups = [[narrow, wide], [duplicate]]
    assert len(merge(groups[::-1] if reverse else groups)) == 2
    assert narrow.severity == "high" and wide.severity == "critical"
    assert wide.edited == "Second" and narrow.edited == "First"


@pytest.mark.asyncio
@pytest.mark.parametrize("severity", ["medium", "high", "critical"])
async def test_confirmation_preserves_match_warning_and_manual_choice(pulls, severity):
    first = _finding(id="F1", edited="First draft", ticked=True)
    second = _finding(
        id="F2",
        edited="Second draft",
        declined=True,
        ticked=False,
        evidence=BUG.strip() + "\n    charge(order)",
    )
    last, work = pulls({"a.py": A + "    validate(order)\n"}, first, second)
    last.fixed.append(last.findings.pop())
    fresh = _finding(
        evidence=BUG.strip() + "\n    charge(order)\n    validate(order)",
        severity=severity,
        verdict="",
        ticked=False,
        body="New concern",
    )
    (item,) = last.absorb([fresh])
    assert item.match_ambiguous and item.follow == "unclear"
    work.review.findings = merge([[item]])
    await work.challenge(_model(_answer("confirmed", id=item.id)))
    work.review.tick_defaults()
    saved = PrReview.from_json(work.review.to_json())
    (item,) = saved.findings
    assert item.confirmed and item.verified and item.follow == "unclear"
    assert item.match_ambiguous and not item.ticked and not item.ticks_itself
    assert "Several earlier findings" in report.details(saved, "R", "B")
    assert "select manually" in report.verdict_of(item)
    assert "New concern" not in report.copy_text(saved)
    item.ticked = True
    saved = PrReview.from_json(saved.to_json())
    saved.tick_defaults()
    assert "New concern" in report.copy_text(saved)
    assert saved.findings[0].match_ambiguous


@pytest.mark.asyncio
async def test_confirmation_still_opens_unambiguous_unclear_finding(pulls):
    last, work = pulls({"a.py": A + "# note\n"})
    work.review.findings = last.findings
    (item,) = work.review.findings
    assert item.follow == "unclear" and not item.match_ambiguous
    await work.challenge(_model(_answer("confirmed")))
    work.review.tick_defaults()
    assert item.confirmed and item.follow == "open" and item.ticked


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_duplicate_ambiguous_claim_has_one_manual_choice(pulls, reverse):
    first = _finding(id="F1", edited="First draft")
    second = _finding(
        id="F2",
        edited="Second draft",
        declined=True,
        ticked=False,
        evidence=BUG.strip() + "\n    charge(order)",
    )
    last, work = pulls({"a.py": A + "    validate(order)\n"}, first, second)
    last.fixed.append(last.findings.pop())
    common = dict(
        evidence=second.evidence + "\n    validate(order)",
        ticked=False,
        verdict="",
        body="New concern",
    )
    found = last.absorb([_finding(**common)])
    work.review.findings = merge([last.findings, found])
    security = last.absorb(
        [_finding(**common, source="security", category="security", severity="critical")]
    )
    groups = [security, found]
    work.review.findings = merge([last.findings, *(groups[::-1] if reverse else groups)])
    work.review.fixed = last.fixed
    (item,) = [f for f in work.review.findings if f.match_ambiguous]
    assert item.severity == "critical" and item.source == "security"
    checks = [json.loads(_answer("confirmed", id=f.id))["checks"][0] for f in work.review.findings]
    await work.challenge(_model(json.dumps({"checks": checks})))
    assert not work.review.challenge_error
    work.review.tick_defaults()
    stamp(work.review, last.earlier)
    saved = PrReview.from_json(work.review.to_json())
    assert len(saved.findings) == 2
    assert saved.fixed[0].edited == "Second draft" and saved.fixed[0].declined
    assert any(f.edited == "First draft" and f.ticked for f in saved.findings)
    (item,) = [f for f in saved.findings if f.match_ambiguous]
    assert item.confirmed and item.follow == "unclear" and not item.ticked
    assert not item.edited and not item.declined
    item.ticked = True
    assert report.copy_text(saved).count("New concern") == 1


@pytest.mark.parametrize(
    "difference",
    [
        {"since": "previous"},
        {"edited": "Draft"},
        {"ticked": True},
        {"declined": True},
        {"verdict": "confirmed"},
        {"line": 3},
        {"title": "Other"},
        {"quote": "missing"},
        {"evidence": BUG.strip() + "\n    charge(order)", "end_line": 3},
    ],
)
def test_ambiguous_merge_preserves_distinct_rows(difference):
    common = dict(follow="unclear", match_ambiguous=True, end_line=2, verdict="", ticked=False)
    assert len(merge([[_finding(**common)], [_finding(**(common | difference))]])) == 2


@pytest.mark.parametrize("selected", [True, False])
@pytest.mark.parametrize("reopen", [True, False])
def test_repeated_ambiguous_warning_reuses_only_its_own_choice(pulls, selected, reopen):
    last, work = pulls(
        {"a.py": A + "# note\n"},
        _finding(id="F1", edited="One"),
        _finding(id="F2", edited="Two", ticked=False, declined=True),
    )
    for turn in range(3):
        for f in last.findings:
            f.follow = "open"
        if turn and reopen:
            warning = next(f for f in last.findings if f.match_ambiguous)
            last.findings.remove(warning)
            warning.follow = "fixed"
            last.fixed.append(warning)
        ordinary = last.absorb([_finding(ticked=False, verdict="")])
        secure = last.absorb(
            [
                _finding(
                    source="security",
                    category="security",
                    severity="critical",
                    ticked=False,
                    verdict="",
                )
            ]
        )
        work.review.findings = merge([last.findings, secure, ordinary])
        assert not last.fixed
        stamp(work.review, last.earlier)
        work.review.tick_defaults()
        assert len(work.review.findings) == 3
        assert sorted(
            (f.edited, f.ticked) for f in work.review.findings if not f.match_ambiguous
        ) == [("One", True), ("Two", False)]
        (warning,) = [f for f in work.review.findings if f.match_ambiguous]
        assert warning.severity == "critical"
        if not turn:
            assert not warning.ticked and not warning.edited
            warning.edited = "Manual draft"
            warning.ticked, warning.declined = selected, not selected
        assert (warning.edited, warning.ticked, warning.declined) == (
            "Manual draft",
            selected,
            not selected,
        )
        saved = PrReview.from_json(work.review.to_json())
        last = FollowUp(saved, work.snapshot, work.review)


@pytest.mark.asyncio
@pytest.mark.parametrize("decline", [True, False])
@pytest.mark.parametrize("legacy", [True, False])
async def test_interrupted_rename_preserves_draft_and_unchecked_default(
    origin,  # noqa: F811
    fetch,  # noqa: F811
    monkeypatch,
    decline,
    legacy,
):
    origin.branch()
    origin.write("other.py", "# unrelated reference\n")
    origin.write("oth`er.py", 'AWS = "AKIA' + 'Q7RZ5TY2WX8CV3BN"\n')
    origin.commit()
    work = _work(fetch(origin), origin.pull(), "quick")
    work.review.versions = dict(work.snapshot.versions)
    work.review.findings = merge(await work.secure(_model()))
    stamp(work.review)
    work.review.tick_defaults()
    (alert,) = work.review.findings
    assert alert.ticked
    assert alert.draft_location == "`` oth`er.py:1 ``"
    original = "`other.py:1`" if legacy else alert.draft_location
    alert.edited = report.comment(alert).replace(alert.draft_location, original)
    alert.edited += "\nCompare `other.py:1` and keep `other.py:10`"
    if legacy:
        alert.edited += "\nOriginal location was " + alert.draft_location
    # Saved reviews from before explicit checkbox tracking have only ticked.
    alert.ticked = not decline
    earlier = PrReview.from_json(work.review.to_json())

    async def unavailable(*args):
        raise OSError("scanner unavailable")

    old = "oth`er.py"
    for step, path in enumerate(("re`named.py", "next.py", "fi`nal.py")):
        (origin.root / old).rename(origin.root / path)
        old = path
        origin.commit()
        snapshot = fetch(origin)
        work = _work(snapshot, origin.pull(), "quick")
        work.review.versions = dict(snapshot.versions)
        last = FollowUp(earlier, snapshot, work.review)
        failed = step < 2
        if failed:
            monkeypatch.setattr(snapshot.tracker, "new_secrets", unavailable)
        groups = await work.secure(_model())
        assert bool(work.review.security.get("scan_error")) == failed
        alerts = [] if failed else groups[0]
        last.scan(alerts, failed, [])
        work.review.findings = merge([last.findings, alerts])
        stamp(work.review, earlier)
        work.review.tick_defaults()
        earlier = PrReview.from_json(work.review.to_json())
        (item,) = earlier.findings
        assert item.file == path and item.declined == decline
        expected = ["`` re`named.py:1 ``", "`next.py:1`", "`` fi`nal.py:1 ``"][step]
        assert item.edited == alert.edited.replace(original, expected, 1)
        assert item.ticked == (not failed and not decline)
        assert (expected in report.copy_text(earlier)) == item.ticked


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.asyncio
async def test_legacy_duplicate_warnings_stop_growing(pulls, manual, reverse):
    originals = [
        _finding(id="F1", edited="One"),
        _finding(id="F2", edited="Two", ticked=False, declined=True),
    ]
    common = dict(match_ambiguous=True, follow="unclear", verdict="", ticked=False)
    warnings = [
        _finding(id="F3", severity="medium", **common),
        _finding(id="F4", severity="critical", source="security", category="security", **common),
    ]
    if manual:
        warnings.extend(
            [
                _finding(id="F5", edited="Keep", **(common | {"ticked": True})),
                _finding(id="F6", edited="Leave out", declined=True, **common),
            ]
        )
    last, work = pulls(
        {"a.py": A + "# note\n"}, *originals, *(warnings[::-1] if reverse else warnings)
    )
    for _ in range(3):
        checks = [
            json.loads(_answer("open", BUG.strip(), id=f.id))["checks"][0] for f in last.findings
        ]
        await last.settle(work, _model(json.dumps({"checks": checks})), None)
        found = last.absorb([_finding(ticked=False, verdict="")])
        work.review.findings = merge([last.findings, found])
        stamp(work.review, last.earlier)
        work.review.tick_defaults()
        saved = PrReview.from_json(work.review.to_json())
        assert len(saved.findings) == (5 if manual else 3)
        (neutral,) = [f for f in saved.findings if not f.edited]
        assert neutral.match_ambiguous and not neutral.ticked and not neutral.declined
        assert neutral.severity == "critical" and neutral.category == "security"
        expected = {"One": (True, False), "Two": (False, True)}
        if manual:
            expected.update({"Keep": (True, False), "Leave out": (False, True)})
        assert {f.edited: (f.ticked, f.declined) for f in saved.findings if f.edited} == expected
        last = FollowUp(saved, work.snapshot, work.review)


def test_legacy_warnings_keep_distinct_evidence_and_reset_conflicting_verdicts(pulls):
    common = dict(match_ambiguous=True, follow="unclear", ticked=False)
    last, _ = pulls(
        {},
        _finding(id="F1", **common),
        _finding(id="F2", verdict="rejected", **common),
        _finding(id="F3", evidence=BUG.strip() + "\n    charge(order)", **common),
    )
    assert len(last.findings) == 2
    assert not last.findings[0].verdict and last.findings[0].follow == "unclear"
    assert last.findings[1].id == "F3"


def test_inline_location_preserves_backtick_runs_and_unrelated_prose():
    item = _finding(file="new``file.py")
    assert item.draft_location == "``` new``file.py:2 ```"
    item.edited = "See `` oth`er.py:2 `` and `other.py:2`"
    item.relocate_draft("oth`er.py:2")
    assert item.edited == "See ``` new``file.py:2 ``` and `other.py:2`"
    item.edited = "Compare `other.py:2`"
    item.relocate_draft("oth`er.py:2")
    assert item.edited == "Compare `other.py:2`"


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("in_base", [False, True])
async def test_warnings_reconcile_after_reviewer_locates_renamed_evidence(
    origin,  # noqa: F811
    fetch,  # noqa: F811
    reverse,
    in_base,
):
    if in_base:
        origin.write("a.py", A)
        origin.commit()
    origin.branch()
    origin.write("a.py", A + "# feature branch\n")
    origin.commit()
    initial = _work(fetch(origin), origin.pull(), "quick")
    earlier = initial.review
    earlier.versions = dict(initial.snapshot.versions)
    common = dict(match_ambiguous=True, follow="unclear", verdict="", ticked=False)
    warnings = [
        _finding(id="F3", severity="medium", **common),
        _finding(id="F4", severity="critical", source="security", category="security", **common),
    ]
    earlier.findings = [
        _finding(id="F1", edited="Check `a.py:2`"),
        _finding(id="F2", edited="Leave out", declined=True, ticked=False),
        *(warnings[::-1] if reverse else warnings),
        _finding(id="F5", edited="Manual", declined=True, **common),
    ]
    stamp(earlier)
    previous = "a.py"
    for path in ("first.py", "second.py", "third.py"):
        (origin.root / previous).rename(origin.root / path)
        previous = path
        origin.commit()
        snapshot = fetch(origin)
        work = _work(snapshot, origin.pull(), "quick")
        work.review.versions = dict(snapshot.versions)
        last = FollowUp(PrReview.from_json(earlier.to_json()), snapshot, work.review)
        checks = [
            json.loads(_answer("open", BUG.strip(), file=path, id=f.id))["checks"][0]
            for f in last.findings
        ]
        await last.settle(work, _model(json.dumps({"checks": checks})), None)
        assert len(last.findings) == 4
        assert all(
            f.follow == "open" and f.file == path and f.side == "after" for f in last.findings
        )
        fresh = last.absorb([_finding(file=path, ticked=False, verdict="")])
        work.review.findings = merge([last.findings, fresh])
        stamp(work.review, earlier)
        work.review.tick_defaults()
        earlier = work.review
        assert len(earlier.findings) == 4
        (warning,) = [f for f in earlier.findings if not f.edited]
        assert warning.match_ambiguous and not warning.ticked
        assert warning.category == "security" and warning.severity == "critical"
        assert {f.edited: (f.ticked, f.declined) for f in earlier.findings if f.edited} == {
            f"Check `{path}:2`": (True, False),
            "Leave out": (False, True),
            "Manual": (False, True),
        }


@pytest.mark.parametrize("side", ["before", "after"])
def test_legacy_location_wins_over_exact_historical_reference(side):
    item = _finding(file="oth`er.py", follow="open", side=side)
    previous = item.where
    original = report.comment(item).replace(item.draft_location, "`other.py:2`")
    history = "\nOriginal location was " + item.draft_location
    item.edited = original + history
    item.file = "new.py"
    item.relocate_draft(previous)
    assert item.edited == original.replace("`other.py:2`", "`new.py:2`", 1) + history


@pytest.mark.parametrize("prefix", ["", "**Related file**\n\n"])
def test_legacy_location_never_rewrites_unrelated_standalone_reference(prefix):
    draft = prefix + "`other.py:2`\nThis is the comparison file."
    item = _finding(file="new.py", edited=draft)
    item.relocate_draft("oth`er.py:2")
    assert item.edited == draft


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["removed", "missing", "unrelated", "moved", "repeated"])
async def test_rename_with_base_evidence_requires_current_proof(
    origin,  # noqa: F811
    fetch,  # noqa: F811
    case,
):
    origin.write("a.py", A)
    origin.commit()
    origin.branch()
    origin.write("a.py", FIXED if case == "removed" else "# feature\n" + A)
    origin.commit()
    old = _work(fetch(origin), origin.pull(), "quick")
    earlier = old.review
    earlier.versions = dict(old.snapshot.versions)
    removed = case == "removed"
    earlier.findings = [
        _finding(
            side="before" if removed else "after",
            line=2 if removed else 3,
            edited="See `a.py:2`" if removed else "See `a.py:3`",
        )
    ]
    stamp(earlier)
    (origin.root / "a.py").unlink()
    prefix = A if case == "repeated" else "# moved\n# again\n"
    origin.write("new.py", prefix + A.replace("pay(order)", "retry(order)"))
    origin.write("unrelated.py", B)
    origin.commit()
    snapshot = fetch(origin)
    work = _work(snapshot, origin.pull(), "quick")
    last = FollowUp(PrReview.from_json(earlier.to_json()), snapshot, work.review)
    quote, path = BUG.strip(), "new.py"
    if case == "repeated":
        quote = "def retry(order):\n" + BUG
    elif case == "missing":
        quote = "missing code"
    elif case == "unrelated":
        quote, path = "return order.total", "unrelated.py"
    await last.settle(work, _model(_answer("open", quote, path)), None)
    work.review.findings = last.findings
    work.review.tick_defaults()
    (item,) = last.findings
    if removed:
        assert (item.side, item.where, item.edited) == ("before", "a.py:2", "See `a.py:2`")
    elif case in ("moved", "repeated"):
        where = "new.py:5" if case == "repeated" else "new.py:4"
        assert (item.side, item.where, item.edited) == ("after", where, f"See `{where}`")
        assert item.follow == "open" and item.ticked and not item.verdict
    else:
        assert item.follow == "unclear" and not item.ticked
        assert item.edited == "See `a.py:3`"


@pytest.mark.parametrize("heading", ["**Paid before the charge**", "Custom heading", ""])
@pytest.mark.parametrize("side", ["before", "after"])
def test_custom_legacy_heading_preserves_historical_location(heading, side):
    item = _finding(file="oth`er.py", side=side)
    previous = item.where
    body = report.comment(item).partition("\n\n")[2].replace(item.draft_location, "`other.py:2`")
    history = "\nOriginal location was " + item.draft_location
    draft = (heading + "\n\n" if heading else "") + body + history
    item.edited = draft
    item.file = "new.py"
    item.relocate_draft(previous)
    assert item.edited == draft
