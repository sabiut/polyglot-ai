"""Inspect only named dotenv templates locally. Never return source text."""

import re
from pathlib import PurePosixPath

from polyglot_ai.core.security import find_secrets

MAX_BYTES = 128 * 1024
PASSED = "Local template validation passed"
#: Some values weren't recognised, but none could be a secret.
NOTED = PASSED + " with settings to check"
CHECK = "Local template validation needs inspection"

_PLACEHOLDER = re.compile(
    r"(?:change[-_]?me|replace[-_]?me|placeholder(?:[-_]value)?|"
    r"your[-_](?:api[-_])?(?:key|secret|secret[-_]key|password|token)(?:[-_]here)?|"
    r"<(?:password|secret|token|api[-_]key|replace[-_]me)>|"
    r"\$\{[a-z_][a-z0-9_]*\})",
    re.I | re.ASCII,
)
_SENSITIVE = re.compile(r"pass|pwd|secret|token|key|auth|credential|private|cookie|salt", re.I)
#: Short words that mean a secret only on their own: PIN, but not SPINNER.
_PRIVATE_WORD = re.compile(
    r"(?:^|_)(?:pw|pin|seed|mnemonic|phrase|login|sign|signing|signature|cert|certificate|"
    r"webhook|dsn|otp|hash)(?:_|$)",
    re.I,
)
_WORDS = r"[A-Za-z]{1,16}(?:[ ._/-][A-Za-z]{1,16}){0,3}"
#: What can't be a secret, under a name that doesn't suggest one.
_HARMLESS = re.compile(
    rf"[0-9]{{1,6}}(?:ms|s|m|h|d)?|[0-9]{{1,3}}(?:\.[0-9]{{1,3}}){{1,3}}|{_WORDS}|"
    rf"https?://{_WORDS}(?::[0-9]{{1,5}})?/?(?:{_WORDS})?/?|/{_WORDS}/?|[A-Za-z.]{{1,24}}@{_WORDS}"
)
_NAME = re.compile(r"[A-Z][A-Z0-9]{0,19}(?:_[A-Z0-9]{1,20})*|[a-z]{1,20}(?:_[a-z0-9]{1,20})*")
_LOCAL = re.compile(
    r"(?:https?://)?(?:\.?localhost|127(?:\.[0-9]{1,3}){3}|0\.0\.0\.0|\[?::1\]?|"
    r"db|postgres|backend|frontend|redis)(?::[0-9]{1,5})?/?",
    re.I,
)


def is_template(name: str) -> bool:
    # The local validator emits counts only. File tools still enforce hidden paths.
    return PurePosixPath(name).name in {".env.example", ".env.sample", ".env.template"}


def _ordinary(key: str, value: str) -> bool:
    if _SENSITIVE.search(key) or _PRIVATE_WORD.search(key):
        return False
    if key == "PORT" or key.endswith("_PORT"):
        return bool(re.fullmatch("[0-9]{1,5}", value)) and 0 < int(value) <= 65535
    if key == "HOST" or key.endswith("_HOST"):
        return value in {"localhost", "127.0.0.1", "0.0.0.0", "db", "postgres", "backend", "redis"}
    if key.endswith(("HOSTS", "ORIGINS")):
        return all(_LOCAL.fullmatch(part.strip()) for part in value.split(","))
    if key in {"DEBUG", "DJANGO_DEBUG", "APP_DEBUG", "USE_TLS", "USE_SSL"}:
        return value.lower() in {"true", "false", "0", "1", "yes", "no"}
    return key in {"POSTGRES_DB", "POSTGRES_USER", "DB_NAME", "DB_USER"} and bool(
        re.fullmatch("[a-zA-Z_][a-zA-Z_0-9-]{0,31}", value)
    )


def _could_be_secret(key: str, value: str) -> bool:
    if _SENSITIVE.search(f"{key} {value}") or _PRIVATE_WORD.search(key):
        return True
    return not all(_HARMLESS.fullmatch(part.strip()) for part in value.split(","))


def _is_name(key: str) -> bool:
    return bool(len(key) <= 60 and _NAME.fullmatch(key) and not any(find_secrets(key)))


def _names(keys: list[str]) -> str:
    """Settings by name. A line of a wrapped key can look like NAME=, so only real names show."""
    shown = [k if _is_name(k) else "(hidden name)" for k in keys[:8]]
    return ", ".join(shown) + (f" and {len(keys) - 8} more" if len(keys) > 8 else "")


def clean(summary: str) -> bool:
    """Every value was recognised."""
    return summary.startswith(PASSED) and not summary.startswith(NOTED)


def has_credential(summary: str) -> bool:
    return bool(re.search(r"suspected credentials [1-9]", summary))


def validate(data: bytes) -> str:
    if len(data) > MAX_BYTES or b"\0" in data:
        return CHECK + " (binary or too large)"
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return CHECK + " (unknown encoding)"
    seen = set()
    placeholders = ordinary = comments = malformed = 0
    unsure: list[str] = []  # could be a secret
    plain: list[str] = []  # not recognised, and nothing like one
    # Scan comments too. A provider-specific key always overrides an apparent placeholder.
    suspicious = {n for n, _, certain, _ in find_secrets(text) if certain}
    for raw in text.split("\n"):
        row = raw.strip()
        if not row or row.startswith("#"):
            if row.startswith("#") and any(find_secrets(row)):
                comments += 1
            continue
        match = re.fullmatch(r"(?:export[ \t]+)?([A-Za-z_][A-Za-z_0-9]*)[ \t]*=(.*)", row)
        if not match or match[1] in seen or match[2].strip() == "=":
            malformed += 1
            continue
        key, value = match[1], match[2].strip()
        seen.add(key)
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0] or value[0] in value[1:-1]:
                malformed += 1
                continue
            value = value[1:-1]
        if not _is_name(key):
            unsure.append(key)
        elif (
            not value
            or _PLACEHOLDER.fullmatch(value)
            or (key == "APP_KEY" and value == "base64:change-me")
        ):
            placeholders += 1
        elif _ordinary(key, value):
            ordinary += 1
        else:
            (unsure if _could_be_secret(key, value) else plain).append(key)
    if suspicious or unsure or comments or malformed or not seen:
        status = CHECK
    else:
        status = NOTED if plain else PASSED
    named = f" Could be private: {_names(unsure)}." if unsure else ""
    named += f" Not recognised: {_names(plain)}." if plain else ""
    named += " A comment could hold a secret." if comments else ""
    unknown = len(unsure) + len(plain) + comments
    return (
        f"{status} (variables {len(seen)}, placeholders {placeholders}, "
        f"ordinary settings {ordinary}, suspected credentials {len(suspicious)}, "
        f"unknown {unknown}, malformed {malformed}).{named} Values stay private."
    )
