"""Runner summaries shared by verification and tool-round progress tracking."""

import re

_TOTAL = re.compile(
    r"(?im)^[ \t]*(?:Tests?:[ \t]*)?(?:\d+ (?:passed|skipped),[ \t]*)*"
    r"[1-9]\d{0,8} (?:failed|errors?|failures?)(?:[ \t]*,.*|[ \t]+\([^)]*\))?[ \t\r]*$"
)
_STRUCTURED = re.compile(r"(?im)^[ \t]*(?:FAILED \([^\n)]*\)|Tests:\s*\d+,.*)[ \t\r]*$")


# Only a whole summary can override a wrapper's exit status. Parse each
# category independently, since errors can follow deselections or xfails.
_ITEM = r"\d{1,9} (?:failed|passed|errors?|skipped|warnings?|deselected|xfailed|xpassed|reruns?)"
_PYTEST = re.compile(
    rf"(?im)^[ \t]*(?:=+[ \t]+)?(?P<counts>{_ITEM}(?:, +{_ITEM})*)"
    r"(?: +in +\d+(?:\.\d+)?s(?: +\([\d:]+\))?)?(?: +=+)?[ \t\r]*$"
)


def _counts(row):
    return [(int(n), label) for n, label in re.findall(r"(\d+) (\w+)", row["counts"].lower())]


def pytest_empty(output: str) -> bool:
    """Require at least one executed test across all reported suites."""
    empty = False
    for row in _PYTEST.finditer(output):
        for count, label in _counts(row):
            if count and label in {"passed", "failed", "error", "errors", "xfailed", "xpassed"}:
                return False
            if count and label in {"skipped", "deselected"}:
                empty = True
    return empty


def _failure_summary(row):
    failures = sum(n for n, label in _counts(row) if label in {"failed", "error", "errors"})
    return f"{failures} failed" if failures else row[0]


def failure_count(output: str, *, progress=False) -> int:
    """Read the last failure summary, including errors alongside assertions."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", output)
    text = _PYTEST.sub(_failure_summary, text)
    if progress:
        # Progress may also use incomplete summaries as hints.
        text = re.sub(r"(?m)^=+ +| +in [\d.]+s\b.*$| +=+$", "", text)
    count = position = 0
    for row in _TOTAL.finditer(text):
        position = row.end()
        count = sum(
            int(n) for n in re.findall(r"\b(\d{1,9}) (?:failed|errors?|failures?)\b", row[0], re.I)
        )
    for row in _STRUCTURED.finditer(text, position):
        counts = re.findall(r"\b(?:failures|errors)[:=] *(\d{1,9})\b", row[0], re.I)
        if failures := sum(map(int, counts)):
            count = failures
    return count
