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
import json
import shutil
from polyglot_ai.core.review.pr import publication, merge_gate
import subprocess
from pathlib import Path
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable

from polyglot_ai.ui.dialogs.review_prompt import style_actions, ReviewInput
from PyQt6.QtWidgets import QDialog

from polyglot_ai.core.review import guided_verification as guided, published
from polyglot_ai.core.review import loop_ship as ship
from polyglot_ai.core.review.loop import LoopState, Stop, checks_summary
from polyglot_ai.ui.panels.chat_ship_dialog import ShipDialog

if TYPE_CHECKING:
    from polyglot_ai.ui.panels.chat_panel import ChatPanel

logger = logging.getLogger(__name__)

MODE_KEY = "review_loop.ship"
EVIDENCE_SECONDS = 300


def expired(stamp):
    return stamp is None or (datetime.now(timezone.utc) - stamp).total_seconds() >= EVIDENCE_SECONDS


def mode_key(panel: "ChatPanel") -> str | None:
    project_root = getattr(panel, "_get_project_root", None)
    root = project_root() if callable(project_root) else None
    if not root:
        return None
    return MODE_KEY + "." + panel._context_key(root).split(".")[-1]


def project_mode(panel: "ChatPanel") -> str | None:
    key = mode_key(panel)
    value = panel._setting(key) if key else None
    return value if value in (ship.SOLO, ship.TEAM, ship.FORK) else None


def set_project_mode(
    panel: "ChatPanel", mode: str | None, *, recovery=False, done=None, included=None
):
    key = mode_key(panel)
    if key:
        if not hasattr(panel, "window"):
            panel._save_setting(key, mode)
            return True
        return save_preferences(panel, {key: mode}, recovery=recovery, done=done, included=included)


def repo_key(repo):
    import hashlib

    return MODE_KEY + ".repository." + hashlib.sha256(repo.casefold().encode()).hexdigest()


def repository_resolution(root, mode):
    """Return a single explicit hosting destination or a safe diagnostic."""
    if not root:
        return "", "Open a project first."
    try:
        facts = ship.read_facts(root, fork=True) if mode == ship.FORK else ship.read_facts(root)
    except (OSError, subprocess.SubprocessError, ship.ShipError):
        return "", "Cannot verify the Git checkout."
    if not facts.repo:
        return "", "This project has no Git repository."
    if facts.push_problem:
        return "", facts.push_problem
    if not facts.remote:
        return "", "No Git remote is configured."
    repo = publication.repository(facts.target_url)
    if not repo:
        return "", "The remote does not identify a supported hosting repository."
    return repo, ""


def local_repository(root, mode):
    return repository_resolution(root, mode)[0]


def repository_rules(panel, repo):
    """Read the single destination policy, falling back to the last legacy selection."""
    key = repo_key(repo)
    saved = panel._setting(key + ".rules")
    if isinstance(saved, dict):
        return publication.Policy.for_mode(ship.TEAM, saved), "Saved repository policy"
    mode = panel._setting(key)
    if mode in (ship.SOLO, ship.FORK, ship.TEAM):
        return publication.Policy.for_mode(
            mode, panel._setting(key + ".policy." + mode)
        ), f"Previous {mode} policy"
    return publication.Policy.for_mode(
        ship.TEAM, None
    ), "Unfamiliar repository · strict team defaults"


def provider_for(panel, repo):
    data = panel._setting(repo_key(repo) + ".rules") if repo else None
    provider = data.get("provider") if isinstance(data, dict) else None
    return provider if provider in ("github", "gitlab") else "automatic"


def remote_policy(panel, url, local_repo=""):
    target = publication.destination(url)
    rules, source = repository_rules(panel, target)
    return rules, f"{source} · {target}"


def policy(panel, mode=None):
    key = mode_key(panel)
    mode = mode or project_mode(panel)
    stored = panel._setting(key + ".policy." + str(mode)) if key else None
    if key and mode and stored is None:
        initial = panel._setting(key + ".policy.None")
        if isinstance(initial, dict):
            stored = {k: initial[k] for k in ("cleanup", "include_body", "prefix") if k in initial}
    return publication.Policy.for_mode(mode, stored)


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


async def _save(panel: "ChatPanel", state: LoopState, conversation) -> bool:
    key = published.request_key(state.shipped.get("pr"), state.shipped.get("commit"))
    if key:
        problems = panel.__dict__.setdefault("_publication_problems", {})
        problems[key] = published.blocker(state.shipped)
    if not panel._db or conversation is None or not conversation.id:
        return True
    try:
        await panel._db.set_review_loop(conversation.id, state.to_json())
        return True
    except Exception:
        logger.exception("review loop: could not save what was committed")
        return False


def draft_of(state: LoopState) -> ship.Draft:
    draft = ship.Draft.from_dict(state.draft)
    # Old fallback drafts included the complete task, including attached files.
    return draft if draft and draft.by_builder else ship.fallback_draft(state)


def _approved_paths(state, included):
    approved = {name: state.approved[name] for name in committable(state)}
    approved.update({name: state.approved[name][:-1] for name in included})
    return approved


def _saved_templates(state):
    included = json.loads(state.shipped.get("templates", "[]"))
    if not isinstance(included, list) or any(
        not isinstance(p, str) or (state.approved.get(p) or [])[2:] != ["template", "withheld"]
        for p in included
    ):
        raise ValueError()
    return included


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
    if state.shipped.get("commit") and _current(panel, state, panel._current_conversation):
        _verification_actions(panel, state)
    if state.shipped.get("pushed"):
        from .chat_merge import after_push

        if _current(panel, state, panel._current_conversation):
            after_push(panel, state)
            retry_request_card(panel, state)
        return
    if not state.approved:
        return
    safe_task(show_card(panel, state), name="review_loop_ship_card")


def _verification_actions(panel, state):
    from PyQt6.QtWidgets import QMessageBox
    from polyglot_ai.core.async_utils import safe_task
    from .chat_review_loop import _add_actions

    conversation = panel._current_conversation
    sha = state.shipped["commit"]
    root = Path(panel._get_project_root()).resolve()

    def current():
        return (
            _current(panel, state, conversation)
            and Path(panel._get_project_root()).resolve() == root
            and state.shipped.get("commit") == sha
            and state.shipped.get("remote_state") != "changed"
        )

    async def check_snapshot():
        try:
            published.validate_revision(sha)
            approved = _approved_paths(state, _saved_templates(state))
            await asyncio.to_thread(
                ship.verify_commit, root, sha, state.shipped["parent"], approved
            )
            return await asyncio.to_thread(
                published.inspect_commit, root, sha, published.excluded_paths(state)
            )
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            ship.ShipError,
            subprocess.SubprocessError,
        ):
            return dict(
                snapshot_sha=sha,
                setup_check="incomplete",
                missing_inputs="",
                setup_advisory="",
                setup_reason="",
            )

    def inspection_needed():
        record = state.shipped
        return (
            not record.get("snapshot_sha")
            or record.get("setup_scan") != published.SETUP_SCAN
            or record.get("setup_check") != "checked"
        )

    async def inspect_saved():
        record = state.shipped
        if not current() or not inspection_needed():
            return
        result = await check_snapshot()
        if current() and inspection_needed():
            record.update(result)
            panel._add_system_message(published.summary(record))
            await _save(panel, state, conversation)
            if current():
                await refresh_controls()

    async def refresh_controls():
        from PyQt6 import sip
        from .chat_merge import Card
        from .chat_review_loop import report

        if not current():
            return
        if not sip.isdeleted(legacy_button):
            legacy_button.setVisible(published.legacy_failure(state.shipped))
            legacy_button.setEnabled(published.legacy_failure(state.shipped))
        saved, widget = getattr(panel, "_publication_report", (None, None))
        if saved is state and widget and not sip.isdeleted(widget):
            widget.set_final_content(report(state, _names(panel, state), sections=[]))
        for card in panel.findChildren(Card):
            if card.current() and card.head == sha:
                await card.refresh_publication()
                if card.current():
                    card.controls()
                    card.reload()
        if (
            current()
            and state.shipped.get("remote")
            and not state.shipped.get("pushed")
            and not panel._workflow_running
        ):
            await show_card(panel, state)
        if not current():
            return
        for dialog in panel.findChildren(_PolicyDialog):
            if dialog.isVisible() and hasattr(dialog, "refresh_evidence"):
                dialog.refresh_evidence()
        bound = getattr(panel, "_release_offer", None)
        if bound and bound[0].state is state and bound[0].conversation is conversation:
            op, facts, doc, button = bound
            if button and not sip.isdeleted(button):
                button.setEnabled(
                    not state.shipped.get("release") and not published.eligibility(state, "release")
                )
            elif not published.eligibility(state, "release"):
                _offer_release(op, facts, doc)

        else:
            await restore_release()

    async def restore_release():
        record = state.shipped
        if (
            not current()
            or record.get("release")
            or record.get("route") not in (ship.COMMIT, ship.COMMIT_PUSH)
            or published.eligibility(state, "release")
        ):
            return
        try:
            facts = await asyncio.to_thread(ship.read_facts, root)
            if (
                not facts.on_default
                or ship.ssh_problem(facts)
                or facts.branch != record.get("branch")
                or facts.head != sha
                or record.get("checkout") != publication.checkout_id(facts)
                or facts.remote_id != record.get("remote_id")
                or facts.target_id != record.get("target_id")
            ):
                return
            doc = await asyncio.to_thread(ship.release_snapshot, root)
        except (ship.ShipError, OSError, subprocess.SubprocessError):
            return
        bound = getattr(panel, "_release_offer", None)
        if (
            doc
            and current()
            and not (bound and bound[0].state is state and bound[0].conversation is conversation)
        ):
            _offer_release(_Operation(panel, state, conversation, root, facts), facts, doc)

    if inspection_needed():
        safe_task(inspect_saved(), name="inspect_saved_commit")
    elif not panel._shipping:
        safe_task(restore_release(), name="restore_release")

    def resolve():
        if not current():
            return
        names = published.excluded_paths(state)
        box = QMessageBox(panel)
        from PyQt6.QtCore import Qt

        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setWindowTitle("Resolve excluded files")
        box.setText("\n".join(f"{p} — {published.reason(state.approved[p])}" for p in names))
        box.setInformativeText(
            "The commit is already recorded. Review any required templates in a follow-up "
            "loop against the last commit. Choose Inspect templates… before committing. "
            "Keep real credentials out of Git. Review the full request after publishing."
        )
        from .chat_review_loop import _open_changes

        view = box.addButton("View local changes", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        style_actions(box, view)
        view.clicked.connect(lambda: current() and _open_changes(panel))
        box.open()

    def verify(*_, revalidate=False):
        if not current():
            panel._add_system_message("The project or request changed. Review the latest revision.")
            return
        if revalidate:
            # A replacement for an unidentified failure needs its own explicit consent.
            dialog = ReviewInput(
                panel,
                "Revalidate earlier failure " + sha[:12],
                "The earlier command was not recorded. Confirm that your replacement tests "
                "the same behavior. A pass will resolve that unidentified failure.\n"
                "Run one trusted command in a temporary copy with your account and network access. "
                "Only tracked files are copied. Never enter secrets. Timeout 120 seconds.",
                "Revalidate and run",
                "Enter a replacement command",
                validate=lambda text: published.command_problem(root, text),
            )
            dialog.textValueSelected.connect(
                lambda text: safe_task(
                    run_check((guided.Check.manual(text),), True),
                    name="revalidate_commit",
                )
            )
        else:
            from polyglot_ai.ui.dialogs.commit_verification import GuidedVerification

            dialog = GuidedVerification(panel, root, sha, state.shipped)
            dialog.accepted.connect(
                lambda: safe_task(run_check(dialog.selection, False), name="verify_commit")
            )

            safe_task(dialog.prepare(current, state), name="suggest_commit_checks")
        dialog.finished.connect(dialog.deleteLater)
        dialog.open()

    def retry(steps):
        from polyglot_ai.ui.dialogs.commit_verification import GuidedVerification

        if not current():
            return False
        dialog = GuidedVerification(panel, root, sha, state.shipped)
        dialog.preview_retry(steps)
        dialog.accepted.connect(
            lambda: safe_task(run_check(dialog.selection, False), name="retry_commit_checks")
        )
        dialog.finished.connect(dialog.deleteLater)
        dialog.open()

    async def run_check(steps, revalidate):
        if not steps or not current():
            return
        steps = guided.execution_plan(steps)
        links = guided.setup_links(steps)
        pending = published.retry_plan(state.shipped)
        if guided.missing_setup(steps, pending) or guided.isolation_problem(steps, pending):
            panel._add_system_message(
                "Verification changed. Reopen the checks and confirm the required setup and environment."
            )
            return
        from polyglot_ai.ui.dialogs.commit_verification import VerificationProgress

        op = _reserve(panel, state, None, conversation)
        if not op:
            return
        record = state.shipped
        db, conv_id = panel._db, conversation.id

        async def save_attempt(command, outcome):
            # UI identity controls where messages appear, not which commit owns
            # a completed run. Never overwrite a replacement review or revision.
            if state.shipped is not record or record.get("commit") != sha:
                return
            if current():
                previous = record.copy()
                outcome = published.record_check(
                    record,
                    sha,
                    command,
                    outcome,
                    revalidate=revalidate,
                    prerequisites=links.get(command, ()),
                )
                try:
                    if await _save(panel, state, conversation) is False:
                        raise ship.ShipError("Could not save the verification result.")
                except (ship.ShipError, asyncio.CancelledError):
                    if (
                        outcome == "passed"
                        and state.shipped is record
                        and record.get("commit") == sha
                    ):
                        # An unconfirmed write must not release an existing
                        # publication blocker or discard its isolation rules.
                        record.clear()
                        record.update(previous)
                        published.record_check(
                            record,
                            sha,
                            command,
                            published.CheckOutcome("incomplete", isolation=outcome.isolation),
                            prerequisites=links.get(command, ()),
                        )
                        key = published.request_key(record.get("pr"), sha)
                        if key:
                            panel._publication_problems[key] = published.blocker(record)
                    raise
            elif db and conv_id:
                raw = await db.get_review_loop(conv_id)
                if raw:
                    saved = LoopState.from_json(raw)
                    if (
                        saved.project_key == state.project_key
                        and saved.shipped.get("commit") == sha
                    ):
                        outcome = published.record_check(
                            saved.shipped,
                            sha,
                            command,
                            outcome,
                            revalidate=revalidate,
                            prerequisites=links.get(command, ()),
                        )
                        await db.set_review_loop(conv_id, saved.to_json())
            return outcome

        progress = None
        detail = ""
        single = len(steps) == 1 and steps[0].custom
        try:
            if not revalidate:
                progress = VerificationProgress(panel, sha, steps, retry=retry)
                progress.open()
            result = await check_snapshot()
            if not current():
                detail = "The project or commit changed. No checks ran."
                return
            record.update(result)
            if result["setup_check"] != "checked":
                detail = (
                    "No command ran. " + published.AmbiguousShell.guidance
                    if result.get("setup_reason") == "ambiguous_shell"
                    else "Cannot verify the committed snapshot. No command ran. Check the original repository and retry verification."
                )
                panel._add_system_message(detail)
                await _save(panel, state, conversation)
                return
            panel._add_system_message(f"Checking a clean copy of `{sha[:12]}`…")
            if single:
                note = await guided.run_single(
                    root,
                    sha,
                    steps[0],
                    current,
                    progress.update_step if progress else None,
                    save_attempt,
                    lambda: bool(progress and progress.stopping),
                )
                if note:
                    panel._add_system_message(note)
            else:
                await guided.run(
                    root,
                    sha,
                    steps,
                    current,
                    progress.update_step,
                    save_attempt,
                    lambda: progress.stopping,
                )
            if current():
                panel._add_system_message(published.summary(record))
        except published.NotRun as error:
            detail = f"Nothing ran and nothing was recorded. {error}"
            if current():
                panel._add_system_message(detail)
                await _save(panel, state, conversation)
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            ship.ShipError,
            subprocess.SubprocessError,
        ):
            detail = "Verification did not finish. Check the repository and retry."
            if current():
                panel._add_system_message(detail)
        finally:
            _unlock(panel)
            if progress is not None and not sip.isdeleted(progress):
                progress.finish_checks(detail)
            if current():
                await refresh_controls()

    actions = []
    if published.excluded_paths(state):
        actions.append(("Resolve excluded files…", resolve))
    actions.append(
        (
            "Verify published commit…" if state.shipped.get("pushed") else "Verify local commit…",
            verify,
        )
    )
    actions.append(("Revalidate earlier failure…", lambda: verify(revalidate=True)))
    # One row per conversation: a refreshed card or a push replaces the earlier buttons.
    from PyQt6 import sip

    earlier = getattr(panel, "_verification_row", None)
    if earlier is not None and not sip.isdeleted(earlier):
        earlier.setEnabled(False)
        earlier.hide()
        earlier.deleteLater()
    legacy_button = _add_actions(panel, actions)[-1]
    panel._verification_row = legacy_button.parentWidget()
    legacy_button.setVisible(published.legacy_failure(state.shipped))
    legacy_button.setEnabled(published.legacy_failure(state.shipped))


def _retire_preview(panel):
    from PyQt6 import sip
    from PyQt6.QtGui import QKeySequence

    panel._publication_status = None
    for button in getattr(panel, "_publication_buttons", ()):
        if not sip.isdeleted(button):
            button.setEnabled(False)
            button.setShortcut(QKeySequence())
            button.setToolTip("Preview replaced. Use the latest publication actions.")
    panel._publication_buttons = []


def _selected_templates(panel):
    status = getattr(panel, "_publication_status", None)
    if not status or not status.current(panel):
        return {}
    return {
        name: mark for name, mark in status.approved.items() if mark and mark[2:] == ["template"]
    }


def _recheck_templates(root, selected):
    try:
        stale = set(ship.stale(root, selected))
    except (OSError, subprocess.SubprocessError, ship.ShipError):
        return ()
    return tuple(name for name in selected if name not in stale)


def _bound_upstream(facts, upstream, url):
    target = publication.destination(url)
    return bool(
        target
        and upstream.fork
        and not upstream.push_problem
        and _same_checkout(
            replace(
                upstream,
                fork=False,
                target_url=facts.target_url,
                target_id=facts.target_id,
                upstream_binding="",
                ssh_request=facts.ssh_request,
            ),
            facts,
        )
        and publication.repository(upstream.target_url).casefold() == target.casefold()
    )


async def show_card(
    panel: "ChatPanel", state: LoopState, mode: str | None = None, *, included=None
) -> None:
    """The routes for this repository."""
    from polyglot_ai.ui.panels.chat_review_loop import _add_actions

    conversation = panel._current_conversation
    if not _current(panel, state, conversation) or state.shipped.get("pushed"):
        return
    if (
        getattr(panel, "_policy_saving", False)
        or getattr(panel, "_publication_checking", False)
        or (mode is not None and mode != project_mode(panel))
    ):
        return
    generation = getattr(panel, "_publication_generation", 0)
    # Ignore a background preview that finishes after the user selects a route.
    selection = panel._publication_selection = object()
    if included is None:
        included = _selected_templates(panel)
    root = Path(panel._get_project_root()).resolve()
    existing = bool(state.shipped.get("commit"))
    mode = mode or project_mode(panel)
    fork = mode == ship.FORK and not state.pr_checkout
    facts = await asyncio.to_thread(ship.read_facts, root, **({"fork": True} if fork else {}))

    def active():
        return (
            _current(panel, state, conversation)
            and generation == getattr(panel, "_publication_generation", 0)
            and not getattr(panel, "_policy_saving", False)
            and bool(state.shipped.get("commit")) == existing
            and not state.shipped.get("pushed")
        )

    if not active() or selection is not getattr(panel, "_publication_selection", None):
        return
    if not included:
        included = ()
    if included and not existing:
        # Carried selections retain the exact fingerprint approved by the user.
        selected = (
            included
            if isinstance(included, dict)
            else {
                name: state.approved[name][:-1]
                for name in included
                if (state.approved.get(name) or [])[2:] == ["template", "withheld"]
            }
        )
        keep = await asyncio.to_thread(_recheck_templates, root, selected)
        if not active() or selection is not panel._publication_selection:
            return
        keep = tuple(
            name for name in keep if state.approved.get(name) == [*selected[name], "withheld"]
        )
        if len(keep) != len(included):
            panel._add_system_message("Template selection changed. Inspect templates again.")
        included = keep
    _retire_preview(panel)

    def current_preview():
        return (
            active() and panel._publication_selection is selection and project_mode(panel) == mode
        )

    def retry():
        if current_preview() and not panel._workflow_running:
            offer(panel, state)
            return True

    if existing:
        record = state.shipped
        if not facts.remote or not record.get("checkout"):
            return  # nowhere to publish, or committed before the chat could resume this
        if (
            facts.head != record["commit"]
            and facts.branch == record.get("branch")
            and record.get("checkout") == publication.checkout_id(facts)
            and await asyncio.to_thread(ship.contains, root, record["commit"], "HEAD")
        ):
            pushed = facts.upstream and await asyncio.to_thread(
                ship.contains, root, record["commit"], facts.upstream
            )
            if not pushed and active():
                panel._add_system_message(
                    f"`{facts.branch}` has newer commits than the loop's `{record['commit'][:7]}`. "
                    "Push them from **Source Control**."
                )
            return
        if unread := ship.ssh_problem(facts):
            panel._add_system_message("Publication paused. " + unread)
            panel._publication_buttons = _add_actions(panel, [("Refresh destination", retry)])
            return
        offline = "unverified_destination" in record
        if offline:
            matches = (
                not state.pr_checkout
                and record.get("route") == ship.COMMIT
                and not facts.push_problem
                and bool(facts.raw_destination_id)
                and record["unverified_destination"] == facts.raw_destination_id
                and record.get("fork") == facts.fork
            )
        else:
            matches = (
                record.get("remote_id") == facts.remote_id
                and record.get("target_id") == facts.target_id
            )
        if (
            record.get("checkout") != publication.checkout_id(facts)
            or not matches
            or record.get("remote") != facts.remote
            or record.get("branch") != facts.branch
            or record["commit"] != facts.head
            or facts.busy
        ):
            panel._add_system_message(
                "Publication paused. Restore the original checkout, commit, branch and remotes."
            )
            return
        try:
            included = _saved_templates(state)
            approved = _approved_paths(state, included)
            await asyncio.to_thread(
                ship.verify_commit, root, facts.head, record["parent"], approved
            )
        except (KeyError, TypeError, ValueError, OSError, ship.ShipError):
            if active():
                panel._add_system_message(
                    "Cannot verify the original commit. Review it in Source Control."
                )
            return
        if offline:
            if not current_preview():
                return
            source = publication.repository(facts.remote_url)
            target = publication.repository(facts.target_url)
            if not source or not target:
                panel._add_system_message(
                    "Cannot identify the recovered destination. Use Source Control."
                )
                return
            summary = [
                f"**Verify destination** · Local commit `{facts.head[:12]}` on `{facts.branch}`",
                f"Push to `{facts.remote}` · {source}",
            ]
            if facts.fork:
                summary.append(f"Upstream · {target}")
            if facts.ssh_endpoints:
                summary.append("SSH · " + ", ".join(facts.ssh_endpoints))
            summary.append(
                "SSH was unavailable at commit time. Confirm this destination to preview publication. Nothing will be pushed yet."
            )
            panel._add_system_message("\n\n".join(summary))

            async def bind(op):
                try:
                    await op.checkout(facts.branch, facts.head)
                    if not current_preview() or state.shipped is not record:
                        return
                    record.update(
                        remote_id=facts.remote_id, target_id=facts.target_id, source=source
                    )
                    del record["unverified_destination"]
                    await _save(panel, state, conversation)
                except (ship.ShipError, OSError, subprocess.SubprocessError):
                    if current_preview():
                        panel._add_system_message(
                            "Destination could not be verified. Review the refreshed preview."
                        )
                finally:
                    _unlock(panel)
                    if current_preview():
                        offer(panel, state)

            def confirm_destination():
                from polyglot_ai.core.async_utils import safe_task

                if (
                    current_preview()
                    and state.shipped is record
                    and "unverified_destination" in record
                ):
                    op = _reserve(panel, state, facts, conversation)
                    if op:
                        safe_task(bind(op), name="confirm_recovered_destination")
                        return True

            panel._publication_buttons = _add_actions(
                panel,
                [("Confirm destination", confirm_destination), ("Refresh destination", retry)],
            )
            return
    if state.pr_checkout and not existing:
        from polyglot_ai.core.review.pr.workspace import checkout_problem

        if (
            not state.pr_url
            and facts.gh
            and state.pr_checkout["remote"].lower().startswith("github.com/")
        ):
            await asyncio.to_thread(ship.open_pr, root, facts.branch)
        previous_id = state.pr_checkout.get("remote_id")
        problem = await asyncio.to_thread(checkout_problem, root, state.pr_checkout)
        if not problem and previous_id != state.pr_checkout["remote_id"] and active():
            await _save(panel, state, conversation)
            if not active():
                return
        if problem:
            if active():
                panel._add_system_message(problem)
            return
    keys, why = ship.routes(facts, mode)
    if why:
        panel._add_system_message(f"**Not committed** · {why}")
        return
    preview = pr = None
    problem = facts.push_problem
    empty = False
    policy_facts = facts
    if mode == ship.FORK and state.pr_checkout:
        upstream = await asyncio.to_thread(ship.read_facts, root, fork=True)
        if not active() or selection is not panel._publication_selection:
            return
        policy_facts = upstream
        if not _bound_upstream(facts, upstream, state.pr_url):
            problem = ship.ssh_problem(upstream) or (
                "Fork upstream does not match the reviewed request. "
                "Check origin and upstream, then refresh the destination."
            )
    if facts.remote and not problem:
        try:
            preview = await asyncio.to_thread(
                publication.preview,
                root,
                facts,
                mode,
                state.pr_checkout,
                state.pr_url,
                state.pr_scope,
                provider=provider_for(panel, publication.repository(facts.target_url)),
            )
            if (
                existing
                and record.get("request_id")
                and (not preview.request or preview.request.identity != record["request_id"])
            ):
                raise ship.ShipError(
                    "The original request changed. Review it again before publishing."
                )
            pr = preview.request.pair if preview.request else None
            keys = preview.routes(facts)
        except (ship.ShipError, OSError, subprocess.SubprocessError) as exc:
            problem = str(exc) if isinstance(exc, ship.ShipError) else "Cannot verify destination."
            empty = isinstance(exc, publication.EmptyRemote)
    if not active() or selection is not getattr(panel, "_publication_selection", None):
        return

    def refresh():
        from polyglot_ai.core.async_utils import safe_task

        if status.current(panel) and not panel._workflow_running:
            safe_task(show_card(panel, state), name="refresh_publication")
            return True

    # The first push to an empty repository only needs to know how you work.
    ask = mode is None and not state.pr_checkout
    if problem and not (empty and ask):
        keys = [ship.COMMIT]
        preview = pr = None
        panel._add_system_message(
            problem + (" The commit stays local." if existing else " You can still commit locally.")
        )
    if (
        preview
        and not state.pr_checkout
        and not preview.source_default
        and not policy(panel, mode).direct
    ):
        problem = "Remote default branch unknown. Refresh before publishing."
        panel._add_system_message(problem)
        keys = [ship.COMMIT]
    if preview and not preview.allows_push(facts.branch, policy(panel, mode)):
        keys = [k for k in keys if k != ship.COMMIT_PUSH]
    if preview and any(_direct_route(k, preview, facts.branch) for k in keys):
        if reason := _direct_problem(panel, state, preview, before=True):
            keys = [k for k in keys if not _direct_route(k, preview, facts.branch)]
            panel._add_system_message("Default branch publication blocked · " + reason)
    if existing:
        keys = [k for k in keys if k != ship.COMMIT]
    on_default = facts.branch == preview.default if preview else facts.on_default
    hidden = [p for p in ship.withheld(state.approved) if p not in included]
    templates = [p for p in hidden if (state.approved[p] or [])[2:] == ["template", "withheld"]]
    files = len(committable(state)) + len(included)
    if not files and not templates:
        panel._add_system_message(
            f"**Not committed** · {len(hidden)} excluded · {', '.join(hidden)}. "
            "The reviewer couldn't read the files the loop changed "
            "(they look like secrets), so the chat won't commit them. Check them, then "
            "commit from **Source Control**."
        )
        return
    if ask and (empty or (on_default and preview)):
        project = state.project_name or "this project"
        default = (facts.default or facts.branch) if empty else preview.default
        panel._add_system_message(
            ("The remote repository is still empty.\n\n" if empty else "")
            + f"**How does {project} take changes on {default}?** The chat remembers "
            "your answer for this project. You can change it in **Loop**."
        )

        def choose(chosen: str) -> bool:
            if not _current(panel, state, conversation) or panel._workflow_running:
                return False
            return active() and set_project_mode(panel, chosen, included=included)

        panel._publication_buttons = _add_actions(
            panel,
            [
                (f"Straight to {default}: I work alone", lambda: choose(ship.SOLO)),
                ("Through pull requests: a team", lambda: choose(ship.TEAM)),
                ("Push to my fork", lambda: choose(ship.FORK)),
            ],
        )
        return
    where = f"`{facts.branch}`" + (" (the default branch)" if on_default else "")
    lines = [
        f"**Ready to commit** · {files} file{'s' if files != 1 else ''} the loop changed, "
        f"on {where}. Nothing is committed until you confirm."
    ]
    if existing:
        lines = [
            f"**Committed locally** · `{facts.head[:12]}` on {where}. Confirm publication separately."
        ]
    elif not files:
        lines = [f"**Inspect templates before committing** · {where}"]
    if hidden or included:
        lines.append(
            f"{len(state.approved)} reviewed paths · {files} eligible · {len(hidden)} excluded"
        )
        if hidden:
            lines.append("Excluded from this commit · " + ", ".join(hidden))
            lines.extend(f"`{p}` — {published.reason(state.approved[p])}" for p in hidden)
            if templates and not existing:
                lines.append(
                    "Choose **Inspect templates…** to include a validated template after local inspection."
                )
        if included:
            lines.append("Templates included by you · " + ", ".join(included))
    if pr:
        lines.append(f"This branch has {ship.request_name(pr)}: {pr[1]}")
    if preview:
        if preview.manual and not preview.unknown:
            lines.append(
                "Hosting CLI unavailable or signed out. Git can publish the branch. Finish request creation on the host or reconnect later."
            )
        if preview.unknown:
            lines.append(
                "**Request status unknown** · Discovery was unavailable. A push could update an existing request."
            )
        elif not pr and preview.discovery_checked:
            lines.append("No open request found for this source branch.")
        if preview.range_warning:
            lines.append(preview.range_warning)
        if preview.divergence:
            lines.append(preview.divergence)
        if len(preview.request_commits) > int(existing):
            lines.append(
                "The request includes earlier commits outside this loop. Inspect the full request before merging."
            )
        if preview.fork:
            lines.append(f"Verified fork · @{preview.fork.account} · write access confirmed")
        destination = preview.source or "provider repository unverified"
        lines.append(f"Push destination · {facts.remote} · {destination}")
        if preview.target != preview.source or pr:
            lines.append(
                f"Request target · {preview.target} · {preview.request.target if pr else preview.default}"
            )
        if preview.commits:
            lines.append(
                f"{len(preview.commits)} existing commit(s) in the outgoing range. Inspect them before confirming."
            )
    if on_default and mode in (ship.TEAM, ship.FORK):
        lines.append("Use a new feature branch for this request.")
    panel._add_system_message("\n\n".join(lines))

    def inspect_outgoing():
        from .chat_ship_dialog import outgoing_dialog

        if status.current(panel):
            outgoing_dialog(
                panel, preview, sorted([*committable(state), *included]), hidden, existing
            )

    def inspect():
        from .chat_ship_dialog import inspect_templates
        from polyglot_ai.core.async_utils import safe_task

        if not status.current(panel) or panel._workflow_running:
            return False
        selected = inspect_templates(
            panel, root, state.approved, sorted([*templates, *included]), included
        )
        if selected is None or not status.current(panel):
            return False
        safe_task(show_card(panel, state, mode, included=selected), name="review_templates")
        return True

    def fetch():
        if status.current(panel) and not panel._workflow_running and not panel._streaming:
            from polyglot_ai.core.async_utils import safe_task

            panel._shipping = panel._workflow_running = True
            safe_task(
                fetch_and_refresh(panel, state, conversation, root, facts, included),
                name="fetch_review_history",
            )

    status = _register_publication(
        panel,
        facts,
        preview,
        keys if files else (),
        active,
        approved={} if existing else _approved_paths(state, included),
        problem=problem,
        policy_facts=policy_facts,
        committed=existing,
    )
    buttons = panel._publication_buttons = _add_actions(
        panel,
        [
            (
                action_label(key, pr, existing, preview),
                lambda key=key: status.request(
                    panel,
                    state,
                    key,
                    pr,
                    conversation=conversation,
                    included=included,
                    existing=existing,
                    preview=preview,
                ),
            )
            for key in status.routes
        ]
        + ([("Inspect templates…", inspect)] if not existing and (templates or included) else [])
        + (
            [("Preview outgoing changes", inspect_outgoing)]
            if preview and (preview.commits or preview.request_commits)
            else []
        )
        + ([("Refresh destination", refresh)] if problem else [])
        + (
            [("Fetch missing history…", fetch)]
            if "history" in problem.lower()
            or (preview and (preview.range_warning or preview.divergence.startswith("Fetch")))
            else []
        ),
    )

    if files and ship.COMMIT in keys:
        from PyQt6.QtGui import QKeySequence

        old = getattr(panel, "_commit_button", None)
        from PyQt6 import sip

        if old is not None and not sip.isdeleted(old):
            old.setShortcut(QKeySequence())
        button = panel._commit_button = buttons[status.routes.index(ship.COMMIT)]
        button.setShortcut(QKeySequence("Ctrl+Alt+K"))
        button.setToolTip("Preview local commit · Ctrl+Alt+K")


async def fetch_and_refresh(panel, state, conversation, root, facts, included):
    from . import pr_workspace
    from polyglot_ai.core.review.pr import post_merge

    try:
        remotes = [facts.remote] + (["upstream"] if facts.fork else [])
        if not await pr_workspace.confirm(
            panel,
            "Fetch missing history",
            "Repositories · " + ", ".join(remotes),
            "Fetch branch history and update remote-tracking references. Local branches and working files stay unchanged.",
            accept_label="Fetch history",
        ) or not _current(panel, state, conversation):
            return
        await asyncio.to_thread(
            post_merge.fetch_history,
            root,
            facts,
            provider_for(panel, publication.repository(facts.target_url)),
        )
        if _current(panel, state, conversation):
            refresh_git(panel)
            await show_card(panel, state, included=included)
    except (OSError, subprocess.SubprocessError, ship.ShipError) as exc:
        if _current(panel, state, conversation):
            panel._add_system_message(
                str(exc) if isinstance(exc, ship.ShipError) else "Fetch failed."
            )
    finally:
        _unlock(panel)


GIT_ONLY = "Provider repository unverified. Finish request creation manually on the host."


def action_label(route, pr, existing, preview):
    if route == ship.COMMIT_PUSH and preview and preview.unknown:
        return "Review push risk…"
    if route == ship.PUSH_PR and existing:
        return "Push to " + ship.request_name(pr, short=True)
    if route == ship.COMMIT_PUSH and existing:
        return "Push"
    if route in (ship.BRANCH_PR, ship.COMMIT_PR):
        if preview and not preview.target:
            if route == ship.BRANCH_PR:
                return "Push commit on new branch" if existing else "New branch and push"
            return "Commit and push"
        kind = "MR" if preview and preview.lab else "PR"
        if preview and (
            getattr(preview, "manual", False) or (preview.lab and not shutil.which("glab"))
        ):
            host = "GitLab" if preview.lab else "GitHub"
            if route == ship.BRANCH_PR:
                return f"New branch and push, then continue on {host}"
            return (
                f"Push and continue on {host}"
                if existing
                else f"Commit, push and continue on {host}"
            )
        if route == ship.BRANCH_PR:
            return "New branch and " + kind
        return ("Push" if existing else "Commit") + " and open " + kind
    return ship.label(route, pr)


# ── Confirmation ────────────────────────────────────────────────────


@dataclass
class Plan:
    message: str
    branch: str = ""
    pr_title: str = ""
    pr_body: str = ""
    templates: tuple[str, ...] = ()
    preview: publication.Preview | None = None
    draft: bool = False


def _direct_route(route, preview, branch):
    return bool(
        preview
        and route == ship.COMMIT_PUSH
        and (not preview.source_default or branch == preview.source_default)
    )


def _direct_problem(panel, state, preview, *, before=False):
    local = policy(panel)
    rules = repository_rules(panel, preview.target)[0] if preview.target else local
    # A saved destination requirement remains in force even for a loop
    # started with optional checks. Git-only checkouts use the loop setting.
    return published.eligibility(
        state,
        "direct",
        partial=rules.partial,
        direct=local.direct,
        preview=before,
        require_checks=bool(preview.target and rules.local),
    )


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
    hidden = [p for p in ship.withheld(state.approved) if p not in paths]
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


async def confirm(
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
    unknown_request: bool = False,
    retry_draft: bool | None = None,
) -> Plan | None:
    """Ask before doing anything; the edited message (and branch and PR text), or None."""
    with_pr = route in (ship.COMMIT_PR, ship.BRANCH_PR)
    action = "Publish commit" if existing else ship.label(route)
    if any("GitLab" in step for step in steps):
        action = action.replace("PR", "MR")
    if any(step.startswith(("Continue on GitLab", "Continue on GitHub")) for step in steps):
        host = "GitLab" if "GitLab" in steps[-1] else "GitHub"
        action = (
            f"Push and continue on {host}"
            if existing
            else f"Commit and push, then continue on {host}"
        )
        with_pr = False
    if steps and steps[-1] == GIT_ONLY:
        action = "New branch and push"
        with_pr = False
    dialog = ShipDialog(
        panel,
        action,
        steps,
        [] if existing else files,
        notes,
        unknown_request=unknown_request,
        message=None if existing else draft.message,
        branch=branch if route == ship.BRANCH_PR else None,
        pr_title=(draft.pr_title or draft.subject) if with_pr else None,
        pr_body=pr_body,
    )
    if retry_draft is not None:
        dialog.setWindowTitle("Open request for published commit")
        dialog.go.setText("Open request")
        dialog.draft.setChecked(retry_draft)
    # Never exec() here: its nested event loop breaks every task that wakes meanwhile.
    result = asyncio.get_running_loop().create_future()
    dialog.finished.connect(lambda code: result.done() or result.set_result(code))
    dialog.open()
    try:
        if await result != QDialog.DialogCode.Accepted:
            return None
        if unknown_request and not dialog.acknowledge.isChecked():
            return None
        return Plan(
            draft=bool(dialog.draft and dialog.draft.isChecked()),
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
    upstream: ship.GitFacts | None = None

    def check(self):
        if not _current(self.panel, self.state, self.conversation):
            raise ship.ShipError(
                "The project or conversation changed. Reopen the original project to continue."
            )

    async def verify_request(self, plan, route, branch):
        preview = plan.preview
        if not preview or route not in preview.routes(self.facts):
            raise ship.ShipError("Refresh the destination and confirm again.")
        mode = project_mode(self.panel)
        if (
            not self.state.pr_checkout
            and not preview.source_default
            and not policy(self.panel, mode).direct
        ):
            raise ship.ShipError("Remote default branch unknown. Refresh before publishing.")
        if route == ship.COMMIT_PUSH and not preview.allows_push(
            self.facts.branch, policy(self.panel, mode)
        ):
            raise ship.ShipError("Direct publication is disabled for this project.")
        if mode != preview.mode:
            raise ship.ShipError("Publication settings changed. Refresh before publishing.")
        if (
            not self.state.pr_checkout
            and publication.is_gitlab(preview.target, provider_for(self.panel, preview.target))
            != preview.lab
        ):
            raise ship.ShipError("Provider changed. Refresh before publishing.")
        if route in (ship.COMMIT_PR, ship.BRANCH_PR) and preview.actor:
            actor = await asyncio.to_thread(
                publication.current_actor, preview.source.split("/")[0], preview.lab
            )
            if actor != preview.actor:
                raise ship.ShipError("Publishing account changed. Refresh and confirm again.")
        await asyncio.to_thread(
            preview.validate,
            self.root,
            self.facts,
            branch,
            new=route == ship.BRANCH_PR,
            bound=bool(self.state.pr_checkout),
        )
        self.check()

    async def checkout(self, branch, head, *, local_only=False):
        self.check()
        if self.upstream:
            await asyncio.to_thread(ship.verify_checkout, self.root, self.upstream, branch, head)
            self.check()
        facts = await asyncio.to_thread(
            ship.verify_checkout, self.root, self.facts, branch, head, local_only=local_only
        )
        self.check()
        return facts


def _reserve(panel, state, facts, conversation):
    if (
        panel._workflow_running
        or panel._streaming
        or panel._shipping
        or getattr(panel, "_policy_saving", False)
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


async def start(
    panel,
    state,
    route,
    facts,
    pr,
    *,
    conversation=None,
    existing=False,
    included=(),
    preview=None,
    upstream=None,
) -> bool:
    """Confirm one action against the exact card and hold the chat until Git finishes."""
    from polyglot_ai.core.async_utils import safe_task

    if any((state.approved.get(p) or [])[2:] != ["template", "withheld"] for p in included):
        return False
    if existing and (
        "unverified_destination" in state.shipped
        or state.shipped.get("remote_id") != facts.remote_id
        or state.shipped.get("target_id") != facts.target_id
        or state.shipped.get("checkout") != publication.checkout_id(facts)
    ):
        return False
    if state.shipped.get("pushed") or bool(state.shipped.get("commit")) != existing:
        return False
    if route != ship.COMMIT and (
        not preview or preview.mode != project_mode(panel) or route not in preview.routes(facts)
    ):
        return False
    op = _reserve(panel, state, facts, conversation or panel._current_conversation)
    if not op:
        return False
    if state.pr_checkout and project_mode(panel) == ship.FORK and route != ship.COMMIT:
        if not upstream or not _bound_upstream(facts, upstream, state.pr_url):
            _unlock(panel)
            return False
        op = replace(op, upstream=upstream)
    started = False
    try:
        paths = sorted([*committable(state), *included])
        draft = draft_of(state)
        prefs = policy(panel)
        if not existing:
            draft = replace(
                draft,
                subject=(prefs.prefix.strip() + " " + draft.subject).strip(),
                body=draft.body if prefs.include_body else "",
            )
        branch = ""
        if route == ship.BRANCH_PR:
            # The builder's summary of the work reads better than the request,
            # which may be a question or misspelt.
            about = draft.subject if draft.by_builder else state.task.split("\n", 1)[0]
            branch = ship.branch_name(about, ship.local_branches(op.root) | set(preview.tips))
        view = replace(facts, default=preview.default) if preview else facts
        steps = ship.steps(route, view, len(paths), branch, pr)
        notes = [] if existing else _notes(panel, state, op.root, paths)
        if route != ship.COMMIT:
            from polyglot_ai.core.review.loop import patch_status

            coverage, limited = patch_status(state)
            if limited:
                notes.append("Coverage gaps · " + coverage)
            if _direct_route(route, preview, facts.branch):
                if reason := _direct_problem(panel, state, preview, before=True):
                    panel._add_system_message("Default branch publication blocked · " + reason)
                    return False
            elif problem := published.blocker(state.shipped):
                notes.append("Outstanding verification · " + problem)
        hidden = sorted(set(state.approved) - set(paths))
        if hidden:
            advisories = []
            try:
                missing = await asyncio.to_thread(
                    published.references,
                    op.root,
                    hidden,
                    facts.head if existing else None,
                    advisories=advisories,
                )
            except published.AmbiguousShell as error:
                notes.append(str(error))
            except (ship.ShipError, OSError, subprocess.SubprocessError):
                notes.append("Setup references could not be checked.")
            else:
                if advisories:
                    notes.append(published.advisory_message(", ".join(advisories)))
                if missing:
                    notes.append(
                        "Missing setup inputs may break a fresh checkout: "
                        + ", ".join(missing)
                        + (
                            ". Cancel and choose Inspect templates… to include a validated file."
                            if not existing
                            else ". Review the missing files before publishing."
                        )
                    )
            op.check()
        if existing:
            steps = (
                [f"Create {branch} at commit {facts.head[:12]}.", *steps[2:]]
                if branch
                else [f"Publish commit {facts.head[:12]}.", *steps[1:]]
            )
        if route != ship.COMMIT:
            if preview.unknown:
                notes.append(
                    "Request status unknown. A push may update someone else's request. Check the destination on the host before continuing."
                )
            if preview.account:
                notes.append(f"Publishing account · @{preview.account}")
            if preview.target_tip and preview.request:
                notes.append(f"Target revision · {preview.target_tip}")
            notes.append(
                f"Push destination · {facts.remote} · {preview.source or 'provider repository unverified'}"
            )
            if preview.request:
                notes.append(
                    f"{preview.request.url} · {preview.request.branch} → {preview.request.target} · @{preview.request.account}"
                )
            elif route in (ship.COMMIT_PR, ship.BRANCH_PR):
                steps[-1] = (
                    f"Open a {'GitLab merge' if preview.lab else 'pull'} request from {branch or facts.branch} into {preview.target} · {preview.default}."
                )
                if not preview.target:
                    steps[-1] = GIT_ONLY
                elif preview.manual and not preview.lab:
                    steps[-1] = "Continue on GitHub to open the pull request manually."
                elif preview.lab and (preview.manual or not shutil.which("glab")):
                    steps[-1] = "Continue on GitLab to open the merge request manually."
            if preview.range_warning:
                notes.append(preview.range_warning)
            if (
                route in (ship.COMMIT_PR, ship.BRANCH_PR, ship.PUSH_PR)
                and preview.request_commits
                and preview.request_commits != preview.commits
            ):
                notes.append(
                    "Commits already in the proposed request. Earlier work may fall outside this review.\n"
                    + "\n".join(preview.request_commits)
                )
            if preview.commits:
                notes.append(
                    (
                        "Existing commits in the outgoing range and proposed request\n"
                        if route in (ship.COMMIT_PR, ship.BRANCH_PR, ship.PUSH_PR)
                        and preview.request_commits == preview.commits
                        else "Existing commits in the outgoing range\n"
                    )
                    + "\n".join(preview.commits)
                )
        evidence = published.evidence_key(state)
        plan = await confirm(
            panel,
            route,
            steps,
            [] if existing else paths,
            notes,
            draft,
            branch=branch,
            pr_body=pr_body(panel, state, draft)
            if route in (ship.COMMIT_PR, ship.BRANCH_PR)
            else "",
            existing=existing,
            unknown_request=bool(route == ship.COMMIT_PUSH and preview and preview.unknown),
        )
        if plan is None or not _current(panel, state, op.conversation):
            return False
        if evidence != published.evidence_key(state):
            panel._add_system_message("Verification changed. Review the publication preview again.")
            return False
        if not existing and not plan.message:
            panel._add_system_message("**Not committed** · the commit message was empty.")
            return False
        if route == ship.BRANCH_PR and not ship.valid_branch(op.root, plan.branch):
            panel._add_system_message(
                f"**Not committed** · `{plan.branch}` isn't a valid branch name."
            )
            return False
        if route == ship.BRANCH_PR and plan.branch in preview.tips:
            panel._add_system_message("That remote branch already exists. Choose an unused name.")
            return False
        plan.preview = preview
        plan.templates = tuple(included)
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
    approved = _approved_paths(state, plan.templates)
    branch, parent = facts.branch, facts.head
    recover_protected = False
    current = None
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
                offer(panel, state)  # the clicked card's buttons are off
                return
        if state.pr_checkout and route != ship.COMMIT:
            if route != ship.PUSH_PR or not pr or pr[1] != state.pr_url:
                raise ship.ShipError("The selected request does not match the reviewed request.")
        if route != ship.COMMIT:
            await op.checkout(branch, parent)
            await op.verify_request(plan, route, plan.branch if route == ship.BRANCH_PR else branch)
        if state.pr_checkout and not existing:
            from polyglot_ai.core.review.pr.workspace import checkout_problem

            if problem := await asyncio.to_thread(checkout_problem, root, state.pr_checkout):
                raise ship.ShipError(problem)
        if route == ship.BRANCH_PR:
            await op.checkout(branch, parent)
            await asyncio.to_thread(
                ship.switch_branch, root, plan.branch, at=parent, destination=facts.remote
            )
            branch = plan.branch
        local_only = route == ship.COMMIT and not state.pr_checkout and not existing
        checkout = await op.checkout(branch, parent, local_only=local_only)
        if not existing:
            sha = await asyncio.to_thread(
                ship.commit,
                root,
                list(approved),
                plan.message,
                approved=approved,
                checkout=checkout,
                local_only=local_only,
            )
            state.shipped = {
                "route": route,
                "templates": json.dumps(plan.templates),
                "fork": bool(plan.preview and plan.preview.fork),
                "source": publication.repository(facts.remote_url),
                "checkout": publication.checkout_id(facts),
                "remote_id": facts.remote_id,
                "remote": facts.remote,
                "target_id": facts.target_id,
                "request_id": plan.preview.request.identity
                if plan.preview and plan.preview.request
                else "",
                "excluded": len(state.approved) - len(approved),
                "commit": sha,
                "branch": branch,
                "parent": parent,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            if local_only and ship.ssh_problem(facts):
                state.shipped.update(
                    unverified_destination=facts.raw_destination_id,
                    fork=facts.fork,
                    remote_id="",
                    target_id="",
                    source="",
                )
            await _save(panel, state, op.conversation)
        else:
            state.shipped.update(route=route, branch=branch)
        await op.checkout(branch, sha, local_only=local_only)
        await asyncio.to_thread(ship.verify_commit, root, sha, state.shipped["parent"], approved)
        state.shipped.update(
            await asyncio.to_thread(
                published.inspect_commit, root, sha, published.excluded_paths(state)
            )
        )
        op.check()
        if problem := published.blocker(state.shipped):
            panel._add_system_message("**Merge blocked** · " + problem)
        if not existing:
            panel._add_system_message(
                f"**Committed** · `{sha[:7]}` on `{branch}`: {plan.message.splitlines()[0]}"
            )
        if route != ship.COMMIT:
            # A commit hook may take long enough for the request to change.
            if route in (ship.PUSH_PR, ship.COMMIT_PR, ship.BRANCH_PR):
                base = plan.preview.target_tip
                count = await asyncio.to_thread(
                    ship.earlier_commits, root, state.shipped["parent"], base
                )
                op.check()
                state.shipped.update(review_head=sha, review_base=base, earlier_commits=count)
            await op.verify_request(plan, route, branch)
            current = await op.checkout(branch, sha)
            if _direct_route(route, plan.preview, branch):
                if reason := _direct_problem(panel, state, plan.preview):
                    raise ship.ShipError("Default branch publication blocked · " + reason)
            await asyncio.to_thread(
                ship.push,
                root,
                facts.remote,
                branch,
                set_upstream=not current.upstream,
                sha=sha,
                expected_tip=plan.preview.tips.get(branch, ""),
                expected=current,
            )
            state.shipped["pushed"] = True
            if plan.preview.target:
                state.shipped.update(
                    request_repo=plan.preview.target,
                    request_provider="gitlab" if plan.preview.lab else "github",
                )
                if route in (ship.COMMIT_PR, ship.BRANCH_PR):
                    state.shipped.update(
                        pending_request=True,
                        request_mode=plan.preview.mode,
                        draft_request=plan.draft,
                        request_actor=plan.preview.account,
                        manual_request=plan.preview.manual,
                    )
            if op.upstream:
                state.shipped["upstream_id"] = op.upstream.target_id
            elif plan.preview.fork and not facts.fork:
                fork_facts = await asyncio.to_thread(ship.read_facts, root, fork=True)
                if (
                    fork_facts.remote_id == facts.remote_id
                    and not fork_facts.push_problem
                    and publication.repository(fork_facts.target_url).casefold()
                    == plan.preview.target.casefold()
                ):
                    state.shipped["upstream_id"] = fork_facts.target_id
                op.check()
            state.shipped.update(
                fork=bool(plan.preview.fork), source=publication.repository(facts.remote_url)
            )
            if route == ship.PUSH_PR:
                state.shipped.update(
                    pr=plan.preview.request.url, target=plan.preview.request.target
                )
            elif route in (ship.COMMIT_PR, ship.BRANCH_PR):
                state.shipped["target"] = plan.preview.default
            await _save(panel, state, op.conversation)
            await op.checkout(branch, sha)
            panel._add_system_message(f"**Pushed** · `{branch}` to {facts.remote}.")
        if route == ship.PUSH_PR and pr:
            panel._add_system_message(f"Pushed the branch for {ship.request_name(pr)}: {pr[1]}")
        elif route in (ship.COMMIT_PR, ship.BRANCH_PR):
            if plan.preview.target:
                await _open_pr(op, branch, plan)
            else:
                panel._add_system_message("**Pull request not opened** · " + GIT_ONLY)
        elif (
            facts.on_default
            and (not plan.preview or plan.preview.default == branch)
            and not ship.ssh_problem(facts)
            and route in (ship.COMMIT, ship.COMMIT_PUSH)
        ):
            doc = await asyncio.to_thread(ship.release_snapshot, root)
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
        if (
            error.protected
            and plan.preview
            and plan.preview.default == facts.branch
            and route == ship.COMMIT_PUSH
            and sha
        ):
            recover_protected = True
        elif not sha:
            offer(panel, state)
        elif not state.shipped.get("pushed"):
            panel._add_system_message(
                "The commit is local. Refresh the destination before trying again."
            )
            _add_actions(panel, [("Refresh destination", lambda: offer(panel, state))])
    finally:
        try:
            if sha:
                await _save(panel, state, op.conversation)
        finally:
            _unlock(panel)
        if sha and _current(panel, state, op.conversation):
            from .chat_merge import after_push

            after_push(panel, state)
            retry_request_card(panel, state)
            if recover_protected:
                _protected_recovery(op, plan, sha, current)
            if route == ship.COMMIT and facts.remote:
                offer(panel, state)
            else:
                _verification_actions(panel, state)


def _protected_recovery(op, plan, sha, confirmed_checkout=None):
    from .chat_review_loop import _add_actions

    panel, state = op.panel, op.state

    def current():
        return (
            _current(panel, state, op.conversation)
            and state.shipped.get("commit") == sha
            and not state.shipped.get("pushed")
        )

    def retry():
        if current() and not panel._shipping:
            return set_project_mode(panel, ship.TEAM, done=finished, recovery=True)

    def finished(message):
        if not current():
            return
        if message or project_mode(panel) != ship.TEAM:
            panel._add_system_message(
                (message or "Could not switch to Team.") + f" Commit {sha[:12]} stays local."
            )
            panel._publication_buttons = _add_actions(panel, [("Retry Team setup", retry)])
            return
        preview = replace(plan.preview, mode=ship.TEAM, commits=(sha, *plan.preview.commits))
        label = action_label(ship.BRANCH_PR, None, True, preview)
        panel._add_system_message(
            f"The commit stays on `{op.facts.branch}`. **{label}** creates a branch at `{sha[:12]}`."
        )

        facts = confirmed_checkout or replace(op.facts, head=sha)
        status = _register_publication(
            panel, facts, preview, [ship.BRANCH_PR], current, approved={}, recovery=True
        )

        def publish():
            return status.request(
                panel,
                state,
                ship.BRANCH_PR,
                None,
                conversation=op.conversation,
                existing=True,
                included=plan.templates,
                preview=preview,
            )

        panel._publication_buttons = _add_actions(panel, [(label, publish)])

    retry()


async def _open_pr(op, branch: str, plan: Plan, *, guard=None) -> None:
    panel, state, conversation, facts = op.panel, op.state, op.conversation, op.facts
    await op.checkout(branch, state.shipped["commit"])
    if guard:
        guard()
    preview = plan.preview
    link = "https://" + preview.target if facts.fork else ""
    if not facts.fork and publication.repository(facts.remote_url):
        link = ship.compare_url(facts.remote_url, preview.default, branch, lab=preview.lab)
    if (
        preview.manual
        or (preview.lab and (not shutil.which("glab") or not plan.pr_title))
        or (not preview.lab and (not facts.gh or not publication.repository(facts.remote_url)))
    ):
        message = (
            "**Merge request not opened** · install or sign in with glab, or continue on GitLab."
            if preview.lab
            else "**Pull request not opened** · install or sign in with the GitHub CLI (`gh`), or continue on GitHub."
        )
        panel._add_system_message(
            message + (f" Open it here: {link}" if link else " Open it on your Git host.")
        )
        return
    try:
        url = await asyncio.to_thread(
            publication.verified_create,
            op.root,
            facts,
            preview,
            branch,
            state.shipped["commit"],
            plan.pr_title,
            plan.pr_body,
            plan.draft,
        )
    except ship.ShipError as error:
        op.check()
        _failure(panel, error)
        if link:
            panel._add_system_message(
                f"The branch is pushed. Check for an existing request before retrying. {link}"
            )
        return
    state.shipped.update(pr=url, pending_request=False)
    await _save(panel, state, conversation)
    op.check()
    panel._add_system_message(
        ("**Merge request opened**" if preview.lab else "**Pull request opened**") + f" · {url}"
    )


def _offer_release(op, facts, doc):
    op.panel._release_offer = (op, facts, doc, None)
    if problem := published.eligibility(op.state, "release"):
        op.panel._add_system_message("Release blocked · " + problem)
        return
    from polyglot_ai.ui.panels.chat_review_loop import _add_actions

    panel, state = op.panel, op.state
    panel._add_system_message(
        f"**Release?** {doc[0]} describes this project's release. **Release…** asks "
        f"{_names(panel, state).get(state.builder_id, 'the builder')} to follow it in Agent "
        "mode. The loop doesn't review the release steps."
    )
    button = _add_actions(
        panel, [("Release…", lambda: release(panel, state, facts, doc, op.conversation))]
    )[0]
    panel._release_offer = (op, facts, doc, button)


def release(panel, state, facts, doc, conversation) -> bool:
    from polyglot_ai.core.async_utils import safe_task

    if (
        not facts.on_default
        or state.shipped.get("release")
        or state.shipped.get("branch") != facts.branch
        or state.shipped.get("commit") != facts.head
    ):
        return False
    if problem := published.eligibility(state, "release"):
        if _current(panel, state, conversation):
            panel._add_system_message("Release blocked · " + problem)
        return False
    op = _reserve(panel, state, facts, conversation)
    if not op:
        return False
    safe_task(
        _release_checked(op, doc, published.evidence_key(state)), name="review_loop_check_release"
    )
    return True


async def _release_checked(op, doc, evidence):
    from polyglot_ai.core.ai.models import Message
    from polyglot_ai.core.async_utils import safe_task

    panel, state = op.panel, op.state
    try:
        op.check()
        current = await op.checkout(state.shipped["branch"], state.shipped["commit"])
        if not current.on_default:
            raise ship.ShipError("Release requires the default branch.")
        latest = await asyncio.to_thread(ship.release_snapshot, op.root)
        op.check()
        if latest != doc:
            panel._add_system_message(
                "Release stopped. The release instructions changed. Inspect them before confirming again."
            )
            if latest:
                _offer_release(op, current, latest)
            return
        await asyncio.to_thread(ship.verify_release_checkout, op.root, doc[0])
        await op.checkout(state.shipped["branch"], state.shipped["commit"])
        if evidence != published.evidence_key(state):
            raise ship.ShipError("Verification changed. Confirm the release again.")
        if problem := published.eligibility(state, "release"):
            raise ship.ShipError("Release blocked · " + problem)
        doc = doc[0]
    except (ship.ShipError, OSError, subprocess.SubprocessError) as error:
        if _current(panel, state, op.conversation):
            panel._add_system_message(f"Release stopped. {error}")
            bound = getattr(panel, "_release_offer", None)
            if (
                bound
                and bound[0].state is state
                and bound[2] == doc
                and bound[3]
                and not published.eligibility(state, "release")
            ):
                from PyQt6 import sip

                if not sip.isdeleted(bound[3]):
                    bound[3].setEnabled(True)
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


def saved_repositories(settings):
    return sorted(
        {
            data["repository"]
            for key, data in settings.items()
            if isinstance(data, dict)
            and isinstance(data.get("repository"), str)
            and data["repository"]
            and key == repo_key(data["repository"]) + ".rules"
        },
        key=str.casefold,
    )


class _PolicyDialog(QDialog):
    saving = False

    def reject(self):
        if not self.saving:
            super().reject()


def manage_policies(panel):
    from PyQt6.QtWidgets import QLineEdit, QListWidget, QMessageBox, QPushButton, QVBoxLayout
    from .chat_ship_dialog import _label

    settings = getattr(panel.window(), "_settings", None)
    repos = saved_repositories(settings.get_all()) if settings else []
    if not repos:
        panel._add_system_message("Save a repository policy from a checkout or request card first.")
        return
    dialog = _PolicyDialog(panel)
    dialog.setWindowTitle("Saved repository policies")
    dialog.resize(470, 370)
    layout = QVBoxLayout(dialog)
    search = QLineEdit()
    search.setPlaceholderText("Search by host, owner or repository")
    listing = QListWidget()
    edit = QPushButton("Edit policy")
    remove = QPushButton("Remove policy…")
    error = _label("")
    for widget in (search, listing, edit, remove, error):
        layout.addWidget(widget)

    def filter_list(text):
        listing.clear()
        listing.addItems([r for r in repos if text.casefold() in r.casefold()])
        listing.setCurrentRow(0)
        edit.setEnabled(bool(listing.count()))
        remove.setEnabled(bool(listing.count()))

    def open_selected():
        if item := listing.currentItem():
            dialog.accept()
            edit_policy(panel, target=item.text())

    def removed(message):
        dialog.saving = False
        dialog.setEnabled(True)
        if message:
            error.setText(message)
            return
        repos[:] = saved_repositories(settings.get_all())
        if not repos:
            dialog.accept()
        else:
            filter_list(search.text())

    def remove_selected():
        item = listing.currentItem()
        if not item:
            return
        repo = item.text()
        if (
            QMessageBox.question(
                dialog,
                "Remove repository policy",
                f"Delete saved rules, provider and history for {repo} on this computer? All checkouts will use strict Team defaults. Custom groups will be removed. Local publication preferences stay in place.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        key = repo_key(repo)
        keys = [
            key,
            key + ".rules",
            key + ".history",
            *(key + ".policy." + m for m in (ship.SOLO, ship.TEAM, ship.FORK)),
        ]
        dialog.saving = True
        dialog.setEnabled(False)
        save_preferences(panel, {}, remove=keys, done=removed)

    filter_list("")
    search.textChanged.connect(filter_list)
    edit.clicked.connect(open_selected)
    listing.itemDoubleClicked.connect(lambda *_: open_selected())
    remove.clicked.connect(remove_selected)
    dialog.finished.connect(dialog.deleteLater)
    dialog.open()
    return dialog


def save_preferences(panel, changes, *, remove=(), done=None, recovery=False, included=None):
    """Keep publication decisions pinned to the last fully persisted policy."""
    from .chat_merge import Card
    from polyglot_ai.core.async_utils import safe_task
    from PyQt6 import sip

    if getattr(panel, "_policy_saving", False) or (
        getattr(panel, "_shipping", False) and not recovery
    ):
        message = "Wait for the current operation to finish before changing policy."
        if done:
            done(message)
        else:
            panel._add_system_message(message)
        return False

    owner = getattr(panel, "_saved_loop", None)
    if included is None:
        included = _selected_templates(panel)
    panel._policy_saving = True
    panel._publication_generation = getattr(panel, "_publication_generation", 0) + 1
    _retire_preview(panel)
    for card in panel.findChildren(Card):
        if card.current():
            card.controls()

    def finish(message=""):
        if sip.isdeleted(panel):
            return
        panel._policy_saving = False
        if done:
            done(message)
        elif message:
            panel._add_system_message(message)
        for card in panel.findChildren(Card):
            if card.current():
                card.update_cleanup()
                card.controls()
                if not message:
                    card.reload()
        state = getattr(panel, "_saved_loop", None)
        if (
            not recovery
            and state
            and not state.shipped.get("pushed")
            and state.approved
            and _current(panel, state, panel._current_conversation)
        ):
            scheduled = getattr(panel, "_publication_selection", None)

            async def renew():
                if scheduled is getattr(panel, "_publication_selection", None):
                    await show_card(panel, state, included=included if state is owner else ())

            safe_task(renew(), name="refresh_publication")

    settings = getattr(panel.window(), "_settings", None)
    if settings is None:
        for k, v in changes.items():
            panel._save_setting(k, v)
        finish()
        return True

    async def save():
        try:
            if remove:
                await settings.delete_many(remove)
            else:
                await settings.set_many(changes)
        except Exception:
            logger.exception("Could not save repository preferences")
            finish("Policy was not saved. Your previous settings still apply. Try again.")
        else:
            finish()

    safe_task(save(), name="save_repository_preferences")
    return True


def _policy_changes(before, after):
    """Display effective values, including defaults absent from older settings."""
    labels = dict(
        local="Local checks",
        ci="Remote CI",
        approval="Independent human approval",
        latest="Latest revision approval",
        partial="Allow partial AI coverage",
        method="Merge method",
        provider="Provider",
        direct="Direct default push",
        cleanup="Branch cleanup",
        include_body="Commit description",
        prefix="Commit prefix",
    )

    def shown(value):
        if isinstance(value, bool):
            return "On" if value else "Off"
        return value or "None"

    changes = [
        f"{label} · {shown(before.get(k))} → {shown(after.get(k))}"
        for k, label in labels.items()
        if before.get(k) != after.get(k)
    ]
    old, new = (
        dict.fromkeys(x.strip() for x in record.get("groups", "").splitlines() if x.strip())
        for record in (before, after)
    )
    changes.extend(f"Reviewer group · {line} → Removed" for line in old if line not in new)
    changes.extend(f"Reviewer group · None → {line}" for line in new if line not in old)
    return changes


def _rule_values(policy, provider, repo):
    return dict(
        repository=repo,
        provider=provider,
        **{
            key: getattr(policy, key)
            for key in ("local", "ci", "approval", "latest", "partial", "method", "groups")
        },
    )


def _checked_time(when):
    return when.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z") if when else "unknown"


def _comparison(label, before, after):
    def describe(value):
        return "Unknown" if value is None else "Allowed" if value else "Blocked"

    return f"{label} · {describe(before)} → {describe(after)}"


def _same_checkout(a, b):
    """A background fetch moves the ahead and behind counts, not the checkout."""
    # A repository policy can exist without a local checkout. Losing or
    # gaining a checkout still invalidates the comparison.
    if a is None or b is None:
        return a is b
    return replace(a, ahead=0, behind=0) == replace(b, ahead=0, behind=0)


@dataclass
class PublicationStatus:
    """One approved preview shared by chat, protected-push recovery and policy."""

    facts: ship.GitFacts
    policy_facts: ship.GitFacts
    routes: tuple[str, ...]
    active: Callable[[], bool]
    approved: dict
    workflow: str | None
    default: str
    created: datetime
    problem: str = ""
    recovery: bool = False
    file_problem: str = ""
    request_name: str = ""
    request_target: str = ""
    committed: bool = False

    def current(self, panel):
        return (
            panel._publication_status is self
            and self.active()
            and project_mode(panel) == self.workflow
        )

    def reason(self, panel, checkout):
        if not self.current(panel):
            return "Preview no longer active"
        if expired(self.created):
            return "Preview expired. Refresh the destination"
        if not _same_checkout(checkout, self.policy_facts):
            return "Checkout changed. Refresh the destination"
        if (
            panel._shipping
            or panel._workflow_running
            or panel._streaming
            or getattr(panel, "_policy_saving", False)
        ):
            return "Another operation is running"
        return self.file_problem

    def request(self, panel, state, route, pr, **options):
        """Reserve before yielding, then gate confirmation on fresh local evidence."""
        from polyglot_ai.core.async_utils import safe_task

        if route not in self.routes or not self.current(panel):
            return False
        op = _reserve(panel, state, self.facts, options["conversation"])
        if op:
            panel._publication_selection = object()
            panel._publication_checking = True
            safe_task(self._preflight(op, route, pr, options), name="publication_preflight")
        # _add_actions must leave the buttons usable on cancellation or retry.
        return False

    async def _preflight(self, op, route, pr, options):
        panel, state = op.panel, op.state
        try:
            checkout = await asyncio.to_thread(
                ship.read_facts, op.root, **({"fork": True} if self.facts.fork else {})
            )
            if _same_checkout(checkout, self.facts) and not _same_checkout(
                self.policy_facts, self.facts
            ):
                checkout = await asyncio.to_thread(ship.read_facts, op.root, fork=True)
            changed = await self.check_files(op.root)
        except (OSError, subprocess.SubprocessError, ship.ShipError):
            if self.current(panel):
                panel._add_system_message("Cannot verify checkout. Refresh the destination.")
            return
        finally:
            panel._publication_checking = False
            _unlock(panel)
        if not self.current(panel):
            return
        if expired(self.created):
            panel._add_system_message(
                "Publication preview expired. Review the refreshed destination."
            )
            await show_card(panel, state)
            return
        if not _same_checkout(checkout, self.policy_facts):
            panel._add_system_message(
                "**Publication paused** · "
                + (
                    ship.ssh_problem(checkout)
                    or "Checkout changed. Check the refreshed destination."
                )
            )
            await show_card(panel, state)
            return
        reason = self.reason(panel, checkout)
        if reason or changed or changed is None:
            if changed is None:
                reason = "Could not verify approved files. Retry verification."
            elif changed:
                reason = "changed since the review: " + ", ".join(changed[:10]) + ". Review again."
            panel._add_system_message("**Publication paused** · " + reason)
            return
        if not options["existing"] and (
            any(name not in state.approved for name in options["included"])
            or _approved_paths(state, options["included"]) != self.approved
        ):
            panel._add_system_message("Approval changed. Refresh the destination.")
            return
        if await start(panel, state, route, self.facts, pr, upstream=self.policy_facts, **options):
            for button in panel._publication_buttons:
                button.setEnabled(False)

    async def check_files(self, root):
        if not self.approved:
            return []
        try:
            changed = await asyncio.to_thread(ship.stale, root, self.approved)
            self.file_problem = "Review required — files changed since approval" if changed else ""
            return changed
        except (OSError, subprocess.SubprocessError, ship.ShipError):
            self.file_problem = "Could not verify approved files"
            return None

    def describe(self, kind):
        if kind == "commit":
            if ship.COMMIT in self.routes:
                return "Available"
            return (
                "Already committed" if self.committed else "No eligible files · Inspect templates"
            )
        if kind == "request":
            if self.request_name:
                recovery = (
                    "Push updates to it"
                    if ship.PUSH_PR in self.routes
                    else "Review the existing request"
                )
                return f"{self.request_name} already exists · {recovery}"
            if self.problem:
                return self.problem + " · Refresh destination"
            if not self.request_target:
                return "No verified request destination · Check connection and remotes"
            if any(r in self.routes for r in (ship.COMMIT_PR, ship.BRANCH_PR)):
                return "Confirmation available"
            return "No request route · Review branch and workflow"
        direct = self.default and self.facts.branch == self.default
        if kind == "direct":
            if ship.COMMIT_PUSH in self.routes and direct:
                return "Confirmation available"
            return self.problem or (
                "Currently on a feature branch"
                if self.default and not direct
                else "Verification required"
            )
        if self.recovery:
            return "Confirmation available · Protected branch recovery"
        if any(r in self.routes for r in (ship.PUSH_PR, ship.COMMIT_PR, ship.BRANCH_PR)) or (
            ship.COMMIT_PUSH in self.routes and self.default and not direct
        ):
            return "Confirmation available"
        return self.problem or "Verification required"


def _register_publication(
    panel,
    facts,
    preview,
    routes,
    active,
    *,
    approved,
    problem="",
    recovery=False,
    policy_facts=None,
    committed=False,
):
    status = PublicationStatus(
        facts=facts,
        policy_facts=policy_facts or facts,
        routes=tuple(routes),
        active=active,
        approved={path: list(mark) if mark else mark for path, mark in approved.items()},
        workflow=project_mode(panel),
        default=preview.source_default if preview else "",
        created=datetime.now(timezone.utc),
        problem=problem,
        recovery=recovery,
        request_target=preview.target if preview else "",
        committed=committed or recovery,
        request_name=ship.request_name(preview.request.pair, short=True)
        if preview and preview.request
        else "",
    )
    _retire_preview(panel)
    panel._publication_status = status
    return status


def _publication_lines(checkout, current, proposed, fork_verified, panel, stale_reason=""):
    # Local permission is distinct from remote write access or an approved change.
    usable = bool(checkout and checkout.branch and not checkout.busy)
    commit = usable if checkout else None
    feature = usable if checkout else None
    if feature and checkout.fork and not fork_verified:
        feature = None

    status = getattr(panel, "_publication_status", None)

    def availability(kind):
        if not status or not status.current(panel):
            return (
                "No active preview"
                if kind == "commit"
                else "Verification required · No active preview"
            )
        if stale_reason:
            return stale_reason + " Refresh all."
        if kind != "commit" and status.problem:
            return status.problem
        reason = status.reason(panel, checkout)
        if reason and reason == status.file_problem and not reason.startswith("Checking"):
            return reason + " · Review changes, then Refresh all"
        return reason or status.describe(kind)

    def direct(policy):
        if not policy.direct or (checkout and not usable):
            return False
        return True if checkout else None

    return [
        "Checkout permissions · Current → Proposed",
        _comparison("Commit locally", commit, commit),
        _comparison("Direct default push", direct(current), direct(proposed)),
        _comparison("Feature branch push", feature, feature),
        _comparison("Offer local branch cleanup", current.cleanup, proposed.cleanup),
        "Available now · Publication previews",
        "Local commit · " + availability("commit"),
        "Direct default push · "
        + (
            availability("direct")
            if current.direct
            else "Blocked by policy · Direct pushes disabled · Use a feature branch"
        ),
        "Feature branch push · " + availability("feature"),
        "Create PR/MR · " + availability("request"),
        "Git credentials and host protections are checked separately.",
    ]


def _readiness_lines(card, current, proposed, status):
    before, rows = card.readiness(current), card.readiness(proposed)

    def decisions(checks):
        return merge_gate.eligibility(status, any(reason for _, reason in checks))

    old_merge, old_queue = decisions(before)
    new_merge, new_queue = decisions(rows)

    def verdict(enabled):
        return "Ready to merge" if enabled else "Merge blocked"

    manual = card.manual_method

    def effective(policy):
        chosen = publication.effective_method(status.methods, policy.method, manual)
        return status.method_description(chosen) if chosen else "unavailable"

    lines = [
        card.url,
        f"Request · @{status.account} · {status.source} → {status.target} · {status.head[:12]}",
        f"Current · {verdict(old_merge)} · {effective(current)}",
        f"Proposed · {verdict(new_merge)} · {effective(proposed)}",
        "Request actions · Current → Proposed",
        _comparison("Merge immediately", old_merge, new_merge),
        _comparison("Enable auto-merge", old_queue, new_queue),
        "Host requirements",
        "CI and approvals checked · " + _checked_time(card.status_checked_at),
        f"Independent approvals · {status.approvals} · Current revision {status.current_approvals}",
        f"CI {status.ci} · Reviews {status.reviews} · {status.state}",
        "Available methods · " + (", ".join(status.methods) or "none"),
    ]
    if not new_merge or not new_queue:
        local_reasons = [label for label, reason in rows if reason]
        if not new_merge:
            lines.append(
                "Immediate merge · "
                + ", ".join([*local_reasons, *status.blockers] or ["Host merge unavailable"])
            )
        if not new_queue:
            lines.append(
                "Auto-merge · "
                + ", ".join(local_reasons or ["Host does not currently offer auto-merge"])
            )
        lines.append("Resolve the listed blockers, then use Refresh all to recheck the request.")
    if status.project_method:
        lines.append("Host project method · " + status.project_method)
    if status.ready:
        lines.append("✓ Host permits merge")
    else:
        lines.extend(
            "✗ " + b
            for b in status.blockers or ("Queued" if status.queued else "Host merge unavailable",)
        )
    lines.append("Local policy and review evidence · Proposed")
    if proposed.method != "repository" and proposed.method not in status.methods:
        lines.append(f"Preferred method {proposed.method} unavailable")
    if manual and manual in status.methods:
        lines.append("Manual selection · " + manual)
    for label, reason in rows:
        lines.append(f"✗ {label} · {reason}" if reason else f"✓ {label}")
    for title, left, right in (("New blocker", rows, before), ("Resolved blocker", before, rows)):
        for label, reason in left:
            if reason and (label, reason) not in right:
                lines.append(f"{title} · {label} · {reason}")
    if (
        card.review
        and proposed.partial
        and card.review.gaps()
        and not card.review.evidence_problems()
    ):
        lines.append("Partial AI coverage requires confirmation.")
    if getattr(card, "state", None) and proposed.partial:
        from polyglot_ai.core.review.loop import patch_status, valid_manifest

        if valid_manifest(card.state) and patch_status(card.state)[1]:
            lines.append("Partial AI coverage requires confirmation.")
    return lines


def edit_policy(panel, *, target="", card=None, _draft=None):
    """One destination policy, with separate checkout-only publication preferences."""
    from PyQt6.QtWidgets import (
        QDialogButtonBox,
        QVBoxLayout,
        QCheckBox,
        QComboBox,
        QTabWidget,
        QWidget,
        QLineEdit,
        QPlainTextEdit,
        QScrollArea,
        QPushButton,
        QMessageBox,
    )
    from .chat_ship_dialog import _label

    key = mode_key(panel)
    if not key and not target:
        return
    workflow = project_mode(panel)
    root = panel._get_project_root()
    repo, problem = (target, "") if target else repository_resolution(root, workflow)

    def review_config():
        from PyQt6.QtCore import Qt
        from polyglot_ai.core.review import ssh_trust

        def current():
            return root == panel._get_project_root() and workflow == project_mode(panel)

        if not current():
            return False
        try:
            facts = (
                ship.read_facts(root, fork=True) if workflow == ship.FORK else ship.read_facts(root)
            )
        except (OSError, subprocess.SubprocessError, ship.ShipError):
            return True  # Refresh the diagnostic.
        request = facts.ssh_request
        if facts.push_problem != ship.SSH_TRUST or request is None:
            return True
        box = QMessageBox(dialog)
        box.setWindowTitle("Trust SSH configuration?")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(
            "OpenSSH can run local commands while checking these files. "
            "Inspect every file before trusting it. Trust applies only to this checkout "
            "until the app closes or the configuration changes.\n\n" + "\n".join(request.files)
        )
        trust = box.addButton("Trust for this session", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel)
        style_actions(box, trust)
        box.exec()
        if box.clickedButton() is not trust or not current():
            return False
        try:
            fresh = (
                ship.read_facts(root, fork=True) if workflow == ship.FORK else ship.read_facts(root)
            )
        except (OSError, subprocess.SubprocessError, ship.ShipError):
            return True
        if not _same_checkout(facts, fresh) or fresh.ssh_request != request:
            return True  # Refresh without trusting a superseded request.
        ssh_trust.approve(request)
        return True

    if problem in ship.SSH_PROBLEMS:
        # Do not turn an unresolved repository into a writable local-only form.
        dialog = _PolicyDialog(panel)
        dialog.setWindowTitle("Repository policy")
        layout = QVBoxLayout(dialog)
        status = _label(problem)
        status.setObjectName("providerStatus")
        layout.addWidget(status)
        layout.addWidget(
            _label("Repository rules are unavailable. Local preferences remain unchanged.")
        )
        trust_config = QPushButton("Review SSH configuration…")
        trust_config.setVisible(problem == ship.SSH_TRUST)
        layout.addWidget(trust_config)
        refresh = QPushButton("Refresh all")
        layout.addWidget(refresh)
        actions = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        style_actions(actions, actions.button(QDialogButtonBox.StandardButton.Save))
        actions.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
        actions.rejected.connect(dialog.reject)
        layout.addWidget(actions)

        def retry_policy():
            if root != panel._get_project_root() or workflow != project_mode(panel):
                status.setText("Project or workflow changed. Reopen repository policy.")
                return
            destination, reason = repository_resolution(root, workflow)
            if not destination:
                status.setText(reason)
                trust_config.setVisible(reason == ship.SSH_TRUST)
                return
            dialog.reject()
            edit_policy(panel, card=card, _draft=_draft)

        trust_config.clicked.connect(lambda: review_config() and retry_policy())
        refresh.clicked.connect(retry_policy)
        dialog.finished.connect(dialog.deleteLater)
        dialog.open()
        return dialog
    shared = repo_key(repo) if repo else ""
    local = policy(panel, workflow)
    current, source = repository_rules(panel, repo) if repo else (local, "Checkout preferences")
    original_provider = provider_for(panel, repo)
    original = _rule_values(current, original_provider, repo)
    history = panel._setting(shared + ".history") if shared else None
    history = [
        item
        for item in (history if isinstance(history, list) else [])
        if isinstance(item, dict)
        and isinstance(item.get("rules"), dict)
        and isinstance(item["rules"].get("repository"), str)
        and item["rules"]["repository"].casefold() == repo.casefold()
        and isinstance(item.get("time"), str)
    ][:10]
    from .chat_merge import Card

    matches = []
    if repo:
        matches = [
            c
            for c in panel.findChildren(Card)
            if c.current() and publication.destination(c.url).casefold() == repo.casefold()
        ]
        if card is None and len(matches) == 1:
            card = matches[0]
    if card is not None and (
        not repo or publication.destination(card.url).casefold() != repo.casefold()
    ):
        return
    dialog = _PolicyDialog(panel)
    dialog.setWindowTitle("Repository policy")
    dialog.resize(680, 690)
    layout = QVBoxLayout(dialog)
    layout.addWidget(_label(repo or "Local checkout · remote unavailable", bold=True))
    names = {ship.SOLO: "Individual", ship.TEAM: "Team", ship.FORK: "Fork", None: "Ask first"}
    if not target:
        layout.addWidget(
            _label(f"Local publication · {names[workflow]} · Change in Loop → After approval")
        )
    layout.addWidget(
        _label(
            f"Merge rules · {source} · On this computer"
            if repo
            else "Local publication preferences only"
        )
    )
    layout.addWidget(
        _label(
            "Local publication applies to this checkout and workflow. Merge rules, groups and provider apply across checkouts on this computer. Other team members do not inherit these settings. Host protections apply to everyone."
        )
    )
    if not target:

        def view_remotes():
            if root != panel._get_project_root() or not root:
                return
            try:
                facts = (
                    ship.read_facts(root, fork=True)
                    if workflow == ship.FORK
                    else ship.read_facts(root)
                )
            except (OSError, subprocess.SubprocessError, ship.ShipError):
                error.setText("Cannot read Git remotes. Check the current project.")
                return
            rows = [
                f"Push · {facts.remote or 'unconfigured'} · {publication.repository(facts.remote_url) or 'unverified'}"
            ]
            if workflow == ship.FORK:
                rows.append(
                    "Upstream · " + (publication.repository(facts.target_url) or "unverified")
                )
                state = getattr(panel, "_saved_loop", None)
                if state and state.pr_url:
                    rows.append("Reviewed destination · " + publication.destination(state.pr_url))
                rows.append(
                    "Set upstream to the reviewed destination in Git, then refresh the preview."
                )
            QMessageBox.information(dialog, "Git remotes", "\n".join(rows))

        remotes = QPushButton("View Git remotes")
        remotes.clicked.connect(view_remotes)
    tabs = QTabWidget()
    layout.addWidget(tabs)

    def page(title):
        widget = QWidget()
        tabs.addTab(widget, title)
        return QVBoxLayout(widget)

    overview = page("Overview") if repo else None
    publish = page("Local publication") if not target else None
    merge = page("Merge rules")
    reviewers = page("Reviewer groups")
    inputs = {}
    selector = None
    if overview is not None:
        if len(matches) > 1:
            selector = QComboBox()
            selector.setObjectName("policyRequest")
            selector.setAccessibleName("Evaluate policy against")
            selector.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            selector.addItem("Select a request…")
            for item in matches:
                link = publication.gitlab.parse_link(item.url)
                number = (
                    f"MR !{link[3]}"
                    if link
                    else f"PR #{publication.github.parse_link(item.url)[3]}"
                )
                title = getattr(getattr(item.review, "pr", None), "title", "")
                title = " ".join(title.split())[:60] if title else ""
                kind = "Loop" if item.state else "Review"
                selector.addItem(
                    f"{number} · {item.head[:10]} · {kind}" + (f" · {title}" if title else "")
                )
            selector.setCurrentIndex(matches.index(card) + 1 if card in matches else 0)
            overview.addWidget(_label("Evaluate policy against"))
            overview.addWidget(selector)
        provider = QComboBox()
        for label, value in [
            ("Automatic", "automatic"),
            ("GitHub", "github"),
            ("GitLab", "gitlab"),
        ]:
            provider.addItem(label, value)
        provider.setObjectName("repositoryProvider")
        provider.setCurrentIndex(provider.findData(original_provider))
        overview.addWidget(_label("Provider for local Git remotes"))
        overview.addWidget(provider)
        from PyQt6.QtWidgets import QHBoxLayout
        from PyQt6.QtCore import QTimer
        from PyQt6 import sip
        from polyglot_ai.core.async_utils import safe_task

        tools = QHBoxLayout()
        connection = _label()
        connection.setObjectName("providerStatus")
        tools.addWidget(connection, 1)
        probe = QPushButton("Check connection")
        tools.addWidget(probe)
        overview.addLayout(tools)

        def connection_lab(value):
            if card is not None:
                return bool(publication.gitlab.parse_link(card.url))
            return publication.is_gitlab(repo, value)

        def context():
            if target or not root:
                return None
            try:
                f = (
                    ship.read_facts(root, fork=True)
                    if workflow == ship.FORK
                    else ship.read_facts(root)
                )
                if ship.ssh_problem(f):
                    return f
                if (
                    f.repo
                    and not f.push_problem
                    and publication.repository(f.target_url).casefold() == repo.casefold()
                ):
                    return f
            except (OSError, subprocess.SubprocessError, ship.ShipError):
                pass

        checkout = context()
        stale_reason = ship.ssh_problem(checkout)
        if stale_reason:
            checkout = None
        checkout_time = datetime.now(timezone.utc) if checkout else None
        fork_verified = False
        verified_at = None
        actor_name = ""
        connection_generation = 0
        checking = False

        def invalidate(fresh=None):
            nonlocal stale_reason, checkout_time
            stale_reason = ship.ssh_problem(fresh) or "Checkout changed."
            checkout_time = None
            provider_status()
            update(clear=False)

        async def refresh_checkout(explicit, selected):
            nonlocal checkout, checkout_time, stale_reason, checking
            try:
                fresh = await asyncio.to_thread(context) if not target else None
                if sip.isdeleted(dialog) or not dialog.isVisible():
                    return
                if ship.ssh_problem(fresh):
                    invalidate(fresh)
                    error.setText(stale_reason + " Refresh all before saving.")
                    return
                publication_status = getattr(panel, "_publication_status", None)
                if (
                    fresh
                    and publication_status
                    and _same_checkout(publication_status.policy_facts, fresh)
                    and publication_status.current(panel)
                ):
                    await publication_status.check_files(root)
                if sip.isdeleted(dialog) or not dialog.isVisible():
                    return
                if not target and (
                    root != panel._get_project_root()
                    or workflow != project_mode(panel)
                    or (checkout is not None and fresh is None)
                ):
                    invalidate()
                    error.setText("Destination or workflow changed. Reopen repository policy.")
                    if explicit and fresh is None:
                        reopen_policy()
                    return
                if not explicit:
                    if not _same_checkout(fresh, checkout):
                        invalidate(fresh)
                    else:
                        update(clear=False)
                    return
                if card is not selected:
                    return
                checkout = fresh
                checkout_time = datetime.now(timezone.utc) if fresh else None
                stale_reason = ""
                provider_status()
                update()
                if card is not None and card.current():
                    card.reload()
                    update(clear=False)
                if probe.isEnabled():
                    probe_login()
            finally:
                checking = False
                if not sip.isdeleted(dialog):
                    refresh.setEnabled(True)

        def start_refresh(explicit=True):
            nonlocal checking
            if checking or dialog.saving or not dialog.isVisible():
                return
            checking = True
            refresh.setEnabled(False)
            safe_task(refresh_checkout(explicit, card), name="policy_refresh")

        def provider_status():
            nonlocal connection_generation, fork_verified, verified_at, actor_name
            actor_name = ""
            connection_generation += 1
            fork_verified = False
            verified_at = None
            if stale_reason:
                probe.setEnabled(False)
                connection.setText(stale_reason + " Refresh all before saving.")
                return
            if card is None and publication.git_only_host(repo, provider.currentData()):
                connection.setText("Git only · Manage requests on the hosting site.")
                probe.setEnabled(False)
                return
            cli = "glab" if connection_lab(provider.currentData()) else "gh"
            installed = bool(shutil.which(cli))
            connection.setText(
                ("Request · " if card is not None else "")
                + f"{cli} · "
                + ("installed · login unchecked" if installed else "not installed")
            )
            probe.setEnabled(installed and not stale_reason)

        async def check_connection(value, generation):
            nonlocal fork_verified, verified_at, actor_name
            verified = False
            lab = connection_lab(value)
            cli = "glab" if lab else "gh"
            try:
                if checkout and checkout.fork and lab == publication.is_gitlab(repo, value):
                    identity = await asyncio.to_thread(
                        publication.verify_fork,
                        publication.repository(checkout.remote_url),
                        repo,
                        lab,
                    )
                    fresh = await asyncio.to_thread(context)
                    if sip.isdeleted(dialog):
                        return
                    if (
                        not _same_checkout(fresh, checkout)
                        or panel._get_project_root() != root
                        or project_mode(panel) != workflow
                    ):
                        if generation == connection_generation:
                            invalidate(fresh)
                        return
                    actor = identity.account
                    verified = True
                    result = f"@{identity.account} · fork and write access verified"
                else:
                    actor = await asyncio.to_thread(
                        publication.current_actor, repo.split("/")[0], lab
                    )
                    result = f"Signed in as @{actor}"
            except (publication.Error, OSError, subprocess.SubprocessError):
                result = "Connection or access unverified. Check the CLI and host."
                checked_at = None
            else:
                checked_at = datetime.now(timezone.utc)
            if (
                not sip.isdeleted(dialog)
                and generation == connection_generation
                and provider.currentData() == value
            ):
                # CLI identity is shared across repositories on this provider/host.
                # A dialog can have several matching cards and no selected request.
                for sibling in panel.findChildren(Card):
                    host = publication.destination(sibling.url).split("/")[0]
                    if (
                        sibling.current()
                        and host.casefold() == repo.split("/")[0].casefold()
                        and bool(publication.gitlab.parse_link(sibling.url)) == lab
                    ):
                        sibling.connection_checked(actor if checked_at else "")
                verified_at = checked_at
                actor_name = actor if checked_at else ""
                fork_verified = verified
                if checked_at:
                    result += " · " + _checked_time(checked_at)
                connection.setText(
                    ("Request · " if card is not None else "") + cli + " · " + result
                )
                probe.setEnabled(True)
                update(clear=False)

        def probe_login():
            provider_status()
            update(clear=False)
            connection.setText("Checking login…")
            probe.setEnabled(False)
            safe_task(
                check_connection(provider.currentData(), connection_generation),
                name="policy_provider_status",
            )

        provider.currentIndexChanged.connect(provider_status)
        provider_status()
        probe.clicked.connect(probe_login)
        if history:
            row = QHBoxLayout()
            previous = QComboBox()
            previous.setObjectName("policyHistory")
            from PyQt6.QtWidgets import QSizePolicy

            previous.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            previous.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            newer = original
            for item in history:
                record = item["rules"]
                old = _rule_values(
                    publication.Policy.for_mode(ship.TEAM, record),
                    record.get("provider", "automatic"),
                    repo,
                )
                delta = _policy_changes(old, newer)
                title = delta[0] if delta else "Saved rules"
                if len(delta) > 1:
                    title += f" (+{len(delta) - 1})"
                previous.addItem(item["time"] + " · " + title, old)
                newer = old
            overview.addWidget(_label("Policy history · changes made at each save"))
            overview.addWidget(previous)
            compare = QPushButton("Compare")
            row.addWidget(compare)
            restore = QPushButton("Restore previous rules")
            row.addWidget(restore)
            overview.addLayout(row)
            restore.clicked.connect(lambda: restore_rules(previous.currentData()))

            def compare_history():
                changes = _policy_changes(original, previous.currentData())
                view = _PolicyDialog(dialog)
                view.setWindowTitle("Current → Previous rules")
                body = QVBoxLayout(view)
                detail = QPlainTextEdit("\n".join(changes) or "No differences")
                detail.setReadOnly(True)
                body.addWidget(detail)
                close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
                close.rejected.connect(view.reject)
                body.addWidget(close)
                view.resize(510, 310)
                view.finished.connect(view.deleteLater)
                view.open()

            compare.clicked.connect(compare_history)
        refresh = QPushButton("Refresh all")
        refresh.clicked.connect(lambda: start_refresh())
        tools_row = QHBoxLayout()
        tools_row.addWidget(refresh)
        trust_config = QPushButton("Review SSH configuration…")
        trust_config.clicked.connect(lambda: review_config() and start_refresh())
        tools_row.addWidget(trust_config)
        host_button = QPushButton("View on host")
        host_button.setEnabled(ship.repository_identity(repo).casefold() == repo.casefold())

        def visit():
            from PyQt6.QtCore import QUrl
            from PyQt6.QtGui import QDesktopServices

            QDesktopServices.openUrl(QUrl("https://" + repo))

        host_button.clicked.connect(visit)
        tools_row.addWidget(host_button)
        if not target:
            tools_row.addWidget(remotes)
        overview.addLayout(tools_row)
        overview.addWidget(_label("Effective requirements", bold=True))
        summary = _label()
        summary.setObjectName("policySummary")
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        details = QWidget()
        body = QVBoxLayout(details)
        body.setContentsMargins(4, 4, 4, 4)
        from .arduino_widgets import FlowLayout

        recovery = FlowLayout(6)
        body.addLayout(recovery)
        body.addWidget(summary)
        body.addStretch()
        scroll.setWidget(details)

        def recovery_button(label, callback):
            button = QPushButton(label)
            button.clicked.connect(callback)
            recovery.addWidget(button)
            return button

        def request_page(checks=False):
            if not card or not card.current():
                return
            from PyQt6.QtCore import QUrl
            from PyQt6.QtGui import QDesktopServices

            lab = publication.gitlab.parse_link(card.url)
            host, owner, repo_name, number = lab or publication.github.parse_link(card.url)
            path = "-/merge_requests" if lab else "pull"
            url = f"https://{host}/{owner}/{repo_name}/{path}/{number}"
            if checks:
                url += "/pipelines" if lab else "/checks"
            QDesktopServices.openUrl(QUrl(url))

        def review_request():
            if card and card.current() and card.again.isEnabled():
                from . import chat_pr_review

                depth = card.review.depth if card.review else card.state.config.depth
                chat_pr_review.begin(panel, card.url, depth, again=False)

        def refresh_destination():
            state = getattr(panel, "_saved_loop", None)
            if (
                not target
                and state
                and root == panel._get_project_root()
                and workflow == project_mode(panel)
                and not panel._workflow_running
                and not panel._streaming
                and not panel._shipping
                and _current(panel, state, panel._current_conversation)
            ):

                async def regenerate():
                    await show_card(panel, state)
                    refreshed = getattr(panel, "_publication_status", None)
                    if refreshed and refreshed.current(panel):
                        await refreshed.check_files(root)
                    if not sip.isdeleted(dialog) and dialog.isVisible():
                        update(clear=False)

                safe_task(regenerate(), name="policy_destination")

        from .chat_review_loop import _open_changes

        review_files = recovery_button("Review changes", lambda: _open_changes(panel))
        refresh_preview = recovery_button("Refresh destination", refresh_destination)
        reviewers_link = recovery_button("View reviewers", lambda: request_page())
        checks_link = recovery_button("View checks", lambda: request_page(True))
        full_review = recovery_button("Review full PR", review_request)

        overview.addWidget(scroll, 1)
        overview.addWidget(
            _label(
                "All checkouts and pasted requests for this destination use these rules. Local workflow changes leave them in place."
            )
        )

    def check(container, name, text, value):
        box = QCheckBox(text)
        box.setChecked(value)
        inputs[name] = box
        container.addWidget(box)

    if publish is not None:
        if not repo:
            publish.addWidget(remotes)
        check(publish, "direct", "Allow direct default branch pushes", local.direct)
        inputs["direct"].setEnabled(workflow == ship.SOLO)
        if workflow is None:
            publish.addWidget(
                _label(
                    "These preferences apply to workflows without saved settings. Direct pushes follow the workflow you choose."
                )
            )
        check(publish, "cleanup", "Offer local feature branch cleanup after merge", local.cleanup)
        check(
            publish, "include_body", "Include the suggested commit description", local.include_body
        )
        publish.addWidget(_label("Commit subject prefix"))
        prefix = QLineEdit(local.prefix)
        prefix.setMaxLength(80)
        prefix.setPlaceholderText("Optional, for example [tasks]")
        publish.addWidget(prefix)
        publish.addWidget(
            _label(
                "Ctrl+Alt+K opens a local commit preview. You can edit the message before confirming."
            )
        )
        publish.addStretch()
    for name, text in [
        ("local", "Require passing local checks for loop changes"),
        ("ci", "Require successful remote CI before merging or queuing"),
        ("approval", "Require a human approval from someone other than the author"),
        ("latest", "Require human approval of the latest revision"),
        ("partial", "Allow explicit confirmation of partial AI coverage"),
    ]:
        check(merge, name, text, getattr(current, name))
    merge.addWidget(
        _label(
            "Latest revision requires a verified commit. If GitLab cannot supply it, complete the merge on GitLab."
        )
    )
    merge.addWidget(_label("Preferred merge method"))
    method = QComboBox()
    method.setObjectName("preferredMergeMethod")
    method.addItems(
        ["repository", "squash", "merge", "rebase", "project default", "preserve commits"]
    )
    method.setCurrentText(current.method)
    merge.addWidget(method)
    presets = QComboBox()
    presets.addItems(["Apply a preset…", "Individual", "Team", "Fork"])
    presets.setObjectName("mergePreset")
    merge.addWidget(presets)
    merge.addWidget(
        _label(
            "Fork adds Team checks and preserves upstream requirements. To publish to your fork, choose Fork under After approval."
        )
    )
    merge.addStretch()
    reviewers.addWidget(
        _label(
            "Require one human approval from each line. Enter comma-separated usernames with an optional group name followed by a colon. Leave blank for no additional groups. Membership is managed here and applies to this repository."
        )
    )
    groups = QPlainTextEdit(current.groups)
    groups.setPlaceholderText("Backend: alice, sam\nSecurity: kim, jo")
    reviewers.addWidget(groups)
    reviewers.addWidget(
        _label(
            "The same person can satisfy multiple groups. The latest revision rule also applies to these approvals. Use View CODEOWNERS on the request card to inspect host ownership rules."
        )
    )
    if not repo:
        tabs.setTabEnabled(tabs.indexOf(merge.parentWidget()), False)
        tabs.setTabEnabled(tabs.indexOf(reviewers.parentWidget()), False)
    error = _label("")
    layout.addWidget(error)

    def reopen_policy():
        if root != panel._get_project_root() or workflow != project_mode(panel):
            error.setText("Project or workflow changed. Reopen repository policy.")
            return
        destination, reason = repository_resolution(root, workflow)
        if not destination:
            error.setText(reason)
            if not repo:
                local_trust.setVisible(reason == ship.SSH_TRUST)
            return
        if repo and remote_values() != original:
            if (
                QMessageBox.question(
                    dialog,
                    "Repository changed",
                    "Discard unsaved repository rules and open the new destination? "
                    "Your local publication preferences will be kept.",
                    QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                != QMessageBox.StandardButton.Discard
            ):
                return
        draft = {
            name: inputs[name].isChecked()
            for name in local_fields
            if inputs[name].isChecked() != getattr(local, name)
        }
        if prefix.text() != local.prefix:
            draft["prefix"] = prefix.text()
        if root == panel._get_project_root() and workflow == project_mode(panel):
            if edit_policy(panel, _draft=draft) is not None:
                dialog.reject()

    if not repo:
        local_trust = QPushButton("Review SSH configuration…")
        local_trust.hide()
        layout.addWidget(local_trust)
        reopen = QPushButton("Refresh repository policy…")
        reopen.hide()
        layout.addWidget(reopen)

        local_trust.clicked.connect(lambda: review_config() and reopen_policy())
        reopen.clicked.connect(reopen_policy)
    actions = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Save
        | QDialogButtonBox.StandardButton.Cancel
        | QDialogButtonBox.StandardButton.RestoreDefaults
    )

    style_actions(actions, actions.button(QDialogButtonBox.StandardButton.Save))
    local_fields = {"direct", "include_body", "cleanup"}

    def remote_values():
        return dict(
            {k: v.isChecked() for k, v in inputs.items() if k not in local_fields},
            method=method.currentText(),
            groups=groups.toPlainText().strip(),
            provider=provider.currentData(),
            repository=repo,
        )

    def restore_rules(record):
        saved = publication.Policy.for_mode(ship.TEAM, record)
        for name, box in inputs.items():
            if name not in local_fields:
                box.setChecked(getattr(saved, name))
        method.setCurrentText(saved.method)
        groups.setPlainText(saved.groups)
        provider.setCurrentIndex(max(0, provider.findData(record.get("provider", "automatic"))))

    def update(*_, clear=True):
        if clear:
            error.clear()
        if not repo:
            return
        proposed = publication.Policy.for_mode(ship.TEAM, remote_values())
        lines = [
            box.text()
            for k, box in inputs.items()
            if k not in local_fields and k != "partial" and box.isChecked()
        ]
        if not proposed.partial:
            lines.append("Complete AI review coverage")
        lines.extend("Approval · " + x for x in proposed.groups.splitlines() if x.strip())
        lines.append("Merge method · " + proposed.method)
        before = original.copy()
        after = remote_values()
        if publish is not None:
            before.update({k: getattr(local, k) for k in local_fields}, prefix=local.prefix)
            after.update(
                {k: inputs[k].isChecked() for k in local_fields}, prefix=prefix.text().strip()
            )
        changes = _policy_changes(before, after)
        if changes:
            lines[:0] = ["Changes on save · Current → Proposed", *changes, ""]
        relaxed = proposed.relaxed_from(current)
        if relaxed:
            lines.append("Removing or replacing · " + ", ".join(relaxed))
        status = None
        if card is not None:
            status = card.snapshot if card.current() else None
            if status and (
                expired(card.status_checked_at)
                or (actor_name and actor_name.casefold() != status.account.casefold())
            ):
                card.expire_status("Account changed or evidence expired")
                status = None
            if status is None:
                lines.insert(0, "CI and approvals · Refresh required")
            else:
                lines[:0] = [*_readiness_lines(card, current, proposed, status), ""]
        else:
            lines.append(
                "Select a request to evaluate these rules."
                if selector
                else "Open a request status card to evaluate these rules against a revision."
            )
        lab = connection_lab(provider.currentData())
        host = "GitLab" if lab else "GitHub"
        if card is None and publication.git_only_host(repo, provider.currentData()):
            host = "Git only"
        elif (
            card is None
            and provider.currentData() == "automatic"
            and not lab
            and repo.split("/")[0] != "github.com"
            and not actor_name
        ):
            host = "Unverified"
        host_button.setText(
            "View on " + host if host in ("GitHub", "GitLab") else "View repository"
        )
        account = actor_name or (status.account if status else "")
        destination = [
            "Policy destination · " + repo,
            "Policy source · " + source + " · On this computer",
            "Provider · "
            + host
            + " · Hosting account · "
            + ("@" + account if account else "Unverified"),
        ]
        if publish is not None:
            destination.append("Workflow · " + names[workflow])
        permissions = []
        if publish is not None:
            proposed_local = replace(
                local, direct=inputs["direct"].isChecked(), cleanup=inputs["cleanup"].isChecked()
            )
            live = None if stale_reason else checkout
            permissions = _publication_lines(
                live, local, proposed_local, fork_verified, panel, stale_reason
            )
        if status is None:
            destination.append("Merge and auto-merge eligibility · Unknown")
            destination.append(
                "Use Refresh all for fresh CI and approvals."
                if card
                else "Select a request above."
                if selector
                else "Open a request status card to check merge eligibility."
            )
        trust_config.setVisible(stale_reason == ship.SSH_TRUST)
        actions.button(QDialogButtonBox.StandardButton.Save).setEnabled(not stale_reason)
        if stale_reason:
            destination.append(stale_reason + " Refresh all before saving.")
        elif checkout:
            destination.append("Git destination checked · " + _checked_time(checkout_time))
            push = publication.repository(checkout.remote_url) or "unverified"
            destination.append("Source repository · " + push)
            destination.append(
                f"Local push · {checkout.remote} · {push} · {checkout.branch or 'detached'}"
            )
            if checkout.fork:
                destination.append(
                    f"Upstream · {repo} · "
                    + ("Fork access verified" if fork_verified else "Fork access unverified")
                )
        if card is not None:
            destination.append(
                "Request connection follows its URL, independent of the local provider."
            )
            published = card.state.shipped if card.state else {}
            if published.get("source"):
                destination.append(
                    f"Published from · {published['source']} · {published.get('branch', '')}"
                )
        preview = getattr(panel, "_publication_status", None)
        live_preview = bool(not target and preview and preview.current(panel))
        review_files.setVisible(
            bool(
                live_preview
                and preview.file_problem
                and not preview.file_problem.startswith("Checking")
            )
        )
        refresh_preview.setVisible(live_preview)
        refresh_preview.setEnabled(
            not (panel._workflow_running or panel._shipping or panel._streaming)
        )
        linked = bool(card and card.current())
        reviewers_link.setVisible(linked)
        checks_link.setVisible(linked)
        full_review.setVisible(linked)
        if linked:
            full_review.setText("Review full MR" if lab else "Review full PR")
            full_review.setEnabled(card.again.isEnabled() and not panel._workflow_running)
        summary.setText("\n".join([*destination, "", *permissions, *lines]))

    if _draft and publish is not None:
        for name in local_fields.intersection(_draft):
            inputs[name].setChecked(_draft[name])
        if "prefix" in _draft:
            prefix.setText(_draft["prefix"])

    for box in inputs.values():
        box.toggled.connect(update)
    method.currentTextChanged.connect(update)
    groups.textChanged.connect(update)
    if overview is not None:
        provider.currentIndexChanged.connect(update)
        if selector is not None:

            def select_request(index):
                nonlocal card
                card = matches[index - 1] if index > 0 else None
                provider_status()
                update(clear=False)

            selector.currentIndexChanged.connect(select_request)
        if card is not None or selector is not None:
            last = card.snapshot if card else None

            def poll():
                nonlocal last
                status = card.snapshot if card and card.current() else None
                if status is not last:
                    last = status
                    update(clear=False)

            timer = QTimer(dialog)
            timer.timeout.connect(poll)
            timer.start(500)

        def watch():
            if verified_at and expired(verified_at):
                provider_status()
                connection.setText("Connection check expired. Refresh all to verify again.")
                update(clear=False)
            update(clear=False)
            if checkout and not stale_reason and dialog.isVisible():
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    return
                start_refresh(False)

        watcher = QTimer(dialog)
        watcher.setObjectName("policyWatcher")
        watcher.timeout.connect(watch)
        watcher.start(5000)
    if publish is not None:
        prefix.textChanged.connect(update)
    update()

    def validate():
        try:
            for line in groups.toPlainText().splitlines():
                if line.strip():
                    label, sep, members = line.partition(":")
                    if sep and not label.strip():
                        raise merge_gate.GitHubError("Enter a group name before the colon.")
                    merge_gate.reviewer_names(members if sep else line, "")
        except merge_gate.GitHubError as exc:
            error.setText(str(exc))
            return
        if repo:
            relaxed = publication.Policy.for_mode(ship.TEAM, remote_values()).relaxed_from(current)
            if (
                relaxed
                and QMessageBox.question(
                    dialog,
                    "Confirm reduced requirements",
                    f"Remove or replace these requirements for all checkouts of {repo}?\n"
                    + "\n".join(relaxed)
                    + "\n\nCurrent → Proposed\n"
                    + "\n".join(_policy_changes(original, remote_values())),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                != QMessageBox.StandardButton.Yes
            ):
                return
        persist()

    actions.accepted.connect(validate)
    actions.rejected.connect(dialog.reject)

    def reset_merge(mode):
        defaults = publication.Policy.for_mode(mode, None)
        for field, box in inputs.items():
            if field not in local_fields:
                box.setChecked(getattr(defaults, field))
        method.setCurrentIndex(0)
        presets.setCurrentIndex(0)

    def apply_preset(index):
        if index == 3:
            for name in ("local", "ci", "latest", "approval"):
                inputs[name].setChecked(True)
            inputs["partial"].setChecked(False)
            existing = groups.toPlainText().splitlines()
            groups.setPlainText("\n".join(dict.fromkeys([*current.groups.splitlines(), *existing])))
            presets.setCurrentIndex(0)
        elif index:
            reset_merge(ship.SOLO if index == 1 else ship.TEAM)

    presets.activated.connect(apply_preset)

    def reset(section=None):
        if section is None or section is merge:
            reset_merge(ship.TEAM)
        if section is None or section is reviewers:
            groups.clear()
        if overview is not None and (section is None or section is overview):
            provider.setCurrentIndex(0)
        if publish is not None and (section is None or section is publish):
            defaults = publication.Policy.for_mode(workflow, None)
            for field in local_fields:
                inputs[field].setChecked(getattr(defaults, field))
            prefix.clear()

    for section in (overview, publish, merge, reviewers):
        if section is not None:
            button = QPushButton("Reset provider" if section is overview else "Reset this section")
            button.clicked.connect(lambda _, sec=section: reset(sec))
            section.addWidget(button)
    actions.button(QDialogButtonBox.StandardButton.RestoreDefaults).clicked.connect(lambda: reset())
    layout.addWidget(actions)

    def saved(message):
        dialog.saving = False
        dialog.setEnabled(True)
        if message:
            error.setText(message)
        else:
            dialog.accept()

    def persist():
        if not repo and not target:
            destination, reason = repository_resolution(root, workflow)
            if reason in ship.SSH_PROBLEMS:
                local_trust.setVisible(reason == ship.SSH_TRUST)
                error.setText(reason)
                actions.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
                reopen.show()
                return
            if destination or reason != problem:
                error.setText("Destination changed. Reopen repository policy.")
                reopen.show()
                return
        if repo and not target and stale_reason:
            error.setText(stale_reason + " Refresh all before saving.")
            return
        fresh = context() if repo and not target else None
        if repo and not target and not _same_checkout(fresh, checkout):
            invalidate(fresh)
            error.setText(stale_reason + " Refresh all and review the destination before saving.")
            return
        if (
            mode_key(panel) != key
            or workflow != project_mode(panel)
            or (
                not target
                and (
                    (
                        repo
                        and fresh is None
                        and repository_resolution(root, workflow)[0].casefold() != repo.casefold()
                    )
                    or policy(panel, workflow) != local
                )
            )
        ):
            error.setText("Checkout or workflow changed. Reopen policy settings.")
            return
        changes = {}
        if shared:
            if (
                repository_rules(panel, repo)[0] != current
                or provider_for(panel, repo) != original_provider
            ):
                error.setText("Repository policy changed. Reopen the settings before saving.")
                return
            proposed = remote_values()
            changes[shared + ".rules"] = proposed
            old = original
            if old != proposed:
                entry = dict(
                    time=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"), rules=old
                )
                changes[shared + ".history"] = [entry, *history[:9]]
        if publish is not None:
            changes[key + ".policy." + str(workflow)] = dict(
                {k: inputs[k].isChecked() for k in local_fields}, prefix=prefix.text().strip()
            )
        dialog.saving = True
        dialog.setEnabled(False)
        save_preferences(panel, changes, done=saved)

    dialog.finished.connect(dialog.deleteLater)
    dialog.refresh_evidence = lambda: update(clear=False)
    dialog.open()
    publication_status = getattr(panel, "_publication_status", None)
    if (
        repo
        and not target
        and publication_status
        and publication_status.approved
        and publication_status.current(panel)
    ):
        publication_status.file_problem = "Checking approved files…"
        update(clear=False)
        start_refresh(False)
    return dialog


def refresh_git(panel):
    git = getattr(panel.window(), "git_panel", None)
    if git is not None:
        git._refresh()


def retry_request_card(panel, state):
    """Resume just the host step after a successful push, including after restart."""
    from .chat_review_loop import _add_actions
    from polyglot_ai.core.async_utils import safe_task

    record = state.shipped
    if not record.get("pending_request") or record.get("pr") or not record.get("pushed"):
        return
    conversation = panel._current_conversation

    def retry():
        if not record.get("pending_request") or record.get("pr"):
            return
        if _reserve(panel, state, None, conversation):
            safe_task(retry_request(panel, state, conversation), name="resume_request_creation")

    _add_actions(panel, [("Check or resume request…", retry)])


async def retry_request(panel, state, conversation):
    root = Path(panel._get_project_root())
    record = state.shipped
    workflow = project_mode(panel)
    generation = getattr(panel, "_publication_generation", 0)

    def verify_settings():
        if (
            getattr(panel, "_policy_saving", False)
            or generation != getattr(panel, "_publication_generation", 0)
            or project_mode(panel) != workflow
            or record.get("request_mode", workflow) != workflow
            or bool(record.get("fork")) != (workflow == ship.FORK)
            or not record.get("pending_request")
            or record.get("pr")
        ):
            raise ship.ShipError(
                "Publication settings changed. Restore the original workflow and retry."
            )
        if provider_for(panel, destination) != provider:
            raise ship.ShipError("Provider changed. Check the destination before resuming.")

    try:
        facts = await asyncio.to_thread(ship.read_facts, root, fork=bool(record.get("fork")))
        op = _Operation(panel, state, conversation, root, facts)
        op.check()
        if unread := ship.ssh_problem(facts):
            raise ship.ShipError(unread)
        if (
            facts.busy
            or facts.push_problem
            or not facts.repo
            or (
                facts.head,
                facts.branch,
                facts.remote,
                facts.remote_id,
                facts.target_id,
                publication.checkout_id(facts),
            )
            != tuple(
                record.get(k)
                for k in ("commit", "branch", "remote", "remote_id", "target_id", "checkout")
            )
        ):
            raise ship.ShipError(
                "Restore the original branch, commit and remotes before continuing."
            )
        destination = publication.repository(facts.target_url)
        provider = provider_for(panel, destination)
        verify_settings()
        if record.get("request_provider") and record["request_provider"] != (
            "gitlab"
            if publication.is_gitlab(publication.repository(facts.target_url), provider)
            else "github"
        ):
            raise ship.ShipError("Provider changed. Restore the original provider before resuming.")
        preview = await asyncio.to_thread(
            publication.preview, root, facts, project_mode(panel), provider=provider
        )
        op.check()
        verify_settings()
        manual = record.get("manual_request") is True and not record.get("request_actor")
        if manual and not preview.account:
            raise ship.ShipError(
                "Sign in with the hosting CLI and check again, or finish on the host."
            )
        if not preview.account or (not manual and preview.account != record.get("request_actor")):
            raise ship.ShipError(
                "Cannot verify the original publishing account. Restore its CLI login or inspect the request on the host."
            )
        if (
            preview.unknown
            or preview.tips.get(facts.branch) != facts.head
            or preview.target != record["request_repo"]
            or not publication.repository(facts.remote_url)
        ):
            raise ship.ShipError(
                "Cannot verify the published branch. Check the host and CLI login."
            )
        if manual:
            from . import pr_workspace

            if (preview.request.target if preview.request else preview.default) != record["target"]:
                raise ship.ShipError("The request target changed. Review again.")
            if not await pr_workspace.confirm(
                panel,
                "Confirm publishing account",
                f"Resume as @{preview.account} on {preview.target}?",
                f"{preview.source}/{facts.branch} at {facts.head} → {record['target']}\n"
                + (
                    preview.request.url
                    if preview.request
                    else "No open request found. Review the request before creating it."
                ),
                accept_label="Confirm account",
            ):
                return
            op.check()
            await op.checkout(facts.branch, facts.head)
            fresh = await asyncio.to_thread(
                publication.preview, root, facts, project_mode(panel), provider=provider
            )
            op.check()
            if (
                not preview.matches_recovery(fresh, facts.branch)
                or provider_for(panel, preview.target) != provider
            ):
                raise ship.ShipError("Account or request changed. Check again.")
            verify_settings()
            record.update(request_actor=preview.account, manual_request=False)
            await _save(panel, state, conversation)
            op.check()
        verify_settings()
        if preview.request:
            if preview.request.target != record["target"]:
                raise ship.ShipError("The request target changed. Review again.")
            record.update(pr=preview.request.url, pending_request=False)
            await _save(panel, state, conversation)
            op.check()
            from .chat_merge import after_push

            after_push(panel, state)
            return
        if facts.branch == preview.source_default or preview.default != record["target"]:
            raise ship.ShipError("The default branch changed. Inspect the remote before retrying.")
        draft = draft_of(state)
        plan = await confirm(
            panel,
            ship.COMMIT_PR,
            [
                f"Open a request from {preview.source}/{facts.branch} at {facts.head} into {preview.target}/{preview.default}."
            ],
            [],
            [
                f"Publishing account · @{preview.account}",
                "The branch is already pushed. Check the host for closed or pending requests before continuing.",
                "Earlier commits in this request\n" + "\n".join(preview.request_commits),
            ],
            draft,
            pr_body=pr_body(panel, state, draft),
            existing=True,
            retry_draft=bool(record.get("draft_request")),
        )
        if not plan:
            return
        op.check()
        if await asyncio.to_thread(
            publication.discover,
            preview.source,
            preview.target,
            facts.branch,
            facts.head,
            preview.lab,
        ):
            raise ship.ShipError("A request has appeared. Check again to reconnect it.")
        op.check()
        verify_settings()
        plan.preview = preview
        await _open_pr(op, facts.branch, plan, guard=verify_settings)
        if record.get("pr"):
            from .chat_merge import after_push

            after_push(panel, state)
    except (ship.ShipError, OSError, subprocess.SubprocessError) as error:
        if _current(panel, state, conversation):
            panel._add_system_message(
                str(error) if isinstance(error, ship.ShipError) else "Could not verify publication."
            )
    finally:
        _unlock(panel)


def start_sync(panel):
    from polyglot_ai.core.async_utils import safe_task

    if (
        panel._workflow_running
        or panel._streaming
        or panel._shipping
        or getattr(panel, "_policy_saving", False)
        or not panel._get_project_root()
    ):
        return
    panel._shipping = panel._workflow_running = True
    safe_task(
        sync_fork(panel, panel._get_project_root(), panel._current_conversation),
        name="sync_project_fork",
    )


async def sync_fork(panel, root, conversation):
    from polyglot_ai.core.review.pr import post_merge
    from . import pr_workspace

    repo, provider = "", "automatic"

    def current():
        return (
            root == panel._get_project_root()
            and panel._current_conversation is conversation
            and project_mode(panel) == ship.FORK
            and provider_for(panel, repo) == provider
        )

    try:
        repo = await asyncio.to_thread(local_repository, root, ship.FORK)
        provider = provider_for(panel, repo)
        plan = await asyncio.to_thread(post_merge.before_work, root, provider)
        if repo.casefold() != plan.target.casefold():
            raise ship.ShipError("Fork destination changed. Refresh before syncing.")
        if not current():
            return
        if plan.upstream_head == plan.fork_head == plan.local:
            panel._add_system_message("Fork and local default branch already synchronized.")
            return
        try:
            allowed, history = await asyncio.to_thread(post_merge.compare_fork, root, plan)
        except ship.ShipError as exc:
            if "Fetch the remote history" not in str(exc):
                raise
            facts = await asyncio.to_thread(ship.read_facts, root, fork=True)
            if unread := ship.ssh_problem(facts):
                raise ship.ShipError(unread)
            if facts.bindings != plan.bindings or (
                facts.remote_id,
                facts.target_id,
                facts.remote,
                publication.checkout_id(facts),
            ) != (
                plan.remote_id,
                plan.target_id,
                plan.remote,
                plan.checkout,
            ):
                raise ship.ShipError("Fork or upstream changed. Preview again.")
            if (
                not current()
                or not await pr_workspace.confirm(
                    panel,
                    "Fetch missing history",
                    f"{plan.source} and {plan.target}",
                    "Fetch both remotes before comparing. This updates remote-tracking references only.",
                    accept_label="Fetch history",
                )
                or not current()
            ):
                return
            await asyncio.to_thread(
                post_merge.fetch_history,
                root,
                facts,
                provider_for(panel, publication.repository(facts.target_url)),
            )
            allowed, history = await asyncio.to_thread(post_merge.compare_fork, root, plan)
        if not current():
            return
        if not allowed:
            await pr_workspace.confirm(
                panel,
                "Manual reconciliation needed",
                "Unique commits prevent a fast-forward. Inspect the list and reconcile manually.",
                history,
                accept_label="Close",
            )
            return
        info = await asyncio.to_thread(
            publication.fork_distance, root, plan.fork_head, plan.upstream_head
        )
        if (
            current()
            and await pr_workspace.confirm(
                panel,
                "Sync fork before work",
                info,
                plan.describe() + "\n\n" + history,
                accept_label="Sync fork",
            )
            and current()
        ):
            message = await asyncio.to_thread(post_merge.sync_before_work, root, plan)
            if current():
                panel._add_system_message(message)
    except (OSError, subprocess.SubprocessError, ship.ShipError) as exc:
        if current():
            panel._add_system_message(
                (str(exc) if isinstance(exc, ship.ShipError) else "Sync interrupted.")
                + " Check both branches before retrying."
            )
    finally:
        _unlock(panel)
        if current():
            refresh_git(panel)
