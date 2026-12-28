"""Is an agent run still getting somewhere? Decides when the loop pauses.

The loop used to pause at a fixed number of tool rounds (50 by default)
however well the run was going, and after the same call three rounds in
a row even when its result was changing (tests run after each fix:
12 failures, then 5, then 1). Both stopped good work and asked the user
to press Continue.

Now:

* Every ``checkpoint`` rounds the run is looked at. If enough of the
  recent rounds did something it had not done before, it carries on.
  If they mostly repeated earlier work, it pauses.
* ``ceiling`` is the hard limit on rounds for one message, so a run can
  never go on (and spend) without end.
* A round counts as a repeat only when its calls *and* their results are
  the equivalent after ignoring timing and retry noise. After a few the model is told to change
  approach; a few more and the run pauses.

Results are compared by hash, so nothing here keeps tool output.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from dataclasses import dataclass, field

from polyglot_ai.core.ai import tool_results
from polyglot_ai.core.ai.test_results import failure_count

#: Rounds of the same calls with the same results before the model is
#: told that repeating them will not change anything.
NUDGE_AFTER = 3
#: ... and before the run pauses.
PAUSE_AFTER = 5

NUDGE = (
    "\n\n[Polyglot AI: for {n} rounds in a row these calls "
    "returned equivalent results. Repeating them will not change anything. "
    "Try a different approach, or stop and say what is blocking you.]"
)


def _digest(text: str | None) -> str:
    return hashlib.sha256((text or "").encode("utf-8", "replace")).hexdigest()


def _arguments(text: str | None) -> str:
    """The arguments as values: spacing and key order don't make a new call."""
    try:
        return json.dumps(json.loads(text or "{}"), sort_keys=True)
    except (ValueError, RecursionError):
        return text or ""


# Normalize operational noise, never the contents of files or test counts.
_VOLATILE = re.compile(
    r"\b(?:\d{4}-\d\d-\d\d[T ])?\d\d:\d\d:\d\d(?:\.\d+)?Z?"
    r"|\b\d+(?:\.\d+)?\s*(?:ms|s|secs?|seconds?|minutes?|mins?)\b"
    r"|\b\d+(?:\.\d+)?%|\b(?:progress|attempt|retry)\s*[:#]?\s*\d+(?:/\d+)?",
    re.I,
)


_TEST_WORD = re.compile(
    r"pytest(?:-\d[\d.]*)?|py\.test|unittest|nose2|tox|nox|jest|mocha|vitest|ctest|rspec|phpunit"
    r"|(?:--)?test|check|verify|smoke|e2e|(?:test|check|smoke|e2e):[\w:-]+"
    # A project's own script: run_tests.py, smoke_test.py, e2e_v2.js.
    r"|(?:[\w-]+[_-])?(?:tests?|smoke|e2e)(?:[_-]?v?\d+)?\.(?:sh|py|js|mjs|ts)"
)


def _names_a_test(words: list[str], depth: int = 0) -> bool:
    for word in words:
        if _TEST_WORD.fullmatch(word.strip("();&|").rsplit("/", 1)[-1]):
            return True
        if depth < 3 and re.search(r"\s", word):
            # The command inside ``sh -c "pytest -q"``.
            try:
                inner = shlex.split(word)
            except ValueError:
                continue
            if _names_a_test(inner, depth + 1):
                return True
    return False


def _test_run(arguments: str) -> bool:
    """Identify test invocations for progress hints only, never for permissions."""
    try:
        args = json.loads(arguments or "{}")
        command = args.get("command") if isinstance(args, dict) else None
        if not command:
            return True  # Older records can lack the command.
        words = shlex.split(command) if isinstance(command, str) else []
    except (ValueError, RecursionError):
        return False
    return _names_a_test(words)


@dataclass
class RunProgress:
    """The rounds of one agent run, and what they achieved."""

    checkpoint: int
    ceiling: int
    rounds: int = 0
    resumed: bool = False
    #: Rounds in a row with the same calls and the same results.
    repeats: int = 0
    next_check: int = 0
    #: How many times the run carried on past a checkpoint by itself.
    extended: int = 0
    _last: tuple | None = None
    _seen: set = field(default_factory=set)
    _new_since_check: int = 0
    _since_check: int = 0

    _best_failures: dict[tuple, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.ceiling = max(1, int(self.ceiling))
        self.checkpoint = min(self.ceiling, max(1, int(self.checkpoint)))
        self.next_check = self.checkpoint

    def record(self, calls: list[tuple[str, str, str | None]]) -> None:
        """One finished round: each call's name, arguments and result."""
        items = []
        new = False
        for name, args, result in calls:
            key = (name, _digest(_arguments(args)))
            text = result if result is not None else ""
            failed = tool_results.failed(text)
            # Only use a failure count to measure improvement on a failed run.
            # Successful reads of logs and reports can contain the same words.
            count = (
                failure_count(text, progress=True)
                if name == "shell_exec" and failed and _test_run(args)
                else 0
            )
            if name == "shell_exec" or failed:
                text = _VOLATILE.sub("<variable>", text)
            item = (*key, failed, _digest(text))
            items.append(item)
            if count:
                previous = self._best_failures.get(key)
                if previous is not None and count < previous:
                    new = True
                self._best_failures[key] = min(previous, count) if previous else count
            elif not failed and result is not None and item not in self._seen:
                new = True
            self._seen.add(item)
        fingerprint = tuple(items)
        self.repeats = self.repeats + 1 if fingerprint and fingerprint == self._last else 1
        self._last = fingerprint
        self.rounds += 1
        self._since_check += 1
        self._new_since_check += int(new)

    @property
    def stuck(self) -> bool:
        return self.repeats >= PAUSE_AFTER

    @property
    def needs_nudge(self) -> bool:
        return NUDGE_AFTER <= self.repeats < PAUSE_AFTER

    def nudge(self) -> str:
        return NUDGE.format(n=self.repeats)

    @property
    def at_ceiling(self) -> bool:
        return self.rounds >= self.ceiling

    @property
    def at_checkpoint(self) -> bool:
        return self.rounds >= self.next_check

    @property
    def productive(self) -> bool:
        """At least half the rounds since the last check did something new."""
        return self._since_check > 0 and self._new_since_check * 2 >= self._since_check

    def carry_on(self) -> None:
        """Past a checkpoint by itself: start counting towards the next."""
        self.extended += 1
        self.next_check = min(self.ceiling, self.rounds + self.checkpoint)
        self._since_check = self._new_since_check = 0
