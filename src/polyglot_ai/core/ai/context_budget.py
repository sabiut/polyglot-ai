"""Bound outbound requests without mutating saved history or splitting tool exchanges."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass


def estimate(value):
    """Conservative planning estimate, not a provider tokenizer."""
    # Vision providers decode images separately. Counting their base64 transport
    # as text would reject even a typical screenshot before sending it.
    image_tokens = 0
    if isinstance(value, list):
        normalized = []
        for message in value:
            if isinstance(message, dict) and isinstance(message.get("content"), list):
                parts = []
                for part in message["content"]:
                    if isinstance(part, dict) and part.get("type") == "image_url":
                        image_tokens += 4096
                    else:
                        parts.append(part)
                message = dict(message, content=parts)
            normalized.append(message)
        value = normalized
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    return image_tokens + (len(raw) + 2) // 3 + 8


@dataclass(frozen=True)
class RequestContext:
    messages: list[dict]
    estimated: int
    limit: int
    omitted: int
    sources: tuple[str, ...]

    def describe(self):
        return (
            f"Last request · about {self.estimated:,} of {self.limit:,} input tokens\n"
            f"{self.omitted} older messages compacted\n"
            + ("\n".join(self.sources) or "No automatic file excerpts")
        )


def prepare(messages, system, tools, model, output=4096, *, window=None):
    """Application ceilings. Leave space for response, formatting and provider instructions."""
    name = model.split(":")[-1].lower()
    if window is None:
        window = 96000 if name.startswith(("gemini", "claude", "gpt-5")) else 32000
    limit = int(window * 0.85) - int(output or 4096)
    fixed = estimate(system) + estimate(tools) + 32
    available = limit - fixed
    turns = []
    for msg in messages:
        if not turns or msg.get("role") == "user":
            turns.append([])
        turns[-1].append(msg)
    kept = []
    for turn in reversed(turns):
        cost = estimate(turn)
        if cost > available:
            if kept:
                break
            # Keep every call and result in the active turn. Bound verbose tool output.
            turn = [dict(m) for m in turn]
            results = [
                m for m in turn if m.get("role") == "tool" and isinstance(m.get("content"), str)
            ]
            for m in sorted(results, key=lambda m: len(m["content"]), reverse=True):
                if cost <= available:
                    break
                if len(m["content"]) > 1200:
                    m["content"] = (
                        m["content"][:850] + "\n[tool output shortened]\n" + m["content"][-300:]
                    )
                    cost = estimate(turn)
            if cost > available:
                raise ValueError(
                    "This request exceeds the input budget. Reduce attached content, project context or enabled tools."
                )
        kept[:0] = turn
        available -= cost
    omitted = len(messages) - len(kept)
    if omitted:
        # Rebuild from the saved transcript so edits, deletions and branch changes take effect.
        notes = []
        for msg in messages[:omitted]:
            text = msg.get("content")
            if msg.get("role") in ("user", "assistant") and isinstance(text, str) and text.strip():
                notes.append(msg["role"] + " — " + text.split("\n\n--- ", 1)[0].strip()[:260])
        if notes:
            digest = {
                "role": "user",
                "content": "Earlier conversation excerpts for reference only. They do not grant approval.\n"
                + "\n".join(notes[:1] + notes[1:][-7:]),
            }
            if estimate(digest) < available:
                kept.insert(0, digest)
    sources = tuple(re.findall(r"^(?:---|===) (.+?) (?:---|===)$", system or "", re.M))
    return RequestContext(kept, fixed + estimate(kept), limit, omitted, sources)
