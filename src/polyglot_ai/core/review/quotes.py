"""Match evidence against redacted source text for all review workflows."""

import ast
import difflib
import re
from dataclasses import replace

from .loop import _code, _severity, SEVERITY_ORDER

_SHORT_QUOTE = 12
_NEAR = 15


def normalized(quote: str) -> str:
    return quote.replace("\r\n", "\n").strip()


def compatible_sites(a, b, *, nearby=_NEAR):
    """Check location before any title, quote or prior-decision matching.

    Only a verified span may cover multiple claimed lines. Rejected quotes
    retain exact hints, while ordinary unverified reports allow small shifts.
    """
    if a.file != b.file:
        return False
    if a.verified and b.verified:
        if a.side != b.side:
            return False
        if not a.line or not b.line:
            return bool(a.evidence) and normalized(a.evidence) == normalized(b.evidence)
        return a.line <= (b.end_line or b.line) and b.line <= (a.end_line or a.line)
    if a.verified or b.verified:
        proof, claim = (a, b) if a.verified else (b, a)
        line = claim.line or getattr(claim, "reported_line", None)
        return bool(line and proof.line and proof.line <= line <= (proof.end_line or proof.line))
    first, second = getattr(a, "reported_line", None), getattr(b, "reported_line", None)
    if first or second:
        return (a.line or first) == (b.line or second)
    return not (a.line and b.line) or abs(a.line - b.line) <= nearby


def _security_terms(item):
    if (
        item.category != "security"
        or not item.file
        or getattr(item, "key", "")
        or getattr(item, "requirement_id", "")
    ):
        return ()
    words = tuple(
        word
        for word in re.findall(r"[\w.-]+", item.title.casefold().rstrip("."))
        if word not in {"a", "an", "the"}
    )
    # Preserve the connection wording variant without treating destinations
    # and identities as interchangeable throughout an arbitrary title.
    for i, word in enumerate(words):
        if (
            word == "connects"
            and words[i + 1 : i + 2] == ("to",)
            and words[i + 3 : i + 4] == ("as",)
            and i + 4 < len(words)
        ):
            return (*words[: i + 1], "using", words[i + 2], *words[i + 4 :])
    return words


def _ordered_title(item):
    return tuple(re.findall(r"[\w.-]+", item.title.casefold().rstrip(".")))


def _security_pair(a, b):
    return any(
        item.category == "security" or getattr(item, "source", "") == "security" for item in (a, b)
    )


def _same_title(a, b):
    # Fingerprints ignore order and repeated words. That is unsafe when a
    # subject, recipient, or negation can change the meaning of a claim.
    return _ordered_title(a) == _ordered_title(b)


def equivalent_security(a, b):
    """Group wording variations only at the identical verified source span."""
    if not (a.verified and b.verified and a.line and a.side and a.evidence):
        return False
    if (a.file, a.side, a.line, a.end_line or a.line, normalized(a.evidence)) != (
        b.file,
        b.side,
        b.line,
        b.end_line or b.line,
        normalized(b.evidence),
    ):
        return False
    terms = _security_terms(a)
    return len(set(terms)) >= 4 and terms == _security_terms(b)


def possible_duplicate(item, ledger):
    """A prompt for revalidation only. Never transfer consent or close a finding."""
    if item.status != "parked" or item.verified:
        return ""
    words = set(_security_terms(item)) - {"to", "as", "using"}
    if len(words) < 4:
        return ""
    matches = []
    for other in ledger.values():
        if (
            other.file != item.file
            or not other.verified
            or other.status not in ("open", "fixed", "disputed")
        ):
            continue
        terms = set(_security_terms(other)) - {"to", "as", "using"}
        common = words & terms
        if len(common) >= 4 and len(common) >= 0.8 * len(words | terms):
            matches.append(other)
    if len(matches) != 1:
        return ""
    proof = matches[0]
    hint = item.reported_line or item.line
    reported = f"{item.file}:{hint}" if hint else f"{item.file} (line unknown)"
    return (
        f" · Possible duplicate of {proof.id} ({proof.status}). "
        f"Verified quote at {proof.location}. Unverified report at {reported}. "
        "Recheck independently before resolving."
    )


def _pr_evidence_matches(a, b):
    """Verified excerpts must agree on every line of the narrower range."""
    if not compatible_sites(a, b):
        return False
    if not (a.verified and b.verified):
        return True
    if not a.line or not b.line:
        return False
    outer, inner = sorted((a, b), key=lambda f: (f.line, -(f.end_line or f.line)))
    if (inner.end_line or inner.line) > (outer.end_line or outer.line):
        return False
    lines = normalized(outer.evidence).splitlines()
    offset = inner.line - outer.line
    width = (inner.end_line or inner.line) - inner.line + 1
    return (
        bool(inner.evidence.strip())
        and len(lines) == (outer.end_line or outer.line) - outer.line + 1
        and normalized("\n".join(lines[offset : offset + width])) == normalized(inner.evidence)
    )


def _pr_duplicate(a, b):
    if "scan" in (a.source, b.source) or not _pr_evidence_matches(a, b):
        return False
    if equivalent_security(a, b):
        return True
    if a.source == b.source:
        return a.line == b.line and _same_title(a, b) and a.evidence == b.evidence
    if _same_title(a, b):
        return True
    # Legacy, unlocated short labels from different passes can describe the
    # same statement. Never use this fallback for verified claims or decisions.
    return (
        a.quote == b.quote == "none"
        and bool(a.line)
        and a.line == b.line
        and a.category == b.category == "security"
        and len(a.evidence) >= _SHORT_QUOTE
        and a.evidence == b.evidence
        and max(len(_ordered_title(a)), len(_ordered_title(b))) <= 2
        and not (a.follow or b.follow)
    )


def matches_finding(a, b, *, allow_missing=False):
    """Group duplicate reports within a review, without granting a decision."""
    if a.file != b.file:
        return False
    if hasattr(a, "source"):
        if a.follow and b.follow:
            # A tie is flagged before the ordinary and security passes merge.
            # Only their fresh, undecided copies may share a single warning.
            # Carried rows have a revision even when no choice was made.
            return (
                all(
                    item.match_ambiguous
                    and item.follow == "unclear"
                    and not (
                        item.since or item.edited or item.ticked or item.declined or item.verdict
                    )
                    for item in (a, b)
                )
                and normalized(a.evidence) == normalized(b.evidence)
                and consent_matches(a, b)
            )
        if a.follow or b.follow:
            # A carried finding can acquire the source of its first duplicate.
            # The same anchored claim still matches additional context from
            # that pass, provided the stronger consent rule is satisfied.
            old, new = (a, b) if a.follow else (b, a)
            return consent_matches(old, new)
        return _pr_duplicate(a, b)
    if equivalent_security(a, b):
        return True
    if a.fingerprint != b.fingerprint:
        return False
    if a.key or b.key or a.requirement_id or b.requirement_id:
        return True
    if not compatible_sites(a, b, nearby=30) or (_security_pair(a, b) and not _same_title(a, b)):
        return False
    if not (a.evidence and b.evidence):
        if allow_missing:
            return True
        return not a.evidence and not b.evidence and a.line == b.line
    one, two = sorted((_code(a.evidence), _code(b.evidence)), key=len)
    return one == two or (len(one) >= 8 and one in two)


def same_source(old, new, *, target=None):
    """Determine recurrence separately from grouping and user decisions."""
    if hasattr(old, "source"):
        if "scan" in (old.source, new.source) or not _pr_evidence_matches(old, new):
            return False
        one, two = sorted((old.evidence, new.evidence), key=len)
        if _same_title(old, new):
            return True
        if _security_pair(old, new):
            return equivalent_security(old, new)
        # Non-security prose can be paraphrased in a follow-up. This never
        # authorizes carrying an edited draft or a declined decision.
        return (
            len(one) >= _SHORT_QUOTE
            and one in two
            and difflib.SequenceMatcher(None, _code(old.title), _code(new.title)).ratio() >= 0.6
        )
    if old.file != new.file or old.fingerprint != new.fingerprint:
        return False
    if old.key or new.key:
        return bool(old.key and old.key == new.key)
    if old.requirement_id or new.requirement_id:
        return bool(old.requirement_id and old.requirement_id == new.requirement_id)
    if _security_pair(old, new) and not _same_title(old, new):
        return False
    if target is None:
        target = old.line or old.reported_line
    if target != (new.line or new.reported_line):
        return False
    if old.verified or new.verified:
        if not (old.verified and new.verified and old.line and new.line and old.side == new.side):
            return False
        if (old.end_line or old.line) - old.line != (new.end_line or new.line) - new.line:
            return False
    return bool(old.evidence) and normalized(old.evidence) == normalized(new.evidence)


def _decision_source(item):
    """Recover a declined quote only for comparison with the original audit tree."""
    if item.status == "parked" and item.audit_quote and item.line and not item.evidence:
        return replace(
            item,
            evidence=item.audit_quote,
            side="after",
            end_line=item.line + len(normalized(item.audit_quote).splitlines()) - 1,
        )
    return item


def consent_matches(old, new, moves=None):
    """Carrying a user's decision needs stronger proof than grouping reports."""
    if hasattr(old, "source"):
        # The previous quote has already been relocated on the new snapshot.
        # An expanded quote may add context after the same anchored line.
        if not (
            old.verified
            and new.verified
            and old.line
            and old.line == new.line
            and old.title.casefold() == new.title.casefold()
            and same_source(old, new)
        ):
            return False
        one, two = sorted((normalized(old.evidence), normalized(new.evidence)), key=len)
        return bool(one) and (one == two or two.startswith(one + "\n"))
    if old.file != new.file or old.fingerprint != new.fingerprint:
        return False
    if SEVERITY_ORDER.index(_severity(new.severity)) < SEVERITY_ORDER.index(
        _severity(old.severity)
    ):
        return False
    if old.key or new.key:
        return bool(old.key and old.key == new.key)
    if old.title.casefold() != new.title.casefold():
        return False
    if new.category == "security" and old.category != "security":
        return False
    old = _decision_source(old)
    line = old.line or old.reported_line
    if moves and old.id in moves and moves[old.id] is None:
        return False
    if not old.evidence:
        # An unquoted audit item can acquire evidence at the exact declined line.
        return line == (new.line or new.reported_line) and (
            (old.status == "parked" and bool(line) and not new.verified) or not new.evidence
        )
    return same_source(old, new, target=(moves or {}).get(old.id, line))


def _same_owner(before, after, start, shifted, first, span):
    """Compare all declarations intersecting the quote, including a header after a comment."""
    longer = before if len(before) > len(after) else after
    offset = abs(shifted - start)

    def owners(rows, line):
        tree = ast.parse("\n".join(rows))
        # AST positions are one-based and inclusive. The quote start is zero-based.
        last_line = line + span
        result = []
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            first_line = min((d.lineno for d in node.decorator_list), default=node.lineno)
            if first_line > last_line or node.end_lineno < line + 1:
                continue
            index = node.lineno - 1
            # Compare declaration positions in the shorter snapshot too. A
            # newly inserted declaration can have the same name and header.
            if rows is longer and index >= first:
                index = -1 if index < first + offset else index - offset
            # Compare the enclosing code without line numbers or comments.
            # A removed decorator or guard can change who reaches the quote.
            result.append((index, ast.dump(node)))
        # Module-level guards also govern code inside a declaration. Include
        # preceding executable statements and any surrounding control flow,
        # without tying consent to the bodies of unrelated declarations.
        declarations = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        prefix = [
            ast.dump(node)
            for node in tree.body
            if node.lineno <= last_line and not isinstance(node, declarations)
        ]
        return prefix, result

    try:
        return owners(before, start) == owners(after, shifted)
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return False


def _decision_line(item, old, new):
    """Return the proven location in a changed file. Never guess from a line number."""
    if not old or not new:
        return None
    if not item.line or not item.evidence or item.side == "before":
        return None
    before, after = old.splitlines(), new.splitlines()
    start = item.line - 1
    quote = normalized(item.evidence)
    span = len(quote.splitlines())
    end = start + span
    block = before[start:end]
    if not block or normalized("\n".join(block)) != quote:
        return None
    # A new copy can occupy the old line while the original moves down.
    if any(sum(line.strip() == block[0].strip() for line in rows) != 1 for rows in (before, after)):
        return None
    if before[:end] == after[:end]:
        return item.line if _same_owner(before, after, start, start, end, span) else None
    shifted = start + len(after) - len(before)
    if shifted < 0 or shifted == start or before[start:] != after[shifted:]:
        return None
    # An inserted function header immediately above the quote can give the
    # same text a different owner. Keep the preceding source anchor as well.
    if start and shifted and before[start - 1] != after[shifted - 1]:
        return None
    # Require a single insertion or deletion above the unchanged block.
    shorter, longer = sorted((before, after), key=len)
    offset = len(longer) - len(shorter)
    first = next((i for i, row in enumerate(shorter) if longer[i] != row), len(shorter))
    if first > min(start, shifted) or shorter[first:] != longer[first + offset :]:
        return None
    if not _same_owner(before, after, start, shifted, first, span):
        return None
    return shifted + 1


def decision_moves(state, tracker, tree):
    """Map checked decisions to a proven line, or None to prohibit reuse."""
    from .loop_changes import TrackingError

    lookups = {}
    versions = {}
    moves = {}
    for item in state.ledger.values():
        if item.status == "accepted":
            source = item.consent_tree
        elif state.audit and item.opened == 1 and item.status == "parked":
            source = state.audit_tree
        else:
            continue
        if item.key or source == tree:
            continue
        moves[item.id] = None
        if not source:
            continue
        try:
            if not item.file.endswith((".py", ".pyi", ".pyw")):
                # Even a blank line can terminate a shell continuation.
                # Compare original file versions, not normalized or redacted text.
                for key in (source, tree):
                    if key not in versions:
                        versions[key] = tracker.snapshot_text_versions(key)
                original = versions[source].get(item.file)
                if original is not None and original == versions[tree].get(item.file):
                    moves.pop(item.id)
                continue
            for key in (source, tree):
                if key not in lookups:
                    lookups[key] = tracker.snapshot_text(key)
            old, new = (lookups[key](item.file) for key in (source, tree))
        except (TrackingError, OSError, ValueError):
            continue
        if old and old == new:
            moves.pop(item.id)
        else:
            moves[item.id] = _decision_line(_decision_source(item), old, new)
    return moves


def review_context(state, tracker, tree):
    """Recheck prior proof at its exact span before allowing it into another round."""
    from .loop_changes import TrackingError

    stale = set()
    lookup = None
    for item in state.ledger.values():
        # A previous-status decision can reopen a fixed finding without a
        # new quote. Expiration applies only if it actually becomes active.
        if (
            item.status not in ("open", "disputed", "parked", "fixed")
            or not item.verified
            or item.key
        ):
            continue
        # Before-side evidence is tied to the immutable baseline. An audit
        # may have a different baseline, so do not promote it into current code.
        if item.side == "before" or not item.line:
            stale.add(item.id)
            continue
        try:
            if lookup is None:
                lookup = tracker.snapshot_text(tree)
            text = lookup(item.file)
        except (TrackingError, OSError, ValueError):
            text = None
        if not text or locate(item.evidence, text, item.line) != (
            item.line,
            item.end_line or item.line,
        ):
            stale.add(item.id)
    return dict(moves=decision_moves(state, tracker, tree), stale=stale)


def reconcile(kept, other, *, prefer_specific=False):
    """Merge one already matched pair without replacing user decisions or IDs.

    A quote and its verified location travel together. Neither model priority
    nor the order in which the reports arrived determines which proof wins.
    """

    def rank(item):
        return SEVERITY_ORDER.index(_severity(item.severity))

    def proof(item):
        # A broad quote must not become a bridge between disjoint sites.
        width = 0
        if prefer_specific and item.verified and item.line and item.end_line:
            width = max(0, item.end_line - item.line)
        return (
            item.verified,
            -width,
            item.category == "security",
            bool(item.evidence),
            -rank(item),
        )

    incoming = proof(other) > proof(kept)
    if rank(other) < rank(kept):
        kept.severity = other.severity
    if other.category == "security":
        kept.category = "security"
    if incoming:
        kept.evidence, kept.side = other.evidence, other.side
        kept.line, kept.end_line = other.line, other.end_line
        if prefer_specific and hasattr(kept, "reported_line"):
            kept.reported_line = other.reported_line
    return incoming


def locate(quote: str, text: str, line: int | None) -> tuple[int, int] | None:
    """Match complete source lines, tolerating only outer indentation and CRLF."""
    quote = normalized(quote)
    if not quote:
        return None
    rows = text.replace("\r\n", "\n").split("\n")
    parts = quote.split("\n")
    nearest = None
    for index, row in enumerate(rows):
        if row.strip() != parts[0].strip():
            continue
        if len(parts) > 1 and "\n".join(rows[index : index + len(parts)]).strip() != quote:
            continue
        number = index + 1
        if nearest is None or (line and abs(number - line) < abs(nearest - line)):
            nearest = number
        if not line or number >= line:
            break
    if nearest is None or (
        len(_code(quote)) < _SHORT_QUOTE and not (line and abs(nearest - line) <= _NEAR)
    ):
        return None
    return nearest, nearest + len(parts) - 1
