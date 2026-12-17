"""Whether a provider can actually be chatted with.

"Signed in" and "chat works" are different facts. A key can be accepted
by the provider's model list and still be out of credit; a Claude Code
login can be valid while the plan has hit its usage limit; a model can
be listed and not be on the account. ``AIProvider.check_health`` checks
both, and this is what it reports.
"""

from __future__ import annotations

from dataclasses import dataclass

from polyglot_ai.core.ai.errors import ErrorKind, ProviderError


@dataclass(frozen=True)
class ProviderHealth:
    provider: str  # registered name, e.g. "claude_oauth"
    display_name: str
    #: The key or sign-in was accepted. None: couldn't tell (offline, say).
    signed_in: bool | None
    #: A model replied to a one-line message. None: not tried.
    chat_ok: bool | None
    model: str = ""  # the model the chat check used
    account: str = ""  # plan or account label, when the provider gives one
    error: ProviderError | None = None

    @property
    def ok(self) -> bool:
        return self.signed_in is True and self.chat_ok is True

    @property
    def state(self) -> str:
        """``"ok"``, ``"warning"`` (signed in, chat failing) or ``"error"``."""
        if self.ok:
            return "ok"
        if self.signed_in and self.chat_ok is None and self.error is None:
            return "ok"
        return "warning" if self.signed_in else "error"

    @property
    def headline(self) -> str:
        """One line for a status label, next to the provider's name."""
        if self.ok:
            return "Chat working"
        if self.error is None:
            return "Signed in" if self.signed_in else "Not signed in"
        if self.signed_in and self.chat_ok is False:
            if self.error.kind is ErrorKind.UNKNOWN:
                return "Signed in, but chat fails"
            return f"Signed in, but chat fails: {self.error.label.lower()}"
        return self.error.label

    @property
    def badge(self) -> str:
        """Two or three words, for a narrow column next to a key field."""
        if self.ok:
            return "Chat works"
        if self.error is None:
            return "Signed in" if self.signed_in else "Not signed in"
        return self.error.label

    @property
    def explanation(self) -> str:
        """The longer text for a tooltip: what happened and what to do."""
        if self.error is None:
            return f"{self.model} replied." if self.ok and self.model else ""
        parts = [self.error.title, self.error.advice]
        if self.error.detail:
            parts.append(self.error.detail)
        return "\n\n".join(part for part in parts if part)
