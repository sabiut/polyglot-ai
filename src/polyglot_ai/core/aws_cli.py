"""Shared AWS CLI plumbing for the AWS panel and the ``aws_cli`` AI tool.

Everything goes through the user's own ``aws`` binary, so credentials,
SSO sessions, ``aws-vault`` and MFA all work exactly as they do in a
terminal. Only profile metadata is used for the profile chooser.
"""

from __future__ import annotations

import configparser
import hashlib
import os
import re
import shlex
import shutil
import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Lock

from polyglot_ai.core.aws_connection import Issue, diagnose

# Commonly used regions, in rough order of popularity. The region combo
# is editable so anything else can be typed.
REGIONS = [
    "us-east-1",
    "us-east-2",
    "us-west-1",
    "us-west-2",
    "ca-central-1",
    "eu-west-1",
    "eu-west-2",
    "eu-west-3",
    "eu-central-1",
    "eu-north-1",
    "ap-southeast-1",
    "ap-southeast-2",
    "ap-northeast-1",
    "ap-northeast-2",
    "ap-south-1",
    "sa-east-1",
]

# Sub-command verbs that only read state. Anything else is a mutation.
# ``query``, ``scan`` and ``select`` are deliberately absent: they return
# table rows / object contents, and customer data must not go to the AI
# provider without the user seeing the command first.
_READ_VERB_PREFIXES = (
    "describe",
    "list",
    "get",
    "head",
    "search",
    "lookup",
    "filter",
    "batch-get",
    "check",
    "test",
    "estimate",
    "preview",
    "simulate",
    "validate",
)

# ``aws s3`` (the high-level commands) uses verbs, not API names.
# ``presign`` (and generate-presigned-url above) is deliberately not
# read-only: the URL it returns grants access to the object.
_S3_READ_VERBS = {"ls"}
_S3_DESTRUCTIVE_VERBS = {"rm", "rb"}

# Verbs that destroy or expose things — worth an amber warning on top
# of the normal approval.
_DESTRUCTIVE_VERB_PREFIXES = (
    "delete",
    "terminate",
    "remove",
    "purge",
    "destroy",
    "deregister",
    "disable",
    "revoke",
    "detach",
    "reboot",
    "stop",
    "put-bucket-policy",
    "put-bucket-acl",
    "put-public-access-block",
    "modify-db-instance",
    "update-stack",
    "cancel",
)


def aws_available() -> bool:
    return shutil.which("aws") is not None


@dataclass(frozen=True)
class Profile:
    """Only retain metadata used for selection and setup, never key material."""

    name: str
    region: str = ""
    providers: frozenset[str] = frozenset()
    source: str = ""
    sso_key: str = ""
    identity: bytes = field(default=b"", repr=False)

    def conflict(self, method: str) -> str:
        if self.providers - {method}:
            return (
                f"This profile already uses {', '.join(sorted(self.providers))}. "
                "The AWS CLI can keep the old sign-in settings. Use a new profile name "
                "or choose the existing sign-in method."
            )
        return ""


def _profile_name(section: str) -> str:
    """AWS config headers use shell-like quoting. Credentials headers are literal."""
    if section == "default":
        return section
    if not section.startswith("profile"):
        return ""
    try:
        parts = shlex.split(section)
    except ValueError:
        return ""
    return parts[1] if len(parts) == 2 and parts[0] == "profile" else ""


_PROFILE_FILES = {
    "AWS_CONFIG_FILE": "~/.aws/config",
    "AWS_SHARED_CREDENTIALS_FILE": "~/.aws/credentials",
}


def _profile_paths(cwd: str | None = None) -> dict[str, str]:
    """Freeze the same absolute paths for discovery, CLI reads and interactive writes."""
    base = Path(os.path.abspath(cwd or "."))
    paths = {}
    for key, default in _PROFILE_FILES.items():
        path = os.path.expanduser(os.path.expandvars(os.environ.get(key) or default))
        # Expansion can leave mixed separators on Windows. Use native path
        # syntax without resolving symlinks or requiring either file to exist.
        paths[key] = str(base / path)
    return paths


def _profile_identity(previous: Profile, fields, parser, session: str) -> bytes:
    """Compare account selectors without keeping ARNs, keys or login URLs in the UI."""
    selectors = [
        fields.get(key, "").strip()
        for key in (
            "login_session",
            "role_arn",
            "sso_account_id",
            "sso_role_name",
            "sso_start_url",
            "sso_region",
            "aws_access_key_id",
        )
    ]
    if session:
        section = f"sso-session {session}"
        selectors.extend(
            parser.get(section, key, fallback="") for key in ("sso_start_url", "sso_region")
        )
    return hashlib.sha256(previous.identity + repr(selectors).encode()).digest()


def profiles(*, strict: bool = False, runtime: CliRuntime | None = None) -> dict[str, Profile]:
    """Read config and credentials once per decision, including shared source profiles."""
    env = runtime.env if runtime else os.environ
    region = env.get("AWS_REGION") or env.get("AWS_DEFAULT_REGION")
    result: dict[str, Profile] = {}
    paths = runtime.env if runtime else _profile_paths()
    for key, default in _PROFILE_FILES.items():
        credentials = key == "AWS_SHARED_CREDENTIALS_FILE"
        path = Path(paths.get(key) or default).expanduser()
        if runtime and not path.is_absolute():
            path = Path(runtime.cwd) / path
        parser = configparser.ConfigParser(interpolation=None, default_section="")
        try:
            if path.exists() and not path.is_file():
                raise OSError("Not a regular file")
            with path.open(encoding="utf-8") as stream:
                parser.read_file(stream)
        except FileNotFoundError:
            continue
        except (configparser.Error, OSError, UnicodeError):
            if strict:
                raise ValueError("Cannot read the AWS configuration or credentials file.") from None
            continue
        for section in parser.sections():
            name = section if credentials else _profile_name(section)
            if not name:
                continue
            previous = result.get(name, Profile(name))
            if strict and not credentials and name in result:
                raise ValueError("Ambiguous AWS profile")
            fields = parser[section]
            providers = set(previous.providers)
            session = fields.get("sso_session", "").strip()
            url = fields.get("sso_start_url", "").strip()
            sso_key = previous.sso_key
            if session or url:
                providers.add("AWS SSO")
                sso_key = (
                    "session:" + session
                    if session
                    else "legacy:" + hashlib.sha256(url.encode()).hexdigest()
                )
            if "login_session" in fields:
                providers.add("AWS Console")
            if "aws_access_key_id" in fields or "aws_secret_access_key" in fields:
                providers.add("access keys")
            if "aws_session_token" in fields or "aws_security_token" in fields:
                providers.add("temporary credentials")
            if "credential_process" in fields:
                providers.add("a credential process")
            if any(
                k in fields
                for k in (
                    "role_arn",
                    "source_profile",
                    "credential_source",
                    "web_identity_token_file",
                )
            ):
                providers.add("an assumed role")
            result[name] = Profile(
                name,
                region or fields.get("region", "").strip() or previous.region,
                frozenset(providers),
                fields.get("source_profile", previous.source).strip(),
                sso_key,
                _profile_identity(previous, fields, parser, session),
            )
    return result


def list_profiles(*, strict: bool = False) -> list[str]:
    """Profiles from both local AWS files, in CLI order with default first."""
    return sorted(profiles(strict=strict), key=lambda name: name != "default")


def profile_region(profile: str) -> str:
    """Resolve environment overrides even when there is no local profile yet."""
    return (
        os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or profiles().get(profile or "default", Profile(profile)).region
    )


def login_chain(profile: str, catalog: dict[str, Profile]) -> tuple[Profile, ...]:
    """Include intermediate assumed roles in the sign-in confirmation."""
    seen = set()
    chain = []
    name = profile or "default"
    while name and name not in seen:
        seen.add(name)
        item = catalog.get(name)
        if not item:
            break
        chain.append(item)
        if item.sso_key or "AWS Console" in item.providers:
            break
        name = item.source
    return tuple(chain)


def _login_source(profile: str) -> Profile | None:
    chain = login_chain(profile, profiles())
    return chain[-1] if chain else None


def sso_profile(profile: str) -> str:
    """The profile to log in to, including an SSO source of an assumed role."""
    return sso_target(profile)[0]


def sso_target(profile: str) -> tuple[str, str]:
    source = _login_source(profile)
    return (source.name, source.sso_key) if source and source.sso_key else ("", "")


def console_target(profile: str) -> str:
    source = _login_source(profile)
    return source.name if source and source.providers == {"AWS Console"} else ""


@dataclass(frozen=True)
class LoginRecovery:
    sso: str = ""
    session: str = ""
    console: str = ""
    onboarding: bool = False


def login_recovery(profile: str, issue: Issue) -> LoginRecovery:
    """Offer a renewal for the configured provider. Never start a login on error."""
    sso, session = sso_target(profile)
    if sso:
        return LoginRecovery(sso, session)
    if issue.offers_login:
        console = console_target(profile)
        if console:
            return LoginRecovery(console=console)
    return LoginRecovery(onboarding=issue.kind == "credentials")


def sign_in(profile: str, *, processes: CliProcesses | None = None) -> bool:
    """Explicit, interactive browser login. Never expose login URLs or codes."""
    if not profile or profile.startswith("-"):
        return False
    _, code = run(
        ["sso", "login"], profile=profile, json_output=False, timeout=180, processes=processes
    )
    return code == 0


def split_command(command: str) -> list[str]:
    """``"ec2 describe-instances --max-items 5"`` → argv (without the leading ``aws``)."""
    try:
        argv = shlex.split(command)
    except ValueError:
        argv = command.split()
    if argv and argv[0] == "aws":
        argv = argv[1:]
    return argv


#: Global options that take a value. Their value must not be mistaken for
#: the service or operation: ``ec2 --query describe terminate-instances``
#: is a TerminateInstances call (``describe`` is the --query value), which
#: the old word filter classed as a harmless "describe".
_VALUE_OPTIONS = frozenset(
    {
        "--query",
        "--output",
        "--region",
        "--profile",
        "--color",
        "--ca-bundle",
        "--cli-read-timeout",
        "--cli-connect-timeout",
        "--page-size",
        "--max-items",
        "--starting-token",
        "--cli-binary-format",
    }
)
_FLAG_OPTIONS = frozenset(
    {"--debug", "--no-paginate", "--no-cli-pager", "--no-cli-auto-prompt", "--cli-auto-prompt"}
)
#: Never "read", wherever they appear: they send the request somewhere
#: else, drop TLS checks or signing, or hide the real arguments in a file.
_NEVER_READ_OPTIONS = frozenset(
    {
        "--endpoint-url",
        "--no-sign-request",
        "--no-verify-ssl",
        "--cli-input-json",
        "--cli-input-yaml",
    }
)
#: Read-shaped calls that return credentials or secrets. They need approval
#: like any mutation.
_SECRET_OR_FILE_READS = frozenset(
    {
        ("secretsmanager", "get-secret-value"),
        ("secretsmanager", "batch-get-secret-value"),
        ("ssm", "get-parameter"),
        ("ssm", "get-parameters"),
        ("ssm", "get-parameters-by-path"),
        ("ssm", "get-parameter-history"),
        ("sts", "get-session-token"),
        ("sts", "get-federation-token"),
        ("ecr", "get-login-password"),
        ("ecr", "get-authorization-token"),
        ("codeartifact", "get-authorization-token"),
        ("eks", "get-token"),
        ("rds", "generate-db-auth-token"),
        ("cognito-identity", "get-credentials-for-identity"),
        ("lambda", "get-function"),
        ("redshift", "get-cluster-credentials"),
        ("redshift", "get-cluster-credentials-with-iam"),
        ("redshift-serverless", "get-credentials"),
        ("lightsail", "get-instance-access-details"),
        ("lightsail", "get-relational-database-master-user-password"),
        ("gamelift", "get-instance-access"),
        ("gamelift", "get-compute-access"),
        ("gamelift", "get-compute-auth-token"),
        ("cognito-identity", "get-open-id-token"),
        ("cognito-identity", "get-open-id-token-for-developer-identity"),
        ("cognito-idp", "describe-user-pool-client"),
        ("sso", "get-role-credentials"),
        ("connect", "get-federation-token"),
        ("emr-containers", "get-managed-endpoint-session-credentials"),
        ("apigateway", "get-api-key"),
        ("apigateway", "get-api-keys"),
        ("appsync", "list-api-keys"),
        ("ec2", "get-password-data"),
        ("emr", "get-cluster-session-credentials"),
        # Pre-signed download links.
        ("lambda", "get-layer-version"),
        ("lambda", "get-layer-version-by-arn"),
        ("ecr", "get-download-url-for-layer"),
        # User data comes back base64-encoded, which secret redaction
        # can't see through, and it is where bootstrap secrets live.
        ("ec2", "describe-instance-attribute"),
        ("ec2", "describe-launch-template-versions"),
        ("autoscaling", "describe-launch-configurations"),
    }
)
#: Reads that return stored data (table items, stream records, query
#: results, repository files) rather than configuration. Output is
#: secret-redacted, but redaction can't recognise customer data.
_DATA_READS = frozenset(
    {
        ("dynamodb", "get-item"),
        ("dynamodb", "batch-get-item"),
        ("dynamodbstreams", "get-records"),
        ("kinesis", "get-records"),
        ("athena", "get-query-results"),
        ("redshift-data", "get-statement-result"),
        ("codecommit", "get-file"),
        ("codecommit", "get-blob"),
    }
)
#: Read-shaped operations that take an ``outfile`` argument and write the
#: response body to a path of the caller's choosing. Generated from the
#: service definitions bundled with AWS CLI 2.35.11: every operation whose
#: output payload is a blob (that is what makes the CLI add ``outfile``)
#: and whose name starts with a read prefix. Regenerate when bumping it.
_OUTFILE_READS = frozenset(
    {
        ("agenttoolkit", "get-skill-file"),
        ("apigateway", "get-export"),
        ("apigateway", "get-sdk"),
        ("appconfig", "get-configuration"),
        ("appconfig", "get-hosted-configuration-version"),
        ("appconfigdata", "get-latest-configuration"),
        ("appsync", "get-introspection-schema"),
        ("cloudfront", "get-connection-function"),
        ("cloudfront", "get-function"),
        ("codeartifact", "get-package-version-asset"),
        ("codeguruprofiler", "get-profile"),
        ("datazone", "get-lineage-event"),
        ("ebs", "get-snapshot-block"),
        ("geo-maps", "get-glyphs"),
        ("geo-maps", "get-sprites"),
        ("geo-maps", "get-static-map"),
        ("geo-maps", "get-style-descriptor"),
        ("geo-maps", "get-tile"),
        ("glacier", "get-job-output"),
        ("iot-data", "get-thing-shadow"),
        ("iotwireless", "get-position-estimate"),
        ("iotwireless", "get-resource-position"),
        ("kinesis-video-archived-media", "get-clip"),
        ("kinesis-video-archived-media", "get-media-for-fragment-list"),
        ("kinesis-video-media", "get-media"),
        ("lakeformation", "get-work-unit-results"),
        ("location", "get-map-glyphs"),
        ("location", "get-map-sprites"),
        ("location", "get-map-style-descriptor"),
        ("location", "get-map-tile"),
        ("medialive", "describe-input-device-thumbnail"),
        ("mediastore-data", "get-object"),
        ("medical-imaging", "get-image-frame"),
        ("medical-imaging", "get-image-set-metadata"),
        ("omics", "get-read-set"),
        ("omics", "get-reference"),
        ("s3api", "get-object"),
        ("s3api", "get-object-annotation"),
        ("s3api", "get-object-torrent"),
        ("sagemaker-geospatial", "get-tile"),
        ("schemas", "get-code-binding-source"),
        ("tnb", "get-sol-function-package-content"),
        ("tnb", "get-sol-function-package-descriptor"),
        ("tnb", "get-sol-network-package-content"),
        ("tnb", "get-sol-network-package-descriptor"),
        ("workmailmessageflow", "get-raw-message-content"),
    }
)
_APPROVAL_READS = _SECRET_OR_FILE_READS | _DATA_READS | _OUTFILE_READS


def _service_and_operation(argv: list[str]) -> tuple[str, str, list[str]] | None:
    """``(service, operation, the operation's own arguments)``.

    The first two positional words, skipping global options and their
    values. None when an option we don't know appears before the
    operation — we can't tell whether it takes a value, so the caller
    must assume the worst.
    """
    positionals: list[str] = []
    i = 0
    while i < len(argv) and len(positionals) < 2:
        tok = argv[i]
        if tok.startswith("-"):
            name = tok.split("=", 1)[0]
            if name in _VALUE_OPTIONS:
                i += 1 if "=" in tok else 2
                continue
            if name in _FLAG_OPTIONS:
                i += 1
                continue
            return None
        positionals.append(tok.lower())
        i += 1
    if len(positionals) != 2:
        return None
    return positionals[0], positionals[1], argv[i:]


def _reads_local_file(argv: list[str]) -> bool:
    """A ``file://`` / ``fileb://`` value: the CLI loads that local file
    and sends its contents to AWS as the parameter — a way to read files
    outside the project sandbox."""
    return any("file://" in tok or "fileb://" in tok for tok in argv)


def _has_stray_path(rest: list[str]) -> bool:
    """A path-looking argument that isn't the value of an option.

    ``_OUTFILE_READS`` lists the operations known to write a file, but a
    newer CLI can add more; a bare path after the operation is the sign
    of one. The first word after ``--option`` is that option's value
    (``--log-group-name /aws/lambda/fn`` is fine); anything after that
    is only questioned when it looks like a path.
    """
    expecting_value = False
    for tok in rest:
        if tok.startswith("-"):
            name = tok.split("=", 1)[0]
            expecting_value = "=" not in tok and name not in _FLAG_OPTIONS
            continue
        if expecting_value:
            expecting_value = False
            continue
        if tok.startswith(("/", "~", ".")) or "/" in tok or "\\" in tok:
            return True
    return False


def classify(command: str | list[str]) -> str:
    """Return ``"read"``, ``"mutate"`` or ``"destructive"`` for an AWS command.

    Conservative: anything not recognisably read-only is a mutation, so
    a typo, an unknown service or an unfamiliar option can never pass as
    read-only. "read" is used to colour the approval card and to decide
    what may run without asking, so it must also exclude reads that
    return secrets or write files.
    """
    argv = split_command(command) if isinstance(command, str) else list(command)
    parsed = _service_and_operation(argv)
    if parsed is None:
        return "mutate"
    service, verb, rest = parsed
    # Destructive wins over everything below, so the warning colour shows.
    if service == "s3" and verb in _S3_DESTRUCTIVE_VERBS:
        return "destructive"
    if service != "s3" and verb.startswith(_DESTRUCTIVE_VERB_PREFIXES):
        return "destructive"
    if any(tok.split("=", 1)[0] in _NEVER_READ_OPTIONS for tok in argv):
        return "mutate"
    if (service, verb) in _APPROVAL_READS:
        return "mutate"
    if _reads_local_file(argv):
        return "mutate"
    if service == "s3":
        return "read" if verb in _S3_READ_VERBS else "mutate"
    if service == "sts":
        return "read" if verb == "get-caller-identity" else "mutate"
    if service == "configure":
        # ``configure get aws_secret_access_key`` prints the secret.
        return "read" if verb in ("list", "list-profiles") else "mutate"
    if service == "logs" and verb == "tail":
        # Its one positional is the log group, which looks like a path.
        return "mutate" if _has_stray_path(rest[1:]) else "read"
    if _has_stray_path(rest):
        return "mutate"
    if verb.startswith(_READ_VERB_PREFIXES):
        return "read"
    return "mutate"


def explain_error(stderr: str) -> str:
    """Turn the CLI's stderr into a one-line hint the user can act on."""
    text = (stderr or "").strip()
    low = text.lower()
    issue = diagnose(text)
    if issue.kind == "denied":
        # Name what was refused: it is the one thing needed to fix the policy.
        action = re.search(r"not authorized to perform: ([A-Za-z0-9-]+:[A-Za-z0-9*]+)", text)
        if action:
            return f"Access denied — this profile lacks permission for {action.group(1)}."
        operation = re.search(r"when calling the (\w+) operation", text)
        if operation:
            return f"Access denied — this profile isn't allowed to call {operation.group(1)}."
        return "Access denied — this profile lacks permission for that call."
    if issue.kind != "unknown":
        return issue.hint
    if "invalid choice" in low or "argument command: invalid" in low:
        return "Unknown AWS command — check the service and sub-command names."
    # These codes carry meaning for resource summaries. Vendor messages and
    # credential helper stderr can contain arbitrary private data, even on line one.
    for code in (
        "DBSnapshotAlreadyExists",
        "DBClusterSnapshotAlreadyExists",
        "LifecyclePolicyNotFoundException",
        "RepositoryPolicyNotFoundException",
        "NoSuchPublicAccessBlockConfiguration",
        "ServerSideEncryptionConfigurationNotFound",
    ):
        if code in text:
            return code
    if "ResourceNotFoundException" in text:
        if "No cluster found" in text:
            return "ResourceNotFoundException: No cluster found."
        return "ResourceNotFoundException: AWS could not find this resource."
    return issue.hint


@dataclass(frozen=True)
class CliRuntime:
    """One local AWS executable and process environment for STS and interactive SSM."""

    executable: str
    cwd: str
    env: dict[str, str] = field(repr=False)

    @classmethod
    def capture(cls) -> CliRuntime:
        cwd = os.getcwd()
        env = dict(
            os.environ,
            AWS_PAGER="",
            TERM="xterm-256color",
            COLORTERM="truecolor",
            **_profile_paths(cwd),
        )
        executable = shutil.which("aws", path=env.get("PATH"))
        if not executable:
            raise FileNotFoundError("AWS CLI not installed")
        return cls(os.path.abspath(executable), cwd, env)

    def version(self) -> tuple[int, int, int] | None:
        """Probe only when the user opens profile setup. Never display raw CLI output."""
        try:
            result = subprocess.run(
                [self.executable, "--version"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=self.cwd,
                env=self.env,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        match = re.search(rb"aws-cli/(\d+)\.(\d+)\.(\d+)", result.stdout)
        if result.returncode or not match:
            return None
        return tuple(map(int, match.groups()))


class CliProcesses:
    """One cancellable group of CLI reads or logins. Never owns submitted mutations."""

    def __init__(self) -> None:
        self.stopped = Event()
        self._lock = Lock()
        self._active: set[subprocess.Popen] = set()

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        if proc.returncode is not None:
            return
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass  # Already exited, the worker will reap it.

    def stop(self) -> None:
        # Serialize shutdown with registration. The worker drains the pipes and
        # reaps its own child, so the GUI never joins a discovery thread.
        with self._lock:
            self.stopped.set()
            for proc in self._active:
                self._kill(proc)

    def execute(self, cmd, *, timeout, env, cwd) -> subprocess.CompletedProcess:
        with self._lock:
            if self.stopped.is_set():
                return subprocess.CompletedProcess(cmd, 130, "", "AWS request cancelled")
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                cwd=cwd,
                start_new_session=os.name == "posix",
            )
            self._active.add(proc)
        try:
            with proc:
                try:
                    stdout, stderr = proc.communicate(timeout=timeout)
                except BaseException:
                    self._kill(proc)
                    raise
                return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
        finally:
            with self._lock:
                self._active.discard(proc)


def run(
    args: list[str],
    *,
    profile: str = "",
    region: str = "",
    timeout: int = 30,
    json_output: bool = True,
    cwd: str | None = None,
    before_launch: Callable[[], None] | None = None,
    runtime: CliRuntime | None = None,
    processes: CliProcesses | None = None,
) -> tuple[str, int]:
    """Run ``aws <args>`` synchronously; returns (stdout-or-stderr, returncode).

    Runs on whatever thread calls it — the panel uses the thread
    bridge, the AI tool uses ``asyncio.to_thread``. ``cwd`` sets the
    working directory relative paths resolve against. A caller can raise in
    before_launch to cancel after CLI preparation, before process creation.
    """
    if runtime is None and not aws_available():
        return "Error: the AWS CLI (`aws`) is not installed on this machine.", 127
    cmd = [runtime.executable if runtime else "aws", *args]
    if profile and "--profile" not in args:
        cmd.extend(["--profile", profile])
    if region and "--region" not in args:
        cmd.extend(["--region", region])
    if json_output and "--output" not in args:
        cmd.extend(["--output", "json"])
    # A read may run in a disposable directory. Relative profile paths still
    # belong to the application directory used for discovery and sign-in.
    env = runtime.env if runtime else dict(os.environ, AWS_PAGER="", **_profile_paths())
    if runtime:
        cwd = runtime.cwd
    if before_launch is not None:
        before_launch()
    try:
        if processes is not None:
            result = processes.execute(cmd, timeout=timeout, env=env, cwd=cwd)
        else:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd
            )
    except subprocess.TimeoutExpired:
        return f"Error: AWS request timed out after {timeout}s", 124
    except OSError:
        return "Error: Could not run the AWS CLI. Check installation and permissions.", 126
    if result.returncode != 0:
        return f"Error: {explain_error(result.stderr or result.stdout)}", result.returncode
    return result.stdout.strip(), 0
