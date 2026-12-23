"""Which providers get registered, and that deciding it never blocks the window.

The Claude subscription's state is only known by running the ``claude``
CLI. That used to happen inside ``register_ai_providers`` on the UI
thread, at startup and again every time Settings closed.
"""

from __future__ import annotations

import pytest

from polyglot_ai.core.ai import claude_oauth
from polyglot_ai.core.ai.provider_manager import ProviderManager
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.startup import services


class _Keyring:
    def __init__(self, **keys):
        self._keys = keys

    def get_key(self, name):
        return self._keys.get(name)


@pytest.fixture(autouse=True)
def _no_chatgpt_login(monkeypatch, tmp_path):
    """No ChatGPT token file, whatever is on the machine running the tests."""
    from polyglot_ai.core.ai import openai_oauth

    monkeypatch.setattr(openai_oauth, "CODEX_AUTH_FILE", tmp_path / "auth.json", raising=False)
    monkeypatch.setattr(
        openai_oauth.OpenAIOAuthClient, "is_authenticated", property(lambda self: False)
    )


class TestApiKeyProviders:
    @pytest.mark.parametrize(
        "name, display",
        [
            ("openai", "OpenAI"),
            ("anthropic", "Anthropic"),
            ("google", "Google"),
            ("deepseek", "DeepSeek"),
        ],
    )
    def test_each_is_built_under_its_own_name(self, name, display):
        client = services.make_api_provider(name, "test-key", EventBus())

        assert client.name == name
        assert display in client.display_name

    def test_deepseek_lists_only_its_own_models(self):
        client = services.make_api_provider("deepseek", "test-key", EventBus())

        assert client._default_models
        assert all(m.startswith("deepseek") for m in client._default_models)

    def test_an_unknown_name_is_an_error_not_an_openai_client(self):
        with pytest.raises(ValueError):
            services.make_api_provider("mistral", "test-key", EventBus())

    def test_registration_follows_the_keys_that_are_saved(self):
        manager = ProviderManager()

        services.register_ai_providers(manager, _Keyring(anthropic="k1", deepseek="k2"), EventBus())
        assert [p.name for p in manager.get_all_providers()] == ["anthropic", "deepseek"]

        services.register_ai_providers(manager, _Keyring(deepseek="k2"), EventBus())
        assert [p.name for p in manager.get_all_providers()] == ["deepseek"]

    def test_registering_does_not_run_the_claude_cli(self, monkeypatch):
        def fail(*a, **k):
            raise AssertionError("the claude CLI was run on the calling thread")

        monkeypatch.setattr(claude_oauth, "_status", fail)

        services.register_ai_providers(ProviderManager(), _Keyring(), EventBus())


class TestClaudeSubscription:
    def _signed_in(self, monkeypatch, value: bool):
        async def refresh(self):
            self._signed_in = value
            return value

        monkeypatch.setattr(claude_oauth.ClaudeOAuthClient, "refresh", refresh)

    async def test_it_is_added_when_claude_code_is_signed_in(self, monkeypatch):
        self._signed_in(monkeypatch, True)
        manager = ProviderManager()

        changed = await services.sync_claude_subscription(manager, EventBus())

        assert changed is True
        assert manager.get_provider("claude_oauth") is not None

    async def test_nothing_changed_when_it_was_already_there(self, monkeypatch):
        self._signed_in(monkeypatch, True)
        manager = ProviderManager()
        await services.sync_claude_subscription(manager, EventBus())
        first = manager.get_provider("claude_oauth")

        changed = await services.sync_claude_subscription(manager, EventBus())

        assert changed is False
        # A fresh client, so a different account's models aren't kept.
        assert manager.get_provider("claude_oauth") is not first

    async def test_it_is_dropped_after_signing_out(self, monkeypatch):
        self._signed_in(monkeypatch, True)
        manager = ProviderManager()
        await services.sync_claude_subscription(manager, EventBus())

        self._signed_in(monkeypatch, False)
        changed = await services.sync_claude_subscription(manager, EventBus())

        assert changed is True
        assert manager.get_provider("claude_oauth") is None

    async def test_a_check_that_blows_up_registers_nothing(self, monkeypatch):
        async def refresh(self):
            raise OSError("claude: permission denied")

        monkeypatch.setattr(claude_oauth.ClaudeOAuthClient, "refresh", refresh)
        manager = ProviderManager()

        assert await services.sync_claude_subscription(manager, EventBus()) is False
        assert manager.get_provider("claude_oauth") is None

    async def test_without_the_cli_nothing_is_registered(self):
        """The suite's own guard: no ``claude`` on PATH means no subscription."""
        manager = ProviderManager()

        assert await services.sync_claude_subscription(manager, EventBus()) is False
        assert manager.get_all_providers() == []


# ── Changing a key ───────────────────────────────────────────────────


class _Model:
    def __init__(self, model_id: str) -> None:
        self.id = model_id
        self.name = f"models/{model_id}"
        self.supported_actions = ["generateContent"]


class _Sdk:
    """Stands in for a provider SDK client: each key sees its own models."""

    BY_KEY: dict[str, list[str]] = {}
    calls: list[str] = []

    def __init__(self, api_key: str = "", **_kw) -> None:
        self.key = api_key
        self.models = self

    def _models(self):
        _Sdk.calls.append(self.key)
        return [_Model(m) for m in _Sdk.BY_KEY[self.key]]

    def list(self, **_kw):
        if _Sdk.sync:
            return self._models()

        async def answer():
            return type("Page", (), {"data": self._models()})()

        return answer()


@pytest.fixture(params=["openai", "anthropic", "google"])
def keyed(request, monkeypatch):
    """A provider built on the fake SDK, for each of the three client classes."""
    from polyglot_ai.core.ai import anthropic_client, client, google_client

    family = {"openai": "gpt-5", "anthropic": "claude", "google": "gemini"}[request.param]
    _Sdk.BY_KEY = {"key-one": [f"{family}-old"], "key-two": [f"{family}-new", f"{family}-old"]}
    _Sdk.calls = []
    _Sdk.sync = request.param == "google"
    monkeypatch.setattr(client, "AsyncOpenAI", _Sdk)
    monkeypatch.setattr(anthropic_client, "AsyncAnthropic", _Sdk)
    monkeypatch.setattr(google_client.genai, "Client", _Sdk)
    provider = services.make_api_provider(request.param, "key-one", EventBus())
    return provider, family


class TestChangingAKey:
    async def test_another_key_gets_its_own_model_list(self, keyed):
        """The cached list belonged to the previous key's account."""
        provider, family = keyed
        assert await provider.list_models() == [f"{family}-old"]

        provider.update_api_key("key-two")

        assert await provider.list_models() == [f"{family}-new", f"{family}-old"]
        assert _Sdk.calls == ["key-one", "key-two"]

    async def test_saving_the_same_key_again_keeps_the_cache(self, keyed):
        """Closing Settings re-applies every key; that must not refetch each time."""
        provider, _family = keyed
        await provider.list_models()

        provider.update_api_key("key-one")
        await provider.list_models()

        assert _Sdk.calls == ["key-one"]

    async def test_another_key_does_not_inherit_refused_models(self, keyed):
        from polyglot_ai.core.ai import model_availability

        provider, family = keyed
        model_availability.store().mark_unavailable(
            provider.name, f"{family}-old", account=provider.account_key
        )
        assert provider.visible_models(await provider.list_models()) == []

        provider.update_api_key("key-two")

        assert provider.visible_models(await provider.list_models()) == [
            f"{family}-new",
            f"{family}-old",
        ]

    async def test_going_back_to_the_first_key_finds_its_record(self, keyed):
        from polyglot_ai.core.ai import model_availability

        provider, family = keyed
        model_availability.store().mark_unavailable(
            provider.name, f"{family}-old", account=provider.account_key
        )

        provider.update_api_key("key-two")
        provider.update_api_key("key-one")

        assert provider.hidden_models() == [f"{family}-old"]

    def test_the_key_itself_is_not_what_is_kept(self, keyed):
        provider, _family = keyed

        assert provider.account_key and "key-one" not in provider.account_key

    async def test_the_picker_follows_the_new_key(self, keyed):
        """End to end: what the provider manager hands the model picker."""
        provider, family = keyed
        manager = ProviderManager()
        manager.register(provider)
        assert [e.model_id for e in await manager.get_all_models()] == [f"{family}-old"]

        provider.update_api_key("key-two")

        assert [e.model_id for e in await manager.get_all_models()] == [
            f"{family}-new",
            f"{family}-old",
        ]


async def test_old_request_cannot_repopulate_cache_after_key_change(keyed):
    import asyncio

    provider, family = keyed
    pending = asyncio.get_running_loop().create_future()
    old = asyncio.create_task(provider._model_cache.get(lambda: pending))
    await asyncio.sleep(0)
    provider.update_api_key("key-two")
    expected = [f"{family}-new", f"{family}-old"]
    assert await provider.list_models() == expected
    pending.set_result([f"{family}-old"])
    await old
    assert await provider.list_models() == expected


class TestGoogleSignIn:
    """The third CLI-held sign-in: registered the same way as Claude's."""

    def _signed_in(self, monkeypatch, value: bool):
        from polyglot_ai.core.ai import gemini_oauth

        async def refresh(self):
            self.is_authenticated = value
            return value

        monkeypatch.setattr(gemini_oauth.GeminiOAuthClient, "refresh", refresh)

    async def test_it_is_added_when_antigravity_is_signed_in(self, monkeypatch):
        self._signed_in(monkeypatch, True)
        manager = ProviderManager()

        assert await services.sync_gemini_subscription(manager, EventBus()) is True

        provider = manager.get_provider("gemini_oauth")
        assert provider is not None and provider.display_name == "Gemini (Google account)"

    async def test_it_is_dropped_after_signing_out(self, monkeypatch):
        self._signed_in(monkeypatch, True)
        manager = ProviderManager()
        await services.sync_gemini_subscription(manager, EventBus())

        self._signed_in(monkeypatch, False)

        assert await services.sync_gemini_subscription(manager, EventBus()) is True
        assert manager.get_provider("gemini_oauth") is None

    async def test_both_cli_sign_ins_are_checked_together(self, monkeypatch):
        self._signed_in(monkeypatch, True)
        manager = ProviderManager()

        changed = await services.sync_cli_subscriptions(manager, EventBus())

        assert changed is True
        # Claude Code isn't installed in the test environment; Google is "signed in".
        assert [p.name for p in manager.get_all_providers()] == ["gemini_oauth"]

    async def test_without_the_cli_nothing_is_registered(self):
        manager = ProviderManager()

        assert await services.sync_cli_subscriptions(manager, EventBus()) is False
        assert manager.get_all_providers() == []

    def test_a_disconnected_google_sign_in_never_falls_back_to_the_paid_key(self):
        """``gemini_oauth:…`` with the sign-in gone must not be sent to the API key."""
        manager = ProviderManager()
        manager.register(services.make_api_provider("google", "test-key", EventBus()))

        assert manager.get_provider_for_model("gemini_oauth:gemini-4-neon-xhigh") is None
        # A model named outright under the key still goes to the key.
        provider, model = manager.get_provider_for_model("google:gemini-3.1-pro-preview")
        assert (provider.name, model) == ("google", "gemini-3.1-pro-preview")


class TestNoAnswer:
    """A CLI that doesn't answer has not said "signed out"."""

    @pytest.fixture(params=["claude_oauth", "gemini_oauth"])
    def asked(self, request, monkeypatch):
        """``(name, answers)``: what the CLI says at each check, None for nothing."""
        from polyglot_ai.core.ai import gemini_oauth

        answers: list = []
        client = {
            "claude_oauth": claude_oauth.ClaudeOAuthClient,
            "gemini_oauth": gemini_oauth.GeminiOAuthClient,
        }[request.param]

        async def refresh(self):
            said = answers.pop(0)
            if hasattr(said, "wait"):
                await said.wait()
                said = True
            self.sign_in_unknown = said is None
            return said is True

        monkeypatch.setattr(client, "refresh", refresh)
        monkeypatch.setattr(services, "_TRY_AGAIN_AFTER", (0, 0, 0))
        return request.param, answers

    async def test_what_is_connected_stays(self, asked):
        name, answers = asked
        answers += [True, None, False]
        manager, check = ProviderManager(), services.CLI_SIGN_INS[name]
        await check(manager, EventBus())
        connected = manager.get_provider(name)

        assert await check(manager, EventBus()) is False
        assert manager.get_provider(name) is connected and not manager.unanswered
        assert await check(manager, EventBus()) is True  # a clear "signed out"
        assert manager.get_provider(name) is None and not manager.unanswered

    async def test_it_is_asked_again_until_it_answers(self, asked):
        name, answers = asked
        answers += [None, None, True, "never asked"]
        manager, told = ProviderManager(), []

        async def on_change():
            told.append(manager.get_provider(name))

        await services.CLI_SIGN_INS[name](manager, EventBus())
        assert manager.unanswered == {name}
        await services.keep_checking_sign_ins(manager, EventBus(), on_change)

        assert told == [manager.get_provider(name)] and told[0] is not None
        assert answers == ["never asked"] and not manager.unanswered

    async def test_it_stops_asking_in_the_end_and_when_signed_out(self, asked):
        name, answers = asked
        manager = ProviderManager()
        answers += [None] * 5
        await services.CLI_SIGN_INS[name](manager, EventBus())
        await services.keep_checking_sign_ins(manager, EventBus(), None)
        assert len(answers) == 1  # one check and three more
        answers[:] = [False, "never asked"]
        await services.keep_checking_sign_ins(manager, EventBus(), None)
        assert answers == ["never asked"]
        assert services.keep_checking_sign_ins(manager, EventBus(), None) is None

    async def test_a_late_answer_does_not_undo_a_newer_one(self, asked):
        """Asked, then disconnected in Settings while the first was still out."""
        import asyncio

        name, answers = asked
        late = asyncio.Event()
        answers += [late, False]
        manager, check = ProviderManager(), services.CLI_SIGN_INS[name]
        first = asyncio.create_task(check(manager, EventBus()))
        await asyncio.sleep(0)
        await check(manager, EventBus())
        late.set()
        assert await first is False
        assert manager.get_provider(name) is None
