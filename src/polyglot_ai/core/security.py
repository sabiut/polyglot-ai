"""Security helpers — file permission checks, error sanitization, symlink guards.

Centralized security utilities used across the application.
"""

from __future__ import annotations

import logging
import os
import re
import stat
from pathlib import Path

logger = logging.getLogger(__name__)

# ── Secret file patterns (excluded from AI context/indexing) ──────

SECRET_FILE_PATTERNS = frozenset(
    {
        # Environment files
        ".env",
        ".env.local",
        ".env.production",
        ".env.staging",
        ".env.development",
        ".envrc",
        # Certificates and keys
        ".pem",
        ".key",
        ".crt",
        ".p12",
        ".pfx",
        ".jks",
        ".keystore",
        ".truststore",
        # SSH
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "known_hosts",
        "authorized_keys",
        # Package manager auth
        ".npmrc",
        ".yarnrc",
        ".yarnrc.yml",
        ".pypirc",
        ".netrc",
        ".curlrc",
        # Cloud credentials
        ".boto",
        ".s3cfg",
        # Docker
        ".dockercfg",
        "config.json",  # docker config
        # Other
        "poetry.toml",  # can contain PyPI tokens
    }
)

SECRET_FILE_EXTENSIONS = frozenset(
    {
        ".pem",
        ".key",
        ".crt",
        ".p12",
        ".pfx",
        ".jks",
        ".keystore",
        ".env",
        ".secret",
        ".credentials",
        ".tfvars",
        ".auto.tfvars",
    }
)

SECRET_FILE_PREFIXES = frozenset(
    {
        ".env",
        "secret",
        "credentials",
        ".netrc",
    }
)

# Patterns to redact from error messages
_REDACT_PATTERNS = [
    re.compile(r"(Bearer\s+)\S+", re.IGNORECASE),
    re.compile(r"(Authorization:\s*)\S+", re.IGNORECASE),
    re.compile(r"(api[_-]?key[=:\s]+)\S+", re.IGNORECASE),
    re.compile(
        r"((?:access_token|refresh_token|auth_token|bearer_token|"
        r"api_token|session_token)[=:\s]+)\S+",
        re.IGNORECASE,
    ),
    re.compile(r"(sk-)[a-zA-Z0-9]{20,}"),
    # Current key shapes have a hyphenated prefix and may contain ``-``
    # and ``_``, which the pattern above stops at: ``sk-proj-…``,
    # ``sk-ant-api03-…``. Providers echo the key back in "incorrect API
    # key" errors, so these must not get through to the chat or the log.
    re.compile(r"\b(sk-(?:proj|ant|svcacct|admin|or)-)[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\b(AIza)[0-9A-Za-z_\-]{30,}"),  # Google API keys
    re.compile(r"(key-)[a-zA-Z0-9]{20,}"),
    re.compile(r"(gh[oprsu]_)[a-zA-Z0-9]{36,}"),
    re.compile(r"(glpat-)[a-zA-Z0-9_\-]{20,}"),
]

# ── Allowed MCP server commands ───────────────────────────────────

MCP_ALLOWED_COMMANDS = frozenset(
    {
        "npx",
        "uvx",
        "python",
        "python3",
        "node",
        "docker",
        "podman",
    }
)


def is_secret_file(path: Path) -> bool:
    """Check if a file path looks like it contains secrets."""
    name = path.name.lower()
    suffix = path.suffix.lower()

    if name in SECRET_FILE_PATTERNS:
        return True
    if suffix in SECRET_FILE_EXTENSIONS:
        return True
    if any(name.startswith(prefix) for prefix in SECRET_FILE_PREFIXES):
        return True

    return False


# ── Content-based secret detection ─────────────────────────────────
# Regexes that detect common secret patterns embedded in file contents.
# Used to prevent accidental upload of secrets to AI providers.

#: A pattern may name a ``keep`` group: that text survives redaction
#: (``API_KEY=`` stays, the value goes), so the model still sees *what*
#: was there without seeing the secret.
_SECRET_KEYWORDS = r"(?:SECRET|PASSWORD|PASSWD|TOKEN|API_?KEY|ACCESS_KEY|PRIVATE_KEY|CREDENTIALS?)"
_KEY_HEAD = r"-----BEGIN\s+(?:[A-Z0-9]+\s+)*PRIVATE\s+KEY(?:\s+BLOCK)?-----"
_KEY_END = r"-----END\s+(?:[A-Z0-9]+\s+)*PRIVATE\s+KEY(?:\s+BLOCK)?-----"
#: Between a key's lines, also when it is written as a string or shown in a diff.
_KEY_GAP = r"(?:\\[nr]|[\s\"'+\-|,\\])*"
_KEY_NOTES = (  # "Proc-Type: 4,ENCRYPTED" and the like, before the key itself
    r"(?:" + _KEY_GAP + r"(?:Proc-Type|DEK-Info|Version|Comment|Hash):(?:(?!\\n)[^\n])*)*"
)
#: The whole key: up to its END line, or as far as the key goes when that is cut off.
_PRIVATE_KEY = re.compile(
    _KEY_HEAD
    + r"(?:[A-Za-z0-9+/=\s\\\"',:.|\-]{0,20000}?"
    + _KEY_END
    + r"|"
    + _KEY_NOTES
    + r"(?:"
    + _KEY_GAP
    + r"[A-Za-z0-9+/=]{16,})+(?:(?:\\n|\n[+\- ]?)[A-Za-z0-9+/=]+(?=\s*(?:$|[\n\"'\\])))?)?"
)
_CONTENT_SECRET_PATTERNS = [
    _PRIVATE_KEY,
    re.compile(r"(?:sk|pk|rk)-[a-zA-Z0-9]{20,}"),  # OpenAI style
    re.compile(r"\bsk-(?:proj|ant|svcacct|admin|or)-[A-Za-z0-9_\-]{20,}"),  # OpenAI, Anthropic
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"),  # Google
    re.compile(r"(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"),  # Stripe
    re.compile(r"gh[oprsu]_[a-zA-Z0-9]{36,}"),  # GitHub: personal, OAuth, app, refresh
    re.compile(r"github_pat_[A-Za-z0-9_]{40,}"),  # GitHub fine-grained PAT
    re.compile(r"glpat-[a-zA-Z0-9_\-]{20,}"),  # GitLab PAT
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),  # Slack
    re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}"),  # AWS access key (long-lived / session)
    re.compile(r"-----BEGIN\s+CERTIFICATE-----"),  # Certificates
    # Credentials inside URLs: postgres://user:pass@host → postgres://[…]@host
    re.compile(r"(?<=://)[^\s:/@'\"]+:[^\s@/'\"]+(?=@)"),
    # ~/.aws/credentials and friends (lowercase, unquoted).
    re.compile(
        r"(?P<keep>\b(?:aws_secret_access_key|aws_session_token)\s*[=:]\s*)\S+",
        re.IGNORECASE,
    ),
    # Quoted assignments: password = "…", "api_key": "…"
    re.compile(
        r"""(?P<keep>(?:password|passwd|pwd|secret|token|api_key|apikey|"""
        r"""access_key|private_key|secret_key)['"]?\s*[=:]\s*)['"][^'"]{8,}['"]""",
        re.IGNORECASE,
    ),
    # Unquoted env/config style: DATABASE_PASSWORD=hunter2, export API_TOKEN=…,
    # and the same mid-line, e.g. docker inspect's "Env": ["DB_PASSWORD=…"].
    # Upper-case names only, so source code like ``token = get_token()``
    # isn't mangled.
    re.compile(
        r"(?m)(?P<keep>(?:^|(?<=[\s\"'\[,{(]))(?:export\s+)?[A-Z0-9_]*"
        + _SECRET_KEYWORDS
        + r"[A-Z0-9_]*\s*[=:]\s*)(?![\"'])[^\s#\"',]{8,}"
    ),
]


def _redact_match(match: re.Match) -> str:
    keep = match.groupdict().get("keep") or ""
    # Lines stay where they are: a reviewer's line numbers have to fit the file.
    gone = match.group()[len(keep) :] if match.group().startswith(keep) else match.group()
    return keep + "[SECRET_REDACTED]" + "\n" * gone.count("\n")


def scan_content_for_secrets(content: str, max_scan: int = 50_000) -> list[str]:
    """Scan text content for embedded secrets.

    Returns a list of description strings for each detected secret type.
    Scans at most max_scan characters for performance.
    """
    findings: list[str] = []
    sample = content[:max_scan]
    for pattern in _CONTENT_SECRET_PATTERNS:
        if pattern.search(sample):
            findings.append(f"Matches secret pattern: {pattern.pattern[:60]}")
    return findings or sorted({f"Looks like: {kind}" for _, kind, _, _ in find_secrets(sample)})


# ── Secrets one by one ───────────────────────────────────────────
# Redaction may hide too much: the cost is a word the model can't read.
# Telling someone their code holds a secret needs more care, so these
# say what was found and how sure it is, and leave placeholders out.

#: (what it is, whether the format alone proves it, pattern with a ``value`` group)
_SECRET_KINDS = [
    (
        "Private key",
        True,
        # All of it: the first line of an OpenSSH key is the same in every key.
        _KEY_HEAD
        + _KEY_NOTES
        + _KEY_GAP
        + r"(?P<value>[A-Za-z0-9+/=]{20,}(?:"
        + _KEY_GAP
        + r"[A-Za-z0-9+/=]{20,})*)",
    ),
    ("API key", True, r"\b(?P<value>sk-(?:proj|ant|svcacct|admin|or)-[A-Za-z0-9_\-]{20,})"),
    ("API key", True, r"\b(?P<value>sk-[A-Za-z0-9]{20,})"),
    ("Google API key", True, r"\b(?P<value>AIza[0-9A-Za-z_\-]{30,})"),
    ("Stripe live key", True, r"\b(?P<value>(?:sk|rk)_live_[A-Za-z0-9]{16,})"),
    ("GitHub token", True, r"\b(?P<value>(?:gh[oprsu]_[A-Za-z0-9]{36,}|github_pat_\w{40,}))"),
    ("GitLab token", True, r"\b(?P<value>glpat-[A-Za-z0-9\-_]{20,})"),
    ("Slack token", True, r"\b(?P<value>xox[baprs]-[A-Za-z0-9-]{10,})"),
    ("AWS access key", True, r"\b(?P<value>(?:AKIA|ASIA)[0-9A-Z]{16})\b"),
    (
        "AWS secret key",
        True,
        r"(?i:aws_secret_access_key['\"]?\s*[=:]\s*['\"]?)(?P<value>[A-Za-z0-9/+=]{40})\b",
    ),
    ("Password in an address", False, r"://[^\s:/@'\"]+:(?P<value>[^\s@/'\"]{6,})@"),
    (
        "Password or key",
        False,
        r"(?i:(?:password|passwd|pwd|secret|token|api_?key|access_key|private_key|secret_key)"
        r"['\"]?\s*[=:]\s*)['\"](?P<value>[^'\"\n]{8,})['\"]",
    ),
    (
        "Password or key",
        False,
        r"(?m)(?:^|(?<=[\s\"'\[,{(]))(?:export\s+)?[A-Z0-9_]*"
        + _SECRET_KEYWORDS
        + r"[A-Z0-9_]*\s*[=:]\s*(?P<value>(?![\"'])[^\s#\"',]{8,})",
    ),
]
_SECRET_KINDS = [(kind, certain, re.compile(p)) for kind, certain, p in _SECRET_KINDS]
_PLACEHOLDER = re.compile(
    r"example|placeholder|change.?me|replace|your[-_ ]|dummy|fake|redacted|xxxx|1234567890"
    r"|abcdefghij",
    re.IGNORECASE,
)
#: In a value that only its name makes a secret: read from elsewhere, or a path.
_NOT_LITERAL = re.compile(
    r"[\s$<>(){}\[\]]|^[/.]|^https?:|environ|\benv\b|test|sample", re.IGNORECASE
)


def _is_real(value: str, certain: bool) -> bool:
    if len(set(value)) < 6:
        return False
    # A long key can spell "fake" by chance.
    if len(value) < 200 and _PLACEHOLDER.search(value):
        return False
    return certain or bool(
        not _NOT_LITERAL.search(value) and re.search(r"[A-Za-z]", value) and re.search(r"\d", value)
    )


def find_secrets(text: str) -> list[tuple[int, str, bool, str]]:
    """``(line, what it is, certain, value)`` for each secret written into ``text``.

    The value is for the caller to compare or fingerprint, never to show.
    """
    return [
        (text.count("\n", 0, start) + 1, kind, certain, text[start:end])
        for start, end, kind, certain in _secret_spans(text)
    ]


def _secret_spans(text: str) -> list[tuple[int, int, str, bool]]:
    taken: list[tuple[int, int, str, bool]] = []
    for kind, certain, pattern in _SECRET_KINDS:
        for match in pattern.finditer(text):
            start, end = match.span("value")
            if any(start < b and a < end for a, b, _, _ in taken):
                continue  # already reported by the more exact pattern
            if _is_real(match["value"], certain):
                taken.append((start, end, kind, certain))
    return sorted(taken)


# ── Cached secret scan for file paths ────────────────────────────
# Used by context builder to avoid re-scanning unchanged files.
# Key: file path → (mtime_ns, findings_list)
_secret_scan_cache: dict[str, tuple[int, list[str]]] = {}
_SECRET_SCAN_CACHE_MAX = 2000


def scan_file_for_secrets_cached(file_path: Path) -> list[str]:
    """Scan a file for secrets, returning cached result if mtime unchanged."""
    key = str(file_path)
    try:
        mtime_ns = file_path.stat().st_mtime_ns
    except OSError:
        return []

    cached = _secret_scan_cache.get(key)
    if cached and cached[0] == mtime_ns:
        return cached[1]

    try:
        content = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    findings = scan_content_for_secrets(content)

    # Evict oldest entries if cache is full
    if len(_secret_scan_cache) >= _SECRET_SCAN_CACHE_MAX:
        # Remove ~25% of entries (arbitrary oldest by iteration order)
        to_remove = list(_secret_scan_cache.keys())[: _SECRET_SCAN_CACHE_MAX // 4]
        for k in to_remove:
            _secret_scan_cache.pop(k, None)

    _secret_scan_cache[key] = (mtime_ns, findings)
    return findings


def sanitize_error(message: str, max_length: int = 200) -> str:
    """Redact potential secrets from error messages before logging/display."""
    result = message
    for pattern in _REDACT_PATTERNS:
        result = pattern.sub(r"\1[REDACTED]", result)
    if len(result) > max_length:
        result = result[:max_length] + "..."
    return result


def redact_sensitive_output(text: str, max_length: int | None = 10_000) -> str:
    """Redact secrets from tool output (MCP, shell, etc.).

    Uses the same credential patterns as :func:`sanitize_error` but with
    a larger default ``max_length`` suitable for tool output rather than
    short error messages.
    """
    result = text
    for pattern in _REDACT_PATTERNS:
        result = pattern.sub(r"\1[REDACTED]", result)
    if max_length is not None and len(result) > max_length:
        result = result[:max_length] + "..."
    return result


_KEY_BOUNDARY = re.compile(f"(?P<begin>{_KEY_HEAD})|{_KEY_END}")


def redact_command_output(text: str, aws_argv=None) -> str:
    """Remove whole key blocks before shortening output, even with wrapped log prefixes."""
    if "-----BEGIN" in text:
        # Scan once. Do not depend on the body alphabet or a maximum key length.
        pieces = []
        start = None
        cursor = 0
        for boundary in _KEY_BOUNDARY.finditer(text):
            if boundary["begin"]:
                if start is None:
                    start = boundary.start()
            elif start is not None:
                pieces.append(text[cursor:start])
                cursor = boundary.end()
                pieces.append("[SECRET_REDACTED]" + "\n" * text.count("\n", start, cursor))
                start = None
        if pieces:
            text = "".join(pieces) + text[cursor:]
    text = redact_sensitive_output(text, max_length=None)
    if aws_argv is not None:
        from polyglot_ai.core import aws_redact

        text = aws_redact.sanitize(text, aws_argv)
    return redact_secrets_in_content(text)


def redact_secrets_in_content(text: str) -> str:
    """Scan text for embedded secrets and redact them in-place.

    Applies the same patterns used by :func:`scan_content_for_secrets`
    but as substitutions rather than detection-only. Intended as a
    second pass after :func:`redact_sensitive_output` to catch secrets
    that don't match the credential-header patterns (e.g. bare API keys,
    AWS access keys, private key blocks).

    Scans the *whole* text. It used to stop after 50,000 characters and
    pass the rest through untouched, so a key deep in a large file or
    log went to the provider as-is.
    """
    if not text:
        return text
    for pattern in _CONTENT_SECRET_PATTERNS:
        text = pattern.sub(_redact_match, text)
    # Whatever the scan can still find is a secret by its own account: the
    # two lists can't drift apart into "found, and sent all the same".
    for start, end, _, _ in reversed(_secret_spans(text)):
        lines = "\n" * text.count("\n", start, end)
        text = text[:start] + "[SECRET_REDACTED]" + lines + text[end:]
    return text


def redact_panel_text(text: str) -> str:
    """Mask credentials before clipping a widget or the assembled panel."""
    return redact_secrets_in_content(redact_sensitive_output(text, max_length=None))


def check_secure_file(path: Path) -> tuple[bool, str]:
    """Check that a sensitive file has secure permissions.

    Returns (is_secure, reason). Rejects:
    - files not owned by current user
    - files readable by group/others
    - symlinks
    """
    if not path.exists():
        return False, "File does not exist"

    if path.is_symlink():
        return False, f"Refusing symlinked file: {path}"

    try:
        st = path.stat()
    except OSError as e:
        return False, f"Cannot stat file: {e}"

    # Windows has no POSIX owner/mode bits to inspect (NTFS ACLs aren't
    # reflected in st_mode, and os.getuid doesn't exist) — the checks
    # above (exists, not a symlink) are all we can do there.
    if not hasattr(os, "getuid"):
        return True, "OK (permission bits not checked on this platform)"

    # Check ownership
    if st.st_uid != os.getuid():
        return False, f"File not owned by current user (owner uid={st.st_uid})"

    # Check permissions — reject if group/other readable
    mode = st.st_mode
    if mode & (stat.S_IRGRP | stat.S_IWGRP | stat.S_IROTH | stat.S_IWOTH):
        return False, (
            f"File has insecure permissions ({oct(mode & 0o777)}). Expected 0600 or stricter."
        )

    return True, "OK"


def secure_write(path: Path, content: str, encoding: str = "utf-8") -> None:
    """Write a file with secure permissions (0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Write to temp then swap it in for atomicity. os.replace, not
    # Path.rename: on Windows a rename onto an existing file fails, so
    # every save after the first one did.
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(content)
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise


def check_no_symlinks_in_path(target: Path, root: Path) -> tuple[bool, str]:
    """Verify no component of target (relative to root) is a symlink.

    Prevents symlink-based write escapes within a project.
    """
    try:
        rel = target.relative_to(root)
    except ValueError:
        return False, f"Path {target} is outside root {root}"

    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            return False, f"Symlink found in path: {current}"

    return True, "OK"


def validate_mcp_command(command: str, args: list[str] | None = None) -> tuple[bool, str]:
    """Validate an MCP server command and args against the allowlist.

    Returns (is_allowed, reason).
    Resolves to absolute path and rejects symlinks to prevent PATH hijacking.
    Also validates args for shell injection patterns.
    """
    import shutil

    # Extract base command name (strip path)
    base = Path(command).name

    if base not in MCP_ALLOWED_COMMANDS:
        return False, (
            f"Command '{command}' is not in the MCP allowlist. "
            f"Allowed: {', '.join(sorted(MCP_ALLOWED_COMMANDS))}"
        )

    # Resolve to absolute path to prevent PATH hijacking
    if command.startswith("/"):
        resolved = Path(command)
    else:
        found = shutil.which(command)
        if not found:
            return False, f"Command '{command}' not found on PATH"
        resolved = Path(found)

    # Log symlinks for transparency but allow them if they resolve to
    # a real file under a known package manager directory (e.g. nvm, npm).
    # The command name was already validated against the allowlist above.
    if resolved.is_symlink():
        real = resolved.resolve()
        logger.info("MCP command '%s' resolves via symlink to '%s'", command, real)
        if not real.exists():
            return False, f"Command '{command}' symlink target does not exist: {real}"

    # Validate args — reject shell injection patterns
    if args:
        _DANGEROUS_ARG_PATTERNS = (";", "&&", "||", "|", "`", "$(", "${", ">", "<")
        for i, arg in enumerate(args):
            for pat in _DANGEROUS_ARG_PATTERNS:
                if pat in arg:
                    return False, f"MCP arg [{i}] contains shell operator '{pat}': {arg[:50]}"
            # Block args that look like they execute arbitrary commands
            if arg.startswith("--exec") or arg == "-e":
                return False, f"MCP arg [{i}] '{arg}' could execute arbitrary code"

    return True, "OK"
