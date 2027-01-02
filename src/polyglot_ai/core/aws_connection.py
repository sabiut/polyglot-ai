"""AWS account bindings and safe, locally authored connection diagnostics."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from itertools import count
from threading import Event, Lock
from typing import Literal


def valid_identity(identity: object) -> bool:
    """Require a caller ARN in the returned account, including non-commercial partitions."""
    if not isinstance(identity, dict):
        return False
    account, arn = identity.get("Account"), identity.get("Arn")
    if not isinstance(account, str) or not re.fullmatch(r"[0-9]{12}", account):
        return False
    if not isinstance(arn, str):
        return False
    parts = arn.split(":", 5)
    if len(parts) != 6 or parts[0] != "arn" or parts[3] or parts[4] != account:
        return False
    if not re.fullmatch(r"aws(?:-[a-z0-9]+)*", parts[1]):
        return False
    principal = parts[5]
    if parts[2] == "iam":
        return principal == "root" or bool(
            re.fullmatch(r"user/(?:[^/\s]+/)*[\w+=,.@-]+", principal, re.ASCII)
        )
    return parts[2] == "sts" and bool(
        re.fullmatch(
            r"(?:assumed-role/[\w+=,.@-]+/|federated-user/)[\w+=,.@-]+", principal, re.ASCII
        )
    )


_request_order = count(1)
_order_lock = Lock()


def next_request_order() -> int:
    """Give concurrent AWS operations a strict start order even on the same clock tick.

    Reservations, caller probes and service reads can cross worker threads
    and account bindings. They must all use the same sequence.
    """
    with _order_lock:
        return next(_request_order)


class CallerChecks:
    """Order caller and service evidence by request start, independently of delivery.

    The latest confirmation determines whether new work can start. Even a
    delayed rejection invalidates work that started before that rejection.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._confirmed = 0
        self._rejected = 0

    def confirmed(self, started: int, *, since: int | None = None) -> None:
        with self._lock:
            # The final STS probe of a failed read cannot recover its own
            # credentials. Recovery requires a fresh independent check.
            if since is None or since > self._rejected:
                self._confirmed = max(started, self._confirmed)

    def reject(self, started: int) -> None:
        with self._lock:
            self._rejected = max(started, self._rejected)

    def permits(self, checked_at: int | None = None) -> bool:
        """Check a particular preflight, or the current connection for new work."""
        with self._lock:
            return self._confirmed > self._rejected and (
                checked_at is None or checked_at > self._rejected
            )

    def superseded(self, started: int) -> bool:
        with self._lock:
            return started < max(self._confirmed, self._rejected)


@dataclass(frozen=True)
class AwsConnectionContext:
    """A panel account binding. Workers can observe invalidation without touching Qt."""

    profile: str
    region: str
    generation: int = 0
    account: str = ""
    arn: str = ""
    production: bool = False
    verified_at: int | None = None
    checks: CallerChecks = field(default_factory=CallerChecks, compare=False, repr=False)
    retired: Event = field(default_factory=Event, compare=False, repr=False)
    policy_changed: Event = field(default_factory=Event, compare=False, repr=False)
    shutdown: Event = field(default_factory=Event, compare=False, repr=False)

    @property
    def authenticated(self) -> bool:
        return (
            self.verified_at is not None
            and not self.retired.is_set()
            and not self.shutdown.is_set()
        )

    def owns(self, active: AwsConnectionContext) -> bool:
        """Same live binding, including across a refresh of the same caller."""
        return (
            self.retired is active.retired
            and self.authenticated
            and (self.profile, self.region, self.account, self.arn)
            == (active.profile, active.region, active.account, active.arn)
        )

    def can_dispatch(self, checked_at: int | None = None) -> bool:
        # A live binding can still receive a newer STS result while blocked.
        return self.authenticated and self.checks.permits(checked_at)

    def permits_action(self, production: bool) -> bool:
        """A policy change invalidates consent even if the flag is toggled back."""
        return (
            self.can_dispatch()
            and not self.policy_changed.is_set()
            and self.production == production
        )

    def matches(self, identity: dict | None) -> bool:
        return (
            self.authenticated
            and identity is not None
            and self.account == identity.get("Account")
            and self.arn == identity.get("Arn")
        )

    def verified(
        self,
        identity: dict,
        production: bool,
        *,
        checked_at: int | None = None,
        checks: CallerChecks | None = None,
    ) -> AwsConnectionContext:
        if not valid_identity(identity):
            raise ValueError("Invalid AWS caller identity")
        when = next_request_order() if checked_at is None else checked_at
        checks = checks or self.checks
        checks.confirmed(when)
        return replace(
            self.with_production(production),
            account=identity["Account"],
            arn=identity["Arn"],
            verified_at=when,
            checks=checks,
        )

    def with_production(self, marked: bool) -> AwsConnectionContext:
        if marked == self.production:
            return self
        self.policy_changed.set()
        return replace(self, production=marked, policy_changed=Event())

    def invalidate(self, profile: str, region: str) -> AwsConnectionContext:
        self.retired.set()
        return AwsConnectionContext(profile, region, self.generation + 1, shutdown=self.shutdown)


@dataclass(frozen=True)
class Issue:
    kind: str
    title: str
    hint: str
    transient: bool = False

    @property
    def authentication_failed(self) -> bool:
        return self.kind in {
            "expired",
            "invalid",
            "InvalidClientTokenId",
            "credentials",
            "profile",
            "console",
            "provider",
        }

    @property
    def offers_login(self) -> bool:
        return self.kind in {
            "invalid",
            "InvalidClientTokenId",
            "credentials",
            "expired",
            "login",
            "console",
            "unknown",
        }

    def diagnostic(self, *, sso: bool) -> str:
        method = "SSO configured" if sso else "AWS CLI profile"
        return f"AWS connection · {method}\n{self.kind} · {self.title}\n{self.hint}"


@dataclass
class IdentityAttempt:
    """Initial STS check only. The worker publishes a stage without touching Qt."""

    test_only: bool
    retrying: bool
    stage: Literal["queued", "running", "timeout", "returned"] = "queued"

    def deadline_issue(self) -> Issue:
        if self.stage == "queued":
            return Issue(
                "startup",
                "Connection check stalled",
                "Polyglot could not start the AWS CLI check after two attempts. Restart Polyglot and try again.",
            )
        if self.stage == "returned":
            return Issue(
                "delivery",
                "Could not display the connection result",
                "The AWS CLI finished, but Polyglot could not display its result in time. Retry the check or restart Polyglot.",
            )
        reason = (
            "The AWS CLI reported a timeout."
            if self.stage == "timeout"
            else "The AWS CLI did not return an identity result in time."
        )
        return Issue(
            "timeout",
            "Connection timed out",
            f"{reason} The automatic retry also timed out. Check the region and network, then test the connection again.",
        )


# Recognise both raw CLI errors and the one-line hints returned by aws_cli.run.
_RULES = (
    (
        Issue(
            "provider",
            "Credential provider failed",
            "Check your external credential provider, then test the connection again.",
        ),
        r"error when retrieving credentials from (?:custom-process|credential_process)|"
        r"credential[_ ]process (?:failed|returned|reported)|credentialretrievalerror",
    ),
    (
        Issue(
            "console",
            "AWS Console sign-in required",
            "Sign in again with AWS Console for this profile, then retry.",
        ),
        r"error loading login session token|(?:login session|login token).*(?:invalid|expired|not found)|"
        r"(?:reauthenticate|log in again|sign in again).*aws login",
    ),
    (
        Issue(
            "changed",
            "AWS identity changed",
            "The account or caller changed. Reload resources and review the new identity before continuing.",
        ),
        r"^AWS identity changed$",
    ),
    (
        Issue(
            "malformed",
            "Cannot verify AWS identity",
            "AWS returned an incomplete or inconsistent caller identity. Check the profile and retry.",
        ),
        r"^Invalid AWS caller identity$",
    ),
    (
        Issue("cli", "AWS CLI missing", "Install the AWS CLI, then reload profiles."),
        r"aws cli.*(?:not installed|isn't installed)",
    ),
    (
        Issue(
            "profile", "Profile unavailable", "Reload profiles and choose an existing AWS profile."
        ),
        r"(?:config )?profile .*could not be found|profile .*not found",
    ),
    (
        Issue(
            "credentials",
            "Credentials missing",
            "No AWS credentials found. Configure a profile with aws configure or your organization's sign-in method.",
        ),
        r"unable to locate credentials|no (?:aws )?credentials|partial credentials",
    ),
    (
        Issue(
            "expired",
            "Session expired",
            "Your AWS session has expired. Sign in again or refresh your temporary credentials.",
        ),
        r"expiredtoken|token (?:has |is )?expired|sso session.*(?:expired|invalid)|session has expired|"
        r"error loading sso token|token has expired and refresh failed|session token.*expired",
    ),
    (
        Issue(
            "InvalidClientTokenId",
            "Authentication failed",
            "AWS rejected this profile's security token. Check the profile and refresh its credentials.",
        ),
        r"invalidclienttokenid",
    ),
    (
        Issue(
            "invalid",
            "Authentication failed",
            "AWS rejected the credentials for this profile. Check the selected profile and refresh its credentials.",
        ),
        r"unrecognizedclientexception|invalidaccesskeyid|invalidtoken|"
        r"security token included in the request is invalid|signaturedoesnotmatch|invalidsignatureexception",
    ),
    (
        Issue(
            "denied",
            "Access denied",
            "Check the role and the permission required for this operation.",
        ),
        r"access ?denied|not authorized|unauthorizedoperation",
    ),
    (
        Issue(
            "region",
            "Check the region",
            "No valid region set. Choose a region above or run aws configure.",
        ),
        r"you must specify a region|invalid region|invalid endpoint|provided region_name|no region set",
    ),
    (
        Issue(
            "throttled",
            "AWS is busy",
            "AWS throttled the request. Wait a moment before retrying.",
            True,
        ),
        r"throttl|requestlimitexceeded|toomanyrequests|slowdown|rate exceeded",
    ),
    (
        Issue(
            "tls",
            "AWS certificate check failed",
            "Check your system clock and the certificate authority configured for the AWS CLI.",
        ),
        r"ssl validation failed|certificate.verify.failed|certificate verification failed",
    ),
    (
        Issue(
            "proxy",
            "Cannot reach the configured proxy",
            "Check the proxy settings used by the AWS CLI and whether the proxy is reachable.",
            True,
        ),
        r"(?:could not|failed to) connect to proxy|proxyconnectionerror",
    ),
    (
        Issue(
            "dns",
            "Cannot resolve the AWS address",
            "Check DNS and the selected region, then retry.",
            True,
        ),
        r"name or service not known|name resolution|nodename nor servname|getaddrinfo failed",
    ),
    (
        Issue(
            "timeout",
            "AWS request timed out",
            "The AWS CLI reported a timeout. Check the region and network connection, then retry.",
            True,
        ),
        r"timed out|(?:read|connect) timeout|requesttimeout",
    ),
    (
        Issue(
            "network",
            "Cannot reach AWS",
            "The AWS CLI could not reach the endpoint. Check the region and network connection, then retry.",
            True,
        ),
        r"could not connect to the endpoint|endpoint url|couldn't reach aws|"
        r"connection (?:reset|refused|closed)",
    ),
    (
        Issue(
            "login",
            "Sign-in incomplete",
            "Finish sign-in in your browser. If it didn't open, use aws sso login in a terminal for this profile.",
        ),
        r"sso login failed",
    ),
)

_UNKNOWN = Issue(
    "unknown",
    "Connection failed",
    "Check your AWS CLI configuration and test the connection again.",
)


def diagnose(error: str) -> Issue:
    text = (error or "").removeprefix("Error: ").strip()
    for issue, pattern in _RULES:
        if text == issue.hint or re.search(pattern, text, re.I):
            return issue
    return _UNKNOWN
