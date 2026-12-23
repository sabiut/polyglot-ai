"""Inspect only named dotenv templates locally. Never return source text."""

import re
from pathlib import PurePosixPath

from polyglot_ai.core.security import find_secrets

MAX_BYTES = 128 * 1024
PASSED = "Local template validation passed"
CHECK = "Local template validation needs inspection"

_PLACEHOLDER = re.compile(
    r"(?:change[-_]?me|replace[-_]?me|placeholder(?:[-_]value)?|"
    r"your[-_](?:api[-_])?(?:key|secret|secret[-_]key|password|token)(?:[-_]here)?|"
    r"<(?:password|secret|token|api[-_]key|replace[-_]me)>|"
    r"\$\{[a-z_][a-z0-9_]*\})",
    re.I | re.ASCII,
)
_SENSITIVE = re.compile(r"pass|pwd|secret|token|key|auth|credential|private|cookie|salt", re.I)


def is_template(name: str) -> bool:
    # The local validator emits counts only. File tools still enforce hidden paths.
    return PurePosixPath(name).name in {".env.example", ".env.sample", ".env.template"}


def _ordinary(key: str, value: str) -> bool:
    if _SENSITIVE.search(key):
        return False
    if key == "PORT" or key.endswith("_PORT"):
        return bool(re.fullmatch("[0-9]{1,5}", value)) and 0 < int(value) <= 65535
    if key == "HOST" or key.endswith("_HOST"):
        return value in {"localhost", "127.0.0.1", "0.0.0.0", "db", "postgres", "backend", "redis"}
    if key in {"DEBUG", "DJANGO_DEBUG", "USE_TLS", "USE_SSL"}:
        return value.lower() in {"true", "false", "0", "1", "yes", "no"}
    return key in {"POSTGRES_DB", "POSTGRES_USER", "DB_NAME", "DB_USER"} and bool(
        re.fullmatch("[a-zA-Z_][a-zA-Z_0-9-]{0,31}", value)
    )


def validate(data: bytes) -> str:
    if len(data) > MAX_BYTES or b"\0" in data:
        return CHECK + " (binary or too large)"
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return CHECK + " (unknown encoding)"
    seen = set()
    placeholders = ordinary = unknown = malformed = 0
    # Scan comments too. A provider-specific key always overrides an apparent placeholder.
    suspicious = {n for n, _, certain, _ in find_secrets(text) if certain}
    for raw in text.split("\n"):
        row = raw.strip()
        if not row or row.startswith("#"):
            if row.startswith("#") and any(find_secrets(row)):
                unknown += 1
            continue
        match = re.fullmatch(r"(?:export[ \t]+)?([A-Za-z_][A-Za-z_0-9]*)[ \t]*=(.*)", row)
        if not match or match[1] in seen:
            malformed += 1
            continue
        key, value = match[1], match[2].strip()
        seen.add(key)
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0] or value[0] in value[1:-1]:
                malformed += 1
                continue
            value = value[1:-1]
        if not value or _PLACEHOLDER.fullmatch(value):
            placeholders += 1
        elif _ordinary(key, value):
            ordinary += 1
        else:
            unknown += 1
    status = CHECK if suspicious or unknown or malformed or not seen else PASSED
    return (
        f"{status} (variables {len(seen)}, placeholders {placeholders}, "
        f"ordinary settings {ordinary}, suspected credentials {len(suspicious)}, "
        f"unknown {unknown}, malformed {malformed}). Values stay private."
    )
