"""Code Review panel — shows diff review findings in a structured UI."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.core.review.models import ReviewFinding, ReviewResult
from polyglot_ai.ui import theme_colors as tc
from polyglot_ai.ui.widgets.styled_combo import StyledComboBox

if TYPE_CHECKING:
    from polyglot_ai.ui.panels.editor_panel import EditorPanel

logger = logging.getLogger(__name__)

_SEVERITY_TOKENS = {
    "critical": "severity_critical",
    "high": "severity_high",
    "medium": "severity_medium",
    "low": "severity_low",
    "info": "severity_info",
}

_SEVERITY_LABELS = {
    "critical": "● Critical",
    "high": "● High",
    "medium": "● Medium",
    "low": "● Low",
    "info": "● Info",
}


class _ReviewerCombo(StyledComboBox):
    """The "Reviewed by" list. Says when it is about to open, to be refilled."""

    about_to_open = pyqtSignal()

    def showPopup(self) -> None:
        self.about_to_open.emit()
        super().showPopup()


class ReviewPanel(QWidget):
    """Panel showing code review results with structured findings."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._review_engine = None
        self._provider_manager = None
        self._editor_panel: EditorPanel | None = None
        self._project_root: str = ""
        self._review_generation = 0
        self._current_result: ReviewResult | None = None
        # Set later via set_event_bus() once init_task_manager has run.
        self._task_manager = None
        # The model chosen to review, as a full id. Empty: whichever
        # model the chat is on. Loaded from the settings when shown.
        self._reviewer = ""
        self._reviewer_loaded = False

        self.setStyleSheet(f"background-color: {tc.get('bg_base')};")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # ── Header bar ──
        header = QWidget()
        header.setFixedHeight(44)
        header.setStyleSheet(
            f"background-color: {tc.get('bg_surface')}; "
            f"border-bottom: 1px solid {tc.get('border_secondary')};"
        )
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(12, 0, 12, 0)

        title = QLabel("CODE REVIEW")
        title.setStyleSheet(
            f"font-size: {tc.FONT_SM}px; font-weight: bold; "
            f"color: {tc.get('text_tertiary')}; letter-spacing: 1px;"
        )
        header_layout.addWidget(title)
        header_layout.addStretch()

        # Review mode selector — styled dropdown
        self._mode_combo = StyledComboBox()
        self._mode_combo.addItemWithDesc("Working Changes", "Review unstaged modifications")
        self._mode_combo.addItemWithDesc("Staged Changes", "Review what will be committed")
        self._mode_combo.addItemWithDesc("Branch vs Main", "Review all commits on this branch")
        self._mode_combo.addItemWithDesc(
            "Terraform Security", "Scan .tf files for cloud security issues"
        )
        self._mode_combo.addItemWithDesc(
            "Kubernetes Security", "Scan K8s manifests for pod security issues"
        )
        self._mode_combo.addItemWithDesc(
            "Dockerfile Security", "Scan Dockerfiles for container security issues"
        )
        self._mode_combo.addItemWithDesc(
            "Docker Compose Security",
            "Scan docker-compose files for misconfig and secrets",
        )
        self._mode_combo.addItemWithDesc(
            "Helm Chart Security", "Scan Helm templates and values for security issues"
        )
        self._mode_combo.addItemWithDesc(
            "Frontend Design Audit",
            "Audit UI components, styles, and tokens for hierarchy, accessibility, and polish",
        )
        self._mode_combo.setFixedWidth(220)
        self._mode_combo.setFixedHeight(30)
        header_layout.addWidget(self._mode_combo)

        # Run review button
        self._run_btn = QPushButton("▶ Run Review")
        self._run_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {tc.get("accent_primary")}; color: {tc.get("text_on_accent")};
                font-weight: 600;
                padding: 5px 14px; border: none; border-radius: 5px; font-size: {tc.FONT_MD}px;
            }}
            QPushButton:hover {{ background-color: {tc.get("accent_primary_hover")}; }}
            QPushButton:disabled {{
                background-color: {tc.get("bg_hover")}; color: {tc.get("text_muted")};
            }}
        """)
        self._run_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._run_btn.clicked.connect(self._on_run_review)
        header_layout.addWidget(self._run_btn)

        # Copy results button — enabled only when results are displayed
        self._copy_btn = QPushButton("Copy")
        self._copy_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {tc.get("bg_surface_raised")}; color: {tc.get("text_primary")};
                font-weight: 600;
                padding: 5px 12px; border: 1px solid {tc.get("border_input")};
                border-radius: 5px; font-size: {tc.FONT_MD}px;
            }}
            QPushButton:hover {{
                background-color: {tc.get("bg_hover")}; color: {tc.get("text_heading")};
            }}
            QPushButton:disabled {{
                background-color: {tc.get("bg_card")}; color: {tc.get("text_disabled")};
                border-color: {tc.get("border_secondary")};
            }}
        """)
        self._copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_btn.setEnabled(False)
        self._copy_btn.clicked.connect(self._copy_results_to_clipboard)
        header_layout.addWidget(self._copy_btn)

        layout.addWidget(header)

        # ── Who reviews ──
        # A row of its own: the panel is a narrow side tab and the
        # header is full. A reviewer other than the chat's model is the
        # point of a second opinion: the model that wrote a change is
        # the one least likely to see what is wrong with it.
        reviewer_bar = QWidget()
        reviewer_bar.setFixedHeight(38)
        reviewer_bar.setStyleSheet(
            f"background-color: {tc.get('bg_surface')}; "
            f"border-bottom: 1px solid {tc.get('border_secondary')};"
        )
        reviewer_layout = QHBoxLayout(reviewer_bar)
        reviewer_layout.setContentsMargins(12, 0, 12, 0)
        reviewer_label = QLabel("Reviewed by")
        reviewer_label.setStyleSheet(
            f"font-size: {tc.FONT_SM}px; color: {tc.get('text_tertiary')}; border: none;"
        )
        reviewer_layout.addWidget(reviewer_label)
        self._reviewer_combo = _ReviewerCombo()
        self._reviewer_combo.setFixedHeight(28)
        self._reviewer_combo.setMinimumWidth(220)
        # Room for a model's name and the line under it, and for a few
        # providers' models without scrolling.
        self._reviewer_combo.view().setMinimumWidth(300)
        self._reviewer_combo.setMaxVisibleItems(16)
        self._reviewer_combo.about_to_open.connect(self._fill_reviewers)
        self._reviewer_combo.activated.connect(self._on_reviewer_chosen)
        reviewer_layout.addWidget(self._reviewer_combo)
        reviewer_layout.addStretch()
        layout.addWidget(reviewer_bar)
        self._fill_reviewers()

        # ── Content area (scrollable) ──
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(f"""
            QScrollArea {{ border: none; background-color: {tc.get("bg_base")}; }}
            QScrollBar:vertical {{
                background: {tc.get("scrollbar_track")}; width: 8px; margin: 0;
            }}
            QScrollBar::handle:vertical {{
                background: {tc.get("scrollbar_thumb")}; min-height: 30px; border-radius: 4px;
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
        """)

        self._content = QWidget()
        self._content.setStyleSheet(f"background-color: {tc.get('bg_base')};")
        self._content_layout = QVBoxLayout(self._content)
        self._content_layout.setContentsMargins(20, 20, 20, 20)
        self._content_layout.setSpacing(10)
        self._content_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        # Welcome state
        welcome_card = QWidget()
        welcome_card.setStyleSheet(f"""
            QWidget {{
                background-color: {tc.get("bg_surface")}; border: 1px solid {tc.get("border_secondary")};
                border-radius: 8px;
            }}
        """)
        wc_layout = QVBoxLayout(welcome_card)
        wc_layout.setContentsMargins(20, 20, 20, 20)

        welcome_title = QLabel("Code Review")
        welcome_title.setStyleSheet(
            f"font-size: 18px; font-weight: bold; color: {tc.get('text_heading')}; "
            "background: transparent; border: none;"
        )
        wc_layout.addWidget(welcome_title)

        welcome_desc = QLabel(
            "Select a review mode above and click Run Review to analyze your code changes."
        )
        welcome_desc.setStyleSheet(
            f"font-size: {tc.FONT_BASE}px; color: {tc.get('text_secondary')}; "
            "margin-top: 4px; background: transparent; border: none;"
        )
        welcome_desc.setWordWrap(True)
        wc_layout.addWidget(welcome_desc)

        # Mode descriptions
        modes_text = QLabel(
            "<div style='margin-top: 12px;'>"
            f"<div style='color: {tc.get('text_primary')}; margin: 6px 0;'>"
            f"  <b style='color: {tc.get('accent_info')};'>Working Changes</b>"
            " — review unstaged modifications</div>"
            f"<div style='color: {tc.get('text_primary')}; margin: 6px 0;'>"
            f"  <b style='color: {tc.get('accent_info')};'>Staged Changes</b>"
            " — review what will be committed</div>"
            f"<div style='color: {tc.get('text_primary')}; margin: 6px 0;'>"
            f"  <b style='color: {tc.get('accent_info')};'>Branch vs Main</b>"
            " — review all commits on this branch</div>"
            "</div>"
        )
        modes_text.setStyleSheet(
            f"font-size: {tc.FONT_BASE}px; background: transparent; border: none;"
        )
        modes_text.setTextFormat(Qt.TextFormat.RichText)
        modes_text.setWordWrap(True)
        wc_layout.addWidget(modes_text)

        self._content_layout.addWidget(welcome_card)
        self._content_layout.addStretch()

        scroll.setWidget(self._content)
        layout.addWidget(scroll)

    def set_review_engine(self, engine) -> None:
        self._review_engine = engine

    def set_provider_manager(self, pm) -> None:
        self._provider_manager = pm

    def set_editor_panel(self, editor_panel: EditorPanel) -> None:
        """Wire the editor panel so finding locations are clickable.

        Optional — without it the location text still renders, it just
        doesn't navigate. Panel-internal tests therefore don't need a
        real EditorPanel fixture.
        """
        self._editor_panel = editor_panel

    def set_project_root(self, path: str) -> None:
        if self._project_root == path:
            return
        keep_welcome = self._review_generation == 0 and not self._project_root
        self._project_root = path
        self._invalidate_review()
        if not keep_welcome:
            self._show_message(
                "Select a mode and run a review for this project."
                if path
                else "Open a project first.",
                tc.get("text_secondary"),
            )

    def _invalidate_review(self):
        from polyglot_ai.core import panel_state

        self._review_generation += 1
        self._current_result = None
        self._copy_btn.setEnabled(False)
        panel_state.set_last_review(None)
        self._reset_run_button()

    def _reset_run_button(self):
        self._run_btn.setEnabled(True)
        self._run_btn.setText("▶ Run Review")

    def set_event_bus(self, event_bus) -> None:
        """Subscribe to task lifecycle events.

        When the active task changes and has a branch, default the
        review mode dropdown to "Branch vs Main" so the natural
        workflow ("review what I've done on this task") is one click.
        """
        from polyglot_ai.core.task_manager import EVT_TASK_CHANGED, get_task_manager

        self._task_manager = get_task_manager()

        def _on_task_changed(task=None, **_):
            if task is not None and getattr(task, "branch", None):
                # 2 = "Branch vs Main" — keep in sync with the
                # mode_combo.addItemWithDesc() ordering above.
                try:
                    self._mode_combo.setCurrentIndex(2)
                except Exception:
                    logger.debug("review_panel: could not preset mode for task", exc_info=True)

        event_bus.subscribe(EVT_TASK_CHANGED, _on_task_changed)

    # ── Who reviews ──────────────────────────────────────────────

    def _chat_picker(self):
        """The chat's model picker, or None for a panel on its own."""
        chat = getattr(self.window(), "chat_panel", None)
        return getattr(chat, "_model_picker", None)

    def _model_options(self) -> list:
        """The models that can be chosen: the ones the chat offers."""
        picker = self._chat_picker()
        return picker.options() if picker is not None else []

    def _chat_model(self) -> str:
        """The full id of the model the chat is on, or ``""``."""
        picker = self._chat_picker()
        return (picker.current_id() or "") if picker is not None else ""

    def _load_reviewer(self) -> None:
        """Read the saved choice, once a window with settings is there."""
        if self._reviewer_loaded:
            return
        settings = getattr(self.window(), "_settings", None)
        if settings is None:
            return
        self._reviewer_loaded = True
        self._reviewer = str(settings.get("review.model") or "")

    def _save_reviewer(self) -> None:
        settings = getattr(self.window(), "_settings", None)
        if settings is None:
            return
        from polyglot_ai.core.async_utils import safe_task

        self._reviewer_loaded = True
        safe_task(settings.set("review.model", self._reviewer), name="save_setting:review.model")

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._fill_reviewers()

    def _fill_reviewers(self) -> None:
        """List the chat's model first, then every model that could review instead."""
        from polyglot_ai.core.ai import model_catalog
        from polyglot_ai.ui.widgets.model_picker import build_rows

        self._load_reviewer()
        combo = self._reviewer_combo
        options = self._model_options()
        chat = self._chat_model()
        chat_name = model_catalog.display_name(chat) if chat else ""
        combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItemWithDesc(
                "Chat's model",
                f"Follows Chat · now {chat_name}"
                if chat_name
                else "Whichever model is selected in Chat",
                "",
            )
            chosen = 0
            offered = {option.full_id for option in options}
            if self._reviewer and self._reviewer not in offered:
                # Still shown, so the choice is not silently replaced.
                combo.addItemWithDesc(
                    f"{model_catalog.display_name(self._reviewer)} (not available)",
                    "Its provider is not connected",
                    self._reviewer,
                )
                chosen = combo.count() - 1
            # This combo has no "Show more" row. Include older models too.
            for row in build_rows(
                options, current=self._reviewer or None, expanded={o.provider for o in options}
            ):
                if row.kind == "header":
                    combo.addHeader(row.title)
                elif row.kind == "model":
                    combo.addItemWithDesc(row.title, row.tag, row.full_id)
                    if row.full_id == self._reviewer:
                        chosen = combo.count() - 1
            combo.setCurrentIndex(chosen)
        finally:
            combo.blockSignals(False)
        combo.setToolTip(self._reviewer_tip(options))

    def _reviewer_tip(self, options: list) -> str:
        if not self._reviewer:
            return (
                "The model that reviews. Choose one other than the model that\n"
                "wrote the change for an independent second opinion."
            )
        from polyglot_ai.core.ai import model_catalog

        label = next((o.provider_label for o in options if o.full_id == self._reviewer), "")
        name = model_catalog.display_name(self._reviewer)
        return (
            f"Reviews run on {name}" + (f" · {label}" if label else "") + ", whatever Chat is on."
        )

    def _on_reviewer_chosen(self, index: int) -> None:
        self._reviewer = str(self._reviewer_combo.itemData(index) or "")
        self._save_reviewer()
        self._reviewer_combo.setToolTip(self._reviewer_tip(self._model_options()))

    def _review_model(self) -> tuple[str, str]:
        """``(the full id to review with, why not)``.

        The id is ``""`` when the chat has no model either, and the
        engine then uses the first provider that is set up, as before.
        The second value is set when a reviewer was chosen and can't be
        reached: the review is not run on some other model instead.
        """
        from polyglot_ai.core.ai import model_catalog

        if not self._reviewer:
            try:
                return self._chat_model(), ""
            except Exception:
                logger.warning(
                    "Review: failed to read selected model from chat panel; "
                    "falling back to provider default",
                    exc_info=True,
                )
                return "", ""
        available = {option.full_id for option in self._model_options()}
        manager = self._provider_manager
        reachable = self._reviewer in available or bool(
            manager is not None and not available and manager.get_provider_for_model(self._reviewer)
        )
        if reachable:
            return self._reviewer, ""
        name = model_catalog.display_name(self._reviewer)
        return "", (
            f"{name}, the model chosen to review, isn't available. Connect its provider "
            "in Settings → Accounts, or choose another under “Reviewed by”."
        )

    def _on_run_review(self) -> None:
        self._invalidate_review()
        if not self._project_root:
            self._show_message("Open a project first.", tc.get("accent_error"))
            return
        if not self._review_engine:
            self._show_message("Review engine not available.", tc.get("accent_error"))
            return
        self._fill_reviewers()
        model_id, problem = self._review_model()
        if problem:
            self._clear_results()
            self._show_message(problem, tc.get("accent_error"))
            return

        self._run_btn.setEnabled(False)
        self._run_btn.setText("Reviewing...")
        from polyglot_ai.core.async_utils import safe_task

        safe_task(
            self._run_review(
                model_id,
                self._mode_combo.currentIndex(),
                self._project_root,
                self._review_generation,
                getattr(self._task_manager, "active", None),
            ),
            name="run_review",
        )

    async def _run_review(self, model_id, idx, root, generation, task):
        from polyglot_ai.core.review.review_engine import GitDiffError

        if generation != self._review_generation:
            return
        try:
            await self._review_for_project(model_id, idx, root, generation, task)
        except GitDiffError as error:
            if generation == self._review_generation:
                self._show_message(str(error), tc.get("accent_error"))
        finally:
            if generation == self._review_generation:
                self._reset_run_button()

    async def _review_for_project(self, model_id, idx, root, generation, task):
        from polyglot_ai.core.review.review_engine import (
            collect_iac_files,
            empty_diff_message,
            get_git_diff,
        )

        diff_modes = {0: "working", 1: "staged", 2: "branch"}
        iac_modes = {
            3: "terraform",
            4: "kubernetes",
            5: "dockerfile",
            6: "docker_compose",
            7: "helm",
            8: "frontend_design",
        }

        # Pin the choice from the click through asynchronous diff collection.
        from polyglot_ai.core.ai import model_catalog

        with_whom = model_catalog.display_name(model_id) if model_id else "AI"

        # Shared across branches so we can publish one snapshot after
        # the result lands, regardless of diff vs IaC path.
        review_mode_label: str = "unknown"
        files_scanned: list[str] = []

        if idx in diff_modes:
            # Existing diff review path
            mode = diff_modes[idx]
            self._clear_results()
            self._show_message("Getting git diff...", tc.get("text_tertiary"))

            diff_text = await get_git_diff(root, mode)
            if generation != self._review_generation:
                return
            if not diff_text.strip():
                message = await empty_diff_message(root, mode)
                if generation == self._review_generation:
                    self._show_message(message, tc.get("text_secondary"))
                return

            self._clear_results()
            self._show_message(f"Analyzing changes with {with_whom}...", tc.get("accent_info"))
            result = await self._review_engine.review_diff(diff_text, model_id=model_id)
            review_mode_label = mode
            # Diff modes embed file info in the diff itself — listing
            # files_scanned separately would be noisy and redundant.
            files_scanned = []
        else:
            # IaC / frontend review path. ``iac_mode`` is the engine
            # key (e.g. ``docker_compose``); ``mode_pretty`` is the
            # user-facing string we drop into status messages so the
            # underscore-y enum doesn't leak into the UI.
            iac_mode = iac_modes.get(idx, "terraform")
            mode_pretty = {
                "terraform": "Terraform",
                "kubernetes": "Kubernetes",
                "dockerfile": "Dockerfile",
                "docker_compose": "Docker Compose",
                "helm": "Helm chart",
                "frontend_design": "frontend",
            }.get(iac_mode, iac_mode)
            self._clear_results()
            self._show_message(f"Scanning for {mode_pretty} files...", tc.get("text_tertiary"))

            files = collect_iac_files(root, iac_mode)
            if not files:
                self._clear_results()
                self._show_message(
                    f"No {mode_pretty} files found in this project.", tc.get("accent_warning")
                )
                return

            self._clear_results()
            self._show_message(
                f"Analyzing {len(files)} {mode_pretty} file(s) with {with_whom}...",
                tc.get("accent_info"),
            )
            result = await self._review_engine.review_content(files, iac_mode, model_id=model_id)
            review_mode_label = iac_mode
            files_scanned = sorted(files.keys())

        if generation != self._review_generation:
            return
        self._current_result = result

        self._clear_results()
        self._display_results(result)

        self._copy_btn.setEnabled(result.status != "failed")

        # Record on the active task so the timeline reflects the review
        # and the AI's system prompt knows the latest review outcome.
        if task is getattr(self._task_manager, "active", None):
            self._record_review_on_task(result)

        # Publish the review snapshot to panel_state so the AI chat
        # can see it — both as a compact block in the system prompt
        # and via the get_review_findings tool for drill-down. See
        # polyglot_ai/core/panel_state.py for the contract.
        try:
            from polyglot_ai.core import panel_state
            from polyglot_ai.core.review.snapshot import build_review_snapshot

            snapshot = build_review_snapshot(result, review_mode_label, files_scanned)
            panel_state.set_last_review(snapshot)
        except Exception:
            logger.exception("review_panel: failed to publish review snapshot")
            self._show_message(
                "Review complete, but AI integration failed. The chat may not see these findings.",
                tc.get("accent_warning"),
            )

    def _reviewed_by(self, result) -> str:
        """“GPT-5.5 · OpenAI (Subscription)”: the model, and how it was reached."""
        from polyglot_ai.core.ai import model_catalog

        name = model_catalog.display_name(result.model)
        provider = getattr(result, "provider", "") or ""
        label = ""
        if provider and self._provider_manager is not None:
            try:
                found = self._provider_manager.get_provider(provider)
                label = str(getattr(found, "display_name", "") or "")
            except Exception:
                logger.debug("review_panel: no label for provider %s", provider, exc_info=True)
        return f"{name} · {label}" if label else name

    def _record_review_on_task(self, result) -> None:
        if self._task_manager is None or self._task_manager.active is None:
            return
        try:
            findings = list(getattr(result, "findings", []) or [])
            critical = sum(
                1
                for f in findings
                if str(getattr(getattr(f, "severity", ""), "value", "")) == "critical"
            )
            high = sum(
                1
                for f in findings
                if str(getattr(getattr(f, "severity", ""), "value", "")) == "high"
            )
            status = getattr(result, "status", "ok")
            if status == "failed":
                text = "Review failed"
                kind = "review_failed"
            elif not findings:
                text = "Review clean — no findings"
                kind = "review_clean"
            else:
                text = f"Review: {len(findings)} finding(s)"
                if critical:
                    text += f" · {critical} critical"
                if high:
                    text += f" · {high} high"
                kind = "review_findings"
            self._task_manager.add_note(
                kind,
                text,
                data={
                    "findings": len(findings),
                    "critical": critical,
                    "high": high,
                    "status": status,
                },
            )
        except Exception:
            logger.exception("review_panel: could not record review on task")

    def _clear_results(self) -> None:
        self._copy_btn.setEnabled(False)
        while self._content_layout.count():
            item = self._content_layout.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()

    def _show_message(self, text: str, color: str) -> None:
        self._clear_results()
        label = QLabel(text)
        label.setStyleSheet(f"color: {color}; font-size: {tc.FONT_BASE}px; padding: 20px;")
        label.setWordWrap(True)
        self._content_layout.addWidget(label)

    def _display_results(self, result: ReviewResult) -> None:
        """Render the review results as cards."""
        # If the review failed, render a red error card instead of the
        # normal summary — failure must never look like a clean scan.
        if result.status == "failed":
            self._display_error(result)
            return

        # ── Summary card ──
        summary_card = QWidget()
        border = tc.get("accent_error") if result.status == "failed" else tc.get("border_secondary")
        summary_card.setStyleSheet(
            "QWidget {"
            f" background-color: {tc.get('bg_surface')};"
            f" border: 1px solid {border};"
            " border-radius: 8px;"
            "}"
        )
        sc_layout = QVBoxLayout(summary_card)
        sc_layout.setContentsMargins(14, 12, 14, 12)

        # Stats row
        stats = QHBoxLayout()
        stats.addWidget(self._stat_badge(f"{result.files_reviewed} files", tc.get("text_tertiary")))
        stats.addWidget(self._stat_badge(f"+{result.total_additions}", tc.get("diff_add_fg")))
        stats.addWidget(self._stat_badge(f"-{result.total_deletions}", tc.get("accent_error")))
        stats.addWidget(self._stat_badge(f"{len(result.findings)} findings", tc.get("accent_info")))

        if result.critical_count:
            stats.addWidget(
                self._stat_badge(f"{result.critical_count} critical", tc.get("severity_critical"))
            )
        if result.high_count:
            stats.addWidget(self._stat_badge(f"{result.high_count} high", tc.get("severity_high")))

        stats.addStretch()
        if result.model:
            model_lbl = QLabel(self._reviewed_by(result))
            model_lbl.setStyleSheet(f"font-size: {tc.FONT_XS}px; color: {tc.get('text_muted')};")
            stats.addWidget(model_lbl)
        sc_layout.addLayout(stats)

        # Summary text
        summary_text = QLabel(result.summary)
        summary_text.setWordWrap(True)
        summary_text.setStyleSheet(
            f"color: {tc.get('text_primary')}; font-size: {tc.FONT_BASE}px; margin-top: 6px;"
        )
        sc_layout.addWidget(summary_text)

        self._content_layout.addWidget(summary_card)

        # Truncation warning
        if getattr(result, "truncated_files", None):
            warn = QLabel(
                f"{len(result.truncated_files)} file(s) were truncated or "
                "skipped because the review hit size limits. Consider splitting "
                "or narrowing the scan."
            )
            warn.setWordWrap(True)
            warn.setStyleSheet(
                f"color: {tc.get('accent_warning')}; font-size: {tc.FONT_MD}px; "
                "padding: 8px 12px; "
                f"background: {tc.get('bg_feedback_warn')}; border: 1px solid {tc.get('border_feedback_warn')}; border-radius: 4px;"
            )
            self._content_layout.addWidget(warn)

        if not result.findings:
            ok_label = QLabel("No issues found — the changes look good!")
            ok_label.setStyleSheet(
                f"color: {tc.get('accent_success_muted')}; "
                f"font-size: {tc.FONT_LG}px; padding: 16px;"
            )
            self._content_layout.addWidget(ok_label)
            return

        # ── Finding cards ──
        for finding in result.findings:
            self._content_layout.addWidget(self._create_finding_card(finding))

    def _display_error(self, result: ReviewResult) -> None:
        """Render a review failure as a distinct red error card."""
        card = QWidget()
        card.setStyleSheet(
            f"QWidget {{ background-color: {tc.get('bg_feedback_neg')}; "
            f"border: 1px solid {tc.get('accent_error')}; border-radius: 8px;}}"
        )
        layout = QVBoxLayout(card)
        layout.setContentsMargins(14, 12, 14, 12)

        title = QLabel("Review failed")
        title.setStyleSheet(
            f"color: {tc.get('accent_error')}; font-size: {tc.FONT_LG}px; font-weight: bold; "
            "background: transparent; border: none;"
        )
        layout.addWidget(title)

        msg = QLabel(result.summary or "The review did not complete.")
        msg.setWordWrap(True)
        msg.setStyleSheet(
            f"color: {tc.get('text_primary')}; font-size: {tc.FONT_MD}px; "
            "background: transparent; border: none;"
        )
        layout.addWidget(msg)

        if result.error:
            detail = QLabel(result.error)
            detail.setWordWrap(True)
            detail.setStyleSheet(
                f"color: {tc.get('text_secondary')}; font-size: {tc.FONT_SM}px; "
                "font-family: monospace; "
                "background: transparent; border: none; margin-top: 4px;"
            )
            layout.addWidget(detail)

        self._content_layout.addWidget(card)

        self._content_layout.addStretch()

    def _stat_badge(self, text: str, color: str) -> QLabel:
        badge = QLabel(text)
        badge.setStyleSheet(
            f"background: {color}22; color: {color}; font-size: {tc.FONT_SM}px; "
            f"font-weight: 600; padding: 3px 8px; border-radius: 4px; "
            f"border: 1px solid {color}44;"
        )
        return badge

    def _create_finding_card(self, finding: ReviewFinding) -> QWidget:
        """Create a card for a single review finding."""
        card = QWidget()
        severity_color = tc.get(_SEVERITY_TOKENS.get(finding.severity.value, "severity_info"))
        card.setStyleSheet(f"""
            QWidget {{
                background-color: {tc.get("bg_surface")};
                border: 1px solid {tc.get("border_secondary")};
                border-left: 3px solid {severity_color};
                border-radius: 6px;
            }}
        """)

        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(4)

        # Top row: severity badge + category + title
        top = QHBoxLayout()
        top.setSpacing(6)

        sev_label = QLabel(_SEVERITY_LABELS.get(finding.severity.value, finding.severity.value))
        sev_label.setStyleSheet(
            f"font-size: {tc.FONT_SM}px; font-weight: bold; color: {severity_color}; "
            "background: transparent; border: none;"
        )
        top.addWidget(sev_label)

        cat_label = QLabel(finding.category.value)
        cat_label.setStyleSheet(
            f"font-size: {tc.FONT_SM}px; color: {tc.get('text_tertiary')}; "
            "background: transparent; border: none;"
        )
        top.addWidget(cat_label)

        top.addStretch()

        loc_text = f"{finding.file}:{finding.line}" if finding.line else finding.file
        file_btn = QPushButton(loc_text)
        file_btn.setFlat(True)
        file_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        file_btn.setToolTip("Open in editor")
        file_btn.setStyleSheet(
            f"QPushButton {{ font-size: {tc.FONT_SM}px; color: {tc.get('text_link')}; "
            "background: transparent; border: none; padding: 0; }"
            "QPushButton:hover { text-decoration: underline; }"
        )
        file_btn.clicked.connect(lambda _checked=False, f=finding: self._open_finding_location(f))
        top.addWidget(file_btn)

        layout.addLayout(top)

        # Title
        title = QLabel(finding.title)
        title.setStyleSheet(
            f"font-size: {tc.FONT_BASE}px; font-weight: bold; color: {tc.get('text_heading')}; "
            "background: transparent; border: none;"
        )
        title.setWordWrap(True)
        layout.addWidget(title)

        # Body
        body = QLabel(finding.body)
        body.setStyleSheet(
            f"font-size: {tc.FONT_MD}px; color: {tc.get('text_secondary')}; "
            "background: transparent; border: none;"
        )
        body.setWordWrap(True)
        layout.addWidget(body)

        # Suggestion
        if finding.suggestion:
            suggestion = QLabel(f"Suggestion:\n{finding.suggestion}")
            suggestion.setStyleSheet(
                f"font-size: {tc.FONT_MD}px; color: {tc.get('accent_success_muted')}; "
                f"background: {tc.get('bg_feedback_pos')}; "
                f"border: 1px solid {tc.get('border_feedback_pos')}; border-radius: 4px; "
                "padding: 6px 8px; font-family: monospace; "
            )
            suggestion.setWordWrap(True)
            layout.addWidget(suggestion)

        return card

    def _open_finding_location(self, finding: ReviewFinding) -> None:
        """Jump the editor to a finding's file:line.

        Relative paths (the usual case — diffs are repo-relative) are
        resolved against the project root. A missing file (deleted or
        renamed since the review ran) is a status tooltip, never a
        crash. ``line`` of 0/None opens the file without scrolling.
        """
        if self._editor_panel is None or not finding.file:
            return
        path = Path(finding.file)
        if not path.is_absolute():
            if not self._project_root:
                return
            path = Path(self._project_root) / path
        if not path.is_file():
            logger.warning("review_panel: finding file no longer exists: %s", path)
            self._show_missing_file_tooltip(path)
            return
        try:
            self._editor_panel.open_file_at(path, finding.line or None)
        except Exception as exc:
            logger.exception("review_panel: failed to open %s in editor", path)
            self._show_message(f"Couldn't open {path.name}: {exc}", tc.get("accent_error"))

    def _show_missing_file_tooltip(self, path: Path) -> None:
        from PyQt6.QtGui import QCursor
        from PyQt6.QtWidgets import QToolTip

        QToolTip.showText(QCursor.pos(), f"File not found: {path}", self)

    # ── Copy results to clipboard ─────────────────────────────────
    def _format_results_as_text(self, result: ReviewResult) -> str:
        """Format the full review result as copyable Markdown text."""
        lines: list[str] = []
        lines.append("# Code Review Results\n")

        # Stats
        lines.append(
            f"**Files reviewed:** {result.files_reviewed} | "
            f"**Additions:** +{result.total_additions} | "
            f"**Deletions:** -{result.total_deletions} | "
            f"**Findings:** {len(result.findings)}"
        )
        if result.critical_count or result.high_count:
            lines.append(f"**Critical:** {result.critical_count} | **High:** {result.high_count}")
        if result.model:
            lines.append(f"**Model:** {result.model}")
        lines.append("")

        # Summary
        lines.append(f"## Summary\n{result.summary}\n")

        if not result.findings:
            lines.append("No issues found — the changes look good!")
            return "\n".join(lines)

        # Findings grouped by severity
        severity_order = ["critical", "high", "medium", "low", "info"]
        grouped = result.by_severity
        for sev in severity_order:
            findings = grouped.get(sev, [])
            if not findings:
                continue
            lines.append(f"## {sev.upper()} ({len(findings)})\n")
            for f in findings:
                lines.append(f"### {f.title}")
                lines.append(f"**File:** `{f.file}:{f.line}` | **Category:** {f.category.value}\n")
                lines.append(f"{f.body}\n")
                if f.suggestion:
                    lines.append(f"**Suggestion:**\n```\n{f.suggestion}\n```\n")

        return "\n".join(lines)

    def _copy_results_to_clipboard(self) -> None:
        """Copy the full review results as Markdown to the clipboard."""
        if self._current_result is None:
            return
        text = self._format_results_as_text(self._current_result)
        from PyQt6.QtWidgets import QApplication

        clipboard = QApplication.clipboard()
        if clipboard:
            clipboard.setText(text)
            # Flash button text as confirmation
            self._copy_btn.setText("✓ Copied!")
            from PyQt6.QtCore import QTimer

            QTimer.singleShot(2000, lambda: self._copy_btn.setText("Copy"))
