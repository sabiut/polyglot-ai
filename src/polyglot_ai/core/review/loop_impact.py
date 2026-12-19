"""Where the code a loop changed is used: the reviewer's map of what could break.

A diff shows what changed, not who relies on it. A reviewer that has to
find the callers itself often doesn't, and a function whose behaviour
changed, or that was renamed or removed, breaks code the diff never
shows. So the app works the map out from the project's index and puts
it in the review request:

* definitions that were **removed or renamed** and are still referenced;
* definitions whose code **changed**, and where else their names appear;
* files that **import** the changed files;
* changed definitions that **no test** mentions.

It is a name match, in any language the index reads: precise for most
names, noisy for common ones (``get``, ``run``), which are counted and
not listed. The map says so itself, so the reviewer reads the places
that matter instead of trusting the list.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from polyglot_ai.core.context_files import may_enter_context, read_source
from polyglot_ai.core.indexer import _analyse

#: A declaration on one line of a diff, in the languages the index reads.
_DEF = re.compile(
    r"^(\s*)(?:export\s+(?:default\s+)?)?"
    r"(?:public\s+|private\s+|protected\s+|static\s+|abstract\s+|async\s+)*"
    r"(class|fn|function|func|interface|struct|def|trait|enum|type|const|let)\s+(\w+)"
)
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

#: Changed files, definitions and candidate files looked at, so a huge
#: change costs a bounded amount of reading.
MAX_FILES = 40
MAX_NAMES = 30
MAX_READS = 300
#: More files than this mention a name: it is too common to tell callers by name.
TOO_COMMON = 80
LINE_CHARS = 120
DEEP_EXCERPTS = 12


@dataclass
class _Patch:
    """What one file's diff says, by line."""

    touched: set[int] = field(default_factory=set)  # lines of the new file that changed
    removed: dict[str, str] = field(default_factory=dict)  # name → kind, from "-" lines
    added: set[str] = field(default_factory=set)


def _declared(line: str) -> tuple[str, str] | None:
    match = _DEF.match(line)
    if not match:
        return None
    indent, kind, name = match.groups()
    # An indented const/let/type is a local, not something others call.
    if kind in ("const", "let", "type") and indent:
        return None
    return name, kind


def _read_patch(patch: str) -> _Patch:
    found = _Patch()
    line_no, in_hunk = 0, False
    for line in patch.splitlines():
        header = _HUNK.match(line)
        if header:
            # A deleted file's hunk starts at line 0 of a file that isn't there.
            line_no, in_hunk = int(header.group(1)), True
            continue
        if not in_hunk or line.startswith("\\"):
            continue
        if line.startswith("+"):
            found.touched.add(line_no)
            declared = _declared(line[1:])
            if declared:
                found.added.add(declared[0])
            line_no += 1
        elif line.startswith("-"):
            found.touched.add(line_no)  # where the removed line used to be
            declared = _declared(line[1:])
            if declared:
                found.removed[declared[0]] = declared[1]
        else:
            line_no += 1
    return found


def _is_test(path: str) -> bool:
    lowered = path.lower()
    name = lowered.rsplit("/", 1)[-1]
    return (
        "/tests/" in "/" + lowered
        or "/test/" in "/" + lowered
        or "/__tests__/" in "/" + lowered
        or name.startswith("test_")
        or ".test." in name
        or ".spec." in name
        or name.endswith(("_test.py", "_test.go"))
    )


@dataclass
class _Uses:
    """Keep only the excerpts that can fit, even for generated files with many matches."""

    files: int = 0
    partial: bool = False
    matches: int = 0
    code: list[str] = field(default_factory=list)
    tests: list[str] = field(default_factory=list)

    def listed(self, limit: int) -> list[str]:
        if self.files > TOO_COMMON:
            return []
        keep = self.code[: limit - bool(self.tests)]
        keep += self.tests[: limit - len(keep)]
        if self.matches > len(keep):
            keep.append(f"  … and {self.matches - len(keep)} more")
        return keep


class _Project:
    """Reads project files once each, through the same rules as the AI's context."""

    def __init__(self, root: Path, index, excluded: frozenset[str]) -> None:
        self.excluded = excluded
        self.root, self.index = Path(root), index
        self._texts: dict[str, str | None] = {}
        self.reads = 0

    def text(self, rel: str) -> str | None:
        if rel in self.excluded:
            return None
        if rel not in self._texts:
            if self.reads >= MAX_READS:
                return None
            self.reads += 1
            self._texts[rel] = read_source(self.root / rel, self.root)
        return self._texts[rel]

    def uses(self, name: str, skip: str, also: set[str]) -> _Uses:
        """Return verified places, distinct matching files and whether the search was partial."""
        # Search indexed candidates first. Unindexed edits can introduce new callers,
        # but unrelated edits must neither count as uses nor crowd indexed callers out.
        indexed = set(self.index.files_with(name)) - {skip}
        candidates = sorted(indexed) + sorted(also - indexed - {skip})
        word = re.compile(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])")
        uses = _Uses()
        for rel in candidates:
            if rel in self.excluded:
                uses.partial |= _is_test(rel)
                continue
            if rel not in self._texts and self.reads >= MAX_READS:
                uses.partial = True
                continue  # already cached candidates are still available
            text = self.text(rel)
            if text is None:
                uses.partial |= _is_test(rel)
                continue
            if name not in text:
                continue
            samples = uses.tests if _is_test(rel) else uses.code
            matched = False
            for number, line in enumerate(text.splitlines(), 1):
                if word.search(line):
                    if not matched:
                        uses.files += 1
                        matched = True
                    if uses.files > TOO_COMMON:
                        break
                    uses.matches += 1
                    if len(samples) < DEEP_EXCERPTS:
                        excerpt = " ".join(line.split())[:LINE_CHARS]
                        samples.append(f"  {rel}:{number}: {excerpt}")
        return uses


def impact_map(
    root: Path, changes, index, *, deep: bool = False, excluded: frozenset[str] = frozenset()
) -> str:
    """The map for one round's ``changes``, or "" when there is nothing to show.

    ``index`` is the project's :class:`~polyglot_ai.core.indexer.ProjectIndexer`.
    """
    project = _Project(root, index, excluded)
    per_name = DEEP_EXCERPTS if deep else 6
    limit = 10_000 if deep else 6_000
    changed = {f.path for f in changes.files} | {f.old_path for f in changes.files if f.old_path}
    present = {f.path for f in changes.files if f.status != "deleted"}

    gone: list[tuple[str, str, str]] = []  # (name, kind, file)
    altered: list[tuple[str, str, int]] = []  # (name, file, line)
    imported: list[tuple[str, list[str]]] = []
    for change in changes.files[:MAX_FILES]:
        if change.path in excluded or change.old_path in excluded:
            continue
        patch = _read_patch(changes.patches.get(change.path, ""))
        text = project.text(change.path) if change.status != "deleted" else None
        symbols = _analyse(Path(change.path), text)[1] if text else []
        defined = {symbol[0] for symbol in symbols}
        for name, kind in patch.removed.items():
            if name not in patch.added and name not in defined and len(name) >= 3:
                gone.append((name, kind, change.path))
        if change.status == "modified":
            hit: dict[str, int] = {}
            for line in sorted(patch.touched):
                inside = [s for s in symbols if s[1] <= line <= (s[2] or s[1])]
                if inside:
                    name, start, _end = max(inside, key=lambda s: s[1])  # the innermost
                    if len(name) >= 3:
                        hit.setdefault(name, start)
            altered.extend((name, change.path, start) for name, start in hit.items())
        if change.status != "added":
            old = change.old_path or change.path
            users = [
                f
                for f in index.importers(old)
                if f not in changed
                and f not in excluded
                and may_enter_context(project.root / f, project.root)
            ]
            if users:
                imported.append((old, users))

    sections: list[str] = []
    incomplete = []
    lines = []
    for name, kind, path in gone[:MAX_NAMES]:
        uses = project.uses(name, "", present)
        places = uses.listed(per_name)
        if uses.partial:
            incomplete.append(name)
        if places:
            lines.append(f"- {kind} {name} (was in {path}): still named in {uses.files} file(s)")
            lines.extend(places)
        elif uses.files:
            lines.append(f"- {kind} {name} (was in {path}): the name appears in {uses.files} files")
    if lines:
        sections.append(
            "Removed or renamed, but the old name is still used (check each: a caller "
            "left behind is a bug):\n" + "\n".join(lines)
        )

    lines, untested = [], []
    for name, path, start in altered[:MAX_NAMES]:
        uses = project.uses(name, path, present)
        places = uses.listed(per_name)
        if uses.partial:
            incomplete.append(name)
        if not places:
            if uses.files:
                lines.append(
                    f"- {name} ({path}:{start}): the name appears in {uses.files} files, too "
                    "common to list; search for the calls that matter"
                )
            elif not uses.partial and not _is_test(path):
                untested.append(f"{name} ({path}:{start})")
            continue
        lines.append(f"- {name} ({path}:{start}): used in {uses.files} other file(s)")
        lines.extend(places)
        if not uses.partial and not _is_test(path) and not uses.tests:
            untested.append(f"{name} ({path}:{start})")
    if lines:
        sections.append(
            "Changed definitions, and where else their names appear (does each caller "
            "still get what it expects?):\n" + "\n".join(lines)
        )

    if imported:
        sections.append(
            "Files that import the changed files:\n"
            + "\n".join(
                f"- {path} ← " + ", ".join(users[:10]) + (" …" if len(users) > 10 else "")
                for path, users in imported[:MAX_FILES]
            )
        )
    if untested:
        sections.append(
            "Changed definitions that no test file names: " + ", ".join(untested[:MAX_NAMES])
        )
    if incomplete:
        sections.insert(
            0,
            "Incomplete search (read limit or unavailable test files). "
            "Caller counts are lower bounds. Missing test references are inconclusive for "
            + ", ".join(dict.fromkeys(incomplete)),
        )
    if not sections:
        return ""
    body = "\n\n".join(sections)
    if len(body) > limit:
        body = body[:limit].rsplit("\n", 1)[0] + "\n[… the rest of the map was left out to fit]"
    return (
        "Where the changed code is used, worked out by the app from the project's index. "
        "Names are matched as text, so a place listed is somewhere to look, not proof of a "
        "call, and a use built at run time is not found. Read the callers that could "
        "break before you approve.\n" + body
    )
