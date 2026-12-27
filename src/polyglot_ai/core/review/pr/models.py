"""What a pull request review is made of, and the rules that need no model."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field, fields
from enum import StrEnum

from polyglot_ai.core.review.loop import SEVERITY_ORDER
from polyglot_ai.core.review.models import Severity

DEPTHS = ("quick", "standard", "deep")
_PICTURES = re.compile(r"\.(?:png|jpe?g|gif|webp|ico|bmp|woff2?|ttf|otf)$")
_NOT_TEXT = ("not a text file", "kept in Git LFS")


class State(StrEnum):
    FETCHING = "fetching"
    REVIEWING = "reviewing"
    CHALLENGING = "challenging"
    READY = "ready"
    STOPPED = "stopped"


class Verdict(StrEnum):
    """What the second model made of a finding."""

    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    UNCERTAIN = "uncertain"
    UNCHECKED = ""


class Quote(StrEnum):
    """What the app made of a finding's quote."""

    FOUND = "found"
    MOVED = "moved"  # elsewhere in the file: the line was corrected
    APPROXIMATE = "approximate"
    MISSING = "missing"
    NONE = "none"
    SCAN = "scan"  # the app's own secret scan, which shows no value


@dataclass
class PullRequest:
    host: str
    owner: str
    repo: str
    number: int
    url: str
    title: str = ""
    body: str = ""
    author: str = ""
    #: open | closed | merged
    state: str = "open"
    draft: bool = False
    fork: bool = False
    base: str = ""  # branch names are only labels
    branch: str = ""
    head: str = ""
    merge_base: str = ""
    files: int = 0
    additions: int = 0
    deletions: int = 0
    #: Host results (GitLab also reports outdated and unavailable): {"name": ..., "result": passed | failed | running | skipped}
    checks: list[dict] = field(default_factory=list)
    #: What people already said: {"author": ..., "where": ..., "text": ...}
    discussion: list[dict] = field(default_factory=list)
    #: Earlier parts of it that were left out.
    unread: int = 0
    provider: str = "github"
    partial_stats: bool = False

    @property
    def reference(self) -> str:
        return ("!" if self.provider == "gitlab" else "#") + str(self.number)

    @property
    def service(self) -> str:
        return "GitLab" if self.provider == "gitlab" else "GitHub"

    @property
    def repository(self) -> str:
        name = f"{self.owner}/{self.repo}"
        return name if self.host == "github.com" else f"{self.host}/{name}"

    def count(self, result: str) -> int:
        return sum(check["result"] == result for check in self.checks)


@dataclass
class PrFinding:
    id: str
    severity: str
    file: str
    line: int | None
    title: str
    body: str = ""
    reproduce: str = ""
    impact: str = ""
    evidence: str = ""
    suggestion: str = ""
    test: str = ""
    category: str = "other"
    end_line: int | None = None
    #: after: the pull request's version. before: what it was, for removed code.
    side: str = "after"
    #: review | security | scan
    source: str = "review"
    quote: str = Quote.NONE.value
    verdict: str = Verdict.UNCHECKED.value
    reason: str = ""
    counter_evidence: str = ""
    #: Someone already said it in the pull request's discussion.
    raised: bool = False
    ticked: bool = False
    #: Your own wording for the copied review; "" for the app's.
    edited: str = ""
    #: From the last review: open | unclear (can't tell) | kept (rejected, and
    #: its file hasn't changed) | fixed. "" when it is new.
    follow: str = ""
    follow_note: str = ""
    #: The revision it was last seen in ("head:merge base"), and its quote there.
    since: str = ""
    proof: str = ""
    #: You left it out although the app had ticked it.
    declined: bool = False
    #: Local scanner identity only. Never include in prompts, reports or posts.
    scan_fingerprint: str = field(default="", repr=False)
    # Last verified revisions of outstanding alerts -> this copy's keyed file version.
    scan_origins: dict[str, str] = field(default_factory=dict, repr=False)
    # Confirmation of a claim cannot decide which saved choice belongs to it.
    match_ambiguous: bool = False
    # Local keyed identity of the file at the last verified revision.
    proof_file_id: str = field(default="", repr=False)
    # Preserve the original version even if the verified path moves on retry.
    proof_version: str = field(default="", repr=False)

    # The verified span with its original comment context. Empty means no code.
    proof_code: str | None = field(default=None, repr=False)
    # True only when saved with continued literals checked against the full file.
    proof_context: bool = field(default=False, repr=False)

    def __post_init__(self):
        if not isinstance(self.proof_code, str):
            self.proof_code = None
        if not isinstance(self.proof_version, str):
            self.proof_version = ""
        if (
            self.source != "scan"
            or not isinstance(self.scan_fingerprint, str)
            or not re.fullmatch(r"[0-9a-f]{16}", self.scan_fingerprint)
        ):
            self.scan_fingerprint = ""
        if (
            not self.scan_fingerprint
            or not isinstance(self.scan_origins, dict)
            or not all(
                isinstance(v, str) and re.fullmatch(r"[0-9a-f]{32}", v)
                for v in self.scan_origins.values()
            )
        ):
            self.scan_origins = {}

    @property
    def ticks_itself(self) -> bool:
        return (
            self.confirmed
            and not self.match_ambiguous
            and not self.raised
            and self.verified
            and self.severity not in (Severity.LOW.value, Severity.INFO.value)
        )

    @property
    def confirmed(self) -> bool:
        # The app's scan knows a provider's key format; no model has to agree.
        return self.verdict == Verdict.CONFIRMED or (
            self.source == "scan"
            and self.severity == Severity.HIGH.value
            and self.follow != "unclear"
        )

    @property
    def verified(self) -> bool:
        return self.quote in (Quote.FOUND, Quote.MOVED) or (
            self.source == "scan" and self.quote == Quote.SCAN
        )

    @property
    def grave(self) -> bool:
        return self.severity in (Severity.CRITICAL.value, Severity.HIGH.value)

    @property
    def disputed(self) -> bool:
        """The models disagree about something serious: yours to settle."""
        return self.grave and self.verdict == Verdict.REJECTED

    @property
    def where(self) -> str:
        return f"{self.file}:{self.line}" if self.line else self.file

    @property
    def draft_location(self) -> str:
        """The exact inline location used in editable Markdown comments."""
        return _inline_location(self.where)

    def relocate_draft(self, previous: str) -> None:
        """Move the generated location without rewriting other references."""
        if not self.edited or previous == self.where:
            return
        token = _inline_location(previous)
        # Only a generated heading identifies the location slot. Older
        # comments stripped backticks there, so check that line before
        # looking for an exact reference elsewhere in the author's prose.
        legacy = _inline_location(previous.replace("`", ""))
        header, separator, body = self.edited.partition("\n\n")
        if separator and _COMMENT_HEADING.fullmatch(header):
            line = body.partition("\n")[0]
            for location in (token, legacy):
                if line in (location, location + " (removed code)"):
                    self.edited = header + separator + self.draft_location + body[len(location) :]
                    return
        # A customized heading can leave the old shortened location next
        # to a full historical reference. Neither is safe to rewrite.
        if legacy != token and any(
            line.strip() in (legacy, legacy + " (removed code)")
            for line in self.edited.splitlines()
        ):
            return
        # Custom wording can move the location inline. Leave genuinely
        # ambiguous repetitions for the author to resolve.
        matches = list(re.finditer(r"(?<!`)" + re.escape(token) + r"(?!`)", self.edited))
        if len(matches) == 1:
            match = matches[0]
            self.edited = (
                self.edited[: match.start()] + self.draft_location + self.edited[match.end() :]
            )


_COMMENT_HEADING = re.compile(
    r"\*\*.*\*\* \((?:"
    + "|".join(level.value for level in SEVERITY_ORDER)
    + r")(?:, still open)?\)"
)


def _inline_location(where: str) -> str:
    """Use a Markdown delimiter longer than every backtick run in the path."""
    longest = max((len(run) for run in re.findall("`+", where)), default=0)
    delimiter = "`" * (longest + 1)
    pad = " " if longest else ""
    return f"{delimiter}{pad}{where}{pad}{delimiter}"


_PATH_LISTS = ("sent", "opened", "earlier", "partly", "unseen")


def _valid_coverage(record, *, complete):
    """Old records can be displayed, but only explicit lists can establish coverage."""
    if not isinstance(record, dict):
        return False
    for key in (*_PATH_LISTS, "hidden", "omitted"):
        if key not in record and (not complete or key == "omitted"):
            continue
        if not isinstance(record.get(key), list) or not all(
            isinstance(x, str) and x for x in record[key]
        ):
            return False
    skipped = record.get("skipped", None if complete else [])
    return isinstance(skipped, list) and all(
        isinstance(item, dict)
        and all(isinstance(item.get(k), str) and item[k] for k in ("path", "why"))
        for item in skipped
    )


@dataclass
class PrReview:
    id: str
    pr: PullRequest
    reviewer: str
    challenger: str = ""
    depth: str = "standard"
    state: str = State.FETCHING.value
    detail: str = ""
    findings: list[PrFinding] = field(default_factory=list)
    summary: str = ""
    checked: str = ""
    #: Paths: ``sent`` in the request, ``opened`` by the reviewer, ``unseen``
    #: neither, ``partly`` opened, ``skipped``: {"path": ..., "why": ...}, and
    #: ``hidden``: "path:line" of text hidden as a secret that may be none.
    coverage: dict = field(default_factory=dict)
    #: areas, reviewed, wanted, error, scan_error, unscanned
    security: dict = field(default_factory=dict)
    #: Why the second model's check didn't finish.
    challenge_error: str = ""
    #: {"phase", "model", "in", "out"} per request.
    usage: list[dict] = field(default_factory=list)
    #: What the pull request does to each file, as a keyed fingerprint, for the
    #: next review to tell which ones changed.
    versions: dict[str, str] = field(default_factory=dict)
    #: The same for older revisions that a finding still refers to.
    history: dict[str, dict] = field(default_factory=dict)
    #: The review this one follows: {"head", "changed", "unchanged"}; {} for none.
    follows: dict = field(default_factory=dict)
    #: That review's findings that are fixed.
    fixed: list[PrFinding] = field(default_factory=list)
    #: "" as far as known | current | stale | unknown
    freshness: str = ""
    freshness_note: str = ""
    posted_id: int | None = None
    # Independent of both delivered coverage and the incremental review fingerprints.
    manifest: list[str] = field(default_factory=list)

    file_identities: dict[str, str] = field(default_factory=dict, repr=False)
    # Local only. Version -> keyed fingerprints of tokens and adjacent pairs.
    proof_lines: dict[str, list[str]] = field(default_factory=dict, repr=False)

    def to_json(self) -> str:
        return json.dumps({**asdict(self), "exact_quotes": True, "review_evidence_version": 3})

    @classmethod
    def from_json(cls, raw: str) -> PrReview:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("not a review")

        def known(kind, values: dict) -> dict:
            names = {f.name for f in fields(kind)}
            return {name: value for name, value in values.items() if name in names}

        version = data.get("review_evidence_version")
        legacy = data.get("exact_quotes") is not True or version not in (2, 3)
        data = known(cls, data)
        data["pr"] = PullRequest(**known(PullRequest, data["pr"]))
        for name in ("findings", "fixed"):
            data[name] = [PrFinding(**known(PrFinding, f)) for f in data.get(name, [])]
        for key in ("coverage", "security", "versions"):
            if not isinstance(data.get(key), dict):
                data[key] = {}
        marks = data.get("proof_lines")
        if not isinstance(marks, dict) or not all(
            isinstance(lines, list)
            and lines
            and all(isinstance(mark, str) and re.fullmatch("[0-9a-f]{24}", mark) for mark in lines)
            for lines in marks.values()
        ):
            data["proof_lines"] = {}
        identities = data.get("file_identities")
        if not isinstance(identities, dict) or not all(
            isinstance(v, str) and re.fullmatch("[0-9a-f]{32}", v) for v in identities.values()
        ):
            data["file_identities"] = {}
        from ..security_batches import saved_record

        data["security"] = saved_record(data["security"])
        if not _valid_coverage(data["coverage"], complete=False):
            data["coverage"] = {}
        if legacy or version != 3:
            coverage = data.get("coverage", {})
            uncertain = set(coverage.get("opened", [])) - set(coverage.get("sent", []))
            if uncertain:
                coverage["partly"] = sorted(set(coverage.get("partly", [])) | uncertain)
                coverage["opened"] = sorted(set(coverage["opened"]) - uncertain)
        if legacy:
            # The private copy is gone. Older matches could be substrings or deleted counter-evidence.
            for finding in data["findings"]:
                if finding.quote in (Quote.FOUND, Quote.MOVED):
                    finding.quote = Quote.APPROXIMATE.value
                    finding.ticked = False
                if finding.verdict == Verdict.REJECTED:
                    finding.verdict = Verdict.UNCERTAIN.value
                    finding.reason = "Review again to verify the earlier counter-evidence."
        return cls(**data)

    def in_order(self) -> list[PrFinding]:
        """The disputed serious ones first, then by severity."""
        rank = {s.value: i for i, s in enumerate(SEVERITY_ORDER)}
        return sorted(self.findings, key=lambda f: (not f.disputed, rank[f.severity]))

    def tick_defaults(self) -> None:
        for f in self.findings:
            # One from the last review stays as you left it, unless the second
            # model has now shown it to be wrong or its code can't be found.
            kept = (
                f.follow
                and f.ticked
                and f.verified
                and (f.follow != "unclear" or f.match_ambiguous)
            )
            f.ticked = bool(kept) or (f.ticks_itself and not f.declined)

    def has_coverage_record(self) -> bool:
        c = self.coverage
        if (
            not isinstance(self.manifest, list)
            or not all(isinstance(path, str) and path for path in self.manifest)
            or len(set(self.manifest)) != len(self.manifest)
            or not _valid_coverage(c, complete=True)
            or not isinstance(self.versions, dict)
            or not self.versions
        ):
            return False
        paths = {path for key in _PATH_LISTS for path in c[key]}
        paths.update(entry["path"] for entry in c["skipped"])
        return paths == self.versions.keys() == set(self.manifest) and all(
            isinstance(v, str) and v for v in self.versions.values()
        )

    def has_security_record(self) -> bool:
        from ..security_batches import complete

        s = self.security
        return (
            isinstance(s, dict)
            and s.get("unscanned") == []
            and complete(s)
            and not s.get("scan_error")
            and (
                (s.get("wanted") is False and self.depth != "deep")
                or (
                    s.get("wanted") is True
                    and (s.get("reviewed") is True or s.get("no_text") is True)
                )
            )
        )

    def evidence_checks(self):
        return [
            (
                "File coverage evidence",
                ""
                if self.state == State.READY and self.has_coverage_record()
                else "Review incomplete · missing or inconsistent file coverage evidence. Review again.",
            ),
            (
                "Security verification",
                ""
                if self.has_security_record()
                else "Missing security evidence or incomplete scanning. Review again.",
            ),
        ]

    def evidence_problems(self) -> list[str]:
        """Non-waivable evidence shared by the report, copy, posting and merge."""
        return [error for _, error in self.evidence_checks() if error]

    def gaps(self) -> list[str]:
        """What keeps this review from saying that no problems were found."""
        found = self.evidence_problems()
        if self.coverage.get("unseen"):
            found.append(f"{_count(self.coverage['unseen'], 'changed file')} not looked at")
        # A picture that can't be shown to a model is no reason for doubt.
        skipped = [
            s
            for s in self.coverage.get("skipped", [])
            if not (s["why"] in _NOT_TEXT and _PICTURES.search(s["path"].lower()))
        ]
        if partly := self.coverage.get("partly"):
            found.append(f"{_count(partly, 'changed file')} only partly looked at")
        if skipped:
            found.append(f"{_count(skipped, 'changed file')} couldn't be shown")
        if hidden := self.coverage.get("hidden"):
            found.append(f"{_count(hidden, 'line')} hidden from the models")
        if self.security.get("scan_error"):
            found.append("secrets weren't scanned")
        if self.security.get("error"):
            found.append("the security review didn't finish")
        if self.challenge_error:
            found.append("the second model's check didn't finish")
        return found

    def suggestion(self) -> tuple[str, str]:
        """``(suggestion, why)`` by fixed rules: text in the pull request can't sway them."""
        if self.state != State.READY:
            return "", "The review isn't finished."
        if self.freshness == "stale":
            return "", "This revision is out of date. Review again."
        if self.freshness != "current":
            return "", "The current revision could not be verified."
        grave = [f for f in self.findings if f.confirmed and f.verified and f.grave]
        if grave:
            return "Request changes", f"{_count(grave, 'confirmed serious finding')}"
        rest = [f for f in self.findings if f.verdict != Verdict.REJECTED or f.disputed]
        if any(f.grave and not f.verified for f in rest):
            return "Comment", "Check the unverified evidence before requesting changes."
        if rest:
            return "Comment", f"{_count(rest, 'finding')} to look at"
        if problems := self.evidence_problems():
            return "", " ".join(problems)
        if gaps := self.gaps():
            return "", "No findings, but " + ", ".join(gaps) + "."
        if self.pr.count("failed"):
            return "", f"No findings, but {self.pr.service}'s checks failed."
        for status in ("outdated", "unavailable"):
            if self.pr.count(status):
                return "", f"No findings, but the {self.pr.service} pipeline is {status}."
        if self.pr.count("running"):
            return "", f"No findings, but {self.pr.service}'s checks are still running."
        return "No problems found", ""


def _count(items: list, noun: str) -> str:
    return f"{len(items)} {noun}{'s' if len(items) != 1 else ''}"
