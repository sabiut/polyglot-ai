"""Reviewing a pull request again.

Pinned here: "fixed" needs proof in what changed, and the second model's
agreement; what can't be shown stays in the report; files that are the
same aren't read again, unless the last review didn't cover them; and
nothing new is swallowed as something already said.
"""

from __future__ import annotations

import json
import shutil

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
    secret = _finding(source="scan", quote="scan", verdict="", title="A key", ticked=False)
    last, _work = pulls({"b.py": B + "extra = 1\n"}, secret)
    new = (
        [_finding(source="scan", quote="scan", verdict="", title="A key", line=9)] if there else []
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
