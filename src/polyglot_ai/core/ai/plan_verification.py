"""Step-local evidence from dispatched tools only, independent of model history."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import PurePosixPath
import re
import shlex
import subprocess
from typing import Literal

from polyglot_ai.core.ai.models import Message, ToolCall
from polyglot_ai.core.ai.plan_models import PlanStep
from polyglot_ai.core.ai.tool_results import exit_code
from polyglot_ai.core.review import execution_checks as checks
from polyglot_ai.core.review import verification_adapters as adapters

_KEY = os.urandom(32)
# Only these command forms are inferred from prose. Execution identity,
# target breadth and container scope come from the shared check parser.
# Keep the entire launch in both the failed operation and an announcement.
# Locate shell words only. Let test_scope and its env_command parser handle
# nested env wrappers, their options, unsets and the final selector values.
_QUOTED = r"""'[^'\n]*'|"(?:\\.|[^"\\\n])*\""""
_LAUNCH_WORD = rf"""(?:\\.|{_QUOTED}|[^\s'"\x60\\])+"""
_ENGINE_WORD = r"(?:docker|podman)(?:-compose)?"
_CONTAINER_LEAD = (
    rf"(?:\w+=(?:{_LAUNCH_WORD})?\s+)*"
    rf"(?:(?:/(?:usr/)?bin/)?env\s+"
    rf"(?:(?!(?:and|then|{_ENGINE_WORD})\s){_LAUNCH_WORD}\s+)*)?"
    rf"{_ENGINE_WORD}\s+(?=(?:compose|exec|run)\b|-)"
    rf"(?:(?!(?:and|then)\b){_LAUNCH_WORD}\s+)*?"
)
# A runner may be written with the folder it lives in (.venv/bin/pytest,
# ./vendor/bin/phpunit). The folder is part of the command's first word.
_RUNNER_FOLDER = r"(?:(?:~|[\w.@+-]+)?/(?:[\w.@+-]+/)*)?"
_RUNNER = (
    rf"(?P<command>(?:{_CONTAINER_LEAD})?(?:{_RUNNER_FOLDER}python3? -m )?"
    rf"{_RUNNER_FOLDER}{adapters.RUNNER_PATTERN})"
)
_TEST_REQUEST = re.compile(
    r"(?i)^\s*(?:run|execute|rerun)\s+(?:the\s+)?(?:full |entire |all |unit |integration |regression |frontend |backend )*`?"
    rf"(?:tests?\b|suite\b|{_RUNNER})"
)


_INTRO = re.compile(r"(?i)\b(?:with|using|via)\s+`?")
_NAMED = re.compile(_RUNNER, re.I)
_NEXT = re.compile(
    r"(?i)(?:,\s*(?:(?:and(?:\s+then)?|then)\s+)?|\s+(?:and(?:\s+then)?|then)\s+)"
    r"(?:(?:run|rerun|execute)\s+)?`?"
)


# One reading of shell words for requests, locations and retry descriptions:
# a quoted or backslash-escaped stretch is part of its argument, never prose.
_WORD = re.compile(rf"""(?:\\.|{_QUOTED}|[^\s'"\\])+""")
# Apostrophes in contractions such as "I'll" cannot open an argument.
_PROTECTED = re.compile(rf"\\.|(?!(?<=\w)'(?=\w))(?:{_QUOTED})")
_CLAUSE_WORDS = frozenset("and then before after locally in on for to with from using".split())


# "inside the web container" says where a command runs. It is never an argument.
_CONTAINER_PREFIX = r"(?i)\b(?:inside|within|in|from|use|using)\s+(?:(?:the|a|an)\s+)?"
_ENGINE = r"(?:(?:docker|podman)(?:[ -]compose)?|compose)"
_PLACE_NAME = r"(`[^`\n]+`|[\w./-]+)"
_PLACE_END = r"(?=[.,;:!?]*(?:\s|$))"
# Each form of the phrase, most specific first. Group 1 is the service's name.
_CONTAINER_FORMS = tuple(
    re.compile(_CONTAINER_PREFIX + form)
    for form in (
        # "the frontend container", "the Docker Compose frontend service"
        rf"(?:{_ENGINE}\s+)?{_PLACE_NAME}\s+(?:{_ENGINE}\s+)?(?:container|service)\b",
        # "Docker Compose service frontend", "the container named web"
        rf"(?:{_ENGINE}\s+)?(?:container|service)\s+(?:(?:named|called)\s+)?{_PLACE_NAME}{_PLACE_END}",
        rf"(?:{_ENGINE}\s+)?(?:container|service)\b()",
        rf"{_ENGINE}\b()",
    )
)
_PLACE_FILLER = frozenset(
    "docker podman compose docker-compose podman-compose container service named called "
    "a an the and then or for with using before after to on in from "
    # After "in the container", these say when or how, not which service.
    "instead now again first next later too also here there locally directly afterwards "
    "this that time once today".split()
)


def _container_place(outside, start=0, *, anchored=False):
    """Find a container phrase: (where it starts, where its service name is or None)."""
    best = None
    for form in _CONTAINER_FORMS:
        found = form.match(outside, start) if anchored else form.search(outside, start)
        if not found or (best and found.start() >= best[0]):
            continue
        name = found[1].strip("`.,;:!?").casefold()
        if found[1] and name in _PLACE_FILLER:
            # "in docker container" names no service. A later form reads it.
            continue
        best = (found.start(), found.start(1) if found[1] else None)
    return best


_LOCATION = re.compile(r"(?i)\b(?:in|from)\s+(?:the\s+)?(?=(`[^`]+`|[\w./-]))")
# An unnamed retry still says where: "I'll retry in frontend".
_RETRY_PLACE = re.compile(
    r"(?i)\b(?:retry|rerun|re-run|run|try|execute)"
    r"(?:\s+(?:it|them|this|that|these|again|the|all|tests?|checks?|suite))*\s+(?=(?:in|from|inside|within)\s)"
)
# Words after "in" that say how, not where.
_MANNER = frozenset(
    "parallel sequence series order turn isolation band batches background full detail "
    "case total general addition watch debug verbose a an the it this that".split()
)


def _outside_quotes(text):
    # A non-space mask keeps the separator's leading whitespace from eating
    # the quoted selector just before it. Preserve offsets into the original.
    return _PROTECTED.sub(lambda m: "_" * len(m[0]), text)


def _named_runners(text):
    """Check runner starts outside quotes but parse their arguments verbatim."""
    outside = _outside_quotes(text)
    for match in re.finditer(rf"(?i)(?<![\w./-]){_RUNNER}", text):
        if outside[match.start()] != "_":
            yield match


def _argument(raw):
    """One shell word's value, without sentence punctuation that follows it."""
    if raw != ".":
        # Punctuation inside quotes or after a backslash belongs to the value.
        while raw[-1:] in (".", ",", ";") and raw[-2:-1] != "\\":
            if raw.endswith("/..."):  # Go package wildcard before the sentence's full stop.
                break
            raw = raw[:-1]
    try:
        return shlex.split(raw)
    except ValueError:
        return None


def _maven_list_comma(outside, runner, separator):
    """A comma inside one Maven selector is part of its argument."""
    return bool(
        separator[0] == ","
        and PurePosixPath(runner[2].lower()).name in {"mvn", "mvnw"}
        and re.search(
            r"(?:^|\s)(?:(?:-pl|--projects)\s+|-Dtest=)\S+$",
            outside[runner.end() : separator.start()],
        )
    )


def recovery_boundary(text):
    """Separate a recovery proposal from a list of requested test commands."""
    outside = _outside_quotes(text)
    for match in re.finditer(
        r"(?i)\b(?:but|however|instead|so|then)\b|(?<!\.)[.!]\s+|(?<=/\.\.\.)\.\s+", outside
    ):
        if match[0].lower() == "then":
            tail = re.match(r"(?i)\s+(?:(?:run|rerun|execute)\s+)?`?", outside[match.end() :])
            if tail and _NAMED.match(text, match.end() + tail.end()):
                continue
        return match
    return None


def _command_words(text, start):
    """The shell words of a command written in prose, up to where the sentence resumes."""
    tail = text[start:].split("`", 1)[0].split("\n", 1)[0]
    # A period attached to the runner ends a sentence. A separate dot is
    # an actual path argument, so inspect it before stripping whitespace.
    if re.match(r"^\.(?:\s|$)", tail):
        tail = ""
    # A quote that never closes makes the arguments before it unreadable.
    # Past the end of the command it is only an apostrophe in the sentence.
    outside = _outside_quotes(tail)
    # A backticked service name follows the cut. Look for the phrase in full.
    rest = _outside_quotes(text[start:].split("\n", 1)[0])
    stray = re.search(r"""['"]""", outside)
    words = []
    for token in _WORD.finditer(tail):
        raw = token[0]
        if raw in (",", ";") or raw.casefold() in _CLAUSE_WORDS:
            break
        if _container_place(rest, token.start(), anchored=True):
            break
        if stray and stray.start() < token.end():
            return None
        value = _argument(raw)
        if value is None:
            return None
        words.extend(value)
        if raw.endswith((",", ";")):
            break
    else:
        if stray:
            return None
    return words


def _request(text, match):
    """Read bare targets and selector values together, preserving quoted expressions."""
    # Java options and package script names live in the case-preserving argument tail.
    runner = match[2].lower()
    lead = text[match.start("command") : match.start(2)]
    try:
        launch = shlex.split(lead)
    except ValueError:
        return None
    if launch and not lead[-1].isspace():
        # The runner's own folder, kept in the case it was written in.
        runner = launch.pop() + runner
    words = _command_words(text, match.end())
    if words is None:
        return None
    return shlex.join([*launch, *runner.split(), *words])


def exact_run(command):
    """Whether a command is a browser or functional run, matched only by itself.

    These have no coverage fingerprint. Completion and recovery both ask for
    the same command in the same place, through ``exact_meets``.
    """
    return bool(checks.exact_scope(command)) and not checks.test_scope(command)


def exact_meets(
    scope,
    *,
    command=None,
    components=(),
    directory=None,
    full=False,
    require_container=False,
    retry=False,
):
    """The one rule for what a browser or functional run satisfies.

    ``scope`` is the ``exact_scope`` of a run, which a record carries only
    when its output proved the result. A check must match the required
    command, its environment, the project location and that evidence:

    * Without ``command`` it may stand for a generic "run tests" in the
      place asked for. Never for a full suite or a runner named by the request.
    * With ``command`` it must be that command: every argument, environment
      binding and launcher option. With no place given it must also be the
      same launch from the project root. A place given with a bare command
      (a folder or a container) is decided by the shared location rules.
    """
    if not scope or full:
        return False
    if command is not None:
        wanted = checks.exact_scope(command)
        if not checks.matches_exact_command(scope, wanted):
            return False
        placed = directory or components or require_container
        if wanted["container"] or not placed:
            if (scope["container"], scope["directory"]) != (
                wanted["container"],
                wanted["directory"],
            ):
                return False
            if not placed:
                return True
            # The full launch already bound the selected project. Independently
            # check the service or folder named alongside it.
            scope = dict(scope, project="")
        if not (directory or components) and scope["directory"] != wanted["directory"]:
            # "In Docker" names no folder: the project root still holds.
            return False
    # Where it ran is all that is left to decide. The command is whole for
    # what it is, so the rule for filtered coverage runs does not apply.
    return checks.matches_test_scope(
        dict(scope, full=True, coverage=adapters.Coverage.FULL.value),
        components=components,
        directory=directory,
        require_container=require_container,
        retry=retry,
    )


def _unproven(command, place=""):
    where = f"as asked ({place[:120]})" if place else "in the project root"
    return (
        f"This step requires {command[:80]} to pass {where} with a result in "
        "its output: a passed count, or the PASS lines of a smoke script."
    )


_ANNOUNCED = re.compile(
    r"(?i)\b(?:run|re-?run(?:ning)?|retry(?:ing)?|execute|use|try)\s+(`?)(?=\S)"
)
_RETRY_INTENT = re.compile(
    r"(?i)\b(?:I(?:'ll|’ll| will| am going to)\s+(?:retry|re-?run|try again)|"
    r"retrying|re-?running)\b"
)
# Words that may follow a command in a sentence without being its arguments.
_TRAILING_PROSE = frozenset(
    "instead now again first next later too also here there afterwards once today".split()
)


def _announced_exact_runs(followup):
    """Browser and functional commands a retry says it will run, with their place.

    Every argument written is part of the command. Only a known closing
    word of the sentence ("... test instead") may be left out, and never
    from a command written between backticks.
    """
    outside = _outside_quotes(followup)
    empty = dict(components=set(), directory=None, full=False)
    for said in _ANNOUNCED.finditer(outside):
        words = _command_words(followup, said.end())
        if not words:
            continue
        # A place given before the command ("I'll use the web container to
        # run ...") holds unless the sentence names another after it.
        before = _announced_place(followup[: said.start()], empty)
        readings = []
        while words:
            command = shlex.join(words)
            if exact_run(command):
                tail = followup[said.end() :]
                for word in words:
                    tail = tail.split(word, 1)[-1]
                where = _announced_place(tail, before)
                where.pop("full")
                readings.append((command, where))
            if said[1] or words[-1].casefold() not in _TRAILING_PROSE:
                break
            words = words[:-1]
        if readings:
            yield readings


def allows_standalone_retry(prose, prepare):
    """A resumed turn can announce a retry without restating the failure."""
    intent = _RETRY_INTENT.search(_outside_quotes(prose))
    announcement = prose[intent.start() :] if intent else prose
    # Decide whether the assistant promised a specific test before classifying
    # any calls as unrelated. Otherwise a different runner can disappear here.
    named = any(_named_runners(announcement)) or any(_announced_exact_runs(announcement))
    if named and (intent or _ANNOUNCED.search(_outside_quotes(announcement))):
        mode = "named" if intent else "pending_named"
    else:
        mode = "announced" if intent else "implicit" if prose.strip() else "silent"
    scopes = prepare(mode)
    if scopes is None:  # No recovery, e.g. reading files or running a separate check.
        return True
    if not scopes:
        return False
    if not announcement.strip():
        return True
    if named:
        item = dict(_NO_PLACE, require_container=False)
        return _names_proposed_runs(announcement, [(scope, [item]) for scope in scopes])
    where = _announced_place(announcement, _NO_PLACE)
    return all(
        exact_meets(scope, **where)
        if scope.get("exact")
        else checks.matches_test_scope(scope, inherit_location=True, **where)
        for scope in scopes
    )


def retry_commands(
    calls,
    root,
    *,
    step=None,
    mode: Literal[
        "fallback", "announced", "named", "pending_named", "implicit", "silent"
    ] = "fallback",
    snapshots=None,
):
    """Prepare a recovery batch. None means ordinary work, [] means a conflict."""
    pending = (
        [c for c in step.checks if not c["passed"] and c.get("kind") == "test"] if step else []
    )
    implicit = mode in ("implicit", "silent")
    if (implicit or mode == "pending_named") and not pending:
        return None
    batch = [(i, call, checks.prepare_check(call, root)) for i, call in enumerate(calls)]
    if mode in ("announced", "implicit", "silent"):
        tests = [
            entry for entry in batch if _is_test_command(entry[2].effective or entry[2].command)
        ]
        if not tests:
            return None
        if implicit:
            # Ordinary file reads and editing tools stay available while fixing a failure.
            batch = tests
    scopes = []
    for index, call, prepared in batch:
        command = prepared.effective
        if not command or prepared.compose_project == checks.UNKNOWN_PROJECT:
            return []
        directory = json.loads(call.arguments).get("workdir") or "."
        foreign = prepared.foreign
        scope = checks.test_scope(command, directory, config=prepared.config, foreign=foreign)
        if not scope and (exact := checks.exact_scope(command, directory, foreign=foreign)):
            # Matched by command and place only, never by coverage.
            scope = dict(exact, exact=True)
        if not scope:
            return []
        if step is not None:
            candidate = checks.retry_candidate(prepared, directory, scope)
            _equivalence(step, candidate, prepared, directory, root)
            related = [
                old
                for old in pending
                if old.get("tool") == candidate["tool"] or checks.can_retry(candidate, old)
            ]
            if implicit and not related:
                continue
            if mode == "silent" and any(
                checks.separate_diagnostic(candidate, old) for old in related
            ):
                # An additional selector in the same place can inform a fix.
                # It cannot settle the original failed command.
                if snapshots is not None:
                    snapshots[index] = prepared
                continue
            if not _step_allows_retry(step, candidate, pending, related):
                return []
            if snapshots is not None:
                snapshots[index] = prepared
            # A shortened report can omit a project already bound by this
            # same saved launch. Keep the full container fingerprint when
            # checking the reported command and announced destination.
            if any(
                old.get("identity") == candidate["identity"] and checks.can_retry(candidate, old)
                for old in pending
            ):
                scope = dict(scope, project="", saved_launch=True)
        # Kept beside the fingerprints only for this turn's comparison with
        # the builder's own description. Retry scopes are never saved.
        scopes.append(dict(scope, launched=command))
    return scopes if scopes or not implicit else None


def _step_allows_retry(step, candidate, pending, related):
    """Allow progress on one obligation. Only outstanding() can declare completion."""
    verification = step.verification and _is_test_command(step.verification)
    verifies = verification and _matches_verification(step, candidate)
    retry = any(checks.can_retry(candidate, old) for old in pending)
    # A generic title cannot turn a redirected retry into an independent
    # test. Only a separately required command can justify another run.
    if any(old.get("identity") == candidate["identity"] for old in pending) and not retry:
        return False
    independent = verifies and not any(_matches_verification(step, old) for old in related)
    scope = candidate.get("test_scope") or candidate["exact_scope"]
    # Locations belong to individual clauses, regardless of which field
    # supplied them. A candidate may advance any one of those clauses.
    obligations = list(_step_requirements(step))
    if any(item is None for _, item in obligations):
        return False
    relevant = [
        item
        for _, item in obligations
        if not item["command"] or _same_test_runner(scope, item["command"])
    ]
    # "Run tests" in one field must not dilute a location in another.
    # Multiple named destinations are alternatives for one attempt, while
    # completion still requires evidence for each of them.
    placed = [
        item
        for item in relevant
        if item["directory"] or item["require_container"] or item["components"]
    ]
    matching = [item for item in relevant if _matches_requirement(candidate, item)]
    if placed and not verifies and not any(item in matching for item in placed):
        if not retry or not any(
            _matches_requirement(candidate, dict(item, command=None, full=False)) for item in placed
        ):
            return False
    # A targeted retry can address a failure without covering the full suite.
    if relevant and not (matching or verifies or retry):
        return False
    named = [item for item in matching if item["command"]]
    if pending:
        return (
            retry
            or independent
            or any(not any(_matches_requirement(old, item) for old in related) for item in named)
        )
    if verification:
        return verifies or bool(named)
    return bool(matching) or not obligations


def _same_test_runner(scope, command):
    requested = checks.test_scope(command) or checks.exact_scope(command)
    return requested and requested["runner"] == scope["runner"]


def _matches_requirement(record, item):
    return checks.matches_test_scope(record.get("test_scope"), **item) or exact_meets(
        record.get("exact_scope"), **item
    )


def _qualifiers(tail, inherited):
    """Read location and component constraints within one runner's clause."""
    directory = inherited["directory"]
    components = set(inherited["components"])
    # Words inside a quoted selector ("sign in form") are arguments. Find the
    # qualifier outside quotes, then read its own value from the real text.
    outside = _outside_quotes(tail)
    place = _container_place(outside)
    location = None if place else _LOCATION.search(outside)
    start = place[1] if place else location.start(1) if location else None
    if start is not None:
        if tail[start] == "`":
            name = tail[start + 1 : tail.index("`", start + 1)]
        else:
            # The same word reader as the command, so "front end". is one name.
            name = "".join(_argument(_WORD.match(tail, start)[0]) or [])
        if name.casefold() not in {"docker", "container", "service", "a", "the", ""}:
            directory = name
    if component := re.search(r"(?i)\bfor (?:the )?([\w-]+)", outside):
        components.add(component[1])
    return dict(
        components=components,
        directory=directory,
        full=inherited["full"],
        require_container=bool(place or inherited.get("require_container")),
    )


# Arbitrary project scopes (billing, search, etc.) must not
# disappear behind a generic "tests passed" statement.
def _retry_scopes(value):
    words = re.findall(r"[a-z][\w.-]*", value.casefold().replace(".", " "))
    return set(words) - set(
        "run rerun validate the a all tests test checks testing specs spec for of in on locally "
        "local host docker container passed pass succeeded ran successfully failed failures "
        "errors pytest phpunit pest jest vitest playwright npm".split()
    )


def _requirements(text, match, fallback=()):
    """Use identical runner clauses for recovery and final verification."""
    start = match.end() if match else 0
    outside = _outside_quotes(text)
    first = _NEXT.search(outside, start)
    end = first.start() if first else len(text)
    intro = None
    if match and not match["command"]:
        intro = _INTRO.search(text, start, end)
        if intro:
            match = _NAMED.match(text, intro.end())
            if not match:
                return []
    prefix = (
        text[: intro.start()]
        if intro
        else text[: match.start("command")]
        if match and match["command"]
        else text[:end]
    )
    common = dict(
        components=set(
            re.findall(
                r"(?i)\b(?:frontend|backend|integration|unit|e2e)\b",
                text[:start] if intro else prefix,
            )
        ),
        directory=None,
        full=bool(re.search(r"(?i)\b(?:full|entire|all|suite)\b", prefix)),
    )
    requirements = []
    if not match or not match["command"]:
        generic = _qualifiers(text[start:end], common)
        if not generic["components"] and not generic["directory"]:
            words = _retry_scopes(prefix) if fallback is None else fallback
            generic["components"].update(set(words) - {"full", "entire", "suite"})
        requirements.append(dict(command=None, **generic))
        if not first or not match:
            return requirements
        # A complete generic instruction owns its qualifiers. Only a shared
        # introduction ("tests in api with ...") qualifies the runner list.
        common = dict(components=set(), directory=None, full=False)
    if intro:
        # A location before "with" applies to the whole list. Each runner
        # may supply a more specific location in its own clause.
        common = _qualifiers(text[start : intro.start()], common)

    # Match each named runner separately. Never turn a partial list of
    # successes into evidence for the whole request.
    runners = []
    if re.search(r"(?i)\s(?:or|[+&]|&&)\s", outside[match.end() :]):
        return []
    current = match if match["command"] else None
    for separator in _NEXT.finditer(outside, match.end()):
        # Keep real clause separators, including a comma after the last module.
        if current and _maven_list_comma(outside, current, separator):
            continue
        if current:
            runners.append((current, separator.start()))
        current = _NAMED.match(text, separator.end())
        if not current:
            # Skip only this action. Later clauses can still name required
            # runners, and unknown list entries still require clarification.
            if not re.match(
                r"(?i)(?:report|summarize|fix|verify|confirm|require)\b", text[separator.end() :]
            ):
                return []
    if current:
        runners.append((current, len(text)))
    for runner, end in runners:
        command = _request(text[:end], runner)
        if not command or not checks.test_scope(command):
            return []
        qualifiers = _qualifiers(text[runner.end() : end], common)
        requirements.append(dict(command=command, **qualifiers))
    return requirements


def matches_retry_report(operation, followup, matched=None):
    """A named retry can describe just the clauses covered by the proposed tools."""
    if matched is None and _retry_scopes(operation) != _retry_scopes(followup):
        return False
    for labels in (adapters.RUNNER_LABELS, r"frontend|backend", r"unit|integration|e2e"):
        pattern = rf"\b(?:{labels})\b"
        expected = set(re.findall(pattern, operation.casefold()))
        reported = set(re.findall(pattern, followup.casefold()))
        if not expected or not reported:
            continue
        if matched is None:
            if reported != expected:
                return False
        elif not reported.issubset(re.findall(pattern, matched.casefold())):
            return False
    return True


_DURATION = re.compile(r"(?i)\d+(?:\.\d+)?(?:ms|s|secs?|seconds?|m|mins?|minutes?|h|hrs?|hours?)?")


def _announced_place(lead, empty):
    """Where a retry says it will run, read the same way on every recovery path.

    ``lead`` is prose around a command, never the command's own arguments,
    so "inside" and "within" mean "in". A quoted name is always a folder.
    Otherwise words that say how, and amounts of time, are not places.
    """
    text = re.sub(r"(?i)\b(?:inside|within)(?=\s)", "in", lead)
    text = re.sub(r"(?i)\btry(?=\s+(?:the\s+)?[\w.-]+\s+(?:container|service)\b)", "use", text)
    where = _qualifiers(text, empty)
    name = where["directory"]
    if name and f"`{name}`" not in text:
        if name.casefold() in _MANNER or _DURATION.fullmatch(name):
            where["directory"] = None
    return where


def _names_proposed_runs(followup, proposed):
    """Every command the builder names must be one of the tools it proposed.

    The named script, its selectors and its location are compared with what
    each tool call would really run, not with the wording of the request.
    ``proposed`` pairs each tool's scope with the requirements it covers.
    """
    outside = _outside_quotes(followup)
    empty = dict(components=set(), directory=None, full=False)
    runners = list(_named_runners(followup))
    # A shared lead-in ("in the web container with ...") belongs to the
    # runners that follow, just as it does for a step's requirements.
    lead = followup[: runners[0].start()] if runners else followup
    common = _announced_place(lead, empty)
    # Browser and functional runs are matched by exact command, both ways.
    exact = list(_announced_exact_runs(followup))
    exact_calls = {index for index, (scope, _) in enumerate(proposed) if scope.get("exact")}
    claimed = set()

    def announced(index, command, where):
        scope, covered = proposed[index]
        if where["directory"] or where["components"] or where["require_container"]:
            return exact_meets(scope, command=command, **where)
        # A bare inner command can inherit the unchanged saved launch.
        # Explicitly announcing a launch still requires the complete match.
        if scope.get("saved_launch") and (wanted := checks.exact_scope(command)):
            if not wanted["container"]:
                return checks.matches_exact_command(scope, wanted)
        # A place left out is the one the request gave, as for a named runner.
        return exact_meets(scope, command=command) or any(
            (item["directory"] or item["require_container"])
            and exact_meets(scope, **dict(item, command=command))
            for item in covered
        )

    for readings in exact:
        found = {index for index in exact_calls if any(announced(index, *r) for r in readings)}
        if not found:
            return False
        claimed.update(found)
    if claimed != exact_calls:
        return False
    proposed = [pair for index, pair in enumerate(proposed) if index not in exact_calls]
    if exact and not proposed and not runners:
        return True
    if exact and not runners:
        # Calls left over were not announced.
        return False
    if not runners and common["require_container"]:
        if not common["directory"] and not common["components"]:
            # The original request already checked the service and workdir.
            return all(scope["container"] for scope, _ in proposed)
        return all(
            checks.matches_test_scope(scope, inherit_location=True, **common)
            for scope, _ in proposed
        )
    if not runners:
        # "I'll retry in frontend" names no runner but does name a place.
        # Every proposed call has to be there, not only one of them.
        said = _RETRY_PLACE.search(outside)
        where = _announced_place(followup[said.end() :], empty) if said else None
        if where and not where["directory"]:
            where = None
        if where:
            where.pop("full")
            return all(
                checks.matches_test_scope(scope, inherit_location=True, **where)
                for scope, _ in proposed
            )
        return True
    accounted_for = set()
    for match in runners:
        end = len(followup)
        for separator in _NEXT.finditer(outside, match.end()):
            if not _maven_list_comma(outside, match, separator):
                end = separator.start()
                break
        clause = followup[:end]
        command = _request(clause, match)
        if not command or not checks.test_scope(command):
            return False
        # Keep the literal reading. Only a bare, unquoted runner followed
        # by "again" can also mean a repeat. Never strip a selector value,
        # quoted argument, or a word from a step's required command.
        readings = [command]
        if (
            not followup[: match.start()].endswith("`")
            and re.fullmatch(
                r"(?i)\s+again[.!]?(?:\s+(?:in|inside|within|from)\s+.+)?\s*", clause[match.end() :]
            )
            and (bare := _request(clause[: match.end()], match))
            and checks.test_scope(bare)
        ):
            readings.append(bare)
        where = _qualifiers(followup[match.end() : end], common)
        where.pop("full")

        def named_run(scope, covered):
            # "I'll run npm test" after "npm test in frontend" means there:
            # a place left out is the one the request gave for this tool.
            places = [where]
            if where["directory"] is None and not where["components"]:
                places = [
                    dict(
                        components=item["components"],
                        directory=item["directory"],
                        require_container=where["require_container"]
                        or item.get("require_container", False),
                    )
                    for item in covered
                ]
            return any(
                # The proposed tool already matched a requirement. If both
                # texts omit the directory, don't invent a root constraint.
                checks.matches_test_scope(scope, command=reading, inherit_location=True, **place)
                for place in places
                for reading in readings
            )

        matches = {
            index for index, (scope, covered) in enumerate(proposed) if named_run(scope, covered)
        }
        if not matches:
            return False
        accounted_for.update(matches)
    # A matching call cannot vouch for a second, unannounced destination.
    return len(accounted_for) == len(proposed)


_OPERATION_PROSE = re.compile(
    r"(?i)\s+(?:locally|here|directly|right now|at the moment|on (?:the|my|this) (?:host|machine))$"
)


def exact_operation(operation):
    """``(command, place)`` when a failed operation is one browser or functional command.

    Read by the parser a step title uses, so the selectors, environment and
    place of the command that failed are known to the retry that follows.
    """
    text = re.sub(
        r"(?i)^(?:run|rerun|re-run|execute|validate)\s+", "", (operation or "").strip(" ,.")
    )
    while (shorter := _OPERATION_PROSE.sub("", text)) != text:
        text = shorter
    literal = _literal_command("run " + text)
    if not literal or not exact_run(literal[0]):
        return None
    command, where = literal
    return command, {key: where[key] for key in ("components", "directory", "require_container")}


def _matches_exact_retry(command, where, commands, followup):
    """A retry of one exact command runs that command: same selectors, same environment.

    A bare host command may move to an announced local service. An
    existing launch or named place stays binding across announcements.
    """
    wanted = checks.exact_scope(command)
    for scope in commands:
        # Execution identity: the runner, its arguments and its environment.
        if not scope.get("exact") or not checks.matches_exact_command(scope, wanted):
            return False
        # Check the original location before the follow-up gets a chance
        # to name a different one. Project options alone omit the engine,
        # launch type and service, and can even match a host command.
        if wanted["container"] or any(where.values()):
            if not exact_meets(scope, command=command, retry=True, **where):
                return False
        elif not checks.matches_project(scope, wanted):
            return False
    # Announcement consistency: naming another runner is another plan.
    if any(_named_runners(followup)):
        return False
    item = dict(where, command=None, full=False)
    if any(_announced_exact_runs(followup)):
        return _names_proposed_runs(followup, [(scope, [item]) for scope in commands])
    said = _announced_place(followup, _NO_PLACE)
    if said["directory"] or said["require_container"]:
        where = {key: said[key] for key in ("components", "directory", "require_container")}
    return all(exact_meets(scope, command=command, **where) for scope in commands)


def matches_retry(operation, commands, scopes=None, *, followup=""):
    if not commands:
        return False
    if literal := exact_operation(operation):
        return _matches_exact_retry(*literal, commands, followup)
    match = _TEST_REQUEST.match(operation) or next(_named_runners(operation), None)
    requirements = _requirements(operation, match, scopes)
    # A retry may perform one requested suite at a time. Completion below
    # still requires evidence for every suite.
    matched = []
    proposed = []
    for scope in commands:
        if scope.get("exact"):
            # A browser run can meet a request that names no runner, in the
            # place it names, and only when the retry announces that command.
            covered = [item for item in requirements if exact_meets(scope, retry=True, **item)]
        else:
            covered = [
                item
                for item in requirements
                if checks.matches_test_scope(scope, retry=True, **item)
            ]
        if not covered:
            return False
        # A selected project only reaches here if the original operation
        # already identified it. The announcement must still match its service.
        proposed.append((dict(scope, project="") if scope.get("project") else scope, covered))
        for item in covered:
            matched.extend([item["command"] or "", item["directory"] or "", *item["components"]])
        # A generic request ("tests in backend") names no runner. The tool
        # that covers it does, so the builder may call it by that name.
        matched.append(scope.get("launched", ""))
    if not _names_proposed_runs(followup, proposed):
        return False
    return matches_retry_report(operation, followup, " ".join(matched))


async def _fingerprint(root):
    from polyglot_ai.core.review.loop_changes import ChangeTracker, TrackingError

    try:
        return await asyncio.to_thread(ChangeTracker.project_snapshot, root, _KEY)
    except (OSError, TrackingError, subprocess.SubprocessError) as error:
        raise RuntimeError(
            "Could not verify the current project files. Retry this step."
        ) from error


async def before_check(call, root):
    prepared = checks.prepare_check(call, root)
    snapshot = await _fingerprint(root) if root and prepared.command else None
    return snapshot, prepared


def _changed(before, after):
    return {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}


async def finish_check(step, root, before, record):
    """Only accept reports generated during the observed successful test itself."""
    if not before or not record or not record["passed"]:
        return
    from .plan_parser import valid_output

    previous, entries, untracked = before
    current, files, now_untracked = await _fingerprint(root)
    if all(not c["passed"] or c.get("tree") == previous for c in step.checks):
        step.changed_paths.clear()
    if previous == current:
        return
    changed = _changed(entries, files)
    outputs = {"report.txt", "junit.xml", "coverage.xml", ".coverage", "lcov.info"}
    outputs.update(name for name in step.verification_outputs if valid_output(name))
    planned = {str(PurePosixPath(name)) for name in step.files_affected}
    generated = {
        name
        for name in changed
        if record["kind"] == "test"
        and name in outputs
        and name not in planned
        and name in files
        and (
            (
                untracked is None
                and now_untracked is None
                and (name not in entries or name in step.verification_outputs)
            )
            or (
                untracked is not None
                and now_untracked is not None
                and name in now_untracked
                and (name not in entries or name in untracked)
            )
        )
    }
    if changed - generated:
        step.changed_paths = sorted(changed - generated)[:5]
        return
    # Rebase only results verified on the identical inputs immediately before
    # this run. Later edits to these reports remain visible to refresh().
    for check in step.checks:
        if check.get("passed") and check.get("tree") == previous:
            check["tree"] = current


async def refresh(step, root):
    """Compare with the files each check actually started on, including across Resume."""
    if not root or not any(c["passed"] for c in step.checks):
        return
    current, _, _ = await _fingerprint(root)
    for check in step.checks:
        if check.get("tree") != current:
            check["passed"] = False


def _equivalence(step, record, prepared, directory, root):
    """Resolve generated verification aliases identically before and after dispatch."""
    if step.verification_mode != "equivalent":
        return
    actual = adapters.requirement(prepared.command, root)
    if directory == ".":
        record["equivalent_requirement"] = actual
        if prepared.config.selection:
            record["selected_requirement"] = adapters.requirement(
                prepared.command, root, selection=prepared.config.selection
            )
    elif actual and step.verification:
        # A generated npm --prefix command may run directly in its package.
        required = checks.test_scope(step.verification)
        if (
            required
            and required.get("relocated")
            and checks.equivalent_test(record.get("test_scope"), required)
        ):
            record["equivalent_requirement"] = adapters.requirement(step.verification)


def _matches_verification(step, record):
    """Match identity only. Completion separately requires a successful result."""
    command = step.verification
    if exact_run(command):
        return exact_meets(record.get("exact_scope"), command=command)
    if checks._check_identity(".", command) in (
        record["identity"],
        record.get("command_identity"),
        record.get("original_identity"),
    ):
        return True
    if step.verification_mode != "equivalent":
        return False
    equivalent = adapters.requirement(command)
    return bool(
        equivalent
        and equivalent in (record.get("equivalent_requirement"), record.get("selected_requirement"))
        and adapters.satisfies_execution(record.get("test_scope"), checks.test_scope(command))
    )


def observe(
    step: PlanStep, call: ToolCall, result: str, root, before=None, *, prepared=None
) -> dict | None:
    if call.function_name in {
        "file_write",
        "file_patch",
        "file_delete",
        "dir_delete",
        "dir_create",
    }:
        # A pass before an edit cannot verify the edited files.
        for check in step.checks:
            check["passed"] = False
        return
    if call.function_name != "shell_exec":
        return
    if prepared is None:
        prepared = checks.prepare_check(call, root)
    records = checks.checks_run(
        [Message("assistant", tool_calls=[call]), Message("tool", result, tool_call_id=call.id)],
        root=root,
        resolved={call.id: prepared},
    )
    if not records and not root:
        # Without a project snapshot we cannot rule out a shell edit.
        for check in step.checks:
            check["passed"] = False
    for record in records:
        record["tree"] = before[0] if before else None
        if record["passed"]:
            directory = json.loads(call.arguments).get("workdir") or "."
            _equivalence(step, record, prepared, directory, root)
        record.pop("output", None)
        if exit_code(result) != 0:
            record["passed"] = False
    step.checks = checks.combine_checks([*step.checks, *records])
    return records[-1] if records else None


_LITERAL = re.compile(r"(?is)^\s*(?:run|execute|rerun)\s+(?=\S)")
_LITERAL_PLACE = re.compile(r"(?i)\s+(?:in|inside|within|from)\s+(?=\S)")
_NO_PLACE = dict(components=set(), directory=None, full=False)


def _is_test_command(command):
    """Whether the shared parser reads a command as a test, browser or functional run."""
    try:
        if not shlex.split(command) or not checks.is_check(command):
            return False
    except ValueError:
        return False
    return checks._describe_check(command)[1] == "test" or bool(checks.exact_scope(command))


def _literal_command(text):
    """``(command, place)`` for a step that is one literal command, else ``None``.

    The command and where it runs are read apart, the same way whether or
    not the command is between backticks: "Run `npx playwright test` in the
    frontend container" and the same words without backticks ask for one
    thing. The place is read by the reader recovery uses.
    """
    match = _LITERAL.match(text or "")
    if not match:
        return None
    rest = text[match.end() :].strip()
    if rest.startswith("`"):
        command, quoted, tail = rest[1:].partition("`")
        if not quoted or not _is_test_command(command.strip()):
            return None
        return command.strip(), _announced_place(tail, _NO_PLACE)
    if "\n" in rest:
        return None
    rest = re.sub(r"[.!]\s*$", "", rest)
    # A place closes the sentence. Prefer the reading that names one.
    outside = _outside_quotes(rest)
    for said in reversed(list(_LITERAL_PLACE.finditer(outside))):
        command, tail = rest[: said.start()].strip(), rest[said.start() :]
        where = _announced_place(tail, _NO_PLACE)
        if (where["directory"] or where["require_container"]) and _is_test_command(command):
            return command, where
    if "`" not in rest and _is_test_command(rest):
        return rest, dict(_NO_PLACE, require_container=False)
    return None


def is_test_request(text: str) -> bool:
    """Recognize Plan's test instructions even when coverage needs clarification."""
    return bool(_TEST_REQUEST.match(text) or _literal_command(text))


def request_prose(text: str) -> str:
    """Hide quoted arguments and inline commands when looking for another instruction."""
    return re.sub(r"\x60[^\x60\n]*\x60", "_", _outside_quotes(text))


def normalize_request(text: str) -> str:
    """Collapse prose whitespace without rewriting a quoted selector."""
    return re.sub(
        rf"(?:{_PROTECTED.pattern})|\s+",
        lambda m: " " if m[0].isspace() else m[0],
        text.strip(),
    )


def _step_requirements(step):
    """One collection of prose obligations for preflight and completion.

    Keep the source for diagnostics. None denotes an ambiguous instruction.
    The explicit verification field retains its exact/equivalent policy.
    """
    for text in (step.title, step.description):
        if match := _TEST_REQUEST.match(text):
            for item in _requirements(text, match) or [None]:
                yield text, item
        elif literal := _literal_command(text):
            command, where = literal
            yield text, dict(where, command=command, full=False)


def outstanding(step: PlanStep) -> str:
    pending = [item["command"] for item in step.checks if not item["passed"]]
    if pending:
        detail = ""
        if any(
            not c["passed"] and c.get("compose_project") == checks.UNKNOWN_PROJECT
            for c in step.checks
        ):
            detail += (
                ". Compose project unknown. Start a fresh check with an explicit project name."
            )
        if step.changed_paths:
            detail += ". Files changed during verification: " + json.dumps(step.changed_paths)[:500]
        goals = sorted({goal for item in step.checks for goal in item.get("failed_goals", [])})
        if goals:
            detail += ". Still needs explicit PASS for " + ", ".join(goals)
        return "Checks still need a successful rerun: " + ", ".join(pending[:5]) + detail
    if step.verification and not any(_matches_verification(step, c) for c in step.checks):
        if exact_run(step.verification):
            return _unproven(step.verification)
        return "Required verification has not passed in the project root: " + step.verification
    for text, required in _step_requirements(step):
        if required is None:
            return "Unclear test coverage. Specify each runner in a separate step: " + text[:120]
        if any(_matches_requirement(c, required) for c in step.checks):
            continue
        command = required["command"]
        if command and exact_run(command):
            placed = (
                required["directory"] or required["components"] or required["require_container"]
            )
            return _unproven(command, text if placed else "")
        return f"This step requires a successful {command or 'test'} run covering {text[:120]}."
    return ""
