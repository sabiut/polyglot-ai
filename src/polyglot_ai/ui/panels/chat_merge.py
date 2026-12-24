"""A human-operated remote status card. The models have no merge tool."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import subprocess

from PyQt6 import sip
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import QComboBox, QLabel, QMessageBox, QVBoxLayout, QWidget

from polyglot_ai.core.async_utils import safe_task
from polyglot_ai.core.review.pr import github, gitlab, merge_gate, post_merge

from polyglot_ai.core.review.loop import approval_checks, publication_gap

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
            ],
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
        return checks

    def local_problem(self, policy=None):
        rows = Card.readiness(self, policy or Card.preferences(self))
        return next((error for _, error in rows if error), "")

    def controls(self):
        s = self.snapshot
        saving = getattr(self.panel, "_policy_saving", False)
        available = not saving and not self.busy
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
            local = f"Local checks · {passed}/{len(checks)} passed on this revision · AI review · {verdict}\n"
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
        from PyQt6.QtWidgets import QInputDialog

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
        names = ()
        if request:
            text, ok = QInputDialog.getText(
                self, "Request reviewers", "Usernames separated by commas"
            )
            if not ok:
                return
            try:
                names = merge_gate.reviewer_names(text, s.author)
            except github.GitHubError as error:
                self.label.setText(str(error))
                return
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
        gaps = self.review.gaps() if self.review else []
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
                or (self.review and self.review.gaps() != gaps)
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
            safe_task(self.submit(s, method, auto), name="confirmed_remote_merge")

        box.finished.connect(finish)
        box.open()

    async def submit(self, s, method, auto):
        try:
            if not self.current():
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
