"""Runner summaries shared by verification and tool-round progress tracking."""

import re

_TOTAL = re.compile(
    r"(?im)^[ \t]*(?:Tests?:[ \t]*)?(?:\d+ (?:passed|skipped),[ \t]*)*"
    r"[1-9]\d{0,8} (?:failed|errors?|failures?)(?:[ \t]*,.*|[ \t]+\([^)]*\))?[ \t\r]*$"
)
_STRUCTURED = re.compile(r"(?im)^[ \t]*(?:FAILED \([^\n)]*\)|Tests:\s*\d+,.*)[ \t\r]*$")


def failure_count(output: str, *, progress=False) -> int:
    """Read the last failure summary, including errors alongside assertions."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", output)
    if progress:
        # Timing and pytest's banner are hints, not authoritative exit evidence.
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
