"""``/pr`` in the chat: two models review a pull request, and you choose what to say.

The rules live in ``core.review.pr``; this module drives them with the
chat panel. The pull request is fetched into a private copy, so your
project, branch and unfinished work are never touched, and you can go on
editing meanwhile. Posting is a separate, user-confirmed action.

What the models found is shown but isn't part of the conversation. It
quotes a stranger's code and words, and the chat's own model has tools
that change things.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import threading
import uuid
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from polyglot_ai.ui.dialogs.review_prompt import style_actions
from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.core.ai import model_resolver
from polyglot_ai.core.review.loop_changes import TrackingError, fingerprint_key
from polyglot_ai.core.review.pr import github, gitlab, report, snapshot as snapshots
from polyglot_ai.core.review.pr.followup import FollowUp, stamp
from polyglot_ai.core.review.pr.models import DEPTHS, PrReview, State
from polyglot_ai.core.review.pr.review import Model, Reviewer, ReviewStopped, merge, reading
from polyglot_ai.ui import theme_colors as tc
from polyglot_ai.ui.panels import chat_queue
from polyglot_ai.ui.panels.chat_message import TEXT_LEFT
from polyglot_ai.ui.panels.chat_review_loop import (
    _add_actions,
    _lock_modes,
    _recheck_sign_ins,
    _TickLabel,
    add_review_card,
    load_config,
    model_name,
)

if TYPE_CHECKING:
    from polyglot_ai.ui.panels.chat_panel import ChatPanel

logger = logging.getLogger(__name__)

CONFIRMED_KEY = "pr_review.confirmed_providers"
#: Above either, the app asks first. Guesses, to be corrected with real use.
MANY_FILES, MANY_LINES = 300, 20_000
USAGE = (
    "Review a pull request with `/pr 142` or `/pr <link>`. `/pr list` shows the open ones. "
    "Add `--depth quick`, `standard` or `deep` to choose how far it goes. `/pr 142 again` checks "
    "what became of your last review's findings and reads what is new. `/pr reviews` lists your "
    "past ones. Use /pr gitlab or /pr !142 for GitLab."
)


# ── The command ─────────────────────────────────────────────────────


def parse(arg: str) -> tuple[str, str] | None:
    """``"142 --depth deep"`` → ``("142", "deep")``; None when it isn't understood."""
    words, depth = arg.split(), "standard"
    if "--depth" in words:
        at = words.index("--depth")
        if at + 1 >= len(words) or words[at + 1].lower() not in DEPTHS:
            return None
        depth = words[at + 1].lower()
        del words[at : at + 2]
    if not words:
        return "list", depth
    if len(words) != 1:
        return None
    what = words[0]
    if what.lower() in ("list", "gitlab"):
        return what.lower(), depth
    if re.fullmatch(r"![1-9][0-9]{0,8}", what) or gitlab.parse_link(what):
        return what, depth
    if re.fullmatch(r"#?[1-9][0-9]{0,8}", what):
        return what.lstrip("#"), depth
    return (what, depth) if github.parse_link(what) else None


def review_destination(panel):
    from . import chat_loop_ship as shipping
    from polyglot_ai.core.review.pr import publication

    mode = shipping.project_mode(panel)
    repo, problem = shipping.repository_resolution(panel._get_project_root(), mode)
    if not repo:
        panel._add_system_message(
            problem + " Choose one destination in Git or paste the full request URL."
        )
        return None, False
    provider = shipping.provider_for(panel, repo)
    if publication.git_only_host(repo, provider):
        panel._add_system_message(
            f"Git-only destination · {repo}. Review requests on the hosting site."
        )
        return None, False
    lab = publication.is_gitlab(repo, provider)
    return repo, lab


def handle_pr_command(panel: "ChatPanel", arg: str) -> None:
    panel._welcome.hide()
    words = arg.split()
    again = "again" in map(str.lower, words[1:])
    if again:
        words.pop(next(i for i, w in enumerate(words) if i and w.lower() == "again"))
    if [w.lower() for w in words] == ["reviews"] and not again:
        show_past(panel)
        return
    parsed = parse(" ".join(words))
    if parsed is None or (again and parsed[0] in ("list", "gitlab")):
        panel._add_system_message(USAGE)
    elif parsed[0] in ("list", "gitlab"):
        repo, lab = review_destination(panel)
        if repo is None:
            return
        panel._add_system_message(f"Listing requests for `{repo}`.")
        show_open(panel, parsed[1], parsed[0] == "gitlab" or lab, repository=repo)
    else:
        what, depth = parsed
        if what.lstrip("!").isdigit():
            repo, lab = review_destination(panel)
            if repo is None:
                return
            path = "-/merge_requests" if lab or what.startswith("!") else "pull"
            what = f"https://{repo}/{path}/{what.lstrip('!')}"
            panel._add_system_message(f"Review destination · {what}")
        begin(panel, what, depth, again=again)


def _busy(panel: "ChatPanel") -> bool:
    if panel._streaming or panel._workflow_running or panel._shipping:
        panel._add_system_message("Wait for the current reply or run to finish first.")
        return True
    return False


def show_open(
    panel: "ChatPanel", depth: str, merge_requests: bool = False, *, repository=""
) -> None:
    """The project's open pull requests, each with a button that reviews it."""
    from polyglot_ai.core.async_utils import safe_task

    root = panel._get_project_root()
    if not root:
        panel._add_system_message("Open a project first, or paste a pull request's link.")
        return
    conversation = panel._current_conversation

    async def show() -> None:
        prefix = "!" if merge_requests else "#"
        try:
            rows = await asyncio.to_thread(
                (gitlab if merge_requests else github).list_open,
                Path(root),
                **({"repository": repository} if repository else {}),
            )
        except github.GitHubError as error:
            panel._add_system_message(str(error))
            return
        if conversation is not panel._current_conversation or root != panel._get_project_root():
            return
        if not rows:
            panel._add_system_message(
                "This project has no open merge requests."
                if merge_requests
                else "This repository has no open pull requests."
            )
            return
        table = "\n".join(
            f"| {prefix}{r['number']} | {report.plain(r['title'])}{' (draft)' if r['draft'] else ''} | "
            f"{report.plain(r['author'])} | {report.plain(r['base'])} | {r['files']} | {r['checks']} |"
            for r in rows
        )
        panel._add_system_message(
            (
                "**Open merge requests**\n\n| | Title | Author | Into | Files | GitLab checks |\n"
                if merge_requests
                else "**Open pull requests**\n\n| | Title | Author | Into | Files | GitHub checks |\n"
            )
            + "|---|---|---|---|---|---|\n"
            + table
        )
        _add_actions(
            panel,
            [
                (f"Review {prefix}{r['number']}", lambda url=r["url"]: begin(panel, url, depth))
                for r in rows[:8]
            ],
        )

    safe_task(show(), name="list_pull_requests")


async def _finished_review(panel: "ChatPanel", pr, checkpoint=None) -> PrReview | None:
    """The last review of ``pr`` that was finished."""
    if not panel._db:
        return None
    try:
        rows = await panel._db.pr_reviews_of(pr.repository, pr.number)
    except Exception:
        logger.exception("pull request review: could not look for earlier ones")
        return None
    for raw in rows:
        try:
            review = PrReview.from_json(raw)
        except Exception:
            logger.warning("pull request review: a saved one can't be read", exc_info=True)
            continue
        if review.pr.provider != pr.provider:
            continue
        if (
            checkpoint is not None
            and not checkpoint
            and review.pr.head == pr.head
            and review.pr.merge_base == pr.merge_base
            and any(
                review.security.get(k)
                for k in ("receipts", "splits", "retained", "claim_digest", "recovery_required")
            )
        ):
            from polyglot_ai.core.review.security_batches import checkpoint_fields

            checkpoint.update(checkpoint_fields(review.security))
        if review.state == State.READY:
            return review
    return None


def show_past(panel: "ChatPanel") -> None:
    """The latest review of each pull request, each with a button that opens it."""
    from polyglot_ai.core.async_utils import safe_task

    conversation = panel._current_conversation

    async def show() -> None:
        rows = []
        for row in await panel._db.list_pr_reviews() if panel._db else []:
            try:
                rows.append((row, PrReview.from_json(row["state"])))
            except Exception:
                logger.warning("pull request review: a saved one can't be read", exc_info=True)
        if conversation is not panel._current_conversation:
            return
        if not rows:
            panel._add_system_message("You have no pull request reviews yet. " + USAGE)
            return
        table = "\n".join(
            f"| {report.plain(review.pr.repository)} {review.pr.reference} | "
            f"{report.plain(review.pr.title)} | {row['created_at'][:10]} | {row['times']} | "
            f"{len(review.findings) if review.state == State.READY else 'not finished'} |"
            for row, review in rows
        )
        panel._add_system_message(
            "**Your pull request reviews**\n\n| | Title | Last reviewed | Times | Findings |\n"
            "|---|---|---|---|---|\n" + table
        )

        def reopen(conv_id: int) -> bool:
            if _busy(panel):
                return False
            safe_task(panel._load_conversation(conv_id), name="open_pr_review")
            return True

        _add_actions(
            panel,
            [
                (
                    f"Open {review.pr.repo} {review.pr.reference}",
                    lambda conv_id=row["conversation_id"]: reopen(conv_id),
                )
                for row, review in rows
            ],
        )

    safe_task(show(), name="list_pr_reviews")


# ── Starting ────────────────────────────────────────────────────────


def _models(panel: "ChatPanel", depth: str) -> tuple[str, str, str]:
    """``(reviewer, challenger, problem)``: the loop's pair, in new roles."""
    config, options = load_config(panel), panel._model_picker.options()
    found = []
    for spec, role in ((config.reviewer, "reviewer"), (config.builder, "second model")):
        if role == "second model" and depth == "quick":
            found.append("")
            continue
        model = model_resolver.resolve(spec, options, needs_tools=True, policy=config.policy)
        if model is None:
            return (
                "",
                "",
                (
                    f"The {role}, {model_resolver.label(spec) or 'not set'}, isn't a model you can "
                    "use with tools right now. Reviews use the loop's two models: choose another "
                    "in the loop's setup, or connect the provider in Settings → Accounts."
                ),
            )
        found.append(model.full_id)
    return found[0], found[1], ""


def begin(panel: "ChatPanel", what: str, depth: str = "standard", *, again: bool = False) -> bool:
    """Start reviewing the pull request ``what`` names. False when it can't start.

    ``again`` builds on the last finished review of it, if there is one.
    """
    from polyglot_ai.core.async_utils import safe_task

    if _busy(panel):
        return False
    if not panel._get_project_root() and not (github.parse_link(what) or gitlab.parse_link(what)):
        panel._add_system_message("Open a project first, or paste the pull request's link.")
        return False
    config = load_config(panel)
    specs = [config.reviewer] + ([config.builder] if depth != "quick" else [])
    if _recheck_sign_ins(
        panel, specs, lambda: begin(panel, what, depth, again=again), what="The pull request review"
    ):
        return False
    reviewer, challenger, problem = _models(panel, depth)
    if problem:
        panel._add_system_message(problem)
        return False
    run = PrRun(panel, what, depth, reviewer, challenger, again)
    run.lock(True)
    task = safe_task(run.run(), name="pr_review")
    panel._workflow_task = task

    def cancelled_before_start(done):
        if done.cancelled() and panel._pr_run is run:
            run.lock(False)

    task.add_done_callback(cancelled_before_start)
    return True


async def ask(panel: "ChatPanel", title: str, text: str, details: str) -> bool:
    """A yes or no that doesn't stop the event loop: it is asked from inside a task."""
    box = QMessageBox(panel)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    box.setInformativeText(details)
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(QMessageBox.StandardButton.Cancel)
    style_actions(box, box.button(QMessageBox.StandardButton.Yes))
    answer = asyncio.get_running_loop().create_future()

    def finished(result: int) -> None:
        if not answer.done():
            answer.set_result(result == QMessageBox.StandardButton.Yes)

    box.finished.connect(finished)
    box.open()
    try:
        return await answer
    finally:
        box.close()
        box.deleteLater()


class _Declined(Exception):
    """The user said no; nothing was sent."""


class PrRun:
    def __init__(
        self,
        panel: "ChatPanel",
        what: str,
        depth: str,
        reviewer: str,
        challenger: str,
        again: bool = False,
    ):
        self.panel, self.what, self.depth, self.again = panel, what, depth, again
        self.reviewer, self.challenger = reviewer, challenger
        root = panel._get_project_root()
        self.project = Path(root) if root else None
        self.review: PrReview | None = None
        self.conversation = panel._current_conversation
        self.stop = threading.Event()

    # ── The chat, meanwhile ──

    def lock(self, on: bool) -> None:
        """The chat takes no other run, and the conversation stays, as in a workflow."""
        panel = self.panel
        panel._workflow_running = on
        panel._pr_run = self if on else None
        if on:
            panel._set_streaming_ui(True)
            panel._set_agent_status("Looking up the pull request...")
        else:
            panel._workflow_task = None
            panel._turn_started = None  # the review reports its own end
            if panel._streaming:
                panel._set_streaming_ui(False)
            chat_queue.settle(panel, send=False)
        _lock_modes(panel, on)

    def ensure_active(self) -> None:
        if self.conversation is not self.panel._current_conversation:
            raise asyncio.CancelledError

    def _status(self, text: str) -> None:
        self.panel._set_agent_status(f"PR review · {text}")

    # ── The steps ──

    async def run(self) -> None:
        panel, problem, chosen = self.panel, "", False
        try:
            await self._review()
        except _Declined:
            problem, chosen = "The review was not started. Nothing was sent.", True
        except asyncio.CancelledError:
            problem, chosen = "Stopped by you.", True
        except (github.GitHubError, TrackingError, ReviewStopped) as error:
            problem = str(error)
        except Exception as error:
            logger.exception("pull request review failed")
            problem = f"{type(error).__name__}: {error}"
        review = self.review
        if review is not None and problem:
            review.state, review.detail = State.STOPPED.value, problem
        try:
            await save(panel, review, self.conversation)
        finally:
            self.lock(False)
        if review is None:
            panel._add_system_message(problem)
            if not chosen:  # fetching can take minutes, so you may be elsewhere
                panel._notify_needs_you("Pull request review stopped", problem[:200])
            return
        if self.conversation is not panel._current_conversation:
            return
        show(panel, review)
        if not problem:
            count = len(review.findings)
            panel._notify_needs_you(
                "Merge request reviewed"
                if review.pr.provider == "gitlab"
                else "Pull request reviewed",
                f"{'MR' if review.pr.provider == 'gitlab' else 'PR'} {review.pr.reference}: {count or 'no'} finding{'s' if count != 1 else ''}.",
                good_news=True,
            )
        elif problem != "Stopped by you.":
            panel._notify_needs_you("Pull request review stopped", problem[:200])

    async def _review(self) -> None:
        from polyglot_ai.constants import DATA_DIR
        from polyglot_ai.core.ai.tools.definitions import TOOL_DEFINITIONS

        host = gitlab if self.what.startswith("!") or gitlab.parse_link(self.what) else github
        pr = await asyncio.to_thread(host.describe, self.what, self.project)
        self.ensure_active()
        if pr.provider != "gitlab":
            await self._confirm(pr)
            self.ensure_active()
        # The candidate can change while fetching. Keep it out of the chat
        # and database until consent covers the final revision.
        review = PrReview(uuid.uuid4().hex, pr, self.reviewer, self.challenger, self.depth)

        folder = DATA_DIR / "pr-reviews"
        await asyncio.to_thread(snapshots.prune, folder)
        key = await asyncio.to_thread(fingerprint_key, DATA_DIR)
        copy = await self._fetch(review, folder, key)
        try:
            # GitLab statistics come from the local snapshot. A replacement
            # revision fetched after a push needs its own size check as well.
            if review.pr.provider == "gitlab" or review.pr is not pr:
                await self._confirm(review.pr)
                self.ensure_active()
            earlier = await _finished_review(
                self.panel, review.pr, review.security if self.again else None
            )
            self.ensure_active()
            self._own_conversation(review.pr, earlier)
            self.review = review
            if not self.again:
                earlier = None
            await self.panel._persist_conversation()
            self.ensure_active()
            await save(self.panel, review, self.conversation)
            if copy.changes.empty:
                raise ReviewStopped("This pull request changes no files.")
            work = Reviewer(
                review,
                copy,
                TOOL_DEFINITIONS,
                reading(copy.root),
                ensure_active=self.ensure_active,
                on_status=self._status,
            )
            work.checkpoint = lambda: save(self.panel, review, self.conversation)
            reader = self._model(self.reviewer)
            second = self._model(self.challenger) if self.challenger else None
            review.state = State.REVIEWING.value
            await save(self.panel, review, self.conversation)
            await self._read(work, earlier, reader, second)
            review.state = State.CHALLENGING.value
            await save(self.panel, review, self.conversation)
            if second:
                await work.challenge(second)
            await asyncio.to_thread(stamp, review, earlier, snapshot=copy)
            review.tick_defaults()
        finally:
            await asyncio.to_thread(copy.close)
        self._status("checking that it is still current...")
        review.freshness, review.freshness_note = await asyncio.to_thread(
            _host(review.pr).freshness, review.pr
        )
        review.state = State.READY.value

    async def _read(self, work: Reviewer, earlier: PrReview | None, reader, second) -> None:
        review = work.review
        if earlier is None:
            found = await work.read(reader)
            review.findings = merge([found])  # kept if the next step is stopped
            review.findings = merge([*await work.secure(reader), found])
            return
        last = await asyncio.to_thread(FollowUp, earlier, work.snapshot, review)
        review.follows = {
            "head": earlier.pr.head,
            "changed": len(last.changed),
            "unchanged": len(last.unchanged),
        }
        await last.settle(work, reader, second)
        work.unchanged = last.unchanged
        # A rejected one isn't known to be true: if it is found again, it is looked at again.
        work.known = [f for f in last.findings if f.follow != "kept"]
        work.secure_all = not earlier.has_security_record()
        found = last.absorb(await work.read(reader))
        # Kept if the next step is stopped.
        review.findings, review.fixed = merge([last.findings, found]), last.fixed
        groups = await work.secure(reader)
        last.scan(
            [f for group in groups for f in group if f.source == "scan"],
            bool(review.security.get("scan_error")),
            review.security.get("unscanned") or [],
        )
        groups = [last.absorb(group) for group in groups]
        review.findings, review.fixed = merge([last.findings, *groups, found]), last.fixed

    async def _fetch(self, review: PrReview, folder: Path, key: bytes):
        for attempt in range(3):
            pr = review.pr
            self._status(f"fetching {pr.files} changed files...")
            work = asyncio.ensure_future(
                asyncio.to_thread(
                    snapshots.fetch, pr, folder / uuid.uuid4().hex, key=key, stop=self.stop
                )
            )
            try:
                return await asyncio.shield(work)
            except asyncio.CancelledError:
                # The thread can't be cancelled: tell it, and wait until it has
                # removed what it fetched.
                self.stop.set()
                await asyncio.wait({work})
                if not work.exception():
                    await asyncio.to_thread(work.result().close)
                raise
            except snapshots.Updated:
                if attempt == 2:
                    raise
                review.pr = await asyncio.to_thread(_host(pr).describe, pr.url, None)
                self.ensure_active()

    def _model(self, full_id: str) -> Model:
        panel = self.panel
        manager = panel._provider_manager
        found = manager.get_provider_for_model(full_id) if manager else None
        name = model_name(panel, full_id)
        if not found or f"{found[0].name}:{found[1]}" != full_id:
            raise ReviewStopped(f"{name} is no longer available.")
        from polyglot_ai.core.ai.context_budget import review_diff_chars

        return Model(found[0], found[1], full_id, name, review_diff_chars(found[1]))

    def _own_conversation(self, pr, earlier: PrReview | None) -> None:
        """Each review gets its own, so that review and work don't mix."""
        from polyglot_ai.core.ai.models import Conversation, Message

        panel = self.panel
        if panel._current_conversation is None or panel._current_conversation.messages:
            # Refused while a run holds the chat, and this is that run.
            panel._workflow_running = False
            panel._set_streaming_ui(False)
            try:
                panel._new_conversation()
            finally:
                panel._workflow_running = True
                panel._set_streaming_ui(True)
        if panel._current_conversation is None:
            panel._current_conversation = Conversation(model=self.reviewer)
            panel._persisted_message_count = 0
        self.conversation = panel._current_conversation
        panel._welcome.hide()
        kind = "merge request !" if pr.provider == "gitlab" else "pull request #"
        text = f"Review {kind}{pr.number} of {pr.repository}"
        if self.again and earlier:
            text += " again"
        self.conversation.messages.append(Message(role="user", content=text))
        panel._add_message_widget("user", text)
        second = (
            f"{model_name(panel, self.challenger)} checks what it finds"
            if self.challenger
            else "no second model at quick depth"
        )
        panel._add_system_message(
            f"**PR review** · {model_name(panel, self.reviewer)} reviews, {second}. "
            "Your project isn't touched and nothing is posted."
        )
        if earlier and not self.again:
            panel._add_system_message(
                f"You reviewed this one before, at `{earlier.pr.head[:7]}`. This is a full review "
                f"that starts afresh. To build on the last one, use `/pr {pr.url} again`."
            )
        elif self.again and not earlier:
            panel._add_system_message(
                "There is no finished review of this one to build on, so this is a full review."
            )

    async def _confirm(self, pr) -> None:
        """First time for a repository, and for a very large pull request: ask."""
        from polyglot_ai.core.ai import model_catalog

        panel = self.panel
        key = f"{CONFIRMED_KEY}.{hashlib.sha256(pr.repository.lower().encode()).hexdigest()[:16]}"
        agreed = set(panel._setting(key) or [])
        ids = [i for i in (self.reviewer, self.challenger) if i]
        wanted = {model_catalog.provider_of(i) for i in ids}
        lines = pr.additions + pr.deletions
        large = pr.files > MANY_FILES or lines > MANY_LINES
        if wanted <= agreed and not large and not pr.partial_stats:
            return
        text = (
            f"{'Merge request' if pr.provider == 'gitlab' else 'Pull request'} {pr.reference} of {pr.repository}, by {pr.author}.\n\n"
            "Its code, description and discussion, and files of the repository around the "
            "changes, go to the models below. Check that your team allows this. Nothing is "
            "posted, and the pull request's code is not run."
        )
        if pr.partial_stats:
            text += "\n\nSome changes could not be counted. The full review size is unknown."
        if large:
            text += (
                f"\n\nThis one is large: {pr.files} files, {lines:,} changed lines. "
                "It can use a lot of your allowance, and some of it may not be looked at."
            )
        names = "\n".join(model_name(panel, i) for i in ids)
        self._status("waiting for your answer...")
        if not await ask(panel, "Send this pull request for review?", text, names):
            raise _Declined
        panel._save_setting(key, sorted(agreed | wanted))


# ── Keeping and reopening ───────────────────────────────────────────


async def save(panel: "ChatPanel", review: PrReview | None, conversation) -> None:
    if review is None or not panel._db or conversation is None or not conversation.id:
        return
    try:
        await panel._db.set_pr_review(
            review.id,
            conversation.id,
            review.pr.repository,
            review.pr.number,
            review.pr.head,
            review.to_json(),
        )
    except Exception:
        logger.exception("pull request review: could not save it")


async def restore(panel: "ChatPanel", conv_id: int) -> None:
    """A reopened conversation shows its review, with your choices as you left them."""
    conversation = panel._current_conversation
    if not panel._db:
        return
    try:
        raw = await panel._db.get_pr_review(conv_id)
        review = PrReview.from_json(raw) if raw else None
    except Exception:
        logger.warning("pull request review: could not load the saved one", exc_info=True)
        return
    if (
        review is None
        or panel._current_conversation is not conversation
        or panel._workflow_running
        or (conversation and conversation.id and conversation.id != conv_id)
    ):
        return
    if review.state not in (State.READY, State.STOPPED):
        review.state = State.STOPPED.value
        review.detail = "The app was closed during the review."
    if review.state == State.READY:
        await _refresh(panel, review, conversation)
    if conversation is panel._current_conversation and not panel._workflow_running:
        show(panel, review)


def _host(pr):
    return gitlab if pr.provider == "gitlab" else github


async def _refresh(panel, review, conversation):
    live = replace(review.pr, checks=list(review.pr.checks))
    status, note = await asyncio.to_thread(_host(live).freshness, live)
    if conversation is not panel._current_conversation:
        return False
    if (status, note, live.checks) != (review.freshness, review.freshness_note, review.pr.checks):
        review.pr.checks = live.checks
        review.freshness, review.freshness_note = status, note
        await save(panel, review, conversation)
    return conversation is panel._current_conversation and status == "current"


def show(panel: "ChatPanel", review: PrReview) -> None:
    names = [model_name(panel, i) if i else "" for i in (review.reviewer, review.challenger)]
    panel._add_system_message(report.report(review, *names))
    if review.findings or review.fixed:
        add_review_card(panel, report.details(review, *names), names[0])
        if review.findings and review.state == State.READY:  # unfinished, there is nothing to copy
            _add_choice(panel, review)

    def again() -> bool:
        return begin(panel, review.pr.url, review.depth, again=True)

    actions = []
    if review.state == State.READY:
        actions.append(("Copy review", lambda: copy(panel, review)))
    actions.append(("Review again", again))
    actions.append((f"Open on {review.pr.service}", lambda: _open(review.pr.url)))
    if review.freshness == "stale" and len(actions) == 3:
        actions[0], actions[1] = actions[1], actions[0]  # the next step comes first
    if review.state == State.READY:
        from polyglot_ai.ui.panels import pr_workspace

        def status():
            from .chat_merge import Card

            Card(panel, review.pr.url, review.pr.head, review=review)

        actions.append(("Review workspace", lambda: pr_workspace.show(panel, review)))
        actions.append(("Merge status…", status))
        if review.pr.provider == "github" and not review.posted_id:
            actions.append(("Post review…", lambda: pr_workspace.post(panel, review)))
        if review.findings:
            actions.append(("Fix these…", lambda: pr_workspace.fix(panel, review)))
    for button in _add_actions(panel, actions) or ():
        if button.text() == "Post review…":
            button.setProperty("prPostId", review.id)


def _open(url: str) -> None:
    from PyQt6.QtGui import QDesktopServices

    if github.parse_link(url) or gitlab.parse_link(url):
        QDesktopServices.openUrl(QUrl(url))


async def confirm_copy(panel: "ChatPanel", warnings: list[str], text: str) -> bool:
    """Show the full Markdown, including long reviews, without interpreting markup."""
    dialog = QDialog(panel)
    dialog.setWindowTitle("Copy review to clipboard")
    dialog.resize(680, 480)
    layout = QVBoxLayout(dialog)
    label = QLabel("\n".join(["Nothing will be posted.", *warnings]))
    label.setWordWrap(True)
    layout.addWidget(label)
    preview = QPlainTextEdit(text)
    preview.setObjectName("prCopyPreview")
    preview.setReadOnly(True)
    layout.addWidget(preview)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
    copy = buttons.addButton("Copy Markdown", QDialogButtonBox.ButtonRole.AcceptRole)
    style_actions(buttons, copy)
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    answer = asyncio.get_running_loop().create_future()

    def finished(result):
        if not answer.done():
            answer.set_result(result == QDialog.DialogCode.Accepted)

    dialog.finished.connect(finished)
    dialog.open()
    try:
        return await answer
    finally:
        dialog.close()
        dialog.deleteLater()


def copy(panel: "ChatPanel", review: PrReview):
    """Never replace the clipboard before checking the revision and getting consent."""
    from polyglot_ai.core.async_utils import safe_task

    conversation = panel._current_conversation

    async def preview():
        previous_checks = list(review.pr.checks)
        if not await _refresh(panel, review, conversation):
            if conversation is panel._current_conversation:
                panel._add_system_message("Nothing copied. " + review.suggestion()[1])
            return
        if previous_checks != review.pr.checks:
            panel._add_system_message(
                f"{review.pr.service} checks updated. " + report.checks_summary(review)
            )
        while True:
            chosen = [f for f in review.findings if f.ticked]
            if not chosen and review.suggestion()[0] != "No problems found":
                panel._add_system_message(
                    "Nothing copied. No findings selected. Check outstanding findings, coverage "
                    f"and {review.pr.service} checks before sharing this review."
                )
                return
            text = report.copy_text(review)
            checks = list(review.pr.checks)
            warnings = [
                f"{review.pr.service} checks · " + report.checks_summary(review),
                *review.evidence_problems(),
            ]
            if any(f.grave and not f.ticked for f in review.findings):
                warnings.append("Some serious findings are excluded.")
            if any(not f.verified for f in chosen):
                warnings.append("Some selected findings lack exact evidence.")
            if review.pr.count("failed") or review.pr.count("running"):
                warnings.append(f"{review.pr.service} checks failed or are still running.")
            if review.pr.count("outdated") or review.pr.count("unavailable"):
                warnings.append("No pipeline result verified for this revision.")
            if not await confirm_copy(panel, warnings, text):
                return
            if conversation is not panel._current_conversation:
                return
            if not await _refresh(panel, review, conversation):
                if conversation is panel._current_conversation:
                    panel._add_system_message(
                        "Nothing copied. The review changed or could not be verified. Review again."
                    )
                return
            if checks != review.pr.checks:
                panel._add_system_message(
                    f"{review.pr.service} checks changed during preview. "
                    + report.checks_summary(review)
                )
                continue
            if text != report.copy_text(review):
                panel._add_system_message(
                    "Nothing copied. Your selection changed. Preview it again."
                )
                return
            break
        QApplication.clipboard().setText(text)
        panel._add_system_message(
            f"Copied {len(chosen)} selected findings as Markdown. Nothing was posted."
        )

    return safe_task(preview(), name="pr_copy")


def _add_choice(panel: "ChatPanel", review: PrReview) -> None:
    """The findings to tick, with your own wording if you want it."""
    from polyglot_ai.core.async_utils import safe_task

    conversation = panel._current_conversation
    box = QWidget()
    box.setObjectName("prReviewChoice")
    box.setStyleSheet("background: transparent;")
    layout = QVBoxLayout(box)
    layout.setContentsMargins(TEXT_LEFT, 2, 8, 2)
    layout.setSpacing(4)

    def heading(text: str) -> None:
        label = QLabel(text)
        label.setObjectName("prReviewHeading")
        label.setWordWrap(True)
        label.setStyleSheet(
            f"color: {tc.get('text_secondary')}; font-size: {tc.FONT_SM}px; background: transparent;"
        )
        layout.addWidget(label)

    def keep() -> None:
        safe_task(save(panel, review, conversation), name="save_pr_review")

    style = f"color: {tc.get('text_primary')}; font-size: {tc.FONT_MD}px;"
    findings = review.in_order()
    disputed = [f for f in findings if f.disputed]
    if disputed:
        heading("The models disagree. Decide these yourself:")
    for position, finding in enumerate(findings):
        if disputed and position == len(disputed):
            heading("Other findings:")
        # The title wraps beside the box; see ``_add_audit_choice``.
        tick = QCheckBox(f"{finding.id} [{finding.severity}]")
        tick.setObjectName("prReviewFinding")
        tick.setProperty("reviewKey", f"{review.id}/{finding.id}")
        tick.setChecked(finding.ticked)
        tick.setStyleSheet(style)
        title = _TickLabel(
            f"{finding.title} — {finding.where} · {report.verdict_of(finding).lower()}", tick
        )
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setWordWrap(True)
        title.setMinimumWidth(0)
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        title.setStyleSheet(style + " background: transparent;")

        def ticked(on: bool, finding=finding) -> None:
            finding.ticked = on
            finding.declined = not on
            keep()

        tick.toggled.connect(ticked)
        change = QPushButton("Edit")
        change.setObjectName("prReviewEdit")
        change.setToolTip("Change the text that is copied for this finding")
        change.setAccessibleName(f"Edit the text of {finding.id}")
        change.setCursor(Qt.CursorShape.PointingHandCursor)
        change.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; padding: 2px 6px; "
            f"color: {tc.get('text_secondary')}; font-size: {tc.FONT_SM}px; }}"
            f"QPushButton:hover {{ color: {tc.get('text_primary')}; }}"
        )

        def edit(_=False, finding=finding, tick=tick) -> None:
            _edit(panel, finding, lambda: (tick.setChecked(True), keep()))

        change.clicked.connect(edit)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(tick, 0, Qt.AlignmentFlag.AlignTop)
        row.addWidget(title, 1)
        row.addWidget(change, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(row)
    panel._message_layout.addWidget(box)


def _edit(panel: "ChatPanel", finding, saved) -> QDialog:
    dialog = QDialog(panel)
    dialog.setWindowTitle(f"Text for {finding.id}")
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dialog.resize(620, 420)
    layout = QVBoxLayout(dialog)
    text = QPlainTextEdit(report.comment(finding))
    text.setObjectName("prReviewText")
    layout.addWidget(text)
    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
    )
    style_actions(buttons, buttons.button(QDialogButtonBox.StandardButton.Save))
    layout.addWidget(buttons)
    buttons.rejected.connect(dialog.reject)

    def save_text() -> None:
        # Emptied, it goes back to the app's own wording.
        finding.edited = text.toPlainText().strip()
        saved()
        dialog.accept()

    buttons.accepted.connect(save_text)
    dialog.open()
    return dialog
