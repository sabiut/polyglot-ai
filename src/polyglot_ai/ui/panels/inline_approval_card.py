"""Inline tool-approval card rendered directly in the chat stream.

A framed card with a coloured edge so a pending decision stands out
from the surrounding transcript: what the AI wants to do (title), the
exact command or path (monospace), a one-line hint, and the
Details… / Reject / Approve buttons. Dangerous shell commands get a
warning edge and hint.

After the decision the buttons and hint collapse away and the card
becomes a compact record — "Approved" / "Rejected" with the same
detail line — so the transcript still shows what happened.
"""

from __future__ import annotations

import json
import logging

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.ui import theme_colors as tc

logger = logging.getLogger(__name__)


def _where(args: dict, name_key: str) -> str:
    """``namespace/name`` plus `` (context …)`` for Kubernetes targets."""
    ns = args.get("namespace") or "default"
    text = f"{ns}/{args.get(name_key, '')}"
    if args.get("context"):
        text += f"  (context {args['context']})"
    return text


# Per-tool wording: (kind badge, title, detail). ``detail`` is the exact
# command / SQL / manifest / path shown in monospace under the title.
# Every approval-gated tool needs an entry: a card that says only
# "Run db_execute" asks the user to approve SQL they can't see.
def _describe(tool_name: str, args: dict) -> tuple[str, str, str]:
    path = args.get("path", "")
    if tool_name == "file_write":
        return "FILE", "Write file", path
    if tool_name == "file_patch":
        return "FILE", "Patch file", path
    if tool_name == "file_delete":
        return "FILE", "Delete file", path
    if tool_name == "dir_create":
        return "FILE", "Create directory", path
    if tool_name == "dir_delete":
        recursive = args.get("recursive", False)
        return "FILE", "Delete directory (recursive)" if recursive else "Delete directory", path
    if tool_name == "shell_exec":
        command = args.get("command", "")
        if args.get("workdir"):
            command = f"Working directory: {args['workdir']}\nCommand: {command}"
        return "SHELL", "Run command", command
    if tool_name == "git_commit":
        return "GIT", "Commit", args.get("message", "")
    if tool_name == "aws_cli":
        # With the profile and region: the same command against another
        # account is a different thing to approve.
        from polyglot_ai.core.ai.tools.aws_tools import display_command

        return "AWS", "Run AWS command", display_command(args)
    if tool_name == "panel_read":
        return "PANEL", "Share panel contents with AI", args.get("panel", "")
    if tool_name == "db_query":
        return "SQL", f"Query {args.get('connection', 'database')}", args.get("sql", "")
    if tool_name == "db_execute":
        return "SQL", f"Run SQL on {args.get('connection', 'database')}", args.get("sql", "")
    if tool_name == "k8s_apply":
        title = "Apply manifest"
        if args.get("context"):
            title += f" (context {args['context']})"
        if args.get("file"):
            return "K8S", f"{title} from file", args["file"]
        return "K8S", title, args.get("yaml", "")
    if tool_name == "k8s_delete_pod":
        return "K8S", "Delete pod", _where(args, "pod")
    if tool_name == "k8s_restart_deployment":
        return "K8S", "Restart deployment", _where(args, "deployment")
    if tool_name == "k8s_scale_deployment":
        return (
            "K8S",
            f"Scale deployment to {args.get('replicas', '?')} replicas",
            _where(args, "deployment"),
        )
    if tool_name == "docker_remove":
        what = "image" if args.get("is_image") else "container"
        force = " (force)" if args.get("force") else ""
        return "DOCKER", f"Remove {what}{force}", args.get("name", "")
    if tool_name in ("docker_restart", "docker_stop", "docker_start"):
        verb = tool_name.split("_", 1)[1].capitalize()
        return "DOCKER", f"{verb} container", args.get("container", "")
    if tool_name == "arduino_upload":
        target = args.get("port") or args.get("drive") or "board"
        return "ARDUINO", "Upload to board", f"{args.get('fqbn', '')} on {target}".strip()
    if tool_name == "arduino_compile":
        return "ARDUINO", "Compile sketch", args.get("fqbn", "")
    if tool_name == "arduino_load_starter":
        return (
            "ARDUINO",
            "Load starter project",
            f"{args.get('slug', '')} into {args.get('target_dir', '')}",
        )
    if tool_name == "arduino_create_blank":
        return (
            "ARDUINO",
            "Create project",
            f"{args.get('name', '')} ({args.get('language', '')}) in {args.get('target_dir', '')}",
        )
    # Anything else (MCP tools included): show the arguments themselves,
    # so e.g. a fetch call's URL is visible before approving.
    detail = json.dumps(args, ensure_ascii=False) if args else ""
    return "TOOL", f"Run {tool_name}", detail


def approval_summary(tool_name: str, arguments: str) -> str:
    """Only a built-in action label may appear on the lock screen.

    Even a title can contain free text such as a connection URI or cluster
    context. Keep all arguments and external tool names on the in-app card.
    """
    kind, title, _ = _describe(tool_name, {})
    if kind == "TOOL":
        return "Run external tool"
    if kind == "SQL":
        return "Query database" if tool_name == "db_query" else "Run SQL"
    return title


# Only literal invocations. Never put arbitrary model-supplied arguments,
# paths, credentials or shell syntax on a desktop or lock screen.
_NOTIFICATION_COMMANDS = frozenset(
    {
        "make test",
        "npm test",
        "cargo test",
        "go test ./...",
        "pytest",
        "pytest -q",
        "python -m pytest",
        "python -m pytest -q",
    }
)


def desktop_candidate(tool_name: str, arguments: str) -> tuple[str, str]:
    """Return an exact candidate or the reason it must stay in the app."""
    from polyglot_ai.core.notifications import ALLOWED_COMMAND_CHARS, clean_allowed_commands
    from polyglot_ai.core.security import scan_content_for_secrets
    import re

    if tool_name != "shell_exec":
        return "", "Only shell commands can be approved from a notification."
    try:
        args = json.loads(arguments)
    except (ValueError, TypeError):
        args = None
    if not isinstance(args, dict) or not isinstance(args.get("command"), str):
        return "", "The command could not be read."
    if args.keys() - {"command", "workdir", "timeout"}:
        return "", "Additional execution options require in-app approval."
    if args.get("workdir") not in (None, ""):
        return "", "Desktop approval requires the project root. A working directory was specified."
    command = args["command"]
    if len(command) > ALLOWED_COMMAND_CHARS:
        return "", f"Desktop commands are limited to {ALLOWED_COMMAND_CHARS} characters."
    if clean_allowed_commands([command]) != (command,):
        return "", "Desktop approval requires one line with single spaces and no hidden characters."
    if scan_content_for_secrets(command) or re.search(
        r"(?i)--?(?:password|token|secret|api-key)(?:=|\s)", command
    ):
        return "", "This command may contain credentials. Review it here."
    return command, ""


def allow_from_notification(tool_name: str, arguments: str, extra=()) -> str:
    """Only explicitly listed, exact project-root invocations can be answered."""
    from polyglot_ai.core.notifications import clean_allowed_commands

    command, _ = desktop_candidate(tool_name, arguments)
    if command in _NOTIFICATION_COMMANDS or command in clean_allowed_commands(extra):
        return command
    return ""


#: Zero-width and bidirectional-override characters: invisible, but they
#: can make text read differently from what actually runs.
_INVISIBLE = frozenset("​‌‍⁠﻿‪‫‬‭‮⁦⁧⁨⁩")


def _visible(text: str) -> str:
    """Show the detail exactly, with hidden characters made visible.

    The old card collapsed whitespace and cut the text at 160 characters,
    so the tail of a long command (``pip install a b c … evil-pkg``) or a
    second line was simply not shown. Control characters (ANSI escapes,
    carriage returns) and invisible Unicode are rendered as escapes so
    they can't disguise what will run.
    """
    out = []
    for ch in text:
        code = ord(ch)
        if ch in "\n\t":
            out.append(ch)
        elif code < 32 or code == 127 or 0x80 <= code < 0xA0:
            out.append(f"\\x{code:02x}")
        elif ch in _INVISIBLE:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    return "".join(out)


#: Shell commands that only read, so the card can stay calm. Anything
#: else gets the warning colour: the sandbox already blocks pipes and
#: redirection, but ``bash``, ``curl``, ``ssh`` or an installer can do
#: plenty on their own, and a denylist could never name them all.
_ROUTINE_COMMANDS = frozenset(
    {
        "ls",
        "cat",
        "head",
        "tail",
        "grep",
        "egrep",
        "rg",
        "wc",
        "pwd",
        "echo",
        "which",
        "file",
        "stat",
        "du",
        "df",
        "tree",
        "sort",
        "uniq",
        "cut",
        "diff",
        "date",
        "whoami",
        "uname",
        "basename",
        "dirname",
        "realpath",
        "find",
    }
)
_ROUTINE_GIT = frozenset({"status", "diff", "log", "show", "rev-parse", "ls-files", "blame"})
_FIND_ACTIONS = frozenset({"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fls"})

#: Non-shell tools whose approval card gets the warning colour.
_RISKY_TOOLS = frozenset(
    {
        "file_delete",
        "dir_delete",
        "db_execute",
        "k8s_apply",
        "k8s_delete_pod",
        "k8s_scale_deployment",
        "docker_remove",
        "arduino_upload",
    }
)


def _shell_is_routine(command: str) -> bool:
    import shlex
    from pathlib import Path

    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    if not parts or any(ch in command for ch in "\n\r"):
        return False
    base = Path(parts[0]).name
    if base == "git":
        return len(parts) > 1 and parts[1] in _ROUTINE_GIT
    if base == "find":
        return not any(p in _FIND_ACTIONS for p in parts)
    return base in _ROUTINE_COMMANDS


def _is_risky(tool_name: str, args: dict) -> bool:
    if tool_name == "shell_exec":
        return not _shell_is_routine(str(args.get("command") or ""))
    if tool_name == "aws_cli":
        from polyglot_ai.core import aws_cli

        return aws_cli.classify(str(args.get("command") or "")) == "destructive"
    return tool_name in _RISKY_TOOLS


class InlineApprovalCard(QFrame):
    """An inline approval card that lives in the chat stream."""

    #: Emitted exactly once with the user's decision (True=approve).
    decided = pyqtSignal(bool)

    def __init__(
        self,
        tool_name: str,
        arguments: str,
        current_content: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        # Kept for the Details… escalation — the rich ApprovalDialog
        # renders a side-by-side diff / full command preview from it.
        self._tool_name = tool_name
        self._arguments = arguments
        self._current_content = current_content
        self._decided_already = False

        try:
            args: dict = json.loads(arguments) if arguments else {}
        except json.JSONDecodeError:
            args = {"raw": arguments}

        kind, title, detail = _describe(tool_name, args)

        # Anything that isn't a routine read gets a warning edge, title
        # and hint so the risk is visible at a glance before the user clicks.
        self._dangerous = _is_risky(tool_name, args)

        self.setObjectName("approvalCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._apply_frame(tc.get("accent_warning") if self._dangerous else tc.get("accent_primary"))

        self._desktop_note = None
        self._trust_btn = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 8, 10, 8)
        outer.setSpacing(4)

        # ── Header: badge + title ──
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)

        badge = QLabel(kind)
        badge.setStyleSheet(
            f"color: {tc.get('text_tertiary')}; background: {tc.get('bg_surface_overlay')}; "
            f"border: 1px solid {tc.get('border_secondary')}; border-radius: 3px; "
            f"padding: 0 5px; font-size: {tc.FONT_XS}px; font-weight: 700; letter-spacing: 0.5px;"
        )
        head.addWidget(badge)

        title_colour = tc.get("accent_warning") if self._dangerous else tc.get("text_heading")
        self._label = QLabel(title)
        self._label.setStyleSheet(
            f"color: {title_colour}; font-size: {tc.FONT_MD}px; font-weight: 600; "
            "background: transparent;"
        )
        # The chat has no sideways scrolling, so the card must fit a
        # narrow chat: the title and the hint wrap, and only the buttons
        # set how narrow the card can get.
        self._label.setWordWrap(True)
        self._label.setMinimumWidth(0)
        head.addWidget(self._label, 1)
        outer.addLayout(head)

        # ── Detail: the exact command / SQL / path, never shortened ──
        shown = _visible(detail)
        self._detail = QLabel(shown)
        self._detail.setTextFormat(Qt.TextFormat.PlainText)
        self._detail.setStyleSheet(
            f"color: {tc.get('text_primary')}; background: {tc.get('bg_inline_code')}; "
            f"border-radius: 3px; padding: 3px 6px; font-size: {tc.FONT_SM}px; "
            "font-family: 'JetBrains Mono', 'Fira Code', monospace;"
        )
        self._detail.setWordWrap(True)
        self._detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        # ── Footer: hint + buttons ──
        foot = QHBoxLayout()
        foot.setContentsMargins(0, 2, 0, 0)
        foot.setSpacing(6)

        hint_text = (
            "Potentially destructive — review before approving."
            if self._dangerous
            else "Needs your approval."
        )
        self._hint = QLabel(hint_text)
        self._hint.setStyleSheet(
            f"color: {tc.get('accent_warning') if self._dangerous else tc.get('text_muted')}; "
            f"font-size: {tc.FONT_XS}px; background: transparent;"
        )
        self._hint.setWordWrap(True)
        self._hint.setMinimumWidth(0)
        foot.addWidget(self._hint, 1)

        btn_style = (
            "QPushButton {{ background: {bg}; color: {fg}; border: 1px solid {border}; "
            f"border-radius: 4px; padding: 3px 12px; font-size: {tc.FONT_SM}px; "
            "font-weight: 600; }}"
            "QPushButton:hover {{ background: {hover}; }}"
        )

        self._details_btn = QPushButton("Details…")
        self._details_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._details_btn.setToolTip("Preview the full change before deciding")
        self._details_btn.setStyleSheet(
            btn_style.format(
                bg="transparent",
                fg=tc.get("text_secondary"),
                border=tc.get("border_input"),
                hover=tc.get("bg_hover"),
            )
        )
        self._details_btn.clicked.connect(self._show_details)
        foot.addWidget(self._details_btn)

        self._reject_btn = QPushButton("Reject")
        self._reject_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reject_btn.setStyleSheet(
            btn_style.format(
                bg="transparent",
                fg=tc.get("accent_error"),
                border=tc.get("border_feedback_neg"),
                hover=tc.get("bg_feedback_neg"),
            )
        )
        self._reject_btn.clicked.connect(lambda: self._finalise(False))
        foot.addWidget(self._reject_btn)

        self._approve_btn = QPushButton("Approve")
        self._approve_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._approve_btn.setDefault(True)
        self._approve_btn.setStyleSheet(
            btn_style.format(
                bg=tc.get("accent_primary"),
                fg=tc.get("text_on_accent"),
                border=tc.get("accent_primary"),
                hover=tc.get("accent_primary_hover"),
            )
        )
        self._approve_btn.clicked.connect(lambda: self._finalise(True))
        foot.addWidget(self._approve_btn)
        outer.addLayout(foot)
        # Compare Qt's actual minimum widths (including styled fonts and
        # padding). The detail must never make the card wider than its controls.
        # QScrollArea only shows scroll bars when the viewport needs them.
        self._detail_scroll = None
        self._detail.ensurePolished()
        long_text = shown.count("\n") >= 6 or len(shown) > 600
        if long_text or self._detail.minimumSizeHint().width() > foot.minimumSize().width():
            from PyQt6.QtWidgets import QScrollArea

            self._detail_scroll = QScrollArea()
            self._detail_scroll.setWidgetResizable(True)
            self._detail_scroll.setFrameShape(QFrame.Shape.NoFrame)
            self._detail_scroll.setFixedHeight(180 if long_text else 76)
            self._detail_scroll.setWidget(self._detail)
            outer.insertWidget(1, self._detail_scroll)
        else:
            self._detail.setVisible(bool(detail))
            outer.insertWidget(1, self._detail)

    def desktop_note(self, reason: str, add=None) -> None:
        """Keep the risk warning and the one-time decision separate from settings."""
        if self._decided_already:
            return
        if self._desktop_note is None:
            note = self._desktop_note = QLabel()
            note.setTextFormat(Qt.TextFormat.PlainText)
            note.setWordWrap(True)
            note.setMinimumWidth(0)
            note.setStyleSheet(f"color: {tc.get('text_secondary')}; font-size: {tc.FONT_SM}px;")
            self.layout().insertWidget(2, note)
        self._desktop_note.setText(reason)
        if self._trust_btn:
            self._trust_btn.hide()
        if add:
            button = self._trust_btn = QPushButton("Add to project list…")
            button.setToolTip(
                "Offer Allow once for this exact command in future desktop notifications."
            )
            button.clicked.connect(add)
            self.layout().insertWidget(3, button, 0, Qt.AlignmentFlag.AlignLeft)

    def confirm_desktop_command(self, root, command, save):
        from PyQt6.QtWidgets import QMessageBox

        if self._decided_already:
            return
        box = QMessageBox(self)
        box.setWindowTitle("Add to project list?")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(f"Offer Allow once for this exact command?\n\n{command}\n\nProject: {root}")
        box.setInformativeText(
            "The command may appear on the lock screen. Only add commands you trust. This request will still need your decision."
        )
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.finished.connect(
            lambda result: (
                save()
                if result == QMessageBox.StandardButton.Yes and not self._decided_already
                else None
            )
        )
        box.open()

    def _apply_frame(self, edge_colour: str, *, muted: bool = False) -> None:
        bg = tc.get("bg_surface") if muted else tc.get("bg_card")
        self.setStyleSheet(
            f"#approvalCard {{ background: {bg}; border: 1px solid {tc.get('border_card')}; "
            f"border-left: 3px solid {edge_colour}; border-radius: 6px; }}"
        )

    # ── Decision plumbing ──────────────────────────────────────────

    def _show_details(self) -> None:
        """Escalate to the rich ApprovalDialog (diff / command preview).

        The dialog's Approve/Reject buttons resolve this card too;
        merely closing the preview leaves the card pending.
        """
        if self._decided_already:
            return
        from polyglot_ai.ui.dialogs.approval_dialog import ApprovalDialog

        dlg = ApprovalDialog(self._tool_name, self._arguments, self._current_content, self.window())
        dlg.exec()
        if dlg.explicitly_decided:
            self._finalise(dlg.approved)

    def _finalise(self, approved: bool) -> None:
        """Collapse to a compact decision record."""
        if self._decided_already:
            return
        self._decided_already = True
        self._approve_btn.hide()
        self._reject_btn.hide()
        self._details_btn.hide()
        self._hint.hide()
        if self._desktop_note:
            self._desktop_note.hide()
        if self._trust_btn:
            self._trust_btn.hide()
        colour = tc.get("accent_success_muted") if approved else tc.get("accent_error")
        mark = "✓" if approved else "✗"
        word = "Approved" if approved else "Rejected"
        self._label.setText(f"{mark} {word} — {self._label.text()}")
        self._label.setStyleSheet(
            f"color: {colour}; font-size: {tc.FONT_MD}px; font-weight: 600; "
            "background: transparent;"
        )
        self._apply_frame(colour, muted=True)
        self.decided.emit(approved)

    def force_decision(self, approved: bool) -> None:
        """Programmatically resolve the card (e.g. on conversation switch)."""
        self._finalise(approved)
