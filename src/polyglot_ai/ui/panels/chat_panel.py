"""Chat panel — AI conversation interface with streaming, attachments, and management."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from enum import StrEnum
from dataclasses import dataclass
from pathlib import Path  # noqa: F401 — still used by downstream methods we haven't touched
from typing import TYPE_CHECKING

import json

from PyQt6.QtCore import QEvent, QPoint, Qt, QTimer
from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.core.ai import model_catalog, tool_results
from polyglot_ai.core.ai.task_run import (
    ExecutionBinding,
    PendingTurn,
    ResumePoint,
    TaskAllowance,
    TaskLimit,
    TaskRun,
)
from polyglot_ai.ui.panels.chat_run import TaskStrip
from polyglot_ai.core.ai.models import Conversation, Message, ToolCall
from polyglot_ai.core.ai.tool_streaming import ToolCallAccumulator
from polyglot_ai.ui import theme
from polyglot_ai.ui import theme_colors as tc
from polyglot_ai.ui.panels import chat_icons, chat_queue
from polyglot_ai.ui.panels.chat_attachments import ATTACH_DIR as _ATTACH_DIR  # noqa: F401
from polyglot_ai.ui.panels import chat_conversation_list as conv_list_actions
from polyglot_ai.ui.panels.chat_attachments import AttachmentManager
from polyglot_ai.ui.panels.chat_commands import SLASH_COMMANDS, handle_slash_command
from polyglot_ai.ui.panels.chat_input import ChatInput
from polyglot_ai.core.review.loop_verification import compact_request, request_metrics
from polyglot_ai.ui.panels.chat_message import TEXT_LEFT, ChatMessage
from polyglot_ai.ui.panels.chat_markdown import project_path
from polyglot_ai.ui.panels.database_widgets import ElidedLabel
from polyglot_ai.ui.panels.chat_transcript import (
    ToolActivity,
    Transcript,
    TranscriptSearch,
    WorkingIndicator,
)

if TYPE_CHECKING:
    from polyglot_ai.core.ai.context import ContextBuilder
    from polyglot_ai.core.ai.provider_manager import ProviderManager
    from polyglot_ai.core.database import Database

logger = logging.getLogger(__name__)


class StreamOutcome(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    PAUSED = "paused"
    CANCELLED = "cancelled"


# Only built-in project inspection tools are available to read-only steps.
_REVIEW_TOOLS = frozenset(
    {
        "file_read",
        "file_search",
        "list_directory",
        "git_status",
        "git_diff",
        "git_log",
        "git_show_file",
    }
)


# How long after a click on a switched-off button its reason appears.
_EXPLAIN_DELAY_MS = 120

# Height of the flat buttons in the panel header.
_HEADER_BUTTON_HEIGHT = 24

# Added to the system prompt while Agent mode is on.
_AGENT_MODE_INSTRUCTION = (
    "\n\n[AGENT MODE ACTIVE] The user has asked you to work through the task "
    "on your own. Your file_write and file_patch calls, and commands that test, "
    "lint, type-check, format or build the project, run without asking the user. "
    "So do the work end to end instead of describing it: read what you need, "
    "make the edits with the file tools, run the project's tests or checks, and "
    "fix what fails. Don't stop to ask for confirmation between steps, and don't "
    "paste whole files into the chat for the user to apply. Keep your edits to "
    "what the task needs. Deleting files, committing, installing packages and "
    "other commands still need the user's approval. When the task requires one, "
    "call it: the app then shows the user an approval card, and they accept or "
    "reject it there. Don't ask for permission in your reply first, and don't "
    "give up on a step because it needs approval. Don't call these when the task "
    "doesn't need them. When you are done, finish with a short summary: what "
    "you changed, what you ran, and anything that still fails or needs a decision."
)

# Added to the system prompt for a model that can't call tools (or is
# reached through a provider that can't pass them on). The rest of the
# prompt describes tools; without this the model writes as if it had
# used them.
_PLACEHOLDER = "Reply... (/ for commands, Shift+Enter for new line)"
_NO_TOOLS_INSTRUCTION = (
    "\n\n[NO TOOLS IN THIS CHAT] You cannot call tools here: you can't read or "
    "change files, run commands or search the web, whatever the text above says. "
    "Work from the conversation and the project context you were given. When a "
    "change is needed, show it as code for the user to apply, and never say you "
    "ran, edited or checked something."
)

# Greetings / filler words that produce useless conversation titles when
# they happen to be the user's first message. ``populate_conversations``
# and the auto-title generator skip them in favour of the next real
# sentence so the sidebar doesn't fill up with rows reading just "hey".
_FILLER_FIRST_MESSAGES = frozenset(
    {
        "hi",
        "hey",
        "hello",
        "yo",
        "sup",
        "hiya",
        "ok",
        "ack",
        "thanks",
        "thx",
        "ty",
        "test",
        "testing",
        "asdf",
        ".",
        "?",
    }
)


def _format_relative_time(iso_ts: str | None) -> str:
    """Render a SQLite ``datetime('now')`` timestamp as a human phrase.

    Falls back to the raw string on any parse failure so a malformed
    DB row never crashes the sidebar render. Output examples:
        ``"just now"``, ``"5 minutes ago"``, ``"3 hours ago"``,
        ``"yesterday at 14:32"``, ``"Apr 15, 2026"``.

    Times older than ~6 days collapse to a date-only label since
    "12 days ago" stops being useful at that distance.
    """
    if not iso_ts:
        return ""
    from datetime import UTC, datetime, timedelta

    try:
        ts = datetime.fromisoformat(iso_ts)
        # SQLite stores naive UTC. Imported ISO timestamps may include an offset.
        ts = ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        return iso_ts
    now = datetime.now(UTC)
    delta = now - ts
    if delta < timedelta(seconds=45):
        return "just now"
    if delta < timedelta(minutes=2):
        return "1 minute ago"
    if delta < timedelta(hours=1):
        return f"{int(delta.total_seconds() // 60)} minutes ago"
    if delta < timedelta(hours=2):
        return "1 hour ago"
    if delta < timedelta(hours=24):
        return f"{int(delta.total_seconds() // 3600)} hours ago"
    if delta < timedelta(days=2):
        return f"yesterday at {ts.strftime('%H:%M')}"
    if delta < timedelta(days=7):
        return f"{delta.days} days ago"
    # Older — use a date so the user sees the actual point in time.
    return f"{ts:%b} {ts.day}, {ts:%Y}"


_CLASSIFIER_SYSTEM_PROMPT = (
    "You are a strict classifier. Read the conversation and respond with EXACTLY one "
    "lowercase word from this set: work, personal, research. No punctuation, no "
    "explanation, no other words.\n\n"
    "Definitions:\n"
    "- work: software development, professional tasks, business, employment, debugging, "
    "code review, IaC, deployment, anything done as part of a job\n"
    "- personal: hobbies, daily life, relationships, casual chat, creative writing, "
    "shopping, travel, entertainment\n"
    "- research: deep technical investigation, academic study, learning a new field, "
    "scientific or scholarly inquiry, exploring papers or theory\n\n"
    "If genuinely ambiguous between two, prefer 'work' for code/tech, 'personal' for "
    "everything else."
)
_CLASSIFIER_VALID = {"work", "personal", "research"}


async def _classify_conversation_category(
    messages: list,
    provider,
    model: str,
) -> str | None:
    """Ask an AI provider to bucket a conversation into work / personal / research.

    Returns the chosen category or ``None`` on any failure (no provider,
    network error, unparseable response, etc.). The caller treats
    ``None`` as "leave the category as-is" — auto-classification is
    best-effort, never destructive.

    Only the first user + first assistant turn are sent to keep the
    request small and cheap. The classifier prompt is constrained to
    one-word output; we still validate the response against a
    whitelist before returning, because the model occasionally adds
    quotes or punctuation despite the instructions.
    """
    if provider is None or not model:
        return None

    snippets: list[str] = []
    for msg in messages:
        role = getattr(msg, "role", None)
        if role not in ("user", "assistant"):
            continue
        content = (getattr(msg, "content", "") or "").strip()
        if not content:
            continue
        # Cap each snippet so even a long first message can't blow the
        # classification request budget. 600 chars is enough to read
        # the topic of any reasonable opener.
        snippet = content[:600]
        snippets.append(f"[{role}]\n{snippet}")
        if len(snippets) >= 2:
            break
    if not snippets:
        return None

    user_prompt = "Conversation:\n\n" + "\n\n".join(snippets) + "\n\nCategory:"

    # Hold the async generator in a local so we can ``aclose()`` it on
    # the early ``break``. Letting it fall through to GC means httpx /
    # httpcore finalisers run outside the event loop, which triggers a
    # sniffio ``AsyncLibraryNotFoundError`` cascade in the logs.
    response_text = ""
    stream_gen = provider.stream_chat(
        messages=[
            {"role": "system", "content": _CLASSIFIER_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        model=model,
        temperature=0.0,
        max_tokens=8,
    )
    try:
        async for chunk in stream_gen:
            if chunk.delta_content:
                response_text += chunk.delta_content
            if chunk.finish_reason:
                break
    except Exception:
        logger.debug("Auto-classify: stream_chat failed", exc_info=True)
        return None
    finally:
        # Idempotent close — safe to call after natural end-of-iteration
        # too. Without this, ``break`` leaves the underlying httpx
        # response open until garbage collection, which surfaces as
        # "RuntimeError: no running event loop" inside httpcore's
        # AsyncShieldCancellation finaliser.
        await stream_gen.aclose()

    # Tolerant parse — strip whitespace, quotes, periods; lowercase.
    cleaned = response_text.strip().strip("\"'`. ").lower().split(maxsplit=1)
    if not cleaned:
        return None
    candidate = cleaned[0]
    if candidate not in _CLASSIFIER_VALID:
        logger.debug("Auto-classify: ignoring out-of-set response %r", response_text[:100])
        return None
    return candidate


def _auto_title_from_messages(messages: list, max_len: int = 60) -> str:
    """Build a sensible conversation title from the first non-filler message.

    Trims whitespace, skips greeting-only messages, capitalises the first
    letter, collapses internal whitespace, and truncates with an ellipsis
    so titles fit cleanly in the sidebar.
    """

    def _normalize(raw: str) -> str:
        compact = " ".join(raw.split())
        if not compact:
            return ""
        if len(compact) > max_len:
            compact = compact[: max_len - 1].rstrip() + "…"
        return compact[0].upper() + compact[1:] if compact else compact

    for msg in messages:
        if getattr(msg, "role", None) != "user":
            continue
        content = (getattr(msg, "content", "") or "").strip()
        if not content:
            continue
        # Skip messages that are JUST a filler greeting; if a longer
        # message just starts with one we still keep it.
        first_word = content.split(maxsplit=1)[0].rstrip("!?.,").lower()
        if first_word in _FILLER_FIRST_MESSAGES and len(content.split()) <= 2:
            continue
        return _normalize(content)

    # Fallback: any user message at all, even if filler.
    for msg in messages:
        if getattr(msg, "role", None) == "user":
            content = (getattr(msg, "content", "") or "").strip()
            if content:
                return _normalize(content)
    return "New Chat"


def format_tool_activity(label: str, arguments: str, result: str) -> tuple[str, bool]:
    """Rich-text for a finished tool call: ``✓ Ran command  <code>ls -la</code>``.

    Returns ``(html, failed)``. ``failed`` is True when the tool's
    result reads as an error, in which case the line says so instead
    of implying success.
    """
    import html as _html

    try:
        args = json.loads(arguments) if arguments else {}
    except (json.JSONDecodeError, TypeError):
        args = {}
    if not isinstance(args, dict):
        args = {}
    detail = ""
    for key in ("command", "path", "message", "query", "pattern"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            detail = " ".join(value.split())
            break
    if len(detail) > 100:
        detail = detail[:99] + "…"

    failed = isinstance(result, str) and tool_results.failed(result)
    mark = "✗" if failed else "✓"
    text = f"{mark} {_html.escape(label)}"
    if failed:
        text += " — failed"
    if detail:
        text += (
            f"&nbsp; <span style='font-family: monospace; background: {tc.get('bg_inline_code')}; "
            f"padding: 0 4px; border-radius: 3px;'>{_html.escape(detail)}</span>"
        )
    return text, failed


_tool_done_labels = {
    "web_search": "Searched the web",
    "file_read": "Read file",
    "file_search": "Searched files",
    "list_directory": "Listed directory",
    "git_status": "Checked git status",
    "git_diff": "Got git diff",
    "git_log": "Got git log",
    "git_show_file": "Read file from git",
    "shell_exec": "Ran command",
    "file_write": "Wrote file",
    "file_patch": "Patched file",
    "file_delete": "Deleted file",
    "dir_create": "Created directory",
    "dir_delete": "Deleted directory",
    "git_commit": "Committed changes",
    "aws_cli": "Ran AWS command",
    "aws_logs_tail": "Fetched CloudWatch logs",
}


@dataclass(eq=False)
class _PausedRun:
    """A run waiting for Continue, and where it belongs."""

    button: QPushButton
    label: QLabel
    conversation: object
    root: Path | None
    model: str  # the full id
    provider: object
    model_id: str
    display_model: str
    system_prompt: str | None
    point: ResumePoint | None
    allowance: TaskAllowance | None = None


@dataclass(frozen=True)
class _ConversationOwner:
    """One transcript and the workspace it belongs to."""

    conversation: Conversation
    root: Path | None

    def matches(self, panel):
        return (
            self.conversation is panel._current_conversation
            and self.root == panel._get_project_root()
        )


@dataclass
class _PlanResumeState:
    """The original instructions and permissions, plus the last safe checkpoint."""

    plan: object
    binding: ExecutionBinding
    instruction: Message | None
    allowance: TaskAllowance | None = None
    completed: tuple[dict, ...] = ()

    @staticmethod
    def latest_instruction(conversation):
        # Assistant acknowledgements and simple status questions don't change scope.
        return next(
            (
                msg
                for msg in reversed(conversation.messages)
                if msg.role == "user"
                and msg.origin != "app"
                and (
                    msg.attachments
                    or msg.saved_images
                    or not chat_queue.status_question(msg.content or "")
                )
            ),
            None,
        )

    def revised(self):
        return self.latest_instruction(self.binding.conversation) is not self.instruction

    def matches(self, panel):
        return self.binding.matches(
            panel._current_conversation,
            panel._get_project_root(),
            panel._tool_registry,
            panel._execution_mode(),
        )


class ChatPanel(QWidget):
    """Chat interface with full conversation management, attachments, and streaming."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._provider_manager: ProviderManager | None = None
        self._checking_sign_in = False  # before a loop that needs it starts
        self._db: Database | None = None
        self._context_builder: ContextBuilder | None = None
        self._current_conversation: Conversation | None = None
        self._owner: _ConversationOwner | None = None
        self._history_generation = 0
        self._history_target: int | None = None
        self._deleting_chats: set[int] = set()
        self._clearing_history = False
        self._executing_plan = None
        self._plan_approval = None
        self._sidebar_generation = 0
        self._sidebar_scope = None
        self._save_lock = asyncio.Lock()
        self._streaming = False
        self._task_run = None
        self._run_model = ""  # the full id of the model the current run uses
        self._pending_turn: ResumePoint | None = None
        self._paused_run: _PausedRun | None = None  # what Continue may resume
        self._stream_task: asyncio.Task | None = None
        self._shipping = False
        self._workflow_running = False
        self._workflow_task: asyncio.Task | None = None
        self._workflow_read_only = False
        self._inspection_request = None
        # Set while a workflow whose steps name their own models runs
        # (see ``chat_workflows``): the model to return to afterwards.
        self._workflow_models: dict | None = None
        # What the run is doing now, as (status, detail, waiting on the
        # user), and the "round 3 of 50" note of the model's current turn.
        self._agent_status: tuple[str, str, bool] = ("", "", False)
        self._round_note = ""
        # The kind of the last failed reply (``errors.ErrorKind`` value).
        self._last_error_kind: str | None = None
        # True while a review loop drives the chat (``chat_review_loop``).
        self._loop_running = False
        self._review_loop = None
        # The pull request review that holds the chat (``chat_pr_review``).
        self._pr_run = None
        # The current conversation's last review loop, running or stopped.
        self._saved_loop = None
        # The model's notes on the long task in this conversation, if it
        # has written any (``core.ai.task_memory``).
        self._task_notes = None
        self._notes_retry = None
        self._current_assistant_msg: ChatMessage | None = None
        self._tools: list[dict] | None = None
        self._tool_registry = None
        self._mcp_client = None
        self._persisted_message_count = 0
        # Attachment state lives in AttachmentManager; constructed in
        # _setup_ui once the attach_bar widget exists.
        self._attachments: AttachmentManager | None = None
        self._current_plan = None
        self._plan_resume: _PlanResumeState | None = None
        self._onboarding_shown = False
        self._drop_overlay: QLabel | None = None
        # Model the user picked this session (or that came back with a
        # reopened conversation); it survives list refreshes, where the
        # Settings default would otherwise win.
        self._model_refresh = 0
        self._session_model: str | None = None
        # Model of a reopened conversation that the list doesn't offer
        # yet: at startup the providers haven't reported in, so a
        # subscription model isn't there to select. Applied as soon as
        # it appears; dropped when the user moves on.
        self._pending_model: str | None = None
        # Why no model is selected, when a subscription went away; said
        # when a message is sent without one.
        self._model_notice = ""
        self._tool_restriction = ""
        self._restriction_timer = QTimer(self)
        self._restriction_timer.setSingleShot(True)
        self._restriction_timer.timeout.connect(self._show_tool_restriction)
        self._restriction_button: QPushButton | None = None
        # Agent mode: the AI edits project files and runs tests, linters
        # and builds without an approval card for each step. The saved
        # preference is read once, when the panel can first see Settings.
        self._agent_mode = False
        self._agent_pref_loaded = False
        # Files the AI edited during the run in progress, in order, for
        # the summary shown when the run ends.
        self._agent_run_paths: list[str] = []
        # Files a command changed that were too large to keep for rollback.
        self._agent_run_untracked: list[str] = []
        # Task-aware state — populated when set_event_bus() runs after
        # init_task_manager() has bound the global manager.
        self._task_manager = None
        self._active_task = None
        self._event_bus = None

        self._setup_ui()
        self._apply_theme_styles()
        theme.connect_theme_changed(self._apply_theme_styles)

        # Accept drops on the entire chat panel
        self.setAcceptDrops(True)

    # ─── UI Setup ───────────────────────────────────────────────────

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Header. One quiet row under the tab bar: the label on the left,
        # three flat buttons on the right. The buttons carry no fill or
        # border until hovered, so the row doesn't compete with the tabs
        # above it or the conversation below.
        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(12, 6, 8, 6)
        header_layout.setSpacing(2)
        self._header_label = QLabel("AI ASSISTANT")
        self._header_label.setTextFormat(Qt.TextFormat.PlainText)
        self._header_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        header_layout.addWidget(self._header_label, 1)
        self._rename_btn = QPushButton("✎")
        self._rename_btn.setToolTip("Rename conversation")
        self._rename_btn.setFixedWidth(28)
        self._rename_btn.clicked.connect(self._rename_current)
        self._rename_btn.hide()
        header_layout.addWidget(self._rename_btn)
        self._find_btn = QPushButton("Find")
        self._find_btn.setToolTip("Find in chat or browse bookmarks (Ctrl+F)")
        header_layout.addWidget(self._find_btn)

        # Bootstrap-mode toggle. When enabled, shell_exec is auto-
        # approved for 15 minutes so `npm install` / `pip install` /
        # `go mod tidy` / etc. during project scaffolding don't need a
        # per-command approval dialog. The button label reflects the
        # active state; a QTimer refreshes it once a second so the
        # countdown stays honest and the button auto-reverts when the
        # deadline passes.
        self._bootstrap_btn = QPushButton("  Bootstrap")
        self._bootstrap_btn.setFixedHeight(_HEADER_BUTTON_HEIGHT)
        self._bootstrap_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._bootstrap_btn.setToolTip(
            "Bootstrap mode: auto-approve shell_exec for 15 minutes so "
            "scaffolding commands (npm/pip/go/cargo install) don't prompt. "
            "Click again to end early."
        )
        self._bootstrap_btn.setIcon(chat_icons.make_unlock_icon())
        self._bootstrap_btn.clicked.connect(self._toggle_bootstrap_mode)
        header_layout.addWidget(self._bootstrap_btn)

        from PyQt6.QtCore import QTimer

        self._bootstrap_timer = QTimer(self)
        self._bootstrap_timer.setInterval(1000)
        self._bootstrap_timer.timeout.connect(self._refresh_bootstrap_label)

        header_layout.addSpacing(6)

        # Chat-history sidebar toggle. Hidden by default so the panel
        # opens straight into the conversation — the sidebar (search,
        # category filters, conversation list) slides in only when
        # asked for, checked state doubles as the open/closed indicator.
        self._history_btn = QPushButton()
        self._history_btn.setFixedSize(_HEADER_BUTTON_HEIGHT + 2, _HEADER_BUTTON_HEIGHT)
        self._history_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._history_btn.setToolTip("Show chat history")
        self._history_btn.setIcon(chat_icons.make_history_icon())
        self._history_btn.setCheckable(True)
        self._history_btn.toggled.connect(self._toggle_history_sidebar)
        header_layout.addWidget(self._history_btn)

        self._new_chat_btn = QPushButton("  New")
        self._new_chat_btn.setFixedHeight(_HEADER_BUTTON_HEIGHT)
        self._new_chat_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._new_chat_btn.setToolTip("Start a new conversation")
        self._new_chat_btn.setIcon(chat_icons.make_plus_icon())
        self._new_chat_btn.clicked.connect(self._new_conversation)
        header_layout.addWidget(self._new_chat_btn)
        layout.addLayout(header_layout)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self._chat_splitter = splitter

        # ── Conversation sidebar ──
        sidebar = QWidget()
        self._history_sidebar = sidebar
        sidebar.setMaximumWidth(240)
        sidebar.setVisible(False)
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_layout.setSpacing(0)

        # Search bar
        self._search_input = QLineEdit()
        self._search_input.setPlaceholderText("Search conversations...")
        self._search_input.setFixedHeight(28)
        self._search_input.textChanged.connect(self._on_conversation_search)
        sidebar_layout.addWidget(self._search_input)

        # Debounce for the message-content half of the search: titles
        # filter instantly on each keystroke; the DB LIKE query over
        # message bodies waits for a typing pause.
        from PyQt6.QtCore import QTimer as _QTimer

        self._conv_search_timer = _QTimer(self)
        self._conv_search_timer.setSingleShot(True)
        self._conv_search_timer.setInterval(300)
        self._conv_search_timer.timeout.connect(self._start_conversation_content_search)

        # Category filter buttons
        self._cat_widget = QWidget()
        cat_column = QVBoxLayout(self._cat_widget)
        cat_column.setContentsMargins(4, 2, 4, 2)
        cat_column.setSpacing(2)
        cat_layout = QHBoxLayout()
        cat_layout.setContentsMargins(0, 0, 0, 0)
        cat_layout.setSpacing(2)
        cat_column.addLayout(cat_layout)
        # Project scope: on by default so the list shows this project's
        # chats (plus unscoped ones); off = every project's history.
        self._scope_project_only = True
        self._scope_btn = QPushButton("This project")
        self._scope_btn.setCheckable(True)
        self._scope_btn.setChecked(True)
        self._scope_btn.setFixedHeight(20)
        self._scope_btn.setToolTip(
            "Show only conversations started in the current project "
            "(plus ones started with no project open). Click to show all projects."
        )
        self._scope_btn.clicked.connect(self._toggle_project_scope)
        cat_column.addWidget(self._scope_btn)
        self._active_category = "all"
        self._cat_buttons = {}
        for cat_name in ("All", "Work", "Personal", "Research"):
            btn = QPushButton(cat_name)
            btn.setCheckable(True)
            btn.setFixedHeight(20)
            btn.clicked.connect(lambda checked, c=cat_name.lower(): self._filter_category(c))
            cat_layout.addWidget(btn)
            self._cat_buttons[cat_name.lower()] = btn
        self._cat_buttons["all"].setChecked(True)
        sidebar_layout.addWidget(self._cat_widget)

        self._conv_list = QListWidget()
        # Force right-side ellipsis so long titles end with "…" rather
        # than being clipped mid-word — the Qt default is to fade the
        # rightmost glyphs, which looked accidental.
        self._conv_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        # Uniform row height makes the column read as a tidy list
        # rather than a stack of variable-height rows.
        self._conv_list.setUniformItemSizes(True)
        self._conv_list.setSpacing(0)
        # Tightened to match the Claude.ai history sidebar density:
        # smaller vertical row padding (5px), zero margin between rows
        # (relying on hover/select backgrounds for separation), reduced
        # list-level padding. Result is roughly the same row height as
        # claude.ai's "Recents" list — visibly more conversations on
        # screen at once without feeling cramped.
        self._conv_list.currentRowChanged.connect(self._on_conversation_selected)
        self._conv_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._conv_list.customContextMenuRequested.connect(
            lambda pos: conv_list_actions.show_context_menu(self, pos)
        )
        sidebar_layout.addWidget(self._conv_list)

        splitter.addWidget(sidebar)

        # ── Message area ──
        msg_container = QWidget()
        msg_layout = QVBoxLayout(msg_container)
        msg_layout.setContentsMargins(0, 0, 0, 0)
        msg_layout.setSpacing(0)

        self._transcript_search = TranscriptSearch(self)
        msg_layout.addWidget(self._transcript_search)
        self._find_btn.clicked.connect(self.open_transcript_search)
        self._scroll = Transcript()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._message_widget = QWidget()
        self._message_layout = QVBoxLayout(self._message_widget)
        self._message_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._message_layout.setSpacing(0)
        self._message_layout.setContentsMargins(12, 12, 12, 0)

        self._welcome = QLabel()
        self._welcome.setTextFormat(Qt.TextFormat.RichText)
        self._welcome.setWordWrap(True)
        self._message_layout.addWidget(self._welcome)

        # The messages and, under the last of them, the line that says
        # the AI is still at work. It is kept out of ``_message_layout``
        # so that code walking the messages never meets it.
        transcript_body = QWidget()
        body_layout = QVBoxLayout(transcript_body)
        body_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        body_layout.setSpacing(0)
        body_layout.setContentsMargins(0, 0, 0, 48)
        body_layout.addWidget(self._message_widget)
        self._working = WorkingIndicator()
        body_layout.addWidget(self._working)
        self._scroll.setWidget(transcript_body)
        msg_layout.addWidget(self._scroll, stretch=1)

        # ── Attachment preview bar (hidden by default) ──
        self._attach_bar = QWidget()
        self._attach_bar.setFixedHeight(40)
        self._attach_bar.hide()
        self._attach_bar_layout = QHBoxLayout(self._attach_bar)
        self._attach_bar_layout.setContentsMargins(12, 4, 12, 4)
        self._attach_bar_layout.setSpacing(6)
        msg_layout.addWidget(self._attach_bar)
        # Manager owns the pending-attachment list and renders chips
        # into the bar. Constructed here because it needs the widgets
        # above.
        self._attachments = AttachmentManager(self._attach_bar, self._attach_bar_layout)

        # ── Input area ──
        chat_icons.create_arrow_png()

        input_wrapper = QWidget()
        input_wrapper.setStyleSheet("background: transparent;")
        wrapper_layout = QVBoxLayout(input_wrapper)
        wrapper_layout.setContentsMargins(10, 4, 10, 8)
        wrapper_layout.setSpacing(0)

        self._input_card = QWidget()
        self._input_card.setObjectName("inputCard")
        card_layout = QVBoxLayout(self._input_card)
        card_layout.setContentsMargins(4, 4, 4, 4)
        card_layout.setSpacing(0)

        self._message_queue = chat_queue.MessageQueue()
        self._message_queue.edit_requested.connect(lambda item: chat_queue.edit(self, item))

        self._input = ChatInput()
        self._input.set_commands(SLASH_COMMANDS)
        self._input.setPlaceholderText(_PLACEHOLDER)
        self._input.setMinimumHeight(36)
        self._input.setMaximumHeight(100)
        self._input.submit_requested.connect(self._on_send)
        self._input.file_dropped.connect(self._attachments.add_from_path)
        self._input.image_pasted.connect(self._attachments.add_from_pixmap)
        card_layout.addWidget(self._input)

        # Toolbar — clean layout: [attach] [model] — [status] — [send/stop]
        toolbar = QWidget()
        toolbar.setObjectName("cardToolbar")
        toolbar.setFixedHeight(34)
        toolbar.setStyleSheet("background: transparent; border: none;")
        toolbar_layout = QHBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(8, 0, 8, 4)
        toolbar_layout.setSpacing(4)

        _icon_btn_style = f"""
            QPushButton {{
                background-color: transparent; border: none;
                border-radius: {tc.RADIUS_SM}px; padding: 4px;
            }}
            QPushButton:hover {{ background-color: {tc.get("bg_hover")}; }}
        """

        # Attach button — painted icon
        self._plus_btn = QPushButton()
        self._plus_btn.setObjectName("toolbarIconBtn")
        self._plus_btn.setFixedSize(28, 28)
        self._plus_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._plus_btn.setToolTip("Attach files, templates, and more")
        self._plus_btn.setIcon(chat_icons.make_toolbar_icon("plus"))
        self._plus_btn.clicked.connect(self._show_plus_menu)
        toolbar_layout.addWidget(self._plus_btn)

        # Model picker — a button that opens a searchable list
        from polyglot_ai.ui.widgets.model_picker import ModelPicker

        self._model_picker = ModelPicker()
        self._model_picker.setMaximumWidth(230)
        self._populate_default_models()
        self._model_picker.model_changed.connect(self._on_model_changed)
        self._model_picker.model_picked.connect(self._on_model_picked)
        self._model_picker.default_chosen.connect(self._on_default_model_chosen)
        self._model_picker.setup_requested.connect(lambda _family: self._open_settings_from_menu())
        self._model_picker.about_to_open.connect(self._sync_model_prefs)
        toolbar_layout.addWidget(self._model_picker)
        self._context_info = QPushButton("Context")
        self._context_info.setToolTip(
            "Inspect the last request's estimated input and project files"
        )
        self._context_info.clicked.connect(self._show_context)
        self._context_rules: dict[str, dict[str, str]] = {}
        self._files_root: Path | None = None
        self._manage_btn = QPushButton("Files")
        self._manage_btn.setToolTip("Pin or exclude automatic project excerpts")
        self._manage_btn.clicked.connect(self._manage_context)
        self._chat_btn = QPushButton("Chat")
        self._chat_btn.setCheckable(True)
        self._chat_btn.setChecked(True)
        self._chat_btn.setFixedHeight(24)
        self._chat_btn.clicked.connect(self._select_chat)
        toolbar_layout.addWidget(self._chat_btn)
        self._last_context = "No request yet."

        # Plan mode toggle (small pill)
        self._plan_btn = QPushButton("Plan")
        self._plan_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._plan_tip = "Ask AI to plan before coding"
        self._plan_btn.setToolTip(self._plan_tip)
        self._plan_btn.setFixedHeight(24)
        self._plan_btn.setCheckable(True)
        self._plan_btn.clicked.connect(self._toggle_plan_mode)
        self._plan_mode = False
        toolbar_layout.addWidget(self._plan_btn)

        # Agent mode toggle (small pill). On: file edits and
        # verification commands run without an approval card.
        self._agent_btn = QPushButton("Agent")
        self._agent_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._agent_tip = (
            "Agent mode: the AI works through the task on its own. It edits "
            "project files and runs tests, linters and builds without asking.\n"
            "Deleting files, committing, installing packages and anything "
            "outside the project still ask first.\n"
            "Every edit is listed in the Changes tab, where you can roll it back."
        )
        self._agent_btn.setToolTip(self._agent_tip)
        self._agent_btn.setFixedHeight(24)
        self._agent_btn.setCheckable(True)
        self._agent_btn.toggled.connect(self.set_agent_mode)
        toolbar_layout.addWidget(self._agent_btn)

        # Review loop (small pill): one model builds, another reviews,
        # until approved. Clicking opens its setup; lit while it is on.
        self._loop_btn = QPushButton("Loop")
        self._loop_btn.setObjectName("loopBtn")
        self._loop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._loop_btn.setToolTip(
            "Review loop: one model does the task in Agent mode, another reviews the "
            "changes, and the first fixes the findings, until the reviewer approves. "
            "Click to set it up."
        )
        self._loop_btn.setFixedHeight(24)
        self._loop_btn.setCheckable(True)
        self._loop_btn.clicked.connect(self._open_loop_setup)
        toolbar_layout.addWidget(self._loop_btn)

        # Web search toggle — icon button
        self._search_btn = QPushButton()
        self._search_btn.setObjectName("toolbarSearchBtn")
        self._search_btn.setFixedSize(28, 28)
        self._search_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._search_btn.setToolTip("Enable web search for current information")
        self._search_btn.setCheckable(True)
        self._search_btn.setIcon(chat_icons.make_toolbar_icon("search"))
        self._search_btn.clicked.connect(self._toggle_search_mode)
        self._search_mode = False
        toolbar_layout.addWidget(self._search_btn)
        for button in (self._plan_btn, self._agent_btn, self._search_btn):
            button.installEventFilter(self)  # see ``eventFilter``

        # Templates button — painted icon
        self._template_btn = QPushButton()
        self._template_btn.setObjectName("toolbarTplBtn")
        self._template_btn.setFixedSize(28, 28)
        self._template_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._template_btn.setToolTip("Prompt templates")
        self._template_btn.setIcon(chat_icons.make_toolbar_icon("template"))
        self._template_btn.clicked.connect(self._show_template_menu)
        toolbar_layout.addWidget(self._template_btn)

        toolbar_layout.addStretch()

        # Status area (streaming indicator + token count)
        self._status_widget = QWidget()
        self._status_widget.setStyleSheet("background: transparent;")
        status_layout = QHBoxLayout(self._status_widget)
        status_layout.setContentsMargins(0, 0, 0, 0)
        status_layout.setSpacing(4)

        self._streaming_dot = QLabel("●")
        self._streaming_dot.hide()
        status_layout.addWidget(self._context_info)
        status_layout.addWidget(self._manage_btn)
        status_layout.addStretch()
        status_layout.addWidget(self._streaming_dot)

        self._token_label = QLabel("")
        status_layout.addWidget(self._token_label)

        self._cap_label = QLabel("")
        status_layout.addWidget(self._cap_label)
        card_layout.insertWidget(0, self._status_widget)

        # Stop shows during a run; Send stays, for a follow-up (``chat_queue``)
        self._stop_btn = QPushButton("■ Stop")
        self._stop_btn.setFixedHeight(28)
        self._stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._stop_btn.setToolTip("Stop generation")
        self._stop_btn.clicked.connect(self._stop_generation)
        self._stop_btn.hide()
        toolbar_layout.addWidget(self._stop_btn)

        self._send_btn = QPushButton()
        self._send_btn.setFixedSize(32, 32)
        self._send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._send_btn.setToolTip("Send message (Enter)")
        self._send_btn.setIcon(chat_icons.make_send_icon())
        self._send_btn.clicked.connect(self._on_send)
        toolbar_layout.addWidget(self._send_btn)

        card_layout.addWidget(toolbar)

        # Agent status indicator (shown during streaming)
        self._agent_status_label = ElidedLabel()
        self._agent_status_label.setTextFormat(Qt.TextFormat.PlainText)
        self._agent_status_label.setVisible(False)
        card_layout.addWidget(self._agent_status_label)
        self._task_strip = TaskStrip(self)
        card_layout.addWidget(self._task_strip)

        wrapper_layout.addWidget(self._message_queue)
        wrapper_layout.addWidget(self._input_card)
        msg_layout.addWidget(input_wrapper)
        splitter.addWidget(msg_container)
        # The sidebar starts hidden (see self._history_btn) — give the
        # message area the full width until the user asks for history.
        splitter.setSizes([0, 1000])

        layout.addWidget(splitter)

    def _toggle_history_sidebar(self, checked: bool) -> None:
        """Show/hide the conversation sidebar behind the history button."""
        self._history_sidebar.setVisible(checked)
        if checked:
            self._chat_splitter.setSizes([220, 780])
            self._search_input.setFocus()
        self._history_btn.setToolTip("Hide chat history" if checked else "Show chat history")

    def _chrome_button_style(self) -> str:
        """Flat header button: no fill or border until hovered."""
        return (
            f"QPushButton {{ font-size: {tc.FONT_SM}px; font-weight: 600; padding: 0 8px; "
            f"background: transparent; color: {tc.get('text_primary')}; "
            f"border: none; border-radius: {tc.RADIUS_SM}px; }}"
            f"QPushButton:hover {{ background: {tc.get('bg_hover')}; "
            f"color: {tc.get('text_heading')}; }}"
            f"QPushButton:pressed, QPushButton:checked {{ background: {tc.get('bg_hover')}; }}"
        )

    def _apply_theme_styles(self) -> None:
        """(Re)apply token-based chrome styles; connected to theme changes."""
        self._header_label.setStyleSheet(
            f"font-size: {tc.FONT_SM}px; font-weight: bold; color: {tc.get('text_tertiary')}; letter-spacing: 1px;"
        )
        # The icons are painted in a theme colour, so repaint them too.
        self._new_chat_btn.setIcon(chat_icons.make_plus_icon())
        self._new_chat_btn.setStyleSheet(self._chrome_button_style())
        self._model_picker.apply_theme()
        self._working.apply_theme()
        self._task_strip.apply_theme()
        self._history_btn.setIcon(chat_icons.make_history_icon())
        self._history_btn.setStyleSheet(self._chrome_button_style())
        self._refresh_bootstrap_label()
        self._search_input.setStyleSheet(f"""
            QLineEdit {{
                font-size: {tc.FONT_MD}px; padding: 4px 8px;
                background: {tc.get("bg_card")}; border: 1px solid {tc.get("border_primary")};
                border-radius: {tc.RADIUS_MD}px; color: {tc.get("text_primary")}; margin: 4px;
            }}
            QLineEdit:focus {{ border-color: {tc.get("accent_primary")}; }}
        """)
        self._cat_widget.setStyleSheet(f"background: {tc.get('bg_surface')};")
        _cat_pill = f"""
            QPushButton {{
                background: transparent; color: {tc.get("text_tertiary")};
                font-size: {tc.FONT_XS}px; border: none;
                border-radius: {tc.RADIUS_SM}px; padding: 2px 8px;
            }}
            QPushButton:hover {{ color: {tc.get("text_heading")}; background: {tc.get("bg_hover_subtle")}; }}
            QPushButton:checked {{
                background: {tc.get("accent_primary")}; color: {tc.get("text_on_accent")};
            }}
        """
        for btn in self._cat_buttons.values():
            btn.setStyleSheet(_cat_pill)
        self._scope_btn.setStyleSheet(_cat_pill)
        self._conv_list.setStyleSheet(f"""
            QListWidget {{
                font-size: {tc.FONT_MD}px;
                background: {tc.get("bg_surface")};
                border: none;
                outline: none;
                padding: 2px 0;
            }}
            QListWidget::item {{
                padding: 5px 10px;
                margin: 0px 4px;
                border-radius: {tc.RADIUS_SM}px;
                color: {tc.get("text_primary")};
            }}
            QListWidget::item:selected {{
                background: {tc.get("bg_active")};
                color: {tc.get("text_heading")};
            }}
            QListWidget::item:hover:!selected {{
                background: {tc.get("bg_hover_subtle")};
            }}
        """)
        q = f"<span style='color:{tc.get('accent_info')};'>&#x275D;</span>"
        sep = f"border-bottom:1px solid {tc.get('border_secondary')};"
        row = f"color:{tc.get('text_primary')}; font-size:{tc.FONT_BASE}px; padding:6px 0;"
        self._welcome.setText(
            f"<div style='text-align:center; padding:24px;'>"
            f"<div style='font-size:18px; font-weight:600; color:{tc.get('text_heading')}; "
            f"margin-bottom:16px;'>Polyglot AI</div>"
            # Two columns
            f"<table width='100%' cellpadding='0' cellspacing='12'><tr>"
            # Left: coding
            f"<td valign='top' style='background:{tc.get('bg_surface')}; "
            f"border-radius:8px; padding:16px; width:48%;'>"
            f"<div style='font-size:{tc.FONT_MD}px; font-weight:600; color:{tc.get('accent_success')}; "
            f"margin-bottom:10px;'>CODE WITH AI</div>"
            f"<div style='{row} {sep}'>{q} Review this file for bugs</div>"
            f"<div style='{row} {sep}'>{q} Write tests for main.py</div>"
            f"<div style='{row}'>{q} Refactor for readability</div>"
            f"<div style='font-size:{tc.FONT_XS}px; color:{tc.get('text_muted')}; margin-top:8px;'>"
            f"Open a project first (Ctrl+Shift+O)</div>"
            f"</td>"
            # Right: general chat
            f"<td valign='top' style='background:{tc.get('bg_surface')}; "
            f"border-radius:8px; padding:16px; width:48%;'>"
            f"<div style='font-size:{tc.FONT_MD}px; font-weight:600; color:{tc.get('accent_info')}; "
            f"margin-bottom:10px;'>JUST CHAT</div>"
            f"<div style='{row} {sep}'>{q} Explain a concept to me</div>"
            f"<div style='{row} {sep}'>{q} Help me draft an email</div>"
            f"<div style='{row}'>{q} Search for the latest docs</div>"
            f"<div style='font-size:{tc.FONT_XS}px; color:{tc.get('text_muted')}; margin-top:8px;'>"
            f"No project needed — just start typing</div>"
            f"</td>"
            f"</tr></table>"
            f"<div style='font-size:{tc.FONT_SM}px; color:{tc.get('text_muted')}; margin-top:12px;'>"
            f"Add an API key in Settings (Ctrl+,) to get started</div>"
            f"</div>"
        )
        self._welcome.setStyleSheet(
            f"color: {tc.get('text_secondary')}; padding: 20px; "
            f"background-color: {tc.get('bg_surface_raised')}; border-radius: {tc.RADIUS_MD}px;"
        )
        self._attach_bar.setStyleSheet(
            f"background: {tc.get('bg_surface_overlay')}; border-top: 1px solid {tc.get('border_primary')};"
        )
        self._input_card.setStyleSheet(f"""
            QWidget#inputCard {{
                background-color: {tc.get("bg_chat_input")};
                border: 1px solid {tc.get("border_input")};
                border-radius: {tc.RADIUS_LG}px;
            }}
        """)
        self._input.setStyleSheet(f"""
            QTextEdit {{
                font-size: {tc.FONT_LG}px; background-color: transparent;
                color: {tc.get("text_heading")}; border: none;
                padding: 8px 14px 6px 14px;
                selection-background-color: {tc.get("bg_active")};
            }}
        """)
        self._plus_btn.setStyleSheet(f"""
            #toolbarIconBtn {{
                background-color: transparent; border: none;
                border-radius: {tc.RADIUS_SM}px; padding: 4px;
            }}
            #toolbarIconBtn:hover {{ background-color: {tc.get("bg_hover")}; }}
        """)
        self._agent_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {tc.get("text_tertiary")};
                font-size: {tc.FONT_SM}px; border: 1px solid {tc.get("border_card")};
                border-radius: {tc.RADIUS_LG}px; padding: 2px 10px;
            }}
            QPushButton:hover {{ color: {tc.get("text_heading")}; border-color: {tc.get("border_input")}; }}
            QPushButton:checked {{
                background: {tc.get("accent_primary")}; color: {tc.get("text_on_accent")};
                border-color: {tc.get("accent_primary")}; font-weight: 600;
            }}
        """)
        self._chat_btn.setStyleSheet(self._agent_btn.styleSheet())
        self._loop_btn.setStyleSheet(self._agent_btn.styleSheet())
        self._plan_btn.setStyleSheet(self._agent_btn.styleSheet())
        for button in (self._find_btn, self._rename_btn, self._manage_btn, self._context_info):
            button.setStyleSheet(self._chrome_button_style())
        self._search_btn.setStyleSheet(f"""
            #toolbarSearchBtn {{
                background-color: transparent; border: none;
                border-radius: {tc.RADIUS_SM}px; padding: 4px;
            }}
            #toolbarSearchBtn:hover {{ background-color: {tc.get("bg_hover")}; }}
            #toolbarSearchBtn:checked {{
                background-color: {tc.get("accent_info")};
                border-radius: {tc.RADIUS_SM}px;
            }}
        """)
        self._template_btn.setStyleSheet(f"""
            #toolbarTplBtn {{
                background-color: transparent; border: none;
                border-radius: {tc.RADIUS_SM}px; padding: 4px;
            }}
            #toolbarTplBtn:hover {{ background-color: {tc.get("bg_hover")}; }}
        """)
        self._streaming_dot.setStyleSheet(
            f"color: {tc.get('accent_success')}; font-size: 8px; background: transparent;"
        )
        self._token_label.setStyleSheet(
            f"font-size: {tc.FONT_XS}px; color: {tc.get('text_muted')}; background: transparent;"
        )
        self._cap_label.setStyleSheet(
            f"font-size: {tc.FONT_XS}px; color: {tc.get('text_muted')}; background: transparent;"
        )
        self._stop_btn.setStyleSheet(f"""
            QPushButton {{
                font-size: {tc.FONT_SM}px; font-weight: bold;
                padding: 2px 12px; background-color: {tc.get("accent_danger")};
                color: {tc.get("text_on_accent")}; border: none; border-radius: {tc.RADIUS_SM}px;
            }}
            QPushButton:hover {{ background-color: {tc.get("accent_danger_hover")}; }}
        """)
        self._send_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {tc.get("bg_send_btn")}; border: none; border-radius: 16px;
                padding: 4px;
            }}
            QPushButton:hover {{ background-color: {tc.get("bg_send_btn_hover")}; }}
            QPushButton:pressed {{ background-color: {tc.get("text_primary")}; }}
            QPushButton:disabled {{ background-color: {tc.get("bg_hover")}; }}
        """)
        self._agent_status_label.setStyleSheet(
            f"font-size: {tc.FONT_SM}px; color: {tc.get('text_tertiary')}; padding: 2px 8px; background: transparent;"
        )

    def _populate_default_models(self) -> None:
        """Fill the picker from the catalogue until providers report in.

        ``populate_models`` replaces this with what the user's keys
        actually serve. Until then (and when that request fails) every
        catalogued model is offered so the picker is never empty.
        """
        from polyglot_ai.ui.widgets.model_picker import default_options

        self._model_picker.set_options(default_options())
        self._sync_model_prefs()
        # A placeholder list: nothing is known yet about which
        # subscriptions are connected, so nothing is said about them.
        self._select_preferred_model(announce=False)

    def _sync_model_prefs(self) -> None:
        """Load the starred default and the recent list from Settings."""
        self._model_picker.set_default(str(self._setting("ai.default_model") or ""))
        recent = self._setting("ai.recent_models")
        self._model_picker.set_recent(recent if isinstance(recent, list) else [])

    def _select_preferred_model(
        self, previous: str | None = None, *, announce: bool = True
    ) -> None:
        """Pick the model the panel should be on after the list changed.

        A reopened conversation's model that was waiting for its
        provider comes first, then a model the user chose in this
        session. Otherwise the Settings default, which may
        be a bare name ("gpt-5.5") or provider-qualified
        ("openai:gpt-5.5"). Otherwise whatever is still selected, and
        failing all of that the first model in the list.

        One case selects nothing: the model in use (or the default) ran
        on a subscription that is no longer connected. Falling back
        would land on the same model name under an API key, or another
        paid model, and start spending credit without anyone choosing
        to. ``previous`` is what was selected before the list changed.
        """
        picker = self._model_picker
        if self._pending_model and picker.select(self._pending_model):
            self._session_model = picker.current_id()
            self._pending_model = None
        lost = self._restore_selection(previous)
        if lost:
            # Remember even an automatically selected subscription across
            # subsequent refreshes, when the picker is already empty.
            if announce:
                self._session_model = lost
            picker.clear_selection()
            self._set_model_notice(lost if announce else "")
            return
        # The selection may not have changed (so no signal), but the
        # label can still be blank from before the status bar existed.
        if getattr(self, "_cap_label", None) is not None and picker.current_id():
            self._on_model_changed(picker.current_id())

    def _restore_selection(self, previous: str | None) -> str | None:
        """Select the preferred model that is on offer.

        Returns the subscription model that should have been selected
        and can't be, when there is one; nothing is selected then.
        """
        picker = self._model_picker

        def gone_subscription(full_id: str) -> bool:
            provider = model_catalog.provider_of(full_id)
            return model_catalog.is_subscription(provider) and picker.resolve(full_id) is None

        session = self._session_model
        if session:
            if picker.select(session):
                return None
            if gone_subscription(session):
                return session
        # What was on screen a moment ago, chosen or not.
        shown = picker.current_id() or previous
        if shown and gone_subscription(shown):
            return shown
        default = str(self._setting("ai.default_model") or "")
        if default:
            if picker.select(default):
                return None
            if gone_subscription(default):
                return default
        if not (shown and picker.select(shown)):
            picker.select_first()
        return None

    def _set_model_notice(self, lost: str) -> None:
        """Say why no model is selected (``lost``: the subscription model that went away)."""
        if not lost:
            self._model_notice = ""
            if getattr(self, "_cap_label", None) is not None:
                self._cap_label.setText("")
                self._cap_label.setToolTip("")
            return
        which = model_catalog.subscription_label(model_catalog.provider_of(lost))
        name = model_catalog.display_name(lost)
        self._model_notice = (
            f"No model is selected. {name} runs on your {which}, which isn't connected. "
            "Sign in again in Settings → Accounts, or choose another model. "
            "Models under an API key are billed per use, so one wasn't picked for you."
        )
        if getattr(self, "_cap_label", None) is not None:
            self._cap_label.setText(f"{which[0].upper()}{which[1:]} not connected · choose a model")
            self._cap_label.setToolTip(self._model_notice)

    def _on_model_changed(self, full_id: str) -> None:
        """The selected model changed: show what it can do, switch off what it can't."""
        self._model_notice = ""
        self._cap_label.setToolTip("")
        provider = model_catalog.provider_of(full_id)
        if model_catalog.is_text_only(provider):
            self._cap_label.setText("Text chat only")
        else:
            caps = model_catalog.capabilities(full_id)
            parts = []
            if caps["vision"]:
                parts.append("Vision")
            if caps["tools"]:
                parts.append("Tools")
            if caps["reasoning"]:
                parts.append("Reasoning")
            if caps["fast"]:
                parts.append("Fast")
            self._cap_label.setText(" · ".join(parts))
        self._apply_model_limits(full_id)
        self._get_ready_for(full_id)

    def _get_ready_for(self, full_id: str | None) -> None:
        """Let a provider that is slow to start prepare for the next message.

        The Google sign-in starts a CLI for every reply, which spends
        seconds signing in before it reads the prompt. Told which model
        and tools are coming, it does that now. Other providers have
        no ``warm_up`` and nothing happens.
        """
        manager = getattr(self, "_provider_manager", None)
        if not manager or not full_id:
            return
        try:
            found = manager.get_provider_for_model(full_id)
            chosen = found[0] if found else None
            # A provider the chat has moved away from stops waiting.
            for other in getattr(manager, "get_all_providers", list)():
                release = getattr(other, "release", None)
                if other is not chosen and callable(release):
                    release()
            warm_up = getattr(chosen, "warm_up", None)
            if callable(warm_up):
                provider, model_id = found
                warm_up(model_id, self._tools_for(model_id, getattr(provider, "name", "")))
        except Exception:
            logger.debug("Could not prepare %s ahead of the next message", full_id, exc_info=True)

    def _no_tools_reason(self, full_id: str) -> str:
        """Why the selected model can't use tools, in a sentence."""
        provider = model_catalog.provider_of(full_id)
        name = model_catalog.display_name(full_id)
        if "tools" in model_catalog.provider_limits(provider):
            which = model_catalog.subscription_label(provider)
            other = model_catalog.paid_alternative(provider)
            return (
                f"{name} is running through your {which}, which is text "
                f"chat only. Pick {other} to use this."
            )
        return f"{name} can't call tools. Pick another model to use this."

    def _apply_model_limits(self, full_id: str) -> None:
        """Disable Plan, Agent and web search for a model that can't call tools.

        All three work by the model calling tools. Left enabled, they
        would look switched on while doing nothing. The choices
        themselves are kept, so switching back to a capable model
        restores them.
        """
        can_use_tools = model_catalog.supports_tools(full_id)
        self._restriction_timer.stop()
        self._restriction_button = None
        # Qt shares a tooltip across widgets. Leave unrelated tips alone.
        if self._tool_restriction and QToolTip.text() == self._tool_restriction:
            QToolTip.hideText()
        self._tool_restriction = "" if can_use_tools else self._no_tools_reason(full_id)
        for button, tip in (
            (self._plan_btn, self._plan_tip),
            (self._agent_btn, self._agent_tip),
            (getattr(self, "_search_btn", None), None),
        ):
            if button is None:
                continue
            if tip is None:
                # Remember this button's own tooltip the first time.
                tip = button.property("_normal_tip")
                if tip is None:
                    tip = button.toolTip()
                    button.setProperty("_normal_tip", tip)
            # A review loop sets the mode itself and puts it back; a click
            # mid-loop would change the builder's permissions under it.
            locked = (self._loop_running or self._streaming) and button is not getattr(
                self, "_search_btn", None
            )
            button.setEnabled(can_use_tools and not locked)
            button.setToolTip(tip if can_use_tools else self._tool_restriction)

    def eventFilter(self, watched, event) -> bool:
        """Explain tool restrictions on release, after Qt dismisses any hover tip."""
        if (
            event.type() == QEvent.Type.MouseButtonRelease
            and event.button() == Qt.MouseButton.LeftButton
            and self._tool_restriction
            and self.isEnabled()
            and watched in (self._plan_btn, self._agent_btn, self._search_btn)
            and not watched.isEnabled()
            and watched.rect().contains(event.position().toPoint())
        ):
            # A moment later, not now. Qt hides any tooltip on a mouse
            # release, and on the window becoming active, which the same
            # click causes when the app was in the background.
            self._restriction_button = watched
            self._restriction_timer.start(_EXPLAIN_DELAY_MS)
        return super().eventFilter(watched, event)

    def _show_tool_restriction(self) -> None:
        """Say why ``button`` is off, if the selected model is still the reason."""
        button, self._restriction_button = self._restriction_button, None
        if button is None or not self._tool_restriction:
            return
        try:
            if not button.isVisible() or button.isEnabled() or not self.isEnabled():
                return
            where = button.mapToGlobal(QPoint(0, button.height()))
            QToolTip.showText(where, self._tool_restriction, button)
        except RuntimeError:
            pass  # the panel was closed in the meantime

    def _on_model_picked(self, full_id: str) -> None:
        """The user chose a model: keep it for the session, remember it as recent."""
        self._session_model = full_id
        if self._workflow_models is not None:
            self._workflow_models["preferred"] = full_id
        self._pending_model = None
        self._save_setting("ai.recent_models", self._model_picker.recent())

    def _on_default_model_chosen(self, full_id: str) -> None:
        """The user starred a model in the picker: same as Settings → AI."""
        self._save_setting("ai.default_model", full_id)

    def open_model_picker(self) -> None:
        """Open the model list (AI menu, Ctrl+Alt+M, ``/model``)."""
        self._model_picker.open_popup()

    # ─── Plus menu ──────────────────────────────────────────────────

    # ─── Drag-and-drop ─────────────────────────────────────────────

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls() or event.mimeData().hasText():
            event.acceptProposedAction()
            self._show_drop_overlay()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasUrls() or event.mimeData().hasText():
            event.acceptProposedAction()

    def dragLeaveEvent(self, event) -> None:
        self._hide_drop_overlay()

    def dropEvent(self, event) -> None:
        self._hide_drop_overlay()
        mime = event.mimeData()
        if mime.hasUrls():
            for url in mime.urls():
                path = url.toLocalFile()
                if path:
                    self._attachments.add_from_path(path)
            event.acceptProposedAction()
        elif mime.hasText():
            self._input.setPlainText(mime.text())
            event.acceptProposedAction()

    def _show_drop_overlay(self) -> None:
        if not self._drop_overlay:
            self._drop_overlay = QLabel("Drop files here", self)
            self._drop_overlay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._drop_overlay.setStyleSheet(
            f"background: rgba(0, 120, 212, 0.15); border: 2px dashed {tc.get('accent_primary')}; "
            f"border-radius: {tc.RADIUS_MD}px; color: {tc.get('accent_primary')}; font-size: {tc.FONT_XL}px; font-weight: bold;"
        )
        self._drop_overlay.setGeometry(self.rect())
        self._drop_overlay.show()
        self._drop_overlay.raise_()

    def _hide_drop_overlay(self) -> None:
        if self._drop_overlay:
            self._drop_overlay.hide()

    def _show_plus_menu(self) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(f"""
            QMenu {{
                background-color: {tc.get("bg_surface_overlay")}; border: 1px solid {tc.get("border_input")};
                border-radius: 10px; padding: 6px 4px;
            }}
            QMenu::item {{
                padding: 8px 16px 8px 12px; color: {tc.get("text_heading")};
                border-radius: {tc.RADIUS_MD}px; margin: 2px 4px;
            }}
            QMenu::item:selected {{ background-color: {tc.get("bg_hover")}; }}
            QMenu::separator {{ height: 1px; background-color: {tc.get("bg_hover")}; margin: 4px 12px; }}
        """)

        attach_icon = chat_icons.make_menu_icon("paperclip")
        folder_icon = chat_icons.make_menu_icon("folder")
        terminal_icon = chat_icons.make_menu_icon("terminal")
        settings_icon = chat_icons.make_menu_icon("gear")

        add_files = QAction(attach_icon, "  Add files or photos", menu)
        add_files.triggered.connect(self._attach_file)
        menu.addAction(add_files)

        open_folder = QAction(folder_icon, "  Open project folder", menu)
        open_folder.triggered.connect(self._open_project_from_menu)
        menu.addAction(open_folder)

        menu.addSeparator()

        open_terminal = QAction(terminal_icon, "  Run in terminal", menu)
        open_terminal.triggered.connect(self._open_terminal_from_menu)
        menu.addAction(open_terminal)

        mcp_icon = chat_icons.make_menu_icon("plug")
        open_mcp = QAction(mcp_icon, "  MCP Servers", menu)
        open_mcp.triggered.connect(self._open_mcp_from_menu)
        menu.addAction(open_mcp)

        menu.addSeparator()

        open_settings = QAction(settings_icon, "  Settings", menu)
        open_settings.triggered.connect(self._open_settings_from_menu)
        menu.addAction(open_settings)

        btn_pos = self._plus_btn.mapToGlobal(self._plus_btn.rect().topLeft())
        menu_height = menu.sizeHint().height()
        menu.exec(btn_pos - QPoint(0, menu_height + 4))

    # ─── Attachments ────────────────────────────────────────────────

    def _attach_file(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Add files or photos",
            "",
            "All Files (*);;Images (*.png *.jpg *.jpeg *.gif *.webp);;Code Files (*.py *.js *.ts *.html *.css)",
        )
        for f in files:
            self._attachments.add_from_path(f)

    # ─── Stop generation ────────────────────────────────────────────

    def _select_chat(self):
        if self._plan_mode:
            self._toggle_plan_mode()
        self.set_agent_mode(False)

    def _toggle_plan_mode(self) -> None:
        """Toggle plan mode — AI plans before coding."""
        self._plan_mode = not self._plan_mode
        self._plan_btn.setChecked(self._plan_mode)
        if self._plan_mode:
            self.set_agent_mode(False)
        self._chat_btn.setChecked(not self._agent_mode and not self._plan_mode)
        self._show_placeholder()

    def _show_placeholder(self) -> None:
        self._input.setPlaceholderText(
            "Ask a follow-up… (the AI reads it at its next step)"
            if self._streaming
            else "Ask AI to plan before coding…"
            if self._plan_mode
            else _PLACEHOLDER
        )

    # ─── Agent mode ─────────────────────────────────────────────────

    def agent_mode(self) -> bool:
        return self._agent_mode

    def set_agent_mode(self, enabled: bool, *, save: bool = True) -> None:
        """Turn Agent mode on or off, and remember the choice.

        The rule itself lives in the tool registry (so plan execution
        follows it too); this keeps the button, the registry and the
        saved setting in step.
        """
        enabled = bool(enabled)
        changed = enabled != self._agent_mode
        self._agent_mode = enabled
        if enabled and self._plan_mode:
            self._toggle_plan_mode()
        self._chat_btn.setChecked(not enabled and not self._plan_mode)
        if self._agent_btn.isChecked() != enabled:
            self._agent_btn.blockSignals(True)
            self._agent_btn.setChecked(enabled)
            self._agent_btn.blockSignals(False)
        self._apply_agent_mode_to_registry()
        if changed:
            window = self.window()
            if hasattr(window, "audit"):
                window.audit.log("agent_mode_changed", {"enabled": enabled})
        if changed and save:
            self._save_setting("ai.agent_mode", enabled)

    def _apply_agent_mode_to_registry(self) -> None:
        registry = self._tool_registry
        if registry is None or not hasattr(registry, "set_agent_mode"):
            return
        registry.set_agent_mode(self._agent_mode)
        registry.set_agent_edit_listener(self._on_agent_edit)

    def _load_agent_pref(self) -> None:
        """Apply the saved Agent mode setting, once Settings is reachable.

        The panel is built before it has a window, so this runs from the
        wiring calls that follow; only the first successful read counts,
        so a later refresh can't undo a choice made in this session.
        """
        if self._agent_pref_loaded:
            return
        if getattr(self.window(), "_settings", None) is None:
            return
        self._agent_pref_loaded = True
        self.set_agent_mode(bool(self._setting("ai.agent_mode")), save=False)
        self._show_loop_state(self._loop_enabled())

    def _on_agent_edit(
        self,
        rel_path: str,
        before: bytes | str | None,
        after: bytes | str | None,
        root=None,
        command: str | None = None,
    ) -> None:
        """An Agent-mode edit landed on disk: list it in the Changes tab.

        ``after`` is None when a command changed a file too large to
        keep a copy of: it is named in the run summary, but there is
        nothing to diff or roll back.
        """
        if after is None:
            if rel_path not in self._agent_run_untracked:
                self._agent_run_untracked.append(rel_path)
            return
        panel = getattr(self.window(), "_changeset_panel", None)
        if panel is not None:
            try:
                panel.record_applied(rel_path, before, after, root=root, command=command)
            except Exception:
                logger.exception("chat_panel: could not record agent edit to %s", rel_path)
        if rel_path not in self._agent_run_paths:
            self._agent_run_paths.append(rel_path)

    def _finish_agent_run(self) -> None:
        """Close a run with a summary of the files the AI edited on its own."""
        paths, self._agent_run_paths = self._agent_run_paths, []
        untracked, self._agent_run_untracked = self._agent_run_untracked, []
        if not paths and not untracked:
            return
        try:
            self._add_agent_summary(paths, untracked)
        except RuntimeError:
            # The message area was torn down (panel closing mid-run).
            logger.debug("agent summary skipped: message area is gone", exc_info=True)

    def _add_agent_summary(self, paths: list[str], untracked: list[str] | None = None) -> None:
        import html

        def listed(items: list[str]) -> str:
            shown = items[:6]
            names = ", ".join(f"<code>{html.escape(p)}</code>" for p in shown)
            if len(items) > len(shown):
                names += f" and {len(items) - len(shown)} more"
            return names

        def counted(items: list[str]) -> str:
            return "1 file" if len(items) == 1 else f"{len(items)} files"

        lines = []
        if paths:
            lines.append(f"Agent mode edited {counted(paths)}: {listed(paths)}")
        if untracked:
            lines.append(
                f"A command also changed {counted(untracked)} too large to list in Changes: "
                f"{listed(untracked)}"
            )

        notice = QWidget()
        notice.setObjectName("agentSummaryNotice")
        notice.setStyleSheet("background: transparent;")
        layout = QVBoxLayout(notice)
        layout.setContentsMargins(TEXT_LEFT, 4, 8, 4)
        layout.setSpacing(6)

        label = QLabel("<br>".join(lines))
        label.setObjectName("agentSummaryLabel")
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setWordWrap(True)
        label.setStyleSheet(
            f"color: {tc.get('text_secondary')}; font-size: {tc.FONT_BASE}px; "
            "background: transparent;"
        )
        layout.addWidget(label)

        row = QHBoxLayout()
        row.setSpacing(8)
        btn = QPushButton("View changes")
        btn.setObjectName("agentReviewBtn")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip("Open the Changes tab to see each diff and roll back what you don't want")
        btn.setStyleSheet(f"""
            QPushButton {{
                font-size: {tc.FONT_MD}px; padding: 5px 14px;
                background: transparent; color: {tc.get("text_heading")};
                border: 1px solid {tc.get("border_input")}; border-radius: {tc.RADIUS_MD}px;
            }}
            QPushButton:hover {{ border-color: {tc.get("accent_primary")}; }}
        """)
        btn.clicked.connect(lambda: self._review_agent_changes(paths[0]))
        btn.setVisible(bool(paths))
        row.addWidget(btn)
        row.addStretch()
        layout.addLayout(row)

        self._message_layout.addWidget(notice)
        self._scroll_to_bottom()

    # ─── Review loop ────────────────────────────────────────────────

    def _loop_enabled(self) -> bool:
        return bool(self._setting("review_loop.enabled"))

    def _show_loop_state(self, on: bool) -> None:
        self._loop_btn.setChecked(bool(on))

    def _open_loop_setup(self) -> None:
        """The Loop button: open the loop's setup under it."""
        from polyglot_ai.ui.panels.chat_review_loop import LoopSetup

        self._show_loop_state(self._loop_enabled())  # a click toggles; the setting decides
        setup = LoopSetup(self)
        setup.adjustSize()
        below = self._loop_btn.mapToGlobal(self._loop_btn.rect().topLeft())
        setup.move(below.x(), below.y() - setup.height() - 4)
        setup.show()
        self._loop_setup = setup

    def _review_agent_changes(self, path: str) -> None:
        window = self.window()
        show = getattr(window, "show_changes", None)
        if callable(show):
            show(path)

    def _toggle_search_mode(self) -> None:
        """Toggle web search mode."""
        self._search_mode = not self._search_mode

    def _plan_call(self, calls):
        if self._read_only_turn:
            return None
        return next((call for call in calls if call.function_name == "create_plan"), None)

    async def _handle_plan_creation(
        self, tool_call, assistant_text: str, *, allow_repair=False
    ) -> bool | None:
        """Handle create_plan tool call — parse, display, and offer execution."""
        from polyglot_ai.core.ai.plan_parser import InvalidVerification, parse_plan_from_tool_call

        instruction = _PlanResumeState.latest_instruction(self._current_conversation)
        try:
            plan = parse_plan_from_tool_call(
                tool_call.arguments,
                original_request=instruction.content if instruction else "",
                root=self._get_project_root(),
            )
        except Exception as e:
            if (
                allow_repair
                and isinstance(e, InvalidVerification)
                and not chat_queue.interrupts_plan(self)
            ):
                self._current_conversation.messages.append(
                    Message(
                        role="tool",
                        tool_call_id=tool_call.id,
                        content=tool_results.ToolFailure(
                            f"{e} Return the complete corrected create_plan draft only. "
                            "Preserve the requested work and verification. Do not execute any steps."
                        ),
                    )
                )
                self._add_system_message(
                    "Asking for a corrected verification step before showing the plan."
                )
                return True
            logger.error("Failed to parse plan: %s", e)
            self._add_system_message(f"Failed to parse plan: {e}")
            return

        self._validate_execution_binding()
        self._current_plan = plan
        owner = self._conversation_owner()
        self._plan_resume = _PlanResumeState(
            plan,
            ExecutionBinding(
                owner.conversation, owner.root, self._tool_registry, self._execution_mode()
            ),
            instruction,
        )
        # The user may have changed scope while create_plan was streaming.
        # Invalidate before publishing controls or handing the queue back.
        superseded = chat_queue.interrupts_plan(self)
        if superseded:
            self._invalidate_revised_plan(queued=True)
        logger.info("Plan created: %s (%d steps)", plan.title, len(plan.steps))

        # Show plan summary in chat
        step_list = "\n".join(
            f"  {i + 1}. **{s.title}**"
            + (f" — {', '.join(s.files_affected)}" if s.files_affected else "")
            for i, s in enumerate(plan.steps)
        )
        plan_summary = (
            f"## {plan.title}\n\n"
            f"{plan.summary}\n\n"
            f"### Steps\n{step_list}\n\n"
            f"*Switch to the **Plan** tab to review, approve, and execute.*"
        )
        if superseded:
            plan_summary = "Plan cancelled. Send the returned draft to request a revised plan."
        if self._current_assistant_msg:
            self._current_assistant_msg.set_final_content(plan_summary)
            self._current_assistant_msg.show()

        # Send plan to the Plan panel
        window = self.window()
        if hasattr(window, "_plan_panel"):
            window._plan_panel.set_plan(plan, owns_plan=self._owns_plan)
            window._plan_panel._on_execute = self._execute_plan
            window._plan_panel._on_skipped = self._plan_skipped
            window._plan_panel._pause_callback = self._interrupt_plan
            # Switch to Plan tab
            if hasattr(window, "_right_tabs"):
                idx = window._right_tabs.indexOf(window._plan_panel)
                if idx != -1:
                    window._right_tabs.setCurrentIndex(idx)

        # Add tool result to conversation so context stays consistent
        self._current_conversation.messages.append(
            Message(
                role="tool",
                content=(
                    "Plan cancelled because the instructions changed."
                    if superseded
                    else f"Plan created: {plan.title} with {len(plan.steps)} steps"
                ),
                tool_call_id=tool_call.id,
            )
        )

        self._set_agent_status("")

    def _owns_plan(self, plan):
        state = self._plan_resume
        return bool(
            state
            and state.plan is plan
            and self._current_plan is plan
            # A temporary mode switch blocks execution but preserves the draft.
            and state.binding.conversation is self._current_conversation
            and state.binding.root == self._get_project_root()
            and state.binding.registry is self._tool_registry
        )

    def _detach_plan(self):
        plan = self._current_plan
        if plan is None:
            return
        if plan is self._executing_plan:
            self._interrupt_plan(plan)
        self._plan_resume = None
        self._current_plan = None
        controls = getattr(self.window(), "_plan_panel", None)
        if controls is not None:
            controls.clear_plan(plan)

    def _plan_skipped(self, plan):
        state = self._plan_resume
        if state and state.plan is plan:
            self._plan_resume = None
            if state.binding.conversation is self._current_conversation:
                self._add_system_message("All steps skipped. No steps ran.")

    def _invalidate_revised_plan(self, *, queued=False):
        state = self._plan_resume
        if not state or state.binding.conversation is not self._current_conversation:
            return
        from polyglot_ai.core.ai.plan_models import PlanStatus

        if state.plan.status in (
            PlanStatus.COMPLETED,
            PlanStatus.CANCELLED,
            PlanStatus.SKIPPED,
        ) or (not queued and not state.revised()):
            return
        state.plan.interrupt(invalidate=True)
        self._plan_resume = None
        self._add_system_message("Instructions changed. The previous plan can no longer run.")
        window = self.window()
        if hasattr(window, "_plan_panel"):
            window._plan_panel.update_plan()

    def _execute_plan(self, plan) -> None:
        """Start executing a plan — called from Plan panel."""
        from polyglot_ai.core.async_utils import safe_task

        if self._busy_with_run("execute a plan"):
            return
        answer = None
        model = None
        waiting = plan.waiting_step
        if waiting is not None:
            state = self._plan_resume
            if not self._owns_plan(plan) or state.revised():
                return
            if not state.matches(self):
                self._add_system_message(f"Switch back to {state.binding.mode} mode to answer.")
                return
            model = self._get_selected_model()[0]
            answer, ok = QInputDialog.getMultiLineText(
                self,
                f"Answer step {waiting.index + 1}",
                "Answer the question on the step card. OK resumes this plan.",
            )
            # A modal dialog runs a nested event loop. Recheck the recipient,
            # question and owner before scheduling anything.
            if not ok or not answer.strip():
                return
            if (
                self._plan_resume is not state
                or not self._owns_plan(plan)
                or plan.waiting_step is not waiting
                or not state.matches(self)
                or state.revised()
                or self._get_selected_model()[0] != model
                or self._busy_with_run("answer a plan question")
            ):
                return
        self._stream_task = safe_task(
            self._run_plan_execution(plan, answer=answer, answer_model=model), name="plan_execution"
        )

    async def _run_plan_execution(self, plan, *, answer=None, answer_model=None) -> None:
        """Execute a plan step by step."""
        from polyglot_ai.core.ai.plan_executor import PlanExecutor
        from polyglot_ai.core.ai.plan_models import PlanStatus, PlanStepStatus

        if plan is self._current_plan and plan.all_skipped and plan.status != PlanStatus.CANCELLED:
            plan.status = PlanStatus.SKIPPED
            self._plan_skipped(plan)
            return
        # Get provider
        full_id, display_model = self._get_selected_model()
        if answer is not None and full_id != answer_model:
            self._add_system_message(
                "The selected model changed. Answer the step again to continue."
            )
            return
        if not full_id or not self._provider_manager:
            self._add_system_message("No provider available for plan execution.")
            return

        result = self._provider_manager.get_provider_for_model(full_id)
        if not result:
            self._add_system_message(self._provider_missing_hint(display_model))
            return

        provider, model_id = result

        if not model_catalog.supports_tools(model_id, getattr(provider, "name", "")):
            # A plan is carried out by the model calling tools.
            self._add_system_message(
                "This plan can't be run with the selected model. " + self._no_tools_reason(full_id)
            )
            return

        self._invalidate_revised_plan()
        state = self._plan_resume
        if not state or state.plan is not plan or plan.status == PlanStatus.CANCELLED:
            self._add_system_message("This plan is no longer current. Create a new plan.")
            return
        if plan.waiting_step is not None and not (answer and answer.strip()):
            self._add_system_message("Click Answer in the Plan tab to continue this step.")
            return
        binding = state.binding
        registry = binding.registry

        def current():
            return (
                state is self._plan_resume
                and plan is self._current_plan
                and state.matches(self)
                and not state.revised()
            )

        if self._execution_mode() != binding.mode:
            self._add_system_message(f"Switch back to {binding.mode} mode to execute this plan.")
            return
        if not current():
            self._add_system_message(
                "The project, conversation or tools changed. Create a new plan."
            )
            return

        # Build system prompt (inform the builder which tools are registered
        # right now so tool-dependent directives like sequential-thinking are
        # only emitted when the corresponding tool actually exists).
        system_prompt = None
        if self._context_builder:
            if self._tools:
                self._context_builder.set_available_tools(
                    [t.get("name", "") for t in self._tools if isinstance(t, dict)]
                )
            system_prompt = await self._project_prompt(
                plan.summary, str(self._setting("ai.system_prompt") or "")
            )

        if not current():
            self._add_system_message(
                "The project, conversation or tools changed. Create a new plan."
            )
            return

        # Create executor — on the app-wide bus, where the Plan panel's
        # plan:* subscriptions (startup/ui_wiring.py) live. A private bus
        # here would mean those subscribers never fire.
        from polyglot_ai.core.bridge import EventBus

        def interrupted():
            run = self._task_run
            if (run and run.pause_version) or chat_queue.interrupts_plan(self):
                self._interrupt_plan(plan)
            return plan.status != PlanStatus.EXECUTING

        executor = PlanExecutor(
            project_root=binding.root,
            provider=provider,
            model_id=model_id,
            tool_registry=registry,
            is_current=current,
            should_pause=interrupted,
            event_bus=self._event_bus or EventBus(),
            system_prompt=system_prompt,
        )

        # Set conversation context. Image parts ride along when the
        # executing model supports vision — without this the plan
        # executor silently dropped every attached image.
        if self._current_conversation:
            has_vision = model_catalog.capabilities(model_id, getattr(provider, "name", ""))[
                "vision"
            ]
            if not self._verify_saved_images(binding.conversation.messages):
                return
            messages = binding.conversation.get_api_messages(include_images=has_vision)
            executor.set_messages(messages, completed=state.completed)

        self._run_model = full_id
        self._executing_plan = plan
        self._set_streaming_ui(True)
        if self._task_run and state.allowance:
            self._task_run.restore_allowance(state.allowance)
        self._set_agent_status("Executing plan...")

        # Stream callback to show step progress in chat
        def on_stream(step_index, delta_text):
            step = plan.steps[step_index] if step_index < len(plan.steps) else None
            if step:
                self._set_agent_status(f"Step {step_index + 1}: {step.title}")
            # Update plan panel
            window = self.window()
            if hasattr(window, "_plan_panel"):
                window._plan_panel.update_plan()

        # Tool approval callback — use the same inline card the
        # main streaming flow uses, so the user experience is
        # consistent and the chat transcript records the decision.
        async def on_tool_approval(tool_name, args):
            return await self._request_tool_approval(tool_name, args)

        outcome = StreamOutcome.FAILED
        try:
            plan.approve_all()
            await executor.execute(
                plan,
                on_stream=on_stream,
                on_tool_approval=on_tool_approval,
                task_run=self._task_run,
                answer=answer,
            )

            # Show completion in chat
            if plan.status == PlanStatus.CANCELLED:
                outcome = StreamOutcome.CANCELLED
            elif plan.status == PlanStatus.COMPLETED:
                outcome = StreamOutcome.COMPLETED
                completed = sum(1 for s in plan.steps if s.status == PlanStepStatus.COMPLETED)
                self._add_system_message(
                    f"✓ Plan completed! {completed}/{len(plan.steps)} steps executed successfully."
                )
            elif plan.status == PlanStatus.PAUSED:
                outcome = StreamOutcome.PAUSED
                if waiting := plan.waiting_step:
                    self._add_system_message(
                        f"Step {waiting.index + 1} needs your answer. Click Answer in the Plan tab to continue."
                    )
                else:
                    self._add_system_message("Plan paused. Check the Plan tab for details.")
            elif plan.status == PlanStatus.FAILED:
                self._add_system_message("✗ Plan failed. Check the Plan tab for error details.")

        except asyncio.CancelledError:
            outcome = StreamOutcome.CANCELLED
            raise
        except Exception as e:
            logger.error("Plan execution error: %s", e)
            self._add_system_message(f"Plan execution error: {e}")
        finally:
            if plan.status == PlanStatus.PAUSED:
                state.completed = executor.execution_context()
                if self._task_run:
                    state.allowance = self._task_run.checkpoint(renew=self._task_run.limit_reached)
            else:
                state.completed = ()
            self._executing_plan = None
            self._finish_agent_run()
            self._set_streaming_ui(False, outcome)
            self._set_agent_status("")
            # Update plan panel
            window = self.window()
            if hasattr(window, "_plan_panel"):
                window._plan_panel.update_plan()

    @property
    def _read_only_turn(self):
        return self._workflow_read_only or (
            self._inspection_request is not None
            and not self._workflow_running
            and self._current_conversation is not None
            and any(m is self._inspection_request for m in self._current_conversation.messages)
        )

    def _start_stream_task(self) -> None:
        from polyglot_ai.core.async_utils import safe_task

        # Retries may end in a tool result, an app nudge or a restored
        # transcript. Permissions belong to the initiating user message.
        messages = self._current_conversation.messages if self._current_conversation else []
        request = next(
            (m for m in reversed(messages) if m.role == "user" and m.origin != "app"), None
        )
        self._inspection_request = request if request and request.origin == "user:inspect" else None
        if request and request.origin == "user:directory" and request is messages[-1]:
            self._answer_directory(request.content, replay=True)
            return
        self._drop_paused_run()
        self._invalidate_revised_plan()
        self._conversation_owner()
        self._history_generation += 1
        self._stream_task = safe_task(
            self._stream_response(),
            name="stream_response",
            on_error=self._on_stream_task_failed,
        )

    def _on_stream_task_failed(self, exc: Exception) -> None:
        # A failure before the streaming try-block (the context builder
        # choking on an unreadable file, say) used to escape a bare
        # ensure_future and leave the panel stuck: Send hidden, Stop
        # inert, input read-only, until the app was restarted.
        self._set_streaming_ui(False, StreamOutcome.FAILED)
        self._add_system_message(f"Couldn't send message: {exc}")

    def _stop_generation(self) -> None:
        """Cancel the current streaming task."""
        if self._workflow_task and not self._workflow_task.done():
            self._workflow_task.cancel()
            return
        if self._stream_task and not self._stream_task.done():
            self._interrupt_plan()
            self._stream_task.cancel()
            logger.info("Generation stopped by user")

    def _set_streaming_ui(self, streaming: bool, outcome: StreamOutcome | None = None) -> None:
        """Toggle between send and stop buttons, show streaming indicator."""
        if streaming:
            self._drop_paused_run()  # another run has begun
        if (
            streaming
            and not self._task_run
            and (self._loop_running or (self._agent_mode and not self._workflow_running))
        ):
            state = self._review_loop.state if self._review_loop else None
            self._task_run = TaskRun(self._setting, self._add_system_message, state=state)
            self._task_strip.start()
        elif not streaming and not self._loop_running:
            self._task_run = None
            self._pending_turn = None
            self._task_strip.finish()
        self._streaming = streaming
        if not self._workflow_running:
            from polyglot_ai.ui.panels.chat_review_loop import _lock_modes

            _lock_modes(self, streaming)
        self._note_turn(streaming, outcome)
        self._send_btn.setToolTip(
            "Send a follow-up (Enter)" if streaming else "Send message (Enter)"
        )
        self._stop_btn.setVisible(streaming)
        self._show_placeholder()
        # Streaming dot indicator
        if hasattr(self, "_streaming_dot"):
            self._streaming_dot.setVisible(streaming)
        self._round_note = ""
        if streaming:
            self._set_agent_status("Thinking...")
        else:
            self._set_agent_status("")
            # A loop or workflow goes on after this, and settles its own.
            if outcome is not None and not self._workflow_running:
                chat_queue.settle(self, send=outcome == StreamOutcome.COMPLETED)

    # ── Telling a user who has left the window ──

    def _app_notifier(self):
        """The app's notifier, when this panel is in the main window."""
        try:
            return getattr(self.window(), "_notifier", None)
        except RuntimeError:  # the window is being torn down
            return None

    def _notify_needs_you(self, title: str, body: str, *, good_news: bool = False) -> None:
        """Say that work is waiting for the user; nothing is said to someone in the app."""
        notifier = self._app_notifier()
        if notifier is None:
            return
        try:
            if good_news:
                from polyglot_ai.core.notifications import NotificationLevel

                notifier.needs_you(title, body, NotificationLevel.SUCCESS)
            else:
                notifier.needs_you(title, body)
        except Exception:
            logger.debug("notification failed", exc_info=True)

    def _review_approval(self, card):
        if card._decided_already:
            return
        window = self.window()
        if hasattr(window, "_action_toggle_chat"):
            window._action_toggle_chat.setChecked(True)
            window._right_tabs.setCurrentWidget(self)
        self._scroll.ensureWidgetVisible(card)

    def _notify_approval(self, tool_name: str, arguments: str, card) -> None:
        """Offer navigation independently of permission to answer outside the app."""
        from polyglot_ai.core.notifications import (
            ApprovalReview,
            SHELL_APPROVAL,
            command_settings_key,
        )
        from polyglot_ai.ui.panels.inline_approval_card import (
            allow_from_notification,
            approval_summary,
            desktop_candidate,
        )
        from polyglot_ai.core.async_utils import safe_task

        notifier = self._app_notifier()
        if notifier is None:
            return
        try:
            root = self._get_project_root()
            key = command_settings_key(root)

            def current():
                return not card._decided_already and key == command_settings_key(
                    self._get_project_root()
                )

            def allowed():
                if not notifier.may_answer_outside():
                    return ""
                own = notifier.commands_answered_outside(root) if key else ()
                return allow_from_notification(tool_name, arguments, own)

            candidate, reason = desktop_candidate(tool_name, arguments)
            command = allowed()
            title = "Approval needed"
            body = (
                SHELL_APPROVAL
                if tool_name == "shell_exec"
                else approval_summary(tool_name, arguments)
            )
            action = None
            if not self._setting("notifications.enabled"):
                card.desktop_note("Desktop notifications are off in Settings → AI → Notifications.")
                return
            if command:

                def approve():
                    if (
                        current()
                        and self._setting("notifications.enabled")
                        and allowed() == command
                    ):
                        card.force_decision(True)
                    elif not card._decided_already:
                        card.desktop_note(
                            "The project or notification settings changed. Review this request here."
                        )

                title = f"{Path(root).name} · Approval needed" if root else title
                body = f"Allow the AI to run {command}?"
                action = ("Allow once", approve)
            elif reason:
                card.desktop_note(reason)
            elif not notifier.may_answer_outside():
                card.desktop_note(
                    "Allow commands from the notification is off in Settings → AI → Notifications."
                )
            elif not key:
                card.desktop_note("Open a project to add custom desktop commands.")
            else:

                async def save():
                    if not current() or not self._setting("notifications.enabled"):
                        card.desktop_note("The project or settings changed. Nothing was added.")
                        return
                    try:
                        await notifier.add_desktop_command(root, candidate)
                    except Exception:
                        logger.exception("Could not save desktop approval command")
                        card.desktop_note(
                            "Could not save the command. Check Settings → AI → Notifications."
                        )
                    else:
                        card.desktop_note(
                            "Added for future notifications. This request still needs your approval."
                        )

                def add():
                    if current():
                        card.confirm_desktop_command(
                            root, candidate, lambda: safe_task(save(), name="add_desktop_command")
                        )
                    else:
                        card.desktop_note("The project changed. Nothing was added.")

                card.desktop_note(
                    "This exact command is missing from the project’s desktop approval list.", add
                )

            def unavailable():
                if command:
                    card.desktop_note(
                        "Desktop notification buttons are unavailable. Review this request here."
                    )

            notifier.needs_you(
                title,
                body,
                action=action,
                review=ApprovalReview(lambda: self._review_approval(card), unavailable),
            )
        except Exception:
            logger.debug("notification failed", exc_info=True)

    def _withdraw_notification(self) -> None:
        """Take down a notification whose question has been answered."""
        desktop = getattr(self.window(), "_desktop_notifier", None)
        if desktop is not None:
            try:
                desktop.close()
            except Exception:
                logger.debug("could not withdraw the notification", exc_info=True)

    def _note_turn(self, streaming: bool, outcome: StreamOutcome | None) -> None:
        """Time a whole turn, and say when a long one ends while the user is away.

        A turn is everything between the stop button appearing and
        going away: an agent run is many requests but one turn. A review
        loop or workflow reports its own end, so its turns are not said
        twice.
        """
        started = getattr(self, "_turn_started", None)
        if streaming:
            if started is None:
                self._turn_started = time.monotonic()
            return
        self._turn_started = None
        if started is None or self._workflow_running:
            return
        notifier = self._app_notifier()
        if notifier is None:
            return
        try:
            if outcome == StreamOutcome.COMPLETED:
                notifier.turn_finished(time.monotonic() - started)
            elif outcome == StreamOutcome.PAUSED:
                notifier.needs_you("AI needs your attention", "Open the chat to continue.")
            elif outcome == StreamOutcome.FAILED:
                from polyglot_ai.core.notifications import NotificationLevel

                notifier.needs_you(
                    "AI error",
                    "The AI request failed. See the chat for details.",
                    NotificationLevel.ERROR,
                )
        except Exception:
            logger.debug("notification failed", exc_info=True)

    def _set_agent_status(
        self, status: str, detail: str = "", *, waiting_on_user: bool = False
    ) -> None:
        """Say what the run is doing: 'Reading file...', 'Running command...'.

        Shown in two places. The line at the end of the transcript is
        where the eye is during a run; it moves and counts the seconds,
        so a long silence still reads as work in progress. The label
        under the input stays in view when the user has scrolled up.
        An empty status ends both.
        """
        if (status, detail, waiting_on_user) == self._agent_status and status:
            # Reported again on every streamed chunk: nothing to redraw.
            return
        if self._task_run:
            self._task_run.waiting(waiting_on_user)
            if status:
                self._task_run.record(status)
        self._agent_status = (status, detail, waiting_on_user)
        if hasattr(self, "_working"):
            self._working.show_phase(status, detail, waiting_on_user=waiting_on_user)
        if not hasattr(self, "_agent_status_label"):
            return
        if status:
            text = f"{status} ({detail})" if detail else status
            self._agent_status_label.set_full_text(f"⏳ {text}")
            self._agent_status_label.setVisible(True)
        else:
            self._agent_status_label.setVisible(False)

    def _inject_ai_prompt(self, prompt: str) -> None:
        """Send a prompt to the AI as if the user typed it."""
        self._input.setPlainText(prompt)
        self._on_send()

    def _run_code_review(self, branch: str = "") -> None:
        """Run a code review — switches to Review tab and triggers the review engine."""
        project_root = self._get_project_root()
        if not project_root:
            self._add_system_message("Open a project first to use /review.")
            return

        # Switch to the Review tab and trigger its Run Review
        window = self.window()
        if hasattr(window, "_right_tabs") and hasattr(window, "_review_panel"):
            # Set the review mode based on branch arg
            if branch:
                window._review_panel._mode_combo.setCurrentIndex(2)  # Branch vs Main
            # Switch to review tab
            idx = window._right_tabs.indexOf(window._review_panel)
            if idx != -1:
                window._right_tabs.setCurrentIndex(idx)
            # Trigger the review
            window._review_panel._on_run_review()
            self._add_system_message(
                "Review started — switch to the **Review** tab to see results."
            )
            return

        # Fallback: run in chat if Review panel isn't available.
        # Offload to async task so subprocess.run doesn't block the
        # Qt event loop (git diff can take seconds on large repos).
        from polyglot_ai.core.async_utils import safe_task

        safe_task(self._run_code_review_fallback(project_root, branch), name="code_review_fallback")

    async def _run_code_review_fallback(self, project_root: str, branch: str) -> None:
        """Run git diff in a thread and feed it to the AI as a review prompt."""
        import subprocess

        from polyglot_ai.core.async_utils import run_blocking

        def _get_diff() -> str:
            if branch:
                r = subprocess.run(
                    ["git", "diff", branch],
                    capture_output=True,
                    text=True,
                    cwd=project_root,
                    timeout=15,
                )
            else:
                r = subprocess.run(
                    ["git", "diff", "HEAD"],
                    capture_output=True,
                    text=True,
                    cwd=project_root,
                    timeout=15,
                )
                if not r.stdout.strip():
                    r = subprocess.run(
                        ["git", "diff"],
                        capture_output=True,
                        text=True,
                        cwd=project_root,
                        timeout=15,
                    )
            return r.stdout.strip()

        try:
            diff = await run_blocking(_get_diff)
            if not diff:
                self._add_system_message("No changes found to review.")
                return

            if len(diff) > 15000:
                diff = diff[:15000] + "\n\n... (truncated — diff too large)"

            review_prompt = (
                f"Please review the following code changes and provide feedback on:\n"
                f"- Potential bugs or issues\n"
                f"- Code quality improvements\n"
                f"- Security concerns\n"
                f"- Suggestions\n\n"
                f"```diff\n{diff}\n```"
            )
            self._input.setPlainText(review_prompt)
            self._on_send()

        except FileNotFoundError:
            self._add_system_message("Git is not installed or this is not a git repository.")
        except subprocess.TimeoutExpired:
            self._add_system_message("Git diff timed out.")

    # ─── Send / Stream ──────────────────────────────────────────────

    def _start_loop_from_input(self, task, original, overrides=None, *, verify=False):
        """Consume the same attachments for Loop, /loop and /audit only after acceptance."""
        from polyglot_ai.ui.panels.chat_review_loop import start_loop

        extra, images, accepted = self._compose_attachments("", self._get_project_root())
        self._input.clear()
        self._welcome.hide()
        if len(accepted) == len(self._attachments.pending) and start_loop(
            self,
            task,
            overrides=overrides,
            verification_only=verify,
            attachments=(extra, images),
            again=lambda: self._send_unchanged(
                original,
                lambda: self._start_loop_from_input(task, original, overrides, verify=verify),
            ),
        ):
            self._attachments.clear()
        else:
            self._input.setPlainText(original)

    def _send_unchanged(self, text: str, send) -> None:
        """Send what was held back while a sign-in was checked, if it is still what you wrote."""
        if self._input.toPlainText().strip() == text.strip():
            send()
        else:
            self._add_system_message(
                "Your sign-in is connected. Your message changed meanwhile, so it was not sent. "
                "Send it when ready."
            )

    def _conversation_owner(self):
        conv = self._current_conversation
        if conv is None:
            self._owner = None
        elif self._owner is None or self._owner.conversation is not conv:
            self._owner = _ConversationOwner(conv, self._get_project_root())
        return self._owner

    def _owns_conversation(self):
        owner = self._conversation_owner()
        return owner is None or owner.matches(self)

    def _answer_directory(self, text, *, replay=False):
        """The selected project is the default working directory for shell tools."""
        from polyglot_ai.core.async_utils import safe_task

        root = self._get_project_root()
        answer = (
            f"The current project working directory is `{root}`."
            if root
            else "No project folder is open."
        )
        if not replay:
            self._input.clear()
        self._welcome.hide()
        self._drop_paused_run()
        self._pending_turn = None
        if self._current_conversation is None:
            model, display = self._get_selected_model()
            self._current_conversation = Conversation(model=model or display or "")
            self._persisted_message_count = 0
        self._conversation_owner()
        self._history_generation += 1
        if not replay:
            self._current_conversation.messages.append(
                Message(role="user", content=text, origin="user:directory")
            )
            self._add_message_widget("user", text)
        self._current_conversation.messages.append(
            Message(role="assistant", content=answer, origin="app")
        )
        self._add_message_widget("assistant", answer)
        self._invalidate_revised_plan()
        if self._db:
            self._stream_task = safe_task(
                self._persist_conversation(), name="save_directory_answer"
            )

    def _on_send(self) -> None:
        text = self._input.toPlainText().strip()
        if not text and not self._attachments.has_pending():
            return
        if self._shipping:
            self._add_system_message("Wait for the Git operation to finish before sending.")
            return
        if self._streaming or self._workflow_running:
            if not self._owns_conversation():
                self._add_system_message(
                    "The project changed. Wait for this run to finish before sending."
                )
                return
            if self._review_loop and self._review_loop.state.phase == "done":
                self._add_system_message(
                    "This review has ended. Send your follow-up when the report appears."
                )
                return
            chat_queue.queue_message(self, text)
            if chat_queue.interrupts_plan(self):
                if self._executing_plan:
                    self._interrupt_plan()
                else:
                    # Also cover a draft already displayed while the save finishes.
                    self._invalidate_revised_plan(queued=True)
            return

        if self._stream_task and not self._stream_task.done():
            self._add_system_message(
                "A request is starting. Your draft is still in the message box."
            )
            return
        if not self._owns_conversation():
            self._new_conversation()
            if not self._owns_conversation():
                return  # A scheduled request still owns the chat. Keep the draft.
            self._add_system_message(
                "Project changed. Starting a separate conversation for this project."
            )
        if self._loop_awaits_answer() and not text.startswith("/"):
            from polyglot_ai.ui.panels.chat_review_loop import resume_loop

            extra, images, attached = self._compose_attachments("", self._get_project_root())
            if len(attached) != len(self._attachments.pending):
                return
            # An image alone is an answer too.
            answer = text or ("See the attached file." if attached else "")
            if resume_loop(
                self,
                self._saved_loop,
                answer=answer,
                attachments=(extra, images),
                again=lambda: self._send_unchanged(text, self._on_send),
            ):
                self._input.clear()
                self._attachments.clear()
            return

        # Handle slash commands
        if text.startswith("/"):
            self._input.clear()
            if handle_slash_command(self, text):
                return

        from polyglot_ai.core.review.task_routing import Route, route

        intent = route(text, attached=self._attachments.has_pending())
        loop = self._loop_enabled()
        if intent == Route.DIRECTORY and (loop or not self._plan_mode):
            self._answer_directory(text)
            return

        if not self._provider_manager or not self._provider_manager.has_providers:
            self._add_system_message("Please sign in with ChatGPT or add an API key in Settings.")
            return

        if loop and intent != Route.INSPECT:
            self._start_loop_from_input(text, text, verify=intent == Route.VERIFY)
            return

        full_id, display_model = self._get_selected_model()
        if not full_id:
            self._add_system_message(
                self._model_notice or "Please select a model from the dropdown."
            )
            return

        result = self._provider_manager.get_provider_for_model(full_id)
        if not result:
            self._add_system_message(self._provider_missing_hint(display_model))
            return

        if self._current_conversation and not self._verify_saved_images(
            self._current_conversation.messages
        ):
            return
        project_root = self._get_project_root()
        content = self._with_mentions(text, project_root)
        content, message_attachments, attachment_info = self._compose_attachments(
            content, project_root
        )
        if any(
            att["mime_type"].startswith("image/") and att not in attachment_info
            for att in self._attachments.pending
        ):
            return
        self._input.clear()
        self._welcome.hide()

        if self._current_conversation is None:
            self._current_conversation = Conversation(model=full_id or display_model)
            self._persisted_message_count = 0

        self._attachments.clear()

        user_msg = Message(
            role="user",
            content=content,
            origin="user:inspect" if loop and intent == Route.INSPECT else "user",
            attachments=message_attachments if message_attachments else None,
        )
        self._current_conversation.messages.append(user_msg)

        # Show user message (with attachment chips)
        display_text = text
        if attachment_info:
            chips = "Attached: " + ", ".join(a["filename"] for a in attachment_info)
            display_text = f"{chips}\n\n{text}" if text else chips
        self._add_message_widget("user", display_text)

        self._say_images_not_sent(message_attachments)
        self._start_stream_task()

    def _with_mentions(self, text: str, project_root) -> str:
        """``text`` with the project files it names as @file pasted in."""
        import re as _re

        mentioned_files: list[str] = []
        if project_root:
            for match in _re.finditer(r"@([\w./\-]+)", text):
                fpath = Path(project_root) / match.group(1)
                if fpath.is_file():
                    mentioned_files.append(match.group(1))

        content = text
        if mentioned_files:
            from polyglot_ai.core.context_files import read_mentioned

            for mf in dict.fromkeys(mentioned_files):
                fc, note = read_mentioned(Path(project_root), mf)
                if fc is None:
                    # Don't silently send the prompt without the file —
                    # the model would answer as if it had seen it.
                    content += f"\n\n--- {mf} --- (not attached: {note})"
                    self._add_system_message(f"@{mf} was not attached: {note}.")
                    continue
                content += f"\n\n--- {mf} ---\n```\n{fc}\n```"
                if note:
                    self._add_system_message(f"@{mf}: {note}.")
        return content

    def _say_images_not_sent(self, message_attachments) -> None:
        full_id, display_model = self._get_selected_model()
        if message_attachments and not model_catalog.capabilities(full_id)["vision"]:
            # Images are left out of the request for a model that can't
            # read them. Say so, rather than let the reply ignore them.
            provider = model_catalog.provider_of(full_id)
            if "vision" in model_catalog.provider_limits(provider):
                which = model_catalog.subscription_label(provider)
                other = model_catalog.paid_alternative(provider)
                why = f"your {which} can't take images here"
                fix = f"Pick {other} to send images."
            else:
                why = f"{display_model} can't read images"
                fix = "Pick a model marked Vision to send them."
            count = len(message_attachments)
            what = "The image wasn't sent" if count == 1 else f"The {count} images weren't sent"
            self._add_system_message(f"{what}: {why}. {fix}")

    async def _stream_response(self) -> StreamOutcome:
        if self._shipping:
            return StreamOutcome.FAILED
        # Include setup failures and cancellation before the first token.
        outcome = StreamOutcome.FAILED
        try:
            outcome = await self._stream_turn()
            return outcome
        except chat_queue.CorrectionUnavailable as error:
            if self._review_loop:
                raise
            self._add_system_message(str(error))
            return StreamOutcome.FAILED
        except asyncio.CancelledError:
            outcome = StreamOutcome.CANCELLED
            raise
        finally:
            if self._streaming:
                self._set_streaming_ui(False, outcome)

    async def _checkout_ready(self):
        """Gate automatic retrieval and model delivery just like explicit tool calls."""
        return self._review_loop is None or await self._review_loop.checkout_ready()

    def _execution_mode(self):
        return "Agent" if self._agent_mode else "Plan" if self._plan_mode else "Chat"

    def _expect_turn(self, pending: PendingTurn):
        """Bind Continue to this precise transcript, including any delivered correction."""
        messages = self._current_conversation.messages if self._current_conversation else []
        builder = self._review_loop and not self._read_only_turn
        self._pending_turn = ResumePoint.capture(
            pending,
            messages,
            ExecutionBinding(
                self._current_conversation,
                self._get_project_root(),
                self._tool_registry,
                self._execution_mode(),
            ),
            self._pending_turn,
            resuming_check=bool(builder and self._review_loop.state.completion_pending),
            tool_work=bool(builder and self._review_loop.state.completion_due),
        )
        if builder:
            self._review_loop.state.completion_due = bool(
                self._pending_turn and self._pending_turn.tool_work
            )
            self._review_loop.state.completion_pending = bool(
                self._pending_turn and self._pending_turn.checking
            )

    def _validate_execution_binding(self):
        if self._pending_turn and not self._pending_turn.binding.matches(
            self._current_conversation,
            self._get_project_root(),
            self._tool_registry,
            self._execution_mode(),
        ):
            self._add_system_message(
                "The project, conversation, tools or mode changed. Send a new request to continue."
            )
            raise asyncio.CancelledError

    async def _reply_stream(self, provider, model_id, system_prompt, request, tools, has_vision):
        """Refresh the actual reply request after backoff, never a task-notes request."""

        def refresh():
            nonlocal request
            if not chat_queue.deliver(self):
                return None
            self._expect_turn(PendingTurn.INSTRUCTION)
            messages = self._current_conversation.budget_messages(include_images=has_vision)
            request, retry_tools = self._prepare_request(
                messages, system_prompt, provider, model_id
            )
            return dict(messages=request.messages, tools=retry_tools)

        async for chunk in self._provider_stream(
            provider,
            refresh=refresh,
            metrics=lambda: request_metrics(request, {}),
            messages=request.messages,
            model=model_id,
            tools=tools,
            system_prompt=system_prompt,
            **self._generation_params(),
        ):
            yield chunk, request
        self._validate_execution_binding()

    def _provider_stream(self, provider, *, refresh=None, phase=None, metrics=None, **params):
        self._validate_execution_binding()
        if not self._task_run:
            return provider.stream_chat(**params)
        conversation, root = self._current_conversation, self._get_project_root()

        async def guard():
            if (
                self._current_conversation is not conversation
                or self._get_project_root() != root
                or not await self._checkout_ready()
            ):
                raise asyncio.CancelledError

            self._validate_execution_binding()

        return self._task_run.stream(
            provider, guard, refresh=refresh, phase=phase, metrics=metrics, **params
        )

    async def _stream_turn(self) -> StreamOutcome:
        if not self._provider_manager or not self._current_conversation:
            return StreamOutcome.FAILED

        if not self._owns_conversation():
            self._add_system_message(
                "This conversation belongs to another project. Start a new chat or reopen that project."
            )
            return StreamOutcome.CANCELLED
        self._history_generation += 1
        full_id, display_model = self._get_selected_model()
        if not full_id:
            return StreamOutcome.FAILED

        result = self._provider_manager.get_provider_for_model(full_id)
        if not result or (
            self._workflow_running and ":" in full_id and f"{result[0].name}:{result[1]}" != full_id
        ):
            self._add_system_message("Provider not available.")
            return StreamOutcome.FAILED

        provider, model_id = result
        self._run_model = full_id

        self._set_streaming_ui(True)
        self._expect_turn(PendingTurn.REQUEST)
        self._remember_conversation_model(full_id)

        system_prompt = None
        # Settings → AI → System Prompt: appended to the project-aware
        # prompt, or to the general-assistant default when no project
        # is open. Was saved by the dialog but never read until now.
        custom_prompt = str(self._setting("ai.system_prompt") or "").strip()
        if self._context_builder and self._context_builder._project_root:
            user_text = next(
                (
                    m.content
                    for m in reversed(self._current_conversation.messages)
                    if m.role == "user" and isinstance(m.content, str)
                ),
                "",
            )
            if not await self._checkout_ready():
                return StreamOutcome.PAUSED
            system_prompt = await self._project_prompt(user_text, custom_prompt)
            if not await self._checkout_ready():
                return StreamOutcome.PAUSED
        if not system_prompt:
            system_prompt = (
                "You are Polyglot AI, a helpful general-purpose assistant. "
                "You can answer questions on any topic, have conversations, "
                "and help with coding tasks. When you need current information, "
                "use the web_search tool. For general knowledge questions, "
                "answer directly without using tools."
            )
            if custom_prompt:
                system_prompt += "\n\n" + custom_prompt

        # What this model, through this provider, can do. Plan mode,
        # Agent mode and web search all work by calling tools, so none
        # of them is switched on for a model that can't.
        can_use_tools = model_catalog.supports_tools(model_id, getattr(provider, "name", ""))

        # Plan mode: instruct AI to use create_plan tool
        if not can_use_tools:
            system_prompt = (system_prompt or "") + _NO_TOOLS_INSTRUCTION
        elif self._read_only_turn:
            system_prompt += "\nRead-only review. Inspect project files and Git history only. Do not make changes."
        elif self._plan_mode:
            plan_instruction = (
                "\n\n[PLAN MODE ACTIVE] You MUST call the `create_plan` tool before "
                "writing any code. Analyze the user's request and create a structured "
                "implementation plan with clear, actionable steps. Each step should:\n"
                "- Have a short, clear title\n"
                "- Describe what will be done\n"
                "- List the files that will be created or modified\n"
                "Do NOT write code or use file_write/shell_exec yet. ONLY call create_plan."
            )
            system_prompt = (system_prompt or "") + plan_instruction
        elif self._agent_mode:
            from polyglot_ai.core.review.loop import PERMISSION_INSTRUCTION

            system_prompt = (system_prompt or "") + _AGENT_MODE_INSTRUCTION
            if not self._loop_running:
                system_prompt += PERMISSION_INSTRUCTION
        if self._loop_running and self._review_loop is not None:
            # Without this the builder didn't know a review follows: it
            # asked the user how to start one, and whether to commit first.
            from polyglot_ai.ui.panels.chat_review_loop import builder_instruction

            system_prompt = (system_prompt or "") + builder_instruction(self)

        # Web search mode: instruct AI to use web_search tool
        if can_use_tools and not self._read_only_turn and getattr(self, "_search_mode", False):
            search_instruction = (
                "\n\n[WEB SEARCH ENABLED] You have access to the web_search tool. "
                "When the user asks about recent events, current information, documentation, "
                "or anything that benefits from up-to-date data, use the web_search tool to "
                "find relevant information. Include source links in your response."
            )
            system_prompt = (system_prompt or "") + search_instruction

        prefix = getattr(self._review_loop, "prefix", None)
        if prefix:
            system_prompt = prefix.system(system_prompt)

        # Check if model supports vision for image attachments
        has_vision = model_catalog.capabilities(model_id, getattr(provider, "name", ""))["vision"]
        messages = self._current_conversation.budget_messages(include_images=has_vision)

        model_label = f"{display_model} ({provider.display_name})"

        # Until the first token, the working line at the end of the
        # transcript ("Thinking…", set by ``_set_streaming_ui``) is the
        # only sign of life; the reply is added once it has content.
        self._scroll_to_bottom()
        first_token_received = False

        self._current_assistant_msg = self._make_message("assistant", "", model_label)
        self._bind_snippet_actions(self._current_assistant_msg)
        self._current_assistant_msg.on_regenerate = lambda: self._regenerate_last()

        full_content = ""
        # Accumulated chain-of-thought from thinking-mode providers
        # (DeepSeek's reasoner / V4-pro). Captured separately from
        # ``full_content`` — it isn't shown to the user, but the
        # provider's API requires it echoed back on the next turn,
        # so it has to ride along on the persisted assistant Message.
        full_reasoning = ""
        tool_acc = ToolCallAccumulator()
        usage_info = None
        # True once the assistant turn (with any tool_calls) has been
        # appended to conversation.messages. Used by the cancel handler
        # so it doesn't append a *second*, text-only assistant message
        # on top of the one already committed before tool execution.
        assistant_committed = False

        try:
            request, tools = self._prepare_request(messages, system_prompt, provider, model_id)
            if not await self._checkout_ready():
                return StreamOutcome.PAUSED
            async for chunk, request in self._reply_stream(
                provider, model_id, system_prompt, request, tools, has_vision
            ):
                # Add the reply to the transcript on its first content
                if not first_token_received and (chunk.delta_content or chunk.tool_calls):
                    first_token_received = True
                    self._message_layout.addWidget(self._current_assistant_msg)

                self._show_stream_progress(chunk)
                if getattr(chunk, "restart_reply", False):
                    full_content = full_reasoning = ""
                    tool_acc = ToolCallAccumulator()
                    usage_info = {}
                    if self._current_assistant_msg:
                        self._current_assistant_msg.restart_reply()
                    continue
                if chunk.delta_content:
                    full_content += chunk.delta_content
                    self._current_assistant_msg.append_content(chunk.delta_content)
                    self._scroll_to_bottom()

                if chunk.delta_reasoning:
                    full_reasoning += chunk.delta_reasoning
                    # Surface extended-thinking / reasoning in the message's
                    # collapsible panel (no-op for providers/models without it).
                    if self._current_assistant_msg:
                        self._current_assistant_msg.append_reasoning(chunk.delta_reasoning)

                tool_acc.take(chunk)

                if chunk.usage:
                    usage_info = chunk.usage

            # Flush any buffered rendering from the throttled append_content
            if self._current_assistant_msg:
                self._current_assistant_msg._flush_render()

            tool_calls_list = None
            if not tool_acc.empty:
                logger.info("Tool calls accumulated: %s", tool_acc.summary())
                # Only from a reply that ended by asking for them. One
                # that failed, was cut short or just stopped gives none.
                tool_calls_list = tool_acc.finished_calls() or None
                if tool_acc.unfinished:
                    self._say_tools_were_not_run(tool_acc.unfinished)
                elif tool_calls_list is None:
                    logger.warning("All tool calls filtered out (empty names)")
            elif full_content and tool_acc.stopped_early:
                self._say_reply_was_not_whole(tool_acc.stopped_early)

            waiting = self._waiting_for_decision(full_content)
            if waiting:
                tool_calls_list = None
            if tool_calls_list:
                self._validate_execution_binding()
            assistant_msg = Message(
                role="assistant",
                content=full_content if full_content else None,
                tool_calls=tool_calls_list,
                model=model_id,
                loop_metrics=request_metrics(request, usage_info) if self._review_loop else None,
                tokens_in=usage_info.get("prompt_tokens") if usage_info else None,
                tokens_out=usage_info.get("completion_tokens") if usage_info else None,
                reasoning_content=full_reasoning if full_reasoning else None,
            )
            self._current_conversation.messages.append(assistant_msg)
            assistant_committed = True

            # A tool-only turn has no text: without this the transcript
            # showed an empty assistant bubble (with copy/regenerate
            # icons) above the approval card.
            if self._current_assistant_msg:
                self._current_assistant_msg.source_message = self._current_conversation.messages[-1]
                usage = usage_info or {}
                self._current_assistant_msg.set_usage(
                    usage.get("prompt_tokens"),
                    usage.get("completion_tokens"),
                    interim=bool(tool_calls_list),
                    complete=tool_acc.whole and tool_acc.empty,
                )
            if tool_calls_list and not full_content and self._current_assistant_msg:
                self._current_assistant_msg.hide()

            outcome = (
                StreamOutcome.COMPLETED
                if tool_acc.whole and full_content.strip()
                else StreamOutcome.FAILED
            )
            if tool_calls_list:
                logger.info(
                    "Executing %d tool call(s): %s",
                    len(tool_calls_list),
                    [(tc.function_name, tc.id) for tc in tool_calls_list],
                )
                progress = self._new_run_progress()
                outcome = await self._run_agent_loop(
                    tool_calls_list, provider, model_id, display_model, system_prompt, progress
                )
                if outcome == StreamOutcome.COMPLETED:
                    outcome = await self._finish_work(
                        provider, model_id, display_model, system_prompt, progress
                    )

            elif (
                outcome == StreamOutcome.COMPLETED
                and self._pending_turn
                and self._pending_turn.tool_work
            ):
                # Resuming a builder after tool results can yield a text-only reply.
                progress = self._new_run_progress()
                progress.resumed = True
                outcome = await self._finish_work(
                    provider, model_id, display_model, system_prompt, progress
                )

            # Only a reply its provider called complete is offered as
            # changes to apply or commands to run. One that failed, was
            # cut short or just stopped coming is half a job.
            if (
                full_content
                and not waiting
                and not self._read_only_turn
                and outcome == StreamOutcome.COMPLETED
                and not tool_acc.incomplete
                and not (
                    tool_calls_list
                    and any(tc.function_name == "create_plan" for tc in tool_calls_list)
                )
            ):
                await self._auto_apply(full_content)

            if usage_info:
                total = usage_info.get("total_tokens", "?")
                self._token_label.setText(f"Tokens: {total}")

            # Persistence happens in ``finally`` so it runs on the normal,
            # cancelled, and errored paths alike (it's idempotent — only
            # messages past ``_persisted_message_count`` are written).
            return outcome

        except asyncio.CancelledError:
            self._close_interrupted_calls()
            # User stopped generation. If we were cancelled mid-first-stream
            # (before the assistant turn was committed at ``assistant_committed``),
            # capture whatever text streamed so it isn't silently lost. If the
            # turn was already committed (e.g. cancelled during tool execution),
            # the ``finally`` persist below saves it — do NOT append a second
            # assistant message, which would duplicate the turn and orphan the
            # tool results.
            if self._current_assistant_msg:
                self._current_assistant_msg.append_content("\n\n*[Generation stopped]*")
            if (
                full_content
                and not assistant_committed
                and self._pending_turn
                and self._current_conversation is self._pending_turn.binding.conversation
            ):
                self._current_conversation.messages.append(
                    Message(
                        role="assistant",
                        content=full_content + "\n\n[Generation stopped]",
                        model=model_id,
                    )
                )
            self._add_system_message("Generation stopped.")
            return StreamOutcome.CANCELLED

        except chat_queue.CorrectionUnavailable:
            raise
        except TaskLimit as error:
            self._pause_agent(str(error), provider, model_id, display_model, system_prompt)
            return StreamOutcome.PAUSED
        except Exception as e:
            logger.exception("Error during streaming")
            error_msg = str(e)[:200]
            self._add_error_message(
                f"Error: {error_msg}", provider, model_id, display_model, system_prompt
            )
            return StreamOutcome.FAILED

        finally:
            # Persist unconditionally: a Stop pressed during tool execution or
            # a mid-followup cancel must not drop the turn's messages (and the
            # record of already-executed, side-effecting tool calls) from the
            # database. Idempotent, so double-persist with the followup path is
            # harmless. Guard so a persistence failure can't mask the original.
            if self._current_conversation is not None:
                try:
                    await self._persist_conversation()
                except Exception:
                    logger.exception("chat_panel: persist on stream end failed")
            self._finish_agent_run()
            self._current_assistant_msg = None
            self._stream_task = None

    # ─── Regenerate ─────────────────────────────────────────────────

    def _verify_saved_images(self, messages):
        from polyglot_ai.ui.panels.chat_attachments import snapshot_image

        for message in messages:
            if not message.saved_images:
                continue
            images = [
                snapshot_image(record) if record.get("sha256") and record.get("path") else None
                for record in message.saved_images
            ]
            if None in images:
                message.attachments = None
                self._add_system_message(
                    "A saved screenshot is missing or changed. Restore the original or "
                    "start a new chat and attach it again."
                )
                return False
            message.attachments = images
        return True

    def _regenerate_last(self) -> None:
        """Remove last assistant message and re-stream."""
        if not self._current_conversation or self._streaming:
            return
        if self._busy_with_run("regenerate a reply") or not self._owns_conversation():
            return

        messages = self._current_conversation.messages
        if not messages or messages[-1].role != "assistant" or messages[-1].tool_calls:
            return
        self._revise_transcript(messages[:-1])

    def _revise_transcript(self, messages):
        """Keep saved history intact. Write the revised prefix and reply together in a new chat."""
        if not self._verify_saved_images(messages):
            return
        previous = self._current_conversation
        self._current_conversation = Conversation(model=previous.model, messages=messages)
        self._conversation_owner()
        self._persisted_message_count = 0
        self._clear_messages()
        self._welcome.hide()
        calls = {}
        for message in messages:
            self._display_stored(message, calls)
        if previous.id:
            self._add_system_message(
                "This revision starts a new chat. The original remains in history."
            )
        self._start_stream_task()

    # ─── Edit & Resend ──────────────────────────────────────────────

    def _edit_and_resend(self, widget: ChatMessage, content: str) -> None:
        """Edit the selected occurrence, including when two prompts have identical text."""
        if not self._current_conversation or self._streaming:
            return
        if self._busy_with_run("edit a message") or not self._owns_conversation():
            return
        owner = self._conversation_owner()
        messages = owner.conversation.messages
        selected = getattr(widget, "edit_source", None)
        matches = [
            i
            for i, m in enumerate(messages)
            if m.role == "user"
            and m.origin != "app"
            and (m is selected if selected is not None else m.content == content)
        ]
        if len(matches) != 1:
            return
        index = matches[0]
        msg = messages[index]
        new_text, ok = QInputDialog.getMultiLineText(
            self, "Edit Message", "Edit your message:", msg.content or ""
        )
        if (
            not ok
            or not new_text.strip()
            or not owner.matches(self)
            or self._busy_with_run("edit a message")
        ):
            return
        from polyglot_ai.core.review.task_routing import Route, route

        intent = route(new_text, attached=bool(msg.attachments or msg.saved_images))
        origin = "user"
        if intent == Route.DIRECTORY and not self._plan_mode:
            origin = "user:directory"
        elif msg.origin in ("user:inspect", "user:directory") or (
            self._loop_enabled() and intent == Route.INSPECT
        ):
            # Editing an inspection cannot silently upgrade it to a writable Agent turn.
            origin = "user:inspect"
        self._revise_transcript(
            messages[:index]
            + [
                Message(
                    role="user",
                    content=new_text.strip(),
                    origin=origin,
                    attachments=msg.attachments,
                    saved_images=msg.saved_images,
                )
            ]
        )

    # ─── Error recovery ─────────────────────────────────────────────

    def _add_error_message(
        self, error_text: str, provider=None, model_id=None, display_model=None, system_prompt=None
    ) -> None:
        """Show error with retry button."""
        error_widget = QWidget()
        error_widget.setStyleSheet("background: transparent;")
        error_layout = QVBoxLayout(error_widget)
        error_layout.setContentsMargins(TEXT_LEFT, 4, 8, 4)
        error_layout.setSpacing(6)

        error_label = QLabel(error_text)
        error_label.setWordWrap(True)
        error_label.setStyleSheet(
            f"color: {tc.get('accent_error')}; font-size: {tc.FONT_BASE}px; background: transparent;"
        )
        error_layout.addWidget(error_label)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        retry_btn = QPushButton("⟳ Retry")
        retry_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        retry_btn.setStyleSheet(f"""
            QPushButton {{
                font-size: {tc.FONT_MD}px; padding: 5px 14px;
                background-color: {tc.get("accent_primary")}; color: white;
                border: none; border-radius: {tc.RADIUS_MD}px;
            }}
            QPushButton:hover {{ background-color: {tc.get("accent_primary_hover")}; }}
        """)
        retry_btn.clicked.connect(lambda: self._retry_last(error_widget))
        # Retrying a workflow step as ordinary chat loses its model and permissions.
        if self._workflow_running:
            retry_btn.setEnabled(False)
            retry_btn.setText("Restart the workflow to retry")
        btn_row.addWidget(retry_btn)

        btn_row.addStretch()
        error_layout.addLayout(btn_row)

        self._message_layout.addWidget(error_widget)
        self._scroll_to_bottom()

    def _retry_last(self, error_widget: QWidget) -> None:
        """Retry the last failed request."""
        error_widget.deleteLater()
        if self._current_conversation and not self._streaming and self._owns_conversation():
            messages = self._current_conversation.messages
            if (
                messages
                and messages[-1].role == "assistant"
                and not messages[-1].content
                and not messages[-1].tool_calls
            ):
                self._revise_transcript(messages[:-1])
            else:
                self._start_stream_task()

    # ─── Agent loop ─────────────────────────────────────────────────
    #
    # One "round" = the model asks for tools, they run, and the model
    # gets a follow-up turn to read the results. The loop is iterative
    # (it used to recurse, with a depth guard that was never
    # incremented — so it was unbounded until Python's recursion limit
    # silently ended it around round 480). It now stops at a
    # configurable budget (Settings → AI → Max Tool Rounds) and offers
    # a Continue button, so long tasks keep going on the user's say-so.

    def _max_tool_rounds(self) -> int:
        """How often a run's progress is checked (Settings → AI)."""
        try:
            return max(1, min(1000, int(self._setting("ai.max_tool_rounds"))))
        except (TypeError, ValueError):
            return 50

    def _max_total_rounds(self) -> int:
        """The most rounds one message may run, however well it goes."""
        try:
            total = max(1, min(1000, int(self._setting("ai.max_tool_rounds_total"))))
        except (TypeError, ValueError):
            total = 200
        return total

    def _new_run_progress(self):
        from polyglot_ai.core.ai.agent_progress import RunProgress

        return RunProgress(self._max_tool_rounds(), self._max_total_rounds())

    async def _run_agent_loop(
        self, tool_calls, provider, model_id, display_model, system_prompt, progress=None
    ) -> StreamOutcome:
        """Run rounds of tools until the model answers, or the run should pause.

        It pauses when the run reaches its ceiling of rounds, when the
        same calls keep giving the same results, or at a progress check
        (every Max Tool Rounds) that finds the recent rounds mostly
        repeated earlier ones. A run doing new work carries on by itself.
        """
        if progress is None:
            progress = self._new_run_progress()
        conversation = self._current_conversation
        correcting_plan = False
        while tool_calls:
            before = len(conversation.messages) if conversation is not None else 0
            with tool_results.tool_batch(conversation, tool_calls):
                # Initial, follow-up and Continue turns share this boundary.
                # A draft always stops dispatch, including sibling calls.
                if plan_call := self._plan_call(tool_calls):
                    repair = await self._handle_plan_creation(
                        plan_call,
                        conversation.messages[-1].content or "",
                        allow_repair=not correcting_plan and progress.rounds + 1 < progress.ceiling,
                    )
                    if not repair:
                        return StreamOutcome.PAUSED
                    correcting_plan = True
                elif correcting_plan:
                    self._add_system_message(
                        "No corrected plan was returned. No proposed tools ran."
                    )
                    return StreamOutcome.PAUSED
                else:
                    await self._execute_tool_calls(
                        tool_calls, provider, model_id, display_model, system_prompt
                    )
            self._validate_execution_binding()
            if self._review_loop and (
                self._review_loop.rejected or self._review_loop.checkout_error
            ):
                return StreamOutcome.PAUSED
            results = {}
            if conversation is not None:
                results = {
                    m.tool_call_id: m.content
                    for m in conversation.messages[before:]
                    if m.role == "tool"
                }
            progress.record(
                [(tc.function_name, tc.arguments, results.get(tc.id)) for tc in tool_calls]
            )

            self._expect_turn(PendingTurn.RESULTS)
            if self._task_run:
                self._task_run.rounds += 1
                self._task_run.record(f"Tool round {progress.rounds} of {progress.ceiling}")
                self._task_run.check()
            if progress.stuck:
                self._pause_agent(
                    f"Paused: the AI made the same tool call with the same result "
                    f"{progress.repeats} times in a row.",
                    provider,
                    model_id,
                    display_model,
                    system_prompt,
                    kind="repeat",
                )
                return StreamOutcome.PAUSED
            if progress.at_ceiling:
                self._pause_agent(
                    f"Paused after {progress.rounds} tool rounds, the most for one message "
                    "(Settings → AI → Most Tool Rounds).",
                    provider,
                    model_id,
                    display_model,
                    system_prompt,
                    kind="rounds",
                )
                return StreamOutcome.PAUSED
            if progress.at_checkpoint:
                if not progress.productive:
                    self._pause_agent(
                        f"Paused after {progress.rounds} tool rounds at a progress checkpoint: the recent ones mostly "
                        "repeated earlier work.",
                        provider,
                        model_id,
                        display_model,
                        system_prompt,
                        kind="progress",
                    )
                    return StreamOutcome.PAUSED
                progress.carry_on()
                self._add_system_message(
                    f"Still making progress after {progress.rounds} tool rounds, so the AI "
                    f"carries on (up to {progress.ceiling}; Settings → AI)."
                )
            # Never append reminders to tool evidence. In particular, the
            # shell exit code and a sandbox refusal must survive unchanged.
            if progress.needs_nudge and conversation:
                conversation.messages.append(
                    Message(role="user", content=progress.nudge().strip(), origin="app")
                )
            if correcting_plan and chat_queue.interrupts_plan(self):
                return StreamOutcome.PAUSED
            if chat_queue.deliver(self):
                self._expect_turn(PendingTurn.INSTRUCTION)
            elif progress.needs_nudge:
                self._expect_turn(PendingTurn.RESULTS)
            tool_calls = await self._stream_followup(
                provider,
                model_id,
                display_model,
                system_prompt,
                round_no=progress.rounds,
                budget=progress.ceiling,
                **({"draft_only": True} if correcting_plan else {}),
            )

            if tool_calls is None:
                return StreamOutcome.FAILED
            if correcting_plan and not tool_calls:
                self._add_system_message(
                    "No corrected plan was returned. Request a revised plan to continue."
                )
                return StreamOutcome.PAUSED
        return StreamOutcome.COMPLETED

    def _wants_completion_check(self, progress) -> bool:
        """After an Agent run that used tools, ask the model to check its work.

        Not in a workflow (its steps say what comes next), not when the
        reply ends by asking the user something, and once per message.
        Not when the model has said how the work ended either: a builder
        that needs a decision must not go on to call the work completed.
        """
        if self._read_only_turn or not (self._agent_mode and (progress.rounds or progress.resumed)):
            return False
        # A workflow's steps say what comes next; a review loop's builder
        # still checks its own work before the reviewer sees it.
        if self._workflow_running and not self._loop_running:
            return False
        if self._setting("ai.completion_check") is False:
            return False
        conversation = self._current_conversation
        if not conversation or not conversation.messages:
            return False
        last = conversation.messages[-1]
        if last.role != "assistant" or (last.content or "").rstrip().endswith("?"):
            return False
        status = self._stated_outcome()
        # The loop sends a builder with work left back to it. Elsewhere this
        # check is what does that.
        return not status or (
            not self._loop_running and status in ("partial", "verification_failed")
        )

    @staticmethod
    def _waiting_for_decision(text):
        from polyglot_ai.core.review.loop import execution_decision

        return execution_decision(text)[0] in ("needs_input", "blocked")

    def _stated_outcome(self) -> str:
        """The last ``STATUS:`` the model gave since it was last written to."""
        from polyglot_ai.core.review.loop import latest_execution_decision

        said = []
        for message in reversed(self._current_conversation.messages):
            if message.role == "user":
                break
            if message.role == "assistant" and message.content:
                said.insert(0, message.content)
        return latest_execution_decision(said)[0]

    async def _finish_work(
        self, provider, model_id, display_model, system_prompt, progress
    ) -> StreamOutcome:
        """What a finished run still has to do: read what you sent, then check its work.

        Yours comes first. The check may carry on with the work, and what
        you wrote may be about exactly that.
        """
        outcome = StreamOutcome.COMPLETED
        while outcome == StreamOutcome.COMPLETED and self._wants_completion_check(progress):
            if chat_queue.deliver(self):
                self._expect_turn(PendingTurn.INSTRUCTION)
                tool_calls = await self._stream_followup(
                    provider, model_id, display_model, system_prompt
                )
                if tool_calls is None:
                    return StreamOutcome.FAILED
                if tool_calls:
                    outcome = await self._run_agent_loop(
                        tool_calls, provider, model_id, display_model, system_prompt, progress
                    )
            elif self._pending_turn and self._pending_turn.checking:
                break
            else:
                outcome = await self._check_completion(
                    provider, model_id, display_model, system_prompt, progress
                )
        return outcome

    async def _check_completion(
        self, provider, model_id, display_model, system_prompt, progress
    ) -> StreamOutcome:
        """One more turn: the model checks the task against the request.

        If authorized work remains it carries on, with the rounds it has
        left; otherwise it says in a line that it is done. The check is
        a message from the app, kept in the conversation but not shown.
        """
        from polyglot_ai.core.ai.task_memory import COMPLETION_CHECK

        self._current_conversation.messages.append(
            Message(role="user", content=COMPLETION_CHECK, origin="app")
        )
        self._expect_turn(PendingTurn.CHECK)
        self._round_note = ""
        self._set_agent_status("Checking the work against your request...")
        tool_calls = await self._stream_followup(provider, model_id, display_model, system_prompt)
        if tool_calls:
            return await self._run_agent_loop(
                tool_calls, provider, model_id, display_model, system_prompt, progress
            )
        # Only an optional self-check can fall back to independent review.
        # A correction delivered during recovery became a required builder turn.
        if tool_calls is None and (
            not self._loop_running or not self._pending_turn or not self._pending_turn.checking
        ):
            return StreamOutcome.FAILED
        return StreamOutcome.COMPLETED

    def _pause_agent(
        self, reason: str, provider, model_id, display_model, system_prompt, *, kind="budget"
    ) -> None:
        """Stop the loop with a notice and a Continue button.

        The conversation ends with this round's tool results, which is a
        valid place to resume: Continue gives the model its follow-up
        turn and a fresh round budget. Sending a new message instead is
        fine too.
        """
        if self._workflow_running:
            self._pause_reason = (kind, reason)
            # A standalone Continue would resume with the wrong step permissions.
            self._add_system_message(reason)
            return
        logger.info("Agent loop paused: %s", reason)
        notice = QWidget()
        notice.setObjectName("agentPauseNotice")
        notice.setStyleSheet("background: transparent;")
        layout = QVBoxLayout(notice)
        layout.setContentsMargins(TEXT_LEFT, 4, 8, 4)
        layout.setSpacing(6)

        if self._task_run:
            reason += (
                f"\n{self._task_run.rounds} tool rounds completed · "
                f"{len(self._agent_run_paths)} files edited. Continue to check the remaining work."
            )
        label = QLabel(reason)
        label.setWordWrap(True)
        label.setStyleSheet(
            f"color: {tc.get('text_secondary')}; font-size: {tc.FONT_BASE}px; "
            "background: transparent;"
        )
        layout.addWidget(label)

        row = QHBoxLayout()
        row.setSpacing(8)
        btn = QPushButton(f"Continue (up to {self._max_total_rounds()} more rounds)")
        btn.setObjectName("agentContinueBtn")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(f"""
            QPushButton {{
                font-size: {tc.FONT_MD}px; padding: 5px 14px;
                background-color: {tc.get("accent_primary")}; color: white;
                border: none; border-radius: {tc.RADIUS_MD}px;
            }}
            QPushButton:hover {{ background-color: {tc.get("accent_primary_hover")}; }}
            QPushButton:disabled {{
                background-color: {tc.get("bg_hover")}; color: {tc.get("text_muted")};
            }}
        """)
        self._drop_paused_run()
        run = self._paused_run = _PausedRun(
            btn,
            label,
            self._current_conversation,
            self._get_project_root(),
            self._run_model,
            provider,
            model_id,
            display_model,
            system_prompt,
            self._pending_turn,
        )
        if self._task_run:
            run.allowance = self._task_run.checkpoint(renew=kind == "budget")
        btn.clicked.connect(lambda: self._continue_agent(run))
        row.addWidget(btn)
        row.addStretch()
        layout.addLayout(row)

        self._message_layout.addWidget(notice)
        self._scroll_to_bottom()

    def _drop_paused_run(self) -> None:
        """Nothing is left to resume: the latest pause is the only one Continue can."""
        run, self._paused_run = self._paused_run, None
        if run is None:
            return
        try:
            run.button.setEnabled(False)
            run.button.setText("Nothing to continue")
        except RuntimeError:  # its transcript was cleared
            logger.debug("paused run's button is gone", exc_info=True)

    def _continue_agent(self, run: _PausedRun) -> None:
        if self._streaming or self._shipping:
            return
        conversation = self._current_conversation
        if (
            run is not self._paused_run
            or conversation is not run.conversation
            or conversation is None
            or run.point is None
            or not run.point.matches(conversation.messages)
        ):
            # The user switched conversations or sent a new message:
            # there's no paused run to resume any more.
            run.button.setEnabled(False)
            run.button.setText("Nothing to continue")
            return
        # The run carries on as it was: with the project it was reading and
        # the model you gave the conversation to. These can be put back, so
        # the button stays.
        if self._execution_mode() != run.point.binding.mode:
            run.label.setText(f"Switch back to {run.point.binding.mode} mode to continue this run.")
            return
        if self._get_project_root() != run.root:
            run.label.setText(
                "This run belongs to another project. Open that project again to continue it."
            )
            return
        if run.point.binding.registry is not self._tool_registry:
            run.label.setText("The project tools changed. Send a new request to continue.")
            return
        if self._get_selected_model()[0] != run.model:
            run.label.setText(
                f"This run was using {run.display_model}. Choose that model again to continue "
                "it, or send a message to carry on with the one you have now."
            )
            return
        found = self._provider_manager.get_provider_for_model(run.model)
        if (
            not found
            or found[1] != run.model_id
            or getattr(found[0], "name", "") != getattr(run.provider, "name", "")
        ):
            run.label.setText(
                f"{run.display_model} isn't available now. Sign in again or choose another "
                "model, then send a message to carry on."
            )
            return
        self._drop_paused_run()
        self._run_model = run.model
        run.button.setText("Continuing…")
        from polyglot_ai.core.async_utils import safe_task

        self._set_streaming_ui(True)
        if run.allowance and self._task_run:
            self._task_run.restore_allowance(run.allowance)
        self._pending_turn = run.point
        self._stream_task = safe_task(
            # An initial request interrupted before delivery has no tool work to check.
            self._stream_response()
            if run.point.pending == PendingTurn.REQUEST
            else self._run_continue(found[0], run.model_id, run.display_model, run.system_prompt),
            name="agent_continue",
            on_error=self._on_stream_task_failed,
        )

    async def _run_continue(self, provider, model_id, display_model, system_prompt) -> None:
        outcome = StreamOutcome.FAILED
        try:
            tool_calls = await self._stream_followup(
                provider, model_id, display_model, system_prompt
            )
            if tool_calls is not None:
                progress = self._new_run_progress()
                progress.resumed = True
                outcome = StreamOutcome.COMPLETED
                if tool_calls:
                    outcome = await self._run_agent_loop(
                        tool_calls, provider, model_id, display_model, system_prompt, progress
                    )
                if outcome == StreamOutcome.COMPLETED:
                    outcome = await self._finish_work(
                        provider, model_id, display_model, system_prompt, progress
                    )
        except TaskLimit as error:
            self._pause_agent(str(error), provider, model_id, display_model, system_prompt)
            outcome = StreamOutcome.PAUSED
        except chat_queue.CorrectionUnavailable as error:
            self._add_system_message(str(error))
            outcome = StreamOutcome.FAILED
        except asyncio.CancelledError:
            self._close_interrupted_calls()
            outcome = StreamOutcome.CANCELLED
            self._add_system_message("Generation stopped.")
        finally:
            if self._current_conversation is not None:
                try:
                    await self._persist_conversation()
                except Exception:
                    logger.exception("chat_panel: persist after continue failed")
            self._finish_agent_run()
            self._set_streaming_ui(False, outcome)
            self._current_assistant_msg = None
            self._stream_task = None

    # ─── Tool execution ─────────────────────────────────────────────

    def _close_interrupted_calls(self):
        # A follow-up may already have committed a call when Stop interrupts
        # persistence, before execution enters the normal tool_batch guard.
        if self._pending_turn:
            tool_results.repair_history(self._pending_turn.binding.conversation.messages)

    def _defer_tool(self, conversation, call) -> None:
        conversation.messages.append(
            Message(role="tool", content=tool_results.DeferredTool(), tool_call_id=call.id)
        )

    async def _execute_tool_calls(
        self, tool_calls_list, provider, model_id, display_model, system_prompt
    ) -> None:
        _tool_status_map = {
            "file_read": "Reading file...",
            "file_write": "Writing file...",
            "file_patch": "Patching file...",
            "file_delete": "Deleting file...",
            "dir_create": "Creating directory...",
            "dir_delete": "Deleting directory...",
            "file_search": "Searching files...",
            "list_directory": "Listing directory...",
            "shell_exec": "Running command...",
            "web_search": "Searching web...",
            "git_status": "Checking git status...",
            "git_diff": "Getting git diff...",
            "git_log": "Getting git log...",
            "git_commit": "Committing changes...",
            "git_show_file": "Reading file from git...",
        }
        owner = self._conversation_owner()
        if owner is None:
            raise asyncio.CancelledError
        conversation = owner.conversation
        registry = self._tool_registry

        async def validate_binding():
            self._validate_execution_binding()
            if not owner.matches(self) or self._tool_registry is not registry:
                raise asyncio.CancelledError

        async def wait_for_resume():
            if self._task_run:
                await self._task_run.before_dispatch(validate_binding)
            else:
                await validate_binding()

        for tool_call in tool_calls_list:
            await wait_for_resume()
            if self._review_loop:
                if not self._review_loop.active():
                    raise asyncio.CancelledError
                if self._review_loop.rejected or self._review_loop.checkout_error:
                    conversation.messages.append(
                        Message(
                            role="tool",
                            content=self._review_loop.checkout_error or "Skipped after rejection.",
                            tool_call_id=tool_call.id,
                        )
                    )
                    continue
            status = _tool_status_map.get(
                tool_call.function_name, f"Running {tool_call.function_name}..."
            )
            self._set_agent_status(status)
            # Don't pollute the assistant message with tool status

            # Check if this is an MCP tool
            is_mcp = self._mcp_client and self._mcp_client.is_mcp_tool(tool_call.function_name)

            if (
                self._read_only_turn and (is_mcp or tool_call.function_name not in _REVIEW_TOOLS)
            ) or (
                self._review_loop
                and self._review_loop.state.checks_only
                and (is_mcp or tool_call.function_name not in _REVIEW_TOOLS | {"shell_exec"})
            ):
                result = "Blocked by read-only workflow permissions."
                self._add_tool_activity(tool_call.function_name, "", result)
                conversation.messages.append(
                    Message(role="tool", content=result, tool_call_id=tool_call.id)
                )
                continue

            # MCP tools ask too, unless the user set that server to run
            # without asking (Settings → MCP Servers). They used to skip
            # approval entirely, including the fetch server seeded on
            # first run, which injected text could use to send project
            # data to any URL.
            # What the user approves and what runs must be the same
            # string, so defaults (the AWS panel's profile and region)
            # are pinned once, here.
            from polyglot_ai.core.ai.tools import parse_arguments, prepare_arguments

            try:
                arguments = (
                    tool_call.arguments
                    if is_mcp
                    else prepare_arguments(tool_call.function_name, tool_call.arguments)
                )
            except ValueError as exc:
                result = f"Error: {exc}"
                self._add_tool_activity(tool_call.function_name, "", result)
                conversation.messages.append(
                    Message(role="tool", content=result, tool_call_id=tool_call.id)
                )
                continue

            if is_mcp:
                needs_approval = self._mcp_client.tool_needs_approval(tool_call.function_name)
            else:
                # Decided on the call, not just the tool's name: a read-only
                # AWS command or a bootstrap-mode install runs without
                # asking, the same tool doing anything else asks. The
                # registry was only ever given the name here, so those
                # two rules never applied and every such call prompted.
                needs_approval = bool(
                    self._tool_registry
                    and self._tool_registry.needs_approval(
                        tool_call.function_name, parse_arguments(arguments)
                    )
                )
            logger.info(
                "Executing tool: %s (id=%s, needs_approval=%s)",
                tool_call.function_name,
                tool_call.id,
                needs_approval,
            )

            # Finish the provider's tool batch with one result per call, then
            # deliver the correction before asking for any replacement calls.
            can_change = is_mcp or tool_call.function_name not in _REVIEW_TOOLS
            if can_change and chat_queue.defer_change(self):
                self._defer_tool(conversation, tool_call)
                continue
            if needs_approval:
                if self._review_loop and tool_call.function_name == "shell_exec":
                    from polyglot_ai.core.review import loop_verification as verification

                    loop = self._review_loop
                    if verification.requested_tests(loop.state):
                        _, eligible = await asyncio.to_thread(
                            verification.test_launch,
                            loop.state,
                            tool_call,
                            self._get_project_root(),
                        )
                        await validate_binding()
                        if not eligible:
                            loop.check_commands[tool_call.id] = ("", "")
                            result = verification.OUTSIDE_TEST_REQUEST
                            self._add_tool_activity(tool_call.function_name, "", result)
                            conversation.messages.append(
                                Message(role="tool", content=result, tool_call_id=tool_call.id)
                            )
                            continue
                approved = await self._request_tool_approval(tool_call.function_name, arguments)
                await validate_binding()
                if not approved:
                    if self._review_loop:
                        self._review_loop.rejected = True
                    self._add_message_widget(
                        "tool", f"**{tool_call.function_name}** rejected by user."
                    )
                    conversation.messages.append(
                        Message(
                            role="tool",
                            content="User rejected this tool call.",
                            tool_call_id=tool_call.id,
                        )
                    )
                    continue

                if can_change and chat_queue.defer_change(self):
                    self._defer_tool(conversation, tool_call)
                    continue

            if self._review_loop and not self._review_loop.active():
                raise asyncio.CancelledError
            await wait_for_resume()
            if can_change and chat_queue.defer_change(self):
                self._defer_tool(conversation, tool_call)
                continue
            started = time.monotonic()
            if is_mcp:
                import json as _json

                try:
                    args = _json.loads(tool_call.arguments) if tool_call.arguments else {}
                except (ValueError, TypeError):
                    args = {}
                if self._review_loop and not await self._review_loop.tool_checkout_ready():
                    conversation.messages.append(
                        Message(
                            role="tool",
                            content=self._review_loop.checkout_error,
                            tool_call_id=tool_call.id,
                        )
                    )
                    continue
                await validate_binding()
                if chat_queue.defer_change(self):
                    self._defer_tool(conversation, tool_call)
                    continue
                result = await self._mcp_client.call_tool(tool_call.function_name, args)
                # Record each MCP execution, and whether it ran without a
                # prompt. The tool name only: arguments can carry user data
                # or secrets, so they stay out of the log.
                window = self.window()
                if hasattr(window, "audit"):
                    window.audit.log(
                        "mcp_tool_executed",
                        {"tool": tool_call.function_name, "auto_approved": not needs_approval},
                    )
            elif self._review_loop:
                result = await self._review_loop.execute(tool_call, arguments)
            elif self._tool_registry:
                result = await self._tool_registry.execute(tool_call.function_name, arguments)
            elif tool_call.function_name == "web_search":
                # Standalone mode (no project) — web_search still works
                import json as _json

                try:
                    args = _json.loads(tool_call.arguments) if tool_call.arguments else {}
                except (ValueError, TypeError):
                    args = {}
                from polyglot_ai.core.ai.tools.shell_tools import web_search

                result = await web_search(args)
            else:
                result = f"Error: Open a project to use '{tool_call.function_name}'"
            if self._review_loop:
                self._review_loop.ensure_active()
                # Includes MCP. Discard results before logging, display or model delivery.
                if not await self._review_loop.checkout_ready():
                    result = self._review_loop.checkout_error
            if isinstance(result, tool_results.DeferredTool):
                self._defer_tool(conversation, tool_call)
                continue
            # Pin the actual dispatch in the transcript, including panel defaults.
            # Rejected and deferred calls retain the original proposal.
            if not is_mcp:
                tool_call.arguments = arguments
            # Keep the real result with its call even when the workspace
            # changed while the tool ran. Never render it in another chat.
            conversation.messages.append(
                Message(role="tool", content=result, tool_call_id=tool_call.id)
            )
            await validate_binding()
            # Show compact tool status — not the raw output
            done_label = _tool_done_labels.get(
                tool_call.function_name, f"Ran {tool_call.function_name}"
            )
            self._add_tool_activity(done_label, arguments, result, time.monotonic() - started)

        # The agent loop (``_run_agent_loop``) decides whether the model
        # gets another turn; this method only runs one round of tools.
        self._current_assistant_msg = None

    def _interrupt_plan(self, plan=None):
        from polyglot_ai.core.ai.plan_models import PlanStatus

        active = self._executing_plan
        if active is None or (plan is not None and active is not plan):
            return
        # Revoke immediately, before closing approval or cancelling the
        # executor. Neither Stop nor removing a draft can restore consent.
        invalidate = chat_queue.interrupts_plan(self)
        already_cancelled = active.status == PlanStatus.CANCELLED
        active.interrupt(invalidate=invalidate)
        if invalidate and not already_cancelled:
            self._plan_resume = None
            self._add_system_message(
                "Plan stopped. Send the returned draft to request a revised plan."
            )
        if self._plan_approval is not None:
            self._plan_approval.force_decision(False)

    async def _request_tool_approval(self, tool_name: str, arguments: str) -> bool:
        # Inline approval — append a one-line approve/reject row to
        # the chat stream and await the user's click. The row matches
        # the existing italic-gray tool-status label aesthetic so it
        # blends into the conversation instead of breaking it up with
        # a popup.
        from polyglot_ai.ui.panels.inline_approval_card import InlineApprovalCard

        loop = asyncio.get_running_loop()
        future: asyncio.Future[bool] = loop.create_future()

        # For file mutations, fetch the current on-disk content so the
        # card's Details… view can render a real before/after diff.
        current_content: str | None = None
        if tool_name in ("file_write", "file_patch", "file_delete"):
            try:
                import json as _json

                args = _json.loads(arguments) if arguments else {}
                rel = args.get("path", "")
                root = self._get_project_root()
                if rel and root:
                    target = Path(root) / rel
                    if target.is_file():
                        current_content = target.read_text(encoding="utf-8", errors="replace")
            except Exception:
                logger.debug("could not load current content for approval preview", exc_info=True)

        row = InlineApprovalCard(tool_name, arguments, current_content, parent=self._message_widget)

        def _on_decided(approved: bool) -> None:
            if not future.done():
                future.set_result(approved)

        row.decided.connect(_on_decided)
        # Answered (here, from the notification, or by Stop): a notification
        # still offering Allow for it must not stay up.
        row.decided.connect(lambda _approved: self._withdraw_notification())
        self._message_layout.addWidget(row)
        self._scroll_to_bottom()
        # Nothing runs until the user answers, so say whose turn it is
        # instead of leaving "Running command..." up over a command
        # that has not started.
        before = self._agent_status
        self._set_agent_status("Waiting for your approval", waiting_on_user=True)
        # The run stands still until this is answered: someone who has
        # moved to another window is told, or it waits unseen.
        if self._executing_plan:
            self._plan_approval = row
        self._notify_approval(tool_name, arguments, row)
        try:
            return await future
        finally:
            if self._plan_approval is row:
                self._plan_approval = None
            if future.cancelled():
                row.force_decision(False)
            if self._agent_status[0] == "Waiting for your approval":
                self._set_agent_status(before[0], before[1], waiting_on_user=before[2])

    async def _stream_followup(
        self,
        provider,
        model_id,
        display_model,
        system_prompt,
        *,
        round_no: int = 0,
        budget: int | None = None,
        draft_only: bool = False,
    ) -> list | None:
        """Give the model its turn after a round of tool results.

        Return the next calls, an empty list for a completed text reply,
        or None for a failed or interrupted reply.
        """
        if not self._current_conversation:
            return None

        logger.info("Starting follow-up stream (round %d)", round_no)
        self._round_note = f"round {round_no} of {budget}" if round_no and budget else ""
        self._set_agent_status("Analyzing results...", self._round_note)
        # Keep image parts through tool-call follow-ups for vision
        # models — the first stream sent them, so dropping them here
        # made the model lose sight of the image mid-conversation.
        has_vision = model_catalog.capabilities(model_id, getattr(provider, "name", ""))["vision"]
        messages = self._current_conversation.budget_messages(include_images=has_vision)

        model_label = f"{display_model} ({provider.display_name})"
        self._current_assistant_msg = self._make_message("assistant", "", model_label)
        self._bind_snippet_actions(self._current_assistant_msg)
        self._current_assistant_msg.on_regenerate = lambda: self._regenerate_last()
        self._message_layout.addWidget(self._current_assistant_msg)

        full_content = ""
        # See the matching comment in the first stream_chat consumer above —
        # reasoning_content has to round-trip through the assistant Message
        # so DeepSeek-class providers accept the next turn.
        full_reasoning = ""
        tool_acc = ToolCallAccumulator()
        usage_info = {}
        # True once this follow-up's assistant message has been appended and
        # its tool calls (if any) dispatched — see the cancel handler below.
        followup_committed = False
        try:
            request, tools = self._prepare_request(messages, system_prompt, provider, model_id)
            refreshed = await self._write_task_notes(
                provider, model_id, system_prompt, messages, request
            )
            if refreshed or (request.used_notes and self._setting("ai.task_notes") is False):
                request, tools = self._prepare_request(messages, system_prompt, provider, model_id)
            if draft_only:
                tools = [
                    t for t in tools or [] if t.get("function", t).get("name") == "create_plan"
                ]
            if not await self._checkout_ready():
                return None
            async for chunk, request in self._reply_stream(
                provider, model_id, system_prompt, request, tools, has_vision
            ):
                self._show_stream_progress(chunk)
                if getattr(chunk, "restart_reply", False):
                    full_content = full_reasoning = ""
                    tool_acc = ToolCallAccumulator()
                    usage_info = {}
                    if self._current_assistant_msg:
                        self._current_assistant_msg.restart_reply()
                    continue
                if chunk.delta_content:
                    full_content += chunk.delta_content
                    self._current_assistant_msg.append_content(chunk.delta_content)
                    self._scroll_to_bottom()
                if chunk.delta_reasoning:
                    full_reasoning += chunk.delta_reasoning
                    if self._current_assistant_msg:
                        self._current_assistant_msg.append_reasoning(chunk.delta_reasoning)
                tool_acc.take(chunk)
                if chunk.usage:
                    usage_info = chunk.usage

            waiting = self._waiting_for_decision(full_content)
            tool_calls_list = None if waiting else (tool_acc.finished_calls() or None)
            if tool_acc.unfinished:
                self._say_tools_were_not_run(tool_acc.unfinished)
            elif full_content and tool_acc.stopped_early:
                self._say_reply_was_not_whole(tool_acc.stopped_early)
            logger.info(
                "Follow-up stream done, content length: %d, tool_calls: %d",
                len(full_content),
                len(tool_calls_list or []),
            )

            # Flush any buffered rendering from the throttled append_content
            if self._current_assistant_msg:
                self._current_assistant_msg._flush_render()

            # Save assistant message
            self._current_conversation.messages.append(
                Message(
                    role="assistant",
                    content=full_content if full_content else None,
                    tool_calls=tool_calls_list,
                    model=model_id,
                    loop_metrics=request_metrics(request, usage_info)
                    if self._review_loop
                    else None,
                    tokens_in=usage_info.get("prompt_tokens"),
                    tokens_out=usage_info.get("completion_tokens"),
                    reasoning_content=full_reasoning if full_reasoning else None,
                )
            )
            # Turn is now in conversation.messages; a later cancel (e.g.
            # during the nested tool execution below) must not re-append it.
            followup_committed = True

            if self._current_assistant_msg:
                self._current_assistant_msg.source_message = self._current_conversation.messages[-1]
                usage = usage_info or {}
                self._current_assistant_msg.set_usage(
                    usage.get("prompt_tokens"),
                    usage.get("completion_tokens"),
                    interim=bool(tool_calls_list),
                    complete=tool_acc.whole and tool_acc.empty,
                )
            if tool_calls_list and not full_content and self._current_assistant_msg:
                self._current_assistant_msg.hide()

            # Hand any tool calls back to the agent loop.
            if tool_calls_list:
                if not self._plan_call(tool_calls_list):
                    self._current_assistant_msg = None
                return tool_calls_list
            if tool_acc.incomplete or not full_content.strip():
                return None
            if not draft_only and not waiting and not self._read_only_turn:
                await self._auto_apply(full_content)
            return []
        except asyncio.CancelledError:
            # Stop pressed mid-followup. If we streamed some text but hadn't
            # yet committed the assistant message, capture it so it isn't lost.
            if self._current_assistant_msg:
                self._current_assistant_msg.append_content("\n\n*[Generation stopped]*")
            if (
                full_content
                and not followup_committed
                and self._pending_turn
                and self._current_conversation is self._pending_turn.binding.conversation
            ):
                self._current_conversation.messages.append(
                    Message(
                        role="assistant",
                        content=full_content + "\n\n[Generation stopped]",
                        model=model_id,
                        reasoning_content=full_reasoning if full_reasoning else None,
                    )
                )
            raise
        except (TaskLimit, chat_queue.CorrectionUnavailable):
            self._current_assistant_msg.hide()
            raise
        except Exception as exc:
            # Used to be log-only, so a provider error mid-task looked
            # like the AI had simply stopped working.
            logger.exception("Error during follow-up streaming")
            from polyglot_ai.core.security import sanitize_error

            self._add_system_message(f"The AI's follow-up failed: {sanitize_error(str(exc))}")
            return None
        finally:
            # Persist unconditionally (idempotent) so a cancel between the
            # message-append above and the outer persist can't drop this
            # turn's messages. The streaming UI is reset by whoever owns
            # the task (``_stream_response`` / ``_run_continue``), not
            # here — the agent loop may still have rounds to run.
            if self._current_conversation is not None:
                try:
                    # Let an in-flight insert finish before the outer cancellation
                    # handler persists missing results. Never retry a half-saved batch.
                    from polyglot_ai.core.ai.tools import _finish_despite_cancel

                    _, stopped = await _finish_despite_cancel(self._persist_conversation())
                    if stopped:
                        raise asyncio.CancelledError
                except Exception:
                    logger.exception("chat_panel: persist on follow-up end failed")
            self._current_assistant_msg = None

    # ─── Conversation persistence ───────────────────────────────────

    async def _persist_conversation(self) -> None:
        if not self._db or not self._current_conversation:
            return

        from polyglot_ai.core.ai.tools import _finish_despite_cancel

        conv = self._current_conversation
        async with self._save_lock:
            if self._current_conversation is not conv:
                return
            _, cancelled = await _finish_despite_cancel(self._save_transcript(conv))
            if cancelled:
                raise asyncio.CancelledError

    async def _save_transcript(self, conv):
        from contextlib import nullcontext

        # ``just_created`` flips to True on the first persist for a
        # conversation. We use it at the bottom of this function to
        # schedule the AI auto-classifier exactly once per conversation
        # lifetime — running it on every persist would be both wasteful
        # and would let the AI overwrite a category the user manually
        # set after the first turn.
        binding = self._pending_turn.binding if self._pending_turn else None
        if binding and binding.conversation is not conv:
            return
        root = binding.root if binding else self._conversation_owner().root

        def still_current():
            return self._current_conversation is conv and self._get_project_root() == root

        just_created = conv.id is None
        if just_created:
            title = _auto_title_from_messages(conv.messages) if conv.messages else "New Chat"
            if not conv.messages and self._review_loop:
                title = self._review_loop.state.task.splitlines()[0][:80]
            # If a task is active, prefix the conversation title so it's
            # easy to spot in the conversation list.
            # A pull request review is about someone else's work, not the task.
            task = None if self._pr_run or not still_current() else self._active_task
            if task is not None:
                task_title = getattr(task, "title", "")
                if task_title:
                    title = f"[{task_title[:30]}] {title}"[:80]

        start = self._persisted_message_count
        new_messages = conv.messages[start:]
        if not just_created and not new_messages:
            return
        db = self._db
        batch = getattr(type(db), "message_batch", None)
        ids = []
        async with batch(db) if batch else nullcontext():
            conv_id = conv.id
            if just_created:
                conv_id = await db.create_conversation(
                    title, conv.model, project_root=str(root) if root else None
                )
            # A follow-up can be saved before its tools run. Update that
            # exact assistant row atomically with the returned results.
            if start and new_messages and new_messages[0].role == "tool" and batch:
                index = start - 1
                while index >= 0 and conv.messages[index].role == "tool":
                    index -= 1
                prior = conv.messages[index] if index >= 0 else None
                if prior and prior.saved_message_id and prior.tool_calls:
                    await db.update_tool_calls(
                        conv_id, prior.saved_message_id, [tc.as_dict() for tc in prior.tool_calls]
                    )
            for msg in new_messages:
                db_id = await db.insert_message(
                    conv_id,
                    msg.role,
                    content=msg.content,
                    tool_calls=[tc.as_dict() for tc in msg.tool_calls] if msg.tool_calls else None,
                    tool_call_id=msg.tool_call_id,
                    model=msg.model,
                    tokens_in=msg.tokens_in,
                    tokens_out=msg.tokens_out,
                    reasoning_content=msg.reasoning_content,
                    origin=msg.origin,
                    task_id=msg.task_id,
                )
                if msg.role == "user" and msg.origin != "app":
                    for index, image in enumerate(msg.attachments or ()):
                        if image.image_data and image.mime_type.startswith("image/"):
                            digest = hashlib.sha256(image.image_data).hexdigest()
                            path = str(image.path)
                            fallback = None
                            # Regenerate and Edit & Resend create a fresh transcript.
                            # Preserve the other location only for this exact pinned image.
                            if msg.saved_images and index < len(msg.saved_images):
                                record = msg.saved_images[index]
                                if record.get("sha256") == digest:
                                    primary, original = (
                                        record.get("path"),
                                        record.get("original_path"),
                                    )
                                    if path == primary:
                                        fallback = original
                                    elif path == original:
                                        fallback = primary
                            await db.insert_attachment(
                                db_id,
                                image.filename,
                                image.mime_type,
                                path,
                                len(image.image_data),
                                digest,
                                fallback,
                            )
                ids.append(db_id)

        # Publish ids and advance only the committed prefix after SQLite commits.
        conv.id = conv_id
        if self._current_conversation is not conv:
            return
        self._persisted_message_count = start + len(new_messages)
        if just_created:
            if still_current():
                self._set_title(title)
                self._sidebar_generation += 1
                item = QListWidgetItem(title)
                item.setData(Qt.ItemDataRole.UserRole, conv.id)
                item.setToolTip(title)
                self._conv_list.insertItem(0, item)
            # Bind this freshly-created conversation to the active task
            # so future activations of the same task land back here.
            if (
                still_current()
                and self._task_manager is not None
                and task is not None
                and task is self._active_task
            ):
                try:
                    self._task_manager.update_active(chat_session_id=str(conv.id))
                    self._task_manager.add_note(
                        "chat_started",
                        f"Started conversation '{title}'",
                        data={"conversation_id": conv.id},
                    )
                except Exception:
                    logger.exception("chat_panel: could not bind conversation to task")

        widgets = {}
        for i in range(self._message_layout.count()):
            widget = self._message_layout.itemAt(i).widget()
            source = getattr(widget, "source_message", None)
            if source is not None:
                widgets[id(source)] = widget
        for msg, db_id in zip(new_messages, ids, strict=True):
            msg.saved_message_id = db_id
            widget = widgets.get(id(msg))
            if widget and db_id and self._current_conversation is conv:
                widget.source_message = None
                self._bind_bookmark(widget, db_id)
        # Append a single rolled-up note per persist call so the task
        # timeline doesn't get spammed with one entry per token. We log
        # how many user/assistant messages were just persisted plus the
        # last assistant reply preview.
        if (
            self._task_manager is not None
            and self._active_task is not None
            and self._task_manager.active is not None
            and new_messages
            and still_current()
        ):
            try:
                self._record_chat_note(new_messages)
            except Exception:
                logger.exception("chat_panel: could not record chat note on task")
        if self._current_conversation is not conv:
            return
        if not still_current():
            return
        if just_created and self._task_notes:
            await self._save_task_notes(conv)
        if just_created and batch:
            # Reload the full snapshot, including older rows, pins and filters.
            await self.populate_conversations()

        # Auto-classify on first persist only. Gated on:
        # - just_created (ensures we run at most once per conversation)
        # - at least one user + one assistant message (so the AI has
        #   real content to classify, not just a greeting)
        # The classifier is fired-and-forgotten via ``safe_task`` so
        # the AI call doesn't block the next user message.
        if just_created:
            has_user = any(m.role == "user" for m in conv.messages)
            has_assistant = any(m.role == "assistant" and m.origin != "app" for m in conv.messages)
            if has_user and has_assistant:
                from polyglot_ai.core.async_utils import safe_task

                safe_task(
                    self._auto_classify_new_conversation(conv.id, list(conv.messages)),
                    name="auto_classify_conversation",
                )

    async def _auto_classify_new_conversation(self, conv_id: int, messages: list) -> None:
        """Best-effort AI categorisation of a freshly-created conversation.

        Re-checks the DB before writing so a user who manually picked a
        category between the trigger and the model's reply doesn't get
        overridden. Failures (no provider, network, parse error) are
        swallowed at debug level — categorisation is a soft signal.
        """
        if not self._db:
            return
        # Don't override an explicit choice. ``set_category`` updates
        # ``updated_at`` so a freshly-set category will still read as
        # something other than ``"all"`` even within the same second.
        try:
            current = await self._db.get_conversation_category(conv_id)
        except Exception:
            logger.debug("Auto-classify: could not read current category", exc_info=True)
            return
        if current != "all":
            return

        provider, model = (None, "")
        try:
            full_id, _ = self._get_selected_model()
            if full_id and self._provider_manager:
                resolved = self._provider_manager.get_provider_for_model(full_id)
                if resolved:
                    provider, model = resolved
        except Exception:
            logger.debug("Auto-classify: could not resolve provider/model", exc_info=True)
            return
        if provider is None:
            return

        # Subscription OAuth has very tight per-minute rate limits;
        # spending one of them on conversation categorisation (a
        # background nicety, not user-visible work) burns slots the
        # user would rather use for actual chat. Skip the classifier
        # for that provider — the conversation just stays in "all"
        # until the user picks a category manually.
        if model_catalog.runs_through_cli(getattr(provider, "name", "")):
            logger.debug("Auto-classify: skipping for a CLI sign-in (rate-limit-sensitive)")
            return

        category = await _classify_conversation_category(messages, provider, model)
        if not category:
            return

        # Race check again — user might have set a category while the
        # AI was thinking.
        try:
            current = await self._db.get_conversation_category(conv_id)
            if current != "all":
                return
            await self._db.set_conversation_category(conv_id, category)
            logger.info("Auto-classified conversation %s as %s", conv_id, category)
            await self.populate_conversations()
        except Exception:
            logger.debug("Auto-classify: persist failed", exc_info=True)

    def _record_chat_note(self, new_messages: list) -> None:
        """Append a single timeline note summarising the latest exchange."""
        if self._task_manager is None:
            return
        user_msgs = [m for m in new_messages if m.role == "user"]
        ai_msgs = [m for m in new_messages if m.role == "assistant"]
        if not user_msgs and not ai_msgs:
            return
        if ai_msgs and ai_msgs[-1].content:
            preview = ai_msgs[-1].content.strip().splitlines()[0][:120]
            text = f"AI replied: {preview}"
            kind = "ai_response"
        elif user_msgs:
            preview = user_msgs[-1].content.strip().splitlines()[0][:120]
            text = f"You asked: {preview}"
            kind = "user_message"
        else:
            return
        self._task_manager.add_note(
            kind,
            text,
            data={
                "user_messages": len(user_msgs),
                "ai_messages": len(ai_msgs),
            },
        )

    # ─── Conversation loading ───────────────────────────────────────

    def _filter_category(self, category: str) -> None:
        """Filter conversation list by category."""
        self._active_category = category
        for name, btn in self._cat_buttons.items():
            btn.setChecked(name == category)
        from polyglot_ai.core.async_utils import safe_task

        safe_task(self.populate_conversations(), name="populate_conversations")

    def _toggle_project_scope(self, checked: bool) -> None:
        self._scope_project_only = bool(checked)
        self._scope_btn.setText("This project" if checked else "All projects")
        from polyglot_ai.core.async_utils import safe_task

        safe_task(self.populate_conversations(), name="populate_conversations")

    def _history_scope_root(self) -> str | None:
        """Project root to scope the history list to, or None for all."""
        if not getattr(self, "_scope_project_only", True):
            return None
        root = self._get_project_root()
        return str(root) if root else None

    def _on_conversation_search(self, query: str) -> None:
        """Keystroke handler: instant title filter + debounced content search."""
        conv_list_actions.filter_by_search(self._conv_list, query)
        self._conv_search_timer.stop()
        if query.strip():
            self._conv_search_timer.start()

    def _start_conversation_content_search(self) -> None:
        from polyglot_ai.core.async_utils import safe_task

        safe_task(self._run_conversation_content_search(), name="conversation_search")

    async def _run_conversation_content_search(self) -> None:
        """Widen the sidebar filter with message-content matches."""
        query = self._search_input.text().strip()
        if not query or not self._db:
            return
        generation, scope = self._sidebar_generation, self._history_scope_root()
        try:
            rows = await self._db.search_conversations(query, project_root=scope)
        except Exception:
            logger.exception("conversation content search failed")
            return
        # The user may have kept typing while the query ran — results
        # for a stale query would wrongly unhide rows.
        if (
            generation != self._sidebar_generation
            or scope != self._history_scope_root()
            or query != self._search_input.text().strip()
        ):
            return
        conv_list_actions.filter_by_search(
            self._conv_list, query, content_match_ids={r["id"] for r in rows}
        )

    async def populate_conversations(self) -> None:
        """Render the conversation sidebar with cleaned-up titles.

        Decisions for "professional" presentation:

        * **Drop category emoji** (briefcase / person / microscope)
          from the title — the category filter tabs already convey
          which category the user is viewing, so duplicating it in
          every row is visual noise.
        * **Pin marker** stays but uses a small leading bullet ("• ")
          rather than a pin emoji — fits better with the rest of the
          IDE chrome.
          The full title (without the marker) goes into the tooltip so
          the marker doesn't ever truncate the actual title.
        * **Tooltip** carries the full title verbatim, since long
          titles otherwise get clipped without recourse.
        * **Whitespace** is collapsed and stripped so a title like
          ``"\\n\\n  hey"`` doesn't render with a phantom blank line.
        """
        if not self._db:
            return
        self._sidebar_generation += 1
        generation, scope = self._sidebar_generation, self._history_scope_root()
        category = getattr(self, "_active_category", "all")
        if self._sidebar_scope != (scope, category):
            self._conv_list.clear()
            self._sidebar_scope = (scope, category)
        conversations = await self._db.list_conversations(category=category, project_root=scope)
        if (
            generation != self._sidebar_generation
            or scope != self._history_scope_root()
            or category != getattr(self, "_active_category", "all")
        ):
            return
        self._conv_list.clear()
        for conv in conversations:
            raw_title = (conv["title"] or "").strip() or "Untitled"
            # Collapse internal whitespace so multi-line titles render
            # as a single clean line in the row.
            display_title = " ".join(raw_title.split())
            if conv.get("pinned"):
                # Subtle leading bullet instead of a pin emoji —
                # communicates "pinned" without the visual weight of a
                # coloured emoji.
                display_title = f"• {display_title}"
            item = QListWidgetItem(display_title)
            item.setData(Qt.ItemDataRole.UserRole, conv["id"])
            # Build a multi-line tooltip:
            #   <full title>
            #   ──────────
            #   Created: <relative>
            #   Updated: <relative>
            # Qt tooltips render simple HTML; using <hr> + <small> gives
            # a clean separation between the title and the metadata.
            created = _format_relative_time(conv.get("created_at"))
            updated = _format_relative_time(conv.get("updated_at"))
            tooltip_lines = [f"<b>{raw_title}</b>"]
            meta_bits: list[str] = []
            if created:
                meta_bits.append(f"Created: {created}")
            if updated and updated != created:
                meta_bits.append(f"Updated: {updated}")
            if meta_bits:
                tooltip_lines.append("<hr>")
                tooltip_lines.append("<small>" + "<br>".join(meta_bits) + "</small>")
            item.setToolTip("".join(tooltip_lines))
            self._conv_list.addItem(item)
        if query := self._search_input.text().strip():
            self._on_conversation_search(query)

    def clear_all_history(self) -> None:
        """Delete every saved conversation after confirmation (AI → Clear History)."""
        from PyQt6.QtWidgets import QMessageBox

        if not self._db or self._clearing_history or self._busy_with_run("clear history"):
            return
        reply = QMessageBox.question(
            self,
            "Clear History",
            "Delete all saved conversations?\n\nThis cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes or self._busy_with_run("clear history"):
            return
        self._clearing_history = True
        self._sidebar_generation += 1
        self._new_conversation()

        async def _clear() -> None:
            try:
                for conv in await self._db.list_conversations():
                    await self._db.delete_conversation(conv["id"])
            finally:
                self._clearing_history = False
                await self.populate_conversations()

        from polyglot_ai.core.async_utils import safe_task

        safe_task(
            _clear(),
            name="clear_history",
            on_error=lambda exc: QMessageBox.warning(
                self, "Clear History", f"Couldn't clear history:\n{exc}"
            ),
        )

    def open_transcript_search(self) -> None:
        self._transcript_search.open_search()

    def _rename_current(self):
        conv = self._current_conversation
        if conv and conv.id:
            for i in range(self._conv_list.count()):
                item = self._conv_list.item(i)
                if item.data(Qt.ItemDataRole.UserRole) == conv.id:
                    conv_list_actions.rename(self, item, conv.id)
                    return
            conv_list_actions.rename(self, QListWidgetItem(self._header_label.text()), conv.id)

    def _set_title(self, title):
        if title and self._current_conversation:
            self._current_conversation.title = title
        self._header_label.setText(title or "AI ASSISTANT")
        self._header_label.setToolTip(title or "")
        self._rename_btn.setVisible(bool(title))

    def _new_conversation(self, *, preserve_selection=False) -> None:
        if self._busy_with_run("start a new conversation"):
            return
        self._pending_model = None
        full_id, display = self._get_selected_model()
        self._current_conversation = Conversation(model=full_id or display)
        self._conversation_owner()
        self._persisted_message_count = 0
        self._clear_messages(preserve_selection=preserve_selection)
        try:
            self._welcome.show()
        except RuntimeError:
            pass
        logger.info("Started new conversation")

    def _clear_messages(self, *, preserve_selection=False) -> None:
        self._detach_plan()
        if not preserve_selection:
            self._history_target = None
            self._history_generation += 1
        self._task_notes = None
        self._saved_loop = None
        self._notes_retry = None
        self._transcript_search.close_search()
        self._scroll.resume()
        self._set_title("")
        self._context_info.setText("Context")
        self._last_context = "No request yet."
        self._token_label.clear()
        while self._message_layout.count() > 0:
            item = self._message_layout.takeAt(0)
            widget = item.widget()
            if widget and widget is not self._welcome:
                widget.deleteLater()
        self._welcome.setParent(None)
        self._message_layout.addWidget(self._welcome)

    def _busy_with_run(self, action: str) -> bool:
        """Keep a scheduled or running request in control of its transcript."""
        if not self._workflow_running:
            if self._streaming or (self._stream_task and not self._stream_task.done()):
                self._add_system_message(f"Click Stop before you {action}.")
                return True
            return False
        if self._shipping:
            self._add_system_message(f"Wait for the Git operation to finish before you {action}.")
            return True
        what = (
            "A review loop"
            if self._loop_running
            else "A pull request review"
            if self._pr_run
            else "A workflow"
        )
        self._add_system_message(f"{what} is running. Click Stop before you {action}.")
        return True

    def _show_current_in_list(self) -> None:
        current = getattr(self._current_conversation, "id", None)
        self._conv_list.blockSignals(True)
        try:
            for index in range(self._conv_list.count()):
                if self._conv_list.item(index).data(Qt.ItemDataRole.UserRole) == current:
                    self._conv_list.setCurrentRow(index)
                    break
            else:
                self._conv_list.setCurrentRow(-1)
        finally:
            self._conv_list.blockSignals(False)

    def _on_conversation_selected(self, row: int) -> None:
        if row < 0:
            return
        item = self._conv_list.item(row)
        if not item:
            return
        conv_id = item.data(Qt.ItemDataRole.UserRole)
        if self._busy_with_run("open a conversation"):
            self._show_current_in_list()
            return
        from polyglot_ai.core.async_utils import safe_task

        safe_task(self._load_conversation(conv_id), name="load_conversation")

    async def _load_conversation(self, conv_id: int) -> None:
        if not self._db:
            return
        if self._clearing_history or conv_id in self._deleting_chats:
            return
        # Every way in (the list, switching task, forking, session restore)
        # passes here: a run's replies must stay in its own conversation.
        if self._busy_with_run("open a conversation"):
            self._show_current_in_list()
            return
        self._history_generation += 1
        generation = self._history_generation
        self._history_target = conv_id
        root = self._get_project_root()
        conv_data = await self._db.fetchone(
            "SELECT model, title, project_root FROM conversations WHERE id = ?", (conv_id,)
        )
        if generation != self._history_generation or root != self._get_project_root():
            return
        if not conv_data:
            self._history_target = None
            self._show_current_in_list()
            return
        stored_model = conv_data["model"]
        messages = await self._db.get_messages(conv_id)
        # Fetch everything before replacing the transcript. Another selection,
        # New Chat or a send supersedes this load during any await.
        notes = await self._read_task_notes(conv_id)
        if not await self._db.fetchone("SELECT id FROM conversations WHERE id = ?", (conv_id,)):
            return
        if generation != self._history_generation or root != self._get_project_root():
            return
        if self._busy_with_run("open a conversation"):
            self._show_current_in_list()
            return
        self._clear_messages()
        self._welcome.hide()

        self._current_conversation = Conversation(id=conv_id, model=stored_model)
        saved_root = dict(conv_data).get("project_root") if conv_data else None
        self._owner = _ConversationOwner(
            self._current_conversation, Path(saved_root) if saved_root else root
        )
        self._task_notes = notes
        self._persisted_message_count = 0
        # Keep the current selection for retired API models only.
        if self._model_picker.select(stored_model):
            self._session_model = self._model_picker.current_id()
            self._pending_model = None
        else:
            # Not offered right now. During startup that usually means
            # the providers haven't loaded; ``populate_models`` selects
            # it when they have.
            self._pending_model = stored_model
            if model_catalog.is_subscription(model_catalog.provider_of(stored_model)):
                self._session_model = stored_model
                self._model_picker.clear_selection()
                self._set_model_notice(stored_model)

        self._set_title(dict(conv_data).get("title") if conv_data else "")
        from collections import Counter

        calls = {}
        outstanding = Counter()
        for msg_data in messages:
            role = msg_data["role"]
            content = msg_data.get("content", "")
            tool_calls = msg_data.get("tool_calls")
            parsed_tool_calls = None
            if tool_calls:
                parsed_tool_calls = [
                    ToolCall(
                        id=tc.get("id", ""),
                        function_name=tc.get("function", {}).get("name", ""),
                        arguments=tc.get("function", {}).get("arguments", ""),
                        gemini_signature=tc.get("gemini_signature"),
                        gemini_id=tc.get("gemini_id"),
                    )
                    for tc in tool_calls
                ]
            if role in ("user", "assistant", "tool", "system"):
                self._current_conversation.messages.append(
                    Message(
                        role=role,
                        content=content,
                        tool_calls=parsed_tool_calls,
                        tool_call_id=msg_data.get("tool_call_id"),
                        model=msg_data.get("model"),
                        tokens_in=msg_data.get("tokens_in"),
                        tokens_out=msg_data.get("tokens_out"),
                        reasoning_content=msg_data.get("reasoning_content"),
                        origin=msg_data.get("origin", "user"),
                        task_id=msg_data.get("task_id"),
                        saved_images=msg_data.get("saved_images") if role == "user" else None,
                    )
                )

                message = self._current_conversation.messages[-1]
                if role != "tool":
                    calls.clear()
                    outstanding = Counter(call.id for call in parsed_tool_calls or ())
                self._verify_saved_images([message])
                self._display_stored(message, calls, msg_data.get("id"))
                if role == "tool":
                    if outstanding[message.tool_call_id]:
                        outstanding[message.tool_call_id] -= 1
                    else:
                        # Older revisions could omit the call. Keep its result visible
                        # and on disk, but do not send an orphan result to a provider.
                        self._current_conversation.messages.pop()
        # Recover interrupted older histories without changing saved row IDs.
        tool_results.repair_history(self._current_conversation.messages)
        self._persisted_message_count = len(self._current_conversation.messages)
        from polyglot_ai.ui.panels.chat_review_loop import restore as restore_loop

        from polyglot_ai.ui.panels.chat_pr_review import restore as restore_pr_review

        owner = self._owner
        await restore_loop(self, conv_id)
        if self._owner is owner and self._current_conversation is owner.conversation:
            await restore_pr_review(self, conv_id)
        self._scroll_to_bottom()

    async def _load_task_notes(self, conv_id: int) -> None:
        """Pick up the notes a long task left, after a restart or a switch."""
        owner = self._conversation_owner()
        notes = await self._read_task_notes(conv_id)
        if owner and owner.matches(self):
            self._notes_retry = None
            self._task_notes = notes

    async def _read_task_notes(self, conv_id):
        from polyglot_ai.core.ai.task_memory import TaskNotes, clean

        if self._setting("ai.task_notes") is False:
            return None
        try:
            row = await self._db.get_task_notes(conv_id)
        except Exception:
            logger.exception("chat_panel: could not load task notes")
            return
        if row and row.get("content") and self._setting("ai.task_notes") is not False:
            return TaskNotes(row["task"], clean(row["content"]), int(row["covers"]))

    def _display_stored(self, message, calls, db_id=None):
        if message.origin == "app":
            # The completion check: part of the conversation, not shown.
            return
        if message.tool_calls:
            calls.update({call.id: call for call in message.tool_calls})
        if message.role == "tool":
            if isinstance(message.content, tool_results.DeferredTool):
                return  # never dispatched, just as in the live transcript
            call = calls.get(message.tool_call_id)
            name = call.function_name if call else "tool"
            self._add_tool_activity(
                _tool_done_labels.get(name, f"Ran {name}"),
                call.arguments if call else "",
                message.content if message.content is not None else "",
            )
        elif message.role in ("user", "assistant") and (message.content or not message.tool_calls):
            text = message.content or ""
            if message.attachments:
                text = (
                    "Attached: "
                    + ", ".join(a.filename for a in message.attachments)
                    + "\n\n"
                    + text
                )
            widget = self._make_message(message.role, text, message.model)
            widget.message_db_id = db_id
            widget.on_fork = self._fork_from_message
            if message.role == "assistant":
                self._bind_bookmark(widget, db_id)
                widget.set_usage(
                    message.tokens_in, message.tokens_out, interim=bool(message.tool_calls)
                )
                widget.on_regenerate = self._regenerate_last
            else:
                widget.edit_source = message
                widget.on_edit = self._edit_and_resend
            self._message_layout.addWidget(widget)

    # ─── Model selection ────────────────────────────────────────────

    def _remember_conversation_model(self, full_id: str) -> None:
        """Record the model a conversation is on, so reopening returns to it.

        The model is stored when the conversation is created; without
        this a switch made mid-conversation was forgotten and reopening
        went back to the model it started with.
        """
        # A message is going out on ``full_id``: the user has carried
        # on, so stop waiting for the model the conversation came with.
        self._pending_model = None
        conv = self._current_conversation
        if conv is None or conv.model == full_id:
            return
        conv.model = full_id
        if conv.id is not None and self._db is not None:
            from polyglot_ai.core.async_utils import safe_task

            safe_task(
                self._db.set_conversation_model(conv.id, full_id),
                name="db_set_conversation_model",
            )

    def _tools_for(self, model_id: str, provider_name: str) -> list[dict] | None:
        """The tool definitions to send with a request, or None for a model that can't use them.

        Sending tools to a model or provider that can't call them gets
        the request refused, or (for the Claude subscription) quietly
        ignored while the reply talks as if it had run them.
        """
        if not model_catalog.supports_tools(model_id, provider_name):
            return None
        verification_only = self._review_loop and self._review_loop.state.checks_only
        if self._read_only_turn or verification_only:
            allowed = _REVIEW_TOOLS if self._read_only_turn else _REVIEW_TOOLS | {"shell_exec"}
            return [
                tool
                for tool in self._tools or []
                if tool.get("function", {}).get("name") in allowed
            ] or None
        return self._tools

    def _get_selected_model(self) -> tuple[str | None, str]:
        """``(full id, friendly name)`` of the selected model."""
        return self._model_picker.current_id(), self._model_picker.current_name()

    def _provider_missing_hint(self, display_model: str) -> str:
        """Build an actionable error when ``get_provider_for_model`` returns None.

        The bare line "No provider found for model: X" used to bewilder
        users who *had* signed in via OAuth but whose provider failed
        to register at startup (e.g. a missing credentials file at boot
        time). Map the model family back to its provider so the message
        names the actual setup step the user is missing.
        """
        m = (display_model or "").lower()
        if "claude" in m:
            who, where = "Claude", "Settings → Accounts → Claude"
        elif m.startswith(("gpt-", "o1", "o3", "o4")):
            who, where = "OpenAI / ChatGPT", "Settings → Accounts → OpenAI"
        elif "gemini" in m:
            who, where = "Google Gemini", "Settings → Accounts → Google"
        elif "deepseek" in m:
            who, where = "DeepSeek", "Settings → Accounts → DeepSeek"
        else:
            who, where = display_model, "Settings → Accounts"
        return (
            f"No {who} provider is registered, so '{display_model}' can't run.\n\n"
            f"Open {where} and either sign in via OAuth or paste an "
            "API key, then try again. If you already authenticated and "
            "still see this, your credentials file may have been missing "
            "when the app started — restart Polyglot AI to re-detect it."
        )

    # ─── Auto-apply ─────────────────────────────────────────────────

    def _say_tools_were_not_run(self, why: str) -> None:
        """The model began asking for a tool and the request never completed."""
        self._add_system_message(
            f"The AI started to ask for a tool, but {why}, so nothing was run. "
            "Send your message again to retry."
        )

    def _say_reply_was_not_whole(self, why: str) -> None:
        self._add_system_message(
            f"{why[0].upper()}{why[1:]}, so no changes or commands are offered from it. "
            "Ask the AI to continue, or send your message again."
        )

    async def _auto_apply(self, content: str) -> None:
        import re
        from polyglot_ai.core.ai.code_applier import parse_code_blocks

        project_root = self._get_project_root()
        if not project_root:
            return

        blocks = [
            block
            for block in parse_code_blocks(content)
            if project_path(project_root, block["path"])
        ]
        commands = re.findall(r"^\$ (.+)$", content, re.MULTILINE)

        if not blocks and not commands:
            return

        from .chat_review_loop import action_guard

        binding = self._saved_loop and self._saved_loop.pr_checkout
        guard = action_guard(self, project_root)

        def current():
            if guard():
                return True
            btn_bar.setEnabled(False)
            return False

        # The generic Changes panel cannot retain a PR checkout binding.
        if blocks and not binding:
            window = self.window()
            if hasattr(window, "_changeset_panel"):
                for block in blocks:
                    original = ""
                    if project_root:
                        target = project_path(project_root, block["path"])
                        if not target:
                            continue
                        if target.is_file():
                            try:
                                original = target.read_text(encoding="utf-8", errors="replace")
                            except OSError:
                                pass
                    window._changeset_panel.add_change(
                        block["path"], original, block.get("content", "")
                    )

        prompt_parts = []
        if blocks:
            file_list = ", ".join(f"**{b['path']}**" for b in blocks)
            prompt_parts.append(f"Apply changes to {file_list}?")
        if commands:
            for cmd in commands:
                prompt_parts.append(f"Run `{cmd}`?")

        approval_msg = ChatMessage("system", "\n".join(prompt_parts))
        self._message_layout.addWidget(approval_msg)

        btn_bar = QWidget()
        btn_bar.setStyleSheet("background: transparent;")
        btn_layout = QHBoxLayout(btn_bar)
        btn_layout.setContentsMargins(TEXT_LEFT, 2, 8, 6)
        btn_layout.setSpacing(8)

        if blocks:
            apply_btn = QPushButton("Yes, apply")
            apply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            apply_btn.setStyleSheet(f"""
                QPushButton {{
                    font-size: {tc.FONT_MD}px; padding: 5px 14px;
                    background-color: {tc.get("accent_primary")}; color: white;
                    border: none; border-radius: {tc.RADIUS_MD}px; font-weight: bold;
                }}
                QPushButton:hover {{ background-color: {tc.get("accent_primary_hover")}; }}
            """)
            apply_btn.clicked.connect(
                lambda: current() and self._approve_and_apply(blocks, btn_bar)
            )
            btn_layout.addWidget(apply_btn)

        if commands:
            for cmd in commands:
                run_btn = QPushButton("Run")
                run_btn.setToolTip(cmd)
                run_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                run_btn.setStyleSheet(f"""
                    QPushButton {{
                        font-size: {tc.FONT_MD}px; padding: 5px 14px;
                        background-color: {tc.get("bg_hover")}; color: {tc.get("text_heading")};
                        border: none; border-radius: {tc.RADIUS_MD}px;
                    }}
                    QPushButton:hover {{ background-color: {tc.get("bg_hover")}; }}
                """)
                run_btn.clicked.connect(
                    lambda checked, c=cmd: current() and self._approve_and_run(c, guard=current)
                )
                btn_layout.addWidget(run_btn)

        no_btn = QPushButton("No, skip")
        no_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        no_btn.setStyleSheet(f"""
            QPushButton {{
                font-size: {tc.FONT_MD}px; padding: 5px 14px;
                background-color: transparent; color: {tc.get("text_tertiary")};
                border: 1px solid {tc.get("border_card")}; border-radius: {tc.RADIUS_MD}px;
            }}
            QPushButton:hover {{ background-color: {tc.get("bg_hover")}; color: {tc.get("text_primary")}; }}
        """)
        no_btn.clicked.connect(lambda: self._reject_changes(btn_bar))
        btn_layout.addWidget(no_btn)

        btn_layout.addStretch()
        self._message_layout.addWidget(btn_bar)
        self._scroll_to_bottom()

    def _approve_and_apply(self, blocks: list[dict], bar: QWidget | None = None) -> None:
        from polyglot_ai.core.ai.code_applier import apply_code_block

        project_root = self._get_project_root()
        if not project_root:
            return

        results = []
        for block in blocks:
            ok, msg = apply_code_block(project_root, block)
            results.append(f"{'✓' if ok else '✗'} {msg}")
            window = self.window()
            if hasattr(window, "audit"):
                window.audit.log(
                    "file_apply",
                    {
                        "path": block["path"],
                        "success": ok,
                        "message": msg,
                    },
                )

        if bar is not None:
            bar.setParent(None)
            bar.deleteLater()
        self._add_system_message("**Change results:**\n" + "\n".join(results))

        window = self.window()
        if hasattr(window, "editor_panel"):
            for block in blocks:
                file_path = project_path(project_root, block["path"])
                if file_path and file_path.is_file():
                    window.editor_panel.open_file(file_path)

    def _approve_and_run(self, command: str, *, guard=None) -> None:
        project_root = self._get_project_root()
        if not project_root:
            return
        self._add_system_message(f"**Running:** `{command}`")
        window = self.window()
        if hasattr(window, "audit"):
            window.audit.log("command_run", {"command": command})

        async def do_run():
            from polyglot_ai.core.ai.code_applier import run_command_safe

            if guard and not guard():
                return
            output, code = await run_command_safe(project_root, command, user_approved=True)
            status = "✓" if code == 0 else f"✗ Exit {code}"
            self._add_system_message(f"**{status}**\n```\n{output}\n```")

        from polyglot_ai.core.async_utils import safe_task

        safe_task(do_run(), name="run_command")

    def _reject_changes(self, bar: QWidget) -> None:
        bar.setParent(None)
        bar.deleteLater()
        self._add_system_message("Changes rejected.")
        window = self.window()
        if hasattr(window, "audit"):
            window.audit.log("changes_rejected")

    # ─── UI helpers ─────────────────────────────────────────────────

    def _loop_awaits_answer(self) -> bool:
        """Whether your next message answers a paused review loop.

        Only in the project the loop belongs to. After a switch to
        another project the loop can't go on there, and taking every
        message as its answer refused them all ("Reopen the original
        project"), which left the chat unusable until a new conversation.
        """
        from polyglot_ai.ui.panels.chat_review_loop import matches_project

        state = self._saved_loop
        return bool(state and state.waiting_for_user and matches_project(self, state))

    def _get_project_root(self):
        window = self.window()
        if hasattr(window, "file_explorer") and window.file_explorer.project_root:
            return window.file_explorer.project_root
        return None

    def _show_stream_progress(self, chunk) -> None:
        """Name what the model is sending, as it sends it.

        A tool call's arguments arrive as fragments that show nowhere
        in the transcript. A whole file being written this way can take
        a minute, which used to look like a reply that had stalled.

        A failed reply's kind is kept in ``_last_error_kind``, so a run
        driven from outside (the review loop) can tell a used-up
        allowance from any other failure.
        """
        if chunk.finish_reason == "error":
            self._last_error_kind = getattr(chunk, "error_kind", None) or "unknown"
        if chunk.progress:
            self._set_agent_status(chunk.progress, self._round_note)
        elif chunk.tool_calls:
            self._set_agent_status("Preparing the next step...", self._round_note)
        elif chunk.delta_content:
            self._set_agent_status("Writing...", self._round_note)
        elif chunk.delta_reasoning:
            self._set_agent_status("Thinking...", self._round_note)

    def _bind_bookmark(self, widget, db_id):
        if not db_id:
            return
        widget.message_db_id = db_id
        key = f"chat.bookmark.{db_id}"
        if widget.bookmark.isChecked():
            self._save_setting(key, True)
        else:
            widget.bookmark.setChecked(bool(self._setting(key)))
        widget.bookmark.toggled.connect(lambda checked: self._save_setting(key, checked))

    def _compose_attachments(self, content: str, project_root) -> tuple[str, list, list[dict]]:
        """What the pending attachments add to a message, without taking them.

        Returns ``(content, images, attached)``: the text with text files
        pasted in and other files named, the images to send as images,
        and every attachment, for the chips under the message. Used by a
        chat message and by the review loop, so both send the same thing.
        """
        from polyglot_ai.core.ai.models import Attachment
        from polyglot_ai.ui.panels.chat_attachments import snapshot_image

        from polyglot_ai.core.context_files import attachment_exclusion, read_mentioned
        from polyglot_ai.core.security import is_secret_file

        attachment_info: list[dict] = []
        message_attachments: list[Attachment] = []
        for att in self._attachments.pending:
            original = att.get("original")
            if is_secret_file(Path(att["filename"])):
                note = "its name says it holds secrets"
            elif original and original != "clipboard":
                note = attachment_exclusion(
                    Path(original), project_root, self._rules_for(project_root)
                )
            else:
                note = ""
            if note:
                self._add_system_message(
                    f"{att['filename']}: {note}. Remove this attachment to continue."
                )
                continue
            if att["mime_type"].startswith("image/"):
                image = snapshot_image(att)
                if image is None:
                    self._add_system_message(
                        f"Cannot send {att['filename']}. The screenshot is missing, changed or invalid. Remove or replace it before sending."
                    )
                    continue
                message_attachments.append(image)
            elif att["mime_type"].startswith("text/") or att["filename"].endswith(
                (
                    ".py",
                    ".js",
                    ".ts",
                    ".html",
                    ".css",
                    ".json",
                    ".yaml",
                    ".yml",
                    ".toml",
                    ".md",
                    ".rst",
                    ".txt",
                    ".sh",
                    ".bash",
                    ".sql",
                    ".xml",
                    ".cfg",
                    ".ini",
                    ".env",
                    ".rs",
                    ".go",
                    ".java",
                    ".c",
                    ".cpp",
                    ".h",
                    ".rb",
                    ".php",
                    ".swift",
                    ".kt",
                )
            ):
                try:
                    path = Path(att["path"])
                    root = (
                        Path(project_root)
                        if project_root and path.is_relative_to(project_root)
                        else path.parent
                    )
                    file_content, note = read_mentioned(root, path.relative_to(root).as_posix())
                    if note:
                        self._add_system_message(f"{att['filename']}: {note}")
                    if file_content is None:
                        continue
                    content += f"\n\n--- {att['filename']} ---\n```\n{file_content}\n```"
                except (OSError, ValueError):
                    self._add_system_message(f"{att['filename']}: the copy could not be read.")
                    continue
            else:
                content += f"\n\n[Attached: {att['filename']} ({att['mime_type']})]"
            attachment_info.append(att)
        return content, message_attachments, attachment_info

    def _bind_snippet_actions(self, widget):
        from .chat_review_loop import action_guard

        guard = action_guard(self, widget.markdown.root)
        widget.snippet_guard = guard
        widget.on_apply_code = self._approve_and_apply
        widget.on_run_command = lambda cmd: self._approve_and_run(cmd, guard=guard)

    def _make_message(self, role, content, model=None):
        root = self._get_project_root()
        msg = ChatMessage(role, content, model=model, project_root=root)
        if root:
            msg.on_pin = lambda name: self._pin_context(root, name)
        return msg

    def _add_message_widget(
        self,
        role: str,
        content: str,
        model: str | None = None,
        db_id: int | None = None,
    ) -> None:
        if role == "user":
            self._scroll.resume()
        widget = self._make_message(role, content, model)
        widget.message_db_id = db_id
        widget.on_fork = self._fork_from_message
        if role == "assistant":
            self._bind_snippet_actions(widget)
            widget.on_regenerate = lambda: self._regenerate_last()
        elif role == "user":
            if self._current_conversation and self._current_conversation.messages:
                widget.edit_source = self._current_conversation.messages[-1]
            widget.on_edit = self._edit_and_resend
        self._message_layout.addWidget(widget)
        self._scroll_to_bottom()

    def _add_tool_activity(self, label, arguments, result, elapsed=None):
        html, failed = format_tool_activity(label, arguments, result)
        activity = None
        for i in reversed(range(self._message_layout.count())):
            last = self._message_layout.itemAt(i).widget()
            if isinstance(last, ChatMessage) and last.isHidden() and not last.content:
                continue
            if isinstance(last, ToolActivity):
                activity = last
            break
        if activity is None:
            activity = ToolActivity()
            self._message_layout.addWidget(activity)
        activity.add(html, failed, arguments or "", result or "", elapsed)
        self._scroll_to_bottom()

    def _add_system_message(self, text: str) -> None:
        widget = ChatMessage("system", text)
        self._message_layout.addWidget(widget)
        self._scroll_to_bottom()

    def _scroll_to_bottom(self) -> None:
        self._scroll.request_scroll()

    # ─── Conversation forking ────────────────────────────────────────

    def _fork_from_message(self, msg_widget: ChatMessage) -> None:
        """Fork the current conversation from a specific message."""
        if not self._db or not self._current_conversation or not self._current_conversation.id:
            return
        if not msg_widget.message_db_id:
            return
        from polyglot_ai.core.async_utils import safe_task

        safe_task(
            self._do_fork(self._current_conversation.id, msg_widget.message_db_id),
            name="fork_conversation",
        )

    async def _do_fork(self, conv_id: int, fork_message_id: int) -> None:
        new_conv_id = await self._db.fork_conversation(conv_id, fork_message_id)
        self._add_system_message("Conversation forked. Switching to the new branch...")
        await self.populate_conversations()
        await self._load_conversation(new_conv_id)
        # Select the new conversation in the sidebar
        for i in range(self._conv_list.count()):
            item = self._conv_list.item(i)
            if item and item.data(Qt.ItemDataRole.UserRole) == new_conv_id:
                self._conv_list.setCurrentRow(i)
                break

    # ─── Prompt templates ─────────────────────────────────────────

    _BUILTIN_TEMPLATES = [
        # ── Code Quality ──
        (
            "Bug hunt",
            "Look at the open file and find bugs — logic errors, off-by-one mistakes, unhandled edge cases, race conditions, or incorrect assumptions. For each bug, explain the problem, show where it is, and suggest a fix.",
            "review",
        ),
        (
            "Security audit",
            "Audit this code for security vulnerabilities:\n- Injection attacks (SQL, command, XSS)\n- Authentication/authorization flaws\n- Data exposure or leaks\n- Unsafe deserialization\n- Hardcoded secrets\n\nRate each finding as Critical/High/Medium/Low and provide a fix.",
            "review",
        ),
        (
            "Performance review",
            "Analyze this code for performance issues:\n- Unnecessary allocations or copies\n- O(n²) or worse algorithms that could be faster\n- Missing caching opportunities\n- Database N+1 queries\n- Blocking calls that should be async\n\nSuggest concrete optimizations with before/after examples.",
            "review",
        ),
        # ── Writing Code ──
        (
            "Write unit tests",
            "Write thorough unit tests for this code. Include:\n- Happy path tests\n- Edge cases (empty input, None, boundary values)\n- Error conditions (invalid input, exceptions)\n- Use descriptive test names that explain the scenario\n\nUse the project's existing test framework and patterns.",
            "testing",
        ),
        (
            "Add type hints",
            "Add complete Python type hints to all functions, methods, and class attributes in this file. Use modern syntax (X | None instead of Optional[X]). Add return types, parameter types, and generic types where appropriate.",
            "refactoring",
        ),
        (
            "Refactor this",
            "Refactor this code to be cleaner and more maintainable:\n- Extract repeated logic into helper functions\n- Simplify complex conditionals\n- Improve variable and function names\n- Reduce nesting depth\n- Keep the same behavior — no functional changes\n\nShow the full refactored code.",
            "refactoring",
        ),
        # ── Understanding ──
        (
            "Explain this code",
            "Explain this code in plain English:\n1. What does it do? (one-sentence summary)\n2. How does it work? (step by step)\n3. What are the key design decisions?\n4. What are the gotchas or non-obvious parts?",
            "understanding",
        ),
        (
            "How would you improve this?",
            "Review this code and suggest improvements. Don't make changes yet — just list what you'd do differently and why. Consider:\n- Architecture and design patterns\n- Error handling\n- Testability\n- Readability\n- Edge cases",
            "understanding",
        ),
        # ── Documentation ──
        (
            "Generate docstrings",
            "Add clear docstrings to all public functions, methods, and classes in this file. Include:\n- One-line summary\n- Args with types and descriptions\n- Returns description\n- Raises (if applicable)\n- Brief usage example for complex functions\n\nFollow the project's existing docstring style.",
            "documentation",
        ),
        (
            "Write README section",
            "Based on this code, write a clear README section that explains:\n- What this module/component does\n- How to use it (with code examples)\n- Configuration options\n- Common pitfalls",
            "documentation",
        ),
        # ── Debugging ──
        (
            "Debug this error",
            "I'm getting an error with this code. Help me debug it:\n1. Identify the likely root cause\n2. Explain why it's happening\n3. Show the fix\n4. Suggest how to prevent similar issues\n\n[Paste your error message below]",
            "debugging",
        ),
        (
            "Add error handling",
            "Add robust error handling to this code:\n- Catch specific exceptions (not bare except)\n- Add meaningful error messages\n- Log errors appropriately\n- Handle edge cases gracefully\n- Add input validation where missing\n\nKeep the happy path clean and readable.",
            "debugging",
        ),
        # ── DevOps ──
        (
            "Review Dockerfile",
            "Review this Dockerfile for:\n- Security (running as root, exposed secrets, base image trust)\n- Layer efficiency (ordering, caching, multi-stage)\n- Size optimization (unnecessary packages, cleanup)\n- Best practices (HEALTHCHECK, LABEL, non-root user)\n\nSuggest an improved version.",
            "devops",
        ),
        (
            "Review Terraform",
            "Review this Terraform configuration for:\n- Security (overly permissive IAM, public exposure, missing encryption)\n- Best practices (resource naming, tagging, modules)\n- State management concerns\n- Missing variables or outputs\n\nRate each finding and suggest fixes.",
            "devops",
        ),
        (
            "Review Kubernetes manifest",
            "Review this Kubernetes manifest for:\n- Security (privilege escalation, runAsRoot, missing network policies)\n- Resource limits and requests\n- Readiness/liveness probes\n- Labels and selectors consistency\n- Best practices for production readiness\n\nSuggest improvements.",
            "devops",
        ),
        (
            "Review CI/CD pipeline",
            "Review this CI/CD workflow for:\n- Security (secret handling, artifact trust, permissions)\n- Efficiency (caching, parallelism, conditional steps)\n- Reliability (retry logic, timeout settings, failure notifications)\n- Best practices for the CI system in use\n\nSuggest improvements.",
            "devops",
        ),
        (
            "Explain infrastructure",
            "Explain this infrastructure code in plain English:\n1. What resources does it create?\n2. How do they connect to each other?\n3. What are the security boundaries?\n4. What would happen if I apply/deploy this?\n5. Any risks or gotchas?",
            "devops",
        ),
        # ── Data Engineering ──
        (
            "Write SQL query",
            "Help me write a SQL query. I need:\n- [Describe what data you need]\n\nConsider:\n- Performance (proper JOINs, indexes, avoiding SELECT *)\n- Readability (CTEs over subqueries where clearer)\n- Edge cases (NULLs, duplicates, empty results)\n\nExplain the query logic step by step.",
            "data",
        ),
        (
            "Explain data pipeline",
            "Explain this data pipeline:\n1. What data does it process and where does it come from?\n2. What transformations are applied?\n3. Where does the output go?\n4. What are the failure modes?\n5. How would you monitor this in production?",
            "data",
        ),
        (
            "Optimize query",
            "Analyze this SQL query for performance:\n- Identify slow operations (full scans, cartesian products)\n- Suggest index additions\n- Recommend query rewrites\n- Consider partitioning strategies\n- Show EXPLAIN plan interpretation if applicable\n\nProvide the optimized version.",
            "data",
        ),
    ]

    async def _init_builtin_templates(self) -> None:
        """Seed built-in templates — replaces old builtins if count changed."""
        if not self._db:
            return
        existing = await self._db.list_prompt_templates()
        builtin_count = sum(1 for t in existing if t.get("is_builtin"))

        if builtin_count == len(self._BUILTIN_TEMPLATES):
            return  # Already up to date

        # Remove old builtins and re-seed
        for t in existing:
            if t.get("is_builtin"):
                await self._db.execute("DELETE FROM prompt_templates WHERE id = ?", (t["id"],))
        for name, content, category in self._BUILTIN_TEMPLATES:
            await self._db.create_prompt_template(name, content, category, is_builtin=True)

    def _show_template_menu(self) -> None:
        """Show template selection popup.

        Fetches templates asynchronously, then displays the menu
        synchronously. The menu.exec() call must NOT run inside an
        async task because it starts a nested Qt event loop that
        conflicts with qasync's asyncio loop.
        """
        if not self._db:
            return
        from polyglot_ai.core.async_utils import safe_task

        safe_task(self._fetch_and_show_templates(), name="fetch_templates")

    async def _fetch_and_show_templates(self) -> None:
        """Fetch templates from DB, then hand off to sync menu display."""
        templates = await self._db.list_prompt_templates()
        if not templates:
            await self._init_builtin_templates()
            templates = await self._db.list_prompt_templates()
        # Schedule synchronous menu display outside the async task
        # so menu.exec() doesn't block the asyncio event loop.
        from functools import partial

        QTimer.singleShot(0, partial(self._show_template_menu_sync, templates))

    def _show_template_menu_sync(self, templates: list[dict]) -> None:
        """Build and display the template menu synchronously."""
        from polyglot_ai.ui import theme_colors as tc

        menu = QMenu(self)
        menu.setStyleSheet(f"""
            QMenu {{
                background: {tc.get("bg_surface_overlay")}; border: 1px solid {tc.get("border_input")};
                border-radius: {tc.RADIUS_MD}px; padding: 6px 4px; min-width: 240px;
            }}
            QMenu::item {{
                padding: 6px 16px; color: {tc.get("text_primary")};
                border-radius: {tc.RADIUS_SM}px; margin: 1px 4px;
            }}
            QMenu::item:selected {{ background: {tc.get("bg_hover")}; }}
            QMenu::item:disabled {{ color: {tc.get("text_muted")}; background: transparent; }}
            QMenu::separator {{ height: 1px; background: {tc.get("border_secondary")}; margin: 4px 12px; }}
        """)

        # Group templates by category
        categories = {}
        custom = []
        for tmpl in templates:
            if tmpl.get("is_builtin"):
                cat = tmpl.get("category", "other")
                categories.setdefault(cat, []).append(tmpl)
            else:
                custom.append(tmpl)

        category_labels = {
            "review": "Code Quality",
            "testing": "Writing Code",
            "refactoring": "Writing Code",
            "understanding": "Understanding",
            "documentation": "Documentation",
            "debugging": "Debugging",
            "devops": "DevOps",
            "data": "Data Engineering",
        }

        shown_sections = set()
        for tmpl in templates:
            if tmpl.get("is_builtin"):
                cat = tmpl.get("category", "other")
                section = category_labels.get(cat, cat.title())
                if section not in shown_sections:
                    if shown_sections:
                        menu.addSeparator()
                    header = menu.addAction(f"  {section}")
                    header.setEnabled(False)
                    shown_sections.add(section)

            prefix = "" if tmpl.get("is_builtin") else "✦ "
            act = menu.addAction(f"    {prefix}{tmpl['name']}")
            content = tmpl["content"]
            act.triggered.connect(lambda checked, c=content: self._insert_template(c))

        menu.addSeparator()
        add_act = menu.addAction("  + Add custom template...")
        add_act.triggered.connect(self._add_custom_template)

        # Show menu above input
        pos = self._input.mapToGlobal(QPoint(0, -menu.sizeHint().height()))
        menu.exec(pos)

    def _insert_template(self, content: str) -> None:
        self._input.setPlainText(content)
        self._input.setFocus()

    def _add_custom_template(self) -> None:
        name, ok = QInputDialog.getText(self, "Template Name", "Name:")
        if not ok or not name:
            return
        content, ok = QInputDialog.getMultiLineText(self, "Template Content", "Prompt template:")
        if not ok or not content:
            return
        if self._db:
            from polyglot_ai.core.async_utils import safe_task

            safe_task(self._db.create_prompt_template(name, content), name="db_create_template")

    # ─── Public API ─────────────────────────────────────────────────

    async def populate_models(self) -> None:
        """Rebuild the model dropdown from providers' live model lists.

        The catalogue defaults from ``_populate_default_models`` stay
        in place when every fetch fails (offline launch, bad keys) — a
        usable list beats an empty one. On success the picker shows
        what the user's keys actually grant instead of a static list
        that drifts with every model release. With no provider set up
        at all the list is emptied and nothing is selected.
        """
        self._load_agent_pref()
        if not self._provider_manager:
            return
        self._model_refresh += 1
        refresh = self._model_refresh
        try:
            entries = await self._provider_manager.get_all_models()
        except Exception:
            logger.exception("live model fetch failed; keeping default model list")
            return
        if refresh != self._model_refresh:
            return  # A newer refresh owns the picker.
        previous = self._model_picker.current_id()
        if not entries:
            if getattr(self._provider_manager, "has_providers", True):
                return
            if previous and model_catalog.is_subscription(model_catalog.provider_of(previous)):
                self._session_model = previous
            self._model_picker.set_options([], list(model_catalog.PROVIDERS))
            self._sync_model_prefs()
            self._set_model_notice("")
            return

        from polyglot_ai.ui.widgets.model_picker import ModelOption

        options = [
            ModelOption(
                entry.provider_name,
                entry.provider_display,
                entry.model_id,
                getattr(entry, "featured", None),
            )
            for entry in entries
        ]
        # Provider families with nothing registered: offered at the
        # bottom of the list with an "Add key" link.
        served = {model_catalog.provider_family(option.provider) for option in options}
        unconfigured = [family for family in model_catalog.PROVIDERS if family not in served]
        self._model_picker.set_options(options, unconfigured)
        self._sync_model_prefs()
        self._select_preferred_model(previous)

    def set_provider_manager(self, pm: ProviderManager) -> None:
        self._provider_manager = pm

    def set_database(self, db: Database) -> None:
        self._db = db

    def _setting(self, key: str):
        """Read one app setting via the main window's SettingsManager.

        Headless tests and detached panels have no window settings and
        get the DEFAULTS value.
        """
        from polyglot_ai.core.settings import DEFAULTS

        settings = getattr(self.window(), "_settings", None)
        if settings is None:
            return DEFAULTS.get(key)
        value = settings.get(key)
        return DEFAULTS.get(key) if value is None else value

    def _save_setting(self, key: str, value) -> None:
        """Persist one app setting; a no-op without a main window."""
        settings = getattr(self.window(), "_settings", None)
        if settings is None:
            return
        from polyglot_ai.core.async_utils import safe_task

        safe_task(settings.set(key, value), name=f"save_setting:{key}")

    def _generation_params(self) -> dict:
        """``temperature`` / ``max_tokens`` from Settings → AI, sanitised."""
        params = {}
        try:
            params["temperature"] = float(self._setting("ai.temperature"))
        except (TypeError, ValueError):
            pass
        try:
            params["max_tokens"] = max(1, int(self._setting("ai.max_tokens")))
        except (TypeError, ValueError):
            pass
        return params

    async def _write_task_notes(self, provider, model_id, system_prompt, messages, request) -> bool:
        """Generate notes in a separately budgeted, tool-free request."""
        from polyglot_ai.core.ai import task_memory
        from polyglot_ai.core.ai.context_budget import prepare
        from polyglot_ai.core.ai.models import FINISH_STOP

        if self._setting("ai.task_notes") is False:
            return False
        if not task_memory.due(self._task_notes, messages, request.estimated, request.limit):
            return False
        task = task_memory.task_key(messages)
        if not task or (
            self._notes_retry
            and self._notes_retry[0] == task
            and len(messages) < self._notes_retry[1]
        ):
            return False

        conversation = self._current_conversation
        self._notes_retry = (task, len(messages) + task_memory.REFRESH_AFTER)
        before = self._agent_status
        self._set_agent_status("Writing task notes...", self._round_note)
        try:
            params = self._generation_params()
            prompt = {"role": "user", "origin": "app", "content": task_memory.NOTES_REQUEST}
            note_request = prepare(
                [*messages, prompt],
                system_prompt,
                None,
                model_id,
                params.get("max_tokens", 4096),
                notes=task_memory.notes_for(self._task_notes, messages),
            )
            loop = self._review_loop
            if loop:
                note_request = compact_request(note_request)
            parts = []
            finished = False
            if not await self._checkout_ready():
                return False
            async for chunk in self._provider_stream(
                provider,
                phase="task notes",
                metrics=lambda: request_metrics(note_request, {}),
                messages=note_request.messages,
                model=model_id,
                tools=None,
                system_prompt=system_prompt,
                **params,
            ):
                if getattr(chunk, "restart_reply", False):
                    parts.clear()
                    finished = False
                    continue
                if chunk.tool_calls or (chunk.finish_reason and chunk.finish_reason != FINISH_STOP):
                    return False
                if chunk.delta_content:
                    parts.append(chunk.delta_content)
                if chunk.finish_reason == FINISH_STOP:
                    finished = True
            if not finished:
                return False
            text = task_memory.clean("".join(parts))
        except asyncio.CancelledError:
            raise
        except TaskLimit:
            raise
        except Exception:
            logger.warning("chat_panel: could not write task notes", exc_info=True)
            return False
        finally:
            self._set_agent_status(before[0], before[1], waiting_on_user=before[2])
        if not text or self._current_conversation is not conversation:
            return False
        if self._setting("ai.task_notes") is False:
            return False
        self._notes_retry = None
        self._task_notes = task_memory.TaskNotes(task, text, len(messages))
        if conversation and conversation.id:
            await self._save_task_notes(conversation)
        return True

    async def _save_task_notes(self, conversation) -> None:
        notes = self._task_notes
        if (
            not self._db
            or not notes
            or self._current_conversation is not conversation
            or self._setting("ai.task_notes") is False
        ):
            return
        try:
            await self._db.set_task_notes(conversation.id, notes.task, notes.text, notes.covers)
        except Exception:
            logger.exception("chat_panel: could not save task notes")

    def _prepare_request(self, messages, system_prompt, provider, model_id):
        from polyglot_ai.core.ai.context_budget import prepare

        from polyglot_ai.core.ai.task_memory import notes_for

        tools = self._tools_for(model_id, getattr(provider, "name", ""))
        prefix = getattr(self._review_loop, "prefix", None)
        removed = saved = 0
        if prefix:
            from polyglot_ai.core.review.loop_verification import compact_earlier_writes
            from polyglot_ai.core.ai.context_budget import estimate

            tools = prefix.tools(tools)
            original = messages
            messages, removed = compact_earlier_writes(messages)
            if removed:
                saved = max(0, estimate(original) - estimate(messages))
        request = prepare(
            messages,
            system_prompt,
            tools,
            model_id,
            self._generation_params().get("max_tokens", 4096),
            prefix=prefix,
            notes=notes_for(self._task_notes, messages)
            if self._setting("ai.task_notes") is not False
            else None,
        )
        if removed:
            from dataclasses import replace

            request = replace(
                request,
                trimmed=request.trimmed + removed,
                saved_tokens=request.saved_tokens + saved,
            )
        if self._review_loop:
            request = compact_request(request, system_prompt)
        self._last_context = request.describe()
        files = "1 file" if len(request.sources) == 1 else f"{len(request.sources)} files"
        self._context_info.setText(f"Context · {files} · ~{request.estimated:,} tokens")
        self._context_info.setToolTip(
            f"Inspect last request · {request.limit:,} input token budget"
        )
        index = getattr(self._context_builder, "_indexer", None)
        if (
            index
            and hasattr(index, "build_seconds")
            and self._setting("ai.auto_context") is not False
        ):
            self._last_context += (
                f"\n\nProject index · {index._doc_count:,} files, "
                f"{index.reused:,} cached · {index.build_seconds:.2f} s"
            )
            if self._setting("ai.context_mode") == "deep" and getattr(index, "neural", None):
                self._last_context += f"\nLocal neural search · {index.neural.status}"
        return request, tools

    @staticmethod
    def _context_key(root: Path) -> str:
        # The explorer can open a symlink while the context builder uses
        # its target. Keep both on one key without logging the full path.
        import hashlib
        import os

        digest = hashlib.sha256(os.fsencode(Path(root).resolve())).hexdigest()
        return f"chat.context_rules.{digest}"

    def _rules_for(self, root: Path | None) -> dict[str, str]:
        if not root:
            return {}
        key = self._context_key(root)
        if key not in self._context_rules:
            saved = self._setting(key)
            if not isinstance(saved, dict):
                saved = {}
            self._context_rules[key] = {
                name: mode
                for name, mode in saved.items()
                if isinstance(name, str)
                and name
                and "\x00" not in name
                # Rooted anywhere: "/x" and "C:x" are not absolute on
                # Windows, and joined to the project still leave it.
                and not Path(name).anchor
                and not name.startswith(("/", "\\"))
                and ".." not in Path(name).parts
                and mode in ("Pin", "Exclude")
            }
        return self._context_rules[key]

    def _save_context_rules(self, root, rules):
        key = self._context_key(root)
        self._context_rules[key] = rules
        # Settings writes are asynchronous. Keep each snapshot independent.
        self._save_setting(key, rules.copy())
        self._update_file_count()

    def _pin_context(self, root, name):
        if self._get_project_root() == root:
            rules = self._rules_for(root)
            if rules.get(name) != "Pin":
                self._save_context_rules(root, {**rules, name: "Pin"})

    def _update_file_count(self):
        count = len(self._rules_for(self._get_project_root()))
        self._manage_btn.setText(f"Files ({count})" if count else "Files")

    def _manage_context(self):
        from .chat_context_dialog import edit_rules

        root = self._get_project_root()
        if root:
            rules = self._rules_for(root)
            pending = edit_rules(self, self._input._project_files, rules)
            if pending is not None and pending != rules:
                self._save_context_rules(root, pending)
        else:
            self._add_system_message("Open a project to manage automatic context.")

    def _show_context(self):
        from PyQt6.QtWidgets import QMessageBox

        box = QMessageBox(self)
        box.setWindowTitle("Project context")
        box.finished.connect(box.deleteLater)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(self._last_context)
        if self._input.toPlainText().strip() and self._context_builder:
            from polyglot_ai.core.async_utils import safe_task

            async def preview():
                prompt = await self._project_prompt(
                    self._input.toPlainText(), str(self._setting("ai.system_prompt") or "")
                )
                try:
                    if box.isVisible():
                        box.setDetailedText(prompt)
                except RuntimeError:
                    pass  # Closed before retrieval finished.

            safe_task(preview(), name="preview_context")
        box.open()

    async def _project_prompt(self, query, custom):
        from copy import copy
        from polyglot_ai.core.async_utils import run_blocking

        builder = copy(self._context_builder)
        mode = self._setting("ai.context_mode") or "smart"
        if self._setting("ai.auto_context") is False:
            mode = "off"
        active, line, selection = "", None, ""
        panel = getattr(self.window(), "editor_panel", None)
        if mode != "off" and panel and builder._project_root:
            tab = panel.get_current_tab()
            path = getattr(tab, "file_path", None)
            if path and Path(path).is_relative_to(builder._project_root):
                active = Path(path).relative_to(builder._project_root).as_posix()
                editor = getattr(tab, "editor", None)
                if editor and hasattr(editor, "getCursorPosition"):
                    start = editor.getSelection()[0]
                    if start >= 0:
                        selection = editor.selectedText()[:12000]
                    line = (start if start >= 0 else editor.getCursorPosition()[0]) + 1
        rules = self._rules_for(getattr(builder, "_project_root", None))
        pinned = tuple(k for k, v in rules.items() if v == "Pin")
        excluded = frozenset(k for k, v in rules.items() if v == "Exclude")
        from polyglot_ai.core.ai.context import ContextBuilder

        options = {}
        if getattr(self._review_loop, "excerpts", None) is not None and isinstance(
            builder, ContextBuilder
        ):
            options["excerpt_cache"] = self._review_loop.excerpts
        return await run_blocking(
            lambda: builder.build_augmented_prompt(
                query,
                custom,
                mode=mode,
                active=active,
                line=line,
                selection=selection,
                pinned=pinned,
                excluded=excluded,
                **options,
            )
        )

    def set_context_builder(self, cb: ContextBuilder) -> None:
        self._context_builder = cb
        if self._current_plan and not self._owns_plan(self._current_plan):
            self._detach_plan()
        # Scan project files for @mention
        self.refresh_project_files()

    def set_event_bus(self, event_bus) -> None:
        """Wire the chat panel into the task lifecycle.

        Subscribes to ``task:changed`` so the chat panel automatically
        switches to the task's conversation (creating one if needed)
        and informs the context builder about the active task so the
        system prompt is scoped accordingly.
        """
        from polyglot_ai.core.task_manager import (
            EVT_TASK_CHANGED,
            get_task_manager,
        )

        self._event_bus = event_bus
        self._task_manager = get_task_manager()

        def _on_task_changed(task=None, **_):
            self._on_active_task_changed(task)

        event_bus.subscribe(EVT_TASK_CHANGED, _on_task_changed)

        # A model turned out not to be on the account, or one came back
        # after a successful check: rebuild the picker to match.
        from polyglot_ai.constants import EVT_AI_MODELS_CHANGED

        def _on_models_changed(**_):
            from polyglot_ai.core.async_utils import safe_task

            safe_task(self.populate_models(), name="populate_models")

        event_bus.subscribe(EVT_AI_MODELS_CHANGED, _on_models_changed)

    def _on_active_task_changed(self, task) -> None:
        """Switch the chat to the task's conversation and update the prompt.

        - If the task already has a ``chat_session_id`` we load that
          conversation.
        - If not, we leave the current conversation alone but bind the
          next-created conversation to the task (handled in
          ``_save_current_conversation``).
        - Either way we hand the task off to the context builder so the
          system prompt block at the top reflects the new task.
        """
        if self._context_builder is not None:
            try:
                self._context_builder.set_active_task(task)
            except Exception:
                logger.exception("chat_panel: failed to set active task on context builder")

        self._active_task = task
        if task is None:
            return

        session_id = getattr(task, "chat_session_id", None)
        if session_id:
            try:
                conv_id = int(session_id)
            except (TypeError, ValueError):
                logger.warning(
                    "chat_panel: task %s has non-integer chat_session_id %r",
                    getattr(task, "id", "?"),
                    session_id,
                )
                return

            # Guard: if the current conversation is ALREADY this task's
            # session, skip the reload. Otherwise we'd race with
            # ``_persist_conversation`` which calls update_active()
            # (fires task:changed) BEFORE it finishes inserting the new
            # messages, causing the UI to briefly reload an empty
            # conversation and drop the assistant reply the user just saw.
            if self._current_conversation is not None and self._current_conversation.id == conv_id:
                return

            from polyglot_ai.core.async_utils import safe_task

            safe_task(self._load_conversation(conv_id), name="task_conv_load")

    def refresh_project_files(self) -> None:
        """Scan project for files and feed to @mention popup (non-blocking)."""
        project_root = self._get_project_root()
        self._update_file_count()
        if project_root == self._files_root:
            return
        self._files_root = project_root
        self._input.set_project_files([])
        if not project_root:
            return

        from polyglot_ai.core.async_utils import safe_task

        safe_task(self._refresh_project_files_async(project_root), name="mention_scan")

    async def _refresh_project_files_async(self, project_root: str) -> None:
        """Scan project files in a background thread so the UI stays responsive."""
        import asyncio
        import os

        root = Path(project_root)
        skip_dirs = {
            ".git",
            ".venv",
            "venv",
            "node_modules",
            "__pycache__",
            ".mypy_cache",
            ".pytest_cache",
            "dist",
            "build",
            ".tox",
            ".eggs",
        }

        def _scan() -> list[str]:
            found: list[str] = []
            try:
                for dirpath, dirnames, filenames in os.walk(root):
                    dirnames[:] = [d for d in dirnames if d not in skip_dirs]
                    for f in filenames:
                        rel = os.path.relpath(os.path.join(dirpath, f), root)
                        found.append(rel)
                    if len(found) > 5000:
                        break
            except OSError:
                pass
            found.sort()
            return found

        files = await asyncio.to_thread(_scan)
        if self._get_project_root() == root:
            self._input.set_project_files(files)
            self._update_file_count()

    def set_tools(self, tools: list[dict], registry) -> None:
        self._tools = tools
        self._tool_registry = registry
        if self._current_plan and not self._owns_plan(self._current_plan):
            self._detach_plan()
        # A registry is created per project, so hand the new one the
        # current mode (and pick up the saved one on first wiring).
        self._load_agent_pref()
        self._apply_agent_mode_to_registry()
        # Make sure the bootstrap button reflects the registry state
        # the moment wiring completes (e.g. if the registry was re-
        # created on project open and was already active elsewhere).
        self._refresh_bootstrap_label()

    def _toggle_bootstrap_mode(self) -> None:
        """Turn the 15-minute bootstrap window on or off.

        No-op when no tool registry has been wired yet — the button
        should never be clickable before a project is open, but be
        defensive so a stray click doesn't crash the UI.
        """
        if self._tool_registry is None:
            return
        if self._tool_registry.is_bootstrap_active():
            self._tool_registry.disable_bootstrap_mode()
        else:
            self._tool_registry.enable_bootstrap_mode()
            self._bootstrap_timer.start()
        self._refresh_bootstrap_label()

    def _refresh_bootstrap_label(self) -> None:
        """Update button text/state. Stops its own timer on expiry."""
        if self._tool_registry is None or not self._tool_registry.is_bootstrap_active():
            self._bootstrap_btn.setText("  Bootstrap")
            self._bootstrap_btn.setIcon(chat_icons.make_unlock_icon())
            self._bootstrap_btn.setStyleSheet(self._chrome_button_style())
            if self._bootstrap_timer.isActive():
                self._bootstrap_timer.stop()
            return
        remaining = self._tool_registry.bootstrap_seconds_remaining()
        mins, secs = divmod(remaining, 60)
        self._bootstrap_btn.setText(f"  Bootstrap · {mins}:{secs:02d}")
        self._bootstrap_btn.setIcon(chat_icons.make_lock_icon())
        self._bootstrap_btn.setStyleSheet(
            f"QPushButton {{ font-size: {tc.FONT_SM}px; padding: 0 8px; "
            f"background: {tc.get('accent_warning')}; color: {tc.get('text_on_accent')}; "
            f"border: none; border-radius: {tc.RADIUS_SM}px; font-weight: 600; }}"
        )

    def prefill_input(self, text: str) -> None:
        """Public API: load text into the chat input box and focus it.

        Used by features like the test explorer's "Fix with AI" action
        to seed the chat with diagnostic context.
        """
        try:
            self._input.setPlainText(text)
            self._input.setFocus()
        except Exception:
            logger.exception("chat_panel: prefill_input failed")

    def refresh_mcp_tools(self, mcp_client) -> None:
        """Merge built-in tool defs with the MCP client's current tool list.

        Called when MCP servers connect/disconnect so the chat panel's
        tool snapshot stays in sync with reality. Without this, the
        sequential-thinking directive (and any other MCP tools) wouldn't
        become available until the next project-open.
        """
        if self._tool_registry is None:
            return
        builtin = self._tool_registry.get_tool_definitions()
        mcp_defs = mcp_client.get_tool_definitions() if mcp_client else []
        changed = builtin + mcp_defs != getattr(self, "_tools", None)
        self._tools = builtin + mcp_defs
        if changed and getattr(self, "_model_picker", None) is not None:
            # Anything started ahead was started with the old tools.
            self._get_ready_for(self._model_picker.current_id())
        logger.debug(
            "chat_panel: refreshed tool list (%d builtin + %d mcp)",
            len(builtin),
            len(mcp_defs),
        )

    def set_mcp_client(self, mcp_client) -> None:
        self._mcp_client = mcp_client

    @property
    def send_button(self) -> QPushButton:
        return self._send_btn

    def _open_project_from_menu(self) -> None:
        window = self.window()
        if hasattr(window, "_action_open_project"):
            window._action_open_project.trigger()

    def _open_mcp_from_menu(self) -> None:
        """Open Settings dialog directly on MCP Servers tab."""
        window = self.window()
        from polyglot_ai.ui.dialogs.settings_dialog import SettingsDialog

        # Get keyring and settings from the main window
        if hasattr(window, "db"):
            dialog = SettingsDialog(window._settings, window._keyring, window)
            if hasattr(window, "_mcp_client"):
                dialog.set_mcp_client(window._mcp_client)
            # Pre-select MCP tab (index 4)
            dialog._nav_list.setCurrentRow(4)
            if dialog.exec():
                # Re-register providers if keys changed
                if hasattr(window, "_on_settings_saved"):
                    window._on_settings_saved()
        else:
            # Fallback: just open settings normally
            if hasattr(window, "_action_settings"):
                window._action_settings.trigger()

    def _open_settings_from_menu(self) -> None:
        window = self.window()
        if hasattr(window, "_action_settings"):
            window._action_settings.trigger()

    def _open_terminal_from_menu(self) -> None:
        """Show and focus the integrated terminal panel."""
        window = self.window()
        if hasattr(window, "_action_toggle_terminal"):
            # Ensure terminal is visible
            if not window._action_toggle_terminal.isChecked():
                window._action_toggle_terminal.toggle()
        if hasattr(window, "terminal_panel"):
            window.terminal_panel.setFocus()
