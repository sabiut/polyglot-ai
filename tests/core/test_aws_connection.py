"""Connection diagnosis and SSO metadata, without any user account."""

import pytest

from polyglot_ai.core import aws_cli
from polyglot_ai.core.aws_connection import diagnose


@pytest.mark.parametrize(
    "stderr,kind",
    [
        (
            "aws: [ERROR]: An error occurred (InvalidClientTokenId) when calling GetCallerIdentity",
            "InvalidClientTokenId",
        ),
        ("An error occurred (UnrecognizedClientException)", "invalid"),
        ("SignatureDoesNotMatch", "invalid"),
        ("The config profile (demo) could not be found", "profile"),
        ("Unable to locate credentials", "credentials"),
        ("ExpiredTokenException", "expired"),
        (
            "The SSO session associated with this profile has expired or is otherwise invalid",
            "expired",
        ),
        ("Error loading SSO Token: Token for work does not exist", "expired"),
        ("Could not connect to the endpoint URL", "network"),
        ("Connect timeout on endpoint URL", "timeout"),
        ("Read timeout on endpoint URL", "timeout"),
        ("get-caller-identity timed out after 30s", "timeout"),
        ("Temporary failure in name resolution", "dns"),
        ("Failed to connect to proxy URL", "proxy"),
        ("SSL validation failed for https://example.invalid", "tls"),
        ("RequestLimitExceeded", "throttled"),
        ("ThrottlingException", "throttled"),
        ("You must specify a region", "region"),
        ("AccessDeniedException", "denied"),
        ("AWS CLI not installed", "cli"),
        ("An unrecognised failure", "unknown"),
    ],
)
def test_raw_and_cli_errors_share_diagnosis(stderr, kind):
    raw = stderr + " token=NEVER_SHARE"
    issue = diagnose(raw)
    assert issue.kind == kind
    assert issue == diagnose("Error: " + aws_cli.explain_error(raw))
    assert issue.transient == (kind in {"network", "throttled", "timeout", "dns", "proxy"})
    assert "NEVER_SHARE" not in issue.diagnostic(sso=True)


def test_sso_profile_resolves_sources_and_stops_at_cycles(tmp_path, monkeypatch):
    config = tmp_path / "config"
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    config.write_text(
        "[default]\nsso_session = team\n[profile legacy]\nsso_start_url = https://example.com\n"
        "[profile role]\nsource_profile = legacy\n[profile loop]\nsource_profile = loop\n"
        "[profile ordinary]\nregion = us-east-1\n[sso-session team]\nsso_region = eu-west-1\n"
    )
    assert aws_cli.sso_profile("") == "default"
    assert aws_cli.sso_profile("role") == "legacy"
    for name in ("loop", "ordinary", "missing", "team"):
        assert aws_cli.sso_profile(name) == ""
    config.write_text("broken")
    assert not aws_cli.sso_profile("default")


def test_interactive_login_does_not_return_browser_codes(monkeypatch):
    calls = []

    def fake(argv, **kwargs):
        calls.append((argv, kwargs))
        return "browser authorization code", 1

    monkeypatch.setattr(aws_cli, "run", fake)
    assert not aws_cli.sign_in("--debug")
    assert aws_cli.sign_in("work role") is False
    assert calls == [
        (
            ["sso", "login"],
            {"profile": "work role", "timeout": 180, "json_output": False, "processes": None},
        )
    ]


@pytest.mark.parametrize(
    "arn",
    [
        "arn:aws:iam::123456789012:root",
        "arn:aws-cn:iam::123456789012:user/team/sam",
        "arn:aws-us-gov:sts::123456789012:assumed-role/Support/sam@example.org",
        "arn:aws:sts::123456789012:federated-user/sam",
    ],
)
def test_context_accepts_caller_forms_and_retires_all_snapshots(arn):
    from polyglot_ai.core.aws_connection import AwsConnectionContext

    ident = {"Account": "123456789012", "Arn": arn}
    initial = AwsConnectionContext("work", "eu-west-1")
    assert not initial.authenticated
    verified = initial.verified(ident, False)
    assert verified.matches(ident) and verified.verified_at is not None
    production = verified.with_production(True)
    assert verified.policy_changed.is_set() and production.production
    assert production.verified_at == verified.verified_at
    new = production.invalidate("other", "us-west-2")
    assert new.generation == 1 and not new.authenticated
    assert not verified.matches(ident) and not production.authenticated


def test_consent_and_delivery_have_different_lifetimes():
    from polyglot_ai.core.aws_connection import AwsConnectionContext

    identity = {"Account": "123456789012", "Arn": "arn:aws:iam::123456789012:root"}
    context = AwsConnectionContext("work", "us-east-1").verified(identity, False)
    assert context.permits_action(False) and not context.permits_action(True)
    marked = context.with_production(True)
    assert context.owns(marked) and not context.permits_action(False)
    assert marked.permits_action(True)
    refreshed = marked.verified(identity, True)
    assert marked.owns(refreshed)
    replacement = refreshed.invalidate("work", "us-east-1").verified(identity, True)
    assert not marked.owns(replacement) and not marked.permits_action(True)


def test_cancel_cli_at_process_boundary(monkeypatch):
    monkeypatch.setattr(aws_cli, "aws_available", lambda: True)
    monkeypatch.setattr(aws_cli.subprocess, "run", lambda *a, **kw: pytest.fail("launched"))

    def cancel():
        raise RuntimeError("consent expired")

    with pytest.raises(RuntimeError, match="consent expired"):
        aws_cli.run(["eks", "update-kubeconfig", "--name", "demo"], before_launch=cancel)


def test_panel_process_timeout_reaps_child_and_keeps_other_checks_available(tmp_path):
    import os
    import sys

    runtime = aws_cli.CliRuntime(sys.executable, str(tmp_path), dict(os.environ))
    scope = aws_cli.CliProcesses()
    message, code = aws_cli.run(
        ["-c", "import time; time.sleep(10)"],
        runtime=runtime,
        json_output=False,
        timeout=0.1,
        processes=scope,
    )
    assert code == 124 and "timed out" in message
    assert not scope._active
    assert aws_cli.run(
        ["-c", "print('ok')"], runtime=runtime, json_output=False, processes=scope
    ) == ("ok", 0)
    scope.stop()
    scope.stop()
    assert (
        aws_cli.run(["-c", "print('late')"], runtime=runtime, json_output=False, processes=scope)[1]
        == 130
    )


def test_caller_checks_order_failures_and_preserve_preflight_boundaries():
    from polyglot_ai.core.aws_connection import AwsConnectionContext

    identity = {"Account": "123456789012", "Arn": "arn:aws:iam::123456789012:root"}
    owner = AwsConnectionContext("work", "us-east-1").verified(identity, False, checked_at=1)
    checks = owner.checks
    checks.reject(3)
    checks.confirmed(2)  # earlier success delivered after the failure
    assert owner.authenticated and not owner.can_dispatch()
    assert not owner.permits_action(False)
    refreshed = owner.verified(identity, False, checked_at=4)
    assert refreshed.can_dispatch(4) and refreshed.permits_action(False)
    assert not refreshed.can_dispatch(2)
    checks.reject(2.5)  # an older failure cannot invalidate the recovery
    assert refreshed.can_dispatch(4) and checks.superseded(3)
    replacement = refreshed.invalidate("work", "us-east-1").verified(identity, False, checked_at=5)
    checks.reject(6)
    assert replacement.can_dispatch() and not refreshed.can_dispatch()


def test_caller_checks_permutations_keep_the_latest_rejection_independent():
    from itertools import permutations, product
    from polyglot_ai.core.aws_connection import CallerChecks

    for outcomes in product([False, True], repeat=5):
        for order in permutations(range(5)):
            checks = CallerChecks()
            confirmed = rejected = 0
            for index in order:
                started = index + 1
                if outcomes[index]:
                    checks.confirmed(started)
                    confirmed = max(confirmed, started)
                else:
                    checks.reject(started)
                    rejected = max(rejected, started)
                assert checks.permits() == (confirmed > rejected)
                for preflight in range(1, 6):
                    assert checks.permits(preflight) == (
                        confirmed > rejected and preflight > rejected
                    )


def test_post_read_check_cannot_clear_an_intervening_rejection():
    from polyglot_ai.core.aws_connection import CallerChecks

    checks = CallerChecks()
    checks.confirmed(1)
    checks.reject(2)
    checks.confirmed(3, since=1)
    assert not checks.permits() and not checks.superseded(2)
    checks.confirmed(4)
    assert checks.permits(4) and not checks.permits(1)


@pytest.mark.parametrize(
    "header", ["profile\tdev", "profile    dev", 'profile "dev"', "profile 'dev'"]
)
def test_profile_metadata_uses_cli_header_grammar(tmp_path, monkeypatch, header):
    config = tmp_path / "config"
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    config.write_text(
        f"[{header}]\nregion=eu-west-1\nsso_session=corp\n[profile unquoted words]\nregion=eu-west-2\n"
    )
    assert aws_cli.list_profiles(strict=True) == ["dev"]
    assert aws_cli.profile_region("dev") == "eu-west-1"
    assert aws_cli.sso_target("dev") == ("dev", "session:corp")


@pytest.mark.parametrize(
    "raw,kind",
    [
        ("Error loading login session token: Please reauthenticate with 'aws login'.", "console"),
        ("Error when retrieving credentials from custom-process: token=PRIVATE", "provider"),
        ("Credential process failed: access denied token=PRIVATE", "provider"),
    ],
)
def test_private_provider_failures_invalidate_auth_and_round_trip(raw, kind):
    safe = aws_cli.explain_error(raw)
    assert "PRIVATE" not in safe
    assert diagnose(safe).kind == kind and diagnose(safe).authentication_failed
    assert not diagnose(safe).transient
