"""Settings → the Google card: which account it is, and changing to another.

Disconnect followed by Sign in with Google came back as the same
account, with no browser and nothing to say so: Antigravity had stayed
signed in. The card now names the account, asks before it takes one
that is already signed in, and can sign Antigravity out to choose
another.
"""

from __future__ import annotations

import asyncio

import pytest

from polyglot_ai.core.ai import gemini_oauth
from polyglot_ai.core.ai.gemini_oauth import GeminiOAuthClient
from polyglot_ai.core.ai.health import ProviderHealth
from polyglot_ai.core.ai.provider_manager import ProviderManager
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.settings import DEFAULTS
from polyglot_ai.ui.dialogs.settings_dialog import SettingsDialog

FIRST = "first.person@example.com"
SECOND = "second.person@example.org"


class _Settings:
    def get(self, key):
        return DEFAULTS.get(key)


class _Keyring:
    backend_ok = True

    def get_key(self, provider):
        return None


class _Antigravity:
    """Stands in for the CLI behind the card: who is signed in, and what was run."""

    def __init__(self, monkeypatch, tmp_path, *, who: str | None = FIRST) -> None:
        self.who = who
        self.next: str | None = SECOND  # chosen in the browser; None: the tab was closed
        self.sign_out_works = True
        self.did: list[str] = []
        monkeypatch.setattr(gemini_oauth, "_DISABLED", tmp_path / "disabled")
        monkeypatch.setattr(gemini_oauth, "_status", lambda: (self.who is not None, self.who or ""))
        client = GeminiOAuthClient
        monkeypatch.setattr(client, "is_cli_available", staticmethod(lambda: True))
        monkeypatch.setattr(client, "sign_out_of_cli", staticmethod(self._sign_out))
        monkeypatch.setattr(client, "browser_login", staticmethod(self._login))
        monkeypatch.setattr(client, "connect_account", staticmethod(self._connect))

        async def check_health(client, *a, **kw):
            self.did.append("chat check")
            return ProviderHealth("gemini_oauth", "Gemini (Google account)", True, True, "m")

        monkeypatch.setattr(client, "check_health", check_health)

    def _sign_out(self) -> bool:
        self.did.append("sign out")
        if self.sign_out_works:
            self.who = None
        return self.who is None

    def _login(self) -> str | None:
        assert self.who is None
        self.did.append("browser")
        self.who = self.next
        return self.who

    def _connect(self) -> None:
        if not self.did or self.did[-1] != "browser":
            self.did.append("reconnect")
        gemini_oauth._DISABLED.unlink(missing_ok=True)


def _dialog(qtbot, *providers) -> SettingsDialog:
    dialog = SettingsDialog(_Settings(), _Keyring())
    qtbot.addWidget(dialog)
    manager = ProviderManager()
    for provider in providers:
        manager.register(provider)
    dialog.set_provider_manager(manager)
    return dialog


async def _until(dialog, done) -> str:
    """Wait for the Google card's status line to say what ``done`` accepts."""
    from PyQt6.QtWidgets import QApplication

    for _ in range(300):
        QApplication.processEvents()  # signals from the worker threads
        if done(dialog._gemini_oauth_status.text()):
            break
        await asyncio.sleep(0.01)
    return dialog._gemini_oauth_status.text()


async def _a_moment(dialog) -> None:
    """Give anything that was (wrongly) started time to show itself."""
    from PyQt6.QtWidgets import QApplication

    for _ in range(30):
        QApplication.processEvents()
        await asyncio.sleep(0.01)


async def _settled(dialog) -> str:
    """The sign-in that was started has ended, one way or the other."""
    return await _until(
        dialog, lambda text: "gemini_oauth" not in dialog._signing_in and bool(text)
    )


async def _signed_in_dialog(qtbot, *providers) -> SettingsDialog:
    dialog = _dialog(qtbot, *providers)
    assert await _until(dialog, lambda text: text.startswith("Signed in")) == "Signed in ✓"
    return dialog


def _answers(dialog, *, which="keep", confirm=True) -> list:
    """Answer the two questions without showing them; returns what was asked."""
    asked: list = []
    dialog._ask_which_google_account = lambda account: asked.append(("which", account)) or which
    dialog._confirm_google_switch = lambda account: asked.append(("switch", account)) or confirm
    return asked


# ── Which account it is ──────────────────────────────────────────────


async def test_the_card_names_the_account_that_is_signed_in(qtbot, monkeypatch, tmp_path):
    _Antigravity(monkeypatch, tmp_path)

    dialog = await _signed_in_dialog(qtbot)

    assert dialog._gemini_account.text() == f"Account: {FIRST}"
    assert dialog._gemini_switch_btn.isEnabled()


async def test_an_account_antigravity_does_not_name_is_left_unnamed(qtbot, monkeypatch, tmp_path):
    cli = _Antigravity(monkeypatch, tmp_path)
    monkeypatch.setattr(gemini_oauth, "_status", lambda: (cli.who is not None, ""))

    dialog = await _signed_in_dialog(qtbot)

    assert dialog._gemini_account.text() == ""
    assert dialog._gemini_switch_btn.isEnabled()  # it can still be changed


async def test_with_nobody_signed_in_there_is_no_account_to_change(qtbot, monkeypatch, tmp_path):
    _Antigravity(monkeypatch, tmp_path, who=None)
    dialog = _dialog(qtbot)

    await _a_moment(dialog)

    assert dialog._gemini_account.text() == ""
    assert not dialog._gemini_switch_btn.isEnabled()


async def test_disconnecting_takes_the_account_off_the_card(qtbot, monkeypatch, tmp_path):
    _Antigravity(monkeypatch, tmp_path)
    dialog = await _signed_in_dialog(qtbot)

    dialog._logout_gemini_oauth()

    assert dialog._gemini_oauth_status.text() == "Disconnected"
    assert dialog._gemini_account.text() == ""
    assert not dialog._gemini_switch_btn.isEnabled()


async def test_an_answer_from_before_a_disconnect_names_nobody(qtbot, monkeypatch, tmp_path):
    _Antigravity(monkeypatch, tmp_path)
    dialog = await _signed_in_dialog(qtbot)
    asked_at = dialog._gemini_generation

    dialog._logout_gemini_oauth()
    dialog.gemini_account_found.emit(asked_at, FIRST)  # the check that was still out

    assert dialog._gemini_account_name == ""


async def test_an_account_is_only_named_while_it_is_in_use(qtbot, monkeypatch, tmp_path):
    """A sign-in that fails must not leave the last account's name under it."""
    _Antigravity(monkeypatch, tmp_path)
    dialog = await _signed_in_dialog(qtbot)

    dialog._set_gemini_oauth_status("Sign-in failed or was cancelled", "#f00")
    assert dialog._gemini_account.text() == ""

    dialog._set_gemini_oauth_status("Signed in ✓ · chat works", "#0f0")
    assert dialog._gemini_account.text() == f"Account: {FIRST}"


def test_the_address_is_not_written_to_the_settings(qtbot, monkeypatch, tmp_path):
    """It is on the screen and nowhere else."""
    _Antigravity(monkeypatch, tmp_path)
    saved: dict = {}

    class _Recording(_Settings):
        def set(self, key, value):
            saved[key] = value

    dialog = SettingsDialog(_Recording(), _Keyring())
    qtbot.addWidget(dialog)
    dialog._on_gemini_account_found(dialog._gemini_generation, FIRST)

    assert FIRST not in repr(saved)


# ── Sign in, with Antigravity signed in already ──────────────────────


async def test_sign_in_asks_before_taking_the_account_already_signed_in(
    qtbot, monkeypatch, tmp_path
):
    """After Disconnect it used to come back as the same account, unasked."""
    cli = _Antigravity(monkeypatch, tmp_path)
    dialog = await _signed_in_dialog(qtbot)
    dialog._logout_gemini_oauth()
    asked = _answers(dialog, which="keep")

    dialog._login_gemini_oauth()

    assert await _settled(dialog) == "Signed in ✓ · chat works"
    assert asked == [("which", FIRST)]
    assert cli.did == ["reconnect", "chat check"]  # nothing was signed out
    assert dialog._gemini_account.text() == f"Account: {FIRST}"


async def test_choosing_a_different_account_signs_out_then_opens_the_browser(
    qtbot, monkeypatch, tmp_path
):
    cli = _Antigravity(monkeypatch, tmp_path)
    dialog = await _signed_in_dialog(qtbot)
    dialog._logout_gemini_oauth()
    asked = _answers(dialog, which="switch")

    dialog._login_gemini_oauth()

    assert await _settled(dialog) == "Signed in ✓ · chat works"
    assert asked == [("which", FIRST)]  # one question, not two
    assert cli.did == ["sign out", "browser", "chat check"]
    assert dialog._gemini_account.text() == f"Account: {SECOND}"
    assert dialog._gemini_logout_btn.isEnabled() and dialog._gemini_switch_btn.isEnabled()


async def test_cancelling_the_question_changes_nothing(qtbot, monkeypatch, tmp_path):
    cli = _Antigravity(monkeypatch, tmp_path)
    dialog = await _signed_in_dialog(qtbot)
    dialog._logout_gemini_oauth()
    _answers(dialog, which="cancel")

    dialog._login_gemini_oauth()

    assert await _settled(dialog) == "Disconnected"
    assert cli.did == [] and cli.who == FIRST
    assert gemini_oauth._DISABLED.exists()  # still disconnected here
    assert dialog._gemini_oauth_btn.isEnabled()
    assert not dialog._gemini_logout_btn.isEnabled()


async def test_cancelling_while_connected_leaves_it_connected(qtbot, monkeypatch, tmp_path):
    cli = _Antigravity(monkeypatch, tmp_path)
    dialog = await _signed_in_dialog(qtbot)
    _answers(dialog, which="cancel")

    dialog._login_gemini_oauth()
    # From the press, before any status line: neither can start a second thing.
    assert not dialog._gemini_switch_btn.isEnabled()
    assert not dialog._gemini_logout_btn.isEnabled()

    assert await _settled(dialog) == "Signed in ✓"
    assert cli.did == []
    assert dialog._gemini_account.text() == f"Account: {FIRST}"
    assert dialog._gemini_logout_btn.isEnabled() and dialog._gemini_switch_btn.isEnabled()


async def test_cancelling_before_the_card_knew_looks_the_sign_in_up_again(
    qtbot, monkeypatch, tmp_path
):
    """The press discards the first lookup; the card must not stay blank."""
    _Antigravity(monkeypatch, tmp_path)
    dialog = _dialog(qtbot)
    _answers(dialog, which="cancel")

    dialog._login_gemini_oauth()  # before the first lookup has answered

    assert await _until(dialog, lambda text: text.startswith("Signed in")) == "Signed in ✓"
    assert dialog._gemini_account.text() == f"Account: {FIRST}"


async def test_with_nobody_signed_in_sign_in_goes_straight_to_the_browser(
    qtbot, monkeypatch, tmp_path
):
    cli = _Antigravity(monkeypatch, tmp_path, who=None)
    dialog = _dialog(qtbot)
    asked = _answers(dialog)

    dialog._login_gemini_oauth()

    assert await _settled(dialog) == "Signed in ✓ · chat works"
    assert asked == []
    assert cli.did == ["browser", "chat check"]
    assert dialog._gemini_account.text() == f"Account: {SECOND}"


# ── Use a different account… ─────────────────────────────────────────


async def test_the_button_signs_out_and_signs_in_as_the_account_chosen(
    qtbot, monkeypatch, tmp_path
):
    cli = _Antigravity(monkeypatch, tmp_path)
    dialog = await _signed_in_dialog(qtbot)
    asked = _answers(dialog)

    dialog._gemini_switch_btn.click()

    assert await _settled(dialog) == "Signed in ✓ · chat works"
    assert asked == [("switch", FIRST)]  # it says which account is being left
    assert cli.did == ["sign out", "browser", "chat check"]
    assert dialog._gemini_account.text() == f"Account: {SECOND}"
    assert not gemini_oauth._DISABLED.exists()


async def test_saying_no_to_the_button_leaves_the_account_alone(qtbot, monkeypatch, tmp_path):
    cli = _Antigravity(monkeypatch, tmp_path)
    dialog = await _signed_in_dialog(qtbot)
    _answers(dialog, confirm=False)

    dialog._gemini_switch_btn.click()
    await _a_moment(dialog)

    assert cli.did == [] and cli.who == FIRST
    assert dialog._gemini_oauth_status.text() == "Signed in ✓"
    assert dialog._gemini_account.text() == f"Account: {FIRST}"
    assert not gemini_oauth._DISABLED.exists()


async def test_the_provider_the_chat_uses_lets_go_before_the_sign_out(qtbot, monkeypatch, tmp_path):
    """A CLI it kept ready is signed in as the account being left."""
    cli = _Antigravity(monkeypatch, tmp_path)
    live = GeminiOAuthClient(EventBus(), check=False)
    live._apply_status(True, "")
    seen: list[bool] = []
    real = cli._sign_out

    def sign_out() -> bool:
        seen.append(live.is_authenticated)
        return real()

    monkeypatch.setattr(GeminiOAuthClient, "sign_out_of_cli", staticmethod(sign_out))
    dialog = await _signed_in_dialog(qtbot, live)
    _answers(dialog)

    dialog._gemini_switch_btn.click()
    await _settled(dialog)

    assert seen == [False]


async def test_a_sign_out_that_does_not_take_says_how_to_do_it_by_hand(
    qtbot, monkeypatch, tmp_path
):
    cli = _Antigravity(monkeypatch, tmp_path)
    cli.sign_out_works = False
    dialog = await _signed_in_dialog(qtbot)
    _answers(dialog)

    dialog._gemini_switch_btn.click()

    assert await _settled(dialog) == "Could not sign out of Antigravity"
    assert cli.did == ["sign out"]  # no sign-in that would bring the same account back
    assert "agy logout" in dialog._gemini_install_hint.text()
    assert not dialog._gemini_install_hint.isHidden()
    assert dialog._gemini_oauth_btn.isEnabled()
    assert dialog._gemini_account.text() == ""


async def test_closing_the_browser_tab_leaves_it_signed_out_and_says_so(
    qtbot, monkeypatch, tmp_path
):
    cli = _Antigravity(monkeypatch, tmp_path)
    cli.next = None
    dialog = await _signed_in_dialog(qtbot)
    _answers(dialog)

    dialog._gemini_switch_btn.click()

    assert await _settled(dialog) == "Sign-in failed or was cancelled"
    assert cli.did == ["sign out", "browser"]
    assert dialog._gemini_oauth_btn.isEnabled()
    assert not dialog._gemini_logout_btn.isEnabled()
    assert not dialog._gemini_switch_btn.isEnabled()
    assert dialog._gemini_account.text() == ""


async def test_the_button_is_off_while_a_sign_in_is_under_way(qtbot, monkeypatch, tmp_path):
    import threading

    cli = _Antigravity(monkeypatch, tmp_path)
    in_browser = threading.Event()
    real = cli._login

    def slow_login() -> str | None:
        in_browser.wait(5)
        return real()

    monkeypatch.setattr(GeminiOAuthClient, "browser_login", staticmethod(slow_login))
    dialog = await _signed_in_dialog(qtbot)
    asked = _answers(dialog)

    try:
        dialog._gemini_switch_btn.click()
        await _until(dialog, lambda text: "browser" in text)

        assert not dialog._gemini_switch_btn.isEnabled()
        dialog._switch_gemini_account()  # and a call that gets past the button
        assert len(asked) == 1
    finally:
        in_browser.set()

    assert await _settled(dialog) == "Signed in ✓ · chat works"
    assert cli.did == ["sign out", "browser", "chat check"]


@pytest.mark.parametrize(
    ("account", "expected"),
    [(FIRST, FIRST), ("", "Google account")],
    ids=["named", "unnamed"],
)
def test_the_questions_say_which_account_they_are_about(
    qtbot, monkeypatch, tmp_path, account, expected
):
    from PyQt6.QtWidgets import QMessageBox

    _Antigravity(monkeypatch, tmp_path, who=None)
    dialog = _dialog(qtbot)
    shown: list[QMessageBox] = []

    def show(box) -> int:
        shown.append(box)
        return 0

    monkeypatch.setattr(QMessageBox, "exec", show)

    assert dialog._ask_which_google_account(account) == "cancel"
    assert dialog._confirm_google_switch(account) is False

    which, switch = shown
    assert expected in which.text() and expected in switch.text()
    # Signing out reaches further than this app, and both say so.
    assert "terminal" in which.informativeText() and "terminal" in switch.informativeText()
    assert {b.text() for b in which.buttons()} >= {"Use this account", "Use a different account"}
    assert which.defaultButton().text() == "Use this account"  # Enter changes nothing


async def test_initial_account_and_status_share_one_lookup(qtbot, monkeypatch, tmp_path):
    _Antigravity(monkeypatch, tmp_path)
    calls = []

    def status():
        calls.append(True)
        return True, FIRST

    monkeypatch.setattr(gemini_oauth, "_status", status)
    dialog = await _signed_in_dialog(qtbot)
    assert dialog._gemini_account.text() == f"Account: {FIRST}"
    assert len(calls) == 1


@pytest.mark.parametrize("action", ["keep", "switch", "button"])
async def test_account_change_requires_a_new_decision(qtbot, monkeypatch, tmp_path, action):
    cli = _Antigravity(monkeypatch, tmp_path)
    dialog = await _signed_in_dialog(qtbot)
    asked = []

    def choose(account):
        asked.append(account)
        cli.who = SECOND
        return "cancel" if account == SECOND else action

    dialog._ask_which_google_account = choose
    if action == "button":
        dialog._confirm_google_switch = lambda account: choose(account) == "button"
        dialog._switch_gemini_account()
    else:
        dialog._login_gemini_oauth()
    await _settled(dialog)
    assert asked == [FIRST, SECOND]
    assert cli.did == []
    assert not gemini_oauth._DISABLED.exists()
    assert dialog._gemini_account.text() == f"Account: {SECOND}"


async def test_closed_settings_drops_queued_account_prompt(qtbot, monkeypatch, tmp_path):
    import threading

    cli = _Antigravity(monkeypatch, tmp_path)
    dialog = await _signed_in_dialog(qtbot)
    asked = _answers(dialog)
    entered, release = threading.Event(), threading.Event()

    def blocked_status():
        entered.set()
        release.wait(5)
        return True, FIRST

    monkeypatch.setattr(gemini_oauth, "_status", blocked_status)
    dialog.show()
    try:
        dialog._login_gemini_oauth()
        assert entered.wait(2)
        dialog.reject()
    finally:
        release.set()
    await _a_moment(dialog)
    assert not asked and not cli.did
    assert "gemini_oauth" not in dialog._signing_in


async def test_unknown_account_does_not_open_browser(qtbot, monkeypatch, tmp_path):
    cli = _Antigravity(monkeypatch, tmp_path)
    dialog = await _signed_in_dialog(qtbot)
    monkeypatch.setattr(gemini_oauth, "_status", lambda: (None, ""))
    dialog._login_gemini_oauth()
    assert "Could not verify" in await _settled(dialog)
    assert not cli.did
    assert dialog._gemini_oauth_btn.isEnabled()


async def test_account_changed_during_local_disconnect_is_not_logged_out(
    qtbot, monkeypatch, tmp_path
):
    cli = _Antigravity(monkeypatch, tmp_path)
    dialog = await _signed_in_dialog(qtbot)
    asked = _answers(dialog, which="cancel")
    disconnect = dialog._disconnect_gemini

    def change_account():
        disconnect()
        cli.who = SECOND

    monkeypatch.setattr(dialog, "_disconnect_gemini", change_account)
    dialog._switch_gemini_account()
    assert await _settled(dialog) == "Disconnected"
    assert asked == [("switch", FIRST), ("which", SECOND)]
    assert cli.did == [] and cli.who == SECOND


async def test_inconclusive_logout_stops_before_browser(qtbot, monkeypatch, tmp_path):
    cli = _Antigravity(monkeypatch, tmp_path)
    dialog = await _signed_in_dialog(qtbot)
    _answers(dialog)

    def unavailable():
        cli.did.append("logout attempted")
        return False

    monkeypatch.setattr(GeminiOAuthClient, "sign_out_of_cli", staticmethod(unavailable))
    dialog._switch_gemini_account()
    assert await _settled(dialog) == "Could not sign out of Antigravity"
    assert cli.did == ["logout attempted"]
    assert gemini_oauth._DISABLED.exists()
