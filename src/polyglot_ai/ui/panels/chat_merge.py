"""A human-operated remote status card. The models have no merge tool."""

from __future__ import annotations

import asyncio
from pathlib import Path
from datetime import datetime, timezone
import subprocess

from polyglot_ai.ui.dialogs.review_prompt import style_actions, ReviewInput
from PyQt6 import sip
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import QComboBox, QLabel, QMessageBox, QVBoxLayout, QWidget

from polyglot_ai.core.async_utils import safe_task
from polyglot_ai.core.review.pr import github, gitlab, merge_gate, post_merge

from polyglot_ai.core.review.loop import (
    approval_checks,
    publication_gap,
    patch_status,
    valid_manifest,
)
from polyglot_ai.core.review import guided_verification as guided, published

from . import chat_loop_ship as shipping
from .chat_review_loop import _add_actions


def after_push(panel, state):
    shipped = state.shipped
    if shipped.get("pushed") and shipped.get("pr") and shipped.get("commit"):
        return Card(panel, shipped["pr"], shipped["commit"], state=state)


class Card(QWidget):
    def __init__(self, panel, url, head, *, state=None, review=None):
        super().__init__(panel)
        from . import chat_pr_review as requests

        self.panel = panel
        self.state, self.review = state, review
        self.url, self.head = url, head
        self.conversation = panel._current_conversation
        self.project = panel._get_project_root()
        self.local_repo = ""
        self.snapshot = None
        self.publication_problem = ""
        self.recoverable = []
        self.status_checked_at = None
        self.connection_generation = 0
        self.pending_actor = ""
        self.expiry = QTimer(self)
        self.expiry.setSingleShot(True)
        self.expiry.timeout.connect(self.expire_status)
        self.busy = False
        self.followups = []
        self.cleanup_button = None
        self.remaining = 30
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.poll)
        layout = QVBoxLayout(self)
        self.label = QLabel("Checking remote status…")
        self.label.setWordWrap(True)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.label)
        self.manual_method = ""
        self.method = QComboBox()
        self.method.textActivated.connect(self.choose_method)
        layout.addWidget(self.method)
        panel._message_layout.addWidget(self)
        kind = "MR" if gitlab.parse_link(url) else "PR"
        depth = review.depth if review else state.config.depth
        (
            self.view,
            self.refresh,
            self.again,
            self.merge,
            self.queue,
            self.ready_action,
            self.reviewers,
            self.owners,
            self.policy_button,
            self.recover,
        ) = _add_actions(
            panel,
            [
                (f"View {kind}", lambda: requests._open(url)),
                ("Refresh status", self.reload),
                (
                    f"Review full {kind}" if state is not None else "Review again",
                    lambda: (
                        self.current() and requests.begin(panel, url, depth, again=state is None)
                    ),
                ),
                (f"Merge {kind}…", lambda: self.confirm(False)),
                ("Enable auto-merge…", lambda: self.confirm(True)),
                ("Mark ready for review…", lambda: self.manage(False)),
                ("Request reviewers…", lambda: self.manage(True)),
                (
                    "View CODEOWNERS",
                    self.open_ownership,
                ),
                ("Repository policy…", self.edit_policy),
                ("Resolve verification blockers…", self.retry_check),
            ],
            primary_label=f"Review full {kind}"
            if state and publication_gap(state.shipped, state.shipped.get("checked_base"))
            else None,
        )
        self.controls()
        self.timer.start(100)

    def choose_method(self, method):
        self.manual_method = method

    def update_methods(self, methods):
        if self.manual_method not in methods:
            self.manual_method = ""
        preferred = shipping.publication.effective_method(
            methods, self.preferences().method, self.manual_method
        )
        self.method.clear()
        self.method.addItems(methods)
        if preferred in methods:
            self.method.setCurrentText(preferred)

    def edit_policy(self):
        if self.current() and not self.busy:
            shipping.edit_policy(
                self.panel, target=shipping.publication.destination(self.url), card=self
            )

    def open_ownership(self):
        safe_task(self.ownership(), name="view_ownership")

    async def ownership(self):
        from PyQt6.QtGui import QDesktopServices
        from PyQt6.QtCore import QUrl

        s = self.snapshot
        if not s or not self.current():
            return
        self.owners.setEnabled(False)
        try:
            url = await asyncio.to_thread(merge_gate.codeowners_url, s)
            if self.current() and s == self.snapshot:
                QDesktopServices.openUrl(QUrl(url))
        except (github.GitHubError, ValueError, KeyError, TypeError, AttributeError) as exc:
            if self.current():
                self.panel._add_system_message(
                    str(exc)
                    if isinstance(exc, github.GitHubError)
                    else "Ownership information unavailable."
                )
        finally:
            if self.current():
                self.controls()

    def current(self):
        if sip.isdeleted(self) or sip.isdeleted(self.panel):
            return False
        if (
            self.conversation is not self.panel._current_conversation
            or self.project != self.panel._get_project_root()
        ):
            return False
        if self.state is not None:
            return (
                shipping._current(self.panel, self.state, self.conversation)
                and self.state.shipped.get("commit") == self.head
                and self.state.shipped.get("pr") == self.url
            )
        return self.review.pr.url == self.url and self.review.pr.head == self.head

    def poll(self):
        if not self.current():
            return
        if not self.isVisible():
            self.timer.start(5000)
        elif self.remaining:
            self.remaining -= 1
            self.load()

    def connection_checked(self, actor):
        """A concurrent status read must agree with the newly verified login."""
        if not actor:
            self.connection_failed()
        elif self.snapshot and self.snapshot.account.casefold() != actor.casefold():
            self.connection_failed("Account changed")
        elif self.busy:
            self.pending_actor = actor

    def connection_failed(self, reason="Connection unverified"):
        """A request read already in flight cannot restore a failed account check."""
        self.connection_generation += 1
        self.timer.stop()
        self.expiry.stop()
        self.snapshot = None
        self.status_checked_at = None
        self.label.setText(
            f"{reason}. Refresh request status to check the account, CI and approvals."
        )
        self.controls()

    def expire_status(self, reason="Request evidence expired"):
        if self.snapshot and self.snapshot.state == "open":
            self.snapshot = None
            self.label.setText(
                reason + ". Refresh required for CI, approvals and merge eligibility."
            )
            self.controls()

    def reload(self):
        self.remaining = 30
        self.load()

    def load(self):
        if self.current() and not self.busy:
            self.timer.stop()
            self.busy = True
            self.snapshot = None
            self.controls()
            self.pending_actor = ""
            self.label.setText("Checking remote status…")
            safe_task(self.fetch(self.connection_generation), name="remote_merge_status")

    def preferences(self):
        if not hasattr(self, "local_repo"):
            return (
                shipping.policy(self.panel)
                if hasattr(self, "panel")
                else shipping.publication.Policy()
            )
        return shipping.remote_policy(self.panel, self.url, self.local_repo)[0]

    async def refresh_publication(self, status=None):
        status = status or self.snapshot
        db = getattr(self.panel, "_db", None)
        if db and hasattr(db, "publication_problem"):
            try:
                self.recoverable = []
                self.publication_problem = await db.publication_problem(self.url, self.head, status)
                if (
                    self.publication_problem
                    and hasattr(db, "orphan_checks")
                    and getattr(self, "project", None)
                ):
                    self.recoverable = await db.orphan_checks(
                        self.url,
                        self.head,
                        self.panel._context_key(self.project),
                        status,
                        include_setup=True,
                    )
            except Exception:
                self.publication_problem = (
                    "Publication evidence unavailable. Refresh before merging."
                )

    def retry_check(self, *, selected=None):
        if (
            not self.current()
            or not self.recoverable
            or not self.snapshot
            or self.snapshot.head != self.head
        ):
            return
        from polyglot_ai.ui.dialogs.commit_verification import GuidedVerification

        project, head, snapshot = Path(self.project), self.head, self.snapshot
        pending = set(self.recoverable)
        dialog = GuidedVerification(
            self,
            project,
            head,
            {"failed_commands": " ".join(pending)},
            recovery=True,
            retry_plan=self.recoverable if isinstance(self.recoverable, dict) else None,
        )

        def ready():
            return (
                not sip.isdeleted(self)
                and self.current()
                and self.snapshot is snapshot
                and self.head == head
                and Path(self.project) == project
            )

        def submit():
            if ready():
                safe_task(self.retry_orphan(dialog.selection), name="retry_orphan_check")

        dialog.finished.connect(dialog.deleteLater)
        dialog.accepted.connect(submit)
        dialog.open()
        if selected is None:
            safe_task(dialog.prepare(ready), name="suggest_outstanding_checks")
        else:
            dialog.preview_retry(selected)

    async def retry_orphan(self, command):
        panel = self.panel
        snapshot = self.snapshot
        if (
            not self.current()
            or not snapshot
            or self.head != snapshot.head
            or self.busy
            or panel._workflow_running
            or panel._shipping
            or panel._streaming
            or getattr(panel, "_policy_saving", False)
        ):
            return
        db = panel._db
        project = panel._context_key(self.project)
        steps = (guided.Check.manual(command),) if isinstance(command, str) else command
        self.busy = panel._workflow_running = panel._shipping = True
        self.controls()

        def current():
            return (
                self.current()
                and self.snapshot is snapshot
                and panel._context_key(self.project) == project
            )

        try:
            rows = await db.orphan_checks(
                self.url, self.head, project, snapshot, include_setup=True
            )
            if not current():
                return
            steps = guided.execution_plan(steps)
            if not steps or guided.matching_steps(steps, rows) != steps:
                panel._add_system_message(
                    "No matching outstanding command for this project and commit. Nothing ran."
                )
                return
            outstanding = {published.command_key(step.key) for step in steps} & set(rows)

            async def record(command, outcome):
                key = published.command_key(command)
                if current() and outcome and key in outstanding:
                    outcome = await db.resolve_orphan_check(
                        self.url,
                        self.head,
                        project,
                        key,
                        snapshot,
                        outcome=outcome,
                        prerequisites=rows[key],
                    )
                    if outcome != "passed":
                        return outcome
                    outstanding.remove(key)
                    getattr(panel, "_publication_problems", {}).pop(
                        published.request_key(self.url, self.head), None
                    )
                return outcome

            from polyglot_ai.ui.dialogs.commit_verification import VerificationProgress

            def retry(selected):
                if (
                    not self.current()
                    or self.busy
                    or not self.snapshot
                    or self.head != snapshot.head
                    or self.snapshot.head != snapshot.head
                    or panel._context_key(self.project) != project
                    or not self.recoverable
                ):
                    return False
                Card.retry_check(self, selected=selected)
                return True

            progress = None
            if isinstance(self, QWidget):
                progress = VerificationProgress(self, self.head, steps, retry=retry)
                progress.open()
            try:
                if len(steps) == 1 and steps[0].custom:
                    note = await guided.run_single(
                        Path(self.project),
                        self.head,
                        steps[0],
                        current,
                        progress.update_step if progress else None,
                        record,
                        lambda: bool(progress and progress.stopping),
                    )
                    if note:
                        panel._add_system_message(note)
                else:
                    await guided.run(
                        Path(self.project),
                        self.head,
                        steps,
                        current,
                        progress.update_step,
                        record,
                        lambda: progress.stopping,
                    )
            finally:
                if progress and not sip.isdeleted(progress):
                    progress.finish_checks()
            if current():
                if outstanding:
                    message = "Retry did not pass. Verification remains outstanding."
                else:
                    pending = await db.orphan_checks(self.url, self.head, project, snapshot)
                    if not current():
                        return
                    if pending:
                        message = "Selected checks passed. Reopen verification to retry the remaining checks with their saved setup."
                    else:
                        message = "Retry passed. Refreshing publication readiness."
                panel._add_system_message(message)
        except published.NotRun as error:
            if self.current():
                panel._add_system_message(f"Nothing ran. {error}")
        except Exception:
            if self.current():
                panel._add_system_message(
                    "Could not verify the original commit. Check the local repository and try again."
                )
        finally:
            shipping._unlock(panel)
            self.busy = False
            if self.current():
                self.reload()

    def readiness(self, policy):
        """Evaluate all applicable rules, including those hidden by an earlier blocker."""
        s, status = self.state, self.snapshot
        checks = policy.remote_checks(status) if status else []
        if s is not None:
            if s.shipped.get("merged"):
                return [("Request open", "Already merged.")]
            excluded = s.shipped.get("excluded") or (
                "excluded" not in s.shipped and shipping.ship.withheld(s.approved)
            )
            if problem := published.eligibility(
                s, "merge", partial=getattr(policy, "partial", False)
            ):
                checks.append(
                    (
                        "Patch coverage"
                        if "coverage" in problem or "omitted" in problem
                        else "Published commit",
                        problem,
                    )
                )
            gap = publication_gap(s.shipped, status.base if status else None)
            checks.append(
                (
                    "Reviewed files included",
                    "Reviewed files were excluded. Review the published request separately."
                    if excluded
                    else "",
                )
            )
            checks.append(
                (
                    "Full request coverage",
                    f"{gap}. Review the full request before merging." if gap else "",
                )
            )
            for name, ok in approval_checks(s, require_checks=policy.local):
                checks.append(
                    (
                        name,
                        ""
                        if ok
                        else f"Limited approval. {name} incomplete. Review the published request separately.",
                    )
                )
            if status:
                checks.append(
                    (
                        "Target branch",
                        "Target branch changed. Review the published request again."
                        if s.shipped.get("target") and status.target != s.shipped["target"]
                        else "",
                    )
                )
                checks.append(
                    (
                        "Source branch",
                        "Source branch changed. Review again."
                        if status.source != s.shipped.get("branch")
                        else "",
                    )
                )
        else:
            r = self.review
            stale = r.freshness != "current" or (status and status.target != r.pr.base)
            checks.append(
                (
                    "Current revision",
                    "Review is stale or unconfirmed. Review again." if stale else "",
                )
            )
            checks.extend(r.evidence_checks())
            gaps = r.gaps()
            if not policy.partial and not r.evidence_problems():
                checks.append(
                    (
                        "Complete AI review",
                        "Review incomplete · " + ", ".join(gaps) + ". Review again before merging."
                        if gaps
                        else "",
                    )
                )
            serious = any(f.severity in ("critical", "high") for f in r.findings)
            checks.append(
                (
                    "Serious findings resolved",
                    "Resolve serious findings or incomplete scanning before merging here."
                    if serious
                    else "",
                )
            )
        panel = getattr(self, "panel", None)
        key = published.request_key(getattr(self, "url", ""), getattr(self, "head", ""))
        persisted = getattr(self, "publication_problem", "")
        cached = getattr(panel, "_publication_problems", {}).get(key, "")
        saved = getattr(getattr(panel, "_saved_loop", None), "shipped", {})
        active = (
            published.blocker(saved)
            if key
            and published.publication_key(saved)
            in {key, published.status_key(self.url, self.head, status) or ()}
            else ""
        )
        if problem := persisted or cached or active:
            if ("Published commit", problem) not in checks:
                checks.append(("Published commit", problem))
        return checks

    def local_problem(self, policy=None):
        rows = Card.readiness(self, policy or Card.preferences(self))
        return next((error for _, error in rows if error), "")

    def controls(self):
        prompt = getattr(self, "_reviewer_prompt", None)
        if prompt and not sip.isdeleted(prompt) and prompt.isVisible():
            prompt.revalidate()
        s = self.snapshot
        saving = getattr(self.panel, "_policy_saving", False)
        available = not saving and not self.busy and not self.panel._shipping
        merge_ok, queue_ok = merge_gate.eligibility(
            s, not available or (s and self.local_problem())
        )
        for button in self.followups:
            button.setEnabled(
                bool(
                    s
                    and s.state == "merged"
                    and s.head == self.head
                    and not saving
                    and not self.busy
                )
            )
        own = bool(
            s and s.state == "open" and s.head == self.head and s.author and s.account == s.author
        )
        self.ready_action.setVisible(own and s.draft)
        self.reviewers.setVisible(own)
        self.ready_action.setEnabled(not self.busy)
        missing = bool(own and gitlab.parse_link(s.url) and s.reviewer_ids is None)
        self.reviewers.setEnabled(not self.busy and not missing)
        self.reviewers.setToolTip(
            "GitLab did not confirm the existing reviewer list. Refresh before adding reviewers."
            if missing
            else ""
        )
        self.owners.setEnabled(bool(s and not self.busy))
        self.policy_button.setEnabled(not saving and not self.busy)
        self.recover.setVisible(bool(self.recoverable))
        self.recover.setEnabled(bool(available and s and s.head == self.head))
        self.refresh.setEnabled(not self.busy)
        self.again.setEnabled(not self.busy)
        self.merge.setEnabled(merge_ok)
        self.queue.setVisible(bool(s and s.can_queue))
        self.queue.setEnabled(queue_ok)
        self.method.setEnabled(merge_ok or queue_ok)

    async def fetch(self, generation):
        try:
            self.local_repo = await asyncio.to_thread(
                shipping.local_repository, self.project, shipping.project_mode(self.panel)
            )
            if not self.current() or generation != self.connection_generation:
                return
            if self.review and self.current():
                from .chat_pr_review import _refresh

                await _refresh(self.panel, self.review, self.conversation)
                if not self.current() or generation != self.connection_generation:
                    return
            s = await asyncio.to_thread(merge_gate.read, self.url, self.head)
            await self.refresh_publication(s)
        except github.GitHubError as error:
            if self.current() and generation == self.connection_generation:
                self.label.setText(str(error))
            return
        finally:
            if self.current():
                self.busy = False
                self.controls()
        if not self.current() or generation != self.connection_generation:
            return
        if self.pending_actor and s.account.casefold() != self.pending_actor.casefold():
            self.connection_failed("Account changed")
            return
        self.snapshot = s
        self.status_checked_at = datetime.now(timezone.utc)
        self.expiry.start(shipping.EVIDENCE_SECONDS * 1000)
        if self.state and s.head != self.head:
            self.state.shipped.update(
                ci="Head changed · review again",
                remote_state="changed",
                checked_at="",
                auto_merge=False,
            )
            await shipping._save(self.panel, self.state, self.conversation)
            if not self.current() or generation != self.connection_generation:
                return
        self.update_methods(s.methods)
        reasons = list(s.blockers)
        if problem := self.local_problem():
            reasons.append(problem)
        if s.pending and not self.remaining:
            reasons.append("Automatic refresh paused. Use Refresh status to continue.")
        counts = f"{s.approvals}/{s.required}" if s.required else str(s.approvals)
        discussions = str(s.unresolved) if s.unresolved is not None else "unconfirmed"
        local = ""
        if self.state:
            checks = self.state.project_checks
            tree = self.state.pending_tree or self.state.last_tree
            passed = sum(
                bool(c.get("passed") and (not tree or c.get("tree") == tree)) for c in checks
            )
            verdict = "approved" if self.state.converged else "limited"
            if gap := publication_gap(self.state.shipped, s.base):
                verdict = f"loop changes only · {gap}"
            local = f"Local checks · {passed}/{len(checks)} passed before commit · AI review · {verdict}\n"
            coverage, limited = patch_status(self.state)
            if coverage:
                local += "Patch coverage · " + coverage + "\n"
            if limited and valid_manifest(self.state) and self.preferences().partial:
                reasons.append("Partial review requires your explicit confirmation.")
            if gap or (
                limited and (not valid_manifest(self.state) or not self.preferences().partial)
            ):
                local += "Next step · " + self.again.text() + "\n"
        elif self.review:
            recorded = not self.review.evidence_problems()
            gaps = self.review.gaps()
            local = "AI review · " + ("complete" if recorded and not gaps else "incomplete") + "\n"
            if recorded and gaps and self.preferences().partial:
                reasons.append("Partial review requires your explicit confirmation.")
        details = list(s.details)
        if s.approvals:
            details.append(
                f"Approvals · {s.current_approvals} current · {s.older_approvals} older · {s.approvals - s.current_approvals - s.older_approvals} revision unverified"
            )
        self.label.setText(
            shipping.remote_policy(self.panel, self.url, self.local_repo)[1]
            + "\n"
            + f"{s.url} · {s.state} · @{s.account}\n{s.source} ({s.head[:12]}) → {s.target}\n"
            f"{local}Remote CI · {s.ci} {s.checks}   Reviews · {s.reviews}\n"
            f"Human approvals · {counts}   Unresolved discussions · {discussions}\n"
            + ("\n".join(details) + "\n" if details else "")
            + ("\n".join(reasons) or "Ready for your confirmation")
        )
        if s.state == "merged" and s.head == self.head:
            self.show_receipt(s)
        self.controls()
        if s.pending and self.remaining:
            self.timer.start(20000)
        if self.state and s.head == self.head:
            record = self.state.shipped
            record.update(
                checked_base=s.base,
                ci=s.ci,
                checked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                auto_merge=s.queued,
                remote_state=s.state,
            )
            if s.state == "merged":
                record["merged"] = True
            await shipping._save(self.panel, self.state, self.conversation)

    def show_receipt(self, s):
        from . import chat_pr_review as requests

        self.label.setText(
            f"Merged into {s.target} · {s.merge_commit or 'merge commit unavailable'}\n{s.source} · {s.head}\n{s.url}"
        )
        if self.followups:
            self.update_cleanup()
            return
        suffix = "/diffs" if gitlab.parse_link(self.url) else "/files"
        actions = [("View merged changes", lambda: requests._open(self.url + suffix))]
        if self.state and self.state.shipped.get("checkout"):
            label = (
                "Sync fork with upstream"
                if self.state.shipped.get("fork")
                else "Switch to default and update"
            )
            actions.append((label + "…", lambda: self.start_action("update", label)))
            actions.append(
                (
                    "Delete local feature branch…",
                    lambda: self.start_action("delete", "Delete local feature branch"),
                )
            )
        actions.append(("Done", self.dismiss))
        self.followups = _add_actions(self.panel, actions)
        if self.state and self.state.shipped.get("checkout"):
            self.cleanup_button = self.followups[-2]
        self.update_cleanup()

    def update_cleanup(self):
        if self.cleanup_button is not None:
            self.cleanup_button.setVisible(
                shipping.policy(self.panel).cleanup and not self.followups[-1].isHidden()
            )

    def dismiss(self):
        self.timer.stop()
        for button in self.followups:
            button.hide()

    def start_action(self, action, label):
        if action == "delete" and not shipping.policy(self.panel).cleanup:
            self.update_cleanup()
            return
        if (
            not self.current()
            or self.busy
            or getattr(self.panel, "_policy_saving", False)
            or self.panel._workflow_running
            or self.panel._streaming
            or not self.snapshot
        ):
            return
        self.timer.stop()
        self.busy = True
        self.controls()
        self.panel._shipping = self.panel._workflow_running = True
        safe_task(self.follow_up(action, label), name="post_merge_action")

    async def follow_up(self, action, label):
        from . import pr_workspace

        record = dict(self.state.shipped)
        s = self.snapshot

        def valid():
            return (
                self.current()
                and record == self.state.shipped
                and not self.panel._streaming
                and (action != "delete" or shipping.policy(self.panel).cleanup)
            )

        try:
            plan = await asyncio.to_thread(post_merge.prepare, self.project, record, s, action)
            if not valid() or not await pr_workspace.confirm(
                self.panel, label, self.url, plan.describe(), accept_label=label
            ):
                return
            if not valid():
                return
            fresh = await asyncio.to_thread(merge_gate.read, self.url, self.head)
            if fresh != s or not valid():
                raise shipping.ship.ShipError("Status changed. Refresh before continuing.")
            message = await asyncio.to_thread(post_merge.execute, self.project, record, fresh, plan)
            if self.current():
                shipping.refresh_git(self.panel)
        except (OSError, subprocess.SubprocessError):
            message = "Git could not finish. Inspect local and remote branches before retrying."
        except (github.GitHubError, shipping.ship.ShipError) as error:
            message = str(error)
        finally:
            shipping._unlock(self.panel)
            if self.current():
                self.busy = False
                self.controls()
        if self.current():
            self.label.setText(f"Merged into {s.target} · {s.url}\n{message}")

    def manage(self, request):
        if (
            not self.current()
            or self.busy
            or getattr(self.panel, "_policy_saving", False)
            or self.panel._workflow_running
            or self.panel._streaming
            or not self.snapshot
        ):
            return
        s = self.snapshot
        if not request:
            self._continue_manage(s, ())
            return

        def validate(text):
            fresh = self.snapshot
            if self.busy:
                return "Refreshing request status. Your usernames will be kept."
            if not self.current() or fresh is None:
                return "Status unavailable. Copy your usernames and refresh the request."
            if any(
                getattr(fresh, k, None) != getattr(s, k, None)
                for k in (
                    "head",
                    "base",
                    "source",
                    "target",
                    "account",
                    "author",
                    "identity",
                    "state",
                    "url",
                )
            ):
                return "Revision or account changed. Review the new revision before requesting reviewers."
            if getattr(fresh, "reviewer_ids", ()) is None and gitlab.parse_link(fresh.url):
                return "Existing reviewers are unavailable. Refresh the request."
            if (
                getattr(self.panel, "_policy_saving", False)
                or self.panel._workflow_running
                or self.panel._streaming
            ):
                return "Wait for the current operation to finish."
            try:
                merge_gate.reviewer_names(text, fresh.author)
            except github.GitHubError as error:
                return str(error)
            return ""

        def preview(text):
            self._continue_manage(self.snapshot, merge_gate.reviewer_names(text, s.author))

        dialog = ReviewInput(
            self,
            "Request reviewers",
            "Enter usernames separated by commas.",
            "Preview request",
            "alex, sam",
            validate=validate,
        )
        self._reviewer_prompt = dialog
        dialog.textValueSelected.connect(preview)
        dialog.finished.connect(dialog.deleteLater)
        dialog.open()

    def _continue_manage(self, s, names):
        if (
            not self.current()
            or self.snapshot != s
            or self.busy
            or getattr(self.panel, "_policy_saving", False)
            or self.panel._workflow_running
            or self.panel._streaming
        ):
            return
        self.timer.stop()
        self.busy = True
        self.controls()
        self.panel._shipping = self.panel._workflow_running = True
        safe_task(self.manage_confirmed(s, names), name="request_management")

    async def manage_confirmed(self, s, names):
        from . import pr_workspace

        action = "Request reviewers" if names else "Mark ready for review"
        detail = (
            "Notify " + ", ".join(names)
            if names
            else "Remove draft status and notify subscribed reviewers."
        )
        if names and gitlab.parse_link(s.url):
            detail += (
                "\nExisting reviewers · "
                + (", ".join(s.reviewer_names) or "none")
                + "\nProposed reviewers · "
                + ", ".join(dict.fromkeys((*s.reviewer_names, *names)))
            )
        try:
            if (
                await pr_workspace.confirm(
                    self.panel,
                    action,
                    s.url,
                    f"{detail}\nAs @{s.account} · {s.source} → {s.target}\n{s.head}",
                    accept_label=action,
                )
                and self.current()
                and self.snapshot == s
            ):
                await asyncio.to_thread(merge_gate.manage, s, names)
        except github.GitHubError as error:
            if self.current():
                self.snapshot = None
                self.label.setText(str(error))
            return
        finally:
            shipping._unlock(self.panel)
            if self.current():
                self.busy = False
                self.controls()
        if self.current():
            self.reload()

    def coverage_gaps(self):
        if self.review:
            return self.review.gaps()
        coverage, limited = patch_status(self.state)
        return [coverage] if limited else []

    def confirm(self, auto):
        if self.status_checked_at and shipping.expired(self.status_checked_at):
            self.expire_status()
        s = self.snapshot
        if (
            not self.current()
            or self.busy
            or getattr(self.panel, "_policy_saving", False)
            or self.panel._workflow_running
            or self.panel._streaming
            or not s
            or self.local_problem()
            or not (s.can_queue if auto else s.ready)
        ):
            return
        self.timer.stop()
        self.busy = True
        self.controls()
        method = self.method.currentText()
        chosen_policy = self.preferences()
        evidence = published.evidence_key(self.state)
        gaps = self.coverage_gaps()
        title = "Enable auto-merge" if auto else "Merge now"
        if gaps:
            title += " with partial review"
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(
            f"{title} as @{s.account}?\n{s.url}\n{s.source} → {s.target}\nHead {s.head}\n"
            f"Target {s.base}\nMethod · {s.method_description(method)} {s.project_method}\nCI · {s.ci}   Reviews · {s.reviews}\n"
            "This applies to the entire remote request, including earlier commits."
            + ("\nCoverage gaps · " + ", ".join(gaps) if gaps else "")
            + (" The host can merge later under its rules without asking again." if auto else "")
        )
        accept = box.addButton(title, QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(box.addButton(QMessageBox.StandardButton.Cancel))
        style_actions(box, accept)

        def finish(_):
            confirmed = box.clickedButton() is accept
            box.deleteLater()
            if not self.current():
                return
            if (
                not confirmed
                or self.snapshot is not s
                or (self.status_checked_at and shipping.expired(self.status_checked_at))
                or self.preferences() != chosen_policy
                or published.evidence_key(self.state) != evidence
                or self.coverage_gaps() != gaps
                or getattr(self.panel, "_policy_saving", False)
                or self.panel._workflow_running
                or self.panel._streaming
                or self.local_problem()
            ):
                self.busy = False
                self.controls()
                if s.pending:
                    self.timer.start(20000)
                return
            self.panel._shipping = self.panel._workflow_running = True
            safe_task(
                self.submit(s, method, auto, evidence=evidence), name="confirmed_remote_merge"
            )

        box.finished.connect(finish)
        box.open()

    async def submit(self, s, method, auto, *, evidence=None):
        try:
            if not self.current():
                return
            await self.refresh_publication()
            if not self.current() or self.snapshot is not s:
                return
            if evidence is not None and published.evidence_key(self.state) != evidence:
                self.label.setText("Verification changed. Refresh and confirm again.")
                return
            if problem := self.local_problem():
                self.label.setText(problem)
                return
            result = await asyncio.to_thread(merge_gate.submit, s, method, auto=auto)
            if self.state:
                self.state.shipped[result] = True
                await shipping._save(self.panel, self.state, self.conversation)
            if self.current():
                self.label.setText(
                    "Merged on host."
                    if result == "merged"
                    else "Auto-merge requested. Waiting for host."
                )
                if result == "merged":
                    self.timer.start(500)
                if result == "auto_merge":
                    self.remaining = 30
                    self.timer.start(20000)
        except github.GitHubError as error:
            if self.current():
                self.label.setText(str(error))
        finally:
            shipping._unlock(self.panel)
            if self.current():
                self.snapshot = None
                self.busy = False
                self.controls()
