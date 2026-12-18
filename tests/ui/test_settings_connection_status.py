"""Settings → Accounts: the Connection Status card and the key "Test" button.

"Signed in" used to be the last word. A key with no credit, a plan at
its limit and a model the account can't reach all showed a green tick,
because the check only listed models. Both places now send one short
message as well, and say which of the two failed.
"""

from __future__ import annotations

import asyncio
from typing import AsyncGenerator

import pytest

from polyglot_ai.core.ai import model_availability
from polyglot_ai.core.ai.provider import AIProvider
from polyglot_ai.core.ai.provider_manager import ProviderManager
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.settings import DEFAULTS
from polyglot_ai.ui import theme_colors as tc
from polyglot_ai.ui.dialogs.settings_dialog import SettingsDialog


class _Refused(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class _Provider(AIProvider):
    """A provider whose sign-in and chat answers are scripted."""

    def __init__(self, name="anthropic", display="Anthropic", *, access=None, chat=None):
        super().__init__(EventBus())
        self._name = name
        self._display = display
        self._access = access
        self._chat = chat or {}
        self.checks = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def display_name(self) -> str:
        return self._display

    @property
    def account_label(self) -> str:
        return "Max" if self._name == "claude_oauth" else ""

    async def list_models(self) -> list[str]:
        return ["claude-sonnet-4-6", "claude-opus-4-8"]

    async def stream_chat(self, *args, **kwargs) -> AsyncGenerator:  # pragma: no cover
        if False:
            yield None

    def update_api_key(self, api_key: str) -> None:
        pass

    async def test_connection(self) -> tuple[bool, str]:
        async def _list():
            if self._access:
                raise self._access

        return await self._test_connection_via_list(_list)

    async def _probe_chat(self, model: str) -> None:
        self.checks += 1
        if model in self._chat:
            raise self._chat[model]


class _Settings:
    def get(self, key):
        return DEFAULTS.get(key)


class _Keyring:
    backend_ok = True

    def get_key(self, provider):
        return None


def _dialog(qtbot, *providers):
    dialog = SettingsDialog(_Settings(), _Keyring())
    qtbot.addWidget(dialog)
    manager = ProviderManager()
    for provider in providers:
        manager.register(provider)
    dialog.set_provider_manager(manager)
    return dialog


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


def _colour(label) -> str:
    return label.styleSheet().split("color:")[1].split(";")[0].strip()


# ── The card ─────────────────────────────────────────────────────────


def test_with_nothing_set_up_it_says_so(qtbot):
    dialog = _dialog(qtbot)

    assert not dialog._status_empty.isHidden()
    assert not dialog._check_all_btn.isEnabled()
    assert dialog._status_rows == {}


async def test_each_provider_gets_a_row_with_its_plan_and_model_count(qtbot):
    dialog = _dialog(qtbot, _Provider(), _Provider("claude_oauth", "Claude (Subscription)"))
    await _settle()

    assert list(dialog._status_rows) == ["anthropic", "claude_oauth"]
    assert dialog._status_empty.isHidden()
    assert dialog._check_all_btn.isEnabled()
    assert dialog._status_rows["anthropic"]["info"].text() == "2 models"
    assert dialog._status_rows["claude_oauth"]["info"].text() == "Max · 2 models"
    # Nothing is sent until asked: a chat check costs a (tiny) request.
    assert dialog._status_rows["anthropic"]["status"].text() == "Not checked"


async def test_a_working_provider_names_the_model_that_replied(qtbot):
    provider = _Provider()
    dialog = _dialog(qtbot, provider)

    await dialog._run_provider_check(provider)

    row = dialog._status_rows["anthropic"]
    assert row["status"].text() == "Chat working (Claude Sonnet 4.6 replied)"
    assert _colour(row["status"]) == tc.get("accent_success_muted")
    assert row["button"].isEnabled()


async def test_signed_in_without_credit_is_a_warning_not_a_tick(qtbot):
    no_credit = _Refused("Your credit balance is too low to access the API", 400)
    provider = _Provider(chat={"claude-sonnet-4-6": no_credit})
    dialog = _dialog(qtbot, provider)

    await dialog._run_provider_check(provider)

    row = dialog._status_rows["anthropic"]
    assert row["status"].text().startswith("Signed in, but chat fails:")
    assert _colour(row["status"]) == tc.get("accent_warning")
    # What to do about it is one hover away.
    assert "credit" in row["status"].toolTip().lower()


async def test_a_rejected_key_is_an_error(qtbot):
    provider = _Provider(access=_Refused("invalid x-api-key", 401))
    dialog = _dialog(qtbot, provider)

    await dialog._run_provider_check(provider)

    row = dialog._status_rows["anthropic"]
    assert _colour(row["status"]) == tc.get("accent_error")
    assert provider.checks == 0  # no chat request with a key that was refused


async def test_a_model_the_account_cannot_use_is_dropped_from_the_count(qtbot):
    gone = _Refused("model: claude-sonnet-4-6 does not exist or you do not have access", 404)
    provider = _Provider(chat={"claude-sonnet-4-6": gone})
    dialog = _dialog(qtbot, provider)

    await dialog._run_provider_check(provider)

    row = dialog._status_rows["anthropic"]
    # The next model answered, so chat works; the refused one is hidden.
    assert row["status"].text() == "Chat working (Claude Opus 4.8 replied)"
    assert row["info"].text() == "1 model"
    assert "claude-sonnet-4-6" in row["info"].toolTip()
    assert model_availability.store().is_unavailable("anthropic", "claude-sonnet-4-6")


async def test_check_all_checks_every_row(qtbot):
    one, two = _Provider(), _Provider("openai", "OpenAI")
    dialog = _dialog(qtbot, one, two)

    dialog._check_all_btn.click()
    assert dialog._status_rows["openai"]["status"].text() == "Checking…"
    assert not dialog._status_rows["openai"]["button"].isEnabled()
    for _ in range(50):
        await asyncio.sleep(0.01)
        if one.checks and two.checks:
            break
    await _settle()

    assert (one.checks, two.checks) == (1, 1)
    assert dialog._status_rows["openai"]["status"].text().startswith("Chat working")


async def test_a_check_that_crashes_does_not_leave_the_row_stuck(qtbot):
    provider = _Provider()

    async def boom(*a, **k):
        raise RuntimeError("bug")

    provider.check_health = boom
    dialog = _dialog(qtbot, provider)

    await dialog._run_provider_check(provider)

    row = dialog._status_rows["anthropic"]
    assert row["button"].isEnabled()
    assert "failed" in row["status"].text()


# ── "Test" next to a key field ───────────────────────────────────────


async def _press_test(dialog, monkeypatch, provider, key="test-key"):
    from polyglot_ai.startup import services

    monkeypatch.setattr(services, "make_api_provider", lambda name, k, bus: provider)
    dialog._api_inputs["anthropic"].setText(key)
    dialog._test_provider("anthropic")
    for _ in range(50):
        await asyncio.sleep(0.01)
        if dialog._test_labels["anthropic"].text() != "Testing...":
            break
    return dialog._test_labels["anthropic"]


async def test_the_test_button_says_chat_works_only_when_a_model_answered(qtbot, monkeypatch):
    dialog = _dialog(qtbot)

    label = await _press_test(dialog, monkeypatch, _Provider())

    assert label.text() == "✓ Chat works"


async def test_a_key_with_no_credit_no_longer_passes_the_test(qtbot, monkeypatch):
    no_credit = _Refused("Your credit balance is too low to access the API", 400)
    provider = _Provider(chat={"claude-sonnet-4-6": no_credit, "claude-opus-4-8": no_credit})
    dialog = _dialog(qtbot)

    label = await _press_test(dialog, monkeypatch, provider)

    assert label.text() == "⚠ No credit"
    assert "credit" in label.toolTip().lower()


async def test_trying_a_key_does_not_hide_models_from_the_saved_account(qtbot, monkeypatch):
    gone = _Refused("model: claude-sonnet-4-6 does not exist or you do not have access", 404)
    dialog = _dialog(qtbot)

    await _press_test(dialog, monkeypatch, _Provider(chat={"claude-sonnet-4-6": gone}))

    assert not model_availability.store().is_unavailable("anthropic", "claude-sonnet-4-6")


def test_an_empty_field_is_not_sent_anywhere(qtbot):
    dialog = _dialog(qtbot)

    dialog._api_inputs["anthropic"].setText("  ")
    dialog._test_provider("anthropic")

    assert dialog._test_labels["anthropic"].text() == "No key"


@pytest.mark.parametrize("name", ["openai", "anthropic", "google", "deepseek"])
def test_every_key_field_has_a_test_label(qtbot, name):
    dialog = _dialog(qtbot)

    assert name in dialog._api_inputs and name in dialog._test_labels


# ── Refresh models ───────────────────────────────────────────────────


async def test_refresh_models_offers_refused_models_again(qtbot):
    """After a plan change there is a way back that doesn't take a week."""
    provider = _Provider()
    model_availability.store().mark_unavailable(
        "anthropic", "claude-opus-4-8", account=provider.account_key
    )
    dialog = _dialog(qtbot, provider)
    await _settle()
    row = dialog._status_rows["anthropic"]
    assert row["info"].text() == "1 model"
    assert "claude-opus-4-8" in row["info"].toolTip()

    dialog._refresh_models_btn.click()
    for _ in range(50):
        await asyncio.sleep(0.01)
        if row["info"].text() == "2 models":
            break

    assert row["info"].text() == "2 models"
    assert provider.hidden_models() == []
    assert dialog._refresh_models_btn.isEnabled()


async def test_refresh_models_tells_the_chat_the_list_changed(qtbot):
    from polyglot_ai.constants import EVT_AI_MODELS_CHANGED

    provider = _Provider()
    changed: list[str] = []
    provider._event_bus.subscribe(EVT_AI_MODELS_CHANGED, lambda provider: changed.append(provider))
    dialog = _dialog(qtbot, provider)

    await dialog._run_models_refresh([provider])

    assert changed == ["anthropic"]


async def test_one_provider_failing_to_refresh_does_not_stop_the_rest(qtbot):
    broken, fine = _Provider(), _Provider("openai", "OpenAI")

    async def boom():
        raise RuntimeError("offline")

    broken.refresh_models = boom
    dialog = _dialog(qtbot, broken, fine)

    await dialog._run_models_refresh([broken, fine])

    assert dialog._status_rows["openai"]["info"].text() == "2 models"
    assert dialog._refresh_models_btn.isEnabled()


def test_refresh_is_off_with_nothing_set_up(qtbot):
    dialog = _dialog(qtbot)

    assert not dialog._refresh_models_btn.isEnabled()


# ── Disconnecting Claude ─────────────────────────────────────────────


def test_disconnecting_claude_does_not_wait_on_the_cli(qtbot, monkeypatch, tmp_path):
    """It only writes a marker file; asking the CLI first could hold the window for seconds."""
    from polyglot_ai.core.ai import claude_oauth

    def fail(*a, **kw):
        raise AssertionError("the claude CLI was run on the UI thread")

    dialog = _dialog(qtbot)
    monkeypatch.setattr(claude_oauth, "_DISABLED", tmp_path / "disabled")
    monkeypatch.setattr(claude_oauth, "_status", fail)

    dialog._logout_claude_oauth()

    assert (tmp_path / "disabled").exists()
    assert dialog._claude_oauth_status.text() == "Disconnected"


# ── Sign in with Google (Gemini, through the Antigravity CLI) ────────


async def _google_status(dialog, done) -> str:
    """Wait for the Google card's status line to say what ``done`` accepts."""
    from PyQt6.QtWidgets import QApplication

    for _ in range(200):
        QApplication.processEvents()  # signals from the worker thread
        if done(dialog._gemini_oauth_status.text()):
            break
        await asyncio.sleep(0.01)
    return dialog._gemini_oauth_status.text()


async def _let_things_run() -> None:
    """Give anything that was (wrongly) started a moment to show itself."""
    from PyQt6.QtWidgets import QApplication

    for _ in range(20):
        QApplication.processEvents()
        await asyncio.sleep(0.01)


def test_sign_in_with_google_offers_to_install_the_missing_cli(qtbot, monkeypatch):
    """No CLI on this machine (the test environment): ask first, install nothing unasked."""
    from polyglot_ai.core.ai import gemini_oauth

    def install():
        raise AssertionError("installed without being asked to")

    monkeypatch.setattr(gemini_oauth, "install_cli", install)
    dialog = _dialog(qtbot)
    asked = []
    dialog._confirm_antigravity_install = lambda: asked.append(True) and False

    dialog._login_gemini_oauth()

    assert asked == [True]
    assert dialog._gemini_oauth_status.text() == "Antigravity CLI (agy) is not installed"
    hint = dialog._gemini_install_hint
    assert not hint.isHidden()
    assert gemini_oauth.INSTALL_COMMAND in hint.text()
    assert "curl --disable " in hint.text()
    assert 'install.sh && bash "$file"' in hint.text()
    assert "| bash" not in hint.text()
    assert dialog._gemini_oauth_btn.isEnabled()


async def test_saying_yes_installs_the_cli_and_goes_on_to_sign_in(qtbot, monkeypatch):
    from polyglot_ai.core.ai import gemini_oauth
    from polyglot_ai.core.ai.health import ProviderHealth

    async def check_health(self, *a, **kw):
        return ProviderHealth("gemini_oauth", "Gemini (Google account)", True, True, "m")

    monkeypatch.setattr(gemini_oauth.GeminiOAuthClient, "check_health", check_health)

    state = {"installed": False, "logins": 0}

    def install():
        state["installed"] = True
        return True, "Antigravity CLI installed"

    def login():
        state["logins"] += 1
        return ""

    monkeypatch.setattr(gemini_oauth, "install_cli", install)
    monkeypatch.setattr(
        gemini_oauth.GeminiOAuthClient, "is_cli_available", staticmethod(lambda: state["installed"])
    )
    monkeypatch.setattr(gemini_oauth, "_status", lambda: (False, ""))
    monkeypatch.setattr(
        gemini_oauth.GeminiOAuthClient, "connect_account", staticmethod(lambda: None)
    )
    monkeypatch.setattr(gemini_oauth.GeminiOAuthClient, "browser_login", staticmethod(login))
    dialog = _dialog(qtbot)
    asked = []
    dialog._confirm_antigravity_install = lambda: asked.append(True) or True

    dialog._login_gemini_oauth()
    assert dialog._gemini_oauth_status.text() == "Installing the Antigravity CLI…"
    assert not dialog._gemini_oauth_btn.isEnabled()
    assert await _google_status(dialog, lambda t: "chat works" in t) == "Signed in ✓ · chat works"

    assert state == {"installed": True, "logins": 1}
    assert asked == [True]  # asked once, not again after the install
    assert dialog._gemini_install_hint.isHidden()
    assert dialog._gemini_logout_btn.isEnabled()


async def test_an_install_that_fails_says_why_and_how_to_do_it_by_hand(qtbot, monkeypatch):
    from polyglot_ai.core.ai import gemini_oauth

    monkeypatch.setattr(
        gemini_oauth, "install_cli", lambda: (False, "The installer failed: no network")
    )
    dialog = _dialog(qtbot)
    dialog._confirm_antigravity_install = lambda: True

    dialog._login_gemini_oauth()
    status = await _google_status(dialog, lambda t: t.startswith("The installer"))

    assert status == "The installer failed: no network"
    assert gemini_oauth.INSTALL_COMMAND in dialog._gemini_install_hint.text()
    assert not dialog._gemini_install_hint.isHidden()
    assert dialog._gemini_oauth_btn.isEnabled()


class _SlowSignIn:
    """A browser sign-in that takes as long as the test says, then a chat check."""

    def __init__(self, monkeypatch, *, succeeds=True):
        import threading

        from polyglot_ai.core.ai import gemini_oauth
        from polyglot_ai.core.ai.health import ProviderHealth

        self.logins = 0
        self.checks = 0
        self.browser_done = threading.Event()
        self.check_done = asyncio.Event()

        def login():
            self.logins += 1
            self.browser_done.wait(5)
            return "" if succeeds else None

        async def check_health(client, *a, **kw):
            self.checks += 1
            await self.check_done.wait()
            return ProviderHealth("gemini_oauth", "Gemini (Google account)", True, True, "m")

        client = gemini_oauth.GeminiOAuthClient
        monkeypatch.setattr(client, "is_cli_available", staticmethod(lambda: True))
        monkeypatch.setattr(gemini_oauth, "_status", lambda: (False, ""))
        monkeypatch.setattr(client, "connect_account", staticmethod(lambda: None))
        monkeypatch.setattr(client, "browser_login", staticmethod(login))
        monkeypatch.setattr(client, "check_health", check_health)


async def test_pressing_sign_in_again_does_not_start_a_second_sign_in(qtbot, monkeypatch):
    """The first status line used to switch the button back on."""
    slow = _SlowSignIn(monkeypatch)
    dialog = _dialog(qtbot)

    dialog._login_gemini_oauth()
    assert await _google_status(dialog, lambda t: "browser" in t)
    assert not dialog._gemini_oauth_btn.isEnabled()  # still off once the status is shown
    dialog._login_gemini_oauth()
    dialog._login_gemini_oauth()
    await _let_things_run()

    assert slow.logins == 1

    slow.browser_done.set()
    assert await _google_status(dialog, lambda t: "checking chat" in t)
    assert not dialog._gemini_oauth_btn.isEnabled()  # nor while the chat check runs
    dialog._login_gemini_oauth()

    slow.check_done.set()
    assert await _google_status(dialog, lambda t: "chat works" in t) == "Signed in ✓ · chat works"
    assert dialog._gemini_oauth_btn.isEnabled()
    assert (slow.logins, slow.checks) == (1, 1)


async def test_a_sign_in_that_fails_gives_the_button_back(qtbot, monkeypatch):
    slow = _SlowSignIn(monkeypatch, succeeds=False)
    dialog = _dialog(qtbot)

    dialog._login_gemini_oauth()
    slow.browser_done.set()
    status = await _google_status(dialog, lambda t: "failed" in t)
    await _google_status(dialog, lambda t: dialog._gemini_oauth_btn.isEnabled())

    assert status == "Sign-in failed or was cancelled"
    assert dialog._gemini_oauth_btn.isEnabled() and slow.checks == 0

    dialog._login_gemini_oauth()  # and pressing it starts a new one
    await _google_status(dialog, lambda t: slow.logins == 2)
    assert slow.logins == 2


async def test_the_button_stays_off_while_the_cli_installs(qtbot, monkeypatch):
    import threading

    from polyglot_ai.core.ai import gemini_oauth

    installing = threading.Event()
    installs = []

    def install():
        installs.append(1)
        installing.wait(5)
        return False, "The installer failed: no network"

    monkeypatch.setattr(gemini_oauth, "install_cli", install)
    dialog = _dialog(qtbot)
    asked = []
    dialog._confirm_antigravity_install = lambda: asked.append(1) or True

    dialog._login_gemini_oauth()
    dialog._login_gemini_oauth()
    await _let_things_run()

    assert not dialog._gemini_oauth_btn.isEnabled()
    assert (len(asked), len(installs)) == (1, 1)  # not asked, nor installed, twice

    installing.set()
    await _google_status(dialog, lambda t: t.startswith("The installer"))
    assert dialog._gemini_oauth_btn.isEnabled()


async def test_closing_settings_while_the_cli_installs_is_harmless(qtbot, monkeypatch):
    """The installer finishes into a dialog that is no longer there."""
    import threading

    from PyQt6 import sip

    from polyglot_ai.core.ai import gemini_oauth

    installing = threading.Event()
    crashed = []
    monkeypatch.setattr(threading, "excepthook", lambda args: crashed.append(args.exc_value))

    def install():
        installing.wait(5)
        return True, "Antigravity CLI installed"

    monkeypatch.setattr(gemini_oauth, "install_cli", install)
    dialog = SettingsDialog(_Settings(), _Keyring())
    dialog._confirm_antigravity_install = lambda: True
    dialog._login_gemini_oauth()
    worker = next(t for t in threading.enumerate() if t.name == "gemini-install")

    sip.delete(dialog)
    installing.set()
    worker.join(5)

    assert not worker.is_alive() and crashed == []


async def test_the_other_sign_ins_ignore_a_second_press_too(qtbot, monkeypatch):
    import threading

    from polyglot_ai.core.ai import claude_oauth

    browser_done = threading.Event()
    logins = []

    def login():
        logins.append(1)
        browser_done.wait(5)
        return False

    client = claude_oauth.ClaudeOAuthClient
    monkeypatch.setattr(client, "is_claude_available", staticmethod(lambda: True))
    monkeypatch.setattr(client, "run_claude_login", staticmethod(login))
    dialog = _dialog(qtbot)

    dialog._login_claude_oauth()
    await _google_status(dialog, lambda t: bool(dialog._claude_oauth_status.text()))
    assert not dialog._claude_oauth_btn.isEnabled()
    dialog._login_claude_oauth()
    await _let_things_run()
    assert len(logins) == 1

    browser_done.set()
    await _google_status(dialog, lambda t: dialog._claude_oauth_btn.isEnabled())
    assert dialog._claude_oauth_status.text() == "Login failed or cancelled"
    assert dialog._claude_oauth_btn.isEnabled()


def test_there_is_nothing_to_disconnect_until_a_sign_in_is_found(qtbot):
    dialog = _dialog(qtbot)
    assert not dialog._gemini_logout_btn.isEnabled()

    dialog._set_gemini_oauth_status("Signed in ✓", "#fff")
    assert dialog._gemini_logout_btn.isEnabled()

    dialog._set_gemini_oauth_status("Disconnected", "#fff")
    assert not dialog._gemini_logout_btn.isEnabled()


def test_disconnecting_google_does_not_wait_on_the_cli(qtbot, monkeypatch, tmp_path):
    from polyglot_ai.core.ai import gemini_oauth

    def fail(*a, **kw):
        raise AssertionError("the agy CLI was run on the UI thread")

    dialog = _dialog(qtbot)
    monkeypatch.setattr(gemini_oauth, "_DISABLED", tmp_path / "disabled")
    monkeypatch.setattr(gemini_oauth, "_sign_in", fail)

    generation = dialog._gemini_generation
    dialog._logout_gemini_oauth()
    dialog.gemini_status_found.emit(generation)

    assert (tmp_path / "disabled").exists()
    assert dialog._gemini_oauth_status.text() == "Disconnected"


async def test_disconnecting_google_stops_the_cli_the_chat_was_keeping_ready(
    qtbot, monkeypatch, tmp_path
):
    """At the click, not when Settings is closed: it is signed in as that account."""
    from polyglot_ai.core.ai import gemini_oauth
    from polyglot_ai.core.bridge import EventBus

    monkeypatch.setattr(gemini_oauth, "_DISABLED", tmp_path / "disabled")
    live = gemini_oauth.GeminiOAuthClient(EventBus(), check=False)
    live._apply_status(True, "")  # signed in, as the chat left it
    stopped = []

    class _Ready:
        usable = True
        account = live._signed_in_as()
        loop = asyncio.get_running_loop()

        async def close(self):
            stopped.append(self)

    waiting = live._warm = _Ready()
    dialog = _dialog(qtbot, live)

    dialog._logout_gemini_oauth()
    await asyncio.gather(*live._closing)

    assert stopped == [waiting] and live._warm is None
    assert not live.is_authenticated
    assert dialog._gemini_oauth_status.text() == "Disconnected"


async def test_after_signing_in_with_google_chat_is_checked_too(qtbot, monkeypatch):
    """ "Signed in" alone isn't shown as the result: a model has to answer."""
    from polyglot_ai.core.ai import gemini_oauth
    from polyglot_ai.core.ai.health import ProviderHealth

    async def check_health(self, *a, **kw):
        return ProviderHealth("gemini_oauth", "Gemini (Google account)", True, True, "m")

    monkeypatch.setattr(gemini_oauth.GeminiOAuthClient, "check_health", check_health)
    dialog = _dialog(qtbot)

    dialog._verify_subscription("gemini_oauth")
    for _ in range(50):
        await asyncio.sleep(0.01)
        if dialog._gemini_oauth_status.text():
            break

    assert dialog._gemini_oauth_status.text() == "Signed in ✓ · chat works"


async def test_the_google_sign_in_gets_a_status_row_like_any_provider(qtbot):
    dialog = _dialog(qtbot, _Provider("gemini_oauth", "Gemini (Google account)"))
    await _settle()

    assert list(dialog._status_rows) == ["gemini_oauth"]
    assert dialog._status_rows["gemini_oauth"]["info"].text() == "2 models"


async def test_disconnect_invalidates_pending_google_verification(qtbot, monkeypatch, tmp_path):
    from polyglot_ai.core.ai import gemini_oauth

    monkeypatch.setattr(gemini_oauth, "_DISABLED", tmp_path / "disabled")
    slow = _SlowSignIn(monkeypatch)
    dialog = _dialog(qtbot)
    dialog._login_gemini_oauth()
    slow.browser_done.set()
    await _google_status(dialog, lambda t: slow.checks == 1)
    assert slow.checks == 1
    try:
        assert not dialog._gemini_logout_btn.isEnabled()
        # A programmatic disconnect must also invalidate a pending check.
        dialog._logout_gemini_oauth()
    finally:
        slow.check_done.set()
    await _let_things_run()
    assert dialog._gemini_oauth_status.text() == "Disconnected"
    assert not dialog._gemini_logout_btn.isEnabled()
    assert dialog._gemini_oauth_btn.isEnabled()
