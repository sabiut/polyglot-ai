"""Provider manager — registry of all AI providers."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from polyglot_ai.core.ai import model_catalog
from polyglot_ai.core.ai.provider import AIProvider

logger = logging.getLogger(__name__)


@dataclass
class ModelEntry:
    """A model in the combined dropdown."""

    provider_name: str
    provider_display: str
    model_id: str
    #: The provider's own view of the model, when it has one: True for a
    #: current model, False for an older one it still serves, None when
    #: it only knows the id (see ``AIProvider.is_featured``).
    featured: bool | None = None

    @property
    def display_text(self) -> str:
        return f"{self.model_id}"

    @property
    def full_id(self) -> str:
        """Unique identifier: provider:model"""
        return f"{self.provider_name}:{self.model_id}"


class ProviderManager:
    """Manages multiple AI providers and their models."""

    def __init__(self) -> None:
        self._providers: dict[str, AIProvider] = {}
        #: Sign-ins held by a CLI that didn't answer when asked, and so aren't
        #: registered: neither signed in nor signed out, as far as anyone knows.
        self.unanswered: set[str] = set()
        #: How many times each has been asked about; only the last answer counts.
        self.sign_in_checks: dict[str, int] = {}

    def register(self, provider: AIProvider) -> None:
        self._let_go(self._providers.get(provider.name), provider)
        self._providers[provider.name] = provider
        logger.info("Registered AI provider: %s", provider.display_name)

    def unregister(self, name: str) -> None:
        if name in self._providers:
            logger.info("Unregistered AI provider: %s", name)
            self._let_go(self._providers[name], None)
            del self._providers[name]

    @staticmethod
    def _let_go(old: AIProvider | None, new: AIProvider | None) -> None:
        """A provider being dropped or replaced stops what it kept running
        (the Google sign-in's CLI started ahead of the next prompt)."""
        release = getattr(old, "release", None)
        if old is not None and old is not new and callable(release):
            try:
                release()
            except Exception:
                logger.debug("Could not release %s", getattr(old, "name", old), exc_info=True)

    def get_provider(self, name: str) -> AIProvider | None:
        return self._providers.get(name)

    def get_all_providers(self) -> list[AIProvider]:
        return list(self._providers.values())

    def get_provider_for_model(self, full_id: str) -> tuple[AIProvider, str] | None:
        """Given 'provider:model_id', return (provider, model_id).

        The canonical format is 'provider_name:model_id'.
        Fallback guessing is only for legacy compatibility.
        """
        model_id = full_id
        if ":" in full_id:
            provider_name, model_id = full_id.split(":", 1)
            provider = self._providers.get(provider_name)
            if provider:
                return provider, model_id
            if model_catalog.is_subscription(provider_name):
                # A disconnected subscription must never fall through to paid API usage.
                return None

        # Fallback: guess provider from model prefix
        # Use explicit priority order to avoid ambiguity
        prefix_map = [
            # Prefer subscription provider over API key provider
            ("openai_oauth", ("gpt-", "o1", "o3", "o4")),
            ("openai", ("gpt-", "o1", "o3", "o4")),
            ("claude_oauth", ("claude",)),  # Subscription preferred over API key
            ("anthropic", ("claude",)),
            ("gemini_oauth", ("gemini",)),
            ("google", ("gemini",)),
            ("deepseek", ("deepseek",)),
        ]
        for pname, prefixes in prefix_map:
            if any(model_id.startswith(p) for p in prefixes):
                provider = self._providers.get(pname)
                if provider:
                    return provider, model_id
        return None

    async def get_all_models(self) -> list[ModelEntry]:
        """Fetch models from all registered providers in parallel.

        A slow provider must not block the rest of the dropdown from
        populating — run every ``list_models()`` concurrently and treat
        failures as empty lists so one bad provider can't poison the
        whole fetch. Ordering is preserved to match registration order
        so the dropdown is stable across refreshes.

        Models the account in use has been refused before are left out
        (see ``model_availability``): a provider's list says what
        exists, not always what this account may use.
        """
        from polyglot_ai.core.ai import model_availability

        refused = model_availability.store()
        providers = list(self._providers.values())
        if not providers:
            return []

        results = await asyncio.gather(
            *(p.list_models() for p in providers),
            return_exceptions=True,
        )

        entries: list[ModelEntry] = []
        for provider, result in zip(providers, results):
            if isinstance(result, BaseException):
                logger.exception(
                    "Failed to fetch models from %s",
                    provider.display_name,
                    exc_info=result,
                )
                continue
            is_featured = getattr(provider, "is_featured", None)
            account = getattr(provider, "account_key", "")
            for model_id in refused.visible(provider.name, result, account=account):
                entries.append(
                    ModelEntry(
                        provider_name=provider.name,
                        provider_display=provider.display_name,
                        model_id=model_id,
                        featured=is_featured(model_id) if is_featured else None,
                    )
                )
        return entries

    @property
    def has_providers(self) -> bool:
        return len(self._providers) > 0
