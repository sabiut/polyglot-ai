"""Signing in to Gemini with a different Google account (``core/ai/gemini_oauth.py``).

Disconnect only stops this app using the sign-in: Antigravity stays
signed in, and signing in again found the same account without opening
the browser. Changing account needs Antigravity itself signed out, and
the person has to be able to see which account it is.
"""

from __future__ import annotations

import subprocess

import pytest

from polyglot_ai.core.ai import gemini_oauth as agy
from polyglot_ai.core.ai import model_availability
from polyglot_ai.core.ai.gemini_oauth import GeminiOAuthClient
from polyglot_ai.core.bridge import EventBus

FIRST = "first.person@example.com"
SECOND = "second.person@example.org"


class _Cli:
    """Stands in for ``agy``: who is signed in, and what was run."""

    def __init__(self) -> None:
        self.who: str | None = FIRST  # None: nobody is signed in
        self.named = True  # whether the status line says who
        self.next = SECOND  # the account chosen in the browser
        self.logout_exit = 0
        self.logout_works = True
        self.logout_raises: Exception | None = None
        self.runs: list[tuple[list[str], dict]] = []

    def run(self, args, **kw):
        self.runs.append((list(args), kw))
        words = args[1:]
        if words == ["login", "--status"]:
            if self.who is None:
                return subprocess.CompletedProcess(args, 1, b"Not signed in.\n", b"")
            said = f"Signed in as {self.who} (Google OAuth).\n" if self.named else "Signed in.\n"
            return subprocess.CompletedProcess(args, 0, said.encode(), b"")
        if words == ["logout"]:
            if self.logout_raises is not None:
                raise self.logout_raises
            if self.logout_works:
                self.who = None
            return subprocess.CompletedProcess(args, self.logout_exit, b"", b"")
        if words == ["login"]:
            self.who = self.next
            return subprocess.CompletedProcess(args, 0, b"", b"")
        raise AssertionError(f"unexpected command: {args}")

    def ran(self, *words: str) -> list[dict]:
        return [kw for args, kw in self.runs if args[1:] == list(words)]

    def order(self) -> list[str]:
        return [" ".join(args[1:]) for args, _kw in self.runs]


@pytest.fixture
def cli(monkeypatch, tmp_path):
    state = _Cli()
    monkeypatch.setattr(agy, "_DISABLED", tmp_path / "disabled")
    monkeypatch.setattr(agy.shutil, "which", lambda name: "/bin/agy" if name == "agy" else None)
    monkeypatch.setattr(subprocess, "run", state.run)
    return state


# ── Who is signed in ─────────────────────────────────────────────────


def test_the_account_antigravity_is_signed_in_as_can_be_shown(cli):
    assert GeminiOAuthClient.signed_in_account() == FIRST


def test_an_address_is_shown_in_lower_case_like_the_record_keeps_it(cli):
    cli.who = "First.Person@Example.com"

    assert GeminiOAuthClient.signed_in_account() == FIRST


def test_signed_in_without_a_name_is_not_the_same_as_signed_out(cli):
    cli.named = False
    assert GeminiOAuthClient.signed_in_account() == ""

    cli.who = None
    assert GeminiOAuthClient.signed_in_account() is None


def test_with_no_cli_nobody_is_signed_in(cli, monkeypatch):
    monkeypatch.setattr(agy.shutil, "which", lambda name: None)

    assert GeminiOAuthClient.signed_in_account() is None
    assert cli.runs == []


def test_the_record_is_still_kept_under_a_fingerprint_not_the_address(cli):
    signed_in, who = agy._sign_in()

    assert signed_in
    assert who == model_availability.fingerprint("antigravity", FIRST)
    assert FIRST not in who and "@" not in who


def test_a_client_does_not_hold_the_address(cli):
    client = GeminiOAuthClient(EventBus())

    assert client.is_authenticated
    assert FIRST not in repr(vars(client))


# ── Signing Antigravity out ──────────────────────────────────────────


def test_signing_out_of_the_cli_runs_its_logout(cli):
    assert GeminiOAuthClient.sign_out_of_cli() is True

    assert cli.order() == ["logout", "login --status"]
    assert GeminiOAuthClient.signed_in_account() is None


def test_the_logout_cannot_wait_on_a_question_or_run_for_ever(cli):
    GeminiOAuthClient.sign_out_of_cli()

    (kw,) = cli.ran("logout")
    assert kw["stdin"] is subprocess.DEVNULL
    assert 0 < kw["timeout"] <= 60
    assert kw["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"


def test_the_logout_runs_with_the_same_filtered_environment(cli, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "a-key-that-would-be-billed")

    GeminiOAuthClient.sign_out_of_cli()

    (kw,) = cli.ran("logout")
    assert "GEMINI_API_KEY" not in kw["env"]


def test_a_logout_that_leaves_the_account_signed_in_is_a_failure(cli):
    """Else the sign-in that follows would quietly be the same account."""
    cli.logout_works = False
    cli.logout_exit = 1

    assert GeminiOAuthClient.sign_out_of_cli() is False


def test_a_logout_is_judged_by_who_is_signed_in_not_by_its_exit_code(cli):
    cli.logout_exit = 1  # it complained, and signed out all the same

    assert GeminiOAuthClient.sign_out_of_cli() is True

    cli.who, cli.logout_exit, cli.logout_works = FIRST, 0, False  # the reverse
    assert GeminiOAuthClient.sign_out_of_cli() is False


@pytest.mark.parametrize(
    "error",
    [subprocess.TimeoutExpired("agy", 30), OSError("no such file")],
    ids=["timed-out", "could-not-start"],
)
def test_a_logout_that_cannot_run_is_a_failure_not_a_crash(cli, error):
    cli.logout_raises = error

    assert GeminiOAuthClient.sign_out_of_cli() is False


def test_with_no_cli_there_is_nothing_to_sign_out_of(cli, monkeypatch):
    monkeypatch.setattr(agy.shutil, "which", lambda name: None)

    assert GeminiOAuthClient.sign_out_of_cli() is False
    assert cli.runs == []


def test_disconnect_alone_still_leaves_antigravity_signed_in(cli):
    GeminiOAuthClient(EventBus(), check=False).logout()

    assert cli.ran("logout") == []
    assert GeminiOAuthClient.signed_in_account() == FIRST


# ── And in again as someone else ─────────────────────────────────────


def test_without_a_sign_out_signing_in_again_is_the_same_account(cli):
    """What made switching impossible from the two buttons alone."""
    GeminiOAuthClient(EventBus(), check=False).logout()

    assert GeminiOAuthClient.run_login() is True

    assert cli.ran("login") == []  # no browser, so no chance to choose
    assert GeminiOAuthClient.signed_in_account() == FIRST


def test_after_a_sign_out_signing_in_opens_the_browser_for_another_account(cli):
    GeminiOAuthClient(EventBus(), check=False).logout()

    assert GeminiOAuthClient.sign_out_of_cli() is True
    assert GeminiOAuthClient.run_login() is True

    assert len(cli.ran("login")) == 1
    assert GeminiOAuthClient.signed_in_account() == SECOND
    assert GeminiOAuthClient(EventBus()).is_authenticated  # connected here again


def test_a_browser_sign_in_that_is_abandoned_leaves_nobody_signed_in(cli):
    GeminiOAuthClient(EventBus(), check=False).logout()
    GeminiOAuthClient.sign_out_of_cli()
    cli.next = None  # the browser tab was closed

    assert GeminiOAuthClient.run_login() is False
    assert not GeminiOAuthClient(EventBus()).is_authenticated


def test_the_provider_in_use_sees_the_other_account_as_a_new_sign_in(cli):
    """Its models and its hidden-model record are the new account's."""
    live = GeminiOAuthClient(EventBus())
    before = live._signed_in_as()
    live._listed.add("gemini-4-neon-xhigh")

    live.logout()
    GeminiOAuthClient.sign_out_of_cli()
    GeminiOAuthClient.run_login()
    live.reload_tokens()

    assert live.is_authenticated
    account, generation = live._signed_in_as()
    assert account == GeminiOAuthClient(EventBus()).account_key  # the second account's
    assert account != before[0] and generation > before[1]
    assert live._listed == set()


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired("agy", 10), OSError("unavailable")])
def test_failed_status_cannot_confirm_logout_or_start_login(cli, monkeypatch, failure):
    def run(args, **kw):
        if args[1:] == ["login", "--status"]:
            raise failure
        return cli.run(args, **kw)

    cli.logout_works = False
    cli.logout_exit = 1
    monkeypatch.setattr(subprocess, "run", run)
    GeminiOAuthClient(EventBus(), check=False).logout()
    assert not GeminiOAuthClient.sign_out_of_cli()
    assert not GeminiOAuthClient.run_login()
    assert agy._DISABLED.exists()
    assert cli.order() == ["logout"]


@pytest.mark.parametrize("message", [b"", b"Error: failed to read credentials"])
def test_unspecified_status_error_is_not_signed_out(cli, monkeypatch, message):
    monkeypatch.setattr(
        subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, 1, b"", message)
    )
    with pytest.raises(agy.StatusUnavailable):
        GeminiOAuthClient.signed_in_account()
    assert not GeminiOAuthClient.sign_out_of_cli()
