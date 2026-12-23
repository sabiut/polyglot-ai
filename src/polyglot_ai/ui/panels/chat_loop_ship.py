"""An approved review loop's last step: the reviewed work into Git, on the user's say-so.

After approval the chat shows what the repository looks like and the
routes that fit it: commit, commit and push, a pull request, or a new
branch and a pull request when the project takes changes that way. A
route runs only after a confirmation that lists its steps, with the
builder's draft message to edit. Only the files the loop changed are
committed, and only while they still match what the reviewer approved.
After a commit on the default branch, **Release…** hands the release to
the builder when the project says how it releases.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
from pathlib import Path
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from PyQt6.QtWidgets import QDialog

from polyglot_ai.core.review import loop_ship as ship
from polyglot_ai.core.review.loop import LoopState, Stop, checks_summary
from polyglot_ai.ui.panels.chat_ship_dialog import ShipDialog

if TYPE_CHECKING:
    from polyglot_ai.ui.panels.chat_panel import ChatPanel

logger = logging.getLogger(__name__)

MODE_KEY = "review_loop.ship"


def mode_key(panel: "ChatPanel") -> str | None:
    project_root = getattr(panel, "_get_project_root", None)
    root = project_root() if callable(project_root) else None
    if not root:
        return None
    return MODE_KEY + "." + panel._context_key(root).split(".")[-1]


def project_mode(panel: "ChatPanel") -> str | None:
    key = mode_key(panel)
    value = panel._setting(key) if key else None
    return value if value in (ship.SOLO, ship.TEAM) else None


def set_project_mode(panel: "ChatPanel", mode: str | None) -> None:
    key = mode_key(panel)
    if key:
        panel._save_setting(key, mode)


def _names(panel: "ChatPanel", state: LoopState) -> dict[str, str]:
    from polyglot_ai.ui.panels.chat_review_loop import model_name

    return {i: model_name(panel, i) for i in (state.builder_id, state.reviewer_id) if i}


def _current(panel: "ChatPanel", state: LoopState, conversation) -> bool:
    """Still the conversation, and the loop, the card was made for."""
    from polyglot_ai.ui.panels.chat_review_loop import matches_project

    return (
        conversation is not None
        and panel._current_conversation is conversation
        and state.stop == Stop.APPROVED
        and matches_project(panel, state)
        and panel._saved_loop is state
        and not panel._loop_running
    )


async def _save(panel: "ChatPanel", state: LoopState, conversation) -> None:
    if not panel._db or conversation is None or not conversation.id:
        return
    try:
        await panel._db.set_review_loop(conversation.id, state.to_json())
    except Exception:
        logger.exception("review loop: could not save what was committed")


def draft_of(state: LoopState) -> ship.Draft:
    draft = ship.Draft.from_dict(state.draft)
    # Old fallback drafts included the complete task, including attached files.
    return draft if draft and draft.by_builder else ship.fallback_draft(state)


def committable(state: LoopState) -> list[str]:
    """The approved paths a commit takes: never one the reviewer couldn't read."""
    hidden = set(ship.withheld(state.approved))
    return sorted(p for p in state.approved if p not in hidden)


# ── The card ────────────────────────────────────────────────────────


def offer(panel: "ChatPanel", state: LoopState) -> None:
    """After approval (or on reopening an approved loop): what can be done next."""
    from polyglot_ai.core.async_utils import safe_task

    if state.stop != Stop.APPROVED:
        return
    if state.shipped.get("commit") or not state.approved:
        # Done already (Release is offered once, right after the commit), or
        # approved before the loop recorded what the reviewer saw.
        return
    safe_task(show_card(panel, state), name="review_loop_ship_card")


async def show_card(panel: "ChatPanel", state: LoopState, mode: str | None = None) -> None:
    """The routes for this repository. ``mode`` overrides the saved answer, which is
    written asynchronously and may not read back at once."""
    from polyglot_ai.ui.panels.chat_review_loop import _add_actions

    conversation = panel._current_conversation
    if not _current(panel, state, conversation) or state.shipped.get("commit"):
        return
    root = Path(panel._get_project_root()).resolve()

    async def still_current(facts=None):
        if not _current(panel, state, conversation):
            return False
        if state.pr_checkout:
            from polyglot_ai.core.review.pr.workspace import checkout_problem

            problem = await asyncio.to_thread(
                checkout_problem, root, state.pr_checkout, facts=facts
            )
            if not _current(panel, state, conversation):
                return False
            if problem:
                panel._add_system_message(problem)
                return False
        return True

    facts = await asyncio.to_thread(ship.read_facts, root)
    if not await still_current(facts):
        return
    pr = None
    if state.pr_checkout and state.pr_url:
        pr = (int(state.pr_url.rsplit("/", 1)[1]), state.pr_url)
    elif (
        facts.gh
        and facts.remote
        and facts.branch
        and not facts.on_default
        # A legacy binding has no provider. Only try gh on a known GitHub host.
        and (not state.pr_checkout or state.pr_checkout["remote"].lower().startswith("github.com/"))
    ):
        pr = await asyncio.to_thread(ship.open_pr, root, facts.branch)
        # The hosting CLI may take long enough for a checkout change.
        if not await still_current():
            return
    mode = mode or project_mode(panel)
    keys, why = ship.routes(facts, mode, pr)
    if state.pr_checkout and not why:
        from polyglot_ai.core.review.pr.workspace import push_problem

        problem = await asyncio.to_thread(push_problem, state.pr_checkout, state.pr_url)
        if not await still_current():
            return
        if problem:
            panel._add_system_message(problem + " You can still commit locally.")
            keys, pr = [ship.COMMIT], None
    if why:
        panel._add_system_message(f"**Not committed** · {why}")
        return
    files = len(committable(state))
    if not files:
        panel._add_system_message(
            "**Not committed** · the reviewer couldn't read the files the loop changed "
            "(they look like secrets), so the chat won't commit them. Check them, then "
            "commit from **Source Control**."
        )
        return
    if facts.on_default and facts.remote and mode is None:
        project = state.project_name or "this project"
        panel._add_system_message(
            f"**How does {project} take changes on {facts.default}?** The chat remembers "
            "your answer for this project. You can change it in **Loop**."
        )

        def choose(chosen: str) -> bool:
            if not _current(panel, state, conversation) or panel._workflow_running:
                return False
            set_project_mode(panel, chosen)
            from polyglot_ai.core.async_utils import safe_task

            safe_task(show_card(panel, state, chosen), name="review_loop_ship_card")
            return True

        _add_actions(
            panel,
            [
                (f"Straight to {facts.default}: I work alone", lambda: choose(ship.SOLO)),
                ("Through pull requests: a team", lambda: choose(ship.TEAM)),
            ],
        )
        return
    where = f"`{facts.branch}`" + (" (the default branch)" if facts.on_default else "")
    lines = [
        f"**Ready to commit** · {files} file{'s' if files != 1 else ''} the loop changed, "
        f"on {where}. Nothing is committed until you confirm."
    ]
    if pr:
        lines.append(f"This branch has {ship.request_name(pr)}: {pr[1]}")
    if facts.behind:
        lines.append(
            f"{facts.upstream} has {facts.behind} commit{'s' if facts.behind != 1 else ''} "
            "this copy doesn't, so a push will be refused until you pull."
        )
    if facts.on_default and mode == ship.TEAM:
        lines.append(
            "Changes to this project go through pull requests, so they go on a new branch."
        )
    panel._add_system_message("\n\n".join(lines))
    _add_actions(
        panel,
        [
            (
                ship.label(key, pr),
                lambda key=key: start(panel, state, key, facts, pr, conversation=conversation),
            )
            for key in keys
        ],
    )


# ── Confirmation ────────────────────────────────────────────────────


@dataclass
class Plan:
    message: str
    branch: str = ""
    pr_title: str = ""
    pr_body: str = ""


def _notes(panel: "ChatPanel", state: LoopState, root, paths: list[str]) -> list[str]:
    notes = []
    if state.scoped_approval:
        notes.append(
            f"Only the selected scope passed. The reviewer still requested changes for declined findings {state.rounds[-1].declined_only}."
        )
    for finding in state.by_status("accepted"):
        notes.append(
            f"You accepted a security risk: {finding.title} in {finding.file}. "
            f"Your reason: {finding.accepted}"
        )
    if state.security.get("scan_error"):
        notes.append(
            "You continued without the secret scan, so nobody looked for passwords or keys: "
            + state.security["scan_error"]
        )
    if not state.config.from_commit:
        earlier = sorted(set(paths) & set(state.preexisting_paths))
        if earlier:
            notes.append(
                "Already changed before the loop started, so the commit includes those earlier "
                "edits, which the reviewer saw only as context: " + ", ".join(earlier)
            )
    hidden = ship.withheld(state.approved)
    if hidden:
        notes.append("Not committed, because the reviewer couldn't read them: " + ", ".join(hidden))
    others = [p for p in ship.uncommitted(root) if p not in set(state.approved)]
    if others:
        count = len(others)
        notes.append(
            f"Left out: {count} other uncommitted file{'s' if count != 1 else ''} "
            "the loop didn't change."
        )
    return notes


def confirm(
    panel: "ChatPanel",
    route: str,
    steps: list[str],
    files: list[str],
    notes: list[str],
    draft: ship.Draft,
    *,
    branch: str = "",
    pr_body: str = "",
    existing: bool = False,
) -> Plan | None:
    """Ask before doing anything; the edited message (and branch and PR text), or None."""
    with_pr = route in (ship.COMMIT_PR, ship.BRANCH_PR)
    dialog = ShipDialog(
        panel,
        ship.label(route),
        steps,
        [] if existing else files,
        notes,
        message=None if existing else draft.message,
        branch=branch if route == ship.BRANCH_PR else None,
        pr_title=(draft.pr_title or draft.subject) if with_pr else None,
        pr_body=pr_body,
    )
    try:
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return Plan(
            message=dialog.message_edit.toPlainText().strip() if dialog.message_edit else "",
            branch=dialog.branch_edit.text().strip() if dialog.branch_edit else "",
            pr_title=dialog.title_edit.text().strip() if dialog.title_edit else "",
            pr_body=dialog.body_edit.toPlainText().strip() if dialog.body_edit else "",
        )
    finally:
        dialog.deleteLater()


def pr_body(panel: "ChatPanel", state: LoopState, draft: ship.Draft) -> str:
    body = draft.pr_body.strip() if draft.by_builder else ""
    if not body:
        body = ship.fallback_draft(state).pr_body
    summary_only = not draft.by_builder or not draft.pr_body.strip()
    review = ship.review_section(
        state,
        _names(panel, state),
        "" if summary_only else checks_summary(state),
        summary_only=summary_only,
    )
    return body + "\n\n" + review


@dataclass(frozen=True)
class _Operation:
    panel: "ChatPanel"
    state: LoopState
    conversation: object
    root: Path
    facts: ship.GitFacts

    def check(self):
        if not _current(self.panel, self.state, self.conversation):
            raise ship.ShipError(
                "The project or conversation changed. Reopen the original project to continue."
            )

    async def verify_request(self):
        if not self.state.pr_checkout:
            return
        from polyglot_ai.core.review.pr.workspace import push_problem

        problem = await asyncio.to_thread(push_problem, self.state.pr_checkout, self.state.pr_url)
        self.check()
        if problem:
            raise ship.ShipError(problem)

    async def checkout(self, branch, head):
        self.check()
        facts = await asyncio.to_thread(ship.verify_checkout, self.root, self.facts, branch, head)
        self.check()
        return facts


def _reserve(panel, state, facts, conversation):
    if (
        panel._workflow_running
        or panel._streaming
        or panel._shipping
        or (panel._stream_task is not None and not panel._stream_task.done())
    ):
        panel._add_system_message("Wait for the current operation to finish.")
        return None
    if not _current(panel, state, conversation):
        panel._add_system_message("Reopen the original project and conversation to continue.")
        return None
    op = _Operation(panel, state, conversation, Path(panel._get_project_root()).resolve(), facts)
    # Reserve synchronously, before a modal confirmation can dispatch more events.
    panel._shipping = panel._workflow_running = True
    return op


def _unlock(panel):
    panel._shipping = panel._workflow_running = False


def start(panel, state, route, facts, pr, *, conversation=None, existing=False) -> bool:
    """Confirm one action against the exact card and hold the chat until Git finishes."""
    from polyglot_ai.core.async_utils import safe_task

    if bool(state.shipped.get("commit")) != existing:
        return False
    op = _reserve(panel, state, facts, conversation or panel._current_conversation)
    if not op:
        return False
    started = False
    try:
        paths = committable(state)
        draft = draft_of(state)
        branch = ""
        if route == ship.BRANCH_PR:
            # The builder's summary of the work reads better than the request,
            # which may be a question or misspelt.
            about = draft.subject if draft.by_builder else state.task.split("\n", 1)[0]
            branch = ship.branch_name(about, ship.local_branches(op.root))
        steps = ship.steps(route, facts, len(paths), branch, pr)
        if existing:
            steps = [f"Create {branch} at commit {state.shipped['commit'][:12]}.", *steps[2:]]
        plan = confirm(
            panel,
            route,
            steps,
            [] if existing else paths,
            _notes(panel, state, op.root, paths),
            draft,
            branch=branch,
            pr_body=pr_body(panel, state, draft)
            if route in (ship.COMMIT_PR, ship.BRANCH_PR)
            else "",
            existing=existing,
        )
        if plan is None or not _current(panel, state, op.conversation):
            return False
        if not existing and not plan.message:
            panel._add_system_message("**Not committed** · the commit message was empty.")
            return False
        if route == ship.BRANCH_PR and not ship.valid_branch(op.root, plan.branch):
            panel._add_system_message(
                f"**Not committed** · `{plan.branch}` isn't a valid branch name."
            )
            return False
        safe_task(run(op, route, pr, plan, existing=existing), name="review_loop_ship")
        started = True
        return True
    finally:
        if not started:
            _unlock(panel)


def _failure(panel: "ChatPanel", error: ship.ShipError) -> None:
    from polyglot_ai.core.security import redact_secrets_in_content

    text = f"**{error}**"
    if error.output:
        output = redact_secrets_in_content(error.output)[-1500:]
        text += f"\n\n```\n{output}\n```"
    panel._add_system_message(text)


async def run(op: _Operation, route: str, pr, plan: Plan, *, existing=False) -> None:
    from polyglot_ai.ui.panels.chat_review_loop import _add_actions

    panel, state, facts, root = op.panel, op.state, op.facts, op.root
    approved = {p: state.approved[p] for p in committable(state)}
    branch, parent = facts.branch, facts.head
    sha = state.shipped.get("commit") if existing else None
    try:
        if existing and (sha != parent or state.shipped.get("branch") != branch):
            raise ship.ShipError(
                "The original commit is no longer checked out. No branch was created."
            )
        op.check()
        if not existing:
            changed = await asyncio.to_thread(ship.stale, root, approved)
            op.check()
            if changed:
                panel._add_system_message(
                    "**Not committed** · changed since the review: "
                    + ", ".join(changed[:10])
                    + ". Review the changes again before committing."
                )
                return
        if state.pr_checkout and route != ship.COMMIT:
            if route != ship.PUSH_PR or not pr or pr[1] != state.pr_url:
                raise ship.ShipError("The selected request does not match the reviewed request.")
            await op.verify_request()
        if state.pr_checkout and not existing:
            from polyglot_ai.core.review.pr.workspace import checkout_problem

            if problem := await asyncio.to_thread(checkout_problem, root, state.pr_checkout):
                raise ship.ShipError(problem)
        if route == ship.BRANCH_PR:
            await op.checkout(branch, parent)
            await asyncio.to_thread(ship.switch_branch, root, plan.branch, at=parent)
            branch = plan.branch
        checkout = await op.checkout(branch, parent)
        if not existing:
            sha = await asyncio.to_thread(
                ship.commit,
                root,
                list(approved),
                plan.message,
                approved=approved,
                checkout=checkout,
            )
            state.shipped = {
                "route": route,
                "commit": sha,
                "branch": branch,
                "parent": parent,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            await _save(panel, state, op.conversation)
        else:
            state.shipped.update(route=route, branch=branch)
        await op.checkout(branch, sha)
        await asyncio.to_thread(ship.verify_commit, root, sha, state.shipped["parent"], approved)
        op.check()
        if not existing:
            panel._add_system_message(
                f"**Committed** · `{sha[:7]}` on `{branch}`: {plan.message.splitlines()[0]}"
            )
        if route != ship.COMMIT:
            # A commit hook may take long enough for the request to change.
            await op.verify_request()
            current = await op.checkout(branch, sha)
            await asyncio.to_thread(
                ship.push, root, facts.remote, branch, set_upstream=not current.upstream, sha=sha
            )
            state.shipped["pushed"] = True
            await _save(panel, state, op.conversation)
            await op.checkout(branch, sha)
            panel._add_system_message(f"**Pushed** · `{branch}` to {facts.remote}.")
        if route == ship.PUSH_PR and pr:
            state.shipped["pr"] = pr[1]
            panel._add_system_message(f"Pushed the branch for {ship.request_name(pr)}: {pr[1]}")
        elif route in (ship.COMMIT_PR, ship.BRANCH_PR):
            await _open_pr(op, branch, plan)
        elif facts.on_default and route in (ship.COMMIT, ship.COMMIT_PUSH):
            doc = await asyncio.to_thread(ship.release_doc, root)
            if doc:
                current = await op.checkout(branch, sha)
                if current.on_default:
                    _offer_release(op, current, doc)
    except (ship.ShipError, OSError, subprocess.SubprocessError) as error:
        if not _current(panel, state, op.conversation):
            return
        if not isinstance(error, ship.ShipError):
            error = ship.ShipError(
                "The Git operation stopped. Check the local repository before retrying."
            )
        _failure(panel, error)
        if error.protected and facts.on_default and route == ship.COMMIT_PUSH and sha:
            set_project_mode(panel, ship.TEAM)
            panel._add_system_message(
                f"The commit stays on `{branch}`. **Open a PR** creates a branch at `{sha[:12]}`."
            )

            recovery = replace(facts, head=sha)
            _add_actions(
                panel,
                [
                    (
                        "Open a PR",
                        lambda: start(
                            panel,
                            state,
                            ship.BRANCH_PR,
                            recovery,
                            None,
                            conversation=op.conversation,
                            existing=True,
                        ),
                    )
                ],
            )
        elif not sha:
            offer(panel, state)
    finally:
        try:
            if sha:
                await _save(panel, state, op.conversation)
        finally:
            _unlock(panel)


async def _open_pr(op, branch: str, plan: Plan) -> None:
    panel, state, conversation, facts = op.panel, op.state, op.conversation, op.facts
    await op.checkout(branch, state.shipped["commit"])
    if not facts.gh:
        link = ship.compare_url(facts.remote_url, facts.default, branch)
        panel._add_system_message(
            "**Pull request not opened** · the GitHub CLI (`gh`) isn't installed."
            + (f" Open it here: {link}" if link else " Open it on your Git host.")
        )
        return
    try:
        url = await asyncio.to_thread(
            ship.create_pr,
            op.root,
            facts.default,
            branch,
            plan.pr_title,
            plan.pr_body,
        )
    except ship.ShipError as error:
        op.check()
        _failure(panel, error)
        link = ship.compare_url(facts.remote_url, facts.default, branch)
        if link:
            panel._add_system_message(f"The branch is pushed. Open the pull request here: {link}")
        return
    state.shipped["pr"] = url
    await _save(panel, state, conversation)
    op.check()
    panel._add_system_message(f"**Pull request opened** · {url or 'see your Git host'}")


def _offer_release(op, facts, doc):
    from polyglot_ai.ui.panels.chat_review_loop import _add_actions

    panel, state = op.panel, op.state
    panel._add_system_message(
        f"**Release?** {doc} describes this project's release. **Release…** asks "
        f"{_names(panel, state).get(state.builder_id, 'the builder')} to follow it in Agent "
        "mode. The loop doesn't review the release steps."
    )
    _add_actions(panel, [("Release…", lambda: release(panel, state, facts, doc, op.conversation))])


def release(panel, state, facts, doc, conversation) -> bool:
    from polyglot_ai.core.async_utils import safe_task

    if (
        not facts.on_default
        or state.shipped.get("release")
        or state.shipped.get("branch") != facts.branch
        or state.shipped.get("commit") != facts.head
    ):
        return False
    op = _reserve(panel, state, facts, conversation)
    if not op:
        return False
    safe_task(_release_checked(op, doc), name="review_loop_check_release")
    return True


async def _release_checked(op, doc):
    from polyglot_ai.core.ai.models import Message
    from polyglot_ai.core.async_utils import safe_task

    panel, state = op.panel, op.state
    try:
        op.check()
        if await asyncio.to_thread(ship.release_doc, op.root) != doc:
            raise ship.ShipError(
                "The release instructions changed. Check the project before releasing."
            )
        current = await op.checkout(state.shipped["branch"], state.shipped["commit"])
        if not current.on_default:
            raise ship.ShipError("Release requires the default branch.")
    except (ship.ShipError, OSError, subprocess.SubprocessError) as error:
        if _current(panel, state, op.conversation):
            panel._add_system_message(f"Release stopped. {error}")
        return
    finally:
        _unlock(panel)
    if not panel._model_picker.select(state.builder_id):
        panel._add_system_message(
            "The builder isn't available any more; ask the model you have selected to "
            f"release as {doc} describes."
        )
        return
    panel.set_agent_mode(True)
    text = ship.release_request(doc, state.shipped["commit"], state.shipped.get("branch", ""))
    panel._current_conversation.messages.append(Message(role="user", content=text))
    panel._add_message_widget("user", text)
    state.shipped["release"] = doc
    safe_task(_save(panel, state, panel._current_conversation), name="review_loop_release")
    panel._start_stream_task()
