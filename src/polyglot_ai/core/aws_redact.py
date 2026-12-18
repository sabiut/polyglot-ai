"""Take secrets out of AWS output before it goes to an AI provider.

The general redaction in :mod:`polyglot_ai.core.security` looks for text
that is shaped like a credential. AWS output also holds secrets that have
no shape: a Lambda function's environment is a map from any name to any
value, and a stack output called ``DbPassword`` is a plain string. Those
can only be told from where they sit, so this reads the output as the
JSON it is and decides by position and by name; what is not JSON (log
lines, ``--output text``) is searched as text.

One function, :func:`sanitize`, for every route from AWS to the model:
the panel's "Send to AI", the AI reading the panel, and the results of
the AI's own AWS commands. It is only for text on its way to a provider;
the panel itself still shows what the Console would.

Covers:

- Lambda environment variable values, and the same in ECS and Batch
  containers, CodeBuild, App Runner, Amplify and Elastic Beanstalk
  (the names stay, so the model can still say which are set)
- ``Authorization`` and cookie headers, bearer tokens, presigned URLs
- CloudFormation outputs, parameters and exports, SSM parameters and tags
  whose name says they are secret
- any field whose own name says so (``SecretString``, ``ClientSecret``…)
- credentials in log lines (``password=…``) and in connection strings
- private key blocks, to their end
"""

from __future__ import annotations

import json
import re

from polyglot_ai.core import aws_cli
from polyglot_ai.core.security import redact_secrets_in_content, redact_sensitive_output

MARK = "[REDACTED]"

#: Said alongside output that had something taken out, so the model
#: reports a withheld value as withheld rather than as the value.
NOTE = (
    f"(Values shown as {MARK} were withheld: environment variable values, credentials "
    "and tokens are not passed on. The names are real; the user can see the values in "
    "the AWS panel or the Console.)"
)

#: JSON in a string in JSON (a Lambda response ``body``, a policy) is read
#: too, this many levels down.
_MAX_DEPTH = 3
#: A ``{`` that does not start JSON costs a failed parse. Past this many
#: in one text, the rest is searched as plain text only.
_MAX_FAILED_PARSES = 400

_decoder = json.JSONDecoder()

# ── Names ────────────────────────────────────────────────────────────

#: Secret whatever else the name says.
_ALWAYS = frozenset(
    {
        "authorization",
        "proxyauthorization",
        "cookie",
        "setcookie",
        "auth",
        "dsn",
        "keymaterial",
        "passworddata",
        "secretstring",
        "secretbinary",
    }
)
_STRONG_PARTS = ("connectionstring", "connstr", "databaseurl", "dburl", "jdbcurl")
_SECRET_PARTS = (
    "password",
    "passwd",
    "pwd",
    "passphrase",
    "secret",
    "token",
    "apikey",
    "accesskey",
    "privatekey",
    "credential",
)
#: ...unless the name is about the secret rather than the secret itself:
#: ``SecretArn``, ``PasswordLastUsed``, ``TokenValidityUnits``, ``max_tokens``.
_ABOUT_ENDINGS = (
    "arn",
    "arns",
    "id",
    "ids",
    "name",
    "names",
    "type",
    "status",
    "version",
    "versions",
    "date",
    "time",
    "timestamp",
    "url",
    "uri",
    "endpoint",
    "source",
    "expression",
    "format",
    "algorithm",
    "count",
    "limit",
    "length",
    "size",
    "ttl",
    "enabled",
    "required",
    "policy",
    "units",
)
_ABOUT_PARTS = ("tokens", "expir", "validity", "rotat", "lastused", "lastchanged")
#: Tokens that only say where a listing or an upload had got to. The model
#: needs ``NextToken`` to ask for the next page.
_PLACE_TOKENS = (
    "continuation",
    "pagination",
    "pagetoken",
    "starting",
    "clienttoken",
    "clientrequest",
    "idempotency",
    "sequence",
    "forwardtoken",
    "backwardtoken",
)


def _squash(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def is_secret_name(name: str) -> bool:
    """Whether a field, variable or parameter called ``name`` holds a secret."""
    squashed = _squash(name)
    if squashed in _ALWAYS or any(part in squashed for part in _STRONG_PARTS):
        return True
    if not any(part in squashed for part in _SECRET_PARTS):
        return False
    if squashed.endswith(_ABOUT_ENDINGS) or any(part in squashed for part in _ABOUT_PARTS):
        return False
    if "token" in squashed and (
        squashed.startswith("next") or any(part in squashed for part in _PLACE_TOKENS)
    ):
        return False
    return True


# ── Where environment variables live ────────────────────────────────

#: A map of name → value: every value goes.
_ENV_MAPS = frozenset(
    {"variables", "stagevariables", "environmentvariables", "runtimeenvironmentvariables"}
)
#: A list of ``{name, value}``: every value goes. ``environment`` is also
#: the name of Lambda's and CodeBuild's wrapper around the real thing, so
#: it only counts when it holds such a list.
_ENV_LISTS = frozenset({"environment", "environmentvariables", "environmentvariablesoverride"})
_BEANSTALK_ENV = "aws:elasticbeanstalk:application:environment"

#: ``{"OutputKey": "DbPassword", "OutputValue": "…"}``: the name is in one
#: field and what it names in another.
_NAME_FIELDS = (
    "outputkey",
    "parameterkey",
    "optionname",
    "exportname",
    "headername",
    "name",
    "key",
)
_VALUE_FIELDS = ("outputvalue", "parametervalue", "resolvedvalue", "headervalue", "value")

#: Services whose output holds environment variables. Asked for with a
#: ``--query`` that names them, the answer is the values with nothing
#: around them to say what they are.
_ENV_SERVICES = frozenset({"lambda", "ecs", "batch", "codebuild", "apprunner", "amplify"})


# These services can return secrets whose meaning depends on their JSON
# parents. Projections, text output and shell filters can discard those parents.
_STRUCTURED_SERVICES = _ENV_SERVICES | {
    "cloudformation",
    "elasticbeanstalk",
    "ssm",
    "secretsmanager",
    "apigateway",
}
_METADATA_QUERY = re.compile(
    r"(?:Functions\[\]\.)?Function(?:Name|Arn)|"
    r"(?:Stacks\[\]\.)?Stack(?:Name|Id|Status)"
)


def _options(command: list[str], option: str):
    for index, word in enumerate(command):
        if word == option:
            yield command[index + 1] if index + 1 < len(command) else ""
        elif word.startswith(option + "="):
            yield word.split("=", 1)[1]


def _structured_output(text: str, command: list[str]) -> str:
    """Withhold output whose structure cannot establish which values are safe."""
    if any(fmt != "json" for fmt in _options(command, "--output")):
        return MARK
    queries = list(_options(command, "--query"))
    if len(queries) > 1 or any(word in {"|", "&&", ";", "||"} for word in command):
        return MARK
    query = queries[0] if queries else ""
    env = bool(
        re.fullmatch(
            r"(?:[a-zA-Z0-9_]+(?:\[\])?\.)*(?:environment(?:\.variables)?|environmentvariables|"
            r"runtimeenvironmentvariables|stagevariables|variables)",
            query,
            re.IGNORECASE,
        )
    )
    if query and not env and not _METADATA_QUERY.fullmatch(query):
        return MARK
    try:
        value = json.loads(text)
        if not isinstance(value, (dict, list)):
            return MARK
        # A projected environment is an arbitrary map, even if its keys
        # happen to look like the fields of an ECS name/value record.
        clean = _hide(value) if env else _walk(value, "", 0)
        return _dump(clean, text) if clean != value else text
    except (ValueError, RecursionError):
        # Includes truncated documents and a non-JSON default shell format.
        return MARK


# ── Text ─────────────────────────────────────────────────────────────

_PRIVATE_KEY = re.compile(
    r"-----BEGIN ([A-Z0-9 ]*)PRIVATE KEY-----.*?(?:-----END \1PRIVATE KEY-----|\Z)", re.DOTALL
)
_HEADER = re.compile(
    r"""(?i)\b((?:proxy-)?authorization|x-api-key|x-amz-security-token|x-auth-token|"""
    r"""set-cookie|cookie)\b(["']?[ \t]*[:=][ \t]*["']?)([^"'\r\n]+)"""
)
_PRESIGNED = re.compile(r"(?i)(X-Amz-(?:Signature|Security-Token|Credential)=)[^&\s\"']+")
#: ``scheme://user:password@host``, and ``redis://:password@host`` which
#: has no user for the general pattern to find.
_URL_LOGIN = re.compile(r"(://)[^\s/@'\"]*:[^\s/@'\"]+@")
#: ``password=…``, ``"db_token": "…"``, ``Pwd=…;`` — in logs and in
#: connection strings. The name is checked by :func:`is_secret_name`.
_ASSIGNED = re.compile(
    r"""(?i)(?<![A-Za-z0-9_.\-])([A-Za-z0-9_.\-]*(?:password|passwd|pwd|passphrase|secret|token|"""
    r"""api[_-]?key|access[_-]?key|private[_-]?key|credential)[A-Za-z0-9_.\-]*)"""
    r"""(["']?[ \t]*[=:][ \t]*)"""
    r"""(?:"([^"\r\n]*)"|'([^'\r\n]*)'|([^\s;&,"'}\]]+))"""
)
_IN_AN_ARN = re.compile(r"arn:aws[\w-]*:[^\s\"']*\Z")
_NOT_A_VALUE = re.compile(r"(?i)(?:true|false|null|none|nil|undefined|\*+)\Z")


def _assigned(match: re.Match) -> str:
    name, sep = match.group(1), match.group(2)
    quote = '"' if match.group(3) is not None else "'" if match.group(4) is not None else ""
    value = match.group(3) or match.group(4) or match.group(5) or ""
    if not value or not is_secret_name(name) or _keeps(value):
        return match.group(0)
    if _IN_AN_ARN.search(match.string, max(0, match.start() - 300), match.start()):
        return match.group(0)  # ``arn:aws:secretsmanager:eu-west-1:…`` names a secret
    if _squash(name) == "pwd" and value.startswith(("/", "~")):
        return match.group(0)  # the shell's working directory
    return f"{name}{sep}{quote}{MARK}{quote}"


def _keeps(value: str) -> bool:
    """A value under a secret name that is plainly not the secret."""
    return (
        "REDACTED" in value  # by an earlier pass, possibly cut at its bracket
        or value.startswith("arn:aws")
        or bool(_NOT_A_VALUE.match(value))
    )


def _plain(text: str) -> str:
    """Secrets in text that is not JSON."""
    text = _PRIVATE_KEY.sub(f"{MARK} (a private key)", text)
    text = _HEADER.sub(lambda m: f"{m.group(1)}{m.group(2)}{MARK}", text)
    text = _PRESIGNED.sub(lambda m: f"{m.group(1)}{MARK}", text)
    text = _URL_LOGIN.sub(lambda m: f"{m.group(1)}{MARK}@", text)
    text = _ASSIGNED.sub(_assigned, text)
    return redact_secrets_in_content(redact_sensitive_output(text, max_length=None))


_PARENT_KEY = re.compile(r'"((?:[^"\\]|\\.)*)"\s*:\s*\Z')
_OPENS_JSON = re.compile(r"[{\[]")


def _text(text: str, depth: int) -> str:
    """``text`` with the JSON in it read as JSON and the rest as text."""
    if not text:
        return text
    out: list[str] = []
    done = failed = 0
    at = 0
    while failed < _MAX_FAILED_PARSES:
        start = _OPENS_JSON.search(text, at)
        if start is None:
            break
        try:
            value, end = _decoder.raw_decode(text, start.start())
        except (ValueError, RecursionError):
            failed += 1
            at = start.start() + 1
            continue
        span = text[start.start() : end]
        if not value:
            at = end  # "{}", "[]": nothing in it, and "[]" is common in prose
            continue
        # A piece of a longer document that was cut short still says what
        # it is: the key it was the value of is just before it.
        before = text[max(done, start.start() - 200) : start.start()]
        parent = _PARENT_KEY.search(before)
        key = parent.group(1) if parent else ""
        try:
            clean = _walk(value, key, depth)
            shown = span if clean == value else _dump(clean, span)
        except RecursionError:
            shown = MARK  # too deep to read: not passed on unread
        out.append(_plain(text[done : start.start()]))
        out.append(shown)
        done = at = end
    out.append(_plain(text[done:]))
    return "".join(out)


def _dump(value, original: str) -> str:
    """``value`` as JSON laid out like ``original`` was."""
    indent = re.search(r"\n([ \t]+)\S", original)
    if indent:
        return json.dumps(value, indent=len(indent.group(1).expandtabs(4)), ensure_ascii=False)
    spaced = re.search(r'":\s', original) is not None
    return json.dumps(value, ensure_ascii=False, separators=(", ", ": ") if spaced else (",", ":"))


# ── JSON ─────────────────────────────────────────────────────────────


def _hide(value):
    """Withhold values while keeping the structure and field names."""
    if isinstance(value, list):
        return [_hide(item) for item in value]
    if isinstance(value, dict):
        return {k: _hide(v) for k, v in value.items()}
    return value if value is None or value == "" else MARK


def _walk(value, key: str, depth: int):
    """``value``, which was found under ``key``, with its secrets withheld."""
    squashed = _squash(key)
    if isinstance(value, dict) and squashed in _ENV_MAPS:
        return _hide(value)
    if isinstance(value, list) and squashed in _ENV_LISTS and _is_name_value_list(value):
        # Only this schema distinguishes a label from a variable value.
        return [
            {k: v if k.lower() == "name" else _hide(v) for k, v in item.items()} for item in value
        ]
    if key and _is_leaf(value) and is_secret_name(key):
        return _hide_unless_kept(value)
    if isinstance(value, str):
        return _text(value, depth + 1) if depth < _MAX_DEPTH else _plain(value)
    if isinstance(value, list):
        return [_walk(item, key, depth) for item in value]
    if not isinstance(value, dict):
        return value

    fields = {k.lower(): k for k in value if isinstance(k, str)}
    hidden = set()
    name_field = next((fields[f] for f in _NAME_FIELDS if f in fields), None)
    name = value.get(name_field) if name_field else None
    if isinstance(name, str) and (
        is_secret_name(name)
        or value.get(fields.get("type", "")) == "SecureString"
        or value.get(fields.get("namespace", "")) == _BEANSTALK_ENV
    ):
        hidden = {fields[f] for f in _VALUE_FIELDS if f in fields}
    return {
        k: _hide(v) if k in hidden else _walk(v, k if isinstance(k, str) else "", depth)
        for k, v in value.items()
    }


def _is_name_value_list(value: list) -> bool:
    return bool(value) and all(
        isinstance(item, dict) and {"name", "value"} <= {str(k).lower() for k in item}
        for item in value
    )


def _is_leaf(value) -> bool:
    return isinstance(value, str) or (
        isinstance(value, list) and bool(value) and all(isinstance(item, str) for item in value)
    )


def _hide_unless_kept(value):
    if isinstance(value, list):
        return [_hide_unless_kept(item) for item in value]
    return value if not value or _keeps(value) else MARK


# ── The one way in ───────────────────────────────────────────────────


def sanitize(text: str, command: list[str] | None = None) -> str:
    """``text`` (AWS output, or text that contains some) with its secrets withheld.

    ``command`` is the AWS command that produced it, without the leading
    ``aws``, when there was one: a ``--query`` for a function's environment
    returns bare values that only the command identifies.
    """
    if not isinstance(text, str) or not text:
        return text
    if command:
        parsed = aws_cli._service_and_operation(command)
        # Don't mistake an ordinary argument (e.g. a log group named
        # "lambda") for a service. Unknown global options are ambiguous.
        if parsed is None or any(word in {"|", "&&", ";", "||"} for word in command):
            sensitive = any(word.lower() in _STRUCTURED_SERVICES for word in command)
        else:
            sensitive = parsed[0] in _STRUCTURED_SERVICES
        if sensitive:
            return _structured_output(text, command)
    return _text(text, 0)


def withheld(before: str, after: str) -> bool:
    """Whether :func:`sanitize` took something out, turning ``before`` into ``after``."""
    return after != before and MARK in after
