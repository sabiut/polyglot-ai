"""Tools that expose UI panel state to the AI.

These tools let the model read cross-panel state that isn't in the
filesystem — starting with the most recent code review. They are
standalone: no sandbox, no file_ops, no network. They read from
:mod:`polyglot_ai.core.panel_state`, which the panels populate.

Currently exposes:

- :func:`get_review_findings` — filter the most recent review by
  severity and/or file substring. The model should call this after
  seeing the ``PANEL STATE`` block in the system prompt when the
  user asks about specific findings.
- :func:`terminal_read` — tail of the integrated terminal's buffer
  (scrollback + visible), so the model can see what the user is
  doing in the Terminal panel without them copy-pasting output.
- :func:`panel_read` — what any other panel is showing, as text:
  the model's way of looking at the Docker, Git, AWS… panel.
"""

from __future__ import annotations

import json
from typing import Any

#: Hard cap on characters returned by ``terminal_read`` — keeps one
#: tool result from flooding the context window when the scrollback
#: holds e.g. a full build log. Tail-biased: the newest output wins.
_TERMINAL_MAX_CHARS = 24_000


async def terminal_read(args: dict) -> str:
    """Return the tail of the integrated terminal's buffer.

    Arguments (all optional):

    - ``lines``: how many lines from the end of the buffer to return.
      Default 100, capped at 1000.

    Returns a JSON string. ``{"available": false, ...}`` when the
    Terminal panel isn't running (e.g. headless tests, or the shell
    hasn't been started) so the model can say so instead of guessing.
    The text is additionally capped at ``_TERMINAL_MAX_CHARS``
    characters, newest output first to survive the cut.
    """
    from polyglot_ai.core import panel_state

    text = panel_state.read_terminal()
    if text is None:
        return json.dumps(
            {
                "available": False,
                "message": (
                    "No terminal is running. Ask the user to open the "
                    "Terminal panel — its output becomes readable here."
                ),
            }
        )

    try:
        lines = int(args.get("lines") or 100)
    except (TypeError, ValueError):
        lines = 100
    lines = max(1, min(lines, 1000))

    all_lines = text.splitlines()
    tail = all_lines[-lines:]
    clipped = "\n".join(tail)
    truncated_chars = False
    if len(clipped) > _TERMINAL_MAX_CHARS:
        clipped = clipped[-_TERMINAL_MAX_CHARS:]
        truncated_chars = True

    return json.dumps(
        {
            "available": True,
            "total_lines": len(all_lines),
            "returned_lines": min(len(tail), len(all_lines)),
            "truncated": len(all_lines) > lines or truncated_chars,
            "text": clipped,
        },
        indent=2,
    )


async def get_review_findings(args: dict) -> str:
    """Return filtered findings from the most recent code review.

    Arguments (all optional):

    - ``severity``: one of ``critical``, ``high``, ``medium``, ``low``,
      ``info``, or the shorthand ``high+`` which matches both
      ``critical`` and ``high``. Omit to return all severities.
    - ``file``: substring match against the finding's file path
      (case-sensitive). Useful for "tell me about issues in
      docker-compose.prod.yml".
    - ``limit``: max findings to return. Default 20, capped at 100.

    Returns a JSON string describing the current review state and the
    filtered findings. If no review has been run yet the result is
    ``{"available": false, ...}`` so the model can tell the user to
    run a review from the panel instead of hallucinating findings.
    """
    from polyglot_ai.core import panel_state

    review = panel_state.get_last_review()
    if not review:
        return json.dumps(
            {
                "available": False,
                "message": (
                    "No review has been run in this session. Ask the user "
                    "to pick a mode in the Code Review panel and click Run."
                ),
            }
        )

    severity = (args.get("severity") or "").strip().lower() or None
    file_filter = (args.get("file") or "").strip() or None

    try:
        limit = int(args.get("limit") or 20)
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, 100))

    findings: list[dict[str, Any]] = list(review.get("findings") or [])

    if severity == "high+":
        findings = [f for f in findings if f.get("severity") in ("critical", "high")]
    elif severity:
        findings = [f for f in findings if f.get("severity") == severity]

    if file_filter:
        findings = [f for f in findings if file_filter in (f.get("file") or "")]

    truncated = len(findings) > limit
    findings = findings[:limit]

    return json.dumps(
        {
            "available": True,
            "mode": review.get("mode"),
            "status": review.get("status"),
            "files_scanned": review.get("files") or [],
            "counts": review.get("counts") or {},
            "total": review.get("total", 0),
            "returned": len(findings),
            "truncated": truncated,
            "findings": findings,
            "model": review.get("model") or "",
            "provider": review.get("provider") or "",
            "timestamp": review.get("timestamp"),
        },
        indent=2,
    )


#: Cap on what one ``panel_read`` returns. The top of a panel is where
#: its headings and selections are, so the cut is at the end.
_PANEL_MAX_CHARS = 20_000
#: Other things people call a panel.
_PANEL_ALIASES = {
    "k8s": "kubernetes",
    "kube": "kubernetes",
    "explorer": "files",
    "file explorer": "files",
    "directory": "files",
    "project": "files",
    "source control": "git",
    "db": "database",
    "databases": "database",
    "ci": "cicd",
    "ci/cd": "cicd",
    "pipelines": "cicd",
    "code review": "review",
    "changeset": "changes",
    "test": "tests",
    "task": "tasks",
    "mcp servers": "mcp",
}
#: Shows the rows of whatever the user last queried, which is their
#: data rather than the state of a tool. Reading it asks first, as
#: ``db_query`` does.
ASKS_FIRST = frozenset({"database"})


def parse_panel_arguments(raw: str) -> dict:
    """Accept one unambiguous target. Never split or repair a panel read."""

    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate panel argument")
        return fields

    try:
        args = json.loads(raw, object_pairs_hook=unique_fields)
    except (ValueError, TypeError, RecursionError):
        raise ValueError("panel_read expects one JSON object") from None
    if (
        not isinstance(args, dict)
        or args.keys() - {"panel"}
        or not isinstance(args.get("panel", ""), str)
    ):
        raise ValueError("panel_read accepts only an optional panel name")
    return args


def resolve_panel(args: dict | None) -> str | None:
    """Which panel a ``panel_read`` call means, or ``None`` if none it knows.

    ``panel`` may be a key ("docker"), a title ("Docker") or one of a
    few other names. Left out, it is the panel in front.
    """
    from polyglot_ai.core import panel_state

    known = panel_state.panels()
    if args is None or "panel" not in args:
        return panel_state.front_panel()
    asked = args["panel"]
    # An explicit empty name pins the absence of a front panel.
    if not isinstance(asked, str) or not asked.strip():
        return None
    name = " ".join(asked.lower().replace("_", " ").split())
    for ending in (" panel", " pannel", " tab", " view"):
        name = name.removesuffix(ending)
    if name in known:
        return name
    for key, title in known.items():
        if title.lower() == name:
            return key
    alias = _PANEL_ALIASES.get(name)
    return alias if alias in known else None


async def panel_read(args: dict) -> str:
    """Return what one of the app's panels is showing, as plain text.

    Arguments:

    - ``panel`` (optional): which panel. Left out, the one in front.

    Returns a JSON string. ``{"available": false, ...}`` with the list
    of panels when the name is not one of them (or none is in front),
    so the model can ask again instead of guessing.
    """
    from polyglot_ai.core import panel_state
    from polyglot_ai.core.security import redact_panel_text

    known = panel_state.panels()
    front = panel_state.front_panel()
    key = resolve_panel(args)
    if key is None:
        asked = (args or {}).get("panel")
        if isinstance(asked, str) and asked.strip().lower().startswith("terminal"):
            why = "The terminal is read with the terminal_read tool."
        elif asked:
            why = f"There is no panel called {asked!r}."
        elif not known:
            why = "No panels can be read here."
        else:
            why = "No side panel is in front. Say which panel to read."
        return json.dumps({"available": False, "message": why, "panels": known}, indent=2)

    try:
        text = panel_state.read_panel(key) or ""
    except RuntimeError:
        # The panel's window has gone (the app is closing).
        return json.dumps(
            {"available": False, "message": "That panel is not open.", "panels": known}, indent=2
        )
    # Whatever a panel shows, credentials in it are not passed on.
    text = redact_panel_text(text)
    truncated = len(text) > _PANEL_MAX_CHARS
    if truncated:
        text = text[:_PANEL_MAX_CHARS]
    return json.dumps(
        {
            "available": True,
            "panel": key,
            "title": known[key],
            "in_front": key == front,
            "truncated": truncated,
            "text": text or "(the panel is showing nothing right now)",
        },
        indent=2,
    )
