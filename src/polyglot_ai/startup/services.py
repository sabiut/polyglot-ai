"""Core service creation and AI provider registration."""

from __future__ import annotations

import logging

from polyglot_ai.constants import DB_PATH, LOG_DIR
from polyglot_ai.core.audit import AuditLogger
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.database import Database
from polyglot_ai.core.keyring_store import KeyringStore
from polyglot_ai.core.settings import SettingsManager
from polyglot_ai.ui.bridge_qt import QtBridgeAdapter

logger = logging.getLogger(__name__)


def create_core_services():
    """Create core services: event bus, database, settings, keyring, audit."""
    event_bus = EventBus()
    db = Database(DB_PATH)
    settings = SettingsManager(db)
    keyring_store = KeyringStore()
    audit = AuditLogger(LOG_DIR)
    bridge = QtBridgeAdapter(event_bus)
    return event_bus, db, settings, keyring_store, audit, bridge


#: SDK-backed client modules, keyed by the keyring entries that need them.
_SDK_MODULES_BY_KEY = {
    "openai": "polyglot_ai.core.ai.client",
    "deepseek": "polyglot_ai.core.ai.client",
    "anthropic": "polyglot_ai.core.ai.anthropic_client",
    "google": "polyglot_ai.core.ai.google_client",
}


def preload_provider_sdks(keyring_store) -> list[str]:
    """Import the SDK modules the configured keys will need; return their names.

    Safe to run on a worker thread (no Qt): the openai / anthropic /
    google-genai imports cost 0.3–1.4 s each, and doing them here lets
    the window paint first while :func:`register_ai_providers` then
    finds them already in ``sys.modules``.
    """
    import importlib

    wanted: list[str] = []
    for key, module in _SDK_MODULES_BY_KEY.items():
        if module not in wanted and keyring_store.get_key(key):
            wanted.append(module)
    for module in wanted:
        try:
            importlib.import_module(module)
        except Exception:
            logger.exception("Could not preload %s", module)
    return wanted


#: Providers configured by pasting a key, in the order they are registered.
API_KEY_PROVIDERS = ("openai", "anthropic", "google", "deepseek")


def make_api_provider(name: str, key: str, event_bus):
    """The client for an API-key provider, built the one way the app builds it.

    The SDK module is imported here, on first use, and only for the
    provider asked for: importing openai, anthropic and google-genai
    together costs over a second of startup, and most users have
    configured one or two of them, not all.
    """
    if name == "anthropic":
        from polyglot_ai.core.ai.anthropic_client import AnthropicClient

        return AnthropicClient(key, event_bus)
    if name == "google":
        from polyglot_ai.core.ai.google_client import GoogleClient

        return GoogleClient(key, event_bus)

    from polyglot_ai.core.ai.client import OpenAIClient

    if name == "openai":
        return OpenAIClient(key, event_bus)
    if name == "deepseek":
        # DeepSeek — OpenAI-compatible endpoint at api.deepseek.com.
        # V4 lineup is two models: ``deepseek-v4-pro`` (flagship) and
        # ``deepseek-v4-flash`` (fast/lightweight). Stream options are
        # off because the DeepSeek endpoint does not honour
        # ``include_usage`` in chunk metadata.
        from polyglot_ai.core.ai import model_catalog

        return OpenAIClient(
            key,
            event_bus,
            base_url="https://api.deepseek.com/v1",
            provider_name="deepseek",
            provider_display_name="DeepSeek",
            default_models=model_catalog.default_models("deepseek"),
            model_filter=("deepseek",),
            enable_stream_options=False,
            reasoning_prefixes=(),
        )
    raise ValueError(f"Unknown API-key provider: {name}")


def register_ai_providers(provider_manager, keyring_store, event_bus):
    """Register/unregister AI providers based on current API keys.

    Covers everything that can be decided without waiting: the API keys
    in the keyring and the ChatGPT sign-in (a file on disk). The Claude
    subscription is decided by asking the Claude Code CLI, which is
    :func:`sync_claude_subscription`'s job, so that this function can
    stay on the UI thread.
    """

    def _sync_provider(name, key, factory):
        if key:
            existing = provider_manager.get_provider(name)
            if existing:
                existing.update_api_key(key)
            else:
                provider_manager.register(factory(key))
        else:
            provider_manager.unregister(name)

    for name in API_KEY_PROVIDERS:
        _sync_provider(
            name,
            keyring_store.get_key(name),
            lambda key, name=name: make_api_provider(name, key, event_bus),
        )

    # OpenAI OAuth (subscription login)
    from polyglot_ai.core.ai.openai_oauth import OpenAIOAuthClient

    def _sync_oauth(name: str, fresh_client) -> None:
        """Register/unregister an OAuth provider, refreshing a live one.

        The settings dialog re-runs this after a login. If the provider
        was already registered, the *existing* instance kept the old
        (expired or missing) tokens and the user saw "signed in ✓" but
        every request still failed until restart. Reload its tokens
        from disk instead of leaving it stale.
        """
        existing = provider_manager.get_provider(name)
        if existing is not None and hasattr(existing, "reload_tokens"):
            existing.reload_tokens()
            if not existing.is_authenticated:
                provider_manager.unregister(name)
            return
        if fresh_client.is_authenticated:
            provider_manager.register(fresh_client)
            logger.info("%s registered (subscription auth detected)", name)
        else:
            provider_manager.unregister(name)

    _sync_oauth("openai_oauth", OpenAIOAuthClient(event_bus))


async def sync_claude_subscription(provider_manager, event_bus) -> bool:
    """Register or drop the Claude subscription to match Claude Code's sign-in.

    Claude Code owns the session, and the only way to learn its state is
    to run the ``claude`` CLI. That happens on a worker thread here, so
    neither startup nor closing Settings waits on a subprocess. Returns
    True when the provider was added or removed, i.e. when the model
    list needs rebuilding.
    """
    from polyglot_ai.core.ai.claude_oauth import ClaudeOAuthClient

    return await _sync_cli_sign_in(provider_manager, ClaudeOAuthClient(event_bus, check=False))


async def sync_gemini_subscription(provider_manager, event_bus) -> bool:
    """Register or drop the Google sign-in to match the Antigravity CLI's.

    The same arrangement as Claude: Antigravity (``agy``) owns the
    session and is asked on a worker thread. Returns True when the
    provider was added or removed.
    """
    from polyglot_ai.core.ai.gemini_oauth import GeminiOAuthClient

    return await _sync_cli_sign_in(provider_manager, GeminiOAuthClient(event_bus, check=False))


async def sync_cli_subscriptions(provider_manager, event_bus) -> bool:
    """Bring every CLI-held sign-in (Claude Code, Antigravity) up to date.

    The two checks each run a subprocess, so they run side by side.
    Returns True when any provider was added or removed.
    """
    import asyncio

    changed = await asyncio.gather(
        sync_claude_subscription(provider_manager, event_bus),
        sync_gemini_subscription(provider_manager, event_bus),
    )
    return any(changed)


#: Sign-ins held by a CLI, and how each is brought up to date.
CLI_SIGN_INS = {
    "claude_oauth": sync_claude_subscription,
    "gemini_oauth": sync_gemini_subscription,
}

#: Seconds to wait before each further try at a sign-in that didn't answer.
_TRY_AGAIN_AFTER = (5, 15, 45, 120, 300)


async def recheck_sign_ins(provider_manager, event_bus, names) -> bool:
    """Ask again about ``names`` only. True when one was added or removed."""
    import asyncio

    checks = [CLI_SIGN_INS[name](provider_manager, event_bus) for name in names]
    return any(await asyncio.gather(*checks))


def keep_checking_sign_ins(provider_manager, event_bus, on_change):
    """Ask again, in the background, about sign-ins that gave no answer.

    A CLI can be too slow to answer while the computer or the network is
    busy, at startup above all. Without this, the provider was missing
    until Settings was opened. ``on_change`` is awaited when one is added.
    Returns the task, or None when there is nothing to ask about.
    """
    import asyncio

    from polyglot_ai.core.async_utils import safe_task

    if not provider_manager.unanswered:
        return None

    async def keep_checking():
        for delay in _TRY_AGAIN_AFTER:
            await asyncio.sleep(delay)
            names = sorted(provider_manager.unanswered)
            if not names:
                return
            if await recheck_sign_ins(provider_manager, event_bus, names):
                logger.info("A sign-in that gave no answer before is connected now")
                await on_change()

    return safe_task(keep_checking(), name="keep_checking_sign_ins")


async def _sync_cli_sign_in(provider_manager, client) -> bool:
    name = client.name
    turn = provider_manager.sign_in_checks.get(name, 0) + 1
    provider_manager.sign_in_checks[name] = turn
    try:
        signed_in = await client.refresh()
        unknown = client.sign_in_unknown
    except Exception:
        logger.exception("Could not check the %s sign-in", client.display_name)
        signed_in, unknown = False, True
    if turn != provider_manager.sign_in_checks[name]:
        return False  # Asked again meanwhile, perhaps after a sign-out: that answer counts.
    was_registered = provider_manager.get_provider(name) is not None
    if unknown:
        # No answer is not "signed out": what is connected stays, and what
        # isn't is asked about again (keep_checking_sign_ins).
        if not was_registered:
            provider_manager.unanswered.add(name)
        return False
    provider_manager.unanswered.discard(name)
    if signed_in:
        # A fresh client each time: after signing in as someone else the
        # old one would still hold the previous account's model list.
        provider_manager.register(client)
    else:
        provider_manager.unregister(client.name)
    return signed_in != was_registered
