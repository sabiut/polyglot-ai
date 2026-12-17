"""Models an account turned out not to have.

A provider's model list says what exists, not always what this account
may use: a plan without the top model, a key scoped to one project, a
model retired last week. When a request comes back "no such model, or
you don't have access to it", the model is recorded here and left out
of the picker, so the same dead end isn't offered again.

The record is kept per account, not per provider: what one key or plan
was refused says nothing about the next one. Signing in as someone
else, moving from Pro to Max or pasting a different key starts from a
clean slate, and going back finds the old account's record still there.

Entries expire, because plans change: after ``TTL_SECONDS`` a hidden
model is offered once more, and a connection test in Settings puts a
model back as soon as it answers.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

TTL_SECONDS = 7 * 24 * 60 * 60

_VERSION = 2


def fingerprint(*parts: object) -> str:
    """A short, non-secret name for an account, from what identifies it.

    A one-way hash, so the file never holds an API key, an email
    address or an account id. Empty when nothing identifying was given.
    """
    known = [str(part) for part in parts if part]
    if not known:
        return ""
    digest = hashlib.sha256("\0".join(["polyglot-ai/account", *known]).encode("utf-8"))
    return digest.hexdigest()[:16]


class ModelAvailability:
    """``{provider: {account: {model id: when it was refused}}}``, kept in a small file.

    ``account`` is a :func:`fingerprint`; ``""`` is a provider that
    can't tell one account from another.
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._refused: dict[str, dict[str, dict[str, float]]] | None = None

    def _file(self) -> Path:
        if self._path is None:
            from polyglot_ai.constants import DATA_DIR

            self._path = DATA_DIR / "model-availability.json"
        return self._path

    def _load(self) -> dict[str, dict[str, dict[str, float]]]:
        if self._refused is not None:
            return self._refused
        refused: dict[str, dict[str, dict[str, float]]] = {}
        try:
            data = json.loads(self._file().read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError):
            logger.warning("Ignoring unreadable %s", self._file())
            data = {}
        # A file without the version is from before refusals were kept
        # per account. There is no telling whose they were, so they are
        # dropped: the cost is a refused model being offered once more.
        providers = data.get("providers") if isinstance(data, dict) else None
        if isinstance(providers, dict) and data.get("version") == _VERSION:
            for provider, accounts in providers.items():
                if not isinstance(accounts, dict):
                    continue
                for account, models in accounts.items():
                    if not isinstance(models, dict):
                        continue
                    kept = {
                        str(model): float(when)
                        for model, when in models.items()
                        if isinstance(when, (int, float))
                    }
                    if kept:
                        refused.setdefault(str(provider), {})[str(account)] = kept
        self._refused = refused
        return refused

    def _save(self) -> None:
        path = self._file()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            payload = {"version": _VERSION, "providers": self._refused or {}}
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            # Losing this only means a refused model is offered again.
            logger.warning("Could not save %s", path, exc_info=True)

    def _models(self, provider: str, account: str) -> dict[str, float]:
        return self._load().get(provider, {}).get(account, {})

    def is_unavailable(self, provider: str, model: str, *, account: str = "") -> bool:
        when = self._models(provider, account).get(model)
        return when is not None and (time.time() - when) < TTL_SECONDS

    def mark_unavailable(self, provider: str, model: str, *, account: str = "") -> bool:
        """Record a refusal. True if the model was on offer until now."""
        if not provider or not model:
            return False
        was_hidden = self.is_unavailable(provider, model, account=account)
        self._load().setdefault(provider, {}).setdefault(account, {})[model] = time.time()
        self._save()
        return not was_hidden

    def mark_available(self, provider: str, model: str, *, account: str = "") -> bool:
        """The model answered: offer it again. True if it had been hidden."""
        accounts = self._load().get(provider, {})
        models = accounts.get(account)
        if not models or model not in models:
            return False
        del models[model]
        if not models:
            del accounts[account]
        if not accounts:
            del self._load()[provider]
        self._save()
        return True

    def visible(self, provider: str, models: list[str], *, account: str = "") -> list[str]:
        """``models`` without the ones this account was refused."""
        if not self._models(provider, account):
            return list(models)
        return [m for m in models if not self.is_unavailable(provider, m, account=account)]

    def hidden(self, provider: str, *, account: str = "") -> list[str]:
        return sorted(
            m
            for m in self._models(provider, account)
            if self.is_unavailable(provider, m, account=account)
        )

    def clear(self, provider: str | None = None, *, account: str | None = None) -> bool:
        """Forget refusals: everything, one provider's, or one account's.

        True if anything was hidden, i.e. the model list just changed.
        """
        refused = self._load()
        if provider is None:
            had = bool(refused)
            refused.clear()
        elif account is None:
            had = refused.pop(provider, None) is not None
        else:
            accounts = refused.get(provider, {})
            had = accounts.pop(account, None) is not None
            if not accounts:
                refused.pop(provider, None)
        if had:
            self._save()
        return had


_store = ModelAvailability()


def store() -> ModelAvailability:
    """The app-wide record."""
    return _store


def use_store(replacement: ModelAvailability) -> ModelAvailability:
    """Swap the app-wide record (tests point it at a temporary file)."""
    global _store
    previous, _store = _store, replacement
    return previous
