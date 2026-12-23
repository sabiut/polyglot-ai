"""Slash-command handler for the chat panel.

Extracted from ``chat_panel.py``. Every ``/cmd`` the user can type in
the chat input is dispatched through :func:`handle_slash_command`.

The handler takes the panel as its first argument so it can reach
whatever state the command needs (model combo, conversation, MCP
client, etc.) without hard-wiring any particular couplings into a
subclass hierarchy. Adding a new slash command is a matter of adding
a branch below and an entry in ``SLASH_COMMANDS``, which is what
``/help`` and the list shown when ``/`` is typed are made from.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from polyglot_ai.ui.panels.chat_panel import ChatPanel

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SlashCommand:
    """One ``/command``: what the list under the input and ``/help`` say about it."""

    name: str
    #: What may follow the command, as shown to the user; empty when nothing does.
    arguments: str
    summary: str

    @property
    def usage(self) -> str:
        return f"/{self.name} {self.arguments}".rstrip()


#: Every command, in the order they are offered: the ones that start
#: work first, the ones about the session after. Typing ``/`` and
#: pressing Enter must never clear a conversation, so ``/clear`` is not
#: the first match for anything shorter than ``/cl``.
SLASH_COMMANDS: tuple[SlashCommand, ...] = (
    SlashCommand("review", "[branch]", "Review code changes"),
    SlashCommand("fix", "[issue]", "Fix an error or failing test"),
    SlashCommand("test", "[command]", "Run tests and fix failures"),
    SlashCommand("explain", "[target]", "Explain code or project"),
    SlashCommand("commit", "[message]", "Stage and commit changes"),
    SlashCommand("git", "[command]", "Run a git command"),
    SlashCommand(
        "loop",
        "<task> [--builder M] [--reviewer M] [--rounds N]",
        "One model builds, another reviews, until approved",
    ),
    SlashCommand(
        "audit",
        "[what to look at]",
        "One model audits the code as it is; you choose what the other fixes",
    ),
    SlashCommand(
        "pr",
        "[number, link or list] [--depth D]",
        "Two models review a pull request; you choose what to say",
    ),
    SlashCommand("workflow", "[name] [--key value]", "Run a multi-step workflow"),
    SlashCommand("model", "[name]", "Show or switch model"),
    SlashCommand("agent", "[on|off]", "Show or switch Agent mode"),
    SlashCommand("status", "", "Show session info"),
    SlashCommand("new", "", "Start new conversation"),
    SlashCommand("clear", "", "Clear conversation"),
    SlashCommand("help", "", "Show this help"),
)

#: Text shown by ``/help``: the same catalogue the list under the input shows.
HELP_TEXT = "**Available commands:**\n" + "\n".join(
    f"• `{command.usage}` — {command.summary}" for command in SLASH_COMMANDS
)


def handle_slash_command(panel: "ChatPanel", text: str) -> bool:
    """Dispatch a ``/command`` typed in the chat input.

    Returns ``True`` if the command was handled (and the input should
    be cleared) or ``False`` to let the original text fall through as
    a regular chat message (e.g. typing ``/wat`` that isn't a real
    command should still be sendable).
    """
    parts = text.split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1] if len(parts) > 1 else ""

    if cmd == "/clear":
        panel._clear_messages()
        panel._current_conversation = None
        panel._add_system_message("Conversation cleared.")
        return True

    if cmd == "/new":
        panel._new_conversation()
        return True

    if cmd == "/model":
        picker = panel._model_picker
        if arg:
            # Same matching as the picker's search box: every word typed
            # must appear in the model's name, id or provider.
            match = picker.find(arg)
            if match and picker.select(match, by_user=True):
                option = picker.current_option()
                panel._add_system_message(
                    f"Switched to model: {picker.current_name()} ({option.provider_label})"
                )
            else:
                panel._add_system_message(
                    f"Model '{arg}' not found. Press Ctrl+Alt+M to browse the list."
                )
        else:
            _, display = panel._get_selected_model()
            panel._add_system_message(
                f"Current model: {display}. Press Ctrl+Alt+M to switch, "
                "or type /model followed by part of a name."
            )
        return True

    if cmd == "/agent":
        choice = arg.strip().lower()
        if choice in ("on", "off"):
            panel.set_agent_mode(choice == "on")
        elif choice:
            panel._add_system_message("Use `/agent on` or `/agent off`.")
            return True
        if panel.agent_mode():
            panel._add_system_message(
                "Agent mode is on. The AI edits project files and runs tests, linters "
                "and builds without asking; deleting, committing, installing and anything "
                "outside the project still ask. Its edits are listed in the Changes tab."
            )
        else:
            panel._add_system_message(
                "Agent mode is off. The AI asks before every file edit and command. "
                "Type `/agent on` to let it work through a task on its own."
            )
        return True

    if cmd == "/review":
        panel._run_code_review(arg)
        return True

    if cmd == "/status":
        project_root = panel._get_project_root()
        provider_count = (
            len(panel._provider_manager.get_all_providers()) if panel._provider_manager else 0
        )
        msg_count = len(panel._current_conversation.messages) if panel._current_conversation else 0
        mcp_servers = panel._mcp_client.connected_servers if panel._mcp_client else []
        mcp_tools = len(panel._mcp_client.available_tools) if panel._mcp_client else 0
        panel._add_system_message(
            f"**Project:** {project_root or 'None'}\n"
            f"**Providers:** {provider_count} active\n"
            f"**Messages:** {msg_count} in current conversation\n"
            f"**MCP Servers:** {len(mcp_servers)} connected ({mcp_tools} tools)"
        )
        return True

    if cmd == "/fix":
        issue = arg or "the last error or failing test"
        panel._inject_ai_prompt(
            f"Please analyze and fix: {issue}. Read the relevant files, "
            "identify the problem, and propose a fix."
        )
        return True

    if cmd == "/test":
        test_cmd = arg or ""
        if test_cmd:
            panel._inject_ai_prompt(
                f"Run this test command: `{test_cmd}`. If it fails, analyze "
                "the output and fix the issues."
            )
        else:
            panel._inject_ai_prompt(
                "Detect the test framework for this project (pytest, jest, go test, etc.), "
                "run the tests, and if any fail, analyze the output and propose fixes."
            )
        return True

    if cmd == "/explain":
        target = arg or "the current project"
        panel._inject_ai_prompt(
            f"Explain {target} clearly and concisely. Include purpose, "
            "key components, and how they fit together."
        )
        return True

    if cmd == "/commit":
        msg = arg or ""
        if msg:
            panel._inject_ai_prompt(f'Stage all changes and commit with message: "{msg}"')
        else:
            panel._inject_ai_prompt(
                "Look at the current git diff, generate a clear conventional "
                "commit message, then stage and commit the changes. Show me "
                "the message before committing."
            )
        return True

    if cmd == "/git":
        if arg:
            panel._inject_ai_prompt(f"Run `git {arg}` and show me the output.")
        else:
            panel._inject_ai_prompt(
                "Show me the current git status including branch, staged/unstaged "
                "changes, and recent commits."
            )
        return True

    if cmd in ("/loop", "/audit"):
        from polyglot_ai.ui.panels.chat_review_loop import AUDIT_TASK, parse_loop_command

        if cmd == "/loop" and not arg.strip():
            panel._open_loop_setup()
            return True
        task, overrides = parse_loop_command(arg)
        if cmd == "/audit":
            task = task or AUDIT_TASK
            overrides["audit"] = True
        panel._start_loop_from_input(task, text, overrides)
        return True

    if cmd == "/pr":
        from polyglot_ai.ui.panels.chat_pr_review import handle_pr_command

        handle_pr_command(panel, arg)
        return True

    if cmd == "/workflow":
        from polyglot_ai.ui.panels.chat_workflows import handle_workflow_command

        handle_workflow_command(panel, arg)
        return True

    if cmd == "/help":
        panel._add_system_message(HELP_TEXT)
        return True

    # Unknown /slash — let the caller send it as a regular message.
    return False
