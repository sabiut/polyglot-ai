"""Local, editable scope for a follow-up that refers to earlier suggestions."""

import re
import unicodedata

from polyglot_ai.core.security import redact_secrets_in_content

_VERB = r"\b(?:implement|apply|add|fix|address|make|build|do|complete|resolve)\b"
#: Names what was said before, however far from the verb.
_REFERENCE = re.compile(
    _VERB
    + r".{0,160}?\b(?:(?:your|the above|these|those|earlier|previous) (?:suggestions|recommendations)|"
    r"(?:you|we) (?:found|mentioned|listed|outlined|suggested|recommended|proposed))\b|"
    + _VERB
    + r"(?: all)?(?: of)?(?: the)? (?:suggestions|recommendations)\b",
    re.I,
)
#: "All issues" can also be what a new page shows, so only right after the verb.
_NEAR = re.compile(
    _VERB + r"(?: (?!and\b|a\b|an\b)[\w'’-]+){0,2}? "
    r"(?:"
    r"(?:suggested|recommended|proposed|these|those|above|earlier|previous|remaining|"
    r"\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|both|all)"
    r" (?:improvement features|changes?|features?|fixes|improvements?|issues?|requirements?|findings?|gaps?|problems?)|"
    r"(?:the above|above|them|these|those)(?: all)?(?=$|[.!?,;]| (?:and|then|with|including|as well)))\b",
    re.I,
)
_ACTION = re.compile(
    r"^(?:(?:please|also|and|can you|could you|make sure (?:to|you))\s+)*"
    r"(?:add|set|configure|implement|include|support|handle|remove|prevent|ensure|require|preserve|"
    r"validate|update|create|write|cover|test|document|change|disable|enable|allow|"
    r"do not|don['’]t|never|avoid|keep|fix(?! it anyway\b))\s+\S",
    re.I,
)
_RESULTS = re.compile(
    r"^(?:tests? (?:run|ran|passed|results?|executed)|checks?(?: run| passed| results?)?|"
    r"validation|verification|test results|summary|completed(?: work)?|what (?:changed|I did)|"
    r"next steps|results)(?:\s*[:·—-].*)?$",
    re.I,
)


#: Answers to a question, not work: "allow it", "keep going", "don't worry about that".
_NOT_WORK = re.compile(
    r"^(?:(?:please|also|and|yes|no|ok|okay)[\s,.]+)*(?:"
    r"allow (?:it|that|this|them|all|everything)\b.*|"
    r"\w+ (?:it|that|this|them|these|those|both|all)(?: (?:please|now|then|too|anyway|again|for me))*|"
    r"keep (?:going|trying|at it|it up|working)\b.*|"
    r"(?:do not|don['’]t|never) (?:worry|bother|mind|stop|know|think|care|understand)\b.*|"
    r"(?:test|check|update|change|document|cover|build)s? (?:has |have |is |are |was |were )?"
    r"(?:fail|pass|error|broke|crash|succeed|work|r[au]n)\w*\b.*)[\s.!]*$",
    re.I,
)
#: A pasted error or log line says what happened, not what to do.
_ERROR = re.compile(
    r"^(?:[\w.]*(?:Error|Exception|Warning)\b|Traceback\b|(?:error|fatal|warning|FAILED|E)\b\s*[: ])"
)
_MODAL = re.compile(
    r"\b(?:must|shall|should) (?:also )?(?!be (?:fine|ok|okay|good|enough|there|possible)\b)\w+",
    re.I,
)
_IDS = r"R[1-9][0-9]{0,5}(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+)R[1-9][0-9]{0,5})*"


def named_ids(verbs: str, line: str) -> list[int]:
    """Row positions in "drop R1 and R3". Empty when the line says anything else."""
    match = re.fullmatch(rf"(?:please\s+)?(?:{verbs})\s+({_IDS})[.!]?", line.strip(), re.I)
    return [int(n) - 1 for n in re.findall(r"\d+", match[1])] if match else []


def meant_a_change(answer: str) -> bool:
    """It names a requirement to drop, replace or accept, understood or not."""
    return "?" not in answer and bool(
        re.search(
            r"^\s*(?:please\s+)?(?:drop|withdraw|skip|cancel|replace|accept)\b.*\bR[1-9]",
            answer,
            re.I | re.M,
        )
    )


def additions(answer: str) -> list[str]:
    """Only explicit requests for work. Keep decisions and attachment bodies out."""
    items = []
    for line in answer.split("\n\n--- ", 1)[0].splitlines():
        line = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", line).strip()
        if re.match(
            r"^(?:should|shall|must|what|when|why|how|where|would|can we|could we)\b", line, re.I
        ):
            continue
        if _NOT_WORK.match(line) or _ERROR.match(line):
            continue
        if _ACTION.match(line) or _MODAL.search(line):
            items.append(line)
    return items


def amendment(answer: str, rows: list[dict]) -> tuple[int, str] | None:
    """Only an explicit command naming one exact requirement can retire it."""
    if "?" in answer or re.search(r"\b(?:if|unless|maybe|perhaps)\b", answer, re.I):
        return None
    match = re.fullmatch(
        r"(?:please\s+)?(?:replace\s+(.+?)\s+with\s+(.+)|"
        r"(?:drop|withdraw|skip|cancel)\s+([^.\n]+?)(?:[.]\s+(.+?)\s+instead)?)"
        r"[.!]?",
        answer.strip(),
        re.I,
    )
    if not match:
        return None
    target = (match[1] or match[3]).strip()
    replacement = (match[2] or match[4] or "").strip().rstrip(".!")
    if match[1] and not replacement:
        return None
    if re.fullmatch(r"R[1-9][0-9]{0,5}", target, re.I):
        index = int(target[1:]) - 1
        return (index, replacement) if index < len(rows) else None

    def label(value):
        # Allow "limit requests" to be named as "the request limit".
        value = re.sub(r"^(?:add )?(?:the|an?)\s+", "", value.strip().rstrip(".!").casefold())
        if limit := re.fullmatch(r"limit ([a-z]+)", value):
            noun = limit[1]
            if noun.endswith("ies"):
                noun = noun[:-3] + "y"
            elif noun.endswith("s") and not noun.endswith("ss"):
                noun = noun[:-1]
            return noun + " limit"
        return value

    matches = [i for i, row in enumerate(rows) if label(row["text"]) == label(target)]
    return (matches[0], replacement) if len(matches) == 1 else None


_ITEM = re.compile(r"^(\s*)(?:#{1,5}\s+)?(?:[-*+•]|\d+[.)])\s+(?:\[[ xX]\]\s+)?(.+)")
MAX_ITEMS = 32
MAX_CHARS = 6000


def refers_back(task: str) -> bool:
    text = " ".join(task.split())
    if match := _REFERENCE.search(text):
        return not _own_list(task, text, match)
    match = _NEAR.search(text)
    if match and re.search(r"\b(?:them|these|those)$", match[0], re.I):
        if re.search(_VERB, text[: match.start()], re.I):
            return False  # "add tests and make them pass": the task's own things
    return bool(match) and not _own_list(task, text, match)


def _own_list(task: str, text: str, match) -> bool:
    """The task brings its own list, so nothing has to be looked up."""
    listed = sum(bool(_ITEM.match(line)) for line in task.splitlines())
    return bool(listed) or bool(re.match(r".{0,60}?:\s+\S", text[match.end() :]))


def checklist(text: str) -> list[str]:
    """One requirement per line. Do not silently truncate an approved list."""
    rows = {}
    for line in text.splitlines():
        item = line.strip()
        if item:
            rows.setdefault(unicodedata.normalize("NFC", item), item)
    if not rows or len(rows) > MAX_ITEMS or len(text) > MAX_CHARS:
        raise ValueError(f"Enter 1–{MAX_ITEMS} requirements in at most {MAX_CHARS} characters.")
    return list(rows.values())


def suggestions(messages, *, earlier=False) -> str:
    """Prefer the nearest list. Search farther only for explicit earlier references."""
    turns = 4 if earlier else 1
    for msg in reversed(messages[-64:]):
        if msg.role not in ("assistant", "user") or msg.origin == "app" or msg.tool_calls:
            continue
        text = (msg.content or "").split("\n\n--- ", 1)[0]
        if not text.strip():
            continue
        items = []
        results = False
        fence = ""
        indent = None
        # Text after a blank line belongs to its item under a heading, or if
        # the list goes on. Otherwise it closes the reply.
        headed = False
        later = []
        blank = False
        for line in text.splitlines():
            stripped = line.strip()
            if fence:
                if stripped.startswith(fence):
                    fence = ""
                continue
            if stripped.startswith((chr(96) * 3, "~~~")):
                fence = stripped[:3]
                continue
            if not stripped:
                blank = True
                continue
            heading = stripped.lstrip("#").strip().strip("*: ").strip()
            if _RESULTS.fullmatch(heading):
                results = True
                continue
            if (
                stripped.startswith("#")
                or stripped.startswith("**")
                and stripped.endswith(("**", "**:"))
            ):
                results = False
            if results:
                continue
            match = _ITEM.match(line)
            if match:
                if items and later:
                    items[-1] += " " + " ".join(later)
                later, blank = [], False
                depth = len(match[1])
                if indent is None or depth <= indent:
                    indent = depth
                    items.append(match[2].strip())
                    headed = stripped.startswith("#")
                else:
                    items[-1] += " " + match[2].strip()
            elif items and not stripped.startswith(("#", "|", ">", "---", "**")):
                if blank and not line[:1].isspace() and (not headed or stripped.endswith("?")):
                    later.append(stripped)
                elif later:
                    later.append(stripped)
                else:
                    items[-1] += " " + stripped
        if items:
            return redact_secrets_in_content("\n".join(items))
        if msg.role == "user":
            turns -= 1
            if turns == 0:
                break
    return ""
