"""Build a review from GitHub's actual diff and guard a single confirmed submission."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from . import github, report
from .github import GitHubError
from .models import PrReview, Quote, State

_DISCLOSURE = "_Prepared with the help of AI models._"
EVENTS = {"COMMENT": "Comment", "APPROVE": "Approve", "REQUEST_CHANGES": "Request changes"}
_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _pages(pr, resource):
    for page in range(1, 101):
        rows = github._api(pr, f"pulls/{pr.number}/{resource}?per_page=100&page={page}")
        if not isinstance(rows, list) or not all(isinstance(item, dict) for item in rows):
            raise GitHubError("Couldn't verify the list of GitHub reviews or files.")
        yield from rows
        if len(rows) < 100:
            return
    raise GitHubError("Too many pages to verify the review safely.")


def marker(review):
    if not re.fullmatch("[a-zA-Z0-9_-]{1,100}", review.id):
        raise GitHubError("Invalid review ID.")
    return f"<!-- polyglot-ai-review:{review.id} -->"


def receipt(review, login):
    stamp = marker(review)
    for row in _pages(review.pr, "reviews"):
        if (
            row.get("state") in {"APPROVED", "COMMENTED", "CHANGES_REQUESTED"}
            and (row.get("body") or "").rstrip().splitlines()[-3:] == [_DISCLOSURE, "", stamp]
            and type(row.get("id")) is int
            and row["id"] > 0
            and row.get("commit_id") == review.pr.head
            and (row.get("user") or {}).get("login", "").casefold() == login.casefold()
        ):
            return int(row["id"])
    return None


def _locations(patch):
    """Only the changed side of each line can carry an inline comment."""
    old = new = None
    for line in patch.split("\n"):
        if hunk := _HUNK.match(line):
            old, new = map(int, hunk.groups())
        elif old is not None:
            if line.startswith("-"):
                yield ("LEFT", old)
                old += 1
            elif line.startswith("+"):
                yield ("RIGHT", new)
                new += 1
            elif line.startswith(" "):
                old += 1
                new += 1


@dataclass(frozen=True)
class Preview:
    target: str
    rollup: str
    login: str
    events: tuple[str, ...]
    body: str
    comments: tuple[tuple[str, str, int, str], ...]
    head: str
    checks: str
    warnings: tuple[str, ...]

    def payload(self, event: str):
        if event not in self.events:
            raise GitHubError("This review action isn't available for this account.")
        return dict(
            commit_id=self.head,
            event=event,
            body=self.body,
            comments=[dict(path=p, side=s, line=n, body=b) for p, s, n, b in self.comments],
        )

    def text(self):
        return "\n\n".join(
            [self.body, *(f"Inline · {p}:{n} · {s}\n{b}" for p, s, n, b in self.comments)]
        )


def validate_target(review):
    pr = review.pr
    if (
        pr.provider != "github"
        or review.state != State.READY
        or github.parse_link(pr.url) != (pr.host, pr.owner, pr.repo, pr.number)
        or pr.owner in (".", "..")
        or pr.repo in (".", "..")
        or not re.fullmatch("[0-9a-f]{40,64}", pr.head)
    ):
        raise GitHubError("Open a finished GitHub review with a verified destination first.")


class AlreadyPosted(GitHubError):
    """GitHub confirmed an earlier delivery for this account and revision."""

    def __init__(self, receipt_id: int):
        self.receipt_id = receipt_id
        super().__init__(f"Already posted on GitHub as review {receipt_id}.")


def prepare(review: PrReview) -> Preview:
    validate_target(review)
    if review.posted_id:
        raise GitHubError(f"Already posted on GitHub as review {review.posted_id}.")
    pr = review.pr
    login = github._json(["api", "--hostname", pr.host, "user"]).get("login")
    if not login:
        raise GitHubError("Can't identify the signed-in GitHub account.")
    if found := receipt(review, login):
        raise AlreadyPosted(found)
    chosen = [f for f in review.in_order() if f.ticked]
    files = {}
    if chosen:
        wanted = {f.file for f in chosen}
        for item in _pages(pr, "files"):
            if item.get("filename") in wanted:
                files[item["filename"]] = set(_locations(item.get("patch") or ""))
    status, note = github.freshness(pr)
    review.freshness, review.freshness_note = status, note
    if status != "current":
        raise GitHubError("Review again before posting. " + note)
    raw = github._api(pr, f"pulls/{pr.number}")
    if (
        raw["state"] != "open"
        or raw["head"]["sha"] != pr.head
        or raw["base"]["ref"] != pr.base
        or not raw.get("user", {}).get("login")
    ):
        raise GitHubError("The pull request changed or is closed. Review again.")
    own = raw["user"]["login"].casefold() == login.casefold()
    events = ("COMMENT",) if own or raw.get("draft") else tuple(EVENTS)
    if problems := review.evidence_problems():
        if not chosen:
            raise GitHubError(" ".join(problems))
        events = tuple(event for event in events if event != "APPROVE")
    if not chosen and review.suggestion()[0] != "No problems found":
        raise GitHubError("Select findings to post or resolve the review gaps first.")
    if not chosen:
        events = tuple(e for e in events if e != "REQUEST_CHANGES")
    body = [f"Review of {pr.head[:7]}"]
    warnings = list(review.gaps())
    if warnings:
        body.append("Partial review — " + ", ".join(warnings) + ".")
    if any(f.grave and not f.ticked for f in review.findings):
        warnings.append("Serious findings excluded.")
    if any(not f.verified for f in chosen):
        warnings.append("Some findings lack exact evidence.")
    if not chosen:
        body.append("No findings to raise.")
    inline = []
    for f in chosen:
        side = "LEFT" if f.side == "before" else "RIGHT"
        text = report.comment(f)
        if (
            f.side in ("before", "after")
            and f.quote in (Quote.FOUND, Quote.MOVED)
            and f.follow != "unclear"
            and (side, f.line) in files.get(f.file, ())
        ):
            inline.append((f.file, side, f.line, text))
        else:
            body.append(f"{report._location(f)} ({side})\n{text}" if f.edited else text)
    body.extend([_DISCLOSURE, marker(review)])
    return Preview(
        pr.url,
        json.dumps(pr.checks, sort_keys=True),
        login,
        events,
        "\n\n".join(body),
        tuple(inline),
        pr.head,
        report.checks_summary(review),
        tuple(warnings),
    )


def submit(review: PrReview, preview: Preview, event: str, directory: Path) -> int:
    """Called only after explicit confirmation. Never retry an ambiguous write."""
    payload = preview.payload(event)
    if prepare(review) != preview:
        raise GitHubError("The account, review, or checks changed. Preview again.")
    token = github.posting_token(review.pr.host, preview.login)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(
        f"{review.pr.repository}:{review.pr.number}:{review.id}".encode()
    ).hexdigest()
    claim = directory / key
    try:
        claim.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        raise GitHubError(
            "A submission was already attempted. Check GitHub before starting another review."
        ) from None
    try:
        return github.submit_review(review.pr, payload, token=token)
    except github.ReviewRejected:
        claim.unlink(missing_ok=True)
        raise
    except github.GitHubError:
        try:
            if found := receipt(review, preview.login):
                return found
        except (GitHubError, KeyError, TypeError, ValueError):
            pass
        raise GitHubError(
            "Delivery is uncertain. No automatic retry. Check GitHub for the review before continuing."
        ) from None
