"""A pull request review as text: the report in the chat, and the copy for GitHub."""

from __future__ import annotations

import re

from polyglot_ai.core.review.pr.models import PrFinding, PrReview, Quote, State, Verdict

_VERDICTS = {
    Verdict.CONFIRMED.value: "Confirmed",
    Verdict.REJECTED.value: "Rejected",
    Verdict.UNCERTAIN.value: "Uncertain",
    Verdict.UNCHECKED.value: "Not checked",
}
_QUOTES = {
    Quote.MOVED.value: "The quote was elsewhere in the file; the app corrected the line.",
    Quote.APPROXIMATE.value: "**Approximate match only.** Check spacing and syntax in the source.",
    Quote.MISSING.value: "**Quote not found**: the app couldn't find the quoted code in this file.",
    Quote.NONE.value: "**No evidence**: the model quoted no code.",
}


def plain(text: str) -> str:
    """Someone else's words on one line, with nothing that Markdown would act on."""
    return re.sub(r"([\\`*_\[\]<>|~#])", r"\\\1", " ".join((text or "").split()))


_CODE = re.compile(r"((?<!\\)```.*?(?:```|\Z)|(?<![\\`])`[^`\n]+`)", re.DOTALL)


def _prose(text: str, *, mentions: bool = True) -> str:
    """A model's own words. They may use Markdown, but not load a picture.

    Without ``mentions``, "@name" outside code gets an invisible space, so
    that pasting it on GitHub notifies nobody.
    """
    parts = _CODE.split(text or "")
    for at in range(0, len(parts), 2):  # the others are code
        part = parts[at].replace("![", "!\\[")
        part = re.sub(r"<(?=[A-Za-z/!])", "&lt;", part)
        parts[at] = part if mentions else re.sub(r"(?<![\w@])@(?=\w)", "@\u200b", part)
    whole = "".join(parts)
    # A block left open would take in everything after it.
    left_open = len(re.findall(r"(?m)^ {0,3}```", whole)) % 2
    return whole + "\n```" * left_open


def fence(text: str) -> str:
    """``text`` in a block that nothing inside it can close."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}\n{text}\n{ticks}"


def verdict_of(f: PrFinding) -> str:
    verdict = "Found by the app" if f.source == "scan" else _VERDICTS[f.verdict]
    return f"{verdict} · Ambiguous match, select manually" if f.match_ambiguous else verdict


_FOLLOW = {
    "open": "**Still open** from the last review.",
    "unclear": "From the last review. **Can't tell** whether it is fixed.",
    "kept": "From the last review; its file hasn't changed since.",
}


def _since(review: PrReview) -> str:
    """What became of the last review's findings."""
    count = [f.follow for f in review.findings].count
    parts = [
        f"{n} {word}"
        for n, word in (
            (len(review.fixed), "fixed"),
            (count("open"), "still open"),
            (count("unclear"), "can't tell"),
            (count("kept"), "rejected before"),
            (count(""), "new"),
        )
        if n
    ]
    from ..security_batches import provisional_count, saved_record

    if provisional_count(review.security) or saved_record(review.security).get("recovery_required"):
        parts.append("security findings pending")
    return " · ".join(parts) or "it had no findings, and there are no new ones"


def _tally(review: PrReview) -> str:
    counts = [
        f"{n} {severity}"
        for severity in ("critical", "high", "medium", "low", "info")
        if (n := sum(f.severity == severity for f in review.findings))
    ]
    from ..security_batches import provisional_count, saved_record

    if pending := provisional_count(review.security):
        counts.append(f"{pending} provisional security finding" + ("s" if pending != 1 else ""))
    if saved_record(review.security).get("recovery_required"):
        counts.append("security findings pending revalidation")
    return " · ".join(counts) or "none"


def checks_summary(review: PrReview) -> str:
    pr = review.pr
    if not pr.checks:
        return "none reported"
    if pr.provider == "gitlab" and len(pr.checks) == 1:
        return "Pipeline " + pr.checks[0]["result"]
    ran = len(pr.checks) - pr.count("skipped")
    parts = [f"{pr.count('passed')} of {ran} passed"]
    parts += [f"{n} {word}" for word in ("failed", "running") if (n := pr.count(word))]
    return ", ".join(parts)


def _second(review: PrReview, name: str) -> str:
    if review.depth == "quick":
        return "not used at quick depth"
    asked = [f for f in review.findings if f.source != "scan"]
    parts = [
        f"{n} {word}"
        for word in ("confirmed", "uncertain", "rejected")
        if (n := sum(f.verdict == word for f in asked))
    ]
    left = sum(not f.verdict for f in asked)
    if left:
        parts.append(f"{left} not checked")
    line = f"{' · '.join(parts) or 'nothing to check'} ({name})"
    return line + (
        f". **Not finished**: {review.challenge_error}" if review.challenge_error else ""
    )


def _security(review: PrReview) -> str:
    from ..security_batches import progress

    return " · ".join([_security_result(review), *progress(review.security)])


def _security_result(review: PrReview) -> str:
    from ..security_batches import RECOVERY, saved_record

    record = saved_record(review.security)
    if (
        review.state == State.READY
        and not review.has_security_record()
        and not (record.get("scan_error") or record.get("error"))
    ):
        return "Incomplete security evidence. Review again."
    if "unscanned" not in record and not record.get("scan_error"):
        return "Secret scan pending · security review not finished"
    if record.get("scan_error"):
        scan = f"secrets **not scanned**: {record['scan_error']}"
    else:
        found = len(record.get("pending_scan", [])) or sum(
            f.source == "scan" for f in review.findings
        )
        scan = f"{found or 'no'} new secret{'s' if found != 1 else ''} found"
    if record.get("recovery_required") and record.get("error") == RECOVERY:
        return f"{scan} · security review **not finished**"
    if record.get("error"):
        return f"{scan} · security review **not finished**: {record['error']}"
    if (
        record.get("outstanding")
        or record.get("coverage_gap")
        or record.get("evidence_gap")
        or (record.get("wanted") and not record.get("reviewed") and not record.get("no_text"))
    ):
        return f"{scan} · security review **not finished**"
    if record.get("no_text") is True:
        return f"{scan} · no security review: no changed file was available as text"
    if record.get("reviewed"):
        areas = ", ".join(record.get("areas") or [])
        return f"{scan} · security review done" + (f" ({areas})" if areas else "")
    why = "at quick depth" if review.depth == "quick" else "the changes touch nothing it knows"
    return f"{scan} · no security review: {why}"


def coverage(review: PrReview) -> str:
    c = review.coverage
    parts = [f"{len(c.get('sent', []))} changed files sent", f"{len(c.get('opened', []))} opened"]
    if c.get("earlier"):
        parts.append(f"{len(c['earlier'])} unchanged since the last review, not read again")
    for key, word in (
        ("partly", "partly opened"),
        ("unseen", "not looked at"),
        ("skipped", "skipped"),
    ):
        if c.get(key):
            parts.append(f"**{len(c[key])} {word}**")
    return " · ".join(parts)


def report(review: PrReview, reviewer: str, challenger: str) -> str:
    """The report's head: what was reviewed, how far, and what it suggests."""
    pr = review.pr
    notes = [n for n, on in (("draft", pr.draft), (pr.state, pr.state != "open")) if on]
    head = (
        f"**{'MR !' if pr.provider == 'gitlab' else 'PR #'}{pr.number} · {plain(pr.title)}**\n\n"
        f"{plain(pr.author)} · {plain(pr.branch)} → {plain(pr.base)} · `{pr.head[:7]}`"
        + (f" · {', '.join(notes)}" if notes else "")
    )
    lines = [head]
    if review.posted_id:
        lines.append(f"Posted on GitHub as review {review.posted_id}.")
    if review.freshness == "stale":
        lines.append(
            f"**Out of date.** {review.freshness_note} This review is about the earlier version."
        )
    elif review.freshness == "unknown":
        lines.append(f"Couldn't check whether this is still current. {review.freshness_note}")
    elif review.freshness_note:
        lines.append(review.freshness_note)
    if review.state != State.READY:
        lines.append(f"**Not finished.** {review.detail}".strip())
        from ..security_batches import provisional_count, saved_record

        if not (
            review.findings
            or review.coverage
            or provisional_count(review.security)
            or saved_record(review.security).get("recovery_required")
        ):
            return "\n\n".join(lines)
    suggestion, why = review.suggestion()
    if suggestion:
        lines.append(f"**Suggested: {suggestion.lower()}**" + (f" · {why}" if why else ""))
    elif review.state == State.READY:
        lines.append(f"**No suggestion.** {why}")
    if suggestion and review.state == State.READY and (problems := review.evidence_problems()):
        lines.append(" ".join(problems))
    if review.follows:
        then, changed = review.follows["head"][:7], review.follows["changed"]
        lines.append(
            f"Follows the review of `{then}`. "
            + (
                f"{changed} changed file{'s differ' if changed != 1 else ' differs'} from it."
                if changed
                else "The changes are the same as then, so all of them were read again."
            )
        )
    if review.summary:
        lines.append(_prose(review.summary))
    lines.append(
        "| Review | Result |\n|---|---|\n"
        + "\n".join(
            f"| {label} | {' '.join(text.replace('|', '/').split())} |"
            for label, text in (
                ("Findings", _tally(review)),
                *([("Since the last review", _since(review))] if review.follows else []),
                ("Second model", _second(review, challenger)),
                ("Security", _security(review)),
                (f"{pr.service} checks", checks_summary(review)),
                ("Coverage", coverage(review)),
                ("Not done", "Tests were not run on this computer"),
            )
        )
    )
    left = [f"{plain(s['path'])} ({s['why']})" for s in review.coverage.get("skipped", [])]
    left += [f"{plain(p)} (partly)" for p in review.coverage.get("partly", [])]
    omitted = set(review.coverage.get("omitted", []))
    left += [
        f"{plain(p)} (requested but omitted)" if p in omitted else f"{plain(p)} (not looked at)"
        for p in review.coverage.get("unseen", [])
    ]
    if left:
        more = f" and {len(left) - 12} more" if len(left) > 12 else ""
        lines.append("Not covered: " + ", ".join(left[:12]) + more)
    if hidden := review.coverage.get("hidden"):
        more = f" and {len(hidden) - 12} more" if len(hidden) > 12 else ""
        lines.append(
            "**Look at these lines yourself:** "
            + ", ".join(map(plain, hidden[:12]))
            + f"{more}. The app hid text there because it looks like a secret, so the models "
            "didn't see it. It may be code."
        )
    tokens = sum(u["in"] + u["out"] for u in review.usage)
    lines.append(f"Reviewed by {reviewer} · depth {review.depth} · {tokens:,} tokens")
    return "\n\n".join(lines)


def details(review: PrReview, reviewer: str, challenger: str) -> str:
    """Every finding in full, for the user to choose from."""
    blocks = []
    for f in review.in_order():
        title = f"**{f.id} · {f.severity} · {verdict_of(f)}** — {plain(f.title)}"
        part = [
            title,
            _location(f),
        ]
        if f.follow in _FOLLOW:
            part.append(f"{_FOLLOW[f.follow]} {_prose(f.follow_note)}".strip())
        if f.disputed:
            part.append("**The models disagree about this one.** Look at both sides.")
        if f.raised:
            part.append("Already raised in the pull request's discussion.")
        part += [_prose(f.body)] if f.body else []
        part += [
            f"{label}: {_prose(text)}"
            for label, text in (("When", f.reproduce), ("Impact", f.impact))
            if text
        ]
        if f.evidence:
            part.append(fence(f.evidence) if f.source != "scan" else f.evidence)
        if f.quote in _QUOTES:
            part.append(_QUOTES[f.quote])
        part += [
            f"{label}: {_prose(text)}"
            for label, text in (("Suggested fix", f.suggestion), ("Test", f.test))
            if text
        ]
        if f.verdict:
            part.append(f"{challenger}: {_VERDICTS[f.verdict].lower()}. {_prose(f.reason)}".strip())
            if f.counter_evidence and f.verdict == Verdict.REJECTED:
                part.append(fence(f.counter_evidence))
        blocks.append("\n\n".join(part))
    if review.fixed:
        blocks.append(
            "**Fixed since the last review**\n\n"
            + "\n".join(
                f"- {plain(f.title)} ({_location(f)})"
                + (f" — {plain(f.follow_note)}" if f.follow_note else "")
                for f in review.fixed
            )
        )
    if review.checked:
        blocks.append(f"{reviewer} looked at: {_prose(review.checked)}")
    return "\n\n---\n\n".join(blocks)


def _location(f: PrFinding) -> str:
    return f.draft_location + (" (removed code)" if f.side == "before" else "")


def comment(f: PrFinding) -> str:
    """One finding as you would say it to the author."""
    if f.edited:
        return f.edited

    def said(text: str) -> str:
        return _prose(text, mentions=False)

    title = re.sub(r"@(?=\w)", "@\u200b", plain(f.title))
    still = ", still open" if f.follow == "open" else ""
    parts = [f"**{title}** ({f.severity}{still})", _location(f)]
    parts += [said(text) for text in (f.body, f.impact and f"Impact: {f.impact}") if text]
    if f.evidence and f.source != "scan" and f.quote in (Quote.FOUND, Quote.MOVED):
        parts.append(fence(f.evidence))
    parts += [
        said(f"{label}: {text}")
        for label, text in (("Suggested fix", f.suggestion), ("Test", f.test))
        if text
    ]
    return "\n\n".join(parts)


def copy_text(review: PrReview, *, credit: bool = True) -> str:
    """The ticked findings as Markdown, naming the commit they are about."""
    chosen = [f for f in review.in_order() if f.ticked]
    lines = [f"Review of `{review.pr.head[:7]}`"]
    if review.freshness != "current":
        lines.append("Historical review. The current revision has not been verified.")
    if gaps := review.gaps():
        lines.append("Partial review — " + ", ".join(gaps) + ".")
    if chosen:
        lines.extend(comment(f) for f in chosen)
    elif review.suggestion()[0] == "No problems found":
        lines.append("No findings to raise.")
    else:
        lines.append("No findings selected. This review does not establish merge readiness.")
    if credit:
        lines.append("_Prepared with the help of AI models._")
    return "\n\n".join(lines)
